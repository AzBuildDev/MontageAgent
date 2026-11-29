import unittest
from unittest.mock import AsyncMock, patch

from scripts.resolve_navigation_native_io import NavigationNativeIO, _EMPTY_SCRIPT_ERROR
from scripts.resolve_official_mcp import OfficialProtocolError


class NavigationNativeIOTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = type('Client', (), {})()
        self.client._fixed_script = AsyncMock()
        self.io = NavigationNativeIO(self.client)
        self.identity = {'project_id':'p', 'project_name':'Project',
                         'timeline_id':'t', 'timeline_name':'Timeline'}
        self.connection = {'identity':self.identity, 'database_type':'Disk', 'resolve_version':'21.1.0'}
        self.context = {'project_id':'p', 'timeline_id':'t'}
        self.nav = {'project':{'id':'p','name':'Project'}, 'timeline':{'id':'t','name':'Timeline'},
                    'projects':['Project'], 'database':'Local', 'folder':'Root',
                    'timelines':[], 'rendering':False}

    async def test_observation_is_bound_to_fresh_identity(self):
        self.client._fixed_script.side_effect = [self.connection, {'value':self.nav,'context':self.context}]
        self.assertEqual(await self.io.observe(),self.nav)
        self.assertEqual(self.client._fixed_script.await_count,2)

    async def test_empty_read_error_rechecks_identity_once(self):
        empty = OfficialProtocolError('empty', diagnostic=_EMPTY_SCRIPT_ERROR)
        self.client._fixed_script.side_effect = [self.connection, empty, self.connection,
                                                {'value':self.nav,'context':self.context}]
        with patch('scripts.resolve_navigation_native_io.asyncio.sleep', new_callable=AsyncMock) as sleep:
            self.assertEqual(await self.io.observe(), self.nav)
        self.assertEqual(self.client._fixed_script.await_count, 4)
        sleep.assert_awaited_once_with(1)

    async def test_navigation_never_retries_a_write_or_an_unclassified_error(self):
        empty = OfficialProtocolError('empty', diagnostic=_EMPTY_SCRIPT_ERROR)
        other = OfficialProtocolError('unclassified error')
        with patch('scripts.resolve_navigation_native_io.asyncio.sleep', new_callable=AsyncMock) as sleep:
            self.client._fixed_script.side_effect = other
            with self.assertRaises(OfficialProtocolError): await self.io.observe()
            self.client._fixed_script.side_effect = empty
            with self.assertRaises(OfficialProtocolError): await self.io.send('fixed write')
        self.assertEqual(self.client._fixed_script.await_count,2)
        sleep.assert_not_awaited()

    async def test_changed_context_or_project_name_fails_closed(self):
        self.client._fixed_script.side_effect = [self.connection, {'value':self.nav,'context':{'project_id':'other','timeline_id':None}}]
        with self.assertRaisesRegex(ValueError,'context'): await self.io.observe()
        self.client._fixed_script.side_effect = [self.connection, {'value':dict(self.nav, project={'id':'p','name':'Other'}),'context':self.context}]
        with self.assertRaisesRegex(ValueError,'identified context'): await self.io.observe()

    async def test_snapshot_requires_same_context(self):
        self.client._fixed_script.side_effect = [self.connection, {'value':{'context':self.context},'context':self.context}]
        self.assertEqual(await self.io.snapshot(), {'context':self.context})
        self.client._fixed_script.side_effect = [self.connection, {'value':{'context':{'project_id':'other','timeline_id':None}},'context':self.context}]
        with self.assertRaisesRegex(ValueError,'snapshot'): await self.io.snapshot()

    async def test_write_never_retries_and_rejects_malformed_envelope(self):
        self.client._fixed_script.side_effect = OSError('lost response')
        with self.assertRaises(OSError): await self.io.send('fixed script')
        self.assertEqual(self.client._fixed_script.await_count,1)
        self.client._fixed_script.side_effect = None
        self.client._fixed_script.return_value = {'value':{'success':True},'context':{'project_id':None,'timeline_id':'t'}}
        with self.assertRaises(ValueError): await self.io.send('fixed script')

    async def test_remote_or_wrong_version_rejected_before_read(self):
        for updates in ({'database_type':'PostgreSQL'}, {'resolve_version':'21.10.0'}):
            self.client._fixed_script.reset_mock()
            self.client._fixed_script.side_effect = [dict(self.connection,**updates)]
            with self.assertRaises(ValueError): await self.io.observe()
            self.assertEqual(self.client._fixed_script.await_count,1)

    async def test_root_folder_observation_preserves_null_project_and_timeline(self):
        from tests.test_resolve_navigation_compiled_flow import Resolve
        for no_project in (False, True):
            resolve=Resolve();resolve.manager.GetCurrentFolder=lambda:''
            if no_project:resolve.manager.current=None
            async def fixed(script):
                scope={'resolve':resolve};exec(script,scope);return scope['result']
            self.client._fixed_script.side_effect=fixed
            result=await self.io.observe()
            self.assertEqual(result['folder'],'')
            self.assertIsNone(result['timeline'])
            self.assertEqual(result['project'],None if no_project else {'id':'old-id','name':'Old'})

    async def test_invalid_folder_and_cloud_still_fail_before_any_write(self):
        from tests.test_resolve_navigation_compiled_flow import Resolve
        for folder in (None, [], 0):
            resolve=Resolve();resolve.manager.GetCurrentFolder=lambda:folder
            async def fixed(script):
                scope={'resolve':resolve};exec(script,scope);return scope['result']
            self.client._fixed_script.side_effect=fixed
            with self.assertRaisesRegex(ValueError,'local navigation'):await self.io.observe()
            self.assertEqual(resolve.manager.writes,[])

    def test_empty_root_name_is_only_allowed_for_bound_library_folder(self):
        from scripts.resolve_production_actions import compile_production_action
        valid={'name':'Target','expected_project_id':'p','database_name':'Local','folder_name':''}
        compile_production_action('project_manager','load_existing_bound',valid,self.context,preflight={})
        for key in ('name','expected_project_id','database_name'):
            with self.assertRaises(ValueError):
                compile_production_action('project_manager','load_existing_bound',dict(valid,**{key:''}),self.context,preflight={})
        for folder in (None, [], 0, '\x00', 'x'*4097):
            with self.assertRaises(ValueError):
                compile_production_action('project_manager','load_existing_bound',dict(valid,folder_name=folder),self.context,preflight={})

    def test_historical_nonroot_navigation_templates_keep_their_exact_hashes(self):
        from scripts.resolve_production_actions import compile_navigation_action
        context={'project_id':'old-id','timeline_id':None}
        project={'id':'old-id','name':'Old'}
        native={'context':context,'project':project,'timelines':[],'rendering':False,
                'inventory':{},'settings':{},'structure':None}
        navigation={'project':project,'projects':['Old','Target'],'rendering':False,
                    'database':'Local','folder':'Root','timelines':[],'timeline':None}
        cases=[('save',{},'5567574c17cfdafa9e041da391c966e342c5966a84266993cf8d22bfdf044a34'),('load_existing_bound',
                {'name':'Target','expected_project_id':'target-id','database_name':'Local','folder_name':'Root'},'c8aad5c3589745bd1c0795840cc51f595fc3bef99358a2e7fdd526c8b9e4513e')]
        for action,params,expected in cases:
            _,_,digest=compile_navigation_action('project_manager',action,params,context,
                preflight=native,navigation_preflight=navigation)
            self.assertEqual(digest,expected)
