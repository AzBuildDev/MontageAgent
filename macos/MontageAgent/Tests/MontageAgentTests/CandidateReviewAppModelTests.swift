import Foundation
import XCTest
@testable import MontageAgent

final class CandidateReviewAppModelTests: XCTestCase {
    private let runID = "run-candidate-app-e2e"
    private let manifestSHA = String(repeating: "a", count: 64)
    private let targetSHA = String(repeating: "b", count: 64)
    private let bundleSHA = String(repeating: "c", count: 64)
    private let planSHA = String(repeating: "d", count: 64)
    private let handoffSHA = String(repeating: "e", count: 64)

    private var approvalPolicy: [String: Any] {
        [
            "human_approval_required": true,
            "ephemeral_confirm_token_required_at_execution": true,
            "confirm_token_persisted": false,
            "timeline_versioning_required": true,
        ]
    }

    private var reviewWorkspace: [String: Any] {
        [
            "project_id": "project-1",
            "project_name": "Project",
            "original_timeline_id": "timeline-original",
            "original_timeline_name": "Original",
            "duplicate_timeline_id": "timeline-review",
            "duplicate_timeline_name": "Original [candidate-review]",
        ]
    }

    private func summaryObject() -> [String: Any] {
        [
            "run_id": runID,
            "mode": "create",
            "production_profile": "story_montage",
            "execution_context": "production",
            "current_stage": "candidate_review",
            "next_action": CandidateReviewExecutionGuard.boundaryNextAction,
            "truth_status": "local_contract_pending",
            "gaps": [],
            "stages": [
                "candidate_review": [
                    "status": "pending",
                    "evidence_context": "pending_review",
                    "gaps": [],
                    "artifact_kinds": [],
                    "artifact_summaries": [],
                ],
            ],
            "approval_history": [],
            "checkpoint_count": 0,
            "manifest_path": NSNull(),
            "manifest_sha256": manifestSHA,
        ]
    }

    private func summary() -> RunSummary {
        var value = RunSummary(
            runID: runID,
            mode: "create",
            productionProfile: "story_montage",
            executionContext: "production",
            currentStage: "candidate_review",
            nextAction: CandidateReviewExecutionGuard.boundaryNextAction,
            truthStatus: "local_contract_pending",
            gaps: [],
            stages: [
                "candidate_review": StageSummary(
                    status: "pending",
                    evidenceContext: "pending_review",
                    gaps: [],
                    artifactKinds: [],
                    artifactSummaries: []
                ),
            ],
            approvalHistory: [],
            checkpointCount: 0,
            manifestPath: nil
        )
        value.manifestSHA256 = manifestSHA
        return value
    }

    private func step(_ sequence: Int, _ tool: String, _ action: String, params: [String: Any] = [:]) -> [String: Any] {
        [
            "sequence": sequence,
            "tool": tool,
            "action": action,
            "params": params,
            "readback_required": true,
        ]
    }

    private func orderedHandoff(
        kind: String,
        steps: [[String: Any]],
        includeWorkspace: Bool = true
    ) -> [String: Any] {
        var value: [String: Any] = [
            "schema_version": 1,
            "kind": kind,
            "run_id": runID,
            "manifest_sha256": manifestSHA,
            "execution_context": "production",
            "request_steps": steps,
            "approval_policy": approvalPolicy,
            "requires_explicit_human_confirmation": true,
            "live_executor": "davinci-resolve-pro",
        ]
        if includeWorkspace { value["review_workspace"] = reviewWorkspace }
        return value
    }

    private func batchHandoff(kind: String, action: String) -> [String: Any] {
        [
            "schema_version": 1,
            "kind": kind,
            "run_id": runID,
            "manifest_sha256": manifestSHA,
            "execution_context": "production",
            "review_workspace": reviewWorkspace,
            "batch_count": 1,
            "batches": [[
                "batch_id": "batch-1",
                "tool": "timeline",
                "action": action,
                "target_timeline_id": "timeline-review",
                "params": [
                    "timeline_id": "timeline-review",
                    "candidate_count": 1,
                    "candidates": [["candidate_id": "candidate-1"]],
                ],
                "readback_required": true,
                "requires_explicit_human_confirmation": true,
            ]],
            "approval_policy": approvalPolicy,
            "requires_explicit_human_confirmation": true,
            "live_executor": "davinci-resolve-pro",
        ]
    }

