import Foundation
import Darwin

/// Opt-in local diagnostics. Schema is closed: never accepts command, path,
/// arguments, environment, output text, or request/response data as log fields.
final class BridgeProcessTrace: @unchecked Sendable {
    enum Event: String, Codable {
        case runStart = "run_start", runReturned = "run_returned", runFailed = "run_failed"
        case monitorRegistered = "monitor_registered", monitorRegistrationFailed = "monitor_registration_failed"
        case kernelProbeExit = "kernel_probe_exit", kernelEventExit = "kernel_event_exit"
        case foundationHandlerExit = "foundation_handler_exit", foundationPollExit = "foundation_poll_exit"
        case stdoutEOF = "stdout_eof", stderrEOF = "stderr_eof"
        case stdoutReadFailed = "stdout_read_failed", stderrReadFailed = "stderr_read_failed"
        case exited, deadline, cancelled, drainStart = "drain_start", drainCompleted = "drain_completed", drainIncomplete = "drain_incomplete"
        case requestFinished = "request_finished"
    }
    private struct Record: Encodable {
        let requestID: String
        let elapsedMilliseconds: Double
        let event: Event
        let bytes: Int?
    }
    static let maximumFileBytes = 64 * 1024
    static let maximumRequestRecords = 24
    private static let registryLock = NSLock()
    private static var sinks: [String: Sink] = [:]
    private final class Sink {
        let lock = NSLock()
        var descriptor: Int32
        var bytesWritten = 0
        init(descriptor: Int32) { self.descriptor = descriptor }
        deinit { if descriptor >= 0 { close(descriptor) } }
        func append(_ data: Data) {
            lock.lock(); defer { lock.unlock() }
            guard descriptor >= 0 else { return }
            guard bytesWritten + data.count <= BridgeProcessTrace.maximumFileBytes else {
                close(descriptor); descriptor = -1; return
            }
            let written = data.withUnsafeBytes { buffer in
                Darwin.write(descriptor, buffer.baseAddress, buffer.count)
            }
            if written != data.count { close(descriptor); descriptor = -1; return }
            bytesWritten += written
        }
    }
    private let sink: Sink
    private let requestID = UUID().uuidString
    private let started = DispatchTime.now().uptimeNanoseconds
    private let lock = NSLock()
    private var recordCount = 0
    private init(sink: Sink) { self.sink = sink }

    /// Requires an explicit path on a local filesystem. First use exclusively
    /// creates a new 0600 regular file; existing files and symlinks are refused.
    /// Same-process requests share the bounded sink; other processes cannot join.
    static func make(environment: [String: String]) -> BridgeProcessTrace? {
        guard environment["MONTAGE_BRIDGE_TRACE"] == "1",
              let path = environment["MONTAGE_BRIDGE_TRACE_PATH"], path.hasPrefix("/"),
              !path.contains("\0"), !path.hasSuffix("/") else { return nil }
        registryLock.lock(); defer { registryLock.unlock() }
        if let sink = sinks[path] { return BridgeProcessTrace(sink: sink) }
        guard sinks.count < 16 else { return nil }
        let parent = URL(fileURLWithPath: path).deletingLastPathComponent()
        guard let values = try? parent.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey, .volumeIsLocalKey]),
              values.isDirectory == true, values.isSymbolicLink != true, values.volumeIsLocal == true else { return nil }
        let descriptor = path.withCString { Darwin.open($0, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, S_IRUSR | S_IWUSR) }
        guard descriptor >= 0 else { return nil }
        let sink = Sink(descriptor: descriptor)
        sinks[path] = sink
        return BridgeProcessTrace(sink: sink)
    }
    func record(_ event: Event, bytes: Int? = nil) {
        lock.lock(); defer { lock.unlock() }
        guard recordCount < Self.maximumRequestRecords else { return }
        recordCount += 1
        let elapsed = Double(DispatchTime.now().uptimeNanoseconds - started) / 1_000_000
        guard var data = try? JSONEncoder().encode(Record(requestID: requestID,
            elapsedMilliseconds: elapsed, event: event, bytes: bytes)) else { return }
        data.append(10)
        sink.append(data)
    }
}

