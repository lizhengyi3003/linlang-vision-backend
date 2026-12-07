"""NP1 own temporary Linux fs + actual reviewed C4a lease, never HOME."""
from dataclasses import asdict, replace
import errno
import json
import os
from pathlib import Path
import stat
import threading
import unittest
from unittest.mock import patch

from scripts import home_release_store as m
from scripts.home_release_transaction import scope_fingerprint, UNIT
from test_home_release_posix import Rig as PosixRig, directory


class Rig:
    def __init__(self, open_store=True, c=None, history=()):
        self.c = c or PosixRig()
        self.store = None
        self.c.start()
        self.guard = m.bind_checked_guard(self.c.ports, self.c.lease, self.c.scope, self.call())
        self.path = self.c.lock.parent / m.NAMESPACE
        self.path.mkdir(mode=0o700)
        self.catalog = self.path / m.CATALOG
        self.namespace_id, self.epoch, self.platform = '4'*64, '5'*64, '6'*64
        self.history = history
        self.write_initial()
        if open_store:
            self.open()

    def call(self, stage='reload'):
        return self.c.call(stage)

    def document(self, records=()):
        s = self.c.scope
        return {'version':1, 'c4a_blob':m.REVIEWED_C4A_BLOB, 'installation_id':s.installation_id,
                'control_source_sha':s.control_source_sha,'scope_digest':scope_fingerprint(s),
                'transaction_id':self.c.txid,'transaction_context_digest':self.guard.transaction_context_digest,
                'boot_epoch':self.c.binding.boot_epoch,
                'lock_identity':s.lock_identity,'namespace_id':self.namespace_id,'active_epoch':self.epoch,
                'platform_digest':self.platform,
                'predecessor':None if self.guard.predecessor is None else asdict(self.guard.predecessor),
                'history':[asdict(x) for x in self.history],'unresolved':[],
                'records':[asdict(x) for x in records]}

    def repin(self):
        info = self.catalog.lstat()
        pin = m.FilePin(str(self.catalog),info.st_dev,info.st_ino,info.st_uid,
                        stat.S_IMODE(info.st_mode),m.digest(self.catalog.read_bytes()))
        self.bindings = m.StoreBindings(directory(self.path),pin,self.namespace_id,self.epoch,
                                        self.platform,self.history)

    def write_initial(self, document=None):
        self.catalog.write_bytes(m.canonical(document if document is not None else self.document()))
        self.catalog.chmod(0o600)
        self.repin()

    def open(self):
        self.store = m.OperationStore(self.bindings,self.guard,self.call())
        return self.store

    def intent(self, action='reload', number=1):
        i = m.OperationIntent(self.c.txid,scope_fingerprint(self.c.scope),self.platform,
                              f'{number:064x}',action,'1'*64,self.c.scope.candidate_loaded,
                              self.call(action).deadline)
        a = m.Armed(m.fingerprint(i),':1.7','fixture-boot',True,True,'2'*64)
        return m.OperationState(i,a,'intent',None,None)

    def settled(self, pending):
        i,a=pending.intent,pending.armed
        after='3'*64
        c=m.Correlation(m.fingerprint(i),m.fingerprint(a),i.before_digest,after,a.manager_owner,
                         a.boot_id,UNIT,i.action,True,True,False,42 if i.action=='restart' else None,'7'*64)
        return replace(pending,phase='settled',after_digest=after,correlation=c)

    def commit(self, old, new, stage='reload'):
        self.store.commit(self.c.scope,self.call(stage),old,new)

    def read(self):
        return self.store.read(self.c.scope,self.call())

    def close(self):
        if self.store is not None:self.store.close()
        self.c.close()


def prior_fixture():
    c=PosixRig();c.start();c.record('prepared');c.record('rolled_back')
    old=c.txid;terminal=m.digest(c.journal.read_bytes())
    archive=c.root/'fixture-prior-operation-index.json'
    archive.write_bytes(m.canonical({'fixture_only':True,'transaction_id':old,'terminal':terminal,'records':[]}))
    history=(m.PriorEpoch('a'*64,old,'rolled_back',terminal,m.digest(archive.read_bytes())),)
    c.ports.release(c.scope,c.call('release'),c.lease)
    c.window=replace(c.window,grant_id='np1-next-fixture-grant')
    c.binding=replace(c.binding,window=c.window)
    c.txid=m.digest((c.scope.installation_id+':'+c.window.grant_id).encode())
    c.ports=c.new_ports(binding=c.binding)
    return c,history


