"""C4b synthetic trust facets only. No real systemctl/busctl, HOME or proc reads."""
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager

from scripts import home_release_systemd as m
from scripts.home_release_posix import AncestorPolicy, Controls, DirectoryPin
from scripts.home_release_transaction import Entry, Scope, Native, Loaded, Call, UNIT


class Store:
    def __init__(self):
        self.rows = ()
        self.fail = None

    def read(self, scope, call):
        if self.fail == "read":
            raise OSError("DO_NOT_LEAK_STORE")
        return self.rows

    def commit(self, scope, call, old, new):
        if self.fail == "before":
            raise OSError("DO_NOT_LEAK_STORE")
        if self.rows != old:
            raise ValueError("store_conflict")
        self.rows = new
        if self.fail == "after":
            raise OSError("DO_NOT_LEAK_STORE")


class Witness:
    def __init__(self):
        self.mode = "ok"

    def arm(self, scope, call, intent, before):
        if self.mode == "no_arm":
            return None
        return m.Armed(m.fingerprint(intent), before.manager.owner, before.process.boot_id,
                       True, self.mode != "not_exclusive", "9" * 64)

    def complete(self, scope, call, intent, armed, before, after):
        if self.mode == "no_receipt":
            return None
        return m.Correlation(m.fingerprint(intent), m.fingerprint(armed), m.fingerprint(before),
                             m.fingerprint(after) if self.mode != "wrong_after" else "0" * 64,
                             before.manager.owner, before.process.boot_id, UNIT, intent.action,
                             self.mode != "unsettled", True, self.mode == "coalesced",
                             41 if intent.action == "restart" else None, "8" * 64)


