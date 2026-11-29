import copy
import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts.resolve_navigation_journal import NavigationWriteJournal
from scripts.resolve_production_backend import _event, _sha
from scripts.resolve_task_backend import OFFICIAL, bind_new_job
from scripts.openmontage_resolve import plan_sha256
from scripts.resolve_internal_transport import client_code_sha256
from scripts.resolve_official_mcp import OFFICIAL_BINARY
from scripts.resolve_navigation_verifier import verify_navigation_prefix, _stable_read


class NavigationWriteJournalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name).resolve()
        self.job=self.root/'work'/'openmontage-app-test';self.job.mkdir(parents=True)
        self.journal=self.job/'native-official-navigation-test';self.journal.mkdir()
        plan={'format':'openmontage-resolve-assembly-1','resolve_backend':OFFICIAL,'shots':[]}
        self.digest=plan_sha256(plan);plan['plan_sha256']=self.digest
        plan_path=self.job/'assembly-plan.json';_event(plan_path,plan)
        bind_new_job(self.root,str(plan_path),self.digest)
        receipt={'openmontage_plan_sha256':self.digest,'status':'assembled_pending_audio_render','shots':[],
                 'project':{'id':'target-id','name':'Target'},'working_timeline':{'id':'working-id','name':'Working'},
                 'source_timeline':{'id':'source-id'}}
        _event(self.job/'resolve-receipt.json',receipt)
        self.binding={'format':'montage-official-navigation-binding-1','backend':OFFICIAL,
                      'job_id':self.job.name,'plan_path':str(plan_path),'plan_sha256':self.digest,
                      'journal_directory':str(self.journal), 'project':{'id':'target-id','name':'Target'},
                      'timeline':{'id':'working-id','name':'Working'},'source_timeline_id':'source-id',
                      'receipt_sha256':_sha(self.job/'resolve-receipt.json'),'client_code_sha256':client_code_sha256(),
                      'official_binary_sha256':_sha(OFFICIAL_BINARY)}
        _event(self.journal/'binding.json',self.binding)
        self.session=self.root/'work'/'.resolve-official-native-session.json'
        _event(self.session,{'format':'montage-official-native-session-1','job_id':self.job.name,'plan_sha256':self.digest,
                            'journal_directory':str(self.journal),'owner_pid':os.getpid()})
        self.active=self.root/'work'/'.resolve-active-native-write.json'
        self.project={'id':'old-id','name':'Old'};self.context={'project_id':'old-id','timeline_id':None}
        self.native={'context':self.context,'project':self.project,'timelines':[],'rendering':False,
                     'inventory':{},'settings':{},'structure':None}
        self.navigation={'project':self.project,'projects':['Old','Target'],'rendering':False,
                         'database':'Local','folder':'Root','timelines':[], 'timeline':None}
        self.read_snapshot=AsyncMock(side_effect=lambda:copy.deepcopy(self.native))
        self.read_navigation=AsyncMock(side_effect=lambda:copy.deepcopy(self.navigation))
        self.send=AsyncMock(return_value={'success':True})
        self.ledger=NavigationWriteJournal(self.root,self.job,self.journal,self.binding,
            snapshot=self.read_snapshot,observe=self.read_navigation,send=self.send)

    async def test_authority_is_held_until_independent_verified_commit(self):
        token,value=await self.ledger.dispatch_step('save',{},self.navigation)
        self.assertTrue(value['success']);self.assertTrue(self.active.exists())
        await self.ledger.commit_step(token,self.navigation)
        self.assertFalse(self.active.exists());self.assertTrue(self.session.exists())
        self.assertTrue((self.journal/'operation-0001.authority.json').is_file())
        self.assertTrue((self.journal/'operation-0001.verified.json').is_file())
        with self.assertRaises(ValueError):await self.ledger.commit_step(token,self.navigation)

    async def test_independent_verifier_checks_prefix_and_never_claims_session_closed(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        await self.ledger.commit_step(token,self.navigation)
        value=verify_navigation_prefix(self.root,self.job,self.journal)
        self.assertEqual(value['verified_steps'],1);self.assertEqual(value['next_phase'],'load')
        self.assertFalse(value['recorded_sequence_complete']);self.assertFalse(value['native_authority_retired'])
        self.assertTrue(self.session.exists())
        response=self.journal/'operation-0001.response.json';original=response.read_bytes()
        response.write_text('{"value":{"success":false}}')
        with self.assertRaises(ValueError):verify_navigation_prefix(self.root,self.job,self.journal)
        response.write_bytes(original)
        _event(self.journal/'operation-0001.unknown.json',{'status':'unknown'})
        with self.assertRaisesRegex(ValueError,'unknown outcome'):
            verify_navigation_prefix(self.root,self.job,self.journal)

    async def test_recovered_child_verifier_requires_exact_recovery_provenance(self):
        receipt_path=self.job/'resolve-receipt.json'
        receipt,_=_stable_read(receipt_path)
        receipt['source_color_variant']={'publication_kind':'checkpoint_recovery'}
        receipt_path.unlink();_event(receipt_path,receipt)
        self.binding['receipt_sha256']=_sha(receipt_path)
        (self.journal/'binding.json').unlink();_event(self.journal/'binding.json',self.binding)
        self.ledger=NavigationWriteJournal(self.root,self.job,self.journal,self.binding,
            snapshot=self.read_snapshot,observe=self.read_navigation,send=self.send)
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        await self.ledger.commit_step(token,self.navigation)
        recovery={'job_id':self.job.name,'write_authorized':False,'visual_verified':False,
            'current_live_verified':False,'context':{'project_id':'target-id','timeline_id':'working-id'},
            'registered_timeline_ids':{'parent':'source-id','child':'working-id'}}
        with patch('scripts.resolve_color_recovery_publication.validate_checkpoint_recovery',return_value=recovery) as validate:
            self.assertEqual(verify_navigation_prefix(self.root,self.job,self.journal)['verified_steps'],1)
            validate.assert_called_once()
            recovery['registered_timeline_ids']['child']='foreign'
            with self.assertRaisesRegex(ValueError,'recovered-child provenance'):
                verify_navigation_prefix(self.root,self.job,self.journal)

    async def test_independent_verifier_rejects_binding_and_plan_changes_during_read(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        await self.ledger.commit_step(token,self.navigation)
        binding_path=self.journal/'binding.json';original_binding=binding_path.read_bytes();changed=False
        def race_binding(path,*args):
            nonlocal changed
            result=_stable_read(path,*args)
            if Path(path)==binding_path and not changed:
                changed=True;binding_path.write_bytes(original_binding+b' ')
            return result
        with patch('scripts.resolve_navigation_verifier._stable_read',side_effect=race_binding):
            with self.assertRaisesRegex(ValueError,'binding changed'):
                verify_navigation_prefix(self.root,self.job,self.journal)
        binding_path.write_bytes(original_binding)
        plan=self.job/'assembly-plan.json';original_plan=plan.read_bytes();changed=False
        def race_plan(path,*args):
            nonlocal changed
            result=_stable_read(path,*args)
            if Path(path).name=='operation-0001.prepared.json' and not changed:
                changed=True;plan.write_bytes(original_plan+b' ')
            return result
        with patch('scripts.resolve_navigation_verifier._stable_read',side_effect=race_plan):
            with self.assertRaisesRegex(ValueError,'evidence changed'):
                verify_navigation_prefix(self.root,self.job,self.journal)

    async def test_complete_synthetic_navigation_is_independently_replayed(self):
        target={'id':'target-id','name':'Target'};timeline={'id':'working-id','name':'Working'}
        self.send.side_effect=[{'success':True},{'success':True,'project':target},
                               {'success':True,'timeline_id':'working-id'}]
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        await self.ledger.commit_step(token,self.navigation)
        params={'name':'Target','expected_project_id':'target-id','database_name':'Local','folder_name':'Root'}
        token,_=await self.ledger.dispatch_step('load',params,self.navigation)
        rows=[{'id':'source-id','name':'Source','index':1}, {'id':'working-id','name':'Working','index':2}]
        self.navigation.update(project=target,timelines=rows,timeline=None)
        self.native.update(context={'project_id':'target-id','timeline_id':None},project=target,timelines=rows)
        await self.ledger.commit_step(token,self.navigation)
        token,_=await self.ledger.dispatch_step('select',{'index':2,'timeline_id':'working-id'},self.navigation)
        self.navigation['timeline']=timeline
        self.native.update(context={'project_id':'target-id','timeline_id':'working-id'},
                           structure={'id':'working-id','name':'Working'})
        await self.ledger.commit_step(token,self.navigation)
        result=verify_navigation_prefix(self.root,self.job,self.journal)
        self.assertEqual(result['verified_steps'],3);self.assertTrue(result['recorded_sequence_complete'])
        self.assertFalse(result['native_authority_retired']);self.assertTrue(self.session.exists())

    async def test_verifier_rejects_aba_response_during_single_read(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        await self.ledger.commit_step(token,self.navigation)
        path=self.journal/'operation-0001.response.json';valid=path.read_bytes();changed=False
        invalid=b'{"value":{"success":false}}';path.write_bytes(invalid)
        def race_response(candidate,*args):
            nonlocal changed
            if Path(candidate)==path and not changed:
                changed=True;path.write_bytes(valid)
                result=_stable_read(candidate,*args);path.write_bytes(invalid);return result
            return _stable_read(candidate,*args)
        with patch('scripts.resolve_navigation_verifier._stable_read',side_effect=race_response):
            with self.assertRaisesRegex(ValueError,'evidence changed'):
                verify_navigation_prefix(self.root,self.job,self.journal)

    async def test_verifier_rejects_extra_large_file_before_reading_it(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        await self.ledger.commit_step(token,self.navigation)
        path=self.journal/'unexpected.bin'
        with path.open('wb') as stream:stream.truncate(4*1024*1024)
        def no_extra_read(candidate,*args):
            if Path(candidate)==path:raise AssertionError('unexpected file must not be read')
            return _stable_read(candidate,*args)
        with patch('scripts.resolve_navigation_verifier._stable_read',side_effect=no_extra_read):
            with self.assertRaisesRegex(ValueError,'unexpected records'):
                verify_navigation_prefix(self.root,self.job,self.journal)
        for index in range(11):(self.journal/f'extra-{index}').touch()
        with self.assertRaisesRegex(ValueError,'inventory exceeds bound'):
            verify_navigation_prefix(self.root,self.job,self.journal)

    async def test_unknown_dispatch_keeps_active_and_session_and_forbids_retry(self):
        self.send.side_effect=TimeoutError('lost response')
        with self.assertRaises(TimeoutError):await self.ledger.dispatch_step('save',{},self.navigation)
        self.assertTrue(self.active.exists());self.assertTrue(self.session.exists())
        self.assertTrue((self.journal/'operation-0001.unknown.json').is_file())
        with self.assertRaises(ValueError):await self.ledger.dispatch_step('save',{},self.navigation)
        self.assertEqual(self.send.await_count,1)

    async def test_changed_postcondition_cannot_release_authority(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        self.navigation['folder']='changed'
        with self.assertRaises(ValueError):await self.ledger.commit_step(token,self.navigation)
        await self.ledger.mark_unknown(token)
        self.assertTrue(self.active.exists());self.assertTrue(self.session.exists())
        self.assertFalse((self.journal/'operation-0001.authority.json').exists())

    async def test_changed_native_snapshot_between_steps_stops_before_dispatch(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        await self.ledger.commit_step(token,self.navigation)
        self.native['settings']={'changed':'yes'}
        with self.assertRaisesRegex(ValueError,'changed after'):
            await self.ledger.dispatch_step('load',{'name':'Target','expected_project_id':'target-id',
                'database_name':'Local','folder_name':'Root'},self.navigation)
        self.assertEqual(self.send.await_count,1)
        self.assertFalse(self.active.exists());self.assertTrue(self.session.exists())

    async def test_direct_load_cannot_skip_save_or_change_bound_target(self):
        params={'name':'Target','expected_project_id':'target-id','database_name':'Local','folder_name':'Root'}
        with self.assertRaisesRegex(ValueError,'next bound step'):
            await self.ledger.dispatch_step('load',params,self.navigation)
        self.send.assert_not_awaited();self.assertFalse(self.active.exists())
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        await self.ledger.commit_step(token,self.navigation)
        with self.assertRaisesRegex(ValueError,'exact target'):
            await self.ledger.dispatch_step('load',{**params,'expected_project_id':'wrong'},self.navigation)
        self.assertEqual(self.send.await_count,1);self.assertFalse(self.active.exists())

    async def test_receipt_change_after_dispatch_keeps_native_authority(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        path=self.job/'resolve-receipt.json';path.write_bytes(path.read_bytes()+b' ')
        with self.assertRaisesRegex(ValueError,'binding changed'):
            await self.ledger.commit_step(token,self.navigation)
        await self.ledger.mark_unknown(token)
        self.assertTrue(self.active.exists());self.assertTrue(self.session.exists())
        self.assertFalse((self.journal/'operation-0001.authority.json').exists())

    async def test_missing_dispatch_record_marks_unknown_and_cannot_retry_commit(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        path=self.journal/'operation-0001.dispatched.json';original=path.read_bytes();path.unlink()
        with self.assertRaises((ValueError,OSError)):await self.ledger.commit_step(token,self.navigation)
        path.write_bytes(original)
        with self.assertRaises(ValueError):await self.ledger.commit_step(token,self.navigation)
        self.assertTrue(self.active.exists());self.assertTrue(self.session.exists())
        self.assertTrue((self.journal/'operation-0001.unknown.json').exists())
        self.assertFalse((self.journal/'operation-0001.verified.json').exists())

    async def test_concurrent_unknown_during_readback_cannot_commit(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        entered=asyncio.Event();resume=asyncio.Event()
        async def delayed():
            entered.set();await resume.wait();return copy.deepcopy(self.navigation)
        self.ledger.observe=delayed
        commit=asyncio.create_task(self.ledger.commit_step(token,self.navigation))
        await entered.wait();await self.ledger.mark_unknown(token);resume.set()
        with self.assertRaisesRegex(ValueError,'unknown'):await commit
        self.assertTrue(self.active.exists());self.assertTrue(self.session.exists())
        self.assertFalse((self.journal/'operation-0001.verified.json').exists())

    async def test_concurrent_commit_does_not_invalidate_the_first_commit(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        entered=asyncio.Event();resume=asyncio.Event()
        async def delayed():
            entered.set();await resume.wait();return copy.deepcopy(self.navigation)
        self.ledger.observe=delayed
        first=asyncio.create_task(self.ledger.commit_step(token,self.navigation))
        await entered.wait()
        with self.assertRaisesRegex(ValueError,'commit is already in progress'):
            await self.ledger.commit_step(token,self.navigation)
        self.assertFalse(self.ledger.unknown);self.assertTrue(self.active.exists())
        resume.set();await first
        self.assertFalse(self.active.exists());self.assertTrue(self.session.exists())
        self.assertTrue((self.journal/'operation-0001.verified.json').exists())
        self.assertFalse((self.journal/'operation-0001.unknown.json').exists())

    async def test_failed_snapshot_cannot_bypass_target_selection_on_retry(self):
        self.navigation.update(project={'id':'target-id','name':'Target'},
            timelines=[{'id':'working-id','name':'Working','index':2}])
        self.read_snapshot.side_effect=OSError('snapshot unavailable')
        with self.assertRaises(OSError):
            await self.ledger.dispatch_step('select',{'index':2,'timeline_id':'working-id'},self.navigation)
        self.read_snapshot.side_effect=lambda:copy.deepcopy(self.native)
        with self.assertRaisesRegex(ValueError,'exact target'):
            await self.ledger.dispatch_step('select',{'index':1,'timeline_id':'foreign-id'},self.navigation)
        self.send.assert_not_awaited();self.assertFalse(self.active.exists())

    async def test_concurrent_dispatch_is_rejected_before_any_second_native_call(self):
        entered=asyncio.Event();resume=asyncio.Event()
        async def delayed_snapshot():
            entered.set();await resume.wait();return copy.deepcopy(self.native)
        self.ledger.snapshot=delayed_snapshot
        first=asyncio.create_task(self.ledger.dispatch_step('save',{},self.navigation))
        await entered.wait()
        with self.assertRaisesRegex(ValueError,'already in progress'):
            await self.ledger.dispatch_step('save',{},self.navigation)
        resume.set();await first
        self.assertEqual(self.send.await_count,1);self.assertTrue(self.active.exists())

    async def test_guard_rechecks_after_snapshot_before_dispatch(self):
        changed=False
        async def altered_snapshot():
            nonlocal changed
            changed=True
            return copy.deepcopy(self.native)
        def guard():
            if changed: raise ValueError('source changed during snapshot')
        self.ledger.snapshot=altered_snapshot;self.ledger.dispatch_guard=guard
        with self.assertRaisesRegex(ValueError,'source changed during snapshot'):
            await self.ledger.dispatch_step('save',{},self.navigation)
        self.send.assert_not_awaited();self.assertFalse(self.active.exists())
        self.assertTrue(self.session.exists())

    async def test_guard_failure_after_intent_keeps_authority_without_sending(self):
        checks=0
        def guard():
            nonlocal checks
            checks+=1
            if checks==2: raise ValueError('source changed before send')
        self.ledger.dispatch_guard=guard
        with self.assertRaisesRegex(ValueError,'source changed before send'):
            await self.ledger.dispatch_step('save',{},self.navigation)
        self.send.assert_not_awaited();self.assertTrue(self.active.exists());self.assertTrue(self.session.exists())
        self.assertTrue((self.journal/'operation-0001.unknown.json').exists())

    async def test_changed_previous_evidence_blocks_next_dispatch(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        await self.ledger.commit_step(token,self.navigation)
        path=self.journal/'operation-0001.verified.json';path.write_bytes(path.read_bytes()+b' ')
        params={'name':'Target','expected_project_id':'target-id','database_name':'Local','folder_name':'Root'}
        with self.assertRaisesRegex(ValueError,'previous navigation evidence changed'):
            await self.ledger.dispatch_step('load',params,self.navigation)
        self.assertEqual(self.send.await_count,1);self.assertFalse(self.active.exists())
        self.assertTrue(self.session.exists())

    async def test_fsync_failure_after_unlink_restores_active_authority_when_possible(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        original=os.fsync;work_stat=(self.root/'work').stat()
        def fail_work_directory(fd):
            item=os.fstat(fd)
            if (item.st_dev,item.st_ino)==(work_stat.st_dev,work_stat.st_ino):raise OSError('work fsync failed')
            return original(fd)
        with patch('scripts.resolve_navigation_journal.os.fsync',side_effect=fail_work_directory):
            with self.assertRaisesRegex(OSError,'work fsync failed'):
                await self.ledger.commit_step(token,self.navigation)
        await self.ledger.mark_unknown(token)
        self.assertTrue(self.active.exists());self.assertTrue(self.session.exists())

    async def test_new_unknown_between_navigation_steps_stops_send(self):
        token,_=await self.ledger.dispatch_step('save',{},self.navigation)
        await self.ledger.commit_step(token,self.navigation)
        sent=self.send.await_count
        _event(self.journal/'operation-9999.unknown.json',{'status':'unknown'})
        with self.assertRaisesRegex(ValueError,'unknown'):
            await self.ledger.dispatch_step('load',{'name':'Target','expected_project_id':'target-id',
                'database_name':'Local','folder_name':'Root'},self.navigation)
        self.assertEqual(self.send.await_count,sent)
        self.assertTrue(self.session.exists())


    async def test_same_content_journal_directory_replacement_stops_native_send(self):
        import shutil
        old=self.root/'retained-navigation-journal'
        self.journal.rename(old)
        shutil.copytree(old,self.journal)
        with self.assertRaisesRegex(ValueError,'directory identity changed'):
            await self.ledger.dispatch_step('save',{},self.navigation)
        self.send.assert_not_awaited()
        self.assertTrue(self.session.exists())
