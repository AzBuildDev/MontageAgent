import Foundation

enum RunIdentifier {
    static func make() -> String {
        "run-" + UUID().uuidString.lowercased()
    }
}

enum EvidenceOrigin {
    static let localContractValidation = "local_contract_validation"
    static let davinciResolveProLive = "davinci_resolve_pro_live"
    static let davinciResolveLive = "davinci_resolve_live"
}

enum JSONValue: Codable, Equatable, Sendable {
    case object([String: JSONValue])
    case array([JSONValue])
    case string(String)
    case number(Double)
    case bool(Bool)
    case null

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() { self = .null; return }
        if let value = try? container.decode(Bool.self) { self = .bool(value); return }
        if let value = try? container.decode(Int.self) { self = .number(Double(value)); return }
        if let value = try? container.decode(Double.self) { self = .number(value); return }
        if let value = try? container.decode(String.self) { self = .string(value); return }
        if let value = try? container.decode([String: JSONValue].self) { self = .object(value); return }
        self = .array(try container.decode([JSONValue].self))
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .object(let value): try container.encode(value)
        case .array(let value): try container.encode(value)
        case .string(let value): try container.encode(value)
        case .number(let value): try container.encode(value)
        case .bool(let value): try container.encode(value)
        case .null: try container.encodeNil()
        }
    }
}

struct BridgeError: Codable, Equatable, Error {
    let code: String
    let message: String
}

struct BridgeEnvelope: Codable {
    let ok: Bool
    let result: JSONValue?
    let error: BridgeError?
}

struct ArtifactSummary: Codable, Equatable, Identifiable {
    var id: String { artifactKind + (artifactSHA256 ?? "pending") }
    let artifactKind: String
    let artifactSHA256: String?
    let source: String
    let state: String
    let reason: String?

    var shortSHA: String {
        guard let artifactSHA256, artifactSHA256.count >= 12 else { return "—" }
        return String(artifactSHA256.prefix(12))
    }

    enum CodingKeys: String, CodingKey {
        case artifactKind = "artifact_kind"
        case artifactSHA256 = "artifact_sha256"
        case source
        case state
        case reason
    }
}

struct StageSummary: Codable, Equatable, Identifiable {
    var id: String { status + evidenceContext }
    let status: String
    let evidenceContext: String
    let gaps: [JSONValue]
    let artifactKinds: [String]
    let artifactSummaries: [ArtifactSummary]

    enum CodingKeys: String, CodingKey {
        case status
        case evidenceContext = "evidence_context"
        case gaps
        case artifactKinds = "artifact_kinds"
        case artifactSummaries = "artifact_summaries"
    }
}

struct CandidateSetSummary: Codable, Equatable {
    let candidateSetSHA256: String
    let slotCount: Int
    let reviewRequiredSlotCount: Int
    let candidateCount: Int
    let uniqueClipCount: Int
    let uniqueSourceCount: Int
    let exploratoryOnlyCount: Int
    let automaticEligibleCount: Int

    var allSlotsRequireReview: Bool {
        slotCount > 0 && reviewRequiredSlotCount == slotCount
    }

    var requiresStrictReview: Bool {
        reviewRequiredSlotCount > 0 || exploratoryOnlyCount > 0
    }

    enum CodingKeys: String, CodingKey {
        case candidateSetSHA256 = "candidate_set_sha256"
        case slotCount = "slot_count"
        case reviewRequiredSlotCount = "review_required_slot_count"
        case candidateCount = "candidate_count"
        case uniqueClipCount = "unique_clip_count"
        case uniqueSourceCount = "unique_source_count"
        case exploratoryOnlyCount = "exploratory_only_count"
        case automaticEligibleCount = "automatic_eligible_count"
    }
}

struct RunSummary: Codable, Equatable, Identifiable {
    let runID: String
    let mode: String
    let productionProfile: String
    let executionContext: String
    let currentStage: String
    let nextAction: String
    let truthStatus: String
    let gaps: [JSONValue]
    let stages: [String: StageSummary]
    let approvalHistory: [JSONValue]
    let checkpointCount: Int
    let manifestPath: String?
    var manifestSHA256: String? = nil
    var candidateSetSummary: CandidateSetSummary? = nil
    var phase18aPreview: Phase18APreview? = nil
    var phase18aLiveStatus: Phase18ALiveStatus? = nil

    var id: String { runID }
    var approvalGate: String? {
        guard nextAction.hasPrefix("await_approval:") else { return nil }
        return String(nextAction.dropFirst("await_approval:".count))
    }
    var showsCandidateIntakeGate: Bool {
        approvalGate == "intake" && candidateSetSummary != nil
    }
    var canImportPhase17Review: Bool {
        nextAction == "attach_phase17_strict_review"
    }
    var canImportPhase18B1: Bool {
        guard nextAction == "attach_phase18b1_artifacts" else { return false }
        guard let stage = stages["audio_captions"] else { return false }
        return stage.status != "verified"
    }
    var canImportPhase18B2: Bool {
        guard nextAction == "await_live_grade_or_visual_qc" else { return false }
        guard let stage = stages["style_hdr_qc"] else { return false }
        return stage.status != "verified"
    }
    var canImportDelivery: Bool {
        guard let stage = stages["delivery"] else { return false }
        if nextAction == "attach_delivery_dry_run_artifacts" {
            return stage.artifactSummaries.isEmpty
        }
        return nextAction == "await_delivery_readback" && stage.status != "verified"
    }
    var canStartPhase18B1Live: Bool {
        executionContext == "production" && canImportPhase18B1
    }
    var canStartPhase18B2Live: Bool {
        executionContext == "production" && canImportPhase18B2
    }
    var canPreparePhase18BDelivery: Bool {
        executionContext == "production"
            && nextAction == "attach_delivery_dry_run_artifacts"
            && stages["delivery"]?.artifactSummaries.isEmpty == true
    }
    var canPreviewPhase21EBundle: Bool {
        canImportPhase18B1 || canImportPhase18B2 || canImportDelivery
    }
    var canPreparePhase18ADryRun: Bool {
        guard nextAction == "attach_phase18a_execution_artifacts" else { return false }
        guard let phase18a = stages["phase18a"] else { return false }
        return phase18a.artifactSummaries.isEmpty
    }
    var canBuildPhase18ALiveHandoff: Bool {
        guard executionContext == "production" else { return false }
        guard nextAction == "attach_phase18a_execution_artifacts" else { return false }
        return phase18aLiveStatus?.isReadyForControlledExecution == true
    }

    enum CodingKeys: String, CodingKey {
        case runID = "run_id"
        case mode
        case productionProfile = "production_profile"
        case executionContext = "execution_context"
        case currentStage = "current_stage"
        case nextAction = "next_action"
        case truthStatus = "truth_status"
        case gaps
        case stages
        case approvalHistory = "approval_history"
        case checkpointCount = "checkpoint_count"
        case manifestPath = "manifest_path"
        case manifestSHA256 = "manifest_sha256"
        case candidateSetSummary = "candidate_set_summary"
        case phase18aPreview = "phase18a_preview"
        case phase18aLiveStatus = "phase18a_live_status"
    }
}

struct ResolveTimelineSummary: Codable, Equatable {
    let timelineID: String
    let timelineName: String
    let timelineIndex: Int

    enum CodingKeys: String, CodingKey {
        case timelineID = "timeline_id"
        case timelineName = "timeline_name"
        case timelineIndex = "timeline_index"
    }
}

struct TrackCreationStep: Codable, Equatable, Identifiable {
    var id: String { trackType + "-\(trackIndex)" }
    let trackType: String
    let trackIndex: Int
    let expectedCount: Int

    enum CodingKeys: String, CodingKey {
        case trackType = "track_type"
        case trackIndex = "track_index"
        case expectedCount = "expected_count"
    }
}

struct PlannedPlacement: Codable, Equatable, Identifiable {
    var id: String { executionPlacementID }
    let executionPlacementID: String
    let slotID: String
    let mediaPoolItemID: String
    let trackIndex: Int
    let sourceStartFrame: Int
    let sourceEndFrame: Int
    let recordStartFrame: Int
    let recordEndFrame: Int
    let recordStartFrameAbsolute: Int
    let recordEndFrameAbsolute: Int

    enum CodingKeys: String, CodingKey {
        case executionPlacementID = "execution_placement_id"
        case slotID = "slot_id"
        case mediaPoolItemID = "media_pool_item_id"
        case trackIndex = "track_index"
        case sourceStartFrame = "source_start_frame"
        case sourceEndFrame = "source_end_frame"
        case recordStartFrame = "record_start_frame"
        case recordEndFrame = "record_end_frame"
        case recordStartFrameAbsolute = "record_start_frame_absolute"
        case recordEndFrameAbsolute = "record_end_frame_absolute"
    }
}

struct ResolveRequestAction: Codable, Equatable, Identifiable {
    var id: String { "\(sequence)-\(action)" }
    let sequence: Int
    let tool: String
    let action: String
    let targetTimelineID: String
    let readbackRequired: Bool

    enum CodingKeys: String, CodingKey {
        case sequence
        case tool
        case action
        case targetTimelineID = "target_timeline_id"
        case readbackRequired = "readback_required"
    }
}

struct Phase18AApprovalPolicy: Codable, Equatable, Sendable {
    let humanApprovalRequired: Bool
    let ephemeralConfirmTokenRequiredAtExecution: Bool
    let confirmTokenPersisted: Bool
    let timelineVersioningRequired: Bool

    enum CodingKeys: String, CodingKey {
        case humanApprovalRequired = "human_approval_required"
        case ephemeralConfirmTokenRequiredAtExecution = "ephemeral_confirm_token_required_at_execution"
        case confirmTokenPersisted = "confirm_token_persisted"
        case timelineVersioningRequired = "timeline_versioning_required"
    }
}

struct Phase18APreview: Codable, Equatable {
    let phaseStatus: String
    let evidenceContext: String?
    let verified: Bool?
    let requestSHA256: String
    let receiptStatus: String
    let originalTimeline: ResolveTimelineSummary
    let duplicateTimeline: ResolveTimelineSummary
    let trackCreationSteps: [TrackCreationStep]
    let plannedPlacements: [PlannedPlacement]
    let requestActions: [ResolveRequestAction]
    let postAppendPictureRepairRequired: Bool
    let approvalPolicy: Phase18AApprovalPolicy

    enum CodingKeys: String, CodingKey {
        case phaseStatus = "phase_status"
        case evidenceContext = "evidence_context"
        case verified
        case requestSHA256 = "request_sha256"
        case receiptStatus = "receipt_status"
        case originalTimeline = "original_timeline"
        case duplicateTimeline = "duplicate_timeline"
        case trackCreationSteps = "track_creation_steps"
        case plannedPlacements = "planned_placements"
        case requestActions = "request_actions"
        case postAppendPictureRepairRequired = "post_append_picture_repair_required"
        case approvalPolicy = "approval_policy"
    }
}

struct Phase18ALiveStatus: Codable, Equatable {
    let executionContext: String
    let receiptStatus: String
    let phaseStatus: String
    let evidenceContext: String
    let verified: Bool
    let readyForControlledExecution: Bool
    let manifestSHA256: String?
    let requestSHA256: String?
    let liveState: String
    let originalTimelineID: String?
    let originalTimelineName: String?
    let duplicateTimelineID: String?
    let duplicateTimelineName: String?
    let requiresExplicitHumanConfirmation: Bool?
    let ephemeralConfirmTokenRequired: Bool?
    let confirmTokenPersisted: Bool?
    let liveExecutor: String?

    var isReadyForControlledExecution: Bool {
        liveState == "ready_for_controlled_execution" && readyForControlledExecution && !verified
    }
    var isExecutedVerified: Bool {
        liveState == "executed_verified" && verified
    }

    enum CodingKeys: String, CodingKey {
        case executionContext = "execution_context"
        case receiptStatus = "receipt_status"
        case phaseStatus = "phase_status"
        case evidenceContext = "evidence_context"
        case verified
        case readyForControlledExecution = "ready_for_controlled_execution"
        case manifestSHA256 = "manifest_sha256"
        case requestSHA256 = "request_sha256"
        case liveState = "live_state"
        case originalTimelineID = "original_timeline_id"
        case originalTimelineName = "original_timeline_name"
        case duplicateTimelineID = "duplicate_timeline_id"
        case duplicateTimelineName = "duplicate_timeline_name"
        case requiresExplicitHumanConfirmation = "requires_explicit_human_confirmation"
        case ephemeralConfirmTokenRequired = "ephemeral_confirm_token_required"
        case confirmTokenPersisted = "confirm_token_persisted"
        case liveExecutor = "live_executor"
    }
}

struct Phase18ALiveRequestStep: Codable, Equatable, Identifiable, Sendable {
    var id: String { "\(sequence)-\(tool)-\(action)" }
    let sequence: Int
    let tool: String
    let action: String
    let targetTimelineID: String
    let params: JSONValue?
    let expectedReadback: JSONValue?
    let readbackRequired: Bool

