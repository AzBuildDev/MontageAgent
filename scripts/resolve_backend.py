"""Official backend authority for explicitly bound local capability runs.

Existing production tasks keep their original transport. This factory cannot
convert a legacy plan, clear its journal, or fall back to a legacy connection.
The capability route remains separate until business action parity is accepted.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import stat
import time
import xml.etree.ElementTree as ET

from scripts.resolve_internal_instance import host_instance
from scripts.resolve_official_mcp import OfficialMCP, OfficialProtocolError, OFFICIAL_BINARY, decode_json
from scripts.resolve_official_actions import (HDR_PROBE_SETTINGS, MANAGED_HDR_CHART_NAMES,
    MANAGED_HDR_INPUT_SPACES, MANAGED_HDR_PROBE_PREFIX, MANAGED_HDR_PROBE_SETTINGS,
    MANAGED_HDR_SLOG3_PROBE_PREFIX, MANAGED_HDR_SLOG3_PROBE_SETTINGS, MANAGED_HDR_SLOG3_SAMPLE_PREFIX,
    MANAGED_HDR_WORK_PREFIX, MANAGED_HDR_WORK_SETTINGS, OfficialActions, OfficialActionError, compile_action)

BACKEND = 'blackmagic-official-stdio-v1'


async def read_hdr_parent(workspace):
    # The SDK can return an empty read error just after a timeline selection.
    # A single reconnect is safe here because this call issues no writes.
    for attempt in range(2):
        try:
            with host_instance(workspace):
                async with OfficialMCP() as client:
                    calls=OfficialActions(client)
                    parent=(await calls('connection','context'))['identity']
                    before=await calls('capability','snapshot')
                    settings=await calls('capability','hdr_probe_settings')
            return parent,before,settings
        except OfficialProtocolError as exc:
            if attempt or exc.diagnostic!={'reason':'official_script_error','exception_type':None,
                    'error_sha256':hashlib.sha256(b'').hexdigest(),'reported_fixed_assertion':None}:
                raise


def adapter_sha256():
    return hashlib.sha256(canonical({name: hashlib.sha256(
        Path(__file__).with_name(name).read_bytes()).hexdigest() for name in (
        'resolve_backend.py', 'resolve_official_mcp.py', 'resolve_official_actions.py')})).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(',', ':')).encode('utf-8')


def _directory(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts or path.resolve(strict=True) != path:
        raise ValueError('backend directory must exist without symlinks')
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError('unsafe backend directory')
    return path


def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or info.st_size > 65536):
            raise ValueError('unsafe backend record')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            raise ValueError('backend record exceeds limit')
        return decode_json(data)
    finally:
        os.close(fd)


def sony_review_window(workspace, job_directory, cut_index):
    job=_directory(job_directory)
    if job.parent!=workspace/'work' or not re.fullmatch(r'openmontage-app-[0-9a-f]{32}',job.name):
        raise ValueError('Sony review requires an existing OpenMontage job binding')
    if type(cut_index) is not int or not 1<=cut_index<=45:
        raise ValueError('Sony review requires a bounded cut index')
    pointer=_read(job/'hdr-technical-candidates-current.json')
    technical_path=Path(pointer['receipt_path'])
    if (technical_path.parent.parent!=job or not technical_path.parent.name.startswith('hdr-technical-candidates-')
            or technical_path.name!='operation.json' or technical_path.resolve(strict=True)!=technical_path
            or hashlib.sha256(technical_path.read_bytes()).hexdigest()!=pointer['receipt_sha256']):
        raise ValueError('Sony review requires the current exact HDR technical receipt')
    technical=_read(technical_path)
    inspection_path=Path(technical['source_inspection_path'])
    if (inspection_path.parent!=job or inspection_path.resolve(strict=True)!=inspection_path
            or hashlib.sha256(inspection_path.read_bytes()).hexdigest()!=technical['source_inspection_sha256']):
        raise ValueError('Sony review source inspection differs from its technical receipt')
    inspection=_read(inspection_path)
    cuts=[cut for cut in technical['cuts'] if cut['cut_index']==cut_index]
    sources=[s for s in inspection['sources'] if cut_index in s['cut_indices']]
    if (len(cuts)!=1 or len(sources)!=1 or technical['plan_sha256']!=inspection['plan_sha256']
            or technical['job_id']!=inspection['job_id']):
        raise ValueError('Sony review could not match one exact inspected cut')
    cut, source=cuts[0],sources[0]
    profile='sony_sgamut3cine_slog3'
    evidence=source['evidence']
    fingerprint=cut['source_fingerprint']
    if (cut['profile']!=profile or source['classification']['profile']!=profile
            or evidence['source_path']!=cut['source_path'] or evidence['fingerprint']!=fingerprint):
        raise ValueError('Sony review cut does not have matching verified colour identity')
    windows=[row for row in inspection['review_candidates'] if row['timeline_item_id']==cut['timeline_item_id']
             and row['media_pool_item_id']==cut['media_pool_item_id']]
    if len(windows)!=1:
        raise ValueError('Sony review requires one exact source frame window')
    start,end=[windows[0][key] for key in ('source_start_frame','source_end_frame')]
    if type(start) is not int or type(end) is not int or not 0<=start<=end-12:
        raise ValueError('Sony review requires at least twelve frames inside the approved source bounds')
    offset=start+(end-start-12)//2
    return {'job_directory':str(job),'cut_index':cut_index,'source_start_frame':offset,
            'source_end_frame':offset+12,'source_path':cut['source_path'],'source_sha256':fingerprint['sha256'],
            'technical_sha256':pointer['receipt_sha256'],'inspection_sha256':technical['source_inspection_sha256']}


def _create(path, value):
    data = canonical(value)
    if len(data) > 65536:
        raise ValueError('backend record exceeds limit')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb', closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(fd)
    finally:
        os.close(fd)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_probe_metadata_xml(path):
    path = Path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 1024 * 1024:
            raise ValueError('diagnostic Dolby XML is not a bounded regular file')
        data = source.read(1024 * 1024 + 1)
    if len(data) != info.st_size:
        raise ValueError('diagnostic Dolby XML changed while reading')
    root, artifact = _parse_probe_metadata_xml(data, path)
    return root, artifact, data


def _parse_probe_metadata_xml(data, path):
    if any(marker in data.lower() for marker in (b'<!doctype', b'<!entity', b'\0')):
        raise ValueError('diagnostic Dolby XML is unsafe or changed while reading')
    root = ET.fromstring(data)
    return root, {'path': str(path), 'sha256': hashlib.sha256(data).hexdigest(),
                  'bytes': len(data), 'root': root.tag}


def _probe_metadata_artifact(path):
    return _read_probe_metadata_xml(path)[1]


def verify_dolby_xml(path, *, expected_sha256, expected_rate, frame_ranges, expected_primaries,
                     expected_mastering_display=None):
    """Verify the observed Resolve CM 4.0.2 shot-based XML against the native cut."""
    root, artifact, _ = _read_probe_metadata_xml(path)
    return _verify_dolby_xml(root, artifact, expected_sha256=expected_sha256, expected_rate=expected_rate,
                            frame_ranges=frame_ranges, expected_primaries=expected_primaries,
                            expected_mastering_display=expected_mastering_display)


def _verify_dolby_xml(root, artifact, *, expected_sha256, expected_rate, frame_ranges, expected_primaries,
                      expected_mastering_display):
    uri = 'http://www.dolby.com/schemas/dvmd/4_0_2'
    namespace = {'d': uri}
    if artifact['sha256'] != expected_sha256 or root.tag != f'{{{uri}}}DolbyLabsMDF':
        raise ValueError('Dolby XML digest or observed CM 4.0.2 schema does not match')

    def one(element, xpath):
        rows = element.findall(xpath, namespace)
        if len(rows) != 1:
            raise ValueError(f'Dolby XML requires exactly one {xpath}')
        return rows[0]

    def text(element, xpath):
        value = (one(element, xpath).text or '').strip()
        if not value:
            raise ValueError(f'Dolby XML omitted {xpath}')
        return value

    def int_values(value, size):
        tokens = value.split()
        if len(tokens) != size or any(re.fullmatch(r'[0-9]{1,10}', item) is None for item in tokens):
            raise ValueError('Dolby XML contains an invalid frame position, length or rate')
        return tuple(map(int, tokens))

    def decimals(value, size):
        tokens = value.split()
        if len(tokens) != size or any(re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,12})?', item) is None for item in tokens):
            raise ValueError('Dolby XML contains an invalid normalized numeric field')
        try:
            return tuple(Decimal(token) for token in tokens)
        except InvalidOperation as exc:
            raise ValueError('invalid Dolby XML number') from exc

    if text(root, 'd:Version') != '4.0.2':
        raise ValueError('Dolby XML version differs from the known 4.0.2 schema')
    track = one(root, 'd:Outputs/d:Output/d:Video/d:Track')
    rate = int_values(text(track, 'd:EditRate'), 2)
    if rate != tuple(expected_rate) or 0 in rate:
        raise ValueError('Dolby XML edit rate differs from the bound reference')
    color = one(track, 'd:ColorEncoding')
    if text(color, 'd:Encoding') != 'pq' or text(color, 'd:ColorSpace') != 'rgb':
        raise ValueError('Dolby XML requires PQ RGB color encoding')
    def primaries_for(element):
        xyz = one(element, 'd:Primaries')
        coordinates = tuple(decimals(text(xyz, f'd:{axis}'), 2) for axis in ('Red', 'Green', 'Blue'))
        if decimals(text(element, 'd:WhitePoint'), 2) == decimals('0.3127 0.329', 2):
            for label, values in {'rec2020': ('0.708 0.292', '0.170 0.797', '0.131 0.046'),
                                  'p3d65': ('0.68 0.32', '0.265 0.69', '0.15 0.06')}.items():
                if coordinates == tuple(decimals(value, 2) for value in values):
                    return label
        raise ValueError('Dolby XML color primaries or D65 white point were not recognized')

    primaries = primaries_for(color)
    if expected_primaries not in ('rec2020', 'p3d65'):
        raise ValueError('unsupported expected Dolby output color encoding')
    level254 = one(track, 'd:PluginNode/d:Level254')
    if level254.attrib != {'level': '254'} or int_values(text(level254, 'd:CMVersion'), 2) not in {
            (4, 0), (4, 1), (4, 2)}:
        raise ValueError('Dolby XML does not carry a supported CM 4.0 analysis version')
    shots = track.findall('d:Shot', namespace)
    if not 0 < len(shots) == len(frame_ranges) <= 256:
        raise ValueError('Dolby XML shot coverage differs from the bound cut')
    seen, checked_frames = set(), 0
    previous_end = None
    for shot, expected_range in zip(shots, frame_ranges):
        identifier = text(shot, 'd:UniqueID')
        record = one(shot, 'd:Record')
        start, = int_values(text(record, 'd:In'), 1)
        length, = int_values(text(record, 'd:Duration'), 1)
        if (len(identifier) > 128 or identifier in seen or not length
                or (start, start + length) != tuple(expected_range)
                or (previous_end is not None and start != previous_end)):
            raise ValueError('Dolby XML shot ID or contiguous frame range differs from the bound cut')
        level1 = one(shot, 'd:PluginNode/d:DVDynamicData/d:Level1')
        low, middle, high = decimals(text(level1, 'd:ImageCharacter'), 3)
        if level1.attrib != {'level': '1'} or not 0 <= low <= middle <= high <= 1:
            raise ValueError('Dolby XML shot has invalid L1 luminance metadata')
        seen.add(identifier)
        checked_frames += length
        previous_end = start + length
    result = {'artifact': artifact, 'xml_version': '4.0.2', 'edit_rate': list(rate),
              'verified_shot_count': len(shots), 'verified_frame_count': checked_frames,
              'encoding': 'pq', 'actual_primaries': primaries, 'expected_primaries': expected_primaries,
              'matches_requested_color_encoding': primaries == expected_primaries}
    if expected_mastering_display is not None:
        mastering = one(track, 'd:PluginNode/d:DVGlobalData/d:MasteringDisplay')
        display_id, = int_values(text(mastering, 'd:ID'), 1)
        peak, = int_values(text(mastering, 'd:PeakBrightness'), 1)
        observed = {'id': display_id, 'peak_nits': peak, 'primaries': primaries_for(mastering)}
        result.update(mastering_display=observed, expected_mastering_display=expected_mastering_display,
                      matches_requested_mastering_display=observed == expected_mastering_display)
    return result


def rec2020_master_xml(path, *, expected_sha256, expected_rate, frame_ranges):
    """Reproduce only the ColorEncoding change observed in Resolve's Rec.2020 export."""
    root, artifact, original = _read_probe_metadata_xml(path)
    check = dict(expected_rate=expected_rate, frame_ranges=frame_ranges, expected_primaries='rec2020',
                 expected_mastering_display={'id': 21, 'peak_nits': 1000, 'primaries': 'rec2020'})
    verified = _verify_dolby_xml(root, artifact, expected_sha256=expected_sha256, **check)
    if not verified['matches_requested_mastering_display']:
        raise ValueError('cannot adjust encoding for a Dolby XML with different mastering display')
    if verified['matches_requested_color_encoding']:
        return original

    opening, closing = b'<ColorEncoding>', b'</ColorEncoding>'
    if original.count(opening) != 1 or original.count(closing) != 1:
        raise ValueError('expected one native unprefixed ColorEncoding block')
    prefix, _, body = original.partition(opening)
    block, boundary, suffix = body.partition(closing)
    if not boundary:
        raise ValueError('native ColorEncoding block is not closed')
    namespace = {'d': 'http://www.dolby.com/schemas/dvmd/4_0_2'}
    primaries = root.find('d:Outputs/d:Output/d:Video/d:Track/d:ColorEncoding/d:Primaries', namespace)
    replacements = {'Red': ('0.68 0.32', '0.708 0.292'), 'Green': ('0.265 0.69', '0.17 0.797'),
                    'Blue': ('0.15 0.06', '0.131 0.046')}
    adjusted = block
    for channel, (previous, current) in replacements.items():
        pattern = f'<{channel}>{previous}</{channel}>'.encode('ascii')
        if adjusted.count(pattern) != 1:
            raise ValueError('ColorEncoding differs from Resolve native P3 coordinates')
        adjusted = adjusted.replace(pattern, f'<{channel}>{current}</{channel}>'.encode('ascii'), 1)
        primaries.find(f'd:{channel}', namespace).text = current
    patched = prefix + opening + adjusted + closing + suffix
    output_root, output = _parse_probe_metadata_xml(patched, path)
    if ET.tostring(output_root) != ET.tostring(root):
        raise ValueError('ColorEncoding adjustment changed unrelated XML content')
    result = _verify_dolby_xml(output_root, output, expected_sha256=hashlib.sha256(patched).hexdigest(), **check)
    if not result['matches_requested_color_encoding'] or not result['matches_requested_mastering_display']:
        raise ValueError('adjusted Dolby XML does not match the Rec.2020 master')
    return patched


