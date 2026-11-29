import XCTest
import Foundation
import SwiftUI
import AppKit
@testable import MontageAgent

/// C3D-Chat：Chat 侧 strict frame review 收据投影与 canonical 审片回读的
/// UI 展示回归。
///
/// 覆盖：
/// - untrusted review 投影行：显示“等待 App canonical 回读”+ shots/frames/
///   短 SHA，绝不写已验证/已理解/完成/complete/canonical 已确认；
/// - run + review 双投影：同时标为待回读并明示“信任冲突待App拒绝或核对”，
///   不冒充任何一方可信；
/// - nil review 投影保持原 run/nil 逻辑（不回退）；
/// - running/failed 仍无成功脚注；
/// - canonical 摘要纯展示模型：固定 gate/audio 文案，仅由
///   ReferenceReviewReadback 构造，不复制完整 shot 卡；
/// - ChatView 离屏挂载：注入 AppModel/ChatModel/Store，渲染非空白，
///   不启动真实进程（runnerProvider 恒返回 nil）。
///
/// 全部纯内存/离屏渲染：不触 Bridge/Claude/Resolve/正式 DB，不读写媒体。
@MainActor
final class ReferenceReviewChatUIIntegrationTests: XCTestCase {

    // MARK: - 夹具

    private let workspace = "/Users/tester/Documents/达芬奇调色"
    private let databasePath = "/Users/tester/Documents/达芬奇调色/semantic_databases/index.db"
    private let referencePath = "/Users/tester/Documents/达芬奇调色/参考片.mp4"

    private var sha1: String { String(repeating: "a", count: 64) }
    private var sha2: String { String(repeating: "b", count: 64) }
    private var sha3: String { String(repeating: "c", count: 64) }
    private var sha4: String { String(repeating: "d", count: 64) }

    /// untrusted strict frame review 收据投影 fixture：全部信任标签与路径/SHA
    /// 均合法（passesValidation == true），2 shots / 5 frames。
    private func makeReviewProjection(
        shotCount: Int = 2,
        frameCount: Int = 5,
        referenceFrameReviewSHA256: String? = nil
    ) -> ReferenceReviewProjection {
        ReferenceReviewProjection(
            mechanicalAnalysisPath: "/w/runs/.reference-analysis/analysis-1/reference_mechanical_analysis.json",
            mechanicalAnalysisSHA256: sha2,
            referenceFrameReviewPath: "/w/runs/.reference-analysis/analysis-1/reference_frame_review.json",
            referenceFrameReviewSHA256: referenceFrameReviewSHA256 ?? sha3,
            qualitySidecarPath: "/w/runs/.reference-analysis/analysis-1/quality_sidecar.json",
            qualitySidecarSHA256: sha4,
            referenceFileSHA256: sha1,
            status: ReferenceReviewProjection.expectedStatus,
            understandingStatus: ReferenceReviewProjection.expectedUnderstandingStatus,
            nextAction: ReferenceReviewProjection.expectedNextAction,
            audioStatus: ReferenceReviewProjection.expectedAudioStatus,
            reviewer: ReferenceReviewProjection.expectedReviewer,
            shotCount: shotCount,
            frameCount: frameCount
        )
    }

    private func makeRunProjection() -> MontageRunProjection {
        MontageRunProjection(runID: "run-Abc12345", nextAction: "await_approval:frame_review", approvalGate: "frame_review")
    }

