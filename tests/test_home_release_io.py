"""Synthetic HTTP/worker and private temporary-directory tests. Never use a key."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import ssl
import stat
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from scripts import home_release_io as hio
from scripts import verify_release as vr
from test_verify_release import Evidence, NOW

TOKEN = "synthetic-not-a-real-token"
STORAGE = "https://productionresultssa17.blob.core.windows.net/inert/archive?sig=NOT_A_KEY"
POSIX = os.name == "posix" and hasattr(os, "O_NOFOLLOW")


def reply(body=b"{}", *, kind="json", status=200, headers=()):
    content_type = "application/json" if kind == "json" else "application/zip"
    return hio.HTTPReply(status, (("Content-Type", content_type),) + tuple(headers), body)


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


def successful_worker(kind, argument, token, deadline, limit, directory):
    Path(directory, "body").write_bytes(b"synthetic")
    Path(directory, "status").write_bytes(b"ok")


def hung_worker(kind, argument, token, deadline, limit, directory):
    time.sleep(30)


def oversized_worker(kind, argument, token, deadline, limit, directory):
    Path(directory, "body").write_bytes(b"x" * (limit + 1))
    Path(directory, "status").write_bytes(b"ok")


def secret_error_worker(kind, argument, token, deadline, limit, directory):
    Path(directory, "status").write_bytes(b"DO_NOT_RELAY_SECRET_URL")


def missing_worker(kind, argument, token, deadline, limit, directory):
    pass


def verified(files=None, *, source="a" * 40):
    return vr.VerifiedRelease(
        vr.Selection(source, 42, 2, 77, "sha256:" + "b" * 64), "c" * 64,
        "d" * 40, tuple(files or (("backend/__init__.py", b""),
                                  ("backend/main.py", b"# inert; never imported\n"))),
        "2026-12-07T00:00:00+00:00")


class ReaderTests(unittest.TestCase):
    def reader(self, response=None, **kwargs):
        self.exchange = Mock(return_value=response or reply())
        return hio.GitHubReaders(TOKEN, exchange=self.exchange, **kwargs)

    def reject(self, code, fn):
        with self.assertRaises(hio.ReleaseIOError) as caught:
            fn()
        self.assertEqual(str(caught.exception), code)
        self.assertNotIn(TOKEN, str(caught.exception))
        return caught.exception

    def test_valid_fixed_api_paths_return_bytes_and_only_fixed_auth_origin(self):
        reader = self.reader()
        paths = [hio.API, hio.API + "/git/ref/heads/main",
                 hio.API + "/actions/workflows/442828060",
                 hio.API + "/actions/runs/42", hio.API + "/actions/runs/42/attempts/2",
                 hio.API + "/actions/runs/42/attempts/2/jobs?per_page=100",
                 hio.API + "/actions/runs/42/artifacts?per_page=100",
                 hio.API + "/actions/artifacts/77", hio.API + "/git/commits/" + "a" * 40,
                 hio.API + "/git/trees/" + "b" * 40 + "?recursive=1"]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(reader.read_json(path), b"{}")
                url, headers, limit, deadline = self.exchange.call_args.args
                self.assertEqual(url, hio.API_ORIGIN + path)
                self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                self.assertEqual(headers["Accept-Encoding"], "identity")
                self.assertEqual(limit, vr.MAX_JSON)
                self.assertGreater(deadline, time.monotonic())

    def test_path_scope_query_canonicalization_and_writes_are_rejected_before_transport(self):
        reader = self.reader()
        for path in [None, "", "https://evil.test", "//api.github.com" + hio.API,
                     hio.API.replace("linlang-vision-backend", "other"), hio.API + "/",
                     hio.API + "/../tokens", hio.API + "/actions/runs/01",
                     hio.API + "/actions/workflows/1", hio.API + "/git/refs/heads/main",
                     hio.API + "/actions/runs/42/artifacts?per_page=100&page=2",
                     hio.API + "/actions/runs/42\r\nAuthorization: bad",
                     hio.API + "/actions/runs/%34%32", hio.API + "/actions/artifacts/77/zip"]:
            with self.subTest(path=path):
                self.reject("invalid_api_path", lambda: reader.read_json(path))
        self.exchange.assert_not_called()

    def test_bad_configuration_and_artifact_ids_fail_closed(self):
        for token in [None, "", "x\ny", " leading", "非ASCII", "a" * 4097]:
            self.reject("invalid_configuration", lambda: hio.GitHubReaders(token))
        for kwargs in [{"total_timeout": 0}, {"total_timeout": float("nan")},
                       {"total_timeout": 121}, {"request_timeout": True},
                       {"request_timeout": 31}, {"clock": Clock()}]:
            self.reject("invalid_configuration", lambda: hio.GitHubReaders(TOKEN, **kwargs))
        reader = self.reader()
        for value in [0, -1, True, "77", 10**20]:
            self.reject("invalid_artifact_id", lambda: reader.read_artifact(value))
        self.exchange.assert_not_called()

    def test_artifact_one_storage_redirect_strips_all_github_credentials(self):
        exchange = Mock(side_effect=[hio.HTTPReply(302, (("Location", STORAGE),), b""),
                                     reply(b"synthetic ZIP", kind="zip")])
        reader = hio.GitHubReaders(TOKEN, exchange=exchange)
        self.assertEqual(reader.read_artifact(77), b"synthetic ZIP")
        self.assertEqual(exchange.call_count, 2)
        first, second = [call.args for call in exchange.call_args_list]
        self.assertEqual(first[0], hio.API_ORIGIN + hio.API + "/actions/artifacts/77/zip")
        self.assertIn("Authorization", first[1])
        self.assertEqual(second[0], STORAGE)
        self.assertNotIn("Authorization", second[1])
        self.assertNotIn("Cookie", second[1])
        self.assertNotIn("X-GitHub-Api-Version", second[1])
        self.assertEqual(first[3], second[3])
        self.assertEqual(second[2], vr.MAX_ARCHIVE)

    def test_redirect_host_scheme_userinfo_fragment_port_and_chain_are_rejected(self):
        for url in [None, "http://productionresultssa17.blob.core.windows.net/a",
                    "https://evil.test/a", "https://productionresultssa17.blob.core.windows.net.evil/a",
                    "https://user:pass@productionresultssa17.blob.core.windows.net/a",
                    "https://productionresultssa17.blob.core.windows.net:443/a",
                    STORAGE + "#fragment", STORAGE + "\nsecret", STORAGE + " ",
                    "https://productionresultssa17.blob.core.windows.net\\@evil/a",
                    "https://api.github.com/repos/other/a", "//productionresultssa17.blob.core.windows.net/a"]:
            exchange = Mock(return_value=hio.HTTPReply(302, (("Location", url),), b""))
            expected = "invalid_headers" if url is None or "\n" in str(url) else "unsafe_redirect"
            self.reject(expected, lambda: hio.GitHubReaders(TOKEN, exchange=exchange).read_artifact(77))
            self.assertEqual(exchange.call_count, 1)
        exchange = Mock(side_effect=[hio.HTTPReply(302, (("Location", STORAGE),), b""),
                                     hio.HTTPReply(302, (("Location", STORAGE),), b"")])
        self.reject("http_status", lambda: hio.GitHubReaders(TOKEN, exchange=exchange).read_artifact(77))
        self.assertEqual(exchange.call_count, 2)

    def test_json_redirect_and_other_http_statuses_never_follow_or_retry(self):
        for status in [201, 301, 302, 303, 307, 308, 401, 403, 404, 429, 500]:
            reader = self.reader(hio.HTTPReply(status, (("Location", STORAGE),), TOKEN.encode()))
            self.reject("http_status", lambda: reader.read_json(hio.API))
            self.assertEqual(self.exchange.call_count, 1)

    def test_content_type_encoding_framing_and_body_size(self):
        cases = [
            (reply(headers=(("Content-Length", str(vr.MAX_JSON + 1)),)), "response_size"),
            (reply(headers=(("Content-Length", "9"),)), "response_framing"),
            (reply(headers=(("Content-Length", "2"), ("Transfer-Encoding", "chunked"))), "response_framing"),
            (reply(headers=(("Transfer-Encoding", "gzip"),)), "response_framing"),
            (reply(headers=(("Content-Encoding", "gzip"),)), "response_encoding"),
            (hio.HTTPReply(200, (("Content-Type", "text/html"),), b"{}"), "content_type"),
            (reply(b""), "response_size"),
            (reply(b"x" * (vr.MAX_JSON + 1)), "response_size"),
            (hio.HTTPReply(200, (("Content-Type", "application/json"),), "not bytes"), "response_size"),
        ]
        for response, code in cases:
            with self.subTest(code=code):
                self.reject(code, lambda: self.reader(response).read_json(hio.API))
        self.assertEqual(self.reader(reply(headers=(("Content-Length", "2"),))).read_json(hio.API), b"{}")
        self.assertEqual(self.reader(reply(headers=(("Transfer-Encoding", "chunked"),))).read_json(hio.API), b"{}")
        self.assertEqual(self.reader(reply(b"zip", kind="zip")).read_artifact(77), b"zip")

    def test_duplicate_control_headers_header_injection_and_header_limit(self):
        for response in [
            reply(headers=(("content-type", "application/json"),)),
            reply(headers=(("Content-Length", "2"), ("content-length", "2"))),
            reply(headers=(("Invalid\nName", "value"),)),
            reply(headers=(("X-Value", "bad\nvalue"),)),
            reply(headers=(("X-Value", "a" * hio.MAX_HEADERS),)),
            hio.HTTPReply(True, (), b"{}"),
        ]:
            self.reject("invalid_headers", lambda: self.reader(response).read_json(hio.API))

    def test_total_budget_is_shared_and_late_success_is_never_accepted(self):
        clock = Clock()
        def exchange(*args):
            clock.value += 3
            return reply()
        reader = hio.GitHubReaders(TOKEN, exchange=exchange, clock=clock, total_timeout=5)
        self.assertEqual(reader.read_json(hio.API), b"{}")
        self.reject("deadline_exceeded", lambda: reader.read_json(hio.API))
        self.reject("deadline_exceeded", lambda: reader.read_artifact(77))
        clock = Clock()
        def late(*args):
            clock.value = 3
            return reply()
        reader = hio.GitHubReaders(TOKEN, exchange=late, clock=clock, request_timeout=2)
        self.reject("deadline_exceeded", lambda: reader.read_json(hio.API))

    def test_transport_errors_do_not_relay_urls_token_or_exception_messages(self):
        reader = self.reader()
        self.exchange.side_effect = RuntimeError(TOKEN + STORAGE)
        error = self.reject("transport_failed", lambda: reader.read_json(hio.API))
        self.assertNotIn(STORAGE, repr(error))
        self.assertTrue(error.__suppress_context__)
        self.assertNotIn(TOKEN, repr(reader))

    def test_default_tls_transport_is_get_verified_and_closes_response(self):
        response = Mock(status=200)
        response.getheaders.return_value = [("Content-Type", "application/json"), ("Content-Length", "2")]
        response.read.side_effect = [b"{}", b""]
        connection = Mock(sock=None)
        connection.getresponse.return_value = response
        with patch.object(hio.http.client, "HTTPSConnection", return_value=connection) as factory:
            result = hio._https_exchange(hio.API_ORIGIN + hio.API, {"Accept": "application/json"},
                                        vr.MAX_JSON, time.monotonic() + 5)
        self.assertEqual(result.body, b"{}")
        context = factory.call_args.kwargs["context"]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertEqual(connection.request.call_args.args[0], "GET")
        response.close.assert_called_once()
        connection.close.assert_called_once()

    def test_real_stream_declared_and_actual_limits_close_before_acceptance(self):
        response = Mock(status=200)
        response.getheaders.return_value = [("Content-Type", "application/json"), ("Content-Length", "9")]
        connection = Mock(sock=None)
        connection.getresponse.return_value = response
        with patch.object(hio.http.client, "HTTPSConnection", return_value=connection):
            self.reject("response_size", lambda: hio._https_exchange(
                hio.API_ORIGIN + hio.API, {}, 8, time.monotonic() + 5))
        response.read.assert_not_called()
        response.close.assert_called_once()
        response.reset_mock()
        response.getheaders.return_value = [("Content-Type", "application/json")]
        response.read.return_value = b"x" * 9
        with patch.object(hio.http.client, "HTTPSConnection", return_value=connection):
            self.reject("response_size", lambda: hio._https_exchange(
                hio.API_ORIGIN + hio.API, {}, 8, time.monotonic() + 5))
        self.assertEqual(response.read.call_count, 1)
        response.close.assert_called_once()

    def test_real_worker_boundary_accepts_only_finished_bounded_synthetic_output(self):
        before = {p.pid for p in multiprocessing.active_children()}
        self.assertEqual(hio._run_worker("json", hio.API, TOKEN, time.monotonic() + 8, 32,
                                        worker_target=successful_worker), b"synthetic")
        self.assertEqual({p.pid for p in multiprocessing.active_children()}, before)

    def test_stalled_worker_is_terminated_without_a_late_success_or_orphan(self):
        before = {p.pid for p in multiprocessing.active_children()}
        began = time.monotonic()
        self.reject("deadline_exceeded", lambda: hio._run_worker(
            "json", hio.API, TOKEN, began + 0.5, 32, worker_target=hung_worker))
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual({p.pid for p in multiprocessing.active_children()}, before)

    def test_worker_oversize_missing_output_and_unrecognized_errors_are_closed(self):
        for worker, code in [(oversized_worker, "response_size"),
                             (missing_worker, "transport_failed"),
                             (secret_error_worker, "transport_failed")]:
            with self.subTest(worker=worker.__name__):
                self.reject(code, lambda: hio._run_worker("json", hio.API, TOKEN,
                                                         time.monotonic() + 8, 32,
                                                         worker_target=worker))

    def test_actual_verifier_reads_complete_synthetic_evidence_through_new_adapters(self):
        evidence = Evidence()
        calls = []
        def exchange(url, headers, limit, deadline):
            calls.append((url, dict(headers)))
            if url == hio.API_ORIGIN + hio.API + "/actions/artifacts/77/zip":
                return hio.HTTPReply(302, (("Location", STORAGE),), b"")
            if url == STORAGE:
                return reply(evidence.zip_bytes, kind="zip")
            return reply(evidence.read_json(url[len(hio.API_ORIGIN):]))
        reader = hio.GitHubReaders(TOKEN, exchange=exchange)
        emitted = []
        result = vr.verify_release(evidence.selected, evidence.policy,
                                   read_json=reader.read_json, read_artifact=reader.read_artifact,
                                   now=lambda: NOW, emit_candidate=emitted.append)
        self.assertEqual(emitted, [result])
        self.assertEqual(dict(result.files), evidence.files)
        self.assertTrue(all(url.startswith(hio.API_ORIGIN + hio.API) or url == STORAGE
                            for url, headers in calls))
        self.assertNotIn("Authorization", [h for url, h in calls if url == STORAGE][0])


@unittest.skipUnless(POSIX, "Candidate sink intentionally requires Linux/POSIX no-follow descriptors")
class SinkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.parent = self.root / "candidates"
        self.parent.mkdir(mode=0o700)
        self.sink = hio.ExclusiveCandidateSink(self.parent)

    def reject(self, fn, code=None):
        with self.assertRaises(hio.ReleaseIOError) as caught:
            fn()
        if code:
            self.assertEqual(str(caught.exception), code)
        self.assertNotIn(TOKEN, str(caught.exception))

    def target(self, source="a" * 40):
        return self.parent / ("candidate-" + source + "-42-2-77")

    def test_new_output_has_only_exact_inert_bytes_and_private_ordinary_modes(self):
        value = verified((("backend/main.py", b"raise AssertionError('DO NOT IMPORT')\n"),
                          ("backend/__init__.py", b""),
                          ("migrations/versions/0004_personnel_classification.py", b"# NEVER MIGRATE\n")))
        result = self.sink(value)
        self.assertEqual(result, self.target())
        actual = {p.relative_to(result).as_posix(): p.read_bytes()
                  for p in result.rglob("*") if p.is_file()}
        self.assertEqual(actual, dict(value.files))
        for path in [result, *result.rglob("*")]:
            mode = path.stat()
            self.assertEqual(stat.S_IMODE(mode.st_mode), 0o700 if path.is_dir() else 0o600)
            if path.is_file():
                self.assertEqual(mode.st_nlink, 1)

    def test_existing_candidate_directory_file_and_symlink_are_never_reused(self):
        output = self.sink(verified())
        before = {p.relative_to(output).as_posix(): p.read_bytes() for p in output.rglob("*") if p.is_file()}
        self.reject(lambda: self.sink(verified()), "candidate_exists")
        self.assertEqual({p.relative_to(output).as_posix(): p.read_bytes()
                          for p in output.rglob("*") if p.is_file()}, before)
        for source, as_link in [("b" * 40, False), ("c" * 40, True)]:
            destination = self.target(source)
            if as_link:
                destination.symlink_to(self.root, target_is_directory=True)
            else:
                destination.write_bytes(b"do not overwrite")
            self.reject(lambda: self.sink(verified(source=source)), "candidate_exists")
            self.assertTrue(destination.is_symlink() if as_link else destination.read_bytes() == b"do not overwrite")

    def test_parent_must_be_existing_private_owned_directory_without_symlink_ancestors(self):
        self.parent.chmod(0o755)
        self.reject(lambda: self.sink(verified()), "unsafe_parent")
        self.assertEqual(list(self.parent.iterdir()), [])
        self.parent.chmod(0o700)
        link = self.root / "link"
        link.symlink_to(self.parent, target_is_directory=True)
        self.reject(lambda: hio.ExclusiveCandidateSink(link)(verified()))
        self.reject(lambda: hio.ExclusiveCandidateSink(self.root / "absent")(verified()))
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_invalid_parent_and_unsupported_platform_fail_without_creating_output(self):
        for parent in [None, "relative", "/tmp/../escape", "/tmp/./escape", "/tmp/secret\n"]:
            self.reject(lambda: hio.ExclusiveCandidateSink(parent), "unsafe_parent")
        with patch.object(hio.os, "name", "nt"):
            self.reject(lambda: self.sink(verified()), "sink_unsupported")
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_path_traversal_control_helpers_private_data_and_case_collisions_rejected_before_mkdir(self):
        for path in ["../x", "/absolute.py", ".env", "backend/../secret.py", "backend/CON.py",
                     "backend/a\\b.py", "models/model.py", "runtime/dsh/node_modules/secret.py",
                     "scripts/home_release_io.py", "scripts/verify_release.py", "docs/readme.md"]:
            self.reject(lambda: self.sink(verified(((path, b"inert"),))), "unsafe_candidate_path")
        self.reject(lambda: self.sink(verified((("backend/A.py", b"a"),
                                                ("backend/a.py", b"b")))), "unsafe_candidate_path")
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_member_file_total_limits_and_nonbytes_rejected_before_output(self):
        candidates = [replace(verified(), files=()), replace(verified(), files=[]),
                      replace(verified(), files=(("backend/a.py", "not bytes"),)),
                      verified((("backend/a.py", b"x" * (vr.MAX_FILE + 1)),)),
                      verified(tuple((f"backend/m{i}.py", b"x") for i in range(vr.MAX_MEMBERS + 1))),
                      verified(tuple((f"backend/m{i}.py", b"x" * vr.MAX_FILE) for i in range(9)))]
        for value in candidates:
            self.reject(lambda: self.sink(value), "invalid_candidate")
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_partial_os_writes_are_completed_and_zero_progress_is_not_success(self):
        original = os.write
        with patch.object(hio.os, "write", side_effect=lambda fd, data: original(fd, data[:2])):
            result = self.sink(verified())
        self.assertEqual((result / "backend/main.py").read_bytes(), dict(verified().files)["backend/main.py"])
        with patch.object(hio.os, "write", return_value=0):
            self.reject(lambda: self.sink(verified(source="b" * 40)), "sink_failed")
        self.reject(lambda: self.sink(verified(source="b" * 40)), "candidate_exists")

    def test_root_rename_and_symlink_swap_is_detected_without_writing_outside(self):
        outside = self.root / "outside"
        outside.mkdir()
        original, changed = os.write, []
        def swap(fd, data):
            count = original(fd, data)
            if not changed:
                self.target().rename(self.root / "moved")
                self.target().symlink_to(outside, target_is_directory=True)
                changed.append(True)
            return count
        with patch.object(hio.os, "write", side_effect=swap):
            self.reject(lambda: self.sink(verified()), "candidate_changed")
        self.assertEqual(list(outside.iterdir()), [])

    def test_leaf_symlink_swap_is_detected_and_existing_target_is_preserved(self):
        victim = self.root / "victim"
        victim.write_bytes(b"preserve")
        original, changed = os.write, []
        def swap(fd, data):
            count = original(fd, data)
            if not changed:
                leaf = self.target() / "backend/main.py"
                leaf.unlink()
                leaf.symlink_to(victim)
                changed.append(True)
            return count
        with patch.object(hio.os, "write", side_effect=swap):
            self.reject(lambda: self.sink(verified()), "candidate_changed")
        self.assertEqual(victim.read_bytes(), b"preserve")

    def test_fs_failure_is_sanitized_and_partial_candidate_not_reused(self):
        with patch.object(hio.os, "fsync", side_effect=OSError(TOKEN + " private path")):
            self.reject(lambda: self.sink(verified()), "sink_failed")
        self.reject(lambda: self.sink(verified()), "candidate_exists")

    def test_parent_namespace_swap_cannot_return_a_different_lexical_path(self):
        outside = self.root / "outside"
        outside.mkdir()
        original, changed = os.write, []
        def swap(fd, data):
            count = original(fd, data)
            if not changed:
                self.parent.rename(self.root / "old-parent")
                self.parent.symlink_to(outside, target_is_directory=True)
                changed.append(True)
            return count
        with patch.object(hio.os, "write", side_effect=swap):
            self.reject(lambda: self.sink(verified()), "candidate_changed")
        self.assertEqual(list(outside.iterdir()), [])

    def test_previous_file_namespace_is_rechecked_after_later_writes(self):
        victim = self.root / "victim"
        victim.write_bytes(b"preserve")
        original, changed = os.write, []
        def swap(fd, data):
            count = original(fd, data)
            if not changed:
                leaf = self.target() / "backend/__init__.py"
                leaf.unlink()
                leaf.symlink_to(victim)
                changed.append(True)
            return count
        with patch.object(hio.os, "write", side_effect=swap):
            self.reject(lambda: self.sink(verified()), "candidate_changed")
        self.assertEqual(victim.read_bytes(), b"preserve")

    def test_directory_permission_change_is_detected_before_return(self):
        original = os.write
        def widen(fd, data):
            result = original(fd, data)
            self.target().chmod(0o755)
            return result
        with patch.object(hio.os, "write", side_effect=widen):
            self.reject(lambda: self.sink(verified()), "candidate_changed")

    def test_concurrent_same_identity_has_one_exclusive_winner(self):
        def emit(_):
            try:
                return self.sink(verified())
            except hio.ReleaseIOError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(emit, range(2)))
        self.assertEqual(results.count("candidate_exists"), 1)
        self.assertEqual(sum(isinstance(x, Path) for x in results), 1)
        self.assertEqual(len(list(self.parent.iterdir())), 1)

    def test_real_verifier_callback_to_sink_is_inert_and_keeps_source_byte_identity(self):
        evidence = Evidence()
        emitted = []
        result = evidence.verify(sink=lambda value: emitted.append(self.sink(value)))
        self.assertEqual(len(emitted), 1)
        for name, data in result.files:
            actual = (emitted[0] / name).read_bytes()
            self.assertEqual(hashlib.sha256(actual).digest(), hashlib.sha256(data).digest())
        self.assertEqual(set(p.relative_to(emitted[0]).as_posix()
                             for p in emitted[0].rglob("*") if p.is_file()), set(evidence.files))


if __name__ == "__main__":
    unittest.main()
