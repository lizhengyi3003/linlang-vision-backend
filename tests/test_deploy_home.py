import io
import os
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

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

    def activate(self, health_responses):
        with (patch.object(deploy_home, "check_compatibility") as compatibility,
              patch.object(deploy_home, "service") as service,
              patch.object(deploy_home, "wait_ready", side_effect=health_responses) as health):
            try:
                deploy_home.activate(self.root, self.legacy, self.control, self.sha, self.source)
            finally:
                self.compatibility_calls = compatibility.call_args_list
                self.service_calls = service.call_args_list
                self.health_calls = health.call_args_list

    def test_activation_requires_exact_sha_and_is_idempotent(self):
        self.activate([None, self.sha])
        self.assertEqual(self.current.resolve(), self.root / self.sha)
        self.assertIn(f"APP_RELEASE_SHA={self.sha}", self.dropin.read_text())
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
