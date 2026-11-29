"""Execute the actual fixed Python scripts against an in-memory Resolve API."""
import copy
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts.resolve_navigation_backend import navigate_existing_assembly
from scripts.resolve_navigation_verifier import verify_navigation_prefix
from scripts.resolve_production_backend import _event, _sha
from scripts.resolve_navigation_verifier import _stable_read
import tests.test_resolve_navigation_journal as journal_tests


class Timeline:
    def __init__(self, ident, name): self.ident=ident; self.name=name
    def GetUniqueId(self): return self.ident
    def GetName(self): return self.name
    def GetMediaPoolItem(self): return self
    def GetCurrentTimecode(self): return '01:00:00:00'
    def GetStartFrame(self): return 0
    def GetEndFrame(self): return 0
    def GetStartTimecode(self): return '01:00:00:00'
    def GetTrackCount(self, kind): return 0
    def GetMarkers(self): return {}


class Pool:
    def GetUniqueId(self): return 'pool'
    def GetRootFolder(self): return self
    def GetClipList(self): return []
    def GetSubFolderList(self): return []


class Project:
    def __init__(self, ident, name, rows): self.ident=ident;self.name=name;self.rows=rows;self.current=None
    def GetUniqueId(self): return self.ident
    def GetName(self): return self.name
    def GetCurrentTimeline(self): return self.current
    def GetTimelineCount(self): return len(self.rows)
    def GetTimelineByIndex(self, index): return self.rows[index-1]
    def SetCurrentTimeline(self, timeline): self.current=timeline; return True
    def GetMediaPool(self): return Pool()
    def GetSetting(self): return {}
    def IsRenderingInProgress(self): return False


class Manager:
    def __init__(self):
        self.old=Project('old-id','Old',[])
        self.target=Project('target-id','Target',[Timeline('source-id','Source'),Timeline('working-id','Working')])
        self.current=self.old; self.writes=[]
    def GetCurrentProject(self): return self.current
    def GetCurrentDatabase(self): return {'DbType':'Disk','DbName':'Local'}
    def GetCurrentFolder(self): return 'Root'
    def GetProjectListInCurrentFolder(self): return ['Old','Target']
    def SaveProject(self): self.writes.append('save');return True
    def LoadProject(self,name): self.writes.append('load');self.current=self.target;return self.target


class Resolve:
    def __init__(self): self.manager=Manager()
    def GetProjectManager(self): return self.manager
    def GetVersionString(self): return '21.1.0'


class CompiledNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovered_child_runs_compiled_flow_with_verified_provenance(self):
        fixture=journal_tests.NavigationWriteJournalTests('test_authority_is_held_until_independent_verified_commit')
        fixture.setUp();self.addCleanup(fixture._cleanups.pop()[0]);fixture.session.unlink()
        receipt_path=fixture.job/'resolve-receipt.json';receipt,_=_stable_read(receipt_path)
        receipt['source_color_variant']={'publication_kind':'checkpoint_recovery'}
        receipt_path.unlink();_event(receipt_path,receipt)
        fixture.binding['receipt_sha256']=_sha(receipt_path)
        recovery={'job_id':fixture.job.name,'write_authorized':False,'visual_verified':False,
            'current_live_verified':False,'context':{'project_id':'target-id','timeline_id':'working-id'},
            'registered_timeline_ids':{'parent':'source-id','child':'working-id'}}
        resolve=Resolve();proof=type('Proof',(),{'sources':{},'_check_anchors':lambda self:None})()
        class Client:
            async def __aenter__(self): return self
            async def close(self): pass
            async def _fixed_script(self,script):
                scope={'resolve':resolve};exec(script,scope);return scope['result']
        def binding(workspace,plan,digest,directory):
            value=copy.deepcopy(fixture.binding);value['journal_directory']=str(directory)
            return value,proof
        with patch('scripts.resolve_navigation_backend.prepare_navigation_binding',side_effect=binding), \
             patch('scripts.resolve_navigation_backend.OfficialMCP',Client), \
             patch('scripts.resolve_color_recovery_publication.validate_checkpoint_recovery',return_value=recovery) as validate:
            result=await navigate_existing_assembly(fixture.root,fixture.job/'assembly-plan.json',fixture.digest)
            evidence=verify_navigation_prefix(fixture.root,fixture.job,Path(result['journal_directory']))
            self.assertTrue(evidence['recorded_sequence_complete']);self.assertGreaterEqual(validate.call_count,3)
        self.assertEqual(resolve.manager.writes,['save','load'])
        self.assertEqual(resolve.manager.target.current.GetUniqueId(),'working-id')
        self.assertFalse(result['visual_verified']);self.assertFalse(result['final_film'])

    async def test_full_save_load_select_with_actual_fixed_scripts(self):
        await self.run_compiled_navigation()

    async def test_library_root_with_no_project_or_no_current_timeline(self):
        for current in ('none', 'old', 'target'):
            with self.subTest(current=current):
                await self.run_compiled_navigation(folder='',current=current)

    async def run_compiled_navigation(self,folder='Root',current='old'):
        fixture=journal_tests.NavigationWriteJournalTests('test_authority_is_held_until_independent_verified_commit')
        fixture.setUp();self.addCleanup(fixture._cleanups.pop()[0]);fixture.session.unlink()
        resolve=Resolve(); proof=type('Proof',(),{'sources':{},'_check_anchors':lambda self:None})()
        resolve.manager.GetCurrentFolder=lambda:folder
        resolve.manager.current={'none':None,'old':resolve.manager.old,'target':resolve.manager.target}[current]
        class Client:
            async def __aenter__(self): return self
            async def close(self): pass
            async def _fixed_script(self,script):
                scope={'resolve':resolve};exec(script,scope);return scope['result']
        def binding(workspace,plan,digest,directory):
            value=copy.deepcopy(fixture.binding);value['journal_directory']=str(directory)
            return value,proof
        with patch('scripts.resolve_navigation_backend.prepare_navigation_binding',side_effect=binding), \
             patch('scripts.resolve_navigation_backend.OfficialMCP',Client):
            result=await navigate_existing_assembly(fixture.root,fixture.job/'assembly-plan.json',fixture.digest)
        self.assertEqual(resolve.manager.writes,{'old':['save','load'],'none':['load'],'target':[]}[current])
        self.assertEqual(resolve.manager.target.current.GetUniqueId(),'working-id')
        self.assertEqual(result['previous_project_saved'],current=='old')
        verified=verify_navigation_prefix(fixture.root,fixture.job,Path(result['journal_directory']))
        self.assertEqual(verified['verified_steps'],{'old':3,'none':2,'target':1}[current])
        self.assertTrue(verified['retired_session_record_present'])
