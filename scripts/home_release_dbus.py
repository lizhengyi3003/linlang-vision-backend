"""NP2 control-side D-Bus client/witness, gated by independent trusted providers.

No CLI, discovery, production grant provider, installer or default endpoint.
Importing this module never imports dbus_fast or allocates a bus connection.
"""
from dataclasses import asdict, dataclass, is_dataclass, replace
import asyncio
import hashlib
import importlib.metadata
import json
import math
import os
import queue
import re
import socket
import stat
import struct
import threading
import time

from scripts.home_release_transaction import Call, Scope, UNIT, scope_fingerprint
from scripts.home_release_systemd import (
    Armed, Budget, CommandResult, Correlation, Hold, Observation, OperationIntent,
    OperationState, UnitBindings, fingerprint as native_fingerprint, hex_string, integer, need,
    ManagerView, ProcessView, open_directory, safe_path, validate_bindings,
)
from scripts.home_release_posix import Controls
from scripts.home_release_store import OperationStore, _CheckedLease

SERVICE = "org.freedesktop.systemd1"
MANAGER = "/org/freedesktop/systemd1"
BROKER = "org.freedesktop.DBus"
BROKER_PATH = "/org/freedesktop/DBus"
JOB_PREFIX = MANAGER + "/job/"
MAX_EVENTS = 64
MAX_MESSAGE = 65536
MAX_OPERATIONS = 4
MAX_REPLY_PROFILES = 64
MATCHES = (
    "type='signal',sender='org.freedesktop.systemd1',path='/org/freedesktop/systemd1',interface='org.freedesktop.systemd1.Manager'",
    "type='signal',sender='org.freedesktop.DBus',path='/org/freedesktop/DBus',interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.freedesktop.systemd1'",
)


