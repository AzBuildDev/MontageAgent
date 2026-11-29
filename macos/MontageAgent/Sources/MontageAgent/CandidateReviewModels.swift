import Foundation

enum CandidateReviewModelError: LocalizedError, Equatable {
    case invalidHandoff
    case invalidPreparedJob

    var errorDescription: String? {
        switch self {
        case .invalidHandoff:
            return "Bridge 返回的候选审核 handoff 不符合固定协议"
        case .invalidPreparedJob:
            return "Bridge 返回的候选本地视觉任务不符合固定协议"
        }
    }
}

struct CandidateReviewExecutableStep: Equatable, Sendable, Identifiable {
    let sequence: Int
    let batchID: String?
    let tool: String
    let action: String
    let params: JSONValue
    let readbackRequired: Bool

    var id: String { batchID ?? "\(sequence)-\(tool)-\(action)" }
}

/// A candidate-review handoff stays as the complete JSON value issued by the
/// canonical Bridge.  Re-encoding a partial Swift projection would drop plan,
/// placement and workspace fields, so the Bridge could no longer prove that a
/// Resolve readback belongs to the exact handoff it signed.
struct CandidateReviewDirective: Equatable, Sendable, Identifiable {
    enum Stage: String, CaseIterable, Codable, Equatable, Sendable {
        case bootstrap
        case duplicate
        case assembly
        case capture
        case repair
        case phase18aCapture = "phase18a_capture"
        case phase18aRepair = "phase18a_repair"

        var kind: String {
            switch self {
            case .bootstrap: return "candidate_review_bootstrap_handoff"
            case .duplicate: return "candidate_review_duplicate_handoff"
            case .assembly: return "candidate_review_assembly_handoff"
            case .capture: return "candidate_review_capture_handoff"
            case .repair: return "candidate_review_repair_handoff"
            case .phase18aCapture: return "phase18a_picture_capture_handoff"
            case .phase18aRepair: return "phase18a_picture_repair_handoff"
            }
        }

        var usesBatchResults: Bool { self == .capture || self == .repair }

        var isPhase18A: Bool { self == .phase18aCapture || self == .phase18aRepair }

        var boundaryNextAction: String {
            isPhase18A
                ? Phase18AExecutionGuard.boundaryNextAction
                : CandidateReviewExecutionGuard.boundaryNextAction
        }

        var displayName: String {
            switch self {
            case .bootstrap: return "探测原时间线"
            case .duplicate: return "建立审核副本"
            case .assembly: return "装配候选审核轨"
            case .capture: return "抓取修复前画面"
            case .repair: return "应用画面修复并复核"
            case .phase18aCapture: return "抓取成片副本画面"
            case .phase18aRepair: return "完成成片画面修复"
            }
        }
    }

    let handoff: JSONValue
    let stage: Stage
    let runID: String
    let manifestSHA256: String
    let planID: String?
    let steps: [CandidateReviewExecutableStep]
    let duplicateTimelineID: String?
    let duplicateTimelineName: String?

    var id: String { "\(runID)-\(manifestSHA256)-\(stage.rawValue)" }
    var kind: String { stage.kind }

