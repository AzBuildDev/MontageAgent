"""Independent evidence for retained acknowledged soundtrack appends.

The original native outcome remains unknown. This module never fabricates a
verified event for it and never grants another import, track or append.
"""
from __future__ import annotations

import copy
import hashlib
import math
import os
from pathlib import Path
import re
import stat

from scripts.resolve_backend import canonical
from scripts.resolve_navigation_verifier import _stable_read
from scripts.resolve_production_backend import MAX_EVENT, _sha
from scripts.resolve_task_backend import OFFICIAL

AUDITED_CLIENT_CODE = '6391b3e84311fe43aefd4bb6aa29e41d9322e13e9960f4a22bed1a1bce93cbf0'
AUDITED_BINARY = 'f1fa87874bd3c8e50aa5b01369cce3dd3d79fe7be7ef9593fbd819f6e9616535'
AUDITED_LATE_APPEND_CODE = '82dae796fced7a8773c873dd067d6135b873da32cb567b1fab48436f0f258b54'
# Signed candidate whose music append restored the Color view after a late SDK reply.
AUDITED_CREATIVE_LATE_APPEND_CODE = '58c5fde6a83b438499b3d741f18bac900d44ed838cdc441d6fc57ec9da24bdc1'
LATE_APPEND_READBACK = 'operation-0006.late-readback.json'
LATE_APPEND_FAILURE = {
    'status':'unknown','automatic_retry_allowed':False,
    'failure':{'kind':'official_protocol_error','diagnostic':{'exception_type':'ValueError',
        'error_sha256':'77888238f445a130d7b93f0d47315315e16e6d64c4a683a7ede5cf7645596b48',
        'reason':'official_script_error','reported_fixed_assertion':None}},
}
MAX_RECOVERY_FILES = 2048  # Includes the complete retained color-recovery ancestry.
# Candidate 80's fixed body is retained only to reconstruct its historical hash.
# Never return or execute the historical script on a recovery route.
APPEND_V1_BODY = '\nimport math\nindex = data["track_index"]\nif (integer(t.GetTrackCount("audio")) != index or any(t.GetItemListInTrack("audio", i) for i in range(1, index + 1))\n        or (t.GetTrackSubType("audio", index) or "").casefold() != "stereo"\n        or t.GetIsTrackEnabled("audio", index) is not True or t.GetIsTrackLocked("audio", index) is not False):\n    raise ValueError("music track is not the exact empty enabled unlocked stereo target")\nclip = media(data["clip_id"])\nproperties = clip.GetClipProperty() or {}\nfps = float(properties.get("FPS") or 0)\nif (properties.get("File Path") != data["path"] or not math.isfinite(fps)\n        or abs(fps - data["expected_fps"]) > 0.001\n        or integer(t.GetEndFrame()) - integer(t.GetStartFrame()) != data["end_frame"]):\n    raise ValueError("music source identity, frame rate or timeline duration changed")\nitems = p.GetMediaPool().AppendToTimeline([{"mediaPoolItem": clip, "startFrame": 0,\n    "endFrame": data["end_frame"], "recordFrame": integer(t.GetStartFrame()),\n    "trackIndex": index, "mediaType": 2}])\nif not items or len(items) != 1:\n    raise ValueError("music append did not return exactly one item")\nrows = t.GetItemListInTrack("audio", index) or []\nitem = items[0]\nif (len(rows) != 1 or rows[0].GetUniqueId() != item.GetUniqueId()\n        or not item.GetMediaPoolItem() or item.GetMediaPoolItem().GetUniqueId() != data["clip_id"]\n        or integer(item.GetStart()) != integer(t.GetStartFrame())\n        or integer(item.GetEnd()) != integer(t.GetEndFrame())):\n    raise ValueError("music append identity or timeline range did not roundtrip")\nvalue = {"success": True, "track_index": index, "timeline_item_id": item.GetUniqueId(),\n         "media_pool_item_id": data["clip_id"]}\n'


def _digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _stereo_track(value, index):
    return (type(value) is dict and set(value) == {'index','sub_type','enabled','locked'}
            and type(value['index']) is int and value['index'] == index
            and value['sub_type'] == 'stereo' and value['enabled'] is True and value['locked'] is False)


def historical_append_template(params, context, preflight):
    """Reconstruct only the audited v1 template hash, never a runnable recovery."""
    from scripts.resolve_production_actions import ACTION, compile_production_action
    spec, script, _ = compile_production_action('timeline', 'music_append_soundtrack', params,
                                                context, preflight=preflight)
    needle = '\n' + spec.body + '\nresult = {"value": value, "context": context()}\n'
    if spec is not ACTION['timeline', 'music_append_soundtrack'] or script.count(needle) != 1:
        raise ValueError('historical append template insertion is ambiguous')
    historical = script.replace(needle, '\n' + APPEND_V1_BODY +
                                '\nresult = {"value": value, "context": context()}\n', 1)
    return hashlib.sha256(historical.encode()).hexdigest()