    enum CodingKeys: String, CodingKey {
        case sequence
        case tool
        case action
        case targetTimelineID = "target_timeline_id"
        case params
        case expectedReadback = "expected_readback"
        case readbackRequired = "readback_required"
    }
}

struct Phase18ALiveHandoff: Codable, Equatable, Identifiable, Sendable {
    let schemaVersion: Int
    let kind: String
    let runID: String
    let manifestSHA256: String
    let executionContext: String
    let useContext: String
    let resolveMediaInventorySHA256: String
    let boundResolveEditPlanSHA256: String
    let resolveExecutionRequestSHA256: String
    let resolveExecutionReceiptSHA256: String
    let originalTimelineID: String
    let originalTimelineName: String
    let duplicateTimelineID: String
    let duplicateTimelineName: String
    let requestSteps: [Phase18ALiveRequestStep]
    let approvalPolicy: Phase18AApprovalPolicy
    let requiresExplicitHumanConfirmation: Bool
    let ephemeralConfirmTokenRequired: Bool
    let confirmTokenPersisted: Bool
    let liveExecutor: String

    var id: String { resolveExecutionRequestSHA256 }

    // Sorted-key JSON for copy/paste reference. This is JSONEncoder output and is
    // not byte-identical to the bridge's canonical encoding; no self-hash depends on it.
    var sortedJSONString: String? {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        guard let data = try? encoder.encode(self) else { return nil }
        return String(data: data, encoding: .utf8)
    }

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case kind
        case runID = "run_id"
        case manifestSHA256 = "manifest_sha256"
        case executionContext = "execution_context"
        case useContext = "use_context"
        case resolveMediaInventorySHA256 = "resolve_media_inventory_sha256"
        case boundResolveEditPlanSHA256 = "bound_resolve_edit_plan_sha256"
        case resolveExecutionRequestSHA256 = "resolve_execution_request_sha256"
        case resolveExecutionReceiptSHA256 = "resolve_execution_receipt_sha256"
        case originalTimelineID = "original_timeline_id"
        case originalTimelineName = "original_timeline_name"
        case duplicateTimelineID = "duplicate_timeline_id"
        case duplicateTimelineName = "duplicate_timeline_name"
        case requestSteps = "request_steps"
        case approvalPolicy = "approval_policy"
        case requiresExplicitHumanConfirmation = "requires_explicit_human_confirmation"
        case ephemeralConfirmTokenRequired = "ephemeral_confirm_token_required"
        case confirmTokenPersisted = "confirm_token_persisted"
        case liveExecutor = "live_executor"
    }
}

struct Phase18ALiveHandoffResponse: Codable {
    let handoff: Phase18ALiveHandoff
    let summary: RunSummary
}

/// `montage_build_phase18a_live_handoff` tool_result 提取的非可信最小投影。
/// 它只用于触发 App 的 canonical Bridge readback；request_steps 绝不从该
/// 投影进入执行守卫。
struct Phase18ALiveHandoffProjection: Equatable, Sendable {
    let runID: String
    let manifestSHA256: String
    let resolveExecutionRequestSHA256: String

    var passesValidation: Bool {
        MontageRunProjection.isValidRunID(runID)
            && MontageContextSnapshot.isValidSHA256(manifestSHA256)
            && MontageContextSnapshot.isValidSHA256(resolveExecutionRequestSHA256)
    }
}

// MARK: - Phase 18A live bootstrap / duplicate handshake

struct Phase18ABootstrapRequestStep: Codable, Equatable, Identifiable, Sendable {
    var id: String { "\(sequence)-\(tool)-\(action)" }
    let sequence: Int
    let tool: String
    let action: String
    let targetTimelineID: String?
    let params: JSONValue
    let readbackRequired: Bool

    enum CodingKeys: String, CodingKey {
        case sequence
        case tool
        case action
        case targetTimelineID = "target_timeline_id"
        case params
        case readbackRequired = "readback_required"
    }
}

struct Phase18ABootstrapHandoff: Codable, Equatable, Identifiable, Sendable {
    let schemaVersion: Int
    let kind: String
    let runID: String
    let manifestSHA256: String
    let executionContext: String
    let planID: String
    let requestSteps: [Phase18ABootstrapRequestStep]
    let approvalPolicy: Phase18AApprovalPolicy
    let requiresExplicitHumanConfirmation: Bool
    let liveExecutor: String

    var id: String { "\(runID)-\(manifestSHA256)-bootstrap" }

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case kind
        case runID = "run_id"
        case manifestSHA256 = "manifest_sha256"
        case executionContext = "execution_context"
        case planID = "plan_id"
        case requestSteps = "request_steps"
        case approvalPolicy = "approval_policy"
        case requiresExplicitHumanConfirmation = "requires_explicit_human_confirmation"
        case liveExecutor = "live_executor"
    }
}

struct Phase18ADuplicateIntent: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let requestKind: String
    let status: String
    let planID: String
    let originalTimelineID: String
    let originalTimelineName: String
    let requestedDuplicateName: String
    let steps: [Phase18ALiveRequestStep]
    let resolveExecutionRequestSHA256: String

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case requestKind = "request_kind"
        case status
        case planID = "plan_id"
        case originalTimelineID = "original_timeline_id"
        case originalTimelineName = "original_timeline_name"
        case requestedDuplicateName = "requested_duplicate_name"
        case steps
        case resolveExecutionRequestSHA256 = "resolve_execution_request_sha256"
    }
}

struct Phase18ATimelineSnapshot: Codable, Equatable, Sendable {
    let timelineID: String
    let timelineName: String
    let timelineIndex: Int
    let timelineStartFrame: Int
    let tracks: JSONValue
    let snapshotSHA256: String

    enum CodingKeys: String, CodingKey {
        case timelineID = "timeline_id"
        case timelineName = "timeline_name"
        case timelineIndex = "timeline_index"
        case timelineStartFrame = "timeline_start_frame"
        case tracks
        case snapshotSHA256 = "snapshot_sha256"
    }
}

struct Phase18AResolveProject: Codable, Equatable, Sendable {
    let projectID: String
    let projectName: String

    enum CodingKeys: String, CodingKey {
        case projectID = "project_id"
        case projectName = "project_name"
    }
}

struct Phase18ADuplicateHandoff: Codable, Equatable, Identifiable, Sendable {
    let schemaVersion: Int
    let kind: String
    let runID: String
    let manifestSHA256: String
    let executionContext: String
    let planID: String
    let project: Phase18AResolveProject
    let originalTimeline: Phase18ATimelineSnapshot
    let duplicateIntent: Phase18ADuplicateIntent
    let requestSteps: [Phase18ABootstrapRequestStep]
    let approvalPolicy: Phase18AApprovalPolicy
    let requiresExplicitHumanConfirmation: Bool
    let liveExecutor: String

    var id: String { duplicateIntent.resolveExecutionRequestSHA256 }

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case kind
        case runID = "run_id"
        case manifestSHA256 = "manifest_sha256"
        case executionContext = "execution_context"
        case planID = "plan_id"
        case project
        case originalTimeline = "original_timeline"
        case duplicateIntent = "duplicate_intent"
        case requestSteps = "request_steps"
        case approvalPolicy = "approval_policy"
        case requiresExplicitHumanConfirmation = "requires_explicit_human_confirmation"
        case liveExecutor = "live_executor"
    }
}

enum Phase18ABootstrapDirective: Equatable, Sendable {
    case bootstrap(Phase18ABootstrapHandoff)
    case duplicate(Phase18ADuplicateHandoff)

    var runID: String {
        switch self {
        case .bootstrap(let handoff): handoff.runID
        case .duplicate(let handoff): handoff.runID
        }
    }

    var manifestSHA256: String {
        switch self {
        case .bootstrap(let handoff): handoff.manifestSHA256
        case .duplicate(let handoff): handoff.manifestSHA256
        }
    }
}

struct Phase18ABootstrapHandoffResponse: Codable, Equatable {
    let handoff: Phase18ABootstrapHandoff
    let summary: RunSummary
}

struct Phase18ADuplicateHandoffResponse: Codable, Equatable {
    let handoff: Phase18ADuplicateHandoff
    let summary: RunSummary
}

struct Phase18ABootstrapStepResult: Codable, Equatable, Sendable {
    let sequence: Int
    let tool: String
    let action: String
    let result: JSONValue
}

struct Phase18ABootstrapExecutionResult: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let handoff: Phase18ABootstrapHandoff
    let results: [Phase18ABootstrapStepResult]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case handoff
        case results
    }
}

struct Phase18ADuplicateExecutionResult: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let handoff: Phase18ADuplicateHandoff
    let results: [Phase18ABootstrapStepResult]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case handoff
        case results
    }
}

enum Phase18ABootstrapCompletion: Equatable, Sendable {
    case preflight(Phase18ABootstrapExecutionResult)
    case duplicate(Phase18ADuplicateExecutionResult)
}

/// Agent tool_result only triggers an App-owned canonical Bridge readback.
struct Phase18ABootstrapHandoffProjection: Equatable, Sendable {
    let runID: String
    let manifestSHA256: String
    let planID: String

    var passesValidation: Bool {
        MontageRunProjection.isValidRunID(runID)
            && MontageContextSnapshot.isValidSHA256(manifestSHA256)
            && !planID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && !planID.unicodeScalars.contains("\0")
    }
}

// MARK: - Phase 21D: Phase 17 review workbench preview

struct Phase17ReviewWorkbenchResponse: Codable, Equatable {
    let reviewWorkbench: Phase17ReviewWorkbench
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case reviewWorkbench = "review_workbench"
        case summary
    }
}

enum Phase17BatchSizeRule: Equatable {
    case compliant
    case empty
    case tooSmall(Int)
    case tooLarge(Int)
}

struct Phase17ReviewWorkbench: Codable, Equatable {
    let bundleSHA256: String
    let batchID: String
    let batchSize: Int
    let isTailBatch: Bool
    let candidateReviewTargetSHA256: String
    let importReady: Bool
    let acceptedCount: Int
    let rejectedCount: Int
    let blockingGapCount: Int
    let deterministicEditPlanSHA256: String
    let phase17HandoffSHA256: String
    let candidates: [Phase17ReviewCandidate]
    let batches: [Phase17ReviewBatch]?

    var shortBundleSHA: String { Self.short(bundleSHA256) }
    var shortPlanSHA: String { Self.short(deterministicEditPlanSHA256) }
    var shortHandoffSHA: String { Self.short(phase17HandoffSHA256) }
    var shortTargetSHA: String { Self.short(candidateReviewTargetSHA256) }
    var displayBatches: [Phase17ReviewBatch] {
        if let batches, !batches.isEmpty { return batches }
        return [Phase17ReviewBatch(batchID: batchID, batchSize: batchSize, isTailBatch: isTailBatch, candidateReviewTargetSHA256: candidateReviewTargetSHA256, candidates: candidates)]
    }

    var batchSizeRule: Phase17BatchSizeRule {
        let count = candidates.count
        if count == 0 { return .empty }
        if count > 15 { return .tooLarge(count) }
        if isTailBatch { return .compliant }
        return count < 8 ? .tooSmall(count) : .compliant
    }

    private static func short(_ value: String) -> String {
        value.count >= 12 ? String(value.prefix(12)) : "—"
    }

    enum CodingKeys: String, CodingKey {
        case bundleSHA256 = "bundle_sha256"
        case batchID = "batch_id"
        case batchSize = "batch_size"
        case isTailBatch = "is_tail_batch"
        case candidateReviewTargetSHA256 = "candidate_review_target_sha256"
        case importReady = "import_ready"
        case acceptedCount = "accepted_count"
        case rejectedCount = "rejected_count"
        case blockingGapCount = "blocking_gap_count"
        case deterministicEditPlanSHA256 = "deterministic_edit_plan_sha256"
        case phase17HandoffSHA256 = "phase17_handoff_sha256"
        case candidates
        case batches
    }
}

struct Phase17ReviewBatch: Codable, Equatable, Identifiable {
    var id: String { batchID }
    let batchID: String
    let batchSize: Int
    let isTailBatch: Bool
    let candidateReviewTargetSHA256: String
    let candidates: [Phase17ReviewCandidate]

    var batchSizeRule: Phase17BatchSizeRule {
        let count = candidates.count
        if count == 0 { return .empty }
        if count > 15 { return .tooLarge(count) }
        if isTailBatch { return .compliant }
        return count < 8 ? .tooSmall(count) : .compliant
    }

    enum CodingKeys: String, CodingKey {
        case batchID = "batch_id"
        case batchSize = "batch_size"
        case isTailBatch = "is_tail_batch"
        case candidateReviewTargetSHA256 = "candidate_review_target_sha256"
        case candidates
    }
}

// MARK: - Candidate review batch plan (read-only)

struct CandidateReviewPlanResponse: Codable, Equatable {
    let candidateReviewPlan: CandidateReviewPlan
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case candidateReviewPlan = "candidate_review_plan"
        case summary
    }
}

