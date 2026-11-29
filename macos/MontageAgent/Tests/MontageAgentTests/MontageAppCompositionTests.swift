import XCTest
import Foundation
@testable import MontageAgent

/// B2c MontageAppComposition 生产 wiring 回归：
/// - contextProvider 与 AppModel 的 store 是同一实例（每轮现取，不复制状态）；
/// - runner factory 每轮按 AppModel 当前 configuration 的 workspaceRoot 构造
///   （A→B 第二轮收到 B，context 也是 B，且 resume=nil，跨 workspace 不 resume）；
/// - 成功 capabilities（projection=nil）经 callback 进入 AppModel canonical
///   readback（fake Bridge list_runs）后才标 Engine ready；
/// - 成功 run 工具投影必须经 fake canonical Bridge list+inspect 精确一致才落
///   AppModel；不一致 fail closed（清空选中与 gate）。
///
/// 全部使用注入 fake runner 与临时 fake bridge 脚本：不启动真实 Claude、
/// 真实 Resolve、不触正式 DB；UserDefaults 与临时目录均恢复/清理。
@MainActor
final class MontageAppCompositionTests: XCTestCase {

    // MARK: - fake runner 与 runner factory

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
            records.append(StartRecord(prompt: prompt, montageContextJSON: montageContextJSON, resumeSessionID: resumeSessionID))
            return handle
        }
    }

    /// 记录 composition 每轮交给 runner factory 的 configuration（生产断言：
    /// 每轮按当前 workspace 现取，不永久捕获启动值）。
    private final class RecordingRunnerFactory {
        let runner: FakeRunner
        private(set) var configurations: [ClaudeSessionConfiguration] = []

        init(runner: FakeRunner) {
            self.runner = runner
        }

        func make(_ configuration: ClaudeSessionConfiguration) -> ClaudeSessionRunning {
            configurations.append(configuration)
            return runner
        }
    }

    // MARK: - 事件流 helpers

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

    private func waitUntil(timeout: TimeInterval = 6, _ condition: () -> Bool) async {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if condition() { return }
            try? await Task.sleep(for: .milliseconds(20))
        }
        XCTFail("条件未在 \(timeout)s 内满足")
    }

    // MARK: - 夹具（临时 workspace + fake bridge + UserDefaults 恢复）

    /// 记录变更前的 UserDefaults，返回 restore 闭包（defer 使用，保证测试
    /// 期间 updateConfiguration 写入的临时值也被恢复）。
    private func snapshotDefaults() -> () -> Void {
        let defaults = UserDefaults.standard
        let old = ["montage.workspaceRoot", "montage.pythonExecutable", "montage.runRoot"].map {
            ($0, defaults.object(forKey: $0))
        }
        return {
            for (key, value) in old {
                if let value { defaults.set(value, forKey: key) } else { defaults.removeObject(forKey: key) }
            }
        }
    }

    private func makeWorkspace(script: String) throws -> URL {
        let workspace = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-b2c-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: workspace.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: workspace.appendingPathComponent("runs"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: workspace.appendingPathComponent("log"), withIntermediateDirectories: true)
        try script.write(to: workspace.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        return workspace
    }

    /// 构造完整 composition：AppModel 读临时 workspace（defaults 随后恢复），
    /// runner factory 记录每轮 configuration。store 由调用方配置为合法快照。
    @MainActor
    private func makeFixture(
        workspace: URL,
        script: String,
        runner: FakeRunner,
        factory: RecordingRunnerFactory,
        store: MontageOrchestrationStore? = nil
    ) throws -> (composition: MontageAppComposition, store: MontageOrchestrationStore) {
        let defaults = UserDefaults.standard
        let python = ["/usr/bin/python3", "/opt/homebrew/bin/python3"].first { FileManager.default.isExecutableFile(atPath: $0) } ?? "/usr/bin/python3"
        defaults.set(workspace.path, forKey: "montage.workspaceRoot")
        defaults.set(python, forKey: "montage.pythonExecutable")
        defaults.set(workspace.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        let resolvedStore = store ?? MontageOrchestrationStore()
        let composition = MontageAppComposition(
            makeAppModel: { AppModel(store: resolvedStore) },
            makeRunner: { [factory] configuration in factory.make(configuration) }
        )
        // 生产里 workspace 由 AppModel init 同步进 store；这里恢复 defaults，
        // 不污染真实配置（后续 updateConfiguration 的写入由测试 defer 恢复）。
        return (composition, resolvedStore)
    }

    /// 把 store 配置成可通过验证的完整快照（create 模式，inventory 素材）。
    private func configureStore(_ store: MontageOrchestrationStore, workspace: URL) {
        store.updateWorkspaceRoot(workspace.path)
        store.updateMode(.create)
        store.updateProfile(.storyMontage)
        store.updateTargetDuration(30)
        store.updateIdea("帮我剪辑测试素材")
        store.updateMaterialSource(.inventory(path: workspace.appendingPathComponent("media").path))
    }

    /// 让 fake bridge 的 inspect_run/list_runs 返回指定 run 的 canonical 摘要。
    private func writeOverride(_ workspace: URL, runID: String, nextAction: String) throws {
        let dir = workspace.appendingPathComponent("log/overrides")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let payload = """
        {"run_id": "\(runID)", "mode": "create", "production_profile": "story_montage",
         "execution_context": "production", "current_stage": "intake",
         "next_action": "\(nextAction)", "truth_status": "local_contract_pending",
         "gaps": [], "stages": {"intake": {"status": "pending", "evidence_context": "none",
         "gaps": [], "artifact_kinds": [], "artifact_summaries": []}},
         "approval_history": [], "checkpoint_count": 0,
         "manifest_path": "\(workspace.appendingPathComponent("runs/\(runID)/manifest.json").path)"}
        """
        try payload.write(to: dir.appendingPathComponent("\(runID).json"), atomically: true, encoding: .utf8)
    }

    private func commandsLog(_ workspace: URL) -> [String] {
        let url = workspace.appendingPathComponent("log/commands.log")
        guard let content = try? String(contentsOf: url, encoding: .utf8) else { return [] }
        return content.split(separator: "\n").map(String.init)
    }

    /// 只读 canonical fake bridge：记录命令；list_runs/inspect_run 返回
    /// log/overrides/<run_id>.json 中的摘要（不存在则空列表/404）。
    private static let fakeBridgeScript = """
    import json, os, sys

    BASE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    LOG_DIR = os.path.join(BASE, "log")
    OVERRIDES = os.path.join(LOG_DIR, "overrides")

    def respond(payload):
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.stdout.flush()

    def trace(cmd):
        try:
            with open(os.path.join(LOG_DIR, "commands.log"), "a") as f:
                f.write(cmd + "\\n")
        except Exception:
            pass

    def main():
        line = sys.stdin.readline()
        if not line:
            return
        req = json.loads(line)
        cmd = req.get("command", "")
        params = req.get("params", {})
        if cmd == "inspect_run":
            trace("inspect_run:" + str(params.get("run_id", "")))
        else:
            trace(cmd)
        if cmd == "list_runs":
            runs = []
            try:
                for name in sorted(os.listdir(OVERRIDES)):
                    with open(os.path.join(OVERRIDES, name)) as f:
                        runs.append(json.load(f))
            except Exception:
                pass
            respond({"ok": True, "result": {"run_root": os.path.join(BASE, "runs"), "runs": runs}, "error": None})
        elif cmd == "inspect_run":
            run_id = params.get("run_id", "")
            try:
                with open(os.path.join(OVERRIDES, run_id + ".json")) as f:
                    respond({"ok": True, "result": json.load(f), "error": None})
            except Exception:
                respond({"ok": False, "result": None, "error": {"code": "not_found", "message": run_id}})
        else:
            respond({"ok": False, "result": None, "error": {"code": "unknown", "message": cmd}})

    main()
    """

    // MARK: - contextProvider 与 Store 同一实例

    func testDiscussionProposalConfirmationFeedsExistingIdeaRouteWithoutBridgeWrite() async throws {
        let workspace = try makeWorkspace(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let restore = snapshotDefaults()
        defer { restore() }
        let runner = FakeRunner()
        let factory = RecordingRunnerFactory(runner: runner)
        let (composition, store) = try makeFixture(workspace: workspace, script: Self.fakeBridgeScript, runner: runner, factory: factory)
        store.updateMaterialSource(.inventory(path: workspace.appendingPathComponent("media").path))
        runner.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([
                .sessionStarted(sessionID: "proposal-discussion"),
                .textDelta("安静的旅行短片。\n```montage-proposal\n{\"mode\":\"create\",\"target_duration_seconds\":45,\"idea\":\"先环境，再细节，最后远景，不加字幕。\"}\n```"),
                .completed
            ])
        }
        await composition.chatModel.send("帮我剪旅行素材")
        XCTAssertEqual(store.state.idea, "")
        XCTAssertTrue(composition.chatModel.confirmProposal())
        XCTAssertEqual(store.state.idea, "先环境，再细节，最后远景，不加字幕。")
        XCTAssertEqual(store.state.targetDurationSeconds, 45)
        XCTAssertNotNil(store.snapshot)
        XCTAssertNil(store.state.runProjection)
        XCTAssertTrue(commandsLog(workspace).isEmpty)
        XCTAssertEqual(runner.startCount, 1)
        await composition.chatModel.send("开始准备")
        XCTAssertFalse(ClaudeSessionClient.isConversationContextJSON(runner.records[1].montageContextJSON))
        XCTAssertNil(runner.records[1].resumeSessionID)
        let context = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(runner.records[1].montageContextJSON.utf8)) as? [String: Any])
        XCTAssertEqual(context["idea"] as? String, store.state.idea)
        XCTAssertEqual(context["target_duration_seconds"] as? Double, 45)
        await composition.chatModel.send("继续讨论，先不执行", discussionOnly: true)
        XCTAssertTrue(ClaudeSessionClient.isConversationContextJSON(runner.records[2].montageContextJSON))
        XCTAssertNil(runner.records[2].resumeSessionID)
        XCTAssertNotNil(composition.chatModel.pendingProposal)
        XCTAssertTrue(commandsLog(workspace).isEmpty)
    }

    func testMissingEditingIntakeAllowsDiscussionThenStrictEditingContext() async throws {
        let workspace = try makeWorkspace(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let restore = snapshotDefaults()
        defer { restore() }
        let runner = FakeRunner()
        let factory = RecordingRunnerFactory(runner: runner)
        let (composition, store) = try makeFixture(workspace: workspace, script: Self.fakeBridgeScript, runner: runner, factory: factory)
        runner.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([.sessionStarted(sessionID: "discussion"), .completed])
        }
        XCTAssertNil(store.snapshot)
        XCTAssertTrue(composition.appModel.canStartChat)
        await composition.chatModel.send("我想先聊一聊北海道短片")
        XCTAssertEqual(runner.records.count, 1)
        XCTAssertTrue(ClaudeSessionClient.isConversationContextJSON(runner.records[0].montageContextJSON))
        XCTAssertNil(store.state.runProjection)
        XCTAssertTrue(commandsLog(workspace).isEmpty)

        configureStore(store, workspace: workspace)
        XCTAssertNotNil(store.snapshot)
        XCTAssertNil(composition.appModel.chatConversationContext)
        await composition.chatModel.send("素材和想法已准备好")
        XCTAssertEqual(runner.records.count, 2)
        XCTAssertFalse(ClaudeSessionClient.isConversationContextJSON(runner.records[1].montageContextJSON))
        XCTAssertNil(runner.records[1].resumeSessionID)
    }

    /// contextProvider 每轮读同一 AppModel store：完整配置后发送一轮拿到当前
    /// 快照（workspace/idea 进 context JSON）；改 store 后第二轮立即反映，
    /// 不复制/不捕获启动时状态。
    func testContextProviderReadsSharedStorePerRound() async throws {
        let workspace = try makeWorkspace(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let restore = snapshotDefaults()
        defer { restore() }

        let runner = FakeRunner()
        let factory = RecordingRunnerFactory(runner: runner)
        let (composition, store) = try makeFixture(workspace: workspace, script: Self.fakeBridgeScript, runner: runner, factory: factory)
        configureStore(store, workspace: workspace)

        runner.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([
                .sessionStarted(sessionID: "sess-a1"),
                .completed,
            ])
        }
        await composition.chatModel.send("帮我剪辑")

        XCTAssertEqual(runner.records.count, 1)
        XCTAssertNil(runner.records[0].resumeSessionID, "首轮不得带 --resume")
        XCTAssertTrue(runner.records[0].montageContextJSON.contains("\"workspace_root\":\"\(workspace.path)\""), "首轮 context 必须携带当前 workspace")
        XCTAssertTrue(runner.records[0].montageContextJSON.contains("帮我剪辑测试素材"), "首轮 context 必须携带 store 当前 idea")

        // 同一 store 实例的活读取：改 idea 后第二轮 context 立即反映。
        store.updateIdea("第二轮想法")
        runner.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([
                .sessionStarted(sessionID: "sess-a2"),
                .completed,
            ])
        }
        await composition.chatModel.send("继续")

        XCTAssertEqual(runner.records.count, 2)
        XCTAssertTrue(runner.records[1].montageContextJSON.contains("第二轮想法"), "第二轮必须重新读取同一 store 的当前快照")
        XCTAssertEqual(runner.records[1].resumeSessionID, "sess-a1", "同 workspace 第二轮可 --resume 上一会话")
        XCTAssertEqual(factory.configurations.first?.workspaceRoot, workspace.path)
        XCTAssertEqual(factory.configurations.first?.mcpConfigPath, workspace.appendingPathComponent(".claude/montage-mcp.json").path, "mcpConfigPath 必须指向当前 workspace 内配置")
    }

    // MARK: - workspace A→B：每轮现取，不 resume

    /// runner factory 每轮按 AppModel 当前 configuration 构造：workspace A→B
    /// 后第二轮 factory 收到 B、context 也是 B，且 resume=nil（跨 workspace
    /// 绝不 resume；B2a 已提供跨 workspace 不 resume 的 Chat 侧守门，这里验证
    /// composition 把当前 configuration 传给 factory）。
    func testRunnerFactoryAndContextFollowWorkspaceChangeWithoutResume() async throws {
        let workspaceA = try makeWorkspace(script: Self.fakeBridgeScript)
        let workspaceB = try makeWorkspace(script: Self.fakeBridgeScript)
        defer {
            try? FileManager.default.removeItem(at: workspaceA)
            try? FileManager.default.removeItem(at: workspaceB)
        }
        let restore = snapshotDefaults()
        defer { restore() }

        let runner = FakeRunner()
        let factory = RecordingRunnerFactory(runner: runner)
        let (composition, store) = try makeFixture(workspace: workspaceA, script: Self.fakeBridgeScript, runner: runner, factory: factory)
        configureStore(store, workspace: workspaceA)

        runner.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([.sessionStarted(sessionID: "sess-a"), .completed])
        }
        await composition.chatModel.send("第一轮")
        XCTAssertEqual(runner.records[0].resumeSessionID, nil)
        XCTAssertTrue(runner.records[0].montageContextJSON.contains("\"workspace_root\":\"\(workspaceA.path)\""))

        // 生产路径：更新 AppModel configuration（同步 store workspace）。
        composition.appModel.updateConfiguration(
            workspaceRoot: workspaceB.path,
            pythonExecutable: "/usr/bin/python3",
            runRoot: workspaceB.appendingPathComponent("runs").path
        )

        runner.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([.sessionStarted(sessionID: "sess-b"), .completed])
        }
        await composition.chatModel.send("第二轮")

        XCTAssertEqual(factory.configurations.count, 2, "每轮都必须经 runner factory 现取")
        XCTAssertEqual(factory.configurations[0].workspaceRoot, workspaceA.path, "首轮 factory 收到 A")
        XCTAssertEqual(factory.configurations[1].workspaceRoot, workspaceB.path, "第二轮 factory 必须收到当前 workspace B，而不是启动时捕获的 A")
        XCTAssertEqual(factory.configurations[1].mcpConfigPath, workspaceB.appendingPathComponent(".claude/montage-mcp.json").path, "mcpConfigPath 必须跟随新 workspace")
        XCTAssertTrue(runner.records[1].montageContextJSON.contains("\"workspace_root\":\"\(workspaceB.path)\""), "第二轮 context 必须为 B")
        XCTAssertEqual(runner.records[1].resumeSessionID, nil, "跨 workspace 绝不复用旧 --resume")
        XCTAssertEqual(store.state.workspaceRoot, workspaceB.path, "store workspace 必须同步为 B")
    }

    // MARK: - capabilities → canonical readback → Engine ready

    /// 成功 capabilities（projection=nil）经 callback 进入 AppModel：fake
    /// Bridge list_runs 只读 readback 成功后才标 Engine ready；不选择 run、
    /// 不 inspect。
    func testCapabilitiesSuccessMarksEngineReadyOnlyAfterCanonicalReadback() async throws {
        let workspace = try makeWorkspace(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let restore = snapshotDefaults()
        defer { restore() }

        let runner = FakeRunner()
        let factory = RecordingRunnerFactory(runner: runner)
        let (composition, store) = try makeFixture(workspace: workspace, script: Self.fakeBridgeScript, runner: runner, factory: factory)
        configureStore(store, workspace: workspace)
        XCTAssertEqual(store.state.engineHealth, .unknown, "未 readback 前不得是 ready")

        let toolName = AppModel.MontageEngineTool.serverPrefix + "montage_capabilities"
        runner.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([
                .sessionStarted(sessionID: "sess-cap"),
                .toolStarted(ClaudeToolActivity(id: "t1", name: toolName, detail: "", state: .running)),
                .toolFinished(ClaudeToolActivity(id: "t1", name: toolName, detail: "ok", state: .succeeded)),
                .completed,
            ])
        }
        await composition.chatModel.send("探测能力")

        await waitUntil {
            composition.appModel.orchestrationStore.state.engineHealth == .ready
        }
        XCTAssertEqual(store.state.engineHealth, .ready, "capabilities 成功且 canonical readback 成功才标 ready")
        XCTAssertNil(composition.appModel.selectedRunID, "capabilities readback 不得选择任何 run")
        XCTAssertNil(composition.appModel.selectedRun)
        XCTAssertNil(store.state.runProjection)
        let log = commandsLog(workspace)
        XCTAssertTrue(log.contains("list_runs"), "capabilities readback 必须经只读 list_runs")
        XCTAssertFalse(log.contains("inspect_run"), "capabilities 不得触发 inspect")
        XCTAssertTrue(log.allSatisfy { !$0.hasPrefix("approve") && !$0.hasPrefix("checkpoint") }, "只允许只读命令")
    }

    // MARK: - run 投影：canonical 一致才 commit，不一致 fail closed

    /// 成功 run 工具投影必须经 fake canonical Bridge list+inspect 精确一致才
    /// 落 AppModel（selectedRunID/Store runProjection）。
    func testRunProjectionCommitsAfterCanonicalBridgeMatch() async throws {
        let workspace = try makeWorkspace(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let restore = snapshotDefaults()
        defer { restore() }

        let projection = MontageRunProjection(runID: "run-1", nextAction: "await_approval:intake", approvalGate: "intake")
        try writeOverride(workspace, runID: "run-1", nextAction: "await_approval:intake")

        let runner = FakeRunner()
        let factory = RecordingRunnerFactory(runner: runner)
        let (composition, store) = try makeFixture(workspace: workspace, script: Self.fakeBridgeScript, runner: runner, factory: factory)
        configureStore(store, workspace: workspace)

        let toolName = AppModel.MontageEngineTool.serverPrefix + "montage_create_idea_run"
        runner.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([
                .sessionStarted(sessionID: "sess-run"),
                .toolFinished(ClaudeToolActivity(id: "t1", name: toolName, detail: "ok", state: .succeeded, runProjection: projection)),
                .completed,
            ])
        }
        await composition.chatModel.send("创建剪辑")

        await waitUntil {
            composition.appModel.selectedRunID == "run-1"
        }
        XCTAssertEqual(composition.appModel.selectedRunID, "run-1", "canonical inspect 一致后必须 commit 选中")
        XCTAssertEqual(composition.appModel.selectedRun?.runID, "run-1")
        XCTAssertEqual(store.state.runProjection, projection, "Store run 投影必须与 projection 一致")
        let log = commandsLog(workspace)
        guard let listIndex = log.firstIndex(of: "list_runs"), let inspectIndex = log.firstIndex(of: "inspect_run:run-1") else {
            XCTFail("readback 必须先只读 list_runs 再 inspect_run:run-1，实际日志 \(log)")
            return
        }
        XCTAssertLessThan(listIndex, inspectIndex, "canonical readback 顺序：list 先于 inspect")
    }

    /// projection 与 canonical Bridge 不一致时 fail closed：不 commit 选中、
    /// 清空 Store run/gate、显示有界错误。
    func testRunProjectionMismatchFailsClosed() async throws {
        let workspace = try makeWorkspace(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let restore = snapshotDefaults()
        defer { restore() }

        // canonical Bridge 返回 next_action 与 projection 不一致。
        try writeOverride(workspace, runID: "run-2", nextAction: "await_approval:approve")
        let projection = MontageRunProjection(runID: "run-2", nextAction: "await_approval:intake", approvalGate: "intake")

        let runner = FakeRunner()
        let factory = RecordingRunnerFactory(runner: runner)
        let (composition, store) = try makeFixture(workspace: workspace, script: Self.fakeBridgeScript, runner: runner, factory: factory)
        configureStore(store, workspace: workspace)

        let toolName = AppModel.MontageEngineTool.serverPrefix + "montage_create_idea_run"
        runner.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([
                .sessionStarted(sessionID: "sess-mismatch"),
                .toolFinished(ClaudeToolActivity(id: "t1", name: toolName, detail: "ok", state: .succeeded, runProjection: projection)),
                .completed,
            ])
        }
        await composition.chatModel.send("创建剪辑")

        await waitUntil {
            composition.appModel.message?.contains("不一致") == true
        }
        XCTAssertNil(composition.appModel.selectedRunID, "不一致必须 fail closed，不 commit 选中")
        XCTAssertNil(composition.appModel.selectedRun)
        XCTAssertNil(store.state.runProjection, "不一致必须清空 Store run/gate")
        XCTAssertTrue(commandsLog(workspace).contains("inspect_run:run-2"), "必须确实经过 canonical inspect")
    }

    // MARK: - reference review 投影转发（C3C-Swift）

    /// composition 必须把 MontageToolSuccess.referenceReviewProjection 一并
    /// 转发给 AppModel：commit 成功回调经 Chat → composition → AppModel 全链路
    /// 后，AppModel 只发布 canonical readback；不制造 run/gate，不触碰 Engine
    /// health。
    func testCompositionForwardsReferenceReviewProjectionAndPublishesCanonicalReadback() async throws {
        let workspace = try makeWorkspace(script: Self.reviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let restore = snapshotDefaults()
        defer { restore() }

        let runner = FakeRunner()
        let factory = RecordingRunnerFactory(runner: runner)
        let (composition, store) = try makeFixture(workspace: workspace, script: Self.reviewBridgeScript, runner: runner, factory: factory)
        store.updateWorkspaceRoot(workspace.path)
        store.updateMode(.remake)
        store.updateProfile(.storyMontage)
        store.updateTargetDuration(30)
        store.updateMaterialSource(.inventory(path: workspace.appendingPathComponent("media").path))
        store.updateReferenceVideo(workspace.appendingPathComponent("reference.mp4").path)

        let mechPath = "/w/runs/.reference-analysis/analysis-1/reference_mechanical_analysis.json"
        let readback = makeReviewReadback(referenceSourcePath: store.state.referenceVideoPath, mechanicalPath: mechPath)
        let encoder = JSONEncoder()
        let data = try encoder.encode(readback)
        try data.write(to: workspace.appendingPathComponent("log/review_override.json"))

        let projection = ReferenceReviewProjection(
            mechanicalAnalysisPath: readback.mechanicalAnalysisPath,
            mechanicalAnalysisSHA256: readback.mechanicalAnalysisSHA256,
            referenceFrameReviewPath: readback.referenceFrameReviewPath,
            referenceFrameReviewSHA256: readback.referenceFrameReviewSHA256,
            qualitySidecarPath: readback.qualitySidecarPath,
            qualitySidecarSHA256: readback.qualitySidecarSHA256,
            referenceFileSHA256: readback.referenceFileSHA256,
            status: readback.status,
            understandingStatus: readback.understandingStatus,
            nextAction: readback.nextAction,
            audioStatus: readback.audioStatus,
            reviewer: readback.reviewer,
            shotCount: readback.shotCount,
            frameCount: readback.frameCount
        )
        let toolName = AppModel.MontageEngineTool.serverPrefix + "montage_commit_reference_frame_review"
        runner.onStart = { _, _, _ in
            self.handleWithDeliveredEvents([
                .sessionStarted(sessionID: "sess-review"),
                .toolFinished(ClaudeToolActivity(id: "t1", name: toolName, detail: "ok", state: .succeeded, referenceReviewProjection: projection)),
                .completed,
            ])
        }
        await composition.chatModel.send("审片")

        await waitUntil {
            composition.appModel.referenceReviewReadback != nil
        }
        XCTAssertEqual(composition.appModel.referenceReviewReadback, readback, "canonical readback 必须经 composition 转发后发布")
        XCTAssertEqual(composition.appModel.referenceReviewReadback?.gateScope, ReferenceReviewReadback.expectedGateScope)
        XCTAssertNil(composition.appModel.selectedRunID, "审片 readback 不得制造 run")
        XCTAssertNil(composition.appModel.selectedRun)
        XCTAssertNil(store.state.runProjection, "审片 readback 不得触碰 store gate")
        XCTAssertEqual(store.state.engineHealth, .unknown, "审片 readback 不得触碰 Engine health")
        XCTAssertTrue(commandsLog(workspace).contains("inspect_reference_frame_review:\(mechPath)"), "必须经 composition 转发并触发 internal readback")
    }

    /// canonical readback fixture（frame 索引逐 shot 从 1 开始）。
    private func makeReviewReadback(referenceSourcePath: String, mechanicalPath: String) -> ReferenceReviewReadback {
        let shot = ReferenceReviewShot(
            shotID: "shot-1",
            inSeconds: 0.0,
            outSeconds: 5.0,
            frameIndices: [1, 2],
            frameReads: [
                ReferenceReviewFrameRead(index: 1, read: true, observation: "观察一"),
                ReferenceReviewFrameRead(index: 2, read: true, observation: "观察二"),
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
        return ReferenceReviewReadback(
            schemaVersion: 1,
            gateScope: ReferenceReviewReadback.expectedGateScope,
            referenceSourcePath: referenceSourcePath,
            status: "verified",
            understandingStatus: "visual_reviewed_strict",
            nextAction: "reference_run_ready",
            audioStatus: "audio_not_reviewed",
            reviewer: "agent_visual_review",
            mechanicalAnalysisPath: mechanicalPath,
            mechanicalAnalysisSHA256: String(repeating: "b", count: 64),
            referenceFrameReviewPath: "/w/runs/.reference-analysis/analysis-1/reference_frame_review.json",
            referenceFrameReviewSHA256: String(repeating: "c", count: 64),
            qualitySidecarPath: "/w/runs/.reference-analysis/analysis-1/reference_quality_sidecar.json",
            qualitySidecarSHA256: String(repeating: "d", count: 64),
            referenceFileSHA256: String(repeating: "a", count: 64),
            shotCount: 1,
            frameCount: 2,
            shots: [shot]
        )
    }

    /// 只读 canonical fake bridge：支持 inspect_reference_frame_review，返回
    /// log/review_override.json（由测试用 JSONEncoder 生成 canonical JSON）。
    private static let reviewBridgeScript = """
    import json, os, sys

    BASE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    LOG_DIR = os.path.join(BASE, "log")
    COMMANDS = os.path.join(LOG_DIR, "commands.log")

    def respond(payload):
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.stdout.flush()

    def trace(cmd):
        try:
            with open(COMMANDS, "a") as f:
                f.write(cmd + "\\n")
        except Exception:
            pass

    def main():
        line = sys.stdin.readline()
        if not line:
            return
        req = json.loads(line)
        cmd = req.get("command", "")
        params = req.get("params", {})
        if cmd == "inspect_reference_frame_review":
            mech = params.get("mechanical_analysis_path", "")
            trace("inspect_reference_frame_review:" + mech)
            try:
                with open(os.path.join(LOG_DIR, "review_override.json")) as f:
                    payload = json.load(f)
                respond({"ok": True, "result": payload, "error": None})
            except Exception:
                respond({"ok": False, "result": None, "error": {"code": "not_found", "message": "no review override"}})
        else:
            trace(cmd)
            respond({"ok": False, "result": None, "error": {"code": "unknown", "message": cmd}})

    main()
    """
}
