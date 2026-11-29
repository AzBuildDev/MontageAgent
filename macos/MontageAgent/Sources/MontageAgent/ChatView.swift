import SwiftUI
import AppKit
import UniformTypeIdentifiers

/// Claude Code 对话入口（固定双栏右侧 detail）。
///
/// 数据全部来自并行桥接 worker 提供的固定 API（`ClaudeChatModel` 及其
/// 消息/工具活动类型）；本文件不自行定义或伪造任何会话类型，也不虚构
/// “已连接”“已审批”等状态——顶部只呈现模型真实暴露的
/// `phase`/`sessionID`/`isRunning`/`statusText`，错误与 CLI 缺失通过
/// `statusText` 原样可见。制作上下文（mode/profile/duration/source/
/// reference/Engine health/run/gate）经显式传入的唯一
/// `MontageOrchestrationStore` 读取与编辑，不维护本地副本。
struct ChatView: View {
    /// ContentView 显式传入的同一 Store（与 NewRunView 共享）。
    @ObservedObject var store: MontageOrchestrationStore
    var onOpenWorkbench: (() -> Void)? = nil
    var onOpenSettings: (() -> Void)? = nil
    @EnvironmentObject private var chatModel: ClaudeChatModel
    /// AppModel 只读消费 canonical 审片 readback（Bridge canonical 验证后
    /// 发布的可信状态）；Chat 不写入/不清除该状态，也不从 untrusted 投影伪造。
    @EnvironmentObject private var appModel: AppModel
    @EnvironmentObject private var runtime: ClaudeAppRuntime
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var contextExpanded = false
    @State private var technicalDetailsExpanded = false
    @State private var failureSettingsExpanded = false
    @State private var pendingEntry: MontagePrimaryEntry?
    @State private var composerPurpose: OneSentenceComposerPurpose = .make
    @State private var onboardingPresented = false
    @State private var referencePickerPresented = false
    @State private var pendingReferencePath: String?
    @State private var guidedHandoff: OneSentenceWorkbenchHandoff?
    @State private var musicMode = GuidedMusicMode.local
    @State private var productionDetailsExpanded = false

    private var projectEntry: MontagePrimaryEntry {
        switch store.state.mode {
        case .remake, .hybrid: return .reference
        case .create, .discover: return .idea
        }
    }

