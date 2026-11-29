import Foundation
import Darwin

// MARK: - 错误

/// 长驻 streaming-input 会话内核错误：全部 fail-closed。
///
/// - 校验类错误（prompt/workspace/executable/MCP）在 `start`/`sendTurn` 同步抛出；
/// - 进程/协议类错误经 turn 事件流以 `finish(throwing:)` 交付，或记录在
///   `terminalFailure` 供下一次 `sendTurn` 同步抛出；
/// - `requiresRestart` 是上层识别“必须关闭并用新 context 重启进程”的明确信号。
enum ClaudePersistentSessionError: LocalizedError, Equatable {
    case alreadyStarted
    case notStarted
    case closed
    case turnInFlight
    case emptyPrompt
    case invalidPrompt
    case promptTooLarge(Int)
    case invalidWorkspaceRoot(String)
    case invalidExecutable(String)
    case invalidMCPConfig(String)
    case invalidSettings(String)
    case invalidSessionID
    case launchFailed(String)
    case processFailed(String)
    case resultMissing
    case protocolViolation(String)
    case overflow(String)
    case requiresRestart
    case cancelled
    case timedOut

    var errorDescription: String? {
        switch self {
        case .alreadyStarted: return "会话客户端已启动"
        case .notStarted: return "会话客户端未启动"
        case .closed: return "会话客户端已关闭"
        case .turnInFlight: return "已有轮次在途（单 in-flight）"
        case .emptyPrompt: return "提示词为空"
        case .invalidPrompt: return "提示词包含非法字符（NUL）"
        case .promptTooLarge(let limit): return "提示词超过大小上限（\(limit) 字节）"
        case .invalidWorkspaceRoot(let value): return "工作区路径无效：\(value)"
        case .invalidExecutable(let value): return "Claude 可执行文件不可用：\(value)"
        case .invalidMCPConfig(let value): return "MCP 配置文件无效：\(value)"
        case .invalidSettings(let value): return "Claude 临时设置文件无效：\(value)"
        case .invalidSessionID: return "恢复会话 ID 格式无效"
        case .launchFailed(let value): return value
        case .processFailed(let value): return value
        case .resultMissing: return "Claude 子进程退出但未返回 result（结果缺失）"
        case .protocolViolation(let value): return "会话协议违规：\(value)"
        case .overflow(let value): return value
        case .requiresRestart:
            return "会话上下文绑定已变化：必须关闭并用新上下文重新启动进程，不得沿用旧系统上下文"
        case .cancelled: return ClaudeRequestStopReason.cancelled.message
        case .timedOut: return ClaudeRequestStopReason.timedOut.message
        }
    }
}

// MARK: - 权限模式闭集

/// Claude CLI `--permission-mode` 闭集：只允许 `manual` / `dontAsk` 两种明确
/// 安全值（生产默认 `manual`，配合上层的 PermissionRequest/settings hook）。
/// `bypassPermissions` / `acceptEdits` / `auto` / `plan` 不存在于闭集，任何
/// 配置路径都无法注入（绝不开放任意 argv）。
enum ClaudePermissionMode: String, Equatable, CaseIterable {
    case manual = "manual"
    case dontAsk = "dontAsk"
}

// MARK: - 配置

/// 长驻会话配置：只含固定字段（可执行文件、工作区、MCP 配置、权限闭集值）。
/// 不暴露可注入 argv / shell / environment seam（环境构建器仅测试用 internal
/// 注入，不进入产品配置）。
struct ClaudePersistentSessionConfiguration: Equatable {
    var executablePath: String
    var workspaceRoot: String
    var mcpConfigPath: String
    var settingsPath: String?
    var nativeVisionReadCapability: ClaudeNativeVisionReadCapability?
    var resumeSessionID: String?
    var permissionMode: ClaudePermissionMode
    var requiresMCPReadiness: Bool
    var productionModel: ProductionModelBinding?
    var pictureModel: ProductionModelBinding?

    init(
        executablePath: String? = nil,
        workspaceRoot: String? = nil,
        mcpConfigPath: String? = nil,
        settingsPath: String? = nil,
        nativeVisionReadCapability: ClaudeNativeVisionReadCapability? = nil,
        resumeSessionID: String? = nil,
        permissionMode: ClaudePermissionMode = .manual,
        requiresMCPReadiness: Bool = false,
        productionModel: ProductionModelBinding? = nil,
        pictureModel: ProductionModelBinding? = nil
    ) {
        self.executablePath = executablePath ?? ClaudeSessionConfiguration.defaultExecutable()
        let resolved = workspaceRoot ?? ClaudeSessionConfiguration.defaultWorkspace()
        self.workspaceRoot = resolved
        self.mcpConfigPath = mcpConfigPath ?? resolved + "/.claude/montage-mcp.json"
        self.settingsPath = settingsPath
        self.nativeVisionReadCapability = nativeVisionReadCapability
        self.resumeSessionID = resumeSessionID
        self.permissionMode = permissionMode
        self.requiresMCPReadiness = requiresMCPReadiness
        self.productionModel = productionModel
        self.pictureModel = pictureModel
    }
}

/// `validate` 的结果：canonical（realpath）后的可执行文件 / 工作区 / MCP 配置路径。
struct ValidatedPersistentConfiguration: Equatable {
    let executablePath: String
    let workspaceRoot: String
    let mcpConfigPath: String
    let settingsPath: String?
    let resumeSessionID: String?
}

// MARK: - Turn handle

/// 单轮的可取消句柄。`cancel()` 幂等；契约：取消即关闭整个客户端（当前轮
/// 事件流以 `ClaudePersistentSessionError.cancelled` 结束，之后 `sendTurn`
/// 抛 `closed`），进程经有界 EOF→TERM→KILL 终止并可靠 reap，无 orphan。
final class ClaudePersistentTurnHandle {
    let events: AsyncThrowingStream<ClaudeSessionEvent, Error>
    private let cancelAction: () -> Void

    init(events: AsyncThrowingStream<ClaudeSessionEvent, Error>, cancel: @escaping () -> Void) {
        self.events = events
        self.cancelAction = cancel
    }

    func cancel() {
        cancelAction()
    }
}

// MARK: - 长驻 streaming-input 会话内核

