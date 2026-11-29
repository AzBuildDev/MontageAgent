import SwiftUI

struct ResolveConnection: Codable, Equatable {
    static let officialBackend = "blackmagic-official-stdio-v1"
    static let legacyBackend = "montage-legacy-v1"
    let format: String
    let workspace: String
    let backend: String
    let state: String
    let message: String
    let readVerified: Bool
    let writeReady: Bool
    let writeCapabilities: [String]
    let nativeWritePending: Bool?
    let pendingMissingSourceCount: Int?
    let productionCommands: [String]?
    let planPath: String?
    let planSHA256: String?
    let projectID: String?
    let projectName: String?
    let timelineID: String?
    let timelineName: String?

    enum CodingKeys: String, CodingKey {
        case format, workspace, backend, state, message
        case readVerified = "read_verified", writeReady = "write_ready"
        case writeCapabilities = "write_capabilities", planPath = "plan_path", planSHA256 = "plan_sha256"
        case nativeWritePending = "native_write_pending", productionCommands = "production_commands"
        case pendingMissingSourceCount = "pending_missing_source_count"
        case projectID = "project_id", projectName = "project_name"
        case timelineID = "timeline_id", timelineName = "timeline_name"
    }

    func matches(_ configuration: AppConfiguration, job: OpenMontageJob?) -> Bool {
        guard format == "montage-resolve-connection-1",
              workspace == MontageWorkspaceDiscovery.canonicalPath(configuration.workspaceRoot),
              backend == Self.officialBackend,
              planPath == job?.planPath, planSHA256 == job?.planSHA256,
              !writeReady, writeCapabilities.isEmpty,
              state == "connected" || state == "not_running",
              readVerified == (state == "connected") else { return false }
        if let job, job.resolveBackend != Self.officialBackend { return false }
        for pair in [(projectID, projectName), (timelineID, timelineName)] {
            if (pair.0 == nil) != (pair.1 == nil) { return false }
            if let id = pair.0, id.isEmpty || pair.1?.isEmpty != false { return false }
        }
        return projectID != nil || timelineID == nil
    }

    var title: String { readVerified ? "Resolve 已连接" : "Resolve 尚未连接" }

    /// Admission permits the bound task to reach command-specific guards; the
    /// connection receipt itself never grants a native write capability.
    func canAdmitProduction(_ configuration: AppConfiguration, job: OpenMontageJob?) -> Bool {
        guard let job, job.resolveBackend == Self.officialBackend,
              matches(configuration, job: job), readVerified,
              nativeWritePending == false,
              let commands = productionCommands, !commands.isEmpty else { return false }
        return true
    }
}

/// Global connection is independent of the selected historical task. A task
/// connection keeps its immutable route and follows only that same receipt.
enum ResolveConnectionScope: Identifiable {
    case globalOfficial
    case existingTask(OpenMontageJob)

    enum ID: Hashable {
        case globalOfficial
        case existingTask(id: String, planPath: String, planSHA256: String, backend: String?)
    }

    enum Destination: Equatable { case official, legacy, unavailable }

    var id: ID {
        switch self {
        case .globalOfficial: return .globalOfficial
        case .existingTask(let job):
            return .existingTask(id: job.id, planPath: job.planPath,
                                 planSHA256: job.planSHA256, backend: job.resolveBackend)
        }
    }

    func taskJob(matching selected: OpenMontageJob?) -> OpenMontageJob? {
        guard case .existingTask(let bound) = self, let selected,
              selected.id == bound.id, selected.planPath == bound.planPath,
              selected.planSHA256 == bound.planSHA256,
              selected.resolveBackend == bound.resolveBackend else { return nil }
        return selected
    }

    func destination(for selected: OpenMontageJob?) -> Destination {
        if case .globalOfficial = self { return .official }
        guard let job = taskJob(matching: selected) else { return .unavailable }
        switch job.resolveBackend {
        case ResolveConnection.officialBackend: return .official
        case nil, ResolveConnection.legacyBackend: return .unavailable
        default: return .unavailable
        }
    }
}

struct InternalResolveConnectionPane: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    let scope: ResolveConnectionScope

    var body: some View {
        switch scope.destination(for: model.currentOpenMontageJob) {
        case .official:
            OfficialResolveConnectionPane(job: scope.taskJob(matching: model.currentOpenMontageJob))
        case .legacy:
            LegacyInternalResolveConnectionPane(job: scope.taskJob(matching: model.currentOpenMontageJob))
        case .unavailable:
            VStack(alignment: .leading, spacing: 14) {
                Text("此任务的连接不可用。旧连接已停用；历史记录保留，请选择官方连接任务，或使用官方连接创建新任务。")
                Button("关闭") { dismiss() }
            }.padding(24).frame(width: 560)
        }
    }
}

struct OfficialResolveConnectionPane: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    let job: OpenMontageJob?
    @State private var status: ResolveConnection?

    private func check(launch: Bool) {
        Task { status = await model.resolveConnection(launch: launch, job: job) }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text(job == nil ? "Resolve 本地连接" : "当前任务连接").font(.title2)
                Spacer()
                Button("关闭") { dismiss() }
            }
            Text("Blackmagic 官方连接").font(.caption).foregroundStyle(.secondary)
                .accessibilityIdentifier("resolve-official-provider")
            if let job { Text("当前任务：\(job.workbenchTitle)").font(.caption) }
            if let status, status.matches(model.configuration, job: job) {
                Text(status.title).font(.headline).accessibilityIdentifier("resolve-direct-state")
                Text(status.message)
                if let name = status.projectName { Text("项目：\(name)").textSelection(.enabled) }
                if let name = status.timelineName { Text("时间线：\(name)").textSelection(.enabled) }
                if status.readVerified {
                    Text("连接读取已核验。制作时会继续核对当前任务和允许的操作。")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if status.nativeWritePending == true {
                    Text("仍有执行结果待核对，当前仅可查看连接状态。")
                        .font(.caption).foregroundStyle(.orange)
                    if let count = status.pendingMissingSourceCount, count > 0 {
                        Text("有 \(count) 个任务素材暂不可找到。请连接原素材硬盘，然后刷新状态并继续核对；不要重复执行。")
                            .font(.caption).foregroundStyle(.orange)
                    }
                }
            }
            HStack {
                Button("启动并连接 Resolve") { check(launch: true) }
                    .accessibilityIdentifier("resolve-direct-connect")
                    .disabled(status?.nativeWritePending == true)
                Button("刷新状态") { check(launch: false) }
            }
            if model.isBusy { ProgressView("正在连接…") }
            if let error = model.message { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
        }
        .padding(24).frame(width: 620)
        .disabled(model.isBusy)
        .task { check(launch: false) }
        .onChange(of: model.configuration) { _ in status = nil }
        .onChange(of: job?.planSHA256) { _ in status = nil }
    }
}
