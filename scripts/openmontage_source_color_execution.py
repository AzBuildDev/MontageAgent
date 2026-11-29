"""One approved technical-color attempt on a new, recoverable Resolve duplicate.

This first technical pass accepts native neutral grades and verified SDR Log
recipes. Existing creative grades, retimes, effects and audio are not reset.
"""
from __future__ import annotations
import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from scripts.direct_v2_resolve import _server_from_config, _tool_json
from scripts.openmontage_preview import load_job, inspect_live, capture_frames
from scripts.openmontage_dji_color import verify_grade as verify_dji_grade, verify_pixels as verify_dji_pixels
from scripts.openmontage_source_color_preparation import preparation_state, prepare_source_color, READY
from scripts.openmontage_source_color_job import _raw_pipeline
from scripts.openmontage_style import export_clip_grade, native_grade_content, read_grades, style_tool_json
from scripts.source_color_receipts import read_object_with_sha, publish_json
from scripts.source_color_registry import (
    TECHNICAL_LOOK, resolve_source_color_template, technical_source_recipe, verified_dji_lut, _read_regular,
)

FORMAT = 'openmontage-source-color-execution-1'
SUCCESS = 'source_color_applied_pending_picture_review'


async def verify_roundtrip_grade_content(parsed, template, *, natural, basis_guard, cut_index, candidate, native_path=None, stage=None):
    """Compare the untouched approved template; DCI fallback is evidence-bound."""
    expected = native_grade_content(template)
    if native_grade_content(parsed) == expected:
        return 'strict'
    if not natural or basis_guard is None:
        raise ValueError('native grade export differs from the approved grade')
    from scripts.openmontage_style import dci_native_grade_content
    if native_path is None:
        raise ValueError('DCI comparison requires the registered original DRX file')
    raw_sha = hashlib.sha256(_read_regular(Path(native_path), 16 * 1024 * 1024)).hexdigest()
    try:
        parsed_sha = hashlib.sha256(json.dumps(parsed, sort_keys=True, separators=(',', ':'),
            ensure_ascii=True, allow_nan=False).encode('ascii')).hexdigest()
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError('DCI parsed export is not canonical') from error
    registrations = {
        '339792ccefbf09b587ffe5d550a9b966ece9ce103995ae28cc2f200575369050':
            '8cb779ec223bcccfba1fcfa1ee139b021a1f216f7714de2b570a03c63f3e2b0a',
        '0045db1aba5f83dc941ca28bb7767e6ab0d5d5a7e006eda6caf6801259616590':
            'e335a14e771832939db015e2788e55b6f4599e256184862789c63c44238c773b',
    }
    if registrations.get(parsed_sha) != raw_sha:
        raise ValueError('DCI native DRX bytes do not match the registered parsed export')
    basis = await basis_guard(cut_index, candidate, stage, str(native_path), raw_sha)
    if dci_native_grade_content(parsed, basis) != expected:
        raise ValueError('native grade export differs from the approved grade')
    return 'registered_dci'


def _retained_technical_recipe_path(recipe, expected, retained_template_root):
    """Bind historical local package recipes without loosening live execution."""
    origin = recipe.get('path')
    if not isinstance(origin, str) or not isinstance(expected.get('path'), str):
        return None
    retained = Path(origin)
    template_name = Path(expected['path']).name
    if 'lut_sha256' not in expected and retained == retained_template_root / template_name:
        return retained
    workspace = retained_template_root.parent.parent.parent.parent
    if retained_template_root != workspace / 'scripts/resources/source-color/native-cst-v2':
        return None
    family = 'dji-sdr-v1' if 'lut_sha256' in expected else 'native-cst-v2'
    relative = Path('scripts/resources/source-color') / family / template_name
    if retained == workspace / relative:
        return retained
    prefix = retained.parts[:-len(relative.parts)]
    if (retained.parts[-len(relative.parts):] != relative.parts or len(prefix) <= 4
            or not prefix[-4].endswith('.app') or prefix[-3:] != ('Contents', 'Resources', 'bridge')):
        return None
    directories=[workspace/'dist',workspace/'work',workspace/'.montage-release/versions']
    # An isolated workspace under work can be tested by independently signed
    # candidates from the source workspace's dist directory.
    executing_root=Path(__file__).resolve().parents[1]
    if executing_root.parts[-3:]==('Contents','Resources','bridge'):
        app=executing_root.parents[2]
        if app.parent.name=='dist':
            executing_root=app.parent.parent
    if workspace.is_relative_to(executing_root/'work'):
        directories.append(executing_root/'dist')
    if any(retained.is_relative_to(directory) for directory in directories):
        return retained
    return None