def matches_sample_source_window(row, start):
    try:
        offset=row['source_left_offset']
        length=(row['source_end_time']-row['source_start_time'])*float(row['source_fps'])
        return (type(offset) in {int,float} and math.isclose(offset,start,rel_tol=0,abs_tol=.00001)
                and math.isclose(length,12,rel_tol=0,abs_tol=.0001)
                and row['source_start'] in {start-1,start}
                and row['source_end'] in {start+11,start+12})
    except (KeyError,TypeError,ValueError):
        return False


def _verify_postcondition(action, params, result, actual):
    """Action-specific evidence; callers cannot choose a weaker comparison."""
    if action=='export_managed_hdr_creative_proof':
        if (result!={'item_id':params['item_id'],'output_directory':params['output_directory'],
                    'temporary_still_deleted':True}
                or any(actual['identity'].get(key)!=params[key] for key in ('project_id','timeline_id'))
                or not any(row['id']==params['item_id'] for row in actual['rows'])):
            raise ValueError('Managed HDR creative proof changed its exact target')
        return
    if action=='import_managed_hdr_work':
        if (result!=actual or actual.get('project_name')!=params['name'] or actual.get('timeline_name')!=params['timeline_name']
                or not actual.get('project_id') or actual['project_id']==params['project_id'] or not actual.get('timeline_id')):
            raise ValueError('Managed HDR import failed its independent identity readback')
        return
    if action=='load_managed_hdr_work':
        if (actual.get('project_name')!=params['target_project_name']
                or result!={key:actual.get(key) for key in ('project_id','timeline_id')}
                or any(result[key]!=params['target_'+key] for key in result)):
            raise ValueError('Managed HDR PQ review loaded another project or timeline')
        return
    if action=='queue_managed_hdr_review':
        items=[row for row in actual.get('jobs',[]) if row.get('JobId')==result.get('job_id')]
        expected={'TargetDir':params['output_directory'],'OutputFilename':params['output_name']+'.mov',
                  'MarkIn':params['range_start'],'MarkOut':params['range_end']-1,'IsExportAudio':False,
                  'IsExportVideo':True,'FormatWidth':1920,'FormatHeight':1080,'VideoCodec':'Apple ProRes 4444 XQ',
                  'VideoFormat':'QuickTime'}
        if (not result.get('job_id') or result.get('start_frame')!=params['range_start']
                or result.get('end_frame_exclusive')!=params['range_end'] or len(items)!=1
                or any(items[0].get(key)!=entry for key,entry in expected.items())):
            raise ValueError('Managed HDR PQ queue differs from its approved output and exact frame range')
        return
    if action=='start_managed_hdr_review':
        if (result!={'job_id':params['job_id']} or actual.get('job_id')!=params['job_id']
                or actual.get('status',{}).get('JobStatus') not in {'Rendering','Complete'}):
            raise ValueError('Managed HDR PQ renderer did not acknowledge that exact queue job')
        return
    if action in {'configure_managed_hdr_work','apply_managed_hdr_work_grade','apply_managed_hdr_creative_grade'}:
        identity=actual.get('identity',{})
        if (any(identity.get(key)!=params[key] for key in ('project_id','timeline_id'))
                or not identity.get('project_name','').startswith(MANAGED_HDR_WORK_PREFIX)):
            raise ValueError('Managed HDR native readback left its working copy')
        if action=='configure_managed_hdr_work':
            if result!={**actual,'rejected_setting':None} or actual.get('settings')!=MANAGED_HDR_WORK_SETTINGS:
                raise ValueError('Managed HDR work settings did not roundtrip')
        else:
            expected={key:params[key] for key in ('item_id','input_color_space','node_label')}
            rows=[row for row in actual.get('rows',[]) if row['id']==params['item_id']]
            expected_nodes=3 if action=='apply_managed_hdr_creative_grade' else 1
            if expected_nodes==3 and actual.get('creative_labels')!=[params['node_label'],'HDR Creative Palette','HDR Creative Density']:
                raise ValueError('Managed HDR creative readback lost native node order')
            if (result!=expected or len(rows)!=1 or rows[0]['media_id']!=params['media_id']
                    or rows[0]['source_path']!=params['source_path'] or rows[0]['node_count']!=expected_nodes
                    or rows[0]['first_node']!=params['node_label'] or rows[0]['input_color_space']!=params['input_color_space']
                    or actual.get('settings')!=MANAGED_HDR_WORK_SETTINGS):
                raise ValueError('Managed HDR grade or colour input differs from native readback')
        return
    if action == 'render_hdr_probe' and isinstance(result, dict) and result.get('rejected_stage') in {
            'settings', 'queue', 'start'}:
        raise ValueError('HDR diagnostic render was rejected at ' + result['rejected_stage'])
    if action in {'configure_hdr_probe', 'configure_managed_hdr_probe'}:
        managed = action == 'configure_managed_hdr_probe'
        settings = MANAGED_HDR_PROBE_SETTINGS if managed else HDR_PROBE_SETTINGS
        prefix = MANAGED_HDR_PROBE_PREFIX if managed else '_mcp_OfficialProbe_HDR_'
        if managed and isinstance(actual,dict) and isinstance(actual.get('identity'),dict):
            if str(actual['identity'].get('project_name','')).startswith(MANAGED_HDR_SLOG3_PROBE_PREFIX):
                settings = MANAGED_HDR_SLOG3_PROBE_SETTINGS
        if (not isinstance(result, dict) or not isinstance(actual, dict)
                or set(result) != {'identity', 'timeline_count', 'settings', 'rejected_setting'}
                or {key: result[key] for key in actual if key in result} != actual
                or set(actual) != {'identity', 'timeline_count', 'settings'}
                or not isinstance(actual['identity'], dict) or not isinstance(actual['settings'], dict)
                or actual['identity'].get('project_id') != params['project_id']
                or not actual['identity'].get('project_name', '').startswith(prefix)
                or actual['identity'].get('timeline_id') is not None
                or type(actual['timeline_count']) is not int or actual['timeline_count'] != 0
                or set(actual['settings']) != set(settings)
                or (result['rejected_setting'] is None and actual['settings'] != settings)
                or (result['rejected_setting'] is not None and result['rejected_setting'] not in settings)):
            raise ValueError('HDR diagnostic setup differs from independent native readback')
        return
    if action == 'analyze_managed_hdr_creative':
        identity=actual.get('identity',{})
        cuts=canonical([[row['id'],row['start'],row['end']] for row in actual.get('rows',[])]).decode()
        if (result!={'working':actual,'metadata_path':params['metadata_path']}
                or any(identity.get(key)!=params[key] for key in ('project_id','timeline_id'))
                or cuts!=params['cut_ranges']):
            raise ValueError('Dolby Vision analysis changed the checked creative timeline')
        return
    if action in {'analyze_hdr_probe','apply_hdr_calibration_cst'}:
        rows = [row for row in actual.get('items', []) if row.get('kind') == 'video']
        identity = actual.get('identity', {})
        expected={'timeline_id':params['timeline_id'],'item_id':params['item_id']}
        if action=='analyze_hdr_probe':
            expected.update(frame_count=12,metadata_path=params['metadata_path'],
                            analysis='start_returned_success',xml_export='returned_success')
        else:
            expected['path']=params['path']
        if (result != expected
                or identity.get('project_id') != params['project_id']
                or identity.get('timeline_id') != params['timeline_id']
                or len(rows) != 1 or rows[0].get('id') != params['item_id']
                or action=='apply_hdr_calibration_cst' and rows[0].get('media_id')!=params['media_id']
                or rows[0].get('start') != actual.get('start') or rows[0].get('end') != actual.get('end')
                or rows[0].get('end', 0) - rows[0].get('start', 0) != 12):
            raise ValueError('native HDR diagnostic changed its timeline or item scope')
        return
    required_ids = {
        'duplicate': ('id', 'original_id', 'current_timeline_id'),
        'project_copy_start': ('id', 'original_id'),
        'select': ('id',), 'restore_project': ('project_id', 'timeline_id'),
        'recover_managed_hdr_parent': ('project_id','timeline_id'),
        'source_fixture': ('timeline_id', 'item_id', 'media_id'),
        'source_fixture_window': ('timeline_id', 'item_id', 'media_id'),
        'render_start': ('job_id',), 'render_hdr_probe': ('job_id',),
    }.get(action)
    if (required_ids is None or not isinstance(result, dict) or not isinstance(actual, dict)
            or any(not isinstance(result.get(k), str) or not result[k] for k in required_ids)):
        raise ValueError('official native postcondition requires real nonempty native IDs')
    valid = False
    if action == 'duplicate':
        rows = actual.get('timelines', [])
        matches = [r for r in rows if r.get('name') == params['name']]
        valid = (len(matches) == 1 and matches[0].get('id') == result.get('id')
            and bool(result.get('id')) and result['id'] != params['timeline_id']
            and result.get('original_id') == params['timeline_id']
            and result.get('current_timeline_id') in {params['timeline_id'], result['id']}
            and any(r.get('id') == params['timeline_id'] for r in rows))
    elif action == 'project_copy_start':
        valid = (actual.get('project_name') == params['name']
            and actual.get('project_id') == result.get('id') and bool(result.get('id'))
            and result['id'] != params['project_id'] and actual.get('timeline_id') is None)
    elif action == 'select':
        valid = (actual.get('project_id') == params['project_id']
            and actual.get('timeline_id') == params['target_id'] == result.get('id'))
    elif action in {'restore_project','recover_managed_hdr_parent'}:
        valid = (actual.get('project_id') == result.get('project_id') == params['target_project_id']
            and actual.get('timeline_id') == result.get('timeline_id') == params['target_timeline_id'])
    elif action in {'source_fixture','source_fixture_window'}:
        items = actual.get('items', [])
        identity = actual.get('identity', {})
        source_start=params.get('source_start_frame',0)
        valid = (identity.get('project_id') == params['project_id']
            and identity.get('timeline_id') == result.get('timeline_id')
            and len(items) == 1 and items[0].get('id') == result.get('item_id')
            and items[0].get('media_id') == result.get('media_id')
            and items[0].get('source_path') == params['source_path']
            and (matches_sample_source_window(items[0],source_start) if action=='source_fixture_window'
                 else items[0].get('source_start')==0 and items[0].get('source_end')==12)
            and items[0].get('end', 0) - items[0].get('start', 0) == 12)
        if identity.get('project_name', '').startswith(MANAGED_HDR_PROBE_PREFIX):
            override = result.get('input_override')
            valid = (valid and isinstance(override, dict)
                     and set(override) == {'before', 'accepted', 'after', 'gamma'}
                     and type(override['accepted']) is bool
                     and all(override[key] is None or isinstance(override[key], str) and len(override[key]) <= 128
                             for key in ('before', 'after', 'gamma')))
    elif action in {'render_start', 'render_hdr_probe'}:
        rows = [r for r in actual.get('jobs', []) if r.get('JobId') == result.get('job_id')]
        valid = (bool(result.get('job_id')) and len(rows) == 1
            and rows[0].get('TargetDir') == params['output_directory']
            and rows[0].get('MarkIn') == result.get('start_frame')
            and rows[0].get('MarkOut') == result.get('end_frame_exclusive', 0) - 1)
        if action == 'render_hdr_probe':
            valid = (valid and rows[0].get('IsExportAudio') is False
                     and rows[0].get('FormatWidth') == 3840 and rows[0].get('FormatHeight') == 2160)
    if not valid:
        raise ValueError('official native postcondition differs from fixed action contract')


