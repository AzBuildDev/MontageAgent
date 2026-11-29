import SwiftUI
import AppKit
import UniformTypeIdentifiers

struct OpenMontageConfigurationView: View {
    @EnvironmentObject private var app: AppModel
    @EnvironmentObject private var chat: ClaudeChatModel
    @Environment(\.dismiss) private var dismiss
    @StateObject private var setup = OpenMontageConfigurationModel()
    @State private var pending: OpenMontageConfigurationSave?
    @State private var confirmation = false
    @State private var validationError: String?

    private var busy: Bool {
        app.isBusy || chat.isRunning || app.referenceVisionJob.isRunning
            || app.candidateReviewJob.isRunning || app.phase18BWorkflow.isRunning
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("配置引擎与素材").font(.title2)
            Text("工作区：\(app.configuration.workspaceRoot)").font(.caption).textSelection(.enabled)
            Text("复用本机已有文件。不下载模型、不重新识别素材，不修改 Windows 索引、API 配置或任务审批。")
                .foregroundStyle(.secondary)
            path("OpenMontage 引擎目录", value: $setup.paths.engineRoot, folder: true)
            path("素材根目录", value: $setup.paths.mediaRoot, folder: true)
            Text("素材根目录应与 Windows 索引中的相对路径对应，不一定是磁盘最外层目录。")
                .font(.caption).foregroundStyle(.secondary)
            path("SigLIP2 模型锁文件", value: $setup.paths.modelBundleLock, folder: false)
            Text("选择已有 bundle 内的 RETRIEVAL_MODEL_BUNDLE_LOCK.json。这里只核对小锁文件；实际搜索仍执行现有模型验证。")
                .font(.caption).foregroundStyle(.secondary)
            if let error = validationError ?? setup.error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            if let receipt = setup.receipt {
                Label(receipt.changed == true ? "配置已保存" : "配置未变化", systemImage: "checkmark.circle")
                if let backup = receipt.backupPath { Text("旧配置备份：\(backup)").font(.caption).textSelection(.enabled) }
                Text("路径配置不代表模型、素材覆盖或 Resolve 已验收。Windows 索引请从现有素材库入口导入；旧任务的素材绑定不会自动改写。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            HStack {
                Button(setup.isLoading ? "正在读取…" : "重新读取") {
                    validationError = nil
                    Task { await setup.load(configuration: app.configuration, bridgePath: app.bridgePath) }
                }.disabled(setup.isLoading || setup.isSaving)
                Button(setup.isSaving ? "正在保存…" : "保存配置…") {
                    do { pending = try setup.request(configuration: app.configuration); validationError = nil; confirmation = true }
                    catch { validationError = error.localizedDescription }
                }.disabled(busy || setup.snapshot == nil || setup.isLoading || setup.isSaving)
                Spacer()
                Button("关闭") { dismiss() }.disabled(setup.isSaving)
            }
            if busy && !setup.isSaving { Text("当前任务正在运行，结束后才能保存路径。") .font(.caption).foregroundStyle(.orange) }
        }
        .padding(24).frame(width: 760)
        .interactiveDismissDisabled(setup.isSaving)
        .task(id: app.configuration) {
            pending = nil; confirmation = false; validationError = nil
            await setup.load(configuration: app.configuration, bridgePath: app.bridgePath)
        }
        .alert("确认保存这三个路径？", isPresented: $confirmation) {
            Button("取消", role: .cancel) { pending = nil }
            Button("保存") {
                guard let request = pending, request.configuration == app.configuration, !busy else {
                    validationError = "工作区已改变或任务正在运行；请重新读取配置"; pending = nil; return
                }
                pending = nil
                Task {
                    await setup.save(request) { try await app.saveOpenMontageConfiguration($0) }
                    if setup.receipt != nil { await app.checkEnvironment(); await app.refreshOpenMontageJobs() }
                }
            }
        } message: {
            Text("工作区：\(pending?.configuration.workspaceRoot ?? "")\n引擎：\(pending?.paths.engineRoot ?? "")\n素材：\(pending?.paths.mediaRoot ?? "")\n锁文件：\(pending?.paths.modelBundleLock ?? "")\n保留其他配置，并备份旧文件；不改旧计划或数据库。")
        }
    }

    private func path(_ label: String, value: Binding<String>, folder: Bool) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).font(.caption).foregroundStyle(.secondary)
            HStack {
                TextField(label, text: value).textFieldStyle(.roundedBorder)
                Button("选择") {
                    let panel = NSOpenPanel()
                    panel.canChooseDirectories = folder; panel.canChooseFiles = !folder
                    panel.allowsMultipleSelection = false
                    if !folder { panel.allowedContentTypes = [.json] }
                    panel.begin { response in
                        if response == .OK, let url = panel.url { value.wrappedValue = url.path }
                    }
                }.accessibilityLabel("选择\(label)")
            }
        }.disabled(setup.isLoading || setup.isSaving)
    }
}
