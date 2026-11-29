import Foundation
import Combine

struct OpenMontageConfigurationPaths: Codable, Equatable {
    var engineRoot = ""
    var mediaRoot = ""
    var modelBundleLock = ""
    enum CodingKeys: String, CodingKey {
        case engineRoot = "engine_root", mediaRoot = "media_root", modelBundleLock = "model_bundle_lock"
    }
    var parameters: JSONValue {
        .object(["engine_root": .string(engineRoot), "media_root": .string(mediaRoot),
                 "model_bundle_lock": .string(modelBundleLock)])
    }
    func validated() throws -> Self {
        guard [engineRoot, mediaRoot, modelBundleLock].allSatisfy({ $0.hasPrefix("/") && !$0.contains("\0") }) else {
            throw OpenMontageConfigurationError.message("三个路径都必须是本地绝对路径")
        }
        return self
    }
}

struct OpenMontageConfigurationSnapshot: Decodable, Equatable {
    let workspaceRoot: String
    let revision: String
    let paths: OpenMontageConfigurationPaths
    let changed: Bool?
    let backupPath: String?
    let modelWeightsVerified: Bool?
    let databaseModified: Bool?
    enum CodingKeys: String, CodingKey {
        case workspaceRoot = "workspace_root", revision, paths, changed, backupPath = "backup_path"
        case modelWeightsVerified = "model_weights_verified", databaseModified = "database_modified"
    }
}

enum OpenMontageConfigurationError: LocalizedError {
    case message(String)
    var errorDescription: String? { if case .message(let text) = self { return text }; return nil }
}

struct OpenMontageConfigurationSave: Equatable {
    let configuration: AppConfiguration
    let snapshot: OpenMontageConfigurationSnapshot
    let paths: OpenMontageConfigurationPaths
    var parameters: [String: JSONValue] {
        ["workspace_root": .string(configuration.workspaceRoot), "paths": paths.parameters,
         "expected_revision": .string(snapshot.revision)]
    }
}

@MainActor
final class OpenMontageConfigurationModel: ObservableObject {
    typealias Reader = (AppConfiguration, String) async throws -> OpenMontageConfigurationSnapshot
    @Published private(set) var snapshot: OpenMontageConfigurationSnapshot?
    @Published var paths = OpenMontageConfigurationPaths() {
        didSet {
            if paths != snapshot?.paths { receipt = nil }
            error = nil
        }
    }
    @Published private(set) var isLoading = false
    @Published private(set) var isSaving = false
    @Published private(set) var error: String?
    @Published private(set) var receipt: OpenMontageConfigurationSnapshot?
    private var context: AppConfiguration?
    private var generation = UUID()
    private let reader: Reader

    init(reader: @escaping Reader = { config, bridge in
        try await BridgeClient(configuration: config, bridgePath: bridge).request("read_openmontage_configuration",
            params: ["workspace_root": .string(config.workspaceRoot)], as: OpenMontageConfigurationSnapshot.self)
    }) { self.reader = reader }

    func load(configuration: AppConfiguration, bridgePath: String) async {
        let token = UUID(); generation = token; context = configuration
        snapshot = nil; receipt = nil; error = nil; paths = .init(); isLoading = true
        defer { if generation == token { isLoading = false } }
        do {
            let value = try await reader(configuration, bridgePath)
            guard generation == token else { return }
            guard value.workspaceRoot == configuration.workspaceRoot, !value.revision.isEmpty else {
                throw OpenMontageConfigurationError.message("配置回执不属于当前工作区")
            }
            snapshot = value; paths = value.paths
        } catch {
            if generation == token { self.error = error.localizedDescription }
        }
    }

    func request(configuration: AppConfiguration) throws -> OpenMontageConfigurationSave {
        guard !isLoading, !isSaving, context == configuration, let snapshot else {
            throw OpenMontageConfigurationError.message("请先重新读取当前工作区配置")
        }
        return OpenMontageConfigurationSave(configuration: configuration, snapshot: snapshot, paths: try paths.validated())
    }

    func save(_ request: OpenMontageConfigurationSave,
              using writer: (OpenMontageConfigurationSave) async throws -> OpenMontageConfigurationSnapshot) async {
        guard !isSaving, request.configuration == context, request.snapshot == snapshot else { return }
        let token = generation; isSaving = true; error = nil; receipt = nil
        defer { isSaving = false }
        do {
            let value = try await writer(request)
            guard generation == token else { return }
            guard value.workspaceRoot == request.configuration.workspaceRoot, value.paths == request.paths,
                  value.changed != nil, value.modelWeightsVerified == false, value.databaseModified == false else {
                throw OpenMontageConfigurationError.message("保存回执与所选配置不一致；请重新读取，不要重复保存")
            }
            snapshot = value; paths = value.paths; receipt = value
        } catch {
            if generation == token { self.error = error.localizedDescription }
        }
    }
}
