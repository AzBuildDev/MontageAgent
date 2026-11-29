import XCTest
@testable import MontageAgent

final class OpenMontagePictureAITests: XCTestCase {
    func testImageProviderSupplementIsScopedToExistingFixedProviderAndNeverChangesModel() {
        XCTAssertEqual(BridgeClient.imageProviderEnvironment(base: ["DEEPSEEK_API_KEY": "direct"],
            supplement: { _ in XCTFail("direct key must not need a shell"); return [:] }), ["DEEPSEEK_API_KEY": "direct"])
        XCTAssertEqual(BridgeClient.imageProviderEnvironment(base: [:], supplement: { _ in
            ["ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic", "ANTHROPIC_AUTH_TOKEN": "existing",
             "ANTHROPIC_MODEL": "other", "OTHER_SECRET": "private"] }), ["DEEPSEEK_API_KEY": "existing"])
        for endpoint in ["https://other.invalid", "", "https://api.deepseek.com/anthropic/"] {
            XCTAssertEqual(BridgeClient.imageProviderEnvironment(base: [:], supplement: { _ in
                ["ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_AUTH_TOKEN": "private"] }), [:])
        }
    }
    private func row(id: String = "current", state: String? = nil) -> [String: Any] {
        var row: [String: Any] = ["job_id": id, "plan_path": "/exact/assembly-plan.json", "plan_sha256": "sha",
            "status": "assembled_pending_audio_render", "shot_count": 1, "duration_seconds": 1,
            "deferred_components": [], "semantic_confirmation_required": false,
            "frame_capture_receipt": "/capture/operation.json",
            "picture_frames": (1...3).map { ["path": "/capture/\($0).png", "cut_index": 1, "record_frame": $0] }]
        if let state {
            row["picture_ai"] = ["status": state, "receipt_path": "/report/operation.json",
                "frame_capture_receipt": "/capture/operation.json", "model_id": "deepseek-flash",
                "completed_batches": 1, "batch_count": 1,
                "observations": (1...3).map { ["frame_id": String(format: "f%05d", $0),
                    "observation": "第\($0)张实际画面观察", "issues": [] as [String],
                    "orientation_correct": true, "mirror_checked": true, "framing_acceptable": true] }]
        }
        return row
    }
    private func decode(_ row: [String: Any]) throws -> OpenMontageJob {
        try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
    }

    func testModelObservationsDoNotSetPictureOrFinalApproval() throws {
        let legacy = try decode(row())
        XCTAssertNil(legacy.pictureAI)
        XCTAssertTrue(legacy.canInspectPictureAI)
        XCTAssertFalse(legacy.canAdoptPictureAI)
        let ready = try decode(row(state: "ready_to_adopt"))
        XCTAssertTrue(ready.canAdoptPictureAI)
        XCTAssertFalse(ready.canRenderPreview)
        XCTAssertFalse(ready.canConfirmFinal)
        XCTAssertEqual(OpenMontageProductionFlow(job: ready).action, .reviewPicture)
        XCTAssertTrue(try XCTUnwrap(ready.pictureAI).summary.contains("尚未采纳"))
    }

    func testLargeImageBatchTimeoutAllowsOneCallPerCurrentFrameNotJustPerShot() throws {
        var value = row()
        value["picture_frames"] = (1...22).map {
            ["path": "/capture/\($0).png", "cut_index": 1, "record_frame": $0]
        }
        XCTAssertEqual(try decode(value).pictureAIRequestTimeout(forPictureReview: true), 22 * 130 + 60)
        XCTAssertEqual(try decode(row()).pictureAIRequestTimeout(forPictureReview: true), 3 * 130 + 60)
        value["production_model"] = ["id": "12345678-1234-1234-ab12-123456789abc",
            "base_url": "https://vision.example.test", "model": "studio-vision"]
        let custom = try decode(value)
        XCTAssertEqual(custom.pictureAIRequestTimeout(forPictureReview: true), 22 * 250 + 60)
        XCTAssertEqual(custom.pictureAIRequestTimeout(), 22 * 130 + 60)
    }

