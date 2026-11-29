import SwiftUI
import AppKit
import AVKit
import ImageIO
import UniformTypeIdentifiers

/// A failed read is not evidence of an empty workspace. Cached jobs remain
/// visible, but never count as a successful refresh or new execution approval.
enum OpenMontageJobsReadback: Equatable {
    case notLoaded, loading, ready
    case failed(String)

    var emptyMessage: String {
        switch self {
        case .notLoaded: return "尚未读取本工作区的制作任务。请刷新；这不表示已有项目不存在。"
        case .loading: return "正在读取已有任务…不会重新执行剪辑。"
        case .ready: return "尚无项目。可在对话中准备剪辑，或导入已有 OpenMontage 项目目录。"
        case .failed: return "任务读取失败，尚不能确认本工作区有哪些项目。本次读取没有删除项目或文件；检查本地配置后再刷新。"
        }
    }

    func activityMessage(isBusy: Bool, conversationRunning: Bool = false) -> String? {
        if conversationRunning {
            return "对话任务正在进行；结束后可切换入口和制作设置。"
        }
        guard isBusy else { return nil }
        if self == .loading {
            return "正在读取已有制作任务；完成后可继续操作。不会重新执行剪辑。"
        }
        return "正在处理当前操作；完成后可继续操作。"
    }

    func notice(hasCachedJobs: Bool) -> String? {
        guard hasCachedJobs else { return nil }
        switch self {
        case .notLoaded: return "配置已变化，显示的是上次读回的任务；请重新刷新。"
        case .loading: return "正在刷新任务，暂时保留上次读回的结果。"
        case .ready: return nil
        case .failed: return "任务刷新失败，保留上次读回的结果；尚未确认最新状态。不会自动重新执行剪辑。"
        }
    }
}
enum OpenMontageReferenceFraming: String, CaseIterable, Identifiable {
    case uniform16x9 = "uniform_16_9"
    case followReference = "follow_reference"
    case followReferenceAnimation = "follow_reference_animation"
    case followReferencePosition = "follow_reference_position"

    var id: String { rawValue }
    var label: String {
        switch self {
        case .uniform16x9: return "统一 16:9"
        case .followReference: return "跟随参考画幅"
        case .followReferenceAnimation: return "跟随参考画框缩放"
        case .followReferencePosition: return "跟随参考画框平移"
        }
    }
    var explanation: String {
        switch self {
        case .uniform16x9:
            return "保留参考切点和节奏，不复制灰底小画框，不额外裁切宽幅素材。有限 SDR 参考配色在独立风格版本准备和应用，基础组装不自动调色。"
        case .followReference:
            return "复制已测量的静态横框、竖框或方框；画面会缩小，居中裁切可能移除边缘主体。"
        case .followReferenceAnimation:
            return "复制静态画框和固定中心、同画幅缩放的三个测量样本；不复原任意移动、旋转或原始缓动。居中裁切可能移除边缘主体，需要检查新画面与播放。"
        case .followReferencePosition:
            return "复制静态画框和固定大小、输出空间平移的三个测量样本；不复原原始轨迹、旋转或缓动。画框与遮罩共用原生路径，需要检查新画面与播放。"
        }
    }
}

enum OpenMontageTexture: String, CaseIterable, Identifiable {
    case none, subtleGrain = "subtle_grain"

    var id: String { rawValue }
    var label: String { self == .none ? "不添加纹理" : "轻微胶片颗粒" }
    var explanation: String {
        self == .none ? "保留素材原有质感。"
            : "在独立 SDR 风格版本追加 Resolve 原生颗粒；这是可选预设，不是对参考颗粒的自动测量。需要重新检查新画面。"
    }
}

private func sourceColorPreparationReason(_ code: String) -> String {
    switch code {
    case "picture_review_required": "需要先完成当前副本的画面检查。"
    case "unsupported_pipeline": "当前色彩管线需要独立验证；此方案尚不能用于 HDR 或色彩管理项目。"
    case "source_profile_needs_evidence": "部分源的色彩标签缺失或冲突，需要核验。"
    case "native_recipe_unverified": "源色彩转换配方尚未通过 Resolve 原生验证。"
    case "technical_target_pipeline_unverified": "当前时间线与输出色彩设置尚未匹配已验证的技术转换目标。"
    default: "准备状态需要核验，请查看本地准备收据。"
    }
}

struct OpenMontageFinishingIntent: Codable, Equatable {
    let filmType: String
    let evidenceCuts: [Int]
    let creativeDirection: String
    let delivery: String
    let styleCard: OpenMontageStyleCard?
    var timelineFrameRate: String? = nil
    var exportFormat: String? = nil
    var musicMode: GuidedMusicMode? = nil
    var musicMood: String? = nil

    enum CodingKeys: String, CodingKey {
        case filmType = "film_type", evidenceCuts = "evidence_cuts"
        case creativeDirection = "creative_direction", delivery, styleCard = "style_card"
        case timelineFrameRate = "timeline_frame_rate", exportFormat = "export_format"
        case musicMode = "music_mode", musicMood = "music_mood"
    }
}

struct OpenMontageStyleCard: Codable, Equatable {
    let palette: String
    let whiteBalance: String
    let contrastDensity: String
    let blackPoint: String
    let highlightBehavior: String
    let saturation: String
    let skinHandling: String
    let texture: String
    let hdrConstraints: String

    enum CodingKeys: String, CodingKey {
        case palette, saturation, texture
        case whiteBalance = "white_balance", contrastDensity = "contrast_density", blackPoint = "black_point"
        case highlightBehavior = "highlight_behavior", skinHandling = "skin_handling", hdrConstraints = "hdr_constraints"
    }
}

struct OpenMontageFinishingEvidence: Codable, Equatable {
    struct Clip: Codable, Equatable, Identifiable {
        var id: Int { cutIndex }
        let cutIndex: Int
        let summary: String

        enum CodingKeys: String, CodingKey { case cutIndex = "cut_index", summary }
    }

    let clips: [Clip]
    let requestedCutCount: Int

    enum CodingKeys: String, CodingKey { case clips, requestedCutCount = "requested_cut_count" }
}

struct OpenMontageJob: Codable, Equatable, Identifiable {
    var id: String { jobID }
    let jobID: String
    let planPath: String
    let planSHA256: String
    let status: String
    let shotCount: Int
    let durationSeconds: Double
    let deferredComponents: [String]
    let semanticConfirmationRequired: Bool
    var productionModel: ProductionModelBinding? = nil
    var pictureModel: ProductionModelBinding? = nil
    var pictureProvider: ProductionModelBinding? {
        let binding = pictureModel ?? productionModel
        return binding == .builtIn ? nil : binding
    }
    var pictureService: String { (pictureProvider ?? .builtIn).host }
    var pictureModelID: String { (pictureProvider ?? .builtIn).model }
    let finishingIntent: OpenMontageFinishingIntent?
    let finishingEvidence: OpenMontageFinishingEvidence?
    let technicalBaselineReceiptPath: String?
    let colorBalanceStatus: String?
    let colorBalanceReceiptPath: String?
    let colorBalanceExecutionStatus: String?
    let colorBalanceRevisionAttempted: Bool?
    let colorBalanceExecutionReceiptPath: String?
    let colorBalanceReviewReceiptPath: String?
    let creativeFinishingStatus: String?
    let creativeFinishingReceiptPath: String?
    var creativeTexturePolicy: String? = nil
    let projectName: String?
    let timelineName: String?
    let projectID: String?
    let workingTimelineID: String?
    let projectExport: String?
    let pictureCheckStatus: String?
    let pictureCheckMethod: String?
    let pictureCheckAIReportPath: String?
    let picturePreview: String?
    let previewStatus: String?
    let pictureFrames: [OpenMontageReviewFrame]?
    let frameCaptureReceipt: String?
    let pictureAI: OpenMontagePictureAI?
    let musicStatus: String?
    let soundtrackPath: String?
    let musicReceiptPath: String?
    let musicLoop: Bool?
    let musicSourceKind: String?
    let musicReferenceAudioTreatment: String?
    let musicApplyStatus: String?
    let musicApplyReceiptPath: String?
    let musicReconciliationState: String?
    let musicReconciliationMessage: String?
    let finalStatus: String?
    let finalAttemptGeneration: Int?
    let finalOutput: String?
    let finalReceiptPath: String?
    let finalAudioMode: String?
    let finalCanReinspect: Bool?
    let referenceStyleAvailable: Bool?
    let styleStatus: String?
    let sourceColorStatus: String?
    let sourceColorReceiptPath: String?
    var hdrTechnicalCanPrepare: Bool? = nil
    var hdrTechnicalReceiptPath: String? = nil
    var hdrManagedCanPrepare: Bool? = nil
    var hdrManagedStatus: String? = nil
    var hdrManagedReceiptPath: String? = nil
    var hdrManagedUnverifiedCuts: [Int]? = nil
    var hdrManagedWorkCanApply: Bool? = nil
    var hdrManagedWorkStatus: String? = nil
    var hdrManagedWorkReceiptPath: String? = nil
    var hdrManagedReviewStatus: String? = nil
    var hdrManagedReviewReceiptPath: String? = nil
    var hdrManagedReviewPeakExceeded: Bool? = nil
    var hdrManagedPeakCanRevise: Bool? = nil
    var hdrCreativeStatus: String? = nil
    var hdrCreativeReceiptPath: String? = nil
    var hdrCreativePeakExceeded: Bool? = nil
    var hdrCreativeFilmType: String? = nil
    var hdrDolbyStatus: String? = nil
    var hdrDolbyReceiptPath: String? = nil
    var hdrMasterStatus: String? = nil
    var hdrMasterOutputPath: String? = nil
    var hdrMasterReceiptPath: String? = nil
    var compactDeliveryPath: String? = nil
    var compactDeliveryReceiptPath: String? = nil

    var canMakeCompactDelivery: Bool {
        isOfficialResolve && compactDeliveryPath == nil
            && [nil, "hevc"].contains(finishingIntent?.exportFormat)
            && (hdrMasterOutputPath != nil || finalOutput != nil)
    }
    var hdrNativeCanApply: Bool? = nil
    var hdrNativeStatus: String? = nil
    var hdrNativeReceiptPath: String? = nil
    var hdrPQReviewStatus: String? = nil
    var hdrPQReviewReceiptPath: String? = nil
    var hdrPQMasteringPeakExceeded: Bool? = nil
    let sourceColorKnownCount: Int?
    let sourceColorTotalCount: Int?
    let sourceColorBlockers: [String]?
    let sourceColorExecutionStatus: String?
    let sourceColorExecutionPath: String?
    let sourceColorChildPlanPath: String?
    let sourceColorResumePhase: String?
    let sourceColorResumeCut: Int?
    let sourceColorPreparationStatus: String?
    let sourceColorPreparationPath: String?
    let sourceColorPreparationBlockers: [String]?
    let styleReceiptPath: String?
    let styleReadyCount: Int?
    let styleTotalCount: Int?
    let styleLayoutCount: Int?
    let styleLayoutStatus: String?
    let styleFramingPolicy: String?
    let styleExecutionStatus: String?
    let styleExecutionReceiptPath: String?
    let styledJobID: String?
    let isStyleVariant: Bool?
    let isSourceColorVariant: Bool?
    let styleComparisonFrames: [OpenMontageStyleFrame]?
    let styleReviewStatus: String?
    let styleReprepareRequired: Bool?
    let styleMatchingPolicy: String?
    let rhythmSourceJobID: String?
    let rhythmChanges: [OpenMontageRhythmChange]?
    let rhythmMethod: String?
    let rhythmMusicRequest: OpenMontageRhythmMusic?
    let rhythmAlignment: OpenMontageRhythmAlignment?
    let revisionParentJobID: String?
    let executionRecordPath: String?
    let executionFailureMessage: String?
    var isEffectsVariant: Bool? = nil
    var effectsCount: Int? = nil
    var effectsFrameCount: Int? = nil
    var effectsPreparationStatus: String? = nil
    var effectsReceiptPath: String? = nil
    var effectsPreparedCount: Int? = nil
    var effectsExecutionStatus: String? = nil
    var effectsExecutionReceiptPath: String? = nil
    var effectsJobID: String? = nil
    var nativeRecoveryStatus: String? = nil
    var nativeRecoveryReceiptPath: String? = nil
    var nativeRecoveryPreparationSHA256: String? = nil
    var isRetimeVariant: Bool? = nil
    var retimeStyleApplied: Bool? = nil
    var retimeCount: Int? = nil
    var retimeFrameCount: Int? = nil
    var retimePreparationStatus: String? = nil
    var retimeReceiptPath: String? = nil
    var retimePreparedCount: Int? = nil
    var retimeExecutionStatus: String? = nil
    var retimeExecutionReceiptPath: String? = nil
    var retimeJobID: String? = nil
    var styleTexturePolicy: String? = nil
    var styleTextureCount: Int? = nil
    var resolveBackend: String? = nil
    var officialRecoveredDelivery: Bool? = nil
    var officialColorDelivery: Bool? = nil
    var supportsOfficialColorDelivery: Bool { officialColorDelivery == true || officialRecoveredDelivery == true }
    var captureContinuationState: String? = nil
    var captureContinuationJobID: String? = nil
    var captureContinuationSourceJobID: String? = nil

    var isOfficialResolve: Bool { resolveBackend == "blackmagic-official-stdio-v1" }

    func isCaptureContinuation(of parent: OpenMontageJob) -> Bool {
        let expected = URL(fileURLWithPath:parent.planPath).deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent(id).appendingPathComponent("assembly-plan.json").path
        return isOfficialResolve && parent.isOfficialResolve && id != parent.id &&
            id.range(of:"^openmontage-app-[0-9a-f]{32}$",options:.regularExpression) != nil &&
            parent.captureContinuationState == "published" && parent.captureContinuationJobID == id &&
            captureContinuationSourceJobID == parent.id && planSHA256 == parent.planSHA256 && planPath == expected &&
            parent.projectID?.isEmpty == false && parent.workingTimelineID?.isEmpty == false &&
            projectID == parent.projectID && workingTimelineID == parent.workingTimelineID
    }

    var requiresColorReview: Bool { isStyleVariant == true || isSourceColorVariant == true }

    func pictureObservationPrompt(for frame: OpenMontageReviewFrame) -> String {
        if frame.isEffectComposite {
            return requiresColorReview ? "转场观察：颜色、叠加画面、衔接、画幅及黑屏检查"
                : "转场观察：叠加画面、衔接、画幅及黑屏检查"
        }
        return requiresColorReview ? "此帧观察：颜色、方向、镜像、画幅裁切及主体保留"
            : "此帧观察：方向、镜像及构图边缘"
    }

    var pictureConfirmationLabel: String {
        if isEffectsVariant == true { return "我已查看此帧，颜色、衔接和画幅可接受，无待修问题" }
        if isStyleVariant == true { return "我已对照参考和原帧，颜色、画幅和裁切可接受，几何无待修问题" }
        return requiresColorReview ? "我已查看此帧，颜色可接受、方向正确、镜像已核对、构图无待修问题"
            : "我已查看此帧，方向正确、镜像已核对、构图无待修问题"
    }

    var canPrepareRetimes: Bool {
        !isOfficialResolve && canRenderPreview && isRetimeVariant != true && isEffectsVariant != true &&
            (styleLayoutCount ?? 0) == 0 &&
            retimePreparationStatus != "preparing" && retimeExecutionStatus != "started"
    }
    var canExecuteRetimes: Bool {
        canPrepareRetimes && retimePreparationStatus == "retime_prepared_pending_native_import" &&
            retimeReceiptPath != nil && (retimePreparedCount ?? 0) > 0 && retimeExecutionStatus == nil
    }

    var canPrepareEffects: Bool {
        !isOfficialResolve && !requiresSourceColorInspection && canRenderPreview && isEffectsVariant != true &&
            (styleLayoutCount ?? 0) == 0 &&
            effectsPreparationStatus != "preparing" && effectsExecutionStatus != "started"
    }
    var canExecuteEffects: Bool {
        canPrepareEffects && effectsPreparationStatus == "effects_prepared_pending_native_import" &&
            effectsReceiptPath != nil && (effectsPreparedCount ?? 0) > 0 && effectsExecutionStatus == nil
    }

    var styleFramingSummary: String {
        if isWordCardColorVariant { return "保留原画幅，颜色以本版本的画面检查为准。" }
        if let value = styleFramingPolicy, let framing = OpenMontageReferenceFraming(rawValue: value) {
            return framing.label + "：" + framing.explanation
        }
        return "历史方案，实际画幅以原回执和画面为准。选择新画幅需重新准备，不修改旧版。"
    }

    var styleTextureSummary: String {
        guard let policy = styleTexturePolicy, let texture = OpenMontageTexture(rawValue: policy) else {
            return "历史方案的纹理以原回执为准。"
        }
        guard texture != .none else { return texture.label }
        let check = pictureCheckStatus == "verified_existing" ? "当前画面检查已完成；成片确认以导出回执为准。" : "新版仍需画面检查。"
        return "轻微胶片颗粒 · \(styleTextureCount ?? 0) 个镜头；" + check
    }

    var projectDisplayTitle: String {
        if let filmType = finishingIntent?.filmType.trimmingCharacters(in: .whitespacesAndNewlines), !filmType.isEmpty {
            return filmType + " · " + jobID.suffix(8)
        }
        let route = referenceStyleAvailable == true ? "参考复刻" : "素材剪辑"
        return route + " · " + jobID.suffix(8)
    }

    var workbenchTitle: String {
        let route = referenceStyleAvailable == true ? "参考复刻" : "素材剪辑"
        return "\(route) · \(shotCount) 镜头 · \(String(format: "%.2f", durationSeconds)) 秒 · \(jobID.suffix(8)) · \(statusLabel)"
    }

    var isHistoryMetadataOnly: Bool { status == "history_metadata_only" }

    var deferredComponentsSummary: String? {
        let optionalNames = ["subtitles": "字幕", "end_tag": "片尾"]
        let optional = deferredComponents.compactMap { optionalNames[$0] }
        let assemblyOnly = deferredComponents.filter { optionalNames[$0] == nil }
        var notes: [String] = []
        if !optional.isEmpty { notes.append("可选项：\(optional.joined(separator: "、"))（不阻塞导出）") }
        if !assemblyOnly.isEmpty { notes.append("画面组装未包含：\(assemblyOnly.joined(separator: "、"))；完成情况以当前回执为准") }
        return notes.isEmpty ? nil : notes.joined(separator: "；")
    }

    /// Only a native color execution attempt blocks progression; metadata and
    /// preparation checks do not establish a failed write.
    var requiresSourceColorInspection: Bool {
        ["started", "failed_requires_inspection"].contains(sourceColorExecutionStatus ?? "")
    }

    var canResumePartialColor: Bool {
        isOfficialResolve && shotCount > 0 && (canResumeAfterColorAuthorityRetired ||
            (["last_cut_pending", "checkpoint_pending", "publication_pending"].contains(sourceColorResumePhase ?? "")
             && sourceColorResumeCut == shotCount))
    }

    var canResumeFromOriginalGrades: Bool { sourceColorResumePhase == "originals_verified_pending_duplication" }
    var canResumeAfterColorAuthorityRetired: Bool {
        canResumeFromOriginalGrades || sourceColorResumePhase == "grades_verified_pending_picture"
    }

