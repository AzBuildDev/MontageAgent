import XCTest
import CryptoKit
import Carbon
@testable import MontageAgent

final class ResolveConsoleStarterTests: XCTestCase {
    @MainActor
    func testFocusedConsoleHintAvoidsWindowWalkButUnknownAttributesDoNot() {
        var walks = 0
        func ready(_ title: String?, _ role: String?, _ name: String? = nil,
                   _ titles: [String?] = []) -> Bool {
            ResolveConsoleStarter.startupInterfaceReady(focusedTitle: title, focusedSubrole: role,
                projectName: name, windowTitles: { walks += 1; return titles })
        }
        XCTAssertTrue(ready("", kAXFloatingWindowSubrole, "different bound project"))
        XCTAssertEqual(walks, 0)
        XCTAssertFalse(ready(nil, kAXFloatingWindowSubrole))
        XCTAssertFalse(ready("", nil))
        XCTAssertFalse(ready("", kAXStandardWindowSubrole))
        XCTAssertFalse(ready("Other", kAXStandardWindowSubrole, "bound", [nil, "other"]))
        XCTAssertTrue(ready(nil, nil, nil, ["项目管理器"]))
        XCTAssertTrue(ready(nil, nil, nil, ["Project Manager"]))
        XCTAssertTrue(ready(nil, nil, "bound", ["bound"]))
        XCTAssertFalse(ready(nil, nil, nil, [nil, "unbound project"]))
        // Only a confirmed window role/subrole is a readiness hint. Its title
        // need not match, because this helper grants no native project authority.
        XCTAssertTrue(ResolveConsoleStarter.startupInterfaceReady(focusedTitle: "existing saved project",
            focusedSubrole: kAXStandardWindowSubrole, focusedRole: kAXWindowRole,
            projectName: nil, windowTitles: { XCTFail("must not walk windows"); return [] }))
        XCTAssertFalse(ResolveConsoleStarter.startupInterfaceReady(focusedTitle: "existing saved project",
            focusedSubrole: kAXStandardWindowSubrole, focusedRole: nil,
            projectName: nil, windowTitles: { [] }))
    }

    @MainActor
    func testStartupDeadlineIncludesAXCostAndStopsBeforeSleep() async throws {
        var time = 0.0, reads = 0, sleeps = 0
        try await ResolveConsoleStarter.waitForStartupInterface(now: { time }, isReady: {
            reads += 1; return true
        }, validate: {}, sleep: { sleeps += 1 })
        XCTAssertEqual(reads, 1); XCTAssertEqual(sleeps, 0)
        do {
            try await ResolveConsoleStarter.waitForStartupInterface(now: { time }, isReady: {
                reads += 1; time += 31; return true
            }, validate: {}, sleep: { sleeps += 1 })
            XCTFail("late AX readiness must not start a launcher")
        } catch { XCTAssertTrue(error.localizedDescription.contains("超时")) }
        XCTAssertEqual(reads, 2); XCTAssertEqual(sleeps, 0)
    }

    @MainActor
    func testStartupWaitRechecksBindingAndCanObserveLaterWindow() async throws {
        var time = 0.0, reads = 0, sleeps = 0, checks = 0
        try await ResolveConsoleStarter.waitForStartupInterface(now: { time }, isReady: {
            reads += 1; return reads == 2
        }, validate: { checks += 1 }, sleep: { sleeps += 1; time += 0.25 })
        XCTAssertEqual(reads, 2); XCTAssertEqual(sleeps, 1); XCTAssertEqual(checks, 4)
        enum Changed: Error { case selection }
        do {
            try await ResolveConsoleStarter.waitForStartupInterface(now: { time }, isReady: {
                XCTFail("binding failure must precede AX read"); return true
            }, validate: { throw Changed.selection }, sleep: { XCTFail("must not sleep") })
            XCTFail("changed binding accepted")
        } catch { XCTAssertTrue(error is Changed) }
    }

