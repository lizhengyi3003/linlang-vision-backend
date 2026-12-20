"""NP5 synthetic API/ZIP/clock and private temporary state only; no network."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import threading
import unittest

from scripts import home_release_discovery as d
from scripts import home_release_io as hio
from scripts import verify_release as vr
from test_verify_release import NOW, SHA, WORKFLOW_BLOB, classification_evidence


class Clock:
    def __init__(self):
        self.tick = 10.0
        self.wall = NOW
        self.cancel = False


class FixtureStore:
    """Synthetic atomic provider with retained private-file event evidence.

    This harness is not an installed/durable/secure discovery store provider.
    """

    def __init__(self, root, config):
        self.root, self.config = Path(root), config
        self.active, self.used = None, set()
        self.events, self.lock = [], threading.Lock()
        self.check_hook = self.finish_hook = None
        self.lost = False

    def event(self, value):
        self.events.append(value)
        with (self.root / f"event-{len(self.events):04}.json").open("x", encoding="utf-8") as f:
            json.dump(value, f, sort_keys=True)

    def claim(self, scope, config, request):
        with self.lock:
            if self.active is not None:
                raise d.DiscoveryError("busy")
            if config != self.config or self.lost:
                raise d.DiscoveryError("store_hold")
            if request in self.used:
                raise d.DiscoveryError("replay")
            self.used.add(request)
            self.active = d.DiscoveryClaim(scope, config, request, "1" * 64)
            self.event(["claim", scope, config, request])
            return self.active

    def check(self, claim):
        if self.check_hook:
            self.check_hook()
        return not self.lost and claim == self.active

    def finish(self, claim, outcome):
        with self.lock:
            if self.finish_hook:
                self.finish_hook()
            if self.lost or claim != self.active:
                return False
            self.event(["finish", outcome])
            self.active = None
            return True


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="np5-fixture-")
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.e = classification_evidence()
        self.bindings = d.DiscoveryBindings(
            vr.REPOSITORY, vr.REPOSITORY_ID, vr.WORKFLOW_ID, vr.WORKFLOW_PATH,
            "refs/heads/main", WORKFLOW_BLOB, "c" * 64, frozenset({"lizhengyi3003"}),
            NOW - timedelta(minutes=10), NOW + timedelta(hours=1), 3600, 100)
        self.request = d.SourceRequest(SHA, 42, 2, "d" * 64)
        self.store = FixtureStore(self.tmp.name, d.configuration_key(self.bindings))
        self.sessions = []
        self.addCleanup(self.close_sessions)

    def close_sessions(self):
        for session in self.sessions:
            try:
                session.close()
            except d.DiscoveryError:
                pass

    def session(self, **kwargs):
        options = dict(store=self.store, read_json=self.e.read_json,
                       read_artifact=self.e.read_artifact,
                       monotonic=lambda: self.clock.tick, now=lambda: self.clock.wall,
                       cancelled=lambda: self.clock.cancel, total_timeout=60)
        options.update(kwargs)
        s = d.DiscoverySession(options.pop("bindings", self.bindings),
                               options.pop("request", self.request), **options)
        self.sessions.append(s)
        return s

    def reject(self, code, callback):
        with self.assertRaises(d.DiscoveryError) as caught:
            callback()
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code)
        return caught.exception

    def run_value(self, **updates):
        for key in ("/actions/runs/42", "/actions/runs/42/attempts/2"):
            self.e.api[key].update(updates)

    def test_discovery_metadata_is_typed_and_never_downloads(self):
        result = self.session().discover()
        self.assertIs(type(result), d.DiscoveredRelease)
        self.assertEqual(result.selection, self.e.selected)
        self.assertNotIsInstance(result, d.PreparedRelease)
        self.assertFalse(hasattr(result, "verified"))
        self.assertEqual(self.e.downloads, [])
        self.assertEqual(len(self.e.calls), 7)
        self.assertEqual(self.store.events[0][0], "claim")

    def test_prepare_reuses_strict_verifier_and_returns_exact_inert_35_files(self):
        s = self.session()
        result = s.prepare(s.discover())
        self.assertIs(type(result), d.PreparedRelease)
        self.assertIs(type(result.verified), vr.VerifiedRelease)
        self.assertEqual(result.verified.files, tuple(sorted(self.e.files.items())))
        self.assertEqual(len(result.verified.files), 35)
        self.assertFalse(result.activation_authorized)
        self.assertEqual(self.e.downloads, [77])
        self.assertEqual(self.store.events[-1], ["finish", "prepared"])
        files = list(Path(self.tmp.name).iterdir())
        self.assertEqual(len(files), 2)
        self.assertTrue(all(p.suffix == ".json" for p in files))

    def test_invalid_explicit_bindings_reject_before_io_or_claim(self):
        for updates in ({"repository": "foreign/repo"}, {"repository_id": True},
                        {"workflow_id": True}, {"workflow_path": "evil.yml"},
                        {"ref": "refs/heads/other"}, {"workflow_blob_sha": "x"},
                        {"configuration_id": ""}, {"manual_actors": {"lizhengyi3003"}},
                        {"max_artifacts": 101}, {"max_run_age_seconds": True},
                        {"expires_at": self.bindings.not_before}):
            with self.subTest(updates=updates):
                self.reject("invalid_bindings", lambda: self.session(bindings=replace(self.bindings, **updates)))
        self.assertEqual(self.e.calls, [])
        self.assertEqual(self.store.events, [])

    def test_bad_request_and_callbacks_and_budget_are_closed(self):
        for updates in ({"source_sha": "x"}, {"run_id": True}, {"attempt": 0},
                        {"request_id": "no-default-nonce"}):
            self.reject("invalid_request", lambda: self.session(request=replace(self.request, **updates)))
        self.reject("invalid_callbacks", lambda: self.session(read_json=None))
        self.reject("invalid_callbacks", lambda: self.session(store=None))
        for budget in (True, 0, 121, float("inf"), float("nan")):
            self.reject("invalid_budget", lambda: self.session(total_timeout=budget))
        self.assertEqual(self.e.calls, [])

    def test_configuration_time_window_is_not_implicit_approval(self):
        for wall in (self.bindings.not_before - timedelta(microseconds=1), self.bindings.expires_at):
            self.clock.wall = wall
            self.reject("configuration_expired", self.session)
        self.assertEqual(self.store.events, [])

    def test_wrong_installed_config_and_unknown_prior_claim_reject_zero_io(self):
        self.store.config = "0" * 64
        self.reject("store_hold", lambda: self.session().discover())
        self.store.config = d.configuration_key(self.bindings)
        self.store.active = "unknown-unresolved-previous-intent"
        self.reject("busy", lambda: self.session().discover())
        self.assertEqual(self.e.calls, [])
        self.assertEqual(self.e.downloads, [])

    def test_concurrent_discovery_has_one_scope_claim_and_no_second_io(self):
        barrier = threading.Barrier(2)
        def run(_):
            s = self.session()
            barrier.wait(timeout=5)
            try:
                return s.discover()
            except d.DiscoveryError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, range(2)))
        self.assertEqual(sum(type(x) is d.DiscoveredRelease for x in results), 1)
        self.assertEqual(results.count("busy"), 1)
        self.assertEqual(len(self.e.calls), 7)

    def test_offline_failure_cannot_replay_even_with_new_request_nonce(self):
        def offline(_path):
            raise OSError("secret URL/token must never leave callback")
        self.reject("api_failed", lambda: self.session(read_json=offline).discover())
        self.reject("replay", lambda: self.session(request=replace(
            self.request, request_id="e" * 64)).discover())
        self.assertEqual(self.e.calls, [])
        self.assertEqual(self.e.downloads, [])
        self.assertEqual(self.store.events[-1], ["finish", "failed"])

    def test_prepared_request_is_not_replayed_by_later_session(self):
        s = self.session()
        s.prepare(s.discover())
        self.reject("replay", lambda: self.session().discover())
        self.assertEqual(self.e.downloads, [77])

    def test_foreign_repo_and_head_repo_are_rejected(self):
        for field in ("repository", "head_repository"):
            with self.subTest(field=field):
                self.setUp_fresh_store()
                self.run_value(**{field: {"id": 1, "full_name": "foreign/repo"}})
                self.reject("repository_identity", lambda: self.session().discover())
                self.e = classification_evidence()

    def setUp_fresh_store(self):
        root = Path(self.tmp.name) / f"scope-{len(list(Path(self.tmp.name).iterdir()))}"
        root.mkdir()
        self.store = FixtureStore(root, d.configuration_key(self.bindings))

    def test_main_workflow_and_exact_run_identity_are_checked(self):
        scenarios = [
            ("/git/ref/heads/main", {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "b" * 40}}, "main_changed"),
            (f"/actions/workflows/{vr.WORKFLOW_ID}", {"id": vr.WORKFLOW_ID, "path": vr.WORKFLOW_PATH, "state": "disabled_manually"}, "workflow_identity"),
        ]
        for path, value, code in scenarios:
            self.setUp_fresh_store()
            saved = self.e.api[path]
            self.e.api[path] = value
            self.reject(code, lambda: self.session().discover())
            self.e.api[path] = saved
        for updates in ({"head_sha": "b" * 40}, {"id": True}, {"head_branch": "other"}, {"workflow_id": 3}):
            self.setUp_fresh_store()
            self.e = classification_evidence()
            self.run_value(**updates)
            self.reject("run_identity", lambda: self.session().discover())
        self.assertEqual(self.e.downloads, [])

    def test_incomplete_failed_or_pull_request_run_cannot_fallback(self):
        for updates, code in (({"status": "in_progress"}, "run_not_successful"),
                              ({"conclusion": "failure"}, "run_not_successful"),
                              ({"event": "pull_request"}, "run_event")):
            self.setUp_fresh_store()
            self.e = classification_evidence()
            self.run_value(**updates)
            self.reject(code, lambda: self.session().discover())
            self.assertEqual(self.e.downloads, [])

    def test_latest_attempt_missing_wrong_type_or_newer_is_not_reused(self):
        for attempt in (None, True, "2", 1, 3):
            self.setUp_fresh_store()
            self.e = classification_evidence()
            self.run_value(run_attempt=attempt)
            self.reject("attempt_changed", lambda: self.session().discover())

    def test_manual_actor_and_triggering_actor_both_need_explicit_allowlist(self):
        self.run_value(event="workflow_dispatch", triggering_actor={"login": "foreign"})
        self.reject("manual_actor", lambda: self.session().discover())
        self.setUp_fresh_store()
        self.run_value(triggering_actor={"login": "lizhengyi3003"})
        s = self.session()
        self.assertFalse(s.prepare(s.discover()).activation_authorized)

    def test_stale_future_and_inconsistent_attempt_time_rejected(self):
        self.clock.wall = NOW + timedelta(hours=1)
        self.bindings = replace(self.bindings, expires_at=NOW + timedelta(hours=2))
        self.store.config = d.configuration_key(self.bindings)
        self.reject("run_stale", lambda: self.session().discover())
        self.clock.wall = NOW
        self.setUp_fresh_store()
        self.run_value(updated_at="2026-12-06T13:00:00Z")
        self.reject("run_time", lambda: self.session().discover())
        self.setUp_fresh_store()
        self.e = classification_evidence()
        self.e.api["/actions/runs/42/attempts/2"]["updated_at"] = "2026-12-06T11:03:00Z"
        self.reject("attempt_metadata_changed", lambda: self.session().discover())

    def test_same_run_app_artifact_is_never_a_backend_fallback(self):
        path = "/actions/runs/42/artifacts?per_page=100"
        app = dict(self.e.artifact, id=78, name=f"app-{SHA}-42-2")
        self.e.api[path] = {"total_count": 1, "artifacts": [app]}
        self.reject("artifact_ambiguous", lambda: self.session().discover())
        self.assertEqual(self.e.downloads, [])

        self.setUp_fresh_store()
        self.e.api[path] = {"total_count": 2, "artifacts": [app, self.e.artifact]}
        session = self.session()
        prepared = session.prepare(session.discover())
        self.assertEqual(self.e.downloads, [77])
        self.assertEqual(prepared.verified.files, tuple(sorted(self.e.files.items())))
        self.assertFalse(prepared.activation_authorized)

    def test_bounded_artifact_enumeration_rejects_incomplete_duplicates_and_legacy(self):
        path = "/actions/runs/42/artifacts?per_page=100"
        for value, code in (({"total_count": 2, "artifacts": [self.e.artifact]}, "artifact_list"),
                            ({"total_count": 2, "artifacts": [self.e.artifact, self.e.artifact]}, "artifact_ambiguous"),
                            ({"total_count": 1, "artifacts": [dict(self.e.artifact, name=f"backend-{SHA}")]}, "artifact_ambiguous"),
                            ({"total_count": 1, "artifacts": ["bad"]}, "artifact_list")):
            self.setUp_fresh_store()
            self.e.api[path] = value
            self.reject(code, lambda: self.session().discover())
        self.assertEqual(self.e.downloads, [])

    def test_artifact_expiry_source_digest_size_and_by_id_must_match(self):
        for updates in ({"expired": True}, {"expires_at": NOW.isoformat().replace("+00:00", "Z")},
                        {"digest": "sha256:no"}, {"size_in_bytes": True},
                        {"workflow_run": {"id": 1}}, {"created_at": "2026-12-06T10:00:00Z"}):
            self.setUp_fresh_store()
            self.e = classification_evidence()
            self.e.artifact.update(updates)
            self.reject("artifact_metadata", lambda: self.session().discover())
        self.setUp_fresh_store()
        self.e = classification_evidence()
        self.e.api["/actions/artifacts/77"] = dict(self.e.artifact, size_in_bytes=1)
        self.reject("metadata_changed", lambda: self.session().discover())

    def test_cached_or_forged_discovery_is_never_prepared(self):
        s = self.session()
        discovered = s.discover()
        self.reject("cached_result", lambda: s.prepare(replace(discovered)))
        self.assertEqual(self.e.downloads, [])
        self.setUp_fresh_store()
        self.reject("invalid_phase", lambda: self.session().prepare(discovered))

    def test_configuration_or_request_rebinding_invalidates_existing_discovery(self):
        for field in ("bindings", "request"):
            self.setUp_fresh_store()
            s = self.session()
            discovered = s.discover()
            if field == "bindings":
                s.bindings = replace(self.bindings, workflow_blob_sha="f" * 40)
            else:
                s.request = replace(self.request, attempt=3)
            self.reject("configuration_changed", lambda: s.prepare(discovered))
            self.assertEqual(self.e.downloads, [])

    def test_finish_checkpoints_and_invalid_clocks_never_yield_prepared(self):
        for callback in (lambda: float("nan"), lambda: True):
            self.reject("invalid_clock", lambda: self.session(monotonic=callback))
        self.reject("invalid_clock", lambda: self.session(now=lambda: NOW.replace(tzinfo=None)))
        self.reject("invalid_callbacks", lambda: self.session(cancelled=lambda: "false"))
        self.assertEqual(self.e.calls, [])

    def test_claim_callback_cancellation_and_forged_claim_stop_before_api(self):
        original = self.store.claim
        def cancelling(*args):
            result = original(*args)
            self.clock.cancel = True
            return result
        self.store.claim = cancelling
        self.reject("cancelled", lambda: self.session().discover())
        self.clock.cancel = False
        self.setUp_fresh_store()
        self.store.claim = lambda *_: d.DiscoveryClaim("wrong", "0" * 64, "0" * 64, "1" * 64)
        self.reject("invalid_claim", lambda: self.session().discover())
        self.assertEqual(self.e.calls, [])

    def test_freshness_boundary_and_offline_between_discovery_and_prepare_never_fallback(self):
        s = self.session()
        result = s.discover()
        def offline(_):
            raise ConnectionError("no cache fallback")
        s._read_json = offline
        self.reject("api_failed", lambda: s.prepare(result))
        self.assertEqual(self.e.downloads, [])

    def test_expiry_while_metadata_waits_cannot_prepare_or_download(self):
        s = self.session()
        discovered = s.discover()
        self.clock.wall = discovered.expires_at
        self.reject("run_stale", lambda: s.prepare(discovered))
        self.assertEqual(self.e.downloads, [])

    def test_changed_main_attempt_artifact_after_discovery_prevents_download(self):
        for change, code in (("main", "main_changed"), ("attempt", "attempt_changed"),
                             ("digest", "metadata_changed")):
            self.setUp_fresh_store()
            self.e = classification_evidence()
            s = self.session()
            discovered = s.discover()
            if change == "main":
                self.e.api["/git/ref/heads/main"]["object"]["sha"] = "b" * 40
            elif change == "attempt":
                self.run_value(run_attempt=3)
            else:
                self.e.artifact["digest"] = "sha256:" + "0" * 64
            self.reject(code, lambda: s.prepare(discovered))
            self.assertEqual(self.e.downloads, [])

    def test_strict_verifier_checks_workflow_pin_and_attempt_jobs(self):
        self.bindings = replace(self.bindings, workflow_blob_sha="f" * 40)
        self.store.config = d.configuration_key(self.bindings)
        s = self.session()
        self.reject("verification_failed", lambda: s.prepare(s.discover()))
        self.assertEqual(self.e.downloads, [])
        self.bindings = replace(self.bindings, workflow_blob_sha=WORKFLOW_BLOB)
        self.setUp_fresh_store()
        del self.e.api["/actions/runs/42/attempts/2/jobs?per_page=100"]["jobs"][0]["run_attempt"]
        s = self.session()
        self.reject("verification_failed", lambda: s.prepare(s.discover()))

    def test_same_artifact_bytes_must_pass_zip_pax_manifest_tree_and_blob(self):
        original = self.e.zip_bytes
        self.e.zip_bytes = original[:-4] + b"bad!"
        s = self.session()
        self.reject("verification_failed", lambda: s.prepare(s.discover()))
        self.assertEqual(self.e.downloads, [77])
        self.assertNotIn(["finish", "prepared"], self.store.events)

    def test_final_metadata_recheck_rejects_change_during_zip_read(self):
        def read(ident):
            data = self.e.read_artifact(ident)
            self.e.api["/git/ref/heads/main"]["object"]["sha"] = "b" * 40
            return data
        s = self.session(read_artifact=read)
        self.reject("verification_failed", lambda: s.prepare(s.discover()))
        self.assertEqual(self.e.downloads, [77])

    def test_cancel_before_claim_or_after_io_never_accepts_late_result(self):
        self.clock.cancel = True
        self.reject("cancelled", self.session)
        self.assertEqual(self.store.events, [])
        self.clock.cancel = False
        def read(path):
            data = self.e.read_json(path)
            self.clock.cancel = True
            return data
        self.reject("cancelled", lambda: self.session(read_json=read).discover())
        self.assertEqual(len(self.e.calls), 1)
        self.assertEqual(self.e.downloads, [])

    def test_exact_deadline_or_reversed_clock_rejects_late_io(self):
        for tick, code in ((70.0, "deadline"), (9.0, "clock_reversed")):
            self.setUp_fresh_store()
            self.clock.tick = 10.0
            def read(path):
                data = self.e.read_json(path)
                self.clock.tick = tick
                return data
            self.reject(code, lambda: self.session(read_json=read).discover())

    def test_core_callback_cancel_is_latched_even_if_clock_provider_later_clears_it(self):
        s = self.session()
        discovered = s.discover()
        def read(ident):
            data = self.e.read_artifact(ident)
            self.clock.cancel = True
            return data
        s._read_artifact = read
        self.reject("cancelled", lambda: s.prepare(discovered))
        self.clock.cancel = False
        self.reject("invalid_phase", lambda: s.prepare(discovered))
        self.assertEqual(self.e.downloads, [77])

    def test_lost_claim_during_read_is_never_recovered_or_accepted(self):
        def read(path):
            data = self.e.read_json(path)
            self.store.lost = True
            return data
        error = self.reject("claim_lost", lambda: self.session(read_json=read).discover())
        self.assertTrue(error.state_release_failed)
        self.store.lost = False
        self.reject("busy", lambda: self.session().discover())
        self.assertEqual(self.e.downloads, [])

    def test_failed_final_ack_or_late_finish_cannot_return_prepared(self):
        self.store.finish_hook = lambda: setattr(self.store, "lost", True)
        s = self.session()
        self.reject("store_hold", lambda: s.prepare(s.discover()))
        self.assertIsNotNone(self.store.active)
        self.setUp_fresh_store()
        self.store.finish_hook = lambda: setattr(self.clock, "tick", 70.0)
        s = self.session()
        self.reject("deadline", lambda: s.prepare(s.discover()))

    def test_primary_error_survives_state_finish_failure(self):
        self.store.finish_hook = lambda: setattr(self.store, "lost", True)
        def offline(_):
            raise RuntimeError("private raw exception")
        error = self.reject("api_failed", lambda: self.session(read_json=offline).discover())
        self.assertTrue(error.state_release_failed)

    def test_strict_json_size_duplicate_keys_and_untrusted_exception_are_sanitized(self):
        for data in (b'{"id":1,"id":2}', b"[1]", b"null", b"x" * (vr.MAX_JSON + 1)):
            self.setUp_fresh_store()
            self.reject("malformed_metadata", lambda: self.session(read_json=lambda _: data).discover())
        self.assertEqual(self.e.downloads, [])

    def test_close_abandons_pending_claim_without_output_or_refund(self):
        s = self.session()
        result = s.discover()
        s.close()
        s.close()
        self.assertEqual(self.store.events[-1], ["finish", "abandoned"])
        self.reject("invalid_phase", lambda: s.prepare(result))
        self.reject("replay", lambda: self.session().discover())
        self.assertEqual(self.e.downloads, [])

    def test_p2_close_inside_artifact_read_stops_continuation_and_cannot_replay(self):
        s = self.session()
        discovered = s.discover()
        calls_at_close = []
        def read(ident):
            data = self.e.read_artifact(ident)
            s.close()
            calls_at_close.append(len(self.e.calls))
            return data
        s._read_artifact = read
        self.reject("invalid_phase", lambda: s.prepare(discovered))
        self.assertEqual(self.e.downloads, [77])
        self.assertEqual(len(self.e.calls), calls_at_close[0])
        self.assertEqual([e for e in self.store.events if e[0] == "finish"],
                         [["finish", "abandoned"]])
        self.assertEqual(s._phase, "closed")
        self.reject("replay", lambda: self.session(request=replace(
            self.request, request_id="e" * 64)).discover())

    def test_p2_close_inside_discovery_read_never_returns_metadata_or_revives(self):
        s = self.session()
        def read(path):
            data = self.e.read_json(path)
            s.close()
            return data
        s._read_json = read
        self.reject("invalid_phase", s.discover)
        self.assertEqual(len(self.e.calls), 1)
        self.assertEqual(self.e.downloads, [])
        self.assertEqual([e for e in self.store.events if e[0] == "finish"],
                         [["finish", "abandoned"]])
        self.assertEqual(s._phase, "closed")
        self.reject("invalid_phase", s.discover)
        self.reject("replay", lambda: self.session().discover())

    def test_p2_final_ack_run_age_equality_and_overrun_reject_without_refund(self):
        self.bindings = replace(self.bindings, expires_at=NOW + timedelta(hours=4))
        for delta in (timedelta(), timedelta(microseconds=1)):
            with self.subTest(delta=delta):
                self.setUp_fresh_store()
                self.clock.wall = NOW
                s = self.session()
                discovered = s.discover()
                run_expiry = vr.timestamp(self.e.api["/actions/runs/42"]["updated_at"]) + timedelta(
                    seconds=self.bindings.max_run_age_seconds)
                self.assertEqual(discovered.expires_at, run_expiry)
                self.clock.wall = run_expiry - timedelta(milliseconds=1)
                self.store.finish_hook = lambda: setattr(self.clock, "wall", run_expiry + delta)
                self.reject("run_stale", lambda: s.prepare(discovered))
                self.assertEqual([e for e in self.store.events if e[0] == "finish"],
                                 [["finish", "prepared"]])
                self.assertIsNone(self.store.active)
                self.reject("replay", lambda: self.session().discover())

    def test_p2_final_ack_artifact_equality_and_overrun_reject_without_refund(self):
        expiry = NOW + timedelta(seconds=30)
        self.e.artifact["expires_at"] = expiry.isoformat().replace("+00:00", "Z")
        for delta in (timedelta(), timedelta(microseconds=1)):
            with self.subTest(delta=delta):
                self.setUp_fresh_store()
                self.clock.wall = NOW
                s = self.session()
                discovered = s.discover()
                self.assertEqual(discovered.expires_at, expiry)
                self.clock.wall = expiry - timedelta(milliseconds=1)
                self.store.finish_hook = lambda: setattr(self.clock, "wall", expiry + delta)
                self.reject("run_stale", lambda: s.prepare(discovered))
                self.assertEqual([e for e in self.store.events if e[0] == "finish"],
                                 [["finish", "prepared"]])
                self.assertIsNone(self.store.active)
                self.reject("replay", lambda: self.session().discover())

    def test_p2_accepted_prepared_at_is_post_ack_time_before_selected_expiry(self):
        for source in ("run_age", "artifact"):
            with self.subTest(source=source):
                self.setUp_fresh_store()
                self.clock.wall = NOW
                self.e = classification_evidence()
                if source == "artifact":
                    self.e.artifact["expires_at"] = (NOW + timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
                s = self.session()
                discovered = s.discover()
                before = discovered.expires_at - timedelta(milliseconds=1)
                after = discovered.expires_at - timedelta(microseconds=1)
                self.clock.wall = before
                self.store.finish_hook = lambda: setattr(self.clock, "wall", after)
                prepared = s.prepare(discovered)
                self.assertEqual(prepared.prepared_at, after)
                self.assertNotEqual(prepared.prepared_at, before)
                self.assertFalse(prepared.activation_authorized)
                self.assertEqual([e for e in self.store.events if e[0] == "finish"],
                                 [["finish", "prepared"]])

    def test_p2_clock_or_check_callback_close_cannot_resume_preparation(self):
        for source in ("monotonic", "cancelled", "now", "check"):
            with self.subTest(source=source):
                self.setUp_fresh_store()
                self.e = classification_evidence()
                s = self.session()
                discovered = s.discover()
                original = {"monotonic": lambda: self.clock.tick,
                            "cancelled": lambda: False,
                            "now": lambda: self.clock.wall,
                            "check": lambda: None}[source]
                def callback():
                    s.close()
                    return original()
                if source == "check":
                    self.store.check_hook = callback
                else:
                    setattr(s, "_" + source, callback)
                before = len(self.e.calls)
                self.reject("invalid_phase", lambda: s.prepare(discovered))
                self.assertEqual(len(self.e.calls), before)
                self.assertEqual(self.e.downloads, [])
                self.assertEqual(s._phase, "closed")
                self.assertNotIn(["finish", "prepared"], self.store.events)

    def test_p2_replaced_equal_claim_is_not_the_original_active_claim(self):
        s = self.session()
        discovered = s.discover()
        def read(path):
            data = self.e.read_json(path)
            s._claim = replace(s._claim)
            return data
        s._read_json = read
        before = len(self.e.calls)
        self.reject("claim_lost", lambda: s.prepare(discovered))
        self.assertEqual(len(self.e.calls), before + 1)
        self.assertEqual(self.e.downloads, [])
        self.assertNotIn(["finish", "prepared"], self.store.events)

    def test_p2_close_during_prepared_ack_preserves_ack_but_rejects_result(self):
        s = self.session()
        discovered = s.discover()
        self.store.finish_hook = s.close
        self.reject("invalid_phase", lambda: s.prepare(discovered))
        self.assertEqual(s._phase, "closed")
        self.assertEqual([e for e in self.store.events if e[0] == "finish"],
                         [["finish", "prepared"]])
        self.assertIsNone(self.store.active)

    def test_existing_c1_fixed_paths_can_run_complete_flow_with_synthetic_exchange(self):
        def exchange(url, headers, limit, deadline):
            self.assertLessEqual(limit, vr.MAX_ARCHIVE)
            self.assertGreater(deadline, self.clock.tick)
            if url.endswith("/artifacts/77/zip"):
                body = self.e.read_artifact(77)
                return hio.HTTPReply(200, (("Content-Type", "application/zip"),), body)
            body = self.e.read_json(url[len(hio.API_ORIGIN):])
            return hio.HTTPReply(200, (("Content-Type", "application/json"),), body)
        reader = hio.GitHubReaders("inert-fixture-token", total_timeout=60,
                                  exchange=exchange, clock=lambda: self.clock.tick)
        s = self.session(read_json=reader.read_json, read_artifact=reader.read_artifact)
        result = s.prepare(s.discover())
        self.assertEqual(dict(result.verified.files), self.e.files)
        self.assertEqual(self.e.downloads, [77])


if __name__ == "__main__":
    unittest.main()
