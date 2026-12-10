# Screening task/history state reducer (draft v1)

This file documents the pure source contract implemented by `scripts/screening_task_state.py`. It is not an API, persistence schema, worker, model integration, upload pipeline, or deployment feature. It has not been connected to the application and has no real-business end-to-end validation.

## Trust and execution boundary

`ScreeningTaskReducer` is deterministic in-memory state. A caller must supply stable IDs, trusted `ActorContext`, authorization decisions, observed times, model binding, worker generation/lease, resource-release evidence, and finite `ResourceLimits`. Constructing these values authenticates nobody. The reducer has no clock, random source, filesystem, database, HTTP, WebSocket/SSE, camera, GPU, model loader, office integration, or persistence. Restarting it loses every fact; use as a production store would be incorrect.

The actor context snapshots actor/display ID, auth epoch, permission revision, scope and request generation. Task writes require an exact creation context and a non-revoked epoch. Shared history reads are limited to the caller-supplied authorized scope, but actual RBAC/object authorization must be checked by a future service on every request. `revoke` monotonically records an auth epoch; if its bounded ledger fills, the reducer halts mutations fail-closed. Old actor epochs, permission snapshots, generations, and worker leases cannot mutate a task.

## Values and lifecycle

All records are frozen dataclasses with immutable tuples. Inputs retain rejected/unknown rows; an evaluated result requires an accepted input and the exact bound model release. `hit`, `no_hit`, `error`, `not_evaluated`, and `unknown` are distinct. A `hit` needs detections; `no_hit` has none and must be an actual evaluated result. The reducer does not infer a no-hit result from missing model/input/capture data. An unknown/blocked model has no actual release ID and cannot run; queuing such a task records `blocked/model_unavailable`.

Transitions are one-way for an attempt: `created -> queued -> running -> succeeded | partial | failed`, or `created/queued -> blocked`; a nonterminal task can enter `cancel_requested -> cancelled`. `blocked` and other terminal attempts are immutable; retry means a new task with `retry_of` pointing to an owned blocked/failed/cancelled attempt. Succeeded requires an explicit complete-plan proof, all inputs accepted and evaluated, and no unresolved result/capture failure. Partial requires complete plan accounting, usable results and a recorded input/result/capture failure or unknown. Failed needs a stable failure code and keeps earlier committed results. A complete plan boolean is caller evidence, not something this reducer independently proves.

The `running -> succeeded | partial | failed` transition is accepted only with explicit, correctly typed `execution_generation` and `worker_lease_id` values matching the task's current worker proof. Missing, malformed, stale, future, or different-worker proofs are rejected before task, event sequence, or revision changes. The reducer does not infer these values from its current snapshot. Dispatch receipt updates are metadata-only: they preserve the task's failure code, results, model binding, actor context, and terminal state; the dispatch ID remains in event detail. Only `task.failed` and `task.blocked` lifecycle events set `failure_code`.

A cancel request is only `cancel_requested` and `pending`/`unconfirmed`; it is not proof of stopping. `StopConfirmation` must match task and execution generation, and for a running task the exact worker lease, with resource release confirmed. A queued task needs explicit `no_worker_owned` proof. A result committed before cancellation stays in the task; any result after the reducer processes cancellation is rejected. Thus concurrent result/cancel order must be serialized by a future persistence transaction. The value object is not a substitute for real source/decoder shutdown evidence.

Idempotency uses `(actor_id, intent_id)` and the payload digest, with semantic inputs/model/context also compared. Reuse with a changed digest or semantic payload conflicts. Result identity is unique by `(task_id, input_id, sample_id)` and result ordinal; capture and dispatch IDs are stable. Dispatch intent binds capture, target, repeat relation and digest. A dispatch receipt is not a message count: only `committed` with a durable external `message_id` counts. Broadcast delivery (`pending/unknown/confirmed`) is separate from the commit and never creates business counts.

## History and event replay

History is a fixed, in-memory, authorized-scope snapshot sorted by `(created_at, task_id)`. Its opaque cursor registry binds actor ID, auth epoch, permission revision, scope, generation, filter digest, order, watermark, position and expiry; the exact emitted immutable cursor must be presented back. Cursor tampering, expiry or context change returns stale/forbidden rather than silently continuing. `unknown`, `forbidden`, `stale`, `empty`, `partial` and `complete` are distinct. An unavailable read is `unknown`; an empty authorized snapshot may have exact `total=0`; no unknown value is converted to zero. A paged complete in-memory snapshot has an exact total; capacity/page overflow returns `partial` without claiming an unknown total.

Committed task events are appended with each mutation before any future broadcast adapter could send them. The reducer makes no exactly-once network claim. A receiver deduplicates `(task_id, seq)`; an event gap or conflicting frame latches `reset-required`. The latch is not silently cleared by later events. In this pure profile, ingested notifications must match the local authoritative committed event; an unknown/remote fact cannot create a result or count. A future snapshot replacement/reset operation needs a separately reviewed contract. Event delivery status is metadata only, not evidence of business completion.

## Independent availability and finite limits

`PresenceMetrics` defaults independently to unknown/null; task state never makes presence or metrics ready. Known values require explicit typed value and observation time; non-finite metric numbers are rejected. Unimplemented integrations remain unknown/unavailable.

Callers must choose finite positive limits for tasks, inputs, results, captures, dispatch receipts, detections per result, per-task/global events, intents, cursors, history rows, page size and actor/revocation contexts. No automatic eviction is performed: overflow rejects the operation or halts the affected reducer so a lost intent/revocation/event cannot appear successful. The in-memory reducer is single-threaded by contract; synchronization and durable transaction semantics belong to a future service/store.

## Evidence and non-claims

The focused unit tests exercise synthetic values and deterministic ordering only. They do not prove endpoint behavior, schema/migration compatibility, persistent replay across process restart, atomic database commit, RBAC integration, actual model weights, image/video/camera processing, capture storage, office messaging, event transport, UI behavior, performance, deployment, or production readiness. Current application behavior remains unchanged; no API/DB/migration/source wiring was added by this package.
