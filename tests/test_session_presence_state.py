"""Focused pure tests for the R01-B/R06-A session state reducer."""

import unittest
from dataclasses import replace

from scripts import session_presence_state as sp

from scripts.session_presence_state import (
    ContextBinding,
    Observation,
    ScopeReadiness,
    SCOPE_NAMES,
    StateLimits,
    ReadinessConfig,
    SessionPresenceReducer,
    confirmed_presence_total,
    summarize_readiness,
)


NOW = 100
# Synthetic capacities only; not production policy.
LIMITS = StateLimits(8, 4, 4, 4)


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
    reducer = SessionPresenceReducer("task", limits=LIMITS)
    current = binding()
    assert reducer.begin(current, watermark=watermark, replay_through=through, page_count=pages, now=NOW).accepted
    assert reducer.acknowledge(current, now=NOW).accepted
    for page in range(pages):
        assert reducer.snapshot_page(current, page=page, page_count=pages, watermark=watermark, now=NOW).accepted
    for seq in range(watermark + 1, through + 1):
        assert reducer.replay_event(current, seq=seq, now=NOW).accepted
    assert reducer.replay_complete(current, through=through, now=NOW).accepted
    return reducer, current


def view_config():
    return ReadinessConfig(tuple((name, binding(scope=name)) for name in ("task", "presence", "metrics")))


class SessionPresenceStateTests(unittest.TestCase):
    def test_binding_rejects_invalid_epoch(self):
        with self.assertRaises(ValueError):
            binding(auth=-1)

    def test_begin_starts_syncing(self):
        reducer = SessionPresenceReducer(limits=LIMITS)
        result = reducer.begin(binding(), watermark=10, replay_through=12, page_count=2, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (True, "syncing"))

    def test_expired_begin_is_rejected(self):
        reducer = SessionPresenceReducer(limits=LIMITS)
        result = reducer.begin(binding(expiry=100), watermark=0, replay_through=0, page_count=1, now=NOW)
        self.assertEqual((result.accepted, result.reason), (False, "lease_expired"))

    def test_ack_is_not_replay_completion(self):
        reducer = SessionPresenceReducer(limits=LIMITS)
        current = binding()
        reducer.begin(current, watermark=10, replay_through=10, page_count=1, now=NOW)
        result = reducer.acknowledge(current, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (True, "syncing"))

    def test_event_requires_ack(self):
        reducer = SessionPresenceReducer(limits=LIMITS)
        current = binding()
        reducer.begin(current, watermark=10, replay_through=11, page_count=1, now=NOW)
        result = reducer.replay_event(current, seq=11, now=NOW)
        self.assertEqual(result.reason, "ack_required")

    def test_snapshot_must_cover_every_page(self):
        reducer = SessionPresenceReducer(limits=LIMITS)
        current = binding()
        reducer.begin(current, watermark=10, replay_through=10, page_count=2, now=NOW)
        reducer.acknowledge(current, now=NOW)
        reducer.snapshot_page(current, page=0, page_count=2, watermark=10, now=NOW)
        self.assertFalse(reducer.snapshot_pages_complete)

    def test_barrier_without_ack_is_rejected(self):
        reducer = SessionPresenceReducer(limits=LIMITS)
        current = binding()
        reducer.begin(current, watermark=10, replay_through=10, page_count=1, now=NOW)
        self.assertEqual(reducer.replay_complete(current, through=10, now=NOW).reason, "ack_required")

    def test_barrier_before_pages_is_only_pending(self):
        reducer, current = ready_reducer(pages=1)
        # Build a separate incomplete context to make the ordering explicit.
        reducer = SessionPresenceReducer(limits=LIMITS)
        reducer.begin(current, watermark=10, replay_through=10, page_count=2, now=NOW)
        reducer.acknowledge(current, now=NOW)
        result = reducer.replay_complete(current, through=10, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (True, "syncing"))

    def test_gap_is_reset_required(self):
        reducer = SessionPresenceReducer(limits=LIMITS)
        current = binding()
        reducer.begin(current, watermark=10, replay_through=12, page_count=1, now=NOW)
        reducer.acknowledge(current, now=NOW)
        result = reducer.replay_event(current, seq=12, now=NOW)
        self.assertEqual((result.accepted, reducer.phase), (False, "reset-required"))

    def test_ordered_replay_is_contiguous(self):
        reducer = SessionPresenceReducer(limits=LIMITS)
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
        reducer = SessionPresenceReducer(limits=LIMITS)
        current = binding()
        reducer.begin(current, watermark=10, replay_through=11, page_count=1, now=NOW)
        reducer.acknowledge(current, now=NOW)
        reducer.replay_event(current, seq=11, now=NOW)
        result = reducer.replay_complete(current, through=10, now=NOW)
        self.assertEqual(result.reason, "barrier_through_mismatch")

    def test_final_requires_barrier(self):
        reducer = SessionPresenceReducer(limits=LIMITS)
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
        reducer = SessionPresenceReducer(limits=LIMITS)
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
        reducer = SessionPresenceReducer("presence", limits=LIMITS)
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
        self.assertEqual(summarize_readiness(states, config=view_config(), now=NOW), "partial")

    def test_all_required_scopes_must_be_fresh(self):
        states = {name: ScopeReadiness(name, "fresh", as_of=NOW, binding=binding(scope=name))
                  for name in ("task", "presence", "metrics")}
        self.assertEqual(summarize_readiness(states, config=view_config(), now=NOW), "fresh")

    def test_forbidden_required_scope_is_not_empty(self):
        states = {"task": ScopeReadiness("task", "fresh"), "presence": ScopeReadiness("presence", "forbidden"),
                  "metrics": ScopeReadiness("metrics", "fresh")}
        self.assertEqual(summarize_readiness(states, config=view_config(), now=NOW), "forbidden")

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


