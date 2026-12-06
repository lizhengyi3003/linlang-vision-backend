import io
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from scripts import deploy_home


@unittest.skipUnless(os.name == "posix", "HOME deploy uses Linux filesystem semantics")
class HomeReleaseTests(unittest.TestCase):
    sha = "a" * 40
    previous_sha = "b" * 40

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.root = self.home / "releases"
        self.legacy = self.home / "legacy"
        self.control = self.home / "unit.d"
        for directory in (self.root, self.legacy, self.control):
            directory.mkdir()
        for name in deploy_home.RUNTIME_PATHS:
            path = self.legacy / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.source = self.home / "backend.tar"
        with tarfile.open(self.source, "w", format=tarfile.PAX_FORMAT,
                          pax_headers={"comment": self.sha}) as archive:
            payload = b"#!/usr/bin/env bash\n"
            script = tarfile.TarInfo("scripts/run.sh")
            script.size = len(payload)
            archive.addfile(script, io.BytesIO(payload))
            archive.addfile(tarfile.TarInfo("runtime/dsh/package.json"))
        self.current = self.root / "current"
        self.dropin = self.control / "20-release.conf"

    def activate(self, health_responses, loaded_error=None):
        with (patch.object(deploy_home, "check_compatibility") as compatibility,
              patch.object(deploy_home, "service") as service,
              patch.object(deploy_home, "verify_loaded_service", side_effect=loaded_error) as loaded,
              patch.object(deploy_home, "wait_ready", side_effect=health_responses) as health):
            trace = Mock()
            trace.attach_mock(service, "service")
            trace.attach_mock(loaded, "loaded")
            try:
                deploy_home.activate(self.root, self.legacy, self.control, self.sha, self.source)
            finally:
                self.compatibility_calls = compatibility.call_args_list
                self.service_calls = service.call_args_list
                self.activation_calls = trace.mock_calls
                self.health_calls = health.call_args_list

    def test_activation_requires_exact_sha_and_is_idempotent(self):
        self.activate([None, self.sha])
        self.assertEqual(self.current.resolve(), self.root / self.sha)
        self.assertIn(f"APP_RELEASE_SHA={self.sha}", self.dropin.read_text())
        self.assertIn(f"WorkingDirectory={self.current}\n", self.dropin.read_text())
        self.assertEqual(self.activation_calls[:3], [
            call.service("daemon-reload"), call.loaded(self.current, self.sha),
            call.service("restart", deploy_home.UNIT),
        ])
        self.assertEqual(self.health_calls, [call(None, timeout=10), call(self.sha)])
        for name in deploy_home.RUNTIME_PATHS:
            self.assertEqual((self.current / name).resolve(), self.legacy / name)
        self.activate([self.sha])
        self.assertEqual(self.service_calls, [])

    def test_first_activation_restores_original_service(self):
        with self.assertRaisesRegex(RuntimeError, "previous service restored"):
            self.activate([None, RuntimeError("not ready"), None])
        self.assertFalse(self.current.is_symlink())
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.service_calls, [
            call("daemon-reload"), call("restart", deploy_home.UNIT),
            call("daemon-reload"), call("restart", deploy_home.UNIT),
        ])

    def test_update_rollback_restores_previous_release_and_checks_its_sha(self):
        previous = self.root / self.previous_sha
        previous.mkdir()
        self.current.symlink_to(previous, target_is_directory=True)
        old_override = b"[Service]\n# previous override\n"
        self.dropin.write_bytes(old_override)
        with self.assertRaisesRegex(RuntimeError, "previous service restored"):
            self.activate([self.previous_sha, RuntimeError("not ready"), self.previous_sha])
        self.assertEqual(self.current.resolve(), previous)
        self.assertEqual(self.dropin.read_bytes(), old_override)
        self.assertEqual(self.health_calls, [
            call(self.previous_sha, timeout=10), call(self.sha), call(self.previous_sha),
        ])

    def test_mismatched_archive_cannot_change_service(self):
        with self.assertRaisesRegex(ValueError, "Archive Git revision"):
            deploy_home.prepare_release(self.root, self.previous_sha, self.source, self.legacy)
        self.assertFalse(self.current.is_symlink())
        self.assertFalse(self.dropin.exists())

    def test_loaded_mismatch_preserves_original_running_service(self):
        with self.assertRaisesRegex(RuntimeError, "previous service restored"):
            self.activate([None, None], RuntimeError("loaded configuration mismatch"))
        self.assertFalse(self.current.is_symlink())
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.service_calls, [call("daemon-reload"), call("daemon-reload")])
        self.assertEqual(self.health_calls, [call(None, timeout=10), call(None)])

    def test_loaded_mismatch_preserves_previous_release_without_restart(self):
        previous = self.root / self.previous_sha
        previous.mkdir()
        self.current.symlink_to(previous, target_is_directory=True)
        old_override = b"[Service]\n# previous override\n"
        self.dropin.write_bytes(old_override)
        with self.assertRaisesRegex(RuntimeError, "previous service restored"):
            self.activate([self.previous_sha, self.previous_sha], RuntimeError("mismatch"))
        self.assertEqual(self.current.resolve(), previous)
        self.assertEqual(self.dropin.read_bytes(), old_override)
        self.assertEqual(self.service_calls, [call("daemon-reload"), call("daemon-reload")])
        self.assertEqual(self.health_calls, [
            call(self.previous_sha, timeout=10), call(self.previous_sha),
        ])

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd parser unavailable")
    def test_real_systemd_parser_rejects_original_quoted_working_directory(self):
        self.activate([None, self.sha])
        unit = self.home / "linlang-verify.service"
        prefix = "[Unit]\nDefaultDependencies=no\n[Service]\nType=oneshot\n"
        override = self.dropin.read_text()
        unit.write_text(prefix + override)
        valid = subprocess.run(["systemd-analyze", "verify", "--man=no", str(unit)],
                               capture_output=True, text=True)
        self.assertEqual(valid.returncode, 0, valid.stderr)
        quoted = override.replace(f"WorkingDirectory={self.current}\n",
                                  f'WorkingDirectory="{self.current}"\n')
        unit.write_text(prefix + quoted)
        invalid = subprocess.run(["systemd-analyze", "verify", "--man=no", str(unit)],
                                 capture_output=True, text=True)
        self.assertIn("WorkingDirectory= path is not absolute", invalid.stderr)