/// Claude Code 持久 streaming-input 会话客户端（独立内核，不接生产 App）。
///
/// 进程模型：`start` 以固定安全 argv 直接 exec 用户安装的 claude（绝不经
/// shell），argv 使用既有安全配置语义：
///
///     claude -p --input-format stream-json --output-format stream-json
///            --verbose --include-partial-messages
///            --permission-mode <manual|dontAsk> --setting-sources project,local
///            --mcp-config <workspace 内绝对路径> --strict-mcp-config
///            [--append-system-prompt <validated system/context binding>]
///
/// 同一进程通过 stdin 发送多轮官方 user NDJSON（顶层含精确的
/// `parent_tool_use_id:null`，不依赖 CLI 宽松接受缺字段）；每轮 `result`
/// 表示 turn terminal（不表示 process terminal），进程存活并继续下一轮。
///
/// 上下文绑定契约：`start(contextJSON:)` 把当轮验证后的 montage context 经
/// 既有 `ClaudeSessionClient.validateMontageContextJSON` /
/// `systemInstruction(workspaceRoot:contextJSON:)` 编译为唯一 system binding
/// 并固定在进程 argv 中；此后每一轮 `sendTurn(contextJSON:)` 必须携带与进程
/// 完全相同的 validated binding（同一 canonical workspace + 同一 context）。
/// context 或 workspace binding 变化一律同步抛 `requiresRestart`（fail closed，
/// 绝不静默沿用旧系统上下文；进程保持原 binding 可用），上层据此关闭并重启。
/// 用户文本与系统上下文严格分离：context 只进 `--append-system-prompt`，stdin
/// NDJSON 只含用户文本。
///
/// 单 in-flight：同一时刻至多一轮；取消当前轮 = 明确关闭契约（cancel 后客户
/// 端关闭，`sendTurn` 抛 `closed`）。关闭路径 EOF→TERM→KILL 有界并可靠 reap。
///
/// 事件语义：NDJSON 逐行解析复用既有 `ClaudeNDJSONStreamParser.parseLine`
/// （同一协议真值，绝不复制第二份映射）；本文件只做行帧（UTF-8 分块安全、
/// 超长行 fail-closed、半行 EOF fail-closed）。会话绑定：首个 `system/init`
/// 建立 session 绑定（id 可为 nil）；真实 Claude Code 每轮都会重发同 ID 的
/// init（允许并交付当前轮），后续 init 必须与绑定 ID 精确一致（含 nil↔非空
/// 变化），ID mismatch 才 fail closed。进程/协议异常（异常退出、结果缺失、
/// 非零退出、overflow、半行 EOF、迟到事件、跨轮串扰、session mismatch）全部
/// fail closed。
///
/// 退出检测：waitid(WEXITED|WNOWAIT|WNOHANG) 探针 + Foundation
/// `Process.isRunning` 轮询；reap 由 Foundation 内部监控完成（设置
/// terminationHandler 兜底）。有界排空 stdout/stderr（poll 轮询，绝不永久
/// 阻塞），stderr 只保留有界尾箱，超限 fail closed。
final class ClaudePersistentSessionClient: @unchecked Sendable {
    // MARK: - 常量

    /// 固定安全 argv 前缀（`-p` 在前）。
    static let baseArguments: [String] = [
        "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        "--include-partial-messages",
    ]

    /// 单轮用户文本的 UTF-8 字节上界（fail-closed 校验）。
    static let maxPromptBytes = 512 * 1024
    /// stderr 有界尾箱上限（超过即 fail closed）。
    static let stderrLimit = 64 * 1024
    /// 单次 pipe 读取块大小。
    static let readChunkSize = 64 * 1024
    /// 关闭路径宽限：EOF 后等待（秒）→ SIGTERM → 宽限（秒）→ SIGKILL → 等（秒）。
    static let eofGrace: TimeInterval = 3
    static let termGrace: TimeInterval = 2
    static let killGrace: TimeInterval = 2
    /// 进程退出后等待 reader 排空并 EOF 的有界宽限（watcher 兜底终态化用）。
    static let exitEOFGrace: TimeInterval = 1
    /// reader EOF 后轮询进程退出状态的上界。
    static let exitStatusWait: TimeInterval = 1
    /// 关闭后排空任务有界回收上界。
    static let workerDrainTimeout: TimeInterval = 2

    // MARK: - 状态

    let configuration: ClaudePersistentSessionConfiguration

    /// 可注入的 Claude child 环境构建器。生产默认复用既有安全 allowlist 解析
    /// （最多一次有界 zsh 登录 shell 快照，进程内缓存）；测试注入恒等/stub，
    /// 绝不执行真实 launchctl / ~/.zshrc。返回结果显式赋给 `Process.environment`。
    var environmentBuilder: ([String: String]) -> [String: String] = { base in
        ClaudeChildEnvironment.resolve(
            base: base,
            launchctlLookup: nil,
            shellSnapshot: { ClaudeChildEnvironment.cachedShellSnapshot(environment: $0) }
        )
    }
    var productionModelEnvironment: (ProductionModelBinding) throws -> [String: String]

    private let lock = NSLock()
    private var lifecycleValue: PersistentLifecycle = .idle
    private var sessionBound = false
    private var sessionIDValue: String?
    private var activeTurn: AsyncThrowingStream<ClaudeSessionEvent, Error>.Continuation?
    private var requestDeadline: ClaudeRequestDeadline?
    private let timeoutPolicy: ClaudeRequestTimeoutPolicy
    private var activeTurnWillTerminate: (@Sendable () -> Void)?
    private var activeTurnGeneration: Int?
    private var turnGeneration = 0
    private var terminalFailureValue: ClaudePersistentSessionError?
    private var boundContextValue: String?
    private var validatedWorkspaceRoot = ""
    private var stdoutEOFReachedValue = false
    private var readHandlesClosed = false

    private let stopFlag = PersistentStopFlag()
    private let stderrBox = StderrTailBox()
    private var stderrOverflowReported = false
    private var process: Process?
    private var stdinWrite: FileHandle?
    private var stdoutPipe: Pipe?
    private var stderrPipe: Pipe?
    private var framer = PersistentOutputFramer()
    private var readerTask: Task<Void, Never>?
    private var stderrTask: Task<Void, Never>?
    private var watcherTask: Task<Void, Never>?

    init(configuration: ClaudePersistentSessionConfiguration, timeoutPolicy: ClaudeRequestTimeoutPolicy = .production) {
        productionModelEnvironment = { try $0.environment(workspaceRoot: configuration.workspaceRoot) }
        self.configuration = configuration
        self.timeoutPolicy = timeoutPolicy
    }

    deinit {
        // 防御性兜底：worker 结束后若子进程仍存活（如提前关闭 stdout 但未
        // 退出）立即 SIGKILL；正常路径由 close()/cancel() 有界终止并 reap。
        if let process, process.isRunning {
            kill(process.processIdentifier, SIGKILL)
        }
    }

    // MARK: - 公开 API