    private var trimmedDraft: String {
        chatModel.composerDraft.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var materialScopeIssue: String? {
        guard composerPurpose == .make else { return nil }
        guard let source = store.state.materialSource else { return "请先选择选片范围" }
        if projectEntry == .reference, source.localBinding != nil {
            return "请改选 Windows 素材索引或已有素材清单"
        }
        if projectEntry == .reference, store.state.referenceVideoPath.isEmpty { return "请先选择参考片" }
        return nil
    }

    private var productionRunning: Bool { chatModel.isRunning || appModel.isRunningOneSentence }

    private var showsGuidedProgress: Bool {
        appModel.isPreparingOneSentence || appModel.isRunningOneSentence || appModel.oneSentenceProgressProject != nil
    }

    private var guidedStage: GuidedProductionStage {
        .init(job: appModel.oneSentenceProgressProject, preparing: appModel.isPreparingOneSentence)
    }

    /// Conversation needs a valid workspace, not completed editing intake.
    /// Editing prerequisites remain visible and never become tool permission.
    private var canSend: Bool {
        !trimmedDraft.isEmpty && !chatModel.isRunning && !appModel.isRunningOneSentence
            && !appModel.isPreparingOneSentence && !appModel.isBusy && appModel.canStartChat && materialScopeIssue == nil
    }

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            if composerPurpose == .make || showsGuidedProgress {
                HSplitView {
                    materialPane
                        .frame(minWidth: 248, idealWidth: 302, maxWidth: 352, maxHeight: .infinity)
                    activityPane
                        .frame(minWidth: 565, maxWidth: .infinity, maxHeight: .infinity)
                }
            } else {
                activityPane
            }
        }
        .background(MontageAppearance.canvas)
        .sheet(item: $appModel.oneSentenceDraft) { draft in
            OneSentenceProductionSheet(draft: draft)
        }
        .sheet(isPresented: $onboardingPresented) { OneSentenceOnboardingView() }
        .sheet(item: $guidedHandoff) { handoff in
            OpenMontageView(onReturnToChat: { guidedHandoff = nil }, guidedHandoff: handoff)
                .frame(minWidth: 940, minHeight: 640)
        }
        .fileImporter(isPresented: $referencePickerPresented, allowedContentTypes: [.movie]) { result in
            guard case .success(let url) = result, !productionRunning, !appModel.isBusy else { return }
            if MontagePrimaryEntry.reference.changeNotice(for: store.state) != nil {
                pendingReferencePath = url.path
                pendingEntry = .reference
            } else {
                selectEntry(.reference, referencePath: url.path)
            }
        }
        .onAppear {
            chatModel.bindComposer(to: store.state.workspaceRoot)
            appModel.resumeOneSentenceAfterReview(chat: chatModel)
        }
        .onChange(of: appModel.currentOpenMontageJob) { _, _ in
            appModel.resumeOneSentenceAfterReview(chat: chatModel)
        }
        .onChange(of: appModel.isBusy) { _, busy in
            if !busy { appModel.resumeOneSentenceAfterReview(chat: chatModel) }
        }
        .onChange(of: appModel.isRunningOneSentence) { _, running in
            if !running { appModel.resumeOneSentenceAfterReview(chat: chatModel) }
        }
        .onChange(of: appModel.oneSentenceAwaitingReply, initial: true) { wasWaiting, waiting in
            if waiting { composerPurpose = .continueTask }
            else if wasWaiting && composerPurpose == .continueTask { composerPurpose = .make }
        }
        .onChange(of: chatModel.composerDraft) { _, draft in
            if draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                appModel.resumeOneSentenceAfterReview(chat: chatModel)
            }
        }
        .onChange(of: chatModel.isRunning) { _, running in
            if !running { appModel.resumeOneSentenceAfterReview(chat: chatModel) }
        }
        .task(id: store.state.workspaceRoot) { appModel.refreshOpenMontageJobsInBackground() }
        .onChange(of: store.state.workspaceRoot) { _, workspaceRoot in
            chatModel.bindComposer(to: workspaceRoot)
        }
        .onChange(of: chatModel.hasFailed) { _, failed in
            if failed { failureSettingsExpanded = false }
        }
        .alert("切换新片制作方式？", isPresented: Binding(
            get: { pendingEntry != nil }, set: { if !$0 { pendingEntry = nil; pendingReferencePath = nil } }
        )) {
            Button("切换制作方式") {
                if let entry = pendingEntry { selectEntry(entry, referencePath: pendingReferencePath) }
                pendingEntry = nil
                pendingReferencePath = nil
            }
            Button("取消", role: .cancel) { pendingEntry = nil; pendingReferencePath = nil }
        } message: {
            Text(pendingEntry?.changeNotice(for: store.state) ?? "只切换制作设置，不自动开始剪辑。")
        }
    }

    private var activityPane: some View {
        let isStartingFresh = chatModel.messages.isEmpty && !chatModel.isRunning
        let showsDetails = !showsGuidedProgress || productionDetailsExpanded || appModel.oneSentenceAwaitingReply || chatModel.hasFailed
        return VStack(spacing: 0) {
            if chatModel.hasFailed {
                DisclosureGroup("制作设置与所选任务（保留）", isExpanded: $failureSettingsExpanded) {
                    contextCard
                }
                .font(.caption).padding(.horizontal, 16).padding(.vertical, 8)
            } else if showsGuidedProgress || contextExpanded || appModel.oneSentenceNotice != nil {
                contextCard
            }
            failureRecovery
            if !isStartingFresh && showsDetails { messageList }
            if let pending = chatModel.pendingProposal { proposalCard(pending) }
            if let notice = chatModel.proposalNotice {
                Text(notice).font(.callout).foregroundStyle(.secondary)
                    .padding(.horizontal, 16).padding(.vertical, 8)
            }
            if showsDetails && !chatModel.toolActivities.isEmpty {
                Divider()
                toolActivitySection
            }
            if !runtime.pendingApprovals.isEmpty {
                Divider()
                permissionSection
            }
            if showsDetails && !chatModel.diagnostics.isEmpty {
                Divider()
                diagnosticSection
            }
            if !productionRunning, !appModel.isPreparingOneSentence,
               !showsGuidedProgress || composerPurpose != .make {
                composer
            } else if isStartingFresh || !showsDetails {
                Spacer(minLength: 0)
            }
            if showsGuidedProgress && composerPurpose == .make {
                Divider()
                GuidedProductionStageTrack(stage: guidedStage)
                    .padding(.horizontal, 20).padding(.vertical, 12)
                    .background(MontageAppearance.surface)
            }
        }
    }

    private var materialPane: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                Label("素材", systemImage: "folder")
                    .font(.system(size: 20, weight: .semibold))
                    .accessibilityAddTraits(.isHeader)
                MontageMaterialScopePicker(store: store, allowsDirectory: projectEntry == .idea,
                                           isDisabled: showsGuidedProgress || productionRunning,
                                           showsConfiguredFolderShortcut: true)
                if projectEntry == .reference { referenceControls }
            }
            .padding(20)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .background(MontageAppearance.surface)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("production-source-pane")
    }

    private var referenceControls: some View {
        VStack(alignment: .leading, spacing: 10) {
            if !store.state.referenceVideoPath.isEmpty {
                Label(URL(fileURLWithPath: store.state.referenceVideoPath).lastPathComponent, systemImage: "film")
                    .lineLimit(1).truncationMode(.middle)
            }
            Button(store.state.referenceVideoPath.isEmpty ? "添加参考片…" : "更换参考片…") {
                referencePickerPresented = true
            }
            .accessibilityIdentifier("chat-choose-reference-video")
            Button("移除参考片") {
                if MontagePrimaryEntry.idea.changeNotice(for: store.state) != nil { pendingEntry = .idea }
                else { selectEntry(.idea) }
            }
        }
        .disabled(showsGuidedProgress || productionRunning || appModel.isBusy)
    }

    // MARK: - 顶部标题/状态

    @ViewBuilder
    private var failureRecovery: some View {
        if case .failed(let detail) = chatModel.phase {
            VStack(alignment: .leading, spacing: 6) {
                Label("本轮对话未完成", systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
                ScrollView {
                    Text(detail).font(.caption).textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }.frame(height: 44)
                Text("已收到的回答和已有任务保留。恢复只填入输入框，默认讨论方案；不会重跑剪辑或工具。")
                    .font(.caption).foregroundStyle(.secondary)
                HStack {
                    Button("恢复上一条指令") {
                        if chatModel.restoreFailedPrompt(workspaceRoot: store.state.workspaceRoot) {
                            composerPurpose = .discuss
                        }
                    }.disabled(!chatModel.canRestoreFailedPrompt(workspaceRoot: store.state.workspaceRoot))
                    if let onOpenSettings { Button("检查本地配置", action: onOpenSettings) }
                    if let onOpenWorkbench { Button("查看已有任务", action: onOpenWorkbench) }
                }.controlSize(.small)
            }
            .padding(12).frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.orange.opacity(0.07))
            .accessibilityElement(children: .contain)
            .accessibilityLabel("对话失败恢复")
        }
    }

    private func proposalCard(_ pending: PendingMontageChatProposal) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Label("待确认的成片方案", systemImage: "film.stack")
                .font(.headline)
            Text("\(pending.proposal.mode.displayName) · \(pending.proposal.targetDurationSeconds.formatted()) 秒 · \(store.state.profile.displayName)")
                .font(.callout)
            if !pending.proposal.idea.isEmpty {
                ScrollView {
                    Text(pending.proposal.idea)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .textSelection(.enabled)
                }
                .frame(maxHeight: 100)
            }
            Text("使用你已选的素材；复刻仍需选择参考片。确认只填写设置，不启动剪辑。")
                .font(.caption)
                .foregroundStyle(.secondary)
            if !store.state.referenceVideoPath.isEmpty && pending.proposal.mode == .create {
                Text("切换为想法剪辑后，会清除制作设置中的参考片选择；原文件不变。")
                    .font(.caption)
                    .foregroundStyle(.orange)
            }
            HStack {
                Button("确认并填入制作设置") {
                    if chatModel.confirmProposal() {
                        chatModel.composerDiscussionOnly = false
                        composerPurpose = .continueTask
                        contextExpanded = true
                    }
                }
                    .buttonStyle(.borderedProminent)
                Button("暂不采用") { chatModel.dismissProposal() }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.accentColor.opacity(0.08))
        .accessibilityElement(children: .contain)
    }

    private var header: some View {
        HStack(spacing: 12) {
            Spacer(minLength: 0)
            if chatModel.isRunning || chatModel.hasFailed || chatModel.stopReason == .cancelled { status }
            if let onOpenWorkbench {
                Button(action: onOpenWorkbench) {
                    Label("继续已有项目", systemImage: "clock.arrow.circlepath")
                }
                    .montageActionGlass()
                    .controlSize(.regular)
                    .accessibilityIdentifier("chat-open-existing-project")
            }
            if productionRunning {
                Button("停止制作", role: .destructive) {
                    appModel.cancelOneSentenceProduction(readBack: true)
                    chatModel.cancel()
                }
            }
            Menu {
                if composerPurpose == .make && projectEntry == .idea {
                    Button("添加参考片…") { referencePickerPresented = true }
                        .disabled(productionRunning || appModel.isPreparingOneSentence || appModel.isBusy)
                        .accessibilityIdentifier("chat-choose-reference-video")
                }
                if showsGuidedProgress {
                    Button(productionDetailsExpanded ? "收起制作详情" : "显示制作详情") { productionDetailsExpanded.toggle() }
                }
                Button("做另一条片", action: beginFresh)
                    .disabled(productionRunning || (chatModel.messages.isEmpty && appModel.currentOneSentenceProject == nil && !chatModel.hasFailed))
                Button("只聊想法") { composerPurpose = .discuss }.disabled(productionRunning)
                Button("给当前任务发指令") { composerPurpose = .continueTask }.disabled(productionRunning)
                if composerPurpose != .make {
                    Button("写新片需求") { composerPurpose = .make }.disabled(productionRunning)
                }
                Button(contextExpanded ? "收起制作设置" : "制作设置") { contextExpanded.toggle() }
                    .disabled(chatModel.hasFailed)
                Button("首次设置…") { onboardingPresented = true }
            } label: {
                Label("更多", systemImage: "ellipsis.circle")
            }
            .fixedSize()
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 8)
    }

    @ViewBuilder
    private var status: some View {
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            if chatModel.isRunning {
                ProgressView()
                    .controlSize(.small)
                    .accessibilityLabel("运行中")
            }
            Text(statusTitle)
                .font(.callout.weight(.medium))
                .foregroundStyle(statusColor)
        }
        .help(statusDetail)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("状态：\(statusTitle)")
        .accessibilityValue(statusDetail)
    }

    private var statusTitle: String {
        switch chatModel.phase {
        case .failed: return "失败"
        case .starting, .running, .retrying: return "运行中"
        case .idle: return chatModel.stopReason == .cancelled ? "已停止" : "空闲"
        }
    }

    private var statusColor: Color {
        if case .failed = chatModel.phase { return .red }
        return chatModel.isRunning ? .accentColor : .secondary
    }

    /// 模型真实状态（phase/sessionID/statusText）拼接；错误与 CLI 缺失
    /// 由 `statusText` 原样携带，不在此处伪造任何连接或审批信息。
    private var statusDetail: String {
        var parts: [String] = []
        if let sessionID = chatModel.sessionID, !sessionID.isEmpty {
            parts.append("会话 \(sessionID)")
        }
        if !chatModel.statusText.isEmpty { parts.append(chatModel.statusText) }
        return parts.joined(separator: " · ")
    }

    // MARK: - 制作上下文卡（共享 Store 的诚实状态）

    /// The ordinary summary shows intake and the canonical workbench task.
    /// Legacy run/Engine details remain inspectable, not mistaken for that task.
    /// 不声称 Engine 已连接、素材已理解或剪辑已完成。
    private var contextCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            if showsGuidedProgress {
                GuidedProductionProgress(stage: guidedStage,
                                         running: appModel.isPreparingOneSentence || productionRunning || appModel.isBusy)
                    .padding(.vertical, 12)
            }
            if let notice = appModel.oneSentenceNotice {
                Text(notice).font(.system(size: 17)).foregroundStyle(.secondary)
                    .accessibilityIdentifier("one-sentence-progress")
            }
            workbenchHandoff
            if contextExpanded || chatModel.hasFailed {
                ScrollView {
                    MontageContextEditorView(store: store, showsMaterialScope: composerPurpose != .make)
                        .padding(.top, 6)
                        .disabled(chatModel.isRunning || appModel.isBusy || appModel.isRunningOneSentence)
                }.frame(maxHeight: 200)
                contextSummary
                if let onOpenSettings { Button("路径与服务设置…", action: onOpenSettings).font(.caption) }
            }
        }
        .padding(24)
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
        .accessibilityLabel("制作上下文")
    }

    private var contextSummary: some View {
        VStack(alignment: .leading, spacing: 3) {
            Text("\(store.state.mode.displayName) · \(store.state.profile.displayName) · 目标时长 \(store.state.targetDurationSeconds.formatted()) 秒")
            Text("素材来源：\(sourceSummary)")
            if store.state.mode == .remake || store.state.mode == .hybrid {
                Text("参考视频：\(store.state.referenceVideoPath.isEmpty ? "未选择" : URL(fileURLWithPath: store.state.referenceVideoPath).lastPathComponent)")
                    .help(store.state.referenceVideoPath)
            }
            DisclosureGroup("技术状态与旧版运行", isExpanded: $technicalDetailsExpanded) {
                technicalSummary.padding(.top, 4)
            }
        }
        .font(.caption)
        .foregroundStyle(.secondary)
    }

    @ViewBuilder
    private var workbenchHandoff: some View {
        if let job = appModel.currentOneSentenceProject, let onOpenWorkbench {
            HStack(spacing: 12) {
                Label(job.projectDisplayTitle, systemImage: "film.stack")
                    .font(.callout.weight(.medium))
                    .lineLimit(1)
                    .help(job.workbenchTitle)
                Spacer(minLength: 0)
                if let handoff = appModel.oneSentenceWorkbenchHandoff {
                    Button(handoff.action == .chooseMusic && job.finishingIntent?.musicMode != nil
                           ? "查看自动配乐" : handoff.action.title) {
                        guard appModel.oneSentenceWorkbenchHandoff == handoff else { return }
                        guidedHandoff = handoff
                    }
                    .montageActionGlass(prominent: true)
                    .controlSize(.large)
                    .accessibilityIdentifier("chat-guided-next-action")
                } else {
                    Button("查看制作进度", action: onOpenWorkbench)
                        .accessibilityIdentifier("chat-open-production-workbench")
                }
            }
        }
    }

    private var technicalSummary: some View {
        VStack(alignment: .leading, spacing: 3) {
            if let source = store.state.materialSource {
                Text("素材路径：\(source.path)").textSelection(.enabled)
            }
            if !store.state.referenceVideoPath.isEmpty {
                Text("参考路径：\(store.state.referenceVideoPath)").textSelection(.enabled)
            }
            Text(engineHealthSummary)
            Text(runProjectionSummary)
            if store.state.runProjection?.nextAction == Phase18AExecutionGuard.boundaryNextAction
                || appModel.phase18aLiveHandoff != nil
                || appModel.phase18aBootstrapDirective != nil {
                if appModel.phase18aBootstrapDirective != nil {
                    Text(runtime.phase18ABootstrapStatus)
                } else {
                    Text(runtime.phase18AExecutionStatus)
                }
            }
            if store.state.runProjection?.nextAction == CandidateReviewExecutionGuard.boundaryNextAction,
               appModel.candidateReviewDirective != nil {
                Text(runtime.candidateReviewStatus)
            }
            if appModel.phase18BExecutionDirective != nil
                || appModel.phase18BWorkflow.phase != .idle {
                Text(runtime.phase18BStatus)
                if let workflowMessage = appModel.phase18BWorkflow.message {
                    Text("Phase18B：\(workflowMessage)")
                }
            }
            referenceReviewSummary
        }
        .font(.caption)
        .foregroundStyle(.secondary)
    }

    private var sourceSummary: String {
        guard let source = store.state.materialSource else { return "未选择" }
        return "\(URL(fileURLWithPath: source.path).lastPathComponent)（\(source.kind)）"
    }

    /// Engine health 只做展示：unknown 绝不伪装成已连接；ready 仅表示 bridge
    /// capabilities 已回读，不代表素材已理解或剪辑完成。
    private var engineHealthSummary: String {
        switch store.state.engineHealth {
        case .unknown: return "Engine 状态：未知（未探测，不视为已连接）"
        case .ready: return "Engine 状态：ready（仅 capabilities 已回读，不代表素材已理解）"
        case .unavailable(let reason): return "Engine 状态：不可用（\(reason.text)）"
        }
    }

    /// run/gate 全部绑定同一投影：无投影时明示等待 canonical 回读，绝不虚构。
    private var runProjectionSummary: String {
        guard let projection = store.state.runProjection else {
            return "当前 run：无可信运行投影/等待 canonical 回读"
        }
        var text = "当前 run：\(projection.runID) · next_action \(projection.nextAction)"
        if let gate = projection.approvalGate { text += " · gate \(gate)" }
        return text
    }

    /// canonical 审片摘要：只有 AppModel 发布的 referenceReviewReadback
    /// （Bridge internal 全链路验证后）才显示“已回读”；没有回读时
    /// remake/hybrid 只显示“无 canonical 参考审片回读”，绝不声称已理解。
    /// 不复制 ContentView 的完整 shot 卡（NewRun 已有）。
    @ViewBuilder
    private var referenceReviewSummary: some View {
        if let readback = appModel.referenceReviewReadback {
            Text(ReferenceReviewChatSummaryModel(readback: readback).text)
        } else if store.state.mode == .remake || store.state.mode == .hybrid {
            Text(ReferenceReviewChatSummaryModel.noReadbackText)
        }
    }

    // MARK: - 消息区

    private var messageList: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(spacing: 14) {
                    if chatModel.messages.isEmpty {
                        emptyState
                    } else {
                        ForEach(chatModel.messages, id: \.id) { message in
                            MessageBubbleView(message: message)
                                .id(message.id)
                        }
                    }
                }
                .padding(16)
            }
            .onChange(of: chatModel.messages) { _, messages in
                guard let lastID = messages.last?.id else { return }
                withAnimation(reduceMotion ? nil : .easeOut(duration: 0.15)) {
                    proxy.scrollTo(lastID, anchor: .bottom)
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(MontageAppearance.surface)
    }

    private var emptyState: some View {
        Text("正在打开对话…").foregroundStyle(.secondary)
        .frame(maxWidth: .infinity)
    }

    // MARK: - 工具活动（与消息独立显示）

    private var toolActivitySection: some View {
        ToolActivityPanel(activities: chatModel.toolActivities)
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(nsColor: .windowBackgroundColor))
    }

    private var permissionSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label("等待你的确认", systemImage: "hand.raised.fill")
                .font(.caption.weight(.semibold))
                .foregroundStyle(.orange)
            ForEach(runtime.pendingApprovals) { approval in
                VStack(alignment: .leading, spacing: 6) {
                    if let sequence = approval.phase18ASequence,
                       let total = approval.phase18ATotalSteps {
                        Label("\(approval.phase18AGuard?.displayName ?? "受控执行")精确步骤 #\(sequence)/\(total)", systemImage: "link.badge.plus")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(.orange)
                    }
                    Text(approval.summary)
                        .font(.callout.weight(.medium))
                    if let target = approval.target {
                        Text(target)
                            .font(.caption.monospaced())
                            .foregroundStyle(.secondary)
                            .lineLimit(2)
                    }
                    DisclosureGroup("查看参数") {
                        Text(approval.inputPreview)
                            .font(.caption.monospaced())
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.top, 4)
                    }
                    HStack {
                        Button("允许一次") { runtime.allowOnce(approval.id) }
                            .buttonStyle(.borderedProminent)
                        Button("拒绝", role: .destructive) { runtime.deny(approval.id) }
                            .buttonStyle(.bordered)
                    }
                    .controlSize(.small)
                }
                .padding(10)
                .background(Color(nsColor: .controlBackgroundColor))
                .clipShape(RoundedRectangle(cornerRadius: 8))
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(nsColor: .windowBackgroundColor))
    }

    /// Claude CLI/协议诊断必须对用户可见，尤其是权限拒绝、协议错误和终态
    /// 失败；只展示最近三条以免挤占主对话区域，完整状态仍保留在模型中。
    private var diagnosticSection: some View {
        VStack(alignment: .leading, spacing: 5) {
            Label("诊断", systemImage: "exclamationmark.triangle")
                .font(.caption.weight(.semibold))
                .foregroundStyle(.orange)
            ForEach(Array(chatModel.diagnostics.suffix(3).enumerated()), id: \.offset) { entry in
                Text(entry.element)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(3)
                    .textSelection(.enabled)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(nsColor: .windowBackgroundColor))
        .accessibilityElement(children: .contain)
        .accessibilityLabel("对话诊断")
    }

    // MARK: - 剪辑需求与操作栏

    private var composer: some View {
        VStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 16) {
                Text(composerPurpose == .make ? "剪辑需求" : (appModel.oneSentenceAwaitingReply ? "补充本次制作要求" : composerPurpose.title))
                    .font(.system(size: composerPurpose == .make ? 28 : 17, weight: .semibold))
                    .accessibilityAddTraits(.isHeader)
                if !appModel.canStartChat {
                    Label("请先检查工作区设置", systemImage: "exclamationmark.triangle")
                        .font(.callout)
                        .foregroundStyle(.orange)
                }
                briefEditor
            }
            .padding(.horizontal, 24)
            .padding(.vertical, 22)
            .frame(maxWidth: .infinity, alignment: .leading)
            if composerPurpose == .make { Spacer(minLength: 0) }
            Divider()
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 14) {
                    if composerPurpose == .make { guidedMusicControl }
                    Spacer(minLength: 0)
                    sendButton
                }
                VStack(alignment: .trailing, spacing: 12) {
                    if composerPurpose == .make { guidedMusicControl }
                    sendButton
                }
                .frame(maxWidth: .infinity, alignment: .trailing)
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 12)
            .background(MontageAppearance.surface)
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("production-brief-pane")
    }

    private var briefEditor: some View {
        TextEditor(text: $chatModel.composerDraft)
            .font(.system(size: 22))
            .scrollContentBackground(.hidden)
            .frame(minHeight: 74, maxHeight: composerPurpose == .make ? 152 : 105)
            .padding(14)
            .background(MontageAppearance.surface, in: RoundedRectangle(cornerRadius: 12))
            .overlay {
                RoundedRectangle(cornerRadius: 12).strokeBorder(Color(nsColor: .separatorColor))
                    .allowsHitTesting(false)
            }
            .overlay(alignment: .topLeading) {
                if trimmedDraft.isEmpty {
                    Text(composerPlaceholder)
                        .font(.system(size: 20))
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 19)
                        .padding(.vertical, 16)
                        .allowsHitTesting(false)
                        .accessibilityHidden(true)
                }
            }
            .accessibilityLabel("对话输入")
    }

    private var sendButton: some View {
        Button(action: send) {
            Label(composerPurpose == .make ? "开始剪辑" : "发送消息", systemImage: "play.fill")
                .font(.system(size: 18, weight: .semibold))
                .padding(.horizontal, 8).padding(.vertical, 4)
        }
        .montageActionGlass(prominent: true)
        .buttonBorderShape(.capsule)
        .controlSize(.large)
        .disabled(!canSend)
        .keyboardShortcut(.return, modifiers: [.command])
        .help("⌘⏎")
        .accessibilityHint(sendDisabledReason ?? "进入制作确认")
    }

    private var guidedMusicControl: some View {
        HStack(spacing: 13) {
            Button("本地自动配乐") { musicMode = .local }
                .font(.system(size: 17, weight: musicMode == .local ? .semibold : .regular))
                .accessibilityAddTraits(musicMode == .local ? .isSelected : [])
            Slider(value: Binding(
                get: { musicMode == .local ? 0 : 1 },
                set: { musicMode = $0 == 0 ? .local : .online }
            ), in: 0...1, step: 1) {
                Text("自动配乐来源")
            }
            .labelsHidden()
            .frame(width: 100)
            .accessibilityValue(musicMode.title)
            .accessibilityIdentifier("guided-music-source")
            Button("AI 自动找音乐") { musicMode = .online }
                .font(.system(size: 17, weight: musicMode == .online ? .semibold : .regular))
                .accessibilityAddTraits(musicMode == .online ? .isSelected : [])
        }
        .buttonStyle(.borderless)
        .controlSize(.large)
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
        .montageGlassSurface(in: Capsule())
        .disabled(appModel.isPreparingOneSentence || appModel.isBusy)
    }

    private var composerPlaceholder: String {
        guard composerPurpose == .make else { return "输入消息…" }
        return projectEntry == .reference
            ? "想参考这条片子的哪些地方？例如沿用开头节奏，用我的素材重剪。"
            : "用这些素材剪一条 45 秒的短片，开头安静，后半段轻快。"
    }

    // MARK: - 动作

    private func beginFresh() {
        appModel.cancelOneSentenceProduction(readBack: true)
        chatModel.newConversation()
        productionDetailsExpanded = false
        composerPurpose = .make
    }

    private func selectEntry(_ entry: MontagePrimaryEntry, referencePath: String? = nil) {
        if entry.select(store: store, chat: chatModel, isBusy: appModel.isBusy || appModel.isPreparingOneSentence || appModel.isRunningOneSentence) {
            if let referencePath, entry == .reference { store.updateReferenceVideo(referencePath) }
            composerPurpose = .make
        }
    }

    private func send() {
        let text = trimmedDraft
        guard canSend else { return }
        if composerPurpose == .continueTask, appModel.oneSentenceAwaitingReply {
            if !appModel.continueOneSentenceWithAnswer(text, chat: chatModel) {
                appModel.message = "当前制作已变化。请打开制作项目核对，草稿已保留。"
            }
            return
        }
        if composerPurpose == .make {
            let useReference = projectEntry == .reference
            let selectedMusicMode = musicMode
            Task { await appModel.prepareOneSentenceProduction(text, explicitlyUsesReference: useReference, musicMode: selectedMusicMode) }
            return
        }
        appModel.cancelOneSentenceProduction()
        chatModel.composerDraft = ""
        let discussing = composerPurpose == .discuss
        chatModel.composerDiscussionOnly = discussing
        let workspace = store.state.workspaceRoot
        Task { await chatModel.send(text, discussionOnly: discussing, expectedWorkspaceRoot: workspace) }
    }

    /// 发送禁用的诚实原因（UI 提示）；nil 表示当前可发送。
    private var sendDisabledReason: String? {
        if chatModel.isRunning || appModel.isRunningOneSentence || appModel.isPreparingOneSentence || appModel.isBusy {
            return "正在处理当前任务，完成后可发送"
        }
        if let materialScopeIssue { return materialScopeIssue }
        if trimmedDraft.isEmpty { return "输入为空，无法发送" }
        if !appModel.canStartChat {
            return "对话上下文无效，请检查工作区和制作设置"
        }
        return nil
    }
}

