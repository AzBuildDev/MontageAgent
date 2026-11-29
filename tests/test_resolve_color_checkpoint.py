"""Actual grade-wire fixtures in synthetic metadata archives; no SDK/media."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import subprocess
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

from scripts.resolve_color_checkpoint import verify_color_checkpoint

ROOT = Path(__file__).resolve().parents[1]


def uid(n):
    return f'00000000-0000-0000-0000-{n:012d}'


class ColorCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.pairs = json.loads((ROOT / 'tests/fixtures/native-bound-gallery-grades.json').read_text())['pairs']
        self.timeline_grades = json.loads((ROOT / 'tests/fixtures/native-preserved-timeline-grades.json').read_text())
        self.roles = dict(source=uid(1), parent=uid(2), child=uid(3))
        self.items = [uid(100 + i) for i in range(9)]
        self.original = self.archive(False)
        self.current = self.archive(True)
        self.exports = []
        for i, p in enumerate(self.pairs):
            path = self.root / f'final-{i}.drx'
            path.write_text(f'<Gallery::GyStill><pClipFullVer><ListMgt::LmVersion DbId="{p["gallery_version_id"]}">'
                            f'<Name/><Body>{p["gallery"]}</Body></ListMgt::LmVersion></pClipFullVer></Gallery::GyStill>')
            self.exports.append({**self.artifact(path), 'timeline_item_id': self.items[i]})

    def artifact(self, path):
        return {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}

    def archive(self, child):
        roles = dict(self.roles)
        if not child:
            roles.pop('child')
        members = {}
        project = ET.Element('SM_Project', DbId=uid(10))
        handles = ET.SubElement(project, 'TimelineHandleVec')
        folder = ET.Element('Folder')
        for role, tid in roles.items():
            ET.SubElement(handles, 'Element').text = tid
            timeline = ET.SubElement(folder, 'Sm2Timeline', DbId=tid)
            ET.SubElement(timeline, 'Name').text = role
            seq = ET.SubElement(timeline, 'Sequence')
            timeline_sequence = ET.SubElement(seq, 'Sm2Sequence', DbId=uid(20 + int(tid[-1])))
            observed = self.timeline_grades[['source','parent','child'].index(role) if role!='assembly' else 0]
            table = ET.SubElement(ET.SubElement(timeline_sequence,'pLmVerTable'),'ListMgt::LmVersionTable',DbId=uid(800+int(tid[-1])))
            ET.SubElement(table,'FieldsBlob').text = observed['after_fields' if child else 'before_fields']
            ET.SubElement(table,'pActive').text = uid(900+int(tid[-1]))
            locals_ = ET.SubElement(table,'Locals')
            version = ET.SubElement(ET.SubElement(locals_,'Element'),'ListMgt::LmVersion',DbId=uid(900+int(tid[-1])))
            ET.SubElement(version,'Name').text = 'timeline original'
            ET.SubElement(version,'Body').text = observed['after_body' if child else 'before_body']
            ET.SubElement(table,'DbSavedTime').text = '2345' if child else '1234'
            container = ET.Element('Container')
            track = ET.SubElement(ET.SubElement(ET.SubElement(container, 'VideoTrackVec'), 'Element'), 'Sm2TiTrack')
            ET.SubElement(track, 'Sequence').text = uid(20 + int(tid[-1]))
            items = ET.SubElement(track, 'Items')
            for i in range(1 if role == 'source' else 9):
                clip = ET.SubElement(ET.SubElement(items, 'Element'), 'Sm2TiVideoClip',
                                     DbId=self.items[i] if role == 'child' else uid(200 + i + (100 if role == 'source' else 0)))
                ET.SubElement(clip, 'Name').text = f'cut{i}'
                ET.SubElement(clip, 'PreservedUnknown', Flag='yes').text = 'opaque-parameters'
                ET.SubElement(clip, 'BtThumnail', DbId=uid(500 + i))
                if role == 'child':
                    wrapper = ET.SubElement(clip, 'pLmVerTable')
                    table = ET.SubElement(wrapper, 'ListMgt::LmVersionTable', DbId=uid(600 + i))
                    ET.SubElement(table, 'FieldsBlob').text = self.timeline_grades[0]['before_fields']
                    ET.SubElement(table, 'pActive').text = self.pairs[i]['native_version_id']
                    locals_ = ET.SubElement(table, 'Locals')
                    for vid, name, body in [(uid(700 + i), 'original', 'opaque'),
                                           (self.pairs[i]['native_version_id'], 'Owned Natural', self.pairs[i]['native'])]:
                        version = ET.SubElement(ET.SubElement(locals_, 'Element'), 'ListMgt::LmVersion', DbId=vid)
                        ET.SubElement(version, 'Name').text = name
                        ET.SubElement(version, 'Body').text = body
            members[f'SeqContainer/{tid}.xml'] = ET.tostring(container)
        members['project.xml'] = ET.tostring(project)
        members['MediaPool/Master/MpFolder.xml'] = ET.tostring(folder)
        path = self.root / ('current.drp' if child else 'before.drp')
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
            for name, data in members.items():
                z.writestr(name, data)
        return self.artifact(path)

    def run_check(self, **changes):
        args = dict(checkpoint=self.current, original_backup=self.original, project_id=uid(10),
                    timeline_ids=self.roles, expected_items=self.items, expected_version_name='Owned Natural',
                    grade_exports=self.exports)
        args.update(changes)
        return verify_color_checkpoint(self.root, **args)

    def modify(self, name, change):
        path = Path(self.current['path'])
        with zipfile.ZipFile(path) as z:
            members = {n: z.read(n) for n in z.namelist()}
        members[name] = change(members[name])
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
            for n, data in members.items():
                z.writestr(n, data)
        self.current = self.artifact(path)

    def test_nine_actual_grade_bodies_preserve_source_parent_without_authorizing_writes(self):
        with patch('scripts.resolve_color_checkpoint.subprocess.run', wraps=subprocess.run) as run:
            r = self.run_check()
        run.assert_called_once()
        self.assertTrue(r['all_grade_bodies_match'])
        self.assertEqual(len(r['grade_bindings']), 9)
        self.assertEqual(len(r['source_parent_preservation']), 2)
        self.assertFalse(r['live_current_grade_verified'])
        self.assertFalse(r['restore_import_tested'])
        self.assertFalse(r['visual_verified'])
        self.assertFalse(r['write_authorized'])
        self.assertTrue(r['timeline_local_grade_versions_verified'])
        self.assertTrue(r['active_version_non_body_controls_verified'])
        self.assertFalse(r['other_master_timeline_parameters_verified'])

    def test_creative_checkpoint_preserves_assembly_and_exact_multi_version_inventory(self):
        self.roles['assembly'] = uid(4)
        self.original = self.archive(False)
        self.current = self.archive(True)
        self.roles.pop('assembly')
        child = self.roles['child']

        def insert_history(raw):
            anchor = f'<Element><ListMgt::LmVersion DbId="{self.pairs[0]["native_version_id"]}">'.encode()
            history = (f'<Element><ListMgt::LmVersion DbId="{uid(999)}"><Name>Exposure Balance</Name>'
                       '<Body>opaque</Body></ListMgt::LmVersion></Element>').encode()
            self.assertEqual(raw.count(anchor),1)
            return raw.replace(anchor,history + anchor,1)

        self.modify(f'SeqContainer/{child}.xml',insert_history)
        names = {item:['original','Owned Natural'] for item in self.items}
        names[self.items[0]].insert(1,'Exposure Balance')
        result = self.run_check(preserved_assembly_id=uid(4),expected_local_versions=names)
        self.assertEqual({r['role'] for r in result['source_parent_preservation']},{'source','parent','assembly'})
        names[self.items[0]][1] = 'Different Balance'
        with self.assertRaisesRegex(ValueError,'inventory changed'):
            self.run_check(preserved_assembly_id=uid(4),expected_local_versions=names)
        with self.assertRaisesRegex(ValueError,'role coverage'):
            self.run_check(expected_local_versions=names)
        names[self.items[0]][1] = 'Exposure Balance'
        self.modify(f'SeqContainer/{uid(4)}.xml',
                    lambda raw: raw.replace(b'opaque-parameters',b'changed-parameters',1))
        with self.assertRaisesRegex(ValueError,'native parameters changed'):
            self.run_check(preserved_assembly_id=uid(4),expected_local_versions=names)

    def test_checkpoint_binds_each_active_version_when_only_some_cuts_are_matched(self):
        self.modify(f'SeqContainer/{self.roles["child"]}.xml',
                    lambda raw: raw.replace(b'<Name>Owned Natural</Name>', b'<Name>Matched</Name>', 1))
        active = dict.fromkeys(self.items, 'Owned Natural')
        active[self.items[0]] = 'Matched'
        inventories = {item:['original', name] for item, name in active.items()}
        self.assertTrue(self.run_check(expected_version_name=active,
                                       expected_local_versions=inventories)['all_grade_bodies_match'])
        with self.assertRaisesRegex(ValueError, 'complete local version inventory'):
            self.run_check(expected_version_name=active)
        active[self.items[0]] = 'Owned Natural'
        inventories[self.items[0]][-1] = 'Owned Natural'
        with self.assertRaisesRegex(ValueError, 'inventory changed'):
            self.run_check(expected_version_name=active, expected_local_versions=inventories)

    def test_checkpoint_accepts_only_indexed_and_paired_gallery_stills(self):
        identity=uid(42)
        prefix=f'stills/{identity}'
        path=Path(self.current['path'])
        with zipfile.ZipFile(path) as archive:
            original={name:archive.read(name) for name in archive.namelist()}
        paired={'Gallery.xml':f'<Gallery::GyGallery><Still>{identity}</Still></Gallery::GyGallery>',
                prefix+'.xml':f'<Gallery::GyStill DbId="{identity}"/>',prefix+'.jpg':b'\xff\xd8\xff\xd9'}
        for updates,error in ((paired,None), ({**paired,'Gallery.xml':'<Gallery::GyGallery/>'},'unbound'),
                              ({**paired,prefix+'.jpg':b'invalid'},'invalid checkpoint Gallery JPEG')):
            with self.subTest(error=error):
                with zipfile.ZipFile(path,'w',zipfile.ZIP_DEFLATED) as archive:
                    for name,content in {**original,**updates}.items():
                        archive.writestr(name,content)
                self.current=self.artifact(path)
                if error is None:
                    self.assertTrue(self.run_check()['all_grade_bodies_match'])
                else:
                    with self.assertRaisesRegex(ValueError,error):
                        self.run_check()

    def test_wrong_context_roles_coverage_or_version_cannot_pass(self):
        for changes in [dict(project_id=uid(999)), dict(expected_items=list(reversed(self.items))),
                        dict(expected_version_name='changed'), dict(grade_exports=self.exports[:-1]),
                        dict(timeline_ids={**self.roles, 'child': self.roles['parent']})]:
            with self.subTest(changes=list(changes)):
                with self.assertRaises(ValueError): self.run_check(**changes)

    def test_moved_or_changed_drx_is_rejected_even_with_updated_outer_hash(self):
        wrong = copy.deepcopy(self.exports)
        wrong[1]['timeline_item_id'] = self.items[0]
        with self.assertRaises(ValueError): self.run_check(grade_exports=wrong)
        path = Path(self.exports[1]['path'])
        path.write_text(path.read_text().replace(self.pairs[1]['gallery_version_id'], uid(999)))
        wrong = copy.deepcopy(self.exports)
        wrong[1].update(self.artifact(path))
        with self.assertRaises(ValueError): self.run_check(grade_exports=wrong)

    def test_changed_parent_unknown_parameter_is_rejected(self):
        name = f'SeqContainer/{self.roles["parent"]}.xml'
        self.modify(name, lambda b: b.replace(b'opaque-parameters', b'changed-parameters', 1))
        with self.assertRaisesRegex(ValueError, 'native parameters changed'): self.run_check()

    def test_parent_unknown_parameter_whitespace_is_not_discarded(self):
        name = f'SeqContainer/{self.roles["parent"]}.xml'
        self.modify(name, lambda b: b.replace(b'opaque-parameters', b' opaque-parameters ', 1))
        with self.assertRaisesRegex(ValueError, 'native parameters changed'): self.run_check()

    def test_only_exact_thumbnail_identity_may_change(self):
        name = f'SeqContainer/{self.roles["source"]}.xml'
        self.modify(name, lambda b: b.replace(uid(500).encode(), uid(999).encode()))
        self.assertTrue(self.run_check()['all_grade_bodies_match'])
        self.modify(name, lambda b: b.replace(b'<BtThumnail ', b'<BtThumnail Unexpected="yes" ', 1))
        with self.assertRaisesRegex(ValueError, 'thumbnail'): self.run_check()

    def test_wrong_or_duplicate_selected_native_version_is_rejected(self):
        name = f'SeqContainer/{self.roles["child"]}.xml'
        self.modify(name, lambda b: b.replace(self.pairs[0]['native_version_id'].encode(), uid(999).encode(), 1))
        with self.assertRaisesRegex(ValueError, 'active version'): self.run_check()

    def test_duplicate_native_active_selector_and_body_are_rejected(self):
        name = f'SeqContainer/{self.roles["child"]}.xml'
        for token, extra in [(b'</pActive>', b'<pActive>different</pActive>'),
                             (b'>original</Name>', b'<Name>different</Name>'),
                             (b'</Body>', b'<Body>different</Body>')]:
            self.current = self.archive(True)
            self.modify(name, lambda b: b.replace(token, token + extra, 1))
            with self.subTest(token=token):
                with self.assertRaisesRegex(ValueError, 'ambiguous'): self.run_check()

    def test_duplicate_or_nested_gallery_version_and_duplicate_body_are_rejected(self):
        path = Path(self.exports[0]['path'])
        raw = path.read_bytes()
        for altered in [raw.replace(b'</Body>', b'</Body><Body>different</Body>'),
                        raw.replace(b'<pClipFullVer>', b'<Nested><pClipFullVer>').replace(b'</pClipFullVer>',b'</pClipFullVer></Nested>')]:
            path.write_bytes(altered)
            exports = copy.deepcopy(self.exports);exports[0].update(self.artifact(path))
            with self.assertRaises(ValueError): self.run_check(grade_exports=exports)

    def test_shared_sequence_with_orphan_container_is_rejected(self):
        self.modify('MediaPool/Master/MpFolder.xml', lambda b: b.replace(uid(22).encode(),uid(21).encode()))
        with self.assertRaisesRegex(ValueError, 'sequence identity reused'): self.run_check()

    def test_native_sdk_writable_mode_does_not_require_mutating_retained_evidence(self):
        import os
        for row in [self.current, self.original, *self.exports]: os.chmod(row['path'],0o666)
        self.assertTrue(self.run_check()['all_grade_bodies_match'])

    def test_checksum_and_file_boundaries_are_enforced(self):
        with self.assertRaisesRegex(ValueError, 'checksum'): self.run_check(checkpoint={**self.current,'sha256':'0'*64})
        linked = self.root / 'linked.drp'
        linked.symlink_to(self.current['path'])
        with self.assertRaises(ValueError): self.run_check(checkpoint={**self.current,'path':str(linked)})
        import os
        linked.unlink();os.link(self.current['path'], linked)
        with self.assertRaises(ValueError): self.run_check()

    def test_doctype_and_unbound_sequences_are_rejected(self):
        self.modify('project.xml', lambda b: b'<!DOCTYPE x>' + b)
        with self.assertRaisesRegex(ValueError, 'declarations'): self.run_check()

    def test_timeline_level_source_parent_and_child_grade_changes_are_rejected(self):
        from scripts.resolve_color_checkpoint import _xml
        for index, role in enumerate(['source','parent','child']):
            self.current = self.archive(True)
            def change(raw):
                root = _xml(raw)
                timeline = next(t for t in root.iter('Sm2Timeline') if t.attrib['DbId']==self.roles[role])
                next(timeline.iter('Body')).text = self.pairs[1]['native']
                return ET.tostring(root)
            self.modify('MediaPool/Master/MpFolder.xml', change)
            with self.subTest(role=index):
                with self.assertRaisesRegex(ValueError, 'timeline grade content'): self.run_check()

    def test_active_grade_non_body_control_change_is_rejected(self):
        name = f'SeqContainer/{self.roles["child"]}.xml'
        token = b'>Owned Natural</Name>'
        self.modify(name, lambda b: b.replace(token,token+b'<FlatPassEnabled>1</FlatPassEnabled>',1))
        with self.assertRaisesRegex(ValueError, 'non-Body controls'): self.run_check()

    def test_timeline_grade_unknown_metadata_is_preserved(self):
        self.modify('MediaPool/Master/MpFolder.xml',lambda b:b.replace(b'</Locals>',b'</Locals><UnknownControl>changed</UnknownControl>',1))
        with self.assertRaisesRegex(ValueError, 'timeline grade metadata changed'): self.run_check()

    def test_source_timeline_version_identity_cannot_silently_change(self):
        self.modify('MediaPool/Master/MpFolder.xml', lambda b:b.replace(uid(801).encode(),uid(9999).encode()))
        with self.assertRaisesRegex(ValueError, 'timeline version identity changed'): self.run_check()

    def test_child_timeline_cannot_alias_original_source_grade_objects(self):
        self.modify('MediaPool/Master/MpFolder.xml', lambda b:b.replace(uid(803).encode(),uid(801).encode())
                    .replace(uid(903).encode(),uid(901).encode()))
        with self.assertRaisesRegex(ValueError, 'identity shared across roles'): self.run_check()

    def test_multiple_timeline_versions_bind_the_exact_active_local_index(self):
        from scripts.resolve_color_checkpoint import _xml
        for field in ['original','current']:
            path = Path(getattr(self,field)['path'])
            with zipfile.ZipFile(path) as z:members={n:z.read(n) for n in z.namelist()}
            tree = _xml(members['MediaPool/Master/MpFolder.xml'])
            for timeline in tree.iter('Sm2Timeline'):
                role_index=int(timeline.attrib['DbId'][-1])
                table=timeline.find('./Sequence/Sm2Sequence/pLmVerTable')[0]
                locals_=table.find('Locals');new=copy.deepcopy(locals_[0]);v=new[0]
                v.attrib['DbId']=uid(9100+role_index);v.find('Name').text='alternate'
                locals_.append(new);table.find('pActive').text=v.attrib['DbId']
            members['MediaPool/Master/MpFolder.xml']=ET.tostring(tree)
            with zipfile.ZipFile(path,'w',zipfile.ZIP_DEFLATED) as z:
                for n,b in members.items():z.writestr(n,b)
            setattr(self,field,self.artifact(path))
        self.assertEqual(len(self.run_check()['timeline_grade_body_proofs']),6)
        self.modify('MediaPool/Master/MpFolder.xml',lambda b:b.replace(
            f'<pActive>{uid(9102)}</pActive>'.encode(),f'<pActive>{uid(902)}</pActive>'.encode()))
        with self.assertRaisesRegex(ValueError,'timeline grade metadata changed'):self.run_check()

    def test_missing_node_runtime_or_failed_verifier_is_not_a_success(self):
        with patch('scripts.resolve_color_checkpoint.shutil.which', return_value=None):
            with self.assertRaisesRegex(ValueError, 'Node'): self.run_check()
        with patch('scripts.resolve_color_checkpoint.subprocess.run') as run:
            run.return_value.returncode = 1
            run.return_value.stdout = b''
            with self.assertRaisesRegex(ValueError, 'verification failed'): self.run_check()

    def test_input_changed_after_node_verification_is_rejected(self):
        import scripts.resolve_color_checkpoint as module
        original = module.subprocess.run
        def change(*a, **kw):
            result = original(*a, **kw)
            Path(self.current['path']).write_bytes(b'changed')
            return result
        with patch.object(module.subprocess, 'run', side_effect=change):
            with self.assertRaisesRegex(ValueError, 'identity changed|checksum'): self.run_check()

    def test_same_bytes_replacement_after_node_verification_is_rejected(self):
        import scripts.resolve_color_checkpoint as module
        original = module.subprocess.run
        def replace(*a, **kw):
            result = original(*a, **kw)
            path = Path(self.current['path'])
            other = path.with_suffix('.replacement')
            other.write_bytes(path.read_bytes());other.replace(path)
            return result
        with patch.object(module.subprocess, 'run', side_effect=replace):
            with self.assertRaisesRegex(ValueError, 'identity changed'): self.run_check()