class Evidence:
    """Bounded canonical files, with identities rechecked after expensive validation."""
    def __init__(self):
        self.anchors = {}; self.stamps = {}; self.directories = {}; self.native_directories = set()

    def directory(self, path, *, native_artifact=False):
        path = Path(path); s = path.lstat()
        if native_artifact:
            parent = path.parent; p = parent.lstat()
            if (path.name != 'SourceClock.fcpxml'
                    or not re.fullmatch(r'native-official-music-reconciliation-proof-[0-9a-f]{32}', parent.name)
                    or parent.resolve(strict=True) != parent or not stat.S_ISDIR(p.st_mode)
                    or p.st_uid != os.getuid() or p.st_mode & 0o077):
                raise ValueError('native XML package requires its private canonical proof directory')
        if (path.resolve(strict=True) != path or not stat.S_ISDIR(s.st_mode)
                or s.st_uid != os.getuid() or not native_artifact and s.st_mode & 0o022):
            raise ValueError('music recovery requires a canonical owned directory')
        stamp = (s.st_dev, s.st_ino, s.st_mode, s.st_uid)
        if str(path) in self.directories and self.directories[str(path)] != stamp:
            raise ValueError('music recovery directory identity changed')
        self.directories[str(path)] = stamp
        if native_artifact: self.native_directories.add(str(path))
        return path

    def pin(self, path, *, json_file=True, limit=MAX_EVENT):
        path = Path(path)
        if path.resolve(strict=True) != path:
            raise ValueError('music recovery evidence is not canonical')
        before = path.lstat()
        stamp = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns,
                           s.st_mode, s.st_uid, s.st_nlink)
        # Resolve's existing DRP exports can be 0666. Preserve their metadata;
        # raw artifacts are pinned by content and identity, not chmod'ed here.
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_nlink != 1 or json_file and before.st_mode & 0o022
                or not 0 < before.st_size <= limit):
            raise ValueError('music recovery evidence is unsafe or unbounded: ' + str(path))
        if json_file:
            value, sha = _stable_read(path, limit)
        else:
            value = None; sha = _sha(path)
        if stamp(path.lstat()) != stamp(before):
            raise ValueError('music recovery input changed while reading')
        name = str(path)
        if name in self.anchors and (self.anchors[name] != sha or self.stamps[name] != stamp(before)):
            raise ValueError('music recovery input changed across reads')
        if len(self.anchors) >= MAX_RECOVERY_FILES and name not in self.anchors:
            raise ValueError('music recovery evidence count exceeds bound')
        self.anchors[name] = sha; self.stamps[name] = stamp(before)
        return value

    def check(self):
        for name, expected in self.anchors.items():
            if _sha(Path(name)) != expected:
                raise ValueError('music recovery bound evidence changed')
        self.check_identities()

    def check_identities(self):
        """A final cheap pass also covers inputs changed during a later hash."""
        for name in list(self.directories):
            self.directory(Path(name), native_artifact=name in self.native_directories)
        for name, expected in self.anchors.items():
            s = Path(name).lstat()
            stamp = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns,
                     s.st_mode, s.st_uid, s.st_nlink)
            if Path(name).resolve(strict=True) != Path(name) or stamp != self.stamps[name]:
                raise ValueError('music recovery bound evidence changed')


def _journal_stamp(directory):
    s = directory.lstat()
    return (s.st_dev,s.st_ino,s.st_mtime_ns,s.st_ctime_ns,s.st_mode,s.st_uid)


def _inventory(directory):
    before = _journal_stamp(directory); names = set()
    with os.scandir(directory) as entries:
        for entry in entries:
            names.add(entry.name)
            if len(names) > 64: raise ValueError('music recovery original journal exceeds bound')
    if _journal_stamp(directory) != before: raise ValueError('music recovery journal changed during inventory')
    return names, before


