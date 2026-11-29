import AppKit
import AVKit
import CryptoKit
import SwiftUI

/// Retrieval v2 is a recall surface only. It never creates a run or mutates Resolve.
struct RetrievalSearchResponse: Decodable {
    let resultCount: Int
    let results: [RetrievalHit]

    enum CodingKeys: String, CodingKey {
        case resultCount = "result_count", results
    }

    func validated(expectedKind: RetrievalIndexKind? = nil) throws -> [RetrievalHit] {
        guard resultCount == results.count,
              results.allSatisfy({ $0.recallOnly && !$0.editingAuthorized && !$0.autoEdit
                  && !$0.clipID.isEmpty && $0.rank > 0
                  && !$0.source.relativePath.isEmpty
                  && $0.source.sourceSHA256.count == 64
                  && $0.source.sourceSHA256.allSatisfy({ $0.isASCII && $0.isHexDigit })
                  && $0.similarity.isFinite && $0.similarity >= -1 && $0.similarity <= 1
                  && $0.startSeconds.isFinite && $0.endSeconds.isFinite
                  && $0.startSeconds >= 0 && $0.endSeconds > $0.startSeconds
                  && $0.conflictCount == $0.conflicts.count
                  && $0.conflicts.allSatisfy({
                      $0.conflictIndex >= 0 && ["hard", "soft"].contains($0.kind)
                          && !$0.field.isEmpty && !$0.detail.isEmpty
                  }) }) else {
            throw RetrievalUIError.invalidResult
        }
        if expectedKind == .localVerified {
            guard results.allSatisfy({
                $0.retrievalKind == RetrievalIndexKind.localVerified.rawValue
                    && $0.indexStatus == "verified_local"
                    && $0.reviewMode == "local_verified"
                    && $0.semanticStatus == "verified"
                    && $0.conflictCount == 0
                    && $0.similarity == 0
                    && $0.candidateID?.isEmpty == false
                    && $0.summary?.isEmpty == false
            }) else { throw RetrievalUIError.invalidResult }
        }
        return results
    }
}

struct RetrievalHit: Decodable, Identifiable {
    struct Source: Decodable, Hashable {
        let relativePath: String
        let sourceSHA256: String
        enum CodingKeys: String, CodingKey {
            case relativePath = "relative_path", sourceSHA256 = "source_sha256"
        }
    }

    struct Conflict: Decodable, Identifiable, Equatable {
        let conflictIndex: Int
        let kind: String
        let field: String
        let detail: String
        var id: String { "\(conflictIndex):\(kind):\(field)" }

        enum CodingKeys: String, CodingKey {
            case conflictIndex = "conflict_index", kind, field, detail
        }
    }

    let clipID: String
    let rank: Int
    let similarity: Double
    let source: Source
    let startSeconds: Double
    let endSeconds: Double
    let indexStatus: String
    let reviewMode: String
    let semanticStatus: String
    let conflictCount: Int
    let adjudicationReasons: [String]?
    let conflicts: [Conflict]
    let recallOnly: Bool
    let editingAuthorized: Bool
    let autoEdit: Bool
    let retrievalKind: String?
    let candidateID: String?
    let summary: String?
    let camera: String?
    var id: String { "\(clipID):\(rank)" }

    enum CodingKeys: String, CodingKey {
        case clipID = "clip_id", rank, similarity, source
        case startSeconds = "start_seconds", endSeconds = "end_seconds"
        case indexStatus = "index_status", recallOnly = "recall_only"
        case reviewMode = "review_mode", semanticStatus = "semantic_status"
        case conflictCount = "conflict_count", conflicts
        case adjudicationReasons = "adjudication_reasons"
        case editingAuthorized = "editing_authorized", autoEdit = "auto_edit"
        case retrievalKind = "retrieval_kind", candidateID = "candidate_id", summary, camera
    }

    var reviewModeTitle: String {
        switch reviewMode {
        case "fast": return "单模型快速"
        case "standard": return "双模型标准"
        case "conflict_review": return "双模型冲突复核"
        case "local_verified": return "本地人工验收"
        default: return reviewMode
        }
    }

    var reasonTitles: String {
        (adjudicationReasons ?? []).map {
            switch $0 {
            case "hard_conflict": return "事实冲突"
            case "soft_conflict": return "解释存在分歧"
            case "role_completeness": return "审核角色信息不完整"
            case "report_completeness": return "报告信息不完整"
            case "structured_list_asymmetry": return "两模型的结构化描述不一致"
            default: return $0
            }
        }.joined(separator: "、")
    }
}

enum RetrievalIndexKind: String, CaseIterable, Identifiable {
    case windowsV2 = "windows_v2"
    case localVerified = "local_verified"
    var id: Self { self }
    var title: String {
        switch self {
        case .windowsV2: return "Windows Retrieval v2"
        case .localVerified: return "本地已验证 FTS"
        }
    }
}

struct RetrievalActiveIndex: Decodable {
    let databasePath: String
    enum CodingKeys: String, CodingKey { case databasePath = "database_path" }
}

struct LocalCandidateReviewHandoffReceipt: Decodable, Equatable {
    let format: String
    let status: String
    let handoffPath: String
    let handoffSHA256: String
    let handoffFileSHA256: String
    let databaseSHA256: String
    let contractSHA256: String
    let candidateCount: Int
    let candidateIDs: [String]
    let recallOnly: Bool
    let editingAuthorized: Bool
    let phase17Compatible: Bool
    let runCreated: Bool
    let nextAction: String
    let reusedExisting: Bool

    enum CodingKeys: String, CodingKey {
        case format, status
        case handoffPath = "handoff_path", handoffSHA256 = "handoff_sha256"
        case handoffFileSHA256 = "handoff_file_sha256"
        case databaseSHA256 = "database_sha256", contractSHA256 = "contract_sha256"
        case candidateCount = "candidate_count", candidateIDs = "candidate_ids"
        case recallOnly = "recall_only", editingAuthorized = "editing_authorized"
        case phase17Compatible = "phase17_compatible", runCreated = "run_created"
        case nextAction = "next_action", reusedExisting = "reused_existing"
    }

