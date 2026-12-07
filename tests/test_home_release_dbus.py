"""NP2 source tests: fake wire/domain, real temporary C4a lease + NP1 store.

No third-party import, bus, systemctl, proc, HTTP, app/DB or qualification replay.
Fixture Domain objects below are deliberately NOT installed authority providers.
"""
from dataclasses import replace
import builtins
import asyncio
import os
import struct
import sys
import time
import types
import unittest
from unittest.mock import patch

from scripts import home_release_dbus as m
from scripts import home_release_systemd as native
from scripts.home_release_transaction import Call, scope_fingerprint
from test_home_release_posix import Rig as PosixRig
from test_home_release_store import Rig as StoreRig
from test_home_release_systemd import Rig as NativeRig


class DomainFixture:
    def __init__(self, rig):
        self.rig, self.denied, self.bad, self.revoked = rig, False, None, False
        self.settlement, self.checked, self.issued = None, 0, 0
        self.settle_hook = None

    def authorize(self, scope, call, b):
        self.issued += 1
        if self.denied:
            return None
        cap = m.DomainEvidence(scope_fingerprint(scope), call.transaction_id, b.platform_digest,
                               b.manager_owner, b.uid, b.boot_id, "7"*64, ("reload", "restart"),
                               True, True, True, call.deadline, "8"*64)
        if self.bad:
            key, value = self.bad
            cap = replace(cap, **{key:value})
        return cap

    def check(self, scope, call, cap):
        self.checked += 1
        return not self.revoked

    def settle(self, scope, call, cap, causal):
        if self.settle_hook:self.settle_hook()
        proof = m.Settlement(m.fingerprint(causal), cap.proof_id, cap.epoch, True, False, True, "9"*64)
        if self.settlement:
            key, value = self.settlement
            proof = replace(proof, **{key:value})
        self.causal = causal
        return proof


class WireFixture:
    def __init__(self, rig):
        self.rig, self.serial, self.events, self.calls = rig, 0, [], []
        self.closed, self.mode, self.peer_uid = False, None, rig.b.uid
        self.hook = None

    def open(self, address, deadline):
        self.calls.append(("connect", address, deadline))
        return self.peer_uid

    def next_serial(self, deadline):
        self.serial += 1
        return self.serial

    def signal(self, member, body, signature):
        return m.Signal(self.rig.b.manager_owner, m.MANAGER, m.SERVICE+".Manager", member, signature, body)

    def exchange(self, destination, path, interface, member, signature, body, serial, deadline):
        self.calls.append((member, serial, body, deadline))
        if member == "GetNameOwner":
            return m.Reply(serial, m.BROKER, "s", (self.rig.b.manager_owner,))
        if member == "GetConnectionUnixUser":
            return m.Reply(serial, m.BROKER, "u", (self.rig.b.uid,))
        if member in {"AddMatch", "Subscribe"}:
            if self.mode == "bad_subscribe" and member == "Subscribe":
                return m.Reply(serial, destination, "s", ("bad",))
            return m.Reply(serial, destination, "", ())
        if self.hook:
            self.hook()
        if self.mode == "send_exception":
            raise OSError("DO_NOT_EXPOSE_WIRE_OR_SECRET")
        if self.mode == "timeout":
            self.rig.c.clock.value = deadline
            raise TimeoutError("DO_NOT_EXPOSE_WIRE_OR_SECRET")
        if self.mode == "cancel":
            self.rig.cancel = True
        if member == "Reload":
            self.events += [self.signal("Reloading", (True,), "b"), self.signal("Reloading", (False,), "b")]
            result = m.Reply(serial, destination, "", ())
        else:
            job, path = 42, m.JOB_PREFIX+"42"
            self.events += [self.signal("JobNew", (job,path,m.UNIT), "uos"),
                            self.signal("JobRemoved", (job,path,m.UNIT,"done"), "uoss")]
            result = m.Reply(serial, destination, "o", (path,))
        if self.mode == "wrong_serial":result = replace(result, reply_serial=serial+1)
        if self.mode == "wrong_reply_sender":result = replace(result, sender=":9.99")
        if self.mode == "reply_fd":result = replace(result, fds=1)
        if self.mode == "wrong_signature":result = replace(result, signature="u")
        if self.mode == "wrong_path":result = replace(result, body=(m.JOB_PREFIX+"0042",))
        if self.mode == "wrong_sender":self.events[0] = replace(self.events[0], sender=":9.99")
        if self.mode == "wrong_unit":self.events[0] = replace(self.events[0], body=(42,m.JOB_PREFIX+"42","other.service"))
        if self.mode == "duplicate":self.events.insert(1, self.events[0])
        if self.mode == "reversed":self.events.reverse()
        if self.mode == "coalesced_no_job_new":self.events.pop(0)
        if self.mode == "wrong_job_id":self.events[0] = replace(self.events[0], body=(True,m.JOB_PREFIX+"42",m.UNIT))
        if self.mode == "job_failure":self.events[-1] = replace(self.events[-1], body=(42,m.JOB_PREFIX+"42",m.UNIT,"failed"))
        if self.mode == "overflow":self.events *= 40
        if self.mode == "disconnected":self.events.clear()
        if self.mode == "owner_change":
            self.events.insert(0,m.Signal(m.BROKER,m.BROKER_PATH,m.BROKER,"NameOwnerChanged","sss",(m.SERVICE,self.rig.b.manager_owner,":9.99")))
        return result

    def poll(self, deadline, wait):
        if self.events:return self.events.pop(0)
        if wait:raise TimeoutError("fake transport reached same absolute deadline")
        return None

    def close(self):
        self.closed = True