def inspect_acknowledged_append(prepared, observed, *, track_index, media_id, soundtrack_path, restored_view=False):
    """Check the audited append/view rule; this is not current-native acceptance."""
    from scripts.resolve_capture_backend import frame_timecode
    from scripts.resolve_music_backend import verify_music_append_transition
    if (type(prepared) is not dict or type(observed) is not dict or set(observed) != {'value', 'snapshot'}
            or (prepared.get('tool'), prepared.get('action')) != ('timeline', 'music_append_soundtrack')):
        raise ValueError('music recovery requires a complete acknowledged append observation')
    before = prepared['preflight']; after = observed['snapshot']; ack = observed['value']
    if type(ack) is not dict or set(ack) != {'success', 'track_index', 'timeline_item_id', 'media_pool_item_id'}:
        raise ValueError('music recovery append acknowledgement differs')
    structure = before['structure']; view = before.get('view')
    if (type(view) is not dict or set(view) != {'page', 'timecode'}
            or type(view['page']) is not str or view['page'] not in {'media','cut','edit','fusion','color','fairlight','deliver'}
            or type(view['timecode']) is not str or not 0 < len(view['timecode']) <= 64
            or type(structure.get('end_frame')) is not int or structure['end_frame'] <= structure['start_frame']):
        raise ValueError('music recovery preflight view or ending differs')
    # Resolve parks after the appended item, at the exclusive timeline end.
    end_view = {'page': 'edit', 'timecode': frame_timecode(structure['end_frame'],
        before['inspection']['timeline_frame_rate'], drop=';' in structure['start_timecode'])}
    if restored_view:
        if canonical(after.get('view'))!=canonical(view):
            raise ValueError('ordinary acknowledged append did not restore its exact view')
    elif after.get('view') != end_view or after['view'] == view:
        raise ValueError('music recovery is limited to the acknowledged append view drift')
    comparable = copy.deepcopy(after); comparable['view'] = copy.deepcopy(view)
    proof = verify_music_append_transition(before, comparable, ack, track_index=track_index,
                                           media_id=media_id, soundtrack_path=soundtrack_path)
    if ack['success'] is not True or type(ack['track_index']) is not int:
        raise ValueError('music recovery append acknowledgement types differ')
    if type(comparable['structure']['item_count']) is not int:
        raise ValueError('music recovery append item count type differs')
    comparable['structure']['tracks']['audio']['tracks'][-1].update(items=[],item_count=0)
    comparable['structure']['item_count'] = before['structure']['item_count']
    if canonical(comparable) != canonical(before):
        raise ValueError('music recovery append changed unrelated state or scalar types')
    return {'structural_proof': proof, 'observed_snapshot': copy.deepcopy(after),
            'original_view': copy.deepcopy(view), 'observed_view': copy.deepcopy(after['view']),
            'original_outcome': 'unknown', 'original_retry_allowed': False,
            'current_native_verified': False, 'authority_retirement_allowed': False}


def observation_from_late_append(prepared, dispatched_sha, readback):
    """Derive observed item identity from two current snapshots, without an SDK ACK."""
    if (type(readback) is not dict or set(readback) != {'format','dispatched_sha256','reads'}
            or readback['format'] != 'montage-late-music-append-readback-1'
            or readback['dispatched_sha256'] != dispatched_sha
            or type(readback['reads']) is not list or len(readback['reads']) != 2
            or canonical(readback['reads'][0]) != canonical(readback['reads'][1])):
        raise ValueError('late music append snapshots disagree or do not bind the dispatch')
    first = readback['reads'][0]
    context = prepared['expected_context']
    params = prepared['params']
    if set(first) != {'context','value'} or first['context'] != context or first['value']['context'] != context:
        raise ValueError('late music append snapshot differs from the bound timeline')
    actual = first['value']
    tracks = actual['structure']['tracks']['audio']['tracks']
    matches = [row for row in tracks if row.get('track_index') == params['track_index']]
    if len(matches) != 1 or len(matches[0]['items']) != 1:
        raise ValueError('late music append does not have exactly one bound item')
    item = matches[0]['items'][0]
    return {'snapshot':actual,'value':{'success':True,'track_index':params['track_index'],
            'timeline_item_id':item['timeline_item_id'],'media_pool_item_id':item['media_pool_item_id']}}


