//
// ClaudeToolRiskPolicy.swift
// MontageAgent
//
// D14 — Claude/Resolve 工具风险分类策略（closed-world、纯函数、可审计）。
//
// 唯一事实源（2026-08-06 逐动作核对）：
//   - .claude/montage-mcp.json、.claude/settings.local.json（server 名称与暴露面）
//   - vendor/davinci-resolve-mcp/src/server.py（davinci-resolve-pro，33 个复合工具）
//   - vendor/davinci-resolve-mcp/resolve-advanced/server/tools/*.mjs（davinci-resolve-advanced，18 个工具）
//   - scripts/montage_engine_mcp.py（montage-engine，26 个规划工具，EXPOSED_TOOLS）
//   - scripts/macos_app_bridge.py（RUN_ID_RE / ANALYSIS_ID_RE / 路径与时长校验契约）
//   - macos/MontageAgent/Sources/MontageAgent/MontageOrchestration.swift（profile 闭集与 runID 规则）
//
// 语义：
//   - autoAllow      只限已核实纯读、且无文件/数据库/Resolve 状态写入的动作。
//                    配乐搜索例外：只写固定工作区的候选提案缓存，不下载音频或修改制作任务。
//   - requireApproval 覆盖 Resolve 启动/open/set/duplicate/append/transform/crop/marker/
//                     color/audio/subtitle/render/export、任何文件产出，以及生产
//                     approval/revoke/checkpoint/handoff/import 等治理/执行。
//   - deny           覆盖未知工具、未知/缺 action、参数形状不合法、任意 shell/Bash、
//                     危险 permission mode、跨 workspace/路径不安全、无法证明纯读的动作。
//
// 关键规则：
//   - 规则表是闭集：表外任何 (tool, action) 一律 deny（新增 vendor 动作默认 deny）。
//   - mixed action 工具（resolve_control / media_analysis / pipeline / timeline_* …）
//     必须按 action 粒度分类，绝不整工具放行。
//   - “工具返回 success”绝不表示执行完成：requireApproval 的决策一律带
//     requiresExecutionVerification=true，执行完成必须以 gate/readback/canonical 校验为准。
//   - 本策略是纯函数：不调用 Resolve、不改数据库/素材/配置/打包，不做任何文件 I/O。
//     路径/symlink 检查是语法级（已知 macOS 别名根 + 遍历/壳字符/NUL/超长），
//     真正 inode 绑定由 bridge（macos_app_bridge.py）在运行时完成；决策带
//     requiresCanonicalBinding 标记，绝不声称路径已验证。协调器可注入
//     CanonicalPathResolver 完成 canonical 绑定后再做最终裁决。

import Foundation
import CoreFoundation

/// 风险分类结果。
public enum ClaudeToolRiskClass: String, Sendable, Equatable, CaseIterable {
    case autoAllow
    case requireApproval
    case deny
}

/// deny 的规范化原因（闭集）。
public enum ClaudeToolDenyReason: String, Sendable, Equatable, CaseIterable {
    case unknownTool
    case prefixSpoof
    case shellTool
    case fileSystemTool
    case missingAction
    case unexpectedAction
    case unknownAction
    case invalidParamsShape
    case conflictingAction
    case nulByte
    case controlCharacter
    case overlongValue
    case nonFiniteNumber
    case unsafePath
    case pathTraversal
    case symlinkSuspicious
    case nonAbsolutePath
    case schemePath
    case unsafeSQL
    case dangerousPermissionMode
    case invalidRunID
    case invalidAnalysisID
    case invalidProfile
    case invalidMode
    case invalidDuration
    case invalidLimit
    case invalidTopK
    case invalidSHA
    case invalidHex
    case unexpectedParamKey
    case missingRequiredParam
    case invalidInventoryPair
}

/// 一次工具调用的完整风险决策（纯值类型，可安全跨 actor/线程）。
public struct ClaudeToolRiskDecision: Sendable, Equatable {
    /// 分类：autoAllow / requireApproval / deny。
    public let classification: ClaudeToolRiskClass
    /// 规范化 server 名：davinci-resolve-pro / davinci-resolve-advanced / montage-engine。
    public let server: String?
    /// 规范化工具名（去掉 mcp__<server>__ 前缀后的裸名）。
    public let toolName: String
    /// 规范化 action（无 action 的单一用途工具为 nil）。
    public let action: String?
    /// 规范化 target：run:<runID> / path:<参数名> / profile:<值>；绝不包含大输入或 secret 值。
    public let target: String?
    /// 规范化风险摘要：tool/action/target，不泄露大输入/secret。
    public let summary: String
    /// 命中的规则表键，如 "davinci-resolve-pro/timeline_item/set_transform"。
    public let rule: String
    /// 是否必须绑定既有 run（run_id 校验）。
    public let requiresRunBinding: Bool
    /// 是否必须处于精确 gate（phase17/18a/18b/delivery 的 exact gate）。
    public let requiresGateBinding: Bool
    /// requireApproval 的动作必须执行后校验（success 结果≠执行完成）。
    public let requiresExecutionVerification: Bool
    /// 决策涉及路径参数且未注入 canonical resolver 时为 true：真实 inode/symlink
    /// 绑定必须由运行时完成后方可视为路径安全；决策本身绝不声称已验证路径。
    public let requiresCanonicalBinding: Bool
    /// deny 的规范化原因；非 deny 为 nil。
    public let denyReason: ClaudeToolDenyReason?
}

/// 注入式 canonical path resolver（测试 seam）。协调器可注入基于
/// `URL.resolvingSymlinksInPath()` 等可信实现的封装；策略自身绝不读取真实文件。
/// 返回 nil 表示无法建立 canonical 绑定（视为不安全）。
public typealias CanonicalPathResolver = @Sendable (String) -> String?

/// D14 策略：闭集规则表 + 纯函数 classify。
public enum ClaudeToolRiskPolicy {

    // MARK: - 公开审计锚点

    /// 规则表核对日期（vendor schema 审计日期）。
    public static let auditSourceDate = "2026-08-06"
    /// 各 server/tool 的已核实 action 数（防止表漂移；测试断言）。
    public static let auditedActionCounts: [String: Int] = [
        // davinci-resolve-pro（vendor/davinci-resolve-mcp/src/server.py）
        "davinci-resolve-pro/setup": 12,
        "davinci-resolve-pro/resolve_control": 22,
        "davinci-resolve-pro/layout_presets": 6,
        "davinci-resolve-pro/render_presets": 6,
        "davinci-resolve-pro/project_manager": 30,
        "davinci-resolve-pro/project_manager_folders": 7,
        "davinci-resolve-pro/project_manager_cloud": 4,
        "davinci-resolve-pro/project_manager_database": 3,
        "davinci-resolve-pro/project_settings": 18,
        "davinci-resolve-pro/render": 34,
        "davinci-resolve-pro/media_storage": 7,
        "davinci-resolve-pro/media_pool": 48,
        "davinci-resolve-pro/folder": 13,
        "davinci-resolve-pro/media_pool_item": 33,
        "davinci-resolve-pro/media_pool_item_markers": 15,
        "davinci-resolve-pro/media_analysis": 62,
        "davinci-resolve-pro/timeline_versioning": 12,
        "davinci-resolve-pro/edit_engine": 8,
        "davinci-resolve-pro/timeline": 99,
        "davinci-resolve-pro/timeline_markers": 22,
        "davinci-resolve-pro/timeline_ai": 5,
        "davinci-resolve-pro/timeline_item": 42,
        "davinci-resolve-pro/timeline_item_markers": 14,
        "davinci-resolve-pro/timeline_item_fusion": 12,
        "davinci-resolve-pro/timeline_item_color": 38,
        "davinci-resolve-pro/timeline_item_takes": 7,
        "davinci-resolve-pro/gallery": 8,
        "davinci-resolve-pro/gallery_stills": 7,
        "davinci-resolve-pro/graph": 12,
        "davinci-resolve-pro/color_group": 6,
        "davinci-resolve-pro/fusion_comp": 41,
        "davinci-resolve-pro/fuse_plugin": 8,
        "davinci-resolve-pro/dctl": 8,
        "davinci-resolve-pro/script_plugin": 19,
        // davinci-resolve-advanced（resolve-advanced/server/tools/*.mjs）
        "davinci-resolve-advanced/capabilities": 1,
        "davinci-resolve-advanced/project_read": 7,
        "davinci-resolve-advanced/audio_plan": 5,
        "davinci-resolve-advanced/provenance": 6,
        "davinci-resolve-advanced/conform": 12,
        "davinci-resolve-advanced/deliverable": 7,
        "davinci-resolve-advanced/drp": 19,
        "davinci-resolve-advanced/drt": 7,
        "davinci-resolve-advanced/drx": 26,
        "davinci-resolve-advanced/editorial": 6,
        "davinci-resolve-advanced/fairlight": 7,
        "davinci-resolve-advanced/fusion": 4,
        "davinci-resolve-advanced/media": 8,
        "davinci-resolve-advanced/offline_ref": 6,
        "davinci-resolve-advanced/pipeline": 14,
        "davinci-resolve-advanced/project_db": 6,
        "davinci-resolve-advanced/audio": 3,
        "davinci-resolve-advanced/color_trace": 1,
        // montage-engine（scripts/montage_engine_mcp.py EXPOSED_TOOLS）
        "montage-engine/montage_capabilities": 1,
        "montage-engine/montage_read_openmontage_guidance": 1,
        "montage-engine/montage_list_music_library": 1,
        "montage-engine/montage_search_music": 1,
        "montage-engine/montage_list_runs": 1,
        "montage-engine/montage_inspect_run": 1,
        "montage-engine/montage_inspect_retrieval_v2_delivery": 1,
        "montage-engine/montage_search_retrieval_v2": 1,
        "montage-engine/montage_search_local_semantic_index": 1,
        "montage-engine/montage_create_idea_run": 1,
        "montage-engine/montage_list_discover_directions": 1,
        "montage-engine/montage_create_discover_run": 1,
        "montage-engine/montage_analyze_reference_video": 1,
        "montage-engine/montage_prepare_reference_vision_job": 1,
        "montage-engine/montage_commit_reference_frame_review": 1,
        "montage-engine/montage_create_reference_run": 1,
        "montage-engine/montage_preview_candidate_review_plan": 1,
        "montage-engine/montage_preview_windows_evidence_review": 1,
        "montage-engine/montage_review_windows_evidence_disputes": 1,
        "montage-engine/montage_confirm_windows_evidence": 1,
        "montage-engine/montage_prepare_direct_v2_edit": 1,
        "montage-engine/montage_execute_direct_v2_edit": 1,
        "montage-engine/montage_prepare_openmontage_edit": 1,
        "montage-engine/montage_execute_openmontage_edit": 1,
        "montage-engine/montage_prepare_openmontage_style": 1,
        "montage-engine/montage_inspect_openmontage_source_color": 1,
        "montage-engine/montage_prepare_openmontage_source_color": 1,
        "montage-engine/montage_execute_openmontage_source_color": 1,
        "montage-engine/montage_execute_openmontage_style": 1,
        "montage-engine/montage_inspect_openmontage_picture": 1,
        "montage-engine/montage_create_openmontage_capture_continuation": 1,
        "montage-engine/montage_prepare_openmontage_music": 1,
        "montage-engine/montage_apply_openmontage_music": 1,
        "montage-engine/montage_reinspect_openmontage_music": 1,
        "montage-engine/montage_reconcile_openmontage_music": 1,
        "montage-engine/montage_reconcile_openmontage_delivery_settings": 1,
        "montage-engine/montage_reconcile_openmontage_completed_delivery": 1,
        "montage-engine/montage_reconcile_openmontage_delivery_start": 1,
        "montage-engine/montage_render_openmontage_final": 1,
        "montage-engine/montage_reinspect_openmontage_final": 1,
        "montage-engine/montage_build_candidate_review_bootstrap_handoff": 1,
        "montage-engine/montage_preview_phase17_review": 1,
        "montage-engine/montage_attach_phase17_review": 1,
        "montage-engine/montage_build_phase18a_bootstrap_handoff": 1,
        "montage-engine/montage_prepare_phase18a_dry_run": 1,
        "montage-engine/montage_build_phase18a_live_handoff": 1,
        "montage-engine/montage_import_phase18a_live_result": 1,
        "montage-engine/montage_preview_phase18b1": 1,
        "montage-engine/montage_import_phase18b1": 1,
        "montage-engine/montage_preview_phase18b2": 1,
        "montage-engine/montage_import_phase18b2": 1,
        "montage-engine/montage_preview_delivery": 1,
        "montage-engine/montage_import_delivery": 1,
    ]