class Rig:
    def __init__(self):
        self.c, self.n = PosixRig(), NativeRig()
        c = self.c
        old = replace(self.n.b.baseline, application_root=c.scope.baseline.current.value)
        new = replace(self.n.b.candidate, application_root=c.scope.candidate_target)
        self.b = replace(self.n.b, installation_id=c.scope.installation_id, control_source_sha=c.scope.control_source_sha,
                         platform_digest="6"*64, dropins=(c.scope.dropin_path,), baseline=old, candidate=new)
        old_bytes = native.render_dropin(c.scope,self.b,old)
        new_bytes = native.render_dropin(c.scope,self.b,new)
        baseline = replace(c.scope.baseline,loaded=native.expected_loaded(c.scope,self.b,old),
                           dropin=replace(c.scope.baseline.dropin,value=native.sha(old_bytes)))
        c.scope = replace(c.scope,baseline=baseline,candidate_loaded=native.expected_loaded(c.scope,self.b,new),
                          candidate_dropin_digest=native.sha(new_bytes))
        c.manager = baseline
        c.window = replace(c.window,scope_digest=scope_fingerprint(c.scope))
        c.binding = replace(c.binding,window=c.window,baseline_dropin=old_bytes,candidate_dropin=new_bytes)
        c.dropin.write_bytes(old_bytes)
        c.ports = c.new_ports()
        self.s = StoreRig(c=c)
        self.scope = c.scope
        self.cancel, self.factory_calls = False, 0
        self.domain = DomainFixture(self)
        self.wire = WireFixture(self)
        self.before = replace(native.Observation(self.n.manager_view,self.n.proc,self.n.controls),
                              manager=replace(self.n.manager_view,unit=m.UNIT),
                              process=replace(self.n.proc,boot_id=self.b.boot_id))
        self.provider = self.new_provider()

    def factory(self, bindings, clock):
        self.factory_calls += 1
        return self.wire

    def new_provider(self, **overrides):
        args = dict(checked_lease=self.s.guard,store=self.s.store,domain=self.domain,
                    monotonic=self.c.clock.monotonic,cancelled=lambda:self.cancel,factory=self.factory)
        args.update(overrides)
        return m.Provider(self.scope,self.b,**args)

    def call(self, action="restart"):
        return self.c.call(action)

    def intent(self, call):
        return m.OperationIntent(call.transaction_id,scope_fingerprint(self.scope),self.b.platform_digest,
                                 "a"*64,call.stage,m.fingerprint(self.before),self.scope.candidate_loaded,call.deadline)

    def arm(self, action="restart"):
        self.call_value = self.call(action)
        self.i = self.intent(self.call_value)
        self.armed = self.provider.arm(self.scope,self.call_value,self.i,self.before)
        return self.armed

    def durable(self):
        row = m.OperationState(self.i,self.armed,"intent",None,None)
        old = self.s.store.read(self.scope,self.call_value)
        self.s.store.commit(self.scope,self.call_value,old,old+(row,))
        return row

    def send(self):
        return self.provider.systemctl(self.i.action,self.call_value)

    def after(self, action="restart"):
        if action=="reload":return self.before
        return replace(self.before,manager=replace(self.before.manager,invocation="2"*32,pid=202),
                       process=replace(self.before.process,pid=202,start_ticks=124))

    def complete(self, after=None):
        return self.provider.complete(self.scope,self.call_value,self.i,self.armed,self.before,
                                      after or self.after(self.i.action))

    def close(self):
        self.provider.close();self.s.close();self.n.close()


