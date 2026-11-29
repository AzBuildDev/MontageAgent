import Foundation

/// Internal test seam, never loaded from user input or added to CLI arguments.
struct ClaudeRequestTimeoutPolicy: Equatable {
    let response: TimeInterval
    let tool: TimeInterval
    let completion: TimeInterval

    // Preserve the existing one-shot client's 30-minute safety allowance.
    // A tool can include the 540-second permission hook, up to 4500 seconds
    // of reference music preparation (AppModel), then a model response.
    static let production = Self(response: 1800, tool: 540 + 4500 + 1800, completion: 1800)
}

/// Caller owns synchronization. Uptime avoids wall-clock/time-zone adjustments.
/// Only response/tool progress renews the wait; retries and diagnostics cannot
/// keep a broken connection alive forever. Each tool ID advances at most twice.
struct ClaudeRequestDeadline {
    private let policy: ClaudeRequestTimeoutPolicy
    private(set) var expiresAt: TimeInterval
    private var seenTools: Set<String> = []
    private var finishedTools: Set<String> = []
    private var runningTools: Set<String> = []
    private var terminal = false

    init(policy: ClaudeRequestTimeoutPolicy, now: TimeInterval = ProcessInfo.processInfo.systemUptime) {
        self.policy = policy
        expiresAt = now + policy.response
    }

    func isExpired(now: TimeInterval = ProcessInfo.processInfo.systemUptime) -> Bool {
        now >= expiresAt
    }

    mutating func observe(_ event: ClaudeSessionEvent, now: TimeInterval = ProcessInfo.processInfo.systemUptime) {
        guard !terminal else { return }
        switch event {
        case .textDelta(let text):
            guard !text.isEmpty else { return }
        case .toolStarted(let activity):
            guard seenTools.insert(activity.id).inserted, !finishedTools.contains(activity.id) else { return }
            runningTools.insert(activity.id)
        case .toolFinished(let activity):
            guard finishedTools.insert(activity.id).inserted else { return }
            runningTools.remove(activity.id)
        case .completed, .terminalError:
            terminal = true
            expiresAt = now + policy.completion
            return
        case .sessionStarted, .retry, .diagnostic:
            return
        }
        expiresAt = now + (runningTools.isEmpty ? policy.response : policy.tool)
    }
}

enum ClaudeRequestStopReason: Equatable {
    case cancelled
    case timedOut

    var message: String {
        switch self {
        case .cancelled: return "请求已取消；已开始的操作不会因此撤销，未自动重试。"
        case .timedOut: return "请求等待超时，未确认完成；已保留收到的内容，未自动重试。"
        }
    }

    static let recoveryInstruction = "请求超时、取消或连接中断后，只能由用户明确发起恢复；先重新读取当前任务、时间线及已有回执。未返回结果的写入状态未知，不能按失败重放，不恢复旧批准；讨论模式只核对恢复方案。"

    static let recoveryNotice = "已保留已收到的回复和工具结果；未返回结果的操作状态未知。请先重新读取当前任务、时间线和已有回执，核对已完成步骤，再明确提出重试；旧批准不会恢复。"
}
