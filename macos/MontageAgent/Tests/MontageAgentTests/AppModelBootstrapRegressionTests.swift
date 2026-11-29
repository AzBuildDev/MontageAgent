import XCTest
import Foundation
import SwiftUI
@testable import MontageAgent

/// 启动 bootstrap 回归：
/// - 自动 bootstrap 只在 scenePhase == .active 时进行（background/inactive 不启动）；
/// - 首次 bootstrap 的瞬态失败保持可见，随后（手动/active 触发）load 必须能恢复收敛；
/// - 并发启动刷新不得让两个 list_runs bridge 进程同时执行（请求竞争，修复前失败）；
/// - 顺序刷新作为正向控制，防止修复破坏普通手动刷新。
///
/// 全部通过临时 fake bridge（`<temp>/scripts/macos_app_bridge.py`）驱动，
/// AppModel.bridgePath 在 workspace 内存在脚本时会优先使用它，无需改动 Sources。
final class AppModelBootstrapRegressionTests: XCTestCase {

    // MARK: - 回归 0：自动 bootstrap 的 active-scene gate

    /// scenePhase gate 的 pure predicate：只有 active 场景才允许自动 bootstrap；
    /// inactive/background（如 Computer Use 后台拉起 App）不得启动，避免冷启动
    /// bridge 请求在后台被 App Nap 节流而误超时。手动刷新不受此 gate 限制。
    func testAutoBootstrapGateOnlyAllowsActiveScene() {
        XCTAssertTrue(AppModel.shouldAutoBootstrap(scenePhase: .active), "active 场景必须允许自动 bootstrap")
        XCTAssertFalse(AppModel.shouldAutoBootstrap(scenePhase: .inactive), "inactive 场景不得自动 bootstrap")
        XCTAssertFalse(AppModel.shouldAutoBootstrap(scenePhase: .background), "background 场景不得自动 bootstrap")
    }

    @MainActor
    func testWorkspaceChangesDuringBootstrapNeverPublishOldResults() async throws {
        for command in ["capabilities", "list_runs"] {
            for returnToOriginal in [false, true] {
                let gate = """
                    open(os.path.join(LOG_DIR, "entered"), "w").close()
                    deadline = time.monotonic() + 3
                    while not os.path.exists(os.path.join(LOG_DIR, "release")) and time.monotonic() < deadline:
                        time.sleep(0.01)
                """
                let script = Self.plainBridgeScript.replacingOccurrences(
                    of: "def \(command)():", with: "def \(command)():\n" + gate)
                let (model, tempDir, logDir) = try makeBootstrapFixture(script: script)
                defer { try? FileManager.default.removeItem(at: tempDir) }
                let original = model.configuration
                let task = Task { await model.load() }
                let deadline = Date().addingTimeInterval(3)
                while !FileManager.default.fileExists(atPath: logDir.appendingPathComponent("entered").path), Date() < deadline {
                    try await Task.sleep(for: .milliseconds(10))
                }
                XCTAssertTrue(FileManager.default.fileExists(atPath: logDir.appendingPathComponent("entered").path))
                model.configuration.workspaceRoot = tempDir.appendingPathComponent("other").path
                if returnToOriginal { model.configuration = original }
                try Data().write(to: logDir.appendingPathComponent("release"))
                await task.value
                XCTAssertNil(model.capabilities, "\(command), ABA=\(returnToOriginal)")
                XCTAssertTrue(model.runs.isEmpty)
                XCTAssertFalse(model.isBusy)
                XCTAssertNotNil(model.message)
                model.configuration = original
                await model.load()
                XCTAssertNil(model.message)
                XCTAssertEqual(model.runs.count, 2)
            }
        }
    }

    // MARK: - 夹具

