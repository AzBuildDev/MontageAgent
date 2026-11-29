import SwiftUI
import AppKit

struct MontageRuntimeSetupView: View {
    @EnvironmentObject private var app: AppModel
    @EnvironmentObject private var chat: ClaudeChatModel
    @EnvironmentObject private var runtime: ClaudeAppRuntime
    @Environment(\.dismiss) private var dismiss
    @StateObject private var setup = MontageRuntimeSetupModel()
    @State private var operation: MontageRuntimeOperation = .reusePython
    @State private var python = ""
    @State private var profile = "beats"
    @State private var npm = ""
    @State private var wheels = ""
    @State private var allowDownloads = false
    @State private var pending: MontageRuntimeRequest?
    @State private var confirming = false
    @State private var error: String?
    @State private var activeOperation: MontageRuntimeOperation?

    private var busy: Bool {
        app.isBusy || app.isCheckingEnvironment || chat.isRunning || app.referenceVisionJob.isRunning
            || app.candidateReviewJob.isRunning || app.phase18BWorkflow.isRunning
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("准备运行环境").font(.title2)
            Text(app.configuration.workspaceRoot).font(.caption).textSelection(.enabled)
            Text("仅用于已安装的工作区。准备版本绑定的依赖，不下载模型、不复制 API Key、不操作 Resolve 或数据库。已有环境与任务保留。")
                .font(.callout).foregroundStyle(.secondary)
            Group {
                Picker("操作", selection: $operation) {
                    ForEach(MontageRuntimeOperation.allCases.filter { $0 != .selectPython }) { value in
                        Text(value.title).tag(value)
                    }
                }
                path("用于运行安装器的 Python / 已有环境 Python", value: $python, directory: false)
                if operation != .node {
                    Picker("Python 依赖", selection: $profile) {
                        Text("App 基础与本地视觉依赖").tag("app")
                        Text("上述依赖 + 本地节拍检测").tag("beats")
                    }
                    Text("已有版本绑定的配置不能就地更换。复用只验证固定依赖，不向已有环境安装软件。")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if operation == .createPython { path("可选本地 wheels 文件夹", value: $wheels, directory: true) }
                if operation == .node { path("已有 npm CLI 文件", value: $npm, directory: false) }
                if operation == .createPython || operation == .node {
                    Toggle("允许本次依赖下载", isOn: $allowDownloads)
                    Text(operation == .node
                         ? "关闭时仅使用本地 npm 缓存并禁用安装脚本；开启允许 npm 下载及依赖安装脚本。核心依赖就绪不代表所有可选原生功能通过验收。"
                         : "关闭时仅使用本地 wheels；开启允许从 PyPI 下载依赖 wheel。需要已有 arm64 CPython 3.12+，不会下载 Python 或模型权重。")
                        .font(.caption).foregroundStyle(.secondary)
                }
                HStack {
                    Button("检查并准备…") { confirm(operation) }.disabled(busy || setup.isRunning)
                    Button("切换到已准备的 Python…") { confirm(.selectPython) }.disabled(busy || setup.isRunning)
                }
                Text("准备与切换分开确认。切换只更新本工作区生成的 Python 路径和 App 的 Python 设置；不改变素材、索引、运行根目录或 CLI。")
                    .font(.caption).foregroundStyle(.secondary)
            }.disabled(setup.isRunning)
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            if let request = setup.successfulRequest {
                Label(request.operation == .selectPython ? "已切换到版本绑定的 Python"
                      : request.operation == .node ? "Node 核心依赖已准备；可选原生功能需单独验证"
                      : "Python 验证与准备已完成；本次操作未切换设置", systemImage: "checkmark.circle")
                if request.operation == .selectPython {
                    Text(app.configuration.pythonExecutable).font(.caption).textSelection(.enabled)
                }
            }
            if setup.isRunning {
                HStack {
                    ProgressView().controlSize(.small)
                    Text("正在\(activeOperation?.title ?? "准备")；最长等待一小时。")
                    if activeOperation != .selectPython { Button("停止本次准备") { setup.cancel() } }
                }
                Button("查看实时依赖日志文件夹") {
                    NSWorkspace.shared.open(URL(fileURLWithPath: app.configuration.workspaceRoot + "/.montage-release/runtime-logs"))
                }
            }
            if !setup.output.isEmpty {
                ScrollView { Text(setup.output).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading) }.frame(height: 140)
            }
            if let log = setup.logPath { Button("查看完整回执日志") { NSWorkspace.shared.selectFile(log, inFileViewerRootedAtPath: "") } }
            HStack { Spacer(); Button("关闭") { dismiss() }.disabled(setup.isRunning || app.isPreparingRuntime) }
        }
        .padding(24).frame(width: 800)
        .interactiveDismissDisabled(setup.isRunning || app.isPreparingRuntime)
        .onChange(of: operation) { _, _ in setup.clearResultStatus() }
        .onChange(of: python) { _, _ in setup.clearResultStatus() }
        .onChange(of: profile) { _, _ in setup.clearResultStatus() }
        .onChange(of: npm) { _, _ in setup.clearResultStatus() }
        .onChange(of: wheels) { _, _ in setup.clearResultStatus() }
        .onChange(of: allowDownloads) { _, _ in setup.clearResultStatus() }
        .onAppear {
            python = app.configuration.pythonExecutable
            let root = URL(fileURLWithPath: app.configuration.workspaceRoot)
            if let data = try? Data(contentsOf: root.appendingPathComponent(".claude/montage-mcp.json")),
               let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let servers = value["mcpServers"] as? [String: Any],
               let advanced = servers["davinci-resolve-advanced"] as? [String: Any], let node = advanced["command"] as? String {
                npm = URL(fileURLWithPath: node).deletingLastPathComponent().appendingPathComponent("npm").path
            }
            if let data = try? Data(contentsOf: root.appendingPathComponent(".montage-release/active/PYTHON_RUNTIME.json")),
               let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any], let saved = value["profile"] as? String,
               ["app", "beats"].contains(saved) { profile = saved }
        }
        .alert("确认运行环境操作？", isPresented: $confirming) {
            Button("取消", role: .cancel) { pending = nil }
            Button(pending?.operation == .selectPython ? "切换 Python" : "准备") {
                guard let request = pending, !busy else { error = "当前任务仍在运行，请稍后重新确认"; pending = nil; return }
                pending = nil; activeOperation = request.operation
                Task {
                    await app.prepareRuntime(request, using: setup, runtime: runtime)
                    activeOperation = nil
                    if let notice = app.message { error = notice }
                    if setup.successfulRequest != nil { await app.checkEnvironment() }
                }
            }
        } message: {
            Text("\(pending?.operation.title ?? "")\n工作区：\(pending?.workspace ?? "")\n版本：\(pending?.version ?? "")\nPython：\(pending?.python ?? "")\n下载：\(pending?.allowDownloads == true ? "允许本次依赖下载" : "不允许")\n暂时关闭本 App 的空闲对话连接，聊天记录保留；其他工作进程不会被关闭。准备不切换环境，切换不自动开始剪辑。")
        }
    }

    private func confirm(_ operation: MontageRuntimeOperation) {
        do {
            let request = MontageRuntimeRequest(configuration: app.configuration,
                version: try MontageRuntimeRequest.activeVersion(workspace: app.configuration.workspaceRoot),
                operation: operation, python: python, profile: profile, npm: npm, wheels: wheels,
                allowDownloads: allowDownloads && (operation == .createPython || operation == .node))
            pending = try request.validated(); error = nil; confirming = true
        } catch { self.error = error.localizedDescription }
    }

    private func path(_ title: String, value: Binding<String>, directory: Bool) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title).font(.caption).foregroundStyle(.secondary)
            HStack {
                TextField(title, text: value).textFieldStyle(.roundedBorder)
                Button("选择") {
                    let panel = NSOpenPanel(); panel.canChooseDirectories = directory; panel.canChooseFiles = !directory
                    panel.allowsMultipleSelection = false
                    panel.begin { response in if response == .OK, let url = panel.url { value.wrappedValue = url.path } }
                }.accessibilityLabel("选择\(title)")
            }
        }
    }
}