    private func bootstrapHandoff() -> [String: Any] {
        var value = orderedHandoff(
            kind: CandidateReviewDirective.Stage.bootstrap.kind,
            steps: [
                step(1, "resolve_control", "launch"),
                step(2, "project_manager", "get_current"),
                step(3, "timeline", "list"),
                step(4, "timeline", "get_current"),
                step(5, "timeline", "probe_timeline_structure", params: [
                    "track_types": ["video", "audio", "subtitle"],
                    "include_markers": true,
                    "include_clip_properties": false,
                ]),
            ],
            includeWorkspace: false
        )
        value["plan_id"] = "candidate-review-plan-1"
        return value
    }

    private func duplicateHandoff() -> [String: Any] {
        orderedHandoff(
            kind: CandidateReviewDirective.Stage.duplicate.kind,
            steps: [
                step(1, "timeline", "get_current"),
                step(2, "timeline", "duplicate", params: ["name": "Original [candidate-review]"]),
                step(3, "timeline", "list"),
                step(4, "timeline", "get_current"),
                step(5, "timeline", "probe_timeline_structure"),
                step(6, "timeline", "get_setting"),
                step(7, "media_pool", "phase18a_inventory_snapshot"),
            ]
        )
    }

    private func assemblyHandoff() -> [String: Any] {
        orderedHandoff(
            kind: CandidateReviewDirective.Stage.assembly.kind,
            steps: [
                step(1, "timeline", "set_current"),
                step(2, "timeline", "get_current"),
                step(3, "timeline", "add_track"),
                step(4, "timeline", "get_track_count"),
                step(5, "timeline", "get_current"),
                step(6, "media_pool", "append_to_timeline"),
                step(7, "timeline", "probe_timeline_structure"),
                step(8, "timeline", "set_current"),
                step(9, "timeline", "get_current"),
                step(10, "timeline", "probe_timeline_structure"),
                step(11, "timeline", "set_current"),
                step(12, "timeline", "get_current"),
            ]
        )
    }

    private func jobObject(kind: CandidateReviewPreparedJob.Kind) -> [String: Any] {
        [
            "schema_version": 1,
            "job_kind": kind.rawValue,
            "job_id": "job-\(kind.rawValue)",
            "provider": "local_qwen",
            "model_id": CandidateReviewPreparedJob.fixedModelID,
            "model_revision": CandidateReviewPreparedJob.fixedModelRevision,
            "input_kind": "frames",
            "run_id": runID,
            "manifest_sha256": manifestSHA,
            "total_items": 1,
            "batch_count": 1,
            "plan": ["schema_version": 1],
        ]
    }

