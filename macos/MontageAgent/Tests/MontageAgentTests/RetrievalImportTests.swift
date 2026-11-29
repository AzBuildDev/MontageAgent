import XCTest
import Foundation
@testable import MontageAgent

final class RetrievalImportTests: XCTestCase {
    private let config = AppConfiguration(workspaceRoot: "/fixture", pythonExecutable: "/usr/bin/python3", runRoot: "/fixture/runs")
    private let source = "/external/index.zip"

    private func document(_ configuration: AppConfiguration? = nil, activated: Bool = false) -> [String: Any] {
        let configuration = configuration ?? config
        var value: [String: Any] = [
            "format": "native-video-retrieval-import-result-2", "status": "accepted", "state": "ready",
            "workspace_root": configuration.workspaceRoot, "source_path": source,
            "database_sha256": "database", "retrieval_contract_sha256": "contract", "active_revision": activated ? "new" : "missing",
            "build_id": "build", "review_mode": "fast",
            "capabilities": ["candidate_search": true, "auto_edit": false, "index_status": "index_limited"],
            "coverage": ["required_segment_count": 3, "completed_segment_count": 2],
            "recall_only": true, "editing_authorized": false, "activated": activated,
            "reused_existing_database": false
        ]
        if activated { value["database_path"] = configuration.workspaceRoot + "/semantic_databases/snapshot/semantic-index.sqlite" }
        else { value["database_installed"] = false }
        return value
    }
    private func decode(_ value: [String: Any]) throws -> RetrievalImportReceipt {
        try JSONDecoder().decode(RetrievalImportReceipt.self, from: JSONSerialization.data(withJSONObject: value))
    }

    func testReceiptKeepsProducerModeCoverageAndRecallOnlyScope() throws {
        for (mode, title) in [("fast", "单模型快速"), ("standard", "双模型标准"), ("conflict_review", "双模型冲突复核")] {
            var value = document(); value["review_mode"] = mode
            let result = try decode(value).validated(configuration: config, source: source, activated: false)
            XCTAssertEqual(result.reviewModeTitle, title)
            XCTAssertEqual(result.capabilities.indexStatus, "index_limited")
            XCTAssertEqual(result.coverage.completedSegmentCount, 2)
            XCTAssertTrue(result.recallOnly); XCTAssertFalse(result.editingAuthorized)
        }
    }

    func testWrongReceiptIdentityScopeAndTemporaryDatabaseNeverPass() throws {
        for (key, wrong) in [("format", "other" as Any), ("status", "rejected"), ("state", "failed"),
                             ("workspace_root", "/other"), ("source_path", "/other.zip"),
                             ("recall_only", false), ("editing_authorized", true), ("activated", true),
                             ("database_sha256", ""), ("retrieval_contract_sha256", ""), ("active_revision", ""),
                             ("database_installed", true), ("database_path", "/temporary/semantic-index.sqlite"),
                             ("coverage", ["required_segment_count": 1, "completed_segment_count": 2])] {
            var value = document(); value[key] = wrong
            XCTAssertThrowsError(try decode(value).validated(configuration: config, source: source, activated: false), key)
        }
        for path in ["/outside/index.sqlite", "/fixture/semantic_databases-evil/index.sqlite",
                     "/fixture/semantic_databases/../../outside/index.sqlite"] {
            var value = document(activated: true); value["database_path"] = path
            XCTAssertThrowsError(try decode(value).validated(configuration: config, source: source, activated: true))
        }
    }

    func testInstalledPathUsesCanonicalWorkspaceAliasAndRejectsEscapingLink() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("index-alias-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("semantic_databases"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let configuration = AppConfiguration(workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("runs").path)
        var value = document(configuration, activated: true)
        value["database_path"] = MontageWorkspaceDiscovery.canonicalPath(root.path) + "/semantic_databases/snapshot/semantic-index.sqlite"
        XCTAssertNoThrow(try decode(value).validated(configuration: configuration, source: source, activated: true))
        try FileManager.default.createSymbolicLink(at: root.appendingPathComponent("semantic_databases/outside"), withDestinationURL: root.deletingLastPathComponent())
        value["database_path"] = root.path + "/semantic_databases/outside/index.sqlite"
        XCTAssertThrowsError(try decode(value).validated(configuration: configuration, source: source, activated: true))
    }

