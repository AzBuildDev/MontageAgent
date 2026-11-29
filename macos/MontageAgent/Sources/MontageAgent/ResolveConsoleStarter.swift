import AppKit
import ApplicationServices
import CryptoKit
import Carbon

enum ResolveConsoleStartError: LocalizedError {
    case message(String)
    var errorDescription: String? {
        if case let .message(text) = self { return text }
        return nil
    }
}

/// Only starts the generated, job-bound host. Never accepts an arbitrary command.
struct ResolveConsoleLaunch {
    let path: String
    let digest: String
    let projectName: String?
    let bootstrapProjectName: String?

    init(status: InternalResolveConnection, workspace: String) throws {
        guard status.state == "waiting_start", status.requestCount == 0,
              status.unresolvedCount == 0, let path = status.launcherPath else {
            throw ResolveConsoleStartError.message("连接不是可启动的空会话，请刷新状态。")
        }
        let root = URL(fileURLWithPath: workspace).standardizedFileURL.resolvingSymlinksInPath()
        let file = URL(fileURLWithPath: path).standardizedFileURL
        let parent = file.deletingLastPathComponent()
        let name = parent.lastPathComponent
        guard file.path == path, file.resolvingSymlinksInPath() == file,
              parent.deletingLastPathComponent() == root.appendingPathComponent("work"),
              name.range(of: #"^resolve-connection-[0-9a-f]{32}$"#,
                         options: .regularExpression) != nil,
              file.lastPathComponent == "console_launcher.py" else {
            throw ResolveConsoleStartError.message("启动文件不属于当前工作区的连接会话。")
        }
        let attrs = try FileManager.default.attributesOfItem(atPath: path)
        guard attrs[.type] as? FileAttributeType == .typeRegular,
              (attrs[.ownerAccountID] as? NSNumber)?.uint32Value == getuid(),
              ((attrs[.posixPermissions] as? NSNumber)?.intValue ?? 0) & 0o022 == 0,
              ((attrs[.size] as? NSNumber)?.intValue ?? Int.max) < 1_048_576 else {
            throw ResolveConsoleStartError.message("启动文件类型、大小或权限不安全。")
        }
        let metadata = try Data(contentsOf: parent.appendingPathComponent("connection.json"))
        guard let record = try JSONSerialization.jsonObject(with: metadata) as? [String: Any],
              let expected = record["launcher_sha256"] as? String,
              record["session_id"] as? String == status.sessionID else {
            throw ResolveConsoleStartError.message("启动文件与会话记录不匹配。")
        }
        let actual = SHA256.hash(data: try Data(contentsOf: file))
            .map { String(format: "%02x", $0) }.joined()
        guard expected == actual else {
            throw ResolveConsoleStartError.message("启动文件已改变，请取消未启动连接后重新准备。")
        }
        self.path = path
        self.digest = actual
        let manifestURL = parent.appendingPathComponent("launch_manifest.json")
        if FileManager.default.fileExists(atPath: manifestURL.path) {
            let manifestData = try Data(contentsOf: manifestURL)
            let manifestHash = SHA256.hash(data: manifestData).map { String(format: "%02x", $0) }.joined()
            let source = String(decoding: try Data(contentsOf: file), as: UTF8.self)
            guard source.contains(", '\(manifestHash)'))"),
                  let manifest = try JSONSerialization.jsonObject(with: manifestData) as? [String: Any],
                  let binding = manifest["business_binding"] as? [String: Any],
                  binding["plan_path"] as? String == status.planPath else {
                throw ResolveConsoleStartError.message("启动项目清单与已校验命令不匹配。")
            }
            bootstrapProjectName = binding["mode"] as? String == "first_assembly"
                ? "_mcp_Montage_Connection_" + String(name.suffix(32)) : nil
            if binding["mode"] == nil, let planPath = status.planPath {
                let receiptURL = URL(fileURLWithPath: planPath).deletingLastPathComponent().appendingPathComponent("resolve-receipt.json")
                guard receiptURL.resolvingSymlinksInPath() == receiptURL,
                      let hashes = binding["artifact_sha256"] as? [String: String] else {
                    throw ResolveConsoleStartError.message("启动项目回执路径无效。")
                }
                let bytes = try Data(contentsOf: receiptURL)
                guard hashes[receiptURL.path] == SHA256.hash(data: bytes).map({ String(format: "%02x", $0) }).joined(),
                      let receipt = try JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                      let project = receipt["project"] as? [String: Any],
                      let name = project["name"] as? String, !name.isEmpty,
                      name.count <= 256, !name.contains("\n"), !name.contains("\r") else {
                    throw ResolveConsoleStartError.message("已保存任务的项目名称或回执已改变。")
                }
                projectName = name
            } else { projectName = nil }
        } else { projectName = nil; bootstrapProjectName = nil }
    }

