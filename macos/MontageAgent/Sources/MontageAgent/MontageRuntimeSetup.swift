import Foundation
import Combine

enum MontageRuntimeOperation: String, CaseIterable, Identifiable {
    case reusePython, createPython, node, selectPython
    var id: String { rawValue }
    var title: String {
        switch self {
        case .reusePython: return "验证并复用已有 Python 环境"
        case .createPython: return "创建独立 Python 环境"
        case .node: return "准备 Node 依赖"
        case .selectPython: return "切换到已准备的 Python"
        }
    }
}

struct MontageRuntimeRequest: Equatable {
    let configuration: AppConfiguration
    let version: String
    let operation: MontageRuntimeOperation
    let python: String
    let profile: String
    let npm: String
    let wheels: String
    let allowDownloads: Bool

    static func activeVersion(workspace: String) throws -> String {
        let root = URL(fileURLWithPath: workspace)
        guard MontageWorkspaceDiscovery.isManagedWorkspace(root) else {
            throw MontageInstallationError.invalid("当前是开发工作区。请先安装到新工作区，再在那里准备版本绑定的环境；不会改现有开发环境。")
        }
        let pointer = root.appendingPathComponent(".montage-release/active").path
        let link = try FileManager.default.destinationOfSymbolicLink(atPath: pointer)
        let parts = link.split(separator: "/")
        guard parts.count == 2, parts[0] == "versions", !parts[1].isEmpty,
              parts[1].allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || "._-".contains($0)) }) else {
            throw MontageInstallationError.invalid("当前版本指针无效，请检查安装状态")
        }
        return String(parts[1])
    }

    func validated() throws -> Self {
        guard configuration.workspaceRoot.hasPrefix("/"),
              try Self.activeVersion(workspace: configuration.workspaceRoot) == version else {
            throw MontageInstallationError.invalid("工作区版本已改变，请重新打开确认")
        }
        guard python.hasPrefix("/"), !python.contains("\0"), FileManager.default.isExecutableFile(atPath: python),
              ["app", "beats"].contains(profile) else {
            throw MontageInstallationError.invalid("请选择可执行的绝对 Python 路径和固定依赖配置")
        }
        if operation == .node {
            guard npm.hasPrefix("/"), !npm.contains("\0"), FileManager.default.fileExists(atPath: npm) else {
                throw MontageInstallationError.invalid("请选择已安装的 npm CLI 文件")
            }
        }
        if !wheels.isEmpty && operation == .createPython {
            var directory: ObjCBool = false
            guard wheels.hasPrefix("/"), !wheels.contains("\0"),
                  FileManager.default.fileExists(atPath: wheels, isDirectory: &directory), directory.boolValue else {
                throw MontageInstallationError.invalid("请选择本地 wheels 文件夹，或留空")
            }
        }
        return self
    }

    var workspace: String { MontageWorkspaceDiscovery.canonicalPath(configuration.workspaceRoot) }
    func arguments(appPID: Int32) -> [String] {
        var args: [String]
        switch operation {
        case .reusePython, .createPython:
            args = ["setup-python", "--base-python", python, "--profile", profile]
            if operation == .reusePython { args += ["--reuse-python", python] }
            if operation == .createPython && !wheels.isEmpty { args += ["--wheels", wheels] }
        case .node: args = ["setup-node", "--npm", npm]
        case .selectPython: args = ["use-python"]
        }
        args += ["--workspace", workspace, "--app-pid", String(appPID), "--expected-version", version]
        if allowDownloads && (operation == .createPython || operation == .node) { args.append("--allow-downloads") }
        return args
    }
}

@MainActor
final class MontageRuntimeSetupModel: ObservableObject {
    @Published private(set) var isRunning = false
    @Published private(set) var output = ""
    @Published private(set) var logPath: String?
    @Published private(set) var successfulRequest: MontageRuntimeRequest?
    private var operationTask: Task<Data, Error>?
    private var activeOperation: MontageRuntimeOperation?
    private let run: MontageInstallerRun
    private let logDirectory: URL
    let installerPath: String