/// Keep the complete activity history reachable without consuming the message
/// viewport as a multi-stage conversation adds tool calls.
struct ToolActivityPanel: View {
    let activities: [ClaudeToolActivity]
    @State private var isExpanded: Bool

    init(activities: [ClaudeToolActivity], isExpanded: Bool = false) {
        self.activities = activities
        _isExpanded = State(initialValue: isExpanded)
    }

    var body: some View {
        DisclosureGroup("工具活动（\(activities.count)）", isExpanded: $isExpanded) {
            ToolActivityHistory(activities: activities).frame(height: 160)
        }
        .font(.caption)
    }
}

/// Native scrolling avoids macOS 27's SwiftUI ForEach accessibility scroll
/// trap. Rows remain individually accessible and retain identity on updates.
struct ToolActivityHistory: NSViewRepresentable {
    let activities: [ClaudeToolActivity]

    func makeNSView(context: Context) -> ToolActivityScrollView {
        ToolActivityScrollView()
    }

    func updateNSView(_ view: ToolActivityScrollView, context: Context) {
        view.update(activities)
    }
}

final class ToolActivityScrollView: NSScrollView {
    private final class Document: NSView {
        override var isFlipped: Bool { true }
    }

    private let stack = NSStackView()
    private(set) var rows: [NSHostingView<ToolActivityRowView>] = []

