import hashlib
import json
import math
import unittest
from dataclasses import FrozenInstanceError, replace

from scripts.screening_task_state import (
    ActorContext, Availability, Capture, Detection, DeliveryState, Evaluation,
    EventState, HistoryFilter, HistoryState, InputState, ModelBinding, ModelState,
    PresenceMetrics, ReceiptState, ResourceLimits, ScreeningResult,
    ScreeningTaskReducer, StopConfirmation, StopState, TaskEvent, TaskInput, TaskState,
)

DIGEST = "a" * 64
RELEASE = "release-2026-12"

def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()

def actor(name="u1", display="Alice", epoch=1, permission=1, scope="scope-a", generation=1):
    return ActorContext(name, display, epoch, permission, scope, generation)

def model(state=ModelState.BOUND):
    if state is not ModelState.BOUND:
        return ModelBinding(state, requested_tier="n", reason="not-installed")
    return ModelBinding(state, requested_tier="n", release_id=RELEASE, weight_sha256=DIGEST,
                        architecture="yolo", model_version="11n", class_map_digest=DIGEST,
                        policy_version="policy-1")

def limits(**overrides):
    values = dict(max_tasks=20, max_inputs_per_task=8, max_results_per_task=20,
                  max_captures_per_task=20, max_dispatches_per_task=10,
                  max_events_per_task=40, max_intents=20, max_event_keys=200,
                  max_cursors=20, max_history_items=20, max_page_size=10,
                  max_actor_contexts=20, max_detections_per_result=8)
    values.update(overrides)
    return ResourceLimits(**values)

def image(input_id="in-1", index=0, state=InputState.VALIDATED):
    return TaskInput(input_id, index, input_id + ".jpg", 12, DIGEST, state,
                     None if state is InputState.VALIDATED else "not-accepted")

def make_task(reducer, *, who=None, task_id="task-1", intent="intent-1", inputs=None,
              binding=None, created=10):
    who = who or actor()
    inputs = inputs or (image(),)
    return reducer.create_task(actor=who, task_id=task_id, intent_id=intent,
                               payload_sha256=digest(intent), input_kind="images",
                               inputs=inputs, model_binding=binding or model(),
                               created_at=created, event_id="event-" + task_id)[0]

def start_running(reducer, *, who=None, task_id="task-1", inputs=None):
    who = who or actor()
    make_task(reducer, who=who, task_id=task_id, inputs=inputs)
    reducer.transition(task_id=task_id, actor=who, target=TaskState.QUEUED,
                       now=11, event_id="queued-" + task_id)
    return reducer.transition(task_id=task_id, actor=who, target=TaskState.RUNNING,
                              now=12, event_id="running-" + task_id,
                              execution_generation=1, worker_lease_id="lease-" + task_id)

def result(task_id, input_id="in-1", result_id="result-1", evaluation=Evaluation.NO_HIT,
           ordinal=0, sample_id=None, frame_index=None, pts_ms=None, error_code=None):
    detections = ()
    if evaluation is Evaluation.HIT:
        detections = (Detection(7, "target", 0.91, (1.0, 1.0, 10.0, 10.0),
                                "frame", 20, 20),)
    return ScreeningResult(result_id, task_id, input_id, ordinal, evaluation, 20,
                           detections, sample_id, frame_index, pts_ms, RELEASE, error_code)