class DbusTests(unittest.TestCase):
    def setUp(self):
        self.r = Rig();self.addCleanup(self.r.close)

    def test_import_is_lazy_and_constructor_never_imports_or_allocates(self):
        self.assertFalse(any(n=='dbus_fast' or n.startswith('dbus_fast.') for n in sys.modules))
        self.assertEqual(self.r.factory_calls,0)

    def test_fake_lease_or_store_is_rejected_without_factory(self):
        for changes in ({'checked_lease':lambda s,c:True},{'store':object()},{'domain':None}):
            with self.assertRaises(m.Hold):self.r.new_provider(**changes)
        self.assertEqual(self.r.factory_calls,0)

    def test_missing_domain_evidence_is_zero_connect_zero_dispatch(self):
        self.r.domain.denied = True
        with self.assertRaises(m.Hold):self.r.arm()
        self.assertEqual((self.r.factory_calls,self.r.wire.calls),(0,[]))

    def test_bad_capabilities_are_zero_factory_before_import(self):
        bads = [('expires_at',0),('expires_at',float('inf')),('scope_digest','0'*64),('transaction_id','wrong'),
                ('platform_digest','0'*64),('manager_owner',':9.99'),('uid',True),('boot_id','wrong-boot'),
                ('actions',()),('epoch','bad'),('unit_exclusive',False),('idle',False),('proof_id','bad')]
        for bad in bads:
            with self.subTest(bad=bad):
                r = Rig()
                try:
                    r.domain.bad = bad
                    with self.assertRaises(m.Hold):r.arm()
                    self.assertEqual((r.factory_calls,r.wire.calls),(0,[]))
                finally:r.close()

    def test_manager_wide_reload_scope_missing_is_zero_factory(self):
        self.r.domain.bad = ('manager_reload_exclusive',False)
        with self.assertRaises(m.Hold):self.r.arm('reload')
        self.assertEqual(self.r.factory_calls,0)

    def test_released_real_lease_prevents_domain_arm_and_factory(self):
        r=self.r;r.c.ports.release(r.scope,r.call('release'),r.c.lease)
        with self.assertRaises(m.Hold):r.arm()
        self.assertEqual((r.factory_calls,r.domain.issued),(0,0))

    def test_subscription_and_identity_ack_precede_arm(self):
        r=self.r;r.arm()
        self.assertEqual([x[0] for x in r.wire.calls],['connect','GetNameOwner','GetConnectionUnixUser','AddMatch','AddMatch','Subscribe'])
        self.assertTrue(r.armed.monitoring_ready)
        self.assertEqual(r.s.store.read(r.scope,r.call_value),())

    def test_bad_subscribe_or_peer_identity_does_not_arm(self):
        for fault in ['bad_subscribe','peer']:
            r=Rig()
            try:
                if fault=='peer':r.wire.peer_uid=-1
                else:r.wire.mode=fault
                with self.assertRaises(m.Hold):r.arm()
                self.assertEqual([x for x in r.wire.calls if x[0] in {'Reload','RestartUnit'}],[])
            finally:r.close()

    def test_durable_intent_is_mandatory_before_dispatch(self):
        r=self.r;r.arm()
        with self.assertRaises(m.Hold):r.send()
        self.assertEqual([x for x in r.wire.calls if x[0]=='RestartUnit'],[])

    def test_restart_early_signals_exact_causal_and_durable_settlement(self):
        r=self.r;r.arm();pending=r.durable();result=r.send()
        self.assertEqual(result,m.CommandResult(0,b''))
        proof=r.complete()
        self.assertEqual((proof.job_id,proof.action,proof.coalesced),(42,'restart',False))
        self.assertEqual(r.domain.causal.nonce,r.i.nonce)
        self.assertEqual(r.domain.causal.request_serial,r.domain.causal.reply_serial)
        self.assertEqual(r.s.store.read(r.scope,r.call_value),(pending,))
        # C4b, not the witness, owns the durable settled ACK.
        done=replace(pending,phase='settled',after_digest=m.fingerprint(r.after()),correlation=proof)
        r.s.store.commit(r.scope,r.call_value,(pending,),(done,))
        self.assertEqual(r.s.store.read(r.scope,r.call_value),r.provider.records)

    def test_reload_requires_reloading_true_false_and_no_job(self):
        r=self.r;r.arm('reload');r.durable();r.send();proof=r.complete()
        self.assertEqual((proof.action,proof.job_id),('reload',None))

    def test_wire_faults_persist_uncertain_and_do_not_reacquire(self):
        modes=['send_exception','timeout','cancel','wrong_serial','wrong_reply_sender','reply_fd','wrong_signature',
               'wrong_path','wrong_sender','wrong_unit','duplicate','reversed','coalesced_no_job_new',
               'wrong_job_id','job_failure','overflow','disconnected','owner_change']
        for mode in modes:
            with self.subTest(mode=mode):
                r=Rig()
                try:
                    r.arm();r.durable();r.wire.mode=mode
                    with self.assertRaisesRegex(m.Hold,'^dbus_dispatch_uncertain$'):r.send()
                    catalog=r.s.catalog.read_text()
                    self.assertTrue('uncertain' in catalog or '"phase":"intent"' in catalog)
                    self.assertNotIn('DO_NOT_EXPOSE',str(r.provider.hold))
                    with self.assertRaises(m.Hold):r.send()
                    self.assertEqual(len([x for x in r.wire.calls if x[0]=='RestartUnit']),1)
                finally:r.close()

    def test_event_during_durable_commit_is_not_current_request(self):
        r=self.r;r.arm();r.durable();r.wire.events.append(r.wire.signal('JobNew',(42,m.JOB_PREFIX+'42',m.UNIT),'uos'))
        with self.assertRaises(m.Hold):r.send()
        self.assertFalse(any(x[0]=='RestartUnit' for x in r.wire.calls))

    def test_revoked_domain_after_arm_never_dispatches(self):
        r=self.r;r.arm();r.durable();r.domain.revoked=True
        with self.assertRaises(m.Hold):r.send()
        self.assertFalse(any(x[0]=='RestartUnit' for x in r.wire.calls))

    def test_wrong_or_coalesced_independent_settlement_is_hold(self):
        for bad in [('causal_digest','0'*64),('domain_proof_id','0'*64),('epoch','0'*64),('exclusive',False),('coalesced',True),('settled',False),('proof_id','bad')]:
            r=Rig()
            try:
                r.arm();r.durable();r.send();r.domain.settlement=bad
                with self.assertRaises(m.Hold):r.complete()
                self.assertEqual(r.provider.records,())
            finally:r.close()

    def test_same_sha_does_not_replace_invocation_proof(self):
        r=self.r;r.arm();r.durable();r.send()
        with self.assertRaises(m.Hold):r.complete(r.before)

    def test_extra_event_after_settlement_observation_rejected(self):
        r=self.r;r.arm();r.durable();r.send();r.wire.events.append(r.wire.signal('Reloading',(True,),'b'))
        with self.assertRaises(m.Hold):r.complete()

    def test_manager_takeover_during_independent_completion_is_latched(self):
        r=self.r;r.arm();r.durable();r.send()
        r.domain.settle_hook=lambda:r.wire.events.append(m.Signal(m.BROKER,m.BROKER_PATH,m.BROKER,'NameOwnerChanged','sss',
                                                                 (m.SERVICE,r.b.manager_owner,':9.99')))
        with self.assertRaises(m.Hold):r.complete()
        self.assertEqual(r.provider.records,())

    def test_process_context_change_never_opens_connection(self):
        r=self.r;r.provider.pid+=1
        with self.assertRaises(m.Hold):r.arm()
        self.assertEqual((r.factory_calls,r.domain.issued),(0,0))

    def test_deadline_extension_and_nonce_replay_rejected(self):
        r=self.r;r.arm();r.durable();r.send()
        with self.assertRaises(m.Hold):r.provider.complete(r.scope,replace(r.call_value,deadline=r.call_value.deadline+1),r.i,r.armed,r.before,r.after())

    def test_settled_rows_ack_and_nonce_replay_rejected_before_send(self):
        r=self.r;r.arm();pending=r.durable();r.send();after=r.after();proof=r.complete(after)
        row=replace(pending,phase='settled',after_digest=m.fingerprint(after),correlation=proof)
        r.s.store.commit(r.scope,r.call_value,(pending,),(row,))
        replay=replace(r.i,before_digest=m.fingerprint(after))
        with self.assertRaises(m.Hold):r.provider.arm(r.scope,r.call_value,replay,after)
        self.assertEqual(len([x for x in r.wire.calls if x[0]=='RestartUnit']),1)

    def test_domain_epoch_change_after_settled_ack_is_not_new_session_authority(self):
        r=self.r;r.arm();pending=r.durable();r.send();after=r.after();proof=r.complete(after)
        row=replace(pending,phase='settled',after_digest=m.fingerprint(after),correlation=proof)
        r.s.store.commit(r.scope,r.call_value,(pending,),(row,))
        r.domain.bad=('epoch','0'*64)
        new=replace(r.i,nonce='b'*64,before_digest=m.fingerprint(after))
        with self.assertRaises(m.Hold):r.provider.arm(r.scope,r.call_value,new,after)
        self.assertEqual(r.factory_calls,1)

    def test_endpoint_replacement_refuses_before_factory(self):
        r=self.r
        os.chmod(r.b.bus.path,0o666)
        with self.assertRaises(m.Hold):r.arm()
        self.assertEqual(r.factory_calls,0)

    def test_store_association_cannot_be_replaced_by_another_lease(self):
        other=Rig()
        try:
            with self.assertRaises(m.Hold):self.r.new_provider(store=other.s.store)
            self.assertEqual(self.r.factory_calls,0)
        finally:other.close()

    def test_wrong_completion_scope_or_intent_does_not_settle(self):
        r=self.r;r.arm();r.durable();r.send()
        with self.assertRaises(m.Hold):r.provider.complete(r.scope,r.call_value,replace(r.i,nonce='b'*64),r.armed,r.before,r.after())

    def test_owner_change_observation_latches_even_return_to_old_owner(self):
        r=self.r;r.arm();r.durable();r.wire.mode='owner_change'
        with self.assertRaises(m.Hold):r.send()
        r.wire.mode=None;r.wire.events.clear()
        with self.assertRaises(m.Hold):r.send()
        self.assertTrue(r.wire.closed)

    def test_same_deadline_in_every_exchange(self):
        r=self.r;r.arm();r.durable();r.send();r.complete()
        self.assertEqual({x[-1] for x in r.wire.calls},{r.call_value.deadline})

    def test_method_and_decoded_data_limits(self):
        self.assertFalse(m._request_allowed(':1.7',m.MANAGER,m.SERVICE+'.Manager','CancelJob','u',(42,)))
        self.assertFalse(m._request_allowed(':1.7',m.MANAGER,m.SERVICE+'.Manager','RestartUnit','ss',('other.service','fail')))
        with self.assertRaises(m.Hold):m._shape(('x'*65537,))
        with self.assertRaises(m.Hold):m._shape(tuple(range(65)))

    def test_never_imports_third_party_for_denied_g0(self):
        original=builtins.__import__
        def guarded(name,*args,**kwargs):
            if name.startswith('dbus_fast'):raise AssertionError('G0 import forbidden')
            return original(name,*args,**kwargs)
        r=self.r;r.domain.denied=True
        with patch('builtins.__import__',side_effect=guarded):
            with self.assertRaises(m.Hold):r.arm()
        self.assertEqual(r.factory_calls,0)


