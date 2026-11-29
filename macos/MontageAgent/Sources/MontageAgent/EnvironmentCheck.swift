import Foundation

struct EnvironmentCheckItem: Codable, Identifiable, Equatable {
    let id: String
    let title: String
    let status: String
    let detail: String
    let action: String
    var isPresent: Bool { status == "present" }
}

struct EnvironmentCheckReport: Codable, Equatable {
    var items: [EnvironmentCheckItem]
    var pythonVersion: String?
    enum CodingKeys: String, CodingKey {
        case items
        case pythonVersion = "python_version"
    }

    static let limits = "只检查已保存配置的路径和依赖可发现性；不扫描素材、不加载模型、不连接 API 或 Resolve，不代表已获剪辑授权。"

    static let setupGroups: [(title: String, keys: [String])] = [
        ("工作区与 Python 基础", ["workspace", "python", "claude", "bridge", "run_root", "python_mcp", "python_jsonschema", "python_numpy"]),
        ("引擎、素材与检索模型锁", ["engine_config", "engine", "media", "model_lock"]),
        ("Windows 索引文件", ["retrieval"]),
        ("导出工具与 Resolve 安装", ["ffmpeg", "ffprobe", "resolve"])
    ]
    var setupSteps: [EnvironmentSetupStep] {
        Self.setupGroups.enumerated().map { index, group in
            let rows = group.keys.compactMap { key in items.first { $0.id == key } }
            let missing = rows.filter { !$0.isPresent }.map(\.title)
            let detail = !missing.isEmpty ? "需处理：" + missing.joined(separator: "、")
                : rows.count == group.keys.count ? "文件或模块已找到；实际功能仍待验证" : "尚未完成本组检查"
            return .init(id: index, title: group.title, detail: detail,
                         filesFound: missing.isEmpty && rows.count == group.keys.count)
        }
    }

    static func local(configuration: AppConfiguration, bridgePath: String) -> Self {
        let files = FileManager.default
        func item(_ id: String, _ title: String, _ path: String, directory: Bool = false, executable: Bool = false) -> EnvironmentCheckItem {
            var isDirectory: ObjCBool = false
            let exists = path.hasPrefix("/") && files.fileExists(atPath: path, isDirectory: &isDirectory)
            let present = exists && (directory ? isDirectory.boolValue : !isDirectory.boolValue)
                && (!executable || files.isExecutableFile(atPath: path))
            return EnvironmentCheckItem(id: id, title: title, status: present ? "present" : "missing", detail: path,
                action: present ? "" : "在本地路径中选择已有的\(title)，保存后重新检查。")
        }
        let root = resolvedDirectoryPath(configuration.workspaceRoot)
        let run = resolvedDirectoryPath(configuration.runRoot)
        var isDirectory: ObjCBool = false
        let runExists = files.fileExists(atPath: run, isDirectory: &isDirectory)
        let runIsLink = (try? files.attributesOfItem(atPath: configuration.runRoot)[.type]) as? FileAttributeType == .typeSymbolicLink
        let runValid = configuration.workspaceRoot.hasPrefix("/") && configuration.runRoot.hasPrefix("/") && run.hasPrefix(root + "/")
            && !runIsLink && (!runExists || isDirectory.boolValue)
        return Self(items: [
            item("workspace", "工作区", configuration.workspaceRoot, directory: true),
            item("python", "Python", configuration.pythonExecutable, executable: true),
            item("claude", "Claude CLI", configuration.claudeExecutable, executable: true),
            item("bridge", "App Bridge", bridgePath),
            EnvironmentCheckItem(id: "run_root", title: "运行根目录", status: runValid ? "present" : "missing",
                detail: configuration.runRoot + (runExists ? "" : " · 尚未创建，本检查不创建目录"),
                action: runValid ? "" : "选择工作区内的独立运行目录，不要使用工作区根目录。")
        ], pythonVersion: nil)
    }

    private static func resolvedDirectoryPath(_ path: String) -> String {
        // Foundation does not resolve a symlink parent when the leaf does not
        // exist yet. Resolve the existing ancestor without creating the leaf.
        var ancestor = URL(fileURLWithPath: path, isDirectory: true).standardizedFileURL
        var suffix: [String] = []
        while ancestor.path != "/" && !FileManager.default.fileExists(atPath: ancestor.path) {
            suffix.append(ancestor.lastPathComponent)
            ancestor.deleteLastPathComponent()
        }
        return suffix.reversed().reduce(ancestor.resolvingSymlinksInPath()) {
            $0.appendingPathComponent($1, isDirectory: true)
        }.standardizedFileURL.path
    }
}

struct EnvironmentSetupStep: Identifiable, Equatable {
    let id: Int
    let title: String
    let detail: String
    let filesFound: Bool
}

/// A cancelled picker must leave the draft unchanged; settings are saved only
/// by the explicit Save button, never by merely opening a picker.
enum SettingsPathField: CaseIterable {
    case workspace, python, claude, runRoot
    var isDirectory: Bool { self == .workspace || self == .runRoot }
    func applying(_ result: Result<[URL], Error>, to draft: String) -> String {
        guard case .success(let urls) = result, let url = urls.first else { return draft }
        return url.path
    }
}
