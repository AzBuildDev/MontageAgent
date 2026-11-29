import SwiftUI
import UniformTypeIdentifiers

struct OneSentenceProductionSheet: View {
    @EnvironmentObject private var app: AppModel
    @EnvironmentObject private var chat: ClaudeChatModel
    @Environment(\.dismiss) private var dismiss
    @State private var draft: OneSentenceProductionDraft
    @State private var advanced = false
    @State private var sourcePicker = false
    @State private var referencePicker = false
    @State private var sourceKind = "local"
    @State private var bindingSource = false
    @State private var setupPresented = false
    @State private var sourceHandoff = OneSentenceSourceHandoff()
    @State private var sourceTask: Task<Void, Never>?
    @State private var error: String?

    init(draft: OneSentenceProductionDraft) { _draft = State(initialValue: draft) }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("确认后开始制作")
                .font(.system(size: 32, weight: .semibold))
                .accessibilityAddTraits(.isHeader)
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    Text(draft.request).font(.title3.weight(.semibold)).textSelection(.enabled)
                    LabeledContent("成片", value: deliverySummary)
                    LabeledContent("选片范围") {
                        let path = selectedMediaPath
                        Text(path ?? "未选择")
                            .lineLimit(1).truncationMode(.middle).help(path ?? "")
                            .accessibilityIdentifier("one-sentence-confirmed-media-scope")
                        if draft.source == nil || (draft.needsReference && draft.source?.localBinding != nil) {
                            Menu("选择素材来源") {
                                if !draft.needsReference {
                                    Button("本地已验证素材库…") { sourceKind = "local"; sourcePicker = true }
                                }
                                Button("Windows 素材索引…") { sourceKind = "database"; sourcePicker = true }
                                Button("已有素材清单…") { sourceKind = "inventory"; sourcePicker = true }
                            }
                            .disabled(bindingSource)
                            .accessibilityIdentifier("one-sentence-source-menu")
                        }
                    }
                    if let mode = draft.musicMode {
                        LabeledContent("配乐", value: mode.title)
                    }
                    if bindingSource { ProgressView("正在核对已验证素材库…").controlSize(.small) }
                    if draft.source == nil && !draft.needsReference {
                        if let notice = draft.discoveryNotice { Text(notice).font(.caption).foregroundStyle(.secondary) }
                        HStack {
                            Button("设置素材库…") {
                                guard sourceHandoff.begin(draft: draft, context: sourceContext) != nil else {
                                    error = Self.reconfirmationNotice; return
                                }
                                setupPresented = true
                            }
                            Button("重新检查素材库") { discoverSource() }
                        }.disabled(bindingSource)
                    }
                    if draft.durationNeedsAnswer {
                        durationInput
                        Button("使用这个总时长") { draft.durationNeedsAnswer = false }
                    }
                    if draft.requestsOtherAspect {
                        Toggle("这次改用已支持的横屏 16:9", isOn: $draft.useSupportedLandscape)
                    }
                    if draft.needsReference {
                        LabeledContent("参考片") {
                            Text(draft.referenceVideoPath.isEmpty ? "未选择" : URL(fileURLWithPath: draft.referenceVideoPath).lastPathComponent)
                                .lineLimit(1)
                            Button(draft.referenceVideoPath.isEmpty ? "选择参考片…" : "更换参考片…") { referencePicker = true }
                        }
                    }
                    DisclosureGroup("时长、模型和导出选项", isExpanded: $advanced) {
                        advancedSettings.padding(.top, 8)
                    }
                    ForEach(draft.issues, id: \.self) { Text($0).font(.callout).foregroundStyle(.orange) }
                    if let error { Text(error).font(.callout).foregroundStyle(.red) }
                }
                .font(.system(size: 15))
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            VStack(alignment: .leading, spacing: 4) {
                Label(modelDisclosure, systemImage: "network")
                if draft.musicMode == .online {
                    Label("找音乐时会使用曲风和所需时长。", systemImage: "music.note")
                }
            }
            .font(.callout).foregroundStyle(.secondary)
            HStack {
                Button("返回修改", role: .cancel) { dismiss() }.montageActionGlass()
                Spacer()
                Button("确认并开始") {
                    if app.startOneSentenceProduction(draft, chat: chat) { dismiss() }
                    else { error = app.oneSentenceNotice }
                }
                .montageActionGlass(prominent: true)
                .controlSize(.large)
                .disabled(!draft.issues.isEmpty || !sourceContext.matches(draft) || bindingSource || app.isBusy || chat.isRunning)
                .accessibilityIdentifier("one-sentence-start")
            }
        }
        .padding(24).frame(width: 640, height: 470)
        .interactiveDismissDisabled(bindingSource)
        .fileImporter(isPresented: $sourcePicker, allowedContentTypes: sourceKind == "local" ? [.folder] :
            (sourceKind == "database" ? MontageContextEditorView.databaseSourceContentTypes : [.json])) { result in
            guard case .success(let url) = result else { return }
            guard sourceContext.matches(draft) else { error = Self.reconfirmationNotice; return }
            if sourceKind == "local" {
                discoverSource(mediaRoot: url.path)
            } else {
                cancelSourceDiscovery()
                draft.source = MontageContextEditorView.selectedSource(url: url, kind: sourceKind)
            }
        }
        .fileImporter(isPresented: $referencePicker, allowedContentTypes: [.movie]) { result in
            if case .success(let url) = result { draft.referenceVideoPath = url.path }
        }
        .sheet(isPresented: $setupPresented, onDismiss: {
            guard draft.source == nil else { cancelSourceDiscovery(); return }
            discoverSource(resumingSetup: true)
        }) { OneSentenceOnboardingView() }
        .onChange(of: sourceContext) { _, _ in
            cancelSourceDiscovery()
            if !sourceContext.matches(draft) { error = Self.reconfirmationNotice }
        }
        .onReceive(app.$configuration.dropFirst()) { configuration in
            // Do not let an away-and-back change resurrect an old result between renders.
            guard configuration != draft.configuration else { return }
            cancelSourceDiscovery()
            error = Self.reconfirmationNotice
        }
        .onChange(of: draft.source) { _, _ in cancelSourceDiscovery() }
        .onDisappear { cancelSourceDiscovery() }
    }

    private var selectedMediaPath: String? {
        guard let source = draft.source else { return nil }
        if let match = app.guidedFootageMatch, match.source(workspace: draft.configuration.workspaceRoot) == source {
            return match.mediaRoot
        }
        return source.localBinding?.mediaRoot ?? source.path
    }

    private var deliverySummary: String {
        let size = "\(draft.durationSeconds.formatted()) 秒 · 横屏"
        if OneSentenceDelivery.infer(from: draft.request) == .dolbyVision {
            return size + (draft.exportFormat == .hevc ? " · 杜比视界母版和便携版" : " · 杜比视界母版")
        }
        return size + " · " + draft.exportFormat.title
    }

    private var advancedSettings: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !draft.durationNeedsAnswer { durationInput }
            Picker("时间线帧率", selection: $draft.frameRate) {
                ForEach(ProductionFrameRate.allCases) { rate in Text(rate.title).tag(rate) }
            }
            Picker("导出格式", selection: $draft.exportFormat) {
                ForEach(ProductionExportFormat.options(for: .infer(from: draft.request))) { format in
                    Text(format.title).tag(format)
                }
            }
            Picker("选片模型", selection: $draft.selectedModelID) {
                Text("DeepSeek Flash").tag("")
                ForEach(app.productionModels) { profile in
                    Text("\(profile.name) · \(profile.binding.model)").tag(profile.id)
                }
            }
            .accessibilityIdentifier("one-sentence-planner-model")
            Picker("画面检查模型", selection: $draft.selectedPictureModelID) {
                Text("DeepSeek Flash").tag("")
                ForEach(app.productionModels.filter(\.supportsPictureReview)) { profile in
                    Text("\(profile.name) · \(profile.binding.model)").tag(profile.id)
                }
            }
            .accessibilityIdentifier("one-sentence-picture-model")
            Toggle("开始制作时自动连接 Resolve", isOn: $draft.automaticallyConnect)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var modelDisclosure: String {
        let planner = app.productionModels.first(where: { $0.id == draft.selectedModelID })?.binding ?? .builtIn
        let picture = app.productionModels.first(where: { $0.id == draft.selectedPictureModelID })?.binding ?? .builtIn
        if planner.host == picture.host { return "选片文本和图检静帧会发送到 \(planner.host)。" }
        return "选片文本发往 \(planner.host)，图检静帧发往 \(picture.host)。"
    }

    private static let reconfirmationNotice = "制作设置或已有任务已变化，请返回修改后重新确认；需求已保留，尚未发送制作请求。"

    private var sourceContext: OneSentenceSourceHandoff.Context {
        .init(draftID: app.oneSentenceDraft?.id, configuration: app.configuration,
              baseline: MontageProductionDraft(state: app.orchestrationStore.state),
              existingJobIDs: Set(app.openMontageJobs.map(\.id)),
              selectedJobID: app.currentOpenMontageJob?.id, jobsReady: app.openMontageJobsReadback == .ready)
    }

    private func cancelSourceDiscovery() {
        sourceTask?.cancel(); sourceTask = nil
        sourceHandoff.cancel(); bindingSource = false
    }

    private func discoverSource(mediaRoot: String? = nil, resumingSetup: Bool = false) {
        guard !bindingSource else { return }
        let attempt = resumingSetup ? sourceHandoff.pending : sourceHandoff.begin(draft: draft, context: sourceContext)
        guard let attempt, sourceHandoff.accepts(attempt, draft: draft, context: sourceContext, cancelled: false) else {
            cancelSourceDiscovery(); error = Self.reconfirmationNotice; return
        }
        bindingSource = true
        sourceTask = Task { @MainActor in
            defer {
                if sourceHandoff.finish(attempt) { bindingSource = false; sourceTask = nil }
            }
            do {
                let source = try await app.discoverOneSentenceSource(mediaRoot: mediaRoot)
                guard sourceHandoff.accepts(attempt, draft: draft, context: sourceContext,
                                            cancelled: Task.isCancelled) else { return }
                sourceHandoff.finish(attempt)
                bindingSource = false; sourceTask = nil
                draft.source = source; draft.discoveryNotice = nil; error = nil
            } catch {
                guard sourceHandoff.accepts(attempt, draft: draft, context: sourceContext,
                                            cancelled: Task.isCancelled) else { return }
                self.error = "未能核对已验证素材库：\(error.localizedDescription)"
            }
        }
    }

    private var durationInput: some View {
        HStack {
            Text("成片总时长（秒）")
            TextField("秒", value: $draft.durationSeconds, format: .number).frame(width: 100)
        }
    }
}

