import Foundation
import SwiftUI
import Combine

typealias LocalVisionJobStart = (
    LocalVisionJobClientConfiguration,
    LocalVisionJobPlan
) throws -> LocalVisionJobHandle

private enum ResolvePictureReviewWorkflow: String {
    case phase17Candidate = "phase17-candidate"
    case phase18AFinal = "phase18a-final"
}

private struct CaptureContinuationResult: Decodable {
    let status: String
    let jobID: String
    let sourceJobID: String
    let planPath: String
    let planSHA256: String
    let nativeOperations: Int
    let oldCaptureRetryAllowed: Bool
    let pictureApproved: Bool
    let finalFilm: Bool
    enum CodingKeys: String, CodingKey {
        case status, jobID = "job_id", sourceJobID = "source_job_id", planPath = "plan_path"
        case planSHA256 = "plan_sha256", nativeOperations = "native_operations"
        case oldCaptureRetryAllowed = "old_capture_retry_allowed", pictureApproved = "picture_approved", finalFilm = "final_film"
    }
}

@MainActor
final class AppModel: ObservableObject {
    @Published var configuration: AppConfiguration {
        didSet {
            if oldValue != configuration {
                cancelOneSentenceProduction()
                oneSentenceDraft = nil
                environmentCheckGeneration += 1
                openMontageReadbackGeneration += 1
                openMontageJobsReadback = .notLoaded
                nativeWritePending = nil
                openMontageResolveNotice = nil
                openMontagePictureAINotice = nil
                openMontagePictureReviewNotice = nil
                automaticMusicOffer = nil
                guidedFootageMatch = nil
            }
        }
    }
    @Published var runs: [RunRecord] = []
    @Published var selectedRunID: String?
    @Published var selectedRun: RunSummary?
    @Published var capabilities: Capabilities?
    @Published private(set) var environmentReport: EnvironmentCheckReport?
    @Published private(set) var isCheckingEnvironment = false
    private var environmentCheckGeneration = 0
    @Published private(set) var openMontageJobs: [OpenMontageJob] = [] {
        didSet {
            openMontageWorkbenchSelection.reconcile(openMontageJobs)
            openMontageJobsReadback = .ready
        }
    }
    @Published private(set) var selectedOpenMontageContext: MontageSelectedOpenMontageContext?
    @Published private(set) var openMontageJobsReadback: OpenMontageJobsReadback = .notLoaded {
        didSet { refreshSelectedOpenMontageContext(); scheduleOneSentenceRecovery() }
    }
    private func refreshSelectedOpenMontageContext() {
        // Loading is not a new canonical identity. Admission and approval pause separately.
        if openMontageJobsReadback == .loading,
           currentOpenMontageJob?.id == selectedOpenMontageContext?.jobID { return }
        guard openMontageJobsReadback == .ready, let job = currentOpenMontageJob else {
            selectedOpenMontageContext = nil
            return
        }
        selectedOpenMontageContext = try? MontageSelectedOpenMontageContext(
            job: job, workspaceRoot: configuration.workspaceRoot
        )
    }
    @Published private(set) var openMontageResolveNotice: OpenMontageResolveNotice?
    @Published private(set) var nativeWritePending: Bool?
    @Published private(set) var openMontagePictureAINotice: OpenMontageResolveNotice?
    @Published private(set) var openMontagePictureReviewNotice: OpenMontageResolveNotice?
    @Published private(set) var automaticMusicOffer: OpenMontageAutomaticMusicOffer?
    private var openMontageReadbackGeneration = 0
    private var openMontageSelectionGeneration: UInt64 = 0
    private struct ColorConnectionHandoff {
        let parentID: String
        let parentPlanPath: String
        let parentSHA: String
        let childID: String
        let childPlanPath: String
        let childSHA: String
        let executionPath: String
        let configuration: AppConfiguration
        let selectionGeneration: UInt64
        var attempted = false
    }
    private var colorConnectionHandoff: ColorConnectionHandoff?
    /// Page navigation preserves the displayed task, not execution approvals.
    /// Canonical readback is the only source of jobs; this selection is memory-only.
    @Published var openMontageWorkbenchSelection = OpenMontageWorkbenchSelection() {
        didSet {
            refreshSelectedOpenMontageContext()
            if oldValue.pinnedJobID != openMontageWorkbenchSelection.pinnedJobID {
                openMontageSelectionGeneration &+= 1
                automaticMusicOffer = nil
                if oneSentenceSession?.awaitingPreplanAnswer == true {
                    cancelOneSentenceProduction()
                    oneSentenceNotice = "制作范围或所选任务已变化，自动衔接已停止；没有发送下一步。"
                }
                colorConnectionHandoff?.attempted = true
                openMontageResolveNotice = nil
                openMontagePictureAINotice = nil
                openMontagePictureReviewNotice = nil
            }
        }
    }
    var displayedOpenMontageJob: OpenMontageJob? {
        openMontageWorkbenchSelection.current(in: openMontageJobs)
    }
    var currentOpenMontageJob: OpenMontageJob? {
        guard let job = displayedOpenMontageJob, !job.isHistoryMetadataOnly else { return nil }
        return job
    }
    @Published var message: String?
    @Published var isBusy = false { didSet { if !isBusy { scheduleOneSentenceRecovery() } } }
    @Published private(set) var productionModels = ProductionModelRegistry.profiles

    func addProductionModel(_ profile: ProductionModelProfile, key: String) throws {
        try ProductionModelRegistry.save(profile, key: key)
        productionModels = ProductionModelRegistry.profiles
    }

    var runningProductionModel: ProductionModelBinding? {
        guard isRunningOneSentence, let session = oneSentenceSession else { return nil }
        return session.productionModel ?? .builtIn
    }

    var runningPictureModel: ProductionModelBinding? {
        guard isRunningOneSentence else { return nil }
        return oneSentenceSession?.pictureModel
    }

    @Published var oneSentenceDraft: OneSentenceProductionDraft?
    @Published private(set) var oneSentenceNotice: String?
    @Published private(set) var isPreparingOneSentence = false
    @Published private(set) var isRunningOneSentence = false
    private var oneSentenceSession: OneSentenceProductionSession?
    var oneSentenceAwaitingReply: Bool { oneSentenceSession?.waitingForInput == true }

    var currentOneSentenceProject: OpenMontageJob? {
        guard openMontageJobsReadback == .ready else { return nil }
        return oneSentenceProgressProject
    }

    var oneSentenceProgressProject: OpenMontageJob? {
        guard let session = oneSentenceSession,
              let job = currentOpenMontageJob, session.configuration == configuration,
              session.jobID == job.id, session.planPath == job.planPath,
              session.planSHA == job.planSHA256 else { return nil }
        return job
    }

    var oneSentenceWorkbenchHandoff: OneSentenceWorkbenchHandoff? {
        guard !isBusy, !isRunningOneSentence, !isPreparingOneSentence, !oneSentenceAwaitingReply,
              let job = currentOneSentenceProject else { return nil }
        return OneSentenceWorkbenchHandoff(job: job, readback: openMontageJobsReadback,
                                           nativePending: nativeWritePending, allowsUploads: allowsPictureUploads(for: job))
    }

    private var oneSentenceTask: Task<Void, Never>?
    private weak var oneSentenceChat: ClaudeChatModel?
    private var oneSentenceRecoveryScheduled = false
    private var oneSentenceIntakeGeneration: UInt64 = 0
    @Published private(set) var isPreparingRuntime = false
    @Published private(set) var isMigratingWorkspace = false
    @Published var phase18aLiveHandoff: Phase18ALiveHandoff?
    @Published var phase18aBootstrapDirective: Phase18ABootstrapDirective?
    @Published var phase17ReviewWorkbench: Phase17ReviewWorkbench?
    @Published var phase17ReviewPreviewPath: String?
    @Published var candidateReviewPlan: CandidateReviewPlan?
    @Published var candidateReviewDirective: CandidateReviewDirective?
    @Published private(set) var candidateReviewJob = CandidateReviewJobState()
    @Published var phase18B1Preview: Phase18B1Workbench?
    @Published var phase18B1PreviewPath: String?
    @Published var phase18B2Preview: Phase18B2Workbench?
    @Published var phase18B2PreviewPath: String?
    @Published var deliveryPreview: DeliveryWorkbench?
    @Published var deliveryPreviewPath: String?
    @Published var phase18BExecutionDirective: Phase18BExecutionDirective?
    @Published private(set) var phase18BWorkflow = Phase18BWorkflowState()
    @Published private(set) var phase18BDeliveryProfile: JSONValue?
    @Published var discoverDirections: [DiscoverDirection] = []
    @Published var discoverInventorySHA: String?
    @Published var discoverInventorySource: String?
    @Published var referenceAnalysis: ReferenceAnalysisResult?
    @Published private(set) var referenceVisionJob = ReferenceVisionJobState()
    /// canonical 审片 readback：仅 exact commit 工具经 Bridge internal
    /// inspect_reference_frame_review 全链路验证后发布。任何失败/上下文切换
    /// 一律 fail closed 置 nil；绝不由 Chat 投影直接写入。
    @Published private(set) var referenceReviewReadback: ReferenceReviewReadback?
    /// App 表单/Bridge 运行状态与 Chat 共用的唯一 orchestration store。
    /// 所有可信 RunSummary commit 只经 Store 的 run 投影 API 写入 run 状态；
    /// AppModel 的 selectedRunID/selectedRun 与 Store 的 runProjection 必须一致。
    let orchestrationStore: MontageOrchestrationStore
    private let defaults: UserDefaults
    private let draftStore: MontageProductionDraftStore?
    private var draftSubscription: AnyCancellable?
    private var oneSentenceIntakeSubscription: AnyCancellable?
    private var activeDiscoverRequestToken: String?
    private var activeReferenceAnalysisToken: String?
    private var activeReferenceVisionToken: String?
    private var activeReferenceVisionHandle: LocalVisionJobHandle?
    private var activeReferenceVisionTask: Task<Void, Never>?
    private var activeCandidateReviewToken: String?
    private var activeCandidateReviewHandle: LocalVisionJobHandle?
    private var activeCandidateReviewTask: Task<Void, Never>?
    private var activePhase18BToken: String?
    private var activePhase18BHandle: LocalVisionJobHandle?
    private var activePhase18BTask: Task<Void, Never>?
    private var activePictureReviewWorkflow: ResolvePictureReviewWorkflow?
    private var candidateReviewPreflight: CandidateReviewOrderedExecution?
    private var candidateReviewDuplicate: CandidateReviewOrderedExecution?
    private var candidateReviewAssembly: CandidateReviewOrderedExecution?
    private var candidateGeometryResultPath: String?
    private var phase18AAssemblyExecution: Phase18AAssemblyExecution?
    private var phase18ACaptureExecution: CandidateReviewOrderedExecution?
    private var phase18AGeometryResultPath: String?
    private var pendingRecoveredReferenceReviewProjection: ReferenceReviewProjection?
    private let localVisionJobStartOverride: LocalVisionJobStart?
    /// 审片 readback 请求代：绑定请求时的 workspace/runRoot/mode/参考视频路径
    /// 与 untrusted 投影 14 字段；切换/新请求取代后旧响应不得落地。
    private var activeReferenceReviewToken: String?
    /// inspect 请求代：选中切换后到达的旧 inspect 响应不得投影到新选中 run。
    private var activeInspectRequestRunID: String?
    /// Direct Resolve preflight readbacks are memory-only until the duplicate
    /// sequence closes and canonical Bridge atomically attaches Phase18A.
    private var phase18aBootstrapPreflight: Phase18ABootstrapExecutionResult?
    /// isBusy 期间到达的 Agent readback 按 FIFO 排队，当前桥接操作完成后再执行，
    /// 保证每个成功回调最终完成其 canonical readback（不 silent-drop）。
    private var pendingAgentToolFinishes: [() async -> Void] = []
    /// drain 进行中标志：drain 内每个 work 的嵌套 perform 看到该标志后不再
    /// 递归 drain，避免大量排队回调造成 async 调用栈线性增长/崩溃；由最外层
    /// perform 结束触发的一次 drain 用 while 迭代处理整个队列。
    private var isDrainingAgentReadbacks = false

    /// App 配置的 workspace 是 production wiring invariant：无论默认创建还是
    /// 注入共享 store，都必须把 AppConfiguration.workspaceRoot 同步进 store；
    /// Store 保证实际 workspace 变化即清 stale run 投影。
    init(
        store: MontageOrchestrationStore? = nil,
        localVisionJobStart: LocalVisionJobStart? = nil,
        defaults: UserDefaults = .standard,
        draftStore: MontageProductionDraftStore? = nil,
        bundleURL: URL = Bundle.main.bundleURL
    ) {
        self.defaults = defaults
        self.draftStore = draftStore
        let workspace = defaults.string(forKey: "montage.workspaceRoot")
            ?? MontageWorkspaceDiscovery.workspace(bundle: bundleURL)
            ?? ClaudeSessionConfiguration.defaultWorkspace()
        let python = Self.defaultPython(workspace: workspace)
        let configuredPython = defaults.string(forKey: "montage.pythonExecutable") ?? python
        let claude = defaults.string(forKey: "montage.claudeExecutable")
            ?? ClaudeSessionConfiguration.defaultExecutable()
        let runRoot = defaults.string(forKey: "montage.runRoot") ?? "\(workspace)/.montage-agent-runs"
        configuration = AppConfiguration(
            workspaceRoot: workspace,
            pythonExecutable: configuredPython,
            runRoot: runRoot,
            claudeExecutable: claude
        )
        let draft = store == nil ? draftStore?.load(workspaceRoot: workspace) : nil
        let resolvedStore = store ?? MontageOrchestrationStore(
            state: draft?.restoredState(workspaceRoot: workspace) ?? .default
        )
        resolvedStore.updateWorkspaceRoot(workspace)
        orchestrationStore = resolvedStore
        localVisionJobStartOverride = localVisionJobStart
        restoreReferenceVisionRecovery(preserveDraftInputs: draft != nil)
        oneSentenceIntakeSubscription = resolvedStore.$state
            .map(MontageProductionDraft.init(state:))
            .removeDuplicates()
            .dropFirst()
            .sink { [weak self] value in
                guard let self else { return }
                self.oneSentenceIntakeGeneration &+= 1
                if let session = self.oneSentenceSession, session.intake != value {
                    self.cancelOneSentenceProduction()
                    self.oneSentenceNotice = "制作范围或所选任务已变化，自动衔接已停止；没有发送下一步。"
                }
                if let draft = self.oneSentenceDraft, draft.baseline != value {
                    self.oneSentenceDraft = nil
                }
            }
        if let draftStore {
            draftSubscription = resolvedStore.$state
                .map(MontageProductionDraft.init(state:))
                .removeDuplicates()
                .sink { draftStore.save($0) }
        }
    }

    func updateConfiguration(
        workspaceRoot: String,
        pythonExecutable: String,
        runRoot: String,
        claudeExecutable: String? = nil
    ) {
        guard !isPreparingRuntime, !isMigratingWorkspace else { message = "本地环境或迁移操作尚未结束，不能切换设置"; return }
        let previousRunRoot = configuration.runRoot
        let previousConfiguration = configuration
        let workspaceChanged = workspaceRoot != configuration.workspaceRoot
        let runRootChanged = runRoot != configuration.runRoot
        let resolvedClaude = claudeExecutable ?? configuration.claudeExecutable
        configuration = AppConfiguration(
            workspaceRoot: workspaceRoot,
            pythonExecutable: pythonExecutable,
            runRoot: runRoot,
            claudeExecutable: resolvedClaude
        )
        defaults.set(workspaceRoot, forKey: "montage.workspaceRoot")
        defaults.set(pythonExecutable, forKey: "montage.pythonExecutable")
        defaults.set(runRoot, forKey: "montage.runRoot")
        defaults.set(resolvedClaude, forKey: "montage.claudeExecutable")
        if previousConfiguration != configuration { environmentReport = nil }
        guard workspaceChanged || runRootChanged else { return }
        ReferenceVisionRecoveryStore.clear(runRoot: previousRunRoot)
        invalidateReferenceVisionJob()
        // workspace 或 run root 任一变化都会让旧 run/artifact 绑定失效。
        // Store 只持有 workspace，因此同 workspace 的 run-root 切换需显式清 run。
        if workspaceChanged {
            openMontageWorkbenchSelection.reset()
            openMontageJobs = []
            openMontageJobsReadback = .notLoaded
            if let draftStore {
                orchestrationStore.restoreDraft(draftStore.load(workspaceRoot: workspaceRoot), workspaceRoot: workspaceRoot)
            } else {
                orchestrationStore.updateWorkspaceRoot(workspaceRoot)
            }
        } else {
            orchestrationStore.clearRun()
        }
        runs = []
        selectedRunID = nil
        selectedRun = nil
        phase18aLiveHandoff = nil
        clearPhase18ABootstrap()
        activeInspectRequestRunID = nil
        clearPhase17Preview()
        clearCandidateReviewWorkflow()
        clearPhase18BWorkflow()
        clearPhase21EPreviews()
        clearReferenceAnalysis()
    }

    var bridgePath: String {
        MontageWorkspaceDiscovery.bridge(workspace: configuration.workspaceRoot,
                                         resources: Bundle.main.resourceURL)
    }

    /// Explicit, read-only setup check. It never refreshes runs, authenticates a
    /// provider, creates a directory or projects an execution approval.
    func internalResolveConnection(_ action: InternalResolveConnectionAction,
                                   job: OpenMontageJob?) async -> InternalResolveConnection? {
        guard !isBusy, !referenceVisionJob.isRunning, !candidateReviewJob.isRunning,
              !phase18BWorkflow.isRunning else { return nil }
        let snapshot = configuration
        let generation = environmentCheckGeneration
        var result: InternalResolveConnection?
        await perform {
            var params: [String: JSONValue] = ["workspace_root": .string(snapshot.workspaceRoot)]
            if action.needsJob {
                guard let job, self.currentOpenMontageJob?.id == job.id else {
                    throw BridgeClientError.invalidResponse
                }
                params["plan_path"] = .string(job.planPath)
                params["plan_sha256"] = .string(job.planSHA256)
            }
            let value = try await BridgeClient(configuration: snapshot, bridgePath: self.bridgePath)
                .request(action.rawValue, params: params, as: InternalResolveConnection.self,
                         timeout: action == .verify ? 660 : 45)
            guard self.configuration == snapshot, self.environmentCheckGeneration == generation,
                  value.matches(snapshot) else { return }
            if action.needsJob {
                guard self.currentOpenMontageJob?.id == job?.id,
                      self.currentOpenMontageJob?.planSHA256 == job?.planSHA256 else { return }
            }
            result = value
        }
        return result
    }

    func resolveConnection(launch: Bool, job: OpenMontageJob?) async -> ResolveConnection? {
        guard !isBusy, !referenceVisionJob.isRunning, !candidateReviewJob.isRunning,
              !phase18BWorkflow.isRunning else { return nil }
        if let job {
            guard currentOpenMontageJob?.id == job.id,
                  currentOpenMontageJob?.planSHA256 == job.planSHA256,
                  currentOpenMontageJob?.planPath == job.planPath,
                  currentOpenMontageJob?.resolveBackend == job.resolveBackend,
                  job.resolveBackend == ResolveConnection.officialBackend else { return nil }
        }
        let snapshot = configuration
        let generation = environmentCheckGeneration
        let selectionGeneration = openMontageSelectionGeneration
        var result: ResolveConnection?
        await perform {
            var params: [String: JSONValue] = ["workspace_root": .string(snapshot.workspaceRoot)]
            if let job {
                params["plan_path"] = .string(job.planPath)
                params["plan_sha256"] = .string(job.planSHA256)
            }
            let value = try await BridgeClient(configuration: snapshot, bridgePath: self.bridgePath)
                .request(launch ? "connect_resolve_connection" : "inspect_resolve_connection", params: params,
                         as: ResolveConnection.self, timeout: launch ? 90 : 30)
            guard self.configuration == snapshot, self.environmentCheckGeneration == generation,
                  self.openMontageSelectionGeneration == selectionGeneration,
                  value.matches(snapshot, job: job) else { return }
            if let job {
                guard self.currentOpenMontageJob?.id == job.id,
                      self.currentOpenMontageJob?.planSHA256 == job.planSHA256,
                      self.currentOpenMontageJob?.planPath == job.planPath,
                      self.currentOpenMontageJob?.resolveBackend == job.resolveBackend else { return }
            }
            result = value
        }
        return result
    }

    func startInternalResolveConnection(job: OpenMontageJob?, recoverFailedAssembly: Bool = false) async -> InternalResolveConnection? {
        message = "旧连接已停用。请使用 Resolve 官方连接创建新任务；历史任务和恢复记录保留。"
        return nil
    }

    @Published private(set) var guidedFootageMatch: GuidedFootageMatch?

    func bindLocalProductionSource(mediaRoot: String? = nil, automaticallyMatchWindows: Bool = false) async -> Bool {
        guard !isBusy else { return false }
        let snapshot = configuration
        let generation = environmentCheckGeneration
        let draft = orchestrationStore.state
        var bound = false
        await perform {
            let match: GuidedFootageMatch?
            let source: MontageMaterialSource
            if automaticallyMatchWindows {
                let client = BridgeClient(configuration: snapshot, bridgePath: self.bridgePath)
                let folder: String
                if let mediaRoot { folder = mediaRoot }
                else {
                    let config = try await client.request("read_openmontage_configuration",
                        params: ["workspace_root": .string(snapshot.workspaceRoot)], as: OpenMontageConfigurationSnapshot.self)
                    guard config.workspaceRoot == snapshot.workspaceRoot, !config.revision.isEmpty else {
                        throw OpenMontageConfigurationError.message("常用目录配置需要刷新。")
                    }
                    folder = config.paths.mediaRoot
                }
                let detected = try await client.request("match_production_media_scope",
                    params: ["workspace_root": .string(snapshot.workspaceRoot), "media_root": .string(folder)],
                    as: GuidedFootageMatch.self, timeout: 180)
                guard detected.mediaRoot == MontageWorkspaceDiscovery.canonicalPath(folder),
                      let matchedSource = detected.source(workspace: snapshot.workspaceRoot) else {
                    throw OpenMontageConfigurationError.message("素材目录或匹配的索引已变化。请重新选择。")
                }
                match = detected
                source = matchedSource
            } else {
                match = nil
                source = try await self.discoverOneSentenceSource(mediaRoot: mediaRoot)
            }
            guard self.configuration == snapshot, self.environmentCheckGeneration == generation,
                  self.orchestrationStore.state == draft, !Task.isCancelled else { return }
            self.guidedFootageMatch = match
            self.orchestrationStore.updateMaterialSource(source)
            bound = true
        }
        return bound
    }

    func checkEnvironment() async {
        guard !isCheckingEnvironment else { return }
        isCheckingEnvironment = true
        defer { isCheckingEnvironment = false }
        let snapshot = configuration
        let generation = environmentCheckGeneration
        let path = bridgePath
        var report = EnvironmentCheckReport.local(configuration: snapshot, bridgePath: path)
        if report.items.filter({ ["workspace", "python", "bridge"].contains($0.id) }).allSatisfy(\.isPresent) {
            do {
                let result = try await BridgeClient(configuration: snapshot, bridgePath: path).request(
                    "inspect_environment", params: ["workspace_root": .string(snapshot.workspaceRoot)],
                    as: EnvironmentCheckReport.self, timeout: 15)
                report.items.append(contentsOf: result.items)
                report.pythonVersion = result.pythonVersion
            } catch {
                report.items.append(EnvironmentCheckItem(id: "bridge_runtime", title: "Python Bridge 运行",
                    status: "missing", detail: error.localizedDescription,
                    action: "检查所选 Python 的依赖和 Bridge 版本；可按 docs/macos-app.md 配置，不要更换 API Key 来解决本地启动错误。"))
            }
        }
        guard configuration == snapshot, environmentCheckGeneration == generation else { return }
        environmentReport = report
    }

    func saveOpenMontageConfiguration(_ request: OpenMontageConfigurationSave) async throws -> OpenMontageConfigurationSnapshot {
        guard configuration == request.configuration, !isBusy, !referenceVisionJob.isRunning,
              !candidateReviewJob.isRunning, !phase18BWorkflow.isRunning else {
            throw OpenMontageConfigurationError.message("工作区已改变或任务正在运行，不能保存配置")
        }
        var receipt: OpenMontageConfigurationSnapshot?
        let succeeded = await perform {
            let value = try await BridgeClient(configuration: request.configuration, bridgePath: self.bridgePath).request(
                "save_openmontage_configuration", params: request.parameters, as: OpenMontageConfigurationSnapshot.self)
            guard self.configuration == request.configuration else {
                throw OpenMontageConfigurationError.message("配置已写入原工作区；当前工作区已改变，请重新读取")
            }
            self.environmentReport = nil
            self.environmentCheckGeneration += 1
            self.openMontageReadbackGeneration += 1
            self.openMontageJobsReadback = .notLoaded
            receipt = value
        }
        guard succeeded, let receipt else {
            throw OpenMontageConfigurationError.message(message ?? "保存没有可确认的回执；请重新读取配置")
        }
        return receipt
    }

    func inspectRetrievalImportSource(configuration: AppConfiguration, source: String) async throws -> RetrievalImportReceipt {
        try await retrievalImportOperation(configuration: configuration,
            command: "inspect_retrieval_import_source",
            params: ["workspace_root": .string(configuration.workspaceRoot), "source_path": .string(source)])
    }

    func activateRetrievalImport(_ request: RetrievalImportRequest) async throws -> RetrievalImportReceipt {
        let value = try await retrievalImportOperation(configuration: request.configuration,
            command: "import_retrieval_source", params: request.parameters)
        environmentReport = nil; environmentCheckGeneration += 1
        return value
    }

    func inspectLocalSemanticImportSource(configuration: AppConfiguration,
                                          source: String) async throws -> LocalSemanticImportReceipt {
        try await localSemanticImportOperation(configuration: configuration,
            command: "inspect_local_semantic_import_source",
            params: ["workspace_root": .string(configuration.workspaceRoot),
                     "source_path": .string(source)])
    }

    func activateLocalSemanticImport(_ request: LocalSemanticImportRequest) async throws -> LocalSemanticImportReceipt {
        let value = try await localSemanticImportOperation(configuration: request.configuration,
            command: "import_local_semantic_source", params: request.parameters)
        environmentReport = nil; environmentCheckGeneration += 1
        return value
    }

    private func retrievalImportOperation(configuration: AppConfiguration, command: String,
                                          params: [String: JSONValue]) async throws -> RetrievalImportReceipt {
        guard self.configuration == configuration, canNavigateOpenMontageResolve else {
            throw RetrievalImportError.message("工作区已改变或任务正在运行；请稍后重新检查")
        }
        let generation = openMontageReadbackGeneration
        var receipt: RetrievalImportReceipt?
        let succeeded = await perform {
            let value = try await BridgeClient(configuration: configuration, bridgePath: self.bridgePath).request(
                command, params: params, as: RetrievalImportReceipt.self, timeout: 600)
            guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else {
                throw RetrievalImportError.message("操作在原工作区结束，但当前配置已改变；请检查原工作区并重新读取，不要重复导入")
            }
            receipt = value
        }
        guard succeeded, let receipt else { throw RetrievalImportError.message(message ?? "没有可确认的索引回执，请重新读取") }
        return receipt
    }

    private func localSemanticImportOperation(configuration: AppConfiguration, command: String,
                                              params: [String: JSONValue]) async throws -> LocalSemanticImportReceipt {
        guard self.configuration == configuration, canNavigateOpenMontageResolve else {
            throw RetrievalImportError.message("工作区已改变或任务正在运行；请稍后重新检查")
        }
        let generation = openMontageReadbackGeneration
        var receipt: LocalSemanticImportReceipt?
        let succeeded = await perform {
            let value = try await BridgeClient(configuration: configuration, bridgePath: self.bridgePath).request(
                command, params: params, as: LocalSemanticImportReceipt.self, timeout: 600)
            guard self.configuration == configuration,
                  self.openMontageReadbackGeneration == generation else {
                throw RetrievalImportError.message("操作在原工作区结束，但当前配置已改变；请检查原工作区并重新读取，不要重复导入")
            }
            receipt = value
        }
        guard succeeded, let receipt else {
            throw RetrievalImportError.message(message ?? "没有可确认的本地索引回执，请重新读取")
        }
        return receipt
    }

    var localVisionJobPath: String {
        let workspaceWorker = URL(fileURLWithPath: configuration.workspaceRoot)
            .appendingPathComponent("scripts/local_vision_job.py").path
        if FileManager.default.fileExists(atPath: workspaceWorker) { return workspaceWorker }
        return Bundle.main.resourceURL?.appendingPathComponent("bridge/scripts/local_vision_job.py").path
            ?? workspaceWorker
    }

    /// Latest verified orchestration context for a new Claude turn.  The base
    /// Store remains the single source of mode/source/run truth; reference
    /// vision is added only from the App-owned mechanical/canonical state and
    /// never from raw model output or Chat text.
    var chatContextSnapshot: MontageContextSnapshot? {
        let state = orchestrationStore.state
        let referenceVision = referenceVisionContext(for: state)
        let candidateReview = candidateReviewContext(for: state)
        return try? MontageContextSnapshot(
            state: state,
            referenceVision: referenceVision,
            candidateReview: candidateReview,
            selectedOpenMontageJob: openMontageJobsReadback == .ready ? selectedOpenMontageContext : nil
        )
    }

    /// Missing editing intake allows discussion only. A failure in a complete
    /// canonical editing context must not silently downgrade to a draft.
    var chatConversationContext: MontageConversationContext? {
        guard orchestrationStore.snapshot == nil else { return nil }
        return try? MontageConversationContext(state: orchestrationStore.state)
    }

    var canStartChat: Bool {
        chatContextSnapshot != nil || chatConversationContext != nil
    }

    /// Discover only the configured, already verified local library. Binding is
    /// a read-only Bridge operation; it does not scan/import media or imply review.
    func discoverOneSentenceSource(mediaRoot: String? = nil) async throws -> MontageMaterialSource {
        let snapshot = configuration
        let client = BridgeClient(configuration: snapshot, bridgePath: bridgePath)
        let root: String
        if let mediaRoot { root = mediaRoot }
        else {
            let setup = try await client.request("read_openmontage_configuration",
                params: ["workspace_root": .string(snapshot.workspaceRoot)], as: OpenMontageConfigurationSnapshot.self)
            guard setup.workspaceRoot == snapshot.workspaceRoot, !setup.revision.isEmpty else {
                throw OpenMontageConfigurationError.message("素材配置不属于当前工作区")
            }
            root = setup.paths.mediaRoot
        }
        guard MontageContextSnapshot.isAbsolutePath(root) else {
            throw OpenMontageConfigurationError.message("请选择已验证素材库对应的本地素材目录。")
        }
        let binding = try await client.request("bind_local_production_source",
            params: ["workspace_root": .string(snapshot.workspaceRoot), "media_root": .string(root)],
            as: MontageLocalSourceBinding.self)
        guard !Task.isCancelled, configuration == snapshot, binding.isValid(workspaceRoot: snapshot.workspaceRoot),
              binding.mediaRoot == MontageWorkspaceDiscovery.canonicalPath(root) else {
            throw OpenMontageConfigurationError.message("素材绑定已变化，请重新读取。")
        }
        return .localVerifiedFTS(binding)
    }

    func prepareOneSentenceProduction(_ request: String, explicitlyUsesReference: Bool = false, musicMode: GuidedMusicMode? = nil,
        sourceReader: (() async throws -> MontageMaterialSource)? = nil) async {
        guard !isBusy, !isPreparingOneSentence, !isRunningOneSentence else { return }
        cancelOneSentenceProduction()
        let snapshot = configuration
        let baseline = MontageProductionDraft(state: orchestrationStore.state)
        let intakeGeneration = oneSentenceIntakeGeneration
        isPreparingOneSentence = true
        oneSentenceNotice = nil
        defer { isPreparingOneSentence = false }
        await refreshSelectedOpenMontageJob()
        guard !Task.isCancelled, configuration == snapshot, oneSentenceIntakeGeneration == intakeGeneration,
              MontageProductionDraft(state: orchestrationStore.state) == baseline else { return }
        guard openMontageJobsReadback == .ready else {
            oneSentenceNotice = "已有任务尚未读回，请刷新任务或检查本地配置后再开始；没有创建或重复执行任务。"
            return
        }
        var discovered: MontageMaterialSource?
        var notice: String?
        if baseline.materialSource == nil, !explicitlyUsesReference, !OneSentenceProductionDraft.mentionsReference(request) {
            do {
                if let sourceReader { discovered = try await sourceReader() }
                else { discovered = try await discoverOneSentenceSource() }
            }
            catch { notice = "未能自动绑定已验证素材库：\(error.localizedDescription)" }
        }
        guard !Task.isCancelled, configuration == snapshot, oneSentenceIntakeGeneration == intakeGeneration,
              MontageProductionDraft(state: orchestrationStore.state) == baseline else { return }
        var draft = OneSentenceProductionDraft(request: request, configuration: snapshot,
            state: orchestrationStore.state, existingJobIDs: Set(openMontageJobs.map(\.id)),
            discoveredSource: discovered, discoveryNotice: notice, explicitlyUsesReference: explicitlyUsesReference)
        draft.initialSelectedJobID = currentOpenMontageJob?.id
        draft.initialSelectedPlan = currentOpenMontageJob.map {
            OneSentencePreparedPlan(path: $0.planPath, sha256: $0.planSHA256)
        }
        draft.musicMode = musicMode
        oneSentenceDraft = draft
    }

    @discardableResult
    func startOneSentenceProduction(_ draft: OneSentenceProductionDraft, chat: ClaudeChatModel) -> Bool {
        guard !isBusy, !isPreparingOneSentence, !isRunningOneSentence, !chat.isRunning,
              (chat.composerDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ||
               chat.composerDraft.trimmingCharacters(in: .whitespacesAndNewlines) == draft.request),
              oneSentenceDraft?.id == draft.id, configuration == draft.configuration,
              MontageProductionDraft(state: orchestrationStore.state) == draft.baseline,
              openMontageJobsReadback == .ready, Set(openMontageJobs.map(\.id)) == draft.existingJobIDs,
              currentOpenMontageJob?.id == draft.initialSelectedJobID,
              currentOpenMontageJob.map({ OneSentencePreparedPlan(path: $0.planPath, sha256: $0.planSHA256) }) == draft.initialSelectedPlan,
              draft.issues.isEmpty else {
            oneSentenceNotice = "制作设置或已有任务已变化，请重新确认；尚未发送制作请求。"
            return false
        }
        let profile = productionModels.first { $0.id == draft.selectedModelID }
        let pictureProfile = productionModels.first { $0.id == draft.selectedPictureModelID && $0.supportsPictureReview }
        guard (draft.selectedModelID.isEmpty || profile != nil),
              (draft.selectedPictureModelID.isEmpty || pictureProfile != nil) else {
            oneSentenceNotice = "所选选片或图检模型已不可用，请重新选择。"
            return false
        }
        let state = draft.proposedState
        orchestrationStore.updateMode(state.mode)
        orchestrationStore.updateProfile(state.profile)
        orchestrationStore.updateMaterialSource(state.materialSource)
        orchestrationStore.updateTargetDuration(state.targetDurationSeconds)
        orchestrationStore.updateIdea(state.idea)
        orchestrationStore.updateReferenceVideo(state.referenceVideoPath)
        guard chatContextSnapshot != nil else {
            oneSentenceNotice = "制作上下文仍不完整，未发送请求。"
            return false
        }
        // Consume the review card before starting; double-clicks cannot resend it.
        oneSentenceDraft = nil
        oneSentenceChat = chat
        let picture = pictureProfile?.binding ?? (profile == nil ? nil : .builtIn)
        oneSentenceSession = OneSentenceProductionSession(draft: draft, state: orchestrationStore.state,
                                                          productionModel: profile?.binding, pictureModel: picture)
        oneSentenceSession?.priorToolIDs = Set(chat.toolActivities.map(\.id))
        oneSentenceSession?.priorToolSnapshot = Dictionary(uniqueKeysWithValues: chat.toolActivities.map { ($0.id, $0) })
        oneSentenceNotice = "正在规划新片；具体工具批准会在本页显示。"
        chat.composerDraft = ""
        chat.composerDiscussionOnly = false
        launchOneSentenceTurn(draft.prompt, chat: chat, sessionID: draft.id)
        return true
    }

