import hashlib
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import openmontage_dji_color as dji
from scripts.source_color_registry import DJI_MAVIC_4_PRO_DLOG, TARGET_PIPELINE, technical_source_recipe


class DjIPixelAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.recipe = technical_source_recipe(DJI_MAVIC_4_PRO_DLOG, target_pipeline=TARGET_PIPELINE)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg required')
    def test_checks_real_pixels_and_rejects_bypass_and_double_conversion(self):
        lut = b'LUT_3D_SIZE 2\n' + b''.join(f'{r/2} {g/2} {b/2}\n'.encode()
            for b in (0, 1) for g in (0, 1) for r in (0, 1))
        with TemporaryDirectory() as root:
            before, corrected, double = [Path(root).resolve() / f'{name}.png' for name in ('before', 'once', 'twice')]
            for path, gray in zip((before, corrected, double), (184, 92, 46), strict=True):
                image = b'P6\n32 18\n255\n' + bytes([gray]) * (32 * 18 * 3)
                subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'ppm_pipe', '-i', 'pipe:0',
                                '-threads', '1', '-frames:v', '1', str(path)], input=image, check=True)
            with patch.object(dji, 'verified_dji_lut', return_value=lut):
                good = dji.verify_pixels(self.recipe, before, corrected)
                self.assertLessEqual(good['worst_rgb_channel_mae'], 2)
                self.assertEqual(good['after_sha256'], hashlib.sha256(corrected.read_bytes()).hexdigest())
                for invalid in (before, double):
                    with self.subTest(invalid=invalid.name), self.assertRaisesRegex(ValueError, 'output pixels'):
                        dji.verify_pixels(self.recipe, before, invalid)

    def test_publication_rejects_unbound_or_missing_pixel_evidence(self):
        before, after = 'original.png', 'converted.png'
        outputs = {before: 'b'*64, after: 'a'*64}
        proof = {'cut_index': 1, 'record_frame': 4, 'before_path': before, 'after_path': after,
                 'before_sha256': outputs[before], 'after_sha256': outputs[after],
                 'lut_sha256': self.recipe['lut_sha256'], 'worst_rgb_channel_mae': .7,
                 'bypass_worst_rgb_channel_mae': 14}
        cuts = [{'cut_index': 1, 'recipe': self.recipe}]
        frames = [{'cut_index': 1, 'record_frame': i, 'path': p}
                  for i, p in [(0, 'head'), (4, after), (7, 'tail')]]
        operation = {'technical_pixel_verification': [proof]}
        dji.require_technical_pixel_proofs(operation, cuts, frames, [before], outputs)
        for mutation in ({'record_frame': 5}, {'before_sha256': 'f'*64}, {'worst_rgb_channel_mae': True},
                         {'worst_rgb_channel_mae': float('nan')}, {'bypass_worst_rgb_channel_mae': 0}):
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, 'exact native cut'):
                dji.require_technical_pixel_proofs({'technical_pixel_verification': [{**proof, **mutation}]},
                    cuts, frames, [before], outputs)
        with self.assertRaisesRegex(ValueError, 'one DJI pixel proof'):
            dji.require_technical_pixel_proofs({}, cuts, frames, [before], outputs)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg required')
    def test_encoded_delivery_must_match_the_approved_resolve_frame(self):
        with TemporaryDirectory() as root:
            job = Path(root).resolve()
            reference = job / 'frame.png'
            expected = 91
            header = b'P6\n32 18\n255\n'
            image = header + bytes([expected]) * (32 * 18 * 3)
            ffmpeg = ['ffmpeg', '-nostdin', '-v', 'error']
            subprocess.run(ffmpeg + ['-f', 'ppm_pipe', '-i', 'pipe:0', '-threads', '1',
                                    '-frames:v', '1', str(reference)], input=image, check=True)
            items = [{'id': 'cut', 'start': 90000, 'end': 90001}]
            picture = {'candidates': [{'timeline_item_id': 'cut', 'frames': [
                {'absolute_path': str(reference), 'record_frame': 90000},
            ]}]}
            for index, gray in enumerate((expected, 184)):
                output = job / f'output-{index}.mp4'
                subprocess.run(ffmpeg + ['-f', 'ppm_pipe', '-i', 'pipe:0', '-frames:v', '1',
                    '-vf', 'scale=out_color_matrix=bt709', '-pix_fmt', 'yuv420p', '-colorspace', 'bt709',
                    '-c:v', 'mpeg4', str(output)], input=header + bytes([gray]) * (32 * 18 * 3), check=True)
                if index:
                    with self.assertRaisesRegex(ValueError, 'differs from the approved Resolve color'):
                        dji.verify_sdr_delivery_pixels(output, job, items, picture)
                else:
                    proof = dji.verify_sdr_delivery_pixels(output, job, items, picture)
                    self.assertEqual(proof['samples'][0]['record_frame'], 90000)
                    self.assertLessEqual(proof['samples'][0]['worst_rgb_channel_mae'], 2)
