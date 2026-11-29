import Foundation

/// Derived navigation only. Receipts and existing AppModel action gates remain
/// authoritative; opening a step never grants editing or playback approval.
enum OpenMontageProductionAction: Hashable {
    case createCaptureContinuation, openCaptureContinuation
    case inspectColorRecovery, inspectHDRInputs, normalizeColor, resumePartialColor, openColorCopy, prepareColorBalance, applyColorBalance, reviseBalanceExposure, reviewColorBalance, execute, recoverNative, capturePicture, reviewPicture, chooseMusic, importMusic, reconcileMusic
    case renderFinal, recoverFinalPublication, reconcileDeliverySettings, reconcileDeliveryStart, reconcileCompletedDelivery, playFinal, reinspectFinal, refresh, inspectRecord, openStyleVersion, chooseStyle, applyStyle
    case prepareCreativeFinishing, applyCreativeFinishing, reviewCreativeFinishing, openCreativeDelivery
    case prepareHDRCandidates, applyHDRCandidates, renderHDRPQReview, reconcileHDRPQReview, reviseHDRPQPeak, analyzeDolbyVision
    case exportHDRMaster, exportCompact, playHDRMaster

    var title: String {
        switch self {
        case .createCaptureContinuation: return "创建独立续接任务"
        case .openCaptureContinuation: return "打开独立续接任务"
        case .inspectColorRecovery: return "查看失败与恢复"
        case .inspectHDRInputs: return "检查 HDR 输入色彩"
        case .prepareHDRCandidates: return "准备 HDR 技术转换"
        case .applyHDRCandidates: return "核验 Resolve 的 HDR 技术转换"
        case .renderHDRPQReview: return "渲染并测量 HDR 画面"
        case .reviseHDRPQPeak: return "修正 HDR 高光并复验"
        case .reconcileHDRPQReview: return "核对已有 HDR 渲染"
        case .analyzeDolbyVision: return "分析 Dolby Vision 元数据"
        case .exportHDRMaster: return "导出带配乐的 HDR 母版"
        case .exportCompact: return "导出 H.265 成片"
        case .playHDRMaster: return "播放 HDR 母版"
        case .normalizeColor: return "下一步：自然 SDR 调色"
        case .resumePartialColor: return "继续最后一个镜头的调色"
        case .openColorCopy: return "继续调色副本"
        case .prepareColorBalance: return "准备镜头曝光与白平衡匹配"
        case .applyColorBalance: return "应用镜头曝光与白平衡匹配"
        case .reviseBalanceExposure: return "修订曝光匹配"
        case .reviewColorBalance: return "检查曝光匹配前后画面"
        case .prepareCreativeFinishing: return "准备片型风格"
        case .applyCreativeFinishing: return "应用片型风格"
        case .reviewCreativeFinishing: return "检查片型风格前后画面"
        case .openCreativeDelivery: return "继续已调色副本"
        case .execute: return "下一步：生成画面时间线"
        case .recoverNative: return "下一步：确认恢复原生时间线"
        case .capturePicture: return "下一步：提取画面检查帧"
        case .reviewPicture: return "下一步：查看并确认画面"
        case .chooseMusic: return "下一步：选择配乐"
        case .reconcileMusic: return "下一步：核对现有配乐"
        case .importMusic: return "下一步：确认导入已准备配乐"
        case .renderFinal: return "下一步：导出带配乐成片"
        case .reconcileCompletedDelivery: return "下一步：恢复已有成片"
        case .reconcileDeliveryStart: return "下一步：封存启动前失败"
        case .reconcileDeliverySettings: return "下一步：恢复导出设置"
        case .recoverFinalPublication: return "下一步：恢复交付记录"
        case .playFinal: return "播放与确认成片"
        case .reinspectFinal: return "重新检查已有成片"
        case .refresh: return "刷新任务结果"
        case .inspectRecord: return "查看相关回执"
        case .openStyleVersion: return "继续新风格副本"
        case .chooseStyle: return "下一步：选择参考风格"
        case .applyStyle: return "下一步：创建参考风格副本"
        }
    }

