import XCTest
@testable import MontageAgent

final class OpenMontageStyleToolPolicyTests: XCTestCase {
    private let root = "/workspace"

    func testTechnicalPreparationIsReadOnlyAndRequiresExactInspectionPath() {
        let name = "montage_prepare_openmontage_source_color"
        let base: [String: Any] = ["plan_path": root + "/work/job/assembly-plan.json",
                                  "plan_sha256": String(repeating: "a", count: 64),
                                  "inspection_receipt_path": root + "/work/job/source-color-inspection-x.json"]
        XCTAssertEqual(decision(name, base).classification, .autoAllow)
        XCTAssertNil(decision(name, base).denyReason)
        for value: Any in ["/outside/inspection.json", "relative.json", 7, true] {
            var invalid = base; invalid["inspection_receipt_path"] = value
            XCTAssertNotNil(decision(name, invalid).denyReason)
        }
        var missing = base; missing.removeValue(forKey: "inspection_receipt_path")
        XCTAssertNotNil(decision(name, missing).denyReason)
        for key in ["drx_path", "registry_root", "profile", "target_pipeline", "apply"] {
            var invalid = base; invalid[key] = "arbitrary"
            XCTAssertNotNil(decision(name, invalid).denyReason)
        }
    }

    func testTechnicalExecutionRequiresExplicitApprovalAndExactBoundReceipt() {
        let name = "montage_execute_openmontage_source_color"
        let params: [String: Any] = ["plan_path": root + "/work/job/assembly-plan.json",
            "plan_sha256": String(repeating: "a", count: 64),
            "prepared_receipt_path": root + "/work/job/source-color-preparation-x.json"]
        XCTAssertEqual(decision(name, params).classification, .requireApproval)
        XCTAssertNil(decision(name, params).denyReason)
        for key in params.keys {
            var invalid = params; invalid.removeValue(forKey: key)
            XCTAssertNotNil(decision(name, invalid).denyReason)
        }
        for key in ["plan_path", "prepared_receipt_path"] {
            for value: Any in ["relative.json", "/outside/receipt.json", root + "-other/receipt.json", 1, true] {
                var invalid = params; invalid[key] = value
                XCTAssertNotNil(decision(name, invalid).denyReason)
            }
        }
        for key in ["apply", "drx_path", "registry_root", "style_receipt_path", "grade_applied"] {
            var invalid = params; invalid[key] = "arbitrary"
            XCTAssertNotNil(decision(name, invalid).denyReason)
        }
    }

    private func decision(_ name: String, _ params: [String: Any]) -> ClaudeToolRiskDecision {
        ClaudeToolRiskPolicy.classify(toolName: "mcp__montage-engine__" + name,
            action: nil, params: params, workspaceRoot: root,
            canonicalPathResolver: { $0 })
    }

    func testPreparationAndExecutionRequireDistinctApproval() {
        let base: [String: Any] = ["plan_path": root + "/work/job/assembly-plan.json",
                                  "plan_sha256": String(repeating: "a", count: 64)]
        let prepare = decision("montage_prepare_openmontage_style", base)
        XCTAssertEqual(prepare.classification, .requireApproval)
        XCTAssertNil(prepare.denyReason)
        var execute = base
        execute["style_receipt_path"] = root + "/work/job/style/operation.json"
        XCTAssertEqual(decision("montage_execute_openmontage_style", execute).classification, .requireApproval)
        XCTAssertNotNil(decision("montage_execute_openmontage_style", base).denyReason)
        for (key, value) in [("style_receipt_path", "/outside/operation.json"),
                             ("plan_path", "/outside/assembly-plan.json"),
                             ("style_receipt_path", "relative.json"),
                             ("plan_sha256", "bad") ] {
            var invalid = execute
            invalid[key] = value
            XCTAssertNotNil(decision("montage_execute_openmontage_style", invalid).denyReason)
        }
        execute["timeline_item"] = "foreign-target"
        XCTAssertNotNil(decision("montage_execute_openmontage_style", execute).denyReason)
    }

    func testClosedStyleOptionsRejectUnknownAndWrongTypes() {
        let base: [String: Any] = ["plan_path": root + "/work/job/assembly-plan.json",
                                  "plan_sha256": String(repeating: "a", count: 64)]
        for (key, values) in [("framing_policy", ["uniform_16_9", "follow_reference", "follow_reference_animation", "follow_reference_position"]),
                              ("texture_policy", ["none", "subtle_grain"])] {
            for value in values {
                var valid = base; valid[key] = value
                XCTAssertNil(decision("montage_prepare_openmontage_style", valid).denyReason)
            }
            for value: Any in ["arbitrary", 1, true, ["none"]] {
                var invalid = base; invalid[key] = value
                XCTAssertNotNil(decision("montage_prepare_openmontage_style", invalid).denyReason)
            }
        }
    }
}
