import Foundation
import Combine

extension ClaudeSessionPhase {
    /// 是否有会话在途（starting/running/retrying）。
    var isActive: Bool {
        switch self {
        case .idle, .failed: return false
        case .starting, .running, .retrying: return true
        }
    }
}

/// 成功 montage-engine 工具回调载荷：toolName 是完整 MCP 工具名（
/// `mcp__montage-engine__<tool>`），projection 是解析 tool_result 提取的合法
/// run 投影；无投影（如 montage_capabilities / montage_list_runs /
/// montage_commit_reference_frame_review）时为 nil。回调不等于 timeline/
/// delivery 完成，projection=nil 也仍然回调。referenceReviewProjection 是
/// strict frame review commit 收据的 untrusted 投影（仅 exact commit 工具
/// 可消费；其余工具即使携带也不得触审片 readback）。
struct MontageToolSuccess: Equatable, Sendable {
    let toolName: String
    let projection: MontageRunProjection?
    var oneSentencePreparedPlan: OneSentencePreparedPlan? = nil
    var referenceAnalysisProjection: ReferenceAnalysisResult? = nil
    var referenceReviewProjection: ReferenceReviewProjection? = nil
    var phase18ALiveHandoffProjection: Phase18ALiveHandoffProjection? = nil
    var phase18ABootstrapHandoffProjection: Phase18ABootstrapHandoffProjection? = nil
    var candidateReviewHandoffProjection: CandidateReviewHandoffProjection? = nil
}

/// Claude 会话的 UI 状态模型。
///
/// 约束：
/// - 单 in-flight：`send` 在已有会话在途时直接忽略；
/// - 每轮取最新严格制作快照；缺少制作录入时可取独立、无工具的讨论上下文；
///   nil/编码失败时 fail closed（不启动 runner、不建空 assistant，phase 显示
///   “制作上下文不完整”），绝不泄漏上下文字段；
/// - 每轮恰有一条 assistant 流消息，文本只累积 text delta，不整段回填；
/// - runner 经每轮 provider 获取（生产由 App wiring 按当前 configuration 生成
///   ClaudeSessionClient），不永久持有启动时固定的 runner；
/// - sessionID 只保存在内存（来自 init 事件的 session_id），不落盘；session 绑定
///   启动轮的 workspaceRoot，下一轮快照 workspace 不同必须不带旧 --resume
///   （清 sessionID/绑定），绝不跨 workspace resume；可见聊天历史保留；
/// - 成功 montage-engine 工具（state=succeeded、名称属于精确工具闭集，
///   事实源 AppModel.MontageEngineTool(toolName:)）经 onMontageToolSucceeded
///   回调，每个 tool_use id 恰好一次（projection 可能为 nil）；失败/重复/
///   Resolve/同前缀伪工具一律 0；newConversation 清 dedupe；
/// - 迟到事件不串会话：通过 `currentHandle === handle` 与代数（generation）
///   双重校验，新会话/取消后旧流事件一律丢弃。
/// - diagnostic 与 terminalError 在 `diagnostics` 中可见；启动失败/进程失败/
///   终态错误必须把失败的 phase 暴露在 `statusText`，且不得留下空 assistant
///   气泡（已有部分文本的失败消息保留）。
@MainActor
final class ClaudeChatModel: ObservableObject {
    @Published private(set) var messages: [ChatMessage] = []
    @Published private(set) var toolActivities: [ClaudeToolActivity] = []
    @Published private(set) var diagnostics: [String] = []
    @Published private(set) var phase: ClaudeSessionPhase = .idle
    @Published private(set) var sessionID: String?
    @Published private(set) var stopReason: ClaudeRequestStopReason?
    @Published private(set) var pendingProposal: PendingMontageChatProposal?
    @Published private(set) var proposalNotice: String?
    /// 仅保留当前 App/工作区内的输入；不落盘，不代表执行授权。
    @Published var composerDraft = ""
    @Published var composerDiscussionOnly = true
    private var composerWorkspaceRoot: String?
    private var lastSubmittedRequest: (prompt: String, workspaceRoot: String)?

    var hasFailed: Bool {
        if case .failed = phase { return true }
        return false
    }