    func workbenchButtonTitle(for job: OpenMontageJob, readback: OpenMontageJobsReadback,
                             nativePending: Bool?, allowsUploads: Bool) -> String {
        let label = workbenchActionLabel(for: job)
        if self == .execute && nativePending == false { return "自动续做 · " + label }
        switch OpenMontageContinuationStep.next(job: job, readback: readback, nativePending: nativePending,
                                                approvedCapture: nil, alwaysAllowFlash: allowsUploads) {
        case .chooseMusic: return "自动配乐并继续制作"
        case .run, .requestFlash, .checkWithFlash, .restoreFlash, .adoptFlash: return "自动续做 · " + label
        case .present, .stop: return label
        }
    }

    private func workbenchActionLabel(for job: OpenMontageJob) -> String {
        switch self {
        case .execute: return "生成 Resolve 时间线"
        case .recoverNative: return "恢复 Resolve 时间线"
        case .capturePicture: return "提取检查画面"
        case .reviewPicture: return "检查画面"
        case .normalizeColor: return "还原素材颜色"
        case .resumePartialColor: return "恢复调色"
        case .prepareColorBalance: return "准备亮度和白平衡匹配"
        case .applyColorBalance:
            return job.canResumeBalanceSave ? "继续保存调色" : "统一镜头亮度和白平衡"
        case .reviseBalanceExposure: return "匹配亮度"
        case .reviewColorBalance: return "检查亮度匹配效果"
        case .prepareCreativeFinishing: return "准备调色风格"
        case .applyCreativeFinishing: return "应用调色风格"
        case .reviewCreativeFinishing: return "检查调色效果"
        case .chooseMusic: return "选择配乐"
        case .importMusic: return "把配乐加到时间线"
        case .reconcileMusic: return "核对已有配乐"
        case .renderFinal:
            return job.musicApplyStatus == nil ? "导出无声成片" : "导出带配乐成片"
        case .reconcileCompletedDelivery: return "接回已渲染成片"
        case .reconcileDeliveryStart: return "处理上次导出失败"
        case .reconcileDeliverySettings: return "恢复导出设置"
        case .recoverFinalPublication: return "恢复交付记录"
        case .exportHDRMaster: return "导出杜比视界母版"
        case .exportCompact: return job.requestsDolbyVision ? "导出 H.265 PQ 便携版" : "导出 H.265 便携版"
        case .chooseStyle: return "选择参考风格"
        case .applyStyle: return "创建参考风格版"
        default: return title
        }
    }
}

enum OpenMontageContinuationStep: Equatable {
    case run(OpenMontageProductionAction)
    case requestFlash, checkWithFlash, restoreFlash, adoptFlash, chooseMusic
    case present(OpenMontageProductionAction)
    case stop

