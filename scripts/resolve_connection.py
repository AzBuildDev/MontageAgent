"""Provider-neutral connection inspection; connectivity never grants writes."""
from __future__ import annotations

from pathlib import Path
import asyncio
import os
import re
import sys
import time

from scripts.resolve_official_actions import OfficialActions
from scripts.resolve_official_mcp import OfficialMCP, tool_result
from scripts.resolve_task_backend import (task_backend, guard_bridge_command,
    OFFICIAL, LEGACY, OFFICIAL_BUSINESS_COMMANDS)
from scripts.resolve_internal_instance import native_write_pending, pending_missing_sources


_LISTENER_LIMIT = 16 * 1024
_LISTENER_COMMAND = ('/usr/sbin/lsof', '-nP', '-a', '-iTCP:49153', '-sTCP:LISTEN', '-FpcufntT')


def _overlapping_listener_names(raw, owner_uid):
    """Observe overlapping local listeners; names confer no native trust."""
    if type(raw) is not bytes or not raw or len(raw) > _LISTENER_LIMIT:
        return []
    try:
        text = raw.decode('utf-8', errors='strict')
        if not text.endswith('\n') or any(ord(c) < 32 and c != '\n' or ord(c) == 127 for c in text):
            return []
        process = {}; descriptor = {}; listeners = []; seen_processes = set(); seen_fds = set()
        def finish():
            if not descriptor:
                if process:raise ValueError('missing socket record')
                return
            if not {'pid','name','uid'} <= process.keys() or not {'fd','family','address','state'} <= descriptor.keys():
                raise ValueError('incomplete local listener')
            key = (process['pid'], descriptor['fd'])
            if key in seen_fds:raise ValueError('repeated listener')
            seen_fds.add(key)
            if len(seen_fds) > 256:raise ValueError('listener inventory bound')
            if process['uid'] == owner_uid and descriptor['state'] == 'LISTEN':
                family = descriptor['family']; address = descriptor['address']
                local = {'IPv4': {'*:49153','0.0.0.0:49153','127.0.0.1:49153'},
                         'IPv6': {'*:49153','[::]:49153','[::1]:49153'}}
                if address in local.get(family,set()):listeners.append((process['pid'],process['name'],family,address))
        def number(value, *, positive=False):
            if not re.fullmatch(r'[0-9]{1,10}',value):raise ValueError('bad listener integer')
            n=int(value)
            if not (1 if positive else 0) <= n <= 0x7fffffff:raise ValueError('listener integer bound')
            return n
        for line in text.splitlines():
            tag, value = line[:1], line[1:]
            if tag == 'p':
                finish();pid=number(value,positive=True)
                if pid in seen_processes or len(seen_processes)>=128:raise ValueError('process inventory bound')
                seen_processes.add(pid);process={'pid':pid};descriptor={}
            elif tag in {'c','u'}:
                if not process or descriptor:raise ValueError('listener process ordering')
                key='name' if tag=='c' else 'uid'
                if key in process:raise ValueError('duplicate process field')
                if tag=='c':
                    if (not 1<=len(value)<=64 or value.strip()!=value
                            or not all(c.isalnum() or c in ' ._+-()' for c in value)):
                        raise ValueError('unsafe process label')
                    process[key]=value
                else:process[key]=number(value)
            elif tag == 'f':
                if descriptor:finish()
                descriptor={'fd':number(value)}
            elif tag in {'t','n'}:
                key='family' if tag=='t' else 'address'
                if not descriptor or key in descriptor:raise ValueError('duplicate socket field')
                descriptor[key]=value
            elif tag == 'T':
                if not descriptor or '=' not in value:raise ValueError('malformed TCP field')
                key, content=value.split('=',1)
                if key=='ST':
                    if 'state' in descriptor:raise ValueError('duplicate TCP state')
                    descriptor['state']=content
                elif key in {'QR','QS'}:
                    if 'queue_'+key in descriptor:raise ValueError('duplicate TCP queue field')
                    descriptor['queue_'+key]=number(content)
                else:raise ValueError('unknown TCP field')
            else:raise ValueError('unknown listener field')
        finish()
        native=[r for r in listeners if r[1] in {'Resolve','fuscript'}]
        others=[r for r in listeners if r[1] not in {'Resolve','fuscript'}]
        def overlaps(a,b):
            wildcard={'*:49153','0.0.0.0:49153','[::]:49153'}
            return a[0]!=b[0] and a[2]==b[2] and (a[3]==b[3] or a[3] in wildcard or b[3] in wildcard)
        return sorted({r[1] for r in others if any(overlaps(r,n) for n in native)})
    except (UnicodeError,ValueError,TypeError):
        return []


async def _listener_conflict_message():
    """Bounded read-only macOS observation; never signal any listener PID."""
    if sys.platform != 'darwin':return None
    process=None
    try:
        async with asyncio.timeout(2):
            process=await asyncio.create_subprocess_exec(*_LISTENER_COMMAND,stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,limit=_LISTENER_LIMIT+1)
            chunks=[];size=0
            while True:
                chunk=await process.stdout.read(min(4096,_LISTENER_LIMIT+1-size))
                if not chunk:break
                chunks.append(chunk);size+=len(chunk)
                if size>_LISTENER_LIMIT:return None
            code=await process.wait()
            if code!=0:return None
            names=_overlapping_listener_names(b''.join(chunks),os.getuid())
            if not names:return None
            labels='、'.join('「'+n+'」' for n in names[:4])+('等应用' if len(names)>4 else '')
            return ('Resolve 官方接口尚未连接。本机 TCP 49153 上检测到'+labels+
                    '与 Resolve 的重叠监听。请正常退出占用应用，再在 Resolve 已打开时重开；可在活动监视器确认进程已退出，仅隐藏窗口不会释放端口。')
    except (OSError,TimeoutError,NotImplementedError):
        return None
    finally:
        if process is not None and process.returncode is None:
            try:process.kill()
            except ProcessLookupError:pass
            try:
                async with asyncio.timeout(.5):
                    # Drain only the killed probe's bounded pipe, retaining no data.
                    while await process.stdout.read(4096):pass
                    await process.wait()
            except (TimeoutError,OSError,ProcessLookupError):pass


