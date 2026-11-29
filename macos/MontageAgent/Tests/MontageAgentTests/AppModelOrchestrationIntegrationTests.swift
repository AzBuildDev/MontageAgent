import XCTest
import Foundation
import SwiftUI
import AppKit
@testable import MontageAgent

/// B2b AppModel × 共享 orchestration Store 接线集成测试：
/// - AppModel 持有唯一 orchestrationStore，workspace 变化同步 store 并清 stale run；
/// - 所有可信 RunSummary commit 走同一投影，非法/不自洽投影 fail closed 清空；
/// - inspect 与 Agent readback 的 run A 迟到响应不投影到 run B；
/// - Agent readback 只接受精确 mcp__montage-engine__ 闭集，canonical inspect
///   精确一致才 commit；list/capabilities 无 projection 只读 reload 不选择 run；
/// - Engine health 只有成功的 montage_capabilities readback 可标 ready，
///   Bridge/App load 成功不算，失败工具不擅自标 unavailable。
///
/// 全部由临时 fake bridge（<temp>/scripts/macos_app_bridge.py）驱动，不触真实
/// Resolve；UserDefaults 沿用现有 restore 模式，不污染真实配置。
final class AppModelOrchestrationIntegrationTests: XCTestCase {
    private static let captureContinuationBridge = """
    import json, pathlib, sys, time
    request=json.loads(sys.stdin.readline()); command=request['command']
    root=pathlib.Path(request['params']['workspace_root']); log=root/'log'
    source='openmontage-app-'+'1'*32; target='openmontage-app-'+'2'*32; other='openmontage-app-'+'3'*32
    def job(identity):
        row={'job_id':identity,'plan_path':str(root/'work'/identity/'assembly-plan.json'),'plan_sha256':'a'*64,
            'status':'assembled_pending_audio_render','shot_count':9,'duration_seconds':30,'deferred_components':[],
            'semantic_confirmation_required':False,'resolve_backend':'blackmagic-official-stdio-v1',
            'project_id':'p','working_timeline_id':'t'}
        if identity==source:
            row['capture_continuation_state']='published' if (log/'created').exists() else 'required'
            if (log/'created').exists():row['capture_continuation_job_id']=target
        if identity==target:row['capture_continuation_source_job_id']=source
        return row
    with (log/'continuation-commands').open('a') as f:f.write(command+'\\n')
    if command=='list_openmontage_jobs':
        rows=[job(source),job(other)]
        if (log/'created').exists():rows.append(job(target))
        print(json.dumps({'ok':True,'result':{'jobs':rows,'native_write_pending':False},'error':None}))
    elif command=='create_openmontage_capture_continuation':
        (log/'started').touch()
        if (log/'delay').exists():time.sleep(0.3)
        (log/'created').touch()
        result={'status':'independent_capture_continuation_ready','source_job_id':source,'job_id':target,
            'plan_path':str(root/'work'/target/'assembly-plan.json'),'plan_sha256':'a'*64,'native_operations':0,
            'old_capture_retry_allowed':False,'picture_approved':False,'final_film':False}
        if (log/'foreign').exists():result['source_job_id']=other
        print(json.dumps({'ok':True,'result':result,'error':None}))
    else:print(json.dumps({'ok':False,'result':None,'error':{'code':'unexpected','message':command}}))
    """

    @MainActor
    func testCaptureContinuationSelectsOnlyExactReturnedIndependentTask() async throws {
        let (model,_,directory)=try makeFixture(script:Self.captureContinuationBridge)
        defer { try? FileManager.default.removeItem(at:directory) }
        await model.refreshOpenMontageJobs()
        let source=try XCTUnwrap(model.openMontageJobs.first { $0.captureContinuationState == "required" })
        model.openMontageWorkbenchSelection.select(source.id,in:model.openMontageJobs)
        let result=await model.createOpenMontageCaptureContinuation(source)
        XCTAssertTrue(result)
        XCTAssertEqual(model.currentOpenMontageJob?.id,"openmontage-app-"+String(repeating:"2",count:32))
        XCTAssertEqual(model.currentOpenMontageJob?.captureContinuationSourceJobID,source.id)
        XCTAssertEqual(model.nativeWritePending,false)
        XCTAssertNil(model.message)
        let commands=try String(contentsOf:directory.appendingPathComponent("log/continuation-commands"))
        XCTAssertEqual(commands.components(separatedBy:"create_openmontage_capture_continuation").count-1,1)
        XCTAssertFalse(commands.contains("inspect_openmontage_picture"))
    }

    @MainActor
    func testCaptureContinuationRejectsForeignLineageAndKeepsVisibleError() async throws {
        let (model,_,directory)=try makeFixture(script:Self.captureContinuationBridge)
        defer { try? FileManager.default.removeItem(at:directory) }
        await model.refreshOpenMontageJobs()
        let source=try XCTUnwrap(model.openMontageJobs.first { $0.captureContinuationState == "required" })
        model.openMontageWorkbenchSelection.select(source.id,in:model.openMontageJobs)
        try Data().write(to:directory.appendingPathComponent("log/foreign"))
        let result=await model.createOpenMontageCaptureContinuation(source)
        XCTAssertFalse(result);XCTAssertEqual(model.currentOpenMontageJob?.id,source.id)
        XCTAssertTrue(model.message?.contains("不一致") == true)
    }

    @MainActor
    func testAgentContinuationCompletionReadsCanonicalRelationWithoutRepeatingCreation() async throws {
        let (model,store,directory)=try makeFixture(script:Self.captureContinuationBridge)
        defer { try? FileManager.default.removeItem(at:directory) }
        await model.refreshOpenMontageJobs()
        let source=try XCTUnwrap(model.openMontageJobs.first { $0.captureContinuationState == "required" })
        model.openMontageWorkbenchSelection.select(source.id,in:model.openMontageJobs)
        try Data().write(to:directory.appendingPathComponent("log/created"))
        await model.handleAgentToolFinished(toolName:AppModel.MontageEngineTool.serverPrefix+"montage_create_openmontage_capture_continuation",
            projection:MontageRunProjection(runID:"foreign-run",nextAction:"complete",approvalGate:nil))
        XCTAssertEqual(model.currentOpenMontageJob?.id,"openmontage-app-"+String(repeating:"2",count:32))
        XCTAssertNil(store.state.runProjection)
        let commands=try String(contentsOf:directory.appendingPathComponent("log/continuation-commands"))
        XCTAssertFalse(commands.contains("create_openmontage_capture_continuation"))
        XCTAssertFalse(commands.contains("inspect_openmontage_picture"))
    }

    @MainActor
    func testCaptureContinuationRejectsLateSelectionAndConfigurationRoundTrips() async throws {
        for changeConfiguration in [false,true] {
            let (model,_,directory)=try makeFixture(script:Self.captureContinuationBridge)
            defer { try? FileManager.default.removeItem(at:directory) }
            await model.refreshOpenMontageJobs()
            let source=try XCTUnwrap(model.openMontageJobs.first { $0.captureContinuationState == "required" })
            let other=try XCTUnwrap(model.openMontageJobs.first { $0.id != source.id })
            model.openMontageWorkbenchSelection.select(source.id,in:model.openMontageJobs)
            try Data().write(to:directory.appendingPathComponent("log/delay"))
            let pending=Task { await model.createOpenMontageCaptureContinuation(source) }
            let deadline=Date().addingTimeInterval(3)
            while !FileManager.default.fileExists(atPath:directory.appendingPathComponent("log/started").path),Date()<deadline {
                try await Task.sleep(nanoseconds:10_000_000)
            }
            XCTAssertTrue(FileManager.default.fileExists(atPath:directory.appendingPathComponent("log/started").path))
            if changeConfiguration {
                let old=model.configuration;var changed=old;changed.runRoot += "-changed"
                model.configuration=changed;model.configuration=old
            } else {
                model.openMontageWorkbenchSelection.select(other.id,in:model.openMontageJobs)
                model.openMontageWorkbenchSelection.select(source.id,in:model.openMontageJobs)
            }
            let result=await pending.value
            XCTAssertFalse(result)
            XCTAssertNotEqual(model.currentOpenMontageJob?.id,"openmontage-app-"+String(repeating:"2",count:32))
        }
    }

    // MARK: - 夹具

    @MainActor
    private func makeFixture(script: String, store: MontageOrchestrationStore? = nil) throws -> (model: AppModel, store: MontageOrchestrationStore, tempDir: URL) {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-b2b-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: tempDir.appendingPathComponent("runs"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: tempDir.appendingPathComponent("log"), withIntermediateDirectories: true)
        try script.write(to: tempDir.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let python = ["/usr/bin/python3", "/opt/homebrew/bin/python3"].first { FileManager.default.isExecutableFile(atPath: $0) } ?? "/usr/bin/python3"
        let defaults = UserDefaults.standard
        let oldWorkspace = defaults.object(forKey: "montage.workspaceRoot")
        let oldPython = defaults.object(forKey: "montage.pythonExecutable")
        let oldRunRoot = defaults.object(forKey: "montage.runRoot")
        defaults.set(tempDir.path, forKey: "montage.workspaceRoot")
        defaults.set(python, forKey: "montage.pythonExecutable")
        defaults.set(tempDir.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        let resolvedStore = store ?? MontageOrchestrationStore()
        let model = AppModel(store: resolvedStore)
        restoreDefault(defaults, key: "montage.workspaceRoot", old: oldWorkspace)
        restoreDefault(defaults, key: "montage.pythonExecutable", old: oldPython)
        restoreDefault(defaults, key: "montage.runRoot", old: oldRunRoot)
        return (model, resolvedStore, tempDir)
    }

    private func restoreDefault(_ defaults: UserDefaults, key: String, old: Any?) {
        if let old { defaults.set(old, forKey: key) } else { defaults.removeObject(forKey: key) }
    }

    @MainActor
    private func makeSummary(runID: String, nextAction: String) -> RunSummary {
        RunSummary(
            runID: runID,
            mode: "create",
            productionProfile: "story_montage",
            executionContext: "production",
            currentStage: "intake",
            nextAction: nextAction,
            truthStatus: "local_contract_pending",
            gaps: [],
            stages: ["intake": StageSummary(status: "pending", evidenceContext: "none", gaps: [], artifactKinds: [], artifactSummaries: [])],
            approvalHistory: [],
            checkpointCount: 0,
            manifestPath: nil
        )
    }

    private func waitForFile(_ url: URL, timeout: TimeInterval = 6) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if FileManager.default.fileExists(atPath: url.path) { return true }
            try? await Task.sleep(for: .milliseconds(20))
        }
        return FileManager.default.fileExists(atPath: url.path)
    }

    private func commandsLog(_ tempDir: URL) -> [String] {
        let url = tempDir.appendingPathComponent("log/commands.log")
        guard let content = try? String(contentsOf: url, encoding: .utf8) else { return [] }
        return content.split(separator: "\n").map(String.init)
    }

    private func writeOverride(_ tempDir: URL, runID: String, nextAction: String) throws {
        let payload = """
        {"run_id": "\(runID)", "mode": "create", "production_profile": "story_montage",
         "execution_context": "production", "current_stage": "intake",
         "next_action": "\(nextAction)", "truth_status": "local_contract_pending",
         "gaps": [], "stages": {"intake": {"status": "pending", "evidence_context": "none",
         "gaps": [], "artifact_kinds": [], "artifact_summaries": []}},
         "approval_history": [], "checkpoint_count": 0,
         "manifest_path": "\(tempDir.appendingPathComponent("runs/\(runID)/manifest.json").path)"}
        """
        try payload.write(to: tempDir.appendingPathComponent("log/override_\(runID).json"), atomically: true, encoding: .utf8)
    }

    private func writePhase18AReadyOverride(_ tempDir: URL, runID: String) throws {
        let payload = """
        {"run_id":"\(runID)","mode":"create","production_profile":"story_montage",
         "execution_context":"production","current_stage":"phase18a",
         "next_action":"attach_phase18a_execution_artifacts","truth_status":"local_contract_pending",
         "gaps":[],"stages":{"phase18a":{"status":"pending","evidence_context":"pending_review",
         "gaps":[],"artifact_kinds":[],"artifact_summaries":[]}},"approval_history":[],
         "checkpoint_count":0,"manifest_path":null,
         "phase18a_live_status":{"execution_context":"production","receipt_status":"dry_run_verified",
         "phase_status":"pending","evidence_context":"pending_review","verified":false,
         "ready_for_controlled_execution":true,"manifest_sha256":"\(String(repeating: "a", count: 64))",
         "request_sha256":"\(String(repeating: "d", count: 64))","live_state":"ready_for_controlled_execution",
         "original_timeline_id":"original-id","original_timeline_name":"Original",
         "duplicate_timeline_id":"duplicate-id","duplicate_timeline_name":"Duplicate",
         "requires_explicit_human_confirmation":true,"ephemeral_confirm_token_required":true,
         "confirm_token_persisted":false,"live_executor":"davinci-resolve-pro"}}
        """
        try payload.write(
            to: tempDir.appendingPathComponent("log/override_\(runID).json"),
            atomically: true,
            encoding: .utf8
        )
    }

    // MARK: - fake bridge 脚本

