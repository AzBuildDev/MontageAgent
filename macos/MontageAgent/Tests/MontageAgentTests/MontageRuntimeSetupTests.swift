import XCTest
import Foundation
import Darwin
@testable import MontageAgent

final class MontageRuntimeSetupTests: XCTestCase {
    private func workspace() throws -> URL {
        let root = URL(fileURLWithPath: MontageWorkspaceDiscovery.canonicalPath(
            FileManager.default.temporaryDirectory.appendingPathComponent("Runtime setup ; \(UUID())").path))
        let fm = FileManager.default
        for relative in ["scripts", ".claude", ".montage-release/versions/v1"] {
            try fm.createDirectory(at: root.appendingPathComponent(relative), withIntermediateDirectories: true)
        }
        try Data().write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"))
        try Data().write(to: root.appendingPathComponent("installer.py"))
        try JSONSerialization.data(withJSONObject: ["format": "montage-local-release-1", "workspace_root": root.path])
            .write(to: root.appendingPathComponent(".montage-installation.json"))
        try config(root, python: "/usr/bin/python3")
        try fm.createSymbolicLink(atPath: root.appendingPathComponent(".montage-release/active").path,
                                 withDestinationPath: "versions/v1")
        return root
    }

    private func config(_ root: URL, python: String) throws {
        try JSONSerialization.data(withJSONObject: ["mcpServers": ["montage-engine": ["command": python]]])
            .write(to: root.appendingPathComponent(".claude/montage-mcp.json"))
    }

    private func request(_ root: URL, operation: MontageRuntimeOperation = .reusePython, downloads: Bool = false) -> MontageRuntimeRequest {
        MontageRuntimeRequest(configuration: AppConfiguration(workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3", runRoot: root.path + "/runs"),
            version: "v1", operation: operation, python: "/usr/bin/python3", profile: "beats", npm: "/usr/bin/true", wheels: "", allowDownloads: downloads)
    }

    private func receipt(_ request: MontageRuntimeRequest, version: String = "v1") throws -> Data {
        var value: [String: Any] = ["format": "montage-local-release-1", "workspace_root": request.workspace, "active_version": version,
            "data_migrated": false, "preferences_changed": false, "downloads_allowed": request.allowDownloads]
        switch request.operation {
        case .reusePython, .createPython: value["python_selected"] = false; value["python_runtime"] = ["binding": ["profile": request.profile]]
        case .node: value["node_runtime"] = ["binding": [:]]
        case .selectPython:
            value["python_executable"] = request.workspace + "/.montage-release/active/python/bin/python"
            value["configuration_changed"] = true
        }
        return try JSONSerialization.data(withJSONObject: value)
    }

    func testFixedArgumentsNoShellAndSeparateSelectionNoDownload() throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        let request = request(root)
        XCTAssertEqual(try request.validated(), request)
        XCTAssertEqual(request.arguments(appPID: 123), ["setup-python", "--base-python", "/usr/bin/python3", "--profile", "beats", "--reuse-python", "/usr/bin/python3", "--workspace", root.path, "--app-pid", "123", "--expected-version", "v1"])
        let selected = self.request(root, operation: .selectPython, downloads: true)
        XCTAssertFalse(selected.arguments(appPID: 123).contains("--allow-downloads"))
        XCTAssertEqual(selected.arguments(appPID: 123).first, "use-python")
        XCTAssertTrue(self.request(root, operation: .node, downloads: true).arguments(appPID: 123).contains("--allow-downloads"))
    }

