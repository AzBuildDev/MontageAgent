import Foundation
import Combine

struct RetrievalImportReceipt: Decodable, Equatable {
    struct Coverage: Decodable, Equatable {
        let requiredSegmentCount: Int
        let completedSegmentCount: Int
        enum CodingKeys: String, CodingKey {
            case requiredSegmentCount = "required_segment_count", completedSegmentCount = "completed_segment_count"
        }
    }
    struct Capabilities: Decodable, Equatable {
        let candidateSearch: Bool
        let autoEdit: Bool
        let indexStatus: String
        enum CodingKeys: String, CodingKey {
            case candidateSearch = "candidate_search", autoEdit = "auto_edit", indexStatus = "index_status"
        }
    }
    let format: String
    let status: String
    let state: String
    let workspaceRoot: String
    let sourcePath: String
    let databasePath: String?
    let databaseSHA256: String
    let retrievalContractSHA256: String
    let activeRevision: String
    let buildID: String
    let reviewMode: String
    let capabilities: Capabilities
    let coverage: Coverage
    let recallOnly: Bool
    let editingAuthorized: Bool
    let activated: Bool
    let databaseInstalled: Bool?
    let backupPath: String?
    let reusedExistingDatabase: Bool
    enum CodingKeys: String, CodingKey {
        case format, status, state, capabilities, coverage, activated
        case workspaceRoot = "workspace_root", sourcePath = "source_path", databasePath = "database_path"
        case databaseSHA256 = "database_sha256", retrievalContractSHA256 = "retrieval_contract_sha256"
        case activeRevision = "active_revision", buildID = "build_id", reviewMode = "review_mode"
        case recallOnly = "recall_only", editingAuthorized = "editing_authorized", databaseInstalled = "database_installed"
        case backupPath = "backup_path", reusedExistingDatabase = "reused_existing_database"
    }
    var reviewModeTitle: String {
        ["fast": "单模型快速", "standard": "双模型标准", "conflict_review": "双模型冲突复核"][reviewMode] ?? reviewMode
    }
    func validated(configuration: AppConfiguration, source: String, activated expected: Bool) throws -> Self {
        guard format == "native-video-retrieval-import-result-2", status == "accepted", state == "ready",
              workspaceRoot == configuration.workspaceRoot, sourcePath == source,
              activated == expected, recallOnly, !editingAuthorized,
              !databaseSHA256.isEmpty, !retrievalContractSHA256.isEmpty, !activeRevision.isEmpty,
              coverage.completedSegmentCount >= 0, coverage.requiredSegmentCount >= coverage.completedSegmentCount,
              (expected ? databasePath.map { MontageWorkspaceDiscovery.canonicalPath($0).hasPrefix(
                          MontageWorkspaceDiscovery.canonicalPath(configuration.workspaceRoot) + "/semantic_databases/") } == true
                        : databasePath == nil && databaseInstalled == false) else {
            throw RetrievalImportError.message("导入回执与当前工作区、所选交接包或只读范围不匹配；请重新检查")
        }
        return self
    }
}

enum RetrievalImportError: LocalizedError {
    case message(String)
    var errorDescription: String? { if case .message(let value) = self { return value }; return nil }
}

struct RetrievalImportRequest: Equatable {
    let configuration: AppConfiguration
    let inspection: RetrievalImportReceipt
    var parameters: [String: JSONValue] {
        ["workspace_root": .string(configuration.workspaceRoot), "source_path": .string(inspection.sourcePath),
         "expected_contract_sha256": .string(inspection.retrievalContractSHA256),
         "expected_database_sha256": .string(inspection.databaseSHA256),
         "expected_active_revision": .string(inspection.activeRevision)]
    }
}

@MainActor
final class RetrievalImportModel: ObservableObject {
    @Published var sourcePath = "" {
        didSet { if sourcePath != oldValue { resetResults() } }
    }
    @Published private(set) var inspection: RetrievalImportReceipt?
    @Published private(set) var receipt: RetrievalImportReceipt?
    @Published private(set) var error: String?
    @Published private(set) var isChecking = false
    @Published private(set) var isImporting = false
    private var generation = UUID()
    private var context: AppConfiguration?

    func reset(configuration: AppConfiguration) {
        context = configuration
        resetResults()
    }
    private func resetResults() {
        generation = UUID(); inspection = nil; receipt = nil; error = nil
    }
    func inspect(configuration: AppConfiguration,
                 using reader: (AppConfiguration, String) async throws -> RetrievalImportReceipt) async {
        guard !isChecking, !isImporting else { return }
        guard sourcePath.hasPrefix("/"), !sourcePath.contains("\0") else {
            reset(configuration: configuration)
            error = "请选择本地索引 ZIP 或两文件目录的绝对路径"
            return
        }
        reset(configuration: configuration)
        let token = generation; let source = sourcePath; isChecking = true
        defer { isChecking = false }
        do {
            let value = try await reader(configuration, source)
            guard generation == token else { return }
            inspection = try value.validated(configuration: configuration, source: source, activated: false)
        } catch { if generation == token { self.error = error.localizedDescription } }
    }
    func request(configuration: AppConfiguration) throws -> RetrievalImportRequest {
        guard !isChecking, !isImporting, context == configuration, let inspection,
              inspection.sourcePath == sourcePath else {
            throw RetrievalImportError.message("请先检查当前所选交接包，再确认导入")
        }
        return .init(configuration: configuration, inspection: inspection)
    }
    func activate(_ request: RetrievalImportRequest,
                  using writer: (RetrievalImportRequest) async throws -> RetrievalImportReceipt) async {
        guard !isChecking, !isImporting, context == request.configuration, inspection == request.inspection else { return }
        let token = generation; isImporting = true; error = nil; receipt = nil
        defer { isImporting = false }
        do {
            let value = try await writer(request)
            guard generation == token else { return }
            let result = try value.validated(configuration: request.configuration, source: sourcePath, activated: true)
            guard result.databaseSHA256 == request.inspection.databaseSHA256,
                  result.retrievalContractSHA256 == request.inspection.retrievalContractSHA256 else {
                throw RetrievalImportError.message("导入结果不是刚才检查的索引；不要重复导入，请查看当前选择")
            }
            receipt = result
            inspection = nil // A new activation requires a fresh pointer/source inspection.
        } catch { if generation == token { self.error = error.localizedDescription; inspection = nil } }
    }
}
