# App-native PR #5 personnel compatibility

This document describes the local source implementation on the isolated
`feat/app-personnel-pr5-20261222` worktree, based on app main
`1d8131a3976b228326cc574edb3af721c0081fb7`. It covers the app-native archive
and personnel APIs used by frontend PR #5. It does not claim that the frontend
is fully runtime-compatible or that this code has been deployed.

## Identity and authorization

The compatibility routes use the current app's `users` and `user_sessions`
tables and the existing `smuggling_session` cookie. They do not create a
second login system or read the legacy backend database.

`POST /api/login` and `POST /api/logout` are aliases for the existing app
authentication handlers. `GET /api/me` returns the current app user with a
stable decimal-string `id`, `role_id`, and the compatibility permission list.
Supported capabilities are fixed: `admin` has `subjects.read`,
`subjects.write`, and `accounts.manage`; `officer` has `subjects.read` only.
Unknown roles are denied. Protected reads require a current enabled user and
unexpired, non-revoked session. Writes re-read the user, role, session and
capability inside a SQLite `BEGIN IMMEDIATE` transaction before changing
state.

## Schema and archive model

The implementation adds app-native SQLAlchemy tables to the current app
database: `app_personnel_schema`, `archive_subjects`, `archive_terms`,
`archive_profiles`, `archive_tags`, and `archive_photos`. The schema marker is
version 1. First initialization adds the tables and seeds four person-type
terms; repeated initialization is idempotent. Existing app users, sessions,
screening tables and rows are not rewritten. This is not an Alembic migration
and does not import or mount the legacy `backend` application.

Initialization fails closed if personnel tables exist without a version
marker, if the marked table set or columns are incomplete or unexpected, if
required unique indexes are absent, or if the recorded version is malformed,
unsupported, or newer than this code. No automatic repair or version upgrade
is attempted. Existing production databases and data have not been inspected
or migrated by this source task.

Archive subject IDs remain the opaque internal lookup keys. Display codes are
unique: omitted, null, or blank codes receive a generated `P-` or `O-` code;
supported explicit codes remain accepted. `external_code` is a repeatable
business reference, not an identity, de-duplication key, or update locator.
Person metadata is separate from the face/object mode. Object archives return
`personnel: null` and reject non-empty personnel metadata. Converting a
classified face archive to an object requires explicitly clearing its
personnel metadata.

## API contract

All routes below require the app session cookie unless stated otherwise.
Dictionary and subject reads require `subjects.read`; subject and photo writes
require `subjects.write`; dictionary writes additionally require
`accounts.manage`.

| Route | Behavior |
| --- | --- |
| `GET /api/personnel/dictionaries` | Returns exactly `person_type`, `department`, `position`, and `tag`; disabled terms are returned with `enabled` and computed `selectable` values. |
| `POST /api/personnel/dictionaries/{kind}` | Creates one of the four fixed kinds. Only departments may specify a department parent. |
| `PUT /api/personnel/dictionaries/{kind}/{id}` | Replaces name, enabled state, and parent fields. Same-kind/same-parent names are unique after trim, NFC normalization and case folding, including root terms. |
| `DELETE /api/personnel/dictionaries/{kind}/{id}` | Deletes only unreferenced terms. Referenced terms or terms with child departments return 409; callers can disable a term instead. |
| `GET /api/subjects` | Lists archives with optional mode, enabled, literal text, person type, department, descendant-department, position, all-tag and classified/unclassified filters. Personnel filters apply only to face archives. |
| `POST /api/subjects` | Creates a face or object archive and optional face personnel metadata. |
| `GET /api/subjects/{id}` | Returns archive details, personnel metadata, photo limits and owned photo metadata. |
| `PUT /api/subjects/{id}` | Applies supplied scalar fields. Omitted personnel metadata is retained; `personnel: null` clears it; a personnel object replaces the complete metadata group. |
| `DELETE /api/subjects/{id}` | Deletes the archive, its metadata, and its owned photo records/files; unrelated screening and audit records are not targeted. |
| `POST /api/subjects/{id}/photos` | Uploads one validated JPEG or PNG. |
| `POST /api/subjects/{id}/photos/batch` | Validates up to 20 files, returning per-file accepted/error results for invalid images or duplicate content. Request-level count or byte-limit violations reject before archive/photo database changes. |
| `GET /api/subjects/{id}/photos/{photo_id}` | Serves only a photo owned by that archive, with `Cache-Control: no-store`. |
| `DELETE /api/subjects/{id}/photos/{photo_id}` | Deletes an owned photo record and its file. |
| `POST /api/subjects/{id}/rebuild` | Returns 503 unavailable without changing the archive. |

Photo constraints are enforced independently of the browser: at most 20
stored photos per archive and 20 files per batch, at most 20 MiB per image,
and at most 63 MiB of aggregate image bytes per batch. The batch route reads
only up to the remaining aggregate allowance plus one byte before rejecting
an over-limit request. The frontend PR #5 uploader has its own, lower 10 MiB
per-file batching rule; that client behavior does not replace server-side
validation. File names are reduced to safe display basenames, file bytes must
verify as JPEG/PNG, and duplicate digests are rejected per archive.

Photo bytes are stored under the current app data directory in
`personnel_photos`, not in a path supplied by the caller. Reads reject
out-of-root, symlink, missing, or wrong-owner paths. Archive images are stored
references only: this package does not create identity templates, claim a
successful rebuild, or run recognition from those images.

## Explicitly unsupported flows and verification boundary

The app has no archive identity-template store or rebuild service in this
write set. Therefore `POST /api/subjects/{id}/rebuild` always returns an
explicit 503; photo upload success is not recognition readiness. Frontend
live-add flows that call legacy `/api/camera/*` or `/api/events/live` remain
outside this compatibility layer. No claim is made that those routes work in
the current app, or that the whole frontend PR #5 is ready.

The focused tests use a temporary app SQLite database, synthetic JPEG/PNG
bytes, and the real FastAPI `TestClient` routes. They verify login/session
aliases, authorization and transaction rechecks, versioned schema behavior,
dictionary/subject semantics and filters, photo validation/storage/access,
and explicit rebuild unavailability. They do not use a production database,
real account/photo data, camera, model inference, or deployed service.