    func cancelOneSentenceProduction(readBack: Bool = false) {
        let hadSession = oneSentenceSession != nil
        let snapshot = configuration
        oneSentenceTask?.cancel()
        oneSentenceTask = nil
        oneSentenceSession = nil
        isRunningOneSentence = false
        if hadSession { oneSentenceNotice = "自动衔接已停止。已开始的操作不会因此撤销；请核对当前任务。" }
        if readBack && hadSession {
            Task { [weak self] in
                guard let self else { return }
                guard await self.waitForOpenMontageReadbacks(), self.configuration == snapshot else { return }
                await self.refreshOpenMontageJobs()
            }
        }
    }

    private func scheduleOneSentenceRecovery() {
        guard !oneSentenceRecoveryScheduled, oneSentenceSession?.pausedForReview == true else { return }
        oneSentenceRecoveryScheduled = true
        Task { [weak self] in
            await Task.yield()
            guard let self else { return }
            self.oneSentenceRecoveryScheduled = false
            if let chat = self.oneSentenceChat { self.resumeOneSentenceAfterReview(chat: chat) }
        }
    }

    /// A user answer continues the same confirmed session only while the model
    /// has paused without attempting the pending write. It never replays a tool.
    @discardableResult
    func continueOneSentenceWithAnswer(_ text: String, chat: ClaudeChatModel) -> Bool {
        guard !isBusy, !isRunningOneSentence, !chat.isRunning,
              var session = oneSentenceSession, session.waitingForInput,
              oneSentenceChat === chat, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              configuration == session.configuration,
              MontageProductionDraft(state: orchestrationStore.state) == session.intake,
              openMontageJobsReadback == .ready else { return false }
        if session.awaitingPreplanAnswer {
            guard session.canAwaitPreplanAnswer(jobs: openMontageJobs, selected: currentOpenMontageJob,
                                               activities: chat.toolActivities) else { return false }
            session.awaitingPreplanAnswer = false
        } else {
            guard let job = currentOpenMontageJob,
                  session.bindNewJob(openMontageJobs, selected: job) else { return false }
        }
        session.waitingForInput = false
        oneSentenceSession = session
        chat.composerDraft = ""
        launchOneSentenceTurn(text, chat: chat, sessionID: session.id)
        return true
    }

    /// Invoked after a real review changes canonical state. No text such as
    /// “looks good” and no model-authored success can wake this continuation.
    func resumeOneSentenceAfterReview(chat: ClaudeChatModel) {
        guard chat.composerDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              !isRunningOneSentence, !isPreparingOneSentence, oneSentenceDraft == nil, !chat.isRunning, !isBusy,
              var session = oneSentenceSession, session.pausedForReview,
              configuration == session.configuration,
              MontageProductionDraft(state: orchestrationStore.state) == session.intake,
              openMontageJobsReadback == .ready, let job = currentOpenMontageJob,
              session.bindNewJob(openMontageJobs, selected: job) else { return }
        if let prompt = session.nextPrompt(for: job) {
            oneSentenceSession = session
            launchOneSentenceTurn(prompt, chat: chat, sessionID: session.id)
        } else if session.claimProductionWorkbench(for: job) {
            oneSentenceSession = session
            isRunningOneSentence = true
            oneSentenceTask = Task { [weak self] in
                await self?.finishOneSentenceInWorkbench(job, sessionID: session.id)
            }
        }
    }

    private func finishOneSentenceInWorkbench(_ job: OpenMontageJob, sessionID: UUID) async {
        defer {
            if oneSentenceSession?.id == sessionID { isRunningOneSentence = false }
        }
        oneSentenceNotice = "正在衔接制作工作台。"
        let result = await advanceOpenMontageProduction(job, allowFlash: false, sentenceSessionID: sessionID)
        guard !Task.isCancelled, oneSentenceSession?.id == sessionID else { return }
        guard let (fresh, step) = result else {
            oneSentenceNotice = "任务状态已变化，请在工作台核对。"
            return
        }
        switch step {
        case .requestFlash:
            oneSentenceNotice = "画面已准备好，等待确认检查方式。"
        case .present(.playHDRMaster):
            oneSentenceNotice = "HDR 母版和 Dolby Vision XML 已导出，等待播放确认。"
        case .present(.playFinal):
            oneSentenceNotice = "成片已导出，等待播放确认。"
        case .present(.chooseMusic):
            if automaticMusicOffer?.matches(fresh) == true {
                oneSentenceNotice = "已自动找到配乐，等你确认使用许可。"
            } else if fresh.finishingIntent?.musicMode != nil {
                oneSentenceNotice = message ?? "暂未找到可用配乐。"
            } else {
                oneSentenceNotice = "选好配乐后会继续制作。"
            }
        default:
            let flow = OpenMontageProductionFlow(job: fresh)
            oneSentenceNotice = "\(flow.stage)。\(flow.explanation)"
        }
    }

