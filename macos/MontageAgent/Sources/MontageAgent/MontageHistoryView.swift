import SwiftUI
import AppKit

struct MontageHistoryList: Decodable, Equatable {
    let status: String
    let historyPath: String?
    let sourceWorkspace: String?
    let projects: [MontageHistoryProject]
    enum CodingKeys: String, CodingKey {
        case status, projects, historyPath = "history_path", sourceWorkspace = "source_workspace"
    }
}

struct MontageHistoryProject: Decodable, Equatable, Identifiable {
    var id: String { jobID }
    let jobID: String
    let title: String
    let route: String
    let shotCount: Int
    let durationSeconds: Double
    let revision: String?
    let canPrepare: Bool
    let blocker: String?
    let historicalFinalApproved: Bool
    let pendingComponents: [String]
    var canPrepareNative: Bool? = nil
    var nativeBlocker: String? = nil
    enum CodingKeys: String, CodingKey {
        case title, route, revision, blocker, jobID = "job_id", shotCount = "shot_count"
        case durationSeconds = "duration_seconds", canPrepare = "can_prepare"
        case historicalFinalApproved = "historical_final_approved", pendingComponents = "pending_components"
        case canPrepareNative = "can_prepare_native", nativeBlocker = "native_blocker"
    }
    var preparationAvailable: Bool { canPrepare && revision != nil }
    var nativePreparationAvailable: Bool { preparationAvailable && canPrepareNative == true }
    var routeTitle: String { route == "reference" ? "参考复刻" : route == "idea" ? "想法剪辑" : "记录不完整" }
}

struct MontageHistoryPreparation: Decodable {
    let planPath: String
    let planSHA256: String
    var nativeRecoveryStatus: String? = nil
    var nativeRecoveryReceiptPath: String? = nil
    var nativeRecoveryPreparationSHA256: String? = nil
    enum CodingKeys: String, CodingKey {
        case planPath = "plan_path", planSHA256 = "plan_sha256", nativeRecoveryStatus = "native_recovery_status"
        case nativeRecoveryReceiptPath = "native_recovery_receipt_path"
        case nativeRecoveryPreparationSHA256 = "native_recovery_preparation_sha256"
    }
    func matches(_ job: OpenMontageJob) -> Bool {
        guard job.planPath == planPath, job.planSHA256 == planSHA256 else { return false }
        if nativeRecoveryStatus != nil {
            return job.canRecoverNative && job.nativeRecoveryStatus == nativeRecoveryStatus &&
                job.nativeRecoveryReceiptPath == nativeRecoveryReceiptPath &&
                job.nativeRecoveryPreparationSHA256 == nativeRecoveryPreparationSHA256
        }
        return job.canExecute
    }
}