    init() {
        super.init(frame: .zero)
        hasVerticalScroller = true
        drawsBackground = false
        borderType = .noBorder
        let document = Document()
        document.translatesAutoresizingMaskIntoConstraints = false
        documentView = document
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 6
        stack.translatesAutoresizingMaskIntoConstraints = false
        document.addSubview(stack)
        NSLayoutConstraint.activate([
            document.widthAnchor.constraint(equalTo: contentView.widthAnchor),
            stack.leadingAnchor.constraint(equalTo: document.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: document.trailingAnchor),
            stack.topAnchor.constraint(equalTo: document.topAnchor, constant: 6),
            stack.bottomAnchor.constraint(equalTo: document.bottomAnchor),
        ])
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) is not supported") }

    func update(_ activities: [ClaudeToolActivity]) {
        let existing = Dictionary(uniqueKeysWithValues: rows.map { ($0.rootView.activity.id, $0) })
        let next = activities.map { activity in
            if let row = existing[activity.id] {
                if row.rootView.activity != activity { row.rootView = ToolActivityRowView(activity: activity) }
                return row
            }
            let row = NSHostingView(rootView: ToolActivityRowView(activity: activity))
            row.translatesAutoresizingMaskIntoConstraints = false
            return row
        }
        if rows.map({ $0.rootView.activity.id }) != activities.map(\.id) {
            for row in rows { stack.removeArrangedSubview(row); row.removeFromSuperview() }
            for row in next {
                stack.addArrangedSubview(row)
                row.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
            rows = next
        }
    }
}

/// 单条消息气泡：角色标签 + 文本 + streaming indicator。
/// 角色与按钮都带 accessibility；颜色全部使用语义色，随 light/dark 切换。
struct MessageBubbleView: View {
    let message: ChatMessage

