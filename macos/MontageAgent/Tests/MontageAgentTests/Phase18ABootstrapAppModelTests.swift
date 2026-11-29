import Foundation
import AppKit
import SwiftUI
import XCTest
@testable import MontageAgent

/// AppModel 的 bootstrap → duplicate → post-duplicate handoff 串联测试。
/// fake Bridge 只返回本地 JSON，不启动 Claude 或 Resolve。
final class Phase18ABootstrapAppModelTests: XCTestCase {
    private static let manifestSHA = String(repeating: "a", count: 64)
    private static let readyManifestSHA = String(repeating: "f", count: 64)
    private static let requestSHA = String(repeating: "d", count: 64)

    @MainActor
    private func makeFixture() throws -> (AppModel, URL) {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("phase18a-bootstrap-app-\(UUID().uuidString)")
        try FileManager.default.createDirectory(
            at: root.appendingPathComponent("scripts"),
            withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: root.appendingPathComponent("runs"),
            withIntermediateDirectories: true
        )
        try FileManager.default.createDirectory(
            at: root.appendingPathComponent("log"),
            withIntermediateDirectories: true
        )
        try Self.fakeBridge.write(
            to: root.appendingPathComponent("scripts/macos_app_bridge.py"),
            atomically: true,
            encoding: .utf8
        )

        let defaults = UserDefaults.standard
        let keys = ["montage.workspaceRoot", "montage.pythonExecutable", "montage.runRoot"]
        let old = Dictionary(uniqueKeysWithValues: keys.map { ($0, defaults.object(forKey: $0)) })
        let python = ["/usr/bin/python3", "/opt/homebrew/bin/python3"]
            .first { FileManager.default.isExecutableFile(atPath: $0) } ?? "/usr/bin/python3"
        defaults.set(root.path, forKey: keys[0])
        defaults.set(python, forKey: keys[1])
        defaults.set(root.appendingPathComponent("runs").path, forKey: keys[2])
        let model = AppModel()
        for key in keys {
            if let value = old[key] ?? nil { defaults.set(value, forKey: key) }
            else { defaults.removeObject(forKey: key) }
        }
        return (model, root)
    }

    private func commands(_ root: URL) -> [String] {
        let path = root.appendingPathComponent("log/commands.log")
        guard let text = try? String(contentsOf: path, encoding: .utf8) else { return [] }
        return text.split(separator: "\n").map(String.init)
    }

    private func preflight(_ handoff: Phase18ABootstrapHandoff) -> Phase18ABootstrapExecutionResult {
        let emptyTracks: JSONValue = .object([
            "video": .object(["track_count": .number(0), "tracks": .array([])]),
            "audio": .object(["track_count": .number(0), "tracks": .array([])]),
            "subtitle": .object(["track_count": .number(0), "tracks": .array([])]),
        ])
        return Phase18ABootstrapExecutionResult(
            schemaVersion: 1,
            handoff: handoff,
            results: [
                .init(sequence: 1, tool: "resolve_control", action: "launch", result: .object(["success": .bool(true)])),
                .init(sequence: 2, tool: "project_manager", action: "get_current", result: .object(["name": .string("Project"), "id": .string("project-1")])),
                .init(sequence: 3, tool: "timeline", action: "list", result: .object(["timelines": .array([.object(["name": .string("Original"), "id": .string("original-id"), "index": .number(1)])])])),
                .init(sequence: 4, tool: "timeline", action: "get_current", result: current(id: "original-id", name: "Original")),
                .init(sequence: 5, tool: "timeline", action: "probe_timeline_structure", result: .object(["name": .string("Original"), "id": .string("original-id"), "start_frame": .number(0), "tracks": emptyTracks])),
            ]
        )
    }

    private func duplicate(_ handoff: Phase18ADuplicateHandoff) -> Phase18ADuplicateExecutionResult {
        let name = handoff.duplicateIntent.requestedDuplicateName
        let emptyTracks: JSONValue = .object([
            "video": .object(["track_count": .number(0), "tracks": .array([])]),
            "audio": .object(["track_count": .number(0), "tracks": .array([])]),
            "subtitle": .object(["track_count": .number(0), "tracks": .array([])]),
        ])
        return Phase18ADuplicateExecutionResult(
            schemaVersion: 1,
            handoff: handoff,
            results: [
                .init(sequence: 1, tool: "timeline", action: "get_current", result: current(id: "original-id", name: "Original")),
                .init(sequence: 2, tool: "timeline", action: "duplicate", result: .object(["success": .bool(true), "name": .string(name)])),
                .init(sequence: 3, tool: "timeline", action: "list", result: .object(["timelines": .array([
                    .object(["name": .string("Original"), "id": .string("original-id"), "index": .number(1)]),
                    .object(["name": .string(name), "id": .string("duplicate-real-id"), "index": .number(2)]),
                ])])),
                .init(sequence: 4, tool: "timeline", action: "get_current", result: current(id: "duplicate-real-id", name: name)),
                .init(sequence: 5, tool: "timeline", action: "probe_timeline_structure", result: .object(["name": .string(name), "id": .string("duplicate-real-id"), "start_frame": .number(0), "tracks": emptyTracks])),
                .init(sequence: 6, tool: "timeline", action: "get_setting", result: .object(["settings": .object(["timelineFrameRate": .string("30"), "timelineDropFrameTimecode": .string("0")])])),
                .init(sequence: 7, tool: "media_pool", action: "phase18a_inventory_snapshot", result: .object(["media_pool_id": .string("pool-1"), "clips": .array([])])),
            ]
        )
    }