    var sourceColorInspectionHint: String {
        sourceColorExecutionStatus == "started"
            ? "技术调色已开始，结果尚待核对。打开本地连接检查现有记录，不重复执行；核对后按实际状态继续或新建任务。"
            : "技术调色失败或部分完成，先打开本地连接核对失败与恢复范围，不重复执行。核对后按实际状态新建任务；失败本身不代表已隔离。"
    }

    var canPrepareMusic: Bool {
        if requestsDolbyVision {
            return isOfficialResolve && hdrDolbyStatus == "hdr_dolby_metadata_paired_for_pq_reference" && hdrMasterStatus == nil
        }
        return !awaitsCreativeGrade && !requiresSourceColorInspection && canInspectPicture && finalStatus == nil && musicApplyStatus == nil && (!isOfficialResolve || supportsOfficialColorDelivery)
    }
    var canCreateMusicVersion: Bool {
        !isOfficialResolve && !requiresSourceColorInspection && canRenderPreview && ["completed", "rendered_pending_review"].contains(finalStatus ?? "") &&
            ((finalAudioMode == "picture_only" && musicApplyStatus == nil) ||
             (finalAudioMode == "prepared_music" && musicApplyStatus == "soundtrack_applied_pending_listening_render"))
    }

    var canPrepareEnergyRhythm: Bool {
        !isOfficialResolve && canApplyMusic && musicLoop == false && referenceStyleAvailable != true && isStyleVariant != true && isEffectsVariant != true && isRetimeVariant != true
    }

    var rhythmSummary: String {
        rhythmMethod == "estimated_beat_events_on_nominal_frame_grid"
            ? "独立音乐节拍版：按检测节拍点调整，实际卡点须通过原生时间线与播放检查；原任务保留。"
            : "独立音乐能量节奏版：近似能量变化，不是逐拍卡点；原任务保留。"
    }

    var rhythmAlignmentSummary: String? {
        guard rhythmMethod == "estimated_beat_events_on_nominal_frame_grid" else { return nil }
        return (rhythmAlignment ?? OpenMontageRhythmAlignment(status: "pending_final_check", nativeCuts: nil, encodedAudioWindows: nil)).summary
    }

    var canExecuteStyle: Bool {
        !isOfficialResolve && !requiresSourceColorInspection && canRenderPreview && referenceStyleAvailable == true && isStyleVariant != true &&
            styleStatus == "style_prepared_pending_execution" && styleReceiptPath != nil &&
            hasReadyStyleCandidates && styleExecutionStatus == nil && musicApplyStatus == nil &&
            styleMatchingPolicy == "scene_palette_v2_no_rgb_skin_gate" &&
            styleLayoutStatus != "prepared_pending_bridge_validation"
    }

    private var hasReadyStyleCandidates: Bool {
        (isRetimeVariant != true || (styleFramingPolicy == OpenMontageReferenceFraming.uniform16x9.rawValue && (styleLayoutCount ?? 0) == 0)) &&
            !(styleFramingPolicy == OpenMontageReferenceFraming.uniform16x9.rawValue && (styleLayoutCount ?? 0) > 0) &&
            ((styleReadyCount ?? 0) > 0 || (styleLayoutCount ?? 0) > 0 ||
                (styleTexturePolicy == OpenMontageTexture.subtleGrain.rawValue && styleTextureCount == shotCount)) &&
            (styleTexturePolicy == nil || OpenMontageTexture(rawValue: styleTexturePolicy ?? "") != nil) &&
            (styleFramingPolicy == nil || OpenMontageReferenceFraming(rawValue: styleFramingPolicy ?? "") != nil) &&
            ((styleLayoutCount ?? 0) == 0 || styleLayoutStatus == "prepared_pending_native_execution")
    }

    var canCreateStyleAfterFailure: Bool {
        !isOfficialResolve && !requiresSourceColorInspection && canRenderPreview && referenceStyleAvailable == true && isStyleVariant != true &&
            styleStatus == "style_prepared_pending_execution" && styleReceiptPath != nil &&
            hasReadyStyleCandidates && ["failed_requires_inspection", "style_rejected"].contains(styleExecutionStatus ?? "") &&
            styleReprepareRequired != true && musicApplyStatus == nil && styleMatchingPolicy == "scene_palette_v2_no_rgb_skin_gate" &&
            styleLayoutStatus != "prepared_pending_bridge_validation"
    }

    var canCreateStyleAfterCompletion: Bool {
        !isOfficialResolve && !requiresSourceColorInspection && canRenderPreview && referenceStyleAvailable == true && isStyleVariant != true &&
            styleStatus == "style_prepared_pending_execution" && styleReceiptPath != nil &&
            hasReadyStyleCandidates && styleExecutionStatus == "style_completed" &&
            styleReprepareRequired == false && musicApplyStatus == nil &&
            styleMatchingPolicy == "scene_palette_v2_no_rgb_skin_gate"
    }

    var canPrepareStyle: Bool {
        !isOfficialResolve && !requiresSourceColorInspection && canRenderPreview && referenceStyleAvailable == true && styleStatus != "preparing" &&
            isStyleVariant != true && ["", "failed_requires_inspection", "style_rejected", "style_completed"].contains(styleExecutionStatus ?? "")
    }

    var canRejectStyle: Bool {
        isStyleVariant == true && isEffectsVariant != true && (isRetimeVariant != true || retimeStyleApplied == true) && revisionParentJobID == nil && styleReviewStatus == nil && canInspectPicture &&
            pictureCheckStatus != "verified_existing" && finalStatus == nil && canConfirmPictureReview
    }

    var canExecute: Bool { status == "assembly_plan_ready" && nativeRecoveryStatus == nil }
    var canRecoverNative: Bool {
        !isOfficialResolve && status == "assembly_plan_ready" && nativeRecoveryStatus == "prepared_pending_native_import" &&
            nativeRecoveryReceiptPath?.isEmpty == false && nativeRecoveryPreparationSHA256?.isEmpty == false
    }
    var executionConfirmation: String {
        if canRecoverNative {
            return "将所选最终原生快照导入独立的新 Resolve 项目，再创建工作副本，恢复保存的镜头、调色、转场、画幅与已绑定配乐，并按准备记录定位素材。不覆盖原项目或素材，不继承旧画面、听审或成片批准；恢复后先重新提取检查帧。"
        }
        return "执行所选计划，在新项目的副本时间线上组装画面。不会覆盖原视频或已有项目；配乐、片尾与成片导出仍需后续完成。"
    }
    var canOpenWorkingCopy: Bool {
        (!isOfficialResolve || supportsOfficialColorDelivery) && status == "assembled_pending_audio_render" &&
            [projectName, timelineName, projectID, workingTimelineID].allSatisfy { $0?.isEmpty == false }
    }
    var canInspectPicture: Bool { status == "assembled_pending_audio_render" && styleReviewStatus != "style_rejected" && captureContinuationState == nil }
    var canRenderPreview: Bool { canInspectPicture && pictureCheckStatus == "verified_existing" }
    var requestsDolbyVision: Bool { finishingIntent?.delivery == "dolby_vision" }
    var awaitsCreativeGrade: Bool { technicalBaselineReceiptPath != nil && finishingIntent?.styleCard != nil }
    var canApplyMusic: Bool {
        !awaitsCreativeGrade && !requiresSourceColorInspection && (!isOfficialResolve || supportsOfficialColorDelivery) && canRenderPreview && finalStatus == nil && musicStatus == "soundtrack_ready_for_listening" &&
            soundtrackPath != nil && musicReceiptPath != nil && musicApplyStatus == nil
    }
    var canReconcileCompletedDelivery: Bool {
        isOfficialResolve && finalStatus == "completed_delivery_recovery_required"
    }
    var canReconcileDeliveryStart: Bool {
        isOfficialResolve && finalStatus == "delivery_start_recovery_required"
    }
    var canReconcileDeliverySettings: Bool {
        isOfficialResolve && finalStatus == "delivery_settings_recovery_required"
    }
    var canRenderFinal: Bool {
        guard !requestsDolbyVision, !awaitsCreativeGrade else { return false }
        if isOfficialResolve {
            return !requiresSourceColorInspection && supportsOfficialColorDelivery && canRenderPreview &&
                musicApplyStatus == "soundtrack_applied_pending_listening_render" &&
                (finalStatus == nil || finalStatus == "publication_recovery_pending")
        }
        return !requiresSourceColorInspection && canRenderPreview && !["started", "reinspecting", "rendered_pending_inspection", "publication_recovery_blocked"].contains(finalStatus ?? "") &&
            (musicApplyStatus == nil || musicApplyStatus == "soundtrack_applied_pending_listening_render")
    }
    var canConfirmFinal: Bool {
        finalStatus == "rendered_pending_review" && finalOutput != nil && finalReceiptPath != nil &&
            ["prepared_music", "picture_only"].contains(finalAudioMode ?? "")
    }
    var canReinspectFinal: Bool {
        canInspectPicture && finalCanReinspect == true && finalReceiptPath != nil &&
            ["failed_requires_inspection", "rendered_pending_inspection", "rendered_pending_review"].contains(finalStatus ?? "")
    }
    var canConfirmPictureReview: Bool {
        guard canInspectPicture, frameCaptureReceipt != nil,
              let frames = pictureFrames, !frames.isEmpty else { return false }
        let clipFrames = frames.filter { !$0.isEffectComposite && !$0.isRetimeExtra }
        let composites = frames.filter(\.isEffectComposite)
        guard clipFrames.count == shotCount * 3, Set(frames.map(\.path)).count == frames.count else { return false }
        if isEffectsVariant == true {
            guard let count = effectsCount, count > 0, let expected = effectsFrameCount,
                  composites.count == expected,
                  composites.allSatisfy({ $0.cutIndex >= 1 && $0.cutIndex < shotCount }) else { return false }
            let groups = Dictionary(grouping: composites, by: \.cutIndex)
            guard groups.count == count && groups.values.allSatisfy({
                (isRetimeVariant == true ? $0.count >= 4 : (4...5).contains($0.count)) &&
                    Set($0.map(\.recordFrame)).count == $0.count
            }) else { return false }
        } else if !composites.isEmpty { return false }
        let speedFrames = frames.filter { $0.retimeSample == true }
        if isRetimeVariant == true {
            guard let count = retimeCount, count > 0, let expected = retimeFrameCount,
                  speedFrames.count == expected,
                  speedFrames.allSatisfy({ (1...shotCount).contains($0.cutIndex) }),
                  frames.filter(\.isRetimeExtra).allSatisfy({ $0.retimeSample == true }) else { return false }
            let groups = Dictionary(grouping: speedFrames, by: \.cutIndex)
            guard groups.count == count && groups.values.allSatisfy({
                $0.count >= 3 && Set($0.map(\.recordFrame)).count == $0.count
            }) else { return false }
        } else if !speedFrames.isEmpty || frames.contains(where: \.isRetimeExtra) { return false }
        if isStyleVariant == true && isEffectsVariant != true && (isRetimeVariant != true || retimeStyleApplied == true) && Set(styleComparisonFrames?.map(\.path) ?? []) != Set(frames.map(\.path)) { return false }
        return (1...shotCount).allSatisfy { index in clipFrames.filter { $0.cutIndex == index }.count == 3 }
    }
    var canReconcileMusic: Bool {
        isOfficialResolve && musicApplyStatus == "official_music_requires_inspection" && finalStatus == nil &&
        ["required", "ready_to_publish", "publication_pending"].contains(musicReconciliationState ?? "")
    }
    var statusLabel: String {
        if styleReviewStatus == "style_rejected" { return "参考风格已拒绝，副本保留；请在原任务重新准备方案" }
        if finalStatus == "completed" { return "成片已导出并确认" }
        if finalStatus == "completed_delivery_recovery_required" { return "导出回执未知，可核对已有成片" }
        if finalStatus == "completed_delivery_recovery_blocked" { return "成片恢复已尝试，需要核查记录" }
        if finalStatus == "delivery_start_recovery_required" { return "启动前检查失败，旧队列任务已保留" }
        if finalStatus == "delivery_settings_recovery_required" { return "导出设置需要恢复，尚未创建渲染任务" }
        if finalStatus == "publication_recovery_pending" { return "成片文件已保留，交付记录待恢复" }
        if finalStatus == "publication_recovery_blocked" { return "交付记录待核对，请勿重复导出" }
        if finalStatus == "rendered_pending_review" { return "成片已导出，待播放确认" }
        if finalStatus == "reinspecting" { return "正在重新检查已有成片，不重新渲染" }
        if finalStatus == "rendered_pending_inspection" { return "成片已渲染，待文件检查" }
        switch status {
        case "history_metadata_only": return "选择后核对任务状态"
        case "assembly_plan_ready": return "剪辑计划已准备，等待执行确认"
        case "assembled_pending_audio_render": return "画面时间线已生成，配乐与导出未完成"
        case "execution_started": return "已开始执行；请刷新查看回执"
        case "execution_failed_requires_inspection", "partial_execution_requires_inspection":
            return "执行未完成，请检查已有项目，不要重复执行"
        default: return status
        }
    }

    /// Guidance only. The existing action guards remain the permission boundary.
    var nextStepHint: String {
        if requiresSourceColorInspection { return sourceColorInspectionHint }
        if styleReviewStatus == "style_rejected" {
            return "下一步：回到原任务重新准备风格方案，不重放这个副本。"
        }
        switch finalStatus {
        case "completed": return "已完成：可播放成片；修改时保留本版，另建版本。"
        case "started", "reinspecting": return "下一步：等待当前导出或文件检查结果，不重复执行。"
        case "completed_delivery_recovery_required": return "下一步：核对已有成片并恢复交付记录；完成后仍需完整播放和听审。"
        case "completed_delivery_recovery_blocked": return "恢复已留存记录，请查看并核查；不要重复恢复或重新启动渲染。"
        case "delivery_start_recovery_required": return "下一步：封存启动前失败记录并核对旧队列，准备独立新导出；本步不启动或删除任务。"
        case "delivery_settings_recovery_required": return "下一步：核对未入队的失败导出，保留旧记录并准备独立新尝试；本步不渲染。"
        case "publication_recovery_pending": return "下一步：恢复已验证的交付记录；不会再次渲染，之后仍需完整看听。"
        case "publication_recovery_blocked": return "下一步：检查已有交付记录和原生会话；不能重复渲染或把未知结果当作完成。"
        case "rendered_pending_review" where canConfirmFinal:
            return finalAudioMode == "prepared_music"
                ? "下一步：播放完整成片，检查画面并听完配乐，再确认。"
                : "下一步：播放完整无声成片，检查画面和结尾，再确认。"
        case "rendered_pending_review": return "下一步：检查成片文件与回执，当前信息不足以播放确认。"
        case "rendered_pending_inspection", "failed_requires_inspection":
            return canReinspectFinal
                ? "下一步：重新检查已有成片文件；不会重新渲染，之后仍需播放确认。"
                : "下一步：查看导出回执并检查已有文件，不能把失败当作完成。"
        default: break
        }
        if canRecoverNative { return "下一步：确认导入原生快照，保留已保存的画面状态；恢复后重新检查。" }
        if canExecute { return "下一步：确认方案，在 Resolve 中生成新的画面时间线。" }
        if requestsDolbyVision && canRenderPreview { return "等待 HDR 调色和 Dolby Vision 元数据验证。" }
        if !canInspectPicture {
            return status == "execution_started"
                ? "下一步：刷新查看执行结果，不重复生成时间线。"
                : "下一步：检查任务回执和已有项目；未确认的执行不要重复。"
        }
        if let musicApplyStatus, musicApplyStatus != "soundtrack_applied_pending_listening_render" {
            return "下一步：检查配乐接入回执，不重复导入，也不直接导出。"
        }
        if !canRenderPreview {
            return canConfirmPictureReview
                ? (isEffectsVariant == true ? "下一步：查看每个镜头的三个独立采样和全部转场合成帧，填写观察，再确认画面。"
                   : "下一步：查看每个镜头的首、中、末帧并填写观察，再确认画面。")
                : "下一步：提取画面检查帧；提取成功不代表画面已通过。"
        }
        if musicApplyStatus == "soundtrack_applied_pending_listening_render" {
            return "下一步：导出带配乐成片，随后完整播放与试听确认。"
        }
        if canApplyMusic { return "下一步：试听已准备的本地配乐，确认后导入工作副本。" }
        return "下一步：选择本地配乐，或明确导出无声成片；参考风格可另建副本。"
    }

    /// Read-only guidance, never a replacement for execution guards or receipts.
    var recoveryAdvice: OpenMontageRecoveryAdvice? {
        if requiresSourceColorInspection {
            return .init(title: sourceColorExecutionStatus == "started" ? "技术调色等待核对" : "技术调色失败待核对",
                         detail: sourceColorInspectionHint, recordPath: sourceColorExecutionPath)
        }
        if ["native_recovery_preparing", "native_recovery_preparation_failed"].contains(nativeRecoveryStatus ?? "") {
            return .init(title: "原生恢复尚未准备完成", detail: executionFailureMessage ?? "请检查恢复准备记录；不会改走硬切组装，也不自动重试。",
                         recordPath: nativeRecoveryReceiptPath ?? executionRecordPath)
        }
        switch status {
        case "execution_started":
            return .init(title: "执行结果待核对", detail: "尚未收到终态回执，不能据此判断进程仍在运行。先刷新结果；若仍无终态，查看尝试记录和 Resolve 中是否已创建项目，不重复生成时间线。", recordPath: executionRecordPath)
        case "execution_failed_requires_inspection", "partial_execution_requires_inspection":
            return .init(title: "时间线生成未完成", detail: executionFailureMessage ?? "旧记录没有保存具体错误原因，不能凭失败状态推断原因。",
                         recordPath: executionRecordPath)
        default: break
        }
        if styleReviewStatus == "style_rejected" || styleExecutionStatus == "style_rejected" {
            return .init(title: "风格版本未被采用", detail: "旧副本保留。回到原任务重新准备方案；需要新风格时另建副本，不继续被拒绝的版本。",
                         recordPath: styleExecutionReceiptPath ?? styleReceiptPath)
        }
        if finalStatus == "failed_requires_inspection" {
            return .init(title: "成片导出未确认成功", detail: canReinspectFinal
                ? "先用“重新检查已有成片”核对保留的文件，不重新渲染。检查通过后仍需播放确认。"
                : "先查看成片回执及输出文件。当前没有可用的重检绑定；需要重新导出时明确确认新文件，旧输出保留，不能把失败直接补成完成。",
                         recordPath: finalReceiptPath)
        }
        if let state = musicApplyStatus, state != "soundtrack_applied_pending_listening_render" {
            return .init(title: "配乐接入未确认完成", detail: canReconcileMusic ? "核对现有音轨并保存独立恢复记录后继续导出；旧异常保留，不重复导入。" : "先核对配乐接入回执和已有音轨；证据不足时保持阻断，不重复导入。",
                         recordPath: musicApplyReceiptPath)
        }
        if styleExecutionStatus == "failed_requires_inspection" {
            return .init(title: "风格执行未确认完成", detail: "检查原工作时间线是否未被改变，再使用“检查后另建风格副本”。不要重放失败的副本。",
                         recordPath: styleExecutionReceiptPath)
        }
        return nil
    }

