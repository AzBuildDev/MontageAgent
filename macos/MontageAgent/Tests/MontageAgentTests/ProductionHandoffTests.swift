import XCTest
import Foundation
import AppKit
import SwiftUI
@testable import MontageAgent

final class ProductionHandoffTests: XCTestCase {
    @MainActor
    func testAppearanceRefreshWaitsForStaleWorkspaceReadToFinish() async throws {
        let (model, root, _) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        try writeJobs(["current"], root: root)
        try Data().write(to: root.appendingPathComponent("block"))
        let oldRead = Task { await model.refreshOpenMontageJobs() }
        let deadline = Date().addingTimeInterval(3)
        while !FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path), Date() < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
        model.configuration.runRoot += "-changed"
        model.refreshOpenMontageJobsInBackground()
        try Data().write(to: root.appendingPathComponent("release"))
        await oldRead.value
        let finish = Date().addingTimeInterval(3)
        while model.openMontageJobsReadback != .ready, Date() < finish {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(model.openMontageJobsReadback, .ready)
        XCTAssertEqual(model.currentOpenMontageJob?.id, "current")
        let lines = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
        XCTAssertEqual(lines.split(separator: "\n").count, 2)
    }
    @MainActor
    func testAppearanceReadbackSurvivesCallerCancellation() async throws {
        let (model, root, _) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        try writeJobs(["current"], root: root)
        try Data().write(to: root.appendingPathComponent("block"))
        let appearance = Task {
            model.refreshOpenMontageJobsInBackground()
            try? await Task.sleep(for: .seconds(3))
        }
        let deadline = Date().addingTimeInterval(3)
        while !FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path), Date() < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
        appearance.cancel()
        try Data().write(to: root.appendingPathComponent("release"))
        let finish = Date().addingTimeInterval(3)
        while model.openMontageJobsReadback == .loading, Date() < finish {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(model.openMontageJobsReadback, .ready)
        XCTAssertEqual(model.currentOpenMontageJob?.id, "current")
    }
    @MainActor
    func testWorkbenchReadbackSurvivesTransientViewRemoval() async throws {
        let (model, root, _) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        try writeJobs(["current"], root: root)
        try Data().write(to: root.appendingPathComponent("block"))
        let host = NSHostingView(rootView: OpenMontageView().environmentObject(model))
        host.frame = NSRect(x: 0, y: 0, width: 1000, height: 760)
        let window = NSWindow(contentRect: host.frame, styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = host
        window.orderFront(nil)
        defer { window.orderOut(nil); window.contentView = nil }
        let deadline = Date().addingTimeInterval(3)
        while !FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path), Date() < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
        window.contentView = nil
        try Data().write(to: root.appendingPathComponent("release"))
        let finish = Date().addingTimeInterval(3)
        while model.openMontageJobsReadback == .loading, Date() < finish {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(model.openMontageJobsReadback, .ready)
        XCTAssertEqual(model.currentOpenMontageJob?.id, "current")
        XCTAssertNil(model.message)
    }
    @MainActor
    private func fixture() throws -> (AppModel, URL, UserDefaults) {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("production-handoff-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        let script = """
        import json, pathlib, sys, time
        root = pathlib.Path(__file__).resolve().parent.parent
        for line in sys.stdin:
            request = json.loads(line)
            command = request['command']
            with (root / 'commands.log').open('a') as f:
                f.write(str(command) + '\\n')
            jobs = json.loads((root / 'jobs.json').read_text())
            if (root / 'block').exists():
                (root / 'started').touch()
                deadline = time.monotonic() + 5
                while not (root / 'release').exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
            print(json.dumps({'id': request.get('id'), 'ok': True, 'result': {'jobs': jobs,
                'native_write_pending': (root / 'native-pending').exists()}}), flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "production-handoff-\(UUID())"))
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        defaults.set(root.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        return (AppModel(defaults: defaults), root, defaults)
    }

    private func writeJobs(_ ids: [String], root: URL) throws {
        let jobs = ids.map { id in
            ["job_id": id, "plan_path": root.appendingPathComponent("\(id).json").path,
             "plan_sha256": String(repeating: "a", count: 64), "status": "assembly_plan_ready",
             "shot_count": 2, "duration_seconds": 15, "deferred_components": [],
             "semantic_confirmation_required": false] as [String: Any]
        }
        try JSONSerialization.data(withJSONObject: jobs).write(to: root.appendingPathComponent("jobs.json"))
    }

    @MainActor
    func testJobReadbackShowsAndClearsNativePendingOnlyOnFreshRead() async throws {
        let (model, root, _) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        try writeJobs(["current"], root: root)
        let marker = root.appendingPathComponent("native-pending")
        try Data().write(to: marker)
        await model.refreshOpenMontageJobs()
        XCTAssertEqual(model.nativeWritePending, true)
        try FileManager.default.removeItem(at: marker)
        XCTAssertEqual(model.nativeWritePending, true)
        await model.refreshOpenMontageJobs()
        XCTAssertEqual(model.nativeWritePending, false)
        model.configuration.runRoot += "-changed"
        XCTAssertNil(model.nativeWritePending)
    }

    @MainActor
    func testCanonicalRefreshPreservesHistoricalTaskAcrossChatWorkbenchNavigation() async throws {
        let (model, root, _) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        try writeJobs(["old", "latest"], root: root)
        await model.refreshOpenMontageJobs()
        XCTAssertEqual(model.currentOpenMontageJob?.id, "latest", model.message ?? "")
        model.openMontageWorkbenchSelection.select("old", in: model.openMontageJobs)
        let state = model.orchestrationStore.state
        var navigation = AppNavigationState(section: .openMontage)
        let chat = ContentViewDetail.chat(store: model.orchestrationStore) { navigation.select(.openMontage) }
        navigation.select(.chat)
        XCTAssertTrue(chat.store === model.orchestrationStore)
        chat.onOpenWorkbench?()
        XCTAssertEqual(navigation.section, .openMontage)
        try writeJobs(["old", "latest", "new-version"], root: root)
        await model.refreshOpenMontageJobs()
        XCTAssertEqual(model.currentOpenMontageJob?.id, "old")
        XCTAssertEqual(model.orchestrationStore.state, state)
        XCTAssertNil(model.selectedRunID)
        XCTAssertNil(model.currentOpenMontageJob?.finalStatus)
        let log = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
        XCTAssertEqual(log.split(separator: "\n").map(String.init), ["list_openmontage_jobs", "list_openmontage_jobs"])
    }

    @MainActor
    func testRemovedTaskAndWorkspaceSwitchDropPinsAndMusicDraftScope() async throws {
        let (model, root, defaults) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        try writeJobs(["old", "latest"], root: root)
        await model.refreshOpenMontageJobs()
        model.openMontageWorkbenchSelection.select("old", in: model.openMontageJobs)
        model.openMontageWorkbenchSelection.toggleMusic(for: "old")
        try writeJobs(["latest"], root: root)
        await model.refreshOpenMontageJobs()
        XCTAssertEqual(model.currentOpenMontageJob?.id, "latest")
        XCTAssertNil(model.openMontageWorkbenchSelection.pinnedJobID)
        XCTAssertNil(model.openMontageWorkbenchSelection.musicJobID)
        try writeJobs(["latest", "new-version"], root: root)
        await model.refreshOpenMontageJobs()
        model.openMontageWorkbenchSelection.select("latest", in: model.openMontageJobs)
        model.openMontageWorkbenchSelection.toggleMusic(for: "latest")
        model.updateConfiguration(workspaceRoot: root.appendingPathComponent("another").path,
            pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("another/runs").path)
        XCTAssertNil(model.currentOpenMontageJob)
        XCTAssertTrue(model.openMontageJobs.isEmpty)
        XCTAssertNil(model.openMontageWorkbenchSelection.pinnedJobID)
        XCTAssertNil(model.openMontageWorkbenchSelection.musicJobID)
        let restarted = AppModel(defaults: defaults)
        XCTAssertNil(restarted.openMontageWorkbenchSelection.pinnedJobID)
        XCTAssertNil(restarted.currentOpenMontageJob)
    }

    @MainActor
    func testReturnNavigationDoesNotRestoreApprovalsOrRunProjection() throws {
        let (model, root, _) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        var navigation = AppNavigationState(section: .openMontage)
        let workbench = OpenMontageView(onReturnToChat: { navigation.select(.chat) })
        let state = model.orchestrationStore.state
        workbench.onReturnToChat?()
        XCTAssertEqual(navigation.section, .chat)
        XCTAssertEqual(model.orchestrationStore.state, state)
        XCTAssertNil(state.runProjection)
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("commands.log").path))
    }

