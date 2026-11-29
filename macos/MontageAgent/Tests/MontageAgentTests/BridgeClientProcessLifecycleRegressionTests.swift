import XCTest
import Foundation
import AppKit
import Darwin
@testable import MontageAgent

/// BridgeClient 进程生命周期回归：
/// 真实 App 是“每次请求一个短命 Python 子进程”，历史真实 GUI 现场是：子进程已
/// 退出（ps 消失）但 App 的退出信号未完成、请求仍拖到约 20s 超时——Foundation
/// 内部退出监控（isRunning 轮询 / terminationHandler / waitUntilExit）在打包
/// GUI 下均不可靠。权威退出检测改为内核级 KernelExitMonitor：kqueue EVFILT_PROC
///（NOTE_EXIT|NOTE_EXITSTATUS）+ waitid(WNOWAIT) 探针，独立 POSIX 线程，只观察、
/// 不 wait/reap、不 waitUntilExit；退出状态从 kevent.data 解码，不依赖
/// Process.terminationStatus。生产模式保留 Foundation handler + isRunning 轮询
/// 为 best-effort 冗余；.kernelOnly 模式强制禁用二者，证明内核路径不被 XCTest
/// 环境的 Foundation 信号掩盖。本文件回归覆盖：
/// - 真实 project bridge（scripts/macos_app_bridge.py）+ 真实 python 可执行文件
///   + JSON stdin/stdout 的连续 capabilities/list_runs 请求（MainActor/AppKit）；
/// - .kernelOnly（禁用 Foundation 信号）下的真实 bridge / 超短命退出码 / SIGTERM
///   宽限与 reap；
/// - 正常应答的短命子进程连续/并发快速退出：全部成功且总时长有界；
/// - 立即退出/无应答的短命子进程：快速失败（decode/processFailed），绝不 timedOut；
/// - 超时 SIGTERM 真实宽限、取消无孤儿、drain 期取消的错误优先级。
final class BridgeClientProcessLifecycleRegressionTests: XCTestCase {
    func testLongCanonicalReadbackBudgetIsBoundedAndDoesNotExtendOtherCommands() {
        XCTAssertEqual(BridgeClient.requestTimeout(command: "list_openmontage_jobs"), 600)
        XCTAssertEqual(BridgeClient.requestTimeout(command: "commit_openmontage_final_review"), 600)
        for command in ["capabilities", "list_runs", "prepare_openmontage_edit"] {
            XCTAssertEqual(BridgeClient.requestTimeout(command: command), 20)
        }
        XCTAssertEqual(BridgeClient.requestTimeout(command: "list_openmontage_jobs", override: 0.05), 0.05)
    }