class Rig:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="c4b-")
        self.root = Path(self.tmp.name)
        self.root.chmod(0o700)
        self.cancel = False
        self.now = 1.0
        self.uid = os.geteuid()
        self.tx = "fixture-transaction"
        self.calls = []
        self.client_mode = "ok"
        self.guard_ok = True
        self.manager_reads = 0
        self.hook = None
        self.store, self.witness = Store(), Witness()
        sticky = []
        for path in ("/tmp",):
            info = os.stat(path)
            if info.st_uid == 0 and (info.st_mode & 0o7777) == 0o1777:
                sticky.append(DirectoryPin(path, info.st_dev, info.st_ino, 0, 0o1777))
        self.ancestors = AncestorPolicy(tuple(sorted({0, self.uid})), tuple(sticky))
        for name in ("run", "proc", "control", "unit", "runtime", "releases", "old-app", "new-app"):
            (self.root / name).mkdir(mode=0o700)
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.bind(str(self.root / "run/bus"))
        os.chmod(self.root / "run/bus", 0o600)

        def node(path, file=False):
            info = path.stat()
            args = (str(path), info.st_dev, info.st_ino, info.st_uid, info.st_mode & 0o7777)
            return m.FilePin(*args, m.sha(path.read_bytes())) if file else m.NodePin(*args)
        self.pin = node
        pins = []
        for name in ("systemctl", "busctl", "bash", "launcher", "python", "fragment"):
            p = self.root / "control" / name
            p.write_text("#!/bin/false\n", encoding="ascii")
            p.chmod(0o700)
            pins.append(node(p, True))
        old = m.LaunchSpec(str(self.root / "runtime"), str(self.root / "old-app"), "a" * 40, "https://example.test")
        new = replace(old, application_root=str(self.root / "new-app"), source_sha="b" * 40)
        loaded = Loaded(UNIT, str(self.root / "releases/current"), "0" * 64, old.source_sha, "loaded")
        native = Native(Entry(old.application_root, "old-current", "baseline"),
                        Entry("0" * 64, "old-dropin", "baseline"), loaded, "1" * 32,
                        "baseline", old.source_sha, "fixture-lock")
        self.scope = Scope("fixture-install", "c" * 40, "fixture-lock", loaded.working_directory,
                           str(self.root / "unit/20-release.conf"), new.application_root,
                           "0" * 64, replace(loaded, release_sha=new.source_sha), native,
                           "unused-fixture", 120, 120)
        self.b = m.UnitBindings("fixture-install", "c" * 40, "d" * 64, self.uid, self.ancestors,
                               node(self.root / "run/bus"), node(self.root / "proc"), *pins,
                               (), (self.scope.dropin_path,), ":1.7", "fixture-boot-id",
                               "/user.slice/fixture.service", "on-failure", old, new)
        native = replace(native, loaded=m.expected_loaded(self.scope, self.b, old),
                         dropin=replace(native.dropin, value=m.sha(m.render_dropin(self.scope, self.b, old))))
        self.scope = replace(self.scope, baseline=native,
                             candidate_loaded=m.expected_loaded(self.scope, self.b, new),
                             candidate_dropin_digest=m.sha(m.render_dropin(self.scope, self.b, new)))
        self.controls = Controls(native.current, native.dropin, native.lock_identity)
        self.proc = m.ProcessView(201, self.uid, 123, self.b.interpreter.path, old.application_root,
                                 m.process_argv(old), self.b.cgroup, self.b.boot_id, 999)
        self.manager_view = m.ManagerView(self.b.manager_owner, self.uid, UNIT, "loaded", "active", "running",
                                          self.b.fragment.path, self.b.dropins, self.b.cgroup, native.invocation_id,
                                          0, self.scope.current_path, 201, m.control_argv(self.b, old), "on-failure")
        self.health_value = {"api": "ready", "release": old.source_sha,
                             "models": {"face": "ready", "object": "ready"}, "camera": "offline"}
        self.ports = self.new_ports()

    def new_ports(self, **overrides):
        args = dict(controls=lambda s,c: self.controls, lease_guard=lambda s,c: self.guard_ok,
                    client=self, manager=self.manager, process=lambda pid,c: self.proc,
                    store=self.store, witness=self.witness, health=lambda s,c: self.health_value,
                    monotonic=lambda: self.now, cancelled=lambda: self.cancel)
        args.update(overrides)
        return m.UnitPorts(self.scope, self.b, **args)

    def call(self, stage="inspect", expected=None, deadline=121.0):
        return Call(self.tx, stage, deadline, expected)

    def inspect(self):
        return self.ports.inspect(self.scope, self.call())

    def manager(self, scope, call):
        self.manager_reads += 1
        if self.hook:
            self.hook()
        return self.manager_view

    def switch(self, recovery=False):
        spec = self.b.baseline if recovery else self.b.candidate
        self.controls = Controls(Entry(spec.application_root, "new-current", self.tx),
                                 Entry(m.sha(m.render_dropin(self.scope, self.b, spec)), "new-dropin", self.tx),
                                 self.scope.lock_identity)

    def operate(self, action, recovery=False):
        before = self.inspect()
        stage = ("rollback." if recovery else "") + action
        getattr(self.ports, action)(self.scope, self.call(stage, before))

    def systemctl(self, action, call):
        self.calls.append(action)
        if self.client_mode == "before_error":
            raise OSError("DO_NOT_LEAK_CLIENT")
        spec = self.b.baseline if call.stage.startswith("rollback.") else self.b.candidate
        self.manager_view = replace(self.manager_view, exec_argv=m.control_argv(self.b, spec))
        if action == "restart":
            self.manager_view = replace(self.manager_view, invocation="2" * 32, pid=202)
            self.proc = replace(self.proc, pid=202, start_ticks=124, cwd=spec.application_root,
                                argv=m.process_argv(spec), listener_inode=1000)
        if self.client_mode == "after_error":
            raise OSError("DO_NOT_LEAK_CLIENT")
        if self.client_mode == "cancel":
            self.cancel = True
        if self.client_mode == "timeout":
            self.now = call.deadline
        return m.CommandResult(1 if self.client_mode == "nonzero" else 0, b"")

    def close(self):
        self.socket.close()
        self.tmp.cleanup()


