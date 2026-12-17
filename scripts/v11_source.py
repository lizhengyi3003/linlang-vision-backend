"""Read-only discovery and verification of the v11 application artifact."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import stat

from scripts import verify_release as vr
from scripts.home_release_io import GitHubReaders

# Pin from the trusted installation, never from the candidate's manifest.
WORKFLOW_BLOB = "8be30355bec873fd8a97e1f6267f12d06e1e9192"
MAX_AGE = timedelta(hours=24)
ROOT_FILES = {".env.example", "app.py", "requirements-app.txt", "docs/framework.md"}
REQUIRED = ROOT_FILES | {
    "app/__init__.py", "app/application.py", "app/config.py", "app/models/__init__.py",
    "app/models/database.py", "app/models/entities.py", "app/templates/login.html",
    "app/templates/base.html", "app/static/css/base.css",
}


def host_reader(directory: Path):
    """Only the separately provisioned private file. No fallback to CLI/env credentials."""
    vr.require(directory.resolve(strict=True) == directory, "credential_directory")
    info = directory.stat()
    vr.require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700, "credential_directory")
    fd = os.open(directory / "github-read", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        vr.require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                   and stat.S_IMODE(info.st_mode) in (0o400, 0o600) and 0 < info.st_size <= 4097,
                   "credential_permissions")
        token = stream.read(4098).removesuffix(b"\n").decode("ascii")
    return GitHubReaders(token, total_timeout=120)


def app_path(name):
    if name != ".env.example":
        vr.safe_path(name)
    return name


def app_blobs(tree):
    entries = tree.get("tree")
    vr.require(tree.get("truncated") is False and isinstance(entries, list) and len(entries) <= 10000,
               "incomplete_git_tree")
    expected = {}
    for entry in entries:
        name = entry["path"]
        if name == "app" or name.startswith("app/"):
            app_path(name)
            if entry["type"] == "tree":
                vr.require(entry["mode"] == "040000", "app_directory")
                continue
            vr.require(name.startswith("app/") and name.endswith((".py", ".html", ".js", ".css")),
                       "app_path")
        elif name not in ROOT_FILES:
            continue
        vr.require(entry["type"] == "blob" and entry["mode"] in ("100644", "100755")
                   and vr.sha(entry["sha"]) and name not in expected, "app_tree")
        expected[name] = entry["sha"]
    vr.require(REQUIRED <= expected.keys(), "app_incomplete")
    return expected


class InvalidPackage(vr.VerificationError):
    """Deterministic rejection of these artifact bytes, never a transport failure."""


def unpack(data, selected, tree):
    try:
        return _unpack(data, selected, tree)
    except vr.VerificationError as exc:
        raise InvalidPackage(str(exc)) from None
    except Exception:
        raise InvalidPackage("app_archive_format") from None


def _unpack(data, selected, tree):
    payload, digest, manifest = vr.checked_zip(
        data, selected, archive_name="app-source.tar", manifest_name="app-release.json")
    expected = {
        "schema": 1, "kind": "application-source", "repository": vr.REPOSITORY,
        "repository_id": vr.REPOSITORY_ID, "ref": "refs/heads/main", "event": "push",
        "source_sha": selected.source_sha, "run_id": selected.run_id, "run_attempt": selected.attempt,
        "members": [".env.example", "app.py", "app/**", "requirements-app.txt", "docs/framework.md"],
        "archive": "app-source.tar", "archive_sha256": digest,
    }
    vr.require(manifest == expected and all(type(manifest[key]) is int for key in
               ("schema", "repository_id", "run_id", "run_attempt")), "app_manifest")
    return digest, vr.checked_tar(payload, selected.source_sha, app_blobs(tree), app_path)


class Source:
    """No fallback to an older green build while main is changing or failing."""

    def __init__(self, reader, now=lambda: datetime.now(timezone.utc)):
        self.reader = reader
        self.now = now

    def get(self, suffix):
        return vr.strict_json(self.reader.read_json(vr.API + suffix))

    def head(self):
        ref = self.get("/git/ref/heads/main")
        obj = ref["object"]
        vr.require(ref["ref"] == "refs/heads/main" and obj["type"] == "commit"
                   and vr.sha(obj["sha"]), "main_ref")
        return obj["sha"]

    def select(self, head):
        listing = self.get(f"/actions/workflows/{vr.WORKFLOW_ID}/runs"
                           f"?branch=main&event=push&head_sha={head}&per_page=100")
        runs = vr._complete_list(listing, "workflow_runs")
        if not runs:
            return None
        vr.require(all(vr.positive(r["id"]) and r["head_sha"] == head and r["event"] == "push"
                       and r["head_branch"] == "main" and r["workflow_id"] == vr.WORKFLOW_ID
                       for r in runs) and len({r["id"] for r in runs}) == len(runs), "run_listing")
        run = max(runs, key=lambda item: item["id"])
        if run["status"] != "completed" or run["conclusion"] != "success":
            return None
        run_id, attempt = run["id"], run["run_attempt"]
        vr.require(vr.positive(attempt), "attempt")
        artifacts = vr._complete_list(self.get(f"/actions/runs/{run_id}/artifacts?per_page=100"), "artifacts")
        matches = [a for a in artifacts if a["name"] == f"app-{head}-{run_id}-{attempt}"]
        vr.require(len(matches) == 1, "app_artifact")
        artifact = matches[0]
        selected = vr.Selection(head, run_id, attempt, artifact["id"], artifact["digest"])
        started, finished = vr._run(run, selected, vr.TrustedPolicy(WORKFLOW_BLOB))
        now = self.now()
        vr.require(now - MAX_AGE <= started <= finished <= now, "stale_run")
        vr.require(vr.positive(selected.artifact_id) and isinstance(selected.artifact_digest, str)
                   and selected.artifact_digest.startswith("sha256:")
                   and vr.sha(selected.artifact_digest[7:], 64), "artifact_digest")
        vr._artifact(artifact, selected, artifact["name"], started, finished, now)
        return selected

    def verify(self, selected):
        return vr.verify_source(
            selected, vr.TrustedPolicy(WORKFLOW_BLOB), read_json=self.reader.read_json,
            read_artifact=self.reader.read_artifact, now=self.now, prefix="app", unpack=unpack)

    def revalidate(self, selected):
        vr.require(self.select(selected.source_sha) == selected, "selection_changed")
        vr.require(self.head() == selected.source_sha, "main_changed")
