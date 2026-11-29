"""Offline, lossless grade-body proof for an owned recovery checkpoint.

Inputs must come from independently verified native operations. This verifier
checks their bytes and contexts; it never authorizes native writes or publishes
a recovered task, and never treats the original failed operation as successful.
"""
from __future__ import annotations

import hashlib
import copy
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import zipfile

from scripts.openmontage_effects import _parse_sequence
from scripts.resolve_official_mcp import decode_json
from scripts.source_color_registry import _read_regular

SHA = re.compile(r'[0-9a-f]{64}')
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
CLIPS = './VideoTrackVec/Element/Sm2TiTrack/Items/Element/Sm2TiVideoClip'
GALLERY_DRX_LIMIT = 256 * 1024


def _need(ok, message):
    if not ok:
        raise ValueError('color checkpoint: ' + message)


class _Inputs:
    def __init__(self, workspace):
        self.root = Path(workspace)
        _need(self.root.is_absolute() and self.root.resolve(strict=True) == self.root,
              'workspace is not canonical')
        self.hashes = {}
        self.stamps = {}

    @staticmethod
    def stamp(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                info.st_mode, info.st_nlink, info.st_uid)

    def read(self, path, digest, limit):
        path = Path(path)
        _need(path.is_absolute() and path.is_relative_to(self.root)
              and path.resolve(strict=True) == path and isinstance(digest, str)
              and SHA.fullmatch(digest), 'input is outside its bound workspace')
        info = path.stat()
        # Resolve exports native artifacts as 0666 on this installation. Do
        # not chmod retained evidence: exact digest plus identity/stamp checks
        # reject changes, including permission/link/ownership changes in flight.
        _need(info.st_nlink == 1 and info.st_uid == os.getuid(),
              'input must be owned and unshared')
        raw = _read_regular(path, limit)
        stamp = self.stamp(info)
        _need(stamp == self.stamp(path.stat())
              and (str(path) not in self.stamps or self.stamps[str(path)] == stamp),
              'input file identity changed during verification')
        _need(hashlib.sha256(raw).hexdigest() == digest, 'input checksum changed')
        _need(str(path) not in self.hashes or self.hashes[str(path)] == digest, 'input rebound')
        self.hashes[str(path)] = digest
        self.stamps[str(path)] = stamp
        return raw

    def finish(self):
        for name, digest in list(self.hashes.items()):
            self.read(name, digest, 32 * 1024 * 1024)


def _xml(raw):
    _need(b'\x00' not in raw and b'<!DOCTYPE' not in raw.upper() and b'<!ENTITY' not in raw.upper(),
          'XML declarations are unsupported')
    return _parse_sequence(raw)


def _one(parent, tag):
    found = parent.findall(tag)
    _need(len(found) == 1, 'ambiguous XML field: ' + tag)
    return found[0]


def _text(parent, tag):
    field = _one(parent, tag)
    _need(not field.attrib and len(field) == 0 and field.text is not None,
          'unsupported XML scalar: ' + tag)
    return field.text


def _version_metadata(version, *, gallery=False):
    _need(version.tag == 'ListMgt::LmVersion' and set(version.attrib) == {'DbId'}
          and UUID.fullmatch(version.attrib['DbId']), 'unsupported version metadata identity')
    _need(version.text is None or version.text.isspace(), 'mixed version content')
    name = _one(version, 'Name')
    _need(not name.attrib and len(name) == 0 and (not gallery or name.text in (None, '')),
          'unsupported Gallery version name')
    names = [c.tag for c in version]
    _need(len(names) == len(set(names)), 'ambiguous version metadata field')
    result = []
    for child in version:
        _need(len(child) == 0 and (child.tail is None or child.tail.isspace()),
              'unsupported nested version metadata')
        result.append([child.tag, sorted(child.attrib.items()),
                       'bound-version-name' if child.tag == 'Name' else
                       'verified-native-body' if child.tag == 'Body' else child.text])
    return result


def _container_sequence(root):
    tracks = _one(root, 'VideoTrackVec')
    _need(len(tracks) == 1 and tracks[0].tag == 'Element' and len(tracks[0]) == 1
          and tracks[0][0].tag == 'Sm2TiTrack', 'checkpoint requires one owned video track')
    return _text(tracks[0][0], 'Sequence')