    var command: String {
        // JSON string encoding is also valid Python string syntax for these paths.
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.withoutEscapingSlashes]
        let quoted = String(data: try! encoder.encode(path), encoding: .utf8)!
        return "import pathlib,hashlib; _montage_launch_path=\(quoted); _montage_launch_bytes=pathlib.Path(_montage_launch_path).read_bytes(); assert hashlib.sha256(_montage_launch_bytes).hexdigest()=='\(digest)', 'launcher changed'; exec(compile(_montage_launch_bytes,_montage_launch_path,'exec'))"
    }

    static func isPythonReply(_ output: String, marker: String) -> Bool {
        let lines = output.components(separatedBy: .newlines)
        guard let at = lines.lastIndex(of: marker), at > 0 else { return false }
        return lines[at - 1] == "Py3> print('\(marker)')"
    }

    static func isLuaReply(_ output: String, marker: String) -> Bool {
        executedReply(output, prompt: "Lua", command: "print('\(marker)')", marker: marker)
    }

    static func executedReply(_ output: String, prompt: String, command: String, marker: String) -> Bool {
        let lines = output.components(separatedBy: .newlines)
        guard let at = lines.lastIndex(of: marker), at > 0 else { return false }
        return lines[at - 1] == "\(prompt)> \(command)"
    }

    static func throughLua(_ python: String) -> String {
        var equals = "="
        while python.contains("]" + equals + "]") { equals += "=" }
        return "assert(fusion or fu, 'native Fusion unavailable'); (fusion or fu):Execute([\(equals)[!Py3: \(python)]\(equals)])"
    }

    static let exactTextComparison = "(id of actualText) is equal to (id of expectedText)"
    static let projectSelectionScript = """
    on openSavedProject(expectedPID, expectedText)
        with timeout of 5 seconds
            tell application "System Events"
                set targetProcess to first application process whose frontmost is true
                if unix id of targetProcess is not expectedPID then error "Resolve is not frontmost"
                set targetWindow to value of attribute "AXFocusedWindow" of targetProcess
                set windowTitle to value of attribute "AXTitle" of targetWindow
                if windowTitle is not "项目管理器" and windowTitle is not "Project Manager" then error "Project manager changed"
                set targetInput to value of attribute "AXFocusedUIElement" of targetProcess
                if value of attribute "AXRole" of targetInput is not "AXTextField" then error "Search input changed"
                set actualText to value of attribute "AXValue" of targetInput
                if not (\(exactTextComparison)) then error "Search text changed"
                tell targetProcess to key code 48
                delay 0.1
                if (unix id of (first application process whose frontmost is true)) is not expectedPID then error "Frontmost changed"
                if value of attribute "AXTitle" of (value of attribute "AXFocusedWindow" of targetProcess) is not windowTitle then error "Window changed"
                tell targetProcess to key code 125
                delay 0.1
                if (unix id of (first application process whose frontmost is true)) is not expectedPID then error "Frontmost changed"
                if value of attribute "AXTitle" of (value of attribute "AXFocusedWindow" of targetProcess) is not windowTitle then error "Window changed"
                tell targetProcess to key code 36
            end tell
        end timeout
    end openSavedProject
    """
    static let confirmationScript = """
    on submitReturn(expectedPID, expectedText)
        with timeout of 3 seconds
            tell application "System Events"
                set targetProcess to first application process whose frontmost is true
                if unix id of targetProcess is not expectedPID then error "Resolve is not frontmost"
                set targetWindow to value of attribute "AXFocusedWindow" of targetProcess
                if value of attribute "AXSubrole" of targetWindow is not "AXFloatingWindow" then error "Console window changed"
                if value of attribute "AXTitle" of targetWindow is not "" then error "Console title changed"
                set targetInput to value of attribute "AXFocusedUIElement" of targetProcess
                if value of attribute "AXRole" of targetInput is not "AXTextArea" then error "Console input changed"
                set actualText to value of attribute "AXValue" of targetInput
                if not (\(exactTextComparison)) then error "Console text changed"
                tell targetProcess to key code 36
            end tell
        end timeout
    end submitReturn
    """
    static func confirmationEvent(pid: pid_t, text: String) -> NSAppleEventDescriptor {
        let event = NSAppleEventDescriptor.appleEvent(
            withEventClass: AEEventClass(kASAppleScriptSuite),
            eventID: AEEventID(kASSubroutineEvent), targetDescriptor: nil,
            returnID: AEReturnID(kAutoGenerateReturnID), transactionID: AETransactionID(kAnyTransactionID))
        event.setParam(NSAppleEventDescriptor(string: "submitreturn"), forKeyword: AEKeyword(keyASSubroutineName))
        let arguments = NSAppleEventDescriptor.list()
        arguments.insert(NSAppleEventDescriptor(int32: pid), at: 1)
        arguments.insert(NSAppleEventDescriptor(string: text), at: 2)
        event.setParam(arguments, forKeyword: AEKeyword(keyDirectObject))
        return event
    }

    var submissionURL: URL {
        URL(fileURLWithPath: path).deletingLastPathComponent()
            .appendingPathComponent("software-start-submitted.json")
    }
    func claimBootstrapCreation() throws {
        guard let name = bootstrapProjectName else {
            throw ResolveConsoleStartError.message("当前连接不允许创建空白连接项目。")
        }
        let url = URL(fileURLWithPath: path).deletingLastPathComponent()
            .appendingPathComponent("software-bootstrap-attempt.json")
        let bytes = try JSONSerialization.data(withJSONObject: [
            "project_name": name, "launcher_sha256": digest,
            "attempted_at": Date().timeIntervalSince1970
        ])
        do { try bytes.write(to: url, options: .withoutOverwriting) }
        catch { throw ResolveConsoleStartError.message("已保留空白连接项目的创建记录，不能重复创建；请检查原连接结果。") }
    }
    func claimSubmission() throws {
        let data = try JSONSerialization.data(withJSONObject: [
            "launcher_sha256": digest, "submitted_at": Date().timeIntervalSince1970
        ])
        do { try data.write(to: submissionURL, options: .withoutOverwriting) }
        catch { throw ResolveConsoleStartError.message("此会话已有启动提交记录。请刷新连接状态；若仍未启动，请先取消该空会话再准备新连接，不会重复发送命令。") }
    }
}