    init(installerPath: String = Bundle.main.bundleURL.appendingPathComponent("Contents/Resources/bridge/scripts/montage_release.py").path,
         logDirectory: URL = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("MontageAgent/RuntimeLogs"), run: MontageInstallerRun? = nil) {
        self.installerPath = installerPath
        self.logDirectory = logDirectory
        self.run = run ?? { executable, arguments, directory in
            try await BridgeClient.runLocalCommand(executable: executable, arguments: arguments,
                directory: directory, timeout: 3600, exitMonitorMode: .kernelOnly,
                retainFullError: true, ownsProcessGroup: true)
        }
    }

    func cancel() {
        // Selection is a short configuration transaction: wait for its receipt.
        guard activeOperation != .selectPython else { return }
        operationTask?.cancel()
    }

    func clearResultStatus() {
        guard !isRunning else { return }
        successfulRequest = nil
    }

    func execute(_ request: MontageRuntimeRequest) async -> String? {
        guard !isRunning else { return nil }
        successfulRequest = nil
        do { _ = try request.validated() } catch { output = error.localizedDescription; return nil }
        guard FileManager.default.fileExists(atPath: installerPath) else {
            output = "此 App 未打包安装器，请使用新版正式 App"; return nil
        }
        isRunning = true; activeOperation = request.operation; successfulRequest = nil; logPath = nil
        output = "正在\(request.operation.title)。安装日志位于工作区 .montage-release/runtime-logs；完成前不能切换工作区。"
        var raw = ""
        defer {
            operationTask = nil; activeOperation = nil; isRunning = false
            do {
                try FileManager.default.createDirectory(at: logDirectory, withIntermediateDirectories: true)
                let log = logDirectory.appendingPathComponent("runtime-\(UUID()).log")
                try output.write(to: log, atomically: true, encoding: .utf8)
                logPath = log.path
            } catch { output += "\n无法保存回执日志：\(error.localizedDescription)" }
        }
        do {
            let run = self.run
            let task = Task { try await run(request.python, ["-B", installerPath] + request.arguments(appPID: ProcessInfo.processInfo.processIdentifier),
                                            URL(fileURLWithPath: installerPath).deletingLastPathComponent().path) }
            operationTask = task
            let data = try await task.value
            raw = String(data: data, encoding: .utf8) ?? ""
            let value = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            guard let value, value["format"] as? String == "montage-local-release-1",
                  value["workspace_root"] as? String == request.workspace,
                  value["active_version"] as? String == request.version,
                  value["data_migrated"] as? Bool == FileManager.default.fileExists(atPath: request.workspace + "/.montage-migration.json"),
                  value["preferences_changed"] as? Bool == false,
                  try MontageRuntimeRequest.activeVersion(workspace: request.workspace) == request.version else {
                throw MontageInstallationError.invalid("运行环境回执与确认的工作区或版本不一致，请查看日志")
            }
            let selected = request.workspace + "/.montage-release/active/python/bin/python"
            switch request.operation {
            case .reusePython, .createPython:
                guard value["python_selected"] as? Bool == false,
                      value["downloads_allowed"] as? Bool == request.allowDownloads,
                      let runtime = value["python_runtime"] as? [String: Any],
                      let binding = runtime["binding"] as? [String: Any], binding["profile"] as? String == request.profile else {
                    throw MontageInstallationError.invalid("Python 准备回执不完整；未切换设置")
                }
            case .node:
                guard value["downloads_allowed"] as? Bool == request.allowDownloads,
                      value["node_runtime"] as? [String: Any] != nil else {
                    throw MontageInstallationError.invalid("Node 准备回执不完整")
                }
            case .selectPython:
                guard value["python_executable"] as? String == selected,
                      value["configuration_changed"] as? Bool != nil,
                      FileManager.default.isExecutableFile(atPath: selected),
                      MontageWorkspaceDiscovery.python(workspace: request.workspace, environment: [:]) == selected else {
                    throw MontageInstallationError.invalid("Python 配置读回不一致；App 设置未切换，请检查回执")
                }
            }
            successfulRequest = request
            output = raw + "\n" + (request.operation == .selectPython ? "已确认 Python 配置切换。" : "准备完成；不代表引擎、索引、API 或 Resolve 已全部配置。Python 准备不会自动切换设置。")
            return request.operation == .selectPython ? selected : nil
        } catch {
            output = error.localizedDescription + "\n" + raw + "\n保留旧环境和已有任务。失败或取消后请查看日志与当前绑定，再决定是否重试；取消不会回滚已经完成的准备。"
            return nil
        }
    }
}
