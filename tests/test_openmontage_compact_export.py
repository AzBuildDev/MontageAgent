from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from scripts.macos_app_bridge import BlueprintError, _openmontage_finishing_intent
from scripts.openmontage_compact_export import _check_export, _check_export_pixels


class CompactExportTests(unittest.TestCase):
    def test_new_preferences_are_validated_without_changing_old_briefs(self):
        intent = {"film_type": "旅行", "evidence_cuts": [1], "creative_direction": "自然光",
                  "delivery": "dolby_vision"}

        def load(**fields):
            return _openmontage_finishing_intent(
                {"brief": {"metadata": {"montage_finishing": {**intent, **fields}}}}, 1)

        self.assertEqual(load(), intent)
        self.assertEqual(load(timeline_frame_rate="25", export_format="hevc")["timeline_frame_rate"], "25")
        self.assertEqual(load(timeline_frame_rate="source", export_format="prores")["export_format"], "prores")
        for fields in ({"timeline_frame_rate": 25}, {"timeline_frame_rate": "32"},
                       {"export_format": "h264"}, {"delivery": "sdr", "export_format": "prores"}):
            with self.subTest(fields=fields), self.assertRaises(BlueprintError):
                load(**fields)

    def test_hdr_delivery_rejects_clock_color_and_audio_changes(self):
        source = {"codec_name": "prores", "width": 1920, "height": 1080, "nb_frames": "2699",
                  "avg_frame_rate": "60000/1001"}
        audio = {"codec_name": "pcm_s24le", "channels": 2}
        video = {**source, "codec_name": "hevc", "pix_fmt": "yuv420p10le", "color_primaries": "bt2020",
                 "color_transfer": "smpte2084", "color_space": "bt2020nc"}
        encoded_audio = {**audio, "codec_name": "aac"}
        before = (source, audio, 45.028)
        self.assertEqual(_check_export(before, (video, encoded_audio, 45.029), hdr=True), "60000/1001")
        for changed in ({**video, "avg_frame_rate": "30/1"}, {**video, "nb_frames": "2698"},
                        {**video, "color_transfer": "bt709"}, {**video, "pix_fmt": "yuv420p"}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                _check_export(before, (changed, encoded_audio, 45.029), hdr=True)
        with self.assertRaises(ValueError):
            _check_export(before, (video, {**encoded_audio, "channels": 1}, 45.029), hdr=True)
        with self.assertRaises(ValueError):
            _check_export(before, (video, None, 45.029), hdr=True)
        self.assertEqual(_check_export((source, None, 45.028), (video, None, 45.029), hdr=True), "60000/1001")

    def test_only_independently_verified_aac_padding_accounts_for_duration_difference(self):
        source = {"codec_name": "h264", "width": 1920, "height": 1080, "nb_frames": "750",
                  "avg_frame_rate": "25/1", "duration": "30.000000"}
        audio = {"codec_name": "aac", "channels": 2}
        video = {**source, "codec_name": "hevc", "pix_fmt": "yuv420p", "color_primaries": "bt709",
                 "color_transfer": "bt709", "color_space": "bt709"}
        before = (source, audio, 30.080)
        compact = (video, audio, 30.036)
        self.assertEqual(_check_export(before, compact, hdr=False, verified_aac_padding=.044), "25")
        for target, padding in ((compact, 0), ((video, audio, 29.8), .044),
                                (({**video, "duration": "29.960000"}, audio, 30.036), .044)):
            with self.subTest(target=target, padding=padding), self.assertRaises(ValueError):
                _check_export(before, target, hdr=False, verified_aac_padding=padding)
        with self.assertRaisesRegex(ValueError, "Rec.709"):
            _check_export(before, ({**video, "color_transfer": "unknown"}, audio, 30.036),
                          hdr=False, verified_aac_padding=.044)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg")
    def test_pixel_check_detects_single_wrong_frame_with_same_clock(self):
        with TemporaryDirectory() as folder:
            reference = Path(folder) / "reference.mkv"
            changed = Path(folder) / "changed.mkv"
            command = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                       "testsrc2=size=192x108:rate=25:duration=0.16", "-c:v", "ffv1"]
            subprocess.run([*command, str(reference)], check=True)
            subprocess.run([*command, "-vf", "eq=brightness=0.2:enable='eq(n,2)'", str(changed)], check=True)
            result = _check_export_pixels(reference, reference, hdr=False, rate="25", frame_count=4)
            self.assertEqual(result["compared_frames"], 4)
            self.assertEqual(result["maximum_plane_mse_8bit"], {"mse_y": 0, "mse_u": 0, "mse_v": 0})
            with self.assertRaisesRegex(ValueError, "第 3 帧"):
                _check_export_pixels(reference, changed, hdr=False, rate="25", frame_count=4)
            with self.assertRaisesRegex(ValueError, "帧数"):
                _check_export_pixels(reference, reference, hdr=False, rate="25", frame_count=5)
