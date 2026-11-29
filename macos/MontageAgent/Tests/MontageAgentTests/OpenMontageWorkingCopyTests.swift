import XCTest
@testable import MontageAgent

final class OpenMontageWorkingCopyTests: XCTestCase {
    func testOrdinaryOfficialColorCanOpenItsExactExistingWorkingCopy() throws {
        var row=self.row()
        row["resolve_backend"]="blackmagic-official-stdio-v1"
        row["official_color_delivery"]=true
        XCTAssertTrue(try job(row).canOpenWorkingCopy)
        var invalid=row
        invalid["official_color_delivery"]=false
        XCTAssertFalse(try job(invalid).canOpenWorkingCopy)
        invalid=row; invalid["working_timeline_id"]=""
        XCTAssertFalse(try job(invalid).canOpenWorkingCopy)
    }

    func testConnectionFailureExplainsWaitWithoutClaimingSettingIsWrong() {
        let diagnostic = "internal_error: Could not connect to DaVinci Resolve."
        let message = OpenMontageResolveNotice.openingErrorText(diagnostic)
        XCTAssertTrue(message.contains("设置已正确时"))
        XCTAssertTrue(message.contains("不会自动重复"))
        XCTAssertTrue(message.contains(diagnostic))
        XCTAssertEqual(OpenMontageResolveNotice.openingErrorText("项目身份不匹配"), "项目身份不匹配")
    }
    private func row() -> [String: Any] {
        ["job_id": "current", "plan_path": "/exact/assembly-plan.json", "plan_sha256": "sha",
         "status": "assembled_pending_audio_render", "shot_count": 3, "duration_seconds": 15,
         "deferred_components": [], "semantic_confirmation_required": false,
         "project_id": "project", "project_name": "Project", "working_timeline_id": "work", "timeline_name": "Duplicate"]
    }
    private func job(_ row: [String: Any]) throws -> OpenMontageJob {
        try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
    }

    func testOnlyAssembledBoundJobCanOpenIncludingCompletedAndRejectedCopies() throws {
        var row = row()
        XCTAssertTrue(try job(row).canOpenWorkingCopy)
        row["final_status"] = "completed"
        row["style_review_status"] = "style_rejected"
        XCTAssertTrue(try job(row).canOpenWorkingCopy) // Open for inspection, not a retry/edit.
        for state in ["assembly_plan_ready", "execution_started", "partial_execution_requires_inspection", "failed"] {
            row["status"] = state
            XCTAssertFalse(try job(row).canOpenWorkingCopy)
        }
        row["status"] = "assembled_pending_audio_render"
        for key in ["project_id", "project_name", "working_timeline_id", "timeline_name"] {
            var missing = row
            missing.removeValue(forKey: key)
            XCTAssertFalse(try job(missing).canOpenWorkingCopy)
            missing[key] = ""
            XCTAssertFalse(try job(missing).canOpenWorkingCopy)
        }
    }

    func testEveryReadbackIdentityAndPlanMustMatchWithoutGrantingReview() throws {
        let job = try job(row())
        let result: [String: Any] = ["job_id": "current", "plan_sha256": "sha",
            "status": "opened_existing_working_copy", "project": ["id": "project", "name": "Project"],
            "working_timeline": ["id": "work", "name": "Duplicate"]]
        func decode(_ value: [String: Any]) throws -> OpenMontageWorkingCopyResult {
            try JSONDecoder().decode(OpenMontageWorkingCopyResult.self, from: JSONSerialization.data(withJSONObject: value))
        }
        XCTAssertTrue(try decode(result).matches(job))
        for key in ["job_id", "plan_sha256", "status"] {
            var changed = result
            changed[key] = "wrong"
            XCTAssertFalse(try decode(changed).matches(job))
        }
        for key in ["project", "working_timeline"] {
            for field in ["id", "name"] {
                var changed = result
                var identity = try XCTUnwrap(result[key] as? [String: String])
                identity[field] = "wrong"
                changed[key] = identity
                XCTAssertFalse(try decode(changed).matches(job))
            }
        }
        XCTAssertFalse(job.canRenderPreview)
        XCTAssertFalse(job.canConfirmPictureReview)
        XCTAssertFalse(job.canConfirmFinal)
    }

