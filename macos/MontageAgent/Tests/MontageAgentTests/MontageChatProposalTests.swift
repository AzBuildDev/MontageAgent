import XCTest
import Foundation
@testable import MontageAgent

@MainActor
final class MontageChatProposalTests: XCTestCase {
    private let idea = "宁静的北海道旅行，环境到细节再到开阔远景，不加字幕。"

    private func reply(mode: String = "create", duration: String = "45", idea: String? = nil) -> String {
        let idea = idea ?? self.idea
        let encoded = String(data: try! JSONEncoder().encode(idea), encoding: .utf8)!
        return "建议先建立环境，再进入细节。\n\n```montage-proposal\n{\"mode\":\"\(mode)\",\"target_duration_seconds\":\(duration),\"idea\":\(encoded)}\n```"
    }

    private func store() -> MontageOrchestrationStore {
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot("/tmp/proposal-test")
        state.setMaterialSource(.database(path: "/tmp/original.sqlite", expectedSHA256: nil))
        return MontageOrchestrationStore(state: state)
    }

    func testValidProposalAndDisplay() throws {
        let parsed = try XCTUnwrap(MontageChatProposal.parse(reply()))
        XCTAssertEqual(parsed.mode, .create)
        XCTAssertEqual(parsed.targetDurationSeconds, 45)
        XCTAssertEqual(parsed.idea, idea)
        XCTAssertEqual(MontageChatProposal.displayText(reply()), "建议先建立环境，再进入细节。")
    }

    func testInvalidOrAmbiguousBlocksStayVisible() {
        let valid = reply()
        for value in ["普通讨论", valid + "\n继续执行", valid + "\n" + valid,
                      "> " + valid.replacingOccurrences(of: "建议先建立环境，再进入细节。\n\n", with: ""),
                      valid.replacingOccurrences(of: "```montage-proposal", with: "```json"),
                      valid.replacingOccurrences(of: "\"idea\":", with: "\"source_path\":\"/tmp/fake\",\"idea\":"),
                      reply(mode: "discover"), reply(mode: "unknown"), reply(idea: " "),
                      reply(mode: "remake"), reply(duration: "true"), reply(duration: "0"),
                      reply(duration: "3601"), reply(duration: "1e999"), reply(duration: "\"30\""),
                      reply(idea: String(repeating: "a", count: 10001)), reply(idea: "bad\0idea")] {
            XCTAssertNil(MontageChatProposal.parse(value), value)
            XCTAssertEqual(MontageChatProposal.displayText(value), value)
        }
    }

    func testAtomicApplyKeepsMaterialAndProfileAndInvalidatesOldRun() throws {
        let store = store()
        store.updateIdea("旧想法")
        store.updateProfile(.talkingHead)
        XCTAssertTrue(store.projectRun(runID: "run-proposal-old", nextAction: "await_approval:intake", approvalGate: "intake"))
        let original = store.state
        let proposal = try XCTUnwrap(MontageChatProposal.parse(reply()))
        XCTAssertTrue(store.applyChatProposal(proposal, baseline: MontageProposalBaseline(state: original)))
        XCTAssertEqual(store.state.materialSource, original.materialSource)
        XCTAssertEqual(store.state.profile, .talkingHead)
        XCTAssertEqual(store.state.idea, idea)
        XCTAssertEqual(store.state.targetDurationSeconds, 45)
        XCTAssertNil(store.state.runProjection)
        XCTAssertEqual(store.state.engineHealth, original.engineHealth)
    }

    func testRemakeAndHybridPreserveUserReference() throws {
        for mode in ["remake", "hybrid"] {
            let store = store()
            store.updateMode(.hybrid)
            store.updateReferenceVideo("/tmp/user-reference.mov")
            store.updateIdea("old")
            let proposal = try XCTUnwrap(MontageChatProposal.parse(reply(mode: mode, idea: mode == "remake" ? "" : idea)))
            XCTAssertTrue(store.applyChatProposal(proposal, baseline: MontageProposalBaseline(state: store.state)))
            XCTAssertEqual(store.state.referenceVideoPath, "/tmp/user-reference.mov")
            XCTAssertEqual(store.state.idea, mode == "remake" ? "" : idea)
            XCTAssertEqual(store.state.materialSource?.path, "/tmp/original.sqlite")
        }
    }

