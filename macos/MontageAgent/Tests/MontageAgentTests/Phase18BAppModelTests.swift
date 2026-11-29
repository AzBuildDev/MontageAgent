import Foundation
import XCTest
@testable import MontageAgent

@MainActor
final class Phase18BAppModelTests: XCTestCase {
    private let b1RunID = "run-phase18b1-app"
    private let b2RunID = "run-phase18b2-app"
    private let deliveryRunID = "run-phase18b-delivery-app"

    private func sha(_ character: Character) -> String {
        String(repeating: String(character), count: 64)
    }

    private func summaryObject(
        runID: String,
        nextAction: String,
        stageName: String,
        artifactCount: Int = 0
    ) -> [String: Any] {
        let artifacts: [[String: Any]] = (0..<artifactCount).map { index in
            [
                "artifact_kind": "fixture-\(index)",
                "artifact_sha256": sha(Character(String((index + 1) % 10))),
                "source": "fixture",
                "state": "attached",
                "reason": NSNull(),
            ]
        }
        return [
            "run_id": runID,
            "mode": "create",
            "production_profile": "story_montage",
            "execution_context": "production",
            "current_stage": "phase18b",
            "next_action": nextAction,
            "truth_status": "local_contract_pending",
            "gaps": [],
            "stages": [
                stageName: [
                    "status": "pending",
                    "evidence_context": "pending_review",
                    "gaps": [],
                    "artifact_kinds": artifacts.map { $0["artifact_kind"]! },
                    "artifact_summaries": artifacts,
                ],
            ],
            "approval_history": [],
            "checkpoint_count": 0,
            "manifest_path": NSNull(),
        ]
    }

    private func summary(
        runID: String,
        nextAction: String,
        stageName: String,
        artifactCount: Int = 0
    ) throws -> RunSummary {
        let data = try JSONSerialization.data(withJSONObject: summaryObject(
            runID: runID,
            nextAction: nextAction,
            stageName: stageName,
            artifactCount: artifactCount
        ))
        return try JSONDecoder().decode(RunSummary.self, from: data)
    }

    private func directiveObject(
        runID: String,
        kind: String,
        nextAction: String,
        action: String,
        tool: String = "timeline",
        server: String = "davinci-resolve-pro"
    ) -> [String: Any] {
        [
            "schema_version": 1,
            "kind": kind,
            "run_id": runID,
            "next_action": nextAction,
            "steps": [[
                "sequence": 1,
                "server": server,
                "tool": tool,
                "action": action,
                "params": [:],
            ]],
        ]
    }

    private func b1Workbench(summary: [String: Any]) -> [String: Any] {
        [
            "kind": "phase18b1_bundle",
            "bundle_sha256": sha("1"),
            "import_ready": true,
            "resulting_stage_status": "verified",
            "receipt_status": "reviewed_no_change_verified",
            "execution_mode": "review",
            "resulting_manifest_sha256": sha("2"),
            "evidence": [
                "audio_evidence_manifest_sha256": sha("3"),
                "origin": "resolve_get_transcript_readback",
                "review_status": "reviewed",
                "heard_audio": false,
                "language": NSNull(),
                "timeline": [
                    "fps": ["numerator": 24, "denominator": 1],
                    "start_frame": 0,
                    "end_frame": 240,
                ],
                "cue_count": 0,
            ],
            "caption": NSNull(),
            "finishing": NSNull(),
            "approval": NSNull(),
            "request": [
                "audio_caption_execution_request_sha256": sha("4"),
                "steps": [
                    ["sequence": 1, "tool": "timeline", "action": "set_current", "readback_required": false],
                    ["sequence": 2, "tool": "timeline", "action": "get_current", "readback_required": true],
                    ["sequence": 3, "tool": "timeline", "action": "get_transcript", "readback_required": true],
                ],
                "custom_caption_delivery": "none",
                "external_actions": ["cloud": false, "tts": false, "music_generation": false],
            ],
            "receipt": [
                "audio_caption_execution_receipt_sha256": sha("5"),
                "evidence_origin": "davinci_resolve_pro_live",
                "sidecar_present": false,
                "sidecar": NSNull(),
                "failure_reason": NSNull(),
                "failed_step": NSNull(),
                "failed_action": NSNull(),
            ],
        ]
    }

