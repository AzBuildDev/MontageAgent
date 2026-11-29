import SwiftUI
import UniformTypeIdentifiers

struct RetrievalImportView: View {
    var onImported: (() -> Void)? = nil
    @EnvironmentObject private var app: AppModel
    @EnvironmentObject private var chat: ClaudeChatModel
    @Environment(\.dismiss) private var dismiss
    @StateObject private var setup = RetrievalImportModel()
    @State private var picker = false
    @State private var directoryPicker = false
    @State private var pending: RetrievalImportRequest?
    @State private var confirming = false
    @State private var error: String?
    private var busy: Bool { !app.canNavigateOpenMontageResolve || chat.isRunning }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("导入 Windows 索引").font(.title2)
            Text("工作区：\(app.configuration.workspaceRoot)").font(.caption).textSelection(.enabled)
            Text("选择 Retrieval v2 两文件 ZIP 或目录：仅包含 RETRIEVAL_V2_CONTRACT.json 和 semantic-index.sqlite。完整交接包请先找到其中的两文件索引包；这里不导入模型、视频或源码。")
                .foregroundStyle(.secondary)
            TextField("两文件 ZIP 或目录的绝对路径", text: $setup.sourcePath).textFieldStyle(.roundedBorder)
                .accessibilityIdentifier("retrieval-import-source")
            HStack {
                Button("选择索引 ZIP") { directoryPicker = false; picker = true }
                Button("选择两文件目录") { directoryPicker = true; picker = true }
                Button(setup.isChecking ? "正在检查…" : "检查交接包") {
                    error = nil
                    Task { await setup.inspect(configuration: app.configuration, using: app.inspectRetrievalImportSource) }
                }.disabled(busy || setup.sourcePath.isEmpty)
            }.disabled(setup.isChecking || setup.isImporting)
            if let value = setup.inspection {
                Text("校验通过，尚未导入或切换索引").font(.headline)
                Text("\(value.reviewModeTitle) · \(value.capabilities.indexStatus) · \(value.coverage.completedSegmentCount)/\(value.coverage.requiredSegmentCount) 个片段已建立检索向量")
                Text("构建：\(value.buildID)").font(.caption).textSelection(.enabled)
                Text("仅用于召回，不授予剪辑权限。模式和覆盖保持 Windows 原值；不会重新识别素材。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let value = setup.receipt {
                Label(value.reusedExistingDatabase ? "已复用只读索引并设为当前索引" : "已导入只读索引并设为当前索引", systemImage: "checkmark.circle")
                Text(value.databasePath ?? "").font(.caption).textSelection(.enabled)
                if let backup = value.backupPath { Text("旧选择备份：\(backup)").font(.caption).textSelection(.enabled) }
                Text("下一步配置素材根目录与已有 SigLIP2 锁文件，再在素材检索中选择当前索引并搜索。文件导入不等于模型或检索已验收。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let message = error ?? setup.error { Text(message).foregroundStyle(.orange).textSelection(.enabled) }
            if setup.isChecking || setup.isImporting { ProgressView(setup.isImporting ? "正在校验并导入…" : "只读检查中…") }
            HStack {
                Button("导入并设为当前索引…") {
                    do { pending = try setup.request(configuration: app.configuration); error = nil; confirming = true }
                    catch { self.error = error.localizedDescription }
                }.disabled(busy || setup.isChecking || setup.isImporting || setup.inspection == nil)
                Spacer()
                Button("关闭") { dismiss() }.disabled(setup.isChecking || setup.isImporting)
            }
        }
        .padding(24).frame(width: 780)
        .interactiveDismissDisabled(setup.isChecking || setup.isImporting)
        .disabled(setup.isImporting)
        .task(id: app.configuration) { pending = nil; confirming = false; error = nil; setup.reset(configuration: app.configuration) }
        .onChange(of: setup.sourcePath) { _, _ in pending = nil; confirming = false; error = nil }
        .fileImporter(isPresented: $picker, allowedContentTypes: directoryPicker ? [.folder] : [.zip]) { result in
            if case .success(let url) = result { setup.sourcePath = url.path }
            else if case .failure(let failure) = result, (failure as NSError).code != NSUserCancelledError {
                error = failure.localizedDescription
            }
        }
        .alert("确认导入并切换当前索引？", isPresented: $confirming) {
            Button("取消", role: .cancel) { pending = nil }
            Button("导入并切换") {
                guard let request = pending, request.configuration == app.configuration, !busy else { pending = nil; return }
                pending = nil
                Task {
                    await setup.activate(request, using: app.activateRetrievalImport)
                    if setup.receipt != nil {
                        await app.checkEnvironment()
                        onImported?()
                    }
                }
            }
        } message: {
            Text("工作区：\(pending?.configuration.workspaceRoot ?? "")\n来源：\(pending?.inspection.sourcePath ?? "")\n只安装已校验的只读快照，并保留旧索引与旧选择备份。不修改源数据库、视频、模型或旧剪辑任务。当前选择或交接包改变时停止。")
        }
    }
}
