import Foundation
import XCTest
@testable import MontageAgent

final class CandidateReviewExecutionGuardTests: XCTestCase {
    private let runID = "run-candidate-review"
    private let manifestSHA = String(repeating: "a", count: 64)
    private let planID = "candidate-review-fixture"

    private var policy: JSONValue {
        .object([
            "human_approval_required": .bool(true),
            "ephemeral_confirm_token_required_at_execution": .bool(true),
            "confirm_token_persisted": .bool(false),
            "timeline_versioning_required": .bool(true),
        ])
    }

    private func step(_ sequence: Int, _ tool: String, _ action: String, params: JSONValue = .object([:])) -> JSONValue {
        .object([
            "sequence": .number(Double(sequence)),
            "tool": .string(tool),
            "action": .string(action),
            "params": params,
            "readback_required": .bool(true),
        ])
    }

    private func bootstrap() throws -> CandidateReviewDirective {
        try CandidateReviewDirective(handoff: .object([
            "schema_version": .number(1),
            "kind": .string(CandidateReviewDirective.Stage.bootstrap.kind),
            "run_id": .string(runID),
            "manifest_sha256": .string(manifestSHA),
            "plan_id": .string(planID),
            "execution_context": .string("production"),
            "request_steps": .array([
                step(1, "resolve_control", "launch"),
                step(2, "project_manager", "get_current"),
                step(3, "timeline", "list"),
                step(4, "timeline", "get_current"),
                step(5, "timeline", "probe_timeline_structure", params: .object([
                    "track_types": .array([.string("video"), .string("audio"), .string("subtitle")]),
                    "include_markers": .bool(true),
                    "include_clip_properties": .bool(false),
                ])),
            ]),
            "approval_policy": policy,
            "requires_explicit_human_confirmation": .bool(true),
            "live_executor": .string("davinci-resolve-pro"),
        ]))
    }

    private func capture() throws -> CandidateReviewDirective {
        let params: JSONValue = .object([
            "timeline_id": .string("timeline-review"),
            "output_directory": .string("/Users/tester/Documents/达芬奇调色/.test/candidate/raw"),
            "candidates": .array([.object(["candidate_id": .string("candidate-1")])]),
        ])
        return try CandidateReviewDirective(handoff: .object([
            "schema_version": .number(1),
            "kind": .string(CandidateReviewDirective.Stage.capture.kind),
            "run_id": .string(runID),
            "manifest_sha256": .string(manifestSHA),
            "review_workspace": .object([
                "project_id": .string("project-1"),
                "project_name": .string("Project"),
                "original_timeline_id": .string("timeline-original"),
                "original_timeline_name": .string("Original"),
                "duplicate_timeline_id": .string("timeline-review"),
                "duplicate_timeline_name": .string("Original candidate-review"),
            ]),
            "batch_count": .number(1),
            "batches": .array([.object([
                "batch_id": .string("batch-1"),
                "tool": .string("timeline"),
                "action": .string("candidate_review_capture"),
                "target_timeline_id": .string("timeline-review"),
                "params": params,
                "readback_required": .bool(true),
                "requires_explicit_human_confirmation": .bool(true),
            ])]),
            "approval_policy": policy,
            "requires_explicit_human_confirmation": .bool(true),
            "live_executor": .string("davinci-resolve-pro"),
        ]))
    }

    private func input(_ step: CandidateReviewExecutableStep) -> JSONValue {
        .object(["action": .string(step.action), "params": step.params])
    }

