import XCTest
import Foundation
import SwiftUI
import AppKit
import UniformTypeIdentifiers
@testable import MontageAgent

/// B3：Chat/NewRun 绑定唯一 MontageOrchestrationStore 的 UI 集成回归。
///
/// 覆盖：
/// - ContentView 路由工厂把同一 store 显式传给 Chat/NewRun（身份断言）；
/// - 编辑器 4×3 事实源（精确等于 `MontageEntryMode.allCases` /
///   `MontageProductionProfile.allCases`，不硬编码字符串数组）；
/// - Chat 发送门纯判定：缺 source/idea/reference 时 missing、完整时 ready；
/// - 真实 Store 编辑 API：mode/source/profile/duration/idea/reference 更新
///   清 stale run/gate，mode 切换归一化不适用字段；
/// - NewRun 参数 adapter 四模式精确输出，不残留旧本地状态；
/// - 工具卡展示模型：projection/nil projection 均不制造 complete；
/// - NewRun 真实挂载渲染非空白（配合 Navigation 既有首标签渲染测试）。
///
/// 全部纯内存/离屏渲染：不触 Bridge/Claude/Resolve/正式 DB，不读写媒体。
@MainActor
final class MontageContextUIIntegrationTests: XCTestCase {

    func testDatabaseSourcePickerAcceptsSQLiteExtensions() {
        let identifiers = Set(MontageContextEditorView.databaseSourceContentTypes.map(\.identifier))
        for fileExtension in MontageContextEditorView.databaseSourceExtensions {
            XCTAssertTrue(
                identifiers.contains(UTType(filenameExtension: fileExtension)!.identifier),
                "数据库选择器必须允许 .\(fileExtension)"
            )
        }
    }

    func testAsynchronousSourceSelectionPreservesIdentityWithoutInventingHash() {
        let databaseURL = URL(fileURLWithPath: "/workspace/semantic-index.sqlite")
        let inventoryURL = URL(fileURLWithPath: "/workspace/inventory.json")
        XCTAssertEqual(MontageContextEditorView.selectedSource(url: databaseURL, kind: "database"),
                       .database(path: databaseURL.path, expectedSHA256: nil))
        XCTAssertEqual(MontageContextEditorView.selectedSource(url: inventoryURL, kind: "inventory"),
                       .inventory(path: inventoryURL.path))
    }

    // MARK: - 夹具

    private let workspace = "/Users/tester/Documents/达芬奇调色"
    private let databasePath = "/Users/tester/Documents/达芬奇调色/semantic_databases/index.db"
    private let inventoryPath = "/Users/tester/Documents/达芬奇调色/.montage-agent-runs/inventory.json"
    private let referencePath = "/Users/tester/Documents/达芬奇调色/参考片.mp4"
    private let idea = "先讲一个故事，再收尾"
    private let validSHA256 = String(repeating: "a", count: 64)

    /// 经真实 Store 闭合 mutation API 构造的完整四模式上下文。
    private func configuredStore(mode: MontageEntryMode) -> MontageOrchestrationStore {
        let store = MontageOrchestrationStore()
        store.updateWorkspaceRoot(workspace)
        store.updateMaterialSource(.database(path: databasePath, expectedSHA256: nil))
        store.updateMode(mode)
        if mode == .create || mode == .hybrid { store.updateIdea(idea) }
        if mode == .remake || mode == .hybrid { store.updateReferenceVideo(referencePath) }
        store.updateTargetDuration(45)
        return store
    }

    /// 默认 canonical 机械分析 fixture：mechanical_only、1 shot / 2 frames、
    /// 机械路径 /tmp/mech.json、source SHA a×64、机械 SHA b×64。
    private func makeReferenceAnalysis(
        mechanicalPath: String = "/tmp/mech.json",
        mechanicalSHA256: String = String(repeating: "b", count: 64),
        referenceFileSHA256: String = String(repeating: "a", count: 64),
        shotCount: Int = 1,
        frameCount: Int = 2,
        mechanicalOnly: Bool = true
    ) -> ReferenceAnalysisResult {
        var shots: [ReferenceAnalysisShot] = []
        var frameIndex = 1
        for shot in 1...shotCount {
            let framesInShot = shot == shotCount ? frameCount - (shotCount - 1) : 1
            var frames: [ReferenceAnalysisFrame] = []
            for _ in 0..<framesInShot {
                frames.append(ReferenceAnalysisFrame(
                    index: frameIndex,
                    timeSeconds: Double(frameIndex),
                    absolutePath: "/tmp/frames/\(frameIndex).png",
                    sha256: String(repeating: "e", count: 64)
                ))
                frameIndex += 1
            }
            shots.append(ReferenceAnalysisShot(
                shotID: "shot-\(shot)",
                inSeconds: Double(shot - 1),
                outSeconds: Double(shot),
                frames: frames
            ))
        }
        return ReferenceAnalysisResult(
            analysisID: "analysis-1",
            analysisContainerPath: "/tmp/container",
            mechanicalAnalysisPath: mechanicalPath,
            analyzerReceiptPath: "/tmp/receipt.json",
            referenceFileSHA256: referenceFileSHA256,
            mechanicalAnalysisSHA256: mechanicalSHA256,
            shots: shots,
            audioStatus: "audio_not_reviewed",
            understandingStatus: mechanicalOnly ? "mechanical_only" : "agent_reviewed",
            nextAction: "agent_frame_review_required"
        )
    }

