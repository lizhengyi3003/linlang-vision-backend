"""Trusted, metadata-only compatibility policy; no candidate imports or activation.

Approval and runtime evidence are supplied by a separately trusted controller.
None are obtained from release.json or application settings. This module has no
CLI, default database path, credential reader, migration or launcher invocation.
"""

import ast
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from scripts.verify_release import VerifiedRelease, MAX_FILE, MAX_MEMBERS, safe_path


DEPENDENCY_FILES = frozenset({
    "requirements.txt", "requirements-gpu.txt", "requirements-vm.lock",
    "runtime/dsh/package.json", "runtime/dsh/package-lock.json",
})
MIGRATION_SUPPORT = frozenset({
    "alembic.ini", "migrations/env.py", "migrations/script.py.mako",
})
STARTUP_FILES = frozenset({
    "backend/main.py", "backend/runtime.py", "backend/db.py",
    "backend/settings.py", "scripts/run.sh",
})
DIRECT_ENTRYPOINT = "direct-uvicorn-no-alembic-v1"
SCHEMA_READER = "quiescent-rollback-metadata-v1"
MAX_AGE = 30
MAX_SCHEMA_ROWS = 512
MAX_SCHEMA_BYTES = 512 * 1024


class PolicyError(ValueError):
    """Only constant codes, never database/SQL/path/OS exception text."""


def _need(condition, code):
    if not condition:
        raise PolicyError(code)


def _sha(value, length=40):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def _identity(value):
    return type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value) is not None


@dataclass(frozen=True)
class RuntimeApproval:
    candidate_sha: str
    runtime_source_sha: str
    dependency_files: tuple[tuple[str, bytes], ...]
    migration_files: tuple[tuple[str, bytes], ...]
    schema_head: str
    schema_digest: str
    startup_hashes: tuple[tuple[str, str], ...]
    entrypoint_contract: str


@dataclass(frozen=True)
class RuntimeEvidence:
    evidence_id: str
    source_sha: str
    dependency_files: tuple[tuple[str, bytes], ...]
    migration_files: tuple[tuple[str, bytes], ...]
    observed_at: datetime


@dataclass(frozen=True)
class SchemaEvidence:
    evidence_id: str
    head: str
    schema_digest: str
    observed_at: datetime
    reader: str = SCHEMA_READER


@dataclass(frozen=True)
class PolicyDecision:
    compatible: bool
    code: str
    activation_authorized: bool = field(default=False, init=False)


def _byte_map(items):
    _need(type(items) is tuple and 0 < len(items) <= MAX_MEMBERS, "metadata_invalid")
    result = {}
    for pair in items:
        _need(type(pair) is tuple and len(pair) == 2, "metadata_invalid")
        name, data = pair
        _need(type(name) is str and type(data) is bytes and len(data) <= MAX_FILE,
              "metadata_invalid")
        try:
            safe_path(name)
        except ValueError:
            raise PolicyError("metadata_invalid") from None
        _need(name not in result, "metadata_invalid")
        result[name] = data
    return result


def _migration_values(tree):
    """Accept a small declaration grammar, not partial Python interpretation.

    Apart from an initial docstring and the two canonical Alembic imports,
    module statements must be one literal declaration per metadata name or
    undecorated zero-argument upgrade/downgrade definitions. No module calls,
    control flow, annotations, rebinding or deletion are silently skipped.
    """
    fields = {"revision", "down_revision", "branch_labels", "depends_on"}
    values, functions = {}, set()
    for index, statement in enumerate(tree.body):
        if (index == 0 and isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Constant)
                and type(statement.value.value) is str):
            continue
        if isinstance(statement, ast.Import):
            _need(len(statement.names) == 1 and statement.names[0].name == "sqlalchemy"
                  and statement.names[0].asname == "sa", "migration_metadata_invalid")
            continue
        if isinstance(statement, ast.ImportFrom):
            _need(statement.level == 0 and statement.module == "alembic"
                  and len(statement.names) == 1 and statement.names[0].name == "op"
                  and statement.names[0].asname is None, "migration_metadata_invalid")
            continue
        if isinstance(statement, ast.FunctionDef):
            arguments = statement.args
            _need(statement.name in {"upgrade", "downgrade"} and statement.name not in functions
                  and not statement.decorator_list and statement.returns is None
                  and not statement.type_params and not arguments.posonlyargs
                  and not arguments.args and arguments.vararg is None
                  and not arguments.kwonlyargs and not arguments.kw_defaults
                  and arguments.kwarg is None and not arguments.defaults,
                  "migration_metadata_invalid")
            functions.add(statement.name)
            continue  # These bodies cannot run during the accepted module declarations.
        _need(isinstance(statement, ast.Assign) and len(statement.targets) == 1
              and isinstance(statement.targets[0], ast.Name), "migration_metadata_invalid")
        name = statement.targets[0].id
        _need(name in fields and name not in values and isinstance(statement.value, ast.Constant)
              and type(statement.value.value) in {str, type(None)}, "migration_metadata_invalid")
        values[name] = statement.value.value
    _need(values.keys() == fields, "migration_metadata_invalid")
    return values