struct MontageHistoryView: View {
    @EnvironmentObject private var app: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var history: MontageHistoryList?
    @State private var workspace = ""
    @State private var loading = false
    @State private var error: String?
    @State private var pending: MontageHistoryProject?
    @State private var pendingNative = false
    @State private var prepared = Set<String>()
    @State private var preparationTask: Task<Void, Never>?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("迁移历史项目").font(.title2)
                Spacer()
                if preparationTask != nil {
                    Button("停止准备") { preparationTask?.cancel() }
                        .disabled(preparationTask?.isCancelled == true)
                }
                Button("刷新") { Task { await refresh() } }.disabled(app.isBusy || loading)
                Button("关闭") { dismiss() }.disabled(app.isBusy || loading)
            }
            Text("历史只供查看，旧批准不代表新工作区已经完成。恢复会按当前索引、素材路径和既定语义策略准备新计划，不调用模型，不打开 Resolve。原归档保持不变。")
                .font(.callout).foregroundStyle(.secondary)
            if loading || app.isBusy { ProgressView() }
            if preparationTask != nil {
                Text("正在准备新任务，不调用 Resolve。可停止等待；已写入的准备记录会保留，不会回滚或自动重试。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let error { MontageLocalizedText(error).foregroundStyle(.orange).textSelection(.enabled) }
            if let history {
                if let path = history.historyPath {
                    Text(path).font(.caption).textSelection(.enabled)
                    Button("在 Finder 查看归档") { NSWorkspace.shared.open(URL(fileURLWithPath: path)) }
                }
                if history.status == "not_migrated" { Text("当前工作区没有迁移归档；原有制作任务仍在工作台。") }
                else if history.projects.isEmpty { Text("此迁移归档没有 OpenMontage 项目记录。") }
                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        ForEach(history.projects) { project in
                            VStack(alignment: .leading, spacing: 6) {
                                Text(project.title).font(.headline)
                                Text("\(project.routeTitle) · \(project.shotCount) 镜头 · \(project.durationSeconds, specifier: "%.2f") 秒")
                                Text(project.jobID).font(.caption).textSelection(.enabled)
                                if project.route == "reference" {
                                    Text("复用原参考描述与镜头时序，并验证归档中的视频、采样帧和质量记录；这不是新的画面审核。外部参考文件仍需在原路径可用。")
                                        .font(.caption).foregroundStyle(.secondary)
                                }
                                if project.historicalFinalApproved {
                                    Text("原成片曾确认；该记录仅属历史，不批准恢复后的任务。")
                                        .font(.caption).foregroundStyle(.secondary)
                                }
                                if !project.pendingComponents.isEmpty {
                                    Text("基础计划恢复不会带回原调色、转场和配乐。有已验证的最终原生快照时，可另选完整原生恢复；旧画面和成片批准始终只属历史。")
                                        .font(.caption).foregroundStyle(.secondary)
                                }
                                if let blocker = project.blocker { MontageLocalizedText(blocker).foregroundStyle(.orange).textSelection(.enabled) }
                                if prepared.contains(project.id) { Text("已准备新任务，请回制作工作台继续。") }
                                else {
                                    Button("恢复为新剪辑计划…") { pendingNative = false; pending = project }
                                        .disabled(!project.preparationAvailable || app.isBusy || loading || workspace != app.configuration.workspaceRoot)
                                    Button("准备完整原生项目恢复…") { pendingNative = true; pending = project }
                                        .disabled(!project.nativePreparationAvailable || app.isBusy || loading || workspace != app.configuration.workspaceRoot)
                                    if let blocker = project.nativeBlocker {
                                        MontageLocalizedText(blocker).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                                    }
                                }
                            }.padding(12).frame(maxWidth: .infinity, alignment: .leading)
                                .background(Color.secondary.opacity(0.07), in: RoundedRectangle(cornerRadius: 8))
                        }
                    }
                }
            }
            Text("执行、画面检查、参考风格、配乐和导出仍是独立步骤。缺失素材或参考证据会停止准备，不会自动换镜头或丢掉参考。")
                .font(.caption).foregroundStyle(.secondary)
        }.padding(20).frame(width: 760, height: 680)
        .interactiveDismissDisabled(app.isBusy || loading)
        .task { await refresh() }
        .onDisappear { preparationTask?.cancel() }
        .onChange(of: app.configuration) { _, _ in history = nil; pending = nil; prepared = []; error = "配置已改变，请重新读取历史" }
        .alert(pendingNative ? "准备完整原生恢复？" : "恢复基础剪辑计划？", isPresented: Binding(get: { pending != nil }, set: { if !$0 { pending = nil } }), presenting: pending) { project in
            Button("取消", role: .cancel) { pending = nil }
            Button(pendingNative ? "仅准备原生恢复" : "仅准备新计划") {
                let native = pendingNative
                pending = nil
                preparationTask = Task {
                    defer { preparationTask = nil }
                    if await app.prepareOpenMontageHistory(project, workspace: workspace, native: native) { prepared.insert(project.id); error = nil }
                    else { error = app.message ?? "准备未完成；检查工作台和回执，不自动重试。" }
                }
            }
        } message: { project in
            Text(pendingNative
                ? "\(project.title)\n新工作区：\(workspace)\n验证最终原生快照，准备当前素材映射与已有配乐副本。现在不打开 Resolve、不执行或导出、不继承旧审批；回到制作工作台后另行确认导入独立项目。准备失败不会降级成基础硬切。"
                : "\(project.title)\n新工作区：\(workspace)\n保留原镜头顺序、源范围和可验证的参考绑定；以当前索引与素材路径重新准备，不继承旧审批。原生时间线、转场、调色和配乐暂不恢复，也不自动执行或导出。")
        }
    }

    private func refresh() async {
        guard !loading, !app.isBusy else { return }
        loading = true; error = nil
        defer { loading = false }
        let current = app.configuration.workspaceRoot
        do { history = try await app.readOpenMontageHistory(); workspace = current }
        catch { self.error = error.localizedDescription; history = nil }
    }
}
