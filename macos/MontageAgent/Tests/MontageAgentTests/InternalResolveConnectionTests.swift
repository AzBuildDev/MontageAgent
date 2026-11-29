import XCTest
@testable import MontageAgent

final class InternalResolveConnectionTests: XCTestCase {
    private func decode(state: String, workspace: String = "/tmp/workspace") throws -> InternalResolveConnection {
        let data = try JSONSerialization.data(withJSONObject: [
            "format": "montage-internal-connection-1", "workspace": workspace,
            "state": state, "message": "test", "can_prepare": false,
            "can_verify": false, "can_install": false, "can_cancel": false,
            "request_count": 0, "unresolved_count": 0
        ])
        return try JSONDecoder().decode(InternalResolveConnection.self, from: data)
    }

    func testStartingAndUnknownNeverSayConnected() throws {
        XCTAssertEqual(try decode(state: "awaiting_verification").title, "等待核验")
        XCTAssertEqual(try decode(state: "outcome_unknown").title, "操作结果待核对")
        XCTAssertEqual(try decode(state: "code_changed").title, "需要更新连接")
        XCTAssertEqual(try decode(state: "verified").title, "连接已核验")
        XCTAssertEqual(try decode(state: "unexpected").title, "连接记录需检查")
    }

    func testVerifiedPresentationExpiresWithoutChangingCanonicalState() throws {
        let original = try decode(state: "verified")
        var object = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(original)) as? [String: Any])
        object["expires_at"] = 1000.0
        let value = try JSONDecoder().decode(InternalResolveConnection.self,
            from: JSONSerialization.data(withJSONObject: object))
        XCTAssertEqual(value.title(at: Date(timeIntervalSince1970: 999)), "连接已核验")
        XCTAssertEqual(value.title(at: Date(timeIntervalSince1970: 1000)), "会话已到期，请重新连接")
        XCTAssertEqual(value.state, "verified")
        XCTAssertFalse(value.canPrepare, "presentation must not authorize new native operations")
        XCTAssertEqual(try decode(state: "outcome_unknown").title(at: .distantFuture), "操作结果待核对")
    }

    func testWrongWorkspaceResponseCannotBeAdopted() throws {
        let configuration = AppConfiguration(workspaceRoot: "/tmp/other",
            pythonExecutable: "/usr/bin/python3", runRoot: "/tmp/other/runs")
        XCTAssertFalse(try decode(state: "verified").matches(configuration))
    }

    private func recovery(_ extra: [String: Any] = [:]) throws -> InternalResolveConnection {
        var value: [String: Any] = [
            "format": "montage-internal-connection-1", "workspace": "/tmp/workspace",
            "state": "verified", "message": "only independent fresh task", "can_prepare": true,
            "can_verify": false, "can_install": false, "can_cancel": false,
            "request_count": 1, "unresolved_count": 0,
            "plan_path": "/tmp/workspace/old.json", "expires_at": 1000.0,
            "recovery_scope": "independent_fresh_task",
        ]
        value.merge(extra) { _, new in new }
        return try JSONDecoder().decode(InternalResolveConnection.self,
            from: JSONSerialization.data(withJSONObject: value))
    }

    private func job(_ path: String, status: String = "assembly_plan_ready") throws -> OpenMontageJob {
        try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: [
            "job_id": path, "plan_path": path, "plan_sha256": String(repeating: "a", count: 64),
            "status": status, "shot_count": 1, "duration_seconds": 45, "deferred_components": [],
            "semantic_confirmation_required": false,
        ]))
    }

    func testIsolatedRecoveryNeverAdvertisesConnectedOrExpiryReconnect() throws {
        let value = try recovery()
        XCTAssertEqual(value.title, "旧任务已隔离，仅可新建任务")
        for date in [Date(timeIntervalSince1970: 999), Date(timeIntervalSince1970: 1001)] {
            XCTAssertEqual(value.title(at: date), "旧任务已隔离，仅可新建任务")
        }
        XCTAssertEqual(try recovery(["state": "code_changed"]).title, value.title)
    }

    func testIsolatedRecoveryRejectsOldPathAndExecutedJobButAllowsIndependentFreshPlan() throws {
        let value = try recovery()
        for old in [try job("/tmp/workspace/old.json"),
                    try job("/tmp/workspace/other.json", status: "assembled_pending_audio_render")] {
            XCTAssertFalse(value.canStartConnection(for: old))
            XCTAssertFalse(value.canPrepareConnection(for: old))
        }
        let fresh = try job("/tmp/workspace/new.json")
        XCTAssertTrue(value.canStartConnection(for: fresh))
        XCTAssertTrue(value.canPrepareConnection(for: fresh))
        XCTAssertFalse(value.canStartConnection(for: nil))
        XCTAssertFalse(value.canPrepareConnection(for: nil))
    }

    func testUnknownOrContradictoryRecoveryCannotAuthorizeNewConnection() throws {
        let fresh = try job("/tmp/workspace/new.json")
        for extra: [String: Any] in [["recovery_scope": "unexpected"], ["can_verify": true],
                                     ["unresolved_count": 1], ["can_prepare": false],
                                     ["state": "outcome_unknown"], ["plan_path": NSNull()]] {
            let value = try recovery(extra)
            XCTAssertFalse(value.canStartConnection(for: fresh), String(describing: extra))
            XCTAssertFalse(value.canPrepareConnection(for: fresh), String(describing: extra))
        }
        XCTAssertEqual(try recovery(["recovery_scope": "unexpected"]).title, "恢复范围需核对")
    }

    func testOnlyPrepareAndVerifySendExactJob() {
        XCTAssertTrue(InternalResolveConnectionAction.prepare.needsJob)
        XCTAssertTrue(InternalResolveConnectionAction.verify.needsJob)
        XCTAssertFalse(InternalResolveConnectionAction.inspect.needsJob)
        XCTAssertFalse(InternalResolveConnectionAction.install.needsJob)
        XCTAssertFalse(InternalResolveConnectionAction.cancel.needsJob)
    }
}