enum BridgeClientError: LocalizedError {
    case invalidResponse
    case processFailed(String)
    case timedOut
    case cancelled
    case remote(BridgeError)

    var errorDescription: String? {
        switch self {
        case .invalidResponse: return "Bridge 返回格式无效"
        case .processFailed(let value): return value
        case .timedOut: return "Bridge 请求超时"
        case .cancelled: return "Bridge 请求已取消"
        case .remote(let value):
            if value.code == "native_recovery_media_unavailable" { return value.message }
            return "\(value.code)：\(value.message)"
        }
    }
}

/// 一次性进程退出信号：权威来源是内核级 KernelExitMonitor（kqueue EVFILT_PROC
/// NOTE_EXIT|NOTE_EXITSTATUS，独立 POSIX 线程，只观察、不 wait/reap），它在
/// 子进程退出瞬间完成 signal 并携带从 kevent.data 解码的真实退出状态。
/// 生产模式下 Foundation terminationHandler + isRunning 轮询保留为 best-effort
/// 冗余（在其内部监控可行的环境里顺带完成 reap），二者只调用幂等 complete()
///（状态 unknown，内核状态后到会升级覆盖）。任何路径都不做第二次 wait/reap，
/// 也不调用 waitUntilExit——历史实现中 handler 晚装漏掉已退出的短命子进程、
/// isRunning == false 后的二次 wait/reap 永久卡死、waitUntilExit 在真实 GUI
/// 生命周期下永久阻塞，三者都会造成“子进程已退出却整请求超时”。
/// wait() 可取消，取消只移除自己的 waiter（无 sticky cancel、无单 continuation
/// 槽位被覆盖），进程退出后新注册的 waiter 立即返回 true，可反复/并发等待。
final class ExitSignal: @unchecked Sendable {
    /// 每个 waiter 私有 token；id 只在 signal 锁下读写。取消与注册经同一把锁
    /// 串行化：onCancel 早于 register 到达时标记 cancelled，register 随即按取消
    /// 返回，不会留下永不唤醒的 continuation。
    private final class WaiterToken {
        var id = 0
        var cancelled = false
    }

    private let lock = NSLock()
    private var completed = false
    private var generation = 0
    private var waiters: [Int: CheckedContinuation<Bool, Never>] = [:]
    private var unconditionalWaiters: [Int: CheckedContinuation<Void, Never>] = [:]
    private var exitStatusValue: BridgeExitStatus = .unknown

    /// 幂等 complete：多次调用只生效一次（唤醒全部 waiter）。status 单向升级：
    /// 内核监视（唯一携带真实 wait status 的来源）可能晚于 Foundation best-effort
    /// 完成，unknown → 具体状态覆盖；具体状态之间保持先到先得。
    func complete(status: BridgeExitStatus = .unknown) {
        lock.lock()
        defer { lock.unlock() }
        if !completed {
            completed = true
            for continuation in waiters.values {
                continuation.resume(returning: true)
            }
            waiters.removeAll()
            for continuation in unconditionalWaiters.values {
                continuation.resume()
            }
            unconditionalWaiters.removeAll()
        }
        if exitStatusValue == .unknown, status != .unknown {
            exitStatusValue = status
        }
    }

    /// 已确认的退出状态（可能 .unknown，见 BridgeExitStatus）。
    var exitStatus: BridgeExitStatus {
        lock.lock()
        defer { lock.unlock() }
        return exitStatusValue
    }

    /// 可取消等待：true = 子进程已真实退出（退出状态见 exitStatus）；
    /// false = 本 waiter 被取消（进程未必退出，不得读取退出状态）。
    func wait() async -> Bool {
        let token = WaiterToken()
        return await withTaskCancellationHandler {
            await withCheckedContinuation { (continuation: CheckedContinuation<Bool, Never>) in
                self.register(token, continuation)
            }
        } onCancel: {
            self.cancel(token)
        }
    }

