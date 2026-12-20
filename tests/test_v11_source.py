"""Full synthetic GitHub evidence and offline round-trip of the real app pack step."""

import copy
from datetime import timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import textwrap
import unittest
import zipfile

from scripts import home_release_io as hio
from scripts import verify_release as vr
from scripts import v11_source as source
from test_verify_release import Evidence, NOW, SHA, TREE_SHA

RUN = "/actions/runs/42"
ATTEMPT = RUN + "/attempts/2"
LIST = f"/actions/workflows/442828060/runs?branch=main&event=push&head_sha={SHA}&per_page=100"
TREE = f"/git/trees/{TREE_SHA}?recursive=1"
WORKFLOW = Path(__file__).resolve().parents[1] / vr.WORKFLOW_PATH


class AppEvidence(Evidence):
    def __init__(self):
        super().__init__()
        self.files = {path: b"do not import\n" for path in source.REQUIRED}
        self.files["app/static/js/base.js"] = b"/* inert */"
        self.artifact["name"] = f"app-{SHA}-42-2"
        self.api[LIST] = {"total_count": 1, "workflow_runs": [copy.deepcopy(self.api[RUN])]}
        self.app_tree()
        self.package()
        self.source = source.Source(self, lambda: NOW)

    def app_tree(self):
        entries = [{"path": name, "type": "blob", "mode": "100644", "sha": vr.blob_id(content)}
                   for name, content in self.files.items()]
        entries.append({"path": vr.WORKFLOW_PATH, "type": "blob", "mode": "100644",
                        "sha": source.WORKFLOW_BLOB})
        self.api[TREE]["tree"] = entries

    def package(self, *, payload=None, fields=None, checksum=None, extra=None):
        payload = self.tar() if payload is None else payload
        digest = hashlib.sha256(payload).hexdigest()
        manifest = {
            "schema": 1, "kind": "application-source", "repository": vr.REPOSITORY,
            "repository_id": vr.REPOSITORY_ID, "ref": "refs/heads/main", "event": "push",
            "source_sha": SHA, "run_id": 42, "run_attempt": 2,
            "members": [".env.example", "app.py", "app/**", "requirements-app.txt", "docs/framework.md"],
            "archive": "app-source.tar", "archive_sha256": digest,
        }
        manifest.update(fields or {})
        members = [("app-source.tar", payload),
                   ("app-source.tar.sha256", checksum or f"{digest}  app-source.tar\n".encode()),
                   ("app-release.json", json.dumps(manifest).encode())]
        self.rebuild(zip_members=members + (extra or []))

    def fetch(self):
        return self.source.verify(self.source.select(self.source.head()))