    private func b2Workbench() -> [String: Any] {
        [
            "kind": "phase18b2_workbench.v1",
            "bundle_sha256": sha("1"),
            "import_ready": true,
            "resulting_stage_status": "verified",
            "style": [
                "artifact_version": "phase18b2.style_card.v2",
                "style_name": "restrained documentary",
                "reference_source": ["kind": "words", "words": "natural skin", "image": NSNull()],
                "reference_is_lut": false,
                "interpretation": ["mode": "restrained", "choices_recorded": true],
                "palette": [:],
                "white_balance": [:],
                "contrast_density": [:],
                "black_point": "retain detail",
                "highlight_behavior": "soft rolloff",
                "saturation": "restrained",
                "skin_handling": "natural",
                "texture": "clean",
                "hdr_constraints": [:],
                "style_card_sha256": sha("2"),
            ],
            "grade": [
                "artifact_version": "phase18b2.hdr_grade_plan.v2",
                "status": "executed_verified",
                "color_pipeline": [:],
                "recovery": [:],
                "drx": [
                    "path": "/tmp/look.drx", "sha256": sha("3"), "size": 512,
                    "node_count": 3,
                    "node_roles": ["technical_balance", "creative_palette", "hdr_highlight"],
                ],
                "drx_validation": [
                    "present": true, "tool": "davinci-resolve-advanced",
                    "tool_version": "fixture", "validation_artifact_sha256": sha("4"),
                ],
                "targets": [],
                "technical_balance_steps": [],
                "creative_steps": [],
                "dolby_vision": [:],
                "hdr_grade_plan_sha256": sha("5"),
            ],
            "request": [
                "mode": "apply", "steps": [],
                "grade_execution_request_sha256": sha("6"),
            ],
            "grade_receipt": [
                "status": "executed_verified", "mode": "apply", "response_count": 1,
                "evidence_origin": "davinci_resolve_pro_live",
                "failure": [
                    "failure_reason": NSNull(), "failed_step_sequence": NSNull(),
                    "failed_action": NSNull(),
                ],
                "render_receipt_sha256": sha("7"),
                "grade_execution_receipt_sha256": sha("8"),
            ],
            "qc": [
                "status": "verified", "frames": [],
                "strict_review": NSNull(),
                "visual_qc_receipt_sha256": sha("9"),
            ],
            "shas": [
                "style_card_sha256": sha("2"),
                "hdr_grade_plan_sha256": sha("5"),
                "grade_execution_request_sha256": sha("6"),
                "grade_execution_receipt_sha256": sha("8"),
                "visual_qc_receipt_sha256": sha("9"),
                "bundle_sha256": sha("1"),
                "manifest_sha256": sha("0"),
            ],
        ]
    }

    private func deliveryWorkbench() -> [String: Any] {
        [
            "kind": "phase18b2_delivery_bundle",
            "bundle_sha256": sha("1"),
            "import_ready": true,
            "resulting_stage_status": "verified",
            "resulting_manifest_sha256": sha("2"),
            "profile": [
                "delivery_profile_sha256": sha("3"), "status": "approved",
                "output_root": "/tmp/master-pq", "container": "mov",
                "codec": "ProRes422HQ",
                "resolution": ["width": 3840, "height": 2160],
                "fps": ["numerator": 24, "denominator": 1],
                "color_space": "Rec.2020 PQ",
                "hdr_metadata": ["transfer": "PQ"],
                "variants": [["variant_id": "master", "filename": "master-pq.mov", "language": "original"]],
            ],
            "approval": [
                "present": true, "approval_bundle_sha256": sha("4"),
                "subject_kind": "delivery_profile", "subject_sha256": sha("5"),
            ],
            "dependencies": [
                "audio_evidence_manifest": ["present": false, "artifact_sha256": NSNull()],
                "caption_plan": ["present": false, "artifact_sha256": NSNull()],
            ],
            "request": [
                "delivery_execution_request_sha256": sha("6"), "mode": "apply",
                "steps": [["sequence": 1, "tool": "render", "action": "safe_execute_delivery"]],
                "contains_render_start": true,
            ],
            "receipt": [
                "delivery_execution_receipt_sha256": sha("7"), "status": "verified",
                "mode": "apply", "evidence_origin": "davinci_resolve_live",
                "response_count": 3,
                "output_files": [["path": "/tmp/master-pq/master-pq.mov", "size": 4096, "mtime_ns": 10]],
                "failure_reason": NSNull(), "failed_step_sequence": NSNull(), "failed_action": NSNull(),
            ],
            "key_shas": [
                "delivery_profile_sha256": sha("3"),
                "delivery_execution_request_sha256": sha("6"),
                "delivery_execution_receipt_sha256": sha("7"),
                "hdr_grade_plan_sha256": sha("8"),
                "style_card_sha256": sha("9"),
                "grade_execution_request_sha256": sha("a"),
                "grade_execution_receipt_sha256": sha("b"),
                "visual_qc_receipt_sha256": sha("c"),
            ],
        ]
    }