    var musicVersionSummary: String {
        let picture = isRetimeVariant == true ? (isEffectsVariant == true ? "画面、变速与转场" : "画面与变速曲线") : (isEffectsVariant == true ? "画面与转场" : (isStyleVariant == true ? "参考画面" : "画面"))
        let review = finalStatus == "completed"
            ? "本版已有独立的画面和播放确认。"
            : ""
        return "独立配乐版本，保留上一版\(picture)；原时间线和成片不变。\(review)"
    }

    var musicVersionConfirmation: String {
        let audio = finalAudioMode == "prepared_music"
            ? "核实已有配乐后，只移除新副本里的那条音轨，原版本的配乐不变。"
            : "新副本保持无声。"
        let speed = isRetimeVariant == true ? "保留原变速曲线，重新核对源范围及变速边界。" : ""
        return "复制此任务的 Resolve 原生时间线，保留镜头、转场、调色和画幅，不改原时间线或成片。\(speed)\(audio)新版本不会继承画面或播放确认；需重新提取检查帧，再选择配乐并导出。这里只创建副本，不导入新音乐。"
    }

    var styleVariantSummary: String {
        if isRetimeVariant == true {
            if revisionParentJobID != nil { return musicVersionSummary }
            if retimeStyleApplied == true { return "独立变速参考调色副本：保留源范围、切点、变速曲线和统一16:9画幅，新增有限SDR参考配色。旧版与旧调色版本保留；全部变速边界须逐帧做前后对照，新版不沿用旧确认。" }
            return "独立变速副本：\(retimeCount ?? 0) 个镜头改变源画面推进速度，保留切点、画幅、调色与已接入配乐。原版不变，新版须独立检查变速边界和播放。"
        }
        if isEffectsVariant == true {
            if revisionParentJobID != nil { return musicVersionSummary }
            return "独立转场副本：保留原镜头、画幅、调色和已有配乐；原版本不变。画面与转场确认独立。导出后可另建配乐版；暂不支持直接重排转场版的节奏，请先在原任务准备节奏，再添加转场。"
        }
        if revisionParentJobID != nil { return musicVersionSummary }
        if isWordCardColorVariant { return "独立调色副本；原版本保留。" }
        let layout = styleComparisonFrames?.contains { $0.layoutApplied == true } == true
        let color = styleComparisonFrames?.contains { $0.applied } == true
        let scope = layout ? (color ? "配色与画幅" : "画幅布局") : (color ? "配色" : "风格")
        let review = finalStatus == "completed"
            ? "本版已有独立的画面和播放确认。"
            : ""
        return "独立参考\(scope)副本；原版本保留。\(review)"
    }

    var isWordCardColorVariant: Bool {
        isStyleVariant == true && referenceStyleAvailable == false && styleComparisonFrames?.isEmpty == true
    }

    var musicPreparationDescription: String {
        switch musicSourceKind {
        case "reference_audio":
            switch musicReferenceAudioTreatment {
            case "reduce_vocals":
                return "参考片音轨：本地分离后的伴奏候选。可能残留旁白、环境声或产生分离失真；原音轨保留。"
            case "full_mix":
                return "参考片音轨：保留完整原混音，未做人声分离。可能包含旁白与环境声。"
            default:
                return "参考片音轨：处理方式未识别，请查看配乐处理回执。"
            }
        case "registered_library": return "曲库配乐：来自你选用的登记曲目，按本任务起点、时长和响度另存。"
        case "provided_music": return "你的音乐：来自你提供的本地音频，按本任务起点、时长和响度另存。"
        default: return "本地配乐：历史回执未记录具体来源，请查看配乐处理回执。"
        }
    }

    enum CodingKeys: String, CodingKey {
        case captureContinuationState = "capture_continuation_state"
        case captureContinuationJobID = "capture_continuation_job_id"
        case captureContinuationSourceJobID = "capture_continuation_source_job_id"
        case resolveBackend = "resolve_backend", officialRecoveredDelivery = "official_recovered_delivery"
        case officialColorDelivery = "official_color_delivery"
        case nativeRecoveryStatus = "native_recovery_status"
        case nativeRecoveryReceiptPath = "native_recovery_receipt_path"
        case nativeRecoveryPreparationSHA256 = "native_recovery_preparation_sha256"
        case jobID = "job_id", planPath = "plan_path", planSHA256 = "plan_sha256"
        case status, shotCount = "shot_count", durationSeconds = "duration_seconds"
        case deferredComponents = "deferred_components"
        case semanticConfirmationRequired = "semantic_confirmation_required"
        case projectName = "project_name", timelineName = "timeline_name", projectExport = "project_export"
        case projectID = "project_id", workingTimelineID = "working_timeline_id"
        case pictureCheckStatus = "picture_check_status", picturePreview = "picture_preview"
        case pictureCheckMethod = "picture_check_method", pictureCheckAIReportPath = "picture_check_ai_report_path"
        case productionModel = "production_model"
        case pictureModel = "picture_model"
        case finishingIntent = "finishing_intent", finishingEvidence = "finishing_evidence"
        case technicalBaselineReceiptPath = "technical_baseline_receipt_path"
        case colorBalanceStatus = "color_balance_status", colorBalanceReceiptPath = "color_balance_receipt_path"
        case colorBalanceExecutionStatus = "color_balance_execution_status"
        case colorBalanceRevisionAttempted = "color_balance_revision_attempted"
        case colorBalanceExecutionReceiptPath = "color_balance_execution_receipt_path"
        case colorBalanceReviewReceiptPath = "color_balance_review_receipt_path"
        case creativeFinishingStatus = "creative_finishing_status", creativeFinishingReceiptPath = "creative_finishing_receipt_path"
        case creativeTexturePolicy = "creative_texture_policy"
        case previewStatus = "preview_status", pictureFrames = "picture_frames"
        case frameCaptureReceipt = "frame_capture_receipt"
        case pictureAI = "picture_ai"
        case musicStatus = "music_status", soundtrackPath = "soundtrack_path", musicReceiptPath = "music_receipt_path"
        case musicLoop = "music_loop"
        case musicSourceKind = "music_source_kind", musicReferenceAudioTreatment = "music_reference_audio_treatment"
        case musicApplyStatus = "music_apply_status", musicApplyReceiptPath = "music_apply_receipt_path"
        case musicReconciliationState = "music_reconciliation_state", musicReconciliationMessage = "music_reconciliation_message"
        case finalStatus = "final_status", finalAttemptGeneration = "final_attempt_generation", finalOutput = "final_output", finalReceiptPath = "final_receipt_path"
        case finalAudioMode = "final_audio_mode"
        case finalCanReinspect = "final_can_reinspect"
        case referenceStyleAvailable = "reference_style_available"
        case styleStatus = "style_status", styleReceiptPath = "style_receipt_path"
        case sourceColorStatus = "source_color_status", sourceColorReceiptPath = "source_color_receipt_path"
        case hdrTechnicalCanPrepare = "hdr_technical_can_prepare", hdrTechnicalReceiptPath = "hdr_technical_receipt_path"
        case hdrManagedCanPrepare = "hdr_managed_can_prepare", hdrManagedStatus = "hdr_managed_status"
        case hdrManagedReceiptPath = "hdr_managed_receipt_path", hdrManagedUnverifiedCuts = "hdr_managed_unverified_cuts"
        case hdrManagedWorkCanApply = "hdr_managed_work_can_apply", hdrManagedWorkStatus = "hdr_managed_work_status"
        case hdrManagedWorkReceiptPath = "hdr_managed_work_receipt_path"
        case hdrManagedReviewStatus = "hdr_managed_review_status", hdrManagedReviewReceiptPath = "hdr_managed_review_receipt_path"
        case hdrManagedReviewPeakExceeded = "hdr_managed_review_peak_exceeded"
        case hdrManagedPeakCanRevise = "hdr_managed_peak_can_revise"
        case hdrCreativeStatus = "hdr_creative_status", hdrCreativeReceiptPath = "hdr_creative_receipt_path"
        case hdrCreativePeakExceeded = "hdr_creative_peak_exceeded"
        case hdrCreativeFilmType = "hdr_creative_film_type"
        case hdrDolbyStatus = "hdr_dolby_status", hdrDolbyReceiptPath = "hdr_dolby_receipt_path"
        case hdrMasterStatus = "hdr_master_status", hdrMasterOutputPath = "hdr_master_output_path", hdrMasterReceiptPath = "hdr_master_receipt_path"
        case compactDeliveryPath = "compact_delivery_path", compactDeliveryReceiptPath = "compact_delivery_receipt_path"
        case hdrNativeCanApply = "hdr_native_can_apply", hdrNativeStatus = "hdr_native_status", hdrNativeReceiptPath = "hdr_native_receipt_path"
        case hdrPQReviewStatus = "hdr_pq_review_status", hdrPQReviewReceiptPath = "hdr_pq_review_receipt_path"
        case hdrPQMasteringPeakExceeded = "hdr_pq_mastering_peak_exceeded"
        case sourceColorKnownCount = "source_color_known_count", sourceColorTotalCount = "source_color_total_count"
        case sourceColorBlockers = "source_color_blockers"
        case sourceColorExecutionStatus = "source_color_execution_status"
        case sourceColorExecutionPath = "source_color_execution_path"
        case sourceColorChildPlanPath = "source_color_child_plan_path"
        case sourceColorResumePhase = "source_color_resume_phase", sourceColorResumeCut = "source_color_resume_cut"
        case sourceColorPreparationStatus = "source_color_preparation_status"
        case sourceColorPreparationPath = "source_color_preparation_path"
        case sourceColorPreparationBlockers = "source_color_preparation_blockers"
        case styleReadyCount = "style_ready_count", styleTotalCount = "style_total_count"
        case styleLayoutCount = "style_layout_count", styleLayoutStatus = "style_layout_status"
        case styleFramingPolicy = "style_framing_policy"
        case styleTexturePolicy = "style_texture_policy", styleTextureCount = "style_texture_count"
        case styleExecutionStatus = "style_execution_status", styledJobID = "styled_job_id"
        case styleExecutionReceiptPath = "style_execution_receipt_path"
        case isStyleVariant = "is_style_variant", styleComparisonFrames = "style_comparison_frames"
        case isSourceColorVariant = "is_source_color_variant"
        case styleReviewStatus = "style_review_status", styleReprepareRequired = "style_reprepare_required"
        case styleMatchingPolicy = "style_matching_policy"
        case rhythmSourceJobID = "rhythm_source_job_id", rhythmChanges = "rhythm_changes"
        case rhythmMethod = "rhythm_method"
        case executionRecordPath = "execution_record_path", executionFailureMessage = "execution_failure_message"
        case isEffectsVariant = "is_effects_variant", effectsCount = "effects_count", effectsFrameCount = "effects_frame_count"
        case effectsPreparationStatus = "effects_preparation_status", effectsReceiptPath = "effects_receipt_path"
        case effectsPreparedCount = "effects_prepared_count", effectsExecutionStatus = "effects_execution_status"
        case effectsExecutionReceiptPath = "effects_execution_receipt_path", effectsJobID = "effects_job_id"
        case isRetimeVariant = "is_retime_variant", retimeCount = "retime_count", retimeFrameCount = "retime_frame_count"
        case retimeStyleApplied = "retime_style_applied"
        case retimePreparationStatus = "retime_preparation_status", retimeReceiptPath = "retime_receipt_path"
        case retimePreparedCount = "retime_prepared_count", retimeExecutionStatus = "retime_execution_status"
        case retimeExecutionReceiptPath = "retime_execution_receipt_path", retimeJobID = "retime_job_id"
        case rhythmMusicRequest = "rhythm_music_request"
        case rhythmAlignment = "rhythm_alignment"
        case revisionParentJobID = "revision_parent_job_id"
    }
}

enum OpenMontageRhythmMode: String {
    case energy, beat
    var command: String { "prepare_openmontage_\(rawValue)_rhythm" }
    var title: String { self == .beat ? "准备独立音乐节拍版？" : "准备独立音乐能量节奏版？" }
    var explanation: String {
        let method = self == .beat
            ? "在本地分析已准备配乐的起音、速度与节拍点，按时间线帧网格选择附近切点。节拍是估计结果，不保证每个切点都能调整；没有可用节拍会保留原版。"
            : "按音乐约1秒粒度的能量变化选择附近切点，不代表逐拍卡点。"
        return method + " 每个切点最多移动0.75秒，保留素材顺序、正常速度、总时长、源范围及最短镜头限制。只准备独立新计划，不修改原时间线或成片。新计划仍需单独执行、检查画面、准备配乐和播放确认；参考复刻不重新卡点。"
    }
}

struct OpenMontageRhythmChange: Codable, Equatable {
    let boundaryIndex: Int
    let oldSeconds: Double
    let newSeconds: Double
    let energyStepLUFS: Double?
    let beatOnsetStrength: Double?
    enum CodingKeys: String, CodingKey {
        case boundaryIndex = "boundary_index", oldSeconds = "old_seconds", newSeconds = "new_seconds"
        case energyStepLUFS = "energy_step_lufs"
        case beatOnsetStrength = "beat_onset_strength"
    }
}

struct OpenMontageRhythmMusic: Codable, Equatable {
    let sourcePath: String
    let offsetSeconds: Double
    let fadeInSeconds: Double
    let fadeOutSeconds: Double
    let targetLUFS: Double
    enum CodingKeys: String, CodingKey {
        case sourcePath = "source_path", offsetSeconds = "offset_seconds", fadeInSeconds = "fade_in_seconds"
        case fadeOutSeconds = "fade_out_seconds", targetLUFS = "target_lufs"
    }
    var draft: OpenMontageMusicDraft {
        OpenMontageMusicDraft(path: sourcePath, startMode: "manual", offsetSeconds: offsetSeconds,
                             loop: false, fadeInSeconds: fadeInSeconds, fadeOutSeconds: fadeOutSeconds,
                             targetLUFS: targetLUFS)
    }

    func matches(_ draft: OpenMontageMusicDraft) -> Bool {
        draft.sourceChoice != .reference && draft.path == sourcePath &&
            ((draft.startMode == "manual" && draft.offsetSeconds == offsetSeconds) ||
             (draft.startMode == "from_start" && offsetSeconds == 0)) && !draft.loop &&
            draft.fadeInSeconds == fadeInSeconds && draft.fadeOutSeconds == fadeOutSeconds &&
            draft.targetLUFS == targetLUFS
    }
}

struct OpenMontageRhythmAlignment: Codable, Equatable {
    let status: String
    let nativeCuts: NativeCuts?
    let encodedAudioWindows: [AudioWindow]?
    struct NativeCuts: Codable, Equatable {
        let boundaryCount: Int
        let maximumErrorFrames: Int
        var transitionBoundaryCount: Int? = nil
        enum CodingKeys: String, CodingKey {
            case boundaryCount = "boundary_count", maximumErrorFrames = "maximum_error_frames"
            case transitionBoundaryCount = "transition_boundary_count"
        }
    }
    struct AudioWindow: Codable, Equatable {
        let startSeconds: Double
        let status: String
        let lagSeconds: Double?
        enum CodingKeys: String, CodingKey {
            case startSeconds = "start_seconds", status, lagSeconds = "lag_seconds"
        }
    }
    enum CodingKeys: String, CodingKey {
        case status, nativeCuts = "native_cuts", encodedAudioWindows = "encoded_audio_windows"
    }
    var summary: String {
        switch status {
        case "verified_sampled_timing":
            let transitions = nativeCuts?.transitionBoundaryCount ?? 0
            let detail = transitions > 0 ? "（其中 \(transitions) 处为叠化中点，不是硬切）" : ""
            return "节拍时间核对通过：\(nativeCuts?.boundaryCount ?? 0) 个原生切点与计划一致\(detail)，\(encodedAudioWindows?.count ?? 0) 段编码音轨抽样对应。检测拍点仍为估计；不代表逐帧画面核对、完整听审或音乐适合。"
        case "music_changed":
            return "配乐或起点、淡入淡出、响度、循环已改变，原检测节拍不再对应。可按当前画面导出；如需重新卡点，请从原任务准备新的节拍版。"
        case "pending_music": return "节拍时间待核对：先沿用原音乐与精确起点准备配乐。"
        case "picture_only": return "本版为无声导出，未验证音乐卡点。"
        case "cut_mismatch": return "实际切点与节拍计划存在偏差，不能认定卡点已验证；查看成片回执。"
        case "audio_mismatch": return "编码音轨抽样与配乐存在偏移或差异，不能认定卡点已验证；查看成片回执。"
        case "audio_unverifiable": return "部分音轨抽样无法验证时间位置（如静音），不能认定卡点已验证。"
        case "pending_inspection": return "节拍时间核对尚未完成；请检查当前导出回执，勿沿用旧结果。"
        default: return "节拍时间尚未验证。导出或重新检查已有成片时，会核对原生切点及编码音轨抽样。"
        }
    }
}

struct OpenMontageReviewFrame: Codable, Equatable, Identifiable {
    var id: String { path }
    let path: String
    let cutIndex: Int
    let recordFrame: Int
    var frameKind: String? = nil
    var retimeSample: Bool? = nil
    var isEffectComposite: Bool { frameKind == "native_effect" }
    var isRetimeExtra: Bool { frameKind == "native_retime" }
    enum CodingKeys: String, CodingKey {
        case path, cutIndex = "cut_index", recordFrame = "record_frame"
        case frameKind = "frame_kind"
        case retimeSample = "retime_sample"
    }
}

struct OpenMontageStyleFrame: Codable, Equatable {
    let path: String
    let beforePath: String
    let referencePath: String
    let applied: Bool
    let layoutApplied: Bool?
    enum CodingKeys: String, CodingKey {
        case path, applied, beforePath = "before_path", referencePath = "reference_path"
        case layoutApplied = "layout_applied"
    }
}

struct OpenMontageJobList: Codable {
    let jobs: [OpenMontageJob]
    let nativeWritePending: Bool?
    init(jobs: [OpenMontageJob], nativeWritePending: Bool? = nil) {
        self.jobs = jobs; self.nativeWritePending = nativeWritePending
    }
    enum CodingKeys: String, CodingKey { case jobs; case nativeWritePending = "native_write_pending" }
}

struct OpenMontageWorkingCopyResult: Decodable {
    struct Identity: Decodable { let id: String; let name: String }
    let status: String
    let jobID: String
    let planSHA256: String
    let project: Identity
    let workingTimeline: Identity
    enum CodingKeys: String, CodingKey {
        case status, project
        case jobID = "job_id", planSHA256 = "plan_sha256", workingTimeline = "working_timeline"
    }
    func matches(_ job: OpenMontageJob) -> Bool {
        status == "opened_existing_working_copy" && jobID == job.id && planSHA256 == job.planSHA256 &&
            project.id == job.projectID && project.name == job.projectName &&
            workingTimeline.id == job.workingTimelineID && workingTimeline.name == job.timelineName
    }
}

