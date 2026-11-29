import XCTest
import Foundation
@testable import MontageAgent

/// 普通想法讨论的草稿上下文回归：缺素材来源/缺想法/缺参考时仍可讨论，
/// 但没有任何工具或执行权限；严格 snapshot 仍 fail closed。
/// 全部纯内存：不触子进程/模型/Resolve/Bridge，不写临时配置，不做文件 I/O。
final class MontageConversationContextTests: XCTestCase {

    private let workspace = "/Users/tester/Documents/达芬奇调色"
    private let databasePath = "/Users/tester/Documents/达芬奇调色/semantic_databases/index.db"
    private let referencePath = "/Users/tester/Documents/达芬奇调色/参考片.mp4"
    private let idea = "先讲一个故事，再收尾"

    private func draftState(mode: MontageEntryMode = .create) -> MontageOrchestrationState {
        var state = MontageOrchestrationState.default
        state.workspaceRoot = workspace
        state.mode = mode
        return state
    }

    private func object(from context: MontageConversationContext) throws -> [String: Any] {
        let data = try XCTUnwrap(context.makeSystemContextJSON().data(using: .utf8))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    // MARK: - 缺素材/缺想法可讨论；strict snapshot 仍失败

    func testDraftWithoutSourceOrIdeaIsAcceptedWhileStrictSnapshotFails() throws {
        let state = draftState()
        XCTAssertNil(try? MontageContextSnapshot(state: state))
        XCTAssertThrowsError(try MontageContextSnapshot(state: state)) { error in
            XCTAssertEqual(error as? MontageSnapshotValidationError, .materialSourceMissing)
        }

        let context = try MontageConversationContext(state: state)
        XCTAssertEqual(context.workspaceRoot, workspace)
        XCTAssertEqual(context.mode, .create)
        XCTAssertEqual(context.profile, .storyMontage)
        XCTAssertNil(context.draftIdea, "空白想法不得进入草稿上下文")
        XCTAssertTrue(context.editingIntakeMissing.contains("未选择素材来源"))
        XCTAssertTrue(context.editingIntakeMissing.contains("缺少想法（创建剪辑 必填）"))

        let object = try object(from: context)
        XCTAssertEqual(object["kind"] as? String, "montage_conversation_context")
        XCTAssertEqual(object["schema_version"] as? Int, 1)
        XCTAssertNil(object["draft_idea"], "空白想法必须从 payload 省略")
        XCTAssertEqual(object["execution_allowed"] as? Bool, false)
        XCTAssertTrue(MontageConversationContext.validateSystemContextObject(object))
    }

    func testAllFourEntryModesDiscussWithoutSourceOrReference() throws {
        for mode in MontageEntryMode.allCases {
            let state = draftState(mode: mode)
            XCTAssertNil(try? MontageContextSnapshot(state: state), "\(mode.rawValue) 严格快照必须失败")

            let context = try MontageConversationContext(state: state)
            XCTAssertEqual(context.mode, mode)
            let object = try object(from: context)
            XCTAssertEqual(object["mode"] as? String, mode.rawValue)
            XCTAssertTrue(MontageConversationContext.validateSystemContextObject(object), mode.rawValue)
            for forbidden in ["material_source", "source_path", "expected_sha256", "reference_video",
                              "reference_path", "run_projection", "run_id", "reference_vision",
                              "candidate_review", "execution_handoff"] {
                XCTAssertNil(object[forbidden], "\(mode.rawValue) 不得包含 \(forbidden)")
            }
        }
    }

    // MARK: - 确定性编码

    func testEncodingIsStableAndTopLevelKeysAreSorted() throws {
        var state = draftState()
        state.idea = idea
        let first = try MontageConversationContext(state: state)
        let second = try MontageConversationContext(state: state)
        XCTAssertEqual(first, second)

        let firstJSON = try first.makeSystemContextJSON()
        XCTAssertEqual(firstJSON, try second.makeSystemContextJSON(), "同一上下文两次编码必须字节相同")

        let expectedKeyOrder = ["declaration", "draft_idea", "editing_intake_missing", "execution_allowed",
                                "kind", "mode", "profile", "schema_version", "workspace_root"]
        var cursor = firstJSON.startIndex
        for key in expectedKeyOrder {
            let range = try XCTUnwrap(firstJSON.range(of: "\"\(key)\""), "缺少 key \(key)")
            XCTAssertGreaterThanOrEqual(range.lowerBound, cursor, "key \(key) 未按 sortedKeys 顺序编码")
            cursor = range.lowerBound
        }
    }

    // MARK: - 草稿想法保真

    func testDraftIdeaChineseQuotesAndNewlinesRoundTrip() throws {
        var state = draftState()
        let multilineIdea = "第一幕：人物\"登场\"，\n第二幕：冲突升级；\n收尾——留白"
        state.idea = multilineIdea

        let context = try MontageConversationContext(state: state)
        XCTAssertEqual(context.draftIdea, multilineIdea)

        let object = try object(from: context)
        XCTAssertEqual(object["draft_idea"] as? String, multilineIdea, "中文/引号/换行必须原样保留")
        XCTAssertTrue(MontageConversationContext.validateSystemContextObject(object))

        let json = try context.makeSystemContextJSON()
        XCTAssertTrue(json.contains("\\n"), "换行必须被 JSON 正确转义")
        XCTAssertTrue(json.contains("\\\""), "引号必须被 JSON 正确转义")
    }

    // MARK: - 非法 root / NUL / 超长 idea

    func testInvalidWorkspaceRootIsRejected() {
        let invalidRoots = ["relative/workspace", "", "/tmp/\0nul", "/" + String(repeating: "a", count: 4096)]
        for root in invalidRoots {
            var state = draftState()
            state.workspaceRoot = root
            XCTAssertThrowsError(try MontageConversationContext(state: state), "非法 root 必须被拒绝") { error in
                XCTAssertEqual(error as? MontageSnapshotValidationError, .workspaceRootNotAbsolute)
            }
        }
    }

    func testNulAndOverlongDraftIdeaAreRejected() throws {
        var state = draftState()
        state.idea = "含 NUL\0的想法"
        XCTAssertThrowsError(try MontageConversationContext(state: state)) { error in
            XCTAssertEqual(error as? MontageSnapshotValidationError, .invalidIdea)
        }

        state.idea = String(repeating: "长", count: MontageContextSnapshot.maxIdeaLength + 1)
        XCTAssertThrowsError(try MontageConversationContext(state: state)) { error in
            XCTAssertEqual(error as? MontageSnapshotValidationError, .invalidIdea)
        }

        state.idea = String(repeating: "长", count: MontageContextSnapshot.maxIdeaLength)
        XCTAssertNotNil(try? MontageConversationContext(state: state), "10,000 字符必须仍在界内")
    }

    // MARK: - Validator：kind/version/workspace/mode/profile/缺项列表

    func testValidatorRejectsKindVersionWorkspaceModeProfileAndMissingList() throws {
        let base = try object(from: try MontageConversationContext(state: draftState()))
        XCTAssertTrue(MontageConversationContext.validateSystemContextObject(base))

        var wrongKind = base
        wrongKind["kind"] = "montage_orchestration_context"
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongKind))

