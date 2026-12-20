"""Offline release verification core. No HTTP client, credentials or activation."""

import hashlib
import io
import json
import re
import tarfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone


REPOSITORY = "lizhengyi3003/linlang-vision-backend"
REPOSITORY_ID = 1485550380
WORKFLOW_ID = 442828060
WORKFLOW_PATH = ".github/workflows/backend.yml"
API = f"/repos/{REPOSITORY}"
MAX_JSON = 4 * 1024 * 1024
MAX_ARCHIVE = 16 * 1024 * 1024
MAX_FILE = 2 * 1024 * 1024
MAX_MEMBERS = 512
FIXED_FILES = frozenset({
    "alembic.ini", "requirements.txt", "requirements-gpu.txt", "requirements-vm.lock",
    "runtime/dsh/bridge.mjs", "runtime/dsh/provider.mjs", "runtime/dsh/tools.mjs",
    "runtime/dsh/package.json", "runtime/dsh/package-lock.json",
    "scripts/run.sh", "scripts/fetch_models.py", "scripts/models.json", "scripts/smoke.py",
    "migrations/env.py", "migrations/script.py.mako",
})
REQUIRED_FILES = FIXED_FILES | {"backend/__init__.py", "backend/main.py"}


class VerificationError(ValueError):
    """Only constant codes cross the boundary; never relay transport content."""


def require(condition, code):
    if not condition:
        raise VerificationError(code)


def positive(value):
    return type(value) is int and value > 0


def sha(value, length=40):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def blob_id(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


def strict_json(data, limit=MAX_JSON):
    require(isinstance(data, bytes) and 0 < len(data) <= limit, "json_size")

    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "json_duplicate_key")
            result[key] = value
        return result

    def constant(_value):
        raise VerificationError("json_nonfinite")

    value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
    require(type(value) is dict, "json_object_required")
    return value


def timestamp(value):
    require(isinstance(value, str) and value.endswith("Z"), "invalid_timestamp")
    return datetime.fromisoformat(value[:-1] + "+00:00")


def safe_path(name):
    require(isinstance(name, str) and 0 < len(name) <= 240, "unsafe_path")
    parts = name.split("/")
    for part in parts:
        require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) is not None
                and not part.endswith((".", " ")), "unsafe_path")
        require(part.split(".")[0].upper() not in {
            "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10)),
        }, "unsafe_path")
    return name


def allowed_file(name):
    return (name in FIXED_FILES or re.fullmatch(r"backend/[A-Za-z0-9_/-]+\.py", name) is not None
            or re.fullmatch(r"migrations/versions/[A-Za-z0-9_-]+\.py", name) is not None)


@dataclass(frozen=True)
class Selection:
    source_sha: str
    run_id: int
    attempt: int
    artifact_id: int
    artifact_digest: str  # sha256:<ZIP bytes digest>, selected outside the artifact


@dataclass(frozen=True)
class TrustedPolicy:
    workflow_blob_sha: str  # locally approved Git blob, never taken from release.json
    manual_actors: frozenset[str] = frozenset()


@dataclass(frozen=True)
class VerifiedRelease:
    selection: Selection
    payload_sha256: str
    workflow_blob_sha: str
    files: tuple[tuple[str, bytes], ...]  # ordinary file bytes, no archive metadata
    verified_at: str


def _repo(value):
    require(type(value) is dict and type(value.get("id")) is int
            and value["id"] == REPOSITORY_ID and value.get("full_name") == REPOSITORY,
            "repository_identity")