    func testAppleScriptComparisonRejectsCaseWhitespaceAndUnicodeNormalizationChanges() throws {
        let script = try XCTUnwrap(NSAppleScript(source: """
            on sameText(actualText, expectedText)
                return \(ResolveConsoleLaunch.exactTextComparison)
            end sameText
            """))
        let cases: [(String, String, Bool)] = [
            ("PRINT(1)", "PRINT(1)", true), ("é", "é", true),
            ("PRINT(1)", "print(1)", false), ("PRINT(1)", "PRINT (1)", false),
            ("PRINT(1)", "PRINT(1)\n", false), ("PRINT1", "PRINT-1", false),
            ("e", "é", false), ("é", "e\u{301}", false)
        ]
        for (actual, other, equal) in cases {
            let event = ResolveConsoleLaunch.confirmationEvent(pid: 1, text: other)
            event.setParam(NSAppleEventDescriptor(string: "sametext"),
                           forKeyword: AEKeyword(keyASSubroutineName))
            let args = NSAppleEventDescriptor.list()
            args.insert(NSAppleEventDescriptor(string: actual), at: 1)
            args.insert(NSAppleEventDescriptor(string: other), at: 2)
            event.setParam(args, forKeyword: AEKeyword(keyDirectObject))
            var error: NSDictionary?
            let result = script.executeAppleEvent(event, error: &error)
            XCTAssertNil(error)
            XCTAssertEqual(result.booleanValue, equal)
        }
    }
    func testConfirmationPassesHostileTextAsDataAndKeepsFixedReturnScript() {
        let text = "\"\nend tell\ndo shell script \"unexpected\"\n\\中文"
        let event = ResolveConsoleLaunch.confirmationEvent(pid: 1234, text: text)
        let args = event.paramDescriptor(forKeyword: AEKeyword(keyDirectObject))
        XCTAssertEqual(args?.numberOfItems, 2)
        XCTAssertEqual(args?.atIndex(1)?.int32Value, 1234)
        XCTAssertEqual(args?.atIndex(2)?.stringValue, text)
        XCTAssertFalse(ResolveConsoleLaunch.confirmationScript.contains(text))
        XCTAssertTrue(ResolveConsoleLaunch.confirmationScript.contains("AXFocusedWindow"))
        XCTAssertTrue(ResolveConsoleLaunch.confirmationScript.contains("AXValue"))
        XCTAssertTrue(ResolveConsoleLaunch.confirmationScript.contains("key code 36"))
    }
    func testLanguageCheckRequiresExecutedPythonReplyNotEchoOrLua() {
        let marker = "MONTAGE_TEST_MARKER"
        XCTAssertTrue(ResolveConsoleLaunch.isPythonReply("old\nPy3> print('\(marker)')\n\(marker)\n", marker: marker))
        XCTAssertFalse(ResolveConsoleLaunch.isPythonReply("Lua> print('\(marker)')\n\(marker)\n", marker: marker))
        XCTAssertFalse(ResolveConsoleLaunch.isPythonReply("Py3> print('\(marker)')\n", marker: marker))
        XCTAssertFalse(ResolveConsoleLaunch.isPythonReply("Py3> print('OLD')\nOLD\n", marker: marker))
        XCTAssertFalse(ResolveConsoleLaunch.isPythonReply("Py3> print('\(marker)')\nerror\n\(marker)\n", marker: marker))
    }

    func testLuaProbeRequiresActualReplyAndDispatchIsExplicitPython3() {
        let marker = "MONTAGE_LUA_NATIVE"
        XCTAssertTrue(ResolveConsoleLaunch.isLuaReply("Lua> print('\(marker)')\n\(marker)\n", marker: marker))
        XCTAssertFalse(ResolveConsoleLaunch.isLuaReply("Lua> print('\(marker)')", marker: marker))
        let python = "print('hostile ]=] ]==] \" path 中文')"
        let command = ResolveConsoleLaunch.throughLua(python)
        XCTAssertTrue(command.contains("[===[!Py3: " + python + "]===]"))
        XCTAssertTrue(ResolveConsoleLaunch.executedReply("Lua> \(command)\n\(marker)\n",
            prompt: "Lua", command: command, marker: marker))
        XCTAssertFalse(ResolveConsoleLaunch.executedReply("Lua> \(command)\nerror\n\(marker)\n",
            prompt: "Lua", command: command, marker: marker))
        XCTAssertFalse(ResolveConsoleLaunch.executedReply("Py3> \(command)\n\(marker)\n",
            prompt: "Lua", command: command, marker: marker))
    }

