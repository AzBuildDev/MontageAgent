"""Whole-media map coordinates and exact offline native content boundaries."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import struct
import unittest
from unittest.mock import patch
from zipfile import ZipFile
from scripts import openmontage_retime as retime
from scripts import openmontage_retime_native as native
from tests import test_openmontage_effects as fixtures


class NativeSpeedTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DissolveFixture()
        self.fixture.setUp()
        f = self.fixture
        self.curve = retime.compile_retimes(f.receipt, f.current, f.candidates, f.media, f.limits,
            [{'cut': 1, 'speed': 0.5}])[0]

    def test_nonzero_origin_maps_the_trim_not_the_start_of_media(self):
        spec = retime.native_timemap_spec(self.curve, 48, 240)
        self.assertEqual(spec['keyframes'], [
            {'recordSec': 2.0, 'sourceSec': 2.0},
            {'recordSec': 3.0, 'sourceSec': 2.5},
            {'recordSec': 10.458333333333334, 'sourceSec': 9.958333333333334}])
        self.assertEqual(spec['nativeIn'], 48)
        self.assertEqual(spec['clipRecordDurationFrames'], 24)
        self.assertFalse(spec['native_source_origin_verified'])

    def test_short_ntsc_ramp_does_not_encode_endpoint_below_its_bound_frame(self):
        from fractions import Fraction
        import math
        curve = copy.deepcopy(self.curve)
        curve.update(source_start_frame=0, source_end_frame=69,
            record_start_frame=216098, record_end_frame=216153,
            timeline_rate={'numerator': 60000, 'denominator': 1001},
            source_rate={'numerator': 60000, 'denominator': 1001}, points=[
                {'record_frame': 0, 'source_offset_frame': {'numerator': 0, 'denominator': 1}},
                {'record_frame': 27, 'source_offset_frame': {'numerator': 13, 'denominator': 1}},
                {'record_frame': 55, 'source_offset_frame': {'numerator': 69, 'denominator': 1}}])
        unchanged = copy.deepcopy(curve)
        spec = retime.native_timemap_spec(curve, 0, 240)
        rate = Fraction(60000, 1001)
        nearest = float(Fraction(69) / rate)
        self.assertLess(nearest * float(rate), 69)
        self.assertEqual(spec['keyframes'][1]['sourceSec'], math.nextafter(nearest, math.inf))
        self.assertEqual(int(spec['keyframes'][1]['sourceSec'] * float(rate)), 69)
        self.assertEqual(spec['keyframes'][1]['recordSec'], float(Fraction(55) / rate))
        self.assertEqual(curve, unchanged)
        legacy = copy.deepcopy(curve)
        legacy.pop('native_source_endpoint_encoding')
        self.assertEqual(retime.native_timemap_spec(legacy, 0, 240)['keyframes'][1]['sourceSec'], nearest)
        self.assertEqual(spec['keyframes'][0], retime.native_timemap_spec(legacy, 0, 240)['keyframes'][0])
        self.assertEqual(spec['keyframes'][-1], retime.native_timemap_spec(legacy, 0, 240)['keyframes'][-1])
        curve['native_source_endpoint_encoding'] = 'unknown'
        with self.assertRaisesRegex(ValueError, 'source-endpoint encoding'):
            retime.native_timemap_spec(curve, 0, 240)

    def test_source_seconds_adjust_only_roundoff_and_preserve_frame_scale(self):
        from fractions import Fraction
        import math
        for rate in (Fraction(24), Fraction(30), Fraction(24000, 1001),
                Fraction(30000, 1001), Fraction(60000, 1001)):
            for frame in (Fraction(0), Fraction(13), Fraction(49), Fraction(69), Fraction(300),
                    Fraction(600), Fraction(60000), Fraction(107, 2)):
                nearest = float(frame / rate)
                actual = retime._native_source_seconds(frame, rate)
                with self.subTest(rate=rate, frame=frame):
                    expected = math.nextafter(nearest, math.inf) if nearest * float(rate) < float(frame) else nearest
                    self.assertEqual(actual, expected)
                    self.assertGreaterEqual(actual * float(rate), float(frame))
                    self.assertLessEqual(actual - nearest, math.ulp(nearest))
                    self.assertEqual(math.floor(actual * float(rate)), math.floor(frame))

    def test_ntsc_trim_origin_preserves_exact_source_frame_and_legacy_maps(self):
        from fractions import Fraction
        import math
        curve = copy.deepcopy(self.curve)
        curve.update(source_start_frame=330, source_end_frame=555,
            record_start_frame=216180, record_end_frame=216360,
            timeline_rate={'numerator': 60000, 'denominator': 1001},
            source_rate={'numerator': 60000, 'denominator': 1001}, points=[
                {'record_frame': 0, 'source_offset_frame': {'numerator': 0, 'denominator': 1}},
                {'record_frame': 90, 'source_offset_frame': {'numerator': 45, 'denominator': 1}},
                {'record_frame': 180, 'source_offset_frame': {'numerator': 225, 'denominator': 1}}])
        before = copy.deepcopy(curve)
        spec = retime.native_timemap_spec(curve, 330, 846)
        rate = Fraction(60000, 1001)
        nearest = float(Fraction(330) / rate)
        self.assertLess(nearest * float(rate), 330)
        self.assertEqual(spec['keyframes'][0]['recordSec'], nearest)
        self.assertEqual(spec['keyframes'][0]['sourceSec'], math.nextafter(nearest, math.inf))
        self.assertEqual(int(spec['keyframes'][0]['sourceSec'] * float(rate)), 330)
        self.assertEqual(curve, before)
        v1 = {**curve, 'native_source_endpoint_encoding': retime.SOURCE_ENDPOINT_ENCODING}
        legacy = copy.deepcopy(curve)
        legacy.pop('native_source_endpoint_encoding')
        for old in (v1, legacy):
            archived = retime.native_timemap_spec(old, 330, 846)
            self.assertEqual(archived['keyframes'][0], {'recordSec': nearest, 'sourceSec': nearest})
            self.assertEqual(archived['keyframes'][1], spec['keyframes'][1])
            self.assertEqual(archived['keyframes'][-1], spec['keyframes'][-1])
        self.assertEqual(retime.native_timemap_spec(v1, 330, 846)['keyframes'][2], spec['keyframes'][2])

    def test_new_compiler_selects_origin_endpoint_encoding_without_changing_ranges(self):
        self.assertEqual(self.curve['native_source_endpoint_encoding'], retime.SOURCE_ORIGIN_ENDPOINT_ENCODING)
        self.assertEqual((self.curve['source_start_frame'], self.curve['source_end_frame']), (48, 60))

    def test_both_ntsc_trim_bounds_align_without_changing_record_origin_or_interior(self):
        from fractions import Fraction
        import math
        rate = Fraction(60000, 1001)
        curve = {**copy.deepcopy(self.curve), 'source_start_frame': 330, 'source_end_frame': 391,
            'timeline_rate': {'numerator': 24, 'denominator': 1},
            'source_rate': {'numerator': 60000, 'denominator': 1001}, 'points': [
                {'record_frame': 0, 'source_offset_frame': {'numerator': 0, 'denominator': 1}},
                {'record_frame': 12, 'source_offset_frame': {'numerator': 30, 'denominator': 1}},
                {'record_frame': 24, 'source_offset_frame': {'numerator': 61, 'denominator': 1}}]}
        original = copy.deepcopy(curve)
        variants = []
        for encoding in (None, retime.SOURCE_ENDPOINT_ENCODING, retime.SOURCE_ORIGIN_ENDPOINT_ENCODING):
            value = copy.deepcopy(curve)
            if encoding is None:
                value.pop('native_source_endpoint_encoding')
            else:
                value['native_source_endpoint_encoding'] = encoding
            variants.append(retime.native_timemap_spec(value, 48, 846))
        legacy, v1, v2 = variants
        for position, frame in ((0, 330), (2, 391)):
            nearest = float(Fraction(frame) / rate)
            self.assertLess(nearest * float(rate), frame)
            self.assertEqual(legacy['keyframes'][position]['sourceSec'], nearest)
            self.assertEqual(v2['keyframes'][position]['sourceSec'], math.nextafter(nearest, math.inf))
            self.assertEqual(int(v2['keyframes'][position]['sourceSec'] * float(rate)), frame)
        self.assertEqual(v1['keyframes'][0], legacy['keyframes'][0])
        self.assertEqual(v1['keyframes'][2], v2['keyframes'][2])
        for spec in variants:
            self.assertEqual(spec['keyframes'][0]['recordSec'], 2.0)
            self.assertEqual(spec['keyframes'][1], {'recordSec': 2.5, 'sourceSec': float(Fraction(360) / rate)})
            self.assertEqual(spec['keyframes'][-1], legacy['keyframes'][-1])
            self.assertEqual([point['recordSec'] for point in spec['keyframes']],
                [point['recordSec'] for point in legacy['keyframes']])
        self.assertEqual(curve, original)

    def test_exact_integer_origin_and_endpoint_need_no_encoding_adjustment(self):
        legacy = copy.deepcopy(self.curve)
        legacy.pop('native_source_endpoint_encoding')
        expected = retime.native_timemap_spec(legacy, 48, 240)
        for encoding in (retime.SOURCE_ENDPOINT_ENCODING, retime.SOURCE_ORIGIN_ENDPOINT_ENCODING):
            self.assertEqual(retime.native_timemap_spec({**legacy, 'native_source_endpoint_encoding': encoding}, 48, 240), expected)

    def test_fractional_ntsc_trim_endpoint_is_not_rounded_to_sdk_exclusive_end(self):
        from fractions import Fraction
        curve = {**copy.deepcopy(self.curve), 'source_start_frame': 48, 'source_end_frame': 64,
            'source_rate': {'numerator': 30000, 'denominator': 1001}, 'points': [
                {'record_frame': 0, 'source_offset_frame': {'numerator': 0, 'denominator': 1}},
                {'record_frame': 24, 'source_offset_frame': {'numerator': 153, 'denominator': 10}}]}
        spec = retime.native_timemap_spec(curve, 48, 240)
        self.assertEqual(spec['keyframes'][1]['sourceSec'], retime._native_source_seconds(Fraction(633, 10), Fraction(30000, 1001)))
        self.assertNotEqual(spec['keyframes'][1]['sourceSec'], float(Fraction(64) / Fraction(30000, 1001)))

    def test_integer_physical_half_open_end_does_not_add_eof_tail(self):
        curve = {**copy.deepcopy(self.curve), 'source_start_frame': 48, 'source_end_frame': 240,
            'points': [{'record_frame': 0, 'source_offset_frame': {'numerator': 0, 'denominator': 1}},
                {'record_frame': 24, 'source_offset_frame': {'numerator': 192, 'denominator': 1}}]}
        for encoding in (None, retime.SOURCE_ENDPOINT_ENCODING, retime.SOURCE_ORIGIN_ENDPOINT_ENCODING):
            value = copy.deepcopy(curve)
            if encoding is None:
                value.pop('native_source_endpoint_encoding')
            else:
                value['native_source_endpoint_encoding'] = encoding
            spec = retime.native_timemap_spec(value, 48, 240)
            self.assertEqual(len(spec['keyframes']), 2)
            self.assertEqual(spec['keyframes'][-1], {'recordSec': 3.0, 'sourceSec': 10.0})
            self.assertEqual(spec['sourceDurationSec'], 239 / 24)

    def test_zero_origin_does_not_encode_duplicate_zero_keyframes(self):
        curve = copy.deepcopy(self.curve)
        curve['source_start_frame'] = 0
        curve['source_end_frame'] = 12
        spec = retime.native_timemap_spec(curve, 0, 240)
        self.assertEqual(spec['keyframes'][0], {'recordSec': 1.0, 'sourceSec': 0.5})
        self.assertTrue(all(row['recordSec'] > 0 for row in spec['keyframes']))

    def test_mixed_rate_uses_native_timeline_in_not_source_frame_in(self):
        curve = copy.deepcopy(self.curve)
        curve.update(timeline_rate={'numerator': 24, 'denominator': 1},
                     source_rate={'numerator': 30, 'denominator': 1}, source_start_frame=60)
        spec = retime.native_timemap_spec(curve, 48, 240)
        self.assertEqual(spec['keyframes'][0], {'recordSec': 2.0, 'sourceSec': 2.0})
        self.assertEqual(spec['keyframes'][1], {'recordSec': 3.0, 'sourceSec': 2.4})

    def test_origin_and_physical_range_must_exist(self):
        for in_frame, frames in ((0, 240), (-1, 240), (True, 240), (48, 59), (48, 0)):
            with self.subTest(native_in=in_frame, frames=frames), self.assertRaises(ValueError):
                retime.native_timemap_spec(self.curve, in_frame, frames)

    def test_tail_is_not_appended_backwards_at_last_visible_source_frame(self):
        curve = copy.deepcopy(self.curve)
        curve['points'][-1]['source_offset_frame'] = {'numerator': 12, 'denominator': 1}
        spec = retime.native_timemap_spec(curve, 48, 61)
        self.assertEqual(len(spec['keyframes']), 2)
        self.assertEqual(spec['sourceDurationSec'], 2.5)

    def test_actual_existing_advanced_codec_build_and_decode(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('Node is required for actual native speed codec')
        root = Path(__file__).resolve().parents[1]
        spec = retime.native_timemap_spec(self.curve, 48, 240)
        spec['uniqueId'] = 'speed-test'
        with patch.object(native.Path, 'read_text', return_value=json.dumps(
                {'mcpServers': {'davinci-resolve-advanced': {'command': node}}})):
            value, = native.codec_maps(root, [spec])
            decoded, = native.codec_maps(root, [{'hex': value['hex']}])
        self.assertEqual(decoded['form'], 'retimed')
        self.assertEqual(decoded['keyframes'], spec['keyframes'])
        self.assertEqual(decoded['sourceDurationSec'], spec['sourceDurationSec'])

    def test_resolve21_compressed_explicit_zero_point_uses_existing_codec(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('Node is required for actual native speed codec')
        root = Path(__file__).resolve().parents[1]
        # The tiny native curve captured from the actual independent Resolve21
        # import; no media, database, machine path or credentials in this fixture.
        compressed = '8128b52ffd205265020024040a000a120985eb51b81e051440110a1209ba490c022b071c4011a01a2fdd240618400a1209f853e3a59b042224400a1209ce3e7c865d312a40115bd6ea98e0312c4002002e451c124509'
        program = '''const dict=require(process.argv[1]),codec=require(process.argv[2]);
const bytes=codec.buildTimemap({keyframes:[{recordSec:1,sourceSec:1}],sourceDurationSec:14.097416666666666,
recordDurationSec:13.096416666666666,uniqueId:'fixture'});
const parsed=dict.decodeKeyedDict(bytes);
parsed.entries.find(row=>row.key==='KeyframesBA').value=process.argv[3];
const project=dict.encodeKeyedDict(parsed).toString('hex');
parsed.entries=parsed.entries.filter(row=>row.key!=='YMin');
parsed.entries.find(row=>row.key==='YMax').value=parsed.entries.find(row=>row.key==='LastValidYOffset').value;
process.stdout.write(JSON.stringify([project,dict.encodeKeyedDict(parsed).toString('hex')]));'''
        folder = root / 'vendor/davinci-resolve-mcp/resolve-advanced/vendor/drp-format'
        hex_value = subprocess.run([node, '-e', program, str(folder/'keyed-dict.js'),
            str(folder/'media-timemap.js'),compressed],text=True,capture_output=True,check=True,timeout=20).stdout
        with patch.object(native.Path,'read_text',return_value=json.dumps(
                {'mcpServers':{'davinci-resolve-advanced':{'command':node}}})):
            values = native.codec_maps(root,[{'hex':value} for value in json.loads(hex_value)])
        self.assertEqual([value['nativeDictionaryForm'] for value in values], ['project', 'timeline_export'])
        for decoded in values:
            self.assertTrue(decoded['nativeKeyframesCompressed'])
            self.assertTrue(decoded['nativeDictionaryAndCurveRoundTrip'])
            self.assertEqual(decoded['keyframes'], [
                {'recordSec':5.005,'sourceSec':5.005}, {'recordSec':7.007,'sourceSec':6.006},
                {'recordSec':9.009,'sourceSec':10.01},
                {'recordSec':13.096416666666666,'sourceSec':14.097416666666666}])

    def _timeline_export_dictionary(self, mutation='none'):
        node = shutil.which('node')
        if node is None:
            self.skipTest('Node is required for actual native speed codec')
        root = Path(__file__).resolve().parents[1]
        folder = root / 'vendor/davinci-resolve-mcp/resolve-advanced/vendor/drp-format'
        spec = retime.native_timemap_spec(self.curve, 48, 240)
        spec['uniqueId'] = 'timeline-export-fixture'
        program = '''const dict=require(process.argv[1]),codec=require(process.argv[2]);
const parsed=dict.decodeKeyedDict(codec.buildTimemap(JSON.parse(process.argv[3])));
parsed.entries=parsed.entries.filter(row=>row.key!=='YMin');
const get=key=>parsed.entries.find(row=>row.key===key);
get('YMax').value=get('LastValidYOffset').value;
switch(process.argv[4]) {
case 'bad-ymax': get('YMax').value+=1; break;
case 'missing-xmax': parsed.entries=parsed.entries.filter(row=>row.key!=='XMax'); break;
case 'unknown': parsed.entries.push({key:'Other',type:dict.T_DOUBLE,subType:0,value:0}); break;
case 'duplicate': parsed.entries.push({...get('YMax')}); break;
case 'type': get('YMax').type=dict.T_INT32; break;
case 'subtype': get('YMax').subType=1; break;
case 'project-bounds': parsed.entries.push({key:'YMin',type:dict.T_DOUBLE,subType:0,value:-1}); break;
}
process.stdout.write(dict.encodeKeyedDict(parsed).toString('hex'));'''
        value = subprocess.run([node, '-e', program, str(folder/'keyed-dict.js'),
            str(folder/'media-timemap.js'), json.dumps(spec), mutation],
            text=True, capture_output=True, check=True, timeout=20).stdout
        return root, node, spec, value

    def test_resolve21_timeline_export_dictionary_preserves_exact_curve(self):
        root, node, spec, value = self._timeline_export_dictionary()
        with patch.object(native.Path, 'read_text', return_value=json.dumps(
                {'mcpServers': {'davinci-resolve-advanced': {'command': node}}})):
            decoded, = native.codec_maps(root, [{'hex': value}])
        self.assertEqual(decoded['nativeDictionaryForm'], 'timeline_export')
        self.assertTrue(decoded['nativeDictionaryAndCurveRoundTrip'])
        self.assertEqual(decoded['keyframes'], spec['keyframes'])
        self.assertEqual(decoded['sourceDurationSec'], spec['sourceDurationSec'])
        self.assertEqual(decoded['recordDurationSec'], spec['recordDurationSec'])

    def test_timeline_export_dictionary_does_not_accept_unknown_or_mixed_fields(self):
        for mutation in ('bad-ymax', 'missing-xmax', 'unknown', 'duplicate', 'type', 'subtype', 'project-bounds'):
            with self.subTest(mutation=mutation):
                root, node, _, value = self._timeline_export_dictionary(mutation)
                with patch.object(native.Path, 'read_text', return_value=json.dumps(
                        {'mcpServers': {'davinci-resolve-advanced': {'command': node}}})):
                    with self.assertRaisesRegex(ValueError, 'Unsupported native speed'):
                        native.codec_maps(root, [{'hex': value}])

    def test_only_requested_speed_map_changes_in_archive(self):
        fixture = fixtures.DissolveArchiveTests()
        fixture.setUp()
        try:
            xml = fixture.xml.replace('<EffectFiltersBA>', '<MediaTimemapBA>02</MediaTimemapBA><EffectFiltersBA>')
            fixture.write_archive(fixture.original, xml)
            sequence = {**copy.deepcopy(fixture.sequence),
                'live_to_exported_item_ids': {r['id']: r['id'] for r in fixture.items}}
            actual_entry = sequence['entry']
            # This author consumes a timeline export, not a multi-sequence DRP.
            with ZipFile(fixture.original,'w') as archive:
                archive.writestr(actual_entry,xml)
                archive.writestr('Gallery.xml','unchanged-gallery')
            values = [[{'form': 'identity','type':2,'seconds':[239/24]}] * 3, [{'hex': 'native-map', 'keyframes':
                retime.native_timemap_spec(self.curve, 48, 240)['keyframes']}]]
            with patch.object(native, 'codec_maps', side_effect=values):
                result = native.author_native_retimes(fixture.root, fixture.original, fixture.target,
                    sequence, [self.curve], self.fixture.media)
            self.assertTrue(result['offline_verification']['all_other_native_content_unchanged'])
            with self.assertRaisesRegex(ValueError, 'new output'):
                native.author_native_retimes(fixture.root, fixture.original, fixture.target,
                    sequence, [self.curve], self.fixture.media)
            for bad in (xml.replace('<In>48</In>','<In>49</In>',1),
                        xml.replace('/local/2.mov','/local/other.mov',1)):
                with ZipFile(fixture.original,'w') as archive:
                    archive.writestr(actual_entry,bad)
                    archive.writestr('Gallery.xml','unchanged-gallery')
                with self.assertRaisesRegex(ValueError,'exported clip bindings changed'):
                    native.author_native_retimes(fixture.root,fixture.original,fixture.root/'New.drt',
                        sequence,[self.curve],self.fixture.media)
            with ZipFile(fixture.original,'w') as archive:
                archive.writestr(actual_entry,xml)
                archive.writestr('Gallery.xml','unchanged-gallery')
            with ZipFile(fixture.target) as archive:
                changed = archive.read(actual_entry).decode()
            for bad in (changed.replace('existing-grade-and-effects', 'wrong-grade', 1),
                        changed.replace('<In>48</In>', '<In>0</In>', 1),
                        changed.replace('<Start>100</Start>', '<Start>101</Start>', 1),
                        changed.replace('original-audio', 'changed-audio', 1),
                        changed.replace('<Start>100</Start>','\n<Start>100</Start>',1),
                        changed.replace('native-map','different-map',1)):
                fixture.write_archive(fixture.target, bad)
                with self.assertRaises(ValueError):
                    native.verify_authored_retimes(fixture.original, fixture.target, sequence, result['bindings'])
            fixture.write_archive(fixture.target,changed,**{'Gallery.xml':b'changed-gallery'})
            with self.assertRaisesRegex(ValueError,'other archive entries'):
                native.verify_authored_retimes(fixture.original,fixture.target,sequence,result['bindings'])
        finally:
            fixture.doCleanups()

    def test_real_author_rejects_noncanonical_identity_and_unknown_sequence_shapes(self):
        node=shutil.which('node')
        if node is None:
            self.skipTest('Node is required for actual native speed author')
        fixture=fixtures.DissolveArchiveTests()
        fixture.setUp()
        try:
            folder=Path(__file__).resolve().parents[1]
            identity=(b'\x02'+struct.pack('>d',239/24)).hex()
            xml=fixture.xml.replace('<EffectFiltersBA>',f'<MediaTimemapBA>{identity}</MediaTimemapBA><EffectFiltersBA>')
            sequence={**fixture.sequence,'live_to_exported_item_ids':{r['id']:r['id'] for r in fixture.items}}
            def write(value,extra=False):
                with ZipFile(fixture.original,'w') as archive:
                    archive.writestr(sequence['entry'],value)
                    if extra: archive.writestr('SeqContainer/extra.xml','<Sm2SequenceContainer DbId="extra"/>')
            write(xml)
            config={'mcpServers':{'davinci-resolve-advanced':{'command':node}}}
            real_codec=native.codec_maps
            def codec(_workspace,rows):
                with patch.object(native.Path,'read_text',return_value=json.dumps(config)):
                    return real_codec(folder,rows)
            with patch.object(native,'codec_maps',side_effect=codec):
                result=native.author_native_retimes(folder,fixture.original,fixture.target,sequence,
                    [self.curve],self.fixture.media)
                decoded,=codec(folder,[{'hex':result['bindings'][0]['new_hex']}])
                self.assertEqual(decoded['keyframes'],result['bindings'][0]['spec']['keyframes'])
                proof = native.verify_prepared_retimes(folder, fixture.original, fixture.target,
                    sequence, [self.curve], self.fixture.media, result['bindings'])
                self.assertFalse(proof['native_import_verified'])
                for key, value in (('nativeIn', 0), ('keyframes', []), ('sourceStartFrame', 0)):
                    forged = copy.deepcopy(result['bindings'])
                    forged[0]['spec'][key] = value
                    with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'current curve'):
                        native.verify_prepared_retimes(folder, fixture.original, fixture.target,
                            sequence, [self.curve], self.fixture.media, forged)
                forged = copy.deepcopy(result['bindings'])
                forged[0]['cut'] = 2
                with self.assertRaisesRegex(ValueError, 'requested cuts'):
                    native.verify_prepared_retimes(folder, fixture.original, fixture.target,
                        sequence, [self.curve], self.fixture.media, forged)
                for bad in (xml.replace(identity,'020000000000000000',1),
                    xml.replace('Sm2SequenceContainer','UnexpectedContainer'),
                    xml.replace('</Sm2TiVideoClip></Element>','</Sm2TiVideoClip><Sm2TiGenerator/></Element>',1)):
                    write(bad)
                    with self.assertRaises(ValueError):
                        native.author_native_retimes(folder,fixture.original,fixture.root/'Rejected.drt',sequence,
                            [self.curve],self.fixture.media)
                write(xml,extra=True)
                with self.assertRaisesRegex(ValueError,'one exported sequence'):
                    native.author_native_retimes(folder,fixture.original,fixture.root/'Rejected.drt',sequence,
                        [self.curve],self.fixture.media)
        finally:
            fixture.doCleanups()
