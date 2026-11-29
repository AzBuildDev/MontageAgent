import Darwin
import Foundation
import XCTest
@testable import MontageAgent

@MainActor
final class RetrievalSearchLifecycleTests: XCTestCase {
    private final class DeferredRequest {
        var contexts: [RetrievalSearchContext] = []
        var pending: [CheckedContinuation<RetrievalSearchResponse, Error>] = []

        func request(_ context: RetrievalSearchContext) async throws -> RetrievalSearchResponse {
            contexts.append(context)
            return try await withCheckedThrowingContinuation { pending.append($0) }
        }

        func succeed(_ response: RetrievalSearchResponse) { pending.removeFirst().resume(returning: response) }
        func fail() { pending.removeFirst().resume(throwing: BridgeClientError.processFailed("late failure")) }
    }

    private func context(query: String = "road", topK: Int = 10) -> RetrievalSearchContext {
        RetrievalSearchContext(configuration: AppConfiguration(workspaceRoot: "/test", pythonExecutable: "/usr/bin/python3", runRoot: "/test/runs"),
            bridgePath: "/test/scripts/macos_app_bridge.py", database: "/test/semantic-index.sqlite",
            modelLock: "/test/model/lock.json", query: query, topK: topK)
    }

    private func response(id: String = "one", authorized: Bool = false) throws -> RetrievalSearchResponse {
        let row: [String: Any] = ["clip_id": id, "rank": 1, "similarity": 0.2,
            "source": ["relative_path": "fixture.mp4", "source_sha256": String(repeating: "a", count: 64)],
            "start_seconds": 0.0, "end_seconds": 1.0, "index_status": "index_limited",
            "review_mode": "fast", "semantic_status": "unverified", "conflict_count": 0, "conflicts": [],
            "recall_only": true, "editing_authorized": authorized, "auto_edit": false]
        return try JSONDecoder().decode(RetrievalSearchResponse.self,
            from: JSONSerialization.data(withJSONObject: ["result_count": 1, "results": [row]]))
    }

    private func until(_ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(6)
        while !condition(), Date() < deadline { try await Task.sleep(nanoseconds: 5_000_000) }
        XCTAssertTrue(condition(), "request lifecycle did not reach its expected terminal state")
    }

    func testNormalResultAndExactCapturedParameters() async throws {
        let deferred = DeferredRequest()
        let state = RetrievalSearchController(request: deferred.request)
        XCTAssertEqual(state.status, "输入自然语言，搜索当前只读索引。结果仅用于召回，不能直接剪辑。")
        let expected = context(query: "wet street", topK: 37)
        state.start(expected)
        try await until { deferred.contexts.count == 1 }
        XCTAssertEqual(deferred.contexts, [expected])
        XCTAssertTrue(state.isSearching)
        deferred.succeed(try response())
        try await until { !state.isSearching }
        XCTAssertEqual(state.hits.first?.clipID, "one")
        XCTAssertTrue(state.status.contains("返回 1"))
    }

    func testCancelSuppressesSuccessAndWaitsBeforeAllowingNextRequest() async throws {
        let deferred = DeferredRequest()
        let state = RetrievalSearchController(request: deferred.request)
        state.start(context(query: "A"))
        try await until { deferred.contexts.count == 1 }
        state.cancel()
        state.start(context(query: "B"))
        XCTAssertEqual(deferred.contexts.count, 1)
        XCTAssertTrue(state.isSearching)
        XCTAssertTrue(state.isStopping)
        deferred.succeed(try response(id: "old"))
        try await until { !state.isSearching }
        XCTAssertTrue(state.hits.isEmpty)
        XCTAssertFalse(state.isStopping)
        XCTAssertTrue(state.status.contains("检索已停止"))
        state.start(context(query: "B"))
        try await until { deferred.contexts.count == 2 }
        deferred.succeed(try response(id: "new"))
        try await until { !state.isSearching }
        XCTAssertEqual(state.hits.map(\.clipID), ["new"])
    }

    func testContextInvalidationSuppressesLateErrorsAndABAResponses() async throws {
        for fails in [false, true] {
            let deferred = DeferredRequest()
            let state = RetrievalSearchController(request: deferred.request)
            let original = context()
            state.start(original)
            try await until { deferred.contexts.count == 1 }
            state.cancel(message: "changed away", clearResults: true)
            state.cancel(message: "changed back", clearResults: true)
            if fails { deferred.fail() } else { deferred.succeed(try response(id: "old")) }
            try await until { !state.isSearching }
            XCTAssertTrue(state.hits.isEmpty)
            XCTAssertEqual(state.status, "changed back")
            state.start(original)
            try await until { deferred.contexts.count == 2 }
            deferred.succeed(try response(id: "current"))
            try await until { !state.isSearching }
            XCTAssertEqual(state.hits.first?.clipID, "current")
        }
    }