def _run(value, selected, policy):
    require(type(value.get("id")) is int and value["id"] == selected.run_id
            and type(value.get("workflow_id")) is int and value["workflow_id"] == WORKFLOW_ID
            and value.get("path") == WORKFLOW_PATH, "workflow_identity")
    _repo(value.get("repository"))
    _repo(value.get("head_repository"))
    require(value.get("head_branch") == "main" and value.get("head_sha") == selected.source_sha,
            "run_source")
    require(value.get("event") in {"push", "workflow_dispatch"}, "run_event")
    if value["event"] == "workflow_dispatch":
        require(value.get("actor", {}).get("login") in policy.manual_actors
                and value.get("triggering_actor", {}).get("login") in policy.manual_actors,
                "manual_actor")
    require(value.get("status") == "completed" and value.get("conclusion") == "success",
            "run_not_successful")
    require(type(value.get("run_attempt")) is int and value["run_attempt"] == selected.attempt,
            "attempt_changed")
    return timestamp(value.get("run_started_at")), timestamp(value.get("updated_at"))


def _complete_list(value, name):
    items = value.get(name)
    require(isinstance(items, list) and type(value.get("total_count")) is int
            and value["total_count"] == len(items) <= 100, "incomplete_api_list")
    return items


def _artifact(value, selected, expected_name, started, completed, now):
    require(type(value.get("id")) is int and value["id"] == selected.artifact_id
            and value.get("name") == expected_name, "artifact_identity_or_legacy_protocol")
    require(value.get("expired") is False and timestamp(value.get("expires_at")) > now,
            "artifact_expired")
    require(value.get("digest") == selected.artifact_digest, "artifact_digest")
    require(positive(value.get("size_in_bytes")) and value["size_in_bytes"] <= MAX_ARCHIVE,
            "artifact_size")
    require(started <= timestamp(value.get("created_at"))
            <= timestamp(value.get("updated_at")) <= completed <= now, "artifact_attempt_time")
    run = value.get("workflow_run", {})
    for key, expected in (("id", selected.run_id), ("repository_id", REPOSITORY_ID),
                          ("head_repository_id", REPOSITORY_ID)):
        require(type(run.get(key)) is int and run[key] == expected, "artifact_source")
    require(run.get("head_branch") == "main" and run.get("head_sha") == selected.source_sha,
            "artifact_source")


def checked_zip(archive_bytes, selected, *, archive_name, manifest_name):
    require(isinstance(archive_bytes, bytes) and 0 < len(archive_bytes) <= MAX_ARCHIVE,
            "zip_size")
    require("sha256:" + hashlib.sha256(archive_bytes).hexdigest() == selected.artifact_digest,
            "zip_digest")
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        members = archive.infolist()
        expected = {archive_name, archive_name + ".sha256", manifest_name}
        require(len(members) == 3 and {m.filename for m in members} == expected, "zip_members")
        result = {}
        for member in members:
            mode = member.external_attr >> 16
            require(member.orig_filename == member.filename and not member.is_dir()
                    and mode & 0o170000 in {0, 0o100000}
                    and not member.flag_bits & 1
                    and member.compress_type in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED},
                    "zip_member_type")
            limit = MAX_ARCHIVE if member.filename == archive_name else 8192
            require(0 <= member.file_size <= limit, "zip_member_size")
            with archive.open(member) as stream:
                result[member.filename] = stream.read(limit + 1)
            require(len(result[member.filename]) == member.file_size, "zip_member_size")
    payload = result[archive_name]
    digest = hashlib.sha256(payload).hexdigest()
    require(result[archive_name + ".sha256"] == f"{digest}  {archive_name}\n".encode("ascii"),
            "payload_digest")
    return payload, digest, strict_json(result[manifest_name], 8192)


def _backend_package(archive_bytes, selected, tree):
    payload, digest, manifest = checked_zip(archive_bytes, selected, archive_name="backend.tar",
                                            manifest_name="release.json")
    expected_manifest = {
        "schema": 1, "repository": REPOSITORY, "repository_id": REPOSITORY_ID,
        "workflow_id": WORKFLOW_ID, "workflow_path": WORKFLOW_PATH,
        "source_sha": selected.source_sha, "run_id": selected.run_id,
        "run_attempt": selected.attempt, "payload_sha256": digest,
    }
    require(manifest == expected_manifest and all(
        type(manifest[key]) is int for key in ("schema", "repository_id", "workflow_id", "run_id", "run_attempt")
    ), "release_manifest")
    return digest, _files(payload, tree)


