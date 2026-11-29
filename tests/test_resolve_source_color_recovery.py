import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from scripts import resolve_source_color_recovery as recovery
from scripts import openmontage_source_color_execution as execution


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.job = Path(self.temp.name).resolve()
        self.prepared = {'inspection_receipt_path': 'inspection', 'look': 'natural_sdr'}
        self.path = self.job / 'prepared.json'
        self.path.write_text(json.dumps(self.prepared))
        self.binding = {'workspace': str(self.job), 'plan_path': str(self.job / 'plan.json'),
            'plan_sha256': 'a'*64, 'origin': {'session_directory': 'origin', 'session_sha256': 'b'*64},
            'context': {'project_id':'p', 'timeline_id':'t'}, 'failed_request_id': 'c'*32,
            'prepared_receipt_path': str(self.path), 'prepared_sha256': 'd'*64}
        self.read = lambda p: p.read_bytes()

    async def run_inspect(self, actual=None, binding_effect=None):
        def verify(*args):
            recovery.no_claim(self.job)
            return copy.deepcopy(self.binding)
        with patch.object(recovery, 'failed_binding', side_effect=binding_effect or verify), \
             patch('scripts.openmontage_preview.load_job', return_value=(self.job, {}, {})), \
             patch('scripts.openmontage_source_color_preparation.prepare_source_color',
                   new=AsyncMock(return_value=self.prepared if actual is None else actual)):
            return await recovery.inspect_failed(AsyncMock(), self.binding, self.read)

    async def test_retirement_survives_module_reload_and_common_execution_loader(self):
        result = await self.run_inspect()
        self.assertEqual(result['status'], recovery.STATUS)
        with self.assertRaisesRegex(ValueError, 'permanently retired'):
            execution.load_prepared(self.job, self.binding['plan_sha256'], str(self.path))
        import importlib
        importlib.reload(recovery)
        with self.assertRaisesRegex(ValueError, 'permanently retired'):
            recovery.reject_replay(self.job, str(self.path), self.binding['plan_sha256'])
        recovery.reject_replay(self.job, str(self.job/'new-preparation.json'), self.binding['plan_sha256'])

    async def test_grade_geometry_drift_does_not_retire_or_unlock(self):
        with self.assertRaisesRegex(ValueError, 'parent grade'):
            await self.run_inspect(actual={**self.prepared, 'before_grades': ['changed']})
        self.assertFalse(list(self.job.glob('source-color-failed-preparation-*')))

    async def test_claim_appearing_during_readback_fails(self):
        calls = 0
        def verify(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                (self.job/'source-color-execution-claim.json').write_text('{}')
            recovery.no_claim(self.job)
            return self.binding
        with self.assertRaisesRegex(ValueError, 'may have mutated'):
            await self.run_inspect(binding_effect=verify)
        self.assertFalse(list(self.job.glob('source-color-failed-preparation-*')))

    async def test_evidence_change_during_readback_fails(self):
        with self.assertRaisesRegex(ValueError, 'parent grade'):
            await self.run_inspect(binding_effect=[self.binding, {**self.binding, 'prepared_sha256': 'changed'}])
        self.assertFalse(list(self.job.glob('source-color-failed-preparation-*')))

    async def test_retirement_write_failure_cannot_report_success(self):
        with patch('scripts.source_color_receipts.publish_json', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                await self.run_inspect()

    async def test_changed_retirement_rejected(self):
        await self.run_inspect()
        p = next(self.job.glob('source-color-failed-preparation-*'))
        p.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'invalidation changed'):
            await self.run_inspect()
        with self.assertRaisesRegex(ValueError, 'invalid failed preparation registry'):
            recovery.reject_replay(self.job, str(self.path), self.binding['plan_sha256'])

    def test_dangling_claim_is_also_blocking(self):
        (self.job/'source-color-execution-claim.json').symlink_to(self.job/'missing')
        with self.assertRaises(ValueError):
            recovery.no_claim(self.job)

class EmbeddedStderrTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_process_uses_real_descriptor_with_embedded_console(self):
        import sys
        import subprocess
        from contextlib import asynccontextmanager
        class Console:
            def write(self, value): pass
            def flush(self): pass
        observed = []
        async def execute_local(call, advanced, *args, **kwargs):
            fixture=Path(__file__).resolve().parent/'fixtures/source-color-neutral-native.drx'
            parsed=await advanced('parse',{'drxPath':str(fixture)})
            observed.append(len(parsed['nodes']))
            return {'ok':True}
        @asynccontextmanager
        async def transport(server, *, errlog):
            # Actual child spawn: the regression was subprocess asking stderr.fileno().
            completed = subprocess.run([sys.executable, '-c', 'import sys;sys.stderr.write("test")'],
                                       stderr=errlog, check=True)
            observed.append(completed.returncode)
            yield (None, None)
        class Client:
            def __init__(self, *args): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def initialize(self): pass
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root/'.claude').mkdir()
            (root/'.claude/montage-mcp.json').write_text(json.dumps({'mcpServers': {
                'davinci-resolve-advanced': {'command': sys.executable, 'args': []}}}))
            with patch.object(sys, 'stderr', Console()), patch.object(execution, 'load_prepared'), \
                 patch.object(execution, 'stdio_client', side_effect=AssertionError('old MCP started')), \
                 patch.object(execution, 'execute_source_color', side_effect=execute_local):
                value = await execution.execute_source_color_with_call(AsyncMock(), root, root, {}, {}, 'sha', 'prepared')
            self.assertEqual(value, {'ok':True})
            self.assertEqual(len(observed),1)
            self.assertGreater(observed[0],0)