class AppVerifyTests(unittest.TestCase):
    def test_success_through_bounded_reader_and_fixed_discovery_path(self):
        e = AppEvidence()
        calls = []

        def exchange(url, headers, limit, deadline):
            self.assertTrue(url.startswith(hio.API_ORIGIN + vr.API))
            route = url.removeprefix(hio.API_ORIGIN)
            calls.append(route)
            if route == vr.API + "/actions/artifacts/77/zip":
                return hio.HTTPReply(200, (("Content-Type", "application/zip"),), e.zip_bytes)
            return hio.HTTPReply(200, (("Content-Type", "application/json"),), e.read_json(route))

        reader = hio.GitHubReaders("inert", exchange=exchange)
        e.source = source.Source(reader, lambda: NOW)
        result = e.fetch()
        e.source.revalidate(result.selection)
        self.assertEqual(dict(result.files), e.files)
        self.assertEqual(calls.count(vr.API + LIST), 2)
        self.assertEqual(calls.count(vr.API + "/actions/artifacts/77/zip"), 1)
        for bad in (LIST + "&page=2", LIST.replace("push", "workflow_dispatch"), LIST.replace(SHA, "HEAD")):
            with self.assertRaises(hio.ReleaseIOError):
                reader.read_json(vr.API + bad)

    def test_empty_pending_or_newer_failed_run_never_falls_back(self):
        for new in (None, ("in_progress", None), ("completed", "failure")):
            e = AppEvidence()
            runs = [] if not new else [e.api[RUN], dict(e.api[RUN], id=43, status=new[0], conclusion=new[1])]
            e.api[LIST] = {"total_count": len(runs), "workflow_runs": runs}
            self.assertIsNone(e.source.select(SHA))
            self.assertEqual(e.downloads, [])

    def test_wrong_repo_path_job_attempt_run_or_pin_rejected_before_download(self):
        for path, key, value in (
            ("", "id", 1), ("", "full_name", "another/repo"), (RUN, "head_repository", {}),
            (RUN, "event", "workflow_dispatch"), (ATTEMPT, "event", "pull_request"),
            (RUN, "head_branch", "dev"), (RUN, "workflow_id", 1), (RUN, "path", "other.yml"),
            (RUN, "run_attempt", 3), (ATTEMPT, "head_sha", "b"*40), (RUN, "conclusion", "failure"),
            (LIST, "total_count", 101), (TREE, "truncated", True),
        ):
            with self.subTest(path=path, key=key):
                e = AppEvidence()
                e.api[path][key] = value
                with self.assertRaises(vr.VerificationError):
                    e.fetch()
                self.assertFalse(e.downloads)
        for key, value in (("run_attempt", 1), ("name", "test"), ("conclusion", "skipped")):
            e = AppEvidence()
            e.api[ATTEMPT + "/jobs?per_page=100"]["jobs"][1][key] = value
            with self.assertRaisesRegex(vr.VerificationError, "required_attempt_jobs"):
                e.fetch()
        e = AppEvidence()
        e.api[TREE]["tree"][-1]["sha"] = "d" * 40
        with self.assertRaisesRegex(vr.VerificationError, "unapproved_workflow"):
            e.fetch()
        self.assertFalse(e.downloads)

    def test_ambiguous_expired_stale_and_mismatched_artifacts(self):
        for change in ({"expired": True}, {"expires_at": "2026-12-06T12:00:00Z"},
                       {"name": f"app-{SHA}-42-1"}, {"workflow_run": {}}, {"digest": None}):
            e = AppEvidence()
            e.artifact.update(change)
            with self.assertRaises(vr.VerificationError):
                e.fetch()
            self.assertFalse(e.downloads)
        e = AppEvidence()
        e.api[RUN + "/artifacts?per_page=100"] = {"total_count": 2, "artifacts": [e.artifact] * 2}
        with self.assertRaisesRegex(vr.VerificationError, "app_artifact"):
            e.fetch()
        e = AppEvidence()
        e.source.now = lambda: NOW + timedelta(days=1)
        with self.assertRaisesRegex(vr.VerificationError, "stale_run"):
            e.fetch()

    def test_freshness_and_attempt_rechecked_before_switch(self):
        for kind in ("expiry", "ref", "attempt", "digest"):
            e = AppEvidence()
            selected = e.fetch().selection
            if kind == "expiry":
                e.source.now = lambda: NOW + timedelta(days=2)
            if kind == "ref":
                e.api["/git/ref/heads/main"]["object"]["sha"] = "b" * 40
            if kind == "attempt":
                e.api[LIST]["workflow_runs"][0]["run_attempt"] = 3
            if kind == "digest":
                e.artifact["digest"] = "sha256:" + "0" * 64
            with self.assertRaises(vr.VerificationError):
                e.source.revalidate(selected)

    def test_strict_manifest_and_digest_chain(self):
        for fields in ({"schema": True}, {"run_attempt": 1}, {"event": "workflow_dispatch"},
                       {"ref": "refs/tags/main"}, {"kind": "backend"}, {"repository_id": 1},
                       {"members": ["app/**"]}, {"extra": 1}, {"archive_sha256": "b" * 64}):
            e = AppEvidence()
            e.package(fields=fields)
            with self.assertRaisesRegex(vr.VerificationError, "app_manifest"):
                e.fetch()
        e = AppEvidence()
        e.zip_bytes += b"x"
        with self.assertRaisesRegex(vr.VerificationError, "zip_digest"):
            e.fetch()
        e.package(checksum=b"invalid")
        with self.assertRaisesRegex(vr.VerificationError, "payload_digest"):
            e.fetch()
        e.package(extra=[("../untrusted", b"x")])
        with self.assertRaisesRegex(vr.VerificationError, "zip_members"):
            e.fetch()
        e.package(payload=e.tar(revision="b"*40))
        with self.assertRaisesRegex(vr.VerificationError, "archive_revision"):
            e.fetch()

    def test_hostile_members_and_untracked_bytes_rejected(self):
        for path, kind in (("../escape", tarfile.REGTYPE), ("app/.env", tarfile.REGTYPE),
                           ("app.py", tarfile.REGTYPE), ("/app.py", tarfile.REGTYPE),
                           ("app/link", tarfile.SYMTYPE), ("app/link", tarfile.LNKTYPE),
                           ("app/pipe", tarfile.FIFOTYPE), ("app.py", tarfile.CHRTYPE)):
            e = AppEvidence()
            item = tarfile.TarInfo(path)
            item.type = kind
            e.package(payload=e.tar([(item, None)]))
            with self.assertRaises(vr.VerificationError):
                e.fetch()
        for path in ("app/.env", "app/runtime.db", "app/../x.py", "app/thing.exe", "scripts/run.sh"):
            e = AppEvidence()
            e.files[path] = b"no"
            e.app_tree()
            e.package()
            with self.assertRaises(vr.VerificationError):
                e.fetch()
        e = AppEvidence()
        e.files["app.py"] = b"changed"
        e.package()
        with self.assertRaisesRegex(vr.VerificationError, "source_blob_mismatch"):
            e.fetch()
        del e.files["app.py"]
        e.package()
        with self.assertRaisesRegex(vr.VerificationError, "archive_file_set"):
            e.fetch()

    @unittest.skipUnless(os.name == "posix", "workflow shell uses Linux")
    def test_real_pinned_workflow_pack_with_inert_git_repository(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertEqual(vr.blob_id(workflow.encode()), source.WORKFLOW_BLOB)
        pack = workflow.split("id: app_package", 1)[1].split("run: |\n", 1)[1].split("\n      - uses:", 1)[0]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "python").symlink_to(sys.executable)
            env = {"PATH": folder + ":" + os.defpath, "HOME": folder,
                   "RUNNER_TEMP": folder, "GITHUB_OUTPUT": str(root / "out"),
                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "SOURCE_EVENT": "push",
                   "SOURCE_RUN_ID": "42", "SOURCE_RUN_ATTEMPT": "2", "SOURCE_REPOSITORY": vr.REPOSITORY,
                   "SOURCE_REPOSITORY_ID": str(vr.REPOSITORY_ID), "SOURCE_REF": "refs/heads/main"}
            for path, data in AppEvidence().files.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes(data)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, env=env, timeout=10)

            git("init", "-q")
            git("add", "--", *sorted(AppEvidence().files))
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
            head = git("rev-parse", "HEAD").decode().strip()
            env["SOURCE_SHA"] = head
            subprocess.run(["/bin/bash", "-ec", textwrap.dedent(pack)], cwd=root, env=env,
                           check=True, capture_output=True, timeout=20)
            outputs = dict(line.split("=", 1) for line in (root / "out").read_text().splitlines())
            self.assertEqual(outputs["artifact_name"], f"app-{head}-42-2")
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                for member in Path(outputs["release_dir"]).iterdir():
                    archive.write(member, member.name)
            data = buffer.getvalue()
            selected = vr.Selection(head, 42, 2, 77, "sha256:" + hashlib.sha256(data).hexdigest())
            tree = {"source_sha": head, "truncated": False, "tree": []}
            for line in git("ls-tree", "-r", "-t", "HEAD").decode().splitlines():
                mode, kind, sha, path = line.split()
                tree["tree"].append({"path": path, "mode": mode, "type": kind, "sha": sha})
            _, files = source.unpack(data, selected, tree)
            self.assertEqual(dict(files), AppEvidence().files)