def music_clock_inputs(prefix, readback, picture_media):
    """Bind the one observed WAV and fresh sample-time readback to XML inputs."""
    from fractions import Fraction
    from scripts.openmontage_source_clock import pcm_sample_clock
    from scripts.resolve_music_backend import verify_music_source_times
    snapshot = prefix['observed_snapshot']; inputs = prefix['input_binding']
    identifier = prefix['structural_proof']['timeline_item_id']; media_id = prefix['media_pool_item_id']
    index = prefix['track_index']; path = Path(inputs['soundtrack_path'])
    if (type(readback) is not dict or set(readback) != {'snapshots','track','source_times'}
            or canonical(readback['snapshots']) != canonical([snapshot,snapshot])
            or not _stereo_track(readback['track'], index)):
        raise ValueError('music clock requires two unchanged current snapshots and an exact stereo track')
    verify_music_source_times(prefix['structural_proof'], readback['source_times'], media_id=media_id,
                              technical_probe=inputs['audio_probe'])
    pcm = pcm_sample_clock(path)
    if (pcm['file_sha256'] != inputs['soundtrack_sha256'] or pcm['sample_width'] != 3
            or abs(Fraction(str(readback['source_times']['source_end_seconds'])) - Fraction(pcm['duration']))
               >= Fraction(1,2*pcm['sample_rate'])):
        raise ValueError('music clock source endpoint or PCM bytes differ from the prepared soundtrack')
    media_rows = [row for row in snapshot['inventory']['clips'] if row.get('id') == media_id
                  and row.get('file_path') == str(path)]
    structure = copy.deepcopy(snapshot['structure'])
    audio_items = [row for track in structure['tracks']['audio']['tracks'] for row in track['items']]
    if (len(media_rows) != 1 or str(path) in picture_media or len(audio_items) != 1
            or audio_items[0].get('timeline_item_id') != identifier
            or audio_items[0].get('media_pool_item_id') != media_id
            or audio_items[0].get('track_index') != index or audio_items[0].get('file_path') != str(path)):
        raise ValueError('music clock has extra or unbound audio media or timeline items')
    audio_items[0]['file_exists'] = True
    audio_clock = {**pcm,'file_path':str(path),'media_pool_item_id':media_id,'timeline_item_id':identifier,
                   'native_source_start_seconds':readback['source_times']['source_start_seconds'],
                   'native_source_end_seconds':readback['source_times']['source_end_seconds']}
    return structure, {**picture_media,str(path):copy.deepcopy(media_rows[0])}, {identifier:audio_clock}


def verify_unknown_music_prefix(workspace, plan_path, digest, *, candidate=None, authority_directory=None, _lease=None):
    from scripts.resolve_music_backend import _check_soundtrack_lease
    from scripts.resolve_color_file_read import retained_music_read
    job=Path(plan_path).parent
    receipt=job/'resolve-receipt.json'
    ordinary=False
    if receipt.is_file():
        value=_stable_read(receipt)[0];variant=value.get('source_color_variant')
        ordinary=isinstance(variant,dict) and bool(variant) and 'publication_kind' not in variant
    if _lease is None and ordinary:
        with retained_music_read(Path(workspace),job,digest,authority_directory) as token:
            return verify_unknown_music_prefix(workspace,plan_path,digest,candidate=candidate,
                authority_directory=authority_directory,_lease=token)
    if _lease is not None:_check_soundtrack_lease(_lease,Path(workspace),job,digest)
    result=_verify_unknown_music_prefix(workspace,plan_path,digest,candidate=candidate,
        authority_directory=authority_directory,_lease=_lease)
    if _lease is not None:_check_soundtrack_lease(_lease,Path(workspace),job,digest)
    return result