    /// 启动长驻子进程。`contextJSON`（可选）为当轮验证后的 montage context；
    /// 非 nil 时经既有校验/模板编译为唯一 system binding 固定在 argv。context
    /// 与进程 workspace 不匹配时抛 `requiresRestart`。重复启动抛
    /// `alreadyStarted`；关闭后启动抛 `closed`。
    func start(contextJSON: String? = nil) throws {
        let validated = try Self.validate(configuration)
        let context: String?
        do {
            context = try contextJSON.map {
                try ClaudeSessionClient.validateMontageContextJSON($0, expectedWorkspaceRoot: validated.workspaceRoot)
            }
        } catch let error as MontageContextJSONValidationError {
            if error == .workspaceRootMismatch {
                throw ClaudePersistentSessionError.requiresRestart
            }
            throw error
        }
        let instruction = context.map {
            ClaudeSessionClient.systemInstruction(workspaceRoot: validated.workspaceRoot, contextJSON: $0,
                nativeVisionReadEnabled: configuration.nativeVisionReadCapability != nil)
        }
        var args = Self.arguments(
            permissionMode: configuration.permissionMode,
            mcpConfigPath: validated.mcpConfigPath,
            settingsPath: validated.settingsPath,
            nativeVisionReadCapability: configuration.nativeVisionReadCapability,
            resumeSessionID: validated.resumeSessionID,
            systemInstruction: instruction,
            conversationOnly: context.map(ClaudeSessionClient.isConversationContextJSON) ?? false
        )

        var environment = ClaudeSessionClient.appSessionEnvironment(environmentBuilder(ProcessInfo.processInfo.environment))
        environment.removeValue(forKey: "MONTAGE_PRODUCTION_MODEL")
        environment.removeValue(forKey: "MONTAGE_PRODUCTION_MODEL_KEY")
        environment.removeValue(forKey: "MONTAGE_PICTURE_MODEL")
        if let productionModel = configuration.productionModel {
            let auth: [String: String]
            var planModels: [String: String] = [:]
            if productionModel == .builtIn {
                auth = try ProductionModelRegistry.builtInPlannerAuth(environment: environment,
                    workspaceRoot: validated.workspaceRoot)
            } else {
                let scoped = try productionModelEnvironment(productionModel)
                guard let key = scoped["MONTAGE_PRODUCTION_MODEL_KEY"],
                      let binding = scoped["MONTAGE_PRODUCTION_MODEL"] else { throw ProductionModelError.credential }
                auth = ["ANTHROPIC_API_KEY": key, "MONTAGE_PRODUCTION_MODEL": binding]
                planModels["MONTAGE_PRODUCTION_MODEL"] = binding
            }
            if let pictureModel = configuration.pictureModel {
                let encoded = String(decoding: try JSONEncoder().encode(pictureModel), as: UTF8.self)
                planModels["MONTAGE_PICTURE_MODEL"] = encoded
            }
            if !planModels.isEmpty {
                let path = try Self.productionMCPConfig(validated, models: planModels)
                if let configIndex = args.firstIndex(of: "--mcp-config") {
                    args[configIndex + 1] = path
                }
            }
            environment = environment.filter { !$0.key.hasPrefix("ANTHROPIC_") && !$0.key.hasPrefix("CLAUDE_CODE_USE_") }
            environment.merge(auth) { _, selected in selected }
            environment["ANTHROPIC_BASE_URL"] = productionModel.baseURL
            environment["ANTHROPIC_MODEL"] = productionModel.model
            if let settingsIndex = args.firstIndex(of: "--setting-sources") {
                args[settingsIndex + 1] = ""
            }
            args += ["--model", productionModel.model]
        }
        lock.lock()
        switch lifecycleValue {
        case .idle: break
        case .started, .closing:
            lock.unlock()
            throw ClaudePersistentSessionError.alreadyStarted
        case .closed:
            lock.unlock()
            throw ClaudePersistentSessionError.closed
        }
        lock.unlock()

        let process = Process()
        process.executableURL = URL(fileURLWithPath: validated.executablePath)
        process.currentDirectoryURL = URL(fileURLWithPath: validated.workspaceRoot, isDirectory: true)
        process.arguments = args
        // Claude child 显式 allowlist 环境（生产默认走既有安全 resolver）。
        process.environment = environment
        let stdin = Pipe()
        let stdout = Pipe()
        let stderr = Pipe()
        process.standardInput = stdin
        process.standardOutput = stdout
        process.standardError = stderr
        // Foundation best-effort 信号：内部监控顺带 reap，避免长驻 App 累积僵尸。
        process.terminationHandler = { _ in }

        do {
            try process.run()
        } catch {
            throw ClaudePersistentSessionError.launchFailed(
                "无法启动 \(validated.executablePath)：\(error.localizedDescription)"
            )
        }
        // 父进程不持有 stdin 读端与 stdout/stderr 写端（否则 EOF 语义失效）。
        try? stdin.fileHandleForReading.close()
        try? stdout.fileHandleForWriting.close()
        try? stderr.fileHandleForWriting.close()

        lock.lock()
        guard lifecycleValue == .idle else {
            // 并发 start 竞态：丢弃冗余进程并回收。
            lock.unlock()
            kill(process.processIdentifier, SIGKILL)
            throw ClaudePersistentSessionError.alreadyStarted
        }
        lifecycleValue = .started
        self.process = process
        self.stdinWrite = stdin.fileHandleForWriting
        self.stdoutPipe = stdout
        self.stderrPipe = stderr
        self.validatedWorkspaceRoot = validated.workspaceRoot
        self.boundContextValue = context
        self.framer = PersistentOutputFramer(requireMCPReadiness: configuration.requiresMCPReadiness)
        lock.unlock()

        spawnWorkers()
    }

