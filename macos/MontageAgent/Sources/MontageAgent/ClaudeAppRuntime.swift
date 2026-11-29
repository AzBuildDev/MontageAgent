import Combine
import Foundation

/// Issued only alongside the runtime's governed Read hook and validated opt-in.
struct ClaudeNativeVisionReadCapability: Equatable {
    let workspaceRoot: String
    let settingsPath: String

    fileprivate init(nativeVision: ClaudeNativeVisionConfiguration, settingsPath: String) {
        self.workspaceRoot = ClaudeSessionClient.canonicalPath(nativeVision.workspaceRoot) ?? nativeVision.workspaceRoot
        self.settingsPath = settingsPath
    }
}

enum Phase18AReservationGuard: Equatable {
    case bootstrap
    case assembly
    case candidateReview
    case phase18B

    var displayName: String {
        switch self {
        case .bootstrap: return "Phase18A 副本"
        case .assembly: return "Phase18A 成片"
        case .candidateReview: return "候选审核"
        case .phase18B: return "Phase18B 收尾"
        }
    }
}

/// 需要用户确认的一次工具调用。请求 UUID 已经与 Bridge 内存中的精确输入绑定，
/// 因此这里不再额外计算或展示输入哈希。
struct ClaudePermissionApproval: Identifiable, Equatable {
    let id: UUID
    let toolName: String
    let action: String?
    let target: String?
    let summary: String
    let inputPreview: String
    let receivedAt: Date
    let deadline: Date
    let phase18ASequence: Int?
    let phase18ATotalSteps: Int?
    let phase18AGuard: Phase18AReservationGuard?
    fileprivate let trustBinding: String
    fileprivate var selectedGeneration: UInt64 = 0
}

/// 生产 App 的 Claude 运行时：一个持续的 stream-json 进程、一个 loopback
/// PreToolUse permission bridge，以及供 SwiftUI 展示的“允许一次/拒绝”队列。
///
/// 普通纯读由风险策略自动放行；会修改 Resolve、运行清单或产出文件的动作进入
/// 用户审批；未知工具/动作直接拒绝。上下文变化时重启 Claude 进程并用已有
/// session id 恢复对话，不在主线程等待子进程退出。
final class ClaudeAppRuntime: ObservableObject, ClaudeSessionRunning, @unchecked Sendable {
    @Published private(set) var pendingApprovals: [ClaudePermissionApproval] = []
    @Published private(set) var permissionStatus = "权限桥未启动"
    @Published private(set) var phase18AExecutionStatus = "Phase18A 执行守卫：未加载 live handoff"
    @Published private(set) var phase18AAssemblyCompletion: Phase18AAssemblyExecution?
    @Published private(set) var phase18ABootstrapStatus = "Phase18A 副本守卫：未加载 bootstrap handoff"
    @Published private(set) var phase18ABootstrapCompletion: Phase18ABootstrapCompletion?
    @Published private(set) var candidateReviewStatus = "候选审核守卫：未加载 handoff"
    @Published private(set) var candidateReviewCompletion: CandidateReviewCompletion?
    @Published private(set) var phase18BStatus = "Phase18B 执行守卫：未加载 handoff"
    @Published private(set) var phase18BCompletion: Phase18BExecutionLog?

    private let lock = NSLock()
    private let lifecycleQueue = DispatchQueue(label: "MontageAgent.ClaudeAppRuntime.lifecycle")
    private let requestTimeoutPolicy: ClaudeRequestTimeoutPolicy
    private var desiredConfiguration: ClaudeSessionConfiguration
    private var infrastructureConfiguration: ClaudeSessionConfiguration?
    private var client: ClaudePersistentSessionClient?
    private var bridge: ClaudePermissionBridge?
    private var bridgeSubscription: AnyCancellable?
    private var phase18AHandoffSubscription: AnyCancellable?
    private var phase18AAssemblyCompletionHandler: (@Sendable (Phase18AAssemblyExecution) -> Void)?
    private var phase18ABootstrapSubscription: AnyCancellable?
    private var phase18ABootstrapCompletionHandler: (@Sendable (Phase18ABootstrapCompletion) -> Void)?
    private var candidateReviewSubscription: AnyCancellable?
    private var selectedOpenMontageSubscription: AnyCancellable?
    private var liveSelectedOpenMontage: MontageSelectedOpenMontageContext?
    private var selectedOpenMontageGeneration: UInt64 = 0
    private var selectedOpenMontageReady = false
    private var selectedReadinessSubscription: AnyCancellable?
    private var selectedReadbackHandler: (@MainActor @Sendable () async -> Bool)?
    // Main-queue-only admission bookkeeping; it is not an authorization cache.
    private var selectedReadbackTask: Task<Void, Never>?
    private var selectedReadbackToken: UUID?
    private var selectedAdmittedRequests: Set<UUID> = []
    private var candidateReviewCompletionHandler: (@Sendable (CandidateReviewCompletion) -> Void)?
    private var phase18BSubscription: AnyCancellable?
    private var phase18BCompletionHandler: (@Sendable (Phase18BExecutionLog) -> Void)?
    private var settingsDirectory: URL?
    private var settingsPath: String?
    private var nativeVisionReadCapability: ClaudeNativeVisionReadCapability?
    private var activeOperationID: UUID?
    private var activeTurn: ClaudePersistentTurnHandle?
    private var cancelledOperations: Set<UUID> = []
    private var trustBinding = UUID().uuidString
    private var executionBinding = RuntimeExecutionBinding(
        runID: nil,
        nextAction: nil,
        approvalGate: nil,
        phase18AExecutionRunID: nil,
        phase18ABootstrapRunID: nil,
        phase18ABootstrapKind: nil,
        candidateReviewRunID: nil,
        candidateReviewKind: nil,
        phase18BRunID: nil,
        phase18BKind: nil
    )
    private var phase18AExecutionGuard = Phase18AExecutionGuard()
    private var phase18ABootstrapExecutionGuard = Phase18ABootstrapExecutionGuard()
    private var candidateReviewExecutionGuard = CandidateReviewExecutionGuard()
    private var phase18BExecutionGuard = Phase18BExecutionGuard()
    private var conversationOnly = false

    init(configuration: ClaudeSessionConfiguration = ClaudeSessionConfiguration(),
         requestTimeoutPolicy: ClaudeRequestTimeoutPolicy = .production) {
        desiredConfiguration = configuration
        self.requestTimeoutPolicy = requestTimeoutPolicy
    }

    deinit {
        let resources = detachAllResources()
        resources.client?.close()
        resources.bridge?.shutdown()
        if let directory = resources.settingsDirectory {
            try? FileManager.default.removeItem(at: directory)
        }
    }

    /// Composition 在每轮发送前写入 AppModel 当前 workspace 配置。真正的切换
    /// 在后台执行，避免编辑设置时阻塞界面。
    func configure(_ configuration: ClaudeSessionConfiguration) {
        lock.lock()
        desiredConfiguration = configuration
        lock.unlock()
    }

    /// AppModel 的 canonical live handoff publisher 是唯一配置入口。相同
    /// handoff 不重置进度；切换/清除会立即撤销旧 permission binding。
    func bindPhase18ALiveHandoff(_ publisher: AnyPublisher<Phase18ALiveHandoff?, Never>) {
        let subscription = publisher.sink { [weak self] handoff in
            self?.configurePhase18ALiveHandoff(handoff)
        }
        lock.lock()
        phase18AHandoffSubscription = subscription
        lock.unlock()
    }

    func onPhase18AAssemblyCompletion(
        _ handler: @escaping @Sendable (Phase18AAssemblyExecution) -> Void
    ) {
        lock.lock()
        phase18AAssemblyCompletionHandler = handler
        lock.unlock()
    }