    @MainActor
    func testInspectIsReadOnlyAndActivationRequiresFreshExplicitRequest() async throws {
        let model = RetrievalImportModel(); model.sourcePath = source
        let inspection = try decode(document()), installed = try decode(document(activated: true))
        await model.inspect(configuration: config) { configuration, path in
            XCTAssertEqual(configuration, self.config); XCTAssertEqual(path, self.source)
            return inspection
        }
        XCTAssertEqual(model.inspection, inspection); XCTAssertNil(model.receipt)
        let request = try model.request(configuration: config)
        XCTAssertEqual(Set(request.parameters.keys), ["workspace_root", "source_path", "expected_contract_sha256", "expected_database_sha256", "expected_active_revision"])
        XCTAssertEqual(request.parameters["expected_active_revision"], .string("missing"))
        var writes = 0
        await model.activate(request) { supplied in writes += 1; XCTAssertEqual(supplied, request); return installed }
        XCTAssertEqual(writes, 1); XCTAssertEqual(model.receipt, installed); XCTAssertNil(model.inspection)
        XCTAssertThrowsError(try model.request(configuration: config))
        await model.activate(request) { _ in writes += 1; return installed }
        XCTAssertEqual(writes, 1, "old confirmation cannot activate twice")
    }

    @MainActor
    func testInvalidInputReportsErrorWithoutStartingReader() async {
        let model = RetrievalImportModel()
        for path in ["", "relative.zip", "https://example.com/index.zip", "/bad\0path"] {
            model.sourcePath = path
            await model.inspect(configuration: config) { _, _ in XCTFail("must not perform IO"); throw RetrievalImportError.message("unexpected") }
            XCTAssertNotNil(model.error); XCTAssertNil(model.inspection); XCTAssertFalse(model.isChecking)
        }
    }

    @MainActor
    func testChangedSourceAndConfigurationInvalidateConfirmation() async throws {
        let model = RetrievalImportModel(); model.sourcePath = source
        let inspection = try decode(document())
        await model.inspect(configuration: config) { _, _ in inspection }
        let request = try model.request(configuration: config)
        model.sourcePath = "/new.zip"
        XCTAssertNil(model.inspection); XCTAssertThrowsError(try model.request(configuration: config))
        await model.activate(request) { _ in XCTFail("stale source cannot write"); return inspection }
        model.sourcePath = source
        await model.inspect(configuration: config) { _, _ in inspection }
        var other = config; other.runRoot = "/fixture/new-runs"
        XCTAssertThrowsError(try model.request(configuration: other))
        model.reset(configuration: other)
        await model.activate(request) { _ in XCTFail("stale configuration cannot write"); return inspection }
        XCTAssertNil(model.receipt)
    }

    @MainActor
    func testLateInspectionDroppedEvenWhenConfigurationOrSourceReturnsToOriginal() async throws {
        for changeConfiguration in [true, false] {
            let model = RetrievalImportModel(); model.sourcePath = source
            let inspection = try decode(document())
            await model.inspect(configuration: config) { _, _ in
                if changeConfiguration {
                    var other = self.config; other.runRoot = "/fixture/new-runs"
                    model.reset(configuration: other); model.reset(configuration: self.config)
                } else { model.sourcePath = "/new.zip"; model.sourcePath = self.source }
                return inspection
            }
            XCTAssertNil(model.inspection); XCTAssertNil(model.error); XCTAssertFalse(model.isChecking)
        }
    }

