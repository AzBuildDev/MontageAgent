import Foundation

enum GuidedMusicMode: String, CaseIterable, Identifiable, Codable {
    case local, online

    var id: Self { self }
    var title: String { self == .local ? "本地自动配乐" : "AI 自动找音乐" }
}

enum OneSentenceComposerPurpose: String, CaseIterable, Identifiable {
    case make, continueTask, discuss
    var id: Self { self }
    var title: String {
        switch self {
        case .make: "新片需求"
        case .continueTask: "当前任务指令"
        case .discuss: "只讨论"
        }
    }
}

/// A shortcut to a human step on the exact plan already read back by the app.
struct OneSentenceWorkbenchHandoff: Identifiable, Equatable {
    enum Action: Equatable {
        case authorizePictures, reviewPictures, chooseMusic, playFinal

        var title: String {
            switch self {
            case .authorizePictures: return "确认怎么检查画面"
            case .reviewPictures: return "检查画面"
            case .chooseMusic: return "选择配乐"
            case .playFinal: return "播放成片"
            }
        }
    }

    let jobID: String
    let plan: OneSentencePreparedPlan
    let action: Action

    var id: String { jobID + ":" + plan.sha256 + ":" + action.title }

    init?(job: OpenMontageJob, readback: OpenMontageJobsReadback, nativePending: Bool?, allowsUploads: Bool) {
        guard readback == .ready, !job.isHistoryMetadataOnly else { return nil }
        let flow = OpenMontageProductionFlow(job: job, readback: readback)
        let next = OpenMontageContinuationStep.next(job: job, readback: readback, nativePending: nativePending,
                                                    approvedCapture: nil, alwaysAllowFlash: allowsUploads)
        if next == .requestFlash {
            action = .authorizePictures
        } else {
            switch flow.action {
            case .reviewPicture where job.canConfirmPictureReview: action = .reviewPictures
            case .chooseMusic where nativePending == false: action = .chooseMusic
            case .playFinal where job.finalOutput != nil: action = .playFinal
            case .playHDRMaster where job.hdrMasterOutputPath != nil: action = .playFinal
            default: return nil
            }
        }
        jobID = job.id
        plan = OneSentencePreparedPlan(path: job.planPath, sha256: job.planSHA256)
    }

    func matches(_ job: OpenMontageJob) -> Bool {
        jobID == job.id && plan == OneSentencePreparedPlan(path: job.planPath, sha256: job.planSHA256)
    }
}

enum OneSentenceDelivery: String {
    case sdr
    case dolbyVision = "dolby_vision"

    var title: String { self == .dolbyVision ? "Dolby Vision" : "SDR" }

    static func infer(from request: String) -> Self {
        let name = #"(?:杜比视界|\bdolby\s*vision\b)"#
        let explicitSDR = #"(?:交付|导出|输出|改成|转成|做成|成片(?:是|为)?|\bdeliver|\bexport|\boutput)\s*(?:普通\s*)?sdr\b"#
        let normalized = request.precomposedStringWithCompatibilityMapping
        let clauses = normalized.components(separatedBy: CharacterSet(charactersIn: "，。；！？,;!?\n"))
        for clause in clauses.reversed() {
            if clause.range(of: explicitSDR, options: [.regularExpression, .caseInsensitive]) != nil { return .sdr }
            guard clause.range(of: name, options: [.regularExpression, .caseInsensitive]) != nil else { continue }
            let excluded = #"(?:不要\s*(?:使用|用|交付|输出|导出)?|不(?:使用|用|做|需要|交付|输出|导出)|无需|避免|\b(?:without|no|not|don['’]t\s+(?:use|export)))\s*"# + name
            let reference = #"(?:参考|\breference)\s*"# + name + "|" + name
                + #"\s*(?:素材|参考片|参考视频|源文件|输入|footage|source|reference)"#
            let dolbyOutput = #"(?:交付|导出|输出|转成|做成|成片(?:是|为)?|deliver|export|output)\s*"# + name
            if clause.range(of: excluded, options: [.regularExpression, .caseInsensitive]) != nil { return .sdr }
            if clause.range(of: dolbyOutput, options: [.regularExpression, .caseInsensitive]) != nil { return .dolbyVision }
            if clause.range(of: reference, options: [.regularExpression, .caseInsensitive]) != nil { continue }
            return .dolbyVision
        }
        return .sdr
    }

