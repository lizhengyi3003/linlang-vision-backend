"""C4a: real POSIX operations only inside freshly-created temporary fixtures."""

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import home_release_posix as fs
from scripts import home_release_transaction as tx
from test_home_release_transaction import Clock, FakePorts, scenario


LINUX = os.name == "posix" and hasattr(os, "O_PATH")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def directory(path):
    info = path.stat()
    return fs.DirectoryPin(str(path), info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode))


class Rig:
    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(prefix="c4a-", dir="/tmp")
        self.root = Path(self.temp.name)
        for name in ("control", "state", "release", "unit", "old", "candidate"):
            (self.root / name).mkdir(mode=0o700)
        self.old_bytes = b"[Service]\n# approved fixture baseline; never executed\n"
        self.new_bytes = b"[Service]\n# approved fixture candidate; never executed\n"
        self.current = self.root / "release/current"
        self.dropin = self.root / "unit/20-release.conf"
        self.lock = self.root / "control/release.lock"
        self.journal = self.root / "state/transaction.json"
        self.current.symlink_to(self.root / "old")
        self.dropin.write_bytes(self.old_bytes)
        self.dropin.chmod(0o600)
        self.lock.touch(mode=0o600)
        info = self.lock.stat()
        # Explicit fixture policy for the literal system temp root, not an
        # environment/candidate-driven production policy discovery function.
        tmp = directory(Path("/tmp"))
        policy = fs.AncestorPolicy(tuple(sorted({0, os.geteuid()})),
                                   (tmp,) if tmp.uid == 0 and tmp.mode == 0o1777 else ())
        self.bindings = fs.PosixBindings(
            fs.LockPin(directory(self.lock.parent), self.lock.name, info.st_dev, info.st_ino, info.st_uid, 0o600),
            directory(self.journal.parent), directory(self.current.parent), directory(self.dropin.parent), policy)
        self.verified, self.approval, scope, window, evidence = scenario()
        loaded = replace(scope.baseline.loaded, working_directory=str(self.current))
        self.manager = replace(scope.baseline,
            current=tx.Entry(str(self.root / "old"), fs.identity(self.current.lstat()), "baseline"),
            dropin=tx.Entry(digest(self.old_bytes), fs.identity(self.dropin.stat()), "baseline"),
            loaded=loaded, lock_identity=fs.identity(info))
        self.scope = replace(scope, current_path=str(self.current), dropin_path=str(self.dropin),
            candidate_target=str(self.root / "candidate"), candidate_dropin_digest=digest(self.new_bytes),
            candidate_loaded=replace(scope.candidate_loaded, working_directory=str(self.current)),
            baseline=self.manager, lock_identity=fs.identity(info))
        self.window = replace(window, scope_digest=tx.scope_fingerprint(self.scope))
        self.evidence = replace(evidence, native=self.manager)
        self.binding = fs.TransactionBinding(self.window, "fixture-boot-epoch", self.old_bytes, self.new_bytes)
        self.clock, self.instances = Clock(), []
        self.txid = digest((self.scope.installation_id + ":" + self.window.grant_id).encode())
        self.ports = self.new_ports()
        self.lease = None

    def new_ports(self, *, scope=None, bindings=None, binding=None, guard=None):
        def own_guard(scope, call):
            controls = ports.capture_controls(scope, call)
            return replace(self.manager, current=controls.current, dropin=controls.dropin,
                           lock_identity=controls.lock_identity)

        ports = fs.PosixPorts(scope or self.scope, bindings or self.bindings, binding or self.binding,
                             full_native_guard=guard or own_guard, monotonic=self.clock.monotonic)
        self.instances.append(ports)
        return ports

    def call(self, stage, native=None):
        return tx.Call(self.txid, stage, self.clock.value + 60.0, native)

    def snapshot(self, call=None):
        controls = self.ports.capture_controls(self.scope, call or self.call("inspect"))
        return replace(self.manager, current=controls.current, dropin=controls.dropin,
                       lock_identity=controls.lock_identity)

    def guard(self, scope, call):
        return self.snapshot(call)

    def start(self):
        self.lease = self.ports.acquire(self.scope, self.call("acquire"))
        if self.ports.pending(self.scope, self.call("pending")):
            raise AssertionError("fresh synthetic fixture unexpectedly pending")

    def record(self, phase, pending=()):
        native = self.snapshot()
        event = tx.JournalEvent(self.txid, phase, native, pending, None)
        self.ports.record(self.scope, self.call("journal." + phase, native), event)

    def intent(self, resource, restore=False):
        target = (getattr(self.scope.baseline, resource).value if restore else
                  self.scope.candidate_target if resource == "current" else self.scope.candidate_dropin_digest)
        self.record(("restore_" if restore else "set_") + resource + "_intent", ((resource, target),))

    def apply(self, resource, restore=False):
        name = ("restore_" if restore else "set_") + resource
        getattr(self.ports, name)(self.scope, self.call(name, self.snapshot()))

    def activate_files(self):
        self.start()
        self.record("prepared")
        for resource in ("current", "dropin"):
            self.intent(resource)
            self.apply(resource)

    def document(self):
        return json.loads(self.journal.read_bytes())

    def close(self):
        for instance in self.instances:
            instance.close()
        self.temp.cleanup()