@MainActor
enum ResolveConsoleStarter {
    private static func fail(_ text: String) -> ResolveConsoleStartError { .message(text) }

    private static func attribute(_ node: AXUIElement, _ key: String) -> CFTypeRef? {
        var value: CFTypeRef?
        guard AXUIElementCopyAttributeValue(node, key as CFString, &value) == .success else { return nil }
        return value
    }
    private static func string(_ node: AXUIElement, _ key: String) -> String {
        attribute(node, key) as? String ?? ""
    }
    private static func elements(_ node: AXUIElement, _ key: String) -> [AXUIElement] {
        attribute(node, key) as? [AXUIElement] ?? []
    }
    private static func descendants(_ node: AXUIElement, limit: Int = 300) -> [AXUIElement] {
        var queue = [node], result: [AXUIElement] = []
        while !queue.isEmpty && result.count < limit {
            let next = queue.removeFirst()
            result.append(next)
            queue.append(contentsOf: elements(next, kAXChildrenAttribute))
        }
        return result
    }
    private static func isSettable(_ node: AXUIElement, _ key: String) -> Bool? {
        var result = DarwinBoolean(false)
        guard AXUIElementIsAttributeSettable(node, key as CFString, &result) == .success else { return nil }
        return result.boolValue
    }
    private static func set(_ node: AXUIElement, _ key: String, _ value: CFTypeRef) throws {
        guard AXUIElementSetAttributeValue(node, key as CFString, value) == .success else {
            throw fail("Resolve 控制台拒绝输入或焦点设置，未发送启动命令。")
        }
    }
    private static func console(_ app: AXUIElement) -> (AXUIElement, AXUIElement, AXUIElement)? {
        var matches: [(AXUIElement, AXUIElement, AXUIElement)] = []
        for window in elements(app, kAXWindowsAttribute) {
            guard string(window, kAXSubroleAttribute) == kAXFloatingWindowSubrole,
                  string(window, kAXTitleAttribute).isEmpty else { continue }
            let texts = descendants(window).filter { string($0, kAXRoleAttribute) == kAXTextAreaRole }
            let inputs = texts.filter { isSettable($0, kAXValueAttribute) == true }
            let outputs = texts.filter { isSettable($0, kAXValueAttribute) == false }
            if inputs.count == 1 && outputs.count == 1 {
                matches.append((window, inputs[0], outputs[0]))
            }
        }
        return matches.count == 1 ? matches[0] : nil
    }
    private static func openConsole(_ app: AXUIElement) throws {
        guard let menu = attribute(app, kAXMenuBarAttribute),
              CFGetTypeID(menu) == AXUIElementGetTypeID() else {
            throw fail("无法读取 Resolve 菜单，请确认 Resolve 已打开项目。")
        }
        let bar = unsafeBitCast(menu, to: AXUIElement.self)
        let workspace = elements(bar, kAXChildrenAttribute).filter {
            ["工作区", "Workspace"].contains(string($0, kAXTitleAttribute))
        }
        guard workspace.count == 1 else { throw fail("未找到 Resolve 工作区菜单。") }
        _ = AXUIElementPerformAction(workspace[0], kAXPressAction as CFString)
        let items = descendants(workspace[0]).filter {
            ["控制台", "Console"].contains(string($0, kAXTitleAttribute))
                && string($0, kAXRoleAttribute) == kAXMenuItemRole
        }
        guard items.count == 1,
              AXUIElementPerformAction(items[0], kAXPressAction as CFString) == .success else {
            throw fail("Resolve 未提供可操作的控制台菜单。")
        }
    }
    private static func openBoundProjectIfManager(_ app: AXUIElement, launch: ResolveConsoleLaunch,
            pid: pid_t, validateSelection: @MainActor () throws -> Void) async throws {
        let managers = elements(app, kAXWindowsAttribute).filter {
            ["项目管理器", "Project Manager"].contains(string($0, kAXTitleAttribute))
        }
        guard !managers.isEmpty else { return }
        guard managers.count == 1 else {
            throw fail("无法唯一确定项目管理器，未继续连接。")
        }
        if let name = launch.bootstrapProjectName {
            try await createBootstrapProject(app, manager: managers[0], launch: launch,
                name: name, pid: pid, validateSelection: validateSelection)
            return
        }
        guard let name = launch.projectName else {
            throw fail("项目管理器中没有可自动恢复的已保存任务绑定，未打开其他项目。")
        }
        let window = managers[0]
        guard !elements(app, kAXWindowsAttribute).contains(where: {
            string($0, kAXSubroleAttribute) == kAXStandardWindowSubrole
                && !string($0, kAXTitleAttribute).isEmpty
                && !["项目管理器", "Project Manager"].contains(string($0, kAXTitleAttribute))
        }) else { throw fail("另一个项目仍然打开，已保留；不会通过项目管理器自动切换。") }
        func labelled(_ node: AXUIElement, _ names: [String]) -> Bool {
            names.contains(string(node, kAXTitleAttribute)) || names.contains(string(node, kAXDescriptionAttribute))
        }
        let list = descendants(window).filter { labelled($0, ["列表视图", "List View"]) }
        guard list.count == 1 else { throw fail("无法确认项目管理器的列表视图。") }
        if (attribute(list[0], kAXValueAttribute) as? NSNumber)?.intValue != 1 {
            guard AXUIElementPerformAction(list[0], kAXPressAction as CFString) == .success else { throw fail("无法打开项目列表。") }
        }
        let search = descendants(window).filter { string($0, kAXRoleAttribute) == kAXCheckBoxRole && labelled($0, ["搜索", "Search"]) }
        guard search.count == 1 else { throw fail("无法确认项目管理器搜索控件。") }
        if (attribute(search[0], kAXValueAttribute) as? NSNumber)?.intValue != 1 {
            guard AXUIElementPerformAction(search[0], kAXPressAction as CFString) == .success else { throw fail("无法打开项目搜索。") }
        }
        try await Task.sleep(for: .milliseconds(200))
        try validateSelection()
        let fields = descendants(window).filter { string($0, kAXRoleAttribute) == kAXTextFieldRole && isSettable($0, kAXValueAttribute) == true }
        let filters = descendants(window).filter { string($0, kAXRoleAttribute) == kAXComboBoxRole }
        guard fields.count == 1, filters.count == 1,
              ["名称", "Name"].contains(string(filters[0], kAXValueAttribute)) || ["名称", "Name"].contains(string(filters[0], kAXTitleAttribute)) else {
            throw fail("项目搜索必须按名称筛选，未选择项目。")
        }
        try set(fields[0], kAXFocusedAttribute, kCFBooleanTrue)
        try set(fields[0], kAXValueAttribute, name as CFString)
        try await Task.sleep(for: .milliseconds(300))
        try validateSelection()
        let script = NSAppleScript(source: ResolveConsoleLaunch.projectSelectionScript)!
        let event = ResolveConsoleLaunch.confirmationEvent(pid: pid, text: name)
        event.setParam(NSAppleEventDescriptor(string: "opensavedproject"), forKeyword: AEKeyword(keyASSubroutineName))
        var error: NSDictionary?
        _ = script.executeAppleEvent(event, error: &error)
        if let error {
            let code = (error[NSAppleScript.errorNumber] as? NSNumber)?.intValue ?? 0
            let detail = String((error[NSAppleScript.errorMessage] as? String ?? "unknown").prefix(200))
            throw fail("项目选择未完成（\(code)：\(detail)），未继续连接。")
        }
        for _ in 0..<120 {
            try await Task.sleep(for: .milliseconds(250))
            try validateSelection()
            if elements(app, kAXWindowsAttribute).contains(where: { string($0, kAXTitleAttribute) == name }) { return }
        }
        throw fail("未打开回执绑定的项目，连接已停止。")
    }