@unittest.skipUnless(os.name == "posix", "POSIX source primitives require Linux evidence")
class C4bTests(unittest.TestCase):
    def setUp(self):
        self.r = Rig()
        self.addCleanup(self.r.close)

    def test_normal_order_exact_context_and_camera_offline(self):
        r = self.r
        self.assertEqual(r.inspect(), r.scope.baseline)
        r.switch(); r.operate("reload")
        self.assertEqual(r.inspect().invocation_id, r.scope.baseline.invocation_id)
        r.operate("restart")
        n = r.inspect()
        r.health_value["release"] = n.running_sha
        self.assertEqual(r.ports.health(r.scope, r.call(), n.running_sha, n.invocation_id).api, "ready")
        self.assertEqual(r.calls, ["reload", "restart"])
        self.assertEqual([x.phase for x in r.store.rows], ["settled", "settled"])
        self.assertEqual(n.invocation_owner, r.tx)
        self.assertNotEqual(n.invocation_id, r.scope.baseline.invocation_id)

    def test_checked_lease_is_mandatory_even_with_correct_controls(self):
        r = self.r; r.guard_ok = False
        with self.assertRaises(m.Hold): r.inspect()
        r.guard_ok = True
        with self.assertRaises(m.Hold): r.inspect()
        self.assertEqual(r.calls, [])

    def test_no_arm_or_nonexclusive_is_zero_commands(self):
        for mode in ("no_arm", "not_exclusive"):
            with self.subTest(mode=mode):
                r=Rig()
                try:
                    r.inspect(); r.switch(); r.witness.mode=mode
                    with self.assertRaises(m.Hold): r.operate("reload")
                    self.assertEqual(r.calls, [])
                    self.assertEqual(r.store.rows, ())
                finally: r.close()

    def test_missing_wrong_or_coalesced_receipt_latches_hold(self):
        for mode in ("no_receipt", "wrong_after", "unsettled", "coalesced"):
            with self.subTest(mode=mode):
                r=Rig()
                try:
                    r.inspect(); r.switch(); r.witness.mode=mode
                    with self.assertRaises(m.Hold): r.operate("reload")
                    self.assertEqual(r.calls, ["reload"])
                    self.assertEqual(r.store.rows[-1].phase, "uncertain")
                    r.manager_view=replace(r.manager_view, exec_argv=m.control_argv(r.b,r.b.baseline))
                    r.witness.mode="ok"
                    with self.assertRaises(m.Hold): r.operate("reload", True)
                    self.assertEqual(r.calls, ["reload"])
                finally: r.close()

    def test_cli_failure_timeout_cancellation_never_infers_cancelled_job(self):
        for mode in ("before_error", "after_error", "nonzero", "timeout", "cancel"):
            with self.subTest(mode=mode):
                r=Rig()
                try:
                    r.inspect();r.switch();r.client_mode=mode
                    with self.assertRaisesRegex(m.Hold,"^operation_uncertain$"):r.operate("reload")
                    self.assertEqual(r.store.rows[-1].phase,"uncertain")
                    r.cancel=False;r.now=1;r.client_mode="ok"
                    with self.assertRaises(m.Hold):r.inspect()
                    self.assertEqual(r.calls,["reload"])
                finally:r.close()

    def test_store_intent_failure_before_or_after_write_is_zero_commands(self):
        for mode in ("before","after","read"):
            r=Rig()
            try:
                r.inspect();r.switch();r.store.fail=mode
                with self.assertRaises(m.Hold):r.operate("reload")
                self.assertEqual(r.calls,[])
                r.store.fail=None
                with self.assertRaises(m.Hold):r.inspect()
            finally:r.close()

    def test_existing_nonterminal_store_cannot_be_reconstructed(self):
        r=self.r;r.inspect();r.switch();r.client_mode="after_error"
        with self.assertRaises(m.Hold):r.operate("reload")
        p=r.new_ports()
        with self.assertRaises(m.Hold):p.inspect(r.scope,r.call())
        self.assertEqual(r.calls,["reload"])

    def test_foreign_invocation_a_b_a_never_regrants(self):
        r=self.r;r.inspect();old=r.manager_view
        r.manager_view=replace(old,invocation="f"*32)
        with self.assertRaises(m.Hold):r.inspect()
        r.manager_view=old
        with self.assertRaises(m.Hold):r.inspect()
        self.assertEqual(r.calls,[])

    def test_unknown_manager_process_loaded_and_job_are_rejected(self):
        mutations=(('owner',':1.99'),('job_id',17),('active_state','activating'),
                   ('dropins',()),('working_directory','/foreign'),('pid',999))
        for key,value in mutations:
            r=Rig()
            try:
                r.manager_view=replace(r.manager_view,**{key:value})
                with self.assertRaises(m.Hold):r.inspect()
            finally:r.close()
        for key,value in (('start_ticks',999),('boot_id','other-boot'),('cwd','/foreign'),('argv',('foreign',))):
            r=Rig()
            try:
                r.inspect();r.proc=replace(r.proc,**{key:value})
                with self.assertRaises(m.Hold):r.inspect()
            finally:r.close()

    def test_observation_race_and_control_pin_change_hold(self):
        r=self.r;r.inspect()
        r.hook=lambda:setattr(r,'controls',replace(r.controls,lock_identity='foreign'))
        with self.assertRaises(m.Hold):r.inspect()
        self.assertEqual(r.calls,[])

    def test_same_sha_different_exec_requires_new_invocation(self):
        r=self.r
        new=replace(r.b.candidate,source_sha=r.b.baseline.source_sha)
        r.b=replace(r.b,candidate=new)
        r.scope=replace(r.scope,candidate_loaded=m.expected_loaded(r.scope,r.b,new),
                        candidate_dropin_digest=m.sha(m.render_dropin(r.scope,r.b,new)))
        r.ports=r.new_ports();r.inspect();r.switch();r.operate('reload');r.operate('restart')
        n=r.inspect()
        self.assertEqual(n.running_sha,r.scope.baseline.running_sha)
        self.assertNotEqual(n.invocation_id,r.scope.baseline.invocation_id)
        self.assertEqual(r.proc.cwd,new.application_root)

    def test_restart_before_reload_has_no_manager_effect(self):
        r=self.r;r.inspect();r.switch()
        with self.assertRaises(m.Hold):r.operate('restart')
        self.assertEqual(r.calls,[])

    def test_health_wrong_sha_model_and_native_race(self):
        r=self.r;n=r.inspect()
        for body in ({},dict(r.health_value,release='f'*40),dict(r.health_value,models={'face':'ready','object':'loading'})):
            r.health_value=body
            self.assertEqual(r.ports.health(r.scope,r.call(),n.running_sha,n.invocation_id).api,'unavailable')
        def unhealthy(s,c):raise m.HealthUnavailable()
        r.ports.sampler=unhealthy
        self.assertEqual(r.ports.health(r.scope,r.call(),n.running_sha,n.invocation_id).api,'unavailable')
        def takeover(s,c):
            r.proc=replace(r.proc,start_ticks=999)
            return {}
        r.ports.sampler=takeover
        with self.assertRaises(m.Hold):r.ports.health(r.scope,r.call(),n.running_sha,n.invocation_id)

    def test_deadline_boundary_shared_and_regression(self):
        r=self.r;r.now=121
        with self.assertRaises(m.Hold):r.inspect()
        for deadline in (1,122,float('nan')):
            r=Rig()
            try:
                with self.assertRaises(m.Hold):r.ports.inspect(r.scope,r.call(deadline=deadline))
            finally:r.close()
        r=Rig()
        try:
            r.inspect();r.switch();r.operate('reload')
            with self.assertRaises(m.Hold):r.ports.restart(r.scope,r.call('restart',r.inspect(),120))
            self.assertEqual(r.calls,['reload'])
        finally:r.close()

    def test_successful_owned_recovery_uses_new_invocation(self):
        r=self.r;r.inspect();r.switch();r.operate('reload');r.operate('restart')
        candidate=r.inspect()
        r.switch(True);r.operate('reload',True)
        original=r.systemctl
        def restore(action,call):
            result=original(action,call)
            if action=='restart':
                r.manager_view=replace(r.manager_view,invocation='3'*32,pid=203)
                r.proc=replace(r.proc,pid=203,start_ticks=125)
            return result
        r.systemctl=restore
        r.operate('restart',True)
        n=r.inspect()
        self.assertNotEqual(n.invocation_id,candidate.invocation_id)
        self.assertEqual(n.running_sha,r.scope.baseline.running_sha)
        self.assertEqual(n.invocation_owner,r.tx)
        self.assertEqual(r.calls,['reload','restart','reload','restart'])

    def test_critical_pin_replacement_rejected_before_command(self):
        r=self.r;r.inspect();r.switch()
        Path(r.b.launcher.path).write_bytes(b'changed')
        with self.assertRaises(m.Hold):r.operate('reload')
        self.assertEqual(r.calls,[])

    def test_settled_store_ack_loss_stays_unowned(self):
        r=self.r;r.inspect();r.switch()
        old=r.witness.complete
        def complete(*args):
            value=old(*args);r.store.fail='after';return value
        r.witness.complete=complete
        with self.assertRaises(m.Hold):r.operate('reload')
        self.assertEqual(r.ports.loaded,r.scope.baseline.loaded)
        self.assertIsNotNone(r.ports.hold)
        r.store.fail=None
        with self.assertRaises(m.Hold):r.new_ports().inspect(r.scope,r.call())

    def test_mutation_with_stale_expected_native_zero_commands(self):
        r=self.r;n=r.inspect();r.switch()
        with self.assertRaises(m.Hold):r.ports.reload(r.scope,r.call('reload',n))
        self.assertEqual(r.calls,[])

    def test_same_sha_before_and_after_restart_failure_never_recovers_by_sha(self):
        for mode,invocation in (('before_error','1'*32),('after_error','2'*32)):
            r=Rig()
            try:
                new=replace(r.b.candidate,source_sha=r.b.baseline.source_sha)
                r.b=replace(r.b,candidate=new)
                r.scope=replace(r.scope,candidate_loaded=m.expected_loaded(r.scope,r.b,new),
                                candidate_dropin_digest=m.sha(m.render_dropin(r.scope,r.b,new)))
                r.ports=r.new_ports();r.inspect();r.switch();r.operate('reload');r.client_mode=mode
                with self.assertRaises(m.Hold):r.operate('restart')
                self.assertEqual(r.manager_view.invocation,invocation)
                self.assertEqual(r.ports.owner,r.scope.baseline.invocation_owner)
                self.assertEqual(r.store.rows[-1].phase,'uncertain')
                r.client_mode='ok';r.switch(True)
                with self.assertRaises(m.Hold):r.operate('reload',True)
                self.assertEqual(r.calls,['reload','restart'])
            finally:r.close()

    def test_witness_cannot_hide_a_post_command_takeover(self):
        r=self.r;r.inspect();r.switch();old=r.witness.complete
        def complete(*args):
            proof=old(*args)
            r.manager_view=replace(r.manager_view,invocation='f'*32)
            return proof
        r.witness.complete=complete
        with self.assertRaises(m.Hold):r.operate('reload')
        self.assertEqual(r.ports.loaded,r.scope.baseline.loaded)
        self.assertEqual(r.store.rows[-1].phase,'uncertain')
        self.assertEqual(r.calls,['reload'])

    def test_keyboard_interrupt_after_possible_effect_durably_holds(self):
        r=self.r;r.inspect();r.switch();original=r.systemctl
        def interrupt(action,call):
            original(action,call)
            raise KeyboardInterrupt()
        r.systemctl=interrupt
        with self.assertRaises(m.Hold):r.operate('reload')
        self.assertEqual(r.store.rows[-1].phase,'uncertain')
        r.systemctl=original
        with self.assertRaises(m.Hold):r.inspect()
        self.assertEqual(r.calls,['reload'])

    def test_native_reader_rejects_unsupported_bindings_without_io(self):
        r=self.r
        for change in ({'extras':None},{'uid':r.uid+1},{'candidate':None},{'manager_owner':'systemd'},
                       {'platform_digest':'unknown'},{'dropins':('/foreign',)}):
            b=replace(r.b,**change)
            with self.assertRaises(m.Hold):
                m.validate_bindings(r.scope,b)
        with self.assertRaises(m.Hold):r.new_ports(lease_guard=None)
        self.assertEqual(r.calls,[])