struct CandidateReviewPlan: Codable, Equatable {
    let schemaVersion: Int
    let totalCandidates: Int
    let batchCount: Int
    let coverage: [CandidateReviewCoverage]
    let batches: [CandidateReviewPlanBatch]

    var hasBlockingGaps: Bool { coverage.contains { $0.status == "blocking_gap" } }

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case totalCandidates = "total_candidates"
        case batchCount = "batch_count"
        case coverage
        case batches
    }
}

struct CandidateReviewCoverage: Codable, Equatable, Identifiable {
    var id: String { slotID }
    let slotID: String
    let required: Bool
    let candidateCount: Int
    let status: String

    enum CodingKeys: String, CodingKey {
        case slotID = "slot_id"
        case required
        case candidateCount = "candidate_count"
        case status
    }
}

struct CandidateReviewPlanBatch: Codable, Equatable, Identifiable {
    var id: String { batchID }
    let batchID: String
    let batchSize: Int
    let isTailBatch: Bool
    let candidateReviewTargetSHA256: String
    let targets: [CandidateReviewPlanTarget]

    enum CodingKeys: String, CodingKey {
        case batchID = "batch_id"
        case batchSize = "batch_size"
        case isTailBatch = "is_tail_batch"
        case candidateReviewTargetSHA256 = "candidate_review_target_sha256"
        case targets
    }
}

struct CandidateReviewPlanTarget: Codable, Equatable, Identifiable {
    var id: String { candidateID }
    let candidateID: String
    let slotID: String
    let candidateSetRank: Int
    let candidateTier: String
    let relativePath: String
    let sourceStartSeconds: Double
    let sourceEndSeconds: Double

    enum CodingKeys: String, CodingKey {
        case candidateID = "candidate_id"
        case slotID = "slot_id"
        case candidateSetRank = "candidate_set_rank"
        case candidateTier = "candidate_tier"
        case relativePath = "relative_path"
        case sourceStartSeconds = "source_start_seconds"
        case sourceEndSeconds = "source_end_seconds"
    }
}

struct Phase17ReviewCandidate: Codable, Equatable, Identifiable {
    var id: String { candidateID }
    let candidateID: String
    let slotID: String
    let rank: Int
    let tier: String
    let relativePath: String
    let candidateSourceStart: Double
    let candidateSourceEnd: Double
    let acceptedSourceStart: Double?
    let acceptedSourceEnd: Double?
    let acceptedFrameIndices: [Int]?
    let resultStatus: String
    let reason: String?
    let reviewer: String?
    let slotReasoning: String?
    let transitionNotes: String?
    let quality: Phase17QualitySummary?
    let frameManifestSHA: String?
    let frameOrigin: String?
    let useContext: String?
    let resolveBinding: Phase17ResolveBinding?
    let frames: [Phase17ReviewFrame]
    let shots: [Phase17ReviewShot]

    var isAccepted: Bool { resultStatus == "accepted" }
    var isRejectedOrGap: Bool { resultStatus == "rejected" || resultStatus == "blocking_gap" }

    enum CodingKeys: String, CodingKey {
        case candidateID = "candidate_id"
        case slotID = "slot_id"
        case rank
        case tier
        case relativePath = "relative_path"
        case candidateSourceStart = "candidate_source_start"
        case candidateSourceEnd = "candidate_source_end"
        case acceptedSourceStart = "accepted_source_start"
        case acceptedSourceEnd = "accepted_source_end"
        case acceptedFrameIndices = "accepted_frame_indices"
        case resultStatus = "result_status"
        case reason
        case reviewer
        case slotReasoning = "slot_reasoning"
        case transitionNotes = "transition_notes"
        case quality
        case frameManifestSHA = "frame_manifest_sha"
        case frameOrigin = "frame_origin"
        case useContext = "use_context"
        case resolveBinding = "resolve_binding"
        case frames
        case shots
    }
}

struct Phase17QualitySummary: Codable, Equatable {
    let status: String
    let passed: Bool
    let qualityArtifactSHA256: String

    enum CodingKeys: String, CodingKey {
        case status
        case passed
        case qualityArtifactSHA256 = "quality_artifact_sha256"
    }
}

struct Phase17ResolveBinding: Codable, Equatable {
    let duplicateTimelineID: String
    let timelineItemID: String
    let pictureRepairMarkerID: String
    let pictureRepairReceiptSHA256: String

    enum CodingKeys: String, CodingKey {
        case duplicateTimelineID = "duplicate_timeline_id"
        case timelineItemID = "timeline_item_id"
        case pictureRepairMarkerID = "picture_repair_marker_id"
        case pictureRepairReceiptSHA256 = "picture_repair_receipt_sha256"
    }
}

struct Phase17ReviewFrame: Codable, Equatable, Identifiable {
    var id: Int { index }
    let index: Int
    let timeSeconds: Double
    let absolutePath: String
    let bytesSHA256: String
    let read: Bool
    let observation: String
    let acceptedInResult: Bool

    enum CodingKeys: String, CodingKey {
        case index
        case timeSeconds = "time_seconds"
        case absolutePath = "absolute_path"
        case bytesSHA256 = "bytes_sha256"
        case read
        case observation
        case acceptedInResult = "accepted_in_result"
    }
}

struct Phase17ReviewShot: Codable, Equatable, Identifiable {
    var id: String { shotID }
    let shotID: String
    let frameIndices: [Int]
    let subject: String
    let action: String
    let timing: String
    let composition: String
    let movement: String
    let lighting: String
    let qualityControl: String
    let editorialUse: String

    enum CodingKeys: String, CodingKey {
        case shotID = "shot_id"
        case frameIndices = "frame_indices"
        case subject
        case action
        case timing
        case composition
        case movement
        case lighting
        case qualityControl = "quality_control"
        case editorialUse = "editorial_use"
    }
}

struct RunListResult: Codable {
    let runRoot: String
    let runs: [RunRecord]

    enum CodingKeys: String, CodingKey {
        case runRoot = "run_root"
        case runs
    }
}

enum RunRecord: Codable, Identifiable {
    case valid(RunSummary)
    case invalid(InvalidRun)

    var id: String {
        switch self { case .valid(let value): return value.runID; case .invalid(let value): return value.runID }
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        let object = try container.decode([String: JSONValue].self)
        if object["valid"] == .bool(false) {
            self = .invalid(try container.decode(InvalidRun.self))
        } else {
            self = .valid(try container.decode(RunSummary.self))
        }
    }

    func encode(to encoder: Encoder) throws {
        switch self { case .valid(let value): try value.encode(to: encoder); case .invalid(let value): try value.encode(to: encoder) }
    }
}

struct InvalidRun: Codable {
    let valid: Bool
    let runID: String
    let manifestPath: String
    let error: BridgeError

    enum CodingKeys: String, CodingKey {
        case valid
        case runID = "run_id"
        case manifestPath = "manifest_path"
        case error
    }
}

struct Capabilities: Codable {
    let bridgeVersion: String
    let workspaceRoot: String
    let defaultRunRoot: String
    let commands: [String]
    let modes: [String]
    let profiles: [String]
    let liveResolve: Bool
    let cloud: Bool
    let localVision: LocalVisionStatus?

    enum CodingKeys: String, CodingKey {
        case bridgeVersion = "bridge_version"
        case workspaceRoot = "workspace_root"
        case defaultRunRoot = "default_run_root"
        case commands
        case modes
        case profiles
        case liveResolve = "live_resolve"
        case cloud
        case localVision = "local_vision"
    }
}

struct LocalVisionStatus: Codable, Equatable, Sendable {
    let provider: String
    let available: Bool
    let localOnly: Bool
    let modelID: String
    let modelRevision: String
    let cacheReady: Bool
    let mlxVLMVersion: String?
    let reviewerModelID: String
    let reviewerModelRevision: String
    let reviewerCacheReady: Bool
    let error: String?

    enum CodingKeys: String, CodingKey {
        case provider
        case available
        case localOnly = "local_only"
        case modelID = "model_id"
        case modelRevision = "model_revision"
        case cacheReady = "cache_ready"
        case mlxVLMVersion = "mlx_vlm_version"
        case reviewerModelID = "reviewer_model_id"
        case reviewerModelRevision = "reviewer_model_revision"
        case reviewerCacheReady = "reviewer_cache_ready"
        case error
    }
}

enum AppConfigurationError: LocalizedError {
    case relativePath(String)
    case missingPath(String)
    case notDirectory(String)

    var errorDescription: String? {
        switch self {
        case .relativePath(let label): return "\(label) 必须是绝对路径"
        case .missingPath(let label): return "\(label) 不存在"
        case .notDirectory(let label): return "\(label) 不是目录"
        }
    }
}

struct AppConfiguration: Equatable {
    var workspaceRoot: String
    var pythonExecutable: String
    var runRoot: String
    var claudeExecutable: String

    init(
        workspaceRoot: String,
        pythonExecutable: String,
        runRoot: String,
        claudeExecutable: String = ClaudeSessionConfiguration.defaultExecutable()
    ) {
        self.workspaceRoot = workspaceRoot
        self.pythonExecutable = pythonExecutable
        self.runRoot = runRoot
        self.claudeExecutable = claudeExecutable
    }

    func validated() throws -> AppConfiguration {
        for (label, value) in [("工作区", workspaceRoot), ("Python", pythonExecutable), ("运行根目录", runRoot), ("Claude CLI", claudeExecutable)] {
            guard value.hasPrefix("/") else { throw AppConfigurationError.relativePath(label) }
        }
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: workspaceRoot, isDirectory: &isDirectory) else { throw AppConfigurationError.missingPath("工作区") }
        guard isDirectory.boolValue else { throw AppConfigurationError.notDirectory("工作区") }
        return self
    }
}

// MARK: - Phase 21E: Phase 18B1 bundle preview (audio captions / finishing)

enum Phase21EBundleKind: String, CaseIterable, Sendable {
    case phase18B1
    case phase18B2
    case delivery

    var gateActions: Set<String> {
        switch self {
        case .phase18B1: return ["attach_phase18b1_artifacts"]
        case .phase18B2: return ["await_live_grade_or_visual_qc"]
        case .delivery: return ["attach_delivery_dry_run_artifacts", "await_delivery_readback"]
        }
    }

    var gateAction: String { gateActions.sorted().first! }

    var previewCommand: String {
        switch self {
        case .phase18B1: return "preview_phase18b1_bundle"
        case .phase18B2: return "preview_phase18b2_bundle"
        case .delivery: return "preview_delivery_bundle"
        }
    }

    var importCommand: String {
        switch self {
        case .phase18B1: return "import_phase18b1_bundle"
        case .phase18B2: return "import_phase18b2_bundle"
        case .delivery: return "import_delivery_bundle"
        }
    }
}

// MARK: - App-owned Phase18B live workflow

struct Phase18BHandoffResponse: Codable, Equatable {
    let handoffPath: String
    let directive: Phase18BExecutionDirective
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case handoffPath = "handoff_path"
        case directive, summary
    }
}

struct Phase18BVisualJobResponse: Codable, Equatable {
    let status: String
    let workspacePath: String
    let job: JSONValue
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case status
        case workspacePath = "workspace_path"
        case job, summary
    }
}

struct Phase18BDeliveryProfileResponse: Codable, Equatable {
    let subjectPath: String
    let subjectSHA256: String
    let profile: JSONValue
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case subjectPath = "subject_path"
        case subjectSHA256 = "subject_sha256"
        case profile, summary
    }
}

struct Phase18B1LiveCompletionResponse: Decodable {
    let status: String
    let bundlePath: String
    let preview: Phase18B1Workbench

    enum CodingKeys: String, CodingKey {
        case status
        case bundlePath = "bundle_path"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        status = try container.decode(String.self, forKey: .status)
        bundlePath = try container.decode(String.self, forKey: .bundlePath)
        preview = try Phase18B1Workbench(from: decoder)
    }
}

struct Phase18B2LiveCompletionResponse: Decodable {
    let status: String
    let bundlePath: String
    let preview: Phase18B2Workbench

    enum CodingKeys: String, CodingKey {
        case status
        case bundlePath = "bundle_path"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        status = try container.decode(String.self, forKey: .status)
        bundlePath = try container.decode(String.self, forKey: .bundlePath)
        preview = try Phase18B2Workbench(from: decoder)
    }
}

struct Phase18BDeliveryLiveCompletionResponse: Decodable {
    let status: String
    let bundlePath: String
    let outputFiles: [JSONValue]
    let preview: DeliveryWorkbench

    enum CodingKeys: String, CodingKey {
        case status
        case bundlePath = "bundle_path"
        case outputFiles = "output_files"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        status = try container.decode(String.self, forKey: .status)
        bundlePath = try container.decode(String.self, forKey: .bundlePath)
        outputFiles = try container.decode([JSONValue].self, forKey: .outputFiles)
        preview = try DeliveryWorkbench(from: decoder)
    }
}

