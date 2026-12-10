"""Focused pure tests for the R01-B/R06-A session state reducer."""

import unittest
from dataclasses import replace

from scripts.session_presence_state import (
    ContextBinding,
    Observation,
    ScopeReadiness,
    SessionPresenceReducer,
    confirmed_presence_total,
    summarize_readiness,
)


NOW = 100


def binding(
    *,
    actor: str = "alice",
    auth: int = 1,
    permission: int = 7,
    scope: str = "task",
    stream: int = 3,
    generation: int = 1,
    lease: str = "lease-a",
    expiry: int = 200,
    view: str = "view-a",
    filter_revision: int = 4,
) -> ContextBinding:
    return ContextBinding(actor, auth, permission, scope, stream, generation, lease, expiry, view, filter_revision)


def ready_reducer(*, watermark: int = 10, through: int = 12, pages: int = 2) -> tuple[SessionPresenceReducer, ContextBinding]:
    reducer = SessionPresenceReducer("task")
    current = binding()
    assert reducer.begin(current, watermark=watermark, replay_through=through, page_count=pages, now=NOW).accepted
    assert reducer.acknowledge(current, now=NOW).accepted
    for page in range(pages):
        assert reducer.snapshot_page(current, page=page, page_count=pages, watermark=watermark, now=NOW).accepted
    for seq in range(watermark + 1, through + 1):
        assert reducer.replay_event(current, seq=seq, now=NOW).accepted
    assert reducer.replay_complete(current, through=through, now=NOW).accepted
    return reducer, current


