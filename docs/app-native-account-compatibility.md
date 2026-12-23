# App-native SPA account compatibility

This adapter closes the visible SPA account-management gap identified at backend
`5986ed618f45e1588b326a969c0d9a440e78e3d0` and frontend
`c7cac770c75fdafcd8c7c5206870f3eeeeae242c`. That SPA first reads `/api/roles`
and then `/api/accounts`; neither path existed in the app entrypoint.

All four endpoints use the current app `User` / `UserSession`, its
`smuggling_session` authentication and its admin-only management guard. They do
not mount the legacy backend, import its accounts, add schema, or create dynamic
roles. Existing native Jinja `/admin/users` and `/api/admin/*` remain separate
and unchanged. `/api/login`, `/api/me`, and their existing identity projections
are unchanged.

| Method and path | Successful response |
| --- | --- |
| `GET /api/roles` | `200 {roles: Role[], permissions: Record<string,string>}` |
| `GET /api/accounts` | `200 Account[]`, ordered by actual integer user ID |
| `POST /api/accounts` | `201 Account`, after the real database commit |
| `PUT /api/accounts/{id}` | `200 Account`, after the real database commit |

`Account` contains exactly `{id, username, role_id, enabled}`. `id` is the
canonical positive decimal string for the app's stable integer primary key;
the database ID is unchanged. PUT accepts only this canonical form, up to the
SQLite signed 64-bit maximum. An invalid ID is 422; a valid missing ID is 404.
Responses never contain passwords, hashes or session tokens.

`Role` contains exactly `{id, name, permissions, preset}`. The two roles, in
order, are `admin` (管理员) and `officer` (普通关员), both `preset: true`.
Their sorted permission arrays come from the existing `LiveService`
capability mapping. The permission-label map names only its existing seven
capabilities. No `roles.manage`, `audit.read`, or `agent.use` grant is added.
Role writes are unsupported; `POST /api/roles` is 405 and
`PUT /api/roles/{id}` is 404. Management requests are 401 when unauthenticated
and 403 for the officer role. An unknown actor role cannot use this service.

## Request and validation contract

Creation requires string `username`, string `role_id`, string `password`, and
optional boolean `enabled` (default true). Initial `enabled: false` is persisted
in the same creation transaction, so that user cannot log in. Native username
policy is preserved: trim on creation and reject an empty username. Native
password policy is preserved: at least six characters. The SPA may retain its
stricter password form requirement. This adapter does not change native policy.

PUT accepts any subset of `role_id`, `enabled`, `password`, and `username`.
An omitted field is preserved. Explicit null, wrong types, non-boolean enabled,
unknown keys and malformed payloads are 422. `operator` and every unknown role
are 400, not aliases for officer. Passwords shorter than six and empty names
are 400. A submitted username must match the stored name exactly; renaming is
400. A duplicate trimmed username on creation is 409. No field is silently
discarded. An empty or unchanged PUT succeeds without changing timestamps,
revoking sessions or appending a misleading update audit.

The current administrator cannot disable themselves or reset their own password
here (400). The last enabled administrator cannot be demoted (409); disabled
administrators do not satisfy that guard. Demoting oneself is possible only
when another enabled administrator remains, and revokes the caller's session.
Concurrent compatibility writers are serialized before counting administrators.

## Transaction and session guarantees

Each mutation obtains SQLite `BEGIN IMMEDIATE` before rereading the current
actor, matching session token/user ID, enabled state, expiry, revocation,
username and admin role, and the current target. Password hashing is preparation
outside the transaction and supplies no authority. A session revoked during
that preparation or between the HTTP dependency and service call is rejected
before writes. The write lock keeps other SQLite writers from changing these
proofs until commit. Stale actor identity/session is 401, not an inherited grant
from the request's earlier `AuthUser` object.

Role, enabled status and password changes are one mutation. Any such actual
change revokes all existing target sessions in that same transaction. One
`account.update` audit records field names and resulting role/enabled state,
never password values, hashes or tokens. Creation records `account.create`.
Validation, uniqueness, authorization and pre-commit/audit failures roll back
account, session and audit changes together. Password preparation alone does
not write or log a password.

Only after commit does the adapter call existing
`PresenceHub.force_disconnect_user`, which revokes live subscriptions and stops
owned resources using the app's current supported cleanup hooks. Account
creation requests a metrics refresh after commit. Database commit and presence
notification are not a distributed transaction: process interruption or a
post-commit notification failure cannot undo committed state, and the caller
must re-read rather than assume a failed response means no commit. Revoked
sessions remain invalid in the database. No background retry or new event
delivery guarantee is introduced.

Native account creation, password reset and status changes now share the same
write transaction and live actor/session checks. They retain native response
shapes and username/password policy, including self-disable/self-reset refusal.
Native password reset revokes all target sessions in its audit transaction;
an actual enabled-state change also revokes sessions (including re-enabling, so
old credentials do not silently resume a session). Presence cleanup follows
commit. A captured native `AuthUser` cannot be reused after a compatibility
demotion/disable/reset, and a captured compatibility actor cannot write after
a native reset/disable. Unauthorized late requests are 401/403 rather than
successful writes. Both entrypoints obtain `BEGIN IMMEDIATE` before validating
the actor and checking that a role/status change leaves an enabled admin, so
mixed writers cannot race past each other's administrator count or revocation.
No guard is claimed for direct SQL or unrelated administrative operations.

## Frontend alignment and remaining boundaries

The frontend owner must choose an actual returned role rather than the old
`operator` default, describe the two roles as fixed, and remove the implication
that this management form can reset the current administrator's own password.
An independently authenticated change-password flow would require its own
contract. This backend package does not edit frontend source or solve those
form differences by granting dynamic role privileges.

Audit authorization and `/api/audit` compatibility are outside this package.
The current app roles do not expose that SPA route. This is not a claim that
all legacy SPA features or identity-template rebuilding are implemented.

`tests/test_app_account_compat.py` uses temporary SQLite, generated accounts,
real HTTP TestClient requests and existing authentication. It covers exact
shapes, initial disablement, native policy, authorization/expiry races,
concurrent unique creation and last-admin demotion, rollback, session
revocation, existing presence hooks and native Jinja/auth isolation. They also
cover controlled and simultaneous mixed-entrypoint races, HTTP dependency
revocation, native hashing-time revocation and transaction/notification faults.
The original focused tests remain unchanged. These tests do not use production
accounts or databases, load models, deploy, migrate or prove
production availability. Local validation uses an existing private CPU test
environment; natural hosted CI supplies the Linux Python 3.12 regression.