    /// 不可取消等待：仅在 SIGKILL 升级后使用；SIGKILL 不可被忽略，进程必然
    /// 退出并触发 complete，等待必然返回。
    func waitUnconditionally() async {
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            lock.lock()
            defer { lock.unlock() }
            if completed {
                continuation.resume()
                return
            }
            generation += 1
            unconditionalWaiters[generation] = continuation
        }
    }

    /// 进程是否已真实退出（SIGKILL 升级前的复查，避免 3s 边界上误杀刚退出的进程）。
    var isCompleted: Bool {
        lock.lock()
        defer { lock.unlock() }
        return completed
    }

    private func register(_ token: WaiterToken, _ continuation: CheckedContinuation<Bool, Never>) {
        lock.lock()
        defer { lock.unlock() }
        if completed {
            continuation.resume(returning: true)
        } else if token.cancelled {
            continuation.resume(returning: false)
        } else {
            generation += 1
            token.id = generation
            waiters[generation] = continuation
        }
    }

    private func cancel(_ token: WaiterToken) {
        lock.lock()
        defer { lock.unlock() }
        token.cancelled = true
        guard token.id != 0, let continuation = waiters.removeValue(forKey: token.id) else { return }
        continuation.resume(returning: false)
    }
}

/// 子进程退出状态：优先来自内核（kqueue EVFILT_PROC data / waitid WNOWAIT），
/// 不依赖 Foundation 的 Process.terminationStatus（它在真实 GUI 下可能永不更新）。
enum BridgeExitStatus: Equatable {
    case exited(Int32)
    case signalled(Int32, core: Bool)
    case unknown

    /// 解码 raw wait status（与 waitpid status 编码一致：正常退出码在 8-15 位、
    /// 信号在 0-6 位、core dump 在 7 位）。
    static func decode(waitStatus: Int32) -> BridgeExitStatus {
        if (waitStatus & 0x7f) == 0 {
            return .exited(Int32((waitStatus >> 8) & 0xff))
        }
        return .signalled(waitStatus & 0x7f, core: (waitStatus & 0x80) != 0)
    }
}

/// 退出检测模式（测试注入点）：.kernelOnly 强制禁用 Foundation
/// terminationHandler + isRunning 轮询，只验证内核监视路径，避免 XCTest 环境
/// 被 Foundation 信号掩盖；.kernelAndFoundation 为生产默认。
enum BridgeExitMonitorMode: Equatable {
    case kernelOnly
    case kernelAndFoundation
}

/// 内核级、不 reap 的退出监视器：独立 POSIX 线程（非 Task.detached，不依赖
/// Swift 并发执行器调度），kqueue EVFILT_PROC（NOTE_EXIT|NOTE_EXITSTATUS）
/// 在子进程退出瞬间收到内核通知，退出状态从 kevent.data 的 raw wait status
/// 解码。run→注册竞态由 waitid(P_PID, WEXITED|WNOWAIT|WNOHANG) 探针关闭——
/// kqueue 对已退出（僵尸）的注册返回 ESRCH 且不补发事件。全程不 waitpid、不
/// waitUntilExit、不抢占 reap；子进程的 reap 仍留给 Foundation 内部监控
///（其可行的环境）或系统。kqueue fd 由本线程独占并关闭，绝无跨线程关 fd。
final class KernelExitMonitor {
    private final class StopFlag {
        private let lock = NSLock()
        private var value = false
        func set() { lock.lock(); defer { lock.unlock() }; value = true }
        var isSet: Bool { lock.lock(); defer { lock.unlock() }; return value }
    }

    private let pid: pid_t
    private let signal: ExitSignal
    private let trace: BridgeProcessTrace?
    private let stopFlag = StopFlag()
    private var thread: Thread?

    init(pid: pid_t, signal: ExitSignal, trace: BridgeProcessTrace? = nil) {
        self.pid = pid
        self.signal = signal
        self.trace = trace
    }

    func start() {
        let worker = Thread { [self] in self.run() }
        worker.name = "montage.kernel-exit-monitor"
        worker.qualityOfService = .userInitiated
        worker.start()
        thread = worker
    }

    /// 请求流程结束后调用（安全网）：线程在 ≤200ms 内退出并关闭 fd。
    func stop() {
        stopFlag.set()
    }

