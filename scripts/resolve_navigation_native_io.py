"""Fixed official MCP I/O for a caller-owned navigation journal.

This is an internal building block, not a route or session manager. The caller
must acquire the host lease, bind task provenance and retain the native session
through independent verification. No operation is retried here.
"""
from __future__ import annotations

import asyncio
import hashlib
import re

from scripts.resolve_official_actions import OfficialActions
from scripts.resolve_official_mcp import OfficialProtocolError
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _native_context


_EMPTY_SCRIPT_ERROR = {'reason': 'official_script_error', 'exception_type': None,
                       'error_sha256': hashlib.sha256(b'').hexdigest(), 'reported_fixed_assertion': None}


class NavigationNativeIO:
    def __init__(self, client):
        if not callable(getattr(client, '_fixed_script', None)):
            raise ValueError('navigation requires an official fixed-script client')
        self.client = client

    async def _identity(self):
        result = await OfficialActions(self.client)('connection', 'context')
        if (type(result) is not dict or set(result) != {'identity', 'database_type', 'resolve_version'}
                or result['database_type'] != 'Disk' or not isinstance(result['resolve_version'], str)
                or not re.match(r'^21\.1(?:\.|$)', result['resolve_version'])):
            raise ValueError('navigation requires an identified local Resolve 21.1 session')
        identity = result['identity']
        if type(identity) is not dict or set(identity) != {'project_id', 'project_name', 'timeline_id', 'timeline_name'}:
            raise ValueError('navigation identity is incomplete')
        context = _native_context({'project_id': identity['project_id'], 'timeline_id': identity['timeline_id']})
        for kind in ('project', 'timeline'):
            ident, name = identity[kind + '_id'], identity[kind + '_name']
            if (ident is None and name is not None or ident is not None
                    and (type(name) is not str or not name)):
                raise ValueError('navigation identity name differs from its identifier')
        return context, identity

    async def _read(self, action, params):
        # The local SDK can return an empty application error on a getter.
        # Re-identify the context on one retry; send() never uses this path.
        for attempt in range(2):
            try:
                return await self._read_once(action, params)
            except OfficialProtocolError as error:
                if attempt or error.diagnostic != _EMPTY_SCRIPT_ERROR:
                    raise
                await asyncio.sleep(1)

    async def _read_once(self, action, params):
        expected, identity = await self._identity()
        spec, script, _ = compile_production_action('production', action, params, expected)
        if spec.writes:
            raise ValueError('navigation read adapter cannot dispatch writes')
        envelope = await self.client._fixed_script(script)
        if (type(envelope) is not dict or set(envelope) != {'value', 'context'}
                or type(envelope['value']) is not dict or _native_context(envelope['context']) != expected
                or envelope['value'].get('success') is False or 'error' in envelope['value']):
            raise ValueError('navigation readback context or result differs')
        return envelope['value'], identity

    async def observe(self):
        value, identity = await self._read('navigation_observe', {})
        for kind in ('project', 'timeline'):
            expected = None if identity[kind + '_id'] is None else {
                'id': identity[kind + '_id'], 'name': identity[kind + '_name']}
            if value.get(kind) != expected:
                raise ValueError('navigation observation differs from identified context')
        return value

    async def snapshot(self):
        value, identity = await self._read('snapshot', {'full': True})
        expected = {'project_id': identity['project_id'], 'timeline_id': identity['timeline_id']}
        if value.get('context') != expected:
            raise ValueError('navigation snapshot differs from identified context')
        return value

    async def send(self, script):
        # The journal alone constructs the fixed write and holds active authority.
        envelope = await self.client._fixed_script(script)
        if (type(envelope) is not dict or set(envelope) != {'value', 'context'}
                or type(envelope['value']) is not dict):
            raise ValueError('navigation write returned an invalid envelope')
        _native_context(envelope['context'])
        return envelope['value']
