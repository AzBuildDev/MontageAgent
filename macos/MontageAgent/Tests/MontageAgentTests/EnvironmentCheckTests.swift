import XCTest
import Foundation
@testable import MontageAgent

final class EnvironmentCheckTests: XCTestCase {
    @MainActor
    private func fixture(blocked: Bool = false) throws -> (AppModel, URL) {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("setup-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        let script = """
        import json, pathlib, sys, time
        root = pathlib.Path(__file__).resolve().parent.parent
        request = json.loads(sys.stdin.readline())
        assert request['command'] == 'inspect_environment'
        (root / 'started').touch()
        if \(blocked ? "True" : "False"):
            while not (root / 'release').exists(): time.sleep(0.01)
        print(json.dumps({'ok': True, 'result': {'items': [], 'python_version': 'fixture'}}), flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "setup-\(UUID())"))
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        defaults.set("/usr/bin/true", forKey: "montage.claudeExecutable")
        defaults.set(root.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        return (AppModel(defaults: defaults), root)
    }

    func testPickerCancelAndEmptySelectionPreserveEachDraft() {
        for field in SettingsPathField.allCases {
            XCTAssertEqual(field.applying(.failure(CocoaError(.userCancelled)), to: "/original"), "/original")
            XCTAssertEqual(field.applying(.success([]), to: "/original"), "/original")
            XCTAssertEqual(field.applying(.success([URL(fileURLWithPath: "/new")]), to: "/original"), "/new")
        }
    }

    func testRunRootCheckRejectsOutsideRootAndFilesWithoutCreatingAnything() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("setup-paths-\(UUID())")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let file = root.appendingPathComponent("file")
        try Data().write(to: file)
        let link = root.appendingPathComponent("outside-link")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: root.deletingLastPathComponent())
        for path in [root.path, root.path + "-sibling/runs", file.path, link.appendingPathComponent("runs").path] {
            let report = EnvironmentCheckReport.local(configuration: AppConfiguration(workspaceRoot: root.path,
                pythonExecutable: "/usr/bin/python3", runRoot: path), bridgePath: "/missing-bridge")
            XCTAssertFalse(try XCTUnwrap(report.items.first { $0.id == "run_root" }).isPresent, path)
        }
    }

    @MainActor
    func testBrokenBridgeIsNotReportedAsRuntimeReady() async throws {
        let (model, root) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        try "raise ImportError('missing dependency')".write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"),
                                                          atomically: true, encoding: .utf8)
        await model.checkEnvironment()
        XCTAssertNil(model.environmentReport?.pythonVersion)
        let failure = try XCTUnwrap(model.environmentReport?.items.first { $0.id == "bridge_runtime" })
        XCTAssertFalse(failure.isPresent)
        XCTAssertFalse(failure.action.isEmpty)
    }

    @MainActor
    func testCheckDoesNotCreateRunRootOrApproveEditing() async throws {
        let (model, root) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let state = model.orchestrationStore.state
        await model.checkEnvironment()
        XCTAssertEqual(model.environmentReport?.pythonVersion, "fixture")
        XCTAssertFalse(model.isCheckingEnvironment)
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("runs").path))
        XCTAssertEqual(model.orchestrationStore.state, state)
        XCTAssertNil(model.selectedRun)
    }

    @MainActor
    func testMissingPythonProducesActionableLocalReportWithoutStartingBridge() async throws {
        let (model, root) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        model.updateConfiguration(workspaceRoot: root.path, pythonExecutable: "/not-installed/python",
                                  runRoot: root.appendingPathComponent("runs").path)
        await model.checkEnvironment()
        let item = try XCTUnwrap(model.environmentReport?.items.first { $0.id == "python" })
        XCTAssertFalse(item.isPresent)
        XCTAssertFalse(item.action.isEmpty)
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
    }

    @MainActor
    func testCLIOnlyChangeInvalidatesReportAndStaleCheckResponse() async throws {
        let (model, root) = try fixture(blocked: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let task = Task { await model.checkEnvironment() }
        for _ in 0..<200 {
            if FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path) { break }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
        model.updateConfiguration(workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3",
                                  runRoot: root.appendingPathComponent("runs").path, claudeExecutable: "/new-cli")
        try Data().write(to: root.appendingPathComponent("release"))
        await task.value
        XCTAssertNil(model.environmentReport)
        await model.checkEnvironment()
        XCTAssertNotNil(model.environmentReport)
        model.updateConfiguration(workspaceRoot: root.path, pythonExecutable: "/different-python",
                                  runRoot: root.appendingPathComponent("runs").path)
        XCTAssertNil(model.environmentReport)
    }

    @MainActor
    func testWorkspaceAndRunRootChangesDropLateEnvironmentReports() async throws {
        for workspaceChange in [true, false] {
            let (model, root) = try fixture(blocked: true)
            defer { try? FileManager.default.removeItem(at: root) }
            let task = Task { await model.checkEnvironment() }
            for _ in 0..<200 {
                if FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path) { break }
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
            model.updateConfiguration(workspaceRoot: workspaceChange ? root.appendingPathComponent("new").path : root.path,
                                      pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("new-runs").path)
            try Data().write(to: root.appendingPathComponent("release"))
            await task.value
            XCTAssertNil(model.environmentReport)
            XCTAssertFalse(model.isCheckingEnvironment)
        }
    }

    @MainActor
    func testSettingsNavigationDoesNotChangeProductionContext() throws {
        let (model, root) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let state = model.orchestrationStore.state
        var navigation = AppNavigationState()
        let chat = ContentViewDetail.chat(store: model.orchestrationStore,
            onOpenSettings: { navigation.select(.settings) })
        chat.onOpenSettings?()
        XCTAssertEqual(navigation.section, .settings)
        XCTAssertEqual(model.orchestrationStore.state, state)
        XCTAssertNil(model.environmentReport)
    }
}