def _verify_unknown_music_prefix(workspace, plan_path, digest, *, candidate=None, authority_directory=None, _lease=None):
    """Independently rederive the retained five operations and acknowledged sixth.

    All checks are file-only. Even success cannot retire a marker or publish an
    application without new current grade, clock, track and sample-time proof.
    """
    from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
    from scripts.resolve_music_backend import (bind_official_soundtrack_inputs, verify_music_backup,
        verify_music_import_transition, verify_music_track_transition)
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_color_checkpoint import verify_color_checkpoint
    from scripts.openmontage_source_clock import verify_source_clock
    workspace, plan_path = Path(workspace), Path(plan_path)
    if (workspace.resolve(strict=True) != workspace or plan_path.resolve(strict=True) != plan_path
            or plan_path.parent.parent != workspace / 'work'):
        raise ValueError('music recovery requires its canonical task')
    evidence = Evidence(); evidence.directory(workspace); job = evidence.directory(plan_path.parent)
    claim_path = job / 'music-native-attempt.json'; claim = evidence.pin(claim_path)
    if (set(claim) != {'format','job_id','plan_sha256','journal_directory','output_directory','input_binding_sha256',
                       'automatic_retry_allowed','audio_review','final_film'}
            or claim.get('format') != 'montage-official-music-attempt-1'
            or claim.get('job_id') != job.name or claim.get('plan_sha256') != digest
            or claim.get('automatic_retry_allowed') is not False
            or claim.get('audio_review') != 'audio_not_reviewed' or claim.get('final_film') is not False):
        raise ValueError('music recovery exclusive claim identity differs')
    journal = Path(claim.get('journal_directory', '')); output = Path(claim.get('output_directory', ''))
    if (journal.parent != job or not re.fullmatch(r'native-official-recovered-music-[0-9a-f]{32}', journal.name)
            or output.parent != job or not re.fullmatch(r'music-apply-[0-9a-f]{32}', output.name)):
        raise ValueError('music recovery journal or output differs from the exact claim')
    evidence.directory(journal); evidence.directory(output)
    backend = RecoveredGradeCheckpointBackend(workspace, str(plan_path), digest, **({} if _lease is None else {'_lease':_lease})); backend._bind_environment()
    from scripts.resolve_pending_quarantine import _checked_sources, _file_stamp
    source_stamps = _checked_sources(backend)
    for path, sha in backend.anchors.items():
        # DRX, DRP and source metadata are already bounded by the recovered basis.
        evidence.pin(Path(path), json_file=False, limit=128 * 1024 * 1024)
        if evidence.anchors[path] != sha: raise ValueError('music recovery basis anchor differs')
    inputs = bind_official_soundtrack_inputs(workspace, str(plan_path), digest,
        str(evidence.pin(job / 'music-current.json')['receipt_path']),
        **({'_inspection_claim': claim} if candidate is None else {'verification': {'claim': claim, 'candidate': candidate}}),
        **({} if _lease is None else {'_lease':_lease}))
    if claim.get('input_binding_sha256') != _digest(inputs):
        raise ValueError('music recovery claim does not bind the freshly verified inputs')
    for path, sha in inputs['anchors'].items():
        evidence.pin(Path(path), json_file=False, limit=128 * 1024 * 1024)
        if evidence.anchors[path] != sha: raise ValueError('music recovery soundtrack or picture input differs')
    binding = evidence.pin(journal / 'binding.json')
    from scripts.resolve_internal_transport import client_code_sha256
    normal=getattr(backend,'color_binding',{}).get('format')=='montage-completed-color-child-binding-1'
    accepted_normal={client_code_sha256(),'f3e5a41f5bc936607ef359593707bc52e6818b657b37d8fe6b66a8785a58042e',
                     AUDITED_CREATIVE_LATE_APPEND_CODE}
    late_append=(binding.get('client_code_sha256') == AUDITED_LATE_APPEND_CODE if not normal
                 else os.path.lexists(journal / LATE_APPEND_READBACK))
    code=binding.get('client_code_sha256') if normal or late_append else AUDITED_CLIENT_CODE
    if normal and code not in accepted_normal:raise ValueError('ordinary music runtime is unaudited')
    if binding != {'format':'montage-official-timeline-1','job_id':job.name,'plan_path':str(plan_path),
        'plan_sha256':digest,'purpose':'apply_recovered_music','backend':OFFICIAL,'resolve_version':'21.1',
        'client_code_sha256':code,'official_binary_sha256':AUDITED_BINARY,
        'assembly_evidence_sha256':_digest(backend.anchors),'source_bindings_sha256':_digest(backend.sources)}:
        raise ValueError('music recovery original runtime or task binding is unaudited')
    clocks = list(journal.glob('source-clock-proof-*.json'))
    if len(clocks) != 1: raise ValueError('music recovery requires one complete original source-clock proof')
    allowed = {'binding.json','CurrentGradeReadback.drp','checkpoint-proof.json','music-track-before.json',
               'unknown-client-close.json',clocks[0].name}
    for number in range(1, 7):
        suffixes = ('prepared','dispatched','observed','verified','authority') if number < 6 else (
            'prepared','dispatched','late-readback' if late_append else 'observed','unknown')
        allowed.update(f'operation-{number:04d}.{suffix}.json' for suffix in suffixes)
    initial_inventory = _inventory(journal)
    if initial_inventory[0] != allowed:
        raise ValueError('music recovery original journal has missing or extra work')
    keys = [('project_manager','export_recovery_project'), ('timeline','export'),
            ('project_manager','export_recovery_project'), ('media_pool','safe_import_media'),
            ('timeline','music_add_stereo_track'), ('timeline','music_append_soundtrack')]
    records = {}; previous = None
    for number, key in enumerate(keys, 1):
        prefix = f'operation-{number:04d}'
        prepared = evidence.pin(journal / (prefix + '.prepared.json'))
        dispatched = evidence.pin(journal / (prefix + '.dispatched.json'))
        if late_append and number == 6:
            readback = evidence.pin(journal/LATE_APPEND_READBACK)
            observed = observation_from_late_append(prepared,evidence.anchors[str(journal/(prefix+'.dispatched.json'))],readback)
        else:
            observed = evidence.pin(journal / (prefix + '.observed.json'))
        timestamp = dispatched.get('dispatched_at')
        if (set(prepared) != set(binding) | {'operation_id','tool','action','params','expected_context',
                                           'template_sha256','preflight','source_clock_gate'}
                or any(prepared.get(k) != v for k, v in binding.items())
                or prepared.get('source_clock_gate') != backend.plan.get('source_clock_validation')
                or prepared.get('operation_id') != prefix or prepared.get('expected_context') != backend.expected_context
                or (prepared.get('tool'), prepared.get('action')) != key
                or set(dispatched) != set(prepared) | {'dispatched_at'}
                or {k:v for k,v in dispatched.items() if k != 'dispatched_at'} != prepared
                or type(timestamp) not in (int,float) or not math.isfinite(timestamp) or timestamp <= 0
                or type(observed) is not dict or set(observed) != {'value','snapshot'}
                or previous is not None and canonical(prepared.get('preflight')) != canonical(previous)):
            raise ValueError('music recovery native chain is incomplete or inconsistent')
        if number == 1:
            backend._assert_live(prepared['preflight'])
            if canonical({k:v for k,v in prepared['preflight'].items() if k != 'view'}) != canonical(
                    {k:v for k,v in backend.baseline.items() if k != 'view'}):
                raise ValueError('music recovery initial snapshot scalar types differ from the sealed basis')
        if number < 6:
            done = evidence.pin(journal / (prefix + '.verified.json'))
            authority = evidence.pin(journal / (prefix + '.authority.json'))
            if (any(done.get(k) != v for k,v in prepared.items()) or done.get('status') != 'verified'
                    or canonical(done.get('value')) != canonical(observed['value'])
                    or canonical(done.get('readback')) != canonical(observed['snapshot'])
                    or type(done.get('verified_at')) not in (int,float) or not math.isfinite(done['verified_at'])
                    or done['verified_at'] < timestamp
                    or authority != {'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':job.name,
                        'plan_sha256':digest,'operation_id':prefix,'journal_directory':str(journal),
                        'expected_context':backend.expected_context}):
                raise ValueError('music recovery verified prefix or authority differs')
        else:
            done = None
            if evidence.pin(journal / (prefix + '.unknown.json')) != (LATE_APPEND_FAILURE if late_append else {
                    'status':'unknown','failure':{'kind':'local_or_transport_failure'},'automatic_retry_allowed':False}):
                raise ValueError('music recovery unknown append failure differs')
        params = prepared['params']
        if number == 6 and not (normal or late_append):
            template = historical_append_template(params, backend.expected_context, prepared['preflight'])
        else:
            _, _, template = compile_production_action(*key, params, backend.expected_context, preflight=prepared['preflight'])
        if template != prepared.get('template_sha256'):
            raise ValueError('music recovery historical fixed template differs')
        records[number] = (prepared, observed, done); previous = observed['snapshot']
    first, _, first_done = records[1]; clock_intent, _, clock_done = records[2]
    backup_intent, backup_seen, backup_done = records[3]
    imported_intent, imported_seen, _ = records[4]; track_intent, track_seen, _ = records[5]
    append_intent, append_seen, _ = records[6]
    exact = {1:{'name':backend.receipt['project']['name'],'path':str(journal/'CurrentGradeReadback.drp'),
                'expected_project_id':backend.owned_project_id},
             3:{'name':backend.receipt['project']['name'],'path':str(output/'BeforeSoundtrack.drp'),
                'expected_project_id':backend.owned_project_id},
             4:{'paths':[inputs['soundtrack_path']]},
             5:{'expected_count':track_intent['preflight']['structure']['tracks']['audio']['track_count']}}
    for number, params in exact.items():
        if records[number][0]['params'] != params: raise ValueError('music recovery action target differs')
    for number in (1,2,3):
        artifact = records[number][2].get('artifact', {}); path = Path(artifact.get('path',''))
        if number in (1,3):
            target = Path(exact[number]['path'])
            if path != target: raise ValueError('music recovery export target differs')
        elif (path.parent.parent != job / 'live-source-clock-evidence' or path.name != 'Info.fcpxml'
                or not re.fullmatch(r'native-source-clock-[0-9a-f]{32}\.fcpxml',path.parent.name)
                or clock_intent['params'] != {'path':str(path.parent),'format':'fcpxml'}):
            raise ValueError('music recovery source clock artifact is outside its bound export')
        evidence.pin(path, json_file=False, limit=128*1024*1024 if number != 2 else 8*1024*1024)
        if evidence.anchors[str(path)] != artifact.get('sha256'):
            raise ValueError('music recovery exported artifact bytes differ')
    saved_grade = evidence.pin(journal / 'checkpoint-proof.json')
    fresh_grade = verify_color_checkpoint(workspace,
        checkpoint={'path':first_done['artifact']['path'],'sha256':first_done['artifact']['sha256']}, **backend.grade_inputs)
    without_stamps = lambda p: {k:v for k,v in p.items() if k != 'input_stamps'}
    if (fresh_grade.get('all_grade_bodies_match') is not True
            or without_stamps(fresh_grade) != without_stamps(saved_grade)
            or evidence.anchors[str(journal/'checkpoint-proof.json')] != first_done['artifact'].get('grade_proof_sha256')
            or first['preflight'] != records[1][1]['snapshot']):
        raise ValueError('music recovery original grade proof differs')
    if canonical(records[1][1]['value']) != canonical({'success':True,'project_id':backend.owned_project_id,'with_stills_and_luts':True}):
        raise ValueError('music recovery original grade export acknowledgement differs')
    clock = evidence.pin(clocks[0]); xml = Path(clock_done['artifact']['path']); initial = first['preflight']
    rows = initial['structure']['tracks']['video']['tracks'][0]['items']
    native = [{'timeline_item_id':v['timeline_item_id'],'source_start':v['source_start'],
               'source_end':v['native_source_end'],'right_offset':v['right_offset']} for v in rows]
    ranges = verify_source_clock(xml, backend.receipt['shots'], backend.media, initial['structure'],
                                 float(initial['inspection']['timeline_frame_rate']), native)
    if (clock.get('format') != 'montage-recovered-source-clock-1' or clock.get('job_id') != job.name
            or clock.get('plan_sha256') != digest or clock.get('timeline_id') != backend.work_id
            or clock.get('picture_approved') is not False or clock.get('ranges') != ranges
            or clock.get('grade_checkpoint_sha256') != first_done['artifact']['sha256']
            or clock.get('clock',{}).get('xml_path') != str(xml)
            or clock['clock'].get('xml_sha256') != clock_done['artifact']['sha256']
            or records[2][0]['preflight'] != records[2][1]['snapshot']):
        raise ValueError('music recovery original source clock differs')
    if canonical(records[2][1]['value']) != canonical({'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'}):
        raise ValueError('music recovery original clock export acknowledgement differs')
    backup = verify_music_backup(job, output/'BeforeSoundtrack.drp', backend.owned_project_id,
        backup_intent['preflight'], backup_seen['snapshot'], backup_seen['value'])
    if backup['sha256'] != backup_done['artifact']['sha256']:
        raise ValueError('music recovery pre-append backup differs')
    for number in (1,2,3):
        if canonical(records[number][0]['preflight']) != canonical(records[number][1]['snapshot']):
            raise ValueError('music recovery export changed unrelated state or scalar types')
    if canonical(backup_seen['value']) != canonical({'success':True,'project_id':backend.owned_project_id,'with_stills_and_luts':True}):
        raise ValueError('music recovery backup acknowledgement differs')
    imported = verify_music_import_transition(imported_intent['preflight'], imported_seen['snapshot'],
        imported_seen['value'], soundtrack_path=inputs['soundtrack_path'], expected_fps=inputs['timeline_fps'])
    track = verify_music_track_transition(track_intent['preflight'], track_seen['snapshot'], track_seen['value'])
    if canonical(imported_seen['value']) != canonical({'success':True,'count':1,'clips':[{
            'id':imported['media_pool_item_id'],'name':next(v['name'] for v in imported_seen['snapshot']['inventory']['clips']
                if v['id'] == imported['media_pool_item_id']),'file_path':inputs['soundtrack_path']}]}):
        raise ValueError('music recovery import acknowledgement differs')
    stripped = copy.deepcopy(imported_seen['snapshot'])
    stripped['inventory']['clips'] = [v for v in stripped['inventory']['clips'] if v['id'] != imported['media_pool_item_id']]
    stripped['source_color']['media_properties'].pop(imported['media_pool_item_id'])
    if canonical(stripped) != canonical(imported_intent['preflight']):
        raise ValueError('music recovery import changed unrelated state or scalar types')
    if canonical(track_seen['value']) != canonical({'success':True,'track_index':track['track_index'],'sub_type':'stereo'}):
        raise ValueError('music recovery track acknowledgement differs')
    stripped = copy.deepcopy(track_seen['snapshot']); audio = stripped['structure']['tracks']['audio']
    if (type(audio['track_count']) is not int or canonical(audio['tracks'][-1]) != canonical(
            {'track_index':track['track_index'],'item_count':0,'items':[]})):
        raise ValueError('music recovery new empty track scalar types differ')
    audio['tracks'].pop(); audio['track_count'] -= 1
    if canonical(stripped) != canonical(track_intent['preflight']):
        raise ValueError('music recovery track changed unrelated state or scalar types')
    expected_append = {'clip_id':imported['media_pool_item_id'],'path':inputs['soundtrack_path'],
        'track_index':track['track_index'],'end_frame':inputs['timeline_rate']['frames'],'expected_fps':inputs['timeline_fps']}
    if append_intent['params'] != expected_append:
        raise ValueError('music recovery append is outside the prepared soundtrack')
    diagnosed = inspect_acknowledged_append(append_intent, append_seen, track_index=track['track_index'],
        media_id=imported['media_pool_item_id'], soundtrack_path=inputs['soundtrack_path'], restored_view=normal or late_append)
    read = evidence.pin(journal/'music-track-before.json')
    _, _, track_template = compile_production_action('timeline','music_track_state',{'index':track['track_index']},backend.expected_context)
    if (read.get('format') != 'montage-official-music-track-read-1' or read.get('phase') != 'track_readback'
            or read.get('job_id') != job.name or read.get('plan_sha256') != digest
            or read.get('expected_context') != backend.expected_context or read.get('music_claim_sha256') != evidence.anchors[str(claim_path)]
            or type(read.get('native_operations')) is not int or read['native_operations'] != 5
            or (read.get('tool'),read.get('action'),read.get('params'),read.get('template_sha256')) !=
               ('timeline','music_track_state',{'index':track['track_index']},track_template)
            or not _stereo_track(read.get('value'), track['track_index'])
            or read.get('snapshot_sha256') != _digest(track_seen['snapshot'])):
        raise ValueError('music recovery original stereo readback differs')
    closed = evidence.pin(journal/'unknown-client-close.json')
    client = closed.get('client')
    if (set(closed) != {'format','job_id','plan_sha256','journal_directory','operation_outcome',
                       'automatic_retry_allowed','active_authority_sha256','session_authority_sha256','client'}
            or closed.get('format') != 'montage-official-unknown-client-close-1' or closed.get('job_id') != job.name
            or closed.get('plan_sha256') != digest or closed.get('journal_directory') != str(journal)
            or closed.get('operation_outcome') != 'unknown' or closed.get('automatic_retry_allowed') is not False
            or any(not re.fullmatch('[0-9a-f]{64}', str(closed.get(k,'')))
                   for k in ('active_authority_sha256','session_authority_sha256'))
            or type(client) is not dict or set(client) != {'all_children_exit_verified','client_close_completed',
                'parent_exit_observed','process_group_cleanup_attempted','resolve_side_quiescence_verified'}
            or any(type(v) is not bool for v in client.values())
            or client['client_close_completed'] is not True or client['parent_exit_observed'] is not True):
        raise ValueError('music recovery original client closure evidence differs')
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
    if authority_directory is None:
        active_path = workspace/'work'/ACTIVE_NATIVE_WRITE; session_path = workspace/'work'/OFFICIAL_NATIVE_SESSION
    else:
        archive = Path(authority_directory)
        if (archive.name != 'authority' or archive.parent.parent != job
                or not re.fullmatch(r'native-official-music-reconciliation-[0-9a-f]{32}',archive.parent.name)):
            raise ValueError('music recovery authority archive is outside its exact task')
        evidence.directory(archive.parent); evidence.directory(archive)
        active_path = archive/'original-active-authority.json'; session_path = archive/'original-session-authority.json'
    active = evidence.pin(active_path); session = evidence.pin(session_path)
    if (evidence.anchors[str(active_path)] != closed['active_authority_sha256']
            or evidence.anchors[str(session_path)] != closed['session_authority_sha256']
            or active != {'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':job.name,
                'plan_sha256':digest,'operation_id':'operation-0006','journal_directory':str(journal),
                'expected_context':backend.expected_context}
            or set(session) != {'format','job_id','plan_sha256','journal_directory','owner_pid'}
            or session.get('format') != 'montage-official-native-session-1' or session.get('job_id') != job.name
            or session.get('plan_sha256') != digest or session.get('journal_directory') != str(journal)
            or type(session.get('owner_pid')) is not int or session['owner_pid'] <= 0):
        raise ValueError('music recovery original active or session authority differs')
    backend._check_anchors(); evidence.check()
    if _inventory(journal) != initial_inventory:
        raise ValueError('music recovery original journal changed during verification')
    evidence.check_identities()
    if _journal_stamp(journal) != initial_inventory[1]:
        raise ValueError('music recovery original journal changed after final identity checks')
    if any(_file_stamp(Path(p)) != stamp for p,stamp in source_stamps.items()):
        raise ValueError('music recovery source identity changed during prefix verification')
    return {**diagnosed,'format':'montage-unknown-music-prefix-1','job_id':job.name,'plan_sha256':digest,
        'journal_directory':str(journal),'input_binding':inputs,'claim':claim,'claim_sha256':evidence.anchors[str(claim_path)],
        'initial_snapshot':initial,'context':backend.expected_context,'media_pool_item_id':imported['media_pool_item_id'],
        'track_index':track['track_index'],'backup':backup,'anchors':dict(evidence.anchors),
        'active_authority_sha256':closed['active_authority_sha256'],
        'session_authority_sha256':closed['session_authority_sha256'],
        'original_session':session, 'authority_paths':{'active':str(active_path),'session':str(session_path)},
        'journal_inventory':sorted(initial_inventory[0]), 'journal_stamp':list(initial_inventory[1]),
        'source_bindings':dict(backend.sources), 'picture_media':copy.deepcopy(backend.media),
        'runtime_source_stamps':{p:list(stamp) for p,stamp in source_stamps.items()},
        'receipt':copy.deepcopy(backend.receipt),
        'grade_inputs':copy.deepcopy(backend.grade_inputs),'registered_timeline_ids':dict(backend.registered_timeline_ids)}