    func testSourceColorVariantRequiresExplicitAIColorAcceptanceForEveryFrame() throws {
        var value = row(state: "ready_to_adopt")
        value["is_source_color_variant"] = true
        let missingColor = try decode(value)
        XCTAssertTrue(missingColor.requiresColorReview)
        XCTAssertFalse(missingColor.canAdoptPictureAI)
        var report = try XCTUnwrap(value["picture_ai"] as? [String: Any])
        var observations = try XCTUnwrap(report["observations"] as? [[String: Any]])
        for index in observations.indices { observations[index]["color_acceptable"] = true }
        report["observations"] = observations
        value["picture_ai"] = report
        XCTAssertTrue(try decode(value).canAdoptPictureAI)
        for index in observations.indices {
            for color: Any in [NSNull(), false] {
                var unconfirmed = observations
                unconfirmed[index]["color_acceptable"] = color
                report["observations"] = unconfirmed
                value["picture_ai"] = report
                XCTAssertFalse(try decode(value).canAdoptPictureAI)
            }
            var missing = observations
            missing[index].removeValue(forKey: "color_acceptable")
            report["observations"] = missing
            value["picture_ai"] = report
            XCTAssertFalse(try decode(value).canAdoptPictureAI)
        }
        value["is_source_color_variant"] = false
        XCTAssertTrue(try decode(value).canAdoptPictureAI)
        value["is_source_color_variant"] = "true"
        XCTAssertThrowsError(try decode(value))
    }

    func testEveryIncompleteStaleUnknownDefectiveOrMismatchedResultIsRefused() throws {
        for state in ["checking", "stale", "needs_manual_review", "failed_requires_inspection", "future_state"] {
            XCTAssertFalse(try decode(row(state: state)).canAdoptPictureAI)
        }
        let edits: [(inout [String: Any]) -> Void] = [
            { $0["frame_capture_receipt"] = "/old/operation.json" },
            { $0["model_id"] = "other" }, { $0["completed_batches"] = 0 }, { $0["batch_count"] = 0 },
            { $0["observations"] = [] as [[String: Any]] },
            { value in
                var rows = value["observations"] as! [[String: Any]]
                rows.reverse(); value["observations"] = rows
            },
            { value in
                var rows = value["observations"] as! [[String: Any]]
                rows[0]["mirror_checked"] = NSNull(); value["observations"] = rows
            },
            { value in
                var rows = value["observations"] as! [[String: Any]]
                rows[0]["issues"] = ["疑似黑边"]; value["observations"] = rows
            }
        ]
        for edit in edits {
            var r = row(state: "ready_to_adopt")
            var report = r["picture_ai"] as! [String: Any]
            edit(&report); r["picture_ai"] = report
            XCTAssertFalse(try decode(r).canAdoptPictureAI)
        }
    }

    @MainActor
    private func withModel(_ work: (AppModel, URL) async throws -> Void) async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("picture-ai-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let script = """
        import json,pathlib,sys,time
        root=pathlib.Path(__file__).resolve().parent.parent
        for line in sys.stdin:
            r=json.loads(line)
            with (root/'commands.log').open('a') as f: f.write(json.dumps(r)+'\\n')
            if r['command']=='list_openmontage_jobs': result={'jobs':json.loads((root/'jobs.json').read_text())}
            else:
                (root/'started').write_text('started')
                while (root/'wait').exists() and not (root/'release').exists(): time.sleep(0.01)
                if (root/'fail').exists():
                    print(json.dumps({'id':r.get('id'),'ok':False,'error':{'code':'failed','message':'image API failed'}}),flush=True)
                    continue
                result={'status':'ready_to_adopt','receipt_path':'/report/operation.json','frame_count':3,'final_film':False}
                if r['command']=='adopt_openmontage_picture_ai':
                    jobs=json.loads((root/'jobs.json').read_text())
                    jobs[0].update(picture_check_status='verified_existing',picture_check_method='explicitly_adopted_ai_observations',picture_check_ai_report_path='/report/operation.json')
                    (root/'jobs.json').write_text(json.dumps(jobs))
                    result={'status':'picture_checked','receipt_path':'/picture/check.json','final_film':False}
                if (root/'wrong').exists(): result['receipt_path']='/different/report.json'
            print(json.dumps({'id':r.get('id'),'ok':True,'result':result}),flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        try JSONSerialization.data(withJSONObject: [row()]).write(to: root.appendingPathComponent("jobs.json"))
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "picture-ai-\(UUID())"))
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        defaults.set(root.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        let model = AppModel(defaults: defaults)
        await model.refreshOpenMontageJobs()
        try await work(model, root)
    }