    /// AppModel 的 bootstrap/duplicate directive 是建立 Resolve 副本的唯一入口。
    /// 同一 directive 保留进度；任何切换都会撤销旧审批，并要求下一轮重新注入。
    func bindPhase18ABootstrapDirective(_ publisher: AnyPublisher<Phase18ABootstrapDirective?, Never>) {
        let subscription = publisher.sink { [weak self] directive in
            self?.configurePhase18ABootstrapDirective(directive)
        }
        lock.lock()
        phase18ABootstrapSubscription = subscription
        lock.unlock()
    }

    func onPhase18ABootstrapCompletion(
        _ handler: @escaping @Sendable (Phase18ABootstrapCompletion) -> Void
    ) {
        lock.lock()
        phase18ABootstrapCompletionHandler = handler
        lock.unlock()
    }

    func onSelectedOpenMontageReadback(_ handler: @escaping @MainActor @Sendable () async -> Bool) {
        lock.lock(); selectedReadbackHandler = handler; lock.unlock()
    }

    private var liveLocalSource: MontageLocalSourceBinding?
    private var localSourceSubscription: AnyCancellable?

    func bindLocalProductionSource(_ publisher: AnyPublisher<MontageLocalSourceBinding?, Never>) {
        let subscription = publisher.removeDuplicates().sink { [weak self] source in
            guard let self else { return }
            self.lock.lock()
            let changed = self.liveLocalSource != source
            self.liveLocalSource = source
            self.lock.unlock()
            if changed { self.rotateTrustBinding(reason: "本地素材来源已变化") }
        }
        lock.lock(); localSourceSubscription = subscription; lock.unlock()
    }

