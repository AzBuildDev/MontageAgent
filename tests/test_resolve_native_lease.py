"""Real local FD/flock capability tests; no Resolve SDK or user task mutation."""
import asyncio
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import os
from pathlib import Path
import pickle
import tempfile
import unittest
from unittest.mock import patch

from scripts import resolve_internal_instance as lease
from scripts.resolve_backend import canonical
from scripts.resolve_production_backend import OfficialProductionBackend
from scripts.resolve_task_backend import OFFICIAL


class LeaseFixture:
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve();self.job=self.root/'work'/('openmontage-app-'+'1'*32)
        self.job.mkdir(parents=True);self.journal=self.job/('native-official-capture-'+'2'*32);self.journal.mkdir(mode=0o700)
        self.digest='d'*64;self.context={'project_id':'project','timeline_id':'child'}
        p=patch.object(lease,'_native_code_identity',return_value=('c'*64,'b'*64));p.start();self.addCleanup(p.stop)

    @contextmanager
    def held(self):
        manager=lease.host_instance(self.root);host=manager.__enter__()
        backend=object.__new__(getattr(self,'backend_type',OfficialProductionBackend))
        backend.__dict__.update(workspace=self.root,job=self.job,digest=self.digest,directory=self.journal,
            _host_lease=host,lease=manager,expected_context=copy.deepcopy(self.context),context=copy.deepcopy(self.context),unknown=False)
        backend.binding={'format':'montage-official-timeline-1','backend':OFFICIAL,
            'job_id':self.job.name,'plan_path':str(self.job/'assembly-plan.json'),'plan_sha256':self.digest,
            'purpose':'capture_picture','client_code_sha256':'c'*64,'official_binary_sha256':'b'*64}
        (self.journal/'binding.json').write_bytes(canonical(backend.binding))
        (self.root/'work'/lease.OFFICIAL_NATIVE_SESSION).write_bytes(canonical({
            'format':'montage-official-native-session-1','job_id':self.job.name,'plan_sha256':self.digest,
            'journal_directory':str(self.journal),'owner_pid':os.getpid()}))
        try:
            cap=lease._bind_native_session(backend)
            yield backend,cap
        finally:
            lease._close_native_session(backend)
            (self.root/'work'/lease.OFFICIAL_NATIVE_SESSION).unlink(missing_ok=True)
            manager.__exit__(None,None,None)

    def validate(self,cap,**kwargs):
        return lease._validate_native_lease(cap,self.root,self.job.name,self.digest,**kwargs)