    /// PermissionRequest bridge 监听的完整 MCP 工具名。直接从审计表生成，避免
    /// 再维护一份重复白名单；具体动作仍由 classify 按 action 判定。
    public static let governedToolNames: Set<String> = Set(auditedActionCounts.keys.compactMap { key in
        let parts = key.split(separator: "/", maxSplits: 1).map(String.init)
        guard parts.count == 2 else { return nil }
        return "mcp__\(parts[0])__\(parts[1])"
    })

    // MARK: - 入口

    /// 完整 hook tool_input 的单一入口：从完整 JSON 对象严格提取 action + params/args。
    ///
    /// 提取规则（closed-world，缺省 deny）：
    /// - 顶层存在 `action` 键 → 必须是 String；参数只能来自 `params`（davinci-resolve-pro）
    ///   或 `args`（davinci-resolve-advanced）之一；二者同时出现 → deny。
    /// - 顶层除 action/params/args 外出现任何其它键 → deny（形状不合法）。
    /// - 提取出的 params 顶层出现 `action` 键 → deny（conflictingAction：禁止以
    ///   params.action 绕过顶层 action 或造成 action 来源歧义）。
    /// - 顶层无 `action` 键 → 整个 toolInput 即参数（montage-engine 裸参形状）。
    /// - 若顶层有 action 但无 params/args → 按空 params 处理。
    public static func classify(
        toolName: String,
        toolInput: [String: Any],
        workspaceRoot: String? = nil,
        canonicalPathResolver: CanonicalPathResolver? = nil
    ) -> ClaudeToolRiskDecision {
        var params: [String: Any] = toolInput
        var topAction: String? = nil

        if toolInput["action"] != nil {
            guard let actionString = toolInput["action"] as? String else {
                return denied(server: nil, toolName: toolName, action: nil, target: nil,
                              rule: "deny/tool-input/action-type", reason: .invalidParamsShape)
            }
            topAction = actionString
            params.removeValue(forKey: "action")

            let hasParams = toolInput["params"] != nil
            let hasArgs = toolInput["args"] != nil
            if hasParams && hasArgs {
                return denied(server: nil, toolName: toolName, action: topAction, target: nil,
                              rule: "deny/tool-input/dual-params-source", reason: .invalidParamsShape)
            }
            if let raw = toolInput["params"] {
                guard let dict = raw as? [String: Any] else {
                    return denied(server: nil, toolName: toolName, action: topAction, target: nil,
                                  rule: "deny/tool-input/params-type", reason: .invalidParamsShape)
                }
                params = dict
            } else if let raw = toolInput["args"] {
                guard let dict = raw as? [String: Any] else {
                    return denied(server: nil, toolName: toolName, action: topAction, target: nil,
                                  rule: "deny/tool-input/args-type", reason: .invalidParamsShape)
                }
                params = dict
            } else {
                params = [:]
            }

            // 顶层多余键（除 action/params/args 之外）→ 形状不合法，缺省 deny。
            for key in toolInput.keys where key != "action" && key != "params" && key != "args" {
                return denied(server: nil, toolName: toolName, action: topAction, target: nil,
                              rule: "deny/tool-input/extra-top-level-key", reason: .unexpectedParamKey)
            }
        }

        // params 顶层出现 action 键 → 重复/冲突，一律 deny。
        if params["action"] != nil {
            return denied(server: nil, toolName: toolName, action: topAction, target: nil,
                          rule: "deny/tool-input/conflicting-action", reason: .conflictingAction)
        }

        return classify(toolName: toolName, action: topAction, params: params,
                        workspaceRoot: workspaceRoot,
                        canonicalPathResolver: canonicalPathResolver)
    }

    /// 低级纯函数分类。params 为 JSON 形态字典（值只允许 String/NSNumber/Bool/Array/Dictionary/NSNull）。
    /// workspaceRoot 可选：提供时对 montage-engine 的 workspace 绑定路径做包含性校验。
    /// canonicalPathResolver 可选：注入后可对路径做 canonical 绑定；未注入时路径结论仅
    /// 为语法级，决策带 requiresCanonicalBinding=true，绝不声称已验证路径。
    public static func classify(
        toolName: String,
        action: String?,
        params: [String: Any]? = nil,
        workspaceRoot: String? = nil,
        canonicalPathResolver: CanonicalPathResolver? = nil
    ) -> ClaudeToolRiskDecision {
        let trimmed = toolName.trimmingCharacters(in: .whitespacesAndNewlines)

        // params 顶层出现 action 键 → 重复/冲突（防止调用方以 params.action 绕过顶层 action）。
        if let params, params["action"] != nil {
            return denied(server: nil, toolName: trimmed, action: action, target: nil,
                          rule: "deny/conflicting-action", reason: .conflictingAction)
        }

        // 1. 显式危险工具名（shell/Bash、文件系统工具）——先于解析，给出明确原因。
        if isShellToolName(trimmed) {
            return denied(server: nil, toolName: trimmed, action: action, target: nil,
                          rule: "deny/shell", reason: .shellTool)
        }
        if isFileSystemToolName(trimmed) {
            return denied(server: nil, toolName: trimmed, action: action, target: nil,
                          rule: "deny/filesystem", reason: .fileSystemTool)
        }

        // 2. 工具名解析：只接受闭集中的三台 server 的精确工具名。
        guard let parsed = parseToolName(trimmed) else {
            let reason: ClaudeToolDenyReason = trimmed.contains("mcp__") ? .prefixSpoof : .unknownTool
            return denied(server: nil, toolName: trimmed, action: action, target: nil,
                          rule: "deny/unknown-tool", reason: reason)
        }
        let (server, tool) = parsed

        // 3. params 形状：必须是字典（JSON 对象）；值必须是 JSON 标量/容器。
        if let params {
            if let shapeIssue = firstInvalidValueShape(params) {
                return denied(server: server, toolName: tool, action: action, target: nil,
                              rule: "deny/params-shape", reason: shapeIssue)
            }
        }

        // 4. montage-engine：单一用途规划工具，无 action 参数，逐个分类。
        if server == "montage-engine" {
            guard let spec = engineSpecs[tool] else {
                return denied(server: server, toolName: tool, action: action, target: nil,
                              rule: "engine/unknown", reason: .unknownTool)
            }
            if let action {
                return denied(server: server, toolName: tool, action: action, target: nil,
                              rule: "engine/\(tool)/unexpected-action", reason: .unexpectedAction)
            }
            return classifyEngineTool(spec, params: params, workspaceRoot: workspaceRoot,
                                      canonicalPathResolver: canonicalPathResolver)
        }

        // 5. action 必填；缺 action → deny。
        guard let action else {
            return denied(server: server, toolName: tool, action: nil, target: nil,
                          rule: "\(server)/\(tool)/missing-action", reason: .missingAction)
        }

        // 6. 闭集：未知 action → deny（新增 vendor action 默认 deny）。
        let tableKey = "\(server)/\(tool)"
        guard let known = knownActions[tableKey], known.contains(action) else {
            return denied(server: server, toolName: tool, action: action, target: nil,
                          rule: "\(tableKey)/unknown-action", reason: .unknownAction)
        }

        // 7. 通用参数校验（NUL/控制字符/超长/NaN-Inf/路径/sql/permission mode）。
        if let issue = validateGenericParams(params, toolName: tool, action: action,
                                             canonicalPathResolver: canonicalPathResolver) {
            return denied(server: server, toolName: tool, action: action,
                          target: extractTarget(params), rule: "\(tableKey)/\(action)", reason: issue)
        }

        // 8. 分类：只读表（autoAllow）之外的所有已知动作 → requireApproval。
        let isReadOnly = readOnlyActions[tableKey]?.contains(action) ?? false
        let target = extractTarget(params)
        let needsCanonical = hasPathParams(params) && canonicalPathResolver == nil
        if isReadOnly {
            let summary = needsCanonical
                ? "autoAllow \(tool)/\(action) — 已核实纯读（无文件/数据库/Resolve 状态写入）；含路径参数，需 runtime canonical binding 校验后生效"
                : "autoAllow \(tool)/\(action) — 已核实纯读（无文件/数据库/Resolve 状态写入）"
            return ClaudeToolRiskDecision(
                classification: .autoAllow,
                server: server, toolName: tool, action: action, target: target,
                summary: summary,
                rule: "\(tableKey)/\(action)",
                requiresRunBinding: false, requiresGateBinding: false,
                requiresExecutionVerification: false,
                requiresCanonicalBinding: needsCanonical, denyReason: nil
            )
        }
        let note = specialRiskNote(server: server, toolName: tool, action: action)
        let summary = needsCanonical
            ? "requireApproval \(tool)/\(action) — \(note)；含路径参数，需 runtime canonical binding 校验后生效"
            : "requireApproval \(tool)/\(action) — \(note)"
        return ClaudeToolRiskDecision(
            classification: .requireApproval,
            server: server, toolName: tool, action: action, target: target,
            summary: summary,
            rule: "\(tableKey)/\(action)",
            requiresRunBinding: runBindingRequired(server: server, toolName: tool, action: action),
            requiresGateBinding: gateBindingRequired(server: server, toolName: tool, action: action),
            requiresExecutionVerification: true,
            requiresCanonicalBinding: needsCanonical, denyReason: nil
        )
    }

    // MARK: - 决策构造

    private static func denied(
        server: String?, toolName: String, action: String?, target: String?,
        rule: String, reason: ClaudeToolDenyReason
    ) -> ClaudeToolRiskDecision {
        let actionPart = action.map { "/\($0)" } ?? ""
        return ClaudeToolRiskDecision(
            classification: .deny,
            server: server, toolName: toolName, action: action, target: target,
            summary: "deny \(toolName)\(actionPart) — \(reason.rawValue)",
            rule: rule,
            requiresRunBinding: false, requiresGateBinding: false,
            requiresExecutionVerification: false,
            requiresCanonicalBinding: false, denyReason: reason
        )
    }

    // MARK: - 工具名解析

    private static let serverPrefixes: [(server: String, prefix: String)] = [
        ("davinci-resolve-pro", "mcp__davinci-resolve-pro__"),
        ("davinci-resolve-advanced", "mcp__davinci-resolve-advanced__"),
        ("montage-engine", "mcp__montage-engine__"),
    ]

    /// 解析 "mcp__<server>__<tool>"；同时接受裸工具名（必须在闭集内）。
    private static func parseToolName(_ name: String) -> (server: String, tool: String)? {
        for entry in serverPrefixes {
            guard name.hasPrefix(entry.prefix) else { continue }
            let tool = String(name.dropFirst(entry.prefix.count))
            guard !tool.isEmpty, !tool.contains("__"), !tool.contains(".") else { return nil }
            if isKnownTool(server: entry.server, tool: tool) { return (entry.server, tool) }
            return nil
        }
        if !name.contains("__"), isKnownTool(server: nil, tool: name) {
            // 裸名：必须能唯一归属某台 server 的闭集。
            for entry in serverPrefixes {
                if isKnownTool(server: entry.server, tool: name) { return (entry.server, name) }
            }
        }
        return nil
    }

    private static func isKnownTool(server: String?, tool: String) -> Bool {
        if let server {
            return knownActions["\(server)/\(tool)"] != nil || (server == "montage-engine" && engineSpecs[tool] != nil)
        }
        return engineSpecs[tool] != nil
            || knownActions["davinci-resolve-pro/\(tool)"] != nil
            || knownActions["davinci-resolve-advanced/\(tool)"] != nil
    }

    private static func isShellToolName(_ name: String) -> Bool {
        let normalized = name.lowercased()
        return normalized == "bash" || normalized.hasSuffix("__bash")
            || normalized == "sh" || normalized == "zsh" || normalized == "shell"
            || normalized == "terminal" || normalized == "executecommand" || normalized == "runcommand"
            || normalized == "execcommand" || normalized == "command" || normalized == "cmd"
            || normalized == "osascript" || normalized == "applescript"
    }

    private static func isFileSystemToolName(_ name: String) -> Bool {
        let normalized = name.lowercased()
        return normalized == "read" || normalized == "write" || normalized == "edit"
            || normalized == "multiedit" || normalized == "glob" || normalized == "grep"
            || normalized == "todowrite" || normalized == "notebookwrite" || normalized == "notebookedit"
    }

    // MARK: - 闭集规则表（只读 = autoAllow；其余已知 = requireApproval）

