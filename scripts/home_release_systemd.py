"""C4b explicit user-unit primitives. No installer/default HOME/CLI/authorization.

Actual lease checks, durable storage and independent operation witnesses are
mandatory trusted injections. Their production producers are NOT in this file.
Only explicit calls perform I/O; tests bind pins to their own stubs/proc trees.
"""

from dataclasses import asdict, dataclass, replace
import errno
import hashlib
import json
import math
import os
import re
import selectors
import secrets
import socket
import stat
import subprocess
import time
from functools import wraps

from scripts.home_release_posix import AncestorPolicy, Controls, _trust_ancestor
from scripts.home_release_transaction import Call, Health, Loaded, Native, Scope, UNIT, scope_fingerprint


MAX_OUTPUT = 64 * 1024
MAX_PINNED = 32 * 1024 * 1024
MAX_PROC = 64 * 1024
MAX_FDS = 256
MAX_BODY = 4096
MAX_HEADER = 8192
MAX_OPERATIONS = 4
OBJECT = "/org/freedesktop/systemd1/unit/linlang_2dvision_2eservice"
SERVICE = "org.freedesktop.systemd1"
UNIT_INTERFACE = SERVICE + ".Unit"
SERVICE_INTERFACE = SERVICE + ".Service"
UNIT_PROPERTIES = (("Id", "s"), ("LoadState", "s"), ("ActiveState", "s"),
                   ("SubState", "s"), ("FragmentPath", "s"), ("DropInPaths", "as"),
                   ("ControlGroup", "s"), ("InvocationID", "ay"), ("Job", "(uo)"))
SERVICE_PROPERTIES = (("WorkingDirectory", "s"), ("MainPID", "u"),
                      ("ExecStart", "a(sasbttttuii)"), ("Restart", "s"))


class Hold(ValueError):
    """Only fixed codes, never raw subprocess, proc, environment or HTTP data."""


class HealthUnavailable(ValueError):
    pass


def need(value, code):
    if not value:
        raise Hold(code)


def boundary(method):
    @wraps(method)
    def invoke(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except Hold:
            raise
        except Exception:
            raise Hold("native_observation_failed") from None
    return invoke


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(value):
    return sha(canonical(asdict(value)))


def safe_path(value):
    return (type(value) is str and 1 < len(value) <= 512 and value.startswith("/")
            and re.fullmatch(r"/[A-Za-z0-9_./-]+", value) is not None
            and os.path.normpath(value) == value)


def hex_string(value, length=64):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def integer(value, low=0, high=2**64-1):
    return type(value) is int and low <= value <= high


def pairs(items):
    result = {}
    for key, value in items:
        need(key not in result, "duplicate_json_key")
        result[key] = value
    return result


def strict_json(data, limit):
    need(type(data) is bytes and len(data) <= limit, "json_size")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(Hold("json_constant")))
    except (ValueError, UnicodeError, RecursionError):
        raise Hold("invalid_json") from None


class Budget:
    def __init__(self, call, monotonic, cancelled):
        need(type(call) is Call and callable(monotonic) and callable(cancelled), "budget_required")
        self.call, self.clock, self.cancelled, self.last = call, monotonic, cancelled, None

    def remaining(self):
        now, cancel = self.clock(), self.cancelled()
        need(type(now) in {int, float} and math.isfinite(now)
             and (self.last is None or now >= self.last)
             and type(self.call.deadline) in {int, float} and math.isfinite(self.call.deadline)
             and type(cancel) is bool, "clock_or_cancel_invalid")
        self.last = now
        need(not cancel, "cancelled")
        need(now < self.call.deadline, "deadline_exceeded")
        return self.call.deadline - now


@dataclass(frozen=True)
class NodePin:
    path: str
    device: int
    inode: int
    uid: int
    mode: int


@dataclass(frozen=True)
class FilePin(NodePin):
    sha256: str


@dataclass(frozen=True)
class LaunchSpec:
    runtime_root: str
    application_root: str
    source_sha: str
    public_origins: str


@dataclass(frozen=True)
class UnitBindings:
    installation_id: str
    control_source_sha: str
    platform_digest: str
    uid: int
    ancestors: AncestorPolicy
    bus: NodePin
    proc: NodePin
    systemctl: FilePin
    busctl: FilePin
    bash: FilePin
    launcher: FilePin
    interpreter: FilePin
    fragment: FilePin
    extras: tuple[FilePin, ...]
    dropins: tuple[str, ...]
    manager_owner: str
    boot_id: str
    cgroup: str
    restart_policy: str
    baseline: LaunchSpec
    candidate: LaunchSpec


def control_argv(bindings, spec):
    return (bindings.bash.path, "-p", bindings.launcher.path, spec.runtime_root,
            spec.application_root, spec.source_sha, "1", spec.public_origins)


def process_argv(spec):
    return (spec.runtime_root + "/.venv/bin/python", "-I", "-m", "uvicorn", "backend.main:app",
            "--app-dir", spec.application_root, "--host", "127.0.0.1", "--port", "8000",
            "--workers", "1", "--ws-max-size", "393216", "--ws-max-queue", "2",
            "--timeout-graceful-shutdown", "5", "--proxy-headers", "--forwarded-allow-ips",
            "127.0.0.1", "--no-access-log")


