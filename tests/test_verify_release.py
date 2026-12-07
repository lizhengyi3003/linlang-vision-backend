"""Synthetic evidence only: no credentials, GitHub requests, application or DB."""

import copy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
import warnings
import zipfile

from scripts import verify_release as vr


SHA = "a" * 40
TREE_SHA = "b" * 40
WORKFLOW_BLOB = "c" * 40
NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)

# Approved application-source paths observed at main 0dd887a. Contents and all
# API identities below remain synthetic; no candidate module is imported.
CLASSIFICATION_SOURCE_PATHS = (
    "alembic.ini",
    "backend/__init__.py", "backend/accounts.py", "backend/agent.py", "backend/archive.py",
    "backend/cli.py", "backend/db.py", "backend/dsh.py", "backend/gateway.py", "backend/main.py",
    "backend/monitor.py", "backend/objects.py", "backend/personnel.py", "backend/runtime.py",
    "backend/security.py", "backend/settings.py", "backend/vision.py",
    "migrations/env.py", "migrations/script.py.mako",
    "migrations/versions/0001_initial.py", "migrations/versions/0002_recognition_modes.py",
    "migrations/versions/0003_agent_connections.py", "migrations/versions/0004_personnel_classification.py",
    "requirements-gpu.txt", "requirements-vm.lock", "requirements.txt",
    "runtime/dsh/bridge.mjs", "runtime/dsh/package-lock.json", "runtime/dsh/package.json",
    "runtime/dsh/provider.mjs", "runtime/dsh/tools.mjs",
    "scripts/fetch_models.py", "scripts/models.json", "scripts/run.sh", "scripts/smoke.py",
)
CLASSIFICATION_ADDITIONS = (
    "backend/personnel.py", "migrations/versions/0004_personnel_classification.py",
)