@unittest.skipUnless(os.name=='posix','NP1 needs Linux POSIX execution evidence')
class StoreTests(unittest.TestCase):
    def setUp(self):
        self.r=Rig();self.addCleanup(self.r.close)

    def test_real_lease_empty_read_and_complete_operation(self):
        r=self.r
        self.assertEqual(r.read(),())
        pending=r.intent();r.commit((),(pending,));self.assertEqual(r.read(),(pending,))
        done=r.settled(pending);r.commit((pending,),(done,))
        self.assertEqual(r.read(),(done,))
        doc=json.loads(r.catalog.read_bytes())
        self.assertEqual(doc['records'][0]['phase'],'settled')
        self.assertEqual(set(p.name for p in r.path.iterdir()),{m.CATALOG,m.CLAIM})

    def test_bridge_uses_actual_acquire_object_not_equal_copy(self):
        r=self.r
        with self.assertRaises(m.Hold):m.bind_checked_guard(r.c.ports,replace(r.c.lease),r.c.scope,r.call())
        with self.assertRaises(m.Hold):r.guard(r.c.scope,r.call())

    def test_bridge_missing_lease_or_pending_does_not_bind(self):
        for phase in ('missing','before_pending'):
            c=PosixRig()
            try:
                lease=None
                if phase=='before_pending':lease=c.ports.acquire(c.scope,c.call('acquire'))
                with self.assertRaises(m.Hold):m.bind_checked_guard(c.ports,lease,c.scope,c.call('bind'))
            finally:c.close()

    def test_fake_guard_and_capture_controls_do_not_prove_lease(self):
        r=self.r
        for guard in (lambda s,c:True,r.c.ports.capture_controls):
            with self.assertRaises(m.Hold):m.OperationStore(r.bindings,guard,r.call())

    def test_borrow_never_closes_or_reflocks_actual_lease_fd(self):
        r=self.r;fd=r.c.ports._lease_fd
        with patch('scripts.home_release_posix.fcntl.flock',side_effect=AssertionError('no_reflock')):
            self.assertEqual(r.read(),())
            pending=r.intent();r.commit((),(pending,))
            r.store.close()
            self.assertTrue(r.guard(r.c.scope,r.call()))
        self.assertEqual(f'{os.fstat(fd).st_dev}:{os.fstat(fd).st_ino}',r.c.scope.lock_identity)
        r.c.ports.release(r.c.scope,r.call('release'),r.c.lease)
        with self.assertRaises(OSError):os.fstat(fd)

    def test_release_or_wrong_call_latches_guard(self):
        r=self.r;r.c.ports.release(r.c.scope,r.call('release'),r.c.lease)
        with self.assertRaises(m.Hold):r.read()
        with self.assertRaises(m.Hold):m.bind_checked_guard(r.c.ports,r.c.lease,r.c.scope,r.call())

    def test_fork_closes_only_child_anchors_and_parent_lease_stays_valid(self):
        r=self.r;read,write=os.pipe2(os.O_CLOEXEC);pid=os.fork()
        if pid==0:
            try:
                os.close(read)
                try:r.read();result=b'BAD'
                except m.Hold:result=b'HOLD' if not r.store._fds else b'LEAK'
                os.write(write,result)
            finally:os._exit(0)
        os.close(write)
        try:self.assertEqual(os.read(read,100),b'HOLD')
        finally:os.close(read)
        self.assertEqual(os.waitpid(pid,0)[1],0)
        self.assertEqual(r.read(),())
        self.assertTrue(r.guard(r.c.scope,r.call()))

    def test_index_does_not_enter_c4a_journal_directory(self):
        r=self.r;p=r.intent();r.commit((),(p,))
        self.assertEqual(list(r.c.journal.parent.iterdir()),[])
        r.c.record('prepared')
        self.assertTrue(r.guard(r.c.scope,r.call()))
        self.assertEqual(r.read(),(p,))

    def test_wrong_old_tuple_is_zero_replace_and_permanent_hold(self):
        r=self.r;data=r.catalog.read_bytes()
        with patch.object(m.os,'replace',wraps=os.replace) as replace_fn:
            with self.assertRaises(m.Hold):r.commit((r.intent(),),(r.intent(),r.intent(number=2)))
            self.assertEqual(replace_fn.call_count,0)
        self.assertEqual(r.catalog.read_bytes(),data)
        with self.assertRaises(m.Hold):r.read()

    def test_no_rewrite_rewind_or_drop_of_record_prefix(self):
        for bad in ('noop','drop','rewrite','skip_intent','duplicate_nonce'):
            r=Rig()
            try:
                p=r.intent();r.commit((),(p,));done=r.settled(p);r.commit((p,),(done,))
                new={'noop':(done,),'drop':(),'rewrite':(p,),'skip_intent':(done,r.settled(r.intent(number=2))),
                     'duplicate_nonce':(done,r.intent())}[bad]
                with self.assertRaises(m.Hold):r.commit((done,),new)
            finally:r.close()

    def test_uncertain_is_persisted_then_disables_all_following_calls(self):
        r=self.r;p=r.intent();r.commit((),(p,))
        r.commit((p,),(replace(p,phase='uncertain'),))
        self.assertEqual(json.loads(r.catalog.read_bytes())['records'][0]['phase'],'uncertain')
        with self.assertRaises(m.Hold):r.read()
        with self.assertRaises(m.Hold):r.commit((p,),(r.settled(p),))

    def test_four_operations_and_no_fifth(self):
        r=self.r;rows=()
        for n,stage in enumerate(('reload','restart','rollback.reload','rollback.restart'),1):
            p=r.intent(stage.split('.')[-1],n);r.commit(rows,rows+(p,),stage)
            done=rows+(r.settled(p),);r.commit(rows+(p,),done,stage);rows=done
        self.assertEqual(r.read(),rows)
        with self.assertRaises(m.Hold):r.commit(rows,rows+(r.intent(number=5),))

    def test_short_write_progress_is_completed_without_premature_ack(self):
        r=self.r;original=os.write;writes=[]
        def short(fd,data):
            writes.append(len(data));return original(fd,data[:max(1,len(data)//2)])
        with patch.object(m.os,'write',side_effect=short):r.commit((),(r.intent(),))
        self.assertGreater(len(writes),1)
        self.assertEqual(len(r.read()),1)

    def test_zero_write_enospc_and_post_write_exception_retain_evidence(self):
        for mode in ('zero','enospc','after_write'):
            r=Rig();old=r.catalog.read_bytes();original=os.write
            try:
                def fail(fd,data):
                    if mode=='zero':return 0
                    if mode=='enospc':raise OSError(errno.ENOSPC,'DO_NOT_LEAK')
                    original(fd,data);raise OSError('DO_NOT_LEAK')
                with patch.object(m.os,'write',side_effect=fail):
                    with self.assertRaisesRegex(m.Hold,'^store_hold$'):r.commit((),(r.intent(),))
                self.assertEqual(r.catalog.read_bytes(),old)
                self.assertTrue(any(p.name.startswith('pending-') for p in r.path.iterdir()))
                with self.assertRaises(m.Hold):r.read()
            finally:r.close()

    def test_fsync_order_and_exact_ack_readback(self):
        r=self.r;events=[];fsync=os.fsync;replace_fn=os.replace
        def sync(fd):events.append('dir' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file');return fsync(fd)
        def replace_file(*a,**kw):events.append('replace');return replace_fn(*a,**kw)
        with patch.object(m.os,'fsync',side_effect=sync),patch.object(m.os,'replace',side_effect=replace_file):
            r.commit((),(r.intent(),))
        self.assertEqual(events,['file','replace','dir'])
        self.assertEqual(len(r.read()),1)

    def test_fsync_before_and_after_effect_faults_never_ack(self):
        for kind in ('file','dir'):
            for after in (False,True):
                r=Rig();fsync=os.fsync
                try:
                    def fail(fd):
                        is_dir=stat.S_ISDIR(os.fstat(fd).st_mode)
                        if is_dir==(kind=='dir'):
                            if after:fsync(fd)
                            raise OSError('DO_NOT_LEAK')
                        return fsync(fd)
                    with patch.object(m.os,'fsync',side_effect=fail):
                        with self.assertRaises(m.Hold):r.commit((),(r.intent(),))
                    with self.assertRaises(m.Hold):r.read()
                    if kind=='file':self.assertTrue(any(p.name.startswith('pending-') for p in r.path.iterdir()))
                    else:self.assertEqual(len(json.loads(r.catalog.read_bytes())['records']),1)
                finally:r.close()

    def test_replace_before_after_effect_and_readback_failures_hold(self):
        for mode in ('before','after','readback'):
            r=Rig();real=os.replace;read_file=r.store._read_file
            try:
                def replace_file(*a,**kw):
                    if mode=='before':raise OSError('DO_NOT_LEAK')
                    result=real(*a,**kw)
                    if mode=='after':raise OSError('DO_NOT_LEAK')
                    return result
                calls=0
                def read(name,call):
                    nonlocal calls
                    if name==m.CATALOG:
                        calls+=1
                        if mode=='readback' and calls==3:raise OSError('DO_NOT_LEAK')
                    return read_file(name,call)
                with patch.object(m.os,'replace',side_effect=replace_file),patch.object(r.store,'_read_file',side_effect=read):
                    with self.assertRaises(m.Hold):r.commit((),(r.intent(),))
                with self.assertRaises(m.Hold):r.read()
                if mode!='before':self.assertEqual(len(json.loads(r.catalog.read_bytes())['records']),1)
            finally:r.close()

    def test_initial_bad_ancestor_and_later_relaxed_ancestor_latch_hold(self):
        for initial in (False,True):
            r=Rig(open_store=not initial)
            try:
                r.c.root.chmod(0o777)
                with self.assertRaises(m.Hold):r.open() if initial else r.commit((),(r.intent(),))
                r.c.root.chmod(0o700)
                with self.assertRaises(m.Hold):r.guard(r.c.scope,r.call())
                self.assertEqual(set(p.name for p in r.path.iterdir()),{m.CATALOG} if initial else {m.CATALOG,m.CLAIM})
            finally:r.c.root.chmod(0o700);r.close()

    def test_lock_replacement_then_original_return_does_not_regrant(self):
        r=self.r;old=r.c.lock.with_name('saved.lock');r.c.lock.rename(old);r.c.lock.touch(mode=0o600)
        with self.assertRaises(m.Hold):r.read()
        r.c.lock.unlink();old.rename(r.c.lock)
        with self.assertRaises(m.Hold):r.read()
        with self.assertRaises(m.Hold):m.bind_checked_guard(r.c.ports,r.c.lease,r.c.scope,r.call())

    def test_foreign_catalog_a_b_a_and_namespace_replacement_hold(self):
        r=self.r;old=r.c.root/'saved-catalog';r.catalog.rename(old);r.catalog.write_bytes(old.read_bytes());r.catalog.chmod(0o600)
        with self.assertRaises(m.Hold):r.read()
        r.catalog.unlink();old.rename(r.catalog)
        with self.assertRaises(m.Hold):r.read()
        r2=Rig()
        try:
            renamed=r2.path.with_name('saved-namespace');r2.path.rename(renamed);r2.path.mkdir(mode=0o700)
            with self.assertRaises(m.Hold):r2.read()
            r2.path.rmdir();renamed.rename(r2.path)
            with self.assertRaises(m.Hold):r2.read()
        finally:r2.close()

    def test_inplace_content_return_keeps_observed_hold(self):
        r=self.r;old=r.catalog.read_bytes();r.catalog.write_bytes(b'{}')
        with self.assertRaises(m.Hold):r.read()
        r.catalog.write_bytes(old)
        with self.assertRaises(m.Hold):r.read()

    def test_constructor_rejects_links_fifo_and_residue(self):
        for mode in ('symlink','hardlink','fifo','residue','missing'):
            r=Rig(open_store=False)
            try:
                if mode=='residue':(r.path/'pending-old.json').write_bytes(b'not permission')
                elif mode=='hardlink':os.link(r.catalog,r.c.root/'other-link')
                else:
                    old=r.c.root/'saved-catalog';r.catalog.rename(old)
                    if mode=='symlink':r.catalog.symlink_to(old)
                    elif mode=='fifo':os.mkfifo(r.catalog,0o600)
                    else:old.unlink()
                with self.assertRaises(m.Hold):r.open()
            finally:r.close()

    def test_matching_new_pin_cannot_approve_wrong_scope_epoch_or_unresolved(self):
        for key,value in (('scope_digest','a'*64),('active_epoch','a'*64),('transaction_id','a'*64),
                          ('namespace_id','a'*64),('unresolved',['prior-intent']),('predecessor',{'sha256':'a'*64}),
                          ('version',True)):
            r=Rig(open_store=False)
            try:
                doc=r.document();doc[key]=value;r.write_initial(doc)
                with self.assertRaises(m.Hold):r.open()
            finally:r.close()

    def test_nonempty_initial_records_rejected_even_with_matching_fresh_pin(self):
        for phase in ('intent','settled','uncertain'):
            r=Rig(open_store=False)
            try:
                p=r.intent();row=r.settled(p) if phase=='settled' else replace(p,phase=phase)
                r.write_initial(r.document((row,)))
                with self.assertRaises(m.Hold):r.open()
            finally:r.close()

    def test_new_tx_cannot_select_a_different_empty_namespace(self):
        r=Rig(open_store=False)
        try:
            other=r.path.with_name('other-tx-empty');other.mkdir(mode=0o700)
            fake=replace(r.bindings,namespace=directory(other),initial_catalog=replace(r.bindings.initial_catalog,path=str(other/m.CATALOG)))
            with self.assertRaises(m.Hold):m.OperationStore(fake,r.guard,r.call())
            self.assertFalse((other/m.CATALOG).exists())
        finally:r.close()

    def test_strict_invalid_json_and_size_with_matching_initial_pin(self):
        for raw in (b'{}',b'{"version":1,"version":1}',b'{"x":NaN}',b'x'*(m.MAX_BYTES+1)):
            r=Rig(open_store=False)
            try:
                r.catalog.write_bytes(raw);r.repin()
                with self.assertRaises(m.Hold):r.open()
            finally:r.close()

    def test_history_requires_terminal_status_and_real_predecessor(self):
        for outcome in ('intent','uncertain','committed'):
            r=Rig(open_store=False)
            try:
                r.history=(m.PriorEpoch('a'*64,'b'*64,outcome,'c'*64,'d'*64),)
                r.write_initial()
                with self.assertRaises(m.Hold):r.open()
            finally:r.close()

    def test_matching_actual_terminal_predecessor_and_approved_history(self):
        c,history=prior_fixture();r=Rig(c=c,history=history)
        try:
            self.assertEqual(r.read(),())
            self.assertEqual(r.guard.predecessor.transaction_id,history[-1].transaction_id)
            self.assertEqual(r.guard.predecessor.sha256,history[-1].c3_terminal_sha256)
            p=r.intent();r.commit((),(p,));self.assertEqual(r.read(),(p,))
        finally:r.close()

    def test_actual_predecessor_missing_or_wrong_index_links_are_rejected(self):
        for bad in ('missing','digest','transaction','outcome'):
            c,history=prior_fixture()
            if bad=='missing':history=()
            elif bad=='digest':history=(replace(history[0],c3_terminal_sha256='f'*64),)
            elif bad=='transaction':history=(replace(history[0],transaction_id='f'*64),)
            else:history=(replace(history[0],outcome='committed'),)
            r=Rig(open_store=False,c=c,history=history)
            try:
                with self.assertRaises(m.Hold):r.open()
            finally:r.close()

    def test_old_unfinished_c4a_journal_blocks_guard_before_any_store(self):
        c=PosixRig()
        try:
            c.start();c.record('prepared');c.ports.release(c.scope,c.call('release'),c.lease)
            c.ports=c.new_ports();c.lease=c.ports.acquire(c.scope,c.call('acquire'))
            self.assertTrue(c.ports.pending(c.scope,c.call('pending')))
            with self.assertRaises(m.Hold):m.bind_checked_guard(c.ports,c.lease,c.scope,c.call('bind'))
            self.assertFalse((c.lock.parent/m.NAMESPACE).exists())
        finally:c.close()

    def test_bridge_cannot_first_bind_after_prepared_record(self):
        c=PosixRig()
        try:
            c.start();c.record('prepared')
            with self.assertRaises(m.Hold):m.bind_checked_guard(c.ports,c.lease,c.scope,c.call('bind'))
        finally:c.close()

    def test_invalid_record_links_bool_job_and_overwrite_are_rejected(self):
        for mode in ('scope','platform','armed','deadline','stage','bool_job','bad_receipt'):
            r=Rig()
            try:
                p=r.intent(action='restart' if mode=='bool_job' else 'reload')
                if mode in ('bool_job','bad_receipt'):
                    stage=p.intent.action;r.commit((),(p,),stage);done=r.settled(p)
                    done=replace(done,correlation=replace(done.correlation,job_id=True) if mode=='bool_job'
                                 else replace(done.correlation,after_digest='a'*64))
                    with self.assertRaises(m.Hold):r.commit((p,),(done,),stage)
                else:
                    if mode=='scope':p=replace(p,intent=replace(p.intent,scope_digest='a'*64))
                    elif mode=='platform':p=replace(p,intent=replace(p.intent,platform_digest='a'*64))
                    elif mode=='armed':p=replace(p,armed=replace(p.armed,exclusive=False))
                    elif mode=='deadline':p=replace(p,intent=replace(p.intent,deadline=float('inf')))
                    with self.assertRaises(m.Hold):r.commit((),(p,),stage='restart' if mode=='stage' else 'reload')
            finally:r.close()

    def test_clock_expiry_and_wrong_call_do_not_create_staging(self):
        for wrong in ('expired','transaction','scope'):
            r=Rig()
            try:
                call=r.call();scope=r.c.scope
                if wrong=='expired':call=replace(call,deadline=r.c.clock.value)
                elif wrong=='transaction':call=replace(call,transaction_id='a'*64)
                else:scope=replace(scope,installation_id='foreign')
                with self.assertRaises(m.Hold):r.store.commit(scope,call,(),(r.intent(),))
                self.assertEqual(set(p.name for p in r.path.iterdir()),{m.CATALOG,m.CLAIM})
            finally:r.close()

    def test_one_store_per_actual_lease_cannot_rebind_empty_epoch(self):
        r=self.r
        with self.assertRaises(m.Hold):m.OperationStore(r.bindings,r.guard,r.call())
        with self.assertRaises(m.Hold):r.read()
        self.assertEqual(json.loads(r.catalog.read_bytes())['records'],[])

    def test_reentrant_call_cannot_ack_or_replace_catalog(self):
        r=self.r;old=r.catalog.read_bytes();write=os.write;called=False
        def reenter(fd,data):
            nonlocal called
            if not called:
                called=True
                with self.assertRaises(m.Hold):r.read()
            return write(fd,data)
        with patch.object(m.os,'write',side_effect=reenter):
            with self.assertRaises(m.Hold):r.commit((),(r.intent(),))
        self.assertEqual(r.catalog.read_bytes(),old)
        self.assertTrue(any(p.name.startswith('pending-') for p in r.path.iterdir()))

    def test_simultaneous_same_lease_call_fails_closed(self):
        r=self.r;entered=threading.Event();resume=threading.Event();original=os.write;results=[]
        def paused(fd,data):
            entered.set()
            if not resume.wait(2):raise AssertionError('fixture_wait_timeout')
            return original(fd,data)
        def writer():
            try:r.commit((),(r.intent(),));results.append('BAD_ACK')
            except m.Hold:results.append('HOLD')
        with patch.object(m.os,'write',side_effect=paused):
            worker=threading.Thread(target=writer);worker.start()
            try:
                self.assertTrue(entered.wait(2))
                with self.assertRaises(m.Hold):r.read()
            finally:resume.set();worker.join(2)
        self.assertFalse(worker.is_alive());self.assertEqual(results,['HOLD'])
        self.assertEqual(json.loads(r.catalog.read_bytes())['records'],[])

    def test_durable_claim_blocks_fresh_process_style_rebind_after_read_only_loss(self):
        r=self.r;initial=r.catalog.read_bytes();r.c.root.chmod(0o777)
        with self.assertRaises(m.Hold):r.read()
        r.c.root.chmod(0o700);r.store.close()
        r.c.ports.release(r.c.scope,r.call('release'),r.c.lease)
        r.c.ports=r.c.new_ports();r.c.start()
        fresh=m.bind_checked_guard(r.c.ports,r.c.lease,r.c.scope,r.call())
        self.assertTrue(fresh(r.c.scope,r.call()))
        with self.assertRaises(m.Hold):m.OperationStore(r.bindings,fresh,r.call())
        self.assertEqual(r.catalog.read_bytes(),initial)
        self.assertTrue((r.path/m.CLAIM).exists())

    def test_claim_creation_is_file_dir_fsynced_before_binding_ack(self):
        r=Rig(open_store=False);events=[];fsync=os.fsync
        try:
            def sync(fd):events.append('dir' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file');return fsync(fd)
            with patch.object(m.os,'fsync',side_effect=sync):r.open()
            self.assertEqual(events,['file','dir'])
            claim=json.loads((r.path/m.CLAIM).read_bytes())
            self.assertEqual(claim['initial_catalog_sha256'],r.bindings.initial_catalog.sha256)
            self.assertEqual(claim['active_epoch'],r.epoch)
            self.assertNotIn(r.c.lease.token,(r.path/m.CLAIM).read_text())
        finally:r.close()

    def test_claim_fault_retains_marker_and_original_catalog(self):
        for mode in ('write','file_fsync','dir_fsync'):
            r=Rig(open_store=False);old=r.catalog.read_bytes();fsync=os.fsync
            try:
                def sync(fd):
                    directory_fd=stat.S_ISDIR(os.fstat(fd).st_mode)
                    if directory_fd==(mode=='dir_fsync'):raise OSError('DO_NOT_LEAK')
                    return fsync(fd)
                if mode=='write':
                    with patch.object(m.os,'write',return_value=0):
                        with self.assertRaises(m.Hold):r.open()
                else:
                    with patch.object(m.os,'fsync',side_effect=sync):
                        with self.assertRaises(m.Hold):r.open()
                self.assertTrue((r.path/m.CLAIM).exists())
                self.assertEqual(r.catalog.read_bytes(),old)
            finally:r.close()

    def test_claim_short_writes_are_completed_before_binding_ack(self):
        r=Rig(open_store=False);write=os.write;counts=[]
        try:
            def short(fd,data):counts.append(len(data));return write(fd,data[:max(1,len(data)//2)])
            with patch.object(m.os,'write',side_effect=short):r.open()
            self.assertGreater(len(counts),1)
            self.assertEqual(r.read(),())
            self.assertEqual(json.loads((r.path/m.CLAIM).read_bytes())['transaction_id'],r.c.txid)
        finally:r.close()

    def test_removed_or_changed_claim_never_recreates_or_regrants(self):
        r=self.r;claim=r.path/m.CLAIM;old=claim.read_bytes();claim.unlink()
        with self.assertRaises(m.Hold):r.read()
        self.assertFalse(claim.exists())
        claim.write_bytes(old);claim.chmod(0o600)
        with self.assertRaises(m.Hold):r.read()

    def test_exclusive_staging_collision_never_overwrites_other_file(self):
        r=self.r;foreign=r.path/('pending-'+'a'*48+'.json');payload=b'foreign-fixture-evidence'
        def collide(count):
            self.assertEqual(count,24);foreign.write_bytes(payload);foreign.chmod(0o600);return 'a'*48
        with patch.object(m.secrets,'token_hex',side_effect=collide):
            with self.assertRaises(m.Hold):r.commit((),(r.intent(),))
        self.assertEqual(foreign.read_bytes(),payload)
        self.assertEqual(json.loads(r.catalog.read_bytes())['records'],[])


if __name__=='__main__':
    unittest.main()