class NativeLeaseTests(LeaseFixture,unittest.TestCase):
    def test_exact_live_capability_is_readonly_and_cannot_be_serialized_or_forged(self):
        with self.held() as (backend,cap):
            before={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.rglob('*') if p.is_file()}
            state=self.validate(cap,journal=self.journal,purpose='capture_picture',context=self.context)
            self.assertEqual(state.fd,lease._SESSION_LEASES[cap].fd)
            with self.assertRaises(TypeError):pickle.dumps(cap)
            for fake in (None,True,{},object(),lease._LeaseToken()):
                with self.assertRaises(ValueError):self.validate(fake)
            self.assertEqual(before,{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.rglob('*') if p.is_file()})
        with self.assertRaises(ValueError):self.validate(cap)
        self.assertNotIn(cap,lease._SESSION_LEASES)

    def test_equal_bytes_replaced_session_and_lock_paths_are_rejected(self):
        for name in (lease.OFFICIAL_NATIVE_SESSION,'.resolve-internal-host.lock'):
            with self.subTest(name=name),self.held() as (backend,cap):
                p=self.root/'work'/name;raw=p.read_bytes();p.rename(p.with_name(name+'.retained'));p.write_bytes(raw);p.chmod(0o600)
                with self.assertRaisesRegex(ValueError,'identity changed|replaced or changed'):
                    self.validate(cap)

    def test_context_identity_unknown_and_pending_markers_cannot_be_spliced(self):
        with self.held() as (backend,cap):
            for updates in ({'job_id':'foreign'},{'digest':'f'*64},{'journal':self.job/'foreign'},
                            {'purpose':'apply_music'},{'context':{'project_id':'foreign','timeline_id':'child'}}):
                with self.subTest(updates=updates):
                    with self.assertRaises(ValueError):
                        if 'job_id' in updates:lease._validate_native_lease(cap,self.root,'foreign',self.digest)
                        elif 'digest' in updates:lease._validate_native_lease(cap,self.root,self.job.name,updates['digest'])
                        else:self.validate(cap,**updates)
            for name in (lease.ACTIVE_NATIVE_WRITE,lease.DELIVERY_RETIREMENT_BLOCKER):
                p=self.root/'work'/name;p.write_text('{}')
                with self.assertRaises(ValueError):self.validate(cap)
                p.unlink()
            p=self.journal/'operation-0001.unknown.json';p.write_text('{}')
            with self.assertRaises(ValueError):self.validate(cap)
            p.unlink();backend.unknown=True
            with self.assertRaises(ValueError):self.validate(cap)
            backend.unknown=False;backend.context={'project_id':'project','timeline_id':'foreign'}
            with self.assertRaises(ValueError):self.validate(cap)

    def test_backend_and_binding_changes_are_rejected(self):
        with self.held() as (backend,cap):
            backend.binding['purpose']='apply_music'
            with self.assertRaisesRegex(ValueError,'binding changed'):self.validate(cap)
        with self.held() as (backend,cap):
            with patch.object(lease,'_native_code_identity',return_value=('x'*64,'b'*64)):
                with self.assertRaisesRegex(ValueError,'code identity changed'):self.validate(cap)
            backend._native_lease=lease._LeaseToken()
            with self.assertRaises(ValueError):self.validate(cap)

    def test_closing_capability_revokes_before_host_lease_is_released(self):
        with self.held() as (backend,cap):
            fd=lease._SESSION_LEASES[cap].fd;lease._close_native_session(backend)
            with self.assertRaises(OSError):os.fstat(fd)
            with self.assertRaises(ValueError):self.validate(cap)
            lease._validate_host_lease(backend._host_lease,self.root)

    def test_hardlinked_lock_and_path_replacement_during_flock_reject(self):
        path=self.root/'work'/'.resolve-internal-host.lock';path.write_bytes(b'');path.chmod(0o600)
        os.link(path,path.with_name('alias-lock'))
        with self.assertRaisesRegex(ValueError,'unsafe internal host lock'):
            with lease.host_instance(self.root):pass
        path.with_name('alias-lock').unlink()
        original=lease.fcntl.flock
        def replace(fd,flags):
            original(fd,flags);path.rename(path.with_name('displaced-lock'));path.write_bytes(b'');path.chmod(0o600)
        with patch.object(lease.fcntl,'flock',replace):
            with self.assertRaisesRegex(ValueError,'lock path changed'):
                with lease.host_instance(self.root):pass

    def test_foreign_thread_or_pid_cannot_use_capability(self):
        with self.held() as (backend,cap):
            with ThreadPoolExecutor(max_workers=1) as executor:
                with self.assertRaisesRegex(ValueError,'different process, thread, task'):
                    executor.submit(self.validate,cap).result()
            actual=os.getpid()
            with patch.object(lease.os,'getpid',return_value=actual+1):
                with self.assertRaises(ValueError):self.validate(cap)


    def test_equal_binding_bytes_replaced_inode_and_changed_lease_manager_reject(self):
        with self.held() as (backend,cap):
            p=self.journal/'binding.json';raw=p.read_bytes();p.rename(p.with_name('retained-binding.json'));p.write_bytes(raw)
            with self.assertRaisesRegex(ValueError,'binding changed'):self.validate(cap)
        with self.held() as (backend,cap):
            backend.lease=object()
            with self.assertRaises(ValueError):self.validate(cap)

    def test_session_replacement_or_pending_write_during_validation_reject(self):
        for action in ('replace','active','unknown'):
            with self.subTest(action=action),self.held() as (backend,cap):
                def mutate():
                    if action=='replace':
                        p=self.root/'work'/lease.OFFICIAL_NATIVE_SESSION;raw=p.read_bytes()
                        p.rename(p.with_name('retained-session.json'));p.write_bytes(raw)
                    elif action=='active':(self.root/'work'/lease.ACTIVE_NATIVE_WRITE).write_text('{}')
                    else:(self.journal/'operation-0001.unknown.json').write_text('{}')
                    return 'c'*64,'b'*64
                with patch.object(lease,'_native_code_identity',side_effect=mutate):
                    with self.assertRaises(ValueError):self.validate(cap)
                (self.root/'work'/lease.ACTIVE_NATIVE_WRITE).unlink(missing_ok=True)
                (self.journal/'operation-0001.unknown.json').unlink(missing_ok=True)

    def test_host_exit_alone_revokes_and_closes_session_descriptor(self):
        with self.held() as (backend,cap):
            fd=lease._SESSION_LEASES[cap].fd
            backend.lease.__exit__(None,None,None)
            with self.assertRaises(OSError):os.fstat(fd)
            with self.assertRaises(ValueError):self.validate(cap)


    def test_host_cleanup_attempts_host_fd_even_if_orphan_session_close_reports_error(self):
        with self.held() as (backend,cap):
            session_fd=lease._SESSION_LEASES[cap].fd
            host_fd=lease._HOST_LEASES[backend._host_lease].fd
            real_close=os.close
            attempted=[]
            def ambiguous_close(fd):
                attempted.append(fd);real_close(fd)
                if fd==session_fd:raise OSError('simulated orphan session close error')
            with patch.object(lease.os,'close',side_effect=ambiguous_close):
                with self.assertRaisesRegex(OSError,'orphan session close error'):
                    backend.lease.__exit__(None,None,None)
            self.assertEqual(attempted,[session_fd,host_fd])
            self.assertNotIn(cap,lease._SESSION_LEASES)
            self.assertNotIn(backend._host_lease,lease._HOST_LEASES)
            with self.assertRaises(OSError):os.fstat(host_fd)


    def test_workspace_replacement_cannot_reuse_original_work_directory(self):
        with self.held() as (backend,cap):
            retained=self.root.with_name(self.root.name+'-lease-test-original')
            self.assertFalse(retained.exists())
            self.root.rename(retained);self.root.mkdir(mode=0o700)
            (retained/'work').rename(self.root/'work')
            try:
                with self.assertRaisesRegex(ValueError,'workspace directory identity changed'):
                    self.validate(cap)
            finally:
                (self.root/'work').rename(retained/'work')
                self.root.rmdir();retained.rename(self.root)


