import Foundation
import CoreFoundation

/// App-only discussion draft. It cannot carry file paths, tool calls or approval.
struct MontageChatProposal: Equatable, Sendable {
    static let fence = "```montage-proposal\n"
    let mode: MontageEntryMode
    let targetDurationSeconds: Double
    let idea: String

    private init(mode: MontageEntryMode, duration: Double, idea: String) {
        self.mode = mode
        self.targetDurationSeconds = duration
        self.idea = idea
    }

    static func parse(_ reply: String) -> MontageChatProposal? {
        guard let block = block(in: reply),
              let data = String(reply[block.content]).data(using: .utf8),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == ["mode", "target_duration_seconds", "idea"],
              let rawMode = object["mode"] as? String,
              let mode = MontageEntryMode(rawValue: rawMode), mode != .discover,
              let duration = object["target_duration_seconds"] as? NSNumber,
              CFGetTypeID(duration) != CFBooleanGetTypeID(),
              duration.doubleValue.isFinite, duration.doubleValue > 0,
              duration.doubleValue <= MontageContextSnapshot.maxTargetDurationSeconds,
              let rawIdea = object["idea"] as? String else { return nil }
        let idea = rawIdea.trimmingCharacters(in: .whitespacesAndNewlines)
        guard MontageContextSnapshot.isValidIdeaContent(idea),
              mode == .remake ? idea.isEmpty : !idea.isEmpty else { return nil }
        return MontageChatProposal(mode: mode, duration: duration.doubleValue, idea: idea)
    }

    /// Keep malformed or quoted blocks visible; hide only a valid standalone draft.
    static func displayText(_ reply: String) -> String {
        guard parse(reply) != nil, let block = block(in: reply) else { return reply }
        var text = reply
        text.removeSubrange(block.whole)
        return text.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private static func block(in reply: String) -> (content: Range<String.Index>, whole: Range<String.Index>)? {
        guard let start = reply.range(of: fence),
              start.lowerBound == reply.startIndex || reply[reply.index(before: start.lowerBound)] == "\n",
              reply.range(of: fence, range: start.upperBound..<reply.endIndex) == nil,
              let end = reply.range(of: "\n```", range: start.upperBound..<reply.endIndex),
              reply[end.upperBound...].trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
        return (start.upperBound..<end.lowerBound, start.lowerBound..<end.upperBound)
    }

    static let instruction = """
    当用户已给出足够明确的剪辑目标时，先用简短中文说明建议，再在回复末尾给出且只给出一个
    montage-proposal 代码块供 App 显示确认卡。没有明确目标或用户只问问题时不要生成方案。
    代码块 JSON 仅含 mode、target_duration_seconds、idea 三个字段，不含路径、素材身份、工具或审批。
    mode 使用 create（想法剪辑）、remake（纯参考复刻）、hybrid（参考加额外创作要求）；
    时长为 >0 且 <=3600 的秒数，优先用户指定值，否则沿用上下文目标时长或30秒。
    create/hybrid 的 idea 是完整的用户创作要求（情绪、节奏、结构和约束），不能只写标题；
    remake 的 idea 必须是空字符串，额外要求应使用 hybrid。参考片和素材由用户在 App 选择。
    示例：
    ```montage-proposal
    {"mode":"create","target_duration_seconds":30,"idea":"用自己的旅行素材剪一段安静的短片，先建立环境，再进入细节，最后停在开阔远景；不加字幕。"}
    ```
    方案只是讨论草稿，用户点击确认后才填入制作设置，不表示开始执行或已经完成剪辑。
    """
}

/// Compare only intake/run identity; background health updates do not stale a draft.
struct MontageProposalBaseline: Equatable, Sendable {
    let state: MontageOrchestrationState

    func matches(_ current: MontageOrchestrationState) -> Bool {
        var original = state
        var current = current
        original.engineHealth = .unknown
        current.engineHealth = .unknown
        return original == current
    }
}

struct PendingMontageChatProposal: Equatable, Sendable {
    let messageID: UUID
    let proposal: MontageChatProposal
    let baseline: MontageProposalBaseline
}