    func testCreateClearsReferenceOnlyThroughExistingModeRules() throws {
        let store = store()
        store.updateMode(.remake)
        store.updateReferenceVideo("/tmp/user-reference.mov")
        let proposal = try XCTUnwrap(MontageChatProposal.parse(reply()))
        XCTAssertTrue(store.applyChatProposal(proposal, baseline: MontageProposalBaseline(state: store.state)))
        XCTAssertEqual(store.state.referenceVideoPath, "")
        XCTAssertEqual(store.state.idea, idea)
    }

    func testChangedIntakeRejectsWithoutOverwriting() throws {
        let proposal = try XCTUnwrap(MontageChatProposal.parse(reply()))
        let mutations: [(MontageOrchestrationStore) -> Void] = [
            { $0.updateWorkspaceRoot("/tmp/other") }, { $0.updateIdea("manual idea") },
            { $0.updateTargetDuration(90) }, { $0.updateMode(.remake) },
            { $0.updateProfile(.clipFactory) }, { $0.updateMaterialSource(nil) },
            { _ = $0.projectRun(runID: "run-proposal-new", nextAction: "await_approval:intake", approvalGate: "intake") }
        ]
        for mutate in mutations {
            let store = store()
            let baseline = MontageProposalBaseline(state: store.state)
            mutate(store)
            let current = store.state
            XCTAssertFalse(store.applyChatProposal(proposal, baseline: baseline))
            XCTAssertEqual(store.state, current)
        }
    }

    func testEngineHealthAloneDoesNotStaleDraft() throws {
        let store = store()
        let baseline = MontageProposalBaseline(state: store.state)
        store.updateEngineHealth(.ready)
        XCTAssertTrue(store.applyChatProposal(try XCTUnwrap(MontageChatProposal.parse(reply())), baseline: baseline))
        XCTAssertEqual(store.state.engineHealth, .ready)
    }

    private final class Runner: ClaudeSessionRunning {
        var handle: ClaudeRunHandle!
        var starts = 0
        func start(prompt: String, montageContextJSON: String, resumeSessionID: String?) throws -> ClaudeRunHandle {
            starts += 1
            return handle
        }
    }

    private func fixture(events: [ClaudeSessionEvent], strict: Bool = false, error: Error? = nil) throws -> (ClaudeChatModel, MontageOrchestrationStore, Runner) {
        let store = store()
        if strict { store.updateIdea("already complete") }
        let runner = Runner()
        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream()
        for event in events { continuation.yield(event) }
        continuation.finish(throwing: error)
        runner.handle = ClaudeRunHandle(events: stream, cancel: {})
        let model = ClaudeChatModel(
            runnerProvider: { runner },
            contextProvider: { strict ? store.snapshot : nil },
            conversationContextProvider: { try? MontageConversationContext(state: store.state) },
            intakeStore: store
        )
        return (model, store, runner)
    }

    func testCompletedDiscussionNeedsExplicitConfirmationAndNoExtraRequest() async throws {
        let (model, store, runner) = try fixture(events: [.textDelta(reply()), .completed])
        let original = store.state
        await model.send("帮我剪宁静旅行")
        XCTAssertNotNil(model.pendingProposal)
        XCTAssertEqual(store.state, original)
        XCTAssertFalse(model.messages.last!.text.contains("montage-proposal"))
        XCTAssertTrue(model.confirmProposal())
        XCTAssertEqual(store.state.idea, idea)
        XCTAssertNil(store.state.runProjection)
        XCTAssertNil(model.pendingProposal)
        XCTAssertFalse(model.confirmProposal())
        XCTAssertEqual(runner.starts, 1)
    }

    func testFailedTerminalOrStrictReplyCannotOfferDraft() async throws {
        let fixtures: [(Bool, [ClaudeSessionEvent], Error?)] = [
            (false, [.textDelta(reply()), .terminalError("failed")], nil),
            (false, [.textDelta(reply())], nil),
            (false, [.textDelta(reply())], ClaudeSessionError.invalidPrompt),
            (false, [.textDelta(reply()), .completed], ClaudeSessionError.cancelled),
            (true, [.textDelta(reply()), .completed], nil)
        ]
        for (strict, events, error) in fixtures {
            let (model, store, _) = try fixture(events: events, strict: strict, error: error)
            let original = store.state
            await model.send("hello")
            XCTAssertNil(model.pendingProposal)
            XCTAssertFalse(model.confirmProposal())
            XCTAssertEqual(store.state, original)
        }
    }

