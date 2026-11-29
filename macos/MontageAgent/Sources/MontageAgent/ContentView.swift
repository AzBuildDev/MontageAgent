import SwiftUI
import AppKit
import UniformTypeIdentifiers

/// 根侧边栏 section 的确定性子集与显示元数据。
/// `allCases`（声明顺序）、`title`、`systemImage` 是唯一事实来源，
/// 侧栏 UI 与回归测试都从这里派生，避免文案分叉。
enum AppSection: Hashable, CaseIterable, Identifiable {
    case chat, retrieval, openMontage, dashboard, runs, newRun, settings

    var id: Self { self }

    var title: String {
        switch self {
        case .chat: return "对话"
        case .retrieval: return "素材检索"
        case .openMontage: return "制作工作台"
        case .dashboard: return "仪表盘"
        case .runs: return "运行"
        case .newRun: return "新建运行"
        case .settings: return "设置"
        }
    }

    var systemImage: String {
        switch self {
        case .chat: return "bubble.left.and.bubble.right"
        case .retrieval: return "magnifyingglass"
        case .openMontage: return "rectangle.stack.badge.play"
        case .dashboard: return "rectangle.grid.2x2"
        case .runs: return "film.stack"
        case .newRun: return "plus.circle"
        case .settings: return "gearshape"
        }
    }
}

/// 根侧边栏的纯路由状态。选择是同步、幂等、无副作用的：
/// 重复点击当前 section 不会改变任何状态，也不会触发 Bridge、
/// 文件 I/O、Resolve 或清空业务状态。
struct AppNavigationState: Equatable {
    var section: AppSection

    init(section: AppSection = .chat) {
        self.section = section
    }

    /// 切换到目标 section。幂等：目标与当前相同时不产生任何变化。
    /// - Returns: 状态是否实际发生变化。
    @discardableResult
    mutating func select(_ newSection: AppSection) -> Bool {
        guard newSection != section else { return false }
        section = newSection
        return true
    }
}

/// 显式侧栏行：点击只提交 `AppNavigationState.select(_:)`（纯状态切换，
/// 不触发 Bridge、文件 I/O、Resolve 或业务状态清理）。行由显式 `Button`
/// 渲染，不使用 `List(selection:)`——macOS 上非可空 selection Binding 的
/// `List` 重载（`@_disfavoredOverload`）在真实窗口里会把根侧栏/详情渲染成空白。
struct SidebarRowView: View {
    @Environment(\.locale) private var locale
    let section: AppSection
    let isSelected: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 10) {
                Image(systemName: section.systemImage)
                    .frame(width: 20)
                MontageLocalizedText(section.title)
                Spacer(minLength: 0)
            }
            .padding(.vertical, 5)
            .padding(.horizontal, 8)
            .contentShape(Rectangle())
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 6)
                    .fill(isSelected ? Color.accentColor.opacity(0.22) : Color.clear)
            )
            .foregroundStyle(isSelected ? Color.accentColor : Color.primary)
        }
        .buttonStyle(.plain)
        .accessibilityLabel(MontageLanguage(locale: locale).text(section.title))
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }
}

struct ContentView: View {
    @EnvironmentObject private var model: AppModel
    @State private var navigation = AppNavigationState()

    /// 固定侧栏宽度（与旧 NavigationSplitView 默认宽度接近）。
    private let sidebarWidth: CGFloat = 240

    var body: some View {
        HStack(spacing: 0) {
            sidebar
            Divider()
            detail
        }
        // WindowGroup 的根 SwiftUI 容器默认是透明的。在部分 macOS
        // 外观/窗口组合下，透明根层会与 label 颜色解析脱节，最终表现为
        // 窗口背景和选中块存在，但文字与 detail 看起来全空。显式绘制
        // 动态 window background，使 light/dark appearance 下背景与标签保持同步。
        .background(Color(nsColor: .windowBackgroundColor))
    }

    /// 固定双栏左侧：标题 + 显式 Button 列表。不使用 `NavigationSplitView`/
    /// `NavigationStack`/`List(selection:)`——macOS 真实窗口里这些根容器会把
    /// 侧栏/详情渲染成空白，且自带左上角 sidebar toggle。
    private var sidebar: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text("Montage Agent")
                .font(.headline)
                .padding(.horizontal, 12)
                .padding(.top, 14)
                .padding(.bottom, 10)
            ForEach(AppSection.allCases) { section in
                SidebarRowView(section: section, isSelected: navigation.section == section) {
                    _ = navigation.select(section)
                }
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 10)
        .padding(.bottom, 10)
        .frame(width: sidebarWidth, alignment: .leading)
    }

    /// 固定双栏右侧：根据非空 `navigation.section` 直接渲染对应视图，
    /// 撑满剩余空间；message overlay 保留在详情之上。
    private var detail: some View {
        Group {
            switch navigation.section {
            case .chat: ContentViewDetail.chat(store: model.orchestrationStore,
                onOpenSettings: { _ = navigation.select(.settings) },
                onOpenWorkbench: { _ = navigation.select(.openMontage) })
            case .retrieval: RetrievalView(onOpenNewRun: { _ = navigation.select(.newRun) })
            case .openMontage: OpenMontageView(onReturnToChat: { _ = navigation.select(.chat) })
            case .dashboard: DashboardView()
            case .runs: RunsView()
            case .newRun: ContentViewDetail.newRun(store: model.orchestrationStore)
            case .settings: SettingsView()
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .overlay(alignment: .bottom) {
            if let message = model.message {
                MontageLocalizedText(message)
                    .font(.callout)
                    .foregroundStyle(.red)
                    .padding(10)
                    .background(.thinMaterial)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                    .padding()
            }
        }
    }
}

/// ContentView 的详情路由工厂：Chat 与 NewRun 必须显式收到同一个
/// orchestrationStore（AppModel 的唯一 store），各自不得再维护
/// mode/profile/duration/idea/source/reference 的副本。
/// 测试可经此工厂断言两个视图观察到同一 store 实例。
enum ContentViewDetail {
    static func chat(store: MontageOrchestrationStore, onOpenSettings: (() -> Void)? = nil,
                     onOpenWorkbench: (() -> Void)? = nil) -> ChatView {
        ChatView(store: store, onOpenWorkbench: onOpenWorkbench, onOpenSettings: onOpenSettings)
    }

    static func newRun(store: MontageOrchestrationStore) -> NewRunView {
        NewRunView(store: store)
    }
}

// MARK: - 上下文完整性纯判定（Chat 发送门 / NewRun 提示共用）

/// 制作上下文完整性的纯判定：`MontageContextSnapshot` 能由 state 生成即
/// ready；否则给出精确缺项文案（fail closed），绝不等到点击发送后才失败。
/// 不接 UI/Bridge/Claude/Resolve，不做文件 I/O。
enum MontageContextReadiness: Equatable {
    /// snapshot 无效但缺项无法归因到具体字段时的兜底文案（fail closed 永不
    /// 出现 missing([]) 空列表）。
    static let genericInvalidMessage = "上下文字段无效"

    case ready
    case missing([String])

    var isReady: Bool {
        if case .ready = self { return true }
        return false
    }

    static func readiness(state: MontageOrchestrationState) -> MontageContextReadiness {
        guard (try? MontageContextSnapshot(state: state)) != nil else {
            let items = missingItems(state)
            return .missing(items.isEmpty ? [genericInvalidMessage] : items)
        }
        return .ready
    }

    /// 缺项文案与 `MontageContextSnapshot` 的关键校验逐项对齐（非绝对路径/
    /// 超长/NUL/坏 SHA/非法 run 投影），顺序固定：workspace → 素材来源 →
    /// 时长 → mode 必填字段 → SHA → run 投影。
    static func missingItems(_ state: MontageOrchestrationState) -> [String] {
        var items: [String] = []
        if !MontageContextSnapshot.isAbsolutePath(state.workspaceRoot) {
            items.append("工作区未配置")
        }
        if state.materialSource == nil {
            items.append("未选择素材来源")
        } else if let source = state.materialSource {
            if !MontageContextSnapshot.isAbsoluteFilePath(source.path) {
                items.append("素材来源路径无效（需绝对文件路径）")
            }
            if !MontageContextSnapshot.pathIsWithinBound(source.path) {
                items.append("素材来源路径过长（>4096 UTF-8 字节）")
            }
            if let local = source.localBinding {
                if !local.isValid(workspaceRoot: state.workspaceRoot) { items.append("本地素材库绑定无效，请重新选择") }
                if state.mode == .remake || state.mode == .hybrid { items.append("本地素材库暂不支持参考复刻，请使用按想法制作") }
            }
        }
        if !(state.targetDurationSeconds.isFinite
            && state.targetDurationSeconds > 0
            && state.targetDurationSeconds <= MontageContextSnapshot.maxTargetDurationSeconds) {
            items.append("目标时长无效（需 >0 且 ≤3600 秒）")
        }
        switch state.mode {
        case .create, .hybrid:
            if !MontageContextSnapshot.isNonBlank(state.idea) {
                items.append("缺少想法（\(state.mode.displayName) 必填）")
            } else if !MontageContextSnapshot.isValidIdeaContent(state.idea) {
                items.append("想法内容无效（含 NUL 或超过 10,000 字符）")
            }
        case .discover, .remake:
            break
        }
        switch state.mode {
        case .remake, .hybrid:
            if state.referenceVideoPath.isEmpty {
                items.append("缺少参考视频（\(state.mode.displayName) 必填）")
            } else if !MontageContextSnapshot.isAbsoluteFilePath(state.referenceVideoPath) {
                items.append("参考视频路径无效（需绝对文件路径）")
            } else if !MontageContextSnapshot.pathIsWithinBound(state.referenceVideoPath) {
                items.append("参考视频路径过长（>4096 UTF-8 字节）")
            }
        case .create, .discover:
            break
        }
        if let sha = state.materialSource?.expectedSHA256,
           !MontageContextSnapshot.isValidSHA256(sha) {
            items.append("素材 SHA 无效")
        }
        if let projection = state.runProjection {
            if !MontageRunProjection.isValidRunID(projection.runID) {
                items.append("运行 ID 无效")
            }
            if !MontageRunProjection.isValidNextAction(projection.nextAction) {
                items.append("next_action 无效")
            }
            if let gate = projection.approvalGate,
               !MontageRunProjection.isValidApprovalGate(gate) {
                items.append("审批 gate 无效")
            }
            if !MontageRunProjection.isApprovalGateConsistent(
                nextAction: projection.nextAction,
                approvalGate: projection.approvalGate
            ) {
                items.append("next_action/gate 不自洽")
            }
        }
        return items
    }
}

// MARK: - 可复用结构化上下文编辑器（Chat/NewRun 共享）

/// Chat 与 NewRun 共用的结构化上下文编辑器：所有产品输入直接读写
/// `MontageOrchestrationStore`（单一事实来源），本视图不维护
/// mode/profile/duration/idea/source/reference 的本地副本。
/// - 入口精确取自 `MontageEntryMode.allCases`（4 项），profile 精确取自
///   `MontageProductionProfile.allCases`（3 项），不硬编码字符串数组；
/// - 目标时长 0<seconds<=3600（Store 闭合 mutation 拒绝越界输入）；
/// - 素材来源 database/inventory 二选一 + 窗口附属异步文件选择，选择结果写
///   `MontageMaterialSource`（database 不伪造 expectedSHA，恒为 nil）；
/// - idea 只在 create/hybrid 展示，reference 只在 remake/hybrid 展示（movie
///   picker）；mode 切换的字段归一化与 stale run/gate 作废由 Store 状态机保证。
struct MontageContextEditorView: View {
    @EnvironmentObject private var model: AppModel
    @ObservedObject var store: MontageOrchestrationStore
    @State private var sourcePickerKind = "database"
    @State private var sourcePickerPresented = false
    @State private var sourcePickerError: String?

    /// 编辑器事实源：与 `MontageEntryMode.allCases` / `MontageProductionProfile.allCases`
    /// 恒等，测试据此断言 picker 不使用游离字符串数组。
    static var modeOptions: [MontageEntryMode] { MontageEntryMode.allCases }
    static var profileOptions: [MontageProductionProfile] { MontageProductionProfile.allCases }
    static let databaseSourceExtensions = ["sqlite", "sqlite3", "db"]
    static var databaseSourceContentTypes: [UTType] {
        databaseSourceExtensions.compactMap { UTType(filenameExtension: $0) } + [.database]
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            DisclosureGroup("更多制作模式") {
                Picker("入口", selection: modeBinding) {
                    ForEach(Self.modeOptions) { mode in
                        Text("\(mode.rawValue) · \(mode.displayName)").tag(mode)
                    }
                }
                Picker("成片类型", selection: profileBinding) {
                    ForEach(Self.profileOptions) { profile in
                        Text("\(profile.rawValue) · \(profile.displayName)").tag(profile)
                    }
                }
            }
            durationRow
            sourceRow
            if store.state.mode == .create || store.state.mode == .hybrid {
                TextField("成片方向（也可以在下方对话中描述）", text: ideaBinding, axis: .vertical)
                    .lineLimit(2...4)
            }
            if store.state.mode == .remake || store.state.mode == .hybrid {
                referenceRow
            }
        }
        .fileImporter(isPresented: $sourcePickerPresented,
                      allowedContentTypes: sourcePickerKind == "local_verified_fts" ? [.folder] : (sourcePickerKind == "database" ? Self.databaseSourceContentTypes : [.json])) { result in
            switch result {
            case .success(let url):
                if sourcePickerKind == "local_verified_fts" {
                    Task {
                        if !(await model.bindLocalProductionSource(mediaRoot: url.path)) {
                            sourcePickerError = model.message ?? "本地素材库未绑定，请检查当前索引和素材目录。"
                        }
                    }
                } else {
                    store.updateMaterialSource(Self.selectedSource(url: url, kind: sourcePickerKind))
                }
            case .failure(let error):
                let cocoa = error as NSError
                if cocoa.domain != NSCocoaErrorDomain || cocoa.code != NSUserCancelledError {
                    sourcePickerError = error.localizedDescription
                }
            }
        }
        .alert("选择素材失败", isPresented: Binding(
            get: { sourcePickerError != nil }, set: { if !$0 { sourcePickerError = nil } }
        )) {
            Button("好") { sourcePickerError = nil }
        } message: { Text(sourcePickerError ?? "") }
    }

    // MARK: 时长

    @ViewBuilder private var durationRow: some View {
        TextField("目标时长（秒）", value: durationBinding, format: .number)
            .frame(width: 140)
        Text("先设定大概时长，可在执行剪辑前调整；大于 0 秒，不超过 3600 秒。")
            .font(.caption)
            .foregroundStyle(.secondary)
    }

    // MARK: 素材来源

    private var sourceRow: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                if let source = store.state.materialSource {
                    Text("\(source.kind) · \(source.path)")
                        .lineLimit(1)
                        .truncationMode(.middle)
                        .help(source.path)
                } else {
                    Text("尚未选择素材来源")
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 8)
                Menu {
                    Button("选择 Windows 素材索引…") { pickSource(kind: "database") }
                    Button("选择已有素材清单…") { pickSource(kind: "inventory") }
                    Button("使用本地已验证素材库，选择素材目录…") { pickSource(kind: "local_verified_fts") }
                        .disabled(model.isBusy)
                } label: {
                    Label("选择素材来源…", systemImage: "folder")
                }
            }
            Text(sourceCaption).font(.caption).foregroundStyle(.secondary)
        }
    }

    private var sourceCaption: String {
        if let local = store.state.materialSource?.localBinding {
            return "本地已验证素材 · 目录：\(local.mediaRoot)。请在对话中按想法制作；参考复刻和旧版运行暂不支持此素材库。"
        }
        switch store.state.mode {
        case .create:
            return "描述方向、情绪和时长。Agent 使用已有素材语义准备镜头方案；生成计划不等于已经剪辑。"
        case .discover:
            return "discover 使用素材索引的稳定证据组合推荐方向；必须保留现有证据链。"
        case .remake:
            return "选择参考片后复用已有完整分析，或先分析新参考。用自己的素材替换内容，并明确不支持的效果。"
        case .hybrid:
            return "hybrid 想法+参考：必填想法 + 参考视频机械分析；创建后仍需 Agent 视觉复核与审批。"
        }
    }

    // MARK: 参考视频

    private var referenceRow: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text(store.state.referenceVideoPath.isEmpty ? "尚未选择参考视频" : store.state.referenceVideoPath)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .help(store.state.referenceVideoPath)
                Spacer(minLength: 8)
                Button("选择参考视频…") { pickReferenceVideo() }
                    .accessibilityLabel("选择参考视频文件（单文件，可位于工作区外）")
            }
            Text("参考视频可以在工作区外。它提供结构与风格参考，不会把参考画面或原配乐直接插入你的成片。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    // MARK: 闭合 mutation 绑定（只经 Store，无本地副本）

    private var modeBinding: Binding<MontageEntryMode> {
        Binding(get: { store.state.mode }, set: { store.updateMode($0) })
    }

    private var profileBinding: Binding<MontageProductionProfile> {
        Binding(get: { store.state.profile }, set: { store.updateProfile($0) })
    }

    private var ideaBinding: Binding<String> {
        Binding(get: { store.state.idea }, set: { store.updateIdea($0) })
    }

    private var durationBinding: Binding<Double> {
        Binding(get: { store.state.targetDurationSeconds }, set: { store.updateTargetDuration($0) })
    }

    private func pickSource(kind: String) {
        sourcePickerKind = kind
        sourcePickerPresented = true
    }

    static func selectedSource(url: URL, kind: String) -> MontageMaterialSource {
        kind == "database" ? .database(path: url.path, expectedSHA256: nil) : .inventory(path: url.path)
    }

    private func pickReferenceVideo() {
        let path = chooseReferenceVideo()
        guard !path.isEmpty else { return }
        store.updateReferenceVideo(path)
    }
}

// MARK: - canonical 审片 readback 纯判定（NewRun 创建门 / 提示共用）

/// canonical 审片绑定全部通过后的可信 artifact 路径闭包。路径只来自
/// AppModel.referenceReviewReadback（经 Bridge internal readback 全链路验证的
/// canonical 状态）；手动 JSON picker 路径永远不进入本闭包。
struct CanonicalReferencePaths: Equatable {
    let mechanicalAnalysisPath: String
    let referenceFrameReviewPath: String
    let qualitySidecarPath: String
    let referenceSourcePath: String
}