def _files(payload, tree):
    expected = {}
    entries = tree.get("tree")
    require(tree.get("truncated") is False and isinstance(entries, list)
            and len(entries) <= 10000, "incomplete_git_tree")
    for item in entries:
        name = item.get("path")
        require(isinstance(name, str), "invalid_git_tree")
        if not allowed_file(name):
            continue
        safe_path(name)
        require(name not in expected and item.get("type") == "blob"
                and item.get("mode") in {"100644", "100755"} and sha(item.get("sha")),
                "invalid_git_tree")
        expected[name] = item["sha"]
    require(REQUIRED_FILES <= expected.keys() and any(
        name.startswith("migrations/versions/") for name in expected), "missing_source_files")
    return checked_tar(payload, tree["source_sha"], expected, safe_path)


def checked_tar(payload, source_sha, expected, check_path):
    """Return only bounded, Git-verified regular files. Never apply archive metadata."""
    require(len(expected) <= MAX_MEMBERS, "too_many_files")
    seen, files, directories = set(), {}, set()
    for name in expected:
        parts = name.split("/")
        directories.update("/".join(parts[:i]) for i in range(1, len(parts)))
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
        require(archive.pax_headers.get("comment") == source_sha, "archive_revision")
        for number, member in enumerate(archive, 1):
            require(number <= MAX_MEMBERS * 2, "too_many_members")
            name = check_path(member.name)
            require(name.casefold() not in seen, "duplicate_archive_path")
            seen.add(name.casefold())
            require(member.mode & 0o7000 == 0 and member.sparse is None, "archive_member_type")
            require(set(member.pax_headers) <= {"comment", "path", "mtime"}, "archive_pax_metadata")
            if member.isdir():
                require(name in directories and member.size == 0, "archive_directory")
                continue
            require(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and name in expected
                    and 0 <= member.size <= MAX_FILE,
                    "archive_member_type_or_path")
            with archive.extractfile(member) as stream:
                data = stream.read(MAX_FILE + 1)
            require(len(data) == member.size and blob_id(data) == expected[name], "source_blob_mismatch")
            files[name] = data
    require(files.keys() == expected.keys(), "archive_file_set")
    return tuple(sorted(files.items()))


def verify_release(selected, policy, *, read_json, read_artifact, now, emit_candidate=None):
    """Read injected GitHub API bytes; return validated bytes, never run/extract code.

    read_json(relative_api_path) and read_artifact(artifact_id) must be trusted,
    bounded GET-only adapters. emit_candidate, if supplied, owns isolated output.
    """
    return verify_source(selected, policy, read_json=read_json, read_artifact=read_artifact,
                         now=now, prefix="backend", unpack=_backend_package, emit_candidate=emit_candidate)