    /// 默认 canonical 审片 readback fixture：与 makeReferenceAnalysis 精确绑定
    /// （source=referencePath、mech=/tmp/mech.json、SHA b/a、1 shot / 2 frames），
    /// frame review=/tmp/review.json、sidecar=/tmp/sidecar.json。
    private func makeReviewReadback(
        referenceSourcePath: String = "/Users/tester/Documents/达芬奇调色/参考片.mp4",
        mechanicalAnalysisPath: String = "/tmp/mech.json",
        mechanicalAnalysisSHA256: String = String(repeating: "b", count: 64),
        referenceFrameReviewPath: String = "/tmp/review.json",
        referenceFrameReviewSHA256: String = String(repeating: "c", count: 64),
        qualitySidecarPath: String = "/tmp/sidecar.json",
        qualitySidecarSHA256: String = String(repeating: "d", count: 64),
        referenceFileSHA256: String = String(repeating: "a", count: 64),
        gateScope: String = ReferenceReviewReadback.expectedGateScope,
        schemaVersion: Int = 1,
        status: String = "verified",
        understandingStatus: String = "visual_reviewed_strict",
        nextAction: String = "reference_run_ready",
        audioStatus: String = "audio_not_reviewed",
        reviewer: String = "agent_visual_review",
        shotCount: Int = 1,
        frameCount: Int = 2,
        shots: [ReferenceReviewShot]? = nil
    ) -> ReferenceReviewReadback {
        let resolvedShots = shots ?? (0..<shotCount).map { shotIndex in
            let framesInShot = shotIndex == shotCount - 1 ? frameCount - (shotCount - 1) : 1
            return ReferenceReviewShot(
                shotID: "shot-\(shotIndex + 1)",
                inSeconds: Double(shotIndex),
                outSeconds: Double(shotIndex + 1),
                frameIndices: Array(1...framesInShot),
                frameReads: (1...framesInShot).map {
                    ReferenceReviewFrameRead(index: $0, read: true, observation: "观察 \($0)")
                },
                subject: "主体",
                action: "动作",
                timing: "时机",
                composition: "构图",
                movement: "运镜",
                lighting: "光线",
                qualityControl: "质量",
                editorialUse: "用途"
            )
        }
        return ReferenceReviewReadback(
            schemaVersion: schemaVersion,
            gateScope: gateScope,
            referenceSourcePath: referenceSourcePath,
            status: status,
            understandingStatus: understandingStatus,
            nextAction: nextAction,
            audioStatus: audioStatus,
            reviewer: reviewer,
            mechanicalAnalysisPath: mechanicalAnalysisPath,
            mechanicalAnalysisSHA256: mechanicalAnalysisSHA256,
            referenceFrameReviewPath: referenceFrameReviewPath,
            referenceFrameReviewSHA256: referenceFrameReviewSHA256,
            qualitySidecarPath: qualitySidecarPath,
            qualitySidecarSHA256: qualitySidecarSHA256,
            referenceFileSHA256: referenceFileSHA256,
            shotCount: shotCount,
            frameCount: frameCount,
            shots: resolvedShots
        )
    }

    // MARK: - ContentView 路由：Chat/NewRun 显式收到同一 Store

    func testContentViewRoutesChatAndNewRunToSameStore() {
        let store = MontageOrchestrationStore()
        let chat = ContentViewDetail.chat(store: store)
        let newRun = ContentViewDetail.newRun(store: store)

        XCTAssertTrue(chat.store === store, "ChatView 必须显式收到传入的 store")
        XCTAssertTrue(newRun.store === store, "NewRunView 必须显式收到传入的 store")
        XCTAssertTrue(chat.store === newRun.store, "Chat 与 NewRun 必须观察同一个 store 实例")
    }

    func testContentViewRoutesAppModelOwnedStore() {
        let model = AppModel()
        let chat = ContentViewDetail.chat(store: model.orchestrationStore)
        let newRun = ContentViewDetail.newRun(store: model.orchestrationStore)
        XCTAssertTrue(chat.store === model.orchestrationStore)
        XCTAssertTrue(newRun.store === model.orchestrationStore)
    }

    // MARK: - 编辑器 4×3 事实源

    func testEditorModeAndProfileOptionsAreExactEnumFactSources() {
        XCTAssertEqual(MontageContextEditorView.modeOptions.map(\.rawValue), ["create", "discover", "remake", "hybrid"])
        XCTAssertEqual(MontageContextEditorView.modeOptions, MontageEntryMode.allCases, "入口 picker 必须取自 MontageEntryMode.allCases")
        XCTAssertEqual(MontageContextEditorView.profileOptions.map(\.rawValue), ["story_montage", "talking_head", "clip_factory"])
        XCTAssertEqual(MontageContextEditorView.profileOptions, MontageProductionProfile.allCases, "profile picker 必须取自 MontageProductionProfile.allCases")
    }

    // MARK: - Chat 发送门（纯判定）

    func testChatSendGateMissingSourceIdeaReferenceDisablesSend() {
        var state = MontageOrchestrationState.default
        XCTAssertEqual(
            MontageContextReadiness.readiness(state: state),
            .missing(["工作区未配置", "未选择素材来源", "缺少想法（创建剪辑 必填）"]),
            "默认状态必须 fail closed 并精确列出缺项"
        )

        state.workspaceRoot = workspace
        state.materialSource = .database(path: databasePath, expectedSHA256: nil)
        XCTAssertEqual(MontageContextReadiness.readiness(state: state), .missing(["缺少想法（创建剪辑 必填）"]))

        state.idea = idea
        XCTAssertEqual(MontageContextReadiness.readiness(state: state), .ready, "完整 create 上下文必须可发送")

        state.mode = .remake
        state.idea = ""
        XCTAssertEqual(MontageContextReadiness.readiness(state: state), .missing(["缺少参考视频（参考复刻 必填）"]))

        state.referenceVideoPath = referencePath
        XCTAssertEqual(MontageContextReadiness.readiness(state: state), .ready, "完整 remake 上下文必须可发送")

        state.mode = .hybrid
        XCTAssertEqual(MontageContextReadiness.readiness(state: state), .missing(["缺少想法（混合剪辑 必填）"]), "hybrid 缺 idea 必须禁发")

        state.idea = idea
        XCTAssertEqual(MontageContextReadiness.readiness(state: state), .ready, "完整 hybrid 上下文必须可发送")
    }

