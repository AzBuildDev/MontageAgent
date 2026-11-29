import XCTest
@testable import MontageAgent

@MainActor
final class OneSentenceSourceHandoffTests: XCTestCase {
    private func draft() -> OneSentenceProductionDraft {
        let configuration = AppConfiguration(workspaceRoot: "/tmp/handoff", pythonExecutable: "/usr/bin/python3",
            runRoot: "/tmp/handoff/runs", claudeExecutable: "/tmp/unused-claude")
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot(configuration.workspaceRoot)
        return .init(request: "剪一条30秒的旅行短片", configuration: configuration,
                     state: state, existingJobIDs: ["existing"])
    }

    private func context(_ draft: OneSentenceProductionDraft, draftID: UUID? = nil,
                         configuration: AppConfiguration? = nil,
                         baseline: MontageProductionDraft? = nil,
                         jobs: Set<String>? = nil, selected: String? = nil,
                         ready: Bool = true) -> OneSentenceSourceHandoff.Context {
        .init(draftID: draftID ?? draft.id, configuration: configuration ?? draft.configuration,
              baseline: baseline ?? draft.baseline, existingJobIDs: jobs ?? draft.existingJobIDs,
              selectedJobID: selected, jobsReady: ready)
    }

    private var verifiedSource: MontageMaterialSource {
        .localVerifiedFTS(.init(workspace: "/tmp/handoff",
            databasePath: "/tmp/handoff/semantic_databases/local-verified/index.sqlite",
            contractPath: "/tmp/handoff/semantic_databases/local-verified/contract.json",
            databaseSHA256: String(repeating: "a", count: 64),
            contractSHA256: String(repeating: "b", count: 64), mediaRoot: "/tmp/media"))
    }

    func testSetupCloseDoesNotInventSourceAndOnlyVerifiedCompletionBinds() throws {
        var draft = draft(), gate = OneSentenceSourceHandoff()
        let current = context(draft)
        let attempt = try XCTUnwrap(gate.begin(draft: draft, context: current))
        XCTAssertNil(draft.source, "Opening or closing setup is not an import receipt")
        XCTAssertTrue(gate.accepts(attempt, draft: draft, context: current, cancelled: false))
        draft.source = verifiedSource
        XCTAssertTrue(gate.finish(attempt))
        XCTAssertEqual(draft.source, verifiedSource)
        XCTAssertNil(gate.pending)
    }

    func testNoImportOrFailedDiscoveryKeepsDraftMissingAndAllowsExplicitRetry() throws {
        let draft = draft(), current = context(draft)
        var gate = OneSentenceSourceHandoff()
        let failed = try XCTUnwrap(gate.begin(draft: draft, context: current))
        // Failure has no source result to apply; the actual error belongs to the card.
        XCTAssertTrue(gate.finish(failed))
        XCTAssertNil(draft.source)
        XCTAssertEqual(draft.request, "剪一条30秒的旅行短片")
        let retry = try XCTUnwrap(gate.begin(draft: draft, context: current))
        XCTAssertNotEqual(retry.id, failed.id)
        XCTAssertFalse(gate.accepts(failed, draft: draft, context: current, cancelled: false))
    }

    func testSuspendedOldCompletionCannotBindOrClearNewRetryAfterCancellation() async throws {
        var draft = draft(), gate = OneSentenceSourceHandoff()
        let current = context(draft)
        let old = try XCTUnwrap(gate.begin(draft: draft, context: current))
        let source = verifiedSource
        // Queue a late completion on the same actor, then cancel before yielding.
        let oldCompletion = Task { @MainActor in
            if gate.accepts(old, draft: draft, context: current, cancelled: false) { draft.source = source }
            return gate.finish(old)
        }
        gate.cancel()
        let retry = try XCTUnwrap(gate.begin(draft: draft, context: current))
        let oldFinished = await oldCompletion.value
        XCTAssertFalse(oldFinished)
        XCTAssertNil(draft.source)
        XCTAssertEqual(gate.pending, retry)
        XCTAssertTrue(gate.accepts(retry, draft: draft, context: current, cancelled: false))
    }

    func testCancelledTaskResultCannotBindEvenBeforeCancellationObserverRuns() throws {
        let draft = draft(), current = context(draft)
        var gate = OneSentenceSourceHandoff()
        let attempt = try XCTUnwrap(gate.begin(draft: draft, context: current))
        XCTAssertFalse(gate.accepts(attempt, draft: draft, context: current, cancelled: true))
        XCTAssertNil(draft.source)
    }

    func testQueuedCompletionCannotCrossConfigurationChange() async throws {
        var draft = draft(), gate = OneSentenceSourceHandoff()
        var current = context(draft)
        let attempt = try XCTUnwrap(gate.begin(draft: draft, context: current))
        let source = verifiedSource
        let completion = Task { @MainActor in
            if gate.accepts(attempt, draft: draft, context: current, cancelled: false) { draft.source = source }
        }
        var changed = draft.configuration
        changed.pythonExecutable = "/tmp/another-python"
        current = context(draft, configuration: changed)
        await completion.value
        XCTAssertNil(draft.source)
        XCTAssertFalse(current.matches(draft))
        XCTAssertEqual(draft.request, "剪一条30秒的旅行短片")
        gate.cancel()
        current = context(draft)
        XCTAssertFalse(gate.accepts(attempt, draft: draft, context: current, cancelled: false),
                       "Restoring the old configuration must not resurrect an invalidated attempt")
    }

    func testUserChangedSourceIsNotOverwrittenByLateDiscovery() async throws {
        var draft = draft(), gate = OneSentenceSourceHandoff()
        let current = context(draft)
        let attempt = try XCTUnwrap(gate.begin(draft: draft, context: current))
        let source = verifiedSource
        let completion = Task { @MainActor in
            if gate.accepts(attempt, draft: draft, context: current, cancelled: false) { draft.source = source }
        }
        let userSelection = MontageMaterialSource.database(path: "/tmp/user-selected.sqlite", expectedSHA256: nil)
        draft.source = userSelection
        await completion.value
        XCTAssertEqual(draft.source, userSelection)
    }

    func testNewDraftTaskBaselineOrReadbackRejectsOriginalAttempt() throws {
        let draft = draft(), original = context(draft)
        var gate = OneSentenceSourceHandoff()
        let attempt = try XCTUnwrap(gate.begin(draft: draft, context: original))
        var changedState = MontageOrchestrationState.default
        changedState.setWorkspaceRoot(draft.configuration.workspaceRoot)
        changedState.setIdea("another request")
        let changedBaseline = MontageProductionDraft(state: changedState)
        let missingCard = OneSentenceSourceHandoff.Context(draftID: nil, configuration: draft.configuration,
            baseline: draft.baseline, existingJobIDs: draft.existingJobIDs, selectedJobID: nil, jobsReady: true)
        for changed in [context(draft, draftID: UUID()), context(draft, baseline: changedBaseline),
                        context(draft, jobs: ["new-job"]), context(draft, selected: "existing"),
                        context(draft, ready: false), missingCard] {
            XCTAssertFalse(gate.accepts(attempt, draft: draft, context: changed, cancelled: false))
            var freshGate = OneSentenceSourceHandoff()
            XCTAssertNil(freshGate.begin(draft: draft, context: changed))
        }
        XCTAssertNil(gate.begin(draft: draft, context: original), "Repeated close/retry cannot duplicate an active read")
    }
}