async def inspect_connection(workspace, *, plan_path=None, plan_sha256=None, launch=False):
    workspace = Path(workspace)
    if workspace.resolve(strict=True) != workspace or type(launch) is not bool:
        raise ValueError('connection requires a canonical workspace and explicit launch choice')
    if (plan_path is None) != (plan_sha256 is None):
        raise ValueError('connection task path and SHA must be supplied together')
    if plan_path is not None and (not isinstance(plan_path, str) or not plan_path):
        raise ValueError('connection task path must be nonempty text')
    route = task_backend(workspace, plan_path, plan_sha256) if plan_path else {'backend': OFFICIAL}
    if launch:
        guard_bridge_command(workspace, 'connect_resolve_connection', {
            'plan_path': plan_path, 'plan_sha256': plan_sha256})
    result = {'format': 'montage-resolve-connection-1', 'workspace': str(workspace),
        'backend': route['backend'], 'state': 'not_running', 'message': '官方接口尚未连接；请确认 Resolve 已打开且本地连接可用。',
        'read_verified': False, 'write_ready': False, 'write_capabilities': [],
        'native_write_pending': native_write_pending(workspace),
        'pending_missing_source_count': pending_missing_sources(workspace) if native_write_pending(workspace) else None,
        'production_commands': sorted(OFFICIAL_BUSINESS_COMMANDS) if route['backend'] == OFFICIAL else [],
        'plan_path': plan_path, 'plan_sha256': plan_sha256, 'project_id': None,
        'project_name': None, 'timeline_id': None, 'timeline_name': None,
        'server_version': None, 'resolve_version': None}
    if route['backend'] == LEGACY:
        return {**result, 'state': 'legacy_task', 'message': '旧 MCP 已停用。此任务保留历史和恢复记录，请使用官方连接创建新任务。'}
    started = time.monotonic()
    async with OfficialMCP() as client:
        if launch:
            conflict = await _listener_conflict_message()
            guard_bridge_command(workspace, 'connect_resolve_connection', {
                'plan_path': plan_path, 'plan_sha256': plan_sha256})
            if conflict:
                observed = tool_result(await client.request('tools/call', {'name': 'get_resolve_status', 'arguments': {}}))
                if type(observed.get('running')) is not bool:
                    raise ValueError('official running status is invalid')
                if not observed['running']:
                    result.update(message=conflict, server_version=client.server['version'],
                                  native_write_pending=native_write_pending(workspace))
                    return result
                guard_bridge_command(workspace, 'connect_resolve_connection', {
                    'plan_path': plan_path, 'plan_sha256': plan_sha256})
            # Fixed tool and arguments; no script or backend choice from a model.
            # The tool returns plain text, so only the subsequent status/context
            # checks can establish readiness.
            launched = await client.request('tools/call', {'name': 'launch_resolve', 'arguments': {}}, timeout=65)
            if not isinstance(launched, dict) or launched.get('isError', False) is not False:
                raise ValueError('Resolve launch not acknowledged; inspect without retry')
        status = tool_result(await client.request('tools/call', {'name': 'get_resolve_status', 'arguments': {}}))
        if type(status.get('running')) is not bool:
            raise ValueError('official running status is invalid')
        result['server_version'] = client.server['version']
        if not status['running']:
            conflict = await _listener_conflict_message()
            if conflict:result['message'] = conflict
            result['native_write_pending'] = native_write_pending(workspace)
            return result
        context = await OfficialActions(client)('connection', 'context')
        identity = context.get('identity')
        if (not isinstance(identity, dict) or set(identity) != {
                'project_id', 'project_name', 'timeline_id', 'timeline_name'}
                or context.get('database_type') != 'Disk'
                or not isinstance(context.get('resolve_version'), str)
                or not context['resolve_version'].startswith('21.1.')):
            raise ValueError('official native identity or local library not verified')
        for prefix in ('project', 'timeline'):
            native_id, name = identity[prefix + '_id'], identity[prefix + '_name']
            if ((native_id is None) != (name is None)
                    or native_id is not None and (not isinstance(native_id, str) or not native_id
                        or not isinstance(name, str) or not name)):
                raise ValueError('official native identity fields invalid')
        if identity['project_id'] is None and identity['timeline_id'] is not None:
            raise ValueError('timeline cannot exist without current project')
        return {**result, **identity, 'state': 'connected', 'read_verified': True,
            'native_write_pending': native_write_pending(workspace),
            'resolve_version': context['resolve_version'],
            'message': ('Resolve 已连接，项目身份已读取。制作动作仍需单独核验。'
                if identity['project_id'] else 'Resolve 已连接，尚未打开项目。制作动作仍需单独核验。'),
            'elapsed_ms': round((time.monotonic() - started) * 1000, 3)}