    private func launchOneSentenceTurn(_ prompt: String, chat: ClaudeChatModel, sessionID: UUID) {
        isRunningOneSentence = true
        oneSentenceTask = Task { [weak self, weak chat] in
            guard let self, let chat else { return }
            defer {
                if self.oneSentenceSession?.id == sessionID {
                    self.isRunningOneSentence = false
                    self.scheduleOneSentenceRecovery()
                }
            }
            var nextPrompt: String? = prompt
            // Each canonical stage has its own once-only token; this cap is a
            // second bound, not a retry budget for unsuccessful writes.
            for _ in 0..<6 {
                guard let text = nextPrompt, !Task.isCancelled,
                      let currentSession = self.oneSentenceSession, currentSession.id == sessionID else { return }
                guard self.configuration == currentSession.configuration,
                      MontageProductionDraft(state: self.orchestrationStore.state) == currentSession.intake,
                      self.openMontageJobsReadback == .ready,
                      currentSession.jobID == nil
                        ? currentSession.matchesInitialSelection(self.currentOpenMontageJob)
                        : self.currentOpenMontageJob?.id == currentSession.jobID &&
                            self.currentOpenMontageJob?.planPath == currentSession.planPath &&
                            self.currentOpenMontageJob?.planSHA256 == currentSession.planSHA else {
                    self.oneSentenceNotice = "制作范围或所选任务已变化，自动衔接已停止；没有发送下一步。"
                    self.oneSentenceSession = nil
                    self.isRunningOneSentence = false
                    return
                }
                guard chat.composerDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                    self.oneSentenceNotice = "已保留未发送的输入；自动衔接暂停，请发送补充后继续。"
                    self.oneSentenceSession?.waitingForInput = true
                    return
                }
                let previousActivities = Dictionary(uniqueKeysWithValues: chat.toolActivities.map { ($0.id, $0) })
                let selectionGeneration = self.openMontageSelectionGeneration
                await chat.send(text, discussionOnly: false, expectedWorkspaceRoot: self.configuration.workspaceRoot,
                                modelScope: (currentSession.productionModel ?? .builtIn).id + "/" + (currentSession.pictureModel ?? .builtIn).id)
                guard !Task.isCancelled, self.oneSentenceSession?.id == sessionID else { return }
                let activities = chat.toolActivities.filter { previousActivities[$0.id] != $0 }
                guard await self.waitForOpenMontageReadbacks() else {
                    if !Task.isCancelled, self.oneSentenceSession?.id == sessionID {
                        self.oneSentenceNotice = "任务仍在回读或上下文已变化，自动衔接已停止。请先核对当前结果。"
                    }
                    return
                }
                await self.refreshOpenMontageJobs()
                guard !Task.isCancelled, self.oneSentenceSession?.id == sessionID,
                      self.oneSentenceChat === chat else { return }
                if chat.hasFailed || chat.stopReason != nil || activities.contains(where: { $0.state != .succeeded }) {
                    self.oneSentenceNotice = "本轮未完成，已请求回读已有任务，自动衔接停止。请核对回执；不会重新执行写入。"
                    self.oneSentenceSession = nil
                    self.isRunningOneSentence = false
                    return
                }
                let prepareReceipts = chat.toolActivities.filter {
                    !currentSession.priorToolIDs.contains($0.id) &&
                    Self.MontageEngineTool(toolName: $0.name) == .prepareOpenMontageEdit
                }
                if prepareReceipts.isEmpty, var waiting = self.oneSentenceSession,
                   self.openMontageSelectionGeneration == selectionGeneration,
                   self.configuration == waiting.configuration,
                   MontageProductionDraft(state: self.orchestrationStore.state) == waiting.intake,
                   self.openMontageJobsReadback == .ready,
                   waiting.canAwaitPreplanAnswer(jobs: self.openMontageJobs, selected: self.currentOpenMontageJob,
                                                activities: chat.toolActivities) {
                    waiting.awaitingPreplanAnswer = true
                    waiting.waitingForInput = true
                    // Keep the original prepare-receipt baseline unchanged,
                    // but freeze every completed discovery across answers.
                    waiting.preplanFrozenActivities = Dictionary(uniqueKeysWithValues:
                        chat.toolActivities.filter { !waiting.priorToolIDs.contains($0.id) }.map { ($0.id, $0) })
                    self.oneSentenceSession = waiting
                    self.oneSentenceNotice = "请直接补充回答，会继续这次制作需求；另做一条可点“新对话”。"
                    return
                }
                guard prepareReceipts.count == 1, prepareReceipts[0].state == .succeeded,
                      prepareReceipts[0].oneSentencePreparedPlan != nil else {
                    self.oneSentenceNotice = "自动衔接已停下：没有唯一的新计划准备回执。请查看现有结果。"
                    self.isRunningOneSentence = false
                    self.oneSentenceSession = nil
                    return
                }
                self.bindOneSentenceNewJob()
                guard !Task.isCancelled, var session = self.oneSentenceSession, session.id == sessionID,
                      self.configuration == session.configuration,
                      MontageProductionDraft(state: self.orchestrationStore.state) == session.intake,
                      self.openMontageJobsReadback == .ready,
                      let job = self.currentOpenMontageJob,
                      session.bindNewJob(self.openMontageJobs, selected: job) else {
                    let pending = self.oneSentenceSession
                    let prepared = prepareReceipts[0].oneSentencePreparedPlan
                    if let pending, let prepared, self.openMontageJobs.contains(where: {
                        $0.planPath == prepared.path && $0.planSHA256 == prepared.sha256 && !pending.matchesProductionPreferences($0)
                    }) {
                        self.oneSentenceNotice = "新计划的制作设置与确认内容不一致。请核对帧率、导出格式和配乐方式。"
                    } else {
                        self.oneSentenceNotice = "自动衔接已停下：没有唯一的新计划，或任务、配置、回读已变化。请查看现有结果。"
                    }
                    self.oneSentenceSession = nil
                    self.isRunningOneSentence = false
                    return
                }
                session.noteToolAttempts(activities, jobID: job.id, renderGeneration: job.finalAttemptGeneration ?? 0)
                nextPrompt = session.nextPrompt(for: job)
                if nextPrompt == nil, session.claimProductionWorkbench(for: job) {
                    self.oneSentenceSession = session
                    await self.finishOneSentenceInWorkbench(job, sessionID: sessionID)
                    return
                }
                self.oneSentenceSession = session
                if nextPrompt == nil {
                    self.oneSentenceNotice = job.canConfirmPictureReview && !job.canRenderPreview
                        ? "画面已准备好，请查看并确认。提交真实检查后会自动衔接下一步。"
                        : "\(OpenMontageProductionFlow(job: job).stage)：\(job.nextStepHint)"
                    return
                }
                self.oneSentenceNotice = "正在衔接：\(OpenMontageProductionFlow(job: job).stage)"
            }
            self.oneSentenceNotice = "本次自动衔接已达到阶段上限，请查看当前任务结果。"
        }
    }

    private func bindOneSentenceNewJob() {
        guard var session = oneSentenceSession, session.jobID == nil,
              configuration == session.configuration,
              MontageProductionDraft(state: orchestrationStore.state) == session.intake,
              openMontageJobsReadback == .ready else { return }
        let receipts = oneSentenceChat?.toolActivities.filter {
            !session.priorToolIDs.contains($0.id) && $0.state == .succeeded &&
            MontageEngineTool(toolName: $0.name) == .prepareOpenMontageEdit
        } ?? []
        guard receipts.count == 1, let receipt = receipts.first?.oneSentencePreparedPlan else { return }
        session.preparedPlan = receipt
        let newJobs = openMontageJobs.filter { !session.existingJobIDs.contains($0.id) &&
            $0.planPath == receipt.path && $0.planSHA256 == receipt.sha256 }
        guard newJobs.count == 1, let job = newJobs.first, job.canExecute, session.matchesProductionPreferences(job),
              currentOpenMontageJob?.id == session.initialSelectedJobID || currentOpenMontageJob?.id == job.id else { return }
        openMontageWorkbenchSelection.select(job.id, in: openMontageJobs)
        guard session.bindNewJob(openMontageJobs, selected: currentOpenMontageJob) else { return }
        oneSentenceSession = session
    }

    private func candidateReviewContext(
        for state: MontageOrchestrationState
    ) -> MontageCandidateReviewContext? {
        guard candidateReviewJob.phase != .idle,
              let runID = candidateReviewJob.runID,
              state.runProjection?.runID == runID else { return nil }
        return MontageCandidateReviewContext(
            status: candidateReviewJob.phase.rawValue,
            runID: runID,
            completedItems: candidateReviewJob.completedItems,
            totalItems: candidateReviewJob.totalItems,
            batchIndex: candidateReviewJob.batchIndex,
            batchCount: candidateReviewJob.batchCount,
            previewReady: candidateReviewJob.phase == .previewReady
        )
    }

    private func referenceVisionContext(
        for state: MontageOrchestrationState
    ) -> MontageReferenceVisionContext? {
        guard state.mode == .remake || state.mode == .hybrid else { return nil }

        if let readback = referenceReviewReadback,
           readback.passesValidation,
           readback.referenceSourcePath == state.referenceVideoPath,
           referenceAnalysis.map({ analysis in
               analysis.isMechanicalOnly
                   && analysis.mechanicalAnalysisPath == readback.mechanicalAnalysisPath
                   && analysis.mechanicalAnalysisSHA256 == readback.mechanicalAnalysisSHA256
                   && analysis.referenceFileSHA256 == readback.referenceFileSHA256
                   && analysis.shotCount == readback.shotCount
                   && analysis.frameCount == readback.frameCount
           }) ?? true {
            return MontageReferenceVisionContext(
                status: .completed,
                mechanicalAnalysisPath: readback.mechanicalAnalysisPath,
                completedItems: readback.shotCount,
                totalItems: readback.shotCount,
                batchIndex: referenceVisionJob.batchCount,
                batchCount: referenceVisionJob.batchCount,
                blockingConflictCount: 0,
                canonicalReviewPath: readback.referenceFrameReviewPath
            )
        }

        guard let analysis = referenceAnalysis,
              analysis.passesProjectionValidation,
              analysis.referenceSourcePath == state.referenceVideoPath else { return nil }
        let status: MontageReferenceVisionContext.Status
        switch referenceVisionJob.phase {
        case .idle: status = .mechanicalReady
        case .preparing: status = .preparing
        case .qwenGeneration: status = .qwenGeneration
        case .gemmaBlindReview: status = .gemmaBlindReview
        case .qwenSemanticAdjudication: status = .qwenSemanticAdjudication
        case .importing: status = .importing
        case .completed: status = .failed
        case .conflict: status = .conflict
        case .failed: status = .failed
        case .cancelled: status = .cancelled
        }
        return MontageReferenceVisionContext(
            status: status,
            mechanicalAnalysisPath: analysis.mechanicalAnalysisPath,
            completedItems: referenceVisionJob.completedItems,
            totalItems: analysis.shotCount,
            batchIndex: referenceVisionJob.batchIndex,
            batchCount: referenceVisionJob.batchCount,
            blockingConflictCount: status == .conflict ? referenceVisionJob.conflicts.count : 0,
            canonicalReviewPath: nil
        )
    }

    /// Pure gate for automatic bootstrap: external Python is only started
    /// while the window/scene is actually active (foreground), never during a
    /// background launch, so a cold background start cannot block on the
    /// bridge. Manual refresh (Cmd-R / refresh button) is not gated by this.
    nonisolated static func shouldAutoBootstrap(scenePhase: ScenePhase) -> Bool {
        scenePhase == .active
    }

    /// A fresh Finder-launched app can briefly delay the first Python child.
    /// Only the read-only bootstrap gets one short probe followed by the normal
    /// timeout; write commands keep their existing single-attempt behavior.
    nonisolated static let bootstrapProbeTimeout: TimeInterval = 4
    nonisolated static let bootstrapRetryTimeout: TimeInterval = 20

    func load() async {
        guard !isBusy else { return }
        let snapshot = configuration
        let generation = environmentCheckGeneration
        let path = bridgePath
        await perform {
            let client = BridgeClient(configuration: snapshot, bridgePath: path)
            do {
                try await self.loadReadOnlySnapshot(client: client, configuration: snapshot,
                    generation: generation, timeout: Self.bootstrapProbeTimeout)
            } catch BridgeClientError.timedOut {
                try self.requireBootstrapContext(snapshot, generation: generation)
                try await self.loadReadOnlySnapshot(client: client, configuration: snapshot,
                    generation: generation, timeout: Self.bootstrapRetryTimeout)
            }
        }
        guard configuration == snapshot, environmentCheckGeneration == generation else { return }
        await recoverCanonicalReferenceReviewIfNeeded()
    }

    private func requireBootstrapContext(_ snapshot: AppConfiguration, generation: Int) throws {
        guard !Task.isCancelled else { throw BridgeClientError.cancelled }
        guard configuration == snapshot, environmentCheckGeneration == generation else {
            throw ResolveConsoleStartError.message("工作区已改变，旧的启动加载结果已丢弃，请刷新当前工作区。")
        }
    }

    private func loadReadOnlySnapshot(client: BridgeClient, configuration snapshot: AppConfiguration,
                                      generation: Int, timeout: TimeInterval) async throws {
        try requireBootstrapContext(snapshot, generation: generation)
        let loadedCapabilities = try await client.request("capabilities", as: Capabilities.self, timeout: timeout)
        try requireBootstrapContext(snapshot, generation: generation)
        let result = try await client.request("list_runs",
            params: ["workspace_root": .string(snapshot.workspaceRoot), "run_root": .string(snapshot.runRoot)],
            as: RunListResult.self, timeout: timeout)
        try requireBootstrapContext(snapshot, generation: generation)
        capabilities = loadedCapabilities
        runs = result.runs
        if let selectedRunID { try await inspect(runID: selectedRunID, client: client) }
    }

    func inspect(runID: String, client: BridgeClient? = nil) async throws {
        if selectedRunID != nil, selectedRunID != runID {
            phase18aLiveHandoff = nil
            clearPhase18ABootstrap()
            clearCandidateReviewWorkflow()
        }
        if Self.shouldClearPhase17PreviewOnRunSwitch(previousRunID: selectedRunID, newRunID: runID) { clearPhase17Preview() }
        if Self.shouldClearPhase21EPreviewsOnRunSwitch(previousRunID: selectedRunID, newRunID: runID) { clearPhase21EPreviews() }
        if Self.shouldClearReferenceAnalysisOnRunSwitch(previousRunID: selectedRunID, newRunID: runID) { clearReferenceAnalysis() }
        let snapshot = configuration
        let generation = environmentCheckGeneration
        let active = client ?? BridgeClient(configuration: snapshot, bridgePath: bridgePath)
        activeInspectRequestRunID = runID
        let summary = try await active.request("inspect_run", params: commonParams(["run_id": .string(runID)]), as: RunSummary.self)
        defer { if activeInspectRequestRunID == runID { activeInspectRequestRunID = nil } }
        try requireBootstrapContext(snapshot, generation: generation)
        guard Self.shouldCommitInspectResponse(requestedRunID: runID, currentToken: activeInspectRequestRunID) else {
            message = "运行已切换，inspect 响应已丢弃，未写入任何运行状态"
            return
        }
        if !Self.shouldRetainLiveHandoff(phase18aLiveHandoff, for: summary) { phase18aLiveHandoff = nil }
        if !Self.shouldRetainBootstrapDirective(phase18aBootstrapDirective, for: summary) {
            clearPhase18ABootstrap()
        }
        if let directive = candidateReviewDirective {
            if !Self.shouldRetainCandidateReviewDirective(directive, for: summary) {
                clearCandidateReviewWorkflow()
            }
        } else if let workflowRunID = candidateReviewJob.runID,
                  workflowRunID != summary.runID
                    || !Self.pictureReviewBoundaryMatches(activePictureReviewWorkflow, summary: summary) {
            clearCandidateReviewWorkflow()
        }
        updateSelectedRun(summary)
    }

    /// inspect 响应的 stale guard：只有仍是最新请求的 run 才允许 commit；
    /// run A 的迟到响应不得在用户已切到 run B 后落地。
    nonisolated static func shouldCommitInspectResponse(requestedRunID: String, currentToken: String?) -> Bool {
        guard let currentToken else { return false }
        return requestedRunID == currentToken
    }

    nonisolated static func shouldRetainLiveHandoff(_ handoff: Phase18ALiveHandoff?, for summary: RunSummary) -> Bool {
        guard let handoff,
              handoff.runID == summary.runID,
              summary.canBuildPhase18ALiveHandoff,
              let live = summary.phase18aLiveStatus else { return false }
        return live.manifestSHA256 == handoff.manifestSHA256
            && live.requestSHA256 == handoff.resolveExecutionRequestSHA256
            && live.originalTimelineID == handoff.originalTimelineID
            && live.duplicateTimelineID == handoff.duplicateTimelineID
    }

    nonisolated static func shouldRetainBootstrapDirective(
        _ directive: Phase18ABootstrapDirective?,
        for summary: RunSummary
    ) -> Bool {
        guard let directive,
              directive.runID == summary.runID,
              summary.executionContext == "production",
              summary.canPreparePhase18ADryRun,
              summary.manifestSHA256 == directive.manifestSHA256 else { return false }
        return true
    }

    nonisolated static func shouldRetainCandidateReviewDirective(
        _ directive: CandidateReviewDirective?,
        for summary: RunSummary
    ) -> Bool {
        guard let directive,
              directive.runID == summary.runID,
              summary.executionContext == "production",
              summary.nextAction == directive.stage.boundaryNextAction,
              summary.manifestSHA256 == directive.manifestSHA256 else { return false }
        return true
    }

    private nonisolated static func pictureReviewBoundaryMatches(
        _ workflow: ResolvePictureReviewWorkflow?,
        summary: RunSummary
    ) -> Bool {
        switch workflow {
        case .phase17Candidate:
            return summary.canImportPhase17Review
        case .phase18AFinal:
            return summary.canBuildPhase18ALiveHandoff
        case nil:
            return false
        }
    }

    nonisolated static func shouldRetainPhase17Preview(_ workbench: Phase17ReviewWorkbench?, path: String?, for summary: RunSummary) -> Bool {
        guard workbench != nil, path != nil else { return false }
        return summary.canImportPhase17Review
    }

    nonisolated static func shouldClearPhase17PreviewOnRunSwitch(previousRunID: String?, newRunID: String) -> Bool {
        guard let previousRunID else { return false }
        return previousRunID != newRunID
    }

    nonisolated static func shouldClearPhase21EPreviewsOnRunSwitch(previousRunID: String?, newRunID: String) -> Bool {
        guard let previousRunID else { return false }
        return previousRunID != newRunID
    }

    nonisolated static func shouldClearPhase21EPreviewsOnActionChange(previousAction: String?, newAction: String) -> Bool {
        guard let previousAction else { return false }
        return previousAction != newAction
    }

    /// Preview responses must stay bound to the run they were requested for:
    /// commit only when the selection has not moved and the bridge projected
    /// the response for the same run.  Otherwise the response is dropped so a
    /// preview/summary for run A can never land in run B's state.
    nonisolated static func shouldCommitPreview(requestedRunID: String, currentSelectedRunID: String?, responseRunID: String) -> Bool {
        guard let currentSelectedRunID else { return false }
        return currentSelectedRunID == requestedRunID && responseRunID == requestedRunID
    }

    /// The single gate that decides whether an import bridge command may be
    /// issued for a Phase 21E bundle.  Returns nil unless a run is selected,
    /// the preview is import_ready, the preview was projected for that exact
    /// run, a preview path exists, and the run still sits on the exact legal
    /// boundary for that bundle kind.
    nonisolated static func phase21EImportRequest(kind: Phase21EBundleKind, runID: String?, previewRunID: String?, previewImportReady: Bool, previewPath: String?, boundaryAction: String?) -> (command: String, params: [String: JSONValue])? {
        guard let runID, let previewRunID, runID == previewRunID else { return nil }
        guard previewImportReady, let previewPath else { return nil }
        guard let boundaryAction, kind.gateActions.contains(boundaryAction) else { return nil }
        return (kind.importCommand, ["run_id": .string(runID), "bundle_path": .string(previewPath)])
    }

    /// Fail-closed guard for an import response projected for a run other
    /// than the one requested: never touch the current selection, previews or
    /// reloaded state when the bridge contradicts the request.
    nonisolated static func shouldRejectImportResponse(requestedRunID: String, responseRunID: String) -> Bool {
        responseRunID != requestedRunID
    }

    /// When the requested run's import completed but the selection moved to
    /// another run in the meantime, the result must not be written into the
    /// current selection; the list may still be reloaded so the requested
    /// run's update is reflected.
    nonisolated static func shouldReloadImportForSwitchedSelection(requestedRunID: String, currentSelectedRunID: String?, responseRunID: String) -> Bool {
        guard responseRunID == requestedRunID else { return false }
        return currentSelectedRunID != requestedRunID
    }

    /// Phase 21F discover recommendations are ephemeral UI state bound to the
    /// exact profile/source they were requested for.  A response is only
    /// committed when the request token is still the active one; any context
    /// switch (mode/profile/source/path) invalidates the token so a late
    /// response can never land in a page that no longer matches its request.
    nonisolated static func discoverRequestToken(profile: String, sourceKind: String, sourcePath: String) -> String {
        "\(profile)|\(sourceKind)|\(sourcePath)"
    }

    nonisolated static func shouldCommitDiscoverResponse(requestToken: String, currentToken: String?) -> Bool {
        guard let currentToken else { return false }
        return requestToken == currentToken
    }

    /// Pure request builder for list_discover_directions: binds profile and
    /// exactly one source and always requests the backend's full limit so the
    /// UI can show every available recommendation.
    nonisolated static func discoverListRequestParams(profile: String, sourceKind: String, sourcePath: String, limit: Int = 10) -> [String: JSONValue]? {
        guard !profile.isEmpty, !sourcePath.isEmpty, (1...10).contains(limit) else { return nil }
        var params: [String: JSONValue] = ["profile": .string(profile), "limit": .number(Double(limit))]
        switch sourceKind {
        case "database": params["database_path"] = .string(sourcePath)
        case "inventory": params["inventory_path"] = .string(sourcePath)
        default: return nil
        }
        return params
    }

    /// Pure request builder for create_discover_run: binds direction, profile,
    /// duration, material inventory SHA and exactly one source.  Returns nil
    /// when any required binding is missing, so an unbounded create can never
    /// reach the bridge.
    nonisolated static func discoverCreateRequestParams(runID: String, directionID: String, profile: String, duration: Double, sourceKind: String, sourcePath: String, materialInventorySHA256: String?) -> [String: JSONValue]? {
        guard !runID.isEmpty, !directionID.isEmpty, !profile.isEmpty, duration.isFinite, duration > 0 else { return nil }
        guard let materialInventorySHA256, !materialInventorySHA256.isEmpty, !sourcePath.isEmpty else { return nil }
        var params: [String: JSONValue] = [
            "run_id": .string(runID),
            "profile": .string(profile),
            "direction_id": .string(directionID),
            "material_inventory_sha256": .string(materialInventorySHA256),
            "target_duration_seconds": .number(duration),
        ]
        switch sourceKind {
        case "database": params["database_path"] = .string(sourcePath)
        case "inventory": params["inventory_path"] = .string(sourcePath)
        default: return nil
        }
        return params
    }

    /// 参考视频机械分析请求的超时（秒）：帧抽取/哈希可能远长于普通命令，
    /// 显式 1800 秒而不是默认 20 秒；可测试常量，AppModel 与测试共用。
    nonisolated static let referenceAnalysisTimeout: TimeInterval = 1800

    /// Reference 机械分析是 ephemeral UI 状态，绑定到发起时的素材路径
    /// （及可选 analysis_id）。token 变化即上下文切换，旧响应不得落盘。
    nonisolated static func referenceAnalysisRequestToken(sourcePath: String, analysisID: String?) -> String {
        "reference-analyze|\(sourcePath)|\(analysisID ?? "")"
    }

    nonisolated static func shouldCommitReferenceAnalysis(requestToken: String, currentToken: String?) -> Bool {
        guard let currentToken else { return false }
        return requestToken == currentToken
    }

    /// 参考视频机械分析是否处于可创建 strict frame review 运行的状态：要求
    /// 三个标签（audio/understanding/next_action）同时为机械-only 语义。
    nonisolated static func shouldClearReferenceAnalysisOnRunSwitch(previousRunID: String?, newRunID: String) -> Bool {
        guard let previousRunID else { return false }
        return previousRunID != newRunID
    }

    /// 纯请求参数 builder for analyze_reference_video：source 必须是绝对非空
    /// 路径；analysis_id 可选，仅在非空时下发。返回 nil 时调用方不得触桥。
    nonisolated static func referenceAnalyzeRequestParams(sourcePath: String, analysisID: String?) -> [String: JSONValue]? {
        guard Self.isAbsoluteNonEmptyPath(sourcePath) else { return nil }
        var params: [String: JSONValue] = ["source_path": .string(sourcePath)]
        if let analysisID, !analysisID.isEmpty { params["analysis_id"] = .string(analysisID) }
        return params
    }

    /// 纯请求参数 builder for create_reference_run。严格 closed shape：
    /// - mode 只能是 remake / hybrid；
    /// - sourceKind database/inventory 二选一（XOR），未知来源直接拒绝；
    /// - hybrid 必须带非空 idea；remake 必须不带 idea（nil/空），否则拒绝；
    /// - duration 可 nil；提供时必须是有限正数（NaN/Inf/≤0 拒绝）；
    /// - mechanical_analysis_path 只能来自当前 referenceAnalysis（模型层传参）；
    /// - frame_review_path 非空；source_path 必须绝对非空。
    nonisolated static func referenceCreateRequestParams(runID: String, mode: String, profile: String, duration: Double?, idea: String?, sourceKind: String, sourcePath: String, mechanicalAnalysisPath: String, frameReviewPath: String) -> [String: JSONValue]? {
        guard !runID.isEmpty, !profile.isEmpty else { return nil }
        guard mode == "remake" || mode == "hybrid" else { return nil }
        guard Self.isAbsoluteNonEmptyPath(sourcePath) else { return nil }
        guard !mechanicalAnalysisPath.isEmpty, !frameReviewPath.isEmpty else { return nil }
        if let duration {
            guard duration.isFinite, duration > 0 else { return nil }
        }
        var params: [String: JSONValue] = [
            "run_id": .string(runID),
            "mode": .string(mode),
            "profile": .string(profile),
            "mechanical_analysis_path": .string(mechanicalAnalysisPath),
            "frame_review_path": .string(frameReviewPath),
        ]
        if let duration { params["target_duration_seconds"] = .number(duration) }
        switch sourceKind {
        case "database": params["database_path"] = .string(sourcePath)
        case "inventory": params["inventory_path"] = .string(sourcePath)
        default: return nil
        }
        let trimmedIdea = idea?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if mode == "hybrid" {
            guard !trimmedIdea.isEmpty else { return nil }
            params["idea"] = .string(trimmedIdea)
        } else {
            guard trimmedIdea.isEmpty else { return nil }
        }
        return params
    }

    private nonisolated static func isAbsoluteNonEmptyPath(_ path: String) -> Bool {
        !path.isEmpty && (path as NSString).isAbsolutePath
    }

    func createIdea(idea: String, profile: String, duration: Double,
                    inventoryPath: String? = nil, databasePath: String? = nil,
                    expectedDatabaseSHA256: String? = nil) async {
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            var params: [String: JSONValue] = ["run_id": .string(RunIdentifier.make()), "profile": .string(profile), "idea": .string(idea), "target_duration_seconds": .number(duration)]
            if let inventoryPath { params["inventory_path"] = .string(inventoryPath) }
            if let databasePath { params["database_path"] = .string(databasePath) }
            if let expectedDatabaseSHA256 {
                params["expected_database_sha256"] = .string(expectedDatabaseSHA256)
            }
            let result = try await client.request("create_idea_run", params: self.commonParams(params), as: RunSummary.self)
            self.phase18aLiveHandoff = nil
            self.clearPhase17Preview()
            self.clearPhase21EPreviews()
            self.selectedRunID = result.runID
            self.updateSelectedRun(result)
            try await self.reload(client: client)
        }
    }

    func createArtifact(mode: String, profile: String, inventoryPath: String? = nil, databasePath: String? = nil, entryPath: String) async {
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            var params: [String: JSONValue] = ["run_id": .string(RunIdentifier.make()), "mode": .string(mode), "profile": .string(profile), "entry_path": .string(entryPath)]
            if let inventoryPath { params["inventory_path"] = .string(inventoryPath) }
            if let databasePath { params["database_path"] = .string(databasePath) }
            let result = try await client.request("create_artifact_run", params: self.commonParams(params), as: RunSummary.self)
            self.phase18aLiveHandoff = nil
            self.clearPhase17Preview()
            self.clearPhase21EPreviews()
            self.selectedRunID = result.runID
            self.updateSelectedRun(result)
            try await self.reload(client: client)
        }
    }

    /// Loads index-based discover direction recommendations for the exact
    /// profile/source the caller is showing.  The response is committed only
    /// if the context did not change while the bridge was working; otherwise
    /// it is dropped so stale recommendations never land on another page.
    func loadDiscoverDirections(profile: String, sourceKind: String, sourcePath: String) async {
        let requestToken = Self.discoverRequestToken(profile: profile, sourceKind: sourceKind, sourcePath: sourcePath)
        activeDiscoverRequestToken = requestToken
        discoverDirections = []
        discoverInventorySHA = nil
        discoverInventorySource = nil
        guard let params = Self.discoverListRequestParams(profile: profile, sourceKind: sourceKind, sourcePath: sourcePath) else {
            message = "discover 分析请求缺少必要绑定（profile/素材来源）"
            return
        }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("list_discover_directions", params: self.commonParams(params), as: DiscoverDirectionList.self)
            guard Self.shouldCommitDiscoverResponse(requestToken: requestToken, currentToken: self.activeDiscoverRequestToken) else {
                self.message = "推荐方向已完成，但 profile/素材源已切换，结果已丢弃，未写入当前页面"
                return
            }
            self.discoverDirections = result.directions
            self.discoverInventorySHA = result.materialInventorySHA256
            self.discoverInventorySource = result.inventorySource
        }
    }

    func createDiscover(directionID: String, profile: String, duration: Double, sourceKind: String, sourcePath: String) async {
        let runID = RunIdentifier.make()
        guard let params = Self.discoverCreateRequestParams(runID: runID, directionID: directionID, profile: profile, duration: duration, sourceKind: sourceKind, sourcePath: sourcePath, materialInventorySHA256: discoverInventorySHA) else {
            message = "discover 创建请求缺少必要绑定（推荐方向/素材清单 SHA/素材来源）"
            return
        }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("create_discover_run", params: self.commonParams(params), as: RunSummary.self)
            self.phase18aLiveHandoff = nil
            self.clearPhase17Preview()
            self.clearPhase21EPreviews()
            self.clearDiscoverRecommendations()
            self.selectedRunID = result.runID
            self.updateSelectedRun(result)
            try await self.reload(client: client)
        }
    }

    /// 发起参考视频机械分析（analyze_reference_video）。token 在请求前即更新，
    /// 因此切换素材路径/analysis_id 或 clearReferenceAnalysis 后到达的旧响应
    /// 无法 commit。机械结果本身不声称看过帧；canonical 回读后由 App
    /// 自动启动本地 Qwen 初读、Gemma 盲审与 Qwen 证据裁决链。
    func analyzeReference(sourcePath: String, analysisID: String? = nil) async {
        invalidateReferenceVisionJob()
        let requestToken = Self.referenceAnalysisRequestToken(sourcePath: sourcePath, analysisID: analysisID)
        activeReferenceAnalysisToken = requestToken
        referenceAnalysis = nil
        // 机械分析重新开始：旧审片 readback 及其请求 token 一律作废。
        clearReferenceReviewReadback()
        guard let params = Self.referenceAnalyzeRequestParams(sourcePath: sourcePath, analysisID: analysisID) else {
            message = "参考视频分析请求缺少必要绑定（素材路径必须为绝对非空路径）"
            return
        }
        var completedAnalysis: ReferenceAnalysisResult?
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("analyze_reference_video", params: self.commonParams(params), as: ReferenceAnalysisResult.self, timeout: Self.referenceAnalysisTimeout)
            guard Self.shouldCommitReferenceAnalysis(requestToken: requestToken, currentToken: self.activeReferenceAnalysisToken) else {
                self.message = "参考视频分析已完成，但素材路径/分析上下文已切换，结果已丢弃，未写入当前页面"
                return
            }
            guard result.passesProjectionValidation,
                  result.referenceSourcePath == sourcePath else {
                self.message = "参考视频机械分析回读与当前素材不一致，结果已拒绝"
                return
            }
            self.referenceAnalysis = result
            completedAnalysis = result
            self.message = "参考视频机械分析完成（analysis_id：\(result.analysisID)），正在准备本地 Qwen 逐帧审片"
        }
        guard succeeded, let completedAnalysis,
              Self.shouldCommitReferenceAnalysis(
                requestToken: requestToken,
                currentToken: activeReferenceAnalysisToken
              ) else { return }
        await startReferenceVisionJob(analysis: completedAnalysis)
    }

    /// Read existing, source-bound canonical artifacts. No local model job is started.
    func reuseReferenceAnalysis(sourcePath: String) async {
        guard !isBusy, !referenceVisionJob.isRunning, !candidateReviewJob.isRunning else { return }
        invalidateReferenceVisionJob()
        let requestToken = Self.referenceAnalysisRequestToken(sourcePath: sourcePath, analysisID: nil)
        activeReferenceAnalysisToken = requestToken
        referenceAnalysis = nil
        clearReferenceReviewReadback()
        let requestedState = orchestrationStore.state
        let requestedConfiguration = configuration
        await perform {
            let client = BridgeClient(configuration: requestedConfiguration, bridgePath: self.bridgePath)
            let result = try await client.request(
                "find_reference_analysis", params: self.commonParams(["source_path": .string(sourcePath)]),
                as: ExistingReferenceAnalysisResult.self
            )
            guard Self.shouldCommitReferenceAnalysis(requestToken: requestToken, currentToken: self.activeReferenceAnalysisToken),
                  self.configuration.workspaceRoot == requestedConfiguration.workspaceRoot,
                  self.configuration.runRoot == requestedConfiguration.runRoot,
                  !ReferenceReviewEphemeralInvalidation.shouldInvalidate(previous: requestedState, current: self.orchestrationStore.state),
                  self.orchestrationStore.state.referenceVideoPath == sourcePath else { return }
            guard result.status == "found" else {
                self.message = "此参考片没有已有完整分析，请执行机械分析与画面理解"
                return
            }
            guard let analysis = result.analysis, analysis.passesProjectionValidation,
                  analysis.referenceSourcePath == sourcePath,
                  ReferenceReviewReadiness.evaluate(analysis: analysis, readback: result.review, storeReferenceVideoPath: sourcePath).isReady else {
                self.message = "已有参考分析与当前视频不一致，未复用"
                return
            }
            self.referenceAnalysis = analysis
            self.referenceReviewReadback = result.review
            self.message = "已复用此参考片的 \(analysis.shotCount) 个镜头分析，未启动新的模型推理；参考音频未审核"
        }
    }

    nonisolated static func referenceVisionJobToken(
        workspaceRoot: String,
        runRoot: String,
        analysis: ReferenceAnalysisResult
    ) -> String {
        [
            "reference-vision",
            workspaceRoot,
            runRoot,
            analysis.mechanicalAnalysisPath,
            analysis.mechanicalAnalysisSHA256,
            analysis.referenceFileSHA256,
        ].joined(separator: "|")
    }

    func startReferenceVisionJob(analysis: ReferenceAnalysisResult) async {
        guard !candidateReviewJob.isRunning else {
            message = "候选审核本地视觉任务仍在运行，请等待或取消后再启动参考片审片"
            return
        }
        guard analysis.isMechanicalOnly, referenceAnalysis == analysis else {
            message = "当前参考视频机械分析已失效，未启动本地视觉任务"
            return
        }
        let token = Self.referenceVisionJobToken(
            workspaceRoot: configuration.workspaceRoot,
            runRoot: configuration.runRoot,
            analysis: analysis
        )
        if activeReferenceVisionToken == token,
           referenceVisionJob.isRunning
            || referenceVisionJob.phase == .completed
            || referenceVisionJob.phase == .conflict {
            return
        }
        invalidateReferenceVisionJob()
        activeReferenceVisionToken = token
        referenceVisionJob = ReferenceVisionJobState(
            phase: .preparing,
            jobID: nil,
            modelID: capabilities?.localVision?.modelID,
            modelRevision: capabilities?.localVision?.modelRevision,
            totalItems: analysis.shotCount,
            startedAt: Date()
        )
        persistReferenceVisionRecovery()

        var preparedValue: JSONValue?
        let prepared = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            preparedValue = try await client.request(
                "prepare_reference_vision_job",
                params: self.commonParams([
                    "mechanical_analysis_path": .string(analysis.mechanicalAnalysisPath),
                ]),
                as: JSONValue.self
            )
        }
        guard prepared,
              isCurrentReferenceVisionJob(token: token, mechanicalPath: analysis.mechanicalAnalysisPath),
              let preparedValue else { return }

        let job: ReferenceVisionPreparedJob
        do {
            job = try ReferenceVisionPreparedJob(jsonValue: preparedValue)
        } catch {
            failReferenceVisionJob(token: token, message: error.localizedDescription)
            return
        }
        guard job.mechanicalAnalysisPath == analysis.mechanicalAnalysisPath,
              job.mechanicalAnalysisSHA256 == analysis.mechanicalAnalysisSHA256,
              job.referenceFileSHA256 == analysis.referenceFileSHA256,
              job.totalItems == analysis.shotCount else {
            failReferenceVisionJob(token: token, message: "本地视觉任务与当前机械分析绑定不一致")
            return
        }
        referenceVisionJob.jobID = job.jobID
        referenceVisionJob.modelID = job.modelID
        referenceVisionJob.modelRevision = job.modelRevision
        referenceVisionJob.totalItems = job.totalItems
        referenceVisionJob.batchCount = job.batchCount
        persistReferenceVisionRecovery()

        let workerConfiguration = LocalVisionJobClientConfiguration(
            pythonExecutablePath: configuration.pythonExecutable,
            workerScriptPath: localVisionJobPath,
            workingDirectoryPath: configuration.workspaceRoot
        )
        let handle: LocalVisionJobHandle
        do {
            let workerPlan = try job.workerPlan
            if let localVisionJobStartOverride {
                handle = try localVisionJobStartOverride(workerConfiguration, workerPlan)
            } else {
                handle = try LocalVisionJobClient(configuration: workerConfiguration).start(plan: workerPlan)
            }
        } catch {
            failReferenceVisionJob(token: token, message: error.localizedDescription)
            return
        }
        activeReferenceVisionHandle = handle
        activeReferenceVisionTask = Task { [weak self, handle] in
            guard let self else { return }
            do {
                for try await event in handle.events {
                    guard self.isCurrentReferenceVisionJob(
                        token: token,
                        mechanicalPath: analysis.mechanicalAnalysisPath
                    ) else {
                        handle.cancel()
                        return
                    }
                    await self.consumeReferenceVisionEvent(
                        event,
                        token: token,
                        analysis: analysis
                    )
                }
            } catch {
                self.failReferenceVisionJob(token: token, message: error.localizedDescription)
            }
            if self.activeReferenceVisionToken == token {
                self.activeReferenceVisionHandle = nil
                self.activeReferenceVisionTask = nil
            }
        }
    }

    private func consumeReferenceVisionEvent(
        _ event: LocalVisionJobEvent,
        token: String,
        analysis: ReferenceAnalysisResult
    ) async {
        guard isCurrentReferenceVisionJob(token: token, mechanicalPath: analysis.mechanicalAnalysisPath) else {
            return
        }
        switch event.kind {
        case .ready:
            referenceVisionJob.jobID = event.jobID
            referenceVisionJob.modelID = event.model
            referenceVisionJob.batchCount = event.batchCount ?? referenceVisionJob.batchCount
            referenceVisionJob.totalItems = event.totalItems ?? referenceVisionJob.totalItems
        case .reviewStarted:
            referenceVisionJob.completedItems = 0
            referenceVisionJob.batchIndex = 0
            referenceVisionJob.currentItemID = nil
            if event.reviewKind == ReferenceVisionJobState.Phase.gemmaBlindReview.rawValue {
                referenceVisionJob.phase = .gemmaBlindReview
            } else if event.reviewKind == ReferenceVisionJobState.Phase.qwenSemanticAdjudication.rawValue {
                referenceVisionJob.phase = .qwenSemanticAdjudication
            } else {
                referenceVisionJob.phase = .qwenGeneration
            }
        case .batchStarted:
            referenceVisionJob.batchIndex = event.batchIndex ?? referenceVisionJob.batchIndex
            referenceVisionJob.batchCount = event.batchCount ?? referenceVisionJob.batchCount
        case .itemCompleted:
            referenceVisionJob.currentItemID = event.itemID
            referenceVisionJob.completedItems = event.completedItems ?? referenceVisionJob.completedItems
            referenceVisionJob.totalItems = event.totalItems ?? referenceVisionJob.totalItems
        case .completed:
            guard let resultPath = event.resultPath else {
                failReferenceVisionJob(token: token, message: "本地视觉任务完成事件缺少结果路径")
                return
            }
            referenceVisionJob.resultPath = resultPath
            referenceVisionJob.phase = .importing
            persistReferenceVisionRecovery()
            await importReferenceVisionResult(
                resultPath: resultPath,
                token: token,
                analysis: analysis
            )
        case .failed:
            failReferenceVisionJob(token: token, message: event.message ?? "本地视觉任务失败")
        case .cancelled:
            activeReferenceVisionToken = nil
            activeReferenceVisionHandle = nil
            activeReferenceVisionTask = nil
            referenceVisionJob.phase = .cancelled
            referenceVisionJob.message = "本地视觉任务已取消"
            referenceVisionJob.finishedAt = Date()
            message = referenceVisionJob.message
        }
        persistReferenceVisionRecovery()
    }

    private func importReferenceVisionResult(
        resultPath: String,
        token: String,
        analysis: ReferenceAnalysisResult
    ) async {
        var imported: ReferenceVisionImportResult?
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            imported = try await client.request(
                "import_reference_vision_result",
                params: self.commonParams([
                    "mechanical_analysis_path": .string(analysis.mechanicalAnalysisPath),
                    "result_path": .string(resultPath),
                ]),
                as: ReferenceVisionImportResult.self
            )
        }
        guard succeeded,
              isCurrentReferenceVisionJob(token: token, mechanicalPath: analysis.mechanicalAnalysisPath),
              let imported else {
            if activeReferenceVisionToken == token {
                failReferenceVisionJob(token: token, message: message ?? "本地视觉结果导入失败")
            }
            return
        }
        if imported.status == "review_conflict" {
            referenceVisionJob.phase = .conflict
            referenceVisionJob.conflicts = imported.conflicts
            referenceVisionJob.advisories = imported.advisories ?? []
            let advisoryCount = imported.advisoryCount ?? referenceVisionJob.advisories?.count ?? 0
            referenceVisionJob.message = advisoryCount > 0
                ? "Qwen 与 Gemma 有 \(imported.conflictCount) 个关键冲突和 \(advisoryCount) 个非阻断分歧，语义裁决未生成 canonical 审片"
                : "Qwen 与 Gemma 在 \(imported.conflictCount) 个关键判断上冲突，语义裁决未生成 canonical 审片"
            referenceVisionJob.finishedAt = Date()
            message = referenceVisionJob.message
            persistReferenceVisionRecovery()
            return
        }
        guard let projection = imported.commitProjection else {
            failReferenceVisionJob(token: token, message: "本地视觉导入收据不完整，已拒绝 canonical 回读")
            return
        }
        await handleCommitReferenceFrameReviewFinished(
            projection: nil,
            referenceReviewProjection: projection
        )
        guard isCurrentReferenceVisionJob(token: token, mechanicalPath: analysis.mechanicalAnalysisPath),
              referenceReviewReadback != nil else {
            failReferenceVisionJob(token: token, message: message ?? "canonical 审片回读失败")
            return
        }
        referenceVisionJob.phase = .completed
        referenceVisionJob.completedItems = referenceVisionJob.totalItems
        referenceVisionJob.conflicts = []
        referenceVisionJob.advisories = imported.advisories ?? []
        let advisoryCount = imported.advisoryCount ?? referenceVisionJob.advisories?.count ?? 0
        referenceVisionJob.message = advisoryCount > 0
            ? "本地双模型关键事实审核与 Qwen 语义裁决通过；保留 \(advisoryCount) 个非阻断分类分歧，canonical 审片已就绪"
            : "本地 Qwen 初读、Gemma 盲审与 Qwen 语义裁决通过，canonical 审片已就绪"
        referenceVisionJob.finishedAt = Date()
        message = referenceVisionJob.message
        persistReferenceVisionRecovery()
    }

    private func isCurrentReferenceVisionJob(token: String, mechanicalPath: String) -> Bool {
        guard activeReferenceVisionToken == token,
              let analysis = referenceAnalysis,
              analysis.mechanicalAnalysisPath == mechanicalPath else { return false }
        return token == Self.referenceVisionJobToken(
            workspaceRoot: configuration.workspaceRoot,
            runRoot: configuration.runRoot,
            analysis: analysis
        )
    }

    private func failReferenceVisionJob(token: String, message failure: String) {
        guard activeReferenceVisionToken == token else { return }
        activeReferenceVisionHandle?.cancel()
        activeReferenceVisionHandle = nil
        activeReferenceVisionTask = nil
        activeReferenceVisionToken = nil
        referenceVisionJob.phase = .failed
        referenceVisionJob.message = failure
        referenceVisionJob.finishedAt = Date()
        message = failure
        persistReferenceVisionRecovery()
    }

    func cancelReferenceVisionJob() {
        guard referenceVisionJob.isRunning else { return }
        activeReferenceVisionHandle?.cancel()
        activeReferenceVisionTask?.cancel()
        activeReferenceVisionHandle = nil
        activeReferenceVisionTask = nil
        activeReferenceVisionToken = nil
        referenceVisionJob.phase = .cancelled
        referenceVisionJob.message = "本地视觉任务已取消"
        referenceVisionJob.finishedAt = Date()
        message = referenceVisionJob.message
        persistReferenceVisionRecovery()
    }

    /// Explicit user recovery action. Automatic duplicate start requests remain
    /// idempotent after a conflict, while the retry button deliberately clears
    /// the terminal worker state before starting the same bound analysis again.
    func retryReferenceVisionJob(analysis: ReferenceAnalysisResult) async {
        guard referenceVisionJob.phase == .failed
                || referenceVisionJob.phase == .cancelled
                || referenceVisionJob.phase == .conflict else { return }
        invalidateReferenceVisionJob()
        await startReferenceVisionJob(analysis: analysis)
    }

    private func invalidateReferenceVisionJob() {
        activeReferenceVisionHandle?.cancel()
        activeReferenceVisionTask?.cancel()
        activeReferenceVisionHandle = nil
        activeReferenceVisionTask = nil
        activeReferenceVisionToken = nil
        pendingRecoveredReferenceReviewProjection = nil
        referenceVisionJob = ReferenceVisionJobState()
        ReferenceVisionRecoveryStore.clear(runRoot: configuration.runRoot)
    }

    private func persistReferenceVisionRecovery() {
        let state = orchestrationStore.state
        guard referenceVisionJob.phase != .idle,
              let analysis = referenceAnalysis,
              analysis.passesProjectionValidation,
              analysis.referenceSourcePath == state.referenceVideoPath,
              state.mode == .remake || state.mode == .hybrid,
              state.materialSource != nil,
              (try? MontageContextSnapshot(state: state)) != nil else { return }
        let projection = referenceReviewReadback.map(ReferenceReviewProjection.init(readback:))
        let record = ReferenceVisionRecoveryRecord(
            configuration: configuration,
            state: state,
            analysis: analysis,
            job: referenceVisionJob,
            canonicalReviewProjection: projection
        )
        try? ReferenceVisionRecoveryStore.save(record)
    }

    private func restoreReferenceVisionRecovery(preserveDraftInputs: Bool = false) {
        guard let record = ReferenceVisionRecoveryStore.load(runRoot: configuration.runRoot),
              let restored = record.restoredState(configuration: configuration),
              let source = restored.materialSource else { return }

        if preserveDraftInputs {
            guard !ReferenceReviewEphemeralInvalidation.shouldInvalidate(
                previous: restored, current: orchestrationStore.state
            ) else { return }
        } else {
            orchestrationStore.updateMode(restored.mode)
            orchestrationStore.updateProfile(restored.profile)
            orchestrationStore.updateTargetDuration(restored.targetDurationSeconds)
            orchestrationStore.updateMaterialSource(source)
            orchestrationStore.updateReferenceVideo(restored.referenceVideoPath)
            if restored.mode == .hybrid {
                orchestrationStore.updateIdea(restored.idea)
            }
        }
        referenceAnalysis = record.referenceAnalysis
        referenceVisionJob = record.job

        if let projection = record.canonicalReviewProjection {
            referenceVisionJob.phase = .importing
            referenceVisionJob.message = "正在恢复上次已生成的 canonical 审片回读"
            pendingRecoveredReferenceReviewProjection = projection
        } else if referenceVisionJob.isRunning {
            referenceVisionJob.phase = .failed
            referenceVisionJob.message = "App 上次退出时本地视觉任务尚未结束；已保留进度记录，可重新运行"
            referenceVisionJob.finishedAt = Date()
        }
        message = referenceVisionJob.message
        persistReferenceVisionRecovery()
    }

    private func recoverCanonicalReferenceReviewIfNeeded() async {
        guard let projection = pendingRecoveredReferenceReviewProjection else { return }
        pendingRecoveredReferenceReviewProjection = nil
        await handleCommitReferenceFrameReviewFinished(
            projection: nil,
            referenceReviewProjection: projection
        )
        if let readback = referenceReviewReadback,
           Self.referenceReviewProjectionMatches(readback: readback, projection: projection) {
            referenceVisionJob.phase = .completed
            referenceVisionJob.completedItems = referenceVisionJob.totalItems
            referenceVisionJob.message = "已恢复上次完成的本地视觉任务与 canonical 审片"
            referenceVisionJob.finishedAt = Date()
            message = referenceVisionJob.message
        } else {
            referenceVisionJob.phase = .failed
            referenceVisionJob.message = "上次的 canonical 审片无法重新验证，请重新运行本地视觉任务"
            referenceVisionJob.finishedAt = Date()
            message = referenceVisionJob.message
        }
        persistReferenceVisionRecovery()
    }

    /// 基于当前参考视频机械分析创建 strict frame review 运行。机械路径只取自
    /// 当前 referenceAnalysis（且必须仍处于 mechanical_only 状态，防止重复导入
    /// 或把未完成的机械分析当作可审阅结果）。成功后清空 reference ephemeral
    /// 状态并选中新运行。
    func createReference(mode: String, profile: String, duration: Double?, idea: String?, sourceKind: String, sourcePath: String, frameReviewPath: String) async {
        guard let analysis = referenceAnalysis, analysis.isMechanicalOnly else {
            message = "缺少可用的参考视频机械分析结果（mechanical_only），无法创建 strict frame review 运行"
            return
        }
        let runID = RunIdentifier.make()
        guard let params = Self.referenceCreateRequestParams(runID: runID, mode: mode, profile: profile, duration: duration, idea: idea, sourceKind: sourceKind, sourcePath: sourcePath, mechanicalAnalysisPath: analysis.mechanicalAnalysisPath, frameReviewPath: frameReviewPath) else {
            message = "参考视频运行创建请求缺少必要绑定（模式/素材来源/机械分析路径/strict frame review 路径）"
            return
        }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("create_reference_run", params: self.commonParams(params), as: RunSummary.self)
            self.phase18aLiveHandoff = nil
            self.clearPhase17Preview()
            self.clearPhase21EPreviews()
            self.clearReferenceAnalysis()
            self.selectedRunID = result.runID
            self.updateSelectedRun(result)
            try await self.reload(client: client)
        }
    }

    func importPhase17Review(bundlePath: String) async {
        guard let selectedRunID else { return }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("attach_phase17_review", params: self.commonParams(["run_id": .string(selectedRunID), "review_bundle_path": .string(bundlePath)]), as: RunSummary.self)
            self.updateSelectedRun(result)
            try await self.reload(client: client)
        }
    }

    func previewCandidateReviewPlan() async {
        guard let selectedRunID, selectedRun?.canImportPhase17Review == true else {
            message = "候选复核计划仅在 attach_phase17_strict_review 边界可读"
            return
        }
        let requestedRunID = selectedRunID
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("preview_candidate_review_plan", params: self.commonParams(["run_id": .string(requestedRunID)]), as: CandidateReviewPlanResponse.self)
            guard Self.shouldCommitPreview(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.summary.runID) else {
                self.message = "候选复核计划已生成，但运行已切换或返回运行不一致，结果已丢弃"
                return
            }
            guard self.updateSelectedRun(result.summary) else { return }
            self.candidateReviewPlan = result.candidateReviewPlan
        }
    }

    /// Start the App-owned Phase 17 review workspace.  Resolve is still called
    /// by the conversation Agent through the permission bridge; this method
    /// only loads the canonical first handoff and arms the exact-step guard.
    func startCandidateReviewWorkspace() async {
        guard let selectedRunID,
              let summary = selectedRun,
              summary.executionContext == "production",
              summary.canImportPhase17Review else {
            message = "候选审核工作区仅在 production 的 attach_phase17_strict_review 边界可启动"
            return
        }
        guard !referenceVisionJob.isRunning else {
            message = "参考片本地视觉任务仍在运行，请等待或取消后再启动候选审核"
            return
        }
        clearCandidateReviewWorkflow()
        activePictureReviewWorkflow = .phase17Candidate
        phase18aLiveHandoff = nil
        clearPhase18ABootstrap()
        candidateReviewJob = CandidateReviewJobState(
            phase: .resolveBootstrap,
            runID: selectedRunID,
            manifestSHA256: summary.manifestSHA256,
            modelID: capabilities?.localVision?.modelID,
            modelRevision: capabilities?.localVision?.modelRevision,
            message: "正在读取候选审核 bootstrap handoff",
            startedAt: Date()
        )
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "build_candidate_review_bootstrap_handoff",
                params: self.commonParams(["run_id": .string(selectedRunID)]),
                as: CandidateReviewHandoffResponse.self
            )
            let directive = try CandidateReviewDirective(handoff: response.handoff)
            guard directive.stage == .bootstrap,
                  directive.runID == selectedRunID,
                  response.summary.runID == selectedRunID,
                  response.summary.canImportPhase17Review,
                  response.summary.manifestSHA256 == directive.manifestSHA256 else {
                throw CandidateReviewModelError.invalidHandoff
            }
            guard self.updateSelectedRun(response.summary) else { return }
            self.candidateReviewJob.manifestSHA256 = directive.manifestSHA256
            self.candidateReviewJob.message = "bootstrap handoff 已就绪；在对话中继续执行"
            self.candidateReviewDirective = directive
            try await self.reload(client: client)
        }
    }

    func handleCandidateReviewCompletion(_ completion: CandidateReviewCompletion) async {
        await enqueueOrRun { [weak self] in
            guard let self else { return }
            switch completion {
            case .ordered(.bootstrap, let execution):
                await self.commitCandidateReviewBootstrap(execution)
            case .ordered(.duplicate, let execution):
                await self.commitCandidateReviewDuplicate(execution)
            case .ordered(.assembly, let execution):
                await self.commitCandidateReviewAssembly(execution)
            case .batch(.capture, let execution):
                await self.commitCandidateReviewCapture(execution)
            case .batch(.repair, let execution):
                await self.commitCandidateReviewRepair(execution)
            case .ordered(.phase18aCapture, let execution):
                await self.commitPhase18APictureCapture(execution)
            case .ordered(.phase18aRepair, let execution):
                await self.commitPhase18APictureRepair(execution)
            default:
                self.failCandidateReviewWorkflow("候选审核执行回执与当前阶段类型不一致")
            }
        }
    }

    func handlePhase18AAssemblyCompletion(_ execution: Phase18AAssemblyExecution) async {
        await enqueueOrRun { [weak self] in
            guard let self else { return }
            await self.commitPhase18AAssembly(execution)
        }
    }

    private func commitPhase18AAssembly(_ execution: Phase18AAssemblyExecution) async {
        await perform {
            guard let live = self.phase18aLiveHandoff,
                  live == execution.handoff,
                  self.selectedRunID == live.runID,
                  self.selectedRun?.canBuildPhase18ALiveHandoff == true else {
                self.failCandidateReviewWorkflow("Phase18A assembly 完成时 run/handoff 已变化")
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "build_phase18a_picture_capture_handoff",
                params: self.commonParams([
                    "run_id": .string(live.runID),
                    "assembly_execution": try Self.jsonValue(execution),
                ]),
                as: CandidateReviewHandoffResponse.self
            )
            let directive = try CandidateReviewDirective(handoff: response.handoff)
            guard directive.stage == .phase18aCapture,
                  directive.runID == live.runID,
                  directive.manifestSHA256 == live.manifestSHA256,
                  response.summary.runID == live.runID,
                  response.summary.canBuildPhase18ALiveHandoff,
                  response.summary.manifestSHA256 == live.manifestSHA256 else {
                throw CandidateReviewModelError.invalidHandoff
            }
            self.activePictureReviewWorkflow = .phase18AFinal
            self.phase18AAssemblyExecution = execution
            self.phase18ACaptureExecution = nil
            self.phase18AGeometryResultPath = nil
            self.candidateReviewJob = CandidateReviewJobState(
                phase: .resolveCapture,
                runID: live.runID,
                manifestSHA256: live.manifestSHA256,
                modelID: self.capabilities?.localVision?.modelID,
                modelRevision: self.capabilities?.localVision?.modelRevision,
                message: "成片副本已装配；等待抓取最终 timeline item 原始画面",
                startedAt: Date()
            )
            self.phase18aLiveHandoff = nil
            self.candidateReviewDirective = directive
            _ = self.updateSelectedRun(response.summary)
        }
    }

    private func commitPhase18APictureCapture(_ execution: CandidateReviewOrderedExecution) async {
        var jobValue: JSONValue?
        let succeeded = await perform {
            guard self.activePictureReviewWorkflow == .phase18AFinal,
                  let assembly = self.phase18AAssemblyExecution,
                  let directive = self.candidateReviewDirective,
                  directive.stage == .phase18aCapture,
                  directive.handoff == execution.handoff,
                  self.selectedRunID == directive.runID,
                  self.selectedRun?.canBuildPhase18ALiveHandoff == true else {
                self.failCandidateReviewWorkflow("Phase18A 成片抓帧完成时前置回执或 handoff 已变化")
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "complete_phase18a_picture_capture",
                params: self.commonParams([
                    "run_id": .string(directive.runID),
                    "assembly_execution": try Self.jsonValue(assembly),
                    "capture_execution": try Self.jsonValue(execution),
                ]),
                as: Phase18APictureCaptureCompletionResponse.self
            )
            guard response.status == "assembled_pending_picture_repair",
                  response.summary.runID == directive.runID,
                  response.summary.canBuildPhase18ALiveHandoff,
                  response.summary.manifestSHA256 == directive.manifestSHA256 else {
                throw CandidateReviewModelError.invalidPreparedJob
            }
            self.phase18ACaptureExecution = execution
            self.candidateReviewDirective = nil
            self.candidateReviewJob.phase = .geometryPreparing
            self.candidateReviewJob.message = "最终 timeline item 抓帧已验证，正在用本地千问/Gemma 双审方向与镜像"
            _ = self.updateSelectedRun(response.summary)
            jobValue = response.job
        }
        guard succeeded, let jobValue else { return }
        await startCandidateReviewLocalJob(
            jobValue,
            expectedKind: .geometry,
            workflow: .phase18AFinal
        )
    }

    private func commitPhase18APictureRepair(_ execution: CandidateReviewOrderedExecution) async {
        let succeeded = await perform {
            guard self.activePictureReviewWorkflow == .phase18AFinal,
                  let assembly = self.phase18AAssemblyExecution,
                  let capture = self.phase18ACaptureExecution,
                  let resultPath = self.phase18AGeometryResultPath,
                  let directive = self.candidateReviewDirective,
                  directive.stage == .phase18aRepair,
                  directive.handoff == execution.handoff,
                  self.selectedRunID == directive.runID,
                  self.selectedRun?.canBuildPhase18ALiveHandoff == true else {
                self.failCandidateReviewWorkflow("Phase18A 成片修复完成时回执或视觉结果已变化")
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "complete_phase18a_picture_repairs",
                params: self.commonParams([
                    "run_id": .string(directive.runID),
                    "assembly_execution": try Self.jsonValue(assembly),
                    "capture_execution": try Self.jsonValue(capture),
                    "result_path": .string(resultPath),
                    "repair_execution": try Self.jsonValue(execution),
                ]),
                as: Phase18APictureRepairCompletionResponse.self
            )
            guard response.status == "executed_verified",
                  MontageContextSnapshot.isValidSHA256(response.receiptSHA256),
                  response.summary.runID == directive.runID,
                  response.summary.nextAction != Phase18AExecutionGuard.boundaryNextAction else {
                throw CandidateReviewModelError.invalidHandoff
            }
            self.candidateReviewDirective = nil
            self.phase18aLiveHandoff = nil
            _ = self.updateSelectedRun(response.summary)
            self.clearCandidateReviewWorkflow()
            self.message = "Phase18A 副本时间线已完成画面修复、结构 QC 和 executed_verified 回读"
            try await self.reload(client: client)
        }
        if !succeeded, activePictureReviewWorkflow == .phase18AFinal {
            failCandidateReviewWorkflow(message ?? "Phase18A 最终画面修复失败")
        }
    }

    private func commitCandidateReviewBootstrap(_ execution: CandidateReviewOrderedExecution) async {
        await perform {
            guard let directive = self.candidateReviewDirective,
                  directive.stage == .bootstrap,
                  directive.handoff == execution.handoff,
                  self.selectedRunID == directive.runID,
                  self.selectedRun?.canImportPhase17Review == true else {
                self.failCandidateReviewWorkflow("候选审核 bootstrap 完成时 run/handoff 已变化")
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "build_candidate_review_duplicate_handoff",
                params: self.commonParams([
                    "run_id": .string(directive.runID),
                    "preflight_execution": try Self.jsonValue(execution),
                ]),
                as: CandidateReviewHandoffResponse.self
            )
            let next = try CandidateReviewDirective(handoff: response.handoff)
            try self.validateCandidateReviewTransition(next, response: response, expected: .duplicate)
            self.candidateReviewPreflight = execution
            self.candidateReviewJob.phase = .resolveDuplicate
            self.candidateReviewJob.message = "审核副本 handoff 已就绪；在对话中继续执行"
            self.candidateReviewDirective = next
            _ = self.updateSelectedRun(response.summary)
        }
    }

    private func commitCandidateReviewDuplicate(_ execution: CandidateReviewOrderedExecution) async {
        await perform {
            guard let preflight = self.candidateReviewPreflight,
                  let directive = self.candidateReviewDirective,
                  directive.stage == .duplicate,
                  directive.handoff == execution.handoff,
                  self.selectedRunID == directive.runID,
                  self.selectedRun?.canImportPhase17Review == true else {
                self.failCandidateReviewWorkflow("候选审核 duplicate 完成时前置回执或 handoff 已变化")
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "build_candidate_review_assembly_handoff",
                params: self.commonParams([
                    "run_id": .string(directive.runID),
                    "preflight_execution": try Self.jsonValue(preflight),
                    "duplicate_execution": try Self.jsonValue(execution),
                ]),
                as: CandidateReviewHandoffResponse.self
            )
            let next = try CandidateReviewDirective(handoff: response.handoff)
            try self.validateCandidateReviewTransition(next, response: response, expected: .assembly)
            self.candidateReviewDuplicate = execution
            self.candidateReviewJob.phase = .resolveAssembly
            self.candidateReviewJob.message = "候选审核轨装配 handoff 已就绪；在对话中继续执行"
            self.candidateReviewDirective = next
            _ = self.updateSelectedRun(response.summary)
        }
    }

    private func commitCandidateReviewAssembly(_ execution: CandidateReviewOrderedExecution) async {
        await perform {
            guard let preflight = self.candidateReviewPreflight,
                  let duplicate = self.candidateReviewDuplicate,
                  let directive = self.candidateReviewDirective,
                  directive.stage == .assembly,
                  directive.handoff == execution.handoff,
                  self.selectedRunID == directive.runID,
                  self.selectedRun?.canImportPhase17Review == true else {
                self.failCandidateReviewWorkflow("候选审核 assembly 完成时前置回执或 handoff 已变化")
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "build_candidate_review_capture_handoff",
                params: self.commonParams([
                    "run_id": .string(directive.runID),
                    "preflight_execution": try Self.jsonValue(preflight),
                    "duplicate_execution": try Self.jsonValue(duplicate),
                    "assembly_execution": try Self.jsonValue(execution),
                ]),
                as: CandidateReviewHandoffResponse.self
            )
            let next = try CandidateReviewDirective(handoff: response.handoff)
            try self.validateCandidateReviewTransition(next, response: response, expected: .capture)
            self.candidateReviewAssembly = execution
            self.candidateReviewJob.phase = .resolveCapture
            self.candidateReviewJob.message = "候选原始画面抓取 handoff 已就绪；在对话中允许一次"
            self.candidateReviewDirective = next
            _ = self.updateSelectedRun(response.summary)
        }
    }

    private func commitCandidateReviewCapture(_ execution: CandidateReviewBatchExecution) async {
        var jobValue: JSONValue?
        let succeeded = await perform {
            guard let preflight = self.candidateReviewPreflight,
                  let duplicate = self.candidateReviewDuplicate,
                  let assembly = self.candidateReviewAssembly,
                  let directive = self.candidateReviewDirective,
                  directive.stage == .capture,
                  directive.handoff == execution.handoff,
                  self.selectedRunID == directive.runID,
                  self.selectedRun?.canImportPhase17Review == true else {
                self.failCandidateReviewWorkflow("候选抓帧完成时前置回执或 handoff 已变化")
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "complete_candidate_review_capture",
                params: self.commonParams([
                    "run_id": .string(directive.runID),
                    "preflight_execution": try Self.jsonValue(preflight),
                    "duplicate_execution": try Self.jsonValue(duplicate),
                    "assembly_execution": try Self.jsonValue(assembly),
                    "capture_execution": try Self.jsonValue(execution),
                ]),
                as: CandidateReviewCaptureCompletionResponse.self
            )
            guard response.status == "captured_frames_verified",
                  response.summary.runID == directive.runID,
                  response.summary.canImportPhase17Review,
                  response.summary.manifestSHA256 == directive.manifestSHA256 else {
                throw CandidateReviewModelError.invalidPreparedJob
            }
            self.candidateReviewDirective = nil
            self.candidateReviewJob.phase = .geometryPreparing
            self.candidateReviewJob.message = "Resolve 原始帧已验证，正在启动方向/镜像双审"
            _ = self.updateSelectedRun(response.summary)
            jobValue = response.job
        }
        guard succeeded, let jobValue else { return }
        await startCandidateReviewLocalJob(jobValue, expectedKind: .geometry)
    }

    private func commitCandidateReviewRepair(_ execution: CandidateReviewBatchExecution) async {
        var jobValue: JSONValue?
        let succeeded = await perform {
            guard let directive = self.candidateReviewDirective,
                  directive.stage == .repair,
                  directive.handoff == execution.handoff,
                  self.selectedRunID == directive.runID,
                  self.selectedRun?.canImportPhase17Review == true,
                  let geometryResultPath = self.candidateGeometryResultPath else {
                self.failCandidateReviewWorkflow("候选修复完成时 geometry 结果或 handoff 已变化")
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "complete_candidate_review_repairs",
                params: self.commonParams([
                    "run_id": .string(directive.runID),
                    "result_path": .string(geometryResultPath),
                    "repair_execution": try Self.jsonValue(execution),
                ]),
                as: CandidateReviewRepairCompletionResponse.self
            )
            guard response.status == "repaired_frames_verified",
                  response.summary.runID == directive.runID,
                  response.summary.canImportPhase17Review,
                  response.summary.manifestSHA256 == directive.manifestSHA256 else {
                throw CandidateReviewModelError.invalidPreparedJob
            }
            self.candidateReviewDirective = nil
            self.candidateReviewJob.phase = .visionPreparing
            self.candidateReviewJob.message = "修复后 Resolve 帧已验证，正在启动候选内容双审"
            _ = self.updateSelectedRun(response.summary)
            jobValue = response.job
        }
        guard succeeded, let jobValue else { return }
        await startCandidateReviewLocalJob(jobValue, expectedKind: .vision)
    }

    private func validateCandidateReviewTransition(
        _ directive: CandidateReviewDirective,
        response: CandidateReviewHandoffResponse,
        expected stage: CandidateReviewDirective.Stage
    ) throws {
        guard directive.stage == stage,
              response.summary.runID == directive.runID,
              selectedRunID == directive.runID,
              response.summary.executionContext == "production",
              response.summary.canImportPhase17Review,
              response.summary.manifestSHA256 == directive.manifestSHA256,
              candidateReviewJob.runID == directive.runID else {
            throw CandidateReviewModelError.invalidHandoff
        }
    }

    private func startCandidateReviewLocalJob(
        _ payload: JSONValue,
        expectedKind: CandidateReviewPreparedJob.Kind,
        workflow: ResolvePictureReviewWorkflow = .phase17Candidate
    ) async {
        let job: CandidateReviewPreparedJob
        do {
            job = try CandidateReviewPreparedJob(jsonValue: payload)
        } catch {
            failCandidateReviewWorkflow(error.localizedDescription)
            return
        }
        let boundaryMatches = workflow == .phase17Candidate
            ? selectedRun?.canImportPhase17Review == true
            : selectedRun?.canBuildPhase18ALiveHandoff == true
        guard job.kind == expectedKind,
              selectedRunID == job.runID,
              boundaryMatches,
              candidateReviewJob.runID == job.runID,
              candidateReviewJob.manifestSHA256 == job.manifestSHA256 else {
            failCandidateReviewWorkflow("候选本地视觉任务与当前 run/manifest 不一致")
            return
        }
        activePictureReviewWorkflow = workflow
        let token = [workflow.rawValue, job.runID, job.manifestSHA256, job.kind.rawValue, job.jobID]
            .joined(separator: "|")
        activeCandidateReviewHandle?.cancel()
        activeCandidateReviewTask?.cancel()
        activeCandidateReviewToken = token
        candidateReviewJob.phase = job.kind == .geometry ? .geometryPreparing : .visionPreparing
        candidateReviewJob.jobID = job.jobID
        candidateReviewJob.modelID = job.modelID
        candidateReviewJob.modelRevision = job.modelRevision
        candidateReviewJob.batchIndex = 0
        candidateReviewJob.batchCount = job.batchCount
        candidateReviewJob.completedItems = 0
        candidateReviewJob.totalItems = job.totalItems
        candidateReviewJob.currentItemID = nil
        candidateReviewJob.resultPath = nil

        let configuration = LocalVisionJobClientConfiguration(
            pythonExecutablePath: self.configuration.pythonExecutable,
            workerScriptPath: localVisionJobPath,
            workingDirectoryPath: self.configuration.workspaceRoot
        )
        let handle: LocalVisionJobHandle
        do {
            if let localVisionJobStartOverride {
                handle = try localVisionJobStartOverride(configuration, job.workerPlan)
            } else {
                handle = try LocalVisionJobClient(configuration: configuration).start(plan: job.workerPlan)
            }
        } catch {
            failCandidateReviewWorkflow(error.localizedDescription)
            return
        }
        activeCandidateReviewHandle = handle
        activeCandidateReviewTask = Task { [weak self, handle] in
            guard let self else { return }
            do {
                for try await event in handle.events {
                    guard self.activeCandidateReviewToken == token,
                          self.selectedRunID == job.runID else {
                        handle.cancel()
                        return
                    }
                    await self.consumeCandidateReviewEvent(
                        event, token: token, job: job, workflow: workflow
                    )
                }
            } catch {
                self.failCandidateReviewWorkflow(error.localizedDescription, token: token)
            }
            if self.activeCandidateReviewToken == token {
                self.activeCandidateReviewHandle = nil
                self.activeCandidateReviewTask = nil
            }
        }
    }

    private func consumeCandidateReviewEvent(
        _ event: LocalVisionJobEvent,
        token: String,
        job: CandidateReviewPreparedJob,
        workflow: ResolvePictureReviewWorkflow
    ) async {
        guard activeCandidateReviewToken == token,
              selectedRunID == job.runID else { return }
        switch event.kind {
        case .ready:
            candidateReviewJob.jobID = event.jobID
            candidateReviewJob.modelID = event.model
            candidateReviewJob.batchCount = event.batchCount ?? candidateReviewJob.batchCount
            candidateReviewJob.totalItems = event.totalItems ?? candidateReviewJob.totalItems
        case .reviewStarted:
            candidateReviewJob.completedItems = 0
            candidateReviewJob.batchIndex = 0
            candidateReviewJob.currentItemID = nil
            let gemma = event.reviewKind?.contains("gemma") == true
            if job.kind == .geometry {
                candidateReviewJob.phase = gemma ? .geometryGemma : .geometryQwen
            } else {
                candidateReviewJob.phase = gemma ? .visionGemma : .visionQwen
            }
        case .batchStarted:
            candidateReviewJob.batchIndex = event.batchIndex ?? candidateReviewJob.batchIndex
            candidateReviewJob.batchCount = event.batchCount ?? candidateReviewJob.batchCount
        case .itemCompleted:
            candidateReviewJob.currentItemID = event.itemID
            candidateReviewJob.completedItems = event.completedItems ?? candidateReviewJob.completedItems
            candidateReviewJob.totalItems = event.totalItems ?? candidateReviewJob.totalItems
        case .completed:
            guard let resultPath = event.resultPath else {
                failCandidateReviewWorkflow("候选本地视觉完成事件缺少结果路径", token: token)
                return
            }
            candidateReviewJob.resultPath = resultPath
            candidateReviewJob.phase = .importing
            if job.kind == .geometry {
                if workflow == .phase18AFinal {
                    await importPhase18AGeometryResult(resultPath, token: token, job: job)
                } else {
                    await importCandidateGeometryResult(resultPath, token: token, job: job)
                }
            } else {
                await importCandidateVisionResult(resultPath, token: token, job: job)
            }
        case .failed:
            failCandidateReviewWorkflow(event.message ?? "候选本地视觉任务失败", token: token)
        case .cancelled:
            cancelCandidateReviewJob(markCancelled: true)
        }
    }

    private func importCandidateGeometryResult(
        _ resultPath: String,
        token: String,
        job: CandidateReviewPreparedJob
    ) async {
        var imported: CandidateReviewGeometryImportResponse?
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            imported = try await client.request(
                "import_candidate_geometry_result",
                params: self.commonParams([
                    "run_id": .string(job.runID),
                    "result_path": .string(resultPath),
                ]),
                as: CandidateReviewGeometryImportResponse.self
            )
        }
        guard succeeded,
              activeCandidateReviewToken == token,
              let imported,
              imported.status == "ready_for_controlled_repair",
              imported.summary.runID == job.runID,
              imported.summary.canImportPhase17Review,
              imported.summary.manifestSHA256 == job.manifestSHA256,
              let directive = try? CandidateReviewDirective(handoff: imported.handoff),
              directive.stage == .repair,
              directive.runID == job.runID,
              directive.manifestSHA256 == job.manifestSHA256 else {
            failCandidateReviewWorkflow(message ?? "候选 geometry 结果导入失败", token: token)
            return
        }
        activeCandidateReviewHandle = nil
        activeCandidateReviewTask = nil
        activeCandidateReviewToken = nil
        candidateGeometryResultPath = resultPath
        candidateReviewJob.phase = .resolveRepair
        candidateReviewJob.message = imported.unresolvedCount > 0
            ? "几何双审完成：\(imported.unresolvedCount) 条不确定候选已拒绝；其余修复等待允许一次"
            : "几何双审完成；修复 handoff 等待允许一次"
        candidateReviewDirective = directive
        _ = updateSelectedRun(imported.summary)
    }

    private func importPhase18AGeometryResult(
        _ resultPath: String,
        token: String,
        job: CandidateReviewPreparedJob
    ) async {
        var imported: Phase18AGeometryImportResponse?
        let succeeded = await perform {
            guard let assembly = self.phase18AAssemblyExecution,
                  let capture = self.phase18ACaptureExecution,
                  self.activePictureReviewWorkflow == .phase18AFinal else {
                self.failCandidateReviewWorkflow("Phase18A geometry 完成时 assembly/capture 回执已丢失")
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            imported = try await client.request(
                "import_phase18a_geometry_result",
                params: self.commonParams([
                    "run_id": .string(job.runID),
                    "assembly_execution": try Self.jsonValue(assembly),
                    "capture_execution": try Self.jsonValue(capture),
                    "result_path": .string(resultPath),
                ]),
                as: Phase18AGeometryImportResponse.self
            )
        }
        guard succeeded,
              activeCandidateReviewToken == token,
              let imported,
              imported.status == "ready_for_final_picture_repair",
              imported.summary.runID == job.runID,
              imported.summary.canBuildPhase18ALiveHandoff,
              imported.summary.manifestSHA256 == job.manifestSHA256,
              let directive = try? CandidateReviewDirective(handoff: imported.handoff),
              directive.stage == .phase18aRepair,
              directive.runID == job.runID,
              directive.manifestSHA256 == job.manifestSHA256 else {
            failCandidateReviewWorkflow(message ?? "Phase18A geometry 结果导入失败", token: token)
            return
        }
        activeCandidateReviewHandle = nil
        activeCandidateReviewTask = nil
        activeCandidateReviewToken = nil
        phase18AGeometryResultPath = resultPath
        candidateReviewJob.phase = .resolveRepair
        candidateReviewJob.message = "最终画面方向/镜像双审一致；精确修复、marker 和结构复核等待允许一次"
        candidateReviewDirective = directive
        _ = updateSelectedRun(imported.summary)
    }

    private func importCandidateVisionResult(
        _ resultPath: String,
        token: String,
        job: CandidateReviewPreparedJob
    ) async {
        var imported: CandidateReviewVisionImportResponse?
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            imported = try await client.request(
                "import_candidate_vision_result",
                params: self.commonParams([
                    "run_id": .string(job.runID),
                    "result_path": .string(resultPath),
                ]),
                as: CandidateReviewVisionImportResponse.self
            )
        }
        guard succeeded,
              activeCandidateReviewToken == token,
              let imported,
              imported.status == "phase17_bundle_preview_ready",
              imported.summary.runID == job.runID,
              imported.summary.canImportPhase17Review,
              imported.summary.manifestSHA256 == job.manifestSHA256,
              imported.reviewWorkbench.importReady else {
            failCandidateReviewWorkflow(message ?? "候选内容审核结果导入失败", token: token)
            return
        }
        activeCandidateReviewHandle = nil
        activeCandidateReviewTask = nil
        activeCandidateReviewToken = nil
        activePictureReviewWorkflow = nil
        candidateReviewDirective = nil
        candidateReviewJob.phase = .previewReady
        candidateReviewJob.completedItems = candidateReviewJob.totalItems
        candidateReviewJob.message = "候选视觉双审通过，Phase17 预览已就绪；请确认后导入"
        candidateReviewJob.finishedAt = Date()
        phase17ReviewWorkbench = imported.reviewWorkbench
        phase17ReviewPreviewPath = imported.reviewBundlePath
        candidateReviewPlan = nil
        _ = updateSelectedRun(imported.summary)
        message = candidateReviewJob.message
    }

    func cancelCandidateReviewJob() {
        cancelCandidateReviewJob(markCancelled: true)
    }

    private func cancelCandidateReviewJob(markCancelled: Bool) {
        activeCandidateReviewHandle?.cancel()
        activeCandidateReviewTask?.cancel()
        activeCandidateReviewHandle = nil
        activeCandidateReviewTask = nil
        activeCandidateReviewToken = nil
        candidateReviewDirective = nil
        if markCancelled {
            candidateReviewJob.phase = .cancelled
            candidateReviewJob.message = "候选审核任务已取消；审核副本保留，可重新启动"
            candidateReviewJob.finishedAt = Date()
            message = candidateReviewJob.message
        }
    }

    private func failCandidateReviewWorkflow(_ failure: String, token: String? = nil) {
        if let token, activeCandidateReviewToken != token { return }
        activeCandidateReviewHandle?.cancel()
        activeCandidateReviewTask?.cancel()
        activeCandidateReviewHandle = nil
        activeCandidateReviewTask = nil
        activeCandidateReviewToken = nil
        candidateReviewDirective = nil
        candidateReviewJob.phase = .failed
        candidateReviewJob.message = failure
        candidateReviewJob.finishedAt = Date()
        message = failure
    }

    func clearCandidateReviewWorkflow() {
        activeCandidateReviewHandle?.cancel()
        activeCandidateReviewTask?.cancel()
        activeCandidateReviewHandle = nil
        activeCandidateReviewTask = nil
        activeCandidateReviewToken = nil
        activePictureReviewWorkflow = nil
        candidateReviewDirective = nil
        candidateReviewPreflight = nil
        candidateReviewDuplicate = nil
        candidateReviewAssembly = nil
        candidateGeometryResultPath = nil
        phase18AAssemblyExecution = nil
        phase18ACaptureExecution = nil
        phase18AGeometryResultPath = nil
        candidateReviewJob = CandidateReviewJobState()
    }

    func previewPhase17ReviewBundle(bundlePath: String) async {
        guard let selectedRunID else { return }
        guard selectedRun?.canImportPhase17Review == true else {
            message = "Phase 17 预览仅在 attach_phase17_strict_review 边界合法"
            return
        }
        let requestedRunID = selectedRunID
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("preview_phase17_review_bundle", params: self.commonParams(["run_id": .string(requestedRunID), "review_bundle_path": .string(bundlePath)]), as: Phase17ReviewWorkbenchResponse.self)
            guard Self.shouldCommitPreview(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.summary.runID) else {
                self.message = "Phase 17 预览已完成但运行已切换或返回运行不一致，结果已丢弃，未写入任何运行状态"
                return
            }
            self.phase17ReviewWorkbench = result.reviewWorkbench
            self.phase17ReviewPreviewPath = bundlePath
            guard self.updateSelectedRun(result.summary) else {
                self.clearPhase17Preview()
                return
            }
        }
    }

    func importPreviewedPhase17Review() async {
        guard let selectedRunID else { return }
        guard let workbench = phase17ReviewWorkbench, workbench.importReady else {
            message = "没有已验证（import_ready）的 Phase 17 预览可导入"
            return
        }
        guard let path = phase17ReviewPreviewPath else {
            message = "缺少已预览的 bundle 路径"
            return
        }
        guard selectedRun?.canImportPhase17Review == true else {
            message = "当前合法动作已不再是 attach_phase17_strict_review，预览已失效"
            clearPhase17Preview()
            return
        }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("attach_phase17_review", params: self.commonParams(["run_id": .string(selectedRunID), "review_bundle_path": .string(path)]), as: RunSummary.self)
            self.clearPhase17Preview()
            self.updateSelectedRun(result)
            try await self.reload(client: client)
        }
    }

    func startPhase18B1Review() async {
        guard let runID = selectedRunID,
              selectedRun?.canStartPhase18B1Live == true else {
            message = "Phase18B1 live 审阅仅在 production 的音频字幕边界合法"
            return
        }
        clearPhase18BWorkflow()
        phase18BWorkflow = Phase18BWorkflowState(
            phase: .resolveReview, runID: runID, kind: "phase18b1_review",
            message: "正在读取 B1 transcript 审阅 handoff"
        )
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "build_phase18b1_review_handoff",
                params: self.commonParams(["run_id": .string(runID)]),
                as: Phase18BHandoffResponse.self
            )
            guard response.summary.runID == runID,
                  response.summary.canStartPhase18B1Live,
                  response.directive.runID == runID,
                  response.directive.kind == "phase18b1_review",
                  response.directive.nextAction == response.summary.nextAction else {
                throw BridgeError(code: "phase18b_binding", message: "Phase18B1 handoff 与当前 run 不一致")
            }
            guard self.updateSelectedRun(response.summary) else { return }
            self.phase18BWorkflow.handoffPath = response.handoffPath
            self.phase18BWorkflow.message = "B1 审阅 handoff 已就绪；在对话中继续执行"
            self.phase18BExecutionDirective = response.directive
        }
        if !succeeded { failPhase18BWorkflow(message ?? "Phase18B1 handoff 读取失败") }
    }

    func startPhase18B2(styleName: String, referenceWords: String?) async {
        guard let runID = selectedRunID,
              selectedRun?.canStartPhase18B2Live == true else {
            message = "Phase18B2 live 调色仅在 production 的 live grade/QC 边界合法"
            return
        }
        let style = styleName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !style.isEmpty else {
            message = "请输入风格名称"
            return
        }
        clearPhase18BWorkflow()
        phase18BWorkflow = Phase18BWorkflowState(
            phase: .resolvePrepare, runID: runID, kind: "phase18b2_prepare",
            message: "正在生成 HDR-safe DRX 与 before 审片 handoff"
        )
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            var params: [String: JSONValue] = [
                "run_id": .string(runID), "style_name": .string(style),
            ]
            if let words = referenceWords?.trimmingCharacters(in: .whitespacesAndNewlines),
               !words.isEmpty {
                params["reference_words"] = .string(words)
            }
            let response = try await client.request(
                "build_phase18b2_prepare_handoff",
                params: self.commonParams(params),
                as: Phase18BHandoffResponse.self
            )
            guard response.summary.runID == runID,
                  response.summary.canStartPhase18B2Live,
                  response.directive.runID == runID,
                  response.directive.kind == "phase18b2_prepare",
                  response.directive.nextAction == response.summary.nextAction else {
                throw BridgeError(code: "phase18b_binding", message: "Phase18B2 prepare handoff 与当前 run 不一致")
            }
            guard self.updateSelectedRun(response.summary) else { return }
            self.phase18BWorkflow.handoffPath = response.handoffPath
            self.phase18BWorkflow.message = "DRX/before handoff 已就绪；在对话中继续执行"
            self.phase18BExecutionDirective = response.directive
        }
        if !succeeded { failPhase18BWorkflow(message ?? "Phase18B2 handoff 读取失败") }
    }

    func preparePhase18BDelivery() async {
        guard let runID = selectedRunID,
              selectedRun?.canPreparePhase18BDelivery == true else {
            message = "交付准备仅在 final review 已通过且 delivery stage 为空时合法"
            return
        }
        clearPhase18BWorkflow()
        phase18BWorkflow = Phase18BWorkflowState(
            phase: .deliveryApproval, runID: runID, kind: "phase18b_delivery",
            message: "正在准备固定的 4K Rec.2020 PQ ProRes 422 HQ 审批主体"
        )
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "prepare_phase18b_delivery_profile",
                params: self.commonParams(["run_id": .string(runID)]),
                as: Phase18BDeliveryProfileResponse.self
            )
            guard response.summary.runID == runID,
                  response.summary.canPreparePhase18BDelivery else {
                throw BridgeError(code: "phase18b_binding", message: "交付 profile 与当前 run 不一致")
            }
            guard self.updateSelectedRun(response.summary) else { return }
            self.phase18BDeliveryProfile = response.profile
            self.phase18BWorkflow.subjectPath = response.subjectPath
            self.phase18BWorkflow.subjectSHA256 = response.subjectSHA256
            self.phase18BWorkflow.message = "交付 profile 已锁定；请核对后明确批准渲染"
        }
        if !succeeded { failPhase18BWorkflow(message ?? "交付 profile 准备失败") }
    }

    func approveAndStartPhase18BDelivery() async {
        guard let runID = selectedRunID,
              selectedRun?.canPreparePhase18BDelivery == true,
              phase18BWorkflow.phase == .deliveryApproval,
              phase18BWorkflow.runID == runID,
              let subject = phase18BWorkflow.subjectSHA256 else {
            message = "没有与当前 run 绑定的待审批交付 profile"
            return
        }
        phase18BWorkflow.phase = .resolveDelivery
        phase18BWorkflow.message = "已确认交付 profile，正在生成渲染/QC handoff"
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "build_phase18b_delivery_live_handoff",
                params: self.commonParams([
                    "run_id": .string(runID), "approved_subject_sha256": .string(subject),
                ]),
                as: Phase18BHandoffResponse.self
            )
            guard response.summary.runID == runID,
                  response.summary.canPreparePhase18BDelivery,
                  response.directive.runID == runID,
                  response.directive.kind == "phase18b_delivery",
                  response.directive.nextAction == response.summary.nextAction else {
                throw BridgeError(code: "phase18b_binding", message: "交付 handoff 与已审批 profile/run 不一致")
            }
            guard self.updateSelectedRun(response.summary) else { return }
            self.phase18BWorkflow.handoffPath = response.handoffPath
            self.phase18BWorkflow.message = "渲染/QC handoff 已就绪；在对话中继续执行"
            self.phase18BExecutionDirective = response.directive
        }
        if !succeeded { failPhase18BWorkflow(message ?? "交付 handoff 读取失败") }
    }

    func handlePhase18BCompletion(_ log: Phase18BExecutionLog) async {
        await enqueueOrRun { [weak self] in
            guard let self else { return }
            await self.commitPhase18BCompletion(log)
        }
    }

    private func commitPhase18BCompletion(_ log: Phase18BExecutionLog) async {
        guard let directive = phase18BExecutionDirective,
              directive.runID == log.runID,
              directive.kind == log.kind,
              selectedRunID == log.runID,
              phase18BWorkflow.runID == log.runID,
              phase18BWorkflow.handoffPath != nil else {
            failPhase18BWorkflow("Phase18B 执行日志与当前 handoff/run 不一致")
            return
        }
        switch log.kind {
        case "phase18b1_review":
            await completePhase18B1Review(log)
        case "phase18b2_prepare":
            await completePhase18B2Prepare(log)
        case "phase18b2_grade":
            await completePhase18B2Grade(log)
        case "phase18b_delivery":
            await completePhase18BDelivery(log)
        default:
            failPhase18BWorkflow("Phase18B 执行日志 kind 不受支持")
        }
    }

    private func completePhase18B1Review(_ log: Phase18BExecutionLog) async {
        guard let handoffPath = phase18BWorkflow.handoffPath else { return }
        var response: Phase18B1LiveCompletionResponse?
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            response = try await client.request(
                "complete_phase18b1_live_execution",
                params: self.commonParams([
                    "run_id": .string(log.runID), "handoff_path": .string(handoffPath),
                    "execution_log": try Self.jsonValue(log),
                ]),
                as: Phase18B1LiveCompletionResponse.self
            )
        }
        guard succeeded, let response,
              response.status == "reviewed_no_change_verified",
              response.preview.summary.runID == log.runID,
              response.preview.importReady else {
            failPhase18BWorkflow(message ?? "Phase18B1 live readback 校验失败")
            return
        }
        phase18BExecutionDirective = nil
        phase18B1Preview = response.preview
        phase18B1PreviewPath = response.bundlePath
        phase18BWorkflow.phase = .previewReady
        phase18BWorkflow.bundlePath = response.bundlePath
        phase18BWorkflow.message = "B1 transcript live 审阅通过；请确认导入"
        _ = updateSelectedRun(response.preview.summary)
    }

    private func completePhase18B2Prepare(_ log: Phase18BExecutionLog) async {
        guard let handoffPath = phase18BWorkflow.handoffPath else { return }
        var response: Phase18BHandoffResponse?
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            response = try await client.request(
                "complete_phase18b2_prepare",
                params: self.commonParams([
                    "run_id": .string(log.runID), "handoff_path": .string(handoffPath),
                    "execution_log": try Self.jsonValue(log),
                ]),
                as: Phase18BHandoffResponse.self
            )
        }
        guard succeeded, let response,
              response.summary.runID == log.runID,
              response.summary.canStartPhase18B2Live,
              response.directive.runID == log.runID,
              response.directive.kind == "phase18b2_grade" else {
            failPhase18BWorkflow(message ?? "Phase18B2 prepare readback 校验失败")
            return
        }
        phase18BWorkflow.phase = .resolveGrade
        phase18BWorkflow.kind = response.directive.kind
        phase18BWorkflow.handoffPath = response.handoffPath
        phase18BWorkflow.message = "before/DRX 已验证；grade apply 与 after 抓帧 handoff 已就绪"
        phase18BExecutionDirective = response.directive
        _ = updateSelectedRun(response.summary)
    }

    private func completePhase18B2Grade(_ log: Phase18BExecutionLog) async {
        guard let handoffPath = phase18BWorkflow.handoffPath else { return }
        var response: Phase18BVisualJobResponse?
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            response = try await client.request(
                "complete_phase18b2_grade_execution",
                params: self.commonParams([
                    "run_id": .string(log.runID), "handoff_path": .string(handoffPath),
                    "execution_log": try Self.jsonValue(log),
                ]),
                as: Phase18BVisualJobResponse.self
            )
        }
        guard succeeded, let response,
              response.status == "pending_visual_review",
              response.summary.runID == log.runID,
              response.summary.canStartPhase18B2Live else {
            failPhase18BWorkflow(message ?? "Phase18B2 grade readback 校验失败")
            return
        }
        phase18BExecutionDirective = nil
        phase18BWorkflow.workspacePath = response.workspacePath
        _ = updateSelectedRun(response.summary)
        await startPhase18BVisualJob(response.job, runID: log.runID, workspacePath: response.workspacePath)
    }

    private func startPhase18BVisualJob(
        _ payload: JSONValue, runID: String, workspacePath: String
    ) async {
        let plan: LocalVisionJobPlan
        do {
            plan = try LocalVisionJobPlan(jsonValue: payload)
        } catch {
            failPhase18BWorkflow(error.localizedDescription)
            return
        }
        guard selectedRunID == runID,
              selectedRun?.canStartPhase18B2Live == true else {
            failPhase18BWorkflow("Phase18B2 本地视觉任务边界已失效")
            return
        }
        let token = [runID, workspacePath].joined(separator: "|")
        activePhase18BHandle?.cancel()
        activePhase18BTask?.cancel()
        activePhase18BToken = token
        phase18BWorkflow.phase = .qwenGeneration
        phase18BWorkflow.message = "本地千问正在逐帧比较 before/after"
        let configuration = LocalVisionJobClientConfiguration(
            pythonExecutablePath: self.configuration.pythonExecutable,
            workerScriptPath: localVisionJobPath,
            workingDirectoryPath: self.configuration.workspaceRoot
        )
        let handle: LocalVisionJobHandle
        do {
            if let localVisionJobStartOverride {
                handle = try localVisionJobStartOverride(configuration, plan)
            } else {
                handle = try LocalVisionJobClient(configuration: configuration).start(plan: plan)
            }
        } catch {
            failPhase18BWorkflow(error.localizedDescription)
            return
        }
        activePhase18BHandle = handle
        activePhase18BTask = Task { [weak self, handle] in
            guard let self else { return }
            do {
                for try await event in handle.events {
                    guard self.activePhase18BToken == token,
                          self.selectedRunID == runID else {
                        handle.cancel()
                        return
                    }
                    await self.consumePhase18BVisualEvent(
                        event, token: token, runID: runID, workspacePath: workspacePath
                    )
                }
            } catch {
                self.failPhase18BWorkflow(error.localizedDescription, token: token)
            }
            if self.activePhase18BToken == token {
                self.activePhase18BHandle = nil
                self.activePhase18BTask = nil
            }
        }
    }

    private func consumePhase18BVisualEvent(
        _ event: LocalVisionJobEvent, token: String, runID: String, workspacePath: String
    ) async {
        guard activePhase18BToken == token, selectedRunID == runID else { return }
        switch event.kind {
        case .ready:
            phase18BWorkflow.totalItems = event.totalItems ?? phase18BWorkflow.totalItems
        case .reviewStarted:
            phase18BWorkflow.completedItems = 0
            if event.reviewKind?.contains("gemma") == true {
                phase18BWorkflow.phase = .gemmaBlindReview
                phase18BWorkflow.message = "Gemma 正在盲审千问的逐帧结论"
            } else {
                phase18BWorkflow.phase = .qwenGeneration
            }
        case .batchStarted:
            break
        case .itemCompleted:
            phase18BWorkflow.completedItems = event.completedItems ?? phase18BWorkflow.completedItems
            phase18BWorkflow.totalItems = event.totalItems ?? phase18BWorkflow.totalItems
        case .completed:
            guard let resultPath = event.resultPath else {
                failPhase18BWorkflow("Phase18B2 视觉任务完成事件缺少 result_path", token: token)
                return
            }
            phase18BWorkflow.phase = .importing
            phase18BWorkflow.message = "双模型审片完成，正在回放严格 QC 合同"
            await importPhase18BVisualResult(
                resultPath, token: token, runID: runID, workspacePath: workspacePath
            )
        case .failed:
            failPhase18BWorkflow(event.message ?? "Phase18B2 本地视觉任务失败", token: token)
        case .cancelled:
            cancelPhase18BVisualJob()
        }
    }

    private func importPhase18BVisualResult(
        _ resultPath: String, token: String, runID: String, workspacePath: String
    ) async {
        var response: Phase18B2LiveCompletionResponse?
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            response = try await client.request(
                "import_phase18b2_visual_result",
                params: self.commonParams([
                    "run_id": .string(runID), "workspace_path": .string(workspacePath),
                    "result_path": .string(resultPath),
                ]),
                as: Phase18B2LiveCompletionResponse.self
            )
        }
        guard succeeded, activePhase18BToken == token, let response,
              response.status == "verified",
              response.preview.summary.runID == runID,
              response.preview.importReady else {
            failPhase18BWorkflow(message ?? "Phase18B2 视觉结果导入失败", token: token)
            return
        }
        activePhase18BHandle = nil
        activePhase18BTask = nil
        activePhase18BToken = nil
        phase18B2Preview = response.preview
        phase18B2PreviewPath = response.bundlePath
        phase18BWorkflow.phase = .previewReady
        phase18BWorkflow.bundlePath = response.bundlePath
        phase18BWorkflow.completedItems = phase18BWorkflow.totalItems
        phase18BWorkflow.message = "HDR grade 与逐帧 QC 已验证；请确认导入"
        _ = updateSelectedRun(response.preview.summary)
    }

    private func completePhase18BDelivery(_ log: Phase18BExecutionLog) async {
        guard let handoffPath = phase18BWorkflow.handoffPath else { return }
        var response: Phase18BDeliveryLiveCompletionResponse?
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            response = try await client.request(
                "complete_phase18b_delivery_live_execution",
                params: self.commonParams([
                    "run_id": .string(log.runID), "handoff_path": .string(handoffPath),
                    "execution_log": try Self.jsonValue(log),
                ]),
                as: Phase18BDeliveryLiveCompletionResponse.self
            )
        }
        guard succeeded, let response,
              response.status == "verified",
              response.preview.summary.runID == log.runID,
              response.preview.importReady else {
            failPhase18BWorkflow(message ?? "交付渲染/QC readback 校验失败")
            return
        }
        phase18BExecutionDirective = nil
        deliveryPreview = response.preview
        deliveryPreviewPath = response.bundlePath
        phase18BWorkflow.phase = .previewReady
        phase18BWorkflow.bundlePath = response.bundlePath
        phase18BWorkflow.message = "交付文件与 QC 已验证；请确认导入完成 run"
        _ = updateSelectedRun(response.preview.summary)
    }

    func cancelPhase18BVisualJob() {
        guard phase18BWorkflow.phase == .qwenGeneration
                || phase18BWorkflow.phase == .gemmaBlindReview
                || phase18BWorkflow.phase == .importing else { return }
        activePhase18BHandle?.cancel()
        activePhase18BTask?.cancel()
        activePhase18BHandle = nil
        activePhase18BTask = nil
        activePhase18BToken = nil
        phase18BWorkflow.phase = .cancelled
        phase18BWorkflow.message = "Phase18B2 本地视觉任务已取消"
        message = phase18BWorkflow.message
    }

    private func failPhase18BWorkflow(_ failure: String, token: String? = nil) {
        if let token, token != activePhase18BToken { return }
        activePhase18BHandle?.cancel()
        activePhase18BTask?.cancel()
        activePhase18BHandle = nil
        activePhase18BTask = nil
        activePhase18BToken = nil
        phase18BExecutionDirective = nil
        phase18BWorkflow.phase = .failed
        phase18BWorkflow.message = failure
        message = failure
    }

    func clearPhase18BWorkflow() {
        activePhase18BHandle?.cancel()
        activePhase18BTask?.cancel()
        activePhase18BHandle = nil
        activePhase18BTask = nil
        activePhase18BToken = nil
        phase18BExecutionDirective = nil
        phase18BDeliveryProfile = nil
        phase18BWorkflow = Phase18BWorkflowState()
    }

    func previewPhase18B1Bundle(bundlePath: String) async {
        guard let selectedRunID else { return }
        guard selectedRun?.canImportPhase18B1 == true else {
            message = "Phase 18B1 预览仅在 attach_phase18b1_artifacts 边界合法"
            return
        }
        let requestedRunID = selectedRunID
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("preview_phase18b1_bundle", params: self.commonParams(["run_id": .string(requestedRunID), "bundle_path": .string(bundlePath)]), as: Phase18B1Workbench.self)
            guard Self.shouldCommitPreview(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.summary.runID) else {
                self.message = "Phase 18B1 预览已完成但运行已切换或返回运行不一致，结果已丢弃，未写入任何运行状态"
                return
            }
            self.phase18B1Preview = result
            self.phase18B1PreviewPath = bundlePath
            guard self.updateSelectedRun(result.summary) else {
                self.clearPhase21EPreviews()
                return
            }
        }
    }

    func previewPhase18B2Bundle(bundlePath: String) async {
        guard let selectedRunID else { return }
        guard selectedRun?.canImportPhase18B2 == true else {
            message = "Phase 18B2 预览仅在 await_live_grade_or_visual_qc 边界合法"
            return
        }
        let requestedRunID = selectedRunID
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("preview_phase18b2_bundle", params: self.commonParams(["run_id": .string(requestedRunID), "bundle_path": .string(bundlePath)]), as: Phase18B2Workbench.self)
            guard Self.shouldCommitPreview(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.summary.runID) else {
                self.message = "Phase 18B2 预览已完成但运行已切换或返回运行不一致，结果已丢弃，未写入任何运行状态"
                return
            }
            self.phase18B2Preview = result
            self.phase18B2PreviewPath = bundlePath
            guard self.updateSelectedRun(result.summary) else {
                self.clearPhase21EPreviews()
                return
            }
        }
    }

    func previewDeliveryBundle(bundlePath: String) async {
        guard let selectedRunID else { return }
        guard selectedRun?.canImportDelivery == true else {
            message = "Delivery 预览仅在 attach_delivery_dry_run_artifacts 边界合法"
            return
        }
        let requestedRunID = selectedRunID
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("preview_delivery_bundle", params: self.commonParams(["run_id": .string(requestedRunID), "bundle_path": .string(bundlePath)]), as: DeliveryWorkbench.self)
            guard Self.shouldCommitPreview(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.summary.runID) else {
                self.message = "Delivery 预览已完成但运行已切换或返回运行不一致，结果已丢弃，未写入任何运行状态"
                return
            }
            self.deliveryPreview = result
            self.deliveryPreviewPath = bundlePath
            guard self.updateSelectedRun(result.summary) else {
                self.clearPhase21EPreviews()
                return
            }
        }
    }

    func importPreviewedPhase18B1() async {
        guard let request = Self.phase21EImportRequest(kind: .phase18B1, runID: selectedRunID, previewRunID: phase18B1Preview?.summary.runID, previewImportReady: phase18B1Preview?.importReady == true, previewPath: phase18B1PreviewPath, boundaryAction: selectedRun?.nextAction) else {
            message = "没有已验证（import_ready）的 Phase 18B1 预览可导入，或当前动作边界/预览运行绑定已失效"
            return
        }
        guard let requestedRunID = selectedRunID else { return }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request(request.command, params: self.commonParams(request.params), as: RunSummary.self)
            if Self.shouldRejectImportResponse(requestedRunID: requestedRunID, responseRunID: result.runID) {
                self.message = "导入响应与请求运行不一致（请求 \(requestedRunID)，响应 \(result.runID)），未更新当前选中运行；请刷新确认后端实际状态"
                return
            }
            if Self.shouldCommitPreview(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.runID) {
                self.clearPhase21EPreviews()
                self.updateSelectedRun(result)
                try await self.reload(client: client)
                return
            }
            guard Self.shouldReloadImportForSwitchedSelection(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.runID) else { return }
            self.message = "run \(requestedRunID) 已成功导入；当前选中运行未切换，导入结果未写入当前视图"
            try await self.reload(client: client)
        }
    }

    func importPreviewedPhase18B2() async {
        guard let request = Self.phase21EImportRequest(kind: .phase18B2, runID: selectedRunID, previewRunID: phase18B2Preview?.summary.runID, previewImportReady: phase18B2Preview?.importReady == true, previewPath: phase18B2PreviewPath, boundaryAction: selectedRun?.nextAction) else {
            message = "没有已验证（import_ready）的 Phase 18B2 预览可导入，或当前动作边界/预览运行绑定已失效"
            return
        }
        guard let requestedRunID = selectedRunID else { return }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request(request.command, params: self.commonParams(request.params), as: RunSummary.self)
            if Self.shouldRejectImportResponse(requestedRunID: requestedRunID, responseRunID: result.runID) {
                self.message = "导入响应与请求运行不一致（请求 \(requestedRunID)，响应 \(result.runID)），未更新当前选中运行；请刷新确认后端实际状态"
                return
            }
            if Self.shouldCommitPreview(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.runID) {
                self.clearPhase21EPreviews()
                self.updateSelectedRun(result)
                try await self.reload(client: client)
                return
            }
            guard Self.shouldReloadImportForSwitchedSelection(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.runID) else { return }
            self.message = "run \(requestedRunID) 已成功导入；当前选中运行未切换，导入结果未写入当前视图"
            try await self.reload(client: client)
        }
    }

    func importPreviewedDelivery() async {
        guard let request = Self.phase21EImportRequest(kind: .delivery, runID: selectedRunID, previewRunID: deliveryPreview?.summary.runID, previewImportReady: deliveryPreview?.importReady == true, previewPath: deliveryPreviewPath, boundaryAction: selectedRun?.nextAction) else {
            message = "没有已验证（import_ready）的 Delivery 预览可导入，或当前动作边界/预览运行绑定已失效"
            return
        }
        guard let requestedRunID = selectedRunID else { return }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request(request.command, params: self.commonParams(request.params), as: RunSummary.self)
            if Self.shouldRejectImportResponse(requestedRunID: requestedRunID, responseRunID: result.runID) {
                self.message = "导入响应与请求运行不一致（请求 \(requestedRunID)，响应 \(result.runID)），未更新当前选中运行；请刷新确认后端实际状态"
                return
            }
            if Self.shouldCommitPreview(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.runID) {
                self.clearPhase21EPreviews()
                self.updateSelectedRun(result)
                try await self.reload(client: client)
                return
            }
            guard Self.shouldReloadImportForSwitchedSelection(requestedRunID: requestedRunID, currentSelectedRunID: self.selectedRunID, responseRunID: result.runID) else { return }
            self.message = "run \(requestedRunID) 已成功导入；当前选中运行未切换，导入结果未写入当前视图"
            try await self.reload(client: client)
        }
    }

    func preparePhase18ADryRun(mediaInventoryPath: String) async {
        guard let selectedRunID else { return }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("prepare_phase18a_dry_run", params: self.commonParams(["run_id": .string(selectedRunID), "media_inventory_path": .string(mediaInventoryPath)]), as: RunSummary.self)
            self.updateSelectedRun(result)
            try await self.reload(client: client)
        }
    }

    func buildPhase18ABootstrapHandoff() async {
        guard let selectedRunID,
              selectedRun?.canPreparePhase18ADryRun == true,
              selectedRun?.executionContext == "production" else {
            message = "Phase18A Resolve bootstrap 仅在 production、空 Phase18A 边界合法"
            return
        }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request(
                "build_phase18a_bootstrap_handoff",
                params: self.commonParams(["run_id": .string(selectedRunID)]),
                as: Phase18ABootstrapHandoffResponse.self
            )
            guard self.selectedRunID == selectedRunID,
                  result.summary.runID == selectedRunID,
                  result.summary.canPreparePhase18ADryRun,
                  result.summary.manifestSHA256 == result.handoff.manifestSHA256,
                  result.handoff.runID == selectedRunID else {
                self.clearPhase18ABootstrap()
                self.message = "Phase18A bootstrap handoff 与当前 canonical run 不一致"
                return
            }
            guard self.updateSelectedRun(result.summary) else { return }
            self.phase18aBootstrapPreflight = nil
            self.phase18aBootstrapDirective = .bootstrap(result.handoff)
            try await self.reload(client: client)
        }
    }

    func buildPhase18ALiveHandoff() async {
        guard let selectedRunID else { return }
        guard selectedRun?.canBuildPhase18ALiveHandoff == true else {
            message = "Phase 18A live handoff 仅在 production 且 ready_for_controlled_execution 时合法"
            return
        }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("build_phase18a_live_handoff", params: self.commonParams(["run_id": .string(selectedRunID)]), as: Phase18ALiveHandoffResponse.self)
            self.phase18aLiveHandoff = result.handoff
            self.updateSelectedRun(result.summary)
            try await self.reload(client: client)
        }
    }

    func importPhase18ALiveResult(path: String) async {
        guard let selectedRunID else { return }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request("import_phase18a_live_result", params: self.commonParams(["run_id": .string(selectedRunID), "result_bundle_path": .string(path)]), as: RunSummary.self)
            self.phase18aLiveHandoff = nil
            self.updateSelectedRun(result)
            try await self.reload(client: client)
        }
    }

    func approveCurrent() async {
        guard let gate = selectedRun?.approvalGate else {
            message = "当前没有可批准的合法 gate"
            return
        }
        await mutateApproval(command: "approve", gate: gate)
    }
    func revoke(gate: String) async { await mutateApproval(command: "revoke", gate: gate) }
    func checkpoint() async { await mutate(command: "checkpoint") }

    private func mutateApproval(command: String, gate: String? = nil) async {
        guard let selectedRunID else { return }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            var extra: [String: JSONValue] = ["run_id": .string(selectedRunID)]
            if let gate { extra["gate"] = .string(gate) }
            let result = try await client.request(command, params: self.commonParams(extra), as: RunSummary.self)
            self.updateSelectedRun(result)
            try await self.reload(client: client)
        }
    }

    private func mutate(command: String) async {
        guard let selectedRunID else { return }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request(command, params: self.commonParams(["run_id": .string(selectedRunID)]), as: RunSummary.self)
            self.updateSelectedRun(result)
            try await self.reload(client: client)
        }
    }

    /// 唯一可信 RunSummary commit 入口：inspect/create/attach/import/mutate 与
    /// Agent readback 一律把 runID、nextAction、approvalGate 投影进 Store，再写
    /// AppModel 选中状态。投影失败时 fail closed：清空旧 selectedRun/selectedRunID/
    /// Store gate，显示有界错误；绝不从 approvalHistory 推断 approved/rejected，
    /// 也绝不擅自重建/猜测 idea/source/reference（那些是用户编译输入，保持原样）。
    @discardableResult
    func updateSelectedRun(_ summary: RunSummary) -> Bool {
        if selectedRunID != summary.runID {
            // 切换到另一个 run：审片 readback 属于旧上下文，一律作废。
            clearReferenceReviewReadback()
            clearPhase18BWorkflow()
        }
        guard orchestrationStore.projectRun(runID: summary.runID, nextAction: summary.nextAction, approvalGate: summary.approvalGate) else {
            selectedRunID = nil
            selectedRun = nil
            orchestrationStore.clearRun()
            message = "运行摘要投影失败（run/next_action/gate 非法或 gate 不自洽），已清空选中与 gate"
            return false
        }
        if !Self.shouldRetainLiveHandoff(phase18aLiveHandoff, for: summary) {
            phase18aLiveHandoff = nil
        }
        if !Self.shouldRetainBootstrapDirective(phase18aBootstrapDirective, for: summary) {
            clearPhase18ABootstrap()
        }
        if !Self.shouldRetainCandidateReviewDirective(candidateReviewDirective, for: summary),
           candidateReviewDirective != nil {
            clearCandidateReviewWorkflow()
        }
        if let directive = phase18BExecutionDirective,
           (directive.runID != summary.runID || directive.nextAction != summary.nextAction) {
            clearPhase18BWorkflow()
        } else if let workflowRunID = phase18BWorkflow.runID,
                  workflowRunID != summary.runID {
            clearPhase18BWorkflow()
        }
        if Self.shouldClearPhase21EPreviewsOnActionChange(previousAction: selectedRun?.nextAction, newAction: summary.nextAction) {
            clearPhase21EPreviews()
            clearPhase18BWorkflow()
        }
        selectedRunID = summary.runID
        selectedRun = summary
        if summary.canImportPhase17Review {
            if phase17ReviewWorkbench != nil || phase17ReviewPreviewPath != nil,
               !Self.shouldRetainPhase17Preview(phase17ReviewWorkbench, path: phase17ReviewPreviewPath, for: summary) {
                clearPhase17Preview()
            }
        } else {
            clearPhase17Preview()
            if activePictureReviewWorkflow == .phase17Candidate {
                clearCandidateReviewWorkflow()
            } else if activePictureReviewWorkflow == .phase18AFinal,
                      !summary.canBuildPhase18ALiveHandoff {
                clearCandidateReviewWorkflow()
            }
        }
        return true
    }

    /// Agent readback 的跨 run stale guard：响应必须仍指向当前选中（或尚无
    /// 选中，此时 canonical 一致的投影可选中该 run）且与请求 run 一致；用户
    /// 已切到其他 run 时丢弃，run A 的迟到 readback 绝不投影到 run B。
    nonisolated static func shouldCommitAgentReadback(requestedRunID: String, currentSelectedRunID: String?, responseRunID: String) -> Bool {
        guard responseRunID == requestedRunID else { return false }
        return currentSelectedRunID == nil || currentSelectedRunID == requestedRunID
    }

    /// Agent projection 与 canonical Bridge inspect 的精确一致校验：runID、
    /// nextAction、approvalGate 三项全部相同才可 commit。
    nonisolated static func agentProjectionMatches(summary: RunSummary, projection: MontageRunProjection) -> Bool {
        summary.runID == projection.runID
            && summary.nextAction == projection.nextAction
            && summary.approvalGate == projection.approvalGate
    }

    /// 审片 readback 与 untrusted 投影的 14 字段逐项精确一致校验（projection
    /// 没有 gate_scope/reference_source_path/shots，不参与比对）。
    nonisolated static func referenceReviewProjectionMatches(readback: ReferenceReviewReadback, projection: ReferenceReviewProjection) -> Bool {
        readback.mechanicalAnalysisPath == projection.mechanicalAnalysisPath
            && readback.mechanicalAnalysisSHA256 == projection.mechanicalAnalysisSHA256
            && readback.referenceFrameReviewPath == projection.referenceFrameReviewPath
            && readback.referenceFrameReviewSHA256 == projection.referenceFrameReviewSHA256
            && readback.qualitySidecarPath == projection.qualitySidecarPath
            && readback.qualitySidecarSHA256 == projection.qualitySidecarSHA256
            && readback.referenceFileSHA256 == projection.referenceFileSHA256
            && readback.status == projection.status
            && readback.understandingStatus == projection.understandingStatus
            && readback.nextAction == projection.nextAction
            && readback.audioStatus == projection.audioStatus
            && readback.reviewer == projection.reviewer
            && readback.shotCount == projection.shotCount
            && readback.frameCount == projection.frameCount
    }

    /// 审片请求绑定 token：绑定 workspace/runRoot/mode/参考视频路径与 untrusted
    /// 投影全部 14 字段。请求前生成，Bridge 返回后重读当前状态重新生成比对；
    /// 任何绑定变化（模式/素材/workspace 切换、新 commit 取代）即失效。
    nonisolated static func referenceReviewRequestToken(workspaceRoot: String, runRoot: String, mode: String, referenceVideoPath: String, projection: ReferenceReviewProjection) -> String? {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        let bindings: [String: String] = [
            "workspace_root": workspaceRoot,
            "run_root": runRoot,
            "mode": mode,
            "reference_video_path": referenceVideoPath,
            "mechanical_analysis_path": projection.mechanicalAnalysisPath,
            "mechanical_analysis_sha256": projection.mechanicalAnalysisSHA256,
            "reference_frame_review_path": projection.referenceFrameReviewPath,
            "reference_frame_review_sha256": projection.referenceFrameReviewSHA256,
            "quality_sidecar_path": projection.qualitySidecarPath,
            "quality_sidecar_sha256": projection.qualitySidecarSHA256,
            "reference_file_sha256": projection.referenceFileSHA256,
            "status": projection.status,
            "understanding_status": projection.understandingStatus,
            "next_action": projection.nextAction,
            "audio_status": projection.audioStatus,
            "reviewer": projection.reviewer,
            "shot_count": String(projection.shotCount),
            "frame_count": String(projection.frameCount),
        ]
        guard let data = try? encoder.encode(bindings) else { return nil }
        return String(decoding: data, as: UTF8.self)
    }

    /// montage-engine MCP 工具的精确闭集。Claude tool_use 名称为
    /// `mcp__montage-engine__<tool>`；闭集外的名称（未知/Resolve/治理/伪造
    /// 前缀）一律拒绝，不触发任何 Bridge 调用。与 scripts/montage_engine_mcp.py
    /// 的 EXPOSED_TOOLS 对齐。
    enum MontageEngineTool: String, CaseIterable, Equatable, Sendable {
        static let serverPrefix = "mcp__montage-engine__"

        case capabilities = "montage_capabilities"
        case listRuns = "montage_list_runs"
        case inspectRun = "montage_inspect_run"
        case createIdeaRun = "montage_create_idea_run"
        case listDiscoverDirections = "montage_list_discover_directions"
        case createDiscoverRun = "montage_create_discover_run"
        case analyzeReferenceVideo = "montage_analyze_reference_video"
        case prepareReferenceVisionJob = "montage_prepare_reference_vision_job"
        case createReferenceRun = "montage_create_reference_run"
        case commitReferenceFrameReview = "montage_commit_reference_frame_review"
        case previewCandidateReviewPlan = "montage_preview_candidate_review_plan"
        case prepareOpenMontageEdit = "montage_prepare_openmontage_edit"
        case executeOpenMontageEdit = "montage_execute_openmontage_edit"
        case prepareOpenMontageStyle = "montage_prepare_openmontage_style"
        case inspectOpenMontageSourceColor = "montage_inspect_openmontage_source_color"
        case prepareOpenMontageSourceColor = "montage_prepare_openmontage_source_color"
        case executeOpenMontageSourceColor = "montage_execute_openmontage_source_color"
        case executeOpenMontageStyle = "montage_execute_openmontage_style"
        case inspectOpenMontagePicture = "montage_inspect_openmontage_picture"
        case createCaptureContinuation = "montage_create_openmontage_capture_continuation"
        case prepareOpenMontageMusic = "montage_prepare_openmontage_music"
        case applyOpenMontageMusic = "montage_apply_openmontage_music"
        case reconcileOpenMontageMusic = "montage_reconcile_openmontage_music"
        case reconcileOpenMontageDeliverySettings = "montage_reconcile_openmontage_delivery_settings"
        case reconcileOpenMontageCompletedDelivery = "montage_reconcile_openmontage_completed_delivery"
        case reconcileOpenMontageDeliveryStart = "montage_reconcile_openmontage_delivery_start"
        case reinspectOpenMontageMusic = "montage_reinspect_openmontage_music"
        case renderOpenMontageFinal = "montage_render_openmontage_final"
        case reinspectOpenMontageFinal = "montage_reinspect_openmontage_final"
        case buildCandidateReviewBootstrapHandoff = "montage_build_candidate_review_bootstrap_handoff"
        case previewPhase17Review = "montage_preview_phase17_review"
        case attachPhase17Review = "montage_attach_phase17_review"
        case buildPhase18ABootstrapHandoff = "montage_build_phase18a_bootstrap_handoff"
        case preparePhase18ADryRun = "montage_prepare_phase18a_dry_run"
        case buildPhase18ALiveHandoff = "montage_build_phase18a_live_handoff"
        case importPhase18ALiveResult = "montage_import_phase18a_live_result"
        case previewPhase18B1 = "montage_preview_phase18b1"
        case importPhase18B1 = "montage_import_phase18b1"
        case previewPhase18B2 = "montage_preview_phase18b2"
        case importPhase18B2 = "montage_import_phase18b2"
        case previewDelivery = "montage_preview_delivery"
        case importDelivery = "montage_import_delivery"

        init?(toolName: String) {
            guard toolName.hasPrefix(Self.serverPrefix) else { return nil }
            self.init(rawValue: String(toolName.dropFirst(Self.serverPrefix.count)))
        }
    }

    /// Runtime 只交付与 canonical handoff 精确绑定的 direct Resolve readbacks。
    /// App 再调用本地 Bridge 完成两次 canonical 转换：preflight → duplicate
    /// handoff；duplicate readback → inventory/dry-run/post-duplicate handoff。
    func handlePhase18ABootstrapCompletion(_ completion: Phase18ABootstrapCompletion) async {
        await enqueueOrRun { [weak self] in
            guard let self else { return }
            switch completion {
            case .preflight(let execution):
                await self.commitPhase18APreflight(execution)
            case .duplicate(let execution):
                await self.commitPhase18ADuplicate(execution)
            }
        }
    }

    private func commitPhase18APreflight(_ execution: Phase18ABootstrapExecutionResult) async {
        await perform {
            guard self.selectedRunID == execution.handoff.runID,
                  self.selectedRun?.canPreparePhase18ADryRun == true,
                  self.phase18aBootstrapDirective == .bootstrap(execution.handoff) else {
                self.clearPhase18ABootstrap()
                self.message = "Phase18A preflight 完成时 run/handoff 已变化，回执已丢弃"
                return
            }
            let preflight = try Self.jsonValue(execution)
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "build_phase18a_duplicate_handoff",
                params: self.commonParams([
                    "run_id": .string(execution.handoff.runID),
                    "preflight_execution": preflight,
                ]),
                as: Phase18ADuplicateHandoffResponse.self
            )
            guard self.selectedRunID == execution.handoff.runID,
                  response.summary.runID == execution.handoff.runID,
                  response.summary.canPreparePhase18ADryRun,
                  response.summary.manifestSHA256 == execution.handoff.manifestSHA256,
                  response.handoff.runID == execution.handoff.runID,
                  response.handoff.manifestSHA256 == execution.handoff.manifestSHA256,
                  response.handoff.planID == execution.handoff.planID else {
                self.clearPhase18ABootstrap()
                self.message = "Phase18A duplicate handoff 与 canonical preflight 不一致"
                return
            }
            guard self.updateSelectedRun(response.summary) else { return }
            self.phase18aBootstrapPreflight = execution
            self.phase18aBootstrapDirective = .duplicate(response.handoff)
        }
    }

    private func commitPhase18ADuplicate(_ execution: Phase18ADuplicateExecutionResult) async {
        await perform {
            guard let preflight = self.phase18aBootstrapPreflight,
                  self.selectedRunID == execution.handoff.runID,
                  self.selectedRun?.canPreparePhase18ADryRun == true,
                  preflight.handoff.runID == execution.handoff.runID,
                  preflight.handoff.manifestSHA256 == execution.handoff.manifestSHA256,
                  self.phase18aBootstrapDirective == .duplicate(execution.handoff) else {
                self.clearPhase18ABootstrap()
                self.message = "Phase18A duplicate 完成时 preflight/run/handoff 已变化"
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "complete_phase18a_live_bootstrap",
                params: self.commonParams([
                    "run_id": .string(execution.handoff.runID),
                    "preflight_execution": try Self.jsonValue(preflight),
                    "duplicate_execution": try Self.jsonValue(execution),
                ]),
                as: Phase18ALiveHandoffResponse.self
            )
            guard self.selectedRunID == execution.handoff.runID,
                  response.summary.runID == execution.handoff.runID,
                  response.summary.canBuildPhase18ALiveHandoff,
                  response.handoff.runID == execution.handoff.runID,
                  response.handoff.originalTimelineID == execution.handoff.originalTimeline.timelineID,
                  response.handoff.resolveExecutionRequestSHA256 == response.summary.phase18aLiveStatus?.requestSHA256 else {
                self.clearPhase18ABootstrap()
                self.phase18aLiveHandoff = nil
                self.message = "Phase18A live inventory/handoff canonical 回读不一致"
                return
            }
            self.clearPhase18ABootstrap()
            guard self.updateSelectedRun(response.summary) else { return }
            self.phase18aLiveHandoff = response.handoff
            try await self.reload(client: client)
        }
    }

    private nonisolated static func jsonValue<T: Encodable>(_ value: T) throws -> JSONValue {
        try JSONDecoder().decode(JSONValue.self, from: JSONEncoder().encode(value))
    }

    /// Agent Engine 工具完成的 readback（只读）：只触发 canonical Bridge 的
    /// list/inspect/inspect_reference_frame_review，绝不调用 approve/revoke/
    /// checkpoint、Resolve 或写 Bridge，也不直接制造完成状态。
    ///
    /// - 带 run projection：先只读 list + inspect canonical Bridge，仅当 Bridge
    ///   返回的 runID/nextAction/gate 与 projection 精确一致时经
    ///   updateSelectedRun 提交；不一致或已切换运行时 fail closed。
    /// - 无 run projection：仅 montage_capabilities / montage_list_runs 做只读
    ///   reload，不选择 run；capabilities 成功 readback 才标 Engine ready。
    /// - exact commit 工具：只消费 referenceReviewProjection，经 Bridge internal
    ///   inspect_reference_frame_review 全链路验证（token 绑定 + 14 字段比对 +
    ///   当前参考素材/机械分析核对）后才发布 referenceReviewReadback；其他工具
    ///   即使携带审片投影也不得触 artifact readback。
    /// - 闭集外工具名直接忽略（不触 Bridge）。isBusy 期间不 silent-drop：readback
    ///   按 FIFO 排队，当前桥接操作结束后逐个执行，保证每次成功回调最终完成
    ///   其 canonical readback，且任一时刻至多一个 Bridge 只读流程。
    private func selectCanonicalOpenMontageChild(parentID: String, tool: MontageEngineTool) {
        guard let parent = openMontageJobs.first(where: { $0.id == parentID }) else { return }
        let matches: [OpenMontageJob]
        if tool == .createCaptureContinuation {
            matches = openMontageJobs.filter { $0.isCaptureContinuation(of:parent) }
        } else if tool == .executeOpenMontageSourceColor,
           parent.sourceColorExecutionStatus == "source_color_applied_pending_picture_review",
           let path = parent.sourceColorChildPlanPath {
            matches = openMontageJobs.filter { $0.planPath == path && $0.id != parentID }
        } else if tool == .executeOpenMontageStyle,
                  parent.styleExecutionStatus == "styled_variant_pending_review",
                  let id = parent.styledJobID {
            matches = openMontageJobs.filter { $0.id == id && $0.id != parentID }
        } else { return }
        guard matches.count == 1,
              currentOpenMontageJob?.id == parentID ||
                (openMontageWorkbenchSelection.pinnedJobID == nil && currentOpenMontageJob?.id == matches[0].id),
              (try? MontageSelectedOpenMontageContext(job: matches[0], workspaceRoot: configuration.workspaceRoot)) != nil else { return }
        if currentOpenMontageJob?.id != matches[0].id {
            openMontageWorkbenchSelection.select(matches[0].id, in: openMontageJobs)
        }
        oneSentenceSession?.followCanonicalChild(parent: parent, child: matches[0])
        if tool == .executeOpenMontageSourceColor, let executionPath = parent.sourceColorExecutionPath {
            if let prior = colorConnectionHandoff, prior.configuration == configuration,
               prior.executionPath == executionPath, prior.childID == matches[0].id { return }
            colorConnectionHandoff = ColorConnectionHandoff(parentID: parent.id,
                parentPlanPath: parent.planPath, parentSHA: parent.planSHA256, childID: matches[0].id,
                childPlanPath: matches[0].planPath, childSHA: matches[0].planSHA256,
                executionPath: executionPath, configuration: configuration,
                selectionGeneration: openMontageSelectionGeneration)
        }
    }

    func handleAgentToolFinished(
        toolName: String,
        projection: MontageRunProjection?,
        referenceAnalysisProjection: ReferenceAnalysisResult? = nil,
        referenceReviewProjection: ReferenceReviewProjection? = nil,
        phase18ALiveHandoffProjection: Phase18ALiveHandoffProjection? = nil,
        phase18ABootstrapHandoffProjection: Phase18ABootstrapHandoffProjection? = nil,
        candidateReviewHandoffProjection: CandidateReviewHandoffProjection? = nil
    ) async {
        guard let engineTool = MontageEngineTool(toolName: toolName) else { return }
        if [.prepareOpenMontageEdit, .executeOpenMontageEdit,
            .prepareOpenMontageStyle, .executeOpenMontageStyle, .inspectOpenMontageSourceColor,
            .prepareOpenMontageSourceColor, .executeOpenMontageSourceColor,
            .inspectOpenMontagePicture, .createCaptureContinuation, .prepareOpenMontageMusic, .applyOpenMontageMusic,
            .renderOpenMontageFinal, .reinspectOpenMontageFinal, .reinspectOpenMontageMusic, .reconcileOpenMontageMusic, .reconcileOpenMontageDeliverySettings, .reconcileOpenMontageDeliveryStart, .reconcileOpenMontageCompletedDelivery].contains(engineTool) {
            // Bind a newly prepared plan only through canonical job readback.
            // Existing pinned work must not silently capture execution of a new task.
            let previousIDs = Set(openMontageJobs.map(\.id))
            let previousSelection = currentOpenMontageJob?.id
            let selectionGeneration = openMontageSelectionGeneration
            let previousConfiguration = configuration
            let wasReady = openMontageJobsReadback == .ready
            await enqueueOrRun { [weak self] in
                guard let self else { return }
                await self.refreshOpenMontageJobs()
                guard wasReady, self.configuration == previousConfiguration,
                      self.openMontageSelectionGeneration == selectionGeneration,
                      self.openMontageJobsReadback == .ready else { return }
                if engineTool == .prepareOpenMontageEdit {
                    guard previousSelection == nil || self.currentOpenMontageJob?.id == previousSelection else { return }
                    let newJobs = self.openMontageJobs.filter { !previousIDs.contains($0.id) }
                    if newJobs.count == 1 {
                        self.openMontageWorkbenchSelection.select(newJobs[0].id, in: self.openMontageJobs)
                    }
                } else if let parentID = previousSelection {
                    self.selectCanonicalOpenMontageChild(parentID: parentID, tool: engineTool)
                }
            }
            return
        }
        if engineTool == .analyzeReferenceVideo {
            await handleAnalyzeReferenceVideoFinished(
                projection: projection,
                referenceAnalysisProjection: referenceAnalysisProjection
            )
            return
        }
        if engineTool == .buildPhase18ABootstrapHandoff {
            await handleBuildPhase18ABootstrapHandoffFinished(
                projection: projection,
                handoffProjection: phase18ABootstrapHandoffProjection
            )
            return
        }
        if engineTool == .buildCandidateReviewBootstrapHandoff {
            await handleBuildCandidateReviewHandoffFinished(
                projection: projection,
                handoffProjection: candidateReviewHandoffProjection
            )
            return
        }
        if engineTool == .buildPhase18ALiveHandoff {
            await handleBuildPhase18ALiveHandoffFinished(
                projection: projection,
                handoffProjection: phase18ALiveHandoffProjection
            )
            return
        }
        if engineTool == .commitReferenceFrameReview {
            await handleCommitReferenceFrameReviewFinished(projection: projection, referenceReviewProjection: referenceReviewProjection)
            return
        }
        // 其他工具即使携带审片投影也不得触 artifact readback：投影在此被忽略，
        // 后续流程与既有行为完全一致。

        guard let projection else {
            switch engineTool {
            case .capabilities:
                await enqueueOrRun { [weak self] in
                    guard let self else { return }
                    await self.capabilitiesReadback()
                }
            case .listRuns:
                await enqueueOrRun { [weak self] in
                    guard let self else { return }
                    await self.readOnlyReload()
                }
            case .prepareReferenceVisionJob:
                guard let analysis = referenceAnalysis else { return }
                await startReferenceVisionJob(analysis: analysis)
            default:
                return
            }
            return
        }

        guard MontageRunProjection.isValidRunID(projection.runID),
              MontageRunProjection.isValidNextAction(projection.nextAction),
              projection.approvalGate.map(MontageRunProjection.isValidApprovalGate) ?? true,
              MontageRunProjection.isApprovalGateConsistent(nextAction: projection.nextAction, approvalGate: projection.approvalGate) else {
            selectedRunID = nil
            selectedRun = nil
            orchestrationStore.clearRun()
            message = "Agent 投影非法（run/next_action/gate 非法或不自洽），已 fail closed 清空选中与 gate"
            return
        }

        await enqueueOrRun { [weak self] in
            guard let self else { return }
            await self.projectionReadback(projection)
        }
    }

    private func handleAnalyzeReferenceVideoFinished(
        projection: MontageRunProjection?,
        referenceAnalysisProjection: ReferenceAnalysisResult?
    ) async {
        guard projection == nil else {
            message = "参考视频分析工具不应携带 run 投影，结果已拒绝"
            return
        }
        guard let analysis = referenceAnalysisProjection,
              analysis.passesProjectionValidation,
              let sourcePath = analysis.referenceSourcePath else {
            message = "参考视频分析工具缺少合法机械分析投影"
            return
        }
        let state = orchestrationStore.state
        guard state.mode == .remake || state.mode == .hybrid,
              sourcePath == state.referenceVideoPath else {
            message = "参考视频分析结果与当前模式或参考素材不一致"
            return
        }

        invalidateReferenceVisionJob()
        clearReferenceReviewReadback()
        referenceAnalysis = nil
        let token = Self.referenceAnalysisRequestToken(
            sourcePath: sourcePath,
            analysisID: analysis.analysisID
        )
        activeReferenceAnalysisToken = token
        await enqueueOrRun { [weak self] in
            guard let self else { return }
            await self.referenceAnalysisReadback(
                projection: analysis,
                sourcePath: sourcePath,
                token: token
            )
        }
    }

    private func referenceAnalysisReadback(
        projection: ReferenceAnalysisResult,
        sourcePath: String,
        token: String
    ) async {
        var accepted: ReferenceAnalysisResult?
        let succeeded = await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let readback = try await client.request(
                "inspect_reference_analysis",
                params: self.commonParams([
                    "mechanical_analysis_path": .string(projection.mechanicalAnalysisPath),
                ]),
                as: ReferenceAnalysisResult.self
            )
            guard Self.shouldCommitReferenceAnalysis(
                requestToken: token,
                currentToken: self.activeReferenceAnalysisToken
            ),
                  self.orchestrationStore.state.referenceVideoPath == sourcePath,
                  readback == projection,
                  readback.passesProjectionValidation,
                  readback.referenceSourcePath == sourcePath else {
                self.message = "参考视频 tool_result 与 canonical Bridge 回读不一致"
                return
            }
            self.referenceAnalysis = readback
            accepted = readback
            self.message = "参考视频机械分析已完成 canonical 回读，正在启动本地视觉"
        }
        guard succeeded, let accepted,
              Self.shouldCommitReferenceAnalysis(
                requestToken: token,
                currentToken: activeReferenceAnalysisToken
              ) else { return }
        await startReferenceVisionJob(analysis: accepted)
    }

    /// isBusy 或 drain 进行中排队、空闲立即执行；排队保证不 silent-drop。
    private func enqueueOrRun(_ work: @escaping () async -> Void) async {
        guard !isBusy, !isDrainingAgentReadbacks else {
            pendingAgentToolFinishes.append(work)
            return
        }
        await work()
    }

    /// capabilities readback：只有 montage_capabilities 成功回调且后续 canonical
    /// 只读 readback 成功才标 Engine ready；失败保持此前 health 并显示有界错误。
    private func capabilitiesReadback() async {
        if await readOnlyReload() {
            orchestrationStore.updateEngineHealth(.ready)
        }
    }

    private func handleBuildCandidateReviewHandoffFinished(
        projection: MontageRunProjection?,
        handoffProjection: CandidateReviewHandoffProjection?
    ) async {
        guard projection == nil else {
            message = "候选审核 bootstrap 工具不应携带 run 投影，未加载 handoff"
            return
        }
        guard let handoffProjection, handoffProjection.passesValidation else {
            message = "候选审核 bootstrap 工具缺少合法身份投影"
            return
        }
        guard selectedRunID == handoffProjection.runID,
              selectedRun?.executionContext == "production",
              selectedRun?.canImportPhase17Review == true else {
            message = "候选审核 bootstrap 工具结果与当前 run/边界不一致"
            return
        }
        await enqueueOrRun { [weak self] in
            guard let self else { return }
            await self.candidateReviewHandoffReadback(handoffProjection)
        }
    }

    private func candidateReviewHandoffReadback(
        _ projection: CandidateReviewHandoffProjection
    ) async {
        clearCandidateReviewWorkflow()
        activePictureReviewWorkflow = .phase17Candidate
        phase18aLiveHandoff = nil
        clearPhase18ABootstrap()
        candidateReviewJob = CandidateReviewJobState(
            phase: .resolveBootstrap,
            runID: projection.runID,
            manifestSHA256: projection.manifestSHA256,
            modelID: capabilities?.localVision?.modelID,
            modelRevision: capabilities?.localVision?.modelRevision,
            message: "正在 canonical 回读候选审核 handoff",
            startedAt: Date()
        )
        await perform {
            guard self.selectedRunID == projection.runID,
                  self.selectedRun?.canImportPhase17Review == true else {
                self.failCandidateReviewWorkflow("候选审核 canonical 回读前 run 已切换")
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let response = try await client.request(
                "build_candidate_review_bootstrap_handoff",
                params: self.commonParams(["run_id": .string(projection.runID)]),
                as: CandidateReviewHandoffResponse.self
            )
            let directive = try CandidateReviewDirective(handoff: response.handoff)
            guard directive.stage == .bootstrap,
                  directive.runID == projection.runID,
                  directive.manifestSHA256 == projection.manifestSHA256,
                  directive.planID == projection.planID,
                  response.summary.runID == projection.runID,
                  response.summary.canImportPhase17Review,
                  response.summary.manifestSHA256 == projection.manifestSHA256 else {
                self.failCandidateReviewWorkflow("候选审核 tool_result 与 canonical Bridge 回读不一致")
                return
            }
            guard self.updateSelectedRun(response.summary) else { return }
            self.candidateReviewDirective = directive
            self.candidateReviewJob.message = "候选审核 bootstrap handoff 已就绪；在对话中继续执行"
            try await self.reload(client: client)
        }
    }

    private func handleBuildPhase18ABootstrapHandoffFinished(
        projection: MontageRunProjection?,
        handoffProjection: Phase18ABootstrapHandoffProjection?
    ) async {
        guard projection == nil else {
            message = "Phase18A bootstrap 工具不应携带 run 投影，未加载 handoff"
            return
        }
        guard let handoffProjection, handoffProjection.passesValidation else {
            message = "Phase18A bootstrap 工具缺少合法身份投影"
            return
        }
        guard selectedRunID == handoffProjection.runID,
              selectedRun?.executionContext == "production",
              selectedRun?.canPreparePhase18ADryRun == true else {
            message = "Phase18A bootstrap 工具结果与当前 run/边界不一致"
            return
        }
        await enqueueOrRun { [weak self] in
            guard let self else { return }
            await self.phase18ABootstrapHandoffReadback(handoffProjection)
        }
    }

    private func phase18ABootstrapHandoffReadback(
        _ projection: Phase18ABootstrapHandoffProjection
    ) async {
        await perform {
            guard self.selectedRunID == projection.runID,
                  self.selectedRun?.canPreparePhase18ADryRun == true else {
                self.message = "Phase18A bootstrap canonical 回读前 run 已切换"
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request(
                "build_phase18a_bootstrap_handoff",
                params: self.commonParams(["run_id": .string(projection.runID)]),
                as: Phase18ABootstrapHandoffResponse.self
            )
            guard self.selectedRunID == projection.runID,
                  result.handoff.runID == projection.runID,
                  result.handoff.manifestSHA256 == projection.manifestSHA256,
                  result.handoff.planID == projection.planID,
                  result.summary.runID == projection.runID,
                  result.summary.canPreparePhase18ADryRun,
                  result.summary.manifestSHA256 == projection.manifestSHA256 else {
                self.clearPhase18ABootstrap()
                self.message = "Phase18A bootstrap tool_result 与 canonical Bridge 回读不一致"
                return
            }
            guard self.updateSelectedRun(result.summary) else { return }
            self.phase18aBootstrapPreflight = nil
            self.phase18aBootstrapDirective = .bootstrap(result.handoff)
            try await self.reload(client: client)
        }
    }

    /// exact build-handoff 工具只提供 untrusted 三字段提示。真正进入 runtime
    /// 的完整 request_steps 必须由 App 再次调用 canonical Bridge 读取并匹配。
    private func handleBuildPhase18ALiveHandoffFinished(
        projection: MontageRunProjection?,
        handoffProjection: Phase18ALiveHandoffProjection?
    ) async {
        guard projection == nil else {
            message = "Phase18A handoff 工具不应携带 run 投影，未加载执行 handoff"
            return
        }
        guard let handoffProjection, handoffProjection.passesValidation else {
            message = "Phase18A handoff 工具缺少合法身份投影，未加载执行 handoff"
            return
        }
        guard selectedRunID == handoffProjection.runID,
              selectedRun?.canBuildPhase18ALiveHandoff == true else {
            message = "Phase18A handoff 工具结果与当前选中 run/边界不一致，未加载执行 handoff"
            return
        }
        await enqueueOrRun { [weak self] in
            guard let self else { return }
            await self.phase18ALiveHandoffReadback(handoffProjection)
        }
    }

    private func phase18ALiveHandoffReadback(_ projection: Phase18ALiveHandoffProjection) async {
        await perform {
            guard self.selectedRunID == projection.runID,
                  self.selectedRun?.canBuildPhase18ALiveHandoff == true else {
                self.message = "Phase18A canonical handoff 回读前 run 已切换，结果已丢弃"
                return
            }
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let result = try await client.request(
                "build_phase18a_live_handoff",
                params: self.commonParams(["run_id": .string(projection.runID)]),
                as: Phase18ALiveHandoffResponse.self
            )
            guard self.selectedRunID == projection.runID,
                  Self.phase18ALiveHandoffProjectionMatches(
                    response: result,
                    projection: projection
                  ) else {
                self.phase18aLiveHandoff = nil
                self.message = "Phase18A handoff tool_result 与 canonical Bridge 回读不一致，执行守卫保持关闭"
                return
            }
            guard self.updateSelectedRun(result.summary) else {
                self.phase18aLiveHandoff = nil
                return
            }
            self.phase18aLiveHandoff = result.handoff
            try await self.reload(client: client)
        }
    }

    nonisolated static func phase18ALiveHandoffProjectionMatches(
        response: Phase18ALiveHandoffResponse,
        projection: Phase18ALiveHandoffProjection
    ) -> Bool {
        response.handoff.runID == projection.runID
            && response.handoff.manifestSHA256 == projection.manifestSHA256
            && response.handoff.resolveExecutionRequestSHA256 == projection.resolveExecutionRequestSHA256
            && response.summary.runID == projection.runID
            && response.summary.canBuildPhase18ALiveHandoff
            && response.summary.phase18aLiveStatus?.manifestSHA256 == projection.manifestSHA256
            && response.summary.phase18aLiveStatus?.requestSHA256 == projection.resolveExecutionRequestSHA256
    }

    /// 带 projection 的 canonical readback：只读 list + inspect，精确一致才 commit。
    private func projectionReadback(_ projection: MontageRunProjection) async {
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            try await self.reload(client: client)
            let summary = try await client.request("inspect_run", params: self.commonParams(["run_id": .string(projection.runID)]), as: RunSummary.self)
            guard Self.shouldCommitAgentReadback(requestedRunID: projection.runID, currentSelectedRunID: self.selectedRunID, responseRunID: summary.runID) else {
                self.message = "Agent readback 完成但已切换运行或返回运行不一致，结果已丢弃，未写入任何运行状态"
                return
            }
            guard Self.agentProjectionMatches(summary: summary, projection: projection) else {
                self.selectedRunID = nil
                self.selectedRun = nil
                self.orchestrationStore.clearRun()
                self.message = "Agent readback 与 canonical Bridge 状态不一致，已 fail closed 清空选中与 gate"
                return
            }
            self.updateSelectedRun(summary)
        }
    }

    /// exact commit 工具的 canonical 审片 readback 入口。只消费
    /// referenceReviewProjection；全部前置条件（无 run 投影、投影合法、当前
    /// 模式 remake/hybrid、参考视频为合法绝对路径、token 生成成功）满足后，
    /// 经现有 FIFO/enqueueOrRun 调 Bridge internal inspect_reference_frame_review
    /// （只传 untrusted 投影的 mechanical_analysis_path / reference_frame_review_path，
    /// roots 由 commonParams 注入）。任何失败一律 fail closed：清除 candidate
    /// readback 并给有界 message；绝不更新 selectedRun/runs/gate/engine health/
    /// timeline/delivery，绝不调用 Engine/Resolve。
    private func handleCommitReferenceFrameReviewFinished(projection: MontageRunProjection?, referenceReviewProjection: ReferenceReviewProjection?) async {
        guard projection == nil else {
            clearReferenceReviewReadback()
            message = "strict frame review commit 不应携带 run 投影，已 fail closed 清除审片状态"
            return
        }
        guard let reviewProjection = referenceReviewProjection, reviewProjection.passesValidation else {
            clearReferenceReviewReadback()
            message = "strict frame review commit 回调缺少合法收据投影，已 fail closed 清除审片状态"
            return
        }
        guard orchestrationStore.state.mode == .remake || orchestrationStore.state.mode == .hybrid else {
            clearReferenceReviewReadback()
            message = "strict frame review commit 要求当前模式为 remake/hybrid，已 fail closed 清除审片状态"
            return
        }
        let referencePath = orchestrationStore.state.referenceVideoPath
        guard MontageContextSnapshot.isAbsoluteFilePath(referencePath) else {
            clearReferenceReviewReadback()
            message = "strict frame review commit 要求当前参考视频为合法绝对路径，已 fail closed 清除审片状态"
            return
        }
        guard let token = Self.referenceReviewRequestToken(
            workspaceRoot: configuration.workspaceRoot,
            runRoot: configuration.runRoot,
            mode: orchestrationStore.state.mode.rawValue,
            referenceVideoPath: referencePath,
            projection: reviewProjection
        ) else {
            clearReferenceReviewReadback()
            message = "strict frame review commit 绑定 token 生成失败，已 fail closed 清除审片状态"
            return
        }
        // 新 candidate 取代旧 readback；token 绑定请求时的完整上下文。
        clearReferenceReviewReadback()
        activeReferenceReviewToken = token
        await enqueueOrRun { [weak self] in
            guard let self else { return }
            await self.referenceReviewReadback(projection: reviewProjection, token: token)
        }
    }

    /// canonical 审片 readback：Bridge internal inspect_reference_frame_review
    /// 返回后重读当前状态（token 重新生成比对），canonical 必须 passesValidation、
    /// 与 untrusted 投影 14 字段精确一致、reference_source_path 与当前
    /// Store.referenceVideoPath 精确一致；当前 referenceAnalysis 存在时还必须
    /// 机械路径/SHA、source SHA、shot/frame count 精确一致且 isMechanicalOnly。
    /// 全部匹配才发布 referenceReviewReadback。
    private func referenceReviewReadback(projection: ReferenceReviewProjection, token: String) async {
        guard isCurrentReferenceReviewRequest(token: token, projection: projection) else {
            invalidateReferenceReviewReadback()
            message = "strict frame review 审片请求已失效（工作区/模式/参考素材已切换或被新请求取代），结果已丢弃"
            return
        }
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            let readback = try await client.request(
                "inspect_reference_frame_review",
                params: self.commonParams([
                    "mechanical_analysis_path": .string(projection.mechanicalAnalysisPath),
                    "reference_frame_review_path": .string(projection.referenceFrameReviewPath),
                ]),
                as: ReferenceReviewReadback.self
            )
            guard self.isCurrentReferenceReviewRequest(token: token, projection: projection) else {
                self.invalidateReferenceReviewReadback()
                self.message = "strict frame review 审片读取完成但工作区/模式/参考素材已切换，结果已丢弃"
                return
            }
            guard readback.passesValidation else {
                self.invalidateReferenceReviewReadback()
                self.message = "Bridge 审片 readback 校验失败（schema/gate_scope/标签/路径/SHA/counts/shots 不一致），已 fail closed 清除审片状态"
                return
            }
            guard Self.referenceReviewProjectionMatches(readback: readback, projection: projection) else {
                self.invalidateReferenceReviewReadback()
                self.message = "审片 readback 与 commit 收据投影不一致，已 fail closed 清除审片状态"
                return
            }
            guard readback.referenceSourcePath == self.orchestrationStore.state.referenceVideoPath else {
                self.invalidateReferenceReviewReadback()
                self.message = "审片 readback 的参考素材与当前参考视频不一致，已 fail closed 清除审片状态"
                return
            }
            if let analysis = self.referenceAnalysis {
                guard analysis.isMechanicalOnly,
                      analysis.mechanicalAnalysisPath == readback.mechanicalAnalysisPath,
                      analysis.mechanicalAnalysisSHA256 == readback.mechanicalAnalysisSHA256,
                      analysis.referenceFileSHA256 == readback.referenceFileSHA256,
                      analysis.shotCount == readback.shotCount,
                      analysis.frameCount == readback.frameCount else {
                    self.invalidateReferenceReviewReadback()
                    self.message = "审片 readback 与当前参考视频机械分析不一致，已 fail closed 清除审片状态"
                    return
                }
            }
            self.referenceReviewReadback = readback
            self.message = "参考视频审片 readback 校验通过（\(readback.shotCount) shots / \(readback.frameCount) frames）"
        }
    }

    /// 审片请求 token 现况校验：active token 必须仍是本请求 token，且当前
    /// workspace/runRoot/mode/参考视频路径与请求时绑定一致（防迟到/切换落地）。
    private func isCurrentReferenceReviewRequest(token: String, projection: ReferenceReviewProjection) -> Bool {
        guard activeReferenceReviewToken == token else { return false }
        guard orchestrationStore.state.mode == .remake || orchestrationStore.state.mode == .hybrid else { return false }
        guard MontageContextSnapshot.isAbsoluteFilePath(orchestrationStore.state.referenceVideoPath) else { return false }
        guard let current = Self.referenceReviewRequestToken(
            workspaceRoot: configuration.workspaceRoot,
            runRoot: configuration.runRoot,
            mode: orchestrationStore.state.mode.rawValue,
            referenceVideoPath: orchestrationStore.state.referenceVideoPath,
            projection: projection
        ) else { return false }
        return current == token
    }

    /// 显式作废已发布/候选的 canonical 审片 readback 及其请求 token。ContentView
    /// 将在 mode/reference 变更时调用；AppModel 内部在 workspace/run 切换、
    /// 机械分析重新开始/清空时同步调用。
    func clearReferenceReviewReadback() {
        referenceReviewReadback = nil
        activeReferenceReviewToken = nil
    }

    /// 内部 fail-closed：只清除已发布/候选 readback，保留 active token 供排队
    /// 中的后续请求继续匹配（旧失败不得清掉新请求的 token）。
    private func invalidateReferenceReviewReadback() {
        referenceReviewReadback = nil
    }

    /// 无 projection 的只读 reload（list_runs）；不选择 run、不触碰 Engine 健康。
    @discardableResult
    private func readOnlyReload() async -> Bool {
        await perform {
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            try await self.reload(client: client)
        }
    }

    func clearPhase17Preview() {
        phase17ReviewWorkbench = nil
        phase17ReviewPreviewPath = nil
        candidateReviewPlan = nil
    }

    func clearPhase21EPreviews() {
        phase18B1Preview = nil
        phase18B1PreviewPath = nil
        phase18B2Preview = nil
        phase18B2PreviewPath = nil
        deliveryPreview = nil
        deliveryPreviewPath = nil
    }

    func clearPhase18ABootstrap() {
        phase18aBootstrapDirective = nil
        phase18aBootstrapPreflight = nil
    }

    /// Discover recommendations are ephemeral and must never be persisted.
    /// Clearing also invalidates any in-flight list request so its response
    /// cannot commit after the mode/profile/source context changed.
    func clearDiscoverRecommendations() {
        discoverDirections = []
        discoverInventorySHA = nil
        discoverInventorySource = nil
        activeDiscoverRequestToken = nil
    }

    /// Reference 机械分析是 ephemeral UI 状态，绝不写入 UserDefaults。清空
    /// 同时使 in-flight 请求 token 失效，晚到的响应不得 commit。
    func clearReferenceAnalysis() {
        invalidateReferenceVisionJob()
        referenceAnalysis = nil
        activeReferenceAnalysisToken = nil
        clearReferenceReviewReadback()
    }

    private func reload(client: BridgeClient) async throws {
        let result = try await client.request("list_runs", params: commonParams(), as: RunListResult.self)
        runs = result.runs
    }

    /// Await a bounded local operation without replaying it or owning its cancellation.
    /// Canonical readbacks may select a newly created child while the queue drains.
    func waitForOpenMontageReadbacks(timeout: Duration = .seconds(600)) async -> Bool {
        let snapshot = configuration
        let readbackGeneration = openMontageReadbackGeneration
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        while isBusy || isDrainingAgentReadbacks {
            guard configuration == snapshot, openMontageReadbackGeneration == readbackGeneration,
                  clock.now < deadline, !Task.isCancelled else { return false }
            do { try await clock.sleep(until: min(deadline, clock.now.advanced(by: .milliseconds(50)))) }
            catch { return false }
        }
        return configuration == snapshot && openMontageReadbackGeneration == readbackGeneration && !Task.isCancelled
    }

    /// Permissions await canonical readback, never the model's result claim.
    func refreshOpenMontageForAgentAdmission() async -> Bool {
        let snapshot = configuration
        guard await waitForOpenMontageReadbacks(), configuration == snapshot else { return false }
        let parent = currentOpenMontageJob
        let selectionGeneration = openMontageSelectionGeneration
        await refreshOpenMontageJobs()
        guard configuration == snapshot, openMontageJobsReadback == .ready, !Task.isCancelled else { return false }
        // A tool result can reach its next permission hook before the chat event callback.
        // Follow only a newly observed successful parent relation, never an input-supplied path.
        if let parent, selectionGeneration == openMontageSelectionGeneration,
           let updated = openMontageJobs.first(where: { $0.id == parent.id }) {
            if parent.sourceColorChildPlanPath != updated.sourceColorChildPlanPath ||
               parent.sourceColorExecutionStatus != updated.sourceColorExecutionStatus {
                selectCanonicalOpenMontageChild(parentID: parent.id, tool: .executeOpenMontageSourceColor)
            }
            if parent.styledJobID != updated.styledJobID || parent.styleExecutionStatus != updated.styleExecutionStatus {
                selectCanonicalOpenMontageChild(parentID: parent.id, tool: .executeOpenMontageStyle)
            }
            if parent.captureContinuationState != updated.captureContinuationState ||
               parent.captureContinuationJobID != updated.captureContinuationJobID {
                selectCanonicalOpenMontageChild(parentID: parent.id, tool: .createCaptureContinuation)
            }
        }
        bindOneSentenceNewJob()
        guard currentOpenMontageJob?.resolveBackend == ResolveConnection.officialBackend else {
            message = "旧连接已停用。历史任务仅供查看；请使用官方连接创建新任务。"
            return false
        }
        // Canonical task selection does not imply that the immutable native host
        // is bound to that task. Never admit work through a stale/unknown session.
        guard let job = currentOpenMontageJob else { return false }
        if let session = oneSentenceSession,
           session.jobID != job.id || session.planPath != job.planPath || session.planSHA != job.planSHA256
            || !session.matchesProductionPreferences(job) {
            message = "一句话制作尚未绑定交付格式匹配的当前计划，本次未提交制作。"
            return false
        }
        let admissionGeneration = openMontageSelectionGeneration
        func stillSelected() -> Bool {
            configuration == snapshot && openMontageSelectionGeneration == admissionGeneration
                && currentOpenMontageJob?.id == job.id
                && currentOpenMontageJob?.planPath == job.planPath
                && currentOpenMontageJob?.planSHA256 == job.planSHA256
                && currentOpenMontageJob?.resolveBackend == job.resolveBackend && !Task.isCancelled
        }
        if job.resolveBackend == ResolveConnection.officialBackend {
            var connection = await resolveConnection(launch: false, job: job)
            if stillSelected(),
               OneSentenceProductionSession.canStartOfficialInitialConnection(connection, configuration: snapshot, job: job),
               var session = oneSentenceSession, session.configuration == snapshot,
               session.intake == MontageProductionDraft(state: orchestrationStore.state),
               session.claimConnection(job: job) {
                oneSentenceSession = session
                connection = await resolveConnection(launch: true, job: job)
            }
            guard stillSelected(),
                  connection?.canAdmitProduction(snapshot, job: job) == true else {
                message = "官方 Resolve 连接或当前任务执行状态尚未核验。请打开 Resolve 本地连接；本次未提交制作。"
                return false
            }
            if let projectID = job.projectID, connection?.projectID != projectID {
                message = "Resolve 当前项目与制作任务不一致。请打开该任务的工作副本后继续。"
                return false
            }
            if let timelineID = job.workingTimelineID, connection?.timelineID != timelineID {
                message = "Resolve 当前时间线与制作任务不一致。请打开该任务的工作副本后继续。"
                return false
            }
            return true
        }
        return false
    }

    func refreshOpenMontageJobsInBackground() {
        let generation = openMontageReadbackGeneration
        Task {
            // A foreground operation may already be using the bridge. Wait for
            // it instead of silently dropping this workspace's first refresh.
            let joinedRead = isBusy && openMontageJobsReadback == .loading
            while isBusy {
                guard generation == openMontageReadbackGeneration else { return }
                do { try await Task.sleep(for: .milliseconds(50)) } catch { return }
            }
            guard generation == openMontageReadbackGeneration else { return }
            if joinedRead || openMontageJobsReadback == .ready { return }
            await refreshSelectedOpenMontageJob()
        }
    }

    func selectOpenMontageHistory(_ id: String?) {
        guard !isBusy else { return }
        if let id { openMontageWorkbenchSelection.select(id, in: openMontageJobs) }
        else { openMontageWorkbenchSelection.reset() }
        if displayedOpenMontageJob?.isHistoryMetadataOnly == true {
            openMontageJobsReadback = .loading
            Task { await refreshSelectedOpenMontageJob() }
        }
    }

    func refreshSelectedOpenMontageJob() async {
        await readOpenMontageJobs(selectedID: openMontageWorkbenchSelection.pinnedJobID ?? "latest")
    }

    func refreshOpenMontageJobs() async {
        await readOpenMontageJobs(selectedID: nil)
    }

    private func readOpenMontageJobs(selectedID: String?) async {
        guard !isBusy else { return }
        let configuration = self.configuration
        let generation = openMontageReadbackGeneration
        let selectionGeneration = openMontageSelectionGeneration
        var params: [String: JSONValue] = ["workspace_root": .string(configuration.workspaceRoot)]
        if let selectedID { params["selected_job_id"] = .string(selectedID) }
        openMontageJobsReadback = .loading
        await perform {
            do {
                let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
                let result = try await client.request("list_openmontage_jobs",
                    params: params, as: OpenMontageJobList.self)
                guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
                if selectedID != nil && self.openMontageSelectionGeneration != selectionGeneration {
                    self.openMontageJobsReadback = .notLoaded
                    self.refreshOpenMontageJobsInBackground()
                    return
                }
                self.nativeWritePending = result.nativeWritePending
                self.openMontageJobs = result.jobs
            } catch {
                guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
                self.openMontageJobsReadback = .failed(error.localizedDescription)
                throw error
            }
        }
    }

    func readOpenMontageHistory() async throws -> MontageHistoryList {
        let snapshot = configuration
        let generation = openMontageReadbackGeneration
        let client = BridgeClient(configuration: snapshot, bridgePath: bridgePath)
        let result = try await client.request("list_openmontage_history",
            params: ["workspace_root": .string(snapshot.workspaceRoot)], as: MontageHistoryList.self)
        guard configuration == snapshot, openMontageReadbackGeneration == generation else {
            throw MontageInstallationError.invalid("配置已改变，请重新读取历史")
        }
        return result
    }

    func prepareOpenMontageHistory(_ project: MontageHistoryProject, workspace: String, native: Bool = false) async -> Bool {
        guard !isBusy, project.preparationAvailable, workspace == configuration.workspaceRoot,
              !native || project.nativePreparationAvailable,
              let revision = project.revision else { return false }
        let snapshot = configuration
        let generation = openMontageReadbackGeneration
        let selected = currentOpenMontageJob?.id
        return await perform {
            let client = BridgeClient(configuration: snapshot, bridgePath: self.bridgePath)
            let preparation = try await client.request(native ? "recover_openmontage_native_history" : "recover_openmontage_history",
                params: ["workspace_root": .string(workspace), "job_id": .string(project.jobID), "revision": .string(revision)],
                as: MontageHistoryPreparation.self, timeout: 600)
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration == snapshot, self.openMontageReadbackGeneration == generation else {
                throw MontageInstallationError.invalid("配置已改变，新计划保留在原目标工作区；请在那里重新读取")
            }
            guard let recovered = result.jobs.first(where: { preparation.matches($0) }) else {
                throw MontageInstallationError.invalid("新计划未规范读回；原归档保留，请检查任务与回执，不自动重试")
            }
            let selectionUnchanged = self.currentOpenMontageJob?.id == selected
            self.openMontageJobs = result.jobs
            if selectionUnchanged { self.openMontageWorkbenchSelection.select(recovered.id, in: result.jobs) }
        }
    }

    func prepareOpenMontageProject(path: String) async {
        guard !isBusy else { return }
        await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            _ = try await client.request("prepare_openmontage_edit",
                params: ["workspace_root": .string(workspace), "project_path": .string(path)],
                as: JSONValue.self, timeout: 600)
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
        }
    }

    func executeOpenMontageJob(_ job: OpenMontageJob) async {
        guard !isBusy, job.canExecute || job.canRecoverNative, openMontageJobs.contains(job) else { return }
        await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            do {
                var params: [String: JSONValue] = ["workspace_root": .string(workspace), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256)]
                if job.canRecoverNative, let path = job.nativeRecoveryReceiptPath, let sha = job.nativeRecoveryPreparationSHA256 {
                    params["preparation_path"] = .string(path)
                    params["preparation_sha256"] = .string(sha)
                }
                _ = try await client.request(job.canRecoverNative ? "execute_openmontage_native_recovery" : "execute_openmontage_edit",
                    params: params, as: JSONValue.self, timeout: 900)
            } catch {
                // A failed call can leave a recoverable Resolve project. Read it back,
                // without automatically repeating live edits.
                let result = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
                if self.configuration.workspaceRoot == workspace { self.openMontageJobs = result.jobs }
                throw error
            }
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
        }
    }

    @discardableResult
    func reconcileOpenMontageMusic(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, !isPreparingRuntime, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, openMontageJobs.contains(job), job.canReconcileMusic else { return false }
        let configuration = self.configuration
        let generation = openMontageReadbackGeneration, selection = openMontageSelectionGeneration
        var confirmed = false
        await perform {
            @MainActor func stillCurrent() -> Bool {
                self.configuration == configuration && self.openMontageReadbackGeneration == generation &&
                self.openMontageSelectionGeneration == selection && self.currentOpenMontageJob == job
            }
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            var operationError: Error?
            do {
                _ = try await client.request("reconcile_openmontage_music", params: [
                    "workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256)], as: JSONValue.self, timeout: 1100)
            } catch { operationError = error }
            guard stillCurrent() else { return }
            // A slow or failed readback never submits the recovery command again.
            let list: OpenMontageJobList
            do {
                list = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self, timeout: 300)
            } catch {
                guard stillCurrent() else { return }
                self.openMontageJobsReadback = .failed(error.localizedDescription)
                throw error
            }
            guard stillCurrent() else { return }
            self.openMontageJobs = list.jobs
            self.nativeWritePending = list.nativeWritePending
            if let operationError { throw operationError }
            guard let updated = list.jobs.first(where: { $0.id == job.id && $0.planPath == job.planPath &&
                $0.planSHA256 == job.planSHA256 }), updated.musicReconciliationState == "completed",
                updated.musicApplyStatus == "soundtrack_applied_pending_listening_render", list.nativeWritePending == false else {
                self.openMontageJobsReadback = .failed("恢复完成状态尚未规范核实，请刷新查看。")
                throw NSError(domain: "MontageAgent", code: 1,
                    userInfo: [NSLocalizedDescriptionKey: "恢复记录尚未完成规范核对；请刷新查看，不要重复导入配乐。"])
            }
            confirmed = true
        }
        return confirmed
    }

    @discardableResult
    func reconcileOpenMontageDeliverySettings(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, !isPreparingRuntime, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, openMontageJobs.contains(job), job.canReconcileDeliverySettings else { return false }
        let configuration = self.configuration
        let generation = openMontageReadbackGeneration, selection = openMontageSelectionGeneration
        var confirmed = false
        await perform {
            @MainActor func stillCurrent() -> Bool {
                self.configuration == configuration && self.openMontageReadbackGeneration == generation &&
                self.openMontageSelectionGeneration == selection && self.currentOpenMontageJob == job
            }
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            var operationError: Error?
            do {
                _ = try await client.request("reconcile_openmontage_delivery_settings", params: [
                    "workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256)], as: JSONValue.self, timeout: 1100)
            } catch { operationError = error }
            guard stillCurrent() else { return }
            // A slow or failed readback never submits the recovery command again.
            let list: OpenMontageJobList
            do {
                list = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self, timeout: 300)
            } catch {
                guard stillCurrent() else { return }
                self.openMontageJobsReadback = .failed(error.localizedDescription)
                throw error
            }
            guard stillCurrent() else { return }
            self.openMontageJobs = list.jobs
            self.nativeWritePending = list.nativeWritePending
            if let operationError { throw operationError }
            guard let updated = list.jobs.first(where: { $0.id == job.id && $0.planPath == job.planPath &&
                $0.planSHA256 == job.planSHA256 }), updated.finalStatus == nil, updated.canRenderFinal, list.nativeWritePending == false else {
                self.openMontageJobsReadback = .failed("恢复完成状态尚未规范核实，请刷新查看。")
                throw NSError(domain: "MontageAgent", code: 1,
                    userInfo: [NSLocalizedDescriptionKey: "恢复记录尚未完成规范核对；请刷新查看，不要重复提交原导出。"])
            }
            confirmed = true
        }
        return confirmed
    }

    @discardableResult
    func reconcileOpenMontageDeliveryStart(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, !isPreparingRuntime, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, openMontageJobs.contains(job), job.canReconcileDeliveryStart else { return false }
        let configuration = self.configuration
        let generation = openMontageReadbackGeneration, selection = openMontageSelectionGeneration
        var confirmed = false
        await perform {
            @MainActor func stillCurrent() -> Bool {
                self.configuration == configuration && self.openMontageReadbackGeneration == generation &&
                self.openMontageSelectionGeneration == selection && self.currentOpenMontageJob == job
            }
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            var operationError: Error?
            do {
                _ = try await client.request("reconcile_openmontage_delivery_start", params: [
                    "workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256)], as: JSONValue.self, timeout: 1100)
            } catch { operationError = error }
            guard stillCurrent() else { return }
            // A slow or failed readback never submits the recovery command again.
            let list: OpenMontageJobList
            do {
                list = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self, timeout: 300)
            } catch {
                guard stillCurrent() else { return }
                self.openMontageJobsReadback = .failed(error.localizedDescription)
                throw error
            }
            guard stillCurrent() else { return }
            self.openMontageJobs = list.jobs
            self.nativeWritePending = list.nativeWritePending
            if let operationError { throw operationError }
            guard let updated = list.jobs.first(where: { $0.id == job.id && $0.planPath == job.planPath &&
                $0.planSHA256 == job.planSHA256 }), updated.finalStatus == nil, updated.canRenderFinal, list.nativeWritePending == false else {
                self.openMontageJobsReadback = .failed("恢复完成状态尚未规范核实，请刷新查看。")
                throw NSError(domain: "MontageAgent", code: 1,
                    userInfo: [NSLocalizedDescriptionKey: "恢复记录尚未完成规范核对；请刷新查看，不要重复启动原队列任务。"])
            }
            confirmed = true
        }
        return confirmed
    }

    @discardableResult
    func reconcileOpenMontageCompletedDelivery(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, !isPreparingRuntime, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, openMontageJobs.contains(job), job.canReconcileCompletedDelivery else { return false }
        let configuration = self.configuration
        let generation = openMontageReadbackGeneration, selection = openMontageSelectionGeneration
        var confirmed = false
        await perform {
            @MainActor func stillCurrent() -> Bool {
                self.configuration == configuration && self.openMontageReadbackGeneration == generation &&
                self.openMontageSelectionGeneration == selection && self.currentOpenMontageJob == job
            }
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            var operationError: Error?
            do {
                _ = try await client.request("reconcile_openmontage_completed_delivery", params: [
                    "workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256)], as: JSONValue.self, timeout: 1100)
            } catch { operationError = error }
            guard stillCurrent() else { return }
            // A slow or failed readback never submits the recovery command again.
            let list: OpenMontageJobList
            do {
                list = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self)
            } catch {
                guard stillCurrent() else { return }
                self.openMontageJobsReadback = .failed(error.localizedDescription)
                throw error
            }
            guard stillCurrent() else { return }
            self.openMontageJobs = list.jobs
            self.nativeWritePending = list.nativeWritePending
            if let operationError { throw operationError }
            guard let updated = list.jobs.first(where: { $0.id == job.id && $0.planPath == job.planPath &&
                $0.planSHA256 == job.planSHA256 }), updated.finalStatus == "rendered_pending_review", updated.canConfirmFinal, list.nativeWritePending == false else {
                self.openMontageJobsReadback = .failed("恢复完成状态尚未规范核实，请刷新查看。")
                throw NSError(domain: "MontageAgent", code: 1,
                    userInfo: [NSLocalizedDescriptionKey: "恢复记录尚未完成规范核对；请刷新查看，不要重复恢复或启动原队列任务。"])
            }
            confirmed = true
        }
        return confirmed
    }

    @discardableResult
    func createOpenMontageCaptureContinuation(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, !isPreparingRuntime, openMontageJobsReadback == .ready,
              nativeWritePending == false, currentOpenMontageJob == job,
              openMontageJobs.contains(job), job.isOfficialResolve,
              ["required", "published"].contains(job.captureContinuationState ?? "") else { return false }
        let configuration = self.configuration
        let readbackGeneration = openMontageReadbackGeneration
        let selectionGeneration = openMontageSelectionGeneration
        var selected = false
        await perform {
            @MainActor func stillCurrent() -> Bool {
                self.configuration == configuration && self.openMontageReadbackGeneration == readbackGeneration &&
                self.openMontageSelectionGeneration == selectionGeneration && self.currentOpenMontageJob == job
            }
            do {
                let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
                let result = try await client.request("create_openmontage_capture_continuation",
                    params: ["workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                             "plan_sha256": .string(job.planSHA256)], as: CaptureContinuationResult.self, timeout: 120)
                guard stillCurrent() else { return }
                let expectedPath = URL(fileURLWithPath: job.planPath).deletingLastPathComponent().deletingLastPathComponent()
                    .appendingPathComponent(result.jobID).appendingPathComponent("assembly-plan.json").path
                guard result.status == "independent_capture_continuation_ready", result.sourceJobID == job.id,
                      result.jobID != job.id, result.jobID.range(of: "^openmontage-app-[0-9a-f]{32}$", options: .regularExpression) != nil,
                      result.planPath == expectedPath, result.planSHA256 == job.planSHA256,
                      result.nativeOperations == 0, !result.oldCaptureRetryAllowed, !result.pictureApproved, !result.finalFilm else {
                    throw NSError(domain: "MontageAgent", code: 1,
                        userInfo: [NSLocalizedDescriptionKey: "续接任务回执与当前任务不一致；没有继续画面操作。"])
                }
                let list = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self, timeout: 120)
                guard stillCurrent() else { return }
                let matches = list.jobs.filter { $0.id == result.jobID && $0.planPath == result.planPath &&
                    $0.planSHA256 == result.planSHA256 && $0.captureContinuationSourceJobID == job.id && $0.isOfficialResolve }
                guard matches.count == 1, let publishedParent = list.jobs.first(where: { $0.id == job.id }),
                      matches[0].isCaptureContinuation(of:publishedParent), matches[0].projectID == job.projectID,
                      matches[0].workingTimelineID == job.workingTimelineID, matches[0].canInspectPicture else {
                    throw NSError(domain: "MontageAgent", code: 1,
                        userInfo: [NSLocalizedDescriptionKey: "尚未读到完整的独立续接任务；原任务记录保留。"])
                }
                self.openMontageJobs = list.jobs
                self.nativeWritePending = list.nativeWritePending
                self.openMontageWorkbenchSelection.select(result.jobID, in: self.openMontageJobs)
                self.oneSentenceSession?.followCanonicalChild(parent:publishedParent,child:matches[0])
                selected = true
            } catch {
                guard stillCurrent() else { return }
                throw error
            }
        }
        return selected
    }

    /// A chain is valid only for the original selection and workspace.
    /// Every operation still uses the ordinary guarded AppModel entry point.
    func advanceOpenMontageProduction(_ displayed: OpenMontageJob, allowFlash: Bool, sentenceSessionID: UUID? = nil,
                                      creativeTexture: OpenMontageTexture = .none)
        async -> (OpenMontageJob, OpenMontageContinuationStep)? {
        func eligibleSession() -> Bool {
            guard let sentenceSessionID else { return !isRunningOneSentence }
            guard isRunningOneSentence, let session = oneSentenceSession, session.id == sentenceSessionID,
                  session.claimedProductionWorkbench, session.jobID == displayed.id,
                  session.planPath == displayed.planPath, session.planSHA == displayed.planSHA256,
                  session.configuration == self.configuration,
                  MontageProductionDraft(state: orchestrationStore.state) == session.intake else { return false }
            return true
        }
        guard !isBusy, !isPreparingRuntime, eligibleSession(), !isPreparingOneSentence,
              currentOpenMontageJob == displayed else { return nil }
        if creativeTexture != .none {
            guard sentenceSessionID == nil, !displayed.requestsDolbyVision,
                  OpenMontageProductionFlow(job: displayed, readback: openMontageJobsReadback).action == .prepareCreativeFinishing
            else { return nil }
        }
        if sentenceSessionID == nil, oneSentenceSession?.jobID == displayed.id {
            // An explicit workbench continue takes over this paused task.
            // Its chat session must not dispatch another action on readback.
            cancelOneSentenceProduction()
        }
        let configuration = self.configuration
        var selection = openMontageSelectionGeneration
        var target = displayed
        var approvedCapture = allowFlash ? (displayed.requestsDolbyVision
            ? displayed.hdrCreativeReceiptPath ?? displayed.hdrManagedReviewReceiptPath ?? displayed.frameCaptureReceipt
            : displayed.frameCaptureReceipt) : nil
        func current() -> OpenMontageJob? {
            guard !Task.isCancelled, eligibleSession(), !isPreparingOneSentence,
                  self.configuration == configuration,
                  selection == openMontageSelectionGeneration, let job = currentOpenMontageJob,
                  job.id == target.id, job.planPath == target.planPath,
                  job.planSHA256 == target.planSHA256,
                  sentenceSessionID == nil || job.id == displayed.id && job.planPath == displayed.planPath
                    && job.planSHA256 == displayed.planSHA256 else { return nil }
            return job
        }
        var visited = Set<OpenMontageProductionAction>()
        var pictureSent = false
        var pictureAdopted = false
        var musicChosen = false
        var failed = false
        while let job = current() {
            let step = OpenMontageContinuationStep.next(job: job, readback: openMontageJobsReadback,
                nativePending: nativeWritePending, approvedCapture: approvedCapture, alwaysAllowFlash: allowsPictureUploads(for: job))
            // A failing command may publish a recoverable receipt. Only a new
            // narrowly scoped reconciliation may advance from that receipt.
            if failed {
                switch step {
                case .run(.reconcileMusic), .run(.reconcileCompletedDelivery), .run(.reconcileHDRPQReview),
                     .run(.reconcileDeliverySettings), .run(.reconcileDeliveryStart),
                     .run(.recoverFinalPublication), .run(.resumePartialColor), .run(.openColorCopy): break
                case .present(.reviewPicture), .present(.playFinal), .present(.playHDRMaster), .present(.inspectRecord),
                     .present(.inspectColorRecovery), .present(.refresh): return (job,step)
                default: return (job,.stop)
                }
            }
            switch step {
            case .run(let action):
                guard visited.insert(action).inserted else { return (job,.stop) }
                switch action {
                case .capturePicture: failed = !(await previewOpenMontageJob(job, render: false))
                case .inspectHDRInputs, .prepareHDRCandidates, .applyHDRCandidates, .renderHDRPQReview, .reconcileHDRPQReview, .reviseHDRPQPeak, .analyzeDolbyVision, .exportHDRMaster:
                    failed = !(await runOpenMontageHDRPreparation(job, action: action))
                    if action == .reconcileHDRPQReview, !failed,
                       current()?.hdrPQReviewStatus == "hdr_pq_ready_job_adopted" {
                        visited.remove(.renderHDRPQReview)
                    }
                case .prepareColorBalance, .applyColorBalance, .reviseBalanceExposure, .reviewColorBalance,
                     .prepareCreativeFinishing, .applyCreativeFinishing, .reviewCreativeFinishing:
                    if job.requestsDolbyVision && [.prepareCreativeFinishing, .applyCreativeFinishing, .reviewCreativeFinishing].contains(action) {
                        let frameReceipt = job.hdrCreativeReceiptPath ?? job.hdrManagedReviewReceiptPath
                        let approved = allowsPictureUploads(for: job) || (frameReceipt != nil && approvedCapture == frameReceipt)
                        failed = !(await runOpenMontageHDRPreparation(job, action: action, cloudImagesApproved: approved))
                    } else {
                        failed = !(await runOpenMontageColorBalance(job, action: action, creativeTexture: creativeTexture))
                    }
                case .openCreativeDelivery:
                    failed = !(await openCreativeDelivery(job))
                    if failed { break }
                    guard let child = currentOpenMontageJob, child.id != job.id else { return (job,.stop) }
                    target = child
                    selection = openMontageSelectionGeneration
                    approvedCapture = nil
                case .normalizeColor, .resumePartialColor, .openColorCopy:
                    if action == .normalizeColor {
                        failed = !(await normalizeOpenMontageColor(job))
                        if failed { break }
                    } else if action == .resumePartialColor {
                        failed = !(await resumeOpenMontagePartialColor(job))
                        if failed { break }
                    }
                    guard self.configuration == configuration, openMontageSelectionGeneration == selection,
                          nativeWritePending == false, let child = selectedOpenMontageColorCopy(parentID: job.id),
                          currentOpenMontageJob?.id == job.id || currentOpenMontageJob?.id == child.id
                    else { return (job,.stop) }
                    openMontageWorkbenchSelection.select(child.id, in: openMontageJobs)
                    target = child
                    selection = openMontageSelectionGeneration
                    failed = false
                    approvedCapture = nil
                    pictureSent = false
                    pictureAdopted = false
                    visited.remove(.capturePicture)
                case .importMusic: failed = !(await applyOpenMontageMusic(job))
                case .renderFinal, .recoverFinalPublication: failed = !(await renderOpenMontageFinal(job))
                case .exportCompact: failed = !(await exportOpenMontageCompact(job))
                case .reconcileMusic: failed = !(await reconcileOpenMontageMusic(job))
                case .reconcileCompletedDelivery: failed = !(await reconcileOpenMontageCompletedDelivery(job))
                case .reconcileDeliverySettings: failed = !(await reconcileOpenMontageDeliverySettings(job))
                case .reconcileDeliveryStart: failed = !(await reconcileOpenMontageDeliveryStart(job))
                case .reinspectFinal: failed = !(await reinspectOpenMontageFinal(job))
                default: return (job,.stop)
                }
            case .checkWithFlash, .restoreFlash:
                guard !pictureSent else { return (job,.stop) }
                pictureSent = true
                failed = !(await inspectOpenMontagePictureAI(job, cloudImagesApproved: step == .checkWithFlash))
            case .adoptFlash:
                guard !pictureAdopted else { return (job,.stop) }
                pictureAdopted = true
                failed = !(await adoptOpenMontagePictureAI(job))
            case .chooseMusic:
                guard !musicChosen else { return (job,.stop) }
                musicChosen = true
                do {
                    if job.finishingIntent?.musicMode == .online {
                        if automaticMusicOffer?.matches(job) == true { return (job, .present(.chooseMusic)) }
                        let moods = ["cinematic ambient", "gentle piano", "warm acoustic", "upbeat indie", "energetic electronic", "documentary ambient"]
                        let mood = job.finishingIntent?.musicMood.flatMap { moods.contains($0) ? $0 : nil } ?? "cinematic ambient"
                        let minimum = max(1, job.durationSeconds + 0.1)
                        guard job.durationSeconds.isFinite, job.durationSeconds > 0, minimum <= 600 else {
                            message = "在线配乐搜索支持不超过 600 秒的曲目。"
                            return (job, .present(.chooseMusic))
                        }
                        message = nil
                        if sentenceSessionID != nil { oneSentenceNotice = "正在在线查找配乐…" }
                        let search = try await searchOpenMontageMusic(job, query: mood, minDuration: minimum, maxDuration: 600)
                        guard let fresh = current(), fresh == job, nativeWritePending == false else { return nil }
                        guard let search, let track = search.automaticChoice(for: job.durationSeconds) else {
                            message = "这次没有找到时长合适的可用曲目。"
                            return (job, .present(.chooseMusic))
                        }
                        automaticMusicOffer = OpenMontageAutomaticMusicOffer(jobID: job.id,
                            plan: OneSentencePreparedPlan(path: job.planPath, sha256: job.planSHA256),
                            searchID: search.searchID, track: track)
                        return (job, .present(.chooseMusic))
                    }
                    let library = try await listOpenMontageMusicLibrary()
                    guard let fresh = current(), fresh == job, !isBusy, nativeWritePending == false else { return nil }
                    guard let track = library?.defaultTrack(for: job.durationSeconds) else {
                        if job.finishingIntent?.musicMode == .local { message = "本地音乐库暂时没有时长合适、许可已登记的曲目。" }
                        return (job,.present(.chooseMusic))
                    }
                    var draft = OpenMontageMusicDraft()
                    draft.selectLibraryTrack(track)
                    failed = !(await prepareOpenMontageMusic(job, draft: draft))
                } catch {
                    guard let job = current() else { return nil }
                    if job.finishingIntent?.musicMode != nil { message = error.localizedDescription }
                    return (job,.present(.chooseMusic))
                }
            case .requestFlash, .present, .stop:
                return (job,step)
            }
        }
        return nil
    }

    private func openCreativeDelivery(_ job: OpenMontageJob) async -> Bool {
        struct Publication: Decodable {
            let status: String
            let jobID: String
            let planPath: String
            let planSHA256: String

            enum CodingKeys: String, CodingKey {
                case status
                case jobID = "job_id"
                case planPath = "plan_path"
                case planSHA256 = "plan_sha256"
            }
        }

        guard !isBusy, nativeWritePending == false, currentOpenMontageJob == job,
              openMontageJobsReadback == .ready, OpenMontageProductionFlow(job: job).action == .openCreativeDelivery
        else { return false }
        let configuration = self.configuration, selection = openMontageSelectionGeneration
        return await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            let publication = try await client.request("publish_openmontage_creative_delivery",
                params: ["workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                         "plan_sha256": .string(job.planSHA256)], as: Publication.self, timeout: 180)
            let list = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self)
            guard self.configuration == configuration, selection == self.openMontageSelectionGeneration,
                  self.currentOpenMontageJob?.id == job.id, !Task.isCancelled,
                  list.nativeWritePending == false, publication.status == "creative_delivery_published",
                  publication.planSHA256 == job.planSHA256, publication.jobID != job.id,
                  let child = list.jobs.first(where: {
                      $0.id == publication.jobID && $0.planPath == publication.planPath &&
                      $0.planSHA256 == job.planSHA256 && $0.isOfficialResolve && $0.supportsOfficialColorDelivery
                  })
            else { throw MontageInstallationError.invalid("未能读回已通过图检的创意调色副本。") }
            _ = try MontageSelectedOpenMontageContext(job: child, workspaceRoot: configuration.workspaceRoot)
            self.openMontageJobs = list.jobs
            self.nativeWritePending = list.nativeWritePending
            self.openMontageWorkbenchSelection.select(child.id, in: list.jobs)
        }
    }

    private func selectedOpenMontageColorCopy(parentID: String) -> OpenMontageJob? {
        guard let parent = openMontageJobs.first(where: { $0.id == parentID }),
              parent.sourceColorExecutionStatus == "source_color_applied_pending_picture_review" || parent.sourceColorResumePhase == "published",
              let path = parent.sourceColorChildPlanPath else { return nil }
        let children = openMontageJobs.filter {
            $0.id != parentID && $0.planPath == path && $0.planSHA256 == parent.planSHA256 &&
                $0.isOfficialResolve && $0.supportsOfficialColorDelivery
        }
        guard children.count == 1,
              (try? MontageSelectedOpenMontageContext(job: children[0], workspaceRoot: configuration.workspaceRoot)) != nil
        else { return nil }
        return children[0]
    }

    private func resumeOpenMontagePartialColor(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, !isPreparingRuntime, nativeWritePending == !job.canResumeAfterColorAuthorityRetired, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, job.canResumePartialColor else { return false }
        let configuration = self.configuration
        let selection = openMontageSelectionGeneration, generation = openMontageReadbackGeneration
        return await perform {
            @MainActor func stillBound() -> Bool {
                self.configuration == configuration && self.openMontageSelectionGeneration == selection &&
                    self.openMontageReadbackGeneration == generation && self.currentOpenMontageJob == job && !Task.isCancelled
            }
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            var operationError: Error?
            do {
                _ = try await client.request("resume_openmontage_source_color", params: [
                    "workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256)], as: JSONValue.self, timeout: 1600)
            } catch { operationError = error }
            guard stillBound() else { throw MontageInstallationError.invalid("调色恢复的任务选择已改变。") }
            let list: OpenMontageJobList
            do {
                list = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self, timeout: 420)
            } catch {
                if stillBound() { self.openMontageJobsReadback = .failed(error.localizedDescription) }
                throw error
            }
            guard stillBound() else { throw MontageInstallationError.invalid("调色恢复的任务选择已改变。") }
            self.openMontageJobs = list.jobs
            self.nativeWritePending = list.nativeWritePending
            guard list.nativeWritePending == false, self.selectedOpenMontageColorCopy(parentID: job.id) != nil else {
                if let operationError { throw operationError }
                throw MontageInstallationError.invalid("恢复副本尚未通过核验，请查看原生操作回执。")
            }
        }
    }

    private func runOpenMontageColorBalance(_ job: OpenMontageJob, action: OpenMontageProductionAction,
                                            creativeTexture: OpenMontageTexture) async -> Bool {
        let mayResumeGain = action == .reviseBalanceExposure && job.canResumeBalanceGain && nativeWritePending != nil
        let mayResumeSave = action == .applyColorBalance && job.canResumeBalanceSave && nativeWritePending != nil
        let mayResumeCreative = action == .applyCreativeFinishing && job.canResumeCreativeApply && nativeWritePending != nil
        guard !isBusy, nativeWritePending == false || mayResumeGain || mayResumeSave || mayResumeCreative,
              currentOpenMontageJob == job,
              openMontageJobsReadback == .ready, OpenMontageProductionFlow(job: job).action == action
        else { return false }
        let configuration = self.configuration, selection = openMontageSelectionGeneration
        return await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath, productionModel: job.pictureProvider)
            var params: [String: JSONValue] = ["workspace_root": .string(configuration.workspaceRoot),
                "plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256)]
            let command: String
            switch action {
            case .applyColorBalance:
                guard let prepared = job.colorBalanceReceiptPath else { return }
                params["prepared_receipt_path"] = .string(prepared)
                command = "apply_openmontage_color_balance"
            case .prepareColorBalance:
                params["cloud_images_approved"] = .bool(true)
                command = "prepare_openmontage_color_balance"
            case .reviseBalanceExposure:
                command = "revise_openmontage_color_balance"
            case .reviewColorBalance:
                params["cloud_images_approved"] = .bool(true)
                command = "review_openmontage_color_balance"
            case .prepareCreativeFinishing:
                if creativeTexture != .none { params["texture_policy"] = .string(creativeTexture.rawValue) }
                command = "prepare_openmontage_creative_finishing"
            case .applyCreativeFinishing:
                command = "apply_openmontage_creative_finishing"
            case .reviewCreativeFinishing:
                params["cloud_images_approved"] = .bool(true)
                command = "review_openmontage_creative_finishing"
            default: return
            }
            var failure: Error?
            do {
                _ = try await client.request(command, params: params, as: JSONValue.self,
                    timeout: action == .prepareColorBalance ? job.pictureAIRequestTimeout() : 1600)
            } catch { failure = error }
            let list = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self)
            guard self.configuration == configuration, selection == self.openMontageSelectionGeneration,
                  self.currentOpenMontageJob?.id == job.id, !Task.isCancelled else { return }
            self.openMontageJobs = list.jobs
            self.nativeWritePending = list.nativeWritePending
            if let failure { throw failure }
            guard list.jobs.contains(where: { fresh in
                guard fresh.id == job.id, fresh.planSHA256 == job.planSHA256 else { return false }
                switch action {
                case .prepareCreativeFinishing:
                    return fresh.creativeFinishingStatus == "creative_prepared" &&
                        (creativeTexture == .none || fresh.creativeTexturePolicy == creativeTexture.rawValue)
                case .applyCreativeFinishing: return fresh.creativeFinishingStatus == "creative_applied_pending_picture_review"
                case .reviewCreativeFinishing:
                    return ["creative_picture_checked", "creative_picture_needs_review"].contains(fresh.creativeFinishingStatus ?? "")
                case .prepareColorBalance: return fresh.colorBalanceStatus == "balance_prepared_pending_native_application"
                default: return ["balance_applied_pending_picture_review", "balance_response_below_threshold",
                                  "balance_response_ready_for_picture_review", "balance_picture_checked_pending_style",
                                  "balance_picture_needs_review"].contains(fresh.colorBalanceExecutionStatus ?? "")
                }
            }) else {
                throw MontageInstallationError.invalid("未能读回该任务的曝光和白平衡匹配方案。")
            }
        }
    }

    private struct ManagedHDRPlanReadback: Decodable {
        let jobID: String
        let planPath: String
        let planSHA256: String
        let canPrepare: Bool?
        let status: String?
        let receiptPath: String?
        let unverifiedCuts: [Int]?
        let workCanApply: Bool?
        let workStatus: String?
        let workReceiptPath: String?
        let reviewStatus: String?
        let reviewReceiptPath: String?
        let reviewPeakExceeded: Bool?
        let peakCanRevise: Bool?
        let creativeStatus: String?
        let creativeReceiptPath: String?
        let creativePeakExceeded: Bool?
        let creativeFilmType: String?
        let dolbyStatus: String?
        let dolbyReceiptPath: String?
        let masterStatus: String?
        let masterOutputPath: String?
        let masterReceiptPath: String?

        enum CodingKeys: String, CodingKey {
            case jobID = "job_id", planPath = "plan_path", planSHA256 = "plan_sha256"
            case canPrepare = "hdr_managed_can_prepare", status = "hdr_managed_status"
            case receiptPath = "hdr_managed_receipt_path", unverifiedCuts = "hdr_managed_unverified_cuts"
            case workCanApply = "hdr_managed_work_can_apply", workStatus = "hdr_managed_work_status"
            case workReceiptPath = "hdr_managed_work_receipt_path"
            case reviewStatus = "hdr_managed_review_status", reviewReceiptPath = "hdr_managed_review_receipt_path"
            case reviewPeakExceeded = "hdr_managed_review_peak_exceeded"
            case peakCanRevise = "hdr_managed_peak_can_revise"
            case creativeStatus = "hdr_creative_status", creativeReceiptPath = "hdr_creative_receipt_path"
            case creativePeakExceeded = "hdr_creative_peak_exceeded"
            case creativeFilmType = "hdr_creative_film_type"
            case dolbyStatus = "hdr_dolby_status", dolbyReceiptPath = "hdr_dolby_receipt_path"
            case masterStatus = "hdr_master_status", masterOutputPath = "hdr_master_output_path", masterReceiptPath = "hdr_master_receipt_path"
        }
    }

    private func runOpenMontageHDRPreparation(_ job: OpenMontageJob, action: OpenMontageProductionAction,
                                              cloudImagesApproved: Bool = false) async -> Bool {
        guard !isBusy, (nativeWritePending == false || action == .reconcileHDRPQReview), openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, OpenMontageProductionFlow(job: job).action == action else { return false }
        let command: String
        switch action {
        case .inspectHDRInputs: command = "inspect_openmontage_source_color"
        case .prepareHDRCandidates: command = "prepare_openmontage_hdr_technical_candidates"
        case .applyHDRCandidates: command = "apply_openmontage_hdr_technical_candidates"
        case .renderHDRPQReview: command = "render_openmontage_hdr_pq_review"
        case .reconcileHDRPQReview: command = "reconcile_openmontage_hdr_pq_queue"
        case .reviseHDRPQPeak: command = "revise_openmontage_hdr_pq_peak"
        case .prepareCreativeFinishing: command = "prepare_openmontage_creative_finishing"
        case .applyCreativeFinishing: command = "apply_openmontage_creative_finishing"
        case .reviewCreativeFinishing: command = "review_openmontage_creative_finishing"
        case .analyzeDolbyVision: command = "analyze_openmontage_hdr_creative_dolby"
        case .exportHDRMaster: command = "export_openmontage_hdr_master"
        default: return false
        }
        let configuration = self.configuration
        let selection = openMontageSelectionGeneration
        return await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath, productionModel: job.pictureProvider)
            let root: [String: JSONValue] = ["workspace_root": .string(configuration.workspaceRoot)]
            let params = root.merging(["plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256)]) { _, new in new }
            var operationError: Error?
            do {
                var request = params
                if action == .prepareCreativeFinishing || action == .reviewCreativeFinishing {
                    request["cloud_images_approved"] = .bool(cloudImagesApproved)
                }
                _ = try await client.request(command, params: request, as: JSONValue.self, timeout: 900)
            } catch { operationError = error }
            if action == .prepareHDRCandidates ||
                (job.hdrManagedReceiptPath != nil && [.applyHDRCandidates, .renderHDRPQReview, .reconcileHDRPQReview,
                    .reviseHDRPQPeak, .prepareCreativeFinishing, .applyCreativeFinishing, .reviewCreativeFinishing, .analyzeDolbyVision, .exportHDRMaster].contains(action)) {
                let state = try await client.request("inspect_openmontage_hdr_managed_plan",
                    params: params, as: ManagedHDRPlanReadback.self)
                guard self.configuration == configuration, self.openMontageSelectionGeneration == selection,
                      self.currentOpenMontageJob?.id == job.id, !Task.isCancelled,
                      state.jobID == job.id, state.planPath == job.planPath, state.planSHA256 == job.planSHA256,
                      let index = self.openMontageJobs.firstIndex(where: {
                        $0.id == job.id && $0.planPath == job.planPath && $0.planSHA256 == job.planSHA256
                      }) else {
                    throw MontageInstallationError.invalid("无法读回当前 Dolby Vision 任务的技术还原准备结果。")
                }
                var updated = self.openMontageJobs[index]
                updated.hdrManagedCanPrepare = state.canPrepare
                updated.hdrManagedStatus = state.status
                updated.hdrManagedReceiptPath = state.receiptPath
                updated.hdrManagedUnverifiedCuts = state.unverifiedCuts
                updated.hdrManagedWorkCanApply = state.workCanApply
                updated.hdrManagedWorkStatus = state.workStatus
                updated.hdrManagedWorkReceiptPath = state.workReceiptPath
                updated.hdrManagedReviewStatus = state.reviewStatus
                updated.hdrManagedReviewReceiptPath = state.reviewReceiptPath
                updated.hdrManagedReviewPeakExceeded = state.reviewPeakExceeded
                updated.hdrManagedPeakCanRevise = state.peakCanRevise
                updated.hdrCreativeStatus = state.creativeStatus
                updated.hdrCreativeReceiptPath = state.creativeReceiptPath
                updated.hdrCreativePeakExceeded = state.creativePeakExceeded
                updated.hdrCreativeFilmType = state.creativeFilmType
                updated.hdrDolbyStatus = state.dolbyStatus
                updated.hdrDolbyReceiptPath = state.dolbyReceiptPath
                updated.hdrMasterStatus = state.masterStatus
                updated.hdrMasterOutputPath = state.masterOutputPath
                updated.hdrMasterReceiptPath = state.masterReceiptPath
                self.openMontageJobs[index] = updated
                if let operationError { throw operationError }
                let verified: Bool
                switch action {
                case .applyHDRCandidates:
                    verified = state.workStatus == "managed_hdr_applied_pending_pq_review" && state.workReceiptPath != nil
                case .renderHDRPQReview, .reviseHDRPQPeak, .reconcileHDRPQReview:
                    verified = state.reviewStatus == "managed_hdr_pq_review_measured" && state.reviewReceiptPath != nil
                case .prepareCreativeFinishing:
                    verified = state.creativeStatus == "hdr_creative_prepared" && state.creativeReceiptPath != nil
                case .applyCreativeFinishing:
                    verified = ["hdr_creative_pq_reviewed", "hdr_creative_picture_review_required"].contains(state.creativeStatus ?? "") && state.creativeReceiptPath != nil
                case .reviewCreativeFinishing:
                    verified = ["hdr_creative_pq_reviewed", "hdr_creative_picture_needs_review"].contains(state.creativeStatus ?? "")
                case .analyzeDolbyVision:
                    verified = state.dolbyStatus == "hdr_dolby_metadata_paired_for_pq_reference" && state.dolbyReceiptPath != nil
                case .exportHDRMaster:
                    verified = state.masterStatus == "hdr_master_pending_playback" && state.masterOutputPath != nil && state.masterReceiptPath != nil
                default: verified = state.receiptPath != nil
                }
                guard verified else {
                    throw MontageInstallationError.invalid("未能核验当前 HDR 步骤的回执。")
                }
                return
            }
            let list = try await client.request("list_openmontage_jobs", params: root, as: OpenMontageJobList.self)
            guard self.configuration == configuration, self.openMontageSelectionGeneration == selection,
                  let updated = list.jobs.first(where: { $0.id == job.id && $0.planPath == job.planPath &&
                      $0.planSHA256 == job.planSHA256 }) else {
                throw MontageInstallationError.invalid("无法读回当前 Dolby Vision 任务的技术还原准备结果。")
            }
            self.openMontageJobs = list.jobs
            self.nativeWritePending = list.nativeWritePending
            if let operationError { throw operationError }
            let verified: Bool
            switch action {
            case .inspectHDRInputs: verified = updated.sourceColorReceiptPath != nil
            case .applyHDRCandidates: verified = updated.hdrNativeStatus == "hdr_cst_native_roundtrip_pending_pq_render"
            case .renderHDRPQReview: verified = updated.hdrPQReviewStatus == "hdr_pq_review_measured"
            case .reconcileHDRPQReview:
                verified = ["hdr_pq_ready_job_adopted", "hdr_pq_review_measured"].contains(updated.hdrPQReviewStatus ?? "")
            default: verified = false
            }
            if !verified {
                throw MontageInstallationError.invalid("未能核验当前 HDR 步骤的回执。")
            }
        }
    }

    @discardableResult
    func exportOpenMontageCompact(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, job.canMakeCompactDelivery else { return false }
        let configuration = self.configuration
        let selection = openMontageSelectionGeneration
        return await perform {
            struct Result: Decodable {
                let status: String
                let outputPath: String
                enum CodingKeys: String, CodingKey { case status, outputPath = "output_path" }
            }
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            let result = try await client.request("export_openmontage_compact_delivery", params: [
                "workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                "plan_sha256": .string(job.planSHA256)
            ], as: Result.self, timeout: 1900)
            guard result.status == "hevc_delivery_ready", FileManager.default.fileExists(atPath: result.outputPath),
                  self.configuration == configuration, self.openMontageSelectionGeneration == selection,
                  self.currentOpenMontageJob?.id == job.id,
                  let index = self.openMontageJobs.firstIndex(where: { $0.id == job.id && $0.planSHA256 == job.planSHA256 })
            else { throw MontageInstallationError.invalid("未能核验当前任务的 H.265 成片。") }
            self.openMontageJobs[index].compactDeliveryPath = result.outputPath
        }
    }

    private func normalizeOpenMontageColor(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, nativeWritePending == false, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, OpenMontageProductionFlow(job: job).action == .normalizeColor else { return false }
        let configuration = self.configuration
        let selection = openMontageSelectionGeneration
        return await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            let root: [String: JSONValue] = ["workspace_root": .string(configuration.workspaceRoot),
                "plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256)]
            @MainActor func stillBound() -> Bool {
                self.configuration == configuration && self.openMontageSelectionGeneration == selection &&
                    self.currentOpenMontageJob?.id == job.id && !Task.isCancelled
            }
            @MainActor func refresh() async throws -> OpenMontageJob {
                let list = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self)
                guard stillBound(), let updated = list.jobs.first(where: {
                    $0.id == job.id && $0.planPath == job.planPath && $0.planSHA256 == job.planSHA256
                }) else { throw MontageInstallationError.invalid("无法读回同一个调色任务。") }
                self.openMontageJobs = list.jobs
                self.nativeWritePending = list.nativeWritePending
                return updated
            }
            var updated = job
            if updated.sourceColorPreparationStatus == nil {
                if updated.sourceColorStatus == nil {
                    _ = try await client.request("inspect_openmontage_source_color", params: root,
                                                 as: JSONValue.self, timeout: 900)
                    updated = try await refresh()
                }
                guard stillBound(), self.nativeWritePending == false,
                      updated.sourceColorStatus == "metadata_inspected_pending_normalization",
                      let inspection = updated.sourceColorReceiptPath else {
                    throw MontageInstallationError.invalid("未确认调色条件，请检查当前任务的色彩回执。")
                }
                let look = updated.finishingIntent?.styleCard == nil ? "natural_sdr" : "technical_sdr"
                let params = root.merging(["inspection_receipt_path": .string(inspection), "look": .string(look)]) { _,new in new }
                _ = try await client.request("prepare_openmontage_source_color", params: params,
                                             as: JSONValue.self, timeout: 1200)
                updated = try await refresh()
            }
            guard stillBound(), self.nativeWritePending == false, updated.canRenderPreview,
                  updated.sourceColorExecutionStatus == nil,
                  updated.sourceColorPreparationStatus == "source_color_prepared_pending_execution",
                  let prepared = updated.sourceColorPreparationPath else {
                throw MontageInstallationError.invalid("尚无可执行的自然 SDR 调色回执。")
            }
            let params = root.merging(["prepared_receipt_path": .string(prepared)]) { _,new in new }
            var failure: Error?
            do {
                _ = try await client.request("execute_openmontage_source_color", params: params,
                                             as: JSONValue.self, timeout: 1600)
            } catch { failure = error }
            _ = try await refresh()
            if let failure { throw failure }
        }
    }

    @discardableResult
    func previewOpenMontageJob(_ job: OpenMontageJob, render: Bool) async -> Bool {
        guard !isBusy, openMontageJobs.contains(job), job.canInspectPicture,
              !render || job.canRenderPreview else { return false }
        return await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            _ = try await client.request(render ? "render_openmontage_preview" : "inspect_openmontage_picture",
                params: ["workspace_root": .string(workspace), "plan_path": .string(job.planPath),
                         "plan_sha256": .string(job.planSHA256)], as: JSONValue.self, timeout: 1100)
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
        }
    }

    var canNavigateOpenMontageResolve: Bool {
        !isBusy && !isPreparingRuntime && !referenceVisionJob.isRunning &&
            !candidateReviewJob.isRunning && !phase18BWorkflow.isRunning
    }

    @discardableResult
    func openOpenMontageWorkingCopy(_ job: OpenMontageJob) async -> Bool {
        guard canNavigateOpenMontageResolve, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, openMontageJobs.contains(job), job.canOpenWorkingCopy else { return false }
        let configuration = self.configuration
        let generation = openMontageReadbackGeneration
        openMontageResolveNotice = .init(jobID: job.id, planSHA256: job.planSHA256,
            text: OpenMontageResolveNotice.openingText, isError: false)
        var opened = false
        await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            do {
                let result = try await client.request("open_openmontage_working_copy",
                    params: ["workspace_root": .string(configuration.workspaceRoot),
                             "plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256)],
                    as: OpenMontageWorkingCopyResult.self, timeout: 120)
                guard self.configuration == configuration, self.openMontageReadbackGeneration == generation,
                      self.currentOpenMontageJob == job else { return }
                guard result.matches(job) else {
                    throw NSError(domain: "MontageAgent", code: 1,
                        userInfo: [NSLocalizedDescriptionKey: "Resolve 返回的项目或副本不是此任务；请检查当前项目。"])
                }
                self.openMontageResolveNotice = .init(jobID: job.id, planSHA256: job.planSHA256,
                    text: "已打开本任务的已有工作副本。后续操作仍重新检查实际时间线；这不代表画面或播放已审核。", isError: false)
                opened = true
            } catch {
                guard self.configuration == configuration, self.openMontageReadbackGeneration == generation,
                      self.currentOpenMontageJob == job else { return }
                self.openMontageResolveNotice = .init(jobID: job.id, planSHA256: job.planSHA256,
                    text: OpenMontageResolveNotice.openingErrorText(error.localizedDescription), isError: true)
            }
        }
        return opened
    }

    @discardableResult
    func inspectOpenMontagePictureAI(_ job: OpenMontageJob, cloudImagesApproved: Bool = true) async -> Bool {
        await performOpenMontagePictureAI(job, adopt: false, cloudImagesApproved: cloudImagesApproved)
    }

    @discardableResult
    func adoptOpenMontagePictureAI(_ job: OpenMontageJob) async -> Bool {
        await performOpenMontagePictureAI(job, adopt: true, cloudImagesApproved: false)
    }

    func allowsPictureUploads(for job: OpenMontageJob) -> Bool {
        guard let binding = job.pictureProvider else { return allowsFlashPictureUploads }
        return productionModels.contains { $0.binding == binding && $0.supportsPictureReview }
    }

    var allowsFlashPictureUploads: Bool {
        defaults.string(forKey: "montage.flashPictureUploadWorkspace") == configuration.workspaceRoot
    }

    func setFlashPictureUploadsAllowed(_ allowed: Bool) {
        objectWillChange.send()
        if allowed { defaults.set(configuration.workspaceRoot, forKey: "montage.flashPictureUploadWorkspace") }
        else { defaults.removeObject(forKey: "montage.flashPictureUploadWorkspace") }
    }

    private func performOpenMontagePictureAI(_ job: OpenMontageJob, adopt: Bool, cloudImagesApproved: Bool) async -> Bool {
        guard canNavigateOpenMontageResolve, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, openMontageJobs.contains(job), job.canInspectPictureAI,
              !adopt || job.canAdoptPictureAI else { return false }
        let configuration = self.configuration, generation = openMontageReadbackGeneration
        var acceptedReadback = false
        openMontagePictureAINotice = nil
        let succeeded = await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath, productionModel: job.pictureProvider)
            var params: [String: JSONValue] = ["workspace_root": .string(configuration.workspaceRoot),
                "plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256)]
            if adopt {
                params["ai_report_path"] = .string(job.pictureAI!.receiptPath)
            } else {
                params["frame_capture_receipt"] = .string(job.frameCaptureReceipt!)
                params["cloud_images_approved"] = .bool(cloudImagesApproved)
            }
            let operation: OpenMontagePictureAIResult
            do {
                operation = try await client.request(adopt ? "adopt_openmontage_picture_ai" : "review_openmontage_picture_ai",
                    params: params, as: OpenMontagePictureAIResult.self,
                    timeout: adopt ? 600 : job.pictureAIRequestTimeout(forPictureReview: true))
            } catch {
                let result = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self)
                guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
                self.openMontageJobs = result.jobs
                throw error
            }
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self)
            guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
            let stillSelected = self.currentOpenMontageJob?.id == job.id
            self.openMontageJobs = result.jobs
            guard let fresh = result.jobs.first(where: { $0.id == job.id }), fresh.planSHA256 == job.planSHA256,
                  fresh.frameCaptureReceipt == job.frameCaptureReceipt, !operation.finalFilm,
                  adopt ? (operation.status == "picture_checked" && fresh.pictureCheckStatus == "verified_existing"
                    && fresh.pictureCheckMethod == "explicitly_adopted_ai_observations"
                    && fresh.pictureCheckAIReportPath == job.pictureAI?.receiptPath)
                    : (fresh.pictureAI?.receiptPath == operation.receiptPath && fresh.pictureAI?.status == operation.status
                       && operation.frameCount == fresh.pictureAI?.observations.count) else {
                throw NSError(domain: "MontageAgent", code: 1,
                    userInfo: [NSLocalizedDescriptionKey: "检查结果未读回当前任务和采样；请刷新，不自动重复执行。"])
            }
            acceptedReadback = stillSelected
        }
        if !succeeded, self.configuration == configuration, self.openMontageReadbackGeneration == generation,
           self.currentOpenMontageJob?.id == job.id {
            openMontagePictureAINotice = .init(jobID: job.id, planSHA256: job.planSHA256,
                text: message ?? "AI 画面检查未确认完成，请查看回执。", isError: true)
        }
        return acceptedReadback && succeeded
    }

    @discardableResult
    func confirmOpenMontagePictureReview(_ job: OpenMontageJob, reviews: [JSONValue]) async -> Bool {
        guard canNavigateOpenMontageResolve, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, openMontageJobs.contains(job), job.canConfirmPictureReview else { return false }
        let configuration = self.configuration, generation = openMontageReadbackGeneration
        openMontagePictureReviewNotice = nil
        var acceptedReadback = false
        let succeeded = await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            let operation = try await client.request("commit_openmontage_picture_review",
                params: ["workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256), "reviews": .array(reviews)],
                as: OpenMontagePictureAIResult.self, timeout: 600)
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self)
            guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
            let stillSelected = self.currentOpenMontageJob?.id == job.id
            self.openMontageJobs = result.jobs
            guard let fresh = result.jobs.first(where: { $0.id == job.id }), fresh.planSHA256 == job.planSHA256,
                  fresh.frameCaptureReceipt == job.frameCaptureReceipt, fresh.pictureFrames == job.pictureFrames,
                  operation.status == "picture_checked", !operation.finalFilm,
                  fresh.pictureCheckStatus == "verified_existing", fresh.pictureCheckMethod == "explicit_frame_observations" else {
                throw NSError(domain: "MontageAgent", code: 1,
                    userInfo: [NSLocalizedDescriptionKey: "画面检查未读回本任务的当前采样；请刷新记录，不自动重复提交。"])
            }
            acceptedReadback = stillSelected
        }
        if !succeeded, self.configuration == configuration, self.openMontageReadbackGeneration == generation,
           self.currentOpenMontageJob?.id == job.id {
            openMontagePictureReviewNotice = .init(jobID: job.id, planSHA256: job.planSHA256,
                text: message ?? "画面检查未确认完成，请查看回执。", isError: true,
                frameCaptureReceipt: job.frameCaptureReceipt)
        }
        return succeeded && acceptedReadback
    }

    @discardableResult
    func prepareOpenMontageStyle(_ job: OpenMontageJob, framing: OpenMontageReferenceFraming = .uniform16x9,
                                texture: OpenMontageTexture = .none) async -> Bool {
        guard !isBusy, openMontageJobs.contains(job), job.canPrepareStyle else { return false }
        return await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            do {
                _ = try await client.request("prepare_openmontage_style", params: ["workspace_root": .string(workspace),
                    "plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256),
                    "framing_policy": .string(framing.rawValue), "texture_policy": .string(texture.rawValue)],
                    as: JSONValue.self, timeout: 1100)
            } catch {
                let result = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
                if self.configuration.workspaceRoot == workspace { self.openMontageJobs = result.jobs }
                throw error
            }
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
        }
    }

    func inspectOpenMontageRetimes(_ job: OpenMontageJob) async -> OpenMontageRetimeChoices? {
        guard !isBusy, openMontageJobsReadback == .ready, currentOpenMontageJob == job,
              job.canPrepareRetimes else { return nil }
        let configuration = self.configuration, generation = openMontageReadbackGeneration
        var choices: OpenMontageRetimeChoices?
        await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            let result: OpenMontageRetimeChoices
            do {
                result = try await client.request("inspect_openmontage_retimes", params: [
                    "workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256)], as: OpenMontageRetimeChoices.self, timeout: 600)
            } catch {
                guard self.configuration == configuration, self.openMontageReadbackGeneration == generation,
                      self.currentOpenMontageJob == job else { return }
                throw error
            }
            guard self.configuration == configuration, self.openMontageReadbackGeneration == generation,
                  self.currentOpenMontageJob == job else { return }
            guard result.matches(job) else {
                throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: "变速检查属于其他任务或镜头；请重新检查。"])
            }
            choices = result
        }
        return choices
    }

    @discardableResult
    func prepareOpenMontageRetimes(_ job: OpenMontageJob, choices: OpenMontageRetimeChoices,
                                  selected: [Int: String]) async -> Bool {
        guard job.canPrepareRetimes, choices.matches(job), let requests = choices.requests(selected: selected) else { return false }
        return await performOpenMontageRetimeOperation(job, command: "prepare_openmontage_retimes", options: ["requests": .array(requests)])
    }

    @discardableResult
    func executeOpenMontageRetimes(_ job: OpenMontageJob) async -> Bool {
        guard job.canExecuteRetimes, let path = job.retimeReceiptPath else { return false }
        return await performOpenMontageRetimeOperation(job, command: "execute_openmontage_retimes", options: ["retime_receipt_path": .string(path)])
    }

    private func performOpenMontageRetimeOperation(_ job: OpenMontageJob, command: String,
                                                 options: [String: JSONValue]) async -> Bool {
        guard !isBusy, openMontageJobsReadback == .ready, currentOpenMontageJob == job else { return false }
        let configuration = self.configuration, generation = openMontageReadbackGeneration
        var accepted = false
        await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            var params = options
            params.merge(["workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                          "plan_sha256": .string(job.planSHA256)]) { _, new in new }
            var operationError: Error?
            do { _ = try await client.request(command, params: params, as: JSONValue.self, timeout: 1100) }
            catch { operationError = error }
            let result: OpenMontageJobList
            do {
                result = try await client.request("list_openmontage_jobs", params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self)
            } catch {
                guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
                self.openMontageJobsReadback = .failed(error.localizedDescription)
                let detail = (operationError.map { $0.localizedDescription + "；" } ?? "") + "变速结果读回失败：" + error.localizedDescription
                throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: detail])
            }
            guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
            self.openMontageJobs = result.jobs
            self.openMontageJobsReadback = .ready
            self.openMontageWorkbenchSelection.reconcile(result.jobs)
            if let error = operationError { throw error }
            guard let parent = result.jobs.first(where: { $0.id == job.id && $0.planSHA256 == job.planSHA256 }) else {
                throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: "变速操作后未读回原任务；请检查回执。"])
            }
            if command == "execute_openmontage_retimes" {
                guard parent.retimeExecutionStatus == "retime_variant_pending_review", let id = parent.retimeJobID,
                      result.jobs.contains(where: { $0.id == id && $0.isRetimeVariant == true && $0.planSHA256 == job.planSHA256 }) else {
                    throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: "尚未读回独立变速任务；保留结果，不自动重放导入。"])
                }
                if self.currentOpenMontageJob?.id == job.id { self.openMontageWorkbenchSelection.select(id, in: result.jobs) }
            } else if parent.retimePreparationStatus != "retime_prepared_pending_native_import" ||
                        parent.retimeReceiptPath == nil || parent.retimeReceiptPath == job.retimeReceiptPath {
                throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: "尚未读回新的变速方案；请查看回执。"])
            }
            accepted = true
        }
        return accepted
    }

    func inspectOpenMontageEffects(_ job: OpenMontageJob, duration: Int) async -> OpenMontageEffectsChoices? {
        guard !isBusy, openMontageJobsReadback == .ready, currentOpenMontageJob == job,
              job.canPrepareEffects, duration >= 2 else { return nil }
        let configuration = self.configuration, generation = openMontageReadbackGeneration
        var choices: OpenMontageEffectsChoices?
        await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            let result: OpenMontageEffectsChoices
            do {
                result = try await client.request("inspect_openmontage_effects", params: [
                    "workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256), "duration_frames": .number(Double(duration))],
                    as: OpenMontageEffectsChoices.self, timeout: 600)
            } catch {
                guard self.configuration == configuration, self.openMontageReadbackGeneration == generation,
                      self.currentOpenMontageJob == job else { return }
                throw error
            }
            guard self.configuration == configuration, self.openMontageReadbackGeneration == generation,
                  self.currentOpenMontageJob == job else { return }
            guard result.matches(job, duration: duration) else {
                throw NSError(domain: "MontageAgent", code: 1,
                    userInfo: [NSLocalizedDescriptionKey: "切点检查返回了其他任务或时长；请重新检查。"])
            }
            choices = result
        }
        return choices
    }

    @discardableResult
    func prepareOpenMontageEffects(_ job: OpenMontageJob, choices: OpenMontageEffectsChoices,
                                   selected: Set<Int>) async -> Bool {
        guard job.canPrepareEffects, choices.matches(job, duration: choices.durationFrames),
              let requests = choices.requests(selected: selected) else { return false }
        return await performOpenMontageEffectsOperation(job, command: "prepare_openmontage_effects",
                                                        options: ["requests": .array(requests)])
    }

    @discardableResult
    func executeOpenMontageEffects(_ job: OpenMontageJob) async -> Bool {
        guard job.canExecuteEffects, let path = job.effectsReceiptPath else { return false }
        return await performOpenMontageEffectsOperation(job, command: "execute_openmontage_effects",
                                                        options: ["effects_receipt_path": .string(path)])
    }

    private func performOpenMontageEffectsOperation(_ job: OpenMontageJob, command: String,
                                                    options: [String: JSONValue]) async -> Bool {
        guard !isBusy, openMontageJobsReadback == .ready, currentOpenMontageJob == job else { return false }
        let configuration = self.configuration, generation = openMontageReadbackGeneration
        var accepted = false
        await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            var params = options
            params.merge(["workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                          "plan_sha256": .string(job.planSHA256)]) { _, new in new }
            var operationError: Error?
            do { _ = try await client.request(command, params: params, as: JSONValue.self, timeout: 1100) }
            catch { operationError = error }
            // Refresh even after an uncertain write; readback never retries it.
            let result: OpenMontageJobList
            do {
                result = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self)
            } catch {
                guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
                self.openMontageJobsReadback = .failed(error.localizedDescription)
                let detail = (operationError.map { $0.localizedDescription + "；" } ?? "") + "转场结果读回失败：" + error.localizedDescription
                throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: detail])
            }
            guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
            self.openMontageJobs = result.jobs
            self.openMontageJobsReadback = .ready
            self.openMontageWorkbenchSelection.reconcile(result.jobs)
            if let error = operationError { throw error }
            guard let parent = result.jobs.first(where: { $0.id == job.id && $0.planSHA256 == job.planSHA256 }) else {
                throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: "转场操作后未读回原任务；请检查已有回执。"])
            }
            if command == "execute_openmontage_effects" {
                guard parent.effectsExecutionStatus == "effects_variant_pending_review", let id = parent.effectsJobID,
                      result.jobs.contains(where: { $0.id == id && $0.isEffectsVariant == true && $0.planSHA256 == job.planSHA256 }) else {
                    throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: "尚未读回独立转场任务；保留结果，不自动重放导入。"])
                }
                if self.currentOpenMontageJob?.id == job.id { self.openMontageWorkbenchSelection.select(id, in: result.jobs) }
            } else if parent.effectsPreparationStatus != "effects_prepared_pending_native_import" ||
                        parent.effectsReceiptPath == nil || parent.effectsReceiptPath == job.effectsReceiptPath {
                throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: "尚未读回新的转场准备方案；请查看回执。"])
            }
            accepted = true
        }
        return accepted
    }

    @discardableResult
    func rejectOpenMontageStyle(_ job: OpenMontageJob, observation: String) async -> Bool {
        guard !isBusy, openMontageJobs.contains(job), job.canRejectStyle,
              observation.trimmingCharacters(in: .whitespacesAndNewlines).count >= 10 else { return false }
        return await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            _ = try await client.request("reject_openmontage_style", params: ["workspace_root": .string(workspace),
                "plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256),
                "observation": .string(observation)], as: JSONValue.self)
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
        }
    }

    @discardableResult
    func executeOpenMontageStyle(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, openMontageJobs.contains(job), job.canExecuteStyle || job.canCreateStyleAfterFailure || job.canCreateStyleAfterCompletion,
              let receipt = job.styleReceiptPath else { return false }
        return await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            do {
                let command = job.canCreateStyleAfterCompletion ? "new_openmontage_style_variant_after_completion" :
                    (job.canCreateStyleAfterFailure ? "new_openmontage_style_variant_after_failure" : "execute_openmontage_style")
                _ = try await client.request(command, params: ["workspace_root": .string(workspace),
                    "plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256),
                    "style_receipt_path": .string(receipt)], as: JSONValue.self, timeout: 1100)
            } catch {
                let result = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
                if self.configuration.workspaceRoot == workspace { self.openMontageJobs = result.jobs }
                throw error
            }
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
            self.selectCanonicalOpenMontageChild(parentID: job.id, tool: .executeOpenMontageStyle)
        }
    }

    @discardableResult
    func prepareOpenMontageRhythm(_ job: OpenMontageJob, mode: OpenMontageRhythmMode) async -> Bool {
        guard !isBusy, openMontageJobs.contains(job), job.canPrepareEnergyRhythm,
              let receipt = job.musicReceiptPath else { return false }
        return await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            _ = try await client.request(mode.command,
                params: ["workspace_root": .string(workspace), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256), "music_receipt_path": .string(receipt)],
                as: JSONValue.self, timeout: 700)
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
        }
    }

    @discardableResult
    func createOpenMontageMusicVersion(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, openMontageJobsReadback == .ready, currentOpenMontageJob == job,
              job.canCreateMusicVersion else { return false }
        let configuration = self.configuration, generation = openMontageReadbackGeneration
        let previousIDs = Set(openMontageJobs.map(\.id))
        var accepted = false
        await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            var operationError: Error?
            var createdID: String?
            do {
                let operation = try await client.request("new_openmontage_music_version",
                    params: ["workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                        "plan_sha256": .string(job.planSHA256)], as: JSONValue.self, timeout: 900)
                if case .object(let fields) = operation, case .string(let id) = fields["job_id"] { createdID = id }
            } catch { operationError = error }
            let result: OpenMontageJobList
            do {
                result = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self)
            } catch {
                guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
                self.openMontageJobsReadback = .failed(error.localizedDescription)
                let detail = (operationError.map { $0.localizedDescription + "；" } ?? "") + "配乐版本读回失败：" + error.localizedDescription
                throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: detail])
            }
            guard self.configuration == configuration, self.openMontageReadbackGeneration == generation else { return }
            let wasParentSelected = self.currentOpenMontageJob?.id == job.id
            self.openMontageJobs = result.jobs
            self.openMontageJobsReadback = .ready
            self.openMontageWorkbenchSelection.reconcile(result.jobs)
            if let error = operationError { throw error }
            guard result.jobs.contains(where: { $0.id == job.id && $0.planPath == job.planPath && $0.planSHA256 == job.planSHA256 }),
                  let id = createdID, !previousIDs.contains(id),
                  let child = result.jobs.first(where: { $0.id == id && $0.revisionParentJobID == job.id && $0.planSHA256 == job.planSHA256 }),
                  child.status == "assembled_pending_audio_render", child.pictureCheckStatus != "verified_existing",
                  child.finalStatus == nil, child.musicApplyStatus == nil, child.isEffectsVariant == job.isEffectsVariant else {
                throw NSError(domain: "MontageAgent", code: 1, userInfo: [NSLocalizedDescriptionKey: "尚未读回独立配乐任务；保留已有结果，不自动重复创建。"])
            }
            if wasParentSelected { self.openMontageWorkbenchSelection.select(id, in: result.jobs) }
            accepted = true
        }
        return accepted
    }

    func inspectAudioSeparationRuntime() async throws -> OpenMontageAudioSeparationRuntime? {
        let snapshot = configuration
        let generation = environmentCheckGeneration
        let client = BridgeClient(configuration: snapshot, bridgePath: bridgePath)
        let result = try await client.request("inspect_openmontage_audio_separation_runtime",
            params: ["workspace_root": .string(snapshot.workspaceRoot)],
            as: OpenMontageAudioSeparationRuntime.self)
        guard configuration == snapshot, environmentCheckGeneration == generation, !Task.isCancelled else { return nil }
        return result
    }

    func prepareAudioSeparationRuntime() async -> OpenMontageAudioSeparationRuntime? {
        guard !isBusy else { return nil }
        let snapshot = configuration
        let generation = environmentCheckGeneration
        var prepared: OpenMontageAudioSeparationRuntime?
        await perform {
            let client = BridgeClient(configuration: snapshot, bridgePath: self.bridgePath)
            let result = try await client.request("prepare_openmontage_audio_separation_runtime",
                params: ["workspace_root": .string(snapshot.workspaceRoot),
                         "base_python": .string(snapshot.pythonExecutable), "allow_downloads": .bool(true)],
                as: OpenMontageAudioSeparationRuntime.self, timeout: 4000)
            guard self.configuration == snapshot, self.environmentCheckGeneration == generation, !Task.isCancelled else { return }
            prepared = result
        }
        return prepared
    }

    @discardableResult
    func prepareOpenMontageMusic(_ job: OpenMontageJob, draft: OpenMontageMusicDraft) async -> Bool {
        guard !isBusy, openMontageJobs.contains(job), job.canPrepareMusic,
              draft.sourceChoice != .reference || (job.referenceStyleAvailable == true && draft.referenceRightsConfirmed),
              let options = draft.options(duration: job.durationSeconds) else { return false }
        return await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            var params: [String: JSONValue] = ["workspace_root": .string(workspace), "plan_path": .string(job.planPath),
                "plan_sha256": .string(job.planSHA256), "options": .object(options)]
            let command: String
            if draft.sourceChoice == .reference {
                command = "prepare_openmontage_reference_music"
                params["rights_confirmed"] = .bool(draft.referenceRightsConfirmed)
                if draft.removeReferenceVocals { params["remove_vocals"] = .bool(true) }
            } else {
                command = "prepare_openmontage_music"
                params["music_path"] = .string(draft.path)
            }
            _ = try await client.request(command,
                params: params,
                as: JSONValue.self, timeout: draft.sourceChoice == .reference && draft.removeReferenceVocals ? 4500 : 700)
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
        }
    }

    func listOpenMontageMusicLibrary() async throws -> OpenMontageMusicLibrary? {
        let workspace = configuration.workspaceRoot
        let client = BridgeClient(configuration: configuration, bridgePath: bridgePath)
        let result = try await client.request("list_openmontage_music_library",
            params: ["workspace_root": .string(workspace)], as: OpenMontageMusicLibrary.self, timeout: 260)
        guard configuration.workspaceRoot == workspace, !Task.isCancelled else { return nil }
        return result
    }

    private func musicJobIsCurrent(_ job: OpenMontageJob) -> Bool {
        guard openMontageJobsReadback == .ready, let current = currentOpenMontageJob else { return false }
        return current.id == job.id && current.planPath == job.planPath && current.planSHA256 == job.planSHA256
    }

    func searchOpenMontageMusic(_ job: OpenMontageJob, query: String, minDuration: Double, maxDuration: Double) async throws -> OpenMontageMusicSearch? {
        guard !isBusy, musicJobIsCurrent(job), !Task.isCancelled else { return nil }
        let snapshot = configuration, generation = openMontageReadbackGeneration
        let workspace = snapshot.workspaceRoot
        let client = BridgeClient(configuration: snapshot, bridgePath: bridgePath)
        let result = try await client.request("search_openmontage_music",
            params: ["workspace_root": .string(workspace), "query": .string(query),
                "min_duration": .number(minDuration), "max_duration": .number(maxDuration)],
            as: OpenMontageMusicSearch.self, timeout: 150)
        guard configuration == snapshot, openMontageReadbackGeneration == generation,
              musicJobIsCurrent(job), !Task.isCancelled else { return nil }
        return result
    }

    func downloadOpenMontageMusic(_ job: OpenMontageJob, searchID: String, trackID: String, rightsConfirmed: Bool) async -> OpenMontageMusicTrack? {
        guard rightsConfirmed, !isBusy, musicJobIsCurrent(job), !Task.isCancelled else { return nil }
        var downloaded: OpenMontageMusicTrack?
        let snapshot = configuration, generation = openMontageReadbackGeneration
        let workspace = snapshot.workspaceRoot
        let succeeded = await perform {
            let client = BridgeClient(configuration: snapshot, bridgePath: self.bridgePath)
            let result = try await client.request("download_openmontage_music",
                params: ["workspace_root": .string(workspace), "search_id": .string(searchID),
                    "track_id": .string(trackID), "rights_confirmed": .bool(rightsConfirmed)],
                as: OpenMontageMusicTrack.self, timeout: 180)
            guard self.configuration == snapshot, self.openMontageReadbackGeneration == generation, self.musicJobIsCurrent(job),
                  !Task.isCancelled else { return }
            downloaded = result
        }
        return succeeded ? downloaded : nil
    }

    func prepareAutomaticOnlineMusic(_ offer: OpenMontageAutomaticMusicOffer) async -> Bool {
        guard automaticMusicOffer == offer, let job = currentOpenMontageJob, offer.matches(job),
              !isRunningOneSentence, !isPreparingOneSentence, nativeWritePending == false,
              job.finishingIntent?.musicMode == .online, job.canPrepareMusic else { return false }
        guard let track = await downloadOpenMontageMusic(job, searchID: offer.searchID, trackID: offer.track.id,
                                                        rightsConfirmed: true),
              automaticMusicOffer == offer, musicJobIsCurrent(job), !Task.isCancelled else { return false }
        var draft = OpenMontageMusicDraft()
        draft.selectLibraryTrack(track)
        let prepared = await prepareOpenMontageMusic(job, draft: draft)
        if prepared, automaticMusicOffer == offer { automaticMusicOffer = nil }
        return prepared
    }

    @discardableResult
    func applyOpenMontageMusic(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, openMontageJobs.contains(job), job.canApplyMusic,
              let musicReceipt = job.musicReceiptPath else { return false }
        return await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            do {
                _ = try await client.request("apply_openmontage_music",
                    params: ["workspace_root": .string(workspace), "plan_path": .string(job.planPath),
                        "plan_sha256": .string(job.planSHA256), "music_receipt_path": .string(musicReceipt)],
                    as: JSONValue.self, timeout: 900)
            } catch {
                let result = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
                if self.configuration.workspaceRoot == workspace { self.openMontageJobs = result.jobs }
                throw error
            }
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
        }
    }

    @discardableResult
    func renderOpenMontageFinal(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, !isPreparingRuntime, openMontageJobsReadback == .ready,
              currentOpenMontageJob == job, openMontageJobs.contains(job), job.canRenderFinal else { return false }
        let configuration = self.configuration
        let generation = openMontageReadbackGeneration, selection = openMontageSelectionGeneration
        var confirmed = false
        await perform {
            @MainActor func stillCurrent() -> Bool {
                self.configuration == configuration && self.openMontageReadbackGeneration == generation &&
                self.openMontageSelectionGeneration == selection && self.currentOpenMontageJob == job
            }
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            var operationError: Error?
            do {
                _ = try await client.request("render_openmontage_final", params: [
                    "workspace_root": .string(configuration.workspaceRoot), "plan_path": .string(job.planPath),
                    "plan_sha256": .string(job.planSHA256),
                    "audio_mode": .string(job.musicApplyStatus == nil ? "picture_only" : "prepared_music")],
                    as: JSONValue.self, timeout: 1400)
            } catch { operationError = error }
            guard stillCurrent() else { return }
            let result: OpenMontageJobList
            do {
                result = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(configuration.workspaceRoot)], as: OpenMontageJobList.self, timeout: 300)
            } catch {
                guard stillCurrent() else { return }
                self.openMontageJobsReadback = .failed(error.localizedDescription)
                throw error
            }
            guard stillCurrent() else { return }
            self.openMontageJobs = result.jobs
            self.nativeWritePending = result.nativeWritePending
            if let operationError { throw operationError }
            confirmed = true
        }
        return confirmed
    }

    @discardableResult
    func reinspectOpenMontageFinal(_ job: OpenMontageJob) async -> Bool {
        guard !isBusy, openMontageJobs.contains(job), job.canReinspectFinal,
              let receipt = job.finalReceiptPath else { return false }
        return await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            do {
                _ = try await client.request("reinspect_openmontage_final", params: ["workspace_root": .string(workspace),
                    "plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256),
                    "render_receipt_path": .string(receipt)], as: JSONValue.self, timeout: 900)
            } catch {
                let result = try await client.request("list_openmontage_jobs",
                    params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
                if self.configuration.workspaceRoot == workspace { self.openMontageJobs = result.jobs }
                throw error
            }
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
        }
    }

    @discardableResult
    func confirmOpenMontageHDRMaster(_ job: OpenMontageJob, review: [String: JSONValue]) async -> Bool {
        guard !isBusy, openMontageJobsReadback == .ready, currentOpenMontageJob == job,
              job.hdrMasterStatus == "hdr_master_pending_playback",
              let receipt = job.hdrMasterReceiptPath else { return false }
        let configuration = self.configuration
        let selection = openMontageSelectionGeneration
        return await perform {
            let client = BridgeClient(configuration: configuration, bridgePath: self.bridgePath)
            let root: [String: JSONValue] = ["workspace_root": .string(configuration.workspaceRoot)]
            let params = root.merging(["plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256)]) { _, new in new }
            _ = try await client.request("confirm_openmontage_hdr_master",
                params: params.merging(["receipt_path": .string(receipt), "review": .object(review)]) { _, new in new },
                as: JSONValue.self, timeout: 180)
            let state = try await client.request("inspect_openmontage_hdr_managed_plan", params: params,
                as: ManagedHDRPlanReadback.self)
            guard self.configuration == configuration, self.openMontageSelectionGeneration == selection,
                  state.jobID == job.id, state.planPath == job.planPath, state.planSHA256 == job.planSHA256,
                  state.masterStatus == "hdr_master_playback_confirmed", state.masterReceiptPath == receipt,
                  let index = self.openMontageJobs.firstIndex(of: job) else {
                throw MontageInstallationError.invalid("无法读回当前 HDR 母版的播放确认。")
            }
            self.openMontageJobs[index].hdrMasterStatus = state.masterStatus
        }
    }

    func confirmOpenMontageFinal(_ job: OpenMontageJob, review: [String: JSONValue]) async -> Bool {
        guard !isBusy, openMontageJobs.contains(job), job.canConfirmFinal, let receipt = job.finalReceiptPath else { return false }
        return await perform {
            let workspace = self.configuration.workspaceRoot
            let client = BridgeClient(configuration: self.configuration, bridgePath: self.bridgePath)
            _ = try await client.request("commit_openmontage_final_review", params: ["workspace_root": .string(workspace),
                "plan_path": .string(job.planPath), "plan_sha256": .string(job.planSHA256),
                "render_receipt_path": .string(receipt), "review": .object(review)], as: JSONValue.self)
            let result = try await client.request("list_openmontage_jobs",
                params: ["workspace_root": .string(workspace)], as: OpenMontageJobList.self)
            guard self.configuration.workspaceRoot == workspace else { return }
            self.openMontageJobs = result.jobs
        }
    }

    private func commonParams(_ extra: [String: JSONValue] = [:]) -> [String: JSONValue] {
        var value: [String: JSONValue] = ["workspace_root": .string(configuration.workspaceRoot), "run_root": .string(configuration.runRoot)]
        for (key, item) in extra { value[key] = item }
        return value
    }

    func prepareRuntime(_ request: MontageRuntimeRequest, using setup: MontageRuntimeSetupModel,
                        runtime: ClaudeAppRuntime) async {
        guard !isBusy, !isCheckingEnvironment, !referenceVisionJob.isRunning,
              !candidateReviewJob.isRunning, !phase18BWorkflow.isRunning,
              configuration == request.configuration else {
            message = "当前任务仍在运行或配置已改变，请重新确认运行环境操作"; return
        }
        isBusy = true; isPreparingRuntime = true; message = nil
        let idle = await runtime.suspendForRuntimeSetup()
        var selected: String?
        if idle { selected = await setup.execute(request) }
        else { message = "对话运行时仍在处理请求，未准备或切换环境" }
        isPreparingRuntime = false; isBusy = false
        if let selected, configuration == request.configuration {
            updateConfiguration(workspaceRoot: configuration.workspaceRoot, pythonExecutable: selected,
                                runRoot: configuration.runRoot, claudeExecutable: configuration.claudeExecutable)
        }
        await drainPendingAgentReadbacks()
    }

    func migrateWorkspace(_ request: MontageInstallationRequest, configuration snapshot: AppConfiguration,
                          using installer: MontageInstallationModel, runtime: ClaudeAppRuntime) async {
        guard request.sourceWorkspace != nil, !isBusy, !isCheckingEnvironment,
              !referenceVisionJob.isRunning, !candidateReviewJob.isRunning, !phase18BWorkflow.isRunning,
              configuration == snapshot else {
            message = "当前任务仍在运行或配置已改变，请重新确认迁移"; return
        }
        isBusy = true; isMigratingWorkspace = true; message = nil
        let idle = await runtime.suspendForRuntimeSetup()
        if idle { await installer.install(request) }
        else { message = "对话仍在运行，未复制工作区" }
        isMigratingWorkspace = false; isBusy = false
        await drainPendingAgentReadbacks()
    }

    /// 串行桥接工作；结束（无论成败）后按 FIFO 排空 isBusy 期间到达的
    /// Agent readback，保证每个成功回调最终执行且不并发启动多个 Bridge。
    @discardableResult
    private func perform(_ work: @escaping () async throws -> Void) async -> Bool {
        isBusy = true; message = nil
        var succeeded = false
        do { try await work(); succeeded = true } catch { message = error.localizedDescription }
        isBusy = false
        await drainPendingAgentReadbacks()
        return succeeded
    }

    /// 非递归排空队列（FIFO、失败后继续、无 silent-drop）。最外层 perform
    /// 结束触发一次；work 内的嵌套 perform 会再次调用本方法，但 isDraining
    /// 标志使其立即返回，由本层 while 继续迭代，调用栈深度恒定。
    private func drainPendingAgentReadbacks() async {
        guard !isDrainingAgentReadbacks else { return }
        isDrainingAgentReadbacks = true
        defer { isDrainingAgentReadbacks = false }
        while !pendingAgentToolFinishes.isEmpty {
            let work = pendingAgentToolFinishes.removeFirst()
            await work()
        }
    }

    private static func defaultPython(workspace: String) -> String {
        MontageWorkspaceDiscovery.python(workspace: workspace)
    }
}
