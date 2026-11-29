import XCTest
import Foundation
@testable import MontageAgent

/// D14 — ClaudeToolRiskPolicy 验收测试。
/// 纯内存测试：不触 UI/Bridge/Claude/Resolve，不做文件 I/O。
final class ClaudeToolRiskPolicyTests: XCTestCase {

    private let workspace = "/Users/tester/Documents/达芬奇调色"

    func testMusicDiscoveryIsReadOnlyAndCannotAcceptArbitraryPathsOrWrites() {
        let tool = "mcp__montage-engine__montage_list_music_library"
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: [:]).classification, .autoAllow)
        for key in ["library_dir", "workspace_root", "music_path", "shell", "download"] {
            XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: [key: "/tmp"]).classification, .deny)
        }
    }

    // MARK: - 工具名解析 / 前缀伪造 / shell

    func testKnownToolFullMCPNameClassifies() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__resolve_control",
                                              action: "get_version", params: nil)
        XCTAssertEqual(d.classification, .autoAllow)
        XCTAssertEqual(d.server, "davinci-resolve-pro")
        XCTAssertEqual(d.toolName, "resolve_control")
        XCTAssertEqual(d.action, "get_version")
    }

    func testBareToolNameAccepted() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "timeline_item", action: "get_transform", params: nil)
        XCTAssertEqual(d.classification, .autoAllow)
    }

    func testPrefixSpoofingDenied() {
        let spoofs = [
            "mcp__davinci-resolve-pro__resolve_control.evil",
            "mcp__davinci-resolve-pro__resolve_control__x",
            "mcp__montage-engine__montage_capabilities__x",
            "mcp__montage-engine__capabilities",
            "mcp__davinci-resolve-pro",
            "mcp__davinci-resolve-pro__",
            "mcp__unknown-server__resolve_control",
            "mcp__davinci-resolve-pro__Bash",
            "mcp__montage-engine__montage_create_idea_run.extra",
        ]
        for name in spoofs {
            let d = ClaudeToolRiskPolicy.classify(toolName: name, action: "get_version", params: nil)
            XCTAssertEqual(d.classification, .deny, "spoof 应 deny: \(name)")
        }
    }

    func testUnknownToolDenied() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "totally_unknown_tool", action: "x", params: nil)
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .unknownTool)
    }

    func testShellToolsDenied() {
        for name in ["Bash", "bash", "Shell", "Terminal", "zsh", "ExecuteCommand", "RunCommand", "Cmd"] {
            let d = ClaudeToolRiskPolicy.classify(toolName: name, action: nil, params: nil)
            XCTAssertEqual(d.classification, .deny, name)
            XCTAssertEqual(d.denyReason, .shellTool, name)
        }
    }

    func testFileSystemToolsDenied() {
        for name in ["Read", "Write", "Edit", "MultiEdit", "Glob", "Grep"] {
            let d = ClaudeToolRiskPolicy.classify(toolName: name, action: nil, params: nil)
            XCTAssertEqual(d.classification, .deny, name)
        }
    }

    // MARK: - 缺 action / 未知 action

    func testMissingActionDenied() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__timeline", action: nil, params: nil)
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .missingAction)
    }

    func testUnknownActionDenied() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__timeline",
                                              action: "set_evil_thing", params: nil)
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .unknownAction)
    }

    func testNewVendorActionDefaultsDeny() {
        // 闭集：vendor 新增 action 默认 deny。
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__resolve_control",
                                              action: "launch_resolve_2027", params: nil)
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .unknownAction)
    }

    func testEngineToolRejectsUnexpectedActionParam() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_inspect_run",
                                              action: "inspect", params: ["run_id": "run-abc123"])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .unexpectedAction)
    }

    // MARK: - 参数形状 / NUL / 超长 / NaN-Inf

    func testNulByteInParamsDenied() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__media_analysis",
                                              action: "analyze_file",
                                              params: ["path": "/Users/tester/ok/\0evil.mov"])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .nulByte)
    }

    func testNulByteInEngineIdeaDenied() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_create_idea_run",
                                              action: nil,
                                              params: ["profile": "story_montage", "idea": "a\0b",
                                                       "target_duration_seconds": 30])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .nulByte)
    }

    func testOverlongPathDenied() {
        let long = String(repeating: "a", count: 5000)
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__media_analysis",
                                              action: "inspect_local_frame",
                                              params: ["image_path": "/Users/tester/\(long).png"])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .overlongValue)
    }

    func testOverlongGeneralStringDenied() {
        let long = String(repeating: "x", count: 1_048_577)
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_create_idea_run",
                                              action: nil,
                                              params: ["profile": "story_montage", "idea": long,
                                                       "target_duration_seconds": 30])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .overlongValue)
    }

    func testNaNInfDenied() {
        let nan = Double.nan
        let inf = Double.infinity
        let d1 = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_create_idea_run",
                                               action: nil,
                                               params: ["profile": "story_montage", "idea": "x",
                                                        "target_duration_seconds": nan])
        XCTAssertEqual(d1.classification, .deny)
        XCTAssertEqual(d1.denyReason, .nonFiniteNumber)

        let d2 = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_create_idea_run",
                                               action: nil,
                                               params: ["profile": "story_montage", "idea": "x",
                                                        "target_duration_seconds": inf])
        XCTAssertEqual(d2.classification, .deny)
        XCTAssertEqual(d2.denyReason, .nonFiniteNumber)

        // 字符串形式的 NaN（数值型键）。
        let d3 = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-advanced__pipeline",
                                               action: "execute_stage",
                                               params: ["runId": "run-1", "stageIndex": "NaN"])
        XCTAssertEqual(d3.classification, .deny)
        XCTAssertEqual(d3.denyReason, .nonFiniteNumber)
    }

    func testDurationBoundsDenied() {
        for bad in [-1, 0, 3601] {
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_create_idea_run",
                                                  action: nil,
                                                  params: ["profile": "story_montage", "idea": "x",
                                                           "target_duration_seconds": bad])
            XCTAssertEqual(d.classification, .deny, "duration \(bad)")
            XCTAssertEqual(d.denyReason, .invalidDuration)
        }
        // Bool 不能当数值。
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_create_idea_run",
                                              action: nil,
                                              params: ["profile": "story_montage", "idea": "x",
                                                       "target_duration_seconds": true])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .invalidParamsShape)
    }

    func testInvalidParamsShapeDenied() {
        // 非 JSON 值（Data）→ 形状不合法。
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__timeline",
                                              action: "set_transform",
                                              params: ["transform": Data()])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .invalidParamsShape)
    }

    // MARK: - 路径 / 遍历 / symlink / 跨 workspace

    func testPathTraversalDenied() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_inspect_run",
                                              action: nil,
                                              params: ["run_id": "run-../../etc/passwd"])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .invalidRunID)

        let d2 = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__media_analysis",
                                               action: "analyze_file",
                                               params: ["path": "/Users/tester/../etc/passwd"])
        XCTAssertEqual(d2.classification, .deny)
        XCTAssertEqual(d2.denyReason, .pathTraversal)
    }

    func testSymlinkSuspiciousRootDenied() {
        // /tmp、/var、/etc、/home 在 macOS 是已知别名/symlink 根。
        for path in ["/tmp/frame1.png", "/var/folders/x/y.png", "/etc/passwd", "/home/user/a.mov"] {
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__media_analysis",
                                                  action: "inspect_local_frame",
                                                  params: ["image_path": path])
            XCTAssertEqual(d.classification, .deny, path)
            XCTAssertEqual(d.denyReason, .symlinkSuspicious, path)
        }
    }

    func testShellMetaCharsInPathDenied() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__media_analysis",
                                              action: "analyze_file",
                                              params: ["path": "/Users/tester/a; rm -rf /"])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .unsafePath)
    }

    func testCrossWorkspaceBoundPathDenied() {
        // database_path 属于 workspace 绑定参数：workspace 外 → deny。
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_list_discover_directions",
                                              action: nil,
                                              params: ["profile": "story_montage",
                                                       "database_path": "/tmp/outside.db"],
                                              workspaceRoot: workspace)
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .symlinkSuspicious)

        let d2 = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_list_discover_directions",
                                               action: nil,
                                               params: ["profile": "story_montage",
                                                        "database_path": "/Users/other/index.db"],
                                               workspaceRoot: workspace)
        XCTAssertEqual(d2.classification, .deny)
        XCTAssertEqual(d2.denyReason, .unsafePath)
    }

    func testRelativeEnginePathDenied() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_list_discover_directions",
                                              action: nil,
                                              params: ["profile": "story_montage",
                                                       "database_path": "relative/index.db"])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .nonAbsolutePath)
    }

    func testWorkspaceBoundPathAcceptedWithWorkspaceRoot() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_list_discover_directions",
                                              action: nil,
                                              params: ["profile": "story_montage",
                                                       "database_path": "\(workspace)/semantic_databases/index.db",
                                                       "expected_database_sha256": String(repeating: "ab", count: 32)],
                                              workspaceRoot: workspace)
        XCTAssertEqual(d.classification, .autoAllow)
    }

    // MARK: - 危险 permission mode / 治理绕过

    func testDangerousPermissionModeDenied() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__media_analysis",
                                              action: "analyze_project",
                                              params: ["approval_policy": "auto_approve"])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .dangerousPermissionMode)

        let d2 = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__media_analysis",
                                               action: "analyze_project",
                                               params: ["override_governance": "true"])
        XCTAssertEqual(d2.classification, .deny)
        XCTAssertEqual(d2.denyReason, .dangerousPermissionMode)
    }

    // MARK: - 只读表 / 全量已知动作覆盖（闭集审计）

    func testAllKnownActionsNeverDenyAndClassifyConsistently() throws {
        // 迭代公开闭集：每个已知 action 必须得到 autoAllow 或 requireApproval（绝不 deny）。
        // 对 readOnlyActions 的成员断言 autoAllow；对其余已知成员断言 requireApproval。
        // montage-engine 为单一用途工具（无 action），由 testAllEngineToolsClassified 单独覆盖。
        for (tableKey, actions) in try allKnownActions() {
            if tableKey.hasPrefix("montage-engine") { continue }
            let server = tableKey.split(separator: "/")[0]
            let tool = tableKey.split(separator: "/")[1]
            let readOnly = readOnlySet(tableKey)
            let fullName = "mcp__\(server)__\(tool)"
            for action in actions.sorted() {
                let d = ClaudeToolRiskPolicy.classify(toolName: fullName, action: action, params: nil)
                XCTAssertNotEqual(d.classification, .deny,
                                  "\(tableKey)/\(action) 不应 deny（已知 action）")
                if readOnly.contains(action) {
                    XCTAssertEqual(d.classification, .autoAllow, "\(tableKey)/\(action) 应为 autoAllow")
                } else {
                    XCTAssertEqual(d.classification, .requireApproval, "\(tableKey)/\(action) 应为 requireApproval")
                    XCTAssertTrue(d.requiresExecutionVerification,
                                  "\(tableKey)/\(action) requireApproval 必须要求执行后校验")
                }
            }
        }
    }

    func testAuditedActionCountsMatchTables() throws {
        for (tableKey, expectedCount) in ClaudeToolRiskPolicy.auditedActionCounts {
            let actual = try allKnownActions()[tableKey]?.count
            XCTAssertEqual(actual, expectedCount, "\(tableKey) action 数与 vendor 审计锚点不一致")
        }
    }

    func testReadOnlyTableIsSubsetOfKnownActions() throws {
        let known = try allKnownActions()
        for (tableKey, readOnly) in readOnlyTable() {
            let knownSet = known[tableKey] ?? []
            for action in readOnly {
                XCTAssertTrue(knownSet.contains(action), "\(tableKey)/\(action) 在只读表但不在已知闭集")
            }
        }
    }

    // MARK: - mixed action 工具：必须 action 粒度

    func testMixedActionToolActionGranularity() {
        // resolve_control
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__resolve_control",
                                                     action: "get_version", params: nil).classification, .autoAllow)
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__resolve_control",
                                                     action: "launch", params: nil).classification, .requireApproval)
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__resolve_control",
                                                     action: "quit", params: nil).classification, .requireApproval)
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__resolve_control",
                                                     action: "open_page", params: nil).classification, .requireApproval)

        // media_analysis
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__media_analysis",
                                                     action: "capabilities", params: nil).classification, .autoAllow)
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__media_analysis",
                                                     action: "commit_vision", params: nil).classification, .requireApproval)
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__media_analysis",
                                                     action: "analyze_clip", params: nil).classification, .requireApproval)

        // timeline_item：get 与 set 同工具不同类
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__timeline_item",
                                                     action: "get_transform", params: nil).classification, .autoAllow)
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__timeline_item",
                                                     action: "set_transform", params: nil).classification, .requireApproval)
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__timeline_item",
                                                     action: "set_crop", params: nil).classification, .requireApproval)

        // timeline：edit/append/duplicate/marker 类动作必须 requireApproval
        for action in ["duplicate", "overwrite_range", "set_mark_in_out", "apply_cuts", "export", "insert_title"] {
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__timeline",
                                                  action: action, params: nil)
            XCTAssertEqual(d.classification, .requireApproval, "timeline/\(action)")
        }

        // pipeline（advanced）：catalog 只读 vs approve_gate 治理
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-advanced__pipeline",
                                                     action: "catalog", params: nil).classification, .autoAllow)
        let gate = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-advanced__pipeline",
                                                 action: "approve_gate", params: nil)
        XCTAssertEqual(gate.classification, .requireApproval)
        XCTAssertTrue(gate.requiresRunBinding)
        XCTAssertTrue(gate.requiresGateBinding)
        XCTAssertTrue(gate.requiresExecutionVerification)

        // montage engine：preview（内存只读）vs import（exact gate 写）
        let preview = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_preview_delivery",
                                                    action: nil,
                                                    params: ["run_id": "run-abc123", "bundle_path": "\(workspace)/.montage-agent-runs/b.json"])
        XCTAssertEqual(preview.classification, .autoAllow)
        XCTAssertTrue(preview.requiresRunBinding)
        XCTAssertTrue(preview.requiresGateBinding)

        let importDelivery = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_import_delivery",
                                                           action: nil,
                                                           params: ["run_id": "run-abc123", "bundle_path": "\(workspace)/.montage-agent-runs/b.json"])
        XCTAssertEqual(importDelivery.classification, .requireApproval)
        XCTAssertTrue(importDelivery.requiresRunBinding)
        XCTAssertTrue(importDelivery.requiresGateBinding)
        XCTAssertTrue(importDelivery.requiresExecutionVerification)
    }

    // MARK: - Engine 工具逐个分类

    func testOpenMontageProjectJSONIsTextAndStillNeedsApproval() throws {
        let document: [String: Any] = [
            "brief": ["title": "白浪 / 积雪", "metadata": ["notes": String(repeating: "海岸; 4.0秒 -> 湾\n", count: 2500)]],
            "scene_plan": ["scenes": []],
            "asset_manifest": ["assets": [["path": "/Volumes/Media/AIR3s/clip.mp4"]]],
            "edit_decisions": ["cuts": []]
        ]
        let text = String(decoding: try JSONSerialization.data(withJSONObject: document), as: UTF8.self)
        XCTAssertGreaterThan(text.unicodeScalars.count, 4096)
        let decision = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_prepare_openmontage_edit",
            action: nil, params: ["project_json": text], workspaceRoot: workspace,
            canonicalPathResolver: { _ in XCTFail("JSON must not be resolved as a path"); return nil }
        )
        XCTAssertEqual(decision.classification, .requireApproval)
        XCTAssertNil(decision.denyReason)
        XCTAssertFalse(decision.requiresCanonicalBinding)
        XCTAssertTrue(decision.requiresExecutionVerification)
    }

    func testOpenMontageProjectJSONRetainsTextAndArgumentBoundaries() {
        for (text, expected) in [("{}\u{0}", ClaudeToolDenyReason.nulByte),
                                 (String(repeating: "x", count: 1_048_577), .overlongValue)] {
            let decision = ClaudeToolRiskPolicy.classify(
                toolName: "mcp__montage-engine__montage_prepare_openmontage_edit",
                action: nil, params: ["project_json": text], workspaceRoot: workspace
            )
            XCTAssertEqual(decision.classification, .deny)
            XCTAssertEqual(decision.denyReason, expected)
        }
        for params: [String: Any] in [
            ["project_json": [:]],
            ["project_json": "{}", "project_path": "\(workspace)/work/project"],
            ["project_path": "\(workspace)/../outside"],
            ["project_json": "{}", "override_governance": "unrestricted"]
        ] {
            let decision = ClaudeToolRiskPolicy.classify(
                toolName: "mcp__montage-engine__montage_prepare_openmontage_edit",
                action: nil, params: params, workspaceRoot: workspace
            )
            XCTAssertEqual(decision.classification, .deny)
        }
    }

    func testOpenMontageReferenceChoicesBindEmbeddedPathsAndSeparateApproval() throws {
        let binding: [String: Any] = ["mechanical_analysis_path": "\(workspace)/work/mechanical.json",
                                      "reference_frame_review_path": "\(workspace)/work/review.json"]
        func text(_ binding: [String: Any]) throws -> String {
            String(decoding: try JSONSerialization.data(withJSONObject: ["reference_binding": binding,
                "choices": [["scene_id": "s1", "candidate_id": "clip:attempt:0", "source_in_seconds": 0, "reason": "personal coast"]]]), as: UTF8.self)
        }
        let tool = "mcp__montage-engine__montage_prepare_openmontage_edit"
        let value = try text(binding)
        let accepted = ClaudeToolRiskPolicy.classify(toolName: tool, action: nil,
            params: ["reference_choices_json": value], workspaceRoot: workspace, canonicalPathResolver: { $0 })
        XCTAssertEqual(accepted.classification, .requireApproval)
        XCTAssertNil(accepted.denyReason)
        XCTAssertTrue(accepted.requiresExecutionVerification)
        let unbound = ClaudeToolRiskPolicy.classify(toolName: tool, action: nil,
            params: ["reference_choices_json": value], workspaceRoot: workspace)
        XCTAssertTrue(unbound.requiresCanonicalBinding)
        for params: [String: Any] in [
            ["reference_choices_json": [:]], ["reference_choices_json": "{}"],
            ["reference_choices_json": "not JSON"],
            ["reference_choices_json": value, "project_json": "{}"],
            ["reference_choices_json": value, "project_path": "\(workspace)/work/project"],
            ["reference_choices_json": try text(["mechanical_analysis_path": binding["mechanical_analysis_path"]!])],
            ["reference_choices_json": try text(["mechanical_analysis_path": "/outside/mechanical.json", "reference_frame_review_path": binding["reference_frame_review_path"]!])]
        ] {
            let decision = ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: params,
                workspaceRoot: workspace, canonicalPathResolver: { $0 })
            XCTAssertEqual(decision.classification, .deny)
        }
        let escaped = ClaudeToolRiskPolicy.classify(toolName: tool, action: nil,
            params: ["reference_choices_json": value], workspaceRoot: workspace,
            canonicalPathResolver: { $0.hasSuffix("review.json") ? "/outside/review.json" : $0 })
        XCTAssertEqual(escaped.classification, .deny)
    }

    func testOpenMontageIdeaChoicesKeepJSONAndSeparateExecutionApproval() {
        let tool = "mcp__montage-engine__montage_prepare_openmontage_edit"
        let value = "{\"brief\":{},\"scene_plan\":{},\"choices\":[],\"limitations\":[]}"
        let accepted = ClaudeToolRiskPolicy.classify(toolName: tool, action: nil,
            params: ["idea_choices_json": value], workspaceRoot: workspace,
            canonicalPathResolver: { _ in XCTFail("Creative JSON is not a path"); return nil })
        XCTAssertEqual(accepted.classification, .requireApproval)
        XCTAssertNil(accepted.denyReason)
        XCTAssertFalse(accepted.requiresCanonicalBinding)
        XCTAssertTrue(accepted.requiresExecutionVerification)
        for params: [String: Any] in [
            ["idea_choices_json": [:]],
            ["idea_choices_json": value, "project_json": "{}"],
            ["idea_choices_json": value, "project_path": "\(workspace)/work/project"],
            ["idea_choices_json": value, "reference_choices_json": "{}"],
            ["idea_choices_json": value, "override_governance": "unrestricted"],
            ["idea_choices_json": value + "\u{0}"],
            ["idea_choices_json": String(repeating: "x", count: 1_048_577)]
        ] {
            let denied = ClaudeToolRiskPolicy.classify(toolName: tool, action: nil,
                params: params, workspaceRoot: workspace)
            XCTAssertEqual(denied.classification, .deny)
        }
    }

    func testLocalChoicesAndRecallKeepSeparateExecutionBoundary() {
        let prepare = "mcp__montage-engine__montage_prepare_openmontage_edit"
        let value = "{\"choices\":[],\"media_root\":\"/Volumes/Media\"}"
        let accepted = ClaudeToolRiskPolicy.classify(toolName: prepare, action: nil,
            params: ["local_idea_choices_json": value], workspaceRoot: workspace,
            canonicalPathResolver: { _ in XCTFail("Creative JSON is not a path"); return nil })
        XCTAssertEqual(accepted.classification, .requireApproval)
        XCTAssertTrue(accepted.requiresExecutionVerification)
        for params: [String: Any] in [
            ["local_idea_choices_json": [:]],
            ["local_idea_choices_json": value, "idea_choices_json": "{}"],
            ["local_idea_choices_json": value, "project_json": "{}"],
            ["local_idea_choices_json": value + "\u{0}"],
            ["local_idea_choices_json": String(repeating: "x", count: 1_048_577)]
        ] {
            XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: prepare, action: nil,
                params: params, workspaceRoot: workspace).classification, .deny)
        }
        let search = "mcp__montage-engine__montage_search_local_semantic_index"
        let base: [String: Any] = ["database_path": "\(workspace)/semantic_databases/local.sqlite",
            "contract_path": "\(workspace)/semantic_databases/LOCAL_SEMANTIC_INDEX.json",
            "media_root": "/Volumes/Media", "query": "winter coast", "top_k": 10]
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: search, action: nil,
            params: base, workspaceRoot: workspace, canonicalPathResolver: { $0 }).classification, .autoAllow)
        for override: [String: Any] in [["top_k": true], ["query": "   "],
            ["media_root": "relative"], ["database_path": "/outside/index.sqlite"],
            ["editing_authorized": true]] {
            XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: search, action: nil,
                params: base.merging(override) { _, new in new }, workspaceRoot: workspace,
                canonicalPathResolver: { $0 }).classification, .deny)
        }
    }

    func testAllEngineToolsClassified() {
        let workspace = self.workspace
        func params(_ tool: String) -> [String: Any] {
            let runID = "run-abc123"
            switch tool {
            case "montage_capabilities", "montage_list_runs", "montage_list_music_library": return [:]
            case "montage_search_music": return ["query": "quiet piano", "min_duration": 30, "max_duration": 120]
            case "montage_read_openmontage_guidance": return ["section": "idea"]
            case "montage_inspect_run", "montage_preview_candidate_review_plan",
                 "montage_preview_windows_evidence_review", "montage_review_windows_evidence_disputes",
                 "montage_build_candidate_review_bootstrap_handoff",
                 "montage_build_phase18a_bootstrap_handoff", "montage_build_phase18a_live_handoff":
                return ["run_id": runID]
            case "montage_confirm_windows_evidence":
                return ["run_id": runID, "decisions_json": "[]"]
            case "montage_prepare_direct_v2_edit":
                return ["media_root": "/Volumes/Media", "idea": "winter coast", "candidate_limit": 8]
            case "montage_execute_direct_v2_edit":
                return ["plan_path": "\(workspace)/work/direct-v2-app-test/cut-plan.json",
                        "plan_sha256": String(repeating: "ab", count: 32)]
            case "montage_prepare_openmontage_edit":
                return ["project_path": "\(workspace)/work/upstream-project"]
            case "montage_create_openmontage_capture_continuation":
                return ["plan_path": "\(workspace)/work/openmontage-app-test/assembly-plan.json",
                        "plan_sha256": String(repeating:"ab",count:32)]
            case "montage_prepare_openmontage_source_color":
                return ["plan_path": "\(workspace)/work/openmontage-app-test/assembly-plan.json",
                        "plan_sha256": String(repeating: "ab", count: 32),
                        "inspection_receipt_path": "\(workspace)/work/openmontage-app-test/source-color-inspection-test.json"]
            case "montage_execute_openmontage_source_color":
                return ["plan_path": "\(workspace)/work/openmontage-app-test/assembly-plan.json",
                        "plan_sha256": String(repeating: "ab", count: 32),
                        "prepared_receipt_path": "\(workspace)/work/openmontage-app-test/source-color-preparation-test.json"]
            case "montage_prepare_openmontage_music":
                return ["plan_path": "\(workspace)/work/openmontage-app-test/assembly-plan.json", "plan_sha256": String(repeating: "ab", count: 32),
                        "music_path": "/Volumes/Music/authorized.wav", "options_json": "{\"start_mode\":\"from_start\",\"offset_seconds\":0,\"loop\":false,\"fade_in_seconds\":1,\"fade_out_seconds\":2,\"target_lufs\":-18}"]
            case "montage_apply_openmontage_music":
                return ["plan_path": "\(workspace)/work/openmontage-app-test/assembly-plan.json", "plan_sha256": String(repeating: "ab", count: 32),
                        "music_receipt_path": "\(workspace)/work/openmontage-app-test/music/receipt.json"]
            case "montage_reinspect_openmontage_music":
                return ["plan_path": "\(workspace)/work/openmontage-app-test/assembly-plan.json", "plan_sha256": String(repeating: "ab", count: 32),
                        "failed_receipt_path": "\(workspace)/work/openmontage-app-test/music-apply-failed/operation.json"]
            case "montage_render_openmontage_final":
                return ["plan_path": "\(workspace)/work/openmontage-app-test/assembly-plan.json", "plan_sha256": String(repeating: "ab", count: 32), "audio_mode": "prepared_music"]
            case "montage_reinspect_openmontage_final":
                return ["plan_path": "\(workspace)/work/openmontage-app-test/assembly-plan.json", "plan_sha256": String(repeating: "ab", count: 32),
                        "render_receipt_path": "\(workspace)/work/openmontage-app-test/final/receipt.json"]
            case "montage_execute_openmontage_style":
                return ["plan_path": "\(workspace)/work/openmontage-app-test/assembly-plan.json",
                        "plan_sha256": String(repeating: "ab", count: 32),
                        "style_receipt_path": "\(workspace)/work/openmontage-app-test/style/operation.json"]
            case "montage_execute_openmontage_edit", "montage_prepare_openmontage_style", "montage_inspect_openmontage_source_color", "montage_inspect_openmontage_picture":
                return ["plan_path": "\(workspace)/work/openmontage-app-test/assembly-plan.json",
                        "plan_sha256": String(repeating: "ab", count: 32)]
            case "montage_inspect_retrieval_v2_delivery":
                return ["delivery_path": "\(workspace)/retrieval-v2-delivery"]
            case "montage_search_retrieval_v2":
                return ["database_path": "\(workspace)/retrieval-v2.sqlite",
                        "contract_path": "\(workspace)/retrieval-v2-contract.json",
                        "query": "a person walking",
                        "model_bundle_lock": "\(workspace)/retrieval-v2-model.lock",
                        "top_k": 10]
            case "montage_search_local_semantic_index":
                return ["database_path": "\(workspace)/semantic_databases/local.sqlite",
                        "contract_path": "\(workspace)/semantic_databases/LOCAL_SEMANTIC_INDEX.json",
                        "media_root": "/Volumes/Media", "query": "winter coast", "top_k": 10]
            case "montage_create_idea_run":
                return ["profile": "story_montage", "idea": "先讲一个故事", "target_duration_seconds": 30]
            case "montage_list_discover_directions":
                return ["profile": "story_montage"]
            case "montage_create_discover_run":
                return ["profile": "story_montage", "direction_id": "dir-1",
                        "material_inventory_sha256": String(repeating: "cd", count: 32),
                        "target_duration_seconds": 30]
            case "montage_analyze_reference_video":
                return ["source_path": "/Users/tester/参考 片/ref.mp4"]
            case "montage_prepare_reference_vision_job":
                return ["mechanical_analysis_path": "\(workspace)/.montage-agent-runs/.reference-analysis/a/mechanical.json"]
            case "montage_commit_reference_frame_review":
                return ["mechanical_analysis_path": "\(workspace)/.montage-agent-runs/.reference-analysis/a/mechanical.json",
                        "interpretations_json": "[{\"frame_index\":0}]"]
            case "montage_create_reference_run":
                return ["mode": "remake", "profile": "story_montage",
                        "mechanical_analysis_path": "\(workspace)/.montage-agent-runs/.reference-analysis/a/mechanical.json",
                        "frame_review_path": "\(workspace)/.montage-agent-runs/.reference-analysis/a/review.json"]
            case "montage_preview_phase17_review", "montage_attach_phase17_review":
                return ["run_id": runID, "review_bundle_path": "\(workspace)/.montage-agent-runs/b.json"]
            case "montage_prepare_phase18a_dry_run":
                return ["run_id": runID, "media_inventory_path": "\(workspace)/.montage-agent-runs/inventory.json"]
            case "montage_import_phase18a_live_result":
                return ["run_id": runID, "result_bundle_path": "\(workspace)/.montage-agent-runs/r.json"]
            default:
                return ["run_id": runID, "bundle_path": "\(workspace)/.montage-agent-runs/b.json"]
            }
        }
        // autoAllow 闭集
        let autoAllowTools: Set<String> = [
            "montage_prepare_openmontage_source_color",
            "montage_inspect_openmontage_source_color",
            "montage_search_music",
            "montage_list_music_library",
            "montage_read_openmontage_guidance",
            "montage_capabilities", "montage_list_runs", "montage_inspect_run",
            "montage_list_discover_directions", "montage_preview_candidate_review_plan", "montage_preview_windows_evidence_review", "montage_preview_phase17_review",
            "montage_prepare_reference_vision_job",
            "montage_build_candidate_review_bootstrap_handoff",
            "montage_build_phase18a_bootstrap_handoff",
            "montage_build_phase18a_live_handoff", "montage_preview_phase18b1",
            "montage_preview_phase18b2", "montage_preview_delivery",
            "montage_inspect_retrieval_v2_delivery", "montage_search_retrieval_v2", "montage_search_local_semantic_index",
        ]
        let requireApprovalTools: Set<String> = [
            "montage_create_openmontage_capture_continuation",
            "montage_review_windows_evidence_disputes", "montage_confirm_windows_evidence",
            "montage_prepare_direct_v2_edit", "montage_execute_direct_v2_edit",
            "montage_prepare_openmontage_edit", "montage_execute_openmontage_edit",
            "montage_prepare_openmontage_style", "montage_execute_openmontage_style",
            "montage_inspect_openmontage_source_color",
            "montage_create_idea_run", "montage_create_discover_run",
            "montage_analyze_reference_video", "montage_commit_reference_frame_review",
            "montage_create_reference_run", "montage_attach_phase17_review",
            "montage_prepare_phase18a_dry_run", "montage_import_phase18a_live_result",
            "montage_import_phase18b1", "montage_import_phase18b2", "montage_import_delivery",
        ]
        let allTools = autoAllowTools.union(requireApprovalTools)
        XCTAssertEqual(allTools.count, 42, "此分类用例闭集必须正好 42 个")

        for tool in allTools.sorted() {
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__\(tool)",
                                                  action: nil, params: params(tool), workspaceRoot: workspace)
            if autoAllowTools.contains(tool) {
                XCTAssertEqual(d.classification, .autoAllow, tool)
                XCTAssertFalse(d.requiresExecutionVerification, tool)
            } else {
                XCTAssertEqual(d.classification, .requireApproval, tool)
                XCTAssertTrue(d.requiresExecutionVerification, tool)
            }
        }
    }

    func testEngineInvalidRunIDDenied() {
        for bad in ["run-", "run-..", "run-a b", "RUN-1", "run-好", "xrun-1", "run-a/b"] {
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_inspect_run",
                                                  action: nil, params: ["run_id": bad])
            XCTAssertEqual(d.classification, .deny, "run_id \(bad)")
            XCTAssertEqual(d.denyReason, .invalidRunID, "run_id \(bad)")
        }
    }

    func testOpenMontageGuidanceHasOnlyFixedReadOnlySections() {
        let tool = "mcp__montage-engine__montage_read_openmontage_guidance"
        for section in ["workspace", "pipeline", "idea", "scene", "asset", "edit", "compose", "reference"] {
            let decision = ClaudeToolRiskPolicy.classify(toolName: tool, action: nil,
                params: ["section": section], workspaceRoot: workspace)
            XCTAssertEqual(decision.classification, .autoAllow)
            XCTAssertFalse(decision.requiresExecutionVerification)
        }
        for section in ["all", "../secret", "/etc/passwd", ""] {
            XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil,
                params: ["section": section], workspaceRoot: workspace).classification, .deny)
        }
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil,
            params: ["section": "idea", "path": "/etc/passwd"], workspaceRoot: workspace).classification, .deny)
    }

    func testReferenceGuidancePathsRemainWorkspaceBoundAndPaired() {
        let tool = "mcp__montage-engine__montage_read_openmontage_guidance"
        let params: [String: Any] = ["section": "reference", "mode": "remake", "profile": "story_montage",
            "target_duration_seconds": 30, "mechanical_analysis_path": workspace + "/mechanical.json",
            "reference_frame_review_path": workspace + "/review.json"]
        let valid = ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: params, workspaceRoot: workspace)
        XCTAssertEqual(valid.classification, .autoAllow)
        XCTAssertTrue(valid.requiresCanonicalBinding)
        for part in ["overview", "brief_template", "scene_plan_template", "shot_queries"] {
            var sliced = params
            sliced["reference_part"] = part
            XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: sliced, workspaceRoot: workspace).classification, .autoAllow)
        }
        for part: Any in ["all", "../../secret", 1, true] {
            var sliced = params
            sliced["reference_part"] = part
            XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: sliced, workspaceRoot: workspace).classification, .deny)
        }
        for part in ["scene_plan_template", "shot_queries"] {
            var paged = params
            paged["reference_part"] = part
            paged["reference_start"] = 8
            XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: paged, workspaceRoot: workspace).classification, .autoAllow)
            for start: Any in [-1, 0.5, true, "8"] {
                paged["reference_start"] = start
                XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: paged, workspaceRoot: workspace).classification, .deny)
            }
        }
        var unpaged = params
        unpaged["reference_start"] = 0
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: unpaged, workspaceRoot: workspace).classification, .deny)
        unpaged["reference_part"] = "brief_template"
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: unpaged, workspaceRoot: workspace).classification, .deny)
        var wrong = params
        wrong["reference_frame_review_path"] = "/outside/review.json"
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: wrong, workspaceRoot: workspace).classification, .deny)
        wrong = params; wrong["section"] = "idea"
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: wrong, workspaceRoot: workspace).classification, .deny)
        wrong = params; wrong.removeValue(forKey: "mechanical_analysis_path")
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil, params: wrong, workspaceRoot: workspace).classification, .deny)
    }

    func testEngineExtraParamKeyDenied() {
        // engine schema 是 additionalProperties=false 的闭集。
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_capabilities",
                                              action: nil, params: ["workspace_root": "/evil"])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .unexpectedParamKey)
    }

    func testJSONDecodedZeroAndOneAreNumbersNotBooleans() throws {
        let tool = "mcp__montage-engine__montage_read_openmontage_guidance"
        for (json, expected): (String, ClaudeToolRiskClass) in [
            (#"{"reference_start":0,"target_duration_seconds":1}"#, .autoAllow),
            (#"{"reference_start":1,"target_duration_seconds":30}"#, .autoAllow),
            (#"{"reference_start":false,"target_duration_seconds":30}"#, .deny),
            (#"{"reference_start":true,"target_duration_seconds":30}"#, .deny),
            (#"{"reference_start":0,"target_duration_seconds":true}"#, .deny)
        ] {
            var params = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any])
            params["section"] = "reference"
            params["reference_part"] = "scene_plan_template"
            params["mechanical_analysis_path"] = workspace + "/mechanical.json"
            params["reference_frame_review_path"] = workspace + "/review.json"
            XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: tool, action: nil,
                params: params, workspaceRoot: workspace).classification, expected, json)
        }
        for (json, expected): (String, ClaudeToolRiskClass) in [
            (#"{"top_k":1}"#, .autoAllow), (#"{"top_k":0}"#, .deny),
            (#"{"top_k":true}"#, .deny), (#"{"top_k":false}"#, .deny)
        ] {
            var params = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any])
            params["query"] = "coast"
            params["database_path"] = workspace + "/db.sqlite"
            params["contract_path"] = workspace + "/contract.json"
            params["model_bundle_lock"] = workspace + "/bundle.lock"
            XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_search_retrieval_v2",
                action: nil, params: params, workspaceRoot: workspace).classification, expected, json)
        }
    }

    func testRetrievalV2ToolsAreReadOnlyWorkspaceBoundAndUnbound() {
        let delivery = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_inspect_retrieval_v2_delivery",
            action: nil,
            params: ["delivery_path": "\(workspace)/retrieval-v2-delivery"],
            workspaceRoot: workspace)
        XCTAssertEqual(delivery.classification, .autoAllow)
        XCTAssertFalse(delivery.requiresRunBinding)
        XCTAssertFalse(delivery.requiresGateBinding)
        XCTAssertFalse(delivery.requiresExecutionVerification)
        XCTAssertTrue(delivery.requiresCanonicalBinding)

        let search = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_search_retrieval_v2",
            action: nil,
            params: [
                "database_path": "\(workspace)/retrieval-v2.sqlite",
                "contract_path": "\(workspace)/retrieval-v2-contract.json",
                "query": "a person walking",
                "model_bundle_lock": "\(workspace)/retrieval-v2-model.lock",
                "top_k": 10,
            ],
            workspaceRoot: workspace)
        XCTAssertEqual(search.classification, .autoAllow)
        XCTAssertFalse(search.requiresRunBinding)
        XCTAssertFalse(search.requiresGateBinding)
        XCTAssertFalse(search.requiresExecutionVerification)
        XCTAssertTrue(search.requiresCanonicalBinding)

        for forbiddenKey in [
            "encoder", "test_only", "test_only_allow_synthetic_fixture", "editing_authorized",
            "auto_edit", "frozen_retrieval_v1_compatible", "run_id", "run_root",
        ] {
            var params: [String: Any] = ["delivery_path": "\(workspace)/retrieval-v2-delivery"]
            if forbiddenKey == "encoder" {
                params[forbiddenKey] = "injected"
            } else {
                params[forbiddenKey] = true
            }
            let denied = ClaudeToolRiskPolicy.classify(
                toolName: "mcp__montage-engine__montage_inspect_retrieval_v2_delivery",
                action: nil, params: params, workspaceRoot: workspace)
            XCTAssertEqual(denied.classification, .deny, forbiddenKey)
            XCTAssertEqual(denied.denyReason, .unexpectedParamKey, forbiddenKey)
        }
    }

    func testRetrievalV2PathsAndSearchBoundsFailClosed() {
        let outside = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_inspect_retrieval_v2_delivery",
            action: nil,
            params: ["delivery_path": "/Users/other/retrieval-v2-delivery"],
            workspaceRoot: workspace)
        XCTAssertEqual(outside.classification, .deny)
        XCTAssertEqual(outside.denyReason, .unsafePath)

        let escapedByResolver = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_search_retrieval_v2",
            action: nil,
            params: [
                "database_path": "\(workspace)/retrieval-v2.sqlite",
                "contract_path": "\(workspace)/retrieval-v2-contract.json",
                "query": "a person walking",
                "model_bundle_lock": "\(workspace)/retrieval-v2-model.lock",
                "top_k": 10,
            ],
            workspaceRoot: workspace,
            canonicalPathResolver: { _ in "/Users/other/retrieval-v2.sqlite" })
        XCTAssertEqual(escapedByResolver.classification, .deny)
        XCTAssertEqual(escapedByResolver.denyReason, .unsafePath)

        for badTopK: Any in [0, 1001, 1.5, true, "10"] {
            let invalid = ClaudeToolRiskPolicy.classify(
                toolName: "mcp__montage-engine__montage_search_retrieval_v2",
                action: nil,
                params: [
                    "database_path": "\(workspace)/retrieval-v2.sqlite",
                    "contract_path": "\(workspace)/retrieval-v2-contract.json",
                    "query": "a person walking",
                    "model_bundle_lock": "\(workspace)/retrieval-v2-model.lock",
                    "top_k": badTopK,
                ],
                workspaceRoot: workspace)
            XCTAssertEqual(invalid.classification, .deny, "top_k=\(badTopK)")
            XCTAssertEqual(invalid.denyReason, .invalidTopK, "top_k=\(badTopK)")
        }

        let blankQuery = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_search_retrieval_v2",
            action: nil,
            params: [
                "database_path": "\(workspace)/retrieval-v2.sqlite",
                "contract_path": "\(workspace)/retrieval-v2-contract.json",
                "query": " \n\t",
                "model_bundle_lock": "\(workspace)/retrieval-v2-model.lock",
                "top_k": 10,
            ],
            workspaceRoot: workspace)
        XCTAssertEqual(blankQuery.classification, .deny)
        XCTAssertEqual(blankQuery.denyReason, .invalidParamsShape)
    }

    func testEngineMissingRequiredParamDenied() {
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_import_delivery",
                                              action: nil, params: ["run_id": "run-abc123"])
        XCTAssertEqual(d.classification, .deny)
        XCTAssertEqual(d.denyReason, .missingRequiredParam)
    }

    func testEngineInventoryPairRule() {
        let base: [String: Any] = ["profile": "story_montage", "idea": "x", "target_duration_seconds": 30]
        let both = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_create_idea_run",
                                                 action: nil,
                                                 params: base.merging(["inventory_path": "\(workspace)/a.json",
                                                                       "database_path": "\(workspace)/b.db"]) { _, new in new })
        XCTAssertEqual(both.classification, .deny)
        XCTAssertEqual(both.denyReason, .invalidInventoryPair)

        let shaWithoutDb = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_create_idea_run",
                                                         action: nil,
                                                         params: base.merging(["expected_database_sha256": String(repeating: "ab", count: 32)]) { _, new in new })
        XCTAssertEqual(shaWithoutDb.classification, .deny)
        XCTAssertEqual(shaWithoutDb.denyReason, .invalidInventoryPair)
    }

    // MARK: - 治理绑定需求（run/gate）与 success≠完成

    func testGovernanceBindingFlagsOnExactGateImports() {
        let workspace = self.workspace
        let cases: [(String, [String: Any], Bool, Bool)] = [
            ("montage_import_phase18a_live_result",
             ["run_id": "run-1", "result_bundle_path": "\(workspace)/r.json"], true, true),
            ("montage_import_phase18b1",
             ["run_id": "run-1", "bundle_path": "\(workspace)/b.json"], true, true),
            ("montage_import_phase18b2",
             ["run_id": "run-1", "bundle_path": "\(workspace)/b.json"], true, true),
            ("montage_import_delivery",
             ["run_id": "run-1", "bundle_path": "\(workspace)/b.json"], true, true),
            ("montage_attach_phase17_review",
             ["run_id": "run-1", "review_bundle_path": "\(workspace)/b.json"], true, true),
            ("montage_prepare_phase18a_dry_run",
             ["run_id": "run-1", "media_inventory_path": "\(workspace)/i.json"], true, true),
            ("montage_commit_reference_frame_review",
             ["mechanical_analysis_path": "\(workspace)/m.json", "interpretations_json": "[]"], false, false),
        ]
        for (tool, p, run, gate) in cases {
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__\(tool)",
                                                  action: nil, params: p, workspaceRoot: workspace)
            XCTAssertEqual(d.classification, .requireApproval, tool)
            XCTAssertEqual(d.requiresRunBinding, run, tool)
            XCTAssertEqual(d.requiresGateBinding, gate, tool)
            XCTAssertTrue(d.requiresExecutionVerification, "\(tool) success≠完成")
        }
    }

    func testSuccessResultNeverCountsAsCompletion() {
        // “工具返回 success” 不属于本分类器的输入；requireApproval 决策永远要求执行后校验。
        // 即使调用方在 params 里塞入 success 证据，分类也不改变，且不得 autoAllow。
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__render",
                                              action: "quick_export",
                                              params: ["success": true, "status": "completed"])
        XCTAssertEqual(d.classification, .requireApproval)
        XCTAssertTrue(d.requiresExecutionVerification)
    }

    func testUnsafeSQLDenied() {
        for sql in ["DELETE FROM clips", "INSERT INTO x VALUES (1)", "DROP TABLE x", "UPDATE x SET y=1"] {
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-advanced__project_read",
                                                  action: "query", params: ["sql": sql])
            XCTAssertEqual(d.classification, .deny, sql)
            XCTAssertEqual(d.denyReason, .unsafeSQL, sql)
        }
        let ok = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-advanced__project_read",
                                               action: "query", params: ["sql": "SELECT Name FROM Sm2Timeline"])
        XCTAssertEqual(ok.classification, .autoAllow)
    }

    // MARK: - 摘要/secret 不泄露

    func testSummaryNeverLeaksLargeInputsOrSecrets() {
        let secret = "hunter2-very-secret-password"
        let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-advanced__offline_ref",
                                              action: "link_in_project",
                                              params: ["postgres": ["password": secret, "host": "db.internal"]])
        XCTAssertEqual(d.classification, .requireApproval)
        XCTAssertFalse(d.summary.contains(secret))
        XCTAssertFalse(d.target?.contains(secret) ?? false)
        XCTAssertNil(d.target?.contains("hunter2") == true ? d.target : nil)

        let longIdea = String(repeating: "长", count: 500)
        let d2 = ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_create_idea_run",
                                               action: nil,
                                               params: ["profile": "story_montage", "idea": longIdea,
                                                        "target_duration_seconds": 30])
        XCTAssertFalse(d2.summary.contains(longIdea))
    }

    // MARK: - 高风险动作抽查

    func testHighRiskActionSpots() {
        // Resolve 启动/open/set/duplicate/append/transform/crop/marker/color/audio/subtitle/render/export → requireApproval
        let requireApproval: [(String, String)] = [
            ("resolve_control", "launch"), ("project_manager_folders", "open"), ("project_manager", "load"),
            ("timeline", "duplicate"), ("timeline_item", "set_transform"), ("timeline_item", "set_crop"),
            ("timeline_markers", "add"), ("timeline_item_color", "safe_apply_drx"),
            ("timeline_ai", "create_subtitles"), ("render", "quick_export"),
            ("media_pool", "append_to_timeline"), ("media_pool_item", "extract_frames"),
            ("project_settings", "export_frame_as_still"), ("media_analysis", "commit_vision"),
            ("media_analysis", "publish_clip_metadata"),
            ("timeline", "candidate_review_capture"), ("timeline", "candidate_review_apply_repairs"),
            ("timeline", "phase18a_picture_capture"), ("timeline", "phase18a_apply_picture_repairs"),
        ]
        for (tool, action) in requireApproval {
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-pro__\(tool)",
                                                  action: action, params: nil)
            XCTAssertEqual(d.classification, .requireApproval, "\(tool)/\(action)")
            XCTAssertTrue(d.requiresExecutionVerification, "\(tool)/\(action)")
        }
    }

    func testFileProducingAdvancedActionsRequireApproval() {
        let requireApproval: [(String, String)] = [
            ("drp", "assemble_timeline"), ("drp", "create_empty_project"),
            ("drt", "author"), ("drx", "generate"), ("drx", "extract_frames"),
            ("editorial", "convert_to_interchange"), ("audio", "convert"), ("audio", "split"),
            ("conform", "relink_scalefix"), ("conform", "fix_reverse_clip"),
            ("offline_ref", "set"), ("offline_ref", "unlink_in_project"),
            ("project_db", "rename_folder"), ("project_db", "set_clip_marks"),
            ("fairlight", "expand_buses"), ("fairlight", "restore"),
            ("pipeline", "compile"), ("pipeline", "execute_stage"), ("pipeline", "mark_applied"),
            ("fusion", "generate_from_template"),
        ]
        for (tool, action) in requireApproval {
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-advanced__\(tool)",
                                                  action: action, params: nil)
            XCTAssertEqual(d.classification, .requireApproval, "\(tool)/\(action)")
        }
    }

    func testFileReadingAdvancedActionsAutoAllow() {
        let autoAllow: [(String, String)] = [
            ("drp", "diff"), ("drp", "extract_node_graphs"), ("drt", "parse"),
            ("drt", "validate"), ("drx", "parse"), ("drx", "export_cdl"), ("drx", "scope_read"),
            ("editorial", "parse_interchange"), ("editorial", "list_sequences"),
            ("conform", "parse_geometry"), ("conform", "verify"), ("deliverable", "deliverable_qc"),
            ("media", "ingest_verify"), ("media", "turnover_package"),
            ("provenance", "grade_provenance"), ("provenance", "episode_report"),
            ("project_read", "introspect"), ("project_read", "diff"),
            ("audio_plan", "analyze_coverage"), ("capabilities", "get"),
        ]
        for (tool, action) in autoAllow {
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__davinci-resolve-advanced__\(tool)",
                                                  action: action, params: nil)
            XCTAssertEqual(d.classification, .autoAllow, "\(tool)/\(action)")
        }
    }

    // MARK: - 完整 hook tool_input 单一入口（严格提取 action + params/args）

    func testSingleEntryPointStrictExtraction() {
        // davinci-resolve-pro 形状：{"action": ..., "params": {...}}
        let pro = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-pro__resolve_control",
            toolInput: ["action": "get_version", "params": [:]])
        XCTAssertEqual(pro.classification, .autoAllow)
        XCTAssertEqual(pro.action, "get_version")

        // davinci-resolve-advanced 形状：{"action": ..., "args": {...}}
        let adv = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-advanced__capabilities",
            toolInput: ["action": "get", "args": [:]])
        XCTAssertEqual(adv.classification, .autoAllow)
        XCTAssertEqual(adv.action, "get")

        // montage-engine 裸参形状（无 action 键）：整个 toolInput 即参数。
        let engine = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_inspect_run",
            toolInput: ["run_id": "run-abc123"])
        XCTAssertEqual(engine.classification, .autoAllow)
        XCTAssertNil(engine.action)
        XCTAssertTrue(engine.requiresRunBinding)

        // 有 action 但无 params/args → 按空 params 处理（pro 工具 params 可缺省）。
        let noParams = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-pro__resolve_control",
            toolInput: ["action": "get_version"])
        XCTAssertEqual(noParams.classification, .autoAllow)

        // engine 工具带 action 键 → unexpectedAction deny。
        let engineWithAction = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_inspect_run",
            toolInput: ["action": "run", "params": ["run_id": "run-abc123"]])
        XCTAssertEqual(engineWithAction.classification, .deny)
        XCTAssertEqual(engineWithAction.denyReason, .unexpectedAction)
    }

    func testSingleEntryPointRejectsConflictingActionInParams() {
        // 顶层 action A + params.action B → deny（禁止以 params.action 绕过顶层 action）。
        let conflicting = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-pro__resolve_control",
            toolInput: ["action": "get_version", "params": ["action": "quit"]])
        XCTAssertEqual(conflicting.classification, .deny)
        XCTAssertEqual(conflicting.denyReason, .conflictingAction)

        // 顶层 action A + params.action A（重复同值）→ 同样 deny（来源歧义）。
        let duplicated = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-pro__resolve_control",
            toolInput: ["action": "get_version", "params": ["action": "get_version"]])
        XCTAssertEqual(duplicated.classification, .deny)
        XCTAssertEqual(duplicated.denyReason, .conflictingAction)

        // 低级入口直接传 params 含 action 键 → 同样 deny（纵深防御）。
        let lowLevel = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-pro__resolve_control",
            action: "get_version", params: ["action": "quit"])
        XCTAssertEqual(lowLevel.classification, .deny)
        XCTAssertEqual(lowLevel.denyReason, .conflictingAction)

        // advanced args 内嵌 action → deny。
        let advConflicting = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-advanced__pipeline",
            toolInput: ["action": "catalog", "args": ["action": "execute_stage"]])
        XCTAssertEqual(advConflicting.classification, .deny)
        XCTAssertEqual(advConflicting.denyReason, .conflictingAction)
    }

    func testSingleEntryPointRejectsMalformedToolInput() {
        // params 与 args 同时出现 → deny。
        let dualSource = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-pro__resolve_control",
            toolInput: ["action": "get_version", "params": [:], "args": [:]])
        XCTAssertEqual(dualSource.classification, .deny)
        XCTAssertEqual(dualSource.denyReason, .invalidParamsShape)

        // action 非 String → deny。
        let nonStringAction = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-pro__resolve_control",
            toolInput: ["action": 42])
        XCTAssertEqual(nonStringAction.classification, .deny)
        XCTAssertEqual(nonStringAction.denyReason, .invalidParamsShape)

        // params 非字典 → deny。
        let nonDictParams = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-pro__resolve_control",
            toolInput: ["action": "get_version", "params": "not-a-dict"])
        XCTAssertEqual(nonDictParams.classification, .deny)
        XCTAssertEqual(nonDictParams.denyReason, .invalidParamsShape)

        // 顶层多余键 → deny（严格提取，不允许隐藏参数）。
        let extraTopKey = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__davinci-resolve-pro__resolve_control",
            toolInput: ["action": "get_version", "params": [:], "name": "x"])
        XCTAssertEqual(extraTopKey.classification, .deny)
        XCTAssertEqual(extraTopKey.denyReason, .unexpectedParamKey)
    }

    // MARK: - canonical path resolver 测试 seam 与 canonical binding 标记

    func testRequiresCanonicalBindingFlaggedWithoutResolver() {
        // 无 resolver：autoAllow 的路径决策必须标记 requiresCanonicalBinding=true，
        // 且不得声称路径已验证（summary 明示需 runtime canonical binding）。
        let d = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_preview_delivery",
            action: nil,
            params: ["run_id": "run-abc123", "bundle_path": "\(workspace)/delivery/bundle.json"],
            workspaceRoot: workspace)
        XCTAssertEqual(d.classification, .autoAllow)
        XCTAssertTrue(d.requiresCanonicalBinding, "无 resolver 时必须要求 canonical 绑定")
        XCTAssertTrue(d.summary.contains("canonical binding"), "摘要必须明示未验证路径")

        // requireApproval 侧同样标记。
        let imp = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_import_delivery",
            action: nil,
            params: ["run_id": "run-abc123", "bundle_path": "\(workspace)/delivery/bundle.json"],
            workspaceRoot: workspace)
        XCTAssertEqual(imp.classification, .requireApproval)
        XCTAssertTrue(imp.requiresCanonicalBinding)

        // 无路径参数 → 无需 canonical 绑定。
        let noPath = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_inspect_run",
            action: nil, params: ["run_id": "run-abc123"])
        XCTAssertFalse(noPath.requiresCanonicalBinding)
    }

    func testCanonicalResolverSeam() {
        let ws = workspace
        // 注入 resolver：/tmp 别名根解析到 workspace 内 → 通过且 canonical 绑定完成。
        let safeResolver: CanonicalPathResolver = { input in
            input.replacingOccurrences(of: "/tmp/", with: "\(ws)/tmp/")
        }
        let safe = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_list_discover_directions",
            action: nil,
            params: ["profile": "story_montage", "inventory_path": "/tmp/inventory.json"],
            workspaceRoot: workspace,
            canonicalPathResolver: safeResolver)
        XCTAssertEqual(safe.classification, .autoAllow)
        XCTAssertFalse(safe.requiresCanonicalBinding, "resolver 注入且通过后 canonical 绑定完成")

        // resolver 解析到 workspace 外 → deny unsafePath。
        let evilResolver: CanonicalPathResolver = { _ in "/etc/passwd" }
        let evil = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_list_discover_directions",
            action: nil,
            params: ["profile": "story_montage", "inventory_path": "/tmp/inventory.json"],
            workspaceRoot: workspace,
            canonicalPathResolver: evilResolver)
        XCTAssertEqual(evil.classification, .deny)
        XCTAssertEqual(evil.denyReason, .unsafePath)

        // resolver 返回 nil（无法建立 canonical 绑定）→ deny unsafePath。
        let nilResolver: CanonicalPathResolver = { _ in nil }
        let unresolvable = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_list_discover_directions",
            action: nil,
            params: ["profile": "story_montage", "inventory_path": "/tmp/inventory.json"],
            workspaceRoot: workspace,
            canonicalPathResolver: nilResolver)
        XCTAssertEqual(unresolvable.classification, .deny)
        XCTAssertEqual(unresolvable.denyReason, .unsafePath)

        // 无 resolver 时同一输入 → 语法级 symlinkSuspicious deny。
        let syntactic = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_list_discover_directions",
            action: nil,
            params: ["profile": "story_montage", "inventory_path": "/tmp/inventory.json"],
            workspaceRoot: workspace)
        XCTAssertEqual(syntactic.classification, .deny)
        XCTAssertEqual(syntactic.denyReason, .symlinkSuspicious)

        // 单一入口同样接受 resolver。
        let viaToolInput = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_preview_delivery",
            toolInput: ["run_id": "run-abc123", "bundle_path": "/tmp/bundle.json"],
            workspaceRoot: workspace,
            canonicalPathResolver: safeResolver)
        XCTAssertEqual(viaToolInput.classification, .autoAllow)
        XCTAssertFalse(viaToolInput.requiresCanonicalBinding)
    }

    // MARK: - 辅助：访问策略内部闭集（只读测试投影）

    private func readOnlySet(_ tableKey: String) -> Set<String> {
        readOnlyTable()[tableKey] ?? []
    }

    private func readOnlyTable() -> [String: Set<String>] {
        // 通过行为探针重建只读投影：对每个已知 action 用 nil params 分类，
        // autoAllow 即只读成员。策略是闭集纯函数，该投影稳定且无副作用。
        var projection: [String: Set<String>] = [:]
        for (tableKey, actions) in knownActionProjection() {
            let parts = tableKey.split(separator: "/")
            let server = String(parts[0]), tool = String(parts[1])
            var readOnly = Set<String>()
            for action in actions {
                let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__\(server)__\(tool)",
                                                      action: action, params: nil)
                if d.classification == .autoAllow { readOnly.insert(action) }
            }
            projection[tableKey] = readOnly
        }
        return projection
    }

    private func allKnownActions() throws -> [String: Set<String>] {
        knownActionProjection()
    }

    /// engine 单一用途工具名（无 action；以工具名自身作为已知"动作"占位）。
    private static let engineToolNames = [
        "montage_search_music",
        "montage_list_music_library",
        "montage_read_openmontage_guidance",
        "montage_capabilities", "montage_list_runs", "montage_inspect_run",
        "montage_inspect_retrieval_v2_delivery", "montage_search_retrieval_v2", "montage_search_local_semantic_index", "montage_create_idea_run",
        "montage_list_discover_directions", "montage_create_discover_run", "montage_analyze_reference_video",
        "montage_prepare_reference_vision_job",
        "montage_commit_reference_frame_review", "montage_create_reference_run", "montage_preview_candidate_review_plan",
        "montage_preview_windows_evidence_review", "montage_review_windows_evidence_disputes",
        "montage_confirm_windows_evidence",
        "montage_prepare_direct_v2_edit", "montage_execute_direct_v2_edit",
        "montage_prepare_openmontage_edit", "montage_execute_openmontage_edit",
            "montage_prepare_openmontage_style", "montage_execute_openmontage_style",
            "montage_inspect_openmontage_source_color", "montage_prepare_openmontage_source_color", "montage_execute_openmontage_source_color",
            "montage_create_openmontage_capture_continuation",
            "montage_inspect_openmontage_picture", "montage_prepare_openmontage_music", "montage_apply_openmontage_music", "montage_reinspect_openmontage_music", "montage_reconcile_openmontage_music", "montage_reconcile_openmontage_delivery_settings", "montage_reconcile_openmontage_delivery_start", "montage_reconcile_openmontage_completed_delivery", "montage_render_openmontage_final", "montage_reinspect_openmontage_final",
        "montage_build_candidate_review_bootstrap_handoff", "montage_preview_phase17_review",
        "montage_attach_phase17_review", "montage_build_phase18a_bootstrap_handoff", "montage_prepare_phase18a_dry_run",
        "montage_build_phase18a_live_handoff", "montage_import_phase18a_live_result",
        "montage_preview_phase18b1", "montage_import_phase18b1",
        "montage_preview_phase18b2", "montage_import_phase18b2",
        "montage_preview_delivery", "montage_import_delivery",
    ]

    /// 测试侧已知闭集投影：显式白名单（唯一事实源）按工具分组；engine 以工具名占位。
    private func knownActionProjection() -> [String: Set<String>] {
        var projection: [String: Set<String>] = [:]
        for (tableKey, action, _) in Self.explicitWhitelist {
            projection[tableKey, default: []].insert(action)
        }
        for tool in Self.engineToolNames {
            projection["montage-engine/\(tool)"] = [tool]
        }
        return projection
    }

    // MARK: - 白名单全量覆盖（显式、可审计）

    /// 显式白名单：每个 (tool, action) 显式列出（只读/需批准两侧）。
    /// 同时作为测试侧已知闭集投影的事实源，与 auditedActionCounts 锚点互相校验。
    private static let explicitWhitelist: [(tableKey: String, action: String, expected: ClaudeToolRiskClass)] = [
            // setup
            ("davinci-resolve-pro/setup", "schema", .autoAllow),
            ("davinci-resolve-pro/setup", "capabilities", .autoAllow),
            ("davinci-resolve-pro/setup", "options", .autoAllow),
            ("davinci-resolve-pro/setup", "get_defaults", .autoAllow),
            ("davinci-resolve-pro/setup", "get", .autoAllow),
            ("davinci-resolve-pro/setup", "status", .autoAllow),
            ("davinci-resolve-pro/setup", "set_defaults", .requireApproval),
            ("davinci-resolve-pro/setup", "set", .requireApproval),
            ("davinci-resolve-pro/setup", "configure", .requireApproval),
            ("davinci-resolve-pro/setup", "clear_defaults", .requireApproval),
            ("davinci-resolve-pro/setup", "clear", .requireApproval),
            ("davinci-resolve-pro/setup", "reset", .requireApproval),
            // resolve_control
            ("davinci-resolve-pro/resolve_control", "api_truth", .autoAllow),
            ("davinci-resolve-pro/resolve_control", "verification_stats", .autoAllow),
            ("davinci-resolve-pro/resolve_control", "control_panel_status", .autoAllow),
            ("davinci-resolve-pro/resolve_control", "mcp_update_status", .autoAllow),
            ("davinci-resolve-pro/resolve_control", "get_version", .autoAllow),
            ("davinci-resolve-pro/resolve_control", "get_page", .autoAllow),
            ("davinci-resolve-pro/resolve_control", "get_keyframe_mode", .autoAllow),
            ("davinci-resolve-pro/resolve_control", "get_fairlight_presets", .autoAllow),
            ("davinci-resolve-pro/resolve_control", "open_control_panel", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "close_control_panel", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "save_state", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "restore_state", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "set_mcp_update_policy", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "ignore_mcp_update", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "snooze_mcp_update", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "clear_mcp_update_preferences", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "launch", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "open_page", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "set_keyframe_mode", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "quit", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "set_high_priority", .requireApproval),
            ("davinci-resolve-pro/resolve_control", "disable_background_tasks_for_current_session", .requireApproval),
            // layout_presets
            ("davinci-resolve-pro/layout_presets", "save", .requireApproval),
            ("davinci-resolve-pro/layout_presets", "load", .requireApproval),
            ("davinci-resolve-pro/layout_presets", "update", .requireApproval),
            ("davinci-resolve-pro/layout_presets", "export", .requireApproval),
            ("davinci-resolve-pro/layout_presets", "import_preset", .requireApproval),
            ("davinci-resolve-pro/layout_presets", "delete", .requireApproval),
            // render_presets
            ("davinci-resolve-pro/render_presets", "import_render", .requireApproval),
            ("davinci-resolve-pro/render_presets", "export_render", .requireApproval),
            ("davinci-resolve-pro/render_presets", "import_burnin", .requireApproval),
            ("davinci-resolve-pro/render_presets", "export_burnin", .requireApproval),
            ("davinci-resolve-pro/render_presets", "diff_to_spec", .autoAllow),
            ("davinci-resolve-pro/render_presets", "plan_spec", .autoAllow),
            // project_manager
            ("davinci-resolve-pro/project_manager", "lint", .autoAllow),
            ("davinci-resolve-pro/project_manager", "diff_to_spec", .autoAllow),
            ("davinci-resolve-pro/project_manager", "plan_spec", .autoAllow),
            ("davinci-resolve-pro/project_manager", "apply_spec", .requireApproval),
            ("davinci-resolve-pro/project_manager", "project_capabilities", .autoAllow),
            ("davinci-resolve-pro/project_manager", "probe_project_lifecycle", .autoAllow),
            ("davinci-resolve-pro/project_manager", "database_capabilities", .autoAllow),
            ("davinci-resolve-pro/project_manager", "safe_set_current_database", .requireApproval),
            ("davinci-resolve-pro/project_manager", "safe_project_create", .requireApproval),
            ("davinci-resolve-pro/project_manager", "safe_project_export", .requireApproval),
            ("davinci-resolve-pro/project_manager", "safe_project_import", .requireApproval),
            ("davinci-resolve-pro/project_manager", "safe_project_archive", .requireApproval),
            ("davinci-resolve-pro/project_manager", "safe_project_restore", .requireApproval),
            ("davinci-resolve-pro/project_manager", "safe_project_delete", .requireApproval),
            ("davinci-resolve-pro/project_manager", "probe_project_settings", .autoAllow),
            ("davinci-resolve-pro/project_manager", "safe_set_project_settings", .requireApproval),
            ("davinci-resolve-pro/project_manager", "project_settings_snapshot", .autoAllow),
            ("davinci-resolve-pro/project_manager", "preset_lifecycle_probe", .autoAllow),
            ("davinci-resolve-pro/project_manager", "project_boundary_report", .autoAllow),
            ("davinci-resolve-pro/project_manager", "list", .autoAllow),
            ("davinci-resolve-pro/project_manager", "get_current", .autoAllow),
            ("davinci-resolve-pro/project_manager", "create", .requireApproval),
            ("davinci-resolve-pro/project_manager", "load", .requireApproval),
            ("davinci-resolve-pro/project_manager", "save", .requireApproval),
            ("davinci-resolve-pro/project_manager", "close", .requireApproval),
            ("davinci-resolve-pro/project_manager", "delete", .requireApproval),
            ("davinci-resolve-pro/project_manager", "import_project", .requireApproval),
            ("davinci-resolve-pro/project_manager", "export_project", .requireApproval),
            ("davinci-resolve-pro/project_manager", "archive", .requireApproval),
            ("davinci-resolve-pro/project_manager", "restore", .requireApproval),
            // project_manager_folders
            ("davinci-resolve-pro/project_manager_folders", "list", .autoAllow),
            ("davinci-resolve-pro/project_manager_folders", "get_current", .autoAllow),
            ("davinci-resolve-pro/project_manager_folders", "create", .requireApproval),
            ("davinci-resolve-pro/project_manager_folders", "delete", .requireApproval),
            ("davinci-resolve-pro/project_manager_folders", "open", .requireApproval),
            ("davinci-resolve-pro/project_manager_folders", "goto_root", .requireApproval),
            ("davinci-resolve-pro/project_manager_folders", "goto_parent", .requireApproval),
            // project_manager_cloud（AGENTS.md 禁止 Blackmagic Cloud；仍需批准）
            ("davinci-resolve-pro/project_manager_cloud", "create", .requireApproval),
            ("davinci-resolve-pro/project_manager_cloud", "load", .requireApproval),
            ("davinci-resolve-pro/project_manager_cloud", "import_project", .requireApproval),
            ("davinci-resolve-pro/project_manager_cloud", "restore", .requireApproval),
            // project_manager_database
            ("davinci-resolve-pro/project_manager_database", "get_current", .autoAllow),
            ("davinci-resolve-pro/project_manager_database", "list", .autoAllow),
            ("davinci-resolve-pro/project_manager_database", "set_current", .requireApproval),
            // project_settings
            ("davinci-resolve-pro/project_settings", "get_name", .autoAllow),
            ("davinci-resolve-pro/project_settings", "set_name", .requireApproval),
            ("davinci-resolve-pro/project_settings", "get_setting", .autoAllow),
            ("davinci-resolve-pro/project_settings", "set_setting", .requireApproval),
            ("davinci-resolve-pro/project_settings", "get_unique_id", .autoAllow),
            ("davinci-resolve-pro/project_settings", "get_presets", .autoAllow),
            ("davinci-resolve-pro/project_settings", "set_preset", .requireApproval),
            ("davinci-resolve-pro/project_settings", "refresh_luts", .requireApproval),
            ("davinci-resolve-pro/project_settings", "get_gallery", .autoAllow),
            ("davinci-resolve-pro/project_settings", "export_frame_as_still", .requireApproval),
            ("davinci-resolve-pro/project_settings", "project_summary", .autoAllow),
            ("davinci-resolve-pro/project_settings", "load_burnin_preset", .requireApproval),
            ("davinci-resolve-pro/project_settings", "insert_audio", .requireApproval),
            ("davinci-resolve-pro/project_settings", "get_color_groups", .autoAllow),
            ("davinci-resolve-pro/project_settings", "add_color_group", .requireApproval),
            ("davinci-resolve-pro/project_settings", "delete_color_group", .requireApproval),
            ("davinci-resolve-pro/project_settings", "apply_fairlight_preset", .requireApproval),
            ("davinci-resolve-pro/project_settings", "generate_speech", .requireApproval),
            // render
            ("davinci-resolve-pro/render", "add_job", .requireApproval),
            ("davinci-resolve-pro/render", "delete_job", .requireApproval),
            ("davinci-resolve-pro/render", "delete_all_jobs", .requireApproval),
            ("davinci-resolve-pro/render", "list_jobs", .autoAllow),
            ("davinci-resolve-pro/render", "get_job_status", .autoAllow),
            ("davinci-resolve-pro/render", "start", .requireApproval),
            ("davinci-resolve-pro/render", "stop", .requireApproval),
            ("davinci-resolve-pro/render", "is_rendering", .autoAllow),
            ("davinci-resolve-pro/render", "get_formats", .autoAllow),
            ("davinci-resolve-pro/render", "get_codecs", .autoAllow),
            ("davinci-resolve-pro/render", "get_format_and_codec", .autoAllow),
            ("davinci-resolve-pro/render", "set_format_and_codec", .requireApproval),
            ("davinci-resolve-pro/render", "get_mode", .autoAllow),
            ("davinci-resolve-pro/render", "set_mode", .requireApproval),
            ("davinci-resolve-pro/render", "get_resolutions", .autoAllow),
            ("davinci-resolve-pro/render", "get_settings", .autoAllow),
            ("davinci-resolve-pro/render", "set_settings", .requireApproval),
            ("davinci-resolve-pro/render", "list_presets", .autoAllow),
            ("davinci-resolve-pro/render", "load_preset", .requireApproval),
            ("davinci-resolve-pro/render", "save_preset", .requireApproval),
            ("davinci-resolve-pro/render", "delete_preset", .requireApproval),
            ("davinci-resolve-pro/render", "quick_export_presets", .autoAllow),
            ("davinci-resolve-pro/render", "quick_export", .requireApproval),
            ("davinci-resolve-pro/render", "render_capabilities", .autoAllow),
            ("davinci-resolve-pro/render", "probe_render_matrix", .autoAllow),
            ("davinci-resolve-pro/render", "probe_render_settings", .autoAllow),
            ("davinci-resolve-pro/render", "validate_render_settings", .autoAllow),
            ("davinci-resolve-pro/render", "safe_set_render_settings", .requireApproval),
            ("davinci-resolve-pro/render", "prepare_render_job", .requireApproval),
            ("davinci-resolve-pro/render", "render_job_lifecycle_probe", .autoAllow),
            ("davinci-resolve-pro/render", "quick_export_capabilities", .autoAllow),
            ("davinci-resolve-pro/render", "safe_quick_export", .requireApproval),
            ("davinci-resolve-pro/render", "export_render_boundary_report", .autoAllow),
            ("davinci-resolve-pro/render", "safe_execute_delivery", .requireApproval),
            // media_storage
            ("davinci-resolve-pro/media_storage", "get_volumes", .autoAllow),
            ("davinci-resolve-pro/media_storage", "get_subfolders", .autoAllow),
            ("davinci-resolve-pro/media_storage", "get_files", .autoAllow),
            ("davinci-resolve-pro/media_storage", "reveal", .requireApproval),
            ("davinci-resolve-pro/media_storage", "import_to_pool", .requireApproval),
            ("davinci-resolve-pro/media_storage", "add_clip_mattes", .requireApproval),
            ("davinci-resolve-pro/media_storage", "add_timeline_mattes", .requireApproval),
            // media_pool
            ("davinci-resolve-pro/media_pool", "get_root_folder", .autoAllow),
            ("davinci-resolve-pro/media_pool", "get_current_folder", .autoAllow),
            ("davinci-resolve-pro/media_pool", "set_current_folder", .requireApproval),
            ("davinci-resolve-pro/media_pool", "add_subfolder", .requireApproval),
            ("davinci-resolve-pro/media_pool", "delete_folders", .requireApproval),
            ("davinci-resolve-pro/media_pool", "move_folders", .requireApproval),
            ("davinci-resolve-pro/media_pool", "refresh", .requireApproval),
            ("davinci-resolve-pro/media_pool", "create_timeline", .requireApproval),
            ("davinci-resolve-pro/media_pool", "create_timeline_from_clips", .requireApproval),
            ("davinci-resolve-pro/media_pool", "setup_multicam_timeline", .requireApproval),
            ("davinci-resolve-pro/media_pool", "import_timeline", .requireApproval),
            ("davinci-resolve-pro/media_pool", "delete_timelines", .requireApproval),
            ("davinci-resolve-pro/media_pool", "append_to_timeline", .requireApproval),
            ("davinci-resolve-pro/media_pool", "import_media", .requireApproval),
            ("davinci-resolve-pro/media_pool", "delete_clips", .requireApproval),
            ("davinci-resolve-pro/media_pool", "move_clips", .requireApproval),
            ("davinci-resolve-pro/media_pool", "relink", .requireApproval),
            ("davinci-resolve-pro/media_pool", "unlink", .requireApproval),
            ("davinci-resolve-pro/media_pool", "export_metadata", .requireApproval),
            ("davinci-resolve-pro/media_pool", "get_unique_id", .autoAllow),
            ("davinci-resolve-pro/media_pool", "create_stereo_clip", .requireApproval),
            ("davinci-resolve-pro/media_pool", "auto_sync_audio", .requireApproval),
            ("davinci-resolve-pro/media_pool", "get_selected", .autoAllow),
            ("davinci-resolve-pro/media_pool", "set_selected", .requireApproval),
            ("davinci-resolve-pro/media_pool", "get_clip_mattes", .autoAllow),
            ("davinci-resolve-pro/media_pool", "get_timeline_mattes", .autoAllow),
            ("davinci-resolve-pro/media_pool", "delete_clip_mattes", .requireApproval),
            ("davinci-resolve-pro/media_pool", "import_folder", .requireApproval),
            ("davinci-resolve-pro/media_pool", "ingest_capabilities", .autoAllow),
            ("davinci-resolve-pro/media_pool", "probe_media_pool", .autoAllow),
            ("davinci-resolve-pro/media_pool", "probe_ingest_item", .autoAllow),
            ("davinci-resolve-pro/media_pool", "safe_import_media", .requireApproval),
            ("davinci-resolve-pro/media_pool", "safe_import_sequence", .requireApproval),
            ("davinci-resolve-pro/media_pool", "safe_import_folder", .requireApproval),
            ("davinci-resolve-pro/media_pool", "organize_clips", .requireApproval),
            ("davinci-resolve-pro/media_pool", "copy_metadata", .requireApproval),
            ("davinci-resolve-pro/media_pool", "normalize_metadata", .requireApproval),
            ("davinci-resolve-pro/media_pool", "probe_clip_properties", .autoAllow),
            ("davinci-resolve-pro/media_pool", "metadata_field_inventory", .autoAllow),
            ("davinci-resolve-pro/media_pool", "safe_relink", .requireApproval),
            ("davinci-resolve-pro/media_pool", "safe_unlink", .requireApproval),
            ("davinci-resolve-pro/media_pool", "check_proxy_media_compatibility", .autoAllow),
            ("davinci-resolve-pro/media_pool", "link_proxy_checked", .requireApproval),
            ("davinci-resolve-pro/media_pool", "link_full_resolution_checked", .requireApproval),
            ("davinci-resolve-pro/media_pool", "set_clip_marks", .requireApproval),
            ("davinci-resolve-pro/media_pool", "clear_clip_marks", .requireApproval),
            ("davinci-resolve-pro/media_pool", "copy_clip_annotations", .requireApproval),
            ("davinci-resolve-pro/media_pool", "media_pool_boundary_report", .autoAllow),
            // folder
            ("davinci-resolve-pro/folder", "get_clips", .autoAllow),
            ("davinci-resolve-pro/folder", "get_name", .autoAllow),
            ("davinci-resolve-pro/folder", "get_subfolders", .autoAllow),
            ("davinci-resolve-pro/folder", "is_stale", .autoAllow),
            ("davinci-resolve-pro/folder", "get_unique_id", .autoAllow),
            ("davinci-resolve-pro/folder", "export", .requireApproval),
            ("davinci-resolve-pro/folder", "transcribe_audio", .requireApproval),
            ("davinci-resolve-pro/folder", "clear_transcription", .requireApproval),
            ("davinci-resolve-pro/folder", "perform_audio_classification", .requireApproval),
            ("davinci-resolve-pro/folder", "clear_audio_classification", .requireApproval),
            ("davinci-resolve-pro/folder", "analyze_for_intellisearch", .requireApproval),
            ("davinci-resolve-pro/folder", "analyze_for_slate", .requireApproval),
            ("davinci-resolve-pro/folder", "remove_motion_blur", .requireApproval),
            // media_pool_item
            ("davinci-resolve-pro/media_pool_item", "open_in_viewer", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "get_name", .autoAllow),
            ("davinci-resolve-pro/media_pool_item", "get_metadata", .autoAllow),
            ("davinci-resolve-pro/media_pool_item", "set_metadata", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "get_third_party_metadata", .autoAllow),
            ("davinci-resolve-pro/media_pool_item", "set_third_party_metadata", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "get_media_id", .autoAllow),
            ("davinci-resolve-pro/media_pool_item", "get_clip_property", .autoAllow),
            ("davinci-resolve-pro/media_pool_item", "set_clip_property", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "get_clip_color", .autoAllow),
            ("davinci-resolve-pro/media_pool_item", "set_clip_color", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "clear_clip_color", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "link_proxy", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "unlink_proxy", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "replace_clip", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "set_name", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "link_full_resolution_media", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "monitor_growing_file", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "replace_clip_preserve_sub_clip", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "get_unique_id", .autoAllow),
            ("davinci-resolve-pro/media_pool_item", "transcribe_audio", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "clear_transcription", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "get_transcription", .autoAllow),
            ("davinci-resolve-pro/media_pool_item", "extract_frames", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "perform_audio_classification", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "clear_audio_classification", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "analyze_for_intellisearch", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "analyze_for_slate", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "remove_motion_blur", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "get_audio_mapping", .autoAllow),
            ("davinci-resolve-pro/media_pool_item", "get_mark_in_out", .autoAllow),
            ("davinci-resolve-pro/media_pool_item", "set_mark_in_out", .requireApproval),
            ("davinci-resolve-pro/media_pool_item", "clear_mark_in_out", .requireApproval),
            // media_pool_item_markers
            ("davinci-resolve-pro/media_pool_item_markers", "add", .requireApproval),
            ("davinci-resolve-pro/media_pool_item_markers", "get_all", .autoAllow),
            ("davinci-resolve-pro/media_pool_item_markers", "get_by_custom_data", .autoAllow),
            ("davinci-resolve-pro/media_pool_item_markers", "update_custom_data", .requireApproval),
            ("davinci-resolve-pro/media_pool_item_markers", "get_custom_data", .autoAllow),
            ("davinci-resolve-pro/media_pool_item_markers", "delete_by_color", .requireApproval),
            ("davinci-resolve-pro/media_pool_item_markers", "delete_at_frame", .requireApproval),
            ("davinci-resolve-pro/media_pool_item_markers", "delete_by_custom_data", .requireApproval),
            ("davinci-resolve-pro/media_pool_item_markers", "add_flag", .requireApproval),
            ("davinci-resolve-pro/media_pool_item_markers", "get_flags", .autoAllow),
            ("davinci-resolve-pro/media_pool_item_markers", "clear_flags", .requireApproval),
            ("davinci-resolve-pro/media_pool_item_markers", "set_name", .requireApproval),
            ("davinci-resolve-pro/media_pool_item_markers", "link_full_resolution_media", .requireApproval),
            ("davinci-resolve-pro/media_pool_item_markers", "monitor_growing_file", .requireApproval),
            ("davinci-resolve-pro/media_pool_item_markers", "replace_clip_preserve_sub_clip", .requireApproval),
            // media_analysis
            ("davinci-resolve-pro/media_analysis", "capabilities", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "local_vision_status", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "inspect_local_frame", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "inspect_local_frames", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "get_frame_detail", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "recheck_capabilities", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "get_caps", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "get_resolve_ai_usage", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "get_ai_governance", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "set_ai_governance", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "set_caps_preset", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "get_usage", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "install_guidance", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "resolve_output_root", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "summarize", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "get_report", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "get_panel_state", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "set_panel_state", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "session_start_context", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "update_shot_field", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "update_clip_field", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "get_field_history", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "revert_field", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "list_corrections", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "db_status", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "db_ingest", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "deepen", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "commit_shot_vision", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "vision_pending_sweep", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "build_embeddings", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "find_similar", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "detect_entities", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "commit_entities", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "list_entities", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "detect_shot_relationships", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "commit_shot_relationships", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "list_shot_relationships", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "prepare_bin_briefing", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "commit_bin_summary", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "build_index", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "rebuild_index", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "index_status", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "query_index", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "list_batch_jobs", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "batch_job_status", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "run_batch_job_slice", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "cancel_batch_job", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "resume_batch_job", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "review_timeline_markers", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "detect_sync_events", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "add_sync_event_markers", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "publish_clip_metadata", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "commit_vision", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "start_batch_job", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "analyze_file", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "analyze_clip", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "analyze_bin", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "analyze_project", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "analyze_timeline", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "analyze_sequence", .requireApproval),
            ("davinci-resolve-pro/media_analysis", "coverage_report", .autoAllow),
            ("davinci-resolve-pro/media_analysis", "plan", .autoAllow),
            // timeline_versioning
            ("davinci-resolve-pro/timeline_versioning", "begin_run", .requireApproval),
            ("davinci-resolve-pro/timeline_versioning", "end_run", .requireApproval),
            ("davinci-resolve-pro/timeline_versioning", "list_runs", .autoAllow),
            ("davinci-resolve-pro/timeline_versioning", "archive_current", .requireApproval),
            ("davinci-resolve-pro/timeline_versioning", "list_versions", .autoAllow),
            ("davinci-resolve-pro/timeline_versioning", "diff_versions", .autoAllow),
            ("davinci-resolve-pro/timeline_versioning", "diff_timelines", .autoAllow),
            ("davinci-resolve-pro/timeline_versioning", "get_history", .autoAllow),
            ("davinci-resolve-pro/timeline_versioning", "rollback", .requireApproval),
            ("davinci-resolve-pro/timeline_versioning", "prune", .requireApproval),
            ("davinci-resolve-pro/timeline_versioning", "registry", .autoAllow),
            ("davinci-resolve-pro/timeline_versioning", "media_pool_changes", .autoAllow),
            // edit_engine
            ("davinci-resolve-pro/edit_engine", "list_plans", .autoAllow),
            ("davinci-resolve-pro/edit_engine", "get_plan", .autoAllow),
            ("davinci-resolve-pro/edit_engine", "plan_selects", .requireApproval),
            ("davinci-resolve-pro/edit_engine", "plan_tighten", .requireApproval),
            ("davinci-resolve-pro/edit_engine", "plan_swap", .requireApproval),
            ("davinci-resolve-pro/edit_engine", "execute_selects", .requireApproval),
            ("davinci-resolve-pro/edit_engine", "execute_tighten", .requireApproval),
            ("davinci-resolve-pro/edit_engine", "execute_swap", .requireApproval),
            // timeline
            ("davinci-resolve-pro/timeline", "action_help", .autoAllow),
            ("davinci-resolve-pro/timeline", "list", .autoAllow),
            ("davinci-resolve-pro/timeline", "set_current", .requireApproval),
            ("davinci-resolve-pro/timeline", "edit_kernel_capabilities", .autoAllow),
            ("davinci-resolve-pro/timeline", "conform_capabilities", .autoAllow),
            ("davinci-resolve-pro/timeline", "audio_capabilities", .autoAllow),
            ("davinci-resolve-pro/timeline", "import_timeline_checked", .requireApproval),
            ("davinci-resolve-pro/timeline", "import_from_drp", .requireApproval),
            ("davinci-resolve-pro/timeline", "safe_auto_sync_audio", .requireApproval),
            ("davinci-resolve-pro/timeline", "transcription_capabilities", .autoAllow),
            ("davinci-resolve-pro/timeline", "compare_timelines", .autoAllow),
            ("davinci-resolve-pro/timeline", "clip_where", .autoAllow),
            ("davinci-resolve-pro/timeline", "get_current", .autoAllow),
            ("davinci-resolve-pro/timeline", "get_name", .autoAllow),
            ("davinci-resolve-pro/timeline", "set_name", .requireApproval),
            ("davinci-resolve-pro/timeline", "get_start_frame", .autoAllow),
            ("davinci-resolve-pro/timeline", "get_end_frame", .autoAllow),
            ("davinci-resolve-pro/timeline", "get_start_timecode", .autoAllow),
            ("davinci-resolve-pro/timeline", "set_start_timecode", .requireApproval),
            ("davinci-resolve-pro/timeline", "get_track_count", .autoAllow),
            ("davinci-resolve-pro/timeline", "add_track", .requireApproval),
            ("davinci-resolve-pro/timeline", "delete_track", .requireApproval),
            ("davinci-resolve-pro/timeline", "get_track_sub_type", .autoAllow),
            ("davinci-resolve-pro/timeline", "set_track_enable", .requireApproval),
            ("davinci-resolve-pro/timeline", "get_track_enabled", .autoAllow),
            ("davinci-resolve-pro/timeline", "set_track_lock", .requireApproval),
            ("davinci-resolve-pro/timeline", "get_track_locked", .autoAllow),
            ("davinci-resolve-pro/timeline", "get_track_name", .autoAllow),
            ("davinci-resolve-pro/timeline", "set_track_name", .requireApproval),
            ("davinci-resolve-pro/timeline", "get_items", .autoAllow),
            ("davinci-resolve-pro/timeline", "delete_clips", .requireApproval),
            ("davinci-resolve-pro/timeline", "set_clips_linked", .requireApproval),
            ("davinci-resolve-pro/timeline", "duplicate", .requireApproval),
            ("davinci-resolve-pro/timeline", "duplicate_clips", .requireApproval),
            ("davinci-resolve-pro/timeline", "copy_clips", .requireApproval),
            ("davinci-resolve-pro/timeline", "move_clips", .requireApproval),
            ("davinci-resolve-pro/timeline", "copy_range", .requireApproval),
            ("davinci-resolve-pro/timeline", "duplicate_range", .requireApproval),
            ("davinci-resolve-pro/timeline", "overwrite_range", .requireApproval),
            ("davinci-resolve-pro/timeline", "lift_range", .requireApproval),
            ("davinci-resolve-pro/timeline", "story_spine_report", .autoAllow),
            ("davinci-resolve-pro/timeline", "create_variant_from_ranges", .requireApproval),
            ("davinci-resolve-pro/timeline", "bulk_set_item_properties", .requireApproval),
            ("davinci-resolve-pro/timeline", "apply_look_to_items", .requireApproval),
            ("davinci-resolve-pro/timeline", "thumbnail_contact_sheet", .requireApproval),
            ("davinci-resolve-pro/timeline", "marker_thumbnail_review", .requireApproval),
            ("davinci-resolve-pro/timeline", "candidate_review_capture", .requireApproval),
            ("davinci-resolve-pro/timeline", "candidate_review_apply_repairs", .requireApproval),
            ("davinci-resolve-pro/timeline", "phase18a_picture_capture", .requireApproval),
            ("davinci-resolve-pro/timeline", "phase18a_apply_picture_repairs", .requireApproval),
            ("davinci-resolve-pro/timeline", "phase18b1_review_capture", .requireApproval),
            ("davinci-resolve-pro/timeline", "phase18b2_prepare_grade_review", .requireApproval),
            ("davinci-resolve-pro/timeline", "phase18b2_capture_grade_review", .requireApproval),
            ("davinci-resolve-pro/timeline", "probe_edit_kernel_item", .autoAllow),
            ("davinci-resolve-pro/timeline", "title_property_scan", .autoAllow),
            ("davinci-resolve-pro/timeline", "set_title_text", .requireApproval),
            ("davinci-resolve-pro/timeline", "bulk_set_title_text", .requireApproval),
            ("davinci-resolve-pro/timeline", "create_compound_clip", .requireApproval),
            ("davinci-resolve-pro/timeline", "create_fusion_clip", .requireApproval),
            ("davinci-resolve-pro/timeline", "import_into_timeline", .requireApproval),
            ("davinci-resolve-pro/timeline", "export", .requireApproval),
            ("davinci-resolve-pro/timeline", "get_setting", .autoAllow),
            ("davinci-resolve-pro/timeline", "set_setting", .requireApproval),
            ("davinci-resolve-pro/timeline", "insert_generator", .requireApproval),
            ("davinci-resolve-pro/timeline", "insert_fusion_generator", .requireApproval),
            ("davinci-resolve-pro/timeline", "insert_fusion_composition", .requireApproval),
            ("davinci-resolve-pro/timeline", "insert_ofx_generator", .requireApproval),
            ("davinci-resolve-pro/timeline", "insert_title", .requireApproval),
            ("davinci-resolve-pro/timeline", "insert_fusion_title", .requireApproval),
            ("davinci-resolve-pro/timeline", "get_unique_id", .autoAllow),
            ("davinci-resolve-pro/timeline", "get_node_graph", .autoAllow),
            ("davinci-resolve-pro/timeline", "get_media_pool_item", .autoAllow),
            ("davinci-resolve-pro/timeline", "get_transcript", .autoAllow),
            ("davinci-resolve-pro/timeline", "propose_cuts", .autoAllow),
            ("davinci-resolve-pro/timeline", "apply_cuts", .requireApproval),
            ("davinci-resolve-pro/timeline", "get_mark_in_out", .autoAllow),
            ("davinci-resolve-pro/timeline", "set_mark_in_out", .requireApproval),
            ("davinci-resolve-pro/timeline", "clear_mark_in_out", .requireApproval),
            ("davinci-resolve-pro/timeline", "convert_to_stereo", .requireApproval),
            ("davinci-resolve-pro/timeline", "get_items_in_track", .autoAllow),
            ("davinci-resolve-pro/timeline", "get_voice_isolation_state", .autoAllow),
            ("davinci-resolve-pro/timeline", "set_voice_isolation_state", .requireApproval),
            ("davinci-resolve-pro/timeline", "extract_source_frame_ranges", .autoAllow),
            ("davinci-resolve-pro/timeline", "probe_timeline_structure", .autoAllow),
            ("davinci-resolve-pro/timeline", "detect_gaps_overlaps", .autoAllow),
            ("davinci-resolve-pro/timeline", "source_range_report", .autoAllow),
            ("davinci-resolve-pro/timeline", "export_timeline_checked", .requireApproval),
            ("davinci-resolve-pro/timeline", "probe_interchange_roundtrip", .requireApproval),
            ("davinci-resolve-pro/timeline", "detect_missing_media", .autoAllow),
            ("davinci-resolve-pro/timeline", "build_relink_plan", .autoAllow),
            ("davinci-resolve-pro/timeline", "conform_boundary_report", .autoAllow),
            ("davinci-resolve-pro/timeline", "probe_audio_item", .autoAllow),
            ("davinci-resolve-pro/timeline", "probe_audio_track", .autoAllow),
            ("davinci-resolve-pro/timeline", "safe_set_audio_properties", .requireApproval),
            ("davinci-resolve-pro/timeline", "audio_mix_capability_report", .autoAllow),
            ("davinci-resolve-pro/timeline", "voice_isolation_capabilities", .autoAllow),
            ("davinci-resolve-pro/timeline", "audio_mapping_report", .autoAllow),
            ("davinci-resolve-pro/timeline", "subtitle_generation_probe", .autoAllow),
            ("davinci-resolve-pro/timeline", "fairlight_boundary_report", .autoAllow),
            // timeline_markers
            ("davinci-resolve-pro/timeline_markers", "add", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "get_all", .autoAllow),
            ("davinci-resolve-pro/timeline_markers", "get_by_custom_data", .autoAllow),
            ("davinci-resolve-pro/timeline_markers", "update_custom_data", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "get_custom_data", .autoAllow),
            ("davinci-resolve-pro/timeline_markers", "delete_by_color", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "delete_at_frame", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "delete_by_custom_data", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "get_current_timecode", .autoAllow),
            ("davinci-resolve-pro/timeline_markers", "set_current_timecode", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "get_current_video_item", .autoAllow),
            ("davinci-resolve-pro/timeline_markers", "get_thumbnail", .autoAllow),
            ("davinci-resolve-pro/timeline_markers", "get_thumbnail_image", .autoAllow),
            ("davinci-resolve-pro/timeline_markers", "annotation_capabilities", .autoAllow),
            ("davinci-resolve-pro/timeline_markers", "probe_annotations", .autoAllow),
            ("davinci-resolve-pro/timeline_markers", "normalize_marker_payload", .autoAllow),
            ("davinci-resolve-pro/timeline_markers", "copy_annotations", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "move_annotations", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "sync_marker_custom_data", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "clear_annotations_by_scope", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "export_review_report", .requireApproval),
            ("davinci-resolve-pro/timeline_markers", "annotation_boundary_report", .autoAllow),
            // timeline_ai
            ("davinci-resolve-pro/timeline_ai", "create_subtitles", .requireApproval),
            ("davinci-resolve-pro/timeline_ai", "detect_scene_cuts", .requireApproval),
            ("davinci-resolve-pro/timeline_ai", "analyze_dolby_vision", .requireApproval),
            ("davinci-resolve-pro/timeline_ai", "grab_still", .requireApproval),
            ("davinci-resolve-pro/timeline_ai", "grab_all_stills", .requireApproval),
            // timeline_item
            ("davinci-resolve-pro/timeline_item", "get_name", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_property", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "set_property", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "get_duration", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_start", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_end", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_source_start_frame", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_source_end_frame", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_source_start_time", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_source_end_time", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_left_offset", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_right_offset", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "set_clip_enabled", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "get_clip_enabled", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "update_sidecar", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "get_unique_id", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_media_pool_item", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_stereo_convergence", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_stereo_left_window", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_stereo_right_window", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_linked_items", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_track_type_and_index", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "get_source_audio_mapping", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "load_burnin_preset", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "set_name", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "get_voice_isolation_state", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "set_voice_isolation_state", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "get_retime", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "set_retime", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "get_transform", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "set_transform", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "get_crop", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "set_crop", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "get_composite", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "set_composite", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "get_audio", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "set_audio", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "get_keyframes", .autoAllow),
            ("davinci-resolve-pro/timeline_item", "add_keyframe", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "modify_keyframe", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "delete_keyframe", .requireApproval),
            ("davinci-resolve-pro/timeline_item", "set_keyframe_interpolation", .requireApproval),
            // timeline_item_markers
            ("davinci-resolve-pro/timeline_item_markers", "add", .requireApproval),
            ("davinci-resolve-pro/timeline_item_markers", "get_all", .autoAllow),
            ("davinci-resolve-pro/timeline_item_markers", "get_by_custom_data", .autoAllow),
            ("davinci-resolve-pro/timeline_item_markers", "update_custom_data", .requireApproval),
            ("davinci-resolve-pro/timeline_item_markers", "get_custom_data", .autoAllow),
            ("davinci-resolve-pro/timeline_item_markers", "delete_by_color", .requireApproval),
            ("davinci-resolve-pro/timeline_item_markers", "delete_at_frame", .requireApproval),
            ("davinci-resolve-pro/timeline_item_markers", "delete_by_custom_data", .requireApproval),
            ("davinci-resolve-pro/timeline_item_markers", "add_flag", .requireApproval),
            ("davinci-resolve-pro/timeline_item_markers", "get_flags", .autoAllow),
            ("davinci-resolve-pro/timeline_item_markers", "clear_flags", .requireApproval),
            ("davinci-resolve-pro/timeline_item_markers", "get_clip_color", .autoAllow),
            ("davinci-resolve-pro/timeline_item_markers", "set_clip_color", .requireApproval),
            ("davinci-resolve-pro/timeline_item_markers", "clear_clip_color", .requireApproval),
            // timeline_item_fusion
            ("davinci-resolve-pro/timeline_item_fusion", "add_comp", .requireApproval),
            ("davinci-resolve-pro/timeline_item_fusion", "get_comp_count", .autoAllow),
            ("davinci-resolve-pro/timeline_item_fusion", "get_comp_names", .autoAllow),
            ("davinci-resolve-pro/timeline_item_fusion", "get_comp_by_name", .autoAllow),
            ("davinci-resolve-pro/timeline_item_fusion", "get_comp_by_index", .autoAllow),
            ("davinci-resolve-pro/timeline_item_fusion", "export_comp", .requireApproval),
            ("davinci-resolve-pro/timeline_item_fusion", "import_comp", .requireApproval),
            ("davinci-resolve-pro/timeline_item_fusion", "delete_comp", .requireApproval),
            ("davinci-resolve-pro/timeline_item_fusion", "load_comp", .requireApproval),
            ("davinci-resolve-pro/timeline_item_fusion", "rename_comp", .requireApproval),
            ("davinci-resolve-pro/timeline_item_fusion", "get_cache_enabled", .autoAllow),
            ("davinci-resolve-pro/timeline_item_fusion", "set_cache", .requireApproval),
            // timeline_item_color
            ("davinci-resolve-pro/timeline_item_color", "action_help", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "grade_capabilities", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "grade_evidence_base", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "bulk_match_to_hero", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "propose_grade", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "probe_grade_item", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "probe_node_graph", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "safe_set_cdl", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "safe_copy_grade", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "safe_apply_drx", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "safe_export_lut", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "grade_version_snapshot", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "grade_version_restore", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "color_group_capabilities", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "gallery_capabilities", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "grade_boundary_report", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "set_cdl", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "copy_grades", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "add_version", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "get_current_version", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "get_version_names", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "load_version", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "rename_version", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "delete_version", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "get_node_graph", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "get_color_group", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "assign_color_group", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "remove_from_color_group", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "export_lut", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "get_color_cache", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "set_color_cache", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "get_fusion_cache", .autoAllow),
            ("davinci-resolve-pro/timeline_item_color", "set_fusion_cache", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "reset_all_node_colors", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "stabilize", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "smart_reframe", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "create_magic_mask", .requireApproval),
            ("davinci-resolve-pro/timeline_item_color", "regenerate_magic_mask", .requireApproval),
            // timeline_item_takes
            ("davinci-resolve-pro/timeline_item_takes", "add", .requireApproval),
            ("davinci-resolve-pro/timeline_item_takes", "get_count", .autoAllow),
            ("davinci-resolve-pro/timeline_item_takes", "get_selected_index", .autoAllow),
            ("davinci-resolve-pro/timeline_item_takes", "get_by_index", .autoAllow),
            ("davinci-resolve-pro/timeline_item_takes", "select", .requireApproval),
            ("davinci-resolve-pro/timeline_item_takes", "delete", .requireApproval),
            ("davinci-resolve-pro/timeline_item_takes", "finalize", .requireApproval),
            // gallery
            ("davinci-resolve-pro/gallery", "get_album_name", .autoAllow),
            ("davinci-resolve-pro/gallery", "set_album_name", .requireApproval),
            ("davinci-resolve-pro/gallery", "get_current_album", .autoAllow),
            ("davinci-resolve-pro/gallery", "set_current_album", .requireApproval),
            ("davinci-resolve-pro/gallery", "get_still_albums", .autoAllow),
            ("davinci-resolve-pro/gallery", "get_power_grade_albums", .autoAllow),
            ("davinci-resolve-pro/gallery", "create_still_album", .requireApproval),
            ("davinci-resolve-pro/gallery", "create_power_grade_album", .requireApproval),
            // gallery_stills
            ("davinci-resolve-pro/gallery_stills", "get_stills", .autoAllow),
            ("davinci-resolve-pro/gallery_stills", "get_label", .autoAllow),
            ("davinci-resolve-pro/gallery_stills", "set_label", .requireApproval),
            ("davinci-resolve-pro/gallery_stills", "import_stills", .requireApproval),
            ("davinci-resolve-pro/gallery_stills", "export_stills", .requireApproval),
            ("davinci-resolve-pro/gallery_stills", "grab_and_export", .requireApproval),
            ("davinci-resolve-pro/gallery_stills", "delete_stills", .requireApproval),
            // graph
            ("davinci-resolve-pro/graph", "action_help", .autoAllow),
            ("davinci-resolve-pro/graph", "get_num_nodes", .autoAllow),
            ("davinci-resolve-pro/graph", "get_lut", .autoAllow),
            ("davinci-resolve-pro/graph", "set_lut", .requireApproval),
            ("davinci-resolve-pro/graph", "get_node_cache", .autoAllow),
            ("davinci-resolve-pro/graph", "set_node_cache", .requireApproval),
            ("davinci-resolve-pro/graph", "get_node_label", .autoAllow),
            ("davinci-resolve-pro/graph", "get_tools_in_node", .autoAllow),
            ("davinci-resolve-pro/graph", "set_node_enabled", .requireApproval),
            ("davinci-resolve-pro/graph", "apply_grade_from_drx", .requireApproval),
            ("davinci-resolve-pro/graph", "apply_arri_cdl_lut", .requireApproval),
            ("davinci-resolve-pro/graph", "reset_all_grades", .requireApproval),
            // color_group
            ("davinci-resolve-pro/color_group", "list", .autoAllow),
            ("davinci-resolve-pro/color_group", "get_name", .autoAllow),
            ("davinci-resolve-pro/color_group", "set_name", .requireApproval),
            ("davinci-resolve-pro/color_group", "get_clips", .autoAllow),
            ("davinci-resolve-pro/color_group", "get_pre_clip_graph", .autoAllow),
            ("davinci-resolve-pro/color_group", "get_post_clip_graph", .autoAllow),
            // fusion_comp
            ("davinci-resolve-pro/fusion_comp", "bulk_set_inputs", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "bulk_set_expressions", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "group_settings_splice_inputs", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "group_settings_export", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "group_settings_load", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "probe_group_published_inputs", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "fusion_graph_capabilities", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "probe_fusion_comp", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "probe_fusion_tool", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "safe_add_tool", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "safe_set_inputs", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "safe_connect_tools", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "fusion_boundary_report", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "add_fusion_mask", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "set_text_plus", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "get_text_plus", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "add_tool", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "delete_tool", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "get_tool_list", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "find_tool", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "connect", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "disconnect", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "get_inputs", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "get_outputs", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "set_input", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "get_input", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "set_attrs", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "get_attrs", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "add_keyframe", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "get_keyframes", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "delete_keyframe", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "get_comp_info", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "set_frame_range", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "get_frame_range", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "render", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "start_undo", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "end_undo", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "get_position", .autoAllow),
            ("davinci-resolve-pro/fusion_comp", "set_position", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "copy_tool", .requireApproval),
            ("davinci-resolve-pro/fusion_comp", "auto_arrange", .requireApproval),
            // fuse_plugin / dctl
            ("davinci-resolve-pro/fuse_plugin", "path", .autoAllow),
            ("davinci-resolve-pro/fuse_plugin", "list_templates", .autoAllow),
            ("davinci-resolve-pro/fuse_plugin", "list", .autoAllow),
            ("davinci-resolve-pro/fuse_plugin", "install", .requireApproval),
            ("davinci-resolve-pro/fuse_plugin", "remove", .requireApproval),
            ("davinci-resolve-pro/fuse_plugin", "read", .autoAllow),
            ("davinci-resolve-pro/fuse_plugin", "validate", .autoAllow),
            ("davinci-resolve-pro/fuse_plugin", "template", .requireApproval),
            ("davinci-resolve-pro/dctl", "path", .autoAllow),
            ("davinci-resolve-pro/dctl", "list_templates", .autoAllow),
            ("davinci-resolve-pro/dctl", "list", .autoAllow),
            ("davinci-resolve-pro/dctl", "install", .requireApproval),
            ("davinci-resolve-pro/dctl", "remove", .requireApproval),
            ("davinci-resolve-pro/dctl", "read", .autoAllow),
            ("davinci-resolve-pro/dctl", "validate", .autoAllow),
            ("davinci-resolve-pro/dctl", "template", .requireApproval),
            // script_plugin
            ("davinci-resolve-pro/script_plugin", "extension_capabilities", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "probe_fuse_lifecycle", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "probe_dctl_lifecycle", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "probe_script_lifecycle", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "safe_install_extension", .requireApproval),
            ("davinci-resolve-pro/script_plugin", "safe_remove_extension", .requireApproval),
            ("davinci-resolve-pro/script_plugin", "refresh_or_restart_required", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "extension_boundary_report", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "categories", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "list_templates", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "path", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "list", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "install", .requireApproval),
            ("davinci-resolve-pro/script_plugin", "remove", .requireApproval),
            ("davinci-resolve-pro/script_plugin", "read", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "validate", .autoAllow),
            ("davinci-resolve-pro/script_plugin", "template", .requireApproval),
            ("davinci-resolve-pro/script_plugin", "execute", .requireApproval),
            ("davinci-resolve-pro/script_plugin", "run_inline", .requireApproval),
            // ---- davinci-resolve-advanced ----
            ("davinci-resolve-advanced/capabilities", "get", .autoAllow),
            ("davinci-resolve-advanced/project_read", "introspect", .autoAllow),
            ("davinci-resolve-advanced/project_read", "timeline_clips", .autoAllow),
            ("davinci-resolve-advanced/project_read", "tables", .autoAllow),
            ("davinci-resolve-advanced/project_read", "report", .autoAllow),
            ("davinci-resolve-advanced/project_read", "audit", .autoAllow),
            ("davinci-resolve-advanced/project_read", "query", .autoAllow),
            ("davinci-resolve-advanced/project_read", "diff", .autoAllow),
            ("davinci-resolve-advanced/audio_plan", "list_templates", .autoAllow),
            ("davinci-resolve-advanced/audio_plan", "select_template", .autoAllow),
            ("davinci-resolve-advanced/audio_plan", "track_plan", .autoAllow),
            ("davinci-resolve-advanced/audio_plan", "analyze_coverage", .autoAllow),
            ("davinci-resolve-advanced/audio_plan", "check_loudness", .autoAllow),
            ("davinci-resolve-advanced/provenance", "gallery_lineage", .autoAllow),
            ("davinci-resolve-advanced/provenance", "grade_provenance", .autoAllow),
            ("davinci-resolve-advanced/provenance", "cdl_export", .autoAllow),
            ("davinci-resolve-advanced/provenance", "cdl_diff", .autoAllow),
            ("davinci-resolve-advanced/provenance", "revision_tracking", .autoAllow),
            ("davinci-resolve-advanced/provenance", "episode_report", .autoAllow),
            ("davinci-resolve-advanced/conform", "parse_geometry", .autoAllow),
            ("davinci-resolve-advanced/conform", "oracle_derive", .autoAllow),
            ("davinci-resolve-advanced/conform", "list_targets", .autoAllow),
            ("davinci-resolve-advanced/conform", "repair_ladder", .autoAllow),
            ("davinci-resolve-advanced/conform", "build_manifest", .autoAllow),
            ("davinci-resolve-advanced/conform", "report", .autoAllow),
            ("davinci-resolve-advanced/conform", "analyze_media", .autoAllow),
            ("davinci-resolve-advanced/conform", "relink_scalefix", .requireApproval),
            ("davinci-resolve-advanced/conform", "verify", .autoAllow),
            ("davinci-resolve-advanced/conform", "fix_reverse_clip", .requireApproval),
            ("davinci-resolve-advanced/conform", "snapshot", .requireApproval),
            ("davinci-resolve-advanced/conform", "qc", .requireApproval),
            ("davinci-resolve-advanced/deliverable", "deliverable_qc", .autoAllow),
            ("davinci-resolve-advanced/deliverable", "loudness_qc", .autoAllow),
            ("davinci-resolve-advanced/deliverable", "reframe_blanking_check", .autoAllow),
            ("davinci-resolve-advanced/deliverable", "conform_completeness", .autoAllow),
            ("davinci-resolve-advanced/deliverable", "re_delivery_diff", .autoAllow),
            ("davinci-resolve-advanced/deliverable", "render_manifest", .autoAllow),
            ("davinci-resolve-advanced/deliverable", "expand_deliverable", .autoAllow),
            ("davinci-resolve-advanced/drp", "create_empty_project", .requireApproval),
            ("davinci-resolve-advanced/drp", "assemble_timeline", .requireApproval),
            ("davinci-resolve-advanced/drp", "add_media_clip", .requireApproval),
            ("davinci-resolve-advanced/drp", "place_fusion_title", .requireApproval),
            ("davinci-resolve-advanced/drp", "place_generator", .requireApproval),
            ("davinci-resolve-advanced/drp", "place_transition", .requireApproval),
            ("davinci-resolve-advanced/drp", "move_clip", .requireApproval),
            ("davinci-resolve-advanced/drp", "delete_clip", .requireApproval),
            ("davinci-resolve-advanced/drp", "trim_clip", .requireApproval),
            ("davinci-resolve-advanced/drp", "trim_clip_head", .requireApproval),
            ("davinci-resolve-advanced/drp", "split_clip", .requireApproval),
            ("davinci-resolve-advanced/drp", "ripple_timeline", .requireApproval),
            ("davinci-resolve-advanced/drp", "relink_media", .requireApproval),
            ("davinci-resolve-advanced/drp", "repoint_media", .requireApproval),
            ("davinci-resolve-advanced/drp", "inject_grades", .requireApproval),
            ("davinci-resolve-advanced/drp", "diff", .autoAllow),
            ("davinci-resolve-advanced/drp", "extract_lut_refs", .autoAllow),
            ("davinci-resolve-advanced/drp", "extract_node_graphs", .autoAllow),
            ("davinci-resolve-advanced/drp", "extract_group_grades", .autoAllow),
            ("davinci-resolve-advanced/drt", "parse", .autoAllow),
            ("davinci-resolve-advanced/drt", "list_sequences", .autoAllow),
            ("davinci-resolve-advanced/drt", "author", .requireApproval),
            ("davinci-resolve-advanced/drt", "validate", .autoAllow),
            ("davinci-resolve-advanced/drt", "inject_into_drp", .requireApproval),
            ("davinci-resolve-advanced/drt", "extract_from_drp", .requireApproval),
            ("davinci-resolve-advanced/drt", "downgrade", .requireApproval),
            ("davinci-resolve-advanced/drx", "parse", .autoAllow),
            ("davinci-resolve-advanced/drx", "generate", .requireApproval),
            ("davinci-resolve-advanced/drx", "generate_from_request", .requireApproval),
            ("davinci-resolve-advanced/drx", "generate_multi_node", .requireApproval),
            ("davinci-resolve-advanced/drx", "export_cdl", .autoAllow),
            ("davinci-resolve-advanced/drx", "merge", .requireApproval),
            ("davinci-resolve-advanced/drx", "level_clips", .requireApproval),
            ("davinci-resolve-advanced/drx", "skin_match", .requireApproval),
            ("davinci-resolve-advanced/drx", "shot_match", .requireApproval),
            ("davinci-resolve-advanced/drx", "cdl_io", .requireApproval),
            ("davinci-resolve-advanced/drx", "white_balance_match", .requireApproval),
            ("davinci-resolve-advanced/drx", "grade_transfer", .requireApproval),
            ("davinci-resolve-advanced/drx", "relayout", .requireApproval),
            ("davinci-resolve-advanced/drx", "contrast_normalize", .requireApproval),
            ("davinci-resolve-advanced/drx", "lut_apply", .requireApproval),
            ("davinci-resolve-advanced/drx", "author_look", .requireApproval),
            ("davinci-resolve-advanced/drx", "carry_look", .requireApproval),
            ("davinci-resolve-advanced/drx", "tone_curve_transfer", .requireApproval),
            ("davinci-resolve-advanced/drx", "match_to_reference", .requireApproval),
            ("davinci-resolve-advanced/drx", "saturation_match", .requireApproval),
            ("davinci-resolve-advanced/drx", "black_balance", .requireApproval),
            ("davinci-resolve-advanced/drx", "scope_read", .autoAllow),
            ("davinci-resolve-advanced/drx", "verify_grade", .autoAllow),
            ("davinci-resolve-advanced/drx", "extract_frames", .requireApproval),
            ("davinci-resolve-advanced/drx", "intent_tags", .autoAllow),
            ("davinci-resolve-advanced/drx", "gamut_legal", .requireApproval),
            ("davinci-resolve-advanced/editorial", "parse_interchange", .autoAllow),
            ("davinci-resolve-advanced/editorial", "list_sequences", .autoAllow),
            ("davinci-resolve-advanced/editorial", "convert_to_interchange", .requireApproval),
            ("davinci-resolve-advanced/editorial", "turnover_changelist", .autoAllow),
            ("davinci-resolve-advanced/editorial", "conform_manifest", .autoAllow),
            ("davinci-resolve-advanced/editorial", "marker_roundtrip", .autoAllow),
            ("davinci-resolve-advanced/fairlight", "read_buses_from_blob", .autoAllow),
            ("davinci-resolve-advanced/fairlight", "read_buses_from_db", .autoAllow),
            ("davinci-resolve-advanced/fairlight", "expand_buses", .requireApproval),
            ("davinci-resolve-advanced/fairlight", "export_template", .autoAllow),
            ("davinci-resolve-advanced/fairlight", "import_template", .requireApproval),
            ("davinci-resolve-advanced/fairlight", "backup", .requireApproval),
            ("davinci-resolve-advanced/fairlight", "restore", .requireApproval),
            ("davinci-resolve-advanced/fusion", "generate", .requireApproval),
            ("davinci-resolve-advanced/fusion", "generate_from_template", .requireApproval),
            ("davinci-resolve-advanced/fusion", "list_templates", .autoAllow),
            ("davinci-resolve-advanced/fusion", "to_api_calls", .autoAllow),
            ("davinci-resolve-advanced/media", "ingest_verify", .autoAllow),
            ("davinci-resolve-advanced/media", "media_inventory", .autoAllow),
            ("davinci-resolve-advanced/media", "sync", .autoAllow),
            ("davinci-resolve-advanced/media", "relink_manifest", .autoAllow),
            ("davinci-resolve-advanced/media", "rename_plan", .autoAllow),
            ("davinci-resolve-advanced/media", "reel_normalize", .autoAllow),
            ("davinci-resolve-advanced/media", "project_hygiene", .autoAllow),
            ("davinci-resolve-advanced/media", "turnover_package", .autoAllow),
            ("davinci-resolve-advanced/offline_ref", "get", .autoAllow),
            ("davinci-resolve-advanced/offline_ref", "set", .requireApproval),
            ("davinci-resolve-advanced/offline_ref", "clear", .requireApproval),
            ("davinci-resolve-advanced/offline_ref", "list_in_project", .autoAllow),
            ("davinci-resolve-advanced/offline_ref", "link_in_project", .requireApproval),
            ("davinci-resolve-advanced/offline_ref", "unlink_in_project", .requireApproval),
            ("davinci-resolve-advanced/pipeline", "catalog", .autoAllow),
            ("davinci-resolve-advanced/pipeline", "compile", .requireApproval),
            ("davinci-resolve-advanced/pipeline", "list_entities", .autoAllow),
            ("davinci-resolve-advanced/pipeline", "get_entity", .autoAllow),
            ("davinci-resolve-advanced/pipeline", "ancestry", .autoAllow),
            ("davinci-resolve-advanced/pipeline", "plan", .requireApproval),
            ("davinci-resolve-advanced/pipeline", "execute_stage", .requireApproval),
            ("davinci-resolve-advanced/pipeline", "approve_gate", .requireApproval),
            ("davinci-resolve-advanced/pipeline", "mark_applied", .requireApproval),
            ("davinci-resolve-advanced/pipeline", "readback", .requireApproval),
            ("davinci-resolve-advanced/pipeline", "drift", .autoAllow),
            ("davinci-resolve-advanced/pipeline", "get_run", .autoAllow),
            ("davinci-resolve-advanced/pipeline", "list_runs", .autoAllow),
            ("davinci-resolve-advanced/pipeline", "provenance", .autoAllow),
            ("davinci-resolve-advanced/project_db", "list_folders", .autoAllow),
            ("davinci-resolve-advanced/project_db", "rename_folder", .requireApproval),
            ("davinci-resolve-advanced/project_db", "set_folder_color", .requireApproval),
            ("davinci-resolve-advanced/project_db", "list_clips", .autoAllow),
            ("davinci-resolve-advanced/project_db", "set_clip_marks", .requireApproval),
            ("davinci-resolve-advanced/project_db", "relayout_node_graphs", .requireApproval),
            ("davinci-resolve-advanced/audio", "split", .requireApproval),
            ("davinci-resolve-advanced/audio", "trim", .requireApproval),
            ("davinci-resolve-advanced/audio", "convert", .requireApproval),
            ("davinci-resolve-advanced/color_trace", "plan", .requireApproval),
        ]

    func testExplicitWhitelistCoversEveryKnownAction() throws {
        // 显式白名单：每个 (tool, action) 显式列出，断言分类结果。
        // 覆盖 readOnly 与 requireApproval 两侧；数量与 auditedActionCounts 锚点一致。
        let cases = Self.explicitWhitelist
        var grouped: [String: Set<String>] = [:]
        for (tableKey, action, _) in cases {
            grouped[tableKey, default: []].insert(action)
        }
        // 数量锚点：显式白名单必须覆盖 audit 数量的全部动作。
        for (tableKey, expectedCount) in ClaudeToolRiskPolicy.auditedActionCounts {
            if tableKey.hasPrefix("montage-engine") { continue }
            XCTAssertEqual(grouped[tableKey]?.count, expectedCount, "\(tableKey) 白名单覆盖数 != 审计锚点")
        }
        // 分类断言。
        for (tableKey, action, expected) in cases {
            let parts = tableKey.split(separator: "/")
            let server = String(parts[0]), tool = String(parts[1])
            let d = ClaudeToolRiskPolicy.classify(toolName: "mcp__\(server)__\(tool)",
                                                  action: action, params: nil)
            XCTAssertEqual(d.classification, expected, "\(tableKey)/\(action)")
            XCTAssertNotEqual(d.classification, .deny, "\(tableKey)/\(action)")
        }
    }
}