struct OpenMontageResolveNotice {
    static let openingText = "正在连接 Resolve 本地脚本接口并核对已有项目与副本。连接检查最多约 60 秒，整个请求最多 120 秒；此时请勿重复打开。已填画面观察会保留。"
    static func openingErrorText(_ detail: String) -> String {
        if detail.contains("Could not connect to DaVinci Resolve") {
            return "Resolve 本地脚本接口未连接，未完成工作副本核对。即使 Resolve 窗口已显示，也可能无法取得脚本连接；请核对外部脚本设置为“本地”。设置已正确时，需要检查 Resolve 的外部脚本服务。不会自动重复打开或编辑；已填观察保留。\n诊断信息：" + detail
        }
        return detail
    }
    let jobID: String
    let planSHA256: String
    let text: String
    let isError: Bool
    var frameCaptureReceipt: String? = nil
    func matches(_ job: OpenMontageJob) -> Bool {
        jobID == job.id && planSHA256 == job.planSHA256 &&
            (frameCaptureReceipt == nil || frameCaptureReceipt == job.frameCaptureReceipt)
    }
}

struct OpenMontageMusicLibrary: Codable {
    let tracks: [OpenMontageMusicTrack]

    func defaultTrack(for duration: Double) -> OpenMontageMusicTrack? {
        guard duration.isFinite, duration >= 1.5 else { return nil }
        return tracks.filter { track in
            guard let length = track.durationSeconds, length.isFinite, length >= duration + 0.1,
                  let credit = track.metadata.credit, !credit.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  let license = track.metadata.licenseURL.flatMap(URL.init(string:)),
                  license.scheme == "https", license.host == "creativecommons.org" else { return false }
            return ["licenses/by/4.0", "publicdomain/zero/1.0"]
                .contains(license.path.trimmingCharacters(in: CharacterSet(charactersIn: "/")))
        }.min {
            ($0.durationSeconds ?? .infinity, $0.path) < ($1.durationSeconds ?? .infinity, $1.path)
        }
    }
}

struct OpenMontageMusicTrack: Codable, Identifiable {
    struct Metadata: Codable {
        let title: String?
        let artist: String?
        let description: String?
        let sourceURL: String?
        let licenseURL: String?
        let credit: String?
        let modifications: String?
        enum CodingKeys: String, CodingKey {
            case title, artist, description, credit, modifications
            case sourceURL = "source_url", licenseURL = "license_url"
        }
    }
    let name: String
    let path: String
    let durationSeconds: Double?
    let metadata: Metadata
    var id: String { path }
    var displayName: String { metadata.title ?? name }
    var rightsNote: String { metadata.credit ?? "版权与署名尚未登记，发布前需确认。" }
    enum CodingKeys: String, CodingKey {
        case name, path, metadata
        case durationSeconds = "duration_seconds"
    }
}

enum OpenMontageMusicSource: String, CaseIterable {
    case recommended, reference, provided

    var title: String {
        switch self {
        case .recommended: return "推荐音乐"
        case .reference: return "参考片音轨"
        case .provided: return "我的音乐"
        }
    }
}

struct OpenMontageMusicDraft {
    var path = ""
    var startMode = "best_window"
    var offsetSeconds = 0.0
    var loop = false
    var fadeInSeconds = 0.5
    var fadeOutSeconds = 1.0
    var targetLUFS = -18.0
    var sourceChoice: OpenMontageMusicSource = .provided
    var referenceRightsConfirmed = false
    var removeReferenceVocals = false

    mutating func selectSource(_ source: OpenMontageMusicSource) {
        guard sourceChoice != source else { return }
        sourceChoice = source
        path = ""
        referenceRightsConfirmed = false
        removeReferenceVocals = false
        if source == .reference {
            startMode = "from_start"
            offsetSeconds = 0
        }
    }

    mutating func selectLibraryTrack(_ track: OpenMontageMusicTrack) {
        // A recommendation is not preparation, approval, or permission to loop.
        path = track.path
        sourceChoice = .recommended
    }

    func options(duration: Double) -> [String: JSONValue]? {
        guard (sourceChoice == .reference ? referenceRightsConfirmed : !path.isEmpty),
              ["best_window", "from_start", "manual"].contains(startMode),
              [offsetSeconds, fadeInSeconds, fadeOutSeconds, targetLUFS].allSatisfy({ $0.isFinite }),
              offsetSeconds >= 0, fadeInSeconds >= 0, fadeOutSeconds >= 0,
              fadeInSeconds + fadeOutSeconds <= duration, (-30 ... -10).contains(targetLUFS) else { return nil }
        return ["start_mode": .string(startMode), "offset_seconds": .number(offsetSeconds), "loop": .bool(loop),
            "fade_in_seconds": .number(fadeInSeconds), "fade_out_seconds": .number(fadeOutSeconds),
            "target_lufs": .number(targetLUFS)]
    }
}

struct OpenMontagePictureReviewDraft {
    var observations: [String: String] = [:]
    var confirmedPaths: Set<String> = []

    func isComplete(_ frame: OpenMontageReviewFrame) -> Bool {
        confirmedPaths.contains(frame.path) && hasObservation(for: frame)
    }

    func hasObservation(for frame: OpenMontageReviewFrame) -> Bool {
        let note = observations[frame.path]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return !note.isEmpty && note.count <= 2000
    }

    func canConfirmGroup(_ group: OpenMontagePictureReviewGroup, for job: OpenMontageJob,
                         readablePaths: Set<String>) -> Bool {
        job.canConfirmPictureReview && !group.frames.isEmpty && group.frames.allSatisfy(hasObservation)
            && group.requiredImagePaths(for: job).isSubset(of: readablePaths)
    }

    @discardableResult
    mutating func confirmGroup(_ group: OpenMontagePictureReviewGroup, for job: OpenMontageJob,
                               readablePaths: Set<String>) -> Bool {
        guard canConfirmGroup(group, for: job, readablePaths: readablePaths) else { return false }
        confirmedPaths.formUnion(group.frames.map(\.path))
        return true
    }

    func completedFrameCount(for job: OpenMontageJob) -> Int {
        (job.pictureFrames ?? []).filter(isComplete).count
    }

    func completedShotCount(for job: OpenMontageJob) -> Int {
        Dictionary(grouping: (job.pictureFrames ?? []).filter { !$0.isEffectComposite }, by: \.cutIndex).filter { cut, frames in
            cut >= 1 && cut <= job.shotCount && frames.filter { !$0.isRetimeExtra }.count == 3
                && frames.allSatisfy(isComplete)
        }.count
    }

    func payload(for job: OpenMontageJob) -> [JSONValue]? {
        guard job.canConfirmPictureReview, let frames = job.pictureFrames else { return nil }
        var reviews: [JSONValue] = []
        for frame in frames {
            guard isComplete(frame),
                  let note = observations[frame.path]?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !note.isEmpty, note.count <= 2000 else { return nil }
            var row: [String: JSONValue] = ["path": .string(frame.path), "observation": .string(note),
                "orientation_correct": .bool(true), "mirror_checked": .bool(true), "framing_acceptable": .bool(true)]
            if job.requiresColorReview { row["color_acceptable"] = .bool(true) }
            reviews.append(.object(row))
        }
        return reviews
    }
}

struct OpenMontageFinalReviewDraft {
    var watchedFull = false
    var audioHeard = false
    var observation = ""
    func payload(for job: OpenMontageJob) -> [String: JSONValue]? {
        let note = observation.trimmingCharacters(in: .whitespacesAndNewlines)
        let hdr = job.requestsDolbyVision
        guard (hdr ? job.hdrMasterStatus == "hdr_master_pending_playback" : job.canConfirmFinal),
              watchedFull, audioHeard == (hdr || job.finalAudioMode == "prepared_music"),
              !note.isEmpty, note.count <= 2000 else { return nil }
        return ["watched_full": .bool(watchedFull), "audio_heard": .bool(audioHeard), "observation": .string(note)]
    }
}

struct OpenMontageWorkbenchSelection {
    // nil follows the newest canonical job; an explicit older choice stays put.
    private(set) var pinnedJobID: String?
    private(set) var musicJobID: String?

    func current(in jobs: [OpenMontageJob]) -> OpenMontageJob? {
        jobs.first(where: { $0.id == pinnedJobID }) ?? jobs.last
    }

    mutating func select(_ id: String, in jobs: [OpenMontageJob]) {
        guard jobs.contains(where: { $0.id == id }) else { return }
        if current(in: jobs)?.id != id { dismissMusic() }
        pinnedJobID = id == jobs.last?.id ? nil : id
    }

    mutating func reconcile(_ jobs: [OpenMontageJob]) {
        if let pinnedJobID, !jobs.contains(where: { $0.id == pinnedJobID }) { reset() }
        if musicJobID != current(in: jobs)?.id { dismissMusic() }
    }

    mutating func toggleMusic(for id: String) { musicJobID = musicJobID == id ? nil : id }
    mutating func dismissMusic() { musicJobID = nil }
    mutating func reset() { pinnedJobID = nil; dismissMusic() }
}

private struct OpenMontageStylePreparationPane: View {
    @EnvironmentObject private var model: AppModel
    let job: OpenMontageJob
    @State private var framing = OpenMontageReferenceFraming.uniform16x9
    @State private var texture = OpenMontageTexture.none

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Picker("复刻画幅", selection: $framing) {
                ForEach(job.isRetimeVariant == true ? [.uniform16x9] : OpenMontageReferenceFraming.allCases) { choice in
                    Text(choice.label).tag(choice)
                }
            }.accessibilityIdentifier("openmontage-reference-framing")
            Text(framing.explanation).font(.caption).foregroundStyle(.secondary)
            Picker("画面纹理", selection: $texture) {
                ForEach(OpenMontageTexture.allCases) { choice in
                    Text(choice.label).tag(choice)
                }
            }.accessibilityIdentifier("openmontage-reference-texture")
            Text(texture.explanation).font(.caption).foregroundStyle(.secondary)
            if job.isRetimeVariant == true {
                Text("保留全部变速曲线与边界；本步只在独立副本添加参考配色。变速叠加嵌入布局仍待接通。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Text("选择只改变草稿。准备后以方案回执为准，应用时另建版本。")
                .font(.caption).foregroundStyle(.secondary)
            Button("准备参考风格方案") {
                Task { await model.prepareOpenMontageStyle(job, framing: framing, texture: texture) }
            }.disabled(model.isBusy || !job.canPrepareStyle)
        }
    }
}

struct OpenMontageRecoveryAdvice: Equatable {
    let title: String
    let detail: String
    let recordPath: String?
}

struct OpenMontageEffectsChoices: Codable, Equatable {
    let jobID: String
    let planSHA256: String
    let durationFrames: Int
    let timelineFPS: Double
    let choices: [Choice]
    struct Choice: Codable, Equatable, Identifiable {
        var id: Int { afterCut }
        let afterCut: Int
        let eligible: Bool
        let reason: String
        enum CodingKeys: String, CodingKey { case afterCut = "after_cut", eligible, reason }
    }
    enum CodingKeys: String, CodingKey {
        case jobID = "job_id", planSHA256 = "plan_sha256", durationFrames = "duration_frames"
        case timelineFPS = "timeline_fps", choices
    }
    func matches(_ job: OpenMontageJob, duration: Int) -> Bool {
        jobID == job.id && planSHA256 == job.planSHA256 && durationFrames == duration &&
            timelineFPS.isFinite && timelineFPS > 0 && choices.count == max(0, job.shotCount - 1) &&
            choices.map(\.afterCut) == Array(1..<max(1, job.shotCount))
    }
    func requests(selected: Set<Int>) -> [JSONValue]? {
        let available = Set(choices.filter(\.eligible).map(\.afterCut))
        guard !selected.isEmpty, selected.isSubset(of: available) else { return nil }
        return selected.sorted().map { .object(["after_cut": .number(Double($0)), "kind": .string("cross_dissolve"),
                                               "duration_frames": .number(Double(durationFrames))]) }
    }
}

private struct OpenMontageEffectsPane: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    let job: OpenMontageJob
    @State private var duration = 12
    @State private var choices: OpenMontageEffectsChoices?
    @State private var selected: Set<Int> = []
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack { Text("准备独立转场版").font(.title2); Spacer(); Button("关闭") { dismiss() }.disabled(model.isBusy) }
            Text("保留原镜头、画幅、调色与已有配乐。只支持交叉溶解；检查素材余量不会修改时间线，准备方案也不执行导入。")
            Stepper("转场时长：\(duration) 帧", value: $duration, in: 2...120)
                .disabled(model.isBusy)
                .onChange(of: duration) { _ in choices = nil; selected = [] }
            Button("检查可用切点") {
                Task { choices = await model.inspectOpenMontageEffects(job, duration: duration); selected = [] }
            }.disabled(model.isBusy)
            if model.isBusy { ProgressView() }
            if let choices {
                Text("\(choices.choices.filter(\.eligible).count)/\(choices.choices.count) 个切点可用 · \(Double(duration) / choices.timelineFPS, specifier: "%.2f") 秒")
                ScrollView {
                    VStack(alignment: .leading) {
                        ForEach(choices.choices) { choice in
                            Toggle("镜头 \(choice.afterCut) → \(choice.afterCut + 1)", isOn: Binding(
                                get: { selected.contains(choice.afterCut) },
                                set: { if $0 { selected.insert(choice.afterCut) } else { selected.remove(choice.afterCut) } }))
                                .disabled(!choice.eligible || model.isBusy)
                            if !choice.eligible { Text(choice.reason).font(.caption).foregroundStyle(.secondary) }
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
                Button("准备所选转场方案（不导入）") {
                    Task {
                        if await model.prepareOpenMontageEffects(job, choices: choices, selected: selected) { dismiss() }
                    }
                }.disabled(model.isBusy || choices.requests(selected: selected) == nil)
            }
            if let message = model.message { Text(message).foregroundStyle(.red).textSelection(.enabled) }
            Text("方案会保留备份；回到工作台后另行确认一次执行。新版画面与成片检查独立，不能沿用旧批准。")
                .font(.caption).foregroundStyle(.secondary)
        }.padding(20).frame(width: 620, height: 580)
    }
}

struct OpenMontagePictureReviewSheet: View {
    let job: OpenMontageJob
    @ObservedObject var model: AppModel
    @Binding var draft: OpenMontagePictureReviewDraft
    let onClose: () -> Void
    @State private var pendingOpenJob: OpenMontageJob?
    @State private var rejectedStyleObservation = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("画面检查帧").font(.title2)
                Spacer()
                Button("关闭", action: onClose).disabled(model.isBusy)
            }
            Text(job.isEffectsVariant == true
                 ? "镜头采样避开混合区；转场另有合成帧。请分别检查方向、画幅、颜色、叠加和黑屏，并填写观察。若有问题，先在工作副本修正后重新提取。"
                 : "检查每镜头首、中、尾帧，填写实际看到的画面方向、镜像和边缘情况。若有问题，先在工作副本修正并重新提取；这里只确认当前画面，不批准未执行的修复。")
                .foregroundStyle(.secondary)
            HStack {
                Button("打开本任务工作副本") { pendingOpenJob = job }
                    .disabled(!model.canNavigateOpenMontageResolve || !job.canOpenWorkingCopy || model.nativeWritePending == true)
                    .accessibilityIdentifier("openmontage-picture-open-working-copy")
                Text("提交时会核对 Resolve 当前副本；打开副本不会清空已填观察，也不代表检查通过。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let notice = model.openMontageResolveNotice, notice.matches(job) {
                Text(notice.text).font(.caption).foregroundStyle(notice.isError ? Color.red : Color.secondary)
                    .textSelection(.enabled)
            }
            OpenMontageAIReviewPane(job: job, model: model)
                .id(job.id + (job.frameCaptureReceipt ?? ""))
            OpenMontagePictureReviewPane(job: job, draft: $draft).disabled(model.isBusy)
            if job.canRejectStyle {
                TextField("参考风格不合适的具体原因", text: $rejectedStyleObservation)
                Button("拒绝此风格，保留副本") {
                    Task { if await model.rejectOpenMontageStyle(job, observation: rejectedStyleObservation) { onClose() } }
                }.disabled(model.isBusy || rejectedStyleObservation.trimmingCharacters(in: .whitespacesAndNewlines).count < 10)
            }
            if job.frameCaptureReceipt == nil {
                Text("这是旧版检查帧。请关闭后重新提取，建立本次检查记录；已有预览与旧检查会保留。")
                    .foregroundStyle(.secondary)
            }
            if let notice = model.openMontagePictureReviewNotice, notice.matches(job) {
                Text("提交未完成：" + notice.text).foregroundStyle(.red).textSelection(.enabled)
                    .accessibilityIdentifier("openmontage-picture-submit-error")
                Text("若 Resolve 当前不是此任务副本，可先打开上方工作副本再提交；若画面已被修改，请关闭并重新提取。已填观察仍保留，不会自动重复提交。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Button("提交全部画面检查") {
                guard let reviews = draft.payload(for: job) else { return }
                Task { if await model.confirmOpenMontagePictureReview(job, reviews: reviews) { onClose() } }
            }.disabled(model.isBusy || draft.payload(for: job) == nil)
        }
        .padding(20).frame(width: 1000, height: 760)
        .alert("打开已有 Resolve 工作副本", isPresented: Binding(
            get: { pendingOpenJob != nil }, set: { if !$0 { pendingOpenJob = nil } }), presenting: pendingOpenJob) { pending in
            Button("保存当前项目并打开") {
                Task { await model.openOpenMontageWorkingCopy(pending) }
            }
            Button("取消", role: .cancel) { pendingOpenJob = nil }
        } message: { pending in
            Text("将先保存 Resolve 当前项目，再打开项目「\(pending.projectName ?? "")」与副本「\(pending.timelineName ?? "")」。不会创建或剪辑时间线、导出成片或确认画面检查；已填观察保留。")
        }
    }
}

struct OpenMontageView: View {
    @EnvironmentObject private var model: AppModel
    var onReturnToChat: (() -> Void)? = nil
    var guidedHandoff: OneSentenceWorkbenchHandoff? = nil
    @State private var openedGuidedHandoff = false
    @State private var pendingExecution: OpenMontageJob?
    @State private var projectPickerPresented = false
    @State private var historyPresented = false
    private enum ProjectPage: String, CaseIterable, Identifiable {
        case progress = "制作进度"
        case files = "交付文件"
        case tools = "风格与配乐"

        var id: Self { self }
    }

    @State private var projectPage = ProjectPage.progress
    @State private var selectedShot: Int?
    @State private var taskFilter = ""
    @State private var connectionScope: ResolveConnectionScope?
    @State private var pendingPreview: OpenMontageJob?
    @State private var reviewJobID: String?
    @State private var playbackJobID: String?
    @State private var musicPlaybackJobID: String?
    @State private var pendingMusicVersion: OpenMontageJob?
    @State private var pendingMusicImport: OpenMontageJob?
    @State private var pendingMusicReconciliation: OpenMontageJob?
    @State private var pendingFinal: OpenMontageJob?
    @State private var pendingStyle: OpenMontageJob?
    @State private var effectsPreparationJob: OpenMontageJob?
    @State private var pendingEffects: OpenMontageJob?
    @State private var retimePreparationJob: OpenMontageJob?
    @State private var pendingRetimes: OpenMontageJob?
    @State private var pendingRhythm: OpenMontageJob?
    @State private var pendingOpenWorkingCopy: OpenMontageJob?
    @State private var rhythmMode: OpenMontageRhythmMode = .energy
    @State private var finalPlaybackJobID: String?
    @State private var finalReview = OpenMontageFinalReviewDraft()
    @State private var pictureReview = OpenMontagePictureReviewDraft()
    @State private var continuationInProgress = false
    @State private var continuationPicture: OpenMontageJob?
    @State private var continuationReview: OpenMontageJob?
    @State private var continuationNotice: String?
    @State private var continuationExecution: OpenMontageJob?
    @State private var continuationMusic: OpenMontageJob?
    @State private var musicOfferPresented: OpenMontageAutomaticMusicOffer?
    @State private var acceptingMusicOffer = false
    private var selectedJob: OpenMontageJob? { model.currentOpenMontageJob }