    @MainActor
    func testLateActivationDoesNotClaimSuccessInChangedContext() async throws {
        let model = RetrievalImportModel(); model.sourcePath = source
        let inspection = try decode(document()), installed = try decode(document(activated: true))
        await model.inspect(configuration: config) { _, _ in inspection }
        let request = try model.request(configuration: config)
        await model.activate(request) { _ in
            model.reset(configuration: self.config) // generation changes even if values return unchanged
            return installed
        }
        XCTAssertNil(model.receipt); XCTAssertNil(model.inspection); XCTAssertFalse(model.isImporting)
    }

    @MainActor
    func testFailedOrMismatchedActivationRequiresReinspectionAndNeverRetries() async throws {
        for failure in ["exception", "wrong_database", "wrong_contract", "wrong_workspace", "not_activated"] {
            let model = RetrievalImportModel(); model.sourcePath = source
            let inspection = try decode(document())
            await model.inspect(configuration: config) { _, _ in inspection }
            let request = try model.request(configuration: config)
            var calls = 0
            await model.activate(request) { _ in
                calls += 1
                if failure == "exception" { throw RetrievalImportError.message("complete failure detail") }
                var value = self.document(activated: true)
                value[failure == "wrong_database" ? "database_sha256" : failure == "wrong_contract" ? "retrieval_contract_sha256" : failure == "wrong_workspace" ? "workspace_root" : "activated"] = failure == "not_activated" ? false : "wrong"
                return try self.decode(value)
            }
            XCTAssertEqual(calls, 1); XCTAssertNotNil(model.error); XCTAssertNil(model.receipt); XCTAssertNil(model.inspection)
            XCTAssertThrowsError(try model.request(configuration: config))
            XCTAssertFalse(model.isImporting)
        }
    }

    func testSetupSummaryDoesNotTreatMissingRowsOrOptionalVisionAsReady() {
        let empty = EnvironmentCheckReport(items: [], pythonVersion: nil)
        XCTAssertEqual(empty.setupSteps.count, 4)
        XCTAssertTrue(empty.setupSteps.allSatisfy { !$0.filesFound && $0.detail == "尚未完成本组检查" })
        var items = EnvironmentCheckReport.setupGroups.flatMap(\.keys).map {
            EnvironmentCheckItem(id: $0, title: $0, status: "present", detail: "found", action: "")
        }
        items.append(.init(id: "python_torch", title: "optional vision", status: "missing", detail: "", action: ""))
        let report = EnvironmentCheckReport(items: items, pythonVersion: "fixture")
        XCTAssertTrue(report.setupSteps.allSatisfy { $0.filesFound && $0.detail.contains("实际功能仍待验证") })
        let removed = items.filter { $0.id != "media" }
        XCTAssertFalse(EnvironmentCheckReport(items: removed, pythonVersion: nil).setupSteps[1].filesFound)
        let unknown = items.map { $0.id == "retrieval" ? EnvironmentCheckItem(id: $0.id, title: $0.title, status: "unknown", detail: "", action: "") : $0 }
        XCTAssertFalse(EnvironmentCheckReport(items: unknown, pythonVersion: nil).setupSteps[2].filesFound)
    }

