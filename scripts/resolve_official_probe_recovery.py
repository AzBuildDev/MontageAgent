"""Restore the exact parent after a failed capability probe; no failed replay.

Old operation/pin/unknown evidence remains byte-for-byte intact. Recovery gets a
new constrained plan which can only select the recorded parent project/timeline.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import secrets

from scripts.resolve_backend import _read, _create, canonical, official_capability_backend
from scripts.resolve_official_actions import OfficialActions
from scripts.resolve_official_mcp import OfficialMCP


def journal_snapshot(directory):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(directory.glob('*.json')) if p.is_file() and not p.is_symlink()}


async def restore(workspace, origin):
    workspace, origin = Path(workspace).resolve(strict=True), Path(origin)
    if (origin.resolve(strict=True) != origin or origin.parent != workspace / 'work'
            or not origin.name.startswith(('resolve-official-probe-','resolve-official-managed-hdr-dolby-'))):
        raise ValueError('recovery origin must be a canonical official probe directory')
    plan = _read(origin / 'plan.json')
    pin = _read(origin / 'backend-binding.json')
    dolby = plan.get('format')=='official-managed-hdr-dolby-1'
    create = _read(origin / ('load-creative.verified.json' if dolby else 'create-project.verified.json'))
    hdr_setup = plan.get('format') in {'official-hdr-setup-probe-1', 'official-hdr-metadata-probe-1'}
    failures = sorted(origin.glob('*.unknown.json'))
    allowed = ({'configure-hdr.unknown.json', 'source-fixture.unknown.json',
                'duplicate.unknown.json', 'select-copy.unknown.json', 'apply-chart-cst.unknown.json',
                'analyze-hdr.unknown.json', 'render-hdr.unknown.json'}
               if hdr_setup else {'source-fixture.unknown.json'})
    if dolby:
        allowed={'analyze-dolby.unknown.json'}
    if len(failures) != 1 or failures[0].name not in allowed:
        raise ValueError('failed probe requires one recognized operation awaiting restoration')
    unknown = _read(failures[0])
    if (plan.get('format') not in {'official-capability-probe-1', 'official-hdr-setup-probe-1',
                                  'official-hdr-metadata-probe-1','official-managed-hdr-dolby-1'}
            or hashlib.sha256(canonical(plan)).hexdigest() != pin.get('plan_sha256')
            or unknown.get('status') != 'unknown' or create.get('status') != 'verified'
            or create.get('action') != ('load_managed_hdr_work' if dolby else 'project_copy_start')
            or create.get('plan_sha256') != pin.get('plan_sha256')):
        raise ValueError('failed probe recovery evidence is incomplete')
    old_hashes = journal_snapshot(origin)
    parent = plan['parent']
    async with OfficialMCP() as client:
        actions = OfficialActions(client)
        current = await actions('connection', 'identity')
        if ((failures[0].name == 'render-hdr.unknown.json' or dolby)
                and (not current['timeline_id'] or await actions('capability', 'probe_renderer_idle', {
                    key:current[key] for key in ('project_id', 'timeline_id')}) != {'rendering': False})):
            raise ValueError('HDR diagnostic renderer must be idle before restoring the parent')
    if dolby:
        if (await _dolby_creative_state(current) != plan['working']
                or create['result']!={key:current[key] for key in ('project_id','timeline_id')}):
            raise ValueError('current timeline is not the verified Dolby Vision work copy')
    elif (current['project_id'] != create['result']['id']
            or current['project_name'] != plan['project_name'] or current['project_name']!=create['result']['name']):
        raise ValueError('current project is not the exact failed diagnostic project')
    params = {'project_id': current['project_id'], 'timeline_id': current['timeline_id'],
        'target_project_name': parent['project_name'], 'target_project_id': parent['project_id'],
        'target_timeline_id': parent['timeline_id']}
    job_id = 'probe-recovery-' + secrets.token_hex(8)
    directory = workspace / 'work' / ('resolve-official-' + job_id)
    directory.mkdir(mode=0o700)
    recovery = {'format': 'official-failed-probe-restoration-1', 'restore_params': params,
                'origin_directory': str(origin), 'origin_journal_sha256': hashlib.sha256(canonical(old_hashes)).hexdigest()}
    _create(directory / 'plan.json', recovery)
    async with official_capability_backend(workspace, directory, job_id=job_id,
            plan_sha256=hashlib.sha256(canonical(recovery)).hexdigest()) as backend:
        await backend.write('restore-parent', 'capability', 'restore_project', params)
        after = await backend('capability', 'snapshot')
        if (hdr_setup or dolby) and await backend('capability', 'hdr_probe_settings') != _read(origin / 'parent-settings-before.json'):
            raise ValueError('parent HDR settings changed during failed diagnostic restoration')
    if after != _read(origin / 'parent-before.json') or journal_snapshot(origin) != old_hashes:
        raise ValueError('parent boundary or original journal verification failed')
    result = {'status': 'failed_probe_parent_restored', 'directory': str(directory),
        'origin_directory': str(origin), 'parent_restored': True,
        'parent_layout_source_boundary_unchanged': True, 'old_journal_unchanged': True,
        'failed_operation_replayed': False, 'full_grade_parameter_check': False}
    _create(directory / 'result.json', result)
    return result


async def _dolby_creative_state(identity):
    async with OfficialMCP() as client:
        actions=OfficialActions(client)
        working=await actions('capability','managed_hdr_work_state')
        if working['identity']!=identity:
            raise ValueError('Dolby Vision recovery identity changed before restore')
        return working


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--origin', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(restore(args.workspace, args.origin)), ensure_ascii=False))