    private func current(id: String, name: String) -> JSONValue {
        .object([
            "name": .string(name),
            "id": .string(id),
            "start_frame": .number(0),
            "end_frame": .number(600),
            "start_timecode": .string("00:00:00:00"),
        ])
    }

    @MainActor
    func testAgentHintThroughBothCanonicalConversionsPublishesPostDuplicateHandoff() async throws {
        let (model, root) = try makeFixture()
        defer { try? FileManager.default.removeItem(at: root) }
        try await model.inspect(runID: "run-a")
        XCTAssertTrue(model.selectedRun?.canPreparePhase18ADryRun == true)

        await model.handleAgentToolFinished(
            toolName: ClaudeNDJSONStreamParser.phase18ABuildBootstrapHandoffToolName,
            projection: nil,
            phase18ABootstrapHandoffProjection: Phase18ABootstrapHandoffProjection(
                runID: "run-a",
                manifestSHA256: Self.manifestSHA,
                planID: "plan-bootstrap-app"
            )
        )
        guard case .bootstrap(let bootstrap)? = model.phase18aBootstrapDirective else {
            return XCTFail("canonical bootstrap handoff was not published")
        }
        XCTAssertFalse(bootstrap.requestSteps.contains { $0.targetTimelineID == "duplicate-real-id" })

        await model.handlePhase18ABootstrapCompletion(.preflight(preflight(bootstrap)))
        guard case .duplicate(let duplicateHandoff)? = model.phase18aBootstrapDirective else {
            return XCTFail("canonical duplicate handoff was not published")
        }
        XCTAssertEqual(
            duplicateHandoff.requestSteps.filter { $0.action == "duplicate" }.count,
            1
        )
        XCTAssertFalse(
            duplicateHandoff.requestSteps.dropFirst(2).contains { $0.targetTimelineID != nil },
            "the duplicate id must come from timeline.list readback"
        )

        await model.handlePhase18ABootstrapCompletion(.duplicate(duplicate(duplicateHandoff)))

        XCTAssertNil(model.phase18aBootstrapDirective)
        XCTAssertEqual(model.phase18aLiveHandoff?.runID, "run-a")
        XCTAssertEqual(model.phase18aLiveHandoff?.manifestSHA256, Self.readyManifestSHA)
        XCTAssertEqual(model.phase18aLiveHandoff?.duplicateTimelineID, "duplicate-real-id")
        XCTAssertFalse(model.phase18aLiveHandoff?.requestSteps.contains { $0.action == "duplicate" } == true)
        XCTAssertTrue(model.selectedRun?.canBuildPhase18ALiveHandoff == true)
        XCTAssertEqual(
            commands(root),
            [
                "inspect_run:run-a",
                "build_phase18a_bootstrap_handoff:run-a",
                "list_runs",
                "build_phase18a_duplicate_handoff:run-a",
                "complete_phase18a_live_bootstrap:run-a",
                "list_runs",
            ]
        )
    }

    @MainActor
    func testStalePreflightAfterRunSwitchDoesNotCallDuplicateBuilder() async throws {
        let (model, root) = try makeFixture()
        defer { try? FileManager.default.removeItem(at: root) }
        try await model.inspect(runID: "run-a")
        await model.buildPhase18ABootstrapHandoff()
        guard case .bootstrap(let bootstrap)? = model.phase18aBootstrapDirective else {
            return XCTFail("bootstrap handoff missing")
        }
        try await model.inspect(runID: "run-b")
        let before = commands(root)

        await model.handlePhase18ABootstrapCompletion(.preflight(preflight(bootstrap)))

        XCTAssertEqual(commands(root), before)
        XCTAssertNil(model.phase18aBootstrapDirective)
        XCTAssertNil(model.phase18aLiveHandoff)
        XCTAssertTrue(model.message?.contains("已变化") == true)
    }