    func testChatSendGateReadyForAllFourModesWhenComplete() {
        for mode in MontageEntryMode.allCases {
            let store = configuredStore(mode: mode)
            XCTAssertNotNil(store.snapshot, "\(mode.rawValue) 完整上下文必须产生有效快照")
            XCTAssertEqual(MontageContextReadiness.readiness(state: store.state), .ready)
        }
    }

    func testChatSendGateRejectsRelativeSourceAndReferencePaths() {
        var state = MontageOrchestrationState.default
        state.workspaceRoot = workspace
        state.materialSource = .database(path: "relative/index.db", expectedSHA256: nil)
        state.idea = idea
        XCTAssertEqual(
            MontageContextReadiness.readiness(state: state),
            .missing(["素材来源路径无效（需绝对文件路径）"]),
            "相对素材路径必须 fail closed 并给出明确缺项"
        )

        var remake = state
        remake.materialSource = .database(path: databasePath, expectedSHA256: nil)
        remake.mode = .remake
        remake.idea = ""
        remake.referenceVideoPath = "relative/ref.mp4"
        XCTAssertEqual(
            MontageContextReadiness.readiness(state: remake),
            .missing(["参考视频路径无效（需绝对文件路径）"]),
            "相对参考视频路径必须 fail closed 并给出明确缺项"
        )
    }

    func testChatSendGateFallbackGenericMessageWhenNoFieldAttributable() {
        // create 模式带非空 reference（绕过归一化直接构造 state）：snapshot 拒绝
        // （referenceNotAllowed），但缺项无法归因到常规字段 → 兜底文案，
        // 绝不出现 missing([]) 空列表。
        var state = MontageOrchestrationState.default
        state.workspaceRoot = workspace
        state.materialSource = .database(path: databasePath, expectedSHA256: nil)
        state.idea = idea
        state.referenceVideoPath = referencePath
        XCTAssertEqual(
            MontageContextReadiness.readiness(state: state),
            .missing([MontageContextReadiness.genericInvalidMessage]),
            "snapshot 无效但无具体缺项时必须兜底 genericInvalidMessage"
        )

        var discover = state
        discover.mode = .discover
        discover.referenceVideoPath = ""
        discover.idea = idea
        XCTAssertEqual(
            MontageContextReadiness.readiness(state: discover),
            .missing([MontageContextReadiness.genericInvalidMessage]),
            "discover 携带 idea（ideaNotAllowed）同样必须兜底"
        )
    }

    // MARK: - 真实 Store：编辑 API 清 stale run/gate

    func testModeSwitchClearsInapplicableFieldsAndStaleRun() {
        let store = configuredStore(mode: .hybrid)
        XCTAssertTrue(store.projectRun(runID: "run-Abc12345", nextAction: "await_approval:frame_review", approvalGate: "frame_review"))
        XCTAssertNotNil(store.state.runProjection)

        store.updateMode(.create)
        XCTAssertNil(store.state.runProjection, "mode 切换必须清 stale run/gate")
        XCTAssertEqual(store.state.referenceVideoPath, "", "create 必须清 reference")
        XCTAssertEqual(store.state.idea, idea, "create 保留 idea")

        store.updateMode(.discover)
        XCTAssertEqual(store.state.idea, "", "discover 必须清 idea")
        XCTAssertEqual(store.state.referenceVideoPath, "", "discover 必须清 reference")
        XCTAssertNil(store.state.runProjection)
    }

    func testEveryCompileInputMutationClearsStaleRun() {
        let store = configuredStore(mode: .hybrid)
        func reseedRun() {
            XCTAssertTrue(store.projectRun(runID: "run-Abc12345", nextAction: "await_approval:frame_review", approvalGate: "frame_review"))
        }

        reseedRun()
        store.updateProfile(.clipFactory)
        XCTAssertNil(store.state.runProjection, "profile 实际变化必须清 run")

        reseedRun()
        store.updateTargetDuration(120)
        XCTAssertNil(store.state.runProjection, "duration 实际变化必须清 run")

        reseedRun()
        store.updateIdea("新的想法")
        XCTAssertNil(store.state.runProjection, "idea 实际变化必须清 run")

        reseedRun()
        store.updateMaterialSource(.inventory(path: inventoryPath))
        XCTAssertNil(store.state.runProjection, "source 实际变化必须清 run")

        reseedRun()
        store.updateReferenceVideo("/tmp/other.mp4")
        XCTAssertNil(store.state.runProjection, "reference 实际变化必须清 run")

        reseedRun()
        store.updateTargetDuration(120)
        XCTAssertNotNil(store.state.runProjection, "同值更新必须保留 run 投影")
    }

    // MARK: - NewRun 参数 adapter：四模式精确输出

    func testNewRunAdapterCreateModeExactParams() {
        let store = configuredStore(mode: .create)
        let request = NewRunCreateRequest.request(
            storeState: store.state,
            selectedDirectionID: "stale", discoverInventorySHA256: "stale",
            referenceAnalysis: nil, referenceReviewReadback: nil
        )
        XCTAssertEqual(
            request,
            .createIdea(idea: idea, profile: "story_montage", duration: 45, sourceKind: "database", sourcePath: databasePath, expectedDatabaseSHA256: nil),
            "create 只输出 idea/profile/duration/source，不得携带 discover/reference 残留"
        )
    }