    private static func createBootstrapProject(_ app: AXUIElement, manager: AXUIElement,
            launch: ResolveConsoleLaunch, name: String, pid: pid_t,
            validateSelection: @MainActor () throws -> Void) async throws {
        func guardManager(allowDialog: Bool) throws {
            try Task.checkCancellation()
            try validateSelection()
            guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid else {
                throw fail("Resolve 前台已改变，未创建连接项目。")
            }
            let nodes = descendants(manager)
            let local = nodes.filter { string($0, kAXRoleAttribute) == kAXCheckBoxRole && ["本地", "Local"].contains(string($0, kAXTitleAttribute)) }
            guard local.count == 1, (attribute(local[0], kAXValueAttribute) as? NSNumber)?.intValue == 1 else {
                throw fail("无法证明当前项目库为本地，未创建连接项目。")
            }
            let allowed = ["项目管理器", "Project Manager"] + (allowDialog ? ["新建项目", "Create New Project", "New Project"] : [])
            guard !elements(app, kAXWindowsAttribute).contains(where: {
                let title = string($0, kAXTitleAttribute)
                return !title.isEmpty && !allowed.contains(title)
            }) else { throw fail("已有其他项目或窗口打开，未创建连接项目。") }
        }
        try guardManager(allowDialog: false)
        let buttons = descendants(manager).filter { string($0, kAXRoleAttribute) == kAXButtonRole && ["新建项目", "New Project"].contains(string($0, kAXTitleAttribute)) }
        guard buttons.count == 1,
              AXUIElementPerformAction(buttons[0], kAXPressAction as CFString) == .success else {
            throw fail("无法打开新建连接项目窗口。")
        }
        try await Task.sleep(for: .milliseconds(300))
        try guardManager(allowDialog: true)
        let dialogs = elements(app, kAXWindowsAttribute).filter { ["新建项目", "Create New Project", "New Project"].contains(string($0, kAXTitleAttribute)) }
        guard dialogs.count == 1 else { throw fail("无法唯一确定新建项目窗口。") }
        let fields = descendants(dialogs[0]).filter { string($0, kAXRoleAttribute) == kAXTextFieldRole && isSettable($0, kAXValueAttribute) == true }
        let create = descendants(dialogs[0]).filter { string($0, kAXRoleAttribute) == kAXButtonRole && ["创建", "Create"].contains(string($0, kAXTitleAttribute)) }
        guard fields.count == 2, create.count == 1 else { throw fail("新建项目窗口结构不匹配，未创建。") }
        let mediaPath = string(fields[1], kAXValueAttribute)
        guard mediaPath.hasPrefix("/"), !string(fields[0], kAXValueAttribute).hasPrefix("/") else {
            throw fail("无法区分项目名称和媒体位置，未创建。")
        }
        try set(fields[0], kAXValueAttribute, name as CFString)
        try guardManager(allowDialog: true)
        guard string(fields[0], kAXValueAttribute) == name, string(fields[1], kAXValueAttribute) == mediaPath else {
            throw fail("新项目名称或媒体位置发生变化，未创建。")
        }
        try launch.claimBootstrapCreation()
        guard AXUIElementPerformAction(create[0], kAXPressAction as CFString) == .success else {
            throw fail("连接项目创建结果不确定，记录已保留，不会重复创建。")
        }
        for _ in 0..<120 {
            try await Task.sleep(for: .milliseconds(250))
            try Task.checkCancellation()
            try validateSelection()
            if elements(app, kAXWindowsAttribute).contains(where: { string($0, kAXTitleAttribute) == name }) { return }
        }
        throw fail("未确认空白连接项目已打开，记录已保留，不会重复创建。")
    }