class SessionPresenceStateTests(unittest.TestCase):
    def test_binding_rejects_invalid_epoch(self):
        with self.assertRaises(ValueError):
            binding(auth=-1)

    def test_begin_starts_syncing(self):
        reducer = SessionPresenceReducer()
        result = reducer.begin(binding(), watermark=10, replay_through=12, page_count=2, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (True, "syncing"))

    def test_expired_begin_is_rejected(self):
        reducer = SessionPresenceReducer()
        result = reducer.begin(binding(expiry=100), watermark=0, replay_through=0, page_count=1, now=NOW)
        self.assertEqual((result.accepted, result.reason), (False, "lease_expired"))

    def test_ack_is_not_replay_completion(self):
        reducer = SessionPresenceReducer()
        current = binding()
        reducer.begin(current, watermark=10, replay_through=10, page_count=1, now=NOW)
        result = reducer.acknowledge(current, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (True, "syncing"))

    def test_event_requires_ack(self):
        reducer = SessionPresenceReducer()
        current = binding()
        reducer.begin(current, watermark=10, replay_through=11, page_count=1, now=NOW)
        result = reducer.replay_event(current, seq=11, now=NOW)
        self.assertEqual(result.reason, "ack_required")

    def test_snapshot_must_cover_every_page(self):
        reducer = SessionPresenceReducer()
        current = binding()
        reducer.begin(current, watermark=10, replay_through=10, page_count=2, now=NOW)
        reducer.acknowledge(current, now=NOW)
        reducer.snapshot_page(current, page=0, page_count=2, watermark=10, now=NOW)
        self.assertFalse(reducer.snapshot_pages_complete)

    def test_barrier_without_ack_is_rejected(self):
        reducer = SessionPresenceReducer()
        current = binding()
        reducer.begin(current, watermark=10, replay_through=10, page_count=1, now=NOW)
        self.assertEqual(reducer.replay_complete(current, through=10, now=NOW).reason, "ack_required")

    def test_barrier_before_pages_is_only_pending(self):
        reducer, current = ready_reducer(pages=1)
        # Build a separate incomplete context to make the ordering explicit.
        reducer = SessionPresenceReducer()
        reducer.begin(current, watermark=10, replay_through=10, page_count=2, now=NOW)
        reducer.acknowledge(current, now=NOW)
        result = reducer.replay_complete(current, through=10, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (True, "syncing"))

    def test_gap_is_reset_required(self):
        reducer = SessionPresenceReducer()
        current = binding()
        reducer.begin(current, watermark=10, replay_through=12, page_count=1, now=NOW)
        reducer.acknowledge(current, now=NOW)
        result = reducer.replay_event(current, seq=12, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (False, "reset-required"))

    def test_ordered_replay_is_contiguous(self):
        reducer = SessionPresenceReducer()
        current = binding()
        reducer.begin(current, watermark=10, replay_through=12, page_count=1, now=NOW)
        reducer.acknowledge(current, now=NOW)
        self.assertTrue(reducer.replay_event(current, seq=11, now=NOW).accepted)
        self.assertTrue(reducer.replay_event(current, seq=12, now=NOW).accepted)
        self.assertEqual(reducer.replay_sequences, frozenset({11, 12}))

    def test_duplicate_event_does_not_add_a_second_position(self):
        reducer, current = ready_reducer()
        result = reducer.replay_event(current, seq=11, now=NOW)
        self.assertEqual((result.accepted, result.changed, len(reducer.replay_sequences)), (True, False, 2))

    def test_wrong_barrier_h_is_rejected(self):
        reducer = SessionPresenceReducer()
        current = binding()
        reducer.begin(current, watermark=10, replay_through=11, page_count=1, now=NOW)
        reducer.acknowledge(current, now=NOW)
        reducer.replay_event(current, seq=11, now=NOW)
        result = reducer.replay_complete(current, through=10, now=NOW)
        self.assertEqual(result.reason, "barrier_through_mismatch")

    def test_final_requires_barrier(self):
        reducer = SessionPresenceReducer()
        current = binding()
        reducer.begin(current, watermark=10, replay_through=10, page_count=1, now=NOW)
        reducer.acknowledge(current, now=NOW)
        reducer.snapshot_page(current, page=0, page_count=1, watermark=10, now=NOW)
        result = reducer.finalize(current, now=NOW)
        self.assertEqual(result.reason, "replay_barrier_required")

    def test_valid_empty_replay_requires_explicit_barrier(self):
        reducer, current = ready_reducer(watermark=10, through=10, pages=1)
        result = reducer.finalize(current, now=NOW)
        self.assertEqual((reducer.phase, result.accepted), ("fresh", True))

    def test_valid_replay_becomes_fresh_only_at_final_check(self):
        reducer, current = ready_reducer()
        result = reducer.finalize(current, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (True, "fresh"))

    def test_final_check_at_lease_expiry_is_rejected(self):
        reducer, current = ready_reducer()
        result = reducer.finalize(current, now=current.lease_expires_at)
        self.assertEqual((result.accepted, result.reason, reducer.phase), (False, "lease_expired", "stale"))

    def test_old_actor_callback_cannot_mutate_current_view(self):
        reducer, current = ready_reducer()
        old = binding(actor="bob", auth=1, generation=1, lease="old")
        result = reducer.acknowledge(old, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (False, "syncing"))

    def test_every_binding_dimension_is_required(self):
        reducer, current = ready_reducer()
        variants = (
            replace(current, auth_epoch=2),
            replace(current, permission_revision=8),
            replace(current, scope_id="other-scope"),
            replace(current, stream_epoch=4),
            replace(current, subscription_generation=2),
            replace(current, lease_id="lease-b"),
            replace(current, view_id="view-b"),
            replace(current, filter_revision=5),
        )
        for variant in variants:
            with self.subTest(variant=variant):
                result = reducer.acknowledge(variant, now=NOW)
                self.assertEqual((result.accepted, result.reason), (False, "stale_context"))
                self.assertEqual(reducer.phase, "syncing")

    def test_old_generation_callback_is_rejected(self):
        reducer, current = ready_reducer()
        newer = binding(generation=2, lease="lease-b")
        self.assertTrue(reducer.begin(newer, watermark=20, replay_through=20, page_count=1, now=NOW).accepted)
        result = reducer.acknowledge(current, now=NOW)
        self.assertEqual(result.reason, "stale_context")

    def test_revoke_is_monotonic_and_clears_private_observations(self):
        reducer, current = ready_reducer()
        reducer.record_presence(current, count=4, as_of=99, now=NOW)
        result = reducer.revoke(actor_id="alice", scope_id="task", auth_epoch=1)
        self.assertEqual((result.accepted, reducer.phase, reducer.presence.state), (True, "forbidden", "unknown"))
        self.assertEqual(reducer.acknowledge(current, now=NOW).reason, "authorization_revoked")

    def test_stale_revocation_does_not_regress_new_epoch(self):
        reducer, current = ready_reducer()
        reducer.revoke(actor_id="alice", scope_id="task", auth_epoch=2)
        result = reducer.revoke(actor_id="alice", scope_id="task", auth_epoch=1)
        self.assertEqual(result.reason, "stale_revocation")

    def test_expiry_is_stale_and_same_context_cannot_resurrect(self):
        reducer, current = ready_reducer()
        reducer.expire(now=current.lease_expires_at)
        self.assertEqual(reducer.acknowledge(current, now=NOW).reason, "lease_expired")
        self.assertEqual(reducer.begin(current, watermark=10, replay_through=10, page_count=1, now=NOW).reason,
                         "old_subscription_generation")

    def test_rejected_old_begin_does_not_downgrade_current_fresh_state(self):
        reducer, current = ready_reducer()
        reducer.finalize(current, now=NOW)
        result = reducer.begin(current, watermark=20, replay_through=20, page_count=1, now=NOW)
        self.assertEqual((result.accepted, result.reason, reducer.phase),
                         (False, "old_subscription_generation", "fresh"))

    def test_stale_revocation_does_not_rewrite_current_state(self):
        reducer, current = ready_reducer()
        reducer.finalize(current, now=NOW)
        result = reducer.revoke(actor_id="alice", scope_id="task", auth_epoch=0)
        self.assertEqual((result.accepted, result.reason, reducer.phase),
                         (False, "stale_revocation", "fresh"))

    def test_new_generation_can_start_after_revocation(self):
        reducer, current = ready_reducer()
        reducer.revoke(actor_id="alice", scope_id="task", auth_epoch=1)
        newer = binding(auth=2, generation=2, lease="lease-b")
        result = reducer.begin(newer, watermark=10, replay_through=10, page_count=1, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (True, "syncing"))

    def test_live_before_barrier_is_rejected(self):
        reducer = SessionPresenceReducer()
        current = binding()
        reducer.begin(current, watermark=10, replay_through=10, page_count=1, now=NOW)
        reducer.acknowledge(current, now=NOW)
        self.assertEqual(reducer.live_event(current, seq=11, now=NOW).reason, "live_before_replay_barrier")

    def test_live_after_barrier_is_contiguous(self):
        reducer, current = ready_reducer()
        reducer.finalize(current, now=NOW)
        result = reducer.live_event(current, seq=13, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (True, "fresh"))

    def test_live_tail_does_not_rewrite_fixed_replay_h(self):
        reducer, current = ready_reducer()
        self.assertTrue(reducer.live_event(current, seq=13, now=NOW).accepted)
        self.assertTrue(reducer.live_event(current, seq=14, now=NOW).accepted)
        self.assertEqual((reducer.replay_through, reducer.live_sequences), (12, frozenset({13, 14})))
        self.assertTrue(reducer.finalize(current, now=NOW).accepted)

    def test_live_tail_gap_is_reset_required(self):
        reducer, current = ready_reducer()
        result = reducer.live_event(current, seq=14, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (False, "reset-required"))

    def test_duplicate_live_event_is_idempotent(self):
        reducer, current = ready_reducer()
        self.assertTrue(reducer.live_event(current, seq=13, now=NOW).accepted)
        result = reducer.live_event(current, seq=13, now=NOW)
        self.assertEqual((result.accepted, result.changed, reducer.live_sequences),
                         (True, False, frozenset({13})))

    def test_presence_unknown_does_not_become_zero(self):
        reducer = SessionPresenceReducer("presence")
        self.assertEqual((reducer.presence.state, confirmed_presence_total(reducer.presence)), ("unknown", None))

    def test_explicit_zero_presence_is_known_zero(self):
        reducer, current = ready_reducer()
        reducer.record_presence(current, count=0, as_of=100, now=NOW)
        self.assertEqual(confirmed_presence_total(reducer.presence), 0)

    def test_metrics_unknown_does_not_make_overall_fresh(self):
        task, _ = ready_reducer()
        task.finalize(task.context, now=NOW)  # type: ignore[arg-type]
        states = {"task": task.readiness(), "presence": ScopeReadiness("presence", "unknown"),
                  "metrics": ScopeReadiness("metrics", "unknown")}
        self.assertEqual(summarize_readiness(states), "partial")

    def test_all_required_scopes_must_be_fresh(self):
        states = {name: ScopeReadiness(name, "fresh") for name in ("task", "presence", "metrics")}
        self.assertEqual(summarize_readiness(states), "fresh")

    def test_forbidden_required_scope_is_not_empty(self):
        states = {"task": ScopeReadiness("task", "fresh"), "presence": ScopeReadiness("presence", "forbidden"),
                  "metrics": ScopeReadiness("metrics", "fresh")}
        self.assertEqual(summarize_readiness(states), "forbidden")

    def test_stale_finally_cannot_clear_new_busy_context(self):
        reducer, old = ready_reducer()
        newer = binding(generation=2, lease="lease-b")
        reducer.begin(newer, watermark=20, replay_through=20, page_count=1, now=NOW)
        result = reducer.finalize(old, now=NOW)
        self.assertEqual((result.accepted, reducer.context), (False, newer))

    def test_observation_requires_explicit_timestamp(self):
        with self.assertRaises(ValueError):
            Observation("known", 0, None)

    def test_known_observation_requires_a_value(self):
        with self.assertRaises(ValueError):
            Observation("known", None, 100)


if __name__ == "__main__":
    unittest.main()

