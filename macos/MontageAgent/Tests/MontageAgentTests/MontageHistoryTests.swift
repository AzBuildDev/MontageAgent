import XCTest
import SwiftUI
@testable import MontageAgent

@MainActor
final class MontageHistoryTests: XCTestCase {
    func testMissingRecoveryMediaShowsActionWithoutHidingOtherFailureCodes() {
        let actionable = BridgeError(code: "native_recovery_media_unavailable", message: "未导入项目；请恢复目标路径 /test/Soundtrack.wav")
        XCTAssertEqual(BridgeClientError.remote(actionable).errorDescription, actionable.message)
        for code in ["internal_error", "bridge_error", "unknown", "native_recovery_media_unavailable_extra"] {
            let other = BridgeError(code: code, message: "diagnostic")
            XCTAssertEqual(BridgeClientError.remote(other).errorDescription, "\(code)：diagnostic")
        }
    }

    private func row(ready: Bool = true, revision: String? = "archive-revision") -> [String: Any] {
        var value: [String: Any] = ["job_id": "openmontage-app-history", "title": "Original story",
            "route": "reference", "shot_count": 4, "duration_seconds": 15,
            "can_prepare": ready, "historical_final_approved": true,
            "pending_components": ["native_project", "style", "music"]]
        if let revision { value["revision"] = revision }
        return value
    }

    private func decode(_ value: [String: Any]) throws -> MontageHistoryProject {
        try JSONDecoder().decode(MontageHistoryProject.self, from: JSONSerialization.data(withJSONObject: value))
    }