    static func next(job: OpenMontageJob, readback: OpenMontageJobsReadback,
                     nativePending: Bool?, approvedCapture: String?, alwaysAllowFlash: Bool = false) -> Self {
        let action = OpenMontageProductionFlow(job: job, readback: readback).action
        guard readback == .ready else { return .present(.refresh) }
        if action == .exportCompact { return .run(action) }
        if action == .resumePartialColor {
            let expectedPending = !job.canResumeAfterColorAuthorityRetired
            return nativePending == expectedPending ? .run(action) : .present(.inspectColorRecovery)
        }
        if (action == .reviseBalanceExposure && job.canResumeBalanceGain) ||
            (action == .applyColorBalance && job.canResumeBalanceSave) ||
            (action == .applyCreativeFinishing && job.canResumeCreativeApply) {
            return nativePending != nil ? .run(action) : .present(.inspectRecord)
        }
        let recovery: Set<OpenMontageProductionAction> = [
            .reconcileMusic, .reconcileDeliverySettings, .reconcileDeliveryStart, .reconcileCompletedDelivery, .reconcileHDRPQReview
        ]
        if recovery.contains(action) { return .run(action) }
        guard nativePending == false else {
            return action == .inspectColorRecovery || action == .inspectRecord ? .present(action) : .stop
        }
        // The combined path uses only the native operations already supported
        // by the selected official task. Legacy and special versions keep their own controls.
        guard job.isOfficialResolve else { return .present(action) }
        if job.requestsDolbyVision {
            if action == .reviewCreativeFinishing || (action == .prepareCreativeFinishing && job.hdrCreativeStatus == "hdr_creative_flash_required") {
                let receipt = job.hdrCreativeReceiptPath ?? job.hdrManagedReviewReceiptPath
                return alwaysAllowFlash || (receipt != nil && approvedCapture == receipt) ? .run(action) : .requestFlash
            }
            if [.prepareCreativeFinishing, .applyCreativeFinishing].contains(action) { return .run(action) }
        }
        switch action {
        case .prepareColorBalance, .reviewColorBalance, .reviewCreativeFinishing:
            return alwaysAllowFlash || approvedCapture == job.frameCaptureReceipt ? .run(action) : .requestFlash
        case .capturePicture, .inspectHDRInputs, .prepareHDRCandidates, .applyHDRCandidates, .renderHDRPQReview, .reviseHDRPQPeak, .analyzeDolbyVision, .normalizeColor, .openColorCopy, .applyColorBalance, .reviseBalanceExposure,
             .prepareCreativeFinishing, .applyCreativeFinishing, .openCreativeDelivery, .importMusic, .renderFinal, .recoverFinalPublication, .reinspectFinal, .exportHDRMaster:
            return .run(action)
        case .reviewPicture:
            if job.canAdoptPictureAI { return .adoptFlash }
            guard let receipt = job.frameCaptureReceipt else { return .present(.reviewPicture) }
            if let report = job.pictureAI, report.frameCaptureReceipt == receipt {
                guard let remaining = report.remainingImages else { return .present(.reviewPicture) }
                if remaining == 0 { return .restoreFlash }
            }
            if alwaysAllowFlash || receipt == approvedCapture { return .checkWithFlash }
            return .requestFlash
        case .chooseMusic:
            return job.rhythmMusicRequest == nil && job.musicStatus == nil ? .chooseMusic : .present(action)
        default:
            return .present(action)
        }
    }
}

struct OpenMontageProductionFlow: Equatable {
    let action: OpenMontageProductionAction
    let recordPath: String?
    let stage: String
    let explanation: String

