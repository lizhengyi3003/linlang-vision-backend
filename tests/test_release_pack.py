"""Execute the embedded producer only on inert temporary Git repositories."""

import ast
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import textwrap
import unittest
import zipfile

from scripts import verify_release as vr

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/backend.yml").read_text(encoding="utf-8")
LINES = WORKFLOW.splitlines()
START = [i for i, line in enumerate(LINES) if line.strip() == "# BEGIN RELEASE_PACK_PYTHON"]
END = [i for i, line in enumerate(LINES) if line.strip() == "# END RELEASE_PACK_PYTHON"]
assert len(START) == len(END) == 1 and START[0] < END[0]
PRODUCER = textwrap.dedent("\n".join(LINES[START[0] + 1:END[0]])) + "\n"
ast.parse(PRODUCER, feature_version=(3, 12))
FIXTURE_AST = ast.parse((ROOT / "tests/test_verify_release.py").read_text(encoding="utf-8"))
SOURCE_PATHS = ast.literal_eval(next(
    node.value for node in FIXTURE_AST.body if isinstance(node, ast.Assign)
    and any(isinstance(target, ast.Name) and target.id == "CLASSIFICATION_SOURCE_PATHS" for target in node.targets)
))


class ReleasePackTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="linlang-release-pack-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.runner = self.root / "runner"
        self.runner.mkdir()
        self.output = self.root / "github-output"
        self.git("init", "--quiet")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "core.ignorecase", "false")
        self.git("config", "commit.gpgsign", "false")
        hooks = self.root / "empty-hooks"
        hooks.mkdir()
        self.git("config", "core.hooksPath", str(hooks))
        self.files = {
            name: b"# inert: " + name.encode("ascii") + b"\n"
                  + (b"raise RuntimeError('candidate source must not execute')\n" if name.endswith(".py") else b"")
            for name in SOURCE_PATHS
        }
        for name, content in self.files.items():
            self.write(name, content)
        self.write(vr.WORKFLOW_PATH, WORKFLOW.encode("utf-8"))
        for name in ("json.py", "hashlib.py", "subprocess.py", "sitecustomize.py",
                     "scripts/home_release_io.py", "scripts/verify_release.py", "tests/ignored.py"):
            self.write(name, b"raise RuntimeError('candidate import tripwire')\n")
        self.write(".env", b"inert-runtime-fixture-not-a-credential\n")
        self.write("models/fixture.pt", b"inert-not-a-model\n")
        self.write(".app-data/fixture.sqlite3", b"inert-not-a-database\n")
        self.commit()

    def git(self, *arguments, data=None):
        result = subprocess.run(["git", *arguments], cwd=self.source, input=data, capture_output=True,
                                env={**os.environ, "GIT_AUTHOR_DATE": "2026-12-07T00:00:00+0000",
                                     "GIT_COMMITTER_DATE": "2026-12-07T00:00:00+0000"}, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        return result.stdout

    def write(self, name, content):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def commit(self, *, index_only=False):
        if not index_only:
            self.git("add", "--all")
        self.git("-c", "user.name=Release Fixture", "-c", "user.email=release-fixture@example.invalid",
                 "commit", "--quiet", "-m", "Inert source fixture")
        self.sha = self.git("rev-parse", "HEAD").decode("ascii").strip()

    def run_producer(self, **overrides):
        self.output.write_bytes(b"")
        env = {**os.environ, "SOURCE_SHA": self.sha, "SOURCE_REPOSITORY": vr.REPOSITORY,
               "SOURCE_REPOSITORY_ID": str(vr.REPOSITORY_ID), "SOURCE_REF": "refs/heads/main",
               "SOURCE_EVENT": "push", "SOURCE_RUN_ID": "42", "SOURCE_RUN_ATTEMPT": "2",
               "SOURCE_CHECK_RESULT": "success", "SOURCE_WORKFLOW_SHA": self.sha,
               "SOURCE_WORKFLOW_REF": f"{vr.REPOSITORY}/{vr.WORKFLOW_PATH}@refs/heads/main",
               "RUNNER_TEMP": str(self.runner), "GITHUB_OUTPUT": str(self.output),
               "PYTHONPATH": str(self.source), "PYTHONDONTWRITEBYTECODE": "1"}
        for name, value in overrides.items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
        self.last_env = env
        return subprocess.run([sys.executable, "-I", "-c", PRODUCER], cwd=self.source, env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=30)

    def product(self, **overrides):
        result = self.run_producer(**overrides)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        outputs = dict(line.split("=", 1) for line in self.output.read_text(encoding="utf-8").splitlines())
        self.assertEqual(set(outputs), {"release_dir", "artifact_name"})
        directory = Path(outputs["release_dir"])
        self.assertTrue(directory.resolve().is_relative_to(self.runner))
        self.assertEqual({path.name for path in directory.iterdir()},
                         {"backend.tar", "backend.tar.sha256", "release.json"})
        self.assertTrue(all(path.is_file() and not path.is_symlink() for path in directory.iterdir()))
        manifest = json.loads((directory / "release.json").read_text(encoding="utf-8"))
        digest = hashlib.sha256((directory / "backend.tar").read_bytes()).hexdigest()
        expected = {"schema": 1, "repository": vr.REPOSITORY, "repository_id": vr.REPOSITORY_ID,
                    "workflow_id": vr.WORKFLOW_ID, "workflow_path": vr.WORKFLOW_PATH,
                    "source_sha": self.sha, "run_id": int(self.last_env["SOURCE_RUN_ID"]),
                    "run_attempt": int(self.last_env["SOURCE_RUN_ATTEMPT"]), "payload_sha256": digest}
        self.assertEqual(manifest, expected)
        for key in ("schema", "repository_id", "workflow_id", "run_id", "run_attempt"):
            self.assertIs(type(manifest[key]), int)
        self.assertEqual((directory / "backend.tar.sha256").read_bytes(), f"{digest}  backend.tar\n".encode("ascii"))
        self.assertEqual(outputs["artifact_name"], f"backend-{self.sha}-{expected['run_id']}-{expected['run_attempt']}")
        return directory, outputs

    def rejected(self, code, **overrides):
        result = self.run_producer(**overrides)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stderr.strip(), "release_pack:" + code)
        self.assertEqual(self.output.read_bytes(), b"")

    def verify_product(self, directory, outputs):
        """Mock only the GitHub/uploader boundary; feed actual Git tar to the frozen core."""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name in ("backend.tar", "backend.tar.sha256", "release.json"):
                archive.writestr(name, (directory / name).read_bytes())
        zipped = buffer.getvalue()
        digest = "sha256:" + hashlib.sha256(zipped).hexdigest()
        run_id, attempt = int(self.last_env["SOURCE_RUN_ID"]), int(self.last_env["SOURCE_RUN_ATTEMPT"])
        repo = {"id": vr.REPOSITORY_ID, "full_name": vr.REPOSITORY}
        run = {"id": run_id, "workflow_id": vr.WORKFLOW_ID, "path": vr.WORKFLOW_PATH,
               "repository": repo, "head_repository": repo, "head_branch": "main", "head_sha": self.sha,
               "event": self.last_env["SOURCE_EVENT"], "status": "completed", "conclusion": "success",
               "run_attempt": attempt, "run_started_at": "2026-12-07T00:00:00Z",
               "updated_at": "2026-12-07T00:02:00Z", "actor": {"login": "lizhengyi3003"},
               "triggering_actor": {"login": "lizhengyi3003"}}
        artifact = {"id": 77, "name": outputs["artifact_name"], "expired": False, "digest": digest,
                    "size_in_bytes": len(zipped), "created_at": "2026-12-07T00:01:00Z",
                    "updated_at": "2026-12-07T00:01:01Z", "expires_at": "2026-12-21T00:00:00Z",
                    "workflow_run": {"id": run_id, "repository_id": vr.REPOSITORY_ID,
                                     "head_repository_id": vr.REPOSITORY_ID, "head_branch": "main", "head_sha": self.sha}}
        tree_sha = self.git("rev-parse", self.sha + "^{tree}").decode("ascii").strip()
        entries = []
        for record in self.git("ls-tree", "-r", "-t", "-z", "--full-tree", self.sha).split(b"\0"):
            if record:
                header, path = record.split(b"\t", 1)
                mode, kind, oid = header.decode("ascii").split()
                entries.append({"path": path.decode("utf-8"), "mode": mode, "type": kind, "sha": oid})
        workflow_blob = self.git("rev-parse", self.sha + ":" + vr.WORKFLOW_PATH).decode("ascii").strip()
        api = {"": repo, "/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.sha}},
               f"/actions/workflows/{vr.WORKFLOW_ID}": {"id": vr.WORKFLOW_ID, "path": vr.WORKFLOW_PATH, "state": "active"},
               f"/actions/runs/{run_id}": run, f"/actions/runs/{run_id}/attempts/{attempt}": run,
               f"/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100": {"total_count": 2, "jobs": [
                   {"id": index, "run_id": run_id, "run_attempt": attempt, "head_sha": self.sha,
                    "name": name, "status": "completed", "conclusion": "success"}
                   for index, name in enumerate(("check", "pack"), 1)]},
               f"/git/commits/{self.sha}": {"sha": self.sha, "tree": {"sha": tree_sha}},
               f"/git/trees/{tree_sha}?recursive=1": {"sha": tree_sha, "truncated": False, "tree": entries},
               f"/actions/runs/{run_id}/artifacts?per_page=100": {"total_count": 1, "artifacts": [artifact]},
               "/actions/artifacts/77": artifact}
        return vr.verify_release(
            vr.Selection(self.sha, run_id, attempt, 77, digest),
            vr.TrustedPolicy(workflow_blob, frozenset({"lizhengyi3003"})),
            read_json=lambda path: json.dumps(api[path[len(vr.API):]]).encode("utf-8"),
            read_artifact=lambda artifact_id: zipped if artifact_id == 77 else b"",
            now=lambda: datetime(2026, 12, 7, 0, 3, tzinfo=timezone.utc))

    def test_complete_git_archive_and_manifest_are_accepted_by_unchanged_verifier(self):
        directory, outputs = self.product()
        verified = self.verify_product(directory, outputs)
        self.assertEqual(dict(verified.files), self.files)
        self.assertIn("backend/personnel.py", dict(verified.files))
        self.assertIn("migrations/versions/0004_personnel_classification.py", dict(verified.files))
        self.assertNotIn("scripts/home_release_io.py", dict(verified.files))
        with tarfile.open(directory / "backend.tar", mode="r:") as archive:
            self.assertEqual(archive.pax_headers["comment"], self.sha)

    def test_dirty_worktree_and_candidate_python_do_not_change_committed_source(self):
        self.write("backend/personnel.py", b"raise RuntimeError('uncommitted candidate')\n")
        self.write("backend/untracked.py", b"raise RuntimeError('untracked candidate')\n")
        directory, outputs = self.product()
        self.assertEqual(dict(self.verify_product(directory, outputs).files), self.files)

    def test_identical_commit_and_attempt_have_reproducible_payload(self):
        first, _ = self.product()
        second, _ = self.product()
        self.assertNotEqual(first, second)
        for name in ("backend.tar", "backend.tar.sha256", "release.json"):
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes())

    def test_run_and_attempt_are_bound_to_name_and_manifest(self):
        first, _ = self.product()
        second, outputs = self.product(SOURCE_RUN_ID="43", SOURCE_RUN_ATTEMPT="3")
        self.assertEqual((first / "backend.tar").read_bytes(), (second / "backend.tar").read_bytes())
        self.assertNotEqual((first / "release.json").read_bytes(), (second / "release.json").read_bytes())
        self.assertEqual(self.verify_product(second, outputs).selection.attempt, 3)

    def test_manual_main_dispatch_is_supported_without_activation(self):
        directory, outputs = self.product(SOURCE_EVENT="workflow_dispatch")
        self.assertEqual(dict(self.verify_product(directory, outputs).files), self.files)

    def test_untrusted_identity_events_refs_and_workflow_are_rejected(self):
        for values in ({"SOURCE_REPOSITORY": "other/backend"}, {"SOURCE_REPOSITORY_ID": "1"},
                       {"SOURCE_REF": "refs/heads/feature"}, {"SOURCE_EVENT": "pull_request"},
                       {"SOURCE_EVENT": "pull_request_target"}, {"SOURCE_EVENT": "workflow_run"},
                       {"SOURCE_CHECK_RESULT": "failure"}, {"SOURCE_WORKFLOW_REF": "other/workflow@main"},
                       {"SOURCE_WORKFLOW_SHA": "d" * 40}):
            with self.subTest(values=values):
                self.rejected("source_context", **values)

    def test_identifiers_are_canonical_and_checkout_sha_must_match(self):
        self.rejected("checkout_sha", SOURCE_SHA="d" * 40, SOURCE_WORKFLOW_SHA="d" * 40)
        for values in ({"SOURCE_SHA": "main"}, {"SOURCE_RUN_ID": "0"}, {"SOURCE_RUN_ID": "1.0"},
                       {"SOURCE_RUN_ATTEMPT": "02"}, {"SOURCE_RUN_ATTEMPT": "true"},
                       {"SOURCE_RUN_ATTEMPT": None}):
            with self.subTest(values=values):
                self.rejected("source_context", **values)

    def test_missing_required_source_fails_before_outputs(self):
        (self.source / "requirements.txt").unlink()
        self.commit()
        self.rejected("missing_source_files")

    def test_export_ignore_cannot_omit_personnel_or_migration(self):
        for path in ("backend/personnel.py", "migrations/versions/0004_personnel_classification.py"):
            with self.subTest(path=path):
                self.write(".gitattributes", (path + " export-ignore\n").encode("ascii"))
                self.commit()
                self.rejected("archive_file_set")

    def test_export_subst_cannot_change_git_blob_bytes(self):
        self.write("backend/personnel.py", b"$Format:%H$\n")
        self.write(".gitattributes", b"backend/personnel.py export-subst\n")
        self.commit()
        self.rejected("source_blob_mismatch")

    def test_approved_symlink_entry_is_rejected_without_filesystem_links(self):
        oid = self.git("hash-object", "-w", "--stdin", data=b"../../outside").decode("ascii").strip()
        self.git("update-index", "--add", "--cacheinfo", "120000", oid, "backend/link.py")
        self.commit(index_only=True)
        self.rejected("source_entry")

    def test_case_colliding_git_paths_are_rejected(self):
        oid = self.git("hash-object", "-w", "--stdin", data=b"# duplicate casing\n").decode("ascii").strip()
        self.git("update-index", "--add", "--cacheinfo", "100644", oid, "backend/PERSONNEL.py")
        self.commit(index_only=True)
        self.rejected("source_duplicate_path")

    def test_source_file_size_and_count_limits_prevent_outputs(self):
        self.write("backend/oversized.py", b"x" * (vr.MAX_FILE + 1))
        self.commit()
        self.rejected("source_file_size")
        (self.source / "backend/oversized.py").unlink()
        for index in range(vr.MAX_MEMBERS):
            self.write(f"backend/extra_{index}.py", b"# inert\n")
        self.commit()
        self.rejected("source_file_count")

    def test_source_policy_matches_frozen_verifier(self):
        tree = ast.parse(PRODUCER)
        fixed = ast.literal_eval(next(node.value.args[0] for node in tree.body if isinstance(node, ast.Assign)
                                     and any(isinstance(t, ast.Name) and t.id == "FIXED_FILES" for t in node.targets)))
        self.assertEqual(frozenset(fixed), vr.FIXED_FILES)
        namespace = {"re": re, "FIXED_FILES": frozenset(fixed)}
        declarations = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))
                        and node.name in {"PackError", "need", "safe_path", "allowed_file"}]
        exec(compile(ast.Module(body=declarations, type_ignores=[]), "trusted-inline-policy", "exec"), namespace)
        for name in (*SOURCE_PATHS, "backend/CON.py", "backend/../outside.py", "backend/.env", "backend//a.py",
                     "backend/MAIN.py", "scripts/home_release_io.py", "models/weights.pt", "tests/ignored.py"):
            with self.subTest(name=name):
                allowed = vr.allowed_file(name)
                self.assertEqual(namespace["allowed_file"](name), allowed)
                if allowed:
                    try:
                        expected = vr.safe_path(name)
                    except vr.VerificationError:
                        with self.assertRaises(namespace["PackError"]):
                            namespace["safe_path"](name)
                    else:
                        self.assertEqual(namespace["safe_path"](name), expected)

    def test_workflow_has_only_hosted_read_only_jobs_and_main_pack_gate(self):
        jobs = WORKFLOW.split("\njobs:\n", 1)[1]
        self.assertEqual(re.findall(r"^  ([A-Za-z_]+):$", jobs, re.MULTILINE), ["check", "pack"])
        self.assertEqual(WORKFLOW.count("runs-on: ubuntu-24.04"), 2)
        self.assertIn("permissions:\n  contents: read", WORKFLOW)
        self.assertNotIn("self-hosted", WORKFLOW)
        self.assertNotIn("secrets.", WORKFLOW)
        self.assertIn("python -I - <<'PY'", WORKFLOW)
        pack = WORKFLOW.split("\n  pack:\n", 1)[1]
        for required in ("needs: check", "github.repository_id == '1485550380'", "github.ref == 'refs/heads/main'",
                         "github.event_name == 'push' || github.event_name == 'workflow_dispatch'",
                         "needs.check.result == 'success'", "ref: ${{ github.sha }}", "persist-credentials: false",
                         "retention-days: 14", "overwrite: false", "if-no-files-found: error"):
            self.assertIn(required, pack)
        self.assertNotIn("pip install", pack)
        self.assertNotIn("npm ", pack)
        pins = set(re.findall(r"uses: (\S+)", WORKFLOW))
        self.assertEqual(pins, {
            "actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803",
            "actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1",
            "actions/setup-node@249970729cb0ef3589644e2896645e5dc5ba9c38",
            "actions/upload-artifact@b7c566a772e6b6bfb58ed0dc250532a479d7789f",
        })


if __name__ == "__main__":
    unittest.main()