    private var isUser: Bool {
        switch message.role {
        case .user: return true
        case .assistant: return false
        default: return false
        }
    }

    private var roleLabel: String {
        switch message.role {
        case .user: return "你"
        case .assistant: return "剪辑助手"
        default: return "助手"
        }
    }

    private var bubbleColor: Color {
        isUser ? Color.accentColor.opacity(0.18) : Color(nsColor: .controlBackgroundColor)
    }

    var body: some View {
        HStack(alignment: .bottom, spacing: 10) {
            if isUser { Spacer(minLength: 48) }
            VStack(alignment: isUser ? .trailing : .leading, spacing: 4) {
                Text(roleLabel)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .accessibilityHidden(true)
                HStack(alignment: .bottom, spacing: 6) {
                    Text(message.text)
                        .textSelection(.enabled)
                        .padding(10)
                        .background(bubbleColor)
                        .clipShape(RoundedRectangle(cornerRadius: 10))
                        .overlay(
                            RoundedRectangle(cornerRadius: 10)
                                .stroke(Color(nsColor: .separatorColor).opacity(0.5), lineWidth: 0.5)
                        )
                    if message.isStreaming {
                        ProgressView()
                            .controlSize(.small)
                            .accessibilityHidden(true)
                    }
                }
            }
            if !isUser { Spacer(minLength: 48) }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(roleLabel)消息：\(message.text)")
        .accessibilityValue(message.isStreaming ? "正在生成" : "")
    }
}

/// Chat 上下文卡的 canonical 审片摘要纯展示模型：只接受已由 AppModel 发布
/// （Bridge canonical 全链路验证后）的 ReferenceReviewReadback，固定输出
/// gate/audio 人话标签与 shots/frames/reviewer/短 SHA；绝不从 untrusted
/// 投影构造，也不复制 ContentView 的完整 shot 卡（NewRun 已有）。
struct ReferenceReviewChatSummaryModel: Equatable {
    /// 固定 gate 人话标签：结构/覆盖/SHA 门，不等于人工审核。
    static let gateScopeHumanText = "结构/覆盖/SHA 门，不等于人工审核"
    /// 固定音频标签：canonical 收据恒为 audio_not_reviewed。
    static let audioNotReviewedText = "音频未审核"
    /// 没有 readback 时 remake/hybrid 的诚实占位：不声称已理解。
    static let noReadbackText = "无 canonical 参考审片回读"