class AdapterWithFakeLibraryTests(unittest.TestCase):
    """Exercise adapter scheduling/wire conversion without importing a real lib."""
    def setUp(self):
        self.module=types.ModuleType('dbus_fast')
        self.aio=types.ModuleType('dbus_fast.aio')
        self.kind=types.SimpleNamespace(METHOD_RETURN=2,ERROR=3,SIGNAL=4)
        outer=self
        class FakeMessage:
            def __init__(self,**values):
                self.__dict__.update(values)
                hook=getattr(outer,'prepare_hook',None)
                if hook and values.get('member')=='RestartUnit':hook()
        class FakeBus:
            def __init__(self,**values):
                self.values=values;self.serial=0;self._disconnected=False
                self._sock=types.SimpleNamespace(getsockopt=lambda *args:struct.pack('3i',1,os.geteuid(),os.getegid()))
                self.unique_name=':1.900';self.pending={};self.delivered=[];self.control_calls=[];self.last_reply=None
                outer.bus=self
            def add_message_handler(self,callback):self.handler=callback
            def deliver(self,reply):
                self.delivered.append((reply.reply_serial,reply.sender,len(reply.unix_fds)))
                self.handler(reply)  # Same order as pinned library: user callback, then serial routing.
                future=self.pending.pop(reply.reply_serial,None)
                if future is not None and not future.done():future.set_result(reply)
            async def connect(self):
                serial=self.next_serial()
                self.deliver(FakeMessage(reply_serial=serial,sender=m.BROKER,signature='s',body=[self.unique_name],
                                         unix_fds=[],message_type=2,destination=self.unique_name))
                return self
            def next_serial(self):
                self.serial+=1
                hook=getattr(outer,'serial_hook',None)
                if hook:hook()
                return self.serial
            async def call(self,msg):
                self.last=msg
                future=asyncio.get_running_loop().create_future();self.pending[msg.serial]=future
                body=[];signature=''
                if msg.member=='GetNameOwner':signature='s';body=[getattr(outer,'manager_owner',':1.7')]
                if msg.member=='GetConnectionUnixUser':signature='u';body=[os.geteuid()]
                if msg.member=='RestartUnit':signature='o';body=[m.JOB_PREFIX+'42']
                reply=FakeMessage(reply_serial=msg.serial,sender=msg.destination,signature=signature,body=body,
                                  unix_fds=[],message_type=2,destination=self.unique_name)
                if msg.member in {'RestartUnit','Reload'}:
                    self.control_calls.append((msg.member,msg.serial,id(asyncio.current_task())))
                    mode=getattr(outer,'reply_fault',None)
                    if mode:
                        bad=dict(reply.__dict__)
                        if mode=='wrong_serial':bad['reply_serial']=msg.serial+999
                        if mode=='wrong_sender':bad['sender']=':9.99'
                        if mode=='fd':bad['unix_fds']=[99]
                        if mode=='wrong_signature':bad.update(signature='s',body=['wrong'])
                        if mode=='error':bad['message_type']=3
                        self.deliver(FakeMessage(**bad))
                    self.deliver(reply)
                    # Real-shaped manager signals let the old implementation complete;
                    # wrong-frame tests therefore cannot pass through an unrelated gate.
                    if msg.member=='RestartUnit':
                        for member,sig,values in [('JobNew','uos',[42,m.JOB_PREFIX+'42',m.UNIT]),
                                                  ('JobRemoved','uoss',[42,m.JOB_PREFIX+'42',m.UNIT,'done'])]:
                            self.handler(FakeMessage(message_type=4,sender=msg.destination,path=m.MANAGER,
                                                     interface=m.SERVICE+'.Manager',member=member,signature=sig,
                                                     body=values,unix_fds=[]))
                    self.last_reply=reply
                else:self.deliver(reply)
                return await future
            def disconnect(self):self._disconnected=True
            async def wait_for_disconnect(self):return None
        self.module.Message=FakeMessage;self.module.MessageType=self.kind;self.aio.MessageBus=FakeBus
        self.modules=patch.dict(sys.modules,{'dbus_fast':self.module,'dbus_fast.aio':self.aio})
        self.modules.start();self.addCleanup(self.modules.stop)
        self.version=patch('scripts.home_release_dbus.importlib.metadata.version',return_value='5.2.0')
        self.version.start();self.addCleanup(self.version.stop)
        self.t=m.FastTransport(None,time.monotonic);self.addCleanup(self.t.close)

    def test_owned_loop_exact_explicit_address_no_fds_and_request_conversion(self):
        end=time.monotonic()+2
        self.assertEqual(self.t.open('unix:path=/owned-fixture/socket',end),os.geteuid())
        self.assertEqual(self.bus.values['bus_address'],'unix:path=/owned-fixture/socket')
        self.assertFalse(self.bus.values['negotiate_unix_fd'])
        self.assertGreater(self.bus.values['auth_timeout'],0)
        serial=self.t.next_serial(end)
        reply=self.t.exchange(':1.7',m.MANAGER,m.SERVICE+'.Manager','Reload','',(),serial,end)
        self.assertEqual(reply,m.Reply(serial,':1.7','',()))
        self.assertEqual((self.bus.last.member,self.bus.last.serial),('Reload',serial))
        self.t.close();self.assertFalse(self.t.thread.is_alive())

    def test_finite_incoming_queue_overflow_latches_transport_hold(self):
        self.t.open('unix:path=/owned-fixture/socket',time.monotonic()+2)
        event=types.SimpleNamespace(message_type=4,sender=':1.7',path=m.MANAGER,interface=m.SERVICE+'.Manager',
                                    member='Reloading',signature='b',body=[True],unix_fds=[])
        for _ in range(m.MAX_EVENTS+1):self.bus.handler(event)
        self.assertEqual(self.t.events.qsize(),m.MAX_EVENTS)
        with self.assertRaises(m.Hold):self.t.poll(time.monotonic()+1,False)

    def test_decoded_fd_and_large_body_reject_before_queue(self):
        self.t.open('unix:path=/owned-fixture/socket',time.monotonic()+2)
        event=types.SimpleNamespace(message_type=4,sender=':1.7',path=m.MANAGER,interface=m.SERVICE+'.Manager',
                                    member='Reloading',signature='b',body=[True],unix_fds=[1])
        self.bus.handler(event)
        with self.assertRaises(m.Hold):self.t.poll(time.monotonic()+1,False)
        self.assertEqual(self.t.events.qsize(),0)

    def test_expired_adapter_budget_does_not_execute_coroutine(self):
        ran=[]
        async def never():ran.append(True)
        with self.assertRaises(m.Hold):self.t._wait(never(),time.monotonic()-1)
        self.assertEqual(ran,[])


