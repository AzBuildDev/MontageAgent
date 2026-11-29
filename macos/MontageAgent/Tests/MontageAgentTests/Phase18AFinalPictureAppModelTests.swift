import Foundation
import XCTest
@testable import MontageAgent

final class Phase18AFinalPictureAppModelTests: XCTestCase {
    private let runID = "run-phase18a-final-app"
    private let manifestSHA = String(repeating: "f", count: 64)

    private func liveHandoff() -> Phase18ALiveHandoff {
        let current: JSONValue = .object([
            "action": .string("get_current"),
            "timeline_id": .string("duplicate-final"),
            "timeline_name": .string("Original final edit"),
        ])
        let steps = [
            Phase18ALiveRequestStep(
                sequence: 1, tool: "timeline", action: "set_current",
                targetTimelineID: "duplicate-final", params: .object(["index": .number(2)]),
                expectedReadback: current, readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 2, tool: "timeline", action: "get_current",
                targetTimelineID: "duplicate-final", params: .object([:]),
                expectedReadback: current, readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 3, tool: "timeline", action: "get_current",
                targetTimelineID: "duplicate-final", params: .object([:]),
                expectedReadback: current, readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 4, tool: "timeline", action: "add_track",
                targetTimelineID: "duplicate-final",
                params: .object([
                    "track_type": .string("video"),
                    "options": .object(["index": .number(1)]),
                ]),
                expectedReadback: nil, readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 5, tool: "timeline", action: "get_track_count",
                targetTimelineID: "duplicate-final",
                params: .object(["track_type": .string("video")]),
                expectedReadback: .object(["count": .number(1)]), readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 6, tool: "timeline", action: "get_current",
                targetTimelineID: "duplicate-final", params: .object([:]),
                expectedReadback: current, readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 7, tool: "media_pool", action: "append_to_timeline",
                targetTimelineID: "duplicate-final",
                params: .object(["clip_infos": .array([.object([
                    "media_pool_item_id": .string("media-1"),
                ])])]),
                expectedReadback: nil, readbackRequired: true
            ),
        ]
        return Phase18ALiveHandoff(
            schemaVersion: 1,
            kind: "phase18a_live_execution_handoff",
            runID: runID,
            manifestSHA256: manifestSHA,
            executionContext: "production",
            useContext: "production",
            resolveMediaInventorySHA256: String(repeating: "1", count: 64),
            boundResolveEditPlanSHA256: String(repeating: "2", count: 64),
            resolveExecutionRequestSHA256: String(repeating: "3", count: 64),
            resolveExecutionReceiptSHA256: String(repeating: "4", count: 64),
            originalTimelineID: "original-id",
            originalTimelineName: "Original",
            duplicateTimelineID: "duplicate-final",
            duplicateTimelineName: "Original final edit",
            requestSteps: steps,
            approvalPolicy: Phase18AApprovalPolicy(
                humanApprovalRequired: true,
                ephemeralConfirmTokenRequiredAtExecution: true,
                confirmTokenPersisted: false,
                timelineVersioningRequired: true
            ),
            requiresExplicitHumanConfirmation: true,
            ephemeralConfirmTokenRequired: true,
            confirmTokenPersisted: false,
            liveExecutor: "davinci-resolve-pro"
        )
    }

    private func assembly(_ handoff: Phase18ALiveHandoff) -> Phase18AAssemblyExecution {
        Phase18AAssemblyExecution(
            schemaVersion: 1,
            handoff: handoff,
            results: handoff.requestSteps.map { step in
                Phase18AAssemblyStepResult(
                    sequence: step.sequence,
                    tool: step.tool,
                    action: step.action,
                    result: .object(["success": .bool(true)])
                )
            }
        )
    }

    private func ordered(_ directive: CandidateReviewDirective) -> CandidateReviewCompletion {
        .ordered(
            directive.stage,
            CandidateReviewOrderedExecution(
                schemaVersion: 1,
                handoff: directive.handoff,
                results: directive.steps.map { step in
                    CandidateReviewStepResult(
                        sequence: step.sequence,
                        tool: step.tool,
                        action: step.action,
                        result: .object(["success": .bool(true)])
                    )
                }
            )
        )
    }