    init(handoff: JSONValue) throws {
        guard case .object(let root) = handoff,
              root["schema_version"] == .number(1),
              case .string(let kind)? = root["kind"],
              let stage = Stage.allCases.first(where: { $0.kind == kind }),
              case .string(let runID)? = root["run_id"],
              MontageRunProjection.isValidRunID(runID),
              case .string(let manifestSHA)? = root["manifest_sha256"],
              MontageContextSnapshot.isValidSHA256(manifestSHA),
              root["requires_explicit_human_confirmation"] == .bool(true),
              root["live_executor"] == .string("davinci-resolve-pro"),
              Self.validApprovalPolicy(root["approval_policy"]) else {
            throw CandidateReviewModelError.invalidHandoff
        }

        let parsedSteps: [CandidateReviewExecutableStep]
        if stage.usesBatchResults {
            guard case .array(let rows)? = root["batches"], !rows.isEmpty else {
                throw CandidateReviewModelError.invalidHandoff
            }
            parsedSteps = try rows.enumerated().map { index, value in
                guard case .object(let row) = value,
                      case .string(let batchID)? = row["batch_id"], !batchID.isEmpty,
                      case .string(let tool)? = row["tool"],
                      case .string(let action)? = row["action"],
                      case .object? = row["params"],
                      row["readback_required"] == .bool(true),
                      row["requires_explicit_human_confirmation"] == .bool(true) else {
                    throw CandidateReviewModelError.invalidHandoff
                }
                return CandidateReviewExecutableStep(
                    sequence: index + 1,
                    batchID: batchID,
                    tool: tool,
                    action: action,
                    params: row["params"]!,
                    readbackRequired: true
                )
            }
        } else {
            guard case .array(let rows)? = root["request_steps"], !rows.isEmpty else {
                throw CandidateReviewModelError.invalidHandoff
            }
            parsedSteps = try rows.enumerated().map { index, value in
                guard case .object(let row) = value,
                      row["sequence"] == .number(Double(index + 1)),
                      case .string(let tool)? = row["tool"],
                      case .string(let action)? = row["action"],
                      case .object? = row["params"],
                      row["readback_required"] == .bool(true) else {
                    throw CandidateReviewModelError.invalidHandoff
                }
                return CandidateReviewExecutableStep(
                    sequence: index + 1,
                    batchID: nil,
                    tool: tool,
                    action: action,
                    params: row["params"]!,
                    readbackRequired: true
                )
            }
        }

        guard Self.hasClosedShape(stage: stage, steps: parsedSteps) else {
            throw CandidateReviewModelError.invalidHandoff
        }
        if stage == .bootstrap {
            guard root["execution_context"] == .string("production"),
                  case .string(let planID)? = root["plan_id"],
                  !planID.isEmpty,
                  !planID.unicodeScalars.contains("\0") else {
                throw CandidateReviewModelError.invalidHandoff
            }
            self.planID = planID
        } else {
            if let executionContext = root["execution_context"], executionContext != .string("production") {
                throw CandidateReviewModelError.invalidHandoff
            }
            if case .string(let value)? = root["plan_id"] {
                planID = value
            } else {
                planID = nil
            }
        }

        let workspace: [String: JSONValue]?
        if case .object(let value)? = root["review_workspace"] {
            workspace = value
        } else if case .object(let value)? = root["duplicate_timeline"] {
            workspace = value
        } else if case .object(let value)? = root["execution_workspace"] {
            workspace = value
        } else {
            workspace = nil
        }
        duplicateTimelineID = Self.string("duplicate_timeline_id", in: workspace)
            ?? Self.string("timeline_id", in: workspace)
        duplicateTimelineName = Self.string("duplicate_timeline_name", in: workspace)
            ?? Self.string("timeline_name", in: workspace)
        self.handoff = handoff
        self.stage = stage
        self.runID = runID
        manifestSHA256 = manifestSHA
        steps = parsedSteps
    }

    private static func hasClosedShape(stage: Stage, steps: [CandidateReviewExecutableStep]) -> Bool {
        let identities = steps.map { "\($0.tool).\($0.action)" }
        switch stage {
        case .bootstrap:
            return identities == [
                "resolve_control.launch", "project_manager.get_current", "timeline.list",
                "timeline.get_current", "timeline.probe_timeline_structure",
            ]
        case .duplicate:
            return identities == [
                "timeline.get_current", "timeline.duplicate", "timeline.list", "timeline.get_current",
                "timeline.probe_timeline_structure", "timeline.get_setting", "media_pool.phase18a_inventory_snapshot",
            ]
        case .assembly:
            return identities == [
                "timeline.set_current", "timeline.get_current", "timeline.add_track", "timeline.get_track_count",
                "timeline.get_current", "media_pool.append_to_timeline", "timeline.probe_timeline_structure",
                "timeline.set_current", "timeline.get_current", "timeline.probe_timeline_structure",
                "timeline.set_current", "timeline.get_current",
            ]
        case .capture:
            return steps.allSatisfy { $0.tool == "timeline" && $0.action == "candidate_review_capture" }
        case .repair:
            return steps.allSatisfy { $0.tool == "timeline" && $0.action == "candidate_review_apply_repairs" }
        case .phase18aCapture:
            guard steps.count >= 9 else { return false }
            let prefix = Array(identities.prefix(3))
            let suffix = Array(identities.suffix(5))
            let captures = identities.dropFirst(3).dropLast(5)
            return prefix == [
                "timeline.set_current", "timeline.get_current", "timeline.probe_timeline_structure",
            ]
                && !captures.isEmpty
                && captures.allSatisfy { $0 == "timeline.phase18a_picture_capture" }
                && suffix == [
                    "timeline.set_current", "timeline.get_current", "timeline.probe_timeline_structure",
                    "timeline.set_current", "timeline.get_current",
                ]
        case .phase18aRepair:
            guard steps.count >= 10 else { return false }
            let prefix = Array(identities.prefix(2))
            let suffix = Array(identities.suffix(7))
            let repairs = identities.dropFirst(2).dropLast(7)
            return prefix == ["timeline.set_current", "timeline.get_current"]
                && !repairs.isEmpty
                && repairs.allSatisfy { $0 == "timeline.phase18a_apply_picture_repairs" }
                && suffix == [
                    "timeline.probe_timeline_structure", "timeline.set_current", "timeline.get_current",
                    "timeline.probe_timeline_structure", "timeline.set_current", "timeline.get_current",
                    "timeline.probe_timeline_structure",
                ]
        }
    }