    private func run() {
        let fd = kqueue()
        // Keep the descriptor alive throughout registration and exit waiting.
        // A defer inside the if block closes it before the loop starts.
        defer { if fd >= 0 { close(fd) } }
        if fd >= 0 {
            var event = kevent()
            event.ident = UInt(pid)
            event.filter = Int16(EVFILT_PROC)
            event.flags = UInt16(EV_ADD | EV_ENABLE | EV_CLEAR)
            event.fflags = UInt32(NOTE_EXIT) | UInt32(NOTE_EXITSTATUS)
            event.data = 0
            event.udata = nil
            // 注册失败（子进程已退出/已被 reap）由下方 waitid 探针兜底。
            let registered = kevent(fd, &event, 1, nil, 0, nil)
            trace?.record(registered == 0 ? .monitorRegistered : .monitorRegistrationFailed)
        } else { trace?.record(.monitorRegistrationFailed) }
        while true {
            if stopFlag.isSet { return }
            if let status = probeExitStatus() {
                trace?.record(.kernelProbeExit)
                signal.complete(status: status)
                return
            }
            guard fd >= 0 else {
                // kqueue 创建失败：退化为 waitid 轮询（仍不 reap）。
                Thread.sleep(forTimeInterval: 0.05)
                continue
            }
            var received = kevent()
            var timeout = timespec(tv_sec: 0, tv_nsec: 200_000_000)
            let n = kevent(fd, nil, 0, &received, 1, &timeout)
            if n > 0, received.filter == Int16(EVFILT_PROC), (received.fflags & UInt32(NOTE_EXIT)) != 0 {
                trace?.record(.kernelEventExit)
                signal.complete(status: BridgeExitStatus.decode(waitStatus: Int32(received.data)))
                return
            }
        }
    }

    /// 非 reap 状态查询：waitid(P_PID, WEXITED|WNOWAIT|WNOHANG)。WNOWAIT 只
    /// 报告不回收，子进程保持僵尸、Foundation 后续仍可正常 waitpid。
    /// - nil：仍在运行（si_pid == 0）或瞬态错误（EINTR）；
    /// - .unknown：已被 Foundation reap（ECHILD），状态回退 Foundation。
    private func probeExitStatus() -> BridgeExitStatus? {
        var info = siginfo_t()
        let result = waitid(P_PID, id_t(pid), &info, WEXITED | WNOWAIT | WNOHANG)
        if result == 0 {
            guard info.si_pid == pid else { return nil }
            switch info.si_code {
            case CLD_EXITED: return .exited(info.si_status)
            case CLD_KILLED: return .signalled(info.si_status, core: false)
            case CLD_DUMPED: return .signalled(info.si_status, core: true)
            default: return .unknown
            }
        }
        if errno == ECHILD { return .unknown }
        return nil
    }
}

struct BridgeClient {
    let configuration: AppConfiguration
    let bridgePath: String
    var exitMonitorMode: BridgeExitMonitorMode = .kernelAndFoundation
    var productionModel: ProductionModelBinding? = nil

    static func requestTimeout(command: String, override: TimeInterval? = nil) -> TimeInterval {
        if let override { return override }
        // Full job readback validates every saved source binding and delivery.
        // This remains bounded and does not extend unrelated Bridge requests.
        return ["list_openmontage_jobs", "commit_openmontage_final_review"].contains(command) ? 600 : 20
    }

