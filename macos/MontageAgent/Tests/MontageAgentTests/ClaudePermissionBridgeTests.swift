import Darwin
import Foundation
import XCTest
@testable import MontageAgent

/// ClaudePermissionBridge D13b 内核真实网络回归：全部请求都打本机
/// 127.0.0.1 随机端口（URLSession 与原始 TCP socket 双通道，无 mock）。
/// 覆盖：valid allow/deny 精确 JSON、全部已接收错误请求 200+deny、
/// binding 变化、expiry/invalidate/shutdown、第 9 个并发请求、token/完整
/// input 不泄漏、仅绑定 loopback。
final class ClaudePermissionBridgeTests: XCTestCase {

    // MARK: - 工具

    private final class BindingBox: @unchecked Sendable {
        private let lock = NSLock()
        private var value: String
        init(_ value: String) { self.value = value }
        var current: String {
            lock.lock()
            defer { lock.unlock() }
            return value
        }
        func set(_ newValue: String) {
            lock.lock()
            value = newValue
            lock.unlock()
        }
    }

    private struct Context {
        let workspace: URL
        let otherWorkspace: URL
        let binding: BindingBox
        let bridge: ClaudePermissionBridge
        let endpoint: ClaudePermissionBridge.EndpointConfig
    }

    private enum TestError: Error {
        case socket
        case connectionRefused(Int32)
        case sendFailed(Int32)
        case readFailed(Int32)
        case readTimeout
        case badResponse
        case pendingTimeout(expected: Int, actual: Int)
    }

    private let expectedAllowBody = "{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"allow\"}}"

    private func expectedDenyBody(message: String) -> String {
        "{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"deny\",\"permissionDecisionReason\":\"\(message)\"}}"
    }

    private func canonical(_ path: String) -> String {
        path.withCString { realpath($0, nil) }.map { String(cString: $0) } ?? path
    }

