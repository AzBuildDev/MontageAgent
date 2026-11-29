import copy
import asyncio
import fcntl
import json
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock,patch

from tests import test_resolve_music_reconciliation as fixture
from scripts import resolve_music_reconciliation_proof as proof
from scripts.resolve_backend import canonical
from scripts.resolve_music_reconciliation import _digest,verify_unknown_music_prefix
from scripts.resolve_production_backend import _event,_sha
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION


class MusicProofTests(unittest.IsolatedAsyncioTestCase):
    def test_historical_prefix_rebinds_only_the_journal_device(self):
        saved = {'journal_stamp': [2, 100, 200, 300, 0o40700, 501], 'anchors': {'receipt': 'sealed'}}
        current = {**saved, 'journal_stamp': [5, *saved['journal_stamp'][1:]]}
        self.assertTrue(proof._prefix_matches(current, saved, historical=True, device=5))
        self.assertFalse(proof._prefix_matches(current, saved, historical=False, device=5))
        self.assertFalse(proof._prefix_matches(current, saved, historical=True, device=7))
        self.assertFalse(proof._prefix_matches({**current, 'anchors': {}}, saved, historical=True, device=5))
        current['journal_stamp'][1] += 1
        self.assertFalse(proof._prefix_matches(current, saved, historical=True, device=5))

    def setUp(self):
        self.f=fixture.UnknownMusicPrefixTests('test_exact_prefix_is_diagnostic_only_and_does_not_change_original_bytes')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.clock_fixture()
        self.f.inputs['soundtrack_sha256']=_sha(self.f.audio)
        self.f.inputs['anchors'][str(self.f.audio)]=_sha(self.f.audio)
        self.f.claim['input_binding_sha256']=_digest(self.f.inputs)
        self.f.write(self.f.job/'music-native-attempt.json',self.f.claim)
        self.f.change('music-track-before.json',lambda d:d.update(music_claim_sha256=_sha(self.f.job/'music-native-attempt.json')))
        self.lock=self.f.root/'work/.resolve-internal-host.lock';self.lock.write_bytes(b'');self.lock.chmod(0o600)
        self.prefix=verify_unknown_music_prefix(self.f.root,self.f.plan,self.f.digest)
        self.original={name:(self.f.root/'work'/name).read_bytes() for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION)}
        self.writes=[];self.client_opens=0;self.fail_kind=None;self.fail_read_after_export=False
        self.bad_numeric_ack=False;self.bad_numeric_snapshot=False;self.replace_lock=False
        self.enter_error=False;self.close_error=False;self.xml_package=False;self.corrupt_active=False
        self.client=self.Client(self)
        patches=[patch('scripts.resolve_music_reconciliation_proof.OfficialMCP',return_value=self.client),
            patch('scripts.resolve_music_reconciliation_proof.client_code_sha256',return_value='7'*64),
            patch('scripts.resolve_pending_recovery_proof.client_code_sha256',return_value='7'*64),
            patch('scripts.resolve_music_reconciliation_proof.os.kill',side_effect=ProcessLookupError),
            patch('scripts.resolve_music_reconciliation_proof._sha',side_effect=self.sha),
            patch('scripts.resolve_pending_recovery_proof._sha',side_effect=self.sha),
            patch('scripts.resolve_music_reconciliation_proof._drp_artifact',side_effect=self.artifact),
            patch('scripts.resolve_pending_recovery_proof._drp_artifact',side_effect=self.artifact)]
        for mocked in patches:mocked.start();self.addCleanup(mocked.stop)

    def sha(self,path):return proof.AUDITED_BINARY if Path(path)==Path(proof.OFFICIAL_BINARY) else _sha(Path(path))
    def artifact(self,path,project):return {'path':str(path),'sha256':_sha(path),'project_id':project,
        'with_stills_and_luts':True,'crc_verified':True,'restore_import_tested':False}

    class Client:
        def __init__(self,owner):
            self.owner=owner;self.closed=False;self._fixed_script=AsyncMock(side_effect=owner.send)
        async def __aenter__(self):
            self.owner.client_opens+=1
            if self.owner.enter_error:raise ConnectionError('client enter failed')
            return self
        async def __aexit__(self,*args):
            self.closed=True
            if self.owner.close_error:raise ConnectionError('client close failed')
        def close_evidence(self):return {'client_close_completed':self.closed,'parent_exit_observed':self.closed,
            'process_group_cleanup_attempted':True,'all_children_exit_verified':False,'resolve_side_quiescence_verified':False}

    def directory(self):
        claim=json.loads((self.f.job/proof.CLAIM).read_text());return Path(claim['journal_directory'])

    async def send(self,script):
        if self.corrupt_active:
            self.f.write(self.f.root/'work'/ACTIVE_NATIVE_WRITE,{'external_change':True});self.corrupt_active=False
        if self.replace_lock:
            self.lock.unlink();self.lock.write_bytes(b'');self.lock.chmod(0o600);self.replace_lock=False
        directory=self.directory();ctx=self.f.context
        value=None
        if 'manager.ExportProject(' in script:
            self.writes.append('grade');(directory/'CurrentGradeReadback.drp').write_bytes(b'new-grade')
            value={'success':True,'project_id':'project','with_stills_and_luts':True}
            if self.bad_numeric_ack:value['success']=1
            if self.fail_kind=='grade':raise TimeoutError('lost grade ACK')
            if self.fail_kind=='cancel-grade':raise asyncio.CancelledError()
        elif 't.Export(' in script:
            self.writes.append('clock');xml=directory/'SourceClock.fcpxml'
            if self.xml_package:xml.mkdir();xml=xml/'Info.fcpxml'
            xml.write_text('<fcpxml/>')
            value={'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'}
            if self.fail_kind=='clock':raise TimeoutError('lost clock ACK')
        else:
            requests=[('production','snapshot',proof.SNAPSHOT_PARAMS,copy.deepcopy(self.prefix['observed_snapshot'])),
                ('timeline','music_track_state',{'index':2},{'index':2,'sub_type':'stereo','enabled':True,'locked':False}),
                ('timeline_item','music_get_source_times',{'track_index':2,'clip_id':'music','timeline_item_id':'audio-item'},
                 {'timeline_item_id':'audio-item','media_pool_item_id':'music','source_start_seconds':0.0,'source_end_seconds':1.0})]
            for tool,action,params,result in requests:
                _,expected,_=compile_production_action(tool,action,params,ctx)
                if expected==script:
                    value=result
                    if tool=='production' and self.bad_numeric_snapshot:value['rendering']=0
                    if tool=='production' and self.fail_read_after_export and self.writes:
                        raise ConnectionError('snapshot lost after ACK')
                    break
            if value is None:raise AssertionError('unexpected fixed script')
        return {'value':value,'context':ctx}

    async def run_proof(self):
        return await proof.prepare_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest)

    def original_unchanged(self):
        for name,raw in self.original.items():self.assertEqual((self.f.root/'work'/name).read_bytes(),raw)
        self.assertFalse((self.f.journal/'operation-0006.verified.json').exists())

    async def test_complete_two_export_proof_is_independently_verified_and_repeat_is_file_only(self):
        result=await self.run_proof();self.assertEqual(self.writes,['grade','clock'])
        self.assertEqual(result['new_appends'],0);self.assertFalse(result['authority_retirement_allowed'])
        self.assertFalse(result['current_live_verified']);self.original_unchanged()
        checked=proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,self.directory())
        self.assertEqual(checked['authority_mode'],'retained')
        calls=self.client._fixed_script.await_count
        repeated=await self.run_proof();self.assertEqual(repeated,result)
        self.assertEqual(self.client_opens,1);self.assertEqual(self.client._fixed_script.await_count,calls)

    async def test_grade_or_clock_lost_ack_remains_claimed_and_never_exports_again(self):
        self.fail_kind='grade'
        with self.assertRaisesRegex(TimeoutError,'lost grade'):await self.run_proof()
        self.assertTrue((self.directory()/'operation-0001.unknown.json').exists())
        self.assertTrue((self.directory()/'operation-0001.diagnostic-authority.json').exists())
        with self.assertRaisesRegex(ValueError,'missing, unknown or extra'):await self.run_proof()
        self.assertEqual(self.writes,['grade']);self.original_unchanged()

    async def test_clock_lost_ack_keeps_first_verified_export_without_replaying_it(self):
        self.fail_kind='clock'
        with self.assertRaisesRegex(TimeoutError,'lost clock'):await self.run_proof()
        self.assertTrue((self.directory()/'operation-0001.verified.json').exists())
        self.assertTrue((self.directory()/'operation-0002.unknown.json').exists())
        with self.assertRaisesRegex(ValueError,'missing, unknown or extra'):await self.run_proof()
        self.assertEqual(self.writes,['grade','clock']);self.original_unchanged()

    async def test_ack_then_snapshot_failure_does_not_continue_to_clock(self):
        self.fail_read_after_export=True
        with self.assertRaisesRegex(ConnectionError,'snapshot lost'):await self.run_proof()
        self.assertEqual(self.writes,['grade']);self.original_unchanged()
        self.assertTrue((self.directory()/'operation-0001.unknown.json').exists())

    async def test_numeric_ack_cannot_look_like_success(self):
        self.bad_numeric_ack=True
        with self.assertRaisesRegex(ValueError,'acknowledgement'):await self.run_proof()
        self.assertEqual(self.writes,['grade']);self.original_unchanged()

    async def test_numeric_snapshot_rejected_before_first_export(self):
        self.bad_numeric_snapshot=True
        with self.assertRaisesRegex(ValueError,'native state changed'):await self.run_proof()
        self.assertEqual(self.writes,[]);self.original_unchanged()

    async def test_live_old_owner_or_busy_host_lock_never_opens_client(self):
        with patch('scripts.resolve_music_reconciliation_proof.os.kill',return_value=None):
            with self.assertRaisesRegex(ValueError,'still alive'):await self.run_proof()
        self.assertEqual(self.client_opens,0);self.assertFalse((self.f.job/proof.CLAIM).exists())
        descriptor=os.open(self.lock,os.O_RDWR)
        try:
            fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):await self.run_proof()
        finally:os.close(descriptor)
        self.assertEqual(self.client_opens,0)

    async def test_replaced_host_lock_blocks_even_if_native_read_responded(self):
        self.replace_lock=True
        with self.assertRaisesRegex(ValueError,'host lock identity'):await self.run_proof()
        self.assertEqual(self.writes,[]);self.original_unchanged()

    async def test_dangling_claim_is_not_an_absent_attempt(self):
        (self.f.job/proof.CLAIM).symlink_to(self.f.root/'missing')
        with self.assertRaises(OSError):await self.run_proof()
        self.assertEqual(self.client_opens,0);self.assertEqual(self.writes,[])

    async def test_completed_proof_rejects_added_work_wrong_audio_and_forged_export(self):
        await self.run_proof();directory=self.directory()
        def verify():return proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,directory)
        extra=directory/'operation-0003.prepared.json';_event(extra,{})
        with self.assertRaisesRegex(ValueError,'missing, unknown or extra'):verify()
        extra.unlink()
        path=directory/'after-audio-readback.json';raw=path.read_bytes();data=json.loads(raw)
        data['source_time']['response']['value']['media_pool_item_id']='foreign';path.write_bytes(canonical(data))
        with self.assertRaisesRegex(ValueError,'source-time identity'):verify()
        path.write_bytes(raw)
        path=directory/'operation-0002.verified.json';data=json.loads(path.read_bytes());data['response']['value']['success']=1
        path.write_bytes(canonical(data))
        with self.assertRaisesRegex(ValueError,'fixed export record'):verify()
        self.original_unchanged()

    async def test_wav_change_during_final_source_check_cannot_produce_success(self):
        original=proof.MusicProofExports.verify_sources;changed=False
        def mutate(exporter):
            nonlocal changed
            original(exporter)
            if self.writes==['grade','clock'] and not changed:
                self.f.audio.write_bytes(b'changed');changed=True
        with patch.object(proof.MusicProofExports,'verify_sources',autospec=True,side_effect=mutate):
            with self.assertRaises(ValueError):await self.run_proof()
        self.assertTrue(changed)
        self.assertFalse((self.directory()/'business-result.json').exists());self.original_unchanged()

    async def test_client_start_failure_preserves_claim_and_releases_lock_without_retry(self):
        self.enter_error=True
        with self.assertRaisesRegex(ConnectionError,'enter failed'):await self.run_proof()
        self.assertEqual(self.writes,[]);self.original_unchanged()
        with self.assertRaisesRegex(ValueError,'missing, unknown or extra'):await self.run_proof()
        self.assertEqual(self.client_opens,1)
        self.assert_lease_released()

    async def test_client_close_failure_leaves_no_success_result_and_never_reopens(self):
        self.close_error=True
        with self.assertRaisesRegex(ConnectionError,'close failed'):await self.run_proof()
        self.assertEqual(self.writes,['grade','clock']);self.original_unchanged()
        self.assertFalse((self.directory()/'business-result.json').exists())
        with self.assertRaisesRegex(ValueError,'missing, unknown or extra'):await self.run_proof()
        self.assertEqual(self.client_opens,1);self.assert_lease_released()

    async def test_cancelled_export_stays_unknown_and_does_not_continue(self):
        self.fail_kind='cancel-grade'
        with self.assertRaises(asyncio.CancelledError):await self.run_proof()
        self.assertEqual(self.writes,['grade']);self.original_unchanged()
        self.assertTrue((self.directory()/'operation-0001.unknown.json').exists())
        with self.assertRaisesRegex(ValueError,'missing, unknown or extra'):await self.run_proof()
        self.assertEqual(self.client_opens,1);self.assert_lease_released()

    def assert_lease_released(self):
        fd=os.open(self.lock,os.O_RDWR)
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        finally:os.close(fd)

    async def test_unknown_runtime_code_set_cannot_validate_a_completed_proof(self):
        await self.run_proof();path=self.directory()/'binding.json';data=json.loads(path.read_bytes())
        data['client_code_sha256']='8'*64;path.write_bytes(canonical(data))
        with self.assertRaisesRegex(ValueError,'binding or original prefix'):
            proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,self.directory())

    async def test_historical_proof_runtime_requires_an_explicit_audited_code_set(self):
        await self.run_proof();directory=self.directory()
        with patch('scripts.resolve_music_reconciliation_proof.client_code_sha256',return_value='8'*64):
            with self.assertRaisesRegex(ValueError,'binding or original prefix'):
                proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,directory)
            with patch('scripts.resolve_music_reconciliation_proof.AUDITED_PROOF_CODESETS',frozenset({'7'*64})):
                checked=proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,directory)
                self.assertFalse(checked['authority_retirement_allowed'])

    async def test_exact_authority_archive_is_historical_only_and_cannot_restart_exports(self):
        await self.run_proof();directory=self.directory()
        archive=self.f.job/('native-official-music-reconciliation-'+'9'*32)/'authority';archive.mkdir(parents=True)
        for source,target in ((ACTIVE_NATIVE_WRITE,'original-active-authority.json'),
                              (OFFICIAL_NATIVE_SESSION,'original-session-authority.json')):
            original=self.f.root/'work'/source
            (archive/target).write_bytes(original.read_bytes());(archive/target).chmod(0o600)
            original.unlink()
        checked=proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,directory,
            authority_directory=archive)
        self.assertEqual(checked['authority_mode'],'archived')
        self.assertFalse(checked['authority_retirement_allowed']);self.assertFalse(checked['current_live_verified'])
        with self.assertRaises(FileNotFoundError):await self.run_proof()
        self.assertEqual(self.client_opens,1);self.assertEqual(self.writes,['grade','clock'])

    async def test_authority_change_failure_does_not_claim_original_bytes_were_preserved(self):
        self.corrupt_active=True
        with self.assertRaises(ValueError):await self.run_proof()
        failure=json.loads((self.directory()/'proof-failure.json').read_bytes())
        self.assertNotIn('original_authority_preserved',failure)
        self.assertIs(failure['original_authority_retirement_attempted'],False)
        self.assertEqual(self.writes,[])

    async def test_old_journal_insertion_during_final_source_check_cannot_pass(self):
        await self.run_proof();original=proof._check_prefix_sources;inserted=False
        def source_check(prefix):
            nonlocal inserted
            original(prefix)
            if not inserted:
                self.f.write(self.f.journal/'operation-0006.verified.json',{});inserted=True
        with patch('scripts.resolve_music_reconciliation_proof._check_prefix_sources',side_effect=source_check):
            with self.assertRaisesRegex(ValueError,'old music journal changed'):
                proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,self.directory())
        self.assertTrue(inserted)

    async def test_xml_package_insertion_after_last_member_scan_is_rejected(self):
        self.xml_package=True;await self.run_proof();directory=self.directory();package=directory/'SourceClock.fcpxml'
        inventory=proof._inventory;identities=proof.Evidence.check_identities;scans=0;inserted=False
        def scan(path):
            nonlocal scans
            result=inventory(path)
            if path==package:scans+=1
            return result
        def check(evidence):
            nonlocal inserted
            identities(evidence)
            if str(package) in evidence.directories and scans>=2 and not inserted:
                (package/'extra').write_bytes(b'unbound');inserted=True
        with patch('scripts.resolve_music_reconciliation_proof._inventory',side_effect=scan), \
             patch.object(proof.Evidence,'check_identities',autospec=True,side_effect=check):
            with self.assertRaisesRegex(ValueError,'directory changed after final identity'):
                proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,directory)
        self.assertTrue(inserted)

    async def test_native_writable_xml_package_is_pinned_inside_private_proof_only(self):
        self.xml_package=True
        await self.run_proof()
        directory=self.directory();package=directory/'SourceClock.fcpxml'
        package.chmod(0o777)
        checked=proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,directory)
        self.assertEqual(checked['status'],'music_reconciliation_diagnostic_verified')
        from scripts.resolve_music_reconciliation import Evidence
        with self.assertRaises(ValueError):Evidence().directory(package)
        evidence=Evidence();evidence.directory(package,native_artifact=True)
        package.chmod(0o775)
        with self.assertRaisesRegex(ValueError,'identity changed'):evidence.check_identities()
        unrelated=self.f.job/'SourceClock.fcpxml';unrelated.mkdir(mode=0o777)
        with self.assertRaisesRegex(ValueError,'private canonical proof'):
            Evidence().directory(unrelated,native_artifact=True)

    async def test_complete_postflight_failure_is_retained_and_reentry_exports_nothing(self):
        self.xml_package=True;await self.run_proof();directory=self.directory()
        (directory/'SourceClock.fcpxml').chmod(0o777)
        failure={'status':'incomplete','failure':{'kind':'local_or_transport_failure'},
            'original_outcome':'unknown','original_authority_retirement_attempted':False,'automatic_retry_allowed':False}
        _event(directory/'proof-failure.json',failure);before=(directory/'proof-failure.json').read_bytes()
        checked=proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,directory)
        self.assertEqual(checked['retained_postflight_failure_sha256'],_sha(directory/'proof-failure.json'))
        await self.run_proof()
        self.assertEqual(self.client_opens,1);self.assertEqual(self.writes,['grade','clock'])
        self.assertEqual((directory/'proof-failure.json').read_bytes(),before)
        self.assertEqual((self.f.root/'work'/ACTIVE_NATIVE_WRITE).read_bytes(),self.original[ACTIVE_NATIVE_WRITE])

    async def test_complete_failure_history_does_not_allow_missing_closure_or_changed_failure(self):
        await self.run_proof();directory=self.directory()
        failure={'status':'incomplete','failure':{'kind':'local_or_transport_failure'},
            'original_outcome':'unknown','original_authority_retirement_attempted':False,'automatic_retry_allowed':False}
        _event(directory/'proof-failure.json',failure)
        closed=directory/'client-close.json';raw=closed.read_bytes();closed.unlink()
        with self.assertRaises(ValueError):
            proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,directory)
        closed.write_bytes(raw);closed.chmod(0o600)
        self.f.write(directory/'proof-failure.json',{**failure,'automatic_retry_allowed':True})
        with self.assertRaisesRegex(ValueError,'failure history'):
            proof.verify_music_reconciliation_proof(self.f.root,self.f.plan,self.f.digest,directory)


class NormalMusicProofTests(MusicProofTests):
    def setUp(self):
        super().setUp()
        self.f.make_normal()
        self.prefix=verify_unknown_music_prefix(self.f.root,self.f.plan,self.f.digest)
