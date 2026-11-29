import copy
import unittest
import tempfile
import sys
import os
import struct
from pathlib import Path
from unittest.mock import patch

from scripts.openmontage_source_color import classify_source_color, DOLBY_TARGET, SDR_TARGET
from scripts.openmontage_source_color import collect_source_color, _run_json, _embedded_capture, _fingerprint, _dji_capture_metadata


def box(kind, payload):
    return struct.pack(">I4s", len(payload)+8, kind)+payload


def movie(xml=None):
    result = box(b"ftyp", b"XAVC"+b"\0"*4) + box(b"mdat", b"do not scan this")
    if xml is not None:
        result += box(b"meta", b"\0"*4 + box(b"hdlr", b"handler") + box(b"xml ", b"\0"*4+xml))
    return result


def sony_xml(items=None):
    items = items if items is not None else '<Item name="CaptureGammaEquation" value="s-log3-cine"/><Item name="CaptureColorPrimaries" value="s-gamut3-cine"/>'
    return ('<NonRealTimeMeta xmlns="urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.20"><AcquisitionRecord><Group name="CameraUnitMetadataSet">'+items+'</Group></AcquisitionRecord></NonRealTimeMeta>').encode()


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "local.mov"
        self.path.write_bytes(movie())

    def test_dji_capture_mode_overrides_rec709_container_only_with_sidecar_evidence(self):
        probe = dict.fromkeys(('color_space','color_transfer','color_primaries'),'bt709')
        encoder = 'DJI Mavic4 Pro L3B'
        sidecar = self.path.with_suffix('.SRT')

        def classify(device):
            return classify_source_color({'probe':probe, 'dji_capture':_dji_capture_metadata(self.path,device)},
                                         target_pipeline=SDR_TARGET)['profile']

        with self.assertRaisesRegex(ValueError,'录制色彩模式待核对'):
            classify(encoder)
        sidecar.write_text('[color_md: d_log]')
        self.assertEqual(classify(encoder),'dji_mavic_4_pro_dlog')
        with self.assertRaisesRegex(ValueError,'录制色彩模式与支持的素材证据不一致'):
            classify('DJI Air3s')
        sidecar.write_text('[color_md: dlog_m]')
        self.assertEqual(classify('DJI Air3s'),'dji_air_3s_dlog_m')
        sidecar.write_text('[color_md: default]')
        self.assertEqual(classify(encoder),'tagged_rec709')
        sidecar.write_text('[color_md: d_log]\n[color_md: default]')
        with self.assertRaisesRegex(ValueError,'录制色彩模式待核对'):
            classify(encoder)

    def test_dji_hdr_tags_cannot_bypass_capture_mode_evidence(self):
        probe = {"color_space": "bt2020nc", "color_primaries": "bt2020", "color_transfer": "arib-std-b67"}
        sidecar = self.path.with_suffix('.SRT')

        def classify(target):
            evidence = {"probe": probe, "dji_capture": _dji_capture_metadata(self.path, "DJI Air3s")}
            return classify_source_color(evidence, target_pipeline=target)

        with self.assertRaisesRegex(ValueError, "录制色彩模式待核对"):
            classify(DOLBY_TARGET)
        for mode in ("default", "dlog_m"):
            with self.subTest(mode=mode):
                sidecar.write_text(f"[color_md: {mode}]")
                with self.assertRaisesRegex(ValueError, "录制色彩模式与支持的素材证据不一致"):
                    classify(DOLBY_TARGET)
        sidecar.write_text("[color_md: hlg]")
        self.assertEqual(classify(DOLBY_TARGET)["normalization"], "verify_hlg_to_pq_mapping")
        self.assertEqual(classify(SDR_TARGET)["profile"], "tagged_rec2100_hlg")
        self.assertFalse(classify(SDR_TARGET)["cst_mapping_verified"])
        self.assertEqual(classify(SDR_TARGET)["evidence_used"]["capture_mode"]["mode"], "hlg")
        probe.update(dict.fromkeys(probe, "bt709"))
        with self.assertRaisesRegex(ValueError, "录制色彩模式与支持的素材证据不一致"):
            classify(SDR_TARGET)
        sidecar.write_text("[color_md: default]")
        normal = classify(SDR_TARGET)
        self.assertEqual(normal["profile"], "tagged_rec709")
        self.assertEqual(normal["evidence_used"]["capture_mode"]["mode"], "default")

    def test_collects_exact_argv_and_fingerprint(self):
        tags = {"CaptureGammaEquation": "s-log3-cine", "CaptureColorPrimaries": "s-gamut3-cine"}
        with patch("scripts.openmontage_source_color._run_json", side_effect=[{"streams": [{"index": 0, "disposition": {"attached_pic": 0}}]}, [tags]]) as run:
            evidence = collect_source_color(self.path, exiftool="exiftool")
        self.assertEqual(run.call_args_list[0].args[0][-1], str(self.path))
        self.assertIn("-select_streams", run.call_args_list[0].args[0])
        self.assertEqual(evidence["fingerprint"]["size_bytes"], self.path.stat().st_size)
        self.assertEqual(classify_source_color(evidence, target_pipeline=SDR_TARGET,
            current_fingerprint=evidence["fingerprint"])["profile"], "sony_sgamut3cine_slog3")

    def test_bad_streams_and_embedded_results_rejected(self):
        for streams in (None, [], [{}, {}], [1]):
            with patch("scripts.openmontage_source_color._run_json", return_value={"streams": streams}):
                with self.subTest(streams=streams), self.assertRaises(ValueError): collect_source_color(self.path)
        for tags in ({}, [], [{}, {}], [{"Error": "bad"}], [{"CaptureGammaEquation": 1}]):
            with patch("scripts.openmontage_source_color._run_json", side_effect=[{"streams": [{"index": 0, "disposition": {"attached_pic": 0}}]}, tags]):
                with self.subTest(tags=tags), self.assertRaises(ValueError): collect_source_color(self.path, exiftool="exiftool")

    def test_native_bmff_sony_and_default_collector(self):
        self.path.write_bytes(movie(sony_xml()))
        self.assertEqual(_embedded_capture(self.path)["CaptureGammaEquation"], "s-log3-cine")
        with patch("scripts.openmontage_source_color._run_json", return_value={"streams": [{"index": 0, "disposition": {"attached_pic": 0}}]}) as run:
            result = collect_source_color(self.path)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(result["embedded"]["CaptureColorPrimaries"], "s-gamut3-cine")

    def test_collector_keeps_observed_sony_inheritance_and_exact_file_fingerprint(self):
        self.path.write_bytes(movie(sony_xml()))
        native = {"Input Color Space": "项目", "Input Gamma": "Gamma 2.4"}
        before = self.path.read_bytes()
        with patch("scripts.openmontage_source_color._run_json", return_value={"streams": [
                {"index": 0, "disposition": {"attached_pic": 0}}]}):
            evidence = collect_source_color(self.path, native=native)
        self.assertEqual(evidence["native"], native)
        self.assertEqual(evidence["probe"], {})
        current, _ = _fingerprint(self.path)
        result = classify_source_color(evidence, target_pipeline=SDR_TARGET, current_fingerprint=current)
        self.assertEqual(result["profile"], "sony_sgamut3cine_slog3")
        self.assertEqual(result["fingerprint"], current)
        self.assertEqual(result["evidence_used"]["native"], native)
        self.assertFalse(result["cst_mapping_verified"])
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_bytes(before + b"changed")
        changed, _ = _fingerprint(self.path)
        with self.assertRaisesRegex(ValueError, "stale source color fingerprint"):
            classify_source_color(evidence, target_pipeline=SDR_TARGET, current_fingerprint=changed)

    def test_explicit_attached_cover_is_excluded_independent_of_order_or_index(self):
        video = {"index": 7, "disposition": {"attached_pic": 0},
                 "color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"}
        cover = {"index": 0, "disposition": {"attached_pic": 1}, "color_transfer": "unknown"}
        for streams in ([cover, video], [video, cover]):
            with self.subTest(streams=streams), patch("scripts.openmontage_source_color._run_json", return_value={"streams": streams}):
                evidence = collect_source_color(self.path)
            self.assertEqual(evidence["video_stream_index"], 7)
            self.assertEqual(evidence["ignored_attached_picture_count"], 1)
            self.assertEqual(classify_source_color(evidence, target_pipeline=SDR_TARGET,
                current_fingerprint=evidence["fingerprint"])["profile"], "tagged_rec709")

    def test_ambiguous_or_missing_disposition_never_falls_back_to_first_stream(self):
        video = {"index": 0, "disposition": {"attached_pic": 0}}
        bad_streams = [[], [{"index": 2, "disposition": {"attached_pic": 1}}],
                      [video, {"index": 2, "disposition": {"attached_pic": 0}}],
                      [video, {"index": 0, "disposition": {"attached_pic": 1}}],
                      [{"index": 0}], [{"index": True, "disposition": {"attached_pic": 0}}]]
        bad_streams += [[{"index": 0, "disposition": {"attached_pic": value}}]
                       for value in (None, True, False, "0", "1", 2, -1)]
        for streams in bad_streams:
            with self.subTest(streams=streams), patch("scripts.openmontage_source_color._run_json", return_value={"streams": streams}):
                with self.assertRaises(ValueError):
                    collect_source_color(self.path)

    def test_bmff_bounds_schema_duplicates_and_malicious_xml(self):
        bad = [b"bad", box(b"ftyp", b"xxxx"+b"\0"*4), struct.pack(">I4s", 1000, b"ftyp"),
               movie()+box(b"meta", b"\0"*(1024*1024+1)),
               movie() + struct.pack(">I4s", 2*1024*1024, b"meta"),
               movie(b'<!DOCTYPE x [<!ENTITY a "x">]><x/>'),
               movie(b'<wrong/>'), movie(b'<bad'),
               movie(sony_xml('<Item name="CaptureGammaEquation" value="s-log3-cine"/>'*2)),
               movie(sony_xml()) + box(b"meta", b"\0"*4),
               movie() + box(b"meta", b"\0"*4 + struct.pack(">I4s", 999, b"xml ")),
               movie(b'\xff\xfe<\0x\0/\0>\0'),
               movie()+box(b"meta", b"\0"*4 + box(b"xml ", b"\0"*4+sony_xml())*2),
               movie()+box(b"free", b"")*1025]
        for index, value in enumerate(bad):
            self.path.write_bytes(value)
            with self.subTest(index=index), self.assertRaises(ValueError): _embedded_capture(self.path)

    def test_fifo_fingerprint_does_not_block(self):
        fifo = self.path.parent / "fifo"
        os.mkfifo(fifo)
        with self.assertRaises(ValueError): _fingerprint(fifo)

    def test_source_mutation_and_symlink_retarget_rejected(self):
        def mutate(*args, **kwargs):
            self.path.write_bytes(movie(sony_xml()))
            return {"streams": [{"index": 0, "disposition": {"attached_pic": 0}}]}
        with patch("scripts.openmontage_source_color._run_json", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "source changed or symlink retargeted"):
                collect_source_color(self.path, exiftool=None)
        other = Path(self.temp.name) / "other.mov"
        other.write_bytes(self.path.read_bytes())
        link = Path(self.temp.name) / "link.mov"
        link.symlink_to(self.path)
        def retarget(*args, **kwargs):
            link.unlink(); link.symlink_to(other)
            return {"streams": [{"index": 0, "disposition": {"attached_pic": 0}}]}
        with patch("scripts.openmontage_source_color._run_json", side_effect=retarget):
            with self.assertRaisesRegex(ValueError, "source changed or symlink retargeted"):
                collect_source_color(link, exiftool=None)

    def test_extended_boxes_and_sparse_media_are_bounded(self):
        # A large media payload must be skipped, not loaded or scanned for tags.
        media_size = 64 * 1024 * 1024
        with self.path.open("wb") as stream:
            stream.write(box(b"ftyp", b"XAVC" + b"\0" * 4))
            stream.write(struct.pack(">I4sQ", 1, b"mdat", media_size))
            stream.seek(media_size - 16, 1)
            stream.write(box(b"meta", b"\0" * 4 + box(b"xml ", b"\0" * 4 + sony_xml())))
        self.assertEqual(_embedded_capture(self.path)["CaptureGammaEquation"], "s-log3-cine")
        for malformed in (struct.pack(">I4s", 1, b"mdat"),
                          struct.pack(">I4sQ", 1, b"mdat", 15),
                          struct.pack(">I4sQ", 1, b"mdat", 999999)):
            self.path.write_bytes(movie() + malformed)
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                _embedded_capture(self.path)

    def test_bounded_process_output_timeout_and_malformed_json(self):
        for script, limit, timeout in (("print('x'*10000)", 100, 2),
                                       ("import time; time.sleep(2)", 100, .05),
                                       ("print('bad')", 100, 2),
                                       ("pass", 100, 2)):
            with self.subTest(script=script), self.assertRaises(ValueError):
                _run_json([sys.executable, "-c", script], timeout=timeout, max_output=limit)
        self.assertEqual(_run_json([sys.executable, "-c", "print('{}')"], timeout=2, max_output=100), {})

    def test_missing_source_and_native_labels(self):
        with self.assertRaises(FileNotFoundError): collect_source_color(self.path.parent / "missing")
        with patch("scripts.openmontage_source_color._run_json", return_value={"streams": [{"index": 0, "disposition": {"attached_pic": 0}}]}):
            with self.assertRaises(ValueError): collect_source_color(self.path, exiftool=None, native={"Input Gamma": []})