    private static func validApprovalPolicy(_ value: JSONValue?) -> Bool {
        guard case .object(let policy)? = value else { return false }
        return policy["human_approval_required"] == .bool(true)
            && policy["ephemeral_confirm_token_required_at_execution"] == .bool(true)
            && policy["confirm_token_persisted"] == .bool(false)
            && policy["timeline_versioning_required"] == .bool(true)
    }

    private static func string(_ key: String, in object: [String: JSONValue]?) -> String? {
        guard let object, case .string(let value)? = object[key], !value.isEmpty else { return nil }
        return value
    }
}

struct CandidateReviewHandoffResponse: Codable, Equatable {
    let handoff: JSONValue
    let summary: RunSummary
}

struct CandidateReviewStepResult: Codable, Equatable, Sendable {
    let sequence: Int
    let tool: String
    let action: String
    let result: JSONValue
}

struct CandidateReviewBatchResult: Codable, Equatable, Sendable {
    let batchID: String
    let tool: String
    let action: String
    let result: JSONValue

    enum CodingKeys: String, CodingKey {
        case batchID = "batch_id"
        case tool
        case action
        case result
    }
}

struct CandidateReviewOrderedExecution: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let handoff: JSONValue
    let results: [CandidateReviewStepResult]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case handoff
        case results
    }
}

struct CandidateReviewBatchExecution: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let handoff: JSONValue
    let batchResults: [CandidateReviewBatchResult]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case handoff
        case batchResults = "batch_results"
    }
}

enum CandidateReviewCompletion: Equatable, Sendable {
    case ordered(CandidateReviewDirective.Stage, CandidateReviewOrderedExecution)
    case batch(CandidateReviewDirective.Stage, CandidateReviewBatchExecution)

    var stage: CandidateReviewDirective.Stage {
        switch self {
        case .ordered(let stage, _), .batch(let stage, _): return stage
        }
    }
}

/// Agent result identity only.  The App always rebuilds the complete handoff
/// through the local Bridge before configuring the live guard.
struct CandidateReviewHandoffProjection: Equatable, Sendable {
    let runID: String
    let manifestSHA256: String
    let planID: String

    var passesValidation: Bool {
        MontageRunProjection.isValidRunID(runID)
            && MontageContextSnapshot.isValidSHA256(manifestSHA256)
            && !planID.isEmpty
            && !planID.unicodeScalars.contains("\0")
    }
}

struct CandidateReviewPreparedJob: Equatable, Sendable {
    enum Kind: String, Equatable, Sendable {
        case geometry = "candidate_geometry_review"
        case vision = "candidate_frame_review"
    }

    static let fixedModelID = ReferenceVisionPreparedJob.fixedModelID
    static let fixedModelRevision = ReferenceVisionPreparedJob.fixedModelRevision

    let payload: JSONValue
    let kind: Kind
    let jobID: String
    let runID: String
    let manifestSHA256: String
    let modelID: String
    let modelRevision: String
    let totalItems: Int
    let batchCount: Int

    init(jsonValue: JSONValue) throws {
        guard case .object(let object) = jsonValue,
              object["schema_version"] == .number(1),
              case .string(let rawKind)? = object["job_kind"],
              let kind = Kind(rawValue: rawKind),
              object["provider"] == .string("local_qwen"),
              object["input_kind"] == .string("frames"),
              object["model_id"] == .string(Self.fixedModelID),
              object["model_revision"] == .string(Self.fixedModelRevision),
              case .string(let jobID)? = object["job_id"], !jobID.isEmpty,
              case .string(let runID)? = object["run_id"], MontageRunProjection.isValidRunID(runID),
              case .string(let manifestSHA)? = object["manifest_sha256"],
              MontageContextSnapshot.isValidSHA256(manifestSHA),
              case .number(let totalValue)? = object["total_items"],
              totalValue.isFinite, totalValue.rounded() == totalValue, totalValue >= 1,
              case .number(let batchValue)? = object["batch_count"],
              batchValue.isFinite, batchValue.rounded() == batchValue,
              batchValue >= 1, batchValue <= totalValue,
              case .object? = object["plan"] else {
            throw CandidateReviewModelError.invalidPreparedJob
        }
        payload = jsonValue
        self.kind = kind
        self.jobID = jobID
        self.runID = runID
        manifestSHA256 = manifestSHA
        modelID = Self.fixedModelID
        modelRevision = Self.fixedModelRevision
        totalItems = Int(totalValue)
        batchCount = Int(batchValue)
    }

