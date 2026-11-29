import XCTest
@testable import MontageAgent

final class OpenMontageFinishToolPolicyTests: XCTestCase {
    private let root = "/workspace"
    private let options = "{\"start_mode\":\"from_start\",\"offset_seconds\":0,\"loop\":false,\"fade_in_seconds\":1,\"fade_out_seconds\":2,\"target_lufs\":-18}"

    private func input(_ name: String) -> [String: Any] {
        var params: [String: Any] = ["plan_path": root + "/work/job/assembly-plan.json", "plan_sha256": String(repeating: "a", count: 64)]
        switch name {
        case "prepare_openmontage_music": params["music_path"] = "/Volumes/Music/authorized.wav"; params["options_json"] = options
        case "apply_openmontage_music": params["music_receipt_path"] = root + "/work/job/music.json"
        case "render_openmontage_final": params["audio_mode"] = "prepared_music"
        case "reinspect_openmontage_final": params["render_receipt_path"] = root + "/work/job/final.json"
        default: break
        }
        return params
    }

    private func decision(_ name: String, _ params: [String: Any]) -> ClaudeToolRiskDecision {
        ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__montage_" + name, action: nil,
            params: params, workspaceRoot: root, canonicalPathResolver: { $0 })
    }

    func testAllFinishActionsRequireSeparateApprovalAndClosedExactJob() {
        for name in ["reconcile_openmontage_completed_delivery", "inspect_openmontage_picture", "prepare_openmontage_music", "apply_openmontage_music", "render_openmontage_final", "reinspect_openmontage_final"] {
            let valid = input(name)
            XCTAssertEqual(decision(name, valid).classification, .requireApproval)
            XCTAssertNil(decision(name, valid).denyReason)
            for key in valid.keys {
                var invalid = valid; invalid.removeValue(forKey: key)
                XCTAssertNotNil(decision(name, invalid).denyReason, name + " missing " + key)
            }
            for key in ["reviews", "review", "audio_heard", "watched_full", "output_path", "confirm_token"] {
                var invalid = valid; invalid[key] = true
                XCTAssertNotNil(decision(name, invalid).denyReason)
            }
            for value: Any in ["relative.json", "/outside/plan.json", root + "-other/plan.json", true, 1] {
                var invalid = valid; invalid["plan_path"] = value
                XCTAssertNotNil(decision(name, invalid).denyReason)
            }
        }
        for name in ["commit_openmontage_picture_review", "commit_openmontage_final_review", "adopt_openmontage_picture_ai"] {
            XCTAssertNotNil(decision(name, input(name)).denyReason, "Text model cannot manufacture acceptance")
        }
    }

    func testReceiptPathsCannotEscapeWorkspaceOrMasqueradeAsNonPaths() {
        for (name, key) in [("apply_openmontage_music", "music_receipt_path"), ("reinspect_openmontage_final", "render_receipt_path")] {
            for value: Any in ["relative.json", "/outside/receipt.json", root + "-other/receipt.json", true, 1] {
                var invalid = input(name); invalid[key] = value
                XCTAssertNotNil(decision(name, invalid).denyReason)
            }
        }
        var invalid = input("prepare_openmontage_music"); invalid["music_path"] = "relative.wav"
        XCTAssertNotNil(decision("prepare_openmontage_music", invalid).denyReason)
    }

    func testMusicOptionsAndAudioModeAreTypedAndClosed() {
        for value: Any in ["[]", "{}", "bad", true, 1,
            options.replacingOccurrences(of: "false", with: "1"),
            options.replacingOccurrences(of: "\"offset_seconds\":0", with: "\"offset_seconds\":\"0\""),
            options.replacingOccurrences(of: "-18", with: "-9"),
            options.replacingOccurrences(of: "\"offset_seconds\":0", with: "\"offset_seconds\":true"),
            options.replacingOccurrences(of: "\"offset_seconds\":0", with: "\"offset_seconds\":-1"),
            options.replacingOccurrences(of: "from_start", with: "arbitrary"),
            options.replacingOccurrences(of: "}", with: ",\"output_path\":\"/outside\"}")] {
            var invalid = input("prepare_openmontage_music"); invalid["options_json"] = value
            XCTAssertNotNil(decision("prepare_openmontage_music", invalid).denyReason)
        }
        for value: Any in ["unknown", "original_audio", true, 1] {
            var invalid = input("render_openmontage_final"); invalid["audio_mode"] = value
            XCTAssertNotNil(decision("render_openmontage_final", invalid).denyReason)
        }
    }
}
