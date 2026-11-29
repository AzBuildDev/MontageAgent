import XCTest
@testable import MontageAgent

@MainActor
final class DeliveryStartRecoveryAppTests: XCTestCase {
    private func withModel(_ work: (AppModel, URL) async throws -> Void) async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("delivery-start-recovery-\(UUID())")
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
            else:
                (root/'started').write_text('started')
                while (root/'wait').exists() and not (root/'release').exists(): time.sleep(0.01)
                jobs=json.loads((root/'jobs.json').read_text())
                jobs[0].update(final_status=None,final_attempt_generation=2)
                if not (root/'no-readback').exists(): (root/'jobs.json').write_text(json.dumps(jobs))
                (root/'done').write_text('done')
                result={'status':'untrusted_tool_result_only'}
            print(json.dumps({'id':r.get('id'),'ok':True,'result':result}),flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let rows: [[String: Any]] = ["current", "other"].map { id in
            ["job_id":id,"plan_path":root.appendingPathComponent("work/\(id)/assembly-plan.json").path,
             "plan_sha256":String(repeating:"a",count:64),"status":"assembled_pending_audio_render",
             "shot_count":1,"duration_seconds":1,"deferred_components":[],"semantic_confirmation_required":false,
             "resolve_backend":"blackmagic-official-stdio-v1","music_apply_status":"soundtrack_applied_pending_listening_render",
             "official_recovered_delivery":true,"picture_check_status":"verified_existing",
             "final_status":"delivery_start_recovery_required","final_attempt_generation":1]
        }
        try JSONSerialization.data(withJSONObject: rows).write(to: root.appendingPathComponent("jobs.json"))
        let defaults = try XCTUnwrap(UserDefaults(suiteName:"delivery-start-recovery-\(UUID())"))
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
            return row["command"] as? String == "reconcile_openmontage_delivery_start"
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
            let success = await model.reconcileOpenMontageDeliveryStart(job)
            XCTAssertTrue(success)
            XCTAssertEqual(model.nativeWritePending,false)
            XCTAssertNil(model.currentOpenMontageJob?.finalStatus)
            XCTAssertEqual(model.currentOpenMontageJob?.canRenderFinal,true)
            XCTAssertEqual(model.currentOpenMontageJob?.finalAttemptGeneration,2)
            let duplicate = await model.reconcileOpenMontageDeliveryStart(job)
            XCTAssertFalse(duplicate)
            XCTAssertEqual(try count(root),1)
        }
    }

    func testFailedCanonicalReadbackRevokesReadyStateWithoutResubmitting() async throws {
        try await withModel { model,root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            try mark(root,"read-fail")
            let success = await model.reconcileOpenMontageDeliveryStart(job)
            XCTAssertFalse(success)
            if case .failed = model.openMontageJobsReadback {} else { XCTFail("stale jobs remained ready") }
            let duplicate = await model.reconcileOpenMontageDeliveryStart(job)
            XCTAssertFalse(duplicate)
            XCTAssertEqual(try count(root),1)
        }
    }

    func testToolResultCannotSubstituteForCanonicalPublication() async throws {
        try await withModel { model,root in
            try mark(root,"no-readback")
            let success = await model.reconcileOpenMontageDeliveryStart(try XCTUnwrap(model.currentOpenMontageJob))
            XCTAssertFalse(success)
            XCTAssertEqual(model.currentOpenMontageJob?.finalStatus,"delivery_start_recovery_required")
            XCTAssertEqual(try count(root),1)
        }
    }

    func testSelectionABARejectsLateRecoveryResult() async throws {
        try await withModel { model,root in
            try mark(root,"wait")
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let task = Task { await model.reconcileOpenMontageDeliveryStart(job) }
            try await started(root)
            model.openMontageWorkbenchSelection.select("other",in:model.openMontageJobs)
            model.openMontageWorkbenchSelection.select("current",in:model.openMontageJobs)
            try mark(root,"release")
            let success = await task.value
            XCTAssertFalse(success)
            XCTAssertEqual(model.currentOpenMontageJob?.finalStatus,"delivery_start_recovery_required")
            XCTAssertEqual(try count(root),1)
        }
    }

    func testConfigurationChangeRejectsLateRecoveryResult() async throws {
        try await withModel { model,root in
            try mark(root,"wait")
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let task = Task { await model.reconcileOpenMontageDeliveryStart(job) }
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
            XCTAssertTrue(job.canReconcileDeliveryStart)
            XCTAssertFalse(job.canRenderFinal)
            XCTAssertEqual(OpenMontageProductionFlow(job:job).action,.reconcileDeliveryStart)
            let selected = try MontageSelectedOpenMontageContext(job:job,workspaceRoot:model.configuration.workspaceRoot)
            let tool = "mcp__montage-engine__montage_reconcile_openmontage_delivery_start"
            XCTAssertTrue(ClaudeAppRuntime.isSelectedOpenMontageTool(tool))
            let exact: [String:Any] = ["plan_path":job.planPath,"plan_sha256":job.planSHA256]
            XCTAssertTrue(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:exact,selected:selected))
            var wrong = exact; wrong["plan_sha256"] = String(repeating:"b",count:64)
            XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:wrong,selected:selected))
            let success = await model.reconcileOpenMontageDeliveryStart(job)
            XCTAssertTrue(success)
            let completed = try XCTUnwrap(model.currentOpenMontageJob)
            let newer = try MontageSelectedOpenMontageContext(job:completed,workspaceRoot:model.configuration.workspaceRoot)
            XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:exact,selected:newer))
        }
    }

}