    var workerPlan: LocalVisionJobPlan {
        get throws { try LocalVisionJobPlan(jsonValue: payload) }
    }
}

struct CandidateReviewCaptureCompletionResponse: Codable, Equatable {
    let status: String
    let captureBundlePath: String
    let job: JSONValue
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case status
        case captureBundlePath = "capture_bundle_path"
        case job
        case summary
    }
}

struct Phase18APictureCaptureCompletionResponse: Codable, Equatable {
    let status: String
    let captureBundlePath: String
    let pendingReceiptPath: String
    let job: JSONValue
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case status
        case captureBundlePath = "capture_bundle_path"
        case pendingReceiptPath = "pending_receipt_path"
        case job
        case summary
    }
}

struct Phase18AGeometryImportResponse: Codable, Equatable {
    let status: String
    let handoff: JSONValue
    let summary: RunSummary
}

struct Phase18APictureRepairCompletionResponse: Codable, Equatable {
    let status: String
    let resultBundlePath: String
    let receiptSHA256: String
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case status
        case resultBundlePath = "result_bundle_path"
        case receiptSHA256 = "receipt_sha256"
        case summary
    }
}

struct CandidateReviewGeometryImportResponse: Codable, Equatable {
    let status: String
    let handoff: JSONValue
    let unresolvedCount: Int
    let conflictCount: Int
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case status
        case handoff
        case unresolvedCount = "unresolved_count"
        case conflictCount = "conflict_count"
        case summary
    }
}

struct CandidateReviewRepairCompletionResponse: Codable, Equatable {
    let status: String
    let workspaceReceiptPath: String
    let job: JSONValue
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case status
        case workspaceReceiptPath = "workspace_receipt_path"
        case job
        case summary
    }
}

struct CandidateReviewVisionImportResponse: Codable, Equatable {
    let status: String
    let reviewBundlePath: String
    let reviewWorkbench: Phase17ReviewWorkbench
    let conflictCount: Int
    let summary: RunSummary

    enum CodingKeys: String, CodingKey {
        case status
        case reviewBundlePath = "review_bundle_path"
        case reviewWorkbench = "review_workbench"
        case conflictCount = "conflict_count"
        case summary
    }
}

struct CandidateReviewJobState: Equatable, Sendable {
    enum Phase: String, Equatable, Sendable {
        case idle
        case resolveBootstrap = "resolve_bootstrap"
        case resolveDuplicate = "resolve_duplicate"
        case resolveAssembly = "resolve_assembly"
        case resolveCapture = "resolve_capture"
        case geometryPreparing = "geometry_preparing"
        case geometryQwen = "geometry_qwen"
        case geometryGemma = "geometry_gemma"
        case resolveRepair = "resolve_repair"
        case visionPreparing = "vision_preparing"
        case visionQwen = "vision_qwen"
        case visionGemma = "vision_gemma"
        case importing
        case previewReady = "preview_ready"
        case failed
        case cancelled
    }

    var phase: Phase = .idle
    var runID: String?
    var manifestSHA256: String?
    var jobID: String?
    var modelID: String?
    var modelRevision: String?
    var batchIndex = 0
    var batchCount = 0
    var completedItems = 0
    var totalItems = 0
    var currentItemID: String?
    var resultPath: String?
    var message: String?
    var startedAt: Date?
    var finishedAt: Date?

    var isRunning: Bool {
        switch phase {
        case .resolveBootstrap, .resolveDuplicate, .resolveAssembly, .resolveCapture,
             .geometryPreparing, .geometryQwen, .geometryGemma, .resolveRepair,
             .visionPreparing, .visionQwen, .visionGemma, .importing:
            return true
        case .idle, .previewReady, .failed, .cancelled:
            return false
        }
    }

    var isLocalModelRunning: Bool {
        switch phase {
        case .geometryPreparing, .geometryQwen, .geometryGemma,
             .visionPreparing, .visionQwen, .visionGemma, .importing:
            return true
        default:
            return false
        }
    }

    var progress: Double {
        guard totalItems > 0 else { return 0 }
        return min(1, max(0, Double(completedItems) / Double(totalItems)))
    }
}
