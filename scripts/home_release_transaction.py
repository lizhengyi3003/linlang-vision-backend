"""C3 injected code-only transaction. No native/network/DB implementation.

All ports are trusted control-side code installed outside the candidate. Data
objects are requests/observations, NOT authentication or human authorization.
"""

from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
import math
import posixpath
import re

from scripts.verify_release import Selection, VerifiedRelease
from scripts.home_release_policy import DIRECT_ENTRYPOINT, assess_release


UNIT = "linlang-vision.service"
ACTIVATION_SECONDS = 120.0
MAX_POLLS = 121


@dataclass(frozen=True)
class Entry:
    value: str
    identity: str
    owner: str


@dataclass(frozen=True)
class Loaded:
    unit: str
    working_directory: str
    exec_identity: str
    release_sha: str
    load_state: str


@dataclass(frozen=True)
class Native:
    current: Entry
    dropin: Entry
    loaded: Loaded
    invocation_id: str
    invocation_owner: str
    running_sha: str
    lock_identity: str


@dataclass(frozen=True)
class Scope:
    installation_id: str
    control_source_sha: str
    lock_identity: str
    current_path: str
    dropin_path: str
    candidate_target: str
    candidate_dropin_digest: str
    candidate_loaded: Loaded
    baseline: Native
    baseline_entrypoint_contract: str
    prepare_seconds: float
    cleanup_seconds: float