    private func writeJSON(_ object: Any, to url: URL) throws {
        let data = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
        try data.write(to: url)
    }

    private func makeFixture(
        localVisionStart: LocalVisionJobStart? = nil
    ) throws -> (root: URL, model: AppModel) {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-phase18b-app-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: root.appendingPathComponent("runs"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: root.appendingPathComponent("log"), withIntermediateDirectories: true)

        let b1Summary = summaryObject(
            runID: b1RunID, nextAction: "attach_phase18b1_artifacts",
            stageName: "audio_captions", artifactCount: 1
        )
        let b2Summary = summaryObject(
            runID: b2RunID, nextAction: "await_live_grade_or_visual_qc",
            stageName: "style_hdr_qc", artifactCount: 1
        )
        let deliverySummary = summaryObject(
            runID: deliveryRunID, nextAction: "attach_delivery_dry_run_artifacts",
            stageName: "delivery"
        )

        let responses: [String: Any] = [
            "b1-start.json": [
                "handoff_path": root.appendingPathComponent("runs/\(b1RunID)/b1-handoff.json").path,
                "directive": directiveObject(
                    runID: b1RunID, kind: "phase18b1_review",
                    nextAction: "attach_phase18b1_artifacts", action: "get_transcript"
                ),
                "summary": b1Summary,
            ],
            "b1-complete.json": [
                "status": "reviewed_no_change_verified",
                "bundle_path": root.appendingPathComponent("runs/\(b1RunID)/b1-bundle.json").path,
                "workbench": b1Workbench(summary: b1Summary),
                "summary": b1Summary,
            ],
            "b2-start.json": [
                "handoff_path": root.appendingPathComponent("runs/\(b2RunID)/prepare-handoff.json").path,
                "directive": directiveObject(
                    runID: b2RunID, kind: "phase18b2_prepare",
                    nextAction: "await_live_grade_or_visual_qc", action: "phase18b2_prepare_grade_review"
                ),
                "summary": b2Summary,
            ],
            "b2-grade.json": [
                "handoff_path": root.appendingPathComponent("runs/\(b2RunID)/grade-handoff.json").path,
                "directive": directiveObject(
                    runID: b2RunID, kind: "phase18b2_grade",
                    nextAction: "await_live_grade_or_visual_qc", action: "safe_apply_drx",
                    tool: "timeline_item_color"
                ),
                "summary": b2Summary,
            ],
            "b2-job.json": [
                "status": "pending_visual_review",
                "workspace_path": root.appendingPathComponent("runs/\(b2RunID)/pending-visual.json").path,
                "job": ["job_kind": "phase18b2_visual_qc", "job_id": "job-b2", "total_items": 2],
                "summary": b2Summary,
            ],
            "b2-complete.json": [
                "status": "verified",
                "bundle_path": root.appendingPathComponent("runs/\(b2RunID)/b2-bundle.json").path,
                "workbench": b2Workbench(),
                "summary": b2Summary,
            ],
            "delivery-profile.json": [
                "subject_path": root.appendingPathComponent("runs/\(deliveryRunID)/profile-subject.json").path,
                "subject_sha256": sha("5"),
                "profile": ["resolution": "3840x2160", "transfer": "PQ", "codec": "ProRes422HQ"],
                "summary": deliverySummary,
            ],
            "delivery-start.json": [
                "handoff_path": root.appendingPathComponent("runs/\(deliveryRunID)/delivery-handoff.json").path,
                "directive": directiveObject(
                    runID: deliveryRunID, kind: "phase18b_delivery",
                    nextAction: "attach_delivery_dry_run_artifacts", action: "safe_execute_delivery",
                    tool: "render"
                ),
                "summary": deliverySummary,
            ],
            "delivery-complete.json": [
                "status": "verified",
                "bundle_path": root.appendingPathComponent("runs/\(deliveryRunID)/delivery-bundle.json").path,
                "output_files": [["variant_id": "master", "path": "/tmp/master-pq/master-pq.mov"]],
                "workbench": deliveryWorkbench(),
                "summary": deliverySummary,
            ],
        ]
        for (name, response) in responses {
            try writeJSON(response, to: root.appendingPathComponent(name))
        }

        let script = #"""
        import json, os, sys
        base = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        request = json.loads(sys.stdin.readline())
        command = request.get("command", "")
        mapping = {
            "build_phase18b1_review_handoff": "b1-start.json",
            "complete_phase18b1_live_execution": "b1-complete.json",
            "build_phase18b2_prepare_handoff": "b2-start.json",
            "complete_phase18b2_prepare": "b2-grade.json",
            "complete_phase18b2_grade_execution": "b2-job.json",
            "import_phase18b2_visual_result": "b2-complete.json",
            "prepare_phase18b_delivery_profile": "delivery-profile.json",
            "build_phase18b_delivery_live_handoff": "delivery-start.json",
            "complete_phase18b_delivery_live_execution": "delivery-complete.json",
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
        let previous = Dictionary(uniqueKeysWithValues: keys.map { ($0, defaults.object(forKey: $0)) })
        defaults.set(root.path, forKey: keys[0])
        defaults.set("/usr/bin/python3", forKey: keys[1])
        defaults.set(root.appendingPathComponent("runs").path, forKey: keys[2])
        let store = MontageOrchestrationStore()
        let model = AppModel(store: store, localVisionJobStart: localVisionStart)
        for key in keys {
            if let value = previous[key] ?? nil { defaults.set(value, forKey: key) }
            else { defaults.removeObject(forKey: key) }
        }
        store.updateMode(.create)
        store.updateProfile(.storyMontage)
        store.updateTargetDuration(30)
        store.updateIdea("Build a local Phase18B fixture")
        store.updateMaterialSource(.inventory(path: root.appendingPathComponent("media").path))
        return (root, model)
    }

    private func log(for directive: Phase18BExecutionDirective) -> Phase18BExecutionLog {
        Phase18BExecutionLog(
            schemaVersion: 1,
            kind: directive.kind,
            runID: directive.runID,
            entries: directive.steps.map { step in
                Phase18BExecutionLogEntry(
                    sequence: step.sequence,
                    server: step.server,
                    tool: step.tool,
                    action: step.action,
                    toolUseID: "tool-\(directive.kind)-\(step.sequence)",
                    result: .object(["success": .bool(true)])
                )
            }
        )
    }

    private func commands(in root: URL) -> [String] {
        let text = (try? String(
            contentsOf: root.appendingPathComponent("log/commands.log"),
            encoding: .utf8
        )) ?? ""
        return text.split(separator: "\n").map(String.init)
    }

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

    func testCompositionBindsB1DirectiveAndRoutesCompletionBackToAppModel() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        XCTAssertTrue(fixture.model.updateSelectedRun(try summary(
            runID: b1RunID, nextAction: "attach_phase18b1_artifacts",
            stageName: "audio_captions", artifactCount: 1
        )))
        let composition = MontageAppComposition(makeAppModel: { fixture.model })

        await fixture.model.startPhase18B1Review()
        let directive = try XCTUnwrap(fixture.model.phase18BExecutionDirective)
        XCTAssertEqual(directive.kind, "phase18b1_review")
        let guardBound = await waitUntil {
            composition.runtime.phase18BStatus.contains("get_transcript")
        }
        XCTAssertTrue(guardBound)

        composition.runtime.publishPhase18BCompletion(log(for: directive))
        let previewReady = await waitUntil {
            fixture.model.phase18BWorkflow.phase == .previewReady
        }
        XCTAssertTrue(previewReady)
        XCTAssertTrue(fixture.model.phase18B1Preview?.receiptVerifiedFromLiveResolve == true)
        XCTAssertNil(fixture.model.phase18BExecutionDirective)
        XCTAssertEqual(commands(in: fixture.root), [
            "build_phase18b1_review_handoff",
            "complete_phase18b1_live_execution",
        ])
    }