    @MainActor
    private func withModel(_ work: (AppModel, URL) async throws -> Void) async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("open-work-copy-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let script = """
        import json,pathlib,sys,time
        root=pathlib.Path(__file__).resolve().parent.parent
        for line in sys.stdin:
            r=json.loads(line)
            with (root/'commands.log').open('a') as log: log.write(json.dumps(r)+'\\n')
            if r['command']=='list_openmontage_jobs': result={'jobs':json.loads((root/'jobs.json').read_text())}
            else:
                (root/'started').write_text('started')
                while (root/'wait').exists() and not (root/'release').exists(): time.sleep(0.01)
                result={'job_id':'current','plan_sha256':'sha','status':'opened_existing_working_copy',
                    'project':{'id':'project','name':'Project'},'working_timeline':{'id':'work','name':'Duplicate'}}
                if (root/'wrong').exists(): result['working_timeline']['id']='source'
            print(json.dumps({'id':r.get('id'),'ok':True,'result':result}),flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        try JSONSerialization.data(withJSONObject: [row()]).write(to: root.appendingPathComponent("jobs.json"))
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "open-work-copy-\(UUID())"))
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        defaults.set(root.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        let model = AppModel(defaults: defaults)
        await model.refreshOpenMontageJobs()
        try await work(model, root)
    }

    @MainActor
    func testExplicitDispatchIsBoundNoExtraCommandsAndStaleJobIsRefused() async throws {
        try await withModel { model, root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let success = await model.openOpenMontageWorkingCopy(job)
            XCTAssertTrue(success)
            XCTAssertFalse(try XCTUnwrap(model.openMontageResolveNotice).isError)
            XCTAssertTrue(try XCTUnwrap(model.openMontageResolveNotice).text.contains("不代表"))
            let lines = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8).split(separator: "\n")
            XCTAssertEqual(lines.count, 2) // list, open; not preview/edit/approval.
            let request = try JSONDecoder().decode(JSONValue.self, from: Data(lines[1].utf8))
            guard case .object(let value) = request, case .object(let params) = value["params"] else { return XCTFail() }
            XCTAssertEqual(value["command"], .string("open_openmontage_working_copy"))
            XCTAssertEqual(Set(params.keys), ["workspace_root", "plan_path", "plan_sha256"])
            XCTAssertEqual(params["plan_path"], .string(job.planPath))
            XCTAssertEqual(params["plan_sha256"], .string(job.planSHA256))
            model.updateConfiguration(workspaceRoot: root.appendingPathComponent("other").path,
                pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("other/runs").path)
            let stale = await model.openOpenMontageWorkingCopy(job)
            XCTAssertFalse(stale)
            XCTAssertNil(model.openMontageResolveNotice)
            XCTAssertEqual(try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8).split(separator: "\n").count, 2)
        }
    }

    @MainActor
    func testWrongLiveResultIsScopedErrorAndNeverPromotesReview() async throws {
        try await withModel { model, root in
            try Data().write(to: root.appendingPathComponent("wrong"))
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let opened = await model.openOpenMontageWorkingCopy(job)
            XCTAssertFalse(opened)
            XCTAssertTrue(try XCTUnwrap(model.openMontageResolveNotice).isError)
            XCTAssertEqual(model.currentOpenMontageJob, job)
            XCTAssertFalse(job.canConfirmFinal)
        }
    }

    @MainActor
    func testLateResultAfterProfileChangedAndRestoredIsDiscarded() async throws {
        try await withModel { model, root in
            try Data().write(to: root.appendingPathComponent("wait"))
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let original = model.configuration
            let task = Task { await model.openOpenMontageWorkingCopy(job) }
            let deadline = Date().addingTimeInterval(4)
            while !FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path) && Date() < deadline {
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
            let waiting = try XCTUnwrap(model.openMontageResolveNotice)
            XCTAssertTrue(waiting.matches(job))
            XCTAssertFalse(waiting.isError)
            XCTAssertTrue(waiting.text.contains("60 秒"))
            XCTAssertTrue(waiting.text.contains("120 秒"))
            XCTAssertTrue(model.isBusy)
            model.updateConfiguration(workspaceRoot: root.appendingPathComponent("other").path,
                pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("other/runs").path)
            model.configuration = original // Equality alone must not accept the late response.
            try Data().write(to: root.appendingPathComponent("release"))
            let opened = await task.value
            XCTAssertFalse(opened)
            XCTAssertNil(model.openMontageResolveNotice)
            XCTAssertFalse(model.isBusy)
        }
    }
}