    func request<T: Decodable>(_ command: String, params: [String: JSONValue] = [:], as type: T.Type, timeout: TimeInterval? = nil) async throws -> T {
        _ = try configuration.validated()
        let request: [String: JSONValue] = ["command": .string(command), "params": .object(params)]
        let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys]
        let data = try encoder.encode(JSONValue.object(request))
        let environment: [String: String]
        if ["review_openmontage_picture_ai", "prepare_openmontage_color_balance", "review_openmontage_color_balance",
            "prepare_openmontage_creative_finishing", "review_openmontage_creative_finishing"].contains(command) {
            if command == "review_openmontage_picture_ai", params["cloud_images_approved"] == .bool(false) {
                environment = [:]
            } else if let productionModel {
                let workspaceRoot = configuration.workspaceRoot
                environment = try await Task.detached { try productionModel.environment(workspaceRoot: workspaceRoot) }.value
            } else {
                environment = await Task.detached { Self.imageProviderEnvironment(base: ProcessInfo.processInfo.environment) }.value
            }
        } else { environment = [:] }
        let output = try await Self.runProcess(configuration: configuration, bridgePath: bridgePath, input: data,
            // Canonical job reads validate recovery publications and source bindings.
            // A completed write must not appear failed because that read exceeds 20 seconds.
            timeout: Self.requestTimeout(command: command, override: timeout),
            exitMonitorMode: exitMonitorMode, environmentOverrides: environment)
        let envelope = try JSONDecoder().decode(BridgeEnvelope.self, from: output)
        guard envelope.ok else { throw BridgeClientError.remote(envelope.error ?? BridgeError(code: "unknown", message: "Bridge 请求失败")) }
        guard let result = envelope.result else { throw BridgeClientError.invalidResponse }
        return try JSONDecoder().decode(T.self, from: JSONEncoder().encode(result))
    }

    /// 阻塞式读取直到 EOF。Pipe 容量约 64KB，子进程运行期间必须持续并发排空
    /// stdout/stderr，否则写满后子进程会阻塞、App 请求超时。
    private static func drain(fileHandle: FileHandle, trace: BridgeProcessTrace? = nil, eof: BridgeProcessTrace.Event = .stdoutEOF, failed: BridgeProcessTrace.Event = .stdoutReadFailed) -> Data {
        var collected = Data()
        while true {
            do {
                guard let chunk = try fileHandle.read(upToCount: 64 * 1024), !chunk.isEmpty else {
                    trace?.record(eof, bytes: collected.count); return collected
                }
                collected.append(chunk)
            } catch {
                trace?.record(failed, bytes: collected.count)
                return collected
            }
        }
    }

    private enum ProcessWaitOutcome {
        case exited
        case timedOut
        case cancelled
    }

    static func imageProviderEnvironment(base: [String: String],
        supplement: ([String: String]) -> [String: String] = { base in
            ClaudeChildEnvironment.resolve(base: base, launchctlLookup: nil,
                shellSnapshot: { ClaudeChildEnvironment.cachedShellSnapshot(environment: $0) })
        }) -> [String: String] {
        if let token = base["DEEPSEEK_API_KEY"], !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return ["DEEPSEEK_API_KEY": token]
        }
        let resolved = supplement(base)
        guard resolved["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic",
              let token = resolved["ANTHROPIC_AUTH_TOKEN"], !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        else { return [:] }
        return ["DEEPSEEK_API_KEY": token]
    }

    private static func runProcess(configuration: AppConfiguration, bridgePath: String, input: Data, timeout: TimeInterval,
                                   exitMonitorMode: BridgeExitMonitorMode, environmentOverrides: [String: String]) async throws -> Data {
        var bridgeEnvironment = environmentOverrides
        let inherited = bridgeEnvironment["PATH"] ?? ProcessInfo.processInfo.environment["PATH"] ?? ""
        bridgeEnvironment["PATH"] = localToolPath(inherited)
        return try await runLocalCommand(executable: configuration.pythonExecutable, arguments: [bridgePath],
                                  directory: configuration.workspaceRoot, input: input, timeout: timeout,
                                  exitMonitorMode: exitMonitorMode, environmentOverrides: bridgeEnvironment)
    }

    /// Finder-launched apps often lack the standard Homebrew directories.
    /// Preserve the caller's search order and add only fixed local directories.
    static func localToolPath(_ inherited: String) -> String {
        var parts = inherited.split(separator: ":", omittingEmptySubsequences: true).map(String.init)
        for directory in ["/opt/homebrew/bin", "/usr/local/bin"] where !parts.contains(directory) {
            parts.append(directory)
        }
        return parts.joined(separator: ":")
    }

    /// Internal fixed-CLI callers share the already verified process lifecycle.
    /// This does not add a shell or an agent-visible command execution tool.
    static func runLocalCommand(executable: String, arguments: [String], directory: String,
                                input: Data = Data(), timeout: TimeInterval = 300,
                                exitMonitorMode: BridgeExitMonitorMode = .kernelAndFoundation,
                                retainFullError: Bool = false,
                                ownsProcessGroup: Bool = false,
                                environmentOverrides: [String: String] = [:]) async throws -> Data {
        if Task.isCancelled { throw BridgeClientError.cancelled }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        process.currentDirectoryURL = URL(fileURLWithPath: directory, isDirectory: true)
        // 打包 App 内 bridge 位于 Resources/bridge/scripts（已签名 bundle 内部），
        // Python 导入默认会写 __pycache__/*.pyc 到 bundle 内，运行后即破坏
        // codesign。基于当前环境显式设置 PYTHONDONTWRITEBYTECODE=1：Foundation
        // 一旦设置 environment 便不再自动继承父进程环境，因此先从 ProcessInfo
        // 拷贝全量、只覆盖目标键，不清空其余变量，也不经 shell。
        var environment = ProcessInfo.processInfo.environment
        environment.merge(environmentOverrides) { _, provider in provider }
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        process.environment = environment
        let trace = BridgeProcessTrace.make(environment: environment)
        defer { trace?.record(.requestFinished) }
        let stdin = Pipe(); let stdout = Pipe(); let stderr = Pipe()
        process.standardInput = stdin; process.standardOutput = stdout; process.standardError = stderr

        let exitSignal = ExitSignal()
        // Foundation best-effort 信号（仅 .kernelAndFoundation）：handler 必须在
        // run() 之前安装（Foundation 在 launch 时注册内部监控），只做幂等
        // complete()（状态 unknown），不 waitpid、不调用 waitUntilExit。
        if exitMonitorMode == .kernelAndFoundation {
            process.terminationHandler = { _ in
                trace?.record(.foundationHandlerExit)
                exitSignal.complete()
            }
        }
        trace?.record(.runStart)
        do { try process.run() } catch {
            trace?.record(.runFailed)
            throw BridgeClientError.processFailed("无法启动 Python bridge：\(error.localizedDescription)")
        }
        trace?.record(.runReturned)

        // 权威退出检测：内核监视器（kqueue EVFILT_PROC NOTE_EXIT|NOTE_EXITSTATUS
        // + waitid WNOWAIT 探针，独立 POSIX 线程），唯一携带真实退出状态的
        // complete 来源；不 wait/reap，不依赖 Foundation 状态。
        let monitor = KernelExitMonitor(pid: process.processIdentifier, signal: exitSignal, trace: trace)
        monitor.start()
        defer { monitor.stop() }

        if exitMonitorMode == .kernelAndFoundation {
            // Foundation best-effort 之二：只读轮询 process.isRunning（10ms 间隔；
            // detached 不继承外层取消），一旦 false 立即 complete()（状态
            // unknown）。轮询绝不自行为已退出进程做第二次 wait/reap，也绝不调用
            // waitUntilExit——isRunning == false 后的第二次 wait/reap 正是旧版
            // 卡死根因（双重 reap）。
            _ = Task.detached(priority: .userInitiated) {
                while process.isRunning && !exitSignal.isCompleted {
                    try? await Task.sleep(for: .milliseconds(10))
                }
                if !process.isRunning {
                    trace?.record(.foundationPollExit)
                    exitSignal.complete()
                }
            }
        }

        // 父进程不再持有 stdout/stderr 的写端；不关闭的话子进程退出后读端永远等不到 EOF。
        try? stdout.fileHandleForWriting.close()
        try? stderr.fileHandleForWriting.close()

        // 运行期并行排空 stdout/stderr，防管道写满导致子进程阻塞。
        let stdoutTask = Task.detached(priority: .userInitiated) { Self.drain(fileHandle: stdout.fileHandleForReading, trace: trace) }
        let stderrTask = Task.detached(priority: .userInitiated) { Self.drain(fileHandle: stderr.fileHandleForReading, trace: trace, eof: .stderrEOF, failed: .stderrReadFailed) }

        do {
            try stdin.fileHandleForWriting.write(contentsOf: input)
            try stdin.fileHandleForWriting.write(contentsOf: Data([10]))
        } catch {
            // 子进程可能已提前退出；结果以退出码与 stderr 为准。
        }
        try? stdin.fileHandleForWriting.close()

        // 退出检测由内核 KernelExitMonitor 驱动（kqueue NOTE_EXIT + waitid 探针）；
        // deadline 只作为真正卡死时的兜底竞速。外层取消优先：被取消的 child
        // 返回 .cancelled。
        let outcome = await Self.waitForExit(signal: exitSignal, timeout: timeout, trace: trace)
        switch outcome {
        case .exited: trace?.record(.exited)
        case .timedOut: break
        case .cancelled: trace?.record(.cancelled)
        }
        if outcome != .exited {
            // Only the fixed runtime installer creates a new session/group.
            // Before that handshake, terminate the single child, not our group.
            let group = ownsProcessGroup && getpgid(process.processIdentifier) == process.processIdentifier
            if group { kill(-process.processIdentifier, SIGTERM) }
            else { process.terminate() }
            // SIGTERM 后有界宽限：detached 竞速不继承外层取消，真等 3s；仍未
            // 退出则复查（防 3s 边界误杀刚退出进程）后升级 SIGKILL，等真实
            // wait 完成后再继续。
            let exited = await Self.waitForTerminationGrace(signal: exitSignal, seconds: 3)
            if !exited && !exitSignal.isCompleted {
                kill(process.processIdentifier, SIGKILL)
                _ = await Self.waitForKillCompletion(signal: exitSignal, seconds: 3)
            }
            // A group leader can exit before an npm grandchild. Clean up that
            // owned group as well; don't infer children exited from leader exit.
            if group { kill(-process.processIdentifier, SIGKILL) }
        }

        // 退出/kill 完成且排空结束（EOF 到达）后才关闭读端；排空等待有有界兜底。
        trace?.record(.drainStart)
        let output = await Self.waitForDrain(stdoutTask, seconds: 5)
        let errorOutput = await Self.waitForDrain(stderrTask, seconds: 5)
        trace?.record(output != nil && errorOutput != nil ? .drainCompleted : .drainIncomplete)
        try? stdout.fileHandleForReading.close()
        try? stderr.fileHandleForReading.close()

        switch outcome {
        case .cancelled:
            throw BridgeClientError.cancelled
        case .timedOut:
            throw BridgeClientError.timedOut
        case .exited:
            guard let output, let errorOutput else {
                throw BridgeClientError.processFailed("Python bridge 子进程已退出但管道未在宽限内关闭")
            }
            // 退出状态优先取内核解码值（kevent.data / waitid WNOWAIT）；仅在
            // .unknown 且 Foundation 已更新（isRunning == false）时 best-effort
            // 回退 Process.terminationStatus，不依赖其在 GUI 更新。
            if let failure = Self.exitFailureMessage(status: exitSignal.exitStatus, process: process, errorOutput: errorOutput,
                                                     retainFullError: retainFullError) {
                throw BridgeClientError.processFailed(failure)
            }
            return output
        }
    }

    /// 组装退出失败信息；返回 nil 表示正常退出（status 0 / 无法判定时按成功
    /// 交给上层 decode 校验）。stderr 截断上限 4096 字符。
    private static func exitFailureMessage(status: BridgeExitStatus, process: Process, errorOutput: Data,
                                            retainFullError: Bool = false) -> String? {
        let raw = (String(data: errorOutput, encoding: .utf8) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let detail = !retainFullError && raw.count > 4096 ? String(raw.prefix(4096)) + "…（stderr 已截断，共 \(raw.count) 字符）" : raw
        let head: String?
        switch status {
        case .exited(let code):
            head = code == 0 ? nil : "Python bridge 退出码 \(code)"
        case .signalled(let signal, let core):
            head = "Python bridge 被信号 \(signal)\(core ? "（core dump）" : "") 终止"
        case .unknown:
            if !process.isRunning, process.terminationStatus != 0 {
                head = "Python bridge 退出码 \(process.terminationStatus)"
            } else {
                head = nil
            }
        }
        guard let head else { return nil }
        return detail.isEmpty ? "\(head)，无错误输出" : "\(head)：\(detail)"
    }

    /// 竞速真实退出与 deadline/外层取消。child 都是结构化子任务，外层取消自动
    /// 传播：sleep 抛 CancellationError → .cancelled；signal.wait() 被取消时返回
    /// false → .cancelled；group 因 child 全被取消而返回 nil 时同样默认 .cancelled。
    private static func waitForExit(signal: ExitSignal, timeout: TimeInterval, trace: BridgeProcessTrace? = nil) async -> ProcessWaitOutcome {
        let deadline = ContinuousClock.now.advanced(by: .seconds(timeout))
        return await withTaskGroup(of: ProcessWaitOutcome.self) { group in
            group.addTask {
                (await signal.wait()) ? .exited : .cancelled
            }
            group.addTask {
                do {
                    try await Task.sleep(until: deadline, clock: .continuous)
                } catch {
                    return .cancelled
                }
                trace?.record(.deadline)
                return .timedOut
            }
            let first = await group.next() ?? .cancelled
            group.cancelAll()
            return first
        }
    }

    /// SIGTERM 后的有界宽限等待。detached 任务不继承外层取消，在已取消的任务内
    /// 依然给出完整 3s；返回 true 表示进程已真实退出。
    private static func waitForTerminationGrace(signal: ExitSignal, seconds: TimeInterval) async -> Bool {
        await race(signal: signal, seconds: seconds, unconditional: false)
    }

    /// SIGKILL 后的有界等待：只等待真实退出（不可取消），宽限后返回 false。
    private static func waitForKillCompletion(signal: ExitSignal, seconds: TimeInterval) async -> Bool {
        await race(signal: signal, seconds: seconds, unconditional: true)
    }

    private static func race(signal: ExitSignal, seconds: TimeInterval, unconditional: Bool) async -> Bool {
        // 整个竞速（waiter、timer、消费端）都放进 detached runner：AsyncStream
        // 的消费端在已取消的任务里会立刻得到 nil，若消费端留在外层，取消路径的
        // 宽限会被坍缩；外层只 await 非 throwing 的 runner.value，不受外层取消
        // 影响，保证 SIGTERM/SIGKILL 宽限在 timeout 和 cancel 下都真等。
        let runner = Task.detached {
            let (stream, continuation) = AsyncStream<Bool>.makeStream()
            let waiter = Task.detached {
                let exited: Bool
                if unconditional {
                    await signal.waitUnconditionally()
                    exited = true
                } else {
                    exited = await signal.wait()
                }
                continuation.yield(exited)
                continuation.finish()
            }
            let timer = Task.detached {
                try? await Task.sleep(for: .seconds(seconds))
                continuation.yield(false)
                continuation.finish()
            }
            let result = await stream.first(where: { _ in true }) ?? false
            waiter.cancel()
            timer.cancel()
            return result
        }
        return await runner.value
    }

    /// 有界等待排空任务完成；超时返回 nil（子进程异常存活时避免永久卡死）。
    private static func waitForDrain(_ task: Task<Data, Never>, seconds: TimeInterval) async -> Data? {
        // 消费端同样放入 detached runner：外层取消不会让排空等待提前坍缩为 nil，
        // 读端 fd 只在有界排空真正结束后才被关闭，避免提前关 fd 打断仍在读取的
        // drain 任务；取消路径的最终错误优先级由 outcome 决定（cancelled 优先）。
        let runner = Task.detached {
            let (stream, continuation) = AsyncStream<Data?>.makeStream()
            let reader = Task.detached {
                let value = await task.value
                continuation.yield(value)
                continuation.finish()
            }
            let timer = Task.detached {
                try? await Task.sleep(for: .seconds(seconds))
                continuation.yield(nil)
                continuation.finish()
            }
            let result = await stream.first(where: { _ in true }) ?? nil
            reader.cancel()
            timer.cancel()
            return result
        }
        return await runner.value
    }
}
