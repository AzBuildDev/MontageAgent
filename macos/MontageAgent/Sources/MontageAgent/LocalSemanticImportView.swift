import SwiftUI

struct LocalSemanticImportView: View {
    @Environment(\.dismiss) private var dismiss
    @EnvironmentObject private var app: AppModel
    @StateObject private var setup = LocalSemanticImportModel()
    @State private var picker = false
    @State private var pending: LocalSemanticImportRequest?
    @State private var confirming = false
    @State private var error: String?

    private var busy: Bool { app.isBusy || !app.canNavigateOpenMontageResolve }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("导入本地已验证索引").font(.title2)
            Text("选择同时包含 semantic-index.sqlite 与 LOCAL_SEMANTIC_INDEX.json 的目录，或直接选择其中的数据库。只复制通过人工画面验收和严格质量门的只读快照；不会伪装成 Windows Retrieval v2，也不会修改源数据库或素材。")
                .font(.caption).foregroundStyle(.secondary)
            HStack {
                TextField("索引目录或数据库绝对路径", text: $setup.sourcePath)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier("local-semantic-import-source")
                Button("选择…") { picker = true }
                Button("只读检查") {
                    Task { await setup.inspect(configuration: app.configuration, using: app.inspectLocalSemanticImportSource) }
                }.disabled(busy || setup.isChecking || setup.isImporting || setup.sourcePath.isEmpty)
            }
            if let value = setup.inspection {
                GroupBox("检查通过") {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("已验证 \(value.verifiedCount) 条 · 排除 \(value.rejectedCount) 条 · 已读帧 \(value.suppliedFrameCount)")
                        Text("数据库 SHA-256：\(value.databaseSHA256)").font(.caption).textSelection(.enabled)
                        Text("音频仍按索引合同标记为未审听；导入只建立本地召回入口。")
                            .font(.caption).foregroundStyle(.secondary)
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            if let value = setup.receipt {
                GroupBox("当前本地索引已切换") {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("\(value.verifiedCount)/\(value.selectedCount) 条可用于只读召回")
                        Text(value.databasePath ?? "").font(.caption).textSelection(.enabled)
                        if let backup = value.backupPath {
                            Text("旧选择备份：\(backup)").font(.caption).textSelection(.enabled)
                        }
                        Text("下一步返回素材检索，选择“本地已验证 FTS”，读取当前索引并实际搜索。")
                            .font(.caption).foregroundStyle(.secondary)
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            if let message = error ?? setup.error {
                Text(message).foregroundStyle(.orange).textSelection(.enabled)
            }
            if setup.isChecking || setup.isImporting {
                ProgressView(setup.isImporting ? "正在复制并复核快照…" : "正在只读校验…")
            }
            HStack {
                Button("导入并设为当前本地索引…") {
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
        .task(id: app.configuration) {
            pending = nil; confirming = false; error = nil
            setup.reset(configuration: app.configuration)
        }
        .onChange(of: setup.sourcePath) { _, _ in pending = nil; confirming = false; error = nil }
        .fileImporter(isPresented: $picker, allowedContentTypes: [.folder, .data]) { result in
            if case .success(let url) = result { setup.sourcePath = url.path }
            else if case .failure(let failure) = result,
                    (failure as NSError).code != NSUserCancelledError {
                error = failure.localizedDescription
            }
        }
        .alert("确认导入并切换本地已验证索引？", isPresented: $confirming) {
            Button("取消", role: .cancel) { pending = nil }
            Button("导入并切换") {
                guard let request = pending, request.configuration == app.configuration, !busy else {
                    pending = nil; return
                }
                pending = nil
                Task {
                    await setup.activate(request, using: app.activateLocalSemanticImport)
                    if setup.receipt != nil { await app.checkEnvironment() }
                }
            }
        } message: {
            Text("工作区：\(pending?.configuration.workspaceRoot ?? "")\n来源：\(pending?.inspection.sourcePath ?? "")\n复制校验后的数据库和本地验收合同，保留旧选择备份；不修改源数据库、视频、Windows v2 指针或旧剪辑任务。")
        }
    }
}