enum Phase18BWorkflowPhase: String, Equatable, Sendable {
    case idle
    case resolveReview = "resolve_review"
    case resolvePrepare = "resolve_prepare"
    case resolveGrade = "resolve_grade"
    case qwenGeneration = "qwen_generation"
    case gemmaBlindReview = "gemma_blind_review"
    case importing
    case deliveryApproval = "delivery_approval"
    case resolveDelivery = "resolve_delivery"
    case previewReady = "preview_ready"
    case failed
    case cancelled
}

struct Phase18BWorkflowState: Equatable, Sendable {
    var phase: Phase18BWorkflowPhase = .idle
    var runID: String?
    var kind: String?
    var message: String?
    var completedItems = 0
    var totalItems = 0
    var subjectSHA256: String?
    var subjectPath: String?
    var handoffPath: String?
    var workspacePath: String?
    var bundlePath: String?

    var isRunning: Bool {
        switch phase {
        case .resolveReview, .resolvePrepare, .resolveGrade, .qwenGeneration,
             .gemmaBlindReview, .importing, .resolveDelivery:
            return true
        case .idle, .deliveryApproval, .previewReady, .failed, .cancelled:
            return false
        }
    }
}

struct Phase18B1Workbench: Codable, Equatable, Identifiable {
    var id: String { bundleSHA256 }
    /// The run summary the bridge projected the preview for; the preview stays
    /// bound to that run and is cleared on run/action switches.
    let summary: RunSummary
    let kind: String
    let bundleSHA256: String
    let importReady: Bool
    let resultingStageStatus: String
    let receiptStatus: String
    let executionMode: String
    let resultingManifestSHA256: String
    let evidence: B1AudioEvidenceSummary
    let caption: B1CaptionPlanSummary?
    let finishing: B1FinishingPlanSummary?
    let approval: B1ApprovalSummary?
    let request: B1ExecutionRequestSummary
    let receipt: B1ExecutionReceiptSummary

    var shortBundleSHA: String { Self.short(bundleSHA256) }
    var shortManifestSHA: String { Self.short(resultingManifestSHA256) }
    /// Verified only when the live Resolve execution path produced the receipt.
    var receiptVerifiedFromLiveResolve: Bool {
        ["applied_verified", "reviewed_no_change_verified"].contains(receiptStatus)
            && receipt.evidenceOrigin == EvidenceOrigin.davinciResolveProLive
    }
    /// Verified status claimed without live-origin evidence: must warn in red.
    var receiptVerifiedOriginMismatch: Bool {
        ["applied_verified", "reviewed_no_change_verified"].contains(receiptStatus)
            && receipt.evidenceOrigin != EvidenceOrigin.davinciResolveProLive
    }

    private static func short(_ value: String) -> String {
        value.count >= 12 ? String(value.prefix(12)) : "—"
    }

    enum CodingKeys: String, CodingKey {
        case summary
        case workbench
    }

    enum WorkbenchKeys: String, CodingKey {
        case kind
        case bundleSHA256 = "bundle_sha256"
        case importReady = "import_ready"
        case resultingStageStatus = "resulting_stage_status"
        case receiptStatus = "receipt_status"
        case executionMode = "execution_mode"
        case resultingManifestSHA256 = "resulting_manifest_sha256"
        case evidence
        case caption
        case finishing
        case approval
        case request
        case receipt
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        summary = try container.decode(RunSummary.self, forKey: .summary)
        let nested = try container.nestedContainer(keyedBy: WorkbenchKeys.self, forKey: .workbench)
        kind = try nested.decode(String.self, forKey: .kind)
        bundleSHA256 = try nested.decode(String.self, forKey: .bundleSHA256)
        importReady = try nested.decode(Bool.self, forKey: .importReady)
        resultingStageStatus = try nested.decode(String.self, forKey: .resultingStageStatus)
        receiptStatus = try nested.decode(String.self, forKey: .receiptStatus)
        executionMode = try nested.decode(String.self, forKey: .executionMode)
        resultingManifestSHA256 = try nested.decode(String.self, forKey: .resultingManifestSHA256)
        evidence = try nested.decode(B1AudioEvidenceSummary.self, forKey: .evidence)
        caption = try nested.decodeIfPresent(B1CaptionPlanSummary.self, forKey: .caption)
        finishing = try nested.decodeIfPresent(B1FinishingPlanSummary.self, forKey: .finishing)
        approval = try nested.decodeIfPresent(B1ApprovalSummary.self, forKey: .approval)
        request = try nested.decode(B1ExecutionRequestSummary.self, forKey: .request)
        receipt = try nested.decode(B1ExecutionReceiptSummary.self, forKey: .receipt)
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(summary, forKey: .summary)
        var nested = container.nestedContainer(keyedBy: WorkbenchKeys.self, forKey: .workbench)
        try nested.encode(kind, forKey: .kind)
        try nested.encode(bundleSHA256, forKey: .bundleSHA256)
        try nested.encode(importReady, forKey: .importReady)
        try nested.encode(resultingStageStatus, forKey: .resultingStageStatus)
        try nested.encode(receiptStatus, forKey: .receiptStatus)
        try nested.encode(executionMode, forKey: .executionMode)
        try nested.encode(resultingManifestSHA256, forKey: .resultingManifestSHA256)
        try nested.encode(evidence, forKey: .evidence)
        try nested.encodeIfPresent(caption, forKey: .caption)
        try nested.encodeIfPresent(finishing, forKey: .finishing)
        try nested.encodeIfPresent(approval, forKey: .approval)
        try nested.encode(request, forKey: .request)
        try nested.encode(receipt, forKey: .receipt)
    }
}

struct B1AudioEvidenceSummary: Codable, Equatable {
    let audioEvidenceManifestSHA256: String
    let origin: String
    let reviewStatus: String
    let heardAudio: Bool
    let language: String?
    let timeline: B1TimelineRangeSummary
    let cueCount: Int

    enum CodingKeys: String, CodingKey {
        case audioEvidenceManifestSHA256 = "audio_evidence_manifest_sha256"
        case origin
        case reviewStatus = "review_status"
        case heardAudio = "heard_audio"
        case language
        case timeline
        case cueCount = "cue_count"
    }
}

struct B1TimelineRangeSummary: Codable, Equatable {
    let fps: B1FPSSummary
    let startFrame: Int
    let endFrame: Int

    enum CodingKeys: String, CodingKey {
        case fps
        case startFrame = "start_frame"
        case endFrame = "end_frame"
    }
}

struct B1FPSSummary: Codable, Equatable {
    let numerator: Int
    let denominator: Int
}

struct B1CaptionPlanSummary: Codable, Equatable {
    let captionPlanSHA256: String
    let format: String
    let profile: String
    let style: B1CaptionStyleSummary
    let safeArea: B1SafeAreaSummary
    let lineBreakPolicy: B1LineBreakPolicySummary
    let cues: [B1CaptionCueSummary]

    enum CodingKeys: String, CodingKey {
        case captionPlanSHA256 = "caption_plan_sha256"
        case format
        case profile
        case style
        case safeArea = "safe_area"
        case lineBreakPolicy = "line_break_policy"
        case cues
    }
}

struct B1CaptionStyleSummary: Codable, Equatable {
    let name: String
    let fontFamily: String
    let fontSize: Double
    let color: String

    enum CodingKeys: String, CodingKey {
        case name
        case fontFamily = "font_family"
        case fontSize = "font_size"
        case color
    }
}

struct B1SafeAreaSummary: Codable, Equatable {
    let left: Double
    let right: Double
    let top: Double
    let bottom: Double
}

struct B1LineBreakPolicySummary: Codable, Equatable {
    let mode: String
    let maxLines: Int
    let maxCharsPerLine: Int

    enum CodingKeys: String, CodingKey {
        case mode
        case maxLines = "max_lines"
        case maxCharsPerLine = "max_chars_per_line"
    }
}

struct B1CaptionCueSummary: Codable, Equatable, Identifiable {
    var id: String { cueID }
    let cueID: String
    let order: Int
    let start: Int
    let end: Int
    let text: String
    let textSHA: String

    enum CodingKeys: String, CodingKey {
        case cueID = "cue_id"
        case order
        case start
        case end
        case text
        case textSHA = "text_sha"
    }
}

struct B1FinishingPlanSummary: Codable, Equatable {
    let audioFinishingPlanSHA256: String
    let status: String
    let profile: String
    let targets: [B1FinishingTargetSummary]
    let operations: [B1FinishingOperationSummary]
    let measurement: B1MeasurementSummary?
    let loudnessTarget: JSONValue?
    let peakTarget: JSONValue?

    enum CodingKeys: String, CodingKey {
        case audioFinishingPlanSHA256 = "audio_finishing_plan_sha256"
        case status
        case profile
        case targets
        case operations
        case measurement
        case loudnessTarget = "loudness_target"
        case peakTarget = "peak_target"
    }
}

struct B1FinishingTargetSummary: Codable, Equatable, Identifiable {
    var id: String { "\(trackType)-\(trackIndex)-\(itemIndex)" }
    let trackType: String
    let trackIndex: Int
    let itemIndex: Int
    let timelineItemID: String
    let mediaPoolItemID: String

    enum CodingKeys: String, CodingKey {
        case trackType = "track_type"
        case trackIndex = "track_index"
        case itemIndex = "item_index"
        case timelineItemID = "timeline_item_id"
        case mediaPoolItemID = "media_pool_item_id"
    }
}

struct B1FinishingOperationSummary: Codable, Equatable, Identifiable {
    var id: String { timelineItemID + "-" + String(describing: properties) }
    let timelineItemID: String
    let properties: JSONValue

    enum CodingKeys: String, CodingKey {
        case timelineItemID = "timeline_item_id"
        case properties
    }
}

struct B1MeasurementSummary: Codable, Equatable {
    let measurementSHA256: String
    let rawReportSHA256: String
    let loudness: JSONValue?
    let peak: JSONValue?

    enum CodingKeys: String, CodingKey {
        case measurementSHA256 = "measurement_sha256"
        case rawReportSHA256 = "raw_report_sha256"
        case loudness
        case peak
    }
}

struct B1ApprovalSummary: Codable, Equatable {
    let approvalBundleSHA256: String
    let subjectKind: String
    let subjectSHA256: String

    enum CodingKeys: String, CodingKey {
        case approvalBundleSHA256 = "approval_bundle_sha256"
        case subjectKind = "subject_kind"
        case subjectSHA256 = "subject_sha256"
    }
}

struct B1ExecutionRequestSummary: Codable, Equatable {
    let audioCaptionExecutionRequestSHA256: String
    let steps: [B1RequestStepSummary]
    let customCaptionDelivery: String
    let externalActions: B1ExternalActionsSummary

    enum CodingKeys: String, CodingKey {
        case audioCaptionExecutionRequestSHA256 = "audio_caption_execution_request_sha256"
        case steps
        case customCaptionDelivery = "custom_caption_delivery"
        case externalActions = "external_actions"
    }
}

struct B1RequestStepSummary: Codable, Equatable, Identifiable {
    var id: String { "\(sequence)-\(tool)-\(action)" }
    let sequence: Int
    let tool: String
    let action: String
    let readbackRequired: Bool

    enum CodingKeys: String, CodingKey {
        case sequence
        case tool
        case action
        case readbackRequired = "readback_required"
    }
}

struct B1ExternalActionsSummary: Codable, Equatable {
    let cloud: Bool
    let tts: Bool
    let musicGeneration: Bool

    enum CodingKeys: String, CodingKey {
        case cloud
        case tts
        case musicGeneration = "music_generation"
    }
}

struct B1ExecutionReceiptSummary: Codable, Equatable {
    let audioCaptionExecutionReceiptSHA256: String
    let evidenceOrigin: String
    let sidecarPresent: Bool
    let sidecar: B1SidecarSummary?
    let failureReason: String?
    let failedStep: Int?
    let failedAction: String?

    enum CodingKeys: String, CodingKey {
        case audioCaptionExecutionReceiptSHA256 = "audio_caption_execution_receipt_sha256"
        case evidenceOrigin = "evidence_origin"
        case sidecarPresent = "sidecar_present"
        case sidecar
        case failureReason = "failure_reason"
        case failedStep = "failed_step"
        case failedAction = "failed_action"
    }
}

struct B1SidecarSummary: Codable, Equatable {
    let path: String
    let format: String
    let sha256: String
    let size: Int
    let cueCount: Int
    let resolveInsertion: String
    let sidecarReceiptSHA256: String

    enum CodingKeys: String, CodingKey {
        case path
        case format
        case sha256
        case size
        case cueCount = "cue_count"
        case resolveInsertion = "resolve_insertion"
        case sidecarReceiptSHA256 = "sidecar_receipt_sha256"
    }
}

// MARK: - Phase 21E: Phase 18B2 bundle preview (style card / HDR grade / QC)

struct Phase18B2Workbench: Codable, Equatable, Identifiable {
    var id: String { bundleSHA256 }
    /// The run summary the bridge projected the preview for; the preview stays
    /// bound to that run and is cleared on run/action switches.
    let summary: RunSummary
    let kind: String
    let bundleSHA256: String
    let importReady: Bool
    let resultingStageStatus: String
    let style: B2StyleCardSummary
    let grade: B2GradePlanSummary
    let request: B2GradeRequestSummary
    let gradeReceipt: B2GradeReceiptSummary
    let qc: B2QCSummary
    let shas: B2KeyShasSummary

