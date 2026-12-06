"""Activate a tested backend archive on the HOME user service."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import tempfile
import time
import tarfile
from urllib.request import urlopen


UNIT = "linlang-vision.service"
HEALTH = "http://127.0.0.1:8000/_internal/health"
RUNTIME_PATHS = (
    ".venv", ".tools", "models", ".app-data", ".env", "runtime/dsh/node_modules",
)
DEPENDENCY_FILES = (
    "requirements.txt", "requirements-gpu.txt", "requirements-vm.lock",
    "runtime/dsh/package.json", "runtime/dsh/package-lock.json",
)
SCHEMA_CHECK = """
from pathlib import Path
import sqlite3
import sys
from alembic.config import Config
from alembic.script import ScriptDirectory
from backend.settings import DATA

database = DATA / "app.sqlite3"
if database.resolve() != Path(sys.argv[1]).resolve():
    raise SystemExit("Unexpected SQLite location")
head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
    revisions = db.execute("SELECT version_num FROM alembic_version").fetchall()
if not head or revisions != [(head,)]:
    raise SystemExit("SQLite revision differs from release head; a separate migration is required")
"""


def service(*args):
    subprocess.run(["systemctl", "--user", *args], check=True, timeout=35)


def verify_loaded_service(current, sha):
    """Check the manager's parsed configuration without logging its environment."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", UNIT, "--no-pager",
             "--property=LoadState,WorkingDirectory,ExecStart,Environment"],
            capture_output=True, text=True, check=False, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("Could not inspect loaded service configuration") from None
    state = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    command = re.fullmatch(
        r"\{ path=/bin/bash ; argv\[\]=/bin/bash "
        + re.escape(str(current / "scripts/run.sh"))
        + r" ; ignore_errors=no ; [^{}]*\}",
        state.get("ExecStart", ""),
    )
    try:
        releases = [item for item in shlex.split(state.get("Environment", ""))
                    if item.startswith("APP_RELEASE_SHA=")]
    except ValueError:
        releases = []
    checks = {
        "LoadState": result.returncode == 0 and state.get("LoadState") == "loaded",
        "WorkingDirectory": state.get("WorkingDirectory") == str(current),
        "ExecStart": command is not None,
        "APP_RELEASE_SHA": releases == [f"APP_RELEASE_SHA={sha}"],
    }
    print("Loaded service configuration: " + ", ".join(
        f"{name}={'match' if matched else 'mismatch'}" for name, matched in checks.items()
    ), flush=True)
    if not all(checks.values()):
        raise RuntimeError("Loaded service configuration does not match the release")


