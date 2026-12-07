"""C3 synthetic adapters only. No actual DB, HTTP, systemd, filesystem switch or model."""

from collections import Counter
from dataclasses import replace
from datetime import timedelta
import unittest
from unittest.mock import patch

from scripts import home_release_transaction as tx
from scripts.home_release_policy import DIRECT_ENTRYPOINT
from test_home_release_policy import NOW, fixtures, release, source_files


class Clock:
    def __init__(self):
        self.value = 0.0
        self.cancelled = False

    def monotonic(self):
        return self.value

    def wall(self):
        return NOW + timedelta(seconds=self.value)


def scenario():
    files, approved, runtime, schema = fixtures()
    old = tx.Loaded(tx.UNIT, "/fixture/releases/current", "1" * 64, "e" * 40, "loaded")
    new = tx.Loaded(tx.UNIT, "/fixture/releases/current", "2" * 64, "a" * 40, "loaded")
    baseline = tx.Native(tx.Entry("/fixture/releases/old", "old-current", "baseline"),
                         tx.Entry("3" * 64, "old-dropin", "baseline"), old,
                         "old-invocation", "baseline", "e" * 40, "device:inode")
    scope = tx.Scope("fixture-install", "f" * 40, "device:inode", "/fixture/releases/current",
                     "/fixture/user/linlang-vision.service.d/20-release.conf",
                     "/fixture/releases/candidate", "4" * 64, new, baseline,
                     DIRECT_ENTRYPOINT, 20.0, 20.0)
    verified = release(files)
    window = tx.Window("grant-one", "6" * 64, tx.scope_fingerprint(scope), verified.selection,
                       "fixture-snapshot", "backup-one", "5" * 64,
                       NOW + timedelta(seconds=600), True)
    backup = tx.BackupAssociation("fixture-snapshot", "backup-one", "5" * 64, True, True)
    evidence = tx.Evidence(runtime, schema, backup, baseline)
    return verified, approved, scope, window, evidence


