import SwiftUI
import AppKit

enum InternalResolveConnectionAction: String {
    case recoverFailedAssembly = "prepare_failed_assembly_readback"
    case inspect = "inspect_internal_resolve_connection"
    case prepare = "prepare_internal_resolve_connection"
    case verify = "verify_internal_resolve_connection"
    case install = "install_internal_resolve_menu"
    case cancel = "cancel_internal_resolve_connection"
    case finishCompleted = "finish_completed_internal_connection"

    var needsJob: Bool { self == .prepare || self == .verify || self == .recoverFailedAssembly || self == .finishCompleted }
}

struct AssemblyConnectionHandoff: Codable, Equatable {
    let originSessionID: String
    let planPath: String
    let planSHA256: String
    let projectID: String
    let timelineID: String
    let receiptSHA256: String
    enum CodingKeys: String, CodingKey {
        case originSessionID = "origin_session_id", planPath = "plan_path", planSHA256 = "plan_sha256"
        case projectID = "project_id", timelineID = "timeline_id", receiptSHA256 = "receipt_sha256"
    }
}

struct InternalResolveConnection: Codable, Equatable {
    let format: String
    let workspace: String
    let state: String
    let message: String
    let canPrepare: Bool
    let canVerify: Bool
    let canInstall: Bool
    let canCancel: Bool
    let sessionID: String?
    let expiresAt: Double?
    let lastVerifiedAt: Double?
    let launcherPath: String?
    let consoleCommand: String?
    let menuPath: String?
    let planPath: String?
    let requestCount: Int
    let unresolvedCount: Int
    var assemblyHandoff: AssemblyConnectionHandoff? = nil
    var recoveryScope: String? = nil

    enum CodingKeys: String, CodingKey {
        case format, workspace, state, message
        case canPrepare = "can_prepare", canVerify = "can_verify", canInstall = "can_install"
        case canCancel = "can_cancel", sessionID = "session_id", expiresAt = "expires_at"
        case lastVerifiedAt = "last_verified_at", launcherPath = "launcher_path"
        case consoleCommand = "console_command", menuPath = "menu_path", planPath = "plan_path"
        case requestCount = "request_count", unresolvedCount = "unresolved_count"
        case assemblyHandoff = "assembly_handoff"
        case recoveryScope = "recovery_scope"
    }

    func matches(_ configuration: AppConfiguration) -> Bool {
        format == "montage-internal-connection-1"
            && workspace == MontageWorkspaceDiscovery.canonicalPath(configuration.workspaceRoot)
    }

    func title(at date: Date) -> String {
        if recoveryScope != nil { return title }
        if state == "verified", let expiresAt, date.timeIntervalSince1970 >= expiresAt {
            return "会话已到期，请重新连接"
        }
        return title
    }

    var title: String {
        if hasIndependentFreshTaskRecovery { return "旧任务已隔离，仅可新建任务" }
        if recoveryScope != nil { return "恢复范围需核对" }
        return switch state {
        case "unconfigured": "尚未配置"
        case "waiting_start": "等待在 Resolve 中启动"
        case "awaiting_verification": "等待核验"
        case "verified": "连接已核验"
        case "busy": "请求处理中"
        case "stopped": "会话已停止"
        case "expired": "会话已到期"
        case "cancelled": "已取消未启动连接"
        case "code_changed": "需要更新连接"
        case "outcome_unknown": "操作结果待核对"
        default: "连接记录需检查"
        }
    }

    var hasIndependentFreshTaskRecovery: Bool {
        recoveryScope == "independent_fresh_task" && ["verified", "code_changed"].contains(state)
            && canPrepare && !canVerify && unresolvedCount == 0 && assemblyHandoff == nil
    }

    func canPrepareConnection(for job: OpenMontageJob?) -> Bool {
        guard canPrepare, let job else { return false }
        guard recoveryScope != nil else { return true }
        return hasIndependentFreshTaskRecovery && job.canExecute
            && planPath != nil && planPath != job.planPath
    }

    func canStartConnection(for job: OpenMontageJob?) -> Bool {
        guard job != nil else { return false }
        if recoveryScope != nil { return canPrepareConnection(for: job) }
        return canPrepare || canVerify || state == "waiting_start"
    }
}