        var wrongVersion = base
        wrongVersion["schema_version"] = 2
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongVersion))
        wrongVersion["schema_version"] = "1"
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongVersion))
        wrongVersion["schema_version"] = true
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongVersion))

        var wrongRoot = base
        wrongRoot["workspace_root"] = "relative/workspace"
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongRoot))
        wrongRoot["workspace_root"] = ""
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongRoot))

        var wrongMode = base
        wrongMode["mode"] = "planning"
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongMode))
        wrongMode["mode"] = 1
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongMode))

        var wrongProfile = base
        wrongProfile["profile"] = "planning_only"
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongProfile))

        var wrongMissing = base
        wrongMissing["editing_intake_missing"] = "未选择素材来源"
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongMissing))
        wrongMissing["editing_intake_missing"] = [1, 2]
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongMissing))
        wrongMissing["editing_intake_missing"] = ["合法", NSNull()]
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongMissing))
        wrongMissing.removeValue(forKey: "editing_intake_missing")
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongMissing))

        var wrongDraft = base
        wrongDraft["draft_idea"] = 42
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongDraft))
        wrongDraft["draft_idea"] = ""
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(wrongDraft), "canonical 应省略空白 draft_idea")
        wrongDraft["draft_idea"] = "合法想法\n第二行"
        XCTAssertTrue(MontageConversationContext.validateSystemContextObject(wrongDraft))
    }

    // MARK: - Validator：权限与额外执行字段

    func testValidatorRejectsPermissionAndExtraHandoffKeys() throws {
        let base = try object(from: try MontageConversationContext(state: draftState()))

        var truePermission = base
        truePermission["execution_allowed"] = true
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(truePermission))

        let parsedTrue = try XCTUnwrap(
            JSONSerialization.jsonObject(with: XCTUnwrap(#"{"execution_allowed": true}"#.data(using: .utf8))) as? [String: Any]
        )
        var jsonTruePermission = base
        jsonTruePermission["execution_allowed"] = parsedTrue["execution_allowed"]
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(jsonTruePermission))

        let numericValues: [Any] = [1, 0, 1.0, 0.0, NSNumber(value: 1), NSNumber(value: 0)]
        for numeric in numericValues {
            var object = base
            object["execution_allowed"] = numeric
            XCTAssertFalse(MontageConversationContext.validateSystemContextObject(object),
                           "数值 \(numeric) 不得冒充 Boolean 权限")
        }

        var stringPermission = base
        stringPermission["execution_allowed"] = "false"
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(stringPermission))

        var missingPermission = base
        missingPermission.removeValue(forKey: "execution_allowed")
        XCTAssertFalse(MontageConversationContext.validateSystemContextObject(missingPermission))

        let extraKeys = ["run_projection", "phase18a_execution", "material_source", "source_path",
                         "reference_video", "reference_path", "reference_vision", "candidate_review",
                         "execution_handoff", "run_id"]
        for key in extraKeys {
            var object = base
            object[key] = ["kind": "handoff"]
            XCTAssertFalse(MontageConversationContext.validateSystemContextObject(object),
                           "额外 key \(key) 必须被拒绝")
        }
    }

    // MARK: - 完整状态仍不携带来源/run/vision

    func testConversationContextExcludesSourcesRunProjectionAndVision() throws {
        var state = draftState(mode: .hybrid)
        state.materialSource = .database(path: databasePath, expectedSHA256: String(repeating: "a", count: 64))
        state.referenceVideoPath = referencePath
        state.idea = idea
        state.projectRun(runID: "run-Abc12345", nextAction: "await_approval:frame_review", approvalGate: "frame_review")
        XCTAssertNotNil(try? MontageContextSnapshot(state: state), "完整 hybrid 严格快照必须有效")
        XCTAssertEqual(MontageContextReadiness.readiness(state: state), .ready)

        let context = try MontageConversationContext(state: state)
        XCTAssertEqual(context.editingIntakeMissing, [], "完整 intake 时缺项必须为空")
        let object = try object(from: context)
        XCTAssertTrue(MontageConversationContext.validateSystemContextObject(object))
        XCTAssertTrue(Set(object.keys).subtracting(MontageConversationContext.allowedKeys).isEmpty)
        for key in ["material_source", "source_path", "expected_sha256", "reference_video", "reference_path",
                    "run_projection", "run_id", "engine_health", "reference_vision", "candidate_review"] {
            XCTAssertNil(object[key], "草稿上下文不得携带 \(key)")
        }
        XCTAssertEqual(object["execution_allowed"] as? Bool, false)
    }
}