    func validated(workspaceRoot: String, expectedCandidateIDs: [String]) throws -> Self {
        let lowerHex = CharacterSet(charactersIn: "0123456789abcdef")
        func validSHA(_ value: String) -> Bool {
            value.count == 64 && value.unicodeScalars.allSatisfy(lowerHex.contains)
        }
        let workspace = URL(fileURLWithPath: workspaceRoot, isDirectory: true)
            .resolvingSymlinksInPath().standardizedFileURL
        let handoff = URL(fileURLWithPath: handoffPath)
            .resolvingSymlinksInPath().standardizedFileURL
        guard format == "montage-local-candidate-review-preparation-handoff-1",
              status == "source_verified_awaiting_native_v9_evidence",
              validSHA(handoffSHA256), validSHA(handoffFileSHA256),
              validSHA(databaseSHA256), validSHA(contractSHA256),
              candidateCount == candidateIDs.count,
              candidateIDs == expectedCandidateIDs,
              Set(candidateIDs).count == candidateIDs.count,
              !candidateIDs.isEmpty, candidateIDs.count <= 15,
              recallOnly, !editingAuthorized, !phase17Compatible, !runCreated,
              nextAction == "prepare_native_v9_material_evidence",
              handoff.lastPathComponent == "local-candidate-review-preparation-handoff.json",
              handoff.deletingLastPathComponent().lastPathComponent == handoffSHA256,
              handoff.path.hasPrefix(workspace.path + "/local_candidate_handoffs/"),
              FileManager.default.fileExists(atPath: handoff.path) else {
            throw RetrievalUIError.invalidHandoff
        }
        let values = try handoff.resourceValues(forKeys: [
            .isRegularFileKey, .isSymbolicLinkKey, .fileSizeKey,
        ])
        guard values.isRegularFile == true, values.isSymbolicLink != true,
              let fileSize = values.fileSize, fileSize > 0, fileSize <= 4 * 1024 * 1024 else {
            throw RetrievalUIError.invalidHandoff
        }
        let bytes = try Data(contentsOf: handoff, options: .mappedIfSafe)
        let actualFileSHA256 = SHA256.hash(data: bytes)
            .map { String(format: "%02x", $0) }.joined()
        guard actualFileSHA256 == handoffFileSHA256 else {
            throw RetrievalUIError.invalidHandoff
        }
        return self
    }
}

enum LocalCandidateReviewHandoffRequest {
    static func parameters(configuration: AppConfiguration, databasePath: String,
                           mediaRoot: String, query: String,
                           hits: [RetrievalHit]) throws -> [String: JSONValue] {
        guard !hits.isEmpty, hits.count <= 15,
              !query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              hits.allSatisfy({
                  $0.retrievalKind == RetrievalIndexKind.localVerified.rawValue
                      && $0.recallOnly && !$0.editingAuthorized && !$0.autoEdit
                      && $0.candidateID?.isEmpty == false
                      && $0.summary?.isEmpty == false
              }) else { throw RetrievalUIError.invalidHandoff }
        let selections: [JSONValue] = try hits.map { hit in
            guard let candidateID = hit.candidateID, let summary = hit.summary else {
                throw RetrievalUIError.invalidHandoff
            }
            return .object([
                "candidate_id": .string(candidateID),
                "clip_id": .string(hit.clipID),
                "relative_path": .string(hit.source.relativePath),
                "source_sha256": .string(hit.source.sourceSHA256.lowercased()),
                "start_seconds": .number(hit.startSeconds),
                "end_seconds": .number(hit.endSeconds),
                "summary": .string(summary),
                "camera": .string(hit.camera ?? ""),
            ])
        }
        return [
            "workspace_root": .string(configuration.workspaceRoot),
            "database_path": .string(databasePath),
            "contract_path": .string((databasePath as NSString).deletingLastPathComponent
                + "/LOCAL_SEMANTIC_INDEX.json"),
            "media_root": .string(mediaRoot),
            "query": .string(query),
            "selections": .array(selections),
        ]
    }
}

struct LocalCandidateNativeV9Coverage: Decodable, Equatable {
    struct NativeV9: Decodable, Equatable {
        let databasePath: String
        let semanticDatabaseSHA256: String
        let materialInventorySHA256: String
        enum CodingKeys: String, CodingKey {
            case databasePath = "database_path"
            case semanticDatabaseSHA256 = "semantic_database_sha256"
            case materialInventorySHA256 = "material_inventory_sha256"
        }
    }
    struct EvidenceIdentity: Decodable, Equatable {
        let evidenceID: String
        let evidenceSHA256: String
        enum CodingKeys: String, CodingKey {
            case evidenceID = "evidence_id", evidenceSHA256 = "evidence_sha256"
        }
    }
    struct Segment: Decodable, Equatable {
        let segmentIndex: Int
        let startSeconds: Double
        let endSeconds: Double
        let currentIndexSHA256: String
        let editingPolicyVersion: String
        let editingPolicySHA256: String
        let chunkID: String
        let segmentProvenanceReceiptSHA256: String
        let evidenceIdentities: [EvidenceIdentity]
        enum CodingKeys: String, CodingKey {
            case segmentIndex = "segment_index", startSeconds = "start_seconds"
            case endSeconds = "end_seconds", currentIndexSHA256 = "current_index_sha256"
            case editingPolicyVersion = "editing_policy_version"
            case editingPolicySHA256 = "editing_policy_sha256", chunkID = "chunk_id"
            case segmentProvenanceReceiptSHA256 = "segment_provenance_receipt_sha256"
            case evidenceIdentities = "evidence_identities"
        }
    }
    struct Candidate: Decodable, Equatable {
        let ordinal: Int
        let candidateID: String
        let sourceSHA256: String
        let sourceInSeconds: Double
        let sourceOutSeconds: Double
        let nativeClipID: String?
        let nativeAttemptID: String?
        let segments: [Segment]
        let status: String
        let reason: String?
        enum CodingKeys: String, CodingKey {
            case ordinal, candidateID = "candidate_id", sourceSHA256 = "source_sha256"
            case sourceInSeconds = "source_in_seconds", sourceOutSeconds = "source_out_seconds"
            case nativeClipID = "native_clip_id", nativeAttemptID = "native_attempt_id"
            case segments, status, reason
        }
    }
    struct Authority: Decodable, Equatable {
        let recallOnly: Bool
        let editingAuthorized: Bool
        let phase17Compatible: Bool
        let runCreated: Bool
        enum CodingKeys: String, CodingKey {
            case recallOnly = "recall_only", editingAuthorized = "editing_authorized"
            case phase17Compatible = "phase17_compatible", runCreated = "run_created"
        }
    }