def _migration_head(files):
    _need(MIGRATION_SUPPORT <= files.keys(), "migration_metadata_invalid")
    revisions = {}
    for name, data in files.items():
        if name in MIGRATION_SUPPORT:
            continue
        _need(re.fullmatch(r"migrations/versions/[A-Za-z0-9_-]+\.py", name) is not None,
              "migration_metadata_invalid")
        try:
            tree = ast.parse(data.decode("utf-8"), mode="exec", feature_version=(3, 12))
            values = _migration_values(tree)
        except (SyntaxError, UnicodeError, ValueError, TypeError, RecursionError):
            raise PolicyError("migration_metadata_invalid") from None
        revision, parent = values.get("revision"), values.get("down_revision")
        _need(_identity(revision) and (parent is None or _identity(parent))
              and "down_revision" in values and values.get("branch_labels") is None
              and values.get("depends_on") is None and revision not in revisions,
              "migration_metadata_invalid")
        revisions[revision] = parent
    _need(0 < len(revisions) <= 64, "migration_graph_invalid")
    parents = {p for p in revisions.values() if p is not None}
    heads = set(revisions) - parents
    _need(parents <= revisions.keys() and len(heads) == 1
          and list(revisions.values()).count(None) == 1, "migration_graph_invalid")
    head = next(iter(heads))
    visited, cursor = set(), head
    while cursor is not None:
        _need(cursor not in visited, "migration_graph_invalid")
        visited.add(cursor)
        cursor = revisions[cursor]
    _need(visited == revisions.keys(), "migration_graph_invalid")
    return head


def _fresh(observed, now):
    _need(type(observed) is datetime and observed.utcoffset() is not None,
          "evidence_invalid")
    _need(0 <= (now - observed).total_seconds() <= MAX_AGE, "evidence_stale")


def assess_release(release, *, approval=None, runtime=None, schema=None, now=None):
    """Pure decision from independently approved pins and fresh trusted metadata.

    A compatible decision is an observation, never an installation/activation
    permit. Trusted callers must reacquire compatible evidence in their future
    single promotion window; these dataclasses do not authenticate their caller.
    """
    try:
        _need(type(release) is VerifiedRelease, "verified_release_required")
        _need(type(approval) is RuntimeApproval, "runtime_approval_unknown")
        _need(type(runtime) is RuntimeEvidence and type(schema) is SchemaEvidence,
              "runtime_evidence_unknown")
        _need(type(now) is datetime and now.utcoffset() is not None, "clock_required")
        _need(_sha(approval.candidate_sha) and _sha(approval.runtime_source_sha)
              and _sha(approval.schema_digest, 64), "approval_invalid")
        _need(release.selection.source_sha == approval.candidate_sha, "candidate_not_approved")
        _need(_identity(runtime.evidence_id) and runtime.evidence_id == schema.evidence_id
              and schema.reader == SCHEMA_READER, "evidence_invalid")
        _fresh(runtime.observed_at, now)
        _fresh(schema.observed_at, now)
        _need(runtime.source_sha == approval.runtime_source_sha, "runtime_source_mismatch")
        candidate = _byte_map(release.files)
        deps = _byte_map(approval.dependency_files)
        installed_deps = _byte_map(runtime.dependency_files)
        _need(deps.keys() == DEPENDENCY_FILES and installed_deps.keys() == DEPENDENCY_FILES,
              "dependency_metadata_invalid")
        _need(deps == installed_deps, "runtime_dependency_mismatch")
        _need(all(candidate.get(k) == v for k, v in deps.items()), "dependency_changed")
        migrations = _byte_map(approval.migration_files)
        installed_migrations = _byte_map(runtime.migration_files)
        approved_head = _migration_head(migrations)
        candidate_migrations = {k: v for k, v in candidate.items()
                                if k in MIGRATION_SUPPORT or k.startswith("migrations/versions/")}
        _migration_head(candidate_migrations)
        _need(migrations == installed_migrations, "runtime_migration_mismatch")
        _need(candidate_migrations == migrations, "migration_window_required")
        _need(approval.schema_head == approved_head and schema.head == approved_head,
              "schema_migration_window_required")
        _need(schema.schema_digest == approval.schema_digest, "schema_shape_mismatch")
        _need(approval.entrypoint_contract == DIRECT_ENTRYPOINT, "startup_not_approved")
        _need(type(approval.startup_hashes) is tuple, "startup_not_approved")
        pins = dict(approval.startup_hashes)
        _need(len(pins) == len(approval.startup_hashes) and pins.keys() == STARTUP_FILES,
              "startup_not_approved")
        _need(all(_sha(v, 64) and k in candidate
                  and hashlib.sha256(candidate[k]).hexdigest() == v for k, v in pins.items()),
              "startup_pin_mismatch")
        return PolicyDecision(True, "source_compatible_only")
    except PolicyError as error:
        return PolicyDecision(False, str(error))
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        return PolicyDecision(False, "policy_input_invalid")


