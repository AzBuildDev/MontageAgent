import copy
import hashlib
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts.resolve_navigation_backend import navigate_existing_assembly
from scripts.resolve_navigation_verifier import verify_navigation_prefix
import tests.test_resolve_navigation_journal as journal_tests


class NavigationBackendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = journal_tests.NavigationWriteJournalTests('test_authority_is_held_until_independent_verified_commit')
        fixture.setUp(); self.addCleanup(fixture._cleanups.pop()[0]); self.f = fixture
        fixture.session.unlink()
        target={'id':'target-id','name':'Target'}
        rows=[{'id':'source-id','name':'Source','index':1}, {'id':'working-id','name':'Working','index':2}]
        fixture.navigation.update(project=target, timelines=rows, timeline=None)
        fixture.native.update(context={'project_id':'target-id','timeline_id':None}, project=target, timelines=rows)
        self.proof=type('Proof',(),{'sources':{}, '_check_anchors':lambda self:None})()
        self.source=fixture.root/'source.mov';self.source.write_bytes(b'source')
        self.proof.sources={str(self.source):hashlib.sha256(b'source').hexdigest()}
        self.failure=False; self.closed=False; self.close_failure=False; self.alter_on_close=False
        self.alter_source=False

    async def test_completed_navigation_closes_and_retires_session(self):
        result=await self._run()
        self.assertEqual(result['status'],'opened_existing_working_copy')
        self.assertTrue(self.closed); self.assertFalse(self.f.session.exists());self.assertFalse(self.f.active.exists())
        self.assertTrue((Path(result['journal_directory'])/'retired-authority.json').exists())
        self.assertFalse(result['visual_verified'])
        evidence=verify_navigation_prefix(self.f.root,self.f.job,Path(result['journal_directory']))
        self.assertTrue(evidence['recorded_sequence_complete'])
        self.assertTrue(evidence['retired_session_record_present'])
        self.assertFalse(evidence['native_authority_retired'])
        retired=Path(result['journal_directory'])/'retired-authority.json'
        retired.write_text('{"format":"forged"}')
        with self.assertRaisesRegex(ValueError,'retired navigation session evidence'):
            verify_navigation_prefix(self.f.root,self.f.job,Path(result['journal_directory']))

    async def test_lost_response_keeps_active_and_session(self):
        self.failure=True
        with self.assertRaisesRegex(OSError,'lost response'): await self._run()
        self.assertTrue(self.closed);self.assertTrue(self.f.session.exists());self.assertTrue(self.f.active.exists())

    async def test_client_close_failure_retains_session(self):
        self.close_failure=True
        with self.assertRaisesRegex(OSError,'close failed'): await self._run()
        self.assertTrue(self.f.session.exists());self.assertFalse(self.f.active.exists())

    async def test_journal_byte_change_during_close_retains_session(self):
        self.alter_on_close=True
        with self.assertRaisesRegex(ValueError,'evidence changed'): await self._run()
        self.assertTrue(self.f.session.exists());self.assertFalse(self.f.active.exists())

    async def test_source_change_during_write_retains_authority(self):
        self.alter_source=True
        with self.assertRaisesRegex(ValueError,'source media identity changed'): await self._run()
        self.assertTrue(self.f.session.exists());self.assertTrue(self.f.active.exists())

    async def test_existing_authority_blocks_before_client_start(self):
        self.f.session.write_text('{}')
        with self.assertRaisesRegex(ValueError,'待核对'): await self._run()
        self.assertFalse(self.closed)

    async def _run(self):
        f=self.f;outer=self
        class Client:
            async def __aenter__(self): return self
            async def close(self):
                outer.closed=True
                if outer.close_failure: raise OSError('close failed')
                if outer.alter_on_close:
                    path=next(f.job.glob('native-official-navigation-*/operation-0001.verified.json'))
                    path.write_bytes(path.read_bytes()+b' ')
        class IO:
            def __init__(self,client): pass
            async def observe(self): return copy.deepcopy(f.navigation)
            async def snapshot(self): return copy.deepcopy(f.native)
            async def send(self,script):
                if outer.failure: raise OSError('lost response')
                if outer.alter_source: outer.source.write_bytes(b'changed')
                f.navigation['timeline']={'id':'working-id','name':'Working'}
                f.native.update(context={'project_id':'target-id','timeline_id':'working-id'},
                                structure={'id':'working-id','name':'Working'})
                return {'success':True,'timeline_id':'working-id'}
        def binding(workspace,plan,digest,directory):
            value=copy.deepcopy(f.binding);value['journal_directory']=str(directory)
            return value,outer.proof
        with patch('scripts.resolve_navigation_backend.prepare_navigation_binding',side_effect=binding), \
             patch('scripts.resolve_navigation_backend.OfficialMCP',Client), \
             patch('scripts.resolve_navigation_backend.NavigationNativeIO',IO):
            return await navigate_existing_assembly(f.root, f.job/'assembly-plan.json', f.digest)