    let schemaVersion: Int
    let format: String
    let status: String
    let localHandoffSHA256: String
    let nativeV9: NativeV9
    let candidateCount: Int
    let availableCount: Int
    let missingCount: Int
    let candidates: [Candidate]
    let authority: Authority
    let nextAction: String
    let coverageSHA256: String

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", format, status, candidates, authority
        case localHandoffSHA256 = "local_handoff_sha256", nativeV9 = "native_v9"
        case candidateCount = "candidate_count", availableCount = "available_count"
        case missingCount = "missing_count", nextAction = "next_action"
        case coverageSHA256 = "coverage_sha256"
    }

    func validated(workspaceRoot: String, expectedHandoffSHA256: String,
                   expectedCandidateIDs: [String]) throws -> Self {
        let lowerHex = CharacterSet(charactersIn: "0123456789abcdef")
        func validSHA(_ value: String) -> Bool {
            value.count == 64 && value.unicodeScalars.allSatisfy(lowerHex.contains)
        }
        func continuouslyCoversSelection(_ candidate: Candidate) -> Bool {
            let ordered = candidate.segments.sorted {
                ($0.startSeconds, $0.endSeconds, $0.segmentIndex)
                    < ($1.startSeconds, $1.endSeconds, $1.segmentIndex)
            }
            var cursor = candidate.sourceInSeconds
            for segment in ordered {
                let start = max(candidate.sourceInSeconds, segment.startSeconds)
                let end = min(candidate.sourceOutSeconds, segment.endSeconds)
                if end <= start { continue }
                if start > cursor + 1e-9 { return false }
                cursor = max(cursor, end)
                if cursor >= candidate.sourceOutSeconds - 1e-9 { return true }
            }
            return false
        }
        let candidateIDs = candidates.map(\.candidateID)
        let ready = status == "native_v9_evidence_available"
        let missing = status == "requires_native_v9_analysis"
        let workspace = URL(fileURLWithPath: workspaceRoot, isDirectory: true)
            .resolvingSymlinksInPath().standardizedFileURL
        let semanticRoot = workspace.appendingPathComponent("semantic_databases", isDirectory: true)
            .resolvingSymlinksInPath().standardizedFileURL
        guard (nativeV9.databasePath as NSString).isAbsolutePath else {
            throw RetrievalUIError.invalidHandoff
        }
        let nativeDatabase = URL(fileURLWithPath: nativeV9.databasePath)
            .resolvingSymlinksInPath().standardizedFileURL
        guard schemaVersion == 1, format == "montage-local-candidate-native-v9-coverage-1",
              ready || missing, localHandoffSHA256 == expectedHandoffSHA256,
              validSHA(localHandoffSHA256), validSHA(nativeV9.semanticDatabaseSHA256),
              validSHA(nativeV9.materialInventorySHA256), validSHA(coverageSHA256),
              candidateCount == candidates.count, candidateCount == expectedCandidateIDs.count,
              candidateIDs == expectedCandidateIDs, Set(candidateIDs).count == candidateIDs.count,
              candidateCount > 0, candidateCount <= 15,
              availableCount >= 0, missingCount >= 0,
              availableCount + missingCount == candidateCount,
              authority.recallOnly, !authority.editingAuthorized,
              !authority.phase17Compatible, !authority.runCreated,
              nativeDatabase.path.hasPrefix(semanticRoot.path + "/") else {
            throw RetrievalUIError.invalidHandoff
        }
        for (index, candidate) in candidates.enumerated() {
            guard candidate.ordinal == index + 1, validSHA(candidate.sourceSHA256),
                  candidate.sourceInSeconds.isFinite, candidate.sourceOutSeconds.isFinite,
                  candidate.sourceInSeconds >= 0,
                  candidate.sourceOutSeconds > candidate.sourceInSeconds else {
                throw RetrievalUIError.invalidHandoff
            }
            for segment in candidate.segments {
                guard segment.segmentIndex >= 0, segment.startSeconds.isFinite,
                      segment.endSeconds.isFinite, segment.startSeconds >= 0,
                      segment.endSeconds > segment.startSeconds,
                      validSHA(segment.currentIndexSHA256),
                      !segment.editingPolicyVersion.isEmpty,
                      validSHA(segment.editingPolicySHA256), !segment.chunkID.isEmpty,
                      validSHA(segment.segmentProvenanceReceiptSHA256),
                      Set(segment.evidenceIdentities.map(\.evidenceID)).count == segment.evidenceIdentities.count,
                      segment.evidenceIdentities.allSatisfy({
                          !$0.evidenceID.isEmpty && validSHA($0.evidenceSHA256)
                      }) else {
                    throw RetrievalUIError.invalidHandoff
                }
            }
            if candidate.status == "native_v9_evidence_available" {
                guard candidate.reason == nil, candidate.nativeClipID?.isEmpty == false,
                      candidate.nativeAttemptID?.isEmpty == false,
                      !candidate.segments.isEmpty,
                      continuouslyCoversSelection(candidate) else {
                    throw RetrievalUIError.invalidHandoff
                }
            }
        }
        if ready {
            guard availableCount == candidateCount, missingCount == 0,
                  candidates.allSatisfy({ $0.status == "native_v9_evidence_available" }),
                  nextAction == "select_openmontage_intent_and_build_deterministic_candidate_set" else {
                throw RetrievalUIError.invalidHandoff
            }
        } else {
            let allowed = Set(["missing_native_v9_source", "ambiguous_native_v9_source", "native_v9_range_not_covered"])
            guard missingCount > 0,
                  candidates.filter({ $0.status != "native_v9_evidence_available" }).count == missingCount,
                  candidates.allSatisfy({ $0.status == "native_v9_evidence_available" || allowed.contains($0.status) }),
                  nextAction == "generate_missing_native_v9_evidence" else {
                throw RetrievalUIError.invalidHandoff
            }
            for candidate in candidates where candidate.status != "native_v9_evidence_available" {
                guard candidate.reason?.isEmpty == false else { throw RetrievalUIError.invalidHandoff }
                if candidate.status == "missing_native_v9_source"
                    || candidate.status == "ambiguous_native_v9_source" {
                    guard candidate.nativeClipID == nil, candidate.nativeAttemptID == nil,
                          candidate.segments.isEmpty else { throw RetrievalUIError.invalidHandoff }
                } else {
                    guard candidate.nativeClipID?.isEmpty == false,
                          candidate.nativeAttemptID?.isEmpty == false else {
                        throw RetrievalUIError.invalidHandoff
                    }
                }
            }
        }
        return self
    }
}

@MainActor
enum LocalCandidateCreativeTransfer {
    static func apply(query: String, coverage: LocalCandidateNativeV9Coverage,
                      workspaceRoot: String, store: MontageOrchestrationStore) -> Bool {
        let idea = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard MontageContextSnapshot.isValidIdeaContent(idea),
              MontageContextSnapshot.isNonBlank(idea),
              (try? coverage.validated(
                workspaceRoot: workspaceRoot,
                expectedHandoffSHA256: coverage.localHandoffSHA256,
                expectedCandidateIDs: coverage.candidates.map(\.candidateID)
              )) != nil,
              coverage.status == "native_v9_evidence_available" else { return false }
        store.updateMode(.create)
        store.updateIdea(idea)
        store.updateMaterialSource(.database(
            path: coverage.nativeV9.databasePath,
            expectedSHA256: coverage.nativeV9.semanticDatabaseSHA256
        ))
        return true
    }
}

enum LocalCandidateNativeV9CoverageRequest {
    static func parameters(configuration: AppConfiguration,
                           receipt: LocalCandidateReviewHandoffReceipt) -> [String: JSONValue] {
        [
            "workspace_root": .string(configuration.workspaceRoot),
            "handoff_path": .string(receipt.handoffPath),
            "expected_handoff_sha256": .string(receipt.handoffSHA256),
            "expected_handoff_file_sha256": .string(receipt.handoffFileSHA256),
        ]
    }
}

enum RetrievalResultFilter: String, CaseIterable, Identifiable {
    case all, selected, verified

    var id: Self { self }
    var title: String {
        switch self {
        case .all: return "全部"
        case .selected: return "已选择"
        case .verified: return "已验证"
        }
    }
}

struct RetrievalSourceKey: Hashable {
    let root: String
    let relativePath: String
    let sourceSHA256: String
}

struct RetrievalShortlistState {
    var selectedIDs: Set<String> = []
    var verifiedSources: [RetrievalSourceKey: URL] = [:]

    mutating func reconcile(with hits: [RetrievalHit]) {
        selectedIDs.formIntersection(Set(hits.map(\.id)))
    }

    mutating func setSelected(_ selected: Bool, hit: RetrievalHit) {
        if selected { selectedIDs.insert(hit.id) } else { selectedIDs.remove(hit.id) }
    }