def expected_loaded(scope, bindings, spec):
    return Loaded(UNIT, scope.current_path, sha(canonical(control_argv(bindings, spec))),
                  spec.source_sha, "loaded")


def render_dropin(scope, bindings, spec):
    # Arguments must already satisfy the non-expanding, no-whitespace profile.
    return ("[Service]\nWorkingDirectory=" + scope.current_path + "\nExecStart=\nExecStart="
            + " ".join(control_argv(bindings, spec)) + "\n").encode()


def validate_bindings(scope, b):
    need(type(scope) is Scope and type(b) is UnitBindings and b.installation_id == scope.installation_id
         and b.control_source_sha == scope.control_source_sha and hex_string(b.platform_digest)
         and integer(b.uid) and b.uid == os.geteuid(), "explicit_unit_bindings_required")
    p = b.ancestors
    need(type(p) is AncestorPolicy and type(p.owner_uids) is tuple
         and all(integer(uid) for uid in p.owner_uids) and len(p.owner_uids) == len(set(p.owner_uids))
         and set(p.owner_uids) == {0, b.uid} and type(p.sticky_dirs) is tuple
         and len(p.sticky_dirs) <= 2, "ancestor_policy_required")
    need(type(b.extras) is tuple and len(b.extras) <= 8, "dropin_set_invalid")
    need(all(type(pin) is FilePin for pin in
             (b.systemctl, b.busctl, b.bash, b.launcher, b.interpreter, b.fragment, *b.extras))
         and type(b.bus) is NodePin and type(b.proc) is NodePin, "node_pin_invalid")
    all_paths = [b.bus, b.proc, b.systemctl, b.busctl, b.bash, b.launcher, b.interpreter, b.fragment, *b.extras]
    for pin in all_paths:
        need(type(pin) in {NodePin, FilePin} and safe_path(pin.path)
             and all(integer(n) for n in (pin.device, pin.inode, pin.uid, pin.mode))
             and pin.inode > 0 and pin.uid in p.owner_uids and pin.mode <= 0o777,
             "node_pin_invalid")
        if type(pin) is FilePin:
            need(pin.mode & 0o022 == 0 and hex_string(pin.sha256), "file_pin_invalid")
    for pin in p.sticky_dirs:
        need(safe_path(pin.path) and pin.uid == 0 and pin.mode == 0o1777
             and integer(pin.device) and integer(pin.inode, 1)
             and any(node.path.startswith(pin.path + "/") for node in all_paths), "sticky_pin_invalid")
    need(len({pin.path for pin in p.sticky_dirs}) == len(p.sticky_dirs), "sticky_pin_invalid")
    need(b.bus.uid == b.uid and b.bus.mode in {0o600, 0o666} and b.proc.mode & 0o022 == 0,
         "bus_or_proc_pin_invalid")
    need(type(b.extras) is tuple and len(b.extras) <= 8 and type(b.dropins) is tuple
         and len(set(b.dropins)) == len(b.dropins)
         and set(b.dropins) == {scope.dropin_path, *(pin.path for pin in b.extras)}
         and all(safe_path(path) and path.rsplit("/", 1)[0] == scope.dropin_path.rsplit("/", 1)[0]
                 for path in b.dropins), "dropin_set_invalid")
    need(type(b.manager_owner) is str and re.fullmatch(r":[0-9]+\.[0-9]+", b.manager_owner)
         and type(b.boot_id) is str and re.fullmatch(r"[A-Za-z0-9-]{8,80}", b.boot_id)
         and safe_path(b.cgroup) and b.restart_policy in {"no", "always", "on-failure", "on-abnormal"},
         "manager_profile_unknown")
    for spec in (b.baseline, b.candidate):
        need(type(spec) is LaunchSpec and safe_path(spec.runtime_root) and safe_path(spec.application_root)
             and spec.runtime_root != spec.application_root and hex_string(spec.source_sha, 40)
             and type(spec.public_origins) is str and 0 < len(spec.public_origins) <= 1024
             and re.fullmatch(r"[A-Za-z0-9.,:/_-]+", spec.public_origins), "launch_profile_invalid")
        need(all(not pin.path.startswith(spec.application_root + "/") for pin in all_paths
                 if pin not in b.extras), "control_inside_candidate")
    need(b.baseline.runtime_root == b.candidate.runtime_root
         and b.baseline.application_root == scope.baseline.current.value
         and b.candidate.application_root == scope.candidate_target
         and expected_loaded(scope, b, b.baseline) == scope.baseline.loaded
         and expected_loaded(scope, b, b.candidate) == scope.candidate_loaded
         and sha(render_dropin(scope, b, b.baseline)) == scope.baseline.dropin.value
         and sha(render_dropin(scope, b, b.candidate)) == scope.candidate_dropin_digest,
         "managed_no_migrate_profile_mismatch")


def open_directory(path, policy):
    need(safe_path(path), "directory_path_invalid")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        prefix = ""
        _trust_ancestor(policy, "/", os.fstat(fd))
        for name in path.split("/")[1:]:
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = child
            prefix += "/" + name
            _trust_ancestor(policy, prefix, os.fstat(fd))
        return fd
    except BaseException:
        os.close(fd)
        raise