    /// 已核实纯读动作（autoAllow 白名单）：每个动作都经代码核对，
    /// 确认无文件/数据库/Resolve 状态写入、无文件产出、无治理/执行副作用。
    private static let readOnlyActions: [String: Set<String>] = [
        "davinci-resolve-pro/setup": set(["schema", "capabilities", "options", "get_defaults", "get", "status"]),
        "davinci-resolve-pro/resolve_control": set([
            "api_truth", "verification_stats", "control_panel_status", "mcp_update_status",
            "get_version", "get_page", "get_keyframe_mode", "get_fairlight_presets",
        ]),
        "davinci-resolve-pro/render_presets": set(["diff_to_spec", "plan_spec"]),
        "davinci-resolve-pro/project_manager": set([
            "lint", "diff_to_spec", "plan_spec", "project_capabilities", "probe_project_lifecycle",
            "database_capabilities", "probe_project_settings", "project_settings_snapshot",
            "preset_lifecycle_probe", "project_boundary_report", "list", "get_current",
        ]),
        "davinci-resolve-pro/project_manager_folders": set(["list", "get_current"]),
        "davinci-resolve-pro/project_manager_database": set(["get_current", "list"]),
        "davinci-resolve-pro/project_settings": set([
            "get_name", "get_setting", "get_unique_id", "get_presets", "get_gallery",
            "project_summary", "get_color_groups",
        ]),
        "davinci-resolve-pro/render": set([
            "list_jobs", "get_job_status", "is_rendering", "get_formats", "get_codecs",
            "get_format_and_codec", "get_mode", "get_resolutions", "get_settings", "list_presets",
            "quick_export_presets", "render_capabilities", "probe_render_matrix",
            "probe_render_settings", "validate_render_settings", "render_job_lifecycle_probe",
            "quick_export_capabilities", "export_render_boundary_report",
        ]),
        "davinci-resolve-pro/media_storage": set(["get_volumes", "get_subfolders", "get_files"]),
        "davinci-resolve-pro/media_pool": set([
            "get_root_folder", "get_current_folder", "get_unique_id", "get_selected",
            "get_clip_mattes", "get_timeline_mattes", "ingest_capabilities", "probe_media_pool",
            "phase18a_inventory_snapshot",
            "probe_ingest_item", "probe_clip_properties", "metadata_field_inventory",
            "media_pool_boundary_report", "check_proxy_media_compatibility",
        ]),
        "davinci-resolve-pro/folder": set(["get_clips", "get_name", "get_subfolders", "is_stale", "get_unique_id"]),
        "davinci-resolve-pro/media_pool_item": set([
            "get_name", "get_metadata", "get_third_party_metadata", "get_media_id",
            "get_clip_property", "get_clip_color", "get_unique_id", "get_transcription",
            "get_audio_mapping", "get_mark_in_out",
        ]),
        "davinci-resolve-pro/media_pool_item_markers": set([
            "get_all", "get_by_custom_data", "get_custom_data", "get_flags",
        ]),
        "davinci-resolve-pro/media_analysis": set([
            "capabilities", "local_vision_status", "inspect_local_frame", "inspect_local_frames",
            "get_frame_detail", "recheck_capabilities", "get_caps", "get_resolve_ai_usage",
            "get_ai_governance", "get_usage", "install_guidance", "resolve_output_root",
            "get_report", "get_panel_state", "session_start_context", "get_field_history",
            "list_corrections", "db_status", "find_similar", "list_entities",
            "list_shot_relationships", "index_status", "query_index", "list_batch_jobs",
            "batch_job_status", "prepare_bin_briefing", "coverage_report", "plan",
            "detect_sync_events",
        ]),
        "davinci-resolve-pro/timeline_versioning": set([
            "list_runs", "list_versions", "diff_versions", "diff_timelines", "get_history",
            "registry", "media_pool_changes",
        ]),
        "davinci-resolve-pro/edit_engine": set(["list_plans", "get_plan"]),
        "davinci-resolve-pro/timeline": set([
            "action_help", "list", "get_current", "get_name", "get_start_frame", "get_end_frame",
            "get_start_timecode", "get_track_count", "get_track_sub_type", "get_track_enabled",
            "get_track_locked", "get_track_name", "get_items", "get_unique_id", "get_node_graph",
            "get_media_pool_item", "get_transcript", "get_mark_in_out", "get_items_in_track",
            "get_voice_isolation_state", "extract_source_frame_ranges", "probe_timeline_structure",
            "detect_gaps_overlaps", "source_range_report", "detect_missing_media",
            "build_relink_plan", "conform_boundary_report", "probe_audio_item", "probe_audio_track",
            "audio_mix_capability_report", "voice_isolation_capabilities", "audio_mapping_report",
            "subtitle_generation_probe", "fairlight_boundary_report", "edit_kernel_capabilities",
            "conform_capabilities", "audio_capabilities", "transcription_capabilities",
            "story_spine_report", "probe_edit_kernel_item", "title_property_scan",
            "compare_timelines", "clip_where", "get_setting", "propose_cuts",
        ]),
        "davinci-resolve-pro/timeline_markers": set([
            "get_all", "get_by_custom_data", "get_custom_data", "get_current_timecode",
            "get_current_video_item", "get_thumbnail", "get_thumbnail_image",
            "annotation_capabilities", "probe_annotations", "normalize_marker_payload",
            "annotation_boundary_report",
        ]),
        "davinci-resolve-pro/timeline_item": set([
            "get_name", "get_property", "get_duration", "get_start", "get_end",
            "get_source_start_frame", "get_source_end_frame", "get_source_start_time",
            "get_source_end_time", "get_left_offset", "get_right_offset", "get_clip_enabled",
            "get_unique_id", "get_media_pool_item", "get_stereo_convergence",
            "get_stereo_left_window", "get_stereo_right_window", "get_linked_items",
            "get_track_type_and_index", "get_source_audio_mapping", "get_voice_isolation_state",
            "get_retime", "get_transform", "get_crop", "get_composite", "get_audio", "get_keyframes",
        ]),
        "davinci-resolve-pro/timeline_item_markers": set([
            "get_all", "get_by_custom_data", "get_custom_data", "get_flags", "get_clip_color",
        ]),
        "davinci-resolve-pro/timeline_item_fusion": set([
            "get_comp_count", "get_comp_names", "get_comp_by_name", "get_comp_by_index",
            "get_cache_enabled",
        ]),
        "davinci-resolve-pro/timeline_item_color": set([
            "action_help", "grade_capabilities", "grade_evidence_base", "probe_grade_item",
            "probe_node_graph", "color_group_capabilities", "gallery_capabilities",
            "grade_boundary_report", "grade_version_snapshot", "get_current_version", "get_version_names", "get_node_graph",
            "get_color_group", "get_color_cache", "get_fusion_cache",
        ]),
        "davinci-resolve-pro/timeline_item_takes": set(["get_count", "get_selected_index", "get_by_index"]),
        "davinci-resolve-pro/gallery": set([
            "get_album_name", "get_current_album", "get_still_albums", "get_power_grade_albums",
        ]),
        "davinci-resolve-pro/gallery_stills": set(["get_stills", "get_label"]),
        "davinci-resolve-pro/graph": set([
            "action_help", "get_num_nodes", "get_lut", "get_node_cache", "get_node_label",
            "get_tools_in_node",
        ]),
        "davinci-resolve-pro/color_group": set([
            "list", "get_name", "get_clips", "get_pre_clip_graph", "get_post_clip_graph",
        ]),
        "davinci-resolve-pro/fusion_comp": set([
            "probe_group_published_inputs", "fusion_graph_capabilities", "probe_fusion_comp",
            "probe_fusion_tool", "get_text_plus", "get_tool_list", "find_tool", "get_inputs",
            "get_outputs", "get_input", "get_attrs", "get_keyframes", "get_comp_info",
            "get_frame_range", "get_position", "fusion_boundary_report",
        ]),
        "davinci-resolve-pro/fuse_plugin": set(["path", "list_templates", "list", "read", "validate"]),
        "davinci-resolve-pro/dctl": set(["path", "list_templates", "list", "read", "validate"]),
        "davinci-resolve-pro/script_plugin": set([
            "extension_capabilities", "probe_fuse_lifecycle", "probe_dctl_lifecycle",
            "probe_script_lifecycle", "refresh_or_restart_required", "extension_boundary_report",
            "categories", "list_templates", "path", "list", "read", "validate",
        ]),
        // davinci-resolve-advanced
        "davinci-resolve-advanced/capabilities": set(["get"]),
        "davinci-resolve-advanced/project_read": set([
            "introspect", "timeline_clips", "tables", "report", "audit", "query", "diff",
        ]),
        "davinci-resolve-advanced/audio_plan": set([
            "list_templates", "select_template", "track_plan", "analyze_coverage", "check_loudness",
        ]),
        "davinci-resolve-advanced/provenance": set([
            "gallery_lineage", "grade_provenance", "cdl_export", "cdl_diff",
            "revision_tracking", "episode_report",
        ]),
        "davinci-resolve-advanced/conform": set([
            "parse_geometry", "oracle_derive", "list_targets", "repair_ladder",
            "build_manifest", "report", "analyze_media", "verify",
        ]),
        "davinci-resolve-advanced/deliverable": set([
            "deliverable_qc", "loudness_qc", "reframe_blanking_check", "conform_completeness",
            "re_delivery_diff", "render_manifest", "expand_deliverable",
        ]),
        "davinci-resolve-advanced/drp": set(["diff", "extract_lut_refs", "extract_node_graphs", "extract_group_grades"]),
        "davinci-resolve-advanced/drt": set(["parse", "list_sequences", "validate"]),
        "davinci-resolve-advanced/drx": set(["parse", "export_cdl", "scope_read", "verify_grade", "intent_tags"]),
        "davinci-resolve-advanced/editorial": set([
            "parse_interchange", "list_sequences", "turnover_changelist",
            "conform_manifest", "marker_roundtrip",
        ]),
        "davinci-resolve-advanced/fusion": set(["list_templates", "to_api_calls"]),
        "davinci-resolve-advanced/media": set([
            "ingest_verify", "media_inventory", "sync", "relink_manifest", "rename_plan",
            "reel_normalize", "project_hygiene", "turnover_package",
        ]),
        "davinci-resolve-advanced/offline_ref": set(["get", "list_in_project"]),
        "davinci-resolve-advanced/pipeline": set([
            "catalog", "list_entities", "get_entity", "ancestry", "get_run", "list_runs",
            "provenance", "drift",
        ]),
        "davinci-resolve-advanced/project_db": set(["list_folders", "list_clips"]),
        "davinci-resolve-advanced/fairlight": set([
            "read_buses_from_blob", "read_buses_from_db", "export_template",
        ]),
    ]