    @MainActor
    private func withBridgeModel(_ work: (AppModel, URL) async throws -> Void) async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("index-bridge-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let configuration = AppConfiguration(workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("runs").path)
        for activated in [false, true] {
            try JSONSerialization.data(withJSONObject: document(configuration, activated: activated)).write(
                to: root.appendingPathComponent(activated ? "installed.json" : "inspection.json"))
        }
        let script = """
        import json,pathlib,sys,time
        root=pathlib.Path(__file__).resolve().parent.parent
        request=json.loads(sys.stdin.readline())
        with (root/'commands.log').open('a') as log: log.write(json.dumps(request)+'\\n')
        (root/'started').touch()
        while (root/'wait').exists() and not (root/'release').exists(): time.sleep(0.01)
        if (root/'fail').exists():
            response={'id':request.get('id'),'ok':False,'error':{'code':'import_failed','message':'full import failure detail'}}
        else:
            result=json.loads((root/('installed.json' if request['command']=='import_retrieval_source' else 'inspection.json')).read_text())
            response={'id':request.get('id'),'ok':True,'result':result}
        print(json.dumps(response),flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "index-bridge-\(UUID())"))
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        defaults.set(configuration.runRoot, forKey: "montage.runRoot")
        try await work(AppModel(defaults: defaults), root)
    }

    @MainActor
    func testAppDispatchOnlyInspectionAndExplicitBoundImportWithoutTaskMutation() async throws {
        try await withBridgeModel { model, root in
            let configuration = model.configuration, state = model.orchestrationStore.state
            let inspection = try await model.inspectRetrievalImportSource(configuration: configuration, source: self.source)
            XCTAssertFalse(inspection.activated); XCTAssertFalse(model.isBusy)
            let request = RetrievalImportRequest(configuration: configuration, inspection: inspection)
            let installed = try await model.activateRetrievalImport(request)
            XCTAssertTrue(installed.activated); XCTAssertFalse(model.isBusy)
            XCTAssertEqual(model.orchestrationStore.state, state); XCTAssertNil(model.selectedRun)
            let lines = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8).split(separator: "\n")
            XCTAssertEqual(lines.count, 2)
            let commands = try lines.map { try JSONDecoder().decode(JSONValue.self, from: Data($0.utf8)) }
            guard case .object(let first) = commands[0], case .object(let last) = commands[1] else { return XCTFail() }
            XCTAssertEqual(first["command"], .string("inspect_retrieval_import_source"))
            XCTAssertEqual(first["params"], .object(["workspace_root": .string(configuration.workspaceRoot), "source_path": .string(self.source)]))
            XCTAssertEqual(last["command"], .string("import_retrieval_source"))
            XCTAssertEqual(last["params"], .object(request.parameters))
        }
    }

    @MainActor
    func testAppBusyAndChangedConfigurationRefuseBeforeBridgeIO() async throws {
        try await withBridgeModel { model, root in
            let configuration = model.configuration
            for busy in [true, false] {
                model.isBusy = busy
                var supplied = configuration
                if !busy { supplied.runRoot += "-other" }
                do { _ = try await model.inspectRetrievalImportSource(configuration: supplied, source: self.source); XCTFail("must refuse") }
                catch { XCTAssertTrue(error.localizedDescription.contains("工作区已改变或任务正在运行")) }
                XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
            }
        }
    }

    @MainActor
    func testAppDropsLateOperationAfterConfigurationChangedAndRestored() async throws {
        try await withBridgeModel { model, root in
            try Data().write(to: root.appendingPathComponent("wait"))
            let original = model.configuration
            let task = Task { try await model.inspectRetrievalImportSource(configuration: original, source: self.source) }
            let deadline = Date().addingTimeInterval(4)
            while !FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path) && Date() < deadline {
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
            model.updateConfiguration(workspaceRoot: root.appendingPathComponent("other").path,
                                      pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("other/runs").path)
            model.configuration = original
            try Data().write(to: root.appendingPathComponent("release"))
            do { _ = try await task.value; XCTFail("late response must not be accepted") }
            catch { XCTAssertTrue(error.localizedDescription.contains("不要重复导入")) }
            XCTAssertFalse(model.isBusy); XCTAssertNil(model.selectedRun)
        }
    }

    @MainActor
    func testAppBridgeFailureKeepsFullDetailAndDoesNotRetry() async throws {
        try await withBridgeModel { model, root in
            try Data().write(to: root.appendingPathComponent("fail"))
            do { _ = try await model.inspectRetrievalImportSource(configuration: model.configuration, source: self.source); XCTFail() }
            catch { XCTAssertTrue(error.localizedDescription.contains("full import failure detail")) }
            XCTAssertFalse(model.isBusy); XCTAssertNil(model.selectedRun)
            XCTAssertEqual(try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8).split(separator: "\n").count, 1)
        }
    }
}