    @MainActor
    func testInspectionAndAdoptionAreSeparateClosedCommandsAndUseCanonicalReadback() async throws {
        try await withModel { model, root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            try JSONSerialization.data(withJSONObject: [row(state: "ready_to_adopt")]).write(to: root.appendingPathComponent("jobs.json"))
            let inspected = await model.inspectOpenMontagePictureAI(job)
            XCTAssertTrue(inspected)
            let ready = try XCTUnwrap(model.currentOpenMontageJob)
            XCTAssertTrue(ready.canAdoptPictureAI)
            XCTAssertFalse(ready.canRenderPreview)
            let adopted = await model.adoptOpenMontagePictureAI(ready)
            XCTAssertTrue(adopted)
            XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canAdoptPictureAI)
            let lines = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8).split(separator: "\n")
            let commands = try lines.map { try JSONDecoder().decode(JSONValue.self, from: Data($0.utf8)) }
            guard case .object(let inspect) = commands[1], case .object(let params) = inspect["params"],
                  case .object(let adopt) = commands[3], case .object(let adoption) = adopt["params"] else { return XCTFail() }
            XCTAssertEqual(inspect["command"], .string("review_openmontage_picture_ai"))
            XCTAssertEqual(params["cloud_images_approved"], .bool(true))
            XCTAssertEqual(Set(params.keys), ["workspace_root", "plan_path", "plan_sha256", "frame_capture_receipt", "cloud_images_approved"])
            XCTAssertEqual(adopt["command"], .string("adopt_openmontage_picture_ai"))
            XCTAssertEqual(Set(adoption.keys), ["workspace_root", "plan_path", "plan_sha256", "ai_report_path"])
            XCTAssertEqual(adoption["ai_report_path"], .string("/report/operation.json"))
            let stale = await model.adoptOpenMontagePictureAI(job)
            XCTAssertFalse(stale)
        }
    }

    @MainActor
    func testProviderFailureReadbackAndNoAutomaticRetry() async throws {
        try await withModel { model, root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            try JSONSerialization.data(withJSONObject: [row(state: "failed_requires_inspection")]).write(to: root.appendingPathComponent("jobs.json"))
            try Data().write(to: root.appendingPathComponent("fail"))
            let inspected = await model.inspectOpenMontagePictureAI(job)
            XCTAssertFalse(inspected)
            XCTAssertEqual(model.currentOpenMontageJob?.pictureAI?.status, "failed_requires_inspection")
            XCTAssertNotNil(model.message)
            XCTAssertEqual(model.openMontagePictureAINotice?.jobID, job.id)
            XCTAssertTrue(try XCTUnwrap(model.openMontagePictureAINotice).isError)
            let lines = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8).split(separator: "\n")
            XCTAssertEqual(lines.count, 3) // initial list, one request, failure readback
        }
    }

    @MainActor
    func testWrongResultPathCannotReportInspectionSucceeded() async throws {
        try await withModel { model, root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            try Data().write(to: root.appendingPathComponent("wrong"))
            try JSONSerialization.data(withJSONObject: [row(state: "ready_to_adopt")]).write(to: root.appendingPathComponent("jobs.json"))
            let inspected = await model.inspectOpenMontagePictureAI(job)
            XCTAssertFalse(inspected)
            XCTAssertTrue(try XCTUnwrap(model.message).contains("未读回"))
            XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canRenderPreview)
        }
    }

    @MainActor
    func testLateResultDoesNotSelectOrApproveAnotherTask() async throws {
        try await withModel { model, root in
            try JSONSerialization.data(withJSONObject: [row(), row(id: "other")]).write(to: root.appendingPathComponent("jobs.json"))
            await model.refreshOpenMontageJobs()
            model.openMontageWorkbenchSelection.select("current", in: model.openMontageJobs)
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            try Data().write(to: root.appendingPathComponent("wait"))
            let task = Task { await model.inspectOpenMontagePictureAI(job) }
            let deadline = Date().addingTimeInterval(4)
            while !FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path) && Date() < deadline {
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
            model.openMontageWorkbenchSelection.select("other", in: model.openMontageJobs)
            try JSONSerialization.data(withJSONObject: [row(state: "ready_to_adopt"), row(id: "other")]).write(to: root.appendingPathComponent("jobs.json"))
            try Data().write(to: root.appendingPathComponent("release"))
            let inspected = await task.value
            XCTAssertFalse(inspected)
            XCTAssertEqual(model.currentOpenMontageJob?.id, "other")
            XCTAssertNil(model.currentOpenMontageJob?.pictureAI)
        }
    }

    @MainActor
    func testProfileChangeAndRestoreDiscardsLateResult() async throws {
        try await withModel { model, root in
            try Data().write(to: root.appendingPathComponent("wait"))
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let original = model.configuration
            let task = Task { await model.inspectOpenMontagePictureAI(job) }
            let deadline = Date().addingTimeInterval(4)
            while !FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path) && Date() < deadline {
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
            model.updateConfiguration(workspaceRoot: root.appendingPathComponent("other").path,
                pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("other/runs").path)
            model.configuration = original
            try Data().write(to: root.appendingPathComponent("release"))
            let inspected = await task.value
            XCTAssertFalse(inspected)
            XCTAssertNil(model.currentOpenMontageJob?.pictureAI)
            XCTAssertFalse(model.isBusy)
        }
    }
}