    var shortBundleSHA: String { Self.short(bundleSHA256) }

    private static func short(_ value: String) -> String {
        value.count >= 12 ? String(value.prefix(12)) : "—"
    }

    enum CodingKeys: String, CodingKey {
        case summary
        case workbench
    }

    enum WorkbenchKeys: String, CodingKey {
        case kind
        case bundleSHA256 = "bundle_sha256"
        case importReady = "import_ready"
        case resultingStageStatus = "resulting_stage_status"
        case style
        case grade
        case request
        case gradeReceipt = "grade_receipt"
        case qc
        case shas
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        summary = try container.decode(RunSummary.self, forKey: .summary)
        let nested = try container.nestedContainer(keyedBy: WorkbenchKeys.self, forKey: .workbench)
        kind = try nested.decode(String.self, forKey: .kind)
        bundleSHA256 = try nested.decode(String.self, forKey: .bundleSHA256)
        importReady = try nested.decode(Bool.self, forKey: .importReady)
        resultingStageStatus = try nested.decode(String.self, forKey: .resultingStageStatus)
        style = try nested.decode(B2StyleCardSummary.self, forKey: .style)
        grade = try nested.decode(B2GradePlanSummary.self, forKey: .grade)
        request = try nested.decode(B2GradeRequestSummary.self, forKey: .request)
        gradeReceipt = try nested.decode(B2GradeReceiptSummary.self, forKey: .gradeReceipt)
        qc = try nested.decode(B2QCSummary.self, forKey: .qc)
        shas = try nested.decode(B2KeyShasSummary.self, forKey: .shas)
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(summary, forKey: .summary)
        var nested = container.nestedContainer(keyedBy: WorkbenchKeys.self, forKey: .workbench)
        try nested.encode(kind, forKey: .kind)
        try nested.encode(bundleSHA256, forKey: .bundleSHA256)
        try nested.encode(importReady, forKey: .importReady)
        try nested.encode(resultingStageStatus, forKey: .resultingStageStatus)
        try nested.encode(style, forKey: .style)
        try nested.encode(grade, forKey: .grade)
        try nested.encode(request, forKey: .request)
        try nested.encode(gradeReceipt, forKey: .gradeReceipt)
        try nested.encode(qc, forKey: .qc)
        try nested.encode(shas, forKey: .shas)
    }
}

struct B2StyleCardSummary: Codable, Equatable {
    let artifactVersion: String
    let styleName: String
    let referenceSource: B2ReferenceSourceSummary
    let referenceIsLUT: Bool
    let interpretation: B2InterpretationSummary
    let palette: JSONValue
    let whiteBalance: JSONValue
    let contrastDensity: JSONValue
    let blackPoint: String
    let highlightBehavior: String
    let saturation: String
    let skinHandling: String
    let texture: String
    let hdrConstraints: JSONValue
    let styleCardSHA256: String

    enum CodingKeys: String, CodingKey {
        case artifactVersion = "artifact_version"
        case styleName = "style_name"
        case referenceSource = "reference_source"
        case referenceIsLUT = "reference_is_lut"
        case interpretation
        case palette
        case whiteBalance = "white_balance"
        case contrastDensity = "contrast_density"
        case blackPoint = "black_point"
        case highlightBehavior = "highlight_behavior"
        case saturation
        case skinHandling = "skin_handling"
        case texture
        case hdrConstraints = "hdr_constraints"
        case styleCardSHA256 = "style_card_sha256"
    }
}

struct B2ReferenceSourceSummary: Codable, Equatable {
    let kind: String
    let words: String?
    let image: B2ImageRecord?
}

struct B2ImageRecord: Codable, Equatable {
    let path: String
    let sha256: String
    let size: Int
}

struct B2InterpretationSummary: Codable, Equatable {
    let mode: String
    let choicesRecorded: Bool

    enum CodingKeys: String, CodingKey {
        case mode
        case choicesRecorded = "choices_recorded"
    }
}

struct B2GradePlanSummary: Codable, Equatable {
    let artifactVersion: String
    let status: String
    let colorPipeline: JSONValue
    let recovery: JSONValue
    let drx: B2DRXSummary
    let drxValidation: B2DRXValidationSummary?
    let targets: [B2GradeTargetSummary]
    let technicalBalanceSteps: [String]
    let creativeSteps: [String]
    let dolbyVision: JSONValue
    let hdrGradePlanSHA256: String

    var drxValidationPresent: Bool { drxValidation?.present == true }

    enum CodingKeys: String, CodingKey {
        case artifactVersion = "artifact_version"
        case status
        case colorPipeline = "color_pipeline"
        case recovery
        case drx
        case drxValidation = "drx_validation"
        case targets
        case technicalBalanceSteps = "technical_balance_steps"
        case creativeSteps = "creative_steps"
        case dolbyVision = "dolby_vision"
        case hdrGradePlanSHA256 = "hdr_grade_plan_sha256"
    }
}

struct B2DRXSummary: Codable, Equatable {
    let path: String
    let sha256: String
    let size: Int
    let nodeCount: Int
    let nodeRoles: [String]

    enum CodingKeys: String, CodingKey {
        case path
        case sha256
        case size
        case nodeCount = "node_count"
        case nodeRoles = "node_roles"
    }
}

struct B2DRXValidationSummary: Codable, Equatable {
    let present: Bool
    let tool: String?
    let toolVersion: String?
    let validationArtifactSHA256: String?

    enum CodingKeys: String, CodingKey {
        case present
        case tool
        case toolVersion = "tool_version"
        case validationArtifactSHA256 = "validation_artifact_sha256"
    }
}

struct B2GradeTargetSummary: Codable, Equatable, Identifiable {
    var id: String { timelineItemID }
    let timelineItemID: String
    let mediaPoolItemID: String
    let trackType: String
    let trackIndex: Int
    let itemIndex: Int

    enum CodingKeys: String, CodingKey {
        case timelineItemID = "timeline_item_id"
        case mediaPoolItemID = "media_pool_item_id"
        case trackType = "track_type"
        case trackIndex = "track_index"
        case itemIndex = "item_index"
    }
}

struct B2GradeRequestSummary: Codable, Equatable {
    let mode: String
    let steps: [B2RequestStepSummary]
    let gradeExecutionRequestSHA256: String

    enum CodingKeys: String, CodingKey {
        case mode
        case steps
        case gradeExecutionRequestSHA256 = "grade_execution_request_sha256"
    }
}

struct B2RequestStepSummary: Codable, Equatable, Identifiable {
    var id: String { "\(sequence)-\(tool)-\(action)" }
    let sequence: Int
    let tool: String
    let action: String
}

struct B2GradeReceiptSummary: Codable, Equatable {
    let status: String
    let mode: String
    let responseCount: Int
    let evidenceOrigin: String
    let failure: B2FailureSummary
    let renderReceiptSHA256: String?
    let gradeExecutionReceiptSHA256: String

    /// Verified only when the live Resolve execution path produced the receipt.
    var verifiedFromLiveResolve: Bool {
        status == "executed_verified" && evidenceOrigin == EvidenceOrigin.davinciResolveProLive
    }
    /// Verified status claimed without live-origin evidence: must warn in red.
    var verifiedOriginMismatch: Bool {
        status == "executed_verified" && evidenceOrigin != EvidenceOrigin.davinciResolveProLive
    }

    enum CodingKeys: String, CodingKey {
        case status
        case mode
        case responseCount = "response_count"
        case evidenceOrigin = "evidence_origin"
        case failure
        case renderReceiptSHA256 = "render_receipt_sha256"
        case gradeExecutionReceiptSHA256 = "grade_execution_receipt_sha256"
    }
}

struct B2FailureSummary: Codable, Equatable {
    let failureReason: String?
    let failedStepSequence: Int?
    let failedAction: String?

    enum CodingKeys: String, CodingKey {
        case failureReason = "failure_reason"
        case failedStepSequence = "failed_step_sequence"
        case failedAction = "failed_action"
    }
}

struct B2QCSummary: Codable, Equatable {
    let status: String
    let frames: [B2QCFrameSummary]
    let strictReview: B2StrictReviewSummary?
    let visualQCReceiptSHA256: String

    var strictReviewPresent: Bool { strictReview?.present == true }

    enum CodingKeys: String, CodingKey {
        case status
        case frames
        case strictReview = "strict_review"
        case visualQCReceiptSHA256 = "visual_qc_receipt_sha256"
    }
}

struct B2QCFrameSummary: Codable, Equatable, Identifiable {
    var id: String { frameID }
    let frameID: String
    let phase: String
    let path: String
    let sha256: String
    let size: Int
    let timeSeconds: Double
    let timelineItemID: String
    let cameraGroup: String
    let lightingGroup: String
    let origin: String
    let description: String

    enum CodingKeys: String, CodingKey {
        case frameID = "frame_id"
        case phase
        case path
        case sha256
        case size
        case timeSeconds = "time_seconds"
        case timelineItemID = "timeline_item_id"
        case cameraGroup = "camera_group"
        case lightingGroup = "lighting_group"
        case origin
        case description
    }
}

struct B2StrictReviewSummary: Codable, Equatable {
    let present: Bool
    let origin: String?
    let reviewer: String?
    let commitReceiptSHA256: String?
    let commitReceiptStatus: String?
    let qualityReceiptSHA256: String?
    let qualityReceiptStatus: String?
    let observations: [B2StrictReviewObservationSummary]
    let randomSpotCheck: Bool?
    let strictReviewSHA256: String?

    enum CodingKeys: String, CodingKey {
        case present
        case origin
        case reviewer
        case commitReceiptSHA256 = "commit_receipt_sha256"
        case commitReceiptStatus = "commit_receipt_status"
        case qualityReceiptSHA256 = "quality_receipt_sha256"
        case qualityReceiptStatus = "quality_receipt_status"
        case observations
        case randomSpotCheck = "random_spot_check"
        case strictReviewSHA256 = "strict_review_sha256"
    }
}

struct B2StrictReviewObservationSummary: Codable, Equatable, Identifiable {
    var id: String { frameID }
    let frameID: String
    let observation: String

    enum CodingKeys: String, CodingKey {
        case frameID = "frame_id"
        case observation
    }
}

struct B2KeyShasSummary: Codable, Equatable {
    let styleCardSHA256: String
    let hdrGradePlanSHA256: String
    let gradeExecutionRequestSHA256: String
    let gradeExecutionReceiptSHA256: String
    let visualQCReceiptSHA256: String
    let bundleSHA256: String
    let manifestSHA256: String

    enum CodingKeys: String, CodingKey {
        case styleCardSHA256 = "style_card_sha256"
        case hdrGradePlanSHA256 = "hdr_grade_plan_sha256"
        case gradeExecutionRequestSHA256 = "grade_execution_request_sha256"
        case gradeExecutionReceiptSHA256 = "grade_execution_receipt_sha256"
        case visualQCReceiptSHA256 = "visual_qc_receipt_sha256"
        case bundleSHA256 = "bundle_sha256"
        case manifestSHA256 = "manifest_sha256"
    }
}

// MARK: - Phase 21E: Delivery bundle preview

/// The bridge responds with `{"workbench": {...}, "summary": {...}}`; the app
/// keeps the projected workbench together with its run summary so the preview
/// stays bound to the run it was projected for.
struct DeliveryWorkbench: Codable, Equatable, Identifiable {
    var id: String { bundleSHA256 }
    let summary: RunSummary
    let kind: String
    let bundleSHA256: String
    let importReady: Bool
    let resultingStageStatus: String
    let resultingManifestSHA256: String
    let profile: DeliveryProfileSummary
    let approval: DeliveryApprovalSummary?
    let dependencies: DeliveryDependenciesSummary
    let request: DeliveryRequestSummary
    let receipt: DeliveryReceiptSummary
    let keyShas: DeliveryKeyShasSummary

    var shortBundleSHA: String { Self.short(bundleSHA256) }

    var isDryRun: Bool { receipt.status == "dry_run" }
    var isPending: Bool { receipt.status == "pending" }
    var isDeferredAtReadback: Bool { isDryRun || isPending }
    var isVerifiedFromLiveResolve: Bool {
        receipt.status == "verified"
            && receipt.evidenceOrigin == EvidenceOrigin.davinciResolveLive
    }
    var verifiedOriginMismatch: Bool {
        receipt.status == "verified"
            && receipt.evidenceOrigin != EvidenceOrigin.davinciResolveLive
    }

    private static func short(_ value: String) -> String {
        value.count >= 12 ? String(value.prefix(12)) : "—"
    }

    enum CodingKeys: String, CodingKey {
        case summary
        case workbench
    }