class PreparationBoundaryRepairTests(unittest.TestCase):
    def test_factory_cancel_or_revocation_is_zero_open_and_rpc(self):
        for change in ('cancel','revoke'):
            with self.subTest(change=change):
                r=Rig()
                try:
                    def factory(bindings,clock):
                        r.factory_calls+=1
                        if change=='cancel':r.cancel=True
                        else:r.domain.revoked=True
                        return r.wire
                    r.provider.factory=factory
                    with self.assertRaises(m.Hold):r.arm()
                    self.assertEqual(r.factory_calls,1)
                    self.assertEqual(r.wire.calls,[], 'no open or RPC after completed preparation lost authority')
                    with self.assertRaises(m.Hold):r.arm()
                    self.assertEqual(r.factory_calls,1)
                finally:r.close()

    def test_serial_preparation_cancel_or_revocation_is_zero_control_exchange(self):
        for change in ('cancel','revoke'):
            with self.subTest(change=change):
                r=Rig()
                try:
                    r.arm();r.durable();original=r.wire.next_serial;prepared=[]
                    def serial(deadline):
                        value=original(deadline);prepared.append(value)
                        if change=='cancel':r.cancel=True
                        else:r.domain.revoked=True
                        return value
                    r.wire.next_serial=serial
                    with self.assertRaises(m.Hold):r.send()
                    self.assertEqual(len(prepared),1)
                    self.assertFalse(any(x[0] in {'Reload','RestartUnit'} for x in r.wire.calls))
                    self.assertIn('"phase":',r.s.catalog.read_text())
                    self.assertTrue('"phase":"intent"' in r.s.catalog.read_text()
                                    or '"phase":"uncertain"' in r.s.catalog.read_text())
                    with self.assertRaises(m.Hold):r.send()
                    self.assertEqual(len(prepared),1)
                finally:r.close()