    func testNewRunAdapterDiscoverModeRequiresDirectionAndSHA() {
        let store = configuredStore(mode: .discover)
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: nil, referenceReviewReadback: nil),
            "缺少推荐方向/SHA 必须 fail closed"
        )
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: "dir-1", discoverInventorySHA256: "abc123", referenceAnalysis: nil, referenceReviewReadback: nil),
            "短/非 hex 的 inventory SHA 必须 fail closed"
        )
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: "dir-1", discoverInventorySHA256: String(repeating: "a", count: 65), referenceAnalysis: nil, referenceReviewReadback: nil),
            "非 64 位 SHA 必须 fail closed"
        )
        XCTAssertEqual(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: "dir-1", discoverInventorySHA256: validSHA256, referenceAnalysis: nil, referenceReviewReadback: nil),
            .createDiscover(directionID: "dir-1", profile: "story_montage", duration: 45, sourceKind: "database", sourcePath: databasePath, inventorySHA256: validSHA256)
        )
    }

    func testNewRunAdapterRemakeDurationAlwaysFromStoreAndNoIdea() {
        let store = configuredStore(mode: .remake)
        let request = NewRunCreateRequest.request(
            storeState: store.state,
            selectedDirectionID: nil, discoverInventorySHA256: nil,
            referenceAnalysis: makeReferenceAnalysis(),
            referenceReviewReadback: makeReviewReadback()
        )
        XCTAssertEqual(
            request,
            .createReference(mode: "remake", profile: "story_montage", duration: 45, idea: nil, sourceKind: "database", sourcePath: databasePath, mechanicalAnalysisPath: "/tmp/mech.json", frameReviewPath: "/tmp/review.json"),
            "remake 必须输出 mode=remake、duration=Store 值（45）、idea=nil"
        )
    }

    func testNewRunAdapterHybridDurationAndIdeaFromStore() {
        let store = configuredStore(mode: .hybrid)
        let request = NewRunCreateRequest.request(
            storeState: store.state,
            selectedDirectionID: nil, discoverInventorySHA256: nil,
            referenceAnalysis: makeReferenceAnalysis(),
            referenceReviewReadback: makeReviewReadback()
        )
        XCTAssertEqual(
            request,
            .createReference(mode: "hybrid", profile: "story_montage", duration: 45, idea: idea, sourceKind: "database", sourcePath: databasePath, mechanicalAnalysisPath: "/tmp/mech.json", frameReviewPath: "/tmp/review.json"),
            "hybrid 必须携带 idea 与 Store 的 duration"
        )
    }

    func testNewRunAdapterFourModeThreeProfileMatrixRoutesExactRequests() {
        let analysis = makeReferenceAnalysis()
        let readback = makeReviewReadback()
        for mode in MontageEntryMode.allCases {
            for profile in MontageProductionProfile.allCases {
                let label = "\(mode.rawValue)×\(profile.rawValue)"
                let store = configuredStore(mode: mode)
                store.updateProfile(profile)
                let request = NewRunCreateRequest.request(
                    storeState: store.state,
                    selectedDirectionID: mode == .discover ? "dir-1" : nil,
                    discoverInventorySHA256: mode == .discover ? validSHA256 : nil,
                    referenceAnalysis: mode == .remake || mode == .hybrid ? analysis : nil,
                    referenceReviewReadback: mode == .remake || mode == .hybrid ? readback : nil
                )
                switch mode {
                case .create:
                    XCTAssertEqual(
                        request,
                        .createIdea(idea: idea, profile: profile.rawValue, duration: 45, sourceKind: "database", sourcePath: databasePath, expectedDatabaseSHA256: nil),
                        label
                    )
                case .discover:
                    XCTAssertEqual(
                        request,
                        .createDiscover(directionID: "dir-1", profile: profile.rawValue, duration: 45, sourceKind: "database", sourcePath: databasePath, inventorySHA256: validSHA256),
                        label
                    )
                case .remake:
                    XCTAssertEqual(
                        request,
                        .createReference(mode: "remake", profile: profile.rawValue, duration: 45, idea: nil, sourceKind: "database", sourcePath: databasePath, mechanicalAnalysisPath: "/tmp/mech.json", frameReviewPath: "/tmp/review.json"),
                        label
                    )
                case .hybrid:
                    XCTAssertEqual(
                        request,
                        .createReference(mode: "hybrid", profile: profile.rawValue, duration: 45, idea: idea, sourceKind: "database", sourcePath: databasePath, mechanicalAnalysisPath: "/tmp/mech.json", frameReviewPath: "/tmp/review.json"),
                        label
                    )
                }
            }
        }
    }

    func testNewRunAdapterDoesNotResidueOldModeFields() {
        let store = configuredStore(mode: .hybrid)
        store.updateMode(.create)
        XCTAssertEqual(store.state.referenceVideoPath, "", "hybrid→create 归一化必须清 reference")
        XCTAssertEqual(store.state.idea, idea, "create 保留 idea")
        let request = NewRunCreateRequest.request(
            storeState: store.state,
            selectedDirectionID: "stale", discoverInventorySHA256: "stale",
            referenceAnalysis: nil, referenceReviewReadback: nil
        )
        XCTAssertEqual(request, .createIdea(idea: idea, profile: "story_montage", duration: 45, sourceKind: "database", sourcePath: databasePath, expectedDatabaseSHA256: nil))
    }

    func testNewRunAdapterPreservesExpectedDatabaseSHA256() {
        let store = configuredStore(mode: .create)
        store.updateMaterialSource(.database(path: databasePath, expectedSHA256: validSHA256))
        XCTAssertEqual(
            NewRunCreateRequest.request(
                storeState: store.state, selectedDirectionID: nil,
                discoverInventorySHA256: nil, referenceAnalysis: nil,
                referenceReviewReadback: nil),
            .createIdea(idea: idea, profile: "story_montage", duration: 45,
                        sourceKind: "database", sourcePath: databasePath,
                        expectedDatabaseSHA256: validSHA256)
        )
    }

    func testNewRunAdapterRejectsRelativeSourceState() {
        // 直接构造相对 source（绕过归一化）：Chat 发送门与 NewRun adapter
        // 必须同一 canonical gate——都不能生成请求。
        var state = MontageOrchestrationState.default
        state.workspaceRoot = workspace
        state.materialSource = .database(path: "relative/index.db", expectedSHA256: nil)
        state.idea = idea

        XCTAssertEqual(
            MontageContextReadiness.readiness(state: state),
            .missing(["素材来源路径无效（需绝对文件路径）"]),
            "Chat 侧必须禁发"
        )
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: nil, referenceReviewReadback: nil),
            "NewRun 侧不得生成 create request（相对 source）"
        )
    }

    func testNewRunAdapterRejectsCrossModeIllegalResidue() {
        // create 模式携带非空 reference（绕过归一化构造）：snapshot 拒绝
        // （referenceNotAllowed），adapter 必须同样 fail closed。
        var state = MontageOrchestrationState.default
        state.workspaceRoot = workspace
        state.materialSource = .database(path: databasePath, expectedSHA256: nil)
        state.idea = idea
        state.referenceVideoPath = referencePath

        XCTAssertEqual(
            MontageContextReadiness.readiness(state: state),
            .missing([MontageContextReadiness.genericInvalidMessage]),
            "Chat 侧必须禁发（无法归因到常规字段时兜底）"
        )
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: nil, referenceReviewReadback: nil),
            "NewRun 侧不得生成 create request（跨模式非法残留）"
        )
    }

    func testNewRunAdapterRejectsInvalidCanonicalArtifactPaths() {
        let store = configuredStore(mode: .remake)
        let analysis = makeReferenceAnalysis()
        // canonical readback 自身 passesValidation 强制绝对路径：相对/超长
        // artifact 路径构造的 readback 无法通过校验 → adapter fail closed。
        // 手动路径已从 API 移除，无法绕过 canonical 门。
        let relativeReview = makeReviewReadback(referenceFrameReviewPath: "relative/review.json")
        XCTAssertFalse(relativeReview.passesValidation, "相对 frame review 路径必须使 canonical readback 无效")
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: analysis, referenceReviewReadback: relativeReview),
            "相对 frame review 路径的 readback 必须 fail closed"
        )
        let relativeMech = makeReviewReadback(mechanicalAnalysisPath: "relative/mech.json")
        XCTAssertFalse(relativeMech.passesValidation, "相对机械分析路径必须使 canonical readback 无效")
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: analysis, referenceReviewReadback: relativeMech),
            "相对机械分析路径的 readback 必须 fail closed"
        )
        let tooLong = "/" + String(repeating: "a", count: 4100)
        let tooLongMech = makeReviewReadback(mechanicalAnalysisPath: tooLong)
        XCTAssertFalse(tooLongMech.passesValidation, "超长机械分析路径必须使 canonical readback 无效")
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: analysis, referenceReviewReadback: tooLongMech),
            "超长机械分析路径的 readback 必须 fail closed"
        )
        XCTAssertNotNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: analysis, referenceReviewReadback: makeReviewReadback()),
            "完整 canonical 绑定（绝对 mech/review）仍必须可生成请求"
        )
    }

    // MARK: - canonical 审片 readiness（纯判定）

    func testReferenceReviewReadinessReadyOnlyWithFullCanonicalBinding() {
        let analysis = makeReferenceAnalysis()
        let readback = makeReviewReadback()
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(
                analysis: analysis,
                readback: readback,
                storeReferenceVideoPath: referencePath
            ),
            .ready(paths: CanonicalReferencePaths(
                mechanicalAnalysisPath: "/tmp/mech.json",
                referenceFrameReviewPath: "/tmp/review.json",
                qualitySidecarPath: "/tmp/sidecar.json",
                referenceSourcePath: referencePath
            )),
            "canonical 全绑定（source/SHA/counts/mechanical_only/passesValidation）才 ready"
        )
    }

    func testReferenceReviewReadinessRejectsEachBindingViolation() {
        let analysis = makeReferenceAnalysis()
        let readback = makeReviewReadback()

        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: nil, readback: readback, storeReferenceVideoPath: referencePath),
            .missingAnalysis,
            "缺机械分析必须拒绝"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: makeReferenceAnalysis(mechanicalOnly: false), readback: readback, storeReferenceVideoPath: referencePath),
            .analysisNotMechanicalOnly,
            "非 mechanical_only 分析必须拒绝"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: analysis, readback: nil, storeReferenceVideoPath: referencePath),
            .waitingForAgentReview,
            "缺 canonical readback 必须等待 Agent 审阅"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: analysis, readback: makeReviewReadback(gateScope: "manual_scope"), storeReferenceVideoPath: referencePath),
            .invalidReadback,
            "readback 未过 passesValidation（gate_scope 偏离）必须拒绝"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: analysis, readback: makeReviewReadback(referenceSourcePath: "/tmp/other.mp4"), storeReferenceVideoPath: referencePath),
            .sourceMismatch,
            "readback source 与 Store 参考视频不一致必须拒绝"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: analysis, readback: makeReviewReadback(mechanicalAnalysisPath: "/tmp/other.json"), storeReferenceVideoPath: referencePath),
            .bindingMismatch,
            "机械路径不一致必须拒绝"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: analysis, readback: makeReviewReadback(mechanicalAnalysisSHA256: String(repeating: "f", count: 64)), storeReferenceVideoPath: referencePath),
            .bindingMismatch,
            "机械 SHA 不一致必须拒绝"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: analysis, readback: makeReviewReadback(referenceFileSHA256: String(repeating: "f", count: 64)), storeReferenceVideoPath: referencePath),
            .bindingMismatch,
            "reference source SHA 不一致必须拒绝"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: analysis, readback: makeReviewReadback(shotCount: 2, frameCount: 3), storeReferenceVideoPath: referencePath),
            .bindingMismatch,
            "shot count 不一致必须拒绝"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: analysis, readback: makeReviewReadback(shotCount: 1, frameCount: 3), storeReferenceVideoPath: referencePath),
            .bindingMismatch,
            "frame count 不一致必须拒绝"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: analysis, readback: readback, storeReferenceVideoPath: ""),
            .referenceNotConfigured,
            "Store 参考视频未配置必须拒绝"
        )
        XCTAssertEqual(
            ReferenceReviewReadiness.evaluate(analysis: analysis, readback: readback, storeReferenceVideoPath: referencePath),
            .ready(paths: CanonicalReferencePaths(
                mechanicalAnalysisPath: "/tmp/mech.json",
                referenceFrameReviewPath: "/tmp/review.json",
                qualitySidecarPath: "/tmp/sidecar.json",
                referenceSourcePath: referencePath
            )),
            "全绑定一致必须 ready"
        )
    }

    // MARK: - NewRun adapter：参考模式只接受 canonical 审片绑定

    func testNewRunAdapterReferenceModeUsesCanonicalReadbackPathOnly() {
        let store = configuredStore(mode: .remake)
        let request = NewRunCreateRequest.request(
            storeState: store.state,
            selectedDirectionID: nil, discoverInventorySHA256: nil,
            referenceAnalysis: makeReferenceAnalysis(),
            referenceReviewReadback: makeReviewReadback(referenceFrameReviewPath: "/canonical/review.json")
        )
        XCTAssertEqual(
            request,
            .createReference(
                mode: "remake", profile: "story_montage", duration: 45, idea: nil,
                sourceKind: "database", sourcePath: databasePath,
                mechanicalAnalysisPath: "/tmp/mech.json",
                frameReviewPath: "/canonical/review.json"
            ),
            "frameReviewPath 必须只取 canonical readback 的 referenceFrameReviewPath"
        )
    }

    func testNewRunAdapterReferenceModeRejectsWithoutCanonicalReadback() {
        let store = configuredStore(mode: .remake)
        let analysis = makeReferenceAnalysis()

        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: analysis, referenceReviewReadback: nil),
            "缺 canonical readback 不得创建"
        )
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: nil, referenceReviewReadback: makeReviewReadback()),
            "缺机械分析不得创建"
        )
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: analysis, referenceReviewReadback: makeReviewReadback(gateScope: "wrong")),
            "readback 未过校验不得创建"
        )
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: analysis, referenceReviewReadback: makeReviewReadback(referenceSourcePath: "/tmp/other.mp4")),
            "readback source 不一致不得创建"
        )
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: analysis, referenceReviewReadback: makeReviewReadback(mechanicalAnalysisPath: "/tmp/other.json")),
            "机械路径不一致不得创建"
        )
        XCTAssertNil(
            NewRunCreateRequest.request(storeState: store.state, selectedDirectionID: nil, discoverInventorySHA256: nil, referenceAnalysis: analysis, referenceReviewReadback: makeReviewReadback(shotCount: 2, frameCount: 3)),
            "counts 不一致不得创建"
        )
    }

    // MARK: - canonical 审片/机械分析 ephemeral 失效策略（纯判定）

    func testReferenceReviewEphemeralInvalidationPolicy() {
        let previous = MontageOrchestrationState.default
        var current = previous
        XCTAssertFalse(
            ReferenceReviewEphemeralInvalidation.shouldInvalidate(previous: previous, current: current),
            "同值渲染不得误清 canonical 审片/机械分析"
        )

        current = previous
        current.mode = .remake
        XCTAssertTrue(ReferenceReviewEphemeralInvalidation.shouldInvalidate(previous: previous, current: current), "mode 变更必须失效")

        current = previous
        current.profile = .talkingHead
        XCTAssertTrue(ReferenceReviewEphemeralInvalidation.shouldInvalidate(previous: previous, current: current), "profile 变更必须失效")

        current = previous
        current.materialSource = .database(path: databasePath, expectedSHA256: nil)
        XCTAssertTrue(ReferenceReviewEphemeralInvalidation.shouldInvalidate(previous: previous, current: current), "materialSource 变更必须失效")

        current = previous
        current.referenceVideoPath = referencePath
        XCTAssertTrue(ReferenceReviewEphemeralInvalidation.shouldInvalidate(previous: previous, current: current), "referenceVideoPath 变更必须失效")

        // 无关字段（idea/duration/run 投影/Engine health）不得误清。
        current = previous
        current.idea = "新想法"
        current.targetDurationSeconds = 120
        current.runProjection = MontageRunProjection(runID: "run-Abc12345", nextAction: "await_approval:frame_review", approvalGate: "frame_review")
        current.engineHealth = .ready
        XCTAssertFalse(
            ReferenceReviewEphemeralInvalidation.shouldInvalidate(previous: previous, current: current),
            "idea/duration/run 投影/Engine health 变化不失效 canonical 审片"
        )
    }

    // MARK: - canonical 审片展示模型（纯展示字段覆盖）

    func testReferenceReviewDisplayModelCoversEightFieldsFrameObservationsAndLabels() throws {
        let shot = ReferenceReviewShot(
            shotID: "shot-1",
            inSeconds: 0.0,
            outSeconds: 5.0,
            frameIndices: [1, 2],
            frameReads: [
                ReferenceReviewFrameRead(index: 1, read: true, observation: "前景人物进入画面"),
                ReferenceReviewFrameRead(index: 2, read: true, observation: "人物居中"),
            ],
            subject: "人物",
            action: "进入画面",
            timing: "开场",
            composition: "居中",
            movement: "固定机位",
            lighting: "自然光",
            qualityControl: "清晰",
            editorialUse: "开场镜头"
        )
        let readback = makeReviewReadback(referenceSourcePath: referencePath, shots: [shot])
        let display = ReferenceReviewDisplayModel(readback: readback)

        XCTAssertEqual(display.gateScopeHumanText, "结构/覆盖/SHA 门，不等于人工审核")
        XCTAssertEqual(display.audioStatusText, "音频未审核")
        XCTAssertEqual(display.status, "verified")
        XCTAssertEqual(display.reviewer, "agent_visual_review")
        XCTAssertEqual(display.shotCount, 1)
        XCTAssertEqual(display.frameCount, 2)
        XCTAssertEqual(display.referenceSourcePath, referencePath)
        XCTAssertEqual(display.referenceFrameReviewPath, "/tmp/review.json")
        XCTAssertEqual(display.mechanicalAnalysisPath, "/tmp/mech.json")
        XCTAssertEqual(display.qualitySidecarPath, "/tmp/sidecar.json")
        XCTAssertEqual(display.referenceFileSHA256Short, String(String(repeating: "a", count: 64).prefix(12)))
        XCTAssertEqual(display.mechanicalAnalysisSHA256Short, String(String(repeating: "b", count: 64).prefix(12)))
        XCTAssertEqual(display.referenceFrameReviewSHA256Short, String(String(repeating: "c", count: 64).prefix(12)))
        XCTAssertEqual(display.qualitySidecarSHA256Short, String(String(repeating: "d", count: 64).prefix(12)))

        let shotModel = try XCTUnwrap(display.shots.first)
        XCTAssertEqual(shotModel.shotID, "shot-1")
        XCTAssertEqual(shotModel.inSeconds, 0.0)
        XCTAssertEqual(shotModel.outSeconds, 5.0)
        XCTAssertEqual(shotModel.frameIndices, [1, 2])
        XCTAssertEqual(shotModel.frameReads.map(\.observation), ["前景人物进入画面", "人物居中"])
        XCTAssertEqual(shotModel.subject, "人物")
        XCTAssertEqual(shotModel.action, "进入画面")
        XCTAssertEqual(shotModel.timing, "开场")
        XCTAssertEqual(shotModel.composition, "居中")
        XCTAssertEqual(shotModel.movement, "固定机位")
        XCTAssertEqual(shotModel.lighting, "自然光")
        XCTAssertEqual(shotModel.qualityControl, "清晰")
        XCTAssertEqual(shotModel.editorialUse, "开场镜头")
    }

    // MARK: - 真实挂载：上下文变更清 canonical 审片/机械分析 ephemeral

    /// NewRun 是 Chat 工作流的落点：机械分析/Agent canonical review 在切到
    /// Chat 后必须跨视图重建保留；单纯 onAppear 绝不能清共享业务证据。
    func testNewRunViewAppearAndRemountPreserveReferenceAnalysis() throws {
        let model = AppModel()
        let store = model.orchestrationStore
        store.updateWorkspaceRoot(workspace)
        store.updateMaterialSource(.database(path: databasePath, expectedSHA256: nil))
        store.updateMode(.remake)
        store.updateReferenceVideo(referencePath)
        store.updateTargetDuration(45)
        model.referenceAnalysis = makeReferenceAnalysis()

        func mount() -> (NSWindow, NSHostingView<some View>) {
            let hosting = NSHostingView(rootView: NewRunView(store: store).environmentObject(model))
            let frame = NSRect(x: 0, y: 0, width: 1000, height: 700)
            let window = NSWindow(contentRect: frame, styleMask: [.titled], backing: .buffered, defer: false)
            window.contentView = hosting
            hosting.frame = frame
            hosting.layoutSubtreeIfNeeded()
            return (window, hosting)
        }

        let (firstWindow, _) = mount()
        pumpRunLoop()
        XCTAssertNotNil(model.referenceAnalysis, "首次出现不得清机械分析/canonical review 前置证据")
        firstWindow.contentView = nil
        firstWindow.orderOut(nil)

        let (secondWindow, _) = mount()
        defer {
            secondWindow.contentView = nil
            secondWindow.orderOut(nil)
        }
        pumpRunLoop()
        XCTAssertNotNil(model.referenceAnalysis, "从 Chat 返回并重建 NewRunView 后仍须保留前置证据")
    }

    /// 离屏挂载 NewRunView（remake 模式）：reference/mode 实际变更必须触发
    /// onChange 清空机械分析（clearReferenceAnalysis 内部同时作废 canonical
    /// readback），同值更新不误清。不触 Bridge/Claude/Resolve。
    func testNewRunViewContextChangeClearsReferenceEphemeralState() throws {
        let model = AppModel()
        let store = model.orchestrationStore
        store.updateWorkspaceRoot(workspace)
        store.updateMaterialSource(.database(path: databasePath, expectedSHA256: nil))
        store.updateMode(.remake)
        store.updateReferenceVideo(referencePath)
        store.updateTargetDuration(45)

        let hostingView = NSHostingView(rootView: NewRunView(store: store).environmentObject(model))
        let frame = NSRect(x: 0, y: 0, width: 1000, height: 700)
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
        defer {
            window.orderOut(nil)
            window.contentView = nil
        }

        model.referenceAnalysis = makeReferenceAnalysis()
        pumpRunLoop()
        XCTAssertNotNil(model.referenceAnalysis, "挂载后必须先有机械分析")

        // reference 实际变更：清机械分析（连带 canonical readback）。
        store.updateReferenceVideo("/tmp/other.mp4")
        pumpRunLoop()
        XCTAssertNil(model.referenceAnalysis, "reference 实际变更必须清机械分析（挂载 onChange）")

        // mode 实际变更：同样清。
        model.referenceAnalysis = makeReferenceAnalysis()
        pumpRunLoop()
        XCTAssertNotNil(model.referenceAnalysis)
        store.updateMode(.create)
        pumpRunLoop()
        XCTAssertNil(model.referenceAnalysis, "mode 实际变更必须清机械分析（挂载 onChange）")

        // 同值更新不误清。
        store.updateMode(.remake)
        store.updateReferenceVideo("/tmp/other.mp4")
        pumpRunLoop()
        model.referenceAnalysis = makeReferenceAnalysis()
        pumpRunLoop()
        XCTAssertNotNil(model.referenceAnalysis)
        store.updateReferenceVideo("/tmp/other.mp4")
        pumpRunLoop()
        XCTAssertNotNil(model.referenceAnalysis, "同值 reference 更新不得误清")
    }

    /// 泵 run loop 让 SwiftUI 处理 @Published/onChange 更新。
    private func pumpRunLoop() {
        for _ in 0..<3 {
            RunLoop.current.run(until: Date().addingTimeInterval(0.05))
        }
    }

    // MARK: - 工具卡展示模型：不制造 complete

    func testToolActivityRowModelShowsProjectionRunGateAndFootnote() {
        let projection = MontageRunProjection(runID: "run-Abc12345", nextAction: "await_approval:frame_review", approvalGate: "frame_review")
        let activity = ClaudeToolActivity(id: "t1", name: "mcp__montage-engine__montage_create_idea_run", detail: "300 字符预览，不代表完成", state: .succeeded, runProjection: projection)
        let model = ToolActivityRowModel(activity: activity)

        XCTAssertEqual(model.stateTitle, "成功")
        XCTAssertTrue(model.projectionText.contains(ToolActivityRowModel.toolProjectionPrefix), "工具投影必须显式标注 canonical 回读待确认")
        XCTAssertTrue(model.projectionText.contains("run_id run-Abc12345"))
        XCTAssertTrue(model.projectionText.contains("next_action await_approval:frame_review"))
        XCTAssertTrue(model.projectionText.contains("gate frame_review"))
        XCTAssertEqual(model.completionFootnote, ToolActivityRowModel.completionFootnote)
        XCTAssertFalse(model.projectionText.lowercased().contains("complete"), "不得从投影制造 complete")
        XCTAssertFalse(model.projectionText.contains("完成"), "不得从投影制造完成")
    }

    func testToolProjectionIsNeverLabeledCanonicalOrComplete() {
        let projection = MontageRunProjection(runID: "run-Abc12345", nextAction: "await_approval:frame_review", approvalGate: "frame_review")
        let activity = ClaudeToolActivity(id: "t3", name: "mcp__montage-engine__montage_create_idea_run", detail: "300 字符预览", state: .succeeded, runProjection: projection)
        let model = ToolActivityRowModel(activity: activity)

        XCTAssertTrue(model.projectionText.hasPrefix(ToolActivityRowModel.toolProjectionPrefix))
        XCTAssertFalse(model.projectionText.contains("已回读"), "不得把 tool 投影标成 canonical 已回读")
        XCTAssertFalse(model.projectionText.contains("canonical 已确认"))
        XCTAssertFalse(model.projectionText.contains("完成"))
        XCTAssertFalse(model.projectionText.lowercased().contains("complete"))
        // 工具卡只呈现 tool 投影；可信当前状态属于顶部 Store runProjection，
        // 展示模型不持有/不冒充 Store 状态。
        XCTAssertEqual(model.stateTitle, "成功")
    }

    func testToolActivityRowModelNilProjectionWaitsForCanonicalReadback() {
        let activity = ClaudeToolActivity(id: "t2", name: "mcp__montage-engine__montage_capabilities", detail: "", state: .succeeded, runProjection: nil)
        let model = ToolActivityRowModel(activity: activity)
        XCTAssertEqual(model.projectionText, "无可信运行投影/等待 canonical 回读")
        XCTAssertEqual(model.completionFootnote, ToolActivityRowModel.completionFootnote)
        XCTAssertFalse(model.projectionText.lowercased().contains("complete"))
    }

    func testToolActivityRowModelRunningAndFailedNeverFootnoteCompletion() {
        let running = ClaudeToolActivity(id: "r", name: "mcp__montage-engine__montage_inspect_run", detail: "", state: .running, runProjection: nil)
        XCTAssertEqual(ToolActivityRowModel(activity: running).stateTitle, "运行中")
        XCTAssertNil(ToolActivityRowModel(activity: running).completionFootnote, "非 succeeded 不得显示完成脚注")

        let failed = ClaudeToolActivity(id: "f", name: "mcp__montage-engine__montage_inspect_run", detail: "错误", state: .failed, runProjection: nil)
        XCTAssertEqual(ToolActivityRowModel(activity: failed).stateTitle, "失败")
        XCTAssertNil(ToolActivityRowModel(activity: failed).completionFootnote)
    }

    // MARK: - 真实挂载：NewRun 渲染非空白

    /// 离屏渲染 NewRunView（共享 store + 环境注入 AppModel）：必须得到非零
    /// frame 且位图含非透明内容。不触发 Bridge/Claude/Resolve，不做文件 I/O。
    func testNewRunViewMountsAndDrawsWithSharedStore() throws {
        let model = AppModel()
        let store = model.orchestrationStore
        store.updateWorkspaceRoot(workspace)
        store.updateMaterialSource(.database(path: databasePath, expectedSHA256: nil))
        store.updateIdea(idea)

        let hostingView = NSHostingView(rootView: NewRunView(store: store).environmentObject(model))
        let frame = NSRect(x: 0, y: 0, width: 1000, height: 700)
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
        XCTAssertGreaterThan(nonTransparent, 0, "NewRun 必须绘制出非全透明内容（表单/编辑器/按钮）")
    }
}