    func testUnmanagedAndChangedVersionRefusedBeforeCommand() throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        let request = request(root)
        let pointer = root.appendingPathComponent(".montage-release/active")
        try FileManager.default.removeItem(at: pointer)
        try FileManager.default.createSymbolicLink(atPath: pointer.path, withDestinationPath: "versions/v2")
        XCTAssertThrowsError(try request.validated())
        try FileManager.default.removeItem(at: root.appendingPathComponent(".montage-installation.json"))
        XCTAssertThrowsError(try MontageRuntimeRequest.activeVersion(workspace: root.path))
    }

    @MainActor
    func testPreparationDoesNotSelectAndRetainsLog() async throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        let request = request(root)
        let before = try Data(contentsOf: root.appendingPathComponent(".claude/montage-mcp.json"))
        var count = 0
        let model = MontageRuntimeSetupModel(installerPath: root.appendingPathComponent("installer.py").path, logDirectory: root.appendingPathComponent("logs")) { executable, args, directory in
            count += 1
            XCTAssertEqual(executable, request.python)
            XCTAssertEqual(args, ["-B", root.appendingPathComponent("installer.py").path] + request.arguments(appPID: ProcessInfo.processInfo.processIdentifier))
            XCTAssertEqual(directory, root.path)
            return try self.receipt(request)
        }
        let selected = await model.execute(request)
        XCTAssertNil(selected); XCTAssertEqual(count, 1); XCTAssertEqual(model.successfulRequest, request)
        XCTAssertEqual(before, try Data(contentsOf: root.appendingPathComponent(".claude/montage-mcp.json")))
        XCTAssertTrue(FileManager.default.fileExists(atPath: try XCTUnwrap(model.logPath)))
        XCTAssertFalse(model.isRunning)
        model.clearResultStatus()
        XCTAssertNil(model.successfulRequest)
        XCTAssertNotNil(model.logPath, "draft edits clear success, not retained evidence")
    }

    @MainActor
    func testMismatchedReceiptOrLateActiveVersionNotSuccess() async throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        let request = request(root)
        let model = MontageRuntimeSetupModel(installerPath: root.appendingPathComponent("installer.py").path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
            try self.receipt(request, version: "other")
        }
        _ = await model.execute(request)
        XCTAssertNil(model.successfulRequest)
        XCTAssertTrue(model.output.contains("不一致"))
        let late = MontageRuntimeSetupModel(installerPath: root.appendingPathComponent("installer.py").path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
            let pointer = root.appendingPathComponent(".montage-release/active")
            try FileManager.default.removeItem(at: pointer)
            try FileManager.default.createSymbolicLink(atPath: pointer.path, withDestinationPath: "versions/v2")
            return try self.receipt(request)
        }
        _ = await late.execute(request)
        XCTAssertNil(late.successfulRequest)
    }

    @MainActor
    func testFailureFullOutputSavedAndNoSelection() async throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        let detail = String(repeating: "full-error ", count: 1000)
        let model = MontageRuntimeSetupModel(installerPath: root.appendingPathComponent("installer.py").path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
            throw BridgeClientError.processFailed(detail)
        }
        _ = await model.execute(request(root))
        XCTAssertNil(model.successfulRequest)
        XCTAssertTrue(model.output.contains(detail))
        XCTAssertTrue(try String(contentsOfFile: XCTUnwrap(model.logPath), encoding: .utf8).contains(detail))
    }

    @MainActor
    func testMigratedWorkspaceRuntimePreparationUsesCurrentStatusNotUnmigratedAssumption() async throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        try Data("{}".utf8).write(to: root.appendingPathComponent(".montage-migration.json"))
        let request = request(root)
        let model = MontageRuntimeSetupModel(installerPath: root.appendingPathComponent("installer.py").path,
            logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
            var document = try JSONSerialization.jsonObject(with: self.receipt(request)) as! [String: Any]
            document["data_migrated"] = true
            return try JSONSerialization.data(withJSONObject: document)
        }
        _ = await model.execute(request)
        XCTAssertEqual(model.successfulRequest, request, model.output)
        XCTAssertFalse(model.isRunning)
    }

    @MainActor
    func testAppReservationPreventsProfileSwitchAndReleasesOnFailure() async throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        let suite = "runtime-reservation-\(UUID())"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite)); defer { defaults.removePersistentDomain(forName: suite) }
        let app = AppModel(defaults: defaults)
        app.updateConfiguration(workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3", runRoot: root.path + "/runs")
        let request = MontageRuntimeRequest(configuration: app.configuration, version: "v1", operation: .reusePython,
            python: "/usr/bin/python3", profile: "beats", npm: "", wheels: "", allowDownloads: false)
        let original = app.configuration
        let model = MontageRuntimeSetupModel(installerPath: root.appendingPathComponent("installer.py").path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
            XCTAssertTrue(app.isBusy); XCTAssertTrue(app.isPreparingRuntime)
            app.updateConfiguration(workspaceRoot: "/other", pythonExecutable: "/other/python", runRoot: "/other/runs")
            XCTAssertEqual(app.configuration, original)
            throw BridgeClientError.processFailed("test failure")
        }
        await app.prepareRuntime(request, using: model, runtime: ClaudeAppRuntime())
        XCTAssertFalse(app.isBusy); XCTAssertFalse(app.isPreparingRuntime)
        XCTAssertEqual(app.configuration, original)
    }

    @MainActor
    func testSelectionRequiresPersistedLogicalExecutable() async throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        let request = request(root, operation: .selectPython)
        let selected = root.path + "/.montage-release/active/python/bin/python"
        let model = MontageRuntimeSetupModel(installerPath: root.appendingPathComponent("installer.py").path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in try self.receipt(request) }
        let unverified = await model.execute(request)
        XCTAssertNil(unverified); XCTAssertNil(model.successfulRequest)
        let bin = root.appendingPathComponent(".montage-release/versions/v1/python/bin")
        try FileManager.default.createDirectory(at: bin, withIntermediateDirectories: true)
        try FileManager.default.createSymbolicLink(atPath: bin.appendingPathComponent("python").path, withDestinationPath: "/usr/bin/python3")
        try config(root, python: selected)
        let verified = await model.execute(request)
        XCTAssertEqual(verified, selected)
    }

    func testOwnedGroupCancellationKillsStubbornGrandchildNotUnrelatedProcess() async throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        let python = ProcessInfo.processInfo.environment["MONTAGE_AGENT_PYTHON"] ?? "/usr/bin/python3"
        let script = root.appendingPathComponent("group.py")
        try """
        import os, signal, subprocess, sys, time
        if os.getpgrp() != os.getpid(): os.setsid()
        child = subprocess.Popen([sys.executable, '-c', 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])
        with open(sys.argv[1], 'w') as f: f.write(str(child.pid))
        time.sleep(60)
        """.write(to: script, atomically: true, encoding: .utf8)
        let unrelated = Process(); unrelated.executableURL = URL(fileURLWithPath: "/bin/sleep"); unrelated.arguments = ["60"]
        try unrelated.run(); defer { if unrelated.isRunning { unrelated.terminate() } }
        let pidFile = root.appendingPathComponent("child.pid")
        let task = Task { try await BridgeClient.runLocalCommand(executable: python, arguments: ["-B", script.path, pidFile.path],
            directory: root.path, timeout: 30, exitMonitorMode: .kernelOnly, ownsProcessGroup: true) }
        for _ in 0..<100 {
            if FileManager.default.fileExists(atPath: pidFile.path) { break }
            try await Task.sleep(for: .milliseconds(20))
        }
        if !FileManager.default.fileExists(atPath: pidFile.path) {
            _ = try await task.value
            XCTFail("group fixture did not write child identity"); return
        }
        let child = try XCTUnwrap(Int32(String(contentsOf: pidFile, encoding: .utf8)))
        defer { if kill(child, 0) == 0 { kill(child, SIGKILL) } }
        task.cancel()
        do { _ = try await task.value; XCTFail("cancelled setup returned success") }
        catch { XCTAssertTrue(error is BridgeClientError) }
        XCTAssertTrue(unrelated.isRunning)
        for _ in 0..<100 {
            if kill(child, 0) != 0 { break }
            try await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertNotEqual(kill(child, 0), 0, "owned npm/pip descendants must be stopped")
    }

    @MainActor
    func testCancelledPreparationCannotSucceedOrRunTwice() async throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        let request = request(root)
        var count = 0
        let model = MontageRuntimeSetupModel(installerPath: root.appendingPathComponent("installer.py").path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
            count += 1
            try await Task.sleep(for: .seconds(30))
            return try self.receipt(request)
        }
        let first = Task { await model.execute(request) }
        for _ in 0..<100 { if model.isRunning { break }; await Task.yield() }
        XCTAssertTrue(model.isRunning)
        _ = await model.execute(request)
        model.cancel()
        _ = await first.value
        XCTAssertEqual(count, 1); XCTAssertNil(model.successfulRequest)
        XCTAssertFalse(model.isRunning)
        XCTAssertNotNil(model.logPath)
    }

    @MainActor
    func testAppSelectionChangesOnlyPythonAfterConfirmedReadback() async throws {
        let root = try workspace(); defer { try? FileManager.default.removeItem(at: root) }
        let suite = "runtime-selection-\(UUID())"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite)); defer { defaults.removePersistentDomain(forName: suite) }
        let app = AppModel(defaults: defaults)
        app.updateConfiguration(workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3", runRoot: root.path + "/runs", claudeExecutable: "/custom/claude")
        let original = app.configuration
        let request = MontageRuntimeRequest(configuration: original, version: "v1", operation: .selectPython,
            python: "/usr/bin/python3", profile: "beats", npm: "", wheels: "", allowDownloads: false)
        let selected = root.path + "/.montage-release/active/python/bin/python"
        let model = MontageRuntimeSetupModel(installerPath: root.appendingPathComponent("installer.py").path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
            let bin = root.appendingPathComponent(".montage-release/versions/v1/python/bin")
            try FileManager.default.createDirectory(at: bin, withIntermediateDirectories: true)
            try FileManager.default.createSymbolicLink(atPath: bin.appendingPathComponent("python").path, withDestinationPath: "/usr/bin/python3")
            try self.config(root, python: selected)
            return try self.receipt(request)
        }
        await app.prepareRuntime(request, using: model, runtime: ClaudeAppRuntime())
        XCTAssertEqual(app.configuration.pythonExecutable, selected)
        XCTAssertEqual(app.configuration.workspaceRoot, original.workspaceRoot)
        XCTAssertEqual(app.configuration.runRoot, original.runRoot)
        XCTAssertEqual(app.configuration.claudeExecutable, original.claudeExecutable)
        XCTAssertEqual(defaults.string(forKey: "montage.pythonExecutable"), selected)
        XCTAssertFalse(app.isPreparingRuntime); XCTAssertFalse(app.isBusy)
    }
}
