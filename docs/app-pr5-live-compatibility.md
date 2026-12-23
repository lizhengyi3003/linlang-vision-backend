# PR #5 live compatibility adapter

This adapter exposes the current app's alert review, camera snapshot/frame/history,
and EventSource contracts over the app's own SQLite entities and services. It does
not attach the legacy backend router or claim that a browser camera is a physical
camera. Browser JPEG messages create a `lan_camera` task owned by the authenticated
user and pass through `ScreeningService.process_camera_frame`; a face result is a
YuNet detection only, not an identity match. Object mode returns unavailable when
the currently configured model cannot be resolved. Template rebuild remains HTTP
503 because this app has no identity-template training/rebuild pipeline.

PR #42 is temporarily stacked on `feat/app-personnel-pr5-20261222` while the
personnel compatibility work in PR #41 is its base. A separate read-only
`pr-stack-check.yml` workflow runs the full CPU Python and Node checks for this
exact pull-request target. The release workflow blob and its verifier pin remain
unchanged, and the stack workflow has no artifact-pack job. After PR #41 merges,
PR #42 should be retargeted to `main` and checked through the normal backend
workflow.

Both `POST /api/login` and `GET /api/me` return the same PR #5 identity with
a string `id`, `username`, `role`, `role_id` and sorted `permissions` from
`LiveService.permissions`. The browser uses the HttpOnly session cookie.
Neither compatibility response includes a session token. Both roles can read
subjects, read and publish camera frames, and read alerts. Only admins can
write subjects, manage accounts and review alerts. These fields enable the
frontend gates on first login and refresh. Each service still checks access.
Unsupported roles receive 403 and a newly issued rejected session is revoked.
Native `/api/auth/login` and `/api/auth/me` retain their existing formats.

Camera snapshots always provide array-valued `size`, `faces`, and `detections`,
including the offline/no-frame state. Frames and history are selected only from
tasks owned by the current user. WebSocket ingress accepts binary JPEG data up to
2 MiB, rejects dimensions above 1280x720, and processes at most one frame per
0.2 seconds per connection. Every malformed, non-binary, oversized, dimension-
rejected, or rate-limited frame receives a small `frame_ack` with `status=dropped`
so the one-in-flight browser sender can continue; dropped counts are updated
under the live-service lock. The server registers the camera socket in
`PresenceHub`. Session revocation synchronously stops the owned task before the
socket-close callback is scheduled, while `on_close` retries cleanup if the
first stop did not complete.

Snapshot and frame requests both prefer the newest running camera task with an
active processor for that user, then fall back to their most recent camera task.
The WebSocket acknowledges its own task even if another camera starts.
Frame versions are unique within a live-service instance, independent of the
per-task received count. A version that no longer matches the selected preview
returns 404. Versions do not persist across process restarts.

Camera state follows the fixed PR #5 Dashboard gate: an active task with an
actual processed frame is `online`; an active task with no frame yet is
`awaiting_frame`; no task or any terminal task projects to `offline`. Only
`online` enables the Dashboard preview and live controls, so an active task
without a processed frame cannot appear ready.
All states include a finite numeric `fps` (zero until two processed frames
establish a rate) and a supported `face` or `object` mode (the per-user selected
mode, defaulting to `face`, when offline). A new selection does not overwrite
`last_session.mode`. The opening WebSocket status reports the selected mode.
During an active mode change, a frame from the previous mode is withheld from
the preview and the state is `awaiting_frame` until a matching frame is available.
`vision` is a string and
`models` is a `{face, object}` map of string readiness values, matching the fixed
frontend type; the current page derives its displayed model state from the
separate service-status contract.

`/api/events/live` is a bounded snapshot observer, not a replay log. The initial
snapshot and subsequent snapshots use unnamed SSE `data:` messages for the fixed
frontend's default `EventSource.onmessage` handler. During idle periods the
server checks the session every 0.5 seconds and sends a newly authorized
camera and counts snapshot every five seconds by the monotonic clock.
Comments between snapshots do not reset the browser's 15-second timeout.
A snapshot confirms the current view, not the arrival of another camera frame.
Revocation removes the subscription under the hub lock. The generator checks
the registration before reading a snapshot and again before yielding data. A
revoked subscription ends with the named `revoked` event even when its queue
was full or a reset was already pending. Queue overflow on a valid subscription
discards stale notifications, emits a complete
snapshot marked `reset_required`, then closes. The subscriber is removed both by
the generator's `finally` block and the response background cleanup, which is
idempotent. Synthetic HTTP and loopback Tornado tests exercise protocol and
ownership semantics without loading a detector, physical camera, or production
service; those real-device/model end-to-end behaviors remain unverified.