    private func workbenchObject(root: URL) -> [String: Any] {
        let framePath = root.appendingPathComponent("runs/\(runID)/candidate-review/repaired-1.png").path
        return [
            "bundle_sha256": bundleSHA,
            "batch_id": "batch-1",
            "batch_size": 1,
            "is_tail_batch": true,
            "candidate_review_target_sha256": targetSHA,
            "import_ready": true,
            "accepted_count": 1,
            "rejected_count": 0,
            "blocking_gap_count": 0,
            "deterministic_edit_plan_sha256": planSHA,
            "phase17_handoff_sha256": handoffSHA,
            "candidates": [[
                "candidate_id": "candidate-1",
                "slot_id": "slot-1",
                "rank": 1,
                "tier": "automatic_eligible",
                "relative_path": "media/a.mov",
                "candidate_source_start": 0.0,
                "candidate_source_end": 1.0,
                "accepted_source_start": 0.0,
                "accepted_source_end": 1.0,
                "accepted_frame_indices": [1],
                "result_status": "accepted",
                "reason": "Visible action matches the requested beat",
                "reviewer": "agent_visual_review",
                "slot_reasoning": "The visible subject and action cover slot-1",
                "transition_notes": "Clean visual transition",
                "quality": [
                    "status": "verified",
                    "passed": true,
                    "quality_artifact_sha256": String(repeating: "f", count: 64),
                ],
                "frame_manifest_sha": String(repeating: "1", count: 64),
                "frame_origin": "resolve_rendered_repaired",
                "use_context": "production",
                "resolve_binding": [
                    "duplicate_timeline_id": "timeline-review",
                    "timeline_item_id": "item-1",
                    "picture_repair_marker_id": "marker-1",
                    "picture_repair_receipt_sha256": String(repeating: "2", count: 64),
                ],
                "frames": [[
                    "index": 1,
                    "time_seconds": 0.5,
                    "absolute_path": framePath,
                    "bytes_sha256": String(repeating: "3", count: 64),
                    "read": true,
                    "observation": "A person walks across a wet street at night",
                    "accepted_in_result": true,
                ]],
                "shots": [[
                    "shot_id": "candidate-1-shot-1",
                    "frame_indices": [1],
                    "subject": "A visible person on a wet street",
                    "action": "The person walks past distant headlights",
                    "timing": "The action develops through the shot",
                    "composition": "Layered medium-wide street composition",
                    "movement": "Stable camera with subject movement",
                    "lighting": "Low-key night lighting with reflected headlights",
                    "quality_control": "Usable repaired frame with no visible border",
                    "editorial_use": "Atmospheric establishing beat",
                ]],
            ]],
        ]
    }

    private func writeJSON(_ object: Any, to url: URL) throws {
        let data = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
        try data.write(to: url)
    }

