"""C4a trusted, cooperative Linux filesystem ports; no installer or CLI.

Bindings are independently approved inputs, not credentials or human consent.
Only the configured lock, journal, current symlink and 20-release.conf are used.
No candidate imports, subprocesses, service/HTTP/DB operations or auto-resume.
"""

from dataclasses import asdict, dataclass
from functools import wraps
import hashlib
import json
import math
import os
import re
import secrets
import stat
import weakref

try:
    import fcntl
except ImportError:  # Windows may import tests, but cannot create these ports.
    fcntl = None

from scripts.home_release_transaction import (
    Busy, Call, Entry, JournalEvent, Lease, Loaded, Native, Scope, Window,
    scope_fingerprint,
)


MAX_DROPIN = 16 * 1024
MAX_JOURNAL = 64 * 1024
MAX_OPERATIONS = 4
MAX_SEQUENCE = 32
JOURNAL = "transaction.json"
TERMINAL = {"committed", "rolled_back"}
INTENTS = {"set_current_intent": ("current", False),
           "set_dropin_intent": ("dropin", False),
           "restore_current_intent": ("current", True),
           "restore_dropin_intent": ("dropin", True)}
PHASES = {"prepared", "reload_intent", "restart_intent", "rollback_reload_intent",
          "rollback_restart_intent", *INTENTS, *TERMINAL}
_LIVE = weakref.WeakSet()


class Hold(ValueError):
    """Constant codes only; never raw paths, file bytes or OS exception text."""


def need(condition, code):
    if not condition:
        raise Hold(code)


def boundary(method):
    @wraps(method)
    def invoke(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except (Hold, Busy):
            raise
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            raise Hold("posix_operation_failed") from None
    return invoke


def identity(info):
    """Stable while a pinned fd keeps this inode alive; not a global epoch/CAS."""
    return f"{info.st_dev}:{info.st_ino}"


def _sha(value, length=64):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def _id(value):
    return type(value) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value) is not None


def _path(value):
    return (type(value) is str and 1 < len(value) <= 512 and value.startswith("/")
            and re.fullmatch(r"/[A-Za-z0-9_./-]+", value) is not None
            and os.path.normpath(value) == value)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _pairs(items):
    result = {}
    for key, value in items:
        need(key not in result, "journal_duplicate_key")
        result[key] = value
    return result


def _entry(value):
    need(type(value) is dict and set(value) == {"value", "identity", "owner"}, "journal_entry")
    need(type(value["value"]) is str and 0 < len(value["value"]) <= 512
         and _id(value["identity"]) and _id(value["owner"]), "journal_entry")
    return Entry(**value)


def _native(value):
    need(type(value) is dict and set(value) == set(Native.__dataclass_fields__), "journal_native")
    loaded = value["loaded"]
    need(type(loaded) is dict and set(loaded) == set(Loaded.__dataclass_fields__)
         and all(type(s) is str and 0 < len(s) <= 512 for s in loaded.values()), "journal_native")
    need(_id(value["invocation_id"]) and _id(value["invocation_owner"])
         and _sha(value["running_sha"], 40) and _id(value["lock_identity"]), "journal_native")
    return Native(_entry(value["current"]), _entry(value["dropin"]), Loaded(**loaded),
                  value["invocation_id"], value["invocation_owner"], value["running_sha"],
                  value["lock_identity"])


@dataclass(frozen=True)
class DirectoryPin:
    path: str
    device: int
    inode: int
    uid: int
    mode: int


@dataclass(frozen=True)
class LockPin:
    parent: DirectoryPin
    name: str
    device: int
    inode: int
    uid: int
    mode: int


@dataclass(frozen=True)
class AncestorPolicy:
    owner_uids: tuple[int, ...]
    sticky_dirs: tuple[DirectoryPin, ...]


@dataclass(frozen=True)
class PosixBindings:
    lock: LockPin
    state: DirectoryPin
    current_parent: DirectoryPin
    dropin_parent: DirectoryPin
    ancestors: AncestorPolicy