    @MainActor
    func testRunInspectorBootstrapBranchMountsAndDraws() async throws {
        let (model, root) = try makeFixture()
        defer { try? FileManager.default.removeItem(at: root) }
        try await model.inspect(runID: "run-a")
        let summary = try XCTUnwrap(model.selectedRun)
        XCTAssertTrue(summary.canPreparePhase18ADryRun)

        let host = NSHostingView(rootView: RunInspectorView(summary: summary).environmentObject(model))
        host.frame = NSRect(x: 0, y: 0, width: 920, height: 900)
        host.layoutSubtreeIfNeeded()
        host.displayIfNeeded()
        let rep = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: rep)

        XCTAssertGreaterThan(rep.pixelsWide, 800)
        XCTAssertGreaterThan(rep.pixelsHigh, 800)
        XCTAssertNotNil(rep.representation(using: .png, properties: [:]))
    }

    private static let fakeBridge = #"""
    import json, os, sys

    BASE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    LOG = os.path.join(BASE, "log")
    COMMANDS = os.path.join(LOG, "commands.log")
    READY = os.path.join(LOG, "ready")
    OLD_SHA = "a" * 64
    NEW_SHA = "f" * 64
    REQUEST_SHA = "d" * 64
    PLAN = "plan-bootstrap-app"

    def trace(value):
        with open(COMMANDS, "a") as handle:
            handle.write(value + "\n")

    def stage(ready):
        kinds = ["resolve_media_inventory", "bound_resolve_edit_plan", "resolve_execution_request", "resolve_execution_receipt"] if ready else []
        rows = [{"artifact_kind": kind, "artifact_sha256": "e" * 64, "source": "phase18a", "state": "attached", "reason": None} for kind in kinds]
        return {"status": "pending", "evidence_context": "pending_review" if ready else "none", "gaps": [], "artifact_kinds": kinds, "artifact_summaries": rows}

    def summary(run_id, ready=None):
        if ready is None:
            ready = os.path.exists(READY)
        value = {"run_id": run_id, "mode": "create", "production_profile": "story_montage", "execution_context": "production", "current_stage": "phase18a", "next_action": "attach_phase18a_execution_artifacts", "truth_status": "local_contract_pending", "gaps": [], "stages": {"phase18a": stage(ready)}, "approval_history": [], "checkpoint_count": 0, "manifest_path": os.path.join(BASE, "runs", run_id, "manifest.json"), "manifest_sha256": NEW_SHA if ready else OLD_SHA}
        if ready:
            value["phase18a_live_status"] = {"execution_context": "production", "receipt_status": "dry_run_verified", "phase_status": "pending", "evidence_context": "pending_review", "verified": False, "ready_for_controlled_execution": True, "manifest_sha256": NEW_SHA, "request_sha256": REQUEST_SHA, "live_state": "ready_for_controlled_execution", "original_timeline_id": "original-id", "original_timeline_name": "Original", "duplicate_timeline_id": "duplicate-real-id", "duplicate_timeline_name": "Original " + PLAN, "requires_explicit_human_confirmation": True, "ephemeral_confirm_token_required": True, "confirm_token_persisted": False, "live_executor": "davinci-resolve-pro"}
        return value

    POLICY = {"human_approval_required": True, "ephemeral_confirm_token_required_at_execution": True, "confirm_token_persisted": False, "timeline_versioning_required": True}
    STRUCTURE_PARAMS = {"track_types": ["video", "audio", "subtitle"], "include_markers": False, "include_clip_properties": False}

    def bootstrap(run_id):
        return {"schema_version": 1, "kind": "phase18a_bootstrap_handoff", "run_id": run_id, "manifest_sha256": OLD_SHA, "execution_context": "production", "plan_id": PLAN, "request_steps": [
            {"sequence": 1, "tool": "resolve_control", "action": "launch", "params": {}, "readback_required": True},
            {"sequence": 2, "tool": "project_manager", "action": "get_current", "params": {}, "readback_required": True},
            {"sequence": 3, "tool": "timeline", "action": "list", "params": {}, "readback_required": True},
            {"sequence": 4, "tool": "timeline", "action": "get_current", "params": {}, "readback_required": True},
            {"sequence": 5, "tool": "timeline", "action": "probe_timeline_structure", "params": STRUCTURE_PARAMS, "readback_required": True}], "approval_policy": POLICY, "requires_explicit_human_confirmation": True, "live_executor": "davinci-resolve-pro"}

    def duplicate_handoff(run_id):
        name = "Original " + PLAN
        intent = {"schema_version": 1, "request_kind": "duplicate_intent", "status": "duplicate_intent", "plan_id": PLAN, "original_timeline_id": "original-id", "original_timeline_name": "Original", "requested_duplicate_name": name, "steps": [{"sequence": 1, "tool": "timeline", "action": "duplicate", "target_timeline_id": "original-id", "params": {"name": name}, "readback_required": True}], "resolve_execution_request_sha256": "b" * 64}
        return {"schema_version": 1, "kind": "phase18a_duplicate_execution_handoff", "run_id": run_id, "manifest_sha256": OLD_SHA, "execution_context": "production", "plan_id": PLAN, "project": {"project_id": "project-1", "project_name": "Project"}, "original_timeline": {"timeline_id": "original-id", "timeline_name": "Original", "timeline_index": 1, "timeline_start_frame": 0, "tracks": [], "snapshot_sha256": "c" * 64}, "duplicate_intent": intent, "request_steps": [
            {"sequence": 1, "tool": "timeline", "action": "get_current", "target_timeline_id": "original-id", "params": {}, "readback_required": True},
            {"sequence": 2, "tool": "timeline", "action": "duplicate", "target_timeline_id": "original-id", "params": {"name": name}, "readback_required": True},
            {"sequence": 3, "tool": "timeline", "action": "list", "params": {}, "readback_required": True},
            {"sequence": 4, "tool": "timeline", "action": "get_current", "params": {}, "readback_required": True},
            {"sequence": 5, "tool": "timeline", "action": "probe_timeline_structure", "params": STRUCTURE_PARAMS, "readback_required": True},
            {"sequence": 6, "tool": "timeline", "action": "get_setting", "params": {"name": ""}, "readback_required": True},
            {"sequence": 7, "tool": "media_pool", "action": "phase18a_inventory_snapshot", "params": {}, "readback_required": True}], "approval_policy": POLICY, "requires_explicit_human_confirmation": True, "live_executor": "davinci-resolve-pro"}

    def live_handoff(run_id):
        name = "Original " + PLAN
        current = {"action": "get_current", "timeline_id": "duplicate-real-id", "timeline_name": name}
        return {"schema_version": 1, "kind": "phase18a_live_execution_handoff", "run_id": run_id, "manifest_sha256": NEW_SHA, "execution_context": "production", "use_context": "production", "resolve_media_inventory_sha256": "1" * 64, "bound_resolve_edit_plan_sha256": "2" * 64, "resolve_execution_request_sha256": REQUEST_SHA, "resolve_execution_receipt_sha256": "3" * 64, "original_timeline_id": "original-id", "original_timeline_name": "Original", "duplicate_timeline_id": "duplicate-real-id", "duplicate_timeline_name": name, "request_steps": [
            {"sequence": 1, "tool": "timeline", "action": "set_current", "target_timeline_id": "duplicate-real-id", "params": {"index": 2}, "expected_readback": current, "readback_required": True},
            {"sequence": 2, "tool": "timeline", "action": "get_current", "target_timeline_id": "duplicate-real-id", "params": {}, "expected_readback": current, "readback_required": True},
            {"sequence": 3, "tool": "timeline", "action": "get_current", "target_timeline_id": "duplicate-real-id", "params": {}, "expected_readback": current, "readback_required": True},
            {"sequence": 4, "tool": "media_pool", "action": "append_to_timeline", "target_timeline_id": "duplicate-real-id", "params": {"clip_infos": [{"media_pool_item_id": "mpi-1"}]}, "readback_required": True}], "approval_policy": POLICY, "requires_explicit_human_confirmation": True, "ephemeral_confirm_token_required": True, "confirm_token_persisted": False, "live_executor": "davinci-resolve-pro"}

    line = sys.stdin.readline()
    if line:
        request = json.loads(line)
        command = request.get("command", "")
        params = request.get("params", {})
        run_id = params.get("run_id", "run-a")
        if command == "inspect_run":
            trace("inspect_run:" + run_id)
            result = summary(run_id)
        elif command == "list_runs":
            trace("list_runs")
            result = {"run_root": os.path.join(BASE, "runs"), "runs": [summary("run-a"), summary("run-b")]}
        elif command == "build_phase18a_bootstrap_handoff":
            trace(command + ":" + run_id)
            result = {"handoff": bootstrap(run_id), "summary": summary(run_id, False)}
        elif command == "build_phase18a_duplicate_handoff":
            trace(command + ":" + run_id)
            result = {"handoff": duplicate_handoff(run_id), "summary": summary(run_id, False)}
        elif command == "complete_phase18a_live_bootstrap":
            trace(command + ":" + run_id)
            open(READY, "w").close()
            result = {"handoff": live_handoff(run_id), "summary": summary(run_id, True)}
        else:
            sys.stdout.write(json.dumps({"ok": False, "result": None, "error": {"code": "unknown", "message": command}}) + "\n")
            sys.exit(0)
        sys.stdout.write(json.dumps({"ok": True, "result": result, "error": None}) + "\n")
    """#
}