class FiveP2RegressionTests(unittest.TestCase):
    """Synthetic interleavings and hard boundaries from the fixed review."""

    def opened(self, *, through=12, pages=1, limits=LIMITS, current=None, scope="task"):
        s = SessionPresenceReducer(scope, limits=limits)
        b = current or binding(scope=scope)
        self.assertTrue(s.begin(b, watermark=10, replay_through=through, page_count=pages, now=NOW).accepted)
        self.assertTrue(s.acknowledge(b, now=NOW).accepted)
        return s, b

    def fresh_scope(self, name, *, current=None):
        s, b = self.opened(through=10, current=current, scope=name)
        self.assertTrue(s.snapshot_page(b, page=0, page_count=1, watermark=10, now=NOW).accepted)
        self.assertTrue(s.replay_complete(b, through=10, now=NOW).accepted)
        self.assertTrue(s.finalize(b, now=NOW).accepted)
        return s.readiness()

    def test_missing_replay_at_barrier_is_latched(self):
        s, b = self.opened()
        s.snapshot_page(b, page=0, page_count=1, watermark=10, now=NOW)
        self.assertTrue(s.replay_event(b, seq=11, now=NOW).accepted)
        result = s.replay_complete(b, through=12, now=NOW)
        self.assertEqual((result.accepted, result.reason, s.phase),
                         (False, "barrier_before_replay_complete", "reset-required"))
        self.assertFalse(s.replay_event(b, seq=12, now=NOW).accepted)
        self.assertFalse(s.replay_complete(b, through=12, now=NOW).accepted)
        self.assertFalse(s.finalize(b, now=NOW).accepted)
        self.assertEqual(s.replay_sequences, frozenset({11}))
        self.assertEqual(s.phase, "reset-required")
        self.assertFalse(s.begin(b, watermark=10, replay_through=12, page_count=1, now=NOW).accepted)

    def test_complete_replay_marker_may_precede_last_page(self):
        s, b = self.opened(pages=2)
        for seq in (11, 12):
            self.assertTrue(s.replay_event(b, seq=seq, now=NOW).accepted)
        self.assertTrue(s.replay_complete(b, through=12, now=NOW).accepted)
        self.assertFalse(s.finalize(b, now=NOW).accepted)
        for page in (0, 1):
            self.assertTrue(s.snapshot_page(b, page=page, page_count=2, watermark=10, now=NOW).accepted)
        self.assertTrue(s.finalize(b, now=NOW).accepted)

    def test_duplicate_complete_marker_is_idempotent(self):
        s, b = ready_reducer()
        self.assertFalse(s.replay_complete(b, through=12, now=NOW).changed)
        self.assertTrue(s.finalize(b, now=NOW).accepted)

    def test_readiness_export_preserves_exact_binding(self):
        s, b = ready_reducer()
        self.assertTrue(s.finalize(b, now=NOW).accepted)
        self.assertEqual(s.readiness().binding, b)

    def test_actual_fresh_scopes_from_different_actors_cannot_mix(self):
        states = [self.fresh_scope("task"),
                  self.fresh_scope("presence", current=binding(actor="bob", scope="presence")),
                  self.fresh_scope("metrics")]
        self.assertEqual(summarize_readiness(states, config=view_config(), now=NOW), "partial")

    def test_common_and_scope_specific_binding_dimensions_checked(self):
        for field, value in (("auth_epoch", 2), ("permission_revision", 8), ("view_id", "old-view"),
                             ("filter_revision", 5), ("view_generation", 1), ("stream_epoch", 4),
                             ("subscription_generation", 9), ("lease_id", "old-lease"),
                             ("lease_expires_at", 201), ("scope_id", "wrong-scope")):
            with self.subTest(field=field):
                wrong = replace(binding(scope="presence"), **{field: value})
                states = [self.fresh_scope("task"), self.fresh_scope("presence", current=wrong),
                          self.fresh_scope("metrics")]
                self.assertEqual(summarize_readiness(states, config=view_config(), now=NOW), "partial")

    def test_different_stream_generation_and_lease_are_valid_when_configured(self):
        bs = tuple((name, binding(scope=name, stream=index + 1, generation=index + 2,
                                 lease=f"lease-{index}"))
                   for index, name in enumerate(("task", "presence", "metrics")))
        config = ReadinessConfig(bs)
        states = [self.fresh_scope(name, current=b) for name, b in bs]
        self.assertEqual(summarize_readiness(states, config=config, now=NOW), "fresh")

    def test_duplicate_scope_cannot_override_forbidden_in_either_order(self):
        fresh = self.fresh_scope("presence")
        forbidden = replace(fresh, state="forbidden")
        for states in ([fresh, forbidden], [forbidden, fresh]):
            with self.subTest(states=states), self.assertRaises(ValueError):
                summarize_readiness(states, config=view_config(), now=NOW)

    def test_empty_missing_or_unbound_scope_never_proves_overall_fresh(self):
        config = view_config()
        self.assertEqual(summarize_readiness([], required=(), config=config, now=NOW), "partial")
        task = self.fresh_scope("task")
        self.assertEqual(summarize_readiness([task], config=config, now=NOW), "partial")
        unbound = [ScopeReadiness(name, "fresh", as_of=NOW) for name in SCOPE_NAMES]
        self.assertEqual(summarize_readiness(unbound, config=config, now=NOW), "partial")
        self.assertEqual(summarize_readiness([task], required=("task",), now=NOW), "partial")

    def test_current_config_is_not_inferred_from_consistent_old_evidence(self):
        old = tuple((name, binding(scope=name, view="old-view")) for name in SCOPE_NAMES)
        states = [self.fresh_scope(name, current=b) for name, b in old]
        self.assertEqual(summarize_readiness(states, config=view_config(), now=NOW), "partial")

    def test_explicit_authorized_task_only_configuration(self):
        task = self.fresh_scope("task")
        config = ReadinessConfig((("task", binding()),))
        self.assertEqual(summarize_readiness([task], config=config, now=NOW), "fresh")
        with self.assertRaises(ValueError):
            summarize_readiness([task], config=view_config(), now=NOW, required=("task",))

    def test_readiness_configuration_rejects_empty_duplicate_or_mixed_identity(self):
        for entries in ((), (("task", binding()), ("task", binding())),
                        (("task", binding()), ("presence", binding(actor="bob", scope="presence")))):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                ReadinessConfig(entries)

    def test_summary_rechecks_expiry_at_current_time(self):
        states = [self.fresh_scope(name) for name in SCOPE_NAMES]
        self.assertEqual(summarize_readiness(states, config=view_config(), now=199), "fresh")
        for now in (200, 201):
            self.assertEqual(summarize_readiness(states, config=view_config(), now=now), "partial")
        self.assertEqual(summarize_readiness(states, config=view_config()), "partial")

    def test_summary_iteration_is_bounded(self):
        item = self.fresh_scope("task")
        reads = []
        def endless():
            while True:
                reads.append(1)
                yield item
        with self.assertRaises(ValueError):
            summarize_readiness(endless(), config=view_config(), now=NOW)
        self.assertEqual(len(reads), 4)

    def test_expiry_never_weakens_forbidden_or_revocation_reason(self):
        for now in (200, 201):
            with self.subTest(now=now):
                s, b = ready_reducer()
                s.record_presence(b, count=3, as_of=NOW, now=NOW)
                s.record_metrics(b, value=4, as_of=NOW, now=NOW)
                s.revoke(actor_id=b.actor_id, scope_id=b.scope_id, auth_epoch=b.auth_epoch)
                result = s.expire(now=now)
                self.assertEqual((s.phase, s.reason, result.reason),
                                 ("forbidden", "authorization_revoked", "authorization_revoked"))
                for callback in (s.acknowledge, s.finalize):
                    self.assertEqual(callback(b, now=now).reason, "authorization_revoked")
                self.assertEqual(s.readiness().state, "forbidden")
                self.assertEqual((s.presence.state, s.metrics.state), ("unknown", "unknown"))

    def test_expiry_preserves_protocol_reset_until_explicit_new_generation(self):
        s, b = self.opened()
        s.replay_complete(b, through=12, now=NOW)
        self.assertEqual(s.phase, "reset-required")
        s.expire(now=200)
        self.assertEqual(s.phase, "reset-required")
        self.assertFalse(s.finalize(b, now=NOW).accepted)
        new = replace(b, subscription_generation=2, lease_id="lease-b", lease_expires_at=300)
        self.assertTrue(s.begin(new, watermark=12, replay_through=12, page_count=1, now=201).accepted)
        self.assertEqual(s.phase, "syncing")

    def test_all_time_entry_points_reject_invalid_numbers_before_mutation(self):
        from copy import deepcopy
        invalid = (float("nan"), float("inf"), -float("inf"), True, False, 100.0, -1, "100", None)
        for value in invalid:
            for operation in ("begin", "acknowledge", "snapshot_page", "replay_event", "replay_complete",
                              "finalize", "live_event", "expire", "record_presence", "record_metrics"):
                with self.subTest(value=value, operation=operation):
                    s, b = ready_reducer()
                    before = deepcopy(s.__dict__)
                    arguments = {"begin": dict(watermark=10, replay_through=12, page_count=1),
                                 "snapshot_page": dict(page=0, page_count=2, watermark=10),
                                 "replay_event": dict(seq=11), "replay_complete": dict(through=12),
                                 "live_event": dict(seq=13), "record_presence": dict(count=1, as_of=NOW),
                                 "record_metrics": dict(value=1, as_of=NOW)}.get(operation, {})
                    with self.assertRaises(ValueError):
                        if operation == "expire":
                            s.expire(now=value)
                        else:
                            getattr(s, operation)(b, now=value, **arguments)
                    self.assertEqual(s.__dict__, before)

    def test_as_of_rejects_non_integer_or_nonfinite_values(self):
        for value in (float("nan"), float("inf"), True, 1.0, -1, "1"):
            with self.subTest(value=value):
                s, b = ready_reducer()
                for callback, kwargs in ((s.record_presence, dict(count=1)), (s.record_metrics, dict(value=1))):
                    with self.assertRaises(ValueError):
                        callback(b, as_of=value, now=NOW, **kwargs)
                with self.assertRaises(ValueError):
                    Observation("known", 0, value)
                self.assertEqual((s.presence.state, s.metrics.state), ("unknown", "unknown"))

    def test_metric_values_keep_finite_decimal_support_without_boolean_or_nan(self):
        s, b = ready_reducer()
        self.assertTrue(s.record_metrics(b, value=-2.5, as_of=NOW, now=NOW).accepted)
        self.assertEqual(s.metrics.value, -2.5)
        for value in (True, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                s.record_metrics(b, value=value, as_of=NOW, now=NOW)
        self.assertEqual(s.metrics.value, -2.5)

    def test_protocol_integer_fields_reject_bool_and_float_aliases(self):
        from copy import deepcopy
        for value in (True, False, 0.0, 1.0, 10.0, 12.0, float("nan"), float("inf")):
            for operation, field in (("replay_event", "seq"), ("live_event", "seq"),
                                     ("replay_complete", "through"), ("snapshot_page", "page"),
                                     ("snapshot_page", "page_count"), ("snapshot_page", "watermark"),
                                     ("begin", "watermark"), ("begin", "replay_through"), ("begin", "page_count")):
                with self.subTest(value=value, operation=operation, field=field):
                    s, b = ready_reducer()
                    args = {"begin": dict(watermark=10, replay_through=12, page_count=1),
                            "snapshot_page": dict(page=0, page_count=2, watermark=10),
                            "replay_event": dict(seq=11), "live_event": dict(seq=13),
                            "replay_complete": dict(through=12)}[operation]
                    args[field] = value
                    before = deepcopy(s.__dict__)
                    with self.assertRaises(ValueError):
                        getattr(s, operation)(b, now=NOW, **args)
                    self.assertEqual(s.__dict__, before)

    def test_exact_large_integer_time_and_sequence_preserve_precision(self):
        w = 2**53 + 1
        b = binding(expiry=2**63)
        s = SessionPresenceReducer(limits=LIMITS)
        self.assertTrue(s.begin(b, watermark=w, replay_through=w + 1, page_count=1, now=w).accepted)
        s.acknowledge(b, now=w)
        s.snapshot_page(b, page=0, page_count=1, watermark=w, now=w)
        self.assertTrue(s.replay_event(b, seq=w + 1, now=w).accepted)
        self.assertTrue(s.replay_complete(b, through=w + 1, now=w).accepted)
        self.assertTrue(s.finalize(b, now=w).accepted)
        self.assertEqual(s.readiness().as_of, w)

    def test_capacity_policy_is_required_and_has_no_production_defaults(self):
        s = sp.SessionPresenceReducer()
        result = s.begin(binding(), watermark=10, replay_through=10, page_count=1, now=NOW)
        self.assertEqual((result.accepted, result.reason, s.context), (False, "capacity_policy_required", None))
        for bad in (0, -1, True, 1.0, float("inf")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                StateLimits(bad, 1, 1, 1)

    def test_replay_span_and_pages_reject_limit_plus_one_without_installing(self):
        limits = StateLimits(2, 2, 2, 2)
        for through, pages, reason in ((13, 1, "replay_span_limit"), (10, 3, "snapshot_page_limit"),
                                       (sp.MAX_SEQUENCE, 1, "replay_span_limit")):
            with self.subTest(through=through, pages=pages):
                s = SessionPresenceReducer(limits=limits)
                result = s.begin(binding(), watermark=10, replay_through=through, page_count=pages, now=NOW)
                self.assertEqual((result.accepted, result.reason, s.context), (False, reason, None))

    def test_exact_page_and_replay_limits_and_duplicate_pages_are_supported(self):
        s, b = self.opened(through=12, pages=2, limits=StateLimits(2, 2, 2, 2))
        for page in (0, 1):
            s.snapshot_page(b, page=page, page_count=2, watermark=10, now=NOW)
        self.assertFalse(s.snapshot_page(b, page=1, page_count=2, watermark=10, now=NOW).changed)
        for seq in (11, 12):
            s.replay_event(b, seq=seq, now=NOW)
        self.assertTrue(s.replay_complete(b, through=12, now=NOW).accepted)
        self.assertTrue(s.finalize(b, now=NOW).accepted)

    def test_finalize_does_not_materialize_range(self):
        from unittest.mock import patch
        s, b = ready_reducer()
        with patch.object(sp, "range", side_effect=AssertionError("range must not be materialized"), create=True):
            self.assertTrue(s.finalize(b, now=NOW).accepted)

    def test_live_history_limit_latches_reset_and_duplicate_uses_no_capacity(self):
        s, b = self.opened(through=10, limits=StateLimits(2, 1, 2, 2))
        s.snapshot_page(b, page=0, page_count=1, watermark=10, now=NOW)
        s.replay_complete(b, through=10, now=NOW)
        s.finalize(b, now=NOW)
        for seq in (11, 12):
            self.assertTrue(s.live_event(b, seq=seq, now=NOW).accepted)
        self.assertFalse(s.live_event(b, seq=12, now=NOW).changed)
        result = s.live_event(b, seq=13, now=NOW)
        self.assertEqual((result.accepted, result.reason, s.phase), (False, "live_history_limit", "reset-required"))
        self.assertEqual(s.live_sequences, frozenset({11, 12}))
        self.assertFalse(s.finalize(b, now=NOW).accepted)

    def test_shared_actor_scope_history_limit_preserves_prior_revocation(self):
        s = SessionPresenceReducer(limits=StateLimits(2, 1, 2, 2))
        a = binding()
        self.assertTrue(s.begin(a, watermark=10, replay_through=10, page_count=1, now=NOW).accepted)
        s.revoke(actor_id=a.actor_id, scope_id=a.scope_id, auth_epoch=1)
        other = binding(actor="bob")
        self.assertTrue(s.begin(other, watermark=10, replay_through=10, page_count=1, now=NOW).accepted)
        result = s.begin(binding(actor="carol"), watermark=10, replay_through=10, page_count=1, now=NOW)
        self.assertEqual((result.accepted, result.reason), (False, "context_history_limit"))
        self.assertEqual(s._revoked_epoch[(a.actor_id, a.scope_id)], 1)
        self.assertFalse(s.begin(replace(a, subscription_generation=2), watermark=10, replay_through=10,
                                 page_count=1, now=NOW).accepted)
        self.assertEqual(len(s._context_keys), 2)

    def test_revocation_capacity_exhaustion_is_permanent_not_silent_eviction(self):
        s = SessionPresenceReducer(limits=StateLimits(2, 1, 2, 1))
        s.revoke(actor_id="alice", scope_id="task", auth_epoch=1)
        result = s.revoke(actor_id="bob", scope_id="task", auth_epoch=1)
        self.assertEqual((result.accepted, result.reason, s.phase),
                         (False, "revocation_history_limit", "reset-required"))
        self.assertEqual(s._revoked_epoch, {("alice", "task"): 1})
        self.assertEqual(s.begin(binding(actor="bob", auth=2), watermark=10, replay_through=10,
                                 page_count=1, now=NOW).reason, "history_exhausted")

    def test_at_capacity_current_context_revocation_still_clears_private_values(self):
        s, b = self.opened(through=10, limits=StateLimits(2, 1, 2, 1))
        s.record_presence(b, count=1, as_of=NOW, now=NOW)
        self.assertTrue(s.revoke(actor_id=b.actor_id, scope_id=b.scope_id, auth_epoch=1).accepted)
        self.assertEqual((s.phase, s.presence.state), ("forbidden", "unknown"))


if __name__ == "__main__":
    unittest.main()