    func canRestoreFailedPrompt(workspaceRoot: String) -> Bool {
        hasFailed && composerDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty &&
            composerWorkspaceRoot == workspaceRoot && lastSubmittedRequest?.workspaceRoot == workspaceRoot
    }

    /// Restore text only. Even a partly executed turn is recovered as a
    /// discussion draft, never by replaying its tool calls or approvals.
    @discardableResult
    func restoreFailedPrompt(workspaceRoot: String) -> Bool {
        guard canRestoreFailedPrompt(workspaceRoot: workspaceRoot), let request = lastSubmittedRequest else { return false }
        composerDraft = request.prompt
        composerDiscussionOnly = true
        recordDiagnostic(ClaudeRequestStopReason.recoveryNotice)
        return true
    }

    /// 上下文不完整（nil 快照/编码失败）的失败文案。
    static let contextIncompleteMessage = "制作上下文不完整"
    /// 会话运行器缺失（wiring 错误）的失败文案。
    static let runnerUnavailableMessage = "会话运行器不可用"

    private let runnerProvider: () -> ClaudeSessionRunning?
    private let resetSession: () -> Void
    private let contextProvider: () -> MontageContextSnapshot?
    private let contextEncoder: (MontageContextSnapshot) throws -> String
    private let conversationContextProvider: () -> MontageConversationContext?
    private let intakeStore: MontageOrchestrationStore?
    private var proposalBaseline: MontageProposalBaseline?
    private var turnHadTerminalError = false
    private var turnCompleted = false
    private var currentHandle: ClaudeRunHandle?
    private var generation = 0
    private var currentTurnToolIDs: Set<String> = []
    /// 当前会话绑定的 workspaceRoot（与 --resume 绑定）；跨 workspace 不得复用。
    private var sessionWorkspaceRoot: String?
    private var sessionConversationOnly: Bool?
    private var sessionModelScope: String?
    /// 已触发成功回调的 montage-engine tool_use id（每个 id 最多一次）。
    private var firedMontageToolIDs: Set<String> = []
    private static let diagnosticsLimit = 20

    /// 成功 montage-engine 工具回调：工具成功且名称属于精确工具闭集时
    /// 触发（projection 可为 nil），每个 tool_use id 恰好一次。触发只表示 MCP
    /// 调用成功，不等于 timeline/delivery 完成，也不等于 run 可投影。
    var onMontageToolSucceeded: ((MontageToolSuccess) -> Void)?

    /// 每轮经 runnerProvider 获取 runner（生产由 App wiring 按 AppModel 当前
    /// configuration 生成 ClaudeSessionClient；测试注入恒返回同一 fake）；
    /// contextProvider 每轮现取最新快照（MainActor 上调用）。
    init(
        runnerProvider: @escaping () -> ClaudeSessionRunning?,
        resetSession: @escaping () -> Void = {},
        contextProvider: @escaping () -> MontageContextSnapshot? = { nil },
        contextEncoder: @escaping (MontageContextSnapshot) throws -> String = { try $0.makeSystemContextJSON() },
        conversationContextProvider: @escaping () -> MontageConversationContext? = { nil },
        intakeStore: MontageOrchestrationStore? = nil
    ) {
        self.runnerProvider = runnerProvider
        self.resetSession = resetSession
        self.contextProvider = contextProvider
        self.contextEncoder = contextEncoder
        self.conversationContextProvider = conversationContextProvider
        self.intakeStore = intakeStore
    }

    convenience init(configuration: ClaudeSessionConfiguration = ClaudeSessionConfiguration()) {
        self.init(
            runnerProvider: { ClaudeSessionClient(configuration: configuration) },
            contextProvider: { nil }
        )
    }

    var isRunning: Bool {
        phase.isActive
    }

    var statusText: String {
        if !phase.isActive, let stopReason { return stopReason.message }
        switch phase {
        case .idle: return "就绪"
        case .starting: return "正在启动剪辑助手…"
        case .running: return "剪辑助手正在处理…"
        case .retrying(let attempt, let maxAttempts): return "网络重试 \(attempt)/\(maxAttempts)…"
        case .failed(let message): return "失败：\(message)"
        }
    }

