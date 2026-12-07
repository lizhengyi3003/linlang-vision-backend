"""Execute only a temporary interpreter stub, never uvicorn or application code."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


LAUNCHER = Path(__file__).resolve().parents[1] / "scripts/home_release_launcher.sh"
POSIX = os.name == "posix" and Path("/bin/bash").is_file() and Path("/usr/bin/python3").is_file()
SHA = "a" * 40


@unittest.skipUnless(POSIX, "Launcher needs actual Linux bash; Windows skip is not Linux proof")
class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.runtime = self.root / "trusted-runtime"
        self.candidate = self.root / "candidate"
        for path in [self.runtime / ".venv/bin", self.runtime / ".tools/node/bin", self.candidate / "backend"]:
            path.mkdir(parents=True)
        self.python = self.runtime / ".venv/bin/python"
        self.python.write_text(
            "#!/usr/bin/python3 -I\nimport json,os,sys\n"
            "print(json.dumps({'argv':sys.argv[1:], 'env':dict(os.environ), 'cwd':os.getcwd()}))\n"
            "raise SystemExit(23)\n", encoding="utf-8")
        self.python.chmod(0o700)
        node = self.runtime / ".tools/node/bin/node"
        node.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        node.chmod(0o700)
        (self.candidate / "backend/main.py").write_text("raise AssertionError('NEVER IMPORT')\n", encoding="utf-8")
        (self.candidate / "scripts").mkdir()
        (self.candidate / "scripts/run.sh").write_text("exit 97\n", encoding="utf-8")

    def invoke(self, args=None, env=None, privileged=True):
        argv = ["/bin/bash", *( ["-p"] if privileged else []), str(LAUNCHER)]
        argv += [str(self.runtime), str(self.candidate), SHA, "1", "https://fixture.example"] if args is None else args
        return subprocess.run(argv, capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", **(env or {})}, timeout=5)

    def test_fixed_interpreter_argv_cwd_and_exit_code(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 23, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["cwd"], str(self.candidate))
        self.assertEqual(data["argv"], [
            "-I", "-m", "uvicorn", "backend.main:app", "--app-dir", str(self.candidate),
            "--host", "127.0.0.1", "--port", "8000", "--workers", "1",
            "--ws-max-size", "393216", "--ws-max-queue", "2", "--timeout-graceful-shutdown", "5",
            "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1", "--no-access-log",
        ])
        self.assertEqual(data["env"], {
            "PATH": str(self.runtime / ".tools/node/bin") + ":/usr/bin:/bin", "LANG": "C.UTF-8",
            "APP_DATA_DIR": str(self.runtime / ".app-data"), "APP_MODEL_DIR": str(self.runtime / "models"),
            "DSH_NODE": str(self.runtime / ".tools/node/bin/node"), "APP_RELEASE_SHA": SHA,
            "APP_PUBLIC_MODE": "1", "APP_ORIGINS": "https://fixture.example",
        })
        self.assertNotIn("migrate", data["argv"])
        self.assertNotIn("alembic", data["argv"])

    def test_inherited_startup_parameters_and_shell_hooks_do_not_reach_stub(self):
        marker = self.root / "must-not-exist"
        hook = self.root / "untrusted-hook"
        hook.write_text(f"printf injected > {marker}\n", encoding="utf-8")
        bad = {"BASH_ENV": str(hook), "ENV": str(hook), "PYTHONPATH": str(self.candidate),
               "PYTHONHOME": str(self.candidate), "PYTHONINSPECT": "1", "UVICORN_HOST": "0.0.0.0",
               "UVICORN_PORT": "9999", "UVICORN_WORKERS": "9", "NODE_OPTIONS": "--inspect",
               "SYNTHETIC_SECRET": "not-a-real-secret", "APP_RELEASE_SHA": "wrong",
               "APP_ORIGINS": "https://untrusted.invalid", "APP_PUBLIC_MODE": "0",
               "BASH_FUNC_cd%%": "() { printf injected; }"}
        result = self.invoke(env=bad)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertFalse(marker.exists())
        data = json.loads(result.stdout)
        self.assertNotIn("SYNTHETIC_SECRET", data["env"])
        self.assertNotIn("PYTHONPATH", data["env"])
        self.assertNotIn("UVICORN_HOST", data["env"])
        self.assertEqual(data["env"]["APP_ORIGINS"], "https://fixture.example")
        self.assertEqual(data["env"]["APP_RELEASE_SHA"], SHA)

    def test_missing_extra_or_unprivileged_invocation_refuses(self):
        for args in [[], [str(self.runtime), str(self.candidate), SHA, "1", "https://fixture.example", "--reload"]]:
            result = self.invoke(args=args)
            self.assertEqual(result.returncode, 64)
            self.assertEqual(result.stdout, "")
        self.assertEqual(self.invoke(privileged=False).returncode, 64)

    def test_unapproved_public_config_or_sha_has_no_default(self):
        for sha, mode, origins in [("bad", "1", "https://fixture.example"),
                                   (SHA, "0", "https://fixture.example"), (SHA, "1", ""),
                                   (SHA, "1", "https://fixture.example\nEVIL=1"),
                                   (SHA, "1", "$(touch /tmp/must-not-run)")]:
            with self.subTest(mode=mode, origins=origins):
                result = self.invoke(args=[str(self.runtime), str(self.candidate), sha, mode, origins])
                self.assertEqual(result.returncode, 64)
                self.assertEqual(result.stdout, "")

    def test_missing_runtime_or_entrypoint_refuses(self):
        self.python.unlink()
        result = self.invoke()
        self.assertEqual(result.returncode, 64)
        self.assertEqual(result.stderr.strip(), "release_launcher:runtime_missing")

    def test_symlinked_noncanonical_and_shared_directories_refuse(self):
        link = self.root / "candidate-link"
        link.symlink_to(self.candidate, target_is_directory=True)
        for candidate in [str(link), str(self.candidate) + "/../candidate", str(self.candidate) + "/",
                          str(self.runtime), "relative", str(self.root / "missing")]:
            with self.subTest(candidate=candidate):
                result = self.invoke(args=[str(self.runtime), candidate, SHA, "1", "https://fixture.example"])
                self.assertEqual(result.returncode, 64)
                self.assertEqual(result.stdout, "")
        self.assertTrue((self.candidate / "backend/main.py").is_file())

    def test_missing_or_symlinked_application_entrypoint_refuses(self):
        app = self.candidate / "backend/main.py"
        app.unlink()
        self.assertEqual(self.invoke().returncode, 64)
        target = self.root / "inert.py"
        target.write_text("# inert\n", encoding="utf-8")
        app.symlink_to(target)
        self.assertEqual(self.invoke().returncode, 64)


if __name__ == "__main__":
    unittest.main()
