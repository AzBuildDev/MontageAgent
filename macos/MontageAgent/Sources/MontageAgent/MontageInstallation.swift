import Foundation
import Combine

struct MontageInstallationRequest: Equatable {
    let release: String
    let workspace: String
    let python: String
    let node: String
    var sourceWorkspace: String? = nil
    var activateRetrieval = false

    func validated() throws -> Self {
        guard [release, workspace, python, node].allSatisfy({ $0.hasPrefix("/") && !$0.contains("\0") }) else {
            throw MontageInstallationError.invalid("请选择绝对路径")
        }
        let fm = FileManager.default
        let package = URL(fileURLWithPath: release)
        guard let entries = try? fm.contentsOfDirectory(atPath: release),
              Set(entries) == ["RELEASE.json", "support", "Montage Agent.app"],
              let data = try? Data(contentsOf: package.appendingPathComponent("RELEASE.json")),
              let metadata = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              metadata["format"] as? String == "montage-local-release-1" else {
            throw MontageInstallationError.invalid("请选择解压后的干净发布包目录，不能选择已安装的工作区或 ZIP")
        }
        guard !fm.fileExists(atPath: workspace), (try? fm.destinationOfSymbolicLink(atPath: workspace)) == nil else {
            throw MontageInstallationError.invalid("新工作区已存在；安装不会覆盖现有目录")
        }
        guard fm.isExecutableFile(atPath: python), fm.isExecutableFile(atPath: node) else {
            throw MontageInstallationError.invalid("所选 Python 或 Node 不可执行")
        }
        if let sourceWorkspace {
            guard sourceWorkspace.hasPrefix("/"), !sourceWorkspace.contains("\0"),
                  (try? fm.destinationOfSymbolicLink(atPath: sourceWorkspace)) == nil else {
                throw MontageInstallationError.invalid("请选择旧工作区的原始绝对路径，不要选择链接")
            }
            let root = URL(fileURLWithPath: sourceWorkspace)
            guard fm.fileExists(atPath: root.appendingPathComponent("scripts/macos_app_bridge.py").path),
                  fm.fileExists(atPath: root.appendingPathComponent("work").path),
                  fm.fileExists(atPath: root.appendingPathComponent("semantic_databases").path) else {
                throw MontageInstallationError.invalid("旧目录不是 Montage 工作区")
            }
            if fm.fileExists(atPath: root.appendingPathComponent(".montage-installation.json").path),
               !MontageWorkspaceDiscovery.isManagedWorkspace(root) {
                throw MontageInstallationError.invalid("旧安装已移动或配置缺失；请选择原始工作区")
            }
            let source = MontageWorkspaceDiscovery.canonicalPath(sourceWorkspace)
            let target = canonicalWorkspace
            guard source != target, !source.hasPrefix(target + "/"), !target.hasPrefix(source + "/") else {
                throw MontageInstallationError.invalid("旧工作区与新目录不能相同或互相包含")
            }
        } else if activateRetrieval {
            throw MontageInstallationError.invalid("索引迁移必须选择旧工作区")
        }
        return self
    }

    var canonicalWorkspace: String { MontageWorkspaceDiscovery.canonicalPath(workspace) }
    var canonicalSource: String? { sourceWorkspace.map { MontageWorkspaceDiscovery.canonicalPath($0) } }
    var arguments: [String] { arguments(appPID: nil) }
    func arguments(appPID: Int32?) -> [String] {
        var result = [sourceWorkspace == nil ? "install" : "migrate", "--release", release,
                      "--workspace", workspace, "--python", python, "--node", node]
        if let sourceWorkspace {
            result += ["--source-workspace", sourceWorkspace]
            if activateRetrieval { result.append("--activate-retrieval") }
            if let appPID { result += ["--app-pid", String(appPID)] }
        }
        return result
    }
}

