import Combine
import Darwin
import Foundation

/// D13b 内核：Claude Code PreToolUse HTTP hook 的 loopback bridge。
///
/// 事实协议（Claude Code 2.1.207 / 官方 hooks）：
/// - POST body 含 session_id/cwd/permission_mode/hook_event_name/tool_name/
///   tool_input/tool_use_id；
/// - App 使用普通 `claude -p` streaming-input 子进程，PermissionRequest 不会在
///   该模式触发；PreToolUse 会在权限判断之前稳定触发，并能返回 allow/deny；
/// - 任何已接收的错误请求都必须返回 2xx + 显式 deny JSON（HTTP 非 2xx 是
///   non-blocking，绝不能靠 4xx/5xx 做安全拒绝）；
/// - allow/deny JSON 为 hookSpecificOutput 精确结构。
///
/// 安全边界：
/// - 仅监听 IPv4 loopback 127.0.0.1 随机端口；随机高熵 bearer token 仅内存，
///   description/error 绝不泄漏；
/// - 严格最小 HTTP/1.1 POST parser：唯一固定路径、Content-Length 必须存在/
///   整数/有界，拒绝 chunked、重复关键 header、非 POST、非 application/json、
///   过大/截断/额外 pipelined bytes；全部 fail-closed deny；
/// - Authorization 恒定时间比较精确 Bearer token；
/// - cwd realpath 必须等于注入的 canonical workspace；toolName 必须在
///   governedToolNames 精确闭集内；tool_use_id（若出现）必须为合法有界字符串；
/// - pending request 在内存保留完整规范化 tool_input（供策略读取），
///   preview/description 只暴露有界截断，绝不泄漏全文；
/// - 最多 8 个 pending，超出立即 deny；每个连接有总 deadline，超时自动 deny；
/// - 默认、解析错误、超时、shutdown 全部 deny；从不自动 allow。
public final class ClaudePermissionBridge: ObservableObject {

    /// 注入的 hook 固定路径（settings 中 url 的 path 部分）。
    public static let defaultHookPath = "/permission-request"

    // MARK: - 配置

    public struct Configuration {
        /// canonical workspace root（启动时会再次 realpath 校验）。
        public var workspaceRoot: String
        /// 受管工具名精确闭集；闭集之外的 toolName 一律 deny。
        public var governedToolNames: Set<String>
        /// 请求到达时/响应时读取的当前 trust binding；不得重入本 bridge。
        public var trustBindingProvider: () -> String
        public var hookPath: String
        /// 每个连接的总 deadline（测试可注入较短；生产默认 9 分钟）。
        public var connectionDeadline: TimeInterval
        /// body 上限（Content-Length 必须 ≤ 该值）。
        public var maxBodyBytes: Int
        /// 同时最多 pending 数，超出立即 deny。
        public var maxPending: Int
        /// header 块总字节上限（含请求行与全部 header 行）。
        public var maxHeaderBytes: Int
        /// 展示用 input preview 的字符上限。
        public var maxPreviewCharacters: Int
        /// 并发连接上限（超过立即 200 deny 并关闭）。
        public var maxConnections: Int

        public init(
            workspaceRoot: String,
            governedToolNames: Set<String>,
            trustBindingProvider: @escaping () -> String,
            hookPath: String = ClaudePermissionBridge.defaultHookPath,
            connectionDeadline: TimeInterval = 9 * 60,
            maxBodyBytes: Int = 256 * 1024,
            maxPending: Int = 8,
            maxHeaderBytes: Int = 64 * 1024,
            maxPreviewCharacters: Int = 512,
            maxConnections: Int = 32
        ) {
            self.workspaceRoot = workspaceRoot
            self.governedToolNames = governedToolNames
            self.trustBindingProvider = trustBindingProvider
            self.hookPath = hookPath
            self.connectionDeadline = connectionDeadline
            self.maxBodyBytes = maxBodyBytes
            self.maxPending = maxPending
            self.maxHeaderBytes = maxHeaderBytes
            self.maxPreviewCharacters = maxPreviewCharacters
            self.maxConnections = maxConnections
        }
    }

    /// 启动成功后的端点信息；token 仅供 wiring 消费（description 已脱敏）。
    public struct EndpointConfig: Sendable {
        public let host: String
        public let port: UInt16
        public let url: URL
        public let hookPath: String
        public let token: String

        /// 可直接写入 settings 的 hooks.PreToolUse 数组。Claude 的
        /// Hook 结构是 matcher + hooks；Bearer 通过 HTTP hook headers 发送。
        public var settingsHookFragment: String {
            Self.encode(permissionHookGroup)
        }

        /// 完整 settings 文档 fragment：
        /// {"hooks":{"PreToolUse":[<settingsHookFragment>]}}。
        public var settingsDocumentFragment: String {
            Self.encode(SettingsDocument(hooks: ["PreToolUse": [permissionHookGroup]]))
        }

