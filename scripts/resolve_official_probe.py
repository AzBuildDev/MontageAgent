"""Software-owned bounded official capability proof, never a production edit.

Explicit invocation creates one independent diagnostic project and twelve-frame
source/duplicate timelines. No retry, legacy transport, console or unsafe tool.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import time

from scripts.resolve_backend import (canonical, _create, _read, matches_sample_source_window, official_capability_backend,
                                     rec2020_master_xml, sony_review_window, verify_dolby_xml)
from scripts.resolve_official_actions import (MANAGED_HDR_CHART_NAMES, MANAGED_HDR_PROBE_PREFIX,
    MANAGED_HDR_SLOG3_PROBE_PREFIX, MANAGED_HDR_SLOG3_SAMPLE_PREFIX, OfficialActions)
from scripts.resolve_official_mcp import OfficialMCP, OfficialProtocolError


def source_sha(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def verify_pq_reference_streams(streams, expected_rate, *, codec='ProRes422HQ'):
    """Check the diagnostic MOV essence and allow one standard timecode track."""
    if not isinstance(streams, list) or not all(isinstance(row, dict) for row in streams):
        return False
    video = [row for row in streams if row.get('codec_type') == 'video']
    remainder = [row for row in streams if row.get('codec_type') != 'video']
    profiles = {'ProRes422HQ': ('apch', 'yuv422p10le'), 'ProRes4444XQ': ('ap4x', 'yuv444p12le')}
    if codec not in profiles:
        return False
    tag, pixels = profiles[codec]
    return (video == [{
        'codec_type': 'video', 'codec_name': 'prores', 'codec_tag_string': tag,
        'width': 3840, 'height': 2160, 'pix_fmt': pixels,
        'color_primaries': 'bt2020', 'color_transfer': 'smpte2084', 'color_space': 'bt2020nc',
        'r_frame_rate': '/'.join(map(str, expected_rate)), 'nb_read_frames': '12'}]
        and len(remainder) <= 1
        and all(row.get('codec_type') == 'data' and row.get('codec_tag_string') == 'tmcd' for row in remainder))


def inspect_pq_reference(movie, expected_rate, *, codec):
    from scripts.openmontage_source_color import _run_json
    observed = _run_json(['ffprobe', '-v', 'error', '-count_frames',
        '-show_entries', 'stream=codec_type,codec_name,codec_tag_string,width,height,pix_fmt,'
        'color_primaries,color_transfer,color_space,r_frame_rate,nb_read_frames',
        '-of', 'json', str(movie)], timeout=30, max_output=16384)['streams']
    return observed, verify_pq_reference_streams(observed, expected_rate, codec=codec)


def publish_rec2020_master_metadata(directory, *, source_xml_sha, video_sha, expected_rate, frame_ranges):
    """Bind a separate Rec.2020 XML to the real decoded 4444 XQ probe essence."""
    path = directory / 'DolbyVision.xml'
    video = directory / 'hdr-reference' / 'pq_reference.mov'
    output = directory / 'DolbyVision-Rec2020.xml'
    if video.resolve(strict=True) != video or not video.is_file() or source_sha(video) != video_sha:
        raise ValueError('HDR diagnostic master changed before XML publication')
    _, verified = inspect_pq_reference(video, expected_rate, codec='ProRes4444XQ')
    if not verified or source_sha(video) != video_sha:
        raise ValueError('verified ProRes 4444 XQ Rec.2020 PQ essence required for paired XML')
    data = rec2020_master_xml(path, expected_sha256=source_xml_sha, expected_rate=expected_rate,
                              frame_ranges=frame_ranges)
    digest = hashlib.sha256(data).hexdigest()
    with tempfile.NamedTemporaryFile(dir=directory, prefix='.dolby-pair-') as staged:
        staged.write(data)
        staged.flush()
        os.fsync(staged.fileno())
        try:
            os.link(staged.name, output)
        except FileExistsError:
            # The digest check below permits an identical local retry.
            pass
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    paired = verify_dolby_xml(output, expected_sha256=digest, expected_rate=expected_rate,
        frame_ranges=frame_ranges, expected_primaries='rec2020', expected_mastering_display={
            'id': 21, 'peak_nits': 1000, 'primaries': 'rec2020'})
    if (not paired['matches_requested_color_encoding'] or not paired['matches_requested_mastering_display']
            or source_sha(video) != video_sha):
        raise ValueError('published XML and verified diagnostic master do not match')
    return {'video_path': str(video), 'video_sha256': video_sha, 'source_xml_sha256': source_xml_sha,
            'paired_xml': paired, 'final_film': False}


async def _read_hdr_probe_parent(workspace):
    # This one official read may return an empty SDK error after reselecting a
    # timeline. Reconnect once before any probe project or write is created.
    from scripts.resolve_internal_instance import host_instance
    for attempt in range(2):
        try:
            with host_instance(workspace):
                async with OfficialMCP() as client:
                    calls = OfficialActions(client)
                    parent = (await calls('connection', 'context'))['identity']
                    before = await calls('capability', 'snapshot')
                    settings = await calls('capability', 'hdr_probe_settings')
            return parent, before, settings
        except OfficialProtocolError as exc:
            if attempt or exc.diagnostic != {
                    'reason': 'official_script_error', 'exception_type': None,
                    'error_sha256': hashlib.sha256(b'').hexdigest(), 'reported_fixed_assertion': None}:
                raise


async def run_hdr_setup_probe(workspace, source=None, expected_source_sha=None, *, render_reference=False,
                              reference_codec='ProRes422HQ', calibration_cst=None, managed_profile=None,
                              sony_sample=None):
    """Verify PQ settings and optionally analyze an already finished PQ reference."""
    workspace = Path(workspace).resolve(strict=True)
    if reference_codec not in {'ProRes422HQ', 'ProRes4444XQ'} or (
            render_reference and source is None and sony_sample is None):
        raise ValueError('HDR reference requires an approved codec and pregraded PQ source')
    managed = managed_profile is not None
    if managed and (source is None and sony_sample is None or not render_reference or managed_profile not in MANAGED_HDR_CHART_NAMES
                    or calibration_cst is not None and calibration_cst.get('profile')!=managed_profile):
        raise ValueError('Managed HDR calibration requires its bound synthetic chart and render')
    if sony_sample is not None:
        if (not isinstance(sony_sample,tuple) or len(sony_sample)!=2 or source is not None
                or expected_source_sha is not None or managed_profile!='sony_sgamut3cine_slog3'
                or not render_reference):
            raise ValueError('Sony review requires one existing job and its exact source cut')
        sample=sony_review_window(workspace,*sony_sample)
        source=Path(sample['source_path'])
        expected_source_sha=sample['source_sha256']
    else:
        sample=None
    source_start=sample['source_start_frame'] if sample else 0
    expected_rate = None
    calibration_template = None
    if source is not None:
        from scripts.openmontage_source_color import DOLBY_TARGET, classify_source_color, collect_source_color, _run_json
        source = Path(source)
        if not source.is_absolute() or source.resolve(strict=True) != source:
            raise ValueError('HDR metadata probe requires a canonical pregraded PQ reference')
        evidence = await asyncio.to_thread(collect_source_color, source)
        chart_profile=None
        if calibration_cst is not None:
            from scripts.source_color_registry import _read_regular
            chart_names=MANAGED_HDR_CHART_NAMES
            chart_profile=calibration_cst.get('profile')
            if (set(calibration_cst)!={'profile','path','sha256'}
                    or chart_profile not in chart_names
                    or not render_reference):
                raise ValueError('CST calibration requires its scoped synthetic chart')
            template=Path(calibration_cst['path'])
            calibration_template=_read_regular(template,128*1024)
            if hashlib.sha256(calibration_template).hexdigest()!=calibration_cst['sha256']:
                raise ValueError('Calibration CST bytes changed')
        if managed:
            chart_profile=managed_profile
        if chart_profile is not None and sample is None:
            if (source.parent.parent!=workspace/'work'
                    or not source.parent.name.startswith('hdr-meter-calibration-')
                    or source.name!=MANAGED_HDR_CHART_NAMES[chart_profile]):
                raise ValueError('Managed HDR calibration requires a scoped synthetic chart')
            proof=_read(source.parent/'chart.json')
            if (proof.get('source_path')!=str(source) or proof.get('source_sha256')!=expected_source_sha
                    or proof.get('input_profile')!=chart_profile):
                raise ValueError('Managed HDR calibration chart differs from its authored receipt')
        if evidence['fingerprint']['sha256'] != expected_source_sha:
            raise ValueError('Calibration reference source SHA does not match')
        if chart_profile=='sony_sgamut3cine_slog3' and sample is None:
            tags=evidence['probe']
            if tags.get('color_space')!='bt709' or tags.get('color_primaries') or tags.get('color_transfer'):
                raise ValueError('Synthetic S-Log3 chart must keep transfer and primaries untagged')
        else:
            classified=classify_source_color(evidence,target_pipeline=DOLBY_TARGET,
                                             current_fingerprint=evidence['fingerprint'])
            expected_profile='tagged_rec709' if chart_profile=='rec709_scene' else chart_profile
            if classified['profile']!=(expected_profile or 'tagged_rec2100_pq'):
                raise ValueError('HDR reference tags do not match the expected input')
        streams = _run_json(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                             '-show_entries', 'stream=r_frame_rate,color_range:stream_side_data=rotation',
                             '-of', 'json', str(source)],
                            timeout=30, max_output=4096)['streams']
        if sample and (len(streams)!=1 or streams[0].get('color_range')!='pc'
                       or any(row.get('rotation',0)!=0 for row in streams[0].get('side_data_list',[]))):
            raise ValueError('Sony review requires a verified full-range, upright source')
        expected_rate = tuple(map(int, streams[0]['r_frame_rate'].split('/')))
    parent, before, before_settings = await _read_hdr_probe_parent(workspace)
    if (not parent.get('project_id') or not parent.get('timeline_id')
            or before['identity'] != parent or before_settings['identity'] != parent):
        raise ValueError('HDR setup probe requires an unchanged saved project and timeline')
    job_id = 'probe-hdr-' + secrets.token_hex(8)
    directory = workspace / 'work' / ('resolve-official-' + job_id)
    directory.mkdir(mode=0o700)
    name = '_mcp_OfficialProbe_HDR_' + job_id
    if managed:
        prefix = MANAGED_HDR_PROBE_PREFIX if managed_profile=='tagged_rec709' else MANAGED_HDR_SLOG3_PROBE_PREFIX
        if sample:
            prefix=MANAGED_HDR_SLOG3_SAMPLE_PREFIX
        name = prefix + job_id
    plan = {'format': 'official-hdr-metadata-probe-1' if source else 'official-hdr-setup-probe-1',
            'job_id': job_id, 'parent': parent,
            'project_name': name, 'final_film': False}
    if source:
        plan['source'] = {'path': str(source), 'sha256': expected_source_sha, 'frame_rate': list(expected_rate)}
    if managed:
        plan['managed_profile'] = managed_profile
    if sample:
        plan['sony_review_window']=sample
    if calibration_template is not None:
        with (directory/'calibration-cst.drx').open('xb') as stream:
            stream.write(calibration_template)
        plan['calibration_cst']={'profile':calibration_cst['profile'],'sha256':calibration_cst['sha256']}
    if render_reference:
        plan['render_reference'] = True
        plan['reference_codec'] = reference_codec
    _create(directory / 'plan.json', plan)
    _create(directory / 'parent-before.json', before)
    _create(directory / 'parent-settings-before.json', before_settings)
    metadata = reference = None
    try:
        async with official_capability_backend(workspace, directory, job_id=job_id,
                plan_sha256=hashlib.sha256(canonical(plan)).hexdigest()) as backend:
            created = await backend.write('create-project', 'capability', 'project_copy_start', {
                'project_id': parent['project_id'], 'timeline_id': parent['timeline_id'],
                'name': name, 'backup_path': str(directory / 'parent-backup.drp')})
            target = {'project_id': created['result']['id'], 'timeline_id': None}
            configure = 'configure_managed_hdr_probe' if managed else 'configure_hdr_probe'
            setup = await backend.write('configure-hdr', 'capability', configure, target)
            if source and setup['result']['rejected_setting'] is None:
                fixture_action='source_fixture_window' if sample else 'source_fixture'
                fixture_params={**target,'source_path':str(source)}
                if sample:
                    fixture_params['source_start_frame']=source_start
                fixture = await backend.write('source-fixture', 'capability', fixture_action, fixture_params)
                target['timeline_id'] = fixture['result']['timeline_id']
                duplicate = await backend.write('duplicate', 'capability', 'duplicate', {
                    **target, 'name': '_mcp_OfficialProbe_Duplicate_' + job_id})
                target['timeline_id'] = duplicate['result']['current_timeline_id']
                await backend.write('select-copy', 'capability', 'select', {
                    **target, 'target_id': duplicate['result']['id']})
                target['timeline_id'] = duplicate['result']['id']
                before_analysis = await backend('capability', 'snapshot')
                items = [row for row in before_analysis['items'] if row['kind'] == 'video']
                if (len(items) != 1 or items[0]['source_path'] != str(source)
                        or items[0]['media_id'] != fixture['result']['media_id']
                        or (not matches_sample_source_window(items[0],source_start) if sample
                            else items[0]['source_start']!=0 or items[0]['source_end']!=12)):
                    raise ValueError('duplicate is not bound to the already graded twelve-frame PQ reference')
                if calibration_template is not None:
                    grade = await backend.write('apply-chart-cst','capability','apply_hdr_calibration_cst',{
                        **target,'item_id':items[0]['id'],'media_id':items[0]['media_id'],
                        'path':str(directory/'calibration-cst.drx')})
                    if sample and grade['readback_result']!=before_analysis:
                        raise ValueError('Sony sample grade changed native source or timeline bounds')
                if not managed:
                    analysis = await backend.write('analyze-hdr', 'capability', 'analyze_hdr_probe', {
                        **target, 'item_id': items[0]['id'], 'metadata_path': str(directory / 'DolbyVision.xml')})
                    if analysis['readback_result'] != before_analysis:
                        raise ValueError('analysis changed duplicate video timing or source bounds')
                    metadata = analysis['metadata_artifact']
                if render_reference:
                    output = directory / 'hdr-reference'
                    output.mkdir(mode=0o700)
                    render = await backend.write('render-hdr', 'capability', 'render_hdr_probe', {
                        **target, 'output_directory': str(output), 'output_name': 'pq_reference', 'codec': reference_codec})
                    job = render['result']['job_id']
                    for _ in range(120):
                        state = await backend('capability', 'render_status', {**target, 'job_id': job})
                        if state['status'].get('JobStatus') not in {'Ready', 'Rendering'} and state['rendering'] is False:
                            break
                        await asyncio.sleep(.5)
                    else:
                        raise ValueError('HDR diagnostic render deadline exceeded; do not submit another job')
                    _create(directory / 'hdr-reference-render-terminal.json', state)
                    reference = {'native_render_complete': state['status'].get('JobStatus') == 'Complete', 'job_id': job}
            await backend.write('restore-parent', 'capability', 'restore_project', {
                **target, 'target_project_name': parent['project_name'],
                'target_project_id': parent['project_id'], 'target_timeline_id': parent['timeline_id']})
            after = await backend('capability', 'snapshot')
            after_settings = await backend('capability', 'hdr_probe_settings')
        if after != before or after_settings != before_settings:
            raise ValueError('restored project, color settings or timeline boundary changed')
        if source and source_sha(source) != expected_source_sha:
            raise ValueError('pregraded PQ reference changed during the diagnostic')
        if reference and reference['native_render_complete']:
            movie = output / 'pq_reference.mov'
            if list(output.iterdir()) != [movie] or movie.is_symlink() or not movie.is_file() or not movie.stat().st_size:
                raise ValueError('HDR diagnostic render did not write the exact scoped MOV')
            observed, valid = inspect_pq_reference(movie, expected_rate, codec=reference_codec)
            reference.update(video_path=str(movie), video_sha256=source_sha(movie),
                             observed_streams=observed, verified_pq_reference=valid)
        xml_check = None
        if metadata:
            xml_check = verify_dolby_xml(metadata['path'], expected_sha256=metadata['sha256'],
                expected_rate=expected_rate, frame_ranges=[(before_analysis['start'], before_analysis['end'])],
                expected_primaries='rec2020', expected_mastering_display={
                    'id': 21, 'peak_nits': 1000, 'primaries': 'rec2020'})
            if reference is not None:
                reference['video_and_xml_encoding_match'] = (
                    reference.get('verified_pq_reference') is True and xml_check['matches_requested_color_encoding'])
            if not xml_check['matches_requested_mastering_display']:
                status = 'hdr_metadata_mastering_display_mismatch'
            elif not xml_check['matches_requested_color_encoding']:
                status = 'hdr_metadata_color_encoding_mismatch'
            else:
                status = 'hdr_metadata_probe_passed'
        else:
            status = 'hdr_setup_verified' if setup['result']['rejected_setting'] is None else 'hdr_setup_setting_rejected'
        paired_master = None
        if metadata and reference_codec == 'ProRes4444XQ' and reference and reference.get('verified_pq_reference') is True:
            paired_master = publish_rec2020_master_metadata(directory, source_xml_sha=metadata['sha256'],
                video_sha=reference['video_sha256'], expected_rate=expected_rate,
                frame_ranges=[(before_analysis['start'], before_analysis['end'])])
            status = 'hdr_reference_master_pair_verified'
        if managed and reference is not None:
            description = 'managed_hdr_sample' if sample else 'managed_hdr_chart'
            status = description + ('_rendered' if reference.get('verified_pq_reference') is True
                                    else '_render_unverified')
        receipt = {'status': status,
                   'settings': setup['readback_result']['settings'], 'rejected_setting': setup['result']['rejected_setting'],
                   'directory': str(directory), 'parent_restored': True, 'parent_settings_unchanged': True,
                   'diagnostic_project_empty': not source or setup['result']['rejected_setting'] is not None,
                   'analysis_ran': metadata is not None,
                   'source_sha_preserved': True if source else None,
                   'metadata_artifact': metadata, 'xml_check': xml_check,
                   'reference_render': reference, 'reference_master_pair': paired_master, 'final_film': False}
        if managed and setup['result']['rejected_setting'] is None:
            receipt['input_override'] = fixture['result']['input_override']
        if sample:
            receipt['sony_review_window']=sample
        _create(directory / 'result.json', receipt)
        return receipt
    except BaseException as exc:
        _create(directory / 'failed.json', {'status': 'failed_no_retry', 'exception_type': type(exc).__name__,
                                            'native_outcome_requires_readonly_inspection': True})
        raise


async def run(workspace, source, expected_source_sha):
    workspace, source = Path(workspace).resolve(strict=True), Path(source)
    if not source.is_absolute() or source.resolve(strict=True) != source:
        raise ValueError('probe source must be canonical')
    if source_sha(source) != expected_source_sha:
        raise ValueError('probe source SHA mismatch')
    async with OfficialMCP() as client:
        calls = OfficialActions(client)
        parent = await calls('connection', 'identity')
        before = await calls('capability', 'snapshot')
    if not parent.get('project_id') or not parent.get('timeline_id'):
        raise ValueError('probe requires a real saved source project and timeline')
    job_id = 'probe-' + secrets.token_hex(8)
    directory = workspace / 'work' / ('resolve-official-' + job_id)
    directory.mkdir(mode=0o700)
    output = directory / '中文 导出验证'
    output.mkdir(mode=0o700)
    name = '_mcp_OfficialProbe_' + job_id
    plan = {'format': 'official-capability-probe-1', 'job_id': job_id, 'parent': parent,
        'source': {'path': str(source), 'sha256': expected_source_sha},
        'project_name': name, 'frames': 12, 'final_film': False}
    _create(directory / 'plan.json', plan)
    _create(directory / 'parent-before.json', before)
    plan_sha = hashlib.sha256(canonical(plan)).hexdigest()
    started = time.monotonic()
    try:
        async with official_capability_backend(workspace, directory,
                job_id=job_id, plan_sha256=plan_sha) as backend:
            expected_identity = {k: parent[k] for k in ('project_id', 'timeline_id')}
            async def bound():
                identity = await backend('connection', 'identity')
                actual = {k: identity[k] for k in ('project_id', 'timeline_id')}
                if actual != expected_identity:
                    raise ValueError('current native identity changed outside diagnostic sequence')
                return dict(expected_identity)
            project_receipt = await backend.write('create-project', 'capability', 'project_copy_start', {
                **{k: parent[k] for k in ('project_id', 'timeline_id')},
                'name': name, 'backup_path': str(directory / 'parent-backup.drp')})
            expected_identity = {'project_id': project_receipt['result']['id'], 'timeline_id': None}
            source_receipt = await backend.write('source-fixture', 'capability', 'source_fixture', {
                **await bound(), 'source_path': str(source)})
            expected_identity['timeline_id'] = source_receipt['result']['timeline_id']
            source_identity = await bound()
            duplicate = await backend.write('duplicate', 'capability', 'duplicate', {
                **source_identity, 'name': '_mcp_OfficialProbe_Duplicate_' + job_id})
            duplicate_id = duplicate['result']['id']
            expected_identity['timeline_id'] = duplicate['result']['current_timeline_id']
            await backend.write('select-copy', 'capability', 'select', {
                **await bound(), 'target_id': duplicate_id})
            expected_identity['timeline_id'] = duplicate_id
            render = await backend.write('render-start', 'capability', 'render_start', {
                **await bound(), 'output_directory': str(output), 'output_name': 'official_probe'})
            render_id = render['result']['job_id']
            status = None
            # Poll from the local software, never wait for a whole render in
            # run_script. Reconnect once read-only to prove persistent job ID.
        async with official_capability_backend(workspace, directory,
                job_id=job_id, plan_sha256=plan_sha) as backend:
            for _ in range(60):
                status = await backend('capability', 'render_status', {
                    **await bound(), 'job_id': render_id})
                if status['status'].get('JobStatus') == 'Complete':
                    break
                if status['status'].get('JobStatus') not in {'Ready', 'Rendering'}:
                    raise ValueError('diagnostic render did not complete successfully')
                await asyncio.sleep(.5)
            else:
                raise ValueError('diagnostic render deadline exceeded; do not resubmit')
            _create(directory / 'render-complete.json', status)
            await backend.write('restore-parent', 'capability', 'restore_project', {
                **await bound(), 'target_project_name': parent['project_name'],
                'target_project_id': parent['project_id'], 'target_timeline_id': parent['timeline_id']})
            after = await backend('capability', 'snapshot')
            _create(directory / 'parent-after.json', after)
            if after != before:
                raise ValueError('parent layout/source boundary differs after restoration')
        source_unchanged = source_sha(source) == expected_source_sha
        if not source_unchanged:
            raise ValueError('source media SHA differs after probe')
        files = [{'path': str(p), 'bytes': p.stat().st_size, 'sha256': source_sha(p)}
                 for p in sorted(output.iterdir()) if p.is_file()]
        if len(files) != 1 or files[0]['bytes'] == 0:
            raise ValueError('diagnostic output missing or ambiguous')
        receipt = {'status': 'native_capability_proof_pending_media_inspection',
            'directory': str(directory), 'job_id': job_id, 'plan_sha256': plan_sha,
            'elapsed_seconds': round(time.monotonic() - started, 3), 'parent_restored': True,
            'parent_layout_source_boundary_unchanged': True, 'source_sha_preserved': source_unchanged,
            'full_parent_grade_parameter_check': False, 'render_job_id': render_id,
            'render_reconnect_verified': True, 'outputs': files, 'final_film': False}
        _create(directory / 'result.json', receipt)
        return receipt
    except BaseException as exc:
        _create(directory / 'failed.json', {'status': 'failed_no_retry',
            'exception_type': type(exc).__name__, 'native_outcome_requires_readonly_inspection': True})
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--source-sha256')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--hdr-setup-only', action='store_true')
    modes.add_argument('--hdr-metadata-probe', action='store_true')
    render_modes = parser.add_mutually_exclusive_group()
    render_modes.add_argument('--render-hdr-reference', action='store_true')
    render_modes.add_argument('--render-hdr-master-reference', action='store_true')
    args = parser.parse_args()
    render_reference = args.render_hdr_reference or args.render_hdr_master_reference
    if render_reference and not args.hdr_metadata_probe:
        parser.error('HDR reference rendering requires --hdr-metadata-probe')
    if args.hdr_setup_only:
        if args.source is not None or args.source_sha256 is not None:
            parser.error('the HDR setup probe does not import media')
        operation = run_hdr_setup_probe(args.workspace)
    else:
        if args.source is None or args.source_sha256 is None:
            parser.error('--source and --source-sha256 are required for the render probe')
        operation = (run_hdr_setup_probe(args.workspace, args.source, args.source_sha256,
                                         render_reference=render_reference,
                                         reference_codec='ProRes4444XQ' if args.render_hdr_master_reference else 'ProRes422HQ')
                     if args.hdr_metadata_probe
                     else run(args.workspace, args.source, args.source_sha256))
    print(json.dumps(asyncio.run(operation), ensure_ascii=False))


if __name__ == '__main__':
    main()
