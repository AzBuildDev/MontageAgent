import XCTest
@testable import MontageAgent

@MainActor
final class CompletedDeliveryRecoveryAppTests: XCTestCase {
    private func withModel(_ work: (AppModel, URL) async throws -> Void) async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("completed-delivery-recovery-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let script = """
        import json,pathlib,sys,time
        root=pathlib.Path(__file__).resolve().parent.parent
        for line in sys.stdin:
            r=json.loads(line)
            with (root/'commands.log').open('a') as f: f.write(json.dumps(r)+'\\n')
            if r['command']=='list_openmontage_jobs':
                if (root/'started').exists() and (root/'read-fail').exists():
                    print(json.dumps({'id':r.get('id'),'ok':False,'error':{'code':'failed','message':'readback unavailable'}}),flush=True)
                    continue
                result={'jobs':json.loads((root/'jobs.json').read_text()),'native_write_pending':not (root/'done').exists()}
            elif r['command']=='resume_openmontage_source_color':
                jobs=json.loads((root/'jobs.json').read_text())
                child=jobs[1]
                jobs[0].update(source_color_resume_phase='published',source_color_child_plan_path=child['plan_path'])
                (root/'jobs.json').write_text(json.dumps(jobs))
                (root/'done').write_text('done')
                result={'status':'checkpoint_bound_pending_fresh_picture_review','job_id':child['job_id']}
            elif (root/'chain').exists() and r['command'] in {'apply_openmontage_music','render_openmontage_final'}:
                jobs=json.loads((root/'jobs.json').read_text())
                if r['command']=='render_openmontage_final':
                    jobs[0].update(final_status='completed_delivery_recovery_required',final_attempt_generation=1)
                    (root/'jobs.json').write_text(json.dumps(jobs))
                    (root/'done').unlink()
                    print(json.dumps({'id':r.get('id'),'ok':False,'error':{'code':'unknown','message':'render ACK lost'}}),flush=True)
                    continue
                jobs[0]['music_apply_status']='soundtrack_applied_pending_listening_render'
                (root/'jobs.json').write_text(json.dumps(jobs))
                result={}
            else:
                (root/'started').write_text('started')
                while (root/'wait').exists() and not (root/'release').exists(): time.sleep(0.01)
                jobs=json.loads((root/'jobs.json').read_text())
                jobs[0].update(final_status="rendered_pending_review", final_audio_mode="prepared_music", final_output=str(root/"Film.mp4"), final_receipt_path=str(root/"work/current/receipt.json"), final_attempt_generation=2)
                if not (root/'no-readback').exists(): (root/'jobs.json').write_text(json.dumps(jobs))
                (root/'done').write_text('done')
                result={'status':'untrusted_tool_result_only'}
            print(json.dumps({'id':r.get('id'),'ok':True,'result':result}),flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        try FileManager.default.createDirectory(at: root.appendingPathComponent("work/current"), withIntermediateDirectories: true)
        try Data().write(to: root.appendingPathComponent("work/current/receipt.json"))
        let rows: [[String: Any]] = ["current", "other"].map { id in
            ["job_id":id,"plan_path":root.appendingPathComponent("work/\(id)/assembly-plan.json").path,
             "plan_sha256":String(repeating:"a",count:64),"status":"assembled_pending_audio_render",
             "shot_count":1,"duration_seconds":1,"deferred_components":[],"semantic_confirmation_required":false,
             "resolve_backend":"blackmagic-official-stdio-v1","music_apply_status":"soundtrack_applied_pending_listening_render",
             "official_recovered_delivery":true,"picture_check_status":"verified_existing",
             "final_status":"completed_delivery_recovery_required","final_attempt_generation":1]
        }
        try JSONSerialization.data(withJSONObject: rows).write(to: root.appendingPathComponent("jobs.json"))
        let defaults = try XCTUnwrap(UserDefaults(suiteName:"completed-delivery-recovery-\(UUID())"))
        defaults.set(root.path, forKey:"montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey:"montage.pythonExecutable")
        defaults.set(root.appendingPathComponent("runs").path, forKey:"montage.runRoot")
        let model = AppModel(defaults:defaults)
        await model.refreshOpenMontageJobs()
        model.openMontageWorkbenchSelection.select("current", in:model.openMontageJobs)
        try await work(model,root)
    }

    private func mark(_ root: URL, _ name: String) throws {
        try Data().write(to:root.appendingPathComponent(name))
    }

    private func count(_ root: URL) throws -> Int {
        let lines = try String(contentsOf:root.appendingPathComponent("commands.log"),encoding:.utf8).split(separator:"\n")
        return try lines.filter { line in
            let row = try JSONSerialization.jsonObject(with:Data(line.utf8)) as! [String:Any]
            return row["command"] as? String == "reconcile_openmontage_completed_delivery"
        }.count
    }

    private func started(_ root: URL) async throws {
        for _ in 0..<300 {
            if FileManager.default.fileExists(atPath:root.appendingPathComponent("started").path) { return }
            try await Task.sleep(for:.milliseconds(10))
        }
        XCTFail("recovery command never started")
    }

    func testPendingAuthorityAllowsOnlyOneBoundRecoveryAndCanonicalCompletion() async throws {
        try await withModel { model,root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            XCTAssertEqual(model.nativeWritePending,true)
            let success = await model.reconcileOpenMontageCompletedDelivery(job)
            XCTAssertTrue(success)
            XCTAssertEqual(model.nativeWritePending,false)
            XCTAssertEqual(model.currentOpenMontageJob?.finalStatus,"rendered_pending_review")
            XCTAssertEqual(model.currentOpenMontageJob?.canRenderFinal,false)
            XCTAssertEqual(model.currentOpenMontageJob?.canConfirmFinal,true)
            XCTAssertEqual(model.currentOpenMontageJob?.finalAttemptGeneration,2)
            let duplicate = await model.reconcileOpenMontageCompletedDelivery(job)
            XCTAssertFalse(duplicate)
            XCTAssertEqual(try count(root),1)
        }
    }

    func testContinueProductionResumesPartialColorAndRequiresFreshPictureConsent() async throws {
        try await withModel { model, root in
            let path = root.appendingPathComponent("jobs.json")
            var jobs = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: path)) as? [[String:Any]])
            for i in jobs.indices {
                for key in ["final_status", "music_apply_status", "picture_check_status"] {
                    jobs[i].removeValue(forKey: key)
                }
            }
            jobs[0]["source_color_resume_phase"] = "last_cut_pending"
            jobs[0]["source_color_resume_cut"] = 1
            jobs[0]["source_color_execution_status"] = "failed_requires_inspection"
            jobs[0]["frame_capture_receipt"] = root.appendingPathComponent("work/current/frames.json").path
            jobs[1]["frame_capture_receipt"] = root.appendingPathComponent("work/other/frames.json").path
            jobs[1]["picture_frames"] = [0, 10, 20].map { frame in
                ["path": root.appendingPathComponent("work/other/\(frame).png").path,
                 "cut_index": 1, "record_frame": frame] as [String: Any]
            }
            try JSONSerialization.data(withJSONObject: jobs).write(to: path)
            await model.refreshOpenMontageJobs()
            let start = try XCTUnwrap(model.currentOpenMontageJob)
            let result = await model.advanceOpenMontageProduction(start, allowFlash: true)
            XCTAssertEqual(result?.0.jobID, "other")
            XCTAssertEqual(result?.1, .requestFlash)
            XCTAssertEqual(model.nativeWritePending, false)
            let lines = try String(contentsOf:root.appendingPathComponent("commands.log"),encoding:.utf8).split(separator:"\n")
            let operations = try lines.compactMap { line -> [String:Any]? in
                let request = try XCTUnwrap(JSONSerialization.jsonObject(with:Data(line.utf8)) as? [String:Any])
                return request["command"] as? String == "list_openmontage_jobs" ? nil : request
            }
            XCTAssertEqual(operations.compactMap { $0["command"] as? String }, ["resume_openmontage_source_color"])
            let params = try XCTUnwrap(operations.first?["params"] as? [String:String])
            XCTAssertEqual(params["plan_path"], start.planPath)
            XCTAssertEqual(params["plan_sha256"], start.planSHA256)
        }
    }

    func testContinueProductionImportsRendersAndRecoversLostAcknowledgementWithoutReplay() async throws {
        try await withModel { model, root in
            let path = root.appendingPathComponent("jobs.json")
            var rows = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: path)) as? [[String: Any]])
            rows[0].removeValue(forKey: "final_status")
            rows[0].removeValue(forKey: "music_apply_status")
            rows[0]["music_status"] = "soundtrack_ready_for_listening"
            rows[0]["music_receipt_path"] = root.appendingPathComponent("music.json").path
            rows[0]["soundtrack_path"] = root.appendingPathComponent("Soundtrack.wav").path
            try JSONSerialization.data(withJSONObject: rows).write(to: path)
            try mark(root,"chain")
            try mark(root,"done")
            await model.refreshOpenMontageJobs()
            let start = try XCTUnwrap(model.currentOpenMontageJob)
            let result = await model.advanceOpenMontageProduction(start, allowFlash: false)
            XCTAssertEqual(result?.1, .present(.playFinal))
            XCTAssertEqual(result?.0.finalStatus,"rendered_pending_review")
            let lines = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
                .split(separator: "\n")
            let operations = try lines.compactMap { line -> String? in
                let row = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any])
                let command = try XCTUnwrap(row["command"] as? String)
                if command == "list_openmontage_jobs" { return nil }
                let params = try XCTUnwrap(row["params"] as? [String: Any])
                XCTAssertEqual(params["plan_path"] as? String, start.planPath)
                XCTAssertEqual(params["plan_sha256"] as? String, start.planSHA256)
                return command
            }
            XCTAssertEqual(operations, [
                "apply_openmontage_music", "render_openmontage_final", "reconcile_openmontage_completed_delivery"
            ])
        }
    }

    func testFailedCanonicalReadbackRevokesReadyStateWithoutResubmitting() async throws {
        try await withModel { model,root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            try mark(root,"read-fail")
            let success = await model.reconcileOpenMontageCompletedDelivery(job)
            XCTAssertFalse(success)
            if case .failed = model.openMontageJobsReadback {} else { XCTFail("stale jobs remained ready") }
            let duplicate = await model.reconcileOpenMontageCompletedDelivery(job)
            XCTAssertFalse(duplicate)
            XCTAssertEqual(try count(root),1)
        }
    }

    func testToolResultCannotSubstituteForCanonicalPublication() async throws {
        try await withModel { model,root in
            try mark(root,"no-readback")
            let success = await model.reconcileOpenMontageCompletedDelivery(try XCTUnwrap(model.currentOpenMontageJob))
            XCTAssertFalse(success)
            XCTAssertEqual(model.currentOpenMontageJob?.finalStatus,"completed_delivery_recovery_required")
            XCTAssertEqual(try count(root),1)
        }
    }

    func testSelectionABARejectsLateRecoveryResult() async throws {
        try await withModel { model,root in
            try mark(root,"wait")
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let task = Task { await model.reconcileOpenMontageCompletedDelivery(job) }
            try await started(root)
            model.openMontageWorkbenchSelection.select("other",in:model.openMontageJobs)
            model.openMontageWorkbenchSelection.select("current",in:model.openMontageJobs)
            try mark(root,"release")
            let success = await task.value
            XCTAssertFalse(success)
            XCTAssertEqual(model.currentOpenMontageJob?.finalStatus,"completed_delivery_recovery_required")
            XCTAssertEqual(try count(root),1)
        }
    }

    func testConfigurationChangeRejectsLateRecoveryResult() async throws {
        try await withModel { model,root in
            try mark(root,"wait")
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let task = Task { await model.reconcileOpenMontageCompletedDelivery(job) }
            try await started(root)
            model.configuration.workspaceRoot = root.appendingPathComponent("different").path
            try mark(root,"release")
            let success = await task.value
            XCTAssertFalse(success)
            XCTAssertEqual(try count(root),1)
        }
    }
    func testRecoveryRequiresExactSelectedStageAndCannotAuthorizeRendering() async throws {
        try await withModel { model, _ in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            XCTAssertTrue(job.canReconcileCompletedDelivery)
            XCTAssertFalse(job.canRenderFinal)
            XCTAssertEqual(OpenMontageProductionFlow(job:job).action,.reconcileCompletedDelivery)
            let selected = try MontageSelectedOpenMontageContext(job:job,workspaceRoot:model.configuration.workspaceRoot)
            let tool = "mcp__montage-engine__montage_reconcile_openmontage_completed_delivery"
            XCTAssertTrue(ClaudeAppRuntime.isSelectedOpenMontageTool(tool))
            let exact: [String:Any] = ["plan_path":job.planPath,"plan_sha256":job.planSHA256]
            XCTAssertTrue(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:exact,selected:selected))
            var wrong = exact; wrong["plan_sha256"] = String(repeating:"b",count:64)
            XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:wrong,selected:selected))
            let success = await model.reconcileOpenMontageCompletedDelivery(job)
            XCTAssertTrue(success)
            let completed = try XCTUnwrap(model.currentOpenMontageJob)
            let newer = try MontageSelectedOpenMontageContext(job:completed,workspaceRoot:model.configuration.workspaceRoot)
            XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:exact,selected:newer))
        }
    }

}