    private var projectBrowser: some View {
        let search = taskFilter.trimmingCharacters(in: .whitespacesAndNewlines)
        let jobs = model.openMontageJobs.reversed().filter { job in
            search.isEmpty || [job.projectDisplayTitle, job.jobID, job.projectName, job.timelineName]
                .compactMap { $0 }.contains { $0.localizedStandardContains(search) }
        }
        return VStack(spacing: 0) {
            HStack {
                Text("项目").font(.headline).accessibilityAddTraits(.isHeader)
                Spacer()
                if model.openMontageWorkbenchSelection.pinnedJobID != nil {
                    Button("最新") { model.selectOpenMontageHistory(nil) }
                        .help("跟随最新项目")
                }
            }
            .padding(.horizontal, 11)
            .frame(height: 36)
            Divider()
            HStack {
                Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                TextField("搜索项目", text: $taskFilter)
                    .textFieldStyle(.plain)
                    .accessibilityIdentifier("openmontage-history-filter")
            }
            .padding(.horizontal, 11)
            .padding(.vertical, 7)
            Divider()
            if jobs.isEmpty {
                VStack(alignment: .leading, spacing: 8) {
                    Text(search.isEmpty ? "没有可显示的项目" : "没有匹配的项目")
                        .foregroundStyle(.secondary)
                    if search.isEmpty {
                        Button("刷新项目") { Task { await model.refreshSelectedOpenMontageJob() } }
                    }
                }
                .padding(11)
                .frame(maxWidth: .infinity, alignment: .leading)
                Spacer()
            } else {
                List(selection: Binding(
                    get: { model.displayedOpenMontageJob?.id },
                    set: { if let id = $0 { model.selectOpenMontageHistory(id) } }
                )) {
                    ForEach(jobs) { job in
                        VStack(alignment: .leading, spacing: 3) {
                            Text(job.projectDisplayTitle).font(.body.weight(.medium)).lineLimit(1)
                            Text("\(job.shotCount) 镜 · \(job.durationSeconds, specifier: "%.1f") 秒")
                                .font(.caption).foregroundStyle(.secondary).lineLimit(1)
                        }
                        .padding(.vertical, 3)
                        .tag(job.id)
                    }
                }
                .listStyle(.sidebar)
                .scrollContentBackground(.hidden)
                .accessibilityIdentifier("openmontage-current-job")
            }
        }
        .background(MontageAppearance.surface)
    }

    private func continueProduction(_ job: OpenMontageJob, allowFlash: Bool = false,
                                    creativeTexture: OpenMontageTexture = .none) {
        guard !continuationInProgress, !model.isBusy, !model.isRunningOneSentence, !model.isPreparingOneSentence,
              selectedJob == job else { return }
        continuationNotice = nil
        if OpenMontageProductionFlow(job: job, readback: model.openMontageJobsReadback).action == .execute,
           model.nativeWritePending == false {
            continuationExecution = job
            pendingExecution = job
            return
        }
        continuationInProgress = true
        Task {
            let result = await model.advanceOpenMontageProduction(job, allowFlash: allowFlash,
                                                                  creativeTexture: creativeTexture)
            continuationInProgress = false
            guard let (fresh,step) = result, selectedJob == fresh else { return }
            switch step {
            case .requestFlash: continuationPicture = fresh
            case .present(let action):
                if action == .reviewPicture { continuationReview = fresh }
                if action == .chooseMusic { continuationMusic = fresh }
                presentProductionStep(fresh)
            case .stop:
                continuationNotice = "制作已暂停。请查看当前任务状态与回执。"
            default: break
            }
        }
    }

