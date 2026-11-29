import XCTest
import Foundation
@testable import MontageAgent

/// ClaudeChatModel 状态回归：全部使用注入的 fake runner（协议 ClaudeSessionRunning），
/// 禁止真实 Claude/进程。覆盖：单 assistant 流消息与增量文本、单 in-flight、
/// 取消与迟到事件丢弃、newConversation 清空、start/进程失败、retry 阶段、
/// 第二轮 --resume 会话 ID、工具活动追踪。
@MainActor
final class ClaudeChatModelTests: XCTestCase {

    // MARK: - fake runner

    private final class FakeRunner: ClaudeSessionRunning {
        struct StartRecord {
            let prompt: String
            let montageContextJSON: String
            let resumeSessionID: String?
        }

        var onStart: ((String, String, String?) throws -> ClaudeRunHandle)?
        private(set) var startCount = 0
        private(set) var records: [StartRecord] = []

        func start(prompt: String, montageContextJSON: String, resumeSessionID: String?) throws -> ClaudeRunHandle {
            startCount += 1
            guard let onStart else { throw ClaudeSessionError.invalidPrompt }
            let handle = try onStart(prompt, montageContextJSON, resumeSessionID)
            records.append(StartRecord(
                prompt: prompt,
                montageContextJSON: montageContextJSON,
                resumeSessionID: resumeSessionID
            ))
            return handle
        }
    }

    /// 构造通过 B1 验证的合法快照（workspace 需绝对路径；无需真实存在）。
    private func makeSnapshot(workspaceRoot: String = "/tmp/montage-ws", idea: String = "测试剪辑") -> MontageContextSnapshot {
        let state = MontageOrchestrationState(
            workspaceRoot: workspaceRoot,
            mode: .create,
            profile: .storyMontage,
            targetDurationSeconds: 30,
            idea: idea,
            materialSource: .inventory(path: "/tmp/montage-media"),
            referenceVideoPath: "",
            runProjection: nil,
            engineHealth: .unknown
        )
        return try! MontageContextSnapshot(state: state)
    }

    private func makeModel(
        runner: FakeRunner,
        snapshot: MontageContextSnapshot? = nil,
        contextEncoder: @escaping (MontageContextSnapshot) throws -> String = { try $0.makeSystemContextJSON() }
    ) -> ClaudeChatModel {
        let snapshot = snapshot ?? makeSnapshot()
        return ClaudeChatModel(
            runnerProvider: { runner },
            contextProvider: { snapshot },
            contextEncoder: contextEncoder
        )
    }

    /// 延迟逐条投递事件后正常结束的 handle（模拟流式输出）。
    private func handleWithDeliveredEvents(_ events: [ClaudeSessionEvent]) -> ClaudeRunHandle {
        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream(bufferingPolicy: .unbounded)
        Task.detached {
            for event in events {
                try? await Task.sleep(for: .milliseconds(5))
                continuation.yield(event)
            }
            continuation.finish()
        }
        return ClaudeRunHandle(events: stream, cancel: {})
    }

    /// 完全受控的 handle：测试自行 yield/finish。
    private func controllableHandle() -> (handle: ClaudeRunHandle, continuation: AsyncThrowingStream<ClaudeSessionEvent, Error>.Continuation) {
        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream(bufferingPolicy: .unbounded)
        return (ClaudeRunHandle(events: stream, cancel: {}), continuation)
    }

