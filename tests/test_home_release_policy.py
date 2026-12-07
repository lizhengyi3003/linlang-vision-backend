"""C2: inert candidate bytes and temporary SQLite only; never HOME or models."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts import home_release_policy as policy
from scripts.verify_release import Selection, VerifiedRelease


NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)
POSIX = os.name == "posix" and hasattr(os, "O_NOFOLLOW")


def migration(number, parent):
    return (f"revision = {number!r}\ndown_revision = {parent!r}\n"
            "branch_labels = None\ndepends_on = None\n"
            "def upgrade():\n    raise AssertionError('MUST NOT EXECUTE')\n").encode()


def source_files(head=3):
    result = {name: ("synthetic " + name + "\n").encode() for name in policy.DEPENDENCY_FILES}
    result.update({name: b"# inert support metadata\n" for name in policy.MIGRATION_SUPPORT})
    result.update({name: b"raise AssertionError('CANDIDATE MUST NOT BE IMPORTED')\n"
                   for name in policy.STARTUP_FILES})
    for i in range(1, head + 1):
        name = f"migrations/versions/{i:04d}_fixture.py"
        result[name] = migration(f"{i:04d}", f"{i-1:04d}" if i > 1 else None)
    return result


def release(files):
    return VerifiedRelease(Selection("a" * 40, 42, 1, 77, "sha256:" + "b" * 64),
                           "c" * 64, "d" * 40, tuple(sorted(files.items())), NOW.isoformat())


def fixtures(head=3):
    files = source_files(head)
    dependencies = tuple(sorted((k, v) for k, v in files.items() if k in policy.DEPENDENCY_FILES))
    migrations = tuple(sorted((k, v) for k, v in files.items()
                              if k in policy.MIGRATION_SUPPORT or k.startswith("migrations/versions/")))
    approved = policy.RuntimeApproval("a" * 40, "e" * 40, dependencies, migrations,
                                      f"{head:04d}", "f" * 64,
                                      tuple(sorted((k, hashlib.sha256(files[k]).hexdigest())
                                                   for k in policy.STARTUP_FILES)), policy.DIRECT_ENTRYPOINT)
    runtime = policy.RuntimeEvidence("fixture-snapshot", "e" * 40, dependencies, migrations, NOW)
    schema = policy.SchemaEvidence("fixture-snapshot", f"{head:04d}", "f" * 64, NOW)
    return files, approved, runtime, schema


class PurePolicyTests(unittest.TestCase):
    def setUp(self):
        self.files, self.approved, self.runtime, self.schema = fixtures()

    def decide(self, *, files=None, approval=None, runtime=None, schema=None, now=NOW):
        return policy.assess_release(release(self.files if files is None else files),
                                     approval=self.approved if approval is None else approval,
                                     runtime=self.runtime if runtime is None else runtime,
                                     schema=self.schema if schema is None else schema, now=now)

    def test_compatible_is_never_activation_authorization(self):
        decision = self.decide()
        self.assertEqual((decision.compatible, decision.code, decision.activation_authorized),
                         (True, "source_compatible_only", False))

    def test_unknown_production_evidence_has_no_defaults(self):
        result = policy.assess_release(release(self.files), now=NOW)
        self.assertEqual(result.code, "runtime_approval_unknown")
        result = policy.assess_release(release(self.files), approval=self.approved, now=NOW)
        self.assertEqual(result.code, "runtime_evidence_unknown")
        self.assertFalse(result.compatible)

    def test_candidate_cannot_supply_its_own_source_pin(self):
        self.assertEqual(self.decide(approval=replace(self.approved, candidate_sha="b" * 40)).code,
                         "candidate_not_approved")
        self.assertEqual(policy.assess_release({"files": self.files}).code, "verified_release_required")

    def test_every_dependency_uses_exact_bytes(self):
        for name in policy.DEPENDENCY_FILES:
            with self.subTest(name=name):
                self.assertEqual(self.decide(files={**self.files, name: self.files[name] + b"\r\n"}).code,
                                 "dependency_changed")
                missing = dict(self.files)
                del missing[name]
                self.assertEqual(self.decide(files=missing).code, "dependency_changed")

    def test_runtime_bytes_must_independently_match_approved_bytes(self):
        changed = list(self.runtime.dependency_files)
        changed[0] = (changed[0][0], b"not the installed approved specification")
        self.assertEqual(self.decide(runtime=replace(self.runtime, dependency_files=tuple(changed))).code,
                         "runtime_dependency_mismatch")
        self.assertEqual(self.decide(runtime=replace(self.runtime, source_sha="f" * 40)).code,
                         "runtime_source_mismatch")

    def test_dependency_metadata_must_have_exact_five_members(self):
        for items in [self.approved.dependency_files[:-1],
                      (*self.approved.dependency_files, ("scripts/smoke.py", b"extra"))]:
            with self.subTest(items=len(items)):
                self.assertEqual(self.decide(approval=replace(self.approved, dependency_files=items)).code,
                                 "dependency_metadata_invalid")

    def test_0003_to_0004_requires_separate_migration_window(self):
        changed = source_files(4)
        self.assertEqual(self.decide(files=changed).code, "migration_window_required")
        self.assertEqual(self.decide(schema=replace(self.schema, head="0004")).code,
                         "schema_migration_window_required")
        # Archive completeness, or a newer live head alone, cannot grant migration approval.
        self.assertFalse(self.decide(files=changed, schema=replace(self.schema, head="0004")).compatible)

    def test_removed_or_changed_migrations_and_support_metadata_reject(self):
        for name in [*policy.MIGRATION_SUPPORT, "migrations/versions/0002_fixture.py"]:
            with self.subTest(name=name):
                changed = {**self.files, name: self.files[name] + b"# byte change\n"}
                self.assertEqual(self.decide(files=changed).code, "migration_window_required")
        removed = dict(self.files)
        del removed["migrations/versions/0003_fixture.py"]
        self.assertEqual(self.decide(files=removed).code, "migration_window_required")

    def test_runtime_migration_metadata_cannot_be_inferred_from_candidate(self):
        wrong = tuple((k, v + b"# installed differs\n") for k, v in self.runtime.migration_files)
        self.assertEqual(self.decide(runtime=replace(self.runtime, migration_files=wrong)).code,
                         "runtime_migration_mismatch")

    def test_multiple_heads_cycle_missing_parent_and_duplicate_revision_reject(self):
        bad = [
            {**self.files, "migrations/versions/0004_other.py": migration("0004", "0001")},
            {**self.files, "migrations/versions/0001_fixture.py": migration("0001", "0003")},
            {**self.files, "migrations/versions/0003_fixture.py": migration("0003", "missing")},
            {**self.files, "migrations/versions/duplicate.py": migration("0003", "0002")},
        ]
        for files in bad:
            with self.subTest(last=list(files)[-1]):
                self.assertIn(self.decide(files=files).code,
                              {"migration_graph_invalid", "migration_metadata_invalid"})

    def test_migration_ast_is_never_executed(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "must-not-exist"
            attack = (f"revision = __import__('pathlib').Path({str(marker)!r}).touch()\n"
                      "down_revision = None\n").encode()
            changed = {**self.files, "migrations/versions/0001_fixture.py": attack}
            self.assertEqual(self.decide(files=changed).code, "migration_metadata_invalid")
            self.assertFalse(marker.exists())

    def test_branches_and_dynamic_migration_metadata_are_unsupported(self):
        name = "migrations/versions/0003_fixture.py"
        for source in [migration("0003", "0002") + b"revision = 'again'\n",
                       migration("0003", "0002").replace(b"branch_labels = None", b"branch_labels = ('branch',)"),
                       migration("0003", "0002").replace(b"down_revision = '0002'", b"down_revision = ('0001','0002')")]:
            with self.subTest(source=source[:25]):
                self.assertEqual(self.decide(files={**self.files, name: source}).code,
                                 "migration_metadata_invalid")

    def assert_shared_metadata_rejected(self, source):
        name = "migrations/versions/0003_fixture.py"
        files = {**self.files, name: source}
        shared = tuple(sorted((k, v) for k, v in files.items()
                              if k in policy.MIGRATION_SUPPORT or k.startswith("migrations/versions/")))
        approved = replace(self.approved, migration_files=shared)
        runtime = replace(self.runtime, migration_files=shared)
        self.assertEqual(dict(shared)[name], files[name])
        self.assertEqual(approved.migration_files, runtime.migration_files)
        self.assertEqual(runtime.evidence_id, self.schema.evidence_id)
        self.assertEqual(runtime.observed_at, NOW)
        self.assertEqual(self.schema.observed_at, NOW)
        result = self.decide(files=files, approval=approved, runtime=runtime)
        self.assertEqual(result.code, "migration_metadata_invalid")
        self.assertFalse(result.compatible)
        self.assertFalse(result.activation_authorized)

    def test_rebindings_reject_even_with_identical_approved_runtime_and_candidate_bytes(self):
        original = self.files["migrations/versions/0003_fixture.py"]
        cases = {
            "AnnAssign": b"revision: str = '9999'\n",
            "annotation_only": b"revision: str\n",
            "AugAssign": b"revision += '_changed'\n",
            "conditional_parent": b"if True:\n    down_revision = '0001'\n",
            "conditional_unreachable": b"if False:\n    revision = '9999'\n",
            "delete_revision": b"del revision\n",
            "delete_dependency": b"del depends_on\n",
            "delete_parent": b"del down_revision\n",
            "delete_branch": b"del branch_labels\n",
            "loop_binding": b"for revision in ['9999']:\n    pass\n",
            "with_binding": b"with uncalled_context() as branch_labels:\n    pass\n",
            "exception_binding": b"try:\n    pass\nexcept Exception as revision:\n    pass\n",
            "pattern_binding": b"match '9999':\n    case revision:\n        pass\n",
            "function_binding": b"def revision():\n    pass\n",
            "class_binding": b"class revision:\n    pass\n",
            "import_alias": b"import sqlalchemy as revision\n",
            "from_import_alias": b"from alembic import op as revision\n",
            "star_import": b"from untrusted_module import *\n",
            "named_expression": b"(revision := '9999')\n",
            "globals_update": b"globals()['revision'] = '9999'\n",
            "locals_update": b"locals().update({'down_revision': '0001'})\n",
            "module_call": b"upgrade()\n",
        }
        for label, suffix in cases.items():
            with self.subTest(form=label):
                self.assert_shared_metadata_rejected(original + suffix)

    def test_noncanonical_declarations_reject_with_all_three_byte_sets_equal(self):
        original = self.files["migrations/versions/0003_fixture.py"]
        for declaration in ["revision: str = '0003'", "revision = alias = '0003'",
                            "(revision,) = ('0003',)", "revision = '000' + '3'",
                            "revision = str(3)", "revision = f'{3:04d}'"]:
            with self.subTest(form=declaration):
                changed = original.replace(b"revision = '0003'", declaration.encode())
                self.assert_shared_metadata_rejected(changed)
        for field in ["revision", "down_revision", "branch_labels", "depends_on"]:
            changed = b"\n".join(line for line in original.split(b"\n")
                                   if not line.startswith((field + " = ").encode()))
            with self.subTest(missing=field):
                self.assert_shared_metadata_rejected(changed)

    def test_definition_time_expressions_and_unrecognised_module_statements_reject(self):
        original = self.files["migrations/versions/0003_fixture.py"]
        variants = [
            original.replace(b"def upgrade():", b"def upgrade(value=(revision := '9999')):"),
            original.replace(b"def upgrade():", b"@rewrite_metadata\ndef upgrade():"),
            original.replace(b"def upgrade():", b"def upgrade() -> (revision := '9999'):"),
            original.replace(b"def upgrade():", b"def upgrade[T]():"),
            original + b"type revision = str\n",
            original + b"class Other:\n    globals()['revision'] = '9999'\n",
            original + b"exec(never_execute_this)\n",
        ]
        for index, source in enumerate(variants):
            with self.subTest(form=index):
                self.assert_shared_metadata_rejected(source)

    def test_canonical_docstring_imports_and_inert_function_bodies_remain_supported(self):
        name = "migrations/versions/0003_fixture.py"
        source = (b'"""Metadata words such as revision in a docstring are inert."""\n'
                  b"from alembic import op\nimport sqlalchemy as sa\n" + self.files[name]
                  + b"def downgrade():\n    revision = 'body-local-not-module'\n"
                  b"    raise AssertionError('MUST NOT EXECUTE')\n")
        files = {**self.files, name: source}
        shared = tuple(sorted((k, v) for k, v in files.items()
                              if k in policy.MIGRATION_SUPPORT or k.startswith("migrations/versions/")))
        decision = self.decide(files=files, approval=replace(self.approved, migration_files=shared),
                               runtime=replace(self.runtime, migration_files=shared))
        self.assertTrue(decision.compatible)
        self.assertFalse(decision.activation_authorized)

    def test_snapshot_identity_schema_shape_and_reader_are_pinned(self):
        for value, code in [(replace(self.schema, evidence_id="another"), "evidence_invalid"),
                            (replace(self.schema, reader="untrusted-reader"), "evidence_invalid"),
                            (replace(self.schema, schema_digest="0" * 64), "schema_shape_mismatch")]:
            self.assertEqual(self.decide(schema=value).code, code)

    def test_stale_future_and_naive_evidence_reject(self):
        for delta in [-31, 1]:
            self.assertEqual(self.decide(runtime=replace(self.runtime,
                             observed_at=NOW + timedelta(seconds=delta))).code, "evidence_stale")
        self.assertEqual(self.decide(schema=replace(self.schema,
                         observed_at=NOW.replace(tzinfo=None))).code, "evidence_invalid")
        self.assertEqual(self.decide(now=None).code, "clock_required")

    def test_startup_contract_and_every_reviewed_startup_hash_are_required(self):
        self.assertEqual(self.decide(approval=replace(self.approved, entrypoint_contract="run.sh")).code,
                         "startup_not_approved")
        self.assertEqual(self.decide(approval=replace(self.approved, startup_hashes=())).code,
                         "startup_not_approved")
        for name in policy.STARTUP_FILES:
            with self.subTest(name=name):
                self.assertEqual(self.decide(files={**self.files, name: b"unknown startup"}).code,
                                 "startup_pin_mismatch")

    def test_duplicate_unsafe_and_nonbyte_metadata_fail_closed(self):
        cases = [(*self.approved.dependency_files, self.approved.dependency_files[0]),
                 (("../escape", b"x"),), (("requirements.txt", "not bytes"),)]
        for items in cases:
            self.assertFalse(self.decide(approval=replace(self.approved, dependency_files=items)).compatible)

    def test_policy_does_not_open_files_or_execute_candidate(self):
        with patch("builtins.open", side_effect=AssertionError("pure policy opened a file")), \
                patch.object(policy.sqlite3, "connect", side_effect=AssertionError("pure policy opened DB")):
            self.assertTrue(self.decide().compatible)


@unittest.skipUnless(POSIX, "SQLite snapshot path contract requires Linux/POSIX; run Linux tests")
class SQLiteSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.path = self.root / "fixture.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE alembic_version(version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
            db.execute("INSERT INTO alembic_version VALUES('0003')")
            db.execute("CREATE TABLE private_rows(password TEXT)")
            db.execute("INSERT INTO private_rows VALUES('SYNTHETIC-DO-NOT-READ')")

    def inspect(self, **kwargs):
        return policy.inspect_schema(self.path, evidence_id="fixture-snapshot",
                                     quiescent_snapshot=True, **kwargs)

    def payloads(self):
        return {p.name: p.read_bytes() for p in self.root.iterdir() if p.is_file()}

    def test_metadata_head_fingerprint_and_no_payload_writes(self):
        before = self.payloads()
        read = self.inspect()
        self.assertEqual(read.head, "0003")
        self.assertEqual(read.reader, policy.SCHEMA_READER)
        self.assertRegex(read.schema_digest, r"^[0-9a-f]{64}$")
        self.assertEqual(self.payloads(), before)
        self.assertEqual(len(before), 1)

    def test_snapshot_evidence_combines_with_independently_trusted_runtime_bytes(self):
        evidence = self.inspect()
        files, approved, runtime, _ = fixtures()
        approved = replace(approved, schema_digest=evidence.schema_digest)
        runtime = replace(runtime, observed_at=evidence.observed_at)
        decision = policy.assess_release(release(files), approval=approved, runtime=runtime,
                                         schema=evidence, now=evidence.observed_at)
        self.assertTrue(decision.compatible)
        self.assertFalse(decision.activation_authorized)
        newer = policy.assess_release(release(source_files(4)), approval=approved, runtime=runtime,
                                      schema=evidence, now=evidence.observed_at)
        self.assertEqual(newer.code, "migration_window_required")

    def test_unknown_quiescence_rejects_before_opening_any_database(self):
        with patch.object(policy.os, "open", side_effect=AssertionError("opened without evidence")):
            with self.assertRaisesRegex(policy.PolicyError, "^snapshot_provenance_required$"):
                policy.inspect_schema(self.path, evidence_id="fixture-snapshot")

    def test_sql_allowlist_denies_business_reads_writes_attach_and_pragmas(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.set_authorizer(policy._authorize)
            self.assertEqual(db.execute("SELECT version_num FROM main.alembic_version").fetchone(), ("0003",))
            for sql in ["SELECT password FROM private_rows", "DELETE FROM alembic_version",
                        "CREATE TABLE forbidden(x)", "ATTACH DATABASE ':memory:' AS candidate",
                        "PRAGMA wal_checkpoint", "PRAGMA query_only=OFF", "SELECT load_extension('x')"]:
                with self.subTest(sql=sql), self.assertRaises(sqlite3.DatabaseError):
                    db.execute(sql)
            db.set_authorizer(None)

    def test_only_fixed_metadata_queries_and_connection_pragmas_are_issued(self):
        statements = []
        original = sqlite3.connect
        class Traced(sqlite3.Connection):
            def execute(self, sql, *args):
                statements.append(sql)
                return super().execute(sql, *args)
        def connect(*args, **kwargs):
            self.assertIn("?mode=ro&cache=private", args[0])
            self.assertNotIn("immutable", args[0])
            self.assertNotIn("nolock", args[0])
            return original(*args, factory=Traced, **kwargs)
        with patch.object(policy.sqlite3, "connect", side_effect=connect):
            self.inspect()
        self.assertEqual(len(statements), 7)
        self.assertFalse(any("private_rows" in s or "ATTACH" in s or "checkpoint" in s for s in statements))

    def test_uncheckpointed_wal_commit_is_refused_without_sqlite_open_or_payload_changes(self):
        writer = sqlite3.connect(self.path)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        main_before = self.path.read_bytes()
        writer.execute("UPDATE alembic_version SET version_num='0004'")
        writer.commit()
        self.assertEqual(writer.execute("SELECT version_num FROM alembic_version").fetchone(), ("0004",))
        self.assertEqual(self.path.read_bytes(), main_before)
        self.assertGreater(Path(str(self.path) + "-wal").stat().st_size, 0)
        before = self.payloads()
        with patch.object(policy.sqlite3, "connect", side_effect=AssertionError("must reject before connect")):
            with self.assertRaisesRegex(policy.PolicyError, "^sqlite_wal_requires_snapshot$"):
                self.inspect()
        self.assertEqual(self.payloads(), before)

    def test_native_mode_ro_alone_can_create_wal_sidecars_in_temporary_fixture(self):
        # Limitation witness only: never use this native pattern in the policy.
        with closing(sqlite3.connect(self.path)) as writer, writer:
            writer.execute("PRAGMA journal_mode=WAL")
        self.assertFalse(Path(str(self.path) + "-wal").exists())
        self.assertEqual(self.path.read_bytes()[18:20], b"\x02\x02")
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as reader:
            reader.execute("SELECT version_num FROM alembic_version").fetchall()
            self.assertTrue(Path(str(self.path) + "-wal").exists())
            self.assertTrue(Path(str(self.path) + "-shm").exists())

    def test_sidecars_reject_even_when_header_is_not_wal(self):
        for suffix in ["-wal", "-shm", "-journal"]:
            with self.subTest(suffix=suffix):
                sidecar = Path(str(self.path) + suffix)
                sidecar.write_bytes(b"inert")
                before = self.payloads()
                with self.assertRaisesRegex(policy.PolicyError, "^sqlite_sidecars_require_snapshot$"):
                    self.inspect()
                self.assertEqual(self.payloads(), before)
                sidecar.unlink()

    def test_exclusive_lock_obeys_finite_busy_timeout(self):
        locker = sqlite3.connect(self.path)
        self.addCleanup(locker.close)
        locker.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        with self.assertRaisesRegex(policy.PolicyError, "^sqlite_busy$"):
            self.inspect(timeout=0.05)
        self.assertLess(time.monotonic() - started, 1.0)
        locker.rollback()
        self.assertEqual(self.inspect().head, "0003")

    def test_missing_invalid_and_linked_files_are_not_created_or_followed(self):
        absent = self.root / "absent.sqlite3"
        with self.assertRaises(policy.PolicyError):
            policy.inspect_schema(absent, evidence_id="fixture", quiescent_snapshot=True)
        self.assertFalse(absent.exists())
        linked = self.root / "link.sqlite3"
        linked.symlink_to(self.path)
        with self.assertRaises(policy.PolicyError):
            policy.inspect_schema(linked, evidence_id="fixture", quiescent_snapshot=True)
        linked.unlink()
        os.link(self.path, linked)
        with self.assertRaises(policy.PolicyError):
            self.inspect()

    def test_zero_or_multiple_revision_rows_reject(self):
        for rows in [[], [("0003",), ("0004",)]]:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("DELETE FROM alembic_version")
                db.executemany("INSERT INTO alembic_version VALUES(?)", rows)
            with self.assertRaisesRegex(policy.PolicyError, "^sqlite_single_head_required$"):
                self.inspect()

    def test_revision_view_cannot_read_private_business_content(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE alembic_version")
            db.execute("CREATE VIEW alembic_version AS SELECT password AS version_num FROM private_rows")
        with self.assertRaisesRegex(policy.PolicyError, "^sqlite_revision_table_required$"):
            self.inspect()

    def test_schema_size_and_vm_deadline_are_bounded(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            for i in range(policy.MAX_SCHEMA_ROWS):
                db.execute(f"CREATE TABLE fixture_{i}(value)")
        with self.assertRaisesRegex(policy.PolicyError, "^schema_metadata_invalid$"):
            self.inspect()

    def test_vm_and_final_observation_deadline_rejects_late_result(self):
        ticks = iter([0.0])
        with patch.object(policy.time, "monotonic", side_effect=lambda: next(ticks, 2.0)):
            with self.assertRaisesRegex(policy.PolicyError, "^sqlite_timeout$"):
                self.inspect(timeout=0.01)

    def test_timeout_input_and_changing_snapshot_refuse(self):
        for value in [True, 0, -1, 1.1, float("nan")]:
            with self.subTest(value=value), self.assertRaisesRegex(policy.PolicyError, "^sqlite_timeout_invalid$"):
                self.inspect(timeout=value)
        original = policy._file_state
        calls = []
        def changed(path):
            state = original(path)
            calls.append(1)
            return state if len(calls) == 1 else (*state[:-1], state[-1] + 1)
        with patch.object(policy, "_file_state", side_effect=changed):
            with self.assertRaisesRegex(policy.PolicyError, "^sqlite_snapshot_changed$"):
                self.inspect()

    def test_ro_file_and_directory_payloads_remain_unchanged(self):
        before = self.payloads()
        self.path.chmod(0o400)
        self.root.chmod(0o500)
        try:
            self.assertEqual(self.inspect().head, "0003")
            self.assertEqual(self.payloads(), before)
        finally:
            self.root.chmod(0o700)
            self.path.chmod(0o600)


if __name__ == "__main__":
    unittest.main()