def verify_source(selected, policy, *, read_json, read_artifact, now, prefix, unpack, emit_candidate=None):
    """Shared provenance checks. The trusted caller supplies the package decoder."""
    try:
        require(isinstance(selected, Selection) and sha(selected.source_sha)
                and all(positive(x) for x in (selected.run_id, selected.attempt, selected.artifact_id))
                and isinstance(selected.artifact_digest, str)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", selected.artifact_digest), "invalid_selection")
        require(isinstance(policy, TrustedPolicy) and sha(policy.workflow_blob_sha), "invalid_policy")

        def get(path):
            try:
                data = read_json(API + path)
            except Exception:
                raise VerificationError("api_read_failed") from None
            return strict_json(data)

        def current():
            value = get("/git/ref/heads/main")
            require(value.get("ref") == "refs/heads/main" and value.get("object", {}).get("type") == "commit"
                    and value["object"].get("sha") == selected.source_sha, "main_changed")

        def run_state():
            latest = get(f"/actions/runs/{selected.run_id}")
            bounds = _run(latest, selected, policy)
            attempt = get(f"/actions/runs/{selected.run_id}/attempts/{selected.attempt}")
            require(_run(attempt, selected, policy) == bounds
                    and attempt.get("event") == latest.get("event"), "attempt_metadata_mismatch")
            return bounds

        def clock():
            try:
                value = now()
            except Exception:
                raise VerificationError("clock_read_failed") from None
            require(isinstance(value, datetime) and value.utcoffset() is not None, "invalid_clock")
            return value.astimezone(timezone.utc)

        _repo(get(""))
        current()
        workflow = get(f"/actions/workflows/{WORKFLOW_ID}")
        require(workflow.get("id") == WORKFLOW_ID and workflow.get("path") == WORKFLOW_PATH
                and workflow.get("state") == "active", "workflow_identity")
        started, completed = run_state()
        jobs = _complete_list(get(
            f"/actions/runs/{selected.run_id}/attempts/{selected.attempt}/jobs?per_page=100"), "jobs")
        require(len(jobs) == 2 and {job.get("name") for job in jobs} == {"check", "pack"},
                "required_attempt_jobs")
        for job in jobs:
            require(type(job.get("run_id")) is int and job["run_id"] == selected.run_id
                    and type(job.get("run_attempt")) is int and job["run_attempt"] == selected.attempt
                    and job.get("head_sha") == selected.source_sha
                    and job.get("status") == "completed" and job.get("conclusion") == "success",
                    "required_attempt_jobs")
        commit = get(f"/git/commits/{selected.source_sha}")
        require(commit.get("sha") == selected.source_sha and sha(commit.get("tree", {}).get("sha")),
                "commit_tree_identity")
        tree_sha = commit["tree"]["sha"]
        tree = get(f"/git/trees/{tree_sha}?recursive=1")
        require(tree.get("sha") == tree_sha, "commit_tree_identity")
        require(tree.get("truncated") is False and isinstance(tree.get("tree"), list)
                and len(tree["tree"]) <= 10000, "incomplete_git_tree")
        pins = [x for x in tree["tree"] if x.get("path") == WORKFLOW_PATH]
        require(len(pins) == 1 and pins[0].get("type") == "blob"
                and pins[0].get("mode") == "100644" and pins[0].get("sha") == policy.workflow_blob_sha,
                "unapproved_workflow_content")
        artifacts = _complete_list(get(
            f"/actions/runs/{selected.run_id}/artifacts?per_page=100"), "artifacts")
        name = f"{prefix}-{selected.source_sha}-{selected.run_id}-{selected.attempt}"
        matches = [x for x in artifacts if x.get("id") == selected.artifact_id or x.get("name") == name]
        require(len(matches) == 1, "ambiguous_artifact")
        _artifact(matches[0], selected, name, started, completed, clock())
        artifact = get(f"/actions/artifacts/{selected.artifact_id}")
        _artifact(artifact, selected, name, started, completed, clock())
        require(artifact == matches[0], "artifact_metadata_changed")
        try:
            archive_bytes = read_artifact(selected.artifact_id)
        except Exception:
            raise VerificationError("artifact_read_failed") from None
        digest, files = unpack(archive_bytes, selected, {**tree, "source_sha": selected.source_sha})
        require(len(archive_bytes) == artifact["size_in_bytes"], "artifact_size")
        current()
        require(run_state() == (started, completed), "attempt_metadata_changed")
        final = get(f"/actions/artifacts/{selected.artifact_id}")
        _artifact(final, selected, name, started, completed, clock())
        require(final == artifact, "artifact_metadata_changed")
        verified = VerifiedRelease(selected, digest, policy.workflow_blob_sha, files, clock().isoformat())
    except VerificationError:
        raise
    except Exception:
        raise VerificationError("malformed_release_evidence") from None
    if emit_candidate is not None:
        try:
            emit_candidate(verified)
        except Exception:
            raise VerificationError("candidate_output_failed") from None
    return verified
