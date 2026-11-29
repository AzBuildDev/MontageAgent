import XCTest
import Foundation
@testable import MontageAgent

final class LocalSemanticImportTests: XCTestCase {
    private let configuration = AppConfiguration(
        workspaceRoot: "/fixture", pythonExecutable: "/usr/bin/python3", runRoot: "/fixture/runs")
    private let source = "/external/local-index"

    private func document(activated: Bool = false) -> [String: Any] {
        [
            "format": "montage-local-semantic-import-result-1",
            "status": "accepted_as_derived_validation_index", "state": "ready",
            "workspace_root": configuration.workspaceRoot, "source_path": source,
            "database_path": activated ? "/fixture/semantic_databases/local-verified/abc/semantic-index.sqlite" : NSNull(),
            "contract_path": activated ? "/fixture/semantic_databases/local-verified/abc/LOCAL_SEMANTIC_INDEX.json" : "/external/local-index/LOCAL_SEMANTIC_INDEX.json",
            "database_sha256": String(repeating: "a", count: 64),
            "contract_sha256": String(repeating: "b", count: 64),
            "active_revision": activated ? String(repeating: "d", count: 64) : "missing",
            "selected_count": 54, "verified_count": 51, "rejected_count": 3,
            "supplied_frame_count": 427, "recall_only": true,
            "editing_authorized": false, "activated": activated,
            "database_installed": activated, "backup_path": NSNull(),
            "reused_existing_database": false,
        ]
    }

    private func decode(_ value: [String: Any]) throws -> LocalSemanticImportReceipt {
        try JSONDecoder().decode(LocalSemanticImportReceipt.self,
                                 from: JSONSerialization.data(withJSONObject: value))
    }

    func testReceiptKeepsVerifiedCountsAndSeparateReadOnlyScope() throws {
        let inspected = try decode(document()).validated(
            configuration: configuration, source: source, activated: false)
        XCTAssertEqual(inspected.verifiedCount, 51)
        XCTAssertEqual(inspected.rejectedCount, 3)
        XCTAssertEqual(inspected.suppliedFrameCount, 427)
        XCTAssertTrue(inspected.recallOnly)
        XCTAssertFalse(inspected.editingAuthorized)
        let installed = try decode(document(activated: true)).validated(
            configuration: configuration, source: source, activated: true)
        XCTAssertTrue(installed.databasePath?.contains("/semantic_databases/local-verified/") == true)
    }

    func testReceiptRejectsScopeCountHashAndInstalledPathMismatches() throws {
        let changes: [(String, Any)] = [
            ("format", "native-video-retrieval-import-result-2"),
            ("status", "pending"), ("workspace_root", "/other"),
            ("source_path", "/other"), ("recall_only", false),
            ("editing_authorized", true), ("verified_count", 50),
            ("database_sha256", "short"), ("supplied_frame_count", 10),
        ]
        for (key, value) in changes {
            var row = document(); row[key] = value
            XCTAssertThrowsError(try decode(row).validated(
                configuration: configuration, source: source, activated: false), key)
        }
        for path in ["/outside/semantic-index.sqlite",
                     "/fixture/semantic_databases-evil/semantic-index.sqlite"] {
            var row = document(activated: true); row["database_path"] = path
            XCTAssertThrowsError(try decode(row).validated(
                configuration: configuration, source: source, activated: true))
        }
        var wrongContract = document(activated: true)
        wrongContract["contract_path"] = "/fixture/semantic_databases/local-verified/abc/OTHER.json"
        XCTAssertThrowsError(try decode(wrongContract).validated(
            configuration: configuration, source: source, activated: true))
        var splitPair = document(activated: true)
        splitPair["contract_path"] = "/fixture/semantic_databases/local-verified/other/LOCAL_SEMANTIC_INDEX.json"
        XCTAssertThrowsError(try decode(splitPair).validated(
            configuration: configuration, source: source, activated: true))
        var badBackup = document(activated: true)
        badBackup["backup_path"] = "/outside/local-semantic-active.backup-old.json"
        XCTAssertThrowsError(try decode(badBackup).validated(
            configuration: configuration, source: source, activated: true))
    }