class OfficialBackend:
    """One job/plan binding with append-only operation evidence.

    A dispatch file without a verified file blocks *all* subsequent writes in
    this run, including after process death. No approval token is persisted.
    """
    def __init__(self, workspace, directory, *, job_id, plan_sha256):
        self.workspace = _directory(workspace)
        self.directory = _directory(directory)
        if not self.directory.is_relative_to(self.workspace / 'work'):
            raise ValueError('official execution directory must be inside workspace/work')
        if not isinstance(job_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', job_id):
            raise ValueError('invalid backend job ID')
        if not isinstance(plan_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', plan_sha256):
            raise ValueError('invalid backend plan SHA')
        if self.directory != self.workspace / 'work' / ('resolve-official-' + job_id):
            raise ValueError('official run directory must be canonical for its job ID')
        plan = _read(self.directory / 'plan.json')
        if hashlib.sha256(canonical(plan)).hexdigest() != plan_sha256:
            raise ValueError('official plan content differs from pinned SHA')
        self.binding = {'backend': BACKEND, 'job_id': job_id, 'plan_sha256': plan_sha256,
                        'resolve_version': '21.1',
                        'adapter_sha256': adapter_sha256(),
                        'binary_sha256': hashlib.sha256(OFFICIAL_BINARY.read_bytes()).hexdigest()}
        pin = self.directory / 'backend-binding.json'
        # Serialize initial binding creation across supported local routes.
        with host_instance(self.workspace):
            if os.path.lexists(pin):
                if _read(pin) != self.binding:
                    raise ValueError('task backend binding changed; cannot resume or switch')
            else:
                _create(pin, self.binding)
        self.client = None

    async def __aenter__(self):
        self.client = await OfficialMCP().__aenter__()
        return self

    async def __aexit__(self, *args):
        await self.client.__aexit__(*args)

    async def __call__(self, tool, action, params=None):
        spec, script, _ = compile_action(tool, action, params)
        if spec.writes:
            raise OfficialActionError('write requires an operation ID and explicit readback')
        return await self.client._fixed_script(script)

    def _validate_managed_work_write(self,plan,action,operation,params):
        recovery=plan.get('recovery')
        entry={'load_managed_hdr_work':'load-existing-copy'} if recovery else {'import_managed_hdr_work':'import-project'}
        key={**entry,'configure_managed_hdr_work':'configure-hdr',
             'duplicate':'duplicate','select':'select-copy','restore_project':'restore-parent'}.get(action)
        if action=='apply_managed_hdr_work_grade':
            cuts=[row for row in plan['cuts'] if operation==f"apply-{row['cut_index']:03d}"]
            if len(cuts)!=1:
                raise ValueError('Managed HDR operation does not bind an approved cut')
            key=operation
        if operation!=key:
            raise ValueError('Invalid managed HDR operation')
        if action=='import_managed_hdr_work':
            path=self.directory/'assembly-export.drp'
            if (params!={**{key:plan['parent'][key] for key in ('project_id','timeline_id')},
                        'name':MANAGED_HDR_WORK_PREFIX+self.binding['job_id'],
                        'backup_path':str(path),'timeline_name':plan['timeline_name']}
                    or path.resolve(strict=True)!=path or path.stat().st_size>32*1024*1024
                    or hashlib.sha256(path.read_bytes()).hexdigest()!=plan['backup_sha256']):
                raise ValueError('Managed HDR import does not bind the exact assembly export')
            return
        if action=='load_managed_hdr_work':
            imported=recovery['identity']
            expected={**{key:plan['parent'][key] for key in ('project_id','timeline_id')},
                      **{'target_'+key:imported[key] for key in ('project_id','project_name','timeline_id')}}
            proof=Path(recovery['clock_receipt'])
            if (params!=expected or proof.parent.parent!=self.directory.parent or proof.resolve(strict=True)!=proof
                    or hashlib.sha256(proof.read_bytes()).hexdigest()!=recovery['clock_sha256']):
                raise ValueError('Managed HDR continuation must load the same verified imported project')
            return
        entry_operation='load-existing-copy' if recovery else 'import-project'
        imported=_read(self.directory/(entry_operation+'.verified.json'))['readback_result' if recovery else 'result']
        if recovery and imported!=recovery['identity']:
            raise ValueError('Managed HDR continuation changed the recovered project')
        if params['project_id']!=imported['project_id']:
            raise ValueError('Managed HDR may modify only its imported project')
        imported_context={key:imported[key] for key in ('project_id','timeline_id')}
        if action=='restore_project':
            if {key:params[key] for key in ('target_project_id','target_timeline_id','target_project_name')}!=plan['restore_target']:
                raise ValueError('Managed HDR restore target changed')
        elif action=='configure_managed_hdr_work':
            if params!=imported_context:
                raise ValueError('Managed HDR configuration left the imported assembly')
        elif action=='duplicate':
            if params!={**imported_context,'name':plan['duplicate_name']} or not (self.directory/'configure-hdr.verified.json').is_file():
                raise ValueError('Managed HDR duplicate differs from approved configuration')
        elif action=='select':
            duplicate=_read(self.directory/'duplicate.verified.json')['result']
            if params!={'project_id':imported['project_id'],'timeline_id':duplicate['current_timeline_id'],
                        'target_id':duplicate['id']}:
                raise ValueError('Managed HDR selection differs from the verified duplicate')
        elif action=='apply_managed_hdr_work_grade':
            selected=_read(self.directory/'select-copy.verified.json')['result']
            authored=cuts[0]
            before=_read(self.directory/'working-before.json')
            native=before['rows'][authored['cut_index']-1]
            expected={'project_id':imported['project_id'],'timeline_id':selected['id'],'item_id':native['id'],
                      'media_id':native['media_id'],'source_path':authored['source_path'],
                      'input_color_space':authored['input_color_space'],'path':authored['path'],'node_label':authored['node_label']}
            path=Path(authored['path'])
            if (params!=expected or path.parent!=self.directory or path.resolve(strict=True)!=path
                    or path.stat().st_size>128*1024 or hashlib.sha256(path.read_bytes()).hexdigest()!=authored['sha256']):
                raise ValueError('Managed HDR grade differs from the exact approved duplicate and template')

    def _validate_managed_review_write(self,plan,action,operation,params):
        verified_creative=plan.get('verified_creative')
        if verified_creative:
            key={'queue_managed_hdr_review':'queue-review','start_managed_hdr_review':'start-review',
                 'restore_project':'restore-parent'}.get(action)
            proof=Path(verified_creative['proof'])
            if (key!=operation or proof.parent.parent!=self.directory.parent or proof.resolve(strict=True)!=proof
                    or hashlib.sha256(proof.read_bytes()).hexdigest()!=verified_creative['proof_sha256']):
                raise ValueError('Managed PQ creative recovery can only render its independently verified grade')
            active=verified_creative['working']
            target={k:active['identity'][k] for k in ('project_id','timeline_id')}
            if key=='queue-review':
                output=self.directory/'media'
                expected={**target,'output_directory':str(output),'output_name':'PQ-Technical-Review',
                          'range_start':active['start'],'range_end':active['end']}
                if output.resolve(strict=True)!=output or list(output.iterdir()):
                    raise ValueError('Managed PQ creative recovery requires a fresh isolated render destination')
            elif key=='start-review':
                expected={**target,'job_id':_read(self.directory/'queue-review.verified.json')['result']['job_id']}
            else:
                expected={**target,**plan['restore_target']}
                terminal=_read(self.directory/'review-terminal.json')
                if terminal['status'].get('JobStatus') not in {'Complete','Failed','Cancelled'} or terminal['rendering'] is not False:
                    raise ValueError('Managed PQ creative recovery must reach terminal status before restore')
            if params!=expected:
                raise ValueError('Managed PQ creative recovery differs from the verified render boundary')
            return
        actions={'load_managed_hdr_work':'load-work','queue_managed_hdr_review':'queue-review',
                 'start_managed_hdr_review':'start-review','restore_project':'restore-parent'}
        revision=plan.get('revision')
        creative=bool(revision and revision.get('method')=='creative')
        if revision:
            actions.update(duplicate='duplicate-revision',select='select-revision',
                           apply_managed_hdr_work_grade='apply-revision')
        if creative:
            actions.pop('apply_managed_hdr_work_grade')
            if action=='apply_managed_hdr_creative_grade':
                matches=[row for row in revision['cuts'] if operation==f"style-{row['cut_index']:03d}"]
                if len(matches)!=1:
                    raise ValueError('Creative HDR operation is outside its verified cut list')
                actions[action]=operation
        if operation!=actions.get(action):
            raise ValueError('Invalid managed HDR PQ review operation')
        work=plan['working']
        target={key:work['identity'][key] for key in ('project_id','timeline_id')}
        current=dict(target)
        selection=self.directory/'select-revision.verified.json'
        if revision and selection.is_file():
            current['timeline_id']=_read(selection)['result']['id']
        if action=='load_managed_hdr_work':
            expected={'project_id':plan['parent']['project_id'],'timeline_id':plan['parent']['timeline_id'],
                      **{'target_'+key:work['identity'][key] for key in ('project_id','project_name','timeline_id')}}
        elif action=='duplicate':
            expected={**target,'name':revision['duplicate_name']}
            if _read(self.directory/'load-work.verified.json')['result']!=target:
                raise ValueError('Managed HDR revision must duplicate the verified work copy')
        elif action=='select':
            duplicate=_read(self.directory/'duplicate-revision.verified.json')['result']
            expected={'project_id':target['project_id'],'timeline_id':duplicate['current_timeline_id'],
                      'target_id':duplicate['id']}
        elif action=='apply_managed_hdr_work_grade':
            copy=_read(self.directory/'revision-before.json')
            row=copy['rows'][revision['cut_index']-1]
            path=self.directory/'PeakRevision.drx'
            expected={**current,'item_id':row['id'],'media_id':row['media_id'],'source_path':row['source_path'],
                      'input_color_space':'S-Gamut3.Cine/S-Log3','path':str(path),'node_label':'S-Log3 peak revision'}
            if (not selection.is_file() or path.resolve(strict=True)!=path or path.stat().st_size>128*1024
                    or hashlib.sha256(path.read_bytes()).hexdigest()!=revision['template_sha256']
                    or row['source_path']!=work['rows'][revision['cut_index']-1]['source_path']):
                raise ValueError('Managed HDR revision grade does not bind the verified affected cut')
        elif action=='apply_managed_hdr_creative_grade':
            approved=matches[0]
            copy=_read(self.directory/'revision-before.json')
            row=copy['rows'][approved['cut_index']-1]
            path=self.directory/f"Creative-{approved['cut_index']:03d}.drx"
            expected={**current,'item_id':row['id'],'media_id':row['media_id'],'source_path':row['source_path'],
                      'input_color_space':row['input_color_space'],'path':str(path),'node_label':row['first_node']}
            if (not selection.is_file() or path.resolve(strict=True)!=path or path.stat().st_size>128*1024
                    or hashlib.sha256(path.read_bytes()).hexdigest()!=approved['sha256']
                    or row['source_path']!=work['rows'][approved['cut_index']-1]['source_path']):
                raise ValueError('Creative HDR grade does not bind the sealed technical cut and template')
        elif action=='queue_managed_hdr_review':
            loaded=_read(self.directory/'load-work.verified.json')['result']
            applied=[f"style-{row['cut_index']:03d}" for row in revision['cuts']] if creative else ['apply-revision']
            if loaded!=target or revision and any(not (self.directory/(key+'.verified.json')).is_file() for key in applied):
                raise ValueError('Managed HDR review must use the verified loaded copy')
            output=self.directory/'media'
            expected={**current,'output_directory':str(output),'output_name':'PQ-Technical-Review',
                      'range_start':work['start'],'range_end':work['end']}
            if output.resolve(strict=True)!=output or list(output.iterdir()):
                raise ValueError('Managed HDR PQ review requires its fresh isolated output directory')
        elif action=='start_managed_hdr_review':
            queued=_read(self.directory/'queue-review.verified.json')['result']
            expected={**current,'job_id':queued['job_id']}
        else:
            expected={**current,**plan['restore_target']}
            if (self.directory/'start-review.dispatched.json').exists():
                terminal=_read(self.directory/'review-terminal.json')
                if (terminal['status'].get('JobStatus') not in {'Complete','Failed','Cancelled'}
                        or terminal['rendering'] is not False):
                    raise ValueError('Managed HDR review must reach terminal native state before restore')
        if params!=expected:
            raise ValueError('Managed HDR review parameters differ from the bound project or render')

    async def write(self, operation_id, tool, action, params):
        if not isinstance(operation_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', operation_id):
            raise ValueError('invalid operation ID')
        spec, script, template_sha = compile_action(tool, action, params)
        if not spec.writes or not spec.bound:
            raise ValueError('write requires a bound mutating action')
        if tool != 'capability':
            raise ValueError('only diagnostic write contracts are implemented')
        plan = _read(self.directory / 'plan.json')
        if plan.get('format') == 'official-failed-probe-restoration-1':
            if action != 'restore_project' or params != plan.get('restore_params'):
                raise ValueError('failed probe recovery only permits exact parent restoration')
        elif plan.get('format')=='official-managed-hdr-crash-recovery-1':
            if action!='recover_managed_hdr_parent' or operation_id!='restore-parent' or params!=plan['restore_params']:
                raise ValueError('Managed HDR crash recovery only permits exact parent restoration')
        elif plan.get('format')=='official-managed-hdr-work-1':
            self._validate_managed_work_write(plan,action,operation_id,params)
        elif plan.get('format')=='official-managed-hdr-review-1':
            self._validate_managed_review_write(plan,action,operation_id,params)
        elif plan.get('format')=='official-managed-hdr-source-clock-probe-1':
            actions={'load_managed_hdr_work':'load-existing-copy','restore_project':'restore-parent'}
            if actions.get(action)!=operation_id or params!=plan[operation_id]:
                raise ValueError('HDR source clock probe can only switch between its recorded timelines')
        elif plan.get('format')=='official-managed-hdr-render-adoption-1':
            key={'start_managed_hdr_review':'start-review','restore_project':'restore-parent'}.get(action)
            if key!=operation_id or params!=plan[key]:
                raise ValueError('Managed PQ recovery can start only the adopted render job or restore its parent')
            proof=self.directory/'adopted-queue.json'
            if hashlib.sha256(proof.read_bytes()).hexdigest()!=plan['adoption_sha256']:
                raise ValueError('Managed PQ queue adoption evidence changed')
            if action=='restore_project':
                terminal=_read(self.directory/'review-terminal.json')
                if terminal['status'].get('JobStatus') not in {'Complete','Failed','Cancelled'} or terminal['rendering'] is not False:
                    raise ValueError('Managed PQ adopted render must reach native terminal state before restore')
        elif plan.get('format')=='official-managed-hdr-creative-proof-1':
            output=self.directory/'export'
            if (action!='export_managed_hdr_creative_proof' or operation_id!='export-grade'
                    or params!=plan['export-grade'] or params['output_directory']!=str(output)
                    or output.resolve(strict=True)!=output or list(output.iterdir())):
                raise ValueError('Managed HDR creative proof only permits its single isolated export')
        elif plan.get('format')=='official-managed-hdr-dolby-1':
            actions={'load_managed_hdr_work':'load-creative',
                     'analyze_managed_hdr_creative':'analyze-dolby','restore_project':'restore-parent'}
            if actions.get(action)!=operation_id:
                raise ValueError('Invalid creative Dolby Vision operation')
            identity=plan['working']['identity']
            target={key:identity[key] for key in ('project_id','timeline_id')}
            if action=='load_managed_hdr_work':
                expected={key:plan['parent'][key] for key in target}
                expected.update({'target_'+key:identity[key] for key in ('project_id','project_name','timeline_id')})
            elif action=='analyze_managed_hdr_creative':
                output=self.directory/'DolbyVision.xml'
                if (_read(self.directory/'load-creative.verified.json')['result']!=target
                        or os.path.lexists(output)):
                    raise ValueError('Dolby Vision requires the loaded creative copy and a fresh XML destination')
                rows=plan['working']['rows']
                expected={**target,'metadata_path':str(output),
                          'cut_ranges':canonical([[row['id'],row['start'],row['end']] for row in rows]).decode()}
            else:
                if _read(self.directory/'load-creative.verified.json')['result']!=target:
                    raise ValueError('Dolby Vision restore must leave the verified creative copy')
                expected={**target,**plan['restore_target']}
            if params!=expected:
                raise ValueError('Dolby Vision operation differs from the bound creative plan')
        elif self.directory.name.startswith('resolve-official-managed-hdr-start-recovery-'):
            from scripts.resolve_hdr_managed_review import _creative_start_inputs, _creative_terminal
            origin=Path(plan['origin'])
            if (origin.parent!=self.directory.parent or origin.resolve(strict=True)!=origin
                    or not origin.name.startswith('resolve-official-managed-hdr-review-')):
                raise ValueError('Managed HDR start recovery requires its original review journal')
            review,_,_,started=_creative_start_inputs(origin,plan['assembly_sha256'])
            expected={key:started[key] for key in ('project_id','timeline_id')} | review['restore_target']
            if (action!='restore_project' or operation_id!='restore-parent' or params!=expected
                    or plan['restore']!=expected or not _creative_terminal(plan['terminal'],started)):
                raise ValueError('Managed HDR start recovery can only restore the verified parent')
        elif plan.get('format') in {'official-hdr-setup-probe-1', 'official-hdr-metadata-probe-1'}:
            metadata_probe = plan['format'] == 'official-hdr-metadata-probe-1'
            managed_profile = plan.get('managed_profile')
            managed = managed_profile is not None
            sample=plan.get('sony_review_window')
            fixture_action='source_fixture_window' if sample else 'source_fixture'
            if managed:
                chart = Path(plan.get('source', {}).get('path', ''))
                prefix = MANAGED_HDR_PROBE_PREFIX if managed_profile=='tagged_rec709' else MANAGED_HDR_SLOG3_PROBE_PREFIX
                if sample:
                    prefix=MANAGED_HDR_SLOG3_SAMPLE_PREFIX
                    expected_sample=sony_review_window(self.workspace,sample['job_directory'],sample['cut_index'])
                    if (managed_profile!='sony_sgamut3cine_slog3' or expected_sample!=sample
                            or str(chart)!=sample['source_path'] or plan['source']['sha256']!=sample['source_sha256']):
                        raise ValueError('Managed HDR real-source sample differs from its inspected cut')
                elif (chart.parent.parent!=self.workspace/'work'
                      or not chart.parent.name.startswith('hdr-meter-calibration-')
                      or chart.name!=MANAGED_HDR_CHART_NAMES.get(managed_profile)):
                    raise ValueError('Managed HDR requires the exact isolated calibration plan')
                if (not metadata_probe or plan.get('render_reference') is not True
                        or managed_profile not in MANAGED_HDR_CHART_NAMES
                        or plan.get('calibration_cst', {}).get('profile', managed_profile) != managed_profile
                        or plan.get('project_name') != prefix + self.binding['job_id']):
                    raise ValueError('Managed HDR requires the exact isolated calibration plan')
            elif sample:
                raise ValueError('Sony source sample requires its managed HDR project')
            configure = 'configure_managed_hdr_probe' if managed else 'configure_hdr_probe'
            allowed = {'project_copy_start': 'create-project', configure: 'configure-hdr',
                       'restore_project': 'restore-parent'}
            if metadata_probe:
                allowed.update({fixture_action:'source-fixture','duplicate':'duplicate','select':'select-copy'})
                if not managed:
                    allowed['analyze_hdr_probe'] = 'analyze-hdr'
                if plan.get('render_reference') is True:
                    allowed['render_hdr_probe'] = 'render-hdr'
                if plan.get('calibration_cst'):
                    allowed['apply_hdr_calibration_cst'] = 'apply-chart-cst'
            if allowed.get(action) != operation_id:
                raise ValueError('HDR setup probe can run only its exact setup and restore operations')
            if action == 'project_copy_start':
                if params['name'] != plan['project_name'] or any(
                        params[key] != plan['parent'][key] for key in ('project_id', 'timeline_id')):
                    raise ValueError('HDR probe creation differs from the recorded parent')
            else:
                prior = _read(self.directory / 'create-project.verified.json')
                if params['project_id'] != prior.get('result', {}).get('id'):
                    raise ValueError('HDR probe targets only its verified isolated project')
                if (not metadata_probe or action in {configure, fixture_action}) and params['timeline_id'] is not None:
                    raise ValueError('HDR setup and fixture require an empty diagnostic project')
                if action=='source_fixture_window' and params['source_start_frame']!=sample['source_start_frame']:
                    raise ValueError('Sony sample source frame must match the inspected window')
                if action == 'restore_project' and any(params[dest] != plan['parent'][source]
                        for dest, source in (('target_project_name', 'project_name'),
                                             ('target_project_id', 'project_id'), ('target_timeline_id', 'timeline_id'))):
                    raise ValueError('HDR probe can restore only its recorded parent')
                if action == 'analyze_hdr_probe':
                    selected = _read(self.directory / 'select-copy.verified.json')['result']['id']
                    prior_item = _read(self.directory / 'source-fixture.verified.json')['result']['item_id']
                    path = self.directory / 'DolbyVision.xml'
                    if (params['timeline_id'] != selected or params['item_id'] == prior_item
                            or params['metadata_path'] != str(path) or os.path.lexists(path)
                            or _read(self.directory / 'configure-hdr.verified.json')['result']['rejected_setting'] is not None):
                        raise ValueError('Dolby analysis requires its accepted duplicate and a fresh scoped XML destination')
                    if plan.get('calibration_cst') and not (self.directory/'apply-chart-cst.verified.json').is_file():
                        raise ValueError('Calibration analysis requires its completed CST application')
                if action == 'apply_hdr_calibration_cst':
                    cst=plan['calibration_cst']
                    selected=_read(self.directory/'select-copy.verified.json')['result']['id']
                    imported=_read(self.directory/'source-fixture.verified.json')['result']
                    path=self.directory/'calibration-cst.drx'
                    override=imported.get('input_override',{})
                    if (managed and (override.get('accepted') is not True
                                     or override.get('after')!=MANAGED_HDR_INPUT_SPACES[MANAGED_HDR_CHART_NAMES[managed_profile]])
                            or params['timeline_id']!=selected or params['item_id']==imported['item_id']
                            or params['media_id']!=imported['media_id'] or params['path']!=str(path)
                            or path.resolve(strict=True)!=path or path.is_symlink() or path.stat().st_size>128*1024
                            or hashlib.sha256(path.read_bytes()).hexdigest()!=cst['sha256']):
                        raise ValueError('Calibration CST differs from its exact isolated duplicate and template')
                if action == 'render_hdr_probe':
                    if managed:
                        timeline_id = _read(self.directory / 'select-copy.verified.json')['result']['id']
                        if _read(self.directory / 'configure-hdr.verified.json')['result']['rejected_setting'] is not None:
                            raise ValueError('Managed HDR calibration settings were rejected')
                        if plan.get('calibration_cst') and not (self.directory/'apply-chart-cst.verified.json').is_file():
                            raise ValueError('Managed HDR calibration requires its completed exposure grade')
                    else:
                        timeline_id = _read(self.directory / 'analyze-hdr.verified.json')['result']['timeline_id']
                    expected_codec = plan.get('reference_codec', 'ProRes422HQ')
                    if (params['timeline_id'] != timeline_id
                            or Path(params['output_directory']) != self.directory / 'hdr-reference'
                            or params['output_name'] != 'pq_reference'
                            or expected_codec not in {'ProRes422HQ', 'ProRes4444XQ'}
                            or params['codec'] != expected_codec):
                        raise ValueError('HDR render requires the exact diagnostic duplicate and isolated reference destination')
        elif plan.get('format') != 'official-capability-probe-1' or action in {
                'configure_hdr_probe', 'configure_managed_hdr_probe', 'analyze_hdr_probe',
                'render_hdr_probe', 'apply_hdr_calibration_cst', 'source_fixture_window',
                'import_managed_hdr_work','configure_managed_hdr_work','apply_managed_hdr_work_grade',
                'load_managed_hdr_work','queue_managed_hdr_review','start_managed_hdr_review',
                'apply_managed_hdr_creative_grade','recover_managed_hdr_parent','analyze_managed_hdr_creative',
                'export_managed_hdr_creative_proof'}:
            raise ValueError('unsupported official execution plan format')
        if action == 'duplicate':
            readback = ('timeline', 'list', {})
        elif action in {'select', 'project_copy_start', 'restore_project','import_managed_hdr_work','load_managed_hdr_work',
                        'recover_managed_hdr_parent'}:
            readback = ('connection', 'identity', {})
        elif action in {'apply_managed_hdr_creative_grade','export_managed_hdr_creative_proof'}:
            readback=('capability','managed_hdr_creative_readback',{
                key:params[key] for key in ('project_id','timeline_id','item_id')})
        elif action in {'configure_managed_hdr_work','apply_managed_hdr_work_grade','analyze_managed_hdr_creative'}:
            readback = ('capability','managed_hdr_work_state',{})
        elif action in {'source_fixture','source_fixture_window'}:
            readback = ('capability', 'snapshot', {})
        elif action in {'render_start', 'render_hdr_probe','queue_managed_hdr_review'}:
            readback = ('capability', 'render_jobs', {
                'project_id': params['project_id'], 'timeline_id': params['timeline_id']})
        elif action=='start_managed_hdr_review':
            readback=('capability','render_status',dict(params))
        elif action == 'configure_hdr_probe':
            readback = ('capability', 'hdr_probe_settings', {})
        elif action == 'configure_managed_hdr_probe':
            readback = ('capability', 'managed_hdr_probe_settings', dict(params))
        elif action in {'analyze_hdr_probe','apply_hdr_calibration_cst'}:
            readback = ('capability', 'snapshot', {})
        else:
            raise ValueError('diagnostic write has no authoritative readback contract')
        _, read_script, read_sha = compile_action(*readback)
        if action == 'project_copy_start':
            backup = Path(params['backup_path'])
            if (backup.suffix != '.drp' or backup.parent != self.directory
                    or os.path.lexists(backup)):
                raise ValueError('project backup must be a new DRP inside exact run directory')
        if action in {'source_fixture','source_fixture_window'}:
            source = Path(params['source_path'])
            if not source.is_absolute() or not source.is_file() or source.resolve() != source:
                raise ValueError('source fixture requires an existing canonical media path')
            binding = _read(self.directory / 'plan.json').get('source', {})
            if binding.get('path') != str(source):
                raise ValueError('source fixture differs from plan binding')
            digest = hashlib.sha256()
            with source.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            if digest.hexdigest() != binding.get('sha256'):
                raise ValueError('source fixture SHA differs from plan')
        if action in {'render_start', 'render_hdr_probe'}:
            output = _directory(params['output_directory'])
            if not output.is_relative_to(self.directory) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', params['output_name']):
                raise ValueError('render output must remain inside exact run directory')
            if any(output.glob(params['output_name'] + '*')):
                raise ValueError('render output already exists')
        intent = {**self.binding, 'operation_id': operation_id, 'tool': tool, 'action': action,
                  'params': params, 'template_sha256': template_sha, 'template_version': 1,
                  'readback': readback, 'readback_sha256': read_sha}
        with host_instance(self.workspace):
            if (_read(self.directory / 'backend-binding.json') != self.binding
                    or adapter_sha256() != self.binding['adapter_sha256']
                    or hashlib.sha256(canonical(_read(self.directory / 'plan.json'))).hexdigest()
                       != self.binding['plan_sha256']):
                raise ValueError('official backend code or binding changed')
            for path in self.directory.glob('*.prepared.json'):
                dispatched = path.with_name(path.name.replace('.prepared.json', '.dispatched.json'))
                if not os.path.lexists(dispatched):
                    raise ValueError('unfinished prepared operation requires explicit reconciliation')
            for path in self.directory.glob('*.dispatched.json'):
                verified = path.with_name(path.name.replace('.dispatched.json', '.verified.json'))
                if not os.path.lexists(verified):
                    raise ValueError('unknown official operation blocks writes; reconcile without replay')
                dispatch, proof = _read(path), _read(verified)
                if (not isinstance(dispatch, dict) or not isinstance(proof, dict)
                        or proof.get('status') != 'verified'
                        or any(proof.get(k) != v for k, v in self.binding.items())
                        or any(proof.get(k) != v for k, v in dispatch.items() if k != 'dispatched_at')):
                    raise ValueError('invalid prior verified operation; cannot dispatch')
                _verify_postcondition(proof['action'], proof['params'], proof['result'], proof['readback_result'])
                if (proof['action'] in {'analyze_hdr_probe','analyze_managed_hdr_creative'}
                        and proof.get('metadata_artifact') != _probe_metadata_artifact(proof['params']['metadata_path'])):
                    raise ValueError('diagnostic Dolby XML changed after native readback')
            prefix = self.directory / operation_id
            _create(prefix.with_suffix('.prepared.json'), intent)
            # No retry is offered even if a crash happens before dispatch. A
            # future reconciler must prove no dispatch before allowing a new ID.
            _create(prefix.with_suffix('.dispatched.json'), {**intent, 'dispatched_at': time.time()})
            try:
                result = await (self.client._fixed_script(script, timeout=60)
                                if action in {'analyze_hdr_probe','analyze_managed_hdr_creative'}
                                else self.client._fixed_script(script))
                actual = await self.client._fixed_script(read_script)
                _create(prefix.with_suffix('.observed.json'), {
                    'status': 'observed_not_accepted', 'result': result, 'readback_result': actual})
                _verify_postcondition(action, params, result, actual)
                # Live project and timeline identity are already checked inside
                # bound templates. Readback evidence must still be persisted.
                receipt = {**intent, 'result': result, 'readback_result': actual,
                           'status': 'verified', 'verified_at': time.time()}
                if action in {'analyze_hdr_probe','analyze_managed_hdr_creative'}:
                    receipt['metadata_artifact'] = _probe_metadata_artifact(params['metadata_path'])
                _create(prefix.with_suffix('.verified.json'), receipt)
                return receipt
            except BaseException:
                # Dispatch record is the authoritative unknown guard, including
                # when disk full prevents writing this advisory record.
                try:
                    _create(prefix.with_suffix('.unknown.json'), {'status': 'unknown',
                        'operation_id': operation_id, 'automatic_retry_allowed': False})
                except OSError:
                    pass
                raise


def official_capability_backend(workspace, directory, *, job_id, plan_sha256):
    return OfficialBackend(workspace, directory, job_id=job_id, plan_sha256=plan_sha256)