class FakeBus:
    def __init__(self, rig):
        self.r=rig
        self.bad=None

    def bus(self, action, call):
        v=self.r.manager_view
        if action in {'owner','uid'}:
            return json.dumps({'type':'s' if action=='owner' else 'u',
                               'data':[v.owner if action=='owner' else v.uid]}).encode()
        if action=='unit':
            values=(v.unit,v.load_state,v.active_state,v.sub_state,v.fragment,list(v.dropins),v.cgroup,
                    list(bytes.fromhex(v.invocation)),[v.job_id,'/' if not v.job_id else f'/org/freedesktop/systemd1/job/{v.job_id}'])
            props=m.UNIT_PROPERTIES
        else:
            values=(v.working_directory,v.pid,[[v.exec_argv[0],list(v.exec_argv),False,0,0,0,0,0,0,0]],v.restart_policy)
            props=m.SERVICE_PROPERTIES
        records=[{'type':sig,'data':value} for (name,sig),value in zip(props,values)]
        if self.bad and action==self.bad[0]:
            self.bad[1](records)
        return b'\n'.join(json.dumps(row).encode() for row in records)


@unittest.skipUnless(os.name=='posix','POSIX Linux evidence required')
class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.r=Rig();self.addCleanup(self.r.close)

    def test_typed_bus_profile_has_exact_context(self):
        r=self.r
        self.assertEqual(m.ManagerReader(r.b,FakeBus(r))(r.scope,r.call()),r.manager_view)

    def test_typed_bus_wrong_signatures_shapes_and_extra_fields(self):
        for action,mutator in (
                ('unit',lambda a:a[0].update(type='u')),
                ('unit',lambda a:a[0].update(extra='unknown')),
                ('unit',lambda a:a[7].update(data=[True]*16)),
                ('unit',lambda a:a[8].update(data=[False,'/'])),
                ('unit',lambda a:a.append(a[0])),
                ('service',lambda a:a[1].update(data=True)),
                ('service',lambda a:a[2]['data'][0].__setitem__(2,True)),
                ('service',lambda a:a[2]['data'].append(a[2]['data'][0]))):
            bus=FakeBus(self.r);bus.bad=(action,mutator)
            with self.assertRaises(m.Hold):m.ManagerReader(self.r.b,bus)(self.r.scope,self.r.call())
        for data in (b'{"a":1,"a":2}',b'{"x":NaN}',b'{"x":Infinity}',b'not json'):
            with self.assertRaises(m.Hold):m.strict_json(data,4096)

    def synthetic_proc(self):
        r=self.r;root=Path(r.b.proc.path);pid=str(r.proc.pid)
        for directory in (root/pid/'fd',root/pid/'net',root/'sys/kernel/random'):
            directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        (root/'sys/kernel/random/boot_id').write_text(r.b.boot_id+'\n')
        fields=['S']+['0']*18+[str(r.proc.start_ticks)]+['0']*4
        (root/pid/'stat').write_text(pid+' (fixture with ) paren) '+' '.join(fields)+'\n')
        (root/pid/'status').write_text('Name:\tfixture\nUid:\t'+('\t'.join([str(r.uid)]*4))+'\n')
        (root/pid/'cmdline').write_bytes(b'\0'.join(a.encode() for a in r.proc.argv)+b'\0')
        (root/pid/'cgroup').write_text('0::'+r.b.cgroup+'\n')
        (root/pid/'exe').symlink_to(r.proc.exe)
        (root/pid/'cwd').symlink_to(r.proc.cwd)
        (root/pid/'fd/3').symlink_to('socket:[999]')
        row='0: 0100007F:1F40 00000000:0000 0A 0:0 00:0 0 0 0 999\n'
        (root/pid/'net/tcp').write_text('header\n'+row)
        (root/pid/'net/tcp6').write_text('header\n')
        return root/pid

    def reader(self):
        r=self.r
        return m.ProcReader(r.b,monotonic=lambda:1.0,cancelled=lambda:False)

    def test_synthetic_proc_exact_pid_start_uid_argv_listener(self):
        self.synthetic_proc()
        self.assertEqual(self.reader()(self.r.proc.pid,self.r.call()),self.r.proc)

    def test_synthetic_proc_rejects_wrong_uid_boot_and_wildcard(self):
        pid=self.synthetic_proc();r=self.r
        for path,data in ((pid/'status','Uid: 999999 999999 999999 999999\n'),
                          (Path(r.b.proc.path)/'sys/kernel/random/boot_id','other-boot'),
                          (pid/'net/tcp','header\n0: 00000000:1F40 00000000:0000 0A 0:0 00:0 0 0 0 999\n'),
                          (pid/'cmdline','not terminated')):
            original=path.read_bytes();path.write_text(data)
            with self.assertRaises(m.Hold):self.reader()(r.proc.pid,r.call())
            path.write_bytes(original)

    def test_synthetic_proc_symlink_file_and_duplicate_listener_refused(self):
        pid=self.synthetic_proc();r=self.r
        tcp=pid/'net/tcp';tcp.write_bytes(tcp.read_bytes()+tcp.read_bytes().splitlines(keepends=True)[1])
        with self.assertRaises(m.Hold):self.reader()(r.proc.pid,r.call())
        tcp.write_text('header\n0: 0100007F:1F40 00000000:0000 0A 0:0 00:0 0 0 0 999\n')
        cmd=pid/'cmdline';data=cmd.read_bytes();cmd.unlink();(pid/'other').write_bytes(data);cmd.symlink_to('other')
        with self.assertRaises(m.Hold):self.reader()(r.proc.pid,r.call())

    def test_synthetic_proc_root_replacement_refused(self):
        self.synthetic_proc();r=self.r;p=Path(r.b.proc.path)
        p.rename(p.with_name('old-proc'));p.mkdir(mode=0o700)
        with self.assertRaises(m.Hold):self.reader()(r.proc.pid,r.call())

    def stub(self, body):
        r=self.r;p=Path(r.b.systemctl.path)
        p.write_text('#!'+sys.executable+'\n'+body+'\n');p.chmod(0o700)
        return replace(r.b,systemctl=r.pin(p,True),busctl=r.pin(p,True))

    def test_pinned_cli_fixed_argv_and_empty_parent_environment(self):
        b=self.stub('import json,sys,os\nprint(json.dumps({"argv":sys.argv[1:],"env":dict(os.environ)}))')
        old=os.environ.get('BASH_ENV');os.environ['BASH_ENV']='DO_NOT_INHERIT'
        self.addCleanup(lambda:os.environ.pop('BASH_ENV',None) if old is None else os.environ.__setitem__('BASH_ENV',old))
        client=m.PinnedClient(b,monotonic=time.monotonic,cancelled=lambda:False)
        call=replace(self.r.call(),deadline=time.monotonic()+2)
        result=client.systemctl('restart',call);v=json.loads(result.stdout)
        self.assertEqual(v['argv'],['--user','--no-ask-password','--no-pager','--job-mode=fail','restart',UNIT])
        self.assertEqual(set(v['env']),{'LANG','LC_ALL','XDG_RUNTIME_DIR','DBUS_SESSION_BUS_ADDRESS'})
        self.assertEqual(result.returncode,0)
        with self.assertRaises(m.Hold):client.systemctl('stop',call)

    def test_pinned_bus_fixed_queries_never_dump_environment(self):
        b=self.stub('import json,sys\nprint(json.dumps(sys.argv[1:]))')
        client=m.PinnedClient(b,monotonic=time.monotonic,cancelled=lambda:False)
        call=replace(self.r.call(),deadline=time.monotonic()+2)
        for action in ('owner','uid','unit','service'):
            argv=json.loads(client.bus(action,call))
            self.assertNotIn('Environment',argv)
            self.assertNotIn('GetAll',argv)
            if action in {'unit','service'}:self.assertIn(b.manager_owner,argv)
        with self.assertRaises(m.Hold):client.bus('environment',call)

    def test_pinned_cli_timeout_overflow_cancel_and_wrong_inode(self):
        for body,seconds,cancel in (('import time\ntime.sleep(1)',.08,False),
                                    ('import os\nos.write(1,b"x"*100000)',2,False),
                                    ('pass',2,True)):
            b=self.stub(body)
            client=m.PinnedClient(b,monotonic=time.monotonic,cancelled=lambda:cancel)
            start=time.monotonic()
            with self.assertRaises(m.Hold):client.systemctl('reload',replace(self.r.call(),deadline=start+seconds))
            self.assertLess(time.monotonic()-start,1)
        b=self.stub('pass');p=Path(b.systemctl.path);p.rename(p.with_name('old-tool'));p.write_text('pass');p.chmod(0o700)
        with self.assertRaises(m.Hold):
            m.PinnedClient(b,monotonic=time.monotonic,cancelled=lambda:False).systemctl('reload',replace(self.r.call(),deadline=time.monotonic()+1))

    def test_pinned_cli_does_not_inherit_even_an_inheritable_lease_fd(self):
        import fcntl
        r=self.r
        with (r.root/'own-lock-fixture').open('w') as lock:
            fd=fcntl.fcntl(lock.fileno(),fcntl.F_DUPFD,150)
            try:
                os.set_inheritable(fd,True)
                b=self.stub('import os\ntry:\n os.fstat('+str(fd)+')\n print("INHERITED")\nexcept OSError:\n print("CLOSED")')
                client=m.PinnedClient(b,monotonic=time.monotonic,cancelled=lambda:False)
                result=client.systemctl('reload',replace(r.call(),deadline=time.monotonic()+1))
                self.assertEqual(result.stdout,b'CLOSED\n')
                self.assertEqual(result.returncode,0)
            finally:os.close(fd)


