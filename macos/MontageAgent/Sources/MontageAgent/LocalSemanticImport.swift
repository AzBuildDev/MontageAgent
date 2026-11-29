import Foundation
import Combine

struct LocalSemanticImportReceipt: Decodable, Equatable {
    let format: String
    let status: String
    let state: String
    let workspaceRoot: String
    let sourcePath: String
    let databasePath: String?
    let contractPath: String?
    let databaseSHA256: String
    let contractSHA256: String
    let activeRevision: String
    let selectedCount: Int
    let verifiedCount: Int
    let rejectedCount: Int
    let suppliedFrameCount: Int
    let recallOnly: Bool
    let editingAuthorized: Bool
    let activated: Bool
    let databaseInstalled: Bool?
    let backupPath: String?
    let reusedExistingDatabase: Bool

    enum CodingKeys: String, CodingKey {
        case format, status, state, activated
        case workspaceRoot = "workspace_root", sourcePath = "source_path"
        case databasePath = "database_path", contractPath = "contract_path"
        case databaseSHA256 = "database_sha256", contractSHA256 = "contract_sha256"
        case activeRevision = "active_revision", selectedCount = "selected_count"
        case verifiedCount = "verified_count", rejectedCount = "rejected_count"
        case suppliedFrameCount = "supplied_frame_count", recallOnly = "recall_only"
        case editingAuthorized = "editing_authorized", databaseInstalled = "database_installed"
        case backupPath = "backup_path", reusedExistingDatabase = "reused_existing_database"
    }

    func validated(configuration: AppConfiguration, source: String, activated expected: Bool) throws -> Self {
        let semanticRoot = MontageWorkspaceDiscovery.canonicalPath(configuration.workspaceRoot) + "/semantic_databases/"
        let localRoot = semanticRoot + "local-verified/"
        let databaseCanonical = databasePath.map(MontageWorkspaceDiscovery.canonicalPath)
        let contractCanonical = contractPath.map(MontageWorkspaceDiscovery.canonicalPath)
        let installedPathsAreScoped = databaseCanonical.map { $0.hasPrefix(localRoot) } == true
            && contractCanonical.map { $0.hasPrefix(localRoot) } == true
            && databaseCanonical.map { ($0 as NSString).lastPathComponent == "semantic-index.sqlite" } == true
            && contractCanonical.map { ($0 as NSString).lastPathComponent == "LOCAL_SEMANTIC_INDEX.json" } == true
            && databaseCanonical.map { ($0 as NSString).deletingLastPathComponent }
                == contractCanonical.map { ($0 as NSString).deletingLastPathComponent }
        let backupIsScoped = backupPath.map {
            let canonical = MontageWorkspaceDiscovery.canonicalPath($0)
            return canonical.hasPrefix(semanticRoot + "local-semantic-active.backup-")
                && (canonical as NSString).lastPathComponent.hasSuffix(".json")
        } ?? true
        let revisionIsValid = activeRevision == "missing"
            || (activeRevision.count == 64 && activeRevision.allSatisfy({ $0.isASCII && $0.isHexDigit }))
        guard format == "montage-local-semantic-import-result-1",
              status == "accepted_as_derived_validation_index", state == "ready",
              workspaceRoot == configuration.workspaceRoot, sourcePath == source,
              activated == expected, recallOnly, !editingAuthorized,
              databaseSHA256.count == 64, contractSHA256.count == 64,
              databaseSHA256.allSatisfy({ $0.isHexDigit && $0.isASCII }),
              contractSHA256.allSatisfy({ $0.isHexDigit && $0.isASCII }),
              revisionIsValid, (!expected || activeRevision != "missing"),
              selectedCount > 0, verifiedCount > 0,
              rejectedCount >= 0, verifiedCount + rejectedCount == selectedCount,
              suppliedFrameCount >= selectedCount, backupIsScoped,
              (expected ? installedPathsAreScoped && databaseInstalled == true
                        : databasePath == nil && databaseInstalled == false) else {
            throw RetrievalImportError.message("本地已验证索引回执与当前工作区、所选索引或只读范围不匹配；请重新检查")
        }
        return self
    }
}

struct LocalSemanticImportRequest: Equatable {
    let configuration: AppConfiguration
    let inspection: LocalSemanticImportReceipt
    var parameters: [String: JSONValue] {
        ["workspace_root": .string(configuration.workspaceRoot),
         "source_path": .string(inspection.sourcePath),
         "expected_contract_sha256": .string(inspection.contractSHA256),
         "expected_database_sha256": .string(inspection.databaseSHA256),
         "expected_active_revision": .string(inspection.activeRevision)]
    }
}

@MainActor
final class LocalSemanticImportModel: ObservableObject {
    @Published var sourcePath = "" {
        didSet { if sourcePath != oldValue { resetResults() } }
    }
    @Published private(set) var inspection: LocalSemanticImportReceipt?
    @Published private(set) var receipt: LocalSemanticImportReceipt?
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
                 using reader: (AppConfiguration, String) async throws -> LocalSemanticImportReceipt) async {
        guard !isChecking, !isImporting else { return }
        guard sourcePath.hasPrefix("/"), !sourcePath.contains("\0") else {
            reset(configuration: configuration)
            error = "请选择本地已验证索引目录或 semantic-index.sqlite 的绝对路径"
            return
        }
        reset(configuration: configuration)
        let token = generation, source = sourcePath
        isChecking = true
        defer { isChecking = false }
        do {
            let value = try await reader(configuration, source)
            guard generation == token else { return }
            inspection = try value.validated(configuration: configuration, source: source, activated: false)
        } catch {
            if generation == token { self.error = error.localizedDescription }
        }
    }

    func request(configuration: AppConfiguration) throws -> LocalSemanticImportRequest {
        guard !isChecking, !isImporting, context == configuration, let inspection,
              inspection.sourcePath == sourcePath else {
            throw RetrievalImportError.message("请先检查当前所选本地索引，再确认导入")
        }
        return .init(configuration: configuration, inspection: inspection)
    }

    func activate(_ request: LocalSemanticImportRequest,
                  using writer: (LocalSemanticImportRequest) async throws -> LocalSemanticImportReceipt) async {
        guard !isChecking, !isImporting, context == request.configuration,
              inspection == request.inspection else { return }
        let token = generation
        isImporting = true; error = nil; receipt = nil
        defer { isImporting = false }
        do {
            let value = try await writer(request)
            guard generation == token else { return }
            let result = try value.validated(
                configuration: request.configuration, source: sourcePath, activated: true)
            guard result.databaseSHA256 == request.inspection.databaseSHA256,
                  result.contractSHA256 == request.inspection.contractSHA256 else {
                throw RetrievalImportError.message("导入结果不是刚才检查的本地索引；不要重复导入，请查看当前选择")
            }
            receipt = result
            inspection = nil
        } catch {
            if generation == token { self.error = error.localizedDescription; inspection = nil }
        }
    }
}