    @MainActor
    private func makeFixture() async throws -> (model: AppModel, root: URL) {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("phase18a-final-picture-\(UUID().uuidString)")
        try FileManager.default.createDirectory(
            at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: root.appendingPathComponent("runs"), withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: root.appendingPathComponent("log"), withIntermediateDirectories: true
        )
        try Self.fakeBridge.write(
            to: root.appendingPathComponent("scripts/macos_app_bridge.py"),
            atomically: true,
            encoding: .utf8
        )

        let defaults = UserDefaults.standard
        let keys = ["montage.workspaceRoot", "montage.pythonExecutable", "montage.runRoot"]
        let old = Dictionary(uniqueKeysWithValues: keys.map { ($0, defaults.object(forKey: $0)) })
        defaults.set(root.path, forKey: keys[0])
        defaults.set("/usr/bin/python3", forKey: keys[1])
        defaults.set(root.appendingPathComponent("runs").path, forKey: keys[2])
        let model = AppModel(localVisionJobStart: { _, _ in
            let (stream, continuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
            continuation.yield(LocalVisionJobEvent(
                kind: .ready,
                jobID: "phase18a-geometry-job",
                model: CandidateReviewPreparedJob.fixedModelID,
                batchCount: 1,
                totalItems: 1
            ))
            continuation.yield(LocalVisionJobEvent(
                kind: .reviewStarted, reviewKind: "qwen_geometry"
            ))
            continuation.yield(LocalVisionJobEvent(
                kind: .itemCompleted,
                itemIndex: 1,
                itemID: "placement-1",
                completedItems: 1,
                totalItems: 1
            ))
            continuation.yield(LocalVisionJobEvent(
                kind: .reviewStarted, reviewKind: "gemma_geometry_blind_review"
            ))
            continuation.yield(LocalVisionJobEvent(
                kind: .completed,
                completedItems: 1,
                totalItems: 1,
                resultPath: root.appendingPathComponent(
                    "runs/\(self.runID)/phase18a-live/local_qwen_candidate_geometry_result.json"
                ).path
            ))
            continuation.finish()
            return LocalVisionJobHandle(events: stream) { continuation.finish() }
        })
        for key in keys {
            if let value = old[key] ?? nil { defaults.set(value, forKey: key) }
            else { defaults.removeObject(forKey: key) }
        }
        try await model.inspect(runID: runID)
        model.phase18aLiveHandoff = liveHandoff()
        return (model, root)
    }

    @MainActor
    private func waitUntil(
        timeout: TimeInterval = 4,
        _ condition: @escaping () -> Bool
    ) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if condition() { return true }
            try? await Task.sleep(for: .milliseconds(20))
        }
        return condition()
    }

    private func commands(_ root: URL) -> [String] {
        let path = root.appendingPathComponent("log/commands.log")
        guard let value = try? String(contentsOf: path, encoding: .utf8) else { return [] }
        return value.split(separator: "\n").map(String.init)
    }

    @MainActor
    func testAssemblyThroughFinalPictureRepairAdvancesToPhase18B1() async throws {
        let fixture = try await makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let live = try XCTUnwrap(fixture.model.phase18aLiveHandoff)
        XCTAssertTrue(fixture.model.selectedRun?.canBuildPhase18ALiveHandoff == true)

        await fixture.model.handlePhase18AAssemblyCompletion(assembly(live))
        var directive = try XCTUnwrap(fixture.model.candidateReviewDirective)
        XCTAssertEqual(directive.stage, .phase18aCapture)

        await fixture.model.handleCandidateReviewCompletion(ordered(directive))
        let reachedRepair = await waitUntil {
            fixture.model.candidateReviewJob.phase == .resolveRepair
        }
        XCTAssertTrue(reachedRepair)
        directive = try XCTUnwrap(fixture.model.candidateReviewDirective)
        XCTAssertEqual(directive.stage, .phase18aRepair)

        await fixture.model.handleCandidateReviewCompletion(ordered(directive))
        let reachedPhase18B1 = await waitUntil {
            fixture.model.selectedRun?.canImportPhase18B1 == true
        }
        XCTAssertTrue(reachedPhase18B1)
        XCTAssertNil(fixture.model.candidateReviewDirective)
        XCTAssertNil(fixture.model.phase18aLiveHandoff)
        XCTAssertEqual(commands(fixture.root), [
            "inspect_run",
            "build_phase18a_picture_capture_handoff",
            "complete_phase18a_picture_capture",
            "import_phase18a_geometry_result",
            "complete_phase18a_picture_repairs",
            "list_runs",
        ])
    }

    private static let fakeBridge = #"""
    import json, os, sys

    BASE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    LOG = os.path.join(BASE, "log", "commands.log")
    CLOSED = os.path.join(BASE, "log", "closed")
    RUN = "run-phase18a-final-app"
    SHA = "f" * 64
    CLOSED_SHA = "9" * 64
    MODEL = "mlx-community/Qwen3.5-9B-MLX-4bit"
    REVISION = "938d8919941c6e7efd3c7150eff7fe9d12afa631"
    POLICY = {"human_approval_required": True, "ephemeral_confirm_token_required_at_execution": True, "confirm_token_persisted": False, "timeline_versioning_required": True}
    WORKSPACE = {"project_id": "project-1", "project_name": "Project", "original_timeline_id": "original-id", "original_timeline_name": "Original", "duplicate_timeline_id": "duplicate-final", "duplicate_timeline_name": "Original final edit"}

    def trace(command):
        with open(LOG, "a") as handle: handle.write(command + "\n")

    def stage(status, kinds=None):
        kinds = kinds or []
        return {"status": status, "evidence_context": "production_readback" if status == "verified" else "pending_review", "gaps": [], "artifact_kinds": kinds, "artifact_summaries": [{"artifact_kind": kind, "artifact_sha256": "8" * 64, "source": "phase18", "state": "attached", "reason": None} for kind in kinds]}

    def summary(closed=False):
        kinds = ["resolve_media_inventory", "bound_resolve_edit_plan", "resolve_execution_request", "resolve_execution_receipt"]
        value = {"run_id": RUN, "mode": "create", "production_profile": "story_montage", "execution_context": "production", "current_stage": "audio_captions" if closed else "phase18a", "next_action": "attach_phase18b1_artifacts" if closed else "attach_phase18a_execution_artifacts", "truth_status": "local_contract_pending", "gaps": [], "stages": {"phase18a": stage("verified" if closed else "pending", kinds), "audio_captions": stage("pending", [])}, "approval_history": [], "checkpoint_count": 0, "manifest_path": os.path.join(BASE, "runs", RUN, "manifest.json"), "manifest_sha256": CLOSED_SHA if closed else SHA}
        if not closed:
            value["phase18a_live_status"] = {"execution_context": "production", "receipt_status": "dry_run_verified", "phase_status": "pending", "evidence_context": "pending_review", "verified": False, "ready_for_controlled_execution": True, "manifest_sha256": SHA, "request_sha256": "3" * 64, "live_state": "ready_for_controlled_execution", "original_timeline_id": "original-id", "original_timeline_name": "Original", "duplicate_timeline_id": "duplicate-final", "duplicate_timeline_name": "Original final edit", "requires_explicit_human_confirmation": True, "ephemeral_confirm_token_required": True, "confirm_token_persisted": False, "live_executor": "davinci-resolve-pro"}
        return value

    def row(sequence, action, target="duplicate-final"):
        return {"sequence": sequence, "tool": "timeline", "action": action, "target_timeline_id": target, "params": {"timeline_id": target}, "readback_required": True}

    def capture_handoff():
        actions = [("set_current", "duplicate-final"), ("get_current", "duplicate-final"), ("probe_timeline_structure", "duplicate-final"), ("phase18a_picture_capture", "duplicate-final"), ("set_current", "original-id"), ("get_current", "original-id"), ("probe_timeline_structure", "original-id"), ("set_current", "duplicate-final"), ("get_current", "duplicate-final")]
        return {"schema_version": 1, "kind": "phase18a_picture_capture_handoff", "run_id": RUN, "manifest_sha256": SHA, "execution_context": "production", "execution_workspace": WORKSPACE, "request_steps": [row(index, action, target) for index, (action, target) in enumerate(actions, 1)], "approval_policy": POLICY, "requires_explicit_human_confirmation": True, "live_executor": "davinci-resolve-pro"}

    def repair_handoff():
        actions = [("set_current", "duplicate-final"), ("get_current", "duplicate-final"), ("phase18a_apply_picture_repairs", "duplicate-final"), ("probe_timeline_structure", "duplicate-final"), ("set_current", "original-id"), ("get_current", "original-id"), ("probe_timeline_structure", "original-id"), ("set_current", "duplicate-final"), ("get_current", "duplicate-final"), ("probe_timeline_structure", "duplicate-final")]
        return {"schema_version": 1, "kind": "phase18a_picture_repair_handoff", "run_id": RUN, "manifest_sha256": SHA, "execution_context": "production", "execution_workspace": WORKSPACE, "request_steps": [row(index, action, target) for index, (action, target) in enumerate(actions, 1)], "approval_policy": POLICY, "requires_explicit_human_confirmation": True, "live_executor": "davinci-resolve-pro"}

    def job():
        return {"schema_version": 1, "job_kind": "candidate_geometry_review", "job_id": "phase18a-geometry-job", "provider": "local_qwen", "model_id": MODEL, "model_revision": REVISION, "input_kind": "frames", "run_id": RUN, "manifest_sha256": SHA, "total_items": 1, "batch_count": 1, "plan": {"schema_version": 1}}

    request = json.loads(sys.stdin.readline())
    command = request.get("command", "")
    trace(command)
    if command == "inspect_run": result = summary(os.path.exists(CLOSED))
    elif command == "list_runs": result = {"run_root": os.path.join(BASE, "runs"), "runs": [summary(os.path.exists(CLOSED))]}
    elif command == "build_phase18a_picture_capture_handoff": result = {"handoff": capture_handoff(), "summary": summary(False)}
    elif command == "complete_phase18a_picture_capture": result = {"status": "assembled_pending_picture_repair", "capture_bundle_path": os.path.join(BASE, "capture.json"), "pending_receipt_path": os.path.join(BASE, "pending.json"), "job": job(), "summary": summary(False)}
    elif command == "import_phase18a_geometry_result": result = {"status": "ready_for_final_picture_repair", "handoff": repair_handoff(), "summary": summary(False)}
    elif command == "complete_phase18a_picture_repairs":
        open(CLOSED, "w").close()
        result = {"status": "executed_verified", "result_bundle_path": os.path.join(BASE, "result.json"), "receipt_sha256": "7" * 64, "summary": summary(True)}
    else:
        sys.stdout.write(json.dumps({"ok": False, "result": None, "error": {"code": "unsupported", "message": command}}) + "\n")
        sys.exit(0)
    sys.stdout.write(json.dumps({"ok": True, "result": result, "error": None}) + "\n")
    """#
}
