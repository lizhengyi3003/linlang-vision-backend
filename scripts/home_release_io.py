"""Trusted control-side I/O. Never import, install, migrate or activate a candidate.

No credentials or network operations are performed on import. Production HTTP
runs in a disposable child so DNS/header/body stalls cannot outlive acceptance
deadlines. The injected exchange seam is for trusted synthetic tests only.
"""

from dataclasses import dataclass
import http.client
import math
import multiprocessing
import os
from pathlib import Path
import re
import ssl
import stat
import tempfile
import time
from urllib.parse import urlsplit

from scripts.verify_release import (
    API, MAX_ARCHIVE, MAX_FILE, MAX_JSON, MAX_MEMBERS, VerifiedRelease,
    allowed_file, safe_path,
)

API_ORIGIN = "https://api.github.com"
API_VERSION = "2026-03-10"
MAX_HEADERS = 64 * 1024
MAX_URL = 8192
_ID = r"[1-9][0-9]{0,19}"
_SHA = r"[a-f0-9]{40}"
_PATHS = re.compile(re.escape(API) + r"(?:"
    r"|/git/ref/heads/main"
    r"|/actions/workflows/442828060"
    rf"|/actions/workflows/442828060/runs\?branch=main&event=push&head_sha={_SHA}&per_page=100"
    rf"|/actions/runs/{_ID}(?:/attempts/{_ID}(?:/jobs\?per_page=100)?|/artifacts\?per_page=100)?"
    rf"|/actions/artifacts/{_ID}"
    rf"|/git/commits/{_SHA}"
    rf"|/git/trees/{_SHA}\?recursive=1"
    r")")
_ERRORS = frozenset({
    "invalid_configuration", "invalid_api_path", "invalid_artifact_id",
    "deadline_exceeded", "transport_failed", "http_status", "invalid_headers",
    "response_size", "response_framing", "response_encoding", "content_type",
    "unsafe_redirect", "worker_failed", "worker_cleanup_failed",
    "sink_unsupported", "invalid_candidate", "unsafe_candidate_path",
    "unsafe_parent", "candidate_exists", "candidate_changed", "sink_failed",
})


class ReleaseIOError(ValueError):
    """Only fixed codes, never URLs, tokens, response bodies or OS messages."""

    def __init__(self, code):
        self.code = code if code in _ERRORS else "transport_failed"
        super().__init__(self.code)


def _require(condition, code):
    if not condition:
        raise ReleaseIOError(code)


def _positive_id(value):
    return type(value) is int and 0 < value < 10**20


def _remaining(deadline, clock=time.monotonic):
    value = deadline - clock()
    _require(math.isfinite(value) and value > 0, "deadline_exceeded")
    return value


@dataclass(frozen=True)
class HTTPReply:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


def _reply_headers(reply):
    _require(type(reply) is HTTPReply and type(reply.status) is int
             and type(reply.headers) is tuple, "invalid_headers")
    result, size = {}, 0
    for pair in reply.headers:
        _require(type(pair) is tuple and len(pair) == 2
                 and all(type(x) is str for x in pair), "invalid_headers")
        key, value = pair
        _require(re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+", key) is not None
                 and not any(ord(c) < 32 or ord(c) == 127 for c in value), "invalid_headers")
        size += len(key.encode("utf-8")) + len(value.encode("utf-8")) + 4
        _require(size <= MAX_HEADERS, "invalid_headers")
        key = key.lower()
        if key in {"content-length", "content-type", "location", "content-encoding", "transfer-encoding"}:
            _require(key not in result, "invalid_headers")
            # Do not normalize an untrusted signed redirect into an accepted URL.
            result[key] = value if key == "location" else value.strip()
    return result


def _validate_body(reply, headers, limit, kind):
    _require(type(reply.body) is bytes and 0 < len(reply.body) <= limit, "response_size")
    _require(headers.get("content-encoding", "identity").lower() == "identity", "response_encoding")
    transfer = headers.get("transfer-encoding", "").lower()
    _require(transfer in {"", "chunked"}, "response_framing")
    length = headers.get("content-length")
    if length is not None:
        _require(not transfer and re.fullmatch(r"[0-9]{1,20}", length) is not None,
                 "response_framing")
        _require(int(length) <= limit, "response_size")
        _require(int(length) == len(reply.body), "response_framing")
    content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    permitted = {"application/json", "application/vnd.github+json"} if kind == "json" else {
        "application/zip", "application/octet-stream", "application/x-zip-compressed"}
    _require(content_type in permitted, "content_type")


