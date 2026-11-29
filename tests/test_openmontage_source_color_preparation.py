"""Adversarial preparation tests; no actual Resolve or media processing."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scripts import openmontage_source_color_preparation as prep
from scripts import openmontage_source_color_job as inspection
from scripts.openmontage_source_color import classify_source_color, SDR_TARGET
from scripts.openmontage_resolve import plan_sha256


class SourceColorPreparationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        self.job = self.workspace / "work/openmontage-app-fixture"; self.job.mkdir(parents=True)
        self.paths = [self.workspace / "a.mov", self.workspace / "b.mov"]
        for i, path in enumerate(self.paths): path.write_bytes(bytes([i + 1]) * 16)
        self.plan = {"format": "openmontage-resolve-assembly-1", "shots": [{"source_path": str(p)} for p in self.paths]}
        self.sha = self.plan["plan_sha256"] = plan_sha256(self.plan)
        self.plan_path = self.job / "assembly-plan.json"; self.plan_path.write_text(json.dumps(self.plan))
        self.receipt = {"openmontage_plan_sha256": self.sha, "status": "assembled_pending_audio_render",
            "shots": copy.deepcopy(self.plan["shots"]), "source_timeline": {"id": "original"}, "working_timeline": {"id": "copy"}}
        (self.job / "resolve-receipt.json").write_text(json.dumps(self.receipt))
        self.candidates = [{"timeline_item_id": f"i{i}", "media_pool_item_id": f"m{i}", "item_index": i} for i in range(2)]
        self.geometry = [{"transform": {"RotationAngle": 0}, "crop": {"CropLeft": 0}} for _ in range(2)]
        self.before = ({"id": "copy"}, self.candidates, self.geometry)
        self.pipeline = {"colorScienceMode": "davinciYRGB", "colorSpaceTimeline": "Rec.709 Gamma 2.4",
            "colorSpaceOutput": "Rec.709 Gamma 2.4", "timeline_settings": {"useCustomSettings": "0"},
            **{k: "0" for k in ("hdrMasteringOn", "hdrDolbyControlsOn", "hdr10PlusControlsOn", "separateColorSpaceAndGamma", "isAutoColorManage")}}
        self.native = [{"cut_index": i+1, **{k: v for k,v in self.candidates[i].items() if k != "item_index"},
            "source_path": str(p), "native": {}} for i,p in enumerate(self.paths)]
        self.checked = {"candidates": [{"picture_repair": {"transform_after": g["transform"], "crop_after": g["crop"]}} for g in self.geometry]}
        self.grades = [{"grade": "untouched-0"}, {"grade": "untouched-1"}]
        self.snapshot = {"format": inspection.FORMAT, "job_id": self.job.name, "plan_sha256": self.sha,
            "status": "metadata_inspected_pending_normalization", "grade_applied": False, "visual_verified": False,
            "cst_mapping_verified": False, "snapshot_only": True, "blockers": [], "pipeline": self.pipeline,
            "pipeline_status": "sdr_pipeline_observed", "review_timeline": self.before[0], "review_candidates": self.candidates,
            "review_geometry": self.geometry, "native_source_bindings": self.native,
            "sources": [self.row(p,i+1) for i,p in enumerate(self.paths)]}
        self.inspection_path = self.job / "source-color-inspection-fixture.json"
        self.save_snapshot()
        self.call = AsyncMock(side_effect=AssertionError("Resolve writes/read calls must be mocked"))
        self.live = AsyncMock(return_value=self.before); self.raw = AsyncMock(return_value=self.pipeline)
        self.bindings = AsyncMock(return_value=self.native); self.grade_read = AsyncMock(return_value=self.grades)
        self.picture = Mock(return_value=self.checked)
        for name, mock in [("inspect_live",self.live),("_raw_pipeline",self.raw),("_native_sources",self.bindings),
                           ("read_grades",self.grade_read),("checked_picture",self.picture)]:
            stub=patch.object(prep,name,mock);stub.start();self.addCleanup(stub.stop)
        self.collector = Mock(side_effect=lambda path, native: self.evidence(Path(path),native))
        self.resolver = Mock(return_value={"fixture_verified_recipe": True})

    def fingerprint(self,path):
        stat=path.stat(); fp={"sha256":hashlib.sha256(path.read_bytes()).hexdigest(),"size_bytes":stat.st_size}
        return fp,(stat.st_ino,stat.st_size,stat.st_mtime_ns)
    def evidence(self,path,native):
        return {"source_path":str(path),"native":copy.deepcopy(native),"embedded":{},
            "probe":{"color_space":"bt709","color_transfer":"bt709","color_primaries":"bt709"},"fingerprint":self.fingerprint(path)[0]}
    def row(self,path,index):
        e=self.evidence(path,{})
        return {"evidence":e,"cut_indices":[index],"status":"profile_identified",
            "classification":classify_source_color(e,target_pipeline=SDR_TARGET,current_fingerprint=e["fingerprint"])}
    def save_snapshot(self):
        self.inspection_path.write_text(json.dumps(self.snapshot))
        (self.job / "source-color-current.json").write_text(json.dumps({"receipt_path":str(self.inspection_path),
            "receipt_sha256":hashlib.sha256(self.inspection_path.read_bytes()).hexdigest()}))
    async def prepare(self):
        return await prep.prepare_source_color(self.call,self.workspace,self.job,self.plan,self.receipt,self.sha,
            str(self.inspection_path),collector=self.collector,fingerprinter=self.fingerprint,resolver=self.resolver)
    @property
    def pointer(self):return self.job / "source-color-preparation-current.json"

    async def test_valid_snapshot_prepares_bound_cuts_without_mutations_or_approval(self):
        prep.validate_snapshot(self.snapshot,self.plan)
        result=await self.prepare()
        self.assertEqual(result["source_color_preparation_status"],prep.READY)
        self.assertEqual(result["recipe_bound_cut_count"],2)
        self.assertIs(result["grade_applied"],False);self.assertIs(result["visual_verified"],False)
        self.assertIs(result["requires_separate_execution_approval"],True)
        self.call.assert_not_called()

    async def test_natural_sdr_is_explicit_non_cst_and_retains_picture_gate(self):
        from scripts.openmontage_natural_color import POLICY, validate_preparation
        async def run():
            return await prep.prepare_source_color(self.call,self.workspace,self.job,self.plan,
                self.receipt,self.sha,str(self.inspection_path),collector=self.collector,
                fingerprinter=self.fingerprint,resolver=self.resolver,look="natural_sdr")
        result = await run()
        self.assertEqual(result["source_color_preparation_status"], prep.READY)
        self.assertEqual(result["color_policy"], POLICY)
        self.assertIs(result["source_conversion_applied"], False)
        saved = json.loads(Path(result["source_color_preparation_path"]).read_bytes())
        validate_preparation(saved)
        self.resolver.assert_not_called()
        self.picture.return_value = None
        blocked = await run()
        self.assertIn("picture_review_required", blocked["source_color_preparation_blockers"])
        self.call.assert_not_called()

    async def test_mixed_sony_rec709_preparation_binds_both_and_keeps_picture_gate(self):
        from scripts.openmontage_natural_color import MIXED_POLICY, validate_preparation
        def evidence(path, native):
            value = self.evidence(Path(path), native)
            if Path(path) == self.paths[0]:
                value["probe"] = {}
                value["embedded"] = {"CaptureGammaEquation":"s-log3-cine",
                                     "CaptureColorPrimaries":"s-gamut3-cine"}
            return value
        for row in self.snapshot["sources"]:
            row["evidence"] = evidence(row["evidence"]["source_path"], {})
            row["classification"] = classify_source_color(row["evidence"], target_pipeline=SDR_TARGET,
                current_fingerprint=row["evidence"]["fingerprint"])
        self.save_snapshot()
        async def run():
            return await prep.prepare_source_color(self.call, self.workspace, self.job, self.plan,
                self.receipt, self.sha, str(self.inspection_path), collector=evidence,
                fingerprinter=self.fingerprint, look="natural_sdr")
        result = await run()
        self.assertEqual(result["source_color_preparation_status"], prep.READY)
        self.assertEqual(result["recipe_bound_cut_count"], 2)
        self.assertEqual(result["color_policy"], MIXED_POLICY)
        saved = json.loads(Path(result["source_color_preparation_path"]).read_bytes())
        validate_preparation(saved)
        self.assertEqual([r["recipe"]["source_conversion_applied"] for r in saved["cuts"]], [True, False])
        technical = await prep.prepare_source_color(self.call, self.workspace, self.job, self.plan,
            self.receipt, self.sha, str(self.inspection_path), collector=evidence,
            fingerprinter=self.fingerprint, look="technical_sdr")
        self.assertEqual(technical["source_color_preparation_status"], prep.READY)
        self.assertTrue(technical["technical_baseline"])
        restored = json.loads(Path(technical["source_color_preparation_path"]).read_bytes())
        self.assertNotIn("style_card", restored)
        self.assertTrue(restored["cuts"][0]["recipe"]["native_apply_verified"])
        self.assertTrue(restored["cuts"][1]["recipe"]["preserve_neutral_grade"])
        self.assertNotIn("nodes", restored["cuts"][0]["recipe"])
        self.assertNotIn("nodes", restored["cuts"][1]["recipe"])
        self.picture.return_value = None
        blocked = await run()
        self.assertEqual(blocked["source_color_preparation_status"], prep.BLOCKED)
        self.assertIn("picture_review_required", blocked["source_color_preparation_blockers"])
        self.call.assert_not_called()

    async def test_picture_missing_unknown_pipeline_and_unverified_recipe_block(self):
        baseline=copy.deepcopy(self.snapshot)
        for kind,code in [("picture","picture_review_required"),("unknown","source_profile_needs_evidence"),
                          ("pipeline","unsupported_pipeline"),("recipe","native_recipe_unverified")]:
            with self.subTest(kind=kind):
                self.snapshot=copy.deepcopy(baseline);self.picture.return_value=self.checked
                self.raw.return_value=self.pipeline;self.resolver.side_effect=None
                self.collector.side_effect=lambda path,native:self.evidence(Path(path),native)
                if kind=="picture":self.picture.return_value=None
                if kind=="recipe":self.resolver.side_effect=ValueError("unverified fixture")
                if kind=="pipeline":
                    self.snapshot["pipeline"]["hdrMasteringOn"]="1";self.snapshot["pipeline_status"]="unsupported_pipeline"
                    self.raw.return_value=self.snapshot["pipeline"]
                if kind=="unknown":
                    row=self.snapshot["sources"][0];row["evidence"]["probe"]={};row.pop("classification")
                    try:classify_source_color(row["evidence"],target_pipeline=SDR_TARGET,current_fingerprint=row["evidence"]["fingerprint"])
                    except ValueError as e:row.update(status="needs_evidence",reason=str(e))
                    def unknown(path,native):
                        e=self.evidence(Path(path),native)
                        if path==str(self.paths[0]):e["probe"]={}
                        return e
                    self.collector.side_effect=unknown
                self.save_snapshot();result=await self.prepare()
                self.assertEqual(result["source_color_preparation_status"],prep.BLOCKED)
                self.assertIn(code,result["source_color_preparation_blockers"])
                self.call.assert_not_called()

    async def test_scene_mixed_and_pq_targets_block_without_changing_pipeline(self):
        baseline=copy.deepcopy(self.snapshot)
        targets=[{"colorSpaceTimeline":"Rec.709 (Scene)","colorSpaceOutput":"Rec.709 (Scene)"},
                 {"colorSpaceOutput":"Rec.709 (Scene)"},
                 {"colorSpaceTimelineGamma":"ST2084"},
                 {"colorSpaceOutputGamma":"PQ"}]
        for change in targets:
            with self.subTest(change=change):
                self.snapshot=copy.deepcopy(baseline)
                self.snapshot["pipeline"].update(change)
                self.raw.return_value=self.snapshot["pipeline"]
                self.save_snapshot()
                before=copy.deepcopy(self.snapshot["pipeline"])
                result=await self.prepare()
                self.assertEqual(result["source_color_preparation_status"],prep.BLOCKED)
                self.assertIn("technical_target_pipeline_unverified",result["source_color_preparation_blockers"])
                self.assertEqual(self.snapshot["pipeline"],before)
                saved=json.loads(Path(json.loads(self.pointer.read_text())["receipt_path"]).read_text())
                self.assertEqual(saved["pipeline"],before)
        self.call.assert_not_called()

    async def test_recipe_binding_change_on_recheck_preserves_previous_pointer(self):
        await self.prepare()
        previous=self.pointer.read_bytes()
        count=len(list(self.job.glob("source-color-preparation-*.json")))
        self.resolver.reset_mock()
        self.resolver.side_effect=[{"fixture_verified_recipe":True}, {"fixture_verified_recipe":"changed-binding"}]
        with self.assertRaisesRegex(ValueError,"recipe changed during preparation"):
            await self.prepare()
        self.assertEqual(self.resolver.call_count,2)
        self.assertEqual(self.pointer.read_bytes(),previous)
        self.assertEqual(len(list(self.job.glob("source-color-preparation-*.json"))),count)
        self.call.assert_not_called()

    async def test_rehashed_cut_coverage_and_binding_tampering_rejected(self):
        original=copy.deepcopy(self.snapshot)
        mutations=[lambda v:v["sources"][0].update(cut_indices=[True]),lambda v:v["sources"][0].update(cut_indices=[1,1]),
            lambda v:v["sources"].pop(),lambda v:v["sources"][0].update(cut_indices=[3]),
            lambda v:v["native_source_bindings"][0].update(timeline_item_id="other"),
            lambda v:v["sources"][0]["evidence"].update(source_path=str(self.paths[1])),
            lambda v:v["sources"][0]["evidence"].update(native={"Input Gamma":"Apple Log"}),
            lambda v:v["native_source_bindings"][0].update(source_path="relative.mov"),
            lambda v:v["sources"][0].update(status="needs_evidence",reason="hidden")]
        for index,mutate in enumerate(mutations):
            with self.subTest(index=index):
                self.snapshot=copy.deepcopy(original);mutate(self.snapshot);self.save_snapshot()
                with self.assertRaises(ValueError):prep.validate_snapshot(self.snapshot,self.plan)
                with self.assertRaises(ValueError):await self.prepare()
                self.assertFalse(self.pointer.exists())
        self.collector.assert_not_called()

    async def test_precollection_live_native_or_pipeline_mismatch_is_stale(self):
        for kind in ["native", "pipeline"]:
            with self.subTest(kind=kind):
                native=copy.deepcopy(self.native); pipeline=copy.deepcopy(self.pipeline)
                if kind=="native": native[0]["native"]={"Input Gamma":"Apple Log"}
                if kind=="pipeline": pipeline["hdrMasteringOn"]="1"
                self.bindings.return_value=native; self.raw.return_value=pipeline
                with self.assertRaisesRegex(ValueError,"stale"):
                    await self.prepare()
                self.assertFalse(self.pointer.exists())
        self.collector.assert_not_called()

    async def test_stale_source_and_later_collection_changes_earlier_source_rejected(self):
        old=self.paths[0].read_bytes();self.paths[0].write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError,"metadata or content changed"):await self.prepare()
        self.assertFalse(self.pointer.exists());self.paths[0].write_bytes(old)
        def mutate_earlier(path,native):
            e=self.evidence(Path(path),native)
            if path==str(self.paths[1]):self.paths[0].write_bytes(b"race")
            return e
        self.collector.side_effect=mutate_earlier
        with self.assertRaisesRegex(ValueError,"changed during preparation"):await self.prepare()
        self.assertFalse(self.pointer.exists())

    async def test_publication_races_preserve_previous_pointer(self):
        await self.prepare();previous=self.pointer.read_bytes();count=len(list(self.job.glob("source-color-preparation-*.json")))
        original_snapshot=copy.deepcopy(self.snapshot);original_plan=self.plan_path.read_bytes()
        for kind in ["plan","pointer","grade","geometry"]:
            with self.subTest(kind=kind):
                self.snapshot=copy.deepcopy(original_snapshot);self.save_snapshot();self.plan_path.write_bytes(original_plan)
                self.grade_read.side_effect=None;self.live.side_effect=None
                if kind=="grade":self.grade_read.side_effect=[self.grades,[{"grade":"changed"}]]
                if kind=="geometry":self.live.side_effect=[self.before,(self.before[0],self.candidates,[{}])]
                def collect(path,native):
                    e=self.evidence(Path(path),native)
                    if path==str(self.paths[1]):
                        if kind=="plan":self.plan_path.write_text(json.dumps({**self.plan,"shots":[]}))
                        if kind=="pointer":
                            self.snapshot["blockers"].append("changed");self.save_snapshot()
                    return e
                self.collector.side_effect=collect
                with self.assertRaises(ValueError):await self.prepare()
                self.assertEqual(self.pointer.read_bytes(),previous)
                self.assertEqual(len(list(self.job.glob("source-color-preparation-*.json"))),count)
        self.call.assert_not_called()

    async def test_rehashed_preparation_approval_flags_rejected_by_state(self):
        await self.prepare();pointer=json.loads(self.pointer.read_text());path=Path(pointer["receipt_path"])
        original=path.read_bytes();original_pointer=self.pointer.read_bytes()
        for key in ["grade_applied","visual_verified"]:
            with self.subTest(key=key):
                value=json.loads(original);value[key]=True;path.write_text(json.dumps(value))
                self.pointer.write_text(json.dumps({**pointer,"receipt_sha256":hashlib.sha256(path.read_bytes()).hexdigest()}))
                with self.assertRaises(ValueError):prep.preparation_state(self.job,self.sha)
        path.write_bytes(original);self.pointer.write_bytes(original_pointer)


if __name__=="__main__":unittest.main()