    func matches(_ job: OpenMontageJob) -> Bool {
        (job.finishingIntent?.delivery ?? Self.sdr.rawValue) == rawValue
    }
}

enum ProductionFrameRate: String, CaseIterable, Identifiable {
    case source = "source"
    case fps23976 = "23.976"
    case fps24 = "24"
    case fps25 = "25"
    case fps2997 = "29.97"
    case fps30 = "30"
    case fps50 = "50"
    case fps5994 = "59.94"
    case fps60 = "60"

    var id: Self { self }
    var title: String { self == .source ? "跟随首个镜头" : "\(rawValue) fps" }
}

enum ProductionExportFormat: String, CaseIterable, Identifiable {
    case hevc, h264, prores

    var id: Self { self }
    static func options(for delivery: OneSentenceDelivery) -> [Self] {
        delivery == .dolbyVision ? [.hevc, .prores] : [.hevc, .h264]
    }
    var title: String {
        switch self {
        case .hevc: "H.265 · MP4"
        case .h264: "H.264 · MP4"
        case .prores: "ProRes · MOV"
        }
    }
}

/// Intake only. This value is never an approval receipt or a tool permission.
struct OneSentenceProductionDraft: Identifiable, Equatable {
    let id: UUID
    let configuration: AppConfiguration
    let baseline: MontageProductionDraft
    let existingJobIDs: Set<String>
    var initialSelectedJobID: String?
    var initialSelectedPlan: OneSentencePreparedPlan?
    let request: String
    let explicitlyUsesReference: Bool
    var source: MontageMaterialSource?
    var durationSeconds: Double
    var durationNeedsAnswer: Bool
    var referenceVideoPath: String
    var useSupportedLandscape = false
    var automaticallyConnect = true
    var selectedModelID = ""
    var selectedPictureModelID = ""
    var frameRate: ProductionFrameRate = .source
    var exportFormat: ProductionExportFormat = .hevc
    var musicMode: GuidedMusicMode?
    var discoveryNotice: String?

    init(request: String, configuration: AppConfiguration, state: MontageOrchestrationState,
         existingJobIDs: Set<String>, discoveredSource: MontageMaterialSource? = nil,
         discoveryNotice: String? = nil, explicitlyUsesReference: Bool = false) {
        id = UUID()
        self.configuration = configuration
        baseline = MontageProductionDraft(state: state)
        self.existingJobIDs = existingJobIDs
        self.request = request.trimmingCharacters(in: .whitespacesAndNewlines)
        self.explicitlyUsesReference = explicitlyUsesReference
        source = state.materialSource ?? discoveredSource
        referenceVideoPath = state.referenceVideoPath
        let duration = Self.duration(in: request)
        durationSeconds = duration.seconds ?? state.targetDurationSeconds
        durationNeedsAnswer = duration.needsAnswer
        self.discoveryNotice = discoveryNotice
    }

    var needsReference: Bool {
        explicitlyUsesReference || Self.mentionsReference(request)
    }

    static func mentionsReference(_ request: String) -> Bool {
        ["复刻", "参考片", "参考视频", "照着视频"].contains { request.contains($0) }
    }