def load_prepared(job: Path, sha: str, path: str, *, retained_template_root: Path | None = None) -> tuple[dict, str]:
    from scripts.resolve_source_color_recovery import reject_replay
    reject_replay(job, path, sha)
    state = preparation_state(job, sha)
    if state['source_color_preparation_status'] != READY or state['source_color_preparation_path'] != path:
        raise ValueError('execution requires the current ready preparation')
    value, digest = read_object_with_sha(Path(path))
    if value.get('look') == TECHNICAL_LOOK:
        cuts = value.get('cuts')
        if (any(key in value for key in ('style_card', 'color_policy', 'style_card_sha256'))
                or not isinstance(cuts, list) or not cuts
                or value.get('target_pipeline') != 'rec709_gamma24_sdr'):
            raise ValueError('prepared technical SDR recipe differs from its closed baseline')
        for cut in cuts:
            recipe = cut.get('recipe') if isinstance(cut, dict) else None
            if not isinstance(recipe, dict):
                raise ValueError('prepared technical SDR recipe differs from its closed baseline')
            expected = technical_source_recipe(recipe.get('profile'), target_pipeline=value['target_pipeline'])
            comparable = recipe
            if recipe != expected and retained_template_root is not None and 'path' in expected:
                # Historical readback can bind the earlier workspace copy.
                # Live execution still requires the current installed path.
                retained = _retained_technical_recipe_path(recipe, expected, retained_template_root)
                if retained is not None and recipe.get('path') == str(retained) and retained.resolve(strict=True) == retained:
                    content = _read_regular(retained, 16384)
                    if hashlib.sha256(content).hexdigest() == expected['sha256']:
                        comparable = {**recipe, 'path': expected['path']}
            if comparable != expected:
                raise ValueError('prepared technical SDR recipe differs from its closed baseline')
    elif "color_policy" in value or "look" in value:
        from scripts.openmontage_natural_color import validate_preparation
        validate_preparation(value, retained_template_root=retained_template_root)
    pointer, _ = read_object_with_sha(job / 'source-color-preparation-current.json')
    if pointer != {'receipt_path': path, 'receipt_sha256': digest}:
        raise ValueError('source color preparation changed while loading')
    return value, digest


def execution_state(job: Path, sha: str) -> dict:
    empty = {'source_color_execution_status': None, 'source_color_execution_path': None,
             'source_color_child_plan_path': None}
    p = job / 'source-color-execution-current.json'
    if not p.exists() and not p.is_symlink():
        claim = job / 'source-color-execution-claim.json'
        if claim.exists() or claim.is_symlink():
            value, _ = read_object_with_sha(claim)
            child_name = value.get('child_job_id')
            if (not isinstance(child_name, str) or Path(child_name).name != child_name
                    or not child_name.startswith('openmontage-app-')):
                raise ValueError('invalid retained technical color attempt')
            return {**empty, 'source_color_execution_status': 'failed_requires_inspection',
                    'source_color_execution_path': str(claim)}
        return empty
    pointer, _ = read_object_with_sha(p)
    operation = Path(pointer.get('receipt_path', ''))
    if (not operation.is_absolute() or operation.name != 'source-color-operation.json'
            or operation.parent.parent != job.parent or not operation.parent.name.startswith('openmontage-app-')):
        raise ValueError('source color operation must remain in its child job')
    value, digest = read_object_with_sha(operation)
    if (pointer.get('receipt_sha256') != digest or value.get('format') != FORMAT
            or value.get('parent_job_id') != job.name or value.get('plan_sha256') != sha
            or value.get('receipt_path') != str(operation)
            or value.get('status') not in {'started', 'failed_requires_inspection', SUCCESS}
            or value.get('visual_verified') is not False):
        raise ValueError('source color execution receipt changed')
    child = str(operation.parent / 'assembly-plan.json')
    if value['status'] == SUCCESS:
        if value.get('grade_applied') is not True or value.get('child_plan_path') != child:
            raise ValueError('source color child publication incomplete')
        load_job(job.parent.parent, child, sha)
    state = {'source_color_execution_status': value['status'], 'source_color_execution_path': str(operation),
             'source_color_child_plan_path': child if value['status'] == SUCCESS else None}
    if value['status'] == SUCCESS:
        # Published child was validated above; this is navigation data, never approval.
        state['continuation_job'] = {'job_id': operation.parent.name, 'plan_path': child,
                                     'plan_sha256': sha, 'requires_picture_review': True}
    return state