    func testB2RunsPrepareGradeDualLocalReviewAndProducesPreview() async throws {
        var observedJobKind: String?
        let fixture = try makeFixture { _, plan in
            if case .object(let object) = plan.jsonValue,
               case .string(let kind)? = object["job_kind"] {
                observedJobKind = kind
            }
            let resultPath = "/tmp/phase18b2-visual-result.json"
            let (stream, continuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
            continuation.yield(LocalVisionJobEvent(kind: .ready, jobID: "job-b2", totalItems: 2))
            continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "qwen_generation"))
            continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, completedItems: 2, totalItems: 2))
            continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "gemma_blind_review"))
            continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, completedItems: 2, totalItems: 2))
            continuation.yield(LocalVisionJobEvent(kind: .completed, completedItems: 2, totalItems: 2, resultPath: resultPath))
            continuation.finish()
            return LocalVisionJobHandle(events: stream) { continuation.finish() }
        }
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        XCTAssertTrue(fixture.model.updateSelectedRun(try summary(
            runID: b2RunID, nextAction: "await_live_grade_or_visual_qc",
            stageName: "style_hdr_qc", artifactCount: 1
        )))

        await fixture.model.startPhase18B2(
            styleName: " restrained documentary ",
            referenceWords: " natural skin and protected highlights "
        )
        var directive = try XCTUnwrap(fixture.model.phase18BExecutionDirective)
        XCTAssertEqual(directive.kind, "phase18b2_prepare")
        await fixture.model.handlePhase18BCompletion(log(for: directive))

        directive = try XCTUnwrap(fixture.model.phase18BExecutionDirective)
        XCTAssertEqual(directive.kind, "phase18b2_grade")
        XCTAssertEqual(fixture.model.phase18BWorkflow.phase, .resolveGrade)
        await fixture.model.handlePhase18BCompletion(log(for: directive))

        let previewReady = await waitUntil {
            fixture.model.phase18BWorkflow.phase == .previewReady
        }
        XCTAssertTrue(previewReady)
        XCTAssertEqual(observedJobKind, "phase18b2_visual_qc")
        XCTAssertTrue(fixture.model.phase18B2Preview?.importReady == true)
        XCTAssertTrue(fixture.model.phase18B2Preview?.gradeReceipt.verifiedFromLiveResolve == true)
        XCTAssertNil(fixture.model.phase18BExecutionDirective)
        XCTAssertEqual(commands(in: fixture.root), [
            "build_phase18b2_prepare_handoff",
            "complete_phase18b2_prepare",
            "complete_phase18b2_grade_execution",
            "import_phase18b2_visual_result",
        ])
    }

    func testDeliveryRequiresProfileApprovalThenAcceptsVerifiedLiveOutputs() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        XCTAssertTrue(fixture.model.updateSelectedRun(try summary(
            runID: deliveryRunID, nextAction: "attach_delivery_dry_run_artifacts",
            stageName: "delivery"
        )))

        await fixture.model.preparePhase18BDelivery()
        XCTAssertEqual(fixture.model.phase18BWorkflow.phase, .deliveryApproval)
        XCTAssertEqual(fixture.model.phase18BWorkflow.subjectSHA256, sha("5"))
        XCTAssertNotNil(fixture.model.phase18BDeliveryProfile)
        XCTAssertNil(fixture.model.phase18BExecutionDirective)

        await fixture.model.approveAndStartPhase18BDelivery()
        let directive = try XCTUnwrap(fixture.model.phase18BExecutionDirective)
        XCTAssertEqual(directive.kind, "phase18b_delivery")
        XCTAssertEqual(fixture.model.phase18BWorkflow.phase, .resolveDelivery)
        await fixture.model.handlePhase18BCompletion(log(for: directive))

        XCTAssertEqual(fixture.model.phase18BWorkflow.phase, .previewReady)
        XCTAssertTrue(fixture.model.deliveryPreview?.isVerifiedFromLiveResolve == true)
        XCTAssertEqual(fixture.model.deliveryPreview?.receipt.outputFiles.first?.size, 4096)
        XCTAssertNil(fixture.model.phase18BExecutionDirective)
        XCTAssertEqual(commands(in: fixture.root), [
            "prepare_phase18b_delivery_profile",
            "build_phase18b_delivery_live_handoff",
            "complete_phase18b_delivery_live_execution",
        ])
    }
}