@contextmanager
def server(response, delay=0, request_expected=True):
    """Bounded own numeric-loopback socket only; never port8000/real service."""
    listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(1);listener.settimeout(.05)
    stop=threading.Event();errors=[];requests=[]
    def run():
        try:
            while not stop.is_set():
                try:
                    conn,_=listener.accept()
                    break
                except socket.timeout:continue
            else:return
            with conn:
                conn.settimeout(1);request=conn.recv(4096)
                if request:requests.append(request)
                if request and not request.startswith(b'GET /_internal/health HTTP/1.1\r\n'):
                    errors.append('bad_fixed_request')
                if not stop.wait(delay):conn.sendall(response)
        except (OSError,TimeoutError):pass
    worker=threading.Thread(target=run,daemon=True);worker.start()
    try:yield listener.getsockname()[1]
    finally:
        stop.set();listener.close();worker.join(1.1)
        if worker.is_alive() or errors:raise AssertionError('fake_server_not_clean')
        if len(requests)!=(1 if request_expected else 0):raise AssertionError('fake_request_count')


def response(body, status=b'200 OK', headers=b'Content-Type: application/json\r\n'):
    return b'HTTP/1.1 '+status+b'\r\n'+headers+b'Content-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body


@unittest.skipUnless(os.name=='posix','Linux evidence required')
class HealthTests(unittest.TestCase):
    def sample(self, wire, delay=0, seconds=1, cancel=False):
        with server(wire,delay,request_expected=not cancel) as port:
            sampler=m.LoopbackHealth(port,monotonic=time.monotonic,cancelled=lambda:cancel)
            return sampler(None,Call('fake','health',time.monotonic()+seconds,None))

    def test_exact_bounded_json_and_camera_offline(self):
        body={'release':'a'*40,'api':'ready','models':{'face':'ready','object':'ready'},'camera':'offline'}
        self.assertEqual(self.sample(response(json.dumps(body).encode())),body)

    def test_http_redirect_compression_chunking_duplicate_and_large_refused(self):
        for wire in (response(b'{}',b'302 Found'),response(b'{}',headers=b'Content-Type: application/json\r\nContent-Encoding: gzip\r\n'),
                     response(b'{}',headers=b'Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n'),
                     response(b'{}',headers=b'Content-Type: application/json\r\nSet-Cookie: secret\r\n'),
                     response(b'{}',headers=b'Content-Type: application/json\r\nContent-Type: application/json\r\n'),
                     response(b'{"release":1,"release":2}'),response(b'{"x":NaN}'),response(b'x'*4097),
                     response(b'{}')+b'extra'):
            with self.subTest(wire=wire[:60]):
                with self.assertRaises(m.HealthUnavailable):self.sample(wire)

    def test_http_slow_deadline_and_cancellation(self):
        start=time.monotonic()
        with self.assertRaises(m.HealthUnavailable):self.sample(response(b'{}'),delay=.4,seconds=.08)
        self.assertLess(time.monotonic()-start,.6)
        with self.assertRaises(m.HealthUnavailable):self.sample(response(b'{}'),cancel=True)


if __name__ == '__main__':
    unittest.main()
