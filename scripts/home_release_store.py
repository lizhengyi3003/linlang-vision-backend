"""NP1: borrowed checked C4a lease + one preinstalled operation catalog.

No catalog initialization/rollover, installer, default HOME, manager action or
authority issuer. Opening a valid preinstalled epoch durably claims it once.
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
import threading
import weakref

from scripts.home_release_posix import DirectoryPin, PosixPorts
from scripts.home_release_systemd import (Armed, Correlation, FilePin, OperationIntent,
    OperationState, fingerprint, open_directory, strict_json)
from scripts.home_release_transaction import Call, Lease, Loaded, Scope, UNIT, scope_fingerprint


MAX_BYTES = 65536
MAX_OPERATIONS = 4
MAX_HISTORY = 64
NAMESPACE = "manager-operations"
CATALOG = "catalog.json"
CLAIM = "lease-claim.json"
REVIEWED_C4A_BLOB = "e1bee4416a922f0d55d20670cbb6ead4e42be39e"
_CHECK = PosixPorts._check
_INTEGRITY = PosixPorts._integrity
_LOAD = PosixPorts._load
_GUARDS = weakref.WeakKeyDictionary()
_LIVE = weakref.WeakSet()


class Hold(ValueError):
    """Constant codes only, never filesystem/lease/record content."""


def need(value, code):
    if not value:
        raise Hold(code)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def hex_value(value, size=64):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{%d}" % size, value) is not None


def integer(value, low=0):
    return type(value) is int and low <= value < 2**64


def exact_object(value, cls):
    need(type(value) is dict and set(value) == set(cls.__dataclass_fields__), "record_shape")
    return cls(**value)


def guarded(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        held = False
        try:
            need(not self._lost, "permanent_hold")
            held = self._mutex.acquire(blocking=False)
            need(held, "store_reentry")
            return method(self, *args, **kwargs)
        except (Exception, KeyboardInterrupt):
            self._lost = True
            guard = getattr(self, "_guard", None)
            if guard is not None:
                guard._lost = True
            raise Hold("store_hold") from None
        finally:
            if held:
                self._mutex.release()
    return invoke


@dataclass(frozen=True)
class JournalPredecessor:
    identity: str
    sha256: str
    phase: str
    transaction_id: str


class _CheckedLease:
    def __init__(self, port, lease, scope, call):
        need(type(port) is PosixPorts and type(lease) is Lease and type(scope) is Scope,
             "actual_c4a_lease_required")
        self._port = weakref.ref(port)
        self._lease, self.scope, self._pid = lease, scope, os.getpid()
        self._fd, self._lost, self._last = port._lease_fd, False, None
        self._store_bound = False
        self._bindings, self._binding = port.bindings, port.binding
        self._clock = port._clock
        _CHECK(port, scope, call)
        need(port._lease is lease and port._checked is True and port._doc is None
             and not port._prepared, "bind_after_pending_before_record")
        _INTEGRITY(port)
        doc, stamp = _LOAD(port)
        need(stamp == port._stamp and (doc is None or doc["phase"] in {"committed", "rolled_back"}),
             "predecessor_unresolved")
        self.predecessor = None if stamp is None else JournalPredecessor(
            stamp[0], stamp[1], doc["phase"], doc["transaction_id"])
        self.transaction_id = call.transaction_id
        self.transaction_context_digest = digest(canonical(port._context))
        self._check_fd(port)

    def _check_fd(self, port):
        need(port._lease is self._lease and port._lease_fd == self._fd
             and type(self._fd) is int, "lease_replaced")
        info = os.fstat(self._fd)
        pin = self._bindings.lock
        need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and (info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode)) ==
                 (pin.device, pin.inode, pin.uid, pin.mode), "borrowed_fd_changed")

    def __call__(self, scope, call):
        try:
            need(not self._lost and os.getpid() == self._pid, "permanent_hold")
            port = self._port()
            need(port is not None and _GUARDS.get(port) is self and type(call) is Call and scope == self.scope
                 and call.transaction_id == self.transaction_id
                 and port.bindings is self._bindings and port.binding is self._binding
                 and digest(canonical(port._context)) == self.transaction_context_digest,
                 "lease_context_changed")
            _CHECK(port, scope, call)  # The fixed reviewed lease=True facet, never capture_controls.
            self._check_fd(port)
            _INTEGRITY(port)  # Read-only original C4a journal association, including pending checks.
            now = self._clock()
            need(type(now) in {int, float} and math.isfinite(now)
                 and (self._last is None or now >= self._last) and now < call.deadline,
                 "deadline_or_clock")
            self._last = now
            return True
        except (Exception, KeyboardInterrupt):
            self._lost = True
            raise Hold("checked_lease_hold") from None


def bind_checked_guard(port, lease, scope, call):
    """Borrow actual acquire identity after pending(False), before first record.

    Rebinding the same port never clears an observed HOLD. No fd is duplicated,
    closed, flocked or released by this bridge. No callback supplies fake proof.
    """
    try:
        need(type(port) is PosixPorts, "actual_c4a_lease_required")
        old = _GUARDS.get(port)
        if old is not None:
            need(old._lease is lease and old.scope == scope, "lease_rebind")
            old(scope, call)
            return old
        guard = _CheckedLease(port, lease, scope, call)
        _GUARDS[port] = guard
        guard(scope, call)
        return guard
    except (Exception, KeyboardInterrupt):
        old = _GUARDS.get(port) if type(port) is PosixPorts else None
        if old is not None:
            old._lost = True
        raise Hold("checked_lease_binding_failed") from None


@dataclass(frozen=True)
class PriorEpoch:
    epoch: str
    transaction_id: str
    outcome: str
    c3_terminal_sha256: str
    operation_catalog_sha256: str


@dataclass(frozen=True)
class StoreBindings:
    namespace: DirectoryPin
    initial_catalog: FilePin
    namespace_id: str
    active_epoch: str
    platform_digest: str
    history: tuple[PriorEpoch, ...]


def validate_records(records, scope, transaction_id, platform_digest):
    need(type(records) is tuple and len(records) <= MAX_OPERATIONS, "record_limit")
    seen = set()
    for index, row in enumerate(records):
        need(type(row) is OperationState and type(row.intent) is OperationIntent
             and type(row.armed) is Armed, "record_type")
        i, a = row.intent, row.armed
        need(all(type(value) is str for value in (i.transaction_id, i.scope_digest, i.platform_digest,
                 i.nonce, i.action, i.before_digest)) and type(row.phase) is str, "record_scalar_type")
        need(i.transaction_id == transaction_id and i.scope_digest == scope_fingerprint(scope)
             and i.platform_digest == platform_digest and hex_value(i.nonce) and i.nonce not in seen
             and i.action in {"reload", "restart"} and hex_value(i.before_digest)
             and type(i.target) is Loaded and i.target in {scope.baseline.loaded, scope.candidate_loaded}
             and all(type(value) is str for value in asdict(i.target).values())
             and type(i.deadline) in {int, float} and math.isfinite(i.deadline) and i.deadline > 0,
             "intent_invalid")
        seen.add(i.nonce)
        need(type(a.intent_digest) is str and a.intent_digest == fingerprint(i) and type(a.manager_owner) is str
             and re.fullmatch(r":[0-9]+\.[0-9]+", a.manager_owner)
             and type(a.boot_id) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", a.boot_id)
             and a.monitoring_ready is True and a.exclusive is True and hex_value(a.proof_id),
             "armed_invalid")
        need(row.phase in {"intent", "settled", "uncertain"}
             and (index == len(records)-1 or row.phase == "settled"), "record_phase")
        if row.phase != "settled":
            need(row.after_digest is None and row.correlation is None, "pending_shape")
            continue
        c = row.correlation
        need(hex_value(row.after_digest) and type(c) is Correlation
             and all(type(value) is str for value in (c.intent_digest, c.armed_digest, c.before_digest,
                     c.after_digest, c.manager_owner, c.boot_id, c.unit, c.action, c.proof_id))
             and (c.intent_digest, c.armed_digest, c.before_digest, c.after_digest,
                  c.manager_owner, c.boot_id, c.unit, c.action) ==
                 (fingerprint(i), fingerprint(a), i.before_digest, row.after_digest,
                  a.manager_owner, a.boot_id, UNIT, i.action)
             and c.settled is True and c.exclusive is True and c.coalesced is False
             and hex_value(c.proof_id)
             and ((i.action == "reload" and c.job_id is None)
                  or (i.action == "restart" and integer(c.job_id, 1) and c.job_id < 2**32)),
             "correlation_invalid")


def decode_records(value):
    need(type(value) is list and len(value) <= MAX_OPERATIONS, "record_limit")
    records = []
    for raw in value:
        row = exact_object(raw, OperationState)
        intent = exact_object(row.intent, OperationIntent)
        target = exact_object(intent.target, Loaded)
        intent = OperationIntent(**{**asdict(intent), "target": target})
        armed = exact_object(row.armed, Armed)
        corr = None if row.correlation is None else exact_object(row.correlation, Correlation)
        records.append(OperationState(intent, armed, row.phase, row.after_digest, corr))
    return tuple(records)


@dataclass(frozen=True)
class _Stamp:
    device: int
    inode: int
    uid: int
    mode: int
    size: int
    mtime: int
    ctime: int
    sha256: str


def file_stamp(info, data):
    need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == len(data)
         and stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == os.geteuid(), "catalog_not_private_regular")
    return _Stamp(info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode), info.st_size,
                  info.st_mtime_ns, info.st_ctime_ns, digest(data))


class OperationStore:
    """One active, independently preinstalled catalog; no empty-store fallback.

    The C4a state directory remains journal-only. This namespace has a fixed
    location below its checked lock parent, so a new tx cannot select a new path.
    All supplied metadata/pins require external trusted provenance.
    """
    def __init__(self, bindings, checked_guard, call):
        self._lost, self._closed, self._pid = False, False, os.getpid()
        self._mutex = threading.Lock()
        self._fds, self._dir, self._head = set(), None, None
        self._claim_stamp = self._claim_bytes = self._claim_fd = None
        _LIVE.add(self)
        self._guard = checked_guard if type(checked_guard) is _CheckedLease else None
        try:
            need(self._guard is not None, "actual_checked_guard_required")
            port = self._guard._port()
            need(port is not None and _GUARDS.get(port) is self._guard, "registered_guard_required")
            need(not self._guard._store_bound, "store_already_bound_for_lease")
            self._guard._store_bound = True
            self.scope, self.bindings = self._guard.scope, bindings
            self._guard(self.scope, call)
            self._validate_bindings(port)
            self._context = self._make_context()
            self._dir = self._track(self._open_namespace())
            self._scan()
            data, stamp, fd = self._read_file(CATALOG, call)
            self._head = fd
            pin = bindings.initial_catalog
            need((stamp.device, stamp.inode, stamp.uid, stamp.mode, stamp.sha256) ==
                 (pin.device, pin.inode, pin.uid, pin.mode, pin.sha256), "initial_catalog_pin")
            rows = self._decode(data)
            need(rows == (), "previous_operation_epoch_requires_reconciliation")
            self._rows, self._stamp = rows, stamp
            self._claim_once(call)
            self._current(call)
            self._check(self.scope, call)
        except (Exception, KeyboardInterrupt):
            self._lost = True
            if self._guard is not None:
                self._guard._lost = True
            self.close()
            raise Hold("store_binding_failed") from None

    def _track(self, fd):
        self._fds.add(fd)
        return fd

    def _close_fd(self, fd):
        if fd in self._fds:
            self._fds.remove(fd)
            os.close(fd)

    def close(self):
        # Only our own directory/catalog anchors, never the borrowed C4a lease.
        for fd in list(self._fds):
            try:
                self._close_fd(fd)
            except OSError:
                pass
        self._closed = True

    def __del__(self):
        self.close()

    def _validate_bindings(self, port):
        b = self.bindings
        need(type(b) is StoreBindings and type(b.namespace) is DirectoryPin
             and type(b.initial_catalog) is FilePin, "explicit_store_bindings_required")
        directory, pin = b.namespace, b.initial_catalog
        need(directory.path == port.bindings.lock.parent.path + "/" + NAMESPACE
             and directory.path not in {port.bindings.state.path, port.bindings.current_parent.path,
                                        port.bindings.dropin_parent.path}
             and all(not directory.path.startswith(root + "/") and directory.path != root
                     for root in (self.scope.baseline.current.value, self.scope.candidate_target)),
             "fixed_namespace_required")
        need(all(integer(x) for x in (directory.device, directory.inode, directory.uid, directory.mode))
             and directory.inode > 0 and directory.uid == os.geteuid() and directory.mode == 0o700
             and directory.device == port.bindings.lock.parent.device, "private_namespace_required")
        need(pin.path == directory.path + "/" + CATALOG
             and all(integer(x) for x in (pin.device, pin.inode, pin.uid, pin.mode))
             and pin.device == directory.device and pin.inode > 0 and pin.uid == os.geteuid()
             and pin.mode == 0o600 and hex_value(pin.sha256)
             and all(hex_value(x) for x in (b.namespace_id, b.active_epoch, b.platform_digest)),
             "catalog_pin_required")
        need(type(b.history) is tuple and len(b.history) <= MAX_HISTORY, "approved_history_required")
        epochs, transactions = set(), set()
        for item in b.history:
            need(type(item) is PriorEpoch
                 and all(hex_value(x) for x in (item.epoch, item.transaction_id, item.c3_terminal_sha256,
                                               item.operation_catalog_sha256))
                 and item.outcome in {"committed", "rolled_back"}
                 and item.epoch not in epochs and item.transaction_id not in transactions
                 and item.epoch != b.active_epoch and item.transaction_id != self._guard.transaction_id,
                 "history_unresolved_or_invalid")
            epochs.add(item.epoch)
            transactions.add(item.transaction_id)
        old = self._guard.predecessor
        need((old is None and not b.history) or
             (old is not None and bool(b.history) and b.history[-1].c3_terminal_sha256 == old.sha256
              and b.history[-1].transaction_id == old.transaction_id
              and b.history[-1].outcome == old.phase), "predecessor_index_unlinked")

    def _make_context(self):
        b = self.bindings
        return {"version": 1, "c4a_blob": REVIEWED_C4A_BLOB,
                "installation_id": self.scope.installation_id,
                "control_source_sha": self.scope.control_source_sha,
                "scope_digest": scope_fingerprint(self.scope),
                "transaction_id": self._guard.transaction_id,
                "transaction_context_digest": self._guard.transaction_context_digest,
                "boot_epoch": self._guard._binding.boot_epoch,
                "lock_identity": self.scope.lock_identity,
                "namespace_id": b.namespace_id, "active_epoch": b.active_epoch,
                "platform_digest": b.platform_digest,
                "predecessor": None if self._guard.predecessor is None else asdict(self._guard.predecessor),
                "history": [asdict(item) for item in b.history], "unresolved": []}

    def _envelope(self, records):
        return {**self._context, "records": [asdict(row) for row in records]}

    def _decode(self, data):
        raw = strict_json(data, MAX_BYTES)
        need(type(raw) is dict and type(raw.get("version")) is int and raw["version"] == 1,
             "catalog_schema")
        rows = decode_records(raw.get("records"))
        validate_records(rows, self.scope, self._guard.transaction_id, self.bindings.platform_digest)
        expected = self._envelope(rows)
        need(raw == expected and data == canonical(expected), "catalog_index_or_context_changed")
        return rows

    def _open_namespace(self):
        port = self._guard._port()
        need(port is not None, "lease_owner_gone")
        fd = open_directory(self.bindings.namespace.path, port.bindings.ancestors)
        try:
            info = os.fstat(fd)
            pin = self.bindings.namespace
            need((info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode)) ==
                 (pin.device, pin.inode, pin.uid, pin.mode), "namespace_changed")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _check(self, scope, call):
        need(not self._closed and not self._lost and self._pid == os.getpid(), "closed_or_foreign_process")
        need(self._guard(scope, call) is True, "checked_lease_required")
        fd = self._open_namespace()
        try:
            info = os.fstat(fd)
            held = os.fstat(self._dir)
            need((info.st_dev, info.st_ino) == (held.st_dev, held.st_ino), "namespace_anchor_changed")
        finally:
            os.close(fd)
        if self._claim_stamp is not None:
            data, stamp, fd = self._read_file(CLAIM, call)
            try:
                need(data == self._claim_bytes and stamp == self._claim_stamp
                     and file_stamp(os.fstat(self._claim_fd), data) == self._claim_stamp,
                     "epoch_claim_changed")
            finally:
                self._close_fd(fd)

    def _claim_once(self, call):
        # Preinstalled catalog is not enough: a successful read-only bind must
        # leave durable evidence, so restarting cannot erase an observed HOLD.
        data = canonical({"version": 1, "namespace_id": self.bindings.namespace_id,
                          "active_epoch": self.bindings.active_epoch,
                          "transaction_id": self._guard.transaction_id,
                          "scope_digest": scope_fingerprint(self.scope),
                          "initial_catalog_sha256": self.bindings.initial_catalog.sha256,
                          "session_id": secrets.token_hex(32)})
        self._check(self.scope, call)
        fd = self._track(os.open(CLAIM, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=self._dir))
        offset = 0
        while offset < len(data):
            self._check(self.scope, call)
            count = os.write(fd, data[offset:])
            need(type(count) is int and 0 < count <= len(data) - offset, "claim_write_failed")
            offset += count
        self._check(self.scope, call)
        os.fsync(fd)
        expected = file_stamp(os.fstat(fd), data)
        self._check(self.scope, call)
        os.fsync(self._dir)
        self._check(self.scope, call)
        check, stamp, anchor = self._read_file(CLAIM, call)
        need(check == data and stamp == expected, "claim_readback_failed")
        self._claim_bytes, self._claim_stamp, self._claim_fd = data, stamp, anchor
        self._close_fd(fd)

    def _scan(self, staging=None):
        names = set()
        with os.scandir(self._dir) as entries:
            for count, entry in enumerate(entries, 1):
                need(count <= 3, "catalog_residue")
                names.add(entry.name)
        expected = {CATALOG}
        if self._claim_stamp is not None:
            expected.add(CLAIM)
        if staging is not None:
            expected.add(staging)
        need(names == expected, "catalog_residue")

    def _read_file(self, name, call):
        self._guard(self.scope, call)
        before = os.stat(name, dir_fd=self._dir, follow_symlinks=False)
        need(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and 0 < before.st_size <= MAX_BYTES
             and before.st_uid == os.geteuid() and stat.S_IMODE(before.st_mode) == 0o600,
             "catalog_not_private_regular")
        fd = self._track(os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 dir_fd=self._dir))
        try:
            opened = os.fstat(fd)
            need((before.st_dev, before.st_ino) == (opened.st_dev, opened.st_ino), "catalog_open_race")
            buffer = bytearray()
            while len(buffer) <= MAX_BYTES:
                self._guard(self.scope, call)
                block = os.read(fd, min(8192, MAX_BYTES + 1 - len(buffer)))
                if not block:
                    break
                buffer.extend(block)
            data = bytes(buffer)
            need(0 < len(data) <= MAX_BYTES, "catalog_size")
            stamp = file_stamp(os.fstat(fd), data)
            need(stamp == file_stamp(before, data)
                 and stamp == file_stamp(os.stat(name, dir_fd=self._dir, follow_symlinks=False), data),
                 "catalog_read_race")
            self._guard(self.scope, call)
            return data, stamp, fd
        except BaseException:
            self._close_fd(fd)
            raise

    def _current(self, call, staging=None):
        self._scan(staging)
        data, stamp, fd = self._read_file(CATALOG, call)
        try:
            need(stamp == self._stamp and file_stamp(os.fstat(self._head), data) == self._stamp,
                 "catalog_external_change")
            rows = self._decode(data)
            need(rows == self._rows, "catalog_record_change")
            return rows
        finally:
            self._close_fd(fd)

    @guarded
    def read(self, scope, call):
        self._check(scope, call)
        rows = self._current(call)
        self._check(scope, call)
        return rows

    def _transition(self, old, new, call):
        validate_records(old, self.scope, self._guard.transaction_id, self.bindings.platform_digest)
        validate_records(new, self.scope, self._guard.transaction_id, self.bindings.platform_digest)
        need(old == self._rows and new != old, "old_tuple_conflict")
        if len(new) == len(old) + 1:
            need(new[:-1] == old and (not old or old[-1].phase == "settled")
                 and new[-1].phase == "intent" and new[-1].intent.deadline == call.deadline
                 and call.stage in {new[-1].intent.action, "rollback." + new[-1].intent.action},
                 "intent_transition")
        else:
            need(bool(old) and len(new) == len(old) and new[:-1] == old[:-1]
                 and old[-1].phase == "intent" and new[-1].phase in {"settled", "uncertain"}
                 and new[-1].intent == old[-1].intent and new[-1].armed == old[-1].armed
                 and new[-1].intent.deadline == call.deadline
                 and call.stage in {old[-1].intent.action, "rollback." + old[-1].intent.action},
                 "completion_transition")

    @guarded
    def commit(self, scope, call, old, new):
        self._check(scope, call)
        self._current(call)
        self._transition(old, new, call)
        data = canonical(self._envelope(new))
        need(len(data) <= MAX_BYTES, "catalog_size")
        staging = "pending-" + secrets.token_hex(24) + ".json"
        fd = self._track(os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=self._dir))
        # No unlink cleanup on failure. Residue is evidence, never a retry signal.
        offset = 0
        while offset < len(data):
            self._check(scope, call)
            count = os.write(fd, data[offset:])
            need(type(count) is int and 0 < count <= len(data) - offset, "short_write_no_progress")
            offset += count
        self._check(scope, call)
        os.fsync(fd)
        written = file_stamp(os.fstat(fd), data)
        self._check(scope, call)
        self._current(call, staging)
        check, stamp, check_fd = self._read_file(staging, call)
        try:
            need(check == data and stamp == written, "staging_readback")
        finally:
            self._close_fd(check_fd)
        self._check(scope, call)
        os.replace(staging, CATALOG, src_dir_fd=self._dir, dst_dir_fd=self._dir)
        self._check(scope, call)
        os.fsync(self._dir)
        self._check(scope, call)
        self._scan()
        check, stamp, anchor = self._read_file(CATALOG, call)
        need(check == data and (stamp.device, stamp.inode) == (written.device, written.inode)
             and self._decode(check) == new, "catalog_final_readback")
        self._check(scope, call)
        self._rows, self._stamp, self._head = new, stamp, anchor
        self._close_fd(fd)
        if new[-1].phase == "uncertain":
            # Successfully persisted, but this epoch can never write again.
            self._lost = self._guard._lost = True


def _after_fork():
    for store in list(_LIVE):
        store._lost = True
        store.close()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)
