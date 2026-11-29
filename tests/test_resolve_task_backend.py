import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import resolve_task_backend as route
from scripts import resolve_internal_transport as transport
from scripts.openmontage_resolve import plan_sha256
from scripts import macos_app_bridge as bridge


class TaskBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.job = self.root / 'work/openmontage-app-fixture'
        self.job.mkdir(parents=True)
        self.path = self.job / 'assembly-plan.json'

    def plan(self, backend=None):
        value = {'format': 'openmontage-resolve-assembly-1', 'shots': []}
        if backend is not None:
            value['resolve_backend'] = backend
        value['plan_sha256'] = plan_sha256(value)
        self.path.write_text(json.dumps(value))
        return value['plan_sha256']

    def test_old_plan_route_is_readonly_and_ignores_new_deployment_policy(self):
        sha = self.plan()
        before = sorted(p.name for p in self.job.iterdir())
        (self.root / 'work' / route.POLICY).write_text(json.dumps({
            'format': 'montage-resolve-backend-policy-1', 'backend': route.OFFICIAL}))
        self.assertEqual(route.deployment_backend(self.root), route.OFFICIAL)
        self.assertEqual(route.task_backend(self.root, str(self.path), sha),
                         {'backend': route.LEGACY, 'binding_status': 'legacy_unbound'})
        self.assertEqual(before, sorted(p.name for p in self.job.iterdir()))

    def test_official_plan_and_pin_survive_policy_switch_and_reject_missing_pin(self):
        sha = self.plan(route.OFFICIAL)
        with self.assertRaisesRegex(ValueError, 'missing or changed'):
            route.task_backend(self.root, str(self.path), sha)
        route.bind_new_job(self.root, str(self.path), sha)
        self.assertEqual(route.deployment_backend(self.root), route.OFFICIAL)
        self.assertEqual(route.task_backend(self.root, str(self.path), sha)['backend'], route.OFFICIAL)
        (self.job / route.PIN).unlink()
        with self.assertRaisesRegex(ValueError, 'no fallback'):
            route.task_backend(self.root, str(self.path), sha)

    def test_same_task_cannot_change_backend_even_with_rehashed_plan(self):
        sha = self.plan(route.OFFICIAL)
        route.bind_new_job(self.root, str(self.path), sha)
        for backend in [None, route.LEGACY, 'unrecognized']:
            sha = self.plan(backend)
            with self.assertRaises(ValueError):
                route.task_backend(self.root, str(self.path), sha)

    def test_incomplete_creative_publication_cannot_open_or_create_an_assembly(self):
        sha = self.plan(route.OFFICIAL)
        route.bind_new_job(self.root, str(self.path), sha)
        (self.job / route.CREATIVE_PENDING).write_text('{}')
        for operation in (route.task_backend, route.bind_new_job):
            with self.assertRaisesRegex(ValueError, '尚未完成发布'):
                operation(self.root, str(self.path), sha)
        result = bridge._command({'command':'list_openmontage_jobs','params':{'workspace_root':str(self.root)}})
        self.assertEqual(result['jobs'],[])

    def test_unknown_after_dispatch_cannot_be_rebound(self):
        sha = self.plan(route.OFFICIAL)
        (self.job / 'execution-attempt.json').write_text('{"status":"unknown"}')
        with self.assertRaisesRegex(ValueError, 'attempted task'):
            route.bind_new_job(self.root, str(self.path), sha)
        self.assertFalse((self.job / route.PIN).exists())

    def test_pin_symlink_hardlink_extra_fields_and_duplicate_keys_rejected(self):
        sha = self.plan(route.OFFICIAL)
        route.bind_new_job(self.root, str(self.path), sha)
        pin = self.job / route.PIN
        original = pin.read_text()
        pin.write_text(original[:-1] + ',"backend":"montage-legacy-v1"}')
        with self.assertRaises(ValueError): route.task_backend(self.root, str(self.path), sha)
        pin.write_text(original[:-1] + ',"extra":true}')
        with self.assertRaises(ValueError): route.task_backend(self.root, str(self.path), sha)
        pin.unlink(); target = self.job / 'other.json'; target.write_text(original); pin.symlink_to(target)
        with self.assertRaises(ValueError): route.task_backend(self.root, str(self.path), sha)
        pin.unlink(); pin.hardlink_to(target)
        with self.assertRaises(ValueError): route.task_backend(self.root, str(self.path), sha)

    def test_invalid_policy_does_not_become_legacy_default(self):
        policy = self.root / 'work' / route.POLICY
        for value in [{}, {'format': 'montage-resolve-backend-policy-1', 'backend': 'unknown'},
                      {'format': 'montage-resolve-backend-policy-1', 'backend': route.OFFICIAL, 'code': 'x'}]:
            policy.write_text(json.dumps(value))
            with self.assertRaises(ValueError): route.deployment_backend(self.root)

    def test_explicit_null_or_nontext_backend_is_not_a_legacy_plan(self):
        for value in [None, True, [], {}]:
            plan = {'format': 'openmontage-resolve-assembly-1', 'resolve_backend': value}
            plan['plan_sha256'] = plan_sha256(plan)
            self.path.write_text(json.dumps(plan))
            with self.assertRaises(ValueError):
                route.task_backend(self.root, str(self.path), plan['plan_sha256'])

    def test_color_apply_public_bridge_uses_only_exact_official_adapter(self):
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        params={'plan_path':str(self.path),'plan_sha256':sha,'prepared_receipt_path':str(self.job/'prepared.json')}
        with patch('scripts.resolve_color_apply_backend.apply_official_source_color',new_callable=AsyncMock,
                   return_value={'status':'source_color_applied_pending_picture_review'}) as apply, \
             patch.object(transport,'_config',side_effect=AssertionError('legacy fallback forbidden')):
            result=bridge._command({'command':'execute_openmontage_source_color',
                'params':{'workspace_root':str(self.root),**params}})
            self.assertEqual(result['status'],'source_color_applied_pending_picture_review')
            apply.assert_awaited_once_with(self.root,params)
        marker=self.root/'work'/'.resolve-active-native-write.json';marker.write_text('{}')
        with self.assertRaisesRegex(ValueError,'待核对'):
            route.guard_bridge_command(self.root,'execute_openmontage_source_color',params)

    def test_public_color_apply_rejects_smuggled_fields_before_adapter(self):
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        base={'workspace_root':str(self.root),'plan_path':str(self.path),'plan_sha256':sha,
              'prepared_receipt_path':str(self.job/'prepared.json')}
        for key,value in [('skip_validation',True),('confirm',True),('backend','legacy'),
                          ('drx_path','/foreign.drx'),('timeline_id','foreign')]:
            with self.subTest(key=key), \
                    patch('scripts.resolve_color_apply_backend.apply_official_source_color',new_callable=AsyncMock) as apply, \
                    patch.object(transport,'_config',side_effect=AssertionError('legacy fallback forbidden')):
                with self.assertRaisesRegex(ValueError,'exact job and prepared receipt'):
                    bridge._command({'command':'execute_openmontage_source_color','params':{**base,key:value}})
                apply.assert_not_awaited()

    def test_public_color_apply_forged_preparation_never_starts_native_client(self):
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        params={'workspace_root':str(self.root),'plan_path':str(self.path),'plan_sha256':sha,
                'prepared_receipt_path':str(self.job/'missing-prepared.json')}
        with patch('scripts.resolve_production_backend.OfficialMCP') as client, \
                patch.object(transport,'_config',side_effect=AssertionError('legacy fallback forbidden')):
            with self.assertRaises((ValueError,FileNotFoundError)):
                bridge._command({'command':'execute_openmontage_source_color','params':params})
            client.assert_not_called()
        self.assertFalse((self.job/'source-color-execution-claim.json').exists())
        self.assertFalse(list(self.job.glob('native-official-color-execution-*')))

    def test_unmigrated_direct_entries_refuse_official_task_before_legacy_connection(self):
        from scripts import (openmontage_preview as preview, openmontage_style as style,
            openmontage_effects as effects, openmontage_retime_job as retime,
            openmontage_revision as revision, openmontage_native_history as history)
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        plan=str(self.path); workspace=self.root
        calls=[lambda:preview.run_preview(workspace,plan,sha,'render'),
               lambda:style.run_style_preparation(workspace,plan,sha),
               lambda:effects.run_dissolve_inspection(workspace,plan,sha,12),
               lambda:effects.run_dissolve_preparation(workspace,plan,sha,[]),
               lambda:effects.run_dissolve_execution(workspace,plan,sha,'/prepared'),
               lambda:retime.run_retime_inspection(workspace,plan,sha),
               lambda:retime.run_retime_preparation(workspace,plan,sha,[]),
               lambda:retime.run_retime_execution(workspace,plan,sha,'/prepared'),
               lambda:revision.run_music_version(workspace,plan,sha),
               lambda:history.run_native_recovery(workspace,plan,sha,'/prepared','a'*64)]
        with patch('scripts.direct_v2_resolve._server_from_config',side_effect=AssertionError('legacy bridge used')):
            for call in calls:
                with self.subTest(call=call), self.assertRaisesRegex(ValueError,'不能改走旧连接'):
                    asyncio.run(call())

    def test_official_working_copy_routes_without_legacy_fallback(self):
        from scripts import openmontage_preview as preview
        from unittest.mock import AsyncMock
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        with patch('scripts.resolve_navigation_backend.navigate_existing_assembly',new_callable=AsyncMock,
                   return_value={'status':'opened_existing_working_copy'}) as navigate, \
             patch.object(preview,'stdio_client',side_effect=AssertionError('legacy bridge used')):
            result=asyncio.run(preview.run_open_working_copy(self.root,str(self.path),sha))
            self.assertEqual(result['job_id'],self.path.parent.name)
            navigate.assert_awaited_once_with(self.root,str(self.path),sha)
            navigate.side_effect=ValueError('official failure')
            with self.assertRaisesRegex(ValueError,'official failure'):
                asyncio.run(preview.run_open_working_copy(self.root,str(self.path),sha))
        route.guard_bridge_command(self.root,'open_openmontage_working_copy',
                {'plan_path':str(self.path),'plan_sha256':sha})

    def test_official_working_copy_respects_existing_native_barrier(self):
        from scripts import openmontage_preview as preview
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        (self.root/'work'/'.resolve-active-native-write.json').write_text('{}')
        with patch.object(preview,'stdio_client',side_effect=AssertionError('legacy bridge used')):
            with self.assertRaisesRegex(ValueError,'待核对'):
                asyncio.run(preview.run_open_working_copy(self.root,str(self.path),sha))

    def test_unsupported_official_business_rejected_before_any_dispatch(self):
        sha = self.plan(route.OFFICIAL)
        route.bind_new_job(self.root, str(self.path), sha)
        (self.job / 'resolve-receipt.json').write_text(json.dumps({'source_color_variant': {'publication_kind': 'checkpoint_recovery'}}))
        with patch.object(transport, '_config', side_effect=AssertionError('legacy config must not be read')):
            with self.assertRaisesRegex(ValueError, 'exact assembled working duplicate'):
                asyncio.run(transport.maybe_execute_internal_business(self.root, 'render_final', {
                    'plan_path': str(self.path), 'plan_sha256': sha,'audio_mode':'picture_only'}))
        commands=('render_openmontage_preview','execute_openmontage_style','execute_openmontage_retime','execute_openmontage_effects')
        with patch('scripts.resolve_production_backend.execute_official_business',new_callable=AsyncMock) as official, \
                patch.object(transport,'maybe_execute_internal_business',new_callable=AsyncMock) as legacy, \
                patch('scripts.openmontage_resolve.execute_assembly_plan',new_callable=AsyncMock) as native:
            for command in commands:
                with self.assertRaisesRegex(ValueError,'尚未迁移'):
                    bridge._command({'command':command,'params':{'workspace_root':str(self.root),
                        'plan_path':str(self.path),'plan_sha256':sha}})
            official.assert_not_awaited();legacy.assert_not_awaited();native.assert_not_awaited()
        self.assertFalse((self.job / 'execution-attempt.json').exists())

    def test_catalog_contains_only_closed_basic_bridge_commands(self):
        self.assertEqual(route.OFFICIAL_BUSINESS_COMMANDS,frozenset({'execute_openmontage_edit','open_openmontage_working_copy',
            'create_openmontage_capture_continuation',
            'inspect_openmontage_picture','commit_openmontage_picture_review',
            'review_openmontage_picture_ai','adopt_openmontage_picture_ai',
            'inspect_openmontage_source_color','prepare_openmontage_source_color','execute_openmontage_source_color','resume_openmontage_source_color',
            'prepare_openmontage_color_balance','apply_openmontage_color_balance','check_openmontage_color_balance','revise_openmontage_color_balance',
            'review_openmontage_color_balance',
            'prepare_openmontage_creative_finishing','apply_openmontage_creative_finishing','review_openmontage_creative_finishing',
            'inspect_openmontage_creative_delivery_inputs','publish_openmontage_creative_delivery',
            'prepare_openmontage_hdr_technical_candidates','inspect_openmontage_hdr_managed_plan','apply_openmontage_hdr_technical_candidates',
            'render_openmontage_hdr_pq_review','reconcile_openmontage_hdr_pq_queue','revise_openmontage_hdr_pq_peak',
            'analyze_openmontage_hdr_creative_dolby','export_openmontage_hdr_master','confirm_openmontage_hdr_master',
            'export_openmontage_compact_delivery',
            'prepare_openmontage_music','apply_openmontage_music','reconcile_openmontage_music','reconcile_openmontage_delivery_settings','reconcile_openmontage_delivery_start','reconcile_openmontage_completed_delivery','render_openmontage_final','commit_openmontage_final_review'}))

    def test_official_picture_api_still_requires_consent_and_adopts_through_official_review(self):
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        base={'workspace_root':str(self.root),'plan_path':str(self.path),'plan_sha256':sha}
        capture=str(self.job/'preview'/'operation.json')
        with self.assertRaisesRegex(ValueError,'允许'):
            bridge._command({'command':'review_openmontage_picture_ai','params':{
                **base,'frame_capture_receipt':capture,'cloud_images_approved':False}})
        report=str(self.job/'ai'/'operation.json')
        reviews=[{'path':'verified sample'}]
        with patch('scripts.openmontage_picture_ai.accepted_ai_reviews',return_value=reviews), \
             patch('scripts.resolve_production_backend.execute_official_business',new_callable=AsyncMock,
                   return_value={'status':'picture_checked'}) as official:
            bridge._command({'command':'adopt_openmontage_picture_ai','params':{**base,'ai_report_path':report}})
            official.assert_awaited_once_with(self.root,'commit_picture_review', {
                'plan_path':str(self.path),'plan_sha256':sha,'ai_report_path':report,'reviews':reviews})

    def test_accepted_basic_bridges_use_exact_official_factory_without_legacy_config(self):
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        expected={'status':'fixture_official_business_returned'}
        base={'plan_path':str(self.path),'plan_sha256':sha}
        cases=(('execute_openmontage_edit','assemble',{},{}),
            ('inspect_openmontage_picture','capture_picture',{},{}),
            ('commit_openmontage_picture_review','commit_picture_review',{'reviews':[]},{'reviews':[],'ai_report_path':None}),
            ('inspect_openmontage_source_color','inspect_source_color',{},{}),
            ('prepare_openmontage_source_color','prepare_source_color',
                {'inspection_receipt_path':'/fixture-inspection.json','look':'natural_sdr'},
                {'inspection_receipt_path':'/fixture-inspection.json','look':'natural_sdr'}))
        self.assertTrue({row[0] for row in cases} <= route.OFFICIAL_BUSINESS_COMMANDS)
        for command,action,params,business_params in cases:
            with self.subTest(command=command), \
                    patch('scripts.resolve_production_backend.execute_official_business',new_callable=AsyncMock,return_value=expected) as official, \
                    patch.object(transport,'_config',side_effect=AssertionError('legacy config must not be read')), \
                    patch('scripts.openmontage_resolve.execute_assembly_plan',new_callable=AsyncMock,side_effect=AssertionError('legacy SDK must not run')) as legacy:
                actual=bridge._command({'command':command,'params':{'workspace_root':str(self.root),**base,**params}})
                self.assertEqual(actual,expected)
                official.assert_awaited_once_with(self.root,action,{**base,**business_params})
                legacy.assert_not_awaited()

    def test_capability_catalog_does_not_change_absent_policy_or_existing_legacy_pin(self):
        self.assertEqual(route.deployment_backend(self.root),route.OFFICIAL)
        sha=self.plan(route.LEGACY);route.bind_new_job(self.root,str(self.path),sha)
        before={p:p.read_bytes() for p in (self.path,self.job/route.PIN)}
        (self.root/'work'/route.POLICY).write_text(json.dumps({'format':'montage-resolve-backend-policy-1','backend':route.OFFICIAL}))
        for command in route.OFFICIAL_BUSINESS_COMMANDS:
            with self.assertRaisesRegex(ValueError,'旧 MCP 已停用'):
                route.guard_bridge_command(self.root,command,{'plan_path':str(self.path),'plan_sha256':sha})
        self.assertEqual(route.task_backend(self.root,str(self.path),sha)['backend'],route.LEGACY)
        self.assertEqual(before,{p:p.read_bytes() for p in before})

    def test_pending_native_authority_blocks_connect_and_production_before_dispatch(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        params={'workspace_root':str(self.root),'plan_path':str(self.path),'plan_sha256':sha}
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION):
            pending=self.root/'work'/name;pending.write_text('{}')
            with patch('scripts.resolve_connection.inspect_connection',new_callable=AsyncMock) as connect, \
                    patch('scripts.resolve_production_backend.execute_official_business',new_callable=AsyncMock) as official:
                for command in ('connect_resolve_connection',*(route.OFFICIAL_BUSINESS_COMMANDS-{'reconcile_openmontage_music','reconcile_openmontage_delivery_settings','reconcile_openmontage_delivery_start','reconcile_openmontage_completed_delivery','reconcile_openmontage_hdr_pq_queue','export_openmontage_compact_delivery'})):
                    with self.assertRaisesRegex(ValueError,'待核对'):bridge._command({'command':command,'params':params})
                connect.assert_not_awaited();official.assert_not_awaited()
            with patch('scripts.openmontage_compact_export.export_compact_delivery', return_value={'status':'fixture'}) as export:
                self.assertEqual(bridge._command({'command':'export_openmontage_compact_delivery','params':params}),
                                 {'status':'fixture'})
                export.assert_called_once_with(self.root,str(self.path),sha)
            route.guard_bridge_command(self.root,'inspect_resolve_connection',params)
            pending.unlink()

    def test_pending_creative_recovery_allows_only_its_apply_command(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        params={'plan_path':str(self.path),'plan_sha256':sha}
        (self.root/'work'/ACTIVE_NATIVE_WRITE).write_text('{}')
        module='scripts.resolve_creative_apply_recovery.'
        with patch(module+'pending_creative_apply',return_value=None), \
                patch(module+'pending_creative_export',return_value='active') as recovery:
            route.guard_bridge_command(self.root,'apply_openmontage_creative_finishing',params)
            recovery.assert_called_once_with(self.root,str(self.path),sha)
            with self.assertRaisesRegex(ValueError,'待核对'):
                route.guard_bridge_command(self.root,'review_openmontage_creative_finishing',params)
            recovery.return_value='retired'
            with self.assertRaisesRegex(ValueError,'待核对'):
                route.guard_bridge_command(self.root,'apply_openmontage_creative_finishing',params)

    def test_pending_music_reconciliation_dispatches_only_its_closed_handler(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        (self.root/'work'/ACTIVE_NATIVE_WRITE).write_text('{}')
        params={'workspace_root':str(self.root),'plan_path':str(self.path),'plan_sha256':sha}
        with patch('scripts.resolve_music_reconciliation_publication.reconcile_music',new_callable=AsyncMock,
                   return_value={'status':'fixture'}) as recover:
            self.assertEqual(bridge._command({'command':'reconcile_openmontage_music','params':params}),{'status':'fixture'})
            recover.assert_awaited_once_with(self.root,str(self.path),sha)
            for extra in ({'confirm':True},{'run_root':'/tmp'},{'music_receipt_path':'/tmp/music'}):
                with self.assertRaisesRegex(ValueError,'only the exact'):
                    bridge._command({'command':'reconcile_openmontage_music','params':{**params,**extra}})
            self.assertEqual(recover.await_count,1)

    def test_pending_delivery_recovery_dispatches_only_its_closed_handler(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        (self.root/'work'/ACTIVE_NATIVE_WRITE).write_text('{}')
        params={'workspace_root':str(self.root),'plan_path':str(self.path),'plan_sha256':sha}
        with patch('scripts.resolve_delivery_restart.recover_delivery_settings',new_callable=AsyncMock,
                   return_value={'status':'fixture'}) as recover:
            self.assertEqual(bridge._command({'command':'reconcile_openmontage_delivery_settings','params':params}),{'status':'fixture'})
            recover.assert_awaited_once_with(self.root,str(self.path),sha)
            for extra in ({'confirm':True},{'run_root':'/tmp'},{'music_receipt_path':'/tmp/music'}):
                with self.assertRaisesRegex(ValueError,'only the exact'):
                    bridge._command({'command':'reconcile_openmontage_delivery_settings','params':{**params,**extra}})
            self.assertEqual(recover.await_count,1)

    def test_pending_start_recovery_dispatches_only_its_closed_handler(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE
        sha=self.plan(route.OFFICIAL);route.bind_new_job(self.root,str(self.path),sha)
        (self.root/'work'/ACTIVE_NATIVE_WRITE).write_text('{}')
        params={'workspace_root':str(self.root),'plan_path':str(self.path),'plan_sha256':sha}
        with patch('scripts.resolve_delivery_start_restart.recover_delivery_start',new_callable=AsyncMock,
                   return_value={'status':'fixture'}) as recover:
            self.assertEqual(bridge._command({'command':'reconcile_openmontage_delivery_start','params':params}),{'status':'fixture'})
            recover.assert_awaited_once_with(self.root,str(self.path),sha)
            for extra in ({'confirm':True},{'run_root':'/tmp'},{'music_receipt_path':'/tmp/music'}):
                with self.assertRaisesRegex(ValueError,'only the exact'):
                    bridge._command({'command':'reconcile_openmontage_delivery_start','params':{**params,**extra}})
            self.assertEqual(recover.await_count,1)

    def test_recovery_tool_summary_never_dumps_full_dependency_or_native_queue_maps(self):
        value={'status':'verified','mode':'restart_after_no_start','anchors':{str(i):'a'*64 for i in range(2048)},
            'retained_jobs':[{'row':{'private_field':'x'*65000}}],'selection_binding':{'publication_path':'/local/proof.json','publication_sha256':'b'*64},
            'original_outcome':'unknown','new_render_authorized':False,'final_film':False}
        summary=bridge._bounded_recovery_result(value)
        self.assertEqual(summary['anchor_count'],2048);self.assertNotIn('anchors',summary);self.assertNotIn('retained_jobs',summary)
        self.assertLess(len(json.dumps(summary)),1024);self.assertFalse(summary['new_render_authorized'])

    def test_new_plan_embeds_route_in_hash_without_mutating_callers_plan(self):
        (self.root / 'work' / route.POLICY).write_text(json.dumps({
            'format': 'montage-resolve-backend-policy-1', 'backend': route.OFFICIAL}))
        plan = {'format': 'openmontage-resolve-assembly-1', 'shots': [], 'duration_seconds': 1,
                'deferred_components': []}
        plan['plan_sha256'] = plan_sha256(plan)
        original = dict(plan)
        result = bridge._store_openmontage_plan(self.root, ({}, {}, {}, {}), plan, None)
        self.assertEqual(plan, original)
        self.assertNotEqual(result['plan_sha256'], plan['plan_sha256'])
        self.assertEqual(route.task_backend(self.root, result['plan_path'], result['plan_sha256'])['backend'], route.OFFICIAL)

    def test_plan_payload_cannot_override_deployment_backend(self):
        plan = {'format': 'openmontage-resolve-assembly-1', 'resolve_backend': route.LEGACY,
                'plan_sha256': 'a' * 64, 'shots': [], 'duration_seconds': 1, 'deferred_components': []}
        with self.assertRaises(bridge.BlueprintError):
            bridge._store_openmontage_plan(self.root, ({}, {}, {}, {}), plan, None)
        self.assertEqual(len(list((self.root / 'work').glob('openmontage-app-*'))), 1)

    def test_dolby_finishing_intent_is_bound_to_the_official_plan_and_refuses_sdr_render(self):
        from scripts.resolve_production_backend import execute_official_business
        (self.root / 'work' / route.POLICY).write_text(json.dumps({
            'format': 'montage-resolve-backend-policy-1', 'backend': route.OFFICIAL}))
        plan = {'format': 'openmontage-resolve-assembly-1', 'shots': [{}],
                'duration_seconds': 1, 'deferred_components': []}
        intent = {'film_type': '旅行纪实', 'creative_direction': '保留高光', 'evidence_cuts': [1],
                  'delivery': 'dolby_vision'}
        result = bridge._store_openmontage_plan(self.root, ({}, {}, {}, {}),
            plan, {'brief': {'metadata': {'montage_finishing': intent}}, 'scene_plan': {}})
        self.assertNotIn('finishing_intent', plan)
        saved = json.loads(Path(result['plan_path']).read_text())
        self.assertEqual(result['finishing_intent'], intent)
        self.assertEqual(saved['finishing_intent'], intent)
        self.assertEqual(plan_sha256(saved), result['plan_sha256'])
        jobs = bridge._command({'command': 'list_openmontage_jobs',
                                'params': {'workspace_root': str(self.root)}})['jobs']
        self.assertEqual([item['finishing_intent'] for item in jobs if item['plan_path'] == result['plan_path']], [intent])
        with patch('scripts.openmontage_preview.load_job',
                   return_value=(Path(result['plan_path']).parent, saved, {})), self.assertRaisesRegex(ValueError, 'Dolby Vision'):
            asyncio.run(execute_official_business(self.root, 'render_final', {
                'plan_path': result['plan_path'], 'plan_sha256': result['plan_sha256'],
                'audio_mode': 'prepared_music'}))
        saved['finishing_intent']['delivery'] = 'sdr'
        Path(result['plan_path']).write_text(json.dumps(saved))
        with self.assertRaisesRegex(ValueError, 'plan changed'):
            route.task_backend(self.root, result['plan_path'], result['plan_sha256'])

    def test_finishing_intent_rejects_wrong_evidence_and_ambiguous_delivery(self):
        intent = {'film_type': '人物短片', 'creative_direction': '自然肤色',
                  'evidence_cuts': [1], 'delivery': 'sdr'}
        def parse(value):
            return bridge._openmontage_finishing_intent(
                {'brief': {'metadata': {'montage_finishing': value}}}, 2)
        self.assertEqual(parse(intent), intent)
        self.assertIsNone(bridge._openmontage_finishing_intent({'brief': {}}, 2))
        for overrides in ({'evidence_cuts': [True]}, {'evidence_cuts': [2, 2]},
                          {'evidence_cuts': [3]}, {'delivery': 'hdr'}):
            with self.subTest(overrides=overrides), self.assertRaises(bridge.BlueprintError):
                parse({**intent, **overrides})

    def test_finishing_card_and_cited_catalog_evidence_are_bound_to_the_plan(self):
        (self.root / 'work' / route.POLICY).write_text(json.dumps({
            'format': 'montage-resolve-backend-policy-1', 'backend': route.OFFICIAL}))
        time = {'source_in_seconds': 2, 'source_out_seconds': 3}
        shots = [{**time, 'semantic_selection': {'source': 'local_verified', 'summary': '行人从街角走向市场 / 行人从街角走向市场'}},
                 {**time, 'source_path': '/private/旅行纪录片.mp4', 'reason': '看起来像旅行片'},
                 {**time, 'semantic_selection': {'status': 'accepted_qwen4b',
                     'report': {'summary': '摊主在摊位上拿起水果'}}},
                 {**time, 'semantic_selection': {'source': 'local_verified', 'summary': '行人从街角走向市场'}},
                 {**time, 'semantic_selection': {'source': 'local_verified', 'summary': '人物.mp4 has local visual observations.'}}]
        plan = {'format': 'openmontage-resolve-assembly-1', 'shots': shots,
                'duration_seconds': 3, 'deferred_components': []}
        card = {'palette': '市场自然色', 'white_balance': '保留环境光', 'contrast_density': '柔和',
                'black_point': '保留暗部', 'highlight_behavior': '保留白棚纹理', 'saturation': '克制',
                'skin_handling': '肤色自然', 'texture': '保留细节'}
        intent = {'film_type': '旅行纪实', 'creative_direction': '自然的街头观察', 'evidence_cuts': [1, 2, 3, 4, 5],
                  'delivery': 'dolby_vision', 'style_card': card}
        def documents(value):
            return {'brief': {'metadata': {'montage_finishing': value}}, 'scene_plan': {}}
        with self.assertRaises(bridge.BlueprintError):
            bridge._openmontage_finishing_intent(documents({**intent, 'style_card': {**card, 'hdr_constraints': '改用SDR'}}), 5)
        saved_result = bridge._store_openmontage_plan(self.root, ({}, {}, {}, {}), plan, documents(intent))
        saved = json.loads(Path(saved_result['plan_path']).read_text())
        evidence = {'clips': [{'cut_index': 1, 'summary': '行人从街角走向市场', **time},
                              {'cut_index': 3, 'summary': '摊主在摊位上拿起水果', **time}], 'requested_cut_count': 5}
        self.assertEqual(saved['finishing_evidence'], evidence)
        self.assertEqual(saved['finishing_intent']['style_card']['reference_source'], intent['creative_direction'])
        self.assertIn('禁用 SDR LUT', saved['finishing_intent']['style_card']['hdr_constraints'])
        jobs = bridge._command({'command': 'list_openmontage_jobs',
                                'params': {'workspace_root': str(self.root)}})['jobs']
        job = next(item for item in jobs if item['plan_path'] == saved_result['plan_path'])
        self.assertEqual(job['finishing_evidence'], evidence)
        saved['finishing_evidence']['clips'][0]['summary'] = '这里没有行人'
        Path(saved_result['plan_path']).write_text(json.dumps(saved))
        with self.assertRaisesRegex(ValueError, 'plan changed'):
            route.task_backend(self.root, saved_result['plan_path'], saved_result['plan_sha256'])


if __name__ == '__main__':
    unittest.main()