class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        import hashlib
        from scripts.resolve_internal_queue import FileQueue
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve(); self.job = self.root/'work/openmontage-app-test'
        self.job.mkdir(parents=True)
        self.plan = self.job/'assembly-plan.json'; self.plan.write_text('{}')
        self.receipt = {'project':{'id':'p'}, 'working_timeline':{'id':'t'}}
        (self.job/'resolve-receipt.json').write_text(json.dumps(self.receipt))
        self.sha = 'a'*64; self.context = {'project_id':'p','timeline_id':'t'}
        self.prepared = self.job/'source-color-preparation-test.json'
        from scripts.openmontage_source_color_preparation import READY
        self.prepared.write_text(json.dumps({'status':READY, 'plan_sha256':self.sha}))
        self.folder = self.root/'work/resolve-connection-test'; self.folder.mkdir()
        self.queue = FileQueue.create(self.folder/'session', context=self.context,
            allowlist={'openmontage_business':['apply_source_color','inspect_live']})
        self.addCleanup(self.queue.close)
        self.origin = {'session_directory':str(self.queue.directory), 'session_sha256':self.queue.session_sha256}
        pins = {str(self.root/'scripts/fixture.py'):'b'*64}
        self.manifest = {'expected_code_hashes': pins, 'session_directory':str(self.queue.directory),
            'expected_session_sha256':self.queue.session_sha256,
            'business_binding':{'plan_path':str(self.plan), 'plan_sha256':self.sha}}
        self.manifest_path = self.folder/'launch_manifest.json'
        self.manifest_path.write_text(json.dumps(self.manifest))
        normalized = {'scripts/fixture.py':'b'*64}
        fingerprint = hashlib.sha256(json.dumps(normalized, sort_keys=True, separators=(',',':')).encode()).hexdigest()
        p = patch.object(recovery, 'AUDITED_CODESET', fingerprint); p.start(); self.addCleanup(p.stop)
        p = patch('scripts.openmontage_preview.load_job', return_value=(self.job, {}, self.receipt)); p.start(); self.addCleanup(p.stop)
        self.queue.publish_host_record('started', {'startup_manifest_sha256': hashlib.sha256(
            '\n'.join(k+':'+pins[k] for k in sorted(pins)).encode()).hexdigest()})
        self.queue.publish_host_record('stopped', {'failed_business_action':'apply_source_color', 'business_error_type':'AttributeError'})
        self.add_failure()

    def add_failure(self):
        self.queue.submit('openmontage_business','apply_source_color', {'plan_path':str(self.plan),
            'plan_sha256':self.sha,'prepared_receipt_path':str(self.prepared)})
        def fail(*args): raise AttributeError('console has no fileno')
        self.queue.process_one(lambda:self.context, fail)

    def binding(self):
        return recovery.failed_binding(self.root, str(self.plan), self.sha, self.origin, lambda p:p.read_bytes())

    def test_original_records_preserved(self):
        before = {p.name:p.read_bytes() for p in self.queue.directory.iterdir()}
        self.assertEqual(self.binding()['mode'], recovery.MODE)
        self.assertEqual(before, {p.name:p.read_bytes() for p in self.queue.directory.iterdir()})

    def test_changed_code_and_task_manifest_rejected(self):
        for key,value in [('expected_code_hashes',{}), ('business_binding',{'plan_path':'other','plan_sha256':self.sha})]:
            modified = {**self.manifest,key:value}; self.manifest_path.write_text(json.dumps(modified))
            with self.assertRaises(ValueError): self.binding()
        self.manifest_path.write_text(json.dumps(self.manifest))
        self.binding()

    def test_missing_stopped_rejected(self):
        (self.queue.directory/'host-stopped.json').unlink()
        with self.assertRaisesRegex(ValueError,'stopped'): self.binding()

    def test_foreign_pending_request_rejected(self):
        # Queue itself blocks submission after an unknown result; recovery never clears it.
        from scripts.resolve_internal_queue import SessionBlocked
        with self.assertRaises(SessionBlocked): self.add_failure()