    func testProjectSelectionScriptCompilesAndCarriesNameAsData() throws {
        XCTAssertNotNil(NSAppleScript(source: ResolveConsoleLaunch.projectSelectionScript))
        XCTAssertTrue(ResolveConsoleLaunch.projectSelectionScript.contains("AXFocusedWindow"))
        XCTAssertTrue(ResolveConsoleLaunch.projectSelectionScript.contains("AXTextField"))
        XCTAssertTrue(ResolveConsoleLaunch.projectSelectionScript.contains(ResolveConsoleLaunch.exactTextComparison))
    }

    func testProjectNameRequiresPinnedManifestAndReceipt() throws {
        let (root, file, base) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let job = root.appendingPathComponent("work/openmontage-app-test")
        try FileManager.default.createDirectory(at: job, withIntermediateDirectories: true)
        let receipt = job.appendingPathComponent("resolve-receipt.json")
        let bytes = try JSONSerialization.data(withJSONObject: ["project": ["name": "Saved Test"]])
        try bytes.write(to: receipt)
        let sha = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
        let plan = job.appendingPathComponent("assembly-plan.json").path
        let manifest = try JSONSerialization.data(withJSONObject: ["business_binding": [
            "plan_path": plan, "artifact_sha256": [receipt.path: sha]]])
        let manifestURL = file.deletingLastPathComponent().appendingPathComponent("launch_manifest.json")
        try manifest.write(to: manifestURL)
        let digest = SHA256.hash(data: manifest).map { String(format: "%02x", $0) }.joined()
        let source = Data("c = json.loads(_montage_read('manifest', '\(digest)'))".utf8)
        try source.write(to: file)
        let launcherSHA = SHA256.hash(data: source).map { String(format: "%02x", $0) }.joined()
        try JSONSerialization.data(withJSONObject: ["session_id": "session-test", "launcher_sha256": launcherSHA])
            .write(to: file.deletingLastPathComponent().appendingPathComponent("connection.json"))
        var record = base
        record["plan_path"] = plan
        XCTAssertEqual(try ResolveConsoleLaunch(status: decode(record), workspace: root.path).projectName, "Saved Test")
        try Data("changed".utf8).write(to: receipt)
        XCTAssertThrowsError(try ResolveConsoleLaunch(status: decode(record), workspace: root.path))
        try bytes.write(to: receipt)
        try Data("{}".utf8).write(to: manifestURL)
        XCTAssertThrowsError(try ResolveConsoleLaunch(status: decode(record), workspace: root.path))
    }

    func testOnlyPinnedFirstAssemblyCanClaimBootstrapAndNeverTwice() throws {
        let (root, file, base) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let plan = root.appendingPathComponent("work/new/assembly-plan.json").path
        var record = base
        record["plan_path"] = plan
        for mode in ["unknown", "failed_first_assembly_readback", "first_assembly"] {
            let manifest = try JSONSerialization.data(withJSONObject: ["business_binding": ["plan_path": plan, "mode": mode]])
            try manifest.write(to: file.deletingLastPathComponent().appendingPathComponent("launch_manifest.json"))
            let hash = SHA256.hash(data: manifest).map { String(format: "%02x", $0) }.joined()
            let source = Data("c = json.loads(_montage_read('manifest', '\(hash)'))".utf8)
            try source.write(to: file)
            let launcherHash = SHA256.hash(data: source).map { String(format: "%02x", $0) }.joined()
            try JSONSerialization.data(withJSONObject: ["session_id": "session-test", "launcher_sha256": launcherHash])
                .write(to: file.deletingLastPathComponent().appendingPathComponent("connection.json"))
            let launch = try ResolveConsoleLaunch(status: decode(record), workspace: root.path)
            if mode == "first_assembly" {
                XCTAssertEqual(launch.bootstrapProjectName, "_mcp_Montage_Connection_" + String(repeating: "a", count: 32))
                try launch.claimBootstrapCreation()
                XCTAssertThrowsError(try launch.claimBootstrapCreation())
            } else {
                XCTAssertNil(launch.bootstrapProjectName)
                XCTAssertThrowsError(try launch.claimBootstrapCreation())
            }
        }
    }