    let text: String
    let shotCount: Int
    let frameCount: Int
    let reviewer: String
    let gateScopeHumanText: String
    let audioStatusText: String
    let reviewSHA256Short: String

    init(readback: ReferenceReviewReadback) {
        shotCount = readback.shotCount
        frameCount = readback.frameCount
        reviewer = readback.reviewer
        gateScopeHumanText = Self.gateScopeHumanText
        audioStatusText = Self.audioNotReviewedText
        reviewSHA256Short = Self.shortSHA(readback.referenceFrameReviewSHA256)
        text = "canonical 审片已回读：shots \(shotCount) · frames \(frameCount) · reviewer \(reviewer) · \(gateScopeHumanText) · \(audioStatusText) · review_sha \(reviewSHA256Short)"
    }

    static func shortSHA(_ value: String) -> String {
        value.count >= 12 ? String(value.prefix(12)) : "—"
    }
}

/// 工具活动行的纯展示模型：不解析 300 字符 detail 猜测 artifact/complete。
/// runProjection / referenceReviewProjection 都只是 tool_result 解析出的
/// untrusted 投影，不是 App canonical readback：
/// - 只有 review 投影：显示“strict review 收据投影，等待 App canonical
///   回读”+ shots/frames/短 SHA，绝不写已验证/已理解/完成/complete/
///   canonical 已确认；
/// - run + review 两类投影同时出现（AppModel exact commit 会拒绝该组合）：
///   两者都标为待回读，并明确“同时出现两类投影/信任冲突待App拒绝或核对”，
///   不冒充任何一方可信；
/// - 无 review 投影时保持原 run 逻辑；无投影明示“无可信运行投影/等待
///   canonical 回读”。可信当前状态只在顶部 Store 的 runProjection 与
///   AppModel 的 referenceReviewReadback；工具成功绝不等于时间线/交付完成。
struct ToolActivityRowModel: Equatable {
    static let noProjectionText = "无可信运行投影/等待 canonical 回读"
    static let toolProjectionPrefix = "工具返回投影，canonical 回读待确认"
    static let completionFootnote = "工具成功不等于时间线/交付完成"
    static let interruptionFootnote = "工具结果未确认；已开始的操作不代表已撤销，请查看任务回执。"
    /// strict review 收据投影（untrusted）固定前缀：等待 App canonical 回读。
    static let reviewProjectionPrefix = "strict review 收据投影，等待 App canonical 回读"
    /// run + review 两类投影同时出现：信任冲突，待 App 拒绝或核对。
    static let dualProjectionConflictText = "同时出现两类投影/信任冲突待App拒绝或核对"

