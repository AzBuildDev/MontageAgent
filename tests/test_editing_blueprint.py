import copy
import json
import math
import tempfile
import unittest
from pathlib import Path

from scripts.editing_blueprint import BlueprintError, blueprint_schema, route, validate_blueprint
from scripts.production_shell import ProductionShell

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "tests/fixtures/canonical_blueprint.json").read_text(encoding="utf-8"))
SHA = "a" * 64


def blueprint(mode="create", profile="story_montage"):
    value = copy.deepcopy(FIXTURE)
    value["blueprint_id"] = f"{mode}-{profile}"
    value["mode"] = mode
    value["production_profile"] = profile
    value["delivery_promise"] = route(mode, profile)["default_delivery_promise"]
    value["intent_sources"] = {"create": ["user_idea"], "discover": ["material_scope"], "remake": ["reference"], "hybrid": ["user_idea", "material_scope"]}[mode]
    if "reference" in value["intent_sources"]:
        value["reference_extension"] = {"reference_file": {"sha256": "f" * 64, "duration_seconds": 4}, "analysis_receipt": {"receipt_sha256": "1" * 64, "analysis_sha256": "2" * 64, "status": "verified"}, "shots": [{"id": "ref-shot-1", "in_seconds": 0, "out_seconds": 2, "evidence_frames": [{"frame_sha256": "3" * 64, "frame_receipt_sha256": "4" * 64}]}]}
    return value


def bind_slot(value):
    value = copy.deepcopy(value)
    value["slots"][0]["source_binding"] = {"clip_id": "clip-001", "attempt_id": "attempt-001", "segment_index": 0, "source_in_seconds": 0, "source_out_seconds": 1, "source_sha256": "a" * 64, "semantic_database_sha256": "b" * 64, "current_index_sha256": "c" * 64}
    value["slots"][0]["evidence"] = [{"frame_sha256": "d" * 64, "frame_receipt_sha256": "e" * 64}]
    return value


