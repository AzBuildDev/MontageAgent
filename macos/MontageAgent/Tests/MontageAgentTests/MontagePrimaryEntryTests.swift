import XCTest
@testable import MontageAgent

@MainActor
final class MontagePrimaryEntryTests: XCTestCase {
    private func configuredStore(mode: MontageEntryMode = .hybrid) -> MontageOrchestrationStore {
        let store = MontageOrchestrationStore()
        store.updateWorkspaceRoot("/tmp/montage-primary-entry")
        store.updateMode(mode)
        store.updateProfile(.talkingHead)
        store.updateTargetDuration(27.5)
        store.updateMaterialSource(.database(path: "/tmp/frozen.sqlite", expectedSHA256: String(repeating: "a", count: 64)))
        store.updateIdea("保留我的方向")
        store.updateReferenceVideo("/tmp/reference.mp4")
        store.projectRun(runID: "run-Abc12345", nextAction: "await_approval:intake", approvalGate: "intake")
        return store
    }

    func testShortcutsReuseExistingCreateAndRemakeRoutesOnly() {
        XCTAssertEqual(MontagePrimaryEntry.allCases.map(\.mode), [.create, .remake])
        XCTAssertEqual(MontagePrimaryEntry.allCases.map(\.title), ["按想法剪辑", "复刻参考风格"])
        XCTAssertTrue(MontagePrimaryEntry.reference.guidance.contains("支持"))
    }

    func testSwitchWarningNamesLostSelectionsAndKeepsOriginalArtifacts() {
        let store = configuredStore()
        let before = store.state
        let ideaNotice = MontagePrimaryEntry.idea.changeNotice(for: before)
        let referenceNotice = MontagePrimaryEntry.reference.changeNotice(for: before)
        XCTAssertTrue(ideaNotice?.contains("清除当前参考视频选择") == true)
        XCTAssertTrue(referenceNotice?.contains("清除制作设置中的想法") == true)
        XCTAssertTrue(ideaNotice?.contains("解除当前运行") == true)
        XCTAssertTrue(referenceNotice?.contains("已有项目和成片保留") == true)
        XCTAssertEqual(store.state, before) // Merely displaying the notice cannot mutate.
    }

    func testBothSelectionsPreserveSourceDurationProfileAndUnsentComposerWithoutStartingProvider() {
        for entry in MontagePrimaryEntry.allCases {
            let store = configuredStore()
            let before = store.state
            var starts = 0
            let chat = ClaudeChatModel(runnerProvider: { starts += 1; return nil })
            chat.composerDraft = "尚未发送的完整要求"
            XCTAssertTrue(entry.select(store: store, chat: chat, isBusy: false))
            XCTAssertEqual(store.state.mode, entry.mode)
            XCTAssertEqual(store.state.workspaceRoot, before.workspaceRoot)
            XCTAssertEqual(store.state.materialSource, before.materialSource)
            XCTAssertEqual(store.state.profile, .talkingHead)
            XCTAssertEqual(store.state.targetDurationSeconds, 27.5)
            XCTAssertEqual(store.state.engineHealth, before.engineHealth)
            XCTAssertNil(store.state.runProjection)
            XCTAssertEqual(store.state.idea, entry == .idea ? before.idea : "")
            XCTAssertEqual(store.state.referenceVideoPath, entry == .reference ? before.referenceVideoPath : "")
            XCTAssertEqual(chat.composerDraft, "尚未发送的完整要求")
            XCTAssertFalse(chat.composerDiscussionOnly)
            XCTAssertEqual(starts, 0)
            XCTAssertTrue(chat.messages.isEmpty)
            XCTAssertNil(chat.sessionID)
        }
    }

    func testSameEntryKeepsCurrentRunAndDoesNotAskToDiscardAnything() {
        let store = configuredStore(mode: .create)
        let before = store.state
        let chat = ClaudeChatModel(runnerProvider: { nil })
        XCTAssertNil(MontagePrimaryEntry.idea.changeNotice(for: before))
        XCTAssertTrue(MontagePrimaryEntry.idea.select(store: store, chat: chat, isBusy: false))
        XCTAssertEqual(store.state, before)
    }

    func testBusySelectionDoesNotChangeAnyInputOrComposerPurpose() {
        let store = configuredStore()
        let before = store.state
        let chat = ClaudeChatModel(runnerProvider: { XCTFail("must not start provider"); return nil })
        chat.composerDraft = "保留未发送消息"
        XCTAssertFalse(MontagePrimaryEntry.idea.select(store: store, chat: chat, isBusy: true))
        XCTAssertEqual(store.state, before)
        XCTAssertTrue(chat.composerDiscussionOnly)
        XCTAssertEqual(chat.composerDraft, "保留未发送消息")
    }

    func testActiveChatAlsoBlocksRouteChangeWithoutCancellingTheSession() async {
        final class HoldingRunner: ClaudeSessionRunning {
            let handle: ClaudeRunHandle
            init(_ handle: ClaudeRunHandle) { self.handle = handle }
            func start(prompt: String, montageContextJSON: String, resumeSessionID: String?) throws -> ClaudeRunHandle { handle }
        }
        let store = configuredStore(mode: .create)
        let before = store.state
        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream()
        let runner = HoldingRunner(ClaudeRunHandle(events: stream, cancel: { continuation.finish() }))
        let chat = ClaudeChatModel(runnerProvider: { runner }, contextProvider: { store.snapshot })
        let request = Task { await chat.send("准备计划", discussionOnly: false) }
        for _ in 0..<100 where !chat.isRunning { await Task.yield() }
        XCTAssertTrue(chat.isRunning)
        chat.composerDraft = "下一轮要求"
        XCTAssertFalse(MontagePrimaryEntry.reference.select(store: store, chat: chat, isBusy: false))
        XCTAssertEqual(store.state, before)
        XCTAssertEqual(chat.composerDraft, "下一轮要求")
        XCTAssertTrue(chat.isRunning)
        continuation.finish()
        await request.value
    }
}