class SourceColorTests(unittest.TestCase):
    def classify(self, value, **kwargs):
        return classify_source_color(value, target_pipeline=SDR_TARGET, **kwargs)

    def test_observed_rec709_native_gamma_agrees_with_complete_probe_tags(self):
        evidence = {"probe": {"color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"},
                    "native": {"Input Color Space": "Rec.709 (Scene)", "Input Gamma": "Rec.709"}}
        self.assertEqual(self.classify(evidence)["profile"], "tagged_rec709")
        for gamma in ("Gamma 2.4", "ST2084", "Apple Log"):
            evidence["native"]["Input Gamma"] = gamma
            with self.subTest(gamma=gamma), self.assertRaises(ValueError):
                self.classify(evidence)

    def test_actual_sony_capture_pair(self):
        value = {"embedded": {"CaptureGammaEquation": "s-log3-cine", "CaptureColorPrimaries": "s-gamut3-cine"}, "probe": {}}
        self.assertEqual(self.classify(value)["profile"], "sony_sgamut3cine_slog3")
        value["probe"] = {"color_transfer": "bt709"}
        with self.assertRaises(ValueError): self.classify(value)

    def test_sony_exact_observed_project_inheritance_preserves_evidence_without_verified_mapping(self):
        value = {"embedded": {"CaptureGammaEquation": "s-log3-cine", "CaptureColorPrimaries": "s-gamut3-cine"},
                 "probe": {}, "native": {"Input Color Space": "项目", "Input Gamma": "Gamma 2.4"}}
        before = copy.deepcopy(value)
        result = self.classify(value)
        self.assertEqual(result["profile"], "sony_sgamut3cine_slog3")
        self.assertEqual(result["policy"], "explicit_source_metadata_sdr_only")
        self.assertEqual(result["evidence_used"], {"embedded": value["embedded"], "native": value["native"],
            "native_declaration_role": "project_inherited_default"})
        self.assertFalse(result["cst_mapping_verified"])
        self.assertNotIn("verification", result)
        self.assertIsNone(result["fingerprint"])
        self.assertEqual(value, before)
        with self.assertRaisesRegex(ValueError, "cannot target PQ"):
            classify_source_color(value, target_pipeline="PQ")

    def test_sony_inheritance_never_accepts_explicit_or_unobserved_native_pairs(self):
        base = {"embedded": {"CaptureGammaEquation": "s-log3-cine", "CaptureColorPrimaries": "s-gamut3-cine"}, "probe": {}}
        pairs = [("Rec.709 (Scene)", "Gamma 2.4"), ("Apple Log 2", "Apple Log"),
                 ("Sony S-Gamut3.Cine", "Sony S-Log3"), ("项目", "Rec.709"),
                 ("项目", "Gamma 2.2"), ("项目", "ST2084"), ("项目", "Apple Log"),
                 ("项目", None), (None, "Gamma 2.4"), ("", "Gamma 2.4"),
                 ("项目 ", "Gamma 2.4"), ("项目", "Gamma 2.4 "), ("项目", "gamma 2.4"),
                 ("Project", "Gamma 2.4"), ("Use Project", "Gamma 2.4"), ("Same as Project", "Gamma 2.4"),
                 ("项目", "Project"), ("项目", ""), ("unknown", "Gamma 2.4")]
        for space, gamma in pairs:
            value = {**base, "native": {"Input Color Space": space, "Input Gamma": gamma}}
            with self.subTest(space=space, gamma=gamma), self.assertRaisesRegex(ValueError, "conflicting capture"):
                self.classify(value)

    def test_sony_inherited_native_defaults_never_override_conflicting_or_missing_source_tags(self):
        native = {"Input Color Space": "项目", "Input Gamma": "Gamma 2.4"}
        sony = {"CaptureGammaEquation": "s-log3-cine", "CaptureColorPrimaries": "s-gamut3-cine"}
        for probe in ({"color_transfer": "bt709"}, {"color_primaries": "bt2020"},
                      {"color_space": "bt709"}, {"color_transfer": "unknown"},
                      {"color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"}):
            with self.subTest(probe=probe), self.assertRaisesRegex(ValueError, "conflicting capture"):
                self.classify({"embedded": sony, "native": native, "probe": probe})
        for capture in ({}, {"CaptureGammaEquation": "s-log3-cine"}, {"CaptureColorPrimaries": "s-gamut3-cine"},
                        {**sony, "CaptureColorPrimaries": "s-gamut3"}, {**sony, "CaptureGammaEquation": "s-log2"},
                        {**sony, "CaptureGammaEquation": "S-Log3"}):
            with self.subTest(capture=capture), self.assertRaises(ValueError):
                self.classify({"embedded": capture, "native": native, "probe": {}})
        with self.assertRaises(ValueError):
            self.classify({"native": native, "camera": "Sony", "file_name": "slog3.mp4"})

    def test_sony_project_inheritance_cannot_bypass_fingerprint_binding(self):
        fp = {"sha256": "a" * 64, "size_bytes": 123}
        value = {"embedded": {"CaptureGammaEquation": "s-log3-cine", "CaptureColorPrimaries": "s-gamut3-cine"},
                 "probe": {}, "native": {"Input Color Space": "项目", "Input Gamma": "Gamma 2.4"}, "fingerprint": fp}
        result = self.classify(value, current_fingerprint=fp)
        self.assertEqual(result["fingerprint"], fp)
        self.assertIsNot(result["fingerprint"], fp)
        self.assertFalse(result["cst_mapping_verified"])
        for current in (None, {**fp, "sha256": "b" * 64}, {**fp, "size_bytes": 124},
                        {**fp, "size_bytes": True}, {**fp, "sha256": "invalid"}):
            with self.subTest(current=current), self.assertRaises(ValueError):
                self.classify(value, current_fingerprint=current)

    def test_actual_tagged_rec709_and_native_declaration(self):
        value = {"embedded": {"CaptureGammaEquation": None, "CaptureColorPrimaries": None},
                 "probe": {"color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"},
                 "native": {"Input Color Space": "Rec.709 (Scene)"}}
        self.assertEqual(self.classify(value)["profile"], "tagged_rec709")
        value["native"]["Input Gamma"] = "Apple Log"
        with self.assertRaises(ValueError): self.classify(value)

    def test_actual_apple_native_pair_retains_ambiguity(self):
        value = {"probe": {"color_space": "bt2020nc"}, "native": {"Input Color Space": "Apple Log 2", "Input Gamma": "Apple Log"}}
        result = self.classify(value)
        self.assertEqual(result["profile"], "apple_native_log2_space_log_gamma")
        self.assertFalse(result["cst_mapping_verified"])
        value["native"]["Input Color Space"] = "Apple Log"
        with self.assertRaises(ValueError): self.classify(value)
        value["native"]["Input Gamma"] = "Apple Log 2"
        with self.assertRaises(ValueError): self.classify(value)

    def test_unknown_names_partial_tags_and_hdr_fail_closed(self):
        for value in ({"camera": "Sony", "file_name": "SLog3.MP4"},
                      {"probe": {"color_space": "bt2020nc"}},
                      {"embedded": {"CaptureGammaEquation": "s-log3-cine"}},
                      {"probe": {"color_transfer": "smpte2084"}},
                      {"native": {"Input Color Space": "Apple Log 2"}},
                      {"probe": None}):
            with self.subTest(value=value), self.assertRaises(ValueError): self.classify(value)
        with self.assertRaises(ValueError):
            classify_source_color({}, target_pipeline="PQ")

    def test_fingerprint_required_exact_and_well_formed(self):
        fp = {"sha256": "a" * 64, "size_bytes": 123}
        value = {"probe": {"color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"}, "fingerprint": fp}
        self.assertEqual(self.classify(value, current_fingerprint=fp)["fingerprint"], fp)
        for current in (None, {**fp, "size_bytes": 124}, {**fp, "size_bytes": True}, {**fp, "sha256": "bad"}):
            with self.subTest(current=current), self.assertRaises(ValueError):
                self.classify(value, current_fingerprint=current)

    def test_structured_and_scalar_nonstring_labels_rejected_consistently(self):
        for section, key in (("native", "Input Color Space"),
                             ("embedded", "CaptureGammaEquation"),
                             ("probe", "color_transfer")):
            for value in ([], {}, 1, True):
                with self.subTest(section=section, value=value), self.assertRaises(ValueError):
                    self.classify({section: {key: value}})


if __name__ == "__main__":
    unittest.main()