    enum WorkbenchKeys: String, CodingKey {
        case kind
        case bundleSHA256 = "bundle_sha256"
        case importReady = "import_ready"
        case resultingStageStatus = "resulting_stage_status"
        case resultingManifestSHA256 = "resulting_manifest_sha256"
        case profile
        case approval
        case dependencies
        case request
        case receipt
        case keyShas = "key_shas"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        summary = try container.decode(RunSummary.self, forKey: .summary)
        let nested = try container.nestedContainer(keyedBy: WorkbenchKeys.self, forKey: .workbench)
        kind = try nested.decode(String.self, forKey: .kind)
        bundleSHA256 = try nested.decode(String.self, forKey: .bundleSHA256)
        importReady = try nested.decode(Bool.self, forKey: .importReady)
        resultingStageStatus = try nested.decode(String.self, forKey: .resultingStageStatus)
        resultingManifestSHA256 = try nested.decode(String.self, forKey: .resultingManifestSHA256)
        profile = try nested.decode(DeliveryProfileSummary.self, forKey: .profile)
        approval = try nested.decodeIfPresent(DeliveryApprovalSummary.self, forKey: .approval)
        dependencies = try nested.decode(DeliveryDependenciesSummary.self, forKey: .dependencies)
        request = try nested.decode(DeliveryRequestSummary.self, forKey: .request)
        receipt = try nested.decode(DeliveryReceiptSummary.self, forKey: .receipt)
        keyShas = try nested.decode(DeliveryKeyShasSummary.self, forKey: .keyShas)
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(summary, forKey: .summary)
        var nested = container.nestedContainer(keyedBy: WorkbenchKeys.self, forKey: .workbench)
        try nested.encode(kind, forKey: .kind)
        try nested.encode(bundleSHA256, forKey: .bundleSHA256)
        try nested.encode(importReady, forKey: .importReady)
        try nested.encode(resultingStageStatus, forKey: .resultingStageStatus)
        try nested.encode(resultingManifestSHA256, forKey: .resultingManifestSHA256)
        try nested.encode(profile, forKey: .profile)
        try nested.encodeIfPresent(approval, forKey: .approval)
        try nested.encode(dependencies, forKey: .dependencies)
        try nested.encode(request, forKey: .request)
        try nested.encode(receipt, forKey: .receipt)
        try nested.encode(keyShas, forKey: .keyShas)
    }
}

struct DeliveryProfileSummary: Codable, Equatable {
    let deliveryProfileSHA256: String
    let status: String
    let outputRoot: String
    let container: String
    let codec: String
    let resolution: DeliveryResolutionSummary
    let fps: DeliveryFPSSummary
    let colorSpace: String
    let hdrMetadata: JSONValue
    let variants: [DeliveryVariantSummary]

    enum CodingKeys: String, CodingKey {
        case deliveryProfileSHA256 = "delivery_profile_sha256"
        case status
        case outputRoot = "output_root"
        case container
        case codec
        case resolution
        case fps
        case colorSpace = "color_space"
        case hdrMetadata = "hdr_metadata"
        case variants
    }
}

struct DeliveryResolutionSummary: Codable, Equatable {
    let width: Int
    let height: Int
}

struct DeliveryFPSSummary: Codable, Equatable {
    let numerator: Int
    let denominator: Int
}

struct DeliveryVariantSummary: Codable, Equatable, Identifiable {
    var id: String { variantID }
    let variantID: String
    let filename: String
    let language: String

    enum CodingKeys: String, CodingKey {
        case variantID = "variant_id"
        case filename
        case language
    }
}

struct DeliveryApprovalSummary: Codable, Equatable {
    let present: Bool
    let approvalBundleSHA256: String?
    let subjectKind: String?
    let subjectSHA256: String?

    enum CodingKeys: String, CodingKey {
        case present
        case approvalBundleSHA256 = "approval_bundle_sha256"
        case subjectKind = "subject_kind"
        case subjectSHA256 = "subject_sha256"
    }
}

struct DeliveryDependenciesSummary: Codable, Equatable {
    let audioEvidenceManifest: DeliveryDependencySummary
    let captionPlan: DeliveryDependencySummary

    enum CodingKeys: String, CodingKey {
        case audioEvidenceManifest = "audio_evidence_manifest"
        case captionPlan = "caption_plan"
    }
}

struct DeliveryDependencySummary: Codable, Equatable {
    let present: Bool
    let artifactSHA256: String?

    enum CodingKeys: String, CodingKey {
        case present
        case artifactSHA256 = "artifact_sha256"
    }
}

struct DeliveryRequestSummary: Codable, Equatable {
    let deliveryExecutionRequestSHA256: String
    let mode: String
    let steps: [DeliveryRequestStepSummary]
    let containsRenderStart: Bool

    enum CodingKeys: String, CodingKey {
        case deliveryExecutionRequestSHA256 = "delivery_execution_request_sha256"
        case mode
        case steps
        case containsRenderStart = "contains_render_start"
    }
}

struct DeliveryRequestStepSummary: Codable, Equatable, Identifiable {
    var id: String { "\(sequence)-\(tool)-\(action)" }
    let sequence: Int
    let tool: String
    let action: String
}

struct DeliveryReceiptSummary: Codable, Equatable {
    let deliveryExecutionReceiptSHA256: String
    let status: String
    let mode: String
    let evidenceOrigin: String?
    let responseCount: Int
    let outputFiles: [DeliveryOutputFileSummary]
    let failureReason: String?
    let failedStepSequence: Int?
    let failedAction: String?

    enum CodingKeys: String, CodingKey {
        case deliveryExecutionReceiptSHA256 = "delivery_execution_receipt_sha256"
        case status
        case mode
        case evidenceOrigin = "evidence_origin"
        case responseCount = "response_count"
        case outputFiles = "output_files"
        case failureReason = "failure_reason"
        case failedStepSequence = "failed_step_sequence"
        case failedAction = "failed_action"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        deliveryExecutionReceiptSHA256 = try container.decode(String.self, forKey: .deliveryExecutionReceiptSHA256)
        status = try container.decode(String.self, forKey: .status)
        mode = try container.decode(String.self, forKey: .mode)
        evidenceOrigin = try container.decodeIfPresent(String.self, forKey: .evidenceOrigin)
        responseCount = try container.decode(Int.self, forKey: .responseCount)
        outputFiles = try container.decodeIfPresent([DeliveryOutputFileSummary].self, forKey: .outputFiles) ?? []
        failureReason = try container.decodeIfPresent(String.self, forKey: .failureReason)
        failedStepSequence = try container.decodeIfPresent(Int.self, forKey: .failedStepSequence)
        failedAction = try container.decodeIfPresent(String.self, forKey: .failedAction)
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(deliveryExecutionReceiptSHA256, forKey: .deliveryExecutionReceiptSHA256)
        try container.encode(status, forKey: .status)
        try container.encode(mode, forKey: .mode)
        try container.encodeIfPresent(evidenceOrigin, forKey: .evidenceOrigin)
        try container.encode(responseCount, forKey: .responseCount)
        try container.encode(outputFiles, forKey: .outputFiles)
        try container.encodeIfPresent(failureReason, forKey: .failureReason)
        try container.encodeIfPresent(failedStepSequence, forKey: .failedStepSequence)
        try container.encodeIfPresent(failedAction, forKey: .failedAction)
    }
}

struct DeliveryOutputFileSummary: Codable, Equatable, Identifiable {
    var id: String { path }
    let path: String
    let size: Int
    let mtimeNS: Int

    enum CodingKeys: String, CodingKey {
        case path, size
        case mtimeNS = "mtime_ns"
    }
}

struct DeliveryKeyShasSummary: Codable, Equatable {
    let deliveryProfileSHA256: String
    let deliveryExecutionRequestSHA256: String
    let deliveryExecutionReceiptSHA256: String
    let hdrGradePlanSHA256: String
    let styleCardSHA256: String
    let gradeExecutionRequestSHA256: String
    let gradeExecutionReceiptSHA256: String
    let visualQCReceiptSHA256: String

    enum CodingKeys: String, CodingKey {
        case deliveryProfileSHA256 = "delivery_profile_sha256"
        case deliveryExecutionRequestSHA256 = "delivery_execution_request_sha256"
        case deliveryExecutionReceiptSHA256 = "delivery_execution_receipt_sha256"
        case hdrGradePlanSHA256 = "hdr_grade_plan_sha256"
        case styleCardSHA256 = "style_card_sha256"
        case gradeExecutionRequestSHA256 = "grade_execution_request_sha256"
        case gradeExecutionReceiptSHA256 = "grade_execution_receipt_sha256"
        case visualQCReceiptSHA256 = "visual_qc_receipt_sha256"
    }
}

// MARK: - Phase 21F: Discover directions (index-based recommendations)

struct DiscoverRequirement: Codable, Equatable, Identifiable {
    let id: String
    let field: String
    let acceptedValues: [JSONValue]
    let required: Bool
    let match: String
    let eligibilityLayer: String

    enum CodingKeys: String, CodingKey {
        case id
        case field
        case acceptedValues = "accepted_values"
        case required
        case match
        case eligibilityLayer = "eligibility_layer"
    }
}

struct DiscoverSupportedField: Codable, Equatable, Identifiable {
    let field: String
    let value: JSONValue
    let segmentCount: Int
    let evidenceIDs: [String]

    var id: String { field + "=" + displayValue }

    var displayValue: String {
        switch value {
        case .string(let string): return string
        case .number(let number): return number == number.rounded() ? String(Int(number)) : String(number)
        case .bool(let bool): return bool ? "true" : "false"
        case .null: return "null"
        case .array, .object:
            return (try? String(data: JSONEncoder().encode(value), encoding: .utf8)) ?? "?"
        }
    }

    enum CodingKeys: String, CodingKey {
        case field
        case value
        case segmentCount = "segment_count"
        case evidenceIDs = "evidence_ids"
    }
}

struct DiscoverDirection: Codable, Equatable, Identifiable {
    let directionID: String
    let productionProfile: String
    let title: String
    let requirements: [DiscoverRequirement]
    let supportedFields: [DiscoverSupportedField]
    let weakBeats: [JSONValue]
    let missingBeats: [JSONValue]
    let blockingGaps: [JSONValue]
    let materialInventorySHA256: String

    var id: String { directionID }

    var isCompilable: Bool {
        !requirements.isEmpty && blockingGaps.isEmpty
    }

    var supportedSummary: String {
        supportedFields.map { "\($0.field)=\($0.displayValue)（\($0.segmentCount) 段）" }.joined(separator: " · ")
    }

    var blockingGapSummary: String? {
        let reasons = blockingGaps.compactMap { gap -> String? in
            switch gap {
            case .object(let object):
                if case .string(let reason) = object["reason"] { return reason }
                if case .string(let id) = object["id"] { return id }
                return nil
            case .string(let string):
                return string
            default:
                return nil
            }
        }
        return reasons.isEmpty ? nil : reasons.joined(separator: "；")
    }

    enum CodingKeys: String, CodingKey {
        case directionID = "direction_id"
        case productionProfile = "production_profile"
        case title
        case requirements
        case supportedFields = "supported_fields"
        case weakBeats = "weak_beats"
        case missingBeats = "missing_beats"
        case blockingGaps = "blocking_gaps"
        case materialInventorySHA256 = "material_inventory_sha256"
    }
}

struct DiscoverDirectionList: Codable, Equatable {
    let directions: [DiscoverDirection]
    let materialInventorySHA256: String
    let inventorySource: String

    enum CodingKeys: String, CodingKey {
        case directions
        case materialInventorySHA256 = "material_inventory_sha256"
        case inventorySource = "inventory_source"
    }
}

// MARK: - Reference video mechanical analysis (analyze_reference_video / create_reference_run)

enum ReferenceVisionModelError: LocalizedError, Equatable {
    case invalidPreparedJob

    var errorDescription: String? {
        "Bridge 返回的本地视觉任务不符合固定协议"
    }
}

/// Bridge 签发的完整 reference vision job。嵌套 plan 原样交给固定 Python
/// worker，App 只读取展示和 stale-result 绑定所需字段。
struct ReferenceVisionPreparedJob: Equatable, Sendable {
    static let fixedModelID = "mlx-community/Qwen3.5-9B-MLX-4bit"
    static let fixedModelRevision = "938d8919941c6e7efd3c7150eff7fe9d12afa631"

    let payload: JSONValue
    let jobID: String
    let modelID: String
    let modelRevision: String
    let mechanicalAnalysisPath: String
    let mechanicalAnalysisSHA256: String
    let referenceFileSHA256: String
    let totalItems: Int
    let batchCount: Int