        private var permissionHookGroup: PermissionHookGroup {
            PermissionHookGroup(
                matcher: "*",
                hooks: [HTTPHookEntry(
                    type: "http",
                    url: url.absoluteString,
                    timeout: 540,
                    headers: ["Authorization": "Bearer \(token)"]
                )]
            )
        }

        private static func encode<T: Encodable>(_ value: T) -> String {
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
            guard let data = try? encoder.encode(value) else { return "{}" }
            return String(decoding: data, as: UTF8.self)
        }
    }

    /// 展示给 UI 的 pending 请求模型：只暴露显示所需字段，绝不暴露 bearer。
    /// `toolInput`/`toolInputCanonicalJSON` 为完整规范化输入（供 D14 策略读取），
    /// preview 与 description 均不得泄漏全文。
    public struct PermissionPendingRequest: Identifiable, Equatable {
        public let id: UUID
        public let toolName: String
        /// Claude tool_use id。Phase18A 用它把 PreToolUse 的精确输入与随后
        /// 到达的 tool_result 绑定；普通工具可为 nil。
        public let toolUseID: String?
        /// 完整规范化 tool input（结构值，可无损互解；数字统一 Double，先按 Int 解码）。
        public let toolInput: JSONValue
        /// `toolInput` 的 canonical compact JSON 字节表示（无损、有界）。
        public let toolInputCanonicalJSON: String
        /// bounded canonical compact input preview（≤ maxPreviewCharacters）。
        public let inputPreview: String
        public let sessionID: String
        public let receivedAt: Date
        public let deadline: Date
        /// 请求到达时由调用方 provider 捕获的 trust binding。
        public let trustBinding: String
    }

    /// 通用 JSON 值（Decodable + Equatable）。结构镜像 MontageAgent 既有
    /// `JSONValue`（BridgeModels.swift）的用例集与解码顺序；此处嵌套定义，
    /// 与文件级同名类型不冲突，保证暂停区可独立编译。
    public enum JSONValue: Decodable, Equatable {
        case object([String: JSONValue])
        case array([JSONValue])
        case string(String)
        case number(Double)
        case bool(Bool)
        case null

        public init(from decoder: Decoder) throws {
            let container = try decoder.singleValueContainer()
            if container.decodeNil() { self = .null; return }
            if let value = try? container.decode(Bool.self) { self = .bool(value); return }
            if let value = try? container.decode(Int.self) { self = .number(Double(value)); return }
            if let value = try? container.decode(Double.self) { self = .number(value); return }
            if let value = try? container.decode(String.self) { self = .string(value); return }
            if let value = try? container.decode([String: JSONValue].self) { self = .object(value); return }
            self = .array(try container.decode([JSONValue].self))
        }
    }

    /// 用户决策：allow 必须通过 trust binding 双重校验；deny 始终安全。
    public enum PermissionDecision: Equatable {
        case allow
        case deny(message: String)
    }

    public enum StartError: Error, Equatable, LocalizedError {
        case invalidHookPath
        case invalidWorkspaceRoot
        case invalidConfiguration
        case listenerCreationFailed(message: String)

        public var errorDescription: String? {
            switch self {
            case .invalidHookPath:
                return "permission bridge: invalid hook path"
            case .invalidWorkspaceRoot:
                return "permission bridge: workspace root does not exist"
            case .invalidConfiguration:
                return "permission bridge: invalid configuration"
            case .listenerCreationFailed(let message):
                return "permission bridge: \(message)"
            }
        }
    }

    // MARK: - 可观察状态

    /// pending 列表（按到达时间排序）；SwiftUI 可直接观察。
    @Published public private(set) var pendingRequests: [PermissionPendingRequest] = []

    // MARK: - 内部状态

    private let lock = NSLock()
    private let lifecycle = NSCondition()
    private var entries: [UUID: PendingEntry] = [:]
    private var isShutdown = false
    private var listenFD: Int32 = -1
    private var token = ""
    private var endpoint: EndpointConfig?
    private var canonicalWorkspaceRoot = ""
    private var activeHandlers = 0

    public let configuration: Configuration

    /// 测试注入缝（internal only）：生产默认使用真实时钟与高熵随机 token。
    internal var now: () -> Date = { Date() }
    internal var tokenGenerator: () -> String = { ClaudePermissionBridge.makeToken() }

    // MARK: - 常量

    private static let readChunkSize = 4096
    private static let pollSliceMilliseconds: Int32 = 100
    private static let maxJSONDepth = 512

    private static let invalidRequestMessage = "permission request rejected: invalid or malformed request"
    private static let timeoutMessage = "permission request denied: timed out"
    private static let shutdownMessage = "permission request denied: bridge is shutting down"
    private static let tooManyPendingMessage = "permission request denied: too many pending requests"
    private static let tooManyConnectionsMessage = "permission request denied: too many connections"
    private static let bindingChangedMessage = "permission request denied: trust binding changed"