    func sourceKey(for hit: RetrievalHit, root: String) -> RetrievalSourceKey {
        RetrievalSourceKey(
            root: URL(fileURLWithPath: root, isDirectory: true).standardizedFileURL.path,
            relativePath: hit.source.relativePath,
            sourceSHA256: hit.source.sourceSHA256.lowercased()
        )
    }

    func verifiedURL(for hit: RetrievalHit, root: String) -> URL? {
        verifiedSources[sourceKey(for: hit, root: root)]
    }

    mutating func markVerified(_ url: URL, hit: RetrievalHit, root: String) {
        verifiedSources[sourceKey(for: hit, root: root)] = url
    }

    mutating func clearVerification() { verifiedSources.removeAll() }
}

enum RetrievalUIError: LocalizedError {
    case invalidResult, invalidRelativePath, missingMedia, outsideRoot, hashMismatch, invalidHandoff

    var errorDescription: String? {
        switch self {
        case .invalidResult: return "检索结果不符合只读候选约束"
        case .invalidRelativePath: return "结果中的素材相对路径无效"
        case .missingMedia: return "本地素材不存在；请指定包含原视频的素材根目录"
        case .outsideRoot: return "素材路径越出了所选根目录"
        case .hashMismatch: return "本地视频 SHA-256 与索引不一致，不能预览或定位"
        case .invalidHandoff: return "严格复核准备交接与当前已验证召回清单不一致"
        }
    }
}

enum RetrievalMediaBinding {
    static func bind(source: RetrievalHit.Source, root: String) throws -> URL {
        let components = source.relativePath.split(separator: "/", omittingEmptySubsequences: false)
        guard !source.relativePath.hasPrefix("/"), !components.isEmpty,
              components.allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." && !$0.contains("\\") }),
              source.sourceSHA256.count == 64,
              source.sourceSHA256.allSatisfy({ $0.isHexDigit }) else {
            throw RetrievalUIError.invalidRelativePath
        }
        let rootURL = URL(fileURLWithPath: root, isDirectory: true).resolvingSymlinksInPath().standardizedFileURL
        let fileURL = components.reduce(rootURL) { $0.appendingPathComponent(String($1)) }
            .resolvingSymlinksInPath().standardizedFileURL
        guard fileURL.path.hasPrefix(rootURL.path + "/") else { throw RetrievalUIError.outsideRoot }
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: fileURL.path, isDirectory: &isDirectory), !isDirectory.boolValue else {
            throw RetrievalUIError.missingMedia
        }
        let handle = try FileHandle(forReadingFrom: fileURL)
        defer { try? handle.close() }
        var hasher = SHA256()
        while let data = try handle.read(upToCount: 1024 * 1024), !data.isEmpty {
            hasher.update(data: data)
        }
        let actual = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        guard actual.caseInsensitiveCompare(source.sourceSHA256) == .orderedSame else {
            throw RetrievalUIError.hashMismatch
        }
        return fileURL
    }
}

struct RetrievalSearchContext: Equatable {
    let configuration: AppConfiguration
    let bridgePath: String
    let kind: RetrievalIndexKind
    let database: String
    let modelLock: String
    let mediaRoot: String
    let query: String
    let topK: Int

    init(configuration: AppConfiguration, bridgePath: String,
         kind: RetrievalIndexKind = .windowsV2, database: String,
         modelLock: String, mediaRoot: String = "", query: String, topK: Int) {
        self.configuration = configuration; self.bridgePath = bridgePath
        self.kind = kind; self.database = database; self.modelLock = modelLock
        self.mediaRoot = mediaRoot; self.query = query; self.topK = topK
    }
}

/// One recall request at a time. Cancellation waits for Bridge cleanup before
/// permitting another request; a changed context cannot publish a late result.
@MainActor
final class RetrievalSearchController: ObservableObject {
    @Published var hits: [RetrievalHit] = []
    @Published var status = ""
    @Published private(set) var isSearching = false
    @Published private(set) var isStopping = false
    private var task: Task<Void, Never>?
    private var responseOwner = UUID()
    private var stopMessage: String?
    private let request: (RetrievalSearchContext) async throws -> RetrievalSearchResponse

    init(request: ((RetrievalSearchContext) async throws -> RetrievalSearchResponse)? = nil) {
        self.request = request ?? { context in
            let client = BridgeClient(configuration: context.configuration, bridgePath: context.bridgePath)
            switch context.kind {
            case .windowsV2:
                return try await client.request("search_retrieval_v2", params: [
                    "workspace_root": .string(context.configuration.workspaceRoot),
                    "database_path": .string(context.database),
                    "contract_path": .string((context.database as NSString).deletingLastPathComponent + "/RETRIEVAL_V2_CONTRACT.json"),
                    "model_bundle_lock": .string(context.modelLock),
                    "query": .string(context.query),
                    "top_k": .number(Double(context.topK)),
                ], as: RetrievalSearchResponse.self, timeout: 120)
            case .localVerified:
                return try await client.request("search_local_semantic_index", params: [
                    "workspace_root": .string(context.configuration.workspaceRoot),
                    "database_path": .string(context.database),
                    "contract_path": .string((context.database as NSString).deletingLastPathComponent + "/LOCAL_SEMANTIC_INDEX.json"),
                    "media_root": .string(context.mediaRoot),
                    "query": .string(context.query),
                    "top_k": .number(Double(context.topK)),
                ], as: RetrievalSearchResponse.self, timeout: 30)
            }
        }
    }

    func start(_ context: RetrievalSearchContext) {
        guard task == nil else { return }
        responseOwner = UUID()
        let owner = responseOwner
        hits = []
        isSearching = true
        status = context.kind == .windowsV2
            ? "正在本地编码查询并搜索只读索引…"
            : "正在搜索本地人工验收 FTS 索引…"
        task = Task {
            defer {
                task = nil
                isSearching = false
                isStopping = false
                if let stopMessage { status = stopMessage }
                stopMessage = nil
            }
            do {
                let response = try await request(context)
                guard responseOwner == owner, !Task.isCancelled else { return }
                hits = try response.validated(expectedKind: context.kind)
                status = "返回 \(hits.count) 条只读候选。预览前会核对本地原视频 SHA-256。"
            } catch {
                guard responseOwner == owner, !Task.isCancelled else { return }
                status = "检索失败：\(error.localizedDescription)"
            }
        }
    }

    func cancel(message: String = "检索已停止；没有修改数据库、素材或剪辑任务。", clearResults: Bool = false) {
        responseOwner = UUID()
        if clearResults { hits = [] }
        guard let task else { status = message; return }
        stopMessage = message
        isStopping = true
        status = "正在停止检索，等待本次进程退出…"
        task.cancel()
    }
}

struct RetrievalView: View {
    let onOpenNewRun: () -> Void

    init(onOpenNewRun: @escaping () -> Void = {}) {
        self.onOpenNewRun = onOpenNewRun
    }