    private func phase18Directive(_ stage: CandidateReviewDirective.Stage) throws -> CandidateReviewDirective {
        let identities: [(String, String)]
        switch stage {
        case .phase18aCapture:
            identities = [
                ("timeline", "set_current"),
                ("timeline", "get_current"),
                ("timeline", "probe_timeline_structure"),
                ("timeline", "phase18a_picture_capture"),
                ("timeline", "set_current"),
                ("timeline", "get_current"),
                ("timeline", "probe_timeline_structure"),
                ("timeline", "set_current"),
                ("timeline", "get_current"),
            ]
        case .phase18aRepair:
            identities = [
                ("timeline", "set_current"),
                ("timeline", "get_current"),
                ("timeline", "phase18a_apply_picture_repairs"),
                ("timeline", "probe_timeline_structure"),
                ("timeline", "set_current"),
                ("timeline", "get_current"),
                ("timeline", "probe_timeline_structure"),
                ("timeline", "set_current"),
                ("timeline", "get_current"),
                ("timeline", "probe_timeline_structure"),
            ]
        default:
            throw CandidateReviewModelError.invalidHandoff
        }
        return try CandidateReviewDirective(handoff: .object([
            "schema_version": .number(1),
            "kind": .string(stage.kind),
            "run_id": .string(runID),
            "manifest_sha256": .string(manifestSHA),
            "execution_context": .string("production"),
            "execution_workspace": .object([
                "project_id": .string("project-1"),
                "project_name": .string("Project"),
                "original_timeline_id": .string("timeline-original"),
                "original_timeline_name": .string("Original"),
                "duplicate_timeline_id": .string("timeline-final"),
                "duplicate_timeline_name": .string("Original final edit"),
            ]),
            "request_steps": .array(identities.enumerated().map { index, identity in
                step(index + 1, identity.0, identity.1, params: .object([
                    "timeline_id": .string("timeline-final"),
                ]))
            }),
            "approval_policy": policy,
            "requires_explicit_human_confirmation": .bool(true),
            "live_executor": .string("davinci-resolve-pro"),
        ]))
    }

    private func decision(_ step: CandidateReviewExecutableStep) -> ClaudeToolRiskDecision {
        let data = try! JSONEncoder().encode(step.params)
        let params = try! XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        return ClaudeToolRiskPolicy.classify(
            toolName: CandidateReviewExecutionGuard.serverPrefix + step.tool,
            toolInput: ["action": step.action, "params": params],
            workspaceRoot: "/tmp"
        )
    }

    private func reserve(
        _ guardState: inout CandidateReviewExecutionGuard,
        directive: CandidateReviewDirective,
        step: CandidateReviewExecutableStep,
        id: String
    ) {
        let permissionID = UUID()
        XCTAssertEqual(
            guardState.reserve(
                permissionID: permissionID,
                toolUseID: id,
                toolName: CandidateReviewExecutionGuard.serverPrefix + step.tool,
                toolInput: input(step),
                decision: decision(step),
                currentRunID: runID,
                currentNextAction: directive.stage.boundaryNextAction,
                currentExecutionRunID: runID,
                currentExecutionKind: directive.kind
            ),
            .reserved(sequence: step.sequence, total: directive.steps.count)
        )
        XCTAssertTrue(guardState.authorize(permissionID: permissionID))
    }

    private func bootstrapResult(_ sequence: Int) -> JSONValue {
        switch sequence {
        case 1: return .object(["success": .bool(true)])
        case 2: return .object(["id": .string("project-1"), "name": .string("Project")])
        case 3: return .object(["timelines": .array([.object([
            "id": .string("timeline-original"), "name": .string("Original"), "index": .number(1),
        ])])])
        case 4: return .object(["id": .string("timeline-original"), "name": .string("Original")])
        default: return .object([
            "id": .string("timeline-original"), "name": .string("Original"), "tracks": .object([:]),
        ])
        }
    }

    func testBootstrapCompletesOnlyInExactOrderAndPreservesFullHandoff() throws {
        let directive = try bootstrap()
        var guardState = CandidateReviewExecutionGuard()
        XCTAssertTrue(guardState.configure(directive))
        XCTAssertEqual(decision(directive.steps[0]).classification, .requireApproval)

        for step in directive.steps {
            let id = "tool-\(step.sequence)"
            reserve(&guardState, directive: directive, step: step, id: id)
            let disposition = guardState.complete(
                toolUseID: id,
                toolName: CandidateReviewExecutionGuard.serverPrefix + step.tool,
                state: .succeeded,
                result: bootstrapResult(step.sequence)
            )
            if step.sequence < directive.steps.count {
                XCTAssertEqual(disposition, .advanced(sequence: step.sequence, total: directive.steps.count))
            } else {
                guard case .completed(.ordered(.bootstrap, let execution)) = disposition else {
                    return XCTFail("bootstrap should complete with ordered execution")
                }
                XCTAssertEqual(execution.handoff, directive.handoff)
                XCTAssertEqual(execution.results.map(\.sequence), [1, 2, 3, 4, 5])
            }
        }
    }