def wait_ready(expected=None, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urlopen(HEALTH, timeout=2) as response:
                state = json.load(response)
            models = state.get("models", {})
            if (state.get("api") == "ready"
                    and models.get("face") == models.get("object") == "ready"
                    and (expected is None or state.get("release") == expected)):
                return state.get("release")
        except (OSError, ValueError, AttributeError):
            pass
        time.sleep(2)
    raise RuntimeError("Local API and both models did not become ready for the expected release")


@contextmanager
def exclusive_lock(path):
    import fcntl

    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def atomic_file(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        pending = Path(folder) / path.name
        pending.write_bytes(data)
        os.replace(pending, path)


def atomic_link(path, target):
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        pending = Path(folder) / path.name
        pending.symlink_to(target)
        os.replace(pending, path)


def prepare_release(root, sha, source, legacy):
    destination = root / sha
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    with tarfile.open(source, "r:") as archive:
        if archive.pax_headers.get("comment") != sha:
            raise ValueError("Archive Git revision does not match the workflow SHA")
        if any(not (item.isfile() or item.isdir()) for item in archive.getmembers()):
            raise ValueError("Backend archive must contain only ordinary files and directories")
        if destination.exists() or destination.is_symlink():
            if destination.is_symlink() or (destination / ".archive-sha256").read_text() != digest:
                raise RuntimeError("Existing release does not match the tested archive")
            if any(not (destination / name).is_symlink()
                   or (destination / name).resolve() != (legacy / name).resolve()
                   for name in RUNTIME_PATHS):
                raise RuntimeError("Existing release no longer points to the production runtime")
            return destination
        with tempfile.TemporaryDirectory(prefix=".staging-", dir=root) as folder:
            staging = Path(folder) / "release"
            archive.extractall(staging, filter="data")
            for name in RUNTIME_PATHS:
                link = staging / name
                link.symlink_to(legacy / name)
            (staging / ".archive-sha256").write_text(digest, encoding="ascii")
            staging.rename(destination)
    return destination


def check_compatibility(previous, candidate, legacy):
    for name in DEPENDENCY_FILES:
        if (previous / name).read_text(encoding="utf-8") != (candidate / name).read_text(encoding="utf-8"):
            raise RuntimeError(f"Runtime dependency specification changed ({name}); provision separately")
    old_migrations = {p.name: p.read_text(encoding="utf-8")
                      for p in (previous / "migrations/versions").glob("*.py")}
    new_migrations = {p.name: p.read_text(encoding="utf-8")
                      for p in (candidate / "migrations/versions").glob("*.py")}
    if old_migrations != new_migrations:
        raise RuntimeError("SQLite migrations changed; provision a separate migration and recovery plan")
    subprocess.run(
        [str(legacy / ".venv/bin/python"), "-c", SCHEMA_CHECK, str(legacy / ".app-data/app.sqlite3")],
        cwd=candidate, check=True, timeout=30,
    )


def activate(root, legacy, control, sha, source):
    current = root / "current"
    dropin = control / "20-release.conf"
    if dropin.is_symlink() or (current.exists() and not current.is_symlink()):
        raise RuntimeError("Unexpected release-control path")
    if current.is_symlink() != dropin.is_file():
        raise RuntimeError("Release pointer and service override disagree")
    previous_link = os.readlink(current) if current.is_symlink() else None
    previous_dropin = dropin.read_bytes() if dropin.exists() else None
    previous = current.resolve(strict=True) if previous_link is not None else legacy
    for name in RUNTIME_PATHS:
        if not (legacy / name).exists():
            raise RuntimeError(f"Production runtime prerequisite missing ({name})")

    candidate = prepare_release(root, sha, source, legacy)
    check_compatibility(previous, candidate, legacy)
    previous_sha = wait_ready(previous.name if previous_link is not None else None, timeout=10)
    if previous == candidate:
        print(f"Already serving {sha}")
        return

    override = (
        "[Service]\n"
        f"WorkingDirectory={current}\n"
        "ExecStart=\n"
        f'ExecStart=/bin/bash "{current}/scripts/run.sh"\n'
        f'Environment="APP_RELEASE_SHA={sha}"\n'
    ).encode()
    restart_attempted = False
    try:
        atomic_link(current, candidate)
        atomic_file(dropin, override)
        service("daemon-reload")
        verify_loaded_service(current, sha)
        restart_attempted = True
        service("restart", UNIT)
        wait_ready(sha)
    except (Exception, KeyboardInterrupt) as failure:
        print("Activation failed; restoring the previous service", flush=True)
        try:
            if previous_link is None:
                current.unlink(missing_ok=True)
                dropin.unlink(missing_ok=True)
            else:
                atomic_link(current, previous_link)
                atomic_file(dropin, previous_dropin)
            service("daemon-reload")
            if restart_attempted:
                service("restart", UNIT)
            wait_ready(previous_sha)
        except (Exception, KeyboardInterrupt) as rollback_error:
            raise RuntimeError("Activation failed and previous service readiness was not verified") from rollback_error
        raise RuntimeError("Activation failed; previous service restored and verified ready") from failure
    print(f"Serving {sha}; API and both models ready")


def on_termination(_signum, _frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt("Deployment terminated")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sha")
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    if not re.fullmatch("[0-9a-f]{40}", args.sha):
        parser.error("expected a full Git commit SHA")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, on_termination)
    home = Path.home()
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(home)):
        parser.error("HOME must be a simple absolute Linux path")
    root = home / "linlang-releases"
    control = home / ".config/systemd/user" / (UNIT + ".d")
    root.mkdir(exist_ok=True)
    control.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(root / ".deploy.lock"):
        activate(root, home / "linlang-vision", control, args.sha, args.archive)


if __name__ == "__main__":
    main()