/// NewRun 参考模式创建门的 canonical 审片 readiness：当前机械分析 +
/// referenceReviewReadback 与 Store 参考视频全部精确绑定才 ready。纯判定
/// （不触 UI/Bridge/文件 I/O），canCreate/创建请求/缺项提示共用，手动
/// strict JSON picker 不能绕过。
enum ReferenceReviewReadiness: Equatable {
    /// 缺 canonical 回读时的统一等待文案（创建按钮禁用提示）。
    static let waitingForAgentReviewText = "等待本地 Qwen 逐帧观察、Gemma 盲审与 canonical 回读"

    case ready(paths: CanonicalReferencePaths)
    case referenceNotConfigured
    case missingAnalysis
    case analysisNotMechanicalOnly
    case waitingForAgentReview
    case invalidReadback
    case sourceMismatch
    case bindingMismatch

    var isReady: Bool {
        if case .ready = self { return true }
        return false
    }

    /// 判定顺序固定（fail closed）：Store 参考视频合法绝对路径 → 机械分析
    /// 存在且 mechanical_only → canonical readback 存在且 passesValidation →
    /// readback.referenceSourcePath == Store.referenceVideoPath → 机械路径/SHA、
    /// reference source SHA、shot/frame count 与当前机械分析精确一致。
    static func evaluate(
        analysis: ReferenceAnalysisResult?,
        readback: ReferenceReviewReadback?,
        storeReferenceVideoPath: String
    ) -> ReferenceReviewReadiness {
        guard MontageContextSnapshot.isAbsoluteFilePath(storeReferenceVideoPath) else { return .referenceNotConfigured }
        guard let analysis else { return .missingAnalysis }
        guard analysis.isMechanicalOnly else { return .analysisNotMechanicalOnly }
        guard let readback else { return .waitingForAgentReview }
        guard readback.passesValidation else { return .invalidReadback }
        guard readback.referenceSourcePath == storeReferenceVideoPath else { return .sourceMismatch }
        guard readback.mechanicalAnalysisPath == analysis.mechanicalAnalysisPath,
              readback.mechanicalAnalysisSHA256 == analysis.mechanicalAnalysisSHA256,
              readback.referenceFileSHA256 == analysis.referenceFileSHA256,
              readback.shotCount == analysis.shotCount,
              readback.frameCount == analysis.frameCount else { return .bindingMismatch }
        return .ready(paths: CanonicalReferencePaths(
            mechanicalAnalysisPath: readback.mechanicalAnalysisPath,
            referenceFrameReviewPath: readback.referenceFrameReviewPath,
            qualitySidecarPath: readback.qualitySidecarPath,
            referenceSourcePath: readback.referenceSourcePath
        ))
    }
}

/// NewRun 制作上下文切换时 canonical 审片/机械分析 ephemeral 失效策略：
/// 仅 mode/profile/materialSource/referenceVideoPath 实际变化才失效；同值更新
/// 与无关字段（idea/duration/run 投影/Engine health）渲染绝不误清。
enum ReferenceReviewEphemeralInvalidation {
    static func shouldInvalidate(previous: MontageOrchestrationState, current: MontageOrchestrationState) -> Bool {
        previous.mode != current.mode
            || previous.profile != current.profile
            || previous.materialSource != current.materialSource
            || previous.referenceVideoPath != current.referenceVideoPath
    }
}

// MARK: - NewRun create 参数适配器（Store → Bridge 调用）

/// NewRun create 参数适配器：从 Store 当前值 + 仅有的 ephemeral 输入精确输出
/// 四模式 create 参数。不残留本地 mode/profile/source/reference/idea/duration
/// 副本；完整 snapshot 可构造（与 Chat 发送门同一 canonical gate）且参考模式
/// 的 canonical 审片绑定齐全时才有输出，否则返回 nil（fail closed，不触 Bridge）。
enum NewRunCreateRequest: Equatable {
    case createIdea(idea: String, profile: String, duration: Double, sourceKind: String,
                    sourcePath: String, expectedDatabaseSHA256: String?)
    case createDiscover(directionID: String, profile: String, duration: Double, sourceKind: String, sourcePath: String, inventorySHA256: String)
    case createReference(mode: String, profile: String, duration: Double?, idea: String?, sourceKind: String, sourcePath: String, mechanicalAnalysisPath: String, frameReviewPath: String)

    /// - Parameters:
    ///   - storeState: Store 当前状态（唯一事实来源）。四模式统一使用
    ///     Store 的必填有效时长（0<seconds<=3600），reference 同样下发 Store 值。
    ///   - selectedDirectionID / discoverInventorySHA256: discover ephemeral；
    ///     SHA 必须是 64 hex（`MontageContextSnapshot.isValidSHA256`），短/非 hex
    ///     一律 fail closed。
    ///   - referenceAnalysis / referenceReviewReadback: 参考模式只接受 canonical
    ///     审片绑定（`ReferenceReviewReadiness.evaluate` 全绑定通过）产生的
    ///     路径；手动 strict JSON picker 不进入本请求。
    static func request(
        storeState: MontageOrchestrationState,
        selectedDirectionID: String?,
        discoverInventorySHA256: String?,
        referenceAnalysis: ReferenceAnalysisResult?,
        referenceReviewReadback: ReferenceReviewReadback?
    ) -> NewRunCreateRequest? {
        // 与 Chat 发送门同一 canonical gate：完整 snapshot 可构造才允许 create。
        // 相对/NUL/超长 source、跨模式非法残留（如 create 带 reference）等
        // 使 snapshot 失效的状态一律 nil，杜绝“Chat 禁发、NewRun 仍可创建”。
        guard (try? MontageContextSnapshot(state: storeState)) != nil else { return nil }
        guard let source = storeState.materialSource else { return nil }
        // Local FTS uses the chat/OpenMontage route, never legacy inventory creation.
        guard source.localBinding == nil else { return nil }
        let profile = storeState.profile.rawValue
        let duration = storeState.targetDurationSeconds
        guard duration.isFinite,
              duration > 0,
              duration <= MontageContextSnapshot.maxTargetDurationSeconds else { return nil }
        switch storeState.mode {
        case .create:
            let idea = storeState.idea.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !idea.isEmpty else { return nil }
            return .createIdea(idea: idea, profile: profile, duration: duration,
                               sourceKind: source.kind, sourcePath: source.path,
                               expectedDatabaseSHA256: source.expectedSHA256)
        case .discover:
            guard let directionID = selectedDirectionID, !directionID.isEmpty else { return nil }
            guard let sha = discoverInventorySHA256,
                  MontageContextSnapshot.isValidSHA256(sha) else { return nil }
            return .createDiscover(
                directionID: directionID,
                profile: profile,
                duration: duration,
                sourceKind: source.kind,
                sourcePath: source.path,
                inventorySHA256: sha
            )
        case .remake, .hybrid:
            // 普通主路径只接受 canonical 审片绑定：readback 必须存在且
            // passesValidation、source 与 Store 精确一致、机械路径/SHA/source
            // SHA/shot/frame count 与当前机械分析精确一致且 mechanical_only。
            guard case .ready(let paths) = ReferenceReviewReadiness.evaluate(
                analysis: referenceAnalysis,
                readback: referenceReviewReadback,
                storeReferenceVideoPath: storeState.referenceVideoPath
            ) else { return nil }
            let trimmedIdea = storeState.idea.trimmingCharacters(in: .whitespacesAndNewlines)
            if storeState.mode == .hybrid {
                guard !trimmedIdea.isEmpty else { return nil }
            }
            return .createReference(
                mode: storeState.mode.rawValue,
                profile: profile,
                duration: duration,
                idea: storeState.mode == .hybrid ? trimmedIdea : nil,
                sourceKind: source.kind,
                sourcePath: source.path,
                mechanicalAnalysisPath: paths.mechanicalAnalysisPath,
                frameReviewPath: paths.referenceFrameReviewPath
            )
        }
    }
}

struct DashboardView: View {
    @EnvironmentObject private var model: AppModel
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("本地制作工作台").font(.largeTitle.bold())
            Text("薄客户端 · Python engine · evidence-bound").foregroundStyle(.secondary)
            HStack(spacing: 14) {
                MetricCard(title: "运行数", value: "\(model.runs.count)", subtitle: "local manifests")
                MetricCard(title: "Bridge", value: model.capabilities == nil ? "—" : "Ready", subtitle: "canonical JSON")
                MetricCard(
                    title: "本地视觉",
                    value: model.capabilities?.localVision?.available == true ? "Ready" : "—",
                    subtitle: "Qwen + Gemma"
                )
                MetricCard(title: "Resolve", value: "未连接", subtitle: "live execution deferred")
            }
            if model.referenceVisionJob.phase != .idle {
                ReferenceVisionJobCard(
                    state: model.referenceVisionJob,
                    onCancel: { model.cancelReferenceVisionJob() },
                    onRetry: {
                        guard let analysis = model.referenceAnalysis else { return }
                        Task { await model.retryReferenceVisionJob(analysis: analysis) }
                    }
                )
            }
            Text("所有状态由 Phase 19 manifest 和已验证 artifact 推导；待审批、待视觉复核、待 Resolve readback 不会被显示为完成。").font(.body).fixedSize(horizontal: false, vertical: true)
            Spacer()
        }.padding(28)
    }
}

struct MetricCard: View {
    let title: String; let value: String; let subtitle: String
    var body: some View { VStack(alignment: .leading, spacing: 5) { Text(title).font(.headline); Text(value).font(.title.bold()); Text(subtitle).font(.caption).foregroundStyle(.secondary) }.padding(16).frame(minWidth: 160, alignment: .leading).background(.quaternary.opacity(0.35)).clipShape(RoundedRectangle(cornerRadius: 10)) }
}

struct RunsView: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        HStack(spacing: 0) {
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(model.runs) { record in
                        switch record {
                        case .valid(let summary):
                            Button {
                                Task { try? await model.inspect(runID: summary.runID) }
                            } label: {
                                RunRow(summary: summary)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .contentShape(Rectangle())
                                    .padding(10)
                                    .background(
                                        model.selectedRunID == summary.runID
                                            ? Color.accentColor.opacity(0.16)
                                            : Color.clear
                                    )
                                    .clipShape(RoundedRectangle(cornerRadius: 8))
                            }
                            .buttonStyle(.plain)
                        case .invalid(let invalid):
                            Label("无效：\(invalid.runID)", systemImage: "exclamationmark.triangle")
                                .foregroundStyle(.red)
                                .help(invalid.error.message)
                                .padding(10)
                        }
                        Divider()
                    }
                }
                .padding(8)
            }
            .frame(minWidth: 300, idealWidth: 340)
            .toolbar {
                ToolbarItem {
                    Button { Task { await model.load() } } label: {
                        Label("刷新", systemImage: "arrow.clockwise")
                    }
                    .accessibilityLabel("刷新运行列表")
                }
            }
            if let selected = model.selectedRun {
                RunInspectorView(summary: selected)
            } else {
                ContentUnavailableView("选择一个运行", systemImage: "film.stack", description: Text("查看阶段证据、缺口与当前合法动作。"))
            }
        }
        .navigationTitle("运行")
    }
}

struct RunRow: View {
    let summary: RunSummary
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(summary.runID).font(.headline)
            Text("\(summary.mode) / \(summary.productionProfile)").font(.caption).foregroundStyle(.secondary)
            Text("\(summary.currentStage) · \(summary.nextAction)").font(.caption2).foregroundStyle(.secondary).lineLimit(1)
        }
        .padding(.vertical, 3)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(summary.runID)，\(summary.productionProfile)，\(summary.currentStage)，下一步 \(summary.nextAction)")
    }
}

struct RunInspectorView: View {
    @EnvironmentObject private var model: AppModel
    let summary: RunSummary
    @State private var phase18B2StyleName = "克制的纪录片质感"
    @State private var phase18B2ReferenceWords = "自然肤色、保留高光细节、沉稳密度、不过度饱和"

    private var effectiveApprovalGates: [String] {
        var state: [String: Bool] = [:]
        for item in summary.approvalHistory {
            guard case .object(let row) = item,
                  case .string(let gate)? = row["gate"],
                  case .bool(let approved)? = row["approved"] else { continue }
            state[gate] = approved
        }
        return state.filter { $0.value }.map(\.key).sorted()
    }

    private var canPreviewPhase18B1: Bool { summary.canImportPhase18B1 }
    private var canPreviewPhase18B2: Bool { summary.canImportPhase18B2 }
    private var canPreviewDelivery: Bool { summary.canImportDelivery }

