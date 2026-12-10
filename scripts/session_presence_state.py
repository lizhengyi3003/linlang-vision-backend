"""Pure session, replay-readiness, and presence state primitives.

This module deliberately contains no transport, persistence, API, or clock
integration.  Callers provide the binding and the current time for every
operation.  The state machine is conservative: a missing proof leaves a
scope syncing/unknown and never manufactures a successful result or count.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping


PHASES = frozenset(
    {"unknown", "syncing", "fresh", "stale", "forbidden", "reset-required"}
)
SCOPE_NAMES = frozenset({"task", "presence", "metrics"})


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

    def __post_init__(self) -> None:
        for name in ("actor_id", "scope_id", "lease_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")
        for name in (
            "auth_epoch",
            "permission_revision",
            "stream_epoch",
            "subscription_generation",
            "lease_expires_at",
            "filter_revision",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if not isinstance(self.view_id, str):
            raise ValueError("view_id must be a string")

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
        if self.as_of is not None and (isinstance(self.as_of, bool) or self.as_of < 0):
            raise ValueError("as_of must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class ScopeReadiness:
    scope: str
    state: str
    as_of: int | None = None
    presence: Observation = field(default_factory=Observation)
    metrics: Observation = field(default_factory=Observation)

    def __post_init__(self) -> None:
        if self.scope not in SCOPE_NAMES:
            raise ValueError(f"unsupported scope: {self.scope}")
        if self.state not in PHASES:
            raise ValueError(f"unsupported state: {self.state}")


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


def _valid_nonnegative(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _decision(accepted: bool, reason: str, phase: str, changed: bool = False) -> Decision:
    return Decision(accepted, reason, phase, changed)


class SessionPresenceReducer:
    """A deterministic reducer for one authorized scope and its callbacks.

    ``begin`` starts a new subscription context.  All subsequent messages
    carry the complete :class:`ContextBinding`; an old actor, view, lease, or
    subscription generation is therefore rejected before it can mutate state.
    ``finalize`` is the only operation that can make a scope ``fresh``.
    """

    def __init__(self, scope: str = "task") -> None:
        if scope not in SCOPE_NAMES:
            raise ValueError(f"unsupported scope: {scope}")
        self.scope = scope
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

        _valid_nonnegative(watermark, "watermark")
        _valid_nonnegative(replay_through, "replay_through")
        if replay_through < watermark:
            raise ValueError("replay_through must be >= watermark")
        if isinstance(page_count, bool) or not isinstance(page_count, int) or page_count < 1:
            raise ValueError("page_count must be a positive integer")
        key = (binding.actor_id, binding.scope_id)
        revoked = self._revoked_epoch.get(key, -1)
        if binding.auth_epoch <= revoked:
            return _decision(False, "revoked_context", self.phase, False)
        highest = self._highest_generation.get(key, -1)
        if binding.subscription_generation <= highest:
            return _decision(False, "old_subscription_generation", self.phase, False)
        if now >= binding.lease_expires_at:
            return _decision(False, "lease_expired", self.phase, False)

        self.context = binding
        self._highest_generation[key] = binding.subscription_generation
        self._replay = _Replay(binding, watermark, replay_through, page_count)
        self._presence = Observation()
        self._metrics = Observation()
        self.phase = "syncing"
        self.reason = "subscription_open"
        return _decision(True, "subscription_open", self.phase, True)

    def acknowledge(self, binding: ContextBinding, *, now: int) -> Decision:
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
        check = self._check(binding, now)
        if not check.accepted:
            return check
        assert self._replay is not None
        if page_count != self._replay.page_count or watermark != self._replay.watermark:
            return self._reject("snapshot_binding_mismatch", "reset-required")
        if isinstance(page, bool) or not isinstance(page, int) or not 0 <= page < page_count:
            return self._reject("snapshot_page_invalid", "reset-required")
        changed = page not in self._replay.pages
        self._replay.pages.add(page)
        self.reason = "snapshot_pages_complete" if self.snapshot_pages_complete else "snapshot_partial"
        return _decision(True, self.reason, self.phase, changed)

    def replay_event(self, binding: ContextBinding, *, seq: int, now: int) -> Decision:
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
        check = self._check(binding, now)
        if not check.accepted:
            return check
        assert self._replay is not None
        if not self._replay.acked:
            return self._reject("ack_required", "syncing")
        if through != self._replay.replay_through:
            return self._reject("barrier_through_mismatch", "reset-required")
        self._replay.barrier = True
        self._replay.barrier_through = through
        self.reason = "barrier_received_final_check_pending"
        return _decision(True, "barrier_received_final_check_pending", self.phase, True)

    def finalize(self, binding: ContextBinding, *, now: int) -> Decision:
        """Install a scope only after every R06-A readiness condition holds."""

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
        expected = set(range(self._replay.watermark + 1, self._replay.replay_through + 1))
        if self._replay.applied != expected:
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
        live_next = self._replay.replay_through + len(self._replay.live_applied) + 1
        if seq != live_next:
            return self._reject("live_gap", "reset-required")
        self._replay.live_applied.add(seq)
        return _decision(True, "live_contiguous", self.phase, True)

    def revoke(self, *, actor_id: str, scope_id: str, auth_epoch: int) -> Decision:
        _valid_nonnegative(auth_epoch, "auth_epoch")
        key = (actor_id, scope_id)
        prior = self._revoked_epoch.get(key, -1)
        if auth_epoch < prior:
            return _decision(False, "stale_revocation", self.phase, False)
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
        if self.context is None:
            return self._reject("no_active_context", self.phase)
        if now < self.context.lease_expires_at:
            return _decision(True, "lease_still_valid", self.phase, False)
        self.phase = "stale"
        self.reason = "lease_expired"
        return _decision(True, "lease_expired", self.phase, True)

    def record_presence(self, binding: ContextBinding, *, count: int, as_of: int, now: int) -> Decision:
        _valid_nonnegative(count, "count")
        _valid_nonnegative(as_of, "as_of")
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
        _valid_nonnegative(as_of, "as_of")
        check = self._check(binding, now)
        if not check.accepted:
            return check
        self._metrics = Observation("known", value, as_of)
        return _decision(True, "metrics_observed", self.phase, True)

    def readiness(self) -> ScopeReadiness:
        return ScopeReadiness(self.scope, self.phase, self._replay.final_checked_at if self._replay else None,
                              self._presence, self._metrics)

    def _next_contiguous(self) -> int:
        assert self._replay is not None
        seq = self._replay.watermark + 1
        while seq in self._replay.applied:
            seq += 1
        return seq

    def _check(self, binding: ContextBinding, now: int) -> Decision:
        if self.context is None or binding != self.context:
            # A late callback is evidence about an old context only.  It must
            # not downgrade a current/fresh context while reporting rejection.
            return _decision(False, "stale_context", self.phase, False)
        if self.phase == "forbidden":
            return self._reject("authorization_revoked", "forbidden")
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
        if phase in PHASES:
            self.phase = phase
        self.reason = reason
        return _decision(False, reason, self.phase, False)


def summarize_readiness(
    scopes: Mapping[str, ScopeReadiness] | Iterable[ScopeReadiness],
    *,
    required: Iterable[str] = ("task", "presence", "metrics"),
) -> str:
    """Return an overall state without treating absent evidence as zero/fresh."""

    values = scopes.values() if isinstance(scopes, Mapping) else scopes
    by_scope = {item.scope: item.state for item in values}
    required_names = tuple(required)
    if any(name not in SCOPE_NAMES for name in required_names):
        raise ValueError("required scope is unsupported")
    if all(by_scope.get(name) == "fresh" for name in required_names):
        return "fresh"
    if any(by_scope.get(name) == "forbidden" for name in required_names):
        return "forbidden"
    # Missing, unknown, unavailable, stale, partial and syncing evidence all
    # keep the aggregate from becoming fresh.  The caller must display the
    # per-scope state and may not turn the missing value into total=0.
    return "partial"


def confirmed_presence_total(observation: Observation) -> int | None:
    """Expose a count only when a current observation explicitly proved it."""

    if observation.state != "known" or not isinstance(observation.value, int):
        return None
    return observation.value

