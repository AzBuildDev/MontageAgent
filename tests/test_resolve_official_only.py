import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import resolve_task_backend as routing
from scripts.direct_v2_resolve import _server_from_config
from scripts.resolve_offline_drx import offline_drx


class OfficialOnlyTests(unittest.TestCase):
    def test_new_workspaces_and_old_policy_both_select_official(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();(root/'work').mkdir()
            self.assertEqual(routing.deployment_backend(root),routing.OFFICIAL)
            (root/'work'/routing.POLICY).write_text(json.dumps({'format':'montage-resolve-backend-policy-1','backend':routing.LEGACY}))
            self.assertEqual(routing.deployment_backend(root),routing.OFFICIAL)

    def test_old_config_cannot_start_subprocess(self):
        with patch('pathlib.Path.read_text',side_effect=AssertionError('legacy config read')):
            with self.assertRaisesRegex(ValueError,'旧 MCP 已停用'):
                _server_from_config(Path('/unused'))
        with self.assertRaisesRegex(ValueError,'旧 MCP 已停用'):
            routing.require_legacy(None,None,None)

    def test_offline_codec_rejects_arbitrary_action_before_process(self):
        with patch('subprocess.run',side_effect=AssertionError('unexpected subprocess')):
            with self.assertRaisesRegex(ValueError,'unsupported'):
                asyncio.run(offline_drx('run_script',{}))

class OfflineDRXIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_parse_merge_result_is_clean_json_and_preserves_input(self):
        import hashlib
        source=Path(__file__).resolve().parent/'fixtures/source-color-neutral-native.drx'
        before=hashlib.sha256(source.read_bytes()).hexdigest()
        parsed=await offline_drx('parse',{'drxPath':str(source)})
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp).resolve()/'merged.drx'
            merged=await offline_drx('merge',{'basePath':str(source),
                'newNodes':[{'label':'Test','params':{'saturation':50}}], 'outputPath':str(target)})
            self.assertEqual(merged['outputPath'],str(target))
            after=await offline_drx('parse',{'drxPath':str(target)})
            self.assertEqual(len(after['nodes']),len(parsed['nodes'])+1)
            with self.assertRaisesRegex(ValueError,'already exists'):
                await offline_drx('merge',{'basePath':str(source),'newNodes':[], 'outputPath':str(target)})
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(),before)

    async def test_checksum_closed_codec_runs_outside_workspace(self):
        import hashlib
        import json
        import os
        import shutil
        import subprocess
        root=Path(__file__).resolve().parents[1]
        manifest=json.loads((root/'packaging/macos-offline-drx-codec.json').read_text())
        self.assertEqual(manifest['format'],'montage-offline-drx-codec-closure-1')
        paths=set()
        with tempfile.TemporaryDirectory(prefix='isolated drx ') as tmp:
            stage=Path(tmp).resolve()
            for row in manifest['files']:
                rel=Path(row['path'])
                self.assertFalse(rel.is_absolute());self.assertNotIn('..',rel.parts)
                self.assertNotIn(row['path'],paths);paths.add(row['path'])
                self.assertTrue(row['path'].startswith('vendor/davinci-resolve-mcp/'))
                source=root/rel
                self.assertFalse(source.is_symlink())
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(),row['sha256'])
                target=stage/rel;target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,target)
            (stage/'scripts').mkdir();shutil.copy2(root/'scripts/resolve_offline_drx.mjs',stage/'scripts')
            fixture=stage/'neutral.drx';shutil.copy2(root/'tests/fixtures/source-color-neutral-native.drx',fixture)
            env=dict(os.environ);env.pop('NODE_PATH',None)
            def execute(action,args):
                result=subprocess.run([shutil.which('node'),str(stage/'scripts/resolve_offline_drx.mjs')],
                    input=json.dumps({'action':action,'args':args}),cwd=stage,env=env,capture_output=True,text=True,timeout=30)
                self.assertEqual(result.returncode,0,result.stderr[-1000:])
                return json.loads(result.stdout)
            parsed=execute('parse',{'drxPath':str(fixture)})
            merged=stage/'merged.drx'
            execute('merge',{'basePath':str(fixture),'newNodes':[{'params':{'saturation':50}}],'outputPath':str(merged)})
            after=execute('parse',{'drxPath':str(merged)})
            self.assertEqual(len(after['nodes']),len(parsed['nodes'])+1)
