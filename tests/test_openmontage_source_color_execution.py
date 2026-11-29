import copy
import json
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scripts import openmontage_source_color_execution as execution
from scripts.source_color_receipts import publish_json, read_object_with_sha


class PreparedTechnicalReadbackTests(unittest.TestCase):
    def test_isolated_workspace_reads_a_shared_dist_bundle_without_accepting_unrelated_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            host=Path(tmp).resolve()
            scripts=Path('scripts/resources/source-color/native-cst-v2')
            current=host/'dist/Current.app/Contents/Resources/bridge'
            previous=host/'dist/Previous.app/Contents/Resources/bridge'/scripts/'sony.drx'
            expected={'path':str(current/scripts/'sony.drx')}
            recipe={'path':str(previous)}
            with patch.object(execution,'__file__',str(current/'scripts/openmontage_source_color_execution.py')):
                self.assertEqual(execution._retained_technical_recipe_path(recipe,expected,host/'work/isolated'/scripts),previous)
                self.assertIsNone(execution._retained_technical_recipe_path(recipe,expected,host/'unrelated'/scripts))

    def test_proof_reads_earlier_bound_bundle_but_writes_require_current_recipe(self):
        from scripts.source_color_registry import DJI_MAVIC_4_PRO_DLOG

        for profile,family in ((DJI_MAVIC_4_PRO_DLOG, 'dji-sdr-v1'), ('sony_sgamut3cine_slog3', 'native-cst-v2')):
            with self.subTest(profile=profile):
                self.check_retained_bundle(profile,family)

    def check_retained_bundle(self,profile,family):
        from scripts.source_color_registry import TECHNICAL_LOOK, technical_source_recipe

        target = 'rec709_gamma24_sdr'
        expected = technical_source_recipe(profile, target_pipeline=target)
        installed = Path(expected['path'])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            job = root / 'work/job'
            job.mkdir(parents=True)
            retained_root = root / 'scripts/resources/source-color/native-cst-v2'
            old = root / 'dist/Previous Candidate.app/Contents/Resources/bridge/scripts/resources/source-color' / family / installed.name
            old.parent.mkdir(parents=True)
            old.write_bytes(installed.read_bytes())
            receipt = job / 'prepared.json'
            recipe = {**expected, 'path': str(old)}
            value = {'look': TECHNICAL_LOOK, 'target_pipeline': target, 'cuts': [{'recipe': recipe}]}
            state = {'source_color_preparation_status': execution.READY, 'source_color_preparation_path': str(receipt)}

            def publish():
                publish_json(receipt, value)
                _, digest = read_object_with_sha(receipt)
                publish_json(job / 'source-color-preparation-current.json', {'receipt_path': str(receipt), 'receipt_sha256': digest})
                return digest

            with patch.object(execution, 'preparation_state', return_value=state), \
                    patch('scripts.resolve_source_color_recovery.reject_replay'):
                digest = publish()
                self.assertEqual(execution.load_prepared(job, 'plan', str(receipt), retained_template_root=retained_root), (value, digest))
                with self.assertRaises(ValueError):
                    execution.load_prepared(job, 'plan', str(receipt))
                old.write_bytes(b'changed template')
                with self.assertRaises(ValueError):
                    execution.load_prepared(job, 'plan', str(receipt), retained_template_root=retained_root)
                fake = root / old.name
                fake.write_bytes(installed.read_bytes())
                recipe['path'] = str(fake)
                publish()
                with self.assertRaises(ValueError):
                    execution.load_prepared(job, 'plan', str(receipt), retained_template_root=retained_root)

    def test_only_readback_can_verify_the_registered_workspace_copy(self):
        from scripts.source_color_registry import TECHNICAL_LOOK, technical_source_recipe

        target = 'rec709_gamma24_sdr'
        expected = technical_source_recipe('sony_sgamut3cine_slog3', target_pipeline=target)
        installed = Path(expected['path'])
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp).resolve()
            retained = job / installed.name
            retained.write_bytes(installed.read_bytes())
            receipt = job / 'prepared.json'
            recipe = {**expected, 'path': str(retained)}
            value = {'look': TECHNICAL_LOOK, 'target_pipeline': target, 'cuts': [{'recipe': recipe}]}
            state = {'source_color_preparation_status': execution.READY,
                     'source_color_preparation_path': str(receipt)}

            def publish():
                publish_json(receipt, value)
                _, digest = read_object_with_sha(receipt)
                publish_json(job / 'source-color-preparation-current.json',
                             {'receipt_path': str(receipt), 'receipt_sha256': digest})
                return digest

            with patch.object(execution, 'preparation_state', return_value=state), \
                    patch('scripts.resolve_source_color_recovery.reject_replay'):
                digest = publish()
                self.assertEqual(execution.load_prepared(job, 'plan', str(receipt),
                    retained_template_root=job), (value, digest))
                with self.assertRaises(ValueError):
                    execution.load_prepared(job, 'plan', str(receipt))
                alternate = job / 'alternate.drx'
                alternate.write_bytes(retained.read_bytes())
                recipe['path'] = str(alternate)
                publish()
                with self.assertRaises(ValueError):
                    execution.load_prepared(job, 'plan', str(receipt), retained_template_root=job)
                recipe['path'] = str(retained)
                publish()
                retained.write_bytes(b'changed template')
                with self.assertRaises(ValueError):
                    execution.load_prepared(job, 'plan', str(receipt), retained_template_root=job)


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve(); self.job = self.workspace/'work/openmontage-app-parent'
        self.job.mkdir(parents=True); self.sha='approved'
        self.plan={'shots':[{'source_path':'/fixture/one'},{'source_path':'/fixture/two'}]}
        self.parent={'id':'parent','index':1,'name':'Parent'}
        self.child={'id':'child','index':2,'name':''}
        self.parent_candidates=[{'timeline_item_id':'p1'},{'timeline_item_id':'p2'}]
        self.child_candidates=[{'timeline_item_id':'c1'},{'timeline_item_id':'c2'}]
        for candidates in (self.parent_candidates,self.child_candidates):
            for i,candidate in enumerate(candidates):
                candidate['frames']=[{'record_frame':i*24+f} for f in (0,12,23)]
        self.geometry=[{},{}]; self.receipt={'project':{'name':'Fixture'},'timeline_fps':24}
        template=self.workspace/'template.drx';template.write_bytes(b'approved fixture template')
        self.recipe={'profile':'sony_sgamut3cine_slog3','path':str(template),
                     'sha256':hashlib.sha256(template.read_bytes()).hexdigest()}
        self.prepared={'inspection_receipt_path':'fixture-inspection','cuts':[{'cut_index':i,'recipe':self.recipe} for i in [1,2]],
            'review_timeline':self.parent,'review_candidates':self.parent_candidates,'review_geometry':self.geometry,
            'pipeline':{'target':'fixture'},'target_pipeline':'rec709_gamma24_sdr','before_grades':[{'item':'parent-grade'}]}
        self.prepared_path=str(self.job/'prepared.json'); self.current=1;self.calls=[];self.final_drift=False
        self.original={'kind':'neutral'};self.converted={'kind':'converted'}
        self.fresh=AsyncMock(side_effect=lambda *a,**k:copy.deepcopy(self.prepared))
        self.snapshot=AsyncMock(return_value={'immutable':'parent'})
        for name,replacement in {
            'load_prepared':Mock(side_effect=lambda *a:(copy.deepcopy(self.prepared),'digest')),
            'prepare_source_color':self.fresh,'inspect_live':AsyncMock(side_effect=self.inspect),
            '_raw_pipeline':AsyncMock(return_value=self.prepared['pipeline']),
            'read_grades':AsyncMock(return_value=self.prepared['before_grades']),
            'export_clip_grade':AsyncMock(side_effect=self.export),
            'native_grade_content':lambda p:p,'verify_native':Mock(return_value={'verified':True,'template_sha256':self.recipe['sha256']}),
            'resolve_source_color_template':Mock(return_value=self.recipe),
            'capture_frames':AsyncMock(return_value=[{'path':'retained-frame'}]),
            'load_job':Mock(return_value=(self.job,self.plan,self.receipt))}.items():
            p=patch.object(execution,name,replacement);p.start();self.addCleanup(p.stop)
        self.audio=AsyncMock(return_value=[{'items':[]}])
        for name,replacement in [('audio_tracks',self.audio),('source_snapshot',self.snapshot)]:
            p=patch('scripts.openmontage_audio.'+name,replacement);p.start();self.addCleanup(p.stop)

    async def inspect(self,*a):
        return (self.parent,self.parent_candidates,self.geometry) if self.current==1 else (self.child,self.child_candidates,self.geometry)

    async def call(self,tool,action,params=None):
        self.calls.append((tool,action,params));params=params or {}
        if action=='get_page':return {'page':'edit'}
        if action=='export_project':Path(params['path']).write_bytes(b'backup');return {'success':True}
        if action=='duplicate':self.child['name']=params['name'];return {'success':True}
        if action=='list':return {'timelines':[self.parent,self.child]}
        if action=='set_current':self.current=params['index'];return {'success':True}
        if action=='get_items':return {'items':self.child_candidates}
        if action=='get_unique_id':return {'id':self.child_candidates[params['item_index']]['timeline_item_id']}
        if action=='add_version':self.version=params['name'];return {'success':True}
        if action=='get_current_version':return {'version':{'versionName':self.version,'versionType':0}}
        if action in ('safe_apply_drx','save','open_page'):return {'success':True}
        raise AssertionError((tool,action))

    async def export(self,call,advanced,candidate,folder,fps):
        folder.mkdir();p=folder/'grade.drx';p.write_text('fixture')
        name=folder.name
        parsed=self.converted if name.startswith(('applied-grade','final-grade','captured-grade')) else self.original
        if self.final_drift and name=='final-grade-1':parsed={'kind':'changed earlier cut'}
        return p,copy.deepcopy(parsed)

    async def advanced(self,*a):return copy.deepcopy(self.converted)

    async def execute(self):
        return await execution.execute_source_color(self.call,self.advanced,self.workspace,self.job,
            self.plan,self.receipt,self.sha,self.prepared_path)

    def operation(self):
        pointer,_=read_object_with_sha(self.job/'source-color-execution-current.json')
        return Path(pointer['receipt_path'])

    async def test_success_creates_child_preserves_parent_and_requires_new_picture_review(self):
        result=await self.execute();op,_=read_object_with_sha(self.operation())
        self.assertEqual(result['source_color_execution_status'],execution.SUCCESS)
        self.assertFalse(result['visual_verified']);self.assertTrue(result['requires_picture_review'])
        self.assertEqual(result['continuation_job'], {'job_id': self.operation().parent.name,
            'plan_path': str(self.operation().parent/'assembly-plan.json'),
            'plan_sha256': self.sha, 'requires_picture_review': True})
        self.assertNotEqual(self.operation().parent,self.job)
        preview,_=read_object_with_sha(self.operation().parent/'preview-current.json')
        self.assertEqual(preview['picture_verification'],'pending')
        self.assertEqual(self.snapshot.await_count,2)
        self.assertEqual(len(op['applied']),2)
        with self.assertRaises(ValueError):await self.execute()

    async def test_technical_sdr_preserves_rec709_and_only_converts_registered_log(self):
        from scripts.source_color_registry import TECHNICAL_LOOK, technical_source_recipe
        neutral = technical_source_recipe('tagged_rec709', target_pipeline=self.prepared['target_pipeline'])
        self.prepared.update(look=TECHNICAL_LOOK, cuts=[{'cut_index':1, 'recipe':neutral},
                                                       {'cut_index':2, 'recipe':self.recipe}])

        async def export(call, advanced, candidate, folder, fps):
            path, graph = await self.export(call, advanced, candidate, folder, fps)
            return path, (copy.deepcopy(self.original) if candidate['timeline_item_id'] == 'c1' else graph)

        async def advanced(action, args):
            self.assertEqual(action, 'parse')
            return copy.deepcopy(self.original if Path(args['drxPath']).name == '1.approved.drx' else self.converted)

        def verify(mode, path, *args):
            if mode == 'neutral':
                return {'neutral': True}
            self.assertEqual(mode, 'roundtrip')
            return {'template_sha256': hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                    'export_drx_sha256': hashlib.sha256(Path(args[0]).read_bytes()).hexdigest()}

        with patch.object(execution, 'export_clip_grade', side_effect=export), \
             patch.object(execution, 'verify_native', side_effect=verify) as verify_mock, \
             patch.object(execution, 'technical_source_recipe', side_effect=lambda profile, **_:
                          neutral if profile == 'tagged_rec709' else self.recipe):
            result = await execution.execute_source_color(self.call, advanced, self.workspace, self.job,
                self.plan, self.receipt, self.sha, self.prepared_path)
        self.assertEqual(result['source_color_execution_status'], execution.SUCCESS)
        self.assertEqual(sum(call.args[0] == 'roundtrip' for call in verify_mock.call_args_list), 3)
        value, _ = read_object_with_sha(self.operation())
        self.assertTrue(value['technical_baseline'])
        self.assertNotIn('style_card', value)
        self.assertEqual([entry['proof']['source_conversion_applied'] for entry in value['applied']], [False, True])
        variant, _ = read_object_with_sha(self.operation().parent/'resolve-receipt.json')
        self.assertTrue(variant['source_color_variant']['technical_baseline'])
        self.assertTrue(result['requires_picture_review'])

    async def test_natural_look_uses_no_cst_and_retains_native_proof_and_claim(self):
        from scripts import openmontage_natural_color as natural
        self.recipe = natural.recipe("tagged_rec709", target_pipeline="rec709_gamma24_sdr")
        self.prepared.update(look=natural.LOOK, color_policy=natural.POLICY,
            style_card=natural.CARD, style_card_sha256=natural.digest(natural.CARD),
            cuts=[{"cut_index": i, "recipe": self.recipe} for i in (1, 2)])
        neutral = dict(id=1, enabled=True, keyframed=False, params={})
        self.original = {"nodes": [neutral]}
        self.converted = {"nodes": [neutral,
            dict(id=2, enabled=True, keyframed=False, params={"gain": dict(r=1.025,g=1.025,b=1.025)}),
            dict(id=3, enabled=True, keyframed=False, params={"offset": dict(r=-.008,g=-.008,b=-.008)})],
            "connections": [{"from":1,"to":2,"sourcePort":64,"targetPort":64},
                            {"from":2,"to":3,"sourcePort":64,"targetPort":64}]}
        async def advanced(action, args):
            if action == "merge":
                Path(args["outputPath"]).write_text("authored natural fixture")
            return copy.deepcopy(self.converted)
        with patch.object(execution, "resolve_source_color_template", side_effect=AssertionError("CST used")), \
             patch.object(execution, "verify_native", return_value={"neutral":True}) as verify:
            result = await execution.execute_source_color(self.call,advanced,self.workspace,self.job,
                self.plan,self.receipt,self.sha,self.prepared_path)
        self.assertEqual(result["source_color_execution_status"], execution.SUCCESS)
        self.assertEqual(sum(args.args[0] == "natural-authored" for args in verify.call_args_list), 2)
        self.assertTrue(all(args.args[0] in ("neutral", "natural-authored") for args in verify.call_args_list))
        op,_=read_object_with_sha(self.operation())
        self.assertEqual(op["color_policy"], natural.POLICY)
        self.assertFalse(op["source_conversion_applied"])
        self.assertTrue(all(row["proof"]["native_readback_verified"] for row in op["applied"]))
        self.assertFalse(op["visual_verified"])
        with self.assertRaises(ValueError): await self.execute()

    async def test_mixed_execution_binds_each_recipe_and_retains_readback_evidence(self):
        from scripts import openmontage_natural_color as natural
        sony = natural.recipe("sony_sgamut3cine_slog3", target_pipeline="rec709_gamma24_sdr")
        rec709 = natural.recipe("tagged_rec709", target_pipeline="rec709_gamma24_sdr")
        cuts = [{"cut_index": i, "recipe": r} for i, r in enumerate((sony, rec709), 1)]
        self.prepared.update(look=natural.LOOK, cuts=cuts, **natural.preparation_policy(cuts),
            job_id=self.job.name, plan_sha256=self.sha, status="source_color_prepared_pending_execution")
        self.prepared_path = str(self.job / "source-color-preparation-mixed.json")
        publish_json(Path(self.prepared_path), self.prepared)
        _, prepared_sha = read_object_with_sha(Path(self.prepared_path))
        self.original = {"nodes": [dict(id=1, enabled=True, keyframed=False, params={})]}
        cst = {"nodes": [{**self.original["nodes"][0], "fixture_cst": True}]}
        graphs = {}
        async def advanced(action, args):
            if action == "merge":
                base = cst if args["basePath"].endswith(".source-cst.drx") else self.original
                graph = {"nodes": copy.deepcopy(base["nodes"]) + [
                    dict(id=2, enabled=True, keyframed=False, params={"gain": dict(r=1.025,g=1.025,b=1.025)}),
                    dict(id=3, enabled=True, keyframed=False, params={"offset": dict(r=-.008,g=-.008,b=-.008)})],
                    "connections": [{"from":1,"to":2,"sourcePort":64,"targetPort":64},
                                    {"from":2,"to":3,"sourcePort":64,"targetPort":64}]}
                graphs[Path(args["outputPath"]).stem.split(".")[0]] = graph
                Path(args["outputPath"]).write_text(json.dumps(graph))
                return {}
            path = Path(args["drxPath"])
            return copy.deepcopy(cst) if path.name.endswith(".source-cst.drx") else json.loads(path.read_text())
        async def export(call, advanced, candidate, folder, fps):
            folder.mkdir(); path = folder / "grade.drx"
            is_applied = folder.name.startswith(("applied-", "final-", "captured-"))
            parsed = graphs[folder.name.rsplit("-",1)[1]] if is_applied else self.original
            path.write_text(json.dumps(parsed)); return path, copy.deepcopy(parsed)
        native_calls = []
        def verify(mode, *paths):
            native_calls.append((mode, paths))
            if mode == "neutral": return {"neutral_native_body_verified": True}
            return {"native_tool_bytes_verified": True, "parameter_container_sha256": "a"*64,
                "template_sha256": hashlib.sha256(Path(paths[0]).read_bytes()).hexdigest(),
                "export_drx_sha256": hashlib.sha256(Path(paths[1]).read_bytes()).hexdigest()}
        with patch.object(execution, "load_prepared", side_effect=lambda *a:(copy.deepcopy(self.prepared),prepared_sha)), \
             patch.object(execution, "export_clip_grade", side_effect=export), \
             patch.object(execution, "verify_native", side_effect=verify):
            result = await execution.execute_source_color(self.call, advanced, self.workspace, self.job,
                self.plan, self.receipt, self.sha, self.prepared_path)
        self.assertEqual(result["source_color_execution_status"], execution.SUCCESS)
        child = self.operation().parent
        operation, _ = read_object_with_sha(self.operation())
        receipt, _ = read_object_with_sha(child / "resolve-receipt.json")
        items = [{"id":"c1"}, {"id":"c2"}]
        variant = receipt["source_color_variant"]
        natural.validate_mixed_child(operation, variant, items, child)
        self.assertTrue(operation["source_conversion_applied"])
        self.assertFalse(operation["applied"][1]["proof"]["source_conversion_applied"])
        self.assertFalse((child / "2.source-cst.drx").exists())
        self.assertEqual([m for m, _ in native_calls].count("composite-authored"), 1)
        self.assertEqual([m for m, _ in native_calls].count("composite-cst"), 3)
        self.assertEqual(sum(action=="safe_apply_drx" for _,action,_ in self.calls), 2)
        for change in (
            lambda o: o["applied"][0]["proof"].pop("native_export_sha256"),
            lambda o: o["applied"][0]["proof"]["source_conversion_proof"].pop("export_drx_sha256"),
            lambda o: o["applied"][0].update(timeline_item_id="c2"),
            lambda o: o.update(prepared_sha256="b"*64),
            lambda o: o.update(parent_job_id="../openmontage-app-parent"),
            lambda o: o["applied"][0].update(recipe=rec709),
            lambda o: o["applied"][1]["proof"].update(source_conversion_applied=True),
        ):
            bad = copy.deepcopy(operation); change(bad)
            with self.assertRaises(ValueError): natural.validate_mixed_child(bad, variant, items, child)
        (child / "1.approved.drx").chmod(0o600)
        (child / "1.approved.drx").write_text("changed")
        with self.assertRaises(ValueError): natural.validate_mixed_child(operation, variant, items, child)
        with self.assertRaises(ValueError): await self.execute()

    async def test_stale_preparation_inputs_rejected_before_mutation_or_claim(self):
        for reason in ['fingerprint','current plan','inspection']:
            self.fresh.side_effect=ValueError(reason)
            with self.subTest(reason=reason),self.assertRaises(ValueError):await self.execute()
            self.assertEqual(self.calls,[])
            self.assertFalse((self.job/'source-color-execution-claim.json').exists())
        self.fresh.side_effect=None;self.fresh.return_value={**self.prepared,'pipeline':{'changed':True}}
        with self.assertRaises(ValueError):await self.execute()
        self.assertEqual(self.calls,[])

    async def test_variants_and_audio_rejected_without_mutation(self):
        for key in ['retime_variant','effects_variant','style_variant','source_color_variant']:
            self.receipt[key]={'unsupported':True}
            with self.subTest(key=key),self.assertRaises(ValueError):await self.execute()
            del self.receipt[key]
        self.audio.return_value=[{'items':[{'id':'audio'}]}]
        with self.assertRaises(ValueError):await self.execute()
        self.assertEqual(self.calls,[])

    async def test_failed_native_export_retains_claim_and_cannot_replay(self):
        with patch.object(execution,'verify_native',side_effect=ValueError('nonneutral original')):
            with self.assertRaises(ValueError):await self.execute()
        self.assertNotIn('duplicate',[action for _,action,_ in self.calls])
        op,_=read_object_with_sha(self.operation());self.assertEqual(op['status'],'failed_requires_inspection')
        before=len(self.calls)
        with self.assertRaises(ValueError):await self.execute()
        self.assertEqual(len(self.calls),before)

    async def test_media_offline_image_rejection_stops_before_duplicate_or_grade_and_keeps_claim(self):
        from scripts.resolve_capture_backend import png_artifact, png_picture_health
        fixture=Path(__file__).parent/'fixtures/resolve-placeholder/media-offline-zh.png'
        async def rejected_export(*args):
            health=png_picture_health(png_artifact(fixture.resolve(),(1920,1080)))
            self.assertEqual(health['status'],'rejected_known_media_offline')
            raise ValueError('Media Offline image health rejection after verified native export')
        with patch.object(execution,'export_clip_grade',side_effect=rejected_export):
            with self.assertRaisesRegex(ValueError,'Media Offline'):await self.execute()
        actions=[action for _,action,_ in self.calls]
        self.assertNotIn('duplicate',actions);self.assertNotIn('add_version',actions);self.assertNotIn('safe_apply_drx',actions)
        operation,_=read_object_with_sha(self.operation())
        self.assertEqual(operation['status'],'failed_requires_inspection')
        self.assertTrue((self.job/'source-color-execution-claim.json').is_file())
        before=len(self.calls)
        with self.assertRaises(ValueError):await self.execute()
        self.assertEqual(len(self.calls),before)

    async def test_changed_native_application_rejected(self):
        async def wrong(*a):return {'kind':'wrong CST'}
        with self.assertRaisesRegex(ValueError,'export differs'):
            await execution.execute_source_color(self.call,wrong,self.workspace,self.job,self.plan,self.receipt,self.sha,self.prepared_path)
        op,_=read_object_with_sha(self.operation());self.assertEqual(op['status'],'failed_requires_inspection')

    async def test_later_application_changing_earlier_cut_rejected(self):
        self.final_drift=True
        with self.assertRaisesRegex(ValueError,'previous grade changed'):await self.execute()
        op,_=read_object_with_sha(self.operation());self.assertEqual(len(op['applied']),2)
        self.assertEqual(op['status'],'failed_requires_inspection')

    async def test_rehashed_status_or_approval_tampering_rejected(self):
        await self.execute();path=self.operation();value,_=read_object_with_sha(path)
        for updates in [{'visual_verified':True},{'grade_applied':False},{'status':'approved'}, {'child_plan_path':'/outside'}]:
            bad={**value,**updates};publish_json(path,bad);_,digest=read_object_with_sha(path)
            publish_json(self.job/'source-color-execution-current.json',{'receipt_path':str(path),'receipt_sha256':digest})
            with self.subTest(updates=updates),self.assertRaises(ValueError):execution.execution_state(self.job,self.sha)

    async def test_stale_prepared_pointer_and_preexisting_claim_rejected(self):
        with patch.object(execution,'load_prepared',side_effect=ValueError('stale pointer')):
            with self.assertRaises(ValueError):await self.execute()
        (self.job/'source-color-execution-claim.json').write_text('retained attempt')
        with self.assertRaises(ValueError):await self.execute()
        self.assertEqual(self.calls,[])

    async def test_publication_readback_difference_keeps_attempt_claim(self):
        reader=execution.read_object_with_sha
        def altered(path,*args):
            value,digest=reader(path,*args)
            if Path(path).name=='source-color-operation.json':value={**value,'status':'tampered'}
            return value,digest
        with patch.object(execution,'read_object_with_sha',side_effect=altered):
            with self.assertRaisesRegex(ValueError,'before publication'):await self.execute()
        self.assertTrue((self.job/'source-color-execution-claim.json').is_file())
        self.assertEqual(self.calls,[])
        with self.assertRaises(ValueError):await self.execute()

    async def test_capture_mutating_grade_is_rejected_after_frame_extraction(self):
        export=self.export
        async def changed(*args):
            path,parsed=await export(*args)
            if args[3].name=='captured-grade-1':parsed={'kind':'capture-time mutation'}
            return path,parsed
        with patch.object(execution,'export_clip_grade',side_effect=changed):
            with self.assertRaises(ValueError):await self.execute()
        op,_=read_object_with_sha(self.operation());self.assertEqual(op['status'],'failed_requires_inspection')

    async def test_parent_hidden_grade_change_is_rejected_even_when_public_metadata_matches(self):
        export=self.export
        async def changed(*args):
            path,parsed=await export(*args)
            if args[3].name=='parent-grade-1':parsed={'kind':'hidden parent curve changed'}
            return path,parsed
        with patch.object(execution,'export_clip_grade',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'parent grade content changed'):await self.execute()
        op,_=read_object_with_sha(self.operation());self.assertEqual(op['status'],'failed_requires_inspection')
        self.assertFalse((self.operation().parent/'assembly-plan.json').exists())

    async def test_publication_guard_runs_before_child_receipt_and_plan_and_can_block(self):
        async def reject(child,variant,plan,operation,capture):
            self.assertFalse((child/'assembly-plan.json').exists());self.assertFalse((child/'resolve-receipt.json').exists())
            self.assertEqual(operation['status'],execution.SUCCESS)
            raise ValueError('closed publication rejected')
        with self.assertRaisesRegex(ValueError,'closed publication rejected'):
            await execution.execute_source_color(self.call,self.advanced,self.workspace,self.job,self.plan,self.receipt,self.sha,self.prepared_path,before_publish=reject)
        op,_=read_object_with_sha(self.operation());self.assertEqual(op['status'],'failed_requires_inspection')
        self.assertTrue((self.job/'source-color-execution-claim.json').exists())
        self.assertFalse((self.operation().parent/'assembly-plan.json').exists())

    async def test_official_execution_without_trusted_guard_stops_before_claim_or_native_calls(self):
        from scripts.resolve_task_backend import OFFICIAL
        self.plan['resolve_backend']=OFFICIAL
        with self.assertRaisesRegex(ValueError,'trusted publication guard'):await self.execute()
        self.assertFalse((self.job/'source-color-execution-claim.json').exists());self.assertEqual(self.calls,[])

    async def test_original_template_change_after_pin_cannot_change_apply_bytes(self):
        call=self.call
        async def changed(tool,action,params=None):
            if action=='duplicate':Path(self.recipe['path']).write_bytes(b'changed original after pin')
            return await call(tool,action,params)
        await execution.execute_source_color(changed,self.advanced,self.workspace,self.job,self.plan,self.receipt,self.sha,self.prepared_path)
        applies=[p['path'] for _,action,p in self.calls if action=='safe_apply_drx']
        self.assertTrue(applies)
        for name in applies:
            self.assertNotEqual(name,self.recipe['path'])
            self.assertEqual(hashlib.sha256(Path(name).read_bytes()).hexdigest(),self.recipe['sha256'])

    async def test_pinned_bytes_or_proof_hash_mismatch_rejected(self):
        with patch.object(execution,'verify_native',return_value={'template_sha256':'0'*64}):
            with self.assertRaisesRegex(ValueError,'approved bytes'):await self.execute()

    async def test_pinned_bytes_changed_before_apply_rejected(self):
        # Verify the actual target in the pin helper, independent of naming.
        pin=execution.pin_recipe
        def corrupt(recipe,target):pin(recipe,target);target.chmod(0o600);target.write_bytes(b'tampered')
        with patch.object(execution,'pin_recipe',side_effect=corrupt):
            with self.assertRaisesRegex(ValueError,'approved bytes'):
                await self.execute()

    async def test_page_restore_failure_warns_without_overriding_success(self):
        call=self.call
        async def restore_fail(tool,action,params=None):
            if action=='open_page' and params=={'page':'edit'}:raise OSError('restore failed')
            return await call(tool,action,params)
        result=await execution.execute_source_color(restore_fail,self.advanced,self.workspace,self.job,self.plan,self.receipt,self.sha,self.prepared_path)
        self.assertEqual(result['source_color_execution_status'],execution.SUCCESS)
        self.assertTrue(result['warnings'])
        self.assertTrue((self.operation().parent/'page-restore-warning.json').is_file())

    async def test_get_page_failure_publishes_canonical_failed_attempt(self):
        call=self.call
        async def unavailable(tool,action,params=None):
            if action=='get_page':raise OSError('page unavailable')
            return await call(tool,action,params)
        with self.assertRaises(OSError):
            await execution.execute_source_color(unavailable,self.advanced,self.workspace,self.job,self.plan,self.receipt,self.sha,self.prepared_path)
        self.assertEqual(execution.execution_state(self.job,self.sha)['source_color_execution_status'],'failed_requires_inspection')
        self.assertNotIn('continuation_job', execution.execution_state(self.job,self.sha))


if __name__=='__main__':unittest.main()