class Composite(FakePorts):
    """Real temporary C4a files + existing inert C3 policy/manager fixtures."""
    def __init__(self, rig):
        super().__init__(rig.clock, rig.verified, rig.scope, rig.evidence)
        self.fs = rig.ports
        self.fs._guard_fn = self.snapshot

    def snapshot(self, scope, call):
        controls = self.fs.capture_controls(scope, call)
        self.native = replace(self.native, current=controls.current, dropin=controls.dropin,
                              lock_identity=controls.lock_identity)
        return self.native

    def observe(self, scope, call):
        return self.step(call, lambda: replace(self.evidence, native=self.snapshot(scope, call)))

    def inspect(self, scope, call):
        return self.step(call, lambda: self.snapshot(scope, call))

    def forward(self, name, scope, call, *args):
        return self.step(call, lambda: getattr(self.fs, name)(scope, call, *args))

    def acquire(self, scope, call):
        return self.forward("acquire", scope, call)

    def release(self, scope, call, lease):
        return self.forward("release", scope, call, lease)

    def pending(self, scope, call):
        return self.forward("pending", scope, call)

    def record(self, scope, call, event):
        return self.forward("record", scope, call, event)

    def set_current(self, scope, call):
        return self.forward("set_current", scope, call)

    def set_dropin(self, scope, call):
        return self.forward("set_dropin", scope, call)

    def restore_current(self, scope, call):
        return self.forward("restore_current", scope, call)

    def restore_dropin(self, scope, call):
        return self.forward("restore_dropin", scope, call)


