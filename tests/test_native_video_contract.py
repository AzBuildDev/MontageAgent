import unittest

from scripts.native_video_contract import (
    ContractError,
    compare_reports,
    machine_status,
    parse_response,
    require_valid_report,
)


def report(**overrides):
    value = {
        "summary": "snow",
        "subjects": [],
        "actions": [],
        "scene": {"setting": "street", "indoor_outdoor": "outdoor", "day_night": "night", "weather": "snow"},
        "temporal_segments": [{"start_seconds": 0.0, "end_seconds": 10.0, "visible_event": "snow", "subjects": [], "actions": [], "confidence": 0.8}],
        "composition": {"shot_scale": "wide", "camera_angle": "eye-level", "framing": "wide", "depth": "deep"},
        "camera_movement": [{"type": "pan", "start_seconds": 0.0, "end_seconds": 10.0, "direction": "left", "evidence": "background moves", "confidence": 0.8}],
        "lighting": [], "visible_text": [], "quality_issues": [], "best_moments": [], "editorial_uses": [],
        "audio_status": "audio_not_reviewed", "uncertainties": [],
    }
    value.update(overrides)
    return value


class NativeVideoContractTests(unittest.TestCase):
    def test_parses_raw_json_and_fenced_json_with_wrapper_metadata(self):
        raw = '{"x": 1}'
        self.assertEqual(parse_response(raw).wrapper, "none")
        self.assertEqual(parse_response("```json\n{" + '"x": 1' + "}\n```\n").wrapper, "markdown_json_fence")

    def test_rejects_text_outside_json(self):
        with self.assertRaises(ContractError):
            parse_response("Here is the answer: {}")

    def test_repairs_only_the_known_terminal_uncertainties_typo(self):
        parsed = parse_response('{"audio_status":"audio_not_reviewed","uncertainties:[]}')
        self.assertEqual(parsed.report["uncertainties"], [])
        self.assertIn("syntactic_repair_uncertainties_key", parsed.wrapper)

    def test_validates_time_ranges_and_nested_types(self):
        parsed = parse_response(__import__("json").dumps(report()))
        require_valid_report(parsed, 10.0)
        broken = report(camera_movement=["left"])
        with self.assertRaises(ContractError):
            require_valid_report(parse_response(__import__("json").dumps(broken)), 10.0)

    def test_rejects_audio_claim_without_audio_review(self):
        broken = report(audio_status="heard dialogue")
        with self.assertRaises(ContractError):
            require_valid_report(parse_response(__import__("json").dumps(broken)), 10.0)

    def test_hard_direction_conflict_is_not_machine_reviewed(self):
        reviewer = report(camera_movement=[{"type": "pan", "start_seconds": 0.0, "end_seconds": 10.0, "direction": "right", "evidence": "background moves", "confidence": 0.8}])
        conflicts = compare_reports(report(), reviewer, "sha", "sha")
        self.assertEqual(machine_status(report(), reviewer, conflicts), "rejected_machine_conflict")

    def test_scene_comparison_normalizes_equivalent_open_text(self):
        generator = report(scene={
            "setting": "snow town",
            "indoor_outdoor": "outdoor aerial view",
            "day_night": "daytime, overcast",
            "weather": "snow",
        })
        reviewer = report(scene={
            "setting": "village",
            "indoor_outdoor": "exterior",
            "day_night": "day",
            "weather": "overcast",
        })
        self.assertEqual(compare_reports(generator, reviewer, "sha", "sha"), [])

    def test_scene_comparison_keeps_real_day_night_conflict(self):
        reviewer = report(scene={
            "setting": "street",
            "indoor_outdoor": "outdoor",
            "day_night": "daylight",
            "weather": "snow",
        })
        conflicts = compare_reports(report(), reviewer, "sha", "sha")
        self.assertEqual([(item.kind, item.field) for item in conflicts], [("hard", "scene.day_night")])

    def test_missing_result_stays_unverified_and_verified_is_unavailable(self):
        self.assertEqual(machine_status(report(), None, []), "unverified")
        self.assertNotIn("verified", {machine_status(report(), report(), [])})


if __name__ == "__main__":
    unittest.main()