def scope_fingerprint(scope):
    return hashlib.sha256(json.dumps(asdict(scope), sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Window:
    grant_id: str
    approval_digest: str
    scope_digest: str
    selection: Selection
    evidence_id: str
    backup_set_id: str
    backup_proof_digest: str
    start_by: datetime
    owned_recovery: bool


@dataclass(frozen=True)
class WindowWitness:
    grant_id: str
    approval_digest: str
    scope_digest: str
    evidence_id: str
    backup_proof_digest: str


@dataclass(frozen=True)
class BackupAssociation:
    evidence_id: str
    backup_set_id: str
    proof_digest: str
    consistent: bool
    nonempty_restore: bool


@dataclass(frozen=True)
class Evidence:
    runtime: object
    schema: object
    backup: BackupAssociation | None
    native: Native


@dataclass(frozen=True)
class Lease:
    installation_id: str
    lock_identity: str
    token: str


@dataclass(frozen=True)
class Health:
    unit: str
    invocation_id: str
    release_sha: str
    api: str
    face: str
    object: str


@dataclass(frozen=True)
class Call:
    transaction_id: str
    stage: str
    deadline: float
    expected_native: Native | None


@dataclass(frozen=True)
class JournalEvent:
    transaction_id: str
    phase: str
    native: Native | None
    pending_entries: tuple[tuple[str, str], ...]
    primary_code: str | None


@dataclass(frozen=True)
class Failure:
    stage: str
    code: str


@dataclass(frozen=True)
class Outcome:
    status: str
    transaction_id: str
    primary: Failure | None
    failures: tuple[Failure, ...]
    stages: tuple[str, ...]
    committed: bool
    rollback_verified: bool
    grant_consumption_attempted: bool
    commit_uncertain: bool
    requires_operator: bool


class Busy(Exception):
    """acquire must leave no lease on this failure; no implicit lock stealing."""


class _Abort(Exception):
    def __init__(self, stage, code, status="failed"):
        self.failure, self.status = Failure(stage, code), status


def _need(condition, stage, code, status="ineligible"):
    if not condition:
        raise _Abort(stage, code, status)


def _sha(value, length=40):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def _id(value):
    return type(value) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value) is not None


def _path(value):
    return (type(value) is str and value.startswith("/") and value != "/"
            and re.fullmatch(r"/[A-Za-z0-9_./-]+", value) is not None
            and posixpath.normpath(value) == value)


_PORTS = ("observe", "authorize", "acquire", "release", "pending", "revalidate",
          "consume", "record", "inspect", "set_current", "set_dropin", "reload",
          "restart", "restore_current", "restore_dropin", "health", "wait")


class _Transaction:
    def __init__(self, verified, approval, scope, window, ports, utc_now, monotonic, cancelled):
        self.verified, self.approval, self.scope, self.window = verified, approval, scope, window
        self.ports, self.utc_now, self.monotonic, self.cancelled = ports, utc_now, monotonic, cancelled
        self.tx = "unassigned"
        self.stages, self.failures = [], []
        self.last_clock = None
        self.lease = None
        self.native = None
        self.pending_entries = {}
        self.expected_entries = {}
        self.expected_invocation = None
        self.expected_loaded = None
        self.pending_loaded = None
        self.pending_restart = None
        self.attempted = set()
        self.journal_started = False
        self.consumed = False
        self.commit_attempted = False
        self.committed = False
        self.rollback_verified = False
        self.ownership_lost = False

    def clock(self):
        try:
            value = self.monotonic()
        except Exception:
            raise _Abort("clock", "clock_failed") from None
        _need(type(value) in {int, float} and math.isfinite(value)
              and (self.last_clock is None or value >= self.last_clock),
              "clock", "clock_invalid")
        self.last_clock = value
        return value

    def wall(self):
        try:
            value = self.utc_now()
            valid = type(value) is datetime and value.utcoffset() is not None
        except Exception:
            valid = False
        _need(valid, "clock", "wall_clock_invalid")
        return value

    def check(self, deadline, cleanup=False):
        _need(self.clock() < deadline, "deadline", "deadline_exceeded", "failed")
        if not cleanup:
            try:
                flag = self.cancelled()
            except Exception:
                raise _Abort("cancel", "cancel_provider_failed") from None
            _need(type(flag) is bool, "cancel", "cancel_provider_invalid")
            _need(not flag, "cancel", "cancelled", "cancelled")

    def call(self, method, deadline, *args, cleanup=False, stage=None, capture=None, enter=None):
        name = stage or method
        self.check(deadline, cleanup)
        self.stages.append(name)
        if enter is not None:
            enter()  # Track only callbacks actually invoked, not a failed pre-call check.
        try:
            result = getattr(self.ports, method)(self.scope, Call(self.tx, name, deadline, self.native), *args)
        except Busy:
            raise _Abort(name, "lock_busy" if method == "acquire" else "adapter_failed",
                         "busy" if method == "acquire" else "failed") from None
        except KeyboardInterrupt:
            raise _Abort(name, "cancelled", "cancelled") from None
        except Exception:
            raise _Abort(name, "adapter_failed") from None
        if capture is not None:
            capture(result)  # Capture a successful lease before rejecting a late callback return.
        self.check(deadline, cleanup)
        return result

    def validate(self):
        s, w, v = self.scope, self.window, self.verified
        _need(type(v) is VerifiedRelease and type(v.selection) is Selection,
              "input", "verified_release_required")
        _need(type(s) is Scope and type(s.baseline) is Native, "input", "installation_unknown")
        _need(type(w) is Window, "input", "window_required")
        _need(all(callable(getattr(self.ports, n, None)) for n in _PORTS)
              and all(callable(f) for f in (self.utc_now, self.monotonic, self.cancelled)),
              "input", "trusted_ports_required")
        _need(_id(s.installation_id) and _id(s.lock_identity) and _sha(s.control_source_sha)
              and all(_path(p) for p in (s.current_path, s.dropin_path, s.candidate_target))
              and posixpath.basename(s.current_path) == "current"
              and posixpath.basename(s.dropin_path) == "20-release.conf"
              and len({s.current_path, s.dropin_path, s.candidate_target}) == 3,
              "input", "scope_invalid")
        for seconds in (s.prepare_seconds, s.cleanup_seconds):
            _need(type(seconds) in {int, float} and math.isfinite(seconds) and 0 < seconds <= 120,
                  "input", "budget_invalid")
        _need(type(s.candidate_loaded) is Loaded and type(s.baseline.loaded) is Loaded
              and s.baseline_entrypoint_contract == DIRECT_ENTRYPOINT,
              "input", "loaded_contract_unknown")
        for loaded in (s.candidate_loaded, s.baseline.loaded):
            _need(loaded.load_state == "loaded" and loaded.unit == UNIT
                  and loaded.working_directory == s.current_path
                  and _sha(loaded.exec_identity, 64) and _sha(loaded.release_sha),
                  "input", "loaded_contract_invalid")
        _need(s.candidate_loaded.release_sha == v.selection.source_sha
              and _sha(s.candidate_dropin_digest, 64), "input", "candidate_identity_mismatch")
        _need(_id(w.grant_id) and _sha(w.approval_digest, 64)
              and w.scope_digest == scope_fingerprint(s) and w.selection == v.selection
              and _id(w.evidence_id) and _id(w.backup_set_id)
              and _sha(w.backup_proof_digest, 64) and w.owned_recovery is True,
              "input", "window_identity_mismatch")
        _need(type(w.start_by) is datetime and w.start_by.utcoffset() is not None
              and self.wall() < w.start_by, "input", "window_expired")
        self.tx = hashlib.sha256((s.installation_id + ":" + w.grant_id).encode()).hexdigest()
        for name in ("current", "dropin"):
            value = getattr(s.baseline, name)
            _need(type(value) is Entry and _id(value.identity) and _id(value.owner),
                  "input", "baseline_unknown")
            self.expected_entries[name] = value
        _need(_path(s.baseline.current.value) and _sha(s.baseline.dropin.value, 64)
              and _id(s.baseline.invocation_id) and _id(s.baseline.invocation_owner)
              and s.baseline.running_sha == s.baseline.loaded.release_sha
              and s.baseline.lock_identity == s.lock_identity, "input", "baseline_unknown")
        self.expected_invocation = (s.baseline.invocation_id, s.baseline.invocation_owner,
                                    s.baseline.running_sha)
        self.expected_loaded = s.baseline.loaded

    def recognize(self, native):
        _need(not self.ownership_lost, "ownership", "ownership_previously_lost", "ownership_lost")
        try:
            return self._recognize(native)
        except _Abort as error:
            if error.status == "ownership_lost":
                self.ownership_lost = True
            raise

    def _recognize(self, native):
        _need(type(native) is Native and native.lock_identity == self.scope.lock_identity,
              "ownership", "native_scope_changed", "ownership_lost")
        for name, expected in self.expected_entries.items():
            entry = getattr(native, name)
            _need(type(entry) is Entry and type(entry.value) is str
                  and _id(entry.identity) and _id(entry.owner),
                  "ownership", "native_identity_unknown", "ownership_lost")
            if entry != expected:
                _need(name in self.pending_entries and entry.owner == self.tx
                      and entry.value == self.pending_entries[name],
                      "ownership", "control_taken_over", "ownership_lost")
                self.expected_entries[name] = entry
        allowed = {self.expected_loaded}
        if self.pending_loaded is not None:
            allowed.add(self.pending_loaded)
        _need(type(native.loaded) is Loaded
              and all(type(x) is str for x in (native.loaded.unit, native.loaded.working_directory,
                                               native.loaded.exec_identity, native.loaded.release_sha,
                                               native.loaded.load_state))
              and native.loaded in allowed,
              "ownership", "loaded_unit_taken_over", "ownership_lost")
        self.expected_loaded = native.loaded
        _need(_id(native.invocation_id) and _id(native.invocation_owner) and _sha(native.running_sha),
              "ownership", "process_identity_unknown", "ownership_lost")
        invocation = (native.invocation_id, native.invocation_owner, native.running_sha)
        if invocation != self.expected_invocation:
            _need(_id(native.invocation_id) and native.invocation_owner == self.tx
                  and self.pending_restart == native.running_sha,
                  "ownership", "process_taken_over", "ownership_lost")
            self.expected_invocation = invocation
        self.native = native
        return native

    def inspect(self, deadline, cleanup=False):
        return self.recognize(self.call("inspect", deadline, cleanup=cleanup,
                                        stage="rollback.inspect" if cleanup else "inspect"))

    def gate(self, evidence):
        _need(type(evidence) is Evidence and evidence.native == self.scope.baseline,
              "preflight", "baseline_changed", "ineligible")
        decision = assess_release(self.verified, approval=self.approval,
                                  runtime=evidence.runtime, schema=evidence.schema, now=self.wall())
        _need(decision.compatible and decision.activation_authorized is False,
              "compatibility", decision.code, "maintenance_required")
        _need(evidence.runtime.source_sha == self.scope.baseline.running_sha,
              "preflight", "runtime_baseline_mismatch", "maintenance_required")
        b = evidence.backup
        _need(type(b) is BackupAssociation and b.evidence_id == self.window.evidence_id
              and b.evidence_id == evidence.runtime.evidence_id == evidence.schema.evidence_id
              and b.backup_set_id == self.window.backup_set_id
              and b.proof_digest == self.window.backup_proof_digest
              and _id(b.backup_set_id) and _sha(b.proof_digest, 64)
              and b.consistent is True and b.nonempty_restore is True,
              "preflight", "backup_association_required", "maintenance_required")
        _need(self.wall() < self.window.start_by, "preflight", "window_expired", "ineligible")
        self.recognize(evidence.native)

    def authorize(self, evidence, deadline):
        witness = self.call("authorize", deadline, self.window, evidence)
        expected = WindowWitness(self.window.grant_id, self.window.approval_digest,
                                 self.window.scope_digest, self.window.evidence_id,
                                 self.window.backup_proof_digest)
        _need(type(witness) is WindowWitness and witness == expected,
              "authorize", "external_window_unverified", "ineligible")

    def journal(self, phase, deadline, cleanup=False):
        event = JournalEvent(self.tx, phase, self.native, tuple(sorted(self.pending_entries.items())),
                             self.failures[0].code if self.failures else None)
        def entered():
            self.journal_started = True
            if phase == "committed":
                self.commit_attempted = True
        capture = (lambda result: setattr(self, "committed", True)) if phase == "committed" else None
        self.call("record", deadline, event, cleanup=cleanup, stage="journal." + phase,
                  enter=entered, capture=capture)

    def change(self, resource, target, deadline, cleanup=False):
        self.inspect(deadline, cleanup)
        self.pending_entries[resource] = target
        self.journal(("restore_" if cleanup else "set_") + resource + "_intent", deadline, cleanup)
        method = ("restore_" if cleanup else "set_") + resource
        self.inspect(deadline, cleanup)  # Journal writes must not hide an intervening takeover.
        self.call(method, deadline, cleanup=cleanup, enter=lambda: self.attempted.add(resource))
        native = self.inspect(deadline, cleanup)
        entry = getattr(native, resource)
        _need(entry.value == target and entry.owner == self.tx, method, "effect_not_verified")
        del self.pending_entries[resource]

    def ready(self, expected_sha, deadline, cleanup=False):
        for _ in range(MAX_POLLS):
            native = self.inspect(deadline, cleanup)
            h = self.call("health", deadline, expected_sha, native.invocation_id, cleanup=cleanup)
            after = self.inspect(deadline, cleanup)
            if (type(h) is Health and h.unit == UNIT and h.invocation_id == after.invocation_id
                    and native.invocation_id == after.invocation_id
                    and after.running_sha == expected_sha and h.release_sha == expected_sha
                    and h.api == h.face == h.object == "ready"):
                return
            before = self.clock()
            self.call("wait", deadline, cleanup=cleanup)
            _need(self.clock() > before, "health", "clock_not_advanced")
        raise _Abort("health", "poll_limit")

    def body(self):
        deadline = self.clock() + self.scope.prepare_seconds
        evidence = self.call("observe", deadline)
        self.gate(evidence)
        self.authorize(evidence, deadline)
        self.call("acquire", deadline, capture=lambda value: setattr(self, "lease", value))
        _need(type(self.lease) is Lease and self.lease.installation_id == self.scope.installation_id
              and self.lease.lock_identity == self.scope.lock_identity and _id(self.lease.token),
              "acquire", "lease_mismatch")
        _need(self.call("pending", deadline) is False,
              "journal", "unfinished_transaction", "needs_operator")
        evidence = self.call("observe", deadline)
        self.gate(evidence)
        self.authorize(evidence, deadline)
        old = self.scope.baseline
        h = self.call("health", deadline, old.running_sha, old.invocation_id, stage="baseline.health")
        _need(type(h) is Health and h == Health(UNIT, old.invocation_id, old.running_sha,
                                               "ready", "ready", "ready"),
              "preflight", "baseline_not_ready", "maintenance_required")
        checked = self.call("revalidate", deadline, self.verified)
        _need(type(checked) is VerifiedRelease and checked.selection == self.verified.selection
              and checked.files == self.verified.files and checked.payload_sha256 == self.verified.payload_sha256
              and checked.workflow_blob_sha == self.verified.workflow_blob_sha,
              "preflight", "candidate_revalidation_mismatch")
        self.gate(evidence)  # Recheck age/window after potentially slow preparation.
        _need(self.inspect(deadline) == old, "preflight", "baseline_changed")
        self.journal("prepared", deadline)
        self.call("consume", deadline, self.window,
                  enter=lambda: setattr(self, "consumed", True))  # Failure may follow nonce consumption.
        self.gate(evidence)
        active = self.clock() + ACTIVATION_SECONDS
        self.change("current", self.scope.candidate_target, active)
        self.change("dropin", self.scope.candidate_dropin_digest, active)
        self.journal("reload_intent", active)
        self.inspect(active)
        self.pending_loaded = self.scope.candidate_loaded
        self.call("reload", active, enter=lambda: self.attempted.add("reload"))
        _need(self.inspect(active).loaded == self.scope.candidate_loaded,
              "reload", "loaded_configuration_mismatch")
        self.pending_loaded = None
        self.journal("restart_intent", active)
        _need(self.inspect(active).loaded == self.scope.candidate_loaded,
              "restart", "loaded_configuration_mismatch")
        self.pending_restart = self.scope.candidate_loaded.release_sha
        self.call("restart", active, enter=lambda: self.attempted.add("restart"))
        native = self.inspect(active)
        _need(native.invocation_owner == self.tx and native.running_sha == self.pending_restart
              and native.invocation_id != old.invocation_id, "restart", "restart_not_verified")
        self.pending_restart = None
        self.ready(self.scope.candidate_loaded.release_sha, active)
        self.journal("committed", active)
        self.inspect(active)  # Preserve commit fact, but report a later detected takeover/cleanup failure.

    def rollback(self):
        _need(not self.ownership_lost, "ownership", "ownership_previously_lost", "ownership_lost")
        deadline = self.clock() + self.scope.cleanup_seconds
        native = self.inspect(deadline, True)
        self.pending_entries.clear()
        self.pending_loaded = None
        self.pending_restart = None
        for resource in ("dropin", "current"):
            native = self.inspect(deadline, True)
            entry, old = getattr(native, resource), getattr(self.scope.baseline, resource)
            if entry != old and entry.owner == self.tx:
                self.change(resource, old.value, deadline, True)
        native = self.inspect(deadline, True)
        if native.loaded != self.scope.baseline.loaded:
            self.journal("rollback_reload_intent", deadline, True)
            self.inspect(deadline, True)
            self.pending_loaded = self.scope.baseline.loaded
            self.call("reload", deadline, cleanup=True, stage="rollback.reload")
            _need(self.inspect(deadline, True).loaded == self.scope.baseline.loaded,
                  "rollback.reload", "old_loaded_configuration_mismatch")
            self.pending_loaded = None
        native = self.inspect(deadline, True)
        old = self.scope.baseline
        if ((native.invocation_id, native.invocation_owner, native.running_sha)
                != (old.invocation_id, old.invocation_owner, old.running_sha)):
            previous_invocation = native.invocation_id
            self.pending_restart = self.scope.baseline.running_sha
            self.journal("rollback_restart_intent", deadline, True)
            self.inspect(deadline, True)
            self.call("restart", deadline, cleanup=True, stage="rollback.restart")
            restored = self.inspect(deadline, True)
            _need(restored.running_sha == self.pending_restart
                  and restored.loaded == old.loaded and restored.invocation_owner == self.tx
                  and restored.invocation_id != previous_invocation,
                  "rollback.restart", "old_restart_not_verified")
            self.pending_restart = None
        self.ready(self.scope.baseline.running_sha, deadline, True)
        self.rollback_verified = True
        self.journal("rolled_back", deadline, True)

    def run(self):
        status = "ineligible"
        try:
            self.validate()
            self.body()
            status = "committed"
        except (_Abort, KeyboardInterrupt) as error:
            abort = error if isinstance(error, _Abort) else _Abort("cancel", "cancelled", "cancelled")
            self.failures.append(abort.failure)
            status = abort.status
            if abort.status == "ownership_lost":
                self.ownership_lost = True
            if self.commit_attempted:
                status = "needs_operator"  # Commit acknowledgement/durability is uncertain; never undo blindly.
            elif self.ownership_lost:
                status = "ownership_lost"  # A historical owned snapshot cannot reauthorize recovery.
            elif self.attempted:
                try:
                    self.rollback()
                    status = "cancelled_rolled_back" if abort.status == "cancelled" else "failed_rolled_back"
                except (_Abort, KeyboardInterrupt) as cleanup:
                    failure = cleanup.failure if isinstance(cleanup, _Abort) else Failure("rollback", "cancelled")
                    self.failures.append(failure)
                    status = "ownership_lost" if isinstance(cleanup, _Abort) and cleanup.status == "ownership_lost" else "needs_operator"
            elif (self.consumed or self.journal_started) and status != "ownership_lost":
                status = "needs_operator"
        except (ValueError, TypeError, AttributeError, OverflowError) as error:
            self.failures.append(Failure("input", "invalid_contract"))
            status = "needs_operator" if self.attempted else "ineligible"
        finally:
            if self.lease is not None:
                try:
                    deadline = self.clock() + self.scope.cleanup_seconds
                    self.call("release", deadline, self.lease, cleanup=True)
                except (_Abort, KeyboardInterrupt) as error:
                    self.failures.append(error.failure if isinstance(error, _Abort) else Failure("release", "cancelled"))
                    status = "needs_operator"
        return Outcome(status, self.tx, self.failures[0] if self.failures else None,
                       tuple(self.failures), tuple(self.stages), self.committed,
                       self.rollback_verified, self.consumed,
                       self.commit_attempted and not self.committed,
                       status in {"needs_operator", "ownership_lost"})


def run_transaction(verified, approval, scope, window, *, ports, utc_now, monotonic, cancelled):
    """No default authority, adapters, paths, DB access, shell, retries or timers.

    Callbacks must obey the passed absolute deadline and leave bounded/observable
    effects. Pre/post clock checks reject late success but cannot preempt arbitrary
    blocking Python code; native cancellation and durable recovery belong to C4.
    """
    return _Transaction(verified, approval, scope, window, ports, utc_now, monotonic, cancelled).run()
