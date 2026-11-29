"""Strict native XML inspection using synthetic, media-free outer metadata."""
import copy
import hashlib
import io
import json
from pathlib import Path
import unittest
import xml.etree.ElementTree as ET
from PIL import Image
from scripts.resolve_dci_xml import inspect_dci_gallery_xml, verify_dci_preview_jpeg

ROOT = Path(__file__).resolve().parents[1]
HEADER = '<?xml version="1.0" encoding="UTF-8"?>\n<!--DbAppVer="21.1.0.0014" DbPrjVer="17"-->\n'


class DciXmlTests(unittest.TestCase):
    def setUp(self):
        sample = json.loads((ROOT/'tests/fixtures/dci-native-wire/wire-components.json').read_text())['samples']['native-clean.drx']
        preview = io.BytesIO()
        Image.new('RGB', (576,324), color=(128,128,128)).save(preview, format='JPEG')
        self.expected = {'timeline_name':'Owned diagnostic copy','gallery_path':'/tmp/owned/.gallery',
            'record_timecode':'01:00:00:00','source_timecode':'00:00:00:00','reel_name':''}
        self.raw = (HEADER+f'''<Gallery::GyStill DbId="00000000-0000-0000-0000-000000000001">
<FieldsBlob>{sample['gallery_fields']}</FieldsBlob><SrcHint>Owned diagnostic copy</SrcHint><SrcType>1</SrcType>
<GalleryPath>/tmp/owned/.gallery</GalleryPath><Label>1.1</Label><RecTC>01:00:00:00</RecTC><SrcTC>00:00:00:00</SrcTC>
<DpxDescriptor>50</DpxDescriptor><Width>1920</Width><Height>1080</Height><BitDepth>10</BitDepth><PAR>1</PAR><Endianship>1</Endianship><CreateTime>2026-11-10T12:30:40.123</CreateTime>
<pClipFullVer><ListMgt::LmVersion DbId="00000000-0000-0000-0000-000000000002"><FieldsBlob/><Name/><HasCorrection>true</HasCorrection><VerType>0</VerType><ImplVersion>1</ImplVersion><IncludedInRecording>true</IncludedInRecording><FlatPassEnabled>false</FlatPassEnabled><RGBAOutputEnabled>false</RGBAOutputEnabled><Body>{sample['primary_body']}</Body><UseVersionClipProcParams>true</UseVersionClipProcParams></ListMgt::LmVersion></pClipFullVer>
<pTrackVer><ListMgt::LmVersion DbId="00000000-0000-0000-0000-000000000003"><FieldsBlob/><Name/><HasCorrection>false</HasCorrection><VerType>1</VerType><ImplVersion>1</ImplVersion><IncludedInRecording>true</IncludedInRecording><FlatPassEnabled>false</FlatPassEnabled><RGBAOutputEnabled>false</RGBAOutputEnabled><Body>{sample['track_body']}</Body><UseVersionClipProcParams>true</UseVersionClipProcParams></ListMgt::LmVersion></pTrackVer>
<PrimaryCCMode>0</PrimaryCCMode><Vsr><BtThumnail DbId="00000000-0000-0000-0000-000000000004"><FieldsBlob>0000000100000001000000140049006d0067005100750061006c006900740079000000020000000001</FieldsBlob><ImgWidth>576</ImgWidth><ImgHeight>324</ImgHeight><Buffer>{preview.getvalue().hex()}</Buffer></BtThumnail></Vsr>
<ClipThumbnails>00</ClipThumbnails><TrackThumbnails/><ReelName/>
</Gallery::GyStill>''').encode()

    def inspect(self, raw=None, expected=None):
        return inspect_dci_gallery_xml(self.raw if raw is None else raw, self.expected if expected is None else expected)

    def test_original_sha_and_all_components_are_retained_without_authority(self):
        before = copy.deepcopy(self.expected)
        value = self.inspect()
        self.assertEqual(value['original_sha256'], hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(self.expected, before)
        for key in ('primary_body','track_body','gallery_fields','clip_thumbnails'):
            self.assertIsInstance(value[key], str)
        self.assertFalse(value['write_authorized'])
        self.assertFalse(value['picture_approved'])
        self.assertFalse(value['preview_content_reviewed'])
        self.assertFalse(value['grade_equivalence_verified'])
        self.assertFalse(value['full_native_export_verified'])
        self.assertFalse(value['xml_unknown_fields_ignored'])

    def test_every_independent_context_field_is_checked(self):
        for key, replacement in [('timeline_name','Other'),('gallery_path','/other/.gallery'),
                ('record_timecode','01:00:00:01'),('source_timecode','00:00:00:01'),('reel_name','Other')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.inspect(expected={**self.expected,key:replacement})

    def test_unexpected_root_children_attributes_order_and_mixed_text_rejected(self):
        for raw in [self.raw.replace(b'<SrcType>1</SrcType>',b'<Unknown>1</Unknown><SrcType>1</SrcType>'),
                self.raw.replace(b'<SrcType>1</SrcType>',b'<SrcType>1</SrcType><SrcType>1</SrcType>'),
                self.raw.replace(b'<SrcType>1</SrcType>',b'<SrcType extra="1">1</SrcType>'),
                self.raw.replace(b'<PrimaryCCMode>0</PrimaryCCMode>',b'<PrimaryCCMode>0</PrimaryCCMode>unexpected'),
                self.raw.replace(b'<Width>1920</Width><Height>1080</Height>',b'<Height>1080</Height><Width>1920</Width>')]:
            with self.subTest(raw_sha=hashlib.sha256(raw).hexdigest()), self.assertRaises(ValueError):self.inspect(raw)

    def test_namespace_declarations_cannot_disappear_during_xml_parse(self):
        for raw in [self.raw.replace(b'<Gallery::GyStill ', b'<Gallery::GyStill xmlns:unknown="urn:untrusted" ', 1),
                self.raw.replace(b'<SrcType>', b'<SrcType xmlns:unknown="urn:untrusted">', 1),
                self.raw.replace(b'<SrcType>', b'<SrcType xmlns:xml="http://www.w3.org/XML/1998/namespace">', 1),
                self.raw[:-20]]:
            with self.assertRaises(ValueError): self.inspect(raw)

    def test_xml_node_depth_and_tag_name_bombs_are_rejected_early(self):
        for payload in [b'<X/>' * 129, b'<X>' * 9 + b'</X>' * 9,
                b'<' + b'X' * 65 + b'/>']:
            raw = self.raw.replace(b'<SrcType>', payload + b'<SrcType>')
            with self.assertRaisesRegex(ValueError, 'bounds|unbounded'):
                self.inspect(raw)

    def test_version_controls_empty_fields_and_identity_roles_are_strict(self):
        mutations = [(b'<HasCorrection>true</HasCorrection>',b'<HasCorrection>false</HasCorrection>'),
            (b'<FlatPassEnabled>false</FlatPassEnabled>',b'<FlatPassEnabled>true</FlatPassEnabled>'),
            (b'<FieldsBlob/>',b'<FieldsBlob>00</FieldsBlob>'),(b'<Name/>',b'<Name>Injected</Name>'),
            (b'000000000004',b'000000000003'),(b'DbId="00000000',b'Unexpected="00000000')]
        for before, after in mutations:
            with self.subTest(before=before), self.assertRaises(ValueError):self.inspect(self.raw.replace(before,after,1))

    def test_unknown_comments_processing_instructions_entities_and_versions_rejected(self):
        for raw in [self.raw.replace(b'21.1.0.0014',b'21.2.0.0014'),
                self.raw.replace(b'<SrcType>',b'<!--unknown--><SrcType>'),
                self.raw.replace(b'<SrcType>',b'<?other x?><SrcType>'),
                self.raw.replace(b'<SrcType>',b'<!DOCTYPE x [<!ENTITY y "z">]><SrcType>'),
                b'\xef\xbb\xbf'+self.raw, self.raw.replace(b'encoding="UTF-8"',b'encoding="UTF-16"')]:
            with self.subTest(raw_sha=hashlib.sha256(raw).hexdigest()), self.assertRaises(ValueError):self.inspect(raw)

    def test_known_preview_and_body_hex_are_typed_and_bounded(self):
        for old,new in [(b'<ImgWidth>576</ImgWidth>',b'<ImgWidth>577</ImgWidth>'),
                (b'<Body>',b'<Body extra="1">'),(b'<ClipThumbnails>00',b'<ClipThumbnails>0x00'),
                (b'<BitDepth>10</BitDepth>',b'<BitDepth>8</BitDepth>'),
                (b'<TrackThumbnails/>',b'<TrackThumbnails>00</TrackThumbnails>')]:
            with self.subTest(old=old), self.assertRaises(ValueError):self.inspect(self.raw.replace(old,new))
        for raw in [b'',b'\x00'* (16*1024*1024+1)]:
            with self.assertRaises(ValueError):self.inspect(raw)

    def test_numeric_gallery_label_is_metadata_not_sdk_custom_label_or_approval(self):
        value=self.inspect(self.raw.replace(b'<Label>1.1</Label>',b'<Label>2.3</Label>'))
        self.assertEqual(value['numeric_position_label'],'2.3')
        self.assertFalse(value['picture_approved'])
        with self.assertRaises(ValueError):self.inspect(self.raw.replace(b'<Label>1.1</Label>',b'<Label>Arbitrary look</Label>'))

    def test_date_and_context_types_are_checked(self):
        with self.assertRaises(ValueError):self.inspect(self.raw.replace(b'2026-11-10T',b'2026-99-10T'))
        for expected in [{**self.expected,'unknown':True},{**self.expected,'record_timecode':True},
                {**self.expected,'gallery_path':'relative'}, {**self.expected,'timeline_name':'bad\nname'}]:
            with self.assertRaises(ValueError):self.inspect(expected=expected)

    def test_preview_jpeg_validation_is_technical_and_never_picture_approval(self):
        stream=io.BytesIO()
        Image.new('RGB',(184,92),color=(40,50,60)).save(stream,format='JPEG')
        proof=verify_dci_preview_jpeg(stream.getvalue(),(184,92))
        self.assertTrue(proof['jpeg_format_verified'])
        self.assertFalse(proof['preview_content_reviewed'])
        self.assertFalse(proof['picture_approved'])
        for data,dimensions in [(bytes.fromhex('ffd8ffe00010ffd9'),(184,92)),
                (stream.getvalue(),(576,324)),(stream.getvalue(),(184,93)),
                (stream.getvalue(),(True,92)),(b'00'*(2*1024*1024+1),(184,92))]:
            with self.assertRaises(ValueError):verify_dci_preview_jpeg(data,dimensions)

    def test_xml_reader_runs_with_only_packaged_python_files(self):
        import os
        import shutil
        import subprocess
        import sys
        import tempfile
        entries=[line for line in (ROOT/'packaging/macos-runtime-files.txt').read_text().splitlines()
                 if line and not line.startswith('#')]
        script="""import sys,json
sys.path.insert(0,sys.argv[1])
from scripts.resolve_dci_xml import inspect_dci_gallery_xml
payload=json.load(sys.stdin)
v=inspect_dci_gallery_xml(payload['raw'].encode(),payload['context'])
print(json.dumps({'xml_unknown_fields_ignored':v['xml_unknown_fields_ignored'],'picture_approved':v['picture_approved']}))
"""
        with tempfile.TemporaryDirectory() as temp:
            staged=Path(temp)
            for name in entries:
                target=staged/name
                target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(ROOT/name,target)
            env=dict(os.environ)
            env.pop('PYTHONPATH',None)
            env['PYTHONNOUSERSITE']='1'
            result=subprocess.run([sys.executable,'-I','-c',script,str(staged)],
                input=json.dumps({'raw':self.raw.decode(),'context':self.expected}),
                cwd=staged,env=env,capture_output=True,text=True,timeout=20)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(json.loads(result.stdout),{'xml_unknown_fields_ignored':False,'picture_approved':False})
