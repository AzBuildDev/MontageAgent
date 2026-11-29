import XCTest
@testable import MontageAgent

final class ResolveConnectionTests: XCTestCase {
    private let configuration = AppConfiguration(workspaceRoot: "/tmp/workspace",
        pythonExecutable: "/usr/bin/python3", runRoot: "/tmp/workspace/runs")

    private func connection(_ extra: [String: Any] = [:]) throws -> ResolveConnection {
        var value: [String: Any] = ["format": "montage-resolve-connection-1",
            "workspace": MontageWorkspaceDiscovery.canonicalPath(configuration.workspaceRoot),
            "backend": ResolveConnection.officialBackend, "state": "connected", "message": "read only",
            "read_verified": true, "write_ready": false, "write_capabilities": [],
            "project_id": "p", "project_name": "project", "timeline_id": "t", "timeline_name": "timeline"]
        value.merge(extra) { _, new in new }
        return try JSONDecoder().decode(ResolveConnection.self, from: JSONSerialization.data(withJSONObject: value))
    }

    private func job(_ backend: String? = ResolveConnection.officialBackend,
                     overrides: [String: Any] = [:]) throws -> OpenMontageJob {
        var value: [String: Any] = ["job_id": "task", "plan_path": "/tmp/workspace/work/openmontage-app-task/assembly-plan.json",
            "plan_sha256": String(repeating: "a", count: 64), "status": "assembly_plan_ready", "shot_count": 1,
            "duration_seconds": 1, "deferred_components": [], "semantic_confirmation_required": false]
        if let backend { value["resolve_backend"] = backend }
        value.merge(overrides) { _, new in new }
        return try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: value))
    }

    func testUnreachableInterfaceTitleAndConflictMessageNeverAdmitProduction() throws {
        let message = "TCP 49153 上存在 Ollama 与 Resolve 重叠监听；仅隐藏窗口不会释放端口。"
        let value = try connection(["state": "not_running", "message": message,
                                    "read_verified": false,
                                    "project_id": NSNull(), "project_name": NSNull(),
                                    "timeline_id": NSNull(), "timeline_name": NSNull()])
        XCTAssertEqual(value.title, "Resolve 尚未连接")
        XCTAssertEqual(value.message, message)
        XCTAssertTrue(value.matches(configuration, job: nil))
        XCTAssertFalse(value.canAdmitProduction(configuration, job: nil))
        XCTAssertFalse(value.canAdmitProduction(configuration, job: try job()))
        var wrong = configuration
        wrong.workspaceRoot = "/tmp/different-workspace"
        XCTAssertFalse(value.matches(wrong, job: nil))
    }

    func testGlobalConnectionAlwaysUsesOfficialScopeRegardlessOfSelectedTask() throws {
        let scope = ResolveConnectionScope.globalOfficial
        let selected: [OpenMontageJob?] = [nil, try job(), try job(nil),
            try job(ResolveConnection.legacyBackend), try job("unknown")]
        for current in selected {
            XCTAssertEqual(scope.destination(for: current), .official)
            XCTAssertNil(scope.taskJob(matching: current))
            XCTAssertEqual(scope.id, .globalOfficial)
        }
    }

    func testMissingSourceCountIsOptionalAndDoesNotGrantProduction() throws {
        let oldReceipt = try connection(["native_write_pending": true])
        XCTAssertNil(oldReceipt.pendingMissingSourceCount)
        let pending = try connection(["native_write_pending": true, "pending_missing_source_count": 9])
        XCTAssertEqual(pending.pendingMissingSourceCount, 9)
        XCTAssertFalse(pending.canAdmitProduction(configuration, job: try job()))
    }

    func testExistingTaskConnectionPreservesItsStoredBackendRoute() throws {
        let cases: [(String?, ResolveConnectionScope.Destination)] = [
            (ResolveConnection.officialBackend, .official),
            (ResolveConnection.legacyBackend, .unavailable), (nil, .unavailable), ("unknown", .unavailable)
        ]
        for (backend, expected) in cases {
            let current = try job(backend)
            let scope = ResolveConnectionScope.existingTask(current)
            XCTAssertEqual(scope.destination(for: current), expected)
            XCTAssertNotEqual(scope.id, ResolveConnectionScope.globalOfficial.id)
        }
    }

    func testTaskScopeRejectsChangedSelectionPlanOrBackend() throws {
        let bound = try job()
        let scope = ResolveConnectionScope.existingTask(bound)
        let changed: [OpenMontageJob?] = [nil,
            try job(overrides: ["job_id": "other"]),
            try job(overrides: ["plan_path": "/tmp/workspace/work/other/assembly-plan.json"]),
            try job(overrides: ["plan_sha256": String(repeating: "b", count: 64)]),
            try job(ResolveConnection.legacyBackend), try job(nil)]
        for current in changed {
            XCTAssertEqual(scope.destination(for: current), .unavailable)
            XCTAssertNil(scope.taskJob(matching: current))
            if let current { XCTAssertNotEqual(scope.id, ResolveConnectionScope.existingTask(current).id) }
        }
    }

    func testTaskScopeUsesRefreshedRecoveryStateForTheSameBoundTask() throws {
        let bound = try job(ResolveConnection.legacyBackend)
        let scope = ResolveConnectionScope.existingTask(bound)
        let refreshed = try job(ResolveConnection.legacyBackend,
            overrides: ["source_color_execution_status": "failed_requires_inspection"])
        XCTAssertEqual(scope.id, ResolveConnectionScope.existingTask(refreshed).id)
        XCTAssertEqual(scope.destination(for: refreshed), .unavailable)
        XCTAssertEqual(scope.taskJob(matching: refreshed), refreshed)
        XCTAssertTrue(try XCTUnwrap(scope.taskJob(matching: refreshed)).requiresSourceColorInspection)
    }

    func testGlobalConnectionReceiptCannotBeReusedAsTaskConnection() throws {
        let official = try job()
        let global = try connection()
        XCTAssertTrue(global.matches(configuration, job: ResolveConnectionScope.globalOfficial.taskJob(matching: official)))
        let task = ResolveConnectionScope.existingTask(official)
        XCTAssertFalse(global.matches(configuration, job: task.taskJob(matching: official)))
    }

    func testProductionAdmissionRequiresExplicitNoPendingWriteAndAcceptedCommands() throws {
        let current = try job()
        let binding: [String: Any] = ["plan_path": current.planPath, "plan_sha256": current.planSHA256]
        func receipt(_ extra: [String: Any]) throws -> ResolveConnection {
            try connection(binding.merging(extra) { _, new in new })
        }
        let accepted = try receipt(["native_write_pending": false, "production_commands": ["assemble"]])
        XCTAssertTrue(accepted.canAdmitProduction(configuration, job: current))
        XCTAssertFalse(accepted.writeReady)
        XCTAssertTrue(accepted.writeCapabilities.isEmpty)
        for fields: [String: Any] in [[:],
            ["production_commands": ["assemble"]], ["native_write_pending": false],
            ["native_write_pending": true, "production_commands": ["assemble"]],
            ["native_write_pending": false, "production_commands": []],
            ["native_write_pending": false, "production_commands": NSNull()]] {
            let state = try receipt(fields)
            XCTAssertTrue(state.matches(configuration, job: current), "Read validation remains separate from admission")
            XCTAssertFalse(state.canAdmitProduction(configuration, job: current))
        }
    }

    func testProductionAdmissionRetainsConfigurationSelectionAndReadOnlyContract() throws {
        let current = try job()
        let fields: [String: Any] = ["plan_path": current.planPath, "plan_sha256": current.planSHA256,
            "native_write_pending": false, "production_commands": ["assemble", "capture_picture"]]
        let state = try connection(fields)
        let otherConfiguration = AppConfiguration(workspaceRoot: "/tmp/other",
            pythonExecutable: configuration.pythonExecutable, runRoot: "/tmp/other/runs")
        XCTAssertFalse(state.canAdmitProduction(otherConfiguration, job: current))
        XCTAssertFalse(state.canAdmitProduction(configuration, job: nil))
        for other in [try job(ResolveConnection.legacyBackend), try job(nil),
            try job(overrides: ["plan_sha256": String(repeating: "b", count: 64)]),
            try job(overrides: ["plan_path": "/tmp/workspace/work/other/assembly-plan.json"])] {
            XCTAssertFalse(state.canAdmitProduction(configuration, job: other))
        }
        for changed: [String: Any] in [
            ["state": "not_running", "read_verified": false],
            ["write_ready": true], ["write_capabilities": ["assemble"]]
        ] {
            XCTAssertFalse(try connection(fields.merging(changed) { _, new in new })
                .canAdmitProduction(configuration, job: current))
        }
    }

    func testReadConnectionNeverEstablishesProductionWriteReadiness() throws {
        let state = try connection()
        XCTAssertTrue(state.matches(configuration, job: nil))
        XCTAssertEqual(state.title, "Resolve 已连接")
        XCTAssertFalse(state.writeReady)
        for extra: [String: Any] in [["write_ready": true], ["write_capabilities": ["assemble"]],
                                    ["read_verified": false], ["state": "verified"], ["backend": "unknown"],
                                    ["workspace": "/tmp/other"], ["project_id": ""], ["timeline_name": NSNull()]] {
            XCTAssertFalse(try connection(extra).matches(configuration, job: nil))
        }
    }

    func testTaskBindingRequiresExactPlanSHAAndOfficialJob() throws {
        let official = try job()
        let state = try connection(["plan_path": official.planPath, "plan_sha256": official.planSHA256])
        XCTAssertTrue(state.matches(configuration, job: official))
        XCTAssertFalse(state.matches(configuration, job: nil))
        XCTAssertFalse(state.matches(configuration, job: try job(nil)))
        XCTAssertFalse(state.matches(configuration, job: try job("unknown")))
        var peer = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(official)) as? [String: Any])
        peer["job_id"] = "peer"
        peer["plan_path"] = "/tmp/workspace/work/openmontage-app-peer/assembly-plan.json"
        let sameHashPeer = try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: peer))
        XCTAssertFalse(state.matches(configuration, job: sameHashPeer))
        XCTAssertFalse(try connection(["plan_path": official.planPath, "plan_sha256": String(repeating: "b", count: 64)])
            .matches(configuration, job: official))
    }

    func testStoppedAndEmptyProjectManagerCanBeRepresentedWithoutInventingNativeIDs() throws {
        let empty: [String: Any] = ["project_id": NSNull(), "project_name": NSNull(),
                                  "timeline_id": NSNull(), "timeline_name": NSNull()]
        XCTAssertTrue(try connection(empty).matches(configuration, job: nil))
        var stopped = empty
        stopped["state"] = "not_running"; stopped["read_verified"] = false
        XCTAssertTrue(try connection(stopped).matches(configuration, job: nil))
        XCTAssertFalse(try connection(["project_id": NSNull(), "project_name": NSNull()]).matches(configuration, job: nil))
    }
}
