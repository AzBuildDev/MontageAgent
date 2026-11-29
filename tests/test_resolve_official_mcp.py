import asyncio
import json
import os
import signal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import resolve_official_mcp as mcp
from scripts.resolve_official_actions import OfficialActions, OfficialActionError, compile_action


def envelope(value, **extra):
    return {'content': [{'type': 'text', 'text': json.dumps(value)}], **extra}


class ResultTests(unittest.TestCase):
    def test_fixed_capture_error_retains_only_safe_reported_hint(self):
        raw='ValueError: original playhead restoration failed; /private/source credential=test-only'
        diagnostic=mcp.tool_error_diagnostic(raw)
        self.assertEqual(diagnostic['reported_fixed_assertion'],'capture_restore_failed')
        self.assertEqual(diagnostic['exception_type'],'ValueError')
        self.assertNotIn('private',json.dumps(diagnostic));self.assertNotIn('test-only',json.dumps(diagnostic))

    def test_multiple_reported_assertions_do_not_select_one_cause(self):
        diagnostic=mcp.tool_error_diagnostic('native frame export failed; original playhead restoration failed')
        self.assertEqual(diagnostic['reported_fixed_assertion'],'ambiguous')

    def test_reported_assertion_vocabulary_matches_fixed_native_capture_boundaries(self):
        from scripts.resolve_production_actions import ACTION
        body=ACTION['timeline','capture_frame'].body
        self.assertTrue(all(message in body for message in mcp._FIXED_CAPTURE_FAILURES.values()))

    def test_operation_evidence_revalidates_and_strips_extra_protocol_fields(self):
        diagnostic={'reason':'official_script_error','exception_type':'ValueError','error_sha256':'a'*64,
            'reported_fixed_assertion':'capture_export_failed','raw':'credential=test-only /private/media'}
        error=mcp.OfficialProtocolError('private error message',diagnostic=diagnostic)
        evidence=mcp.operation_failure_evidence(error)
        self.assertEqual(evidence['kind'],'official_protocol_error')
        self.assertEqual(evidence['diagnostic']['reported_fixed_assertion'],'capture_export_failed')
        self.assertNotIn('private',json.dumps(evidence));self.assertNotIn('test-only',json.dumps(evidence))
        self.assertIn('raw',diagnostic)

    def test_malformed_protocol_diagnostics_cannot_enter_operation_journal(self):
        valid={'reason':'official_script_error','exception_type':None,'error_sha256':'a'*64}
        for field,value in [('reason',[]),('reason','arbitrary secret'),('exception_type','/private/secret'),
                ('exception_type','X'*100+'Error'),('exception_type','PrivateCredentialError'),('error_sha256','bad'),('reported_fixed_assertion',{}),
                ('reported_fixed_assertion','arbitrary secret')]:
            with self.subTest(field=field,value=value):
                evidence=mcp.operation_failure_evidence(mcp.OfficialProtocolError('secret',diagnostic={**valid,field:value}))
                self.assertEqual(evidence,{'kind':'official_protocol_error','diagnostic':None})
        for value in [None,[],True,'secret']:
            self.assertIsNone(mcp.operation_failure_evidence(mcp.OfficialProtocolError('secret',diagnostic=value))['diagnostic'])
        self.assertIsNone(mcp.tool_error_diagnostic('PrivateCredentialError: secret')['exception_type'])

    def test_other_failure_kinds_never_persist_raw_exception_message(self):
        for error,kind in [(TimeoutError('secret'),'timeout'),(KeyboardInterrupt('secret'),'interrupted'),
                (asyncio.CancelledError('secret'),'interrupted'),(ValueError('/private/secret'),'local_or_transport_failure')]:
            self.assertEqual(mcp.operation_failure_evidence(error),{'kind':kind})

    def test_tool_error_classification_does_not_echo_error_payload(self):
        error='Script timed out after 10s; ValueError private/path credential=test-only'
        with self.assertRaises(mcp.OfficialProtocolError) as caught:
            mcp.tool_result(envelope({'error':error}))
        self.assertEqual(caught.exception.diagnostic['reason'],'sandbox_timeout')
        self.assertEqual(caught.exception.diagnostic['exception_type'],'ValueError')
        self.assertNotIn('private',str(caught.exception))
        self.assertNotIn('test-only',json.dumps(caught.exception.diagnostic))
    def test_child_environment_omits_credentials_and_disables_full_request_log(self):
        parent = {'DEEPSEEK_API_KEY': 'test-only', 'ANTHROPIC_AUTH_TOKEN': 'test-only',
                  'OPENAI_API_KEY': 'test-only', 'SOME_SECRET': 'test-only', 'PATH': '/usr/bin',
                  'RESOLVE_SCRIPT_API': '/native/sdk', 'BMD_IS_MCPB': '0'}
        with patch.dict(os.environ, parent, clear=True):
            child = mcp.subprocess_environment()
            self.assertEqual(child, {'PATH': '/usr/bin', 'RESOLVE_SCRIPT_API': '/native/sdk', 'BMD_IS_MCPB': '1'})
            self.assertEqual(dict(os.environ), parent)

    def test_clean_structured_result(self):
        self.assertEqual(mcp.tool_result(envelope({'result': {'id': 'native'}})),
                         {'result': {'id': 'native'}})

    def test_nested_errors_and_bad_shapes(self):
        for value in [envelope({'error': 'timeout'}, isError=False), envelope({'success': False}),
                      envelope({}), {}, {'content': []}, envelope({}, isError=0),
                      {'content': [{'type': 'image', 'text': '{}'}]},
                      {'content': [{'type': 'text', 'text': '{"a":1,"a":2}'}]},
                      {'content': [{'type': 'text', 'text': '{"a":NaN}'}]}]:
            with self.subTest(value=str(value)[:100]):
                if value == envelope({}):
                    self.assertEqual(mcp.tool_result(value), {})
                else:
                    with self.assertRaises(mcp.OfficialProtocolError):
                        mcp.tool_result(value)

    def test_oversize(self):
        with self.assertRaises(mcp.OfficialProtocolError):
            mcp.tool_result(envelope({'result': 'x' * mcp.MAX_MESSAGE}))

    def test_unknown_actions_and_extra_fields(self):
        for args in [('run_script', 'execute', {'script': 'x'}),
                     ('timeline', 'delete', {}), ('connection', 'identity', {'code': 'x'}),
                     ('timeline', 'get_track_count', {'track_type': True}),
                     ('timeline', 'get_track_count', {'track_type': 'video\nraise Exception()'})]:
            with self.subTest(args=args), self.assertRaises(OfficialActionError):
                compile_action(*args)

    def test_deterministic_templates(self):
        first = compile_action('timeline', 'get_track_count', {'track_type': 'video'})
        self.assertEqual(first, compile_action('timeline', 'get_track_count', {'track_type': 'video'}))
        self.assertFalse(first[0].writes)
        compile(first[1], '<fixed-template>', 'exec')


class FakeClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.binary = Path(self.temp.name) / 'ResolveMCP'
        # Separate process exercises actual pipes, notification framing, stderr
        # backpressure, partial output, timeouts and lifecycle cleanup.
        self.binary.write_text('''#!/usr/bin/env python3
import json,sys,time,subprocess,signal,os
for line in sys.stdin:
 r=json.loads(line)
 if 'id' not in r: continue
 method=r['method']; arg=r.get('params',{}); kind=arg.get('kind')
 if method=='initialize':
  value={'protocolVersion':'2024-11-05','serverInfo':{'name':'davinci_resolve','version':'21.1'}}
 elif kind=='child':
  child=subprocess.Popen([sys.executable,'-c',"import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready',flush=True); time.sleep(120)"],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
  assert child.stdout.readline()==b'ready\\n'
  signal.signal(signal.SIGTERM,signal.SIG_IGN)
  value={'child_pid':child.pid,'parent_group':os.getpgrp()}
 elif kind=='hang': time.sleep(10); continue
 elif kind=='partial': print('{"jsonrpc":',end='',flush=True); time.sleep(10); continue
 elif kind=='wrong':
  print(json.dumps({'jsonrpc':'2.0','id':999,'result':{}}),flush=True); continue
 elif kind=='malformed': print('not json',flush=True); continue
 elif kind=='oversize': print('x'*1100000,flush=True); continue
 elif method=='tools/call':
  script=arg['arguments']['script']
  value={'content':[{'type':'text','text':json.dumps({'result':{'id':'native'}})}]}
 else: value={'ok':True}
 sys.stderr.write('log'*10000);sys.stderr.flush()
 print(json.dumps({'jsonrpc':'2.0','method':'notifications/message','params':{}}),flush=True)
 print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':value}),flush=True)
''')
        self.binary.chmod(0o700)
        patcher = patch.object(mcp, 'OFFICIAL_BINARY', self.binary)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_initialize_notifications_stderr_and_fixed_action(self):
        async with mcp.OfficialMCP() as client:
            self.assertEqual(await OfficialActions(client)('connection', 'identity'), {'id': 'native'})
            process = client.process
        self.assertIsNotNone(process.returncode)

    async def test_protocol_faults_disable_connection_without_retry(self):
        for kind in ['wrong', 'malformed', 'oversize', 'partial', 'hang']:
            with self.subTest(kind=kind):
                async with mcp.OfficialMCP() as client:
                    with self.assertRaises((ValueError, asyncio.TimeoutError)):
                        await client.request('test', {'kind': kind}, timeout=.1)
                    self.assertTrue(client.broken)
                    with self.assertRaisesRegex(mcp.OfficialProtocolError, 'no automatic retry'):
                        await client.request('test', {})

    async def test_cancellation_is_uncertain_and_no_reuse(self):
        async with mcp.OfficialMCP() as client:
            task = asyncio.create_task(client.request('test', {'kind': 'hang'}))
            await asyncio.sleep(.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(client.broken)

    async def test_script_inner_error_repr_and_output_rejected(self):
        async with mcp.OfficialMCP() as client:
            for value in [{'error': 'inner'}, {'result': "{'id': 'repr'}"},
                          {'output': 'not proof'}, {'result': {'success': False}},
                          {'result': {'error': 'inner'}}, {'result': {}, 'output': 'partial'}]:
                with patch.object(client, 'request', return_value=envelope(value)):
                    with self.assertRaises(mcp.OfficialProtocolError):
                        await client._fixed_script('result = {}')

    async def assert_descendant_stopped(self, pid):
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(.02)
        self.fail('official child process survived close')

    async def test_normal_exit_cleans_child_after_parent_exits(self):
        async with mcp.OfficialMCP() as client:
            result = await client.request('test', {'kind':'child'})
            self.assertEqual(result['parent_group'], client.process.pid)
            self.assertNotEqual(result['parent_group'], os.getpgrp())
        try:
            await self.assert_descendant_stopped(result['child_pid'])
            with patch.object(os,'killpg',side_effect=AssertionError('closed group must never be signaled again')):
                await client.close()
        finally:
            try: os.kill(result['child_pid'],signal.SIGKILL)
            except ProcessLookupError: pass

    async def test_closed_unstarted_client_cannot_spawn_on_enter(self):
        client = mcp.OfficialMCP()
        await client.close()
        with patch.object(asyncio,'create_subprocess_exec') as spawn:
            with self.assertRaisesRegex(mcp.OfficialProtocolError,'cannot be reopened'):
                await client.__aenter__()
        spawn.assert_not_called()

    async def test_concurrent_close_is_serial_and_idempotent(self):
        async with mcp.OfficialMCP() as client:
            await asyncio.gather(client.close(),client.close(),client.close())
            self.assertTrue(client.closed)
            self.assertIsNone(client.process_group)
            self.assertIsNotNone(client.process.returncode)
            self.assertEqual(client.close_evidence(), {'client_close_completed': True,
                'parent_exit_observed': True, 'process_group_cleanup_attempted': True,
                'all_children_exit_verified': False, 'resolve_side_quiescence_verified': False})

    async def test_lost_response_cleans_term_ignoring_parent_and_child(self):
        async with mcp.OfficialMCP() as client:
            result = await client.request('test', {'kind':'child'})
            with self.assertRaises(asyncio.TimeoutError):
                await client.request('test', {'kind':'hang'}, timeout=.05)
        try:
            await self.assert_descendant_stopped(result['child_pid'])
            self.assertIsNotNone(client.process.returncode)
            self.assertTrue(client.broken)
        finally:
            try: os.kill(result['child_pid'],signal.SIGKILL)
            except ProcessLookupError: pass


if __name__ == '__main__':
    unittest.main()