@unittest.skipUnless(LINUX, "C4a needs real temporary Linux POSIX/fd/fsync evidence")
class PosixPortsTests(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.addCleanup(self.rig.close)

    def test_explicit_private_bindings_guard_and_escrow_are_required(self):
        r = self.rig
        for kwargs in [dict(bindings=None), dict(full_native_guard=None),
                       dict(binding=replace(r.binding, candidate_dropin=b"wrong")),
                       dict(binding=replace(r.binding, window=replace(r.window, scope_digest="0" * 64))),
                       dict(bindings=replace(r.bindings, state=replace(r.bindings.state, uid=os.geteuid() + 1))),
                       dict(bindings=replace(r.bindings, state=replace(r.bindings.state, path="/" + "x" * 513))),
                       dict(bindings=replace(r.bindings, state=replace(r.bindings.state, mode=0o755)))]:
            args = dict(scope=r.scope, bindings=r.bindings, binding=r.binding,
                        full_native_guard=r.guard, monotonic=r.clock.monotonic)
            args.update(kwargs)
            with self.subTest(kwargs=list(kwargs)), self.assertRaises(fs.Hold):
                fs.PosixPorts(**args)
        self.assertFalse(r.journal.exists())

    def test_prelock_capture_is_readonly_and_does_not_create_lock_or_state(self):
        r = self.rig
        before = (r.current.lstat().st_ino, r.dropin.read_bytes(), r.lock.stat().st_ino)
        self.assertEqual(r.snapshot(), r.scope.baseline)
        self.assertEqual(before, (r.current.lstat().st_ino, r.dropin.read_bytes(), r.lock.stat().st_ino))
        self.assertEqual(list(r.journal.parent.iterdir()), [])

    def test_missing_preinstalled_lock_is_never_recreated(self):
        r = self.rig
        r.lock.unlink()
        with self.assertRaises(fs.Hold):
            r.ports.acquire(r.scope, r.call("acquire"))
        self.assertFalse(r.lock.exists())
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)

    def test_same_inode_nonblocking_competitor_then_release(self):
        r = self.rig
        other = r.new_ports()
        r.start()
        with self.assertRaises(tx.Busy):
            other.acquire(r.scope, r.call("acquire"))
        inode = r.lock.stat().st_ino
        r.ports.release(r.scope, r.call("release"), r.lease)
        lease = other.acquire(r.scope, r.call("acquire"))
        other.release(r.scope, r.call("release"), lease)
        self.assertEqual(r.lock.stat().st_ino, inode)

    def test_lock_path_replacement_holds_but_releases_original_fd(self):
        r = self.rig
        r.start()
        old = r.lock.with_name("old.lock")
        r.lock.rename(old)
        r.lock.touch(mode=0o600)
        with self.assertRaises(fs.Hold):
            r.record("prepared")
        with self.assertRaises(fs.Hold):
            r.ports.release(r.scope, r.call("release"), r.lease)
        fd = os.open(old, os.O_RDONLY)
        try:
            fs.fcntl.flock(fd, fs.fcntl.LOCK_EX | fs.fcntl.LOCK_NB)
        finally:
            os.close(fd)
        self.assertFalse(r.journal.exists())

    def test_lock_symlink_hardlink_and_permissions_reject(self):
        r = self.rig
        r.lock.chmod(0o644)
        with self.assertRaises(fs.Hold):
            r.ports.acquire(r.scope, r.call("acquire"))
        r.lock.chmod(0o600)
        other = r.new_ports()
        extra = r.lock.with_name("extra.lock")
        os.link(r.lock, extra)
        with self.assertRaises(fs.Hold):
            other.acquire(r.scope, r.call("acquire"))
        extra.unlink()
        third = r.new_ports()
        r.lock.rename(extra)
        r.lock.symlink_to(extra)
        with self.assertRaises(fs.Hold):
            third.acquire(r.scope, r.call("acquire"))

    def test_parent_directory_replacement_refuses_old_pinned_target(self):
        r = self.rig
        r.start()
        r.record("prepared")
        original = r.current.parent.with_name("saved-release")
        r.current.parent.rename(original)
        r.current.parent.mkdir(mode=0o700)
        r.current.symlink_to(r.root / "old")
        with self.assertRaises(fs.Hold):
            r.intent("current")
        self.assertEqual(os.readlink(original / "current"), r.scope.baseline.current.value)

    def test_symlink_in_ancestor_of_explicit_pin_is_not_followed(self):
        r = self.rig
        link = r.root / "alias"
        link.symlink_to(r.current.parent)
        pin = replace(r.bindings.current_parent, path=str(link))
        scope = replace(r.scope, current_path=str(link / "current"))
        binding = replace(r.binding, window=replace(r.window, scope_digest=tx.scope_fingerprint(scope)))
        with self.assertRaises(fs.Hold):
            r.new_ports(scope=scope, bindings=replace(r.bindings, current_parent=pin), binding=binding)
        self.assertFalse(r.journal.exists())

    def test_dropin_symlink_hardlink_and_public_mode_reject(self):
        r = self.rig
        extra = r.root / "outside-fixture-data"
        extra.write_bytes(b"never read through a symlink")
        extra.chmod(0o600)
        r.dropin.unlink()
        r.dropin.symlink_to(extra)
        with self.assertRaises(fs.Hold):
            r.snapshot()
        self.assertEqual(extra.read_bytes(), b"never read through a symlink")
        r.dropin.unlink()
        r.dropin.write_bytes(r.old_bytes)
        r.dropin.chmod(0o600)
        # Fresh pins are not silently reapproved by the original instance.
        r2 = Rig()
        self.addCleanup(r2.close)
        os.link(r2.dropin, r2.root / "dropin-hardlink")
        with self.assertRaises(fs.Hold):
            r2.snapshot()
        r3 = Rig()
        self.addCleanup(r3.close)
        r3.dropin.chmod(0o644)
        with self.assertRaises(fs.Hold):
            r3.snapshot()

    def test_current_then_dropin_are_separate_and_restore_new_owned_inodes(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("current")
        r.apply("current")
        self.assertEqual(r.dropin.read_bytes(), r.old_bytes)
        self.assertEqual(os.readlink(r.current), r.scope.candidate_target)
        r.intent("dropin")
        r.apply("dropin")
        self.assertEqual(r.dropin.read_bytes(), r.new_bytes)
        for resource in ("dropin", "current"):
            r.intent(resource, restore=True)
            r.apply(resource, restore=True)
        actual = r.snapshot()
        for resource in ("current", "dropin"):
            self.assertEqual(getattr(actual, resource).value, getattr(r.scope.baseline, resource).value)
            self.assertNotEqual(getattr(actual, resource).identity, getattr(r.scope.baseline, resource).identity)
            self.assertEqual(getattr(actual, resource).owner, r.txid)
        r.record("rolled_back")
        self.assertEqual(r.document()["phase"], "rolled_back")

    def test_durable_identity_intent_is_present_before_active_replace(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("current")
        original = os.replace
        observed = []

        def replace_file(src, dst, **kwargs):
            if dst == "current":
                op = r.document()["operations"][-1]
                self.assertEqual(op["state"], "intent")
                self.assertEqual(op["replacement"]["identity"],
                                 fs.identity(os.stat(src, dir_fd=kwargs["src_dir_fd"], follow_symlinks=False)))
                self.assertEqual(op["expected_native"], as_native(r.scope.baseline))
                observed.append(True)
            return original(src, dst, **kwargs)

        with patch.object(fs.os, "replace", side_effect=replace_file):
            r.apply("current")
        self.assertEqual(observed, [True])
        self.assertEqual(r.document()["operations"][-1]["state"], "applied")

    def test_pending_and_durable_intent_cannot_be_omitted(self):
        r = self.rig
        r.lease = r.ports.acquire(r.scope, r.call("acquire"))
        with self.assertRaises(fs.Hold):
            r.record("prepared")
        self.assertFalse(r.journal.exists())
        self.assertFalse(r.ports.pending(r.scope, r.call("pending")))
        r.record("prepared")
        with self.assertRaises(fs.Hold):
            r.apply("current")
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)

    def test_wrong_scope_tx_and_expired_call_never_mutate(self):
        r = self.rig
        for scope, call in [(replace(r.scope, installation_id="wrong"), r.call("acquire")),
                            (r.scope, replace(r.call("acquire"), transaction_id="0" * 64)),
                            (r.scope, replace(r.call("acquire"), deadline=0.0))]:
            with self.subTest(call=call.stage), self.assertRaises(fs.Hold):
                r.ports.acquire(scope, call)
        self.assertFalse(r.journal.exists())

    def test_full_native_guard_cannot_be_replaced_by_file_equality(self):
        r = self.rig
        r.start()
        r.record("prepared")
        expected = r.snapshot()
        event = tx.JournalEvent(r.txid, "set_current_intent", expected,
                               (("current", r.scope.candidate_target),), None)
        old = r.manager
        r.manager = replace(old, invocation_id="foreign-invocation", invocation_owner="foreign")
        with self.assertRaises(fs.Hold):
            r.ports.record(r.scope, r.call("journal.set_current_intent", expected), event)
        r.manager = old
        with self.assertRaises(fs.Hold):
            r.intent("current")
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)

    def test_foreign_same_target_then_old_owned_inode_cannot_regain_authority(self):
        r = self.rig
        r.activate_files()
        owned = r.current.with_name("saved-owned")
        r.current.rename(owned)
        r.current.symlink_to(r.scope.candidate_target)
        with self.assertRaises(fs.Hold):
            r.snapshot()
        r.current.unlink()
        owned.rename(r.current)
        with self.assertRaises(fs.Hold):
            r.intent("current", restore=True)
        self.assertEqual(os.readlink(r.current), r.scope.candidate_target)
        r.ports.release(r.scope, r.call("release"), r.lease)

    def test_foreign_inplace_dropin_then_identical_bytes_is_still_held(self):
        r = self.rig
        r.activate_files()
        inode = r.dropin.stat().st_ino
        r.dropin.write_bytes(b"foreign bytes")
        with self.assertRaises(fs.Hold):
            r.snapshot()
        r.dropin.write_bytes(r.new_bytes)
        self.assertEqual(r.dropin.stat().st_ino, inode)
        with self.assertRaises(fs.Hold):
            r.intent("dropin", restore=True)

    def test_replace_after_effect_error_uses_prelogged_owned_partial_for_restore(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("current")
        original = os.replace

        def fail_after(src, dst, **kwargs):
            original(src, dst, **kwargs)
            if dst == "current":
                raise OSError("synthetic private error must not escape")

        with patch.object(fs.os, "replace", side_effect=fail_after):
            with self.assertRaises(fs.Hold) as error:
                r.apply("current")
        self.assertNotIn("private", str(error.exception))
        self.assertEqual(r.snapshot().current.owner, r.txid)
        self.assertEqual(r.dropin.read_bytes(), r.old_bytes)
        r.intent("current", restore=True)
        r.apply("current", restore=True)
        r.record("rolled_back")
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)

    def test_parent_fsync_failure_after_effect_can_restore_proven_owned_entry(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("current")
        original = os.fsync
        failed = []

        def sync(fd):
            if fs.identity(os.fstat(fd)) == f"{r.bindings.current_parent.device}:{r.bindings.current_parent.inode}" and not failed:
                failed.append(True)
                raise OSError("synthetic")
            return original(fd)

        with patch.object(fs.os, "fsync", side_effect=sync), self.assertRaises(fs.Hold):
            r.apply("current")
        self.assertEqual(r.snapshot().current.owner, r.txid)
        r.intent("current", restore=True)
        r.apply("current", restore=True)
        r.record("rolled_back")

    def test_journal_file_fsync_failure_before_activation_never_changes_controls(self):
        r = self.rig
        r.start()
        with patch.object(fs.os, "fsync", side_effect=OSError("synthetic")), self.assertRaises(fs.Hold):
            r.record("prepared")
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)
        self.assertEqual(r.dropin.read_bytes(), r.old_bytes)
        with self.assertRaises(fs.Hold):
            r.record("prepared")

    def test_journal_replace_lost_ack_persists_nonterminal_hold(self):
        r = self.rig
        r.start()
        original = os.replace

        def fail_after(src, dst, **kwargs):
            original(src, dst, **kwargs)
            if dst == fs.JOURNAL:
                raise OSError("synthetic")

        with patch.object(fs.os, "replace", side_effect=fail_after), self.assertRaises(fs.Hold):
            r.record("prepared")
        self.assertTrue(r.journal.exists())
        r.ports.close()
        other = r.new_ports()
        lease = other.acquire(r.scope, r.call("acquire"))
        self.assertTrue(other.pending(r.scope, r.call("pending")))
        other.release(r.scope, r.call("release"), lease)

    def test_journal_directory_fsync_failure_cannot_acknowledge_prepared(self):
        r = self.rig
        r.start()
        original = os.fsync

        def sync(fd):
            if fs.identity(os.fstat(fd)) == f"{r.bindings.state.device}:{r.bindings.state.inode}":
                raise OSError("synthetic")
            return original(fd)

        with patch.object(fs.os, "fsync", side_effect=sync), self.assertRaises(fs.Hold):
            r.record("prepared")
        self.assertEqual(r.document()["phase"], "prepared")
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)

    def test_applied_receipt_failure_does_not_guess_recovery_authority(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("current")
        original = os.fsync

        def sync(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("synthetic applied-receipt fsync failure")
            return original(fd)

        with patch.object(fs.os, "fsync", side_effect=sync), self.assertRaises(fs.Hold):
            r.apply("current")
        self.assertEqual(os.readlink(r.current), r.scope.candidate_target)
        with self.assertRaises(fs.Hold):
            r.intent("current", restore=True)
        self.assertEqual(r.document()["phase"], "set_current_intent")

    def test_tampered_prepared_bytes_reject_before_dropin_activation(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("dropin")
        temp = r.dropin.parent / r.document()["operations"][-1]["temp"]
        inode = temp.stat().st_ino
        temp.write_bytes(b"same inode but unauthorized bytes")
        self.assertEqual(temp.stat().st_ino, inode)
        with self.assertRaises(fs.Hold):
            r.apply("dropin")
        self.assertEqual(r.dropin.read_bytes(), r.old_bytes)

    def test_prepared_inode_replaced_with_same_target_rejects(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("current")
        temp = r.current.parent / r.document()["operations"][-1]["temp"]
        temp.unlink()
        temp.symlink_to(r.scope.candidate_target)
        with self.assertRaises(fs.Hold):
            r.apply("current")
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)

    def test_nonterminal_journal_never_auto_resumes_after_close(self):
        r = self.rig
        r.start()
        r.record("prepared")
        before = r.journal.read_bytes()
        r.ports.close()
        other = r.new_ports()
        lease = other.acquire(r.scope, r.call("acquire"))
        self.assertTrue(other.pending(r.scope, r.call("pending")))
        self.assertEqual(r.journal.read_bytes(), before)
        other.release(r.scope, r.call("release"), lease)

    def test_corrupt_duplicate_unknown_oversize_epoch_journals_hold(self):
        r = self.rig
        r.start()
        r.record("prepared")
        good = r.document()
        r.ports.close()
        cases = [b"{", b'{"version":1,"version":1}', b"x" * (fs.MAX_JOURNAL + 1),
                 json.dumps({**good, "unknown": True}).encode(),
                 json.dumps({**good, "boot_epoch": "foreign-boot"}).encode(),
                 json.dumps({**good, "sequence": True}).encode(),
                 json.dumps({**good, "phase": "approve-anything"}).encode()]
        for data in cases:
            with self.subTest(length=len(data)):
                r.journal.write_bytes(data)
                other = r.new_ports()
                lease = other.acquire(r.scope, r.call("acquire"))
                with self.assertRaises(fs.Hold):
                    other.pending(r.scope, r.call("pending"))
                other.release(r.scope, r.call("release"), lease)
                other.close()

    def test_journal_symlink_and_unknown_residue_are_not_ignored(self):
        r = self.rig
        r.journal.symlink_to(r.dropin)
        r.lease = r.ports.acquire(r.scope, r.call("acquire"))
        with self.assertRaises(fs.Hold):
            r.ports.pending(r.scope, r.call("pending"))
        r.ports.close()
        r.journal.unlink()
        (r.journal.parent / ".journal-leftover").write_bytes(b"uncertain")
        other = r.new_ports()
        lease = other.acquire(r.scope, r.call("acquire"))
        with self.assertRaises(fs.Hold):
            other.pending(r.scope, r.call("pending"))
        other.release(r.scope, r.call("release"), lease)

    def test_exact_terminal_baseline_handoff_links_previous_digest(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.record("rolled_back")
        prior = digest(r.journal.read_bytes())
        r.ports.close()
        window = replace(r.window, grant_id="new-independent-fixture-grant")
        binding = replace(r.binding, window=window)
        other = r.new_ports(binding=binding)
        txid = digest((r.scope.installation_id + ":" + window.grant_id).encode())
        call = lambda stage: tx.Call(txid, stage, 60.0, r.scope.baseline)
        lease = other.acquire(r.scope, call("acquire"))
        self.assertFalse(other.pending(r.scope, call("pending")))
        # Guard returns a fresh file observation, never the prior JSON as authority.
        event = tx.JournalEvent(txid, "prepared", r.scope.baseline, (), None)
        other.record(r.scope, call("journal.prepared"), event)
        self.assertEqual(r.document()["previous_terminal_sha256"], prior)
        other.release(r.scope, call("release"), lease)

    def test_terminal_with_wrong_native_cannot_be_reused(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.record("rolled_back")
        r.ports.close()
        doc = r.document()
        doc["native"]["invocation_id"] = "other-invocation"
        r.journal.write_text(json.dumps(doc))
        other = r.new_ports()
        lease = other.acquire(r.scope, r.call("acquire"))
        with self.assertRaises(fs.Hold):
            other.pending(r.scope, r.call("pending"))
        other.release(r.scope, r.call("release"), lease)

    def test_unused_owned_temp_removed_but_foreign_temp_not_deleted(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("current")
        temp = r.current.parent / r.document()["operations"][-1]["temp"]
        self.assertTrue(temp.is_symlink())
        r.record("rolled_back")
        self.assertFalse(temp.is_symlink())
        self.assertEqual(r.document()["operations"][-1]["state"], "unused")
        r2 = Rig()
        self.addCleanup(r2.close)
        r2.start()
        r2.record("prepared")
        r2.intent("current")
        foreign = r2.current.parent / r2.document()["operations"][-1]["temp"]
        foreign.unlink()
        foreign.symlink_to(r2.scope.candidate_target)
        with self.assertRaises(fs.Hold):
            r2.record("rolled_back")
        self.assertTrue(foreign.is_symlink())

    def test_fork_child_cannot_unlock_or_keep_parent_lease_alive(self):
        r = self.rig
        r.start()
        old_fd = r.ports._lease_fd
        ready_read, ready_write = os.pipe()
        go_read, go_write = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(ready_read)
            os.close(go_write)
            signal.alarm(5)
            try:
                try:
                    os.fstat(old_fd)
                    closed = False
                except OSError:
                    closed = True
                try:
                    r.ports.release(r.scope, r.call("release"), r.lease)
                    denied = False
                except fs.Hold:
                    denied = True
                os.write(ready_write, b"ok" if closed and denied else b"bad")
                os.read(go_read, 1)
                os._exit(0)
            except BaseException:
                os._exit(2)
        os.close(ready_write)
        os.close(go_read)
        try:
            self.assertEqual(os.read(ready_read, 3), b"ok")
            other = r.new_ports()
            with self.assertRaises(tx.Busy):
                other.acquire(r.scope, r.call("acquire"))
            r.ports.release(r.scope, r.call("release"), r.lease)
            lease = other.acquire(r.scope, r.call("acquire"))
            other.release(r.scope, r.call("release"), lease)
        finally:
            os.close(ready_read)
            os.close(go_write)
            _, status = os.waitpid(pid, 0)
        self.assertEqual(status, 0)

    def test_exec_child_does_not_inherit_control_fd_even_without_close_fds(self):
        r = self.rig
        r.start()
        fd = r.ports._lease_fd
        self.assertFalse(os.get_inheritable(fd))
        code = ("import os,sys\ntry:\n s=os.fstat(int(sys.argv[1])); "
                "print('leaked' if str(s.st_dev)+':'+str(s.st_ino)==sys.argv[2] else 'closed')\n"
                "except OSError: print('closed')\n")
        result = subprocess.run([sys.executable, "-I", "-c", code, str(fd), r.scope.lock_identity],
                                capture_output=True, text=True, close_fds=False, timeout=5)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "closed"))

    def test_deliberately_duplicated_fd_demonstrates_documented_lock_limit(self):
        r = self.rig
        r.start()
        duplicate = os.dup(r.ports._lease_fd)  # Outside supported API, intentionally.
        try:
            r.ports.release(r.scope, r.call("release"), r.lease)
            other = r.new_ports()
            with self.assertRaises(tx.Busy):
                other.acquire(r.scope, r.call("acquire"))
        finally:
            os.close(duplicate)
        lease = other.acquire(r.scope, r.call("acquire"))
        other.release(r.scope, r.call("release"), lease)

    def test_cross_device_replace_error_has_no_copy_fallback(self):
        import errno
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("current")
        with patch.object(fs.os, "replace", side_effect=OSError(errno.EXDEV, "synthetic")):
            with self.assertRaises(fs.Hold):
                r.apply("current")
        self.assertEqual(r.snapshot().current, r.scope.baseline.current)
        r.record("rolled_back")

    def test_real_temp_fs_ports_complete_existing_C3_with_inert_manager(self):
        r = self.rig
        ports = Composite(r)
        out = tx.run_transaction(r.verified, r.approval, r.scope, r.window, ports=ports,
                                 utc_now=r.clock.wall, monotonic=r.clock.monotonic, cancelled=lambda: False)
        self.assertEqual(out.status, "committed", out)
        self.assertTrue(out.committed)
        self.assertEqual(ports.counts["restart"], 1)
        self.assertEqual(ports.counts["release"], 1)
        self.assertEqual(r.document()["phase"], "committed")
        self.assertEqual(r.dropin.read_bytes(), r.new_bytes)

    def test_C3_partial_effect_restores_only_owned_current_with_real_temp_fs(self):
        r = self.rig
        ports = Composite(r)

        def fail():
            raise RuntimeError("synthetic after-effect")

        ports.hook("set_current", "after", fail)
        out = tx.run_transaction(r.verified, r.approval, r.scope, r.window, ports=ports,
                                 utc_now=r.clock.wall, monotonic=r.clock.monotonic, cancelled=lambda: False)
        self.assertEqual(out.status, "failed_rolled_back", out)
        self.assertTrue(out.rollback_verified)
        self.assertEqual(ports.counts["restore_current"], 1)
        self.assertEqual(ports.counts["restore_dropin"], 0)
        self.assertEqual(ports.counts["restart"], 0)
        self.assertEqual(r.document()["phase"], "rolled_back")

    def test_C3_commit_ack_lost_never_restores_active_files(self):
        r = self.rig
        ports = Composite(r)

        def lose_ack():
            raise RuntimeError("synthetic commit acknowledgement lost")

        ports.hook("journal.committed", "after", lose_ack)
        out = tx.run_transaction(r.verified, r.approval, r.scope, r.window, ports=ports,
                                 utc_now=r.clock.wall, monotonic=r.clock.monotonic, cancelled=lambda: False)
        self.assertEqual(out.status, "needs_operator", out)
        self.assertTrue(out.commit_uncertain)
        self.assertEqual(ports.counts["restore_current"], 0)
        self.assertEqual(ports.counts["restore_dropin"], 0)
        self.assertEqual(r.document()["phase"], "committed")

    def test_fifo_control_or_journal_is_rejected_without_blocking_open(self):
        r = self.rig
        r.dropin.unlink()
        os.mkfifo(r.dropin, 0o600)
        with self.assertRaises(fs.Hold):
            r.snapshot()
        r2 = Rig()
        self.addCleanup(r2.close)
        os.mkfifo(r2.journal, 0o600)
        r2.lease = r2.ports.acquire(r2.scope, r2.call("acquire"))
        with self.assertRaises(fs.Hold):
            r2.ports.pending(r2.scope, r2.call("pending"))

    def test_lock_changed_to_fifo_at_open_cannot_block_or_acquire(self):
        r = self.rig
        original = os.open
        replaced = []

        def opened(path, flags, *args, **kwargs):
            if path == r.lock.name and not replaced:
                replaced.append(True)
                r.lock.unlink()
                os.mkfifo(r.lock, 0o600)
            return original(path, flags, *args, **kwargs)

        with patch.object(fs.os, "open", side_effect=opened), self.assertRaises(fs.Hold):
            r.ports.acquire(r.scope, r.call("acquire"))
        self.assertIsNone(r.ports._lease_fd)

    def test_bad_temp_mode_latches_hold_even_after_permissions_restored(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("dropin")
        temp = r.dropin.parent / r.document()["operations"][-1]["temp"]
        temp.chmod(0o644)
        with self.assertRaises(fs.Hold):
            r.apply("dropin")
        temp.chmod(0o600)
        with self.assertRaises(fs.Hold):
            r.apply("dropin")
        self.assertEqual(r.dropin.read_bytes(), r.old_bytes)

    def test_guard_overruns_absolute_deadline_never_prepares_active_write(self):
        r = self.rig
        r.start()
        r.record("prepared")
        native = r.snapshot()

        def slow_guard(scope, call):
            r.clock.value = call.deadline
            return native

        r.ports._guard_fn = slow_guard
        event = tx.JournalEvent(r.txid, "set_current_intent", native,
                               (("current", r.scope.candidate_target),), None)
        with self.assertRaises(fs.Hold):
            r.ports.record(r.scope, r.call("journal.set_current_intent", native), event)
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)
        self.assertEqual(r.document()["phase"], "prepared")


    def test_initial_writable_real_ancestor_rejects_before_prepared_journal(self):
        for mode in (0o777, 0o770):
            with self.subTest(mode=oct(mode)):
                r = Rig()
                self.addCleanup(r.close)
                leaves = {key: (pin.device, pin.inode, pin.mode)
                          for key, pin in r.ports._pins().items()}
                stages = []
                lease = None
                other = None
                r.root.chmod(mode)
                try:
                    with self.assertRaises(fs.Hold, msg=stages):
                        other = r.new_ports()
                        stages.append("constructed-under-untrusted-ancestor")
                        lease = other.acquire(r.scope, r.call("acquire"))
                        stages.append("acquired")
                        self.assertFalse(other.pending(r.scope, r.call("pending")))
                        event = tx.JournalEvent(r.txid, "prepared", r.scope.baseline, (), None)
                        other.record(r.scope, r.call("journal.prepared", r.scope.baseline), event)
                        stages.append("prepared-journal-written")
                finally:
                    r.root.chmod(0o700)
                    if lease is not None:
                        other.release(r.scope, r.call("release"), lease)
                self.assertFalse(r.journal.exists())
                self.assertEqual(leaves, {key: (pin.device, pin.inode, pin.mode)
                                         for key, pin in r.ports._pins().items()})

    def test_prepared_ancestor_permission_loss_holds_intent_even_after_repair(self):
        r = self.rig
        r.start()
        r.record("prepared")
        before = r.journal.read_bytes()
        names = set(r.current.parent.iterdir())
        r.root.chmod(0o777)
        try:
            with self.assertRaises(fs.Hold):
                r.intent("current")
        finally:
            r.root.chmod(0o700)
        with self.assertRaises(fs.Hold):
            r.intent("current")
        self.assertEqual(r.journal.read_bytes(), before)
        self.assertEqual(set(r.current.parent.iterdir()), names)
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)
        r.ports.release(r.scope, r.call("release"), r.lease)
        other = r.new_ports()
        lease = other.acquire(r.scope, r.call("acquire"))
        self.assertTrue(other.pending(r.scope, r.call("pending")))
        other.release(r.scope, r.call("release"), lease)

    def test_durable_intent_ancestor_loss_blocks_active_write_permanently(self):
        r = self.rig
        r.start()
        r.record("prepared")
        r.intent("current")
        before = r.journal.read_bytes()
        r.root.chmod(0o770)
        try:
            with self.assertRaises(fs.Hold):
                r.apply("current")
        finally:
            r.root.chmod(0o700)
        with self.assertRaises(fs.Hold):
            r.apply("current")
        self.assertEqual(r.journal.read_bytes(), before)
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)
        r.ports.release(r.scope, r.call("release"), r.lease)


    def test_ancestor_policy_requires_explicit_supported_owners_and_narrow_pins(self):
        r = self.rig
        policy = r.bindings.ancestors
        foreign = max(policy.owner_uids) + 12345
        bad = [None, {"owner_uids": policy.owner_uids},
               replace(policy, owner_uids=(*policy.owner_uids, foreign)),
               replace(policy, sticky_dirs=(fs.DirectoryPin("/", 1, 2, 0, 0o1777),)),
               replace(policy, sticky_dirs=(fs.DirectoryPin("/tmp", 1, 2, foreign, 0o1777),)),
               replace(policy, sticky_dirs=(fs.DirectoryPin("/tmp", 1, 2, 0, 0o777),))]
        for value in bad:
            with self.subTest(policy=value), self.assertRaises(fs.Hold):
                r.new_ports(bindings=replace(r.bindings, ancestors=value))
        self.assertFalse(r.journal.exists())

    def test_trusted_system_current_uid_and_foreign_uid_metadata_policy(self):
        # Synthetic metadata only: no chown, privilege switch or other-UID probe.
        policy = self.rig.bindings.ancestors
        info = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0, st_dev=11, st_ino=12)
        fs._trust_ancestor(policy, "/", info)
        fs._trust_ancestor(policy, "/fixture/system", info)
        app = SimpleNamespace(**{**vars(info), "st_uid": os.geteuid(), "st_mode": stat.S_IFDIR | 0o700})
        fs._trust_ancestor(policy, "/fixture/private", app)
        foreign = SimpleNamespace(**{**vars(info), "st_uid": max(policy.owner_uids) + 12345})
        with self.assertRaises(fs.Hold):
            fs._trust_ancestor(policy, "/fixture/foreign-owner", foreign)
        for mode in (0o777, 0o770, 0o707):
            writable = SimpleNamespace(**{**vars(info), "st_mode": stat.S_IFDIR | mode})
            with self.subTest(mode=oct(mode)), self.assertRaises(fs.Hold):
                fs._trust_ancestor(policy, "/fixture/unapproved-writable", writable)

    def test_sticky_exception_is_exact_root_owned_pinned_and_not_recursive(self):
        pin = fs.DirectoryPin("/fixture/approved-temp", 11, 12, 0, 0o1777)
        policy = fs.AncestorPolicy(self.rig.bindings.ancestors.owner_uids, (pin,))
        good = SimpleNamespace(st_mode=stat.S_IFDIR | 0o1777, st_uid=0, st_dev=11, st_ino=12)
        fs._trust_ancestor(policy, pin.path, good)
        for path, info in [(pin.path + "/child", good), ("/", good),
                           (pin.path, SimpleNamespace(**{**vars(good), "st_ino": 13})),
                           (pin.path, SimpleNamespace(**{**vars(good), "st_dev": 13})),
                           (pin.path, SimpleNamespace(**{**vars(good), "st_mode": stat.S_IFDIR | 0o777})),
                           (pin.path, SimpleNamespace(**{**vars(good), "st_uid": max(policy.owner_uids) + 12345}))]:
            with self.subTest(path=path, info=vars(info)), self.assertRaises(fs.Hold):
                fs._trust_ancestor(policy, path, info)
        with self.assertRaises(fs.Hold):
            fs._trust_ancestor(replace(policy, sticky_dirs=()), pin.path, good)

    def test_actual_system_and_private_ancestors_with_explicit_tmp_policy(self):
        r = self.rig
        self.assertEqual(set(r.bindings.ancestors.owner_uids), {0, os.geteuid()})
        tmp = Path("/tmp").stat()
        if tmp.st_uid == 0 and stat.S_IMODE(tmp.st_mode) == 0o1777:
            self.assertEqual([p.path for p in r.bindings.ancestors.sticky_dirs], ["/tmp"])
            without = replace(r.bindings.ancestors, sticky_dirs=())
            with self.assertRaises(fs.Hold):
                r.new_ports(bindings=replace(r.bindings, ancestors=without))
        r.start()
        r.record("prepared")
        r.intent("current")
        r.apply("current")
        r.intent("current", restore=True)
        r.apply("current", restore=True)
        r.record("rolled_back")
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)

    def test_ancestor_loss_during_journal_fsync_prevents_slot_publication(self):
        r = self.rig
        r.start()
        r.record("prepared")
        before = r.journal.read_bytes()
        original = os.fsync
        changed = []

        def sync(fd):
            original(fd)
            if stat.S_ISREG(os.fstat(fd).st_mode) and not changed:
                changed.append(True)
                r.root.chmod(0o777)

        try:
            with patch.object(fs.os, "fsync", side_effect=sync), self.assertRaises(fs.Hold):
                r.intent("current")
        finally:
            r.root.chmod(0o700)
        self.assertEqual(changed, [True])
        self.assertEqual(r.journal.read_bytes(), before)
        self.assertEqual(os.readlink(r.current), r.scope.baseline.current.value)
        with self.assertRaises(fs.Hold):
            r.intent("current")
        r.ports.release(r.scope, r.call("release"), r.lease)


def as_native(native):
    from dataclasses import asdict
    return asdict(native)


if __name__ == "__main__":
    unittest.main()
