import Foundation
import Darwin

enum MontageWorkspaceDiscovery {
    /// A packaged app must run the same code that its signature covers.
    /// Source checkouts remain usable when the executable has no bundled bridge.
    static func bridge(workspace: String, resources: URL?,
                       fileExists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }) -> String {
        if let packaged = resources?.appendingPathComponent("bridge/scripts/macos_app_bridge.py").path,
           fileExists(packaged) { return packaged }
        return URL(fileURLWithPath: workspace).appendingPathComponent("scripts/macos_app_bridge.py").path
    }

    /// Foundation normalizes /private/var back to /var on macOS. Python's
    /// Path.resolve and the managed marker use POSIX realpath instead.
    static func canonicalPath(_ path: String) -> String {
        if let resolved = realpath(path, nil) {
            defer { free(resolved) }
            return String(cString: resolved)
        }
        let url = URL(fileURLWithPath: path).standardizedFileURL
        let parent = url.deletingLastPathComponent().path
        guard parent != url.path else { return url.path }
        return (canonicalPath(parent) as NSString).appendingPathComponent(url.lastPathComponent)
    }

    static func managedWorkspace(containing bundle: URL) -> String? {
        var ancestor = bundle.resolvingSymlinksInPath().deletingLastPathComponent()
        while ancestor.path != "/" {
            if isManagedWorkspace(ancestor) { return canonicalPath(ancestor.path) }
            ancestor.deleteLastPathComponent()
        }
        return nil
    }

    static func isManagedWorkspace(_ root: URL) -> Bool {
        guard let data = try? Data(contentsOf: root.appendingPathComponent(".montage-installation.json")),
              let marker = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              marker["format"] as? String == "montage-local-release-1",
              marker["workspace_root"] as? String == canonicalPath(root.path) else { return false }
        return FileManager.default.fileExists(atPath: root.appendingPathComponent("scripts/macos_app_bridge.py").path)
            && FileManager.default.fileExists(atPath: root.appendingPathComponent(".claude/montage-mcp.json").path)
    }

    static func workspace(bundle: URL = Bundle.main.bundleURL) -> String? {
        if let managed = managedWorkspace(containing: bundle) { return managed }
        let checkout = bundle.deletingLastPathComponent().deletingLastPathComponent()
        if FileManager.default.fileExists(atPath: checkout.appendingPathComponent(".claude/montage-mcp.json").path),
           FileManager.default.fileExists(atPath: checkout.appendingPathComponent("scripts/macos_app_bridge.py").path) {
            return checkout.path
        }
        return nil
    }

    static func python(workspace: String, environment: [String: String] = ProcessInfo.processInfo.environment) -> String {
        let root = URL(fileURLWithPath: workspace)
        var configured: String?
        if isManagedWorkspace(root),
           let data = try? Data(contentsOf: root.appendingPathComponent(".claude/montage-mcp.json")),
           let document = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let servers = document["mcpServers"] as? [String: Any],
           let engine = servers["montage-engine"] as? [String: Any],
           let command = engine["command"] as? String, command.hasPrefix("/") {
            configured = command
        }
        let fallback = workspace + "/.venv-native-video/bin/python"
        // Keep the logical venv path. Resolving its executable symlink loses
        // the selected environment's site-packages.
        return [environment["MONTAGE_AGENT_PYTHON"], configured, fallback, workspace + "/.venv/bin/python"]
            .compactMap { $0 }.first { FileManager.default.isExecutableFile(atPath: $0) } ?? fallback
    }
}