    /// 已知动作闭集（autoAllow ∪ requireApproval）。表外 → deny。
    private static let knownActions: [String: Set<String>] = [
        "davinci-resolve-pro/setup": set([
            "schema", "capabilities", "options", "get_defaults", "get", "status",
            "set_defaults", "set", "configure", "clear_defaults", "clear", "reset",
        ]),
        "davinci-resolve-pro/resolve_control": set([
            "api_truth", "verification_stats", "open_control_panel", "control_panel_status",
            "close_control_panel", "save_state", "restore_state", "mcp_update_status",
            "set_mcp_update_policy", "ignore_mcp_update", "snooze_mcp_update",
            "clear_mcp_update_preferences", "launch", "get_version", "get_page", "open_page",
            "get_keyframe_mode", "set_keyframe_mode", "quit", "get_fairlight_presets",
            "set_high_priority", "disable_background_tasks_for_current_session",
        ]),
        "davinci-resolve-pro/layout_presets": set(["save", "load", "update", "export", "import_preset", "delete"]),
        "davinci-resolve-pro/render_presets": set([
            "import_render", "export_render", "import_burnin", "export_burnin",
            "diff_to_spec", "plan_spec",
        ]),
        "davinci-resolve-pro/project_manager": set([
            "lint", "diff_to_spec", "plan_spec", "apply_spec", "project_capabilities",
            "probe_project_lifecycle", "database_capabilities", "safe_set_current_database",
            "safe_project_create", "safe_project_export", "safe_project_import",
            "safe_project_archive", "safe_project_restore", "safe_project_delete",
            "probe_project_settings", "safe_set_project_settings", "project_settings_snapshot",
            "preset_lifecycle_probe", "project_boundary_report", "list", "get_current", "create",
            "load", "save", "close", "delete", "import_project", "export_project", "archive",
            "restore",
        ]),
        "davinci-resolve-pro/project_manager_folders": set([
            "list", "get_current", "create", "delete", "open", "goto_root", "goto_parent",
        ]),
        "davinci-resolve-pro/project_manager_cloud": set(["create", "load", "import_project", "restore"]),
        "davinci-resolve-pro/project_manager_database": set(["get_current", "list", "set_current"]),
        "davinci-resolve-pro/project_settings": set([
            "get_name", "set_name", "get_setting", "set_setting", "get_unique_id", "get_presets",
            "set_preset", "refresh_luts", "get_gallery", "export_frame_as_still",
            "project_summary", "load_burnin_preset", "insert_audio", "get_color_groups",
            "add_color_group", "delete_color_group", "apply_fairlight_preset", "generate_speech",
        ]),
        "davinci-resolve-pro/render": set([
            "add_job", "delete_job", "delete_all_jobs", "list_jobs", "get_job_status", "start",
            "stop", "is_rendering", "get_formats", "get_codecs", "get_format_and_codec",
            "set_format_and_codec", "get_mode", "set_mode", "get_resolutions", "get_settings",
            "set_settings", "list_presets", "load_preset", "save_preset", "delete_preset",
            "quick_export_presets", "quick_export", "render_capabilities", "probe_render_matrix",
            "probe_render_settings", "validate_render_settings", "safe_set_render_settings",
            "prepare_render_job", "render_job_lifecycle_probe", "quick_export_capabilities",
            "safe_quick_export", "export_render_boundary_report",
            "safe_execute_delivery",
        ]),
        "davinci-resolve-pro/media_storage": set([
            "get_volumes", "get_subfolders", "get_files", "reveal", "import_to_pool",
            "add_clip_mattes", "add_timeline_mattes",
        ]),
        "davinci-resolve-pro/media_pool": set([
            "get_root_folder", "get_current_folder", "set_current_folder", "add_subfolder",
            "delete_folders", "move_folders", "refresh", "create_timeline",
            "create_timeline_from_clips", "setup_multicam_timeline", "import_timeline",
            "delete_timelines", "append_to_timeline", "import_media", "delete_clips",
            "move_clips", "relink", "unlink", "export_metadata", "get_unique_id",
            "create_stereo_clip", "auto_sync_audio", "get_selected", "set_selected",
            "get_clip_mattes", "get_timeline_mattes", "delete_clip_mattes", "import_folder",
            "ingest_capabilities", "phase18a_inventory_snapshot", "probe_media_pool", "probe_ingest_item", "safe_import_media",
            "safe_import_sequence", "safe_import_folder", "organize_clips", "copy_metadata",
            "normalize_metadata", "probe_clip_properties", "metadata_field_inventory",
            "safe_relink", "safe_unlink", "check_proxy_media_compatibility",
            "link_proxy_checked", "link_full_resolution_checked", "set_clip_marks",
            "clear_clip_marks", "copy_clip_annotations", "media_pool_boundary_report",
        ]),
        "davinci-resolve-pro/folder": set([
            "get_clips", "get_name", "get_subfolders", "is_stale", "get_unique_id", "export",
            "transcribe_audio", "clear_transcription", "perform_audio_classification",
            "clear_audio_classification", "analyze_for_intellisearch", "analyze_for_slate",
            "remove_motion_blur",
        ]),
        "davinci-resolve-pro/media_pool_item": set([
            "open_in_viewer", "get_name", "get_metadata", "set_metadata",
            "get_third_party_metadata", "set_third_party_metadata", "get_media_id",
            "get_clip_property", "set_clip_property", "get_clip_color", "set_clip_color",
            "clear_clip_color", "link_proxy", "unlink_proxy", "replace_clip", "set_name",
            "link_full_resolution_media", "monitor_growing_file",
            "replace_clip_preserve_sub_clip", "get_unique_id", "transcribe_audio",
            "clear_transcription", "get_transcription", "extract_frames",
            "perform_audio_classification", "clear_audio_classification",
            "analyze_for_intellisearch", "analyze_for_slate", "remove_motion_blur",
            "get_audio_mapping", "get_mark_in_out", "set_mark_in_out", "clear_mark_in_out",
        ]),
        "davinci-resolve-pro/media_pool_item_markers": set([
            "add", "get_all", "get_by_custom_data", "update_custom_data", "get_custom_data",
            "delete_by_color", "delete_at_frame", "delete_by_custom_data", "add_flag",
            "get_flags", "clear_flags", "set_name", "link_full_resolution_media",
            "monitor_growing_file", "replace_clip_preserve_sub_clip",
        ]),
        "davinci-resolve-pro/media_analysis": set([
            "capabilities", "local_vision_status", "inspect_local_frame", "inspect_local_frames",
            "get_frame_detail", "recheck_capabilities", "get_caps", "get_resolve_ai_usage",
            "get_ai_governance", "set_ai_governance", "set_caps_preset", "get_usage",
            "install_guidance", "resolve_output_root", "summarize", "get_report",
            "get_panel_state", "set_panel_state", "session_start_context", "update_shot_field",
            "update_clip_field", "get_field_history", "revert_field", "list_corrections",
            "db_status", "db_ingest", "deepen", "commit_shot_vision", "vision_pending_sweep",
            "build_embeddings", "find_similar", "detect_entities", "commit_entities",
            "list_entities", "detect_shot_relationships", "commit_shot_relationships",
            "list_shot_relationships", "prepare_bin_briefing", "commit_bin_summary",
            "build_index", "rebuild_index", "index_status", "query_index", "list_batch_jobs",
            "batch_job_status", "run_batch_job_slice", "cancel_batch_job", "resume_batch_job",
            "review_timeline_markers", "detect_sync_events", "add_sync_event_markers",
            "publish_clip_metadata", "commit_vision", "start_batch_job", "analyze_file",
            "analyze_clip", "analyze_bin", "analyze_project", "analyze_timeline",
            "analyze_sequence", "coverage_report", "plan",
        ]),
        "davinci-resolve-pro/timeline_versioning": set([
            "begin_run", "end_run", "list_runs", "archive_current", "list_versions",
            "diff_versions", "diff_timelines", "get_history", "rollback", "prune", "registry",
            "media_pool_changes",
        ]),
        "davinci-resolve-pro/edit_engine": set([
            "list_plans", "get_plan", "plan_selects", "plan_tighten", "plan_swap",
            "execute_selects", "execute_tighten", "execute_swap",
        ]),
        "davinci-resolve-pro/timeline": set([
            "action_help", "list", "set_current", "edit_kernel_capabilities",
            "conform_capabilities", "audio_capabilities", "import_timeline_checked",
            "import_from_drp", "safe_auto_sync_audio", "transcription_capabilities",
            "compare_timelines", "clip_where", "get_current", "get_name", "set_name",
            "get_start_frame", "get_end_frame", "get_start_timecode", "set_start_timecode",
            "get_track_count", "add_track", "delete_track", "get_track_sub_type",
            "set_track_enable", "get_track_enabled", "set_track_lock", "get_track_locked",
            "get_track_name", "set_track_name", "get_items", "delete_clips",
            "set_clips_linked", "duplicate", "duplicate_clips", "copy_clips", "move_clips",
            "copy_range", "duplicate_range", "overwrite_range", "lift_range",
            "story_spine_report", "create_variant_from_ranges", "bulk_set_item_properties",
            "apply_look_to_items", "thumbnail_contact_sheet", "marker_thumbnail_review",
            "candidate_review_capture", "candidate_review_apply_repairs",
            "phase18a_picture_capture", "phase18a_apply_picture_repairs",
            "phase18b1_review_capture", "phase18b2_prepare_grade_review",
            "phase18b2_capture_grade_review",
            "probe_edit_kernel_item", "title_property_scan", "set_title_text",
            "bulk_set_title_text", "create_compound_clip", "create_fusion_clip",
            "import_into_timeline", "export", "get_setting", "set_setting", "insert_generator",
            "insert_fusion_generator", "insert_fusion_composition", "insert_ofx_generator",
            "insert_title", "insert_fusion_title", "get_unique_id", "get_node_graph",
            "get_media_pool_item", "get_transcript", "propose_cuts", "apply_cuts",
            "get_mark_in_out", "set_mark_in_out", "clear_mark_in_out", "convert_to_stereo",
            "get_items_in_track", "get_voice_isolation_state", "set_voice_isolation_state",
            "extract_source_frame_ranges", "probe_timeline_structure", "detect_gaps_overlaps",
            "source_range_report", "export_timeline_checked", "probe_interchange_roundtrip",
            "detect_missing_media", "build_relink_plan", "conform_boundary_report",
            "probe_audio_item", "probe_audio_track", "safe_set_audio_properties",
            "audio_mix_capability_report", "voice_isolation_capabilities",
            "audio_mapping_report", "subtitle_generation_probe", "fairlight_boundary_report",
        ]),
        "davinci-resolve-pro/timeline_markers": set([
            "add", "get_all", "get_by_custom_data", "update_custom_data", "get_custom_data",
            "delete_by_color", "delete_at_frame", "delete_by_custom_data",
            "get_current_timecode", "set_current_timecode", "get_current_video_item",
            "get_thumbnail", "get_thumbnail_image", "annotation_capabilities",
            "probe_annotations", "normalize_marker_payload", "copy_annotations",
            "move_annotations", "sync_marker_custom_data", "clear_annotations_by_scope",
            "export_review_report", "annotation_boundary_report",
        ]),
        "davinci-resolve-pro/timeline_ai": set([
            "create_subtitles", "detect_scene_cuts", "analyze_dolby_vision", "grab_still",
            "grab_all_stills",
        ]),
        "davinci-resolve-pro/timeline_item": set([
            "get_name", "get_property", "set_property", "get_duration", "get_start", "get_end",
            "get_source_start_frame", "get_source_end_frame", "get_source_start_time",
            "get_source_end_time", "get_left_offset", "get_right_offset", "set_clip_enabled",
            "get_clip_enabled", "update_sidecar", "get_unique_id", "get_media_pool_item",
            "get_stereo_convergence", "get_stereo_left_window", "get_stereo_right_window",
            "get_linked_items", "get_track_type_and_index", "get_source_audio_mapping",
            "load_burnin_preset", "set_name", "get_voice_isolation_state",
            "set_voice_isolation_state", "get_retime", "set_retime", "get_transform",
            "set_transform", "get_crop", "set_crop", "get_composite", "set_composite",
            "get_audio", "set_audio", "get_keyframes", "add_keyframe", "modify_keyframe",
            "delete_keyframe", "set_keyframe_interpolation",
        ]),
        "davinci-resolve-pro/timeline_item_markers": set([
            "add", "get_all", "get_by_custom_data", "update_custom_data", "get_custom_data",
            "delete_by_color", "delete_at_frame", "delete_by_custom_data", "add_flag",
            "get_flags", "clear_flags", "get_clip_color", "set_clip_color", "clear_clip_color",
        ]),
        "davinci-resolve-pro/timeline_item_fusion": set([
            "add_comp", "get_comp_count", "get_comp_names", "get_comp_by_name",
            "get_comp_by_index", "export_comp", "import_comp", "delete_comp", "load_comp",
            "rename_comp", "get_cache_enabled", "set_cache",
        ]),
        "davinci-resolve-pro/timeline_item_color": set([
            "action_help", "grade_capabilities", "grade_evidence_base", "bulk_match_to_hero",
            "propose_grade", "probe_grade_item", "probe_node_graph", "safe_set_cdl",
            "safe_copy_grade", "safe_apply_drx", "safe_export_lut", "grade_version_snapshot",
            "grade_version_restore", "color_group_capabilities", "gallery_capabilities",
            "grade_boundary_report", "set_cdl", "copy_grades", "add_version",
            "get_current_version", "get_version_names", "load_version", "rename_version",
            "delete_version", "get_node_graph", "get_color_group", "assign_color_group",
            "remove_from_color_group", "export_lut", "get_color_cache", "set_color_cache",
            "get_fusion_cache", "set_fusion_cache", "reset_all_node_colors", "stabilize",
            "smart_reframe", "create_magic_mask", "regenerate_magic_mask",
        ]),
        "davinci-resolve-pro/timeline_item_takes": set([
            "add", "get_count", "get_selected_index", "get_by_index", "select", "delete",
            "finalize",
        ]),
        "davinci-resolve-pro/gallery": set([
            "get_album_name", "set_album_name", "get_current_album", "set_current_album",
            "get_still_albums", "get_power_grade_albums", "create_still_album",
            "create_power_grade_album",
        ]),
        "davinci-resolve-pro/gallery_stills": set([
            "get_stills", "get_label", "set_label", "import_stills", "export_stills",
            "grab_and_export", "delete_stills",
        ]),
        "davinci-resolve-pro/graph": set([
            "action_help", "get_num_nodes", "get_lut", "set_lut", "get_node_cache",
            "set_node_cache", "get_node_label", "get_tools_in_node", "set_node_enabled",
            "apply_grade_from_drx", "apply_arri_cdl_lut", "reset_all_grades",
        ]),
        "davinci-resolve-pro/color_group": set([
            "list", "get_name", "set_name", "get_clips", "get_pre_clip_graph",
            "get_post_clip_graph",
        ]),
        "davinci-resolve-pro/fusion_comp": set([
            "bulk_set_inputs", "bulk_set_expressions", "group_settings_splice_inputs",
            "group_settings_export", "group_settings_load", "probe_group_published_inputs",
            "fusion_graph_capabilities", "probe_fusion_comp", "probe_fusion_tool",
            "safe_add_tool", "safe_set_inputs", "safe_connect_tools", "fusion_boundary_report",
            "add_fusion_mask", "set_text_plus", "get_text_plus", "add_tool", "delete_tool",
            "get_tool_list", "find_tool", "connect", "disconnect", "get_inputs", "get_outputs",
            "set_input", "get_input", "set_attrs", "get_attrs", "add_keyframe", "get_keyframes",
            "delete_keyframe", "get_comp_info", "set_frame_range", "get_frame_range", "render",
            "start_undo", "end_undo", "get_position", "set_position", "copy_tool",
            "auto_arrange",
        ]),
        "davinci-resolve-pro/fuse_plugin": set([
            "path", "list_templates", "list", "install", "remove", "read", "validate", "template",
        ]),
        "davinci-resolve-pro/dctl": set([
            "path", "list_templates", "list", "install", "remove", "read", "validate", "template",
        ]),
        "davinci-resolve-pro/script_plugin": set([
            "extension_capabilities", "probe_fuse_lifecycle", "probe_dctl_lifecycle",
            "probe_script_lifecycle", "safe_install_extension", "safe_remove_extension",
            "refresh_or_restart_required", "extension_boundary_report", "categories",
            "list_templates", "path", "list", "install", "remove", "read", "validate",
            "template", "execute", "run_inline",
        ]),
        // davinci-resolve-advanced
        "davinci-resolve-advanced/capabilities": set(["get"]),
        "davinci-resolve-advanced/project_read": set([
            "introspect", "timeline_clips", "tables", "report", "audit", "query", "diff",
        ]),
        "davinci-resolve-advanced/audio_plan": set([
            "list_templates", "select_template", "track_plan", "analyze_coverage", "check_loudness",
        ]),
        "davinci-resolve-advanced/provenance": set([
            "gallery_lineage", "grade_provenance", "cdl_export", "cdl_diff",
            "revision_tracking", "episode_report",
        ]),
        "davinci-resolve-advanced/conform": set([
            "parse_geometry", "oracle_derive", "list_targets", "repair_ladder",
            "build_manifest", "report", "analyze_media", "relink_scalefix", "verify",
            "fix_reverse_clip", "snapshot", "qc",
        ]),
        "davinci-resolve-advanced/deliverable": set([
            "deliverable_qc", "loudness_qc", "reframe_blanking_check", "conform_completeness",
            "re_delivery_diff", "render_manifest", "expand_deliverable",
        ]),
        "davinci-resolve-advanced/drp": set([
            "create_empty_project", "assemble_timeline", "add_media_clip", "place_fusion_title",
            "place_generator", "place_transition", "move_clip", "delete_clip", "trim_clip",
            "trim_clip_head", "split_clip", "ripple_timeline", "relink_media", "repoint_media",
            "inject_grades", "diff", "extract_lut_refs", "extract_node_graphs",
            "extract_group_grades",
        ]),
        "davinci-resolve-advanced/drt": set([
            "parse", "list_sequences", "author", "validate", "inject_into_drp",
            "extract_from_drp", "downgrade",
        ]),
        "davinci-resolve-advanced/drx": set([
            "parse", "generate", "generate_from_request", "generate_multi_node", "export_cdl", "merge", "level_clips",
            "skin_match", "shot_match", "cdl_io", "white_balance_match", "grade_transfer",
            "relayout", "contrast_normalize", "lut_apply", "author_look", "carry_look",
            "tone_curve_transfer", "match_to_reference", "saturation_match", "black_balance",
            "scope_read", "verify_grade", "extract_frames", "intent_tags", "gamut_legal",
        ]),
        "davinci-resolve-advanced/editorial": set([
            "parse_interchange", "list_sequences", "convert_to_interchange",
            "turnover_changelist", "conform_manifest", "marker_roundtrip",
        ]),
        "davinci-resolve-advanced/fairlight": set([
            "read_buses_from_blob", "read_buses_from_db", "expand_buses", "export_template",
            "import_template", "backup", "restore",
        ]),
        "davinci-resolve-advanced/fusion": set([
            "generate", "generate_from_template", "list_templates", "to_api_calls",
        ]),
        "davinci-resolve-advanced/media": set([
            "ingest_verify", "media_inventory", "sync", "relink_manifest", "rename_plan",
            "reel_normalize", "project_hygiene", "turnover_package",
        ]),
        "davinci-resolve-advanced/offline_ref": set([
            "get", "set", "clear", "list_in_project", "link_in_project", "unlink_in_project",
        ]),
        "davinci-resolve-advanced/pipeline": set([
            "catalog", "compile", "list_entities", "get_entity", "ancestry", "plan",
            "execute_stage", "approve_gate", "mark_applied", "readback", "drift", "get_run",
            "list_runs", "provenance",
        ]),
        "davinci-resolve-advanced/project_db": set([
            "list_folders", "rename_folder", "set_folder_color", "list_clips",
            "set_clip_marks", "relayout_node_graphs",
        ]),
        "davinci-resolve-advanced/audio": set(["split", "trim", "convert"]),
        "davinci-resolve-advanced/color_trace": set(["plan"]),
    ]