    /// 记录所有命令；inspect_run 支持按 run 阻塞（log/inspect_wait + log/go）；
    /// summary 可由 log/override_<run_id>.json 覆盖。
    private static let fakeBridgeScript = """
    import json, os, sys, time

    BASE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    LOG_DIR = os.path.join(BASE, "log")
    COMMANDS = os.path.join(LOG_DIR, "commands.log")
    INSPECT_WAIT = os.path.join(LOG_DIR, "inspect_wait")
    INSPECT_BLOCKED = os.path.join(LOG_DIR, "inspect_blocked")
    LIST_WAIT = os.path.join(LOG_DIR, "list_wait")
    LIST_BLOCKED = os.path.join(LOG_DIR, "list_blocked")
    FAIL_LIST = os.path.join(LOG_DIR, "fail_list")
    GO = os.path.join(LOG_DIR, "go")

    def respond(payload):
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.stdout.flush()

    def trace(cmd):
        try:
            with open(COMMANDS, "a") as f:
                f.write(cmd + "\\n")
        except Exception:
            pass

    def default_summary(run_id):
        return {"run_id": run_id, "mode": "create", "production_profile": "story_montage",
                "execution_context": "production", "current_stage": "intake",
                "next_action": "await_approval:intake", "truth_status": "local_contract_pending",
                "gaps": [], "stages": {"intake": {"status": "pending", "evidence_context": "none",
                "gaps": [], "artifact_kinds": [], "artifact_summaries": []}},
                "approval_history": [], "checkpoint_count": 0,
                "manifest_path": os.path.join(BASE, "runs", run_id, "manifest.json")}

    def summary_for(run_id):
        override = os.path.join(LOG_DIR, "override_%s.json" % run_id)
        try:
            with open(override) as f:
                return json.load(f)
        except Exception:
            return default_summary(run_id)

    def capabilities():
        trace("capabilities")
        respond({"ok": True, "result": {"bridge_version": "test-fake", "workspace_root": BASE,
            "default_run_root": os.path.join(BASE, "runs"), "commands": ["capabilities", "list_runs", "inspect_run"],
            "modes": ["create"], "profiles": ["story_montage"], "live_resolve": False, "cloud": False}, "error": None})

    def list_runs():
        trace("list_runs")
        if os.path.exists(LIST_WAIT):
            try:
                with open(LIST_BLOCKED, "a") as f:
                    f.write("blocked\\n")
            except Exception:
                pass
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if os.path.exists(GO):
                    break
                time.sleep(0.02)
        if os.path.exists(FAIL_LIST):
            respond({"ok": False, "result": None, "error": {"code": "list_failed", "message": "注入 list_runs 失败"}})
            return
        respond({"ok": True, "result": {"run_root": os.path.join(BASE, "runs"),
            "runs": [summary_for("run-a"), summary_for("run-b")]}, "error": None})

    def inspect_run(run_id):
        trace("inspect_run:" + run_id)
        try:
            wait_for = open(INSPECT_WAIT).read().strip()
        except Exception:
            wait_for = ""
        if wait_for and run_id == wait_for:
            try:
                with open(INSPECT_BLOCKED, "a") as f:
                    f.write(run_id + "\\n")
            except Exception:
                pass
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if os.path.exists(GO):
                    break
                time.sleep(0.02)
        respond({"ok": True, "result": summary_for(run_id), "error": None})

    line = sys.stdin.readline()
    if line:
        req = json.loads(line)
        cmd = req.get("command", "")
        params = req.get("params", {})
        if cmd == "capabilities":
            capabilities()
        elif cmd == "list_runs":
            list_runs()
        elif cmd == "inspect_run":
            inspect_run(params.get("run_id", ""))
        elif cmd == "create_reference_run":
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            summary = default_summary(params["run_id"])
            summary["mode"] = params["mode"]
            summary["production_profile"] = params["profile"]
            respond({"ok": True, "result": summary, "error": None})
        elif cmd == "bind_local_production_source":
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            if os.path.exists(os.path.join(LOG_DIR, "local_source_wait")):
                open(os.path.join(LOG_DIR, "local_source_blocked"), "w").write("waiting")
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline and not os.path.exists(os.path.join(LOG_DIR, "local_source_go")):
                    time.sleep(0.02)
            respond({"ok":True,"error":None,"result":{"workspace":BASE,
                "database_path":BASE+"/semantic_databases/local-verified/current/semantic-index.sqlite",
                "contract_path":BASE+"/semantic_databases/local-verified/current/LOCAL.json",
                "database_sha256":"a"*64,"contract_sha256":"b"*64,"media_root":os.path.realpath(params["media_root"])}})
        elif cmd in ("inspect_resolve_connection", "connect_resolve_connection"):
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            if os.path.exists(os.path.join(LOG_DIR, "direct_connection_wait")):
                open(os.path.join(LOG_DIR, "direct_connection_blocked"), "w").write("waiting")
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline and not os.path.exists(os.path.join(LOG_DIR, "direct_connection_go")):
                    time.sleep(0.02)
            direct={"format":"montage-resolve-connection-1",
                "workspace":BASE,"backend":"blackmagic-official-stdio-v1","state":"connected","message":"read only",
                "read_verified":True,"write_ready":False,"write_capabilities":[],
                "plan_path":params.get("plan_path"),"plan_sha256":params.get("plan_sha256"),
                "project_id":"p","project_name":"parent","timeline_id":"t","timeline_name":"timeline",
                "native_write_pending":False,"production_commands":["execute_openmontage_edit"]}
            override=os.path.join(LOG_DIR,"direct_connection_override.json")
            if os.path.exists(override):
                direct.update(json.load(open(override)))
            respond({"ok":True,"error":None,"result":direct})
        elif cmd in ("inspect_internal_resolve_connection", "prepare_internal_resolve_connection", "verify_internal_resolve_connection", "prepare_failed_assembly_readback"):
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            config = json.load(open(os.path.join(LOG_DIR, "connection_fixture.json")))
            phase = os.path.join(LOG_DIR, "connection_phase")
            current = open(phase).read() if os.path.exists(phase) else "stopped"
            if config.get("recovery_fixture"):
                terminal = config.get("already_isolated", False)
                if cmd == "prepare_failed_assembly_readback":
                    current = "awaiting_verification"
                    open(phase, "w").write(current)
                elif cmd == "verify_internal_resolve_connection":
                    current = "verified"
                    open(phase, "w").write(current)
                elif cmd == "inspect_internal_resolve_connection" and current == "verified":
                    counter_path = os.path.join(LOG_DIR, "recovery_inspections")
                    counter = int(open(counter_path).read()) + 1 if os.path.exists(counter_path) else 1
                    open(counter_path, "w").write(str(counter))
                    if config.get("fail_readback_inspect"):
                        respond({"ok":False,"result":None,"error":{"code":"injected","message":"readback status unavailable"}})
                        sys.exit(0)
                    time.sleep(config.get("readback_inspect_delay", 0))
                    terminal = counter >= config.get("terminal_after", 2)
                state = "verified" if terminal else ("outcome_unknown" if current == "stopped" else current)
                respond({"ok":True,"error":None,"result":{"format":"montage-internal-connection-1",
                    "workspace":BASE,"state":state,"message":"isolated" if terminal else "host still stopping",
                    "can_prepare":terminal,"can_verify":not terminal and state in ("awaiting_verification", "verified"),
                    "can_install":False,"can_cancel":False,"plan_path":config["parent"],
                    "request_count":1,"unresolved_count":1 if state=="outcome_unknown" else 0,
                    "recovery_scope":"independent_fresh_task" if terminal else None}})
                sys.exit(0)
            if cmd == "prepare_internal_resolve_connection":
                if config.get("fail_prepare"):
                    respond({"ok":False,"result":None,"error":{"code":"injected","message":"prepare failed"}})
                    sys.exit(0)
                current = "awaiting_verification"
                open(phase, "w").write(current)
                if os.path.exists(os.path.join(LOG_DIR, "connection_wait")):
                    open(os.path.join(LOG_DIR, "connection_blocked"), "w").write("waiting")
                    deadline = time.monotonic() + 6
                    while time.monotonic() < deadline and not os.path.exists(os.path.join(LOG_DIR, "connection_go")):
                        time.sleep(0.02)
            elif cmd == "verify_internal_resolve_connection":
                if config.get("fail_verify"):
                    open(phase, "w").write("outcome_unknown")
                    respond({"ok":False,"result":None,"error":{"code":"injected","message":"verification failed after start"}})
                    sys.exit(0)
                current = "verified"
                open(phase, "w").write(current)
            state = config.get("inspect_state", current) if cmd == "inspect_internal_resolve_connection" else current
            path = config["parent"] if state in ("stopped", "outcome_unknown") else config["child"]
            respond({"ok":True,"error":None,"result":{"format":"montage-internal-connection-1",
                "workspace":BASE,"state":state,"message":"fixture", "can_prepare":state=="stopped",
                "can_verify":state in ("awaiting_verification", "verified"),"can_install":False,"can_cancel":False,
                "plan_path":path,"request_count":0,"unresolved_count":1 if state=="outcome_unknown" else 0,
                "session_id":"origin" if state=="stopped" else "replacement",
                "assembly_handoff":config.get("assembly_handoff") if state=="stopped" else None}})
        elif cmd == "list_openmontage_jobs":
            trace("list_openmontage_jobs")
            if os.path.exists(os.path.join(LOG_DIR, "jobs_wait")):
                with open(os.path.join(LOG_DIR, "jobs_blocked"), "w") as f:
                    f.write("waiting")
                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline and not os.path.exists(os.path.join(LOG_DIR, "jobs_go")):
                    time.sleep(0.02)
            if os.path.exists(os.path.join(LOG_DIR, "jobs_fail")):
                respond({"ok":False,"result":None,"error":{"code":"job_read_failed","message":"fixture cannot read tasks"}})
                sys.exit(0)
            if os.path.exists(os.path.join(LOG_DIR, "jobs_empty")):
                respond({"ok":True,"result":{"jobs":[]},"error":None})
                sys.exit(0)
            override = os.path.join(LOG_DIR, "jobs_override.json")
            if os.path.exists(override):
                with open(override) as f:
                    respond({"ok":True,"result":json.load(f),"error":None})
                sys.exit(0)
            music_job = os.path.join(LOG_DIR, "music_job.json")
            if os.path.exists(music_job):
                with open(music_job) as f:
                    respond({"ok":True,"result":{"jobs":[json.load(f)]},"error":None})
                sys.exit(0)
            respond({"ok":True,"result":{"jobs":[{"job_id":"openmontage-app-test",
                "plan_path":os.path.join(BASE,"work/openmontage-app-test/assembly-plan.json"),
                "plan_sha256":"a"*64,"status":"assembly_plan_ready","shot_count":6,
                "duration_seconds":25.25,"deferred_components":["end_tag"],
                "semantic_confirmation_required":False,"project_name":None,"timeline_name":None,
                "project_export":None}]},"error":None})
        elif cmd in ("inspect_openmontage_audio_separation_runtime", "prepare_openmontage_audio_separation_runtime"):
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            if os.path.exists(os.path.join(LOG_DIR, "delay_audio_separation")):
                open(os.path.join(LOG_DIR, "audio_separation_started"), "w").close()
                time.sleep(0.25)
            respond({"ok":True,"result":{"available":True,"message":"fixture configured"},"error":None})
        elif cmd in ("prepare_openmontage_music", "prepare_openmontage_reference_music"):
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            respond({"ok":True,"result":{"status":"soundtrack_ready_for_listening"},"error":None})
        elif cmd == "new_openmontage_music_version":
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            with open(os.path.join(LOG_DIR, "music_job.json")) as f:
                parent = json.load(f)
            if os.path.exists(os.path.join(LOG_DIR, "revision_fail")):
                if os.path.exists(os.path.join(LOG_DIR, "revision_fail_readback")):
                    open(os.path.join(LOG_DIR, "jobs_fail"), "w").close()
                respond({"ok":False,"result":None,"error":{"code":"revision_failed","message":"retained uncertain revision"}})
                sys.exit(0)
            child = dict(parent, job_id="revision-child", revision_parent_job_id=parent["job_id"],
                plan_path=os.path.join(BASE,"work/revision-child/assembly-plan.json"),
                picture_check_status="pending", final_status=None, final_audio_mode=None, music_apply_status=None)
            jobs = [parent, child]
            other = os.path.join(LOG_DIR, "revision_other.json")
            if os.path.exists(other):
                with open(other) as f:
                    jobs.append(json.load(f))
            if not os.path.exists(os.path.join(LOG_DIR, "revision_missing_child")):
                with open(os.path.join(LOG_DIR, "jobs_override.json"), "w") as f:
                    json.dump({"jobs":jobs}, f)
            respond({"ok":True,"result":{"job_id":"revision-child"},"error":None})
        elif cmd == "prepare_openmontage_style":
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            respond({"ok":True,"result":{"status":"style_prepared_pending_execution"},"error":None})
        elif cmd in ("inspect_openmontage_retimes", "prepare_openmontage_retimes", "execute_openmontage_retimes"):
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            with open(os.path.join(LOG_DIR, "music_job.json")) as f:
                parent = json.load(f)
            if os.path.exists(os.path.join(LOG_DIR, "retime_wait")):
                open(os.path.join(LOG_DIR, "retime_blocked"), "w").close()
                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline and not os.path.exists(os.path.join(LOG_DIR, "retime_go")):
                    time.sleep(0.02)
            if os.path.exists(os.path.join(LOG_DIR, "retime_fail")):
                parent["retime_execution_status"] = "failed_requires_inspection"
                with open(os.path.join(LOG_DIR, "music_job.json"), "w") as f:
                    json.dump(parent, f)
                if os.path.exists(os.path.join(LOG_DIR, "retime_fail_readback")):
                    open(os.path.join(LOG_DIR, "jobs_fail"), "w").close()
                respond({"ok":False,"result":None,"error":{"code":"retime_failed","message":"retained uncertain speed import"}})
                sys.exit(0)
            if cmd == "inspect_openmontage_retimes":
                identity = "other-timeline" if os.path.exists(os.path.join(LOG_DIR, "retime_wrong_identity")) else parent["working_timeline_id"]
                respond({"ok":True,"result":{"job_id":parent["job_id"],"plan_sha256":parent["plan_sha256"],
                    "working_timeline":{"id":identity,"name":parent["timeline_name"]},"cuts":[
                        {"cut":cut,"source_path":"/source/video.mp4","record_duration_frames":240,"options":[
                            {"id":"half","label":"0.5x","request":{"cut":cut,"speed":0.5},"segment_speeds":[0.5],"sample_count":3}]
                        } for cut in range(1,parent["shot_count"]+1)]},"error":None})
            elif cmd == "prepare_openmontage_retimes":
                parent.update(retime_preparation_status="retime_prepared_pending_native_import",
                    retime_receipt_path=os.path.join(BASE,"retime-new/operation.json"),retime_prepared_count=len(params["requests"]))
                with open(os.path.join(LOG_DIR, "music_job.json"), "w") as f:
                    json.dump(parent, f)
                respond({"ok":True,"result":{"status":"retime_prepared_pending_native_import"},"error":None})
            else:
                parent.update(retime_execution_status="retime_variant_pending_review",retime_job_id="retime-child")
                child = dict(parent,job_id="retime-child",is_retime_variant=True,picture_check_status=None,
                    plan_path=os.path.join(BASE,"work/retime-child/assembly-plan.json"),
                    retime_preparation_status=None,retime_execution_status=None,retime_job_id=None)
                jobs = [parent] if os.path.exists(os.path.join(LOG_DIR, "retime_missing_child")) else [parent,child]
                other = os.path.join(LOG_DIR, "retime_other.json")
                if os.path.exists(other):
                    with open(other) as f:
                        jobs.append(json.load(f))
                with open(os.path.join(LOG_DIR, "jobs_override.json"), "w") as f:
                    json.dump({"jobs":jobs}, f)
                respond({"ok":True,"result":{"status":"retime_variant_pending_review"},"error":None})
        elif cmd in ("inspect_openmontage_effects", "prepare_openmontage_effects", "execute_openmontage_effects"):
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            with open(os.path.join(LOG_DIR, "music_job.json")) as f:
                parent = json.load(f)
            if os.path.exists(os.path.join(LOG_DIR, "effects_fail")):
                parent["effects_execution_status"] = "failed_requires_inspection"
                with open(os.path.join(LOG_DIR, "music_job.json"), "w") as f:
                    json.dump(parent, f)
                if os.path.exists(os.path.join(LOG_DIR, "effects_fail_readback")):
                    open(os.path.join(LOG_DIR, "jobs_fail"), "w").close()
                respond({"ok":False,"result":None,"error":{"code":"effect_failed","message":"retained uncertain effect import"}})
                sys.exit(0)
            if cmd == "inspect_openmontage_effects":
                respond({"ok":True,"result":{"job_id":parent["job_id"],"plan_sha256":parent["plan_sha256"],
                    "duration_frames":params["duration_frames"],"timeline_fps":24,"choices":[
                        {"after_cut":1,"eligible":True,"reason":""},{"after_cut":2,"eligible":False,"reason":"no handles"}]},"error":None})
            elif cmd == "prepare_openmontage_effects":
                parent.update(effects_preparation_status="effects_prepared_pending_native_import",
                    effects_receipt_path=os.path.join(BASE,"effects-new/operation.json"),effects_prepared_count=len(params["requests"]))
                with open(os.path.join(LOG_DIR, "music_job.json"), "w") as f:
                    json.dump(parent, f)
                respond({"ok":True,"result":{"status":"effects_prepared_pending_native_import"},"error":None})
            else:
                parent.update(effects_execution_status="effects_variant_pending_review",effects_job_id="effects-child")
                child = dict(parent,job_id="effects-child",is_effects_variant=True,picture_check_status=None,
                    effects_preparation_status=None,effects_execution_status=None,effects_job_id=None)
                with open(os.path.join(LOG_DIR, "jobs_override.json"), "w") as f:
                    json.dump({"jobs":[parent,child]}, f)
                respond({"ok":True,"result":{"status":"effects_variant_pending_review"},"error":None})
        elif cmd in ("search_openmontage_music", "download_openmontage_music"):
            trace(cmd + ":" + json.dumps(params, sort_keys=True))
            prefix = "search" if cmd == "search_openmontage_music" else "download"
            if os.path.exists(os.path.join(LOG_DIR, prefix + "_wait")):
                open(os.path.join(LOG_DIR, prefix + "_blocked"), "w").close()
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline and not os.path.exists(GO):
                    time.sleep(0.02)
            if os.path.exists(os.path.join(LOG_DIR, prefix + "_fail")):
                respond({"ok":False,"result":None,"error":{"code":"test_music_failure","message":"Synthetic music failure"}})
            elif prefix == "search":
                respond({"ok":True,"result":{"search_id":"a" * 32,"query":params["query"],"tracks":[{
                    "id":"10","title":"Quiet piano","artist":"Test composer","duration_seconds":45,
                    "source_url":"https://pixabay.com/music/search/piano/","license_url":"https://pixabay.com/service/license-summary/"}]},"error":None})
            else:
                respond({"ok":True,"result":{"name":"chosen.mp3","path":os.path.join(BASE,"music_library/downloads/chosen.mp3"),
                    "duration_seconds":45,"metadata":{"title":"Quiet piano"}},"error":None})
        elif cmd == "list_openmontage_music_library":
            trace("list_openmontage_music_library:" + json.dumps(params, sort_keys=True))
            if os.path.exists(os.path.join(LOG_DIR, "music_library_fail")):
                respond({"ok":False,"result":None,"error":{"code":"test_library_failure","message":"Synthetic library failure"}})
                sys.exit(0)
            if os.path.exists(os.path.join(LOG_DIR, "music_library_empty")):
                respond({"ok":True,"result":{"tracks":[]},"error":None})
                sys.exit(0)
            if os.path.exists(os.path.join(LOG_DIR, "music_wait")):
                open(os.path.join(LOG_DIR, "music_blocked"), "w").close()
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline and not os.path.exists(GO):
                    time.sleep(0.02)
            respond({"ok":True,"result":{"tracks":[{"name":"winter.wav", "path":os.path.join(BASE,"music_library/winter.wav"),
                "duration_seconds":45,"metadata":{"title":"Winter"}}]},"error":None})
        elif cmd == "preview_candidate_review_plan":
            run_id = params.get("run_id", "")
            trace("preview_candidate_review_plan:" + run_id)
            respond({"ok": True, "result": {"candidate_review_plan": {
                "schema_version": 1, "total_candidates": 1, "batch_count": 1,
                "coverage": [{"slot_id": "s1", "required": True, "candidate_count": 1, "status": "reviewable"}],
                "batches": [{"batch_id": "batch-1", "batch_size": 1, "is_tail_batch": True,
                    "candidate_review_target_sha256": "c" * 64,
                    "targets": [{"candidate_id": "cand-1", "slot_id": "s1", "candidate_set_rank": 1,
                        "candidate_tier": "automatic_eligible", "relative_path": "media/a.mov",
                        "source_start_seconds": 0.0, "source_end_seconds": 1.0}]}]},
                "summary": summary_for(run_id)}, "error": None})
        elif cmd == "build_phase18a_live_handoff":
            run_id = params.get("run_id", "")
            trace("build_phase18a_live_handoff:" + run_id)
            respond({"ok": True, "result": {"handoff": {
                "schema_version": 1, "kind": "phase18a_live_execution_handoff", "run_id": run_id,
                "manifest_sha256": "a" * 64, "execution_context": "production", "use_context": "production",
                "resolve_media_inventory_sha256": "b" * 64,
                "bound_resolve_edit_plan_sha256": "c" * 64,
                "resolve_execution_request_sha256": "d" * 64,
                "resolve_execution_receipt_sha256": "e" * 64,
                "original_timeline_id": "original-id", "original_timeline_name": "Original",
                "duplicate_timeline_id": "duplicate-id", "duplicate_timeline_name": "Duplicate",
                "request_steps": [
                    {"sequence": 1, "tool": "timeline", "action": "set_current", "target_timeline_id": "duplicate-id", "params": {"index": 2}, "expected_readback": {"action": "get_current", "timeline_id": "duplicate-id", "timeline_name": "Duplicate"}, "readback_required": True},
                    {"sequence": 2, "tool": "timeline", "action": "get_current", "target_timeline_id": "duplicate-id", "params": {}, "expected_readback": {"action": "get_current", "timeline_id": "duplicate-id", "timeline_name": "Duplicate"}, "readback_required": True},
                    {"sequence": 3, "tool": "timeline", "action": "get_current", "target_timeline_id": "duplicate-id", "params": {}, "expected_readback": {"action": "get_current", "timeline_id": "duplicate-id", "timeline_name": "Duplicate"}, "readback_required": True},
                    {"sequence": 4, "tool": "media_pool", "action": "append_to_timeline", "target_timeline_id": "duplicate-id", "params": {"clip_infos": [{"media_pool_item_id": "mpi-1", "start_frame": 0, "end_frame": 10, "record_frame": 0, "track_index": 1, "media_type": 1, "record_frame_mode": "relative"}], "end_frame_semantics": "exclusive"}, "readback_required": True}
                ],
                "approval_policy": {"human_approval_required": True, "ephemeral_confirm_token_required_at_execution": True, "confirm_token_persisted": False, "timeline_versioning_required": True},
                "requires_explicit_human_confirmation": True, "ephemeral_confirm_token_required": True,
                "confirm_token_persisted": False, "live_executor": "davinci-resolve-pro"
            }, "summary": summary_for(run_id)}, "error": None})
        else:
            trace("unknown:" + cmd)
            respond({"ok": False, "result": None, "error": {"code": "unknown_command", "message": cmd}})
    """

    // MARK: - workspace 同步与 stale run

