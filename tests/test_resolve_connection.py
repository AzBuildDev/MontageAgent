from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import json

from scripts import resolve_connection as connection


def tool(value):
    return {'content': [{'type': 'text', 'text': json.dumps(value)}]}


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.identity = {'project_id': 'p', 'project_name': 'parent', 'timeline_id': 't', 'timeline_name': 'source'}
        self.client = SimpleNamespace(server={'version': '21.1'}, request=AsyncMock(return_value=tool({'running': True})))
        self.manager = AsyncMock()
        self.manager.__aenter__.return_value = self.client
        self.factory = patch.object(connection, 'OfficialMCP', return_value=self.manager)
        self.factory.start(); self.addCleanup(self.factory.stop)
        self.call = AsyncMock(return_value={'identity': self.identity, 'database_type': 'Disk', 'resolve_version': '21.1.0.14'})
        self.actions = patch.object(connection, 'OfficialActions', return_value=self.call)
        self.actions.start(); self.addCleanup(self.actions.stop)
        self.listener = AsyncMock(return_value=None)
        listener_patch = patch.object(connection, '_listener_conflict_message', self.listener)
        listener_patch.start(); self.addCleanup(listener_patch.stop)

    async def test_inspect_uses_status_and_real_identity_without_launch_or_write_readiness(self):
        value = await connection.inspect_connection(self.root)
        self.assertTrue(value['read_verified'])
        self.assertFalse(value['write_ready'])
        self.assertEqual(value['write_capabilities'], [])
        self.assertIs(value['native_write_pending'],False)
        self.assertEqual(value['production_commands'],sorted(connection.OFFICIAL_BUSINESS_COMMANDS))
        self.client.request.assert_awaited_once_with('tools/call', {'name': 'get_resolve_status', 'arguments': {}})
        self.call.assert_awaited_once_with('connection', 'context')

    async def test_connect_launches_once_then_separately_verifies_identity(self):
        self.client.request.side_effect = [tool({}), tool({'running': True})]
        self.assertEqual((await connection.inspect_connection(self.root, launch=True))['state'], 'connected')
        self.assertEqual(self.client.request.await_count, 2)

    async def test_status_running_is_insufficient_and_cloud_or_wrong_id_types_reject(self):
        for context in [None, {}, {'identity': self.identity, 'database_type': 'Cloud', 'resolve_version': '21.1.0'},
            {'identity': {**self.identity, 'project_id': True}, 'database_type': 'Disk', 'resolve_version': '21.1.0'}]:
            self.call.return_value = context or {}
            with self.assertRaises(ValueError): await connection.inspect_connection(self.root)

    async def test_not_running_never_calls_script_or_marks_connected(self):
        self.client.request.return_value = tool({'running': False})
        value = await connection.inspect_connection(self.root)
        self.assertEqual(value['state'], 'not_running')
        self.assertFalse(value['read_verified'])
        self.assertFalse(value['write_ready'])
        self.assertIs(value['native_write_pending'],False)
        self.assertEqual(value['production_commands'],sorted(connection.OFFICIAL_BUSINESS_COMMANDS))
        self.call.assert_not_awaited()

    async def test_legacy_binding_does_not_launch_official_or_promote_old_task(self):
        with patch.object(connection, 'task_backend', return_value={'backend': connection.LEGACY}):
            value = await connection.inspect_connection(self.root, plan_path='/plan', plan_sha256='a' * 64, launch=True)
        self.assertEqual(value['state'], 'legacy_task')
        self.manager.__aenter__.assert_not_awaited()
        self.assertFalse(value['write_ready'])
        self.assertEqual(value['production_commands'],[])
        self.assertIs(value['native_write_pending'],False)

    async def test_missing_half_of_job_binding_rejected(self):
        with self.assertRaises(ValueError): await connection.inspect_connection(self.root, plan_path='/plan')
        self.manager.__aenter__.assert_not_awaited()

    def pending(self,name):
        work=self.root/'work';work.mkdir(exist_ok=True)
        path=work/name;path.write_text('{}');return path

    async def test_readonly_inspection_reports_pending_without_granting_writes(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION):
            path=self.pending(name)
            value=await connection.inspect_connection(self.root)
            self.assertIs(value['native_write_pending'],True)
            self.assertTrue(value['read_verified'])
            self.assertFalse(value['write_ready']);self.assertEqual(value['write_capabilities'],[])
            self.assertEqual(value['production_commands'],sorted(connection.OFFICIAL_BUSINESS_COMMANDS))
            path.unlink()
        self.assertTrue(all(call.args[1]['name']=='get_resolve_status' for call in self.client.request.await_args_list))

    async def test_pending_missing_sources_is_advisory_and_requires_matching_authorities(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
        from scripts.openmontage_resolve import plan_sha256
        work=self.root/'work';work.mkdir(exist_ok=True)
        job=work/'openmontage-app-test';job.mkdir()
        existing=self.root/'present.mov';existing.write_bytes(b'x')
        missing=self.root/'missing.mov'
        plan={'format':'openmontage-resolve-assembly-1','resolve_backend':connection.OFFICIAL,
              'shots':[{'source_path':str(existing)}, {'source_path':str(missing)}, {'source_path':str(missing)}]}
        digest=plan_sha256(plan);plan['plan_sha256']=digest
        (job/'assembly-plan.json').write_text(json.dumps(plan))
        from scripts.resolve_task_backend import bind_new_job
        bind_new_job(self.root,str(job/'assembly-plan.json'),digest)
        marker={'job_id':job.name,'plan_sha256':digest,'journal_directory':str(job/'journal')}
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION):
            (work/name).write_text(json.dumps(marker))
        result=await connection.inspect_connection(self.root)
        self.assertEqual(result['pending_missing_source_count'],1)
        self.assertTrue(result['native_write_pending']);self.assertFalse(result['write_ready'])
        (work/OFFICIAL_NATIVE_SESSION).write_text(json.dumps(dict(marker,job_id='other')))
        result=await connection.inspect_connection(self.root)
        self.assertIsNone(result['pending_missing_source_count']);self.assertTrue(result['native_write_pending'])

    async def test_launch_pending_rejected_before_opening_official_client(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION):
            path=self.pending(name)
            with self.assertRaisesRegex(ValueError,'待核对'):
                await connection.inspect_connection(self.root,launch=True)
            path.unlink()
        self.manager.__aenter__.assert_not_awaited();self.client.request.assert_not_awaited()

    async def test_pending_appearing_when_client_opens_stops_launch_dispatch(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE
        async def opened():
            self.pending(ACTIVE_NATIVE_WRITE)
            return self.client
        self.manager.__aenter__.side_effect=opened
        with self.assertRaisesRegex(ValueError,'待核对'):
            await connection.inspect_connection(self.root,launch=True)
        self.client.request.assert_not_awaited();self.call.assert_not_awaited()

    async def test_pending_field_is_refreshed_after_readonly_status_request(self):
        from scripts.resolve_internal_instance import OFFICIAL_NATIVE_SESSION
        async def status(*args,**kwargs):
            self.pending(OFFICIAL_NATIVE_SESSION)
            return tool({'running':False})
        self.client.request.side_effect=status
        value=await connection.inspect_connection(self.root)
        self.assertIs(value['native_write_pending'],True)
        self.assertFalse(value['read_verified']);self.assertFalse(value['write_ready'])

    async def test_pending_field_is_refreshed_after_readonly_identity_request(self):
        from scripts.resolve_internal_instance import OFFICIAL_NATIVE_SESSION
        async def context(*args,**kwargs):
            self.pending(OFFICIAL_NATIVE_SESSION)
            return {'identity':self.identity,'database_type':'Disk','resolve_version':'21.1.0.14'}
        self.call.side_effect=context
        value=await connection.inspect_connection(self.root)
        self.assertIs(value['native_write_pending'],True)
        self.assertTrue(value['read_verified']);self.assertFalse(value['write_ready'])




    async def test_overlap_explains_unreachable_interface_without_changing_authority_or_shape(self):
        self.client.request.return_value=tool({'running':False})
        self.listener.return_value='TCP 49153 与 Ollama 重叠；仅隐藏窗口不会释放端口。'
        value=await connection.inspect_connection(self.root)
        self.assertEqual(value['state'],'not_running');self.assertIn('Ollama',value['message'])
        self.assertFalse(value['read_verified']);self.assertFalse(value['write_ready']);self.assertEqual(value['write_capabilities'],[])
        self.assertIsNone(value['project_id']);self.assertIsNone(value['timeline_id']);self.call.assert_not_awaited()
        self.client.request.assert_awaited_once_with('tools/call',{'name':'get_resolve_status','arguments':{}})

    async def test_known_overlap_and_false_sdk_status_does_not_launch_again(self):
        self.listener.return_value='TCP 49153 与 Ollama 重叠'
        self.client.request.return_value=tool({'running':False})
        value=await connection.inspect_connection(self.root,launch=True)
        self.assertEqual(value['state'],'not_running');self.assertFalse(value['read_verified'])
        self.client.request.assert_awaited_once_with('tools/call',{'name':'get_resolve_status','arguments':{}})
        self.call.assert_not_awaited()

    async def test_successful_sdk_identity_is_not_downgraded_by_local_listener_names(self):
        self.listener.return_value='overlap observation'
        value=await connection.inspect_connection(self.root)
        self.assertEqual(value['state'],'connected');self.listener.assert_not_awaited()
        self.client.request.side_effect=[tool({'running':True}),tool({}),tool({'running':True})]
        self.client.request.reset_mock();self.call.reset_mock()
        value=await connection.inspect_connection(self.root,launch=True)
        self.assertEqual(value['state'],'connected')
        self.assertEqual(sum(c.args[1]['name']=='launch_resolve' for c in self.client.request.await_args_list),1)
        self.call.assert_awaited_once_with('connection','context')

    async def test_overlap_never_masks_malformed_sdk_status_or_errors(self):
        self.listener.return_value='overlap observation'
        for value in ({'running':1},{'running':'false'},{'error':'failure'}):
            self.client.request.side_effect=None;self.client.request.return_value=tool(value)
            with self.subTest(value=value),self.assertRaises(ValueError):await connection.inspect_connection(self.root,launch=True)
        self.client.request.side_effect=TimeoutError('SDK timeout')
        with self.assertRaises(TimeoutError):await connection.inspect_connection(self.root)

    async def test_pending_appearing_during_listener_observation_is_not_cleared(self):
        from scripts.resolve_internal_instance import OFFICIAL_NATIVE_SESSION
        self.client.request.return_value=tool({'running':False})
        async def probe():self.pending(OFFICIAL_NATIVE_SESSION);return 'overlap observation'
        self.listener.side_effect=probe
        value=await connection.inspect_connection(self.root)
        self.assertTrue(value['native_write_pending']);self.assertFalse(value['write_ready'])
        self.assertTrue((self.root/'work'/OFFICIAL_NATIVE_SESSION).exists())

    async def test_pending_during_launch_preflight_still_blocks_dispatch(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE
        async def probe():self.pending(ACTIVE_NATIVE_WRITE);return 'overlap observation'
        self.listener.side_effect=probe
        with self.assertRaises(ValueError):await connection.inspect_connection(self.root,launch=True)
        self.client.request.assert_not_awaited()

if __name__ == '__main__':
    unittest.main()