    @ViewBuilder
    private var phase18BWorkflowStatus: some View {
        let state = model.phase18BWorkflow
        if state.runID == summary.runID, state.phase != .idle {
            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    if state.isRunning { ProgressView().controlSize(.small) }
                    Text("Phase18B · \(state.phase.rawValue)")
                        .font(.headline)
                    Spacer()
                    if state.phase == .qwenGeneration
                        || state.phase == .gemmaBlindReview
                        || state.phase == .importing {
                        Button("取消本地审片") { model.cancelPhase18BVisualJob() }
                            .buttonStyle(.bordered)
                    }
                }
                if let workflowMessage = state.message {
                    Text(workflowMessage)
                        .font(.caption)
                        .foregroundStyle(state.phase == .failed ? .red : .secondary)
                }
                if state.totalItems > 0 {
                    ProgressView(
                        value: Double(state.completedItems),
                        total: Double(state.totalItems)
                    )
                    Text("\(state.completedItems) / \(state.totalItems)")
                        .font(.caption2)
                        .monospacedDigit()
                }
                if model.phase18BExecutionDirective != nil {
                    Label("精确 handoff 已加载；回到“对话”发送“继续执行当前 Phase18B handoff”", systemImage: "bubble.left.and.bubble.right")
                        .font(.caption)
                        .foregroundStyle(.blue)
                }
            }
            .padding(10)
            .background(Color.accentColor.opacity(0.08))
            .clipShape(RoundedRectangle(cornerRadius: 8))
            Divider()
        }
    }

    var body: some View {
        if let candidateSet = summary.candidateSetSummary, summary.showsCandidateIntakeGate {
            CandidateIntakeGateView(summary: summary, candidateSet: candidateSet)
        } else {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                VStack(alignment: .leading, spacing: 5) {
                    Text(summary.runID).font(.largeTitle.bold())
                    Text("\(summary.mode) · \(summary.productionProfile) · \(summary.executionContext)").foregroundStyle(.secondary)
                    Text("当前阶段：\(summary.currentStage)").font(.headline)
                    Text("下一步：\(summary.nextAction)").font(.body)
                    Text("真值边界：\(summary.truthStatus)").font(.caption).foregroundStyle(.secondary)
                }
                if let candidateSet = summary.candidateSetSummary {
                    CandidateSetSummarySection(
                        summary: candidateSet,
                        awaitingIntake: summary.approvalGate == "intake"
                    )
                }
                HStack {
                    if let gate = summary.approvalGate {
                        Button(gate == "intake" && summary.candidateSetSummary != nil
                            ? "确认创作意图，进入候选复核"
                            : "批准 \(gate)") { Task { await model.approveCurrent() } }
                            .buttonStyle(.borderedProminent)
                            .accessibilityLabel("批准当前合法门：\(gate)")
                    }
                    ForEach(effectiveApprovalGates, id: \.self) { gate in
                        Button("撤销 \(gate)") { Task { await model.revoke(gate: gate) } }
                            .buttonStyle(.bordered)
                            .accessibilityLabel("撤销有效批准：\(gate)")
                    }
                    Button("保存检查点") { Task { await model.checkpoint() } }
                        .buttonStyle(.bordered)
                }
                GroupBox("阶段") {
                    VStack(alignment: .leading, spacing: 8) {
                        ForEach(summary.stages.keys.sorted(), id: \.self) { name in
                            if let stage = summary.stages[name] {
                                HStack(alignment: .top) {
                                    Image(systemName: stage.status == "verified" ? "checkmark.circle.fill" : "clock")
                                        .foregroundStyle(stage.status == "verified" ? .green : .orange)
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(name).font(.headline)
                                        Text("状态：\(stage.status) · 证据：\(stage.evidenceContext)").font(.caption)
                                        if !stage.gaps.isEmpty {
                                            ForEach(Array(stage.gaps.enumerated()), id: \.offset) { _, gap in
                                                Text("缺口：\(gapText(gap))").font(.caption2).foregroundStyle(.orange)
                                            }
                                        }
                                        ForEach(stage.artifactSummaries) { artifact in
                                            HStack(spacing: 4) {
                                                Image(systemName: artifact.state == "attached" ? "doc.text.fill" : "clock")
                                                    .foregroundStyle(artifact.state == "attached" ? .green : .orange)
                                                Text(artifact.artifactKind)
                                                Text(artifact.state == "attached" ? artifact.shortSHA : "未附加").monospacedDigit()
                                                Text("· \(artifact.source)").foregroundStyle(.secondary)
                                            }
                                            .font(.caption2)
                                        }
                                    }
                                }
                            }
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                GroupBox("证据工作台") {
                    VStack(alignment: .leading, spacing: 8) {
                        if summary.canPreparePhase18ADryRun {
                            if model.phase18aBootstrapDirective == nil {
                                Button {
                                    Task { await model.buildPhase18ABootstrapHandoff() }
                                } label: {
                                    Label("从 Resolve 建立时间线副本", systemImage: "rectangle.on.rectangle")
                                }
                                .buttonStyle(.borderedProminent)
                                .disabled(model.isBusy)
                                .accessibilityLabel("构建 Resolve 启动与原时间线探测 handoff")
                                Text("生成 canonical bootstrap handoff 后，回到“对话”继续：App 会先请求启动 Resolve 并只读确认项目/原时间线，再在下一轮请求复制一次并读取真实副本 ID、结构、帧率和素材池；不会预测副本 ID。")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            } else {
                                Label("Resolve 副本握手已加载；请回到“对话”发送“继续”", systemImage: "bubble.left.and.bubble.right")
                                    .font(.caption)
                                    .foregroundStyle(.blue)
                            }
                            Divider()
                            Button {
                                let panel = NSOpenPanel()
                                panel.allowedContentTypes = [.json]
                                panel.allowsMultipleSelection = false
                                panel.canChooseDirectories = false
                                panel.canChooseFiles = true
                                panel.message = "选择由外部 Resolve 真实 readback 构建的媒体回读清单（use_context=production）"
                                if panel.runModal() == .OK, let url = panel.url {
                                    Task { await model.preparePhase18ADryRun(mediaInventoryPath: url.path) }
                                }
                            } label: {
                                Label("高级：导入已有 Resolve 媒体回读", systemImage: "doc.badge.plus")
                            }
                            .buttonStyle(.bordered)
                            .disabled(model.isBusy)
                            .accessibilityLabel("高级导入 Resolve 媒体回读并生成 dry-run")
                            Text("保留给已经在外部完成真实 Resolve 回读的运行；正常流程使用上面的 App 内副本握手。同一运行只能附加一次 Phase18A dry-run。")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                        } else if summary.canImportPhase17Review {
                            if model.candidateReviewJob.phase != .idle {
                                CandidateReviewJobCard(
                                    state: model.candidateReviewJob,
                                    onCancel: { model.cancelCandidateReviewJob() },
                                    onRetry: { Task { await model.startCandidateReviewWorkspace() } }
                                )
                                Divider()
                            }
                            if model.candidateReviewDirective == nil,
                               !model.candidateReviewJob.isRunning,
                               model.candidateReviewJob.phase != .previewReady {
                                Button {
                                    Task { await model.startCandidateReviewWorkspace() }
                                } label: {
                                    Label("从 Resolve 自动审核候选镜头", systemImage: "sparkles.rectangle.stack")
                                }
                                .buttonStyle(.borderedProminent)
                                .disabled(model.isBusy)
                                .accessibilityLabel("建立候选审核副本并启动本地视觉闭环")
                                Text("App 会建立独立审核副本，按批装入候选，先做方向/镜像检查与修复，再让本地 Qwen 观察修复后画面、Gemma 独立复核，最后自动打开 Phase17 预览。每次 Resolve 写入仍需“允许一次”。")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .fixedSize(horizontal: false, vertical: true)
                                Divider()
                            } else if model.candidateReviewDirective != nil {
                                Label("候选审核 handoff 已加载；请回到“对话”发送“继续”并按提示允许", systemImage: "bubble.left.and.bubble.right")
                                    .font(.caption)
                                    .foregroundStyle(.blue)
                                Divider()
                            }
                            if let plan = model.candidateReviewPlan {
                                CandidateReviewPlanSection(plan: plan)
                            } else {
                                Button {
                                    Task { await model.previewCandidateReviewPlan() }
                                } label: {
                                    Label("生成候选复核批次", systemImage: "rectangle.stack")
                                }
                                .buttonStyle(.borderedProminent)
                                .disabled(model.isBusy)
                                .accessibilityLabel("只读生成候选复核批次计划")
                                Text("按 frozen candidate set 的既有顺序自动切成 8–15 条一批；这里只显示召回候选和覆盖缺口，不把语义相似度当作画面真值。")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                            Divider()
                            if model.phase17ReviewWorkbench != nil, model.phase17ReviewPreviewPath != nil {
                                Phase17ReviewPreviewSection()
                            } else {
                                Button {
                                    let panel = NSOpenPanel()
                                    panel.allowedContentTypes = [.json]
                                    panel.allowsMultipleSelection = false
                                    panel.canChooseDirectories = false
                                    panel.canChooseFiles = true
                                    panel.message = "选择 Phase 17 strict review bundle（只读预览，不写入运行）"
                                    if panel.runModal() == .OK, let url = panel.url {
                                        Task { await model.previewPhase17ReviewBundle(bundlePath: url.path) }
                                    }
                                } label: {
                                    Label("预览 Phase17 审核包", systemImage: "eye")
                                }
                                .buttonStyle(.borderedProminent)
                                .disabled(model.isBusy)
                                .accessibilityLabel("预览 Phase17 审核包（只读，不导入）")
                                Text("先只读预览 bundle：bridge 在内存中完整重放并校验 Phase 17 审核证据，不写入运行、不修改 manifest；确认无误后再显式导入。")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        } else if canPreviewPhase18B1 {
                            phase18BWorkflowStatus
                            if model.phase18B1Preview != nil {
                                Phase18B1PreviewSection()
                            } else {
                                Button {
                                    Task { await model.startPhase18B1Review() }
                                } label: {
                                    Label("从 Resolve 审阅音频/字幕证据", systemImage: "waveform.and.magnifyingglass")
                                }
                                .buttonStyle(.borderedProminent)
                                .disabled(model.isBusy || model.phase18BExecutionDirective != nil)
                                .accessibilityLabel("启动 Phase18B1 Resolve transcript live 审阅")
                                Text("App 会让对话 Agent 严格按 handoff 选择已验证副本、读取当前时间线与 transcript；不把画面推断成听过音频。完成后自动生成可审阅、可导入的 B1 bundle。")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                            DisclosureGroup("高级：预览已有 B1 bundle") {
                                Button {
                                    let path = chooseBundle(panelMessage: "选择 Phase 18B1 audio/caption bundle（只读预览，不写入运行）")
                                    guard !path.isEmpty else { return }
                                    Task { await model.previewPhase18B1Bundle(bundlePath: path) }
                                } label: {
                                    Label("选择已有 bundle", systemImage: "doc.badge.plus")
                                }
                                .disabled(model.isBusy)
                            }
                        } else if canPreviewPhase18B2 {
                            phase18BWorkflowStatus
                            if model.phase18B2Preview != nil {
                                Phase18B2PreviewSection()
                            } else {
                                TextField("风格名称", text: $phase18B2StyleName)
                                TextField("参考词/约束", text: $phase18B2ReferenceWords, axis: .vertical)
                                    .lineLimit(2...4)
                                Button {
                                    Task {
                                        await model.startPhase18B2(
                                            styleName: phase18B2StyleName,
                                            referenceWords: phase18B2ReferenceWords
                                        )
                                    }
                                } label: {
                                    Label("开始 HDR 调色与双模型审片", systemImage: "camera.filters")
                                }
                                .buttonStyle(.borderedProminent)
                                .disabled(model.isBusy || model.phase18BExecutionDirective != nil)
                                .accessibilityLabel("启动 Phase18B2 HDR 调色和本地 Qwen Gemma 双审")
                                Text("流程会先保存恢复版本并抓 before，生成 HDR-safe 三节点 DRX，逐镜应用后抓 after；随后本地 Qwen 看像素、Gemma 盲审，冲突会阻断，verified QC 才进入导入预览。")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                            DisclosureGroup("高级：预览已有 B2 bundle") {
                                Button {
                                    let path = chooseBundle(panelMessage: "选择 Phase 18B2 style/HDR/QC bundle（只读预览，不写入运行）")
                                    guard !path.isEmpty else { return }
                                    Task { await model.previewPhase18B2Bundle(bundlePath: path) }
                                } label: {
                                    Label("选择已有 bundle", systemImage: "doc.badge.plus")
                                }
                                .disabled(model.isBusy)
                            }
                        } else if canPreviewDelivery {
                            phase18BWorkflowStatus
                            if model.deliveryPreview != nil {
                                DeliveryPreviewSection()
                            } else if model.phase18BWorkflow.phase == .deliveryApproval,
                                      let subject = model.phase18BWorkflow.subjectSHA256 {
                                Label("待批准：4K · Rec.2020 PQ · ProRes 422 HQ · 本地输出", systemImage: "checklist")
                                    .font(.headline)
                                Text("审批主体 SHA：\(String(subject.prefix(16)))…")
                                    .font(.caption2)
                                    .monospacedDigit()
                                Button(role: .destructive) {
                                    Task { await model.approveAndStartPhase18BDelivery() }
                                } label: {
                                    Label("明确批准并开始渲染", systemImage: "play.rectangle.fill")
                                }
                                .buttonStyle(.borderedProminent)
                                .disabled(model.isBusy)
                                Text("这是独立于每个 MCP 写步骤“允许一次”的交付 profile 审批；输出只写当前 run 目录，不覆盖既有文件，也不上传。")
                                    .font(.caption)
                                    .foregroundStyle(.orange)
                            } else {
                                Button {
                                    Task { await model.preparePhase18BDelivery() }
                                } label: {
                                    Label("准备本地 HDR 交付", systemImage: "shippingbox")
                                }
                                .buttonStyle(.borderedProminent)
                                .disabled(model.isBusy)
                                .accessibilityLabel("准备固定交付 profile 供用户审批")
                                Text("先生成不可变交付 profile 供你核对；明确批准后才会通过 Resolve 渲染，并用 ffprobe/交付 QC 核对分辨率、帧率、PQ 标签与文件名。")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                            DisclosureGroup("高级：预览已有 Delivery bundle") {
                                Button {
                                    let path = chooseBundle(panelMessage: "选择 delivery bundle（只读预览，不写入运行）")
                                    guard !path.isEmpty else { return }
                                    Task { await model.previewDeliveryBundle(bundlePath: path) }
                                } label: {
                                    Label("选择已有 bundle", systemImage: "doc.badge.plus")
                                }
                                .disabled(model.isBusy)
                            }
                        } else {
                            Label("当前没有可执行的证据导入动作", systemImage: "lock")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        if let preview = summary.phase18aPreview {
                            Phase18APreviewSection(preview: preview)
                        }
                        if let live = summary.phase18aLiveStatus {
                            Phase18ALiveWorkbenchSection(summary: summary, status: live)
                        }
                        Text("所有媒体分析、Resolve 操作和交付均在本机完成；原时间线、源素材与 Windows 索引库保持只读。每个持久写步骤仍需 App 内“允许一次”。")
                            .font(.caption)
                            .foregroundStyle(.orange)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                if !summary.gaps.isEmpty {
                    GroupBox("缺口") {
                        VStack(alignment: .leading) { ForEach(Array(summary.gaps.enumerated()), id: \.offset) { _, gap in Text(gapText(gap)).font(.caption) } }
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
                Text("检查点：\(summary.checkpointCount)").font(.caption).foregroundStyle(.secondary)
            }
                .padding(24)
            }
            .frame(minWidth: 540)
        }
    }

    private func gapText(_ value: JSONValue) -> String {
        switch value { case .string(let text): return text; default: return String(describing: value) }
    }
}

struct CandidateIntakeGateView: View {
    @EnvironmentObject private var model: AppModel
    let summary: RunSummary
    let candidateSet: CandidateSetSummary

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                VStack(alignment: .leading, spacing: 5) {
                    Text(summary.runID).font(.largeTitle.bold())
                    Text("\(summary.mode) · \(summary.productionProfile) · \(summary.executionContext)")
                        .foregroundStyle(.secondary)
                    Text("当前阶段：\(summary.currentStage)").font(.headline)
                    Text("下一步：\(summary.nextAction)")
                    Text("真值边界：\(summary.truthStatus)")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                CandidateSetSummarySection(summary: candidateSet, awaitingIntake: true)
                GroupBox("当前合法动作") {
                    VStack(alignment: .leading, spacing: 10) {
                        Text("只有确认创作意图是当前合法门。确认后仍需逐帧审核候选；本步不会生成编辑计划、写入 Resolve 或变更源素材。")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        HStack {
                            Button("确认创作意图，进入候选复核") {
                                Task { await model.approveCurrent() }
                            }
                            .buttonStyle(.borderedProminent)
                            .accessibilityLabel("批准当前合法门：intake")
                            Button("保存检查点") { Task { await model.checkpoint() } }
                                .buttonStyle(.bordered)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                Text("检查点：\(summary.checkpointCount)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .padding(24)
        }
        .frame(minWidth: 540)
    }
}

struct CandidateSetSummarySection: View {
    let summary: CandidateSetSummary
    let awaitingIntake: Bool

    private var accessibilitySummary: String {
        var parts = [
            "候选集：\(summary.slotCount) 个槽位，\(summary.candidateCount) 条候选，\(summary.uniqueClipCount) 个片段，\(summary.uniqueSourceCount) 个源文件。",
            "需复核槽位 \(summary.reviewRequiredSlotCount)/\(summary.slotCount)，探索候选 \(summary.exploratoryOnlyCount)，可自动使用 \(summary.automaticEligibleCount)。",
        ]
        if summary.requiresStrictReview {
            parts.append("必须先完成严格画面复核。")
        }
        return parts.joined()
    }

    var body: some View {
        GroupBox("候选集") {
            VStack(alignment: .leading, spacing: 6) {
                Text("\(summary.slotCount) 个槽位 · \(summary.candidateCount) 条候选 · \(summary.uniqueClipCount) 个片段 · \(summary.uniqueSourceCount) 个源文件")
                    .font(.caption)
                    .monospacedDigit()
                Text("需复核槽位 \(summary.reviewRequiredSlotCount)/\(summary.slotCount) · 探索候选 \(summary.exploratoryOnlyCount) · 可自动使用 \(summary.automaticEligibleCount)")
                    .font(.caption)
                    .monospacedDigit()
                if summary.requiresStrictReview {
                    Label(
                        summary.automaticEligibleCount == 0
                            ? "当前没有候选可自动进入剪辑，必须先完成严格画面复核"
                            : "仍有槽位需要严格画面复核",
                        systemImage: "eye.trianglebadge.exclamationmark"
                    )
                    .font(.caption)
                    .foregroundStyle(.orange)
                }
                if awaitingIntake {
                    Text("确认只接受当前创作意图和冻结候选集；下一步进入逐帧候选复核，不会生成编辑计划或写入 Resolve。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Text("候选集：\(String(summary.candidateSetSHA256.prefix(12)))")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(accessibilitySummary)
    }
}

struct CandidateReviewPlanSection: View {
    let plan: CandidateReviewPlan

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Label("候选复核计划（只读）", systemImage: "rectangle.stack.fill").font(.headline)
            Text("候选 \(plan.totalCandidates) 条 · 批次 \(plan.batchCount) 个")
                .font(.caption)
                .monospacedDigit()
            GroupBox("槽位覆盖") {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(plan.coverage) { row in
                        HStack {
                            Text(row.slotID).lineLimit(1)
                            Spacer()
                            Text("候选 \(row.candidateCount)").monospacedDigit()
                            Text(row.status)
                                .foregroundStyle(row.status == "blocking_gap" ? .red : row.status == "optional_gap" ? .orange : .green)
                        }
                        .font(.caption)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            ForEach(plan.batches) { batch in
                GroupBox("\(batch.batchID) · \(batch.batchSize) 条\(batch.isTailBatch ? " · 尾批" : "")") {
                    VStack(alignment: .leading, spacing: 5) {
                        ForEach(batch.targets) { target in
                            HStack(alignment: .firstTextBaseline, spacing: 8) {
                                Text(target.slotID).fontWeight(.medium)
                                Text("#\(target.candidateSetRank)").monospacedDigit()
                                Text(target.relativePath).lineLimit(1).truncationMode(.middle)
                                Spacer()
                                Text(String(format: "%.2f–%.2fs", target.sourceStartSeconds, target.sourceEndSeconds)).monospacedDigit()
                            }
                            .font(.caption2)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            if plan.hasBlockingGaps {
                Label("必需槽位存在无候选缺口，不能由 Agent 臆造镜头填充", systemImage: "xmark.octagon.fill")
                    .font(.caption)
                    .foregroundStyle(.red)
            } else {
                Text("下一步由 Agent/Resolve 对每批真实修复帧逐帧审阅；音频未独立审听时仍为 audio_not_reviewed。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
    }
}

struct Phase17ReviewPreviewSection: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Divider()
            if let workbench = model.phase17ReviewWorkbench, let path = model.phase17ReviewPreviewPath {
                content(workbench: workbench, path: path)
            } else {
                Label("Phase 17 预览已失效，请重新选择审核包", systemImage: "exclamationmark.triangle")
                    .font(.headline)
                    .foregroundStyle(.orange)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
    }

    private func content(workbench: Phase17ReviewWorkbench, path: String) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("Phase 17 审核包预览（只读）", systemImage: "eye.fill").font(.headline)
            Text("bundle 路径：\(path)").font(.caption2).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
            GroupBox("批次与绑定") {
                VStack(alignment: .leading, spacing: 4) {
                    Text("批次 \(workbench.displayBatches.count) 个 · 候选总数 \(workbench.batchSize)")
                        .font(.caption)
                    Text("审核规则：普通批 8–15 个候选；最后尾批（is_tail_batch=true）可不足 8 个")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    ForEach(workbench.displayBatches) { batch in
                        HStack(spacing: 6) {
                            Text("\(batch.batchID)：\(batch.candidates.count) 个\(batch.isTailBatch ? " · 尾批" : "")")
                                .monospacedDigit()
                                .foregroundStyle(batch.batchSizeRule == .compliant ? Color.primary : Color.red)
                            if batch.batchSizeRule != .compliant {
                                Text(batchRuleViolationText(batch.batchSizeRule))
                                    .foregroundStyle(.red)
                            }
                        }
                        .font(.caption)
                    }
                    Text("接受 \(workbench.acceptedCount) · 拒绝 \(workbench.rejectedCount) · 缺口 \(workbench.blockingGapCount)")
                        .font(.caption)
                        .monospacedDigit()
                    HStack(spacing: 10) {
                        Text("bundle \(workbench.shortBundleSHA)").monospacedDigit()
                        Text("plan \(workbench.shortPlanSHA)").monospacedDigit()
                        Text("handoff \(workbench.shortHandoffSHA)").monospacedDigit()
                        Text("target \(workbench.shortTargetSHA)").monospacedDigit()
                    }
                    .font(.caption2)
                    Label(workbench.importReady ? "import_ready：是" : "import_ready：否", systemImage: workbench.importReady ? "checkmark.circle.fill" : "xmark.octagon.fill")
                        .font(.caption)
                        .foregroundStyle(workbench.importReady ? .green : .red)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            ForEach(workbench.displayBatches) { batch in
                GroupBox("候选审核 · \(batch.batchID)") {
                    LazyVStack(alignment: .leading, spacing: 12) {
                        ForEach(batch.candidates) { candidate in
                            Phase17CandidateCard(candidate: candidate)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            if workbench.importReady {
                Button {
                    Task { await model.importPreviewedPhase17Review() }
                } label: {
                    Label("确认导入已验证 Phase17 bundle", systemImage: "square.and.arrow.down")
                }
                .buttonStyle(.borderedProminent)
                .disabled(model.isBusy || model.selectedRun?.canImportPhase17Review != true)
                .accessibilityLabel("确认导入已验证 Phase17 bundle 到当前运行")
            } else {
                Label("bundle 未就绪（import_ready=false），不能导入", systemImage: "xmark.octagon")
                    .font(.caption)
                    .foregroundStyle(.red)
            }
            Text("预览只读：此处显示的帧图像与观察文本仅用于人工复核展示，不制造审核真值；帧不会因被显示而视为已复核。导入后仍以 validator 校验的证据为准。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func batchRuleViolationText(_ rule: Phase17BatchSizeRule) -> String {
        switch rule {
        case .compliant: return ""
        case .empty: return "空批次非法（候选数为 0）"
        case .tooSmall(let count): return "非尾批候选数 \(count) 少于 8，非法短批"
        case .tooLarge(let count): return "候选数 \(count) 超过 15，超大批非法"
        }
    }
}

struct Phase17CandidateCard: View {
    let candidate: Phase17ReviewCandidate

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            header
            switch candidate.resultStatus {
            case "accepted": acceptedContent
            case "rejected", "blocking_gap": rejectedContent
            default: pendingContent
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.25))
        .clipShape(RoundedRectangle(cornerRadius: 10))
        .accessibilityElement(children: .contain)
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 8) {
                Text(candidate.candidateID).font(.caption.bold())
                statusBadge
                Spacer()
                Text("rank \(candidate.rank) · \(candidate.tier)").font(.caption2).foregroundStyle(.secondary)
            }
            Text(candidate.relativePath).font(.caption2).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
            Text("candidate [\(formatSeconds(candidate.candidateSourceStart)), \(formatSeconds(candidate.candidateSourceEnd))) 秒")
                .font(.caption2)
                .monospacedDigit()
            if let start = candidate.acceptedSourceStart, let end = candidate.acceptedSourceEnd {
                Text("accepted [\(formatSeconds(start)), \(formatSeconds(end))) 秒")
                    .font(.caption2)
                    .monospacedDigit()
                    .foregroundStyle(.green)
            }
            if let indices = candidate.acceptedFrameIndices {
                Text("accepted 帧：\(indices.map(String.init).joined(separator: ", "))")
                    .font(.caption2)
                    .monospacedDigit()
                    .foregroundStyle(.green)
            }
        }
    }

    private var statusBadge: some View {
        let presentation = statusPresentation(candidate.resultStatus)
        return Text(presentation.text)
            .font(.caption2.bold())
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(presentation.color.opacity(0.18))
            .clipShape(Capsule())
    }

    private var acceptedContent: some View {
        VStack(alignment: .leading, spacing: 10) {
            if let quality = candidate.quality {
                GroupBox("质量") {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("status：\(quality.status) · passed：\(quality.passed ? "是" : "否")").font(.caption)
                        Text("quality artifact SHA：\(shortSHA(quality.qualityArtifactSHA256))").font(.caption2).monospacedDigit()
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            if let binding = candidate.resolveBinding {
                GroupBox("Resolve 修复绑定（picture repair）") {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("duplicate timeline：\(binding.duplicateTimelineID)").font(.caption2).monospacedDigit()
                        Text("timeline item：\(binding.timelineItemID)").font(.caption2).monospacedDigit()
                        Text("repair marker：\(binding.pictureRepairMarkerID)").font(.caption2).monospacedDigit()
                        Text("repair receipt：\(shortSHA(binding.pictureRepairReceiptSHA256))").font(.caption2).monospacedDigit()
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            if let reasoning = candidate.slotReasoning {
                Text("槽位推理：\(reasoning)").font(.caption).fixedSize(horizontal: false, vertical: true)
            }
            if let notes = candidate.transitionNotes {
                Text("转场：\(notes)").font(.caption).fixedSize(horizontal: false, vertical: true)
            }
            if let reviewer = candidate.reviewer {
                Text("reviewer：\(reviewer)").font(.caption2).foregroundStyle(.secondary)
            }
            if let manifestSHA = candidate.frameManifestSHA {
                Text("frame manifest：\(shortSHA(manifestSHA)) · \(candidate.frameOrigin ?? "—") · \(candidate.useContext ?? "—")")
                    .font(.caption2)
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
            }
            if !candidate.shots.isEmpty {
                GroupBox("镜头（frame-grounded 描述）") {
                    LazyVStack(alignment: .leading, spacing: 8) {
                        ForEach(candidate.shots) { shot in
                            Phase17ShotCard(shot: shot)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            if !candidate.frames.isEmpty {
                GroupBox("已读帧证据（本地显示）") {
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 300), spacing: 12)], alignment: .leading, spacing: 12) {
                        ForEach(candidate.frames) { frame in
                            Phase17FrameCard(frame: frame)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
        }
    }

    private var rejectedContent: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(candidate.resultStatus == "blocking_gap" ? "缺口（blocking_gap）：必需槽位未填充" : "拒绝（rejected）")
                .font(.caption.bold())
                .foregroundStyle(.orange)
            Text("原因：\(candidate.reason ?? "—")").font(.caption).fixedSize(horizontal: false, vertical: true)
            Text("该候选没有帧、镜头或视觉分析；预览不会为拒绝/缺口候选编造证据。")
                .font(.caption2)
                .foregroundStyle(.secondary)
        }
    }

    private var pendingContent: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("待审核（pending）：未读取帧，无结果").font(.caption.bold()).foregroundStyle(.orange)
            Text("该候选没有帧、镜头或视觉分析。").font(.caption2).foregroundStyle(.secondary)
        }
    }

    private func formatSeconds(_ value: Double) -> String { String(format: "%.2f", value) }

    private func statusPresentation(_ status: String) -> (text: String, color: Color) {
        switch status {
        case "accepted": return ("accepted", .green)
        case "rejected": return ("rejected", .orange)
        case "blocking_gap": return ("blocking_gap", .red)
        default: return ("pending", .gray)
        }
    }
}

struct Phase17ShotCard: View {
    let shot: Phase17ReviewShot

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            Text("\(shot.shotID) · 帧 \(shot.frameIndices.map(String.init).joined(separator: ", "))")
                .font(.caption.bold())
                .monospacedDigit()
            Text("主体：\(shot.subject) · 动作：\(shot.action)").font(.caption2)
            Text("时机：\(shot.timing) · 构图：\(shot.composition)").font(.caption2).foregroundStyle(.secondary)
            Text("运动：\(shot.movement) · 光线：\(shot.lighting)").font(.caption2).foregroundStyle(.secondary)
            Text("QC：\(shot.qualityControl) · 编辑用途：\(shot.editorialUse)").font(.caption2).foregroundStyle(.secondary)
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.3))
        .clipShape(RoundedRectangle(cornerRadius: 6))
        .accessibilityElement(children: .combine)
    }
}

struct Phase17FrameCard: View {
    let frame: Phase17ReviewFrame

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Text("帧 #\(frame.index)").font(.caption.bold())
                if frame.acceptedInResult {
                    Text("accepted_in_result")
                        .font(.caption2.bold())
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(.green.opacity(0.18))
                        .clipShape(Capsule())
                }
                Spacer()
                Text("\(formatSeconds(frame.timeSeconds))s").font(.caption2).monospacedDigit()
            }
            if let image = NSImage(contentsOfFile: frame.absolutePath) {
                Image(nsImage: image)
                    .resizable()
                    .aspectRatio(contentMode: .fit)
                    .frame(maxWidth: 420, maxHeight: 220)
                    .clipShape(RoundedRectangle(cornerRadius: 6))
                    .accessibilityLabel("候选帧 \(frame.index) 本地图像")
            } else {
                Label("无法解码本地帧图像：\(frame.absolutePath)", systemImage: "exclamationmark.triangle.fill")
                    .font(.caption2)
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityLabel("候选帧 \(frame.index) 图像解码失败；未计为已查看")
            }
            Text("bytes SHA：\(shortSHA(frame.bytesSHA256))").font(.caption2).monospacedDigit()
            Text("read=true 证据观察：\(frame.observation)")
                .font(.caption2)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Text("显示仅为本机渲染；不因显示而视为已复核。").font(.caption2).foregroundStyle(.tertiary)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.3))
        .clipShape(RoundedRectangle(cornerRadius: 8))
    }

    private func formatSeconds(_ value: Double) -> String { String(format: "%.2f", value) }
}

struct Phase18APreviewSection: View {
    let preview: Phase18APreview

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Divider()
            Label("Phase 18A dry-run 证据预览（本地契约）", systemImage: "doc.text.magnifyingglass").font(.headline)
            Text("阶段：\(preview.phaseStatus) · 请求 SHA：\(short(preview.requestSHA256)) · receipt：\(preview.receiptStatus) · 真值：非 verified（local contract）")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            GroupBox("时间线映射") {
                HStack(spacing: 16) {
                    timelineColumn("original", preview.originalTimeline)
                    Image(systemName: "arrow.right").foregroundStyle(.secondary)
                    timelineColumn("duplicate", preview.duplicateTimeline)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            if !preview.trackCreationSteps.isEmpty {
                GroupBox("轨道创建") {
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(preview.trackCreationSteps) { step in
                            Text("\(step.trackType) #\(step.trackIndex) → 期望轨道数 \(step.expectedCount)").font(.caption).monospacedDigit()
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            GroupBox("placements（source 半开区间 · record 相对/绝对帧）") {
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 360), spacing: 12)], alignment: .leading, spacing: 12) {
                    ForEach(preview.plannedPlacements) { placement in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(placement.executionPlacementID).font(.caption.bold())
                            Text("slot \(placement.slotID) · media \(short(placement.mediaPoolItemID)) · track \(placement.trackIndex)").font(.caption2).foregroundStyle(.secondary)
                            Text("source [\(placement.sourceStartFrame), \(placement.sourceEndFrame))").font(.caption2).monospacedDigit()
                            Text("record 相对 [\(placement.recordStartFrame), \(placement.recordEndFrame))").font(.caption2).monospacedDigit()
                            Text("record 绝对 [\(placement.recordStartFrameAbsolute), \(placement.recordEndFrameAbsolute))").font(.caption2).monospacedDigit()
                        }
                        .padding(10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(.quaternary.opacity(0.3))
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            GroupBox("request actions") {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(preview.requestActions) { action in
                        HStack(spacing: 6) {
                            Text("#\(action.sequence)").monospacedDigit()
                            Text("\(action.tool).\(action.action)")
                            Text("→ \(short(action.targetTimelineID))").foregroundStyle(.secondary)
                            Text(action.readbackRequired ? "readback 必需" : "无需 readback").font(.caption2).foregroundStyle(action.readbackRequired ? .orange : .secondary)
                        }
                        .font(.caption)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            GroupBox("执行约束") {
                VStack(alignment: .leading, spacing: 4) {
                    Text("追加后画面修复（picture repair）：\(preview.postAppendPictureRepairRequired ? "必需" : "不要求")").font(.caption)
                    Text("人工审批：\(preview.approvalPolicy.humanApprovalRequired ? "必需" : "不要求")").font(.caption)
                    Text("执行时临时 confirm token：\(preview.approvalPolicy.ephemeralConfirmTokenRequiredAtExecution ? "必需" : "不要求")").font(.caption)
                    Text("confirm token 持久化：\(preview.approvalPolicy.confirmTokenPersisted ? "是（违反本地安全约定）" : "否（临时，不落盘）")")
                        .font(.caption)
                        .foregroundStyle(preview.approvalPolicy.confirmTokenPersisted ? .red : .green)
                    Text("时间线版本化：\(preview.approvalPolicy.timelineVersioningRequired ? "必需" : "不要求")").font(.caption)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func timelineColumn(_ label: String, _ timeline: ResolveTimelineSummary) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            MontageLocalizedText(label).font(.caption.bold())
            Text(timeline.timelineID).font(.caption2).monospacedDigit()
            Text(timeline.timelineName).font(.caption2)
            Text("index \(timeline.timelineIndex)").font(.caption2).monospacedDigit()
        }
    }

    private func short(_ value: String) -> String {
        value.count > 14 ? String(value.prefix(14)) + "…" : value
    }
}

struct Phase18ALiveWorkbenchSection: View {
    @EnvironmentObject private var model: AppModel
    let summary: RunSummary
    let status: Phase18ALiveStatus
    @State private var handoffCopied = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Divider()
            if status.isExecutedVerified {
                executedContent
            } else if status.isReadyForControlledExecution {
                readyContent
            } else {
                informationalContent
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
    }

    private var executedContent: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label("Phase 18A live 状态：executed_verified（production）", systemImage: "checkmark.seal.fill")
                .font(.headline)
                .foregroundStyle(.green)
            Text("receipt：\(status.receiptStatus) · 阶段：\(status.phaseStatus) · 证据：\(status.evidenceContext) · verified：是")
                .font(.caption)
                .foregroundStyle(.secondary)
            hashBox
            Text("受控流程（用户作用域 davinci-resolve-pro MCP / Agent）已执行并通过生产 readback 验证；完成态不再显示 live 执行或导入按钮。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private var readyContent: some View {
        VStack(alignment: .leading, spacing: 10) {
            Label("Phase 18A live 状态：ready_for_controlled_execution（production）", systemImage: "exclamationmark.triangle")
                .font(.headline)
                .foregroundStyle(.orange)
            Text("receipt：\(status.receiptStatus) · 阶段：\(status.phaseStatus) · 证据：\(status.evidenceContext) · verified：否")
                .font(.caption)
                .foregroundStyle(.secondary)
            hashBox
            GroupBox("时间线映射") {
                HStack(spacing: 16) {
                    timelineColumn("original", id: status.originalTimelineID, name: status.originalTimelineName)
                    Image(systemName: "arrow.right").foregroundStyle(.secondary)
                    timelineColumn("duplicate", id: status.duplicateTimelineID, name: status.duplicateTimelineName)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            if let handoff = model.phase18aLiveHandoff, handoff.runID == summary.runID {
                handoffBox(handoff)
            } else {
                Button {
                    Task { await model.buildPhase18ALiveHandoff() }
                } label: {
                    Label("构建 live handoff（只读）", systemImage: "doc.badge.gearshape")
                }
                .buttonStyle(.bordered)
                .disabled(model.isBusy)
                .accessibilityLabel("构建 Phase 18A live handoff，只读，不执行 Resolve")
                Text("构建只读取已附加的 dry-run 证据并生成 handoff JSON；不启动 Resolve，不生成或保存 confirm token。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Button {
                let panel = NSOpenPanel()
                panel.allowedContentTypes = [.json]
                panel.allowsMultipleSelection = false
                panel.canChooseDirectories = false
                panel.canChooseFiles = true
                panel.message = "选择外部 davinci-resolve-pro MCP 受控执行后生成的 closed result bundle（receipt.status=executed_verified）"
                if panel.runModal() == .OK, let url = panel.url {
                    Task { await model.importPhase18ALiveResult(path: url.path) }
                }
            } label: {
                Label("导入外部 live 执行结果…", systemImage: "square.and.arrow.down.on.square")
            }
            .buttonStyle(.borderedProminent)
            .disabled(model.isBusy)
            .accessibilityLabel("导入外部执行的 Phase 18A live 结果 bundle")
            Text("选择由外部 davinci-resolve-pro MCP 受控执行后生成的 closed bundle JSON（media_inventory / bound_edit_plan / request / receipt，receipt.status 必须为 executed_verified）。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Text("警告：当前尚未执行 Resolve。构建 handoff 后，Chat Agent 只能按 request_steps 的精确下一步调用；每个写步骤仍须你在动作时刻点一次确认，readback 不一致立即阻断。")
                .font(.caption.bold())
                .foregroundStyle(.orange)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private var informationalContent: some View {
        VStack(alignment: .leading, spacing: 6) {
            Label("Phase 18A live 状态：\(status.liveState)", systemImage: "info.circle").font(.headline)
            Text("receipt：\(status.receiptStatus) · verified：\(status.verified ? "是" : "否") · 证据：\(status.evidenceContext)")
                .font(.caption)
                .foregroundStyle(.secondary)
            Text("live 动作只在 ready_for_controlled_execution（production）时显示。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private var hashBox: some View {
        GroupBox("绑定哈希") {
            VStack(alignment: .leading, spacing: 2) {
                Text("manifest：\(shortHash(status.manifestSHA256 ?? "—"))").font(.caption2).monospacedDigit()
                Text("request：\(shortHash(status.requestSHA256 ?? "—"))").font(.caption2).monospacedDigit()
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func handoffBox(_ handoff: Phase18ALiveHandoff) -> some View {
        GroupBox("live handoff（只读授权源 · 不自动执行）") {
            VStack(alignment: .leading, spacing: 4) {
                Text("\(handoff.kind) · schema v\(handoff.schemaVersion) · use_context：\(handoff.useContext)").font(.caption)
                Text("manifest：\(shortHash(handoff.manifestSHA256))").font(.caption2).monospacedDigit()
                Text("request：\(shortHash(handoff.resolveExecutionRequestSHA256))").font(.caption2).monospacedDigit()
                Text("request 步骤：\(handoff.requestSteps.count)").font(.caption)
                ForEach(handoff.requestSteps) { step in
                    Text("#\(step.sequence) \(step.tool).\(step.action) → \(shortHash(step.targetTimelineID))\(step.readbackRequired ? " · readback 必需" : "")")
                        .font(.caption2)
                        .monospacedDigit()
                }
                Button {
                    copyHandoff(handoff)
                } label: {
                    Label(handoffCopied ? "已复制（内容不是执行授权）" : "复制 handoff 给主代理", systemImage: "doc.on.doc")
                }
                .buttonStyle(.bordered)
                .accessibilityLabel("复制 handoff 的 sorted-key JSON 给主代理")
                Text("复制内容是供主代理执行参考的 sorted-key JSON，不是执行动作，也不含 confirm token。")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                Text("同一 handoff 已同步给 Chat 的 Phase18A 守卫；Agent 发起写步骤时仍会逐条等待“允许一次”，工具成功后还必须通过对应 readback 才会推进。")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func copyHandoff(_ handoff: Phase18ALiveHandoff) {
        guard let json = handoff.sortedJSONString else { return }
        let pasteboard = NSPasteboard.general
        pasteboard.clearContents()
        pasteboard.setString(json, forType: .string)
        handoffCopied = true
    }

    private func timelineColumn(_ label: String, id: String?, name: String?) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            MontageLocalizedText(label).font(.caption.bold())
            Text(id ?? "—").font(.caption2).monospacedDigit()
            Text(name ?? "—").font(.caption2)
        }
    }
}

private func shortHash(_ value: String) -> String {
    value.count > 14 ? String(value.prefix(14)) + "…" : value
}

// MARK: - Phase 21E shared helpers

private func chooseBundle(panelMessage: String) -> String {
    let panel = NSOpenPanel()
    panel.allowedContentTypes = [.json]
    panel.allowsMultipleSelection = false
    panel.canChooseDirectories = false
    panel.canChooseFiles = true
    panel.message = panelMessage
    return panel.runModal() == .OK ? (panel.url?.path ?? "") : ""
}

private func jsonText(_ value: JSONValue) -> String {
    switch value {
    case .object(let dict):
        return dict.map { "\($0.key): \(jsonText($0.value))" }.sorted().joined(separator: " · ")
    case .array(let items):
        return items.map(jsonText).joined(separator: " · ")
    case .string(let text):
        return text
    case .number(let number):
        if number == number.rounded(), abs(number) < 1e15 { return String(Int(number)) }
        return String(number)
    case .bool(let flag):
        return flag ? "true" : "false"
    case .null:
        return "null"
    }
}

private func optionalText(_ value: JSONValue?) -> String {
    guard let value else { return "—" }
    return jsonText(value)
}

struct LocalImagePreview: View {
    let path: String
    let label: String

    var body: some View {
        if let image = NSImage(contentsOfFile: path) {
            Image(nsImage: image)
                .resizable()
                .aspectRatio(contentMode: .fit)
                .frame(maxWidth: 420, maxHeight: 220)
                .clipShape(RoundedRectangle(cornerRadius: 6))
                .accessibilityLabel("\(label) 本地图像")
        } else {
            Label("无法解码本地图像：\(path)", systemImage: "exclamationmark.triangle.fill")
                .font(.caption2)
                .foregroundStyle(.red)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityLabel("\(label) 图像解码失败；未计为已查看")
        }
    }
}

struct ImportReadinessBadge: View {
    let importReady: Bool
    let label: String

    var body: some View {
        Label(importReady ? "import_ready：是" : "import_ready：否", systemImage: importReady ? "checkmark.circle.fill" : "xmark.octagon.fill")
            .font(.caption)
            .foregroundStyle(importReady ? .green : .red)
            .accessibilityLabel(label)
    }
}

// MARK: - Phase 21E B1: Phase 18B1 audio/caption workbench preview

struct Phase18B1PreviewSection: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Divider()
            if let workbench = model.phase18B1Preview {
                content(workbench: workbench)
            } else {
                Label("Phase 18B1 预览已失效，请重新选择 bundle", systemImage: "exclamationmark.triangle")
                    .font(.headline)
                    .foregroundStyle(.orange)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
    }

    private func content(workbench: Phase18B1Workbench) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("Phase 18B1 音频字幕包预览（只读）", systemImage: "eye.fill").font(.headline)
            HStack(spacing: 10) {
                ImportReadinessBadge(importReady: workbench.importReady, label: "Phase 18B1 bundle import_ready 状态")
                Text("bundle \(workbench.shortBundleSHA)").monospacedDigit()
                Text("stage \(workbench.resultingStageStatus) · receipt \(workbench.receiptStatus) · mode \(workbench.executionMode)").monospacedDigit()
            }
            .font(.caption2)
            if !workbench.importReady {
                Label("不可导入：\(workbench.receiptStatus)（generated_pending_review / dry-run 只读展示，不导入）", systemImage: "xmark.octagon")
                    .font(.caption.bold())
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
            GroupBox("音频证据") {
                evidenceContent(workbench.evidence)
            }
            if let caption = workbench.caption {
                GroupBox("字幕计划") {
                    captionContent(caption)
                }
            }
            if let finishing = workbench.finishing {
                GroupBox("finishing 计划") {
                    finishingContent(finishing)
                }
            }
            if let approval = workbench.approval {
                GroupBox("审批") {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("bundle：\(shortSHA(approval.approvalBundleSHA256))").font(.caption2).monospacedDigit()
                        Text("subject：\(approval.subjectKind) · \(shortSHA(approval.subjectSHA256))").font(.caption2).monospacedDigit()
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            GroupBox("执行请求") {
                VStack(alignment: .leading, spacing: 4) {
                    Text("request：\(shortSHA(workbench.request.audioCaptionExecutionRequestSHA256))").font(.caption2).monospacedDigit()
                    ForEach(Array(workbench.request.steps.enumerated()), id: \.offset) { _, step in
                        HStack(spacing: 6) {
                            Text("#\(step.sequence)").monospacedDigit()
                            Text("\(step.tool).\(step.action)")
                            Text(step.readbackRequired ? "readback 必需" : "无需 readback").font(.caption2).foregroundStyle(step.readbackRequired ? .orange : .secondary)
                        }
                        .font(.caption)
                    }
                    Text("custom delivery：\(workbench.request.customCaptionDelivery)").font(.caption2).foregroundStyle(.secondary)
                    let external = workbench.request.externalActions
                    Text("external actions：cloud \(external.cloud ? "是" : "否") · tts \(external.tts ? "是" : "否") · music \(external.musicGeneration ? "是" : "否")")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            GroupBox("执行回执") {
                receiptContent(workbench.receipt, workbench: workbench)
            }
            importOrBlock(workbench)
            Text("音频证据与字幕为 bridge 回放投影：显示 bundle 不构成听过音频或复核过字幕的证据（heard_audio 以 bridge 报告为准）；本阶段 App 未执行音频/字幕 Resolve 操作。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func evidenceContent(_ evidence: B1AudioEvidenceSummary) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 8) {
                if evidence.heardAudio {
                    Label("heard_audio：是", systemImage: "checkmark.circle.fill")
                        .foregroundStyle(.green)
                } else {
                    Label("未听音频（heard_audio=false）", systemImage: "exclamationmark.triangle.fill")
                        .font(.caption.bold())
                        .foregroundStyle(.red)
                }
                Spacer()
                Text("review：\(evidence.reviewStatus)").font(.caption2).foregroundStyle(.secondary)
            }
            if !evidence.heardAudio {
                Text("醒目提示：该 bundle 未标记为已听音频；显示清单/字幕不能代替实际收听，不得视为音频已复核。")
                    .font(.caption2.bold())
                    .foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Text("manifest：\(shortSHA(evidence.audioEvidenceManifestSHA256))").font(.caption2).monospacedDigit()
            Text("origin：\(evidence.origin) · 语言：\(evidence.language ?? "未知/未提供")").font(.caption2)
            Text("timeline：fps \(evidence.timeline.fps.numerator)/\(evidence.timeline.fps.denominator) · [\(evidence.timeline.startFrame), \(evidence.timeline.endFrame)] · cues \(evidence.cueCount)")
                .font(.caption2)
                .monospacedDigit()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func captionContent(_ caption: B1CaptionPlanSummary) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("plan：\(shortSHA(caption.captionPlanSHA256))").font(.caption2).monospacedDigit()
            Text("format：\(caption.format) · profile：\(caption.profile)").font(.caption2)
            let style = caption.style
            Text("style：\(style.name) · \(style.fontFamily) \(style.fontSize, specifier: "%.1f")pt · \(style.color)").font(.caption2)
            let safe = caption.safeArea
            Text("safe area：L \(safe.left, specifier: "%.2f") · R \(safe.right, specifier: "%.2f") · T \(safe.top, specifier: "%.2f") · B \(safe.bottom, specifier: "%.2f")")
                .font(.caption2)
                .foregroundStyle(.secondary)
            Text("line break：\(caption.lineBreakPolicy.mode) · max \(caption.lineBreakPolicy.maxLines) 行 · \(caption.lineBreakPolicy.maxCharsPerLine) 字符/行")
                .font(.caption2)
                .foregroundStyle(.secondary)
            LazyVStack(alignment: .leading, spacing: 4) {
                ForEach(Array(caption.cues.enumerated()), id: \.offset) { _, cue in
                    HStack(alignment: .top, spacing: 6) {
                        Text("#\(cue.order)").monospacedDigit().font(.caption2)
                        Text("[\(cue.start), \(cue.end))").monospacedDigit().font(.caption2)
                        Text(cue.text).font(.caption2).fixedSize(horizontal: false, vertical: true)
                        Spacer()
                        Text(shortSHA(cue.textSHA)).monospacedDigit().font(.caption2).foregroundStyle(.secondary)
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func finishingContent(_ finishing: B1FinishingPlanSummary) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("plan：\(shortSHA(finishing.audioFinishingPlanSHA256))").font(.caption2).monospacedDigit()
            Text("status：\(finishing.status) · profile：\(finishing.profile)").font(.caption2)
            Text("loudness target：\(optionalText(finishing.loudnessTarget)) · peak target：\(optionalText(finishing.peakTarget))").font(.caption2).foregroundStyle(.secondary)
            if !finishing.targets.isEmpty {
                Text("targets").font(.caption.bold())
                ForEach(Array(finishing.targets.enumerated()), id: \.offset) { _, target in
                    Text("\(target.trackType) #\(target.trackIndex) · item \(target.itemIndex) · timeline \(shortSHA(target.timelineItemID)) · media \(shortSHA(target.mediaPoolItemID))")
                        .font(.caption2)
                        .monospacedDigit()
                }
            }
            if !finishing.operations.isEmpty {
                Text("operations").font(.caption.bold())
                ForEach(Array(finishing.operations.enumerated()), id: \.offset) { _, operation in
                    Text("timeline \(shortSHA(operation.timelineItemID)) · properties \(jsonText(operation.properties))")
                        .font(.caption2)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            if let measurement = finishing.measurement {
                Text("measurement：\(shortSHA(measurement.measurementSHA256)) · raw \(shortSHA(measurement.rawReportSHA256)) · loudness \(optionalText(measurement.loudness)) · peak \(optionalText(measurement.peak))")
                    .font(.caption2)
                    .monospacedDigit()
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func receiptContent(_ receipt: B1ExecutionReceiptSummary, workbench: Phase18B1Workbench) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            if workbench.receiptVerifiedFromLiveResolve {
                Label("证据来源：\(receipt.evidenceOrigin)（Resolve 实时执行）", systemImage: "checkmark.seal.fill")
                    .font(.caption.bold())
                    .foregroundStyle(.green)
            } else if workbench.receiptVerifiedOriginMismatch {
                Label("警告：receipt 为已验证状态但证据来源不是 davinci_resolve_pro_live（\(receipt.evidenceOrigin)）", systemImage: "exclamationmark.triangle.fill")
                    .font(.caption.bold())
                    .foregroundStyle(.red)
            } else {
                Label("证据来源：\(receipt.evidenceOrigin)\(receipt.evidenceOrigin == EvidenceOrigin.localContractValidation ? "（本地契约验证）" : "")", systemImage: "info.circle")
                    .font(.caption2)
                    .foregroundStyle(.orange)
            }
            Text("receipt：\(shortSHA(receipt.audioCaptionExecutionReceiptSHA256))").font(.caption2).monospacedDigit()
            Text("sidecar present：\(receipt.sidecarPresent ? "是" : "否")").font(.caption2)
            if let sidecar = receipt.sidecar {
                Text("sidecar：\(sidecar.path) · \(sidecar.format) · \(sidecar.size) bytes · cues \(sidecar.cueCount)")
                    .font(.caption2)
                    .lineLimit(1)
                    .truncationMode(.middle)
                Text("sidecar SHA：\(shortSHA(sidecar.sha256)) · receipt \(shortSHA(sidecar.sidecarReceiptSHA256))")
                    .font(.caption2)
                    .monospacedDigit()
                Text("resolve insertion：\(sidecar.resolveInsertion)").font(.caption2).foregroundStyle(.secondary)
            }
            if let reason = receipt.failureReason, !reason.isEmpty {
                Label("失败：\(reason)（step \(receipt.failedStep.map(String.init) ?? "—") · \(receipt.failedAction ?? "—")）", systemImage: "xmark.octagon.fill")
                    .font(.caption2)
                    .foregroundStyle(.red)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder
    private func importOrBlock(_ workbench: Phase18B1Workbench) -> some View {
        if workbench.importReady {
            Button {
                Task { await model.importPreviewedPhase18B1() }
            } label: {
                Label("确认导入已验证 Phase18B1 bundle", systemImage: "square.and.arrow.down")
            }
            .buttonStyle(.borderedProminent)
            .disabled(model.isBusy || model.selectedRun?.canImportPhase18B1 != true)
            .accessibilityLabel("确认导入已验证 Phase18B1 bundle 到当前运行")
        } else {
            Label("bundle 未就绪（import_ready=false），不能导入；仅只读预览。", systemImage: "xmark.octagon")
                .font(.caption)
                .foregroundStyle(.red)
        }
    }
}

// MARK: - Phase 21E B2: Phase 18B2 style/HDR/QC workbench preview

struct Phase18B2PreviewSection: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Divider()
            if let workbench = model.phase18B2Preview {
                content(workbench: workbench)
            } else {
                Label("Phase 18B2 预览已失效，请重新选择 bundle", systemImage: "exclamationmark.triangle")
                    .font(.headline)
                    .foregroundStyle(.orange)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
    }

    private func content(workbench: Phase18B2Workbench) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("Phase 18B2 风格/HDR/QC 包预览（只读）", systemImage: "eye.fill").font(.headline)
            HStack(spacing: 10) {
                ImportReadinessBadge(importReady: workbench.importReady, label: "Phase 18B2 bundle import_ready 状态")
                Text("bundle \(workbench.shortBundleSHA)").monospacedDigit()
                Text("stage \(workbench.resultingStageStatus)").monospacedDigit()
            }
            .font(.caption2)
            if !workbench.importReady {
                Label("不可导入：本地契约无 executed_verified 调色回执与 verified 视觉 QC（pending_visual_review / dry-run 只读展示，不导入）", systemImage: "xmark.octagon")
                    .font(.caption.bold())
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
            GroupBox("风格卡（style card）") {
                styleContent(workbench.style)
            }
            GroupBox("HDR 调色计划") {
                gradeContent(workbench.grade)
            }
            GroupBox("调色请求") {
                VStack(alignment: .leading, spacing: 4) {
                    Text("request：\(shortSHA(workbench.request.gradeExecutionRequestSHA256)) · mode：\(workbench.request.mode)").font(.caption2).monospacedDigit()
                    ForEach(Array(workbench.request.steps.enumerated()), id: \.offset) { _, step in
                        Text("#\(step.sequence) \(step.tool).\(step.action)").font(.caption).monospacedDigit()
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            GroupBox("调色回执（grade receipt）") {
                VStack(alignment: .leading, spacing: 4) {
                    if workbench.gradeReceipt.verifiedFromLiveResolve {
                        Label("证据来源：\(workbench.gradeReceipt.evidenceOrigin)（Resolve 实时执行）", systemImage: "checkmark.seal.fill")
                            .font(.caption.bold())
                            .foregroundStyle(.green)
                    } else if workbench.gradeReceipt.verifiedOriginMismatch {
                        Label("警告：grade receipt 为 executed_verified 但证据来源不是 davinci_resolve_pro_live（\(workbench.gradeReceipt.evidenceOrigin)）", systemImage: "exclamationmark.triangle.fill")
                            .font(.caption.bold())
                            .foregroundStyle(.red)
                    } else {
                        Label("证据来源：\(workbench.gradeReceipt.evidenceOrigin)\(workbench.gradeReceipt.evidenceOrigin == EvidenceOrigin.localContractValidation ? "（本地契约验证）" : "")", systemImage: "info.circle")
                            .font(.caption2)
                            .foregroundStyle(.orange)
                    }
                    Text("status：\(workbench.gradeReceipt.status)").font(.caption.bold())
                        .foregroundStyle(workbench.gradeReceipt.verifiedFromLiveResolve ? .green : (workbench.gradeReceipt.verifiedOriginMismatch ? .red : .orange))
                    Text("mode：\(workbench.gradeReceipt.mode) · responses：\(workbench.gradeReceipt.responseCount)").font(.caption2)
                    Text("grade receipt：\(shortSHA(workbench.gradeReceipt.gradeExecutionReceiptSHA256)) · render receipt：\(shortSHA(workbench.gradeReceipt.renderReceiptSHA256 ?? ""))")
                        .font(.caption2)
                        .monospacedDigit()
                    if let reason = workbench.gradeReceipt.failure.failureReason, !reason.isEmpty {
                        Label("失败：\(reason)（step \(workbench.gradeReceipt.failure.failedStepSequence.map(String.init) ?? "—") · \(workbench.gradeReceipt.failure.failedAction ?? "—")）", systemImage: "xmark.octagon.fill")
                            .font(.caption2)
                            .foregroundStyle(.red)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            GroupBox("视觉 QC") {
                qcContent(workbench.qc)
            }
            GroupBox("绑定哈希") {
                VStack(alignment: .leading, spacing: 2) {
                    Text("style \(shortSHA(workbench.shas.styleCardSHA256))").font(.caption2).monospacedDigit()
                    Text("plan \(shortSHA(workbench.shas.hdrGradePlanSHA256))").font(.caption2).monospacedDigit()
                    Text("request \(shortSHA(workbench.shas.gradeExecutionRequestSHA256)) · receipt \(shortSHA(workbench.shas.gradeExecutionReceiptSHA256)) · QC \(shortSHA(workbench.shas.visualQCReceiptSHA256))")
                        .font(.caption2)
                        .monospacedDigit()
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            importOrBlock(workbench)
            Text("风格卡、DRX 目标/动作与 QC 帧仅为契约展示：本 App 不应用 LUT/DRX、不执行调色或渲染；显示 QC 帧与观察不视为 reviewed/verified，也不制造视觉复核真值。")
                .font(.caption)
                .foregroundStyle(.orange)
                .fixedSize(horizontal: false, vertical: true)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func styleContent(_ style: B2StyleCardSummary) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("\(style.styleName) · artifact v\(style.artifactVersion)").font(.caption.bold())
            Text("reference：\(style.referenceSource.kind) · \(style.referenceSource.words ?? "—")").font(.caption2)
            if let image = style.referenceSource.image {
                LocalImagePreview(path: image.path, label: "风格参考图")
                Text("reference 图 SHA：\(shortSHA(image.sha256)) · \(image.size) bytes").font(.caption2).monospacedDigit()
            }
            Text("reference_is_lut：\(style.referenceIsLUT ? "是" : "否") · interpretation：\(style.interpretation.mode) · choices：\(style.interpretation.choicesRecorded ? "已记录" : "未记录")")
                .font(.caption2)
                .foregroundStyle(.secondary)
            Text("palette：\(jsonText(style.palette))").font(.caption2).fixedSize(horizontal: false, vertical: true)
            Text("white balance：\(jsonText(style.whiteBalance))").font(.caption2).fixedSize(horizontal: false, vertical: true)
            Text("contrast/density：\(jsonText(style.contrastDensity))").font(.caption2).fixedSize(horizontal: false, vertical: true)
            Text("black point：\(style.blackPoint) · highlights：\(style.highlightBehavior) · saturation：\(style.saturation)")
                .font(.caption2)
                .fixedSize(horizontal: false, vertical: true)
            Text("skin：\(style.skinHandling) · texture：\(style.texture)").font(.caption2).fixedSize(horizontal: false, vertical: true)
            Text("HDR constraints：\(jsonText(style.hdrConstraints))").font(.caption2).fixedSize(horizontal: false, vertical: true)
            Text("style card SHA：\(shortSHA(style.styleCardSHA256))").font(.caption2).monospacedDigit()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func gradeContent(_ grade: B2GradePlanSummary) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("artifact v\(grade.artifactVersion) · status：\(grade.status)").font(.caption.bold())
            Text("pipeline：\(jsonText(grade.colorPipeline)) · recovery：\(jsonText(grade.recovery))").font(.caption2).fixedSize(horizontal: false, vertical: true)
            GroupBox("DRX") {
                VStack(alignment: .leading, spacing: 2) {
                    Text(grade.drx.path).font(.caption2).lineLimit(1).truncationMode(.middle)
                    Text("SHA：\(shortSHA(grade.drx.sha256)) · \(grade.drx.size) bytes · nodes \(grade.drx.nodeCount)").font(.caption2).monospacedDigit()
                    Text("node roles：\(grade.drx.nodeRoles.joined(separator: ", "))").font(.caption2).foregroundStyle(.secondary)
                    if let validation = grade.drxValidation, validation.present {
                        Text("DRX validation：\(validation.tool ?? "—") \(validation.toolVersion ?? "—") · artifact \(shortSHA(validation.validationArtifactSHA256 ?? ""))")
                            .font(.caption2)
                            .monospacedDigit()
                    } else {
                        Text("DRX validation：未提供").font(.caption2).foregroundStyle(.orange)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            if !grade.targets.isEmpty {
                Text("targets").font(.caption.bold())
                ForEach(Array(grade.targets.enumerated()), id: \.offset) { _, target in
                    Text("\(target.trackType) #\(target.trackIndex) · item \(target.itemIndex) · timeline \(shortSHA(target.timelineItemID)) · media \(shortSHA(target.mediaPoolItemID))")
                        .font(.caption2)
                        .monospacedDigit()
                }
            }
            if !grade.technicalBalanceSteps.isEmpty {
                Text("technical balance steps").font(.caption.bold())
                ForEach(Array(grade.technicalBalanceSteps.enumerated()), id: \.offset) { _, step in
                    Text(step).font(.caption2).fixedSize(horizontal: false, vertical: true)
                }
            }
            if !grade.creativeSteps.isEmpty {
                Text("creative steps").font(.caption.bold())
                ForEach(Array(grade.creativeSteps.enumerated()), id: \.offset) { _, step in
                    Text(step).font(.caption2).fixedSize(horizontal: false, vertical: true)
                }
            }
            if !jsonText(grade.dolbyVision).isEmpty && jsonText(grade.dolbyVision) != "null" {
                Text("Dolby Vision：\(jsonText(grade.dolbyVision))").font(.caption2).fixedSize(horizontal: false, vertical: true)
            }
            Text("plan SHA：\(shortSHA(grade.hdrGradePlanSHA256))").font(.caption2).monospacedDigit()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func qcContent(_ qc: B2QCSummary) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("status：\(qc.status) · visual QC receipt：\(shortSHA(qc.visualQCReceiptSHA256))")
                .font(.caption.bold())
                .foregroundStyle(qc.status == "verified" ? .green : .orange)
            if qc.frames.isEmpty {
                Text("无 QC 帧").font(.caption2).foregroundStyle(.secondary)
            } else {
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 300), spacing: 12)], alignment: .leading, spacing: 12) {
                    ForEach(Array(qc.frames.enumerated()), id: \.offset) { _, frame in
                        VStack(alignment: .leading, spacing: 6) {
                            HStack(spacing: 6) {
                                Text("帧 \(frame.frameID)").font(.caption.bold())
                                Text(frame.phase).font(.caption2).padding(.horizontal, 6).padding(.vertical, 2).background(.blue.opacity(0.18)).clipShape(Capsule())
                                Spacer()
                                Text("\(formatSeconds(frame.timeSeconds))s").font(.caption2).monospacedDigit()
                            }
                            LocalImagePreview(path: frame.path, label: "QC 帧 \(frame.frameID)")
                            Text("SHA：\(shortSHA(frame.sha256)) · \(frame.size) bytes").font(.caption2).monospacedDigit()
                            Text("timeline item：\(shortSHA(frame.timelineItemID))").font(.caption2).monospacedDigit()
                            Text("camera：\(frame.cameraGroup) · lighting：\(frame.lightingGroup) · origin：\(frame.origin)").font(.caption2).foregroundStyle(.secondary)
                            Text("描述：\(frame.description)").font(.caption2).fixedSize(horizontal: false, vertical: true)
                            Text("显示仅为本机渲染；不因显示而视为已复核。").font(.caption2).foregroundStyle(.tertiary)
                        }
                        .padding(10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(.quaternary.opacity(0.3))
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            GroupBox("strict review 投影") {
                VStack(alignment: .leading, spacing: 2) {
                    if let strict = qc.strictReview, strict.present {
                        Text("origin：\(strict.origin ?? "—") · reviewer：\(strict.reviewer ?? "—")").font(.caption2)
                        Text("commit receipt：\(shortSHA(strict.commitReceiptSHA256 ?? "")) · \(strict.commitReceiptStatus ?? "—")").font(.caption2).monospacedDigit()
                        Text("quality receipt：\(shortSHA(strict.qualityReceiptSHA256 ?? "")) · \(strict.qualityReceiptStatus ?? "—")").font(.caption2).monospacedDigit()
                        Text("random spot check：\(strict.randomSpotCheck.map { $0 ? "是" : "否" } ?? "—")").font(.caption2)
                        if !strict.observations.isEmpty {
                            ForEach(Array(strict.observations.enumerated()), id: \.offset) { _, observation in
                                Text("帧 \(observation.frameID)：\(observation.observation)").font(.caption2).fixedSize(horizontal: false, vertical: true)
                            }
                        }
                        Text("strict review SHA：\(shortSHA(strict.strictReviewSHA256 ?? ""))").font(.caption2).monospacedDigit()
                    } else {
                        Text("strict review：未提供（present=false）").font(.caption2).foregroundStyle(.orange)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder
    private func importOrBlock(_ workbench: Phase18B2Workbench) -> some View {
        if workbench.importReady {
            Button {
                Task { await model.importPreviewedPhase18B2() }
            } label: {
                Label("确认导入已验证 Phase18B2 bundle", systemImage: "square.and.arrow.down")
            }
            .buttonStyle(.borderedProminent)
            .disabled(model.isBusy || model.selectedRun?.canImportPhase18B2 != true)
            .accessibilityLabel("确认导入已验证 Phase18B2 bundle 到当前运行")
        } else {
            Label("bundle 未就绪（import_ready=false），不能导入；仅只读预览。", systemImage: "xmark.octagon")
                .font(.caption)
                .foregroundStyle(.red)
        }
    }

    private func formatSeconds(_ value: Double) -> String { String(format: "%.2f", value) }
}

// MARK: - Phase 21E delivery: Phase 18B2 delivery workbench preview

struct DeliveryPreviewSection: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Divider()
            if let workbench = model.deliveryPreview {
                content(workbench: workbench)
            } else {
                Label("Delivery 预览已失效，请重新选择 bundle", systemImage: "exclamationmark.triangle")
                    .font(.headline)
                    .foregroundStyle(.orange)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
    }

    private func content(workbench: DeliveryWorkbench) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Label(
                workbench.isVerifiedFromLiveResolve
                    ? "Delivery 验证预览（Resolve 实时回读）"
                    : "Delivery 包预览（只读）",
                systemImage: workbench.isVerifiedFromLiveResolve ? "checkmark.seal.fill" : "eye.fill"
            )
            .font(.headline)
            HStack(spacing: 10) {
                ImportReadinessBadge(importReady: workbench.importReady, label: "Delivery bundle import_ready 状态")
                Text("bundle \(workbench.shortBundleSHA)").monospacedDigit()
                Text("stage \(workbench.resultingStageStatus)").monospacedDigit()
            }
            .font(.caption2)
            if workbench.isVerifiedFromLiveResolve {
                Label("已验证：Resolve 本地渲染完成，输出文件存在且通过交付 QC；未启用上传。", systemImage: "checkmark.seal.fill")
                    .font(.caption.bold())
                    .foregroundStyle(.green)
                    .fixedSize(horizontal: false, vertical: true)
            } else if workbench.verifiedOriginMismatch {
                Label("拒绝信任：receipt 声称 verified，但证据来源不是 davinci_resolve_live。", systemImage: "xmark.octagon.fill")
                    .font(.caption.bold())
                    .foregroundStyle(.red)
            } else {
                Label("延迟回读：当前只有本地契约，还不代表已渲染或已交付。", systemImage: "exclamationmark.triangle.fill")
                    .font(.caption.bold())
                    .foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if !workbench.importReady {
                Label("不可导入：receipt \(workbench.receipt.status) 未通过当前交付边界的完整校验。", systemImage: "xmark.octagon")
                    .font(.caption.bold())
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
            GroupBox("交付设置（profile）") {
                profileContent(workbench.profile)
            }
            GroupBox("审批与依赖") {
                VStack(alignment: .leading, spacing: 4) {
                    if let approval = workbench.approval, approval.present {
                        Text("审批 bundle：\(shortSHA(approval.approvalBundleSHA256 ?? "")) · subject \(approval.subjectKind ?? "—") · \(shortSHA(approval.subjectSHA256 ?? ""))")
                            .font(.caption2)
                            .monospacedDigit()
                    } else {
                        Text("审批：未提供").font(.caption2).foregroundStyle(.secondary)
                    }
                    dependencyRow("audio_evidence_manifest", workbench.dependencies.audioEvidenceManifest)
                    dependencyRow("caption_plan", workbench.dependencies.captionPlan)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            GroupBox("执行请求") {
                VStack(alignment: .leading, spacing: 4) {
                    Text("request：\(shortSHA(workbench.request.deliveryExecutionRequestSHA256)) · mode：\(workbench.request.mode)").font(.caption2).monospacedDigit()
                    ForEach(Array(workbench.request.steps.enumerated()), id: \.offset) { _, step in
                        Text("#\(step.sequence) \(step.tool).\(step.action)").font(.caption).monospacedDigit()
                    }
                    if workbench.request.containsRenderStart {
                        Label("请求包含经 profile 明确审批的本地安全渲染动作。", systemImage: "play.rectangle.fill")
                            .font(.caption.bold())
                            .foregroundStyle(workbench.isVerifiedFromLiveResolve ? .green : .orange)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            GroupBox("执行回执") {
                VStack(alignment: .leading, spacing: 4) {
                    Text("status：\(workbench.receipt.status)").font(.caption.bold())
                        .foregroundStyle(
                            workbench.isVerifiedFromLiveResolve
                                ? .green
                                : (workbench.receipt.status == "failed" ? .red : .orange)
                        )
                    Text("mode：\(workbench.receipt.mode) · responses：\(workbench.receipt.responseCount)").font(.caption2)
                    Text("证据来源：\(workbench.receipt.evidenceOrigin ?? "未提供")").font(.caption2)
                    Text("receipt：\(shortSHA(workbench.receipt.deliveryExecutionReceiptSHA256))").font(.caption2).monospacedDigit()
                    ForEach(workbench.receipt.outputFiles) { output in
                        Text("输出：\(output.path) · \(output.size) bytes")
                            .font(.caption2)
                            .lineLimit(1)
                            .truncationMode(.middle)
                    }
                    if let reason = workbench.receipt.failureReason, !reason.isEmpty {
                        Label("失败：\(reason)（step \(workbench.receipt.failedStepSequence.map(String.init) ?? "—") · \(workbench.receipt.failedAction ?? "—")）", systemImage: "xmark.octagon.fill")
                            .font(.caption2)
                            .foregroundStyle(.red)
                    }
                    if workbench.isDeferredAtReadback {
                        Text("回执状态为 dry_run/pending 表示仅本地契约：未开始渲染、未交付、未验证。")
                            .font(.caption2)
                            .foregroundStyle(.orange)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            GroupBox("绑定哈希") {
                VStack(alignment: .leading, spacing: 2) {
                    Text("profile \(shortSHA(workbench.keyShas.deliveryProfileSHA256))").font(.caption2).monospacedDigit()
                    Text("request \(shortSHA(workbench.keyShas.deliveryExecutionRequestSHA256)) · receipt \(shortSHA(workbench.keyShas.deliveryExecutionReceiptSHA256))").font(.caption2).monospacedDigit()
                    Text("grade plan \(shortSHA(workbench.keyShas.hdrGradePlanSHA256)) · style \(shortSHA(workbench.keyShas.styleCardSHA256))").font(.caption2).monospacedDigit()
                    Text("grade request \(shortSHA(workbench.keyShas.gradeExecutionRequestSHA256)) · grade receipt \(shortSHA(workbench.keyShas.gradeExecutionReceiptSHA256)) · QC \(shortSHA(workbench.keyShas.visualQCReceiptSHA256))")
                        .font(.caption2)
                        .monospacedDigit()
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            importOrBlock(workbench)
            Text(
                workbench.isVerifiedFromLiveResolve
                    ? "该 bundle 由 Resolve 实时执行日志、输出文件回读与交付 QC 共同绑定；导入后运行进入 complete。"
                    : "该 bundle 仅显示延迟本地契约；在真实 Resolve 回读前不构成已渲染、已交付或已验证。"
            )
            .font(.caption)
            .foregroundStyle(workbench.isVerifiedFromLiveResolve ? .green : .orange)
            .fixedSize(horizontal: false, vertical: true)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func profileContent(_ profile: DeliveryProfileSummary) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("profile：\(shortSHA(profile.deliveryProfileSHA256)) · status：\(profile.status)").font(.caption.bold()).monospacedDigit()
            Text("output root：\(profile.outputRoot)").font(.caption2).lineLimit(1).truncationMode(.middle)
            Text("container：\(profile.container) · codec：\(profile.codec) · color space：\(profile.colorSpace)").font(.caption2)
            Text("resolution：\(profile.resolution.width)×\(profile.resolution.height) · fps：\(profile.fps.numerator)/\(profile.fps.denominator)")
                .font(.caption2)
                .monospacedDigit()
            Text("HDR metadata：\(jsonText(profile.hdrMetadata))").font(.caption2).fixedSize(horizontal: false, vertical: true)
            if !profile.variants.isEmpty {
                Text("variants").font(.caption.bold())
                ForEach(Array(profile.variants.enumerated()), id: \.offset) { _, variant in
                    Text("\(variant.variantID) · \(variant.filename) · \(variant.language)").font(.caption2).monospacedDigit()
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func dependencyRow(_ label: String, _ dependency: DeliveryDependencySummary) -> some View {
        HStack(spacing: 6) {
            MontageLocalizedText(label).font(.caption2).bold()
            if dependency.present {
                Text("已绑定 · \(shortSHA(dependency.artifactSHA256 ?? ""))").font(.caption2).monospacedDigit().foregroundStyle(.green)
            } else {
                Text("未提供").font(.caption2).foregroundStyle(.orange)
            }
        }
    }

    @ViewBuilder
    private func importOrBlock(_ workbench: DeliveryWorkbench) -> some View {
        if workbench.importReady {
            Button {
                Task { await model.importPreviewedDelivery() }
            } label: {
                Label("确认导入已验证 Delivery bundle", systemImage: "square.and.arrow.down")
            }
            .buttonStyle(.borderedProminent)
            .disabled(model.isBusy || model.selectedRun?.canImportDelivery != true)
            .accessibilityLabel("确认导入已验证 Delivery bundle 到当前运行")
        } else {
            Label("bundle 未就绪（import_ready=false），不能导入；仅只读预览。", systemImage: "xmark.octagon")
                .font(.caption)
                .foregroundStyle(.red)
        }
    }
}

struct NewRunView: View {
    /// Chat 与 NewRun 共享的唯一 orchestrationStore（由 ContentView 显式传入）。
    /// mode/profile/duration/idea/source/reference 全部读写该 Store，本视图
    /// 不再维护任何副本；selectedDirectionID、高级恢复兼容的手动路径与机械
    /// 分析进度仍是局部 ephemeral UI。
    @ObservedObject var store: MontageOrchestrationStore
    @EnvironmentObject private var model: AppModel
    @State private var selectedDirectionID: String?
    @State private var isAnalyzingReference = false
    @State private var isShowingAdvancedRecovery = false
    @State private var advancedRecoveryReviewPath = ""

    var body: some View {
        Form {
            Section("制作上下文（Chat/NewRun 共享）") {
                MontageContextEditorView(store: store)
            }
            if store.state.mode == .discover {
                discoverSection
            }
            if isReferenceMode {
                referenceSections
            }
            Section {
                createButton
                if isReferenceMode {
                    createRequirementCaptions
                }
            }
        }
        .formStyle(.grouped)
        .padding(24)
        .navigationTitle("新建运行")
        .onChange(of: store.state) { oldState, newState in
            // 只在实际上下文变更时失效 canonical 审片/机械分析 ephemeral；
            // 同值渲染与 idea/duration/run 投影等无关变化绝不误清。
            guard ReferenceReviewEphemeralInvalidation.shouldInvalidate(previous: oldState, current: newState) else { return }
            clearDiscoverState()
            clearReferenceEphemeralState()
        }
        .onChange(of: model.referenceAnalysis) {
            if model.referenceAnalysis != nil { isAnalyzingReference = false }
        }
        .onChange(of: model.isBusy) {
            if !model.isBusy { isAnalyzingReference = false }
        }
    }

    // MARK: - discover 推荐方向

    private var discoverSection: some View {
        Section("推荐方向") {
            Button("分析素材并生成推荐方向") { analyzeDiscover() }
                .disabled(model.isBusy || store.state.materialSource == nil || store.state.materialSource?.localBinding != nil)
            if model.isBusy {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("正在分析素材并生成索引推荐…").font(.caption).foregroundStyle(.secondary)
                }
            }
            if !model.discoverDirections.isEmpty {
                Text("索引推荐，不是完整视觉理解；创建后仍需 strict frame review。")
                    .font(.caption).foregroundStyle(.secondary)
                if let source = model.discoverInventorySource {
                    Text("素材清单：\(source) · SHA \(shortSHA(model.discoverInventorySHA ?? ""))")
                        .font(.caption2).foregroundStyle(.tertiary)
                }
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 6) {
                        ForEach(model.discoverDirections) { direction in
                            DiscoverDirectionRow(direction: direction, isSelected: selectedDirectionID == direction.directionID) {
                                selectedDirectionID = direction.directionID
                            }
                        }
                    }
                    .padding(.vertical, 2)
                }
                .frame(maxHeight: 260)
            }
        }
    }

    // MARK: - 参考视频机械分析 / strict frame review

    @ViewBuilder private var referenceSections: some View {
        Section("机械分析（仅本地）") {
            Button("复用此参考片已有分析") {
                Task { await model.reuseReferenceAnalysis(sourcePath: store.state.referenceVideoPath) }
            }
            .disabled(model.isBusy || model.referenceVisionJob.isRunning || model.candidateReviewJob.isRunning || store.state.referenceVideoPath.isEmpty)
            Text("按所选视频查找本机已有完整分析；找到后直接用于复刻，不重复运行本地模型。")
                .font(.caption).foregroundStyle(.secondary)
            Button("机械分析参考视频") { analyzeReference() }
                .disabled(model.isBusy || model.referenceVisionJob.isRunning || store.state.referenceVideoPath.isEmpty)
                .accessibilityLabel("机械分析参考视频：仅本地检测场景边界并抽取代表帧，不包含画面理解")
            if showingMechanicalAnalysisProgress {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("正在机械分析参考视频…").font(.caption).foregroundStyle(.secondary)
                }
            } else if model.isBusy {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("正在处理…").font(.caption).foregroundStyle(.secondary)
                }
            }
            if let analysis = model.referenceAnalysis {
                ReferenceAnalysisCard(analysis: analysis)
                if model.referenceVisionJob.phase == .idle && model.referenceReviewReadback == nil {
                    Button("启动本地 Qwen 逐帧审片") {
                        Task { await model.startReferenceVisionJob(analysis: analysis) }
                    }
                    .disabled(model.isBusy)
                }
            }
        }
        Section("目标时长") {
            Text("目标时长在共享制作上下文中配置：必填（>0 且 ≤3600 秒），当前 \(Int(store.state.targetDurationSeconds)) 秒。")
                .font(.caption).foregroundStyle(.secondary)
        }
        Section("参考画面分析（已有报告 / 本地新分析）") {
            if model.referenceVisionJob.phase != .idle {
                ReferenceVisionJobCard(
                    state: model.referenceVisionJob,
                    onCancel: { model.cancelReferenceVisionJob() },
                    onRetry: {
                        guard let analysis = model.referenceAnalysis else { return }
                        Task { await model.retryReferenceVisionJob(analysis: analysis) }
                    }
                )
            }
            if model.candidateReviewJob.phase != .idle {
                CandidateReviewJobCard(
                    state: model.candidateReviewJob,
                    onCancel: { model.cancelCandidateReviewJob() },
                    onRetry: { Task { await model.startCandidateReviewWorkspace() } }
                )
            }
            if let readback = model.referenceReviewReadback {
                ReferenceReviewReadbackCard(readback: readback)
            } else {
                waitingForCanonicalReviewHint
            }
            advancedRecoverySection
        }
    }

    private var waitingForCanonicalReviewHint: some View {
        VStack(alignment: .leading, spacing: 4) {
            Label("等待本地视觉与 canonical 回读", systemImage: "hourglass")
                .font(.caption.bold())
            Text("App 会让固定 Qwen 读取每个机械抽帧，再卸载 Qwen 并由固定 Gemma 独立盲审；无硬冲突且 Bridge canonical 回读匹配后才会解锁创建。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    /// 高级恢复兼容：手动 JSON picker 仅保留选择/显示/复制，默认收起并明确
    /// 标注不是可信主路径；不解锁普通创建按钮，不覆盖 canonical 状态。
    @ViewBuilder private var advancedRecoverySection: some View {
        DisclosureGroup("高级恢复兼容（非可信主路径）", isExpanded: $isShowingAdvancedRecovery) {
            VStack(alignment: .leading, spacing: 6) {
                Text("手动选择 strict frame review JSON 仅供恢复/调试；它不是可信主路径，不解锁创建按钮，也不覆盖 canonical 状态。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                HStack(spacing: 8) {
                    Text(advancedRecoveryReviewPath.isEmpty ? "尚未选择" : advancedRecoveryReviewPath)
                        .lineLimit(1).truncationMode(.middle)
                        .font(.caption2).monospaced()
                    Spacer()
                    Button("选择") { advancedRecoveryReviewPath = chooseJSON() }
                        .disabled(model.referenceAnalysis == nil || model.isBusy)
                        .accessibilityLabel("高级恢复：选择 strict frame review JSON（不解锁普通创建）")
                    if !advancedRecoveryReviewPath.isEmpty {
                        Button("复制路径") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString(advancedRecoveryReviewPath, forType: .string)
                        }
                    }
                }
                if !advancedRecoveryReviewPath.isEmpty {
                    Text("仅展示/复制，不参与创建门。")
                        .font(.caption2).foregroundStyle(.tertiary)
                }
            }
            .padding(.vertical, 4)
        }
        .font(.caption)
    }

    // MARK: - 创建按钮与缺项提示

    @ViewBuilder private var createButton: some View {
        if store.state.mode == .discover {
            Button("按此方向创建待审批运行") { create() }
                .buttonStyle(.borderedProminent)
                .disabled(!canCreate)
        } else if isReferenceMode {
            Button(store.state.mode == .remake ? "创建待审批复刻运行" : "创建待审批运行（想法+参考）") { create() }
                .buttonStyle(.borderedProminent)
                .disabled(!canCreate)
                .accessibilityHint("创建的是待审批运行：仍需 Agent 视觉复核与人工审批，不代表已完成复刻或已理解画面")
        } else {
            Button("创建待审批运行") { create() }
                .buttonStyle(.borderedProminent)
                .disabled(!canCreate)
        }
    }

    @ViewBuilder private var createRequirementCaptions: some View {
        let readiness = MontageContextReadiness.readiness(state: store.state)
        if case .missing(let items) = readiness {
            ForEach(items, id: \.self) { item in
                Text(item).font(.caption).foregroundStyle(.secondary)
            }
        }
        if store.state.mode == .discover, selectedCompilableDirection == nil {
            Text("需先分析素材并选择可编译的推荐方向。").font(.caption).foregroundStyle(.secondary)
        }
        if isReferenceMode {
            switch ReferenceReviewReadiness.evaluate(
                analysis: model.referenceAnalysis,
                readback: model.referenceReviewReadback,
                storeReferenceVideoPath: store.state.referenceVideoPath
            ) {
            case .ready:
                EmptyView()
            case .referenceNotConfigured:
                Text("需先配置参考视频（合法绝对路径）。").font(.caption).foregroundStyle(.secondary)
            case .missingAnalysis:
                Text("需先完成参考视频机械分析。").font(.caption).foregroundStyle(.secondary)
            case .analysisNotMechanicalOnly:
                Text("机械分析未处于 mechanical_only 状态，无法创建。").font(.caption).foregroundStyle(.secondary)
            case .waitingForAgentReview:
                Text("等待本地 Qwen 逐帧观察、Gemma 盲审与 canonical 回读。").font(.caption).foregroundStyle(.secondary)
            case .invalidReadback:
                Text("canonical 审片回读无效，已拒绝创建。").font(.caption).foregroundStyle(.secondary)
            case .sourceMismatch:
                Text("审片回读参考来源与当前参考视频不一致。").font(.caption).foregroundStyle(.secondary)
            case .bindingMismatch:
                Text("审片回读与当前机械分析绑定不一致（路径/SHA/数量）。").font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    // MARK: - 状态与动作

    private var isReferenceMode: Bool {
        store.state.mode == .remake || store.state.mode == .hybrid
    }

    private var showingMechanicalAnalysisProgress: Bool {
        isAnalyzingReference && model.isBusy
    }

    private var selectedCompilableDirection: DiscoverDirection? {
        guard store.state.mode == .discover else { return nil }
        return model.discoverDirections.first { $0.directionID == selectedDirectionID && $0.isCompilable }
    }

    private var canCreate: Bool {
        guard !model.isBusy, !model.referenceVisionJob.isRunning else { return false }
        return NewRunCreateRequest.request(
            storeState: store.state,
            selectedDirectionID: store.state.mode == .discover ? selectedCompilableDirection?.directionID : nil,
            discoverInventorySHA256: model.discoverInventorySHA,
            referenceAnalysis: model.referenceAnalysis,
            referenceReviewReadback: model.referenceReviewReadback
        ) != nil
    }

    private func create() {
        let request = NewRunCreateRequest.request(
            storeState: store.state,
            selectedDirectionID: store.state.mode == .discover ? selectedCompilableDirection?.directionID : nil,
            discoverInventorySHA256: model.discoverInventorySHA,
            referenceAnalysis: model.referenceAnalysis,
            referenceReviewReadback: model.referenceReviewReadback
        )
        guard let request else {
            model.message = "创建请求缺少必要绑定（请先完成制作上下文与前置分析）"
            return
        }
        Task {
            switch request {
            case .createIdea(let idea, let profile, let duration, let sourceKind, let sourcePath,
                             let expectedDatabaseSHA256):
                if sourceKind == "database" {
                    await model.createIdea(idea: idea, profile: profile, duration: duration,
                                           databasePath: sourcePath,
                                           expectedDatabaseSHA256: expectedDatabaseSHA256)
                } else {
                    await model.createIdea(idea: idea, profile: profile, duration: duration, inventoryPath: sourcePath)
                }
            case .createDiscover(let directionID, let profile, let duration, let sourceKind, let sourcePath, _):
                await model.createDiscover(directionID: directionID, profile: profile, duration: duration, sourceKind: sourceKind, sourcePath: sourcePath)
            case .createReference(let mode, let profile, let duration, let idea, let sourceKind, let sourcePath, _, let frameReviewPath):
                await model.createReference(mode: mode, profile: profile, duration: duration, idea: idea, sourceKind: sourceKind, sourcePath: sourcePath, frameReviewPath: frameReviewPath)
            }
        }
    }

    private func analyzeDiscover() {
        guard let source = store.state.materialSource else { return }
        Task { await model.loadDiscoverDirections(profile: store.state.profile.rawValue, sourceKind: source.kind, sourcePath: source.path) }
    }

    private func analyzeReference() {
        guard !store.state.referenceVideoPath.isEmpty else { return }
        isAnalyzingReference = true
        Task { await model.analyzeReference(sourcePath: store.state.referenceVideoPath) }
    }

    private func clearDiscoverState() {
        selectedDirectionID = nil
        model.clearDiscoverRecommendations()
    }

    private func clearReferenceEphemeralState() {
        isAnalyzingReference = false
        advancedRecoveryReviewPath = ""
        isShowingAdvancedRecovery = false
        // 制作上下文实际变更：canonical 审片 readback 与机械分析一并作废
        // （clearReferenceAnalysis 内部同样调用 clearReferenceReviewReadback，
        // 这里显式调用以明确本视图的失效契约）。
        model.clearReferenceReviewReadback()
        model.clearReferenceAnalysis()
    }
}

struct ReferenceVisionJobCard: View {
    let state: ReferenceVisionJobState
    let onCancel: () -> Void
    let onRetry: () -> Void

    private var phaseText: String {
        switch state.phase {
        case .idle: return "未启动"
        case .preparing: return "准备固定本地模型"
        case .qwenGeneration: return "Qwen 正在逐帧观察"
        case .gemmaBlindReview: return "Gemma 正在独立盲审"
        case .qwenSemanticAdjudication: return "Qwen 正在回看原帧并裁决语义"
        case .importing: return "正在导入并 canonical 回读"
        case .completed: return "视觉审核链完成"
        case .conflict: return "发现机器硬冲突，未自动提交"
        case .failed: return "本地视觉任务失败"
        case .cancelled: return "本地视觉任务已取消"
        }
    }

    private var elapsedText: String? {
        guard let started = state.startedAt else { return nil }
        let seconds = Int((state.finishedAt ?? Date()).timeIntervalSince(started))
        return "耗时 \(seconds / 60)分\(seconds % 60)秒"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Label(phaseText, systemImage: state.phase == .completed ? "checkmark.seal.fill" : "eye")
                    .font(.headline)
                Spacer()
                if state.isRunning {
                    Button("取消", role: .cancel, action: onCancel)
                } else if state.phase == .failed || state.phase == .cancelled || state.phase == .conflict {
                    Button("重新运行", action: onRetry)
                }
            }
            if state.totalItems > 0, state.phase != .preparing {
                ProgressView(value: state.progress) {
                    Text("\(state.completedItems) / \(state.totalItems) shots")
                }
            } else if state.isRunning {
                ProgressView()
            }
            HStack(spacing: 10) {
                if state.batchCount > 0 {
                    Text("批次 \(state.batchIndex) / \(state.batchCount)")
                }
                if let item = state.currentItemID {
                    Text("当前 \(item)")
                }
                if let elapsedText {
                    Text(elapsedText)
                }
            }
            .font(.caption)
            .foregroundStyle(.secondary)
            if let model = state.modelID {
                Text("生成：\(model) · 内部复核：Gemma 4 12B（均为本机缓存）")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            if let message = state.message {
                Text(message)
                    .font(.caption)
                    .foregroundStyle(state.phase == .failed || state.phase == .conflict ? .orange : .secondary)
            }
            if !state.conflicts.isEmpty {
                ForEach(state.conflicts) { conflict in
                    Text("阻断 · \(conflict.shotID) · \(conflict.field)：Qwen=\(conflict.generator)，Gemma=\(conflict.reviewer)")
                        .font(.caption2)
                        .foregroundStyle(.orange)
                }
            }
            if let advisories = state.advisories, !advisories.isEmpty {
                ForEach(advisories) { advisory in
                    Text("保留分歧 · \(advisory.shotID) · \(advisory.field)：Qwen=\(advisory.generator)，Gemma=\(advisory.reviewer)")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.28))
        .clipShape(RoundedRectangle(cornerRadius: 10))
    }
}

struct CandidateReviewJobCard: View {
    let state: CandidateReviewJobState
    let onCancel: () -> Void
    let onRetry: () -> Void

    private var phaseText: String {
        switch state.phase {
        case .idle: return "未启动"
        case .resolveBootstrap: return "等待探测 Resolve 原时间线"
        case .resolveDuplicate: return "等待建立候选审核副本"
        case .resolveAssembly: return "等待装配候选审核轨"
        case .resolveCapture: return "等待抓取修复前画面"
        case .geometryPreparing: return "正在准备画面方向检查"
        case .geometryQwen: return "Qwen 正在检查方向、镜像与边框"
        case .geometryGemma: return "Gemma 正在独立复核画面几何"
        case .resolveRepair: return "等待应用受控画面修复"
        case .visionPreparing: return "正在准备修复后候选审片"
        case .visionQwen: return "Qwen 正在理解候选镜头"
        case .visionGemma: return "Gemma 正在独立复核候选镜头"
        case .importing: return "正在组装 Phase17 严格审核包"
        case .previewReady: return "Phase17 预览已就绪"
        case .failed: return "候选审核失败"
        case .cancelled: return "候选审核已取消"
        }
    }

    private var elapsedText: String? {
        guard let started = state.startedAt else { return nil }
        let seconds = Int((state.finishedAt ?? Date()).timeIntervalSince(started))
        return "耗时 \(seconds / 60)分\(seconds % 60)秒"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Label(phaseText, systemImage: state.phase == .previewReady ? "checkmark.seal.fill" : "rectangle.stack.badge.play")
                    .font(.headline)
                Spacer()
                if state.isRunning {
                    Button("取消", role: .cancel, action: onCancel)
                } else if state.phase == .failed || state.phase == .cancelled {
                    Button("重新开始", action: onRetry)
                }
            }
            if state.totalItems > 0, state.isLocalModelRunning {
                ProgressView(value: state.progress) {
                    Text("\(state.completedItems) / \(state.totalItems) candidates")
                }
            } else if state.isLocalModelRunning {
                ProgressView()
            }
            HStack(spacing: 10) {
                if state.batchCount > 0 { Text("批次 \(state.batchIndex) / \(state.batchCount)") }
                if let item = state.currentItemID { Text("当前 \(item)") }
                if let elapsedText { Text(elapsedText) }
            }
            .font(.caption)
            .foregroundStyle(.secondary)
            if let model = state.modelID {
                Text("生成：\(model) · 内部复核：Gemma 4 12B（本机缓存）")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            if let message = state.message {
                Text(message)
                    .font(.caption)
                    .foregroundStyle(state.phase == .failed ? .orange : .secondary)
            }
            Text("审核只写入命名副本；原时间线、源素材和 Windows 语义数据库不变。")
                .font(.caption2)
                .foregroundStyle(.tertiary)
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.28))
        .clipShape(RoundedRectangle(cornerRadius: 10))
    }
}

// MARK: - canonical 审片展示模型与卡（纯展示，不解析 300 字符 detail）

/// canonical 审片卡的纯展示模型：所有字段直接来自已验证的
/// ReferenceReviewReadback；gate/audio 必须用固定人话标签，绝不暗示人工
/// 审核或已听音频。
struct ReferenceReviewDisplayModel: Equatable {
    static let gateScopeHumanText = "结构/覆盖/SHA 门，不等于人工审核"
    static let audioNotReviewedText = "音频未审核"

    let status: String
    let understandingStatus: String
    let nextAction: String
    let reviewer: String
    let gateScopeHumanText: String
    let audioStatusText: String
    let referenceSourcePath: String
    let mechanicalAnalysisPath: String
    let referenceFrameReviewPath: String
    let qualitySidecarPath: String
    let referenceFileSHA256Short: String
    let mechanicalAnalysisSHA256Short: String
    let referenceFrameReviewSHA256Short: String
    let qualitySidecarSHA256Short: String
    let shotCount: Int
    let frameCount: Int
    let shots: [ReferenceReviewShotDisplayModel]

    init(readback: ReferenceReviewReadback) {
        status = readback.status
        understandingStatus = readback.understandingStatus
        nextAction = readback.nextAction
        reviewer = readback.reviewer
        gateScopeHumanText = Self.gateScopeHumanText
        audioStatusText = readback.audioStatus == ReferenceReviewProjection.expectedAudioStatus
            ? Self.audioNotReviewedText
            : readback.audioStatus
        referenceSourcePath = readback.referenceSourcePath
        mechanicalAnalysisPath = readback.mechanicalAnalysisPath
        referenceFrameReviewPath = readback.referenceFrameReviewPath
        qualitySidecarPath = readback.qualitySidecarPath
        referenceFileSHA256Short = Self.shortSHA(readback.referenceFileSHA256)
        mechanicalAnalysisSHA256Short = Self.shortSHA(readback.mechanicalAnalysisSHA256)
        referenceFrameReviewSHA256Short = Self.shortSHA(readback.referenceFrameReviewSHA256)
        qualitySidecarSHA256Short = Self.shortSHA(readback.qualitySidecarSHA256)
        shotCount = readback.shotCount
        frameCount = readback.frameCount
        shots = readback.shots.map(ReferenceReviewShotDisplayModel.init(shot:))
    }

    static func shortSHA(_ value: String) -> String {
        value.count >= 12 ? String(value.prefix(12)) : "—"
    }
}

struct ReferenceReviewShotDisplayModel: Equatable, Identifiable {
    var id: String { shotID }
    let shotID: String
    let inSeconds: Double
    let outSeconds: Double
    let frameIndices: [Int]
    let frameReads: [ReferenceReviewFrameReadDisplayModel]
    let subject: String
    let action: String
    let timing: String
    let composition: String
    let movement: String
    let lighting: String
    let qualityControl: String
    let editorialUse: String

    init(shot: ReferenceReviewShot) {
        shotID = shot.shotID
        inSeconds = shot.inSeconds
        outSeconds = shot.outSeconds
        frameIndices = shot.frameIndices
        frameReads = shot.frameReads.map(ReferenceReviewFrameReadDisplayModel.init(read:))
        subject = shot.subject
        action = shot.action
        timing = shot.timing
        composition = shot.composition
        movement = shot.movement
        lighting = shot.lighting
        qualityControl = shot.qualityControl
        editorialUse = shot.editorialUse
    }
}

struct ReferenceReviewFrameReadDisplayModel: Equatable, Identifiable {
    var id: Int { index }
    let index: Int
    let observation: String

    init(read: ReferenceReviewFrameRead) {
        index = read.index
        observation = read.observation
    }
}

/// canonical 审片回读卡：状态/reviewer/gate_scope 人话/音频未审核/source 与
/// artifact 路径+短 SHA/shot·frame counts；每个 shot 可展开查看 in/out、
/// frame indices、每帧 observation 与 8 个视觉字段。绝不只显示 clip_summary。
private struct ReferenceReviewReadbackCard: View {
    let readback: ReferenceReviewReadback

    var body: some View {
        let display = ReferenceReviewDisplayModel(readback: readback)
        VStack(alignment: .leading, spacing: 8) {
            Label("canonical 审片回读已发布", systemImage: "checkmark.shield")
                .font(.caption.bold())
                .foregroundStyle(.green)
            VStack(alignment: .leading, spacing: 3) {
                Text("状态 \(display.status) · 理解 \(display.understandingStatus) · next \(display.nextAction) · reviewer \(display.reviewer)")
                Text(display.gateScopeHumanText)
                Text(display.audioStatusText)
                Text("shots \(display.shotCount) · frames \(display.frameCount)")
            }
            .font(.caption)
            .foregroundStyle(.secondary)
            DisclosureGroup("artifact 路径与 SHA") {
                VStack(alignment: .leading, spacing: 4) {
                    ReferenceReviewPathRow(label: "参考来源", path: display.referenceSourcePath, sha: display.referenceFileSHA256Short)
                    ReferenceReviewPathRow(label: "机械分析", path: display.mechanicalAnalysisPath, sha: display.mechanicalAnalysisSHA256Short)
                    ReferenceReviewPathRow(label: "frame review", path: display.referenceFrameReviewPath, sha: display.referenceFrameReviewSHA256Short)
                    ReferenceReviewPathRow(label: "quality sidecar", path: display.qualitySidecarPath, sha: display.qualitySidecarSHA256Short)
                }
                .padding(.vertical, 4)
            }
            .font(.caption)
            DisclosureGroup("shots（\(display.shots.count)）逐帧观察与视觉字段") {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(display.shots) { shot in
                        ReferenceReviewShotRow(shot: shot)
                    }
                }
                .padding(.vertical, 4)
            }
            .font(.caption)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.green.opacity(0.07))
        .clipShape(RoundedRectangle(cornerRadius: 8))
    }
}

private struct ReferenceReviewPathRow: View {
    let label: String
    let path: String
    let sha: String

    var body: some View {
        VStack(alignment: .leading, spacing: 1) {
            Text("\(label)：\(path)")
                .lineLimit(1).truncationMode(.middle)
            Text("SHA \(sha)")
                .monospacedDigit().foregroundStyle(.tertiary)
        }
        .font(.caption2)
    }
}

private struct ReferenceReviewShotRow: View {
    let shot: ReferenceReviewShotDisplayModel

    var body: some View {
        DisclosureGroup("shot \(shot.shotID) · \(formatSeconds(shot.inSeconds))–\(formatSeconds(shot.outSeconds)) s · \(shot.frameReads.count) 帧") {
            VStack(alignment: .leading, spacing: 3) {
                Text("frame indices：\(shot.frameIndices.map(String.init).joined(separator: ", "))")
                    .font(.caption2).monospacedDigit()
                ForEach(shot.frameReads) { read in
                    Text("帧 \(read.index)：\(read.observation)")
                        .font(.caption2)
                        .textSelection(.enabled)
                }
                Divider()
                ReferenceReviewFieldRow(label: "subject", value: shot.subject)
                ReferenceReviewFieldRow(label: "action", value: shot.action)
                ReferenceReviewFieldRow(label: "timing", value: shot.timing)
                ReferenceReviewFieldRow(label: "composition", value: shot.composition)
                ReferenceReviewFieldRow(label: "movement", value: shot.movement)
                ReferenceReviewFieldRow(label: "lighting", value: shot.lighting)
                ReferenceReviewFieldRow(label: "quality_control", value: shot.qualityControl)
                ReferenceReviewFieldRow(label: "editorial_use", value: shot.editorialUse)
            }
            .padding(.vertical, 3)
        }
        .font(.caption)
    }
}

private struct ReferenceReviewFieldRow: View {
    let label: String
    let value: String

    var body: some View {
        Text("\(label)：\(value)")
            .font(.caption2)
            .textSelection(.enabled)
    }
}

private struct ReferenceAnalysisCard: View {
    let analysis: ReferenceAnalysisResult

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Label("机械分析完成（仅本地）", systemImage: "waveform.path")
                .font(.caption.bold())
            Text("此卡只展示机械分析（场景边界与代表帧），本身不声称理解画面。画面理解状态请看 canonical 审片回读；已有完整分析可直接复用，无需重复推理。")
                .font(.caption).foregroundStyle(.secondary)
            Text("shots \(analysis.shotCount) · frames \(analysis.frameCount) · mechanical_only \(analysis.isMechanicalOnly ? "是" : "否")")
                .font(.caption2).monospacedDigit()
            Text("reference SHA \(shortSHA(analysis.referenceFileSHA256)) · analysis SHA \(shortSHA(analysis.mechanicalAnalysisSHA256))")
                .font(.caption2).monospacedDigit()
            Text("audio \(analysis.audioStatus) · 理解 \(analysis.understandingStatus) · next \(analysis.nextAction)")
                .font(.caption2).monospacedDigit()
            Divider()
            Text("代表帧（shot / 时间 / 缩略图 / SHA / 路径）").font(.caption.bold())
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 4) {
                    ForEach(analysis.shots) { shot in
                        VStack(alignment: .leading, spacing: 2) {
                            Text("shot \(shot.shotID) · \(formatSeconds(shot.inSeconds))–\(formatSeconds(shot.outSeconds)) s")
                                .font(.caption.bold())
                            ForEach(shot.frames) { frame in
                                HStack(alignment: .top, spacing: 8) {
                                    ReferenceFrameThumbnail(path: frame.absolutePath)
                                        .id(frame.absolutePath)
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text("帧 \(frame.index) · t=\(formatSeconds(frame.timeSeconds)) s")
                                            .font(.caption2).monospacedDigit()
                                        Text("SHA \(shortSHA(frame.sha256))")
                                            .font(.caption2).monospacedDigit().foregroundStyle(.tertiary)
                                        Text(frame.absolutePath)
                                            .font(.caption2).foregroundStyle(.secondary)
                                            .lineLimit(1).truncationMode(.middle)
                                    }
                                }
                            }
                        }
                    }
                }
                .padding(.vertical, 2)
            }
            .frame(maxHeight: 260)
            Text("container：\(analysis.analysisContainerPath)")
                .font(.caption2).foregroundStyle(.tertiary).lineLimit(1).truncationMode(.middle)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.accentColor.opacity(0.08))
        .clipShape(RoundedRectangle(cornerRadius: 8))
    }
}

/// 本地抽帧缩略图：仅通过 NSImage(contentsOfFile:) 读取本地文件，不做任何
/// 视觉推断；LazyVStack 内 onAppear 懒加载，失败时显示明确占位与所在路径。
private struct ReferenceFrameThumbnail: View {
    let path: String
    @State private var image: NSImage?

    var body: some View {
        Group {
            if let image {
                Image(nsImage: image)
                    .resizable()
                    .aspectRatio(contentMode: .fit)
            } else {
                VStack(spacing: 2) {
                    Image(systemName: "photo")
                    Text("无法加载缩略图")
                }
                .font(.caption2)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .frame(width: 96, height: 54)
        .background(Color.black.opacity(0.06))
        .clipShape(RoundedRectangle(cornerRadius: 4))
        .onAppear {
            guard image == nil else { return }
            image = NSImage(contentsOfFile: path)
        }
    }
}

private struct DiscoverDirectionRow: View {
    let direction: DiscoverDirection
    let isSelected: Bool
    let select: () -> Void

    var body: some View {
        Button(action: select) {
            VStack(alignment: .leading, spacing: 4) {
                Text(direction.title).font(.headline).foregroundStyle(.primary)
                if !direction.supportedSummary.isEmpty {
                    Text(direction.supportedSummary).font(.caption).foregroundStyle(.secondary)
                }
                if let reason = direction.blockingGapSummary {
                    Text("无法编译：\(reason)").font(.caption).foregroundStyle(.red)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(8)
            .background(isSelected ? Color.accentColor.opacity(0.14) : Color.clear)
            .clipShape(RoundedRectangle(cornerRadius: 6))
        }
        .buttonStyle(.plain)
        .disabled(!direction.isCompilable)
    }
}

struct SettingsView: View {
    @AppStorage(MontageLanguage.preferenceKey) private var language: MontageLanguage = .english
    @EnvironmentObject private var model: AppModel
    @State private var workspace = ""
    @State private var python = ""
    @State private var runRoot = ""
    @State private var claude = ""
    @State private var pendingPath: SettingsPathField = .workspace
    @State private var pathPickerPresented = false
    @State private var installationPresented = false
    @State private var migrationPresented = false
    @State private var engineConfigurationPresented = false
    @State private var runtimeSetupPresented = false
    @State private var retrievalImportPresented = false
    @State private var advancedPathsExpanded = false

    var body: some View {
        Form {
            Section("界面") {
                Picker("界面语言", selection: $language) {
                    ForEach(MontageLanguage.allCases) { option in
                        Text(verbatim: option.name).tag(option)
                    }
                }
            }
            Section {
              DisclosureGroup("高级：本地路径", isExpanded: $advancedPathsExpanded) {
                pathRow("工作区", value: $workspace, field: .workspace)
                pathRow("Python executable", value: $python, field: .python)
                pathRow("Claude CLI", value: $claude, field: .claude)
                pathRow("运行根目录", value: $runRoot, field: .runRoot)
                Button("保存设置") {
                    guard workspace.hasPrefix("/"), python.hasPrefix("/"), runRoot.hasPrefix("/"), claude.hasPrefix("/") else { model.message = "所有路径必须是绝对路径"; return }
                    model.updateConfiguration(workspaceRoot: workspace, pythonExecutable: python, runRoot: runRoot, claudeExecutable: claude)
                    Task { await model.load() }
                }
                Text("运行根目录应位于工作区内。保存后再检查依赖；Bridge 通过参数调用 Python，不经过 shell。")
                    .font(.caption).foregroundStyle(.secondary)
              }
            }
            Section("首次配置与依赖检查") {
                Text("按顺序完成工作区与运行环境、引擎和素材路径、Windows 索引，然后检查依赖并实际搜索。检查文件存在不等于剪辑已经可用。")
                    .font(.caption).foregroundStyle(.secondary)
                Button("安装到新工作区…") { installationPresented = true }
                Button("迁移到新工作区…") { migrationPresented = true }
                Button("准备 Python / Node 环境…") { runtimeSetupPresented = true }
                Button("配置引擎与素材…") { engineConfigurationPresented = true }
                Button("导入 Windows 索引…") { retrievalImportPresented = true }
                Button(LocalizedStringKey(model.isCheckingEnvironment ? "正在检查…" : "检查已保存配置")) {
                    Task { await model.checkEnvironment() }
                }.disabled(model.isCheckingEnvironment)
                MontageLocalizedText(EnvironmentCheckReport.limits).font(.caption).foregroundStyle(.secondary)
                if let report = model.environmentReport {
                    ForEach(report.setupSteps) { step in
                        VStack(alignment: .leading, spacing: 3) {
                            Text("\(step.id + 1). \(step.title)").font(.headline)
                            MontageLocalizedText(step.detail).font(.caption)
                                .foregroundStyle(step.filesFound ? Color.secondary : Color.orange)
                        }
                    }
                    if let version = report.pythonVersion {
                        Text("Bridge 已运行 · Python \(version)").font(.caption)
                    }
                    ForEach(report.items) { item in
                        VStack(alignment: .leading, spacing: 3) {
                            Label("\(item.title)：\(item.isPresent ? "已找到" : "需处理")",
                                  systemImage: item.isPresent ? "checkmark.circle" : "exclamationmark.circle")
                                .foregroundStyle(item.isPresent ? Color.primary : Color.orange)
                            MontageLocalizedText(item.detail).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                            if !item.action.isEmpty { MontageLocalizedText(item.action).font(.caption).foregroundStyle(.orange) }
                        }
                    }
                } else {
                    Text("尚未检查。编辑路径后先保存，再重新检查；本页不会测试 API Key。")
                        .font(.caption).foregroundStyle(.secondary)
                }
                Text("API 认证、Resolve 脚本连接和实际检索仍需在对应操作中验证；缺少可选本地视觉模型不应阻止已有 Windows 语义结果的使用。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            ProductionModelSettings()
            Section("云端图检") {
                Toggle("自动发送本工作区的图检静帧给 DeepSeek Flash", isOn: Binding(
                    get: { model.allowsFlashPictureUploads },
                    set: { model.setFlashPictureUploadsAllowed($0) }
                ))
            }
            Section("可选本地视觉（旧版审核路径）") {
                if let vision = model.capabilities?.localVision {
                    LabeledContent("生成模型", value: vision.modelID)
                    LabeledContent("Qwen 缓存", value: vision.cacheReady ? "就绪" : "缺失")
                    LabeledContent("内部盲审", value: vision.reviewerModelID)
                    LabeledContent("Gemma 缓存", value: vision.reviewerCacheReady ? "就绪" : "缺失")
                    LabeledContent("MLX-VLM", value: vision.mlxVLMVersion ?? "不可用")
                    if let error = vision.error {
                        Text(error).font(.caption).foregroundStyle(.orange)
                    }
                } else {
                    Text("刷新后显示本地模型与缓存状态。")
                        .font(.caption).foregroundStyle(.secondary)
                }
                Text("模型与 revision 由产品固定；这里仅显示状态，不提供未验收模型选择器。")
                    .font(.caption).foregroundStyle(.secondary)
                if model.referenceVisionJob.isRunning {
                    Button("取消当前本地视觉任务", role: .cancel) {
                        model.cancelReferenceVisionJob()
                    }
                } else if model.candidateReviewJob.isLocalModelRunning {
                    Button("取消当前候选视觉任务", role: .cancel) {
                        model.cancelCandidateReviewJob()
                    }
                }
            }
        }
        .formStyle(.grouped)
        .padding(24)
        .navigationTitle("设置")
        .sheet(isPresented: $installationPresented) { MontageInstallationView() }
        .sheet(isPresented: $migrationPresented) { MontageInstallationView(migrating: true) }
        .sheet(isPresented: $engineConfigurationPresented) { OpenMontageConfigurationView() }
        .sheet(isPresented: $runtimeSetupPresented) { MontageRuntimeSetupView() }
        .sheet(isPresented: $retrievalImportPresented) { RetrievalImportView() }
        .onChange(of: model.configuration) { _, configuration in
            workspace = configuration.workspaceRoot
            python = configuration.pythonExecutable
            runRoot = configuration.runRoot
            claude = configuration.claudeExecutable
        }
        .fileImporter(isPresented: $pathPickerPresented,
                      allowedContentTypes: pendingPath.isDirectory ? [.folder] : [.item],
                      allowsMultipleSelection: false) { result in
            switch pendingPath {
            case .workspace: workspace = pendingPath.applying(result, to: workspace)
            case .python: python = pendingPath.applying(result, to: python)
            case .claude: claude = pendingPath.applying(result, to: claude)
            case .runRoot: runRoot = pendingPath.applying(result, to: runRoot)
            }
        }
        .onAppear {
            workspace = model.configuration.workspaceRoot
            python = model.configuration.pythonExecutable
            runRoot = model.configuration.runRoot
            claude = model.configuration.claudeExecutable
        }
    }

    @ViewBuilder private func pathRow(_ label: String, value: Binding<String>, field: SettingsPathField) -> some View {
        HStack {
            TextField(label, text: value).textFieldStyle(.roundedBorder)
            Button("选择") { pendingPath = field; pathPickerPresented = true }
                .accessibilityLabel("选择\(label)")
        }
    }
}

fileprivate func shortSHA(_ value: String) -> String {
    value.count >= 12 ? String(value.prefix(12)) : "—"
}

fileprivate func formatSeconds(_ value: Double) -> String {
    if value >= 100 { return String(format: "%.0f", value) }
    return String(format: "%.1f", value)
}

private func chooseJSON() -> String {
    let panel = NSOpenPanel()
    panel.allowedContentTypes = [.json]
    panel.allowsMultipleSelection = false
    panel.canChooseDirectories = false
    panel.canChooseFiles = true
    return panel.runModal() == .OK ? (panel.url?.path ?? "") : ""
}

private func chooseReferenceVideo() -> String {
    let panel = NSOpenPanel()
    panel.allowedContentTypes = [.movie, .audiovisualContent]
    panel.allowsMultipleSelection = false
    panel.canChooseDirectories = false
    panel.canChooseFiles = true
    return panel.runModal() == .OK ? (panel.url?.path ?? "") : ""
}