class ReplyCallbackRepairTests(unittest.TestCase):
    """Route every reply through actual _message, then pinned-library-style lookup."""
    def setUp(self):
        AdapterWithFakeLibraryTests.setUp(self)
        self.t.close()
        self.r=Rig();self.addCleanup(self.r.close)
        self.manager_owner=self.r.b.manager_owner
        def factory(bindings,clock):
            self.r.factory_calls+=1
            self.t=m.FastTransport(bindings,clock)
            return self.t
        self.r.provider.factory=factory

    def test_legitimate_hello_broker_identity_and_subscription_acks(self):
        self.r.arm()
        self.assertTrue(self.r.armed.monitoring_ready)
        self.assertIsNone(self.t.error)
        self.assertEqual(self.bus.delivered[0][1],m.BROKER)
        self.assertEqual(len(self.bus.delivered),6)  # Hello, owner/uid, two AddMatch, Subscribe.

    def test_wrong_serial_then_correct_same_pending_call_is_permanent_hold(self):
        r=self.r;r.arm();r.durable();self.reply_fault='wrong_serial';correlation=None
        try:r.send();correlation=r.complete()
        except m.Hold:pass
        self.assertEqual(len(self.bus.control_calls),1)
        original_serial=self.bus.control_calls[0][1]
        self.assertEqual([x[0] for x in self.bus.delivered[-2:]],[original_serial+999,original_serial])
        self.assertIsNotNone(self.t.error, 'actual low-level callback must retain the anomalous frame')
        self.assertIsNone(correlation)
        self.assertEqual(r.provider.records,())
        self.assertTrue('"phase":"intent"' in r.s.catalog.read_text()
                        or '"phase":"uncertain"' in r.s.catalog.read_text())
        with self.assertRaises(m.Hold):r.send()
        self.assertEqual(len(self.bus.control_calls),1)

    def test_wrong_sender_fd_signature_and_error_frames_latch_in_actual_callback(self):
        # Separate test-local sessions, never a real library/bus qualification group.
        for fault in ('wrong_sender','fd','wrong_signature','error'):
            with self.subTest(fault=fault):
                r=Rig()
                try:
                    def factory(bindings,clock):
                        self.t=m.FastTransport(bindings,clock)
                        return self.t
                    r.provider.factory=factory;r.arm();r.durable();self.reply_fault=fault
                    with self.assertRaises(m.Hold):r.send()
                    self.assertIsNotNone(self.t.error)
                    self.assertEqual(len(self.bus.control_calls),1)
                    self.assertGreaterEqual(len(self.bus.delivered),8)
                    with self.assertRaises(m.Hold):r.send()
                    self.assertEqual(len(self.bus.control_calls),1)
                finally:r.close();self.reply_fault=None

    def test_completed_serial_duplicate_through_callback_blocks_completion_and_next_send(self):
        r=self.r;r.arm();r.durable();r.send()
        response=self.bus.last_reply
        async def deliver_duplicate():self.bus.deliver(response)
        try:self.t._wait(deliver_duplicate(),r.call_value.deadline)
        except m.Hold:pass
        self.assertIsNotNone(self.t.error)
        with self.assertRaises(m.Hold):r.complete()
        self.assertEqual(r.provider.records,())
        with self.assertRaises(m.Hold):r.send()
        self.assertEqual(len(self.bus.control_calls),1)

    def test_scheduled_message_preparation_revocation_is_zero_actual_call(self):
        for change in ('cancel','revoke'):
            with self.subTest(change=change):
                r=Rig()
                try:
                    def factory(bindings,clock):
                        self.t=m.FastTransport(bindings,clock)
                        return self.t
                    r.provider.factory=factory;r.arm();r.durable()
                    def change_authority():
                        if change=='cancel':r.cancel=True
                        else:r.domain.revoked=True
                    self.prepare_hook=change_authority
                    with self.assertRaises(m.Hold):r.send()
                    self.assertEqual(self.bus.control_calls,[])
                    with self.assertRaises(m.Hold):r.send()
                finally:r.close();self.prepare_hook=None

    def test_reply_profile_history_budget_is_finite_without_eviction(self):
        r=self.r;r.arm()
        while len(self.t._profiles)<m.MAX_REPLY_PROFILES:
            serial=self.t.next_serial(r.call_value.deadline)
            reply=self.t.exchange(m.BROKER,m.BROKER_PATH,m.BROKER,'GetConnectionUnixUser','s',
                                  (r.b.manager_owner,),serial,r.call_value.deadline)
            self.assertEqual(reply.signature,'u')
        self.assertEqual(len(self.t._received),m.MAX_REPLY_PROFILES)
        delivered=len(self.bus.delivered)
        serial=self.t.next_serial(r.call_value.deadline)
        with self.assertRaises(m.Hold):
            self.t.exchange(m.BROKER,m.BROKER_PATH,m.BROKER,'GetConnectionUnixUser','s',
                            (r.b.manager_owner,),serial,r.call_value.deadline)
        self.assertEqual(len(self.bus.delivered),delivered)
        self.assertEqual(len(self.t._profiles),m.MAX_REPLY_PROFILES)
        self.assertIsNotNone(self.t.error)


if __name__=='__main__':unittest.main()