    @MainActor
    private func makeBootstrapFixture(script: String) throws -> (model: AppModel, tempDir: URL, logDir: URL) {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-bootstrap-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: tempDir.appendingPathComponent("runs"), withIntermediateDirectories: true)
        let logDir = tempDir.appendingPathComponent("log")
        try FileManager.default.createDirectory(at: logDir, withIntermediateDirectories: true)
        try script.write(to: tempDir.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let python = ["/usr/bin/python3", "/opt/homebrew/bin/python3"].first { FileManager.default.isExecutableFile(atPath: $0) } ?? "/usr/bin/python3"
        let defaults = UserDefaults.standard
        let oldWorkspace = defaults.object(forKey: "montage.workspaceRoot")
        let oldPython = defaults.object(forKey: "montage.pythonExecutable")
        let oldRunRoot = defaults.object(forKey: "montage.runRoot")
        defaults.set(tempDir.path, forKey: "montage.workspaceRoot")
        defaults.set(python, forKey: "montage.pythonExecutable")
        defaults.set(tempDir.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        let model = AppModel()
        restoreDefault(defaults, key: "montage.workspaceRoot", old: oldWorkspace)
        restoreDefault(defaults, key: "montage.pythonExecutable", old: oldPython)
        restoreDefault(defaults, key: "montage.runRoot", old: oldRunRoot)
        return (model, tempDir, logDir)
    }

    private func restoreDefault(_ defaults: UserDefaults, key: String, old: Any?) {
        if let old { defaults.set(old, forKey: key) } else { defaults.removeObject(forKey: key) }
    }

    // MARK: - trace 解析

    private struct RunInterval {
        let pid: Int
        let start: Int64
        let end: Int64?
    }

    private func listRunsIntervals(logDir: URL) -> [RunInterval] {
        let url = logDir.appendingPathComponent("list_runs_trace.log")
        guard let content = try? String(contentsOf: url, encoding: .utf8) else { return [] }
        var starts: [Int: Int64] = [:]
        var ends: [Int: Int64] = [:]
        for line in content.split(separator: "\n") {
            let parts = line.split(separator: " ")
            guard parts.count == 3, let pid = Int(parts[1]), let ns = Int64(parts[2]) else { continue }
            if parts[0] == "START" { starts[pid] = ns } else if parts[0] == "END" { ends[pid] = ns }
        }
        return starts.map { RunInterval(pid: $0.key, start: $0.value, end: ends[$0.key]) }
    }

    private func hasOverlap(_ intervals: [RunInterval]) -> Bool {
        for i in 0..<intervals.count {
            for j in (i + 1)..<intervals.count {
                let a = intervals[i], b = intervals[j]
                let aEnd = a.end ?? Int64.max
                let bEnd = b.end ?? Int64.max
                if a.start < bEnd && b.start < aEnd { return true }
            }
        }
        return false
    }

    private func traceLineCount(logDir: URL, prefix: String) -> Int {
        let url = logDir.appendingPathComponent("list_runs_trace.log")
        guard let content = try? String(contentsOf: url, encoding: .utf8) else { return 0 }
        return content.split(separator: "\n").filter { $0.hasPrefix(prefix) }.count
    }

    // MARK: - 回归 2：并发启动刷新不得重复 bridge list_runs 工作

    /// 启动路径可能并发触发两次 load()（`.task` + 用户 Cmd-R / WindowGroup 重建）。
    /// fake bridge 模拟真实 bridge 的单实例 manifest 扫描互斥（flock）：并发第二个
    /// list_runs 进程在 0.7s 内抢不到锁即返回 bridge_busy（同构于真实竞争超时）。
    /// 修复前：两个 list_runs 同时执行，一个失败 → message 非 nil 且区间重叠 → 失败。
    /// 修复后（共享在途任务/串行化/去重）：不重叠、无错误 → 通过。
    @MainActor
    func testConcurrentStartupRefreshDoesNotDuplicateBridgeListRunsWork() async throws {
        let (model, tempDir, logDir) = try makeBootstrapFixture(script: Self.gatedConcurrentBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let goURL = logDir.appendingPathComponent("go.release")

        let taskA = Task { await model.load() }
        let taskB = Task { await model.load() }
        let launchTime = Date()
        while Date().timeIntervalSince(launchTime) < 5 {
            let caps = traceLineCount(logDir: logDir, prefix: "CAP ")
            if caps >= 2 { break }
            if caps >= 1 && Date().timeIntervalSince(launchTime) >= 1.0 { break }
            try await Task.sleep(for: .milliseconds(20))
        }
        try Data().write(to: goURL)
        await taskA.value
        await taskB.value

        XCTAssertNil(model.message, "并发启动刷新不得以 bridge 竞争失败收场：\(model.message ?? "nil")")
        XCTAssertEqual(model.capabilities?.bridgeVersion, "test-fake", "capabilities 必须就绪")
        XCTAssertEqual(model.runs.map(\.id).sorted(), ["run-a", "run-b"], "runs 必须收敛到 2 条")
        XCTAssertFalse(model.isBusy)
        let intervals = listRunsIntervals(logDir: logDir)
        XCTAssertFalse(hasOverlap(intervals), "两个并发的 list_runs 不得同时执行（请求竞争）")
    }

    // MARK: - 正向控制 1：顺序刷新保持可用

    /// 修复不得破坏普通手动刷新：bootstrap 完成后再次 load() 仍正常，且两次
    /// list_runs 串行执行（修复前后都应通过）。
    @MainActor
    func testSequentialBootstrapRefreshStillWorksAfterCompletedLoad() async throws {
        let (model, tempDir, logDir) = try makeBootstrapFixture(script: Self.plainBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        await model.load()
        XCTAssertNil(model.message)
        XCTAssertEqual(model.runs.map(\.id).sorted(), ["run-a", "run-b"])

        await model.load()
        XCTAssertNil(model.message, "完成的 bootstrap 后再次刷新必须保持可用")
        XCTAssertEqual(model.runs.map(\.id).sorted(), ["run-a", "run-b"])
        XCTAssertFalse(model.isBusy)

        let intervals = listRunsIntervals(logDir: logDir)
        XCTAssertEqual(intervals.count, 2, "两次顺序刷新应各执行一次 list_runs")
        XCTAssertFalse(hasOverlap(intervals), "顺序刷新不得重叠执行")
    }

    // MARK: - 正向控制 2：瞬态失败不污染后续刷新

    /// scenePhase gate 方案下：首次后台 bootstrap 失败保持可见（错误/0 runs 是
    /// 可接受的中间态），但故障窗口关闭后的下一次 load()（手动刷新或 active 触发）
    /// 必须收敛到就绪态，不得被首次失败永久污染。
    @MainActor
    func testFirstBootstrapFailureStaysVisibleThenManualRefreshRecovers() async throws {
        let (model, tempDir, logDir) = try makeBootstrapFixture(script: Self.transientCapabilitiesScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let failuresURL = logDir.appendingPathComponent("failures")
        try "1".write(to: failuresURL, atomically: true, encoding: .utf8)

        await model.load()
        XCTAssertNotNil(model.message, "前置条件：故障窗口内 bootstrap 应失败")
        XCTAssertNil(model.capabilities)
        XCTAssertEqual(model.runs.count, 0)

        try? FileManager.default.removeItem(at: failuresURL)
        await model.load()
        XCTAssertNil(model.message, "瞬态故障消失后 bootstrap 必须能收敛，不能被永久污染：\(model.message ?? "nil")")
        XCTAssertEqual(model.capabilities?.bridgeVersion, "test-fake")
        XCTAssertEqual(model.runs.map(\.id).sorted(), ["run-a", "run-b"])
        XCTAssertFalse(model.isBusy)
    }

    /// The production bootstrap retries only a timeout. A hung first
    /// capabilities child is terminated by the short probe, then the same
    /// `load()` must converge through the normal timeout without user action.
    @MainActor
    func testFirstBootstrapTimeoutRetriesAutomaticallyWithinSameLoad() async throws {
        let (model, tempDir, logDir) = try makeBootstrapFixture(script: Self.transientCapabilitiesScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let failuresURL = logDir.appendingPathComponent("failures")
        try "timeout".write(to: failuresURL, atomically: true, encoding: .utf8)

        await model.load()

        XCTAssertNil(model.message, "一次只读 timeout 应在同一 load 内自动恢复：\(model.message ?? "nil")")
        XCTAssertEqual(model.capabilities?.bridgeVersion, "test-fake")
        XCTAssertEqual(model.runs.map(\.id).sorted(), ["run-a", "run-b"])
        XCTAssertFalse(model.isBusy)
        let count = try String(contentsOf: logDir.appendingPathComponent("capabilities_count"), encoding: .utf8)
            .split(separator: "\n").count
        XCTAssertEqual(count, 2, "超时只允许一次重试")
    }

    // MARK: - fake bridge 脚本

    /// capabilities 前 N 次失败（N 由 log/failures 文件控制），之后正常；list_runs 恒定成功。
    private static let transientCapabilitiesScript = """
    import json, os, sys, time

    BASE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    LOG_DIR = os.path.join(BASE, "log")
    COUNT = os.path.join(LOG_DIR, "capabilities_count")
    FAILURES_FILE = os.path.join(LOG_DIR, "failures")

    def respond(payload):
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.stdout.flush()

    def failure_mode():
        try:
            return open(FAILURES_FILE).read().strip()
        except Exception:
            return "0"

    def capabilities():
        with open(COUNT, "a") as f:
            f.write("x\\n")
        with open(COUNT) as f:
            call = sum(1 for _ in f)
        mode = failure_mode()
        if mode == "timeout" and call == 1:
            time.sleep(30)
        if mode.isdigit() and call <= int(mode):
            respond({"ok": False, "result": None, "error": {"code": "startup_bridge_unavailable", "message": "后台冷启动 capabilities 阶段瞬态失败（模拟 ~20s 超时）"}})
            return
        respond({"ok": True, "result": {"bridge_version": "test-fake", "workspace_root": BASE, "default_run_root": os.path.join(BASE, "runs"), "commands": ["capabilities", "list_runs"], "modes": ["create"], "profiles": ["story_montage"], "live_resolve": False, "cloud": False}, "error": None})

    def runs_payload():
        return [
            {"run_id": "run-a", "mode": "create", "production_profile": "story_montage", "execution_context": "production", "current_stage": "intake", "next_action": "await_approval:intake", "truth_status": "local_contract_pending", "gaps": [], "stages": {"intake": {"status": "pending", "evidence_context": "none", "gaps": [], "artifact_kinds": [], "artifact_summaries": []}}, "approval_history": [], "checkpoint_count": 0, "manifest_path": os.path.join(BASE, "runs", "run-a", "manifest.json")},
            {"run_id": "run-b", "mode": "create", "production_profile": "story_montage", "execution_context": "production", "current_stage": "intake", "next_action": "await_approval:intake", "truth_status": "local_contract_pending", "gaps": [], "stages": {"intake": {"status": "pending", "evidence_context": "none", "gaps": [], "artifact_kinds": [], "artifact_summaries": []}}, "approval_history": [], "checkpoint_count": 0, "manifest_path": os.path.join(BASE, "runs", "run-b", "manifest.json")}
        ]

    def list_runs():
        time.sleep(0.05)
        respond({"ok": True, "result": {"run_root": os.path.join(BASE, "runs"), "runs": runs_payload()}, "error": None})

    line = sys.stdin.readline()
    if line:
        req = json.loads(line)
        cmd = req.get("command", "")
        if cmd == "capabilities":
            capabilities()
        elif cmd == "list_runs":
            list_runs()
        else:
            respond({"ok": False, "result": None, "error": {"code": "unknown_command", "message": cmd}})
    """

    /// capabilities 与 list_runs 都等待 log/go.release 闸门；list_runs 用 flock 模拟
    /// 真实 bridge 的单实例扫描互斥：并发第二个进程 0.7s 抢不到锁即返回 bridge_busy。
    private static let gatedConcurrentBridgeScript = """
    import json, os, signal, sys, time, fcntl

    BASE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    LOG_DIR = os.path.join(BASE, "log")
    TRACE = os.path.join(LOG_DIR, "list_runs_trace.log")
    GO = os.path.join(LOG_DIR, "go.release")
    LOCK = os.path.join(LOG_DIR, "list_runs.lock")

    def respond(payload):
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.stdout.flush()

    def trace(kind):
        with open(TRACE, "a") as f:
            f.write("%s %d %d\\n" % (kind, os.getpid(), time.time_ns()))

    def wait_for_go(timeout_s):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if os.path.exists(GO):
                return True
            time.sleep(0.005)
        return False

    def term_handler(signum, frame):
        trace("END")
        sys.exit(0)
    signal.signal(signal.SIGTERM, term_handler)

    def capabilities():
        trace("CAP")
        if not wait_for_go(6.0):
            respond({"ok": False, "result": None, "error": {"code": "startup_unavailable", "message": "gate 超时"}})
            return
        respond({"ok": True, "result": {"bridge_version": "test-fake", "workspace_root": BASE, "default_run_root": os.path.join(BASE, "runs"), "commands": ["capabilities", "list_runs"], "modes": ["create"], "profiles": ["story_montage"], "live_resolve": False, "cloud": False}, "error": None})

    def runs_payload():
        return [
            {"run_id": "run-a", "mode": "create", "production_profile": "story_montage", "execution_context": "production", "current_stage": "intake", "next_action": "await_approval:intake", "truth_status": "local_contract_pending", "gaps": [], "stages": {"intake": {"status": "pending", "evidence_context": "none", "gaps": [], "artifact_kinds": [], "artifact_summaries": []}}, "approval_history": [], "checkpoint_count": 0, "manifest_path": os.path.join(BASE, "runs", "run-a", "manifest.json")},
            {"run_id": "run-b", "mode": "create", "production_profile": "story_montage", "execution_context": "production", "current_stage": "intake", "next_action": "await_approval:intake", "truth_status": "local_contract_pending", "gaps": [], "stages": {"intake": {"status": "pending", "evidence_context": "none", "gaps": [], "artifact_kinds": [], "artifact_summaries": []}}, "approval_history": [], "checkpoint_count": 0, "manifest_path": os.path.join(BASE, "runs", "run-b", "manifest.json")}
        ]

    def list_runs():
        trace("START")
        if not wait_for_go(6.0):
            trace("END")
            respond({"ok": False, "result": None, "error": {"code": "bridge_busy", "message": "gate 超时"}})
            return
        fd = open(LOCK, "a+")
        deadline = time.monotonic() + 0.7
        acquired = False
        while time.monotonic() < deadline:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                time.sleep(0.02)
        if not acquired:
            trace("END")
            respond({"ok": False, "result": None, "error": {"code": "bridge_busy", "message": "并发 refresh 竞争 bridge 单实例 manifest 扫描，本次刷新被拒"}})
            return
        try:
            time.sleep(1.5)
        finally:
            trace("END")
        respond({"ok": True, "result": {"run_root": os.path.join(BASE, "runs"), "runs": runs_payload()}, "error": None})

    line = sys.stdin.readline()
    if line:
        req = json.loads(line)
        cmd = req.get("command", "")
        if cmd == "capabilities":
            capabilities()
        elif cmd == "list_runs":
            list_runs()
        else:
            respond({"ok": False, "result": None, "error": {"code": "unknown_command", "message": cmd}})
    """

    /// 恒定成功；list_runs 记录 START/END（顺序刷新正向控制）。
    private static let plainBridgeScript = """
    import json, os, sys, time

    BASE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    LOG_DIR = os.path.join(BASE, "log")
    TRACE = os.path.join(LOG_DIR, "list_runs_trace.log")

    def respond(payload):
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.stdout.flush()

    def trace(kind):
        with open(TRACE, "a") as f:
            f.write("%s %d %d\\n" % (kind, os.getpid(), time.time_ns()))

    def capabilities():
        respond({"ok": True, "result": {"bridge_version": "test-fake", "workspace_root": BASE, "default_run_root": os.path.join(BASE, "runs"), "commands": ["capabilities", "list_runs"], "modes": ["create"], "profiles": ["story_montage"], "live_resolve": False, "cloud": False}, "error": None})

    def runs_payload():
        return [
            {"run_id": "run-a", "mode": "create", "production_profile": "story_montage", "execution_context": "production", "current_stage": "intake", "next_action": "await_approval:intake", "truth_status": "local_contract_pending", "gaps": [], "stages": {"intake": {"status": "pending", "evidence_context": "none", "gaps": [], "artifact_kinds": [], "artifact_summaries": []}}, "approval_history": [], "checkpoint_count": 0, "manifest_path": os.path.join(BASE, "runs", "run-a", "manifest.json")},
            {"run_id": "run-b", "mode": "create", "production_profile": "story_montage", "execution_context": "production", "current_stage": "intake", "next_action": "await_approval:intake", "truth_status": "local_contract_pending", "gaps": [], "stages": {"intake": {"status": "pending", "evidence_context": "none", "gaps": [], "artifact_kinds": [], "artifact_summaries": []}}, "approval_history": [], "checkpoint_count": 0, "manifest_path": os.path.join(BASE, "runs", "run-b", "manifest.json")}
        ]

    def list_runs():
        trace("START")
        time.sleep(0.05)
        trace("END")
        respond({"ok": True, "result": {"run_root": os.path.join(BASE, "runs"), "runs": runs_payload()}, "error": None})

    line = sys.stdin.readline()
    if line:
        req = json.loads(line)
        cmd = req.get("command", "")
        if cmd == "capabilities":
            capabilities()
        elif cmd == "list_runs":
            list_runs()
        else:
            respond({"ok": False, "result": None, "error": {"code": "unknown_command", "message": cmd}})
    """
}