    func testBridgeToolPathPreservesPriorityAndAddsFinderDefaults() {
        XCTAssertEqual(BridgeClient.localToolPath("/custom/bin:/usr/bin:/opt/homebrew/bin"),
                       "/custom/bin:/usr/bin:/opt/homebrew/bin:/usr/local/bin")
        XCTAssertEqual(BridgeClient.localToolPath("/usr/bin::/bin"),
                       "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
    }

    func testKernelExitMonitorWaitsWithoutBusySpinning() async throws {
        var before = rusage()
        XCTAssertEqual(getrusage(RUSAGE_SELF, &before), 0)
        let start = ContinuousClock.now
        _ = try await BridgeClient.runLocalCommand(
            executable: "/bin/sleep", arguments: ["0.6"],
            directory: FileManager.default.temporaryDirectory.path,
            timeout: 3, exitMonitorMode: .kernelOnly)
        var after = rusage()
        XCTAssertEqual(getrusage(RUSAGE_SELF, &after), 0)
        func seconds(_ value: timeval) -> Double {
            Double(value.tv_sec) + Double(value.tv_usec) / 1_000_000
        }
        let cpu = seconds(after.ru_utime) + seconds(after.ru_stime)
            - seconds(before.ru_utime) - seconds(before.ru_stime)
        XCTAssertGreaterThanOrEqual(start.duration(to: .now), .milliseconds(500))
        XCTAssertLessThan(cpu, 0.2, "An idle child must be watched by blocking kqueue, not a closed-fd loop; CPU seconds: \(cpu)")
    }

    private struct BridgePingResult: Decodable {
        let text: String
    }

    private func makeBridgeTestConfig(script: String, scriptName: String, mode: BridgeExitMonitorMode = .kernelAndFoundation) throws -> (client: BridgeClient, tempDir: URL) {
        let tempDir = FileManager.default.temporaryDirectory.appendingPathComponent("montage-bridge-lifecycle-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        let scriptURL = tempDir.appendingPathComponent(scriptName)
        try script.write(to: scriptURL, atomically: true, encoding: .utf8)
        let python = ProcessInfo.processInfo.environment["MONTAGE_AGENT_PYTHON"]
            ?? ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
                .first { FileManager.default.isExecutableFile(atPath: $0) }
            ?? "/usr/bin/python3"
        let config = AppConfiguration(workspaceRoot: tempDir.path, pythonExecutable: python, runRoot: tempDir.appendingPathComponent("runs").path)
        return (BridgeClient(configuration: config, bridgePath: scriptURL.path, exitMonitorMode: mode), tempDir)
    }

    /// The real task list exceeds pipe capacity. Drain the entire response while
    /// watching a child that exits immediately, including the AppKit actor path.
    @MainActor
    func testOneMiBJSONResponseThenImmediateExitInBothMonitorModes() async throws {
        _ = NSApplication.shared
        let payloadSize = 1024 * 1024
        for mode in [BridgeExitMonitorMode.kernelAndFoundation, .kernelOnly] {
            let (client, tempDir) = try makeBridgeTestConfig(
                script: """
                import json, os, sys
                sys.stdin.readline()
                with open("child.pid", "w") as f:
                    f.write(str(os.getpid()))
                sys.stderr.write("e" * (96 * 1024))
                sys.stderr.flush()
                sys.stdout.write(json.dumps({"ok": True, "result": {"text": "x" * (1024 * 1024)}, "error": None}) + "\\n")
                sys.stdout.flush()
                """,
                scriptName: "large_response_exit_bridge.py", mode: mode)
            defer { try? FileManager.default.removeItem(at: tempDir) }
            let start = ContinuousClock.now
            let result = try await client.request("ping", as: BridgePingResult.self, timeout: 5)
            XCTAssertEqual(result.text.utf8.count, payloadSize, "Entire response must survive pipe draining: \(mode)")
            XCTAssertTrue(result.text.allSatisfy { $0 == "x" })
            XCTAssertLessThan(start.duration(to: .now), .seconds(4), "Exited large-response child must complete promptly: \(mode)")
            let pidText = try String(contentsOf: tempDir.appendingPathComponent("child.pid"), encoding: .utf8)
            let pid = try XCTUnwrap(Int32(pidText))
            let reaped = await waitForChildExit(pid: pid, timeout: 3)
            XCTAssertTrue(reaped, "Large-response child must be reaped: \(mode)")
        }
    }

    /// 连续 25 个短命子进程（读一行 → 应答 → 退出）。每个请求给 2s 单请求超时，
    /// 外层总预算 6s。若双信号退出检测（pre-run terminationHandler + isRunning
    /// 轮询）退化让任一请求拖到超时，则 timedOut 计数非零或总时长爆预算 → 失败。
    func testManyShortLivedBridgeProcessesCompleteWithinTotalBudget() async throws {
        let (client, tempDir) = try makeBridgeTestConfig(
            script: """
            import json, sys
            sys.stdin.readline()
            sys.stdout.write(json.dumps({"ok": True, "result": {"text": "pong"}, "error": None}) + "\\n")
            sys.stdout.flush()
            """,
            scriptName: "short_lived_ok_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let start = Date()
        var timedOutCount = 0
        var failures = 0
        for i in 0..<25 {
            do {
                let result = try await client.request("ping", as: BridgePingResult.self, timeout: 2)
                XCTAssertEqual(result.text, "pong")
            } catch let error as BridgeClientError {
                if case .timedOut = error {
                    timedOutCount += 1
                } else {
                    failures += 1
                }
            } catch {
                failures += 1
            }
            _ = i
        }
        let total = Date().timeIntervalSince(start)
        XCTAssertEqual(timedOutCount, 0, "短命子进程连续退出不得让请求拖到超时（竞态）")
        XCTAssertEqual(failures, 0, "正常应答的短命子进程应全部成功")
        XCTAssertLessThan(total, 6, "25 次短命子进程请求总时长应有界（实际 \(total)s）")
    }

    /// 并发 20 个短命子进程（与顺序 stress 互补）：每个 request 都必须成功，
    /// 且总耗时（含并发进程调度开销）有上限，捕捉 terminationHandler 路径下
    /// 并发退出的竞态。
    func testConcurrentShortLivedBridgeProcessesAllSucceedWithinBudget() async throws {
        let (client, tempDir) = try makeBridgeTestConfig(
            script: """
            import json, sys
            sys.stdin.readline()
            sys.stdout.write(json.dumps({"ok": True, "result": {"text": "pong"}, "error": None}) + "\\n")
            sys.stdout.flush()
            """,
            scriptName: "short_lived_ok_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let start = Date()
        var texts: [String] = []
        try await withThrowingTaskGroup(of: String.self) { group in
            for _ in 0..<20 {
                group.addTask {
                    let result = try await client.request("ping", as: BridgePingResult.self, timeout: 3)
                    return result.text
                }
            }
            for try await text in group {
                texts.append(text)
            }
        }
        let total = Date().timeIntervalSince(start)
        XCTAssertEqual(texts.count, 20, "20 个并发短命子进程请求必须全部成功返回")
        XCTAssertTrue(texts.allSatisfy { $0 == "pong" })
        XCTAssertLessThan(total, 8, "20 个并发短命子进程请求总时长应有界（实际 \(total)s）")
    }

    /// 子进程不读 stdin 立即退出（无输出）。request 必须快速失败，绝不挂到超时。
    func testImmediatelyExitingChildFailsFastWithoutTimingOut() async throws {
        let (client, tempDir) = try makeBridgeTestConfig(
            script: "import sys\nsys.exit(0)\n",
            scriptName: "immediate_exit_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let start = Date()
        do {
            _ = try await client.request("ping", as: BridgePingResult.self, timeout: 3)
            XCTFail("无输出的立即退出子进程必须让 request 失败")
        } catch let error as BridgeClientError {
            guard case .timedOut = error else { return }
            XCTFail("立即退出子进程不得 timedOut：\(error.localizedDescription)")
        } catch {
            // DecodingError（空输出）属于快速失败，符合预期。
        }
        XCTAssertLessThan(Date().timeIntervalSince(start), 3, "立即退出子进程必须快速失败")
    }

    /// 子进程延迟退出且无应答：同样必须快速失败（约等于其存活时长），不得串成超时。
    func testLateExitingNonRespondingChildrenDoNotSerializeIntoTimeout() async throws {
        let (client, tempDir) = try makeBridgeTestConfig(
            script: """
            import time, sys
            time.sleep(0.15)
            sys.exit(3)
            """,
            scriptName: "late_exit_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let start = Date()
        var timedOutCount = 0
        for _ in 0..<12 {
            do {
                _ = try await client.request("ping", as: BridgePingResult.self, timeout: 2)
            } catch let error as BridgeClientError {
                if case .timedOut = error { timedOutCount += 1 }
            } catch {
                // 非零退出（processFailed）或空输出 decode 失败：快速失败，符合预期。
            }
        }
        XCTAssertEqual(timedOutCount, 0, "无应答短命子进程不得拖到超时")
        XCTAssertLessThan(Date().timeIntervalSince(start), 5, "12 次无应答请求总时长应有界（实际 \(Date().timeIntervalSince(start))s）")
    }

    // MARK: - 终止语义回归（并发审计补充）

    /// 超时后产品必须发送 SIGTERM 并给予真实宽限（≥0.8s），不得立即 SIGKILL。
    /// 子进程安装 SIGTERM handler：收到 SIGTERM 后记录时间戳、延迟 1.0s 退出。
    /// 若产品 SIGTERM 后立即 SIGKILL，进程在延迟退出前被杀，trace 缺失
    /// DELAYED_EXIT → 失败；SIGTERM→DELAYED_EXIT 间隔必须 ≥0.8s。
    func testTimeoutSendsSIGTERMWithRealGraceBeforeKill() async throws {
        let (client, tempDir) = try makeBridgeTestConfig(
            script: """
            import json, os, signal, sys, time

            BASE = os.path.dirname(os.path.realpath(__file__))
            LOG = os.path.join(BASE, "log")
            os.makedirs(LOG, exist_ok=True)
            TRACE = os.path.join(LOG, "sigterm_trace.log")

            def log(msg):
                with open(TRACE, "a") as f:
                    f.write("%s %f\\n" % (msg, time.time()))

            def handler(signum, frame):
                log("SIGTERM")
                time.sleep(1.0)
                log("DELAYED_EXIT")
                sys.exit(0)

            signal.signal(signal.SIGTERM, handler)

            sys.stdin.readline()
            log("START")
            time.sleep(600)
            """,
            scriptName: "sigterm_grace_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let traceURL = tempDir.appendingPathComponent("log/sigterm_trace.log")

        let start = Date()
        do {
            _ = try await client.request("ping", as: BridgePingResult.self, timeout: 1)
            XCTFail("不响应的子进程必须超时")
        } catch let error as BridgeClientError {
            guard case .timedOut = error else {
                return XCTFail("期望 timedOut，得到：\(error.localizedDescription)")
            }
        } catch {
            return XCTFail("期望 BridgeClientError.timedOut，得到：\(error)")
        }
        XCTAssertLessThan(Date().timeIntervalSince(start), 8, "超时终止流程必须有总预算")

        let trace = (try? String(contentsOf: traceURL, encoding: .utf8)) ?? ""
        let lines = trace.split(separator: "\n").map(String.init)
        XCTAssertTrue(lines.contains { $0.hasPrefix("SIGTERM") }, "产品必须发送 SIGTERM，而非直接 SIGKILL")
        XCTAssertTrue(lines.contains { $0.hasPrefix("DELAYED_EXIT") }, "SIGTERM 后必须给予真实宽限（≥0.8s），不得立即 SIGKILL 打断延迟退出")
        var sigtermTime: Double?
        var exitTime: Double?
        for line in lines {
            let parts = line.split(separator: " ")
            guard parts.count == 2, let t = Double(parts[1]) else { continue }
            if parts[0] == "SIGTERM" { sigtermTime = t }
            if parts[0] == "DELAYED_EXIT" { exitTime = t }
        }
        if let sigtermTime, let exitTime {
            XCTAssertGreaterThanOrEqual(exitTime - sigtermTime, 0.8, "SIGTERM 到允许退出的宽限必须 ≥0.8s（实际 \(exitTime - sigtermTime)s）")
        }
    }

    /// 子进程输出完整响应后保持存活（stdout 写端打开），drain 阻塞在 EOF 前。
    /// 此时取消请求：最终错误必须是 BridgeClientError.cancelled（不是
    /// processFailed/timedOut），且子进程必须被终止并 reap，无遗留。
    func testCancelAfterResponseWrittenBeforeDrainEOFReturnsCancelledAndReapsChild() async throws {
        let (client, tempDir) = try makeBridgeTestConfig(
            script: """
            import json, os, sys, time

            BASE = os.path.dirname(os.path.realpath(__file__))
            LOG = os.path.join(BASE, "log")
            os.makedirs(LOG, exist_ok=True)
            PID_FILE = os.path.join(LOG, "child.pid")

            line = sys.stdin.readline()
            with open(PID_FILE, "w") as f:
                f.write(str(os.getpid()))
            if line:
                req = json.loads(line)
                sys.stdout.write(json.dumps({"ok": True, "result": {"text": "pong"}, "error": None}) + "\\n")
                sys.stdout.flush()
                time.sleep(600)
            """,
            scriptName: "response_then_stay_alive_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let pidURL = tempDir.appendingPathComponent("log/child.pid")
        let start = Date()

        let task = Task { try await client.request("ping", as: BridgePingResult.self, timeout: 60) }
        let childStarted = await waitForFile(pidURL, timeout: 5)
        XCTAssertTrue(childStarted, "子进程应已启动并写出 PID")
        try await Task.sleep(for: .milliseconds(300))
        task.cancel()
        do {
            _ = try await task.value
            XCTFail("取消的请求必须抛错")
        } catch let error as BridgeClientError {
            guard case .cancelled = error else {
                return XCTFail("期望 BridgeClientError.cancelled，得到：\(error.localizedDescription)")
            }
        } catch {
            return XCTFail("期望 BridgeClientError.cancelled，得到：\(error)")
        }

        let pidText = (try? String(contentsOf: pidURL, encoding: .utf8)) ?? ""
        let pid = pid_t(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        XCTAssertGreaterThan(pid, 0, "应能读取子进程 PID")
        let reaped = await waitForChildExit(pid: pid, timeout: 5)
        XCTAssertTrue(reaped, "取消后子进程必须被终止并 reap，无遗留")
        XCTAssertLessThan(Date().timeIntervalSince(start), 15, "取消回归必须有总预算")
    }

    /// 打包 GUI 现象是“子进程已退出却约 20s 超时”，疑似主运行循环被 App
    /// Nap/后台 scene 冻结。退出检测是双信号：pre-run terminationHandler
    /// （Foundation launch 时已注册，不依赖主 run loop）+ detached isRunning
    /// 轮询（与主 run loop / App Nap 解耦，只读观察、不自行为）。本测试初始化
    /// AppKit 并故意不 spin RunLoop.main（模拟冻结的后台场景），断言请求仍即时
    /// 完成。说明：无法在 XCTest 中稳定复现 App Nap（系统级后台调度策略，测试
    /// 进程无 scene 生命周期），此测试作为“退出检测与主 run loop 解耦”的正向守卫。
    @MainActor
    func testBridgeRequestCompletesWithoutMainRunLoopSpinInAppKitEnvironment() async throws {
        _ = NSApplication.shared
        let (client, tempDir) = try makeBridgeTestConfig(
            script: """
            import json, sys
            sys.stdin.readline()
            sys.stdout.write(json.dumps({"ok": True, "result": {"text": "pong"}, "error": None}) + "\\n")
            sys.stdout.flush()
            """,
            scriptName: "appkit_env_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let start = Date()
        let result = try await client.request("ping", as: BridgePingResult.self, timeout: 5)
        XCTAssertEqual(result.text, "pong")
        XCTAssertLessThan(Date().timeIntervalSince(start), 4, "主运行循环冻结环境下请求必须即时完成（实际 \(Date().timeIntervalSince(start))s）")
    }

    // MARK: - 终止语义回归（追加：无 SIGKILL / 无孤儿 / drain 期取消）

    /// 超时后产品必须发送 SIGTERM 并给足真实宽限（≥0.8s），全程不得 SIGKILL
    /// 打断、也不得留下孤儿。子进程安装 SIGTERM handler：收到后记录时间戳、
    /// 延迟约 1.1s 再正常退出（sys.exit(0)）。若产品在宽限内 SIGKILL，子进程
    /// 在写 DELAYED_EXIT 前被杀 → trace 缺失 → 红；若宽限 <0.8s，
    /// SIGTERM→DELAYED_EXIT 间隔断言失败 → 红。请求本身必须报 timedOut。
    func testTimeoutSIGTERMDelayedExitGetsGraceNoKillNoOrphan() async throws {
        let (client, tempDir) = try makeBridgeTestConfig(
            script: """
            import json, os, signal, sys, time

            BASE = os.path.dirname(os.path.realpath(__file__))
            LOG = os.path.join(BASE, "log")
            os.makedirs(LOG, exist_ok=True)
            TRACE = os.path.join(LOG, "grace_trace.log")
            PID_FILE = os.path.join(LOG, "child.pid")

            def log(msg):
                with open(TRACE, "a") as f:
                    f.write("%s %.4f\\n" % (msg, time.time()))

            def handler(signum, frame):
                log("SIGTERM")
                time.sleep(1.1)
                log("DELAYED_EXIT")
                sys.exit(0)

            signal.signal(signal.SIGTERM, handler)

            sys.stdin.readline()
            with open(PID_FILE, "w") as f:
                f.write(str(os.getpid()))
            log("START")
            time.sleep(600)
            """,
            scriptName: "sigterm_grace_no_kill_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let traceURL = tempDir.appendingPathComponent("log/grace_trace.log")
        let pidURL = tempDir.appendingPathComponent("log/child.pid")
        let start = Date()

        do {
            _ = try await client.request("ping", as: BridgePingResult.self, timeout: 2)
            XCTFail("不响应的子进程必须超时")
        } catch let error as BridgeClientError {
            guard case .timedOut = error else {
                return XCTFail("期望 timedOut，得到：\(error.localizedDescription)")
            }
        } catch {
            return XCTFail("期望 BridgeClientError.timedOut，得到：\(error)")
        }
        XCTAssertLessThan(Date().timeIntervalSince(start), 10, "超时终止流程必须有总预算（实际 \(Date().timeIntervalSince(start))s）")

        // 子进程必须被 reap（无孤儿）：进程退出后 kill(pid,0) 必须失败。
        let pidText = (try? String(contentsOf: pidURL, encoding: .utf8)) ?? ""
        let pid = pid_t(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        XCTAssertGreaterThan(pid, 0, "应能读取子进程 PID")
        let reaped = await waitForChildExit(pid: pid, timeout: 5)
        XCTAssertTrue(reaped, "SIGTERM 宽限流程后子进程必须被 reap，无孤儿")

        // DELAYED_EXIT 存在即证明宽限内没有 SIGKILL（SIGKILL 无法被捕获，
        // 若在延迟退出前到达，子进程写不出 DELAYED_EXIT）。
        let trace = (try? String(contentsOf: traceURL, encoding: .utf8)) ?? ""
        let lines = trace.split(separator: "\n").map(String.init)
        XCTAssertTrue(lines.contains { $0.hasPrefix("SIGTERM") }, "产品必须发送 SIGTERM，而非直接 SIGKILL")
        XCTAssertTrue(lines.contains { $0.hasPrefix("DELAYED_EXIT") }, "SIGTERM 后必须给予真实宽限（≥0.8s），不得 SIGKILL 打断延迟退出")
        var sigtermTime: Double?
        var exitTime: Double?
        for line in lines {
            let parts = line.split(separator: " ")
            guard parts.count == 2, let t = Double(parts[1]) else { continue }
            if parts[0] == "SIGTERM" { sigtermTime = t }
            if parts[0] == "DELAYED_EXIT" { exitTime = t }
        }
        if let sigtermTime, let exitTime {
            XCTAssertGreaterThanOrEqual(exitTime - sigtermTime, 0.8, "SIGTERM 到允许退出的宽限必须 ≥0.8s（实际 \(exitTime - sigtermTime)s）")
            XCTAssertLessThanOrEqual(exitTime - sigtermTime, 2.5, "宽限不应远超子进程延迟（实际 \(exitTime - sigtermTime)s）")
        }
    }

    /// 子进程输出合法响应后不关闭 stdout/stderr（fd 保持不 EOF）约 1s 再正常
    /// 退出；在 drain/等待退出阶段取消 Swift 请求。最终错误必须是
    /// BridgeClientError.cancelled（绝不是 processFailed/timedOut），且子进程
    /// 被终止并 reap，无孤儿。总预算有界。
    func testCancelDuringDrainAfterResponseFdsOpenAbout1sReturnsCancelledNoOrphan() async throws {
        let (client, tempDir) = try makeBridgeTestConfig(
            script: """
            import json, os, sys, time

            BASE = os.path.dirname(os.path.realpath(__file__))
            LOG = os.path.join(BASE, "log")
            os.makedirs(LOG, exist_ok=True)
            PID_FILE = os.path.join(LOG, "child.pid")
            MARKER = os.path.join(LOG, "response_written")

            line = sys.stdin.readline()
            with open(PID_FILE, "w") as f:
                f.write(str(os.getpid()))
            if line:
                req = json.loads(line)
                sys.stdout.write(json.dumps({"ok": True, "result": {"text": "pong"}, "error": None}) + "\\n")
                sys.stdout.flush()
                with open(MARKER, "w") as f:
                    f.write("1")
                # 保持 stdout/stderr 读端不 EOF 约 1s：不关闭任何 fd，sleep 后正常退出。
                time.sleep(1.0)
            """,
            scriptName: "response_keep_fds_open_1s_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let markerURL = tempDir.appendingPathComponent("log/response_written")
        let pidURL = tempDir.appendingPathComponent("log/child.pid")
        let start = Date()

        let task = Task { try await client.request("ping", as: BridgePingResult.self, timeout: 15) }
        let responded = await waitForFile(markerURL, timeout: 5)
        XCTAssertTrue(responded, "子进程应在 5s 内写出合法响应")
        try await Task.sleep(for: .milliseconds(200))
        task.cancel()
        do {
            _ = try await task.value
            XCTFail("取消的请求必须抛错")
        } catch let error as BridgeClientError {
            guard case .cancelled = error else {
                return XCTFail("drain 期取消必须得到 BridgeClientError.cancelled，而非 \(error.localizedDescription)")
            }
        } catch {
            return XCTFail("drain 期取消必须得到 BridgeClientError.cancelled，而非 \(error)")
        }

        let pidText = (try? String(contentsOf: pidURL, encoding: .utf8)) ?? ""
        let pid = pid_t(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        XCTAssertGreaterThan(pid, 0, "应能读取子进程 PID")
        let reaped = await waitForChildExit(pid: pid, timeout: 5)
        XCTAssertTrue(reaped, "取消后子进程必须被终止并 reap，无孤儿")
        XCTAssertLessThan(Date().timeIntervalSince(start), 12, "取消回归必须有总预算（实际 \(Date().timeIntervalSince(start))s）")
    }

    /// GUI 场景正向守卫：AppKit 已初始化、请求从 MainActor 发起、连续多次
    /// 请求（不 spin RunLoop.main、不做真实点击/签名）。连续请求必须全部成功
    /// 且总时长有界，验证主线程发起的短命子进程生命周期不随请求次数劣化。
    @MainActor
    func testMainActorAppKitConsecutiveBridgeRequestsAllSucceed() async throws {
        _ = NSApplication.shared
        let (client, tempDir) = try makeBridgeTestConfig(
            script: """
            import json, sys
            sys.stdin.readline()
            sys.stdout.write(json.dumps({"ok": True, "result": {"text": "pong"}, "error": None}) + "\\n")
            sys.stdout.flush()
            """,
            scriptName: "appkit_consecutive_bridge.py"
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let start = Date()
        for _ in 0..<8 {
            let result = try await client.request("ping", as: BridgePingResult.self, timeout: 3)
            XCTAssertEqual(result.text, "pong")
        }
        XCTAssertLessThan(Date().timeIntervalSince(start), 12, "MainActor 连续 8 次请求总时长应有界（实际 \(Date().timeIntervalSince(start))s）")
    }


    // MARK: - 真实 project bridge 回归（scripts/macos_app_bridge.py + 真实 python）

    /// 真实 project bridge：以工作区 scripts/macos_app_bridge.py 作为子进程、
    /// 真实 python 可执行文件、JSON stdin/stdout，从 MainActor（AppKit 已初始化）
    /// 连续发起 capabilities → list_runs → capabilities 三个请求（list_runs 是
    /// list-like JSON 请求，指向临时空 run root，只读、不触碰任何真实 run）。
    /// 若真实 bridge 边界下退出检测退化（子进程已退出但请求拖到超时），本测试
    /// 会 timedOut 或爆总预算 → 红。全部请求必须成功且总时长有界。
    @MainActor
    func testRealProjectBridgeConsecutiveJSONRequestsOnMainActor() async throws {
        _ = NSApplication.shared
        let (workspaceRoot, python) = try realBridgeEnvironment()
        let tempDir = FileManager.default.temporaryDirectory.appendingPathComponent("montage-real-bridge-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let runRoot = tempDir.appendingPathComponent("runs")
        let config = AppConfiguration(workspaceRoot: tempDir.path, pythonExecutable: python, runRoot: runRoot.path)
        let client = BridgeClient(configuration: config, bridgePath: workspaceRoot.appendingPathComponent("scripts/macos_app_bridge.py").path)

        let start = Date()
        let caps1 = try await client.request("capabilities", as: Capabilities.self, timeout: 10)
        XCTAssertTrue(caps1.commands.contains("capabilities"))
        XCTAssertTrue(caps1.commands.contains("list_runs"))
        XCTAssertFalse(caps1.liveResolve)
        XCTAssertFalse(caps1.cloud)

        let runs = try await client.request("list_runs", params: ["workspace_root": .string(tempDir.path), "run_root": .string(runRoot.path)], as: RunListResult.self, timeout: 10)
        let expectedRunRoot = runRoot.resolvingSymlinksInPath().path
        let actualRunRoot = URL(fileURLWithPath: runs.runRoot).resolvingSymlinksInPath().path
        XCTAssertEqual(actualRunRoot, expectedRunRoot, "list_runs 必须回显请求的 run_root")
        XCTAssertEqual(runs.runs.count, 0, "临时空 run root 不应返回任何 run")

        let caps2 = try await client.request("capabilities", as: Capabilities.self, timeout: 10)
        XCTAssertEqual(caps2.commands, caps1.commands, "连续 capabilities 应答必须稳定")
        XCTAssertLessThan(Date().timeIntervalSince(start), 15, "真实 bridge 连续 3 次请求总时长应有界（实际 \(Date().timeIntervalSince(start))s）")
    }

    /// 真实 project bridge 并发请求：3 个并发 capabilities（真实 python 启动 +
    /// JSON 应答），全部必须成功，验证真实 bridge 边界下并发 stdout drain 与
    /// 双信号退出检测不相互干扰。总时长有界。
    func testRealProjectBridgeConcurrentJSONRequestsAllSucceed() async throws {
        let (workspaceRoot, python) = try realBridgeEnvironment()
        let tempDir = FileManager.default.temporaryDirectory.appendingPathComponent("montage-real-bridge-concurrent-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let config = AppConfiguration(workspaceRoot: tempDir.path, pythonExecutable: python, runRoot: tempDir.appendingPathComponent("runs").path)
        let client = BridgeClient(configuration: config, bridgePath: workspaceRoot.appendingPathComponent("scripts/macos_app_bridge.py").path)

        let start = Date()
        let commandCounts = try await withThrowingTaskGroup(of: [String].self) { group in
            for _ in 0..<3 {
                group.addTask {
                    let caps = try await client.request("capabilities", as: Capabilities.self, timeout: 10)
                    return caps.commands
                }
            }
            var all: [[String]] = []
            for try await commands in group { all.append(commands) }
            return all
        }
        XCTAssertEqual(commandCounts.count, 3, "3 个并发真实 bridge 请求必须全部成功")
        XCTAssertTrue(commandCounts.allSatisfy { $0.contains("capabilities") && $0.contains("list_runs") })
        XCTAssertLessThan(Date().timeIntervalSince(start), 15, "3 个并发真实 bridge 请求总时长应有界（实际 \(Date().timeIntervalSince(start))s）")
    }

    /// 对抗回归：真实 python 短命子进程在写出 PID 后立即以退出码 42 + stderr
    /// 文本退出（不读 stdin、不写 stdout），早于任何正常应答窗口。request 必须
    /// 快速失败为 processFailed（错误优先级：退出码 + stderr 内容），绝不
    /// timedOut，且子进程被 reap（无孤儿）。这覆盖“短命子进程已退出但 App 请求
    /// 超时”的最短进程变体：若退出检测失效，本测试会 timedOut/拖预算 → 红。
    func testUltraShortLivedPythonChildExitCodeAndStderrFastFailNoOrphan() async throws {
        let (_, python) = try realBridgeEnvironment()
        let tempDir = FileManager.default.temporaryDirectory.appendingPathComponent("montage-short-exit-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let scriptURL = tempDir.appendingPathComponent("short_exit_42_bridge.py")
        try """
        import os, sys
        LOG = os.path.join(os.path.dirname(os.path.realpath(__file__)), "log")
        os.makedirs(LOG, exist_ok=True)
        with open(os.path.join(LOG, "child.pid"), "w") as f:
            f.write(str(os.getpid()))
        sys.stderr.write("boom-before-poll\\n")
        sys.stderr.flush()
        sys.exit(42)
        """.write(to: scriptURL, atomically: true, encoding: .utf8)
        let config = AppConfiguration(workspaceRoot: tempDir.path, pythonExecutable: python, runRoot: tempDir.appendingPathComponent("runs").path)
        let client = BridgeClient(configuration: config, bridgePath: scriptURL.path)
        let pidURL = tempDir.appendingPathComponent("log/child.pid")
        let start = Date()

        do {
            _ = try await client.request("ping", as: BridgePingResult.self, timeout: 5)
            XCTFail("立即以 42 退出的子进程必须让 request 失败")
        } catch let error as BridgeClientError {
            guard case .processFailed(let message) = error else {
                return XCTFail("期望 processFailed（退出码+stderr），得到：\(error.localizedDescription)")
            }
            XCTAssertTrue(message.contains("42"), "错误必须包含退出码 42（实际：\(message)）")
            XCTAssertTrue(message.contains("boom-before-poll"), "错误必须包含 stderr 文本（实际：\(message)）")
        } catch {
            return XCTFail("期望 BridgeClientError.processFailed，得到：\(error)")
        }
        XCTAssertLessThan(Date().timeIntervalSince(start), 3, "超短命子进程必须快速失败（实际 \(Date().timeIntervalSince(start))s）")

        let pidText = (try? String(contentsOf: pidURL, encoding: .utf8)) ?? ""
        let pid = pid_t(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        XCTAssertGreaterThan(pid, 0, "应能读取子进程 PID")
        let reaped = await waitForChildExit(pid: pid, timeout: 5)
        XCTAssertTrue(reaped, "超短命子进程必须被 reap，无孤儿")
    }

    /// 解析真实 project bridge 环境：从测试文件位置（#filePath 可能是相对路径，
    /// 则改用 cwd）逐级向上查找包含 scripts/macos_app_bridge.py 的工作区根目录，
    /// python 依次取显式测试环境、工作区 venv、Homebrew、系统 python。找不到则跳过，不依赖
    /// 绝对路径。
    private func realBridgeEnvironment() throws -> (workspaceRoot: URL, python: String) {
        var start = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
        if !start.path.hasPrefix("/") {
            start = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
        }
        var workspaceRoot: URL?
        var cursor: URL? = start
        for _ in 0..<10 {
            guard let dir = cursor else { break }
            if FileManager.default.fileExists(atPath: dir.appendingPathComponent("scripts/macos_app_bridge.py").path) {
                workspaceRoot = dir
                break
            }
            let parent = dir.deletingLastPathComponent()
            guard parent != dir else { break }
            cursor = parent
        }
        guard let workspaceRoot else {
            throw XCTSkip("真实 project bridge（scripts/macos_app_bridge.py）不在本测试环境")
        }
        let pythonCandidates = [
            ProcessInfo.processInfo.environment["MONTAGE_AGENT_PYTHON"],
            workspaceRoot.appendingPathComponent(".venv/bin/python").path,
            workspaceRoot.appendingPathComponent(".venv-native-video/bin/python").path,
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
        ].compactMap { $0 }
        guard let python = pythonCandidates.first(where: { FileManager.default.isExecutableFile(atPath: $0) }) else {
            throw XCTSkip("没有可用的真实 python 可执行文件")
        }
        return (workspaceRoot, python)
    }


    // MARK: - .kernelOnly：禁用 Foundation handler + isRunning 轮询，只验证内核 kqueue 监视路径

    /// 真实 project bridge + .kernelOnly：MainActor/AppKit 下连续
    /// capabilities → list_runs → capabilities。Foundation 信号全部禁用，退出
    /// 检测完全依赖内核 kqueue EVFILT_PROC + waitid 探针（不被 XCTest 环境的
    /// Foundation 信号掩盖）。全部请求必须成功且总时长有界。
    @MainActor
    func testKernelOnlyRealProjectBridgeConsecutiveJSONRequestsOnMainActor() async throws {
        _ = NSApplication.shared
        let (workspaceRoot, python) = try realBridgeEnvironment()
        let tempDir = FileManager.default.temporaryDirectory.appendingPathComponent("montage-kernelonly-real-bridge-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let runRoot = tempDir.appendingPathComponent("runs")
        let config = AppConfiguration(workspaceRoot: tempDir.path, pythonExecutable: python, runRoot: runRoot.path)
        let client = BridgeClient(configuration: config, bridgePath: workspaceRoot.appendingPathComponent("scripts/macos_app_bridge.py").path, exitMonitorMode: .kernelOnly)

        let start = Date()
        let caps1 = try await client.request("capabilities", as: Capabilities.self, timeout: 10)
        XCTAssertTrue(caps1.commands.contains("capabilities") && caps1.commands.contains("list_runs"))
        let runs = try await client.request("list_runs", params: ["workspace_root": .string(tempDir.path), "run_root": .string(runRoot.path)], as: RunListResult.self, timeout: 10)
        XCTAssertEqual(runs.runs.count, 0, "临时空 run root 不应返回任何 run")
        let caps2 = try await client.request("capabilities", as: Capabilities.self, timeout: 10)
        XCTAssertEqual(caps2.commands, caps1.commands)
        XCTAssertLessThan(Date().timeIntervalSince(start), 15, "kernelOnly 真实 bridge 连续 3 次请求总时长应有界（实际 \(Date().timeIntervalSince(start))s）")
    }

    /// .kernelOnly + 超短命子进程（run→kqueue 注册竞态的最短进程变体）：真实
    /// python 写出 PID 后立即以退出码 42 + stderr 退出，可能早于 kqueue 注册——
    /// 竞态由 waitid(WNOWAIT) 探针关闭。request 必须快速 processFailed（含
    /// 退出码 42 与 stderr 文本），绝不 timedOut，子进程被 reap。
    func testKernelOnlyUltraShortLivedChildExit42AndStderrFastFailNoOrphan() async throws {
        let (_, python) = try realBridgeEnvironment()
        let tempDir = FileManager.default.temporaryDirectory.appendingPathComponent("montage-kernelonly-short-exit-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let scriptURL = tempDir.appendingPathComponent("short_exit_42_bridge.py")
        try """
        import os, sys
        LOG = os.path.join(os.path.dirname(os.path.realpath(__file__)), "log")
        os.makedirs(LOG, exist_ok=True)
        with open(os.path.join(LOG, "child.pid"), "w") as f:
            f.write(str(os.getpid()))
        sys.stderr.write("boom-before-poll\\n")
        sys.stderr.flush()
        sys.exit(42)
        """.write(to: scriptURL, atomically: true, encoding: .utf8)
        let config = AppConfiguration(workspaceRoot: tempDir.path, pythonExecutable: python, runRoot: tempDir.appendingPathComponent("runs").path)
        let client = BridgeClient(configuration: config, bridgePath: scriptURL.path, exitMonitorMode: .kernelOnly)
        let pidURL = tempDir.appendingPathComponent("log/child.pid")
        let start = Date()

        do {
            _ = try await client.request("ping", as: BridgePingResult.self, timeout: 5)
            XCTFail("立即以 42 退出的子进程必须让 request 失败")
        } catch let error as BridgeClientError {
            guard case .processFailed(let message) = error else {
                return XCTFail("期望 processFailed（退出码+stderr），得到：\(error.localizedDescription)")
            }
            XCTAssertTrue(message.contains("42"), "错误必须包含退出码 42（实际：\(message)）")
            XCTAssertTrue(message.contains("boom-before-poll"), "错误必须包含 stderr 文本（实际：\(message)）")
        } catch {
            return XCTFail("期望 BridgeClientError.processFailed，得到：\(error)")
        }
        XCTAssertLessThan(Date().timeIntervalSince(start), 3, "超短命子进程必须快速失败（实际 \(Date().timeIntervalSince(start))s）")

        let pidText = (try? String(contentsOf: pidURL, encoding: .utf8)) ?? ""
        let pid = pid_t(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        XCTAssertGreaterThan(pid, 0, "应能读取子进程 PID")
        let reaped = await waitForChildExit(pid: pid, timeout: 5)
        XCTAssertTrue(reaped, "超短命子进程必须被 reap，无孤儿")
    }

    /// .kernelOnly + 超时终止语义：禁用 Foundation 信号后，超时必须仍由内核
    /// 监视路径配合 SIGTERM→真实宽限→SIGKILL 完成。子进程安装 SIGTERM handler，
    /// 记录时间戳并延迟 1.1s 退出；若 SIGTERM 后立即 SIGKILL 或宽限不足，
    /// trace 缺失/间隔不足 → 红。请求报 timedOut，子进程被 reap，总预算有界。
    func testKernelOnlyTimeoutSendsSIGTERMWithRealGraceAndReapsChild() async throws {
        let (client, tempDir) = try makeBridgeTestConfig(
            script: """
            import json, os, signal, sys, time

            BASE = os.path.dirname(os.path.realpath(__file__))
            LOG = os.path.join(BASE, "log")
            os.makedirs(LOG, exist_ok=True)
            TRACE = os.path.join(LOG, "grace_trace.log")
            PID_FILE = os.path.join(LOG, "child.pid")

            def log(msg):
                with open(TRACE, "a") as f:
                    f.write("%s %.4f\\n" % (msg, time.time()))

            def handler(signum, frame):
                log("SIGTERM")
                time.sleep(1.1)
                log("DELAYED_EXIT")
                sys.exit(0)

            signal.signal(signal.SIGTERM, handler)

            sys.stdin.readline()
            with open(PID_FILE, "w") as f:
                f.write(str(os.getpid()))
            log("START")
            time.sleep(600)
            """,
            scriptName: "kernelonly_sigterm_grace_bridge.py",
            mode: .kernelOnly
        )
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let traceURL = tempDir.appendingPathComponent("log/grace_trace.log")
        let pidURL = tempDir.appendingPathComponent("log/child.pid")
        let start = Date()

        do {
            _ = try await client.request("ping", as: BridgePingResult.self, timeout: 1)
            XCTFail("不响应的子进程必须超时")
        } catch let error as BridgeClientError {
            guard case .timedOut = error else {
                return XCTFail("期望 timedOut，得到：\(error.localizedDescription)")
            }
        } catch {
            return XCTFail("期望 BridgeClientError.timedOut，得到：\(error)")
        }
        XCTAssertLessThan(Date().timeIntervalSince(start), 10, "超时终止流程必须有总预算")

        let trace = (try? String(contentsOf: traceURL, encoding: .utf8)) ?? ""
        let lines = trace.split(separator: "\n").map(String.init)
        XCTAssertTrue(lines.contains { $0.hasPrefix("SIGTERM") }, "必须发送 SIGTERM，而非直接 SIGKILL")
        XCTAssertTrue(lines.contains { $0.hasPrefix("DELAYED_EXIT") }, "SIGTERM 后必须给予真实宽限，不得立即 SIGKILL 打断延迟退出")
        var sigtermTime: Double?
        var exitTime: Double?
        for line in lines {
            let parts = line.split(separator: " ")
            guard parts.count == 2, let t = Double(parts[1]) else { continue }
            if parts[0] == "SIGTERM" { sigtermTime = t }
            if parts[0] == "DELAYED_EXIT" { exitTime = t }
        }
        if let sigtermTime, let exitTime {
            XCTAssertGreaterThanOrEqual(exitTime - sigtermTime, 0.8, "SIGTERM 到允许退出的宽限必须 ≥0.8s（实际 \(exitTime - sigtermTime)s）")
        }

        let pidText = (try? String(contentsOf: pidURL, encoding: .utf8)) ?? ""
        let pid = pid_t(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        XCTAssertGreaterThan(pid, 0, "应能读取子进程 PID")
        let reaped = await waitForChildExit(pid: pid, timeout: 5)
        XCTAssertTrue(reaped, "SIGTERM 宽限流程后子进程必须被 reap，无孤儿")
    }

    // MARK: - 打包签名安全回归（PYTHONDONTWRITEBYTECODE）

    /// 打包 App 内 Python bridge 位于 Resources/bridge/scripts（已签名 bundle
    /// 内部）：Python 默认在模块旁写 __pycache__/*.pyc，一旦运行即破坏 codesign。
    /// 回归：child 必须显式收到 PYTHONDONTWRITEBYTECODE=1（环境从当前进程继承、
    /// 仅覆盖目标键、不清空其余变量，不经 shell）；fake bridge 报告该变量、
    /// import 同目录临时模块后退出。断言应答文本包含 1 且 PATH 仍在（环境未被
    /// 清空）、Python 层面 dont_write_bytecode=1、临时模块导入成功（probe=42）、
    /// 脚本目录无任何 __pycache__/.pyc。python 与打包 App 一致（优先 venv 真实
    /// CPython：字节码写在模块旁，即打包后的 Resources/bridge/scripts/__pycache__；
    /// CLT python 自带 com.apple.python 缓存前缀，会写到 ~/Library/Caches，无法
    /// 作为文件系统证据）。两种退出监视模式都跑一遍，证明环境设置在 kernelOnly
    /// 与生产路径一致，不破坏退出监视生命周期。
    func testChildGetsPYTHONDONTWRITEBYTECODEAndWritesNoPycInScriptDir() async throws {
        let (_, python) = try realBridgeEnvironment()
        for mode in [BridgeExitMonitorMode.kernelAndFoundation, .kernelOnly] {
            let tempDir = FileManager.default.temporaryDirectory.appendingPathComponent("montage-pyc-\(UUID().uuidString)")
            try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
            defer { try? FileManager.default.removeItem(at: tempDir) }
            let scriptURL = tempDir.appendingPathComponent("pyc_disabled_probe_bridge.py")
            try """
                import json, os, sys
                import cache_probe_module
                line = sys.stdin.readline()
                if line:
                    sys.stdout.write(json.dumps({"ok": True, "result": {"text": "pyc_disabled=%s path_present=%s dont_write=%s probe=%s" % (
                        os.environ.get("PYTHONDONTWRITEBYTECODE", "<missing>"),
                        "1" if os.environ.get("PATH") else "0",
                        "1" if sys.dont_write_bytecode else "0",
                        cache_probe_module.PROBE,
                    )}, "error": None}) + "\\n")
                    sys.stdout.flush()
                sys.exit(0)
                """.write(to: scriptURL, atomically: true, encoding: .utf8)
            try "PROBE = 42\n".write(to: tempDir.appendingPathComponent("cache_probe_module.py"), atomically: true, encoding: .utf8)
            let config = AppConfiguration(workspaceRoot: tempDir.path, pythonExecutable: python, runRoot: tempDir.appendingPathComponent("runs").path)
            let client = BridgeClient(configuration: config, bridgePath: scriptURL.path, exitMonitorMode: mode)

            let start = Date()
            let result = try await client.request("ping", as: BridgePingResult.self, timeout: 5)
            XCTAssertEqual(result.text, "pyc_disabled=1 path_present=1 dont_write=1 probe=42", "child 必须收到 PYTHONDONTWRITEBYTECODE=1、其余环境保留且 Python 层面禁用字节码（mode \(mode)）")
            XCTAssertLessThan(Date().timeIntervalSince(start), 4, "环境回归请求必须即时完成（mode \(mode)）")

            let pycacheDir = tempDir.appendingPathComponent("__pycache__")
            XCTAssertFalse(FileManager.default.fileExists(atPath: pycacheDir.path), "import 临时模块后不得生成 __pycache__（mode \(mode)）")
            let pycArtifacts = ((try? FileManager.default.contentsOfDirectory(atPath: tempDir.path)) ?? [])
                .filter { $0.hasSuffix(".pyc") || $0.hasSuffix(".pyo") }
            XCTAssertTrue(pycArtifacts.isEmpty, "import 临时模块后不得生成 .pyc/.pyo（mode \(mode)）：\(pycArtifacts)")
        }
    }

    private func waitForFile(_ url: URL, timeout: TimeInterval) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if FileManager.default.fileExists(atPath: url.path) { return true }
            try? await Task.sleep(for: .milliseconds(20))
        }
        return FileManager.default.fileExists(atPath: url.path)
    }

    private func waitForChildExit(pid: pid_t, timeout: TimeInterval) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if kill(pid, 0) != 0 { return true }
            try? await Task.sleep(for: .milliseconds(50))
        }
        return kill(pid, 0) != 0
    }

}