    let stateTitle: String
    let projectionText: String
    /// 成功与中断分别说明完成边界；不据会话终止推断操作撤销。
    let completionFootnote: String?

    init(activity: ClaudeToolActivity) {
        stateTitle = ToolActivityRowModel.stateTitle(for: activity.state)
        if let reviewProjection = activity.referenceReviewProjection {
            let reviewParts = [
                Self.reviewProjectionPrefix,
                "shots \(reviewProjection.shotCount)",
                "frames \(reviewProjection.frameCount)",
                "review_sha \(Self.shortSHA(reviewProjection.referenceFrameReviewSHA256))",
            ]
            if let runProjection = activity.runProjection {
                var parts = [Self.dualProjectionConflictText]
                parts.append(contentsOf: reviewParts)
                parts.append(contentsOf: [
                    Self.toolProjectionPrefix,
                    "run_id \(runProjection.runID)",
                    "next_action \(runProjection.nextAction)",
                ])
                if let gate = runProjection.approvalGate { parts.append("gate \(gate)") }
                projectionText = parts.joined(separator: " · ")
            } else {
                projectionText = reviewParts.joined(separator: " · ")
            }
        } else if let projection = activity.runProjection {
            var parts = [Self.toolProjectionPrefix, "run_id \(projection.runID)", "next_action \(projection.nextAction)"]
            if let gate = projection.approvalGate { parts.append("gate \(gate)") }
            projectionText = parts.joined(separator: " · ")
        } else {
            projectionText = Self.noProjectionText
        }
        switch activity.state {
        case .succeeded: completionFootnote = Self.completionFootnote
        case .interrupted: completionFootnote = Self.interruptionFootnote
        case .running, .failed: completionFootnote = nil
        }
    }