    @MainActor
    func testEmptyWorkbenchRequiresSuccessfulReadAndFailureIsNotEmptyEvidence() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        XCTAssertEqual(model.openMontageJobsReadback, .notLoaded)
        XCTAssertFalse(model.openMontageJobsReadback.emptyMessage.contains("尚无项目"))
        try Data().write(to: directory.appendingPathComponent("log/jobs_empty"))
        await model.refreshOpenMontageJobs()
        XCTAssertTrue(model.openMontageJobs.isEmpty)
        XCTAssertEqual(model.openMontageJobsReadback, .ready)
        XCTAssertTrue(model.openMontageJobsReadback.emptyMessage.contains("尚无项目"))
        try Data().write(to: directory.appendingPathComponent("log/jobs_fail"))
        await model.refreshOpenMontageJobs()
        guard case .failed(let detail) = model.openMontageJobsReadback else { return XCTFail("failed read must be visible") }
        XCTAssertTrue(detail.contains("fixture cannot read tasks"))
        XCTAssertFalse(model.openMontageJobsReadback.emptyMessage.contains("尚无项目"))
        XCTAssertFalse(model.isBusy)
    }

    @MainActor
    func testFailedTaskRefreshKeepsCachedTaskPinAndRecoversOnExplicitRefresh() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshOpenMontageJobs()
        let initial = try XCTUnwrap(model.openMontageJobs.first)
        let original = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(initial)) as? [String: Any])
        var newer = original
        newer["job_id"] = "openmontage-app-newer"
        try JSONSerialization.data(withJSONObject: ["jobs": [original, newer]])
            .write(to: directory.appendingPathComponent("log/jobs_override.json"))
        await model.refreshOpenMontageJobs()
        let jobs = model.openMontageJobs
        let job = try XCTUnwrap(jobs.first)
        model.openMontageWorkbenchSelection.select(job.id, in: jobs)
        let failure = directory.appendingPathComponent("log/jobs_fail")
        try Data().write(to: failure)
        await model.refreshOpenMontageJobs()
        XCTAssertEqual(model.openMontageJobs, jobs)
        XCTAssertEqual(model.currentOpenMontageJob, job)
        XCTAssertEqual(model.openMontageWorkbenchSelection.pinnedJobID, job.id)
        guard case .failed = model.openMontageJobsReadback else { return XCTFail("refresh must not become ready") }
        XCTAssertTrue(try XCTUnwrap(model.openMontageJobsReadback.notice(hasCachedJobs: true)).contains("上次读回"))
        XCTAssertEqual(model.currentOpenMontageJob?.canExecute, job.canExecute)
        try FileManager.default.removeItem(at: failure)
        await model.refreshOpenMontageJobs()
        XCTAssertEqual(model.openMontageJobsReadback, .ready)
        XCTAssertNil(model.openMontageJobsReadback.notice(hasCachedJobs: true))
        XCTAssertEqual(model.currentOpenMontageJob, job)
        XCTAssertNil(model.message)
        XCTAssertEqual(commandsLog(directory), Array(repeating: "list_openmontage_jobs", count: 4))
    }

    @MainActor
    func testTaskReadbackCannotResurrectAfterConfigurationChangesAndReturns() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        try Data().write(to: directory.appendingPathComponent("log/jobs_wait"))
        let task = Task { await model.refreshOpenMontageJobs() }
        let blocked = await waitForFile(directory.appendingPathComponent("log/jobs_blocked"))
        XCTAssertTrue(blocked)
        XCTAssertEqual(model.openMontageJobsReadback, .loading)
        XCTAssertTrue(model.isBusy)
        XCTAssertTrue(try XCTUnwrap(model.openMontageJobsReadback.activityMessage(isBusy: model.isBusy))
            .contains("正在读取已有制作任务"))
        let old = model.configuration
        model.configuration.pythonExecutable = "/fixture/changed-python"
        model.configuration = old
        XCTAssertEqual(model.openMontageJobsReadback, .notLoaded)
        try Data().write(to: directory.appendingPathComponent("log/jobs_go"))
        await task.value
        XCTAssertTrue(model.openMontageJobs.isEmpty)
        XCTAssertEqual(model.openMontageJobsReadback, .notLoaded)
        XCTAssertNil(model.message)
        XCTAssertFalse(model.isBusy)
        XCTAssertNil(model.openMontageJobsReadback.activityMessage(isBusy: model.isBusy))
    }

    @MainActor
    func testLateTaskErrorDoesNotPolluteChangedConfiguration() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        for name in ["jobs_wait", "jobs_fail"] { try Data().write(to: directory.appendingPathComponent("log/\(name)")) }
        let task = Task { await model.refreshOpenMontageJobs() }
        let blocked = await waitForFile(directory.appendingPathComponent("log/jobs_blocked"))
        XCTAssertTrue(blocked)
        model.configuration.claudeExecutable = "/fixture/other-cli"
        try Data().write(to: directory.appendingPathComponent("log/jobs_go"))
        await task.value
        XCTAssertEqual(model.openMontageJobsReadback, .notLoaded)
        XCTAssertNil(model.message)
        XCTAssertFalse(model.isBusy)
    }

    @MainActor
    func testWorkspaceSwitchClearsCacheAndRejectsLateSuccessOrFailure() async throws {
        let defaults = UserDefaults.standard
        let keys = ["montage.workspaceRoot", "montage.pythonExecutable", "montage.runRoot", "montage.claudeExecutable"]
        let saved = keys.map { defaults.object(forKey: $0) }
        defer { for (key, old) in zip(keys, saved) { restoreDefault(defaults, key: key, old: old) } }
        for shouldFail in [false, true] {
            let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: directory) }
            await model.refreshOpenMontageJobs()
            XCTAssertFalse(model.openMontageJobs.isEmpty)
            XCTAssertEqual(model.openMontageJobsReadback, .ready)
            try Data().write(to: directory.appendingPathComponent("log/jobs_wait"))
            if shouldFail { try Data().write(to: directory.appendingPathComponent("log/jobs_fail")) }
            let task = Task { await model.refreshOpenMontageJobs() }
            let blocked = await waitForFile(directory.appendingPathComponent("log/jobs_blocked"))
            XCTAssertTrue(blocked)
            model.updateConfiguration(workspaceRoot: directory.appendingPathComponent("second-workspace").path,
                pythonExecutable: model.configuration.pythonExecutable,
                runRoot: directory.appendingPathComponent("second-workspace/runs").path)
            XCTAssertTrue(model.openMontageJobs.isEmpty)
            XCTAssertEqual(model.openMontageJobsReadback, .notLoaded)
            try Data().write(to: directory.appendingPathComponent("log/jobs_go"))
            await task.value
            XCTAssertTrue(model.openMontageJobs.isEmpty, "old readback must not resurrect cleared workspace cache")
            XCTAssertEqual(model.openMontageJobsReadback, .notLoaded)
            XCTAssertNil(model.message)
            XCTAssertFalse(model.isBusy)
            XCTAssertEqual(commandsLog(directory), ["list_openmontage_jobs", "list_openmontage_jobs"])
        }
    }

    @MainActor
    func testStylePreparationSendsSelectedFramingAndTextureWithoutExecuting() async throws {
        let selections: [(OpenMontageReferenceFraming, OpenMontageTexture)] = [
            (.uniform16x9, .none), (.followReference, .none), (.followReferenceAnimation, .none),
            (.followReferencePosition, .none), (.uniform16x9, .subtleGrain)]
        for (framing, texture) in selections {
            let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: tempDir) }
            let value: [String: Any] = ["job_id": "style-test", "plan_path": tempDir.appendingPathComponent("assembly-plan.json").path,
                "plan_sha256": String(repeating: "a", count: 64), "status": "assembled_pending_audio_render",
                "shot_count": 21, "duration_seconds": 30, "deferred_components": [],
                "semantic_confirmation_required": false, "reference_style_available": true,
                "picture_check_status": "verified_existing"]
            try JSONSerialization.data(withJSONObject: value).write(to: tempDir.appendingPathComponent("log/music_job.json"))
            await model.refreshOpenMontageJobs()
            let job = try XCTUnwrap(model.openMontageJobs.first)
            let succeeded = await model.prepareOpenMontageStyle(job, framing: framing, texture: texture)
            XCTAssertTrue(succeeded)
            let commands = commandsLog(tempDir)
            XCTAssertEqual(commands.count, 3)
            let prefix = "prepare_openmontage_style:"
            XCTAssertTrue(commands[1].hasPrefix(prefix))
            let params = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(commands[1].dropFirst(prefix.count).utf8)) as? [String: Any])
            XCTAssertEqual(Set(params.keys), ["workspace_root", "plan_path", "plan_sha256", "framing_policy", "texture_policy"])
            XCTAssertEqual(params["framing_policy"] as? String, framing.rawValue)
            XCTAssertEqual(params["texture_policy"] as? String, texture.rawValue)
            XCTAssertEqual(params["plan_path"] as? String, job.planPath)
            XCTAssertEqual(commands[2], "list_openmontage_jobs")
            XCTAssertNil(model.selectedRunID)
            XCTAssertNil(store.state.runProjection)
            XCTAssertNil(model.openMontageJobs.first?.finalStatus)
        }
    }

    @MainActor
    func testEffectsInspectPrepareAndExecuteAreSeparateAndSelectUnapprovedChild() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        let value: [String: Any] = ["job_id": "effect-parent", "plan_path": directory.appendingPathComponent("assembly-plan.json").path,
            "plan_sha256": String(repeating: "a", count: 64), "status": "assembled_pending_audio_render",
            "shot_count": 3, "duration_seconds": 30, "deferred_components": [],
            "semantic_confirmation_required": false, "picture_check_status": "verified_existing"]
        try JSONSerialization.data(withJSONObject: value).write(to: directory.appendingPathComponent("log/music_job.json"))
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        let inspected = await model.inspectOpenMontageEffects(parent, duration: 12)
        let choices = try XCTUnwrap(inspected)
        let unavailable = await model.prepareOpenMontageEffects(parent, choices: choices, selected: [2])
        XCTAssertFalse(unavailable)
        XCTAssertEqual(commandsLog(directory).count, 2)
        let preparedOK = await model.prepareOpenMontageEffects(parent, choices: choices, selected: [1])
        XCTAssertTrue(preparedOK)
        let prepared = try XCTUnwrap(model.currentOpenMontageJob)
        XCTAssertTrue(prepared.canExecuteEffects)
        XCTAssertFalse(parent.canExecuteEffects)
        let executed = await model.executeOpenMontageEffects(prepared)
        XCTAssertTrue(executed)
        let child = try XCTUnwrap(model.currentOpenMontageJob)
        XCTAssertEqual(child.id, "effects-child")
        XCTAssertNil(child.pictureCheckStatus)
        XCTAssertNil(child.finalStatus)
        XCTAssertFalse(child.canPrepareEffects)
        let commands = commandsLog(directory)
        XCTAssertEqual(commands.count, 6)
        XCTAssertTrue(commands[1].hasPrefix("inspect_openmontage_effects:"))
        XCTAssertTrue(commands[2].hasPrefix("prepare_openmontage_effects:"))
        XCTAssertTrue(commands[4].hasPrefix("execute_openmontage_effects:"))
        XCTAssertEqual(commands[3], "list_openmontage_jobs")
        XCTAssertEqual(commands[5], "list_openmontage_jobs")
        let replay = await model.executeOpenMontageEffects(prepared)
        XCTAssertFalse(replay, "old cached parent cannot replay")
        XCTAssertEqual(commandsLog(directory), commands)
    }

    private func retimeParent(_ directory: URL, prepared: Bool = false) -> [String: Any] {
        var value: [String: Any] = ["job_id": "retime-parent", "plan_path": directory.appendingPathComponent("assembly-plan.json").path,
            "plan_sha256": String(repeating: "a", count: 64), "status": "assembled_pending_audio_render",
            "shot_count": 3, "duration_seconds": 30, "deferred_components": [],
            "semantic_confirmation_required": false, "picture_check_status": "verified_existing",
            "working_timeline_id": "timeline-parent", "timeline_name": "Retime parent"]
        if prepared {
            value["retime_preparation_status"] = "retime_prepared_pending_native_import"
            value["retime_receipt_path"] = directory.appendingPathComponent("retime-old/operation.json").path
            value["retime_prepared_count"] = 1
        }
        return value
    }

    @MainActor
    func testRetimeInspectionPreparationAndSingleImportSelectOnlyCanonicalUnreviewedChild() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        try JSONSerialization.data(withJSONObject: retimeParent(directory)).write(to: directory.appendingPathComponent("log/music_job.json"))
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        let result = await model.inspectOpenMontageRetimes(parent)
        let choices = try XCTUnwrap(result)
        let invalid = await model.prepareOpenMontageRetimes(parent, choices: choices, selected: [1: "missing"])
        XCTAssertFalse(invalid)
        XCTAssertEqual(commandsLog(directory).count, 2)
        let prepared = await model.prepareOpenMontageRetimes(parent, choices: choices, selected: [2: "half"])
        XCTAssertTrue(prepared)
        let fresh = try XCTUnwrap(model.currentOpenMontageJob)
        XCTAssertTrue(fresh.canExecuteRetimes)
        XCTAssertFalse(parent.canExecuteRetimes)
        let executed = await model.executeOpenMontageRetimes(fresh)
        XCTAssertTrue(executed)
        let child = try XCTUnwrap(model.currentOpenMontageJob)
        XCTAssertEqual(child.id, "retime-child")
        XCTAssertEqual(child.isRetimeVariant, true)
        XCTAssertNil(child.pictureCheckStatus)
        XCTAssertNil(child.finalStatus)
        let commands = commandsLog(directory)
        XCTAssertEqual(commands.count, 6)
        let preparation = try XCTUnwrap(commands[2].split(separator: ":", maxSplits: 1).last).data(using: .utf8)!
        let params = try XCTUnwrap(JSONSerialization.jsonObject(with: preparation) as? [String: Any])
        XCTAssertEqual(Set(params.keys), ["workspace_root", "plan_path", "plan_sha256", "requests"])
        let requests = try XCTUnwrap(params["requests"] as? [[String: Any]])
        XCTAssertEqual(requests.count, 1)
        XCTAssertEqual(requests[0]["cut"] as? Int, 2)
        XCTAssertEqual(requests[0]["speed"] as? Double, 0.5)
        XCTAssertTrue(commands[4].hasPrefix("execute_openmontage_retimes:"))
        XCTAssertEqual(commands[3], "list_openmontage_jobs")
        XCTAssertEqual(commands[5], "list_openmontage_jobs")
        let replay = await model.executeOpenMontageRetimes(fresh)
        XCTAssertFalse(replay)
        XCTAssertEqual(commandsLog(directory), commands)
    }

    @MainActor
    func testRetimeWrongWorkingIdentityIsRejectedBeforePreparation() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        try JSONSerialization.data(withJSONObject: retimeParent(directory)).write(to: directory.appendingPathComponent("log/music_job.json"))
        try Data().write(to: directory.appendingPathComponent("log/retime_wrong_identity"))
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        let result = await model.inspectOpenMontageRetimes(parent)
        XCTAssertNil(result)
        XCTAssertTrue(model.message?.contains("其他任务或镜头") == true)
        XCTAssertEqual(commandsLog(directory).count, 2)
    }

    @MainActor
    func testRetimeUncertainImportRefreshesFailureAndNeverReplays() async throws {
        for failedReadback in [false, true] {
            let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: directory) }
            try JSONSerialization.data(withJSONObject: retimeParent(directory, prepared: true)).write(to: directory.appendingPathComponent("log/music_job.json"))
            try Data().write(to: directory.appendingPathComponent("log/retime_fail"))
            if failedReadback { try Data().write(to: directory.appendingPathComponent("log/retime_fail_readback")) }
            await model.refreshOpenMontageJobs()
            let parent = try XCTUnwrap(model.currentOpenMontageJob)
            let result = await model.executeOpenMontageRetimes(parent)
            XCTAssertFalse(result)
            XCTAssertTrue(model.message?.contains("retained uncertain speed import") == true)
            XCTAssertEqual(model.currentOpenMontageJob?.id, parent.id)
            if failedReadback {
                guard case .failed = model.openMontageJobsReadback else { return XCTFail("readback failure must disable cached import") }
                XCTAssertTrue(model.message?.contains("读回失败") == true)
            } else {
                XCTAssertEqual(model.currentOpenMontageJob?.retimeExecutionStatus, "failed_requires_inspection")
                XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canExecuteRetimes)
            }
            let commands = commandsLog(directory)
            XCTAssertEqual(commands.count, 3)
            XCTAssertTrue(commands[1].hasPrefix("execute_openmontage_retimes:"))
            XCTAssertEqual(commands[2], "list_openmontage_jobs")
            let replay = await model.executeOpenMontageRetimes(parent)
            XCTAssertFalse(replay)
            XCTAssertEqual(commandsLog(directory), commands)
        }
    }

    @MainActor
    func testRetimeSuccessReplyWithoutCanonicalChildCannotBecomeCompleted() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        try JSONSerialization.data(withJSONObject: retimeParent(directory, prepared: true)).write(to: directory.appendingPathComponent("log/music_job.json"))
        try Data().write(to: directory.appendingPathComponent("log/retime_missing_child"))
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        let result = await model.executeOpenMontageRetimes(parent)
        XCTAssertFalse(result)
        XCTAssertEqual(model.currentOpenMontageJob?.id, parent.id)
        XCTAssertTrue(model.message?.contains("尚未读回独立变速任务") == true)
        XCTAssertNil(model.currentOpenMontageJob?.finalStatus)
        XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canExecuteRetimes)
    }

    @MainActor
    func testRetimeLateInspectionAfterWorkspaceChangeIsDiscarded() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        try JSONSerialization.data(withJSONObject: retimeParent(directory)).write(to: directory.appendingPathComponent("log/music_job.json"))
        try Data().write(to: directory.appendingPathComponent("log/retime_wait"))
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        let task = Task { await model.inspectOpenMontageRetimes(parent) }
        let blocked = await waitForFile(directory.appendingPathComponent("log/retime_blocked"))
        XCTAssertTrue(blocked)
        model.configuration.workspaceRoot = directory.appendingPathComponent("other-workspace").path
        try Data().write(to: directory.appendingPathComponent("log/retime_go"))
        let result = await task.value
        XCTAssertNil(result)
        XCTAssertEqual(model.currentOpenMontageJob, parent, "cached task may remain visible without current readback")
        XCTAssertEqual(model.openMontageJobsReadback, .notLoaded)
        XCTAssertNil(model.message)
    }

    @MainActor
    func testRetimeLateExecutionReadbackDoesNotReplaceAnotherSelectedTask() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        let parentValue = retimeParent(directory, prepared: true)
        var other = parentValue
        other["job_id"] = "other"
        try JSONSerialization.data(withJSONObject: parentValue).write(to: directory.appendingPathComponent("log/music_job.json"))
        try JSONSerialization.data(withJSONObject: other).write(to: directory.appendingPathComponent("log/retime_other.json"))
        try JSONSerialization.data(withJSONObject: ["jobs": [other, parentValue]]).write(to: directory.appendingPathComponent("log/jobs_override.json"))
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        try Data().write(to: directory.appendingPathComponent("log/jobs_wait"))
        let operation = Task { await model.executeOpenMontageRetimes(parent) }
        let blocked = await waitForFile(directory.appendingPathComponent("log/jobs_blocked"))
        XCTAssertTrue(blocked)
        model.openMontageWorkbenchSelection.select("other", in: model.openMontageJobs)
        try Data().write(to: directory.appendingPathComponent("log/jobs_go"))
        let accepted = await operation.value
        XCTAssertTrue(accepted)
        XCTAssertEqual(model.currentOpenMontageJob?.id, "other")
        XCTAssertTrue(model.openMontageJobs.contains(where: { $0.id == "retime-child" }))
        XCTAssertEqual(commandsLog(directory).count, 3)
    }

    private func revisionParent(_ directory: URL) -> [String: Any] {
        ["job_id": "music-parent", "plan_path": directory.appendingPathComponent("assembly-plan.json").path,
         "plan_sha256": String(repeating: "a", count: 64), "status": "assembled_pending_audio_render",
         "shot_count": 3, "duration_seconds": 30, "deferred_components": [],
         "semantic_confirmation_required": false,
         "picture_check_status": "verified_existing", "is_effects_variant": true,
         "final_status": "rendered_pending_review", "final_audio_mode": "prepared_music",
         "music_apply_status": "soundtrack_applied_pending_listening_render"]
    }

    @MainActor
    func testMusicRevisionSelectsNewCanonicalChildForDefaultAndPinnedParent() async throws {
        for (pinned, speed) in [(false, false), (true, false), (false, true), (true, true)] {
            let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: directory) }
            var value = revisionParent(directory)
            if speed {
                value["is_effects_variant"] = false
                value["is_retime_variant"] = true
                value["retime_count"] = 2
            }
            try JSONSerialization.data(withJSONObject: value).write(to: directory.appendingPathComponent("log/music_job.json"))
            await model.refreshOpenMontageJobs()
            let parent = try XCTUnwrap(model.currentOpenMontageJob)
            if pinned { model.openMontageWorkbenchSelection.select(parent.id, in: model.openMontageJobs) }
            let accepted = await model.createOpenMontageMusicVersion(parent)
            XCTAssertTrue(accepted)
            let child = try XCTUnwrap(model.currentOpenMontageJob)
            XCTAssertEqual(child.id, "revision-child")
            XCTAssertEqual(child.revisionParentJobID, parent.id)
            XCTAssertFalse(child.canRenderFinal)
            XCTAssertNil(child.musicApplyStatus)
            XCTAssertNil(child.finalStatus)
            if speed {
                XCTAssertEqual(child.isRetimeVariant, true)
                XCTAssertEqual(child.retimeCount, 2)
                XCTAssertTrue(child.styleVariantSummary.contains("画面与变速曲线"))
            }
            XCTAssertEqual(model.openMontageJobsReadback, .ready)
            let commands = commandsLog(directory)
            XCTAssertEqual(commands.count, 3)
            let prefix = "new_openmontage_music_version:"
            let params = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(commands[1].dropFirst(prefix.count).utf8)) as? [String: Any])
            XCTAssertEqual(Set(params.keys), ["workspace_root", "plan_path", "plan_sha256"])
            XCTAssertEqual(params["plan_path"] as? String, parent.planPath)
            let replay = await model.createOpenMontageMusicVersion(parent)
            XCTAssertFalse(replay)
            XCTAssertEqual(commandsLog(directory), commands)
        }
    }

    @MainActor
    func testMusicRevisionRejectsUnreadCacheAndMissingCanonicalChild() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        try JSONSerialization.data(withJSONObject: revisionParent(directory)).write(to: directory.appendingPathComponent("log/music_job.json"))
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        try Data().write(to: directory.appendingPathComponent("log/jobs_fail"))
        await model.refreshOpenMontageJobs()
        let refused = await model.createOpenMontageMusicVersion(parent)
        XCTAssertFalse(refused)
        XCTAssertEqual(commandsLog(directory).count, 2)
        try FileManager.default.removeItem(at: directory.appendingPathComponent("log/jobs_fail"))
        try Data().write(to: directory.appendingPathComponent("log/jobs_wait"))
        let refresh = Task { await model.refreshOpenMontageJobs() }
        let blocked = await waitForFile(directory.appendingPathComponent("log/jobs_blocked"))
        XCTAssertTrue(blocked)
        XCTAssertEqual(model.openMontageJobsReadback, .loading)
        let refusedDuringRead = await model.createOpenMontageMusicVersion(parent)
        XCTAssertFalse(refusedDuringRead)
        try Data().write(to: directory.appendingPathComponent("log/jobs_go"))
        await refresh.value
        XCTAssertEqual(model.openMontageJobsReadback, .ready)
        try Data().write(to: directory.appendingPathComponent("log/revision_missing_child"))
        let failed = await model.createOpenMontageMusicVersion(parent)
        XCTAssertFalse(failed)
        XCTAssertEqual(model.currentOpenMontageJob?.id, parent.id)
        XCTAssertTrue(model.message?.contains("尚未读回独立配乐") == true)
        XCTAssertEqual(commandsLog(directory).count, 5)
    }

    @MainActor
    func testUncertainMusicRevisionAndReadbackFailureKeepCacheButDisableRetry() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        try JSONSerialization.data(withJSONObject: revisionParent(directory)).write(to: directory.appendingPathComponent("log/music_job.json"))
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        for name in ["revision_fail", "revision_fail_readback"] { try Data().write(to: directory.appendingPathComponent("log/\(name)")) }
        let failed = await model.createOpenMontageMusicVersion(parent)
        XCTAssertFalse(failed)
        XCTAssertEqual(model.currentOpenMontageJob, parent)
        guard case .failed = model.openMontageJobsReadback else { return XCTFail("failed readback must remain visible") }
        XCTAssertTrue(model.message?.contains("retained uncertain") == true)
        XCTAssertTrue(model.message?.contains("读回失败") == true)
        let commands = commandsLog(directory)
        XCTAssertEqual(commands.count, 3)
        let replay = await model.createOpenMontageMusicVersion(parent)
        XCTAssertFalse(replay)
        XCTAssertEqual(commandsLog(directory), commands)
    }

    @MainActor
    func testMusicRevisionLateReadbackDoesNotStealOtherTaskSelection() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        let parentValue = revisionParent(directory)
        var other = parentValue
        other["job_id"] = "other"
        try JSONSerialization.data(withJSONObject: parentValue).write(to: directory.appendingPathComponent("log/music_job.json"))
        try JSONSerialization.data(withJSONObject: other).write(to: directory.appendingPathComponent("log/revision_other.json"))
        try JSONSerialization.data(withJSONObject: ["jobs": [other, parentValue]]).write(to: directory.appendingPathComponent("log/jobs_override.json"))
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        try Data().write(to: directory.appendingPathComponent("log/jobs_wait"))
        let operation = Task { await model.createOpenMontageMusicVersion(parent) }
        let blocked = await waitForFile(directory.appendingPathComponent("log/jobs_blocked"))
        XCTAssertTrue(blocked)
        model.openMontageWorkbenchSelection.select("other", in: model.openMontageJobs)
        try Data().write(to: directory.appendingPathComponent("log/jobs_go"))
        let accepted = await operation.value
        XCTAssertTrue(accepted)
        XCTAssertEqual(model.currentOpenMontageJob?.id, "other")
        XCTAssertEqual(commandsLog(directory).count, 3)
    }

    @MainActor
    func testEffectsWriteFailureRefreshesAttemptWithoutRetryOrChildSelection() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        let value: [String: Any] = ["job_id": "effect-parent", "plan_path": directory.appendingPathComponent("assembly-plan.json").path,
            "plan_sha256": String(repeating: "a", count: 64), "status": "assembled_pending_audio_render",
            "shot_count": 3, "duration_seconds": 30, "deferred_components": [],
            "semantic_confirmation_required": false, "picture_check_status": "verified_existing",
            "effects_preparation_status": "effects_prepared_pending_native_import",
            "effects_receipt_path": "/job/effects-new/operation.json", "effects_prepared_count": 1]
        try JSONSerialization.data(withJSONObject: value).write(to: directory.appendingPathComponent("log/music_job.json"))
        try Data().write(to: directory.appendingPathComponent("log/effects_fail"))
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        let failed = await model.executeOpenMontageEffects(parent)
        XCTAssertFalse(failed)
        XCTAssertEqual(model.currentOpenMontageJob?.id, parent.id)
        XCTAssertEqual(model.currentOpenMontageJob?.effectsExecutionStatus, "failed_requires_inspection")
        XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canExecuteEffects)
        XCTAssertTrue(model.message?.contains("retained uncertain") == true)
        let commands = commandsLog(directory)
        XCTAssertEqual(commands.count, 3)
        XCTAssertTrue(commands[1].hasPrefix("execute_openmontage_effects:"))
        XCTAssertEqual(commands[2], "list_openmontage_jobs")
        let replay = await model.executeOpenMontageEffects(parent)
        XCTAssertFalse(replay)
        XCTAssertEqual(commandsLog(directory), commands)
    }

    @MainActor
    func testEffectsUncertainWriteAndFailedReadbackCannotUseCachedExecutionGate() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        let value: [String: Any] = ["job_id": "effect-parent", "plan_path": directory.appendingPathComponent("assembly-plan.json").path,
            "plan_sha256": String(repeating: "a", count: 64), "status": "assembled_pending_audio_render",
            "shot_count": 3, "duration_seconds": 30, "deferred_components": [],
            "semantic_confirmation_required": false, "picture_check_status": "verified_existing",
            "effects_preparation_status": "effects_prepared_pending_native_import",
            "effects_receipt_path": "/job/effects-new/operation.json", "effects_prepared_count": 1]
        try JSONSerialization.data(withJSONObject: value).write(to: directory.appendingPathComponent("log/music_job.json"))
        for name in ["effects_fail", "effects_fail_readback"] { try Data().write(to: directory.appendingPathComponent("log/\(name)")) }
        await model.refreshOpenMontageJobs()
        let parent = try XCTUnwrap(model.currentOpenMontageJob)
        let failed = await model.executeOpenMontageEffects(parent)
        XCTAssertFalse(failed)
        XCTAssertEqual(model.currentOpenMontageJob, parent, "cached task stays visible but is not current evidence")
        guard case .failed = model.openMontageJobsReadback else { return XCTFail("readback failure must disable stale execution") }
        XCTAssertTrue(model.message?.contains("retained uncertain") == true)
        XCTAssertTrue(model.message?.contains("读回失败") == true)
        let commands = commandsLog(directory)
        let replay = await model.executeOpenMontageEffects(parent)
        XCTAssertFalse(replay)
        XCTAssertEqual(commandsLog(directory), commands)
    }

    @MainActor
    private func loadMusicJob(_ model: AppModel, _ tempDir: URL, referenceAvailable: Bool) async throws -> OpenMontageJob {
        let value: [String: Any] = ["job_id": "music-test",
            "plan_path": tempDir.appendingPathComponent("work/music-test/assembly-plan.json").path,
            "plan_sha256": String(repeating: "a", count: 64),
            "status": "assembled_pending_audio_render", "shot_count": 1, "duration_seconds": 15,
            "deferred_components": [], "semantic_confirmation_required": false,
            "reference_style_available": referenceAvailable]
        try JSONSerialization.data(withJSONObject: value).write(to: tempDir.appendingPathComponent("log/music_job.json"))
        await model.refreshOpenMontageJobs()
        return try XCTUnwrap(model.openMontageJobs.first)
    }

    @MainActor
    func testReferenceMusicPreparationUsesBoundPlanAndExplicitRightsNotDraftPath() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let job = try await loadMusicJob(model, tempDir, referenceAvailable: true)
        let draft = OpenMontageMusicDraft(path: "/must-not-use-this-video.mov",
            sourceChoice: .reference, referenceRightsConfirmed: true)
        let succeeded = await model.prepareOpenMontageMusic(job, draft: draft)
        XCTAssertTrue(succeeded)
        let commands = commandsLog(tempDir)
        XCTAssertEqual(commands.count, 3)
        let prefix = "prepare_openmontage_reference_music:"
        XCTAssertTrue(commands[1].hasPrefix(prefix))
        let params = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(commands[1].dropFirst(prefix.count).utf8)) as? [String: Any])
        XCTAssertEqual(Set(params.keys), ["workspace_root", "plan_path", "plan_sha256", "rights_confirmed", "options"])
        XCTAssertEqual(params["plan_path"] as? String, job.planPath)
        XCTAssertEqual(params["rights_confirmed"] as? Bool, true)
        XCTAssertEqual(params["workspace_root"] as? String, tempDir.path)
        XCTAssertEqual(commands[2], "list_openmontage_jobs")
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(store.state.runProjection)
        XCTAssertFalse(model.isBusy)
    }

    @MainActor
    func testReferenceVocalReductionRequiresExplicitChoiceAndUsesNoOtherPath() async throws {
        let (model, _, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let job = try await loadMusicJob(model, tempDir, referenceAvailable: true)
        let draft = OpenMontageMusicDraft(path: "/not-allowed.mov", sourceChoice: .reference,
            referenceRightsConfirmed: true, removeReferenceVocals: true)
        let succeeded = await model.prepareOpenMontageMusic(job, draft: draft)
        XCTAssertTrue(succeeded)
        let command = try XCTUnwrap(commandsLog(tempDir).first { $0.hasPrefix("prepare_openmontage_reference_music:") })
        let params = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(command.split(separator: ":", maxSplits: 1)[1].utf8)) as? [String: Any])
        XCTAssertEqual(params["remove_vocals"] as? Bool, true)
        XCTAssertEqual(params["rights_confirmed"] as? Bool, true)
        XCTAssertEqual(Set(params.keys), ["workspace_root", "plan_path", "plan_sha256", "rights_confirmed", "options", "remove_vocals"])
        XCTAssertFalse(model.isBusy)
    }

    @MainActor
    func testSeparationInspectionDoesNotInstallAndSetupUsesSeparateConfirmedCommand() async throws {
        let (model, _, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let configured = try await model.inspectAudioSeparationRuntime()
        XCTAssertEqual(configured?.available, true)
        var commands = commandsLog(tempDir)
        XCTAssertEqual(commands.count, 1)
        XCTAssertTrue(commands[0].hasPrefix("inspect_openmontage_audio_separation_runtime:"))
        let prepared = await model.prepareAudioSeparationRuntime()
        XCTAssertEqual(prepared?.available, true)
        commands = commandsLog(tempDir)
        XCTAssertEqual(commands.count, 2)
        let text = try XCTUnwrap(commands.last?.split(separator: ":", maxSplits: 1).last)
        let params = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any])
        XCTAssertEqual(Set(params.keys), ["workspace_root", "base_python", "allow_downloads"])
        XCTAssertEqual(params["allow_downloads"] as? Bool, true)
        XCTAssertEqual(params["base_python"] as? String, model.configuration.pythonExecutable)
        XCTAssertFalse(model.isBusy)
        XCTAssertNil(model.selectedRunID)
    }

    @MainActor
    func testLateAudioRuntimeRepliesDiscardConfigurationChangesIncludingRoundtrip() async throws {
        for setup in [false, true] {
            let (model, _, dir) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: dir) }
            try Data().write(to: dir.appendingPathComponent("log/delay_audio_separation"))
            let request = Task { () throws -> OpenMontageAudioSeparationRuntime? in
                if setup { return await model.prepareAudioSeparationRuntime() }
                return try await model.inspectAudioSeparationRuntime()
            }
            let started = await waitForFile(dir.appendingPathComponent("log/audio_separation_started"))
            XCTAssertTrue(started)
            let before = model.configuration
            model.configuration.runRoot += "-changed"
            model.configuration = before
            let result = try await request.value
            XCTAssertNil(result)
            XCTAssertFalse(model.isBusy)
            XCTAssertEqual(commandsLog(dir).count, 1)
        }
    }

    @MainActor
    func testReferenceMusicWithoutPermissionOrBoundReferenceNeverReachesBridge() async throws {
        let (model, _, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        var job = try await loadMusicJob(model, tempDir, referenceAvailable: true)
        var draft = OpenMontageMusicDraft(sourceChoice: .reference)
        var succeeded = await model.prepareOpenMontageMusic(job, draft: draft)
        XCTAssertFalse(succeeded)
        XCTAssertEqual(commandsLog(tempDir), ["list_openmontage_jobs"])
        job = try await loadMusicJob(model, tempDir, referenceAvailable: false)
        draft.referenceRightsConfirmed = true
        succeeded = await model.prepareOpenMontageMusic(job, draft: draft)
        XCTAssertFalse(succeeded)
        XCTAssertEqual(commandsLog(tempDir), ["list_openmontage_jobs", "list_openmontage_jobs"])
    }

    @MainActor
    func testRecommendedAndProvidedMusicUseSelectedPathWithoutImportOrRender() async throws {
        for source in [OpenMontageMusicSource.recommended, .provided] {
            let (model, _, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: tempDir) }
            let job = try await loadMusicJob(model, tempDir, referenceAvailable: false)
            let draft = OpenMontageMusicDraft(path: tempDir.appendingPathComponent("\(source.rawValue).wav").path,
                sourceChoice: source)
            let succeeded = await model.prepareOpenMontageMusic(job, draft: draft)
            XCTAssertTrue(succeeded)
            let commands = commandsLog(tempDir)
            XCTAssertEqual(commands.count, 3)
            let prefix = "prepare_openmontage_music:"
            XCTAssertTrue(commands[1].hasPrefix(prefix))
            let params = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(commands[1].dropFirst(prefix.count).utf8)) as? [String: Any])
            XCTAssertEqual(Set(params.keys), ["workspace_root", "plan_path", "plan_sha256", "music_path", "options"])
            XCTAssertEqual(params["music_path"] as? String, draft.path)
            XCTAssertEqual(commands[2], "list_openmontage_jobs")
        }
    }

    @MainActor
    func testWorkspaceChangeSyncsStoreAndClearsStaleRun() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let summary = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summary))
        XCTAssertEqual(store.state.runProjection?.runID, "run-a")

        let newWorkspace = tempDir.appendingPathComponent("other-workspace").path
        model.updateConfiguration(workspaceRoot: newWorkspace, pythonExecutable: "/usr/bin/python3", runRoot: tempDir.appendingPathComponent("other-runs").path)

        XCTAssertEqual(store.state.workspaceRoot, newWorkspace, "workspace 实际变化必须同步 store")
        XCTAssertNil(store.state.runProjection, "workspace 变化必须清 stale run 投影")
        XCTAssertNil(model.selectedRunID, "workspace 变化必须清 AppModel 选中")
        XCTAssertNil(model.selectedRun)

        XCTAssertTrue(model.updateSelectedRun(summary))
        model.updateConfiguration(workspaceRoot: newWorkspace, pythonExecutable: "/usr/bin/python3", runRoot: tempDir.appendingPathComponent("other-runs").path)
        XCTAssertEqual(store.state.runProjection?.runID, "run-a", "workspace 未变化不得清 run")
    }

    @MainActor
    func testRunRootChangeClearsStaleRunAndList() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let summary = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summary))
        model.runs = [.valid(summary)]
        XCTAssertNotNil(store.state.runProjection)

        let newRunRoot = tempDir.appendingPathComponent("other-runs").path
        model.updateConfiguration(
            workspaceRoot: model.configuration.workspaceRoot,
            pythonExecutable: model.configuration.pythonExecutable,
            runRoot: newRunRoot
        )

        XCTAssertEqual(store.state.workspaceRoot, tempDir.path, "同 workspace 的 run-root 切换不应改 workspace")
        XCTAssertNil(store.state.runProjection, "run-root 变化必须清旧 root 的 run/gate")
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(model.selectedRun)
        XCTAssertTrue(model.runs.isEmpty, "旧 run-root 的列表不得残留")
    }

    /// production wiring invariant：注入共享 store 时也必须把 App 配置 workspace
    /// 同步进 store；预置 stale workspace/run 的 store 注入后应切换 workspace
    /// 并清 stale projection。
    @MainActor
    func testInjectedStoreWorkspaceSyncedAndStaleProjectionCleared() async throws {
        let store = MontageOrchestrationStore()
        store.updateWorkspaceRoot("/stale/workspace")
        XCTAssertTrue(store.projectRun(runID: "run-stale", nextAction: "await_approval:intake", approvalGate: "intake"))

        let (model, resolved, tempDir) = try makeFixture(script: Self.fakeBridgeScript, store: store)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        XCTAssertEqual(resolved.state.workspaceRoot, tempDir.path, "注入共享 store 必须同步 App 配置 workspace")
        XCTAssertNil(resolved.state.runProjection, "workspace 切换必须清 stale projection")
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(model.selectedRun)
    }

    // MARK: - 可信 RunSummary 投影与 fail closed

    @MainActor
    func testOnlineMusicSearchAndConfirmedDownloadStaySeparateFromProduction() async throws {
        let (model, store, dir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: dir) }
        let job = try await loadMusicJob(model, dir, referenceAvailable: true)
        let search = try await model.searchOpenMontageMusic(job, query: "quiet piano", minDuration: 15, maxDuration: 600)
        XCTAssertEqual(search?.tracks.first?.id, "10")
        XCTAssertEqual(commandsLog(dir).count, 2)
        XCTAssertTrue(commandsLog(dir)[1].hasPrefix("search_openmontage_music:"))
        let denied = await model.downloadOpenMontageMusic(job, searchID: String(repeating: "a", count: 32), trackID: "10", rightsConfirmed: false)
        XCTAssertNil(denied)
        XCTAssertEqual(commandsLog(dir).count, 2)
        let downloaded = await model.downloadOpenMontageMusic(job, searchID: try XCTUnwrap(search).searchID, trackID: "10", rightsConfirmed: true)
        XCTAssertEqual(downloaded?.displayName, "Quiet piano")
        let line = try XCTUnwrap(commandsLog(dir).last)
        let payload = try XCTUnwrap(try JSONSerialization.jsonObject(with: Data(line.dropFirst("download_openmontage_music:".count).utf8)) as? [String: Any])
        XCTAssertEqual(Set(payload.keys), ["workspace_root", "search_id", "track_id", "rights_confirmed"])
        XCTAssertEqual(payload["rights_confirmed"] as? Bool, true)
        XCTAssertEqual(model.currentOpenMontageJob, job)
        XCTAssertFalse(model.isBusy)
        XCTAssertNil(store.state.runProjection)
        XCTAssertNil(model.selectedRunID)
        XCTAssertEqual(commandsLog(dir).count, 3)
    }

    @MainActor
    func testOnlineMusicLateResponsesDiscardChangedConfigurationOrPlan() async throws {
        for command in ["search", "download"] {
          for change in command == "search" ? ["configuration", "plan", "readback"] : ["configuration"] {
            let (model, _, dir) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: dir) }
            let job = try await loadMusicJob(model, dir, referenceAvailable: true)
            try Data().write(to: dir.appendingPathComponent("log/\(command)_wait"))
            let pending = Task { () throws -> Bool in
                if command == "search" {
                    return try await model.searchOpenMontageMusic(job, query: "piano", minDuration: 15, maxDuration: 600) != nil
                }
                return await model.downloadOpenMontageMusic(job, searchID: String(repeating: "a", count: 32), trackID: "10", rightsConfirmed: true) != nil
            }
            let blocked = await waitForFile(dir.appendingPathComponent("log/\(command)_blocked"))
            XCTAssertTrue(blocked, "\(command)/\(change)")
            if change == "configuration" {
                let original = model.configuration
                model.configuration.runRoot += "-changed"
                model.configuration = original
            } else if change == "plan" {
                let path = dir.appendingPathComponent("log/music_job.json")
                var value = try XCTUnwrap(try JSONSerialization.jsonObject(with: Data(contentsOf: path)) as? [String: Any])
                value["plan_sha256"] = String(repeating: "b", count: 64)
                try JSONSerialization.data(withJSONObject: value).write(to: path)
                await model.refreshOpenMontageJobs()
            } else {
                try Data().write(to: dir.appendingPathComponent("log/jobs_fail"))
                await model.refreshOpenMontageJobs()
            }
            try Data().write(to: dir.appendingPathComponent("log/go"))
            let accepted = try await pending.value
            XCTAssertFalse(accepted, "\(command)/\(change)")
            XCTAssertFalse(model.isBusy)
          }
        }
    }

    @MainActor
    func testOnlineMusicDownloadDoesNotAcceptOtherTaskAndBlocksConcurrentRefresh() async throws {
        let (model, _, dir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: dir) }
        _ = try await loadMusicJob(model, dir, referenceAvailable: false)
        let file = dir.appendingPathComponent("log/music_job.json")
        let original = try XCTUnwrap(try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any])
        var other = original; other["job_id"] = "other-job"
        other["plan_path"] = "/other/plan.json"
        try JSONSerialization.data(withJSONObject: ["jobs": [other, original]]).write(to: dir.appendingPathComponent("log/jobs_override.json"))
        await model.refreshOpenMontageJobs()
        let job = try XCTUnwrap(model.currentOpenMontageJob)
        try Data().write(to: dir.appendingPathComponent("log/download_wait"))
        let pending = Task { await model.downloadOpenMontageMusic(job, searchID: String(repeating: "a", count: 32), trackID: "10", rightsConfirmed: true) }
        let blocked = await waitForFile(dir.appendingPathComponent("log/download_blocked"))
        XCTAssertTrue(blocked)
        let commands = commandsLog(dir)
        await model.refreshOpenMontageJobs()
        XCTAssertEqual(commandsLog(dir), commands, "download owns the App busy period")
        model.openMontageWorkbenchSelection.select("other-job", in: model.openMontageJobs)
        try Data().write(to: dir.appendingPathComponent("log/go"))
        let result = await pending.value
        XCTAssertNil(result)
        XCTAssertEqual(model.currentOpenMontageJob?.id, "other-job")
        XCTAssertFalse(model.isBusy)
    }

    @MainActor
    func testOnlineMusicDownloadFailureAndCancellationDoNotSelectOrPrepare() async throws {
        for cancelled in [false, true] {
            let (model, _, dir) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: dir) }
            let job = try await loadMusicJob(model, dir, referenceAvailable: false)
            let marker = cancelled ? "download_wait" : "download_fail"
            try Data().write(to: dir.appendingPathComponent("log/\(marker)"))
            let pending = Task { await model.downloadOpenMontageMusic(job, searchID: String(repeating: "a", count: 32), trackID: "10", rightsConfirmed: true) }
            if cancelled {
                let blocked = await waitForFile(dir.appendingPathComponent("log/download_blocked"))
                XCTAssertTrue(blocked)
                pending.cancel()
            }
            let result = await pending.value
            XCTAssertNil(result)
            XCTAssertFalse(model.isBusy)
            XCTAssertEqual(model.currentOpenMontageJob, job)
            XCTAssertEqual(commandsLog(dir).count, 2)
            XCTAssertTrue(model.message != nil)
        }
    }

    func testOnlineMusicRequestBoundsAndTrim() {
        XCTAssertEqual(OpenMontageMusicSearchRequest.make(query: " piano ", duration: 30)?.query, "piano")
        XCTAssertEqual(OpenMontageMusicSearchRequest.make(query: "piano", duration: 0.5)?.minimum, 1)
        for duration in [0.0, 601, Double.nan, Double.infinity] {
            XCTAssertNil(OpenMontageMusicSearchRequest.make(query: "piano", duration: duration))
        }
        XCTAssertNil(OpenMontageMusicSearchRequest.make(query: "  ", duration: 30))
        XCTAssertNil(OpenMontageMusicSearchRequest.make(query: String(repeating: "x", count: 301), duration: 30))
    }

    /// Mount the production SwiftUI pane in an offscreen test window. This is
    /// native lifecycle coverage, not a claim that live computer control works.
    @MainActor
    func testMountedMusicPaneLoadsWithoutPreparingImportingOrApproving() async throws {
        try await checkMountedMusicPane(libraryFails: false)
    }

    @MainActor
    func testMountedMusicPaneLibraryFailureLeavesJobAndApprovalsUntouched() async throws {
        try await checkMountedMusicPane(libraryFails: true)
    }

    @MainActor
    func testMountedMusicPaneEmptyLibraryLeavesJobAndApprovalsUntouched() async throws {
        try await checkMountedMusicPane(libraryFails: false, emptyLibrary: true)
    }

    @MainActor
    private func checkMountedMusicPane(libraryFails: Bool, emptyLibrary: Bool = false) async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        if libraryFails {
            try Data().write(to: tempDir.appendingPathComponent("log/music_library_fail"))
        }
        if emptyLibrary {
            try Data().write(to: tempDir.appendingPathComponent("log/music_library_empty"))
        }
        let job = try await loadMusicJob(model, tempDir, referenceAvailable: true)
        var closeCount = 0
        let pane = OpenMontageMusicPane(job: job, close: { closeCount += 1 }).environmentObject(model)
        let host = NSHostingView(rootView: pane)
        host.frame = NSRect(x: 0, y: 0, width: 780, height: 900)
        let window = NSWindow(contentRect: host.frame, styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = host
        defer { window.orderOut(nil); window.contentView = nil }
        host.layoutSubtreeIfNeeded()
        let deadline = Date().addingTimeInterval(6)
        while !commandsLog(tempDir).contains(where: { $0.hasPrefix("list_openmontage_music_library:") }), Date() < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        // Let the asynchronous Bridge reply update the mounted native view.
        try await Task.sleep(for: .milliseconds(150))
        host.layoutSubtreeIfNeeded()
        host.rootView = pane
        host.layoutSubtreeIfNeeded()
        XCTAssertGreaterThan(host.fittingSize.height, 300)
        XCTAssertEqual(commandsLog(tempDir), ["list_openmontage_jobs",
            "list_openmontage_music_library:{\"workspace_root\": \"\(tempDir.path)\"}"])
        XCTAssertEqual(model.openMontageJobs, [job])
        XCTAssertFalse(model.isBusy)
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(store.state.runProjection)
        XCTAssertNil(job.musicStatus)
        XCTAssertNil(job.finalStatus)
        XCTAssertEqual(closeCount, 0)
    }

    @MainActor
    func testMusicLibraryReadIsWorkspaceBoundAndDoesNotPrepareOrSelectRun() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let library = try await model.listOpenMontageMusicLibrary()
        XCTAssertEqual(library?.tracks.first?.displayName, "Winter")
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(store.state.runProjection)
        XCTAssertFalse(model.isBusy)
        XCTAssertEqual(commandsLog(tempDir), ["list_openmontage_music_library:{\"workspace_root\": \"\(tempDir.path)\"}"])
    }

    @MainActor
    func testLateMusicLibraryResponseCannotReachAnotherWorkspace() async throws {
        let (model, _, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        try "wait".write(to: tempDir.appendingPathComponent("log/music_wait"), atomically: true, encoding: .utf8)
        let request = Task { try await model.listOpenMontageMusicLibrary() }
        let blocked = await waitForFile(tempDir.appendingPathComponent("log/music_blocked"))
        XCTAssertTrue(blocked)
        model.configuration.workspaceRoot = tempDir.appendingPathComponent("new-workspace").path
        try "go".write(to: tempDir.appendingPathComponent("log/go"), atomically: true, encoding: .utf8)
        let result = try await request.value
        XCTAssertNil(result)
        XCTAssertEqual(commandsLog(tempDir).count, 1)
    }

    @MainActor
    func testValidRunSummaryProjectionCommitsToStore() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let summary = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summary))
        XCTAssertEqual(store.state.runProjection, MontageRunProjection(runID: "run-a", nextAction: "await_approval:intake", approvalGate: "intake"))
        XCTAssertEqual(model.selectedRunID, "run-a")
        XCTAssertEqual(model.selectedRun, summary)
    }

    @MainActor
    func testInvalidRunSummaryProjectionFailsClosed() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let good = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(good))

        // 非法 runID：投影失败必须清空旧的选中与 gate。
        let badRunID = makeSummary(runID: "not-a-run", nextAction: "await_approval:intake")
        XCTAssertFalse(model.updateSelectedRun(badRunID))
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(model.selectedRun)
        XCTAssertNil(store.state.runProjection)
        XCTAssertNotNil(model.message, "fail closed 必须显示有界错误")

        // gate 不自洽无法经 RunSummary 表达（approvalGate 由 nextAction 推导），
        // 不自洽 gate 只可能来自 Agent projection，由
        // testAgentProjectionInvalidFailsClosedWithoutBridgeCall 覆盖。
    }

    // MARK: - inspect 迟到响应 guard

    @MainActor
    func testLateInspectResponseForRunADoesNotProjectIntoRunB() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let logDir = tempDir.appendingPathComponent("log")
        try "run-a".write(to: logDir.appendingPathComponent("inspect_wait"), atomically: true, encoding: .utf8)

        let taskA = Task { _ = try? await model.inspect(runID: "run-a") }
        let blocked = await waitForFile(logDir.appendingPathComponent("inspect_blocked"))
        XCTAssertTrue(blocked, "run-a inspect 必须已阻塞")
        try? await model.inspect(runID: "run-b")
        try Data().write(to: logDir.appendingPathComponent("go"))
        await taskA.value

        XCTAssertEqual(model.selectedRunID, "run-b", "run A 的迟到 inspect 响应不得覆盖 run B 的选中")
        XCTAssertEqual(store.state.runProjection?.runID, "run-b")
        XCTAssertEqual(store.state.runProjection?.nextAction, "await_approval:intake")
    }

    // MARK: - Engine health

    @MainActor
    func testCandidateReviewPlanPreviewCommitsOnlyAtExactRunGate() async throws {
        let (model, _, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        try writeOverride(tempDir, runID: "run-a", nextAction: "attach_phase17_strict_review")
        XCTAssertTrue(model.updateSelectedRun(makeSummary(runID: "run-a", nextAction: "attach_phase17_strict_review")))

        await model.previewCandidateReviewPlan()

        XCTAssertEqual(model.candidateReviewPlan?.batchCount, 1)
        XCTAssertEqual(model.candidateReviewPlan?.batches.first?.targets.first?.candidateID, "cand-1")
        XCTAssertTrue(commandsLog(tempDir).contains("preview_candidate_review_plan:run-a"))
        let moved = makeSummary(runID: "run-a", nextAction: "await_approval:candidate_review")
        XCTAssertTrue(model.updateSelectedRun(moved))
        XCTAssertNil(model.candidateReviewPlan, "gate 离开 strict review 后必须清 ephemeral plan")
    }

    @MainActor
    func testAgentBuildPhase18AHandoffLoadsOnlyAfterCanonicalBridgeReadback() async throws {
        let (model, _, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        try writePhase18AReadyOverride(tempDir, runID: "run-a")
        try await model.inspect(runID: "run-a")
        XCTAssertTrue(model.selectedRun?.canBuildPhase18ALiveHandoff == true)

        let hint = Phase18ALiveHandoffProjection(
            runID: "run-a",
            manifestSHA256: String(repeating: "a", count: 64),
            resolveExecutionRequestSHA256: String(repeating: "d", count: 64)
        )
        await model.handleAgentToolFinished(
            toolName: ClaudeNDJSONStreamParser.phase18ABuildHandoffToolName,
            projection: nil,
            phase18ALiveHandoffProjection: hint
        )

        XCTAssertEqual(model.phase18aLiveHandoff?.runID, "run-a")
        XCTAssertEqual(
            model.phase18aLiveHandoff?.resolveExecutionRequestSHA256,
            String(repeating: "d", count: 64)
        )
        XCTAssertTrue(commandsLog(tempDir).contains("build_phase18a_live_handoff:run-a"))
        XCTAssertFalse(model.phase18aLiveHandoff?.sortedJSONString?.contains(#""confirm_token":"#) == true)
    }

    @MainActor
    func testBridgeLoadSuccessDoesNotMarkEngineReadyButCapabilitiesReadbackDoes() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        await model.load()
        XCTAssertNil(model.message)
        XCTAssertEqual(model.capabilities?.bridgeVersion, "test-fake")
        XCTAssertEqual(store.state.engineHealth, .unknown, "Bridge/App load 成功不能冒充 MCP Engine ready")

        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_capabilities", projection: nil)
        XCTAssertEqual(store.state.engineHealth, .ready, "只有成功的 montage_capabilities readback 可标 ready")
    }

    @MainActor
    func testFailedOrIgnoredToolsNeverMarkEngineUnavailable() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_capabilities", projection: nil)
        XCTAssertEqual(store.state.engineHealth, .ready)

        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_inspect_run", projection: nil)
        await model.handleAgentToolFinished(toolName: "mcp__davinci-resolve-pro__project_open", projection: nil)
        await model.handleAgentToolFinished(toolName: "Bash", projection: nil)
        XCTAssertEqual(store.state.engineHealth, .ready, "失败/忽略工具不是 engine unavailable 的充分证据")
    }

    /// Engine ready 必须来自"成功 capabilities 回调 + canonical 只读 readback
    /// 成功"：list_runs 失败时保持此前 health（unknown/ready），不得标 ready，
    /// 且必须显示有界错误。
    @MainActor
    func testCapabilitiesReadbackFailureKeepsPreviousHealthAndShowsBoundedError() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let logDir = tempDir.appendingPathComponent("log")

        // 首次 capabilities readback 失败：保持 unknown，显示有界错误。
        try Data().write(to: logDir.appendingPathComponent("fail_list"))
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_capabilities", projection: nil)
        XCTAssertEqual(store.state.engineHealth, .unknown, "canonical readback 失败不得标 ready")
        XCTAssertNotNil(model.message, "readback 失败必须显示有界错误")

        // 故障消失后 readback 成功：标 ready 并清除错误。
        try FileManager.default.removeItem(at: logDir.appendingPathComponent("fail_list"))
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_capabilities", projection: nil)
        XCTAssertEqual(store.state.engineHealth, .ready)
        XCTAssertNil(model.message)

        // 已 ready 后 readback 再次失败：保持 ready（不擅自改 unavailable），显示有界错误。
        try Data().write(to: logDir.appendingPathComponent("fail_list"))
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_capabilities", projection: nil)
        XCTAssertEqual(store.state.engineHealth, .ready, "readback 失败必须保持此前 health")
        XCTAssertNotNil(model.message)
    }

    // MARK: - 工具闭集：未知/Resolve/治理工具不触 Bridge

    @MainActor
    func testUnknownResolveAndGovernanceToolsDoNotCallBridge() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        await model.handleAgentToolFinished(toolName: "Bash", projection: nil)
        await model.handleAgentToolFinished(toolName: "mcp__davinci-resolve-pro__resolve_open_project", projection: nil)
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__approve", projection: nil)
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_capabilities_extra", projection: nil)
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine-other__montage_list_runs", projection: nil)

        XCTAssertTrue(commandsLog(tempDir).isEmpty, "闭集外工具名不得触发任何 Bridge 调用：\(commandsLog(tempDir))")
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(store.state.runProjection)
        XCTAssertEqual(store.state.engineHealth, .unknown)
    }

    @MainActor
    func testSuccessfulColorAndStyleFollowCanonicalChildFromPinnedParent() async throws {
        for sourceColor in [true, false] {
            let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: directory) }
            await model.refreshOpenMontageJobs()
            let original = try XCTUnwrap(model.openMontageJobs.first)
            var parent = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(original)) as? [String: Any])
            var other = parent; other["job_id"] = "other"
            let override = directory.appendingPathComponent("log/jobs_override.json")
            try JSONSerialization.data(withJSONObject: ["jobs": [parent, other]]).write(to: override)
            await model.refreshOpenMontageJobs()
            model.openMontageWorkbenchSelection.select(original.id, in: model.openMontageJobs)
            var child = parent; child["job_id"] = "child"
            let childPath = directory.appendingPathComponent("work/child/assembly-plan.json").path
            child["plan_path"] = childPath
            if sourceColor {
                parent["source_color_execution_status"] = "source_color_applied_pending_picture_review"
                parent["source_color_child_plan_path"] = childPath
            } else {
                parent["style_execution_status"] = "styled_variant_pending_review"
                parent["styled_job_id"] = "child"
            }
            try JSONSerialization.data(withJSONObject: ["jobs": [parent, other, child]]).write(to: override)
            let name = sourceColor ? "montage_execute_openmontage_source_color" : "montage_execute_openmontage_style"
            if sourceColor {
                let ready = await model.refreshOpenMontageForAgentAdmission()
                XCTAssertFalse(ready, "canonical child follows, but this fixture has no verified native connection")
            } else {
                await model.handleAgentToolFinished(toolName: AppModel.MontageEngineTool.serverPrefix + name, projection: nil)
            }
            XCTAssertEqual(model.currentOpenMontageJob?.id, "child")
            XCTAssertEqual(model.selectedOpenMontageContext?.planPath, childPath)
        }
    }

    @MainActor
    private func prepareColorHandoffFixture(failure: Bool = false, unknown: Bool = false) async throws -> (AppModel, URL, String) {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        await model.refreshOpenMontageJobs()
        let original = try XCTUnwrap(model.openMontageJobs.first)
        model.openMontageWorkbenchSelection.select(original.id, in: model.openMontageJobs)
        var parent = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(original)) as? [String: Any])
        var child = parent; child["job_id"] = "child"
        let childPath = directory.appendingPathComponent("work/child/assembly-plan.json").path
        child["plan_path"] = childPath
        parent["source_color_execution_status"] = "source_color_applied_pending_picture_review"
        parent["source_color_child_plan_path"] = childPath
        parent["source_color_execution_path"] = directory.appendingPathComponent("work/child/source-color-operation.json").path
        try JSONSerialization.data(withJSONObject: ["jobs": [parent, child]]).write(to: directory.appendingPathComponent("log/jobs_override.json"))
        var connection: [String: Any] = ["parent": original.planPath, "child": childPath, "fail_prepare": failure]
        if unknown { connection["inspect_state"] = "outcome_unknown" }
        try JSONSerialization.data(withJSONObject: connection).write(to: directory.appendingPathComponent("log/connection_fixture.json"))
        return (model, directory, childPath)
    }

    @MainActor
    func testLegacyColorChildSelectionNeverRestartsRetiredConnection() async throws {
        for failure in [false, true] {
            let (model, directory, childPath) = try await prepareColorHandoffFixture(failure: failure)
            defer { try? FileManager.default.removeItem(at: directory) }
            await model.handleAgentToolFinished(toolName: AppModel.MontageEngineTool.serverPrefix + "montage_execute_openmontage_source_color", projection: nil)
            XCTAssertEqual(model.currentOpenMontageJob?.planPath, childPath)
            for _ in 0..<2 {
                let ready = await model.refreshOpenMontageForAgentAdmission()
                XCTAssertFalse(ready)
                XCTAssertTrue(model.message?.contains("旧连接已停用") == true)
            }
            try Data("verified".utf8).write(to: directory.appendingPathComponent("log/connection_phase"))
            let historicalVerified = await model.refreshOpenMontageForAgentAdmission()
            XCTAssertFalse(historicalVerified)
            XCTAssertEqual(model.currentOpenMontageJob?.planPath, childPath)
            XCTAssertFalse(commandsLog(directory).contains { $0.contains("resolve_connection:") })
        }
    }

    @MainActor
    func testColorHandoffNeverReplacesUnknownParentSession() async throws {
        let (model, directory, _) = try await prepareColorHandoffFixture(unknown: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let ready = await model.refreshOpenMontageForAgentAdmission()
        XCTAssertFalse(ready)
        XCTAssertFalse(commandsLog(directory).contains { $0.hasPrefix("prepare_internal_resolve_connection:") })
    }

    @MainActor
    func testAdmissionReadbackDoesNotOverrideUserSelectingAwayAndBack() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshOpenMontageJobs()
        let original = try XCTUnwrap(model.openMontageJobs.first)
        var parent = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(original)) as? [String: Any])
        var other = parent; other["job_id"] = "other"
        let override = directory.appendingPathComponent("log/jobs_override.json")
        try JSONSerialization.data(withJSONObject: ["jobs": [parent, other]]).write(to: override)
        await model.refreshOpenMontageJobs()
        model.openMontageWorkbenchSelection.select(original.id, in: model.openMontageJobs)
        var child = parent; child["job_id"] = "child"
        let childPath = directory.appendingPathComponent("work/child/assembly-plan.json").path
        child["plan_path"] = childPath
        parent["source_color_execution_status"] = "source_color_applied_pending_picture_review"
        parent["source_color_child_plan_path"] = childPath
        try JSONSerialization.data(withJSONObject: ["jobs": [parent, other, child]]).write(to: override)
        try Data().write(to: directory.appendingPathComponent("log/jobs_wait"))
        let task = Task { await model.refreshOpenMontageForAgentAdmission() }
        let blocked = directory.appendingPathComponent("log/jobs_blocked")
        for _ in 0..<100 where !FileManager.default.fileExists(atPath: blocked.path) {
            try await Task.sleep(nanoseconds: 20_000_000)
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: blocked.path))
        model.openMontageWorkbenchSelection.select("other", in: model.openMontageJobs)
        model.openMontageWorkbenchSelection.select(original.id, in: model.openMontageJobs)
        try Data().write(to: directory.appendingPathComponent("log/jobs_go"))
        let ready = await task.value
        XCTAssertFalse(ready, "selection alone cannot admit an unverified connection")
        XCTAssertEqual(model.currentOpenMontageJob?.id, original.id)
    }


    @MainActor
    private func officialConnectionFixture() async throws -> (AppModel, URL, OpenMontageJob, OpenMontageJob) {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        await model.refreshOpenMontageJobs()
        var official = try XCTUnwrap(model.currentOpenMontageJob)
        official.resolveBackend = ResolveConnection.officialBackend
        var peer = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(official)) as? [String: Any])
        peer["job_id"] = "peer"; peer["plan_path"] = directory.appendingPathComponent("work/openmontage-app-peer/assembly-plan.json").path
        peer["plan_sha256"] = String(repeating: "b", count: 64)
        let other = try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: peer))
        try JSONEncoder().encode(OpenMontageJobList(jobs: [official, other]))
            .write(to: directory.appendingPathComponent("log/jobs_override.json"))
        await model.refreshOpenMontageJobs()
        model.openMontageWorkbenchSelection.select(official.id, in: model.openMontageJobs)
        return (model, directory, official, other)
    }

    @MainActor
    func testOfficialTaskConnectsWithoutLegacyStartupOrWriteReadiness() async throws {
        let (model, directory, job, _) = try await officialConnectionFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        let result = await model.resolveConnection(launch: true, job: job)
        XCTAssertEqual(result?.state, "connected")
        XCTAssertEqual(result?.writeReady, false)
        XCTAssertEqual(result?.planSHA256, job.planSHA256)
        let legacy = await model.startInternalResolveConnection(job: job)
        XCTAssertNil(legacy)
        let commands = commandsLog(directory)
        XCTAssertEqual(commands.filter { $0.hasPrefix("connect_resolve_connection:") }.count, 1)
        XCTAssertFalse(commands.contains { $0.contains("internal_resolve_connection") })
    }

    @MainActor
    func testOfficialAdmissionWaitsForReadbackLongerThanFifteenSeconds() async throws {
        let (model, directory, _, _) = try await officialConnectionFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        model.isBusy = true
        let admission = Task { await model.refreshOpenMontageForAgentAdmission() }
        try await Task.sleep(for: .seconds(16))
        XCTAssertFalse(commandsLog(directory).contains { $0.hasPrefix("inspect_resolve_connection:") })
        model.isBusy = false
        let admitted = await admission.value
        XCTAssertTrue(admitted, model.message ?? "")
        XCTAssertEqual(commandsLog(directory).filter { $0.hasPrefix("inspect_resolve_connection:") }.count, 1)
    }

    @MainActor
    func testReadbackWaitTimeoutAndCancellationNeverInspectOrReplay() async throws {
        let (model, directory, _, _) = try await officialConnectionFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        model.isBusy = true
        let timedOut = await model.waitForOpenMontageReadbacks(timeout: .milliseconds(60))
        XCTAssertFalse(timedOut)
        let admission = Task { await model.refreshOpenMontageForAgentAdmission() }
        await Task.yield()
        admission.cancel()
        let admitted = await admission.value
        XCTAssertFalse(admitted)
        XCTAssertTrue(model.isBusy, "Cancelling admission must not cancel the operation it was waiting for")
        XCTAssertFalse(commandsLog(directory).contains { $0.hasPrefix("inspect_resolve_connection:") })
        model.isBusy = false
    }

    @MainActor
    func testReadbackWaitRejectsConfigurationChangingAwayAndBack() async throws {
        let (model, directory, _, _) = try await officialConnectionFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        let original = model.configuration
        model.isBusy = true
        let admission = Task { await model.refreshOpenMontageForAgentAdmission() }
        try await Task.sleep(for: .milliseconds(80))
        model.configuration.workspaceRoot = original.workspaceRoot + "/other"
        model.configuration = original
        model.isBusy = false
        let admitted = await admission.value
        XCTAssertFalse(admitted)
        XCTAssertFalse(commandsLog(directory).contains { $0.hasPrefix("inspect_resolve_connection:") })
    }

    @MainActor
    func testOfficialAdmissionUsesOfficialReadbackWithoutLegacyHost() async throws {
        let (model, directory, _, _) = try await officialConnectionFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        let admitted = await model.refreshOpenMontageForAgentAdmission()
        XCTAssertTrue(admitted, model.message ?? "")
        let commands = commandsLog(directory)
        XCTAssertEqual(commands.filter { $0.hasPrefix("inspect_resolve_connection:") }.count, 1)
        XCTAssertFalse(commands.contains { $0.contains("internal_resolve_connection") })
        XCTAssertFalse(commands.contains { $0.hasPrefix("connect_resolve_connection:") })
    }

    @MainActor
    func testOfficialAdmissionRejectsPendingMissingCapabilitiesAndUnavailableResolve() async throws {
        let overrides: [[String: Any]] = [
            ["native_write_pending": true], ["native_write_pending": NSNull()],
            ["production_commands": []], ["production_commands": NSNull()],
            ["state": "not_running", "read_verified": false], ["write_ready": true]
        ]
        for override in overrides {
            let (model, directory, _, _) = try await officialConnectionFixture()
            defer { try? FileManager.default.removeItem(at: directory) }
            try JSONSerialization.data(withJSONObject: override)
                .write(to: directory.appendingPathComponent("log/direct_connection_override.json"))
            let admitted = await model.refreshOpenMontageForAgentAdmission()
            XCTAssertFalse(admitted, "override=\(override)")
            XCTAssertFalse(commandsLog(directory).contains { $0.contains("internal_resolve_connection") })
            XCTAssertFalse(commandsLog(directory).contains { $0.hasPrefix("connect_resolve_connection:") })
        }
    }

    @MainActor
    func testOfficialAdmissionRejectsWrongOwnedProjectOrTimeline() async throws {
        for field in ["project_id", "working_timeline_id"] {
            let (model, directory, job, peer) = try await officialConnectionFixture()
            defer { try? FileManager.default.removeItem(at: directory) }
            var bound = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(job)) as? [String: Any])
            bound["project_id"] = "p"; bound["project_name"] = "parent"
            bound["working_timeline_id"] = "t"; bound["timeline_name"] = "timeline"
            bound[field] = "different-owned-identity"
            let other = try JSONSerialization.jsonObject(with: JSONEncoder().encode(peer))
            try JSONSerialization.data(withJSONObject: ["jobs": [bound, other]])
                .write(to: directory.appendingPathComponent("log/jobs_override.json"))
            let admitted = await model.refreshOpenMontageForAgentAdmission()
            XCTAssertFalse(admitted, field)
            XCTAssertTrue(model.message?.contains(field == "project_id" ? "当前项目" : "当前时间线") == true, model.message ?? "")
            XCTAssertFalse(commandsLog(directory).contains { $0.contains("internal_resolve_connection") })
        }
    }

    @MainActor
    func testOfficialAdmissionSelectionABADoesNotAdmitLateConnection() async throws {
        let (model, directory, job, peer) = try await officialConnectionFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        try Data().write(to: directory.appendingPathComponent("log/direct_connection_wait"))
        let task = Task { await model.refreshOpenMontageForAgentAdmission() }
        let blocked = await waitForFile(directory.appendingPathComponent("log/direct_connection_blocked"))
        XCTAssertTrue(blocked)
        model.openMontageWorkbenchSelection.select(peer.id, in: model.openMontageJobs)
        model.openMontageWorkbenchSelection.select(job.id, in: model.openMontageJobs)
        try Data().write(to: directory.appendingPathComponent("log/direct_connection_go"))
        let admitted = await task.value
        XCTAssertFalse(admitted)
        XCTAssertFalse(commandsLog(directory).contains { $0.contains("internal_resolve_connection") })
    }

    @MainActor
    func testUnknownTaskBackendNeverStartsEitherConnectionDuringAdmission() async throws {
        let (model, directory, job, peer) = try await officialConnectionFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        var unknown = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(job)) as? [String: Any])
        unknown["resolve_backend"] = "unrecognized-provider"
        let other = try JSONSerialization.jsonObject(with: JSONEncoder().encode(peer))
        try JSONSerialization.data(withJSONObject: ["jobs": [unknown, other]])
            .write(to: directory.appendingPathComponent("log/jobs_override.json"))
        let admitted = await model.refreshOpenMontageForAgentAdmission()
        XCTAssertFalse(admitted)
        let commands = commandsLog(directory)
        XCTAssertFalse(commands.contains { $0.contains("internal_resolve_connection") || $0.hasPrefix("connect_resolve_connection:") || $0.hasPrefix("inspect_resolve_connection:") })
    }

    @MainActor
    func testOfficialConnectionLateSelectionAwayAndBackIsDiscarded() async throws {
        let (model, directory, job, peer) = try await officialConnectionFixture()
        defer { try? FileManager.default.removeItem(at: directory) }
        try Data().write(to: directory.appendingPathComponent("log/direct_connection_wait"))
        let task = Task { await model.resolveConnection(launch: false, job: job) }
        let blocked = await waitForFile(directory.appendingPathComponent("log/direct_connection_blocked"))
        XCTAssertTrue(blocked)
        model.openMontageWorkbenchSelection.select(peer.id, in: model.openMontageJobs)
        model.openMontageWorkbenchSelection.select(job.id, in: model.openMontageJobs)
        try Data().write(to: directory.appendingPathComponent("log/direct_connection_go"))
        let result = await task.value
        XCTAssertNil(result)
        XCTAssertEqual(model.currentOpenMontageJob?.id, job.id)
    }

    @MainActor
    func testOfficialGlobalConnectionLateConfigurationRoundtripIsDiscarded() async throws {
        let defaults = UserDefaults.standard
        let keys = ["montage.workspaceRoot", "montage.pythonExecutable", "montage.runRoot", "montage.claudeExecutable"]
        let saved = keys.map { defaults.object(forKey: $0) }
        defer { for (key, old) in zip(keys, saved) { restoreDefault(defaults, key: key, old: old) } }
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        let original = model.configuration
        try Data().write(to: directory.appendingPathComponent("log/direct_connection_wait"))
        let task = Task { await model.resolveConnection(launch: false, job: nil) }
        let blocked = await waitForFile(directory.appendingPathComponent("log/direct_connection_blocked"))
        XCTAssertTrue(blocked)
        model.updateConfiguration(workspaceRoot: directory.appendingPathComponent("other").path,
            pythonExecutable: original.pythonExecutable, runRoot: directory.appendingPathComponent("other/runs").path)
        model.updateConfiguration(workspaceRoot: original.workspaceRoot,
            pythonExecutable: original.pythonExecutable, runRoot: original.runRoot)
        try Data().write(to: directory.appendingPathComponent("log/direct_connection_go"))
        let result = await task.value
        XCTAssertNil(result)
        XCTAssertEqual(model.configuration, original)
    }

    @MainActor
    func testRetiredStartupNeverDispatchesForAnyHistoricalRecoveryState() async throws {
        let fixtures: [[String: Any]] = [[:], ["recovery_fixture": true],
            ["recovery_fixture": true, "already_isolated": true],
            ["recovery_fixture": true, "fail_readback_inspect": true],
            ["recovery_fixture": true, "readback_inspect_delay": 30], ["fail_verify": true]]
        for extra in fixtures {
            let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: directory) }
            await model.refreshOpenMontageJobs()
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let configuration = model.configuration
            var config: [String: Any] = ["parent": job.planPath, "child": job.planPath]
            config.merge(extra) { _, new in new }
            try JSONSerialization.data(withJSONObject: config)
                .write(to: directory.appendingPathComponent("log/connection_fixture.json"))
            let before = commandsLog(directory)
            for recover in [false, true] {
                let result = await model.startInternalResolveConnection(job: job, recoverFailedAssembly: recover)
                XCTAssertNil(result)
                XCTAssertTrue(model.message?.contains("旧连接已停用") == true)
            }
            XCTAssertEqual(commandsLog(directory), before)
            XCTAssertEqual(model.currentOpenMontageJob?.id, job.id)
            XCTAssertEqual(model.configuration, configuration)
        }
    }

    @MainActor
    func testRetiredAdmissionRejectsVerifiedUnknownAndHandoffWithoutConnectionCommands() async throws {
        for state in ["verified", "outcome_unknown", "stopped", "code_changed"] {
            let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: directory) }
            await model.refreshOpenMontageJobs()
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let config: [String: Any] = ["parent": job.planPath, "child": job.planPath, "inspect_state": state,
                "assembly_handoff": ["origin_session_id": "origin", "plan_path": job.planPath,
                    "plan_sha256": job.planSHA256, "project_id": "p", "timeline_id": "t",
                    "receipt_sha256": String(repeating: "a", count: 64)]]
            try JSONSerialization.data(withJSONObject: config)
                .write(to: directory.appendingPathComponent("log/connection_fixture.json"))
            for _ in 0..<2 {
                let ready = await model.refreshOpenMontageForAgentAdmission()
                XCTAssertFalse(ready)
                XCTAssertTrue(model.message?.contains("旧连接已停用") == true)
            }
            XCTAssertEqual(model.currentOpenMontageJob?.id, job.id)
            XCTAssertFalse(commandsLog(directory).contains { $0.contains("resolve_connection:") || $0.hasPrefix("install_internal_resolve_menu:") })
        }
    }

    @MainActor
    func testNewPreparationSelectsUniqueCanonicalNewJobAfterPinnedOldTask() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshOpenMontageJobs()
        let original = try XCTUnwrap(model.openMontageJobs.first)
        let row = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(original)) as? [String: Any])
        var other = row
        other["job_id"] = "existing-other"
        var created = row
        created["job_id"] = "newly-prepared"
        created["plan_path"] = directory.appendingPathComponent("work/newly-prepared/assembly-plan.json").path
        let override = directory.appendingPathComponent("log/jobs_override.json")
        try JSONSerialization.data(withJSONObject: ["jobs": [row, other]]).write(to: override)
        await model.refreshOpenMontageJobs()
        model.openMontageWorkbenchSelection.select(original.id, in: model.openMontageJobs)
        XCTAssertEqual(model.openMontageWorkbenchSelection.pinnedJobID, original.id)
        try JSONSerialization.data(withJSONObject: ["jobs": [row, other, created]]).write(to: override)
        await model.handleAgentToolFinished(toolName: AppModel.MontageEngineTool.serverPrefix + "montage_prepare_openmontage_edit", projection: nil)
        XCTAssertEqual(model.currentOpenMontageJob?.id, "newly-prepared", "readback=\(model.openMontageJobsReadback) error=\(model.message ?? "none") jobs=\(model.openMontageJobs.map(\.id))")
        XCTAssertEqual(model.selectedOpenMontageContext?.jobID, "newly-prepared")
        try Data().write(to: directory.appendingPathComponent("log/jobs_fail"))
        await model.refreshOpenMontageJobs()
        XCTAssertNil(model.selectedOpenMontageContext)
        XCTAssertEqual(model.currentOpenMontageJob?.id, "newly-prepared", "readback=\(model.openMontageJobsReadback) error=\(model.message ?? "none") jobs=\(model.openMontageJobs.map(\.id))")
    }

    @MainActor
    func testOpenMontageToolCallbacksRefreshJobsWithoutInventingRunOrCompletion() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        for name in ["montage_prepare_openmontage_edit", "montage_execute_openmontage_edit",
                     "montage_prepare_openmontage_style", "montage_execute_openmontage_style",
                     "montage_inspect_openmontage_source_color",
            "montage_prepare_openmontage_source_color", "montage_execute_openmontage_source_color",
            "montage_inspect_openmontage_picture", "montage_prepare_openmontage_music", "montage_apply_openmontage_music", "montage_render_openmontage_final", "montage_reinspect_openmontage_final"] {
            await model.handleAgentToolFinished(toolName: AppModel.MontageEngineTool.serverPrefix + name,
                projection: MontageRunProjection(runID: "run-a", nextAction: "complete", approvalGate: nil))
            XCTAssertEqual(model.openMontageJobs.count, 1)
            XCTAssertEqual(model.openMontageJobs[0].status, "assembly_plan_ready")
            XCTAssertFalse(model.openMontageJobs[0].semanticConfirmationRequired)
            XCTAssertNil(model.selectedRunID)
            XCTAssertNil(store.state.runProjection)
            XCTAssertEqual(store.state.engineHealth, .unknown)
        }
        XCTAssertEqual(commandsLog(tempDir), Array(repeating: "list_openmontage_jobs", count: 12))
        let defaults = UserDefaults.standard
        let keys = ["montage.workspaceRoot", "montage.runRoot", "montage.pythonExecutable", "montage.claudeExecutable"]
        let saved = keys.map { defaults.object(forKey: $0) }
        defer { for (key, old) in zip(keys, saved) { restoreDefault(defaults, key: key, old: old) } }
        model.updateConfiguration(workspaceRoot: tempDir.appendingPathComponent("other").path,
            pythonExecutable: model.configuration.pythonExecutable, runRoot: model.configuration.runRoot)
        XCTAssertTrue(model.openMontageJobs.isEmpty, "workspace changes must clear old OpenMontage jobs")
    }

    /// App callbacks include the two OpenMontage tools; same-prefix impostors remain unknown.
    /// （缺精确后缀/带多余后缀/异 server 前缀）一律 nil。
    @MainActor
    func testMontageEngineToolClosedSetExactRawValues() {
        let prefix = AppModel.MontageEngineTool.serverPrefix
        let expected: Set<String> = [
            "montage_capabilities", "montage_list_runs", "montage_inspect_run",
            "montage_create_idea_run", "montage_list_discover_directions",
            "montage_create_discover_run", "montage_analyze_reference_video",
            "montage_prepare_reference_vision_job",
            "montage_create_reference_run", "montage_commit_reference_frame_review",
            "montage_preview_candidate_review_plan",
            "montage_build_candidate_review_bootstrap_handoff",
            "montage_preview_phase17_review", "montage_attach_phase17_review",
            "montage_build_phase18a_bootstrap_handoff",
            "montage_prepare_phase18a_dry_run", "montage_build_phase18a_live_handoff",
            "montage_import_phase18a_live_result", "montage_preview_phase18b1",
            "montage_import_phase18b1", "montage_preview_phase18b2",
            "montage_import_phase18b2", "montage_preview_delivery",
            "montage_import_delivery",
            "montage_prepare_openmontage_edit", "montage_execute_openmontage_edit",
            "montage_prepare_openmontage_style", "montage_execute_openmontage_style",
            "montage_inspect_openmontage_source_color",
            "montage_prepare_openmontage_source_color",
            "montage_execute_openmontage_source_color",
            "montage_create_openmontage_capture_continuation",
            "montage_inspect_openmontage_picture", "montage_prepare_openmontage_music", "montage_apply_openmontage_music", "montage_reinspect_openmontage_music", "montage_reconcile_openmontage_music", "montage_reconcile_openmontage_delivery_settings", "montage_reconcile_openmontage_delivery_start", "montage_reconcile_openmontage_completed_delivery", "montage_render_openmontage_final", "montage_reinspect_openmontage_final",
        ]
        let all = AppModel.MontageEngineTool.allCases
        XCTAssertEqual(all.count, 42, "闭集必须精确 42 个工具")
        XCTAssertEqual(Set(all.map(\.rawValue)), expected, "闭集 raw values 必须精确匹配")
        XCTAssertEqual(
            AppModel.MontageEngineTool(toolName: prefix + "montage_commit_reference_frame_review"),
            .commitReferenceFrameReview,
            "commit 工具必须能按完整名称精确解析"
        )
        XCTAssertNil(AppModel.MontageEngineTool(toolName: prefix + "montage_commit_reference_frame_review_extra"), "带多余后缀的同前缀伪工具必须拒绝")
        XCTAssertNil(AppModel.MontageEngineTool(toolName: prefix + "montage_commit_reference_frame"), "缺精确后缀的同前缀名称必须拒绝")
        XCTAssertNil(AppModel.MontageEngineTool(toolName: "mcp__montage-engine-other__montage_commit_reference_frame_review"), "异 server 前缀必须拒绝")
    }

    // MARK: - Agent projection readback

    @MainActor
    func testAgentProjectionCommitsOnlyWhenCanonicalInspectMatches() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let projection = MontageRunProjection(runID: "run-a", nextAction: "await_approval:intake", approvalGate: "intake")
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_import_phase18b1", projection: projection)

        XCTAssertNil(model.message, "canonical 一致时不得报错：\(model.message ?? "nil")")
        XCTAssertEqual(model.selectedRunID, "run-a")
        XCTAssertEqual(store.state.runProjection, projection)
        XCTAssertEqual(model.runs.map(\.id).sorted(), ["run-a", "run-b"], "readback 必须先只读 reload 列表")
        XCTAssertEqual(commandsLog(tempDir).filter { $0.hasPrefix("inspect_run:") }, ["inspect_run:run-a"])
    }

    @MainActor
    func testAgentProjectionMismatchFailsClosed() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let good = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(good))
        try writeOverride(tempDir, runID: "run-a", nextAction: "attach_phase17_strict_review")

        let projection = MontageRunProjection(runID: "run-a", nextAction: "await_approval:intake", approvalGate: "intake")
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_import_phase18b1", projection: projection)

        XCTAssertNotNil(model.message, "不一致必须 fail closed 并显示有界错误")
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(model.selectedRun)
        XCTAssertNil(store.state.runProjection)
    }

    @MainActor
    func testAgentProjectionInvalidFailsClosedWithoutBridgeCall() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let good = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(good))

        let invalid = MontageRunProjection(runID: "run-a", nextAction: "await_approval:intake", approvalGate: "other-gate")
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_import_phase18b1", projection: invalid)

        XCTAssertNotNil(model.message)
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(model.selectedRun)
        XCTAssertNil(store.state.runProjection)
        XCTAssertTrue(commandsLog(tempDir).isEmpty, "非法投影不得触 Bridge")
    }

    @MainActor
    func testAgentReadbackLateResponseForRunADoesNotProjectIntoRunB() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let logDir = tempDir.appendingPathComponent("log")
        try "run-a".write(to: logDir.appendingPathComponent("inspect_wait"), atomically: true, encoding: .utf8)

        let summaryB = makeSummary(runID: "run-b", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summaryB))

        let projection = MontageRunProjection(runID: "run-a", nextAction: "await_approval:intake", approvalGate: "intake")
        let task = Task { await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_import_phase18b1", projection: projection) }
        let blocked = await waitForFile(logDir.appendingPathComponent("inspect_blocked"))
        XCTAssertTrue(blocked, "run-a readback 必须已阻塞")
        try Data().write(to: logDir.appendingPathComponent("go"))
        await task.value

        XCTAssertEqual(model.selectedRunID, "run-b", "run A 的迟到 readback 不得投影到 run B")
        XCTAssertEqual(store.state.runProjection?.runID, "run-b")
        XCTAssertNotNil(model.message, "丢弃时应有有界提示")
    }

    /// isBusy 期间到达的成功投影回调不得 silent-drop：必须排队，当前桥接操作
    /// 解除后恰好执行一次 canonical inspect 并正确投影；不得并发启动第二个
    /// Bridge（用阻塞桥接协调，无脆弱 sleep）。
    @MainActor
    func testAgentReadbackQueuedWhileBusyStillExecutesExactlyOnce() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let logDir = tempDir.appendingPathComponent("log")
        try Data().write(to: logDir.appendingPathComponent("list_wait"))

        let loadTask = Task { await model.load() }
        let blocked = await waitForFile(logDir.appendingPathComponent("list_blocked"))
        XCTAssertTrue(blocked, "load 的 list_runs 必须已阻塞（readback 在途）")
        XCTAssertTrue(model.isBusy)

        let projection = MontageRunProjection(runID: "run-a", nextAction: "await_approval:intake", approvalGate: "intake")
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_import_phase18b1", projection: projection)
        XCTAssertTrue(commandsLog(tempDir).filter { $0.hasPrefix("inspect_run:") }.isEmpty, "isBusy 期间不得立即启动第二个 Bridge")

        try Data().write(to: logDir.appendingPathComponent("go"))
        await loadTask.value

        XCTAssertEqual(commandsLog(tempDir).filter { $0.hasPrefix("inspect_run:") }, ["inspect_run:run-a"], "排队 readback 必须恰好执行一次 canonical inspect")
        XCTAssertNil(model.message)
        XCTAssertEqual(model.selectedRunID, "run-a")
        XCTAssertEqual(store.state.runProjection, projection)
    }

    /// isBusy 期间到达的多个成功回调（capabilities + 投影）按 FIFO 全部最终
    /// 执行，各自完成相应 readback。
    @MainActor
    func testMultipleReadbacksQueuedWhileBusyAllExecuteInOrder() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let logDir = tempDir.appendingPathComponent("log")
        try Data().write(to: logDir.appendingPathComponent("list_wait"))

        let loadTask = Task { await model.load() }
        let blocked = await waitForFile(logDir.appendingPathComponent("list_blocked"))
        XCTAssertTrue(blocked, "load 的 list_runs 必须已阻塞")

        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_capabilities", projection: nil)
        let projection = MontageRunProjection(runID: "run-a", nextAction: "await_approval:intake", approvalGate: "intake")
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_import_phase18b1", projection: projection)

        try Data().write(to: logDir.appendingPathComponent("go"))
        await loadTask.value

        XCTAssertEqual(commandsLog(tempDir).filter { $0.hasPrefix("inspect_run:") }, ["inspect_run:run-a"], "排队 readback 必须各执行一次")
        XCTAssertEqual(store.state.engineHealth, .ready, "排队的 capabilities readback 必须最终执行并标 ready")
        XCTAssertEqual(model.selectedRunID, "run-a")
        XCTAssertEqual(store.state.runProjection, projection)
    }

    /// 压力回归：bridge busy 时排 64 个轻量成功回调（63 listRuns + 1 projection
    /// 锚点），释放后全部执行；drain 必须非递归（嵌套 perform 不再递归 drain），
    /// FIFO 顺序与命令计数精确，且不 silent-drop、不并发启动第二个 Bridge。
    /// 协调用桥接文件，无脆弱 sleep。
    @MainActor
    func testManyReadbacksQueuedWhileBusyAllExecuteInFIFOWithoutRecursion() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let logDir = tempDir.appendingPathComponent("log")
        try Data().write(to: logDir.appendingPathComponent("list_wait"))

        let loadTask = Task { await model.load() }
        let blocked = await waitForFile(logDir.appendingPathComponent("list_blocked"))
        XCTAssertTrue(blocked, "load 的 list_runs 必须已阻塞（readback 在途）")
        XCTAssertTrue(model.isBusy)

        let projection = MontageRunProjection(runID: "run-a", nextAction: "await_approval:intake", approvalGate: "intake")
        let count = 64
        for index in 0..<count {
            if index == 32 {
                await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_import_phase18b1", projection: projection)
            } else {
                await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_list_runs", projection: nil)
            }
        }
        XCTAssertTrue(commandsLog(tempDir).filter { $0.hasPrefix("inspect_run:") }.isEmpty, "isBusy 期间不得立即启动 readback Bridge")

        try Data().write(to: logDir.appendingPathComponent("go"))
        await loadTask.value

        let commands = commandsLog(tempDir)
        XCTAssertEqual(Array(commands.prefix(2)), ["capabilities", "list_runs"], "load 的两条命令必须先执行")
        let rest = Array(commands.dropFirst(2))
        XCTAssertEqual(rest.count, count + 1, "63 个 list readback + 1 个 projection readback（list+inspect）= 65 条命令")
        XCTAssertTrue(rest[0..<32].allSatisfy { $0 == "list_runs" }, "前 32 个 listRuns 回调必须先执行（FIFO）")
        XCTAssertEqual(rest[32], "list_runs", "第 33 位 projection readback 先只读 reload")
        XCTAssertEqual(rest[33], "inspect_run:run-a", "projection readback 必须恰好执行一次 canonical inspect")
        XCTAssertTrue(rest[34...].allSatisfy { $0 == "list_runs" }, "剩余 listRuns 回调必须按 FIFO 继续")
        XCTAssertEqual(commandsLog(tempDir).filter { $0.hasPrefix("inspect_run:") }.count, 1, "inspect 不得重复")

        XCTAssertNil(model.message, "全部 readback 成功不得有错误：\(model.message ?? "nil")")
        XCTAssertFalse(model.isBusy)
        XCTAssertEqual(model.selectedRunID, "run-a")
        XCTAssertEqual(store.state.runProjection, projection)
    }

    // MARK: - 无 projection 只读 reload

    @MainActor
    func testAgentListAndCapabilitiesWithoutProjectionReloadWithoutSelectingRun() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_list_runs", projection: nil)
        XCTAssertEqual(model.runs.map(\.id).sorted(), ["run-a", "run-b"], "list readback 必须只读 reload")
        XCTAssertNil(model.selectedRunID, "无 projection 的 list 不得选择 run")
        XCTAssertNil(store.state.runProjection)

        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_capabilities", projection: nil)
        XCTAssertEqual(store.state.engineHealth, .ready)
        XCTAssertNil(model.selectedRunID)
    }

    /// commit 工具成功回调无审片投影：收据缺失是异常（fail closed）——清除
    /// candidate readback、给有界 message、不触 Bridge、不 reload、不改
    /// selected run/store gate/engine health，也不清空已有 canonical run。
    @MainActor
    func testCommitReferenceFrameReviewWithoutProjectionDoesNotTouchBridgeOrRunState() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let summary = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summary))
        XCTAssertTrue(commandsLog(tempDir).isEmpty, "直接投影不得触 Bridge")

        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_commit_reference_frame_review", projection: nil)

        XCTAssertTrue(commandsLog(tempDir).isEmpty, "commit 成功回调不得触发任何 Bridge 调用：\(commandsLog(tempDir))")
        XCTAssertNil(model.referenceReviewReadback, "缺审片投影必须 fail closed，不发布 readback")
        XCTAssertEqual(model.selectedRunID, "run-a", "commit 不得清空已有 canonical run")
        XCTAssertEqual(model.selectedRun, summary, "commit 不得改写 selected run")
        XCTAssertEqual(store.state.runProjection, MontageRunProjection(runID: "run-a", nextAction: "await_approval:intake", approvalGate: "intake"), "store gate 投影必须保持")
        XCTAssertEqual(store.state.engineHealth, .unknown, "commit 不得触碰 Engine health")
        XCTAssertNotNil(model.message, "缺审片投影必须 fail closed 并给有界 message")
        XCTAssertFalse(model.isBusy, "fail closed 不得进入 Bridge busy")
        XCTAssertTrue(model.runs.isEmpty, "fail closed 不得 reload 列表")

        // 未选中任何 run 时同样 fail closed：不触 Bridge、不制造 run/gate。
        model.selectedRunID = nil
        model.selectedRun = nil
        store.clearRun()
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_commit_reference_frame_review", projection: nil)
        XCTAssertTrue(commandsLog(tempDir).isEmpty)
        XCTAssertNil(model.referenceReviewReadback)
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(model.selectedRun)
        XCTAssertNil(store.state.runProjection)
        XCTAssertEqual(store.state.engineHealth, .unknown)
        XCTAssertNotNil(model.message)
    }

    // MARK: - 工具成功不制造完成状态

    @MainActor
    func testToolSuccessDoesNotFabricateTimelineOrDeliveryComplete() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        try writeOverride(tempDir, runID: "run-a", nextAction: "await_delivery_readback")

        let projection = MontageRunProjection(runID: "run-a", nextAction: "await_delivery_readback", approvalGate: nil)
        await model.handleAgentToolFinished(toolName: "mcp__montage-engine__montage_import_delivery", projection: projection)

        XCTAssertEqual(model.selectedRun?.nextAction, "await_delivery_readback", "工具成功只投影 canonical 状态，不得制造 complete/delivered")
        XCTAssertEqual(store.state.runProjection, projection)
        XCTAssertEqual(model.selectedRun?.approvalGate, nil)
    }

    // MARK: - Reference frame review canonical readback（C3C-Swift）

    @MainActor
    func testReferenceCreationForwardsCurrentCanonicalMechanicalAndReviewPaths() async throws {
        for mode in ["remake", "hybrid"] {
            let (model, store, tempDir) = try makeFixture(script: Self.fakeBridgeScript)
            defer { try? FileManager.default.removeItem(at: tempDir) }
            let mechanical = tempDir.appendingPathComponent("runs/reference/mechanical.json").path
            let review = tempDir.appendingPathComponent("runs/reference/review.json").path
            let source = tempDir.appendingPathComponent("semantic-index.sqlite").path
            model.referenceAnalysis = makeReferenceAnalysis(mechanicalPath: mechanical)
            await model.createReference(mode: mode, profile: "story_montage", duration: 30,
                idea: mode == "hybrid" ? "保留海岸方向" : nil,
                sourceKind: "database", sourcePath: source, frameReviewPath: review)

            let commands = commandsLog(tempDir)
            XCTAssertEqual(commands.count, 2)
            let prefix = "create_reference_run:"
            let sent = try XCTUnwrap(commands.first)
            XCTAssertTrue(sent.hasPrefix(prefix))
            let params = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(sent.dropFirst(prefix.count).utf8)) as? [String: Any])
            XCTAssertEqual(params["mechanical_analysis_path"] as? String, mechanical)
            XCTAssertEqual(params["frame_review_path"] as? String, review)
            XCTAssertEqual(params["database_path"] as? String, source)
            XCTAssertNil(params["inventory_path"])
            XCTAssertEqual(params["mode"] as? String, mode)
            XCTAssertEqual(params["target_duration_seconds"] as? Double, 30)
            XCTAssertEqual(params["workspace_root"] as? String, tempDir.path)
            XCTAssertEqual(params["run_root"] as? String, tempDir.appendingPathComponent("runs").path)
            XCTAssertEqual(params["idea"] as? String, mode == "hybrid" ? "保留海岸方向" : nil)
            XCTAssertEqual(commands.last, "list_runs")
            XCTAssertEqual(model.selectedRunID, params["run_id"] as? String)
            XCTAssertEqual(store.state.runProjection?.runID, model.selectedRunID)
            XCTAssertEqual(model.selectedRun?.nextAction, "await_approval:intake")
            XCTAssertTrue(model.selectedRun?.approvalHistory.isEmpty == true)
            XCTAssertNil(model.referenceAnalysis)
            XCTAssertFalse(model.isBusy)
            XCTAssertNil(model.message)
        }
    }

    // MARK: fixtures（与 scripts/macos_app_bridge.py inspect_reference_frame_review 对齐）

    private static let reviewSHA1 = String(repeating: "a", count: 64)
    private static let reviewSHA2 = String(repeating: "b", count: 64)
    private static let reviewSHA3 = String(repeating: "c", count: 64)
    private static let reviewSHA4 = String(repeating: "d", count: 64)
    private static let reviewSHA5 = String(repeating: "e", count: 64)
    private static let reviewMechanicalPath = "/w/runs/.reference-analysis/analysis-1/reference_mechanical_analysis.json"
    private static let reviewFrameReviewPath = "/w/runs/.reference-analysis/analysis-1/reference_frame_review.json"
    private static let reviewSidecarPath = "/w/runs/.reference-analysis/analysis-1/reference_quality_sidecar.json"

    private func reviewJSONString(_ value: String) -> String {
        value
            .replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
    }

    /// 与 Python canonical readback 完全同构的 JSON：每 shot 帧索引独立从 1 开始。
    private static let defaultReviewShotsJSON = """
    [
      {"id":"shot-1","in_seconds":0.0,"out_seconds":5.0,"frame_indices":[1,2],
       "frame_reads":[{"index":1,"read":true,"observation":"前景人物进入画面"},{"index":2,"read":true,"observation":"人物居中"}],
       "subject":"人物","action":"进入画面","timing":"开场","composition":"居中","movement":"固定机位","lighting":"自然光","quality_control":"清晰","editorial_use":"开场镜头"},
      {"id":"shot-2","in_seconds":5.0,"out_seconds":12.0,"frame_indices":[1,2,3],
       "frame_reads":[{"index":1,"read":true,"observation":"车辆驶入"},{"index":2,"read":true,"observation":"全景跟拍"},{"index":3,"read":true,"observation":"黄昏光线"}],
       "subject":"街道","action":"车辆行驶","timing":"中段","composition":"全景","movement":"横移","lighting":"黄昏","quality_control":"轻微抖动","editorial_use":"转场"}
    ]
    """

    /// 单 shot 五帧（用于 shot_count 篡改后仍自洽的 canonical）。
    private static let singleShotFiveFramesJSON = """
    [
      {"id":"shot-1","in_seconds":0.0,"out_seconds":12.0,"frame_indices":[1,2,3,4,5],
       "frame_reads":[{"index":1,"read":true,"observation":"观察一"},{"index":2,"read":true,"observation":"观察二"},{"index":3,"read":true,"observation":"观察三"},{"index":4,"read":true,"observation":"观察四"},{"index":5,"read":true,"observation":"观察五"}],
       "subject":"人物","action":"进入画面","timing":"开场","composition":"居中","movement":"固定机位","lighting":"自然光","quality_control":"清晰","editorial_use":"开场镜头"}
    ]
    """

    /// 两 shot 共六帧（用于 frame_count 篡改后仍自洽的 canonical）。
    private static let sixFramesTwoShotsJSON = """
    [
      {"id":"shot-1","in_seconds":0.0,"out_seconds":5.0,"frame_indices":[1,2],
       "frame_reads":[{"index":1,"read":true,"observation":"观察一"},{"index":2,"read":true,"observation":"观察二"}],
       "subject":"人物","action":"进入画面","timing":"开场","composition":"居中","movement":"固定机位","lighting":"自然光","quality_control":"清晰","editorial_use":"开场镜头"},
      {"id":"shot-2","in_seconds":5.0,"out_seconds":12.0,"frame_indices":[1,2,3,4],
       "frame_reads":[{"index":1,"read":true,"observation":"观察三"},{"index":2,"read":true,"observation":"观察四"},{"index":3,"read":true,"observation":"观察五"},{"index":4,"read":true,"observation":"观察六"}],
       "subject":"街道","action":"车辆行驶","timing":"中段","composition":"全景","movement":"横移","lighting":"黄昏","quality_control":"轻微抖动","editorial_use":"转场"}
    ]
    """

    /// frame_reads 顺序与 frame_indices 不一致（index 2 先于 1）。
    private static let reversedReadsShotsJSON = """
    [
      {"id":"shot-1","in_seconds":0.0,"out_seconds":5.0,"frame_indices":[1,2],
       "frame_reads":[{"index":2,"read":true,"observation":"人物居中"},{"index":1,"read":true,"observation":"前景人物进入画面"}],
       "subject":"人物","action":"进入画面","timing":"开场","composition":"居中","movement":"固定机位","lighting":"自然光","quality_control":"清晰","editorial_use":"开场镜头"},
      {"id":"shot-2","in_seconds":5.0,"out_seconds":12.0,"frame_indices":[1,2,3],
       "frame_reads":[{"index":1,"read":true,"observation":"车辆驶入"},{"index":2,"read":true,"observation":"全景跟拍"},{"index":3,"read":true,"observation":"黄昏光线"}],
       "subject":"街道","action":"车辆行驶","timing":"中段","composition":"全景","movement":"横移","lighting":"黄昏","quality_control":"轻微抖动","editorial_use":"转场"}
    ]
    """

    /// frame_indices 含 0（Python enumerate(frames, 1) 不允许）。
    private static let zeroIndexShotsJSON = """
    [
      {"id":"shot-1","in_seconds":0.0,"out_seconds":5.0,"frame_indices":[0,1],
       "frame_reads":[{"index":0,"read":true,"observation":"前景人物进入画面"},{"index":1,"read":true,"observation":"人物居中"}],
       "subject":"人物","action":"进入画面","timing":"开场","composition":"居中","movement":"固定机位","lighting":"自然光","quality_control":"清晰","editorial_use":"开场镜头"},
      {"id":"shot-2","in_seconds":5.0,"out_seconds":12.0,"frame_indices":[1,2,3],
       "frame_reads":[{"index":1,"read":true,"observation":"车辆驶入"},{"index":2,"read":true,"observation":"全景跟拍"},{"index":3,"read":true,"observation":"黄昏光线"}],
       "subject":"街道","action":"车辆行驶","timing":"中段","composition":"全景","movement":"横移","lighting":"黄昏","quality_control":"轻微抖动","editorial_use":"转场"}
    ]
    """

    private func reviewReadbackJSON(
        referenceSourcePath: String,
        gateScope: String = ReferenceReviewReadback.expectedGateScope,
        schemaVersion: Int = 1,
        mechanicalAnalysisPath: String? = nil,
        mechanicalAnalysisSHA256: String? = nil,
        referenceFrameReviewPath: String? = nil,
        referenceFrameReviewSHA256: String? = nil,
        qualitySidecarPath: String? = nil,
        qualitySidecarSHA256: String? = nil,
        referenceFileSHA256: String? = nil,
        status: String = "verified",
        understandingStatus: String = "visual_reviewed_strict",
        nextAction: String = "reference_run_ready",
        audioStatus: String = "audio_not_reviewed",
        reviewer: String = "agent_visual_review",
        shotCount: Int = 2,
        frameCount: Int = 5,
        shotsJSON: String? = nil,
        removeKeys: Set<String> = []
    ) -> String {
        let mechPath = mechanicalAnalysisPath ?? Self.reviewMechanicalPath
        let mechSHA = mechanicalAnalysisSHA256 ?? Self.reviewSHA2
        let reviewPath = referenceFrameReviewPath ?? Self.reviewFrameReviewPath
        let reviewSHA = referenceFrameReviewSHA256 ?? Self.reviewSHA3
        let sidecarPath = qualitySidecarPath ?? Self.reviewSidecarPath
        let sidecarSHA = qualitySidecarSHA256 ?? Self.reviewSHA4
        let sourceSHA = referenceFileSHA256 ?? Self.reviewSHA1
        var fields: [(key: String, value: String)] = [
            ("schema_version", "\(schemaVersion)"),
            ("gate_scope", "\"\(reviewJSONString(gateScope))\""),
            ("reference_source_path", "\"\(reviewJSONString(referenceSourcePath))\""),
            ("status", "\"\(reviewJSONString(status))\""),
            ("understanding_status", "\"\(reviewJSONString(understandingStatus))\""),
            ("next_action", "\"\(reviewJSONString(nextAction))\""),
            ("audio_status", "\"\(reviewJSONString(audioStatus))\""),
            ("reviewer", "\"\(reviewJSONString(reviewer))\""),
            ("mechanical_analysis_path", "\"\(reviewJSONString(mechPath))\""),
            ("mechanical_analysis_sha256", "\"\(reviewJSONString(mechSHA))\""),
            ("reference_frame_review_path", "\"\(reviewJSONString(reviewPath))\""),
            ("reference_frame_review_sha256", "\"\(reviewJSONString(reviewSHA))\""),
            ("quality_sidecar_path", "\"\(reviewJSONString(sidecarPath))\""),
            ("quality_sidecar_sha256", "\"\(reviewJSONString(sidecarSHA))\""),
            ("reference_file_sha256", "\"\(reviewJSONString(sourceSHA))\""),
            ("shot_count", "\(shotCount)"),
            ("frame_count", "\(frameCount)"),
            ("shots", shotsJSON ?? Self.defaultReviewShotsJSON),
        ]
        if !removeKeys.isEmpty { fields.removeAll { removeKeys.contains($0.key) } }
        return "{" + fields.map { "\"\($0.key)\":\($0.value)" }.joined(separator: ",") + "}"
    }

    private func makeReviewProjection(
        mechanicalAnalysisPath: String? = nil,
        mechanicalAnalysisSHA256: String? = nil,
        referenceFrameReviewPath: String? = nil,
        referenceFrameReviewSHA256: String? = nil,
        qualitySidecarPath: String? = nil,
        qualitySidecarSHA256: String? = nil,
        referenceFileSHA256: String? = nil,
        shotCount: Int = 2,
        frameCount: Int = 5
    ) -> ReferenceReviewProjection {
        ReferenceReviewProjection(
            mechanicalAnalysisPath: mechanicalAnalysisPath ?? Self.reviewMechanicalPath,
            mechanicalAnalysisSHA256: mechanicalAnalysisSHA256 ?? Self.reviewSHA2,
            referenceFrameReviewPath: referenceFrameReviewPath ?? Self.reviewFrameReviewPath,
            referenceFrameReviewSHA256: referenceFrameReviewSHA256 ?? Self.reviewSHA3,
            qualitySidecarPath: qualitySidecarPath ?? Self.reviewSidecarPath,
            qualitySidecarSHA256: qualitySidecarSHA256 ?? Self.reviewSHA4,
            referenceFileSHA256: referenceFileSHA256 ?? Self.reviewSHA1,
            status: "verified",
            understandingStatus: "visual_reviewed_strict",
            nextAction: "reference_run_ready",
            audioStatus: "audio_not_reviewed",
            reviewer: "agent_visual_review",
            shotCount: shotCount,
            frameCount: frameCount
        )
    }

    /// 把 store 配置成 remake 模式 + 合法绝对参考视频路径。
    @MainActor
    private func configureReferenceStore(_ store: MontageOrchestrationStore, workspace: URL) {
        store.updateWorkspaceRoot(workspace.path)
        store.updateMode(.remake)
        store.updateProfile(.storyMontage)
        store.updateTargetDuration(30)
        store.updateMaterialSource(.inventory(path: workspace.appendingPathComponent("media").path))
        store.updateReferenceVideo(workspace.appendingPathComponent("reference.mp4").path)
    }

    @MainActor
    private func writeReviewOverride(_ tempDir: URL, json: String) throws {
        try json.write(to: tempDir.appendingPathComponent("log/review_override.json"), atomically: true, encoding: .utf8)
    }

    private func makeReferenceAnalysis(
        mechanicalPath: String? = nil,
        mechanicalSHA256: String? = nil,
        sourceSHA256: String? = nil,
        shotCount: Int = 2,
        frameCount: Int = 5,
        mechanicalOnly: Bool = true
    ) -> ReferenceAnalysisResult {
        let resolvedMechPath = mechanicalPath ?? Self.reviewMechanicalPath
        let resolvedMechSHA = mechanicalSHA256 ?? Self.reviewSHA2
        let resolvedSourceSHA = sourceSHA256 ?? Self.reviewSHA1
        var shots: [ReferenceAnalysisShot] = []
        var frameIndex = 1
        for shot in 1...shotCount {
            let framesInShot = shot == shotCount ? frameCount - (shotCount - 1) : 1
            var frames: [ReferenceAnalysisFrame] = []
            for _ in 0..<framesInShot {
                frames.append(ReferenceAnalysisFrame(
                    index: frameIndex,
                    timeSeconds: Double(frameIndex),
                    absolutePath: "/w/frames/\(frameIndex).png",
                    sha256: Self.reviewSHA5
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
            analysisContainerPath: "/w/runs/.reference-analysis/analysis-1",
            mechanicalAnalysisPath: resolvedMechPath,
            analyzerReceiptPath: "/w/runs/.reference-analysis/analysis-1/reference_video_analyzer_receipt.json",
            referenceFileSHA256: resolvedSourceSHA,
            mechanicalAnalysisSHA256: resolvedMechSHA,
            shots: shots,
            audioStatus: "audio_not_reviewed",
            understandingStatus: mechanicalOnly ? "mechanical_only" : "agent_reviewed",
            nextAction: "agent_frame_review_required"
        )
    }

    /// 只读 canonical fake bridge：支持 list_runs/capabilities（供 busy FIFO
    /// 测试阻塞）与 inspect_reference_frame_review（读取 log/review_override.json，
    /// 可阻塞、可注入失败，并记录收到的 params keys）。
    private static let referenceReviewBridgeScript = """
    import json, os, sys, time

    BASE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    LOG_DIR = os.path.join(BASE, "log")
    COMMANDS = os.path.join(LOG_DIR, "commands.log")
    REVIEW_OVERRIDE = os.path.join(LOG_DIR, "review_override.json")
    REVIEW_WAIT = os.path.join(LOG_DIR, "review_wait")
    REVIEW_BLOCKED = os.path.join(LOG_DIR, "review_blocked")
    FAIL_REVIEW = os.path.join(LOG_DIR, "fail_review")
    LIST_WAIT = os.path.join(LOG_DIR, "list_wait")
    LIST_BLOCKED = os.path.join(LOG_DIR, "list_blocked")
    GO = os.path.join(LOG_DIR, "go")

    def respond(payload):
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.stdout.flush()

    def trace(cmd):
        try:
            with open(COMMANDS, "a") as f:
                f.write(cmd + "\\n")
        except Exception:
            pass

    def wait_loop(flag, blocked_path):
        if os.path.exists(flag):
            try:
                with open(blocked_path, "a") as f:
                    f.write("blocked\\n")
            except Exception:
                pass
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if os.path.exists(GO):
                    break
                time.sleep(0.02)

    def main():
        line = sys.stdin.readline()
        if not line:
            return
        req = json.loads(line)
        cmd = req.get("command", "")
        params = req.get("params", {})
        if cmd == "capabilities":
            trace("capabilities")
            respond({"ok": True, "result": {"bridge_version": "test-fake", "workspace_root": BASE,
                "default_run_root": os.path.join(BASE, "runs"), "commands": ["capabilities", "list_runs", "inspect_reference_frame_review"],
                "modes": ["create", "remake", "hybrid"], "profiles": ["story_montage"], "live_resolve": False, "cloud": False}, "error": None})
        elif cmd == "list_runs":
            trace("list_runs")
            wait_loop(LIST_WAIT, LIST_BLOCKED)
            respond({"ok": True, "result": {"run_root": os.path.join(BASE, "runs"), "runs": []}, "error": None})
        elif cmd == "inspect_reference_frame_review":
            mech = params.get("mechanical_analysis_path", "")
            trace("inspect_reference_frame_review:" + mech)
            trace("review_params:" + ",".join(sorted(params.keys())))
            wait_loop(REVIEW_WAIT, REVIEW_BLOCKED)
            if os.path.exists(FAIL_REVIEW):
                respond({"ok": False, "result": None, "error": {"code": "review_failed", "message": "注入 readback 失败"}})
                return
            try:
                with open(REVIEW_OVERRIDE) as f:
                    payload = json.load(f)
                respond({"ok": True, "result": payload, "error": None})
            except Exception:
                respond({"ok": False, "result": None, "error": {"code": "not_found", "message": "no review override"}})
        else:
            trace("unknown:" + cmd)
            respond({"ok": False, "result": None, "error": {"code": "unknown_command", "message": cmd}})

    main()
    """

    // MARK: - canonical 全匹配才发布

    /// commit 成功回调传 artifact 投影：canonical 全匹配（含 gate_scope/source/
    /// shots）才发布 referenceReviewReadback；run/gate/engine/runs 一律不变；
    /// Bridge 只收到 internal inspect_reference_frame_review 且参数仅
    /// mechanical_analysis_path/reference_frame_review_path + roots。
    @MainActor
    func testCommitReviewReadbackPublishesOnlyWhenCanonicalMatchesAndLeavesRunGateEngineUntouched() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)

        let summary = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summary))
        let runProjectionBefore = store.state.runProjection
        XCTAssertEqual(store.state.engineHealth, .unknown)

        let projection = makeReviewProjection()
        try writeReviewOverride(tempDir, json: reviewReadbackJSON(referenceSourcePath: store.state.referenceVideoPath))

        await model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
            projection: nil,
            referenceReviewProjection: projection
        )

        XCTAssertEqual(model.message, "参考视频审片 readback 校验通过（2 shots / 5 frames）", "全部匹配必须给有界成功消息")
        let readback = try XCTUnwrap(model.referenceReviewReadback, "canonical 全匹配必须发布 readback")
        let overrideData = try Data(contentsOf: tempDir.appendingPathComponent("log/review_override.json"))
        XCTAssertEqual(readback, try JSONDecoder().decode(ReferenceReviewReadback.self, from: overrideData))
        XCTAssertEqual(readback.gateScope, ReferenceReviewReadback.expectedGateScope, "gate_scope 必须固定为结构/覆盖/SHA 门")
        XCTAssertEqual(readback.referenceSourcePath, store.state.referenceVideoPath)
        XCTAssertTrue(readback.passesValidation)

        XCTAssertEqual(model.selectedRunID, "run-a", "审片 readback 不得改 selected run")
        XCTAssertEqual(model.selectedRun, summary)
        XCTAssertEqual(store.state.runProjection, runProjectionBefore, "审片 readback 不得改 store gate")
        XCTAssertEqual(store.state.engineHealth, .unknown, "审片 readback 不得触碰 Engine health")
        XCTAssertTrue(model.runs.isEmpty, "审片 readback 不得 reload 列表")

        let log = commandsLog(tempDir)
        XCTAssertEqual(log.filter { $0.hasPrefix("inspect_reference_frame_review:") }, ["inspect_reference_frame_review:\(Self.reviewMechanicalPath)"], "internal readback 必须恰好一次")
        let paramsKeys = log.first { $0.hasPrefix("review_params:") }.map { String($0.dropFirst("review_params:".count)) } ?? ""
        XCTAssertEqual(paramsKeys.split(separator: ",").map(String.init).sorted(), ["mechanical_analysis_path", "reference_frame_review_path", "run_root", "workspace_root"], "只允许 untrusted 投影两个路径 + commonParams roots")
        XCTAssertFalse(log.contains { $0.hasPrefix("approve") || $0.hasPrefix("revoke") || $0.hasPrefix("checkpoint") }, "审片 readback 只允许只读命令")
    }

    @MainActor
    func testPublishedReferenceReviewIsClearedWhenRunRootChanges() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)
        try writeReviewOverride(tempDir, json: reviewReadbackJSON(referenceSourcePath: store.state.referenceVideoPath))

        await model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
            projection: nil,
            referenceReviewProjection: makeReviewProjection()
        )
        XCTAssertNotNil(model.referenceReviewReadback, "前置条件：先发布一份 canonical readback")

        model.updateConfiguration(
            workspaceRoot: model.configuration.workspaceRoot,
            pythonExecutable: model.configuration.pythonExecutable,
            runRoot: tempDir.appendingPathComponent("replacement-runs").path
        )
        XCTAssertNil(model.referenceReviewReadback, "run-root 改变后旧 artifact 绑定必须立即作废")
    }

    /// 其他精确 Engine 工具夹带 fake artifact 投影：不触 artifact readback。
    @MainActor
    func testOtherEngineToolCarryingReviewProjectionDoesNotTouchArtifactReadback() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)

        let fakeReview = makeReviewProjection(mechanicalAnalysisPath: "/fake/mechanical.json", mechanicalAnalysisSHA256: Self.reviewSHA5)
        await model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_capabilities",
            projection: nil,
            referenceReviewProjection: fakeReview
        )

        XCTAssertNil(model.referenceReviewReadback, "非 commit 工具即使携带审片投影也不得发布 readback")
        XCTAssertFalse(commandsLog(tempDir).contains { $0.hasPrefix("inspect_reference_frame_review:") }, "非 commit 工具不得触 artifact readback")
    }

    // MARK: - 14 字段逐项篡改拒绝

    /// canonical readback 与 untrusted 投影 14 字段逐项精确比对：任一项
    /// 篡改（保持 canonical 其余自洽）都拒绝发布。
    @MainActor
    func testCommitReviewReadbackRejectsEachOf14ProjectionFieldTampers() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)

        let summary = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summary))
        let sourcePath = store.state.referenceVideoPath
        let projection = makeReviewProjection()
        let cases: [(label: String, json: String)] = [
            ("mechanical_analysis_path", reviewReadbackJSON(referenceSourcePath: sourcePath, mechanicalAnalysisPath: "/w/runs/.reference-analysis/analysis-2/reference_mechanical_analysis.json")),
            ("mechanical_analysis_sha256", reviewReadbackJSON(referenceSourcePath: sourcePath, mechanicalAnalysisSHA256: Self.reviewSHA5)),
            ("reference_frame_review_path", reviewReadbackJSON(referenceSourcePath: sourcePath, referenceFrameReviewPath: "/w/runs/.reference-analysis/analysis-2/reference_frame_review.json")),
            ("reference_frame_review_sha256", reviewReadbackJSON(referenceSourcePath: sourcePath, referenceFrameReviewSHA256: Self.reviewSHA5)),
            ("quality_sidecar_path", reviewReadbackJSON(referenceSourcePath: sourcePath, qualitySidecarPath: "/w/runs/.reference-analysis/analysis-2/reference_quality_sidecar.json")),
            ("quality_sidecar_sha256", reviewReadbackJSON(referenceSourcePath: sourcePath, qualitySidecarSHA256: Self.reviewSHA5)),
            ("reference_file_sha256", reviewReadbackJSON(referenceSourcePath: sourcePath, referenceFileSHA256: Self.reviewSHA5)),
            ("status", reviewReadbackJSON(referenceSourcePath: sourcePath, status: "tampered")),
            ("understanding_status", reviewReadbackJSON(referenceSourcePath: sourcePath, understandingStatus: "tampered")),
            ("next_action", reviewReadbackJSON(referenceSourcePath: sourcePath, nextAction: "tampered")),
            ("audio_status", reviewReadbackJSON(referenceSourcePath: sourcePath, audioStatus: "tampered")),
            ("reviewer", reviewReadbackJSON(referenceSourcePath: sourcePath, reviewer: "tampered")),
            ("shot_count", reviewReadbackJSON(referenceSourcePath: sourcePath, shotCount: 1, shotsJSON: Self.singleShotFiveFramesJSON)),
            ("frame_count", reviewReadbackJSON(referenceSourcePath: sourcePath, frameCount: 6, shotsJSON: Self.sixFramesTwoShotsJSON)),
        ]
        for (label, json) in cases {
            try writeReviewOverride(tempDir, json: json)
            await model.handleAgentToolFinished(
                toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
                projection: nil,
                referenceReviewProjection: projection
            )
            XCTAssertNil(model.referenceReviewReadback, "\(label) 篡改必须拒绝发布")
            XCTAssertNotNil(model.message, "\(label) 篡改必须给有界 message")
            XCTAssertEqual(model.selectedRunID, "run-a", "\(label) 篡改不得清空已有 canonical run")
            XCTAssertEqual(store.state.runProjection?.runID, "run-a")
        }
    }

    // MARK: - source / referenceAnalysis 绑定拒绝

    /// canonical reference_source_path 与当前 Store.referenceVideoPath 不一致拒绝。
    @MainActor
    func testCommitReviewReadbackRejectsSourcePathMismatchWithStore() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)

        let summary = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summary))
        try writeReviewOverride(tempDir, json: reviewReadbackJSON(referenceSourcePath: tempDir.appendingPathComponent("other.mp4").path))

        await model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
            projection: nil,
            referenceReviewProjection: makeReviewProjection()
        )

        XCTAssertNil(model.referenceReviewReadback, "source 与 Store 当前参考视频不一致必须拒绝")
        XCTAssertNotNil(model.message)
        XCTAssertEqual(model.selectedRunID, "run-a", "artifact 失败与 run 状态独立")
    }

    /// referenceAnalysis 存在时，机械路径/SHA、source SHA、shot/frame count、
    /// isMechanicalOnly 任一绑定不符都拒绝。
    @MainActor
    func testCommitReviewReadbackRejectsReferenceAnalysisBindingMismatch() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)
        try writeReviewOverride(tempDir, json: reviewReadbackJSON(referenceSourcePath: store.state.referenceVideoPath))
        let projection = makeReviewProjection()

        let cases: [(label: String, analysis: ReferenceAnalysisResult)] = [
            ("mechanical path", makeReferenceAnalysis(mechanicalPath: "/other/mechanical.json")),
            ("mechanical SHA", makeReferenceAnalysis(mechanicalSHA256: Self.reviewSHA5)),
            ("source SHA", makeReferenceAnalysis(sourceSHA256: Self.reviewSHA5)),
            ("shot count", makeReferenceAnalysis(shotCount: 1)),
            ("frame count", makeReferenceAnalysis(frameCount: 6)),
            ("非 mechanical-only", makeReferenceAnalysis(mechanicalOnly: false)),
        ]
        for (label, analysis) in cases {
            model.referenceAnalysis = analysis
            await model.handleAgentToolFinished(
                toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
                projection: nil,
                referenceReviewProjection: projection
            )
            XCTAssertNil(model.referenceReviewReadback, "\(label) 绑定不符必须拒绝")
            XCTAssertNotNil(model.message, "\(label) 绑定不符必须有有界 message")
        }

        // 全部匹配的 referenceAnalysis 不得阻止发布（对照）。
        model.referenceAnalysis = makeReferenceAnalysis()
        await model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
            projection: nil,
            referenceReviewProjection: projection
        )
        XCTAssertNotNil(model.referenceReviewReadback, "referenceAnalysis 全匹配时允许发布")
    }

    // MARK: - invalid canonical / Bridge 失败 / mode / 缺投影 / 同 run 投影

    /// gate_scope 缺失/错误、schema 错、shots 与 counts 不一致、frame_reads
    /// 顺序不一致、frame_indices 含 0 的 canonical 一律拒绝。
    @MainActor
    func testCommitReviewReadbackRejectsInvalidCanonicalDecodeOrValidation() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)
        let sourcePath = store.state.referenceVideoPath
        let projection = makeReviewProjection()

        let cases: [(label: String, json: String)] = [
            ("缺 gate_scope（decode 失败）", reviewReadbackJSON(referenceSourcePath: sourcePath, removeKeys: ["gate_scope"])),
            ("错误 gate_scope", reviewReadbackJSON(referenceSourcePath: sourcePath, gateScope: "human_review_complete")),
            ("错误 schema_version", reviewReadbackJSON(referenceSourcePath: sourcePath, schemaVersion: 2)),
            ("shots 与 shot_count 不一致", reviewReadbackJSON(referenceSourcePath: sourcePath, shotCount: 3)),
            ("frame_reads 顺序与 frame_indices 不一致", reviewReadbackJSON(referenceSourcePath: sourcePath, shotsJSON: Self.reversedReadsShotsJSON)),
            ("frame_indices 含 0", reviewReadbackJSON(referenceSourcePath: sourcePath, shotsJSON: Self.zeroIndexShotsJSON)),
        ]
        for (label, json) in cases {
            try writeReviewOverride(tempDir, json: json)
            await model.handleAgentToolFinished(
                toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
                projection: nil,
                referenceReviewProjection: projection
            )
            XCTAssertNil(model.referenceReviewReadback, "\(label) 必须拒绝")
            XCTAssertNotNil(model.message, "\(label) 必须有有界 message")
        }
    }

    /// Bridge internal readback 失败：fail closed，不发布、不触碰 run。
    @MainActor
    func testCommitReviewReadbackBridgeFailureFailsClosed() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)

        let summary = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summary))
        try Data().write(to: tempDir.appendingPathComponent("log/fail_review"))

        await model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
            projection: nil,
            referenceReviewProjection: makeReviewProjection()
        )

        XCTAssertNil(model.referenceReviewReadback, "Bridge 失败必须 fail closed")
        XCTAssertNotNil(model.message)
        XCTAssertEqual(commandsLog(tempDir).filter { $0.hasPrefix("inspect_reference_frame_review:") }.count, 1, "必须确实经过 canonical readback")
        XCTAssertEqual(model.selectedRunID, "run-a", "Bridge 失败不得清空已有 canonical run")
        XCTAssertEqual(store.state.runProjection?.runID, "run-a")
    }

    /// 当前模式不是 remake/hybrid：请求前即 fail closed，不触 Bridge。
    @MainActor
    func testCommitReviewReadbackModeMismatchFailsClosedWithoutBridge() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        // store 保持默认 create 模式。
        let summary = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summary))

        await model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
            projection: nil,
            referenceReviewProjection: makeReviewProjection()
        )

        XCTAssertNil(model.referenceReviewReadback)
        XCTAssertNotNil(model.message)
        XCTAssertTrue(commandsLog(tempDir).isEmpty, "mode 不符不得触 Bridge")
        XCTAssertEqual(model.selectedRunID, "run-a", "artifact 失败与 run 状态独立")
        XCTAssertEqual(store.state.runProjection?.runID, "run-a")
    }

    /// commit 同时携带 run 投影：artifact/run 身份冲突，fail closed，不触
    /// Bridge，也不清空已有 canonical run/gate。
    @MainActor
    func testCommitReviewReadbackWithSimultaneousRunProjectionFailsClosed() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)

        let summary = makeSummary(runID: "run-a", nextAction: "await_approval:intake")
        XCTAssertTrue(model.updateSelectedRun(summary))
        let runProjection = MontageRunProjection(runID: "run-a", nextAction: "await_approval:intake", approvalGate: "intake")
        try writeReviewOverride(tempDir, json: reviewReadbackJSON(referenceSourcePath: store.state.referenceVideoPath))

        await model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
            projection: runProjection,
            referenceReviewProjection: makeReviewProjection()
        )

        XCTAssertNil(model.referenceReviewReadback, "同时 run 投影必须 fail closed")
        XCTAssertNotNil(model.message)
        XCTAssertTrue(commandsLog(tempDir).isEmpty, "同时 run 投影不得触 Bridge")
        XCTAssertEqual(model.selectedRunID, "run-a", "artifact 失败不得清空已有 canonical run")
        XCTAssertEqual(store.state.runProjection, runProjection)
    }

    // MARK: - 迟到切换 / busy FIFO

    /// readback 在途时切换模式/素材：响应到达后 token 重校验失败，结果丢弃。
    @MainActor
    func testCommitReviewReadbackLateContextSwitchFailsClosed() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)
        try writeReviewOverride(tempDir, json: reviewReadbackJSON(referenceSourcePath: store.state.referenceVideoPath))
        let logDir = tempDir.appendingPathComponent("log")
        try Data().write(to: logDir.appendingPathComponent("review_wait"))

        let task = Task {
            await model.handleAgentToolFinished(
                toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
                projection: nil,
                referenceReviewProjection: makeReviewProjection()
            )
        }
        let blocked = await waitForFile(logDir.appendingPathComponent("review_blocked"))
        XCTAssertTrue(blocked, "审片 readback 必须已阻塞")
        // 在途时切换模式（Store 归一化同时清空参考视频路径）。
        store.updateMode(.create)
        try Data().write(to: logDir.appendingPathComponent("go"))
        await task.value

        XCTAssertNil(model.referenceReviewReadback, "迟到 readback 不得发布")
        XCTAssertNotNil(model.message, "迟到丢弃必须有有界提示")
        XCTAssertEqual(commandsLog(tempDir).filter { $0.hasPrefix("inspect_reference_frame_review:") }.count, 1)
    }

    /// isBusy 期间到达的 commit 回调不得 silent-drop：按 FIFO 排队，当前桥接
    /// 操作结束后恰好执行一次 internal readback 并发布。
    @MainActor
    func testCommitReviewReadbackQueuedWhileBusyExecutesExactlyOnceAfterDrain() async throws {
        let (model, store, tempDir) = try makeFixture(script: Self.referenceReviewBridgeScript)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        configureReferenceStore(store, workspace: tempDir)
        try writeReviewOverride(tempDir, json: reviewReadbackJSON(referenceSourcePath: store.state.referenceVideoPath))
        let logDir = tempDir.appendingPathComponent("log")
        try Data().write(to: logDir.appendingPathComponent("list_wait"))

        let loadTask = Task { await model.load() }
        let blocked = await waitForFile(logDir.appendingPathComponent("list_blocked"))
        XCTAssertTrue(blocked, "load 的 list_runs 必须已阻塞（readback 在途）")
        XCTAssertTrue(model.isBusy)

        await model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_commit_reference_frame_review",
            projection: nil,
            referenceReviewProjection: makeReviewProjection()
        )
        XCTAssertTrue(commandsLog(tempDir).filter { $0.hasPrefix("inspect_reference_frame_review:") }.isEmpty, "isBusy 期间不得立即启动第二个 Bridge")

        try Data().write(to: logDir.appendingPathComponent("go"))
        await loadTask.value

        XCTAssertEqual(commandsLog(tempDir).filter { $0.hasPrefix("inspect_reference_frame_review:") }, ["inspect_reference_frame_review:\(Self.reviewMechanicalPath)"], "排队 readback 必须恰好执行一次")
        XCTAssertNotNil(model.referenceReviewReadback, "排队 readback 必须最终发布")
        XCTAssertFalse(model.isBusy)
    }

    // MARK: - shots 逐 shot 帧索引合约（模型层）

    /// 帧索引按 Python enumerate(frames, 1) 每 shot 独立从 1 开始：
    /// 两 shot 各一帧（[1],[1]）合法；0 索引、跳号/乱序/重复、reads 顺序不同、
    /// out == in、重复 shot id、总帧数不符全部拒绝。
    func testReferenceReviewShotsPerShotFrameIndexContract() throws {
        let shot = { (indices: [Int], id: String, reads: [Int]?, inSeconds: Double, outSeconds: Double) in
            let readIndices = reads ?? indices
            return ReferenceReviewShot(
                shotID: id,
                inSeconds: inSeconds,
                outSeconds: outSeconds,
                frameIndices: indices,
                frameReads: readIndices.map { ReferenceReviewFrameRead(index: $0, read: true, observation: "观察 \($0)") },
                subject: "s", action: "a", timing: "t", composition: "c", movement: "m", lighting: "l", qualityControl: "q", editorialUse: "e"
            )
        }
        let readback = { (shots: [ReferenceReviewShot], frameCount: Int) in
            ReferenceReviewReadback(
                schemaVersion: 1,
                gateScope: ReferenceReviewReadback.expectedGateScope,
                referenceSourcePath: "/w/reference.mp4",
                status: "verified",
                understandingStatus: "visual_reviewed_strict",
                nextAction: "reference_run_ready",
                audioStatus: "audio_not_reviewed",
                reviewer: "agent_visual_review",
                mechanicalAnalysisPath: Self.reviewMechanicalPath,
                mechanicalAnalysisSHA256: Self.reviewSHA2,
                referenceFrameReviewPath: Self.reviewFrameReviewPath,
                referenceFrameReviewSHA256: Self.reviewSHA3,
                qualitySidecarPath: Self.reviewSidecarPath,
                qualitySidecarSHA256: Self.reviewSHA4,
                referenceFileSHA256: Self.reviewSHA1,
                shotCount: shots.count,
                frameCount: frameCount,
                shots: shots
            )
        }

        // 两个 shot 各自从 1 开始 → 合法。
        XCTAssertTrue(readback([shot([1], "shot-1", nil, 0, 1), shot([1], "shot-2", nil, 1, 2)], 2).passesValidation, "两 shot 各 index=1 必须通过（逐 shot 从 1 开始）")

        // 0 索引拒绝。
        XCTAssertFalse(readback([shot([0], "shot-1", nil, 0, 1)], 1).passesValidation, "index 0 拒绝")
        // 跳号拒绝。
        XCTAssertFalse(readback([shot([1, 3], "shot-1", nil, 0, 2)], 2).passesValidation, "跳号拒绝")
        // 乱序拒绝。
        XCTAssertFalse(readback([shot([2, 1], "shot-1", nil, 0, 2)], 2).passesValidation, "乱序拒绝")
        // 重复索引拒绝。
        XCTAssertFalse(readback([shot([1, 1], "shot-1", nil, 0, 2)], 2).passesValidation, "重复索引拒绝")
        // frame_reads 顺序与 frame_indices 不同拒绝。
        XCTAssertFalse(readback([shot([1, 2], "shot-1", [2, 1], 0, 2)], 2).passesValidation, "reads 顺序不同拒绝")
        // outSeconds == inSeconds 拒绝。
        XCTAssertFalse(readback([shot([1], "shot-1", nil, 1.0, 1.0)], 1).passesValidation, "out == in 拒绝")
        // 重复 shot id 拒绝。
        XCTAssertFalse(readback([shot([1], "shot-1", nil, 0, 1), shot([1], "shot-1", nil, 1, 2)], 2).passesValidation, "重复 shot id 拒绝")
        // 总帧读数与 frameCount 不符拒绝。
        XCTAssertFalse(readback([shot([1], "shot-1", nil, 0, 1)], 2).passesValidation, "总帧数不符拒绝")
    }
    @MainActor
    func testLocalSourceBindingUsesValidatedBridgeResponse() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        let ok = await model.bindLocalProductionSource(mediaRoot: directory.path)
        XCTAssertTrue(ok, model.message ?? "")
        let binding = try XCTUnwrap(model.orchestrationStore.state.materialSource?.localBinding)
        XCTAssertEqual(binding.mediaRoot, MontageWorkspaceDiscovery.canonicalPath(directory.path))
        XCTAssertEqual(binding.databaseSHA256, String(repeating: "a", count: 64))
    }

    @MainActor
    func testLocalSourceBindingDoesNotOverwriteNewerDraft() async throws {
        let (model, _, directory) = try makeFixture(script: Self.fakeBridgeScript)
        defer { try? FileManager.default.removeItem(at: directory) }
        try Data().write(to: directory.appendingPathComponent("log/local_source_wait"))
        let task = Task { await model.bindLocalProductionSource(mediaRoot: directory.path) }
        let blocked = directory.appendingPathComponent("log/local_source_blocked")
        for _ in 0..<200 where !FileManager.default.fileExists(atPath: blocked.path) {
            try await Task.sleep(nanoseconds: 20_000_000)
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: blocked.path))
        model.orchestrationStore.updateMaterialSource(.inventory(path: directory.appendingPathComponent("new.json").path))
        try Data().write(to: directory.appendingPathComponent("log/local_source_go"))
        let ok = await task.value
        XCTAssertFalse(ok)
        XCTAssertEqual(model.orchestrationStore.state.materialSource?.kind, "inventory")
    }

}