    func testCaptureRequiresApprovalAndProducesClosedBatchExecution() throws {
        let directive = try capture()
        var guardState = CandidateReviewExecutionGuard()
        guardState.configure(directive)
        let step = directive.steps[0]
        XCTAssertEqual(decision(step).classification, .requireApproval)
        reserve(&guardState, directive: directive, step: step, id: "capture-1")
        let result: JSONValue = .object([
            "success": .bool(true),
            "kind": .string("candidate_review_capture_receipt"),
            "timeline_id": .string("timeline-review"),
            "timeline_name": .string("Original candidate-review"),
            "candidate_count": .number(1),
            "candidates": .array([.object(["candidate_id": .string("candidate-1")])]),
        ])
        guard case .completed(.batch(.capture, let execution)) = guardState.complete(
            toolUseID: "capture-1",
            toolName: CandidateReviewExecutionGuard.serverPrefix + step.tool,
            state: .succeeded,
            result: result
        ) else { return XCTFail("capture should complete with batch execution") }
        XCTAssertEqual(execution.handoff, directive.handoff)
        XCTAssertEqual(execution.batchResults.map(\.batchID), ["batch-1"])
    }

    func testPhase18FinalCaptureAndRepairUseOrderedExecutionAtPhase18Boundary() throws {
        for stage in [CandidateReviewDirective.Stage.phase18aCapture, .phase18aRepair] {
            let directive = try phase18Directive(stage)
            var guardState = CandidateReviewExecutionGuard()
            guardState.configure(directive)

            for step in directive.steps {
                let id = "\(stage.rawValue)-\(step.sequence)"
                reserve(&guardState, directive: directive, step: step, id: id)
                let result: JSONValue
                switch step.action {
                case "get_current":
                    result = .object([
                        "id": .string("timeline-final"),
                        "name": .string("Original final edit"),
                    ])
                case "probe_timeline_structure":
                    result = .object([
                        "id": .string("timeline-final"),
                        "name": .string("Original final edit"),
                        "tracks": .object([:]),
                    ])
                case "phase18a_picture_capture":
                    result = .object([
                        "success": .bool(true),
                        "kind": .string("phase18a_picture_capture_receipt"),
                        "timeline_id": .string("timeline-final"),
                        "timeline_name": .string("Original final edit"),
                        "item_count": .number(1),
                        "items": .array([.object(["timeline_item_id": .string("item-1")])]),
                    ])
                case "phase18a_apply_picture_repairs":
                    result = .object([
                        "success": .bool(true),
                        "kind": .string("phase18a_picture_repair_receipt"),
                        "status": .string("repaired_frames_verified"),
                        "timeline_id": .string("timeline-final"),
                        "timeline_name": .string("Original final edit"),
                        "item_count": .number(1),
                        "items": .array([.object(["timeline_item_id": .string("item-1")])]),
                        "_versioning": .object(["analysis_run_id": .string("version-1")]),
                    ])
                default:
                    result = .object(["success": .bool(true)])
                }
                let disposition = guardState.complete(
                    toolUseID: id,
                    toolName: CandidateReviewExecutionGuard.serverPrefix + step.tool,
                    state: .succeeded,
                    result: result
                )
                if step.sequence == directive.steps.count {
                    guard case .completed(.ordered(let completedStage, let execution)) = disposition else {
                        return XCTFail("\(stage.rawValue) should complete as an ordered execution")
                    }
                    XCTAssertEqual(completedStage, stage)
                    XCTAssertEqual(execution.results.count, directive.steps.count)
                    XCTAssertEqual(execution.handoff, directive.handoff)
                }
            }
        }
    }

    func testWrongParamsAndMissingMutationReadbackFailClosed() throws {
        let directive = try capture()
        var guardState = CandidateReviewExecutionGuard()
        guardState.configure(directive)
        let step = directive.steps[0]
        let permissionID = UUID()
        XCTAssertEqual(
            guardState.reserve(
                permissionID: permissionID,
                toolUseID: "bad",
                toolName: CandidateReviewExecutionGuard.serverPrefix + step.tool,
                toolInput: .object(["action": .string(step.action), "params": .object([:])]),
                decision: decision(step),
                currentRunID: runID,
                currentNextAction: CandidateReviewExecutionGuard.boundaryNextAction,
                currentExecutionRunID: runID,
                currentExecutionKind: directive.kind
            ),
            .denied("工具调用不是候选审核 handoff 的精确下一步 #1")
        )

        reserve(&guardState, directive: directive, step: step, id: "capture-unknown")
        guard case .blocked = guardState.complete(
            toolUseID: "capture-unknown",
            toolName: CandidateReviewExecutionGuard.serverPrefix + step.tool,
            state: .failed,
            result: nil
        ) else { return XCTFail("failed capture must block unknown side effects") }
    }