    /// canonical 审片 readback fixture：与 makeReviewProjection 的路径/SHA/
    /// counts 精确绑定，shots 与 frameCount 自洽（2 shots / 5 frames）。
    private func makeReviewReadback(
        shotCount: Int = 2,
        frameCount: Int = 5,
        gateScope: String = ReferenceReviewReadback.expectedGateScope,
        audioStatus: String = ReferenceReviewProjection.expectedAudioStatus
    ) -> ReferenceReviewReadback {
        var shots: [ReferenceReviewShot] = []
        var frameIndex = 1
        for shot in 1...shotCount {
            let framesInShot = shot == shotCount ? frameCount - (shotCount - 1) : 1
            shots.append(ReferenceReviewShot(
                shotID: "shot-\(shot)",
                inSeconds: Double(shot - 1),
                outSeconds: Double(shot),
                frameIndices: Array(1...framesInShot),
                frameReads: (1...framesInShot).map {
                    ReferenceReviewFrameRead(index: $0, read: true, observation: "观察 \(frameIndex)")
                },
                subject: "主体",
                action: "动作",
                timing: "时机",
                composition: "构图",
                movement: "运镜",
                lighting: "光线",
                qualityControl: "质量",
                editorialUse: "用途"
            ))
            frameIndex += framesInShot
        }
        return ReferenceReviewReadback(
            schemaVersion: ReferenceReviewReadback.expectedSchemaVersion,
            gateScope: gateScope,
            referenceSourcePath: referencePath,
            status: ReferenceReviewProjection.expectedStatus,
            understandingStatus: ReferenceReviewProjection.expectedUnderstandingStatus,
            nextAction: ReferenceReviewProjection.expectedNextAction,
            audioStatus: audioStatus,
            reviewer: ReferenceReviewProjection.expectedReviewer,
            mechanicalAnalysisPath: "/w/runs/.reference-analysis/analysis-1/reference_mechanical_analysis.json",
            mechanicalAnalysisSHA256: sha2,
            referenceFrameReviewPath: "/w/runs/.reference-analysis/analysis-1/reference_frame_review.json",
            referenceFrameReviewSHA256: sha3,
            qualitySidecarPath: "/w/runs/.reference-analysis/analysis-1/quality_sidecar.json",
            qualitySidecarSHA256: sha4,
            referenceFileSHA256: sha1,
            shotCount: shotCount,
            frameCount: frameCount,
            shots: shots
        )
    }

    /// ChatModel：runnerProvider 恒返回 nil，任何路径都不启动 Claude 进程。
    private func makeChatModel() -> ClaudeChatModel {
        ClaudeChatModel(runnerProvider: { nil }, contextProvider: { nil })
    }

    private func makeStore(mode: MontageEntryMode) -> MontageOrchestrationStore {
        let store = MontageOrchestrationStore()
        store.updateWorkspaceRoot(workspace)
        store.updateMaterialSource(.database(path: databasePath, expectedSHA256: nil))
        store.updateMode(mode)
        if mode == .remake || mode == .hybrid { store.updateReferenceVideo(referencePath) }
        store.updateTargetDuration(45)
        return store
    }

    // MARK: - untrusted review 投影行：待回读 + counts/短 SHA，无禁词

    func testReviewProjectionShowsPendingReadbackCountsAndShortSHA() {
        let review = makeReviewProjection()
        let activity = ClaudeToolActivity(
            id: "t1",
            name: "mcp__montage-engine__montage_commit_reference_frame_review",
            detail: "300 字符预览，不代表完成",
            state: .succeeded,
            runProjection: nil,
            referenceReviewProjection: review
        )
        let model = ToolActivityRowModel(activity: activity)

        XCTAssertEqual(model.stateTitle, "成功")
        XCTAssertTrue(model.projectionText.contains(ToolActivityRowModel.reviewProjectionPrefix), "review 投影必须显式标注等待 App canonical 回读")
        XCTAssertTrue(model.projectionText.contains("等待"), "review 投影必须包含等待语义")
        XCTAssertTrue(model.projectionText.contains("shots 2"))
        XCTAssertTrue(model.projectionText.contains("frames 5"))
        XCTAssertTrue(model.projectionText.contains("review_sha \(ToolActivityRowModel.shortSHA(sha3))"), "必须列出 review 收据短 SHA")
        XCTAssertEqual(model.completionFootnote, ToolActivityRowModel.completionFootnote, "succeeded 仍显示成功脚注")

        XCTAssertFalse(model.projectionText.contains("已验证"), "untrusted 投影绝不写已验证")
        XCTAssertFalse(model.projectionText.contains("已理解"), "untrusted 投影绝不写已理解")
        XCTAssertFalse(model.projectionText.contains("完成"), "untrusted 投影绝不写完成")
        XCTAssertFalse(model.projectionText.lowercased().contains("complete"), "untrusted 投影绝不写 complete")
        XCTAssertFalse(model.projectionText.contains("canonical 已确认"), "untrusted 投影绝不写 canonical 已确认")
        XCTAssertFalse(model.projectionText.contains("已回读"), "untrusted 投影绝不冒充 canonical 已回读")
        XCTAssertFalse(model.projectionText.contains("可信"), "untrusted 投影绝不冒充可信")
    }