class AsyncNativeLeaseTests(LeaseFixture,unittest.IsolatedAsyncioTestCase):
    async def test_capability_cannot_move_to_child_async_task(self):
        with self.held() as (backend,cap):
            self.validate(cap)
            async def child():self.validate(cap)
            with self.assertRaisesRegex(ValueError,'different process, thread, task'):
                await asyncio.create_task(child())
            self.validate(cap)

    async def test_revoked_capability_stays_revoked_in_its_original_task(self):
        with self.held() as (backend,cap):
            lease._close_native_session(backend)
            await asyncio.sleep(0)
            with self.assertRaises(ValueError):self.validate(cap)

    async def test_exit_revokes_borrowing_but_keeps_session_pin_until_retirement(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        with self.held() as (backend,cap):
            fd=lease._SESSION_LEASES[cap].fd
            async def close():
                with self.assertRaises(ValueError):self.validate(cap)
                os.fstat(fd)
                await asyncio.sleep(0)
            backend.client=SimpleNamespace(close=AsyncMock(side_effect=close))
            await backend.__aexit__(None,None,None)
            backend.client.close.assert_awaited_once()
            self.assertTrue((self.journal/'retired-authority.json').is_file())
            with self.assertRaises(OSError):os.fstat(fd)

    async def test_session_replaced_during_client_close_is_never_retired(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        with self.held() as (backend,cap):
            p=self.root/'work'/lease.OFFICIAL_NATIVE_SESSION
            async def close():
                p.rename(p.with_name('original-session.json'))
                p.write_bytes(canonical({'format':'montage-official-native-session-1',
                    'job_id':self.job.name,'plan_sha256':self.digest,'journal_directory':'foreign','owner_pid':os.getpid()+1}))
                await asyncio.sleep(0)
            backend.client=SimpleNamespace(close=AsyncMock(side_effect=close))
            with self.assertRaisesRegex(ValueError,'authority changed'):
                await backend.__aexit__(None,None,None)
            self.assertTrue(p.exists());self.assertFalse((self.journal/'retired-authority.json').exists())

    async def test_fd_close_error_cannot_skip_client_or_host_cleanup(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        with self.held() as (backend,cap):
            session_fd=lease._SESSION_LEASES[cap].fd
            host_fd=lease._HOST_LEASES[backend._host_lease].fd
            backend.client=SimpleNamespace(close=AsyncMock())
            real_close=os.close
            def ambiguous_close(fd):
                real_close(fd)
                if fd==session_fd:raise OSError('simulated ambiguous session close')
            with patch.object(lease.os,'close',side_effect=ambiguous_close):
                with self.assertRaisesRegex(OSError,'ambiguous session close'):
                    await backend.__aexit__(None,None,None)
            backend.client.close.assert_awaited_once()
            self.assertNotIn(backend._host_lease,lease._HOST_LEASES)
            self.assertFalse(lease._CLOSING_LEASES)
            with self.assertRaises(OSError):os.fstat(host_fd)

    async def test_new_retirement_blocker_during_close_preserves_session(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        with self.held() as (backend,cap):
            async def close():(self.root/'work'/lease.DELIVERY_RETIREMENT_BLOCKER).write_text('{}')
            backend.client=SimpleNamespace(close=AsyncMock(side_effect=close))
            with self.assertRaisesRegex(ValueError,'blocked or unknown operations'):
                await backend.__aexit__(None,None,None)
            self.assertTrue((self.root/'work'/lease.OFFICIAL_NATIVE_SESSION).exists())
            self.assertFalse((self.journal/'retired-authority.json').exists())

    async def test_unknown_session_still_checks_pins_after_client_close(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        with self.held() as (backend,cap):
            backend.unknown=True
            p=self.root/'work'/lease.OFFICIAL_NATIVE_SESSION
            async def close():
                raw=p.read_bytes();p.rename(p.with_name('original-session.json'));p.write_bytes(raw)
            backend.client=SimpleNamespace(close=AsyncMock(side_effect=close))
            with self.assertRaisesRegex(ValueError,'authority changed'):
                await backend.__aexit__(None,None,None)
            self.assertTrue(p.exists());self.assertFalse((self.journal/'retired-authority.json').exists())

    async def test_replacement_after_last_session_check_preserves_global_blocker(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from scripts import resolve_delivery_restart as restart
        with self.held() as (backend,cap):
            backend.client=SimpleNamespace(close=AsyncMock())
            original=restart._rename_exclusive
            session=self.root/'work'/lease.OFFICIAL_NATIVE_SESSION
            def replace_then_move(source,target):
                if Path(source)==session:
                    session.rename(session.with_name('original-session.json'))
                    session.write_bytes(canonical({'job_id':self.job.name,'plan_sha256':self.digest,
                                                  'journal_directory':'foreign','owner_pid':os.getpid()+1}))
                original(source,target)
            with patch.object(restart,'_rename_exclusive',side_effect=replace_then_move):
                with self.assertRaisesRegex(ValueError,'authority changed'):
                    await backend.__aexit__(None,None,None)
            self.assertTrue(lease.native_write_pending(self.root))
            self.assertTrue((self.root/'work'/lease.DELIVERY_RETIREMENT_BLOCKER).is_file())
            self.assertTrue((self.journal/'retired-authority.json').is_file())
            self.assertTrue(session.with_name('original-session.json').is_file())
            self.assertNotIn(backend._host_lease,lease._HOST_LEASES)

    async def test_existing_retired_authority_is_never_overwritten(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        with self.held() as (backend,cap):
            backend.client=SimpleNamespace(close=AsyncMock())
            target=self.journal/'retired-authority.json';target.write_bytes(b'foreign evidence')
            with self.assertRaises(FileExistsError):await backend.__aexit__(None,None,None)
            self.assertEqual(target.read_bytes(),b'foreign evidence')
            self.assertTrue(lease.native_write_pending(self.root))

    async def test_failure_after_blocker_move_restores_durable_pending_barrier(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from scripts import resolve_delivery_restart as restart
        with self.held() as (backend,cap):
            backend.client=SimpleNamespace(close=AsyncMock())
            blocker=self.root/'work'/lease.DELIVERY_RETIREMENT_BLOCKER
            original=restart._rename_exclusive
            def fail_after_move(source,target):
                original(source,target)
                if Path(source)==blocker:raise OSError('after blocker move')
            with patch.object(restart,'_rename_exclusive',side_effect=fail_after_move):
                with self.assertRaisesRegex(OSError,'after blocker move'):
                    await backend.__aexit__(None,None,None)
            self.assertTrue(blocker.is_file());self.assertTrue(lease.native_write_pending(self.root))
            self.assertTrue((self.journal/'retired-authority.json').is_file())
            with self.assertRaisesRegex(ValueError,'结果待核对'):
                with lease.host_instance(self.root):pass
