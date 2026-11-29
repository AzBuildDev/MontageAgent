import SwiftUI

struct OpenMontageAIObservation: Codable, Equatable, Identifiable {
    var id: String { frameID }
    let frameID: String
    let observation: String
    let issues: [String]
    let orientationCorrect: Bool?
    let mirrorChecked: Bool?
    let framingAcceptable: Bool?
    let colorAcceptable: Bool?

    func isClean(requiresColorReview: Bool) -> Bool {
        issues.isEmpty && orientationCorrect == true && mirrorChecked == true &&
            framingAcceptable == true && (!requiresColorReview || colorAcceptable == true)
    }
    enum CodingKeys: String, CodingKey {
        case frameID = "frame_id", observation, issues
        case orientationCorrect = "orientation_correct", mirrorChecked = "mirror_checked"
        case framingAcceptable = "framing_acceptable", colorAcceptable = "color_acceptable"
    }
}

struct OpenMontagePictureAI: Codable, Equatable {
    let status: String
    let receiptPath: String
    let frameCaptureReceipt: String
    let modelID: String
    let completedBatches: Int
    let batchCount: Int
    let observations: [OpenMontageAIObservation]
    let error: String?
    let remainingImages: Int?

    var summary: String {
        switch status {
        case "ready_to_adopt": return "AI 已检查全部采样图，未报告异常；尚未采纳。"
        case "needs_manual_review": return "AI 发现异常或不确定项，请查看观察并人工处理。"
        case "stale": return "采样或对照图已变化，旧 AI 结果不可采纳。"
        case "checking": return "上次检查回执尚未结束（\(completedBatches)/\(batchCount) 批）；不要把它当成检查通过。"
        case "failed_requires_inspection": return "AI 检查未完成：\(error ?? "请查看回执")"
        default: return "AI 检查状态未识别，请查看回执。"
        }
    }
    enum CodingKeys: String, CodingKey {
        case status, receiptPath = "receipt_path", frameCaptureReceipt = "frame_capture_receipt"
        case modelID = "model_id", completedBatches = "completed_batches", batchCount = "batch_count"
        case observations, error
        case remainingImages = "remaining_images"
    }
}

struct OpenMontagePictureAIResult: Codable {
    let status: String
    let receiptPath: String
    let frameCount: Int?
    let finalFilm: Bool
    enum CodingKeys: String, CodingKey {
        case status, receiptPath = "receipt_path", frameCount = "frame_count", finalFilm = "final_film"
    }
}

extension OpenMontageJob {
    var canInspectPictureAI: Bool { canConfirmPictureReview }
    var canResumeBalanceGain: Bool {
        isOfficialResolve && colorBalanceExecutionStatus == "balance_gain_ready_to_resume" && colorBalanceRevisionAttempted == true
    }
    var canResumeBalanceSave: Bool {
        isOfficialResolve && colorBalanceExecutionStatus == "balance_save_ready_to_resume" && colorBalanceReceiptPath != nil
    }
    var canResumeCreativeApply: Bool {
        isOfficialResolve && creativeFinishingStatus == "creative_apply_ready_to_resume" && creativeFinishingReceiptPath != nil
    }
    var canPrepareColorBalance: Bool {
        guard isOfficialResolve, awaitsCreativeGrade, !requestsDolbyVision, colorBalanceStatus == nil,
              let review = pictureAI, review.frameCaptureReceipt == frameCaptureReceipt,
              ["ready_to_adopt", "needs_manual_review"].contains(review.status), review.modelID == pictureModelID,
              review.batchCount > 0, review.completedBatches == review.batchCount,
              review.observations.count == pictureFrames?.count, review.observations.count == shotCount * 3 else { return false }
        return review.observations.allSatisfy { $0.orientationCorrect == true && $0.mirrorChecked == true && $0.framingAcceptable == true }
    }
    var pictureAIUploadDescription: String {
        if creativeFinishingStatus == "creative_applied_pending_picture_review" {
            return "将创意调色前后的同帧对照发往 \(pictureService)。已完成的批次会直接沿用。"
        }
        if colorBalanceExecutionStatus == "balance_response_ready_for_picture_review", colorBalanceRevisionAttempted == true {
            return "将曝光修订镜头的前后对照静帧发往 \(pictureService)。"
        }
        if canPrepareColorBalance {
            return "将每个镜头的中间采样帧发往 \(pictureService)，用于生成曝光和白平衡匹配方案。"
        }
        if let report = pictureAI, report.frameCaptureReceipt == frameCaptureReceipt, let count = report.remainingImages {
            return "将剩余 \(count) 张检查图片发往 \(pictureService)。已保存结果的批次会直接沿用。"
        }
        return "将当前 \(pictureFrames?.count ?? 0) 张采样静帧及该任务已有的参考对照图发往 \(pictureService)。"
    }
    func pictureAIRequestTimeout(forPictureReview: Bool = false) -> TimeInterval {
        // An image can occupy its own batch. Allow time beyond each Python transport timeout for validation and publication.
        let secondsPerFrame: TimeInterval = forPictureReview && pictureProvider != nil ? 250 : 130
        return Double(pictureFrames?.count ?? 0) * secondsPerFrame + 60
    }
    var canAdoptPictureAI: Bool {
        guard canConfirmPictureReview, let review = pictureAI,
              !(pictureCheckStatus == "verified_existing" && pictureCheckMethod == "explicitly_adopted_ai_observations"
                && pictureCheckAIReportPath == review.receiptPath),
              review.status == "ready_to_adopt", review.modelID == pictureModelID,
              review.frameCaptureReceipt == frameCaptureReceipt, review.batchCount > 0,
              review.completedBatches == review.batchCount,
              review.observations.count == pictureFrames?.count else { return false }
        return review.observations.enumerated().allSatisfy { index, row in
            row.frameID == String(format: "f%05d", index + 1) &&
                !row.observation.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty &&
                row.isClean(requiresColorReview: requiresColorReview)
        }
    }
}

