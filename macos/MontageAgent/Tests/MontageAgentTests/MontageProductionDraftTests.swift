import XCTest
import Foundation
@testable import MontageAgent

@MainActor
final class MontageProductionDraftTests: XCTestCase {
    private func fixture() throws -> (UserDefaults, MontageProductionDraftStore, URL) {
        let suite = "montage-production-draft-tests-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(suite)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set(root.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        addTeardownBlock {
            defaults.removePersistentDomain(forName: suite)
            try? FileManager.default.removeItem(at: root)
        }
        return (defaults, MontageProductionDraftStore(defaults: defaults), root)
    }

    private func inputs(root: URL, mode: MontageEntryMode = .create) -> MontageOrchestrationState {
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot(root.path)
        state.setMode(mode)
        state.setTargetDuration(15)
        state.setIdea("近岸白浪，再到更开阔的海面\n保留舒缓节奏")
        state.setMaterialSource(.database(path: root.appendingPathComponent("index.sqlite").path, expectedSHA256: nil))
        state.setReferenceVideo(root.appendingPathComponent("reference.mp4").path)
        return state
    }

    private func saveReferenceRecovery(defaults: UserDefaults, state: MontageOrchestrationState) throws {
        let configuration = AppConfiguration(
            workspaceRoot: state.workspaceRoot,
            pythonExecutable: "/usr/bin/python3",
            runRoot: try XCTUnwrap(defaults.string(forKey: "montage.runRoot")),
            claudeExecutable: "/usr/bin/false"
        )
        let directory = configuration.runRoot + "/.reference-analysis/a"
        let analysis = ReferenceAnalysisResult(
            analysisID: "a", analysisContainerPath: directory,
            mechanicalAnalysisPath: directory + "/mechanical.json",
            analyzerReceiptPath: directory + "/analyzer.json",
            referenceSourcePath: state.referenceVideoPath,
            referenceFileSHA256: String(repeating: "a", count: 64),
            mechanicalAnalysisSHA256: String(repeating: "b", count: 64),
            shots: [.init(shotID: "s1", inSeconds: 0, outSeconds: 2, frames: [
                .init(index: 0, timeSeconds: 0, absolutePath: directory + "/first.jpg", sha256: String(repeating: "c", count: 64)),
                .init(index: 1, timeSeconds: 1, absolutePath: directory + "/middle.jpg", sha256: String(repeating: "d", count: 64)),
                .init(index: 2, timeSeconds: 2, absolutePath: directory + "/last.jpg", sha256: String(repeating: "e", count: 64))
            ])],
            audioStatus: "audio_not_reviewed", understandingStatus: "mechanical_only",
            nextAction: "agent_frame_review_required"
        )
        XCTAssertTrue(analysis.passesProjectionValidation)
        var job = ReferenceVisionJobState()
        job.phase = .qwenGeneration
        job.totalItems = 1
        let record = ReferenceVisionRecoveryRecord(configuration: configuration, state: state,
                                                  analysis: analysis, job: job, canonicalReviewProjection: nil)
        XCTAssertNotNil(record.restoredState(configuration: configuration))
        try ReferenceVisionRecoveryStore.save(record)
    }

    func testFourModesRoundTripOnlyInputsAndNeverRestoreAuthority() throws {
        let (defaults, storage, root) = try fixture()
        for mode in MontageEntryMode.allCases {
            var original = inputs(root: root, mode: mode)
            original.projectRun(runID: "run-old", nextAction: "await_approval:intake", approvalGate: "intake")
            original.setEngineHealth(.ready)
            storage.save(MontageProductionDraft(state: original))
            let data = try XCTUnwrap(defaults.data(forKey: MontageProductionDraftStore.key(workspaceRoot: root.path)))
            var object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
            XCTAssertEqual(Set(object.keys), ["workspaceRoot", "mode", "profile", "targetDurationSeconds", "idea", "materialSource", "referenceVideoPath"])
            object["runProjection"] = ["runID": "run-forged", "approvalGate": "approved"]
            object["engineHealth"] = "ready"
            object["confirmToken"] = "must-never-be-restored"
            defaults.set(try JSONSerialization.data(withJSONObject: object),
                         forKey: MontageProductionDraftStore.key(workspaceRoot: root.path))
            let restored = try XCTUnwrap(storage.load(workspaceRoot: root.path)?.restoredState(workspaceRoot: root.path))
            XCTAssertEqual(MontageProductionDraft(state: restored), MontageProductionDraft(state: original))
            XCTAssertNil(restored.runProjection)
            XCTAssertEqual(restored.engineHealth, .unknown)
            XCTAssertNotNil(try? MontageContextSnapshot(state: restored))
            XCTAssertNil(storage.load(workspaceRoot: root.appendingPathComponent("other").path))
        }
    }

    func testAppRelaunchRestoresChangesButNotRunHealthOrSelectedJob() throws {
        let (defaults, storage, root) = try fixture()
        var model: AppModel? = AppModel(defaults: defaults, draftStore: storage)
        let store = try XCTUnwrap(model?.orchestrationStore)
        store.updateMaterialSource(.inventory(path: root.appendingPathComponent("inventory.json").path))
        store.updateTargetDuration(21)
        store.updateIdea("慢慢从海岸进入城市")
        store.projectRun(runID: "run-old", nextAction: "await_approval:intake", approvalGate: "intake")
        store.updateEngineHealth(.ready)
        let expected = MontageProductionDraft(state: store.state)
        model = nil
        let restored = AppModel(defaults: defaults, draftStore: storage)
        XCTAssertEqual(MontageProductionDraft(state: restored.orchestrationStore.state), expected)
        XCTAssertNil(restored.orchestrationStore.state.runProjection)
        XCTAssertEqual(restored.orchestrationStore.state.engineHealth, .unknown)
        XCTAssertNil(restored.selectedRunID)
        XCTAssertNil(restored.referenceReviewReadback)
        XCTAssertTrue(restored.openMontageJobs.isEmpty)
        XCTAssertFalse(restored.isBusy)
    }

    func testWorkspaceSwitchStartsBlankAndReturningRestoresItsOwnDraft() throws {
        let (defaults, storage, root) = try fixture()
        let model = AppModel(defaults: defaults, draftStore: storage)
        model.orchestrationStore.restoreDraft(MontageProductionDraft(state: inputs(root: root)), workspaceRoot: root.path)
        let expected = MontageProductionDraft(state: model.orchestrationStore.state)
        let other = root.appendingPathComponent("workspace-b")
        model.updateConfiguration(workspaceRoot: other.path, pythonExecutable: "/usr/bin/python3", runRoot: other.appendingPathComponent("runs").path)
        XCTAssertNil(model.orchestrationStore.state.materialSource)
        XCTAssertEqual(model.orchestrationStore.state.idea, "")
        XCTAssertEqual(model.orchestrationStore.state.referenceVideoPath, "")
        model.orchestrationStore.updateIdea("第二个工作区的方向")
        model.updateConfiguration(workspaceRoot: root.path, pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("runs").path)
        XCTAssertEqual(MontageProductionDraft(state: model.orchestrationStore.state), expected)
        XCTAssertEqual(storage.load(workspaceRoot: other.path)?.idea, "第二个工作区的方向")
        XCTAssertEqual(defaults.string(forKey: "montage.workspaceRoot"), root.path)
    }

    func testCorruptOrCrossWorkspacePreferencesDoNotSupplyInputs() throws {
        let (defaults, storage, root) = try fixture()
        let key = MontageProductionDraftStore.key(workspaceRoot: root.path)
        defaults.set(Data("not JSON".utf8), forKey: key)
        XCTAssertNil(storage.load(workspaceRoot: root.path))
        let other = MontageProductionDraft(state: inputs(root: root.appendingPathComponent("other")))
        defaults.set(try JSONEncoder().encode(other), forKey: key)
        XCTAssertNil(storage.load(workspaceRoot: root.path))
        let model = AppModel(defaults: defaults, draftStore: storage)
        XCTAssertEqual(model.orchestrationStore.state.workspaceRoot, root.path)
        XCTAssertNil(model.orchestrationStore.state.materialSource)
        XCTAssertEqual(model.orchestrationStore.state.engineHealth, .unknown)
    }

    func testReferenceRecoveryKeepsNewerIdeaAndDurationWithoutResumingWorker() throws {
        let (defaults, storage, root) = try fixture()
        var old = inputs(root: root, mode: .hybrid)
        old.setTargetDuration(30)
        old.setIdea("旧方向")
        try saveReferenceRecovery(defaults: defaults, state: old)
        let latest = inputs(root: root, mode: .hybrid)
        storage.save(MontageProductionDraft(state: latest))
        let model = AppModel(defaults: defaults, draftStore: storage)
        XCTAssertEqual(MontageProductionDraft(state: model.orchestrationStore.state), MontageProductionDraft(state: latest))
        XCTAssertNotNil(model.referenceAnalysis)
        XCTAssertEqual(model.referenceVisionJob.phase, .failed)
        XCTAssertFalse(model.referenceVisionJob.isRunning)
        XCTAssertNil(model.referenceReviewReadback)
        XCTAssertNil(model.orchestrationStore.state.runProjection)
    }

    func testReferenceRecoveryCannotReplaceDifferentNewSelection() throws {
        let (defaults, storage, root) = try fixture()
        try saveReferenceRecovery(defaults: defaults, state: inputs(root: root, mode: .hybrid))
        let recovery = ReferenceVisionRecoveryStore.fileURL(runRoot: try XCTUnwrap(defaults.string(forKey: "montage.runRoot")))
        let before = try Data(contentsOf: recovery)
        for change in ["mode", "reference", "material", "profile"] {
            var latest = inputs(root: root, mode: .hybrid)
            switch change {
            case "mode": latest.setMode(.create)
            case "reference": latest.setReferenceVideo(root.appendingPathComponent("other.mp4").path)
            case "material": latest.setMaterialSource(.inventory(path: root.appendingPathComponent("other.json").path))
            default: latest.setProfile(.clipFactory)
            }
            storage.save(MontageProductionDraft(state: latest))
            let model = AppModel(defaults: defaults, draftStore: storage)
            XCTAssertEqual(MontageProductionDraft(state: model.orchestrationStore.state), MontageProductionDraft(state: latest))
            XCTAssertNil(model.referenceAnalysis)
            XCTAssertEqual(model.referenceVisionJob.phase, .idle)
            XCTAssertEqual(try Data(contentsOf: recovery), before)
        }
    }

    func testLegacyReferenceRecoveryWithoutDraftRemainsAvailable() throws {
        let (defaults, _, root) = try fixture()
        let old = inputs(root: root, mode: .hybrid)
        try saveReferenceRecovery(defaults: defaults, state: old)
        let model = AppModel(defaults: defaults)
        XCTAssertEqual(MontageProductionDraft(state: model.orchestrationStore.state), MontageProductionDraft(state: old))
        XCTAssertNotNil(model.referenceAnalysis)
        XCTAssertEqual(model.referenceVisionJob.phase, .failed)
        XCTAssertNil(model.referenceReviewReadback)
    }
}