def _archive(inputs, path, digest, project_id):
    raw = inputs.read(path, digest, 32 * 1024 * 1024)
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        members = z.infolist()
        _need(1 <= len(members) <= 256 and len({m.filename for m in members}) == len(members),
              'duplicate or unbounded ZIP members')
        stills = {m.filename: m for m in members if re.fullmatch(r'stills/[0-9a-f-]{36}\.jpg', m.filename)}
        _need(all(not m.is_dir() and (m.filename.endswith('.xml') or m.filename in stills) for m in members)
              and sum(m.file_size for m in members) <= 64 * 1024 * 1024,
              'unsupported checkpoint members')
        _need(z.testzip() is None, 'checkpoint CRC mismatch')
        trees = {m.filename: _xml(z.read(m)) for m in members if m.filename not in stills}
        # Resolve can retain a temporary Gallery still in the exported
        # archive even after its removal is verified in the live album.
        if stills:
            gallery = trees.get('Gallery.xml')
            _need(gallery is not None and gallery.tag == 'Gallery::GyGallery', 'missing Gallery still index')
            index = z.read('Gallery.xml')
            for name, member in stills.items():
                identity = Path(name).stem
                still = trees.get(name[:-4]+'.xml')
                _need(UUID.fullmatch(identity) and identity.encode('ascii') in index and still is not None
                      and still.tag == 'Gallery::GyStill' and still.attrib.get('DbId') == identity
                      and 4 <= member.file_size <= 16 * 1024 * 1024, 'unbound checkpoint Gallery still')
                jpg = z.read(member)
                _need(jpg.startswith(b'\xff\xd8') and jpg.endswith(b'\xff\xd9'), 'invalid checkpoint Gallery JPEG')
    project = trees.get('project.xml')
    _need(project is not None and project.tag == 'SM_Project'
          and project.attrib.get('DbId') == project_id, 'project identity differs')
    _need('MediaPool/Master/MpFolder.xml' in trees, 'missing native timeline inventory')
    inventory = {}; used_sequences = set(); used_members = set()
    for timeline in trees['MediaPool/Master/MpFolder.xml'].iter('Sm2Timeline'):
        seq = _one(_one(timeline, 'Sequence'), 'Sm2Sequence')
        _need(seq is not None and UUID.fullmatch(seq.attrib.get('DbId', '')), 'invalid sequence identity')
        _need(seq.attrib['DbId'] not in used_sequences, 'sequence identity reused by timelines')
        used_sequences.add(seq.attrib['DbId'])
        matches = [(n, t) for n, t in trees.items() if n.startswith('SeqContainer/')
                   and _container_sequence(t) == seq.attrib['DbId']]
        tid = timeline.attrib.get('DbId', '')
        _need(UUID.fullmatch(tid) and tid not in inventory and len(matches) == 1,
              'ambiguous timeline sequence')
        member, container = matches[0]
        _need(member not in used_members, 'sequence container reused by timelines')
        used_members.add(member)
        clips = container.findall(CLIPS)
        _need(len(clips) == len(container.findall('./VideoTrackVec/Element/Sm2TiTrack/Items/Element')),
              'unknown video item in checkpoint')
        inventory[tid] = {'name': _text(timeline, 'Name'), 'timeline': timeline,
                          'sequence': container, 'clips': clips}
    handles = project.find('TimelineHandleVec')
    _need(handles is not None and [r.text for r in handles] == list(inventory),
          'project timeline handles differ from inventory')
    _need({n for n in trees if n.startswith('SeqContainer/')} == used_members,
          'unbound sequence container')
    return inventory


def _preserved(e):
    attrs = dict(e.attrib)
    if e.tag == 'BtThumnail':
        _need(set(attrs) == {'DbId'} and UUID.fullmatch(attrs['DbId']), 'unknown thumbnail identity format')
        attrs['DbId'] = 'bound-thumbnail-object-id'
    return [e.tag, sorted(attrs.items()), e.text, e.tail,
            [_preserved(c) for c in e]]