    func bindComposer(to workspaceRoot: String) {
        guard composerWorkspaceRoot != workspaceRoot else { return }
        composerWorkspaceRoot = workspaceRoot
        lastSubmittedRequest = nil
        composerDraft = ""
        composerDiscussionOnly = true
    }

    /// 发送一轮消息。已有会话在途（单 in-flight）或空文本时忽略。
    /// 先编码有效制作/讨论上下文、取得 runner、成功 start 之后，
    /// 才把 user/assistant 消息追加进历史——任何前置失败都不改动消息历史。
    func send(_ text: String, discussionOnly: Bool = false, expectedWorkspaceRoot: String? = nil, modelScope: String? = nil) async {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !isRunning else { return }
        stopReason = nil
        lastSubmittedRequest = nil
        if let expectedWorkspaceRoot, composerWorkspaceRoot != expectedWorkspaceRoot {
            phase = .failed("工作区已变化，请重新输入指令")
            return
        }
        if let workspaceRoot = composerWorkspaceRoot {
            lastSubmittedRequest = (trimmed, workspaceRoot)
        }
        pendingProposal = nil
        proposalNotice = nil

        let contextJSON: String
        let workspaceRoot: String
        let conversationOnly: Bool
        do {
            if discussionOnly {
                let context: MontageConversationContext
                if let intakeStore {
                    context = try MontageConversationContext(state: intakeStore.state)
                } else if let supplied = conversationContextProvider() {
                    context = supplied
                } else {
                    phase = .failed(Self.contextIncompleteMessage)
                    return
                }
                contextJSON = try context.makeSystemContextJSON()
                workspaceRoot = context.workspaceRoot
                conversationOnly = true
            } else if let snapshot = contextProvider() {
                contextJSON = try contextEncoder(snapshot)
                workspaceRoot = snapshot.workspaceRoot
                conversationOnly = false
            } else if let context = conversationContextProvider() {
                contextJSON = try context.makeSystemContextJSON()
                workspaceRoot = context.workspaceRoot
                conversationOnly = true
            } else {
                phase = .failed(Self.contextIncompleteMessage)
                return
            }
        } catch {
            phase = .failed(Self.contextIncompleteMessage)
            return
        }
        if let expectedWorkspaceRoot, workspaceRoot != expectedWorkspaceRoot {
            lastSubmittedRequest = nil
            phase = .failed("工作区已变化，请重新输入指令")
            return
        }
        lastSubmittedRequest = (trimmed, workspaceRoot)
        guard let runner = runnerProvider() else {
            phase = .failed(Self.runnerUnavailableMessage)
            return
        }

        let resumeID: String?
        if let boundWorkspace = sessionWorkspaceRoot, boundWorkspace == workspaceRoot,
           sessionConversationOnly == conversationOnly, sessionModelScope == modelScope {
            resumeID = sessionID
        } else {
            // 跨 workspace 或讨论/执行权限边界：绝不复用旧会话。
            sessionID = nil
            sessionWorkspaceRoot = nil
            sessionConversationOnly = nil
            resumeID = nil
        }

        let handle: ClaudeRunHandle
        do {
            handle = try runner.start(
                prompt: trimmed,
                montageContextJSON: contextJSON,
                resumeSessionID: resumeID
            )
        } catch {
            phase = .failed(error.localizedDescription)
            return
        }

        messages.append(ChatMessage(id: UUID(), role: .user, text: trimmed, isStreaming: false))
        phase = .starting
        currentHandle = handle
        currentTurnToolIDs.removeAll()
        proposalBaseline = intakeStore.map { MontageProposalBaseline(state: $0.state) }
        turnHadTerminalError = false
        turnCompleted = false
        generation += 1
        let currentGeneration = generation
        sessionWorkspaceRoot = workspaceRoot
        sessionConversationOnly = conversationOnly
        sessionModelScope = modelScope
        let streamingMessage = ChatMessage(id: UUID(), role: .assistant, text: "", isStreaming: true)
        messages.append(streamingMessage)

        await consume(handle: handle, generation: currentGeneration, streamingMessageID: streamingMessage.id)
    }