struct MontageMigrationReceipt: Decodable, Equatable {
    let format: String
    let status: String
    let sourceWorkspace: String
    let historyRelativePath: String
    let sourcePreserved: Bool
    let privateConfiguration: String
    let liveJobsRestored: Bool
    let approvalsTransferred: Bool
    let runtimeBindingsCopied: Bool
    let externalMediaCopied: Bool
    let retrievalActivated: Bool
    let retrievalDatabaseSHA256: String?
    enum CodingKeys: String, CodingKey {
        case format, status, sourceWorkspace = "source_workspace", historyRelativePath = "history_relative_path"
        case sourcePreserved = "source_preserved", privateConfiguration = "private_configuration"
        case liveJobsRestored = "live_jobs_restored", approvalsTransferred = "approvals_transferred"
        case runtimeBindingsCopied = "runtime_bindings_copied", externalMediaCopied = "external_media_copied"
        case retrievalActivated = "retrieval_activated", retrievalDatabaseSHA256 = "retrieval_database_sha256"
    }
    func validate(for request: MontageInstallationRequest) throws {
        let parts = historyRelativePath.split(separator: "/", omittingEmptySubsequences: false)
        guard format == "montage-workspace-migration-1", status == "copied",
              sourceWorkspace == request.canonicalSource, sourcePreserved,
              privateConfiguration == "archived_not_activated", !liveJobsRestored, !approvalsTransferred,
              !runtimeBindingsCopied, !externalMediaCopied, retrievalActivated == request.activateRetrieval,
              parts.count == 2, parts[0] == "migration-history", !parts[1].isEmpty,
              parts[1] != ".", parts[1] != "..",
              !retrievalActivated || (retrievalDatabaseSHA256?.count == 64 &&
                  retrievalDatabaseSHA256?.allSatisfy({ $0.isHexDigit && $0.isASCII }) == true) else {
            throw MontageInstallationError.invalid("迁移回执与确认范围不一致；不会恢复旧审批或切换设置")
        }
    }
}

enum MontageInstallationError: LocalizedError {
    case invalid(String)
    var errorDescription: String? { if case .invalid(let value) = self { return value }; return nil }
}

struct MontageInstallationReceipt: Decodable, Equatable {
    let format: String
    let workspaceRoot: String
    let activeVersion: String
    let appPath: String
    let dataMigrated: Bool
    let preferencesChanged: Bool
    let migration: MontageMigrationReceipt?
    enum CodingKeys: String, CodingKey {
        case format, workspaceRoot = "workspace_root", activeVersion = "active_version", appPath = "app_path"
        case dataMigrated = "data_migrated", preferencesChanged = "preferences_changed"
        case migration
    }
    func validate(for request: MontageInstallationRequest) throws {
        guard format == "montage-local-release-1", workspaceRoot == request.canonicalWorkspace,
              appPath == workspaceRoot + "/Montage Agent.app", !activeVersion.isEmpty,
              dataMigrated == (request.sourceWorkspace != nil), !preferencesChanged else {
            throw MontageInstallationError.invalid("安装回执与所选工作区不一致；未切换当前设置。请检查目标目录")
        }
        if request.sourceWorkspace != nil {
            guard let migration else { throw MontageInstallationError.invalid("缺少迁移回执") }
            try migration.validate(for: request)
        } else if migration != nil { throw MontageInstallationError.invalid("普通安装不能返回迁移结果") }
    }

    func validateInstalledFiles(for request: MontageInstallationRequest) throws {
        try validate(for: request)
        let root = URL(fileURLWithPath: workspaceRoot)
        guard MontageWorkspaceDiscovery.isManagedWorkspace(root) else {
            throw MontageInstallationError.invalid("目标工作区标记或配置缺失；未切换设置")
        }
        if let migration {
            let fm = FileManager.default
            let path = root.appendingPathComponent(".montage-migration.json")
            let history = root.appendingPathComponent(migration.historyRelativePath)
            let data = try Data(contentsOf: path)
            let saved = try JSONDecoder().decode(MontageMigrationReceipt.self, from: data)
            let document = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            let marker = try JSONSerialization.jsonObject(with: Data(contentsOf: root.appendingPathComponent(".montage-installation.json"))) as? [String: Any]
            var directory: ObjCBool = false
            guard saved == migration, document?["workspace_root"] as? String == workspaceRoot,
                  let identity = marker?["installation_id"] as? String, !identity.isEmpty,
                  document?["installation_id"] as? String == identity,
                  (try? fm.destinationOfSymbolicLink(atPath: path.path)) == nil,
                  (try? fm.destinationOfSymbolicLink(atPath: root.appendingPathComponent("migration-history").path)) == nil,
                  (try? fm.destinationOfSymbolicLink(atPath: history.path)) == nil,
                  fm.fileExists(atPath: history.path, isDirectory: &directory), directory.boolValue,
                  MontageWorkspaceDiscovery.canonicalPath(history.path).hasPrefix(workspaceRoot + "/migration-history/") else {
                throw MontageInstallationError.invalid("迁移历史或安装身份读回不一致；未切换设置")
            }
        }
    }
}