    @EnvironmentObject private var model: AppModel
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @AppStorage("montage.retrieval.indexKind") private var indexKindRaw = RetrievalIndexKind.windowsV2.rawValue
    @AppStorage("montage.retrieval.database") private var database = ""
    @AppStorage("montage.retrieval.localDatabase") private var localDatabase = ""
    @AppStorage("montage.retrieval.modelLock") private var modelLock = ""
    @AppStorage("montage.retrieval.mediaRoot") private var mediaRoot = ""
    @State private var query = ""
    @State private var indexSettingsExpanded = false
    @State private var shortlistCopied = false
    @StateObject private var searchState = RetrievalSearchController()
    @State private var isLoadingActiveIndex = false
    @State private var activeIndexTask: Task<Void, Never>?
    @State private var activeIndexRequestID = UUID()
    @State private var importPresented = false
    @State private var localImportPresented = false
    @State private var bindingID: String?
    @State private var isBatchVerifying = false
    @State private var playback: RetrievalPlayback?
    @State private var conflictReview: RetrievalConflictReview?
    @State private var topK = 10
    @State private var resultFilter: RetrievalResultFilter = .all
    @State private var shortlist = RetrievalShortlistState()
    @State private var isPreparingLocalHandoff = false
    @State private var localHandoffReceipt: LocalCandidateReviewHandoffReceipt?
    @State private var isInspectingLocalV9Coverage = false
    @State private var localV9Coverage: LocalCandidateNativeV9Coverage?

    private var hits: [RetrievalHit] { searchState.hits }
    private var indexKind: RetrievalIndexKind {
        RetrievalIndexKind(rawValue: indexKindRaw) ?? .windowsV2
    }
    private var selectedDatabase: String {
        indexKind == .windowsV2 ? database : localDatabase
    }
    private var isSearching: Bool { searchState.isSearching }
    private var status: String {
        get { searchState.status }
        nonmutating set { searchState.status = newValue }
    }

    private var filteredHits: [RetrievalHit] {
        switch resultFilter {
        case .all: return hits
        case .selected: return hits.filter { shortlist.selectedIDs.contains($0.id) }
        case .verified: return hits.filter { shortlist.verifiedURL(for: $0, root: mediaRoot) != nil }
        }
    }

    private var selectedHits: [RetrievalHit] {
        hits.filter { shortlist.selectedIDs.contains($0.id) }
    }