    func testReviewProjectionShortSHAUsesReviewFrameReviewArtifact() {
        let review = makeReviewProjection(referenceFrameReviewSHA256: String(repeating: "e", count: 64))
        let activity = ClaudeToolActivity(
            id: "t2",
            name: "mcp__montage-engine__montage_commit_reference_frame_review",
            detail: "",
            state: .succeeded,
            runProjection: nil,
            referenceReviewProjection: review
        )
        let model = ToolActivityRowModel(activity: activity)
        XCTAssertTrue(model.projectionText.contains("review_sha \(String(repeating: "e", count: 12))"), "短 SHA 必须取自 review 收据 artifact")
        XCTAssertFalse(model.projectionText.contains("review_sha " + String(repeating: "b", count: 12)), "不得误用机械分析 SHA")
    }

    // MARK: - run + review 双投影：信任冲突，两者都待回读

    func testDualRunAndReviewProjectionShowsConflictAndNeitherTrusted() {
        let review = makeReviewProjection()
        let run = makeRunProjection()
        let activity = ClaudeToolActivity(
            id: "t3",
            name: "mcp__montage-engine__montage_commit_reference_frame_review",
            detail: "300 字符预览",
            state: .succeeded,
            runProjection: run,
            referenceReviewProjection: review
        )
        let model = ToolActivityRowModel(activity: activity)

        XCTAssertTrue(model.projectionText.contains(ToolActivityRowModel.dualProjectionConflictText), "双投影必须明示信任冲突待 App 拒绝或核对")
        XCTAssertTrue(model.projectionText.contains(ToolActivityRowModel.reviewProjectionPrefix), "review 投影必须仍标为待回读")
        XCTAssertTrue(model.projectionText.contains(ToolActivityRowModel.toolProjectionPrefix), "run 投影必须仍标为待回读")
        XCTAssertTrue(model.projectionText.contains("run_id run-Abc12345"), "双投影必须同时显示 run 字段")
        XCTAssertTrue(model.projectionText.contains("next_action await_approval:frame_review"))
        XCTAssertTrue(model.projectionText.contains("gate frame_review"))
        XCTAssertTrue(model.projectionText.contains("shots 2"), "双投影必须同时显示 review counts")
        XCTAssertTrue(model.projectionText.contains("frames 5"))
        XCTAssertTrue(model.projectionText.contains("等待"))

        XCTAssertFalse(model.projectionText.contains("可信"), "双投影不得冒充任何一方可信")
        XCTAssertFalse(model.projectionText.contains("完成"))
        XCTAssertFalse(model.projectionText.lowercased().contains("complete"))
        XCTAssertFalse(model.projectionText.contains("canonical 已确认"))
        XCTAssertFalse(model.projectionText.contains("已回读"), "双投影不得声称任一方已回读")
        XCTAssertFalse(model.projectionText.contains("已验证"))
        XCTAssertFalse(model.projectionText.contains("已理解"))
    }

    // MARK: - nil review：原 run/nil 逻辑不回退

    func testNilReviewProjectionPreservesOriginalRunAndNilBehavior() {
        let run = makeRunProjection()
        let runOnly = ClaudeToolActivity(
            id: "t4",
            name: "mcp__montage-engine__montage_create_idea_run",
            detail: "300 字符预览，不代表完成",
            state: .succeeded,
            runProjection: run,
            referenceReviewProjection: nil
        )
        let runModel = ToolActivityRowModel(activity: runOnly)
        XCTAssertTrue(runModel.projectionText.hasPrefix(ToolActivityRowModel.toolProjectionPrefix), "nil review 时 run 投影文案必须以原前缀开头")
        XCTAssertTrue(runModel.projectionText.contains("run_id run-Abc12345"))
        XCTAssertTrue(runModel.projectionText.contains("next_action await_approval:frame_review"))
        XCTAssertTrue(runModel.projectionText.contains("gate frame_review"))
        XCTAssertEqual(runModel.completionFootnote, ToolActivityRowModel.completionFootnote)
        XCTAssertFalse(runModel.projectionText.contains("complete"))

        let noProjection = ClaudeToolActivity(
            id: "t5",
            name: "mcp__montage-engine__montage_capabilities",
            detail: "",
            state: .succeeded,
            runProjection: nil,
            referenceReviewProjection: nil
        )
        let noModel = ToolActivityRowModel(activity: noProjection)
        XCTAssertEqual(noModel.projectionText, ToolActivityRowModel.noProjectionText, "nil/nil 必须保持原等待文案")
        XCTAssertFalse(noModel.projectionText.lowercased().contains("complete"))
    }

