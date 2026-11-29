import copy
import json
import math
import unittest
from pathlib import Path

from scripts.editing_blueprint import canonical_sha256
from scripts.slot_map import BlueprintError, SLOT_MAP_SCHEMA, slot_map_schema, validate_slot_map

ROOT = Path(__file__).resolve().parents[1]
BLUEPRINT = json.loads((ROOT / "tests/fixtures/canonical_blueprint.json").read_text(encoding="utf-8"))
MAP_FIXTURE = json.loads((ROOT / "tests/fixtures/slot_map.json").read_text(encoding="utf-8"))


def valid_map():
    value = copy.deepcopy(MAP_FIXTURE)
    value["blueprint_sha256"] = canonical_sha256(BLUEPRINT)
    return value


class SlotMapTests(unittest.TestCase):
    def test_checked_in_schema_is_loaded_authority(self):
        self.assertEqual(SLOT_MAP_SCHEMA, slot_map_schema())

    def test_accepted_slot_requires_real_evidence_bundle(self):
        value = valid_map(); self.assertIs(validate_slot_map(value, BLUEPRINT), value)
        for field in ("source_binding", "segment_provenance", "windows_index_evidence", "frame_review_receipt", "frame_review_evidence"):
            candidate = valid_map(); candidate["entries"][0].pop(field)
            with self.assertRaises(BlueprintError, msg=field): validate_slot_map(candidate, BLUEPRINT)

    def test_statuses_are_mutually_exclusive(self):
        for extra in ({"gap_id": "gap"}, {"reason": "why"}):
            candidate = valid_map(); candidate["entries"][0].update(extra)
            with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)
        for entry in (
            {"slot_id": "s1", "status": "rejected", "reason": "no candidate", "source_binding": {}},
            {"slot_id": "s1", "status": "blocking_gap", "gap_id": "g1", "reason": "no candidate", "frame_review_evidence": []},
        ):
            candidate = valid_map(); candidate["entries"] = [entry]
            with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)

    def test_accepted_slot_requires_blueprint_inventory_and_database_sha(self):
        for field, value in (("blueprint_sha256", "f" * 64), ("material_inventory_sha256", "f" * 64)):
            candidate = valid_map(); candidate[field] = value
            with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)
        candidate = valid_map(); candidate["entries"][0]["source_binding"]["semantic_database_sha256"] = "f" * 64
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)

    def test_v9_segment_identity_range_and_provenance_are_strict(self):
        for field in ("clip_id", "attempt_id", "segment_index", "current_index_sha256", "segment_start_seconds", "segment_end_seconds"):
            candidate = valid_map(); candidate["entries"][0]["source_binding"].pop(field)
            with self.assertRaises(BlueprintError, msg=field): validate_slot_map(candidate, BLUEPRINT)
        candidate = valid_map(); candidate["entries"][0]["source_binding"]["source_out_seconds"] = 3
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)
        candidate = valid_map(); candidate["entries"][0]["windows_index_evidence"][0]["chunk_id"] = "other-chunk"
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)

    def test_windows_evidence_is_array_and_has_required_identity(self):
        candidate = valid_map(); candidate["entries"][0]["windows_index_evidence"] = []
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)
        candidate = valid_map(); candidate["entries"][0]["windows_index_evidence"][0].pop("field_path")
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)

    def test_frame_receipt_and_frame_times_are_verified_and_in_range(self):
        candidate = valid_map(); candidate["entries"][0]["frame_review_receipt"]["status"] = "pending"
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)
        candidate = valid_map(); candidate["entries"][0]["frame_review_evidence"][0]["time_seconds"] = 2
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)
        candidate = valid_map(); candidate["entries"][0]["frame_review_evidence"][0]["time_seconds"] = math.nan
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)

    def test_required_unmatched_slot_must_be_blocking_gap(self):
        candidate = valid_map(); candidate["entries"] = [{"slot_id": "s1", "status": "rejected", "reason": "no candidate"}]
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)
        candidate["entries"] = [{"slot_id": "s1", "status": "blocking_gap", "gap_id": "gap-1", "reason": "no candidate"}]
        validate_slot_map(candidate, BLUEPRINT)

    def test_optional_unmatched_slot_and_unknown_duplicate_slots(self):
        blueprint = copy.deepcopy(BLUEPRINT); optional = copy.deepcopy(blueprint["slots"][0]); optional["id"] = "optional"; optional["required"] = False; blueprint["slots"].append(optional)
        candidate = valid_map(); candidate["blueprint_sha256"] = canonical_sha256(blueprint); validate_slot_map(candidate, blueprint)
        candidate = valid_map(); candidate["entries"][0]["slot_id"] = "unknown"
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)
        candidate = valid_map(); candidate["entries"].append(copy.deepcopy(candidate["entries"][0]))
        with self.assertRaises(BlueprintError): validate_slot_map(candidate, BLUEPRINT)


if __name__ == "__main__": unittest.main()
