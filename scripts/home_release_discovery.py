"""Bounded metadata discovery and single-use, inert preparation.

Trusted callers provide all configuration, readers, clocks and discovery state.
There is no default network client, credential, filesystem output or activation.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import re
from typing import Protocol

from scripts import verify_release as vr


_CODES = frozenset({
    "invalid_bindings", "invalid_request", "invalid_callbacks", "invalid_budget",
    "invalid_clock", "clock_reversed", "cancelled", "deadline", "configuration_expired",
    "busy", "replay", "store_hold", "store_failed", "invalid_claim", "claim_lost",
    "invalid_phase", "cached_result", "configuration_changed", "api_failed", "malformed_metadata",
    "repository_identity", "main_changed", "workflow_identity", "run_identity",
    "run_not_successful", "run_event", "manual_actor", "attempt_changed",
    "run_time", "run_stale", "attempt_metadata_changed", "artifact_list",
    "artifact_ambiguous", "artifact_metadata", "metadata_changed", "verification_failed",
})


class DiscoveryError(ValueError):
    """Fixed codes only; never return API, token, URL, path or callback text."""

    def __init__(self, code, *, state_release_failed=False):
        self.code = code if code in _CODES else "store_hold"
        self.state_release_failed = state_release_failed
        super().__init__(self.code)


def _need(condition, code):
    if not condition:
        raise DiscoveryError(code)


def _id(value):
    return type(value) is int and 0 < value < 10**20


def _utc(value):
    _need(type(value) is datetime and value.utcoffset() is not None, "invalid_clock")
    return value.astimezone(timezone.utc)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DiscoveryBindings:
    repository: str
    repository_id: int
    workflow_id: int
    workflow_path: str
    ref: str
    workflow_blob_sha: str
    configuration_id: str  # independent trusted installation/config pin
    manual_actors: frozenset[str]
    not_before: datetime
    expires_at: datetime
    max_run_age_seconds: int
    max_artifacts: int


@dataclass(frozen=True)
class SourceRequest:
    source_sha: str
    run_id: int
    attempt: int
    request_id: str  # external request nonce, not an activation grant


@dataclass(frozen=True)
class DiscoveryClaim:
    scope_key: str
    configuration_key: str
    request_key: str
    token: str


class DiscoveryStore(Protocol):
    """Trusted atomic state provider, not supplied by candidate code.

    claim must consume a request exactly once, reject ANY unresolved claim in
    the scope and enforce the independently installed configuration key. No
    eviction, automatic expiry/reset, refund, takeover or namespace-per-request
    escape. check proves this still-issued claim, finish is an exact-owner ACK.
    Durable installation and recovery of this provider remain a separate task.
    """

    def claim(self, scope_key: str, configuration_key: str,
              request_key: str) -> DiscoveryClaim: ...

    def check(self, claim: DiscoveryClaim) -> bool: ...

    def finish(self, claim: DiscoveryClaim, outcome: str) -> bool: ...


@dataclass(frozen=True)
class DiscoveredRelease:
    selection: vr.Selection
    configuration_key: str
    request_key: str
    observed_at: datetime
    expires_at: datetime
    metadata_digest: str


@dataclass(frozen=True)
class PreparedRelease:
    discovered: DiscoveredRelease
    verified: vr.VerifiedRelease
    prepared_at: datetime
    # Neither this object nor the configuration constructor grants activation.
    activation_authorized: bool = field(default=False, init=False)


def configuration_key(bindings):
    """Canonical binding digest; provenance must be installed independently."""
    _need(type(bindings) is DiscoveryBindings, "invalid_bindings")
    b = bindings
    _need(b.repository == vr.REPOSITORY and type(b.repository) is str
          and type(b.repository_id) is int and b.repository_id == vr.REPOSITORY_ID
          and type(b.workflow_id) is int and b.workflow_id == vr.WORKFLOW_ID
          and b.workflow_path == vr.WORKFLOW_PATH and b.ref == "refs/heads/main"
          and vr.sha(b.workflow_blob_sha) and vr.sha(b.configuration_id, 64)
          and type(b.manual_actors) is frozenset and len(b.manual_actors) <= 16
          and all(type(a) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", a)
                  for a in b.manual_actors)
          and type(b.max_run_age_seconds) is int and 1 <= b.max_run_age_seconds <= 86400
          and type(b.max_artifacts) is int and 1 <= b.max_artifacts <= 100,
          "invalid_bindings")
    try:
        start, end = _utc(b.not_before), _utc(b.expires_at)
    except Exception:
        raise DiscoveryError("invalid_bindings") from None
    _need(start < end, "invalid_bindings")
    return _digest([b.repository, b.repository_id, b.workflow_id, b.workflow_path, b.ref,
                    b.workflow_blob_sha, b.configuration_id, sorted(b.manual_actors),
                    start.isoformat(), end.isoformat(), b.max_run_age_seconds, b.max_artifacts])


class DiscoverySession:
    """One exact request, one shared deadline, no retries or output sink.

    Synchronous callbacks are trusted bounded seams. Checkpoints reject late
    success/cancellation; they cannot hard-preempt arbitrary Python callbacks.
    Use C1 readers with a remaining budget no larger than this session's budget.
    """

    def __init__(self, bindings, request, *, store, read_json, read_artifact,
                 monotonic, now, cancelled, total_timeout):
        self.bindings, self.request = bindings, request
        self.configuration_key = configuration_key(bindings)
        _need(type(request) is SourceRequest and vr.sha(request.source_sha)
              and _id(request.run_id) and _id(request.attempt)
              and vr.sha(request.request_id, 64), "invalid_request")
        _need(all(callable(f) for f in (read_json, read_artifact, monotonic, now, cancelled))
              and all(callable(getattr(store, name, None)) for name in ("claim", "check", "finish")),
              "invalid_callbacks")
        _need(type(total_timeout) in {int, float} and math.isfinite(total_timeout)
              and 0 < total_timeout <= 120, "invalid_budget")
        self.scope_key = _digest([bindings.repository_id, bindings.workflow_id, bindings.ref])
        self._bindings_snapshot, self._request_snapshot = bindings, request
        # A fresh request nonce must not turn an old SHA/run/attempt into a new release.
        self.request_key = _digest([request.source_sha, request.run_id, request.attempt])
        self._store, self._read_json, self._read_artifact = store, read_json, read_artifact
        self._monotonic, self._now, self._cancelled = monotonic, now, cancelled
        self._claim = self._discovered = None
        self._issued_claim = self._finish_ack = None
        self._terminal = False
        self._callback_failure = None
        self._phase = "new"
        self._last_wall = None
        self._last_tick = self._tick()
        self.deadline = self._last_tick + total_timeout
        self._checkpoint()

    def _resume(self, phase, claim):
        _need(not self._terminal and self._phase == phase, "invalid_phase")
        _need(self._claim is claim, "claim_lost")
        if phase in {"discovering", "discovered", "preparing"}:
            _need(claim is not None and claim is self._issued_claim, "claim_lost")
        if phase == "finalizing":
            _need(claim is None and self._finish_ack is not None
                  and self._finish_ack[0] is self._issued_claim
                  and self._finish_ack[1] == "prepared", "store_hold")

    def _context(self):
        context = self._phase, self._claim
        self._resume(*context)
        return context

    def _checked_callback(self, callback, *arguments):
        context = self._context()
        value = callback(*arguments)
        self._resume(*context)
        return value

    def _tick(self):
        try:
            tick = self._checked_callback(self._monotonic)
            _need(type(tick) in {int, float} and math.isfinite(tick), "invalid_clock")
            return tick
        except DiscoveryError:
            raise
        except Exception:
            raise DiscoveryError("invalid_clock") from None

    def _timegate(self):
        try:
            _need(self.bindings == self._bindings_snapshot
                  and self.request == self._request_snapshot, "configuration_changed")
            tick = self._tick()
            _need(tick >= self._last_tick, "clock_reversed")
            self._last_tick = tick
            _need(tick < self.deadline, "deadline")
            cancelled = self._checked_callback(self._cancelled)
            _need(type(cancelled) is bool, "invalid_callbacks")
            _need(not cancelled, "cancelled")
            wall = _utc(self._checked_callback(self._now))
            _need(self._last_wall is None or wall >= self._last_wall, "clock_reversed")
            self._last_wall = wall
            _need(_utc(self.bindings.not_before) <= wall < _utc(self.bindings.expires_at),
                  "configuration_expired")
            return wall
        except DiscoveryError:
            raise
        except Exception:
            raise DiscoveryError("invalid_clock") from None

    def _checkpoint(self):
        context = self._context()
        wall = self._timegate()
        self._resume(*context)
        if self._claim is not None:
            try:
                _need(self._checked_callback(self._store.check, self._claim) is True, "claim_lost")
            except DiscoveryError:
                raise
            except Exception:
                raise DiscoveryError("store_failed") from None
            wall = self._timegate()
            self._resume(*context)
        return wall

    def _call(self, callback, argument):
        try:
            if self._callback_failure is not None:
                raise DiscoveryError(self._callback_failure)
            self._checkpoint()
            value = self._checked_callback(callback, argument)
            self._checkpoint()
            return value
        except DiscoveryError as error:
            self._callback_failure = error.code
            raise
        except Exception:
            self._callback_failure = "api_failed"
            raise DiscoveryError("api_failed") from None

    def _get(self, suffix):
        try:
            return vr.strict_json(self._call(self._read_json, vr.API + suffix))
        except DiscoveryError:
            raise
        except Exception:
            raise DiscoveryError("malformed_metadata") from None

    def _run(self, run):
        r = self.request
        for field in ("repository", "head_repository"):
            repo = run.get(field)
            _need(type(repo) is dict and type(repo.get("id")) is int
                  and repo["id"] == vr.REPOSITORY_ID and repo.get("full_name") == vr.REPOSITORY,
                  "repository_identity")
        _need(type(run.get("id")) is int and run["id"] == r.run_id
              and type(run.get("workflow_id")) is int and run["workflow_id"] == vr.WORKFLOW_ID
              and run.get("path") == vr.WORKFLOW_PATH and run.get("head_branch") == "main"
              and run.get("head_sha") == r.source_sha, "run_identity")
        _need(type(run.get("run_attempt")) is int and run["run_attempt"] == r.attempt,
              "attempt_changed")
        _need(run.get("status") == "completed" and run.get("conclusion") == "success",
              "run_not_successful")
        _need(run.get("event") in {"push", "workflow_dispatch"}, "run_event")
        if run["event"] == "workflow_dispatch":
            _need(all(type(run.get(field)) is dict
                      and run[field].get("login") in self.bindings.manual_actors
                      for field in ("actor", "triggering_actor")), "manual_actor")
        try:
            started, completed = (vr.timestamp(run.get(key)) for key in ("run_started_at", "updated_at"))
        except Exception:
            raise DiscoveryError("run_time") from None
        wall = self._checkpoint()
        _need(started <= completed <= wall, "run_time")
        _need((wall - completed).total_seconds() < self.bindings.max_run_age_seconds, "run_stale")
        return started, completed, run["event"]

    def _metadata(self):
        repo = self._get("")
        _need(type(repo.get("id")) is int and repo["id"] == vr.REPOSITORY_ID
              and repo.get("full_name") == vr.REPOSITORY, "repository_identity")
        main = self._get("/git/ref/heads/main")
        _need(main.get("ref") == self.bindings.ref and type(main.get("object")) is dict
              and main["object"].get("type") == "commit"
              and main["object"].get("sha") == self.request.source_sha, "main_changed")
        workflow = self._get(f"/actions/workflows/{vr.WORKFLOW_ID}")
        _need(type(workflow.get("id")) is int and workflow["id"] == vr.WORKFLOW_ID
              and workflow.get("path") == vr.WORKFLOW_PATH and workflow.get("state") == "active",
              "workflow_identity")
        r = self.request
        latest = self._get(f"/actions/runs/{r.run_id}")
        bounds = self._run(latest)
        attempt = self._get(f"/actions/runs/{r.run_id}/attempts/{r.attempt}")
        _need(self._run(attempt) == bounds, "attempt_metadata_changed")
        artifacts = self._get(f"/actions/runs/{r.run_id}/artifacts?per_page=100")
        items = artifacts.get("artifacts")
        _need(type(items) is list and type(artifacts.get("total_count")) is int
              and artifacts["total_count"] == len(items) <= self.bindings.max_artifacts
              and all(type(a) is dict and _id(a.get("id")) and type(a.get("name")) is str
                      for a in items), "artifact_list")
        _need(len({a["id"] for a in items}) == len(items)
              and len({a["name"] for a in items}) == len(items), "artifact_ambiguous")
        expected_name = f"backend-{r.source_sha}-{r.run_id}-{r.attempt}"
        matches = [a for a in items if a["name"] == expected_name]
        _need(len(matches) == 1, "artifact_ambiguous")
        a = matches[0]
        _need(type(a.get("digest")) is str
              and re.fullmatch(r"sha256:[0-9a-f]{64}", a["digest"]) is not None, "artifact_metadata")
        selection = vr.Selection(r.source_sha, r.run_id, r.attempt, a["id"], a["digest"])
        exact = self._get(f"/actions/artifacts/{a['id']}")
        _need(exact == a, "metadata_changed")
        try:
            vr._artifact(exact, selection, expected_name, *bounds[:2], self._checkpoint())
        except DiscoveryError:
            raise
        except Exception:
            raise DiscoveryError("artifact_metadata") from None
        # Bind exact artifact metadata as the core does, plus canonical run provenance.
        fingerprint = _digest([selection.__dict__, list(map(str, bounds)), exact])
        expires = min(vr.timestamp(exact["expires_at"]), _utc(self.bindings.expires_at),
                      bounds[1] + timedelta(seconds=self.bindings.max_run_age_seconds))
        return selection, fingerprint, expires

    def _finish(self, outcome):
        claim = self._claim
        if outcome == "prepared":
            self._resume("preparing", claim)
            _need(claim is not None, "claim_lost")
            self._phase = "finalizing"
        if claim is not None:
            _need(claim is self._issued_claim, "claim_lost")
            # Detach before the callback: close/failure must not issue a second finish.
            self._claim = None
            try:
                acknowledged = self._store.finish(claim, outcome)
            except Exception:
                raise DiscoveryError("store_hold") from None
            _need(acknowledged is True, "store_hold")
            acknowledgement = (claim, outcome)
            self._finish_ack = acknowledgement  # retain even if result acceptance fails
            if outcome == "prepared":
                self._resume("finalizing", None)
            return acknowledgement

    def _failed(self, error):
        if not self._terminal:
            self._terminal = True
            self._phase = "failed"
            try:
                self._finish("failed")
            except DiscoveryError:
                error.state_release_failed = True
        return error

    def discover(self):
        try:
            _need(self._phase == "new", "invalid_phase")
            self._phase = "claiming"
            self._checkpoint()
            try:
                claim = self._checked_callback(self._store.claim, self.scope_key,
                                               self.configuration_key, self.request_key)
            except DiscoveryError:
                raise
            except Exception:
                raise DiscoveryError("store_failed") from None
            _need(type(claim) is DiscoveryClaim and claim.scope_key == self.scope_key
                  and claim.configuration_key == self.configuration_key
                  and claim.request_key == self.request_key and vr.sha(claim.token, 64), "invalid_claim")
            self._claim = self._issued_claim = claim
            self._phase = "discovering"
            self._checkpoint()
            selection, digest, expiry = self._metadata()
            self._discovered = DiscoveredRelease(selection, self.configuration_key, self.request_key,
                                                  self._checkpoint(), expiry, digest)
            self._phase = "discovered"
            return self._discovered
        except Exception as error:
            fixed = error if isinstance(error, DiscoveryError) else DiscoveryError("malformed_metadata")
            raise self._failed(fixed) from None

    def prepare(self, discovered):
        try:
            _need(self._phase == "discovered", "invalid_phase")
            _need(discovered is self._discovered, "cached_result")
            self._phase = "preparing"
            _need(self._checkpoint() < discovered.expires_at, "run_stale")
            selection, digest, expiry = self._metadata()
            _need(selection == discovered.selection and digest == discovered.metadata_digest
                  and expiry == discovered.expires_at, "metadata_changed")
            try:
                verified = vr.verify_release(selection, vr.TrustedPolicy(
                    self.bindings.workflow_blob_sha, self.bindings.manual_actors),
                    read_json=lambda path: self._call(self._read_json, path),
                    read_artifact=lambda ident: self._call(self._read_artifact, ident),
                    now=self._checkpoint)  # deliberately no emit_candidate/sink
            except Exception:
                # The core sanitizes callback errors; retain cancellation/deadline/claim failure.
                if self._callback_failure is not None:
                    raise DiscoveryError(self._callback_failure) from None
                self._checkpoint()
                raise DiscoveryError("verification_failed") from None
            selection2, digest2, expiry2 = self._metadata()
            _need((selection2, digest2, expiry2) == (selection, digest, expiry), "metadata_changed")
            wall = self._checkpoint()
            _need(wall < expiry, "run_stale")
            acknowledgement = self._finish("prepared")
            wall = self._timegate()  # acceptance timestamp is after the exact ACK
            _need(wall < expiry, "run_stale")
            _need(acknowledgement is self._finish_ack, "store_hold")
            self._phase = "prepared"
            self._terminal = True
            return PreparedRelease(discovered, verified, wall)
        except Exception as error:
            fixed = error if isinstance(error, DiscoveryError) else DiscoveryError("verification_failed")
            raise self._failed(fixed) from None

    def close(self):
        """Abandon pending metadata; no retries, candidate output or grant refund."""
        if not self._terminal:
            self._terminal = True
            self._phase = "closed"
            self._finish("abandoned")