def _trust_ancestor(policy, path, info):
    """Supported root/current-UID profile, with only exact approved sticky pins."""
    need(stat.S_ISDIR(info.st_mode) and info.st_uid in policy.owner_uids,
         "ancestor_not_trusted")
    if path == "/":
        need(info.st_uid == 0 and stat.S_IMODE(info.st_mode) & 0o022 == 0,
             "ancestor_not_trusted")
        return
    sticky = next((pin for pin in policy.sticky_dirs if pin.path == path), None)
    if sticky is not None:
        need((info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode))
             == (sticky.device, sticky.inode, 0, 0o1777), "ancestor_sticky_pin_changed")
    else:
        need(stat.S_IMODE(info.st_mode) & 0o022 == 0, "ancestor_not_trusted")


@dataclass(frozen=True)
class TransactionBinding:
    window: Window
    boot_epoch: str
    baseline_dropin: bytes
    candidate_dropin: bytes


@dataclass(frozen=True)
class Controls:
    current: Entry
    dropin: Entry
    lock_identity: str


@dataclass
class _Prepared:
    operation: dict
    fd: int
    durable: bool = False


def _after_fork():
    # Closing only this child's copies must NOT call LOCK_UN on the shared OFD.
    for ports in tuple(_LIVE):
        for fd in tuple(ports._fds):
            try:
                os.close(fd)
            except OSError:
                pass
        ports._fds.clear()
        ports._closed = True


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class PosixPorts:
    """One single-threaded C3 transaction, explicit pins and mandatory Native guard.

    These are only the C4a ports. A later reviewed composition supplies the other
    C3 ports and real authorization. Never instantiate from candidate settings.
    """

    @boundary
    def __init__(self, scope, bindings, binding, *, full_native_guard, monotonic):
        need(fcntl is not None and all(hasattr(os, n) for n in
             ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_PATH", "register_at_fork")),
             "linux_profile_required")
        need(type(scope) is Scope and type(scope.baseline) is Native
             and type(bindings) is PosixBindings and type(binding) is TransactionBinding,
             "explicit_bindings_required")
        need(callable(full_native_guard) and callable(monotonic), "native_guard_required")
        self.scope, self.bindings, self.binding = scope, bindings, binding
        self._guard_fn, self._clock = full_native_guard, monotonic
        self._pid, self._fds, self._closed = os.getpid(), set(), False
        self._lease_fd = self._lease = None
        self._lost, self._checked = False, False
        self._doc = self._stamp = None
        self._prepared, self._latest, self._anchors = [], {}, {}
        self._accepted = {r: getattr(scope.baseline, r) for r in ("current", "dropin")}
        self._validate_bindings()
        _LIVE.add(self)
        try:
            self._dirs = {key: self._track(self._open_directory(pin)) for key, pin in self._pins().items()}
        except BaseException:
            self.close()
            raise

    def _pins(self):
        b = self.bindings
        return {"lock": b.lock.parent, "state": b.state,
                "current": b.current_parent, "dropin": b.dropin_parent}

    def _validate_bindings(self):
        b, s, t = self.bindings, self.scope, self.binding
        need(type(b.lock) is LockPin and type(t.window) is Window
             and _id(t.boot_epoch) and _id(s.installation_id) and _sha(s.control_source_sha, 40),
             "bindings_invalid")
        policy = b.ancestors
        need(type(policy) is AncestorPolicy and type(policy.owner_uids) is tuple
             and all(type(uid) is int and uid >= 0 for uid in policy.owner_uids)
             and len(policy.owner_uids) == len(set(policy.owner_uids))
             and set(policy.owner_uids) == {0, os.geteuid()}
             and type(policy.sticky_dirs) is tuple and len(policy.sticky_dirs) <= 2,
             "ancestor_policy_required")
        sticky_paths = set()
        for pin in policy.sticky_dirs:
            need(type(pin) is DirectoryPin and _path(pin.path)
                 and all(type(n) is int and n >= 0 for n in (pin.device, pin.inode, pin.uid, pin.mode))
                 and pin.inode > 0 and pin.uid == 0 and pin.mode == 0o1777
                 and pin.path not in sticky_paths
                 and any(type(parent) is DirectoryPin and type(parent.path) is str
                         and parent.path.startswith(pin.path + "/") for parent in self._pins().values()),
                 "ancestor_sticky_policy_invalid")
            sticky_paths.add(pin.path)
        for pin in self._pins().values():
            need(type(pin) is DirectoryPin and _path(pin.path)
                 and all(type(n) is int and n >= 0 for n in (pin.device, pin.inode, pin.uid, pin.mode))
                 and pin.inode > 0 and pin.uid == os.geteuid() and 0 <= pin.mode <= 0o777
                 and pin.mode & 0o022 == 0, "directory_pin_invalid")
        need(b.state.mode == 0o700 and b.state.path not in
             {b.lock.parent.path, b.current_parent.path, b.dropin_parent.path}, "state_private_required")
        need(type(b.lock.name) is str and re.fullmatch(r"[A-Za-z0-9_-]+\.lock", b.lock.name)
             and all(type(n) is int and n >= 0 for n in
                     (b.lock.device, b.lock.inode, b.lock.uid, b.lock.mode))
             and b.lock.inode > 0 and b.lock.uid == os.geteuid() and b.lock.mode == 0o600
             and s.lock_identity == f"{b.lock.device}:{b.lock.inode}", "lock_pin_invalid")
        need(s.current_path == b.current_parent.path + "/current"
             and s.dropin_path == b.dropin_parent.path + "/20-release.conf"
             and _path(s.candidate_target) and _path(s.baseline.current.value), "control_paths_invalid")
        for data, expected in [(t.baseline_dropin, s.baseline.dropin.value),
                               (t.candidate_dropin, s.candidate_dropin_digest)]:
            need(type(data) is bytes and 0 < len(data) <= MAX_DROPIN and b"\0" not in data
                 and _digest(data) == expected, "dropin_escrow_mismatch")
        w = t.window
        need(w.scope_digest == scope_fingerprint(s) and _id(w.grant_id)
             and _sha(w.approval_digest) and _id(w.evidence_id) and _id(w.backup_set_id)
             and _sha(w.backup_proof_digest) and w.owned_recovery is True,
             "transaction_binding_invalid")
        self._tx = _digest((s.installation_id + ":" + w.grant_id).encode())
        window = asdict(w)
        window["start_by"] = w.start_by.isoformat()
        self._context = {"window_sha256": _digest(_json(window)), "grant_id": w.grant_id,
                         "approval_sha256": w.approval_digest, "selection": asdict(w.selection),
                         "evidence_id": w.evidence_id, "backup_set_id": w.backup_set_id,
                         "backup_proof_sha256": w.backup_proof_digest,
                         "baseline_dropin_sha256": _digest(t.baseline_dropin),
                         "candidate_dropin_sha256": _digest(t.candidate_dropin)}
        self._validate_context(self._context)

    def _validate_context(self, context):
        keys = {"window_sha256", "grant_id", "approval_sha256", "selection", "evidence_id",
                "backup_set_id", "backup_proof_sha256", "baseline_dropin_sha256", "candidate_dropin_sha256"}
        need(type(context) is dict and set(context) == keys, "journal_context")
        for key in keys - {"selection", "grant_id", "evidence_id", "backup_set_id"}:
            need(_sha(context[key]), "journal_context")
        need(all(_id(context[k]) for k in ("grant_id", "evidence_id", "backup_set_id")), "journal_context")
        sel = context["selection"]
        need(type(sel) is dict and set(sel) == {"source_sha", "run_id", "attempt", "artifact_id", "artifact_digest"}
             and _sha(sel["source_sha"], 40) and type(sel["artifact_digest"]) is str
             and re.fullmatch(r"sha256:[0-9a-f]{64}", sel["artifact_digest"])
             and all(type(sel[k]) is int and sel[k] > 0 for k in ("run_id", "attempt", "artifact_id")),
             "journal_selection")

    def _track(self, fd):
        self._fds.add(fd)
        os.set_inheritable(fd, False)
        return fd

    def _close_fd(self, fd):
        if fd in self._fds:
            self._fds.remove(fd)
            os.close(fd)

    def _open_directory(self, pin):
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            path = ""
            _trust_ancestor(self.bindings.ancestors, "/", os.fstat(fd))
            for part in pin.path.split("/")[1:]:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                os.close(fd)
                fd = next_fd
                path += "/" + part
                _trust_ancestor(self.bindings.ancestors, path, os.fstat(fd))
            info = os.fstat(fd)
            need(stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode))
                 == (pin.device, pin.inode, pin.uid, pin.mode), "directory_pin_changed")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _budget(self, call):
        now = self._clock()
        need(type(now) in {int, float} and math.isfinite(now)
             and type(call.deadline) in {int, float} and math.isfinite(call.deadline)
             and now < call.deadline, "deadline_exceeded")

    def _check(self, scope, call, *, lease=True):
        need(os.getpid() == self._pid and not self._closed, "wrong_process_or_closed")
        need(not self._lost, "ownership_or_journal_lost")
        need(type(scope) is Scope and scope == self.scope and type(call) is Call
             and call.transaction_id == self._tx, "call_binding_mismatch")
        self._budget(call)
        if lease:
            need(self._lease_fd is not None, "lease_required")
        try:
            for key, pin in self._pins().items():
                fd = self._open_directory(pin)
                os.close(fd)
                need(identity(os.fstat(self._dirs[key])) == f"{pin.device}:{pin.inode}", "directory_pin_changed")
            self._check_lock_path()
        except (OSError, Hold):
            self._lost = True
            raise Hold("installation_path_changed") from None

    def _check_lock_path(self):
        pin = self.bindings.lock
        info = os.stat(pin.name, dir_fd=self._dirs["lock"], follow_symlinks=False)
        need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and (info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode))
             == (pin.device, pin.inode, pin.uid, pin.mode), "lock_path_changed")

    @boundary
    def acquire(self, scope, call):
        self._check(scope, call, lease=False)
        need(self._lease_fd is None, "lease_already_held")
        pin = self.bindings.lock
        fd = self._track(os.open(pin.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                                 dir_fd=self._dirs["lock"]))
        try:
            need(identity(os.fstat(fd)) == scope.lock_identity, "lock_path_changed")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy() from None
            self._check_lock_path()
            self._budget(call)
            self._lease = Lease(scope.installation_id, scope.lock_identity, secrets.token_hex(24))
            self._lease_fd = fd
            return self._lease
        except BaseException:
            self._close_fd(fd)
            raise

    @boundary
    def release(self, scope, call, lease):
        # Release our fd even after foreign control state / an expired deadline.
        need(os.getpid() == self._pid and not self._closed and scope == self.scope
             and type(call) is Call and call.transaction_id == self._tx
             and self._lease is not None and lease == self._lease, "lease_mismatch")
        try:
            self._check_lock_path()
        finally:
            self._close_fd(self._lease_fd)
            self._lease_fd = self._lease = None

    def _read_file(self, name, directory, maximum):
        before = os.stat(name, dir_fd=directory, follow_symlinks=False)
        need(stat.S_ISREG(before.st_mode), "regular_file_required")
        fd = self._track(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                                 dir_fd=directory))
        try:
            info = os.fstat(fd)
            need(identity(info) == identity(before) and stat.S_ISREG(info.st_mode)
                 and info.st_nlink == 1 and info.st_uid == os.geteuid()
                 and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= maximum, "regular_file_required")
            data = bytearray()
            while len(data) <= maximum:
                part = os.read(fd, min(8192, maximum + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
            after = os.fstat(fd)
            path = os.stat(name, dir_fd=directory, follow_symlinks=False)
            need(len(data) <= maximum and len(data) == info.st_size
                 and identity(path) == identity(info)
                 and (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                 == (info.st_size, info.st_mtime_ns, info.st_ctime_ns), "file_changed_or_oversize")
            return bytes(data), identity(info), fd
        except BaseException:
            self._close_fd(fd)
            raise

    def _raw_entry(self, resource):
        directory = self._dirs[resource]
        if resource == "dropin":
            data, ident, fd = self._read_file("20-release.conf", directory, MAX_DROPIN)
            return (_digest(data), ident), fd
        fd = self._track(os.open("current", os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory))
        try:
            info = os.fstat(fd)
            value = os.readlink("current", dir_fd=directory)
            path = os.stat("current", dir_fd=directory, follow_symlinks=False)
            need(stat.S_ISLNK(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                 and identity(path) == identity(info) and _path(value), "current_symlink_required")
            return (value, identity(info)), fd
        except BaseException:
            self._close_fd(fd)
            raise

    @boundary
    def capture_controls(self, scope, call):
        self._check(scope, call, lease=False)
        if self._lease_fd is not None:
            self._integrity()
        try:
            for resource in ("current", "dropin"):
                pair, fd = self._raw_entry(resource)
                try:
                    accepted = self._accepted[resource]
                    if pair != (accepted.value, accepted.identity):
                        prepared = self._latest.get(resource)
                        need(self._lease_fd is not None and prepared is not None and prepared.durable,
                             "foreign_control_entry")
                        replacement = _entry(prepared.operation["replacement"])
                        need(pair == (replacement.value, replacement.identity), "foreign_control_entry")
                        self._accepted[resource] = replacement
                    if resource not in self._anchors:
                        self._anchors[resource] = fd
                        fd = None
                finally:
                    if fd is not None:
                        self._close_fd(fd)
            self._budget(call)
            return Controls(self._accepted["current"], self._accepted["dropin"], scope.lock_identity)
        except (OSError, Hold):
            self._lost = True
            raise Hold("control_ownership_lost") from None

    def _guard(self, scope, call):
        need(type(call.expected_native) is Native, "expected_native_required")
        try:
            actual = self._guard_fn(scope, call)
            need(type(actual) is Native and actual == call.expected_native, "full_native_changed")
            controls = self.capture_controls(scope, call)
            need((actual.current, actual.dropin, actual.lock_identity)
                 == (controls.current, controls.dropin, controls.lock_identity), "guard_controls_mismatch")
            self._budget(call)
        except Exception:
            self._lost = True
            raise Hold("full_native_guard_failed") from None

    def _validate_document(self, doc):
        keys = {"version", "installation_id", "control_source_sha", "boot_epoch", "transaction_id",
                "scope_digest", "context", "phase", "sequence", "native", "pending_entries",
                "primary_code", "operations", "previous_terminal_sha256"}
        need(type(doc) is dict and set(doc) == keys and type(doc["version"]) is int
             and doc["version"] == 1 and doc["installation_id"] == self.scope.installation_id
             and doc["control_source_sha"] == self.scope.control_source_sha
             and doc["boot_epoch"] == self.binding.boot_epoch and _sha(doc["transaction_id"])
             and _sha(doc["scope_digest"]) and doc["phase"] in PHASES
             and type(doc["sequence"]) is int and 1 <= doc["sequence"] <= MAX_SEQUENCE,
             "journal_schema_or_epoch")
        self._validate_context(doc["context"])
        need(doc["transaction_id"] == _digest((doc["installation_id"] + ":" + doc["context"]["grant_id"]).encode()),
             "journal_transaction_binding")
        _native(doc["native"])
        need(doc["primary_code"] is None or _id(doc["primary_code"]), "journal_primary")
        need(doc["previous_terminal_sha256"] is None or _sha(doc["previous_terminal_sha256"]), "journal_previous")
        pending = doc["pending_entries"]
        need(type(pending) is list and len(pending) <= 1, "journal_pending")
        for pair in pending:
            need(type(pair) is list and len(pair) == 2 and pair[0] in {"current", "dropin"}
                 and type(pair[1]) is str and 0 < len(pair[1]) <= 512, "journal_pending")
        operations = doc["operations"]
        need(type(operations) is list and len(operations) <= MAX_OPERATIONS, "journal_operations")
        seen, actions, replacements = set(), set(), set()
        for op in operations:
            need(type(op) is dict and set(op) == {"action", "resource", "temp", "previous", "replacement", "expected_native", "state"}
                 and op["resource"] in {"current", "dropin"} and op["action"] in INTENTS
                 and INTENTS[op["action"]][0] == op["resource"]
                 and type(op["temp"]) is str and re.fullmatch(r"\.release-[a-z0-9-]{1,110}", op["temp"])
                 and op["temp"] not in seen and op["state"] in {"intent", "applied", "unused"}, "journal_operation")
            seen.add(op["temp"])
            _entry(op["previous"])
            replacement = _entry(op["replacement"])
            need(replacement.owner == doc["transaction_id"] and op["action"] not in actions
                 and replacement.identity not in replacements, "journal_operation_owner")
            actions.add(op["action"])
            replacements.add(replacement.identity)
            _native(op["expected_native"])
        if doc["phase"] in TERMINAL:
            need(not pending, "terminal_pending")

    def _names(self):
        names = []
        with os.scandir(self._dirs["state"]) as entries:
            for item in entries:
                names.append(item.name)
                need(len(names) <= 2, "journal_residue")
        return names

    def _load(self):
        names = self._names()
        need(len(names) <= 1 and all(n == JOURNAL for n in names), "journal_residue")
        if not names:
            return None, None
        data, ident, fd = self._read_file(JOURNAL, self._dirs["state"], MAX_JOURNAL)
        try:
            doc = json.loads(data, object_pairs_hook=_pairs,
                             parse_constant=lambda _: (_ for _ in ()).throw(Hold("journal_constant")))
            self._validate_document(doc)
            return doc, (ident, _digest(data))
        finally:
            self._close_fd(fd)

    def _integrity(self):
        try:
            doc, stamp = self._load()
            need(stamp == self._stamp, "journal_changed")
            if self._doc is not None:
                need(doc == self._doc, "journal_changed")
        except (OSError, Hold, ValueError, TypeError, RecursionError):
            self._lost = True
            raise Hold("journal_integrity_lost") from None

    @boundary
    def pending(self, scope, call):
        self._check(scope, call)
        need(not self._checked, "pending_already_checked")
        try:
            doc, self._stamp = self._load()
            self._checked = True
            if doc is None:
                return False
            if doc["phase"] not in TERMINAL:
                self._lost = True
                return True
            need(doc["native"] == asdict(scope.baseline), "terminal_baseline_mismatch")
            self._previous_terminal = self._stamp[1]
            return False
        except (OSError, Hold, ValueError, TypeError, RecursionError):
            self._lost = True
            raise Hold("pending_journal_hold") from None

    def _write_document(self, doc, call):
        self._check(self.scope, call)
        self._validate_document(doc)
        data = _json(doc)
        need(len(data) <= MAX_JOURNAL, "journal_too_large")
        self._integrity()
        name = ".journal-" + secrets.token_hex(16)
        fd = self._track(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=self._dirs["state"]))
        replaced = False
        try:
            self._write_all(fd, data)
            os.fsync(fd)
            self._budget(call)
            self._check(self.scope, call)
            self._integrity_before_replace(name)
            os.replace(name, JOURNAL, src_dir_fd=self._dirs["state"], dst_dir_fd=self._dirs["state"])
            replaced = True
            os.fsync(self._dirs["state"])
            self._doc = doc
            self._stamp = (identity(os.fstat(fd)), _digest(data))
        except BaseException:
            # A lost replace/fsync acknowledgement cannot become a fresh permit.
            self._lost = True
            if not replaced:
                try:
                    os.unlink(name, dir_fd=self._dirs["state"])
                except OSError:
                    pass
            raise
        finally:
            self._close_fd(fd)

    def _integrity_before_replace(self, our_temp):
        names = self._names()
        need(set(names) == ({our_temp} | ({JOURNAL} if self._stamp is not None else set())), "journal_residue")
        if self._stamp is not None:
            data, ident, fd = self._read_file(JOURNAL, self._dirs["state"], MAX_JOURNAL)
            self._close_fd(fd)
            need((ident, _digest(data)) == self._stamp, "journal_changed")

    @staticmethod
    def _write_all(fd, data):
        offset = 0
        while offset < len(data):
            written = os.write(fd, data[offset:])
            need(written > 0, "short_write")
            offset += written

    def _prepare(self, action, scope, call):
        self._check(scope, call)
        resource, restore = INTENTS[action]
        need(len(self._prepared) < MAX_OPERATIONS and not any(p.operation["action"] == action for p in self._prepared),
             "operation_repeated")
        current = self._accepted[resource]
        if restore:
            need(current.owner == self._tx, "restore_not_owned")
        target = (getattr(scope.baseline, resource).value if restore else
                  scope.candidate_target if resource == "current" else scope.candidate_dropin_digest)
        name = ".release-" + self._tx[:16] + "-" + resource + "-" + secrets.token_hex(12)
        directory = self._dirs[resource]
        if resource == "current":
            os.symlink(target, name, dir_fd=directory)
            fd = self._track(os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory))
        else:
            data = self.binding.baseline_dropin if restore else self.binding.candidate_dropin
            fd = self._track(os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                     0o600, dir_fd=directory))
            self._write_all(fd, data)
            os.fsync(fd)
        os.fsync(directory)
        replacement = Entry(target, identity(os.fstat(fd)), self._tx)
        op = {"action": action, "resource": resource, "temp": name, "previous": asdict(current),
              "replacement": asdict(replacement), "expected_native": asdict(call.expected_native), "state": "intent"}
        prepared = _Prepared(op, fd)
        self._prepared.append(prepared)
        self._latest[resource] = prepared
        return prepared

    @boundary
    def record(self, scope, call, event):
        self._check(scope, call)
        need(self._checked and type(event) is JournalEvent and event.transaction_id == self._tx
             and event.phase in PHASES and event.native == call.expected_native
             and call.stage == "journal." + event.phase, "journal_event_mismatch")
        self._guard(scope, call)
        if self._doc is None:
            need(event.phase == "prepared", "prepared_required")
            doc = {"version": 1, "installation_id": scope.installation_id,
                   "control_source_sha": scope.control_source_sha, "boot_epoch": self.binding.boot_epoch,
                   "transaction_id": self._tx, "scope_digest": scope_fingerprint(scope), "context": self._context,
                   "sequence": 0, "operations": [],
                   "previous_terminal_sha256": getattr(self, "_previous_terminal", None)}
        else:
            need(self._doc["phase"] not in TERMINAL and event.phase != "prepared", "transaction_finished")
            doc = json.loads(_json(self._doc))
        prepared = None
        if event.phase in INTENTS:
            resource, restore = INTENTS[event.phase]
            target = (getattr(scope.baseline, resource).value if restore else
                      scope.candidate_target if resource == "current" else scope.candidate_dropin_digest)
            need(event.pending_entries == ((resource, target),), "intent_target_mismatch")
            prepared = self._prepare(event.phase, scope, call)
            doc["operations"].append(prepared.operation.copy())
        if event.phase in TERMINAL:
            expected = scope.candidate_loaded if event.phase == "committed" else scope.baseline.loaded
            need(event.native.loaded == expected and event.native.running_sha == expected.release_sha,
                 "terminal_native_mismatch")
            wanted = ((scope.candidate_target, scope.candidate_dropin_digest) if event.phase == "committed"
                      else (scope.baseline.current.value, scope.baseline.dropin.value))
            need((event.native.current.value, event.native.dropin.value) == wanted, "terminal_controls_mismatch")
            self._discard_unused(doc)
        doc.update(phase=event.phase, sequence=doc["sequence"] + 1, native=asdict(event.native),
                   pending_entries=[list(p) for p in event.pending_entries], primary_code=event.primary_code)
        self._write_document(doc, call)
        if prepared is not None:
            prepared.durable = True

    def _discard_unused(self, doc):
        for prepared in self._prepared:
            op = prepared.operation
            directory = self._dirs[op["resource"]]
            try:
                info = os.stat(op["temp"], dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if identity(info) != op["replacement"]["identity"]:
                self._lost = True
                raise Hold("temp_taken_over")
            os.unlink(op["temp"], dir_fd=directory)
            os.fsync(directory)
            for item in doc["operations"]:
                if item["temp"] == op["temp"]:
                    item["state"] = "unused"

    def _apply(self, resource, restore, scope, call):
        self._check(scope, call)
        self._guard(scope, call)
        action = ("restore_" if restore else "set_") + resource + "_intent"
        prepared = self._latest.get(resource)
        need(prepared is not None and prepared.durable and self._doc["phase"] == action
             and prepared.operation["action"] == action, "durable_intent_required")
        op = prepared.operation
        need(self._accepted[resource] == _entry(op["previous"]), "operation_epoch_changed")
        if restore:
            need(self._accepted[resource].owner == self._tx, "restore_not_owned")
        directory = self._dirs[resource]
        try:
            info = os.stat(op["temp"], dir_fd=directory, follow_symlinks=False)
            valid = identity(info) == op["replacement"]["identity"] == identity(os.fstat(prepared.fd))
            if resource == "current":
                valid = valid and stat.S_ISLNK(info.st_mode) and info.st_nlink == 1
                valid = valid and os.readlink(op["temp"], dir_fd=directory) == op["replacement"]["value"]
            else:
                data, ident, fd = self._read_file(op["temp"], directory, MAX_DROPIN)
                self._close_fd(fd)
                valid = valid and ident == op["replacement"]["identity"] and _digest(data) == op["replacement"]["value"]
            need(valid, "temp_taken_over")
        except (OSError, Hold):
            self._lost = True
            raise Hold("temp_taken_over") from None
        self._guard(scope, call)
        self._budget(call)
        os.replace(op["temp"], "current" if resource == "current" else "20-release.conf",
                   src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
        # Actual replacement is recognizable from the already durable intent,
        # even if replace/fsync/this applied receipt raises after its effect.
        self.capture_controls(scope, call)
        doc = json.loads(_json(self._doc))
        for item in doc["operations"]:
            if item["temp"] == op["temp"]:
                item["state"] = "applied"
        doc["sequence"] += 1
        self._write_document(doc, call)

    @boundary
    def set_current(self, scope, call):
        self._apply("current", False, scope, call)

    @boundary
    def set_dropin(self, scope, call):
        self._apply("dropin", False, scope, call)

    @boundary
    def restore_current(self, scope, call):
        self._apply("current", True, scope, call)

    @boundary
    def restore_dropin(self, scope, call):
        self._apply("dropin", True, scope, call)

    def close(self):
        # No unlink, journal retirement or control restore on object disposal.
        for fd in tuple(self._fds):
            self._close_fd(fd)
        self._closed = True
        self._lease_fd = self._lease = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