    // MARK: - Engine 26 个规划工具（逐个分类）

    private struct EngineToolSpec {
        let name: String
        let classification: ClaudeToolRiskClass
        let allowedParams: [String]
        let requiredParams: [String]
        let workspaceBoundPaths: Set<String>
        let requiresRunBinding: Bool
        let requiresGateBinding: Bool
        let note: String
    }

    private static let engineSpecs: [String: EngineToolSpec] = {
        func spec(
            _ name: String, _ classification: ClaudeToolRiskClass,
            allowed: [String], required: [String] = [],
            workspaceBound: [String] = [], run: Bool = false, gate: Bool = false,
            note: String
        ) -> EngineToolSpec {
            EngineToolSpec(name: name, classification: classification, allowedParams: allowed,
                           requiredParams: required, workspaceBoundPaths: Set(workspaceBound),
                           requiresRunBinding: run, requiresGateBinding: gate, note: note)
        }
        let runID = "run_id"
        let runBound = [runID]
        return [
            "montage_capabilities": spec("montage_capabilities", .autoAllow, allowed: [], note: "bridge capabilities 只读回读"),
            "montage_list_music_library": spec("montage_list_music_library", .autoAllow, allowed: [],
                note: "只读当前工作区音乐库；不接受目录、下载或导入参数"),
            "montage_search_music": spec("montage_search_music", .autoAllow,
                allowed: ["query", "min_duration", "max_duration"], required: ["query", "min_duration", "max_duration"],
                note: "联网查询音乐候选并保存提案资料；不下载音频、不操作 Resolve"),
            "montage_read_openmontage_guidance": spec("montage_read_openmontage_guidance", .autoAllow,
                allowed: ["section", "mechanical_analysis_path", "reference_frame_review_path", "mode", "profile", "target_duration_seconds", "idea", "reference_part", "reference_start"],
                required: ["section"], workspaceBound: ["mechanical_analysis_path", "reference_frame_review_path"],
                note: "只读固定分阶段指导及已验证参考片语法；不接受任意文件读取"),
            "montage_list_runs": spec("montage_list_runs", .autoAllow, allowed: [], note: "run_root 列表只读"),
            "montage_inspect_run": spec("montage_inspect_run", .autoAllow, allowed: runBound, required: runBound, run: true, note: "单 run manifest 只读 inspect"),
            "montage_inspect_retrieval_v2_delivery": spec("montage_inspect_retrieval_v2_delivery", .autoAllow,
                allowed: ["delivery_path"], required: ["delivery_path"],
                workspaceBound: ["delivery_path"],
                note: "只读校验 production Retrieval v2 delivery；拒绝 v1/test-only/editing 授权结果"),
            "montage_search_retrieval_v2": spec("montage_search_retrieval_v2", .autoAllow,
                allowed: ["database_path", "contract_path", "query", "model_bundle_lock", "top_k"],
                required: ["database_path", "contract_path", "query", "model_bundle_lock", "top_k"],
                workspaceBound: ["database_path", "contract_path", "model_bundle_lock"],
                note: "只读 production Retrieval v2 recall search；不注入 encoder，不授予编辑授权"),
            "montage_search_local_semantic_index": spec("montage_search_local_semantic_index", .autoAllow,
                allowed: ["database_path", "contract_path", "media_root", "query", "top_k"],
                required: ["database_path", "contract_path", "media_root", "query", "top_k"],
                workspaceBound: ["database_path", "contract_path"],
                note: "只读本地已验证 FTS；不授予 Windows/v9、Phase 17 或编辑权限"),
            "montage_create_idea_run": spec("montage_create_idea_run", .requireApproval,
                allowed: [runID, "profile", "idea", "target_duration_seconds", "inventory_path", "database_path", "expected_database_sha256"],
                required: ["profile", "idea", "target_duration_seconds"],
                workspaceBound: ["inventory_path", "database_path"],
                note: "创建 idea run（写 run_root，停在 await_approval:intake）"),
            "montage_list_discover_directions": spec("montage_list_discover_directions", .autoAllow,
                allowed: ["profile", "limit", "inventory_path", "database_path", "expected_database_sha256"],
                required: ["profile"], workspaceBound: ["inventory_path", "database_path"],
                note: "只读库存投影 discover directions"),
            "montage_create_discover_run": spec("montage_create_discover_run", .requireApproval,
                allowed: [runID, "profile", "direction_id", "material_inventory_sha256", "target_duration_seconds", "inventory_path", "database_path", "expected_database_sha256"],
                required: ["profile", "direction_id", "material_inventory_sha256", "target_duration_seconds"],
                workspaceBound: ["inventory_path", "database_path"],
                note: "创建 discover run（写 run_root，停在 await_approval:intake）"),
            "montage_analyze_reference_video": spec("montage_analyze_reference_video", .requireApproval,
                allowed: ["source_path", "analysis_id"], required: ["source_path"],
                note: "本地机械分析写入固定 run_root（reference video 可位于 workspace 外）"),
            "montage_prepare_reference_vision_job": spec("montage_prepare_reference_vision_job", .autoAllow,
                allowed: ["mechanical_analysis_path"], required: ["mechanical_analysis_path"],
                workspaceBound: ["mechanical_analysis_path"],
                note: "只读校验机械分析并准备固定本地视觉任务（不运行模型、不写文件）"),
            "montage_commit_reference_frame_review": spec("montage_commit_reference_frame_review", .requireApproval,
                allowed: ["mechanical_analysis_path", "interpretations_json"],
                required: ["mechanical_analysis_path", "interpretations_json"],
                workspaceBound: ["mechanical_analysis_path"],
                note: "写入 canonical 质量 sidecar + frame review（创建 run 前的严格审片提交）"),
            "montage_create_reference_run": spec("montage_create_reference_run", .requireApproval,
                allowed: [runID, "mode", "profile", "mechanical_analysis_path", "frame_review_path",
                          "target_duration_seconds", "idea", "inventory_path", "database_path", "expected_database_sha256"],
                required: ["mode", "profile", "mechanical_analysis_path", "frame_review_path"],
                workspaceBound: ["mechanical_analysis_path", "frame_review_path", "inventory_path", "database_path"],
                note: "创建 remake/hybrid reference run（写 run_root，停在 await_approval:intake）"),
            "montage_preview_candidate_review_plan": spec("montage_preview_candidate_review_plan", .autoAllow,
                allowed: runBound, required: runBound, run: true, gate: true,
                note: "只读投影当前 run 的 8–15 条候选复核批次（never saves）"),
            "montage_preview_windows_evidence_review": spec("montage_preview_windows_evidence_review", .autoAllow,
                allowed: runBound, required: runBound, run: true, gate: true,
                note: "只读核对 Windows v2 证据并列出争议帧；不发送图片"),
            "montage_review_windows_evidence_disputes": spec("montage_review_windows_evidence_disputes", .requireApproval,
                allowed: runBound, required: runBound, run: true, gate: true,
                note: "经批准向 DeepSeek 发送争议帧，返回待人工确认队列；不得自动批准剪辑"),
            "montage_confirm_windows_evidence": spec("montage_confirm_windows_evidence", .requireApproval,
                allowed: runBound + ["decisions_json"], required: runBound + ["decisions_json"], run: true, gate: true,
                note: "仅记录用户逐帧和逐冲突确认；仍需 Phase17 审核，不得自动批准剪辑"),
            "montage_prepare_direct_v2_edit": spec("montage_prepare_direct_v2_edit", .requireApproval,
                allowed: ["media_root", "idea", "candidate_limit"], required: ["media_root", "idea"],
                note: "读取 Windows v2 索引并向 DeepSeek 发送精选帧生成剪辑方案；列出争议事实和逐帧观察，不改 Resolve"),
            "montage_execute_direct_v2_edit": spec("montage_execute_direct_v2_edit", .requireApproval,
                allowed: ["plan_path", "plan_sha256"], required: ["plan_path", "plan_sha256"],
                workspaceBound: ["plan_path"],
                note: "单独批准后在新的 Resolve 项目和副本时间线组装草稿；仍待人工画面和争议确认，不代表最终通过"),
            "montage_prepare_openmontage_edit": spec("montage_prepare_openmontage_edit", .requireApproval,
                allowed: ["project_path", "project_json", "reference_choices_json", "idea_choices_json", "local_idea_choices_json"],
                workspaceBound: ["project_path"],
                note: "从 OpenMontage 项目产物准备精确剪辑计划；默认接受已有语义，写本地计划但不修改 Resolve"),
            "montage_execute_openmontage_edit": spec("montage_execute_openmontage_edit", .requireApproval,
                allowed: ["plan_path", "plan_sha256"], required: ["plan_path", "plan_sha256"],
                workspaceBound: ["plan_path"],
                note: "单独批准后在新 Resolve 项目及副本中组装 OpenMontage 计划；不代表已完成配乐或导出"),
            "montage_prepare_openmontage_style": spec("montage_prepare_openmontage_style", .requireApproval,
                allowed: ["plan_path", "plan_sha256", "framing_policy", "texture_policy"],
                required: ["plan_path", "plan_sha256"], workspaceBound: ["plan_path"],
                note: "根据已核验画面准备参考风格及原生调色快照；准备完成后仍需单独批准应用"),
            "montage_inspect_openmontage_picture": spec("montage_inspect_openmontage_picture", .requireApproval,
                allowed: ["plan_path", "plan_sha256"], required: ["plan_path", "plan_sha256"], workspaceBound: ["plan_path"],
                note: "在精确工作副本提取检查帧；提帧不代表视觉已审核，不自动重试"),
            "montage_create_openmontage_capture_continuation": spec("montage_create_openmontage_capture_continuation", .requireApproval,
                allowed: ["plan_path", "plan_sha256"], required: ["plan_path", "plan_sha256"], workspaceBound: ["plan_path"],
                note: "为已核验归档的任务创建独立本地续接记录；不操作 Resolve、不重放旧采帧、不继承画面或音频批准"),
            "montage_prepare_openmontage_music": spec("montage_prepare_openmontage_music", .requireApproval,
                allowed: ["plan_path", "plan_sha256", "music_path", "options_json"],
                required: ["plan_path", "plan_sha256", "music_path", "options_json"], workspaceBound: ["plan_path"],
                note: "为已确认画面准备本地配乐和试听回执；不导入、不代表已经听过"),
            "montage_apply_openmontage_music": spec("montage_apply_openmontage_music", .requireApproval,
                allowed: ["plan_path", "plan_sha256", "music_receipt_path"], required: ["plan_path", "plan_sha256", "music_receipt_path"],
                workspaceBound: ["plan_path", "music_receipt_path"],
                note: "按精确配乐收据一次导入当前工作副本；失败不自动重试"),
            "montage_reconcile_openmontage_completed_delivery": spec("montage_reconcile_openmontage_completed_delivery", .requireApproval,
                allowed: ["plan_path", "plan_sha256"], required: ["plan_path", "plan_sha256"], workspaceBound: ["plan_path"],
                note: "核对已有成片并导出一份本地调色诊断项目，保留未知记录并恢复交付；不重渲染，失败不重试，成功后仍需完整看听确认"),
            "montage_reconcile_openmontage_delivery_start": spec("montage_reconcile_openmontage_delivery_start", .requireApproval,
                allowed: ["plan_path", "plan_sha256"], required: ["plan_path", "plan_sha256"], workspaceBound: ["plan_path"],
                note: "核对并封存启动前失败记录，保留旧队列任务，准备独立新导出；不创建、启动或删除任务"),
            "montage_reconcile_openmontage_delivery_settings": spec("montage_reconcile_openmontage_delivery_settings", .requireApproval,
                allowed: ["plan_path", "plan_sha256"], required: ["plan_path", "plan_sha256"], workspaceBound: ["plan_path"],
                note: "核对入队前失败的导出并归档旧会话，选择独立新尝试；不创建或启动渲染，随后导出另行确认"),
            "montage_reconcile_openmontage_music": spec("montage_reconcile_openmontage_music", .requireApproval,
                allowed: ["plan_path", "plan_sha256"], required: ["plan_path", "plan_sha256"], workspaceBound: ["plan_path"],
                note: "核对现有配乐，导出两份本地诊断证明并保存独立恢复记录；不重复追加，不代替听审"),
            "montage_reinspect_openmontage_music": spec("montage_reinspect_openmontage_music", .requireApproval,
                allowed: ["plan_path", "plan_sha256", "failed_receipt_path"],
                required: ["plan_path", "plan_sha256", "failed_receipt_path"],
                workspaceBound: ["plan_path", "failed_receipt_path"],
                note: "核对已有配乐导入并保存独立恢复回执；不重导入、不剪辑、不导出，不代替听审"),
            "montage_render_openmontage_final": spec("montage_render_openmontage_final", .requireApproval,
                allowed: ["plan_path", "plan_sha256", "audio_mode"], required: ["plan_path", "plan_sha256", "audio_mode"], workspaceBound: ["plan_path"],
                note: "导出已检查画面和精确配乐；完成渲染仍待完整播放验收，失败不自动重试"),
            "montage_reinspect_openmontage_final": spec("montage_reinspect_openmontage_final", .requireApproval,
                allowed: ["plan_path", "plan_sha256", "render_receipt_path"], required: ["plan_path", "plan_sha256", "render_receipt_path"],
                workspaceBound: ["plan_path", "render_receipt_path"],
                note: "重新核对当前导出与原生时间线；不重渲染、不代替完整视听确认"),
            "montage_inspect_openmontage_source_color": spec("montage_inspect_openmontage_source_color", .autoAllow,
                allowed: ["plan_path", "plan_sha256"], required: ["plan_path", "plan_sha256"],
                workspaceBound: ["plan_path"],
                note: "检查当前任务的源色彩标签并保存本地快照；不修改调色、不代表 CST、HDR 或画面已验收"),
            "montage_execute_openmontage_style": spec("montage_execute_openmontage_style", .requireApproval,
                allowed: ["plan_path", "plan_sha256", "style_receipt_path"],
                required: ["plan_path", "plan_sha256", "style_receipt_path"],
                workspaceBound: ["plan_path", "style_receipt_path"],
                note: "按精确准备收据在副本中应用参考风格；不代表画面或最终导出已验收，不自动重试"),
            "montage_prepare_openmontage_source_color": spec("montage_prepare_openmontage_source_color", .autoAllow,
                allowed: ["plan_path", "plan_sha256", "inspection_receipt_path", "look"],
                required: ["plan_path", "plan_sha256", "inspection_receipt_path"],
                workspaceBound: ["plan_path", "inspection_receipt_path"],
                note: "检查源色彩并准备调色。technical_sdr 准备独立技术还原，natural_sdr 准备合并的自然 SDR 调色。执行仍需单独批准。"),
            "montage_execute_openmontage_source_color": spec("montage_execute_openmontage_source_color", .requireApproval,
                allowed: ["plan_path", "plan_sha256", "prepared_receipt_path"],
                required: ["plan_path", "plan_sha256", "prepared_receipt_path"],
                workspaceBound: ["plan_path", "prepared_receipt_path"],
                note: "按精确技术调色准备收据在新副本应用原生源色彩配方；需明确批准，完成后仍待画面复核，失败需检查，不自动重试"),
            "montage_build_candidate_review_bootstrap_handoff": spec("montage_build_candidate_review_bootstrap_handoff", .autoAllow,
                allowed: runBound, required: runBound, run: true,
                note: "只读构建 Phase17 候选审核副本 bootstrap handoff"),
            "montage_preview_phase17_review": spec("montage_preview_phase17_review", .autoAllow,
                allowed: runBound + ["review_bundle_path"], required: runBound + ["review_bundle_path"],
                workspaceBound: ["review_bundle_path"], run: true, gate: true,
                note: "内存预览 phase17 review bundle（never saves）"),
            "montage_attach_phase17_review": spec("montage_attach_phase17_review", .requireApproval,
                allowed: runBound + ["review_bundle_path"], required: runBound + ["review_bundle_path"],
                workspaceBound: ["review_bundle_path"], run: true, gate: true,
                note: "exact gate 附加 phase17 review bundle"),
            "montage_build_phase18a_bootstrap_handoff": spec("montage_build_phase18a_bootstrap_handoff", .autoAllow,
                allowed: runBound, required: runBound, run: true,
                note: "只读构建 Phase18A Resolve 启动/原时间线探测 handoff"),
            "montage_prepare_phase18a_dry_run": spec("montage_prepare_phase18a_dry_run", .requireApproval,
                allowed: runBound + ["media_inventory_path"], required: runBound + ["media_inventory_path"],
                workspaceBound: ["media_inventory_path"], run: true, gate: true,
                note: "exact gate 附加 phase18a dry-run 执行产物"),
            "montage_build_phase18a_live_handoff": spec("montage_build_phase18a_live_handoff", .autoAllow,
                allowed: runBound, required: runBound, run: true,
                note: "只读构建 phase18a live handoff"),
            "montage_import_phase18a_live_result": spec("montage_import_phase18a_live_result", .requireApproval,
                allowed: runBound + ["result_bundle_path"], required: runBound + ["result_bundle_path"],
                workspaceBound: ["result_bundle_path"], run: true, gate: true,
                note: "exact gate 导入 phase18a live 执行结果 bundle"),
            "montage_preview_phase18b1": spec("montage_preview_phase18b1", .autoAllow,
                allowed: runBound + ["bundle_path"], required: runBound + ["bundle_path"],
                workspaceBound: ["bundle_path"], run: true, gate: true,
                note: "内存预览 audio captions bundle（never saves）"),
            "montage_import_phase18b1": spec("montage_import_phase18b1", .requireApproval,
                allowed: runBound + ["bundle_path"], required: runBound + ["bundle_path"],
                workspaceBound: ["bundle_path"], run: true, gate: true,
                note: "exact gate 导入 audio captions bundle"),
            "montage_preview_phase18b2": spec("montage_preview_phase18b2", .autoAllow,
                allowed: runBound + ["bundle_path"], required: runBound + ["bundle_path"],
                workspaceBound: ["bundle_path"], run: true, gate: true,
                note: "内存预览 style/HDR QC bundle（never saves）"),
            "montage_import_phase18b2": spec("montage_import_phase18b2", .requireApproval,
                allowed: runBound + ["bundle_path"], required: runBound + ["bundle_path"],
                workspaceBound: ["bundle_path"], run: true, gate: true,
                note: "exact gate 导入 style/HDR QC bundle"),
            "montage_preview_delivery": spec("montage_preview_delivery", .autoAllow,
                allowed: runBound + ["bundle_path"], required: runBound + ["bundle_path"],
                workspaceBound: ["bundle_path"], run: true, gate: true,
                note: "内存预览 delivery bundle（never saves）"),
            "montage_import_delivery": spec("montage_import_delivery", .requireApproval,
                allowed: runBound + ["bundle_path"], required: runBound + ["bundle_path"],
                workspaceBound: ["bundle_path"], run: true, gate: true,
                note: "exact gate 导入 delivery bundle"),
        ]
    }()