    private func makeContext(
        deadline: TimeInterval = 20,
        tools: Set<String> = ["Bash", "Read", "Write"],
        binding: String = "trust-1",
        maxPending: Int = 8,
        maxHeaderBytes: Int = 64 * 1024
    ) throws -> Context {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-permission-bridge-\(UUID().uuidString)")
        let workspace = root.appendingPathComponent("workspace")
        let other = root.appendingPathComponent("other")
        try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: other, withIntermediateDirectories: true)
        let box = BindingBox(binding)
        let bridge = ClaudePermissionBridge(configuration: .init(
            workspaceRoot: workspace.path,
            governedToolNames: tools,
            trustBindingProvider: { box.current },
            connectionDeadline: deadline,
            maxPending: maxPending,
            maxHeaderBytes: maxHeaderBytes
        ))
        let endpoint = try bridge.start()
        return Context(workspace: workspace, otherWorkspace: other, binding: box, bridge: bridge, endpoint: endpoint)
    }

    private func cleanup(_ ctx: Context) {
        ctx.bridge.shutdown()
        try? FileManager.default.removeItem(at: ctx.workspace.deletingLastPathComponent())
    }

    private func makeHookBody(
        cwd: String,
        sessionID: Any = "sess-abc",
        hookEventName: Any = "PreToolUse",
        toolName: Any = "Bash",
        toolInput: Any? = ["command": "echo hi"],
        permissionMode: Any? = "default",
        permissionSuggestions: Any? = nil,
        extraFields: [String: Any] = [:]
    ) throws -> Data {
        var body: [String: Any] = [
            "session_id": sessionID,
            "cwd": cwd,
            "hook_event_name": hookEventName,
            "tool_name": toolName,
            "tool_input": toolInput ?? NSNull(),
        ]
        if let permissionMode { body["permission_mode"] = permissionMode }
        if let permissionSuggestions { body["permission_suggestions"] = permissionSuggestions }
        for (key, value) in extraFields { body[key] = value }
        return try JSONSerialization.data(withJSONObject: body)
    }

    private func makeRequest(endpoint: ClaudePermissionBridge.EndpointConfig, body: Data) -> URLRequest {
        var request = URLRequest(url: endpoint.url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("Bearer \(endpoint.token)", forHTTPHeaderField: "Authorization")
        request.httpBody = body
        return request
    }

    private func validHeaders(_ ctx: Context, bodyLength: Int) -> [(String, String)] {
        [
            ("Authorization", "Bearer \(ctx.endpoint.token)"),
            ("Content-Type", "application/json"),
            ("Content-Length", "\(bodyLength)"),
        ]
    }

    private func waitForPending(_ bridge: ClaudePermissionBridge, count: Int, timeout: TimeInterval = 10) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while bridge.pendingRequests.count != count {
            if Date() >= deadline {
                throw TestError.pendingTimeout(expected: count, actual: bridge.pendingRequests.count)
            }
            try await Task.sleep(nanoseconds: 20_000_000)
        }
    }

    private func connectTo(host: String, port: UInt16) throws -> Int32 {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { throw TestError.socket }
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = port.bigEndian
        // 注意：不要用 withCString 闭包内嵌 withUnsafePointer(to: &捕获变量)，
        // Swift 6.3 类型检查器对该模式会报 "failed to produce diagnostic"。
        var rawAddress = in_addr()
        let parsed = host.withCString { hostBytes in
            inet_pton(AF_INET, hostBytes, &rawAddress)
        }
        guard parsed == 1 else {
            close(fd)
            throw TestError.socket
        }
        addr.sin_addr = rawAddress
        let connectResult = withUnsafePointer(to: &addr) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard connectResult == 0 else {
            let error = errno
            close(fd)
            throw TestError.connectionRefused(error)
        }
        return fd
    }

    private func canConnect(host: String, port: UInt16) -> Bool {
        guard let fd = try? connectTo(host: host, port: port) else { return false }
        close(fd)
        return true
    }

    private func sendAll(_ fd: Int32, _ data: Data) throws {
        var offset = 0
        while offset < data.count {
            let sent = data.withUnsafeBytes { raw in
                Darwin.send(fd, raw.baseAddress!.advanced(by: offset), data.count - offset, 0)
            }
            if sent < 0 {
                if errno == EINTR { continue }
                throw TestError.sendFailed(errno)
            }
            offset += sent
        }
    }

    private func readAll(_ fd: Int32, timeout: TimeInterval) throws -> Data {
        var result = Data()
        let deadline = Date().addingTimeInterval(timeout)
        while true {
            if Date() >= deadline { throw TestError.readTimeout }
            var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: Int16(0))
            let pollResult = poll(&pfd, 1, 100)
            if pollResult < 0 {
                if errno == EINTR { continue }
                throw TestError.readFailed(errno)
            }
            if pollResult == 0 { continue }
            var chunk = [UInt8](repeating: 0, count: 4096)
            let received = chunk.withUnsafeMutableBytes { raw in
                recv(fd, raw.baseAddress, 4096, 0)
            }
            if received == 0 { return result }
            if received < 0 {
                if errno == EINTR { continue }
                throw TestError.readFailed(errno)
            }
            result.append(contentsOf: chunk[0 ..< received])
        }
    }

    private func rawHTTP(
        endpoint: ClaudePermissionBridge.EndpointConfig,
        method: String = "POST",
        path: String? = nil,
        version: String = "1.1",
        headers: [(String, String)] = [],
        body: Data = Data(),
        extra: Data = Data(),
        readTimeout: TimeInterval = 10
    ) throws -> (status: Int, body: Data) {
        let fd = try connectTo(host: "127.0.0.1", port: endpoint.port)
        defer { close(fd) }
        var request = "\(method) \(path ?? endpoint.hookPath) HTTP/\(version)\r\n"
        request += "Host: 127.0.0.1:\(endpoint.port)\r\n"
        for (name, value) in headers { request += "\(name): \(value)\r\n" }
        request += "\r\n"
        var payload = Data(request.utf8)
        payload.append(body)
        payload.append(extra)
        try sendAll(fd, payload)
        shutdown(fd, SHUT_WR)
        let response = try readAll(fd, timeout: readTimeout)
        guard let separator = response.range(of: Data("\r\n\r\n".utf8)) else { throw TestError.badResponse }
        let head = String(decoding: response[..<separator.lowerBound], as: UTF8.self)
        let responseBody = Data(response[separator.upperBound...])
        let statusLine = head.split(separator: "\r\n").first.map(String.init) ?? ""
        let components = statusLine.split(separator: " ")
        let status = components.count >= 2 ? (Int(components[1]) ?? 0) : 0
        return (status, responseBody)
    }

    private func rawHTTPAsync(
        endpoint: ClaudePermissionBridge.EndpointConfig,
        method: String = "POST",
        path: String? = nil,
        version: String = "1.1",
        headers: [(String, String)] = [],
        body: Data = Data(),
        extra: Data = Data(),
        readTimeout: TimeInterval = 15
    ) async throws -> (status: Int, body: Data) {
        try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global().async {
                do {
                    continuation.resume(returning: try self.rawHTTP(
                        endpoint: endpoint, method: method, path: path, version: version,
                        headers: headers, body: body, extra: extra, readTimeout: readTimeout
                    ))
                } catch {
                    continuation.resume(throwing: error)
                }
            }
        }
    }

    private func readOnly(port: UInt16, timeout: TimeInterval) throws -> Data {
        let fd = try connectTo(host: "127.0.0.1", port: port)
        defer { close(fd) }
        return try readAll(fd, timeout: timeout)
    }

    private func denyDecision(from body: Data) throws -> (behavior: String, message: String?) {
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: body) as? [String: Any])
        let output = try XCTUnwrap(object["hookSpecificOutput"] as? [String: Any])
        return (
            output["permissionDecision"] as? String ?? "",
            output["permissionDecisionReason"] as? String
        )
    }

    private func nonLoopbackIPv4Addresses() -> [String] {
        var addresses: [String] = []
        var interfaceList: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&interfaceList) == 0 else { return [] }
        defer { freeifaddrs(interfaceList) }
        var cursor = interfaceList
        while let current = cursor {
            if let addr = current.pointee.ifa_addr, addr.pointee.sa_family == UInt8(AF_INET) {
                var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
                let result = getnameinfo(
                    addr,
                    socklen_t(addr.pointee.sa_len),
                    &host,
                    socklen_t(host.count),
                    nil,
                    0,
                    NI_NUMERICHOST
                )
                if result == 0 {
                    let address = String(cString: host)
                    if !address.hasPrefix("127.") {
                        addresses.append(address)
                    }
                }
            }
            cursor = current.pointee.ifa_next
        }
        return addresses
    }

    // MARK: - 1) valid auth/request -> pending -> allow exact JSON

    func testValidRequestApprovedReturnsExactAllowJSON() async throws {
        let ctx = try makeContext()
        defer { cleanup(ctx) }
        let body = try makeHookBody(cwd: ctx.workspace.path, toolInput: ["command": "ls -la", "timeout": 5])
        async let result: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: body))
        try await waitForPending(ctx.bridge, count: 1)
        let pending = try XCTUnwrap(ctx.bridge.pendingRequests.first)
        XCTAssertEqual(pending.toolName, "Bash")
        XCTAssertEqual(pending.sessionID, "sess-abc")
        XCTAssertEqual(pending.trustBinding, "trust-1")
        XCTAssertTrue(ctx.bridge.respond(id: pending.id, decision: .allow, expectedTrustBinding: "trust-1"))
        let (data, response) = try await result
        let http = try XCTUnwrap(response as? HTTPURLResponse)
        XCTAssertEqual(http.statusCode, 200)
        XCTAssertEqual(String(decoding: data, as: UTF8.self), expectedAllowBody)
        try await waitForPending(ctx.bridge, count: 0)
    }

    // MARK: - 2) user deny exact JSON + 一次性响应

    func testValidRequestDeniedReturnsExactDenyAndRespondIsSingleShot() async throws {
        let ctx = try makeContext()
        defer { cleanup(ctx) }
        XCTAssertFalse(ctx.bridge.respond(id: UUID(), decision: .allow, expectedTrustBinding: "trust-1"), "未知 requestID 必须无作用")
        let body = try makeHookBody(cwd: ctx.workspace.path)
        async let result: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: body))
        try await waitForPending(ctx.bridge, count: 1)
        let pending = try XCTUnwrap(ctx.bridge.pendingRequests.first)
        XCTAssertTrue(ctx.bridge.respond(id: pending.id, decision: .deny(message: "Denied by user"), expectedTrustBinding: "trust-1"))
        XCTAssertFalse(ctx.bridge.respond(id: pending.id, decision: .allow, expectedTrustBinding: "trust-1"), "已响应后重复/迟到响应必须无作用")
        let (data, _) = try await result
        XCTAssertEqual(String(decoding: data, as: UTF8.self), expectedDenyBody(message: "Denied by user"))
        try await waitForPending(ctx.bridge, count: 0)
    }

    // MARK: - 3) 显示模型：canonical compact preview / deadline / binding

    func testPendingExposesCanonicalCompactPreviewAndDeadline() async throws {
        let ctx = try makeContext(deadline: 30)
        defer { cleanup(ctx) }
        let input: [String: Any] = ["z": "last", "a": ["nested": true, "list": [3, 1, 2]], "b": 1.5]
        let body = try makeHookBody(cwd: ctx.workspace.path, toolInput: input)
        async let result: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: body))
        try await waitForPending(ctx.bridge, count: 1)
        let pending = try XCTUnwrap(ctx.bridge.pendingRequests.first)
        let canonicalData = try JSONSerialization.data(withJSONObject: input, options: [.sortedKeys, .withoutEscapingSlashes])
        let canonical = String(decoding: canonicalData, as: UTF8.self)
        XCTAssertEqual(pending.inputPreview, canonical, "preview 必须是 canonical compact JSON")
        XCTAssertEqual(pending.toolInputCanonicalJSON, canonical, "内存保留的完整 tool input 必须是 canonical compact JSON")
        XCTAssertNil(pending.toolUseID)
        let roundTripped = try JSONDecoder().decode(ClaudePermissionBridge.JSONValue.self, from: Data(canonical.utf8))
        XCTAssertEqual(roundTripped, pending.toolInput, "toolInput 必须与保留的 canonical JSON 无损互解")
        XCTAssertEqual(pending.toolInput, .object([
            "z": .string("last"),
            "a": .object(["nested": .bool(true), "list": .array([.number(3), .number(1), .number(2)])]),
            "b": .number(1.5),
        ]), "toolInput 必须保留完整结构化输入")
        XCTAssertEqual(pending.deadline.timeIntervalSince(pending.receivedAt), 30, accuracy: 1)
        XCTAssertEqual(pending.trustBinding, "trust-1")
        XCTAssertTrue(ctx.bridge.respond(id: pending.id, decision: .deny(message: "done"), expectedTrustBinding: "trust-1"))
        _ = try await result

        // 超大 input：preview 有界截断
        let bigInput = ["data": String(repeating: "x", count: 5000)]
        let bigBody = try makeHookBody(cwd: ctx.workspace.path, toolInput: bigInput)
        async let bigResult: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: bigBody))
        try await waitForPending(ctx.bridge, count: 1)
        let bigPending = try XCTUnwrap(ctx.bridge.pendingRequests.first)
        XCTAssertEqual(bigPending.inputPreview.count, 512, "preview 必须被截断到 maxPreviewCharacters")
        XCTAssertEqual(bigPending.inputPreview, String(bigPending.inputPreview.prefix(512)))
        XCTAssertTrue(ctx.bridge.respond(id: bigPending.id, decision: .deny(message: "done"), expectedTrustBinding: "trust-1"))
        _ = try await bigResult
    }

    // MARK: - 4) 全部已接收错误请求 -> 200 + 显式 deny，且不产生 pending

    func testInvalidRequestsAllReturn200ExplicitDenyAndNeverEnterPending() async throws {
        let ctx = try makeContext()
        defer { cleanup(ctx) }
        let validBody = try makeHookBody(cwd: ctx.workspace.path)
        let validJSON = try JSONSerialization.jsonObject(with: validBody) as! [String: Any]
        let validData = try JSONSerialization.data(withJSONObject: validJSON)
        let otherWorkspaceBody = try makeHookBody(cwd: canonical(ctx.otherWorkspace.path))
        let wrongToolBody = try makeHookBody(cwd: ctx.workspace.path, toolName: "BashExtra")
        let wrongEventBody = try makeHookBody(cwd: ctx.workspace.path, hookEventName: "Notification")
        let malformedBody = Data("{not json".utf8)
        let arrayRootBody = Data("[1,2,3]".utf8)
        let invalidUTF8Body = Data([0xC3, 0x28])
        let badSessionBody = try makeHookBody(cwd: ctx.workspace.path, sessionID: 123)
        let badInputBody = try makeHookBody(cwd: ctx.workspace.path, toolInput: "not-an-object")
        let badEventBody = try makeHookBody(cwd: ctx.workspace.path, hookEventName: 42)
        let badToolBody = try makeHookBody(cwd: ctx.workspace.path, toolName: ["Bash"])
        let badModeBody = try makeHookBody(cwd: ctx.workspace.path, permissionMode: 123)
        let missingInputBody = try makeHookBody(cwd: ctx.workspace.path, toolInput: nil)
        let emptySessionBody = try makeHookBody(cwd: ctx.workspace.path, sessionID: "")
        let nullCwdBody = try makeHookBody(cwd: ctx.workspace.path, extraFields: ["cwd": NSNull()])
        let emptyToolBody = try makeHookBody(cwd: ctx.workspace.path, toolName: "")
        let nulToolBody = try makeHookBody(cwd: ctx.workspace.path, toolName: "Bash\u{0}")
        let badToolUseIDBody = try makeHookBody(cwd: ctx.workspace.path, extraFields: ["tool_use_id": 123])
        let emptyToolUseIDBody = try makeHookBody(cwd: ctx.workspace.path, extraFields: ["tool_use_id": ""])
        let nulToolUseIDBody = try makeHookBody(cwd: ctx.workspace.path, extraFields: ["tool_use_id": "toolu_01\u{0}"])
        let deepNestingBody = Data((String(repeating: "[", count: 600) + String(repeating: "]", count: 600)).utf8)

        struct RawCase {
            var name: String
            var method = "POST"
            var path: String? = nil
            var version = "HTTP/1.1"
            var headers: [(String, String)] = []
            var body = Data()
            var extra = Data()
        }
        var cases: [RawCase] = []
        func add(_ name: String, method: String = "POST", path: String? = nil, version: String = "HTTP/1.1", headers: [(String, String)] = [], body: Data = Data(), extra: Data = Data()) {
            cases.append(RawCase(name: name, method: method, path: path, version: version, headers: headers, body: body, extra: extra))
        }

        let noAuth = [("Content-Type", "application/json"), ("Content-Length", "0")]
        let auth = { [("Authorization", "Bearer \(ctx.endpoint.token)")] }
        func withAuth(_ rest: [(String, String)]) -> [(String, String)] { auth() + rest }
        let contentTypeJSON = ("Content-Type", "application/json")
        let cl = { (length: Int) in ("Content-Length", "\(length)") }

        add("缺失 Authorization", headers: noAuth)
        add("错误 token", headers: withAuth([contentTypeJSON, cl(0)]).map { $0.0 == "Authorization" ? ("Authorization", "Bearer wrong-token") : $0 })
        add("非 Bearer scheme", headers: withAuth([contentTypeJSON, cl(0)]).map { $0.0 == "Authorization" ? ("Authorization", "Basic abc") : $0 })
        add("错误 path", path: "/nope", headers: withAuth([contentTypeJSON, cl(0)]))
        add("GET 方法", method: "GET", headers: withAuth([contentTypeJSON, cl(0)]))
        add("小写方法", method: "post", headers: withAuth([contentTypeJSON, cl(0)]))
        add("HTTP/1.0", version: "1.0", headers: withAuth([contentTypeJSON, cl(0)]))
        add("错误 Content-Type", headers: withAuth([("Content-Type", "text/plain"), cl(0)]))
        add("重复 Content-Length", headers: withAuth([contentTypeJSON, cl(1), cl(1)]))
        add("负数 Content-Length", headers: withAuth([contentTypeJSON, ("Content-Length", "-5")]))
        add("非数字 Content-Length", headers: withAuth([contentTypeJSON, ("Content-Length", "12x")]))
        add("Transfer-Encoding chunked", headers: withAuth([contentTypeJSON, ("Transfer-Encoding", "chunked")]))
        add("Content-Length 过大", headers: withAuth([contentTypeJSON, ("Content-Length", "300000")]))
        add("缺失 Content-Length", headers: withAuth([contentTypeJSON]))
        add("缺失 Content-Type", headers: withAuth([cl(0)]))
        add("malformed JSON", headers: withAuth([contentTypeJSON, cl(malformedBody.count)]), body: malformedBody)
        add("截断 body", headers: withAuth([contentTypeJSON, ("Content-Length", "500")]), body: Data("short".utf8))
        add("body 后额外 pipelined 字节", headers: withAuth([contentTypeJSON, cl(validData.count)]), body: validData, extra: Data("EXTRA".utf8))
        add("session_id 类型混淆", headers: withAuth([contentTypeJSON, cl(badSessionBody.count)]), body: badSessionBody)
        add("tool_input 类型混淆", headers: withAuth([contentTypeJSON, cl(badInputBody.count)]), body: badInputBody)
        add("hook_event_name 类型混淆", headers: withAuth([contentTypeJSON, cl(badEventBody.count)]), body: badEventBody)
        add("tool_name 类型混淆", headers: withAuth([contentTypeJSON, cl(badToolBody.count)]), body: badToolBody)
        add("tool_use_id 类型混淆", headers: withAuth([contentTypeJSON, cl(badToolUseIDBody.count)]), body: badToolUseIDBody)
        add("空 tool_use_id", headers: withAuth([contentTypeJSON, cl(emptyToolUseIDBody.count)]), body: emptyToolUseIDBody)
        add("tool_use_id 含 NUL", headers: withAuth([contentTypeJSON, cl(nulToolUseIDBody.count)]), body: nulToolUseIDBody)
        add("permission_mode 类型混淆", headers: withAuth([contentTypeJSON, cl(badModeBody.count)]), body: badModeBody)
        add("错误事件名", headers: withAuth([contentTypeJSON, cl(wrongEventBody.count)]), body: wrongEventBody)
        add("cwd 非 workspace", headers: withAuth([contentTypeJSON, cl(otherWorkspaceBody.count)]), body: otherWorkspaceBody)
        add("cwd 不存在", headers: withAuth([contentTypeJSON, cl(nullCwdBody.count)]), body: try makeHookBody(cwd: "/definitely/not/here-xyz"))
        add("cwd null", headers: withAuth([contentTypeJSON, cl(nullCwdBody.count)]), body: nullCwdBody)
        add("非受管工具", headers: withAuth([contentTypeJSON, cl(wrongToolBody.count)]), body: wrongToolBody)
        add("缺失 tool_input", headers: withAuth([contentTypeJSON, cl(missingInputBody.count)]), body: missingInputBody)
        add("空 session_id", headers: withAuth([contentTypeJSON, cl(emptySessionBody.count)]), body: emptySessionBody)
        add("空 tool_name", headers: withAuth([contentTypeJSON, cl(emptyToolBody.count)]), body: emptyToolBody)
        add("tool_name 含 NUL", headers: withAuth([contentTypeJSON, cl(nulToolBody.count)]), body: nulToolBody)
        add("JSON 根为数组", headers: withAuth([contentTypeJSON, cl(arrayRootBody.count)]), body: arrayRootBody)
        add("非法 UTF-8 body", headers: withAuth([contentTypeJSON, cl(invalidUTF8Body.count)]), body: invalidUTF8Body)
        add("病态深层嵌套 JSON", headers: withAuth([contentTypeJSON, cl(deepNestingBody.count)]), body: deepNestingBody)

        for testCase in cases {
            let (status, responseBody) = try rawHTTP(endpoint: ctx.endpoint, method: testCase.method, path: testCase.path, version: testCase.version, headers: testCase.headers, body: testCase.body, extra: testCase.extra)
            XCTAssertEqual(status, 200, "「\(testCase.name)」必须返回 200（绝不靠非 2xx 拒绝）")
            let decision = try denyDecision(from: responseBody)
            XCTAssertEqual(decision.behavior, "deny", "「\(testCase.name)」必须是显式 deny")
        }
        XCTAssertTrue(ctx.bridge.pendingRequests.isEmpty, "全部错误请求都不得产生 pending")
    }

    // MARK: - 5) 未知顶层字段与可选协议字段被接受

    func testUnknownTopLevelFieldsAndOptionalProtocolFieldsAccepted() async throws {
        let ctx = try makeContext()
        defer { cleanup(ctx) }
        let body = try makeHookBody(
            cwd: ctx.workspace.path,
            permissionSuggestions: [["type": "addRules", "rules": []]],
            extraFields: ["some_future_field": 123, "another": ["nested": [1, 2, 3]]]
        )
        async let result: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: body))
        try await waitForPending(ctx.bridge, count: 1)
        let pending = try XCTUnwrap(ctx.bridge.pendingRequests.first)
        XCTAssertEqual(pending.toolName, "Bash")
        XCTAssertNil(pending.toolUseID)
        XCTAssertTrue(ctx.bridge.respond(id: pending.id, decision: .deny(message: "ok"), expectedTrustBinding: "trust-1"))
        let (data, _) = try await result
        let decision = try denyDecision(from: data)
        XCTAssertEqual(decision.behavior, "deny")
        XCTAssertEqual(decision.message, "ok")
    }

    // MARK: - 6) binding 等待期间变化 -> allow 尝试仍 deny

    func testBindingChangeDuringWaitForcesDenyForAllowAttempt() async throws {
        let ctx = try makeContext(binding: "binding-A")
        defer { cleanup(ctx) }
        let body = try makeHookBody(cwd: ctx.workspace.path)
        async let result: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: body))
        try await waitForPending(ctx.bridge, count: 1)
        let pending = try XCTUnwrap(ctx.bridge.pendingRequests.first)
        XCTAssertEqual(pending.trustBinding, "binding-A")
        ctx.binding.set("binding-B")
        XCTAssertTrue(ctx.bridge.respond(id: pending.id, decision: .allow, expectedTrustBinding: "binding-A"))
        let (data, _) = try await result
        let decision = try denyDecision(from: data)
        XCTAssertEqual(decision.behavior, "deny", "binding 变化后 allow 必须降级为 deny")
        XCTAssertTrue(decision.message?.contains("binding") == true)
        try await waitForPending(ctx.bridge, count: 0)
    }

    // MARK: - 7) deadline 到期自动 deny 并释放

    func testExpiryAutoDeniesAndReleasesPending() async throws {
        let ctx = try makeContext(deadline: 1.2)
        defer { cleanup(ctx) }
        let body = try makeHookBody(cwd: ctx.workspace.path)
        async let result: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: body))
        try await waitForPending(ctx.bridge, count: 1)
        let pending = try XCTUnwrap(ctx.bridge.pendingRequests.first)
        let (data, _) = try await result
        let decision = try denyDecision(from: data)
        XCTAssertEqual(decision.behavior, "deny")
        XCTAssertTrue(decision.message?.contains("timed out") == true)
        try await waitForPending(ctx.bridge, count: 0)
        XCTAssertFalse(ctx.bridge.respond(id: pending.id, decision: .allow, expectedTrustBinding: "trust-1"), "过期后响应必须无作用")
    }

    // MARK: - 8) invalidatePending -> 全部 deny

    func testInvalidatePendingDeniesAllAndClears() async throws {
        let ctx = try makeContext()
        defer { cleanup(ctx) }
        var tasks: [Task<(Data, URLResponse), Error>] = []
        for _ in 0 ..< 3 {
            let body = try makeHookBody(cwd: ctx.workspace.path)
            tasks.append(Task { try await URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: body)) })
        }
        try await waitForPending(ctx.bridge, count: 3)
        let ids = ctx.bridge.pendingRequests.map(\.id)
        let denied = ctx.bridge.invalidatePending(reason: "session switched")
        XCTAssertEqual(denied, 3)
        try await waitForPending(ctx.bridge, count: 0)
        for task in tasks {
            let (data, _) = try await task.value
            let decision = try denyDecision(from: data)
            XCTAssertEqual(decision.behavior, "deny")
            XCTAssertEqual(decision.message, "session switched")
        }
        XCTAssertFalse(ctx.bridge.respond(id: try XCTUnwrap(ids.first), decision: .allow, expectedTrustBinding: "trust-1"))
    }

    // MARK: - 9) shutdown -> pending 全 deny、幂等

    func testShutdownDeniesAllPendingAndIsIdempotent() async throws {
        let ctx = try makeContext()
        let body = try makeHookBody(cwd: ctx.workspace.path)
        async let result: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: body))
        try await waitForPending(ctx.bridge, count: 1)
        let pending = try XCTUnwrap(ctx.bridge.pendingRequests.first)
        ctx.bridge.shutdown()
        let (data, _) = try await result
        let decision = try denyDecision(from: data)
        XCTAssertEqual(decision.behavior, "deny")
        XCTAssertTrue(decision.message?.contains("shutting down") == true)
        try await waitForPending(ctx.bridge, count: 0)
        XCTAssertFalse(ctx.bridge.respond(id: pending.id, decision: .allow, expectedTrustBinding: "trust-1"))
        ctx.bridge.shutdown()
        XCTAssertFalse(ctx.bridge.isRunning)
        XCTAssertNil(ctx.bridge.currentEndpoint(), "shutdown 后 endpoint/token 必须失效")
        try? FileManager.default.removeItem(at: ctx.workspace.deletingLastPathComponent())
    }

    // MARK: - 10) 第 9 个并发请求立即 deny，前 8 个可逐一 deny

    func testNinthConcurrentRequestDeniedImmediatelyWhileFirstEightWait() async throws {
        let ctx = try makeContext(deadline: 30, maxPending: 8)
        defer { cleanup(ctx) }
        let body = try makeHookBody(cwd: ctx.workspace.path)
        var tasks: [Task<(Int, Data), Error>] = []
        for _ in 0 ..< 8 {
            tasks.append(Task { try await rawHTTPAsync(endpoint: ctx.endpoint, headers: validHeaders(ctx, bodyLength: body.count), body: body) })
        }
        try await waitForPending(ctx.bridge, count: 8)
        let ninth = try await rawHTTPAsync(endpoint: ctx.endpoint, headers: validHeaders(ctx, bodyLength: body.count), body: body)
        XCTAssertEqual(ninth.status, 200)
        let ninthDecision = try denyDecision(from: ninth.body)
        XCTAssertEqual(ninthDecision.behavior, "deny")
        XCTAssertTrue(ninthDecision.message?.contains("too many pending") == true, "第 9 个必须立即 deny")
        try await waitForPending(ctx.bridge, count: 8)
        let ids = ctx.bridge.pendingRequests.map(\.id)
        for id in ids {
            XCTAssertTrue(ctx.bridge.respond(id: id, decision: .deny(message: "user denied"), expectedTrustBinding: "trust-1"))
        }
        for task in tasks {
            let (status, responseBody) = try await task.value
            XCTAssertEqual(status, 200)
            let decision = try denyDecision(from: responseBody)
            XCTAssertEqual(decision.behavior, "deny")
            XCTAssertEqual(decision.message, "user denied")
        }
        try await waitForPending(ctx.bridge, count: 0)
    }

    // MARK: - 11) 仅绑定 127.0.0.1；shutdown 后不可再连

    func testListenerBindsLoopbackOnlyAndIsUnreachableAfterShutdown() async throws {
        let ctx = try makeContext()
        XCTAssertEqual(ctx.endpoint.host, "127.0.0.1")
        XCTAssertEqual(ctx.endpoint.url.host, "127.0.0.1")
        XCTAssertTrue(canConnect(host: "127.0.0.1", port: ctx.endpoint.port), "loopback 必须可连")
        for lanIP in nonLoopbackIPv4Addresses() {
            XCTAssertFalse(canConnect(host: lanIP, port: ctx.endpoint.port), "listener 不得暴露在非 loopback 地址 \(lanIP)")
        }
        let probe = try rawHTTP(endpoint: ctx.endpoint)
        XCTAssertEqual(probe.status, 200)
        let probeDecision = try denyDecision(from: probe.body)
        XCTAssertEqual(probeDecision.behavior, "deny")
        ctx.bridge.shutdown()
        XCTAssertFalse(canConnect(host: "127.0.0.1", port: ctx.endpoint.port), "shutdown 后必须拒绝连接")
        try? FileManager.default.removeItem(at: ctx.workspace.deletingLastPathComponent())
    }

    // MARK: - 12) token / 完整 tool input 不出现在 description/error

    func testTokenAndFullToolInputNeverAppearInDescriptionOrErrors() async throws {
        let ctx = try makeContext()
        defer { cleanup(ctx) }
        let marker = "INPUT-LEAK-MARKER-9f3c"
        let input: [String: Any] = ["query": marker]
        let body = try makeHookBody(cwd: ctx.workspace.path, toolInput: input)
        async let result: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: body))
        try await waitForPending(ctx.bridge, count: 1)
        let pending = try XCTUnwrap(ctx.bridge.pendingRequests.first)
        let token = ctx.endpoint.token

        let bridgeDescription = String(describing: ctx.bridge) + " " + String(reflecting: ctx.bridge)
        XCTAssertFalse(bridgeDescription.contains(token), "bridge description 不得泄漏 token")
        XCTAssertFalse(bridgeDescription.contains(marker), "bridge description 不得泄漏 input")
        let endpointDescription = String(describing: ctx.endpoint) + " " + String(reflecting: ctx.endpoint)
        XCTAssertFalse(endpointDescription.contains(token), "endpoint description 不得泄漏 token")
        let pendingDescription = String(describing: pending) + " " + String(reflecting: pending)
        XCTAssertFalse(pendingDescription.contains(token))
        XCTAssertFalse(pendingDescription.contains(marker), "pending description 不得包含完整 tool input")
        let canonicalData = try JSONSerialization.data(withJSONObject: input, options: [.sortedKeys, .withoutEscapingSlashes])
        let canonicalJSON = String(decoding: canonicalData, as: UTF8.self)
        XCTAssertFalse(pendingDescription.contains(canonicalJSON), "pending description 不得包含完整 canonical tool input")
        XCTAssertEqual(pending.toolInputCanonicalJSON, canonicalJSON, "完整 canonical 输入仅通过属性读取")

        let wiringFragment = ctx.endpoint.settingsHookFragment
        XCTAssertTrue(wiringFragment.contains("http://127.0.0.1:\(ctx.endpoint.port)"))
        XCTAssertTrue(wiringFragment.contains("Bearer \(token)"), "settings fragment 供 wiring 消费，必须带精确 bearer")
        XCTAssertTrue(ctx.endpoint.settingsDocumentFragment.contains(wiringFragment))
        let document = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(ctx.endpoint.settingsDocumentFragment.utf8)) as? [String: Any]
        )
        let hookRoot = try XCTUnwrap(document["hooks"] as? [String: Any])
        let groups = try XCTUnwrap(hookRoot["PreToolUse"] as? [[String: Any]])
        XCTAssertEqual(groups.count, 1)
        XCTAssertEqual(groups[0]["matcher"] as? String, "*")
        let httpHooks = try XCTUnwrap(groups[0]["hooks"] as? [[String: Any]])
        XCTAssertEqual(httpHooks[0]["type"] as? String, "http")
        let headers = try XCTUnwrap(httpHooks[0]["headers"] as? [String: String])
        XCTAssertEqual(headers["Authorization"], "Bearer \(token)")

        XCTAssertTrue(ctx.bridge.respond(id: pending.id, decision: .deny(message: "Denied by user"), expectedTrustBinding: "trust-1"))
        _ = try await result

        let wrongCwdBody = try makeHookBody(cwd: "/wrong/path", toolInput: input)
        let bad = try rawHTTP(endpoint: ctx.endpoint, headers: validHeaders(ctx, bodyLength: wrongCwdBody.count), body: wrongCwdBody)
        XCTAssertEqual(bad.status, 200)
        let badDecision = try denyDecision(from: bad.body)
        XCTAssertFalse(badDecision.message?.contains(marker) == true, "错误响应不得包含完整 tool input")
        XCTAssertFalse(badDecision.message?.contains(token) == true, "错误响应不得包含 token")
    }

    // MARK: - 13) 空闲连接（无请求字节）在 deadline 后收到 200 deny

    func testIdleConnectionWithNoRequestTimesOutWithDeny() async throws {
        let ctx = try makeContext(deadline: 1.2)
        defer { cleanup(ctx) }
        let data = try readOnly(port: ctx.endpoint.port, timeout: 8)
        guard let separator = data.range(of: Data("\r\n\r\n".utf8)) else { throw TestError.badResponse }
        let decision = try denyDecision(from: Data(data[separator.upperBound...]))
        XCTAssertEqual(decision.behavior, "deny")
        XCTAssertTrue(decision.message?.contains("timed out") == true)
        XCTAssertTrue(ctx.bridge.pendingRequests.isEmpty)
    }

    // MARK: - 14) 合法 tool_use_id 被接受

    func testValidToolUseIDAccepted() async throws {
        let ctx = try makeContext()
        defer { cleanup(ctx) }
        let body = try makeHookBody(cwd: ctx.workspace.path, extraFields: ["tool_use_id": "toolu_01ABC"])
        async let result: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: ctx.endpoint, body: body))
        try await waitForPending(ctx.bridge, count: 1)
        let pending = try XCTUnwrap(ctx.bridge.pendingRequests.first)
        XCTAssertEqual(pending.toolName, "Bash")
        XCTAssertEqual(pending.toolUseID, "toolu_01ABC", "合法 tool_use_id 必须进入内存绑定模型")
        XCTAssertTrue(ctx.bridge.respond(id: pending.id, decision: .deny(message: "ok"), expectedTrustBinding: "trust-1"))
        let (data, _) = try await result
        let decision = try denyDecision(from: data)
        XCTAssertEqual(decision.behavior, "deny")
        XCTAssertEqual(decision.message, "ok")
        try await waitForPending(ctx.bridge, count: 0)
    }

    // MARK: - 15) header 总量硬上限 -> 200 deny，不产生 pending

    func testOversizedHeadersReturn200Deny() async throws {
        let ctx = try makeContext(maxHeaderBytes: 512)
        defer { cleanup(ctx) }
        let body = try makeHookBody(cwd: ctx.workspace.path)
        let padding = String(repeating: "x", count: 2000)
        let (status, responseBody) = try rawHTTP(
            endpoint: ctx.endpoint,
            headers: validHeaders(ctx, bodyLength: body.count) + [("X-Padding", padding)],
            body: body
        )
        XCTAssertEqual(status, 200, "超大 header 必须返回 200（绝不靠非 2xx 拒绝）")
        let decision = try denyDecision(from: responseBody)
        XCTAssertEqual(decision.behavior, "deny")
        XCTAssertTrue(ctx.bridge.pendingRequests.isEmpty)
    }

    // MARK: - 16) internal 测试缝：确定 token/时钟；生产默认安全

    func testInternalSeamsAllowDeterministicTokenAndClock() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("montage-seam-\(UUID().uuidString)")
        let workspace = root.appendingPathComponent("workspace")
        try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let box = BindingBox("trust-1")
        let fixedToken = String(repeating: "ab", count: 32)
        // 必须选未来时间点：NSCondition.wait(until:) 按真实时钟计时，
        // 过去的注入时间会让等待立即返回形成忙等。
        let fixedNow = Date(timeIntervalSince1970: 2_000_000_000)
        let bridge = ClaudePermissionBridge(configuration: .init(
            workspaceRoot: workspace.path,
            governedToolNames: ["Bash"],
            trustBindingProvider: { box.current },
            connectionDeadline: 30,
            maxPending: 2,
            maxHeaderBytes: 64 * 1024,
            maxPreviewCharacters: 512,
            maxConnections: 4
        ))
        bridge.tokenGenerator = { fixedToken }
        bridge.now = { fixedNow }
        let endpoint = try bridge.start()
        XCTAssertEqual(endpoint.token, fixedToken, "token 缝必须决定 endpoint token")
        let body = try makeHookBody(cwd: workspace.path)
        async let result: (Data, URLResponse) = URLSession.shared.data(for: makeRequest(endpoint: endpoint, body: body))
        try await waitForPending(bridge, count: 1)
        let pending = try XCTUnwrap(bridge.pendingRequests.first)
        XCTAssertEqual(pending.receivedAt, fixedNow, "时钟缝必须决定 receivedAt")
        XCTAssertEqual(pending.deadline, fixedNow.addingTimeInterval(30), "deadline 必须基于注入时钟")
        XCTAssertTrue(bridge.respond(id: pending.id, decision: .deny(message: "ok"), expectedTrustBinding: "trust-1"))
        _ = try await result
        bridge.shutdown()

        let secureBridge = ClaudePermissionBridge(configuration: .init(
            workspaceRoot: workspace.path,
            governedToolNames: ["Bash"],
            trustBindingProvider: { box.current }
        ))
        let secureEndpoint = try secureBridge.start()
        defer { secureBridge.shutdown() }
        XCTAssertEqual(secureEndpoint.token.count, 64, "生产默认 token 必须是 64 hex 字符（256 位熵）")
        XCTAssertTrue(secureEndpoint.token.allSatisfy(\.isHexDigit), "生产默认 token 必须是 hex")
        XCTAssertFalse(secureEndpoint.token.allSatisfy { $0 == "0" }, "生产默认 token 不得为全零")
    }
}