    private var selectedVerifiedCount: Int {
        selectedHits.filter { shortlist.verifiedURL(for: $0, root: mediaRoot) != nil }.count
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            MontagePageTitle("找素材")
            HStack {
                TextField("描述要找的画面，例如雪山航拍", text: $query)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit(search)
                Button("搜索素材", action: search)
                    .buttonStyle(.borderedProminent)
                    .disabled(isSearching || isLoadingActiveIndex || query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                if isSearching {
                    ProgressView().controlSize(.small)
                    Button(searchState.isStopping ? "正在停止…" : "停止搜索") { searchState.cancel() }
                        .disabled(searchState.isStopping)
                }
                Stepper("结果数量 \(topK)", value: $topK, in: 1...50)
                    .fixedSize()
            }
            DisclosureGroup("设置素材库", isExpanded: $indexSettingsExpanded) {
                VStack(alignment: .leading, spacing: 6) {
                    Picker("索引类型", selection: $indexKindRaw) {
                        ForEach(RetrievalIndexKind.allCases) { kind in
                            Text(kind.title).tag(kind.rawValue)
                        }
                    }.pickerStyle(.segmented)
                    if indexKind == .windowsV2 {
                        pathRow("v2 数据库", value: $database, directory: false)
                    } else {
                        pathRow("本地验证库", value: $localDatabase, directory: false)
                    }
                    Button("加载已导入的索引", action: loadActiveIndex)
                        .disabled(isSearching || isLoadingActiveIndex)
                    if indexKind == .windowsV2 {
                        Button("导入 Windows 索引…") { importPresented = true }
                            .disabled(isSearching || isLoadingActiveIndex)
                        pathRow("SigLIP2 锁文件", value: $modelLock, directory: false)
                    } else {
                        Button("导入本地已验证索引…") { localImportPresented = true }
                            .disabled(isSearching || isLoadingActiveIndex)
                    }
                    pathRow("本地素材根目录", value: $mediaRoot, directory: true)
                }
                .padding(4)
            }
            if !status.isEmpty {
                Text(status).font(.callout).foregroundStyle(.secondary)
            }
            if !hits.isEmpty { shortlistControls }
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 10) {
                    ForEach(filteredHits) { hit in
                        GroupBox {
                            VStack(alignment: .leading, spacing: 6) {
                                HStack {
                                    Toggle("", isOn: selectionBinding(for: hit)).labelsHidden()
                                    Text("#\(hit.rank)  \(hit.source.relativePath)").font(.headline)
                                    Spacer()
                                    if shortlist.verifiedURL(for: hit, root: mediaRoot) != nil {
                                        Label("源文件已验证", systemImage: "checkmark.seal.fill")
                                            .font(.caption).foregroundStyle(.green)
                                    }
                                }
                                if hit.retrievalKind == RetrievalIndexKind.localVerified.rawValue {
                                    Text(String(format: "%.3f–%.3f 秒 · FTS 顺序 #%d · %@ · %@", hit.startSeconds, hit.endSeconds, hit.rank, hit.reviewModeTitle, hit.indexStatus))
                                } else {
                                    Text(String(format: "%.3f–%.3f 秒 · 相似度 %.4f · %@ · %@", hit.startSeconds, hit.endSeconds, hit.similarity, hit.reviewModeTitle, hit.indexStatus))
                                }
                                if let summary = hit.summary, !summary.isEmpty { Text(summary) }
                                if let camera = hit.camera, !camera.isEmpty {
                                    Text("镜头：\(camera)").font(.caption).foregroundStyle(.secondary)
                                }
                                Text("语义状态：\(hit.semanticStatus) · 分歧 \(hit.conflictCount) 项")
                                    .font(.caption).foregroundStyle(.secondary)
                                if !hit.reasonTitles.isEmpty {
                                    Text("复核原因：\(hit.reasonTitles)")
                                        .font(.caption).foregroundStyle(.secondary)
                                }
                                Text("仅召回 · 未授权剪辑 · SHA \(hit.source.sourceSHA256.prefix(12))…")
                                    .foregroundStyle(.orange)
                                HStack {
                                    Button("验证并预览") { bind(hit, reveal: false) }
                                    Button("验证并在 Finder 中显示") { bind(hit, reveal: true) }
                                    if hit.conflictCount > 0 {
                                        Button("查看分歧（\(hit.conflictCount)）") {
                                            conflictReview = RetrievalConflictReview(hit: hit)
                                        }
                                    }
                                    if bindingID == hit.id { ProgressView().controlSize(.small) }
                                }
                                .disabled(bindingID != nil)
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                }
            }
        }
        .padding(20)
        .task {
            if selectedDatabase.isEmpty { loadActiveIndex() }
        }
        .onChange(of: database) { _, _ in
            cancelActiveIndexRead()
            searchState.cancel(message: "索引已变化，请重新搜索。", clearResults: true)
            shortlist = RetrievalShortlistState()
            localHandoffReceipt = nil
            localV9Coverage = nil
            playback = nil
            conflictReview = nil
        }
        .onChange(of: localDatabase) { _, _ in
            cancelActiveIndexRead()
            searchState.cancel(message: "本地索引已变化，请重新搜索。", clearResults: true)
            shortlist = RetrievalShortlistState()
            localHandoffReceipt = nil
            localV9Coverage = nil
            playback = nil
            conflictReview = nil
        }
        .onChange(of: indexKindRaw) { _, _ in
            cancelActiveIndexRead()
            searchState.cancel(message: "索引类型已变化，请重新搜索。", clearResults: true)
            shortlist = RetrievalShortlistState()
            localHandoffReceipt = nil
            localV9Coverage = nil
            playback = nil
            conflictReview = nil
        }
        .onChange(of: query) { _, _ in
            guard localHandoffReceipt != nil || localV9Coverage != nil else { return }
            localHandoffReceipt = nil
            localV9Coverage = nil
            status = "检索词已变化；此前的候选交接与 native v9 覆盖绑定已失效。"
        }
        .onChange(of: modelLock) { _, _ in
            searchState.cancel(message: "模型连接已变化，请重新搜索。", clearResults: true)
            shortlist = RetrievalShortlistState()
            localHandoffReceipt = nil
            localV9Coverage = nil
        }
        .onChange(of: model.configuration) { _, _ in
            cancelActiveIndexRead()
            searchState.cancel(message: "工作区或运行配置已变化，请重新搜索。", clearResults: true)
            shortlist = RetrievalShortlistState()
            localHandoffReceipt = nil
            localV9Coverage = nil
            playback = nil
            conflictReview = nil
        }
        .onChange(of: query) { _, _ in
            searchState.cancel(message: "查询已变化，请重新搜索。", clearResults: true)
            shortlist.reconcile(with: hits)
            localHandoffReceipt = nil
            localV9Coverage = nil
        }
        .onChange(of: topK) { _, _ in
            searchState.cancel(message: "返回数量已变化，请重新搜索。", clearResults: true)
            shortlist.reconcile(with: hits)
            localHandoffReceipt = nil
            localV9Coverage = nil
        }
        .onChange(of: hits.map(\.id)) { _, _ in
            shortlist.reconcile(with: hits)
            localHandoffReceipt = nil
            localV9Coverage = nil
        }
        .onChange(of: mediaRoot) { _, _ in
            shortlist.clearVerification()
            localHandoffReceipt = nil
            localV9Coverage = nil
            status = "素材根目录已变化；此前的源文件验证已失效。"
        }
        .onDisappear {
            if isSearching { searchState.cancel() }
            cancelActiveIndexRead()
        }
        .sheet(isPresented: $importPresented) { RetrievalImportView() }
        .sheet(isPresented: $localImportPresented) { LocalSemanticImportView() }
        .sheet(item: $playback) { item in
            RetrievalPlayerView(item: item)
                .frame(minWidth: 720, minHeight: 480)
        }
        .sheet(item: $conflictReview) { review in
            RetrievalConflictReviewView(review: review)
                .frame(minWidth: 620, minHeight: 360)
        }
    }

    private var shortlistControls: some View {
        GroupBox("搜索结果") {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Picker("显示", selection: $resultFilter) {
                        ForEach(RetrievalResultFilter.allCases) { filter in
                            Text(filter.title).tag(filter)
                        }
                    }
                    .pickerStyle(.segmented)
                    .frame(maxWidth: 320)
                    Spacer()
                    Button("选择当前结果") {
                        for hit in filteredHits { shortlist.setSelected(true, hit: hit) }
                        localHandoffReceipt = nil
                        localV9Coverage = nil
                    }
                    .disabled(filteredHits.isEmpty)
                    Button("清除选择") {
                        shortlist.selectedIDs.removeAll()
                        localHandoffReceipt = nil
                        localV9Coverage = nil
                    }
                        .disabled(shortlist.selectedIDs.isEmpty)
                    Button("验证所选源文件", action: verifySelected)
                        .disabled(isBatchVerifying || selectedHits.isEmpty || mediaRoot.isEmpty)
                    if isBatchVerifying { ProgressView().controlSize(.small) }
                }
                HStack {
                    Text("已选 \(selectedHits.count) 条 · 已验证 \(selectedVerifiedCount) 条")
                        .font(.callout).foregroundStyle(.secondary)
                    Spacer()
                    Button(action: copyShortlistSummary) {
                        Label(shortlistCopied ? "已复制清单" : "复制素材清单",
                              systemImage: shortlistCopied ? "checkmark" : "doc.on.doc")
                            .contentTransition(reduceMotion ? .identity : .opacity)
                    }
                    .disabled(selectedHits.isEmpty)
                    .help("复制搜索清单，可在对话中引用。")
                    .task(id: shortlistCopied) {
                        guard shortlistCopied else { return }
                        try? await Task.sleep(for: .seconds(1.5))
                        guard !Task.isCancelled else { return }
                        withAnimation(reduceMotion ? nil : .easeOut(duration: 0.12)) { shortlistCopied = false }
                    }
                    .onChange(of: shortlist.selectedIDs) { _, _ in shortlistCopied = false }
                }
                if indexKind == .localVerified {
                    Divider()
                    HStack {
                        Button("生成严格复核准备交接", action: prepareLocalCandidateReviewHandoff)
                            .disabled(isPreparingLocalHandoff || isSearching || isBatchVerifying
                                || bindingID != nil || selectedHits.isEmpty
                                || selectedHits.count > 15
                                || selectedVerifiedCount != selectedHits.count
                                || query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                                || localDatabase.isEmpty || mediaRoot.isEmpty)
                        if isPreparingLocalHandoff { ProgressView().controlSize(.small) }
                        if let receipt = localHandoffReceipt {
                            Button("在 Finder 中查看交接文件") {
                                NSWorkspace.shared.activateFileViewerSelecting([
                                    URL(fileURLWithPath: receipt.handoffPath)
                                ])
                            }
                            Text("已绑定 \(receipt.candidateCount) 条 · 等待 v9 素材证据")
                                .font(.caption).foregroundStyle(.green)
                            Button("检查 native v9 证据覆盖", action: inspectLocalNativeV9Coverage)
                                .disabled(isInspectingLocalV9Coverage)
                            if isInspectingLocalV9Coverage { ProgressView().controlSize(.small) }
                        }
                    }
                    if let coverage = localV9Coverage {
                        Text("native v9 覆盖 \(coverage.availableCount)/\(coverage.candidateCount) · \(coverage.missingCount) 条需要新增证据")
                            .font(.caption)
                            .foregroundStyle(coverage.missingCount == 0 ? .green : .orange)
                        if coverage.status == "native_v9_evidence_available" {
                            Button("用当前检索词进入按想法剪辑", action: transferReadyCoverageToNewRun)
                            Text("会把当前检索词和已哈希绑定的 native v9 数据库带入新建任务；正常编译器会从全库重新筛选，当前召回素材不保证入选，也不会在此创建运行。")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    Text("交接会重新核对索引字段与原视频 SHA-256，并生成不可变的素材准备请求；它不会创建运行、授权剪辑或冒充 Phase 17。必须先生成新的 v9 素材证据，再进入正式候选复核。")
                        .font(.caption).foregroundStyle(.secondary)
                    if selectedHits.count > 15 {
                        Text("一次最多交接 15 条候选，请缩小选择范围。")
                            .font(.caption).foregroundStyle(.orange)
                    }
                }
            }
            .padding(4)
        }
    }

    private func selectionBinding(for hit: RetrievalHit) -> Binding<Bool> {
        Binding(
            get: { shortlist.selectedIDs.contains(hit.id) },
            set: {
                shortlist.setSelected($0, hit: hit)
                localHandoffReceipt = nil
                localV9Coverage = nil
            }
        )
    }

    private func pathRow(_ label: String, value: Binding<String>, directory: Bool) -> some View {
        HStack {
            Text(label).frame(width: 125, alignment: .leading)
            TextField(label, text: value).textFieldStyle(.roundedBorder)
            Button("选择") {
                let panel = NSOpenPanel()
                panel.canChooseDirectories = directory
                panel.canChooseFiles = !directory
                panel.allowsMultipleSelection = false
                if panel.runModal() == .OK, let path = panel.url?.path { value.wrappedValue = path }
            }
        }
    }

    private func search() {
        let text = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !isSearching, !isLoadingActiveIndex, !text.isEmpty else { return }
        guard !selectedDatabase.isEmpty else {
            status = "请先选择或导入当前类型的索引。"
            return
        }
        if indexKind == .windowsV2 && modelLock.isEmpty {
            status = "请先选择已批准的 SigLIP2 锁文件。"
            return
        }
        if indexKind == .localVerified && mediaRoot.isEmpty {
            status = "本地已验证索引需要先选择素材根目录。"
            return
        }
        searchState.start(RetrievalSearchContext(configuration: model.configuration,
            bridgePath: model.bridgePath, kind: indexKind, database: selectedDatabase,
            modelLock: modelLock, mediaRoot: mediaRoot,
            query: text, topK: topK))
    }

    private func loadActiveIndex() {
        guard !isLoadingActiveIndex, !isSearching else { return }
        isLoadingActiveIndex = true
        status = "正在读取当前索引；若 macOS 提示访问文稿目录，请先处理系统授权提示。"
        let workspace = model.configuration.workspaceRoot
        let requestID = UUID()
        activeIndexRequestID = requestID
        let requestedKind = indexKind
        let pointerName = requestedKind == .windowsV2
            ? "native-video-retrieval-v2-active.json" : "local-semantic-active.json"
        let path = URL(fileURLWithPath: workspace)
            .appendingPathComponent("semantic_databases/\(pointerName)")
        activeIndexTask = Task {
            defer {
                if activeIndexRequestID == requestID {
                    isLoadingActiveIndex = false
                    activeIndexTask = nil
                }
            }
            do {
                let active = try await Task.detached {
                    try JSONDecoder().decode(RetrievalActiveIndex.self, from: Data(contentsOf: path))
                }.value
                guard !Task.isCancelled, activeIndexRequestID == requestID,
                      model.configuration.workspaceRoot == workspace,
                      indexKind == requestedKind else { return }
                if requestedKind == .windowsV2 { database = active.databasePath }
                else { localDatabase = active.databasePath }
                status = "已选择当前导入的索引，可以开始搜索。"
            } catch {
                guard !Task.isCancelled, activeIndexRequestID == requestID else { return }
                status = "读取当前索引失败：\(error.localizedDescription)"
            }
        }
    }

    private func cancelActiveIndexRead() {
        activeIndexRequestID = UUID()
        activeIndexTask?.cancel()
        activeIndexTask = nil
        isLoadingActiveIndex = false
    }

    private func bind(_ hit: RetrievalHit, reveal: Bool) {
        guard !mediaRoot.isEmpty else { status = "请先选择本地素材根目录。"; return }
        bindingID = hit.id
        let root = mediaRoot
        Task {
            defer { bindingID = nil }
            do {
                let file: URL
                if let cached = shortlist.verifiedURL(for: hit, root: root) {
                    file = cached
                } else {
                    file = try await Task.detached(priority: .userInitiated) {
                        try RetrievalMediaBinding.bind(source: hit.source, root: root)
                    }.value
                    shortlist.markVerified(file, hit: hit, root: root)
                    localHandoffReceipt = nil
                    localV9Coverage = nil
                }
                if reveal {
                    NSWorkspace.shared.activateFileViewerSelecting([file])
                } else {
                    playback = RetrievalPlayback(url: file, start: hit.startSeconds, end: hit.endSeconds)
                }
                status = "已通过原视频 SHA-256 验证：\(file.lastPathComponent)；仍仅为召回候选。"
            } catch {
                status = "素材绑定失败：\(error.localizedDescription)"
            }
        }
    }

    private func verifySelected() {
        guard !isBatchVerifying, !mediaRoot.isEmpty else { return }
        let pending = selectedHits.filter { shortlist.verifiedURL(for: $0, root: mediaRoot) == nil }
        guard !pending.isEmpty else {
            status = "所选候选的原视频均已通过 SHA-256 验证；仍仅为召回候选。"
            return
        }
        isBatchVerifying = true
        let root = mediaRoot
        Task {
            defer { isBatchVerifying = false }
            var verified = 0
            do {
                for hit in pending {
                    if shortlist.verifiedURL(for: hit, root: root) != nil {
                        verified += 1
                        continue
                    }
                    let file = try await Task.detached(priority: .userInitiated) {
                        try RetrievalMediaBinding.bind(source: hit.source, root: root)
                    }.value
                    shortlist.markVerified(file, hit: hit, root: root)
                    localHandoffReceipt = nil
                    localV9Coverage = nil
                    verified += 1
                    status = "正在验证所选源文件：\(verified)/\(pending.count)"
                }
                status = "所选 \(pending.count) 条候选的原视频均已通过 SHA-256 验证；仍不可直接进入 Phase 17。"
            } catch {
                status = "批量验证在第 \(verified + 1) 个源文件停止：\(error.localizedDescription)"
            }
        }
    }

    private func copyShortlistSummary() {
        let lines = selectedHits.map { hit in
            let verified = shortlist.verifiedURL(for: hit, root: mediaRoot) != nil ? "source_sha_verified" : "source_unverified"
            let candidate = hit.candidateID.map { " candidate=\($0)" } ?? ""
            let description = hit.summary.map { " summary=\($0)" } ?? ""
            if hit.retrievalKind == RetrievalIndexKind.localVerified.rawValue {
                return String(format: "#%d %@ [%.3f, %.3f) local_fts%@ %@ recall_only editing_unauthorized%@", hit.rank, hit.source.relativePath, hit.startSeconds, hit.endSeconds, candidate, verified, description)
            }
            return String(format: "#%d %@ [%.3f, %.3f) similarity=%.6f%@ %@ recall_only editing_unauthorized", hit.rank, hit.source.relativePath, hit.startSeconds, hit.endSeconds, hit.similarity, candidate, verified)
        }
        let header = indexKind == .windowsV2
            ? "Retrieval v2 recall shortlist — NOT Phase 17 evidence"
            : "Local verified FTS recall shortlist — NOT editing authorization"
        NSPasteboard.general.clearContents()
        guard NSPasteboard.general.setString(([header] + lines).joined(separator: "\n"), forType: .string) else {
            status = "复制失败，请重试。"
            return
        }
        // Inline confirmation inspired by UI Moments’ Copy Button. This is a native SwiftUI implementation.
        withAnimation(reduceMotion ? nil : .easeOut(duration: 0.12)) { shortlistCopied = true }
    }

    private func prepareLocalCandidateReviewHandoff() {
        guard indexKind == .localVerified, !isPreparingLocalHandoff,
              !selectedHits.isEmpty, selectedHits.count <= 15,
              selectedVerifiedCount == selectedHits.count else { return }
        let configuration = model.configuration
        let requestedDatabase = localDatabase
        let requestedRoot = mediaRoot
        let requestedQuery = query
        let requestedHits = selectedHits
        let expectedIDs = requestedHits.compactMap(\.candidateID)
        guard expectedIDs.count == requestedHits.count else {
            status = RetrievalUIError.invalidHandoff.localizedDescription
            return
        }
        isPreparingLocalHandoff = true
        localHandoffReceipt = nil
        localV9Coverage = nil
        status = "正在重新核对索引、所选范围与原视频 SHA-256…"
        Task {
            defer { isPreparingLocalHandoff = false }
            do {
                let params = try LocalCandidateReviewHandoffRequest.parameters(
                    configuration: configuration, databasePath: requestedDatabase,
                    mediaRoot: requestedRoot, query: requestedQuery, hits: requestedHits)
                let receipt = try await BridgeClient(
                    configuration: configuration, bridgePath: model.bridgePath
                ).request("prepare_local_candidate_review_handoff", params: params,
                          as: LocalCandidateReviewHandoffReceipt.self, timeout: 600)
                let validated = try receipt.validated(
                    workspaceRoot: configuration.workspaceRoot,
                    expectedCandidateIDs: expectedIDs)
                guard model.configuration == configuration,
                      localDatabase == requestedDatabase, mediaRoot == requestedRoot,
                      query == requestedQuery,
                      selectedHits.compactMap(\.candidateID) == expectedIDs else {
                    status = "检索或配置已变化；交接文件保留，但未绑定到当前清单。"
                    return
                }
                localHandoffReceipt = validated
                status = "已生成 \(validated.candidateCount) 条严格复核准备交接；仍未创建运行或 Phase 17 证据。"
            } catch {
                status = "严格复核准备交接失败：\(error.localizedDescription)"
            }
        }
    }

    private func inspectLocalNativeV9Coverage() {
        guard !isInspectingLocalV9Coverage, let receipt = localHandoffReceipt else { return }
        let configuration = model.configuration
        let expectedIDs = selectedHits.compactMap(\.candidateID)
        guard expectedIDs.count == receipt.candidateCount else { return }
        isInspectingLocalV9Coverage = true
        localV9Coverage = nil
        status = "正在只读检查当前 native v9 inventory 与 segment provenance…"
        Task {
            defer { isInspectingLocalV9Coverage = false }
            do {
                let result = try await BridgeClient(
                    configuration: configuration, bridgePath: model.bridgePath
                ).request(
                    "inspect_local_candidate_native_v9_coverage",
                    params: LocalCandidateNativeV9CoverageRequest.parameters(
                        configuration: configuration, receipt: receipt),
                    as: LocalCandidateNativeV9Coverage.self, timeout: 600)
                let validated = try result.validated(
                    workspaceRoot: configuration.workspaceRoot,
                    expectedHandoffSHA256: receipt.handoffSHA256,
                    expectedCandidateIDs: expectedIDs)
                guard model.configuration == configuration,
                      localHandoffReceipt == receipt,
                      selectedHits.compactMap(\.candidateID) == expectedIDs else {
                    status = "检索、配置或交接已变化；v9 覆盖结果未绑定到当前清单。"
                    return
                }
                localV9Coverage = validated
                if validated.missingCount == 0 {
                    status = "全部 \(validated.candidateCount) 条已有可追溯 native v9 证据；仍需绑定创作意图并生成确定性 candidate set。"
                } else {
                    status = "native v9 仅覆盖 \(validated.availableCount)/\(validated.candidateCount) 条；缺失项必须先新增 v9 分析，不能进入 Phase 17。"
                }
            } catch {
                status = "native v9 覆盖检查失败：\(error.localizedDescription)"
            }
        }
    }

    private func transferReadyCoverageToNewRun() {
        guard let coverage = localV9Coverage,
              LocalCandidateCreativeTransfer.apply(
                query: query, coverage: coverage,
                workspaceRoot: model.configuration.workspaceRoot,
                store: model.orchestrationStore
              ) else {
            status = "当前检索词或 native v9 覆盖绑定无效，不能进入按想法剪辑。"
            return
        }
        status = "已带入按想法剪辑；创建前会从完整 native v9 库重新筛选，当前召回素材不保证入选。尚未创建运行。"
        onOpenNewRun()
    }
}

private struct RetrievalPlayback: Identifiable {
    let id = UUID()
    let url: URL
    let start: Double
    let end: Double
}

private struct RetrievalConflictReview: Identifiable {
    let id = UUID()
    let relativePath: String
    let reviewModeTitle: String
    let conflicts: [RetrievalHit.Conflict]