    // MARK: - Engine 工具分类

    static func onlineMusicSearchAllowed(_ input: [String: Any]) -> Bool {
        guard Set(input.keys) == ["query", "min_duration", "max_duration"],
              let query = input["query"] as? String,
              !query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty, query.count <= 300,
              let low = input["min_duration"] as? NSNumber, !isJSONBoolean(input["min_duration"]!),
              let high = input["max_duration"] as? NSNumber, !isJSONBoolean(input["max_duration"]!),
              low.doubleValue.isFinite, high.doubleValue.isFinite,
              low.doubleValue >= 1, low.doubleValue <= high.doubleValue, high.doubleValue <= 600 else { return false }
        return true
    }

    private static func classifyEngineTool(
        _ spec: EngineToolSpec, params: [String: Any]?, workspaceRoot: String?,
        canonicalPathResolver: CanonicalPathResolver?
    ) -> ClaudeToolRiskDecision {
        let params = params ?? [:]
        let tableKey = "montage-engine/\(spec.name)"
        if spec.name == "montage_search_music", !onlineMusicSearchAllowed(params) {
            return denied(server: "montage-engine", toolName: spec.name, action: nil,
                          target: extractTarget(params), rule: tableKey, reason: .invalidParamsShape)
        }

        // 参数键闭集：engine 工具 schema 是 additionalProperties=false 的闭集。
        for key in params.keys where !spec.allowedParams.contains(key) {
            return denied(server: "montage-engine", toolName: spec.name, action: nil,
                          target: extractTarget(params), rule: "\(tableKey)/unexpected-key", reason: .unexpectedParamKey)
        }
        // 必填参数。
        for key in spec.requiredParams where params[key] == nil {
            return denied(server: "montage-engine", toolName: spec.name, action: nil,
                          target: extractTarget(params), rule: "\(tableKey)/missing-required", reason: .missingRequiredParam)
        }
        // 通用值校验（NUL/超长/NaN/路径/权限 mode）。
        if let issue = validateGenericParams(params, toolName: spec.name, action: nil,
                                             canonicalPathResolver: canonicalPathResolver) {
            return denied(server: "montage-engine", toolName: spec.name, action: nil,
                          target: extractTarget(params), rule: tableKey, reason: issue)
        }
        // 类型/词法校验。
        if let issue = validateEngineParamLexemes(spec, params, workspaceRoot: workspaceRoot,
                                                  canonicalPathResolver: canonicalPathResolver) {
            return denied(server: "montage-engine", toolName: spec.name, action: nil,
                          target: extractTarget(params), rule: tableKey, reason: issue)
        }
        let target = extractTarget(params)
        let needsCanonical = hasPathParams(params) && canonicalPathResolver == nil
        switch spec.classification {
        case .autoAllow:
            let operation = spec.name == "montage_search_music" ? "受限候选提案" : "已核实纯读"
            let summary = needsCanonical
                ? "autoAllow \(spec.name) — \(operation)（\(spec.note)）；含路径参数，需 runtime canonical binding 校验后生效"
                : "autoAllow \(spec.name) — \(operation)（\(spec.note)）"
            return ClaudeToolRiskDecision(
                classification: .autoAllow, server: "montage-engine", toolName: spec.name, action: nil,
                target: target,
                summary: summary,
                rule: tableKey,
                requiresRunBinding: spec.requiresRunBinding, requiresGateBinding: spec.requiresGateBinding,
                requiresExecutionVerification: false,
                requiresCanonicalBinding: needsCanonical, denyReason: nil
            )
        case .requireApproval:
            let summary = needsCanonical
                ? "requireApproval \(spec.name) — \(spec.note)；含路径参数，需 runtime canonical binding 校验后生效"
                : "requireApproval \(spec.name) — \(spec.note)"
            return ClaudeToolRiskDecision(
                classification: .requireApproval, server: "montage-engine", toolName: spec.name, action: nil,
                target: target,
                summary: summary,
                rule: tableKey,
                requiresRunBinding: spec.requiresRunBinding, requiresGateBinding: spec.requiresGateBinding,
                requiresExecutionVerification: true,
                requiresCanonicalBinding: needsCanonical, denyReason: nil
            )
        case .deny:
            return denied(server: "montage-engine", toolName: spec.name, action: nil, target: target,
                          rule: tableKey, reason: .unknownTool)
        }
    }

