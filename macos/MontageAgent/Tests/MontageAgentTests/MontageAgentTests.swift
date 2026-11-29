import XCTest
@testable import MontageAgent

final class MontageAgentTests: XCTestCase {
    func testCanonicalBridgeEnvelopeAndRunSummaryDecode() throws {
        let json = #"{"ok":true,"result":{"run_id":"run-demo","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"intake","next_action":"await_approval:intake","truth_status":"local_contract_pending","gaps":["reference"],"stages":{"intake":{"status":"pending","evidence_context":"none","gaps":[],"artifact_kinds":[],"artifact_summaries":[]}},"approval_history":[],"checkpoint_count":0,"manifest_path":"/tmp/run-demo/manifest.json"},"error":null}"#.data(using: .utf8)!
        let envelope = try JSONDecoder().decode(BridgeEnvelope.self, from: json)
        XCTAssertTrue(envelope.ok)
        let result = try XCTUnwrap(envelope.result)
        let summary = try JSONDecoder().decode(RunSummary.self, from: JSONEncoder().encode(result))
        XCTAssertEqual(summary.id, "run-demo")
        XCTAssertEqual(summary.approvalGate, "intake")
        XCTAssertEqual(summary.stages["intake"]?.status, "pending")
        XCTAssertEqual(summary.stages["intake"]?.artifactSummaries, [])
    }

