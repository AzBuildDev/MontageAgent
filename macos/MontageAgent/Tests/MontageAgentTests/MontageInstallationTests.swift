import XCTest
import Foundation
@testable import MontageAgent

final class MontageInstallationTests: XCTestCase {
    private func root() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("installation tests \(UUID())").resolvingSymlinksInPath()
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return URL(fileURLWithPath: MontageWorkspaceDiscovery.canonicalPath(url.path))
    }

    private func managed(_ root: URL, python: String = "/usr/bin/python3") throws {
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: root.appendingPathComponent(".claude"), withIntermediateDirectories: true)
        try Data().write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"))
        try JSONSerialization.data(withJSONObject: ["format": "montage-local-release-1", "workspace_root": root.path])
            .write(to: root.appendingPathComponent(".montage-installation.json"))
        try JSONSerialization.data(withJSONObject: ["mcpServers": ["montage-engine": ["command": python]]])
            .write(to: root.appendingPathComponent(".claude/montage-mcp.json"))
    }

    private func request(_ root: URL) throws -> MontageInstallationRequest {
        let release = root.appendingPathComponent("release ; shell text")
        try FileManager.default.createDirectory(at: release.appendingPathComponent("support"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: release.appendingPathComponent("Montage Agent.app"), withIntermediateDirectories: true)
        try JSONSerialization.data(withJSONObject: ["format": "montage-local-release-1", "version": "test-v1"])
            .write(to: release.appendingPathComponent("RELEASE.json"))
        return MontageInstallationRequest(release: release.path, workspace: root.appendingPathComponent("new data ; unchanged").path,
                                          python: "/usr/bin/python3", node: "/usr/bin/true")
    }

    private func receipt(_ request: MontageInstallationRequest, workspace: String? = nil) throws -> Data {
        let path = workspace ?? request.canonicalWorkspace
        return try JSONSerialization.data(withJSONObject: ["format": "montage-local-release-1", "workspace_root": path,
            "active_version": "test-v1", "app_path": path + "/Montage Agent.app", "data_migrated": false, "preferences_changed": false])
    }

    func testManagedBundleAncestorDiscoveryAndMovedMarkerRefusal() throws {
        let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
        try managed(root)
        let bundle = root.appendingPathComponent(".montage-release/versions/version/Montage Agent.app")
        XCTAssertEqual(MontageWorkspaceDiscovery.workspace(bundle: bundle), root.path)
        try JSONSerialization.data(withJSONObject: ["format": "montage-local-release-1", "workspace_root": "/previous/root"])
            .write(to: root.appendingPathComponent(".montage-installation.json"))
        XCTAssertNil(MontageWorkspaceDiscovery.workspace(bundle: bundle))
    }

    func testMissingBridgeOrConfigIsNotDiscovered() throws {
        let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
        try managed(root)
        try FileManager.default.removeItem(at: root.appendingPathComponent(".claude/montage-mcp.json"))
        XCTAssertNil(MontageWorkspaceDiscovery.managedWorkspace(containing: root.appendingPathComponent(".montage-release/versions/v/App.app")))
    }

    func testSelectedExternalVenvLogicalPathAndEnvironmentOverride() throws {
        let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
        let python = root.appendingPathComponent("external venv/bin/python")
        try FileManager.default.createDirectory(at: python.deletingLastPathComponent(), withIntermediateDirectories: true)
        try FileManager.default.createSymbolicLink(at: python, withDestinationURL: URL(fileURLWithPath: "/usr/bin/python3"))
        try managed(root, python: python.path)
        XCTAssertEqual(MontageWorkspaceDiscovery.python(workspace: root.path, environment: [:]), python.path)
        XCTAssertEqual(MontageWorkspaceDiscovery.python(workspace: root.path, environment: ["MONTAGE_AGENT_PYTHON": "/usr/bin/true"]), "/usr/bin/true")
    }

    func testDeveloperLayoutStillDiscovered() throws {
        let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
        try managed(root)
        try FileManager.default.removeItem(at: root.appendingPathComponent(".montage-installation.json"))
        XCTAssertEqual(MontageWorkspaceDiscovery.workspace(bundle: root.appendingPathComponent("dist/Montage Agent.app")), root.path)
    }

    func testPosixTemporaryAliasesAndMissingDestinationMatchPythonIdentity() throws {
        let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
        let logical = root.path.replacingOccurrences(of: "/private/var/", with: "/var/")
        XCTAssertEqual(MontageWorkspaceDiscovery.canonicalPath(logical + "/new/child"), root.path + "/new/child")
        try managed(root)
        XCTAssertTrue(MontageWorkspaceDiscovery.isManagedWorkspace(URL(fileURLWithPath: logical)))
        XCTAssertEqual(MontageWorkspaceDiscovery.managedWorkspace(containing: URL(fileURLWithPath: logical + "/.montage-release/versions/v/App.app")), root.path)
    }

    @MainActor
    func testSavedPreferencesWinWithoutRewritingOrInheritingApprovals() throws {
        let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
        try managed(root)
        let suite = "installation defaults \(UUID())"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let bundle = root.appendingPathComponent(".montage-release/versions/v/Montage Agent.app")
        let fresh = AppModel(defaults: defaults, bundleURL: bundle)
        XCTAssertEqual(fresh.configuration.workspaceRoot, root.path)
        XCTAssertNil(defaults.object(forKey: "montage.workspaceRoot"))
        XCTAssertNil(fresh.selectedRun)
        defaults.set("/saved/workspace", forKey: "montage.workspaceRoot")
        defaults.set("/saved/venv/bin/python", forKey: "montage.pythonExecutable")
        defaults.set("/saved/workspace/runs", forKey: "montage.runRoot")
        let saved = AppModel(defaults: defaults, bundleURL: bundle)
        XCTAssertEqual(saved.configuration.workspaceRoot, "/saved/workspace")
        XCTAssertEqual(saved.configuration.pythonExecutable, "/saved/venv/bin/python")
        XCTAssertEqual(saved.configuration.runRoot, "/saved/workspace/runs")
    }

    func testPreflightDoesNotWriteAndRefusesExistingOrInstalledDirectory() throws {
        let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
        let request = try request(root)
        XCTAssertEqual(try request.validated(), request)
        XCTAssertFalse(FileManager.default.fileExists(atPath: request.workspace))
        try FileManager.default.createDirectory(atPath: request.workspace, withIntermediateDirectories: true)
        XCTAssertThrowsError(try request.validated())
        try Data().write(to: URL(fileURLWithPath: request.release).appendingPathComponent("NODE_RUNTIME.json"))
        let other = MontageInstallationRequest(release: request.release, workspace: root.appendingPathComponent("other").path,
                                               python: request.python, node: request.node)
        XCTAssertThrowsError(try other.validated())
    }

    @MainActor
    func testInstallSnapshotExactArgumentsIndependentFromCurrentProfileAndNoDuplicate() async throws {
        let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
        let request = try request(root)
        let script = root.appendingPathComponent("installer.py"); try Data().write(to: script)
        var calls = 0
        let model = MontageInstallationModel(installerPath: script.path, logDirectory: root.appendingPathComponent("logs")) { executable, args, cwd in
            calls += 1
            XCTAssertEqual(executable, request.python)
            XCTAssertEqual(args, ["-B", script.path] + request.arguments)
            XCTAssertEqual(cwd, root.path)
            try self.managed(URL(fileURLWithPath: request.workspace), python: request.python)
            return try self.receipt(request)
        }
        XCTAssertNil(model.receipt)
        XCTAssertEqual(calls, 0)
        let current = AppConfiguration(workspaceRoot: "/old", pythonExecutable: "/old/python", runRoot: "/old/runs", claudeExecutable: "/old/claude")
        XCTAssertThrowsError(try model.configurationToUse(current: current))
        await model.install(request)
        XCTAssertEqual(calls, 1)
        XCTAssertFalse(model.isInstalling)
        XCTAssertEqual(model.receipt?.workspaceRoot, request.canonicalWorkspace)
        let next = try model.configurationToUse(current: current)
        XCTAssertEqual(next.workspaceRoot, request.canonicalWorkspace)
        XCTAssertEqual(next.pythonExecutable, request.python)
        XCTAssertEqual(next.claudeExecutable, current.claudeExecutable)
        XCTAssertEqual(current.workspaceRoot, "/old")
        XCTAssertEqual(try String(contentsOfFile: XCTUnwrap(model.logPath)), model.output)
        await model.install(request)
        XCTAssertEqual(calls, 1)
    }

    @MainActor
    func testWrongReceiptMissingMarkerAndFullErrorsNeverOfferSwitch() async throws {
        for variant in 0..<3 {
            let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
            let request = try request(root)
            let script = root.appendingPathComponent("installer.py"); try Data().write(to: script)
            let fullError = String(repeating: "complete-error-", count: 700)
            let model = MontageInstallationModel(installerPath: script.path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
                if variant == 2 { throw MontageInstallationError.invalid(fullError) }
                return try self.receipt(request, workspace: variant == 0 ? "/wrong" : nil)
            }
            await model.install(request)
            XCTAssertNil(model.receipt); XCTAssertNil(model.installedRequest)
            XCTAssertFalse(model.isInstalling)
            XCTAssertNotNil(model.logPath)
            if variant == 2 { XCTAssertTrue(model.output.contains(fullError)) }
        }
    }

    @MainActor
    func testRealBundledInstallerAndFreshProfileWhenReleaseIsSupplied() async throws {
        let environment = ProcessInfo.processInfo.environment
        guard let release = environment["MONTAGE_INSTALLATION_REAL_RELEASE"],
              let executable = environment["MONTAGE_INSTALLATION_REAL_PYTHON"],
              let node = environment["MONTAGE_INSTALLATION_REAL_NODE"] else {
            throw XCTSkip("Explicit local signed-release acceptance; no downloads or provider required")
        }
        let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
        // A executable file is not necessarily Node. Test the real bundled CLI
        // before accepting the successful path; no partial workspace may remain.
        let wrongNode = MontageInstallationRequest(release: release, workspace: root.appendingPathComponent("rejected node data").path,
                                                  python: executable, node: "/usr/bin/true")
        let script = URL(fileURLWithPath: release).appendingPathComponent("Montage Agent.app/Contents/Resources/bridge/scripts/montage_release.py").path
        let rejected = MontageInstallationModel(installerPath: script, logDirectory: root.appendingPathComponent("rejected logs"))
        await rejected.install(wrongNode)
        XCTAssertNil(rejected.receipt)
        XCTAssertNil(rejected.installedRequest)
        XCTAssertFalse(FileManager.default.fileExists(atPath: wrongNode.workspace))
        XCTAssertTrue(rejected.output.contains("select the Node executable"), rejected.output)
        XCTAssertNotNil(rejected.logPath)
        let request = MontageInstallationRequest(release: release, workspace: root.appendingPathComponent("installed data").path,
                                                python: executable, node: node)
        let installer = MontageInstallationModel(installerPath: script, logDirectory: root.appendingPathComponent("logs"))
        await installer.install(request)
        XCTAssertNotNil(installer.receipt, installer.output)
        let receipt = try XCTUnwrap(installer.receipt)
        let suite = "real installed defaults \(UUID())"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let app = AppModel(defaults: defaults, bundleURL: URL(fileURLWithPath: receipt.appPath))
        XCTAssertEqual(app.configuration.workspaceRoot, receipt.workspaceRoot)
        XCTAssertEqual(app.configuration.pythonExecutable, executable)
        XCTAssertNil(defaults.object(forKey: "montage.workspaceRoot"))
        XCTAssertNil(app.selectedRun)
        await app.checkEnvironment()
        XCTAssertNotNil(app.environmentReport?.pythonVersion)
        XCTAssertFalse(app.isCheckingEnvironment)
        XCTAssertTrue(app.openMontageJobs.isEmpty)
        XCTAssertFalse(FileManager.default.fileExists(atPath: receipt.workspaceRoot + "/config/openmontage-engine.json"))
    }

    func testLocalCommandDrainsLargeOutputAndPreservesArgumentsAndErrors() async throws {
        let root = try root(); defer { try? FileManager.default.removeItem(at: root) }
        let script = root.appendingPathComponent("fixed CLI.py")
        try "import json, sys\nprint(json.dumps(sys.argv[1:]))\nsys.stderr.write('x'*100000)".write(to: script, atomically: true, encoding: .utf8)
        let args = ["semi;colon", "space text", "$not_shell"]
        let result = try await BridgeClient.runLocalCommand(executable: "/usr/bin/python3", arguments: [script.path] + args,
                                                           directory: root.path, timeout: 3, exitMonitorMode: .kernelOnly)
        XCTAssertEqual(try JSONDecoder().decode([String].self, from: result), args)
        try "import sys\nsys.stderr.write('error'*2000)\nsys.exit(7)".write(to: script, atomically: true, encoding: .utf8)
        do {
            _ = try await BridgeClient.runLocalCommand(executable: "/usr/bin/python3", arguments: [script.path],
                                                       directory: root.path, timeout: 3, retainFullError: true)
            XCTFail("expected nonzero exit")
        } catch { XCTAssertTrue(error.localizedDescription.contains(String(repeating: "error", count: 2000))) }
    }
}