    /// Stop preserves evidence, but retires the interrupted session and its approvals.
    /// Late events cannot update this or a subsequent turn.
    func cancel() {
        guard let handle = currentHandle else { return }
        currentHandle = nil
        generation += 1
        handle.cancel()
        endUnresolvedToolActivities()
        pendingProposal = nil
        proposalBaseline = nil
        removeEmptyStreamingMessage()
        stopReason = .cancelled
        retireInterruptedSession()
        phase = .idle
    }

    /// 清空对话状态；若会话在途先取消。sessionID 一并清除（下次 send 不再 --resume）。
    func newConversation() {
        let wasRunning = currentHandle != nil
        cancel()
        composerDraft = ""
        composerDiscussionOnly = true
        lastSubmittedRequest = nil
        stopReason = nil
        phase = .idle
        messages.removeAll()
        toolActivities.removeAll()
        diagnostics.removeAll()
        sessionID = nil
        sessionWorkspaceRoot = nil
        sessionConversationOnly = nil
        firedMontageToolIDs.removeAll()
        pendingProposal = nil
        proposalNotice = nil
        proposalBaseline = nil
        if !wasRunning { resetSession() }
    }

    func dismissProposal() { pendingProposal = nil }

    @discardableResult
    func confirmProposal() -> Bool {
        guard !isRunning, let pending = pendingProposal, let intakeStore else { return false }
        pendingProposal = nil
        guard intakeStore.applyChatProposal(pending.proposal, baseline: pending.baseline) else {
            proposalNotice = "制作设置已变化，请重新讨论或生成方案。旧方案没有覆盖当前设置。"
            return false
        }
        proposalNotice = "方案已填入制作设置，尚未开始剪辑。补齐素材及所需参考片后，可继续发送剪辑请求。"
        return true
    }

    private func consume(handle: ClaudeRunHandle, generation: Int, streamingMessageID: UUID) async {
        do {
            for try await event in handle.events {
                guard isCurrent(handle, generation) else { return }
                apply(event, streamingMessageID: streamingMessageID)
            }
            guard isCurrent(handle, generation) else { return }
            finalize(handle: handle, generation: generation, error: nil)
        } catch {
            guard isCurrent(handle, generation) else { return }
            finalize(handle: handle, generation: generation, error: error)
        }
    }

    private func isCurrent(_ handle: ClaudeRunHandle, _ generation: Int) -> Bool {
        currentHandle === handle && self.generation == generation
    }

    private func apply(_ event: ClaudeSessionEvent, streamingMessageID: UUID) {
        if case .terminalError(let text) = event {
            if !turnHadTerminalError { recordDiagnostic(text) }
            turnHadTerminalError = true
            return
        }
        guard !turnHadTerminalError, !turnCompleted else { return }
        switch event {
        case .retry(let attempt, let maxAttempts):
            phase = .retrying(attempt, maxAttempts)
            return
        case .sessionStarted(let id):
            if let id { sessionID = id }
        case .textDelta(let text):
            appendDelta(text, to: streamingMessageID)
        case .toolStarted(let activity):
            currentTurnToolIDs.insert(activity.id)
            toolActivities.append(activity)
        case .toolFinished(let activity):
            if let index = toolActivities.firstIndex(where: { $0.id == activity.id }) {
                toolActivities[index] = activity
            } else {
                toolActivities.append(activity)
            }
            fireMontageToolSucceededIfNeeded(activity)
        case .diagnostic(let text):
            recordDiagnostic(text)
        case .terminalError:
            break // Handled above: an error also wins over an earlier completion.
        case .completed:
            turnCompleted = true
        }
        // 重试后恢复：任何非 retry 事件到达即回到 running。
        if case .starting = phase { phase = .running }
        if case .retrying = phase { phase = .running }
    }

    private func recordDiagnostic(_ text: String) {
        diagnostics.append(text)
        if diagnostics.count > Self.diagnosticsLimit {
            diagnostics.removeFirst(diagnostics.count - Self.diagnosticsLimit)
        }
    }

