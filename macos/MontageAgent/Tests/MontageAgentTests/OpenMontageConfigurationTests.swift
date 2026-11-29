import XCTest
import Foundation
@testable import MontageAgent

final class OpenMontageConfigurationTests: XCTestCase {
    private let config = AppConfiguration(workspaceRoot: "/fixture", pythonExecutable: "/usr/bin/python3", runRoot: "/fixture/runs")
    private let paths = OpenMontageConfigurationPaths(engineRoot: "/engine space", mediaRoot: "/media space", modelBundleLock: "/bundle/lock.json")

    private func snapshot(_ config: AppConfiguration, paths: OpenMontageConfigurationPaths? = nil,
                          saved: Bool = false) -> OpenMontageConfigurationSnapshot {
        OpenMontageConfigurationSnapshot(workspaceRoot: config.workspaceRoot, revision: saved ? "new" : "old",
            paths: paths ?? self.paths, changed: saved ? true : nil, backupPath: saved ? "/fixture/config/backup.json" : nil,
            modelWeightsVerified: saved ? false : nil, databaseModified: saved ? false : nil)
    }

    func testOnlyLocalAbsolutePathParametersAndSnapshotBinding() throws {
        XCTAssertEqual(try paths.validated(), paths)
        for invalid in ["", "relative", "https://example.com/model", "/bad\0path"] {
            var draft = paths; draft.mediaRoot = invalid
            XCTAssertThrowsError(try draft.validated())
        }
        let request = OpenMontageConfigurationSave(configuration: config, snapshot: snapshot(config), paths: paths)
        XCTAssertEqual(Set(request.parameters.keys), ["workspace_root", "paths", "expected_revision"])
        XCTAssertEqual(request.parameters["workspace_root"], .string(config.workspaceRoot))
    }

    @MainActor
    func testReadDoesNotSaveAndConfirmationIsImmutable() async throws {
        let value = snapshot(config)
        let model = OpenMontageConfigurationModel(reader: { _, _ in value })
        await model.load(configuration: config, bridgePath: "/fixture/bridge")
        let request = try model.request(configuration: config)
        model.paths.mediaRoot = "/changed draft"
        XCTAssertEqual(request.paths, paths)
        XCTAssertNil(model.receipt)
        XCTAssertFalse(model.isSaving)
        let result = snapshot(config, paths: request.paths, saved: true)
        var saves = 0
        await model.save(request) { supplied in saves += 1; XCTAssertEqual(supplied, request); return result }
        XCTAssertEqual(saves, 1)
        XCTAssertEqual(model.receipt, result)
        XCTAssertEqual(model.paths, request.paths)
        model.paths.mediaRoot = "/unsaved new draft"
        XCTAssertNil(model.receipt, "editing a draft must not keep a saved-success label")
    }

    @MainActor
    func testWrongWorkspaceReadAndChangedContextCannotSave() async throws {
        let other = AppConfiguration(workspaceRoot: "/other", pythonExecutable: "/usr/bin/python3", runRoot: "/other/runs")
        let wrong = snapshot(other)
        let model = OpenMontageConfigurationModel(reader: { _, _ in wrong })
        await model.load(configuration: config, bridgePath: "/fixture/bridge")
        XCTAssertNil(model.snapshot)
        XCTAssertNotNil(model.error)
        XCTAssertThrowsError(try model.request(configuration: config))
        let good = snapshot(config)
        let bound = OpenMontageConfigurationModel(reader: { _, _ in good })
        await bound.load(configuration: config, bridgePath: "/fixture/bridge")
        XCTAssertThrowsError(try bound.request(configuration: other))
    }

    @MainActor
    func testSaveFailureRetainsDraftAndNoSuccessReceipt() async throws {
        let value = snapshot(config)
        let model = OpenMontageConfigurationModel(reader: { _, _ in value })
        await model.load(configuration: config, bridgePath: "/fixture/bridge")
        model.paths.mediaRoot = "/new media"
        let request = try model.request(configuration: config)
        await model.save(request) { _ in throw OpenMontageConfigurationError.message("stale config") }
        XCTAssertEqual(model.error, "stale config")
        XCTAssertEqual(model.paths, request.paths)
        XCTAssertNil(model.receipt)
        XCTAssertFalse(model.isSaving)
    }

    @MainActor
    func testMismatchedSaveReceiptNeverClaimsSuccess() async throws {
        let value = snapshot(config)
        let model = OpenMontageConfigurationModel(reader: { _, _ in value })
        await model.load(configuration: config, bridgePath: "/fixture/bridge")
        let request = try model.request(configuration: config)
        var different = paths; different.mediaRoot = "/other media"
        let wrong = snapshot(config, paths: different, saved: true)
        await model.save(request) { _ in wrong }
        XCTAssertNil(model.receipt)
        XCTAssertNotNil(model.error)
    }

