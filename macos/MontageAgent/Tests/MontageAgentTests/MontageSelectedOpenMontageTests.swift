import Foundation
import XCTest
@testable import MontageAgent

final class MontageSelectedOpenMontageTests: XCTestCase {
    func testMusicRecoveryRequiresCurrentEligibilityAndExactSelectedPlan() throws {
        let tool="mcp__montage-engine__montage_reconcile_openmontage_music"
        let selected=try selection(["music_apply_status":"official_music_requires_inspection",
            "music_reconciliation_state":"required"])
        let input:[String:Any]=["plan_path":selected.planPath,"plan_sha256":selected.planSHA256]
        XCTAssertTrue(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:input,selected:selected))
        for fields:[String:Any] in [[:], ["music_reconciliation_state":"blocked"],
            ["music_reconciliation_state":"required","music_apply_status":"soundtrack_applied_pending_listening_render"],
            ["music_reconciliation_state":"required","music_apply_status":"official_music_requires_inspection",
             "plan_sha256":String(repeating:"b",count:64)]] {
            XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:input,selected:try selection(fields)))
        }
    }
    func testIndependentCaptureMetadataToolStillRequiresExactSelectedTask() throws {
        let selected=try selection(["capture_continuation_state":"required"])
        XCTAssertEqual(selected.stages["capture_continuation"],"required")
        let tool="mcp__montage-engine__montage_create_openmontage_capture_continuation"
        XCTAssertTrue(ClaudeAppRuntime.isSelectedOpenMontageTool(tool))
        let input:[String:Any]=["plan_path":selected.planPath,"plan_sha256":selected.planSHA256]
        XCTAssertTrue(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:input,selected:selected))
        XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:input,selected:nil))
        let changed=try selection(["plan_sha256":String(repeating:"b",count:64)])
        XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName:tool,input:input,selected:changed))
    }
    private func selection(_ overrides: [String: Any] = [:]) throws -> MontageSelectedOpenMontageContext {
        var row: [String: Any] = [
            "job_id": "job-a", "plan_path": "/workspace/work/job-a/assembly-plan.json",
            "plan_sha256": String(repeating: "a", count: 64), "status": "assembled_pending_audio_render",
            "shot_count": 7, "duration_seconds": 30, "deferred_components": [],
            "semantic_confirmation_required": false,
            "music_receipt_path": "/workspace/work/job-a/music-receipt.json"
        ]
        row.merge(overrides) { _, new in new }
        let job = try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
        return try MontageSelectedOpenMontageContext(job: job, workspaceRoot: "/workspace")
    }

    func testProjectionRejectsEscapedPathsInvalidHashesAndForeignReceipts() throws {
        _ = try selection()
        for bad: [String: Any] in [
            ["plan_path": "/workspace/work/../outside/plan.json"],
            ["plan_path": "/workspace-other/work/plan.json"],
            ["plan_sha256": "short"],
            ["music_receipt_path": "/other/receipt.json"]
        ] { XCTAssertThrowsError(try selection(bad)) }
    }

    func testContinuationRequiresLiveExactPlanAndReceipt() throws {
        let selected = try selection()
        let tool = "mcp__montage-engine__montage_apply_openmontage_music"
        var input: [String: Any] = ["plan_path": selected.planPath, "plan_sha256": selected.planSHA256,
                                   "music_receipt_path": selected.receipts["music_receipt_path"]!]
        XCTAssertTrue(ClaudeAppRuntime.selectedOpenMontageMatches(toolName: tool, input: input, selected: selected))
        XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName: tool, input: input, selected: nil))
        let changed = try selection(["plan_sha256": String(repeating: "b", count: 64)])
        XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName: tool, input: input, selected: changed))
        input["music_receipt_path"] = "/workspace/work/job-b/music-receipt.json"
        XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName: tool, input: input, selected: selected))
        input.removeValue(forKey: "music_receipt_path")
        input["plan_path"] = "/workspace/work/job-b/assembly-plan.json"
        XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(toolName: tool, input: input, selected: selected))
    }

    func testOtherPlanRoutesRetainTheirExistingGuards() {
        XCTAssertTrue(ClaudeAppRuntime.selectedOpenMontageMatches(
            toolName: "mcp__montage-engine__montage_execute_direct_v2_edit",
            input: ["plan_path": "/workspace/other.json", "plan_sha256": "other"], selected: nil))
        XCTAssertFalse(ClaudeAppRuntime.selectedOpenMontageMatches(
            toolName: "mcp__montage-engine__montage_execute_openmontage_edit", input: [:], selected: nil))
    }

    func testNewTaskPreparationDoesNotRequireExistingSelection() {
        XCTAssertTrue(ClaudeAppRuntime.selectedOpenMontageMatches(
            toolName: "mcp__montage-engine__montage_prepare_openmontage_edit",
            input: ["idea_choices_json": "{}"], selected: nil))
    }

    func testPayloadCarriesSelectedJobWithoutLegacyRun() throws {
        var state = MontageOrchestrationState.default
        state.workspaceRoot = "/workspace"
        state.mode = .create
        state.idea = "continue"
        state.materialSource = .database(path: "/workspace/index.db", expectedSHA256: nil)
        let selected = try selection()
        let snapshot = try MontageContextSnapshot(state: state, selectedOpenMontageJob: selected)
        let data = Data(try snapshot.makeSystemContextJSON().utf8)
        let root = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        let job = try XCTUnwrap(root["selected_openmontage_job"] as? [String: Any])
        XCTAssertEqual(job["plan_path"] as? String, selected.planPath)
        XCTAssertEqual(job["plan_sha256"] as? String, selected.planSHA256)
        XCTAssertNil(root["run_projection"])
    }
}