class LoadedServiceTests(unittest.TestCase):
    sha = "a" * 40
    current = Path("/home/test/linlang-releases/current")

    def properties(self, **updates):
        state = {
            "LoadState": "loaded",
            "WorkingDirectory": str(self.current),
            "ExecStart": (f"{{ path=/bin/bash ; argv[]=/bin/bash {self.current}/scripts/run.sh ; "
                          "ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; "
                          "pid=0 ; code=(null) ; status=0/0 }"),
            "Environment": f'"TOKEN=secret with spaces" APP_RELEASE_SHA={self.sha}',
        }
        state.update(updates)
        return "\n".join(f"{key}={value}" for key, value in state.items()) + "\n"

    def verify(self, output, returncode=0):
        result = subprocess.CompletedProcess([], returncode, output, "hidden diagnostic secret")
        with (patch.object(deploy_home.subprocess, "run", return_value=result) as inspect,
              patch("sys.stdout", new_callable=io.StringIO) as log):
            try:
                deploy_home.verify_loaded_service(self.current, self.sha)
            finally:
                self.logged = log.getvalue()
                self.inspect_kwargs = inspect.call_args.kwargs

    def test_loaded_properties_match_without_logging_environment(self):
        self.verify(self.properties())
        self.assertTrue(self.inspect_kwargs["capture_output"])
        self.assertIn("APP_RELEASE_SHA=match", self.logged)
        self.assertNotIn("secret", self.logged)
        self.assertNotIn("TOKEN", self.logged)
        self.assertNotIn(self.sha, self.logged)

    def test_ignored_quoted_directory_and_each_other_mismatch_fail_closed(self):
        cases = [
            {"WorkingDirectory": "/home/test/legacy"},
            {"WorkingDirectory": f'"{self.current}"'},
            {"LoadState": "bad-setting"},
            {"ExecStart": "{ path=/bin/bash ; argv[]=/bin/bash /old/run.sh ; ignore_errors=no ; }"},
            {"ExecStart": self.properties().split("ExecStart=", 1)[1].split("\n", 1)[0] + " {}"},
            {"Environment": "TOKEN=secret APP_RELEASE_SHA=" + "b" * 40},
            {"Environment": "TOKEN=secret"},
            {"Environment": 'TOKEN="unterminated secret'},
        ]
        for changes in cases:
            with self.subTest(property=next(iter(changes))):
                with self.assertRaisesRegex(RuntimeError, "does not match"):
                    self.verify(self.properties(**changes))
                self.assertNotIn("secret", self.logged)

    def test_failed_inspection_cannot_pass_or_leak_captured_output(self):
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            self.verify(self.properties(), returncode=1)
        self.assertNotIn("secret", self.logged)

    def test_inspection_timeout_does_not_expose_partial_environment(self):
        failure = subprocess.TimeoutExpired(["systemctl"], 15, output="TOKEN=secret")
        with patch.object(deploy_home.subprocess, "run", side_effect=failure):
            with self.assertRaisesRegex(RuntimeError, "Could not inspect") as raised:
                deploy_home.verify_loaded_service(self.current, self.sha)
        self.assertTrue(raised.exception.__suppress_context__)
        self.assertNotIn("secret", str(raised.exception))