class Evidence:
    def __init__(self):
        self.files = {name: b"# inert synthetic source\n" for name in vr.REQUIRED_FILES}
        self.files["migrations/versions/0001_initial.py"] = b"# no migration executed\n"
        repo = {"id": vr.REPOSITORY_ID, "full_name": vr.REPOSITORY}
        run = {
            "id": 42, "workflow_id": vr.WORKFLOW_ID, "path": vr.WORKFLOW_PATH,
            "repository": repo, "head_repository": repo, "head_branch": "main", "head_sha": SHA,
            "event": "push", "status": "completed", "conclusion": "success", "run_attempt": 2,
            "run_started_at": "2026-12-06T11:00:00Z", "updated_at": "2026-12-06T11:02:00Z",
            "actor": {"login": "lizhengyi3003"}, "triggering_actor": {"login": "lizhengyi3003"},
        }
        entries = [{"path": name, "type": "blob", "mode": "100644", "sha": vr.blob_id(data)}
                   for name, data in self.files.items()]
        entries.append({"path": vr.WORKFLOW_PATH, "type": "blob", "mode": "100644", "sha": WORKFLOW_BLOB})
        self.api = {
            "": repo,
            "/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"type": "commit", "sha": SHA}},
            f"/actions/workflows/{vr.WORKFLOW_ID}": {
                "id": vr.WORKFLOW_ID, "path": vr.WORKFLOW_PATH, "state": "active"},
            "/actions/runs/42": copy.deepcopy(run),
            "/actions/runs/42/attempts/2": copy.deepcopy(run),
            "/actions/runs/42/attempts/2/jobs?per_page=100": {"total_count": 2, "jobs": [
                {"id": number, "run_id": 42, "run_attempt": 2, "head_sha": SHA, "name": name,
                 "status": "completed", "conclusion": "success"}
                for number, name in enumerate(("check", "pack"), 1)]},
            f"/git/commits/{SHA}": {"sha": SHA, "tree": {"sha": TREE_SHA}},
            f"/git/trees/{TREE_SHA}?recursive=1": {"sha": TREE_SHA, "truncated": False, "tree": entries},
        }
        self.artifact = {
            "id": 77, "name": f"backend-{SHA}-42-2", "expired": False,
            "created_at": "2026-12-06T11:01:00Z", "updated_at": "2026-12-06T11:01:01Z",
            "expires_at": "2026-12-20T11:01:00Z", "workflow_run": {
                "id": 42, "repository_id": vr.REPOSITORY_ID, "head_repository_id": vr.REPOSITORY_ID,
                "head_branch": "main", "head_sha": SHA},
        }
        self.policy = vr.TrustedPolicy(WORKFLOW_BLOB, frozenset({"lizhengyi3003"}))
        self.calls = []
        self.downloads = []
        self.overrides = {}
        self.rebuild()

    def tar(self, members=None, revision=SHA):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT,
                          pax_headers={"comment": revision}) as archive:
            for name, data in self.files.items():
                item = tarfile.TarInfo(name)
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
            for item, content in members or ():
                archive.addfile(item, io.BytesIO(content) if content is not None else None)
        return buffer.getvalue()

    def rebuild(self, payload=None, manifest=None, zip_members=None, checksum=None):
        payload = payload if payload is not None else self.tar()
        digest = hashlib.sha256(payload).hexdigest()
        record = {"schema": 1, "repository": vr.REPOSITORY, "repository_id": vr.REPOSITORY_ID,
                  "workflow_id": vr.WORKFLOW_ID, "workflow_path": vr.WORKFLOW_PATH,
                  "source_sha": SHA, "run_id": 42, "run_attempt": 2, "payload_sha256": digest}
        self.manifest = record
        members = zip_members if zip_members is not None else [
            ("backend.tar", payload),
            ("backend.tar.sha256", checksum if checksum is not None else f"{digest}  backend.tar\n".encode()),
            ("release.json", manifest if manifest is not None else json.dumps(record).encode())]
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, data in members:
                archive.writestr(name, data)
        self.zip_bytes = buffer.getvalue()
        self.artifact.update(digest="sha256:" + hashlib.sha256(self.zip_bytes).hexdigest(),
                             size_in_bytes=len(self.zip_bytes))
        self.selected = vr.Selection(SHA, 42, 2, 77, self.artifact["digest"])
        self.api["/actions/runs/42/artifacts?per_page=100"] = {"total_count": 1, "artifacts": [self.artifact]}
        self.api["/actions/artifacts/77"] = self.artifact

    def read_json(self, path):
        self.calls.append(path)
        if path in self.overrides:
            return self.overrides[path](self.calls.count(path))
        assert path.startswith(vr.API)
        return json.dumps(self.api[path[len(vr.API):]]).encode()

    def read_artifact(self, artifact_id):
        self.downloads.append(artifact_id)
        return self.zip_bytes

    def verify(self, sink=None, **kwargs):
        return vr.verify_release(self.selected, self.policy, read_json=self.read_json,
                                 read_artifact=self.read_artifact, now=lambda: NOW,
                                 emit_candidate=sink, **kwargs)


def classification_evidence():
    evidence = Evidence()
    evidence.files = {
        path: (b"# inert fixture: " + path.encode("ascii") + b"\n"
               + (b"raise RuntimeError('candidate source must not execute')\n" if path.endswith(".py") else b""))
        for path in CLASSIFICATION_SOURCE_PATHS
    }
    entries = [{"path": path, "type": "blob", "mode": "100644", "sha": vr.blob_id(data)}
               for path, data in evidence.files.items()]
    entries.append({"path": vr.WORKFLOW_PATH, "type": "blob", "mode": "100644", "sha": WORKFLOW_BLOB})
    for path in ("README.md", ".env.example", "docs/personnel-classification.md",
                 "tests/test_personnel.py", "scripts/verify_release.py"):
        entries.append({"path": path, "type": "blob", "mode": "100644",
                        "sha": vr.blob_id(b"excluded repository file: " + path.encode("ascii"))})
    evidence.api[f"/git/trees/{TREE_SHA}?recursive=1"]["tree"] = entries
    evidence.rebuild()
    return evidence


