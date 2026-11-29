"""Read-only native isolation inspection for retained post-claim color failures.

Timeline/page/playhead navigation and new local grade exports are permitted;
no grade application, version changes, imports, edits or renders occur here.
This returns observations only. It never publishes an unlock or retires a claim.
"""
from __future__ import annotations

import copy
from pathlib import Path

from scripts.resolve_source_color_postclaim import bind_failed_origin, _binary_sha
from scripts.source_color_receipts import read_object_with_sha
from scripts.openmontage_preview import load_job, inspect_live
from scripts.openmontage_source_color_preparation import prepare_source_color
from scripts.openmontage_style import export_clip_grade, native_grade_content, read_grades


def _local_unshared(grades):
    for grade in grades:
        item = grade.get('item', {})
        versions = item.get('versions', {})
        current = versions.get('current', {})
        if (item.get('errors') != [] or versions.get('errors') != []
                or current.get('versionType') != 0 or type(current.get('versionType')) is not int
                or item.get('color_group') is not None or grade.get('color_groups', {}).get('count') != 0):
            raise ValueError('local unshared grades are required for isolation inspection')


def _source_candidate(candidate):
    value = copy.deepcopy(candidate)
    value.pop('timeline_item_id', None)
    if isinstance(value.get('source_clock'), dict):
        projection = value['source_clock'].get('native_getter_projection')
        if isinstance(projection, dict):
            projection.pop('timeline_item_id', None)
    return value


