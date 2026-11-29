from __future__ import annotations

import copy
import unittest

from scripts.editing_blueprint import BlueprintError, canonical_sha256
from scripts.phase18b1_live_workspace import (
    build_phase18b1_audio_handoff,
    build_phase18b1_caption_handoff,
    build_phase18b1_review_handoff,
    complete_phase18b1_live_workspace,
    validate_phase18b1_live_handoff,
)


class Phase18B1LiveWorkspaceTests(unittest.TestCase):
    def setUp(self):
        from tests.test_phase19 import Phase19RunTests

        self.p19 = Phase19RunTests("test_phase19_b1_apply_bundle_still_attaches_verified")
        self.p19.setUp()
        self.manifest, self.context, self.a = self.p19._phase18b1_ready(
            run_id="run-phase18b1-live"
        )

    def tearDown(self):
        try:
            self.a.tearDown()
        finally:
            self.p19.tearDown()

    @staticmethod
    def _journal(handoff: dict, results: list[dict], *, tool_ids: bool = True) -> dict:
        entries = []
        for step, result in zip(handoff["request_steps"], results):
            row = {
                "sequence": step["sequence"],
                "server": step["server"],
                "tool": step["tool"],
                "action": step["action"],
                "result": result,
            }
            if tool_ids:
                row["tool_use_id"] = f"{handoff['kind']}:{step['sequence']}"
            entries.append(row)
        return {
            "schema_version": 1,
            "kind": handoff["kind"],
            "run_id": handoff["run_id"],
            "handoff_sha256": handoff["phase18b1_live_handoff_sha256"],
            "entries": entries,
        }

    @staticmethod
    def _current(duplicate: dict, *, timeline_id: str | None = None) -> dict:
        return {
            "name": duplicate["name"],
            "id": timeline_id or duplicate["id"],
            "start_frame": 0,
            "end_frame": 300,
            "start_timecode": "00:00:00:00",
        }

    def _review_results(self, handoff: dict) -> list[dict]:
        duplicate = handoff["phase18a_binding"]["duplicate_timeline"]
        return [
            {"success": True},
            self._current(duplicate),
            {
                "text": "One line",
                "cue_count": 1,
                "has_subtitles": True,
                "cues": [{"text": "One line", "start": 0, "end": 100}],
            },
        ]

    def _review_workspace(self):
        handoff = build_phase18b1_review_handoff(self.manifest)
        workspace = complete_phase18b1_live_workspace(
            self.manifest, handoff, self._journal(handoff, self._review_results(handoff))
        )
        return handoff, workspace

    def _caption_results(self, handoff: dict) -> list[dict]:
        duplicate = handoff["phase18a_binding"]["duplicate_timeline"]
        responses = []
        for step in handoff["request_steps"]:
            action = step["action"]
            if action == "set_current":
                responses.append({"success": True})
            elif action == "get_current":
                responses.append(self._current(duplicate))
            elif action == "subtitle_generation_probe":
                responses.append({
                    "success": True,
                    "verified": True,
                    "subtitle_tracks_before": 0,
                    "subtitle_tracks_after": 1,
                    "settings": {},
                    "ignored_settings": [],
                })
            elif action == "get_track_count":
                responses.append({"count": 1})
            elif action == "get_transcript":
                responses.append({
                    "text": "One line",
                    "cue_count": 1,
                    "has_subtitles": True,
                    "cues": [{"text": "One line", "start": 0, "end": 100}],
                })
            else:  # pragma: no cover - a newly opened action must fail loudly
                self.fail(f"unexpected caption action {action}")
        return responses

    def _audio_results(self, handoff: dict, *, readback: int = -3) -> list[dict]:
        duplicate = handoff["phase18a_binding"]["duplicate_timeline"]
        responses = []
        for step in handoff["request_steps"]:
            action = step["action"]
            if action == "set_current":
                responses.append({"success": True})
            elif action == "get_current":
                responses.append(self._current(duplicate))
            elif action == "get_unique_id":
                responses.append({"id": "audio-item"})
            elif action == "get_media_pool_item":
                responses.append({"name": None, "id": "audio-media"})
            elif action == "safe_set_audio_properties":
                responses.append({
                    "success": True,
                    "results": {
                        "Volume": {
                            "requested": -3,
                            "original": 0,
                            "write": True,
                            "readback": readback,
                        }
                    },
                })
            else:  # pragma: no cover
                self.fail(f"unexpected audio action {action}")
        return responses

    def test_review_readback_builds_exact_evidence_and_verified_bundle(self):
        handoff, workspace = self._review_workspace()
        bundle = workspace["bundle"]
        evidence = bundle["audio_evidence_manifest"]
        self.assertEqual(workspace["status"], "reviewed_no_change_verified")
        self.assertEqual(bundle["receipt"]["status"], "reviewed_no_change_verified")
        self.assertEqual(bundle["receipt"]["evidence_origin"], "davinci_resolve_pro_live")
        self.assertEqual(evidence["audio_origin"], "resolve_get_transcript_readback")
        self.assertFalse(evidence["review"]["heard_audio"])
        self.assertIsNone(evidence["language"])
        self.assertEqual(evidence["cues"][0]["text"], "One line")
        self.assertEqual(
            workspace["tool_use_ids"],
            [f"{handoff['kind']}:{index}" for index in range(1, 4)],
        )

    def test_review_log_without_tool_use_ids_is_accepted(self):
        handoff = build_phase18b1_review_handoff(self.manifest)
        workspace = complete_phase18b1_live_workspace(
            self.manifest,
            handoff,
            self._journal(handoff, self._review_results(handoff), tool_ids=False),
        )
        self.assertEqual(workspace["tool_use_ids"], [])

    def test_unverified_phase18a_cannot_issue_a_live_handoff(self):
        pending, _ = self.p19._phase18a_ready(run_id="run-phase18b1-pending")
        with self.assertRaises(BlueprintError):
            build_phase18b1_review_handoff(pending)

    def test_review_rejects_wrong_timeline_and_transcript_fabrication(self):
        handoff = build_phase18b1_review_handoff(self.manifest)
        wrong = self._review_results(handoff)
        wrong[1]["id"] = self.context["inventory"]["original_timeline"]["timeline_id"]
        with self.assertRaises(BlueprintError):
            complete_phase18b1_live_workspace(
                self.manifest, handoff, self._journal(handoff, wrong)
            )

        changed = self._review_results(handoff)
        changed[2]["text"] = "Invented audio"
        with self.assertRaises(BlueprintError):
            complete_phase18b1_live_workspace(
                self.manifest, handoff, self._journal(handoff, changed)
            )

    def test_caption_handoff_is_ordered_duplicate_only_and_stays_pending(self):
        _, reviewed = self._review_workspace()
        evidence = reviewed["bundle"]["audio_evidence_manifest"]
        caption = self.p19._b1_caption_plan(self.context, evidence)
        approval = self.p19._b1_approval(
            self.context, evidence, "caption_plan", caption["caption_plan_sha256"]
        )
        handoff = build_phase18b1_caption_handoff(
            self.manifest, evidence, caption, approval
        )
        duplicate = handoff["phase18a_binding"]["duplicate_timeline"]
        self.assertEqual(
            [step["sequence"] for step in handoff["request_steps"]],
            list(range(1, len(handoff["request_steps"]) + 1)),
        )
        self.assertTrue(all(step["server"] == "davinci-resolve-pro" for step in handoff["request_steps"]))
        self.assertTrue(all(step["target_timeline_id"] == duplicate["id"] for step in handoff["request_steps"]))
        workspace = complete_phase18b1_live_workspace(
            self.manifest, handoff, self._journal(handoff, self._caption_results(handoff))
        )
        self.assertEqual(workspace["status"], "generated_pending_review")
        self.assertNotIn(
            workspace["bundle"]["receipt"]["status"],
            {"reviewed_no_change_verified", "applied_verified"},
        )

    def test_audio_apply_requires_persistent_per_property_readback(self):
        _, reviewed = self._review_workspace()
        evidence = reviewed["bundle"]["audio_evidence_manifest"]
        finishing = self.p19._b1_finishing(self.context, evidence)
        approval = self.p19._b1_approval(
            self.context,
            evidence,
            "audio_finishing_plan",
            finishing["audio_finishing_plan_sha256"],
        )
        handoff = build_phase18b1_audio_handoff(
            self.manifest, evidence, finishing, approval
        )
        write = next(step for step in handoff["request_steps"] if step["mutation"])
        self.assertEqual(write["action"], "safe_set_audio_properties")
        self.assertIs(write["params"]["restore"], False)
        self.assertIs(write["params"]["dry_run"], False)
        workspace = complete_phase18b1_live_workspace(
            self.manifest, handoff, self._journal(handoff, self._audio_results(handoff))
        )
        self.assertEqual(workspace["status"], "applied_verified")
        self.assertEqual(workspace["bundle"]["receipt"]["evidence_origin"], "davinci_resolve_pro_live")

        with self.assertRaises(BlueprintError):
            complete_phase18b1_live_workspace(
                self.manifest,
                handoff,
                self._journal(handoff, self._audio_results(handoff, readback=-4)),
            )

    def test_caption_and_audio_cannot_start_without_audio_evidence(self):
        with self.assertRaises(BlueprintError):
            build_phase18b1_caption_handoff(self.manifest, None, None, None)  # type: ignore[arg-type]
        with self.assertRaises(BlueprintError):
            build_phase18b1_audio_handoff(self.manifest, None, None, None)  # type: ignore[arg-type]

    def test_resigned_handoff_cannot_retarget_original_timeline(self):
        handoff = build_phase18b1_review_handoff(self.manifest)
        forged = copy.deepcopy(handoff)
        forged["request_steps"][0]["target_timeline_id"] = self.context["inventory"]["original_timeline"]["timeline_id"]
        forged["phase18b1_live_handoff_sha256"] = canonical_sha256({
            key: value for key, value in forged.items()
            if key != "phase18b1_live_handoff_sha256"
        })
        with self.assertRaises(BlueprintError):
            validate_phase18b1_live_handoff(forged, self.manifest)

    def test_swift_log_rejects_extra_reordered_and_duplicate_tool_ids(self):
        handoff = build_phase18b1_review_handoff(self.manifest)
        results = self._review_results(handoff)
        extra = self._journal(handoff, results)
        extra["entries"].append(copy.deepcopy(extra["entries"][-1]))
        with self.assertRaises(BlueprintError):
            complete_phase18b1_live_workspace(self.manifest, handoff, extra)

        reordered = self._journal(handoff, results)
        reordered["entries"][1], reordered["entries"][2] = (
            reordered["entries"][2], reordered["entries"][1]
        )
        with self.assertRaises(BlueprintError):
            complete_phase18b1_live_workspace(self.manifest, handoff, reordered)

        duplicate = self._journal(handoff, results)
        duplicate["entries"][1]["tool_use_id"] = duplicate["entries"][0]["tool_use_id"]
        with self.assertRaises(BlueprintError):
            complete_phase18b1_live_workspace(self.manifest, handoff, duplicate)


if __name__ == "__main__":
    unittest.main()