def verify_native(mode: str, *paths: str) -> dict:
    executable = shutil.which('node')
    if not executable:
        raise ValueError('local Node runtime is required for native CST verification')
    helper = Path(__file__).with_name('source_color_native_verify.mjs')
    result = subprocess.run([executable, str(helper), mode, *paths], capture_output=True,
                            timeout=60, env={**os.environ, 'NODE_OPTIONS': ''})
    if result.returncode or len(result.stdout) > 4096:
        raise ValueError('native source color grade verification failed; retained exports require inspection')
    return json.loads(result.stdout)


def pin_recipe(recipe: dict, target: Path, *, limit: int = 16384) -> None:
    raw = _read_regular(Path(recipe['path']), limit)
    if hashlib.sha256(raw).hexdigest() != recipe['sha256']:
        raise ValueError('approved source color recipe bytes changed')
    with target.open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    target.chmod(0o400)


def verify_pinned(recipe: dict, target: Path, proof: dict | None = None) -> None:
    if (hashlib.sha256(_read_regular(target, 16384)).hexdigest() != recipe['sha256']
            or (proof is not None and proof.get('template_sha256') != recipe['sha256'])):
        raise ValueError('applied source color recipe differs from approved bytes')


async def execute_source_color(call, advanced, workspace: Path, job: Path, plan: dict,
                               receipt: dict, approved_sha: str, prepared_path: str, *, before_publish=None,
                               dci_basis_guard=None, resume_child=None) -> dict:
    if before_publish is not None and not callable(before_publish):
        raise ValueError('source color publication guard must be a trusted callable')
    if dci_basis_guard is not None and not callable(dci_basis_guard):
        raise ValueError('DCI basis guard must be a trusted callable')
    from scripts.resolve_task_backend import OFFICIAL
    if plan.get('resolve_backend')==OFFICIAL and before_publish is None:
        raise ValueError('official source color execution requires its trusted publication guard')
    if dci_basis_guard is not None:
        from scripts.resolve_color_apply_backend import OfficialColorApplyBackend
        owner = getattr(dci_basis_guard, '__self__', None)
        if (plan.get('resolve_backend') != OFFICIAL or type(owner) is not OfficialColorApplyBackend
                or getattr(before_publish, '__self__', None) is not owner
                or getattr(before_publish, '__func__', None) is not OfficialColorApplyBackend.before_publish
                or getattr(dci_basis_guard, '__func__', None) is not OfficialColorApplyBackend.dci_roundtrip_basis):
            raise ValueError('DCI basis requires the exact official execution backend')
    from scripts.openmontage_audio import audio_tracks, source_snapshot
    prepared, digest = load_prepared(job, approved_sha, prepared_path)
    natural = prepared.get("look") == "natural_sdr"
    technical = prepared.get('look') == TECHNICAL_LOOK
    prefix = getattr(call, 'applied_prefix', None) if resume_child is not None else None
    claim = job / 'source-color-execution-claim.json'
    if resume_child is None:
        if claim.exists() or claim.is_symlink():
            raise ValueError('technical color execution was already claimed; inspect the retained attempt')
        if execution_state(job, approved_sha)['source_color_execution_status'] is not None:
            raise ValueError('this preparation already has an execution attempt; inspect it, do not replay')
    else:
        from scripts.resolve_color_apply_backend import OfficialColorApplyBackend
        if (type(call) is not OfficialColorApplyBackend
                or call.original_checkpoint is None and not (prefix and prefix.get('direct_backup'))
                or call.claimed_child != resume_child or getattr(before_publish, '__self__', None) is not call):
            raise ValueError('original-grade continuation requires the exact verified native backend')
    if any(receipt.get(k) for k in ('retime_variant', 'effects_variant', 'style_variant', 'source_color_variant')):
        raise ValueError('technical source conversion must precede retime, effects and creative grading')
    if any(row['items'] for row in await audio_tracks(call)):
        raise ValueError('technical source conversion must precede soundtrack assembly')
    async def fresh():
        actual = await prepare_source_color(call, workspace, job, plan, receipt, approved_sha,
            prepared['inspection_receipt_path'], publish=False, look=prepared.get("look"))
        if actual != prepared or load_prepared(job, approved_sha, prepared_path) != (prepared, digest):
            raise ValueError('prepared technical color inputs changed before execution')
    await fresh()
    cuts = prepared['cuts']
    if [r['cut_index'] for r in cuts] != list(range(1, len(plan['shots']) + 1)):
        raise ValueError('every cut must have an explicit verified source conversion')
    original = await source_snapshot(call, receipt) if prefix is None else None
    before = (prepared['review_timeline'], prepared['review_candidates'], prepared['review_geometry'])
    child = resume_child
    if child is None:
        child = workspace / 'work' / ('openmontage-app-' + uuid.uuid4().hex)
        fd = os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump({'child_job_id': child.name, 'prepared_sha256': digest}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        child.mkdir()
    operation = child / 'source-color-operation.json'
    result = {'format': FORMAT, 'parent_job_id': job.name, 'plan_sha256': approved_sha,
        'receipt_path': str(operation), 'prepared_receipt_path': prepared_path,
        'prepared_sha256': digest, 'status': 'started', 'grade_applied': False,
        'visual_verified': False, 'final_film': False, 'applied': [], 'warnings': []}
    if natural:
        result.update(color_policy=prepared["color_policy"], style_card=prepared["style_card"],
                      style_card_sha256=prepared["style_card_sha256"], source_conversion_applied=prepared.get("source_conversion_applied", False))
    if technical:
        result['technical_baseline'] = True
    def save():
        publish_json(operation, result)
        saved, checksum = read_object_with_sha(operation)
        if saved != result:
            raise ValueError('source color operation changed before publication')
        publish_json(job / 'source-color-execution-current.json',
                     {'receipt_path': str(operation), 'receipt_sha256': checksum})
    if prefix is not None:
        result.update({key: copy.deepcopy(prefix['failure'][key]) for key in
                       ('applied','final_grade_readback','grade_applied','mutation_attempted')})
    elif resume_child is not None:
        call.claim_original_continuation()
    save()
    page = None
    try:
        if prefix is not None:
            await call._pin_templates(pristine=False)
        page = (await call('resolve_control', 'get_page'))['page']
        backup = child / 'BeforeTechnicalColor.drp'
        if resume_child is None:
            await call('project_manager', 'export_project', {'name': receipt['project']['name'],
                'path': str(backup), 'with_stills_and_luts': True})
        if backup.is_symlink() or not backup.is_file() or not backup.stat().st_size:
            raise ValueError('recoverable project backup failed')
        result['project_backup'] = str(backup)
        await call('resolve_control', 'open_page', {'page': 'color'})
        originals = []
        for index, candidate in enumerate(before[1], 1):
            if resume_child is None:
                path, parsed = await export_clip_grade(call, advanced, candidate, child / f'original-grade-{index}', receipt['timeline_fps'])
            else:
                path = Path(call.exports['parent', 'original', index - 1]['drx'])
                parsed = await advanced('parse', {'drxPath': str(path)})
            await asyncio.to_thread(verify_native, 'neutral', str(path), str(candidate['frames'][1]['record_frame']))
            originals.append((path, parsed))
        result['original_grade_paths'] = [str(p) for p, _ in originals]
        pinned = {}
        def template_key(cut):
            return (str(cut['cut_index']) if natural or cut['recipe'].get('preserve_neutral_grade') is True
                    else cut['recipe']['profile'])

        for cut in cuts:
            recipe = cut['recipe']
            profile = template_key(cut)
            if profile not in pinned:
                target = child / (profile + '.approved.drx')
                if prefix is not None:
                    if call.templates[cut['cut_index'] - 1]['path'] != str(target):
                        raise ValueError('resumed template differs from the approved native path')
                elif natural:
                    base, base_parsed = originals[cut["cut_index"] - 1]
                    conversion = recipe.get("source_conversion")
                    if conversion is not None:
                        base = child / (profile + '.source-cst.drx')
                        pin_recipe(conversion, base)
                        base_parsed = await advanced("parse", {"drxPath": str(base)})
                    await advanced("merge", {"basePath": str(base), "newNodes": recipe["nodes"],
                                            "outputPath": str(target)})
                    parsed = await advanced("parse", {"drxPath": str(target)})
                    if (len(parsed["nodes"]) != len(base_parsed["nodes"]) + 2
                            or native_grade_content({"nodes": parsed["nodes"][:-2]}) != native_grade_content(base_parsed)):
                        raise ValueError("natural grade did not preserve original nodes")
                    from scripts.openmontage_natural_color import verify_graph
                    verify_graph(parsed)
                    if conversion is not None:
                        proof = await asyncio.to_thread(verify_native, 'composite-authored',
                            str(base), str(target), recipe["profile"])
                        verify_pinned(conversion, base, proof)
                    else:
                        await asyncio.to_thread(verify_native, 'natural-authored', str(base), str(target))
                    target.chmod(0o400)
                elif technical and recipe.get('preserve_neutral_grade') is True:
                    original_path = originals[cut['cut_index'] - 1][0]
                    raw_digest = hashlib.sha256(_read_regular(original_path, 128 * 1024)).hexdigest()
                    pin_recipe({'path': str(original_path), 'sha256': raw_digest}, target, limit=128 * 1024)
                else:
                    pin_recipe(recipe, target)
                pinned[profile] = target
        pinned_hashes = {key: hashlib.sha256(path.read_bytes()).hexdigest() for key, path in pinned.items()}
        def verify_template(cut, proof=None):
            recipe = cut["recipe"]
            key = template_key(cut)
            path = pinned[key]
            if hashlib.sha256(_read_regular(path, 128 * 1024)).hexdigest() != pinned_hashes[key]:
                raise ValueError("prepared grade changed after authoring")
            if not natural and recipe.get('preserve_neutral_grade') is not True:
                verify_pinned(recipe, path, proof)
            return path
        async def verify_roundtrip(cut, candidate, path, parsed, stage):
            template_path = verify_template(cut)
            template = await advanced("parse", {"drxPath": str(template_path)})
            if technical and 'lut_sha256' in cut['recipe']:
                proof = await asyncio.to_thread(verify_dji_grade, cut['recipe'], template, parsed, path)
                verify_template(cut, proof)
                return proof
            comparison = await verify_roundtrip_grade_content(parsed, template, natural=natural,
                basis_guard=dci_basis_guard, cut_index=cut['cut_index'], candidate=candidate, native_path=path, stage=stage)
            if technical and cut['recipe'].get('preserve_neutral_grade') is True:
                await asyncio.to_thread(verify_native, 'neutral', str(path), str(candidate['frames'][1]['record_frame']))
                return {'native_readback_verified': True, 'source_conversion_applied': False,
                        'template_sha256': pinned_hashes[template_key(cut)],
                        'native_export_sha256': hashlib.sha256(_read_regular(path, 128 * 1024)).hexdigest()}
            if natural:
                from scripts.openmontage_natural_color import verify_graph
                verify_graph(template)
                verify_graph(parsed)
                conversion = cut["recipe"].get("source_conversion")
                conversion_proof = {}
                if conversion is not None:
                    base = child / (str(cut["cut_index"]) + '.source-cst.drx')
                    verify_pinned(conversion, base)
                    conversion_proof = await asyncio.to_thread(verify_native, 'composite-cst',
                        str(base), str(path), cut["recipe"]["profile"])
                    verify_pinned(conversion, base, conversion_proof)
                return {"color_policy": cut["recipe"]["color_policy"], "native_readback_verified": True,
                        "template_sha256": hashlib.sha256(template_path.read_bytes()).hexdigest(),
                        "native_export_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                        "native_comparison": comparison,
                        "source_conversion_applied": conversion is not None,
                        **({"source_conversion_proof": conversion_proof} if conversion is not None else {})}
            proof = await asyncio.to_thread(verify_native, 'roundtrip', str(template_path), str(path), cut["recipe"]["profile"])
            verify_template(cut, proof)
            if technical:
                proof.update(native_readback_verified=True, source_conversion_applied=True,
                             native_export_sha256=proof['export_drx_sha256'])
            return proof
        # All original exports are verified before duplicating or applying anything.
        await fresh()
        name = ('OpenMontage Natural SDR ' if natural else 'OpenMontage Technical Color ') + child.name[-12:]
        if prefix is None:
            await call('timeline', 'duplicate', {'name': name})
        rows = (await call('timeline', 'list'))['timelines']
        parents = [r for r in rows if r['id'] == before[0]['id']]
        children = [r for r in rows if r['name'] == name and r['id'] != before[0]['id']]
        if len(parents) != 1 or len(children) != 1:
            raise ValueError('technical color duplicate identity is ambiguous')
        duplicate = children[0]
        await call('timeline', 'set_current', {'index': duplicate['index']})
        variant = copy.deepcopy(receipt)
        for key in ('picture_check_receipt', 'picture_preview', 'project_export'):
            variant.pop(key, None)
        variant.update(source_timeline=parents[0], working_timeline=duplicate,
            timeline_items=(await call('timeline', 'get_items', {'track_type': 'video', 'index': 1}))['items'],
            project_export=str(backup))
        live, candidates, geometry = await inspect_live(call, variant)
        if geometry != before[2] or len(candidates) != len(cuts) or any(r['items'] for r in await audio_tracks(call)):
            raise ValueError('duplicate did not preserve repaired silent assembly')
        result['working_timeline'] = duplicate
        for i, (cut, candidate) in enumerate(zip(cuts, candidates) if prefix is None else ()):
            resolver = technical_source_recipe if technical else resolve_source_color_template
            if natural:
                from scripts.openmontage_natural_color import recipe as resolver
            recipe = resolver(cut['recipe']['profile'], target_pipeline=prepared['target_pipeline'])
            if recipe != cut['recipe'] or await _raw_pipeline(call) != prepared['pipeline']:
                raise ValueError('source color recipe or target pipeline changed')
            template_path = verify_template(cut)
            template = await advanced('parse', {'drxPath': str(template_path)})
            if await inspect_live(call, variant) != (live, candidates, geometry):
                raise ValueError('technical color duplicate changed before grade application')
            locator = {'track_type': 'video', 'track_index': 1, 'item_index': i}
            if (await call('timeline_item', 'get_unique_id', locator))['id'] != candidate['timeline_item_id']:
                raise ValueError('technical grade locator changed')
            base, parsed = await export_clip_grade(call, advanced, candidate, child / f'duplicate-grade-{i+1}', receipt['timeline_fps'])
            if native_grade_content(parsed) != native_grade_content(originals[i][1]):
                raise ValueError('duplicate grade differs from its source')
            await asyncio.to_thread(verify_native, 'neutral', str(base), str(candidate['frames'][1]['record_frame']))
            version = ('OpenMontage Natural ' if natural else 'OpenMontage Technical ') + child.name[-12:]
            if (await call('timeline_item_color', 'add_version', {**locator, 'name': version, 'type': 0}))['success'] is not True:
                raise ValueError('recoverable grade version was not created')
            if (await call('timeline_item_color', 'get_current_version', locator))['version'] != {'versionName': version, 'versionType': 0}:
                raise ValueError('new technical grade version is not selected')
            result['applied'].append({'cut_index': i+1, 'timeline_item_id': candidate['timeline_item_id'],
                                      'grade_version': version, 'status': 'started', 'recipe': recipe})
            save()
            verify_template(cut)
            if 'lut_sha256' in recipe:
                await asyncio.to_thread(verified_dji_lut, recipe)
            result['mutation_attempted'] = True
            save()
            params = {**locator, 'path': str(template_path), 'source': 'item', 'grade_mode': 0, 'require_temp_path': False}
            applied = await call('timeline_item_color', 'safe_apply_drx', params)
            if applied.get('status') == 'confirmation_required':
                applied = await call('timeline_item_color', 'safe_apply_drx', {**params, 'confirm_token': applied['confirm_token']})
            if applied.get('success') is not True:
                raise ValueError('native CST application failed')
            result['grade_applied'] = True
            native, actual = await export_clip_grade(call, advanced, candidate, child / f'applied-grade-{i+1}', receipt['timeline_fps'])
            proof = await verify_roundtrip(cut, candidate, native, actual, 'applied')
            result['applied'][-1].update(status='native_readback_verified', native_export=str(native), proof=proof)
            save()
        # Verify all cuts after the last apply, not only immediately after each one.
        if prefix is None:
            result['final_grade_readback'] = []
        for i, candidate in enumerate(candidates if prefix is None else ()):
            native, actual = await export_clip_grade(call, advanced, candidate, child / f'final-grade-{i+1}', receipt['timeline_fps'])
            recipe = cuts[i]['recipe']
            try:
                proof = await verify_roundtrip(cuts[i], candidate, native, actual, 'final')
                result['final_grade_readback'].append({'cut_index':i+1, 'timeline_item_id':candidate['timeline_item_id'],
                    'native_export':str(native), 'proof':proof})
            except ValueError as error:
                raise ValueError('a previous grade changed during later application') from error
        await call('timeline', 'set_current', {'index': parents[0]['index']})
        if (await inspect_live(call, receipt) != before
                or prefix is None and await source_snapshot(call, receipt) != original
                or await read_grades(call, before[1]) != prepared['before_grades']):
            raise ValueError('parent assembly changed during technical conversion')
        parent_grade_paths=[];parent_grade_proofs=[]
        for i,candidate in enumerate(before[1]):
            native,actual=await export_clip_grade(call,advanced,candidate,child/f'parent-grade-{i+1}',receipt['timeline_fps'])
            if native_grade_content(actual)!=native_grade_content(originals[i][1]):
                raise ValueError('parent grade content changed during technical conversion')
            parent_grade_paths.append(str(native))
            parent_grade_proofs.append({'cut_index':i+1,'original_export':str(originals[i][0]),
                'parent_export':str(native),'original_sha256':hashlib.sha256(originals[i][0].read_bytes()).hexdigest(),
                'parent_sha256':hashlib.sha256(native.read_bytes()).hexdigest(),
                'canonical_grade_sha256':hashlib.sha256(json.dumps(native_grade_content(actual),sort_keys=True,
                    separators=(',',':'),ensure_ascii=True,allow_nan=False).encode('ascii')).hexdigest()})
        result['parent_grade_paths']=parent_grade_paths
        result['parent_grade_readback']=parent_grade_proofs
        await fresh()
        await call('timeline', 'set_current', {'index': duplicate['index']})
        frame_dir = child / ('preview-' + uuid.uuid4().hex)
        frame_dir.mkdir()
        frames = await capture_frames(call, candidates, live['id'], frame_dir)
        if await inspect_live(call, variant) != (live, candidates, geometry) or await _raw_pipeline(call) != prepared['pipeline']:
            raise ValueError('technical duplicate changed during frame capture')
        pixel_proofs = []
        for index, (cut, candidate) in enumerate(zip(cuts, candidates, strict=True)):
            recipe = cut['recipe']
            if 'lut_sha256' not in recipe:
                continue
            before_path, = originals[index][0].parent.glob('*.png')
            record_frame = candidate['frames'][1]['record_frame']
            frame, = (row for row in frames if row['cut_index'] == index + 1 and row['record_frame'] == record_frame)
            proof = await asyncio.to_thread(verify_dji_pixels, recipe, before_path, Path(frame['path']))
            pixel_proofs.append({'cut_index': index + 1, 'record_frame': record_frame,
                                 'before_path': str(before_path), 'after_path': frame['path'], **proof})
        if pixel_proofs:
            result['technical_pixel_verification'] = pixel_proofs
        result['captured_grade_readback'] = []
        for i, candidate in enumerate(candidates):
            native, actual = await export_clip_grade(call, advanced, candidate, child / f'captured-grade-{i+1}', receipt['timeline_fps'])
            recipe = cuts[i]['recipe']
            try:
                proof = await verify_roundtrip(cuts[i], candidate, native, actual, 'captured')
                result['captured_grade_readback'].append({'cut_index':i+1, 'timeline_item_id':candidate['timeline_item_id'],
                    'native_export':str(native), 'proof':proof})
            except ValueError as error:
                raise ValueError('technical grade changed during frame capture') from error
        variant['source_color_variant'] = {'parent_job_id': job.name, 'operation_receipt_path': str(operation),
            'pipeline': prepared['pipeline'], 'grade_readback': [r['item'] for r in await read_grades(call, candidates)]}
        if natural:
            variant["source_color_variant"].update(color_policy=prepared["color_policy"],
                style_card_sha256=prepared["style_card_sha256"], source_conversion_applied=prepared.get("source_conversion_applied", False))
        if technical:
            variant['source_color_variant']['technical_baseline'] = True
        capture = {'job_id': child.name, 'plan_sha256': approved_sha, 'operation': 'frames',
            'status': 'frames_ready_for_review', 'picture_verification': 'pending', 'picture_preview': None,
            'frames': frames, 'review_timeline': live, 'review_candidates': candidates, 'review_geometry': geometry,
            'frame_capture_receipt': str(frame_dir / 'operation.json'), 'final_film': False}
        publish_json(frame_dir / 'operation.json', capture)
        publish_json(child / 'preview-current.json', capture)
        if (await call('project_manager', 'save'))['success'] is not True:
            raise ValueError('technical project save failed')
        result.update(status=SUCCESS, grade_applied=True, child_plan_path=str(child / 'assembly-plan.json'),
                      after_frames=frames, canonical_job_created=True)
        if before_publish is not None:
            await before_publish(child,variant,plan,result,capture)
        publish_json(child / 'resolve-receipt.json', variant)
        publish_json(child / 'assembly-plan.json', plan)
        save()
        return {**execution_state(job, approved_sha), 'grade_applied': True, 'visual_verified': False,
                'applied_cut_count': len(cuts), 'requires_picture_review': True, 'warnings': result['warnings']}
    except BaseException as exc:
        result.update(status='failed_requires_inspection', error=str(exc)[:1500])
        save()
        raise
    finally:
        if page is not None:
            try:
                await call('resolve_control', 'open_page', {'page': page})
            except Exception:
                result['warnings'].append('Resolve page restoration failed; grade result is recorded separately')
                try:
                    publish_json(child / 'page-restore-warning.json', {'warnings': result['warnings']})
                except Exception:
                    result['warnings'].append('Page restoration warning could not be saved')


async def run_source_color_execution(workspace: Path, plan_path: str, approved_sha: str,
                                     prepared_receipt_path: str) -> dict:
    from scripts.resolve_internal_transport import maybe_execute_internal_business
    internal = await maybe_execute_internal_business(workspace, "apply_source_color", {"plan_path": plan_path, "plan_sha256": approved_sha, "prepared_receipt_path": prepared_receipt_path})
    if internal is not None:
        return internal
    job, plan, receipt = load_job(workspace, plan_path, approved_sha)
    load_prepared(job, approved_sha, prepared_receipt_path)
    config = json.loads((workspace / '.claude/montage-mcp.json').read_bytes())['mcpServers']['davinci-resolve-advanced']
    server = StdioServerParameters(command=config['command'], args=config['args'], env={**os.environ, **config.get('env', {})})
    async with stdio_client(_server_from_config(workspace / '.claude/montage-mcp.json')) as (r, w):
        async with ClientSession(r, w) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return style_tool_json(await client.call_tool(tool, {'action': action, 'params': params or {}}), tool, action)
            async with stdio_client(server) as (ar, aw):
                async with ClientSession(ar, aw) as native:
                    await native.initialize()
                    async def advanced(action, args):
                        return _tool_json(await native.call_tool('drx', {'action': action, 'args': args}))
                    return await execute_source_color(call, advanced, workspace, job, plan, receipt,
                                                      approved_sha, prepared_receipt_path)


async def execute_source_color_with_call(call, workspace, job, plan, receipt, sha, prepared, *, before_publish=None, dci_basis_guard=None):
    """Native Resolve call stays on the host thread; DRX analysis stays offline."""
    load_prepared(job, sha, prepared)
    from scripts.resolve_offline_drx import offline_drx
    return await execute_source_color(call, offline_drx, workspace, job, plan, receipt, sha, prepared,
        before_publish=before_publish, dci_basis_guard=dci_basis_guard)