    /// 成功引擎工具回调：state=succeeded、名称属于精确工具闭集（事实源
    /// AppModel.MontageEngineTool(toolName:)，非 hasPrefix）、且该 tool_use id
    /// 未触发过。projection 可为 nil（capabilities/list 无投影也回调）；失败/
    /// 重复/Resolve/同前缀伪工具一律 0；工具成功不代表 timeline/delivery 完成。
    private func fireMontageToolSucceededIfNeeded(_ activity: ClaudeToolActivity) {
        guard sessionConversationOnly != true,
              activity.state == .succeeded,
              AppModel.MontageEngineTool(toolName: activity.name) != nil,
              !firedMontageToolIDs.contains(activity.id) else { return }
        firedMontageToolIDs.insert(activity.id)
        onMontageToolSucceeded?(MontageToolSuccess(
            toolName: activity.name,
            projection: activity.runProjection,
            oneSentencePreparedPlan: activity.oneSentencePreparedPlan,
            referenceAnalysisProjection: activity.referenceAnalysisProjection,
            referenceReviewProjection: activity.referenceReviewProjection,
            phase18ALiveHandoffProjection: activity.phase18ALiveHandoffProjection,
            phase18ABootstrapHandoffProjection: activity.phase18ABootstrapHandoffProjection,
            candidateReviewHandoffProjection: activity.candidateReviewHandoffProjection
        ))
    }

    private func appendDelta(_ text: String, to streamingMessageID: UUID) {
        guard let index = messages.lastIndex(where: { $0.id == streamingMessageID }) else { return }
        messages[index].text += text
    }

    private func markStreamingEnded() {
        guard let index = messages.lastIndex(where: { $0.isStreaming }) else { return }
        messages[index].isStreaming = false
    }

    private func endUnresolvedToolActivities() {
        for index in toolActivities.indices where
            currentTurnToolIDs.contains(toolActivities[index].id) && toolActivities[index].state == .running {
            toolActivities[index].state = .interrupted
        }
        currentTurnToolIDs.removeAll()
    }

    private func retireInterruptedSession() {
        sessionID = nil
        sessionWorkspaceRoot = nil
        sessionConversationOnly = nil
        composerDiscussionOnly = true
        recordDiagnostic(ClaudeRequestStopReason.recoveryNotice)
        resetSession()
    }

    private func finalize(handle: ClaudeRunHandle, generation: Int, error: Error?) {
        guard isCurrent(handle, generation) else { return }
        currentHandle = nil
        endUnresolvedToolActivities()
        let failure = error ?? (turnHadTerminalError
            ? ClaudeSessionError.processFailed("请求报告错误，未确认完成。请检查错误详情后再继续。")
            : !turnCompleted ? ClaudeSessionError.processFailed("回复连接提前结束，未确认完成；已保留收到的内容，未自动重试。") : nil)
        if let failure {
            if (failure as? ClaudeSessionError) == .timedOut ||
                (failure as? ClaudePersistentSessionError) == .timedOut {
                stopReason = .timedOut
            } else if (failure as? ClaudeSessionError) == .cancelled ||
                (failure as? ClaudePersistentSessionError) == .cancelled {
                stopReason = .cancelled
            }
            pendingProposal = nil
            retireInterruptedSession()
        }
        if let error = failure, stopReason != .cancelled {
            // 失败不留空气泡：空文本的 assistant 消息移除；已有部分文本则保留
            // 并结束流式标记（用户已看到的内容不消失）。
            removeEmptyStreamingMessage()
            phase = .failed(error.localizedDescription)
        } else {
            if stopReason == .cancelled { removeEmptyStreamingMessage() } else { markStreamingEnded() }
            phase = .idle
            if error == nil, turnCompleted, !turnHadTerminalError, sessionConversationOnly == true,
               let baseline = proposalBaseline,
               let message = messages.last, message.role == .assistant,
               let proposal = MontageChatProposal.parse(message.text) {
                let display = MontageChatProposal.displayText(message.text)
                messages[messages.count - 1].text = display.isEmpty ? "已整理成片方案，请确认后填入制作设置。" : display
                pendingProposal = PendingMontageChatProposal(
                    messageID: message.id, proposal: proposal, baseline: baseline
                )
            }
        }
        proposalBaseline = nil
    }

    private func removeEmptyStreamingMessage() {
        guard let index = messages.lastIndex(where: { $0.isStreaming }) else { return }
        if messages[index].text.isEmpty {
            messages.remove(at: index)
        } else {
            messages[index].isStreaming = false
        }
    }
}