def schema_fingerprint(rows):
    """Hash schema metadata only; callers must supply independently approved rows."""
    _need(type(rows) is tuple and 0 < len(rows) <= MAX_SCHEMA_ROWS, "schema_metadata_invalid")
    for row in rows:
        _need(type(row) is tuple and len(row) == 4
              and all(type(v) is str for v in row[:3])
              and (row[3] is None or type(row[3]) is str), "schema_metadata_invalid")
    raw = json.dumps(rows, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    _need(len(raw) <= MAX_SCHEMA_BYTES, "schema_metadata_limit")
    return hashlib.sha256(raw).hexdigest()


def _file_state(path):
    _need(path.is_absolute() and path.resolve(strict=True) == path, "sqlite_path_invalid")
    for ancestor in (path, *path.parents):
        _need(not ancestor.is_symlink(), "sqlite_path_invalid")
    value = path.lstat()
    _need(stat.S_ISREG(value.st_mode) and value.st_nlink == 1, "sqlite_path_invalid")
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def _no_sidecars(path):
    _need(not any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")),
          "sqlite_sidecars_require_snapshot")


def _authorize(action, first, second, database, trigger):
    if trigger is not None:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_TRANSACTION and first in {"BEGIN", "ROLLBACK"}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and database == "main":
        if first in {"sqlite_master", "sqlite_schema"} and second in {"type", "name", "tbl_name", "sql"}:
            return sqlite3.SQLITE_OK
        if first == "alembic_version" and second == "version_num":
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def inspect_schema(database, *, evidence_id, quiescent_snapshot=False, timeout=0.25):
    """Read only metadata from an externally established quiescent snapshot.

    Live WAL is deliberately unsupported: mode=ro/query_only cannot promise
    no WAL shared-memory/sidecar effects. No immutable/nolock, checkpoint,
    snapshot creation, backup or recovery is attempted. An assertion by an
    untrusted candidate is not evidence of snapshot quiescence.
    """
    connection, descriptor = None, None
    try:
        _need(quiescent_snapshot is True and _identity(evidence_id), "snapshot_provenance_required")
        _need(isinstance(database, Path) and os.name == "posix" and hasattr(os, "O_NOFOLLOW"),
              "sqlite_platform_unsupported")
        _need(type(timeout) in (float, int) and math.isfinite(timeout) and 0.01 <= timeout <= 1,
              "sqlite_timeout_invalid")
        before = _file_state(database)
        descriptor = os.open(database, os.O_RDONLY | os.O_NOFOLLOW)
        held = os.fstat(descriptor)
        _need((held.st_dev, held.st_ino) == before[:2], "sqlite_snapshot_changed")
        header = os.read(descriptor, 100)  # SQLite file header only, not business pages.
        _need(len(header) == 100 and header[:16] == b"SQLite format 3\0", "sqlite_header_invalid")
        _need(header[18:20] == b"\x01\x01", "sqlite_wal_requires_snapshot")
        _no_sidecars(database)
        deadline = time.monotonic() + timeout
        connection = sqlite3.connect(database.as_uri() + "?mode=ro&cache=private", uri=True,
                                     timeout=timeout, isolation_level=None, cached_statements=0)
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_SCHEMA_BYTES)
        connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 65536)
        connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        _need(connection.execute("PRAGMA query_only").fetchone() == (1,), "sqlite_readonly_unavailable")
        connection.set_authorizer(_authorize)
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
        connection.execute("BEGIN")
        rows = tuple(connection.execute(
            "SELECT type,name,tbl_name,sql FROM main.sqlite_schema ORDER BY type,name LIMIT ?",
            (MAX_SCHEMA_ROWS + 1,)).fetchmany(MAX_SCHEMA_ROWS + 1))
        digest = schema_fingerprint(rows)
        _need(any(row[0] == "table" and row[1] == row[2] == "alembic_version" for row in rows),
              "sqlite_revision_table_required")
        revisions = connection.execute("SELECT version_num FROM main.alembic_version LIMIT 2").fetchmany(2)
        _need(len(revisions) == 1 and _identity(revisions[0][0]), "sqlite_single_head_required")
        connection.execute("ROLLBACK")
        connection.close()
        connection = None
        _need(time.monotonic() < deadline, "sqlite_timeout")
        _no_sidecars(database)
        _need(_file_state(database) == before, "sqlite_snapshot_changed")
        return SchemaEvidence(evidence_id, revisions[0][0], digest, datetime.now(timezone.utc))
    except PolicyError:
        raise
    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorcode", 0) & 255
        if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise PolicyError("sqlite_busy") from None
        if code == sqlite3.SQLITE_INTERRUPT:
            raise PolicyError("sqlite_timeout") from None
        raise PolicyError("sqlite_read_failed") from None
    except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
        raise PolicyError("sqlite_read_failed") from None
    finally:
        if connection is not None:
            try:
                connection.close()  # Read transaction only; never commit/checkpoint.
            except sqlite3.Error:
                pass
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