/// First-run actions share the existing setup/import implementations and their
/// real approval dialogs. Opening this sheet only checks local dependencies.
struct OneSentenceOnboardingView: View {
    @EnvironmentObject private var app: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var runtimePresented = false
    @State private var configurationPresented = false
    @State private var libraryPresented = false
    @State private var installationPresented = false
    @State private var advanced = false

    private func simpleMissingTitle(_ item: EnvironmentCheckItem) -> String {
        switch item.id {
        case "workspace", "run_root": return "制作记录的保存位置需要设置"
        case "python", "bridge", "python_mcp", "python_jsonschema", "python_numpy": return "本机剪辑工具需要准备（\(item.title)）"
        case "claude": return "对话助手的启动工具尚未找到"
        case "engine_config", "engine": return "剪辑工具的位置需要设置"
        case "media": return "素材位置需要设置"
        case "model_lock": return "素材识别所需的配置尚未找到"
        case "retrieval": return "素材检索的记录尚未找到；请核对所用素材来源"
        case "ffmpeg", "ffprobe": return "视频检查与导出工具尚未找到（\(item.title)）"
        case "resolve": return "尚未找到已安装的 DaVinci Resolve"
        default: return item.title
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("开始使用 Montage Agent").font(.title2.bold())
            Text("回到输入框，说出想剪的内容、感觉和大概时长。已有设置会继续使用。")
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if app.isCheckingEnvironment {
                        ProgressView("正在检查已有设置…")
                    } else if let report = app.environmentReport, !report.items.isEmpty {
                        let missing = report.items.filter { !$0.isPresent }
                        if missing.isEmpty {
                            Text("本机所需工具已找到，可以返回输入制作需求。实际连接会在制作时核验。")
                        } else {
                            Text("开始前还需补齐以下设置：").font(.headline)
                            ForEach(missing) { item in
                                Text("• " + simpleMissingTitle(item)).foregroundStyle(.orange)
                            }
                            Button("处理缺少的设置…") { configurationPresented = true }
                        }
                    } else {
                        Text("本机设置尚未检查。可以先检查，也可以返回填写需求；缺少的信息会在制作前提示。")
                    }
                    if app.orchestrationStore.state.materialSource == nil {
                        Text("还没有选择素材。请先准备已有审查记录的素材库，制作前会核对可用素材。")
                        Button("准备素材…") { libraryPresented = true }
                    } else {
                        Text("已选素材会继续使用，制作时会核对文件和已有审查记录。")
                    }
                    Button("重新检查设置") { Task { await app.checkEnvironment() } }
                        .disabled(app.isCheckingEnvironment)
                    DisclosureGroup("高级设置与检查详情", isExpanded: $advanced) {
                        VStack(alignment: .leading, spacing: 10) {
                            Button("准备运行环境…") { runtimePresented = true }
                            Button("引擎和素材配置…") { configurationPresented = true }
                            Button("导入已有验证索引…") { libraryPresented = true }
                            Button("安装到新工作区…") { installationPresented = true }
                            if let report = app.environmentReport {
                                ForEach(report.items.filter { !$0.isPresent }) { item in
                                    VStack(alignment: .leading, spacing: 3) {
                                        Text(item.title)
                                        Text(item.detail).textSelection(.enabled)
                                        Text(item.action)
                                    }
                                }
                            }
                            Text("沿用现有服务和模型配置。API 认证或 macOS 权限由实际连接步骤提示；本地检查不会代替授权。")
                            Text(EnvironmentCheckReport.limits)
                        }.font(.caption).frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }
            HStack { Spacer(); Button("完成设置") { dismiss() }.buttonStyle(.borderedProminent) }
        }
        .padding(24).frame(width: 640, height: 530)
        .task { if app.environmentReport == nil { await app.checkEnvironment() } }
        .sheet(isPresented: $runtimePresented) { MontageRuntimeSetupView() }
        .sheet(isPresented: $configurationPresented) { OpenMontageConfigurationView() }
        .sheet(isPresented: $libraryPresented) { LocalSemanticImportView() }
        .sheet(isPresented: $installationPresented) { MontageInstallationView() }
    }
}
