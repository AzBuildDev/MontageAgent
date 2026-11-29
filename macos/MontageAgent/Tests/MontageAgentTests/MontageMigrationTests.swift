import XCTest
import Foundation
@testable import MontageAgent

final class MontageMigrationTests: XCTestCase {
    private func fixture() throws -> (URL, MontageInstallationRequest, URL) {
        let root = URL(fileURLWithPath: MontageWorkspaceDiscovery.canonicalPath(
            FileManager.default.temporaryDirectory.appendingPathComponent("Migration UI ; \(UUID())").path))
        let release = root.appendingPathComponent("release")
        let source = root.appendingPathComponent("old data")
        for directory in [release.appendingPathComponent("support"), release.appendingPathComponent("Montage Agent.app"),
                          source.appendingPathComponent("scripts"), source.appendingPathComponent("work"),
                          source.appendingPathComponent("semantic_databases")] {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        }
        try JSONSerialization.data(withJSONObject: ["format": "montage-local-release-1", "version": "v1"])
            .write(to: release.appendingPathComponent("RELEASE.json"))
        try Data().write(to: source.appendingPathComponent("scripts/macos_app_bridge.py"))
        let script = root.appendingPathComponent("installer.py"); try Data().write(to: script)
        return (root, MontageInstallationRequest(release: release.path, workspace: root.appendingPathComponent("new data").path,
            python: "/usr/bin/python3", node: "/usr/bin/true", sourceWorkspace: source.path, activateRetrieval: true), script)
    }

    private func report(_ request: MontageInstallationRequest, updates: [String: Any] = [:]) throws -> Data {
        var migration: [String: Any] = ["format": "montage-workspace-migration-1", "status": "copied",
            "source_workspace": request.canonicalSource!, "history_relative_path": "migration-history/migration-test",
            "source_preserved": true, "private_configuration": "archived_not_activated", "live_jobs_restored": false,
            "approvals_transferred": false, "runtime_bindings_copied": false, "external_media_copied": false,
            "retrieval_activated": true, "retrieval_database_sha256": String(repeating: "a", count: 64)]
        migration.merge(updates) { _, new in new }
        return try JSONSerialization.data(withJSONObject: ["format": "montage-local-release-1",
            "workspace_root": request.canonicalWorkspace, "active_version": "v1", "app_path": request.canonicalWorkspace + "/Montage Agent.app",
            "data_migrated": true, "preferences_changed": false, "migration": migration])
    }

    private func installed(_ request: MontageInstallationRequest, data: Data) throws {
        let root = URL(fileURLWithPath: request.workspace)
        let fm = FileManager.default
        for path in ["scripts", ".claude", "work", "migration-history/migration-test"] {
            try fm.createDirectory(at: root.appendingPathComponent(path), withIntermediateDirectories: true)
        }
        try Data().write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"))
        try Data("{}".utf8).write(to: root.appendingPathComponent(".claude/montage-mcp.json"))
        try JSONSerialization.data(withJSONObject: ["format": "montage-local-release-1", "workspace_root": request.canonicalWorkspace,
            "installation_id": "new-identity"]).write(to: root.appendingPathComponent(".montage-installation.json"))
        let raw = try JSONSerialization.jsonObject(with: data) as! [String: Any]
        var migration = raw["migration"] as! [String: Any]
        migration["workspace_root"] = request.canonicalWorkspace; migration["installation_id"] = "new-identity"
        try JSONSerialization.data(withJSONObject: migration).write(to: root.appendingPathComponent(".montage-migration.json"))
    }

    func testFixedCopyArgumentsNoShellAndPreflightNoWrites() throws {
        let (root, request, _) = try fixture(); defer { try? FileManager.default.removeItem(at: root) }
        XCTAssertEqual(try request.validated(), request)
        XCTAssertFalse(FileManager.default.fileExists(atPath: request.workspace))
        XCTAssertEqual(request.arguments(appPID: 123), ["migrate", "--release", request.release, "--workspace", request.workspace,
            "--python", request.python, "--node", request.node, "--source-workspace", request.sourceWorkspace!, "--activate-retrieval", "--app-pid", "123"])
        var install = request; install.sourceWorkspace = nil; install.activateRetrieval = false
        XCTAssertEqual(install.arguments(appPID: 123), install.arguments)
        XCTAssertFalse(install.arguments.contains("--app-pid"))
    }

    func testSourceLinkMovedMarkerAndOverlapRejected() throws {
        let (root, request, _) = try fixture(); defer { try? FileManager.default.removeItem(at: root) }
        let source = URL(fileURLWithPath: request.sourceWorkspace!)
        var changed = MontageInstallationRequest(release: request.release, workspace: source.appendingPathComponent("child").path,
            python: request.python, node: request.node, sourceWorkspace: request.sourceWorkspace, activateRetrieval: true)
        XCTAssertThrowsError(try changed.validated())
        let alias = root.appendingPathComponent("alias"); try FileManager.default.createSymbolicLink(at: alias, withDestinationURL: source)
        changed = request; changed.sourceWorkspace = alias.path
        XCTAssertThrowsError(try changed.validated())
        try JSONSerialization.data(withJSONObject: ["format": "montage-local-release-1", "workspace_root": "/old/address"])
            .write(to: source.appendingPathComponent(".montage-installation.json"))
        XCTAssertThrowsError(try request.validated())
    }