typealias MontageInstallerRun = (String, [String], String) async throws -> Data

@MainActor
final class MontageInstallationModel: ObservableObject {
    @Published private(set) var isInstalling = false
    @Published private(set) var receipt: MontageInstallationReceipt?
    @Published private(set) var installedRequest: MontageInstallationRequest?
    @Published private(set) var output = ""
    @Published private(set) var logPath: String?
    private let run: MontageInstallerRun
    private let logDirectory: URL
    let installerPath: String

    init(installerPath: String = Bundle.main.bundleURL
        .appendingPathComponent("Contents/Resources/bridge/scripts/montage_release.py").path,
         logDirectory: URL = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("MontageAgent/InstallationLogs"),
         run: MontageInstallerRun? = nil) {
        self.installerPath = installerPath
        self.logDirectory = logDirectory
        self.run = run ?? { executable, arguments, directory in
            try await BridgeClient.runLocalCommand(executable: executable, arguments: arguments,
                directory: directory, timeout: 3600, exitMonitorMode: .kernelOnly, retainFullError: true)
        }
    }

    func install(_ request: MontageInstallationRequest) async {
        guard !isInstalling, receipt == nil else { return }
        do { _ = try request.validated() } catch { output = error.localizedDescription; return }
        guard FileManager.default.fileExists(atPath: installerPath) else {
            output = "此 App 没有打包安装器。请使用新版正式 App"; return
        }
        isInstalling = true
        output = request.sourceWorkspace == nil ? "正在检查 Python/Node 版本与架构，再创建新工作区；当前项目与设置保持不变。"
            : "正在检查 Python/Node 版本与架构，再复制旧数据到历史目录并安装；新任务列表为空，旧工作区与当前设置保持不变。"
        var rawOutput = ""
        defer {
            isInstalling = false
            do {
                try FileManager.default.createDirectory(at: logDirectory, withIntermediateDirectories: true)
                let path = logDirectory.appendingPathComponent("installation-\(UUID().uuidString).log")
                try output.write(to: path, atomically: true, encoding: .utf8)
                logPath = path.path
            } catch { output += "\n无法保存安装日志：\(error.localizedDescription)" }
        }
        do {
            let data = try await run(request.python, ["-B", installerPath] + request.arguments(appPID: ProcessInfo.processInfo.processIdentifier),
                                     URL(fileURLWithPath: installerPath).deletingLastPathComponent().path)
            rawOutput = String(data: data, encoding: .utf8) ?? ""
            let result = try JSONDecoder().decode(MontageInstallationReceipt.self, from: data)
            try result.validateInstalledFiles(for: request)
            installedRequest = request
            receipt = result
            output = String(data: data, encoding: .utf8) ?? ""
        } catch {
            output = error.localizedDescription + "\n当前设置未改变。若目标目录已出现，请先检查安装状态，不要覆盖或删除它。\n" + rawOutput
        }
    }

    func configurationToUse(current: AppConfiguration) throws -> AppConfiguration {
        guard let receipt, let installedRequest else { throw MontageInstallationError.invalid("尚无成功安装回执") }
        try receipt.validateInstalledFiles(for: installedRequest)
        return AppConfiguration(workspaceRoot: receipt.workspaceRoot, pythonExecutable: installedRequest.python,
                                runRoot: receipt.workspaceRoot + "/.montage-agent-runs",
                                claudeExecutable: current.claudeExecutable)
    }
}