    private func presentProductionStep(_ displayedJob: OpenMontageJob) {
        // Resolve the currently selected receipt at click time. The UI is only
        // navigation; existing AppModel checks still own every write operation.
        guard !model.isBusy,
              let job = selectedJob, job.id == displayedJob.id else { return }
        switch OpenMontageProductionFlow(job: job, readback: model.openMontageJobsReadback).action {
        case .inspectHDRInputs, .prepareHDRCandidates, .applyHDRCandidates, .renderHDRPQReview, .reconcileHDRPQReview, .reviseHDRPQPeak, .analyzeDolbyVision, .exportHDRMaster, .exportCompact, .normalizeColor, .resumePartialColor, .openColorCopy, .prepareColorBalance, .applyColorBalance,
             .reviseBalanceExposure, .reviewColorBalance, .prepareCreativeFinishing, .applyCreativeFinishing, .reviewCreativeFinishing, .openCreativeDelivery: break
        case .inspectColorRecovery:
            if OpenMontageProductionFlow.canOpenColorRecovery(displayed: displayedJob, selected: selectedJob,
                readback: model.openMontageJobsReadback, isBusy: model.isBusy) {
                connectionScope = .existingTask(job)
            }
        case .execute, .recoverNative: pendingExecution = job
        case .capturePicture:
            Task {
                let succeeded = await model.previewOpenMontageJob(job, render: false)
                if succeeded, selectedJob?.id == job.id,
                   model.openMontageJobs.first(where: { $0.id == job.id })?.canConfirmPictureReview == true {
                    pictureReview = OpenMontagePictureReviewDraft()
                    reviewJobID = job.id
                }
            }
        case .createCaptureContinuation, .openCaptureContinuation:
            Task { await model.createOpenMontageCaptureContinuation(job) }
        case .reviewPicture:
            pictureReview = OpenMontagePictureReviewDraft(); reviewJobID = job.id
        case .chooseMusic: openMusicStep(job)
        case .importMusic: pendingMusicImport = job
        case .reconcileMusic: pendingMusicReconciliation = job
        case .renderFinal, .recoverFinalPublication, .reconcileDeliverySettings, .reconcileDeliveryStart, .reconcileCompletedDelivery: pendingFinal = job
        case .chooseStyle: projectPage = .tools
        case .applyStyle: pendingStyle = job
        case .playFinal, .playHDRMaster:
            finalReview = OpenMontageFinalReviewDraft(); finalPlaybackJobID = job.id
        case .reinspectFinal: Task { await model.reinspectOpenMontageFinal(job) }
        case .refresh: Task { await model.refreshOpenMontageJobs() }
        case .inspectRecord:
            if let path = OpenMontageProductionFlow(job: job).recordPath(for: job) {
                NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)])
            }
        case .openStyleVersion:
            if let id = job.styledJobID, model.openMontageJobs.contains(where: { $0.id == id }) {
                model.openMontageWorkbenchSelection.select(id, in: model.openMontageJobs)
            } else {
                Task { await model.refreshOpenMontageJobs() }
            }
        }
    }

    private func openGuidedHandoff() {
        guard !openedGuidedHandoff, let handoff = guidedHandoff,
              model.oneSentenceWorkbenchHandoff == handoff,
              let job = selectedJob, handoff.matches(job) else { return }
        openedGuidedHandoff = true
        switch handoff.action {
        case .authorizePictures:
            continuationPicture = job
        case .reviewPictures:
            continuationReview = job
            pictureReview = OpenMontagePictureReviewDraft()
            reviewJobID = job.id
        case .chooseMusic:
            continuationMusic = job
            openMusicStep(job)
        case .playFinal:
            finalReview = OpenMontageFinalReviewDraft()
            finalPlaybackJobID = job.id
        }
    }

    private func productionFlow(_ job: OpenMontageJob) -> some View {
        let flow = OpenMontageProductionFlow(job: job, readback: model.openMontageJobsReadback)
        return VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(flow.stage).font(.title3.weight(.semibold))
                    .accessibilityAddTraits(.isHeader)
                Spacer()
                if continuationInProgress { ProgressView().controlSize(.small) }
            }
            if job.creativeTexturePolicy == OpenMontageTexture.subtleGrain.rawValue {
                LabeledContent("纹理", value: OpenMontageTexture.subtleGrain.label)
            }
            productionActions(job, flow: flow)
            if let continuationNotice { Text(continuationNotice).font(.callout) }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
        .accessibilityLabel("制作流程")
    }

    private func projectDetails(_ job: OpenMontageJob) -> some View {
        DisclosureGroup("项目与模型详情") {
            VStack(alignment: .leading, spacing: 8) {
                if let name = job.projectName { LabeledContent("Resolve 项目", value: name).textSelection(.enabled) }
                if let name = job.timelineName { LabeledContent("时间线", value: name) }
                if let summary = job.deferredComponentsSummary {
                    Text(summary).foregroundStyle(.secondary)
                }
                if job.isStyleVariant == true {
                    Text(job.styleVariantSummary)
                    Text(job.styleFramingSummary)
                    Text(job.styleTextureSummary)
                }
                if let source = job.rhythmSourceJobID {
                    Text(job.rhythmSummary + " " + source)
                    if let summary = job.rhythmAlignmentSummary { Text(summary).textSelection(.enabled) }
                    ForEach(job.rhythmChanges ?? [], id: \.boundaryIndex) { change in
                        Text("切点 \(change.boundaryIndex)：\(change.oldSeconds, specifier: "%.2f") → \(change.newSeconds, specifier: "%.2f") 秒")
                    }
                }
                if let finishing = job.finishingIntent {
                    LabeledContent("片型判断", value: finishing.filmType)
                    if let evidence = job.finishingEvidence {
                        if evidence.clips.isEmpty {
                            Text("当前计划缺少可引用的镜头语义。")
                                .font(.caption).foregroundStyle(.secondary)
                        } else {
                            DisclosureGroup("镜头依据 \(evidence.clips.count)/\(evidence.requestedCutCount)") {
                                ForEach(evidence.clips) { clip in
                                    LabeledContent("镜头 \(clip.cutIndex)", value: clip.summary)
                                }
                            }
                        }
                    }
                    LabeledContent("风格方向", value: finishing.creativeDirection)
                    if let card = finishing.styleCard {
                        DisclosureGroup("风格目标") {
                            LabeledContent("色板", value: card.palette)
                            LabeledContent("白平衡", value: card.whiteBalance)
                            LabeledContent("反差和密度", value: card.contrastDensity)
                            LabeledContent("黑位", value: card.blackPoint)
                            LabeledContent("高光", value: card.highlightBehavior)
                            LabeledContent("饱和度", value: card.saturation)
                            LabeledContent("肤色", value: card.skinHandling)
                            LabeledContent("纹理", value: card.texture)
                            Text(card.hdrConstraints).font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    LabeledContent("交付格式", value: job.requestsDolbyVision ? "Dolby Vision" : "SDR")
                }
                if job.productionModel != nil || job.pictureModel != nil {
                    let planner = job.productionModel ?? .builtIn
                    LabeledContent("选片模型", value: "\(planner.model) · \(planner.host)")
                    LabeledContent("图检模型", value: "\(job.pictureModelID) · \(job.pictureService)")
                }
                Button("在 Finder 中查看计划") {
                    NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: job.planPath)])
                }
            }
            .padding(.top, 8)
        }
    }

    private func showMusic(for job: OpenMontageJob) {
        if model.openMontageWorkbenchSelection.musicJobID != job.id {
            model.openMontageWorkbenchSelection.toggleMusic(for: job.id)
        }
        projectPage = .tools
    }

    private func openMusicStep(_ job: OpenMontageJob) {
        guard job.finishingIntent?.musicMode != nil else {
            showMusic(for: job)
            return
        }
        if let offer = model.automaticMusicOffer, offer.matches(job) {
            musicOfferPresented = offer
        }
    }

    private func productionActions(_ job: OpenMontageJob, flow: OpenMontageProductionFlow) -> some View {
        let offer = model.automaticMusicOffer.flatMap { $0.matches(job) ? $0 : nil }
        let stepTitle = flow.action == .chooseMusic && offer != nil ? "确认使用配乐" :
            flow.action.workbenchButtonTitle(for: job, readback: model.openMontageJobsReadback,
                                             nativePending: model.nativeWritePending,
                                             allowsUploads: model.allowsPictureUploads(for: job))
        return VStack(alignment: .leading, spacing: 7) {
            Button(stepTitle) {
                if flow.action == .chooseMusic, let offer { musicOfferPresented = offer }
                else { continueProduction(job) }
            }
                .montageActionGlass(prominent: true)
                .controlSize(.large)
                .disabled(continuationInProgress || model.isBusy || model.isRunningOneSentence || model.isPreparingOneSentence ||
                    (model.nativeWritePending == true && flow.action != .inspectRecord && flow.action != .refresh &&
                     flow.action != .inspectColorRecovery && flow.action != .reconcileMusic && flow.action != .exportCompact &&
                     flow.action != .resumePartialColor &&
                     !(flow.action == .reviseBalanceExposure && job.canResumeBalanceGain) &&
                     !(flow.action == .applyColorBalance && job.canResumeBalanceSave) &&
                     !(flow.action == .applyCreativeFinishing && job.canResumeCreativeApply) &&
                     flow.action != .reconcileDeliverySettings && flow.action != .reconcileDeliveryStart &&
                     flow.action != .reconcileCompletedDelivery))
                .help(flow.explanation)
                .accessibilityIdentifier("openmontage-production-next")
            if flow.action == .prepareCreativeFinishing && !job.requestsDolbyVision {
                Button("自动续做 · 添加颗粒") {
                    continueProduction(job, creativeTexture: .subtleGrain)
                }
                .disabled(continuationInProgress || model.isBusy || model.nativeWritePending != false ||
                          model.isRunningOneSentence || model.isPreparingOneSentence)
                .accessibilityIdentifier("openmontage-production-add-grain")
            }
            if flow.action == .importMusic {
                Button("先试听配乐") { musicPlaybackJobID = job.id }
            }
            if flow.action == .chooseMusic, job.canRenderFinal, job.finishingIntent?.musicMode == nil {
                Button("不用配乐，导出无声成片") { pendingFinal = job }
            }
            if flow.action == .chooseMusic, job.canPrepareStyle {
                Button("先匹配参考风格") { projectPage = .tools }
            }
            if (flow.action == .chooseStyle || flow.action == .applyStyle), job.finishingIntent?.musicMode == nil {
                Button("选择配乐") { showMusic(for: job) }
                if job.canRenderFinal {
                    Button("不用配乐，导出无声成片") { pendingFinal = job }
                }
            }
        }
    }

    private var projectHeader: some View {
        HStack(spacing: 9) {
            if let job = model.displayedOpenMontageJob {
                Text(job.projectDisplayTitle).font(.headline).lineLimit(1).accessibilityAddTraits(.isHeader)
                Text(job.statusLabel).foregroundStyle(.secondary).lineLimit(1)
            } else {
                Text("制作项目").font(.headline).accessibilityAddTraits(.isHeader)
            }
            Spacer(minLength: 0)
            if let onReturnToChat { Button("返回剪片", action: onReturnToChat).montageActionGlass() }
            if let job = selectedJob, job.canOpenWorkingCopy {
                Button("打开 Resolve 时间线", systemImage: "rectangle.portrait.and.arrow.right") {
                    pendingOpenWorkingCopy = job
                }
                .montageActionGlass()
                .disabled(!model.canNavigateOpenMontageResolve || model.nativeWritePending == true)
                .accessibilityIdentifier("openmontage-open-working-copy")
            }
            Button("连接 Resolve") { connectionScope = .globalOfficial }
                .montageActionGlass()
                .accessibilityIdentifier("resolve-global-connection")
            Menu("项目管理") {
                Button("导入项目包…") { projectPickerPresented = true }
                Button("迁移历史项目…") { historyPresented = true }.disabled(model.isBusy)
                Button("刷新项目") { Task { await model.refreshSelectedOpenMontageJob() } }
                if let job = selectedJob {
                    Button("检查连接与恢复") { connectionScope = .existingTask(job) }
                        .accessibilityIdentifier("resolve-existing-task-connection")
                }
            }
            .fixedSize()
        }
        .controlSize(.regular)
    }

    private func deliveryFile(_ title: String, icon: String, path: String, action: String, reveal: @escaping () -> Void) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Label(title, systemImage: icon).font(.headline)
            Text(URL(fileURLWithPath: path).lastPathComponent).font(.callout)
                .foregroundStyle(.secondary).lineLimit(1).help(path)
            Button(action, action: reveal)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder
    private var deliveryFiles: some View {
        if let job = model.displayedOpenMontageJob {
            let portable = job.requestsDolbyVision ? "H.265 PQ 便携版" : "H.265 便携版"
            if let master = job.hdrMasterOutputPath {
                deliveryFile("ProRes PQ 母版 + Dolby Vision XML", icon: "film.stack", path: master, action: "查看母版与 XML") {
                    let movie = URL(fileURLWithPath: master)
                    let metadata = movie.deletingLastPathComponent().appendingPathComponent("Master-DolbyVision.xml")
                    NSWorkspace.shared.activateFileViewerSelecting([movie, metadata])
                }
            } else if let output = job.finalOutput {
                deliveryFile("已导出成片", icon: "film", path: output, action: "查看成片") {
                    NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: output)])
                }
            }
            if let path = job.compactDeliveryPath {
                deliveryFile(portable, icon: "film", path: path, action: "查看便携版") {
                    NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)])
                }
            } else if let selectedJob, selectedJob.canMakeCompactDelivery {
                Button("导出 \(portable)") { Task { await model.exportOpenMontageCompact(selectedJob) } }
                    .disabled(model.isBusy || model.openMontageJobsReadback != .ready)
            }
            if let selectedJob, selectedJob.hdrMasterOutputPath != nil ||
                (selectedJob.finalOutput != nil && !selectedJob.requiresSourceColorInspection) {
                Button(selectedJob.hdrMasterOutputPath == nil ? "播放成片" : "播放 HDR 母版") {
                    finalReview = OpenMontageFinalReviewDraft()
                    finalPlaybackJobID = selectedJob.id
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
            }
            if job.hdrMasterOutputPath == nil && job.finalOutput == nil && job.compactDeliveryPath == nil {
                if model.openMontageJobsReadback == .ready && !job.isHistoryMetadataOnly {
                    Label("还没有导出文件", systemImage: "film").foregroundStyle(.secondary)
                } else if case .failed = model.openMontageJobsReadback {
                    ContentUnavailableView("未能读取交付记录", systemImage: "exclamationmark.circle")
                } else if model.openMontageJobsReadback == .loading {
                    ProgressView("正在读取交付记录…")
                } else {
                    ContentUnavailableView("请先读取项目详情", systemImage: "film")
                }
            }
        } else if model.openMontageJobsReadback == .ready {
            Text("请选择制作项目").foregroundStyle(.secondary)
        }
    }

    private var workbenchContent: some View {
        let frames = shotFrames
        return VStack(spacing: 0) {
            projectHeader
                .padding(.horizontal, 12)
                .padding(.vertical, 7)
            Divider()
            if projectPage == .tools, let job = selectedJob {
                projectTools(job)
            } else {
                VSplitView {
                    HSplitView {
                        projectBrowser.frame(minWidth: 176, idealWidth: 196, maxWidth: 224)
                        MontageProjectViewer(job: selectedJob, frames: frames, selectedShot: $selectedShot)
                            .frame(minWidth: 300, idealWidth: 550, maxWidth: .infinity)
                        inspector.frame(minWidth: 260, idealWidth: 280, maxWidth: 300)
                    }
                    .frame(minHeight: 310, maxHeight: .infinity)
                    MontageShotStrip(job: selectedJob, frames: frames, selectedShot: $selectedShot)
                        .frame(minHeight: 119, idealHeight: 139, maxHeight: 158)
                }
            }
        }
    }

    private var shotFrames: [OpenMontageReviewFrame] {
        let frames = selectedJob?.pictureFrames?.filter { !$0.isEffectComposite && !$0.isRetimeExtra } ?? []
        return Dictionary(grouping: frames, by: \.cutIndex).values.compactMap { group in
            let ordered = group.sorted { $0.recordFrame < $1.recordFrame }
            return ordered.isEmpty ? nil : ordered[ordered.count / 2]
        }.sorted { $0.cutIndex < $1.cutIndex }
    }

    private func projectTools(_ job: OpenMontageJob) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("风格与配乐").font(.headline)
                Spacer()
                Button("返回预览") { projectPage = .progress }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 9)
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    if let message = model.message {
                        Text(message).foregroundStyle(.red).textSelection(.enabled)
                    }
                    if !job.requiresSourceColorInspection, model.openMontageWorkbenchSelection.musicJobID == job.id {
                        OpenMontageMusicPane(job: job, onPrepared: {
                            guard continuationMusic == job else { return }
                            continuationMusic = nil
                            if let fresh = selectedJob, fresh.id == job.id, fresh.planSHA256 == job.planSHA256,
                               fresh.planPath == job.planPath, fresh.canApplyMusic || fresh.requestsDolbyVision {
                                continueProduction(fresh)
                            }
                        }) {
                            model.openMontageWorkbenchSelection.dismissMusic()
                        }
                        Divider()
                    }
                    if job.canPrepareRetimes || job.retimeReceiptPath != nil {
                        VStack(alignment: .leading, spacing: 6) {
                            Text("变速版本（保留切点与时长）").font(.headline)
                            HStack {
                                if job.canPrepareRetimes { Button("检查并准备变速版") { retimePreparationJob = job } }
                                if job.canExecuteRetimes { Button("执行一次，创建变速副本") { pendingRetimes = job } }
                                if let id = job.retimeJobID, model.openMontageJobs.contains(where: { $0.id == id }) {
                                    Button("查看变速任务") { model.openMontageWorkbenchSelection.select(id, in: model.openMontageJobs) }
                                }
                            }
                            if let status = job.retimePreparationStatus {
                                Text("准备状态：\(status) · \(job.retimePreparedCount ?? 0) 个镜头").font(.caption)
                            }
                            if let status = job.retimeExecutionStatus {
                                Text("执行状态：\(status)。回执不明时不重试导入，先查看已保留结果。")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                            if let path = job.retimeExecutionReceiptPath ?? job.retimeReceiptPath {
                                Button("查看变速回执") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                            }
                        }
                    }
                    if job.isRetimeVariant == true { Text(job.styleVariantSummary).font(.caption).foregroundStyle(.secondary) }
                    if job.canPrepareEffects || job.effectsReceiptPath != nil {
                        VStack(alignment: .leading, spacing: 6) {
                            Text("转场版本（交叉溶解）").font(.headline)
                            HStack {
                                if job.canPrepareEffects {
                                    Button(job.effectsExecutionStatus == nil ? "准备转场版" : "检查后准备新的转场版") { effectsPreparationJob = job }
                                }
                                if job.canExecuteEffects { Button("执行一次，创建转场副本") { pendingEffects = job } }
                                if let id = job.effectsJobID, model.openMontageJobs.contains(where: { $0.id == id }) {
                                    Button("查看转场任务") { model.openMontageWorkbenchSelection.select(id, in: model.openMontageJobs) }
                                }
                            }
                            if let status = job.effectsPreparationStatus {
                                Text("准备状态：\(status) · \(job.effectsPreparedCount ?? 0) 处转场").font(.caption)
                            }
                            if let status = job.effectsExecutionStatus {
                                Text("执行状态：\(status)。保留此次结果；不重放导入。失败时先查看回执，另建版本不会续写旧尝试。")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                            if let path = job.effectsExecutionReceiptPath ?? job.effectsReceiptPath {
                                Button("查看转场回执") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                            }
                        }
                    }
                    HStack {
                        Button("在 Finder 中查看") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: job.planPath)]) }
                        if let path = job.projectExport {
                            Button("查看 DRP") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                        }
                        if job.canCreateMusicVersion {
                            Button("新建配乐版（保留画面）") { pendingMusicVersion = job }
                        }
                        if job.canInspectPicture {
                            if job.finalStatus == nil {
                                Button(model.openMontageWorkbenchSelection.musicJobID == job.id ? "收起配乐设置" : "选择配乐与节奏") {
                                    model.openMontageWorkbenchSelection.toggleMusic(for: job.id)
                                }.disabled(!job.canPrepareMusic)
                            }
                            if job.musicStatus == "soundtrack_ready_for_listening", job.soundtrackPath != nil {
                                Button("试听配乐") { musicPlaybackJobID = job.id }
                                if job.canPrepareEnergyRhythm {
                                    Button("按音乐能量准备节奏版") { rhythmMode = .energy; pendingRhythm = job }
                                    Button("按检测节拍准备节奏版") { rhythmMode = .beat; pendingRhythm = job }
                                }
                                if job.musicApplyStatus == nil && job.finalStatus == nil {
                                    Button("将配乐导入工作副本") { pendingMusicImport = job }
                                        .disabled(!job.canApplyMusic)
                                }
                            }
                        }
                        if job.canExecute {
                            Button("在 Resolve 中生成画面时间线") { pendingExecution = job }
                        }
                        if job.canRecoverNative {
                            Button("确认导入原生快照并恢复工作副本…") { pendingExecution = job }
                        }
                    }
                    if job.revisionParentJobID != nil, job.isStyleVariant != true {
                        Text(job.musicVersionSummary)
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    if job.canInspectPicture {
                        HStack {
                            Button(job.canReconcileCompletedDelivery ? "恢复已有成片" : job.canReconcileDeliveryStart ? "封存启动前失败" : job.canReconcileDeliverySettings ? "恢复导出设置" : job.finalStatus == "publication_recovery_pending" ? "恢复交付记录" : job.finalStatus == nil
                                ? (job.musicApplyStatus == nil ? "导出无声成片" : "导出带配乐成片")
                                : (job.musicApplyStatus == nil ? "另存新的无声成片" : "另存新的带配乐成片")) {
                                pendingFinal = job
                            }.disabled(!job.canRenderFinal && !job.canReconcileDeliverySettings && !job.canReconcileDeliveryStart && !job.canReconcileCompletedDelivery)
                            if job.finalOutput != nil && !job.requiresSourceColorInspection {
                                Button("播放与确认成片") {
                                    finalReview = OpenMontageFinalReviewDraft()
                                    finalPlaybackJobID = job.id
                                }
                            }
                            if let path = job.finalReceiptPath {
                                Button("查看成片回执") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                            }
                            if job.canReinspectFinal {
                                Button("重新检查已有成片") {
                                    Task { await model.reinspectOpenMontageFinal(job) }
                                }
                            }
                        }
                        if job.finalStatus == "failed_requires_inspection" {
                            Text(job.canReinspectFinal
                                ? "渲染文件已保留，可重新执行文件检查；不会再渲染或修改时间线，检查通过后仍需播放确认。"
                                : "导出未确认成功，请先查看回执；旧输出保留。此旧回执没有可用的重检绑定，不能自动补为成功。")
                                .foregroundStyle(.secondary)
                        }
                    }
                    if let status = job.musicApplyStatus {
                        Text(status == "soundtrack_applied_pending_listening_render"
                            ? (job.finalStatus == "completed" ? "配乐随成片导出并已确认" : "配乐已接入工作副本，请通过成片导出与播放完成验收")
                            : "配乐接入未确认完成，请检查回执，不要重复导入").foregroundStyle(.secondary)
                        if let path = job.musicApplyReceiptPath {
                            Button("查看配乐接入回执") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                        }
                    } else if job.musicStatus == "soundtrack_ready_for_listening" {
                        Text("配乐已准备，待试听与导入时间线").foregroundStyle(.secondary)
                        if job.referenceStyleAvailable == true {
                            Text("复刻保留参考片切点与节奏；本地音乐适配已有画面，不自动改参考时长。")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    if job.sourceColorStatus == "metadata_inspected_pending_normalization" {
                        Text("已识别源色彩标签 \(job.sourceColorKnownCount ?? 0)/\(job.sourceColorTotalCount ?? 0)。这是检查时的快照，尚未应用调色；未知标签、颜色转换和 HDR 需要继续核验。")
                            .foregroundStyle(.secondary)
                            .accessibilityIdentifier("source-color-inspection-status")
                        if let path = job.sourceColorReceiptPath {
                            Button("查看源色彩检查") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                        }
                    }
                    if let status = job.sourceColorExecutionStatus {
                        Text(status == "source_color_applied_pending_picture_review"
                             ? "调色已应用到新副本，等待画面复核；尚未最终验收。"
                             : status == "started"
                             ? "调色执行已开始，尚未收到终态；先刷新核对，不重复执行。"
                             : status == "failed_requires_inspection"
                             ? "调色执行失败或部分完成，需要检查；不会自动重试。"
                             : "调色执行状态需要核验；尚未画面验收。")
                            .foregroundStyle(.secondary)
                            .accessibilityIdentifier("source-color-execution-status")
                        if let path = job.sourceColorExecutionPath {
                            Button("查看调色执行记录") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                        }
                        if let path = job.sourceColorChildPlanPath {
                            Button("查看调色副本计划") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                        }
                    }
                    if let status = job.sourceColorPreparationStatus {
                        Text(status == "source_color_preparation_blocked"
                             ? "调色尚未就绪，请先完成下列核验。"
                             : status == "source_color_prepared_pending_execution"
                               ? "调色方案已准备，尚未执行；应用仍需单独确认。"
                               : "调色准备状态需要核验。")
                            .foregroundStyle(.secondary)
                            .accessibilityIdentifier("source-color-preparation-status")
                        ForEach(job.sourceColorPreparationBlockers ?? [], id: \.self) { reason in
                            Text(sourceColorPreparationReason(reason)).font(.caption).foregroundStyle(.secondary)
                        }
                        if let path = job.sourceColorPreparationPath {
                            Button("查看调色准备") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                        }
                    }
                    if job.referenceStyleAvailable == true && job.canInspectPicture {
                        if job.canPrepareStyle {
                            OpenMontageStylePreparationPane(job: job).id(job.id)
                        }
                        HStack {
                            if job.isStyleVariant != true {
                                Button("应用到新风格副本") { pendingStyle = job }.disabled(!job.canExecuteStyle)
                                if job.canCreateStyleAfterFailure {
                                    Button("检查后另建风格副本") { pendingStyle = job }
                                }
                                if job.canCreateStyleAfterCompletion {
                                    Button("另建风格版本") { pendingStyle = job }
                                }
                            }
                            if let path = job.styleReceiptPath {
                                Button("查看参考风格方案") {
                                    NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)])
                                }
                            }
                        }
                        if let execution = job.styleExecutionStatus {
                            Text(execution == "style_completed" ? "此前风格版本已完成并保留。可在原工作时间线上准备新方案，再另建版本；新版需要重新检查和播放确认。" : execution == "style_rejected" ? "新副本的参考风格已拒绝；先重新准备风格方案，再另建副本。旧副本不重放、不删除。" : execution == "styled_variant_pending_review"
                                ? "已创建新风格副本，画面和成片仍需单独确认。"
                                : (execution == "started" ? "风格执行已开始，请勿重复执行。" : "风格执行未确认完成，请检查回执；不自动重试。"))
                                .foregroundStyle(.secondary)
                            if let path = job.styleExecutionReceiptPath {
                                Button("查看风格执行回执") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                            }
                        }
                        if let status = job.styleStatus {
                            Text("已准备方案的画幅：" + job.styleFramingSummary)
                                .font(.caption).foregroundStyle(.secondary)
                            Text("已准备方案的纹理：" + job.styleTextureSummary)
                                .font(.caption).foregroundStyle(.secondary)
                            Text(status == "style_prepared_pending_execution"
                                ? "已准备 \(job.styleReadyCount ?? 0)/\(job.styleTotalCount ?? job.shotCount) 个颜色匹配候选、\(job.styleLayoutCount ?? 0) 个参考画框布局；尚未应用，不代表风格复刻完成。"
                                : (status == "preparing" ? "正在准备参考颜色与布局，不修改时间线"
                                   : (status == "style_unavailable" ? "当前配对不适合颜色匹配，请查看方案中的跳过原因。" : "参考颜色准备失败，请查看回执。")))
                                .foregroundStyle(.secondary)
                            if job.styleLayoutStatus == "prepared_pending_bridge_validation" {
                                Text("嵌入布局已测量并生成离线 Fusion 方案，仍待实际桥接验证，暂不能应用。")
                                    .font(.caption).foregroundStyle(.secondary)
                            } else if job.styleLayoutStatus == "prepared_pending_native_execution" {
                                Text("应用时按素材原始分辨率创建独立 Fusion 合成；居中裁切可能移除边缘内容，新画面必须重新确认。")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                        } else {
                            Text("支持有限 SDR 配色、可选轻微胶片颗粒、静态画框及明确选择的采样缩放或平移；不改变 HDR/色彩管理。转场与变速使用独立流程。")
                                .foregroundStyle(.secondary)
                        }
                    }
                    if job.canInspectPicture {
                        HStack {
                            Button("提取画面检查帧") {
                                Task {
                                    let succeeded = await model.previewOpenMontageJob(job, render: false)
                                    if succeeded && model.openMontageJobs.first(where: { $0.id == job.id })?.pictureFrames?.isEmpty == false {
                                        pictureReview = OpenMontagePictureReviewDraft()
                                        reviewJobID = job.id
                                    }
                                }
                            }
                            if job.pictureFrames?.isEmpty == false {
                                Button("查看并确认画面") {
                                    pictureReview = OpenMontagePictureReviewDraft()
                                    reviewJobID = job.id
                                }
                            }
                            Button("生成画面预览") { pendingPreview = job }
                                .disabled(!job.canRenderPreview || job.isOfficialResolve)
                            if job.picturePreview != nil {
                                Button("播放预览") { playbackJobID = job.id }
                            }
                        }
                    }
                }
                .padding(16)
                .frame(maxWidth: 1020, alignment: .leading)
                .frame(maxWidth: .infinity)
            }
        }
        .id(job.id)
    }

    private var inspector: some View {
        VStack(alignment: .leading, spacing: 0) {
            Picker("项目页面", selection: $projectPage) {
                Text(ProjectPage.progress.rawValue).tag(ProjectPage.progress)
                Text(ProjectPage.files.rawValue).tag(ProjectPage.files)
            }
            .labelsHidden()
            .pickerStyle(.segmented)
            .accessibilityIdentifier("openmontage-project-page")
            .frame(maxWidth: .infinity)
            .frame(height: 36)
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 13) {
                    if case .failed(let detail) = model.openMontageJobsReadback {
                        Label("无法读取项目", systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
                        DisclosureGroup("查看错误详情") {
                            Text(detail).font(.callout).textSelection(.enabled)
                        }
                        Button("重试读取") { Task { await model.refreshSelectedOpenMontageJob() } }
                    } else if let message = model.message {
                        Text(message).foregroundStyle(.red).textSelection(.enabled)
                            .accessibilityIdentifier("openmontage-operation-message")
                    }
                    if let activity = model.openMontageJobsReadback.activityMessage(isBusy: model.isBusy) {
                        ProgressView(activity).controlSize(.small)
                            .accessibilityIdentifier("montage-production-activity")
                    }
                    if projectPage == .files {
                        deliveryFiles
                    } else if let job = selectedJob {
                        productionFlow(job)
                        if model.nativeWritePending == true {
                            Text("上次 Resolve 操作待核对。").foregroundStyle(.orange)
                                .accessibilityIdentifier("openmontage-native-operation-pending")
                        }
                        if let notice = model.openMontageResolveNotice, notice.matches(job) {
                            Text(notice.text).foregroundStyle(notice.isError ? Color.red : Color.secondary)
                                .textSelection(.enabled)
                                .accessibilityIdentifier("openmontage-resolve-open-result")
                        }
                        if let advice = job.recoveryAdvice {
                            DisclosureGroup(advice.title) {
                                Text(advice.detail).font(.callout).textSelection(.enabled)
                                Button("刷新任务结果") { Task { await model.refreshOpenMontageJobs() } }
                                if let path = advice.recordPath {
                                    Button("查看相关回执") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                                }
                            }
                        }
                        Divider()
                        Button("风格与配乐…") { projectPage = .tools }
                        projectDetails(job)
                    }
                }
                .padding(12)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .background(MontageAppearance.canvas)
    }

    private var pictureReviewContent: some View {
        workbenchContent
        .disabled(model.isBusy)
        // A readback belongs to the model, not a transient SwiftUI view instance.
        // Navigation can replace this view while its initial read is in flight.
        .onAppear {
            model.refreshOpenMontageJobsInBackground()
            openGuidedHandoff()
        }
        .sheet(isPresented: $historyPresented) { MontageHistoryView() }
        .sheet(item: $connectionScope) { InternalResolveConnectionPane(scope: $0) }
        .onDisappear { model.openMontageWorkbenchSelection.dismissMusic() }
        .onChange(of: selectedJob?.id) { _, _ in
            selectedShot = nil
            if projectPage == .tools { projectPage = .progress }
            pendingOpenWorkingCopy = nil
            pendingMusicReconciliation = nil
            pendingMusicVersion = nil
            pendingRetimes = nil
            retimePreparationJob = nil
            continuationPicture = nil
            continuationReview = nil
            continuationMusic = nil
            continuationExecution = nil
            continuationNotice = nil
        }
        .alert("允许任务模型检查这批画面？", isPresented: Binding(
            get: { continuationPicture != nil }, set: { if !$0 { continuationPicture = nil } }
        ), presenting: continuationPicture) { job in
            Button("允许并继续") {
                continuationPicture = nil
                continueProduction(job, allowFlash: true)
            }
            if job.hdrCreativeStatus != "hdr_creative_flash_required" && job.hdrCreativeStatus != "hdr_creative_picture_review_required" {
                Button("我自己看") {
                    continuationPicture = nil
                    guard selectedJob == job else { return }
                    continuationReview = job
                    presentProductionStep(job)
                }
            }
            Button("稍后", role: .cancel) { continuationPicture = nil }
        } message: { job in
            if job.hdrCreativeStatus == "hdr_creative_flash_required" {
                Text("向 \(job.pictureService) 发送每个镜头技术还原后的一张缩小取样，用于识别片型和风格。")
            } else if job.hdrCreativeStatus == "hdr_creative_picture_review_required" {
                Text("向 \(job.pictureService) 发送每个镜头调色前后各一张缩小取样，用于比对画面。")
            } else {
                Text(job.pictureAIUploadDescription)
            }
        }
        .alert("打开已有 Resolve 工作副本", isPresented: Binding(
            get: { pendingOpenWorkingCopy != nil }, set: { if !$0 { pendingOpenWorkingCopy = nil } }
        ), presenting: pendingOpenWorkingCopy) { job in
            Button("保存当前项目并打开") { Task { await model.openOpenMontageWorkingCopy(job) } }
            Button("取消", role: .cancel) { pendingOpenWorkingCopy = nil }
        } message: { job in
            Text("目标项目：\(job.projectName ?? "")\n工作副本：\(job.timelineName ?? "")\n若需切换项目，先保存当前 Resolve 项目。只打开已有副本，不创建、不重剪、不渲染，也不批准画面或成片。项目不在当前文件夹时停止，不自动导入。")
        }
        .alert(rhythmMode.title, isPresented: Binding(
            get: { pendingRhythm != nil }, set: { if !$0 { pendingRhythm = nil } }
        ), presenting: pendingRhythm) { job in
            Button("仅准备新计划") { Task { await model.prepareOpenMontageRhythm(job, mode: rhythmMode) } }
            Button("取消", role: .cancel) { pendingRhythm = nil }
        } message: { _ in
            Text(rhythmMode.explanation)
        }
        .fileImporter(isPresented: $projectPickerPresented, allowedContentTypes: [.folder]) { result in
            switch result {
            case .success(let url):
                Task { await model.prepareOpenMontageProject(path: url.path) }
            case .failure(let error):
                let cocoa = error as NSError
                if cocoa.domain != NSCocoaErrorDomain || cocoa.code != NSUserCancelledError {
                    model.message = error.localizedDescription
                }
            }
        }
        .sheet(isPresented: Binding(get: { reviewJobID != nil }, set: { if !$0 { reviewJobID = nil } }), onDismiss: {
            guard let reviewed = continuationReview else { return }
            continuationReview = nil
            if let fresh = selectedJob, fresh.id == reviewed.id, fresh.planSHA256 == reviewed.planSHA256,
               fresh.planPath == reviewed.planPath, fresh.frameCaptureReceipt == reviewed.frameCaptureReceipt,
               fresh.canRenderPreview {
                continueProduction(fresh)
            }
        }) {
            if let job = model.openMontageJobs.first(where: { $0.id == reviewJobID }) {
                OpenMontagePictureReviewSheet(job: job, model: model, draft: $pictureReview) {
                    if reviewJobID == job.id { reviewJobID = nil }
                }.id(job.id)
            }
        }
        .sheet(isPresented: Binding(get: { playbackJobID != nil }, set: { if !$0 { playbackJobID = nil } })) {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Text("画面预览").font(.title2)
                    Spacer()
                    Button("关闭") { playbackJobID = nil }
                }
                Text("这是无声画面预览，不是最终成片。字幕和片尾为可选项。")
                    .foregroundStyle(.secondary)
                if let preview = model.openMontageJobs.first(where: { $0.id == playbackJobID })?.picturePreview {
                    OpenMontagePreviewPlayer(path: preview).id(preview)
                    Button("在 Finder 中查看预览") {
                        NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: preview)])
                    }
                }
            }
            .padding(20).frame(width: 960, height: 640)
        }
    }

    private var playbackContent: some View {
        pictureReviewContent
        .alert("新建独立配乐版本？", isPresented: Binding(
            get: { pendingMusicVersion != nil }, set: { if !$0 { pendingMusicVersion = nil } }
        )) {
            Button("取消", role: .cancel) { pendingMusicVersion = nil }
            Button("新建配乐版本") {
                guard let job = pendingMusicVersion else { return }
                pendingMusicVersion = nil
                Task { await model.createOpenMontageMusicVersion(job) }
            }
        } message: {
            Text(pendingMusicVersion?.musicVersionConfirmation ?? "创建独立副本，不修改原版本。")
        }
        .sheet(isPresented: Binding(get: { finalPlaybackJobID != nil }, set: { if !$0 { finalPlaybackJobID = nil } })) {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Text("成片播放与确认").font(.title2)
                    Spacer()
                    Button("关闭") { finalPlaybackJobID = nil }
                }
                if let job = model.openMontageJobs.first(where: { $0.id == finalPlaybackJobID }),
                   let path = job.hdrMasterOutputPath ?? job.finalOutput {
                    let hdr = job.hdrMasterOutputPath != nil
                    let hasMusic = hdr || job.finalAudioMode == "prepared_music"
                    Text(hasMusic ? "请完整播放并听取配乐，检查画面、配乐衔接和结尾。" : "请完整播放并检查无声成片的画面。")
                    if hdr { Text("此播放器预览 ProRes PQ 母版。交付时请保留同一目录的 Dolby Vision XML。") }
                    OpenMontagePreviewPlayer(path: path).id(path)
                    if job.canConfirmFinal || job.hdrMasterStatus == "hdr_master_pending_playback" {
                        Toggle("我已完整播放，检查画面、节奏与结尾", isOn: $finalReview.watchedFull)
                        if hasMusic {
                            Toggle("我已听取完整音频，检查衔接、响度和结尾", isOn: $finalReview.audioHeard)
                        }
                        TextField("实际播放观察", text: $finalReview.observation)
                        Button("确认此成片") {
                            guard let review = finalReview.payload(for: job) else { return }
                            Task {
                                let confirmed = hdr ? await model.confirmOpenMontageHDRMaster(job, review: review)
                                    : await model.confirmOpenMontageFinal(job, review: review)
                                if confirmed { finalPlaybackJobID = nil }
                            }
                        }.disabled(model.isBusy || finalReview.payload(for: job) == nil)
                    } else if job.finalStatus == "completed" || job.hdrMasterStatus == "hdr_master_playback_confirmed" {
                        Text("此输出已有明确播放确认。")
                    }
                    Button("在 Finder 中查看成片") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                }
                if let message = model.message { Text(message).foregroundStyle(.red) }
            }.padding(20).frame(width: 960, height: 760)
        }
        .sheet(isPresented: Binding(get: { musicPlaybackJobID != nil }, set: { if !$0 { musicPlaybackJobID = nil } })) {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Text("试听准备好的配乐").font(.title2)
                    Spacer()
                    Button("关闭") { musicPlaybackJobID = nil }
                }
                Text("任务配乐试听；是否已接入 Resolve 请查看任务回执。试听窗口不代表音频审核或最终成片完成。")
                if let job = model.openMontageJobs.first(where: { $0.id == musicPlaybackJobID }), let path = job.soundtrackPath {
                    Text(job.musicPreparationDescription).font(.callout)
                    OpenMontagePreviewPlayer(path: path).id(path)
                    HStack {
                        Button("在 Finder 中查看配乐") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                        if let receipt = job.musicReceiptPath {
                            Button("查看配乐处理回执") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: receipt)]) }
                        }
                    }
                }
            }.padding(20).frame(width: 680, height: 340)
        }
    }

    var body: some View {
        playbackContent
        .sheet(item: $musicOfferPresented) { offer in
            VStack(alignment: .leading, spacing: 16) {
                Text("已自动找到配乐").font(.largeTitle.weight(.semibold))
                Text(offer.track.title).font(.title2)
                Text(offer.track.artist).font(.body).foregroundStyle(.secondary)
                Link("查看使用许可", destination: offer.track.licenseURL)
                if acceptingMusicOffer { ProgressView("正在准备配乐…") }
                if let message = model.message { Text(message).foregroundStyle(.orange).textSelection(.enabled) }
                HStack {
                    Button("稍后") { musicOfferPresented = nil }
                        .montageActionGlass()
                        .disabled(acceptingMusicOffer)
                    Spacer()
                    Button("确认许可并使用") {
                        acceptingMusicOffer = true
                        Task {
                            defer { acceptingMusicOffer = false }
                            guard await model.prepareAutomaticOnlineMusic(offer) else { return }
                            musicOfferPresented = nil
                            if let fresh = selectedJob, offer.matches(fresh) { continueProduction(fresh) }
                        }
                    }
                    .montageActionGlass(prominent: true)
                    .controlSize(.large)
                    .disabled(acceptingMusicOffer || model.isBusy || model.automaticMusicOffer != offer)
                }
            }
            .padding(26)
            .frame(width: 500)
            .interactiveDismissDisabled(acceptingMusicOffer)
        }
        .sheet(item: $retimePreparationJob) { job in OpenMontageRetimePane(job: job) }
        .alert("创建独立变速副本？", isPresented: Binding(
            get: { pendingRetimes != nil }, set: { if !$0 { pendingRetimes = nil } }
        )) {
            Button("取消", role: .cancel) { pendingRetimes = nil }
            Button("允许一次创建") {
                guard let job = pendingRetimes else { return }
                pendingRetimes = nil
                Task { await model.executeOpenMontageRetimes(job) }
            }
        } message: {
            Text("导入已准备的 \(pendingRetimes?.retimePreparedCount ?? 0) 个镜头变速方案，创建独立时间线和任务。请先打开此任务的 Resolve 工作副本。原时间线、素材和旧成片保留；同一方案只执行一次，新版不沿用旧画面或播放确认。")
        }
        .sheet(item: $effectsPreparationJob) { job in OpenMontageEffectsPane(job: job) }
        .alert("创建独立转场副本？", isPresented: Binding(
            get: { pendingEffects != nil }, set: { if !$0 { pendingEffects = nil } }
        )) {
            Button("取消", role: .cancel) { pendingEffects = nil }
            Button("允许一次创建") {
                guard let job = pendingEffects else { return }
                pendingEffects = nil
                Task { await model.executeOpenMontageEffects(job) }
            }
        } message: {
            Text("将导入已准备的 \(pendingEffects?.effectsPreparedCount ?? 0) 处交叉溶解到一个新时间线，并创建独立任务。请先打开此任务的 Resolve 工作副本。原画面、颜色、音轨和旧成片保留；同一准备只执行一次。结束后回到原副本，新版仍需独立检查和播放。")
        }
        .alert("核对现有配乐？", isPresented: Binding(
            get: { pendingMusicReconciliation != nil }, set: { if !$0 { pendingMusicReconciliation = nil } }
        )) {
            Button("取消", role: .cancel) { pendingMusicReconciliation = nil }
            Button("核对并保存恢复记录") {
                guard let job = pendingMusicReconciliation else { return }
                pendingMusicReconciliation = nil
                Task { await model.reconcileOpenMontageMusic(job) }
            }
        } message: {
            Text("请保持此任务的 Resolve 工作副本打开。软件会核对已有音轨，保存项目与时间范围证明，再恢复导出入口。旧异常记录保留，不会再次追加配乐；完成后仍需播放与听音确认。")
        }
        .alert("将配乐导入工作副本？", isPresented: Binding(
            get: { pendingMusicImport != nil }, set: { if !$0 { pendingMusicImport = nil } }
        )) {
            Button("取消", role: .cancel) { pendingMusicImport = nil }
            Button("允许一次导入") {
                guard let job = pendingMusicImport else { return }
                pendingMusicImport = nil
                Task { await model.applyOpenMontageMusic(job) }
            }
        } message: {
            Text("请选择此任务的 Resolve 工作副本。另存项目备份后，新增立体声音轨并接入当前任务配乐。若已有音频或读回不符则停止，不覆盖原素材、原时间线或旧输出，也不自动重复追加。导入不代表完成试听或最终成片。")
        }
        .alert("创建独立参考风格副本？", isPresented: Binding(
            get: { pendingStyle != nil }, set: { if !$0 { pendingStyle = nil } }
        )) {
            Button("取消", role: .cancel) { pendingStyle = nil }
            Button("创建并应用一次") {
                guard let job = pendingStyle else { return }
                pendingStyle = nil
                Task { await model.executeOpenMontageStyle(job) }
            }
        } message: {
            Text("方案画幅：\(pendingStyle?.styleFramingSummary ?? "尚无方案")\n方案纹理：\(pendingStyle?.styleTextureSummary ?? "尚无方案")\n" + (pendingStyle?.canCreateStyleAfterCompletion == true
                ? "保留此前已完成的副本、成片和确认记录。从原工作时间线和新准备的方案另建风格版本，不叠加旧版调色。新版的颜色、窗口裁切和播放必须重新确认。"
                : pendingStyle?.canCreateStyleAfterFailure == true
                ? "保留上次失败或被拒绝的副本和回执，不继续其操作。请回到原工作时间线；重新核对其画面、原调色和色彩流程均未变化后，另建一个新副本。完成后仍须检查新画面。"
                : "请选择此任务的 Resolve 工作时间线。保存项目和原调色后，复制为新任务，按已准备方案追加参考颜色节点；明确选择跟随参考时，按方案添加静态画框、采样缩放或输出空间平移。旧时间线与成片保留，不覆盖已有 Fusion 合成。已有音轨会停止执行，请先应用风格后配乐。完成后必须检查新画面，不能自动认定风格复刻成功。"))
        }
        .alert("生成画面预览？", isPresented: Binding(
            get: { pendingPreview != nil }, set: { if !$0 { pendingPreview = nil } }
        )) {
            Button("取消", role: .cancel) { pendingPreview = nil }
            Button("生成预览") {
                guard let job = pendingPreview else { return }
                pendingPreview = nil
                Task { await model.previewOpenMontageJob(job, render: true) }
            }
        } message: {
            Text("请在 Resolve 打开该任务的项目并选择工作副本。核对画面检查及源范围后，另存1080p、原帧率的无声画面预览；不覆盖旧输出，不代表完整成片已完成。字幕和片尾为可选项。")
        }
        .alert(pendingFinal?.canReconcileCompletedDelivery == true ? "恢复已有成片？" : pendingFinal?.canReconcileDeliveryStart == true ? "封存启动前失败？" : pendingFinal?.canReconcileDeliverySettings == true ? "恢复导出设置？" : pendingFinal?.finalStatus == "publication_recovery_pending" ? "恢复交付记录？" : pendingFinal?.finalStatus == nil ? "导出成片？" : "另存新的成片？", isPresented: Binding(
            get: { pendingFinal != nil }, set: { if !$0 { pendingFinal = nil } }
        )) {
            Button("取消", role: .cancel) { pendingFinal = nil }
            Button(pendingFinal?.canReconcileCompletedDelivery == true || pendingFinal?.canReconcileDeliveryStart == true || pendingFinal?.canReconcileDeliverySettings == true || pendingFinal?.finalStatus == "publication_recovery_pending" ? "确认恢复" : "确认导出") {
                guard let job = pendingFinal else { return }
                pendingFinal = nil
                Task {
                    if job.canReconcileCompletedDelivery { await model.reconcileOpenMontageCompletedDelivery(job) }
                    else if job.canReconcileDeliveryStart { await model.reconcileOpenMontageDeliveryStart(job) }
                    else if job.canReconcileDeliverySettings { await model.reconcileOpenMontageDeliverySettings(job) }
                    else { await model.renderOpenMontageFinal(job) }
                }
            }
        } message: {
            Text(pendingFinal?.canReconcileCompletedDelivery == true
                ? "核对同一渲染任务和已有视频，导出一份本地调色诊断项目，保留原未知记录并恢复交付记录。不新建、启动或删除渲染任务。此操作只尝试一次，失败后需核查记录；成功后仍需完整播放和听审确认。"
                : pendingFinal?.canReconcileDeliveryStart == true
                ? "核对原启动在调用渲染前停止，保留旧未知记录与队列任务，封存独立证明并准备另一个导出目录。本步不创建、启动或删除渲染任务；随后新导出仍需单独确认。"
                : pendingFinal?.canReconcileDeliverySettings == true
                ? "核对原导出确实在入队前停止，保存旧失败与独立恢复记录，并准备新的导出尝试。本步不会创建或启动渲染；随后导出仍需另行确认。"
                : pendingFinal?.finalStatus == "publication_recovery_pending"
                ? "重新核对现有文件与原生记录，只补齐交付记录，不重新渲染。完成后仍需完整看听确认。"
                : pendingFinal?.musicApplyStatus == nil
                ? "本次明确选择无声成片。核对工作副本后另存1080p原帧率视频，不覆盖旧文件。导出后需要完整播放确认；字幕和片尾可选。"
                : "使用此任务已经接入的配乐。核对画面和音轨后另存1080p原帧率视频，不覆盖旧文件。导出后需要完整播放和试听确认；字幕和片尾可选。")
        }
        .alert("创建新的 Resolve 项目？", isPresented: Binding(
            get: { pendingExecution != nil }, set: { if !$0 { pendingExecution = nil } }
        )) {
            Button("取消", role: .cancel) { pendingExecution = nil; continuationExecution = nil }
            Button("执行") {
                guard let job = pendingExecution else { return }
                pendingExecution = nil
                let continueAfter = continuationExecution == job
                continuationExecution = nil
                Task {
                    if continueAfter && selectedJob != job { return }
                    await model.executeOpenMontageJob(job)
                    if continueAfter, let fresh = selectedJob, fresh.id == job.id, fresh.planSHA256 == job.planSHA256,
                       fresh.planPath == job.planPath, fresh.canInspectPicture {
                        continueProduction(fresh)
                    }
                }
            }
        } message: {
            Text(pendingExecution?.executionConfirmation ?? "请重新选择当前制作任务。")
        }
    }

}