    private enum SubmissionRoute: String { case axConfirm, systemEvents }
    private static func submissionRoute(_ input: AXUIElement) -> SubmissionRoute {
        var actions: CFArray?
        if AXUIElementCopyActionNames(input, &actions) == .success,
           (actions as? [String])?.contains(kAXConfirmAction as String) == true {
            return .axConfirm
        }
        return .systemEvents
    }
    private static func send(_ text: String, app: AXUIElement,
                             window: AXUIElement, input: AXUIElement, pid: pid_t,
                             route: SubmissionRoute,
                             recoveryLaunch: ResolveConsoleLaunch? = nil,
                             validateSelection: @MainActor () throws -> Void) async throws {
        guard let existing = attribute(input, kAXValueAttribute) as? String else {
            throw fail("无法读取控制台输入，未发送命令。")
        }
        var oldProbe: CancelledConsoleProbe?
        if !existing.isEmpty, let recoveryLaunch {
            oldProbe = try CancelledConsoleProbe.find(text: existing,
                workDirectory: URL(fileURLWithPath: recoveryLaunch.path).deletingLastPathComponent().deletingLastPathComponent())
        }
        guard existing.isEmpty || oldProbe != nil else {
            throw fail("控制台输入框已有内容，已保留。请清空或执行原内容后再启动。")
        }
        func focusedCorrectly() -> Bool {
            guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid,
                  let focusedWindow = attribute(app, kAXFocusedWindowAttribute),
                  CFEqual(focusedWindow, window),
                  let focused = attribute(app, kAXFocusedUIElementAttribute) else { return false }
            return CFEqual(focused, input)
        }
        // Raising a floating console can precede the native focus update.
        // Retry only focus acquisition while input is unchanged, never text or Return.
        for _ in 0..<10 {
            try Task.checkCancellation()
            try validateSelection()
            guard let currentInput = attribute(input, kAXValueAttribute) as? String,
                  currentInput == existing else {
                throw fail("控制台输入内容已改变，已保留；未输入命令。")
            }
            if focusedCorrectly() { break }
            guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid else { break }
            guard AXUIElementPerformAction(window, kAXRaiseAction as CFString) == .success else { break }
            if isSettable(window, kAXFocusedAttribute) == true {
                try set(window, kAXFocusedAttribute, kCFBooleanTrue)
            }
            try set(input, kAXFocusedAttribute, kCFBooleanTrue)
            try await Task.sleep(for: .milliseconds(120))
        }
        try Task.checkCancellation()
        try validateSelection()
        guard let latest = attribute(input, kAXValueAttribute) as? String, latest == existing else {
            throw fail("控制台输入内容已改变，已保留；未输入命令。")
        }
        guard focusedCorrectly() else {
            let front = NSWorkspace.shared.frontmostApplication?.processIdentifier == pid
            let windowMatch = attribute(app, kAXFocusedWindowAttribute).map { CFEqual($0, window) } ?? false
            let inputMatch = attribute(app, kAXFocusedUIElementAttribute).map { CFEqual($0, input) } ?? false
            throw fail("无法确认控制台输入焦点，未发送命令（前台：\(front)，窗口：\(windowMatch)，输入框：\(inputMatch)）。")
        }
        if let oldProbe, let recoveryLaunch {
            try oldProbe.revalidate()
            try Task.checkCancellation()
            try validateSelection()
            guard focusedCorrectly(), string(input, kAXValueAttribute) == existing else {
                throw fail("控制台焦点或旧探针已改变，未清理输入。")
            }
            try set(input, kAXValueAttribute, "" as CFString)
            guard let cleared = attribute(input, kAXValueAttribute) as? String, cleared.isEmpty else {
                throw fail("旧探针清理未确认，未发送命令。")
            }
            try oldProbe.recordCleared(in: URL(fileURLWithPath: recoveryLaunch.path).deletingLastPathComponent())
        }
        guard focusedCorrectly(), let empty = attribute(input, kAXValueAttribute) as? String, empty.isEmpty else {
            throw fail("控制台焦点或输入已改变，未发送命令。")
        }
        try set(input, kAXValueAttribute, text as CFString)
        guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid,
              string(input, kAXValueAttribute) == text,
              let focusedWindow = attribute(app, kAXFocusedWindowAttribute),
              CFEqual(focusedWindow, window),
              let focused = attribute(app, kAXFocusedUIElementAttribute),
              CFEqual(focused, input) else {
            throw fail("控制台焦点或文本已改变，未按回车；请检查输入框。")
        }
        try Task.checkCancellation()
        try validateSelection()
        if route == .axConfirm {
            guard AXUIElementPerformAction(input, kAXConfirmAction as CFString) == .success else {
                throw fail("控制台确认动作结果不确定，未重复发送。请刷新连接状态。")
            }
            return
        }
        // Fixed script and Return. Pass expected text as data, never script source.
        // Recheck the actual target inside System Events immediately before Return.
        guard let script = NSAppleScript(source: ResolveConsoleLaunch.confirmationScript) else {
            throw fail("无法创建固定控制台确认动作，未发送回车。")
        }
        var error: NSDictionary?
        let event = ResolveConsoleLaunch.confirmationEvent(pid: pid, text: text)
        _ = script.executeAppleEvent(event, error: &error)
        if let error {
            let code = (error[NSAppleScript.errorNumber] as? NSNumber)?.intValue ?? 0
            if code == -1743 {
                throw fail("系统未允许当前候选软件自动化控制 System Events；未重复发送回车。")
            }
            throw fail("控制台确认动作结果不确定（\(code)），未重复发送。请刷新连接状态。")
        }
    }