    @MainActor
    func testLateJobReadbackAndSameJobIDCannotCrossWorkspace() async throws {
        let (model, rootA, _) = try fixture()
        let (_, rootB, _) = try fixture()
        defer {
            try? FileManager.default.removeItem(at: rootA)
            try? FileManager.default.removeItem(at: rootB)
        }
        try writeJobs(["same-id", "latest-A"], root: rootA)
        await model.refreshOpenMontageJobs()
        model.openMontageWorkbenchSelection.select("same-id", in: model.openMontageJobs)
        model.openMontageWorkbenchSelection.toggleMusic(for: "same-id")
        try Data().write(to: rootA.appendingPathComponent("block"))
        let refresh = Task { await model.refreshOpenMontageJobs() }
        let started = rootA.appendingPathComponent("started")
        let deadline = Date().addingTimeInterval(3)
        while !FileManager.default.fileExists(atPath: started.path), Date() < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: started.path))
        model.updateConfiguration(workspaceRoot: rootB.path, pythonExecutable: "/usr/bin/python3",
            runRoot: rootB.appendingPathComponent("runs").path)
        try Data().write(to: rootA.appendingPathComponent("release"))
        await refresh.value
        XCTAssertTrue(model.openMontageJobs.isEmpty)
        XCTAssertNil(model.currentOpenMontageJob)
        XCTAssertNil(model.openMontageWorkbenchSelection.pinnedJobID)
        XCTAssertNil(model.openMontageWorkbenchSelection.musicJobID)
        try writeJobs(["same-id", "latest-B"], root: rootB)
        await model.refreshOpenMontageJobs()
        XCTAssertEqual(model.currentOpenMontageJob?.id, "latest-B")
        XCTAssertTrue(try XCTUnwrap(model.currentOpenMontageJob?.planPath).hasPrefix(rootB.path))
        XCTAssertNil(model.openMontageWorkbenchSelection.pinnedJobID)
        XCTAssertNil(model.openMontageWorkbenchSelection.musicJobID)
    }

    private final class ProposalRunner: ClaudeSessionRunning {
        var starts = 0
        func start(prompt: String, montageContextJSON: String, resumeSessionID: String?) throws -> ClaudeRunHandle {
            starts += 1
            let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream()
            continuation.yield(.textDelta("""
            建议先远景再细节。
            ```montage-proposal
            {"mode":"create","target_duration_seconds":30,"idea":"宁静旅行，从环境到细节。"}
            ```
            """))
            continuation.yield(.completed)
            continuation.finish()
            return ClaudeRunHandle(events: stream, cancel: {})
        }
    }

    @MainActor
    private func proposalChat(store: MontageOrchestrationStore, runner: ProposalRunner) -> ClaudeChatModel {
        ClaudeChatModel(runnerProvider: { runner }, contextProvider: { nil },
            conversationContextProvider: { try? MontageConversationContext(state: store.state) }, intakeStore: store)
    }

    @MainActor
    func testConfirmedProposalPersistsInputsButNotTaskOrAuthorityAfterNavigationAndRelaunch() async throws {
        let (_, root, defaults) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let storage = MontageProductionDraftStore(defaults: defaults)
        let model = AppModel(defaults: defaults, draftStore: storage)
        model.orchestrationStore.updateMaterialSource(.database(path: root.appendingPathComponent("index.sqlite").path, expectedSHA256: nil))
        let runner = ProposalRunner()
        let chat = proposalChat(store: model.orchestrationStore, runner: runner)
        await chat.send("帮我准备宁静旅行")
        XCTAssertNotNil(chat.pendingProposal)
        XCTAssertTrue(chat.confirmProposal())
        var navigation = AppNavigationState()
        navigation.select(.openMontage)
        navigation.select(.chat)
        let restarted = AppModel(defaults: defaults, draftStore: storage)
        XCTAssertEqual(restarted.orchestrationStore.state.idea, "宁静旅行，从环境到细节。")
        XCTAssertEqual(restarted.orchestrationStore.state.targetDurationSeconds, 30)
        XCTAssertEqual(restarted.orchestrationStore.state.mode, .create)
        XCTAssertEqual(restarted.orchestrationStore.state.materialSource, model.orchestrationStore.state.materialSource)
        XCTAssertNil(restarted.currentOpenMontageJob)
        XCTAssertNil(restarted.orchestrationStore.state.runProjection)
        XCTAssertEqual(restarted.orchestrationStore.state.engineHealth, .unknown)
        XCTAssertEqual(runner.starts, 1)
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("commands.log").path))
    }

    @MainActor
    func testPendingProposalCannotOverwriteAnotherWorkspaceDraft() async throws {
        let (_, root, defaults) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let storage = MontageProductionDraftStore(defaults: defaults)
        let model = AppModel(defaults: defaults, draftStore: storage)
        model.orchestrationStore.updateIdea("A 原草稿")
        let runner = ProposalRunner()
        let chat = proposalChat(store: model.orchestrationStore, runner: runner)
        await chat.send("先讨论，不执行")
        XCTAssertNotNil(chat.pendingProposal)
        let rootB = root.appendingPathComponent("B").path
        model.updateConfiguration(workspaceRoot: rootB, pythonExecutable: "/usr/bin/python3", runRoot: rootB + "/runs")
        model.orchestrationStore.updateIdea("B 独立草稿")
        let before = model.orchestrationStore.state
        XCTAssertFalse(chat.confirmProposal())
        XCTAssertEqual(model.orchestrationStore.state, before)
        XCTAssertNil(model.currentOpenMontageJob)
        model.updateConfiguration(workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("runs").path)
        XCTAssertEqual(model.orchestrationStore.state.idea, "A 原草稿")
        XCTAssertNil(model.orchestrationStore.state.runProjection)
        XCTAssertEqual(runner.starts, 1)
    }
}