def _storage_url(value):
    _require(type(value) is str and 0 < len(value) <= MAX_URL and value.isascii()
             and not any(ord(c) <= 32 or ord(c) == 127 for c in value)
             and "\\" not in value, "unsafe_redirect")
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme == "https" and parsed.netloc == parsed.hostname
                 and parsed.username is None and parsed.password is None and parsed.port is None
                 and not parsed.fragment and parsed.path.startswith("/")
                 and re.fullmatch(r"productionresultssa[0-9]+\.blob\.core\.windows\.net",
                                  parsed.hostname or "") is not None)
    except Exception:
        valid = False
    _require(valid, "unsafe_redirect")
    return value


def _https_exchange(url, headers, limit, deadline):
    """One direct TLS-verified GET, no proxy/env auth, redirects or decompression.

    http.client also has fixed parser line/header-count limits. Its header
    allocation can precede our stricter aggregate limit; it is inside the
    disposable worker, not an unbounded stream in the controller.
    """
    parsed = urlsplit(url)
    connection = http.client.HTTPSConnection(
        parsed.hostname, timeout=_remaining(deadline), context=ssl.create_default_context())
    response = None
    try:
        target = parsed.path + ("?" + parsed.query if parsed.query else "")
        connection.request("GET", target, headers=headers)
        response = connection.getresponse()
        fields = tuple(response.getheaders())
        normalized = _reply_headers(HTTPReply(response.status, fields, b""))
        if response.status != 200:
            return HTTPReply(response.status, fields, b"")
        length = normalized.get("content-length")
        if length is not None:
            _require(re.fullmatch(r"[0-9]{1,20}", length) is not None, "response_framing")
            _require(int(length) <= limit, "response_size")
        chunks, count = [], 0
        while True:
            _remaining(deadline)
            if connection.sock is not None:
                connection.sock.settimeout(_remaining(deadline))
            chunk = response.read(min(65536, limit + 1 - count))
            if not chunk:
                break
            count += len(chunk)
            _require(count <= limit, "response_size")
            chunks.append(chunk)
        _remaining(deadline)
        return HTTPReply(response.status, fields, b"".join(chunks))
    finally:
        if response is not None:
            response.close()
        connection.close()