    // MARK: - Engine 参数词法校验（与 macos_app_bridge.py / montage_engine_mcp.py 契约对齐）

    private static let runIDPattern = try! NSRegularExpression(pattern: "^run-[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    private static let tokenPattern = try! NSRegularExpression(pattern: "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    private static let sha256Pattern = try! NSRegularExpression(pattern: "^[0-9a-fA-F]{64}$")
    private static let durationPattern = try! NSRegularExpression(pattern: "^[0-9]+(\\.[0-9]+)?$")

    private static let validProfiles: Set<String> = ["story_montage", "talking_head", "clip_factory"]

    private static func validateEngineParamLexemes(
        _ spec: EngineToolSpec, _ params: [String: Any], workspaceRoot: String?,
        canonicalPathResolver: CanonicalPathResolver?
    ) -> ClaudeToolDenyReason? {
        for (key, value) in params {
            switch key {
            case "run_id":
                guard let s = value as? String, matches(runIDPattern, s), !s.contains("..") else { return .invalidRunID }
            case "analysis_id", "direction_id":
                guard let s = value as? String, matches(tokenPattern, s) else { return .invalidAnalysisID }
            case "profile":
                guard let s = value as? String, validProfiles.contains(s) else { return .invalidProfile }
            case "mode":
                guard let s = value as? String, s == "remake" || s == "hybrid" else { return .invalidMode }
            case "framing_policy":
                guard let s = value as? String,
                      ["uniform_16_9", "follow_reference", "follow_reference_animation", "follow_reference_position"].contains(s) else { return .invalidParamsShape }
            case "texture_policy":
                guard let s = value as? String, ["none", "subtle_grain"].contains(s) else { return .invalidParamsShape }
            case "target_duration_seconds":
                guard let d = finiteDouble(value), d > 0, d <= 3600 else { return .invalidDuration }
            case "limit":
                guard let n = finiteDouble(value), n.rounded() == n, n >= 1, n <= 10 else { return .invalidLimit }
            case "top_k":
                guard let n = value as? NSNumber, !isJSONBoolean(value), n.doubleValue.isFinite,
                      n.doubleValue.rounded() == n.doubleValue, n.doubleValue >= 1, n.doubleValue <= 1000 else {
                    return .invalidTopK
                }
            case "material_inventory_sha256", "expected_database_sha256", "plan_sha256":
                guard let s = value as? String, matches(sha256Pattern, s) else { return .invalidSHA }
            case "idea":
                guard let s = value as? String, !s.isEmpty else { return .invalidParamsShape }
            case "query":
                guard let s = value as? String,
                      !s.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                    return .invalidParamsShape
                }
            case "section":
                guard let s = value as? String,
                      ["workspace", "pipeline", "idea", "scene", "asset", "edit", "compose", "reference"].contains(s) else {
                    return .invalidParamsShape
                }
            case "reference_part":
                guard let s = value as? String,
                      ["overview", "brief_template", "scene_plan_template", "shot_queries"].contains(s) else {
                    return .invalidParamsShape
                }
            case "reference_start":
                guard let n = value as? NSNumber, !isJSONBoolean(value), n.doubleValue.isFinite,
                      n.doubleValue.rounded() == n.doubleValue, n.doubleValue >= 0,
                      let part = params["reference_part"] as? String,
                      ["scene_plan_template", "shot_queries"].contains(part) else {
                    return .invalidParamsShape
                }
            case "audio_mode":
                guard let s = value as? String, ["prepared_music", "picture_only"].contains(s) else { return .invalidParamsShape }
            case "options_json":
                guard let s = value as? String, let data = s.data(using: .utf8),
                      let options = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      Set(options.keys) == Set(["start_mode", "offset_seconds", "loop", "fade_in_seconds", "fade_out_seconds", "target_lufs"]),
                      let start = options["start_mode"] as? String, ["best_window", "from_start", "manual"].contains(start),
                      let loop = options["loop"], isJSONBoolean(loop),
                      ["offset_seconds", "fade_in_seconds", "fade_out_seconds", "target_lufs"].allSatisfy({ key in
                          guard let value = options[key], !isJSONBoolean(value), let number = value as? NSNumber else { return false }
                          return number.doubleValue.isFinite
                      }),
                      let offset = finiteDouble(options["offset_seconds"] as Any), offset >= 0,
                      let fadeIn = finiteDouble(options["fade_in_seconds"] as Any), fadeIn >= 0,
                      let fadeOut = finiteDouble(options["fade_out_seconds"] as Any), fadeOut >= 0,
                      let loudness = finiteDouble(options["target_lufs"] as Any), (-30 ... -10).contains(loudness)
                else { return .invalidParamsShape }
            case "interpretations_json":
                guard let s = value as? String,
                      s.trimmingCharacters(in: .whitespacesAndNewlines).hasPrefix("[") else { return .invalidParamsShape }
            case "inventory_path", "database_path":
                if let issue = validatePath(value, key: key, requiredAbsolute: true,
                                            workspaceRoot: spec.workspaceBoundPaths.contains(key) ? workspaceRoot : nil,
                                            resolver: canonicalPathResolver) {
                    return issue
                }
            case "media_root", "source_path", "mechanical_analysis_path", "reference_frame_review_path", "frame_review_path", "review_bundle_path",
                 "media_inventory_path", "result_bundle_path", "bundle_path", "delivery_path",
                 "contract_path", "model_bundle_lock", "project_path", "plan_path", "style_receipt_path", "inspection_receipt_path", "prepared_receipt_path", "music_path", "music_receipt_path", "render_receipt_path":
                if let issue = validatePath(value, key: key, requiredAbsolute: true,
                                            workspaceRoot: spec.workspaceBoundPaths.contains(key) ? workspaceRoot : nil,
                                            resolver: canonicalPathResolver) {
                    return issue
                }
            default:
                break
            }
        }
        // inventory_path/database_path 二选一；expected_database_sha256 必须配 database_path。
        if spec.name == "montage_read_openmontage_guidance", params.keys.contains(where: { $0 != "section" }) {
            guard params["section"] as? String == "reference",
                  params["mechanical_analysis_path"] != nil, params["reference_frame_review_path"] != nil else {
                return .invalidParamsShape
            }
        }
        if spec.name == "montage_prepare_openmontage_edit" {
            if ["project_path", "project_json", "reference_choices_json", "idea_choices_json", "local_idea_choices_json"].filter({ params[$0] != nil }).count != 1 { return .invalidParamsShape }
            if let json = params["project_json"], !(json is String) { return .invalidParamsShape }
            if let json = params["idea_choices_json"], !(json is String) { return .invalidParamsShape }
            if let json = params["local_idea_choices_json"], !(json is String) { return .invalidParamsShape }
            if let value = params["reference_choices_json"] {
                guard let text = value as? String, let data = text.data(using: .utf8),
                      let request = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let binding = request["reference_binding"] as? [String: Any] else { return .invalidParamsShape }
                for key in ["mechanical_analysis_path", "reference_frame_review_path"] {
                    guard let path = binding[key] else { return .invalidParamsShape }
                    if let issue = validatePath(path, key: key, requiredAbsolute: true,
                                                workspaceRoot: workspaceRoot, resolver: canonicalPathResolver) { return issue }
                }
            }
        }
        let hasInventory = params["inventory_path"] != nil
        let hasDatabase = params["database_path"] != nil
        if hasInventory == hasDatabase, hasInventory || hasDatabase { return .invalidInventoryPair }
        if params["expected_database_sha256"] != nil && !hasDatabase { return .invalidInventoryPair }
        return nil
    }

    // MARK: - 通用参数校验（resolve-pro / resolve-advanced / engine 共用）

    private static func firstInvalidValueShape(_ params: [String: Any]) -> ClaudeToolDenyReason? {
        for (_, value) in params {
            if !isJSONValue(value) { return .invalidParamsShape }
        }
        return nil
    }

    private static func isJSONValue(_ value: Any) -> Bool {
        if value is String || value is Bool || value is NSNull { return true }
        if value is NSNumber { return true }
        if let array = value as? [Any] { return array.allSatisfy(isJSONValue) }
        if let dict = value as? [String: Any] { return dict.values.allSatisfy(isJSONValue) }
        return false
    }

    private static let numericKeyPattern = try! NSRegularExpression(
        pattern: "duration|seconds|limit|index|frame|fps|value|timeout|threshold|tolerance|offset|size|count|number|volume|gain|width|height|delta|depth|ratio|sat|tol|pad|handles|confidence|position|time|bytes|rate|level|amount|scale|zoom|pan|opacity|speed|order|priority|interval|minutes|hours|frames|lat|lon|angle|x$|y$|z$|r$|g$|b$",
        options: [.caseInsensitive]
    )