async def inspect_isolation(call, advanced, workspace, binding, output):
    """Verify parent twice around failed-child inspection; never unlock work."""
    workspace, output = Path(workspace).resolve(strict=True), Path(output)
    if (not output.is_absolute() or output.parent != workspace / 'work'
            or not output.name.startswith('source-color-isolation-')
            or output.exists() or output.is_symlink()):
        raise ValueError('isolation exports require a fresh workspace output directory')

    def rebind():
        actual = bind_failed_origin(workspace, binding['plan_path'], binding['plan_sha256'], binding['origin'])
        if actual != binding:
            raise ValueError('post-claim evidence changed during native inspection')

    rebind()
    job, plan, receipt = load_job(workspace, binding['plan_path'], binding['plan_sha256'])
    prepared, _ = read_object_with_sha(Path(binding['prepared_receipt_path']))
    operation, _ = read_object_with_sha(workspace / 'work' / binding['child_job_id'] / 'source-color-operation.json')
    project = await call('project_manager', 'get_current')
    if project.get('id') != receipt['project']['id']:
        raise ValueError('native isolation requires the exact retained parent project')
    rows = (await call('timeline', 'list'))['timelines']
    def exact(identity):
        matches = [row for row in rows if row.get('id') == identity['id'] and row.get('name') == identity['name']]
        if len(matches) != 1:
            raise ValueError('native parent/child timeline identity is ambiguous')
        return matches[0]
    parent = exact(receipt['working_timeline'])
    child = exact(operation['working_timeline'])
    exact(receipt['source_timeline'])
    if len({parent['id'], child['id'], receipt['source_timeline']['id']}) != 3:
        raise ValueError('native parent, source and failed child must be distinct')
    output.mkdir(mode=0o700)
    exports = []

    async def select(timeline):
        await call('timeline', 'set_current', {'index': timeline['index']})
        if (await call('timeline', 'get_current')).get('id') != timeline['id']:
            raise ValueError('native timeline selection did not match stable identity')

    async def parent_check(label):
        await select(parent)
        actual = await prepare_source_color(call, workspace, job, plan, receipt,
            binding['plan_sha256'], prepared['inspection_receipt_path'],
            publish=False, look=prepared.get('look'),
            inspection_output_root=output / (label + '-source-clock'))
        if actual != prepared:
            raise ValueError('parent source, geometry, pipeline or grade boundary changed')
        _local_unshared(actual['before_grades'])
        for index, candidate in enumerate(actual['review_candidates']):
            original = Path(binding['original_grade_paths'][index])
            retained = await advanced('parse', {'drxPath': str(original)})
            path, current = await export_clip_grade(call, advanced, candidate,
                output / (label + '-' + str(index + 1)), receipt['timeline_fps'])
            if not retained.get('nodes') or native_grade_content(retained) != native_grade_content(current):
                raise ValueError('parent actual grade differs from retained original DRX')
            # This audited failed implementation required neutral original graphs.
            # Check native raw structures as well as parsed parameter equality.
            from scripts.openmontage_source_color_execution import verify_native
            import asyncio
            frame = str(candidate['frames'][1]['record_frame'])
            await asyncio.to_thread(verify_native, 'neutral', str(original), frame)
            await asyncio.to_thread(verify_native, 'neutral', str(path), frame)
            exports.append({'scope': label, 'cut_index': index + 1,
                            'path': str(path), 'sha256': _binary_sha(path)})
        after = await prepare_source_color(call, workspace, job, plan, receipt,
            binding['plan_sha256'], prepared['inspection_receipt_path'],
            publish=False, look=prepared.get('look'),
            inspection_output_root=output / (label + '-source-clock-after'))
        if after != prepared:
            raise ValueError('parent changed during native grade exports')
        rebind()

    page = (await call('resolve_control', 'get_page'))['page']
    try:
        await call('resolve_control', 'open_page', {'page': 'color'})
        await parent_check('parent-before')
        await select(child)
        child_items = (await call('timeline', 'get_items', {'track_type': 'video', 'index': 1}))['items']
        keys = ('name', 'start', 'end', 'duration')
        if (len(child_items) != len(receipt['timeline_items'])
                or any({k: a[k] for k in keys} != {k: b[k] for k in keys}
                       for a, b in zip(child_items, receipt['timeline_items']))):
            raise ValueError('failed child no longer has the retained assembly layout')
        ids = [row['id'] for row in child_items]
        parent_ids = {row['id'] for row in receipt['timeline_items']}
        if len(set(ids)) != len(ids) or set(ids) & parent_ids or ids[:len(binding['applied_item_ids'])] != binding['applied_item_ids']:
            raise ValueError('failed child item identities changed or overlap parent')
        variant = copy.deepcopy(receipt)
        variant.update(working_timeline=child, timeline_items=child_items,
                       project_export=str(output / 'inspection-context.drp'))
        child_live, candidates, geometry = await inspect_live(call, variant)
        if (geometry != prepared['review_geometry']
                or [_source_candidate(c) for c in candidates] != [_source_candidate(c) for c in prepared['review_candidates']]):
            raise ValueError('failed child sources, ranges or geometry changed')
        child_grades = await read_grades(call, candidates)
        _local_unshared(child_grades)
        for index, candidate in enumerate(candidates, 1):
            path, _ = await export_clip_grade(call, advanced, candidate,
                output / ('failed-child-' + str(index)), receipt['timeline_fps'])
            exports.append({'scope': 'failed-child', 'cut_index': index,
                            'path': str(path), 'sha256': _binary_sha(path)})
        if (await inspect_live(call, variant) != (child_live, candidates, geometry)
                or await read_grades(call, candidates) != child_grades):
            raise ValueError('failed child changed during native grade exports')
        await parent_check('parent-after')
        rebind()
        for export in exports:
            if _binary_sha(Path(export['path'])) != export['sha256']:
                raise ValueError('native isolation exports changed')
        return {'status': 'postclaim_isolation_observed_pending_retirement',
                'native_isolation_verified': True, 'parent_unchanged': True,
                'original_outcome': 'unknown', 'execution_authorized': False,
                'failed_request_id': binding['failed_request_id'],
                'parent_context': binding['parent_context'], 'child_timeline_id': child['id'],
                'child_item_ids': ids, 'exports': exports, 'final_film': False}
    finally:
        try:
            await select(parent)
        finally:
            await call('resolve_control', 'open_page', {'page': page})


async def inspect_failed_with_call(call, binding):
    """Use the existing offline DRX parser; native calls remain on host thread."""
    import uuid
    from scripts.resolve_offline_drx import offline_drx
    from scripts.resolve_source_color_postclaim import publish_retirement, resume_retirement
    retained = resume_retirement(binding)
    if retained is not None:
        return retained
    workspace = Path(binding['workspace'])
    async def advanced(action, args):
        if action != 'parse':
            raise ValueError('isolation DRX channel is parse-only')
        return await offline_drx(action, args)
    observation = await inspect_isolation(call, advanced, workspace, binding,
        workspace / 'work' / ('source-color-isolation-' + uuid.uuid4().hex))
    return publish_retirement(binding, observation)