def _table(wrapper):
    _need(wrapper.tag == 'pLmVerTable' and not wrapper.attrib and len(wrapper) == 1,
          'ambiguous local version table')
    table = wrapper[0]
    _need(table.tag == 'ListMgt::LmVersionTable' and set(table.attrib) == {'DbId'}
          and UUID.fullmatch(table.attrib['DbId']),
          'missing local versions')
    tags = [c.tag for c in table]
    _need(len(tags) == len(set(tags)), 'ambiguous version table field')
    locals_ = _one(table, 'Locals')
    _need(not locals_.attrib, 'unsupported local-version vector')
    rows = list(locals_)
    _need(all(r.tag == 'Element' and not r.attrib and len(r) == 1
              and r[0].tag == 'ListMgt::LmVersion' for r in rows), 'unknown local version')
    versions = [r[0] for r in rows]
    for version in versions:
        _text(version, 'Name'); _text(version, 'Body')
    ids = [v.attrib.get('DbId', '') for v in versions]
    _need(len(ids) == len(set(ids)) and all(UUID.fullmatch(i) for i in ids), 'ambiguous version identity')
    active = [i for i, v in enumerate(versions) if v.attrib['DbId'] == _text(table, 'pActive')]
    _need(len(active) == 1 and 1 <= len(versions) <= 64, 'missing active version')
    _text(table, 'FieldsBlob')
    return table, versions, active[0]


def _timeline_table(timeline):
    sequence = _one(_one(timeline, 'Sequence'), 'Sm2Sequence')
    table, versions, active = _table(_one(sequence, 'pLmVerTable'))
    _need(set(table.attrib) == {'DbId'} and UUID.fullmatch(table.attrib['DbId']), 'unknown version table identity')
    view = copy.deepcopy(table)
    view.attrib['DbId'] = 'bound-timeline-version-table'
    _one(view, 'pActive').text = 'bound-active-version-' + str(active)
    _one(view, 'FieldsBlob').text = 'verified-selection-and-save-bookkeeping'
    saved = _text(table, 'DbSavedTime')
    _need(re.fullmatch(r'[0-9]{1,20}', saved) is not None, 'unknown version table save format')
    _one(view, 'DbSavedTime').text = 'native-table-save-time'
    for index, row in enumerate(_one(view, 'Locals')):
        version = row[0]
        _need(set(version.attrib) == {'DbId'}, 'unknown timeline version attributes')
        version.attrib['DbId'] = 'bound-local-version-' + str(index)
        _one(version, 'Body').text = 'verified-native-grade-body'
    identity = {'table_id': table.attrib['DbId'], 'version_ids': [v.attrib['DbId'] for v in versions]}
    return view, versions, active, _text(table, 'FieldsBlob'), identity


def _compare_pairs(operation, pairs):
    return _compare_groups([(operation, pairs)])[0]


def _compare_groups(groups):
    _need(1 <= len(groups) <= 3 and all(1 <= len(pairs) <= 64 for _, pairs in groups),
          'native comparison coverage exceeds bound')
    node = shutil.which('node')
    _need(node is not None, 'local Node runtime is required')
    helper = Path(__file__).with_name('native_grade_bound_identity.mjs')
    operations = [json.dumps({'operation': operation, 'pairs': pairs}, allow_nan=False).encode()
                  for operation, pairs in groups]
    _need(all(len(operation) <= 8 * 1024 * 1024 for operation in operations), 'comparison input exceeds bound')
    payload = b'{"operations":[' + b','.join(operations) + b']}'
    run = subprocess.run([node, str(helper)], input=payload, capture_output=True, timeout=60 * len(groups),
                         env={**os.environ, 'NODE_OPTIONS': ''})
    _need(run.returncode == 0 and len(run.stdout) <= 3 * 128 * 1024 + 16, 'bound grade verification failed')
    results = decode_json(run.stdout)
    _need(isinstance(results, list) and len(results) == len(groups)
          and all(isinstance(rows, list) and len(rows) == len(pairs)
                  for rows, (_, pairs) in zip(results, groups)), 'comparison result coverage differs')
    return results