    // MARK: - running/failed 无成功脚注（含 review 投影时同样适用）

    func testRunningAndFailedNeverFootnoteCompletionEvenWithReviewProjection() {
        let running = ClaudeToolActivity(
            id: "r1",
            name: "mcp__montage-engine__montage_commit_reference_frame_review",
            detail: "",
            state: .running,
            runProjection: nil,
            referenceReviewProjection: makeReviewProjection()
        )
        let runningModel = ToolActivityRowModel(activity: running)
        XCTAssertEqual(runningModel.stateTitle, "运行中")
        XCTAssertNil(runningModel.completionFootnote, "running 不得显示成功脚注")
        XCTAssertTrue(runningModel.projectionText.contains(ToolActivityRowModel.reviewProjectionPrefix))

        let failed = ClaudeToolActivity(
            id: "f1",
            name: "mcp__montage-engine__montage_commit_reference_frame_review",
            detail: "错误",
            state: .failed,
            runProjection: nil,
            referenceReviewProjection: makeReviewProjection()
        )
        let failedModel = ToolActivityRowModel(activity: failed)
        XCTAssertEqual(failedModel.stateTitle, "失败")
        XCTAssertNil(failedModel.completionFootnote, "failed 不得显示成功脚注")
        XCTAssertTrue(failedModel.projectionText.contains(ToolActivityRowModel.reviewProjectionPrefix))
    }

    // MARK: - canonical 摘要纯展示模型：固定 gate/audio 文案，仅由 readback 构造

    func testCanonicalSummaryModelFixedGateAndAudioTextOnlyFromReadback() {
        let readback = makeReviewReadback()
        let model = ReferenceReviewChatSummaryModel(readback: readback)

        XCTAssertEqual(model.gateScopeHumanText, "结构/覆盖/SHA 门，不等于人工审核", "gate 文案必须固定")
        XCTAssertEqual(model.audioStatusText, "音频未审核", "audio 文案必须固定")
        XCTAssertEqual(model.shotCount, 2)
        XCTAssertEqual(model.frameCount, 5)
        XCTAssertEqual(model.reviewer, "agent_visual_review")
        XCTAssertEqual(model.reviewSHA256Short, String(sha3.prefix(12)))

        XCTAssertTrue(model.text.contains("canonical 审片已回读"), "只有 readback 存在才允许说已回读")
        XCTAssertTrue(model.text.contains("shots 2"))
        XCTAssertTrue(model.text.contains("frames 5"))
        XCTAssertTrue(model.text.contains("reviewer agent_visual_review"))
        XCTAssertTrue(model.text.contains(model.gateScopeHumanText))
        XCTAssertTrue(model.text.contains(model.audioStatusText))
        XCTAssertTrue(model.text.contains("review_sha \(model.reviewSHA256Short)"))
        XCTAssertFalse(model.text.contains("shot-"), "摘要不得复制完整 shot 卡")
        XCTAssertFalse(model.text.contains("观察"), "摘要不得复制逐帧观察")
    }

    func testCanonicalSummaryModelKeepsFixedWordingRegardlessOfReadbackFields() {
        // AppModel 只会发布 passesValidation 的 readback，但展示模型即使收到
        // 非标准字段也必须保持固定 gate/audio 文案，绝不跟随 untrusted 内容。
        let readback = makeReviewReadback(gateScope: "unexpected_gate", audioStatus: "unexpected_audio")
        let model = ReferenceReviewChatSummaryModel(readback: readback)
        XCTAssertEqual(model.gateScopeHumanText, ReferenceReviewChatSummaryModel.gateScopeHumanText)
        XCTAssertEqual(model.audioStatusText, ReferenceReviewChatSummaryModel.audioNotReviewedText)
        XCTAssertTrue(model.text.contains(ReferenceReviewChatSummaryModel.gateScopeHumanText))
        XCTAssertTrue(model.text.contains(ReferenceReviewChatSummaryModel.audioNotReviewedText))
        XCTAssertFalse(model.text.contains("unexpected_gate"))
        XCTAssertFalse(model.text.contains("unexpected_audio"))
    }