class ConnectionRecoveryTests(unittest.TestCase):
    def test_only_complete_matching_durable_recovery_unlocks(self):
        import hashlib
        import time
        from scripts import resolve_internal_connection as connection
        from scripts import resolve_internal_transport as transport
        from scripts.resolve_internal_queue import FileQueue
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); job = root/'work/openmontage-app-test'; job.mkdir(parents=True)
            folder = root/'work/resolve-connection-recovery'; folder.mkdir()
            context = {'project_id':'p','timeline_id':'t'}; sha = 'a'*64; plan = str(job/'assembly-plan.json')
            origin = {'session_directory':'retained-origin','session_sha256':'b'*64}
            binding = {'mode':recovery.MODE,'plan_sha256':sha,'origin':origin,
                'failed_request_id':'c'*32,'prepared_receipt_path':str(job/'old.json'),'prepared_sha256':'d'*64}
            result = {**{k:v for k,v in binding.items() if k != 'mode'}, 'status':recovery.STATUS,
                'context':context,'parent_unchanged':True,'claim_absent':True,
                'original_preparation_replay_forbidden':True,'final_film':False}
            retired = job/('source-color-failed-preparation-'+binding['failed_request_id']+'.json')
            with FileQueue.create(folder/'session', context=context, allowlist={transport.BUSINESS_TOOL:['inspect_live']}) as queue:
                connection._new(folder/'recovery-origin.json', origin)
                launcher = folder/'console_launcher.py'; connection._new(launcher,b'# fixture')
                connection._new(folder/'connection.json', {'format':connection.FORMAT,'session_id':queue.session_id,
                    'session_sha256':queue.session_sha256,'plan_path':plan,'plan_sha256':sha,
                    'launcher_sha256':hashlib.sha256(launcher.read_bytes()).hexdigest()})
                connection._new(root/'work'/transport.CONFIG_FILENAME, {'format':'resolve-internal-transport-1',
                    'session_directory':str(queue.directory),'session_sha256':queue.session_sha256,
                    'client_code_sha256':transport.client_code_sha256()})
                queue.publish_host_record('started', {'started_at':time.time()-1,'expires_at':time.time()+60})
                queue.publish_host_record('stopped', {'status':'readback_finished'})
                with patch('scripts.resolve_internal_bootstrap.failed_binding', return_value=binding):
                    retired.write_text(json.dumps(result))
                    queue.submit(transport.BUSINESS_TOOL,'inspect_live',{'plan_path':plan,'plan_sha256':sha})
                    self.assertFalse(connection.inspect(root)['can_prepare'])
                    queue.process_one(lambda:context, lambda *_:result)
                    self.assertTrue(connection.inspect(root)['can_prepare'])
                    retired.unlink()
                    self.assertFalse(connection.inspect(root)['can_prepare'])
                    for key,value in [('prepared_sha256','changed'),('failed_request_id','e'*32),('origin',{}),('plan_sha256','f'*64)]:
                        retired.write_text(json.dumps({**result,key:value}))
                        self.assertFalse(connection.inspect(root)['can_prepare'],key)