    @MainActor
    func testModelRequiresFreshInspectionAndSingleBoundActivation() async throws {
        let model = LocalSemanticImportModel(); model.sourcePath = source
        let inspection = try decode(document()), installed = try decode(document(activated: true))
        await model.inspect(configuration: configuration) { configuration, source in
            XCTAssertEqual(configuration, self.configuration); XCTAssertEqual(source, self.source)
            return inspection
        }
        let request = try model.request(configuration: configuration)
        XCTAssertEqual(Set(request.parameters.keys), ["workspace_root", "source_path", "expected_contract_sha256",
                                                       "expected_database_sha256", "expected_active_revision"])
        var writes = 0
        await model.activate(request) { supplied in
            writes += 1; XCTAssertEqual(supplied, request); return installed
        }
        XCTAssertEqual(writes, 1); XCTAssertEqual(model.receipt, installed)
        XCTAssertThrowsError(try model.request(configuration: configuration))
        await model.activate(request) { _ in writes += 1; return installed }
        XCTAssertEqual(writes, 1)
    }

    @MainActor
    func testChangedSourceAndLateResultCannotClaimSuccess() async throws {
        let model = LocalSemanticImportModel(); model.sourcePath = source
        let inspection = try decode(document())
        await model.inspect(configuration: configuration) { _, _ in
            model.sourcePath = "/external/changed"
            return inspection
        }
        XCTAssertNil(model.inspection); XCTAssertNil(model.receipt)
        model.sourcePath = source
        await model.inspect(configuration: configuration) { _, _ in inspection }
        let request = try model.request(configuration: configuration)
        model.reset(configuration: configuration)
        await model.activate(request) { _ in XCTFail("stale request must not write"); return inspection }
        XCTAssertNil(model.receipt)
    }

    func testLocalSearchResponseDecodesDescriptionsWithoutEditingAuthority() throws {
        let row: [String: Any] = [
            "clip_id": "clip", "rank": 1, "similarity": 0.0,
            "source": ["relative_path": "coast/lighthouse.mp4", "source_sha256": String(repeating: "c", count: 64)],
            "start_seconds": 0.0, "end_seconds": 12.0,
            "index_status": "verified_local", "review_mode": "local_verified",
            "semantic_status": "verified", "conflict_count": 0,
            "adjudication_reasons": [], "conflicts": [], "recall_only": true,
            "editing_authorized": false, "auto_edit": false,
            "retrieval_kind": "local_verified", "candidate_id": "local:clip:shot",
            "summary": "A lighthouse above a snowy harbor.", "camera": "High aerial drift.",
        ]
        func response(_ candidate: [String: Any]) throws -> RetrievalSearchResponse {
            let value: [String: Any] = [
            "result_count": 1,
            "results": [candidate],
            ]
            return try JSONDecoder().decode(
                RetrievalSearchResponse.self, from: JSONSerialization.data(withJSONObject: value))
        }
        let hits = try response(row).validated(expectedKind: .localVerified)
        XCTAssertEqual(hits.first?.reviewModeTitle, "本地人工验收")
        XCTAssertEqual(hits.first?.summary, "A lighthouse above a snowy harbor.")
        XCTAssertEqual(hits.first?.candidateID, "local:clip:shot")
        XCTAssertFalse(try XCTUnwrap(hits.first).editingAuthorized)
        for (field, value) in [
            ("retrieval_kind", "windows_v2"), ("index_status", "index_limited"),
            ("review_mode", "fast"), ("semantic_status", "unverified"),
            ("candidate_id", ""), ("summary", ""),
        ] {
            var changed = row; changed[field] = value
            XCTAssertThrowsError(try response(changed).validated(expectedKind: .localVerified), field)
        }
        var nonZeroSimilarity = row; nonZeroSimilarity["similarity"] = 0.2
        XCTAssertThrowsError(try response(nonZeroSimilarity).validated(expectedKind: .localVerified))
    }