def fingerprint(value):
    if is_dataclass(value):
        return native_fingerprint(value)
    return hashlib.sha256(json.dumps(value, default=asdict, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True)
class DomainEvidence:
    """Value checked by a separately installed authority, NOT a bearer grant."""
    scope_digest: str
    transaction_id: str
    platform_digest: str
    manager_owner: str
    uid: int
    boot_id: str
    epoch: str
    actions: tuple[str, ...]
    unit_exclusive: bool
    manager_reload_exclusive: bool
    idle: bool
    expires_at: float
    proof_id: str


@dataclass(frozen=True)
class Settlement:
    causal_digest: str
    domain_proof_id: str
    epoch: str
    exclusive: bool
    coalesced: bool
    settled: bool
    proof_id: str


@dataclass(frozen=True)
class Reply:
    reply_serial: int
    sender: str
    signature: str
    body: tuple
    fds: int = 0
    kind: str = "method_return"


@dataclass(frozen=True)
class _ReplyProfile:
    sender: str
    signature: str
    member: str


@dataclass(frozen=True)
class Signal:
    sender: str
    path: str
    interface: str
    member: str
    signature: str
    body: tuple
    fds: int = 0


@dataclass(frozen=True)
class Causal:
    intent_digest: str
    nonce: str
    session_id: str
    epoch: str
    action: str
    manager_owner: str
    boot_id: str
    request_serial: int
    reply_serial: int
    job_id: int | None
    job_path: str | None
    events_digest: str
    before_digest: str
    after_digest: str


def _shape(value, depth=0):
    """Bound decoded data; not a pre-allocation limit on the external library."""
    need(depth < 8, "message_depth")
    if type(value) is str:
        need(len(value.encode("utf-8")) <= MAX_MESSAGE, "message_string_size")
        return len(value.encode("utf-8"))
    if type(value) in {int, bool}:
        need(type(value) is bool or -(2**63) <= value < 2**64, "message_integer_size")
        return 8
    need(type(value) is tuple and len(value) <= MAX_EVENTS, "message_shape")
    size = sum(_shape(x, depth + 1) for x in value)
    need(size <= MAX_MESSAGE, "message_size")
    return size


def _tuple(value):
    if type(value) is list:
        return tuple(_tuple(x) for x in value)
    return value


def _request_allowed(destination, path, interface, member, signature, body):
    if (destination, path, interface) == (BROKER, BROKER_PATH, BROKER):
        return ((member == "GetNameOwner" and signature == "s" and body == (SERVICE,))
                or (member == "GetConnectionUnixUser" and signature == "s" and len(body) == 1
                    and type(body[0]) is str and re.fullmatch(r":[0-9]+\.[0-9]+", body[0]) is not None)
                or (member == "AddMatch" and signature == "s" and body in [(x,) for x in MATCHES]))
    return ((destination.startswith(":") and path == MANAGER and interface == SERVICE + ".Manager")
            and ((member in {"Subscribe", "Reload"} and signature == "" and body == ())
                 or (member == "RestartUnit" and signature == "ss" and body == (UNIT, "fail"))))


class FastTransport:
    """Lazy exact-library adapter; an owned loop keeps monitoring during fsync.

    Only constructed AFTER G0/real lease/NP1 checks. Real adapter execution is a
    later qualification gate, not inferred from the private library fixtures.
    """
    def __init__(self, bindings, monotonic):
        need(importlib.metadata.version("dbus-fast") == "5.2.0", "control_library_version")
        from dbus_fast import Message, MessageType
        from dbus_fast.aio import MessageBus
        self.Message, self.MessageType, self.MessageBus = Message, MessageType, MessageBus
        self.b, self.clock = bindings, monotonic
        self.loop = asyncio.new_event_loop()
        self.events = queue.Queue(maxsize=MAX_EVENTS)
        self.error, self.bus, self.closed = None, None, False
        self._profiles, self._received = {}, set()
        self._unique_name = None
        self._recheck, self._call_deadline = None, None
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True,
                                       name="linlang-owned-control-bus")
        self.thread.start()

    def _fault(self, code):
        if self.error is None:
            self.error = code

    def bind_recheck(self, callback, deadline):
        # Provider owns this trusted callback; not a candidate/standalone grant.
        need(callable(callback) and not self.closed and self.error is None, "transport_guard_required")
        self._recheck, self._call_deadline = callback, deadline

    def _continuation(self, deadline):
        need(not self.closed and self.error is None and self.clock() < deadline, "transport_hold_or_deadline")
        if self._recheck is not None:
            need(deadline == self._call_deadline, "transport_call_deadline_changed")
            self._recheck()
        need(not self.closed and self.error is None and self.clock() < deadline, "transport_hold_or_deadline")

    def _profile(self, serial, sender, signature, member):
        need(integer(serial, 1, 2**32-1) and serial not in self._profiles
             and len(self._profiles) < MAX_REPLY_PROFILES, "reply_profile_limit_or_serial_reuse")
        self._profiles[serial] = _ReplyProfile(sender, signature, member)

    def _reply(self, msg):
        """Runs before the library's reply_serial router; never consumes a reply.

        Retain only bounded expected metadata and received serials, not raw frames.
        ERROR responses are operation failures, never accepted normal ACKs.
        """
        try:
            serial = msg.reply_serial
            need(self.error is None and integer(serial, 1, 2**32-1)
                 and serial in self._profiles and serial not in self._received,
                 "unexpected_or_duplicate_reply")
            profile = self._profiles[serial]
            body = _tuple(msg.body)
            need(msg.message_type == self.MessageType.METHOD_RETURN and msg.sender == profile.sender
                 and str(msg.signature) == profile.signature and len(msg.unix_fds) == 0,
                 "reply_header_profile")
            _shape((msg.sender, str(msg.signature), body))
            if profile.signature == "":
                need(body == (), "empty_reply_body")
            elif profile.signature == "u":
                need(len(body) == 1 and integer(body[0], 0, 2**32-1), "uid_reply_body")
            elif profile.signature == "s":
                need(len(body) == 1 and type(body[0]) is str
                     and re.fullmatch(r":[0-9]+\.[0-9]+", body[0]), "owner_reply_body")
            elif profile.signature == "o":
                need(len(body) == 1 and type(body[0]) is str
                     and re.fullmatch(re.escape(JOB_PREFIX) + r"[1-9][0-9]{0,9}", body[0]), "job_reply_body")
            if profile.member == "Hello":
                need(self._unique_name is None and msg.destination == body[0], "hello_destination")
                self._unique_name = body[0]
            else:
                need(self._unique_name is not None and msg.destination == self._unique_name,
                     "reply_destination")
            self._received.add(serial)
        except Exception:
            self._fault("reply_profile_invalid_or_duplicate")

    def _wait(self, coro, deadline):
        try:
            self._continuation(deadline)
            left = deadline - self.clock()
            need(left > 0, "deadline_exceeded")
        except BaseException:
            coro.close()
            raise
        async def limited():
            entered = False
            try:
                self._continuation(deadline)
                entered = True
                result = await asyncio.wait_for(coro, max(0.001, deadline - self.clock()))
                self._continuation(deadline)
                return result
            finally:
                if not entered:
                    coro.close()
        future = asyncio.run_coroutine_threadsafe(limited(), self.loop)
        try:
            return future.result(timeout=left)
        except BaseException:
            future.cancel()
            self._fault("transport_uncertain")
            raise

    def _message(self, msg):
        if msg.message_type in {self.MessageType.METHOD_RETURN, self.MessageType.ERROR}:
            self._reply(msg)
            return
        if msg.message_type != self.MessageType.SIGNAL:
            return
        if not (msg.interface == SERVICE + ".Manager"
                or (msg.interface == BROKER and msg.member == "NameOwnerChanged")):
            return
        try:
            event = Signal(msg.sender, msg.path, msg.interface, msg.member,
                           str(msg.signature), _tuple(msg.body), len(msg.unix_fds))
            _shape((event.sender, event.path, event.interface, event.member, event.signature, event.body))
            need(event.fds == 0, "unexpected_fd")
            self.events.put_nowait(event)
        except Exception:
            self._fault("incoming_message_invalid_or_overflow")

    def open(self, endpoint, deadline):
        async def connect():
            self._continuation(deadline)
            self.bus = self.MessageBus(bus_address=endpoint, negotiate_unix_fd=False,
                                       auth_timeout=max(0.001, deadline - self.clock()))
            self.bus.add_message_handler(self._message)
            # Exact pinned 5.2.0 fresh MessageBus starts its internal Hello at1.
            # A different handshake fails closed; do not learn arbitrary serials.
            self._profile(1, BROKER, "s", "Hello")
            self._continuation(deadline)
            await self.bus.connect()
            self._continuation(deadline)
            need(1 in self._received and self.bus.unique_name == self._unique_name, "hello_ack_missing")
            # Exact 5.2.0 private socket attribute: separately qualified before use.
            peer = self.bus._sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            return struct.unpack("3i", peer)[1]
        return self._wait(connect(), deadline)

    def next_serial(self, deadline):
        async def reserve():
            self._continuation(deadline)
            serial = self.bus.next_serial()
            self._continuation(deadline)
            return serial
        return self._wait(reserve(), deadline)

    def exchange(self, destination, path, interface, member, signature, body, serial, deadline):
        need(_request_allowed(destination, path, interface, member, signature, body), "method_not_allowed")
        async def call():
            self._continuation(deadline)
            expected = {"GetNameOwner":"s", "GetConnectionUnixUser":"u", "AddMatch":"",
                        "Subscribe":"", "Reload":"", "RestartUnit":"o"}[member]
            self._profile(serial, destination, expected, member)
            msg = self.Message(destination=destination, path=path, interface=interface,
                               member=member, signature=signature, body=list(body), serial=serial)
            self._continuation(deadline)
            result = await self.bus.call(msg)
            self._continuation(deadline)
            need(serial in self._received, "reply_callback_ack_missing")
            _shape(_tuple(result.body))
            return Reply(result.reply_serial, result.sender, str(result.signature),
                         _tuple(result.body), len(result.unix_fds),
                         "method_return" if result.message_type == self.MessageType.METHOD_RETURN else "error")
        return self._wait(call(), deadline)

    def poll(self, deadline, wait):
        need(self.error is None and self.bus is not None and not self.bus._disconnected,
             "transport_disconnected_or_overflow")
        try:
            return self.events.get(timeout=max(0, deadline - self.clock()) if wait else 0)
        except queue.Empty:
            need(not wait, "event_deadline")
            return None

    def close(self):
        if self.closed:
            return
        self.closed = True
        async def shutdown():
            if self.bus is not None:
                self.bus.disconnect()
                try:
                    await asyncio.wait_for(self.bus.wait_for_disconnect(), 0.1)
                except Exception:
                    pass
        try:
            asyncio.run_coroutine_threadsafe(shutdown(), self.loop).result(timeout=0.2)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=0.2)
            # A blocked external library cannot be hard-killed by this primitive.
            if not self.thread.is_alive():
                self.loop.close()