def check_node(info, pin, kind):
    need((info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode))
         == (pin.device, pin.inode, pin.uid, pin.mode) and kind(info.st_mode), "node_pin_changed")


def read_pinned(pin, policy, budget, *, executable=False):
    budget.remaining()
    directory = open_directory(pin.path.rsplit("/", 1)[0], policy)
    fd = None
    try:
        name = pin.path.rsplit("/", 1)[1]
        before = os.stat(name, dir_fd=directory, follow_symlinks=False)
        check_node(before, pin, stat.S_ISREG)
        need(before.st_nlink == 1 and before.st_size <= MAX_PINNED
             and (not executable or pin.mode & 0o111), "file_pin_invalid")
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        check_node(os.fstat(fd), pin, stat.S_ISREG)
        data = bytearray()
        while len(data) <= MAX_PINNED:
            budget.remaining()
            block = os.read(fd, min(65536, MAX_PINNED + 1 - len(data)))
            if not block:
                break
            data.extend(block)
        after = os.fstat(fd)
        check_node(os.stat(name, dir_fd=directory, follow_symlinks=False), pin, stat.S_ISREG)
        need(len(data) == before.st_size and (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
             == (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
             and sha(data) == pin.sha256, "file_content_changed")
        return bytes(data)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(directory)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: bytes


class PinnedClient:
    """Fixed operations only. Killing this CLI never means cancelling manager work."""
    def __init__(self, bindings, *, monotonic, cancelled):
        self.b = bindings
        self.clock, self.cancelled = monotonic, cancelled

    @boundary
    def _execute(self, tool, arguments, call):
        budget = Budget(call, self.clock, self.cancelled)
        read_pinned(tool, self.b.ancestors, budget, executable=True)
        directory = open_directory(self.b.bus.path.rsplit("/", 1)[0], self.b.ancestors)
        try:
            info = os.stat(self.b.bus.path.rsplit("/", 1)[1], dir_fd=directory, follow_symlinks=False)
            check_node(info, self.b.bus, stat.S_ISSOCK)
            # A world-writable user bus socket is accepted only behind its private user directory.
            parent = os.fstat(directory)
            need(parent.st_uid == self.b.uid and stat.S_IMODE(parent.st_mode) == 0o700,
                 "user_bus_parent_not_private")
        finally:
            os.close(directory)
        env = {"LANG": "C.UTF-8", "LC_ALL": "C", "XDG_RUNTIME_DIR": self.b.bus.path.rsplit("/", 1)[0],
               "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + self.b.bus.path}
        proc = None
        try:
            budget.remaining()
            proc = subprocess.Popen((tool.path, *arguments), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                    close_fds=True, start_new_session=True, shell=False)
            buffers = {"out": bytearray(), "err": bytearray()}
            with selectors.DefaultSelector() as selector:
                for stream, name in ((proc.stdout, "out"), (proc.stderr, "err")):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ, name)
                while selector.get_map():
                    remaining = budget.remaining()
                    for key, _ in selector.select(min(remaining, 0.05)):
                        block = os.read(key.fileobj.fileno(), 8192)
                        if not block:
                            selector.unregister(key.fileobj)
                        else:
                            buffers[key.data].extend(block)
                            need(sum(map(len, buffers.values())) <= MAX_OUTPUT, "client_output_limit")
                while proc.poll() is None:
                    time.sleep(min(budget.remaining(), 0.01))
            budget.remaining()
            return CommandResult(proc.returncode, bytes(buffers["out"]))
        except (OSError, ValueError, subprocess.SubprocessError):
            raise Hold("client_execution_failed") from None
        finally:
            if proc is not None:
                if proc.poll() is None:
                    try:
                        proc.kill()  # Our CLI only, never the manager/service/process group.
                        proc.wait(timeout=0.2)
                    except (ProcessLookupError, subprocess.TimeoutExpired):
                        pass  # Caller must retain uncertain HOLD; no false cancellation receipt.
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()

    def systemctl(self, action, call):
        need(action in {"reload", "restart"}, "command_not_allowed")
        args = ("--user", "--no-ask-password", "--no-pager")
        args += (("daemon-reload",) if action == "reload" else ("--job-mode=fail", "restart", UNIT))
        return self._execute(self.b.systemctl, args, call)

    def bus(self, action, call):
        need(action in {"owner", "uid", "unit", "service"}, "query_not_allowed")
        args = ("--address=unix:path=" + self.b.bus.path, "--json=short", "--no-pager",
                "--auto-start=no", "--allow-interactive-authorization=no")
        if action in {"owner", "uid"}:
            method, value = (("GetNameOwner", SERVICE) if action == "owner" else
                             ("GetConnectionUnixUser", self.b.manager_owner))
            args += ("call", "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", method, "s", value)
        else:
            interface, props = ((UNIT_INTERFACE, UNIT_PROPERTIES) if action == "unit" else
                                (SERVICE_INTERFACE, SERVICE_PROPERTIES))
            args += ("get-property", self.b.manager_owner, OBJECT, interface, *(name for name, _ in props))
        result = self._execute(self.b.busctl, args, call)
        need(result.returncode == 0, "property_client_failed")
        return result.stdout


@dataclass(frozen=True)
class ManagerView:
    owner: str
    uid: int
    unit: str
    load_state: str
    active_state: str
    sub_state: str
    fragment: str
    dropins: tuple[str, ...]
    cgroup: str
    invocation: str
    job_id: int
    working_directory: str
    pid: int
    exec_argv: tuple[str, ...]
    restart_policy: str


def property_rows(data, properties):
    need(type(data) is bytes and len(data) <= MAX_OUTPUT, "property_output_limit")
    lines = data.splitlines()
    need(len(lines) == len(properties), "property_count")
    result = {}
    for line, (name, signature) in zip(lines, properties):
        value = strict_json(line, MAX_OUTPUT)
        need(type(value) is dict and set(value) == {"type", "data"}
             and value["type"] == signature, "property_signature")
        result[name] = value["data"]
    return result


class ManagerReader:
    """Exact one-property-per-line busctl JSON subtree profile; no GetAll/env."""
    def __init__(self, bindings, client):
        self.b, self.client = bindings, client

    def _identity(self, action, signature, call):
        value = strict_json(self.client.bus(action, call), MAX_OUTPUT)
        need(type(value) is dict and set(value) == {"type", "data"} and value["type"] == signature
             and type(value["data"]) is list and len(value["data"]) == 1, "manager_identity_shape")
        return value["data"][0]

    @boundary
    def __call__(self, scope, call):
        owner = self._identity("owner", "s", call)
        uid = self._identity("uid", "u", call)
        need(owner == self.b.manager_owner and type(uid) is int and uid == self.b.uid,
             "manager_identity_changed")
        u = property_rows(self.client.bus("unit", call), UNIT_PROPERTIES)
        s = property_rows(self.client.bus("service", call), SERVICE_PROPERTIES)
        for key in ("Id", "LoadState", "ActiveState", "SubState", "FragmentPath", "ControlGroup"):
            need(type(u[key]) is str and 0 < len(u[key]) <= 512, "unit_property_type")
        need(type(u["DropInPaths"]) is list and len(u["DropInPaths"]) <= 9
             and all(safe_path(p) for p in u["DropInPaths"])
             and len(set(u["DropInPaths"])) == len(u["DropInPaths"]), "dropin_property_type")
        invocation = u["InvocationID"]
        need(type(invocation) is list and len(invocation) == 16
             and all(integer(x, 0, 255) for x in invocation), "invocation_property_type")
        job = u["Job"]
        need(type(job) is list and len(job) == 2 and integer(job[0], 0, 2**32-1)
             and type(job[1]) is str and ((job[0] == 0 and job[1] == "/")
             or job[1] == "/org/freedesktop/systemd1/job/" + str(job[0])), "job_property_type")
        commands = s["ExecStart"]
        need(type(commands) is list and len(commands) == 1 and type(commands[0]) is list
             and len(commands[0]) == 10, "exec_property_type")
        command = commands[0]
        need(safe_path(command[0]) and type(command[1]) is list and 1 <= len(command[1]) <= 16
             and all(type(a) is str and 0 < len(a) <= 1024 for a in command[1])
             and command[1][0] == command[0] and command[2] is False
             and all(integer(n) for n in command[3:8])
             and all(type(n) is int and -(2**31) <= n < 2**31 for n in command[8:]), "exec_property_type")
        need(safe_path(s["WorkingDirectory"]) and integer(s["MainPID"], 1, 2**31-1)
             and type(s["Restart"]) is str and len(s["Restart"]) <= 40, "service_property_type")
        need(self._identity("owner", "s", call) == owner
             and self._identity("uid", "u", call) == uid, "manager_epoch_changed")
        return ManagerView(owner, uid, u["Id"], u["LoadState"], u["ActiveState"], u["SubState"],
                           u["FragmentPath"], tuple(u["DropInPaths"]), u["ControlGroup"],
                           bytes(invocation).hex(), job[0], s["WorkingDirectory"], s["MainPID"],
                           tuple(command[1]), s["Restart"])


@dataclass(frozen=True)
class ProcessView:
    pid: int
    uid: int
    start_ticks: int
    exe: str
    cwd: str
    argv: tuple[str, ...]
    cgroup: str
    boot_id: str
    listener_inode: int


class ProcReader:
    """Explicit approved proc root only; tests use a private synthetic tree."""
    def __init__(self, bindings, *, monotonic, cancelled):
        self.b, self.clock, self.cancelled = bindings, monotonic, cancelled

    def _directory(self, parts):
        need(all(type(p) is str and re.fullmatch(r"[A-Za-z0-9_-]+", p) for p in parts), "proc_path_invalid")
        fd = open_directory(self.b.proc.path, self.b.ancestors)
        try:
            check_node(os.fstat(fd), self.b.proc, stat.S_ISDIR)
            for name in parts:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _read(self, parts, budget, cap=MAX_PROC):
        budget.remaining()
        directory = self._directory(parts[:-1])
        fd = None
        try:
            before = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
            need(stat.S_ISREG(before.st_mode), "proc_regular_required")
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            info = os.fstat(fd)
            need(stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino),
                 "proc_file_changed")
            data = bytearray()
            while len(data) <= cap:
                budget.remaining()
                block = os.read(fd, min(4096, cap + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
            need(len(data) <= cap, "proc_output_limit")
            return bytes(data)
        finally:
            if fd is not None:
                os.close(fd)
            os.close(directory)

    def _link(self, parts, budget):
        budget.remaining()
        directory = self._directory(parts[:-1])
        try:
            value = os.readlink(parts[-1], dir_fd=directory)
            need(len(value) <= 1024, "proc_link_limit")
            return value
        finally:
            os.close(directory)

    def _start(self, pid, budget):
        data = self._read((str(pid), "stat"), budget, 4096).decode("ascii")
        end = data.rfind(") ")
        need(end > 0 and data.startswith(str(pid) + " ("), "proc_stat_invalid")
        fields = data[end + 2:].split()
        need(20 <= len(fields) <= 64 and fields[19].isdigit(), "proc_stat_invalid")
        value = int(fields[19])
        need(integer(value, 1), "proc_stat_invalid")
        return value

    def _listener(self, pid, budget):
        directory = self._directory((str(pid), "fd"))
        sockets = set()
        try:
            with os.scandir(directory) as entries:
                for count, entry in enumerate(entries, 1):
                    budget.remaining()
                    need(count <= MAX_FDS and entry.name.isdigit(), "proc_fd_limit")
                    target = os.readlink(entry.name, dir_fd=directory)
                    need(len(target) <= 1024, "proc_link_limit")
                    match = re.fullmatch(r"socket:\[([0-9]{1,20})\]", target)
                    if match:
                        sockets.add(int(match[1]))
        finally:
            os.close(directory)
        found = []
        for version in ("tcp", "tcp6"):
            lines = self._read((str(pid), "net", version), budget).decode("ascii").splitlines()
            need(1 <= len(lines) <= 512, "proc_net_limit")
            for line in lines[1:]:
                row = line.split()
                need(len(row) >= 10 and row[9].isdigit(), "proc_net_invalid")
                address = row[1].split(":")
                need(len(address) == 2 and re.fullmatch(r"[0-9A-Fa-f]{4}", address[1]), "proc_net_invalid")
                if row[3] == "0A" and int(address[1], 16) == 8000:
                    # Refuse wildcard/IPv6/duplicate listeners, even in the same namespace.
                    need(version == "tcp" and address[0].upper() == "0100007F"
                         and int(row[9]) in sockets, "listener_not_exclusive_loopback")
                    found.append(int(row[9]))
        need(len(found) == 1, "listener_not_exclusive_loopback")
        return found[0]

    def __call__(self, pid, call):
        need(integer(pid, 1, 2**31-1), "proc_pid_invalid")
        budget = Budget(call, self.clock, self.cancelled)
        try:
            boot = self._read(("sys", "kernel", "random", "boot_id"), budget, 128).decode("ascii").strip()
            need(boot == self.b.boot_id, "boot_epoch_changed")
            start = self._start(pid, budget)
            status = self._read((str(pid), "status"), budget, 16384).decode("ascii")
            uid_lines = [line for line in status.splitlines() if line.startswith("Uid:")]
            need(len(uid_lines) == 1 and re.fullmatch(r"Uid:\s+[0-9]+\s+[0-9]+\s+[0-9]+\s+[0-9]+\s*", uid_lines[0]),
                 "proc_uid_invalid")
            need(all(int(x) == self.b.uid for x in uid_lines[0].split()[1:]), "proc_uid_changed")
            raw = self._read((str(pid), "cmdline"), budget, 8192)
            need(raw.endswith(b"\0") and b"\0\0" not in raw and raw != b"\0", "proc_argv_invalid")
            argv = tuple(part.decode("ascii") for part in raw[:-1].split(b"\0"))
            exe, cwd = self._link((str(pid), "exe"), budget), self._link((str(pid), "cwd"), budget)
            need(safe_path(exe) and safe_path(cwd), "proc_link_invalid")
            groups = self._read((str(pid), "cgroup"), budget, 4096).decode("ascii").splitlines()
            need(len(groups) == 1 and groups[0].startswith("0::") and safe_path(groups[0][3:]), "proc_cgroup_invalid")
            listener = self._listener(pid, budget)
            need(self._start(pid, budget) == start and
                 self._read(("sys", "kernel", "random", "boot_id"), budget, 128).decode("ascii").strip() == boot,
                 "proc_identity_changed")
            budget.remaining()
            return ProcessView(pid, self.b.uid, start, exe, cwd, argv, groups[0][3:], boot, listener)
        except (OSError, UnicodeError, ValueError, RecursionError):
            raise Hold("proc_observation_failed") from None


class LoopbackHealth:
    """One explicit numeric-loopback request; no DNS/proxy/redirect/cookies/TLS changes."""
    def __init__(self, port, *, monotonic, cancelled):
        need(integer(port, 1, 65535), "health_port_invalid")
        self.port, self.clock, self.cancelled = port, monotonic, cancelled

    def __call__(self, scope, call):
        budget = Budget(call, self.clock, self.cancelled)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setblocking(False)
        try:
            budget.remaining()  # Cancellation must precede even the loopback connect.
            result = sock.connect_ex(("127.0.0.1", self.port))
            need(result in {0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY}, "health_connect")
            with selectors.DefaultSelector() as selector:
                selector.register(sock, selectors.EVENT_WRITE)
                while not selector.select(min(budget.remaining(), 0.05)):
                    pass
                need(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0, "health_connect")
                request = (b"GET /_internal/health HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                           b"Accept: application/json\r\nConnection: close\r\n\r\n")
                offset = 0
                while offset < len(request):
                    if selector.select(min(budget.remaining(), 0.05)):
                        try:
                            offset += sock.send(request[offset:])
                        except BlockingIOError:
                            pass
                selector.modify(sock, selectors.EVENT_READ)
                buffer = bytearray()
                size = None
                while True:
                    if not selector.select(min(budget.remaining(), 0.05)):
                        continue
                    try:
                        data = sock.recv(4096)
                    except BlockingIOError:
                        continue
                    need(bool(data), "health_truncated")
                    buffer.extend(data)
                    need(len(buffer) <= MAX_HEADER + MAX_BODY + 4, "health_size")
                    marker = buffer.find(b"\r\n\r\n")
                    if marker < 0:
                        need(len(buffer) <= MAX_HEADER, "health_header_size")
                        continue
                    if size is None:
                        need(marker <= MAX_HEADER, "health_header_size")
                        rows = bytes(buffer[:marker]).decode("ascii").split("\r\n")
                        need(rows[0] in {"HTTP/1.1 200 OK", "HTTP/1.0 200 OK"}, "health_status")
                        headers = {}
                        for row in rows[1:]:
                            key, separator, value = row.partition(":")
                            key = key.lower()
                            need(separator == ":" and re.fullmatch(r"[a-z0-9-]+", key)
                                 and key not in headers and "\r" not in value and "\n" not in value, "health_headers")
                            headers[key] = value.strip()
                        need(headers.get("content-type", "").split(";", 1)[0].lower() == "application/json"
                             and re.fullmatch(r"[0-9]{1,4}", headers.get("content-length", ""))
                             and not {"transfer-encoding", "content-encoding", "set-cookie"}.intersection(headers),
                             "health_headers")
                        size = int(headers["content-length"])
                        need(0 < size <= MAX_BODY, "health_size")
                    body = bytes(buffer[marker + 4:])
                    need(len(body) <= size, "health_extra_data")
                    if len(body) == size:
                        budget.remaining()
                        return strict_json(body, MAX_BODY)
        except (OSError, ValueError, UnicodeError, RecursionError):
            raise HealthUnavailable("health_unavailable") from None
        finally:
            sock.close()


@dataclass(frozen=True)
class Observation:
    manager: ManagerView
    process: ProcessView
    controls: Controls


@dataclass(frozen=True)
class OperationIntent:
    transaction_id: str
    scope_digest: str
    platform_digest: str
    nonce: str
    action: str
    before_digest: str
    target: Loaded
    deadline: float


@dataclass(frozen=True)
class Armed:
    intent_digest: str
    manager_owner: str
    boot_id: str
    monitoring_ready: bool
    exclusive: bool
    proof_id: str


@dataclass(frozen=True)
class Correlation:
    intent_digest: str
    armed_digest: str
    before_digest: str
    after_digest: str
    manager_owner: str
    boot_id: str
    unit: str
    action: str
    settled: bool
    exclusive: bool
    coalesced: bool
    job_id: int | None
    proof_id: str


@dataclass(frozen=True)
class OperationState:
    intent: OperationIntent
    armed: Armed
    phase: str
    after_digest: str | None
    correlation: Correlation | None


class UnitPorts:
    """C3 inspect/reload/restart/health facets, NOT a complete C3 adapter.

    guard(scope, call) must CHECK the live owned lease and return exactly True.
    store.read(scope, call) -> tuple[OperationState]; store.commit(scope, call,
    old_tuple, new_tuple) must durably compare/write/read under that same lease.
    witness.arm/complete must be independently trusted and deadline-bounded.
    No native store or witness producer is supplied. Construction grants nothing.
    """
    @boundary
    def __init__(self, scope, bindings, *, controls, lease_guard, client, manager,
                 process, store, witness, health, monotonic, cancelled):
        validate_bindings(scope, bindings)
        need(all(callable(x) for x in (controls, lease_guard, manager, process, health, monotonic, cancelled))
             and callable(getattr(client, "systemctl", None))
             and all(callable(getattr(store, name, None)) for name in ("read", "commit"))
             and all(callable(getattr(witness, name, None)) for name in ("arm", "complete")),
             "trusted_facets_required")
        # A production sampler must use the fixed service port, never an env URL.
        need(not isinstance(health, LoopbackHealth) or health.port == 8000, "service_health_port_invalid")
        self.scope, self.b = scope, bindings
        self.controls, self.guard = controls, lease_guard
        self.client, self.manager, self.process = client, manager, process
        self.store, self.witness, self.sampler = store, witness, health
        self.clock, self.cancelled = monotonic, cancelled
        self.hold = None
        self.records = ()
        self.running = None
        self.loaded = scope.baseline.loaded
        self.owner = scope.baseline.invocation_owner
        self.transaction_id = None
        self.last_clock = None
        self.forward_deadline = None
        self.recovery_deadline = None

    def _time(self):
        now = self.clock()
        need(type(now) in {int, float} and math.isfinite(now)
             and (self.last_clock is None or now >= self.last_clock), "clock_regressed")
        self.last_clock = now
        return now

    def _budget(self, scope, call):
        need(self.hold is None, "permanent_hold")
        need(scope == self.scope and type(call) is Call
             and type(call.transaction_id) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", call.transaction_id)
             and (self.transaction_id is None or call.transaction_id == self.transaction_id), "call_scope_mismatch")
        budget = Budget(call, self._time, self.cancelled)
        left = budget.remaining()
        need(left <= 120, "deadline_profile_invalid")
        self.transaction_id = call.transaction_id
        return budget

    def _guard(self, scope, call, budget):
        budget.remaining()
        need(self.guard(scope, call) is True, "checked_lease_required")
        budget.remaining()

    def _pins(self, budget):
        for pin in (self.b.systemctl, self.b.busctl, self.b.bash, self.b.launcher,
                    self.b.interpreter, self.b.fragment, *self.b.extras):
            read_pinned(pin, self.b.ancestors, budget)

    def _read_store(self, scope, call, budget):
        budget.remaining()
        value = self.store.read(scope, call)
        budget.remaining()
        # A newly constructed facet never reconstructs authority from old receipts.
        # A previous incomplete/settled epoch needs separate trusted reconciliation.
        need(type(value) is tuple and value == self.records, "operation_store_unreconciled")

    def _save(self, scope, call, budget, records):
        self._read_store(scope, call, budget)
        self.store.commit(scope, call, self.records, records)
        budget.remaining()
        need(self.store.read(scope, call) == records, "operation_store_ack_missing")
        budget.remaining()
        self.records = records

    def _hold(self, code, scope, call):
        self.hold = code  # Monotonic within this instance, including A-B-A observations.
        if self.records and self.records[-1].phase == "intent":
            pending = self.records[:-1] + (replace(self.records[-1], phase="uncertain"),)
            try:
                # Preserve an earlier durable intent if this acknowledgement fails.
                # Store must honor the original deadline; no new cleanup budget.
                self.store.commit(scope, call, self.records, pending)
            except BaseException:
                pass

    def _observe(self, scope, call, budget):
        self._guard(scope, call, budget)
        self._pins(budget)
        before = self.controls(scope, call)
        manager = self.manager(scope, call)
        need(type(before) is Controls and before.lock_identity == scope.lock_identity
             and type(manager) is ManagerView and integer(manager.uid)
             and integer(manager.job_id, 0, 2**32-1) and type(manager.dropins) is tuple
             and type(manager.exec_argv) is tuple, "native_shape_invalid")
        b = self.b
        need((manager.owner, manager.uid, manager.unit, manager.load_state, manager.active_state,
              manager.sub_state, manager.fragment, manager.dropins, manager.cgroup, manager.job_id,
              manager.restart_policy) ==
             (b.manager_owner, b.uid, UNIT, "loaded", "active", "running", b.fragment.path,
              b.dropins, b.cgroup, 0, b.restart_policy)
             and hex_string(manager.invocation, 32) and manager.invocation != "0" * 32
             and integer(manager.pid, 1, 2**31-1), "unit_identity_unknown")
        proc = self.process(manager.pid, call)
        need(type(proc) is ProcessView and integer(proc.pid, 1, 2**31-1)
             and integer(proc.uid) and type(proc.argv) is tuple and proc.pid == manager.pid and proc.uid == b.uid
             and proc.exe == b.interpreter.path and proc.cgroup == b.cgroup and proc.boot_id == b.boot_id
             and integer(proc.start_ticks, 1) and integer(proc.listener_inode, 1), "process_identity_unknown")
        specs = (b.baseline, b.candidate)
        loaded = [s for s in specs if manager.exec_argv == control_argv(b, s)
                  and manager.working_directory == scope.current_path]
        running = [s for s in specs if proc.argv == process_argv(s) and proc.cwd == s.application_root]
        need(bool(loaded) and bool(running), "launch_context_unknown")
        for name, options in (("current", {scope.baseline.current.value, scope.candidate_target}),
                              ("dropin", {scope.baseline.dropin.value, scope.candidate_dropin_digest})):
            entry = getattr(before, name)
            old = getattr(scope.baseline, name)
            need(entry.value in options and (entry == old or entry.owner == call.transaction_id),
                 "control_owner_unknown")
        need(self.manager(scope, call) == manager and self.controls(scope, call) == before
             and self.process(manager.pid, call) == proc, "native_observation_changed")
        self._guard(scope, call, budget)
        self._pins(budget)
        return Observation(manager, proc, before), expected_loaded(scope, b, loaded[0]), running[0].source_sha

    def _native(self, obs, loaded, running_sha):
        return Native(obs.controls.current, obs.controls.dropin, loaded, obs.manager.invocation,
                      self.owner, running_sha, obs.controls.lock_identity)

    def _checked(self, scope, call, budget):
        self._read_store(scope, call, budget)
        obs, loaded, running_sha = self._observe(scope, call, budget)
        token = (obs.manager.invocation, obs.process)
        if self.running is None:
            need(self._native(obs, loaded, running_sha) == scope.baseline, "baseline_unproven")
            self.running = token
        need(token == self.running and loaded == self.loaded, "native_takeover")
        native = self._native(obs, loaded, running_sha)
        return native, obs

    def inspect(self, scope, call):
        try:
            budget = self._budget(scope, call)
            return self._checked(scope, call, budget)[0]
        except (Exception, KeyboardInterrupt):
            self._hold("inspection_failed", scope, call)
            raise Hold("inspection_failed") from None

    def _operate(self, action, scope, call):
        try:
            budget = self._budget(scope, call)
            need(call.stage == action or call.stage == "rollback." + action, "operation_stage_invalid")
            native, before = self._checked(scope, call, budget)
            need(call.expected_native == native and len(self.records) < MAX_OPERATIONS, "operation_precondition")
            recovery = call.stage.startswith("rollback.")
            deadline_name = "recovery_deadline" if recovery else "forward_deadline"
            previous = getattr(self, deadline_name)
            need(previous is None or previous == call.deadline, "shared_deadline_changed")
            setattr(self, deadline_name, call.deadline)
            spec = self.b.baseline if recovery else self.b.candidate
            target = expected_loaded(scope, self.b, spec)
            need(before.controls.current.value == spec.application_root
                 and before.controls.dropin.value == sha(render_dropin(scope, self.b, spec)),
                 "target_controls_mismatch")
            need(action != "restart" or self.loaded == target, "restart_requires_checked_reload")
            intent = OperationIntent(call.transaction_id, scope_fingerprint(scope), self.b.platform_digest,
                                     secrets.token_hex(32), action, fingerprint(before), target, call.deadline)
            armed = self.witness.arm(scope, call, intent, before)
            budget.remaining()
            need(type(armed) is Armed and armed.intent_digest == fingerprint(intent)
                 and armed.manager_owner == self.b.manager_owner and armed.boot_id == self.b.boot_id
                 and armed.monitoring_ready is True and armed.exclusive is True
                 and hex_string(armed.proof_id), "operation_not_armed")
            pending = OperationState(intent, armed, "intent", None, None)
            self._save(scope, call, budget, self.records + (pending,))
            # The checked guard and observations must still match after durable I/O.
            need(self._observe(scope, call, budget)[0] == before, "operation_baseline_changed")
            result = self.client.systemctl(action, call)
            budget.remaining()
            need(type(result) is CommandResult and type(result.returncode) is int
                 and result.returncode == 0, "manager_command_uncertain")
            after, loaded, running_sha = self._observe(scope, call, budget)
            need(loaded == target, "manager_loaded_mismatch")
            if action == "reload":
                need((after.manager.invocation, after.process) == self.running, "reload_changed_process")
            else:
                need(after.manager.invocation != before.manager.invocation
                     and (after.process.pid, after.process.start_ticks) !=
                     (before.process.pid, before.process.start_ticks)
                     and after.process.cwd == spec.application_root
                     and after.process.argv == process_argv(spec) and running_sha == spec.source_sha,
                     "restart_effect_unproven")
            correlation = self.witness.complete(scope, call, intent, armed, before, after)
            budget.remaining()
            need(type(correlation) is Correlation
                 and (correlation.intent_digest, correlation.armed_digest, correlation.before_digest,
                      correlation.after_digest, correlation.manager_owner, correlation.boot_id,
                      correlation.unit, correlation.action) ==
                     (fingerprint(intent), fingerprint(armed), fingerprint(before), fingerprint(after),
                      self.b.manager_owner, self.b.boot_id, UNIT, action)
                 and correlation.settled is True and correlation.exclusive is True
                 and correlation.coalesced is False and hex_string(correlation.proof_id)
                 and ((action == "reload" and correlation.job_id is None)
                      or (action == "restart" and integer(correlation.job_id, 1, 2**32-1))),
                 "operation_correlation_missing")
            need(self._observe(scope, call, budget)[0] == after, "post_witness_takeover")
            settled = replace(pending, phase="settled", after_digest=fingerprint(after), correlation=correlation)
            self._save(scope, call, budget, self.records[:-1] + (settled,))
            self.loaded = loaded
            if action == "restart":
                self.running, self.owner = (after.manager.invocation, after.process), call.transaction_id
        except (Exception, KeyboardInterrupt):
            self._hold("operation_uncertain", scope, call)
            raise Hold("operation_uncertain") from None

    def reload(self, scope, call):
        self._operate("reload", scope, call)

    def restart(self, scope, call):
        self._operate("restart", scope, call)

    def health(self, scope, call, expected_sha, invocation_id):
        try:
            budget = self._budget(scope, call)
            native, before = self._checked(scope, call, budget)
            need(native.running_sha == expected_sha and native.invocation_id == invocation_id,
                 "health_invocation_mismatch")
            try:
                value = self.sampler(scope, call)
            except HealthUnavailable:
                value = {}
            budget.remaining()
            after_native, after = self._checked(scope, call, budget)
            need(before == after and native == after_native, "health_native_changed")
            ready = (type(value) is dict and value.get("release") == expected_sha
                     and value.get("api") == "ready" and type(value.get("models")) is dict
                     and value["models"].get("face") == value["models"].get("object") == "ready")
            status = "ready" if ready else "unavailable"
            return Health(UNIT, invocation_id, expected_sha, status, status, status)
        except (Exception, KeyboardInterrupt):
            self._hold("health_identity_failed", scope, call)
            raise Hold("health_identity_failed") from None