class FakePorts:
    """Explicit simulated authority. Echoing a witness is NOT a real grant verifier."""
    def __init__(self, clock, verified, scope, evidence):
        self.clock, self.verified, self.scope, self.evidence = clock, verified, scope, evidence
        self.native = scope.baseline
        self.calls, self.records = [], []
        self.counts, self.hooks = Counter(), {}
        self.locked, self.unfinished = False, False
        self.used_grants = set()
        self.counter = 0
        self.candidate_ready = True
        self.bad_health = None

    def hook(self, stage, moment, action, occurrence=1):
        self.hooks[(stage, moment, occurrence)] = action

    def step(self, call, action):
        self.calls.append(call)
        self.counts[call.stage] += 1
        n = self.counts[call.stage]
        before = self.hooks.get((call.stage, "before", n))
        after = self.hooks.get((call.stage, "after", n))
        if before:
            before()
        mutators = {"set_current", "set_dropin", "restore_current", "restore_dropin",
                    "reload", "restart", "rollback.reload", "rollback.restart"}
        if call.stage in mutators and call.expected_native != self.native:
            raise RuntimeError("synthetic compare-before-write refusal")
        result = action()
        if after:
            after()
        return result

    def observe(self, scope, call):
        return self.step(call, lambda: replace(self.evidence, native=self.native))

    def authorize(self, scope, call, window, evidence):
        return self.step(call, lambda: tx.WindowWitness(window.grant_id, window.approval_digest,
                          window.scope_digest, window.evidence_id, window.backup_proof_digest))

    def acquire(self, scope, call):
        def action():
            if self.locked:
                raise tx.Busy()
            self.locked = True
            return tx.Lease(scope.installation_id, scope.lock_identity, "lease-one")
        return self.step(call, action)

    def release(self, scope, call, lease):
        return self.step(call, lambda: setattr(self, "locked", False))

    def pending(self, scope, call):
        return self.step(call, lambda: self.unfinished)

    def revalidate(self, scope, call, verified):
        return self.step(call, lambda: self.verified)

    def consume(self, scope, call, window):
        def action():
            if window.grant_id in self.used_grants:
                raise RuntimeError("synthetic replay; do not leak exception text")
            self.used_grants.add(window.grant_id)
        return self.step(call, action)

    def record(self, scope, call, event):
        def action():
            self.records.append(event)
            self.unfinished = event.phase not in {"committed", "rolled_back"}
        return self.step(call, action)

    def inspect(self, scope, call):
        return self.step(call, lambda: self.native)

    def entry(self, resource, value, call):
        self.counter += 1
        entry = tx.Entry(value, f"{resource}-{self.counter}", call.transaction_id)
        self.native = replace(self.native, **{resource: entry})

    def set_current(self, scope, call):
        return self.step(call, lambda: self.entry("current", scope.candidate_target, call))

    def set_dropin(self, scope, call):
        return self.step(call, lambda: self.entry("dropin", scope.candidate_dropin_digest, call))

    def restore_current(self, scope, call):
        return self.step(call, lambda: self.entry("current", scope.baseline.current.value, call))

    def restore_dropin(self, scope, call):
        return self.step(call, lambda: self.entry("dropin", scope.baseline.dropin.value, call))

    def reload(self, scope, call):
        def action():
            loaded = (scope.candidate_loaded if self.native.dropin.value == scope.candidate_dropin_digest
                      else scope.baseline.loaded)
            self.native = replace(self.native, loaded=loaded)
        return self.step(call, action)

    def restart(self, scope, call):
        def action():
            self.counter += 1
            self.native = replace(self.native, invocation_id=f"invocation-{self.counter}",
                                  invocation_owner=call.transaction_id,
                                  running_sha=self.native.loaded.release_sha)
        return self.step(call, action)

    def health(self, scope, call, expected_sha, invocation):
        def action():
            result = tx.Health(tx.UNIT, self.native.invocation_id, self.native.running_sha,
                               "ready", "ready", "ready")
            if self.native.running_sha == scope.candidate_loaded.release_sha:
                if not self.candidate_ready:
                    result = replace(result, face="loading")
                if self.bad_health:
                    result = replace(result, **self.bad_health)
            return result
        return self.step(call, action)

    def wait(self, scope, call):
        return self.step(call, lambda: setattr(self.clock, "value", self.clock.value + 2.0))

    def foreign(self, resource="current"):
        if resource in {"current", "dropin"}:
            value = getattr(self.native, resource).value
            self.native = replace(self.native, **{resource: tx.Entry(value, "foreign-entry", "foreign")})
        else:
            self.native = replace(self.native, invocation_id="foreign-process", invocation_owner="foreign")


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.verified, self.approval, self.scope, self.window, evidence = scenario()
        self.clock = Clock()
        self.ports = FakePorts(self.clock, self.verified, self.scope, evidence)

    def run_tx(self, **changes):
        args = dict(verified=self.verified, approval=self.approval, scope=self.scope, window=self.window,
                    ports=self.ports, utc_now=self.clock.wall, monotonic=self.clock.monotonic,
                    cancelled=lambda: self.clock.cancelled)
        args.update(changes)
        return tx.run_transaction(**args)

    def assert_no_activation(self):
        forbidden = {"set_current", "set_dropin", "reload", "restart", "restore_current",
                     "restore_dropin", "rollback.reload", "rollback.restart"}
        self.assertFalse(forbidden.intersection(c.stage for c in self.ports.calls))

    def test_normal_order_one_start_exact_health_and_commit(self):
        out = self.run_tx()
        self.assertEqual(out.status, "committed", out)
        self.assertTrue(out.committed)
        self.assertFalse(out.requires_operator)
        self.assertIsNone(out.primary)
        names = [c.stage for c in self.ports.calls]
        ordered = ["acquire", "pending", "baseline.health", "revalidate", "consume", "set_current",
                   "set_dropin", "reload", "restart", "health", "journal.committed", "release"]
        self.assertEqual([names.index(n) for n in ordered], sorted(names.index(n) for n in ordered))
        self.assertEqual(self.ports.counts["restart"], 1)
        self.assertFalse(self.ports.locked)
        active = [c.deadline for c in self.ports.calls if c.stage in {"set_current", "set_dropin", "reload", "restart", "health"}]
        self.assertEqual(active, [120.0] * 5)

    def test_missing_expired_wrong_window_and_unverified_witness_never_activate(self):
        cases = [None, replace(self.window, start_by=NOW),
                 replace(self.window, selection=replace(self.window.selection, artifact_id=999)),
                 replace(self.window, scope_digest="0" * 64), replace(self.window, owned_recovery=False)]
        for window in cases:
            with self.subTest(window=window), patch.object(self.ports, "authorize", wraps=self.ports.authorize):
                self.ports.calls.clear()
                out = self.run_tx(window=window)
                self.assertFalse(out.committed)
                self.assert_no_activation()
        with patch.object(self.ports, "authorize", return_value=None):
            out = self.run_tx()
            self.assertEqual(out.primary.code, "external_window_unverified")
            self.assert_no_activation()

    def test_unknown_schema_live_wal_claim_and_missing_backup_require_maintenance(self):
        original = self.ports.evidence
        cases = [replace(original, schema=None),
                 replace(original, schema=replace(original.schema, reader="unverified-live-WAL")),
                 replace(original, backup=None),
                 replace(original, backup=replace(original.backup, nonempty_restore=False)),
                 replace(original, backup=replace(original.backup, proof_digest="0" * 64))]
        for evidence in cases:
            with self.subTest(evidence=evidence):
                self.ports.evidence = evidence
                out = self.run_tx()
                self.assertEqual(out.status, "maintenance_required")
                self.assert_no_activation()
        self.ports.evidence = original

    def test_0003_to_0004_and_dependency_change_do_not_start_or_migrate(self):
        for files in [source_files(4), {**dict(self.verified.files), "requirements.txt": b"changed"}]:
            with self.subTest(files=len(files)):
                changed = replace(self.verified, files=tuple(sorted(files.items())))
                window = replace(self.window, selection=changed.selection)
                out = self.run_tx(verified=changed, window=window)
                self.assertEqual(out.status, "maintenance_required")
                self.assertIn(out.primary.code, {"migration_window_required", "dependency_changed"})
                self.assert_no_activation()

    def test_same_lock_conflict_has_no_activation_or_recovery_writes(self):
        self.ports.locked = True
        out = self.run_tx()
        self.assertEqual(out.status, "busy")
        self.assert_no_activation()
        self.assertEqual(self.ports.counts["release"], 0)

    def test_lock_late_success_is_released_even_when_rejected(self):
        self.ports.hook("acquire", "after", lambda: setattr(self.clock, "value", 21.0))
        out = self.run_tx()
        self.assertEqual(out.primary.code, "deadline_exceeded")
        self.assertFalse(self.ports.locked)
        self.assertEqual(self.ports.counts["release"], 1)
        self.assert_no_activation()

    def test_locked_recheck_rejects_baseline_change_and_pending_journal(self):
        self.ports.hook("acquire", "after", self.ports.foreign)
        out = self.run_tx()
        self.assertEqual(out.primary.code, "baseline_changed")
        self.assert_no_activation()
        self.assertFalse(self.ports.locked)

    def test_unfinished_journal_is_never_automatically_resumed(self):
        self.ports.unfinished = True
        out = self.run_tx()
        self.assertEqual(out.status, "needs_operator")
        self.assertEqual(out.primary.code, "unfinished_transaction")
        self.assert_no_activation()

    def test_legacy_unknown_startup_and_unknown_scope_reject(self):
        invalid = replace(self.scope, baseline_entrypoint_contract="unknown")
        out = self.run_tx(scope=invalid)
        self.assertEqual(out.primary.code, "loaded_contract_unknown")
        self.assert_no_activation()
        self.assertFalse(self.run_tx(scope=None).committed)
        self.assert_no_activation()

    def test_freshness_and_window_are_rechecked_after_preparation(self):
        self.ports.hook("revalidate", "after", lambda: setattr(self.clock, "value", 2.0))
        out = self.run_tx(window=replace(self.window, start_by=NOW + timedelta(seconds=1)))
        self.assertEqual(out.primary.code, "window_expired")
        self.assert_no_activation()

    def test_candidate_revalidation_mismatch_cannot_activate(self):
        self.ports.verified = replace(self.verified, payload_sha256="0" * 64)
        out = self.run_tx()
        self.assertEqual(out.primary.code, "candidate_revalidation_mismatch")
        self.assert_no_activation()

    def test_baseline_service_ready_requires_exact_sha_and_models(self):
        def wrong(scope, call, expected, invocation):
            return tx.Health(tx.UNIT, invocation, "b" * 40, "ready", "ready", "ready")
        with patch.object(self.ports, "health", side_effect=wrong):
            out = self.run_tx()
        self.assertEqual(out.primary.code, "baseline_not_ready")
        self.assert_no_activation()

    def test_failure_before_first_mutation_never_issues_restoration(self):
        self.ports.hook("journal.set_current_intent", "before", lambda: (_ for _ in ()).throw(RuntimeError("synthetic")))
        out = self.run_tx()
        self.assertFalse(out.committed)
        self.assert_no_activation()

    def test_partial_current_write_restores_only_its_own_resource(self):
        self.ports.hook("set_current", "after", lambda: (_ for _ in ()).throw(RuntimeError("secret must not leak")))
        out = self.run_tx()
        self.assertEqual(out.status, "failed_rolled_back", out)
        self.assertEqual(out.primary.stage, "set_current")
        self.assertEqual(self.ports.counts["restore_current"], 1)
        self.assertEqual(self.ports.counts["restore_dropin"], 0)
        self.assertEqual(self.ports.counts["restart"], 0)
        self.assertEqual(self.ports.native.current.value, self.scope.baseline.current.value)
        self.assertNotEqual(self.ports.native.current.identity, self.scope.baseline.current.identity)
        self.assertNotIn("secret", repr(out))

    def test_loaded_mismatch_keeps_old_process_and_never_restarts_candidate(self):
        self.ports.hook("reload", "after", lambda: setattr(self.ports, "native", replace(self.ports.native, loaded=self.scope.baseline.loaded)))
        out = self.run_tx()
        self.assertEqual(out.primary.code, "loaded_configuration_mismatch")
        self.assertTrue(out.rollback_verified)
        self.assertEqual(self.ports.counts["restart"], 0)
        self.assertEqual(self.ports.counts["rollback.restart"], 0)

    def test_restart_failure_after_effect_recovers_known_process(self):
        self.ports.hook("restart", "after", lambda: (_ for _ in ()).throw(RuntimeError("synthetic")))
        out = self.run_tx()
        self.assertEqual(out.status, "failed_rolled_back", out)
        self.assertEqual(out.primary.stage, "restart")
        self.assertEqual(self.ports.counts["restart"], 1)
        self.assertEqual(self.ports.counts["rollback.restart"], 1)
        self.assertEqual(self.ports.native.running_sha, self.scope.baseline.running_sha)

    def test_wrong_candidate_health_and_nonready_models_timeout_then_rollback(self):
        for bad in [{"release_sha": "b" * 40}, {"invocation_id": "wrong"}, {"face": "loading"}, {"object": "error"}]:
            with self.subTest(bad=bad):
                self.setUp()
                self.ports.bad_health = bad
                out = self.run_tx()
                self.assertEqual(out.status, "failed_rolled_back", out)
                self.assertEqual(out.primary.code, "deadline_exceeded")
                self.assertFalse(out.committed)
                self.assertTrue(out.rollback_verified)
                self.assertLessEqual(self.ports.counts["health"], tx.MAX_POLLS * 2)

    def test_ready_exactly_at_120_seconds_is_not_success(self):
        self.ports.hook("health", "after", lambda: setattr(self.clock, "value", 120.0))
        out = self.run_tx()
        self.assertEqual(out.primary.code, "deadline_exceeded")
        self.assertTrue(out.rollback_verified)
        self.assertFalse(out.committed)

    def test_cancel_before_mutation_and_after_partial_write(self):
        self.clock.cancelled = True
        out = self.run_tx()
        self.assertEqual(out.status, "cancelled")
        self.assert_no_activation()
        self.setUp()
        self.ports.hook("set_current", "after", lambda: setattr(self.clock, "cancelled", True))
        out = self.run_tx()
        self.assertEqual(out.status, "cancelled_rolled_back", out)
        self.assertTrue(out.rollback_verified)
        self.assertEqual(self.ports.counts["restore_current"], 1)

    def test_external_takeover_blocks_all_restore_and_unknown_process_restart(self):
        for resource in ["current", "dropin", "process"]:
            with self.subTest(resource=resource):
                self.setUp()
                self.ports.hook("health", "after", lambda resource=resource: self.ports.foreign(resource))
                out = self.run_tx()
                self.assertEqual(out.status, "ownership_lost", out)
                self.assertFalse(out.rollback_verified)
                self.assertEqual(self.ports.counts["restore_current"], 0)
                self.assertEqual(self.ports.counts["restore_dropin"], 0)
                self.assertEqual(self.ports.counts["rollback.restart"], 0)

    def test_rollback_failure_retains_primary_and_secondary(self):
        self.ports.hook("restart", "before", lambda: (_ for _ in ()).throw(RuntimeError("primary secret")))
        self.ports.hook("restore_dropin", "before", lambda: (_ for _ in ()).throw(RuntimeError("secondary secret")))
        out = self.run_tx()
        self.assertEqual(out.status, "needs_operator")
        self.assertEqual(out.primary.stage, "restart")
        self.assertEqual([f.stage for f in out.failures], ["restart", "restore_dropin"])
        self.assertNotIn("secret", repr(out))

    def test_commit_acknowledgement_uncertainty_never_blindly_rolls_back(self):
        self.ports.hook("journal.committed", "after", lambda: (_ for _ in ()).throw(RuntimeError("lost ack")))
        out = self.run_tx()
        self.assertEqual(out.status, "needs_operator")
        self.assertTrue(out.commit_uncertain)
        self.assertFalse(out.committed)
        self.assertEqual(self.ports.counts["restore_current"], 0)
        self.assertEqual(self.ports.counts["restore_dropin"], 0)

    def test_release_failure_keeps_commit_fact_and_requires_operator(self):
        self.ports.hook("release", "after", lambda: (_ for _ in ()).throw(RuntimeError("release ack")))
        out = self.run_tx()
        self.assertEqual(out.status, "needs_operator")
        self.assertTrue(out.committed)
        self.assertEqual(out.primary.stage, "release")
        self.assertEqual(self.ports.counts["restore_current"], 0)

    def test_consumed_window_is_not_replayed(self):
        self.ports.used_grants.add(self.window.grant_id)
        out = self.run_tx()
        self.assertEqual(out.status, "needs_operator")
        self.assertEqual(out.primary.stage, "consume")
        self.assert_no_activation()

    def test_stalled_clock_does_not_create_infinite_polling(self):
        self.ports.candidate_ready = False
        with patch.object(self.ports, "wait", return_value=None):
            out = self.run_tx()
        self.assertEqual(out.primary.code, "clock_not_advanced")
        self.assertTrue(out.rollback_verified)
        self.assertEqual(self.ports.counts["health"], 2)

    def test_read_error_after_mutation_does_not_overwrite_unproven_state(self):
        self.ports.hook("set_current", "after", lambda: setattr(self.ports, "native", None))
        out = self.run_tx()
        self.assertEqual(out.status, "ownership_lost")
        self.assertEqual(self.ports.counts["restore_current"], 0)
        self.assertEqual(self.ports.counts["restore_dropin"], 0)

    def test_takeover_between_intent_and_first_write_is_not_overwritten(self):
        self.ports.hook("journal.set_current_intent", "after", self.ports.foreign)
        out = self.run_tx()
        self.assertEqual(out.status, "ownership_lost")
        self.assertEqual(self.ports.counts["set_current"], 0)
        self.assertEqual(self.ports.counts["restore_current"], 0)
        self.assertEqual(self.ports.native.current.owner, "foreign")

    def test_takeover_between_restart_intent_and_restart_never_kills_foreign_process(self):
        self.ports.hook("journal.restart_intent", "after", lambda: self.ports.foreign("process"))
        out = self.run_tx()
        self.assertEqual(out.status, "ownership_lost")
        self.assertEqual(self.ports.counts["restart"], 0)
        self.assertEqual(self.ports.counts["rollback.restart"], 0)
        self.assertEqual(self.ports.counts["restore_current"], 0)

    def test_previously_seen_native_states_cannot_be_reintroduced_as_our_current_epoch(self):
        baseline = self.scope.baseline
        changes = [lambda: setattr(self.ports, "native", replace(self.ports.native, current=baseline.current)),
                   lambda: setattr(self.ports, "native", replace(self.ports.native, loaded=baseline.loaded)),
                   lambda: setattr(self.ports, "native", replace(self.ports.native,
                       invocation_id=baseline.invocation_id, invocation_owner=baseline.invocation_owner,
                       running_sha=baseline.running_sha))]
        for change in changes:
            with self.subTest(change=change):
                self.setUp()
                self.ports.hook("health", "after", change)
                out = self.run_tx()
                self.assertEqual(out.status, "ownership_lost", out)
                self.assertFalse(out.committed)
                self.assertEqual(self.ports.counts["restore_current"], 0)
                self.assertEqual(self.ports.counts["rollback.restart"], 0)

    def test_adapter_compare_before_mutation_receives_exact_expected_snapshot(self):
        self.ports.hook("set_current", "before", self.ports.foreign)
        out = self.run_tx()
        self.assertEqual(out.primary.stage, "set_current")
        self.assertEqual(out.status, "ownership_lost")
        self.assertEqual(self.ports.native.current.owner, "foreign")
        self.assertEqual(self.ports.counts["restore_current"], 0)

    def test_dropin_failure_before_or_after_effect_restores_only_actual_owned_entries(self):
        for moment, restored in [("before", 0), ("after", 1)]:
            with self.subTest(moment=moment):
                self.setUp()
                self.ports.hook("set_dropin", moment, lambda: (_ for _ in ()).throw(RuntimeError("synthetic")))
                out = self.run_tx()
                self.assertEqual(out.status, "failed_rolled_back", out)
                self.assertEqual(self.ports.counts["restore_current"], 1)
                self.assertEqual(self.ports.counts["restore_dropin"], restored)
                self.assertEqual(self.ports.counts["restart"], 0)
                self.assertEqual(self.ports.counts["rollback.restart"], 0)

    def test_late_commit_ack_keeps_known_commit_fact_without_claiming_timely_success(self):
        self.ports.hook("journal.committed", "after", lambda: setattr(self.clock, "value", 120.0))
        out = self.run_tx()
        self.assertEqual(out.status, "needs_operator")
        self.assertTrue(out.committed)
        self.assertFalse(out.commit_uncertain)
        self.assertEqual(out.primary.code, "deadline_exceeded")
        self.assertEqual(self.ports.counts["restore_current"], 0)

    def test_unknown_load_state_is_not_a_loaded_configuration(self):
        bad = replace(self.scope, candidate_loaded=replace(self.scope.candidate_loaded, load_state="unknown"))
        window = replace(self.window, scope_digest=tx.scope_fingerprint(bad))
        out = self.run_tx(scope=bad, window=window)
        self.assertEqual(out.primary.code, "loaded_contract_invalid")
        self.assert_no_activation()

    def test_observed_takeover_cannot_regain_rollback_authority_from_old_owned_snapshot(self):
        for resource in ("current", "dropin", "process", "loaded", "lock"):
            with self.subTest(resource=resource):
                self.setUp()
                original = self.ports.inspect
                observed = []

                def inspect(scope, call):
                    if call.stage == "inspect" and self.ports.counts["health"] and not observed:
                        owned = self.ports.native
                        if resource == "loaded":
                            self.ports.native = replace(owned, loaded=replace(owned.loaded,
                                                       exec_identity="9" * 64))
                        elif resource == "lock":
                            self.ports.native = replace(owned, lock_identity="foreign-lock")
                        else:
                            self.ports.foreign(resource)
                        observed.append(self.ports.native)
                        try:
                            return original(scope, call)
                        finally:
                            # A foreign B was observed; old owned A is available to cleanup.
                            self.ports.native = owned
                    return original(scope, call)

                with patch.object(self.ports, "inspect", side_effect=inspect):
                    out = self.run_tx()
                self.assertEqual(len(observed), 1)
                self.assertEqual(self.ports.counts["restart"], 1)
                self.assertEqual(out.status, "ownership_lost", out)
                self.assertEqual(out.primary.stage, "ownership")
                self.assertFalse(out.rollback_verified)
                self.assertTrue(out.requires_operator)
                for stage in ("restore_current", "restore_dropin", "rollback.reload", "rollback.restart"):
                    self.assertEqual(self.ports.counts[stage], 0, stage)
                self.assertEqual(self.ports.counts["release"], 1)
                self.assertFalse(self.ports.locked)

    def test_takeover_seen_during_cleanup_keeps_primary_and_stops_restore(self):
        def fail():
            raise RuntimeError("synthetic after-effect failure")

        self.ports.hook("set_dropin", "after", fail)
        original = self.ports.inspect
        observed = []

        def inspect(scope, call):
            if call.stage == "rollback.inspect" and not observed:
                owned = self.ports.native
                self.ports.foreign()
                observed.append(self.ports.native)
                try:
                    return original(scope, call)
                finally:
                    self.ports.native = owned
            return original(scope, call)

        controller = tx._Transaction(self.verified, self.approval, self.scope, self.window,
                                     self.ports, self.clock.wall, self.clock.monotonic,
                                     lambda: self.clock.cancelled)
        with patch.object(self.ports, "inspect", side_effect=inspect):
            out = controller.run()
        self.assertEqual(out.status, "ownership_lost", out)
        self.assertEqual(out.primary.stage, "set_dropin")
        self.assertEqual([(f.stage, f.code) for f in out.failures],
                         [("set_dropin", "adapter_failed"), ("ownership", "control_taken_over")])
        self.assertFalse(out.rollback_verified)
        for stage in ("restore_current", "restore_dropin", "rollback.reload", "rollback.restart"):
            self.assertEqual(self.ports.counts[stage], 0, stage)
        self.assertEqual(self.ports.counts["release"], 1)

        # Even after cleanup exits, old A cannot clear the observed takeover latch.
        count = len(self.ports.calls)
        with self.assertRaises(tx._Abort) as rejected:
            controller.recognize(self.ports.native)
        self.assertEqual(rejected.exception.status, "ownership_lost")
        with self.assertRaises(tx._Abort):
            controller.rollback()
        self.assertEqual(len(self.ports.calls), count)

    def _same_source_baseline(self):
        sha = self.verified.selection.source_sha
        baseline = replace(self.scope.baseline,
                           loaded=replace(self.scope.baseline.loaded, release_sha=sha), running_sha=sha)
        self.scope = replace(self.scope, baseline=baseline)
        self.approval = replace(self.approval, runtime_source_sha=sha)
        self.window = replace(self.window, scope_digest=tx.scope_fingerprint(self.scope))
        self.ports.scope, self.ports.native = self.scope, baseline
        self.ports.evidence = replace(self.ports.evidence, native=baseline,
                                     runtime=replace(self.ports.evidence.runtime, source_sha=sha))
        decision = tx.assess_release(self.verified, approval=self.approval,
                                    runtime=self.ports.evidence.runtime,
                                    schema=self.ports.evidence.schema, now=NOW)
        self.assertTrue(decision.compatible, decision)
        self.assertFalse(decision.activation_authorized)
        self.assertNotEqual(self.scope.candidate_loaded.exec_identity, baseline.loaded.exec_identity)
        self.assertNotEqual(self.scope.candidate_dropin_digest, baseline.dropin.value)

    def test_same_sha_restart_after_effect_restores_baseline_start_context(self):
        self._same_source_baseline()
        candidate = []
        restored = []

        def fail_after_restart():
            candidate.append(self.ports.native)
            raise RuntimeError("synthetic after-effect failure")

        self.ports.hook("restart", "after", fail_after_restart)
        self.ports.hook("rollback.restart", "after", lambda: restored.append(self.ports.native))
        out = self.run_tx()
        self.assertEqual(out.primary.stage, "restart")
        self.assertEqual(out.status, "failed_rolled_back", out)
        self.assertTrue(out.rollback_verified)
        self.assertEqual(self.ports.counts["restart"], 1)
        self.assertEqual(self.ports.counts["rollback.restart"], 1)
        self.assertEqual(restored[0].loaded, self.scope.baseline.loaded)
        self.assertNotEqual(restored[0].invocation_id, candidate[0].invocation_id)
        self.assertNotEqual(restored[0].invocation_id, self.scope.baseline.invocation_id)
        self.assertEqual(restored[0].invocation_owner, candidate[0].invocation_owner)
        self.assertEqual(self.ports.counts["release"], 1)

    def test_same_sha_restart_before_effect_does_not_restart_unchanged_baseline(self):
        self._same_source_baseline()

        def fail_before_restart():
            raise RuntimeError("synthetic before-effect failure")

        self.ports.hook("restart", "before", fail_before_restart)
        out = self.run_tx()
        self.assertEqual(out.primary.stage, "restart")
        self.assertEqual(out.status, "failed_rolled_back", out)
        self.assertTrue(out.rollback_verified)
        self.assertEqual(self.ports.counts["restart"], 1)
        self.assertEqual(self.ports.counts["rollback.restart"], 0)
        self.assertEqual(self.ports.native.loaded, self.scope.baseline.loaded)
        self.assertEqual(self.ports.native.invocation_id, self.scope.baseline.invocation_id)
        self.assertEqual(self.ports.native.invocation_owner, self.scope.baseline.invocation_owner)
        self.assertEqual(self.ports.counts["release"], 1)

    def test_same_sha_rollback_restart_without_new_invocation_is_not_verified(self):
        self._same_source_baseline()
        original = self.ports.restart

        def restart(scope, call):
            if call.stage == "rollback.restart":
                return self.ports.step(call, lambda: None)
            return original(scope, call)

        def fail_after_restart():
            raise RuntimeError("synthetic after-effect failure")

        self.ports.hook("restart", "after", fail_after_restart)
        with patch.object(self.ports, "restart", side_effect=restart):
            out = self.run_tx()
        self.assertEqual(out.status, "needs_operator", out)
        self.assertFalse(out.rollback_verified)
        self.assertEqual(out.primary.stage, "restart")
        self.assertEqual((out.failures[-1].stage, out.failures[-1].code),
                         ("rollback.restart", "old_restart_not_verified"))
        self.assertEqual(self.ports.counts["rollback.restart"], 1)
        self.assertEqual(self.ports.counts["release"], 1)

    def test_no_ambient_filesystem_database_or_native_execution(self):
        with patch("builtins.open", side_effect=AssertionError("no ambient file read")):
            out = self.run_tx()
        self.assertTrue(out.committed, out)


if __name__ == "__main__":
    unittest.main()
