"""Bounded official ResolveMCP stdio transport. No unsafe script or retry API.

Only the fixed action adapter may provide scripts. A lost response does not
establish whether Resolve performed an operation; callers must journal first.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import signal

OFFICIAL_BINARY = Path('/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Applications/ResolveMCP')
MAX_MESSAGE = 1024 * 1024


def subprocess_environment():
    # The official binary's documented-in-source MCPB flag only disables its
    # persistent full-request debug log. We still launch the binary directly.
    # Preserve native SDK/runtime environment, strip model/auth credentials.
    result = {key: value for key, value in os.environ.items()
              if not re.search(r'TOKEN|SECRET|PASSWORD|API_KEY|CREDENTIAL|AUTH|_KEY$', key, re.I)}
    result['BMD_IS_MCPB'] = '1'
    return result


class OfficialProtocolError(ValueError):
    def __init__(self, message, *, diagnostic=None):
        super().__init__(message)
        self.diagnostic = diagnostic


_FIXED_CAPTURE_FAILURES = {
    'capture_target_changed': 'frame export target or Color page changed',
    'capture_context_changed': 'native context changed during frame export',
    'capture_seek_failed': 'frame export seek did not roundtrip',
    'capture_item_changed': 'frame export seek resolved to another item',
    'capture_settle_export_failed': 'viewer settle export failed',
    'capture_export_failed': 'native frame export failed',
    'capture_playhead_changed': 'playhead changed during frame export',
    'capture_restore_context_changed': 'native context changed; cannot restore the original playhead',
    'capture_restore_failed': 'original playhead restoration failed',
}
_SAFE_EXCEPTION_NAMES = frozenset({'ValueError','TypeError','RuntimeError','KeyError','IndexError',
    'AttributeError','NameError','OSError','FileNotFoundError','PermissionError','TimeoutError',
    'ConnectionError','BrokenPipeError','SyntaxError','IndentationError','ImportError',
    'ModuleNotFoundError','MemoryError','Exception','OfficialProtocolError'})


def tool_error_diagnostic(error):
    raw = error if isinstance(error,str) else json.dumps(error,sort_keys=True,default=str)
    lower = raw.lower()
    reason = ('sandbox_timeout' if 'timed out' in lower or 'timeout' in lower else
        'native_connection' if 'connect' in lower and 'resolve' in lower else 'official_script_error')
    names = re.findall(r'\b(?:[A-Z][A-Za-z]*Error|[A-Z][A-Za-z]*Exception)\b',raw)
    # Never persist arbitrary SDK error payloads, traces, paths or credentials.
    reported=[code for code,message in _FIXED_CAPTURE_FAILURES.items() if message in raw]
    return {'reason':reason,'exception_type':names[-1] if names and names[-1] in _SAFE_EXCEPTION_NAMES else None,
        'error_sha256':hashlib.sha256(raw.encode()).hexdigest(),
        'reported_fixed_assertion':reported[0] if len(reported)==1 else 'ambiguous' if reported else None}


def operation_failure_evidence(error):
    """Persist bounded failure hints, never raw messages or retry permission.

    The SDK's reported assertion is a diagnostic hint, not proof of the native
    outcome. Revalidate even our protocol exception's mutable diagnostic before
    writing it to an operation journal.
    """
    if type(error) is not OfficialProtocolError:
        return {'kind': 'timeout' if type(error) is TimeoutError else
            'interrupted' if type(error) in (KeyboardInterrupt, SystemExit, asyncio.CancelledError) else 'local_or_transport_failure'}
    result={'kind':'official_protocol_error','diagnostic':None}
    diagnostic=getattr(error,'diagnostic',None)
    if type(diagnostic) is not dict:return result
    reason=diagnostic.get('reason');name=diagnostic.get('exception_type');digest=diagnostic.get('error_sha256')
    hint=diagnostic.get('reported_fixed_assertion')
    if (type(reason) is not str or reason not in {'sandbox_timeout','native_connection','official_script_error'}
            or name is not None and (type(name) is not str or name not in _SAFE_EXCEPTION_NAMES)
            or type(digest) is not str or not re.fullmatch(r'[0-9a-f]{64}',digest)
            or hint is not None and (type(hint) is not str or hint not in {*_FIXED_CAPTURE_FAILURES,'ambiguous'})):
        return result
    result['diagnostic']={'reason':reason,'exception_type':name,'error_sha256':digest,
        'reported_fixed_assertion':hint}
    return result


def decode_json(data):
    def pairs(rows):
        value = {}
        for key, item in rows:
            if key in value:
                raise OfficialProtocolError('duplicate JSON field')
            value[key] = item
        return value
    def constant(_):
        raise OfficialProtocolError('non-finite JSON value')
    try:
        return json.loads(data, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise OfficialProtocolError('invalid official JSON response') from exc


def tool_result(envelope):
    if not isinstance(envelope, dict) or envelope.get('isError', False) is not False:
        raise OfficialProtocolError('official tool reported an error')
    blocks = envelope.get('content')
    if (not isinstance(blocks, list) or len(blocks) != 1
            or not isinstance(blocks[0], dict) or blocks[0].get('type') != 'text'
            or not isinstance(blocks[0].get('text'), str)):
        raise OfficialProtocolError('official tool requires one JSON text block')
    data = blocks[0]['text']
    if len(data.encode('utf-8')) > MAX_MESSAGE:
        raise OfficialProtocolError('official tool response exceeds limit')
    value = decode_json(data)
    if isinstance(value,dict) and 'error' in value:
        raise OfficialProtocolError('official tool rejected operation',diagnostic=tool_error_diagnostic(value['error']))
    if not isinstance(value, dict) or value.get('success') is False:
        raise OfficialProtocolError('official tool rejected operation')
    return value


class OfficialMCP:
    """One serial connection, discarded after any uncertain protocol failure.

    stderr is drained in bounded chunks and never persisted. Raw paths/scripts
    and model credentials are not logged by this client.
    """
    def __init__(self):
        self.process = None
        self.stderr_task = None
        self.lock = asyncio.Lock()
        self.close_lock = asyncio.Lock()
        self.sequence = 0
        self.server = None
        self.broken = False
        self.closed = False
        self.process_group = None
        self.group_cleanup_attempted = False

    def close_evidence(self):
        """Bounded lifecycle facts; never claim Resolve-side work has stopped."""
        return {'client_close_completed': self.closed,
                'parent_exit_observed': self.process is not None and self.process.returncode is not None,
                'process_group_cleanup_attempted': self.group_cleanup_attempted,
                'all_children_exit_verified': False,
                'resolve_side_quiescence_verified': False}

    async def __aenter__(self):
        if self.process is not None or self.closed or self.broken:
            raise OfficialProtocolError('official client cannot be reopened')
        if not OFFICIAL_BINARY.is_file() or not os.access(OFFICIAL_BINARY, os.X_OK):
            raise OfficialProtocolError('installed official ResolveMCP is unavailable')
        self.process = await asyncio.create_subprocess_exec(str(OFFICIAL_BINARY),
            env=subprocess_environment(),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=MAX_MESSAGE + 1,
            start_new_session=True)
        self.process_group = self.process.pid
        self.stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            response = await self.request('initialize', {
                'protocolVersion': '2024-11-05', 'capabilities': {},
                'clientInfo': {'name': 'montage-official-backend', 'version': '1'}}, timeout=15)
            server = response.get('serverInfo', {})
            if (response.get('protocolVersion') != '2024-11-05'
                    or server.get('name') != 'davinci_resolve' or server.get('version') != '21.1'):
                raise OfficialProtocolError('unsupported official MCP identity or protocol')
            self.server = server
            await self._send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
            return self
        except BaseException:
            await self.close()
            raise

    async def __aexit__(self, *_):
        await self.close()

    async def _drain_stderr(self):
        while await self.process.stderr.read(8192):
            pass

    async def close(self):
        self.broken = True
        async with self.close_lock:
            await self._close_group()

    async def _close_group(self):
        if self.closed:
            return
        try:
            if self.process is not None:
                if self.process.stdin:
                    self.process.stdin.close()
                try:
                    await asyncio.wait_for(self.process.wait(), 1)
                except asyncio.TimeoutError:
                    pass
                # Safe run_script children inherit this dedicated group. The
                # parent may already have exited while a child still runs.
                # Resolve on macOS is launched by Launch Services (open -a)
                # and is outside this client-owned group.
                self.group_cleanup_attempted = True
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(self.process_group, sig)
                    except ProcessLookupError:
                        break
                    if sig == signal.SIGTERM:
                        await asyncio.sleep(.05)
                await asyncio.wait_for(self.process.wait(), 2)
            self.closed = True
            self.process_group = None
        finally:
            if self.stderr_task:
                self.stderr_task.cancel()
                await asyncio.gather(self.stderr_task, return_exceptions=True)

    async def _send(self, value):
        data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8') + b'\n'
        if len(data) > MAX_MESSAGE:
            raise OfficialProtocolError('official request exceeds limit')
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    async def request(self, method, params, *, timeout=15):
        async with self.lock:
            if self.broken or self.process is None:
                raise OfficialProtocolError('official connection is closed; no automatic retry')
            self.sequence += 1
            request_id = self.sequence
            try:
                async with asyncio.timeout(timeout):
                    await self._send({'jsonrpc': '2.0', 'id': request_id,
                                      'method': method, 'params': params})
                    # Log notifications may precede responses. Bound their total
                    # count as well as each line, so a noisy peer cannot starve us.
                    for _ in range(128):
                        line = await self.process.stdout.readline()
                        if not line or len(line) > MAX_MESSAGE:
                            raise OfficialProtocolError('official response missing or oversized')
                        value = decode_json(line)
                        if not isinstance(value, dict) or value.get('jsonrpc') != '2.0':
                            raise OfficialProtocolError('invalid JSON-RPC envelope')
                        if 'id' not in value:
                            if not isinstance(value.get('method'), str) or not value['method'].startswith('notifications/'):
                                raise OfficialProtocolError('unexpected official peer request')
                            continue
                        if type(value['id']) is not int or value['id'] != request_id:
                            raise OfficialProtocolError('official response ID mismatch')
                        if 'error' in value or not isinstance(value.get('result'), dict):
                            raise OfficialProtocolError('official RPC failed')
                        return value['result']
                    raise OfficialProtocolError('too many official notifications')
            except BaseException:
                self.broken = True
                raise

    async def _fixed_script(self, script, *, timeout=10):
        """Private adapter seam; never expose as an engine/model tool."""
        if type(timeout) is not int or not 1 <= timeout <= 60:
            raise OfficialProtocolError('invalid official script timeout')
        response = tool_result(await self.request('tools/call', {
            'name': 'run_script', 'arguments': {'script': script, 'timeout': timeout}}, timeout=timeout + 5))
        # repr/output fallback cannot establish a verified native result.
        result = response.get('result')
        if (not isinstance(result, dict) or 'error' in result
                or result.get('success') is False or response.get('output')):
            raise OfficialProtocolError('official script has no clean structured result')
        return result