struct OpenMontageMusicPane: View {
    @EnvironmentObject private var model: AppModel
    let job: OpenMontageJob
    let close: () -> Void
    let onPrepared: () -> Void
    @State private var draft = OpenMontageMusicDraft()
    @State private var pickerPresented = false
    @State private var library: OpenMontageMusicLibrary?
    @State private var libraryError: String?

    init(job: OpenMontageJob, onPrepared: @escaping () -> Void = {}, close: @escaping () -> Void) {
        self.job = job
        self.close = close
        self.onPrepared = onPrepared
        _draft = State(initialValue: job.rhythmMusicRequest?.draft ?? OpenMontageMusicDraft(sourceChoice: .recommended))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("配乐来源与节奏").font(.title2)
                Spacer()
                Button("收起", action: close).disabled(model.isBusy)
            }
            Text("参考片音轨、推荐音乐和你的音乐使用同一套试听、节奏与导出流程。复用 OpenMontage 能量分析、淡入淡出与响度处理；能量段选择不是逐拍卡点，只另存配乐，不修改原文件。")
                .foregroundStyle(.secondary)
            if let request = job.rhythmMusicRequest {
                Text(request.matches(draft)
                    ? "当前草稿沿用节奏版依据的原音乐、精确起点与处理参数；按新时间线时长另存配乐。"
                    : "配乐草稿已改变，原节奏依据不再对应。可以继续使用当前画面；如需重新卡点，请准备新的节拍版。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Picker("配乐来源", selection: Binding(get: { draft.sourceChoice }, set: { draft.selectSource($0) })) {
                ForEach(OpenMontageMusicSource.allCases, id: \.self) { source in
                    Text(source.title).tag(source)
                }
            }.disabled(model.isBusy)
            switch draft.sourceChoice {
            case .recommended:
                OpenMontageOnlineMusicPane(job: job) { track in
                    draft.selectLibraryTrack(track)
                    Task { library = try? await model.listOpenMontageMusicLibrary() }
                }.id(job.id + job.planPath + job.planSHA256)
                OpenMontageMusicLibraryPane(library: library, error: libraryError, duration: job.durationSeconds,
                    selectedPath: draft.path) { track in draft.selectLibraryTrack(track) }
                    .disabled(model.isBusy)
                Text(draft.path.isEmpty ? "先在对话中让助手推荐，再选用曲库中的曲目。" : draft.path)
                    .font(.caption).textSelection(.enabled)
            case .provided:
                Button("选择我提供的音乐文件") { pickerPresented = true }.disabled(model.isBusy)
                Text(draft.path.isEmpty ? "尚未选择" : draft.path).font(.caption).textSelection(.enabled)
            case .reference:
                Text("使用此任务绑定的本地参考片音轨，不替换为当前对话中其他参考视频。默认保留完整混音，也可单独选择本地人声分离。")
                    .font(.caption)
                if job.referenceStyleAvailable == true {
                    Toggle("我确认有权使用参考片中的音频", isOn: $draft.referenceRightsConfirmed)
                        .disabled(model.isBusy)
                    OpenMontageAudioSeparationPane(removeVocals: $draft.removeReferenceVocals)
                        .id(job.id + job.planPath + job.planSHA256)
                } else {
                    Text("此任务未绑定参考片。请先从复刻入口提供参考视频，或选择其他配乐来源。")
                        .foregroundStyle(.secondary)
                }
            }
            Picker("音乐起点", selection: $draft.startMode) {
                Text("推荐能量段").tag("best_window")
                Text("从头开始").tag("from_start")
                Text("指定起点").tag("manual")
            }
            if draft.startMode == "manual" { TextField("起点（秒）", value: $draft.offsetSeconds, format: .number) }
            Toggle("音乐不足时循环使用", isOn: $draft.loop)
            HStack {
                TextField("淡入（秒）", value: $draft.fadeInSeconds, format: .number)
                TextField("淡出（秒）", value: $draft.fadeOutSeconds, format: .number)
            }
            HStack {
                Text("目标响度（LUFS）")
                Slider(value: $draft.targetLUFS, in: -30 ... -10, step: 1)
                Text("\(draft.targetLUFS, specifier: "%.0f")")
            }
            Text("试听设置：淡入 \(draft.fadeInSeconds, specifier: "%.2f") 秒、淡出 \(draft.fadeOutSeconds, specifier: "%.2f") 秒、\(draft.targetLUFS, specifier: "%.0f") LUFS；可在生成前修改。循环音乐暂不支持能量切点调整。")
                .font(.caption).foregroundStyle(.secondary)
            if let message = model.message { Text(message).foregroundStyle(.red).textSelection(.enabled) }
            if model.isBusy { ProgressView("正在处理配乐，请等待当前操作完成…") }
            Button("准备配乐并返回试听") {
                Task { if await model.prepareOpenMontageMusic(job, draft: draft) { close(); onPrepared() } }
            }.disabled(model.isBusy || draft.options(duration: job.durationSeconds) == nil ||
                (draft.sourceChoice == .reference && job.referenceStyleAvailable != true))
        }
        .padding(22)
        .frame(maxWidth: 740, alignment: .leading)
        .task {
            do { library = try await model.listOpenMontageMusicLibrary() }
            catch { if !Task.isCancelled { libraryError = error.localizedDescription } }
        }
        .fileImporter(isPresented: $pickerPresented, allowedContentTypes: [.audio]) { result in
            switch result {
            case .success(let url): draft.path = url.path
            case .failure(let error):
                let cocoa = error as NSError
                if cocoa.domain != NSCocoaErrorDomain || cocoa.code != NSUserCancelledError { model.message = error.localizedDescription }
            }
        }
    }
}

