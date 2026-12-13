"""One Linux v11 poll. Run the separately installed controller with python -I -B."""

from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import secrets
import stat
import sys
from tempfile import TemporaryDirectory

if __name__ in ("__main__", "__mp_main__"):
    # -I omits the script directory. Only trust this installed copy, never current/.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import v11_source
from scripts import verify_release as vr
from scripts.v11_health import Service

ROOT = Path("/home/f202500309/class-vision-app")
CONTROL = ROOT / "deploy-control"
AUTH = Path("/home/f202500309/.config/class-vision-v11-pull")
JOURNAL = "state.json"
REJECTED = "rejected.json"


def trusted_dir(path):
    info = path.lstat()
    vr.require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
               and not info.st_mode & 0o022 and path.resolve(strict=True) == path, "directory_permissions")


def read_file(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        vr.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                   and not info.st_mode & 0o022 and info.st_size <= limit, "unsafe_file")
        data = stream.read(limit + 1)
        vr.require(len(data) == info.st_size, "file_changed")
        return data


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new(path, payload):
    with path.open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


@contextmanager
def lease(directory):
    import fcntl

    trusted_dir(directory)
    fd = os.open(directory / "deploy.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        vr.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                   and not info.st_mode & 0o077, "unsafe_lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def save(directory, state, filename=JOURNAL):
    tmp = directory / (".state-" + secrets.token_hex(12))
    payload = (json.dumps(state, sort_keys=True) + "\n").encode("ascii")
    vr.require(len(payload) <= vr.MAX_JSON, "state_size")
    write_new(tmp, payload)
    os.replace(tmp, directory / filename)
    sync_dir(directory)


def rejected(directory, selected):
    path = directory / REJECTED
    if not os.path.lexists(path):
        return False
    record = vr.strict_json(read_file(path, vr.MAX_JSON))
    return record["selection"] == asdict(selected)


def load(directory):
    path = directory / JOURNAL
    if not os.path.lexists(path):
        return {"phase": "idle", "failed": [], "watermark": 0}
    state = vr.strict_json(read_file(path, vr.MAX_JSON))
    vr.require(state["phase"] in {"switching", "restoring", "committed", "rolled_back", "hold"}
               and isinstance(state["failed"], list) and all(map(vr.sha, state["failed"]))
               and vr.positive(state["watermark"]) and vr.sha(state["previous"])
               and vr.sha(state["source_sha"]) and state["previous"] != state["source_sha"], "invalid_state")
    return state


def current(root):
    # Accept only a direct relative or absolute releases/<full SHA> link, never a link chain.
    link = os.readlink(root / "current")
    name = Path(link).name
    target = root / "releases" / name
    vr.require(vr.sha(name) and link in {str(target), f"releases/{name}"}, "current_target")
    trusted_dir(target)
    return name


def point(root, expected, target):
    trusted_dir(root / "releases" / target)
    tmp = root / (".current-" + secrets.token_hex(12))
    tmp.symlink_to(f"releases/{target}")
    try:
        vr.require(current(root) == expected, "current_drift")
        os.replace(tmp, root / "current")
        sync_dir(root)
    finally:
        tmp.unlink(missing_ok=True)


def compatible(old, files):
    # v11 initializes the ORM at startup. Treat any change here as a separate rollout.
    models = old / "app/models"
    trusted_dir(old / "app")
    trusted_dir(models)
    previous = {"app/models/" + p.name for p in models.iterdir() if p.name != "__pycache__"}
    required = {name for name in files if name.startswith("app/models/")}
    vr.require(previous == required, "schema_change")
    for name in required | {"requirements-app.txt"}:
        vr.require(read_file(old / name, vr.MAX_FILE) == files[name], "runtime_change")


def verify_staged(root, files):
    """Recheck the private tree after the slow remote revalidation."""
    directories = {parent.as_posix() for name in files for parent in Path(name).parents}
    seen = set()

    def visit(path):
        trusted_dir(path)
        for child in path.iterdir():
            name = child.relative_to(root).as_posix()
            if name in directories:
                visit(child)
            else:
                vr.require(name in files and read_file(child, vr.MAX_FILE) == files[name], "staging_drift")
                seen.add(name)

    visit(root)
    vr.require(seen == files.keys(), "staging_drift")


@contextmanager
def stage(releases, files):
    # Only reconstruct verified bytes. No path, mode or link from a tar header is applied.
    with TemporaryDirectory(dir=releases, prefix=".stage-") as tmp:
        root = Path(tmp)
        for name, data in files.items():
            target = root / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_new(target, data)
        for path, _, _ in os.walk(root, topdown=False):
            sync_dir(path)
        # Directory remains private until the final remote checks pass.
        yield root


def rollback(root, directory, state, service):
    """An interrupted switch is always undone locally before any remote read."""
    old, bad = state["previous"], state["source_sha"]
    state = {**state, "phase": "restoring", "failed": sorted(set(state["failed"]) | {bad})}
    try:
        # Even a journal write failure must not leave a known bad symlink in service.
        actual = current(root)
        vr.require(actual in (old, bad), "current_drift")
        if actual == bad:
            point(root, bad, old)
        try:
            save(directory, state)
        except OSError:
            # The durable switching intent still points to the previous good release.
            pass
        service.restart(rollback=True)
        service.wait(old)
        vr.require(current(root) == old, "current_drift")
    except Exception:
        save(directory, {**state, "phase": "hold"})
        raise vr.VerificationError("rollback_failed") from None
    save(directory, {**state, "phase": "rolled_back"})
    return "rolled_back"


def poll(root, service, source_factory):
    directory = root / "deploy-state"
    releases = root / "releases"
    trusted_dir(root)
    trusted_dir(releases)
    with lease(directory):
        state = load(directory)
        if state["phase"] == "switching":
            return rollback(root, directory, state, service)
        vr.require(state["phase"] not in ("restoring", "hold"), "rollback_requires_operator")
        old = current(root)
        if state["phase"] != "idle":
            expected = state["source_sha"] if state["phase"] == "committed" else state["previous"]
            vr.require(old == expected, "current_drift")
        source = source_factory()
        head = source.head()
        if head == old:
            return "current"
        if head in state["failed"]:
            return "quarantined"
        selected = source.select(head)
        if selected is None:
            return "no_successful_push"
        vr.require(selected.run_id > state["watermark"], "old_run")
        if rejected(directory, selected):
            return "rejected_artifact"
        vr.require(not os.path.lexists(releases / head), "release_exists")
        try:
            release = source.verify(selected)
            files = dict(release.files)
            compatible(releases / old, files)
        except vr.VerificationError as exc:
            if isinstance(exc, v11_source.InvalidPackage) or str(exc) in {"runtime_change", "schema_change"}:
                save(directory, {"selection": asdict(selected), "reason": str(exc)}, REJECTED)
            raise
        pending = {**asdict(selected), "previous": old, "phase": "switching", "failed": state["failed"],
                   "watermark": selected.run_id, "archive_sha256": release.payload_sha256}
        with stage(releases, files) as staged:
            service.check(old)
            source.revalidate(selected)
            verify_staged(staged, files)
            vr.require(current(root) == old and not os.path.lexists(releases / head), "drift")
            save(directory, pending)
            staged.rename(releases / head)
            sync_dir(releases)

        try:
            point(root, old, head)
            service.restart(rollback=False)
            service.wait(head)
            vr.require(current(root) == head, "current_drift")
            save(directory, {**pending, "phase": "committed"})
        except Exception:
            return rollback(root, directory, pending, service)
        return "committed"


def main():
    os.umask(0o077)
    try:
        vr.require(len(sys.argv) == 1 and sys.flags.isolated and sys.platform == "linux"
                   and os.getuid() != 0 and Path(__file__).resolve() == CONTROL / "scripts/v11_deploy.py",
                   "installation")
        result = poll(ROOT, Service(ROOT), lambda: v11_source.Source(v11_source.host_reader(AUTH)))
    except vr.VerificationError as exc:
        print("v11-pull", str(exc))
        return 1
    except Exception:
        # Do not expose response bodies, signed URLs, process arguments or filesystem details.
        print("v11-pull local_or_transport_error")
        return 1
    print("v11-pull", result)
    return 1 if result == "rolled_back" else 0


if __name__ == "__main__":
    raise SystemExit(main())