    // MARK: - 初始化 / 生命周期

    public init(configuration: Configuration) {
        self.configuration = configuration
    }

    deinit {
        lock.lock()
        isShutdown = true
        let fd = listenFD
        listenFD = -1
        token = ""
        endpoint = nil
        for entry in entries.values {
            entry.condition.lock()
            entry.decided = true
            entry.decision = .deny(message: Self.shutdownMessage)
            entry.condition.broadcast()
            entry.condition.unlock()
        }
        entries.removeAll()
        lock.unlock()
        if fd >= 0 { close(fd) }
    }

    /// 启动 loopback listener（幂等：已运行则返回当前端点；shutdown 后可重新
    /// 启动并生成全新随机 token）。
    @discardableResult
    public func start() throws -> EndpointConfig {
        lock.lock()
        defer { lock.unlock() }
        if let existing = endpoint, !isShutdown { return existing }
        let hookPath = configuration.hookPath
        guard hookPath.hasPrefix("/"),
              !hookPath.contains(" "), !hookPath.contains("?"), !hookPath.contains("#"),
              !hookPath.contains("\r"), !hookPath.contains("\n"), !hookPath.contains("\0"),
              hookPath.count <= 256 else { throw StartError.invalidHookPath }
        guard configuration.connectionDeadline > 0,
              configuration.maxBodyBytes > 0,
              configuration.maxPending >= 1,
              configuration.maxHeaderBytes > 0,
              configuration.maxPreviewCharacters >= 1,
              configuration.maxConnections >= 1 else { throw StartError.invalidConfiguration }
        let canonical = Self.realpath(configuration.workspaceRoot) ?? configuration.workspaceRoot
        guard FileManager.default.fileExists(atPath: canonical) else { throw StartError.invalidWorkspaceRoot }
        let (fd, port) = try makeListener()
        let newToken = tokenGenerator()
        guard let url = URL(string: "http://127.0.0.1:\(port)\(hookPath)") else {
            close(fd)
            throw StartError.invalidHookPath
        }
        isShutdown = false
        listenFD = fd
        token = newToken
        canonicalWorkspaceRoot = canonical
        let newEndpoint = EndpointConfig(host: "127.0.0.1", port: port, url: url, hookPath: hookPath, token: newToken)
        endpoint = newEndpoint
        let listenerThread = Thread { [self] in self.runAcceptLoop(fd: fd) }
        listenerThread.name = "ClaudePermissionBridge.listener"
        listenerThread.start()
        return newEndpoint
    }

    public var isRunning: Bool {
        lock.lock()
        defer { lock.unlock() }
        return !isShutdown && endpoint != nil
    }

    /// 当前端点；shutdown 后为 nil（token 已失效）。
    public func currentEndpoint() -> EndpointConfig? {
        lock.lock()
        defer { lock.unlock() }
        return endpoint
    }

    /// 用户决策。allow 仅在 expectedTrustBinding 同时匹配到达时捕获的 binding
    /// 与响应时重新读取的 current binding 时生效，否则降级为 deny。一次性：
    /// 未知 ID / 已响应 / 迟到响应一律返回 false 且无作用。
    @discardableResult
    public func respond(id: UUID, decision: PermissionDecision, expectedTrustBinding: String) -> Bool {
        let currentBinding = (decision == .allow) ? configuration.trustBindingProvider() : nil
        lock.lock()
        guard let entry = entries[id], !entry.decided else {
            lock.unlock()
            return false
        }
        var finalDecision = decision
        if case .allow = decision {
            if currentBinding != expectedTrustBinding || entry.model.trustBinding != expectedTrustBinding {
                finalDecision = .deny(message: Self.bindingChangedMessage)
            }
        }
        entry.condition.lock()
        entry.decided = true
        entry.decision = finalDecision
        entry.condition.broadcast()
        entry.condition.unlock()
        entries.removeValue(forKey: id)
        lock.unlock()
        publishPending()
        return true
    }

    /// binding 变化等场景：给全部 pending 返回 deny（reason 进入 deny JSON），
    /// 返回被拒绝的 pending 数量。
    @discardableResult
    public func invalidatePending(reason: String) -> Int {
        lock.lock()
        let batch = Array(entries.values)
        for entry in batch {
            entry.condition.lock()
            entry.decided = true
            entry.decision = .deny(message: reason)
            entry.condition.broadcast()
            entry.condition.unlock()
        }
        entries.removeAll()
        lock.unlock()
        publishPending()
        return batch.count
    }