    func testNoReadbackPlaceholderIsHonestAndScopedToRemakeHybrid() {
        XCTAssertEqual(ReferenceReviewChatSummaryModel.noReadbackText, "无 canonical 参考审片回读")
        XCTAssertFalse(ReferenceReviewChatSummaryModel.noReadbackText.contains("已理解"), "无回读占位不得声称已理解")
        XCTAssertFalse(ReferenceReviewChatSummaryModel.noReadbackText.contains("完成"))
        XCTAssertFalse(ReferenceReviewChatSummaryModel.noReadbackText.lowercased().contains("complete"))
    }

    // MARK: - ChatView 离屏挂载：注入 AppModel/ChatModel/Store，不启动真实进程

    func testChatViewMountsOffscreenWithInjectedAppModelChatModelAndStore() throws {
        let appModel = AppModel()
        let chatModel = makeChatModel()
        let runtime = ClaudeAppRuntime()
        let store = makeStore(mode: .remake)

        let hostingView = NSHostingView(
            rootView: ChatView(store: store)
                .environmentObject(appModel)
                .environmentObject(chatModel)
                .environmentObject(runtime)
        )
        let frame = NSRect(x: 0, y: 0, width: 980, height: 650)
        let window = NSWindow(contentRect: frame, styleMask: [.titled], backing: .buffered, defer: false)
        window.appearance = NSAppearance(named: .darkAqua)
        let container = NSView(frame: frame)
        window.contentView = container
        container.addSubview(hostingView)
        hostingView.autoresizingMask = []
        hostingView.frame = frame
        hostingView.needsLayout = true
        hostingView.layoutSubtreeIfNeeded()
        hostingView.needsDisplay = true
        hostingView.displayIfNeeded()
        RunLoop.current.run(until: Date().addingTimeInterval(0.05))
        defer {
            window.orderOut(nil)
            window.contentView = nil
        }

        XCTAssertFalse(hostingView.frame.isEmpty, "hosting view 必须被挂载并具有非零 frame")
        XCTAssertGreaterThan(hostingView.bounds.width, 500)
        XCTAssertGreaterThan(hostingView.bounds.height, 400)
        XCTAssertFalse(hostingView.isHidden)

        func findProductionSplit(in view: NSView) -> NSSplitView? {
            if let split = view as? NSSplitView, split.isVertical, split.arrangedSubviews.count == 2 {
                return split
            }
            return view.subviews.lazy.compactMap { findProductionSplit(in: $0) }.first
        }
        let split = try XCTUnwrap(findProductionSplit(in: hostingView))
        let materialFrame = split.arrangedSubviews[0].frame
        let briefFrame = split.arrangedSubviews[1].frame
        XCTAssertLessThanOrEqual(materialFrame.maxX, briefFrame.minX)
        XCTAssertGreaterThanOrEqual(materialFrame.width, 247)
        XCTAssertGreaterThanOrEqual(briefFrame.width, 564)
        XCTAssertLessThanOrEqual(briefFrame.maxX, split.bounds.maxX + 1)

        guard let rep = hostingView.bitmapImageRepForCachingDisplay(in: hostingView.bounds) else {
            return XCTFail("无法为 hosting view 创建缓存 bitmap")
        }
        hostingView.cacheDisplay(in: hostingView.bounds, to: rep)
        XCTAssertGreaterThan(rep.pixelsWide, 0)
        XCTAssertGreaterThan(rep.pixelsHigh, 0)

        var nonTransparent = 0
        var sampled = 0
        var x = 0
        while x < rep.pixelsWide {
            var y = 0
            while y < rep.pixelsHigh {
                sampled += 1
                if let color = rep.colorAt(x: x, y: y), color.alphaComponent > 0.02 {
                    nonTransparent += 1
                }
                y += 8
            }
            x += 8
        }
        XCTAssertGreaterThan(sampled, 0, "采样网格必须覆盖到像素")
        XCTAssertGreaterThan(nonTransparent, 0, "ChatView 必须绘制出非全透明内容（上下文卡/输入区）")
        XCTAssertTrue(chatModel.messages.isEmpty, "挂载不得产生消息或启动会话")
        XCTAssertTrue(chatModel.toolActivities.isEmpty)
        XCTAssertFalse(chatModel.isRunning)
    }
}