class ContractTests(unittest.TestCase):
    def test_fixture_is_valid(self):
        self.assertIs(validate_blueprint(FIXTURE), FIXTURE)

    def test_all_four_intent_modes(self):
        for mode in ("remake", "discover", "create", "hybrid"):
            validate_blueprint(blueprint(mode))

    def test_create_and_discover_are_legal_before_candidate_binding(self):
        self.assertNotIn("source_binding", blueprint("create")["slots"][0])
        validate_blueprint(blueprint("create"))
        validate_blueprint(blueprint("discover"))

    def test_inventory_binding_uses_material_inventory_and_machine_confidence(self):
        binding = FIXTURE["provenance"]["index_binding"]
        self.assertIn("material_inventory_sha256", binding)
        self.assertNotIn("current_index_sha256", binding)
        self.assertEqual(FIXTURE["confidence"]["basis"], "machine_only")
        self.assertEqual(FIXTURE["coverage"]["beats"][0]["evidence_refs"], ["inventory-evidence-001"])
        candidate = copy.deepcopy(FIXTURE); candidate["provenance"]["index_binding"]["current_index_sha256"] = "f" * 64
        with self.assertRaises(BlueprintError): validate_blueprint(candidate)

    def test_hybrid_can_use_idea_and_material_without_reference(self):
        validate_blueprint(blueprint("hybrid"))

    def test_remake_requires_verified_reference_receipt_and_frame_sha(self):
        bp = blueprint("remake")
        del bp["reference_extension"]["analysis_receipt"]
        with self.assertRaises(BlueprintError): validate_blueprint(bp)
        bp = blueprint("remake")
        bp["reference_extension"]["shots"][0]["evidence_frames"][0]["frame_sha256"] = "bad"
        with self.assertRaises(BlueprintError): validate_blueprint(bp)

    def test_router_covers_all_profiles(self):
        for profile in ("story_montage", "talking_head", "clip_factory", "podcast_repurpose", "source_plus_support", "localization", "screen_demo", "explainer_animation"):
            spec = route("create", profile) if profile not in {"clip_factory", "podcast_repurpose", "screen_demo"} else route("discover", profile)
            self.assertTrue(spec["required_stages"])
            self.assertTrue(spec["approval_gates"])
            self.assertIn("default_delivery_promise", spec)
            validate_blueprint(blueprint("create" if "create" in spec["allowed_modes"] else "discover", profile))

    def test_router_rejects_unknown_and_incompatible(self):
        with self.assertRaises(BlueprintError): route("unknown", "story_montage")
        with self.assertRaises(BlueprintError): route("discover", "explainer_animation")
        with self.assertRaises(BlueprintError): validate_blueprint(blueprint("discover", "explainer_animation"))

    def test_schema_and_validator_share_required_contract(self):
        schema = json.loads((ROOT / "contracts/editing_blueprint.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(schema, blueprint_schema())
        for field in schema["required"]:
            bp = copy.deepcopy(FIXTURE); bp.pop(field)
            with self.assertRaises(BlueprintError, msg=field): validate_blueprint(bp)

    def test_schema_field_rules_fail_closed(self):
        bp = copy.deepcopy(FIXTURE); bp["coverage"] = []
        with self.assertRaises(BlueprintError): validate_blueprint(bp)
        bp = copy.deepcopy(FIXTURE); bp["confidence"]["overall"] = 1.1
        with self.assertRaises(BlueprintError): validate_blueprint(bp)
        bp = copy.deepcopy(FIXTURE); bp["unexpected"] = True
        with self.assertRaises(BlueprintError): validate_blueprint(bp)
        bp = copy.deepcopy(FIXTURE); bp["gaps"] = [{"id": "g1", "severity": "warning"}]
        with self.assertRaises(BlueprintError): validate_blueprint(bp)

    def test_all_numeric_fields_reject_non_finite_values(self):
        for path in (("structure", "beats", 0, "duration_seconds"), ("slots", 0, "target_duration_seconds"), ("confidence", "overall")):
            bp = copy.deepcopy(FIXTURE)
            cursor = bp
            for key in path[:-1]: cursor = cursor[key]
            cursor[path[-1]] = math.nan
            with self.assertRaises(BlueprintError): validate_blueprint(bp)

    def test_v9_identity_and_frame_receipt_are_required(self):
        with self.assertRaises(BlueprintError):
            validate_blueprint({**copy.deepcopy(FIXTURE), "slots": [{**copy.deepcopy(FIXTURE["slots"][0]), "source_binding": {}}]})
        bp = bind_slot(FIXTURE)
        for field in ("clip_id", "attempt_id", "segment_index", "source_sha256", "semantic_database_sha256", "current_index_sha256"):
            candidate = copy.deepcopy(bp); candidate["slots"][0]["source_binding"].pop(field)
            with self.assertRaises(BlueprintError, msg=field): validate_blueprint(candidate)
        bp["slots"][0]["evidence"][0].pop("frame_receipt_sha256")
        with self.assertRaises(BlueprintError): validate_blueprint(bp)

    def test_bad_range_zero_duration_and_bad_beat_rejected(self):
        bp = bind_slot(FIXTURE); bp["slots"][0]["source_binding"]["source_in_seconds"] = -1
        with self.assertRaises(BlueprintError): validate_blueprint(bp)
        bp = bind_slot(FIXTURE); bp["slots"][0]["source_binding"]["source_out_seconds"] = 0
        with self.assertRaises(BlueprintError): validate_blueprint(bp)
        bp = copy.deepcopy(FIXTURE); bp["slots"][0]["target_duration_seconds"] = 0
        with self.assertRaises(BlueprintError): validate_blueprint(bp)
        bp = copy.deepcopy(FIXTURE); bp["slots"][0]["beat_id"] = "missing"
        with self.assertRaises(BlueprintError): validate_blueprint(bp)

    def test_duplicate_slot_and_duplicate_beat_rejected(self):
        bp = copy.deepcopy(FIXTURE); bp["slots"].append(copy.deepcopy(bp["slots"][0]))
        with self.assertRaises(BlueprintError): validate_blueprint(bp)
        bp = copy.deepcopy(FIXTURE); bp["structure"]["beats"].append(copy.deepcopy(bp["structure"]["beats"][0]))
        with self.assertRaises(BlueprintError): validate_blueprint(bp)

    def test_external_generation_requires_matching_approved_record(self):
        bp = blueprint("create", "source_plus_support")
        bp["capability_policy"]["policy_mode"] = "approved_external"
        bp["capability_policy"]["allowed_capabilities"] = ["external_tts"]
        bp["capability_policy"]["external_generation"] = {"enabled": True, "provider": "local-test-provider", "approval_reference": "approval-1", "cost_limit": {"currency": "USD", "amount": 2}, "media_export_boundary": "local_media_only"}
        bp["capability_policy"]["approved_records"] = [{"id": "approval-1", "provider": "local-test-provider", "approved": True, "cost_limit": {"currency": "USD", "amount": 2}, "media_export_boundary": "local_media_only"}]
        validate_blueprint(bp)
        bp["capability_policy"]["approved_records"][0]["approved"] = False
        with self.assertRaises(BlueprintError): validate_blueprint(bp)

    def test_external_generation_defaults_closed_and_policy_is_explicit(self):
        bp = copy.deepcopy(FIXTURE)
        self.assertFalse(bp["capability_policy"]["external_generation"]["enabled"])
        bp["capability_policy"]["allowed_capabilities"] = ["external_tts"]
        with self.assertRaises(BlueprintError): validate_blueprint(bp)
        bp["capability_policy"]["allowed_capabilities"] = []
        bp["capability_policy"]["external_generation"]["enabled"] = True
        with self.assertRaises(BlueprintError): validate_blueprint(bp)


class ShellTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.shell = ProductionShell(self.tempdir.name)
        self.bp = blueprint()
        self.receipt = self.shell.receipt(self.bp)

    def tearDown(self): self.tempdir.cleanup()

    def decision(self, decision="human_approval", revision=1, actor="human", **payload):
        return {"id": "approval", "revision": revision, "actor": actor, "created_at": "2026-07-30T00:00:00Z", "decision": decision, "payload": {"blueprint_sha256": self.receipt["blueprint_sha256"], **payload}}

    def test_receipt_is_immutable_for_different_blueprint(self):
        self.assertEqual(self.receipt["mode"], "create")
        self.assertEqual(self.receipt["production_profile"], "story_montage")
        self.assertEqual(self.receipt["route_id"], "create+story_montage")
        changed = copy.deepcopy(self.bp); changed["blueprint_id"] = "other"
        with self.assertRaises(ValueError): self.shell.receipt(changed)

    def test_checkpoint_rejects_route_spoof_and_inherits_receipt_route(self):
        with self.assertRaises(ValueError): self.shell.save_checkpoint("intake", mode="create", production_profile="explainer_animation")
        self.shell.append_decision(self.decision(stage="intake", approved=True))
        self.shell.save_checkpoint("intake", "completed")
        checkpoint = self.shell.save_checkpoint("coverage", "in_progress")
        self.assertEqual(checkpoint["route_id"], self.receipt["route_id"])

    def test_decision_hash_chain_and_revision(self):
        first = self.shell.append_decision(self.decision(stage="intake", approved=True))
        second = self.shell.append_decision(self.decision(revision=2, stage="intake", approved=False))
        self.assertEqual(second["prev_hash"], first["entry_hash"])
        self.assertTrue(self.shell.verify_decision_log())
        with self.assertRaises(ValueError): self.shell.append_decision(self.decision(revision=2, stage="intake"))

    def test_human_approval_requires_human_actor_and_route_gate_stage(self):
        with self.assertRaises(ValueError): self.shell.append_decision(self.decision(actor="model", stage="intake", approved=True))
        with self.assertRaises(ValueError): self.shell.append_decision(self.decision(stage="coverage", approved=True))

    def test_checkpoint_requires_approval_archives_history_and_resumes(self):
        with self.assertRaises(ValueError): self.shell.save_checkpoint("intake", "completed", mode="create", production_profile="story_montage")
        self.shell.append_decision(self.decision(stage="intake", approved=True))
        checkpoint = self.shell.save_checkpoint("intake", "completed", mode="create", production_profile="story_montage")
        self.shell.save_checkpoint("coverage", "in_progress", mode="create", production_profile="story_montage")
        self.assertEqual(self.shell.resume()["stage"], "coverage")
        self.assertTrue((Path(self.tempdir.name) / "checkpoint-history.jsonl").read_text())
        self.assertEqual(checkpoint["blueprint_sha256"], self.receipt["blueprint_sha256"])

    def test_stage_ledger_rejects_skip_to_delivery(self):
        with self.assertRaises(ValueError): self.shell.save_checkpoint("delivery", "completed")

    def test_completed_stage_cannot_be_silently_regressed(self):
        self.shell.append_decision(self.decision(stage="intake", approved=True))
        self.shell.save_checkpoint("intake", "completed")
        with self.assertRaises(ValueError): self.shell.save_checkpoint("intake", "in_progress")

    def test_earlier_gate_revocation_breaks_resume(self):
        self.shell.append_decision(self.decision(stage="intake", approved=True))
        self.shell.save_checkpoint("intake", "completed")
        self.shell.append_decision(self.decision(revision=2, stage="intake", approved=False))
        with self.assertRaises(ValueError): self.shell.resume()

    def test_latest_approval_revision_can_revoke_a_gate(self):
        self.shell.append_decision(self.decision(stage="intake", approved=True))
        self.shell.save_checkpoint("intake", "completed")
        self.shell.append_decision(self.decision(revision=2, stage="intake", approved=False))
        with self.assertRaises(ValueError): self.shell.save_checkpoint("intake", "completed")

    def test_history_tampering_is_detected_on_resume(self):
        self.shell.append_decision(self.decision(stage="intake", approved=True))
        self.shell.save_checkpoint("intake", "completed")
        self.shell.save_checkpoint("coverage", "completed")
        self.shell.save_checkpoint("candidate_review", "in_progress")
        history = Path(self.tempdir.name) / "checkpoint-history.jsonl"
        value = json.loads(history.read_text().splitlines()[0]); value["checkpoint"]["stage"] = "tampered"
        history.write_text(json.dumps(value) + "\n")
        with self.assertRaises(ValueError): self.shell.resume()

    def test_checkpoint_rejects_tampering_and_wrong_sha(self):
        with self.assertRaises(ValueError): self.shell.save_checkpoint("coverage", blueprint_sha256="f" * 64, mode="create", production_profile="story_montage")
        self.shell.append_decision(self.decision(stage="intake", approved=True))
        self.shell.save_checkpoint("intake", "completed", mode="create", production_profile="story_montage")
        self.shell.save_checkpoint("coverage", "in_progress", mode="create", production_profile="story_montage")
        path = Path(self.tempdir.name) / "checkpoint.json"
        value = json.loads(path.read_text()); value["state"]["tampered"] = True; path.write_text(json.dumps(value))
        with self.assertRaises(ValueError): self.shell.resume()


if __name__ == "__main__": unittest.main()