struct OpenMontageAIReviewPane: View {
    let job: OpenMontageJob
    @ObservedObject var model: AppModel
    @State private var pendingJob: OpenMontageJob?
    @State private var adoption = false

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Button(job.pictureAI?.remainingImages == nil ? "AI 检查画面" : "继续 AI 检查") {
                    adoption = false
                    let localOnly = job.pictureAI?.remainingImages == 0
                    if localOnly || model.allowsPictureUploads(for: job) {
                        Task { _ = await model.inspectOpenMontagePictureAI(job, cloudImagesApproved: !localOnly) }
                    } else {
                        pendingJob = job
                    }
                }
                    .disabled(model.isBusy || !job.canInspectPictureAI)
                    .accessibilityIdentifier("openmontage-ai-picture-inspect")
                if job.canAdoptPictureAI {
                    Button("采纳本次 AI 检查") { pendingJob = job; adoption = true }
                        .disabled(model.isBusy)
                        .accessibilityIdentifier("openmontage-ai-picture-adopt")
                }
                if model.isBusy { ProgressView().controlSize(.small) }
            }
            Text("AI 读取当前采样和已有参考对照；仍可使用下方人工检查。只检查采样画面，不确认音频或最终成片。")
                .font(.caption).foregroundStyle(.secondary)
            if model.isBusy {
                Text("正在处理当前请求；旧报告不代表本次结果，请勿重复检查。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let notice = model.openMontagePictureAINotice, notice.jobID == job.id,
               notice.planSHA256 == job.planSHA256 {
                Text(notice.text).font(.caption).foregroundStyle(.red).textSelection(.enabled)
            }
            if let report = job.pictureAI, !model.isBusy {
                Text(job.pictureCheckMethod == "explicitly_adopted_ai_observations" &&
                     job.pictureCheckAIReportPath == report.receiptPath && job.pictureCheckStatus == "verified_existing"
                     ? "已明确采纳此 AI 采样观察；仍未确认音频或最终成片。" : report.summary)
                    .font(.caption).textSelection(.enabled)
                DisclosureGroup("查看 AI 观察（\(report.observations.count) 张）") {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 8) {
                            ForEach(Array(report.observations.enumerated()), id: \.offset) { index, row in
                                Text("第 \(index + 1) 张：\(row.observation)").textSelection(.enabled)
                                if !row.isClean(requiresColorReview: job.requiresColorReview) {
                                    Text(row.issues.isEmpty ? "存在未确认的画面检查项" : row.issues.joined(separator: "；"))
                                        .foregroundStyle(.orange).textSelection(.enabled)
                                }
                            }
                        }.frame(maxWidth: .infinity, alignment: .leading)
                    }.frame(maxHeight: 150)
                }.font(.caption)
            }
        }
        .confirmationDialog(adoption ? "采纳当前 AI 画面观察？" : "允许本次云端图片检查？",
            isPresented: Binding(get: { pendingJob != nil }, set: { if !$0 { pendingJob = nil } }),
            titleVisibility: .visible) {
                if let pending = pendingJob {
                    Button(adoption ? "采纳并核对当前工作副本" : "发送采样图并检查") {
                        let adopt = adoption
                        Task {
                            if adopt { _ = await model.adoptOpenMontagePictureAI(pending) }
                            else { _ = await model.inspectOpenMontagePictureAI(pending) }
                        }
                    }
                }
                Button("取消", role: .cancel) { pendingJob = nil }
            } message: {
                Text(adoption
                    ? "使用保存的 AI 观察，不冒称你已逐张查看。重新核对 Resolve 副本和当前采样；不修复画面、不批准播放或音频。"
                    : job.pictureAIUploadDescription)
            }
    }
}