    private static func validateGenericParams(
        _ params: [String: Any]?, toolName: String, action: String?,
        canonicalPathResolver: CanonicalPathResolver?
    ) -> ClaudeToolDenyReason? {
        guard let params else { return nil }
        for (key, value) in params {
            // JSON 布尔值会桥接为 NSNumber；必须先于 NSNumber 分支处理。
            if isJSONBoolean(value) {
                if isNumericKey(key) { return .invalidParamsShape }
                continue
            }
            switch value {
            case let s as String:
                if s.unicodeScalars.contains(where: { $0.value == 0 }) { return .nulByte }
                if isPathLike(key: key, value: s) {
                    if let issue = validatePath(s, key: key, requiredAbsolute: false, workspaceRoot: nil,
                                                resolver: canonicalPathResolver) {
                        return issue
                    }
                } else if s.unicodeScalars.count > 1_048_576 {
                    return .overlongValue
                }
                if isNumericKey(key) {
                    let lower = s.lowercased()
                    if lower == "nan" || lower == "inf" || lower == "+inf" || lower == "-inf" || lower == "infinity"
                        || lower == "+infinity" || lower == "-infinity" {
                        return .nonFiniteNumber
                    }
                }
                if isHexKey(key), !isHexString(s) { return .invalidHex }
                if toolName == "project_read", action == "query", key == "sql" {
                    if !isReadOnlySQL(s) { return .unsafeSQL }
                }
                if isPermissionKey(key), isDangerousPermissionValue(s) { return .dangerousPermissionMode }
            case let n as NSNumber:
                if !n.doubleValue.isFinite { return .nonFiniteNumber }
            case let array as [Any]:
                for item in array {
                    if let s = item as? String, s.unicodeScalars.contains(where: { $0.value == 0 }) { return .nulByte }
                }
            case let dict as [String: Any]:
                if let nested = validateGenericParams(dict, toolName: toolName, action: action,
                                                      canonicalPathResolver: canonicalPathResolver) { return nested }
            default:
                break
            }
        }
        return nil
    }

    private static func isNumericKey(_ key: String) -> Bool {
        numericKeyPattern.firstMatch(in: key, range: NSRange(key.startIndex..., in: key)) != nil
    }

    private static func isHexKey(_ key: String) -> Bool {
        let k = key.lowercased()
        return k.contains("blobhex") || k == "blob_hex" || k.hasSuffix("_hex")
    }

    private static func isHexString(_ s: String) -> Bool {
        !s.isEmpty && s.count % 2 == 0 && s.allSatisfy { $0.isHexDigit }
    }

    private static func isPathLike(key: String, value: String) -> Bool {
        // A typed project document is JSON text, not a filesystem path. Its
        // embedded paths/ranges are validated by the prepare compiler after
        // explicit approval; keep the generic NUL and text-size checks here.
        if key == "project_json" || key == "reference_choices_json" || key == "idea_choices_json" || key == "local_idea_choices_json" { return false }
        if value.hasPrefix("/") || value.hasPrefix("~") { return true }
        let k = key.lowercased()
        let keyHints = ["path", "file", "dir", "root", "source", "target", "output", "input",
                        "bundle", "inventory", "database", "drp", "drx", "drt", "xml", "png",
                        "still", "frame", "media", "lut", "blob", "mov", "mp4", "proj", "sqlite"]
        if keyHints.contains(where: { k.contains($0) }) {
            // 键含路径暗示且值带路径特征（分隔符/扩展名），避免 "profile" 等键名误判。
            return value.contains("/") || value.contains("\\") || value.contains(".")
        }
        return false
    }

    /// 路径安全校验（纯函数，绝不读取真实文件）。
    /// - 未注入 resolver：仅语法级检查（NUL/控制/超长/遍历/壳字符/已知别名根）；
    ///   结论必须由运行时 canonical 绑定确认，调用方通过 requiresCanonicalBinding 感知。
    /// - 注入 resolver：以 canonical 结果做别名根/包含性校验；resolver 返回 nil 视为不安全。
    private static func validatePath(
        _ value: Any, key: String, requiredAbsolute: Bool, workspaceRoot: String?,
        resolver: CanonicalPathResolver?
    ) -> ClaudeToolDenyReason? {
        guard let s = value as? String else { return .invalidParamsShape }
        // 基础词法检查（输入与 canonical 输出共用）。
        if let issue = lexicalPathIssue(s, requiredAbsolute: requiredAbsolute) { return issue }

        if let resolver {
            // canonical 绑定：以可信 resolver 的结果为准做包含性/别名根校验。
            guard let canonical = resolver(s) else { return .unsafePath }
            if let issue = lexicalPathIssue(canonical, requiredAbsolute: true) { return issue }
            if let workspaceRoot, canonical.hasPrefix("/") {
                let normalizedWorkspace = workspaceRoot.hasSuffix("/") ? String(workspaceRoot.dropLast()) : workspaceRoot
                if !canonical.hasPrefix(normalizedWorkspace + "/"), canonical != normalizedWorkspace {
                    return .unsafePath
                }
            }
            return nil
        }

        // 无 resolver：语法级。已知 macOS 别名/symlink 根 → deny。
        let components = s.split(separator: "/")
        if let first = components.first, knownSymlinkRoots.contains(String(first)) { return .symlinkSuspicious }
        if let workspaceRoot, s.hasPrefix("/") {
            let normalizedWorkspace = workspaceRoot.hasSuffix("/") ? String(workspaceRoot.dropLast()) : workspaceRoot
            if !s.hasPrefix(normalizedWorkspace + "/"), s != normalizedWorkspace { return .unsafePath }
        }
        return nil
    }

    /// 词法级路径检查：NUL/控制字符/超长/scheme/绝对性/壳字符/遍历。纯字符串运算。
    private static func lexicalPathIssue(_ s: String, requiredAbsolute: Bool) -> ClaudeToolDenyReason? {
        if s.unicodeScalars.contains(where: { $0.value == 0 }) { return .nulByte }
        if s.unicodeScalars.contains(where: { $0.value < 0x20 || $0.value == 0x7F }) { return .controlCharacter }
        if s.unicodeScalars.count > 4096 { return .overlongValue }
        if s.contains("://") { return .schemePath }
        if requiredAbsolute && !s.hasPrefix("/") { return .nonAbsolutePath }
        if s.hasPrefix("~") { return .nonAbsolutePath }
        if s.contains(";") || s.contains("|") || s.contains("&") || s.contains("`")
            || s.contains("$") || s.contains("<") || s.contains(">") || s.contains("\\") {
            return .unsafePath
        }
        let components = s.split(separator: "/")
        if components.contains("..") { return .pathTraversal }
        if components.contains(".") { return .pathTraversal }
        return nil
    }

    /// params 中是否存在路径形态参数（含嵌套字典；数组元素不视为路径参数）。
    private static func hasPathParams(_ params: [String: Any]?) -> Bool {
        guard let params else { return false }
        for (key, value) in params {
            if key == "reference_choices_json" { return true }
            if let s = value as? String, isPathLike(key: key, value: s) { return true }
            if let dict = value as? [String: Any], hasPathParams(dict) { return true }
        }
        return false
    }

    private static let knownSymlinkRoots: Set<String> = ["tmp", "var", "etc", "home"]

    private static let readOnlySQLPattern = try! NSRegularExpression(pattern: "^\\s*(SELECT|WITH|PRAGMA)\\b", options: [.caseInsensitive])

    private static func isReadOnlySQL(_ sql: String) -> Bool {
        guard readOnlySQLPattern.firstMatch(in: sql, range: NSRange(sql.startIndex..., in: sql)) != nil else { return false }
        let trimmed = sql.trimmingCharacters(in: .whitespacesAndNewlines)
        var body = trimmed
        while body.hasSuffix(";") { body = String(body.dropLast()).trimmingCharacters(in: .whitespacesAndNewlines) }
        return !body.contains(";")
    }

    private static let permissionKeys: Set<String> = [
        "override_governance", "overrideGovernance", "permission_mode", "permissionMode",
        "approval_mode", "approvalMode", "approval_policy", "approvalPolicy",
    ]
    private static let dangerousPermissionValues: Set<String> = [
        "full_access", "always", "never_ask", "auto", "auto_approve", "auto-approve", "bypass",
        "unattended", "enforce_off", "grant_all", "allow_all", "unrestricted",
    ]

    private static func isPermissionKey(_ key: String) -> Bool {
        permissionKeys.contains(key)
    }

    private static func isDangerousPermissionValue(_ value: String) -> Bool {
        let v = value.lowercased()
        if dangerousPermissionValues.contains(v) { return true }
        // override_governance / permission_mode 等键的布尔真值即危险模式。
        return v == "true" || v == "yes" || v == "1"
    }

    // MARK: - Target 提取（规范化、不泄露大输入/secret）

    private static func extractTarget(_ params: [String: Any]?) -> String? {
        guard let params else { return nil }
        if let runID = params["run_id"] as? String { return "run:\(runID)" }
        if let profile = params["profile"] as? String { return "profile:\(profile)" }
        for (key, value) in params {
            if isPathLike(key: key, value: String(describing: value)) { return "path:\(key)" }
        }
        return nil
    }

    // MARK: - 特殊风险注记（requireApproval 决策的可读说明）

    private static func specialRiskNote(server: String, toolName: String, action: String) -> String {
        let a = action.lowercased()
        switch (server, toolName, a) {
        case ("davinci-resolve-pro", "resolve_control", "launch"):
            return "启动 Resolve — 需要批准"
        case ("davinci-resolve-pro", "resolve_control", "quit"):
            return "退出 Resolve — 需要批准"
        case ("davinci-resolve-advanced", "pipeline", "approve_gate"):
            return "治理 gate 批准 — 需要批准 + gate 绑定"
        case ("davinci-resolve-advanced", "pipeline", "execute_stage"):
            return "治理/执行 stage — 需要批准 + run 绑定"
        case ("davinci-resolve-advanced", "pipeline", "mark_applied"):
            return "治理标记 applied — 需要批准 + run 绑定"
        case ("davinci-resolve-pro", "script_plugin", "run_inline"),
             ("davinci-resolve-pro", "script_plugin", "execute"):
            return "任意脚本执行面 — 高危，必须批准"
        default:
            break
        }
        let writeHints = ["render", "export", "import", "duplicate", "append", "transform", "crop",
                          "marker", "color", "audio", "subtitle", "launch", "open_page", "set_",
                          "delete", "create", "add_", "apply", "execute", "insert", "move", "copy",
                          "start", "stop", "quit", "save", "load", "archive", "restore", "rollback",
                          "prune", "stabilize", "retime", "relink", "replace", "install", "remove",
                          "template", "generate", "author", "merge", "convert", "trim", "split",
                          "patch", "update", "clear", "reset", "grab", "extract", "publish", "commit",
                          "deepen", "ingest", "revert", "monitor", "reveal", "refresh", "close",
                          "finalize", "select", "assign", "rename", "splice", "connect", "disconnect"]
        if writeHints.contains(where: { a.contains($0) }) {
            return "已知写入/执行面（Resolve 状态、文件或数据库）— 必须批准并校验执行"
        }
        return "已知非纯读动作 — 必须批准并校验执行"
    }

    private static func runBindingRequired(server: String, toolName: String, action: String) -> Bool {
        server == "davinci-resolve-advanced" && toolName == "pipeline"
            && ["execute_stage", "approve_gate", "mark_applied", "readback"].contains(action)
    }

    private static func gateBindingRequired(server: String, toolName: String, action: String) -> Bool {
        server == "davinci-resolve-advanced" && toolName == "pipeline" && action == "approve_gate"
    }

    private static func matches(_ regex: NSRegularExpression, _ s: String) -> Bool {
        let range = NSRange(s.startIndex..., in: s)
        return regex.firstMatch(in: s, range: range) != nil
    }

    private static func finiteDouble(_ value: Any) -> Double? {
        if isJSONBoolean(value) { return nil }
        if let n = value as? NSNumber, n.doubleValue.isFinite { return n.doubleValue }
        if let s = value as? String, durationPattern.firstMatch(in: s, range: NSRange(s.startIndex..., in: s)) != nil,
           let d = Double(s), d.isFinite { return d }
        return nil
    }

    private static func isJSONBoolean(_ value: Any) -> Bool {
        guard let number = value as? NSNumber else { return false }
        return CFGetTypeID(number) == CFBooleanGetTypeID()
    }

    private static func set(_ values: [String]) -> Set<String> { Set(values) }
}