    /// 发送一轮用户文本（纯用户文本，只进 stdin NDJSON）。`contextJSON` 必须
    /// 与进程启动时的 binding 完全一致（同 workspace + 同 context），否则同步
    /// 抛 `requiresRestart`（进程保持原 binding 可用）。单 in-flight：已有轮次
    /// 在途时抛 `turnInFlight`；未启动/已关闭分别抛 `notStarted`/`closed`
    /// （或记录的 `terminalFailure`）。
    func sendTurn(prompt: String, contextJSON: String? = nil,
                  willTerminate: (@Sendable () -> Void)? = nil) throws -> ClaudePersistentTurnHandle {
        let trimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { throw ClaudePersistentSessionError.emptyPrompt }
        guard trimmed.range(of: "\0") == nil else { throw ClaudePersistentSessionError.invalidPrompt }
        guard trimmed.utf8.count <= Self.maxPromptBytes else {
            throw ClaudePersistentSessionError.promptTooLarge(Self.maxPromptBytes)
        }

        lock.lock()
        switch lifecycleValue {
        case .idle:
            lock.unlock()
            throw ClaudePersistentSessionError.notStarted
        case .closing, .closed:
            let failure = terminalFailureValue
            lock.unlock()
            throw failure ?? ClaudePersistentSessionError.closed
        case .started:
            break
        }
        lock.unlock()

        let turnContext: String?
        do {
            turnContext = try contextJSON.map {
                try ClaudeSessionClient.validateMontageContextJSON($0, expectedWorkspaceRoot: validatedWorkspaceRoot)
            }
        } catch let error as MontageContextJSONValidationError {
            if error == .workspaceRootMismatch {
                throw ClaudePersistentSessionError.requiresRestart
            }
            throw error
        }

        lock.lock()
        guard lifecycleValue == .started else {
            let failure = terminalFailureValue
            lock.unlock()
            throw failure ?? ClaudePersistentSessionError.closed
        }
        guard turnContext == boundContextValue else {
            lock.unlock()
            throw ClaudePersistentSessionError.requiresRestart
        }
        guard activeTurn == nil else {
            lock.unlock()
            throw ClaudePersistentSessionError.turnInFlight
        }
        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream(bufferingPolicy: .unbounded)
        activeTurn = continuation
        activeTurnWillTerminate = willTerminate
        turnGeneration += 1
        let generation = turnGeneration
        activeTurnGeneration = generation
        requestDeadline = ClaudeRequestDeadline(policy: timeoutPolicy)
        lock.unlock()

        let line = Self.userMessageJSON(prompt: trimmed)
        guard !line.isEmpty, let lineData = line.data(using: .utf8) else {
            clearReservedTurn(generation: generation)
            throw ClaudePersistentSessionError.invalidPrompt
        }
        do {
            try stdinWrite?.write(contentsOf: lineData)
        } catch {
            clearReservedTurn(generation: generation)
            throw ClaudePersistentSessionError.processFailed(
                "写入 Claude 子进程 stdin 失败：\(error.localizedDescription)"
            )
        }
        return ClaudePersistentTurnHandle(events: stream) { [weak self] in
            self?.shutdown(turnError: .cancelled, generation: generation)
        }
    }

    /// 取消当前轮并关闭客户端（明确关闭契约：cancel 后客户端不可继续，之后
    /// `sendTurn` 抛 `closed`）。进程经有界 EOF→TERM→KILL 终止并 reap。幂等。
    func cancel() {
        shutdown(turnError: .cancelled)
    }

    /// 优雅关闭：stdin EOF → 有界等待退出 → TERM → KILL → 可靠 reap。在途轮
    /// 以 `closed` 结束；正常关闭不设置 `terminalFailure`。幂等。
    func close() {
        shutdown(turnError: .closed)
    }

    // MARK: - 状态访问器

    /// 已绑定的会话 ID（来自首个 `system/init`；每轮重发的同 ID init 允许，
    /// ID 变化 fail closed）。
    var sessionID: String? {
        lock.lock()
        defer { lock.unlock() }
        return sessionIDValue
    }

    /// 进程启动时固定的 validated context binding（nil = 无上下文绑定）。
    var boundContextJSON: String? {
        lock.lock()
        defer { lock.unlock() }
        return boundContextValue
    }

    /// 进程/协议失败记录（关闭/取消之外的非正常终止）；下一次 `sendTurn` 同步抛出。
    var terminalFailure: ClaudePersistentSessionError? {
        lock.lock()
        defer { lock.unlock() }
        return terminalFailureValue
    }

    var isStarted: Bool {
        lock.lock()
        defer { lock.unlock() }
        return lifecycleValue == .started || lifecycleValue == .closing
    }

    var isClosed: Bool {
        lock.lock()
        defer { lock.unlock() }
        return lifecycleValue == .closed
    }

    var isTurnInFlight: Bool {
        lock.lock()
        defer { lock.unlock() }
        return activeTurn != nil
    }

    // MARK: - 静态构造（可独立测试）

    /// 固定 argv：base + `--permission-mode <闭集值>` + `--setting-sources
    /// project,local` + `--mcp-config <绝对路径> --strict-mcp-config` + 可选
    /// `--append-system-prompt <binding>`。绝不携带用户 prompt 或任意 argv。
    static func arguments(
        permissionMode: ClaudePermissionMode,
        mcpConfigPath: String,
        settingsPath: String? = nil,
        nativeVisionReadCapability: ClaudeNativeVisionReadCapability? = nil,
        resumeSessionID: String? = nil,
        systemInstruction: String?,
        conversationOnly: Bool = false
    ) -> [String] {
        var args = baseArguments
        args.append("--permission-mode")
        args.append(permissionMode.rawValue)
        args.append("--setting-sources")
        args.append("project,local")
        args.append("--mcp-config")
        args.append(mcpConfigPath)
        args.append("--strict-mcp-config")
        args.append(contentsOf: (nativeVisionReadCapability == nil || conversationOnly)
            ? ClaudeSessionClient.scopedToolArguments
            : ["--tools", "Read", "--disable-slash-commands"])
        if let settingsPath {
            args.append("--settings")
            args.append(settingsPath)
        }
        if let resumeSessionID {
            args.append("--resume")
            args.append(resumeSessionID)
        }
        if let systemInstruction, !systemInstruction.isEmpty {
            args.append("--append-system-prompt")
            args.append(systemInstruction)
        }
        return args
    }

    private static func productionMCPConfig(_ validated: ValidatedPersistentConfiguration, models: [String: String]) throws -> String {
        guard let settingsPath = validated.settingsPath else { throw ProductionModelError.unavailable }
        let directory = URL(fileURLWithPath: settingsPath).deletingLastPathComponent()
        let attributes = try FileManager.default.attributesOfItem(atPath: directory.path)
        guard attributes[.type] as? FileAttributeType == .typeDirectory,
              (attributes[.posixPermissions] as? NSNumber)?.intValue == 0o700
        else { throw ProductionModelError.unavailable }
        let original = URL(fileURLWithPath: validated.mcpConfigPath)
        let data = try Data(contentsOf: original)
        guard var root = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              var servers = root["mcpServers"] as? [String: Any],
              var engine = servers["montage-engine"] as? [String: Any],
              engine["type"] as? String == "stdio" else { throw ProductionModelError.unavailable }
        var environment = engine["env"] as? [String: String] ?? [:]
        environment["MONTAGE_PRODUCTION_MODEL"] = models["MONTAGE_PRODUCTION_MODEL"]
        environment["MONTAGE_PICTURE_MODEL"] = models["MONTAGE_PICTURE_MODEL"]
        environment.removeValue(forKey: "MONTAGE_PRODUCTION_MODEL_KEY")
        engine["env"] = environment
        servers["montage-engine"] = engine
        root["mcpServers"] = servers
        let output = directory.appendingPathComponent("production-model-mcp.json")
        try JSONSerialization.data(withJSONObject: root).write(to: output, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: output.path)
        return output.path
    }