class ScreeningTaskStateTests(unittest.TestCase):
    def setUp(self):
        self.reducer = ScreeningTaskReducer(limits())
        self.alice = actor()

    def test_value_objects_are_immutable_and_unknown_model_has_no_release(self):
        task = make_task(self.reducer, binding=model(ModelState.UNKNOWN))
        with self.assertRaises(FrozenInstanceError):
            task.inputs[0].display_name = "changed"
        with self.assertRaises(ValueError):
            ModelBinding(ModelState.UNKNOWN, release_id=RELEASE)
        blocked = self.reducer.transition(task_id=task.task_id, actor=self.alice,
                                          target=TaskState.QUEUED, now=11, event_id="blocked-1")
        self.assertEqual(blocked.state, TaskState.BLOCKED)
        self.assertEqual(blocked.failure_code, "model_unavailable")

    def test_creation_is_stable_and_payload_conflict_is_rejected(self):
        first, created = self.reducer.create_task(
            actor=self.alice, task_id="task-1", intent_id="intent-1", payload_sha256=digest("p"),
            input_kind="images", inputs=(image(),), model_binding=model(), created_at=1, event_id="e1")
        self.assertTrue(created)
        again, created = self.reducer.create_task(
            actor=self.alice, task_id="other-id", intent_id="intent-1", payload_sha256=digest("p"),
            input_kind="images", inputs=(image(),), model_binding=model(), created_at=99, event_id="e2")
        self.assertFalse(created)
        self.assertEqual(first, again)
        with self.assertRaises(ValueError):
            self.reducer.create_task(actor=self.alice, task_id="other-id", intent_id="intent-1",
                                     payload_sha256=digest("changed"), input_kind="images",
                                     inputs=(image(),), model_binding=model(), created_at=2, event_id="e3")
        self.assertEqual(tuple(self.reducer.tasks), ("task-1",))

    def test_invalid_create_does_not_register_partial_state(self):
        with self.assertRaises(ValueError):
            make_task(self.reducer, inputs=(image("x", 1),))
        self.assertEqual(len(self.reducer.tasks), 0)

    def test_lifecycle_success_and_zero_hit_are_distinct_from_unknown(self):
        start_running(self.reducer)
        self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                worker_lease_id="lease-task-1", result=result("task-1"), event_id="result-event")
        done = self.reducer.transition(task_id="task-1", actor=self.alice, target=TaskState.SUCCEEDED,
                                       now=21, event_id="success", plan_complete=True,
                                       execution_generation=1, worker_lease_id="lease-task-1")
        self.assertEqual(done.state, TaskState.SUCCEEDED)
        self.assertEqual(done.evaluated_count, 1)
        self.assertEqual(done.hit_result_count, 0)

    def test_partial_requires_usable_result_and_retains_failure(self):
        inputs = (image("in-1", 0), image("in-2", 1))
        start_running(self.reducer, inputs=inputs)
        self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                worker_lease_id="lease-task-1", result=result("task-1"), event_id="result-1")
        self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                worker_lease_id="lease-task-1",
                                result=result("task-1", "in-2", "result-2", Evaluation.ERROR,
                                              ordinal=1, error_code="decode-failed"), event_id="result-2")
        partial = self.reducer.transition(task_id="task-1", actor=self.alice, target=TaskState.PARTIAL,
                                          now=30, event_id="partial", plan_complete=True,
                                          execution_generation=1, worker_lease_id="lease-task-1")
        self.assertEqual(partial.state, TaskState.PARTIAL)
        self.assertEqual([r.evaluation for r in partial.results], [Evaluation.NO_HIT, Evaluation.ERROR])

    def test_cancel_running_requires_exact_release_proof(self):
        start_running(self.reducer)
        pending = self.reducer.transition(task_id="task-1", actor=self.alice,
                                          target=TaskState.CANCEL_REQUESTED, now=13, event_id="cancel")
        self.assertEqual(pending.stop_state, StopState.PENDING)
        with self.assertRaises(ValueError):
            self.reducer.confirm_cancelled(task_id="task-1", actor=self.alice,
                confirmation=StopConfirmation("task-1", 1, "wrong", True, False, 14), event_id="bad")
        uncertain = self.reducer.mark_stop_unconfirmed(task_id="task-1", actor=self.alice,
                                                       now=14, event_id="stop-unknown")
        self.assertEqual(uncertain.stop_state, StopState.UNCONFIRMED)
        cancelled = self.reducer.confirm_cancelled(task_id="task-1", actor=self.alice,
            confirmation=StopConfirmation("task-1", 1, "lease-task-1", True, False, 15), event_id="cancelled")
        self.assertEqual(cancelled.state, TaskState.CANCELLED)
        self.assertEqual(cancelled.stop_state, StopState.CONFIRMED)
        with self.assertRaises(ValueError):
            self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                    worker_lease_id="lease-task-1", result=result("task-1"), event_id="late")

    def test_queued_cancel_requires_no_worker_proof(self):
        task = make_task(self.reducer)
        self.reducer.transition(task_id=task.task_id, actor=self.alice, target=TaskState.QUEUED,
                                now=11, event_id="queued")
        self.reducer.transition(task_id=task.task_id, actor=self.alice, target=TaskState.CANCEL_REQUESTED,
                                now=12, event_id="cancel")
        cancelled = self.reducer.confirm_cancelled(task_id=task.task_id, actor=self.alice,
            confirmation=StopConfirmation(task.task_id, 0, None, True, True, 13), event_id="confirmed")
        self.assertEqual(cancelled.state, TaskState.CANCELLED)

    def test_result_units_and_capture_availability(self):
        start_running(self.reducer)
        self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                worker_lease_id="lease-task-1", result=result("task-1", evaluation=Evaluation.HIT), event_id="hit")
        with self.assertRaises(ValueError):
            self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                    worker_lease_id="lease-task-1", result=result("task-1", result_id="other", ordinal=1), event_id="duplicate")
        missing = Capture("cap-missing", "task-1", "result-1", "u1", 21, Availability.MISSING, None, "thumb")
        self.reducer.add_capture(task_id="task-1", actor=self.alice, worker_generation=1,
                                 worker_lease_id="lease-task-1", capture=missing, event_id="cap-missing")
        with self.assertRaises(ValueError):
            self.reducer.dispatch(task_id="task-1", actor=self.alice, dispatch_id="d1", capture_id="cap-missing",
                                  target_scope="office", intent_id="di", payload_sha256=digest("dispatch"), now=22, event_id="dispatch")

    def test_dispatch_receipt_is_idempotent_and_commit_requires_message(self):
        start_running(self.reducer)
        self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                worker_lease_id="lease-task-1", result=result("task-1", evaluation=Evaluation.HIT), event_id="hit")
        capture = Capture("cap-1", "task-1", "result-1", "u1", 21, Availability.AVAILABLE, DIGEST)
        self.reducer.add_capture(task_id="task-1", actor=self.alice, worker_generation=1,
                                 worker_lease_id="lease-task-1", capture=capture, event_id="cap")
        _, pending, first = self.reducer.dispatch(task_id="task-1", actor=self.alice, dispatch_id="d1", capture_id="cap-1",
                                                  target_scope="office", intent_id="di", payload_sha256=digest("dispatch"), now=22, event_id="dispatch")
        _, same, second = self.reducer.dispatch(task_id="task-1", actor=self.alice, dispatch_id="d2", capture_id="cap-1",
                                                target_scope="office", intent_id="di", payload_sha256=digest("dispatch"), now=23, event_id="retry")
        self.assertTrue(first); self.assertFalse(second); self.assertEqual(pending, same)
        with self.assertRaises(ValueError):
            self.reducer.resolve_dispatch(task_id="task-1", actor=self.alice, dispatch_id="d1", state=ReceiptState.COMMITTED,
                                          now=24, event_id="resolve", message_id=None)
        _, committed = self.reducer.resolve_dispatch(task_id="task-1", actor=self.alice, dispatch_id="d1", state=ReceiptState.COMMITTED,
                                                     now=24, event_id="resolve-ok", message_id="office-msg-1")
        self.assertEqual(committed.message_id, "office-msg-1")
        self.assertEqual(self.reducer.tasks["task-1"].confirmed_dispatch_count, 1)

    def test_stale_worker_and_model_release_are_rejected(self):
        start_running(self.reducer)
        with self.assertRaises(ValueError):
            self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=2, worker_lease_id="other",
                                    result=result("task-1"), event_id="stale")
        with self.assertRaises(ValueError):
            self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1, worker_lease_id="lease-task-1",
                                    result=replace(result("task-1"), release_id="other-release"), event_id="wrong-release")

    def test_history_cursor_is_bound_and_stable(self):
        make_task(self.reducer, task_id="task-1", intent="i1", created=1)
        make_task(self.reducer, task_id="task-2", intent="i2", created=2)
        filt = HistoryFilter()
        page = self.reducer.history_page(actor=self.alice, authorized=True, filters=filt, order="created_asc",
                                         page_size=1, now=3, cursor_id="cursor-1", cursor_expires_at=100)
        self.assertEqual(page.state, HistoryState.PARTIAL)
        cursor = page.next_cursor
        make_task(self.reducer, task_id="task-3", intent="i3", created=4)
        next_page = self.reducer.history_page(actor=self.alice, authorized=True, filters=filt, order="created_asc",
                                              page_size=2, now=5, cursor_id=cursor.cursor_id,
                                              cursor_expires_at=100, cursor=cursor)
        self.assertEqual([x.task_id for x in next_page.items], ["task-2"])
        tampered = replace(cursor, watermark=999)
        self.assertEqual(self.reducer.history_page(actor=self.alice, authorized=True, filters=filt, order="created_asc",
                                                   page_size=2, now=5, cursor_id=cursor.cursor_id,
                                                   cursor_expires_at=100, cursor=tampered).state, HistoryState.STALE)

    def test_history_states_and_explicit_unknown(self):
        filt = HistoryFilter()
        self.assertEqual(self.reducer.history_page(actor=self.alice, authorized=False, filters=filt, order="created_asc",
                                                   page_size=1, now=1, cursor_id="f", cursor_expires_at=2).state, HistoryState.FORBIDDEN)
        self.assertEqual(self.reducer.history_page(actor=self.alice, authorized=True, available=False, filters=filt,
                                                   order="created_asc", page_size=1, now=1, cursor_id="u", cursor_expires_at=2).state, HistoryState.UNKNOWN)
        empty = self.reducer.history_page(actor=self.alice, authorized=True, filters=filt, order="created_asc",
                                          page_size=1, now=1, cursor_id="e", cursor_expires_at=2)
        self.assertEqual((empty.state, empty.total), (HistoryState.EMPTY, 0))

    def test_event_replay_gap_reset_and_delivery_do_not_change_business_state(self):
        make_task(self.reducer)
        stored = self.reducer.events[("task-1", 1)]
        observer = actor("observer", "Observer", scope="scope-a")
        self.assertEqual(self.reducer.ingest_event(actor=observer, expected_context=observer, event=stored).state, EventState.ACCEPTED)
        self.assertEqual(self.reducer.ingest_event(actor=observer, expected_context=observer, event=stored).state, EventState.DUPLICATE)
        gap = TaskEvent("gap", "task-1", 3, 3, "task.queued", digest("gap"), 2, self.alice)
        self.assertEqual(self.reducer.ingest_event(actor=observer, expected_context=observer, event=gap).state, EventState.RESET_REQUIRED)
        with self.assertRaises(ValueError):
            TaskEvent("unknown", "task-1", 4, 4, "task.invented", digest("x"), 3, self.alice)
        self.assertEqual(self.reducer.tasks["task-1"].state, TaskState.CREATED)
        self.assertEqual(self.reducer.mark_delivery(task_id="task-1", actor=self.alice, seq=1, delivery=DeliveryState.UNKNOWN).delivery, DeliveryState.UNKNOWN)

    def test_late_context_and_revocation_are_rejected(self):
        make_task(self.reducer)
        event = self.reducer.events[("task-1", 1)]
        old = actor("u1", "Alice", epoch=0)
        observer = actor("observer", "Observer", scope="scope-a")
        self.assertEqual(self.reducer.ingest_event(actor=old, expected_context=old, event=event).state, EventState.STALE)
        self.assertEqual(self.reducer.ingest_event(actor=observer, expected_context=old, event=event).state, EventState.STALE)
        self.reducer.revoke(actor_id="observer", scope_id="scope-a", auth_epoch=1)
        self.assertEqual(self.reducer.ingest_event(actor=observer, expected_context=observer, event=event).state, EventState.FORBIDDEN)

    def test_presence_and_metrics_never_infer_zero(self):
        unknown = PresenceMetrics()
        self.assertIsNone(unknown.presence_count); self.assertIsNone(unknown.metrics_value)
        with self.assertRaises(ValueError):
            PresenceMetrics(presence_state="unknown", presence_count=0)
        with self.assertRaises(ValueError):
            PresenceMetrics(metrics_state="known", metrics_value=math.nan, metrics_as_of=1)

    def test_capacity_overflow_is_fail_closed(self):
        small = ScreeningTaskReducer(limits(max_tasks=1, max_event_keys=1, max_cursors=1))
        make_task(small)
        before = small.tasks["task-1"]
        with self.assertRaises(OverflowError):
            make_task(small, task_id="task-2", intent="i2")
        self.assertEqual(small.tasks["task-1"], before)
        with self.assertRaises(OverflowError):
            small.transition(task_id="task-1", actor=self.alice, target=TaskState.QUEUED, now=11, event_id="overflow")
        self.assertEqual(small.tasks["task-1"].state, TaskState.CREATED)

    def test_strict_numeric_and_input_bounds(self):
        with self.assertRaises(ValueError):
            ActorContext("u", "U", True, 1, "s", 1)
        with self.assertRaises(ValueError):
            Detection(1, "x", float("inf"), (0.0, 0.0, 1.0, 1.0), "f", 2, 2)
        with self.assertRaises(ValueError):
            TaskInput("i", 0.0, "x", 1, DIGEST, InputState.VALIDATED)
        with self.assertRaises(ValueError):
            make_task(self.reducer, inputs=(TaskInput("i", 0, "x", None, None, InputState.UNKNOWN),))


    def test_blocked_attempt_is_immutable_and_retry_is_new_task(self):
        old = make_task(self.reducer, binding=model(ModelState.BLOCKED))
        blocked = self.reducer.transition(task_id=old.task_id, actor=self.alice, target=TaskState.QUEUED,
                                          now=11, event_id="blocked")
        self.assertEqual(blocked.state, TaskState.BLOCKED)
        with self.assertRaises(ValueError):
            self.reducer.transition(task_id=old.task_id, actor=self.alice, target=TaskState.QUEUED,
                                    now=12, event_id="again")
        retry = self.reducer.create_task(actor=self.alice, task_id="retry", intent_id="retry-intent",
                                         payload_sha256=digest("retry"), input_kind="images", inputs=(image(),),
                                         model_binding=model(), created_at=13, event_id="retry-created",
                                         retry_of=old.task_id)[0]
        self.assertEqual(retry.retry_of, old.task_id)

    def test_failure_keeps_prior_committed_result_and_failure_code(self):
        start_running(self.reducer)
        self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                worker_lease_id="lease-task-1", result=result("task-1"), event_id="result")
        failed = self.reducer.transition(task_id="task-1", actor=self.alice, target=TaskState.FAILED,
                                         now=21, event_id="failed", plan_complete=False,
                                         failure_code="source-interrupted", execution_generation=1,
                                         worker_lease_id="lease-task-1")
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertEqual(failed.failure_code, "source-interrupted")
        self.assertEqual(failed.results[0].evaluation, Evaluation.NO_HIT)

    def test_unknown_and_not_evaluated_are_not_no_hit(self):
        start_running(self.reducer, inputs=(image("in-1", 0), image("in-2", 1)))
        for evaluation, input_id in ((Evaluation.UNKNOWN, "in-1"), (Evaluation.NOT_EVALUATED, "in-2")):
            snapshot = self.reducer.add_result(
                task_id="task-1", actor=self.alice, worker_generation=1,
                worker_lease_id="lease-task-1",
                result=result("task-1", input_id=input_id, result_id=evaluation.value,
                              evaluation=evaluation, ordinal=len(self.reducer.tasks["task-1"].results)),
                event_id="event-" + evaluation.value)
            self.assertEqual(snapshot.results[-1].evaluation, evaluation)
        self.assertEqual(self.reducer.tasks["task-1"].evaluated_count, 0)

    def test_duplicate_result_replay_does_not_increment_counts(self):
        start_running(self.reducer)
        value = result("task-1", evaluation=Evaluation.HIT)
        first = self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                        worker_lease_id="lease-task-1", result=value, event_id="result")
        second = self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                         worker_lease_id="lease-task-1", result=value, event_id="ignored")
        self.assertEqual(first, second)
        self.assertEqual(second.hit_result_count, 1)
        self.assertEqual(second.boxes_count, 1)

    def test_event_conflict_latches_reset_and_never_reconciles_by_later_frame(self):
        make_task(self.reducer)
        observer = actor("observer", "Observer", scope="scope-a")
        original = self.reducer.events[("task-1", 1)]
        conflict = replace(original, payload_sha256=digest("conflict"))
        self.assertEqual(self.reducer.ingest_event(actor=observer, expected_context=observer,
                                                   event=conflict).state, EventState.RESET_REQUIRED)
        self.assertEqual(self.reducer.ingest_event(actor=observer, expected_context=observer,
                                                   event=original).state, EventState.RESET_REQUIRED)

    def test_history_cursor_rejects_permission_generation_and_filter_change(self):
        make_task(self.reducer)
        make_task(self.reducer, task_id="task-2", intent="intent-2", created=11)
        page = self.reducer.history_page(actor=self.alice, authorized=True, filters=HistoryFilter(),
                                         order="created_asc", page_size=1, now=20,
                                         cursor_id="first", cursor_expires_at=80)
        cursor = page.next_cursor
        for changed_actor, filters in (
            (actor("u1", "Alice", permission=2), HistoryFilter()),
            (actor("u1", "Alice", generation=2), HistoryFilter()),
            (self.alice, HistoryFilter(states=(TaskState.CREATED,))),
        ):
            denied = self.reducer.history_page(actor=changed_actor, authorized=True, filters=filters,
                                               order="created_asc", page_size=1, now=21,
                                               cursor_id=cursor.cursor_id, cursor_expires_at=80,
                                               cursor=cursor)
            self.assertIn(denied.state, {HistoryState.FORBIDDEN, HistoryState.STALE})

    def test_revoke_capacity_halts_without_discarding_proof(self):
        small = ScreeningTaskReducer(limits(max_actor_contexts=1))
        small.revoke(actor_id="a", scope_id="s", auth_epoch=1)
        with self.assertRaises(OverflowError):
            small.revoke(actor_id="b", scope_id="s", auth_epoch=1)
        self.assertFalse(small._authorized(actor("a", "A", epoch=2, scope="s")))

    def test_forbidden_presence_and_metrics_cannot_leak_values(self):
        with self.assertRaises(ValueError):
            PresenceMetrics(presence_state="forbidden", presence_count=1, presence_as_of=2)
        with self.assertRaises(ValueError):
            PresenceMetrics(metrics_state="forbidden", metrics_value=0, metrics_as_of=2)



    def test_cancel_request_replay_is_idempotent_but_not_release_proof(self):
        start_running(self.reducer)
        first = self.reducer.transition(task_id="task-1", actor=self.alice,
                                        target=TaskState.CANCEL_REQUESTED, now=13, event_id="cancel-1")
        second = self.reducer.transition(task_id="task-1", actor=self.alice,
                                         target=TaskState.CANCEL_REQUESTED, now=14, event_id="cancel-retry")
        self.assertEqual(first, second)
        self.assertEqual(second.stop_state, StopState.PENDING)

    def test_old_actor_context_cannot_write_after_reauthentication(self):
        start_running(self.reducer)
        newer = actor("u1", "Alice", epoch=2)
        with self.assertRaises(PermissionError):
            self.reducer.add_result(task_id="task-1", actor=newer, worker_generation=1,
                                    worker_lease_id="lease-task-1", result=result("task-1"),
                                    event_id="new-context-with-old-task")
        self.assertEqual(self.reducer.tasks["task-1"].results, ())

    def test_capture_unknown_preserves_result_without_enabling_dispatch(self):
        start_running(self.reducer)
        self.reducer.add_result(task_id="task-1", actor=self.alice, worker_generation=1,
                                worker_lease_id="lease-task-1", result=result("task-1", evaluation=Evaluation.HIT),
                                event_id="hit")
        capture = Capture("cap-unknown", "task-1", "result-1", "u1", 21,
                          Availability.UNKNOWN, None, None)
        task = self.reducer.add_capture(task_id="task-1", actor=self.alice, worker_generation=1,
                                        worker_lease_id="lease-task-1", capture=capture, event_id="capture")
        self.assertEqual(task.hit_result_count, 1)
        self.assertEqual(task.captures[0].availability, Availability.UNKNOWN)
        with self.assertRaises(ValueError):
            self.reducer.dispatch(task_id="task-1", actor=self.alice, dispatch_id="dispatch-unknown",
                                  capture_id="cap-unknown", target_scope="office", intent_id="intent-unknown",
                                  payload_sha256=digest("unknown"), now=22, event_id="dispatch-unknown-event")

    def test_snapshot_filters_and_order_are_stable(self):
        make_task(self.reducer, task_id="task-a", intent="a", created=5)
        make_task(self.reducer, task_id="task-b", intent="b", created=4)
        page = self.reducer.history_page(actor=self.alice, authorized=True, filters=HistoryFilter(),
                                         order="created_desc", page_size=5, now=10,
                                         cursor_id="ordered", cursor_expires_at=20)
        self.assertEqual([item.task_id for item in page.items], ["task-a", "task-b"])
        self.assertEqual(page.state, HistoryState.COMPLETE)
        self.assertEqual(page.total, 2)

    def test_running_terminal_transitions_require_exact_worker_fencing(self):
        targets = (TaskState.SUCCEEDED, TaskState.PARTIAL, TaskState.FAILED)
        invalid_proofs = (
            ("old-generation", 0, "lease-task-1"),
            ("future-generation", 2, "lease-task-1"),
            ("wrong-lease", 1, "another-worker"),
            ("missing-generation", None, "lease-task-1"),
            ("missing-lease", 1, None),
            ("boolean-generation", True, "lease-task-1"),
            ("non-string-lease", 1, 7),
        )

        def prepare(target):
            reducer = ScreeningTaskReducer(limits())
            who = actor()
            inputs = (image("in-1", 0), image("in-2", 1)) if target is TaskState.PARTIAL else (image(),)
            start_running(reducer, who=who, inputs=inputs)
            if target is TaskState.SUCCEEDED:
                reducer.add_result(task_id="task-1", actor=who, worker_generation=1,
                                   worker_lease_id="lease-task-1", result=result("task-1"), event_id="result")
            elif target is TaskState.PARTIAL:
                reducer.add_result(task_id="task-1", actor=who, worker_generation=1,
                                   worker_lease_id="lease-task-1", result=result("task-1"), event_id="usable")
                reducer.add_result(task_id="task-1", actor=who, worker_generation=1,
                                   worker_lease_id="lease-task-1",
                                   result=result("task-1", "in-2", "error-result", Evaluation.ERROR,
                                                 ordinal=1, error_code="decode-failed"), event_id="failed-input")
            return reducer, who

        for target in targets:
            for proof_name, generation, lease in invalid_proofs:
                with self.subTest(target=target.value, proof=proof_name):
                    reducer, who = prepare(target)
                    before_tasks = dict(reducer.tasks)
                    before_events = dict(reducer.events)
                    before_seq = dict(reducer._last_seq)
                    before_revision = reducer._revision
                    complete = target in {TaskState.SUCCEEDED, TaskState.PARTIAL}
                    failure = "source-interrupted" if target is TaskState.FAILED else None
                    with self.assertRaises(ValueError):
                        reducer.transition(task_id="task-1", actor=who, target=target, now=30,
                                           event_id="rejected-" + proof_name,
                                           execution_generation=generation, worker_lease_id=lease,
                                           plan_complete=complete, failure_code=failure)
                    self.assertEqual(dict(reducer.tasks), before_tasks)
                    self.assertEqual(dict(reducer.events), before_events)
                    self.assertEqual(reducer._last_seq, before_seq)
                    self.assertEqual(reducer._revision, before_revision)
                    completed = reducer.transition(
                        task_id="task-1", actor=who, target=target, now=31,
                        event_id="valid-" + proof_name, execution_generation=1,
                        worker_lease_id="lease-task-1", plan_complete=complete,
                        failure_code=failure)
                    self.assertEqual(completed.state, target)

    def test_failed_task_dispatch_metadata_preserves_failure_and_event_detail(self):
        states = (ReceiptState.UNKNOWN, ReceiptState.COMMITTED, ReceiptState.FAILED)

        def assert_event_detail(reducer, event, event_type, dispatch_id):
            payload = json.dumps({"task_id": "task-1", "type": event_type,
                                  "detail": dispatch_id, "state": TaskState.FAILED.value,
                                  "revision": event.revision}, sort_keys=True, separators=(",", ":"))
            self.assertEqual(event.event_type, event_type)
            self.assertEqual(event.payload_sha256, hashlib.sha256(payload.encode("utf-8")).hexdigest())

        for receipt_state in states:
            with self.subTest(receipt_state=receipt_state.value):
                reducer = ScreeningTaskReducer(limits())
                who = actor()
                start_running(reducer, who=who)
                reducer.add_result(task_id="task-1", actor=who, worker_generation=1,
                                   worker_lease_id="lease-task-1",
                                   result=result("task-1", evaluation=Evaluation.HIT), event_id="hit")
                capture = Capture("capture-1", "task-1", "result-1", who.actor_id, 21,
                                  Availability.AVAILABLE, DIGEST)
                reducer.add_capture(task_id="task-1", actor=who, worker_generation=1,
                                    worker_lease_id="lease-task-1", capture=capture, event_id="capture")
                before_failure = reducer.transition(
                    task_id="task-1", actor=who, target=TaskState.FAILED, now=22,
                    event_id="source-failed", plan_complete=False,
                    failure_code="source-interrupted", execution_generation=1,
                    worker_lease_id="lease-task-1")
                stable = (before_failure.failure_code, before_failure.results,
                          before_failure.model_binding, before_failure.actor_context,
                          before_failure.state)

                pending_task, pending_receipt, created = reducer.dispatch(
                    task_id="task-1", actor=who, dispatch_id="dispatch-1",
                    capture_id="capture-1", target_scope="office", intent_id="intent-1",
                    payload_sha256=digest("dispatch-payload"), now=23,
                    event_id="dispatch-pending-event")
                self.assertTrue(created)
                self.assertEqual(pending_receipt.state, ReceiptState.PENDING)
                self.assertEqual((pending_task.failure_code, pending_task.results,
                                  pending_task.model_binding, pending_task.actor_context,
                                  pending_task.state), stable)
                pending_event = reducer.events[("task-1", reducer._last_seq["task-1"])]
                assert_event_detail(reducer, pending_event, "task.dispatch_pending", "dispatch-1")
                before_replay = reducer._revision
                same_task, same_receipt, created = reducer.dispatch(
                    task_id="task-1", actor=who, dispatch_id="different-id",
                    capture_id="capture-1", target_scope="office", intent_id="intent-1",
                    payload_sha256=digest("dispatch-payload"), now=24,
                    event_id="dispatch-replay-event")
                self.assertFalse(created)
                self.assertEqual(same_receipt, pending_receipt)
                self.assertEqual((same_task.failure_code, same_task.results,
                                  same_task.model_binding, same_task.actor_context,
                                  same_task.state), stable)
                self.assertEqual(reducer._revision, before_replay)

                message_id = "office-message-1" if receipt_state is ReceiptState.COMMITTED else None
                resolved_task, resolved_receipt = reducer.resolve_dispatch(
                    task_id="task-1", actor=who, dispatch_id="dispatch-1", state=receipt_state,
                    now=25, event_id="dispatch-resolved-event", message_id=message_id)
                self.assertEqual(resolved_receipt.state, receipt_state)
                self.assertEqual((resolved_task.failure_code, resolved_task.results,
                                  resolved_task.model_binding, resolved_task.actor_context,
                                  resolved_task.state), stable)
                resolved_event = reducer.events[("task-1", reducer._last_seq["task-1"])]
                assert_event_detail(reducer, resolved_event, "task.dispatch_resolved", "dispatch-1")
                before_resolved_replay = reducer._revision
                replay_task, replay_receipt = reducer.resolve_dispatch(
                    task_id="task-1", actor=who, dispatch_id="dispatch-1", state=receipt_state,
                    now=26, event_id="dispatch-resolved-replay", message_id=message_id)
                self.assertEqual(replay_receipt, resolved_receipt)
                self.assertEqual((replay_task.failure_code, replay_task.results,
                                  replay_task.model_binding, replay_task.actor_context,
                                  replay_task.state), stable)
                self.assertEqual(reducer._revision, before_resolved_replay)


if __name__ == "__main__":
    unittest.main()