    @MainActor
    private func makeFixture(
        start: @escaping (URL) -> LocalVisionJobStart
    ) throws -> (root: URL, model: AppModel, store: MontageOrchestrationStore) {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-candidate-app-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: root.appendingPathComponent("runs"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: root.appendingPathComponent("log"), withIntermediateDirectories: true)

        let summaryJSON = summaryObject()
        let bootstrap = bootstrapHandoff()
        let duplicate = duplicateHandoff()
        let assembly = assemblyHandoff()
        let capture = batchHandoff(
            kind: CandidateReviewDirective.Stage.capture.kind,
            action: "candidate_review_capture"
        )
        let repair = batchHandoff(
            kind: CandidateReviewDirective.Stage.repair.kind,
            action: "candidate_review_apply_repairs"
        )
        let responses: [String: Any] = [
            "bootstrap.json": ["handoff": bootstrap, "summary": summaryJSON],
            "duplicate.json": ["handoff": duplicate, "summary": summaryJSON],
            "assembly.json": ["handoff": assembly, "summary": summaryJSON],
            "capture.json": ["handoff": capture, "summary": summaryJSON],
            "capture-complete.json": [
                "status": "captured_frames_verified",
                "capture_bundle_path": root.appendingPathComponent("runs/\(runID)/candidate-review/capture.json").path,
                "job": jobObject(kind: .geometry),
                "summary": summaryJSON,
            ],
            "geometry-import.json": [
                "status": "ready_for_controlled_repair",
                "handoff": repair,
                "unresolved_count": 0,
                "conflict_count": 0,
                "summary": summaryJSON,
            ],
            "repair-complete.json": [
                "status": "repaired_frames_verified",
                "workspace_receipt_path": root.appendingPathComponent("runs/\(runID)/candidate-review/workspace.json").path,
                "job": jobObject(kind: .vision),
                "summary": summaryJSON,
            ],
            "vision-import.json": [
                "status": "phase17_bundle_preview_ready",
                "review_bundle_path": root.appendingPathComponent("runs/\(runID)/candidate-review/phase17-review.json").path,
                "review_workbench": workbenchObject(root: root),
                "conflict_count": 0,
                "summary": summaryJSON,
            ],
            "list.json": ["run_root": root.appendingPathComponent("runs").path, "runs": [summaryJSON]],
        ]
        for (name, object) in responses {
            try writeJSON(object, to: root.appendingPathComponent(name))
        }

        let script = #"""
        import json, os, sys
        base = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        request = json.loads(sys.stdin.readline())
        command = request.get("command", "")
        mapping = {
            "build_candidate_review_bootstrap_handoff": "bootstrap.json",
            "build_candidate_review_duplicate_handoff": "duplicate.json",
            "build_candidate_review_assembly_handoff": "assembly.json",
            "build_candidate_review_capture_handoff": "capture.json",
            "complete_candidate_review_capture": "capture-complete.json",
            "import_candidate_geometry_result": "geometry-import.json",
            "complete_candidate_review_repairs": "repair-complete.json",
            "import_candidate_vision_result": "vision-import.json",
            "list_runs": "list.json",
        }
        with open(os.path.join(base, "log", "commands.log"), "a") as handle:
            handle.write(command + "\n")
        filename = mapping.get(command)
        if filename is None:
            response = {"ok": False, "result": None, "error": {"code": "unsupported", "message": command}}
        else:
            with open(os.path.join(base, filename)) as handle:
                response = {"ok": True, "result": json.load(handle), "error": None}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()
        """#
        try script.write(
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
        let store = MontageOrchestrationStore()
        let model = AppModel(store: store, localVisionJobStart: start(root))
        for key in keys {
            if let value = old[key] ?? nil { defaults.set(value, forKey: key) }
            else { defaults.removeObject(forKey: key) }
        }
        store.updateMode(.create)
        store.updateMaterialSource(.inventory(path: root.appendingPathComponent("media").path))
        store.updateIdea("Use the indexed footage to make a short night-street story")
        XCTAssertTrue(model.updateSelectedRun(summary()))
        return (root, model, store)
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

    private func orderedCompletion(_ directive: CandidateReviewDirective) -> CandidateReviewCompletion {
        let results = directive.steps.map {
            CandidateReviewStepResult(
                sequence: $0.sequence,
                tool: $0.tool,
                action: $0.action,
                result: .object(["success": .bool(true)])
            )
        }
        return .ordered(
            directive.stage,
            CandidateReviewOrderedExecution(schemaVersion: 1, handoff: directive.handoff, results: results)
        )
    }

    private func batchCompletion(_ directive: CandidateReviewDirective) -> CandidateReviewCompletion {
        let results = directive.steps.map {
            CandidateReviewBatchResult(
                batchID: $0.batchID!,
                tool: $0.tool,
                action: $0.action,
                result: .object(["success": .bool(true)])
            )
        }
        return .batch(
            directive.stage,
            CandidateReviewBatchExecution(schemaVersion: 1, handoff: directive.handoff, batchResults: results)
        )
    }

    private func commands(in root: URL) -> [String] {
        let text = (try? String(
            contentsOf: root.appendingPathComponent("log/commands.log"),
            encoding: .utf8
        )) ?? ""
        return text.split(separator: "\n").map(String.init)
    }

    @MainActor
    func testCandidateReviewRunsFromBootstrapThroughDualLocalReviewToPhase17Preview() async throws {
        var starts: [String] = []
        let fixture = try makeFixture { root in
            { _, plan in
                guard case .object(let object) = plan.jsonValue,
                      case .string(let kind)? = object["job_kind"] else {
                    throw LocalVisionJobClientError.invalidPlan
                }
                starts.append(kind)
                let resultName = kind == CandidateReviewPreparedJob.Kind.geometry.rawValue
                    ? "geometry-result.json" : "vision-result.json"
                let resultPath = root.appendingPathComponent("runs/\(self.runID)/candidate-review/\(resultName)").path
                let (stream, continuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
                continuation.yield(LocalVisionJobEvent(
                    kind: .ready,
                    jobID: "job-\(kind)",
                    model: CandidateReviewPreparedJob.fixedModelID,
                    batchCount: 1,
                    totalItems: 1
                ))
                continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "qwen_generation"))
                continuation.yield(LocalVisionJobEvent(
                    kind: .itemCompleted,
                    itemIndex: 1,
                    itemID: "candidate-1",
                    completedItems: 1,
                    totalItems: 1
                ))
                continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "gemma_blind_review"))
                continuation.yield(LocalVisionJobEvent(
                    kind: .itemCompleted,
                    itemIndex: 1,
                    itemID: "candidate-1",
                    completedItems: 1,
                    totalItems: 1
                ))
                continuation.yield(LocalVisionJobEvent(
                    kind: .completed,
                    completedItems: 1,
                    totalItems: 1,
                    resultPath: resultPath
                ))
                continuation.finish()
                return LocalVisionJobHandle(events: stream) { continuation.finish() }
            }
        }
        defer { try? FileManager.default.removeItem(at: fixture.root) }

        await fixture.model.startCandidateReviewWorkspace()
        var directive = try XCTUnwrap(fixture.model.candidateReviewDirective)
        XCTAssertEqual(directive.stage, .bootstrap)
        await fixture.model.handleCandidateReviewCompletion(orderedCompletion(directive))

        directive = try XCTUnwrap(fixture.model.candidateReviewDirective)
        XCTAssertEqual(directive.stage, .duplicate)
        await fixture.model.handleCandidateReviewCompletion(orderedCompletion(directive))

        directive = try XCTUnwrap(fixture.model.candidateReviewDirective)
        XCTAssertEqual(directive.stage, .assembly)
        await fixture.model.handleCandidateReviewCompletion(orderedCompletion(directive))

        directive = try XCTUnwrap(fixture.model.candidateReviewDirective)
        XCTAssertEqual(directive.stage, .capture)
        await fixture.model.handleCandidateReviewCompletion(batchCompletion(directive))

        let reachedRepair = await waitUntil { fixture.model.candidateReviewJob.phase == .resolveRepair }
        XCTAssertTrue(reachedRepair)
        directive = try XCTUnwrap(fixture.model.candidateReviewDirective)
        XCTAssertEqual(directive.stage, .repair)
        await fixture.model.handleCandidateReviewCompletion(batchCompletion(directive))

        let reachedPreview = await waitUntil { fixture.model.candidateReviewJob.phase == .previewReady }
        XCTAssertTrue(reachedPreview)
        XCTAssertEqual(starts, [
            CandidateReviewPreparedJob.Kind.geometry.rawValue,
            CandidateReviewPreparedJob.Kind.vision.rawValue,
        ])
        XCTAssertNil(fixture.model.candidateReviewDirective)
        XCTAssertEqual(fixture.model.phase17ReviewPreviewPath,
                       fixture.root.appendingPathComponent("runs/\(runID)/candidate-review/phase17-review.json").path)
        XCTAssertEqual(fixture.model.phase17ReviewWorkbench?.acceptedCount, 1)
        XCTAssertTrue(fixture.model.phase17ReviewWorkbench?.importReady == true)

        let context = try XCTUnwrap(fixture.model.chatContextSnapshot).makeSystemContextJSON()
        XCTAssertTrue(context.contains("confirm_phase17_preview"))
        XCTAssertFalse(context.contains("repaired-1.png"))
        XCTAssertFalse(context.contains("wet street"))
        XCTAssertEqual(commands(in: fixture.root), [
            "build_candidate_review_bootstrap_handoff",
            "list_runs",
            "build_candidate_review_duplicate_handoff",
            "build_candidate_review_assembly_handoff",
            "build_candidate_review_capture_handoff",
            "complete_candidate_review_capture",
            "import_candidate_geometry_result",
            "complete_candidate_review_repairs",
            "import_candidate_vision_result",
        ])
    }
}