class ReleaseVerificationTests(unittest.TestCase):
    def setUp(self):
        self.evidence = Evidence()

    def reject(self, expected=None):
        sink = Mock()
        with self.assertRaises(vr.VerificationError) as result:
            self.evidence.verify(sink)
        sink.assert_not_called()
        if expected:
            self.assertEqual(str(result.exception), expected)
        return result.exception

    def test_source_refresh_complete_classification_inventory_stays_inert(self):
        evidence = classification_evidence()
        self.assertEqual(len(CLASSIFICATION_SOURCE_PATHS), 35)
        self.assertTrue(all(vr.allowed_file(path) for path in CLASSIFICATION_SOURCE_PATHS))
        sink = Mock()
        verified = evidence.verify(sink)
        self.assertEqual(dict(verified.files), evidence.files)
        self.assertEqual(len(verified.files), 35)
        for path in CLASSIFICATION_ADDITIONS:
            self.assertIn(path, dict(verified.files))
            self.assertIn(b"raise RuntimeError", dict(verified.files)[path])
        self.assertNotIn("scripts/verify_release.py", dict(verified.files))
        self.assertNotIn("tests/test_personnel.py", dict(verified.files))
        self.assertNotIn(".env.example", dict(verified.files))
        sink.assert_called_once_with(verified)
        self.assertEqual(evidence.downloads, [77])

    def test_source_refresh_missing_classification_archive_member_is_rejected(self):
        for path in CLASSIFICATION_ADDITIONS:
            with self.subTest(path=path):
                self.evidence = classification_evidence()
                self.evidence.files.pop(path)
                # Re-sign the tar checksum/manifest/ZIP: the independent Git
                # tree must still require the omitted source member.
                self.evidence.rebuild()
                self.reject("archive_file_set")

    def test_source_refresh_classification_blob_mismatches_are_rejected(self):
        for path in CLASSIFICATION_ADDITIONS:
            for changed in ("archive", "tree"):
                with self.subTest(path=path, changed=changed):
                    self.evidence = classification_evidence()
                    if changed == "archive":
                        self.evidence.files[path] += b"# bytes differ from the selected tree\n"
                        self.evidence.rebuild()
                    else:
                        entries = self.evidence.api[f"/git/trees/{TREE_SHA}?recursive=1"]["tree"]
                        next(entry for entry in entries if entry["path"] == path)["sha"] = "d" * 40
                    self.reject("source_blob_mismatch")

    def test_source_refresh_missing_job_attempt_is_not_filled_from_manifest(self):
        for index in (0, 1):
            with self.subTest(job=("check", "pack")[index]):
                self.evidence = classification_evidence()
                jobs = self.evidence.api["/actions/runs/42/attempts/2/jobs?per_page=100"]["jobs"]
                jobs[index].pop("run_attempt")
                self.assertEqual(self.evidence.manifest["run_attempt"], 2)
                self.reject("required_attempt_jobs")
                self.assertEqual(self.evidence.downloads, [])

    def test_source_refresh_job_attempt_requires_an_actual_integer(self):
        for index in (0, 1):
            for value in ("2", 2.0, True, None):
                with self.subTest(job=("check", "pack")[index], value=value):
                    self.evidence = classification_evidence()
                    jobs = self.evidence.api["/actions/runs/42/attempts/2/jobs?per_page=100"]["jobs"]
                    jobs[index]["run_attempt"] = value
                    self.reject("required_attempt_jobs")
                    self.assertEqual(self.evidence.downloads, [])

    def test_source_refresh_old_or_later_job_attempt_is_rejected(self):
        for index in (0, 1):
            for value in (1, 3):
                with self.subTest(job=("check", "pack")[index], value=value):
                    self.evidence = classification_evidence()
                    jobs = self.evidence.api["/actions/runs/42/attempts/2/jobs?per_page=100"]["jobs"]
                    jobs[index]["run_attempt"] = value
                    self.reject("required_attempt_jobs")
                    self.assertEqual(self.evidence.downloads, [])

    def test_verified_candidate_is_inert_bytes_with_injected_isolated_output(self):
        e = self.evidence
        with TemporaryDirectory() as folder:
            root = Path(folder) / "isolated-output"

            def sink(verified):
                self.assertEqual(e.calls[-1], vr.API + "/actions/artifacts/77")
                root.mkdir()
                for name, data in verified.files:
                    target = root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("xb") as stream:
                        stream.write(data)

            verified = e.verify(sink)
            self.assertEqual(dict(verified.files), e.files)
            self.assertEqual((root / "backend/main.py").read_bytes(), e.files["backend/main.py"])
            self.assertEqual(verified.selection, e.selected)
            self.assertEqual(verified.workflow_blob_sha, WORKFLOW_BLOB)
            self.assertEqual(e.downloads, [77])

    def test_api_requests_are_fixed_read_paths_and_no_raw_error_escapes(self):
        e = self.evidence

        def broken(_path):
            raise RuntimeError("Authorization: Bearer secret-token")

        with self.assertRaises(vr.VerificationError) as result:
            vr.verify_release(e.selected, e.policy, read_json=broken, read_artifact=Mock(), now=lambda: NOW)
        self.assertEqual(str(result.exception), "api_read_failed")
        self.assertTrue(result.exception.__suppress_context__)

    def test_bad_selection_and_policy_are_rejected_before_api(self):
        e = self.evidence
        for selected, policy in [
            (replace(e.selected, source_sha="main"), e.policy),
            (replace(e.selected, run_id=True), e.policy),
            (replace(e.selected, attempt=0), e.policy),
            (replace(e.selected, artifact_digest="sha256:bad"), e.policy),
            (e.selected, vr.TrustedPolicy("")),
        ]:
            reader = Mock()
            with self.subTest(selected=selected), self.assertRaises(vr.VerificationError):
                vr.verify_release(selected, policy, read_json=reader, read_artifact=Mock(), now=lambda: NOW)
            reader.assert_not_called()

    def test_repository_id_full_name_and_fork_must_match(self):
        for path, field, value in [("", "id", 4), ("", "full_name", "other/repo")]:
            self.setUp()
            self.evidence.api[path][field] = value
            self.reject("repository_identity")
        self.setUp()
        self.evidence.api["/actions/runs/42"]["head_repository"] = {"id": 7, "full_name": vr.REPOSITORY}
        self.reject("repository_identity")

    def test_workflow_id_path_pin_and_active_state_are_required(self):
        for field, value in (("id", 5), ("path", ".github/workflows/other.yml"), ("state", "disabled_manually")):
            self.setUp()
            self.evidence.api[f"/actions/workflows/{vr.WORKFLOW_ID}"][field] = value
            self.reject("workflow_identity")
        self.setUp()
        self.evidence.policy = vr.TrustedPolicy("d" * 40)
        self.reject("unapproved_workflow_content")

    def test_run_sha_main_event_status_and_attempt_are_fail_closed(self):
        cases = (("head_sha", "d" * 40), ("head_branch", "feature"), ("event", "pull_request"),
                 ("event", "pull_request_target"), ("event", "workflow_run"),
                 ("status", "in_progress"), ("conclusion", "failure"), ("run_attempt", 3),
                 ("workflow_id", 2), ("path", ".github/workflows/unapproved.yml"))
        for field, value in cases:
            with self.subTest(field=field, value=value):
                self.setUp()
                self.evidence.api["/actions/runs/42"][field] = value
                self.reject()

    def test_manual_dispatch_requires_actor_and_rerun_actor_allowlist(self):
        e = self.evidence
        for path in ("/actions/runs/42", "/actions/runs/42/attempts/2"):
            e.api[path]["event"] = "workflow_dispatch"
        e.verify()
        e.api["/actions/runs/42"]["triggering_actor"] = {"login": "unknown"}
        self.reject("manual_actor")

    def test_attempt_metadata_and_required_successful_jobs_cannot_mix(self):
        self.evidence.api["/actions/runs/42/attempts/2"]["run_attempt"] = 1
        self.reject("attempt_changed")
        for field, value in (("run_attempt", 1), ("run_id", 9), ("head_sha", "d" * 40),
                             ("conclusion", "skipped"), ("name", "deploy")):
            self.setUp()
            self.evidence.api["/actions/runs/42/attempts/2/jobs?per_page=100"]["jobs"][1][field] = value
            self.reject("required_attempt_jobs")

    def test_missing_jobs_partial_lists_and_truncated_trees_are_rejected(self):
        for path in ("/actions/runs/42/attempts/2/jobs?per_page=100", "/actions/runs/42/artifacts?per_page=100"):
            self.setUp()
            self.evidence.api[path]["total_count"] = 200
            self.reject("incomplete_api_list")
        self.setUp()
        self.evidence.api[f"/git/trees/{TREE_SHA}?recursive=1"]["truncated"] = True
        self.reject("incomplete_git_tree")

    def test_artifact_identity_legacy_attempt_time_digest_and_expiry(self):
        cases = (("name", f"backend-{SHA}"), ("expired", True),
                 ("expires_at", "2026-12-06T11:59:59Z"), ("digest", "sha256:" + "0" * 64),
                 ("created_at", "2026-12-06T10:59:59Z"), ("size_in_bytes", vr.MAX_ARCHIVE + 1))
        for field, value in cases:
            with self.subTest(field=field):
                self.setUp()
                self.evidence.artifact[field] = value
                self.reject()
        self.setUp()
        self.evidence.artifact["workflow_run"]["head_repository_id"] = 9
        self.reject("artifact_source")

    def test_duplicate_artifact_name_or_id_is_ambiguous(self):
        listing = self.evidence.api["/actions/runs/42/artifacts?per_page=100"]
        listing["artifacts"].append(copy.deepcopy(self.evidence.artifact))
        listing["total_count"] = 2
        self.reject("ambiguous_artifact")

    def test_download_digest_mismatch_or_transport_failure(self):
        self.evidence.zip_bytes += b"tamper"
        self.reject("zip_digest")
        e = Evidence()
        download = Mock(side_effect=RuntimeError("secret download URL"))
        with self.assertRaisesRegex(vr.VerificationError, "^artifact_read_failed$"):
            vr.verify_release(e.selected, e.policy, read_json=e.read_json,
                              read_artifact=download, now=lambda: NOW)

    def test_zip_exact_three_regular_members_no_duplicate_or_symlink(self):
        for entries in ([('release.json', b'{}')],
                        [('backend.tar', b''), ('backend.tar.sha256', b''), ('../release.json', b'{}')]):
            self.setUp()
            self.evidence.rebuild(zip_members=entries)
            self.reject("zip_members")
        self.setUp()
        link = zipfile.ZipInfo("release.json")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        self.evidence.rebuild(zip_members=[("backend.tar", b''), ("backend.tar.sha256", b''), (link, b'outside')])
        self.reject("zip_member_type")
        self.setUp()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            self.evidence.rebuild(zip_members=[("backend.tar", b''), ("release.json", b'{}'),
                                              ("release.json", b'{}')])
        self.reject("zip_members")

    def test_json_duplicate_fields_unknown_fields_and_schema_mismatch(self):
        for content in (b'{"schema":1,"schema":1}', b'{"x":NaN}', b'[]', b'\xff', b'{}'):
            self.setUp()
            self.evidence.rebuild(manifest=content)
            self.reject()
        self.setUp()
        record = {**self.evidence.manifest, "run_attempt": 1}
        self.evidence.rebuild(manifest=json.dumps(record).encode())
        self.reject("release_manifest")
        record["run_attempt"] = 2
        record["schema"] = True
        self.evidence.rebuild(manifest=json.dumps(record).encode())
        self.reject("release_manifest")

    def test_payload_checksum_pax_revision_and_source_bytes_must_match(self):
        self.evidence.rebuild(checksum=b"not a checksum\n")
        self.reject("payload_digest")
        self.setUp()
        self.evidence.rebuild(payload=self.evidence.tar(revision="d" * 40))
        self.reject("archive_revision")
        self.setUp()
        self.evidence.files["backend/main.py"] = b"# changed after source commit\n"
        self.evidence.rebuild()
        self.reject("source_blob_mismatch")

    def test_tar_paths_links_devices_duplicates_and_hidden_data_are_rejected(self):
        cases = (("../outside.py", tarfile.REGTYPE), ("/absolute.py", tarfile.REGTYPE),
                 ("backend/../outside.py", tarfile.REGTYPE), ("backend\\outside.py", tarfile.REGTYPE),
                 ("backend/.env", tarfile.REGTYPE), ("models/weights.pt", tarfile.REGTYPE),
                 ("backend/CON.py", tarfile.REGTYPE), ("backend/main.py", tarfile.REGTYPE),
                 ("backend/MAIN.py", tarfile.REGTYPE), ("backend/link.py", tarfile.SYMTYPE),
                 ("backend/link.py", tarfile.LNKTYPE), ("backend/device.py", tarfile.CHRTYPE))
        for name, kind in cases:
            with self.subTest(name=name, kind=kind):
                self.setUp()
                member = tarfile.TarInfo(name)
                member.type = kind
                member.linkname = "../../outside"
                self.evidence.rebuild(payload=self.evidence.tar([(member, None)]))
                self.reject()

    def test_missing_required_payload_and_git_tree_link_modes_are_rejected(self):
        self.evidence.files.pop("requirements.txt")
        self.evidence.rebuild()
        self.reject("archive_file_set")
        self.setUp()
        tree = self.evidence.api[f"/git/trees/{TREE_SHA}?recursive=1"]["tree"]
        next(x for x in tree if x["path"] == "backend/main.py")["mode"] = "120000"
        self.reject("invalid_git_tree")

    def test_allowed_directory_members_return_only_file_bytes(self):
        e = self.evidence
        directory = tarfile.TarInfo("backend")
        directory.type = tarfile.DIRTYPE
        e.rebuild(payload=e.tar([(directory, None)]))
        verified = e.verify()
        self.assertEqual(dict(verified.files), e.files)

    def test_main_attempt_artifact_and_expiry_are_rechecked_before_output(self):
        cases = (("/git/ref/heads/main", "object", {"type": "commit", "sha": "d" * 40}),
                 ("/actions/runs/42", "run_attempt", 3),
                 ("/actions/artifacts/77", "expired", True))
        for path, field, value in cases:
            with self.subTest(path=path):
                self.setUp()
                e = self.evidence
                original = copy.deepcopy(e.api[path])

                def changed(number, original=original, field=field, value=value):
                    return json.dumps(original if number == 1 else {**original, field: value}).encode()

                e.overrides[vr.API + path] = changed
                self.reject()

    def test_malformed_api_json_is_sanitized(self):
        for content in (b'{"id":1,"id":2}', b'{"id":Infinity}', b'\xff', b'[]', b'bad secret response'):
            self.setUp()
            self.evidence.overrides[vr.API] = lambda number, content=content: content
            error = self.reject()
            self.assertNotIn("secret", str(error))

    def test_naive_clock_and_output_failure_are_not_success(self):
        e = self.evidence
        with self.assertRaisesRegex(vr.VerificationError, "^invalid_clock$"):
            vr.verify_release(e.selected, e.policy, read_json=e.read_json,
                              read_artifact=e.read_artifact, now=lambda: datetime(2026, 12, 6))
        with self.assertRaisesRegex(vr.VerificationError, "^candidate_output_failed$"):
            e.verify(Mock(side_effect=OSError("private filesystem detail")))

    def test_bounded_api_zip_manifest_file_and_member_count(self):
        self.evidence.overrides[vr.API] = lambda number: b" " * (vr.MAX_JSON + 1)
        self.reject("json_size")
        self.setUp()
        self.evidence.zip_bytes = b" " * (vr.MAX_ARCHIVE + 1)
        self.reject("zip_size")
        self.setUp()
        self.evidence.rebuild(manifest=b" " * 8193)
        self.reject("zip_member_size")
        self.setUp()
        self.evidence.files["backend/main.py"] = b"x" * (vr.MAX_FILE + 1)
        self.evidence.rebuild()
        self.reject("archive_member_type_or_path")
        self.setUp()
        extra = [(tarfile.TarInfo(f"backend/extra{i}.py"), None) for i in range(vr.MAX_MEMBERS * 2)]
        self.evidence.rebuild(payload=self.evidence.tar(extra))
        self.reject()

    def test_current_main_and_commit_tree_are_bound_to_selection(self):
        self.evidence.api["/git/ref/heads/main"]["object"]["sha"] = "d" * 40
        self.reject("main_changed")
        self.setUp()
        self.evidence.api[f"/git/commits/{SHA}"]["sha"] = "d" * 40
        self.reject("commit_tree_identity")
        self.setUp()
        self.evidence.api[f"/git/trees/{TREE_SHA}?recursive=1"]["sha"] = "d" * 40
        self.reject("commit_tree_identity")

    def test_transport_raised_verification_error_and_clock_error_are_sanitized(self):
        e = self.evidence
        for reader, now, code in [
            (Mock(side_effect=vr.VerificationError("secret transport content")), lambda: NOW, "api_read_failed"),
            (e.read_json, Mock(side_effect=vr.VerificationError("private clock detail")), "clock_read_failed"),
        ]:
            with self.assertRaises(vr.VerificationError) as raised:
                vr.verify_release(e.selected, e.policy, read_json=reader,
                                  read_artifact=e.read_artifact, now=now)
            self.assertEqual(str(raised.exception), code)


if __name__ == "__main__":
    unittest.main()
