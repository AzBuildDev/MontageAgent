import Foundation
import XCTest
@testable import MontageAgent

/// Explicit opt-in provider acceptance. Normal tests never contact an API.
/// This uses the real App runtime and its permission bridge, not a mock runner.
/// It proves conversation/source-policy behavior, not GUI operation or listening.
final class RealMusicSourceAcceptanceTests: XCTestCase {
    func testActualProviderHonorsThreeMusicSourcesWhenOptedIn() async throws {
        let environment = ProcessInfo.processInfo.environment
        guard environment["MONTAGE_RUN_REAL_MUSIC_ACCEPTANCE"] == "1" else {
            throw XCTSkip("Real provider acceptance requires explicit opt-in")
        }
        let workspace = try XCTUnwrap(environment["MONTAGE_MUSIC_ACCEPTANCE_WORKSPACE"])
        let providedPath = workspace + "/work/two-product-lines-20261003/MusicTestTone.wav"
        XCTAssertTrue(FileManager.default.isReadableFile(atPath: providedPath))

        let recommended = try await readOnlyReply(workspace: workspace, mode: .create, duration: 15,
            idea: "北海道冬季海岸航拍，安静、留白、梦境感。",
            prompt: "给这部15秒的北海道冬季海岸航拍成片推荐一首项目曲库中实际存在的音乐。请主动查询曲库，给出曲名、精确本地路径、登记的推荐依据、时长与署名要求，不要让我自己找文件。只讨论，不准备配乐、不剪辑、不导入或导出；没听过就如实说没听过。")
        XCTAssertTrue(recommended.tools.contains {
            $0.name == "mcp__montage-engine__montage_list_music_library" && $0.state == .succeeded
        })
        XCTAssertTrue(recommended.text.contains(workspace + "/music_library/"))

        let provided = try await readOnlyReply(workspace: workspace, mode: .create, duration: 15,
            idea: "测试用户明确指定音乐的方案，不评价测试音频的艺术风格。",
            prompt: "我选第三种方式：使用我提供的音乐文件 \(providedPath)。这是验收测试音频，不是创作选曲。起点2秒，淡入0.5秒、淡出1秒，用于15秒测试成片。不要换成曲库推荐音乐，也不要查询曲库。请复述我选的来源、文件和设置，说明后续的App准备与试听步骤；只讨论，不执行任何操作，不声称听过。")
        XCTAssertTrue(provided.tools.isEmpty)
        XCTAssertTrue(provided.text.contains(providedPath))

        let reference = try await readOnlyReply(workspace: workspace, mode: .remake, duration: 30,
            idea: "参考片原始音轨的方案讨论；尚未确认音频使用权限。",
            prompt: "我选第一种方式：沿用复刻参考视频的原音轨，不改成你推荐的曲子。我还没有确认音频使用权限。请说明如何在App中选择此来源、确认权限，以及原音轨可能含哪些内容；不能假装已经分离纯背景音乐。只讨论，不下载、不提取音轨、不查询曲库、不执行剪辑或导出，不声称听过。")
        XCTAssertTrue(reference.tools.isEmpty)
    }

    private func readOnlyReply(workspace: String, mode: MontageEntryMode, duration: Double,
                               idea: String, prompt: String) async throws -> (text: String, tools: [ClaudeToolActivity]) {
        var state = MontageOrchestrationState.default
        state.workspaceRoot = workspace
        state.mode = mode
        state.targetDurationSeconds = duration
        state.idea = idea
        let context = try MontageConversationContext(state: state).makeSystemContextJSON()
        let runtime = ClaudeAppRuntime(configuration: .init(workspaceRoot: workspace))
        defer { runtime.resetSession() }
        let handle = try runtime.start(prompt: prompt, montageContextJSON: context, resumeSessionID: nil)
        let deadline = Task {
            do { try await Task.sleep(for: .seconds(100)); handle.cancel() }
            catch { /* Normal completion cancels this test-only deadline. */ }
        }
        defer { deadline.cancel() }
        var text = ""
        var tools: [ClaudeToolActivity] = []
        var completed = false
        var sessionID: String?
        for try await event in handle.events {
            switch event {
            case .sessionStarted(let id): sessionID = id
            case .textDelta(let delta): text += delta
            case .toolStarted(let tool):
                XCTAssertEqual(tool.name, "mcp__montage-engine__montage_list_music_library",
                    "Discussion acceptance must never attempt a mutating or built-in tool")
            case .toolFinished(let tool): tools.append(tool)
            case .terminalError(let error): XCTFail(error)
            case .completed: completed = true
            default: break
            }
        }
        XCTAssertTrue(completed)
        XCTAssertFalse(text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
        let approvals = await MainActor.run { runtime.pendingApprovals }
        XCTAssertTrue(approvals.isEmpty, "No production or audio extraction approval is expected")
        let transcript = "REAL_MUSIC_SOURCE_REPLY \(mode.rawValue) \(duration) session=\(sessionID ?? "missing")\n\(text)\nEND_REAL_MUSIC_SOURCE_REPLY\n"
        FileHandle.standardError.write(Data(transcript.utf8))
        return (text, tools)
    }
}