    func testDismissAndNewConversationDoNotChangeIntake() async throws {
        for reset in [false, true] {
            let (model, store, _) = try fixture(events: [.textDelta(reply()), .completed])
            let original = store.state
            await model.send("hello")
            if reset { model.newConversation() } else { model.dismissProposal() }
            XCTAssertNil(model.pendingProposal)
            XCTAssertEqual(store.state, original)
        }
    }

    func testNewMessageAndStaleConfirmationInvalidatePriorProposal() async throws {
        let (model, store, _) = try fixture(events: [.textDelta(reply()), .completed])
        await model.send("first")
        store.updateTargetDuration(90)
        XCTAssertFalse(model.confirmProposal())
        XCTAssertEqual(store.state.targetDurationSeconds, 90)
        XCTAssertNotNil(model.proposalNotice)
        await model.send("second")
        XCTAssertNil(model.pendingProposal)
    }

    func testCancellationNeverPublishesPartialProposal() async throws {
        let store = store()
        let runner = Runner()
        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream()
        runner.handle = ClaudeRunHandle(events: stream, cancel: { continuation.finish() })
        let model = ClaudeChatModel(runnerProvider: { runner },
                                    conversationContextProvider: { try? MontageConversationContext(state: store.state) },
                                    intakeStore: store)
        let task = Task { await model.send("hello") }
        while !model.isRunning { await Task.yield() }
        continuation.yield(.textDelta(reply()))
        model.cancel()
        await task.value
        XCTAssertNil(model.pendingProposal)
        XCTAssertEqual(store.state.idea, "")
    }

    func testExplicitDiscussionWorksWithCompleteSettingsWithoutExecutionContext() async throws {
        let store = store()
        store.updateIdea("existing idea")
        store.updateTargetDuration(90)
        let runner = Runner()
        let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream()
        continuation.yield(.textDelta(reply()))
        continuation.yield(.completed)
        continuation.finish()
        runner.handle = ClaudeRunHandle(events: stream, cancel: {})
        var strictContextReads = 0
        let model = ClaudeChatModel(runnerProvider: { runner }, contextProvider: {
            strictContextReads += 1
            return store.snapshot
        }, intakeStore: store)
        let original = store.state
        await model.send("把方案改得更安静", discussionOnly: true)
        XCTAssertEqual(strictContextReads, 0)
        XCTAssertNotNil(model.pendingProposal)
        XCTAssertEqual(store.state, original)
    }

    func testDiscussionRequestWithoutDraftContextCannotFallThroughToExecution() async throws {
        let store = store()
        store.updateIdea("complete")
        let runner = Runner()
        let model = ClaudeChatModel(runnerProvider: { runner }, contextProvider: { store.snapshot })
        await model.send("仅讨论", discussionOnly: true)
        XCTAssertEqual(runner.starts, 0)
        XCTAssertEqual(model.phase, .failed(ClaudeChatModel.contextIncompleteMessage))
    }

    func testDiscussionCarriesValidDurationAndOmitsInvalidDraftDuration() throws {
        let store = store()
        store.updateTargetDuration(90)
        let context = try MontageConversationContext(state: store.state)
        var object = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(context.makeSystemContextJSON().utf8)) as? [String: Any])
        XCTAssertEqual(object["target_duration_seconds"] as? Double, 90)
        XCTAssertTrue(MontageConversationContext.validateSystemContextObject(object))
        let badValues: [Any] = [true, "90", 0, 3601]
        for bad in badValues {
            object["target_duration_seconds"] = bad
            XCTAssertFalse(MontageConversationContext.validateSystemContextObject(object))
        }
        var invalidState = store.state
        invalidState.targetDurationSeconds = .nan
        XCTAssertNil(try MontageConversationContext(state: invalidState).targetDurationSeconds)
    }
}