    init(hit: RetrievalHit) {
        relativePath = hit.source.relativePath
        reviewModeTitle = hit.reviewModeTitle
        conflicts = hit.conflicts
    }
}

private struct RetrievalConflictReviewView: View {
    let review: RetrievalConflictReview
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                VStack(alignment: .leading, spacing: 3) {
                    Text("模型分歧").font(.title2.bold())
                    Text("\(review.relativePath) · \(review.reviewModeTitle)")
                        .font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                Button("关闭") { dismiss() }
            }
            Divider()
            List(review.conflicts) { conflict in
                VStack(alignment: .leading, spacing: 5) {
                    Text("\(conflict.kind) · \(conflict.field)").font(.headline)
                    Text(conflict.detail).textSelection(.enabled)
                }
                .padding(.vertical, 4)
            }
        }
        .padding(20)
    }
}

private struct RetrievalPlayerView: View {
    let item: RetrievalPlayback
    @State private var player = AVPlayer()

    var body: some View {
        VStack {
            RetrievalAVPlayerView(player: player)
            Text(String(format: "仅预览原视频 %.3f–%.3f 秒 · 未授权剪辑", item.start, item.end))
                .font(.caption).foregroundStyle(.secondary)
        }
        .padding()
        .onAppear {
            player.replaceCurrentItem(with: AVPlayerItem(url: item.url))
            player.seek(to: CMTime(seconds: item.start, preferredTimescale: 600)) { _ in player.play() }
        }
        .onReceive(Timer.publish(every: 0.1, on: .main, in: .common).autoconnect()) { _ in
            if player.currentTime().seconds >= item.end { player.pause() }
        }
        .onDisappear { player.pause(); player.replaceCurrentItem(with: nil) }
    }
}

/// The SwiftUI `VideoPlayer` wrapper aborts while instantiating its generic
/// responder metadata on the current macOS runtime. Keep playback in AppKit's
/// stable AVPlayerView and expose only the already-owned AVPlayer to SwiftUI.
private struct RetrievalAVPlayerView: NSViewRepresentable {
    let player: AVPlayer

    func makeNSView(context: Context) -> AVPlayerView {
        let view = AVPlayerView()
        view.controlsStyle = .floating
        view.videoGravity = .resizeAspect
        view.player = player
        return view
    }

    func updateNSView(_ view: AVPlayerView, context: Context) {
        if view.player !== player { view.player = player }
    }

    static func dismantleNSView(_ view: AVPlayerView, coordinator: ()) {
        view.player = nil
    }
}