    init(job: OpenMontageJob, readback: OpenMontageJobsReadback = .ready) {
        var message = job.nextStepHint
        let managedHDRRecord = job.hdrMasterReceiptPath ?? job.hdrDolbyReceiptPath ?? job.hdrCreativeReceiptPath ?? job.hdrManagedReviewReceiptPath ??
            job.hdrManagedWorkReceiptPath ?? job.hdrManagedReceiptPath
        let hdrRecord = managedHDRRecord ?? job.hdrPQReviewReceiptPath ?? job.hdrNativeReceiptPath ??
            job.hdrTechnicalReceiptPath ?? job.sourceColorReceiptPath
        recordPath = job.finalReceiptPath ?? job.recoveryAdvice?.recordPath ??
            (job.requestsDolbyVision ? hdrRecord : nil) ?? job.creativeFinishingReceiptPath ?? job.colorBalanceReviewReceiptPath ??
            job.colorBalanceExecutionReceiptPath ?? job.colorBalanceReceiptPath ??
            job.technicalBaselineReceiptPath ?? job.planPath
        if readback != .ready {
            stage = "刷新任务"; action = .refresh
            message = readback.notice(hasCachedJobs: true) ?? readback.emptyMessage
        } else if job.canMakeCompactDelivery, job.finishingIntent?.exportFormat == "hevc" {
            stage = "交付 H.265"
            action = .exportCompact
            message = "把已核验的成片压缩为 H.265，保持项目帧率和画面时长。"
        } else if job.canResumePartialColor {
            stage = "续接调色"; action = .resumePartialColor
            if job.canResumeFromOriginalGrades {
                message = "复核已有项目和原调色备份，然后在新时间线副本上继续调色。"
            } else if job.canResumeAfterColorAuthorityRetired {
                message = "复核已完成的调色和原时间线，再采集调色后的检查画面。"
            } else {
                message = "核对最后一个镜头的版本和已完成的调色，再继续原任务。"
            }
        } else if job.canResumeCreativeApply {
            stage = "续接创意调色"; action = .applyCreativeFinishing
            message = "核对已应用的创意节点，然后继续剩余镜头。"
        } else if job.canResumeBalanceSave {
            stage = "续接匹配保存"; action = .applyColorBalance
            message = "先核对副本上已经应用的调色，再保存项目。"
        } else if job.isOfficialResolve, job.sourceColorResumePhase == "published", job.sourceColorChildPlanPath != nil {
            stage = "调色"; action = .openColorCopy
            message = "打开已核验的恢复副本，继续检查调色后的画面。"
        } else if job.requiresSourceColorInspection {
            stage = job.sourceColorExecutionStatus == "started" ? "技术调色等待核对" : "技术调色失败待核对"
            action = .inspectColorRecovery
        } else if job.styleReviewStatus == "style_rejected" {
            stage = "需要新方案"; action = .inspectRecord
        } else if let final = job.finalStatus {
            stage = "成片与播放"
            switch final {
            case "completed_delivery_recovery_required": action = job.canReconcileCompletedDelivery ? .reconcileCompletedDelivery : .inspectRecord
            case "completed_delivery_recovery_blocked": action = .inspectRecord
            case "delivery_start_recovery_required": action = job.canReconcileDeliveryStart ? .reconcileDeliveryStart : .inspectRecord
            case "delivery_settings_recovery_required": action = job.canReconcileDeliverySettings ? .reconcileDeliverySettings : .inspectRecord
            case "publication_recovery_pending": action = job.canRenderFinal ? .recoverFinalPublication : .inspectRecord
            case "publication_recovery_blocked": action = .inspectRecord
            case "completed": action = job.finalOutput != nil ? .playFinal : .inspectRecord
            case "rendered_pending_review":
                action = job.canConfirmFinal ? .playFinal : (job.canReinspectFinal ? .reinspectFinal : .inspectRecord)
            case "started", "reinspecting": action = .refresh
            default: action = job.canReinspectFinal ? .reinspectFinal : .inspectRecord
            }
        } else if let continuation = job.captureContinuationState {
            stage = "续接画面检查"
            action = continuation == "required" ? .createCaptureContinuation :
                (continuation == "published" ? .openCaptureContinuation : .inspectRecord)
            message = continuation == "incomplete" ? "续接记录尚未发布完成，原记录已保留，请查看回执。" :
                "原采帧结果未知，旧任务保留记录。独立续接任务会重新核验调色和时间范围，再开始新的画面检查。"
        } else if job.canRecoverNative {
            stage = "恢复原生项目"; action = .recoverNative
            message = "已准备保存的完整原生状态与素材映射。另行确认后只导入一次，再检查新工作副本；不会重新硬切或继承旧批准。"
        } else if job.canExecute {
            stage = "生成画面"; action = .execute
        } else if !job.canInspectPicture {
            stage = "核对执行结果"
            action = job.status == "execution_started" ? .refresh : .inspectRecord
        } else if job.canReconcileMusic {
            stage = "核对现有配乐"; action = .reconcileMusic
            message = "配乐已追加，正在等待独立核对。核对并保存恢复记录后继续导出，不再次导入。"
        } else if let musicApply = job.musicApplyStatus,
                  musicApply != "soundtrack_applied_pending_listening_render" {
            stage = "核对配乐结果"; action = .inspectRecord
            // A music attempt must point to its own receipt, never an unrelated
            // earlier export or plan. See recordPath(for:) below.
        } else if job.canPrepareColorBalance {
            stage = "匹配镜头"; action = .prepareColorBalance
            message = "用技术基线的检查帧准备曝光和白平衡匹配。"
        } else if job.isOfficialResolve, job.awaitsCreativeGrade,
                  job.colorBalanceExecutionStatus == "balance_picture_checked_pending_style" {
            stage = "片型风格"
            switch job.creativeFinishingStatus {
            case nil:
                action = .prepareCreativeFinishing
                message = "根据任务的片型、风格卡和匹配图检准备创意调色。"
            case "creative_prepared", "creative_applied_ready_to_resume":
                action = .applyCreativeFinishing
                message = "在已匹配的 Resolve 副本应用独立创意节点。"
            case "creative_applied_pending_picture_review":
                action = .reviewCreativeFinishing
                message = "比较匹配基线和创意调色后的各镜采样画面。"
            case "creative_picture_checked":
                action = .openCreativeDelivery
                message = "沿用已通过画面检查的调色副本，继续配乐和导出。"
            case "creative_picture_needs_review":
                action = .inspectRecord
                message = "风格图检还有待核对的画面。"
            default:
                action = .inspectRecord
                message = "创意调色仍有待核对的记录。"
            }
        } else if let balance = job.colorBalanceStatus, job.awaitsCreativeGrade {
            stage = "镜头匹配"
            if balance == "balance_prepared_pending_native_application",
               job.colorBalanceExecutionStatus == nil || job.colorBalanceExecutionStatus == "balance_duplicate_ready_to_resume",
               job.isOfficialResolve, job.colorBalanceReceiptPath != nil {
                action = .applyColorBalance
                message = "在独立 Resolve 副本上应用已准备的曝光和白平衡匹配。"
            } else if job.canResumeBalanceGain {
                action = .reviseBalanceExposure
                message = "先核对 Resolve 中已经写入的曝光增益，再继续后续画面检查。"
            } else if job.isOfficialResolve, job.colorBalanceExecutionStatus == "balance_response_below_threshold",
                      job.colorBalanceRevisionAttempted != true {
                action = .reviseBalanceExposure
                message = "沿用同一副本，为响应不足的镜头试一次受限增益并重新采帧。"
            } else if job.isOfficialResolve, job.colorBalanceExecutionStatus == "balance_response_ready_for_picture_review",
                      job.colorBalanceRevisionAttempted == true, job.frameCaptureReceipt != nil {
                action = .reviewColorBalance
                message = "检查修改镜头的调色前后画面及保留镜头的像素。"
            } else {
                action = .inspectRecord
                switch job.colorBalanceExecutionStatus {
                case "balance_response_below_threshold": message = "实拍帧中曝光变化不足，需修订匹配。"
                case "balance_picture_checked_pending_style": message = "匹配图检已通过，等待应用片型风格。"
                case "balance_picture_needs_review": message = "匹配图检存在待核对的画面。"
                case "balance_applied_pending_picture_review", "balance_response_ready_for_picture_review":
                    message = "匹配已写入独立副本，等待画面复核。"
                default: message = "匹配仍有待核对的记录。"
                }
            }
        } else if job.isOfficialResolve, job.requestsDolbyVision, job.canRenderPreview {
            if job.hdrPQReviewStatus == "hdr_pq_reconciliation_available" {
                stage = "恢复 HDR 渲染"
                action = .reconcileHDRPQReview
                message = "从原生队列读取这次 HDR 渲染的实际结果。"
            } else if let creative = job.hdrCreativeStatus {
                switch creative {
                case "hdr_creative_flash_required":
                    stage = "识别 HDR 片型与风格"
                    action = .prepareCreativeFinishing
                    message = "让所选模型逐镜查看技术还原后的取样，按实拍内容形成风格。"
                case "hdr_creative_ready_to_prepare":
                    stage = "准备 HDR 片型风格"
                    action = .prepareCreativeFinishing
                    message = "保留已核验的技术调色，再准备适合 HDR 的片型风格。"
                case "hdr_creative_prepared", "hdr_creative_resume_available":
                    stage = "应用 HDR 片型风格"
                    action = .applyCreativeFinishing
                    message = job.hdrCreativeFilmType.map { "模型识别为「\($0)」。在已还原的画面上应用这条片的风格。" }
                        ?? "在新版本应用创意节点，或继续核验已有原生渲染。"
                case "hdr_creative_existing_grade_ready":
                    stage = "渲染已核验的 HDR 创意版"
                    action = .applyCreativeFinishing
                    message = "沿用经原生 DRX 核验的调色结果，继续渲染和亮度检查。"
                case "hdr_creative_picture_review_required":
                    stage = "检查 HDR 调色前后画面"
                    action = .reviewCreativeFinishing
                    message = "让所选模型比对同一画面的技术还原和创意调色版本。"
                case "hdr_creative_queue_recoverable":
                    stage = "恢复 HDR 创意版渲染"
                    action = .reconcileHDRPQReview
                    message = "核对并继续已有的创意版渲染作业。"
                case "hdr_creative_picture_needs_review":
                    stage = "HDR 图检待核对"
                    action = .inspectRecord
                    message = "图检对部分镜头的调色结果有疑问。"
                case "hdr_creative_pq_reviewed":
                    switch job.hdrCreativePeakExceeded == false ? job.hdrDolbyStatus : nil {
                    case "hdr_dolby_ready", "hdr_dolby_pair_ready":
                        stage = "Dolby Vision 元数据"
                        action = .analyzeDolbyVision
                        message = "在通过图检的创意副本上分析并核验 Dolby Vision 元数据。"
                    case "hdr_dolby_metadata_paired_for_pq_reference":
                        if job.hdrMasterOutputPath != nil,
                           ["hdr_master_pending_playback", "hdr_master_playback_confirmed"].contains(job.hdrMasterStatus ?? "") {
                            stage = job.hdrMasterStatus == "hdr_master_playback_confirmed" ? "HDR 母版已确认" : "HDR 母版待播放确认"
                            action = .playHDRMaster
                            message = "交付包括带配乐的 PQ 母版和单独的 Dolby Vision XML。"
                        } else if job.musicStatus == "soundtrack_ready_for_listening" {
                            stage = "导出 HDR 母版"
                            action = .exportHDRMaster
                            message = "接入准备好的配乐，并保留已核验的画面和元数据。"
                        } else {
                            stage = "为 HDR 母版配乐"
                            action = .chooseMusic
                            message = "使用音乐库准备配乐，或选择本地音频。"
                        }
                    case "hdr_dolby_requires_inspection", "hdr_dolby_metadata_color_requires_review":
                        stage = "Dolby Vision 待核对"
                        action = .inspectRecord
                        message = "查看本次原生分析和色彩配置记录。"
                    default:
                        stage = job.hdrCreativePeakExceeded == true ? "HDR 创意高光待修正" : "HDR 创意亮度已核验"
                        action = .inspectRecord
                        message = job.hdrCreativePeakExceeded == true
                            ? "创意版本存在亮度超限，请核对测量结果。"
                            : "创意版本已完成全帧亮度检查。"
                    }
                default:
                    stage = "HDR 创意版本待核对"
                    action = .inspectRecord
                    message = "先核对当前副本和原生记录。"
                }
            } else if job.hdrManagedCanPrepare == true {
                stage = "HDR 技术还原"
                action = .prepareHDRCandidates
                message = "确认每镜的输入类型和数据范围，准备在独立项目中做技术还原。"
            } else if job.hdrManagedReceiptPath != nil {
                if job.hdrManagedWorkCanApply == true {
                    stage = job.hdrManagedWorkStatus == "managed_hdr_continue_import" ? "续接 HDR 技术还原" : "应用 HDR 技术还原"
                    action = .applyHDRCandidates
                    message = job.hdrManagedWorkStatus == "managed_hdr_continue_import"
                        ? "打开已导入并通过精确时钟核验的副本，继续应用逐镜方案。"
                        : "在独立 Resolve 项目应用逐镜方案并回读源区间、输入色彩和节点。"
                } else if job.hdrManagedWorkStatus == "managed_hdr_applied_pending_pq_review" {
                    if job.hdrManagedPeakCanRevise == true {
                        stage = "HDR 高光待修正"
                        action = .reviseHDRPQPeak
                        message = "在新时间线版本修正超限镜头，并重新核验全片亮度和其他镜头。"
                    } else {
                        switch job.hdrManagedReviewStatus {
                        case "managed_hdr_review_queue_recoverable":
                            stage = "恢复 HDR 渲染队列"
                            action = .reconcileHDRPQReview
                            message = "核对并续接 Resolve 中已存在的渲染作业。"
                        case "managed_hdr_review_ready", "managed_hdr_review_scan_ready", "managed_hdr_review_resume_available":
                            stage = "HDR 全片亮度核验"
                            action = .renderHDRPQReview
                            message = "核验独立时间线的 PQ 渲染和全帧高光。已有原生作业会从记录续接。"
                        case "managed_hdr_review_requires_inspection", "managed_hdr_revision_requires_inspection":
                            stage = "HDR 渲染待核对"
                            action = .inspectRecord
                            message = "已有渲染记录，请先核对当前作业。"
                        case "managed_hdr_pq_review_measured":
                            stage = job.hdrManagedReviewPeakExceeded == true ? "HDR 高光待修正" : "HDR 高光核验完成"
                            action = .inspectRecord
                            message = job.hdrManagedReviewPeakExceeded == true
                                ? "全帧测量发现超过 1000 尼特的高光。"
                                : "全帧高光符合亮度上限，可查看逐镜测量记录。"
                        default:
                            stage = "HDR 等待 PQ 核验"
                            action = .inspectRecord
                            message = "技术调色已应用并读回，等待 PQ 渲染状态。"
                        }
                    }
                } else if job.hdrManagedWorkStatus == "managed_hdr_write_requires_inspection" {
                    stage = "HDR 写入待核对"
                    action = .inspectRecord
                    message = "已有写入记录，请核对现有 Resolve 副本后继续。"
                } else if job.hdrManagedStatus == "managed_hdr_waiting_source_mapping" {
                    action = .inspectRecord
                    stage = "HDR 源转换待校准"
                    let cuts = (job.hdrManagedUnverifiedCuts ?? []).map(String.init).joined(separator: "、")
                    message = cuts.isEmpty ? "仍有镜头需要验证源色彩转换。" : "镜头 \(cuts) 的输入转换需要通过实机标定。"
                } else {
                    action = .inspectRecord
                    stage = "HDR 技术方案已准备"
                    message = "逐镜方案已保存，等待独立项目中的原生像素核验。"
                }
            } else if ["hdr_pq_ready_to_render", "hdr_pq_ready_job_adopted"].contains(job.hdrPQReviewStatus ?? "") {
                stage = "HDR 实际亮度核验"
                action = .renderHDRPQReview
                message = "渲染现有 HDR 技术副本并测量代表帧亮度。"
            } else if job.hdrPQReviewStatus == "hdr_pq_review_measured" {
                stage = job.hdrPQMasteringPeakExceeded == true ? "HDR 高光待修正" : "HDR 检查结果"
                action = .inspectRecord
                message = job.hdrPQMasteringPeakExceeded == true
                    ? "实测样本超过 1000 尼特母版目标。请先修正技术转换并核验参考白。"
                    : "实际 PQ 样本已测量，仍需验证参考白，再进入风格化。"
            } else if job.sourceColorReceiptPath == nil {
                stage = "Dolby Vision 素材预检"
                action = .inspectHDRInputs
                message = "先核对每个镜头的输入色域、传递函数和项目的 PQ 设置。"
            } else if job.hdrTechnicalCanPrepare == true {
                stage = "HDR 技术还原"
                action = .prepareHDRCandidates
                message = "根据逐镜素材证据准备 Rec.2020 PQ 转换，供 Resolve 核验。"
            } else if job.hdrNativeCanApply == true, job.hdrTechnicalReceiptPath != nil {
                stage = "HDR 原生转换"
                action = .applyHDRCandidates
                message = "在独立 Resolve 副本上应用技术转换并逐镜回读。"
            } else if job.hdrNativeStatus == "hdr_cst_native_roundtrip_pending_pq_render" {
                stage = "HDR 等待 PQ 核验"
                action = .inspectRecord
                message = "技术转换已通过节点回读，下一步核验实际 PQ 输出的参考白与高光。"
            } else if job.hdrNativeStatus == "failed_requires_inspection" {
                stage = "HDR 核验待检查"
                action = .inspectRecord
                message = "已保留原生记录，请核对现有副本。"
            } else if job.hdrTechnicalReceiptPath != nil {
                stage = "HDR 转换待核验"
                action = .inspectRecord
                message = "转换已准备。核验 Resolve 内的亮度和色彩响应后，再进入风格化调色。"
            } else {
                stage = "Dolby Vision 等待 HDR 调色"
                action = .inspectRecord
                message = "完成 HDR 技术还原后，才能检查画面、应用片型风格并导出。"
            }
        } else if !job.canRenderPreview {
            stage = "检查画面"
            action = job.canConfirmPictureReview ? .reviewPicture : .capturePicture
        } else if job.awaitsCreativeGrade {
            stage = "技术还原已核验"; action = .inspectRecord
            message = "已保留技术还原副本和画面回执。当前风格卡仍待应用和复核。"
        } else if job.requestsDolbyVision {
            stage = "Dolby Vision 素材预检"
            action = .inspectRecord
            message = "请使用官方 Resolve 连接核对 HDR 工作色彩空间。"
        } else if job.isOfficialResolve, !job.supportsOfficialColorDelivery,
                  job.sourceColorExecutionStatus == "source_color_applied_pending_picture_review",
                  job.sourceColorChildPlanPath != nil {
            stage = "调色"; action = .openColorCopy
            message = "继续已发布的调色副本，检查调色后的画面。"
        } else if job.isOfficialResolve, !job.supportsOfficialColorDelivery, job.sourceColorExecutionStatus == nil,
                  job.sourceColorPreparationStatus == nil ||
                  job.sourceColorPreparationStatus == "source_color_prepared_pending_execution" {
            stage = "调色"; action = .normalizeColor
            message = "根据原素材和项目管线核对自然 SDR 调色条件，完成后检查独立副本的画面。"
        } else if job.styleExecutionStatus == "started" || job.styleStatus == "preparing" {
            stage = "参考风格"; action = .refresh
            message = "刷新查看当前参考风格操作的结果，不重复准备或执行。"
        } else if job.styleExecutionStatus == "styled_variant_pending_review", job.isStyleVariant != true {
            stage = "检查新风格"
            action = job.styledJobID != nil ? .openStyleVersion : .inspectRecord
            message = "原任务保留。切换到新风格副本，单独检查其画面；原任务的批准不会自动传给副本。"
        } else if job.canExecuteStyle {
            stage = "参考风格"; action = .applyStyle
            message = "已准备参考风格方案。确认后创建独立副本，再检查新画面；不会覆盖原时间线。"
        } else if job.musicApplyStatus == "soundtrack_applied_pending_listening_render" {
            stage = "导出成片"; action = job.canRenderFinal ? .renderFinal : .inspectRecord
        } else if job.canApplyMusic {
            stage = "配乐接入"; action = .importMusic
        } else if job.canPrepareStyle, job.styleStatus == nil, job.styleExecutionStatus == nil {
            stage = "参考风格"; action = .chooseStyle
            message = "选择参考配色与画幅方案，也可以跳过颜色匹配直接选择配乐。默认保持统一 16:9。"
        } else if job.canPrepareMusic {
            stage = "配乐与风格"; action = .chooseMusic
        } else {
            stage = "核对任务"; action = .inspectRecord
        }
        explanation = message
    }

