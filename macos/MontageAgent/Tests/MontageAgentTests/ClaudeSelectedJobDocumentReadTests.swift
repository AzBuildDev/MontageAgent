import Foundation
import XCTest
@testable import MontageAgent

final class ClaudeSelectedJobDocumentReadTests: XCTestCase {
    func testExactSelectedDocumentsOnlyAndNoApprovalTransferred() throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString).resolvingSymlinksInPath()
        defer { try? fm.removeItem(at: root) }
        let job = root.appendingPathComponent("work/openmontage-app-current")
        try fm.createDirectory(at: job, withIntermediateDirectories: true)
        let sha = String(repeating: "a", count: 64)
        let plan = job.appendingPathComponent("assembly-plan.json")
        try JSONSerialization.data(withJSONObject: ["plan_sha256":sha]).write(to: plan)
        let selected = try JSONDecoder().decode(MontageSelectedOpenMontageContext.self,
            from: JSONSerialization.data(withJSONObject: ["job_id":job.lastPathComponent,
                "plan_path":plan.path,"plan_sha256":sha,"status":"assembled_pending_audio_render",
                "receipts":[:],"stages":[:]]))
        func decide(_ path: String, ready: Bool = true, selection: MontageSelectedOpenMontageContext? = nil,
                    extra: String? = nil) -> ClaudeToolRiskDecision? {
            var input: [String: Any] = ["file_path":path]
            if let extra { input[extra] = 1 }
            return ClaudeSelectedJobDocumentRead.decision(toolName:"Read", input:input,
                workspaceRoot:root.path, selected:selection ?? selected, ready:ready)
        }
        for name in ClaudeSelectedJobDocumentRead.names {
            let file = job.appendingPathComponent(name)
            if file != plan { try Data("{}".utf8).write(to:file) }
            let result = try XCTUnwrap(decide(file.path))
            XCTAssertEqual(result.classification, .autoAllow)
            XCTAssertFalse(result.requiresExecutionVerification)
            XCTAssertFalse(result.requiresRunBinding)
            XCTAssertNil(decide(file.path, ready:false))
            XCTAssertNil(decide(file.path, extra:"offset"))
            XCTAssertNil(decide(file.path, extra:"limit"))
            XCTAssertNil(decide(job.path + "/../" + job.lastPathComponent + "/" + name))
        }
        XCTAssertEqual(decide(plan.path)?.classification, .autoAllow)
        XCTAssertNil(decide(job.appendingPathComponent("missing.json").path))
        let missingAllowed = job.appendingPathComponent("scene_plan.json")
        try fm.removeItem(at: missingAllowed)
        XCTAssertNil(decide(missingAllowed.path))
        let other = root.appendingPathComponent("work/openmontage-app-other")
        try fm.createDirectory(at:other,withIntermediateDirectories:true)
        let external = other.appendingPathComponent("brief.json")
        try Data("{}".utf8).write(to:external)
        XCTAssertNil(decide(external.path))
        let otherPlan = other.appendingPathComponent("assembly-plan.json")
        try JSONSerialization.data(withJSONObject: ["plan_sha256":sha]).write(to:otherPlan)
        XCTAssertNil(decide(otherPlan.path))
        let file = job.appendingPathComponent("brief.json")
        try fm.removeItem(at:file)
        try fm.createSymbolicLink(at:file,withDestinationURL:external)
        XCTAssertNil(decide(file.path))
        try fm.removeItem(at:file)
        try fm.linkItem(at:external,to:file)
        XCTAssertNil(decide(file.path))
        try fm.removeItem(at:file)
        try Data(repeating:65,count:1024*1024+1).write(to:file)
        XCTAssertNil(decide(file.path))
        try Data("{}".utf8).write(to:file)
        // The newly readable plan retains the same file boundary as recovery documents.
        try fm.removeItem(at: plan)
        try fm.createSymbolicLink(at: plan, withDestinationURL: otherPlan)
        XCTAssertNil(decide(plan.path))
        try fm.removeItem(at: plan)
        try fm.linkItem(at: otherPlan, to: plan)
        XCTAssertNil(decide(plan.path))
        try fm.removeItem(at: plan)
        try Data(repeating: 65, count: 1024 * 1024 + 1).write(to: plan)
        XCTAssertNil(decide(plan.path))
        try Data().write(to: plan)
        XCTAssertNil(decide(plan.path))
        try JSONSerialization.data(withJSONObject:["plan_sha256":String(repeating:"b",count:64)]).write(to:plan)
        XCTAssertNil(decide(file.path))
        XCTAssertNil(decide(plan.path))
        try fm.removeItem(at: plan)
        XCTAssertNil(decide(plan.path))
        XCTAssertNil(ClaudeSelectedJobDocumentRead.decision(toolName:"Read",input:["file_path":file.path],
            workspaceRoot:root.path,selected:nil,ready:true))
    }
}