    @MainActor
    func testLateReadDoesNotReplaceNewWorkspace() async throws {
        let old = snapshot(config)
        let other = AppConfiguration(workspaceRoot: "/other", pythonExecutable: "/usr/bin/python3", runRoot: "/other/runs")
        let newer = snapshot(other)
        var continuation: CheckedContinuation<OpenMontageConfigurationSnapshot, Never>?
        let model = OpenMontageConfigurationModel(reader: { config, _ in
            if config.workspaceRoot == "/fixture" { return await withCheckedContinuation { continuation = $0 } }
            return newer
        })
        let first = Task { await model.load(configuration: config, bridgePath: "/fixture/bridge") }
        while continuation == nil { await Task.yield() }
        await model.load(configuration: other, bridgePath: "/other/bridge")
        continuation?.resume(returning: old)
        await first.value
        XCTAssertEqual(model.snapshot, newer)
        XCTAssertFalse(model.isLoading)
        XCTAssertNil(model.error)
    }

    @MainActor
    func testLateSaveDoesNotAppearInNewWorkspaceAndDuplicateSaveIsIgnored() async throws {
        let value = snapshot(config)
        let other = AppConfiguration(workspaceRoot: "/other", pythonExecutable: "/usr/bin/python3", runRoot: "/other/runs")
        let newer = snapshot(other)
        let model = OpenMontageConfigurationModel(reader: { config, _ in config.workspaceRoot == "/fixture" ? value : newer })
        await model.load(configuration: config, bridgePath: "/fixture/bridge")
        let request = try model.request(configuration: config)
        let saved = snapshot(config, saved: true)
        var continuation: CheckedContinuation<OpenMontageConfigurationSnapshot, Never>?
        let first = Task { await model.save(request) { _ in await withCheckedContinuation { continuation = $0 } } }
        while continuation == nil { await Task.yield() }
        await model.save(request) { _ in XCTFail("duplicate writer"); return saved }
        await model.load(configuration: other, bridgePath: "/other/bridge")
        continuation?.resume(returning: saved)
        await first.value
        XCTAssertEqual(model.snapshot, newer)
        XCTAssertNil(model.receipt)
        XCTAssertFalse(model.isSaving)
    }

    @MainActor
    func testAppRefusesBusyAndChangedWorkspaceBeforeBridge() async throws {
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "config-tests-\(UUID())"))
        defaults.set("/fixture", forKey: "montage.workspaceRoot")
        let app = AppModel(defaults: defaults)
        let request = OpenMontageConfigurationSave(configuration: config, snapshot: snapshot(config), paths: paths)
        app.configuration = config
        app.isBusy = true
        do { _ = try await app.saveOpenMontageConfiguration(request); XCTFail("busy save") } catch {}
        app.isBusy = false
        app.configuration = AppConfiguration(workspaceRoot: "/other", pythonExecutable: "/usr/bin/python3", runRoot: "/other/runs")
        do { _ = try await app.saveOpenMontageConfiguration(request); XCTFail("other workspace save") } catch {}
        XCTAssertNil(app.environmentReport)
    }

    @MainActor
    func testActualBridgeSaveInvalidatesLateEnvironmentReportWithoutChangingPreferences() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("config bridge \(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let script = """
        import json, pathlib, sys, time
        root = pathlib.Path(__file__).resolve().parent.parent
        request = json.loads(sys.stdin.readline())
        if request['command'] == 'inspect_environment':
            (root / 'started').touch()
            while not (root / 'release').exists(): time.sleep(0.01)
            result = {'items': [], 'python_version': 'stale-before-save'}
        else:
            assert request['command'] == 'save_openmontage_configuration'
            params = request['params']
            result = {'workspace_root': params['workspace_root'], 'paths': params['paths'], 'revision': 'new',
                      'changed': True, 'model_weights_verified': False, 'database_modified': False}
        print(json.dumps({'ok': True, 'result': result}), flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let suite = "config-bridge-\(UUID())"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        defaults.set("/usr/bin/true", forKey: "montage.claudeExecutable")
        defaults.set(root.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        let app = AppModel(defaults: defaults)
        let previous = app.configuration
        let check = Task { await app.checkEnvironment() }
        for _ in 0..<200 {
            if FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path) { break }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
        let request = OpenMontageConfigurationSave(configuration: previous, snapshot: snapshot(previous), paths: paths)
        let result = try await app.saveOpenMontageConfiguration(request)
        XCTAssertEqual(result.paths, paths)
        try Data().write(to: root.appendingPathComponent("release"))
        await check.value
        XCTAssertNil(app.environmentReport)
        XCTAssertFalse(app.isBusy)
        XCTAssertEqual(app.openMontageJobsReadback, .notLoaded)
        XCTAssertEqual(app.configuration, previous)
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("runs").path))
    }
}