    /// 官方 user NDJSON 行：`{"type":"user","message":{"role":"user",
    /// "content":[{"type":"text","text":<prompt>}]},"parent_tool_use_id":null}`，
    /// 以 `\n` 结尾（NDJSON 记录必须以换行终止；子进程 readline/NDJSON 读取
    /// 在缺换行时会一直等待，跨轮永久挂起）。顶层 `parent_tool_use_id:null`
    /// 是真实探针成功输入行的精确形状（不依赖 CLI 当前宽松接受缺字段）。
    /// prompt 由 JSONSerialization 安全转义（换行/引号/控制字符），绝不拼入
    /// argv。纯 String 载荷编码不会失败；异常返回空串由调用方 fail-closed
    /// 拒绝。
    static func userMessageJSON(prompt: String) -> String {
        let content: [[String: Any]] = [["type": "text", "text": prompt]]
        let payload: [String: Any] = [
            "type": "user",
            "message": ["role": "user", "content": content],
            "parent_tool_use_id": NSNull(),
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: []) else { return "" }
        return String(decoding: data, as: UTF8.self) + "\n"
    }

    /// fail-closed 配置校验（复用既有 canonicalPath / MCP 校验，不复制逻辑）：
    /// 绝对工作区且存在、绝对可执行文件、MCP 配置位于工作区内且为常规文件。
    static func validate(_ configuration: ClaudePersistentSessionConfiguration) throws -> ValidatedPersistentConfiguration {
        guard configuration.workspaceRoot.hasPrefix("/") else {
            throw ClaudePersistentSessionError.invalidWorkspaceRoot(configuration.workspaceRoot)
        }
        guard let workspaceRoot = ClaudeSessionClient.canonicalPath(configuration.workspaceRoot) else {
            throw ClaudePersistentSessionError.invalidWorkspaceRoot(configuration.workspaceRoot)
        }
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: workspaceRoot, isDirectory: &isDirectory),
              isDirectory.boolValue else {
            throw ClaudePersistentSessionError.invalidWorkspaceRoot(configuration.workspaceRoot)
        }
        guard configuration.executablePath.hasPrefix("/") else {
            throw ClaudePersistentSessionError.invalidExecutable(configuration.executablePath)
        }
        guard FileManager.default.isExecutableFile(atPath: configuration.executablePath) else {
            throw ClaudePersistentSessionError.invalidExecutable(configuration.executablePath)
        }
        let mcpConfigPath: String
        do {
            mcpConfigPath = try ClaudeSessionClient.validateMCPConfigPath(
                configuration.mcpConfigPath,
                workspaceRoot: workspaceRoot
            )
        } catch {
            throw ClaudePersistentSessionError.invalidMCPConfig(configuration.mcpConfigPath)
        }
        let settingsPath: String?
        if let value = configuration.settingsPath {
            guard value.hasPrefix("/"),
                  let attributes = try? FileManager.default.attributesOfItem(atPath: value),
                  attributes[.type] as? FileAttributeType == .typeRegular else {
                throw ClaudePersistentSessionError.invalidSettings(value)
            }
            settingsPath = value
        } else {
            settingsPath = nil
        }
        if let capability = configuration.nativeVisionReadCapability {
            guard capability.workspaceRoot == workspaceRoot,
                  capability.settingsPath == settingsPath,
                  configuration.permissionMode == .manual else {
                throw ClaudePersistentSessionError.invalidSettings(configuration.settingsPath ?? "missing governed Read settings")
            }
        }
        if let resumeSessionID = configuration.resumeSessionID,
           !ClaudeSessionClient.isValidSessionID(resumeSessionID) {
            throw ClaudePersistentSessionError.invalidSessionID
        }
        return ValidatedPersistentConfiguration(
            executablePath: configuration.executablePath,
            workspaceRoot: workspaceRoot,
            mcpConfigPath: mcpConfigPath,
            settingsPath: settingsPath,
            resumeSessionID: configuration.resumeSessionID
        )
    }

    // MARK: - 生命周期

    private func shutdown(turnError: ClaudePersistentSessionError, generation: Int? = nil) {
        lock.lock()
        if let generation, activeTurnGeneration != generation {
            lock.unlock()
            return
        }
        switch lifecycleValue {
        case .idle, .closing:
            lock.unlock()
            return
        case .started:
            lifecycleValue = .closing
            let terminal = takeTerminalTurnLocked()
            lock.unlock()
            terminal.callback?()
            terminal.turn?.finish(throwing: turnError)
        case .closed:
            let running = process?.isRunning ?? false
            lock.unlock()
            if !running { return }
            // 异常存活（如提前关闭 stdout 但未退出）：继续有界终止。
        }
        escalateAndClose()
        lock.lock()
        lifecycleValue = .closed
        lock.unlock()
    }

    /// 协议/进程违规 fail-closed：终止当前轮、记录 terminalFailure、有界终止
    /// 进程并关闭客户端。
    private func failClosed(_ error: ClaudePersistentSessionError, onlyIfTimedOut: Bool = false) {
        lock.lock()
        guard lifecycleValue == .started else {
            lock.unlock()
            return
        }
        if onlyIfTimedOut, activeTurn == nil || requestDeadline?.isExpired() != true {
            lock.unlock()
            return
        }
        lifecycleValue = .closing
        let terminal = takeTerminalTurnLocked()
        terminalFailureValue = error
        lock.unlock()
        // Runtime revocation must run outside the client lock, before stream
        // delivery or process cleanup. Capturing/clearing under lock makes it
        // exactly once even if watcher, reader and cancellation race.
        terminal.callback?()
        terminal.turn?.finish(throwing: error)
        escalateAndClose()
        lock.lock()
        lifecycleValue = .closed
        lock.unlock()
    }

    /// 有界终止：stdin EOF → `eofGrace` 等待 → SIGTERM → `termGrace` → SIGKILL
    /// → `killGrace` 等待。随后 stop 排空任务并 detached 有界回收（绝不永久
    /// 阻塞调用者，也绝不等待调用者自身）。
    private func escalateAndClose() {
        try? stdinWrite?.close()
        var exited = waitForExit(seconds: Self.eofGrace)
        if !exited {
            process?.terminate()
            exited = waitForExit(seconds: Self.termGrace)
        }
        if !exited, let pid = process?.processIdentifier {
            kill(pid, SIGKILL)
            _ = waitForExit(seconds: Self.killGrace)
        }
        stopFlag.set()
        let reader = readerTask
        let stderrDrain = stderrTask
        let watcher = watcherTask
        Task.detached(priority: .utility) { [weak self] in
            _ = await Self.boundedWait(reader, seconds: Self.workerDrainTimeout)
            _ = await Self.boundedWait(stderrDrain, seconds: Self.workerDrainTimeout)
            _ = await Self.boundedWait(watcher, seconds: Self.workerDrainTimeout)
            self?.closeReadHandles()
        }
    }

    /// 轮询等待子进程退出（10ms 间隔），返回是否已退出。
    private func waitForExit(seconds: TimeInterval) -> Bool {
        guard let process else { return true }
        let deadline = Date().addingTimeInterval(seconds)
        while Date() < deadline {
            if !process.isRunning { return true }
            Thread.sleep(forTimeInterval: 0.01)
        }
        return !process.isRunning
    }

    private func spawnWorkers() {
        readerTask = Task.detached(priority: .userInitiated) { [weak self] in
            await ClaudeBlockingWork.run { [weak self] in
                var weakSelf = self
                while let strongSelf = weakSelf {
                    if strongSelf.runReaderStep() { break }
                    weakSelf = self
                }
            }
        }
        stderrTask = Task.detached(priority: .userInitiated) { [weak self] in
            await ClaudeBlockingWork.run { [weak self] in
                var weakSelf = self
                while let strongSelf = weakSelf {
                    if strongSelf.runStderrStep() { break }
                    weakSelf = self
                }
            }
        }
        watcherTask = Task.detached(priority: .userInitiated) { [weak self] in
            await ClaudeBlockingWork.run { [weak self] in
                var weakSelf = self
                while let strongSelf = weakSelf {
                    if strongSelf.runWatcherStep() { break }
                    weakSelf = self
                }
            }
        }
    }

    // MARK: - 事件分派（turn 边界 / fail-closed）

    private func dispatch(_ events: [ClaudeSessionEvent]) {
        for event in events {
            dispatch(event)
        }
    }

    private func dispatch(_ event: ClaudeSessionEvent) {
        lock.lock()
        guard lifecycleValue == .started else {
            lock.unlock()
            return
        }
        if activeTurn != nil, requestDeadline?.isExpired() == true {
            lock.unlock()
            failClosed(.timedOut, onlyIfTimedOut: true)
            return
        }
        requestDeadline?.observe(event)
        if case .sessionStarted(let id) = event {
            if !sessionBound {
                // 首个 init 建立会话绑定（id 可为 nil = 无会话 ID 绑定）；
                // 若恰在当前轮内到达则交付该轮，启动期到达则仅绑定。
                sessionBound = true
                sessionIDValue = id
                if let turn = activeTurn {
                    turn.yield(event)
                }
                lock.unlock()
                return
            }
            // 真实 Claude Code 每个 user 输入轮都会重发 system/init（同一
            // session_id）：同 ID（含双方均 nil）允许并交付当前轮；ID 变化
            // （含 nil↔非空）为 session mismatch，fail closed。
            guard id == sessionIDValue else {
                let bound = sessionIDValue ?? "<nil>"
                let received = id ?? "<nil>"
                lock.unlock()
                failClosed(.protocolViolation(
                    "Claude 子进程会话 ID 不稳定（已绑定 \(bound)，收到 \(received)）"
                ))
                return
            }
            if let turn = activeTurn {
                turn.yield(event)
            }
            lock.unlock()
            return
        }
        guard let turn = activeTurn else {
            // 无活动轮次的迟到事件：跨轮串扰风险，fail closed。
            let label = Self.eventLabel(event)
            lock.unlock()
            failClosed(.protocolViolation("在无活动轮次时收到迟到事件：\(label)"))
            return
        }
        switch event {
        case .completed:
            // result = turn terminal（不表示 process terminal）：进程继续存活。
            turn.yield(event)
            turn.finish()
            activeTurn = nil
            activeTurnWillTerminate = nil
            activeTurnGeneration = nil
            requestDeadline = nil
        case .terminalError(let message):
            let terminal = takeTerminalTurnLocked()
            let error = ClaudePersistentSessionError.processFailed("Claude 报告错误：\(message)")
            lifecycleValue = .closing
            lock.unlock()
            terminal.callback?()
            lock.lock()
            // Reader/watcher may have observed closing while the callback
            // ran. Do not restore a reusable client after its process exited.
            let ended = stdoutEOFReachedValue || !(process?.isRunning ?? false)
            lifecycleValue = ended ? .closing : .started
            if ended { terminalFailureValue = error }
            lock.unlock()
            terminal.turn?.yield(event)
            terminal.turn?.finish(throwing: error)
            if ended {
                escalateAndClose()
                lock.lock()
                lifecycleValue = .closed
                lock.unlock()
            }
            return
        default:
            turn.yield(event)
        }
        lock.unlock()
    }

    private static func eventLabel(_ event: ClaudeSessionEvent) -> String {
        switch event {
        case .sessionStarted: return "init"
        case .textDelta: return "text_delta"
        case .toolStarted: return "tool_start"
        case .toolFinished: return "tool_finish"
        case .retry: return "retry"
        case .diagnostic: return "diagnostic"
        case .terminalError: return "terminal_error"
        case .completed: return "result"
        }
    }

    // MARK: - stdout reader

    /// 单次原始 read（poll 已确认可读后调用）：pipe 上立即返回当前可用字节
    /// （单次 `read(2)`，绝不等待凑满）。不能使用 Foundation
    /// `read(upToCount:)`——当前 macOS 上它会在 pipe 内阻塞直到读满请求长度
    /// 或 EOF，长驻子进程输出小行后仍存活时会永久挂起。返回空 Data 表示
    /// EOF 或错误（fail closed 由调用方处理）；EINTR 内部有界重试。
    private static func readAvailable(_ handle: FileHandle) -> Data {
        let fd = handle.fileDescriptor
        var buffer = [UInt8](repeating: 0, count: readChunkSize)
        while true {
            let count = buffer.withUnsafeMutableBytes { raw -> Int in
                Darwin.read(fd, raw.baseAddress, raw.count)
            }
            if count < 0, errno == EINTR || errno == EAGAIN { continue }
            if count <= 0 { return Data() }
            return Data(buffer.prefix(count))
        }
    }

    /// 单步：poll 一轮 stdout，返回是否结束（EOF/错误/stop）。
    private func runReaderStep() -> Bool {
        if stopFlag.isSet { return true }
        guard let stdoutPipe else { return true }
        let fd = stdoutPipe.fileHandleForReading.fileDescriptor
        var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
        let ready = poll(&pfd, 1, 50)
        if ready < 0 {
            if errno == EINTR { return false }
            finishReading(eof: true)
            return true
        }
        if ready == 0 { return false }
        if (pfd.revents & Int16(POLLIN)) != 0 {
            let chunk = Self.readAvailable(stdoutPipe.fileHandleForReading)
            if chunk.isEmpty {
                finishReading(eof: true)
                return true
            }
            do {
                dispatch(try framer.append(chunk))
            } catch let error as ClaudePersistentSessionError {
                failClosed(error)
                return true
            } catch {
                failClosed(.overflow("stdout 输出行超过 \(ClaudeNDJSONStreamParser.maxLineBytes) 字节上限"))
                return true
            }
        } else {
            // POLLHUP / POLLERR / POLLNVAL：读端无更多数据。
            finishReading(eof: true)
            return true
        }
        return false
    }

    private func finishReading(eof: Bool) {
        guard !stopFlag.isSet else { return }
        do { dispatch(try framer.finish()) }
        catch let error as ClaudePersistentSessionError { failClosed(error); return }
        catch { failClosed(.protocolViolation("MCP 启动目录无法核对")); return }
        lock.lock()
        stdoutEOFReachedValue = true
        lock.unlock()
        handleReaderEOF()
    }

    /// stdout EOF（进程退出或提前关闭）：按退出状态 fail closed 终态化当前轮。
    private func handleReaderEOF() {
        lock.lock()
        guard lifecycleValue == .started else {
            lock.unlock()
            return
        }
        // EOF proves no further turn result can arrive. Revoke immediately,
        // before even the bounded process-status grace wait.
        lifecycleValue = .closing
        let terminal = takeTerminalTurnLocked()
        lock.unlock()
        terminal.callback?()

        let status = pollExitStatus(upTo: Self.exitStatusWait)
        let error = Self.exitError(status: status, turnActive: terminal.turn != nil, stderr: stderrBox.current)
        lock.lock()
        terminalFailureValue = error
        lifecycleValue = .closed
        stopFlag.set()
        lock.unlock()
        terminal.turn?.finish(throwing: error)

        if status == nil {
            // stdout 提前关闭但进程未退出：强制有界终止（无法再获得 result）。
            if let pid = process?.processIdentifier {
                kill(pid, SIGKILL)
                _ = waitForExit(seconds: Self.killGrace)
            }
        }
        closeReadHandles()
    }

    // MARK: - stderr drain

    /// 单步：poll 一轮 stderr；有界尾箱，超限 fail closed。
    private func runStderrStep() -> Bool {
        if stopFlag.isSet { return true }
        guard let stderrPipe else { return true }
        let fd = stderrPipe.fileHandleForReading.fileDescriptor
        var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
        let ready = poll(&pfd, 1, 50)
        if ready < 0 {
            if errno == EINTR { return false }
            return true
        }
        if ready == 0 { return false }
        if (pfd.revents & Int16(POLLIN)) != 0 {
            let chunk = Self.readAvailable(stderrPipe.fileHandleForReading)
            if chunk.isEmpty {
                return true
            }
            let overflow = stderrBox.append(chunk, limit: Self.stderrLimit)
            if overflow, !stderrOverflowReported {
                stderrOverflowReported = true
                failClosed(.overflow("stderr 输出超过 \(Self.stderrLimit) 字节上限"))
            }
        } else {
            return true
        }
        return false
    }

    // MARK: - 退出监视（有界兜底终态化）

    /// 单步：轮询进程退出；退出后给 reader 有界时间排空并 EOF，然后兜底终态化。
    private func runWatcherStep() -> Bool {
        if stopFlag.isSet { return true }
        failClosed(.timedOut, onlyIfTimedOut: true)
        if stopFlag.isSet { return true }
        guard let process else { return true }
        if !process.isRunning {
            let deadline = Date().addingTimeInterval(Self.exitEOFGrace)
            while Date() < deadline, !stdoutEOFReached, !stopFlag.isSet {
                Thread.sleep(forTimeInterval: 0.02)
            }
            handleProcessExit()
            return true
        }
        Thread.sleep(forTimeInterval: 0.025)
        return false
    }

    private var stdoutEOFReached: Bool {
        lock.lock()
        defer { lock.unlock() }
        return stdoutEOFReachedValue
    }

    /// 进程退出兜底（reader 未能在宽限内 EOF 时，如孙进程持有 pipe 写端）：
    /// 按退出状态 fail closed 终态化。
    private func handleProcessExit() {
        lock.lock()
        guard lifecycleValue == .started else {
            lock.unlock()
            return
        }
        let status = decodeExitStatus()
        let error = Self.exitError(status: status, turnActive: activeTurn != nil, stderr: stderrBox.current)
        let terminal = takeTerminalTurnLocked()
        terminalFailureValue = error
        lifecycleValue = .closing
        stopFlag.set()
        lock.unlock()
        terminal.callback?()
        lock.lock()
        lifecycleValue = .closed
        lock.unlock()
        terminal.turn?.finish(throwing: error)
        closeReadHandles()
    }

    // MARK: - 退出状态

    /// 在 `upTo` 秒内轮询子进程退出，返回解码状态；超时且仍存活返回 nil。
    private func pollExitStatus(upTo: TimeInterval) -> ChildExitStatus? {
        guard let process else { return nil }
        let deadline = Date().addingTimeInterval(upTo)
        while Date() < deadline {
            if !process.isRunning { return decodeExitStatus() }
            Thread.sleep(forTimeInterval: 0.01)
        }
        return process.isRunning ? nil : decodeExitStatus()
    }

    /// 非 reap 状态查询：waitid(P_PID, WEXITED|WNOWAIT|WNOHANG) 优先；已被
    /// Foundation reap（ECHILD）时回退 Foundation 值（此时必已设置）。
    private func decodeExitStatus() -> ChildExitStatus? {
        guard let process else { return nil }
        var info = siginfo_t()
        let result = waitid(P_PID, id_t(process.processIdentifier), &info, WEXITED | WNOWAIT | WNOHANG)
        if result == 0, info.si_pid == process.processIdentifier {
            switch info.si_code {
            case CLD_EXITED:
                return ChildExitStatus(reason: .exit, code: info.si_status)
            case CLD_KILLED, CLD_DUMPED:
                return ChildExitStatus(reason: .signal, code: info.si_status)
            default:
                return nil
            }
        }
        guard !process.isRunning else { return nil }
        return ChildExitStatus(
            reason: process.terminationReason == .exit ? .exit : .signal,
            code: process.terminationStatus
        )
    }

    /// 退出错误映射：有活动轮次时退出码 0 → resultMissing，其余 → processFailed
    /// （携带退出状态 + stderr 有界尾部）；无活动轮次（意外退出）→ processFailed。
    private static func exitError(status: ChildExitStatus?, turnActive: Bool, stderr: Data) -> ClaudePersistentSessionError {
        if turnActive {
            if status?.reason == .exit && status?.code == 0 {
                return .resultMissing
            }
            return .processFailed(failureMessage(status: status, stderr: stderr))
        }
        return .processFailed("Claude 子进程意外退出（\(failureMessage(status: status, stderr: stderr))）")
    }

    private static func failureMessage(status: ChildExitStatus?, stderr: Data) -> String {
        let head: String
        if let status {
            switch status.reason {
            case .exit: head = "退出码 \(status.code)"
            case .signal: head = "被信号 \(status.code) 终止"
            }
        } else {
            head = "退出状态未知"
        }
        let suffix = stderrSuffix(stderr)
        return suffix.isEmpty ? head : head + suffix
    }

    private static func stderrSuffix(_ data: Data) -> String {
        // 有界截断可能落在多字节 UTF-8 字符中间；lossy 解码保证错误信息仍可显示。
        let raw = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty else { return "" }
        let detail = raw.count > 4096 ? String(raw.prefix(4096)) + "…（stderr 已截断，共 \(raw.count) 字符）" : raw
        return "：\(detail)"
    }

    // MARK: - 工具

    /// Caller holds lock. Never execute external callbacks while holding it.
    private func takeTerminalTurnLocked() -> (
        turn: AsyncThrowingStream<ClaudeSessionEvent, Error>.Continuation?,
        callback: (@Sendable () -> Void)?
    ) {
        let result = (activeTurn, activeTurnWillTerminate)
        activeTurn = nil
        activeTurnWillTerminate = nil
        activeTurnGeneration = nil
        requestDeadline = nil
        return result
    }

    private func clearReservedTurn(generation: Int) {
        lock.lock()
        guard lifecycleValue == .started, activeTurnGeneration == generation else {
            lock.unlock()
            return
        }
        let terminal = takeTerminalTurnLocked()
        lock.unlock()
        terminal.callback?()
    }

    private func closeReadHandles() {
        lock.lock()
        let already = readHandlesClosed
        readHandlesClosed = true
        lock.unlock()
        guard !already else { return }
        try? stdoutPipe?.fileHandleForReading.close()
        try? stderrPipe?.fileHandleForReading.close()
    }

    /// 有界等待排空任务完成；超时返回 false（异常存活时避免永久卡死）。
    private static func boundedWait(_ task: Task<Void, Never>?, seconds: TimeInterval) async -> Bool {
        guard let task else { return true }
        let runner = Task.detached {
            let (stream, continuation) = AsyncStream<Bool>.makeStream()
            let waiter = Task.detached {
                await task.value
                continuation.yield(true)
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
}

// MARK: - 内部状态类型

private enum PersistentLifecycle: Equatable {
    case idle
    case started
    case closing
    case closed
}

private struct ChildExitStatus: Equatable {
    enum Reason: Equatable {
        case exit
        case signal
    }

    let reason: Reason
    let code: Int32
}

/// 行帧：按 0x0A 切行（UTF-8 安全），跨块保留半行；行→事件映射复用既有
/// `ClaudeNDJSONStreamParser.parseLine`（同一协议真值）。超长行抛错（fail
/// closed，不同于旧 parser 的丢弃语义）；EOF 时 flush 半行（允许末行无换行，
/// 但半行不完整 JSON 会以 malformed diagnostic + 结果缺失 fail closed）。
private final class PersistentOutputFramer: @unchecked Sendable {
    private var buffer = Data()
    private var runningToolNames: [String: String] = [:]
    private let requireMCPReadiness: Bool
    private var ready = false

    init(requireMCPReadiness: Bool = false) { self.requireMCPReadiness = requireMCPReadiness }

    func append(_ chunk: Data) throws -> [ClaudeSessionEvent] {
        buffer.append(chunk)
        var events: [ClaudeSessionEvent] = []
        while let newline = buffer.firstIndex(of: 0x0A) {
            let line = buffer.subdata(in: buffer.startIndex..<newline)
            buffer.removeSubrange(buffer.startIndex...newline)
            events.append(contentsOf: try eventsForLine(line))
        }
        if buffer.count > ClaudeNDJSONStreamParser.maxLineBytes {
            throw PersistentFramingError.lineTooLong
        }
        return events
    }

    func finish() throws -> [ClaudeSessionEvent] {
        guard !buffer.isEmpty else { return [] }
        let line = buffer
        buffer.removeAll()
        return try eventsForLine(line)
    }

    private func eventsForLine(_ line: Data) throws -> [ClaudeSessionEvent] {
        if requireMCPReadiness, try ClaudeMCPReadiness.validateInitialization(line) { ready = true }
        guard !line.isEmpty else { return [] }
        guard let text = String(data: line, encoding: .utf8) else {
            return [.diagnostic("忽略非 UTF-8 输出行")]
        }
        let normalized = text.hasSuffix("\r") ? String(text.dropLast()) : text
        switch ClaudeNDJSONStreamParser.parseLine(normalized, runningToolNames: &runningToolNames) {
        case .event(let event):
            if requireMCPReadiness && !ready { throw ClaudePersistentSessionError.protocolViolation("MCP 目录就绪前收到轮次事件，本轮已停止") }
            return [event]
        case .events(let events):
            if requireMCPReadiness && !ready { throw ClaudePersistentSessionError.protocolViolation("MCP 目录就绪前收到工具事件，本轮已停止") }
            return events
        case .ignored:
            return []
        case .malformed:
            return [.diagnostic("忽略无法解析的 NDJSON 行")]
        }
    }
}

private enum PersistentFramingError: Error {
    case lineTooLong
}

/// 排空停止标志（有界轮询退出用，避免后台读取任务泄漏）。
private final class PersistentStopFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var value = false

    func set() {
        lock.lock()
        defer { lock.unlock() }
        value = true
    }

    var isSet: Bool {
        lock.lock()
        defer { lock.unlock() }
        return value
    }
}

/// stderr 有界尾箱：只保留最后 `limit` 字节；`append` 返回是否超限（fail closed）。
private final class StderrTailBox: @unchecked Sendable {
    private let lock = NSLock()
    private var value = Data()

    func append(_ chunk: Data, limit: Int) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        let overflow = value.count + chunk.count > limit
        value.append(chunk)
        if value.count > limit {
            value.removeFirst(value.count - limit)
        }
        return overflow
    }

    var current: Data {
        lock.lock()
        defer { lock.unlock() }
        return value
    }
}