    private func job(id: String = "new", path: String = "/new/plan.json", sha: String = "new-sha",
                     status: String = "assembly_plan_ready") throws -> OpenMontageJob {
        try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: [
            "job_id": id, "plan_path": path, "plan_sha256": sha, "status": status,
            "shot_count": 4, "duration_seconds": 15, "deferred_components": [], "semantic_confirmation_required": false]))
    }

    func testHistoryFlagsNeverBecomeLiveApprovalAndMissingRevisionDisablesPreparation() throws {
        XCTAssertTrue(try decode(row()).preparationAvailable)
        XCTAssertTrue(try decode(row()).historicalFinalApproved)
        XCTAssertEqual(try decode(row()).routeTitle, "参考复刻")
        XCTAssertFalse(try decode(row(ready: false)).preparationAvailable)
        XCTAssertFalse(try decode(row(revision: nil)).preparationAvailable)
    }

    func testFreshPreparationRequiresExactPlanAndExecutableReadback() throws {
        let result = MontageHistoryPreparation(planPath: "/new/plan.json", planSHA256: "new-sha")
        XCTAssertTrue(result.matches(try job()))
        XCTAssertFalse(result.matches(try job(path: "/other/plan.json")))
        XCTAssertFalse(result.matches(try job(sha: "old-sha")))
        XCTAssertFalse(result.matches(try job(status: "completed")))
    }

    func testNativeHistoryNeedsSnapshotAvailabilityAndExactPreparationBinding() throws {
        XCTAssertFalse(try decode(row()).nativePreparationAvailable)
        var available = row()
        available["can_prepare_native"] = true
        XCTAssertTrue(try decode(available).nativePreparationAvailable)
        available["can_prepare"] = false
        XCTAssertFalse(try decode(available).nativePreparationAvailable)
        let result = MontageHistoryPreparation(planPath: "/new/plan.json", planSHA256: "new-sha",
            nativeRecoveryStatus: "prepared_pending_native_import", nativeRecoveryReceiptPath: "/new/preparation.json",
            nativeRecoveryPreparationSHA256: "prepared-sha")
        var ready = try job()
        ready.nativeRecoveryStatus = "prepared_pending_native_import"
        ready.nativeRecoveryReceiptPath = "/new/preparation.json"
        ready.nativeRecoveryPreparationSHA256 = "prepared-sha"
        XCTAssertTrue(result.matches(ready))
        XCTAssertFalse(MontageHistoryPreparation(planPath: "/new/plan.json", planSHA256: "new-sha").matches(ready))
        ready.nativeRecoveryPreparationSHA256 = "other"
        XCTAssertFalse(result.matches(ready))
        ready.nativeRecoveryPreparationSHA256 = "prepared-sha"
        ready.nativeRecoveryStatus = "execution_failed_requires_inspection"
        XCTAssertFalse(result.matches(ready))
    }

    private func withModel(_ work: (AppModel, URL) async throws -> Void) async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("history-ui-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let script = """
        import json,pathlib,sys,time
        root=pathlib.Path(__file__).resolve().parent.parent
        for line in sys.stdin:
            r=json.loads(line)
            with (root/'commands.log').open('a') as f: f.write(json.dumps(r)+'\\n')
            command=r['command']
            if command in ('list_openmontage_history','recover_openmontage_history','recover_openmontage_native_history'):
                (root/'started').write_text('started')
                while (root/'wait').exists() and not (root/'release').exists(): time.sleep(0.01)
            if command=='list_openmontage_history':
                result={'status':'archived','history_path':str(root/'history'),'source_workspace':'/original','projects':[]}
            elif command in ('recover_openmontage_history','recover_openmontage_native_history'):
                (root/'prepared').write_text('prepared')
                result={'plan_path':'/new/plan.json','plan_sha256':'new-sha'}
                if (root/'wrong').exists(): result['plan_sha256']='unknown-sha'
                if command=='recover_openmontage_native_history':
                    (root/'native-prepared').write_text('prepared')
                    result.update(native_recovery_status='prepared_pending_native_import',native_recovery_receipt_path='/new/preparation.json',native_recovery_preparation_sha256='prepared-sha')
            elif command=='list_openmontage_jobs':
                result={'jobs':[{'job_id':i,'plan_path':'/new/plan.json' if i=='new' else '/old/plan.json',
                    'plan_sha256':'new-sha' if i=='new' else 'old-sha','status':'assembly_plan_ready',
                    'shot_count':4,'duration_seconds':15,'deferred_components':[],'semantic_confirmation_required':False}
                    for i in (('new','other') if (root/'prepared').exists() else ('other',))]}
                if (root/'native-prepared').exists():
                    result['jobs'][0].update(native_recovery_status='prepared_pending_native_import',native_recovery_receipt_path='/new/preparation.json',native_recovery_preparation_sha256='prepared-sha')
            elif command=='execute_openmontage_native_recovery': result={'status':'synthetic-no-resolve'}
            else: raise RuntimeError('Unexpected mutation: '+command)
            print(json.dumps({'id':r.get('id'),'ok':True,'result':result}),flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let name = "history-ui-\(UUID())"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { defaults.removePersistentDomain(forName: name) }
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        defaults.set(root.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        let model = AppModel(defaults: defaults)
        await model.refreshOpenMontageJobs()
        try FileManager.default.removeItem(at: root.appendingPathComponent("commands.log"))
        try await work(model, root)
    }

    func testNativePreparationDoesNotExecuteAndConfirmedActionUsesOnlyNativeCommand() async throws {
        try await withModel { model, root in
            var available = row()
            available["can_prepare_native"] = true
            let prepared = await model.prepareOpenMontageHistory(try decode(available), workspace: root.path, native: true)
            XCTAssertTrue(prepared)
            let selected = try XCTUnwrap(model.currentOpenMontageJob)
            XCTAssertTrue(selected.canRecoverNative)
            XCTAssertFalse(selected.canExecute)
            var log = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
            XCTAssertFalse(log.contains("execute_openmontage"))
            await model.executeOpenMontageJob(selected)
            log = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
            XCTAssertFalse(log.contains("execute_openmontage_edit"))
            let requests = try log.split(separator: "\n").map { try JSONSerialization.jsonObject(with: Data($0.utf8)) as! [String: Any] }
            let execution = requests.filter { $0["command"] as? String == "execute_openmontage_native_recovery" }
            XCTAssertEqual(execution.count, 1)
            let params = try XCTUnwrap(execution.first?["params"] as? [String: Any])
            XCTAssertEqual(params["preparation_path"] as? String, "/new/preparation.json")
            XCTAssertEqual(params["preparation_sha256"] as? String, "prepared-sha")
            XCTAssertEqual(Set(params.keys), ["workspace_root", "plan_path", "plan_sha256", "preparation_path", "preparation_sha256"])
        }
    }

    private func waitForStart(_ root: URL) async throws {
        let deadline = Date().addingTimeInterval(4)
        while !FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path) && Date() < deadline {
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
    }

    func testCancellingHistoryPreparationUnlocksWithoutRetryOrSelectingPartialTask() async throws {
        for native in [false, true] {
            try await withModel { model, root in
                try Data().write(to: root.appendingPathComponent("wait"))
                var available = row()
                available["can_prepare_native"] = true
                let project = try decode(available)
                let preparation = Task {
                    await model.prepareOpenMontageHistory(project, workspace: root.path, native: native)
                }
                try await waitForStart(root)
                XCTAssertTrue(model.isBusy)
                preparation.cancel()
                let succeeded = await preparation.value
                XCTAssertFalse(succeeded)
                XCTAssertFalse(model.isBusy)
                XCTAssertEqual(model.currentOpenMontageJob?.id, "other")
                XCTAssertEqual(model.message, "Bridge 请求已取消")
                XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("prepared").path))
                let log = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
                XCTAssertEqual(log.split(separator: "\n").count, 1)
                XCTAssertTrue(log.contains(native ? "recover_openmontage_native_history" : "recover_openmontage_history"))
                XCTAssertFalse(log.contains("execute_openmontage"))
                XCTAssertFalse(log.contains("list_openmontage_jobs"))
            }
        }
    }

    func testReadOnlyListingDoesNotSelectOrExecute() async throws {
        try await withModel { model, root in
            let listing = try await model.readOpenMontageHistory()
            XCTAssertEqual(listing.status, "archived")
            XCTAssertEqual(model.currentOpenMontageJob?.id, "other")
            let log = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
            XCTAssertEqual(log.split(separator: "\n").count, 1)
            XCTAssertTrue(log.contains("list_openmontage_history"))
        }
    }

    func testFreshPlanSelectionUsesExactReadbackNoResolveOrAPI() async throws {
        try await withModel { model, root in
            let recovered = await model.prepareOpenMontageHistory(try decode(row()), workspace: root.path)
            XCTAssertTrue(recovered, model.message ?? "")
            XCTAssertEqual(model.currentOpenMontageJob?.id, "new")
            XCTAssertFalse(model.isBusy)
            let log = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
            XCTAssertEqual(log.split(separator: "\n").count, 2)
            XCTAssertTrue(log.contains("archive-revision"))
            XCTAssertFalse(log.contains("execute_openmontage"))
        }
    }

    func testUnavailableOrForeignWorkspaceSendsNothing() async throws {
        try await withModel { model, root in
            let unavailable = await model.prepareOpenMontageHistory(try decode(row(ready: false)), workspace: root.path)
            let foreign = await model.prepareOpenMontageHistory(try decode(row()), workspace: "/foreign")
            XCTAssertFalse(unavailable); XCTAssertFalse(foreign)
            XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("commands.log").path))
        }
    }

    func testUnknownPreparedPlanDoesNotRetryOrReplaceCurrentList() async throws {
        try await withModel { model, root in
            try Data().write(to: root.appendingPathComponent("wrong"))
            let recovered = await model.prepareOpenMontageHistory(try decode(row()), workspace: root.path)
            XCTAssertFalse(recovered)
            XCTAssertEqual(model.currentOpenMontageJob?.id, "other")
            XCTAssertEqual(model.openMontageJobs.count, 1)
            let log = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
            XCTAssertEqual(log.split(separator: "\n").count, 2)
        }
    }

    func testLateProfileRoundtripCannotAdoptRecoveryReadback() async throws {
        try await withModel { model, root in
            try Data().write(to: root.appendingPathComponent("wait"))
            let original = model.configuration
            let project = try decode(row())
            let task = Task { await model.prepareOpenMontageHistory(project, workspace: root.path) }
            try await waitForStart(root)
            model.configuration.workspaceRoot = "/other"
            model.configuration = original
            try Data().write(to: root.appendingPathComponent("release"))
            let recovered = await task.value
            XCTAssertFalse(recovered)
            XCTAssertEqual(model.currentOpenMontageJob?.id, "other")
            XCTAssertEqual(model.openMontageJobs.count, 1)
            XCTAssertFalse(model.isBusy)
        }
    }

    func testLateHistoryListingCannotExposeOldProfileArchive() async throws {
        try await withModel { model, root in
            try Data().write(to: root.appendingPathComponent("wait"))
            let task = Task { try await model.readOpenMontageHistory() }
            try await waitForStart(root)
            model.configuration.workspaceRoot = "/other"
            try Data().write(to: root.appendingPathComponent("release"))
            do { _ = try await task.value; XCTFail("late history must be rejected") }
            catch { XCTAssertTrue(error.localizedDescription.contains("配置已改变")) }
        }
    }
}
