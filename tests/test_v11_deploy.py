"""Linux transactions in temporary trees. No real service, HTTP, accounts or DB."""

from contextlib import contextmanager
from email.message import Message
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import v11_deploy as deploy
from scripts import v11_health as health
from scripts import v11_start
from scripts import v11_source
from scripts.verify_release import VerificationError
from test_v11_source import AppEvidence, SHA

OLD = "f" * 40


@unittest.skipUnless(os.name == "posix", "Linux host")
class TransactionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "deploy-state"
        self.state.mkdir(mode=0o700)
        self.releases = self.root / "releases"
        self.releases.mkdir(mode=0o700)
        self.evidence = AppEvidence()
        self.old = self.releases / OLD
        self.link = self.root / "current"
        self.link.symlink_to(self.old)
        for name, data in self.evidence.files.items():
            target = self.old / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        self.env = self.root / "shared/app.env"
        self.env.parent.mkdir()
        self.env.write_bytes(b"inert")
        self.data = self.root / "data"
        self.data.mkdir()
        (self.data / "sentinel").write_bytes(b"untouched")
        self.service = Mock(spec=health.Service)
        self.factory = Mock(return_value=self.evidence.source)
        self.observed = []

        def restart(*, rollback):
            self.observed.append((rollback, deploy.current(self.root)))

        self.service.restart.side_effect = restart

    def poll(self):
        return deploy.poll(self.root, self.service, self.factory)

    def tearDown(self):
        self.assertEqual(self.env.read_bytes(), b"inert")
        self.assertEqual((self.data / "sentinel").read_bytes(), b"untouched")
        self.assertEqual((self.old / "app.py").read_bytes(), b"do not import\n")

    def test_verified_publish_real_files_atomic_link_and_idempotent_next_tick(self):
        self.assertEqual(self.poll(), "committed")
        self.assertEqual(self.observed, [(False, SHA)])
        self.assertEqual(deploy.current(self.root), SHA)
        self.assertEqual(self.link.readlink(), Path("releases") / SHA)
        for name, data in self.evidence.files.items():
            self.assertEqual((self.link / name).read_bytes(), data)
        self.assertEqual(self.poll(), "current")
        self.assertEqual(self.evidence.downloads, [77])
        self.service.restart.assert_called_once_with(rollback=False)
        self.service.wait.assert_called_once_with(SHA)
        state = deploy.load(self.state)
        self.assertEqual((state["phase"], state["previous"], state["run_id"]), ("committed", OLD, 42))
        self.assertEqual(state["artifact_digest"], self.evidence.artifact["digest"])

    def test_failure_rolls_back_rechecks_and_quarantines_sha_across_reruns(self):
        self.service.wait.side_effect = [VerificationError("not_ready"), None]
        self.assertEqual(self.poll(), "rolled_back")
        self.assertEqual(deploy.current(self.root), OLD)
        self.assertEqual(self.observed, [(False, SHA), (True, OLD)])
        self.assertEqual([c.args for c in self.service.wait.call_args_list], [(SHA,), (OLD,)])
        self.assertEqual(deploy.load(self.state)["failed"], [SHA])
        self.evidence.source.select = Mock(side_effect=AssertionError("no new attempt"))
        self.assertEqual(self.poll(), "quarantined")
        self.assertEqual(self.evidence.downloads, [77])

    def test_restart_error_restores_pointer_and_resets_service(self):
        self.service.restart.side_effect = [subprocess.TimeoutExpired("inert", 1), None]
        self.assertEqual(self.poll(), "rolled_back")
        self.assertEqual(self.link.resolve(), self.old)
        self.service.wait.assert_called_once_with(OLD)

    def test_rollback_failure_stops_before_any_network_or_retry(self):
        self.service.wait.side_effect = OSError("not ready")
        with self.assertRaisesRegex(VerificationError, "rollback_failed"):
            self.poll()
        self.assertEqual(self.link.resolve(), self.old)
        self.assertEqual(deploy.load(self.state)["phase"], "hold")
        with self.assertRaisesRegex(VerificationError, "rollback_requires_operator"):
            self.poll()
        self.factory.assert_called_once()
        self.assertEqual(len(self.observed), 2)

    def test_interrupted_switch_recovers_before_auth_even_when_offline(self):
        self.service.wait.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.poll()
        self.assertEqual(deploy.load(self.state)["phase"], "switching")
        self.assertEqual(self.link.resolve(), self.releases / SHA)
        self.factory.side_effect = AssertionError("no network or credential needed for recovery")
        self.service.wait.side_effect = None
        self.assertEqual(self.poll(), "rolled_back")
        self.assertEqual(self.observed, [(False, SHA), (True, OLD)])
        self.service.wait.assert_called_with(OLD)

    def test_flock_rejects_competitor_without_auth(self):
        with deploy.lease(self.state):
            with self.assertRaises(BlockingIOError):
                self.poll()
        self.factory.assert_not_called()

    def test_unsafe_current_and_release_collision_never_overwritten(self):
        self.link.unlink()
        self.link.symlink_to(self.data)
        with self.assertRaisesRegex(VerificationError, "current_target"):
            self.poll()
        self.factory.assert_not_called()
        self.link.unlink()
        self.link.symlink_to(self.old)
        (self.releases / SHA).symlink_to(self.data)
        with self.assertRaisesRegex(VerificationError, "release_exists"):
            self.poll()
        self.assertTrue((self.releases / SHA).is_symlink())
        self.assertEqual(self.link.resolve(), self.old)
        self.service.restart.assert_not_called()

    def test_credential_file_and_permissions_are_explicit(self):
        auth = self.root / "auth"
        auth.mkdir(mode=0o700)
        token = auth / "github-read"
        with patch.dict(os.environ, {"GH_TOKEN": "not-used", "GITHUB_TOKEN": "not-used"}):
            with self.assertRaises(FileNotFoundError):
                v11_source.host_reader(auth)
        token.symlink_to(self.env)
        with self.assertRaises(OSError):
            v11_source.host_reader(auth)
        token.unlink()
        token.write_bytes(b"inert\n")
        token.chmod(0o644)
        with self.assertRaisesRegex(VerificationError, "credential_permissions"):
            v11_source.host_reader(auth)
        token.chmod(0o400)
        with patch.object(v11_source, "GitHubReaders") as reader:
            v11_source.host_reader(auth)
            reader.assert_called_once_with("inert", total_timeout=120)

    def test_bad_bytes_recorded_once_and_different_artifact_can_proceed(self):
        self.evidence.package(fields={"event": "workflow_dispatch"})
        with self.assertRaisesRegex(VerificationError, "app_manifest"):
            self.poll()
        self.assertEqual(self.poll(), "rejected_artifact")
        self.assertEqual(self.evidence.downloads, [77])
        self.assertFalse(self.service.restart.called)
        self.evidence.package()
        self.assertEqual(self.poll(), "committed")
        self.assertEqual(self.evidence.downloads, [77, 77])

    def test_transient_download_error_does_not_quarantine_good_package(self):
        with patch.object(self.evidence, "read_artifact", side_effect=TimeoutError()):
            with self.assertRaisesRegex(VerificationError, "artifact_read_failed"):
                self.poll()
        self.assertEqual(self.link.resolve(), self.old)
        self.assertFalse((self.state / deploy.REJECTED).exists())
        self.assertEqual(self.poll(), "committed")

    def test_already_consumed_run_cannot_replace_newer_release(self):
        deploy.save(self.state, {"phase": "committed", "source_sha": OLD, "previous": "c"*40,
                                 "failed": [], "watermark": 43})
        with self.assertRaisesRegex(VerificationError, "old_run"):
            self.poll()
        self.assertFalse(self.evidence.downloads)
        self.service.restart.assert_not_called()

    def test_current_mutation_during_activation_never_overwrites_external_pointer(self):
        other = self.releases / ("c" * 40)
        other.mkdir()

        def drift(_head):
            self.link.unlink()
            self.link.symlink_to(other)

        self.service.wait.side_effect = drift
        with self.assertRaisesRegex(VerificationError, "rollback_failed"):
            self.poll()
        self.assertEqual(self.link.resolve(), other)
        self.assertEqual(deploy.load(self.state)["phase"], "hold")
        self.service.restart.assert_called_once_with(rollback=False)

    def test_unhealthy_baseline_cannot_become_rollback_target(self):
        self.service.check.side_effect = VerificationError("mismatch")
        with self.assertRaisesRegex(VerificationError, "mismatch"):
            self.poll()
        self.assertEqual(list(self.releases.iterdir()), [self.old])
        self.service.restart.assert_not_called()

    def test_staged_bytes_and_extra_files_rechecked_before_activation(self):
        for path in ("app.py", "unexpected.py"):
            def change(_sha):
                staged, = self.releases.glob(".stage-*")
                (staged / path).write_bytes(b"changed")

            self.service.check.side_effect = change
            with self.subTest(path=path), self.assertRaisesRegex(VerificationError, "staging_drift"):
                self.poll()
            self.assertEqual(self.link.resolve(), self.old)
            self.assertEqual(list(self.releases.iterdir()), [self.old])
            self.assertFalse((self.state / deploy.JOURNAL).exists())
        self.service.restart.assert_not_called()

    def test_late_main_change_abandons_staging_and_leaves_current_alone(self):
        def advance(_sha):
            self.evidence.api["/git/ref/heads/main"]["object"]["sha"] = "a" * 39 + "b"
        self.service.check.side_effect = advance
        with self.assertRaisesRegex(VerificationError, "main_changed"):
            self.poll()
        self.assertEqual(list(self.releases.iterdir()), [self.old])
        self.service.restart.assert_not_called()

    def test_runtime_and_schema_changes_blocked_before_switch(self):
        for name in ("requirements-app.txt", "app/models/entities.py", "app/models/new.py"):
            files = {**self.evidence.files, name: b"# changed\n"}
            with self.assertRaisesRegex(VerificationError, "schema_change|runtime_change"):
                deploy.compatible(self.old, files)
        self.evidence.files["app/models/database.py"] = b"raise RuntimeError('never import')"
        self.evidence.app_tree()
        self.evidence.package()
        with self.assertRaisesRegex(VerificationError, "runtime_change"):
            self.poll()
        self.assertEqual(self.link.resolve(), self.old)
        self.service.restart.assert_not_called()

    def test_malformed_or_symlinked_state_never_reinitializes(self):
        journal = self.state / deploy.JOURNAL
        journal.write_text('{"phase":"idle"}')
        with self.assertRaises(VerificationError):
            self.poll()
        journal.unlink()
        journal.symlink_to(self.env)
        with self.assertRaises(OSError):
            self.poll()
        self.factory.assert_not_called()

    def test_app_exec_uses_real_directory_and_persistent_storage(self):
        env = {"APP_STORAGE_DIR": str(self.data), "APP_WORKSPACE_DIR": str(self.root / "work"),
               "APP_RELEASE_SHA": "stale"}
        with patch.dict(os.environ, env, clear=True), patch.object(Path, "cwd", return_value=self.old), \
                patch.object(os, "execv") as execute:
            python = self.root / "venv/bin/python"
            python.parent.mkdir(parents=True)
            python.touch()
            v11_start.start(self.root, python)
            self.assertEqual(os.environ["APP_RELEASE_SHA"], OLD)
            self.assertEqual(os.environ["APP_HOST"], "127.0.0.1")
            self.assertEqual(os.environ["APP_PORT"], "18000")
            self.assertEqual(os.environ["WS_PORT"], "8001")
            self.assertEqual(execute.call_args.args[1][-1], "app.py")
            os.environ["APP_STORAGE_DIR"] = str(self.link / "data")
            with self.assertRaises(SystemExit):
                v11_start.start(self.root, python)
            execute.assert_called_once()


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.replies = {
            "/api/health": (200, json.dumps({"status": "ok", "release": SHA, "ws_port": 8001,
                                             "system_name": "v11"}).encode()),
            "/": (302, b""),
            "/login": (200, b'<form id="loginForm"><input id="username"><input id="password">/api/auth/login'),
            "/api/system/config": (200, b'{"system_name":"v11"}'),
            "/api/auth/me": (401, b'{"detail":"login required"}'),
            "/ws/office": (403, b""),
        }
        self.requests = []
        self.connections = []

    def connection(self, host, port, timeout):
        self.assertEqual(host, "127.0.0.1")
        self.assertEqual(timeout, 2)
        conn = Mock()
        self.connections.append(conn)

        def request(method, path, headers):
            self.assertEqual(method, "GET")
            self.assertEqual(headers, {"Connection": "close"})
            self.assertEqual(port, 8001 if path == "/ws/office" else 18000)
            self.requests.append(path)
            status, data = self.replies[path]
            response = Mock(status=status, headers=Message())
            response.read.return_value = data
            if path == "/login":
                response.headers["Content-Type"] = "text/html; charset=utf-8"
            if path == "/":
                response.headers["Location"] = "/login"

            @contextmanager
            def receive():
                yield response

            conn.getresponse.side_effect = receive

        conn.request.side_effect = request
        return conn

    def test_all_expected_loopback_paths_anonymous_and_no_redirect_following(self):
        with patch.object(health.http.client, "HTTPConnection", side_effect=self.connection):
            health.probe(SHA)
        self.assertEqual(self.requests, list(self.replies))
        for conn in self.connections:
            conn.close.assert_called_once()

    def test_mismatched_version_login_and_api_fail_closed(self):
        with patch.object(health.http.client, "HTTPConnection", side_effect=self.connection):
            with self.assertRaisesRegex(VerificationError, "health_version"):
                health.probe(OLD)
            for path, reply in (("/login", (200, b"error")), ("/login", (302, b"")),
                                ("/api/auth/me", (200, b"{}")), ("/ws/office", (200, b"")),
                                ("/api/system/config", (200, b'{"system_name":"wrong"}'))):
                with self.subTest(path=path), patch.dict(self.replies, {path: reply}), \
                        self.assertRaises(VerificationError):
                    health.probe(SHA)

    def test_exact_user_unit_and_no_inherited_credential_environment(self):
        with patch.dict(os.environ, {"GITHUB_TOKEN": "inert", "APP_SECRET_KEY": "inert"}), \
             patch.object(health.subprocess, "run") as run:
            service = health.Service(deploy.ROOT)
            service.restart(rollback=False)
            service.restart(rollback=True)
            self.assertEqual([call.args[0] for call in run.call_args_list], [
                ["/usr/bin/systemctl", "--user", action, "class-vision-v11.service"]
                for action in ("restart", "reset-failed", "restart")])
            for call in run.call_args_list:
                self.assertNotIn("GITHUB_TOKEN", call.kwargs["env"])
                self.assertNotIn("APP_SECRET_KEY", call.kwargs["env"])

    def test_live_process_working_directory_and_pid_must_match(self):
        service = health.Service(deploy.ROOT)
        fields = (f"LoadState=loaded\nNeedDaemonReload=no\nActiveState=active\nMainPID=42\n"
                  f"WorkingDirectory={deploy.ROOT / 'current'}")
        with patch.object(health, "systemctl", return_value=fields) as show, \
             patch.object(Path, "readlink", return_value=deploy.ROOT / "releases" / SHA), \
             patch.object(health, "probe") as probe:
            service.check(SHA)
            probe.assert_called_once_with(SHA)
            with self.assertRaisesRegex(VerificationError, "unit_mismatch"):
                service.check(OLD)
            show.side_effect = [fields, fields.replace("MainPID=42", "MainPID=43")]
            with self.assertRaisesRegex(VerificationError, "unstable_service"):
                service.check(SHA)

    def test_bounded_readiness(self):
        service = health.Service(deploy.ROOT)
        with patch.object(service, "check", side_effect=OSError()), \
             patch.object(health.time, "monotonic", side_effect=[10, 101]):
            with self.assertRaisesRegex(VerificationError, "readiness_timeout"):
                service.wait(SHA)

    def test_no_retry_after_remaining_readiness_budget_is_exhausted(self):
        service = health.Service(deploy.ROOT)
        clock = Mock(return_value=0)

        def almost_out_of_time(_sha):
            if clock.return_value:
                self.fail("started another check after timeout")
            clock.return_value = 89.5
            raise OSError("not ready")

        def advance(seconds):
            clock.return_value += seconds

        with patch.object(health.time, "monotonic", clock), patch.object(health.time, "sleep", advance), \
             patch.object(service, "check", side_effect=almost_out_of_time) as check:
            with self.assertRaisesRegex(VerificationError, "readiness_timeout"):
                service.wait(SHA)
            check.assert_called_once_with(SHA)
            self.assertEqual(clock.return_value, 90)

    def test_readiness_must_finish_before_deadline(self):
        for elapsed in (89.5, 90, 91):
            service = health.Service(deploy.ROOT)
            clock = Mock(return_value=0)
            with self.subTest(elapsed=elapsed), patch.object(health.time, "monotonic", clock), \
                 patch.object(service, "check", side_effect=lambda _: setattr(clock, "return_value", elapsed)):
                if elapsed < 90:
                    service.wait(SHA)
                else:
                    with self.assertRaisesRegex(VerificationError, "readiness_timeout"):
                        service.wait(SHA)
