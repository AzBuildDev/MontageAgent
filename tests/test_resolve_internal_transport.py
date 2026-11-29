import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import tempfile
import time
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from scripts import openmontage_audio as audio
from scripts import openmontage_preview as preview
from scripts import resolve_internal_transport as transport
from scripts import resolve_production_backend as production
from scripts.resolve_internal_queue import FileQueue, QueueError


class InternalTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.work = self.workspace / "work"
        self.work.mkdir()
        self.job = self.work / "openmontage-app-fixture"
        self.job.mkdir()
        self.plan = str(self.job / "assembly-plan.json")
        self.sha = "a" * 64
        self.params = {"plan_path": self.plan, "plan_sha256": self.sha}
        self.context = {"project_id": "project", "timeline_id": "working"}
        self.receipt = {"project": {"id": "project"}, "working_timeline": {"id": "working"}}
        self.config_path = self.work / transport.CONFIG_FILENAME

    async def test_official_route_never_reads_legacy_configuration_or_queue(self):
        self.job.joinpath('resolve-backend.json').write_text('{}')
        official=AsyncMock(return_value={'status':'official_result'})
        with patch('scripts.resolve_task_backend.task_backend',return_value={'backend':'blackmagic-official-stdio-v1'}), \
             patch.object(production,'execute_official_business',official), \
             patch.object(transport,'_config',side_effect=AssertionError('legacy config must not be read')):
            self.assertEqual(await self.execute(),{'status':'official_result'})
        official.assert_awaited_once_with(self.workspace,'inspect_live',self.params)

    async def test_official_failure_or_missing_result_never_falls_back(self):
        self.job.joinpath('resolve-backend.json').write_text('{}')
        for result in (None,RuntimeError('unknown native outcome')):
            official=AsyncMock(side_effect=result if isinstance(result,Exception) else None,return_value=result)
            with patch('scripts.resolve_task_backend.task_backend',return_value={'backend':'blackmagic-official-stdio-v1'}), \
                 patch.object(production,'execute_official_business',official), \
                 patch.object(transport,'_config',side_effect=AssertionError('legacy config must not be read')):
                with self.assertRaises((transport.InternalTransportError,RuntimeError)):
                    await self.execute()
            self.assertEqual(official.await_count,1)

    async def test_invalid_immutable_route_rejects_before_official_or_legacy_dispatch(self):
        self.job.joinpath('resolve-backend.json').write_text('{}')
        official=AsyncMock()
        with patch('scripts.resolve_task_backend.task_backend',side_effect=ValueError('changed PIN')), \
             patch.object(production,'execute_official_business',official), \
             patch.object(transport,'_config',side_effect=AssertionError('legacy config must not be read')):
            with self.assertRaises(ValueError):await self.execute()
        official.assert_not_awaited()

    def configure(self, *, context=None, max_ttl=1800, host_lifetime_seconds=3600, start_host=True, session_name='internal-session'):
        queue = FileQueue.create(self.work / session_name, context=context or self.context,
            allowlist={transport.BUSINESS_TOOL: list(transport._ACTION_KEYS)}, max_ttl=max_ttl)
        self.addCleanup(queue.close)
        if start_host:
            queue.publish_host_record("started", {"started_at": time.time(),
                "expires_at": time.time() + host_lifetime_seconds})
        value = {"format": "resolve-internal-transport-1", "session_directory": str(queue.directory),
            "session_sha256": queue.session_sha256, "client_code_sha256": transport.client_code_sha256()}
        self.config_path.write_text(json.dumps(value))
        self.config_path.chmod(0o600)
        return queue, value

    async def consume(self, queue, handler):
        for _ in range(100):
            result = queue.process_one(lambda: self.context, handler)
            if result is not None:
                return result
            await asyncio.sleep(0.01)
        raise AssertionError("client never submitted a request")

    async def execute(self, action="inspect_live", params=None):
        with patch.object(preview, "load_job", return_value=(self.job, {}, self.receipt)):
            return await transport.maybe_execute_internal_business(self.workspace, action, params or self.params)




    async def test_retired_transport_never_reads_config_or_opens_queue(self):
        for state in ('absent','valid','malformed','symlink'):
            with self.subTest(state=state):
                if self.config_path.exists() or self.config_path.is_symlink(): self.config_path.unlink()
                if state=='valid': self.config_path.write_text(json.dumps({'format':'resolve-internal-transport-1'}))
                elif state=='malformed': self.config_path.write_text('{bad')
                elif state=='symlink': self.config_path.symlink_to(self.work/'missing.json')
                with patch.object(transport,'_config',side_effect=AssertionError('retired config read')), \
                     patch.object(FileQueue,'open',side_effect=AssertionError('retired queue opened')):
                    for action in ('inspect_live','capture_picture','apply_music','render_final','unsupported'):
                        with self.assertRaisesRegex(transport.InternalTransportError,'旧 MCP 已停用'):
                            await self.execute(action)
                self.assertEqual(list(self.work.rglob('request-*.json')),[])

    async def test_retired_host_state_never_permits_submission(self):
        for state in ('unstarted','expired','started','stopped'):
            with self.subTest(state=state):
                queue,_=self.configure(start_host=False,session_name='session-'+state)
                if state=='expired': queue.publish_host_record('started',{'expires_at':time.time()-1})
                if state=='started': queue.publish_host_record('started',{'expires_at':time.time()+3600})
                if state=='stopped': queue.publish_host_record('stopped',{'test_fixture':True})
                with self.assertRaisesRegex(transport.InternalTransportError,'旧 MCP 已停用'):
                    await self.execute()
                self.assertEqual(list(queue.directory.glob('request-*.json')),[])

    async def test_legacy_music_capture_and_render_wrappers_cannot_fall_back(self):
        for module,wrapper,extra in ((audio,audio.apply_music,'music.json'),
                (preview,preview.run_preview,'frames'),(preview,preview.run_final_render,'prepared_music'),
                (preview,preview.run_final_reinspection,'render.json')):
            with self.subTest(wrapper=wrapper.__name__), \
                 patch.object(module,'stdio_client',side_effect=AssertionError('old MCP started')) as connect:
                with self.assertRaisesRegex(transport.InternalTransportError,'旧 MCP 已停用'):
                    await wrapper(self.workspace,self.plan,self.sha,extra)
                connect.assert_not_called()

    async def test_bad_code_pin_and_session_pin_reject_before_submission(self):
        queue, config = self.configure()
        for key in ("client_code_sha256", "session_sha256"):
            damaged = {**config, key: "0" * 64}
            self.config_path.write_text(json.dumps(damaged))
            with self.assertRaises((transport.InternalTransportError, QueueError)):
                value=transport._config(self.workspace)
                with FileQueue.open(value['session_directory']) as retained:
                    retained.verify_session(value['session_sha256'])
        self.assertEqual(list(queue.directory.glob("request-*.json")), [])



    async def test_invalid_config_never_uses_audio_stdio_fallback(self):
        self.config_path.write_text("{}")
        with patch.object(audio, "stdio_client", side_effect=AssertionError("external fallback")) as stdio:
            with self.assertRaises(transport.InternalTransportError):
                await audio.apply_music(self.workspace, self.plan, self.sha, str(self.job / "music.json"))
        stdio.assert_not_called()



    async def test_fixed_capture_dispatch_forces_frames_and_rejects_request_selected_operation(self):
        call = AsyncMock()
        expected = {"status": "frames_ready_for_review", "final_film": False}
        with patch.object(preview, "run_preview_with_call", new=AsyncMock(return_value=expected)) as capture:
            self.assertEqual(await transport.execute_business_with_call(
                call, self.workspace, "capture_picture", self.params), expected)
            capture.assert_awaited_once_with(call, self.workspace, self.plan, self.sha, operation="frames")
            for forbidden in ({"operation": "render"}, {"inspector_python": "/untrusted/python"}):
                with self.assertRaises(transport.InternalTransportError):
                    await transport.execute_business_with_call(call, self.workspace, "capture_picture",
                        {**self.params, **forbidden})
            self.assertEqual(capture.await_count, 1)





    async def test_fixed_host_dispatch_reuses_existing_callback_and_validates_first(self):
        call = AsyncMock()
        with (patch.object(preview, "load_job", return_value=(self.job, {}, self.receipt)),
              patch.object(preview, "inspect_live", new=AsyncMock(return_value=({"id": "working"}, [], []))) as inspect):
            result = await transport.execute_business_with_call(call, self.workspace, "inspect_live", self.params)
            self.assertEqual(result["status"], "live_inspected")
            self.assertFalse(result["final_film"])
            inspect.assert_awaited_once_with(call, self.receipt)
        with patch.object(preview, "load_job", side_effect=AssertionError("unexpected read")):
            with self.assertRaises(transport.InternalTransportError):
                await transport.execute_business_with_call(call, self.workspace, "inspect_live", {**self.params, "extra": True})

    async def test_internal_render_requires_inspector_before_native_work(self):
        with patch.object(preview, "load_job", side_effect=AssertionError("native work started")) as job:
            with self.assertRaisesRegex(transport.InternalTransportError, "independent Python"):
                await transport.execute_business_with_call(AsyncMock(), self.workspace, "render_final",
                    {**self.params, "audio_mode": "prepared_music"})
        job.assert_not_called()

    async def test_embedded_inspector_uses_pinned_python_through_to_thread(self):
        python = str(Path(sys.executable).absolute())
        descriptor = {"path": python, "sha256": hashlib.sha256(Path(python).read_bytes()).hexdigest()}
        original_executable = sys.executable
        async def fake_render(*_):
            return await asyncio.to_thread(preview.probe_preview, self.workspace, self.job / "Film.mp4")
        with (patch.object(preview, "load_job", return_value=(self.job, {}, self.receipt)),
              patch.object(preview, "render_final", new=AsyncMock(side_effect=fake_render)),
              patch.object(preview, "engine_root", return_value=self.workspace),
              patch.object(preview.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout='{}')) as run,
              patch.object(transport, "sys", SimpleNamespace(executable="/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/MacOS/Resolve"))):
            result = await transport.execute_business_with_call(AsyncMock(), self.workspace, "render_final",
                {**self.params, "audio_mode": "prepared_music"}, inspector_python=descriptor)
            self.assertEqual(result, {})
            self.assertEqual(run.call_args.args[0][0], python)
            self.assertNotIn("Resolve.app", run.call_args.args[0][0])
        self.assertEqual(sys.executable, original_executable)
        self.assertEqual(transport.business_inspector_python(), Path(original_executable))



if __name__ == "__main__":
    unittest.main()