    /// 幂等 shutdown：全部 pending deny、停止 listener、token 失效。
    public func shutdown() {
        lock.lock()
        guard !isShutdown else {
            lock.unlock()
            return
        }
        isShutdown = true
        let fd = listenFD
        listenFD = -1
        token = ""
        endpoint = nil
        let batch = Array(entries.values)
        for entry in batch {
            entry.condition.lock()
            entry.decided = true
            entry.decision = .deny(message: Self.shutdownMessage)
            entry.condition.broadcast()
            entry.condition.unlock()
        }
        entries.removeAll()
        lock.unlock()
        publishPending()
        if fd >= 0 { close(fd) }
        // 有界等待 handler 线程排空（≤2s），保证无悬挂连接。
        lifecycle.lock()
        let drainDeadline = Date().addingTimeInterval(2)
        while activeHandlers > 0 && Date() < drainDeadline {
            lifecycle.wait(until: drainDeadline)
        }
        lifecycle.unlock()
    }

    // MARK: - 监听 / 连接处理

    private func makeListener() throws -> (fd: Int32, port: UInt16) {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else {
            throw StartError.listenerCreationFailed(message: "socket failed: \(String(cString: strerror(errno)))")
        }
        var reuse: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &reuse, socklen_t(MemoryLayout<Int32>.size))
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = 0
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        let bindResult = withUnsafePointer(to: &addr) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bindResult == 0 else {
            let message = String(cString: strerror(errno))
            close(fd)
            throw StartError.listenerCreationFailed(message: "bind 127.0.0.1 failed: \(message)")
        }
        guard listen(fd, 64) == 0 else {
            let message = String(cString: strerror(errno))
            close(fd)
            throw StartError.listenerCreationFailed(message: "listen failed: \(message)")
        }
        var got = sockaddr_in()
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        let nameResult = withUnsafeMutablePointer(to: &got) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                getsockname(fd, $0, &length)
            }
        }
        guard nameResult == 0 else {
            let message = String(cString: strerror(errno))
            close(fd)
            throw StartError.listenerCreationFailed(message: "getsockname failed: \(message)")
        }
        return (fd, got.sin_port.bigEndian)
    }

    private func runAcceptLoop(fd: Int32) {
        while true {
            lock.lock()
            let down = isShutdown
            lock.unlock()
            if down { break }
            var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: Int16(0))
            let result = poll(&pfd, 1, Self.pollSliceMilliseconds)
            if result < 0 {
                if errno == EINTR { continue }
                break
            }
            if result == 0 { continue }
            if pfd.revents & Int16(POLLNVAL) != 0 { break }
            if pfd.revents & Int16(POLLIN) == 0 { continue }
            lock.lock()
            let shuttingDown = isShutdown
            lock.unlock()
            if shuttingDown { break }
            let clientFD = accept(fd, nil, nil)
            if clientFD < 0 {
                if errno == EINTR { continue }
                lock.lock()
                let downAfterError = isShutdown
                lock.unlock()
                if downAfterError { break }
                usleep(20_000)
                continue
            }
            var noSigPipe: Int32 = 1
            setsockopt(clientFD, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
            lock.lock()
            if activeHandlers >= configuration.maxConnections {
                lock.unlock()
                Self.writeResponse(fd: clientFD, body: Self.denyResponse(message: Self.tooManyConnectionsMessage))
                close(clientFD)
                continue
            }
            activeHandlers += 1
            lock.unlock()
            Thread.detachNewThread { [self] in
                self.handleConnection(fd: clientFD)
                self.lock.lock()
                self.activeHandlers -= 1
                self.lifecycle.signal()
                self.lock.unlock()
            }
        }
        lock.lock()
        if listenFD == fd { listenFD = -1 }
        let down = isShutdown
        lock.unlock()
        if !down { close(fd) }
    }

    private func handleConnection(fd: Int32) {
        defer { close(fd) }
        let deadline = now().addingTimeInterval(configuration.connectionDeadline)
        guard let hook = parseRequest(fd: fd, deadline: deadline) else {
            let message = now() >= deadline ? Self.timeoutMessage : Self.invalidRequestMessage
            Self.writeResponse(fd: fd, body: Self.denyResponse(message: message))
            return
        }
        lock.lock()
        let workspace = canonicalWorkspaceRoot
        lock.unlock()
        guard Self.isValidCwd(hook.cwd, canonicalWorkspace: workspace),
              configuration.governedToolNames.contains(hook.toolName) else {
            Self.writeResponse(fd: fd, body: Self.denyResponse(message: Self.invalidRequestMessage))
            return
        }
        lock.lock()
        if isShutdown {
            lock.unlock()
            Self.writeResponse(fd: fd, body: Self.denyResponse(message: Self.shutdownMessage))
            return
        }
        if entries.count >= configuration.maxPending {
            lock.unlock()
            Self.writeResponse(fd: fd, body: Self.denyResponse(message: Self.tooManyPendingMessage))
            return
        }
        let binding = configuration.trustBindingProvider()
        let model = PermissionPendingRequest(
            id: UUID(),
            toolName: hook.toolName,
            toolUseID: hook.toolUseID,
            toolInput: hook.toolInput,
            toolInputCanonicalJSON: hook.canonicalInputJSON,
            inputPreview: hook.inputPreview,
            sessionID: hook.sessionID,
            receivedAt: now(),
            deadline: deadline,
            trustBinding: binding
        )
        let entry = PendingEntry(model: model)
        entries[model.id] = entry
        lock.unlock()
        publishPending()

        let decision = waitForDecision(entry, deadline: deadline)
        Self.writeResponse(fd: fd, body: Self.responseBody(decision: decision))
    }

    /// 等待用户决策直到 deadline；超时/关闭未决时兜底 deny 并释放。
    private func waitForDecision(_ entry: PendingEntry, deadline: Date) -> PermissionDecision {
        entry.condition.lock()
        while !entry.decided && now() < deadline {
            entry.condition.wait(until: deadline)
        }
        let alreadyDecided = entry.decided
        let decidedValue = entry.decision
        entry.condition.unlock()
        if alreadyDecided { return decidedValue }

        lock.lock()
        if let live = entries[entry.model.id], live === entry, !live.decided {
            let message = isShutdown ? Self.shutdownMessage : Self.timeoutMessage
            live.condition.lock()
            live.decided = true
            live.decision = .deny(message: message)
            live.condition.broadcast()
            live.condition.unlock()
            entries.removeValue(forKey: entry.model.id)
            lock.unlock()
            publishPending()
            return .deny(message: message)
        }
        entry.condition.lock()
        let finalDecision = entry.decided ? entry.decision : .deny(message: Self.timeoutMessage)
        entry.condition.unlock()
        lock.unlock()
        return finalDecision
    }

    // MARK: - HTTP 解析（严格最小）

    private func parseRequest(fd: Int32, deadline: Date) -> ParsedHook? {
        guard let headerBlock = readHeaderBlock(fd: fd, deadline: deadline) else { return nil }
        guard let (method, target, version) = Self.parseRequestLine(headerBlock.block) else { return nil }
        guard method == "POST", version == "HTTP/1.1", target == configuration.hookPath else { return nil }
        guard let headers = Self.parseHeaders(headerBlock.block) else { return nil }
        guard !headers.hasDuplicateCritical else { return nil }
        guard let contentLength = Self.validatedContentLength(headers) else { return nil }
        guard Self.transferEncodingAbsent(headers) else { return nil }
        guard Self.validatedContentType(headers) else { return nil }
        guard Self.validatedHost(headers) else { return nil }
        guard Self.authenticated(headers, token: token) else { return nil }
        guard contentLength <= configuration.maxBodyBytes else { return nil }
        guard let body = readBody(fd: fd, contentLength: contentLength, surplus: headerBlock.surplus, deadline: deadline) else { return nil }
        guard !hasExtraBytes(fd: fd) else { return nil }
        return decodeHook(body)
    }

    private func readHeaderBlock(fd: Int32, deadline: Date) -> (block: [UInt8], surplus: [UInt8])? {
        var buffer: [UInt8] = []
        while true {
            if let terminator = Self.crlfcrlfRange(buffer) {
                guard terminator.lowerBound <= configuration.maxHeaderBytes else { return nil }
                return (Array(buffer[0 ..< terminator.lowerBound]), Array(buffer[terminator.upperBound...]))
            }
            guard buffer.count <= configuration.maxHeaderBytes, !isShuttingDown(), now() < deadline else { return nil }
            // poll 超时只是分片检查点（shutdown/deadline 在此被检查），
            // 不是请求失败：慢客户端/空闲连接应等待到连接 deadline。
            guard pollReadable(fd: fd, timeout: Self.pollSliceMilliseconds) else { continue }
            var chunk = [UInt8](repeating: 0, count: Self.readChunkSize)
            let received = chunk.withUnsafeMutableBytes { raw in
                recv(fd, raw.baseAddress, Self.readChunkSize, 0)
            }
            guard received > 0 else { return nil }
            buffer.append(contentsOf: chunk[0 ..< received])
        }
    }

    private func readBody(fd: Int32, contentLength: Int, surplus: [UInt8], deadline: Date) -> [UInt8]? {
        var body = surplus
        guard body.count <= contentLength else { return nil }
        while body.count < contentLength {
            guard !isShuttingDown(), now() < deadline else { return nil }
            guard pollReadable(fd: fd, timeout: Self.pollSliceMilliseconds) else { continue }
            let remaining = contentLength - body.count
            let want = min(Self.readChunkSize, remaining)
            var chunk = [UInt8](repeating: 0, count: want)
            let received = chunk.withUnsafeMutableBytes { raw in
                recv(fd, raw.baseAddress, want, 0)
            }
            guard received > 0 else { return nil }
            body.append(contentsOf: chunk[0 ..< received])
        }
        return body
    }

    /// 检查 body 之后是否还有多余字节（pipelined bytes 一律拒绝）。
    private func hasExtraBytes(fd: Int32) -> Bool {
        var byte: UInt8 = 0
        let received = withUnsafeMutableBytes(of: &byte) { raw in
            recv(fd, raw.baseAddress, 1, MSG_PEEK | MSG_DONTWAIT)
        }
        if received > 0 { return true }
        if received < 0 { return errno != EAGAIN && errno != EWOULDBLOCK }
        return false
    }

    private func pollReadable(fd: Int32, timeout: Int32) -> Bool {
        var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: Int16(0))
        let result = poll(&pfd, 1, timeout)
        if result < 0 {
            if errno == EINTR { return pollReadable(fd: fd, timeout: timeout) }
            return false
        }
        return result > 0 && (pfd.revents & Int16(POLLIN)) != 0
    }

    private static func crlfcrlfRange(_ buffer: [UInt8]) -> Range<Int>? {
        guard buffer.count >= 4 else { return nil }
        var index = 0
        while index <= buffer.count - 4 {
            if buffer[index] == 0x0D, buffer[index + 1] == 0x0A,
               buffer[index + 2] == 0x0D, buffer[index + 3] == 0x0A {
                return index ..< (index + 4)
            }
            index += 1
        }
        return nil
    }

    private static func parseRequestLine(_ block: [UInt8]) -> (method: String, target: String, version: String)? {
        guard let lineEnd = block.firstIndex(of: 0x0A), lineEnd > 0, block[lineEnd - 1] == 0x0D else { return nil }
        let lineBytes = block[0 ..< (lineEnd - 1)]
        guard let line = String(bytes: lineBytes, encoding: .utf8) else { return nil }
        let parts = line.split(separator: " ", omittingEmptySubsequences: false)
        guard parts.count == 3 else { return nil }
        return (String(parts[0]), String(parts[1]), String(parts[2]))
    }

    private struct Headers {
        private(set) var names: [String] = []
        private(set) var values: [String] = []
        private(set) var seenCritical = Set<String>()
        var hasDuplicateCritical = false

        mutating func add(name: String, value: String) {
            if Self.criticalHeaders.contains(name) {
                if seenCritical.contains(name) { hasDuplicateCritical = true }
                seenCritical.insert(name)
            }
            names.append(name)
            values.append(value)
        }

        func value(_ name: String) -> String? {
            guard let index = names.firstIndex(of: name) else { return nil }
            return values[index]
        }

        static let criticalHeaders: Set<String> = [
            "content-length", "authorization", "transfer-encoding", "content-type", "host",
        ]
    }

    private static func parseHeaders(_ block: [UInt8]) -> Headers? {
        var lines: [[UInt8]] = []
        var current: [UInt8] = []
        var index = 0
        while index < block.count {
            let byte = block[index]
            if byte == 0x0A {
                guard current.last == 0x0D else { return nil }
                lines.append(Array(current.dropLast()))
                current = []
            } else if byte == 0x0D {
                guard index + 1 < block.count, block[index + 1] == 0x0A else { return nil }
                current.append(byte)
            } else {
                current.append(byte)
            }
            index += 1
        }
        // 块末尾最后一个 header 行的 \r\n 属于 "\r\n\r\n" 终止符的前半段，
        // 不会出现在 block 内：把剩余的 current 作为最后一行 flush。
        if !current.isEmpty {
            lines.append(current)
            current = []
        }
        guard !lines.isEmpty else { return nil }
        var headers = Headers()
        for (lineIndex, line) in lines.enumerated() {
            guard lineIndex > 0 else { continue }
            guard !line.isEmpty else { return nil }
            guard let colon = line.firstIndex(of: 0x3A) else { return nil }
            let nameBytes = line[0 ..< colon]
            guard !nameBytes.isEmpty, nameBytes.allSatisfy({ isTokenByte($0) }) else { return nil }
            let name = String(decoding: nameBytes, as: UTF8.self).lowercased()
            var valueBytes = Array(line[(colon + 1)...])
            while let first = valueBytes.first, first == 0x20 || first == 0x09 { valueBytes.removeFirst() }
            while let last = valueBytes.last, last == 0x20 || last == 0x09 { valueBytes.removeLast() }
            guard valueBytes.allSatisfy({ $0 >= 0x20 && $0 != 0x7F }) else { return nil }
            guard let value = String(bytes: valueBytes, encoding: .utf8) else { return nil }
            headers.add(name: name, value: value)
        }
        return headers
    }

    private static func isTokenByte(_ byte: UInt8) -> Bool {
        switch byte {
        case 0x21, 0x23 ... 0x27, 0x2A, 0x2B, 0x2D, 0x2E,
             0x30 ... 0x39, 0x41 ... 0x5A, 0x5E, 0x5F, 0x60,
             0x61 ... 0x7A, 0x7C, 0x7E:
            return true
        default:
            return false
        }
    }

    private static func validatedContentLength(_ headers: Headers) -> Int? {
        guard let raw = headers.value("content-length") else { return nil }
        guard !raw.isEmpty, raw.allSatisfy({ $0.isASCII && $0.isNumber }) else { return nil }
        return Int(raw)
    }

    private static func transferEncodingAbsent(_ headers: Headers) -> Bool {
        headers.value("transfer-encoding") == nil
    }

    private static func validatedContentType(_ headers: Headers) -> Bool {
        guard let value = headers.value("content-type") else { return false }
        let mediaType = value
            .split(separator: ";", maxSplits: 1, omittingEmptySubsequences: false)
            .first
            .map { $0.trimmingCharacters(in: .whitespaces) } ?? ""
        return mediaType.lowercased() == "application/json"
    }

    private static func validatedHost(_ headers: Headers) -> Bool {
        headers.value("host") != nil
    }

    private static func authenticated(_ headers: Headers, token: String) -> Bool {
        guard let value = headers.value("authorization") else { return false }
        guard value.lowercased().hasPrefix("bearer ") else { return false }
        let presented = value.dropFirst(7)
        guard !presented.isEmpty, !presented.contains(" "), !presented.contains("\t") else { return false }
        let expected = Array(token.utf8)
        let actual = Array(presented.utf8)
        guard expected.count == actual.count else { return false }
        var difference: UInt8 = 0
        for position in 0 ..< expected.count {
            difference |= expected[position] ^ actual[position]
        }
        return difference == 0
    }

    // MARK: - Hook 语义校验

    private struct ParsedHook {
        let sessionID: String
        let cwd: String
        let toolName: String
        let toolUseID: String?
        let toolInput: JSONValue
        let canonicalInputJSON: String
        let inputPreview: String
    }

    private func decodeHook(_ body: [UInt8]) -> ParsedHook? {
        guard !Self.jsonDepthExceeds(body, max: Self.maxJSONDepth) else { return nil }
        guard let root = try? JSONDecoder().decode(JSONValue.self, from: Data(body)),
              case .object(let object) = root else { return nil }
        guard case .string(let event)? = object["hook_event_name"], event == "PreToolUse" else { return nil }
        guard case .string(let sessionID)? = object["session_id"],
              Self.isValidBoundString(sessionID, max: 256) else { return nil }
        guard case .string(let cwd)? = object["cwd"],
              Self.isValidBoundString(cwd, max: 4096) else { return nil }
        guard case .string(let toolName)? = object["tool_name"],
              Self.isValidBoundString(toolName, max: 256) else { return nil }
        let toolUseID: String?
        if let rawToolUseID = object["tool_use_id"] {
            guard case .string(let id) = rawToolUseID, Self.isValidBoundString(id, max: 256) else { return nil }
            toolUseID = id
        } else {
            toolUseID = nil
        }
        guard case .object(let toolInput)? = object["tool_input"] else { return nil }
        if let mode = object["permission_mode"] {
            guard case .string = mode else { return nil }
        }
        guard let canonical = Self.canonicalCompactJSON(.object(toolInput)) else { return nil }
        let preview = String(canonical.prefix(configuration.maxPreviewCharacters))
        return ParsedHook(
            sessionID: sessionID,
            cwd: cwd,
            toolName: toolName,
            toolUseID: toolUseID,
            toolInput: .object(toolInput),
            canonicalInputJSON: canonical,
            inputPreview: preview
        )
    }

    private static func isValidBoundString(_ value: String, max: Int) -> Bool {
        guard !value.isEmpty, value.count <= max else { return false }
        guard !value.unicodeScalars.contains("\0") else { return false }
        return !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private static func isValidCwd(_ cwd: String, canonicalWorkspace: String) -> Bool {
        guard let resolved = realpath(cwd) else { return false }
        return resolved == canonicalWorkspace
    }

    private static func realpath(_ path: String) -> String? {
        path.withCString { pointer in
            guard let resolved = Darwin.realpath(pointer, nil) else { return nil }
            defer { free(resolved) }
            return String(cString: resolved)
        }
    }

    /// 粗略深度守卫：JSONDecoder 递归解码前先拒绝病态深度嵌套（防栈溢出）。
    private static func jsonDepthExceeds(_ bytes: [UInt8], max: Int) -> Bool {
        var depth = 0
        var index = 0
        while index < bytes.count {
            let byte = bytes[index]
            if byte == 0x22 {
                index += 1
                while index < bytes.count {
                    let inner = bytes[index]
                    if inner == 0x5C {
                        index += 2
                        continue
                    }
                    if inner == 0x22 { break }
                    index += 1
                }
            } else if byte == 0x7B || byte == 0x5B {
                depth += 1
                if depth > max { return true }
            } else if byte == 0x7D || byte == 0x5D {
                depth -= 1
                if depth < 0 { return true }
            }
            index += 1
        }
        return false
    }

    private static func canonicalCompactJSON(_ value: JSONValue) -> String? {
        guard let data = try? JSONSerialization.data(
            withJSONObject: jsonValueToAny(value),
            options: [.sortedKeys, .withoutEscapingSlashes]
        ) else { return nil }
        return String(decoding: data, as: UTF8.self)
    }

    private static func jsonValueToAny(_ value: JSONValue) -> Any {
        switch value {
        case .object(let dictionary):
            return dictionary.mapValues { jsonValueToAny($0) }
        case .array(let array):
            return array.map { jsonValueToAny($0) }
        case .string(let string):
            return string
        case .number(let number):
            return NSNumber(value: number)
        case .bool(let bool):
            return NSNumber(value: bool)
        case .null:
            return NSNull()
        }
    }

    private static func makeToken() -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        for index in bytes.indices {
            bytes[index] = UInt8.random(in: .min ... .max)
        }
        return bytes.map { String(format: "%02x", $0) }.joined()
    }

    // MARK: - 响应

    private static func responseBody(decision: PermissionDecision) -> Data {
        let output: [String: Any]
        switch decision {
        case .allow:
            output = [
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
            ]
        case .deny(let message):
            output = [
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": message,
            ]
        }
        let envelope: [String: Any] = [
            "hookSpecificOutput": output,
        ]
        let options: JSONSerialization.WritingOptions = [.sortedKeys, .withoutEscapingSlashes]
        return (try? JSONSerialization.data(withJSONObject: envelope, options: options)) ?? Self.fallbackDeny
    }

    private static func denyResponse(message: String) -> Data {
        responseBody(decision: .deny(message: message))
    }

    private static let fallbackDeny = Data(
        "{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"deny\",\"permissionDecisionReason\":\"permission denied\"}}".utf8
    )

    private static func writeResponse(fd: Int32, body: Data) {
        var data = Data("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: \(body.count)\r\nConnection: close\r\n\r\n".utf8)
        data.append(body)
        var offset = 0
        while offset < data.count {
            let written = data.withUnsafeBytes { raw in
                Darwin.write(fd, raw.baseAddress!.advanced(by: offset), data.count - offset)
            }
            if written < 0 {
                if errno == EINTR { continue }
                return
            }
            offset += written
        }
    }

    // MARK: - 状态发布

    private func publishPending() {
        lock.lock()
        let snapshot = entries.values.map(\.model).sorted { $0.receivedAt < $1.receivedAt }
        lock.unlock()
        guard snapshot != pendingRequests else { return }
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.pendingRequests = snapshot
        }
    }

    private func isShuttingDown() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return isShutdown
    }

    private final class PendingEntry {
        let model: PermissionPendingRequest
        let condition = NSCondition()
        var decided = false
        var decision: PermissionDecision = .deny(message: ClaudePermissionBridge.timeoutMessage)

        init(model: PermissionPendingRequest) {
            self.model = model
        }
    }

    private struct HTTPHookEntry: Encodable {
        let type: String
        let url: String
        let timeout: Int
        let headers: [String: String]
    }

    private struct PermissionHookGroup: Encodable {
        let matcher: String
        let hooks: [HTTPHookEntry]
    }

    private struct SettingsDocument: Encodable {
        let hooks: [String: [PermissionHookGroup]]
    }
}

// MARK: - 脱敏 description

extension ClaudePermissionBridge: CustomStringConvertible, CustomDebugStringConvertible {
    public var description: String {
        "ClaudePermissionBridge(isRunning: \(isRunning), pending: \(pendingRequests.count))"
    }
    public var debugDescription: String { description }
}

extension ClaudePermissionBridge.EndpointConfig: CustomStringConvertible, CustomDebugStringConvertible {
    public var description: String {
        "EndpointConfig(host: \(host), port: \(port), url: \(url.absoluteString), hookPath: \(hookPath), token: <redacted>)"
    }
    public var debugDescription: String { description }
}

extension ClaudePermissionBridge.PermissionPendingRequest: CustomStringConvertible, CustomDebugStringConvertible {
    /// description 不包含 input preview / 完整 tool input / bearer（防泄漏）；
    /// 完整规范化输入仅通过 `toolInput` / `toolInputCanonicalJSON` 属性读取。
    public var description: String {
        "PermissionPendingRequest(id: \(id.uuidString), toolName: \(toolName), sessionID: \(sessionID), receivedAt: \(receivedAt.timeIntervalSince1970), deadline: \(deadline.timeIntervalSince1970), trustBinding: <redacted>)"
    }
    public var debugDescription: String { description }
}