    private func waitUntil(timeout: TimeInterval = 5, _ condition: () -> Bool) async {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if condition() { return }
            try? await Task.sleep(for: .milliseconds(20))
        }
        XCTFail("条件未在 \(timeout)s 内满足")
    }

    // MARK: - 基本流式

    func testComposerSurvivesSameWorkspaceViewRebindingWithoutStartingSession() {
        let fake = FakeRunner()
        let model = makeModel(runner: fake)
        model.bindComposer(to: "/tmp/workspace-a")
        model.composerDraft = "尚未发送的复刻修改"
        model.composerDiscussionOnly = false
        model.bindComposer(to: "/tmp/workspace-a")
        XCTAssertEqual(model.composerDraft, "尚未发送的复刻修改")
        XCTAssertFalse(model.composerDiscussionOnly)
        XCTAssertEqual(fake.startCount, 0)
        XCTAssertTrue(model.messages.isEmpty)
        XCTAssertEqual(model.phase, .idle)
    }

    func testComposerWorkspaceChangeAndNewConversationResetWithoutGrantingAuthority() {
        let fake = FakeRunner()
        let model = makeModel(runner: fake)
        model.bindComposer(to: "/tmp/workspace-a")
        model.composerDraft = "A的输入"
        model.composerDiscussionOnly = false
        model.bindComposer(to: "/tmp/workspace-b")
        XCTAssertTrue(model.composerDraft.isEmpty)
        XCTAssertTrue(model.composerDiscussionOnly)
        model.composerDraft = "B的输入"
        model.composerDiscussionOnly = false
        model.newConversation()
        XCTAssertTrue(model.composerDraft.isEmpty)
        XCTAssertTrue(model.composerDiscussionOnly)
        model.bindComposer(to: "/tmp/workspace-b")
        XCTAssertTrue(model.composerDiscussionOnly)
        XCTAssertEqual(fake.startCount, 0)
        XCTAssertNil(model.sessionID)
    }

    func testIncompleteIntakeCanDiscussWithoutPublishingToolSuccess() async throws {
        let fake = FakeRunner()
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot("/tmp/montage-ws")
        let conversation = try MontageConversationContext(state: state)
        let tool = AppModel.MontageEngineTool.serverPrefix + "montage_create_idea_run"
        fake.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([
                .sessionStarted(sessionID: "discussion-1"),
                .textDelta("先聊成片方向"),
                .toolFinished(ClaudeToolActivity(id: "unexpected", name: tool, detail: "", state: .succeeded)),
                .completed,
            ])
        }
        let model = ClaudeChatModel(
            runnerProvider: { fake },
            conversationContextProvider: { conversation }
        )
        var successes: [MontageToolSuccess] = []
        model.onMontageToolSucceeded = { successes.append($0) }
        await model.send("北海道旅行怎么剪？")
        XCTAssertEqual(fake.records.count, 1)
        XCTAssertTrue(ClaudeSessionClient.isConversationContextJSON(fake.records[0].montageContextJSON))
        XCTAssertEqual(model.messages.last?.text, "先聊成片方向")
        XCTAssertTrue(successes.isEmpty, "Discussion must never publish execution/canonical callbacks")
    }

    func testConversationAndEditingSessionsDoNotResumeAcrossAuthorityChange() async throws {
        let fake = FakeRunner()
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot("/tmp/montage-ws")
        let conversation = try MontageConversationContext(state: state)
        var editing = false
        fake.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([.sessionStarted(sessionID: "previous-session"), .completed])
        }
        let model = ClaudeChatModel(
            runnerProvider: { fake },
            contextProvider: { editing ? self.makeSnapshot() : nil },
            conversationContextProvider: { conversation }
        )
        await model.send("先讨论")
        await model.send("继续讨论")
        editing = true
        await model.send("设置已补齐")
        editing = false
        await model.send("又取消了素材")
        XCTAssertEqual(fake.records.count, 4)
        XCTAssertNil(fake.records[0].resumeSessionID)
        XCTAssertEqual(fake.records[1].resumeSessionID, "previous-session")
        XCTAssertNil(fake.records[2].resumeSessionID)
        XCTAssertNil(fake.records[3].resumeSessionID)
    }

    func testEditingEncoderFailureCannotDowngradeToConversation() async throws {
        let fake = FakeRunner()
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot("/tmp/montage-ws")
        let conversation = try MontageConversationContext(state: state)
        let model = ClaudeChatModel(
            runnerProvider: { fake },
            contextProvider: { self.makeSnapshot() },
            contextEncoder: { _ in throw CocoaError(.coderInvalidValue) },
            conversationContextProvider: { conversation }
        )
        await model.send("不能绕过坏的制作上下文")
        XCTAssertEqual(fake.startCount, 0)
        XCTAssertTrue(model.messages.isEmpty)
        XCTAssertEqual(model.phase, .failed(ClaudeChatModel.contextIncompleteMessage))
    }

    func testSendAppendsSingleUserAndAssistantStreamingMessage() async {
        let fake = FakeRunner()
        let handle = handleWithDeliveredEvents([
            .sessionStarted(sessionID: "sess-1"),
            .textDelta("你好"),
            .textDelta("世界"),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)

        await model.send("你好")

        XCTAssertEqual(model.messages.count, 2, "每轮必须恰好一条 user + 一条 assistant")
        XCTAssertEqual(model.messages[0], ChatMessage(id: model.messages[0].id, role: .user, text: "你好", isStreaming: false))
        XCTAssertEqual(model.messages[1].role, .assistant)
        XCTAssertEqual(model.messages[1].text, "你好世界", "文本必须只由 text delta 增量累积")
        XCTAssertFalse(model.messages[1].isStreaming, "完成后流消息必须标记结束")
        XCTAssertEqual(model.sessionID, "sess-1")
        XCTAssertEqual(model.phase, .idle)
        XCTAssertFalse(model.isRunning)
        XCTAssertEqual(fake.startCount, 1)
        XCTAssertEqual(fake.records[0].resumeSessionID, nil, "第一轮不得携带 --resume")
    }

    // MARK: - 单 in-flight

    func testSingleInflightIgnoresConcurrentSend() async {
        let fake = FakeRunner()
        let (handle, continuation) = controllableHandle()
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)

        let first = Task { await model.send("一") }
        await waitUntil { model.phase == .starting }

        await model.send("二")
        XCTAssertEqual(model.messages.filter { $0.role == .user }.map(\.text), ["一"], "在途时第二轮必须被忽略")
        XCTAssertEqual(fake.startCount, 1, "在途时不得启动第二个会话")

        continuation.yield(.completed)
        continuation.finish()
        await first.value
        XCTAssertEqual(model.messages.count, 2)
        XCTAssertEqual(model.phase, .idle)
    }

    // MARK: - 取消 / 迟到事件

    func testCancelStopsStreamingRetiresSessionAndDropsLateEvents() async {
        let fake = FakeRunner()
        let (handle, continuation) = controllableHandle()
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)

        let sendTask = Task { await model.send("早") }
        await waitUntil { model.phase == .starting }
        continuation.yield(.sessionStarted(sessionID: "sess-c"))
        continuation.yield(.textDelta("部分"))
        await waitUntil { model.messages.last?.text == "部分" }

        XCTAssertTrue(model.isRunning)
        model.cancel()
        XCTAssertFalse(model.isRunning)
        XCTAssertEqual(model.phase, .idle)
        XCTAssertEqual(model.messages.last?.isStreaming, false, "取消后流消息必须结束")
        XCTAssertNil(model.sessionID, "中断的会话不得恢复旧执行或批准")
        XCTAssertEqual(model.stopReason, .cancelled)
        XCTAssertTrue(model.statusText.contains("已取消"))

        // 迟到事件不得串入新状态
        continuation.yield(.textDelta("迟到"))
        continuation.finish()
        await sendTask.value
        XCTAssertFalse(model.messages.contains { $0.text == "迟到" }, "迟到事件必须被代数校验丢弃")
        XCTAssertEqual(model.messages.last?.text, "部分")
    }

    // MARK: - newConversation

    func testCancelEndsOnlyUnresolvedActivitiesAndRejectsLateSuccessDuringNextTurn() async {
        let fake = FakeRunner()
        let first = controllableHandle()
        let second = controllableHandle()
        var handles = [first.handle, second.handle]
        fake.onStart = { _, _, _ in handles.removeFirst() }
        let model = makeModel(runner: fake)
        let tool = AppModel.MontageEngineTool.serverPrefix + "montage_capabilities"
        var successCount = 0
        model.onMontageToolSucceeded = { _ in successCount += 1 }
        let oldTask = Task { await model.send("第一轮") }
        await waitUntil { model.isRunning }
        first.continuation.yield(.toolStarted(ClaudeToolActivity(id: "unknown", name: tool,
                                                              detail: "原始请求保留", state: .running)))
        first.continuation.yield(.toolFinished(ClaudeToolActivity(id: "done", name: tool,
                                                               detail: "既有成功", state: .succeeded)))
        first.continuation.yield(.toolFinished(ClaudeToolActivity(id: "failed", name: tool,
                                                               detail: "既有失败", state: .failed)))
        await waitUntil { model.toolActivities.count == 3 }
        model.cancel()
        XCTAssertEqual(model.toolActivities.map(\.state), [.interrupted, .succeeded, .failed])
        XCTAssertEqual(model.toolActivities[0].detail, "原始请求保留")
        XCTAssertEqual(successCount, 1)

        let newTask = Task { await model.send("第二轮") }
        await waitUntil { fake.startCount == 2 }
        second.continuation.yield(.toolStarted(ClaudeToolActivity(id: "new", name: tool,
                                                               detail: "", state: .running)))
        await waitUntil { model.toolActivities.count == 4 }
        first.continuation.yield(.toolFinished(ClaudeToolActivity(id: "unknown", name: tool,
                                                               detail: "迟到成功", state: .succeeded)))
        first.continuation.finish()
        await oldTask.value
        XCTAssertEqual(model.toolActivities[0].state, .interrupted)
        XCTAssertEqual(model.toolActivities.last?.state, .running)
        XCTAssertTrue(model.isRunning, "旧轮终止不能结束新轮")
        XCTAssertEqual(successCount, 1, "迟到结果不能触发 canonical 成功回读")
        second.continuation.yield(.toolFinished(ClaudeToolActivity(id: "new", name: tool,
                                                                detail: "新轮成功", state: .succeeded)))
        second.continuation.finish()
        await newTask.value
        XCTAssertEqual(model.toolActivities.map(\.state), [.interrupted, .succeeded, .failed, .succeeded])
        XCTAssertEqual(successCount, 2)
    }

    func testStreamEndingWithoutToolResultDoesNotLeaveActivityRunning() async {
        for failure in [false, true] {
            let fake = FakeRunner()
            let controlled = controllableHandle()
            fake.onStart = { _, _, _ in controlled.handle }
            let model = makeModel(runner: fake)
            let task = Task { await model.send("等待工具结果") }
            await waitUntil { model.isRunning }
            controlled.continuation.yield(.toolStarted(ClaudeToolActivity(id: "pending", name: "local-tool",
                                                                        detail: "", state: .running)))
            await waitUntil { model.toolActivities.count == 1 }
            if failure {
                controlled.continuation.finish(throwing: ClaudeSessionError.processFailed("进程中止"))
            } else {
                controlled.continuation.yield(.completed)
                controlled.continuation.finish()
            }
            await task.value
            XCTAssertEqual(model.toolActivities.first?.state, .interrupted)
            XCTAssertFalse(model.isRunning)
            XCTAssertEqual(model.phase, failure ? .failed("进程中止") : .idle)
        }
    }

    func testNewConversationClearsStateAndSessionID() async {
        let fake = FakeRunner()
        let handle = handleWithDeliveredEvents([
            .sessionStarted(sessionID: "sess-x"),
            .diagnostic("忽略无法解析的 NDJSON 行"),
            .toolStarted(ClaudeToolActivity(id: "t1", name: "Bash", detail: "", state: .running)),
            .toolFinished(ClaudeToolActivity(id: "t1", name: "Bash", detail: "ok", state: .succeeded)),
            .textDelta("完成"),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)

        await model.send("x")
        XCTAssertEqual(model.sessionID, "sess-x")
        XCTAssertFalse(model.toolActivities.isEmpty)
        XCTAssertFalse(model.diagnostics.isEmpty, "diagnostic 事件必须在模型中可见")

        model.newConversation()
        XCTAssertTrue(model.messages.isEmpty)
        XCTAssertTrue(model.toolActivities.isEmpty)
        XCTAssertTrue(model.diagnostics.isEmpty, "newConversation 必须清除 diagnostics")
        XCTAssertNil(model.sessionID, "newConversation 必须清除 sessionID")
        XCTAssertEqual(model.phase, .idle)

        // 在途时 newConversation 也清空并取消旧会话
        let (liveHandle, continuation) = controllableHandle()
        fake.onStart = { _, _, _ in liveHandle }
        let running = Task { await model.send("进行中") }
        await waitUntil { model.phase == .starting }
        model.newConversation()
        XCTAssertTrue(model.messages.isEmpty)
        continuation.finish()
        await running.value
        XCTAssertTrue(model.messages.isEmpty, "旧会话剩余事件不得复活被清空的状态")
    }

    // MARK: - 失败

    func testFailedPromptRestoresDiscussionDraftWithoutReplayOrHistoryChange() async {
        let fake = FakeRunner()
        let (handle, stream) = controllableHandle()
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)
        model.bindComposer(to: "/tmp/montage-ws")
        model.composerDiscussionOnly = false
        let task = Task { await model.send("生成时间线", expectedWorkspaceRoot: "/tmp/montage-ws") }
        await waitUntil { model.isRunning }
        stream.yield(.textDelta("已有部分回答"))
        await waitUntil { model.messages.last?.text == "已有部分回答" }
        stream.finish(throwing: ClaudeSessionError.processFailed("connection lost"))
        await task.value
        let history = model.messages
        let activities = model.toolActivities
        XCTAssertTrue(model.restoreFailedPrompt(workspaceRoot: "/tmp/montage-ws"))
        XCTAssertEqual(model.composerDraft, "生成时间线")
        XCTAssertTrue(model.composerDiscussionOnly)
        XCTAssertEqual(model.messages, history)
        XCTAssertEqual(model.toolActivities, activities)
        XCTAssertEqual(fake.startCount, 1)
        XCTAssertFalse(model.restoreFailedPrompt(workspaceRoot: "/tmp/montage-ws"))
        model.composerDraft = "我正在修改的指令"
        XCTAssertFalse(model.restoreFailedPrompt(workspaceRoot: "/tmp/montage-ws"))
        XCTAssertEqual(model.composerDraft, "我正在修改的指令")
    }

    func testStartFailureCanRecoverButNewConversationClearsErrorAndRequest() async {
        let fake = FakeRunner()
        fake.onStart = { _, _, _ in throw ClaudeSessionError.invalidExecutable("/missing") }
        let model = makeModel(runner: fake)
        model.bindComposer(to: "/tmp/montage-ws")
        await model.send("保留这条请求")
        XCTAssertTrue(model.messages.isEmpty)
        XCTAssertTrue(model.canRestoreFailedPrompt(workspaceRoot: "/tmp/montage-ws"))
        model.newConversation()
        XCTAssertEqual(model.phase, .idle)
        XCTAssertFalse(model.hasFailed)
        XCTAssertFalse(model.canRestoreFailedPrompt(workspaceRoot: "/tmp/montage-ws"))
        XCTAssertEqual(fake.startCount, 1)
    }

    func testRecoveredEditingRequestStartsDiscussionWithoutOldSessionOrToolCallback() async throws {
        let fake = FakeRunner()
        let (handle, stream) = controllableHandle()
        fake.onStart = { _, _, _ in handle }
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot("/tmp/montage-ws")
        let discussion = try MontageConversationContext(state: state)
        let model = ClaudeChatModel(runnerProvider: { fake }, contextProvider: { self.makeSnapshot() },
                                    conversationContextProvider: { discussion })
        model.bindComposer(to: "/tmp/montage-ws")
        var callbacks: [MontageToolSuccess] = []
        model.onMontageToolSucceeded = { callbacks.append($0) }
        let task = Task { await model.send("执行模式请求") }
        await waitUntil { model.isRunning }
        stream.yield(.sessionStarted(sessionID: "old-execution-session"))
        await waitUntil { model.sessionID != nil }
        stream.finish(throwing: ClaudeSessionError.processFailed("lost connection"))
        await task.value
        XCTAssertTrue(model.restoreFailedPrompt(workspaceRoot: "/tmp/montage-ws"))
        fake.onStart = { _, _, _ in self.handleWithDeliveredEvents([
            .toolFinished(ClaudeToolActivity(id: "forbidden", name: "mcp__montage-engine__montage_create_idea_run", detail: "untrusted event", state: .succeeded)),
            .textDelta("仅讨论恢复方案"), .completed]) }
        await model.send(model.composerDraft, discussionOnly: model.composerDiscussionOnly)
        XCTAssertEqual(fake.records.count, 2)
        XCTAssertNil(fake.records.last?.resumeSessionID)
        XCTAssertTrue(ClaudeSessionClient.isConversationContextJSON(try XCTUnwrap(fake.records.last?.montageContextJSON)))
        XCTAssertTrue(callbacks.isEmpty)
    }

    func testFailedPromptCannotCrossWorkspaceOrResurrectAfterSwitchBack() async {
        let fake = FakeRunner()
        fake.onStart = { _, _, _ in throw ClaudeSessionError.invalidPrompt }
        let model = makeModel(runner: fake)
        model.bindComposer(to: "/tmp/montage-ws")
        await model.send("A 的请求")
        XCTAssertFalse(model.restoreFailedPrompt(workspaceRoot: "/tmp/another-workspace"))
        model.bindComposer(to: "/tmp/another-workspace")
        model.bindComposer(to: "/tmp/montage-ws")
        XCTAssertFalse(model.restoreFailedPrompt(workspaceRoot: "/tmp/montage-ws"))
    }

    func testQueuedSendRejectsWorkspaceChangeBeforeRunnerStart() async {
        let fake = FakeRunner()
        let model = makeModel(runner: fake, snapshot: makeSnapshot(workspaceRoot: "/tmp/B"))
        model.bindComposer(to: "/tmp/A")
        await model.send("A 请求", expectedWorkspaceRoot: "/tmp/A")
        XCTAssertEqual(fake.startCount, 0)
        XCTAssertEqual(model.phase, .failed("工作区已变化，请重新输入指令"))
        XCTAssertFalse(model.restoreFailedPrompt(workspaceRoot: "/tmp/A"))
        model.bindComposer(to: "/tmp/B")
        await model.send("A 请求", expectedWorkspaceRoot: "/tmp/A")
        XCTAssertEqual(fake.startCount, 0)
        XCTAssertFalse(model.restoreFailedPrompt(workspaceRoot: "/tmp/B"))
    }

    func testRecoveryIsUnavailableWhileRunningAndAfterCancel() async {
        let fake = FakeRunner()
        let (handle, stream) = controllableHandle()
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)
        model.bindComposer(to: "/tmp/montage-ws")
        let task = Task { await model.send("进行中") }
        await waitUntil { model.isRunning }
        XCTAssertFalse(model.restoreFailedPrompt(workspaceRoot: "/tmp/montage-ws"))
        model.cancel()
        stream.finish()
        await task.value
        XCTAssertFalse(model.restoreFailedPrompt(workspaceRoot: "/tmp/montage-ws"))
    }

    func testStartFailureSetsFailedPhase() async {
        let fake = FakeRunner()
        fake.onStart = { _, _, _ in throw ClaudeSessionError.invalidExecutable("/opt/homebrew/bin/claude") }
        let model = makeModel(runner: fake)

        await model.send("x")

        XCTAssertTrue(model.messages.isEmpty, "start 抛错不得改动消息历史（无 user、无 assistant 气泡）")
        XCTAssertEqual(fake.startCount, 1, "start 抛错前 runner 仍被调用一次")
        XCTAssertEqual(model.phase, .failed("Claude 可执行文件不可用：/opt/homebrew/bin/claude"))
        XCTAssertFalse(model.isRunning)
        XCTAssertNil(model.sessionID)
    }

    func testProcessFailureSetsFailedPhase() async {
        let fake = FakeRunner()
        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream(bufferingPolicy: .unbounded)
        continuation.finish(throwing: ClaudeSessionError.processFailed("Claude 退出码 1：oops"))
        fake.onStart = { _, _, _ in ClaudeRunHandle(events: stream, cancel: {}) }
        let model = makeModel(runner: fake)

        await model.send("x")

        XCTAssertEqual(model.phase, .failed("Claude 退出码 1：oops"))
        XCTAssertEqual(model.messages.map(\.role), [.user], "失败不得留下空 assistant 气泡")
        XCTAssertFalse(model.isRunning)
    }

    func testFailureWithPartialTextKeepsAssistantBubbleAndEndsStreaming() async {
        let fake = FakeRunner()
        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream(bufferingPolicy: .unbounded)
        fake.onStart = { _, _, _ in ClaudeRunHandle(events: stream, cancel: {}) }
        let model = makeModel(runner: fake)

        let sendTask = Task { await model.send("x") }
        await waitUntil { model.messages.contains { $0.role == .assistant } }
        continuation.yield(.textDelta("部分"))
        await waitUntil { model.messages.last?.text == "部分" }
        continuation.finish(throwing: ClaudeSessionError.processFailed("Claude 退出码 1：oops"))
        await sendTask.value

        XCTAssertEqual(model.phase, .failed("Claude 退出码 1：oops"))
        XCTAssertEqual(model.messages.last?.role, .assistant, "已有部分文本的失败消息必须保留")
        XCTAssertEqual(model.messages.last?.text, "部分")
        XCTAssertEqual(model.messages.last?.isStreaming, false, "失败后流消息必须结束")
        XCTAssertFalse(model.isRunning)
    }

    func testDiagnosticsVisibleInModel() async {
        let fake = FakeRunner()
        let handle = handleWithDeliveredEvents([
            .diagnostic("忽略无法解析的 NDJSON 行"),
            .diagnostic("未知输出类型：weird"),
            .textDelta("你好"),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)

        await model.send("x")

        XCTAssertEqual(model.diagnostics, ["忽略无法解析的 NDJSON 行", "未知输出类型：weird"])
        XCTAssertEqual(model.phase, .idle, "良性 diagnostic 不影响主流程")
    }

    func testCleanEOFWithoutCompletionIsFailureAndPreservesPartialText() async {
        let fake = FakeRunner()
        fake.onStart = { _, _, _ in self.handleWithDeliveredEvents([.textDelta("部分回复")]) }
        let model = makeModel(runner: fake)
        await model.send("x")
        guard case .failed = model.phase else { return XCTFail("truncated EOF must fail") }
        XCTAssertEqual(model.messages.last?.text, "部分回复")
        XCTAssertEqual(model.messages.last?.isStreaming, false)
        XCTAssertNil(model.pendingProposal)
        XCTAssertFalse(model.isRunning)
    }

    func testTerminalErrorWithCleanEOFStillFailsWithoutEmptyBubble() async {
        let fake = FakeRunner()
        fake.onStart = { _, _, _ in self.handleWithDeliveredEvents([.terminalError("请求中断"), .completed]) }
        let model = makeModel(runner: fake)
        await model.send("x")
        guard case .failed = model.phase else { return XCTFail("terminal error must prevail") }
        XCTAssertEqual(model.messages.map(\.role), [.user])
        XCTAssertNil(model.pendingProposal)
        XCTAssertFalse(model.isRunning)
    }

    func testTerminalErrorVisibleAndLeavesNoEmptyBubble() async {
        let fake = FakeRunner()
        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream(bufferingPolicy: .unbounded)
        fake.onStart = { _, _, _ in ClaudeRunHandle(events: stream, cancel: {}) }
        let model = makeModel(runner: fake)

        let sendTask = Task { await model.send("x") }
        await waitUntil { model.messages.contains { $0.role == .assistant } }
        continuation.yield(.terminalError("工具执行失败"))
        continuation.finish(throwing: ClaudeSessionError.processFailed("Claude 报告错误：工具执行失败"))
        await sendTask.value

        XCTAssertEqual(model.diagnostics.first, "工具执行失败", "terminal error 必须在 diagnostics 中可见")
        XCTAssertEqual(model.diagnostics.last, ClaudeRequestStopReason.recoveryNotice)
        XCTAssertEqual(model.phase, .failed("Claude 报告错误：工具执行失败"))
        XCTAssertEqual(model.messages.map(\.role), [.user], "终态错误不得留下空 assistant 气泡")
        XCTAssertFalse(model.isRunning)
    }

    // MARK: - retry 阶段

    func testRetryPhaseVisibleThenRecoversOnNextEvent() async {
        let fake = FakeRunner()
        let (handle, continuation) = controllableHandle()
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)

        let sendTask = Task { await model.send("x") }
        await waitUntil { model.phase == .starting }

        continuation.yield(.retry(attempt: 2, maxAttempts: 5))
        await waitUntil {
            if case .retrying(2, 5) = model.phase { return true }
            return false
        }
        XCTAssertEqual(model.statusText, "网络重试 2/5…")
        XCTAssertTrue(model.isRunning, "重试期间仍视为在途")

        continuation.yield(.textDelta("恢复"))
        continuation.yield(.completed)
        continuation.finish()
        await sendTask.value
        XCTAssertEqual(model.phase, .idle)
        XCTAssertEqual(model.messages.last?.text, "恢复")
    }

    // MARK: - 第二轮 --resume

    func testSecondSendUsesResumeSessionID() async {
        let fake = FakeRunner()
        let handle1 = handleWithDeliveredEvents([.sessionStarted(sessionID: "sess-r"), .completed])
        let handle2 = handleWithDeliveredEvents([.sessionStarted(sessionID: "sess-r"), .textDelta("回"), .completed])
        let handles = [handle1, handle2]
        var index = 0
        fake.onStart = { _, _, _ in
            defer { index += 1 }
            return handles[index]
        }
        let model = makeModel(runner: fake)

        await model.send("第一轮")
        await model.send("第二轮")

        XCTAssertEqual(fake.records.count, 2)
        XCTAssertNil(fake.records[0].resumeSessionID)
        XCTAssertEqual(fake.records[1].resumeSessionID, "sess-r", "第二轮必须携带内存中的 sessionID 恢复")
        XCTAssertEqual(model.sessionID, "sess-r")
    }

    // MARK: - 工具活动

    func testToolActivitiesTrackedAndUpgraded() async {
        let fake = FakeRunner()
        let handle = handleWithDeliveredEvents([
            .toolStarted(ClaudeToolActivity(id: "t1", name: "Bash", detail: "", state: .running)),
            .toolStarted(ClaudeToolActivity(id: "t2", name: "Read", detail: "", state: .running)),
            .toolFinished(ClaudeToolActivity(id: "t1", name: "Bash", detail: "ok", state: .succeeded)),
            .toolFinished(ClaudeToolActivity(id: "t2", name: "Read", detail: "boom", state: .failed)),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)

        await model.send("x")

        XCTAssertEqual(model.toolActivities, [
            ClaudeToolActivity(id: "t1", name: "Bash", detail: "ok", state: .succeeded),
            ClaudeToolActivity(id: "t2", name: "Read", detail: "boom", state: .failed),
        ])
    }

    // MARK: - 空文本与失败后重发

    func testEmptyTextIgnoredAndFailureAllowsRetry() async {
        let fake = FakeRunner()
        fake.onStart = { _, _, _ in throw ClaudeSessionError.emptyPrompt }
        let model = makeModel(runner: fake)

        await model.send("   ")
        XCTAssertTrue(model.messages.isEmpty)
        XCTAssertEqual(fake.startCount, 0)

        await model.send("x")
        XCTAssertTrue(model.messages.isEmpty, "start 失败不得改动消息历史")
        XCTAssertEqual(model.phase, .failed("提示词为空"))

        let handle = handleWithDeliveredEvents([.completed])
        fake.onStart = { _, _, _ in handle }
        await model.send("重试")
        XCTAssertEqual(model.phase, .idle)
        XCTAssertEqual(model.messages.filter { $0.role == .user }.map(\.text), ["重试"], "失败轮不进入历史，只有成功轮出现")
    }

    // MARK: - context 与用户 prompt 分离

    func testPromptAndContextSeparatedAndMessageBubbleShowsOnlyUserText() async {
        let fake = FakeRunner()
        let handle = handleWithDeliveredEvents([.completed])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)

        await model.send("帮我剪辑这段素材")

        XCTAssertEqual(fake.startCount, 1)
        XCTAssertEqual(fake.records[0].prompt, "帮我剪辑这段素材", "runner 收到的 prompt 必须是纯用户文本")
        XCTAssertFalse(fake.records[0].prompt.contains("montage_orchestration_context"), "context JSON 不得拼进用户 prompt")
        XCTAssertTrue(fake.records[0].montageContextJSON.contains("\"kind\":\"montage_orchestration_context\""), "context 必须经独立参数传入")
        XCTAssertTrue(fake.records[0].montageContextJSON.contains("\"schema_version\":1"))
        XCTAssertEqual(model.messages[0].text, "帮我剪辑这段素材", "消息气泡只显示原用户文本")
        XCTAssertFalse(model.messages[0].text.contains("montage"), "气泡不得出现 context 内容")
    }

    func testNilSnapshotFailsClosedWithoutRunnerStartAndLeaksNothing() async {
        let fake = FakeRunner()
        let model = ClaudeChatModel(runnerProvider: { fake }, contextProvider: { nil })

        await model.send("x")

        XCTAssertEqual(fake.startCount, 0, "上下文缺失不得启动 runner")
        XCTAssertEqual(model.phase, .failed(ClaudeChatModel.contextIncompleteMessage))
        XCTAssertEqual(model.statusText, "失败：制作上下文不完整")
        XCTAssertTrue(model.messages.isEmpty, "fail-closed 不得改动消息历史（无 user、无空 assistant 气泡）")
        XCTAssertTrue(model.diagnostics.isEmpty, "不得把上下文字段写入 diagnostics")
        XCTAssertNil(model.sessionID)
    }

    func testContextEncodeFailureFailsClosedWithoutHistoryChange() async {
        let fake = FakeRunner()
        let model = makeModel(runner: fake, contextEncoder: { _ in throw CocoaError(.coderInvalidValue) })

        await model.send("x")

        XCTAssertEqual(fake.startCount, 0, "编码失败不得启动 runner")
        XCTAssertEqual(model.phase, .failed(ClaudeChatModel.contextIncompleteMessage))
        XCTAssertTrue(model.messages.isEmpty, "编码失败不得改动消息历史")
        XCTAssertNil(model.sessionID)
    }

    func testRunnerUnavailableFailsClosedWithoutHistoryChange() async {
        let model = ClaudeChatModel(
            runnerProvider: { nil },
            contextProvider: { [snapshot = makeSnapshot()] in snapshot }
        )

        await model.send("x")

        XCTAssertEqual(model.phase, .failed(ClaudeChatModel.runnerUnavailableMessage))
        XCTAssertTrue(model.messages.isEmpty, "runner 缺失不得改动消息历史")
        XCTAssertNil(model.sessionID)
    }

    // MARK: - 每轮新 context + resume + workspace 绑定

    func testEachRoundFetchesFreshContextAndResumeUsesNewJSON() async {
        let fake = FakeRunner()
        let handle1 = handleWithDeliveredEvents([.sessionStarted(sessionID: "sess-r"), .completed])
        let handle2 = handleWithDeliveredEvents([.sessionStarted(sessionID: "sess-r"), .completed])
        let handles = [handle1, handle2]
        var index = 0
        fake.onStart = { _, _, _ in
            defer { index += 1 }
            return handles[index]
        }
        let snapshots = [makeSnapshot(idea: "第一轮想法"), makeSnapshot(idea: "第二轮想法")]
        var snapshotIndex = 0
        let model = ClaudeChatModel(
            runnerProvider: { fake },
            contextProvider: { defer { snapshotIndex += 1 }; return snapshots[snapshotIndex] }
        )

        await model.send("第一轮")
        await model.send("第二轮")

        XCTAssertEqual(fake.records.count, 2)
        XCTAssertTrue(fake.records[0].montageContextJSON.contains("第一轮想法"))
        XCTAssertTrue(fake.records[1].montageContextJSON.contains("第二轮想法"), "第二轮必须取新快照")
        XCTAssertFalse(fake.records[1].montageContextJSON.contains("第一轮想法"), "不得复用旧 JSON")
        XCTAssertNil(fake.records[0].resumeSessionID)
        XCTAssertEqual(fake.records[1].resumeSessionID, "sess-r", "同 workspace 第二轮必须 resume")
        XCTAssertEqual(model.sessionID, "sess-r")
    }

    func testWorkspaceChangeDropsResumeAndSessionBinding() async {
        let fake = FakeRunner()
        let handle1 = handleWithDeliveredEvents([.sessionStarted(sessionID: "sess-a"), .completed])
        let handle2 = handleWithDeliveredEvents([.sessionStarted(sessionID: "sess-b"), .completed])
        let handles = [handle1, handle2]
        var index = 0
        fake.onStart = { _, _, _ in
            defer { index += 1 }
            return handles[index]
        }
        let snapshots = [makeSnapshot(workspaceRoot: "/tmp/ws-a"), makeSnapshot(workspaceRoot: "/tmp/ws-b")]
        var snapshotIndex = 0
        let model = ClaudeChatModel(
            runnerProvider: { fake },
            contextProvider: { defer { snapshotIndex += 1 }; return snapshots[snapshotIndex] }
        )

        await model.send("第一轮")
        XCTAssertEqual(model.sessionID, "sess-a")
        await model.send("第二轮")

        XCTAssertEqual(fake.records.count, 2)
        XCTAssertEqual(fake.records[1].resumeSessionID, nil, "跨 workspace 绝不复用旧 --resume")
        XCTAssertEqual(model.sessionID, "sess-b", "新 workspace 必须明确为新会话（新 init 的 sessionID）")
    }

    // MARK: - 成功引擎工具回调

    func testBuildPhase18AHandoffSuccessForwardsOnlyMinimalProjectionOnce() async {
        let fake = FakeRunner()
        let toolName = ClaudeNDJSONStreamParser.phase18ABuildHandoffToolName
        let handoffProjection = Phase18ALiveHandoffProjection(
            runID: "run-phase18a-chat",
            manifestSHA256: String(repeating: "a", count: 64),
            resolveExecutionRequestSHA256: String(repeating: "b", count: 64)
        )
        let handle = handleWithDeliveredEvents([
            .toolFinished(ClaudeToolActivity(
                id: "toolu-handoff",
                name: toolName,
                detail: "truncated preview",
                state: .succeeded,
                phase18ALiveHandoffProjection: handoffProjection
            )),
            .toolFinished(ClaudeToolActivity(
                id: "toolu-handoff",
                name: toolName,
                detail: "duplicate",
                state: .succeeded,
                phase18ALiveHandoffProjection: handoffProjection
            )),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)
        var fired: [MontageToolSuccess] = []
        model.onMontageToolSucceeded = { fired.append($0) }

        await model.send("build")

        XCTAssertEqual(fired, [MontageToolSuccess(
            toolName: toolName,
            projection: nil,
            phase18ALiveHandoffProjection: handoffProjection
        )])
    }

    func testBuildPhase18ABootstrapSuccessForwardsOnlyMinimalProjectionOnce() async {
        let fake = FakeRunner()
        let toolName = ClaudeNDJSONStreamParser.phase18ABuildBootstrapHandoffToolName
        let handoffProjection = Phase18ABootstrapHandoffProjection(
            runID: "run-phase18a-bootstrap-chat",
            manifestSHA256: String(repeating: "a", count: 64),
            planID: "plan-bootstrap-chat"
        )
        let handle = handleWithDeliveredEvents([
            .toolFinished(ClaudeToolActivity(
                id: "toolu-bootstrap-handoff",
                name: toolName,
                detail: "truncated preview",
                state: .succeeded,
                phase18ABootstrapHandoffProjection: handoffProjection
            )),
            .toolFinished(ClaudeToolActivity(
                id: "toolu-bootstrap-handoff",
                name: toolName,
                detail: "duplicate",
                state: .succeeded,
                phase18ABootstrapHandoffProjection: handoffProjection
            )),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)
        var fired: [MontageToolSuccess] = []
        model.onMontageToolSucceeded = { fired.append($0) }

        await model.send("build bootstrap")

        XCTAssertEqual(fired, [MontageToolSuccess(
            toolName: toolName,
            projection: nil,
            phase18ABootstrapHandoffProjection: handoffProjection
        )])
    }

    func testMontageToolSucceededCallbackFiresPerClosedSetToolEvenWithoutProjection() async {
        let fake = FakeRunner()
        let prefix = AppModel.MontageEngineTool.serverPrefix
        let projection = MontageRunProjection(runID: "run-aaa111", nextAction: "await_approval:export", approvalGate: "export")
        let fakeProjection = MontageRunProjection(runID: "run-fake999", nextAction: "await_approval:fake", approvalGate: "fake")
        let handle = handleWithDeliveredEvents([
            // 真实闭集工具：capabilities/list 无投影也必须各回调 1 次
            .toolFinished(ClaudeToolActivity(id: "t1", name: prefix + "montage_capabilities", detail: "ok", state: .succeeded)),
            .toolFinished(ClaudeToolActivity(id: "t2", name: prefix + "montage_list_runs", detail: "ok", state: .succeeded)),
            // 真实 run 工具：带合法投影回调 1 次
            .toolFinished(ClaudeToolActivity(id: "t3", name: prefix + "montage_create_idea_run", detail: "ok", state: .succeeded, runProjection: projection)),
            // 真实 commit 工具：无投影（artifact receipt，不创建 run）也必须回调 1 次
            .toolFinished(ClaudeToolActivity(id: "t9", name: prefix + "montage_commit_reference_frame_review", detail: "ok", state: .succeeded)),
            // 同前缀伪工具（不在精确闭集内）：带合法伪投影也 0
            .toolFinished(ClaudeToolActivity(id: "t4", name: prefix + "montage_capabilities_extra", detail: "ok", state: .succeeded, runProjection: fakeProjection)),
            .toolFinished(ClaudeToolActivity(id: "t5", name: prefix + "run", detail: "ok", state: .succeeded, runProjection: fakeProjection)),
            .toolFinished(ClaudeToolActivity(id: "t10", name: prefix + "montage_commit_reference_frame_review_extra", detail: "ok", state: .succeeded, runProjection: fakeProjection)),
            .toolFinished(ClaudeToolActivity(id: "t11", name: prefix + "montage_commit_reference_frame", detail: "ok", state: .succeeded, runProjection: fakeProjection)),
            // 失败闭集工具不触发
            .toolFinished(ClaudeToolActivity(id: "t6", name: prefix + "montage_create_idea_run", detail: "boom", state: .failed, runProjection: projection)),
            .toolFinished(ClaudeToolActivity(id: "t12", name: prefix + "montage_commit_reference_frame_review", detail: "boom", state: .failed)),
            // Resolve 工具（非 engine 前缀）不触发
            .toolFinished(ClaudeToolActivity(id: "t7", name: "mcp__davinci-resolve-pro__open", detail: "ok", state: .succeeded)),
            // 未知工具不触发
            .toolFinished(ClaudeToolActivity(id: "t8", name: "Bash", detail: "ok", state: .succeeded)),
            // 重复 tool_result（同 id）不得再次触发
            .toolFinished(ClaudeToolActivity(id: "t3", name: prefix + "montage_create_idea_run", detail: "ok", state: .succeeded, runProjection: projection)),
            .toolFinished(ClaudeToolActivity(id: "t9", name: prefix + "montage_commit_reference_frame_review", detail: "ok", state: .succeeded)),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)
        var fired: [MontageToolSuccess] = []
        model.onMontageToolSucceeded = { fired.append($0) }

        await model.send("x")

        XCTAssertEqual(fired, [
            MontageToolSuccess(toolName: prefix + "montage_capabilities", projection: nil),
            MontageToolSuccess(toolName: prefix + "montage_list_runs", projection: nil),
            MontageToolSuccess(toolName: prefix + "montage_create_idea_run", projection: projection),
            MontageToolSuccess(toolName: prefix + "montage_commit_reference_frame_review", projection: nil),
        ], "闭集成功工具各回调恰好一次（无投影的 capabilities/list/commit 也必须回调）；失败/重复/Resolve/同前缀伪工具均 0")

        // newConversation 清 dedupe：同 id 再次成功可重新触发
        let handle2 = handleWithDeliveredEvents([
            .toolFinished(ClaudeToolActivity(id: "t3", name: prefix + "montage_create_idea_run", detail: "ok", state: .succeeded, runProjection: projection)),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle2 }
        model.newConversation()
        await model.send("y")
        XCTAssertEqual(fired.count, 5, "newConversation 必须清 dedupe，同 id 可再次回调")
        XCTAssertEqual(fired.last?.toolName, prefix + "montage_create_idea_run")
    }

    /// 成功闭集工具必须把 activity.referenceReviewProjection 一并转发（每
    /// tool_use id 恰好一次）；失败/重复/同前缀伪工具即使携带审片投影也 0。
    func testMontageToolSucceededForwardsReferenceReviewProjectionOncePerToolUse() async {
        let fake = FakeRunner()
        let prefix = AppModel.MontageEngineTool.serverPrefix
        let reviewProjection = ReferenceReviewProjection(
            mechanicalAnalysisPath: "/w/runs/.reference-analysis/analysis-1/reference_mechanical_analysis.json",
            mechanicalAnalysisSHA256: String(repeating: "b", count: 64),
            referenceFrameReviewPath: "/w/runs/.reference-analysis/analysis-1/reference_frame_review.json",
            referenceFrameReviewSHA256: String(repeating: "c", count: 64),
            qualitySidecarPath: "/w/runs/.reference-analysis/analysis-1/reference_quality_sidecar.json",
            qualitySidecarSHA256: String(repeating: "d", count: 64),
            referenceFileSHA256: String(repeating: "a", count: 64),
            status: "verified",
            understandingStatus: "visual_reviewed_strict",
            nextAction: "reference_run_ready",
            audioStatus: "audio_not_reviewed",
            reviewer: "agent_visual_review",
            shotCount: 2,
            frameCount: 5
        )
        let commitTool = prefix + "montage_commit_reference_frame_review"
        let handle = handleWithDeliveredEvents([
            .toolFinished(ClaudeToolActivity(id: "t1", name: commitTool, detail: "ok", state: .succeeded, referenceReviewProjection: reviewProjection)),
            .toolFinished(ClaudeToolActivity(id: "t2", name: prefix + "montage_capabilities", detail: "ok", state: .succeeded, referenceReviewProjection: reviewProjection)),
            .toolFinished(ClaudeToolActivity(id: "t3", name: commitTool, detail: "boom", state: .failed, referenceReviewProjection: reviewProjection)),
            .toolFinished(ClaudeToolActivity(id: "t4", name: commitTool + "_extra", detail: "ok", state: .succeeded, referenceReviewProjection: reviewProjection)),
            // 重复 tool_result（同 id t1）不得再次触发。
            .toolFinished(ClaudeToolActivity(id: "t1", name: commitTool, detail: "ok", state: .succeeded, referenceReviewProjection: reviewProjection)),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)
        var fired: [MontageToolSuccess] = []
        model.onMontageToolSucceeded = { fired.append($0) }

        await model.send("x")

        XCTAssertEqual(fired, [
            MontageToolSuccess(toolName: commitTool, projection: nil, referenceReviewProjection: reviewProjection),
            MontageToolSuccess(toolName: prefix + "montage_capabilities", projection: nil, referenceReviewProjection: reviewProjection),
        ], "审片投影必须随成功闭集工具回调转发（每 tool_use id 一次）；失败/伪前缀/重复均 0")
    }

    func testCommitReferenceFrameReviewSuccessDisplaysAndFiresCallbackOnceWithoutProjection() async {
        let fake = FakeRunner()
        let toolName = AppModel.MontageEngineTool.serverPrefix + "montage_commit_reference_frame_review"
        let handle = handleWithDeliveredEvents([
            .toolStarted(ClaudeToolActivity(id: "t-commit-1", name: toolName, detail: "", state: .running)),
            .toolFinished(ClaudeToolActivity(id: "t-commit-1", name: toolName, detail: "strict_receipt_sha256:abc", state: .succeeded)),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)
        var fired: [MontageToolSuccess] = []
        model.onMontageToolSucceeded = { fired.append($0) }

        await model.send("x")

        XCTAssertEqual(model.toolActivities.last?.state, .succeeded, "commit 工具成功必须显示 tool activity")
        XCTAssertNil(model.toolActivities.last?.runProjection, "commit 不创建 run，不得携带 projection")
        XCTAssertEqual(fired, [MontageToolSuccess(toolName: toolName, projection: nil)],
                       "commit 成功无 projection 也必须恰好回调一次（artifact receipt 不是 run）")
    }

    func testEngineToolSuccessWithoutProjectionStillDisplaysAndFiresCallbackWithNilProjection() async {
        let fake = FakeRunner()
        let toolName = AppModel.MontageEngineTool.serverPrefix + "montage_capabilities"
        let handle = handleWithDeliveredEvents([
            .toolStarted(ClaudeToolActivity(id: "t9", name: toolName, detail: "", state: .running)),
            .toolFinished(ClaudeToolActivity(id: "t9", name: toolName, detail: "截断预览", state: .succeeded)),
            .completed,
        ])
        fake.onStart = { _, _, _ in handle }
        let model = makeModel(runner: fake)
        var fired: [MontageToolSuccess] = []
        model.onMontageToolSucceeded = { fired.append($0) }

        await model.send("x")

        XCTAssertEqual(model.toolActivities.last?.state, .succeeded, "工具成功仍可显示")
        XCTAssertNil(model.toolActivities.last?.runProjection)
        XCTAssertEqual(fired, [MontageToolSuccess(toolName: toolName, projection: nil)],
                       "闭集成功工具无合法投影也必须回调一次（projection=nil），投影不是回调必要条件")
    }
}

extension ClaudeChatModelTests {
    func testTimeoutRetiresSessionKeepsEvidenceAndExplicitRetryUsesFreshContext() async throws {
        let fake = FakeRunner()
        let first = controllableHandle()
        fake.onStart = { _, _, _ in first.handle }
        var resets = 0
        var snapshot = makeSnapshot(idea: "before interruption")
        let model = ClaudeChatModel(runnerProvider: { fake }, resetSession: { resets += 1 },
                                    contextProvider: { snapshot })
        model.bindComposer(to: "/tmp/montage-ws")
        let task = Task { await model.send("continue selected task") }
        await waitUntil { model.isRunning }
        let name = "mcp__montage-engine__montage_capabilities"
        first.continuation.yield(.sessionStarted(sessionID: "interrupted-session"))
        first.continuation.yield(.textDelta("partial evidence"))
        first.continuation.yield(.toolFinished(.init(id: "done", name: name, detail: "receipt", state: .succeeded)))
        first.continuation.yield(.toolStarted(.init(id: "unknown", name: name, detail: "request", state: .running)))
        first.continuation.finish(throwing: ClaudePersistentSessionError.timedOut)
        await task.value
        XCTAssertEqual(model.stopReason, .timedOut)
        XCTAssertTrue(model.hasFailed)
        XCTAssertTrue(model.statusText.contains("超时"))
        XCTAssertNil(model.sessionID)
        XCTAssertEqual(resets, 1)
        XCTAssertEqual(fake.startCount, 1, "Timeout must never start another request")
        XCTAssertEqual(model.toolActivities.map(\.state), [.succeeded, .interrupted])
        XCTAssertEqual(model.toolActivities.map(\.detail), ["receipt", "request"])
        XCTAssertEqual(model.messages.last?.text, "partial evidence")
        XCTAssertTrue(model.diagnostics.contains { $0.contains("重新读取当前任务") && $0.contains("状态未知") })
        let evidence = model.toolActivities
        XCTAssertTrue(model.restoreFailedPrompt(workspaceRoot: "/tmp/montage-ws"))
        XCTAssertTrue(model.composerDiscussionOnly)
        XCTAssertEqual(fake.startCount, 1)
        XCTAssertEqual(model.toolActivities, evidence)
        // An explicit new request takes a new snapshot even in the same mode.
        snapshot = makeSnapshot(idea: "after rereading current task")
        fake.onStart = { _, _, _ in self.handleWithDeliveredEvents([.textDelta("fresh"), .completed]) }
        await model.send("inspect current task")
        XCTAssertEqual(fake.startCount, 2)
        XCTAssertNil(fake.records.last?.resumeSessionID)
        XCTAssertTrue(try XCTUnwrap(fake.records.last?.montageContextJSON).contains("after rereading current task"))
        XCTAssertNil(model.stopReason)
        XCTAssertEqual(model.toolActivities, evidence)
    }

    func testTerminalCallbacksCannotPublishLateToolSuccess() async {
        for terminal in [ClaudeSessionEvent.terminalError("failed"), .completed] {
            let fake = FakeRunner()
            fake.onStart = { _, _, _ in self.handleWithDeliveredEvents([
                terminal,
                .toolFinished(.init(id: "late", name: "mcp__montage-engine__montage_capabilities",
                                    detail: "late", state: .succeeded)),
                .textDelta("late text"), .completed
            ]) }
            let model = makeModel(runner: fake)
            var callbacks = 0
            model.onMontageToolSucceeded = { _ in callbacks += 1 }
            await model.send("one")
            XCTAssertEqual(callbacks, 0)
            XCTAssertTrue(model.toolActivities.isEmpty)
            XCTAssertFalse(model.messages.contains { $0.text == "late text" })
        }
    }

    func testErrorAfterCompletionStillFailsWithoutPublishingProposalOrSuccess() async {
        let fake = FakeRunner()
        fake.onStart = { _, _, _ in self.handleWithDeliveredEvents([
            .completed, .terminalError("conflicting terminal"),
            .toolFinished(.init(id: "late", name: "mcp__montage-engine__montage_capabilities",
                                detail: "untrusted", state: .succeeded))
        ]) }
        let model = makeModel(runner: fake)
        await model.send("one")
        XCTAssertTrue(model.hasFailed)
        XCTAssertNil(model.pendingProposal)
        XCTAssertTrue(model.toolActivities.isEmpty)
        XCTAssertTrue(model.diagnostics.contains("conflicting terminal"))
    }

    func testPersistentCancellationHasExplicitStateAndResetsExactlyOnce() async {
        let fake = FakeRunner()
        let handle = controllableHandle()
        fake.onStart = { _, _, _ in handle.handle }
        var resets = 0
        let model = ClaudeChatModel(runnerProvider: { fake }, resetSession: { resets += 1 },
                                    contextProvider: { self.makeSnapshot() })
        let task = Task { await model.send("one") }
        await waitUntil { model.isRunning }
        handle.continuation.yield(.sessionStarted(sessionID: "old"))
        handle.continuation.finish(throwing: ClaudePersistentSessionError.cancelled)
        await task.value
        XCTAssertEqual(model.stopReason, .cancelled)
        XCTAssertEqual(model.phase, .idle)
        XCTAssertEqual(model.messages.map(\.role), [.user])
        XCTAssertNil(model.sessionID)
        XCTAssertEqual(resets, 1)
    }
}