    func testRunSummaryDoesNotInventCompletion() throws {
        let summary = RunSummary(runID: "r", mode: "discover", productionProfile: "clip_factory", executionContext: "test_only", currentStage: "candidate_review", nextAction: "await_approval:candidate_review", truthStatus: "test_only_pending", gaps: [], stages: [:], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        XCTAssertNotEqual(summary.truthStatus, "verified")
        XCTAssertEqual(summary.approvalGate, "candidate_review")
    }

    func testCandidateSetSummaryDecodesStrictReviewBoundary() throws {
        let json = #"{"run_id":"run-candidates","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"candidate_review","next_action":"await_approval:intake","truth_status":"local_contract_pending","gaps":[],"stages":{},"approval_history":[],"checkpoint_count":0,"manifest_path":null,"candidate_set_summary":{"candidate_set_sha256":"cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","slot_count":8,"review_required_slot_count":8,"candidate_count":40,"unique_clip_count":4,"unique_source_count":4,"exploratory_only_count":40,"automatic_eligible_count":0}}"#.data(using: .utf8)!
        let summary = try JSONDecoder().decode(RunSummary.self, from: json)
        let candidates = try XCTUnwrap(summary.candidateSetSummary)
        XCTAssertEqual(candidates.slotCount, 8)
        XCTAssertEqual(candidates.candidateCount, 40)
        XCTAssertEqual(candidates.uniqueSourceCount, 4)
        XCTAssertTrue(candidates.allSlotsRequireReview)
        XCTAssertTrue(candidates.requiresStrictReview)
        XCTAssertEqual(candidates.automaticEligibleCount, 0)
        XCTAssertTrue(summary.showsCandidateIntakeGate)
    }

    func testCandidateSetSummaryRemainsOptionalForOlderRunResponses() throws {
        let json = #"{"run_id":"run-legacy","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"candidate_review","next_action":"await_approval:intake","truth_status":"local_contract_pending","gaps":[],"stages":{},"approval_history":[],"checkpoint_count":0,"manifest_path":null}"#.data(using: .utf8)!
        let summary = try JSONDecoder().decode(RunSummary.self, from: json)
        XCTAssertNil(summary.candidateSetSummary)
        XCTAssertFalse(summary.showsCandidateIntakeGate)
    }

    func testArtifactSummaryDecodeKeepsPendingNullableSHAAndStateReason() throws {
        let json = #"{"run_id":"run-artifacts","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"candidate_review","next_action":"attach_phase17_strict_review","truth_status":"local_contract_pending","gaps":[],"stages":{"candidate_review":{"status":"pending","evidence_context":"none","gaps":[{"code":"candidate-review-required","stage":"candidate_review","severity":"blocking","message":"Phase 17 strict frame review has not been attached"}],"artifact_kinds":["candidate_frame_manifest","candidate_review_result"],"artifact_summaries":[{"artifact_kind":"candidate_frame_manifest","artifact_sha256":null,"source":"system","state":"pending","reason":"waiting for review bundle"},{"artifact_kind":"candidate_review_result","artifact_sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","source":"phase17","state":"attached","reason":null}]}},"approval_history":[],"checkpoint_count":0,"manifest_path":null}"#.data(using: .utf8)!
        let summary = try JSONDecoder().decode(RunSummary.self, from: json)
        let stage = try XCTUnwrap(summary.stages["candidate_review"])
        XCTAssertEqual(stage.artifactSummaries.count, 2)
        let pending = stage.artifactSummaries[0]
        XCTAssertEqual(pending.state, "pending")
        XCTAssertNil(pending.artifactSHA256)
        XCTAssertEqual(pending.source, "system")
        XCTAssertEqual(pending.reason, "waiting for review bundle")
        XCTAssertEqual(pending.shortSHA, "—")
        let attached = stage.artifactSummaries[1]
        XCTAssertEqual(attached.state, "attached")
        XCTAssertEqual(attached.artifactSHA256, "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
        XCTAssertNil(attached.reason)
        XCTAssertEqual(attached.shortSHA, "0123456789ab")
        XCTAssertEqual(stage.artifactKinds, ["candidate_frame_manifest", "candidate_review_result"])
    }

    func testPhase17ImportActionVisibleOnlyWhenLegal() throws {
        let legal = RunSummary(runID: "run-legal", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "candidate_review", nextAction: "attach_phase17_strict_review", truthStatus: "local_contract_pending", gaps: [], stages: [:], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        XCTAssertTrue(legal.canImportPhase17Review)
        let early = RunSummary(runID: "run-early", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "candidate_review", nextAction: "await_approval:intake", truthStatus: "local_contract_pending", gaps: [], stages: [:], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        XCTAssertFalse(early.canImportPhase17Review)
        let after = RunSummary(runID: "run-after", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "candidate_review", nextAction: "await_approval:candidate_review", truthStatus: "local_contract_pending", gaps: [], stages: [:], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        XCTAssertFalse(after.canImportPhase17Review)
    }

    func testPhase18APreviewCompleteJSONDecode() throws {
        let json = #"{"ok":true,"result":{"run_id":"run-p18a","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"phase18a","next_action":"attach_phase18a_execution_artifacts","truth_status":"local_contract_pending","gaps":[{"code":"phase18a-live-readback-pending","stage":"phase18a","severity":"blocking","message":"Phase 18A is not executed_verified; later phases cannot claim completion"}],"stages":{"phase18a":{"status":"pending","evidence_context":"pending_review","gaps":[],"artifact_kinds":["resolve_media_inventory","bound_resolve_edit_plan","resolve_execution_request","resolve_execution_receipt"],"artifact_summaries":[{"artifact_kind":"resolve_media_inventory","artifact_sha256":"1111111111111111111111111111111111111111111111111111111111111111","source":"phase18","state":"attached","reason":null},{"artifact_kind":"bound_resolve_edit_plan","artifact_sha256":"2222222222222222222222222222222222222222222222222222222222222222","source":"phase18","state":"attached","reason":null},{"artifact_kind":"resolve_execution_request","artifact_sha256":"3333333333333333333333333333333333333333333333333333333333333333","source":"phase18","state":"attached","reason":null},{"artifact_kind":"resolve_execution_receipt","artifact_sha256":"4444444444444444444444444444444444444444444444444444444444444444","source":"phase18","state":"attached","reason":null}]}},"approval_history":[],"checkpoint_count":0,"manifest_path":"/tmp/run-p18a/manifest.json","phase18a_preview":{"phase_status":"pending","request_sha256":"abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789","receipt_status":"dry_run_verified","original_timeline":{"timeline_id":"tl-original-001","timeline_name":"原始时间线","timeline_index":1},"duplicate_timeline":{"timeline_id":"tl-duplicate-001","timeline_name":"剪辑副本-001","timeline_index":2},"track_creation_steps":[{"track_type":"video","track_index":3,"expected_count":2}],"planned_placements":[{"execution_placement_id":"plc-1","slot_id":"s1","media_pool_item_id":"mpi-100","track_index":3,"source_start_frame":100,"source_end_frame":150,"record_start_frame":0,"record_end_frame":50,"record_start_frame_absolute":1000,"record_end_frame_absolute":1050},{"execution_placement_id":"plc-2","slot_id":"s2","media_pool_item_id":"mpi-200","track_index":3,"source_start_frame":200,"source_end_frame":260,"record_start_frame":50,"record_end_frame":110,"record_start_frame_absolute":1050,"record_end_frame_absolute":1110}],"request_actions":[{"sequence":1,"tool":"timeline","action":"set_current","target_timeline_id":"tl-duplicate-001","readback_required":true},{"sequence":2,"tool":"timeline","action":"add_track","target_timeline_id":"tl-duplicate-001","readback_required":true},{"sequence":3,"tool":"media_pool","action":"append_to_timeline","target_timeline_id":"tl-duplicate-001","readback_required":true}],"post_append_picture_repair_required":true,"approval_policy":{"human_approval_required":true,"ephemeral_confirm_token_required_at_execution":true,"confirm_token_persisted":false,"timeline_versioning_required":true}},"inventory_source":"inventory_json"},"error":null}"#.data(using: .utf8)!
        let envelope = try JSONDecoder().decode(BridgeEnvelope.self, from: json)
        XCTAssertTrue(envelope.ok)
        let result = try XCTUnwrap(envelope.result)
        let summary = try JSONDecoder().decode(RunSummary.self, from: JSONEncoder().encode(result))
        let preview = try XCTUnwrap(summary.phase18aPreview)
        XCTAssertEqual(preview.phaseStatus, "pending")
        XCTAssertEqual(preview.receiptStatus, "dry_run_verified")
        XCTAssertEqual(preview.requestSHA256, "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789")
        XCTAssertEqual(preview.originalTimeline.timelineID, "tl-original-001")
        XCTAssertEqual(preview.originalTimeline.timelineName, "原始时间线")
        XCTAssertEqual(preview.originalTimeline.timelineIndex, 1)
        XCTAssertEqual(preview.duplicateTimeline.timelineID, "tl-duplicate-001")
        XCTAssertEqual(preview.duplicateTimeline.timelineName, "剪辑副本-001")
        XCTAssertEqual(preview.duplicateTimeline.timelineIndex, 2)
        XCTAssertEqual(preview.trackCreationSteps, [TrackCreationStep(trackType: "video", trackIndex: 3, expectedCount: 2)])
        XCTAssertEqual(preview.plannedPlacements.count, 2)
        let first = preview.plannedPlacements[0]
        XCTAssertEqual(first.executionPlacementID, "plc-1")
        XCTAssertEqual(first.slotID, "s1")
        XCTAssertEqual(first.mediaPoolItemID, "mpi-100")
        XCTAssertEqual(first.trackIndex, 3)
        XCTAssertEqual(first.sourceStartFrame, 100)
        XCTAssertEqual(first.sourceEndFrame, 150)
        XCTAssertTrue(first.sourceEndFrame > first.sourceStartFrame)
        XCTAssertEqual(first.recordStartFrame, 0)
        XCTAssertEqual(first.recordEndFrame, 50)
        XCTAssertEqual(first.recordStartFrameAbsolute, 1000)
        XCTAssertEqual(first.recordEndFrameAbsolute, 1050)
        XCTAssertEqual(preview.requestActions.count, 3)
        for action in preview.requestActions {
            XCTAssertEqual(action.targetTimelineID, preview.duplicateTimeline.timelineID)
        }
        XCTAssertTrue(preview.postAppendPictureRepairRequired)
        XCTAssertTrue(preview.approvalPolicy.humanApprovalRequired)
        XCTAssertTrue(preview.approvalPolicy.ephemeralConfirmTokenRequiredAtExecution)
        XCTAssertFalse(preview.approvalPolicy.confirmTokenPersisted)
        XCTAssertTrue(preview.approvalPolicy.timelineVersioningRequired)
        XCTAssertNotEqual(summary.truthStatus, "verified")
        XCTAssertEqual(summary.truthStatus, "local_contract_pending")
        XCTAssertFalse(summary.canPreparePhase18ADryRun)
    }

    func testPhase18ADryRunButtonLegalOnly() throws {
        let legal = RunSummary(runID: "run-legal", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "phase18a", nextAction: "attach_phase18a_execution_artifacts", truthStatus: "local_contract_pending", gaps: [], stages: ["phase18a": StageSummary(status: "pending", evidenceContext: "none", gaps: [], artifactKinds: [], artifactSummaries: [])], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        XCTAssertTrue(legal.canPreparePhase18ADryRun)
        let early = RunSummary(runID: "run-early", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "phase18a", nextAction: "await_approval:intake", truthStatus: "local_contract_pending", gaps: [], stages: ["phase18a": StageSummary(status: "pending", evidenceContext: "none", gaps: [], artifactKinds: [], artifactSummaries: [])], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        XCTAssertFalse(early.canPreparePhase18ADryRun)
        let missingStage = RunSummary(runID: "run-missing-stage", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "phase18a", nextAction: "attach_phase18a_execution_artifacts", truthStatus: "local_contract_pending", gaps: [], stages: [:], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        XCTAssertFalse(missingStage.canPreparePhase18ADryRun)
        let pendingArtifacts = RunSummary(runID: "run-pending", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "phase18a", nextAction: "attach_phase18a_execution_artifacts", truthStatus: "local_contract_pending", gaps: [], stages: ["phase18a": StageSummary(status: "pending", evidenceContext: "pending_review", gaps: [], artifactKinds: ["resolve_media_inventory", "bound_resolve_edit_plan", "resolve_execution_request", "resolve_execution_receipt"], artifactSummaries: [
            ArtifactSummary(artifactKind: "resolve_media_inventory", artifactSHA256: nil, source: "phase18", state: "attached", reason: nil),
            ArtifactSummary(artifactKind: "bound_resolve_edit_plan", artifactSHA256: nil, source: "phase18", state: "attached", reason: nil),
            ArtifactSummary(artifactKind: "resolve_execution_request", artifactSHA256: nil, source: "phase18", state: "attached", reason: nil),
            ArtifactSummary(artifactKind: "resolve_execution_receipt", artifactSHA256: nil, source: "phase18", state: "attached", reason: nil),
        ])], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        XCTAssertFalse(pendingArtifacts.canPreparePhase18ADryRun)
    }

    func testConfigurationRejectsRelativePaths() {
        XCTAssertThrowsError(try AppConfiguration(workspaceRoot: "workspace", pythonExecutable: "/usr/bin/python3", runRoot: "/tmp/runs").validated())
    }

    func testConfigurationRequiresExistingWorkspaceDirectory() {
        XCTAssertThrowsError(try AppConfiguration(workspaceRoot: "/definitely/not/a/workspace", pythonExecutable: "/usr/bin/python3", runRoot: "/tmp/runs").validated())
    }

    func testGeneratedRunIdentifiersAreValidAndUnique() {
        let first = RunIdentifier.make()
        let second = RunIdentifier.make()
        XCTAssertTrue(first.hasPrefix("run-"))
        XCTAssertNotEqual(first, second)
        XCTAssertNil(first.range(of: "[^A-Za-z0-9._-]", options: .regularExpression))
    }

    func testRunSummaryWithoutLiveFieldsStillDecodes() throws {
        let oldJSON = #"{"run_id":"run-old","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"phase18a","next_action":"attach_phase18a_execution_artifacts","truth_status":"local_contract_pending","gaps":[],"stages":{"phase18a":{"status":"pending","evidence_context":"pending_review","gaps":[],"artifact_kinds":[],"artifact_summaries":[]}},"approval_history":[],"checkpoint_count":0,"manifest_path":null}"#.data(using: .utf8)!
        let summary = try JSONDecoder().decode(RunSummary.self, from: oldJSON)
        XCTAssertNil(summary.phase18aLiveStatus)
        XCTAssertNil(summary.phase18aPreview)
    }

    func testPhase18ALiveStatusReadyDecode() throws {
        let readyJSON = #"{"execution_context":"production","receipt_status":"dry_run_verified","phase_status":"pending","evidence_context":"pending_review","verified":false,"ready_for_controlled_execution":true,"manifest_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","request_sha256":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","live_state":"ready_for_controlled_execution","original_timeline_id":"tl-original-001","original_timeline_name":"原始时间线","duplicate_timeline_id":"tl-duplicate-001","duplicate_timeline_name":"剪辑副本-001","requires_explicit_human_confirmation":true,"ephemeral_confirm_token_required":true,"confirm_token_persisted":false,"live_executor":"davinci-resolve-pro"}"#.data(using: .utf8)!
        let status = try JSONDecoder().decode(Phase18ALiveStatus.self, from: readyJSON)
        XCTAssertEqual(status.executionContext, "production")
        XCTAssertEqual(status.receiptStatus, "dry_run_verified")
        XCTAssertEqual(status.liveState, "ready_for_controlled_execution")
        XCTAssertTrue(status.readyForControlledExecution)
        XCTAssertFalse(status.verified)
        XCTAssertTrue(status.isReadyForControlledExecution)
        XCTAssertFalse(status.isExecutedVerified)
        XCTAssertEqual(status.manifestSHA256, String(repeating: "a", count: 64))
        XCTAssertEqual(status.requestSHA256, String(repeating: "b", count: 64))
        XCTAssertEqual(status.originalTimelineID, "tl-original-001")
        XCTAssertEqual(status.originalTimelineName, "原始时间线")
        XCTAssertEqual(status.duplicateTimelineID, "tl-duplicate-001")
        XCTAssertEqual(status.duplicateTimelineName, "剪辑副本-001")
        XCTAssertEqual(status.requiresExplicitHumanConfirmation, true)
        XCTAssertEqual(status.ephemeralConfirmTokenRequired, true)
        XCTAssertEqual(status.confirmTokenPersisted, false)
        XCTAssertEqual(status.liveExecutor, "davinci-resolve-pro")
    }

    func testPhase18ALiveStatusExecutedOmitsReadyOnlyFields() throws {
        let executedJSON = #"{"execution_context":"production","receipt_status":"executed_verified","phase_status":"verified","evidence_context":"production_readback","verified":true,"ready_for_controlled_execution":false,"manifest_sha256":"cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","request_sha256":"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd","live_state":"executed_verified"}"#.data(using: .utf8)!
        let status = try JSONDecoder().decode(Phase18ALiveStatus.self, from: executedJSON)
        XCTAssertEqual(status.liveState, "executed_verified")
        XCTAssertTrue(status.verified)
        XCTAssertTrue(status.isExecutedVerified)
        XCTAssertFalse(status.readyForControlledExecution)
        XCTAssertFalse(status.isReadyForControlledExecution)
        XCTAssertNil(status.originalTimelineID)
        XCTAssertNil(status.originalTimelineName)
        XCTAssertNil(status.duplicateTimelineID)
        XCTAssertNil(status.duplicateTimelineName)
        XCTAssertNil(status.requiresExplicitHumanConfirmation)
        XCTAssertNil(status.ephemeralConfirmTokenRequired)
        XCTAssertNil(status.confirmTokenPersisted)
        XCTAssertNil(status.liveExecutor)
    }

    func testPhase18ALiveHandoffResponseDecodeAndSortedJSON() throws {
        let json = #"{"ok":true,"result":{"handoff":{"schema_version":1,"kind":"phase18a_live_execution_handoff","run_id":"run-p21c-handoff","manifest_sha256":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","execution_context":"production","use_context":"production","resolve_media_inventory_sha256":"1111111111111111111111111111111111111111111111111111111111111111","bound_resolve_edit_plan_sha256":"2222222222222222222222222222222222222222222222222222222222222222","resolve_execution_request_sha256":"3333333333333333333333333333333333333333333333333333333333333333","resolve_execution_receipt_sha256":"4444444444444444444444444444444444444444444444444444444444444444","original_timeline_id":"tl-original-001","original_timeline_name":"原始时间线","duplicate_timeline_id":"tl-duplicate-001","duplicate_timeline_name":"剪辑副本-001","request_steps":[{"sequence":1,"tool":"timeline","action":"set_current","target_timeline_id":"tl-duplicate-001","params":{"index":2},"expected_readback":{"action":"get_current","timeline_id":"tl-duplicate-001","timeline_name":"剪辑副本-001"},"readback_required":true},{"sequence":2,"tool":"timeline","action":"add_track","target_timeline_id":"tl-duplicate-001","params":{"track_type":"video","options":{"index":1}},"readback_required":true},{"sequence":3,"tool":"media_pool","action":"append_to_timeline","target_timeline_id":"tl-duplicate-001","params":{"clip_infos":[{"media_pool_item_id":"mpi-100","start_frame":100,"end_frame":150,"record_frame":0,"track_index":1,"media_type":1,"record_frame_mode":"relative"}]},"readback_required":true}],"approval_policy":{"human_approval_required":true,"ephemeral_confirm_token_required_at_execution":true,"confirm_token_persisted":false,"timeline_versioning_required":true},"requires_explicit_human_confirmation":true,"ephemeral_confirm_token_required":true,"confirm_token_persisted":false,"live_executor":"davinci-resolve-pro"},"summary":{"run_id":"run-p21c-handoff","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"phase18a","next_action":"attach_phase18a_execution_artifacts","truth_status":"local_contract_pending","gaps":[],"stages":{"phase18a":{"status":"pending","evidence_context":"pending_review","gaps":[],"artifact_kinds":[],"artifact_summaries":[]}},"approval_history":[],"checkpoint_count":0,"manifest_path":null,"phase18a_live_status":{"execution_context":"production","receipt_status":"dry_run_verified","phase_status":"pending","evidence_context":"pending_review","verified":false,"ready_for_controlled_execution":true,"manifest_sha256":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","request_sha256":"3333333333333333333333333333333333333333333333333333333333333333","live_state":"ready_for_controlled_execution","original_timeline_id":"tl-original-001","original_timeline_name":"原始时间线","duplicate_timeline_id":"tl-duplicate-001","duplicate_timeline_name":"剪辑副本-001","requires_explicit_human_confirmation":true,"ephemeral_confirm_token_required":true,"confirm_token_persisted":false,"live_executor":"davinci-resolve-pro"}}},"error":null}"#.data(using: .utf8)!
        let envelope = try JSONDecoder().decode(BridgeEnvelope.self, from: json)
        XCTAssertTrue(envelope.ok)
        let result = try XCTUnwrap(envelope.result)
        let response = try JSONDecoder().decode(Phase18ALiveHandoffResponse.self, from: JSONEncoder().encode(result))
        let handoff = response.handoff
        XCTAssertEqual(handoff.kind, "phase18a_live_execution_handoff")
        XCTAssertEqual(handoff.schemaVersion, 1)
        XCTAssertEqual(handoff.runID, "run-p21c-handoff")
        XCTAssertEqual(handoff.manifestSHA256, String(repeating: "e", count: 64))
        XCTAssertEqual(handoff.useContext, "production")
        XCTAssertEqual(handoff.resolveMediaInventorySHA256, String(repeating: "1", count: 64))
        XCTAssertEqual(handoff.boundResolveEditPlanSHA256, String(repeating: "2", count: 64))
        XCTAssertEqual(handoff.resolveExecutionRequestSHA256, String(repeating: "3", count: 64))
        XCTAssertEqual(handoff.resolveExecutionReceiptSHA256, String(repeating: "4", count: 64))
        XCTAssertEqual(handoff.originalTimelineID, "tl-original-001")
        XCTAssertEqual(handoff.duplicateTimelineID, "tl-duplicate-001")
        XCTAssertEqual(handoff.originalTimelineName, "原始时间线")
        XCTAssertEqual(handoff.duplicateTimelineName, "剪辑副本-001")
        XCTAssertEqual(handoff.requestSteps.count, 3)
        let firstStep = handoff.requestSteps[0]
        XCTAssertEqual(firstStep.sequence, 1)
        XCTAssertEqual(firstStep.tool, "timeline")
        XCTAssertEqual(firstStep.action, "set_current")
        XCTAssertEqual(firstStep.targetTimelineID, "tl-duplicate-001")
        XCTAssertTrue(firstStep.readbackRequired)
        XCTAssertEqual(firstStep.params, .object(["index": .number(2)]))
        XCTAssertEqual(firstStep.expectedReadback, .object(["action": .string("get_current"), "timeline_id": .string("tl-duplicate-001"), "timeline_name": .string("剪辑副本-001")]))
        XCTAssertNil(handoff.requestSteps[1].expectedReadback)
        XCTAssertNil(handoff.requestSteps[2].expectedReadback)
        XCTAssertTrue(handoff.approvalPolicy.humanApprovalRequired)
        XCTAssertTrue(handoff.approvalPolicy.ephemeralConfirmTokenRequiredAtExecution)
        XCTAssertFalse(handoff.approvalPolicy.confirmTokenPersisted)
        XCTAssertTrue(handoff.approvalPolicy.timelineVersioningRequired)
        XCTAssertTrue(handoff.requiresExplicitHumanConfirmation)
        XCTAssertTrue(handoff.ephemeralConfirmTokenRequired)
        XCTAssertFalse(handoff.confirmTokenPersisted)
        XCTAssertEqual(handoff.liveExecutor, "davinci-resolve-pro")
        XCTAssertEqual(response.summary.runID, "run-p21c-handoff")
        let live = try XCTUnwrap(response.summary.phase18aLiveStatus)
        XCTAssertTrue(live.isReadyForControlledExecution)
        XCTAssertTrue(response.summary.canBuildPhase18ALiveHandoff)
        let rawEnvelope = try XCTUnwrap(String(data: json, encoding: .utf8))
        let projection = try XCTUnwrap(
            ClaudeNDJSONStreamParser.extractPhase18ALiveHandoffProjection(from: rawEnvelope)
        )
        XCTAssertEqual(projection.runID, handoff.runID)
        XCTAssertEqual(projection.manifestSHA256, handoff.manifestSHA256)
        XCTAssertEqual(projection.resolveExecutionRequestSHA256, handoff.resolveExecutionRequestSHA256)
        XCTAssertTrue(projection.passesValidation)
        XCTAssertTrue(AppModel.phase18ALiveHandoffProjectionMatches(response: response, projection: projection))
        let wrongProjection = Phase18ALiveHandoffProjection(
            runID: projection.runID,
            manifestSHA256: projection.manifestSHA256,
            resolveExecutionRequestSHA256: String(repeating: "f", count: 64)
        )
        XCTAssertFalse(AppModel.phase18ALiveHandoffProjectionMatches(response: response, projection: wrongProjection))
        let sortedJSON = try XCTUnwrap(handoff.sortedJSONString)
        XCTAssertTrue(sortedJSON.contains(#""kind":"phase18a_live_execution_handoff""#))
        XCTAssertTrue(sortedJSON.contains(#""schema_version":1"#))
        let reDecoded = try JSONDecoder().decode(Phase18ALiveHandoff.self, from: Data(sortedJSON.utf8))
        XCTAssertEqual(reDecoded.requestSteps[0].expectedReadback, firstStep.expectedReadback)
        XCTAssertEqual(reDecoded.requestSteps[1].expectedReadback, nil)
        XCTAssertEqual(reDecoded.requestSteps[2].expectedReadback, nil)
    }

    func testPhase18ALiveHandoffHasNoTokenValueFields() throws {
        let json = #"{"schema_version":1,"kind":"phase18a_live_execution_handoff","run_id":"run-p21c-token","manifest_sha256":"ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff","execution_context":"production","use_context":"production","resolve_media_inventory_sha256":"1111111111111111111111111111111111111111111111111111111111111111","bound_resolve_edit_plan_sha256":"2222222222222222222222222222222222222222222222222222222222222222","resolve_execution_request_sha256":"3333333333333333333333333333333333333333333333333333333333333333","resolve_execution_receipt_sha256":"4444444444444444444444444444444444444444444444444444444444444444","original_timeline_id":"tl-original-001","original_timeline_name":"原始时间线","duplicate_timeline_id":"tl-duplicate-001","duplicate_timeline_name":"剪辑副本-001","request_steps":[{"sequence":1,"tool":"timeline","action":"set_current","target_timeline_id":"tl-duplicate-001","params":{"index":2},"expected_readback":{"action":"get_current","timeline_id":"tl-duplicate-001","timeline_name":"剪辑副本-001"},"readback_required":true}],"approval_policy":{"human_approval_required":true,"ephemeral_confirm_token_required_at_execution":true,"confirm_token_persisted":false,"timeline_versioning_required":true},"requires_explicit_human_confirmation":true,"ephemeral_confirm_token_required":true,"confirm_token_persisted":false,"live_executor":"davinci-resolve-pro"}"#.data(using: .utf8)!
        let handoff = try JSONDecoder().decode(Phase18ALiveHandoff.self, from: json)
        let sortedJSON = try XCTUnwrap(handoff.sortedJSONString)
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(sortedJSON.utf8)) as? [String: Any])
        let keys = collectKeys(object)
        XCTAssertFalse(keys.contains("confirm_token"), "handoff must not carry a confirm-token value field")
        XCTAssertTrue(keys.contains("ephemeral_confirm_token_required"))
        XCTAssertTrue(keys.contains("confirm_token_persisted"))
    }

    func testPhase18ALiveButtonLegalityProductionOnly() throws {
        let ready = Phase18ALiveStatus(executionContext: "production", receiptStatus: "dry_run_verified", phaseStatus: "pending", evidenceContext: "pending_review", verified: false, readyForControlledExecution: true, manifestSHA256: nil, requestSHA256: nil, liveState: "ready_for_controlled_execution", originalTimelineID: "tl-original-001", originalTimelineName: "原始时间线", duplicateTimelineID: "tl-duplicate-001", duplicateTimelineName: "剪辑副本-001", requiresExplicitHumanConfirmation: true, ephemeralConfirmTokenRequired: true, confirmTokenPersisted: false, liveExecutor: "davinci-resolve-pro")
        let executed = Phase18ALiveStatus(executionContext: "production", receiptStatus: "executed_verified", phaseStatus: "verified", evidenceContext: "production_readback", verified: true, readyForControlledExecution: false, manifestSHA256: nil, requestSHA256: nil, liveState: "executed_verified", originalTimelineID: nil, originalTimelineName: nil, duplicateTimelineID: nil, duplicateTimelineName: nil, requiresExplicitHumanConfirmation: nil, ephemeralConfirmTokenRequired: nil, confirmTokenPersisted: nil, liveExecutor: nil)

        let productionReady = makeLiveSummary(executionContext: "production", nextAction: "attach_phase18a_execution_artifacts", live: ready)
        XCTAssertTrue(productionReady.canBuildPhase18ALiveHandoff)

        let executedProduction = makeLiveSummary(executionContext: "production", nextAction: "attach_phase18a_execution_artifacts", live: executed)
        XCTAssertFalse(executedProduction.canBuildPhase18ALiveHandoff)

        let testOnlyReady = makeLiveSummary(executionContext: "test_only", nextAction: "attach_phase18a_execution_artifacts", live: ready)
        XCTAssertFalse(testOnlyReady.canBuildPhase18ALiveHandoff)

        let productionNoLive = makeLiveSummary(executionContext: "production", nextAction: "attach_phase18a_execution_artifacts", live: nil)
        XCTAssertFalse(productionNoLive.canBuildPhase18ALiveHandoff)

        let earlyAction = makeLiveSummary(executionContext: "production", nextAction: "await_approval:intake", live: ready)
        XCTAssertFalse(earlyAction.canBuildPhase18ALiveHandoff)
    }

    func testPhase18APreviewNewEvidenceFieldsDecodeWithoutBreakingOldPayloads() throws {
        let newJSON = #"{"run_id":"run-preview-new","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"phase18a","next_action":"attach_phase18a_execution_artifacts","truth_status":"local_contract_pending","gaps":[],"stages":{"phase18a":{"status":"pending","evidence_context":"pending_review","gaps":[],"artifact_kinds":[],"artifact_summaries":[]}},"approval_history":[],"checkpoint_count":0,"manifest_path":null,"phase18a_preview":{"phase_status":"pending","evidence_context":"pending_review","verified":false,"request_sha256":"abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789","receipt_status":"dry_run_verified","original_timeline":{"timeline_id":"tl-original-001","timeline_name":"原始时间线","timeline_index":1},"duplicate_timeline":{"timeline_id":"tl-duplicate-001","timeline_name":"剪辑副本-001","timeline_index":2},"track_creation_steps":[],"planned_placements":[],"request_actions":[],"post_append_picture_repair_required":true,"approval_policy":{"human_approval_required":true,"ephemeral_confirm_token_required_at_execution":true,"confirm_token_persisted":false,"timeline_versioning_required":true}}}"#.data(using: .utf8)!
        let summary = try JSONDecoder().decode(RunSummary.self, from: newJSON)
        let preview = try XCTUnwrap(summary.phase18aPreview)
        XCTAssertEqual(preview.evidenceContext, "pending_review")
        XCTAssertEqual(preview.verified, false)
        XCTAssertEqual(preview.phaseStatus, "pending")

        let oldJSON = #"{"run_id":"run-preview-old","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"phase18a","next_action":"attach_phase18a_execution_artifacts","truth_status":"local_contract_pending","gaps":[],"stages":{"phase18a":{"status":"pending","evidence_context":"pending_review","gaps":[],"artifact_kinds":[],"artifact_summaries":[]}},"approval_history":[],"checkpoint_count":0,"manifest_path":null,"phase18a_preview":{"phase_status":"pending","request_sha256":"abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789","receipt_status":"dry_run_verified","original_timeline":{"timeline_id":"tl-original-001","timeline_name":"原始时间线","timeline_index":1},"duplicate_timeline":{"timeline_id":"tl-duplicate-001","timeline_name":"剪辑副本-001","timeline_index":2},"track_creation_steps":[],"planned_placements":[],"request_actions":[],"post_append_picture_repair_required":true,"approval_policy":{"human_approval_required":true,"ephemeral_confirm_token_required_at_execution":true,"confirm_token_persisted":false,"timeline_versioning_required":true}}}"#.data(using: .utf8)!
        let oldSummary = try JSONDecoder().decode(RunSummary.self, from: oldJSON)
        let oldPreview = try XCTUnwrap(oldSummary.phase18aPreview)
        XCTAssertNil(oldPreview.evidenceContext)
        XCTAssertNil(oldPreview.verified)
    }

    private func makeLiveSummary(runID: String = "run-live-legal", executionContext: String, nextAction: String, live: Phase18ALiveStatus?) -> RunSummary {
        RunSummary(runID: runID, mode: "create", productionProfile: "story_montage", executionContext: executionContext, currentStage: "phase18a", nextAction: nextAction, truthStatus: executionContext == "production" ? "local_contract_pending" : "test_only_pending", gaps: [], stages: ["phase18a": StageSummary(status: "pending", evidenceContext: "pending_review", gaps: [], artifactKinds: [], artifactSummaries: [])], approvalHistory: [], checkpointCount: 0, manifestPath: nil, phase18aPreview: nil, phase18aLiveStatus: live)
    }

    private func makeHandoff(runID: String) -> Phase18ALiveHandoff {
        Phase18ALiveHandoff(schemaVersion: 1, kind: "phase18a_live_execution_handoff", runID: runID, manifestSHA256: String(repeating: "e", count: 64), executionContext: "production", useContext: "production", resolveMediaInventorySHA256: String(repeating: "1", count: 64), boundResolveEditPlanSHA256: String(repeating: "2", count: 64), resolveExecutionRequestSHA256: String(repeating: "3", count: 64), resolveExecutionReceiptSHA256: String(repeating: "4", count: 64), originalTimelineID: "tl-original-001", originalTimelineName: "原始时间线", duplicateTimelineID: "tl-duplicate-001", duplicateTimelineName: "剪辑副本-001", requestSteps: [Phase18ALiveRequestStep(sequence: 1, tool: "timeline", action: "set_current", targetTimelineID: "tl-duplicate-001", params: .object(["index": .number(2)]), expectedReadback: .object(["action": .string("get_current"), "timeline_id": .string("tl-duplicate-001"), "timeline_name": .string("剪辑副本-001")]), readbackRequired: true)], approvalPolicy: Phase18AApprovalPolicy(humanApprovalRequired: true, ephemeralConfirmTokenRequiredAtExecution: true, confirmTokenPersisted: false, timelineVersioningRequired: true), requiresExplicitHumanConfirmation: true, ephemeralConfirmTokenRequired: true, confirmTokenPersisted: false, liveExecutor: "davinci-resolve-pro")
    }

    private func collectKeys(_ value: Any) -> [String] {
        if let dict = value as? [String: Any] {
            return Array(dict.keys) + dict.values.flatMap { collectKeys($0) }
        }
        if let array = value as? [Any] { return array.flatMap { collectKeys($0) } }
        return []
    }

    func testCopiedHandoffPreservesExpectedReadback() throws {
        let json = #"{"schema_version":1,"kind":"phase18a_live_execution_handoff","run_id":"run-p21c-copy","manifest_sha256":"ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff","execution_context":"production","use_context":"production","resolve_media_inventory_sha256":"1111111111111111111111111111111111111111111111111111111111111111","bound_resolve_edit_plan_sha256":"2222222222222222222222222222222222222222222222222222222222222222","resolve_execution_request_sha256":"3333333333333333333333333333333333333333333333333333333333333333","resolve_execution_receipt_sha256":"4444444444444444444444444444444444444444444444444444444444444444","original_timeline_id":"tl-original-001","original_timeline_name":"原始时间线","duplicate_timeline_id":"tl-duplicate-001","duplicate_timeline_name":"剪辑副本-001","request_steps":[{"sequence":1,"tool":"timeline","action":"set_current","target_timeline_id":"tl-duplicate-001","params":{"index":2},"expected_readback":{"action":"get_current","timeline_id":"tl-duplicate-001","timeline_name":"剪辑副本-001"},"readback_required":true},{"sequence":2,"tool":"timeline","action":"get_track_count","target_timeline_id":"tl-duplicate-001","params":{"track_type":"video"},"expected_readback":{"action":"get_track_count","track_type":"video","count":2},"readback_required":true}],"approval_policy":{"human_approval_required":true,"ephemeral_confirm_token_required_at_execution":true,"confirm_token_persisted":false,"timeline_versioning_required":true},"requires_explicit_human_confirmation":true,"ephemeral_confirm_token_required":true,"confirm_token_persisted":false,"live_executor":"davinci-resolve-pro"}"#.data(using: .utf8)!
        let handoff = try JSONDecoder().decode(Phase18ALiveHandoff.self, from: json)
        let expectedCurrent = JSONValue.object(["action": .string("get_current"), "timeline_id": .string("tl-duplicate-001"), "timeline_name": .string("剪辑副本-001")])
        let expectedCount = JSONValue.object(["action": .string("get_track_count"), "track_type": .string("video"), "count": .number(2)])
        XCTAssertEqual(handoff.requestSteps[0].expectedReadback, expectedCurrent)
        XCTAssertEqual(handoff.requestSteps[1].expectedReadback, expectedCount)
        let copied = try XCTUnwrap(handoff.sortedJSONString)
        XCTAssertTrue(copied.contains(#""expected_readback""#))
        let recopied = try JSONDecoder().decode(Phase18ALiveHandoff.self, from: Data(copied.utf8))
        XCTAssertEqual(recopied.requestSteps, handoff.requestSteps)
        XCTAssertEqual(recopied.requestSteps[0].expectedReadback, expectedCurrent)
        XCTAssertEqual(recopied.requestSteps[1].expectedReadback, expectedCount)
    }

    func testInspectLiveHandoffClearingLogic() throws {
        let ready = Phase18ALiveStatus(executionContext: "production", receiptStatus: "dry_run_verified", phaseStatus: "pending", evidenceContext: "pending_review", verified: false, readyForControlledExecution: true, manifestSHA256: String(repeating: "e", count: 64), requestSHA256: String(repeating: "3", count: 64), liveState: "ready_for_controlled_execution", originalTimelineID: "tl-original-001", originalTimelineName: "原始时间线", duplicateTimelineID: "tl-duplicate-001", duplicateTimelineName: "剪辑副本-001", requiresExplicitHumanConfirmation: true, ephemeralConfirmTokenRequired: true, confirmTokenPersisted: false, liveExecutor: "davinci-resolve-pro")
        let executed = Phase18ALiveStatus(executionContext: "production", receiptStatus: "executed_verified", phaseStatus: "verified", evidenceContext: "production_readback", verified: true, readyForControlledExecution: false, manifestSHA256: nil, requestSHA256: nil, liveState: "executed_verified", originalTimelineID: nil, originalTimelineName: nil, duplicateTimelineID: nil, duplicateTimelineName: nil, requiresExplicitHumanConfirmation: nil, ephemeralConfirmTokenRequired: nil, confirmTokenPersisted: nil, liveExecutor: nil)
        let readySummary = makeLiveSummary(executionContext: "production", nextAction: "attach_phase18a_execution_artifacts", live: ready)
        let executedSummary = makeLiveSummary(executionContext: "production", nextAction: "attach_phase18a_execution_artifacts", live: executed)
        let handoff = makeHandoff(runID: readySummary.runID)
        XCTAssertTrue(AppModel.shouldRetainLiveHandoff(handoff, for: readySummary))
        XCTAssertFalse(AppModel.shouldRetainLiveHandoff(handoff, for: executedSummary), "executed transition must not retain a stale handoff")
        XCTAssertFalse(AppModel.shouldRetainLiveHandoff(nil, for: readySummary))
        let otherRun = makeLiveSummary(runID: "run-other", executionContext: "production", nextAction: "attach_phase18a_execution_artifacts", live: ready)
        XCTAssertFalse(AppModel.shouldRetainLiveHandoff(handoff, for: otherRun), "a handoff for another run must not be retained")
        let changedRequest = Phase18ALiveStatus(executionContext: "production", receiptStatus: "dry_run_verified", phaseStatus: "pending", evidenceContext: "pending_review", verified: false, readyForControlledExecution: true, manifestSHA256: String(repeating: "f", count: 64), requestSHA256: String(repeating: "9", count: 64), liveState: "ready_for_controlled_execution", originalTimelineID: "tl-original-001", originalTimelineName: "原始时间线", duplicateTimelineID: "tl-duplicate-001", duplicateTimelineName: "剪辑副本-001", requiresExplicitHumanConfirmation: true, ephemeralConfirmTokenRequired: true, confirmTokenPersisted: false, liveExecutor: "davinci-resolve-pro")
        let changedSummary = makeLiveSummary(executionContext: "production", nextAction: "attach_phase18a_execution_artifacts", live: changedRequest)
        XCTAssertFalse(AppModel.shouldRetainLiveHandoff(handoff, for: changedSummary), "changed manifest/request identity must clear a stale handoff")
    }

    func testPhase17ReviewWorkbenchFullTypedDecode() throws {
        let data = makePhase17ResponseData(candidates: [acceptedCandidateDict(), pendingCandidateDict(), rejectedCandidateDict(), gapCandidateDict()])
        let response = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: data)
        let workbench = response.reviewWorkbench
        XCTAssertEqual(workbench.bundleSHA256, sha("1"))
        XCTAssertEqual(workbench.batchID, "batch-p21d-001")
        XCTAssertEqual(workbench.batchSize, 4)
        XCTAssertFalse(workbench.isTailBatch)
        XCTAssertEqual(workbench.candidateReviewTargetSHA256, sha("2"))
        XCTAssertTrue(workbench.importReady)
        XCTAssertEqual(workbench.acceptedCount, 1)
        XCTAssertEqual(workbench.rejectedCount, 1)
        XCTAssertEqual(workbench.blockingGapCount, 1)
        XCTAssertEqual(workbench.deterministicEditPlanSHA256, sha("3"))
        XCTAssertEqual(workbench.phase17HandoffSHA256, sha("4"))
        XCTAssertEqual(workbench.candidates.map(\.candidateID), ["cand-accepted-001", "cand-pending-001", "cand-rejected-001", "cand-gap-001"])
        XCTAssertEqual(workbench.shortBundleSHA, String(sha("1").prefix(12)))
        XCTAssertEqual(workbench.shortPlanSHA, String(sha("3").prefix(12)))
        XCTAssertEqual(workbench.shortHandoffSHA, String(sha("4").prefix(12)))
        XCTAssertEqual(workbench.shortTargetSHA, String(sha("2").prefix(12)))

        let accepted = workbench.candidates[0]
        XCTAssertTrue(accepted.isAccepted)
        XCTAssertEqual(accepted.slotID, "s1")
        XCTAssertEqual(accepted.rank, 1)
        XCTAssertEqual(accepted.tier, "primary")
        XCTAssertEqual(accepted.relativePath, "media/person-walk.mp4")
        XCTAssertEqual(accepted.candidateSourceStart, 0.0)
        XCTAssertEqual(accepted.candidateSourceEnd, 2.5)
        XCTAssertEqual(accepted.acceptedSourceStart, 0.0)
        XCTAssertEqual(accepted.acceptedSourceEnd, 1.5)
        XCTAssertEqual(accepted.acceptedFrameIndices, [1])
        XCTAssertNil(accepted.reason)
        XCTAssertEqual(accepted.reviewer, "vision-agent-phase17")
        XCTAssertEqual(accepted.slotReasoning, "frames ground the selected source")
        XCTAssertEqual(accepted.transitionNotes, "cut after visible motion")
        let quality = try XCTUnwrap(accepted.quality)
        XCTAssertEqual(quality.status, "verified")
        XCTAssertTrue(quality.passed)
        XCTAssertEqual(quality.qualityArtifactSHA256, sha("q"))
        XCTAssertEqual(accepted.frameManifestSHA, sha("f"))
        XCTAssertEqual(accepted.frameOrigin, "resolve_rendered_repaired")
        XCTAssertEqual(accepted.useContext, "production_accepted")
        let binding = try XCTUnwrap(accepted.resolveBinding)
        XCTAssertEqual(binding.duplicateTimelineID, "phase17-duplicate")
        XCTAssertEqual(binding.timelineItemID, "phase17-item")
        XCTAssertEqual(binding.pictureRepairMarkerID, "phase17-repair")
        XCTAssertEqual(binding.pictureRepairReceiptSHA256, sha("r"))
        XCTAssertEqual(accepted.frames.count, 2)
        let frame1 = accepted.frames[0]
        XCTAssertEqual(frame1.index, 1)
        XCTAssertEqual(frame1.timeSeconds, 0.0)
        XCTAssertEqual(frame1.absolutePath, "/tmp/phase17-frame1.jpg")
        XCTAssertEqual(frame1.bytesSHA256, sha("a"))
        XCTAssertTrue(frame1.read)
        XCTAssertEqual(frame1.observation, "person in a wide opening")
        XCTAssertTrue(frame1.acceptedInResult)
        XCTAssertTrue(accepted.frames[1].read)
        XCTAssertFalse(accepted.frames[1].acceptedInResult)
        XCTAssertEqual(accepted.frames.map(\.acceptedInResult), [true, false])
        XCTAssertEqual(accepted.shots.count, 1)
        let shot = accepted.shots[0]
        XCTAssertEqual(shot.shotID, "shot-1")
        XCTAssertEqual(shot.frameIndices, [1, 2])
        XCTAssertEqual(shot.subject, "person")
        XCTAssertEqual(shot.action, "walking")
        XCTAssertEqual(shot.timing, "opening")
        XCTAssertEqual(shot.composition, "wide")
        XCTAssertEqual(shot.movement, "forward")
        XCTAssertEqual(shot.lighting, "daylight")
        XCTAssertEqual(shot.qualityControl, "stable")
        XCTAssertEqual(shot.editorialUse, "opening")

        let pending = workbench.candidates[1]
        XCTAssertEqual(pending.resultStatus, "pending")
        XCTAssertFalse(pending.isAccepted)
        XCTAssertFalse(pending.isRejectedOrGap)
        XCTAssertNil(pending.reason)
        XCTAssertNil(pending.reviewer)
        XCTAssertNil(pending.quality)
        XCTAssertNil(pending.resolveBinding)
        XCTAssertNil(pending.acceptedSourceStart)
        XCTAssertNil(pending.acceptedSourceEnd)
        XCTAssertNil(pending.acceptedFrameIndices)
        XCTAssertNil(pending.frameManifestSHA)
        XCTAssertTrue(pending.frames.isEmpty)
        XCTAssertTrue(pending.shots.isEmpty)
        XCTAssertTrue(response.summary.canImportPhase17Review)
    }

    func testPhase17ReviewRejectedAndBlockingGapDecode() throws {
        let data = makePhase17ResponseData(candidates: [rejectedCandidateDict(), gapCandidateDict()])
        let workbench = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: data).reviewWorkbench
        XCTAssertEqual(workbench.acceptedCount, 0)
        XCTAssertEqual(workbench.rejectedCount, 1)
        XCTAssertEqual(workbench.blockingGapCount, 1)
        let rejected = workbench.candidates[0]
        XCTAssertEqual(rejected.resultStatus, "rejected")
        XCTAssertTrue(rejected.isRejectedOrGap)
        XCTAssertEqual(rejected.reason, "subject mismatch with slot requirement")
        XCTAssertNil(rejected.reviewer)
        XCTAssertNil(rejected.quality)
        XCTAssertNil(rejected.resolveBinding)
        XCTAssertNil(rejected.acceptedFrameIndices)
        XCTAssertTrue(rejected.frames.isEmpty)
        XCTAssertTrue(rejected.shots.isEmpty)
        let gap = workbench.candidates[1]
        XCTAssertEqual(gap.resultStatus, "blocking_gap")
        XCTAssertTrue(gap.isRejectedOrGap)
        XCTAssertEqual(gap.reason, "required slot has no accepted candidate")
        XCTAssertNil(gap.frameManifestSHA)
        XCTAssertNil(gap.quality)
        XCTAssertTrue(gap.frames.isEmpty)
        XCTAssertTrue(gap.shots.isEmpty)
    }

    func testPhase17ReviewResponseOldPayloadCompatibility() throws {
        let json = #"{"review_workbench":{"bundle_sha256":"1234567890abcdef","batch_id":"batch-old","batch_size":1,"is_tail_batch":true,"candidate_review_target_sha256":"fedcba0987654321","import_ready":false,"accepted_count":0,"rejected_count":0,"blocking_gap_count":0,"deterministic_edit_plan_sha256":"abcdef1234567890","phase17_handoff_sha256":"0123456789abcdef","candidates":[{"candidate_id":"cand-old-001","slot_id":"s1","rank":1,"tier":"alternate","relative_path":"media/old.mp4","candidate_source_start":0.0,"candidate_source_end":1.0,"result_status":"pending","frames":[],"shots":[]}]},"summary":{"run_id":"run-old-p21d","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"candidate_review","next_action":"attach_phase17_strict_review","truth_status":"local_contract_pending","gaps":[],"stages":{"candidate_review":{"status":"pending","evidence_context":"none","gaps":[],"artifact_kinds":[],"artifact_summaries":[]}},"approval_history":[],"checkpoint_count":0,"manifest_path":null}}"#.data(using: .utf8)!
        let response = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: json)
        let candidate = response.reviewWorkbench.candidates[0]
        XCTAssertEqual(candidate.resultStatus, "pending")
        XCTAssertNil(candidate.reason)
        XCTAssertNil(candidate.reviewer)
        XCTAssertNil(candidate.slotReasoning)
        XCTAssertNil(candidate.transitionNotes)
        XCTAssertNil(candidate.acceptedSourceStart)
        XCTAssertNil(candidate.acceptedSourceEnd)
        XCTAssertNil(candidate.acceptedFrameIndices)
        XCTAssertNil(candidate.quality)
        XCTAssertNil(candidate.frameManifestSHA)
        XCTAssertNil(candidate.frameOrigin)
        XCTAssertNil(candidate.useContext)
        XCTAssertNil(candidate.resolveBinding)
        XCTAssertFalse(response.reviewWorkbench.importReady)
        XCTAssertEqual(response.summary.runID, "run-old-p21d")
        XCTAssertTrue(response.summary.canImportPhase17Review)
        XCTAssertNil(response.summary.phase18aPreview)
        XCTAssertNil(response.summary.phase18aLiveStatus)
        XCTAssertEqual(response.reviewWorkbench.displayBatches.count, 1)
        XCTAssertEqual(response.reviewWorkbench.displayBatches[0].batchID, "batch-old")
    }

    func testPhase17ReviewResponseMultiBatchDecode() throws {
        var first = pendingCandidateDict(); first["candidate_id"] = "cand-batch-1"
        var second = pendingCandidateDict(); second["candidate_id"] = "cand-batch-2"
        let workbench: [String: Any] = [
            "bundle_sha256": sha("1"), "batch_id": "multiple", "batch_size": 2,
            "is_tail_batch": false, "candidate_review_target_sha256": sha("2"),
            "import_ready": true, "accepted_count": 0, "rejected_count": 0,
            "blocking_gap_count": 0, "deterministic_edit_plan_sha256": sha("3"),
            "phase17_handoff_sha256": sha("4"), "candidates": [first, second],
            "batches": [
                ["batch_id": "batch-1", "batch_size": 1, "is_tail_batch": true, "candidate_review_target_sha256": sha("a"), "candidates": [first]],
                ["batch_id": "batch-2", "batch_size": 1, "is_tail_batch": true, "candidate_review_target_sha256": sha("b"), "candidates": [second]],
            ],
        ]
        let data = try JSONSerialization.data(withJSONObject: [
            "review_workbench": workbench,
            "summary": phase17SummaryDict(runID: "run-multi", nextAction: "attach_phase17_strict_review"),
        ])
        let decoded = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: data).reviewWorkbench
        XCTAssertEqual(decoded.displayBatches.map(\.batchID), ["batch-1", "batch-2"])
        XCTAssertEqual(decoded.displayBatches.flatMap(\.candidates).map(\.candidateID), ["cand-batch-1", "cand-batch-2"])
        XCTAssertTrue(decoded.displayBatches.allSatisfy { $0.batchSizeRule == .compliant })
    }

    func testCandidateReviewPlanTypedDecodeAndBlockingGap() throws {
        let data = try JSONSerialization.data(withJSONObject: [
            "candidate_review_plan": [
                "schema_version": 1, "total_candidates": 1, "batch_count": 1,
                "coverage": [
                    ["slot_id": "s1", "required": true, "candidate_count": 1, "status": "reviewable"],
                    ["slot_id": "s2", "required": true, "candidate_count": 0, "status": "blocking_gap"],
                ],
                "batches": [[
                    "batch_id": "batch-1", "batch_size": 1, "is_tail_batch": true,
                    "candidate_review_target_sha256": sha("c"),
                    "targets": [[
                        "candidate_id": "cand-1", "slot_id": "s1", "candidate_set_rank": 1,
                        "candidate_tier": "automatic_eligible", "relative_path": "media/a.mov",
                        "source_start_seconds": 1.0, "source_end_seconds": 2.0,
                    ]],
                ]],
            ],
            "summary": phase17SummaryDict(runID: "run-plan", nextAction: "attach_phase17_strict_review"),
        ])
        let response = try JSONDecoder().decode(CandidateReviewPlanResponse.self, from: data)
        XCTAssertEqual(response.candidateReviewPlan.batchCount, 1)
        XCTAssertEqual(response.candidateReviewPlan.batches[0].targets[0].relativePath, "media/a.mov")
        XCTAssertTrue(response.candidateReviewPlan.hasBlockingGaps)
        XCTAssertEqual(response.summary.runID, "run-plan")
    }

    func testPhase17PreviewLegalityAndEphemeralStateHelpers() throws {
        let data = makePhase17ResponseData(candidates: [acceptedCandidateDict()])
        let workbench = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: data).reviewWorkbench
        let legal = RunSummary(runID: "run-legal", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "candidate_review", nextAction: "attach_phase17_strict_review", truthStatus: "local_contract_pending", gaps: [], stages: [:], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        let moved = RunSummary(runID: "run-moved", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "candidate_review", nextAction: "await_approval:candidate_review", truthStatus: "local_contract_pending", gaps: [], stages: [:], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        XCTAssertTrue(legal.canImportPhase17Review)
        XCTAssertFalse(moved.canImportPhase17Review)
        XCTAssertTrue(AppModel.shouldRetainPhase17Preview(workbench, path: "/tmp/preview.json", for: legal))
        XCTAssertFalse(AppModel.shouldRetainPhase17Preview(workbench, path: "/tmp/preview.json", for: moved), "legal action disappearing must not retain the preview")
        XCTAssertFalse(AppModel.shouldRetainPhase17Preview(nil, path: "/tmp/preview.json", for: legal))
        XCTAssertFalse(AppModel.shouldRetainPhase17Preview(workbench, path: nil, for: legal))
        XCTAssertTrue(AppModel.shouldClearPhase17PreviewOnRunSwitch(previousRunID: "run-a", newRunID: "run-b"))
        XCTAssertFalse(AppModel.shouldClearPhase17PreviewOnRunSwitch(previousRunID: "run-a", newRunID: "run-a"))
        XCTAssertFalse(AppModel.shouldClearPhase17PreviewOnRunSwitch(previousRunID: nil, newRunID: "run-b"))
    }

    @MainActor
    func testPhase17PreviewEphemeralStateClearsWhenLegalityDisappears() throws {
        let model = AppModel()
        let workbench = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: makePhase17ResponseData(candidates: [acceptedCandidateDict()])).reviewWorkbench
        model.phase17ReviewWorkbench = workbench
        model.phase17ReviewPreviewPath = "/tmp/preview.json"
        model.candidateReviewPlan = CandidateReviewPlan(schemaVersion: 1, totalCandidates: 0, batchCount: 0, coverage: [], batches: [])
        let legal = RunSummary(runID: "run-legal", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "candidate_review", nextAction: "attach_phase17_strict_review", truthStatus: "local_contract_pending", gaps: [], stages: [:], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        model.updateSelectedRun(legal)
        XCTAssertNotNil(model.phase17ReviewWorkbench)
        XCTAssertNotNil(model.phase17ReviewPreviewPath)
        let moved = RunSummary(runID: "run-legal", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "candidate_review", nextAction: "await_approval:candidate_review", truthStatus: "local_contract_pending", gaps: [], stages: [:], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        model.updateSelectedRun(moved)
        XCTAssertNil(model.phase17ReviewWorkbench)
        XCTAssertNil(model.phase17ReviewPreviewPath)
        XCTAssertNil(model.candidateReviewPlan)
    }

    func testPhase17BatchRuleAllowsLegalShortTailBatch() throws {
        let tail3 = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: makePhase17ResponseData(candidates: [pendingCandidateDict(), pendingCandidateDict(), pendingCandidateDict()], isTailBatch: true)).reviewWorkbench
        XCTAssertEqual(tail3.batchSizeRule, .compliant)
        let tail1 = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: makePhase17ResponseData(candidates: [pendingCandidateDict()], isTailBatch: true)).reviewWorkbench
        XCTAssertEqual(tail1.batchSizeRule, .compliant)
        let tail15 = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: makePhase17ResponseData(candidates: Array(repeating: pendingCandidateDict(), count: 15), isTailBatch: true)).reviewWorkbench
        XCTAssertEqual(tail15.batchSizeRule, .compliant)
    }

    func testPhase17BatchRuleRejectsIllegalShortNonTailAndOversized() throws {
        let shortNonTail = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: makePhase17ResponseData(candidates: Array(repeating: pendingCandidateDict(), count: 3), isTailBatch: false)).reviewWorkbench
        XCTAssertEqual(shortNonTail.batchSizeRule, .tooSmall(3))
        let oversizedNonTail = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: makePhase17ResponseData(candidates: Array(repeating: pendingCandidateDict(), count: 16), isTailBatch: false)).reviewWorkbench
        XCTAssertEqual(oversizedNonTail.batchSizeRule, .tooLarge(16))
        let oversizedTail = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: makePhase17ResponseData(candidates: Array(repeating: pendingCandidateDict(), count: 20), isTailBatch: true)).reviewWorkbench
        XCTAssertEqual(oversizedTail.batchSizeRule, .tooLarge(20))
        let empty = try JSONDecoder().decode(Phase17ReviewWorkbenchResponse.self, from: makePhase17ResponseData(candidates: [], isTailBatch: false)).reviewWorkbench
        XCTAssertEqual(empty.batchSizeRule, .empty)
    }

    private func sha(_ letter: String) -> String { String(repeating: letter, count: 64) }

    private func phase17SummaryDict(runID: String, nextAction: String) -> [String: Any] {
        [
            "run_id": runID,
            "mode": "create",
            "production_profile": "story_montage",
            "execution_context": "production",
            "current_stage": "candidate_review",
            "next_action": nextAction,
            "truth_status": "local_contract_pending",
            "gaps": [],
            "stages": ["candidate_review": ["status": "pending", "evidence_context": "none", "gaps": [], "artifact_kinds": ["candidate_frame_manifest", "candidate_review_result"], "artifact_summaries": []]],
            "approval_history": [],
            "checkpoint_count": 0,
            "manifest_path": NSNull(),
        ]
    }

    private func acceptedCandidateDict() -> [String: Any] {
        [
            "candidate_id": "cand-accepted-001",
            "slot_id": "s1",
            "rank": 1,
            "tier": "primary",
            "relative_path": "media/person-walk.mp4",
            "candidate_source_start": 0.0,
            "candidate_source_end": 2.5,
            "accepted_source_start": 0.0,
            "accepted_source_end": 1.5,
            "accepted_frame_indices": [1],
            "result_status": "accepted",
            "reason": NSNull(),
            "reviewer": "vision-agent-phase17",
            "slot_reasoning": "frames ground the selected source",
            "transition_notes": "cut after visible motion",
            "quality": ["status": "verified", "passed": true, "quality_artifact_sha256": sha("q")],
            "frame_manifest_sha": sha("f"),
            "frame_origin": "resolve_rendered_repaired",
            "use_context": "production_accepted",
            "resolve_binding": ["duplicate_timeline_id": "phase17-duplicate", "timeline_item_id": "phase17-item", "picture_repair_marker_id": "phase17-repair", "picture_repair_receipt_sha256": sha("r")],
            "frames": [
                ["index": 1, "time_seconds": 0.0, "absolute_path": "/tmp/phase17-frame1.jpg", "bytes_sha256": sha("a"), "read": true, "observation": "person in a wide opening", "accepted_in_result": true],
                ["index": 2, "time_seconds": 0.25, "absolute_path": "/tmp/phase17-frame2.jpg", "bytes_sha256": sha("b"), "read": true, "observation": "person continues walking", "accepted_in_result": false],
            ],
            "shots": [
                ["shot_id": "shot-1", "frame_indices": [1, 2], "subject": "person", "action": "walking", "timing": "opening", "composition": "wide", "movement": "forward", "lighting": "daylight", "quality_control": "stable", "editorial_use": "opening"],
            ],
        ]
    }

    private func pendingCandidateDict() -> [String: Any] {
        [
            "candidate_id": "cand-pending-001",
            "slot_id": "s2",
            "rank": 2,
            "tier": "alternate",
            "relative_path": "media/alt-b.mp4",
            "candidate_source_start": 0.0,
            "candidate_source_end": 2.0,
            "accepted_source_start": NSNull(),
            "accepted_source_end": NSNull(),
            "accepted_frame_indices": NSNull(),
            "result_status": "pending",
            "reason": NSNull(),
            "reviewer": NSNull(),
            "slot_reasoning": NSNull(),
            "transition_notes": NSNull(),
            "quality": NSNull(),
            "frame_manifest_sha": NSNull(),
            "frame_origin": NSNull(),
            "use_context": NSNull(),
            "resolve_binding": NSNull(),
            "frames": [],
            "shots": [],
        ]
    }

    private func rejectedCandidateDict() -> [String: Any] {
        var dict = pendingCandidateDict()
        dict["candidate_id"] = "cand-rejected-001"
        dict["slot_id"] = "s3"
        dict["rank"] = 3
        dict["result_status"] = "rejected"
        dict["reason"] = "subject mismatch with slot requirement"
        return dict
    }

    private func gapCandidateDict() -> [String: Any] {
        var dict = pendingCandidateDict()
        dict["candidate_id"] = "cand-gap-001"
        dict["slot_id"] = "s4"
        dict["rank"] = 4
        dict["result_status"] = "blocking_gap"
        dict["reason"] = "required slot has no accepted candidate"
        return dict
    }

    private func makePhase17ResponseData(candidates: [[String: Any]], isTailBatch: Bool = false) -> Data {
        let payload: [String: Any] = [
            "review_workbench": [
                "bundle_sha256": sha("1"),
                "batch_id": "batch-p21d-001",
                "batch_size": candidates.count,
                "is_tail_batch": isTailBatch,
                "candidate_review_target_sha256": sha("2"),
                "import_ready": true,
                "accepted_count": candidates.filter { ($0["result_status"] as? String) == "accepted" }.count,
                "rejected_count": candidates.filter { ($0["result_status"] as? String) == "rejected" }.count,
                "blocking_gap_count": candidates.filter { ($0["result_status"] as? String) == "blocking_gap" }.count,
                "deterministic_edit_plan_sha256": sha("3"),
                "phase17_handoff_sha256": sha("4"),
                "candidates": candidates,
            ],
            "summary": phase17SummaryDict(runID: "run-p21d-decode", nextAction: "attach_phase17_strict_review"),
        ]
        return try! JSONSerialization.data(withJSONObject: payload)
    }
    // MARK: - Phase 21E: Phase 18B1 / 18B2 / delivery bundle previews

    func testPhase21ERunSummaryBoundaryGates() {
        let b1 = makePhase21ESummary(nextAction: "attach_phase18b1_artifacts")
        XCTAssertTrue(b1.canImportPhase18B1)
        XCTAssertFalse(b1.canImportPhase18B2)
        XCTAssertFalse(b1.canImportDelivery)
        let b2 = makePhase21ESummary(nextAction: "await_live_grade_or_visual_qc")
        XCTAssertTrue(b2.canImportPhase18B2)
        XCTAssertFalse(b2.canImportPhase18B1)
        let delivery = makePhase21ESummary(nextAction: "attach_delivery_dry_run_artifacts")
        XCTAssertTrue(delivery.canImportDelivery)
        XCTAssertFalse(delivery.canImportPhase18B2)
        let intake = makePhase21ESummary(nextAction: "await_approval:intake")
        XCTAssertFalse(intake.canImportPhase18B1)
        XCTAssertFalse(intake.canPreviewPhase21EBundle)
    }

    func testPhase21EGatesAllowPendingLiveUpgradeButRejectCompletedOrInitialDeliveryOverwrite() {
        let missingStage = RunSummary(runID: "run-missing-stage", mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "phase18b", nextAction: "attach_phase18b1_artifacts", truthStatus: "local_contract_pending", gaps: [], stages: [:], approvalHistory: [], checkpointCount: 0, manifestPath: nil)
        XCTAssertFalse(missingStage.canImportPhase18B1, "缺失目标 stage 时即使 nextAction 精确匹配也必须拒绝")
        XCTAssertFalse(missingStage.canPreviewPhase21EBundle)

        let attachedB1 = makePhase21ESummary(nextAction: "attach_phase18b1_artifacts", stageArtifactCount: 1)
        XCTAssertTrue(attachedB1.canImportPhase18B1, "pending B1 契约必须允许实时 Resolve 回读升级")
        XCTAssertTrue(attachedB1.canStartPhase18B1Live)
        XCTAssertFalse(attachedB1.canImportPhase18B2)
        XCTAssertFalse(attachedB1.canImportDelivery)
        XCTAssertTrue(attachedB1.canPreviewPhase21EBundle)

        let attachedB2 = makePhase21ESummary(nextAction: "await_live_grade_or_visual_qc", stageArtifactCount: 1)
        XCTAssertTrue(attachedB2.canImportPhase18B2, "pending B2 契约必须允许实时调色和视觉 QC 升级")
        XCTAssertTrue(attachedB2.canStartPhase18B2Live)
        XCTAssertFalse(attachedB2.canImportPhase18B1)

        let attachedDelivery = makePhase21ESummary(nextAction: "attach_delivery_dry_run_artifacts", stageArtifactCount: 1)
        XCTAssertFalse(attachedDelivery.canImportDelivery, "已附加 artifacts 的 delivery stage + 相同 nextAction 必须拒绝")
        XCTAssertFalse(attachedDelivery.canPreparePhase18BDelivery)
        XCTAssertFalse(attachedDelivery.canImportPhase18B2)

        let verifiedB1 = makePhase21ESummary(nextAction: "attach_phase18b1_artifacts", stageArtifactCount: 1, stageStatus: "verified")
        XCTAssertFalse(verifiedB1.canImportPhase18B1)
        let verifiedB2 = makePhase21ESummary(nextAction: "await_live_grade_or_visual_qc", stageArtifactCount: 1, stageStatus: "verified")
        XCTAssertFalse(verifiedB2.canImportPhase18B2)

        let deliveryReadback = makePhase21ESummary(nextAction: "await_delivery_readback", stageArtifactCount: 3)
        XCTAssertTrue(deliveryReadback.canImportDelivery, "延迟交付契约必须允许 verified live receipt 升级")
        let verifiedDelivery = makePhase21ESummary(nextAction: "await_delivery_readback", stageArtifactCount: 3, stageStatus: "verified")
        XCTAssertFalse(verifiedDelivery.canImportDelivery)
    }

    func testB1AudioEvidenceNullLanguageDecodes() throws {
        var workbench = b1WorkbenchDict(importReady: false, caption: false, finishing: false, approval: false, sidecar: false)
        var evidence = workbench["evidence"] as! [String: Any]
        evidence["language"] = NSNull()
        workbench["evidence"] = evidence
        let data = envelopeData(workbench: workbench, summary: phase21ESummaryDict(runID: "run-null-language", nextAction: "attach_phase18b1_artifacts"))
        let workbenchDecoded = try JSONDecoder().decode(Phase18B1Workbench.self, from: data)
        XCTAssertNil(workbenchDecoded.evidence.language, "schema 允许 language 为 null，必须解码为 nil")

        evidence.removeValue(forKey: "language")
        workbench["evidence"] = evidence
        let missingData = envelopeData(workbench: workbench, summary: phase21ESummaryDict(runID: "run-missing-language", nextAction: "attach_phase18b1_artifacts"))
        let missingDecoded = try JSONDecoder().decode(Phase18B1Workbench.self, from: missingData)
        XCTAssertNil(missingDecoded.evidence.language, "缺失 language 键也必须安全解码为 nil")
    }

    func testPhase18B1WorkbenchFullTypedDecode() throws {
        let data = envelopeData(workbench: b1WorkbenchDict(importReady: true, caption: true, finishing: true, approval: true, sidecar: true), summary: phase21ESummaryDict(runID: "run-p21e-b1", nextAction: "attach_phase18b1_artifacts"))
        let workbench = try JSONDecoder().decode(Phase18B1Workbench.self, from: data)
        XCTAssertEqual(workbench.summary.runID, "run-p21e-b1")
        XCTAssertEqual(workbench.kind, "phase18b1_bundle")
        XCTAssertEqual(workbench.bundleSHA256, sha("1"))
        XCTAssertTrue(workbench.importReady)
        XCTAssertEqual(workbench.resultingStageStatus, "verified")
        XCTAssertEqual(workbench.receiptStatus, "applied_verified")
        XCTAssertEqual(workbench.executionMode, "apply")
        XCTAssertEqual(workbench.resultingManifestSHA256, sha("2"))
        XCTAssertEqual(workbench.shortBundleSHA, String(sha("1").prefix(12)))

        let evidence = workbench.evidence
        XCTAssertFalse(evidence.heardAudio)
        XCTAssertEqual(evidence.reviewStatus, "reviewed")
        XCTAssertEqual(evidence.audioEvidenceManifestSHA256, sha("3"))
        XCTAssertEqual(evidence.origin, "local_transcript_review")
        XCTAssertEqual(evidence.language, "en")
        XCTAssertEqual(evidence.timeline.fps.numerator, 30000)
        XCTAssertEqual(evidence.timeline.fps.denominator, 1001)
        XCTAssertEqual(evidence.timeline.startFrame, 0)
        XCTAssertEqual(evidence.timeline.endFrame, 300)
        XCTAssertEqual(evidence.cueCount, 2)

        let caption = try XCTUnwrap(workbench.caption)
        XCTAssertEqual(caption.captionPlanSHA256, sha("8"))
        XCTAssertEqual(caption.format, "srt")
        XCTAssertEqual(caption.style.name, "default")
        XCTAssertEqual(caption.style.fontFamily, "Arial")
        XCTAssertEqual(caption.style.fontSize, 48.0)
        XCTAssertEqual(caption.safeArea.left, 0.1)
        XCTAssertEqual(caption.lineBreakPolicy.mode, "preserve")
        XCTAssertEqual(caption.lineBreakPolicy.maxLines, 2)
        XCTAssertEqual(caption.lineBreakPolicy.maxCharsPerLine, 42)
        XCTAssertEqual(caption.cues.map(\.cueID), ["c1", "c2"])
        XCTAssertEqual(caption.cues[0].order, 1)
        XCTAssertEqual(caption.cues[0].start, 0)
        XCTAssertEqual(caption.cues[0].end, 100)
        XCTAssertEqual(caption.cues[0].text, "Hello world")
        XCTAssertEqual(caption.cues[0].textSHA, sha("a"))

        let finishing = try XCTUnwrap(workbench.finishing)
        XCTAssertEqual(finishing.audioFinishingPlanSHA256, sha("9"))
        XCTAssertEqual(finishing.status, "ready_for_approval")
        XCTAssertEqual(finishing.profile, "talking_head")
        let target = try XCTUnwrap(finishing.targets.first)
        XCTAssertEqual(target.trackType, "audio")
        XCTAssertEqual(target.trackIndex, 1)
        XCTAssertEqual(target.timelineItemID, "audio-item")
        let operation = try XCTUnwrap(finishing.operations.first)
        XCTAssertEqual(operation.timelineItemID, "audio-item")
        XCTAssertEqual(operation.properties, .object(["Volume": .number(-3)]))
        let measurement = try XCTUnwrap(finishing.measurement)
        XCTAssertEqual(measurement.measurementSHA256, sha("m"))
        XCTAssertEqual(measurement.rawReportSHA256, sha("r"))
        XCTAssertEqual(measurement.loudness, .object(["value": .number(-23.0), "unit": .string("LKFS")]))
        XCTAssertEqual(finishing.loudnessTarget, measurement.loudness)

        let approval = try XCTUnwrap(workbench.approval)
        XCTAssertEqual(approval.approvalBundleSHA256, sha("A"))
        XCTAssertEqual(approval.subjectKind, "audio_finishing_plan")
        XCTAssertEqual(approval.subjectSHA256, sha("9"))

        XCTAssertEqual(workbench.request.audioCaptionExecutionRequestSHA256, sha("4"))
        XCTAssertEqual(workbench.request.steps.map(\.action), ["set_current", "safe_set_audio_properties"])
        XCTAssertFalse(workbench.request.steps[0].readbackRequired)
        XCTAssertTrue(workbench.request.steps[1].readbackRequired)
        XCTAssertEqual(workbench.request.customCaptionDelivery, "sidecar_only")
        XCTAssertFalse(workbench.request.externalActions.cloud)
        XCTAssertFalse(workbench.request.externalActions.tts)
        XCTAssertFalse(workbench.request.externalActions.musicGeneration)

        let receipt = workbench.receipt
        XCTAssertEqual(receipt.audioCaptionExecutionReceiptSHA256, sha("5"))
        XCTAssertEqual(receipt.evidenceOrigin, "davinci_resolve_pro_live")
        XCTAssertTrue(receipt.sidecarPresent)
        let sidecar = try XCTUnwrap(receipt.sidecar)
        XCTAssertEqual(sidecar.path, "/tmp/b1-captions.srt")
        XCTAssertEqual(sidecar.format, "srt")
        XCTAssertEqual(sidecar.size, 88)
        XCTAssertEqual(sidecar.cueCount, 2)
        XCTAssertEqual(sidecar.resolveInsertion, "not_supported_by_public_api")
        XCTAssertEqual(sidecar.sidecarReceiptSHA256, sha("7"))
        XCTAssertNil(receipt.failureReason)
        XCTAssertNil(receipt.failedStep)
        XCTAssertNil(receipt.failedAction)
        XCTAssertTrue(workbench.receiptVerifiedFromLiveResolve, "applied_verified + live origin 必须判定为 live verified")
        XCTAssertFalse(workbench.receiptVerifiedOriginMismatch)
    }

    func testPhase18B2WorkbenchFullTypedDecode() throws {
        let data = envelopeData(workbench: b2WorkbenchDict(importReady: false, strictReview: true, drxValidation: true, image: true), summary: phase21ESummaryDict(runID: "run-p21e-b2", nextAction: "await_live_grade_or_visual_qc"))
        let workbench = try JSONDecoder().decode(Phase18B2Workbench.self, from: data)
        XCTAssertEqual(workbench.summary.runID, "run-p21e-b2")
        XCTAssertEqual(workbench.kind, "phase18b2_workbench.v1")
        XCTAssertEqual(workbench.bundleSHA256, sha("1"))
        XCTAssertFalse(workbench.importReady)
        XCTAssertEqual(workbench.resultingStageStatus, "pending")

        let style = workbench.style
        XCTAssertEqual(style.artifactVersion, "phase18b2.style_card.v2")
        XCTAssertEqual(style.styleName, "restrained winter")
        XCTAssertEqual(style.referenceSource.kind, "words")
        XCTAssertEqual(style.referenceSource.words, "cool quiet winter; preserve faces and snow")
        let image = try XCTUnwrap(style.referenceSource.image)
        XCTAssertEqual(image.path, "/tmp/ref.png")
        XCTAssertEqual(image.size, 42)
        XCTAssertFalse(style.referenceIsLUT)
        XCTAssertEqual(style.interpretation.mode, "restrained")
        XCTAssertTrue(style.interpretation.choicesRecorded)
        XCTAssertEqual(style.blackPoint, "retain detail")
        XCTAssertEqual(style.saturation, "restrained")
        XCTAssertEqual(style.styleCardSHA256, sha("2"))

        let grade = workbench.grade
        XCTAssertEqual(grade.artifactVersion, "phase18b2.hdr_grade_plan.v2")
        XCTAssertEqual(grade.status, "plan")
        XCTAssertEqual(grade.drx.path, "/tmp/p21e.drx")
        XCTAssertEqual(grade.drx.nodeCount, 3)
        XCTAssertEqual(grade.drx.nodeRoles, ["technical_balance", "creative_palette", "hdr_highlight"])
        XCTAssertTrue(grade.drxValidationPresent)
        XCTAssertEqual(grade.drxValidation?.tool, "davinci-resolve-advanced")
        XCTAssertEqual(grade.drxValidation?.validationArtifactSHA256, sha("v"))
        let target = try XCTUnwrap(grade.targets.first)
        XCTAssertEqual(target.timelineItemID, "clip-a")
        XCTAssertEqual(target.mediaPoolItemID, "media-a")
        XCTAssertEqual(target.trackType, "video")
        XCTAssertEqual(grade.technicalBalanceSteps, ["exposure_balance"])
        XCTAssertEqual(grade.creativeSteps, ["restrained_palette"])
        XCTAssertEqual(grade.dolbyVision, .object(["allowed": .bool(false), "reason": .string("requires post-grade execution/readback and strict visual QC")]))
        XCTAssertEqual(grade.hdrGradePlanSHA256, sha("3"))

        XCTAssertEqual(workbench.request.mode, "dry_run")
        XCTAssertEqual(workbench.request.gradeExecutionRequestSHA256, sha("4"))
        XCTAssertEqual(workbench.request.steps.map(\.action), ["grade_boundary_report", "safe_apply_drx"])

        let receipt = workbench.gradeReceipt
        XCTAssertEqual(receipt.status, "dry_run_verified")
        XCTAssertEqual(receipt.responseCount, 2)
        XCTAssertEqual(receipt.evidenceOrigin, "local_contract_validation")
        XCTAssertFalse(receipt.verifiedFromLiveResolve, "dry_run 状态不得判定为 live verified")
        XCTAssertFalse(receipt.verifiedOriginMismatch, "dry_run 不是 verified 状态，不构成 mismatch 警告")
        XCTAssertNil(receipt.failure.failureReason)
        XCTAssertNil(receipt.failure.failedStepSequence)
        XCTAssertNil(receipt.failure.failedAction)
        XCTAssertNil(receipt.renderReceiptSHA256)
        XCTAssertEqual(receipt.gradeExecutionReceiptSHA256, sha("5"))

        let qc = workbench.qc
        XCTAssertEqual(qc.status, "pending_visual_review")
        XCTAssertEqual(qc.frames.map(\.phase), ["before", "after"])
        let before = qc.frames[0]
        XCTAssertEqual(before.frameID, "clip-a-before")
        XCTAssertEqual(before.timeSeconds, 1.0)
        XCTAssertEqual(before.timelineItemID, "clip-a")
        XCTAssertEqual(before.cameraGroup, "camera-a")
        XCTAssertEqual(before.lightingGroup, "day")
        XCTAssertEqual(before.description, "before frame shows snow detail")
        XCTAssertTrue(qc.strictReviewPresent)
        let strict = try XCTUnwrap(qc.strictReview)
        XCTAssertEqual(strict.origin, "resolve_rendered_post_grade")
        XCTAssertEqual(strict.reviewer, "human-reviewer-01")
        XCTAssertEqual(strict.commitReceiptStatus, "verified")
        XCTAssertEqual(strict.qualityReceiptStatus, "verified")
        XCTAssertEqual(strict.observations.map(\.frameID), ["clip-a-before", "clip-a-after"])
        XCTAssertEqual(strict.randomSpotCheck, true)
        XCTAssertEqual(strict.strictReviewSHA256, sha("s"))
        XCTAssertEqual(qc.visualQCReceiptSHA256, sha("8"))

        XCTAssertEqual(workbench.shas.styleCardSHA256, sha("2"))
        XCTAssertEqual(workbench.shas.gradeExecutionRequestSHA256, sha("4"))
        XCTAssertEqual(workbench.shas.manifestSHA256, sha("9"))
    }

    func testDeliveryWorkbenchFullTypedDecode() throws {
        let data = envelopeData(workbench: deliveryWorkbenchDict(importReady: true, approval: true), summary: phase21ESummaryDict(runID: "run-p21e-delivery", nextAction: "attach_delivery_dry_run_artifacts"))
        let workbench = try JSONDecoder().decode(DeliveryWorkbench.self, from: data)
        XCTAssertEqual(workbench.summary.runID, "run-p21e-delivery")
        XCTAssertEqual(workbench.kind, "phase18b2_delivery_bundle")
        XCTAssertEqual(workbench.bundleSHA256, sha("1"))
        XCTAssertTrue(workbench.importReady)
        XCTAssertEqual(workbench.resultingStageStatus, "dry_run")
        XCTAssertEqual(workbench.resultingManifestSHA256, sha("2"))
        XCTAssertTrue(workbench.isDryRun)
        XCTAssertFalse(workbench.isPending)
        XCTAssertTrue(workbench.isDeferredAtReadback)

        let profile = workbench.profile
        XCTAssertEqual(profile.deliveryProfileSHA256, sha("3"))
        XCTAssertEqual(profile.status, "approved")
        XCTAssertEqual(profile.outputRoot, "/tmp/delivery")
        XCTAssertEqual(profile.container, "mov")
        XCTAssertEqual(profile.codec, "ProRes422HQ")
        XCTAssertEqual(profile.resolution.width, 3840)
        XCTAssertEqual(profile.resolution.height, 2160)
        XCTAssertEqual(profile.fps.numerator, 24)
        XCTAssertEqual(profile.fps.denominator, 1)
        XCTAssertEqual(profile.colorSpace, "Rec.2020 PQ")
        XCTAssertEqual(profile.hdrMetadata, .object(["transfer": .string("PQ"), "mastering": .string("local")]))
        let variant = try XCTUnwrap(profile.variants.first)
        XCTAssertEqual(variant.variantID, "hero")
        XCTAssertEqual(variant.filename, "hero-pq-v1.mov")
        XCTAssertEqual(variant.language, "original")

        let approval = try XCTUnwrap(workbench.approval)
        XCTAssertTrue(approval.present)
        XCTAssertEqual(approval.approvalBundleSHA256, sha("A"))
        XCTAssertEqual(approval.subjectKind, "delivery_profile")
        XCTAssertEqual(approval.subjectSHA256, sha("B"))

        XCTAssertFalse(workbench.dependencies.audioEvidenceManifest.present)
        XCTAssertNil(workbench.dependencies.audioEvidenceManifest.artifactSHA256)
        XCTAssertFalse(workbench.dependencies.captionPlan.present)

        XCTAssertEqual(workbench.request.deliveryExecutionRequestSHA256, sha("4"))
        XCTAssertEqual(workbench.request.mode, "dry_run")
        XCTAssertEqual(workbench.request.steps.map(\.action), ["export_render_boundary_report", "validate_render_settings"])
        XCTAssertFalse(workbench.request.containsRenderStart)

        let receipt = workbench.receipt
        XCTAssertEqual(receipt.deliveryExecutionReceiptSHA256, sha("5"))
        XCTAssertEqual(receipt.status, "dry_run")
        XCTAssertEqual(receipt.mode, "dry_run")
        XCTAssertEqual(receipt.responseCount, 2)
        XCTAssertNil(receipt.evidenceOrigin)
        XCTAssertTrue(receipt.outputFiles.isEmpty)
        XCTAssertNil(receipt.failureReason)
        XCTAssertNil(receipt.failedStepSequence)
        XCTAssertNil(receipt.failedAction)

        XCTAssertEqual(workbench.keyShas.deliveryProfileSHA256, sha("3"))
        XCTAssertEqual(workbench.keyShas.gradeExecutionReceiptSHA256, sha("9"))
        XCTAssertEqual(workbench.keyShas.visualQCReceiptSHA256, sha("0"))
    }

    func testDeliveryVerifiedLiveWorkbenchAndCompletionDecode() throws {
        var workbench = deliveryWorkbenchDict(importReady: true, approval: true)
        workbench["resulting_stage_status"] = "verified"
        var request = workbench["request"] as! [String: Any]
        request["mode"] = "apply"
        request["steps"] = [
            ["sequence": 1, "tool": "render", "action": "safe_execute_delivery"],
            ["sequence": 2, "tool": "davinci_resolve_advanced", "action": "deliverable_qc"],
        ]
        request["contains_render_start"] = true
        workbench["request"] = request
        var receipt = workbench["receipt"] as! [String: Any]
        receipt["status"] = "verified"
        receipt["mode"] = "apply"
        receipt["evidence_origin"] = "davinci_resolve_live"
        receipt["output_files"] = [["path": "/tmp/delivery/hero-pq-v1.mov", "size": 1_024, "mtime_ns": 99]]
        workbench["receipt"] = receipt

        let summary = phase21ESummaryDict(runID: "run-live-delivery", nextAction: "await_delivery_readback")
        var payload: [String: Any] = [
            "status": "verified",
            "bundle_path": "/tmp/run-live-delivery/delivery_bundle.json",
            "output_files": [["variant_id": "hero", "path": "/tmp/delivery/hero-pq-v1.mov"]],
            "workbench": workbench,
            "summary": summary,
        ]
        let data = try JSONSerialization.data(withJSONObject: payload)
        let completion = try JSONDecoder().decode(Phase18BDeliveryLiveCompletionResponse.self, from: data)
        XCTAssertEqual(completion.status, "verified")
        XCTAssertEqual(completion.bundlePath, "/tmp/run-live-delivery/delivery_bundle.json")
        XCTAssertEqual(completion.outputFiles.count, 1)
        XCTAssertTrue(completion.preview.isVerifiedFromLiveResolve)
        XCTAssertFalse(completion.preview.verifiedOriginMismatch)
        XCTAssertEqual(completion.preview.receipt.outputFiles.first?.size, 1_024)

        receipt["evidence_origin"] = "local_contract_validation"
        workbench["receipt"] = receipt
        payload["workbench"] = workbench
        let mismatchData = try JSONSerialization.data(withJSONObject: payload)
        let mismatch = try JSONDecoder().decode(Phase18BDeliveryLiveCompletionResponse.self, from: mismatchData)
        XCTAssertFalse(mismatch.preview.isVerifiedFromLiveResolve)
        XCTAssertTrue(mismatch.preview.verifiedOriginMismatch)
    }

    func testB1ReviewedNoChangeIsLiveVerified() throws {
        var b1 = b1WorkbenchDict(importReady: true, caption: false, finishing: false, approval: false, sidecar: false)
        b1["receipt_status"] = "reviewed_no_change_verified"
        b1["execution_mode"] = "review"
        var receipt = b1["receipt"] as! [String: Any]
        receipt["status"] = "reviewed_no_change_verified"
        receipt["evidence_origin"] = "davinci_resolve_pro_live"
        b1["receipt"] = receipt
        let data = envelopeData(workbench: b1, summary: phase21ESummaryDict(runID: "run-b1-review", nextAction: "attach_phase18b1_artifacts"))
        let decoded = try JSONDecoder().decode(Phase18B1Workbench.self, from: data)
        XCTAssertTrue(decoded.receiptVerifiedFromLiveResolve)
        XCTAssertFalse(decoded.receiptVerifiedOriginMismatch)
    }

    func testPhase21EOldPayloadsDecodeWithOptionalSectionsAbsent() throws {
        var b1 = b1WorkbenchDict(importReady: false, caption: false, finishing: false, approval: false, sidecar: false)
        var receipt = b1["receipt"] as! [String: Any]
        receipt["sidecar_present"] = false
        receipt["failure_reason"] = "failed at step 3"
        receipt["failed_step"] = 3
        b1["receipt"] = receipt
        let b1Data = envelopeData(workbench: b1, summary: phase21ESummaryDict(runID: "run-old-b1", nextAction: "attach_phase18b1_artifacts"))
        let b1Workbench = try JSONDecoder().decode(Phase18B1Workbench.self, from: b1Data)
        XCTAssertNil(b1Workbench.caption)
        XCTAssertNil(b1Workbench.finishing)
        XCTAssertNil(b1Workbench.approval)
        XCTAssertNil(b1Workbench.receipt.sidecar)
        XCTAssertEqual(b1Workbench.receipt.failureReason, "failed at step 3")
        XCTAssertEqual(b1Workbench.receipt.failedStep, 3)

        var b2 = b2WorkbenchDict(importReady: false, strictReview: false, drxValidation: false, image: false)
        var b2Grade = b2["grade"] as! [String: Any]
        b2Grade.removeValue(forKey: "drx_validation")
        b2["grade"] = b2Grade
        var b2QC = b2["qc"] as! [String: Any]
        b2QC.removeValue(forKey: "strict_review")
        b2["qc"] = b2QC
        let b2Data = envelopeData(workbench: b2, summary: phase21ESummaryDict(runID: "run-old-b2", nextAction: "await_live_grade_or_visual_qc"))
        let b2Workbench = try JSONDecoder().decode(Phase18B2Workbench.self, from: b2Data)
        XCTAssertNil(b2Workbench.grade.drxValidation)
        XCTAssertFalse(b2Workbench.grade.drxValidationPresent)
        XCTAssertNil(b2Workbench.qc.strictReview)
        XCTAssertFalse(b2Workbench.qc.strictReviewPresent)
        XCTAssertNil(b2Workbench.style.referenceSource.image)

        var delivery = deliveryWorkbenchDict(importReady: false, approval: false)
        delivery.removeValue(forKey: "approval")
        let deliveryData = envelopeData(workbench: delivery, summary: phase21ESummaryDict(runID: "run-old-delivery", nextAction: "attach_delivery_dry_run_artifacts"))
        let deliveryWorkbench = try JSONDecoder().decode(DeliveryWorkbench.self, from: deliveryData)
        XCTAssertNil(deliveryWorkbench.approval)
        XCTAssertTrue(deliveryWorkbench.isPending)
        XCTAssertTrue(deliveryWorkbench.isDeferredAtReadback)
    }

    func testB1VerifiedStatusWithLocalOriginWarnsMismatch() throws {
        var b1 = b1WorkbenchDict(importReady: true, caption: false, finishing: false, approval: false, sidecar: false)
        var receipt = b1["receipt"] as! [String: Any]
        receipt["evidence_origin"] = "local_contract_validation"
        b1["receipt"] = receipt
        let data = envelopeData(workbench: b1, summary: phase21ESummaryDict(runID: "run-b1-local-origin", nextAction: "attach_phase18b1_artifacts"))
        let workbench = try JSONDecoder().decode(Phase18B1Workbench.self, from: data)
        XCTAssertEqual(workbench.receiptStatus, "applied_verified")
        XCTAssertEqual(workbench.receipt.evidenceOrigin, "local_contract_validation")
        XCTAssertFalse(workbench.receiptVerifiedFromLiveResolve, "本地契约来源不得判定为 live verified")
        XCTAssertTrue(workbench.receiptVerifiedOriginMismatch, "applied_verified 但 origin 非 live 必须触发红色警告")
    }

    func testB2VerifiedStatusWithLocalOriginWarnsMismatch() throws {
        var b2 = b2WorkbenchDict(importReady: true, strictReview: false, drxValidation: false, image: false)
        var gradeReceipt = b2["grade_receipt"] as! [String: Any]
        gradeReceipt["evidence_origin"] = "local_contract_validation"
        b2["grade_receipt"] = gradeReceipt
        let data = envelopeData(workbench: b2, summary: phase21ESummaryDict(runID: "run-b2-local-origin", nextAction: "await_live_grade_or_visual_qc"))
        let workbench = try JSONDecoder().decode(Phase18B2Workbench.self, from: data)
        XCTAssertEqual(workbench.gradeReceipt.status, "executed_verified")
        XCTAssertEqual(workbench.gradeReceipt.evidenceOrigin, "local_contract_validation")
        XCTAssertFalse(workbench.gradeReceipt.verifiedFromLiveResolve, "本地契约来源不得判定为 live verified")
        XCTAssertTrue(workbench.gradeReceipt.verifiedOriginMismatch, "executed_verified 但 origin 非 live 必须触发红色警告")
    }

    func testB2VerifiedStatusWithLiveOriginIsGreen() throws {
        let data = envelopeData(workbench: b2WorkbenchDict(importReady: true, strictReview: false, drxValidation: false, image: false), summary: phase21ESummaryDict(runID: "run-b2-live-origin", nextAction: "await_live_grade_or_visual_qc"))
        let workbench = try JSONDecoder().decode(Phase18B2Workbench.self, from: data)
        XCTAssertEqual(workbench.gradeReceipt.status, "executed_verified")
        XCTAssertEqual(workbench.gradeReceipt.evidenceOrigin, "davinci_resolve_pro_live")
        XCTAssertTrue(workbench.gradeReceipt.verifiedFromLiveResolve, "executed_verified + live origin 必须判定为 live verified")
        XCTAssertFalse(workbench.gradeReceipt.verifiedOriginMismatch)
    }

    func testPhase21EImportRequestGateRejectsIllegalImports() {
        let kind = Phase21EBundleKind.phase18B1
        XCTAssertNil(AppModel.phase21EImportRequest(kind: kind, runID: nil, previewRunID: "run-x", previewImportReady: true, previewPath: "/tmp/b1.json", boundaryAction: "attach_phase18b1_artifacts"))
        XCTAssertNil(AppModel.phase21EImportRequest(kind: kind, runID: "run-x", previewRunID: nil, previewImportReady: true, previewPath: "/tmp/b1.json", boundaryAction: "attach_phase18b1_artifacts"))
        XCTAssertNil(AppModel.phase21EImportRequest(kind: kind, runID: "run-x", previewRunID: "run-x", previewImportReady: false, previewPath: "/tmp/b1.json", boundaryAction: "attach_phase18b1_artifacts"))
        XCTAssertNil(AppModel.phase21EImportRequest(kind: kind, runID: "run-x", previewRunID: "run-x", previewImportReady: true, previewPath: nil, boundaryAction: "attach_phase18b1_artifacts"))
        XCTAssertNil(AppModel.phase21EImportRequest(kind: kind, runID: "run-x", previewRunID: "run-x", previewImportReady: true, previewPath: "/tmp/b1.json", boundaryAction: "await_approval:intake"))
        XCTAssertNil(AppModel.phase21EImportRequest(kind: .delivery, runID: "run-x", previewRunID: "run-x", previewImportReady: true, previewPath: "/tmp/d.json", boundaryAction: "attach_phase18b1_artifacts"))
        XCTAssertNil(AppModel.phase21EImportRequest(kind: .phase18B2, runID: "run-x", previewRunID: "run-x", previewImportReady: true, previewPath: "/tmp/b2.json", boundaryAction: "attach_phase18b1_artifacts"))
    }

    func testPhase21ECrossRunPreviewImportRejected() {
        XCTAssertNil(AppModel.phase21EImportRequest(kind: .phase18B1, runID: "run-a", previewRunID: "run-b", previewImportReady: true, previewPath: "/tmp/b1.json", boundaryAction: "attach_phase18b1_artifacts"), "预览绑定 run-b 的 bundle 不得导入到 run-a")
        XCTAssertNil(AppModel.phase21EImportRequest(kind: .phase18B2, runID: "run-a", previewRunID: "run-b", previewImportReady: true, previewPath: "/tmp/b2.json", boundaryAction: "await_live_grade_or_visual_qc"))
        XCTAssertNil(AppModel.phase21EImportRequest(kind: .delivery, runID: "run-a", previewRunID: "run-b", previewImportReady: true, previewPath: "/tmp/d.json", boundaryAction: "attach_delivery_dry_run_artifacts"))
    }

    func testPhase21EImportRequestGateProducesExactCommandsAndParams() {
        let b1 = AppModel.phase21EImportRequest(kind: .phase18B1, runID: "run-x", previewRunID: "run-x", previewImportReady: true, previewPath: "/tmp/b1.json", boundaryAction: "attach_phase18b1_artifacts")
        XCTAssertEqual(b1?.command, "import_phase18b1_bundle")
        XCTAssertEqual(b1?.params, ["run_id": .string("run-x"), "bundle_path": .string("/tmp/b1.json")])
        let b2 = AppModel.phase21EImportRequest(kind: .phase18B2, runID: "run-x", previewRunID: "run-x", previewImportReady: true, previewPath: "/tmp/b2.json", boundaryAction: "await_live_grade_or_visual_qc")
        XCTAssertEqual(b2?.command, "import_phase18b2_bundle")
        XCTAssertEqual(b2?.params, ["run_id": .string("run-x"), "bundle_path": .string("/tmp/b2.json")])
        let delivery = AppModel.phase21EImportRequest(kind: .delivery, runID: "run-x", previewRunID: "run-x", previewImportReady: true, previewPath: "/tmp/d.json", boundaryAction: "attach_delivery_dry_run_artifacts")
        XCTAssertEqual(delivery?.command, "import_delivery_bundle")
        XCTAssertEqual(delivery?.params, ["run_id": .string("run-x"), "bundle_path": .string("/tmp/d.json")])
    }

    func testPhase21EPreviewCommitBindingPredicate() {
        XCTAssertTrue(AppModel.shouldCommitPreview(requestedRunID: "run-a", currentSelectedRunID: "run-a", responseRunID: "run-a"))
        XCTAssertFalse(AppModel.shouldCommitPreview(requestedRunID: "run-a", currentSelectedRunID: "run-b", responseRunID: "run-a"), "用户已切换到另一运行，响应必须丢弃")
        XCTAssertFalse(AppModel.shouldCommitPreview(requestedRunID: "run-a", currentSelectedRunID: nil, responseRunID: "run-a"), "没有选中的运行，响应必须丢弃")
        XCTAssertFalse(AppModel.shouldCommitPreview(requestedRunID: "run-a", currentSelectedRunID: "run-a", responseRunID: "run-b"), "bridge 投影运行与请求运行不一致，响应必须丢弃")
        XCTAssertFalse(AppModel.shouldCommitPreview(requestedRunID: "run-a", currentSelectedRunID: "run-b", responseRunID: "run-b"))
    }

    func testPhase21EImportResponseCommitWhenSelectionStillOnRequestedRun() {
        XCTAssertTrue(AppModel.shouldCommitPreview(requestedRunID: "run-a", currentSelectedRunID: "run-a", responseRunID: "run-a"), "请求运行仍被选中且响应一致时应提交导入结果")
        XCTAssertFalse(AppModel.shouldReloadImportForSwitchedSelection(requestedRunID: "run-a", currentSelectedRunID: "run-a", responseRunID: "run-a"), "仍选中请求运行时走提交路径而非切换路径")
        XCTAssertFalse(AppModel.shouldRejectImportResponse(requestedRunID: "run-a", responseRunID: "run-a"))
    }

    func testPhase21EImportResponseSwitchedSelectionReloadsWithoutWriting() {
        XCTAssertTrue(AppModel.shouldReloadImportForSwitchedSelection(requestedRunID: "run-a", currentSelectedRunID: "run-b", responseRunID: "run-a"), "用户已切换到 run-b 时不得把 run-a 的结果写入当前选中，但仍应 reload 反映 run-a 已更新")
        XCTAssertTrue(AppModel.shouldReloadImportForSwitchedSelection(requestedRunID: "run-a", currentSelectedRunID: nil, responseRunID: "run-a"), "没有选中运行同样走切换路径")
        XCTAssertFalse(AppModel.shouldCommitPreview(requestedRunID: "run-a", currentSelectedRunID: "run-b", responseRunID: "run-a"), "切换后不得把 run-a 的 summary 写入 run-b 选中状态")
        XCTAssertFalse(AppModel.shouldReloadImportForSwitchedSelection(requestedRunID: "run-a", currentSelectedRunID: "run-b", responseRunID: "run-b"), "响应运行不一致时不得走切换路径")
    }

    func testPhase21EImportResponseWrongRunFailsClosed() {
        XCTAssertTrue(AppModel.shouldRejectImportResponse(requestedRunID: "run-a", responseRunID: "run-b"), "响应运行与请求运行不一致必须 fail closed")
        XCTAssertFalse(AppModel.shouldRejectImportResponse(requestedRunID: "run-a", responseRunID: "run-a"))
        XCTAssertFalse(AppModel.shouldCommitPreview(requestedRunID: "run-a", currentSelectedRunID: "run-a", responseRunID: "run-b"), "错误响应运行不得提交")
        XCTAssertFalse(AppModel.shouldReloadImportForSwitchedSelection(requestedRunID: "run-a", currentSelectedRunID: "run-a", responseRunID: "run-b"), "错误响应运行不得走切换 reload 路径")
        XCTAssertFalse(AppModel.shouldReloadImportForSwitchedSelection(requestedRunID: "run-a", currentSelectedRunID: "run-b", responseRunID: "run-b"))
    }

    func testPhase21EStateClearHelpers() {
        XCTAssertTrue(AppModel.shouldClearPhase21EPreviewsOnRunSwitch(previousRunID: "run-a", newRunID: "run-b"))
        XCTAssertFalse(AppModel.shouldClearPhase21EPreviewsOnRunSwitch(previousRunID: "run-a", newRunID: "run-a"))
        XCTAssertFalse(AppModel.shouldClearPhase21EPreviewsOnRunSwitch(previousRunID: nil, newRunID: "run-a"))
        XCTAssertTrue(AppModel.shouldClearPhase21EPreviewsOnActionChange(previousAction: "attach_phase18b1_artifacts", newAction: "await_live_grade_or_visual_qc"))
        XCTAssertFalse(AppModel.shouldClearPhase21EPreviewsOnActionChange(previousAction: "attach_phase18b1_artifacts", newAction: "attach_phase18b1_artifacts"))
        XCTAssertFalse(AppModel.shouldClearPhase21EPreviewsOnActionChange(previousAction: nil, newAction: "attach_phase18b1_artifacts"))
    }

    @MainActor
    func testPhase21EIllegalImportDoesNotCallBridgeOrClearPreview() async throws {
        let model = AppModel()
        model.updateSelectedRun(makePhase21ESummary(nextAction: "attach_phase18b1_artifacts"))
        let data = envelopeData(workbench: b1WorkbenchDict(importReady: false, caption: true, finishing: false, approval: false, sidecar: false), summary: phase21ESummaryDict(runID: "run-phase21e", nextAction: "attach_phase18b1_artifacts"))
        model.phase18B1Preview = try JSONDecoder().decode(Phase18B1Workbench.self, from: data)
        model.phase18B1PreviewPath = "/tmp/b1.json"
        model.message = nil
        await model.importPreviewedPhase18B1()
        XCTAssertNotNil(model.message)
        XCTAssertNotNil(model.phase18B1Preview, "非法导入不得清空或改变预览")
        XCTAssertNotNil(model.phase18B1PreviewPath)
        XCTAssertFalse(model.isBusy, "非法导入不得进入 bridge 调用")
    }

    @MainActor
    func testPhase21ECrossRunPreviewImportRejectedAtModelLevel() async throws {
        let model = AppModel()
        model.updateSelectedRun(makePhase21ESummary(runID: "run-a", nextAction: "attach_phase18b1_artifacts"))
        let data = envelopeData(workbench: b1WorkbenchDict(importReady: true, caption: false, finishing: false, approval: false, sidecar: false), summary: phase21ESummaryDict(runID: "run-b", nextAction: "attach_phase18b1_artifacts"))
        model.phase18B1Preview = try JSONDecoder().decode(Phase18B1Workbench.self, from: data)
        model.phase18B1PreviewPath = "/tmp/b1.json"
        model.message = nil
        await model.importPreviewedPhase18B1()
        XCTAssertNotNil(model.message, "cross-run 预览导入必须被拒绝并提示")
        XCTAssertNotNil(model.phase18B1Preview, "被拒绝的 cross-run 导入不得清空预览")
        XCTAssertNotNil(model.phase18B1PreviewPath)
        XCTAssertFalse(model.isBusy, "cross-run 导入不得进入 bridge 调用")
    }

    @MainActor
    func testPhase21EActionSwitchClearsAllPreviews() async throws {
        let model = AppModel()
        model.updateSelectedRun(makePhase21ESummary(nextAction: "attach_phase18b1_artifacts"))
        let b1Data = envelopeData(workbench: b1WorkbenchDict(importReady: true, caption: false, finishing: false, approval: false, sidecar: false), summary: phase21ESummaryDict(runID: "run-p21e-b1", nextAction: "attach_phase18b1_artifacts"))
        model.phase18B1Preview = try JSONDecoder().decode(Phase18B1Workbench.self, from: b1Data)
        model.phase18B1PreviewPath = "/tmp/b1.json"
        let b2Data = envelopeData(workbench: b2WorkbenchDict(importReady: false, strictReview: false, drxValidation: false, image: false), summary: phase21ESummaryDict(runID: "run-p21e-b2", nextAction: "attach_phase18b1_artifacts"))
        model.phase18B2Preview = try JSONDecoder().decode(Phase18B2Workbench.self, from: b2Data)
        model.phase18B2PreviewPath = "/tmp/b2.json"
        let deliveryData = envelopeData(workbench: deliveryWorkbenchDict(importReady: false, approval: false), summary: phase21ESummaryDict(runID: "run-p21e-d", nextAction: "attach_phase18b1_artifacts"))
        model.deliveryPreview = try JSONDecoder().decode(DeliveryWorkbench.self, from: deliveryData)
        model.deliveryPreviewPath = "/tmp/d.json"

        model.updateSelectedRun(makePhase21ESummary(nextAction: "await_live_grade_or_visual_qc"))
        XCTAssertNil(model.phase18B1Preview)
        XCTAssertNil(model.phase18B1PreviewPath)
        XCTAssertNil(model.phase18B2Preview)
        XCTAssertNil(model.phase18B2PreviewPath)
        XCTAssertNil(model.deliveryPreview)
        XCTAssertNil(model.deliveryPreviewPath)
    }

    @MainActor
    func testPhase21EPreviewRetainedOnSameActionRefresh() async throws {
        let model = AppModel()
        model.updateSelectedRun(makePhase21ESummary(nextAction: "attach_phase18b1_artifacts"))
        let b1Data = envelopeData(workbench: b1WorkbenchDict(importReady: true, caption: false, finishing: false, approval: false, sidecar: false), summary: phase21ESummaryDict(runID: "run-p21e-b1", nextAction: "attach_phase18b1_artifacts"))
        model.phase18B1Preview = try JSONDecoder().decode(Phase18B1Workbench.self, from: b1Data)
        model.phase18B1PreviewPath = "/tmp/b1.json"
        model.updateSelectedRun(makePhase21ESummary(nextAction: "attach_phase18b1_artifacts"))
        XCTAssertNotNil(model.phase18B1Preview)
        XCTAssertNotNil(model.phase18B1PreviewPath)
    }

    func testDiscoverDirectionListFullDecode() throws {
        let sha = sha("a")
        let json = #"{"directions":[{"direction_id":"discover-story_montage-1","production_profile":"story_montage","title":"scene_type=interview + camera_movement=static","requirements":[{"id":"direction-1-r0","field":"scene_type","accepted_values":["interview"],"required":true,"match":"exact","eligibility_layer":"stable_only"}],"supported_fields":[{"field":"scene_type","value":"interview","segment_count":12,"evidence_ids":["ev-1","ev-2"]}],"weak_beats":[],"missing_beats":[],"blocking_gaps":[],"material_inventory_sha256":"\#(sha)"},{"direction_id":"discover-story_montage-gap","production_profile":"story_montage","title":"insufficient stable co-occurrence","requirements":[],"supported_fields":[],"weak_beats":[],"missing_beats":[],"blocking_gaps":[{"id":"discover-gap","reason":"no two-field stable evidence combination"}],"material_inventory_sha256":"\#(sha)"}],"material_inventory_sha256":"\#(sha)","inventory_source":"database_readonly_generated_inventory"}"#.data(using: .utf8)!
        let list = try JSONDecoder().decode(DiscoverDirectionList.self, from: json)
        XCTAssertEqual(list.directions.count, 2)
        XCTAssertEqual(list.materialInventorySHA256, sha)
        XCTAssertEqual(list.inventorySource, "database_readonly_generated_inventory")
        let compilable = list.directions[0]
        XCTAssertEqual(compilable.id, "discover-story_montage-1")
        XCTAssertEqual(compilable.directionID, "discover-story_montage-1")
        XCTAssertEqual(compilable.productionProfile, "story_montage")
        XCTAssertEqual(compilable.title, "scene_type=interview + camera_movement=static")
        XCTAssertEqual(compilable.materialInventorySHA256, sha)
        XCTAssertEqual(compilable.requirements.count, 1)
        let requirement = try XCTUnwrap(compilable.requirements.first)
        XCTAssertEqual(requirement.id, "direction-1-r0")
        XCTAssertEqual(requirement.field, "scene_type")
        XCTAssertEqual(requirement.acceptedValues, [.string("interview")])
        XCTAssertTrue(requirement.required)
        XCTAssertEqual(requirement.match, "exact")
        XCTAssertEqual(requirement.eligibilityLayer, "stable_only")
        let supported = try XCTUnwrap(compilable.supportedFields.first)
        XCTAssertEqual(supported.field, "scene_type")
        XCTAssertEqual(supported.value, .string("interview"))
        XCTAssertEqual(supported.segmentCount, 12)
        XCTAssertEqual(supported.evidenceIDs, ["ev-1", "ev-2"])
        XCTAssertEqual(supported.displayValue, "interview")
        XCTAssertTrue(compilable.isCompilable)
        XCTAssertEqual(compilable.supportedSummary, "scene_type=interview（12 段）")
        XCTAssertNil(compilable.blockingGapSummary)
        let gap = list.directions[1]
        XCTAssertFalse(gap.isCompilable)
        XCTAssertEqual(gap.blockingGapSummary, "no two-field stable evidence combination")
        XCTAssertEqual(gap.supportedSummary, "")
        XCTAssertTrue(gap.requirements.isEmpty)
    }

    func testDiscoverSupportedFieldNumericValueDisplay() {
        let integer = DiscoverSupportedField(field: "width", value: .number(1920), segmentCount: 5, evidenceIDs: [])
        XCTAssertEqual(integer.displayValue, "1920")
        XCTAssertEqual(integer.id, "width=1920")
        let fraction = DiscoverSupportedField(field: "ratio", value: .number(1.5), segmentCount: 5, evidenceIDs: [])
        XCTAssertEqual(fraction.displayValue, "1.5")
        let boolean = DiscoverSupportedField(field: "flag", value: .bool(true), segmentCount: 5, evidenceIDs: [])
        XCTAssertEqual(boolean.displayValue, "true")
    }

    func testDiscoverDirectionCompilability() {
        let sha = sha("b")
        let requirement = DiscoverRequirement(id: "r1", field: "f", acceptedValues: [.string("v")], required: true, match: "exact", eligibilityLayer: "stable_only")
        let make = { (requirements: [DiscoverRequirement], gaps: [JSONValue]) in
            DiscoverDirection(directionID: "d", productionProfile: "story_montage", title: "t", requirements: requirements, supportedFields: [], weakBeats: [], missingBeats: [], blockingGaps: gaps, materialInventorySHA256: sha)
        }
        XCTAssertTrue(make([requirement], []).isCompilable)
        XCTAssertFalse(make([], []).isCompilable, "空 requirements 不可编译")
        XCTAssertFalse(make([requirement], [.object(["id": .string("discover-gap"), "reason": .string("no two-field stable evidence combination")])]).isCompilable, "blocking gap 方向不可编译")
        XCTAssertEqual(make([requirement], [.object(["id": .string("discover-gap"), "reason": .string("no two-field stable evidence combination")])]).blockingGapSummary, "no two-field stable evidence combination")
        XCTAssertEqual(make([requirement], [.string("unstructured gap")]).blockingGapSummary, "unstructured gap")
        XCTAssertNil(make([requirement], []).blockingGapSummary)
    }

    func testDiscoverStaleResponseGuard() {
        let token = AppModel.discoverRequestToken(profile: "story_montage", sourceKind: "database", sourcePath: "/tmp/db.sqlite")
        XCTAssertEqual(token, AppModel.discoverRequestToken(profile: "story_montage", sourceKind: "database", sourcePath: "/tmp/db.sqlite"))
        XCTAssertNotEqual(token, AppModel.discoverRequestToken(profile: "clip_factory", sourceKind: "database", sourcePath: "/tmp/db.sqlite"))
        XCTAssertNotEqual(token, AppModel.discoverRequestToken(profile: "story_montage", sourceKind: "inventory", sourcePath: "/tmp/db.sqlite"))
        XCTAssertNotEqual(token, AppModel.discoverRequestToken(profile: "story_montage", sourceKind: "database", sourcePath: "/tmp/other.sqlite"))
        XCTAssertTrue(AppModel.shouldCommitDiscoverResponse(requestToken: token, currentToken: token))
        XCTAssertFalse(AppModel.shouldCommitDiscoverResponse(requestToken: token, currentToken: nil), "上下文切换清空 token 后不得提交旧响应")
        XCTAssertFalse(AppModel.shouldCommitDiscoverResponse(requestToken: token, currentToken: AppModel.discoverRequestToken(profile: "clip_factory", sourceKind: "database", sourcePath: "/tmp/db.sqlite")))
    }

    func testDiscoverListRequestUsesFullLimitAndBindsSource() throws {
        let databaseParams = try XCTUnwrap(AppModel.discoverListRequestParams(profile: "story_montage", sourceKind: "database", sourcePath: "/tmp/db.sqlite"))
        XCTAssertEqual(databaseParams["profile"], .string("story_montage"))
        XCTAssertEqual(databaseParams["limit"], .number(10), "list_discover_directions 必须显式请求后端支持的完整 limit")
        XCTAssertEqual(databaseParams["database_path"], .string("/tmp/db.sqlite"))
        XCTAssertNil(databaseParams["inventory_path"])
        let inventoryParams = try XCTUnwrap(AppModel.discoverListRequestParams(profile: "story_montage", sourceKind: "inventory", sourcePath: "/tmp/inv.json"))
        XCTAssertEqual(inventoryParams["limit"], .number(10))
        XCTAssertEqual(inventoryParams["inventory_path"], .string("/tmp/inv.json"))
        XCTAssertNil(inventoryParams["database_path"])
        XCTAssertNil(AppModel.discoverListRequestParams(profile: "story_montage", sourceKind: "database", sourcePath: ""))
        XCTAssertNil(AppModel.discoverListRequestParams(profile: "", sourceKind: "database", sourcePath: "/tmp/db.sqlite"))
        XCTAssertNil(AppModel.discoverListRequestParams(profile: "story_montage", sourceKind: "other", sourcePath: "/tmp/db.sqlite"))
    }

    func testDiscoverCreateRequestBindsDirectionProfileSHAAndSource() throws {
        let sha = sha("c")
        let databaseParams = try XCTUnwrap(AppModel.discoverCreateRequestParams(runID: "run-x", directionID: "discover-story_montage-1", profile: "story_montage", duration: 30, sourceKind: "database", sourcePath: "/tmp/db.sqlite", materialInventorySHA256: sha))
        XCTAssertEqual(databaseParams["run_id"], .string("run-x"))
        XCTAssertEqual(databaseParams["profile"], .string("story_montage"))
        XCTAssertEqual(databaseParams["direction_id"], .string("discover-story_montage-1"))
        XCTAssertEqual(databaseParams["material_inventory_sha256"], .string(sha))
        XCTAssertEqual(databaseParams["target_duration_seconds"], .number(30))
        XCTAssertEqual(databaseParams["database_path"], .string("/tmp/db.sqlite"))
        XCTAssertNil(databaseParams["inventory_path"], "必须且只能绑定一个来源")
        let inventoryParams = try XCTUnwrap(AppModel.discoverCreateRequestParams(runID: "run-x", directionID: "d", profile: "story_montage", duration: 30, sourceKind: "inventory", sourcePath: "/tmp/inv.json", materialInventorySHA256: sha))
        XCTAssertEqual(inventoryParams["inventory_path"], .string("/tmp/inv.json"))
        XCTAssertNil(inventoryParams["database_path"])
        XCTAssertNil(AppModel.discoverCreateRequestParams(runID: "run-x", directionID: "d", profile: "story_montage", duration: 30, sourceKind: "database", sourcePath: "/tmp/db.sqlite", materialInventorySHA256: nil), "缺少素材清单 SHA 不得创建")
        XCTAssertNil(AppModel.discoverCreateRequestParams(runID: "run-x", directionID: "d", profile: "story_montage", duration: 30, sourceKind: "garbage", sourcePath: "/tmp/db.sqlite", materialInventorySHA256: sha), "未知来源不得创建")
        XCTAssertNil(AppModel.discoverCreateRequestParams(runID: "run-x", directionID: "", profile: "story_montage", duration: 30, sourceKind: "database", sourcePath: "/tmp/db.sqlite", materialInventorySHA256: sha))
        XCTAssertNil(AppModel.discoverCreateRequestParams(runID: "run-x", directionID: "d", profile: "story_montage", duration: 0, sourceKind: "database", sourcePath: "/tmp/db.sqlite", materialInventorySHA256: sha))
    }

    @MainActor
    func testDiscoverCreateWithoutInventorySHAFailsClosed() async {
        let model = AppModel()
        model.message = nil
        await model.createDiscover(directionID: "d", profile: "story_montage", duration: 30, sourceKind: "database", sourcePath: "/tmp/db.sqlite")
        XCTAssertNotNil(model.message, "缺少素材清单 SHA 必须被拒绝并提示")
        XCTAssertFalse(model.isBusy, "缺少必要绑定不得进入 bridge 调用")
        XCTAssertTrue(model.discoverDirections.isEmpty)
    }

    @MainActor
    func testClearDiscoverRecommendationsInvalidatesToken() {
        let model = AppModel()
        model.discoverDirections = [DiscoverDirection(directionID: "d", productionProfile: "story_montage", title: "t", requirements: [], supportedFields: [], weakBeats: [], missingBeats: [], blockingGaps: [], materialInventorySHA256: sha("d"))]
        model.discoverInventorySHA = sha("d")
        model.discoverInventorySource = "inventory_json"
        model.clearDiscoverRecommendations()
        XCTAssertTrue(model.discoverDirections.isEmpty)
        XCTAssertNil(model.discoverInventorySHA)
        XCTAssertNil(model.discoverInventorySource)
        let token = AppModel.discoverRequestToken(profile: "story_montage", sourceKind: "database", sourcePath: "/tmp/db.sqlite")
        XCTAssertFalse(AppModel.shouldCommitDiscoverResponse(requestToken: token, currentToken: nil))
    }

    // MARK: - Reference video mechanical analysis（analyze_reference_video / create_reference_run）

    /// 严格按 backend 契约的 snake_case JSON 解码，验证全部字段、id、计数与
    /// 机械-only 判定；roundtrip 后 Equatable 必须成立。
    func testReferenceAnalysisResultFullSnakeCaseDecode() throws {
        let dict: [String: Any] = [
            "analysis_id": "ref-ana-1",
            "analysis_container_path": "/tmp/ref/container",
            "mechanical_analysis_path": "/tmp/ref/mechanical.json",
            "analyzer_receipt_path": "/tmp/ref/analyzer-receipt.json",
            "reference_file_sha256": sha("a"),
            "mechanical_analysis_sha256": sha("b"),
            "shots": [
                [
                    "id": "shot-1",
                    "in_seconds": 0.0,
                    "out_seconds": 2.5,
                    "frames": [
                        ["index": 0, "time_seconds": 0.0, "absolute_path": "/tmp/ref/frame-000000.png", "sha256": sha("c")],
                        ["index": 1, "time_seconds": 1.0, "absolute_path": "/tmp/ref/frame-000001.png", "sha256": sha("d")],
                    ],
                ],
                [
                    "id": "shot-2",
                    "in_seconds": 2.5,
                    "out_seconds": 6.0,
                    "frames": [
                        ["index": 2, "time_seconds": 2.5, "absolute_path": "/tmp/ref/frame-000002.png", "sha256": sha("e")],
                    ],
                ],
            ],
            "audio_status": "audio_not_reviewed",
            "understanding_status": "mechanical_only",
            "next_action": "agent_frame_review_required",
        ]
        let data = try JSONSerialization.data(withJSONObject: dict)
        let result = try JSONDecoder().decode(ReferenceAnalysisResult.self, from: data)
        XCTAssertEqual(result.id, "ref-ana-1")
        XCTAssertEqual(result.analysisID, "ref-ana-1")
        XCTAssertEqual(result.analysisContainerPath, "/tmp/ref/container")
        XCTAssertEqual(result.mechanicalAnalysisPath, "/tmp/ref/mechanical.json")
        XCTAssertEqual(result.analyzerReceiptPath, "/tmp/ref/analyzer-receipt.json")
        XCTAssertEqual(result.referenceFileSHA256, sha("a"))
        XCTAssertEqual(result.mechanicalAnalysisSHA256, sha("b"))
        XCTAssertEqual(result.shotCount, 2)
        XCTAssertEqual(result.frameCount, 3)
        XCTAssertEqual(result.audioStatus, "audio_not_reviewed")
        XCTAssertEqual(result.understandingStatus, "mechanical_only")
        XCTAssertEqual(result.nextAction, "agent_frame_review_required")
        XCTAssertTrue(result.isMechanicalOnly)
        let shot1 = try XCTUnwrap(result.shots.first)
        XCTAssertEqual(shot1.id, "shot-1")
        XCTAssertEqual(shot1.inSeconds, 0.0)
        XCTAssertEqual(shot1.outSeconds, 2.5)
        XCTAssertEqual(shot1.frameCount, 2)
        let frame0 = try XCTUnwrap(shot1.frames.first)
        XCTAssertEqual(frame0.id, 0)
        XCTAssertEqual(frame0.timeSeconds, 0.0)
        XCTAssertEqual(frame0.absolutePath, "/tmp/ref/frame-000000.png")
        XCTAssertEqual(frame0.sha256, sha("c"))
        let roundtrip = try JSONDecoder().decode(ReferenceAnalysisResult.self, from: JSONEncoder().encode(result))
        XCTAssertEqual(roundtrip, result)
    }

    /// isMechanicalOnly 必须三个标签同时一致：audio_status /
    /// understanding_status / next_action 任一偏离即为 false。
    func testReferenceMechanicalOnlyRequiresAllThreeLabels() {
        let make = { (audio: String, understanding: String, nextAction: String) in
            ReferenceAnalysisResult(analysisID: "a", analysisContainerPath: "/c", mechanicalAnalysisPath: "/m.json", analyzerReceiptPath: "/r.json", referenceFileSHA256: self.sha("a"), mechanicalAnalysisSHA256: self.sha("b"), shots: [], audioStatus: audio, understandingStatus: understanding, nextAction: nextAction)
        }
        XCTAssertTrue(make("audio_not_reviewed", "mechanical_only", "agent_frame_review_required").isMechanicalOnly)
        XCTAssertFalse(make("audio_reviewed", "mechanical_only", "agent_frame_review_required").isMechanicalOnly, "audio 标签偏离不得视为机械-only")
        XCTAssertFalse(make("audio_not_reviewed", "agent_reviewed", "agent_frame_review_required").isMechanicalOnly, "understanding 标签偏离不得视为机械-only")
        XCTAssertFalse(make("audio_not_reviewed", "mechanical_only", "import_strict_review").isMechanicalOnly, "next_action 标签偏离不得视为机械-only")
        XCTAssertFalse(make("", "", "").isMechanicalOnly)
        XCTAssertEqual(make("audio_not_reviewed", "mechanical_only", "agent_frame_review_required").shotCount, 0)
        XCTAssertEqual(make("audio_not_reviewed", "mechanical_only", "agent_frame_review_required").frameCount, 0)
    }

    /// referenceAnalyzeRequestParams 的 closed shape：source 绝对非空，
    /// analysis_id 可选且空串视为未提供（不下发该键）。
    func testReferenceAnalyzeRequestParamsClosedShape() throws {
        let params = try XCTUnwrap(AppModel.referenceAnalyzeRequestParams(sourcePath: "/tmp/ref.mp4", analysisID: nil))
        XCTAssertEqual(params["source_path"], .string("/tmp/ref.mp4"))
        XCTAssertNil(params["analysis_id"], "未提供 analysis_id 时不得下发该键")
        let withID = try XCTUnwrap(AppModel.referenceAnalyzeRequestParams(sourcePath: "/tmp/ref.mp4", analysisID: "ref-ana-1"))
        XCTAssertEqual(withID["analysis_id"], .string("ref-ana-1"))
        let emptyID = try XCTUnwrap(AppModel.referenceAnalyzeRequestParams(sourcePath: "/tmp/ref.mp4", analysisID: ""))
        XCTAssertNil(emptyID["analysis_id"], "空 analysis_id 视为未提供")
        XCTAssertNil(AppModel.referenceAnalyzeRequestParams(sourcePath: "", analysisID: nil), "空路径不得通过")
        XCTAssertNil(AppModel.referenceAnalyzeRequestParams(sourcePath: "relative/ref.mp4", analysisID: nil), "相对路径不得通过")
    }

    /// referenceCreateRequestParams 的严格 closed shape：mode 限定 remake/
    /// hybrid，source database/inventory XOR，hybrid 必须带非空 idea、remake
    /// 必须不带 idea，duration 可 nil 否则有限正数，机械/review 路径非空。
    func testReferenceCreateRequestParamsClosedShape() throws {
        let mechanical = "/tmp/ref/mechanical.json"
        let review = "/tmp/ref/strict-review.json"
        let remake = try XCTUnwrap(AppModel.referenceCreateRequestParams(runID: "run-ref-1", mode: "remake", profile: "story_montage", duration: nil, idea: nil, sourceKind: "database", sourcePath: "/tmp/db.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review))
        XCTAssertEqual(remake["run_id"], .string("run-ref-1"))
        XCTAssertEqual(remake["mode"], .string("remake"))
        XCTAssertEqual(remake["profile"], .string("story_montage"))
        XCTAssertEqual(remake["mechanical_analysis_path"], .string(mechanical))
        XCTAssertEqual(remake["frame_review_path"], .string(review), "create_reference_run 精确读取 params['frame_review_path']")
        XCTAssertNil(remake["reference_frame_review_path"], "closed shape 不得再出现旧键 reference_frame_review_path")
        XCTAssertEqual(remake["database_path"], .string("/tmp/db.sqlite"))
        XCTAssertNil(remake["inventory_path"], "database/inventory 必须 XOR")
        XCTAssertNil(remake["idea"], "remake 不得携带 idea")
        XCTAssertNil(remake["target_duration_seconds"], "duration nil 时不得下发")
        let hybrid = try XCTUnwrap(AppModel.referenceCreateRequestParams(runID: "run-ref-2", mode: "hybrid", profile: "story_montage", duration: 45, idea: "  重剪  ", sourceKind: "inventory", sourcePath: "/tmp/inv.json", mechanicalAnalysisPath: mechanical, frameReviewPath: review))
        XCTAssertEqual(hybrid["inventory_path"], .string("/tmp/inv.json"))
        XCTAssertNil(hybrid["database_path"], "database/inventory 必须 XOR")
        XCTAssertEqual(hybrid["idea"], .string("重剪"), "hybrid 必须携带非空 idea（已 trim）")
        XCTAssertEqual(hybrid["target_duration_seconds"], .number(45))
        XCTAssertEqual(hybrid["frame_review_path"], .string(review))
        XCTAssertNil(hybrid["reference_frame_review_path"], "closed shape 不得再出现旧键 reference_frame_review_path")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "story", profile: "p", duration: nil, idea: nil, sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "未知 mode 拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "hybrid", profile: "p", duration: nil, idea: nil, sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "hybrid 必须带 idea")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "hybrid", profile: "p", duration: nil, idea: "   ", sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "纯空白 idea 视为空")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "remake", profile: "p", duration: nil, idea: "意外 idea", sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "remake 带 idea 拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "remake", profile: "p", duration: .nan, idea: nil, sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "NaN duration 拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "remake", profile: "p", duration: .infinity, idea: nil, sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "Inf duration 拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "remake", profile: "p", duration: 0, idea: nil, sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "零 duration 拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "remake", profile: "p", duration: -5, idea: nil, sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "负 duration 拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "remake", profile: "p", duration: nil, idea: nil, sourceKind: "garbage", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "未知 sourceKind 拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "", mode: "remake", profile: "p", duration: nil, idea: nil, sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "空 run_id 拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "remake", profile: "", duration: nil, idea: nil, sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "空 profile 拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "remake", profile: "p", duration: nil, idea: nil, sourceKind: "database", sourcePath: "relative/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: review), "相对 source 拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "remake", profile: "p", duration: nil, idea: nil, sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: "", frameReviewPath: review), "空机械分析路径拒绝")
        XCTAssertNil(AppModel.referenceCreateRequestParams(runID: "r", mode: "remake", profile: "p", duration: nil, idea: nil, sourceKind: "database", sourcePath: "/tmp/x.sqlite", mechanicalAnalysisPath: mechanical, frameReviewPath: ""), "空 frame review 路径拒绝")
    }

    /// token/commit gate：路径或 analysis_id 变化即上下文切换；clear 后
    /// currentToken 为 nil，晚到响应不得 commit。
    func testReferenceStaleResponseGuardAndTimeoutConstant() {
        let token = AppModel.referenceAnalysisRequestToken(sourcePath: "/tmp/ref.mp4", analysisID: nil)
        XCTAssertEqual(token, AppModel.referenceAnalysisRequestToken(sourcePath: "/tmp/ref.mp4", analysisID: nil))
        XCTAssertNotEqual(token, AppModel.referenceAnalysisRequestToken(sourcePath: "/tmp/other.mp4", analysisID: nil))
        XCTAssertNotEqual(token, AppModel.referenceAnalysisRequestToken(sourcePath: "/tmp/ref.mp4", analysisID: "ref-ana-1"))
        XCTAssertTrue(AppModel.shouldCommitReferenceAnalysis(requestToken: token, currentToken: token))
        XCTAssertFalse(AppModel.shouldCommitReferenceAnalysis(requestToken: token, currentToken: nil), "clear 后旧响应不得提交")
        XCTAssertFalse(AppModel.shouldCommitReferenceAnalysis(requestToken: token, currentToken: AppModel.referenceAnalysisRequestToken(sourcePath: "/tmp/other.mp4", analysisID: nil)), "切换后旧响应不得提交")
        XCTAssertEqual(AppModel.referenceAnalysisTimeout, 1800, "机械分析超时必须显式为 1800 秒")
    }

    /// 切 run 时才清除旧 reference 分析；同 run 刷新不清除。
    func testReferenceAnalysisRunSwitchGate() {
        XCTAssertFalse(AppModel.shouldClearReferenceAnalysisOnRunSwitch(previousRunID: nil, newRunID: "run-a"))
        XCTAssertFalse(AppModel.shouldClearReferenceAnalysisOnRunSwitch(previousRunID: "run-a", newRunID: "run-a"), "同 run 刷新不得清空")
        XCTAssertTrue(AppModel.shouldClearReferenceAnalysisOnRunSwitch(previousRunID: "run-a", newRunID: "run-b"), "切换 run 必须清空旧分析")
    }

    @MainActor
    func testAnalyzeReferenceFailsClosedWithoutBridge() async {
        let model = AppModel()
        model.message = nil
        await model.analyzeReference(sourcePath: "relative/ref.mp4")
        XCTAssertNotNil(model.message, "相对路径必须被拒绝并提示")
        XCTAssertFalse(model.isBusy, "缺少必要绑定不得进入 bridge 调用")
        XCTAssertNil(model.referenceAnalysis)
        model.message = nil
        await model.analyzeReference(sourcePath: "")
        XCTAssertNotNil(model.message, "空路径必须被拒绝并提示")
        XCTAssertFalse(model.isBusy)
        XCTAssertNil(model.referenceAnalysis)
    }

    @MainActor
    func testCreateReferenceFailsClosedWithoutMechanicalAnalysis() async {
        let model = AppModel()
        model.message = nil
        await model.createReference(mode: "remake", profile: "story_montage", duration: nil, idea: nil, sourceKind: "database", sourcePath: "/tmp/db.sqlite", frameReviewPath: "/tmp/review.json")
        XCTAssertNotNil(model.message, "缺少机械分析必须被拒绝并提示")
        XCTAssertFalse(model.isBusy, "缺少机械分析不得进入 bridge 调用")
        XCTAssertNil(model.selectedRunID, "未创建运行不得改变选中")
    }

    @MainActor
    func testCreateReferenceRequiresMechanicalOnlyAnalysis() async {
        let model = AppModel()
        model.referenceAnalysis = ReferenceAnalysisResult(analysisID: "a", analysisContainerPath: "/c", mechanicalAnalysisPath: "/m.json", analyzerReceiptPath: "/r.json", referenceFileSHA256: sha("a"), mechanicalAnalysisSHA256: sha("b"), shots: [], audioStatus: "audio_not_reviewed", understandingStatus: "agent_reviewed", nextAction: "agent_frame_review_required")
        model.message = nil
        await model.createReference(mode: "remake", profile: "story_montage", duration: nil, idea: nil, sourceKind: "database", sourcePath: "/tmp/db.sqlite", frameReviewPath: "/tmp/review.json")
        XCTAssertNotNil(model.message, "非 mechanical_only 分析不得创建 strict frame review 运行")
        XCTAssertFalse(model.isBusy)
        XCTAssertNil(model.selectedRunID)
    }

    @MainActor
    func testClearReferenceAnalysisInvalidatesTokenAndState() {
        let model = AppModel()
        model.referenceAnalysis = ReferenceAnalysisResult(analysisID: "a", analysisContainerPath: "/c", mechanicalAnalysisPath: "/m.json", analyzerReceiptPath: "/r.json", referenceFileSHA256: sha("a"), mechanicalAnalysisSHA256: sha("b"), shots: [], audioStatus: "audio_not_reviewed", understandingStatus: "mechanical_only", nextAction: "agent_frame_review_required")
        model.clearReferenceAnalysis()
        XCTAssertNil(model.referenceAnalysis, "clear 必须清空 analysis")
        let token = AppModel.referenceAnalysisRequestToken(sourcePath: "/tmp/ref.mp4", analysisID: nil)
        XCTAssertFalse(AppModel.shouldCommitReferenceAnalysis(requestToken: token, currentToken: nil), "clear 后 in-flight 旧响应不得 commit")
    }

    private func makePhase21ESummary(
        runID: String = "run-phase21e",
        nextAction: String,
        stageArtifactCount: Int = 0,
        stageStatus: String = "pending"
    ) -> RunSummary {
        let stageName: String
        switch nextAction {
        case "attach_phase18b1_artifacts": stageName = "audio_captions"
        case "await_live_grade_or_visual_qc": stageName = "style_hdr_qc"
        case "attach_delivery_dry_run_artifacts", "await_delivery_readback": stageName = "delivery"
        default: stageName = ""
        }
        var stages: [String: StageSummary] = [:]
        if !stageName.isEmpty {
            let artifacts = (0..<stageArtifactCount).map { index in
                ArtifactSummary(artifactKind: "phase21e_bundle", artifactSHA256: sha(String(index + 1)), source: "import", state: "attached", reason: nil)
            }
            stages[stageName] = StageSummary(status: stageStatus, evidenceContext: "none", gaps: [], artifactKinds: artifacts.map(\.artifactKind), artifactSummaries: artifacts)
        }
        return RunSummary(runID: runID, mode: "create", productionProfile: "story_montage", executionContext: "production", currentStage: "phase18b", nextAction: nextAction, truthStatus: "local_contract_pending", gaps: [], stages: stages, approvalHistory: [], checkpointCount: 0, manifestPath: nil)
    }

    private func phase21ESummaryDict(runID: String, nextAction: String) -> [String: Any] {
        phase17SummaryDict(runID: runID, nextAction: nextAction)
    }

    private func envelopeData(workbench: [String: Any], summary: [String: Any]) -> Data {
        try! JSONSerialization.data(withJSONObject: ["workbench": workbench, "summary": summary])
    }

    private func b1WorkbenchDict(importReady: Bool, caption: Bool, finishing: Bool, approval: Bool, sidecar: Bool) -> [String: Any] {
        var workbench: [String: Any] = [
            "kind": "phase18b1_bundle",
            "bundle_sha256": sha("1"),
            "import_ready": importReady,
            "resulting_stage_status": importReady ? "verified" : "pending",
            "receipt_status": importReady ? "applied_verified" : "generated_pending_review",
            "execution_mode": "apply",
            "resulting_manifest_sha256": sha("2"),
            "evidence": [
                "audio_evidence_manifest_sha256": sha("3"),
                "origin": "local_transcript_review",
                "review_status": "reviewed",
                "heard_audio": false,
                "language": "en",
                "timeline": ["fps": ["numerator": 30000, "denominator": 1001], "start_frame": 0, "end_frame": 300],
                "cue_count": 2,
            ],
            "request": [
                "audio_caption_execution_request_sha256": sha("4"),
                "steps": [
                    ["sequence": 1, "tool": "timeline", "action": "set_current", "readback_required": false],
                    ["sequence": 2, "tool": "timeline_item", "action": "safe_set_audio_properties", "readback_required": true],
                ],
                "custom_caption_delivery": "sidecar_only",
                "external_actions": ["cloud": false, "tts": false, "music_generation": false],
            ],
            "receipt": [
                "audio_caption_execution_receipt_sha256": sha("5"),
                "evidence_origin": importReady ? "davinci_resolve_pro_live" : "local_contract_validation",
                "sidecar_present": sidecar,
                "failure_reason": NSNull(),
                "failed_step": NSNull(),
                "failed_action": NSNull(),
            ],
        ]
        var receipt = workbench["receipt"] as! [String: Any]
        if sidecar {
            receipt["sidecar"] = ["path": "/tmp/b1-captions.srt", "format": "srt", "sha256": sha("6"), "size": 88, "cue_count": 2, "resolve_insertion": "not_supported_by_public_api", "sidecar_receipt_sha256": sha("7")]
        }
        workbench["receipt"] = receipt
        if caption {
            workbench["caption"] = [
                "caption_plan_sha256": sha("8"),
                "format": "srt",
                "profile": "talking_head",
                "style": ["name": "default", "font_family": "Arial", "font_size": 48, "color": "white"],
                "safe_area": ["left": 0.1, "right": 0.1, "top": 0.1, "bottom": 0.1],
                "line_break_policy": ["mode": "preserve", "max_lines": 2, "max_chars_per_line": 42],
                "cues": [
                    ["cue_id": "c1", "order": 1, "start": 0, "end": 100, "text": "Hello world", "text_sha": sha("a")],
                    ["cue_id": "c2", "order": 2, "start": 120, "end": 220, "text": "Second cue", "text_sha": sha("b")],
                ],
            ]
        }
        if finishing {
            workbench["finishing"] = [
                "audio_finishing_plan_sha256": sha("9"),
                "status": "ready_for_approval",
                "profile": "talking_head",
                "targets": [["track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"]],
                "operations": [["timeline_item_id": "audio-item", "properties": ["Volume": -3]]],
                "measurement": ["measurement_sha256": sha("m"), "raw_report_sha256": sha("r"), "loudness": ["value": -23.0, "unit": "LKFS"], "peak": ["value": -1.5, "unit": "dBTP"]],
                "loudness_target": ["value": -23.0, "unit": "LKFS"],
                "peak_target": ["value": -1.5, "unit": "dBTP"],
            ]
        }
        if approval {
            workbench["approval"] = ["approval_bundle_sha256": sha("A"), "subject_kind": "audio_finishing_plan", "subject_sha256": sha("9")]
        }
        return workbench
    }

    private func b2WorkbenchDict(importReady: Bool, strictReview: Bool, drxValidation: Bool, image: Bool) -> [String: Any] {
        var workbench: [String: Any] = [
            "kind": "phase18b2_workbench.v1",
            "bundle_sha256": sha("1"),
            "import_ready": importReady,
            "resulting_stage_status": importReady ? "verified" : "pending",
            "style": [
                "artifact_version": "phase18b2.style_card.v2",
                "style_name": "restrained winter",
                "reference_source": ["kind": "words", "words": "cool quiet winter; preserve faces and snow", "image": image ? (["path": "/tmp/ref.png", "sha256": sha("r"), "size": 42] as [String: Any]) : (NSNull() as Any)],
                "reference_is_lut": false,
                "interpretation": ["mode": "restrained", "choices_recorded": true],
                "palette": ["dominant": "cool blue", "accent": "muted amber", "skin": "natural", "neutral": "snow white"],
                "white_balance": ["direction": "slightly cool", "kelvin_delta": -300],
                "contrast_density": ["direction": "moderate density", "contrast": 0.12],
                "black_point": "retain detail",
                "highlight_behavior": "soft PQ roll-off with highlight detail",
                "saturation": "restrained",
                "skin_handling": "natural skin protection",
                "texture": "none unless separately validated",
                "hdr_constraints": ["preserve PQ/Rec.2020 pipeline", "no SDR or print-film LUT"],
                "style_card_sha256": sha("2"),
            ],
            "grade": [
                "artifact_version": "phase18b2.hdr_grade_plan.v2",
                "status": "plan",
                "color_pipeline": ["timeline_color_space": "Rec.2020 PQ", "output_transfer": "PQ", "technical_before_creative": true],
                "recovery": ["version_name": "P21E v1", "required": true],
                "drx": ["path": "/tmp/p21e.drx", "sha256": sha("d"), "size": 7, "node_count": 3, "node_roles": ["technical_balance", "creative_palette", "hdr_highlight"]],
                "targets": [["timeline_item_id": "clip-a", "media_pool_item_id": "media-a", "track_type": "video", "track_index": 1, "item_index": 0]],
                "technical_balance_steps": ["exposure_balance"],
                "creative_steps": ["restrained_palette"],
                "dolby_vision": ["allowed": false, "reason": "requires post-grade execution/readback and strict visual QC"],
                "hdr_grade_plan_sha256": sha("3"),
            ],
            "request": [
                "mode": "dry_run",
                "steps": [["sequence": 1, "tool": "timeline_item_color", "action": "grade_boundary_report"], ["sequence": 2, "tool": "timeline_item_color", "action": "safe_apply_drx"]],
                "grade_execution_request_sha256": sha("4"),
            ],
            "grade_receipt": [
                "status": importReady ? "executed_verified" : "dry_run_verified",
                "mode": "dry_run",
                "response_count": 2,
                "evidence_origin": importReady ? "davinci_resolve_pro_live" : "local_contract_validation",
                "failure": ["failure_reason": NSNull(), "failed_step_sequence": NSNull(), "failed_action": NSNull()],
                "render_receipt_sha256": NSNull(),
                "grade_execution_receipt_sha256": sha("5"),
            ],
            "qc": [
                "status": importReady ? "verified" : "pending_visual_review",
                "frames": [
                    ["frame_id": "clip-a-before", "phase": "before", "path": "/tmp/before.png", "sha256": sha("6"), "size": 77, "time_seconds": 1.0, "timeline_item_id": "clip-a", "camera_group": "camera-a", "lighting_group": "day", "origin": "synthetic_test", "description": "before frame shows snow detail"],
                    ["frame_id": "clip-a-after", "phase": "after", "path": "/tmp/after.png", "sha256": sha("7"), "size": 77, "time_seconds": 1.0, "timeline_item_id": "clip-a", "camera_group": "camera-a", "lighting_group": "day", "origin": "synthetic_test", "description": "after frame shows snow detail"],
                ],
                "visual_qc_receipt_sha256": sha("8"),
            ],
            "shas": [
                "style_card_sha256": sha("2"),
                "hdr_grade_plan_sha256": sha("3"),
                "grade_execution_request_sha256": sha("4"),
                "grade_execution_receipt_sha256": sha("5"),
                "visual_qc_receipt_sha256": sha("8"),
                "bundle_sha256": sha("1"),
                "manifest_sha256": sha("9"),
            ],
        ]
        if drxValidation {
            var grade = workbench["grade"] as! [String: Any]
            grade["drx_validation"] = ["present": true, "tool": "davinci-resolve-advanced", "tool_version": "19.0", "validation_artifact_sha256": sha("v")]
            workbench["grade"] = grade
        }
        if strictReview {
            var qc = workbench["qc"] as! [String: Any]
            qc["strict_review"] = [
                "present": true,
                "origin": "resolve_rendered_post_grade",
                "reviewer": "human-reviewer-01",
                "commit_receipt_sha256": sha("c"),
                "commit_receipt_status": "verified",
                "quality_receipt_sha256": sha("q"),
                "quality_receipt_status": "verified",
                "observations": [["frame_id": "clip-a-before", "observation": "snow texture preserved"], ["frame_id": "clip-a-after", "observation": "highlight detail intact"]],
                "random_spot_check": true,
                "strict_review_sha256": sha("s"),
            ]
            workbench["qc"] = qc
        }
        return workbench
    }

    private func deliveryWorkbenchDict(importReady: Bool, approval: Bool) -> [String: Any] {
        var workbench: [String: Any] = [
            "kind": "phase18b2_delivery_bundle",
            "bundle_sha256": sha("1"),
            "import_ready": importReady,
            "resulting_stage_status": importReady ? "dry_run" : "pending",
            "resulting_manifest_sha256": sha("2"),
            "profile": [
                "delivery_profile_sha256": sha("3"),
                "status": approval ? "approved" : "pending_approval",
                "output_root": "/tmp/delivery",
                "container": "mov",
                "codec": "ProRes422HQ",
                "resolution": ["width": 3840, "height": 2160],
                "fps": ["numerator": 24, "denominator": 1],
                "color_space": "Rec.2020 PQ",
                "hdr_metadata": ["transfer": "PQ", "mastering": "local"],
                "variants": [["variant_id": "hero", "filename": "hero-pq-v1.mov", "language": "original"]],
            ],
            "dependencies": [
                "audio_evidence_manifest": ["present": false, "artifact_sha256": NSNull()],
                "caption_plan": ["present": false, "artifact_sha256": NSNull()],
            ],
            "request": [
                "delivery_execution_request_sha256": sha("4"),
                "mode": "dry_run",
                "steps": [["sequence": 1, "tool": "render", "action": "export_render_boundary_report"], ["sequence": 2, "tool": "render", "action": "validate_render_settings"]],
                "contains_render_start": false,
            ],
            "receipt": [
                "delivery_execution_receipt_sha256": sha("5"),
                "status": importReady ? "dry_run" : "pending",
                "mode": "dry_run",
                "response_count": 2,
                "failure_reason": NSNull(),
                "failed_step_sequence": NSNull(),
                "failed_action": NSNull(),
            ],
            "key_shas": [
                "delivery_profile_sha256": sha("3"),
                "delivery_execution_request_sha256": sha("4"),
                "delivery_execution_receipt_sha256": sha("5"),
                "hdr_grade_plan_sha256": sha("6"),
                "style_card_sha256": sha("7"),
                "grade_execution_request_sha256": sha("8"),
                "grade_execution_receipt_sha256": sha("9"),
                "visual_qc_receipt_sha256": sha("0"),
            ],
        ]
        if approval {
            workbench["approval"] = ["present": true, "approval_bundle_sha256": sha("A"), "subject_kind": "delivery_profile", "subject_sha256": sha("B")]
        }
        return workbench
    }

    // MARK: - Bridge 进程 IO 回归（大输出排空 / stderr / timeout / cancellation）

    private struct BridgeEchoResult: Decodable {
        let text: String
    }

    private func makeBridgeTestConfig(script: String, scriptName: String) throws -> (config: AppConfiguration, client: BridgeClient, tempDir: URL) {
        let tempDir = FileManager.default.temporaryDirectory.appendingPathComponent("montage-bridge-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        let scriptURL = tempDir.appendingPathComponent(scriptName)
        try script.write(to: scriptURL, atomically: true, encoding: .utf8)
        let python = ["/usr/bin/python3", "/opt/homebrew/bin/python3"].first { FileManager.default.isExecutableFile(atPath: $0) } ?? "/usr/bin/python3"
        let config = AppConfiguration(workspaceRoot: tempDir.path, pythonExecutable: python, runRoot: tempDir.appendingPathComponent("runs").path)
        return (config, BridgeClient(configuration: config, bridgePath: scriptURL.path), tempDir)
    }

    func testBridgeRequestDecodesLargeResultWithinTimeout() async throws {
        let payloadSize = 600_000
        let (_, client, tempDir) = try makeBridgeTestConfig(
            script: """
            import json, sys
            sys.stdin.readline()
            payload = "a" * \(payloadSize) + "-tail-marker"
            sys.stdout.write(json.dumps({"ok": True, "result": {"text": payload}, "error": None}) + "\\n")
            sys.stdout.flush()
            """,
            scriptName: "large_output_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let start = Date()
        let result = try await client.request("echo_large", as: BridgeEchoResult.self, timeout: 10)
        XCTAssertGreaterThanOrEqual(result.text.count, 512 * 1024, "结果应至少 512KiB")
        XCTAssertEqual(result.text.count, payloadSize + "-tail-marker".count)
        XCTAssertTrue(result.text.hasSuffix("-tail-marker"))
        XCTAssertLessThan(Date().timeIntervalSince(start), 10, "应在短合理超时内完成完整 decode")
    }

    func testBridgeStderrFloodWithNonZeroExitDoesNotDeadlock() async throws {
        let (_, client, tempDir) = try makeBridgeTestConfig(
            script: """
            import sys
            sys.stdin.readline()
            sys.stderr.write("STDERR-FLOOD-MARKER " + "e" * 200_000 + "\\n")
            sys.stderr.flush()
            sys.stdout.write("partial-output\\n")
            sys.stdout.flush()
            sys.exit(2)
            """,
            scriptName: "stderr_flood_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let start = Date()
        do {
            _ = try await client.request("boom", as: BridgeEchoResult.self, timeout: 10)
            XCTFail("应当抛出 processFailed")
        } catch let error as BridgeClientError {
            guard case .processFailed(let message) = error else {
                return XCTFail("意外错误类型：\(error)")
            }
            XCTAssertTrue(message.contains("STDERR-FLOOD-MARKER"), "错误信息应包含 stderr 内容")
            XCTAssertTrue(message.contains("2"), "错误信息应包含退出码")
        }
        XCTAssertLessThan(Date().timeIntervalSince(start), 10, "stderr 大量输出 + 非零退出不应死锁")
    }

    func testBridgeTimeoutStillAppliesAndTerminatesChild() async throws {
        let (_, client, tempDir) = try makeBridgeTestConfig(
            script: """
            import sys, time
            sys.stdin.readline()
            sys.stdout.write("started\\n")
            sys.stdout.flush()
            time.sleep(600)
            """,
            scriptName: "hang_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let start = Date()
        do {
            _ = try await client.request("hang", as: BridgeEchoResult.self, timeout: 1)
            XCTFail("应当抛出 timedOut")
        } catch let error as BridgeClientError {
            guard case .timedOut = error else {
                return XCTFail("意外错误类型：\(error)")
            }
        }
        XCTAssertLessThan(Date().timeIntervalSince(start), 10, "timeout 应快速生效并终止子进程")
    }

    func testBridgeRequestCancellationTerminatesChild() async throws {
        let (_, client, tempDir) = try makeBridgeTestConfig(
            script: """
            import sys, time
            sys.stdin.readline()
            time.sleep(600)
            """,
            scriptName: "cancel_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let task = Task { try await client.request("hang", as: BridgeEchoResult.self, timeout: 60) }
        try await Task.sleep(for: .milliseconds(500))
        task.cancel()
        do {
            _ = try await task.value
            XCTFail("应当抛出 cancelled")
        } catch let error as BridgeClientError {
            guard case .cancelled = error else {
                return XCTFail("意外错误类型：\(error)")
            }
        }
    }

}