    /// Opening a connection sheet is navigation only, bound again at click time.
    static func canOpenColorRecovery(displayed: OpenMontageJob, selected: OpenMontageJob?,
                                     readback: OpenMontageJobsReadback, isBusy: Bool) -> Bool {
        guard !isBusy, readback == .ready, let selected,
              selected.id == displayed.id, selected.planPath == displayed.planPath,
              selected.planSHA256 == displayed.planSHA256 else { return false }
        return OpenMontageProductionFlow(job: selected, readback: readback).action == .inspectColorRecovery
    }

    func recordPath(for job: OpenMontageJob) -> String? {
        if job.requiresSourceColorInspection { return job.sourceColorExecutionPath ?? job.planPath }
        if job.nativeRecoveryStatus != nil && !job.canInspectPicture {
            return job.nativeRecoveryReceiptPath ?? job.executionRecordPath ?? recordPath
        }
        if job.finalStatus != nil { return job.finalReceiptPath ?? recordPath }
        if let status = job.musicApplyStatus, status != "soundtrack_applied_pending_listening_render" {
            return job.musicApplyReceiptPath ?? recordPath
        }
        if job.styleReviewStatus == "style_rejected" || job.styleExecutionStatus == "styled_variant_pending_review" {
            return job.styleExecutionReceiptPath ?? recordPath
        }
        return recordPath
    }
}