    static func localSourceMatches(toolName: String, input: [String: Any], source: MontageLocalSourceBinding?) -> Bool {
        let search = "mcp__montage-engine__montage_search_local_semantic_index"
        let prepare = "mcp__montage-engine__montage_prepare_openmontage_edit"
        if toolName == search {
            guard let source else { return false }
            return input["database_path"] as? String == source.databasePath
                && input["contract_path"] as? String == source.contractPath
                && input["media_root"] as? String == source.mediaRoot
        }
        if toolName == prepare, source != nil || input["local_idea_choices_json"] != nil {
            guard let source, let text = input["local_idea_choices_json"] as? String,
                  let data = text.data(using: .utf8),
                  let choices = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return false }
            return choices["database_sha256"] as? String == source.databaseSHA256
                && choices["contract_sha256"] as? String == source.contractSHA256
                && choices["media_root"] as? String == source.mediaRoot
                && ["project_json", "project_path", "idea_choices_json", "reference_choices_json"].allSatisfy { input[$0] == nil }
        }
        return true
    }

    func bindSelectedOpenMontageReadiness(_ publisher: AnyPublisher<Bool, Never>) {
        let subscription = publisher.removeDuplicates().sink { [weak self] ready in
            guard let self else { return }
            self.lock.lock(); self.selectedOpenMontageReady = ready; self.lock.unlock()
        }
        lock.lock(); selectedReadinessSubscription = subscription; lock.unlock()
    }

    func bindSelectedOpenMontageContext(_ publisher: AnyPublisher<MontageSelectedOpenMontageContext?, Never>) {
        let subscription = publisher.removeDuplicates().sink { [weak self] context in
            guard let self else { return }
            self.lock.lock()
            let changed = self.liveSelectedOpenMontage != context
            self.liveSelectedOpenMontage = context
            if changed { self.selectedOpenMontageGeneration &+= 1 }
            let currentBridge = self.bridge
            self.lock.unlock()
            guard changed else { return }
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                let generation = self.currentSelectedGeneration()
                let stale = self.pendingApprovals.filter {
                    Self.isSelectedOpenMontageTool($0.toolName) && $0.selectedGeneration != generation
                }
                for approval in stale {
                    _ = currentBridge?.respond(id: approval.id,
                        decision: .deny(message: "当前制作任务或回执已变化，请按最新任务继续"),
                        expectedTrustBinding: approval.trustBinding)
                }
                let ids = Set(stale.map(\.id))
                self.pendingApprovals.removeAll { ids.contains($0.id) }
            }
        }
        lock.lock(); selectedOpenMontageSubscription = subscription; lock.unlock()
    }

    static func isSelectedOpenMontageTool(_ toolName: String) -> Bool {
        let boundTools: Set<String> = [
            "execute_openmontage_edit", "prepare_openmontage_style", "execute_openmontage_style",
            "create_openmontage_capture_continuation",
            "inspect_openmontage_picture", "prepare_openmontage_music", "apply_openmontage_music",
            "render_openmontage_final", "reinspect_openmontage_final", "reinspect_openmontage_music", "reconcile_openmontage_music", "reconcile_openmontage_delivery_settings", "reconcile_openmontage_delivery_start", "reconcile_openmontage_completed_delivery", "inspect_openmontage_source_color",
            "prepare_openmontage_source_color", "execute_openmontage_source_color"
        ]
        let prefix = "mcp__montage-engine__montage_"
        return toolName.hasPrefix(prefix) && boundTools.contains(String(toolName.dropFirst(prefix.count)))
    }

    static func selectedOpenMontageMatches(
        toolName: String, input: [String: Any], selected: MontageSelectedOpenMontageContext?
    ) -> Bool {
        guard isSelectedOpenMontageTool(toolName) else { return true }
        guard let selected,
              input["plan_path"] as? String == selected.planPath,
              input["plan_sha256"] as? String == selected.planSHA256 else { return false }
        if toolName == "mcp__montage-engine__montage_reconcile_openmontage_completed_delivery" {
            guard selected.stages["final"] == "completed_delivery_recovery_required" else { return false }
        }
        if toolName == "mcp__montage-engine__montage_reconcile_openmontage_delivery_start" {
            guard selected.stages["final"] == "delivery_start_recovery_required" else { return false }
        }
        if toolName == "mcp__montage-engine__montage_reconcile_openmontage_delivery_settings" {
            guard selected.stages["final"] == "delivery_settings_recovery_required" else { return false }
        }
        if toolName == "mcp__montage-engine__montage_reconcile_openmontage_music" {
            guard ["required", "ready_to_publish", "publication_pending"].contains(selected.stages["music_reconciliation"] ?? ""),
                  selected.stages["music_apply"] == "official_music_requires_inspection" else { return false }
        }
        for key in ["music_receipt_path", "render_receipt_path", "inspection_receipt_path",
                    "prepared_receipt_path", "style_receipt_path"] where input[key] != nil {
            guard let expected = selected.receipts[key], input[key] as? String == expected else { return false }
        }
        return true
    }

    private func matchesSelectedOpenMontage(toolName: String, input: [String: Any]) -> Bool {
        lock.lock()
        let selected = liveSelectedOpenMontage
        let ready = selectedOpenMontageReady
        let source = liveLocalSource
        lock.unlock()
        guard Self.localSourceMatches(toolName: toolName, input: input, source: source) else { return false }
        if Self.isSelectedOpenMontageTool(toolName), !ready { return false }
        return Self.selectedOpenMontageMatches(toolName: toolName, input: input, selected: selected)
    }

    func bindCandidateReviewDirective(_ publisher: AnyPublisher<CandidateReviewDirective?, Never>) {
        let subscription = publisher.sink { [weak self] directive in
            self?.configureCandidateReviewDirective(directive)
        }
        lock.lock()
        candidateReviewSubscription = subscription
        lock.unlock()
    }

    func onCandidateReviewCompletion(
        _ handler: @escaping @Sendable (CandidateReviewCompletion) -> Void
    ) {
        lock.lock()
        candidateReviewCompletionHandler = handler
        lock.unlock()
    }

    func bindPhase18BDirective(_ publisher: AnyPublisher<Phase18BExecutionDirective?, Never>) {
        let subscription = publisher.sink { [weak self] directive in
            self?.configurePhase18BDirective(directive)
        }
        lock.lock()
        phase18BSubscription = subscription
        lock.unlock()
    }

    func onPhase18BCompletion(
        _ handler: @escaping @Sendable (Phase18BExecutionLog) -> Void
    ) {
        lock.lock()
        phase18BCompletionHandler = handler
        lock.unlock()
    }

    private func configurePhase18ALiveHandoff(_ handoff: Phase18ALiveHandoff?) {
        lock.lock()
        let changed = phase18AExecutionGuard.configure(handoff)
        let status = phase18AExecutionGuard.statusText
        let currentBridge = bridge
        if changed { trustBinding = UUID().uuidString }
        lock.unlock()

        guard changed else {
            publishPhase18AExecutionStatus(status)
            return
        }
        currentBridge?.invalidatePending(reason: "Phase18A live handoff 已变化")
        DispatchQueue.main.async { [weak self] in
            self?.pendingApprovals.removeAll()
            self?.phase18AAssemblyCompletion = nil
            self?.phase18AExecutionStatus = status
        }
    }

    private func configurePhase18ABootstrapDirective(_ directive: Phase18ABootstrapDirective?) {
        lock.lock()
        let changed = phase18ABootstrapExecutionGuard.configure(directive)
        let status = phase18ABootstrapExecutionGuard.statusText
        let currentBridge = bridge
        if changed { trustBinding = UUID().uuidString }
        lock.unlock()

        guard changed else {
            publishPhase18ABootstrapStatus(status)
            return
        }
        currentBridge?.invalidatePending(reason: "Phase18A bootstrap/duplicate handoff 已变化")
        DispatchQueue.main.async { [weak self] in
            self?.pendingApprovals.removeAll()
            self?.phase18ABootstrapCompletion = nil
            self?.phase18ABootstrapStatus = status
        }
    }

    private func configureCandidateReviewDirective(_ directive: CandidateReviewDirective?) {
        lock.lock()
        let changed = candidateReviewExecutionGuard.configure(directive)
        let status = candidateReviewExecutionGuard.statusText
        let currentBridge = bridge
        if changed { trustBinding = UUID().uuidString }
        lock.unlock()

        guard changed else {
            publishCandidateReviewStatus(status)
            return
        }
        currentBridge?.invalidatePending(reason: "候选审核 handoff 已变化")
        DispatchQueue.main.async { [weak self] in
            self?.pendingApprovals.removeAll()
            self?.candidateReviewCompletion = nil
            self?.candidateReviewStatus = status
        }
    }

    private func configurePhase18BDirective(_ directive: Phase18BExecutionDirective?) {
        lock.lock()
        let changed = phase18BExecutionGuard.configure(directive)
        let status = phase18BExecutionGuard.statusText
        let currentBridge = bridge
        if changed { trustBinding = UUID().uuidString }
        lock.unlock()

        guard changed else {
            publishPhase18BStatus(status)
            return
        }
        currentBridge?.invalidatePending(reason: "Phase18B handoff 已变化")
        DispatchQueue.main.async { [weak self] in
            self?.pendingApprovals.removeAll()
            self?.phase18BCompletion = nil
            self?.phase18BStatus = status
        }
    }

    func start(
        prompt: String,
        montageContextJSON: String,
        resumeSessionID: String?
    ) throws -> ClaudeRunHandle {
        lock.lock()
        let configuration = desiredConfiguration
        let handoff = phase18AExecutionGuard.handoff
        let bootstrapDirective = phase18ABootstrapExecutionGuard.directive
        let candidateReviewDirective = candidateReviewExecutionGuard.directive
        let phase18BDirective = phase18BExecutionGuard.directive
        guard activeOperationID == nil else {
            lock.unlock()
            throw ClaudePersistentSessionError.turnInFlight
        }
        lock.unlock()

        // 保持 ChatModel 的既有契约：明显配置/上下文错误在追加消息前同步返回。
        let validated = try ClaudeSessionClient.validate(
            prompt: prompt,
            configuration: configuration,
            resumeSessionID: resumeSessionID
        )
        let baseContext = try ClaudeSessionClient.validateMontageContextJSON(
            montageContextJSON,
            expectedWorkspaceRoot: validated.workspaceRoot
        )
        let runtimeContext = try Self.contextByAttachingPhase18AHandoff(
            baseContext,
            handoff: handoff,
            bootstrapDirective: bootstrapDirective,
            candidateReviewDirective: candidateReviewDirective,
            phase18BDirective: phase18BDirective
        )
        let context = try ClaudeSessionClient.validateMontageContextJSON(
            runtimeContext,
            expectedWorkspaceRoot: validated.workspaceRoot
        )

        let operationID = UUID()
        lock.lock()
        guard activeOperationID == nil else {
            lock.unlock()
            throw ClaudePersistentSessionError.turnInFlight
        }
        activeOperationID = operationID
        lock.unlock()

        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream(
            bufferingPolicy: .unbounded
        )
        Task.detached(priority: .userInitiated) { [weak self] in
            guard let self else {
                continuation.finish(throwing: ClaudePersistentSessionError.closed)
                return
            }
            await self.executeTurn(
                operationID: operationID,
                prompt: validated.prompt,
                contextJSON: context,
                resumeSessionID: resumeSessionID,
                configuration: ClaudeSessionConfiguration(
                    executablePath: configuration.executablePath,
                    workspaceRoot: validated.workspaceRoot,
                    mcpConfigPath: validated.mcpConfigPath,
                    productionModel: configuration.productionModel, pictureModel: configuration.pictureModel
                ),
                continuation: continuation
            )
        }
        return ClaudeRunHandle(events: stream) { [weak self] in
            self?.cancel(operationID: operationID)
        }
    }

    /// 新对话时关闭旧 Claude 进程；权限 bridge 可在下一轮按需重建。
    func resetSession() {
        lock.lock()
        if let operationID = activeOperationID {
            cancelledOperations.insert(operationID)
        }
        let turn = activeTurn
        activeOperationID = nil
        activeTurn = nil
        trustBinding = UUID().uuidString
        let retiringBridge = bridge
        lifecycleQueue.async { [weak self] in
            retiringBridge?.invalidatePending(reason: "会话已重置")
            turn?.cancel()
            self?.shutdownRuntime()
        }
        lock.unlock()
        retiringBridge?.invalidatePending(reason: "会话已重置")
    }

    /// Close only our idle conversation infrastructure before dependency setup.
    /// Keep the visible chat/history; the next turn recreates its local runtime.
    func suspendForRuntimeSetup() async -> Bool {
        await withCheckedContinuation { continuation in
            lifecycleQueue.async { [weak self] in
                guard let self else { continuation.resume(returning: false); return }
                self.lock.lock()
                let busy = self.activeOperationID != nil || self.activeTurn != nil
                self.lock.unlock()
                guard !busy else { continuation.resume(returning: false); return }
                self.shutdownRuntime()
                continuation.resume(returning: true)
            }
        }
    }

    func allowOnce(_ id: UUID) {
        guard let approval = approval(id) else { return }
        let bridge = currentBridge()
        if Self.isSelectedOpenMontageTool(approval.toolName) {
            lock.lock()
            let ready = selectedOpenMontageReady
            let generation = selectedOpenMontageGeneration
            lock.unlock()
            guard ready else { return }
            guard approval.selectedGeneration == generation,
                  let request = bridge?.pendingRequests.first(where: { $0.id == id }),
                  let data = request.toolInputCanonicalJSON.data(using: .utf8),
                  let input = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                  matchesSelectedOpenMontage(toolName: approval.toolName, input: input) else {
                _ = bridge?.respond(id: id, decision: .deny(message: "当前任务批准已失效"), expectedTrustBinding: approval.trustBinding)
                removeApproval(id)
                return
            }
        }
        if let guardKind = approval.phase18AGuard,
           !authorizePhase18AReservation(id, guardKind: guardKind) {
            _ = bridge?.respond(
                id: id,
                decision: .deny(message: "Phase18A 步骤绑定已失效"),
                expectedTrustBinding: approval.trustBinding
            )
            removeApproval(id)
            return
        }
        if bridge?.respond(id: id, decision: .allow, expectedTrustBinding: approval.trustBinding) == true {
            removeApproval(id)
        } else if let guardKind = approval.phase18AGuard {
            cancelPhase18AReservation(id, guardKind: guardKind)
        }
    }

    func deny(_ id: UUID) {
        guard let approval = approval(id) else { return }
        if let guardKind = approval.phase18AGuard {
            cancelPhase18AReservation(id, guardKind: guardKind)
        }
        let bridge = currentBridge()
        if bridge?.respond(
            id: id,
            decision: .deny(message: "用户拒绝了这次工具调用"),
            expectedTrustBinding: approval.trustBinding
        ) == true {
            removeApproval(id)
        }
    }

    // MARK: - Turn execution

    private func executeTurn(
        operationID: UUID,
        prompt: String,
        contextJSON: String,
        resumeSessionID: String?,
        configuration: ClaudeSessionConfiguration,
        continuation: AsyncThrowingStream<ClaudeSessionEvent, Error>.Continuation
    ) async {
        do {
            try throwIfCancelled(operationID)
            let persistent = try lifecycleQueue.sync {
                try throwIfCancelled(operationID)
                return try prepareClient(
                    configuration: configuration,
                    contextJSON: contextJSON,
                    resumeSessionID: resumeSessionID
                )
            }
            try throwIfCancelled(operationID)
            let turn = try persistent.sendTurn(prompt: prompt, contextJSON: contextJSON,
                willTerminate: { [weak self] in self?.revokePermissionAuthority(operationID: operationID) })
            setActiveTurn(turn, operationID: operationID)

            for try await event in turn.events {
                try throwIfCancelled(operationID)
                continuation.yield(handlePhase18AToolEvent(event))
            }
            continuation.finish()
        } catch {
            // Retire permission authority before reporting a timeout/failure.
            // Cancellation is generation checked, so a late old turn cannot
            // revoke approvals belonging to its replacement.
            cancel(operationID: operationID)
            continuation.finish(throwing: error)
        }
        finishOperation(operationID)
    }

    private func prepareClient(
        configuration: ClaudeSessionConfiguration,
        contextJSON: String,
        resumeSessionID: String?
    ) throws -> ClaudePersistentSessionClient {
        let nextExecutionBinding = Self.executionBinding(from: contextJSON)
        let infrastructureChanged: Bool
        lock.lock()
        infrastructureChanged = infrastructureConfiguration != configuration
        let existing = client
        lock.unlock()

        if infrastructureChanged {
            shutdownRuntime()
        } else if let existing, existing.boundContextJSON != contextJSON || existing.isClosed {
            replaceClient(nil)
            existing.close()
            rotateTrustBinding(reason: "制作上下文已变化")
        }

        lock.lock()
        executionBinding = nextExecutionBinding
        conversationOnly = ClaudeSessionClient.isConversationContextJSON(contextJSON)
        lock.unlock()

        lock.lock()
        if let current = client, !current.isClosed {
            lock.unlock()
            return current
        }
        lock.unlock()

        let runtimeSettingsPath = try prepareInfrastructure(configuration: configuration)
        lock.lock()
        let readCapability = nativeVisionReadCapability
        lock.unlock()
        let persistent = ClaudePersistentSessionClient(configuration: ClaudePersistentSessionConfiguration(
            executablePath: configuration.executablePath,
            workspaceRoot: configuration.workspaceRoot,
            mcpConfigPath: configuration.mcpConfigPath,
            settingsPath: runtimeSettingsPath,
            nativeVisionReadCapability: readCapability,
            resumeSessionID: resumeSessionID,
            permissionMode: .manual,
            requiresMCPReadiness: true,
            productionModel: configuration.productionModel, pictureModel: configuration.pictureModel
        ), timeoutPolicy: requestTimeoutPolicy)
        try persistent.start(contextJSON: contextJSON)
        replaceClient(persistent)
        return persistent
    }

    /// Called synchronously by the exact client turn before error delivery or
    /// EOF/TERM/KILL cleanup, without holding the client lock.
    private func revokePermissionAuthority(operationID: UUID) {
        lock.lock()
        guard activeOperationID == operationID else { lock.unlock(); return }
        trustBinding = UUID().uuidString
        let retiringBridge = bridge
        lock.unlock()
        retiringBridge?.invalidatePending(reason: "本轮已中断")
    }

    private func cancel(operationID: UUID) {
        lock.lock()
        cancelledOperations.insert(operationID)
        guard activeOperationID == operationID else { lock.unlock(); return }
        let turn = activeTurn
        activeOperationID = nil
        activeTurn = nil
        // Rotate under the operation lock: even a still-visible approval must
        // fail closed throughout the synchronous EOF/TERM/KILL cleanup wait.
        trustBinding = UUID().uuidString
        let retiringBridge = bridge
        // Enqueue retirement before Stop returns. New preparation uses this
        // same queue, so it cannot reuse a client whose cancellation is pending.
        lifecycleQueue.async { [weak self] in
            retiringBridge?.invalidatePending(reason: "本轮已中断")
            turn?.cancel()
            self?.shutdownRuntime()
        }
        lock.unlock()
        retiringBridge?.invalidatePending(reason: "本轮已中断")
    }

    private func throwIfCancelled(_ operationID: UUID) throws {
        lock.lock()
        let cancelled = cancelledOperations.contains(operationID)
        lock.unlock()
        if cancelled { throw ClaudePersistentSessionError.cancelled }
    }

    private func finishOperation(_ operationID: UUID) {
        lock.lock()
        if activeOperationID == operationID {
            activeOperationID = nil
            activeTurn = nil
        }
        cancelledOperations.remove(operationID)
        lock.unlock()
    }

    private func setActiveTurn(_ turn: ClaudePersistentTurnHandle, operationID: UUID) {
        lock.lock()
        if activeOperationID == operationID { activeTurn = turn }
        lock.unlock()
    }

    // MARK: - Permission infrastructure

    private func prepareInfrastructure(configuration: ClaudeSessionConfiguration) throws -> String {
        lock.lock()
        if infrastructureConfiguration == configuration,
           let settingsPath,
           bridge?.isRunning == true {
            lock.unlock()
            return settingsPath
        }
        lock.unlock()

        let nativeVision = configuration.productionModel == nil || configuration.productionModel == .builtIn
            ? ClaudeNativeVisionConfiguration.load(workspaceRoot: configuration.workspaceRoot) : nil
        let governedTools = nativeVision == nil
            ? ClaudeToolRiskPolicy.governedToolNames
            : ClaudeToolRiskPolicy.governedToolNames.union(["Read"])
        let bridge = ClaudePermissionBridge(configuration: .init(
            workspaceRoot: configuration.workspaceRoot,
            governedToolNames: governedTools,
            trustBindingProvider: { [weak self] in self?.currentTrustBinding() ?? "runtime-closed" }
        ))
        let endpoint = try bridge.start()
        let settings: (directory: URL, file: URL)
        do {
            settings = try Self.makeRuntimeSettings(endpoint: endpoint, nativeVision: nativeVision)
        } catch {
            bridge.shutdown()
            throw error
        }
        let subscription = bridge.$pendingRequests.sink { [weak self, weak bridge] requests in
            guard let self, let bridge else { return }
            self.reconcile(requests: requests, bridge: bridge, workspaceRoot: configuration.workspaceRoot, nativeVision: nativeVision)
        }

        lock.lock()
        self.bridge = bridge
        bridgeSubscription = subscription
        settingsDirectory = settings.directory
        settingsPath = settings.file.path
        nativeVisionReadCapability = nativeVision.map {
            ClaudeNativeVisionReadCapability(nativeVision: $0, settingsPath: settings.file.path)
        }
        infrastructureConfiguration = configuration
        lock.unlock()
        publishPermissionStatus("权限桥已连接")
        return settings.file.path
    }

    private static func makeRuntimeSettings(
        endpoint: ClaudePermissionBridge.EndpointConfig,
        nativeVision: ClaudeNativeVisionConfiguration?
    ) throws -> (directory: URL, file: URL) {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("MontageAgent-Permission-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(
            at: directory,
            withIntermediateDirectories: false,
            attributes: [.posixPermissions: 0o700]
        )
        let file = directory.appendingPathComponent("settings.json")
        do {
            var document = try JSONSerialization.jsonObject(with: Data(endpoint.settingsDocumentFragment.utf8)) as! [String: Any]
            if let nativeVision {
                document["model"] = "deepseek-flash"
                document["env"] = nativeVision.settingsEnvironment
            }
            try JSONSerialization.data(withJSONObject: document).write(to: file, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
            return (directory, file)
        } catch {
            try? FileManager.default.removeItem(at: directory)
            throw error
        }
    }

    private enum Phase18AReservationDisposition {
        case notApplicable
        case reserved(guardKind: Phase18AReservationGuard, sequence: Int, total: Int)
        case denied(String)
    }

    private func currentSelectedGeneration() -> UInt64 {
        lock.lock(); defer { lock.unlock() }; return selectedOpenMontageGeneration
    }

    private func startSelectedReadback(bridge: ClaudePermissionBridge, workspaceRoot: String,
                                       nativeVision: ClaudeNativeVisionConfiguration?) {
        guard currentBridge() === bridge, selectedReadbackTask == nil else { return }
        let token = UUID()
        selectedReadbackToken = token
        lock.lock(); let handler = selectedReadbackHandler; lock.unlock()
        selectedReadbackTask = Task { @MainActor [weak self, weak bridge] in
            guard let self, let bridge else { return }
            defer {
                if self.selectedReadbackToken == token {
                    self.selectedReadbackTask = nil
                    self.selectedReadbackToken = nil
                }
            }
            let succeeded = await handler?() ?? false
            guard self.currentBridge() === bridge, self.selectedReadbackToken == token else { return }
            self.selectedReadbackTask = nil
            self.selectedReadbackToken = nil
            let requests = bridge.pendingRequests.filter { Self.isSelectedOpenMontageTool($0.toolName) }
            if succeeded {
                self.selectedAdmittedRequests.formUnion(requests.map(\.id))
                self.reconcile(requests: bridge.pendingRequests, bridge: bridge,
                               workspaceRoot: workspaceRoot, nativeVision: nativeVision)
            } else {
                for request in requests {
                    _ = bridge.respond(id: request.id, decision: .deny(message: "制作任务读回失败或等待超时，未执行；请检查后继续"),
                                       expectedTrustBinding: request.trustBinding)
                }
            }
        }
    }

    private func reconcile(
        requests: [ClaudePermissionBridge.PermissionPendingRequest],
        bridge: ClaudePermissionBridge,
        workspaceRoot: String,
        nativeVision: ClaudeNativeVisionConfiguration?
    ) {
        DispatchQueue.main.async { [weak self, weak bridge] in
            guard let self, let bridge, self.currentBridge() === bridge else { return }
            let requests = bridge.pendingRequests
            let liveIDs = Set(requests.map(\.id))
            self.selectedAdmittedRequests.formIntersection(liveIDs)
            let expiredPhase18AIDs = self.pendingApprovals
                .filter { !liveIDs.contains($0.id) && $0.phase18AGuard != nil }
            for approval in expiredPhase18AIDs {
                if let guardKind = approval.phase18AGuard {
                    self.cancelPhase18AReservation(approval.id, guardKind: guardKind)
                }
            }
            self.pendingApprovals.removeAll { !liveIDs.contains($0.id) }

            for request in requests where !self.pendingApprovals.contains(where: { $0.id == request.id }) {
                if Self.isSelectedOpenMontageTool(request.toolName),
                   !self.selectedAdmittedRequests.contains(request.id) {
                    self.startSelectedReadback(bridge: bridge, workspaceRoot: workspaceRoot, nativeVision: nativeVision)
                    continue
                }
                self.lock.lock()
                let discussionOnly = self.conversationOnly
                self.lock.unlock()
                if discussionOnly && !Self.discussionToolAllowed(
                    toolName: request.toolName, canonicalJSON: request.toolInputCanonicalJSON
                ) {
                    _ = bridge.respond(
                        id: request.id,
                        decision: .deny(message: "想法讨论仅允许只读曲库查询；执行剪辑需补齐制作设置"),
                        expectedTrustBinding: request.trustBinding
                    )
                    continue
                }
                guard let data = request.toolInputCanonicalJSON.data(using: .utf8),
                      let input = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                      let structuredInput = try? JSONDecoder().decode(JSONValue.self, from: data) else {
                    _ = bridge.respond(
                        id: request.id,
                        decision: .deny(message: "工具参数无法读取"),
                        expectedTrustBinding: request.trustBinding
                    )
                    continue
                }
                self.lock.lock()
                let documentSelection = self.liveSelectedOpenMontage
                let documentReady = self.selectedOpenMontageReady
                let documentGeneration = self.selectedOpenMontageGeneration
                self.lock.unlock()
                // Read data only from the current selection. Do not rotate bridge
                // trust here: canonical readback may legitimately select a child job.
                let documentDecision = ClaudeSelectedJobDocumentRead.decision(
                    toolName: request.toolName, input: input, workspaceRoot: workspaceRoot,
                    selected: documentSelection, ready: documentReady)
                let decision = documentDecision ?? nativeVision?.decision(toolName: request.toolName, input: input) ?? ClaudeToolRiskPolicy.classify(
                    toolName: request.toolName,
                    toolInput: input,
                    workspaceRoot: workspaceRoot,
                    canonicalPathResolver: { path in
                        guard path.hasPrefix("/") else { return nil }
                        return ClaudeSessionClient.canonicalPath(path) ?? URL(fileURLWithPath: path).resolvingSymlinksInPath().path
                    }
                )
                guard self.matchesExecutionBinding(decision: decision, toolInput: input),
                      self.matchesSelectedOpenMontage(toolName: request.toolName, input: input) else {
                    _ = bridge.respond(
                        id: request.id,
                        decision: .deny(message: "工具调用与当前任务、计划回执或 run/gate 不匹配"),
                        expectedTrustBinding: request.trustBinding
                    )
                    continue
                }
                if decision.classification == .deny {
                    _ = bridge.respond(
                        id: request.id,
                        decision: .deny(message: "该工具调用不在 App 允许范围内"),
                        expectedTrustBinding: request.trustBinding
                    )
                    continue
                }
                let phase18ADisposition = self.reservePhase18AIfNeeded(
                    request: request,
                    structuredInput: structuredInput,
                    decision: decision
                )
                let phase18AStep: (guardKind: Phase18AReservationGuard, sequence: Int, total: Int)?
                switch phase18ADisposition {
                case .denied(let message):
                    _ = bridge.respond(
                        id: request.id,
                        decision: .deny(message: message),
                        expectedTrustBinding: request.trustBinding
                    )
                    continue
                case .reserved(let guardKind, let sequence, let total):
                    phase18AStep = (guardKind, sequence, total)
                case .notApplicable:
                    phase18AStep = nil
                }
                switch decision.classification {
                case .autoAllow:
                    if documentDecision != nil {
                        self.lock.lock()
                        let stillCurrent = self.selectedOpenMontageReady
                            && self.selectedOpenMontageGeneration == documentGeneration
                        self.lock.unlock()
                        guard stillCurrent else {
                            _ = bridge.respond(id: request.id,
                                decision: .deny(message: "所选任务已变化，请读取当前任务文档"),
                                expectedTrustBinding: request.trustBinding)
                            continue
                        }
                    }
                    if let phase18AStep,
                       !self.authorizePhase18AReservation(request.id, guardKind: phase18AStep.guardKind) {
                        _ = bridge.respond(
                            id: request.id,
                            decision: .deny(message: "Phase18A 步骤绑定已失效"),
                            expectedTrustBinding: request.trustBinding
                        )
                        continue
                    }
                    let allowed = bridge.respond(
                        id: request.id,
                        decision: .allow,
                        expectedTrustBinding: request.trustBinding
                    )
                    if !allowed, let phase18AStep {
                        self.cancelPhase18AReservation(request.id, guardKind: phase18AStep.guardKind)
                    }
                case .deny:
                    break
                case .requireApproval:
                    self.pendingApprovals.append(ClaudePermissionApproval(
                        id: request.id,
                        toolName: request.toolName,
                        action: decision.action,
                        target: decision.target,
                        summary: decision.summary,
                        inputPreview: request.inputPreview,
                        receivedAt: request.receivedAt,
                        deadline: request.deadline,
                        phase18ASequence: phase18AStep?.sequence,
                        phase18ATotalSteps: phase18AStep?.total,
                        phase18AGuard: phase18AStep?.guardKind,
                        trustBinding: request.trustBinding,
                        selectedGeneration: self.currentSelectedGeneration()
                    ))
                }
            }
        }
    }

    private func reservePhase18AIfNeeded(
        request: ClaudePermissionBridge.PermissionPendingRequest,
        structuredInput: JSONValue,
        decision: ClaudeToolRiskDecision
    ) -> Phase18AReservationDisposition {
        lock.lock()
        let binding = executionBinding
        let bootstrapDisposition = phase18ABootstrapExecutionGuard.reserve(
            permissionID: request.id,
            toolUseID: request.toolUseID,
            toolName: request.toolName,
            toolInput: structuredInput,
            decision: decision,
            currentRunID: binding.runID,
            currentNextAction: binding.nextAction,
            currentExecutionRunID: binding.phase18ABootstrapRunID,
            currentExecutionKind: binding.phase18ABootstrapKind
        )
        let disposition: Phase18AReservationDisposition
        switch bootstrapDisposition {
        case .denied(let message):
            disposition = .denied(message)
        case .reserved(let sequence, let total):
            disposition = .reserved(guardKind: .bootstrap, sequence: sequence, total: total)
        case .notApplicable:
            let assemblyDisposition = phase18AExecutionGuard.reserve(
                permissionID: request.id,
                toolUseID: request.toolUseID,
                toolName: request.toolName,
                toolInput: structuredInput,
                decision: decision,
                currentRunID: binding.runID,
                currentNextAction: binding.nextAction,
                currentExecutionHandoffRunID: binding.phase18AExecutionRunID
            )
            switch assemblyDisposition {
            case .denied(let message):
                disposition = .denied(message)
            case .reserved(let sequence, let total):
                disposition = .reserved(guardKind: .assembly, sequence: sequence, total: total)
            case .notApplicable:
                let candidateDisposition = candidateReviewExecutionGuard.reserve(
                    permissionID: request.id,
                    toolUseID: request.toolUseID,
                    toolName: request.toolName,
                    toolInput: structuredInput,
                    decision: decision,
                    currentRunID: binding.runID,
                    currentNextAction: binding.nextAction,
                    currentExecutionRunID: binding.candidateReviewRunID,
                    currentExecutionKind: binding.candidateReviewKind
                )
                switch candidateDisposition {
                case .denied(let message):
                    disposition = .denied(message)
                case .reserved(let sequence, let total):
                    disposition = .reserved(guardKind: .candidateReview, sequence: sequence, total: total)
                case .notApplicable:
                    let phase18BDisposition = phase18BExecutionGuard.reserve(
                        permissionID: request.id,
                        toolUseID: request.toolUseID,
                        toolName: request.toolName,
                        toolInput: structuredInput,
                        decision: decision,
                        currentRunID: binding.runID,
                        currentNextAction: binding.nextAction,
                        currentExecutionRunID: binding.phase18BRunID,
                        currentExecutionKind: binding.phase18BKind
                    )
                    switch phase18BDisposition {
                    case .denied(let message):
                        disposition = .denied(message)
                    case .reserved(let sequence, let total, _):
                        disposition = .reserved(guardKind: .phase18B, sequence: sequence, total: total)
                    case .notApplicable:
                        disposition = .notApplicable
                    }
                }
            }
        }
        let bootstrapStatus = phase18ABootstrapExecutionGuard.statusText
        let assemblyStatus = phase18AExecutionGuard.statusText
        let candidateStatus = candidateReviewExecutionGuard.statusText
        let phase18BStatus = phase18BExecutionGuard.statusText
        lock.unlock()
        publishPhase18ABootstrapStatus(bootstrapStatus)
        publishPhase18AExecutionStatus(assemblyStatus)
        publishCandidateReviewStatus(candidateStatus)
        publishPhase18BStatus(phase18BStatus)
        return disposition
    }

    private func authorizePhase18AReservation(
        _ permissionID: UUID,
        guardKind: Phase18AReservationGuard
    ) -> Bool {
        lock.lock()
        let result: Bool
        switch guardKind {
        case .bootstrap:
            result = phase18ABootstrapExecutionGuard.authorize(permissionID: permissionID)
        case .assembly:
            result = phase18AExecutionGuard.authorize(permissionID: permissionID)
        case .candidateReview:
            result = candidateReviewExecutionGuard.authorize(permissionID: permissionID)
        case .phase18B:
            result = phase18BExecutionGuard.authorize(permissionID: permissionID)
        }
        let bootstrapStatus = phase18ABootstrapExecutionGuard.statusText
        let assemblyStatus = phase18AExecutionGuard.statusText
        let candidateStatus = candidateReviewExecutionGuard.statusText
        let phase18BStatus = phase18BExecutionGuard.statusText
        lock.unlock()
        publishPhase18ABootstrapStatus(bootstrapStatus)
        publishPhase18AExecutionStatus(assemblyStatus)
        publishCandidateReviewStatus(candidateStatus)
        publishPhase18BStatus(phase18BStatus)
        return result
    }

    private func cancelPhase18AReservation(
        _ permissionID: UUID,
        guardKind: Phase18AReservationGuard
    ) {
        lock.lock()
        switch guardKind {
        case .bootstrap:
            phase18ABootstrapExecutionGuard.cancel(permissionID: permissionID)
        case .assembly:
            phase18AExecutionGuard.cancel(permissionID: permissionID)
        case .candidateReview:
            candidateReviewExecutionGuard.cancel(permissionID: permissionID)
        case .phase18B:
            phase18BExecutionGuard.cancel(permissionID: permissionID)
        }
        let bootstrapStatus = phase18ABootstrapExecutionGuard.statusText
        let assemblyStatus = phase18AExecutionGuard.statusText
        let candidateStatus = candidateReviewExecutionGuard.statusText
        let phase18BStatus = phase18BExecutionGuard.statusText
        lock.unlock()
        publishPhase18ABootstrapStatus(bootstrapStatus)
        publishPhase18AExecutionStatus(assemblyStatus)
        publishCandidateReviewStatus(candidateStatus)
        publishPhase18BStatus(phase18BStatus)
    }

    /// 消费执行守卫需要的直接 Resolve 回读，再把只含状态和固定摘要的事件交给
    /// ChatModel。素材池完整清单不会进入聊天活动或可见历史。
    func handlePhase18AToolEvent(_ event: ClaudeSessionEvent) -> ClaudeSessionEvent {
        guard case .toolFinished(var activity) = event else { return event }
        lock.lock()
        let bootstrapDisposition = phase18ABootstrapExecutionGuard.complete(
            toolUseID: activity.id,
            toolName: activity.name,
            state: activity.state,
            result: activity.directMCPResult
        )
        let assemblyDisposition: Phase18AExecutionGuard.CompletionDisposition
        if bootstrapDisposition == .ignored {
            assemblyDisposition = phase18AExecutionGuard.complete(
                toolUseID: activity.id,
                toolName: activity.name,
                state: activity.state,
                evidence: activity.phase18AResolveEvidence,
                result: activity.directMCPResult
            )
        } else {
            assemblyDisposition = .ignored
        }
        let candidateDisposition: CandidateReviewExecutionGuard.CompletionDisposition
        if bootstrapDisposition == .ignored, assemblyDisposition == .ignored {
            candidateDisposition = candidateReviewExecutionGuard.complete(
                toolUseID: activity.id,
                toolName: activity.name,
                state: activity.state,
                result: activity.directMCPResult
            )
        } else {
            candidateDisposition = .ignored
        }
        let phase18BDisposition: Phase18BExecutionGuard.CompletionDisposition
        if bootstrapDisposition == .ignored,
           assemblyDisposition == .ignored,
           candidateDisposition == .ignored {
            phase18BDisposition = phase18BExecutionGuard.complete(
                toolUseID: activity.id,
                toolName: activity.name,
                state: activity.state,
                result: activity.directMCPResult
            )
        } else {
            phase18BDisposition = .ignored
        }
        let bootstrapStatus = phase18ABootstrapExecutionGuard.statusText
        let assemblyStatus = phase18AExecutionGuard.statusText
        let candidateStatus = candidateReviewExecutionGuard.statusText
        let phase18BStatus = phase18BExecutionGuard.statusText
        lock.unlock()

        if bootstrapDisposition != .ignored {
            publishPhase18ABootstrapStatus(bootstrapStatus)
        }
        if assemblyDisposition != .ignored {
            publishPhase18AExecutionStatus(assemblyStatus)
        }
        if candidateDisposition != .ignored {
            publishCandidateReviewStatus(candidateStatus)
        }
        if phase18BDisposition != .ignored {
            publishPhase18BStatus(phase18BStatus)
        }
        if case .completed(let completion) = bootstrapDisposition {
            publishPhase18ABootstrapCompletion(completion)
        }
        if case .completed(let completion) = candidateDisposition {
            publishCandidateReviewCompletion(completion)
        }
        if case .completed(let completion) = phase18BDisposition {
            publishPhase18BCompletion(completion)
        }
        if case .completedExecution(let execution) = assemblyDisposition {
            publishPhase18AAssemblyCompletion(execution)
        }
        if activity.directMCPResult != nil {
            activity.detail = "Resolve readback 已由 App 执行守卫消费；详细结果未保留"
        }
        activity.directMCPResult = nil
        return .toolFinished(activity)
    }

    // MARK: - Resource lifecycle

    private struct DetachedResources {
        let client: ClaudePersistentSessionClient?
        let bridge: ClaudePermissionBridge?
        let settingsDirectory: URL?
    }

    private func detachAllResources() -> DetachedResources {
        lock.lock()
        let resources = DetachedResources(client: client, bridge: bridge, settingsDirectory: settingsDirectory)
        client = nil
        bridge = nil
        bridgeSubscription = nil
        settingsDirectory = nil
        settingsPath = nil
        nativeVisionReadCapability = nil
        infrastructureConfiguration = nil
        activeTurn = nil
        trustBinding = UUID().uuidString
        executionBinding = RuntimeExecutionBinding(
            runID: nil,
            nextAction: nil,
            approvalGate: nil,
            phase18AExecutionRunID: nil,
            phase18ABootstrapRunID: nil,
            phase18ABootstrapKind: nil,
            candidateReviewRunID: nil,
            candidateReviewKind: nil,
            phase18BRunID: nil,
            phase18BKind: nil
        )
        phase18ABootstrapExecutionGuard.sessionDidReset()
        phase18AExecutionGuard.sessionDidReset()
        candidateReviewExecutionGuard.sessionDidReset()
        phase18BExecutionGuard.sessionDidReset()
        let phase18ABootstrapStatus = phase18ABootstrapExecutionGuard.statusText
        let phase18AStatus = phase18AExecutionGuard.statusText
        let candidateReviewStatus = candidateReviewExecutionGuard.statusText
        let phase18BStatus = phase18BExecutionGuard.statusText
        lock.unlock()
        DispatchQueue.main.async { [weak self] in
            self?.selectedReadbackTask?.cancel()
            self?.selectedReadbackTask = nil
            self?.selectedReadbackToken = nil
            self?.selectedAdmittedRequests.removeAll()
            self?.pendingApprovals.removeAll()
            self?.permissionStatus = "权限桥未启动"
            self?.phase18ABootstrapStatus = phase18ABootstrapStatus
            self?.phase18AExecutionStatus = phase18AStatus
            self?.candidateReviewStatus = candidateReviewStatus
            self?.phase18BStatus = phase18BStatus
        }
        return resources
    }

    private func shutdownRuntime() {
        let resources = detachAllResources()
        resources.bridge?.invalidatePending(reason: "会话已重置")
        resources.client?.close()
        resources.bridge?.shutdown()
        if let directory = resources.settingsDirectory {
            try? FileManager.default.removeItem(at: directory)
        }
    }

    private func replaceClient(_ newValue: ClaudePersistentSessionClient?) {
        lock.lock()
        client = newValue
        lock.unlock()
    }

    private func rotateTrustBinding(reason: String) {
        lock.lock()
        trustBinding = UUID().uuidString
        let bridge = self.bridge
        lock.unlock()
        bridge?.invalidatePending(reason: reason)
    }

    private func currentTrustBinding() -> String {
        lock.lock()
        defer { lock.unlock() }
        return trustBinding
    }

    private func currentBridge() -> ClaudePermissionBridge? {
        lock.lock()
        defer { lock.unlock() }
        return bridge
    }

    private func approval(_ id: UUID) -> ClaudePermissionApproval? {
        if Thread.isMainThread {
            return pendingApprovals.first { $0.id == id }
        }
        return DispatchQueue.main.sync { pendingApprovals.first { $0.id == id } }
    }

    private func removeApproval(_ id: UUID) {
        DispatchQueue.main.async { [weak self] in
            self?.pendingApprovals.removeAll { $0.id == id }
        }
    }

    private func publishPermissionStatus(_ value: String) {
        DispatchQueue.main.async { [weak self] in self?.permissionStatus = value }
    }

    private func publishPhase18AExecutionStatus(_ value: String) {
        DispatchQueue.main.async { [weak self] in self?.phase18AExecutionStatus = value }
    }

    private func publishPhase18ABootstrapStatus(_ value: String) {
        DispatchQueue.main.async { [weak self] in self?.phase18ABootstrapStatus = value }
    }

    private func publishCandidateReviewStatus(_ value: String) {
        DispatchQueue.main.async { [weak self] in self?.candidateReviewStatus = value }
    }

    private func publishPhase18BStatus(_ value: String) {
        DispatchQueue.main.async { [weak self] in self?.phase18BStatus = value }
    }

    func publishPhase18ABootstrapCompletion(_ completion: Phase18ABootstrapCompletion) {
        lock.lock()
        let handler = phase18ABootstrapCompletionHandler
        lock.unlock()
        DispatchQueue.main.async { [weak self] in
            self?.phase18ABootstrapCompletion = completion
            handler?(completion)
        }
    }

    func publishPhase18AAssemblyCompletion(_ completion: Phase18AAssemblyExecution) {
        lock.lock()
        let handler = phase18AAssemblyCompletionHandler
        lock.unlock()
        DispatchQueue.main.async { [weak self] in
            self?.phase18AAssemblyCompletion = completion
            handler?(completion)
        }
    }

    func publishCandidateReviewCompletion(_ completion: CandidateReviewCompletion) {
        lock.lock()
        let handler = candidateReviewCompletionHandler
        lock.unlock()
        DispatchQueue.main.async { [weak self] in
            self?.candidateReviewCompletion = completion
            handler?(completion)
        }
    }

    func publishPhase18BCompletion(_ completion: Phase18BExecutionLog) {
        lock.lock()
        let handler = phase18BCompletionHandler
        lock.unlock()
        DispatchQueue.main.async { [weak self] in
            self?.phase18BCompletion = completion
            handler?(completion)
        }
    }

    /// 把 canonical handoff 作为只读 system context 附件交给 Agent。只有
    /// run/next_action 精确匹配才注入；权限仍由执行守卫逐步决定，看到 JSON
    /// 本身不构成授权。
    static func contextByAttachingPhase18AHandoff(
        _ baseContextJSON: String,
        handoff: Phase18ALiveHandoff?,
        bootstrapDirective: Phase18ABootstrapDirective? = nil,
        candidateReviewDirective: CandidateReviewDirective? = nil,
        phase18BDirective: Phase18BExecutionDirective? = nil
    ) throws -> String {
        if ClaudeSessionClient.isConversationContextJSON(baseContextJSON) {
            return baseContextJSON
        }
        let binding = executionBinding(from: baseContextJSON)
        guard let baseData = baseContextJSON.data(using: .utf8),
              var root = try JSONSerialization.jsonObject(with: baseData) as? [String: Any] else {
            return baseContextJSON
        }
        if let phase18BDirective,
           handoff == nil,
           bootstrapDirective == nil,
           candidateReviewDirective == nil,
           binding.nextAction == phase18BDirective.nextAction,
           binding.approvalGate == nil,
           binding.runID == phase18BDirective.runID {
            let directiveData = try JSONEncoder().encode(phase18BDirective)
            let directiveObject = try JSONSerialization.jsonObject(with: directiveData)
            root["phase18b_execution"] = [
                "declaration": "这是 App 从 canonical Bridge handoff 提取的 Phase18B 精确执行指令，不是自动授权。严格按 steps 顺序执行；davinci-resolve-pro 使用 params，davinci-resolve-advanced 使用 args；每个写步骤等待 App 允许一次，完成全部步骤后立即停止。",
                "directive": directiveObject,
            ]
        } else if let candidateReviewDirective,
           handoff == nil,
           bootstrapDirective == nil,
           phase18BDirective == nil,
           binding.nextAction == candidateReviewDirective.stage.boundaryNextAction,
           binding.approvalGate == nil,
           binding.runID == candidateReviewDirective.runID {
            let handoffData = try JSONEncoder().encode(candidateReviewDirective.handoff)
            let handoffObject = try JSONSerialization.jsonObject(with: handoffData)
            root["candidate_review_execution"] = [
                "declaration": "这是 canonical Bridge 读取的 Resolve 画面审核/修复 handoff，不是自动授权。严格按 request_steps 或 batches 顺序执行；每个写入、抓帧和修复步骤都等待 App 允许一次。完成本阶段后立即停止，下一阶段必须等待 App canonical 回读并在新一轮注入。",
                "handoff": handoffObject,
            ]
        } else if let handoff,
                  bootstrapDirective == nil,
                  candidateReviewDirective == nil,
                  phase18BDirective == nil,
                  binding.nextAction == Phase18AExecutionGuard.boundaryNextAction,
                  binding.approvalGate == nil,
                  binding.runID == handoff.runID {
            let handoffData = try JSONEncoder().encode(handoff)
            let handoffObject = try JSONSerialization.jsonObject(with: handoffData)
            root["phase18a_execution"] = [
                "declaration": "这是 canonical Bridge 读取的只读执行 handoff，不是自动授权。必须严格按 request_steps 顺序调用；每个写步骤都等待 App 的允许一次，readback 不匹配立即停止。",
                "handoff": handoffObject,
            ]
        } else if let bootstrapDirective,
                  handoff == nil,
                  candidateReviewDirective == nil,
                  phase18BDirective == nil,
                  binding.nextAction == Phase18AExecutionGuard.boundaryNextAction,
                  binding.approvalGate == nil,
                  binding.runID == bootstrapDirective.runID {
            let handoffData: Data
            switch bootstrapDirective {
            case .bootstrap(let bootstrap):
                handoffData = try JSONEncoder().encode(bootstrap)
            case .duplicate(let duplicate):
                handoffData = try JSONEncoder().encode(duplicate)
            }
            let handoffObject = try JSONSerialization.jsonObject(with: handoffData)
            root["phase18a_bootstrap_execution"] = [
                "declaration": "这是 canonical Bridge 读取的 Resolve 副本握手 handoff，不是自动授权。严格执行 request_steps；launch/duplicate 等待 App 允许一次。完成本阶段后立即停止，下一阶段必须等 App canonical 回读并在新一轮注入。",
                "handoff": handoffObject,
            ]
        } else {
            return baseContextJSON
        }
        let data = try JSONSerialization.data(
            withJSONObject: root,
            options: [.sortedKeys, .withoutEscapingSlashes]
        )
        return String(decoding: data, as: UTF8.self)
    }

    private struct RuntimeExecutionBinding {
        let runID: String?
        let nextAction: String?
        let approvalGate: String?
        let phase18AExecutionRunID: String?
        let phase18ABootstrapRunID: String?
        let phase18ABootstrapKind: String?
        let candidateReviewRunID: String?
        let candidateReviewKind: String?
        let phase18BRunID: String?
        let phase18BKind: String?
    }

    private static func executionBinding(from contextJSON: String) -> RuntimeExecutionBinding {
        guard let data = contextJSON.data(using: .utf8),
              let root = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let projection = root["run_projection"] as? [String: Any] else {
            return RuntimeExecutionBinding(
                runID: nil,
                nextAction: nil,
                approvalGate: nil,
                phase18AExecutionRunID: nil,
                phase18ABootstrapRunID: nil,
                phase18ABootstrapKind: nil,
                candidateReviewRunID: nil,
                candidateReviewKind: nil,
                phase18BRunID: nil,
                phase18BKind: nil
            )
        }
        let phase18A = root["phase18a_execution"] as? [String: Any]
        let phase18AHandoff = phase18A?["handoff"] as? [String: Any]
        let phase18ABootstrap = root["phase18a_bootstrap_execution"] as? [String: Any]
        let phase18ABootstrapHandoff = phase18ABootstrap?["handoff"] as? [String: Any]
        let candidateReview = root["candidate_review_execution"] as? [String: Any]
        let candidateReviewHandoff = candidateReview?["handoff"] as? [String: Any]
        let phase18B = root["phase18b_execution"] as? [String: Any]
        let phase18BDirective = phase18B?["directive"] as? [String: Any]
        return RuntimeExecutionBinding(
            runID: projection["run_id"] as? String,
            nextAction: projection["next_action"] as? String,
            approvalGate: projection["approval_gate"] as? String,
            phase18AExecutionRunID: phase18AHandoff?["run_id"] as? String,
            phase18ABootstrapRunID: phase18ABootstrapHandoff?["run_id"] as? String,
            phase18ABootstrapKind: phase18ABootstrapHandoff?["kind"] as? String,
            candidateReviewRunID: candidateReviewHandoff?["run_id"] as? String,
            candidateReviewKind: candidateReviewHandoff?["kind"] as? String,
            phase18BRunID: phase18BDirective?["run_id"] as? String,
            phase18BKind: phase18BDirective?["kind"] as? String
        )
    }

    private func matchesExecutionBinding(
        decision: ClaudeToolRiskDecision,
        toolInput: [String: Any]
    ) -> Bool {
        lock.lock()
        let binding = executionBinding
        lock.unlock()
        return Self.executionBindingMatches(
            decision: decision,
            toolInput: toolInput,
            currentRunID: binding.runID,
            currentApprovalGate: binding.approvalGate
        )
    }

    static func discussionToolAllowed(toolName: String, canonicalJSON: String) -> Bool {
        guard let data = canonicalJSON.data(using: .utf8),
              let input = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        else { return false }
        if toolName == "mcp__montage-engine__montage_list_music_library" { return input.isEmpty }
        return toolName == "mcp__montage-engine__montage_search_music" && ClaudeToolRiskPolicy.onlineMusicSearchAllowed(input)
    }

    static func executionBindingMatches(
        decision: ClaudeToolRiskDecision,
        toolInput: [String: Any],
        currentRunID: String?,
        currentApprovalGate: String?
    ) -> Bool {
        if decision.requiresRunBinding,
           currentRunID == nil || Self.stringValue(named: "run_id", in: toolInput) != currentRunID {
            return false
        }
        if decision.requiresGateBinding, currentApprovalGate == nil { return false }
        return true
    }

    private static func stringValue(named key: String, in object: [String: Any]) -> String? {
        if let value = object[key] as? String { return value }
        for containerKey in ["params", "args"] {
            if let nested = object[containerKey] as? [String: Any],
               let value = nested[key] as? String {
                return value
            }
        }
        return nil
    }
}
