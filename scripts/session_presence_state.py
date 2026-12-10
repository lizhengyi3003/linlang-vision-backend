"""Pure session, replay-readiness, and presence state primitives.

This module deliberately contains no transport, persistence, API, or clock
integration.  Callers provide the binding and the current time for every
operation.  The state machine is conservative: a missing proof leaves a
scope syncing/unknown and never manufactures a successful result or count.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import islice
from math import isfinite
from typing import Any, Iterable, Mapping


PHASES = frozenset(
    {"unknown", "syncing", "fresh", "stale", "forbidden", "reset-required"}
)
SCOPE_NAMES = frozenset({"task", "presence", "metrics"})
MAX_SEQUENCE = 18_446_744_073_709_551_615
MAX_IDENTIFIER_CHARS = 256


def _valid_time(value: int, name: str) -> int:
    """All times use caller-selected integer ticks, never float coercion."""

    return _valid_integer(value, name)


def _valid_integer(value: int, name: str, *, positive: bool = False) -> int:
    """Validate an integer proof field without accepting bool or float."""

    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    minimum = 1 if positive else 0
    if value < minimum or value > MAX_SEQUENCE:
        raise ValueError(f"{name} is outside the supported integer range")
    return value


def _valid_identifier(value: str, name: str) -> None:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_IDENTIFIER_CHARS:
        raise ValueError(f"{name} must be a non-empty bounded string")


@dataclass(frozen=True, slots=True)
class ContextBinding:
    """The server-bound context required by every callback."""

    actor_id: str
    auth_epoch: int
    permission_revision: int
    scope_id: str
    stream_epoch: int
    subscription_generation: int
    lease_id: str
    lease_expires_at: int
    view_id: str = ""
    filter_revision: int = 0
    view_generation: int = 0

    def __post_init__(self) -> None:
        for name in ("actor_id", "scope_id", "lease_id"):
            value = getattr(self, name)
            _valid_identifier(value, name)
        for name in (
            "auth_epoch",
            "permission_revision",
            "stream_epoch",
            "subscription_generation",
            "lease_expires_at",
            "filter_revision",
            "view_generation",
        ):
            value = getattr(self, name)
            _valid_integer(value, name)
        if not isinstance(self.view_id, str) or len(self.view_id) > MAX_IDENTIFIER_CHARS:
            raise ValueError("view_id must be a bounded string")

    def key(self) -> tuple[Any, ...]:
        return (
            self.actor_id,
            self.auth_epoch,
            self.permission_revision,
            self.scope_id,
            self.stream_epoch,
            self.subscription_generation,
            self.lease_id,
            self.lease_expires_at,
            self.view_id,
            self.filter_revision,
            self.view_generation,
        )

    def readiness_key(self) -> tuple[Any, ...]:
        """The cross-scope identity that must match for one overall view."""

        return (
            self.actor_id,
            self.auth_epoch,
            self.permission_revision,
            self.view_id,
            self.filter_revision,
            self.view_generation,
        )


@dataclass(frozen=True, slots=True)
class Decision:
    """Outcome of one reducer input; no outcome implies success."""

    accepted: bool
    reason: str
    phase: str
    changed: bool = False


@dataclass(frozen=True, slots=True)
class Observation:
    """A count or metric known at a particular evidence time."""

    state: str = "unknown"
    value: int | float | str | None = None
    as_of: int | None = None

    def __post_init__(self) -> None:
        if self.state not in {"unknown", "known"}:
            raise ValueError("observation state must be unknown or known")
        if self.state == "unknown" and (self.value is not None or self.as_of is not None):
            raise ValueError("unknown observation cannot carry a value or as_of")
        if self.state == "known" and (self.value is None or self.as_of is None):
            raise ValueError("known observation requires value and as_of")
        if self.as_of is not None:
            _valid_time(self.as_of, "as_of")
        if self.state == "known":
            if type(self.value) not in (int, float, str):
                raise ValueError("observation value must be numeric or a bounded string")
            if isinstance(self.value, str) and len(self.value) > MAX_IDENTIFIER_CHARS:
                raise ValueError("observation value exceeds the string bound")
            if type(self.value) is int and abs(self.value) > MAX_SEQUENCE:
                raise ValueError("observation integer value is outside the supported range")
            if type(self.value) is float and not isfinite(self.value):
                raise ValueError("observation value must be finite")


@dataclass(frozen=True, slots=True)
class ScopeReadiness:
    scope: str
    state: str
    as_of: int | None = None
    presence: Observation = field(default_factory=Observation)
    metrics: Observation = field(default_factory=Observation)
    binding: ContextBinding | None = None

    def __post_init__(self) -> None:
        if self.scope not in SCOPE_NAMES:
            raise ValueError(f"unsupported scope: {self.scope}")
        if self.state not in PHASES:
            raise ValueError(f"unsupported state: {self.state}")
        if self.as_of is not None:
            _valid_time(self.as_of, "as_of")
        if self.binding is not None and not isinstance(self.binding, ContextBinding):
            raise ValueError("binding must be a ContextBinding")


@dataclass(slots=True)
class _Replay:
    binding: ContextBinding
    watermark: int
    replay_through: int
    page_count: int
    pages: set[int] = field(default_factory=set)
    applied: set[int] = field(default_factory=set)
    acked: bool = False
    barrier: bool = False
    barrier_through: int | None = None
    live_applied: set[int] = field(default_factory=set)
    final_checked_at: int | None = None


@dataclass(frozen=True, slots=True)
class StateLimits:
    """Explicit trusted resource policy, with no production defaults."""

    max_replay_span: int
    max_snapshot_pages: int
    max_live_events: int
    max_context_keys: int

    def __post_init__(self) -> None:
        for name in ("max_replay_span", "max_snapshot_pages", "max_live_events", "max_context_keys"):
            _valid_integer(getattr(self, name), name, positive=True)


@dataclass(frozen=True, slots=True)
class ReadinessConfig:
    """Current required scopes and their exact expected immutable bindings.

    Only common view identity is shared: individual scopes may use distinct
    stream epochs, subscription generations, and retention leases.
    Construction does not authenticate this configuration.
    """

    expected: tuple[tuple[str, ContextBinding], ...]

    def __post_init__(self) -> None:
        if type(self.expected) is not tuple or not 1 <= len(self.expected) <= len(SCOPE_NAMES):
            raise ValueError("expected must be a non-empty bounded immutable tuple")
        seen = set()
        common = None
        for pair in self.expected:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("each expected entry must be a (scope, binding) tuple")
            scope, binding = pair
            if scope not in SCOPE_NAMES or scope in seen or not isinstance(binding, ContextBinding):
                raise ValueError("expected scopes must be unique with typed bindings")
            if not binding.view_id:
                raise ValueError("expected view_id cannot be empty")
            seen.add(scope)
            key = binding.readiness_key()
            if common is not None and key != common:
                raise ValueError("expected scopes must share one actor/auth/permission/view generation")
            common = key


def _decision(accepted: bool, reason: str, phase: str, changed: bool = False) -> Decision:
    return Decision(accepted, reason, phase, changed)


class SessionPresenceReducer:
    """A deterministic reducer for one authorized scope and its callbacks.

    ``begin`` starts a new subscription context.  All subsequent messages
    carry the complete :class:`ContextBinding`; an old actor, view, lease, or
    subscription generation is therefore rejected before it can mutate state.
    ``finalize`` is the only operation that can make a scope ``fresh``.
    """

    def __init__(self, scope: str = "task", *, limits: StateLimits | None = None) -> None:
        if scope not in SCOPE_NAMES:
            raise ValueError(f"unsupported scope: {scope}")
        self.scope = scope
        if limits is not None and not isinstance(limits, StateLimits):
            raise ValueError("limits must be a StateLimits policy")
        self._limits = limits
        self._context_keys: set[tuple[str, str]] = set()
        self._history_exhausted = False
        self.phase = "unknown"
        self.reason = "no authorized snapshot"
        self.context: ContextBinding | None = None
        self._replay: _Replay | None = None
        self._highest_generation: dict[tuple[str, str], int] = {}
        self._revoked_epoch: dict[tuple[str, str], int] = {}
        self._presence = Observation()
        self._metrics = Observation()

    @property
    def presence(self) -> Observation:
        return self._presence

    @property
    def metrics(self) -> Observation:
        return self._metrics

    @property
    def watermark(self) -> int | None:
        return None if self._replay is None else self._replay.watermark

    @property
    def replay_through(self) -> int | None:
        return None if self._replay is None else self._replay.replay_through

    @property
    def snapshot_pages_complete(self) -> bool:
        return bool(self._replay and len(self._replay.pages) == self._replay.page_count)

    @property
    def replay_sequences(self) -> frozenset[int]:
        return frozenset() if self._replay is None else frozenset(self._replay.applied)

    @property
    def live_sequences(self) -> frozenset[int]:
        return frozenset() if self._replay is None else frozenset(self._replay.live_applied)

    def begin(
        self,
        binding: ContextBinding,
        *,
        watermark: int,
        replay_through: int,
        page_count: int,
        now: int,
    ) -> Decision:
        """Open a new generation after checking its lease and revocation."""

        _valid_time(now, "now")
        if not isinstance(binding, ContextBinding):
            raise ValueError("binding must be a ContextBinding")
        _valid_integer(watermark, "watermark")
        _valid_integer(replay_through, "replay_through")
        if replay_through < watermark:
            raise ValueError("replay_through must be >= watermark")
        _valid_integer(page_count, "page_count", positive=True)
        if self._limits is None:
            return _decision(False, "capacity_policy_required", self.phase, False)
        if page_count > self._limits.max_snapshot_pages:
            return _decision(False, "snapshot_page_limit", self.phase, False)
        if replay_through - watermark > self._limits.max_replay_span:
            return _decision(False, "replay_span_limit", self.phase, False)
        key = (binding.actor_id, binding.scope_id)
        if self._history_exhausted:
            return _decision(False, "history_exhausted", self.phase, False)
        revoked = self._revoked_epoch.get(key, -1)
        if binding.auth_epoch <= revoked:
            return _decision(False, "revoked_context", self.phase, False)
        if key not in self._context_keys and len(self._context_keys) >= self._limits.max_context_keys:
            return _decision(False, "context_history_limit", self.phase, False)
        highest = self._highest_generation.get(key, -1)
        if binding.subscription_generation <= highest:
            return _decision(False, "old_subscription_generation", self.phase, False)
        if now >= binding.lease_expires_at:
            return _decision(False, "lease_expired", self.phase, False)

        self.context = binding
        self._context_keys.add(key)
        self._highest_generation[key] = binding.subscription_generation
        self._replay = _Replay(binding, watermark, replay_through, page_count)
        self._presence = Observation()
        self._metrics = Observation()
        self.phase = "syncing"
        self.reason = "subscription_open"
        return _decision(True, "subscription_open", self.phase, True)

    def acknowledge(self, binding: ContextBinding, *, now: int) -> Decision:
        _valid_time(now, "now")
        check = self._check(binding, now)
        if not check.accepted:
            return check
        assert self._replay is not None
        if self._replay.acked:
            return _decision(True, "duplicate_ack", self.phase, False)
        self._replay.acked = True
        self.reason = "ack_only_replay_pending"
        return _decision(True, "ack_only_replay_pending", self.phase, True)

    def snapshot_page(
        self,
        binding: ContextBinding,
        *,
        page: int,
        page_count: int,
        watermark: int,
        now: int,
    ) -> Decision:
        _valid_time(now, "now")
        _valid_integer(page, "page")
        _valid_integer(page_count, "page_count", positive=True)
        _valid_integer(watermark, "watermark")
        check = self._check(binding, now)
        if not check.accepted:
            return check
        assert self._replay is not None
        if page_count != self._replay.page_count or watermark != self._replay.watermark:
            return self._reject("snapshot_binding_mismatch", "reset-required")
        if not 0 <= page < page_count:
            return self._reject("snapshot_page_invalid", "reset-required")
        changed = page not in self._replay.pages
        self._replay.pages.add(page)
        self.reason = "snapshot_pages_complete" if self.snapshot_pages_complete else "snapshot_partial"
        return _decision(True, self.reason, self.phase, changed)

    def replay_event(self, binding: ContextBinding, *, seq: int, now: int) -> Decision:
        _valid_time(now, "now")
        _valid_integer(seq, "seq", positive=True)
        check = self._check(binding, now)
        if not check.accepted:
            return check
        assert self._replay is not None
        if not self._replay.acked:
            return self._reject("ack_required", "syncing")
        if not self._replay.watermark < seq <= self._replay.replay_through:
            return self._reject("replay_seq_out_of_range", "reset-required")
        if seq in self._replay.applied:
            return _decision(True, "duplicate_replay_event", self.phase, False)
        next_seq = self._next_contiguous()
        if seq != next_seq:
            return self._reject("replay_gap", "reset-required")
        self._replay.applied.add(seq)
        self.reason = "replay_contiguous"
        return _decision(True, "replay_contiguous", self.phase, True)

    def replay_complete(self, binding: ContextBinding, *, through: int, now: int) -> Decision:
        _valid_time(now, "now")
        _valid_integer(through, "through")
        check = self._check(binding, now)
        if not check.accepted:
            return check
        assert self._replay is not None
        if not self._replay.acked:
            return self._reject("ack_required", "syncing")
        if through != self._replay.replay_through:
            return self._reject("barrier_through_mismatch", "reset-required")
        expected_count = self._replay.replay_through - self._replay.watermark
        if len(self._replay.applied) != expected_count:
            # The marker arrived before the advertised replay was actually
            # applied.  Lock this generation; later events cannot rescue the
            # already-invalid barrier.
            return self._reject("barrier_before_replay_complete", "reset-required")
        if self._replay.barrier:
            return _decision(True, "duplicate_replay_barrier", self.phase, False)
        self._replay.barrier = True
        self._replay.barrier_through = through
        self.reason = "barrier_received_final_check_pending"
        return _decision(True, "barrier_received_final_check_pending", self.phase, True)

    def finalize(self, binding: ContextBinding, *, now: int) -> Decision:
        """Install a scope only after every R06-A readiness condition holds."""

        _valid_time(now, "now")
        check = self._check(binding, now)
        if not check.accepted:
            return check
        assert self._replay is not None
        if not self._replay.acked:
            return self._reject("ack_not_completion", "syncing")
        if not self.snapshot_pages_complete:
            return self._reject("snapshot_pages_incomplete", "syncing")
        if not self._replay.barrier:
            return self._reject("replay_barrier_required", "syncing")
        expected_count = self._replay.replay_through - self._replay.watermark
        if len(self._replay.applied) != expected_count:
            return self._reject("replay_not_contiguous", "syncing")
        # _check above is deliberately repeated at the commit boundary.  A
        # real adapter must supply a fresh authorization/lease observation.
        final_check = self._check(binding, now)
        if not final_check.accepted:
            return final_check
        self._replay.final_checked_at = now
        self.phase = "fresh"
        self.reason = "scope_fresh_after_barrier_and_context_recheck"
        return _decision(True, self.reason, self.phase, True)

    def live_event(self, binding: ContextBinding, *, seq: int, now: int) -> Decision:
        _valid_time(now, "now")
        _valid_integer(seq, "seq", positive=True)
        check = self._check(binding, now)
        if not check.accepted:
            return check
        assert self._replay is not None
        if not self._replay.barrier:
            return self._reject("live_before_replay_barrier", "reset-required")
        if seq in self._replay.live_applied:
            return _decision(True, "duplicate_live_event", self.phase, False)
        if seq <= self._replay.replay_through:
            return _decision(True, "duplicate_or_replayed_live_event", self.phase, False)
        if self._limits is None or len(self._replay.live_applied) >= self._limits.max_live_events:
            return self._reject("live_history_limit", "reset-required")
        live_next = self._replay.replay_through + len(self._replay.live_applied) + 1
        if seq != live_next:
            return self._reject("live_gap", "reset-required")
        self._replay.live_applied.add(seq)
        return _decision(True, "live_contiguous", self.phase, True)

    def revoke(self, *, actor_id: str, scope_id: str, auth_epoch: int) -> Decision:
        _valid_identifier(actor_id, "actor_id")
        _valid_identifier(scope_id, "scope_id")
        _valid_integer(auth_epoch, "auth_epoch")
        key = (actor_id, scope_id)
        prior = self._revoked_epoch.get(key, -1)
        if auth_epoch < prior:
            return _decision(False, "stale_revocation", self.phase, False)
        if self._history_exhausted:
            return _decision(False, "history_exhausted", self.phase, False)
        if self._limits is None or (
            key not in self._context_keys and len(self._context_keys) >= self._limits.max_context_keys
        ):
            # We cannot retain this new revocation. Never silently forget it
            # and admit the same actor later: permanently stop this reducer.
            self._history_exhausted = True
            if self.phase != "forbidden":
                self.phase = "reset-required"
                self.reason = "revocation_history_limit"
            self._presence = Observation()
            self._metrics = Observation()
            return _decision(False, "revocation_history_limit", self.phase, True)
        self._context_keys.add(key)
        self._revoked_epoch[key] = auth_epoch
        if self.context is None or self.context.actor_id != actor_id or self.context.scope_id != scope_id:
            return _decision(False, "revocation_for_other_context", self.phase, False)
        if auth_epoch < self.context.auth_epoch:
            return _decision(False, "stale_revocation", self.phase, False)
        self.phase = "forbidden"
        self.reason = "authorization_revoked"
        self._presence = Observation()
        self._metrics = Observation()
        return _decision(True, "authorization_revoked", self.phase, True)

    def expire(self, *, now: int) -> Decision:
        _valid_time(now, "now")
        if self.context is None:
            return self._reject("no_active_context", self.phase)
        if self.phase == "forbidden":
            return _decision(False, "authorization_revoked", "forbidden", False)
        if self.phase == "reset-required":
            return _decision(False, "reset_required", "reset-required", False)
        if now < self.context.lease_expires_at:
            return _decision(True, "lease_still_valid", self.phase, False)
        self.phase = "stale"
        self.reason = "lease_expired"
        return _decision(True, "lease_expired", self.phase, True)

    def record_presence(self, binding: ContextBinding, *, count: int, as_of: int, now: int) -> Decision:
        _valid_integer(count, "count")
        _valid_time(as_of, "as_of")
        _valid_time(now, "now")
        check = self._check(binding, now)
        if not check.accepted:
            return check
        self._presence = Observation("known", count, as_of)
        return _decision(True, "presence_observed", self.phase, True)

    def record_metrics(
        self,
        binding: ContextBinding,
        *,
        value: int | float | str,
        as_of: int,
        now: int,
    ) -> Decision:
        _valid_time(as_of, "as_of")
        _valid_time(now, "now")
        check = self._check(binding, now)
        if not check.accepted:
            return check
        self._metrics = Observation("known", value, as_of)
        return _decision(True, "metrics_observed", self.phase, True)

    def readiness(self) -> ScopeReadiness:
        return ScopeReadiness(self.scope, self.phase, self._replay.final_checked_at if self._replay else None,
                              self._presence, self._metrics, self.context)

    def _next_contiguous(self) -> int:
        assert self._replay is not None
        # Insertions are exclusively the next in-range position, so length
        # proves coverage without rebuilding or scanning a target interval.
        return self._replay.watermark + len(self._replay.applied) + 1

    def _check(self, binding: ContextBinding, now: int) -> Decision:
        _valid_time(now, "now")
        if self.context is None or binding != self.context:
            # A late callback is evidence about an old context only.  It must
            # not downgrade a current/fresh context while reporting rejection.
            return _decision(False, "stale_context", self.phase, False)
        if self.phase == "forbidden":
            return self._reject("authorization_revoked", "forbidden")
        if self._history_exhausted:
            return self._reject("history_exhausted", "reset-required")
        if self.phase == "stale":
            return self._reject("lease_expired", "stale")
        if self.phase == "reset-required":
            return self._reject("reset_required", "reset-required")
        if now >= binding.lease_expires_at:
            self.phase = "stale"
            self.reason = "lease_expired"
            return self._reject("lease_expired", "stale")
        return _decision(True, "context_current", self.phase, False)

    def _reject(self, reason: str, phase: str) -> Decision:
        # Generic rejection must never weaken a latched terminal state.
        if self.phase == "forbidden":
            return _decision(False, "authorization_revoked", self.phase, False)
        if self.phase == "reset-required":
            return _decision(False, reason, self.phase, False)
        if phase in PHASES:
            self.phase = phase
        self.reason = reason
        return _decision(False, reason, self.phase, False)


def summarize_readiness(
    scopes: Mapping[str, ScopeReadiness] | Iterable[ScopeReadiness],
    *,
    config: ReadinessConfig | None = None,
    now: int | None = None,
    required: Iterable[str] | None = None,
) -> str:
    """Check scopes against an explicit current configuration, never each other.

    ``required`` may restate the frozen configuration but cannot shrink it.
    Missing config/time cannot prove freshness. Input iteration is bounded.
    """

    if now is not None:
        _valid_time(now, "now")
    if config is not None and not isinstance(config, ReadinessConfig):
        raise ValueError("config must be a ReadinessConfig")
    source = scopes.values() if isinstance(scopes, Mapping) else scopes
    values = tuple(islice(source, len(SCOPE_NAMES) + 1))
    if len(values) > len(SCOPE_NAMES):
        raise ValueError("too many scope inputs")
    if not all(isinstance(item, ScopeReadiness) for item in values):
        raise ValueError("scope inputs must be ScopeReadiness")
    if isinstance(scopes, Mapping) and any(key != item.scope for key, item in scopes.items()):
        raise ValueError("mapping key does not match scope")
    by_scope = {item.scope: item for item in values}
    if len(by_scope) != len(values):
        raise ValueError("duplicate scope readiness cannot be merged")
    configured_names = tuple(name for name, _ in config.expected) if config is not None else tuple(SCOPE_NAMES)
    required_names = configured_names if required is None else tuple(islice(required, len(SCOPE_NAMES) + 1))
    if len(required_names) > len(SCOPE_NAMES):
        raise ValueError("too many required scopes")
    if not required_names:
        return "partial"
    if len(set(required_names)) != len(required_names):
        raise ValueError("duplicate required scope cannot be merged")
    if any(name not in SCOPE_NAMES for name in required_names):
        raise ValueError("required scope is unsupported")
    if config is not None and set(required_names) != set(configured_names):
        raise ValueError("required scopes cannot override the current configuration")
    if any(by_scope.get(name) is not None and by_scope[name].state == "forbidden" for name in required_names):
        return "forbidden"
    if config is None or now is None:
        return "partial"
    for name, expected in config.expected:
        observed = by_scope.get(name)
        if observed is None or observed.state != "fresh" or observed.binding != expected:
            return "partial"
        if observed.as_of is None or observed.as_of > now or now >= expected.lease_expires_at:
            return "partial"
    return "fresh"


def confirmed_presence_total(observation: Observation) -> int | None:
    """Expose a count only when a current observation explicitly proved it."""

    if observation.state != "known" or type(observation.value) is not int:
        return None
    if not 0 <= observation.value <= MAX_SEQUENCE:
        return None
    return observation.value