    func testResultConstraintsAndFailureRemainEnforced() async throws {
        let deferred = DeferredRequest()
        let state = RetrievalSearchController(request: deferred.request)
        state.start(context())
        try await until { deferred.contexts.count == 1 }
        deferred.succeed(try response(authorized: true))
        try await until { !state.isSearching }
        XCTAssertTrue(state.hits.isEmpty)
        XCTAssertTrue(state.status.contains("只读候选约束"))
        state.start(context())
        try await until { deferred.contexts.count == 2 }
        deferred.fail()
        try await until { !state.isSearching }
        XCTAssertTrue(state.status.contains("late failure"))
    }

    func testCancellationDoesNotAffectUnrelatedController() async throws {
        let first = DeferredRequest(), second = DeferredRequest()
        let a = RetrievalSearchController(request: first.request)
        let b = RetrievalSearchController(request: second.request)
        a.start(context(query: "A")); b.start(context(query: "B"))
        try await until { first.contexts.count == 1 && second.contexts.count == 1 }
        a.cancel(); first.fail()
        try await until { !a.isSearching }
        XCTAssertTrue(b.isSearching)
        second.succeed(try response(id: "unrelated"))
        try await until { !b.isSearching }
        XCTAssertEqual(b.hits.first?.clipID, "unrelated")
    }

    func testRealHeldBridgeStopsChildAndCanSearchAgainWithoutRetry() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("retrieval-lifecycle-\(UUID())")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let script = root.appendingPathComponent("bridge.py")
        try """
        import json,os,pathlib,sys,time
        root=pathlib.Path(__file__).parent
        r=json.loads(sys.stdin.readline())
        with (root/'requests.jsonl').open('a') as f: f.write(json.dumps(r)+'\\n')
        (root/'pid').write_text(str(os.getpid()))
        if (root/'hold').exists(): time.sleep(600)
        print(json.dumps({'ok':True,'result':{'result_count':0,'results':[]}}),flush=True)
        """.write(to: script, atomically: true, encoding: .utf8)
        try Data().write(to: root.appendingPathComponent("hold"))
        let state = RetrievalSearchController()
        func requestContext(_ query: String) -> RetrievalSearchContext {
            RetrievalSearchContext(configuration: AppConfiguration(workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("runs").path),
                bridgePath: script.path, database: root.appendingPathComponent("semantic-index.sqlite").path,
                modelLock: root.appendingPathComponent("lock.json").path, query: query, topK: 17)
        }
        state.start(requestContext("held"))
        try await until { FileManager.default.fileExists(atPath: root.appendingPathComponent("pid").path) }
        let pid = try XCTUnwrap(Int32(String(contentsOf: root.appendingPathComponent("pid"), encoding: .utf8)))
        state.cancel()
        try await until { !state.isSearching }
        XCTAssertEqual(kill(pid, 0), -1)
        XCTAssertEqual(errno, ESRCH)
        XCTAssertTrue(state.hits.isEmpty)
        var lines = try String(contentsOf: root.appendingPathComponent("requests.jsonl"), encoding: .utf8).split(separator: "\n")
        XCTAssertEqual(lines.count, 1, "cancellation cannot retry or call Resolve")
        try FileManager.default.removeItem(at: root.appendingPathComponent("hold"))
        state.start(requestContext("next"))
        try await until { !state.isSearching }
        XCTAssertTrue(state.status.contains("返回 0"), state.status)
        lines = try String(contentsOf: root.appendingPathComponent("requests.jsonl"), encoding: .utf8).split(separator: "\n")
        XCTAssertEqual(lines.count, 2)
        for line in lines {
            let request = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any])
            XCTAssertEqual(request["command"] as? String, "search_retrieval_v2")
            let params = try XCTUnwrap(request["params"] as? [String: Any])
            XCTAssertEqual(params["top_k"] as? Double, 17)
            XCTAssertEqual(params["workspace_root"] as? String, root.path)
            XCTAssertEqual(params["contract_path"] as? String, root.appendingPathComponent("RETRIEVAL_V2_CONTRACT.json").path)
        }
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("semantic-index.sqlite").path))
    }
}