def _operation(kind, argument, token, deadline, limit, exchange, clock=time.monotonic):
    _remaining(deadline, clock)
    target = API_ORIGIN + (argument if kind == "json" else f"{API}/actions/artifacts/{argument}/zip")
    common = {"User-Agent": "ClassVision-TrustedRelease/1", "Accept-Encoding": "identity"}
    headers = {**common, "Authorization": "Bearer " + token,
               "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION}
    response = exchange(target, headers, limit, deadline)
    _remaining(deadline, clock)
    fields = _reply_headers(response)
    if kind == "artifact" and response.status == 302:
        target = _storage_url(fields.get("location"))
        # Construct a new header set: never send auth/cookies/API headers to storage.
        response = exchange(target, {**common, "Accept": "application/octet-stream"}, limit, deadline)
        _remaining(deadline, clock)
        fields = _reply_headers(response)
    _require(response.status == 200, "http_status")
    _validate_body(response, fields, limit, kind)
    _remaining(deadline, clock)
    return response.body


def _worker(kind, argument, token, deadline, limit, directory):
    code = "worker_failed"
    try:
        body = _operation(kind, argument, token, deadline, limit, _https_exchange)
        with open(os.path.join(directory, "body"), "xb") as output:
            output.write(body)
        code = "ok"
    except ReleaseIOError as error:
        code = error.code
    except BaseException:
        pass
    try:
        with open(os.path.join(directory, "status"), "xb") as output:
            output.write(code.encode("ascii"))
    except BaseException:
        pass


def _stop_worker(process):
    if process is None or process.pid is None:
        return
    if process.is_alive():
        process.terminate()
        process.join(0.25)
    if process.is_alive():
        process.kill()
        process.join(0.25)
    _require(not process.is_alive(), "worker_cleanup_failed")
    process.close()


def _run_worker(kind, argument, token, deadline, limit, *, worker_target=_worker):
    """Bound DNS/headers/body together; only bounded bytes leave a dead worker.

    A timeout accepts no response, then allows at most 0.5s process cleanup
    (OS scheduling is not a hard real-time guarantee). Token travels over the
    multiprocessing bootstrap pipe, never a command-line argument or file.
    """
    process = None
    try:
        with tempfile.TemporaryDirectory(prefix="class-release-http-") as directory:
            try:
                _remaining(deadline)
                process = multiprocessing.get_context("spawn").Process(
                    target=worker_target, args=(kind, argument, token, deadline, limit, directory),
                    daemon=True)
                process.start()
                process.join(_remaining(deadline))
                _require(not process.is_alive(), "deadline_exceeded")
                _remaining(deadline)
                _require(process.exitcode == 0, "worker_failed")
                with open(os.path.join(directory, "status"), "rb") as source:
                    code = source.read(65).decode("ascii")
                if code != "ok":
                    raise ReleaseIOError(code)
                with open(os.path.join(directory, "body"), "rb") as source:
                    body = source.read(limit + 1)
                _require(0 < len(body) <= limit, "response_size")
                _remaining(deadline)
                return body
            finally:
                _stop_worker(process)
    except ReleaseIOError:
        raise
    except Exception:
        raise ReleaseIOError("transport_failed") from None


class GitHubReaders:
    """One shared monotonic budget for all verification callbacks; no retries.

    ``exchange``/``clock`` are trusted test seams, not untrusted plugins. Only the
    default real exchange uses the killable-worker hard-stall containment.
    The caller supplies an existing read credential; no env/credential store is read.
    """

    def __init__(self, token, *, total_timeout=60.0, request_timeout=15.0,
                 exchange=None, clock=time.monotonic):
        _require(type(token) is str and token.isascii() and 0 < len(token) <= 4096
                 and not re.search(r"[\s\x00-\x1f\x7f]", token), "invalid_configuration")
        for number, maximum in ((total_timeout, 120), (request_timeout, 30)):
            _require(type(number) in {int, float} and math.isfinite(number)
                     and 0 < number <= maximum, "invalid_configuration")
        _require(callable(clock) and (exchange is None or callable(exchange))
                 and (exchange is not None or clock is time.monotonic), "invalid_configuration")
        self._token, self._clock, self._exchange = token, clock, exchange
        self._request_timeout = request_timeout
        try:
            self._deadline = clock() + total_timeout
            _remaining(self._deadline, clock)
        except Exception:
            raise ReleaseIOError("invalid_configuration") from None

    def _read(self, kind, argument, limit):
        try:
            _remaining(self._deadline, self._clock)
            deadline = min(self._deadline, self._clock() + self._request_timeout)
            if self._exchange is None:
                body = _run_worker(kind, argument, self._token, deadline, limit)
            else:
                body = _operation(kind, argument, self._token, deadline, limit,
                                  self._exchange, self._clock)
            _remaining(self._deadline, self._clock)
            return body
        except ReleaseIOError:
            raise
        except Exception:
            raise ReleaseIOError("transport_failed") from None

    def read_json(self, relative_api_path):
        _require(type(relative_api_path) is str and len(relative_api_path) <= 512
                 and _PATHS.fullmatch(relative_api_path) is not None, "invalid_api_path")
        return self._read("json", relative_api_path, MAX_JSON)

    def read_artifact(self, artifact_id):
        _require(_positive_id(artifact_id), "invalid_artifact_id")
        return self._read("artifact", artifact_id, MAX_ARCHIVE)


def _same_inode(first, second):
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


class ExclusiveCandidateSink:
    """POSIX-only inert output; existing directories are never reused or deleted.

    A failed write may leave a private incomplete directory. It is never returned
    as a candidate; mere directory existence must never be an activation signal.
    This is descriptor/path safety, not isolation from a malicious same-UID actor.
    """

    def __init__(self, parent):
        try:
            value = os.fspath(parent)
        except Exception:
            raise ReleaseIOError("unsafe_parent") from None
        _require(type(value) is str and value.startswith("/")
                 and not any(ord(c) < 32 for c in value)
                 and all(p not in {".", ".."} for p in value.split("/")), "unsafe_parent")
        self.parent = value.rstrip("/") or "/"

    @staticmethod
    def _files(verified):
        _require(type(verified) is VerifiedRelease and type(verified.files) is tuple
                 and 0 < len(verified.files) <= MAX_MEMBERS, "invalid_candidate")
        selection = verified.selection
        _require(re.fullmatch(_SHA, selection.source_sha or "") is not None
                 and all(_positive_id(x) for x in (selection.run_id, selection.attempt,
                                                  selection.artifact_id)), "invalid_candidate")
        seen, total, files = set(), 0, []
        for item in verified.files:
            _require(type(item) is tuple and len(item) == 2 and type(item[0]) is str
                     and type(item[1]) is bytes, "invalid_candidate")
            name, data = item
            try:
                safe_path(name)
            except Exception:
                raise ReleaseIOError("unsafe_candidate_path") from None
            _require(allowed_file(name) and name.casefold() not in seen, "unsafe_candidate_path")
            seen.add(name.casefold())
            total += len(data)
            _require(len(data) <= MAX_FILE and total <= MAX_ARCHIVE, "invalid_candidate")
            files.append((name, data))
        return sorted(files)

    def __call__(self, verified):
        descriptors = []
        try:
            _require(os.name == "posix" and hasattr(os, "O_NOFOLLOW")
                     and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
                     and os.mkdir in os.supports_dir_fd, "sink_unsupported")
            files = self._files(verified)
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            current = os.open("/", flags)
            descriptors.append(current)
            ancestor_entries = []
            for part in filter(None, self.parent.split("/")):
                following = os.open(part, flags, dir_fd=current)
                descriptors.append(following)
                ancestor_entries.append((current, part, os.fstat(following)))
                current = following
            parent_fd = current
            parent_stat = os.fstat(parent_fd)
            _require(parent_stat.st_uid == os.getuid() and stat.S_IMODE(parent_stat.st_mode) == 0o700,
                     "unsafe_parent")
            selected = verified.selection
            name = f"candidate-{selected.source_sha}-{selected.run_id}-{selected.attempt}-{selected.artifact_id}"
            try:
                os.mkdir(name, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                raise ReleaseIOError("candidate_exists") from None
            root = os.open(name, flags, dir_fd=parent_fd)
            descriptors.append(root)
            opened = {(): root}
            directory_entries = [(parent_fd, name, os.fstat(root))]
            file_entries = []
            for filename, data in files:
                parts = filename.split("/")
                prefix = ()
                for part in parts[:-1]:
                    child = prefix + (part,)
                    if child not in opened:
                        os.mkdir(part, 0o700, dir_fd=opened[prefix])
                        fd = os.open(part, flags, dir_fd=opened[prefix])
                        descriptors.append(fd)
                        opened[child] = fd
                        directory_entries.append((opened[prefix], part, os.fstat(fd)))
                    prefix = child
                directory = opened[prefix]
                fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory)
                try:
                    view = memoryview(data)
                    while view:
                        written = os.write(fd, view)
                        _require(written > 0, "sink_failed")
                        view = view[written:]
                    os.fsync(fd)
                    status = os.fstat(fd)
                    named = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
                    _require(stat.S_ISREG(status.st_mode) and status.st_nlink == 1
                             and _same_inode(status, named) and stat.S_ISREG(named.st_mode)
                             and status.st_size == len(data) and status.st_uid == os.getuid()
                             and stat.S_IMODE(status.st_mode) == 0o600, "candidate_changed")
                    file_entries.append((directory, parts[-1], status))
                finally:
                    os.close(fd)
            for parent, child, expected in ancestor_entries:
                actual = os.stat(child, dir_fd=parent, follow_symlinks=False)
                _require(stat.S_ISDIR(actual.st_mode) and _same_inode(actual, expected), "candidate_changed")
            final_parent = os.fstat(parent_fd)
            _require(final_parent.st_uid == os.getuid()
                     and stat.S_IMODE(final_parent.st_mode) == 0o700, "candidate_changed")
            for parent, child, expected in directory_entries:
                actual = os.stat(child, dir_fd=parent, follow_symlinks=False)
                _require(stat.S_ISDIR(actual.st_mode) and _same_inode(actual, expected)
                         and actual.st_uid == os.getuid()
                         and stat.S_IMODE(actual.st_mode) == 0o700, "candidate_changed")
            for parent, child, expected in file_entries:
                actual = os.stat(child, dir_fd=parent, follow_symlinks=False)
                _require(stat.S_ISREG(actual.st_mode) and _same_inode(actual, expected)
                         and actual.st_nlink == 1 and actual.st_size == expected.st_size
                         and actual.st_uid == os.getuid()
                         and stat.S_IMODE(actual.st_mode) == 0o600, "candidate_changed")
            for fd in reversed(tuple(opened.values())):
                os.fsync(fd)
            os.fsync(parent_fd)
            return Path(self.parent) / name
        except ReleaseIOError:
            raise
        except Exception:
            raise ReleaseIOError("sink_failed") from None
        finally:
            for fd in reversed(descriptors):
                os.close(fd)