private struct OpenMontageMusicLibraryPane: View {
    let library: OpenMontageMusicLibrary?
    let error: String?
    let duration: Double
    let selectedPath: String
    let select: (OpenMontageMusicTrack) -> Void

    var body: some View {
        // An explicit heading preserves accessible children without the native
        // GroupBox tree that crashes the computer-control service on this Mac.
        VStack(alignment: .leading, spacing: 10) {
            Text("项目音乐库").font(.headline).accessibilityAddTraits(.isHeader)
            VStack(alignment: .leading, spacing: 10) {
                Text("复用 OpenMontage 曲库发现。曲风与授权来自登记资料，尚未试听；选择只填写路径，不启动准备或导入。")
                    .font(.caption).foregroundStyle(.secondary)
                if let error { Text(error).foregroundStyle(.red).textSelection(.enabled) }
                else if let library {
                    if library.tracks.isEmpty {
                        Text("库内暂无支持的音频。可将有权使用的音乐放到工作区 music_library，或选择本地文件。")
                            .font(.caption)
                    }
                    ForEach(library.tracks) { track in
                        VStack(alignment: .leading, spacing: 4) {
                            HStack {
                                Text(track.displayName).font(.headline)
                                if let artist = track.metadata.artist { Text(artist).foregroundStyle(.secondary) }
                                Spacer()
                                Button(selectedPath == track.path ? "已选择" : "选用此曲") { select(track) }
                                    .accessibilityIdentifier("music-library-track-" + track.name)
                            }
                            if let description = track.metadata.description { Text(description).font(.caption) }
                            Text(track.rightsNote).font(.caption).textSelection(.enabled)
                            if let license = track.metadata.licenseURL { Text(license).font(.caption).textSelection(.enabled) }
                            if let length = track.durationSeconds {
                                if length < duration {
                                    Text("音乐约 \(length, specifier: "%.1f") 秒，短于成片；请换曲或明确启用循环。")
                                        .font(.caption).foregroundStyle(.secondary)
                                } else {
                                    Text("音乐约 \(length, specifier: "%.1f") 秒，成片 \(duration, specifier: "%.1f") 秒。")
                                        .font(.caption).foregroundStyle(.secondary)
                                }
                            }
                        }.padding(.vertical, 4)
                    }
                } else { ProgressView("读取本地曲库…") }
            }.frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

struct OpenMontagePictureReviewPane: View {
    private struct ImageScope: Hashable {
        let jobID: String
        let capture: String?
    }
    let job: OpenMontageJob
    @Binding var draft: OpenMontagePictureReviewDraft
    @State private var navigation = OpenMontagePictureReviewNavigation()
    @State private var showComparison = true
    @State private var groupedView = true
    @State private var readableImages: [ImageScope: Set<String>] = [:]
    @State private var savedScope: PictureObservationStore.Scope?
    @State private var draftNotice = ""

    private var frames: [OpenMontageReviewFrame] { job.pictureFrames ?? [] }
    private var selected: OpenMontageReviewFrame? { navigation.selectedFrame(in: frames) }
    private var cutIndices: [Int] { Array(Set(frames.map(\.cutIndex))).sorted() }
    private var groups: [OpenMontagePictureReviewGroup] { OpenMontagePictureReviewNavigation.groups(in: frames) }
    private var selectedGroupIndex: Int? { navigation.selectedGroupIndex(in: groups) }
    private var selectedGroup: OpenMontagePictureReviewGroup? { selectedGroupIndex.map { groups[$0] } }
    private var imageScope: ImageScope { ImageScope(jobID: job.jobID, capture: job.frameCaptureReceipt) }
    private var readablePaths: Set<String> { readableImages[imageScope] ?? [] }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !draftNotice.isEmpty { Text(draftNotice).font(.caption).textSelection(.enabled) }
            Text("已填写并确认 \(draft.completedFrameCount(for: job))/\(frames.count) 帧 · 完成 \(draft.completedShotCount(for: job))/\(job.shotCount) 个镜头")
                .font(.callout)
            ProgressView(value: Double(draft.completedFrameCount(for: job)), total: Double(max(1, frames.count)))
            Picker("查看方式", selection: $groupedView) {
                Text("分组对照").tag(true)
                Text("单帧放大").tag(false)
            }.pickerStyle(.segmented).frame(maxWidth: 260)
            if groupedView {
                groupNavigation
            } else {
                HStack {
                Button("上一帧") { navigation.select(navigation.selectedIndex - 1, in: frames) }
                    .disabled(navigation.selectedIndex == 0 || frames.isEmpty)
                Picker("镜头", selection: Binding(
                    get: { selected?.cutIndex ?? 0 },
                    set: { navigation.selectCut($0, in: frames) })) {
                    ForEach(cutIndices, id: \.self) { cut in Text("镜头 \(cut)").tag(cut) }
                }.frame(maxWidth: 180).disabled(frames.isEmpty)
                Button("下一帧") { navigation.select(navigation.selectedIndex + 1, in: frames) }
                    .disabled(navigation.selectedIndex + 1 >= frames.count)
                Spacer()
                Button("下一待检查帧") { navigation.nextUnfinished(in: frames, draft: draft) }
                    .disabled(frames.isEmpty || draft.completedFrameCount(for: job) == frames.count)
                }
            }
            if !groupedView, let selected {
                let indices = frames.indices.filter { frames[$0].cutIndex == selected.cutIndex }
                if indices.count > 3 {
                    positionPicker(indices).pickerStyle(.menu).frame(maxWidth: 360)
                } else {
                    positionPicker(indices).pickerStyle(.segmented)
                }
            }
            if !job.canConfirmPictureReview {
                Text("检查帧或对照记录不完整，不能提交；请关闭后重新提取。")
                    .font(.caption).foregroundStyle(.orange)
            }
            ScrollView {
                if groupedView, let group = selectedGroup {
                    VStack(alignment: .leading, spacing: 12) {
                        Text(group.frames.contains(where: { $0.retimeSample == true }) ? "变速采样按时间排列，包含段内和边界位置；逐张检查画面推进、画幅和黑屏情况。" : group.id.composite ? "转场采样按时间排列；逐张记录叠加、衔接和黑屏情况。"
                             : "首、中、末帧按时间排列；每张分别填写，不复制同一段观察。")
                            .font(.caption).foregroundStyle(.secondary)
                        // Only the selected review group is loaded. A non-lazy
                        // grid keeps its editable AX children alive while
                        // scrolling; macOS27 traps in the lazy grid's AX scroll.
                        Grid(alignment: .leading, horizontalSpacing: 16, verticalSpacing: 16) {
                            ForEach(Array(stride(from: 0, to: group.frames.count, by: 2)), id: \.self) { row in
                                GridRow {
                                    ForEach(Array(group.frames.enumerated()).dropFirst(row).prefix(2), id: \.element.path) { offset, frame in
                                        groupFrameEditor(frame, offset: offset, group: group)
                                    }
                                }
                            }
                        }.id(group.id)
                    }
                } else if let frame = selected {
                    frameEditor(frame).id(frame.path)
                } else {
                    Text("当前没有可查看的检查帧，请重新提取。")
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
            if groupedView, let group = selectedGroup {
                HStack {
                    Button(job.requiresColorReview ? "确认本组已查看，颜色和画面可接受" : "确认本组已查看") {
                        draft.confirmGroup(group, for: job, readablePaths: readablePaths)
                    }.disabled(!draft.canConfirmGroup(group, for: job, readablePaths: readablePaths) || group.isComplete(in: draft))
                    Text(job.requiresColorReview ? "先逐帧填写颜色及画面观察，并查看本组图片；确认表示本组颜色和画面可接受。"
                         : "先逐帧填写并查看本组图片；只确认本组，不提交全部检查。")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
        }
        .onAppear { restoreObservations() }
        .onChange(of: job.frameCaptureReceipt) { _, _ in resetForNewCapture(); restoreObservations() }
        .onChange(of: job.jobID) { _, _ in resetForNewCapture(); restoreObservations() }
        .onChange(of: job.planSHA256) { _, _ in resetForNewCapture(); restoreObservations() }
    }

    private func restoreObservations() {
        savedScope = nil
        draft.confirmedPaths.removeAll()
        guard let receipt = job.frameCaptureReceipt else { return }
        do {
            let scope = try PictureObservationStore.scope(job: job.jobID, plan: job.planSHA256,
                                                        paths: [receipt] + frames.map(\.path))
            let notes = try PictureObservationStore.live.load(scope)
            draft.observations = notes
            savedScope = scope
            draftNotice = notes.isEmpty ? "观察文字自动保存在本机；重新打开后须重新确认各帧。"
                : "已恢复 \(notes.count) 条观察文字；请核对当前图片并重新勾选，旧确认不会恢复。"
        } catch {
            draft.observations = [:]
            draftNotice = "观察草稿未能读取或绑定当前采样；未恢复旧确认。"
        }
    }

    private func saveObservations() {
        guard let scope = savedScope, scope.job == job.jobID, scope.plan == job.planSHA256,
              let receipt = job.frameCaptureReceipt, scope.evidence[receipt] != nil else {
            draftNotice = "草稿未保存：当前采样绑定不可用。请保留本窗口。"; return
        }
        do {
            try PictureObservationStore.live.save(draft.observations, scope: scope)
            draftNotice = "观察文字已保存到本机；重新打开后须重新确认各帧。"
        } catch {
            draftNotice = "草稿保存失败；已填文字仅在本窗口中，请勿关闭。"
        }
    }

    private func resetForNewCapture() {
        draft = OpenMontagePictureReviewDraft()
        navigation.reset()
        readableImages.removeAll()
    }

    private func groupFrameEditor(_ frame: OpenMontageReviewFrame, offset: Int,
                                  group: OpenMontagePictureReviewGroup) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(frame.retimeSample == true ? "变速采样 · 帧 \(frame.recordFrame)" : group.id.composite ? "转场采样 \(offset + 1)"
                     : OpenMontagePictureReviewNavigation.temporalLabel(at: offset)).font(.headline)
                Spacer()
                Button("放大") { navigation.select(group.frameIndices[offset], in: frames); groupedView = false }
            }
            frameEditor(frame, compact: true)
        }.frame(maxWidth: .infinity, alignment: .leading)
            .padding(10).background(.quaternary, in: RoundedRectangle(cornerRadius: 8))
            .accessibilityElement(children: .contain)
    }

    private var groupNavigation: some View {
        HStack {
            Button("上一组") { navigation.selectGroup((selectedGroupIndex ?? 0) - 1, groups: groups, frames: frames) }
                .disabled((selectedGroupIndex ?? 0) == 0 || groups.isEmpty)
            Picker("检查组", selection: Binding(
                get: { selectedGroupIndex ?? 0 },
                set: { navigation.selectGroup($0, groups: groups, frames: frames) })) {
                ForEach(groups.indices, id: \.self) { index in Text(groups[index].title).tag(index) }
            }.frame(maxWidth: 260).disabled(groups.isEmpty)
            Button("下一组") { navigation.selectGroup((selectedGroupIndex ?? 0) + 1, groups: groups, frames: frames) }
                .disabled((selectedGroupIndex ?? 0) + 1 >= groups.count)
            Spacer()
            Button("下一待检查组") { navigation.nextUnfinishedGroup(in: groups, frames: frames, draft: draft) }
                .disabled(groups.isEmpty || groups.allSatisfy { $0.isComplete(in: draft) })
        }
    }

    private func positionPicker(_ indices: [Int]) -> some View {
        Picker("检查位置", selection: Binding(
            get: { navigation.selectedIndex }, set: { navigation.select($0, in: frames) })) {
            ForEach(Array(indices.enumerated()), id: \.element) { offset, index in
                Text(frames[index].retimeSample == true ? "变速帧 \(frames[index].recordFrame)" : frames[index].isEffectComposite ? "转场帧 \(frames[index].recordFrame)"
                     : job.isEffectsVariant == true ? "单镜头采样 \(offset + 1)"
                     : OpenMontagePictureReviewNavigation.temporalLabel(at: offset)).tag(index)
            }
        }
    }

    private func frameEditor(_ frame: OpenMontageReviewFrame, compact: Bool = false) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(frame.isEffectComposite ? "镜头 \(frame.cutIndex) 后的转场 · 时间线帧 \(frame.recordFrame)"
                 : "镜头 \(frame.cutIndex) · 时间线帧 \(frame.recordFrame)").font(.caption)
            if let pair = job.styleComparisonFrames?.first(where: { $0.path == frame.path }) {
                if !compact {
                    Toggle("显示参考与原帧对照（关闭可放大当前帧）", isOn: $showComparison)
                }
                if compact || showComparison {
                    HStack(alignment: .top, spacing: 8) {
                        reviewImage("参考中帧", path: pair.referencePath, height: compact ? 90 : 220)
                        reviewImage(job.revisionParentJobID == nil ? "原画面同帧" : "上一版同帧", path: pair.beforePath, height: compact ? 90 : 220)
                        reviewImage("当前画面", path: frame.path, height: compact ? 90 : 220)
                    }
                } else {
                    reviewImage("当前画面", path: frame.path, height: 260)
                }
                Text(job.revisionParentJobID != nil ? "此帧保留上一版配色和画幅；核对当前画面、主体及边缘。" : pair.layoutApplied == true
                    ? "此帧已应用窗口布局；核对裁切、主体保留、背景与画幅。"
                    : (pair.applied ? "此帧已追加颜色调整；核对偏色、暗部与高光细节。" : "此帧保留原调色，仍需检查画面。"))
                    .font(.caption).foregroundStyle(.secondary)
            } else {
                reviewImage("当前画面", path: frame.path, height: compact ? 180 : 260)
            }
            TextField(job.pictureObservationPrompt(for: frame), text: Binding(
                get: { draft.observations[frame.path] ?? "" },
                set: { draft.observations[frame.path] = $0; saveObservations() }), axis: .vertical)
                .lineLimit(2...3)
            Toggle(job.pictureConfirmationLabel, isOn: Binding(
                    get: { draft.confirmedPaths.contains(frame.path) },
                    set: { if $0 { draft.confirmedPaths.insert(frame.path) }
                           else { draft.confirmedPaths.remove(frame.path) } }))
            Button("在 Finder 中查看此帧") {
                NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: frame.path)])
            }
        }
    }

    private func reviewImage(_ title: String, path: String, height: CGFloat) -> some View {
        let scope = imageScope
        return VStack {
            Text(title).font(.caption)
            OpenMontageFrameImage(path: path, height: height, onLoaded: { readable in
                if readable { readableImages[scope, default: []].insert(path) }
                else { readableImages[scope]?.remove(path) }
            }).id("\(scope.jobID)/\(scope.capture ?? "")/\(path)")
        }.frame(maxWidth: .infinity)
    }
}

struct OpenMontageFrameImage: View {
    let path: String
    var height: CGFloat = 320
    var maxPixelSize = 1280
    var onLoaded: ((Bool) -> Void)? = nil
    @State private var image: CGImage?
    @State private var loaded = false

    var body: some View {
        Group {
            if let image {
                Image(decorative: image, scale: 1).resizable().scaledToFit()
            } else if loaded {
                Text("图片无法读取，请刷新任务").foregroundStyle(.red)
            } else {
                ProgressView()
            }
        }
        .frame(height: height)
        .task(id: path) {
            let localPath = path
            image = nil
            loaded = false
            onLoaded?(false)
            let thumbnail = await Task.detached(priority: .utility) { [maxPixelSize] () -> CGImage? in
                guard let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: localPath) as CFURL, nil) else { return nil }
                return CGImageSourceCreateThumbnailAtIndex(source, 0, [
                    kCGImageSourceCreateThumbnailFromImageAlways: true,
                    kCGImageSourceCreateThumbnailWithTransform: true,
                    kCGImageSourceThumbnailMaxPixelSize: maxPixelSize,
                    kCGImageSourceShouldCacheImmediately: true
                ] as CFDictionary)
            }.value
            guard !Task.isCancelled else { return }
            image = thumbnail
            loaded = true
            onLoaded?(thumbnail != nil)
        }
    }
}