    static func openInstalledResolve() async throws {
        let bundleID = "com.blackmagic-design.DaVinciResolve"
        let existing = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID)
        guard existing.count <= 1 else { throw fail("检测到多个 Resolve 实例，请先保留一个实例。") }
        if let running = existing.first {
            try await activateExisting(running)
            return
        }
        guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID),
              Bundle(url: url)?.bundleIdentifier == bundleID else {
            throw fail("未找到已安装的 DaVinci Resolve，请检查本机安装。")
        }
        let configuration = NSWorkspace.OpenConfiguration()
        configuration.activates = true
        configuration.createsNewApplicationInstance = false
        configuration.addsToRecentItems = false
        let running = try await NSWorkspace.shared.openApplication(at: url, configuration: configuration)
        guard running.bundleIdentifier == bundleID, !running.isTerminated else {
            throw fail("Resolve 未能启动，请检查启动窗口。")
        }
    }

    private static func activateExisting(_ running: NSRunningApplication) async throws {
        try Task.checkCancellation()
        guard !running.isTerminated, let url = running.bundleURL else {
            throw fail("原 Resolve 进程已退出，未输入命令。")
        }
        let configuration = NSWorkspace.OpenConfiguration()
        configuration.activates = true
        configuration.createsNewApplicationInstance = false
        configuration.allowsRunningApplicationSubstitution = false
        configuration.addsToRecentItems = false
        let activated = try await NSWorkspace.shared.openApplication(at: url, configuration: configuration)
        try Task.checkCancellation()
        guard activated.processIdentifier == running.processIdentifier, !running.isTerminated else {
            throw fail("Resolve 进程已改变，未向新实例输入命令。")
        }
        for _ in 0..<30 {
            if running.isActive && NSWorkspace.shared.frontmostApplication?.processIdentifier == running.processIdentifier {
                break
            }
            try await Task.sleep(for: .milliseconds(100))
        }
        guard running.isActive,
              NSWorkspace.shared.frontmostApplication?.processIdentifier == running.processIdentifier else {
            throw fail("Resolve 尚未成为前台应用，未输入命令。请检查是否有系统窗口遮挡。")
        }
    }

    // A floating-window hint only ends the UI readiness wait. The existing
    // unique console shape, input protection and native receipts still gate writes.
    static func startupInterfaceReady(focusedTitle: String?, focusedSubrole: String?,
                                      focusedRole: String? = nil, projectName: String?, windowTitles: () -> [String?]) -> Bool {
        if focusedSubrole == kAXFloatingWindowSubrole, focusedTitle == "" { return true }
        // An existing project is also enough UI to attempt opening the console.
        // This does not assert that its name/ID matches the task or permit a
        // project switch; the native host still validates the bound context.
        if focusedRole == kAXWindowRole, focusedSubrole == kAXStandardWindowSubrole,
           let focusedTitle, !focusedTitle.isEmpty { return true }
        return windowTitles().contains { title in
            guard let title else { return false }
            return ["项目管理器", "Project Manager"].contains(title)
                || (projectName != nil && title == projectName)
        }
    }

    static func waitForStartupInterface(now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        isReady: () -> Bool, validate: () throws -> Void,
        sleep: () async throws -> Void = { try await Task.sleep(for: .milliseconds(250)) }) async throws {
        let deadline = now() + 30
        while true {
            try Task.checkCancellation()
            try validate()
            guard now() < deadline else { throw fail("Resolve 界面尚未就绪，未输入启动命令。请稍后从软件重试连接。") }
            let ready = isReady()
            try Task.checkCancellation()
            try validate()
            // AX IPC time counts toward the budget; it is not extra to 120 sleeps.
            guard now() < deadline else { throw fail("Resolve 界面响应超时，未输入启动命令。请稍后从软件重试连接。") }
            if ready { return }
            try await sleep()
        }
    }

    /// One submission only; the caller must confirm a host receipt, then inspect_live.
    static func start(_ launch: ResolveConsoleLaunch,
                      validateSelection: @MainActor () throws -> Void) async throws {
        try validateSelection()
        guard !FileManager.default.fileExists(atPath: launch.submissionURL.path) else {
            throw fail("本会话已经提交过启动命令。请刷新状态，或取消未启动会话后重新准备。")
        }
        let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        guard AXIsProcessTrustedWithOptions(options) else {
            throw fail("首次启动需在 macOS「系统设置 → 隐私与安全性 → 辅助功能」允许此候选软件，然后回到这里再次点击“启动并核验连接”。")
        }
        if NSRunningApplication.runningApplications(withBundleIdentifier: "com.blackmagic-design.DaVinciResolve").isEmpty {
            try await openInstalledResolve()
        }
        try validateSelection()
        let running = NSRunningApplication.runningApplications(withBundleIdentifier:
            "com.blackmagic-design.DaVinciResolve")
        guard running.count == 1, let running = running.first, !running.isTerminated else {
            throw fail("请先打开 Resolve 和当前任务的测试项目；软件不会自动切换或保存项目。")
        }
        let app = AXUIElementCreateApplication(running.processIdentifier)
        AXUIElementSetMessagingTimeout(app, 2)
        // An already-open console need not expose the main project's title.
        // Read its focused-window hint first, without walking AXWindows.
        try await waitForStartupInterface(isReady: {
            let focused: AXUIElement? = attribute(app, kAXFocusedWindowAttribute).flatMap {
                CFGetTypeID($0) == AXUIElementGetTypeID() ? ($0 as! AXUIElement) : nil
            }
            return startupInterfaceReady(
                focusedTitle: focused.flatMap { attribute($0, kAXTitleAttribute) as? String },
                focusedSubrole: focused.flatMap { attribute($0, kAXSubroleAttribute) as? String },
                focusedRole: focused.flatMap { attribute($0, kAXRoleAttribute) as? String },
                projectName: launch.projectName,
                windowTitles: { elements(app, kAXWindowsAttribute).prefix(16).map {
                    attribute($0, kAXTitleAttribute) as? String
                } })
        }, validate: {
            try validateSelection()
            guard !running.isTerminated else { throw fail("Resolve 已退出，未输入启动命令。") }
        })
        try await activateExisting(running)
        try validateSelection()
        try await openBoundProjectIfManager(app, launch: launch, pid: running.processIdentifier, validateSelection: validateSelection)
        var target = console(app)
        for attempt in 0..<120 where target == nil {
            try Task.checkCancellation()
            try validateSelection()
            if attempt % 10 == 0 { try? openConsole(app) }
            try await Task.sleep(for: .milliseconds(250))
            target = console(app)
        }
        guard let (window, input, output) = target else {
            throw fail("Resolve 没有显示可识别的控制台，未输入命令。请在 Resolve 检查控制台状态。")
        }
        guard AXUIElementPerformAction(window, kAXRaiseAction as CFString) == .success else {
            throw fail("无法将 Resolve 控制台置前，未输入命令。")
        }
        try Task.checkCancellation()
        try validateSelection()
        let marker = "MONTAGE_START_CHECK_" + UUID().uuidString.replacingOccurrences(of: "-", with: "")
        let route = submissionRoute(input)
        if route == .systemEvents {
            // Obtain OS consent before putting executable text in the console.
            var permissionError: NSDictionary?
            guard let permissionCheck = NSAppleScript(source: """
                with timeout of 30 seconds
                    tell application "System Events"
                        get unix id of first application process whose unix id is \(running.processIdentifier)
                    end tell
                end timeout
                """) else {
                throw fail("无法检查系统自动化权限。")
            }
            _ = permissionCheck.executeAndReturnError(&permissionError)
            guard permissionError == nil else {
                throw fail("当前候选软件尚未获准自动化控制 System Events；未输入控制台命令。")
            }
            try Task.checkCancellation()
            try validateSelection()
            try await activateExisting(running)
            try validateSelection()
            guard AXUIElementPerformAction(window, kAXRaiseAction as CFString) == .success else {
                throw fail("无法重新确认控制台窗口，未输入命令。")
            }
        }
        let probeReceipt = URL(fileURLWithPath: launch.path).deletingLastPathComponent()
            .appendingPathComponent("software-probe-\(marker).json")
        func recordProbe(_ phase: String) throws {
            let data = try JSONSerialization.data(withJSONObject: [
                "marker": marker, "route": route.rawValue,
                "phase": phase,
                "at": Date().timeIntervalSince1970
            ])
            try data.write(to: probeReceipt, options: .atomic)
        }
        try recordProbe("prepared")
        try await send("print('\(marker)')", app: app, window: window, input: input,
                       pid: running.processIdentifier, route: route, recoveryLaunch: launch, validateSelection: validateSelection)
        try recordProbe("submitted_once")
        var verified = false
        var useLua = false
        for _ in 0..<40 {
            try await Task.sleep(for: .milliseconds(100))
            if ResolveConsoleLaunch.isPythonReply(string(output, kAXValueAttribute), marker: marker) {
                verified = true
                break
            }
            if ResolveConsoleLaunch.isLuaReply(string(output, kAXValueAttribute), marker: marker) {
                useLua = true
                break
            }
        }
        if useLua {
            let nativeMarker = marker + "_NATIVE_PYTHON"
            let probe = ResolveConsoleLaunch.throughLua("assert globals().get('resolve') is not None and globals().get('bmd') is not None; assert resolve.GetVersionString(); print('\(nativeMarker)')")
            try await send(probe, app: app, window: window, input: input,
                           pid: running.processIdentifier, route: route, validateSelection: validateSelection)
            for _ in 0..<80 {
                try await Task.sleep(for: .milliseconds(100))
                if ResolveConsoleLaunch.executedReply(string(output, kAXValueAttribute),
                        prompt: "Lua", command: probe, marker: nativeMarker) {
                    verified = true
                    break
                }
            }
        }
        try recordProbe(verified ? "python_reply_verified" : "no_reply")
        guard verified else {
            if string(input, kAXValueAttribute) == "print('\(marker)')" {
                throw fail("控制台确认按键未执行只读探针，探针已保留；尚未提交启动命令。不是 Py3 已被证实错误，请检查前台和键盘输入权限。")
            }
            throw fail("未取得 Resolve 内部 Python 的真实对象回执，启动已安全停止；未提交或重试连接命令。")
        }
        try Task.checkCancellation()
        try validateSelection()
        try launch.claimSubmission()
        try await send(useLua ? ResolveConsoleLaunch.throughLua(launch.command) : launch.command, app: app, window: window, input: input,
                       pid: running.processIdentifier, route: route, validateSelection: validateSelection)
    }
}