struct LegacyInternalResolveConnectionPane: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    let job: OpenMontageJob?
    @State private var status: InternalResolveConnection?
    @State private var confirmation: InternalResolveConnectionAction?
    @State private var notice = ""

    private func execute(_ action: InternalResolveConnectionAction) {
        notice = ""
        Task {
            status = await model.internalResolveConnection(action, job: job)
            if action == .install, status != nil {
                notice = "启动入口已安装。请在 Mac 顶部菜单栏中打开 Resolve 的「工作区 → 脚本 → Montage Local Connection」。若当前菜单尚未刷新，可使用下方控制台备用入口。"
            }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("Resolve 本地连接").font(.title2)
                Spacer()
                Button("关闭") { dismiss() }.disabled(model.isBusy)
            }
            Text("为当前工作副本建立内部脚本会话。连接准备与核验不会重新剪辑、配乐或导出。")
            Button("打开 Resolve") {
                Task {
                    do {
                        try await ResolveConsoleStarter.openInstalledResolve()
                        notice = "Resolve 已打开。确认当前为测试项目后，点击“启动并核验连接”；软件不会自动保存或切换项目。"
                    } catch { notice = error.localizedDescription }
                }
            }
            .accessibilityIdentifier("resolve-open-application")
            if let job { Text("当前任务：\(job.workbenchTitle)").font(.caption) }
            if let status {
                TimelineView(.periodic(from: .now, by: 1)) { context in
                    Text(status.title(at: context.date)).font(.headline)
                        .accessibilityIdentifier("resolve-connection-state")
                }
                Text(status.message).textSelection(.enabled)
                if status.recoveryScope == nil, let expiry = status.expiresAt {
                    Text("会话期限：\(Date(timeIntervalSince1970: expiry).formatted(date: .omitted, time: .standard))")
                        .font(.caption)
                }
                if let verified = status.lastVerifiedAt {
                    Text("\(status.recoveryScope == nil ? "最近核验" : "最近核对")：\(Date(timeIntervalSince1970: verified).formatted(date: .omitted, time: .standard))")
                        .font(.caption)
                }
                HStack {
                    Button("启动并核验连接") {
                        notice = ""
                        Task { self.status = await model.startInternalResolveConnection(job: job) }
                    }
                    .disabled(!status.canStartConnection(for: job))
                    .accessibilityIdentifier("resolve-start-and-verify")
                    Button("刷新连接状态") { execute(.inspect) }
                    Button("准备新连接") { confirmation = .prepare }
                        .disabled(!status.canPrepareConnection(for: job))
                    Button("核验当前连接") { execute(.verify) }
                        .disabled(!status.canVerify || status.recoveryScope != nil || job == nil || status.planPath != job?.planPath)
                }
                if status.recoveryScope == "independent_fresh_task" {
                    Text("旧任务和失败副本保留，不能重连或重放。关闭此面板，在对话中另做一条新任务；选中独立新计划后才能启动连接。")
                        .font(.caption)
                }
                if let command = status.consoleCommand, status.state == "waiting_start" {
                    Text("点击“启动并核验连接”，软件会打开 Resolve 并自动选择内部 Python 通道。无需切换 Py3 或粘贴命令；项目管理器为空时恢复本任务的已保存工作副本。")
                        .font(.caption)
                    DisclosureGroup("手动启动备用入口") {
                        Text("打开 Resolve「工作区 → 控制台」，选择 Py3，粘贴启动命令并回车；随后回到这里核验连接。")
                        Button("复制启动命令") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString(command, forType: .string)
                            notice = "启动命令已复制。仅适用于本次连接。"
                        }
                    }
                }
                if status.unresolvedCount > 0, job != nil {
                    Button("只读核对失败操作") {
                        notice = ""
                        Task { self.status = await model.startInternalResolveConnection(job: job, recoverFailedAssembly: true) }
                    }
                    .accessibilityIdentifier("resolve-inspect-failed-assembly")
                    .disabled(status.planPath != job?.planPath)
                    Text(status.planPath != job?.planPath
                         ? "请先选择此失败连接原来绑定的任务，再核对失败操作；不会将旧操作转移到当前任务。"
                         : "核对失败操作并保留原请求，不自动重试。符合隔离条件的调色失败会保留并停用旧任务和失败副本，仅允许独立新任务；证据不完整时继续阻止执行。")
                        .font(.caption)
                }
                if status.canCancel {
                    Button("取消未启动的连接") { confirmation = .cancel }
                }
                Text("停止运行中的连接：在 Resolve 的 Local Resolve Host 窗口点击 Stop session。正在执行的原生操作须先返回。断线后保留回执，不自动重试。")
                    .font(.caption).foregroundStyle(.secondary)
            } else {
                Button("读取连接状态") { execute(.inspect) }
            }
            if model.isBusy { ProgressView("正在处理连接…") }
            if !notice.isEmpty { Text(notice).foregroundStyle(.secondary) }
            if let error = model.message { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
        }
        .padding(24).frame(width: 680)
        .disabled(model.isBusy)
        .task { execute(.inspect) }
        .onChange(of: model.configuration) { _ in status = nil; notice = "" }
        .alert("确认连接操作", isPresented: Binding(get: { confirmation != nil },
             set: { if !$0 { confirmation = nil } })) {
            Button("继续") { if let action = confirmation { execute(action) }; confirmation = nil }
            Button("取消", role: .cancel) { confirmation = nil }
        } message: {
            Text(confirmation == .install
                ? "仅安装本软件的用户级 Resolve 菜单启动器；保留其他脚本。安装后仍需你在 Resolve 内启动。"
                : confirmation == .cancel
                ? "取消尚未启动的会话，保留全部文件和任务回执。之后可准备新连接。"
                : "为当前任务准备新的有限会话与启动文件。保留旧会话；不会自动启动 Resolve 或重跑旧任务。")
        }
    }
}