def verify_color_checkpoint(workspace, *, checkpoint, original_backup, project_id,
                            timeline_ids, expected_items, expected_version_name, grade_exports,
                            preserved_assembly_id=None, expected_local_versions=None):
    """Check saved/current owned grade Bodies against bound verified final DRX.

    Each artifact has exactly path/sha256. The caller separately proves its
    native ACK, operation journal, current context, ownership and publication.
    No returned field is a write capability or a current-live guarantee.
    """
    inputs = _Inputs(workspace)
    _need(isinstance(project_id, str) and UUID.fullmatch(project_id), 'invalid project ID')
    _need(isinstance(timeline_ids, dict) and set(timeline_ids) == {'source', 'parent', 'child'}
          and all(isinstance(v, str) and UUID.fullmatch(v) for v in timeline_ids.values())
          and len(set(timeline_ids.values())) == 3, 'invalid timeline roles')
    _need(isinstance(expected_items, list) and 1 <= len(expected_items) <= 64
          and all(isinstance(v, str) and UUID.fullmatch(v) for v in expected_items)
          and len(set(expected_items)) == len(expected_items), 'invalid clip coverage')
    if isinstance(expected_version_name, dict):
        _need(expected_local_versions is not None and set(expected_version_name) == set(expected_items),
              'per-clip active versions need a complete local version inventory')
        active_names = expected_version_name
    else:
        active_names = dict.fromkeys(expected_items, expected_version_name)
    _need(all(isinstance(name, str) and 1 <= len(name) <= 128 for name in active_names.values()),
          'missing owned grade version name')
    preserved = {role: timeline_ids[role] for role in ('source', 'parent')}
    if preserved_assembly_id is not None:
        _need(isinstance(preserved_assembly_id, str) and UUID.fullmatch(preserved_assembly_id)
              and preserved_assembly_id not in timeline_ids.values(), 'invalid preserved assembly timeline')
        preserved['assembly'] = preserved_assembly_id
    if expected_local_versions is not None:
        _need(isinstance(expected_local_versions, dict) and set(expected_local_versions) == set(expected_items)
              and all(isinstance(names, list) and 2 <= len(names) <= 16
                      and all(isinstance(name, str) and 1 <= len(name) <= 128 for name in names)
                      and len(set(names)) == len(names) and names[-1] == active_names[item]
                      for item, names in expected_local_versions.items()), 'invalid bound local grade version inventory')
    for artifact in (checkpoint, original_backup):
        _need(isinstance(artifact, dict) and set(artifact) == {'path', 'sha256'}, 'invalid checkpoint binding')
    _need(checkpoint['path'] != original_backup['path'], 'original and current checkpoints must differ')
    old = _archive(inputs, original_backup['path'], original_backup['sha256'], project_id)
    now = _archive(inputs, checkpoint['path'], checkpoint['sha256'], project_id)
    _need(set(old) == set(preserved.values())
          and set(now) == set(preserved.values()) | {timeline_ids['child']}, 'checkpoint role coverage differs')
    original_identities = [_timeline_table(old[tid]['timeline'])[-1] for tid in old]
    current_identities = [_timeline_table(now[tid]['timeline'])[-1] for tid in now]
    for identities in (original_identities, current_identities):
        ids = [uid for identity in identities for uid in [identity['table_id'], *identity['version_ids']]]
        _need(len(ids) == len(set(ids)), 'timeline grade object identity shared across roles')
    origin_ids = {uid for identity in original_identities
                  for uid in [identity['table_id'], *identity['version_ids']]}
    child_identity = _timeline_table(now[timeline_ids['child']]['timeline'])[-1]
    _need(origin_ids.isdisjoint([child_identity['table_id'], *child_identity['version_ids']]),
          'child timeline grade objects must be separate from original roles')
    preservation = []; timeline_pairs = []
    for role, tid in preserved.items():
        _need(old[tid]['name'] == now[tid]['name']
              and _preserved(old[tid]['sequence']) == _preserved(now[tid]['sequence']),
              'source or parent native parameters changed')
        preservation.append({'role': role, 'timeline_id': tid,
                             'sequence_container_preserved_except_thumbnail_ids': True})
    for role, tid in {**preserved, 'child': timeline_ids['child']}.items():
        origin = old[timeline_ids['parent'] if role == 'child' else tid]['timeline']
        current = now[tid]['timeline']
        before_view, before_versions, before_active, before_fields, before_identity = _timeline_table(origin)
        after_view, after_versions, after_active, after_fields, after_identity = _timeline_table(current)
        if role == 'child':
            _need(before_identity['table_id'] != after_identity['table_id']
                  and set(before_identity['version_ids']).isdisjoint(after_identity['version_ids']),
                  'child timeline grade table must be separately owned')
        else:
            _need(before_identity == after_identity, 'source or parent timeline version identity changed')
        _need(_preserved(before_view) == _preserved(after_view), 'timeline grade metadata changed')
        _need(len(before_versions) == len(after_versions), 'timeline version coverage changed')
        for before_version, after_version in zip(before_versions, after_versions, strict=True):
            timeline_pairs.append({'before_body': _text(before_version, 'Body'),
                                   'after_body': _text(after_version, 'Body'),
                                   'before_fields': before_fields, 'after_fields': after_fields,
                                   'before_active_index': before_active, 'after_active_index': after_active})
    clips = now[timeline_ids['child']]['clips']
    _need([c.attrib.get('DbId') for c in clips] == expected_items, 'child clip coverage/order differs')
    _need(isinstance(grade_exports, list) and len(grade_exports) == len(clips), 'missing final DRX coverage')
    pairs, bindings, selections = [], [], []
    for index, (clip, export) in enumerate(zip(clips, grade_exports, strict=True), 1):
        _need(isinstance(export, dict) and set(export) == {'path', 'sha256', 'timeline_item_id'}
              and export['timeline_item_id'] == expected_items[index - 1], 'DRX belongs to another clip')
        table, versions, active_index = _table(_one(clip, 'pLmVerTable'))
        if expected_local_versions is None:
            _need(len(versions) == 2, 'recovery requires original plus owned active version')
        else:
            _need([_text(v, 'Name') for v in versions] == expected_local_versions[export['timeline_item_id']],
                  'bound local grade version inventory changed')
        active = versions[active_index]
        _need(_text(active, 'Name') == active_names[export['timeline_item_id']], 'active grade version changed')
        raw = inputs.read(export['path'], export['sha256'], GALLERY_DRX_LIMIT)
        gallery = _xml(raw)
        _need(gallery.tag == 'Gallery::GyStill', 'not a native Gallery export')
        wrappers = gallery.findall('pClipFullVer')
        _need(len(wrappers) == 1 and len(wrappers[0]) == 1
              and len(list(gallery.iter('pClipFullVer'))) == 1
              and wrappers[0][0].tag == 'ListMgt::LmVersion', 'ambiguous Gallery version')
        version = wrappers[0][0]
        _need(_version_metadata(active) == _version_metadata(version, gallery=True),
              'active version non-Body controls differ from verified Gallery export')
        own = {'native_version_id': active.attrib['DbId'], 'gallery_version_id': version.attrib.get('DbId')}
        _need(isinstance(own['gallery_version_id'], str) and UUID.fullmatch(own['gallery_version_id']),
              'invalid Gallery version identity')
        pairs.append({'native': _text(active, 'Body'), 'gallery': _text(version, 'Body'), 'binding': own})
        selections.append({'before_body': _text(active, 'Body'), 'after_body': _text(active, 'Body'),
                           'before_fields': _text(table, 'FieldsBlob'), 'after_fields': _text(table, 'FieldsBlob'),
                           'before_active_index': active_index, 'after_active_index': active_index})
        bindings.append({'cut_index': index, 'timeline_item_id': export['timeline_item_id'], **own,
                         'grade_export_sha256': export['sha256']})
    timeline_results, results, selection_results = _compare_groups([
        ('compare_preserved_version_tables', timeline_pairs),
        ('compare_bound_native_gallery', pairs),
        ('compare_preserved_version_tables', selections),
    ])
    _need(all(r.get('body_matches') is True and r.get('version_fields_match') is True
              and r.get('unknown_fields_ignored') is False and r.get('write_authorized') is False
              for r in timeline_results), 'timeline grade content changed')
    _need(isinstance(results, list) and len(results) == len(pairs)
          and all(r.get('matches') is True and r.get('unknown_fields_ignored') is False
                  and r.get('picture_approval') is False and r.get('write_authorized') is False
                  for r in results), 'checkpoint grade content differs')
    _need(all(r.get('body_matches') is True and r.get('version_fields_match') is True
              for r in selection_results), 'child version selection changed')
    inputs.finish()
    return {'format': 'montage-owned-color-checkpoint-proof-1', 'project_id': project_id,
            'timeline_ids': dict(timeline_ids), 'checkpoint_sha256': checkpoint['sha256'],
            'original_backup_sha256': original_backup['sha256'], 'source_parent_preservation': preservation,
            'grade_bindings': bindings, 'grade_body_proofs': results, 'input_sha256': dict(inputs.hashes),
            'input_stamps': {k: list(v) for k, v in inputs.stamps.items()},
            'all_grade_bodies_match': True, 'live_current_grade_verified': False,
            'active_version_non_body_controls_verified': True,
            'timeline_local_grade_versions_verified': True, 'timeline_grade_body_proofs': timeline_results,
            'other_master_timeline_parameters_verified': False, 'global_project_parameters_verified': False,
            'restore_import_tested': False, 'visual_verified': False, 'write_authorized': False}
