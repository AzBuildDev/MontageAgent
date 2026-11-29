import copy
import json
import tempfile
import unittest
import wave
from fractions import Fraction
import xml.etree.ElementTree as ET
from pathlib import Path

from scripts.openmontage_source_clock import verify_source_clock, pcm_sample_clock, _verify_audio_end_quantization
from scripts.direct_v2_resolve import DirectResolveError, verify_assembly_frames


class SourceClockTests(unittest.TestCase):
    def connected_audio(self):
        tree = ET.fromstring(self.text)
        asset = ET.SubElement(tree.find('resources'), 'asset',
            {'id': 'sound', 'start': '0/1s', 'duration': '3003/500s', 'hasAudio': '1'})
        ET.SubElement(asset, 'media-rep', {'kind': 'original-media', 'src': 'file:///Soundtrack.wav'})
        parent = tree.find('.//spine/clip')
        attached = ET.SubElement(parent, 'asset-clip', {'ref': 'sound', 'start': '0/1s',
            'offset': parent.get('start'), 'lane': '2', 'duration': '3003/500s', 'enabled': '1'})
        self.media['/Soundtrack.wav'] = {'id': 'sound-id', 'fps': 59.94, 'frames': ''}
        audio = {'timeline_item_id': 'sound-item', 'media_pool_item_id': 'sound-id',
            'file_path': '/Soundtrack.wav', 'file_exists': True, 'start': 216000, 'end': 216360,
            'duration': 360, 'source_start': 0, 'source_end': 360}
        self.structure['tracks']['audio'] = {'tracks': [{'items': []}, {'items': [audio]}]}
        return tree, attached, asset, audio

    def test_connected_audio_preserves_the_exact_picture_clock(self):
        before = self.verify()
        tree, _, _, _ = self.connected_audio()
        self.xml.write_text(ET.tostring(tree, encoding='unicode'))
        self.assertEqual(self.verify(), before)

    def test_subsample_xml_overrun_needs_bound_pcm_and_live_native_evidence(self):
        before = self.verify()
        tree, _, asset, audio = self.connected_audio()
        # Only the exported asset representation is shorter by 0.2 samples.
        asset.set('duration', str(Fraction(3003, 500) - Fraction(1, 240000)) + 's')
        self.xml.write_text(ET.tostring(tree, encoding='unicode'))
        with self.assertRaisesRegex(ValueError, 'range is unverified'):
            self.verify()
        evidence = {'file_path': '/Soundtrack.wav', 'media_pool_item_id': 'sound-id',
            'timeline_item_id': 'sound-item', 'sample_rate': 48000, 'sample_frames': 288288,
            'channels': 2, 'sample_width': 3, 'duration': '3003/500', 'file_sha256': 'a' * 64,
            'native_source_start_seconds': 0, 'native_source_end_seconds': 6.006}
        arguments = (self.xml, self.shots, self.media, self.structure, 59.94, self.native)
        original_media = copy.deepcopy(self.media)
        self.assertEqual(verify_source_clock(*arguments, audio_clock_evidence={'sound-item': evidence}), before)
        self.assertEqual(self.media, original_media)
        for key, value in [('file_path', '/other.wav'), ('media_pool_item_id', 'other'),
                           ('timeline_item_id', 'other'), ('sample_frames', 288287),
                           ('sample_rate', 44100), ('native_source_start_seconds', 1 / 48000),
                           ('native_source_end_seconds', 6.006 + 1 / 48000),
                           ('native_source_end_seconds', float('nan'))]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                verify_source_clock(*arguments, audio_clock_evidence={'sound-item': {**evidence, key: value}})
        # Even corroborating audio never grants a whole video-frame allowance.
        self.item['end'] += 1
        with self.assertRaises(ValueError):
            verify_source_clock(*arguments, audio_clock_evidence={'sound-item': evidence})

    def test_real_1799_frame_audio_has_one_shared_sample_endpoint(self):
        duration = Fraction(1440639, 48000)
        evidence = {'file_path': '/Soundtrack.wav', 'media_pool_item_id': 'sound-id',
            'timeline_item_id': 'sound-item', 'sample_rate': 48000, 'sample_frames': 1440639,
            'channels': 2, 'sample_width': 3, 'duration': str(duration), 'file_sha256': 'a' * 64,
            'native_source_start_seconds': 0, 'native_source_end_seconds': 30.0133125}
        arguments = {'path': '/Soundtrack.wav', 'media_id': 'sound-id', 'item_id': 'sound-item',
            'asset_duration': Fraction(9994433, 333000), 'source_start': Fraction(0),
            'source_end': Fraction(1800799, 60000)}
        _verify_audio_end_quantization(evidence, **arguments)
        for endpoint in ('asset_duration', 'source_end'):
            for difference in (Fraction(1, 96000), -Fraction(1, 96000),
                               Fraction(1, 48000), -Fraction(1, 48000), Fraction(1001, 60000)):
                with self.subTest(endpoint=endpoint, difference=difference), self.assertRaises(ValueError):
                    _verify_audio_end_quantization(evidence, **{**arguments, endpoint: duration + difference})

    def test_pcm_sample_clock_reads_payload_and_rejects_truncated_or_linked_media(self):
        path = Path(self.tmp.name).resolve() / 'exact.wav'
        with wave.open(str(path), 'wb') as audio:
            audio.setnchannels(2); audio.setsampwidth(3); audio.setframerate(48000)
            audio.writeframes(b'\x00' * 47 * 6)
        result = pcm_sample_clock(path)
        self.assertEqual(result['sample_frames'], 47)
        self.assertEqual(Fraction(result['duration']), Fraction(47, 48000))
        self.assertEqual(result['sample_width'], 3)
        link = path.with_name('link.wav'); link.symlink_to(path)
        with self.assertRaises(ValueError): pcm_sample_clock(link)
        path.write_bytes(path.read_bytes()[:-6])
        with self.assertRaisesRegex(ValueError, 'truncated'): pcm_sample_clock(path)

    def test_connected_audio_requires_native_identity_ranges_and_complete_coverage(self):
        for field, value in [('media_pool_item_id', 'other'), ('file_path', '/other.wav'),
                             ('file_exists', False), ('start', 216001), ('duration', 359),
                             ('source_start', 1), ('source_end', 359), ('timeline_item_id', '')]:
            with self.subTest(field=field):
                tree, _, _, audio = self.connected_audio();audio[field] = value
                self.xml.write_text(ET.tostring(tree, encoding='unicode'))
                with self.assertRaises(ValueError):self.verify()
        tree, attached, _, _ = self.connected_audio()
        tree.find('.//spine/clip').remove(attached)
        self.xml.write_text(ET.tostring(tree, encoding='unicode'))
        with self.assertRaises(ValueError):self.verify()

    def test_picture_unknown_remote_disabled_or_duplicate_attachments_still_fail(self):
        for change in ['picture', 'unknown', 'remote', 'disabled', 'lane_zero', 'child', 'duplicate', 'too_long']:
            with self.subTest(change=change):
                tree, attached, asset, _ = self.connected_audio()
                if change == 'picture':asset.set('hasVideo', '1')
                elif change == 'unknown':attached.set('ref', 'unknown')
                elif change == 'remote':asset.find('media-rep').set('src', 'file://remote/Soundtrack.wav')
                elif change == 'disabled':attached.set('enabled', '0')
                elif change == 'lane_zero':attached.set('lane', '0')
                elif change == 'child':ET.SubElement(attached, 'video', {'ref': 'a'})
                elif change == 'duplicate':tree.find('.//spine/clip').append(copy.deepcopy(attached))
                else:attached.set('duration', '7/1s')
                self.xml.write_text(ET.tostring(tree, encoding='unicode'))
                with self.assertRaises(ValueError):self.verify()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.xml = Path(self.tmp.name) / 'native.fcpxml'
        self.text = '''<fcpxml version="1.10"><resources>
          <format id="t" frameDuration="1001/60000s"/>
          <asset id="a" start="81081/125s" format="t" hasVideo="1"><media-rep kind="original-media" src="file:///clip.mp4"/></asset>
        </resources><library><event><project><sequence format="t" tcStart="18018/5s" duration="3003/500s"><spine>
          <clip start="649649/1000s" offset="18018/5s" duration="3003/500s"><video ref="a"/></clip>
        </spine></sequence></project></event></library></fcpxml>'''
        self.shots = [{'source_path': '/clip.mp4', 'source_in_seconds': 1, 'source_out_seconds': 7}]
        self.media = {'/clip.mp4': {'id': 'a', 'fps': 59.94, 'frames': '510'}}
        self.item = {'timeline_item_id': 'i', 'media_pool_item_id': 'a', 'start': 216000,
                     'end': 216360, 'duration': 360, 'source_start': 59, 'source_end': 419}
        self.structure = {'start_frame': 216000, 'end_frame': 216360,
                          'tracks': {'video': {'tracks': [{'items': [self.item]}]}}}
        self.native = [{'timeline_item_id': 'i', 'source_start': 59, 'source_end': 419, 'right_offset': 90}]
        self.xml.write_text(self.text)

    def verify(self):
        return verify_source_clock(self.xml, self.shots, self.media, self.structure, 59.94, self.native)

    def test_embedded_timecode_clock_is_exact_without_relaxing_legacy_getters(self):
        qc = self.verify()[0]
        self.assertEqual((qc['source_start'], qc['source_end']), (60, 420))
        self.assertEqual(qc['source_clock']['source_end'], '420')
        with self.assertRaises(DirectResolveError):
            verify_assembly_frames(self.shots, self.media, self.structure, 59.94, self.native)

    def retained_origins(self):
        return verify_source_clock(self.xml, self.shots, self.media, self.structure,
            59.94, self.native, retain_asset_origins=True)

    def test_origin_evidence_preserves_relative_clock_and_native_getters(self):
        before=self.verify()
        inputs=copy.deepcopy((self.shots,self.media,self.structure,self.native))
        result=self.retained_origins()
        origin=result[0]['source_clock'].pop('asset_origin')
        self.assertEqual(result,before)
        self.assertEqual((self.shots,self.media,self.structure,self.native),inputs)
        self.assertEqual(origin,{
            'format':'openmontage-fcpxml-asset-origin-1','asset_id':'a','asset_format_id':'t',
            'source_path':'/clip.mp4','media_pool_item_id':'a','timeline_item_id':'i',
            'asset_start_seconds':'81081/125','clip_start_seconds':'649649/1000',
            'asset_origin_frames':'38880','absolute_clip_start_frames':'38940',
            'source_timecode_inferred':False,'native_gallery_metadata_verified':False})
        self.assertEqual(result[0]['source_clock']['native_getter_projection']['source_start'],59)
        self.assertEqual(result[0]['source_clock']['source_start'],'60')

    def test_fractional_asset_origin_is_retained_without_rounding(self):
        tree=ET.fromstring(self.text)
        asset_start=Fraction(1,3);clip_start=asset_start+Fraction(1001,1000)
        tree.find('.//asset').set('start',str(asset_start)+'s')
        tree.find('.//clip').set('start',str(clip_start)+'s')
        self.xml.write_text(ET.tostring(tree,encoding='unicode'))
        result=self.retained_origins()[0]['source_clock']
        origin=result['asset_origin']
        self.assertEqual(origin['asset_origin_frames'],str(asset_start*Fraction(60000,1001)))
        self.assertEqual(origin['absolute_clip_start_frames'],str(clip_start*Fraction(60000,1001)))
        self.assertEqual(result['source_start'],'60')
        self.assertFalse(origin['source_timecode_inferred'])

    def test_asset_clip_uses_its_own_bound_video_asset(self):
        expected=self.retained_origins()
        tree=ET.fromstring(self.text);clip=tree.find('.//clip')
        clip.tag='asset-clip';clip.set('ref','a');clip.remove(clip.find('video'))
        self.xml.write_text(ET.tostring(tree,encoding='unicode'))
        self.assertEqual(self.retained_origins(),expected)
        clip.set('ref','wrong')
        self.xml.write_text(ET.tostring(tree,encoding='unicode'))
        with self.assertRaisesRegex(ValueError,'video asset'):self.retained_origins()

    def test_origin_retention_does_not_accept_a_changed_cut_or_remote_source(self):
        for tag,key,value in [('asset','start','648/1s'),
                ('media-rep','src','file://remote/clip.mp4'),
                ('format','frameDuration','1/60s')]:
            tree=ET.fromstring(self.text);tree.find('.//'+tag).set(key,value)
            self.xml.write_text(ET.tostring(tree,encoding='unicode'))
            with self.subTest(tag=tag),self.assertRaises(ValueError):self.retained_origins()

    def test_origin_retention_is_explicit_and_does_not_change_default_schema(self):
        self.assertNotIn('asset_origin',self.verify()[0]['source_clock'])
        for flag in [None,0,1,'true',[],{}]:
            with self.subTest(flag=flag),self.assertRaises(ValueError):
                verify_source_clock(self.xml,self.shots,self.media,self.structure,
                    59.94,self.native,retain_asset_origins=flag)

    def test_one_frame_range_tamper_missing_clip_or_wrong_source_is_rejected(self):
        for target, key, value in [('clip', 'start', '38978839/60000s'),
                                  ('clip', 'duration', '359359/60000s'),
                                  ('clip', 'offset', '216001/1s'),
                                  ('clip', 'enabled', '0'),
                                  ('media-rep', 'src', 'file:///wrong.mp4'),
                                  ('media-rep', 'src', 'file://remote/clip.mp4'),
                                  ('format', 'frameDuration', '1/60s')]:
            with self.subTest(target=target, key=key):
                tree = ET.fromstring(self.text); tree.find('.//' + target).set(key, value)
                self.xml.write_text(ET.tostring(tree, encoding='unicode'))
                with self.assertRaises(ValueError): self.verify()
        for addition in ['timeMap', 'clip', 'asset-clip']:
            tree = ET.fromstring(self.text); ET.SubElement(tree.find('.//clip'), addition)
            self.xml.write_text(ET.tostring(tree, encoding='unicode'))
            with self.subTest(addition=addition), self.assertRaises(ValueError): self.verify()

    def test_sixty_fps_duration_has_explicit_rational_timeline_quantization(self):
        tree = ET.fromstring(self.text)
        ET.SubElement(tree.find('resources'), 'format', {'id': 's', 'frameDuration': '1/60s'})
        tree.find('.//asset').set('format', 's'); tree.find('.//asset').set('start', '56645/1s')
        clip = tree.find('.//clip'); clip.set('start', '56653/1s'); clip.set('duration', '359359/60000s')
        tree.find('.//sequence').set('duration', '359359/60000s')
        self.xml.write_text(ET.tostring(tree, encoding='unicode'))
        self.shots[0].update(source_in_seconds=8, source_out_seconds=14)
        self.media['/clip.mp4'].update(fps=60, frames='1802')
        self.item.update(duration=359, end=216359, source_start=480, source_end=839)
        self.structure['end_frame'] = 216359
        self.native[0].update(source_start=480, source_end=839)
        qc = self.verify()[0]
        self.assertEqual(qc['source_clock']['source_end'], '839359/1000')
        self.assertEqual(qc['source_clock']['requested_source_end'], 840)
        self.item['duration'] = 360
        with self.assertRaisesRegex(ValueError, 'layout'): self.verify()

    def test_live_multicamera_failure_export_validates_all_real_ranges(self):
        root = Path(__file__).resolve().parents[1]
        evidence = root / 'work/film-finish-20261012'
        data = evidence / 'mixed-fps-source-comparison.json'
        if not data.exists(): self.skipTest('retained real Resolve evidence unavailable')
        rows = json.loads(data.read_text())['comparisons']
        calls = json.loads((evidence / 'mixed-fps-failure-native-readbacks.json').read_text())
        structure = next(c['result'] for c in calls if c['action'] == 'probe_timeline_structure')
        inventory = next(c['result'] for c in calls if c['action'] == 'phase18a_inventory_snapshot')
        media = {r['file_path']: r for r in inventory['clips']}
        shots = json.loads((root / 'work/openmontage-app-77dd7e898c454e7e8bd8abea3795014b/assembly-plan.json').read_text())['shots']
        native = [{'timeline_item_id': r['structure']['timeline_item_id'], **r['actual']} for r in rows]
        xml = evidence / 'mixed-fps-failed.fcpxml/Info.fcpxml'
        qc = verify_source_clock(xml, shots, media, structure, 59.94, native)
        self.assertEqual(len(qc), 37)
        self.assertEqual(qc[0]['source_end'], 240)
        self.assertEqual(qc[5]['source_clock']['source_end'], '839359/1000')
        self.assertEqual(qc[-1]['actual_duration_frames'], 420)
        retained=verify_source_clock(xml,shots,media,structure,59.94,native,
            retain_asset_origins=True)
        for row in retained:
            origin=row['source_clock'].pop('asset_origin')
            self.assertEqual(origin['timeline_item_id'],row['timeline_item_id'])
            self.assertEqual(Fraction(origin['absolute_clip_start_frames'])-
                Fraction(origin['asset_origin_frames']),Fraction(row['source_clock']['source_start']))
            self.assertFalse(origin['native_gallery_metadata_verified'])
        self.assertEqual(retained,qc)


if __name__ == '__main__': unittest.main()