    func testApprovalPrivateActivationSourceAndHistoryMismatchRejected() throws {
        let (root, request, _) = try fixture(); defer { try? FileManager.default.removeItem(at: root) }
        for updates: [String: Any] in [["approvals_transferred": true], ["live_jobs_restored": true],
            ["private_configuration": "activated"], ["source_workspace": "/foreign"],
            ["history_relative_path": "migration-history/../work"], ["history_relative_path": "/outside"],
            ["retrieval_activated": false], ["runtime_bindings_copied": true]] {
            let receipt = try JSONDecoder().decode(MontageInstallationReceipt.self, from: report(request, updates: updates))
            XCTAssertThrowsError(try receipt.validate(for: request))
        }
    }

    @MainActor
    func testCopiedHistoryReadbackIndependentSwitchAndNoDuplicate() async throws {
        let (root, request, script) = try fixture(); defer { try? FileManager.default.removeItem(at: root) }
        var calls = 0
        let model = MontageInstallationModel(installerPath: script.path, logDirectory: root.appendingPathComponent("logs")) { executable, args, _ in
            calls += 1
            XCTAssertEqual(executable, request.python)
            XCTAssertEqual(args, ["-B", script.path] + request.arguments(appPID: ProcessInfo.processInfo.processIdentifier))
            let data = try self.report(request); try self.installed(request, data: data); return data
        }
        await model.install(request)
        XCTAssertNotNil(model.receipt, model.output); XCTAssertEqual(calls, 1)
        let current = AppConfiguration(workspaceRoot: "/old", pythonExecutable: "/old/python", runRoot: "/old/runs", claudeExecutable: "/old/claude")
        let next = try model.configurationToUse(current: current)
        XCTAssertEqual(next.workspaceRoot, request.canonicalWorkspace); XCTAssertEqual(next.claudeExecutable, current.claudeExecutable)
        XCTAssertFalse(model.receipt!.migration!.approvalsTransferred)
        await model.install(request); XCTAssertEqual(calls, 1)
        let history = URL(fileURLWithPath: request.workspace).appendingPathComponent("migration-history/migration-test")
        try FileManager.default.removeItem(at: history)
        try FileManager.default.createSymbolicLink(at: history, withDestinationURL: root)
        XCTAssertThrowsError(try model.configurationToUse(current: current))
    }

    @MainActor
    func testMissingHistoryOrChangedIdentityNeverOfferSwitchOrReplay() async throws {
        for missingHistory in [true, false] {
            let (root, request, script) = try fixture(); defer { try? FileManager.default.removeItem(at: root) }
            var calls = 0
            let model = MontageInstallationModel(installerPath: script.path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
                calls += 1
                let data = try self.report(request); try self.installed(request, data: data)
                let path = URL(fileURLWithPath: request.workspace)
                if missingHistory { try FileManager.default.removeItem(at: path.appendingPathComponent("migration-history/migration-test")) }
                else {
                    try JSONSerialization.data(withJSONObject: ["format": "montage-local-release-1", "workspace_root": request.canonicalWorkspace,
                        "installation_id": "changed"]).write(to: path.appendingPathComponent(".montage-installation.json"))
                }
                return data
            }
            await model.install(request)
            XCTAssertNil(model.receipt); XCTAssertNil(model.installedRequest); XCTAssertNotNil(model.logPath)
            await model.install(request); XCTAssertEqual(calls, 1, "existing target is retained, never replayed or overwritten")
        }
    }

    @MainActor
    func testCurrentProfileReservedUntilCopyFinishesAndReleasedOnFailure() async throws {
        let (root, request, script) = try fixture(); defer { try? FileManager.default.removeItem(at: root) }
        let suite = "migration-reservation-\(UUID())"; let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let app = AppModel(defaults: defaults)
        app.updateConfiguration(workspaceRoot: request.sourceWorkspace!, pythonExecutable: request.python, runRoot: request.sourceWorkspace! + "/runs")
        let snapshot = app.configuration
        let model = MontageInstallationModel(installerPath: script.path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
            XCTAssertTrue(app.isMigratingWorkspace); XCTAssertTrue(app.isBusy)
            app.updateConfiguration(workspaceRoot: "/other", pythonExecutable: "/other/python", runRoot: "/other/runs")
            XCTAssertEqual(app.configuration, snapshot)
            throw BridgeClientError.processFailed("fixture copy failure")
        }
        await app.migrateWorkspace(request, configuration: snapshot, using: model, runtime: ClaudeAppRuntime())
        XCTAssertFalse(app.isMigratingWorkspace); XCTAssertFalse(app.isBusy); XCTAssertEqual(app.configuration, snapshot)
        XCTAssertNil(model.receipt); XCTAssertNotNil(model.logPath)
    }

    @MainActor
    func testBusyOrLateProfileDoesNotLaunchCopy() async throws {
        let (root, request, script) = try fixture(); defer { try? FileManager.default.removeItem(at: root) }
        let suite = "migration-busy-\(UUID())"; let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let app = AppModel(defaults: defaults); let snapshot = app.configuration
        var calls = 0
        let model = MontageInstallationModel(installerPath: script.path, logDirectory: root.appendingPathComponent("logs")) { _, _, _ in
            calls += 1; return try self.report(request)
        }
        app.isBusy = true
        await app.migrateWorkspace(request, configuration: snapshot, using: model, runtime: ClaudeAppRuntime())
        app.isBusy = false
        app.updateConfiguration(workspaceRoot: "/other", pythonExecutable: "/other/python", runRoot: "/other/runs")
        await app.migrateWorkspace(request, configuration: snapshot, using: model, runtime: ClaudeAppRuntime())
        XCTAssertEqual(calls, 0); XCTAssertFalse(app.isMigratingWorkspace)
    }
}