    private func fixture() throws -> (URL, URL, [String: Any]) {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("console-test-\(UUID().uuidString)").resolvingSymlinksInPath()
        let dir = root.appendingPathComponent("work/resolve-connection-" + String(repeating: "a", count: 32))
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let file = dir.appendingPathComponent("console_launcher.py")
        let bytes = Data("print('test')".utf8)
        try bytes.write(to: file)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        let hash = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
        try JSONSerialization.data(withJSONObject: ["session_id": "session-test", "launcher_sha256": hash])
            .write(to: dir.appendingPathComponent("connection.json"))
        let status: [String: Any] = [
            "format": "montage-internal-connection-1", "workspace": root.path,
            "state": "waiting_start", "message": "", "can_prepare": false,
            "can_verify": false, "can_install": true, "can_cancel": true,
            "session_id": "session-test", "launcher_path": file.path,
            "request_count": 0, "unresolved_count": 0
        ]
        return (root, file, status)
    }
    private func decode(_ value: [String: Any]) throws -> InternalResolveConnection {
        try JSONDecoder().decode(InternalResolveConnection.self,
            from: JSONSerialization.data(withJSONObject: value))
    }
    func testOnlyPinnedEmptySessionCanGenerateCommand() throws {
        let (root, _, record) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let launch = try ResolveConsoleLaunch(status: decode(record), workspace: root.path)
        XCTAssertTrue(launch.command.contains(launch.digest))
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = ["-B", "-c", launch.command]
        let output = Pipe()
        process.standardOutput = output
        try process.run()
        process.waitUntilExit()
        XCTAssertEqual(process.terminationStatus, 0)
        XCTAssertEqual(String(data: output.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8), "test\n")
        for (key, value) in [("request_count", 1 as Any), ("unresolved_count", 1),
                             ("state", "verified"), ("session_id", "wrong")] {
            var changed = record
            changed[key] = value
            XCTAssertThrowsError(try ResolveConsoleLaunch(status: decode(changed), workspace: root.path))
        }
    }
    func testChangedSourceAndForeignWorkspaceRejected() throws {
        let (root, file, record) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        XCTAssertThrowsError(try ResolveConsoleLaunch(status: decode(record), workspace: "/tmp/another"))
        try Data("changed".utf8).write(to: file)
        XCTAssertThrowsError(try ResolveConsoleLaunch(status: decode(record), workspace: root.path))
    }
    func testSymlinkLauncherRejected() throws {
        let (root, file, record) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let actual = file.deletingLastPathComponent().appendingPathComponent("actual.py")
        try FileManager.default.moveItem(at: file, to: actual)
        try FileManager.default.createSymbolicLink(at: file, withDestinationURL: actual)
        XCTAssertThrowsError(try ResolveConsoleLaunch(status: decode(record), workspace: root.path))
    }
    func testSubmissionCannotBeClaimedAgainAcrossInstances() throws {
        let (root, _, record) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let first = try ResolveConsoleLaunch(status: decode(record), workspace: root.path)
        try first.claimSubmission()
        let second = try ResolveConsoleLaunch(status: decode(record), workspace: root.path)
        XCTAssertThrowsError(try second.claimSubmission())
    }
}