    init(jsonValue: JSONValue) throws {
        guard case .object(let object) = jsonValue,
              object["schema_version"] == .number(1),
              object["job_kind"] == .string("reference_frame_review"),
              object["provider"] == .string("local_qwen"),
              object["input_kind"] == .string("frames"),
              case .string(let jobID)? = object["job_id"], !jobID.isEmpty,
              case .string(let modelID)? = object["model_id"], modelID == Self.fixedModelID,
              case .string(let modelRevision)? = object["model_revision"], modelRevision == Self.fixedModelRevision,
              case .string(let mechanicalPath)? = object["mechanical_analysis_path"],
              ReferenceReviewProjection.isValidPath(mechanicalPath),
              case .string(let mechanicalSHA)? = object["mechanical_analysis_sha256"],
              ReferenceReviewProjection.isValidSHA256(mechanicalSHA),
              case .string(let referenceSHA)? = object["reference_file_sha256"],
              ReferenceReviewProjection.isValidSHA256(referenceSHA),
              case .number(let totalValue)? = object["total_items"],
              totalValue.isFinite, totalValue.rounded() == totalValue, totalValue >= 1,
              totalValue <= Double(ReferenceReviewProjection.maxShotCount),
              case .number(let batchValue)? = object["batch_count"],
              batchValue.isFinite, batchValue.rounded() == batchValue, batchValue >= 1,
              batchValue <= totalValue,
              case .object? = object["plan"] else {
            throw ReferenceVisionModelError.invalidPreparedJob
        }
        payload = jsonValue
        self.jobID = jobID
        self.modelID = modelID
        self.modelRevision = modelRevision
        mechanicalAnalysisPath = mechanicalPath
        mechanicalAnalysisSHA256 = mechanicalSHA
        referenceFileSHA256 = referenceSHA
        totalItems = Int(totalValue)
        batchCount = Int(batchValue)
    }

    var workerPlan: LocalVisionJobPlan {
        get throws { try LocalVisionJobPlan(jsonValue: payload) }
    }
}

struct ReferenceVisionConflict: Codable, Equatable, Sendable, Identifiable {
    var id: String { "\(shotID):\(field)" }
    let shotID: String
    let kind: String
    let field: String
    let generator: String
    let reviewer: String

    enum CodingKeys: String, CodingKey {
        case shotID = "shot_id"
        case kind
        case field
        case generator
        case reviewer
    }
}

struct ReferenceVisionImportResult: Codable, Equatable, Sendable {
    let status: String
    let jobID: String?
    let visionJobID: String?
    let visionStatus: String?
    let conflictCount: Int
    let conflicts: [ReferenceVisionConflict]
    let advisoryCount: Int?
    let advisories: [ReferenceVisionConflict]?
    let canonicalReviewCreated: Bool
    let mechanicalAnalysisPath: String?
    let mechanicalAnalysisSHA256: String?
    let referenceFrameReviewPath: String?
    let referenceFrameReviewSHA256: String?
    let qualitySidecarPath: String?
    let qualitySidecarSHA256: String?
    let referenceFileSHA256: String?
    let understandingStatus: String?
    let nextAction: String?
    let audioStatus: String?
    let reviewer: String?
    let shotCount: Int?
    let frameCount: Int?

    enum CodingKeys: String, CodingKey {
        case status
        case jobID = "job_id"
        case visionJobID = "vision_job_id"
        case visionStatus = "vision_status"
        case conflictCount = "conflict_count"
        case conflicts
        case advisoryCount = "advisory_count"
        case advisories
        case canonicalReviewCreated = "canonical_review_created"
        case mechanicalAnalysisPath = "mechanical_analysis_path"
        case mechanicalAnalysisSHA256 = "mechanical_analysis_sha256"
        case referenceFrameReviewPath = "reference_frame_review_path"
        case referenceFrameReviewSHA256 = "reference_frame_review_sha256"
        case qualitySidecarPath = "quality_sidecar_path"
        case qualitySidecarSHA256 = "quality_sidecar_sha256"
        case referenceFileSHA256 = "reference_file_sha256"
        case understandingStatus = "understanding_status"
        case nextAction = "next_action"
        case audioStatus = "audio_status"
        case reviewer
        case shotCount = "shot_count"
        case frameCount = "frame_count"
    }

    var commitProjection: ReferenceReviewProjection? {
        guard status == ReferenceReviewProjection.expectedStatus,
              canonicalReviewCreated,
              let mechanicalAnalysisPath,
              let mechanicalAnalysisSHA256,
              let referenceFrameReviewPath,
              let referenceFrameReviewSHA256,
              let qualitySidecarPath,
              let qualitySidecarSHA256,
              let referenceFileSHA256,
              let understandingStatus,
              let nextAction,
              let audioStatus,
              let reviewer,
              let shotCount,
              let frameCount else { return nil }
        let projection = ReferenceReviewProjection(
            mechanicalAnalysisPath: mechanicalAnalysisPath,
            mechanicalAnalysisSHA256: mechanicalAnalysisSHA256,
            referenceFrameReviewPath: referenceFrameReviewPath,
            referenceFrameReviewSHA256: referenceFrameReviewSHA256,
            qualitySidecarPath: qualitySidecarPath,
            qualitySidecarSHA256: qualitySidecarSHA256,
            referenceFileSHA256: referenceFileSHA256,
            status: status,
            understandingStatus: understandingStatus,
            nextAction: nextAction,
            audioStatus: audioStatus,
            reviewer: reviewer,
            shotCount: shotCount,
            frameCount: frameCount
        )
        return projection.passesValidation ? projection : nil
    }
}

struct ReferenceVisionJobState: Codable, Equatable, Sendable {
    enum Phase: String, Codable, Equatable, Sendable {
        case idle
        case preparing
        case qwenGeneration = "qwen_generation"
        case gemmaBlindReview = "gemma_blind_review"
        case qwenSemanticAdjudication = "qwen_semantic_adjudication"
        case importing
        case completed
        case conflict
        case failed
        case cancelled
    }

    var phase: Phase = .idle
    var jobID: String?
    var modelID: String?
    var modelRevision: String?
    var batchIndex = 0
    var batchCount = 0
    var completedItems = 0
    var totalItems = 0
    var currentItemID: String?
    var resultPath: String?
    var conflicts: [ReferenceVisionConflict] = []
    var advisories: [ReferenceVisionConflict]?
    var message: String?
    var startedAt: Date?
    var finishedAt: Date?

    var isRunning: Bool {
        switch phase {
        case .preparing, .qwenGeneration, .gemmaBlindReview,
             .qwenSemanticAdjudication, .importing:
            return true
        case .idle, .completed, .conflict, .failed, .cancelled:
            return false
        }
    }

    var progress: Double {
        guard totalItems > 0 else { return 0 }
        return min(1, max(0, Double(completedItems) / Double(totalItems)))
    }
}

/// 单帧机械证据：analyze_reference_video 返回的帧记录，只携带时间、路径与
/// SHA-256，不携带任何 Agent 视觉理解结论（那些属于后续 strict frame review）。
struct ReferenceAnalysisFrame: Codable, Equatable, Sendable, Identifiable {
    var id: Int { index }
    let index: Int
    let timeSeconds: Double
    let absolutePath: String
    let sha256: String

    enum CodingKeys: String, CodingKey {
        case index
        case timeSeconds = "time_seconds"
        case absolutePath = "absolute_path"
        case sha256
    }
}

/// 机械切分 shot：仅含时间范围与帧索引证据，不虚构视觉描述。
struct ReferenceAnalysisShot: Codable, Equatable, Sendable, Identifiable {
    var id: String { shotID }
    let shotID: String
    let inSeconds: Double
    let outSeconds: Double
    let frames: [ReferenceAnalysisFrame]

    var frameCount: Int { frames.count }

    enum CodingKeys: String, CodingKey {
        case shotID = "id"
        case inSeconds = "in_seconds"
        case outSeconds = "out_seconds"
        case frames
    }
}

/// Bridge-only lookup of existing source-bound analysis and review artifacts.
struct ExistingReferenceAnalysisResult: Codable, Sendable {
    let status: String
    let analysis: ReferenceAnalysisResult?
    let review: ReferenceReviewReadback?
}

/// analyze_reference_video 的完整结果。机械分析阶段不声称任何视觉理解：
/// isMechanicalOnly 要求 audio_status / understanding_status / next_action
/// 三个标签同时一致，任一标签偏离即不满足。
struct ReferenceAnalysisResult: Codable, Equatable, Sendable, Identifiable {
    var id: String { analysisID }
    let analysisID: String
    let analysisContainerPath: String
    let mechanicalAnalysisPath: String
    let analyzerReceiptPath: String
    let referenceSourcePath: String?
    let referenceFileSHA256: String
    let mechanicalAnalysisSHA256: String
    let shots: [ReferenceAnalysisShot]
    let audioStatus: String
    let understandingStatus: String
    let nextAction: String

    init(
        analysisID: String,
        analysisContainerPath: String,
        mechanicalAnalysisPath: String,
        analyzerReceiptPath: String,
        referenceSourcePath: String? = nil,
        referenceFileSHA256: String,
        mechanicalAnalysisSHA256: String,
        shots: [ReferenceAnalysisShot],
        audioStatus: String,
        understandingStatus: String,
        nextAction: String
    ) {
        self.analysisID = analysisID
        self.analysisContainerPath = analysisContainerPath
        self.mechanicalAnalysisPath = mechanicalAnalysisPath
        self.analyzerReceiptPath = analyzerReceiptPath
        self.referenceSourcePath = referenceSourcePath
        self.referenceFileSHA256 = referenceFileSHA256
        self.mechanicalAnalysisSHA256 = mechanicalAnalysisSHA256
        self.shots = shots
        self.audioStatus = audioStatus
        self.understandingStatus = understandingStatus
        self.nextAction = nextAction
    }

    var shotCount: Int { shots.count }
    var frameCount: Int { shots.reduce(0) { $0 + $1.frames.count } }

    var isMechanicalOnly: Bool {
        audioStatus == "audio_not_reviewed"
            && understandingStatus == "mechanical_only"
            && nextAction == "agent_frame_review_required"
    }

    /// Untrusted Agent tool results must pass this complete structural check
    /// before the App asks the Bridge for a canonical readback.
    var passesProjectionValidation: Bool {
        guard isMechanicalOnly,
              Self.isValidAnalysisID(analysisID),
              ReferenceReviewProjection.isValidPath(analysisContainerPath),
              ReferenceReviewProjection.isValidPath(mechanicalAnalysisPath),
              ReferenceReviewProjection.isValidPath(analyzerReceiptPath),
              let referenceSourcePath,
              ReferenceReviewProjection.isValidPath(referenceSourcePath),
              ReferenceReviewProjection.isValidSHA256(referenceFileSHA256),
              ReferenceReviewProjection.isValidSHA256(mechanicalAnalysisSHA256),
              !shots.isEmpty,
              shots.count <= ReferenceReviewProjection.maxShotCount else { return false }

        var shotIDs = Set<String>()
        var totalFrames = 0
        for shot in shots {
            guard !shot.shotID.isEmpty,
                  shotIDs.insert(shot.shotID).inserted,
                  shot.inSeconds.isFinite,
                  shot.outSeconds.isFinite,
                  shot.inSeconds >= 0,
                  shot.outSeconds > shot.inSeconds,
                  !shot.frames.isEmpty else { return false }
            totalFrames += shot.frames.count
            guard totalFrames <= ReferenceReviewProjection.maxFrameCount else { return false }
            var frameIndices = Set<Int>()
            for frame in shot.frames {
                guard frame.index >= 0,
                      frameIndices.insert(frame.index).inserted,
                      frame.timeSeconds.isFinite,
                      frame.timeSeconds >= shot.inSeconds,
                      frame.timeSeconds <= shot.outSeconds,
                      ReferenceReviewProjection.isValidPath(frame.absolutePath),
                      ReferenceReviewProjection.isValidSHA256(frame.sha256) else { return false }
            }
        }
        return totalFrames >= shots.count
    }

    private static func isValidAnalysisID(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= 128,
              let first = value.unicodeScalars.first,
              asciiAlphanumeric.contains(first) else { return false }
        return value.unicodeScalars.allSatisfy { analysisIDCharacters.contains($0) }
    }

    private static let asciiAlphanumeric = CharacterSet(
        charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    )
    private static let analysisIDCharacters = CharacterSet(
        charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
    )

    enum CodingKeys: String, CodingKey {
        case analysisID = "analysis_id"
        case analysisContainerPath = "analysis_container_path"
        case mechanicalAnalysisPath = "mechanical_analysis_path"
        case analyzerReceiptPath = "analyzer_receipt_path"
        case referenceSourcePath = "reference_source_path"
        case referenceFileSHA256 = "reference_file_sha256"
        case mechanicalAnalysisSHA256 = "mechanical_analysis_sha256"
        case shots
        case audioStatus = "audio_status"
        case understandingStatus = "understanding_status"
        case nextAction = "next_action"
    }
}

// MARK: - Reference frame review commit projection (montage_commit_reference_frame_review)