class Provider:
    """Inject as BOTH C4b client and witness. No authoritative domain producer.

    domain.authorize(scope, call, bindings) -> DomainEvidence
    domain.check(scope, call, evidence) -> exactly True
    domain.settle(scope, call, evidence, causal) -> Settlement
    These are independently trusted, bounded code, never candidate callbacks.
    """
    def __init__(self, scope, bindings, *, checked_lease, store, domain,
                 monotonic=time.monotonic, cancelled=lambda: False, factory=FastTransport):
        validate_bindings(scope, bindings)
        need(type(checked_lease) is _CheckedLease and type(store) is OperationStore
             and store._guard is checked_lease and checked_lease.scope == scope,
             "actual_np1_checked_lease_and_store_required")
        need(all(callable(getattr(domain, name, None)) for name in ("authorize", "check", "settle")),
             "independent_management_domain_provider_required")
        self.scope, self.b, self.guard, self.store = scope, bindings, checked_lease, store
        self.domain, self.clock, self.cancelled, self.factory = domain, monotonic, cancelled, factory
        self.pid, self.thread = os.getpid(), threading.get_ident()
        self.transport, self.cap, self.active, self.hold = None, None, None, None
        self.records, self.nonces, self.events = (), set(), []
        self.serials, self.last_clock, self.closed = set(), None, False
        self.session_id = None
        self.domain_epoch = None

    def _time(self):
        value = self.clock()
        need(type(value) in {int, float} and math.isfinite(value)
             and (self.last_clock is None or value >= self.last_clock), "monotonic_clock_invalid")
        self.last_clock = value
        return value

    def _gate(self, call, capability=True, wire=False):
        need(self.hold is None and not self.closed and os.getpid() == self.pid
             and (threading.get_ident() == self.thread
                  or (wire and type(self.transport) is FastTransport
                      and threading.get_ident() == self.transport.thread.ident)),
             "permanent_hold_or_session_context")
        need(type(call) is Call and call.transaction_id == self.guard.transaction_id,
             "call_scope_mismatch")
        budget = Budget(call, self._time, self.cancelled)
        need(budget.remaining() <= 120, "call_deadline_profile")
        need(self.guard(self.scope, call) is True, "actual_lease_lost")
        rows = self.store.read(self.scope, call)
        budget.remaining()
        if capability:
            self._capability(call)
        return budget, rows

    def _capability(self, call):
        cap = self.cap
        need(type(cap) is DomainEvidence and cap.scope_digest == scope_fingerprint(self.scope)
             and cap.transaction_id == call.transaction_id and cap.platform_digest == self.b.platform_digest
             and cap.manager_owner == self.b.manager_owner and type(cap.uid) is int and cap.uid == self.b.uid
             and cap.boot_id == self.b.boot_id and hex_string(cap.epoch) and hex_string(cap.proof_id)
             and type(cap.actions) is tuple and bool(cap.actions) and len(set(cap.actions)) == len(cap.actions)
             and all(x in {"reload", "restart"} for x in cap.actions)
             and cap.unit_exclusive is True and cap.idle is True
             and type(cap.expires_at) in {int, float} and math.isfinite(cap.expires_at)
             and self._time() < cap.expires_at and call.deadline <= cap.expires_at,
             "management_domain_evidence_invalid")
        action = self.active[0].action if self.active else call.stage.removeprefix("rollback.")
        need(action in cap.actions and (action != "reload" or cap.manager_reload_exclusive is True),
             "management_scope_insufficient")
        need(self.domain.check(self.scope, call, cap) is True, "independent_domain_evidence_lost")
        need(self.domain_epoch is None or self.domain_epoch == cap.epoch, "domain_epoch_changed")

    def _endpoint(self, budget):
        pin = self.b.bus
        parent, name = os.path.split(pin.path)
        need(safe_path(pin.path), "explicit_local_endpoint_required")
        budget.remaining()
        fd = open_directory(parent, self.b.ancestors)
        try:
            s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            need(stat.S_ISSOCK(s.st_mode) and (s.st_dev, s.st_ino, s.st_uid, stat.S_IMODE(s.st_mode)) ==
                 (pin.device, pin.inode, pin.uid, pin.mode), "pinned_bus_endpoint_changed")
        finally:
            os.close(fd)
        budget.remaining()

    def _rpc(self, call, destination, path, interface, member, signature="", body=(), expected=""):
        budget, _ = self._gate(call)
        self._endpoint(budget)
        self._bind_transport_call(call)
        serial = self.transport.next_serial(call.deadline)
        need(integer(serial, 1, 2**32-1) and serial not in self.serials, "request_serial_reused")
        self.serials.add(serial)
        self._gate(call)  # Preparation callbacks may finish after cancellation/revocation.
        result = self.transport.exchange(destination, path, interface, member, signature, body, serial, call.deadline)
        self._gate(call)
        need(type(result) is Reply and result.kind == "method_return" and type(result.fds) is int and result.fds == 0
             and integer(result.reply_serial, 1, 2**32-1) and result.reply_serial == serial and result.sender == destination
             and result.signature == expected and type(result.body) is tuple, "reply_identity_or_signature")
        _shape(result.body)
        return serial, result

    def _bind_transport_call(self, call):
        if type(self.transport) is FastTransport:
            # The outer owner is blocked while this exact owned loop checks the
            # same real lease/NP1/domain. No concurrent store mutation/re-entrant API.
            self.transport.bind_recheck(lambda: self._gate(call, wire=True), call.deadline)

    def _connect(self, call, budget):
        if self.transport is not None:
            return
        # Actual lease + NP1 + G0 have already been checked before this factory.
        self._endpoint(budget)
        self.transport = self.factory(self.b, self._time)
        self._gate(call)
        self._bind_transport_call(call)
        peer_uid = self.transport.open("unix:path=" + self.b.bus.path, call.deadline)
        need(type(peer_uid) is int and peer_uid == self.b.uid,
             "bus_peer_uid_mismatch")
        _, owner = self._rpc(call, BROKER, BROKER_PATH, BROKER, "GetNameOwner", "s", (SERVICE,), "s")
        need(owner.body == (self.b.manager_owner,), "manager_epoch_changed")
        _, uid = self._rpc(call, BROKER, BROKER_PATH, BROKER, "GetConnectionUnixUser", "s", (self.b.manager_owner,), "u")
        need(len(uid.body) == 1 and type(uid.body[0]) is int and uid.body[0] == self.b.uid, "manager_uid_mismatch")
        for match in MATCHES:
            _, ack = self._rpc(call, BROKER, BROKER_PATH, BROKER, "AddMatch", "s", (match,))
            need(ack.body == (), "match_ack_invalid")
        _, ack = self._rpc(call, self.b.manager_owner, MANAGER, SERVICE + ".Manager", "Subscribe")
        need(ack.body == (), "subscribe_ack_invalid")
        self.session_id = fingerprint((self.cap.proof_id, self.cap.epoch, tuple(sorted(self.serials))))
        self.domain_epoch = self.cap.epoch

    def _observation(self, observation):
        need(type(observation) is Observation and type(observation.manager) is ManagerView
             and type(observation.process) is ProcessView and type(observation.controls) is Controls
             and observation.manager.owner == self.b.manager_owner
             and observation.manager.uid == self.b.uid and observation.manager.unit == UNIT
             and observation.manager.job_id == 0 and observation.process.boot_id == self.b.boot_id
             and observation.process.uid == self.b.uid and observation.manager.pid == observation.process.pid
             and hex_string(observation.manager.invocation, 32), "typed_observation_identity")

    def _event(self, event, accepting):
        need(type(event) is Signal and type(event.fds) is int and event.fds == 0, "event_type_or_fd")
        _shape(event.body)
        if event.interface == BROKER and event.member == "NameOwnerChanged":
            need(event.sender == BROKER and event.path == BROKER_PATH and event.signature == "sss"
                 and len(event.body) == 3 and all(type(x) is str for x in event.body), "owner_event_shape")
            need(event.body[0] != SERVICE, "manager_owner_change_observed")
            return
        need(event.sender == self.b.manager_owner and event.path == MANAGER
             and event.interface == SERVICE + ".Manager" and accepting, "foreign_or_unarmed_manager_event")
        need(len(self.events) < MAX_EVENTS, "event_queue_overflow")
        if event.member == "JobNew":
            need(event.signature == "uos" and len(event.body) == 3, "job_new_shape")
        elif event.member == "JobRemoved":
            need(event.signature == "uoss" and len(event.body) == 4, "job_removed_shape")
        else:
            need(event.member == "Reloading" and event.signature == "b" and len(event.body) == 1
                 and type(event.body[0]) is bool, "manager_signal_not_supported")
        if event.member in {"JobNew", "JobRemoved"}:
            need(integer(event.body[0], 1, 2**32-1) and type(event.body[1]) is str
                 and event.body[1] == JOB_PREFIX + str(event.body[0]) and event.body[2] == UNIT
                 and (event.member != "JobRemoved" or type(event.body[3]) is str), "job_signal_identity")
        self.events.append(event)

    def _drain(self, call, accepting, wait=False):
        self._gate(call)
        item = self.transport.poll(call.deadline, wait)
        if item is not None:
            self._event(item, accepting)
        for _ in range(MAX_EVENTS + 1):
            item = self.transport.poll(call.deadline, False)
            if item is None:
                return
            self._event(item, accepting)
        raise Hold("event_queue_overflow")

    def _lose(self, call, code):
        if self.hold is None:
            self.hold = code
        # Existing durable intent remains a HOLD even if the uncertain ACK fails.
        try:
            rows = self.store.read(self.scope, call)
            if self.active and rows and rows[-1] == OperationState(self.active[0], self.active[1], "intent", None, None):
                self.store.commit(self.scope, call, rows, rows[:-1] + (replace(rows[-1], phase="uncertain"),))
        except BaseException:
            pass
        self.close()

    def arm(self, scope, call, intent, before):
        try:
            need(scope == self.scope and self.active is None and type(intent) is OperationIntent,
                 "operation_already_armed_or_scope")
            budget, rows = self._gate(call, False)
            need(rows == self.records and len(rows) < MAX_OPERATIONS, "prior_operation_unreconciled")
            need(intent.transaction_id == call.transaction_id and intent.scope_digest == scope_fingerprint(scope)
                 and intent.platform_digest == self.b.platform_digest and intent.before_digest == fingerprint(before)
                 and intent.deadline == call.deadline and intent.action == call.stage.removeprefix("rollback.")
                 and intent.action in {"reload", "restart"} and intent.target in {scope.baseline.loaded, scope.candidate_loaded}
                 and hex_string(intent.nonce) and intent.nonce not in self.nonces, "intent_mismatch")
            self._observation(before)
            self.cap = self.domain.authorize(scope, call, self.b)
            self._capability(call)
            self._gate(call)
            self._connect(call, budget)
            self._drain(call, False)
            armed = Armed(fingerprint(intent), self.b.manager_owner, self.b.boot_id,
                          True, True, fingerprint((self.cap.proof_id, fingerprint(intent), self.session_id)))
            self.active = (intent, armed, before, None)
            self.nonces.add(intent.nonce)
            self.events = []
            return armed
        except BaseException:
            self._lose(call, "arm_hold")
            raise Hold("dbus_arm_hold") from None

    def systemctl(self, action, call):
        """C4b seam; uses fixed D-Bus methods, never invokes systemctl CLI."""
        try:
            need(self.active is not None and self.active[3] is None, "not_armed_or_already_dispatched")
            intent, armed, before, _ = self.active
            need(action == intent.action and call.stage.removeprefix("rollback.") == action
                 and call.deadline == intent.deadline, "dispatch_action_or_deadline")
            _, rows = self._gate(call)
            pending = OperationState(intent, armed, "intent", None, None)
            need(rows == self.records + (pending,), "durable_intent_ack_required_before_dispatch")
            self._drain(call, False)  # Events during fsync cannot become this call's jobs.
            member, signature, body, expected = (("Reload", "", (), "") if action == "reload"
                                               else ("RestartUnit", "ss", (UNIT, "fail"), "o"))
            # Any subsequent exception has possible send effect; never CancelJob.
            serial, reply = self._rpc(call, self.b.manager_owner, MANAGER, SERVICE + ".Manager",
                                      member, signature, body, expected)
            self._drain(call, True)
            if action == "restart":
                need(len(reply.body) == 1 and type(reply.body[0]) is str
                     and re.fullmatch(re.escape(JOB_PREFIX) + r"[1-9][0-9]{0,9}", reply.body[0]), "restart_job_path")
                job = int(reply.body[0][len(JOB_PREFIX):])
                need(integer(job, 1, 2**32-1), "restart_job_id")
                expected_new = Signal(self.b.manager_owner, MANAGER, SERVICE + ".Manager", "JobNew", "uos", (job, reply.body[0], UNIT))
                expected_removed = Signal(self.b.manager_owner, MANAGER, SERVICE + ".Manager", "JobRemoved", "uoss", (job, reply.body[0], UNIT, "done"))
                expected_events = [expected_new, expected_removed]
            else:
                need(reply.body == (), "reload_reply_body")
                job = None
                expected_events = [Signal(self.b.manager_owner, MANAGER, SERVICE + ".Manager", "Reloading", "b", (True,)),
                                   Signal(self.b.manager_owner, MANAGER, SERVICE + ".Manager", "Reloading", "b", (False,))]
            while True:
                need(self.events == expected_events[:len(self.events)], "event_duplicate_foreign_or_coalesced")
                if self.events == expected_events:
                    break
                self._drain(call, True, True)
            self.active = (intent, armed, before, (serial, reply, job, tuple(self.events)))
            return CommandResult(0, b"")
        except BaseException:
            self._lose(call, "dispatch_uncertain")
            raise Hold("dbus_dispatch_uncertain") from None

    def complete(self, scope, call, intent, armed, before, after):
        try:
            need(scope == self.scope and self.active is not None
                 and self.active[:3] == (intent, armed, before) and self.active[3] is not None
                 and call.deadline == intent.deadline and call.stage.removeprefix("rollback.") == intent.action,
                 "completion_identity")
            self._gate(call)
            self._observation(after)
            if intent.action == "reload":
                need(before.process == after.process and before.manager.invocation == after.manager.invocation,
                     "reload_changed_invocation")
            else:
                need(before.manager.invocation != after.manager.invocation
                     and (before.process.pid, before.process.start_ticks) != (after.process.pid, after.process.start_ticks),
                     "restart_new_invocation_required")
            prior = self.active[3]
            self._drain(call, True)
            need(tuple(self.events) == prior[3], "post_operation_extra_event")
            serial, reply, job, events = prior
            causal = Causal(fingerprint(intent), intent.nonce, self.session_id, self.cap.epoch, intent.action,
                            self.b.manager_owner, self.b.boot_id, serial, reply.reply_serial, job,
                            reply.body[0] if job is not None else None, fingerprint(events), fingerprint(before), fingerprint(after))
            proof = self.domain.settle(scope, call, self.cap, causal)
            self._gate(call)
            self._drain(call, True)
            need(tuple(self.events) == events, "takeover_during_independent_completion")
            need(type(proof) is Settlement and proof.causal_digest == fingerprint(causal)
                 and proof.domain_proof_id == self.cap.proof_id and proof.epoch == self.cap.epoch
                 and proof.exclusive is True and proof.coalesced is False and proof.settled is True
                 and hex_string(proof.proof_id), "independent_completion_proof_required")
            correlation = Correlation(fingerprint(intent), fingerprint(armed), fingerprint(before), fingerprint(after),
                                      self.b.manager_owner, self.b.boot_id, UNIT, intent.action, True, True, False, job, proof.proof_id)
            self.records += (OperationState(intent, armed, "settled", fingerprint(after), correlation),)
            self.active = None
            return correlation
        except BaseException:
            self._lose(call, "completion_uncertain")
            raise Hold("dbus_completion_uncertain") from None

    def close(self):
        self.closed = True
        if self.transport is not None:
            try:
                self.transport.close()
            except BaseException:
                self.hold = self.hold or "transport_close_failed"