    @MainActor
    func testRealControllerDispatchesOnlyLocalSearchParameters() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("local-search-bridge-\(UUID())")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let script = root.appendingPathComponent("bridge.py")
        let responseRow: [String: Any] = [
            "clip_id": "clip", "rank": 1, "similarity": 0.0,
            "source": ["relative_path": "coast/lighthouse.mp4", "source_sha256": String(repeating: "c", count: 64)],
            "start_seconds": 0.0, "end_seconds": 12.0,
            "index_status": "verified_local", "review_mode": "local_verified",
            "semantic_status": "verified", "conflict_count": 0,
            "adjudication_reasons": [], "conflicts": [], "recall_only": true,
            "editing_authorized": false, "auto_edit": false,
            "retrieval_kind": "local_verified", "candidate_id": "local:clip:shot",
            "summary": "A lighthouse above a snowy harbor.", "camera": "High aerial drift.",
        ]
        let encoded = try String(data: JSONSerialization.data(withJSONObject: [
            "ok": true, "result": ["result_count": 1, "results": [responseRow]],
        ]), encoding: .utf8).map { Data($0.utf8).base64EncodedString() } ?? ""
        try """
        import base64,json,pathlib,sys
        root=pathlib.Path(__file__).parent
        request=json.loads(sys.stdin.readline())
        (root/'request.json').write_text(json.dumps(request))
        print(base64.b64decode('\(encoded)').decode(),flush=True)
        """.write(to: script, atomically: true, encoding: .utf8)
        let configuration = AppConfiguration(
            workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3",
            runRoot: root.appendingPathComponent("runs").path)
        let database = root.appendingPathComponent("semantic_databases/local-verified/id/semantic-index.sqlite").path
        let context = RetrievalSearchContext(
            configuration: configuration, bridgePath: script.path, kind: .localVerified,
            database: database, modelLock: "", mediaRoot: "/Volumes/Media",
            query: "灯塔 港湾", topK: 17)
        let controller = RetrievalSearchController()
        controller.start(context)
        let deadline = Date().addingTimeInterval(6)
        while controller.isSearching, Date() < deadline {
            try await Task.sleep(nanoseconds: 5_000_000)
        }
        XCTAssertFalse(controller.isSearching)
        XCTAssertEqual(controller.hits.first?.candidateID, "local:clip:shot")
        let request = try XCTUnwrap(JSONSerialization.jsonObject(
            with: Data(contentsOf: root.appendingPathComponent("request.json"))) as? [String: Any])
        XCTAssertEqual(request["command"] as? String, "search_local_semantic_index")
        let params = try XCTUnwrap(request["params"] as? [String: Any])
        XCTAssertEqual(Set(params.keys), ["workspace_root", "database_path", "contract_path",
                                           "media_root", "query", "top_k"])
        XCTAssertEqual(params["database_path"] as? String, database)
        XCTAssertEqual(params["contract_path"] as? String,
                       (database as NSString).deletingLastPathComponent + "/LOCAL_SEMANTIC_INDEX.json")
        XCTAssertEqual(params["media_root"] as? String, "/Volumes/Media")
        XCTAssertEqual(params["query"] as? String, "灯塔 港湾")
        XCTAssertEqual(params["top_k"] as? Double, 17)
    }

    @MainActor
    func testAppDispatchesOnlyBoundLocalInspectionAndImportWithoutTaskMutation() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("local-index-bridge-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let config = AppConfiguration(workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3",
                                      runRoot: root.appendingPathComponent("runs").path)
        let selectedSource = "/external/local-index"
        for activated in [false, true] {
            var value = document(activated: activated)
            value["workspace_root"] = config.workspaceRoot
            value["source_path"] = selectedSource
            if activated {
                value["database_path"] = root.appendingPathComponent(
                    "semantic_databases/local-verified/abc/semantic-index.sqlite").path
                value["contract_path"] = root.appendingPathComponent(
                    "semantic_databases/local-verified/abc/LOCAL_SEMANTIC_INDEX.json").path
            }
            try JSONSerialization.data(withJSONObject: value).write(
                to: root.appendingPathComponent(activated ? "installed.json" : "inspection.json"))
        }
        let script = """
        import json,pathlib,sys
        root=pathlib.Path(__file__).resolve().parent.parent
        request=json.loads(sys.stdin.readline())
        with (root/'commands.log').open('a') as log: log.write(json.dumps(request)+'\\n')
        name='installed.json' if request['command']=='import_local_semantic_source' else 'inspection.json'
        print(json.dumps({'id':request.get('id'),'ok':True,'result':json.loads((root/name).read_text())}),flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "local-index-bridge-\(UUID())"))
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        defaults.set(config.runRoot, forKey: "montage.runRoot")
        let model = AppModel(defaults: defaults)
        let originalState = model.orchestrationStore.state
        let inspection = try await model.inspectLocalSemanticImportSource(
            configuration: config, source: selectedSource)
        let request = LocalSemanticImportRequest(configuration: config, inspection: inspection)
        let installed = try await model.activateLocalSemanticImport(request)
        XCTAssertTrue(installed.activated)
        XCTAssertEqual(model.orchestrationStore.state, originalState)
        XCTAssertNil(model.selectedRun)
        let lines = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
            .split(separator: "\n")
        XCTAssertEqual(lines.count, 2)
        let commands = try lines.map {
            try JSONDecoder().decode(JSONValue.self, from: Data($0.utf8))
        }
        guard case .object(let first) = commands[0], case .object(let last) = commands[1] else {
            return XCTFail("expected bridge command objects")
        }
        XCTAssertEqual(first["command"], .string("inspect_local_semantic_import_source"))
        XCTAssertEqual(last["command"], .string("import_local_semantic_source"))
        XCTAssertEqual(last["params"], .object(request.parameters))
    }
}