/// strict frame review commit（montage_commit_reference_frame_review）的
/// **untrusted 结构化投影**：只承载从 tool_result 原始 JSON（300 字符 UI
/// 截断之前）解析出的闭包收据字段，完整 raw 不保留。
///
/// 重要：本投影只是不可信的结构化解析结果，绝不直接成为 UI 业务状态。
/// 它必须经 App Bridge canonical readback（只读 list/inspect 精确比对）验证后，
/// 才能作为业务状态提交；任何验证失败一律 fail closed。
///
/// 信任标签（status / understanding_status / next_action / audio_status /
/// reviewer）必须与 canonical 收据精确一致；`idempotent` 不是信任状态，
/// 不参与投影也不作为接受条件。所有 SHA 必须为 64 位小写 hex；所有路径必须
/// 绝对、无 NUL、有界；counts 必须为正且合理（canonical 机械分析保证每个
/// shot 至少 1 帧，因此 frameCount >= shotCount）。
struct ReferenceReviewProjection: Codable, Equatable, Sendable {
    /// canonical 收据中的固定信任标签（与 scripts/reference_frame_review_commit.py
    /// 的 _receipt 精确对齐）。任一标签偏离即拒绝投影。
    static let expectedStatus = "verified"
    static let expectedUnderstandingStatus = "visual_reviewed_strict"
    static let expectedNextAction = "reference_run_ready"
    static let expectedAudioStatus = "audio_not_reviewed"
    static let expectedReviewer = "agent_visual_review"

    /// 路径长度上限（有界校验；macOS PATH_MAX=1024，4096 覆盖深层合法路径）。
    static let maxPathLength = 4096
    /// shotCount 合理上限（2 小时 @ 1fps 级参考视频也不到该量级）。
    static let maxShotCount = 10_000
    /// frameCount 合理上限（每个 shot 至少 1 帧，frameCount 恒 >= shotCount）。
    static let maxFrameCount = 100_000

    let mechanicalAnalysisPath: String
    let mechanicalAnalysisSHA256: String
    let referenceFrameReviewPath: String
    let referenceFrameReviewSHA256: String
    let qualitySidecarPath: String
    let qualitySidecarSHA256: String
    let referenceFileSHA256: String
    let status: String
    let understandingStatus: String
    let nextAction: String
    let audioStatus: String
    let reviewer: String
    let shotCount: Int
    let frameCount: Int

    enum CodingKeys: String, CodingKey {
        case mechanicalAnalysisPath = "mechanical_analysis_path"
        case mechanicalAnalysisSHA256 = "mechanical_analysis_sha256"
        case referenceFrameReviewPath = "reference_frame_review_path"
        case referenceFrameReviewSHA256 = "reference_frame_review_sha256"
        case qualitySidecarPath = "quality_sidecar_path"
        case qualitySidecarSHA256 = "quality_sidecar_sha256"
        case referenceFileSHA256 = "reference_file_sha256"
        case status
        case understandingStatus = "understanding_status"
        case nextAction = "next_action"
        case audioStatus = "audio_status"
        case reviewer
        case shotCount = "shot_count"
        case frameCount = "frame_count"
    }

    /// 全部 13 个字段的类型与内容校验（fail closed）：任何字段缺失/类型错/
    /// 越界/信任标签偏离都返回 false。
    var passesValidation: Bool {
        Self.isValidSHA256(mechanicalAnalysisSHA256)
            && Self.isValidSHA256(referenceFrameReviewSHA256)
            && Self.isValidSHA256(qualitySidecarSHA256)
            && Self.isValidSHA256(referenceFileSHA256)
            && Self.isValidPath(mechanicalAnalysisPath)
            && Self.isValidPath(referenceFrameReviewPath)
            && Self.isValidPath(qualitySidecarPath)
            && status == Self.expectedStatus
            && understandingStatus == Self.expectedUnderstandingStatus
            && nextAction == Self.expectedNextAction
            && audioStatus == Self.expectedAudioStatus
            && reviewer == Self.expectedReviewer
            && shotCount >= 1
            && shotCount <= Self.maxShotCount
            && frameCount >= shotCount
            && frameCount <= Self.maxFrameCount
    }

    /// SHA-256 必须精确为 64 位小写 hex（ASCII [0-9a-f]）。
    static func isValidSHA256(_ sha: String) -> Bool {
        guard sha.utf8.count == 64 else { return false }
        return sha.unicodeScalars.allSatisfy { Self.lowerHex.contains($0) }
    }

    /// 路径必须绝对（以 "/" 开头）、无 NUL、有界；相对路径与 NUL 一律拒绝。
    static func isValidPath(_ path: String) -> Bool {
        guard path.hasPrefix("/"), path.count <= maxPathLength else { return false }
        return !path.unicodeScalars.contains("\0")
    }

    private static let lowerHex = CharacterSet(charactersIn: "0123456789abcdef")
}

// MARK: - Reference frame review canonical readback (inspect_reference_frame_review)

/// canonical 审片单帧读回：一次 frame_read 证据。`read` 恒为 true（canonical
/// 只接受 read=true 的观察；未读帧不进入收据）。
struct ReferenceReviewFrameRead: Codable, Equatable, Sendable, Identifiable {
    var id: Int { index }
    let index: Int
    let read: Bool
    let observation: String

    enum CodingKeys: String, CodingKey {
        case index
        case read
        case observation
    }
}

/// canonical 审片 shot 读回：机械切分（id/时间/帧索引）与视觉审阅行
/// （frame_reads + 八个视觉字段）合并视图。
struct ReferenceReviewShot: Codable, Equatable, Sendable, Identifiable {
    var id: String { shotID }
    let shotID: String
    let inSeconds: Double
    let outSeconds: Double
    let frameIndices: [Int]
    let frameReads: [ReferenceReviewFrameRead]
    let subject: String
    let action: String
    let timing: String
    let composition: String
    let movement: String
    let lighting: String
    let qualityControl: String
    let editorialUse: String

    enum CodingKeys: String, CodingKey {
        case shotID = "id"
        case inSeconds = "in_seconds"
        case outSeconds = "out_seconds"
        case frameIndices = "frame_indices"
        case frameReads = "frame_reads"
        case subject
        case action
        case timing
        case composition
        case movement
        case lighting
        case qualityControl = "quality_control"
        case editorialUse = "editorial_use"
    }
}

/// Bridge internal `inspect_reference_frame_review` 返回的 canonical 只读审片
/// 对象。严格匹配 Python snake_case 返回：schema_version=1、gate_scope 固定
/// 常量、reference_source_path、status/understanding_status/next_action/
/// audio_status/reviewer、三条 artifact path+sha、reference_file_sha256、
/// shot_count/frame_count 与 shots。
///
/// 本对象是可信业务状态（相对 untrusted ReferenceReviewProjection）：只有
/// exact commit 工具经 AppModel 全链路（token 绑定 + Bridge internal readback +
/// 14 字段精确比对 + 当前参考素材/机械分析绑定核对）验证后才允许发布。
///
/// `gate_scope` 是固定常量 "structure_coverage_hash_gate_only"：UI 必须诚实
/// 标注该审片只证明结构/覆盖/SHA 门，绝不等于人工审核。decode 成功本身不是
/// 验证成功——passesValidation 必须全部通过才算。
struct ReferenceReviewReadback: Codable, Equatable, Sendable {
    static let expectedSchemaVersion = 1
    /// 固定 gate scope：结构/覆盖/SHA 门，不等于人工审核。
    static let expectedGateScope = "structure_coverage_hash_gate_only"
    /// shot id 长度上限。
    static let maxIDLength = 200
    /// 视觉字段/观察文本长度上限（与 scripts/reference_frame_review_commit.py
    /// MAX_FIELD_CHARS=128*1024 对齐）。
    static let maxDescriptionLength = 128 * 1024
    /// shot 时间上界（24 小时参考视频已远超常见素材）。
    static let maxDurationSeconds = 86_400.0

    let schemaVersion: Int
    let gateScope: String
    let referenceSourcePath: String
    let status: String
    let understandingStatus: String
    let nextAction: String
    let audioStatus: String
    let reviewer: String
    let mechanicalAnalysisPath: String
    let mechanicalAnalysisSHA256: String
    let referenceFrameReviewPath: String
    let referenceFrameReviewSHA256: String
    let qualitySidecarPath: String
    let qualitySidecarSHA256: String
    let referenceFileSHA256: String
    let shotCount: Int
    let frameCount: Int
    let shots: [ReferenceReviewShot]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case gateScope = "gate_scope"
        case referenceSourcePath = "reference_source_path"
        case status
        case understandingStatus = "understanding_status"
        case nextAction = "next_action"
        case audioStatus = "audio_status"
        case reviewer
        case mechanicalAnalysisPath = "mechanical_analysis_path"
        case mechanicalAnalysisSHA256 = "mechanical_analysis_sha256"
        case referenceFrameReviewPath = "reference_frame_review_path"
        case referenceFrameReviewSHA256 = "reference_frame_review_sha256"
        case qualitySidecarPath = "quality_sidecar_path"
        case qualitySidecarSHA256 = "quality_sidecar_sha256"
        case referenceFileSHA256 = "reference_file_sha256"
        case shotCount = "shot_count"
        case frameCount = "frame_count"
        case shots
    }

    /// 全字段 fail-closed 校验。decode 成功 ≠ 验证成功：schema/gate_scope/
    /// 固定信任标签/路径/SHA/counts/shots 一致性任一不满足即 false。
    var passesValidation: Bool {
        schemaVersion == Self.expectedSchemaVersion
            && gateScope == Self.expectedGateScope
            && status == ReferenceReviewProjection.expectedStatus
            && understandingStatus == ReferenceReviewProjection.expectedUnderstandingStatus
            && nextAction == ReferenceReviewProjection.expectedNextAction
            && audioStatus == ReferenceReviewProjection.expectedAudioStatus
            && reviewer == ReferenceReviewProjection.expectedReviewer
            && ReferenceReviewProjection.isValidPath(referenceSourcePath)
            && ReferenceReviewProjection.isValidPath(mechanicalAnalysisPath)
            && ReferenceReviewProjection.isValidPath(referenceFrameReviewPath)
            && ReferenceReviewProjection.isValidPath(qualitySidecarPath)
            && ReferenceReviewProjection.isValidSHA256(mechanicalAnalysisSHA256)
            && ReferenceReviewProjection.isValidSHA256(referenceFrameReviewSHA256)
            && ReferenceReviewProjection.isValidSHA256(qualitySidecarSHA256)
            && ReferenceReviewProjection.isValidSHA256(referenceFileSHA256)
            && shotCount >= 1
            && shotCount <= ReferenceReviewProjection.maxShotCount
            && frameCount >= shotCount
            && frameCount <= ReferenceReviewProjection.maxFrameCount
            && shots.count == shotCount
            && Self.shotsAreConsistent(shots, frameCount: frameCount)
    }

    /// shots 一致性：shot id 唯一非空有界；时间为有限非负且 out > in（严格
    /// 半开区间，与 Python _positive_range 对齐）；frame_indices 每个 shot
    /// 独立从 1 开始连续递增（与 Python build_reference_mechanical_analysis
    /// 的 enumerate(frames, 1) 对齐），非空、正数、顺序固定；frame_reads 的
    /// index 序列必须与 frame_indices 逐项顺序精确一致（不是 Set 相等），每项
    /// read=true 且观察非空有界；八个视觉字段全部非空有界；全片帧读总数 ==
    /// frameCount。
    static func shotsAreConsistent(_ shots: [ReferenceReviewShot], frameCount: Int) -> Bool {
        var seenShotIDs = Set<String>()
        var totalFrameReads = 0
        for shot in shots {
            guard !shot.shotID.isEmpty,
                  shot.shotID.count <= Self.maxIDLength,
                  !shot.shotID.unicodeScalars.contains("\0"),
                  seenShotIDs.insert(shot.shotID).inserted else { return false }
            guard shot.inSeconds.isFinite,
                  shot.outSeconds.isFinite,
                  shot.inSeconds >= 0,
                  shot.outSeconds > shot.inSeconds,
                  shot.outSeconds <= Self.maxDurationSeconds else { return false }
            // 每 shot 独立从 1 开始连续递增：Array(1...count) 同时保证非空、
            // 正数、无跳号、无重复、顺序固定；0 与全局唯一性均不适用。
            guard !shot.frameIndices.isEmpty else { return false }
            guard shot.frameIndices == Array(1...shot.frameIndices.count) else { return false }
            guard !shot.frameReads.isEmpty,
                  shot.frameReads.count == shot.frameIndices.count,
                  shot.frameReads.map(\.index) == shot.frameIndices else { return false }
            for read in shot.frameReads {
                guard read.read, Self.isValidDescription(read.observation) else { return false }
            }
            guard Self.isValidDescription(shot.subject),
                  Self.isValidDescription(shot.action),
                  Self.isValidDescription(shot.timing),
                  Self.isValidDescription(shot.composition),
                  Self.isValidDescription(shot.movement),
                  Self.isValidDescription(shot.lighting),
                  Self.isValidDescription(shot.qualityControl),
                  Self.isValidDescription(shot.editorialUse) else { return false }
            totalFrameReads += shot.frameReads.count
        }
        return totalFrameReads == frameCount
    }

    /// 视觉/观察描述必须非空白、无 NUL、有界。
    static func isValidDescription(_ text: String) -> Bool {
        guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              text.count <= Self.maxDescriptionLength else { return false }
        return !text.unicodeScalars.contains("\0")
    }
}
