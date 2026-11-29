import Foundation

/// Shortcuts to the existing routes, not another planning or execution path.
enum MontagePrimaryEntry: String, CaseIterable, Identifiable {
    case idea
    case reference

    var id: String { rawValue }
    var mode: MontageEntryMode { self == .idea ? .create : .remake }
    var title: String { self == .idea ? "按想法剪辑" : "复刻参考风格" }
    var symbol: String { self == .idea ? "lightbulb" : "film.stack" }
    var guidance: String {
        self == .idea
            ? "描述成片方向、情绪和时长，使用你选的素材准备剪辑。"
            : "选择参考视频和你的素材，借用结构、节奏与支持的画面风格。"
    }

    func changeNotice(for state: MontageOrchestrationState) -> String? {
        guard state.mode != mode else { return nil }
        var changes: [String] = []
        if self == .idea && !state.referenceVideoPath.isEmpty { changes.append("清除当前参考视频选择") }
        if self == .reference && !state.idea.isEmpty { changes.append("清除制作设置中的想法") }
        if state.runProjection != nil { changes.append("解除当前运行与制作设置的关联") }
        guard !changes.isEmpty else { return nil }
        return changes.joined(separator: "；") + "。对话输入、素材、时长、已有项目和成片保留；不会自动开始剪辑。"
    }

    @MainActor
    @discardableResult
    func select(store: MontageOrchestrationStore, chat: ClaudeChatModel, isBusy: Bool) -> Bool {
        guard !isBusy, !chat.isRunning else { return false }
        store.updateMode(mode)
        chat.composerDiscussionOnly = false
        return true
    }
}