    var requestsOtherAspect: Bool {
        let lower = request.lowercased().replacingOccurrences(of: "：", with: ":")
        let ratios = (try? NSRegularExpression(pattern: #"\d+(?:\.\d+)?\s*:\s*\d+(?:\.\d+)?"#))?
            .matches(in: lower, range: NSRange(lower.startIndex..., in: lower)) ?? []
        if ratios.contains(where: { match in
            (lower as NSString).substring(with: match.range).replacingOccurrences(of: " ", with: "") != "16:9"
        }) { return true }
        return ["竖屏", "竖版", "方形", "portrait", "vertical", "square"].contains {
            lower.contains($0)
        }
    }

    var proposedState: MontageOrchestrationState {
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot(configuration.workspaceRoot)
        state.setMode(needsReference ? .hybrid : .create)
        state.setMaterialSource(source)
        state.setTargetDuration(durationSeconds)
        state.setIdea(request)
        if needsReference { state.setReferenceVideo(referenceVideoPath) }
        return state
    }

    var issues: [String] {
        var issues: [String] = []
        if request.isEmpty || request.contains("\0") || request.count > MontageContextSnapshot.maxIdeaLength {
            issues.append("请用 1–10000 字描述要制作的内容。")
        }
        if durationNeedsAnswer || !durationSeconds.isFinite || durationSeconds <= 0 || durationSeconds > 3600 {
            issues.append("请确认成片总时长（大于 0 秒，最多 3600 秒）。")
        }
        if requestsOtherAspect && !useSupportedLandscape {
            issues.append("当前制作链使用横屏 16:9；请明确改用横屏，或返回修改需求。")
        }
        if case .missing(let missing) = MontageContextReadiness.readiness(state: proposedState) {
            issues += missing.filter { !["想法为空", "目标时长无效（需 >0 且 ≤3600 秒）"].contains($0) }
        }
        return issues
    }

    static let scope = "读取所选素材库的已有证据，规划镜头，在新项目和副本时间线中制作，检查画面，再衔接技术调色、已登记的本地配乐与导出。原素材和原时间线保留。"
    static let disclosure = "需求、制作上下文和工具返回文本会发送给当前配置的 DeepSeek 服务。图检静帧按工作区授权设置处理，网络配乐或其他新增外发按实际范围确认。macOS 系统权限由你处理。"
    static let approvalBoundary = "当前版本仍会显示具体工具的批准卡。这里确认制作意图与自动衔接，不代替这些批准，也不代替你查看画面、听音频和确认成片。"

    var prompt: String {
        """
        用户已在“一句话制作”入口确认新片需求与以下制作范围。请直接使用现有 DeepSeek/Montage 工具链推进，不要求用户重复发送“继续”、输入内部路径或切换面板。
        需求：\(request)
        成片总时长：\(durationSeconds) 秒。画幅：16:9。使用当前上下文中的素材来源；新建故事蒙太奇，不能复用旧任务执行计划。
        软件从用户原始需求确定的交付格式为 \(OneSentenceDelivery.infer(from: request).title)，制作简报中的 delivery 必须与之相符。
        用户在制作入口已确定时间线帧率 \(frameRate.title) 和导出格式 \(exportFormat.title)。在同一个 montage_finishing 对象中逐字保存字符串 timeline_frame_rate="\(frameRate.rawValue)"、export_format="\(exportFormat.rawValue)"，两者都不能省略或改写。
        \(musicMode.map { "同一个 montage_finishing 必须写入 music_mode=\"\($0.rawValue)\"。按影片气质用 music_mood 从 cinematic ambient、gentle piano、warm acoustic、upbeat indie、energetic electronic、documentary ambient 任选其一。软件自动完成配乐步骤，请勿调用音乐搜索、下载或准备工具替代该步骤。" } ?? "")
        \(Self.scope)
        \(Self.approvalBoundary)
        用选定素材已有的语义、镜头和质检记录判断它能支撑什么类型的片子，比如旅行纪实、活动、人物口述或产品短片。结合用户目标选择立意、叙事、节奏和风格。在现有制作简报中写下判断依据与缺口。文件名、目录和编码标签只用于定位，不能证明内容。用户明确指定的类型或风格优先。证据只够支持通用剪辑时，保留自然方向。
        单独核对技术色彩。Resolve 检查画面方向、已核验的输入色域和传递函数，并按机位与光线处理曝光、白平衡和镜头匹配。技术还原读回后再根据片型或用户要求设计风格。技术标签缺失时保留未知，不从画面观感猜测 Log 或 HDR，也不套用未经验证的色彩转换。
        用户明确要求 Dolby Vision 时，先核对当前原生能力与 HDR 输出流程。在支持的独立副本上验证 HDR 调色，再做 Dolby Vision 分析和输出元数据核验。所需能力缺失时说明当前阶段，不能把普通 SDR 或 PQ 导出当作 Dolby Vision 交付，也不能自行替换交付格式。
        在 brief.metadata.montage_finishing 保留 film_type（片型）、evidence_cuts（支持判断的镜头序号，从 1 开始）、creative_direction（风格方向）和 delivery（sdr 或 dolby_vision）。没有足够素材时填“未判定”，evidence_cuts 留空。再附 style_card，用八条短文本描述 palette（色板）、white_balance（白平衡）、contrast_density（反差和密度）、black_point（黑位）、highlight_behavior（高光）、saturation（饱和度）、skin_handling（肤色）和 texture（纹理）。风格卡只写目标，用具体现有素材证据；不写镜头属性、节点参数或加载路径。只在技术还原和新画面验证之后尝试风格匹配。
        使用 reference_choices_json 时，将同一对象交给顶层的可选 montage_finishing 字段，以替换后实际选中的个人镜头作为依据，参考模板由软件填回。
        使用本地已验证素材和 local_idea_choices_json 时，提交 fit_timing=true。软件在已验证的源区间内拟合总时长，保留选镜、源起点和顺序，无法容纳时再选素材。
        先读取当前工具指导和已有验证证据。准备精确计划后按现有批准机制执行，成功后继续检查画面。需要人工画面/音频验收时停止并说明具体缺项；不得自动提交验收。未指定配乐时只从已登记、权利明确的本地配乐中提出方案。没有合适配乐时集中询问，不能擅自静音导出或下载。
        \(automaticallyConnect ? "已允许本次新任务首次自动准备并核验 Resolve 本地连接；软件会绑定规范回读的唯一新计划。" : "本次未允许自动启动 Resolve 连接。")
        写入失败、取消或结果未知时只读取现有回执，不能重试写入。工具成功、计划存在和文件导出都不代表画面或音频已经验收。\(useSupportedLandscape ? "用户已明确同意把需求中的其他画幅改为横屏 16:9。" : "")
        """
    }

    /// Conservative parsing: a single explicit duration is safe; multiple time
    /// expressions may describe individual shots and require one total answer.
    static func duration(in text: String) -> (seconds: Double?, needsAnswer: Bool) {
        let normalized = text.replacingOccurrences(of: "半分钟", with: "30秒")
        let pattern = #"([-+]?[0-9]+(?:\.[0-9]+)?|[零〇一二两三四五六七八九十百千]+)\s*(分钟|分半|小时|秒钟|秒|minutes?|mins?|seconds?|secs?|hours?|hrs?|s\b)"#
        let regex = try! NSRegularExpression(pattern: pattern, options: .caseInsensitive)
        let matches = regex.matches(in: normalized, range: NSRange(normalized.startIndex..., in: normalized))
        guard !matches.isEmpty else { return (nil, false) }
        guard matches.count == 1, let numberRange = Range(matches[0].range(at: 1), in: normalized),
              let unitRange = Range(matches[0].range(at: 2), in: normalized) else { return (nil, true) }
        let number = String(normalized[numberRange])
        guard let value = Double(number) ?? chineseNumber(number) else { return (nil, true) }
        let unit = normalized[unitRange].lowercased()
        let seconds = unit == "分半" ? value * 60 + 30 :
            (unit == "分钟" || unit.hasPrefix("min") ? value * 60 :
                (unit == "小时" || unit.hasPrefix("h") ? value * 3600 : value))
        // A suffix such as “一分钟半” must not silently become 60 seconds.
        let end = matches[0].range.location + matches[0].range.length
        if end < (normalized as NSString).length,
           (normalized as NSString).substring(from: end).hasPrefix("半") { return (nil, true) }
        return seconds > 0 && seconds <= 3600 ? (seconds, false) : (nil, true)
    }

    private static func chineseNumber(_ text: String) -> Double? {
        let digits: [Character: Int] = ["零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
                                      "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9]
        let units: [Character: Int] = ["十": 10, "百": 100, "千": 1000]
        var sum = 0, digit = 0, lastUnit = 10000, previousDigit: Int?
        for character in text {
            if let value = digits[character] {
                if let previousDigit, previousDigit != 0 { return nil }
                digit = value; previousDigit = value
            }
            else if let unit = units[character], unit < lastUnit {
                sum += (digit == 0 ? 1 : digit) * unit; digit = 0; lastUnit = unit; previousDigit = nil
            } else { return nil }
        }
        return Double(sum + digit)
    }
}

/// Memory-only, one-task progress. It never calls allowOnce and never stores a
/// human review. A canonical stage is attempted at most once, even on failure.
struct OneSentenceProductionSession {
    let id: UUID
    let configuration: AppConfiguration
    let intake: MontageProductionDraft
    let existingJobIDs: Set<String>
    let automaticallyConnect: Bool
    let productionModel: ProductionModelBinding?
    let pictureModel: ProductionModelBinding?
    let delivery: OneSentenceDelivery
    let frameRate: ProductionFrameRate
    let exportFormat: ProductionExportFormat
    let musicMode: GuidedMusicMode?
    let initialSelectedJobID: String?
    let initialSelectedPlan: OneSentencePreparedPlan?
    var preparedPlan: OneSentencePreparedPlan?
    var priorToolIDs: Set<String> = []
    var priorToolSnapshot: [String: ClaudeToolActivity] = [:]
    var preplanFrozenActivities: [String: ClaudeToolActivity] = [:]
    var jobID: String?
    var planPath: String?
    var planSHA: String?
    var connectionAttempted = false
    var attemptedStages: Set<String> = []
    var pausedForReview = false
    var waitingForInput = false
    var awaitingPreplanAnswer = false
    private(set) var claimedProductionWorkbench = false
    var promptedStages: Set<String> = []
    var childCount = 0

    init(draft: OneSentenceProductionDraft, state: MontageOrchestrationState, productionModel: ProductionModelBinding? = nil,
         pictureModel: ProductionModelBinding? = nil) {
        id = draft.id; configuration = draft.configuration
        intake = MontageProductionDraft(state: state)
        existingJobIDs = draft.existingJobIDs
        initialSelectedJobID = draft.initialSelectedJobID
        initialSelectedPlan = draft.initialSelectedPlan
        automaticallyConnect = draft.automaticallyConnect
        self.productionModel = productionModel
        self.pictureModel = pictureModel
        delivery = .infer(from: draft.request)
        frameRate = draft.frameRate
        exportFormat = draft.exportFormat
        musicMode = draft.musicMode
    }

    func matchesProductionPreferences(_ job: OpenMontageJob) -> Bool {
        delivery.matches(job)
            && (job.finishingIntent?.timelineFrameRate ?? "source") == frameRate.rawValue
            && (job.finishingIntent?.exportFormat ?? "hevc") == exportFormat.rawValue
            && job.finishingIntent?.musicMode == musicMode
            && job.productionModel == productionModel && job.pictureModel == pictureModel
    }

    func matchesInitialSelection(_ selected: OpenMontageJob?) -> Bool {
        guard selected?.id == initialSelectedJobID else { return false }
        if let selected {
            return initialSelectedPlan == OneSentencePreparedPlan(path: selected.planPath, sha256: selected.planSHA256)
        }
        return initialSelectedPlan == nil
    }

    /// Waiting preserves conversation only. It grants no write, review or
    /// connection authority. The closed reads cannot prepare or alter a job.
    func canAwaitPreplanAnswer(jobs: [OpenMontageJob], selected: OpenMontageJob?,
                              activities: [ClaudeToolActivity]) -> Bool {
        guard jobID == nil, preparedPlan == nil, !connectionAttempted,
              attemptedStages.isEmpty, childCount == 0,
              Set(jobs.map(\.id)) == existingJobIDs, matchesInitialSelection(selected) else { return false }
        let current = Dictionary(uniqueKeysWithValues: activities.map { ($0.id, $0) })
        guard priorToolSnapshot.allSatisfy({ current[$0.key] == $0.value }),
              preplanFrozenActivities.allSatisfy({ current[$0.key] == $0.value }),
              Set(priorToolSnapshot.keys) == priorToolIDs else { return false }
        let readOnlyNames: Set<String> = [
            "mcp__montage-engine__montage_capabilities",
            "mcp__montage-engine__montage_read_openmontage_guidance",
            "mcp__montage-engine__montage_search_local_semantic_index",
            "mcp__montage-engine__montage_list_music_library",
        ]
        return activities.filter { !priorToolIDs.contains($0.id) }.allSatisfy {
            $0.state == .succeeded && readOnlyNames.contains($0.name)
        }
    }

    mutating func bindNewJob(_ jobs: [OpenMontageJob], selected: OpenMontageJob?) -> Bool {
        if let jobID { return selected?.id == jobID && selected?.planPath == planPath && selected?.planSHA256 == planSHA }
        let newJobs = jobs.filter { !existingJobIDs.contains($0.id) }
        guard newJobs.count == 1, let job = newJobs.first, job.id == selected?.id, job.canExecute,
              matchesProductionPreferences(job),
              preparedPlan == OneSentencePreparedPlan(path: job.planPath, sha256: job.planSHA256) else { return false }
        jobID = job.id; planPath = job.planPath; planSHA = job.planSHA256
        return true
    }

    mutating func claimConnection(job: OpenMontageJob) -> Bool {
        guard automaticallyConnect, !connectionAttempted, job.id == jobID,
              job.planPath == planPath, job.planSHA256 == planSHA, job.canExecute else { return false }
        connectionAttempted = true
        return true
    }

    mutating func claimProductionWorkbench(for job: OpenMontageJob) -> Bool {
        let readyForHDR = delivery == .dolbyVision && job.requestsDolbyVision
            && job.canRenderPreview && !job.requiresSourceColorInspection
        let readyForSelectedModel = (productionModel != nil || pictureModel != nil || musicMode != nil)
            && (job.canInspectPictureAI || job.canRenderPreview)
        guard !claimedProductionWorkbench, !waitingForInput, !awaitingPreplanAnswer, job.isOfficialResolve,
              matchesProductionPreferences(job), readyForHDR || readyForSelectedModel,
              !existingJobIDs.contains(job.id), job.id == jobID,
              job.planPath == planPath, job.planSHA256 == planSHA,
              preparedPlan == OneSentencePreparedPlan(path: job.planPath, sha256: job.planSHA256) else { return false }
        claimedProductionWorkbench = true
        pausedForReview = false
        return true
    }

    static func canStartOfficialInitialConnection(_ status: ResolveConnection?,
                                                  configuration: AppConfiguration, job: OpenMontageJob) -> Bool {
        guard let status, status.matches(configuration, job: job),
              job.resolveBackend == ResolveConnection.officialBackend, job.canExecute,
              status.state == "not_running", status.nativeWritePending == false,
              status.productionCommands?.isEmpty == false else { return false }
        return true
    }

    static func canStartInitialConnection(_ status: InternalResolveConnection?, job: OpenMontageJob) -> Bool {
        guard let status, status.unresolvedCount == 0, status.assemblyHandoff == nil,
              job.canExecute else { return false }
        if status.state == "waiting_start" { return status.planPath == job.planPath }
        if status.recoveryScope == "independent_fresh_task" {
            return status.canPrepare && ["verified", "code_changed"].contains(status.state)
                && status.planPath != nil && status.planPath != job.planPath
        }
        // A stopped/expired idle session belongs to its retained old task. A
        // separately receipt-bound new plan may prepare its own connection;
        // no old execution or approval is transferred by replacing the pointer.
        return status.canPrepare && ["unconfigured", "stopped", "expired", "cancelled", "code_changed"].contains(status.state)
    }

    static func canFinishCompletedConnection(_ status: InternalResolveConnection?,
                                            newJob: OpenMontageJob, priorJob: OpenMontageJob) -> Bool {
        guard let status else { return false }
        return status.state == "verified" && status.canVerify && status.unresolvedCount == 0
            && status.recoveryScope == nil && status.assemblyHandoff == nil
            && newJob.canExecute && newJob.id != priorJob.id && newJob.planPath != priorJob.planPath
            && status.planPath == priorJob.planPath && priorJob.finalStatus == "completed"
    }

    /// Called only from AppModel's canonical parent/child handoff, not a UI
    /// selection or a model-authored path. New copies require their own review.
    mutating func followCanonicalChild(parent: OpenMontageJob, child: OpenMontageJob) {
        guard parent.id == jobID, parent.planPath == planPath, parent.planSHA256 == planSHA,
              child.id != parent.id, childCount < 4, matchesProductionPreferences(child),
              (parent.sourceColorExecutionStatus == "source_color_applied_pending_picture_review" &&
               parent.sourceColorChildPlanPath == child.planPath) ||
              (parent.styleExecutionStatus == "styled_variant_pending_review" && parent.styledJobID == child.id) ||
              child.isCaptureContinuation(of:parent) else { return }
        jobID = child.id; planPath = child.planPath; planSHA = child.planSHA256
        pausedForReview = false; childCount += 1
    }

    mutating func noteToolAttempts(_ activities: [ClaudeToolActivity], jobID: String, renderGeneration: Int = 0) {
        for activity in activities {
            let stage: String?
            switch AppModel.MontageEngineTool(toolName: activity.name) {
            case .executeOpenMontageEdit: stage = "assemble"
            case .inspectOpenMontagePicture: stage = "capture"
            case .createCaptureContinuation: stage = "capture_continuation"
            case .prepareOpenMontageMusic: stage = "finish"
            case .applyOpenMontageMusic: stage = "music"
            case .reconcileOpenMontageMusic: stage = "music_reconciliation"
            case .reconcileOpenMontageDeliverySettings: stage = "delivery_settings_recovery"
            case .reconcileOpenMontageCompletedDelivery: stage = "completed_delivery_recovery"
            case .reconcileOpenMontageDeliveryStart: stage = "delivery_start_recovery"
            case .renderOpenMontageFinal: stage = "render:\(renderGeneration)"
            default: stage = nil
            }
            if let stage { attemptedStages.insert(jobID + ":" + stage) }
        }
    }

    mutating func nextPrompt(for job: OpenMontageJob) -> String? {
        guard job.id == jobID, job.planPath == planPath, job.planSHA256 == planSHA else { return nil }
        // Existing picture evidence survives a failed color attempt, but it
        // cannot authorize automatic music or export progression.
        guard !job.requiresSourceColorInspection,
              !(job.canRenderPreview && (job.requestsDolbyVision || job.awaitsCreativeGrade)) else {
            waitingForInput = false
            pausedForReview = false
            return nil
        }
        let step: String
        let instruction: String
        if musicMode != nil, OpenMontageProductionFlow(job: job).action == .chooseMusic {
            waitingForInput = false
            pausedForReview = false
            return nil
        }
        if ["required","published"].contains(job.captureContinuationState ?? "") {
            step = "capture_continuation"
            instruction = "原采帧已封存。使用 montage_create_openmontage_capture_continuation 创建或打开绑定当前计划的独立续接任务；此步只发布本地记录，不重放原采帧、不继承旧审片批准。在新任务重新核验调色和时间范围后再提取画面。"
        } else if job.canReconcileCompletedDelivery {
            step = "completed_delivery_recovery"
            instruction = "对当前精确计划申请 montage_reconcile_openmontage_completed_delivery 批准，核对已有成片并导出一份本地诊断调色项目，保留原未知记录。不得新建或重启渲染；失败即停止，成功后等待用户完整播放和听审确认。"
        } else if job.canReconcileDeliveryStart {
            step = "delivery_start_recovery"
            instruction = "旧启动在调用渲染前停止。申请 montage_reconcile_openmontage_delivery_start 精确计划批准，封存证明并保留旧队列；不重启或删除旧任务。规范回读完成后，单独申请新导出批准，使用新目录与任务 ID；失败即停止。"
        } else if job.canReconcileDeliverySettings {
            step = "delivery_settings_recovery"
            instruction = "当前导出在入队前停止。对精确计划申请 montage_reconcile_openmontage_delivery_settings 批准，归档旧异常并准备独立尝试；本步不渲染。规范回读后再单独申请新导出批准，失败即停止。"
        } else if job.canReconcileMusic {
            step = "music_reconciliation"
            instruction = "已有配乐等待独立核对。对当前精确计划申请 montage_reconcile_openmontage_music 批准，保存本地证明并恢复交付记录；不重复导入或追加，失败后停止。"
        } else if job.canExecute {
            step = "assemble"
            instruction = "计划已规范回读。继续对当前精确计划申请执行批准并组装新副本，然后提取画面检查帧。"
        } else if job.canInspectPicture && !job.canRenderPreview && !job.canConfirmPictureReview {
            step = "capture"
            instruction = "组装已规范回读。继续提取当前副本画面检查帧，等待用户真实审片。"
        } else if job.canRenderPreview && job.musicStatus == nil && job.musicApplyStatus == nil && job.finalStatus == nil {
            step = "finish"
            instruction = "当前副本画面已规范确认。继续核对技术色彩需求，再从已登记且权利明确的本地配乐提出并准备方案；没有合适配乐时集中询问用户。沿用工具批准与新副本审片机制。"
        } else if job.canRenderPreview && job.canApplyMusic && job.musicApplyStatus == nil {
            step = "music"
            instruction = "本地配乐准备已规范回读。继续对当前配乐收据申请导入批准，再按实际音频模式导出，等待用户播放和听音确认。"
        } else if job.canRenderFinal && job.musicApplyStatus == "soundtrack_applied_pending_listening_render" && job.finalStatus == nil {
            step = "render:\(job.finalAttemptGeneration ?? 0)"
            instruction = "配乐导入已规范回读。继续申请导出带已准备配乐的成片，等待用户播放、听音与最终确认。"
        } else {
            pausedForReview = job.canConfirmPictureReview || job.canConfirmFinal
            return nil
        }
        let key = job.id + ":" + step
        guard !attemptedStages.contains(key) else { waitingForInput = false; return nil }
        guard promptedStages.insert(key).inserted else { waitingForInput = true; return nil }
        waitingForInput = false
        pausedForReview = false
        return "本次已确认的制作任务自动衔接：\(instruction) 不重复已完成操作。未知结果先读回，不自动重试写入；不要代替用户提交画面或音频验收。"
    }
}

/// Navigation evidence from one successful prepare receipt, never authority.
struct OneSentencePreparedPlan: Equatable, Sendable {
    let path: String
    let sha256: String

    static func extract(from content: String, toolName: String) -> Self? {
        guard toolName == "mcp__montage-engine__montage_prepare_openmontage_edit",
              content.utf8.count <= 8_000_000,
              let data = content.data(using: .utf8),
              var value = try? JSONDecoder().decode(JSONValue.self, from: data) else { return nil }
        if case .array(let blocks) = value {
            guard blocks.count == 1, case .object(let block) = blocks[0],
                  case .string("text")? = block["type"], case .string(let text)? = block["text"],
                  let nested = text.data(using: .utf8),
                  let envelope = try? JSONDecoder().decode(JSONValue.self, from: nested) else { return nil }
            value = envelope
        }
        guard case .object(let envelope) = value, case .bool(true)? = envelope["ok"],
              envelope["error"] == nil || envelope["error"] == .null,
              case .object(let result)? = envelope["result"],
              case .string("assembly_plan_ready")? = result["status"],
              case .string(let path)? = result["plan_path"], path.hasPrefix("/"),
              !path.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }),
              URL(fileURLWithPath: path).standardizedFileURL.path == path,
              case .string(let sha)? = result["plan_sha256"], sha.count == 64,
              sha.allSatisfy({ "0123456789abcdef".contains($0) }) else { return nil }
        return Self(path: path, sha256: sha)
    }
}