    static func stateTitle(for state: ClaudeToolActivityState) -> String {
        switch state {
        case .running: return "运行中"
        case .succeeded: return "成功"
        case .failed: return "失败"
        case .interrupted: return "已中断"
        }
    }

    /// 短 SHA：与 ContentView 展示惯例一致（≥12 位取前缀，否则 "—"）。
    static func shortSHA(_ value: String) -> String {
        value.count >= 12 ? String(value.prefix(12)) : "—"
    }
}

/// 工具活动行：独立于消息区显示 name/detail/state + 结构化 run/gate 投影。
struct ToolActivityRowView: View {
    let activity: ClaudeToolActivity

    private var model: ToolActivityRowModel { ToolActivityRowModel(activity: activity) }

    private var stateColor: Color {
        switch activity.state {
        case .running: return .accentColor
        case .succeeded: return .green
        case .failed: return .red
        case .interrupted: return .secondary
        }
    }

    @ViewBuilder
    private var stateIndicator: some View {
        switch activity.state {
        case .running:
            ProgressView()
                .controlSize(.small)
                .accessibilityHidden(true)
        case .succeeded:
            Image(systemName: "checkmark.circle.fill")
                .foregroundStyle(.green)
                .accessibilityHidden(true)
        case .failed:
            Image(systemName: "xmark.circle.fill")
                .foregroundStyle(.red)
                .accessibilityHidden(true)
        case .interrupted:
            Image(systemName: "pause.circle")
                .foregroundStyle(.secondary)
                .accessibilityHidden(true)
        }
    }

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            stateIndicator
                .frame(width: 18)
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 8) {
                    Text(activity.name)
                        .font(.callout.weight(.medium))
                        .lineLimit(1)
                    Spacer(minLength: 8)
                    Text(model.stateTitle)
                        .font(.caption)
                        .foregroundStyle(stateColor)
                        .lineLimit(1)
                }
                Text(model.projectionText)
                    .font(.caption2)
                    .monospaced()
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                if let footnote = model.completionFootnote {
                    Text(footnote)
                        .font(.caption2)
                        .foregroundStyle(.tertiary)
                }
                if !activity.detail.isEmpty {
                    Text(activity.detail)
                        .font(.caption2)
                        .foregroundStyle(.tertiary)
                        .lineLimit(2)
                        .textSelection(.enabled)
                }
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("工具活动 \(activity.name)")
        .accessibilityValue("状态 \(model.stateTitle)，\(model.projectionText)")
    }
}