    func testPreparedJobsPinKindsModelRunAndManifest() throws {
        for kind in CandidateReviewPreparedJob.Kind.allCasesForTests {
            let value: JSONValue = .object([
                "schema_version": .number(1),
                "job_kind": .string(kind.rawValue),
                "job_id": .string("job-\(kind.rawValue)"),
                "provider": .string("local_qwen"),
                "model_id": .string(CandidateReviewPreparedJob.fixedModelID),
                "model_revision": .string(CandidateReviewPreparedJob.fixedModelRevision),
                "input_kind": .string("frames"),
                "run_id": .string(runID),
                "manifest_sha256": .string(manifestSHA),
                "total_items": .number(9),
                "batch_count": .number(1),
                "plan": .object([:]),
            ])
            let job = try CandidateReviewPreparedJob(jsonValue: value)
            XCTAssertEqual(job.kind, kind)
            XCTAssertEqual(job.runID, runID)
            XCTAssertEqual(job.manifestSHA256, manifestSHA)
        }
    }

    func testRuntimeInjectsCandidateHandoffOnlyAtExactRunBoundary() throws {
        let directive = try capture()
        let base = #"{"kind":"montage_orchestration_context","schema_version":1,"workspace_root":"/tmp","run_projection":{"run_id":"run-candidate-review","next_action":"attach_phase17_strict_review"}}"#
        let attached = try ClaudeAppRuntime.contextByAttachingPhase18AHandoff(
            base,
            handoff: nil,
            candidateReviewDirective: directive
        )
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(attached.utf8)) as? [String: Any]
        )
        let execution = try XCTUnwrap(object["candidate_review_execution"] as? [String: Any])
        let handoff = try XCTUnwrap(execution["handoff"] as? [String: Any])
        XCTAssertEqual(handoff["kind"] as? String, directive.kind)
        XCTAssertEqual(handoff["run_id"] as? String, runID)

        let wrong = base.replacingOccurrences(of: runID, with: "run-other")
        XCTAssertEqual(
            try ClaudeAppRuntime.contextByAttachingPhase18AHandoff(
                wrong,
                handoff: nil,
                candidateReviewDirective: directive
            ),
            wrong
        )
    }

    func testCandidateBootstrapToolProjectionIsIdentityOnly() throws {
        let directive = try bootstrap()
        let stage = StageSummary(
            status: "pending",
            evidenceContext: "none",
            gaps: [],
            artifactKinds: [],
            artifactSummaries: []
        )
        let summary = RunSummary(
            runID: runID,
            mode: "create",
            productionProfile: "story_montage",
            executionContext: "production",
            currentStage: "candidate_review",
            nextAction: CandidateReviewExecutionGuard.boundaryNextAction,
            truthStatus: "local_contract_pending",
            gaps: [],
            stages: ["candidate_review": stage],
            approvalHistory: [],
            checkpointCount: 0,
            manifestPath: "/tmp/manifest.json",
            manifestSHA256: manifestSHA
        )
        let response = CandidateReviewHandoffResponse(handoff: directive.handoff, summary: summary)
        let resultObject = try JSONSerialization.jsonObject(with: JSONEncoder().encode(response))
        let data = try JSONSerialization.data(withJSONObject: [
            "ok": true,
            "result": resultObject,
            "error": NSNull(),
        ])
        let projection = try XCTUnwrap(
            ClaudeNDJSONStreamParser.extractCandidateReviewHandoffProjection(
                from: String(decoding: data, as: UTF8.self)
            )
        )
        XCTAssertEqual(projection.runID, runID)
        XCTAssertEqual(projection.manifestSHA256, manifestSHA)
        XCTAssertEqual(projection.planID, planID)
    }
}

private extension CandidateReviewPreparedJob.Kind {
    static var allCasesForTests: [Self] { [.geometry, .vision] }
}
