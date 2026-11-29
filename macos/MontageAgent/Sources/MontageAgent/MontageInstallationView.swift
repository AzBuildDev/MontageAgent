import SwiftUI
import AppKit

struct MontageInstallationView: View {
    @EnvironmentObject private var app: AppModel
    @EnvironmentObject private var chat: ClaudeChatModel
    @EnvironmentObject private var runtime: ClaudeAppRuntime
    @Environment(\.dismiss) private var dismiss
    @StateObject private var installer = MontageInstallationModel()
    @State private var release = ""
    @State private var workspace = ""
    @State private var python = ""
    @State private var node = ""
    @State private var pending: MontageInstallationRequest?
    @State private var showInstallConfirmation = false
    @State private var showUseConfirmation = false
    @State private var validationError: String?
    @State private var source = ""
    @State private var activateRetrieval = false
    @State private var pendingConfiguration: AppConfiguration?
    var migrating = false

    private var busy: Bool {
        app.isBusy || app.isCheckingEnvironment || chat.isRunning || app.referenceVisionJob.isRunning
            || app.candidateReviewJob.isRunning || app.phase18BWorkflow.isRunning
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(migrating ? "迁移到新工作区" : "安装到新工作区").font(.title2)
            Text(migrating
                 ? "复制旧数据到独立历史目录，保留旧工作区。新任务列表为空，不恢复旧审批。私人配置只归档不启用，运行环境与外部素材不复制。迁移后仍需配置依赖与项目恢复。"
                 : "使用已有 Python 和 Node，不下载模型、不复制 API Key，不改当前项目或数据库。安装后可在设置中准备依赖，再配置引擎、素材和索引。")
                .font(.callout).foregroundStyle(.secondary)
            if let receipt = installer.receipt {
                Label("已安装版本 \(receipt.activeVersion)", systemImage: "checkmark.circle")
                Text(receipt.workspaceRoot).textSelection(.enabled)
                HStack {
                    Button("在 Finder 查看") { NSWorkspace.shared.selectFile(receipt.appPath, inFileViewerRootedAtPath: receipt.workspaceRoot) }
                    Button("使用此工作区…") { showUseConfirmation = true }.disabled(busy)
                }
                if let migration = receipt.migration {
                    Label("数据已归档，历史项目尚未恢复制作", systemImage: "archivebox")
                    Text(migration.retrievalActivated ? "只读索引已复制并启用新路径；不代表模型、素材或搜索已验证。" : "索引保留在历史目录，尚未启用。")
                        .font(.caption).foregroundStyle(.secondary)
                    Button("查看迁移历史文件") {
                        NSWorkspace.shared.open(URL(fileURLWithPath: receipt.workspaceRoot + "/" + migration.historyRelativePath))
                    }
                }
                Text(migrating ? "使用后会切换到空的新任务列表；历史文件和私人配置只归档，旧工作区与现有 CLI 路径保留。"
                     : "使用后会切换当前任务视图，保留旧工作区文件；现有 CLI 路径保留，API 配置不会复制。")
                    .font(.caption).foregroundStyle(.secondary)
            } else {
                path("解压后的发布包", value: $release, directory: true)
                if migrating {
                    path("旧工作区原始目录", value: $source, directory: true)
                    Toggle("同时验证并启用旧工作区的 Retrieval v2 索引副本", isOn: $activateRetrieval)
                        .disabled(installer.isInstalling)
                }
                Text("新工作区（不能已经存在）").font(.caption).foregroundStyle(.secondary)
                HStack {
                    TextField("新工作区路径（不能已经存在）", text: $workspace).textFieldStyle(.roundedBorder)
                    Button("选择位置") { chooseDestination() }
                }.disabled(installer.isInstalling)
                path("已有 Python executable", value: $python, directory: false)
                path("已有 Node executable", value: $node, directory: false)
                Text("需要 Apple Silicon 的 CPython 3.12+ 和 Node 18.17+。安装会先检查所选运行时，再创建目录。Python/Node 依赖、npm 和 OpenMontage 引擎须在后续设置中另行准备。")
                    .font(.caption).foregroundStyle(.secondary)
                Button(installer.isInstalling ? (migrating ? "正在迁移…" : "正在安装…") : (migrating ? "检查并迁移…" : "检查并安装…")) {
                    let request = MontageInstallationRequest(release: release, workspace: workspace, python: python, node: node,
                        sourceWorkspace: migrating ? source : nil, activateRetrieval: migrating && activateRetrieval)
                    do { pending = try request.validated(); pendingConfiguration = app.configuration; validationError = nil; showInstallConfirmation = true }
                    catch { validationError = error.localizedDescription }
                }.disabled(installer.isInstalling || (migrating && busy))
            }
            if let validationError { Text(validationError).foregroundStyle(.orange).textSelection(.enabled) }
            if !installer.output.isEmpty {
                ScrollView { Text(installer.output).font(.system(.caption, design: .monospaced))
                    .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading) }
                    .frame(minHeight: 90, maxHeight: 180)
            }
            if let logPath = installer.logPath {
                Button("查看完整安装日志") { NSWorkspace.shared.selectFile(logPath, inFileViewerRootedAtPath: "") }
            }
            if installer.isInstalling || app.isMigratingWorkspace { ProgressView(migrating ? "正在复制历史与安装；完成前不能切换工作区。" : "正在安装…") }
            HStack { Spacer(); Button("关闭") { dismiss() }.disabled(installer.isInstalling || app.isMigratingWorkspace) }
        }
        .padding(24).frame(width: 760)
        .interactiveDismissDisabled(installer.isInstalling || app.isMigratingWorkspace)
        .onAppear { python = app.configuration.pythonExecutable; source = app.configuration.workspaceRoot }
        .alert(migrating ? "确认复制到新工作区？" : "确认创建新工作区？", isPresented: $showInstallConfirmation) {
            Button("取消", role: .cancel) { pending = nil; pendingConfiguration = nil }
            Button(migrating ? "复制并安装" : "安装") {
                guard let request = pending, let snapshot = pendingConfiguration else { return }
                pending = nil; pendingConfiguration = nil
                Task {
                    if request.sourceWorkspace != nil {
                        await app.migrateWorkspace(request, configuration: snapshot, using: installer, runtime: runtime)
                        if let message = app.message { validationError = message }
                    } else { await installer.install(request) }
                }
            }
        } message: {
            Text("目标：\(pending?.workspace ?? "")\n发布包：\(pending?.release ?? "")\n" + (migrating
                ? "旧工作区：\(pending?.sourceWorkspace ?? "")\n索引副本：\(pending?.activateRetrieval == true ? "验证并启用" : "只保留历史")\n会复制工作区内数据与私人配置到不启用的历史目录；不复制外部素材、模型或运行环境，不恢复旧审批。暂时关闭本 App 的空闲对话连接，记录保留；其他工作进程不会被关闭。旧工作区保留，不自动切换设置。"
                : "只安装代码与 App；不会迁移素材、数据库、模型、API 配置或审批。"))
        }
        .alert("切换到新工作区？", isPresented: $showUseConfirmation) {
            Button("取消", role: .cancel) {}
            Button("切换并检查") {
                guard !busy else { validationError = "当前任务仍在运行，不能切换工作区"; return }
                do {
                    let next = try installer.configurationToUse(current: app.configuration)
                    app.updateConfiguration(workspaceRoot: next.workspaceRoot, pythonExecutable: next.pythonExecutable,
                                            runRoot: next.runRoot, claudeExecutable: next.claudeExecutable)
                    Task { await app.load(); await app.checkEnvironment() }
                    dismiss()
                } catch { validationError = error.localizedDescription }
            }
        } message: {
            Text("当前工作区：\(app.configuration.workspaceRoot)\n新工作区：\(installer.receipt?.workspaceRoot ?? "")\n当前任务视图会切换；不恢复旧审批。旧工作区仍保留。" + (migrating ? "历史数据只归档，新任务列表为空；随后配置引擎、素材、语义策略和环境。" : "本次没有迁移数据。"))
        }
    }

    private func path(_ label: String, value: Binding<String>, directory: Bool) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).font(.caption).foregroundStyle(.secondary)
            HStack {
                TextField(label, text: value).textFieldStyle(.roundedBorder)
                Button("选择") {
                    let panel = NSOpenPanel()
                    panel.canChooseDirectories = directory; panel.canChooseFiles = !directory
                    panel.allowsMultipleSelection = false
                    panel.begin { response in if response == .OK, let url = panel.url { value.wrappedValue = url.path } }
                }.accessibilityLabel("选择\(label)")
            }
        }.disabled(installer.isInstalling)
    }

    private func chooseDestination() {
        let panel = NSSavePanel()
        panel.title = "选择新工作区位置"; panel.nameFieldStringValue = "MontageData"
        panel.canCreateDirectories = true
        panel.begin { response in if response == .OK, let url = panel.url { workspace = url.path } }
    }
}
