import XCTest
@testable import MontageAgent

@MainActor
final class OpenMontageHistoryReadbackTests: XCTestCase {
    func testHistorySelectionRequiresCanonicalDetailsBeforeItCanContinue() async throws {
        let fileManager = FileManager.default
        let workspace = fileManager.temporaryDirectory.appendingPathComponent("history-readback-\(UUID())")
        let scripts = workspace.appendingPathComponent("scripts")
        try fileManager.createDirectory(at: scripts, withIntermediateDirectories: true)
        defer { try? fileManager.removeItem(at: workspace) }
        let bridge = #"""
        import json, pathlib, sys
        root = pathlib.Path(__file__).resolve().parents[1]
        for line in sys.stdin:
            request = json.loads(line)
            assert request['command'] == 'list_openmontage_jobs'
            selected = request['params']['selected_job_id']
            assert selected in ('latest', 'older')
            detailed = 'newest' if selected == 'latest' else selected
            jobs = [dict(job_id=job, plan_path=str(root / 'work' / job / 'assembly-plan.json'),
                         plan_sha256='0' * 64, shot_count=1, duration_seconds=1,
                         deferred_components=[], semantic_confirmation_required=False,
                         status='assembly_plan_ready' if job == detailed else 'history_metadata_only')
                    for job in ('older', 'newest')]
            print(json.dumps(dict(id=request.get('id'), ok=True,
                                  result=dict(jobs=jobs, native_write_pending=False))), flush=True)
        """#
        try bridge.write(to: scripts.appendingPathComponent("macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "history-readback-\(UUID())"))
        defaults.set(workspace.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        let model = AppModel(defaults: defaults)

        await model.refreshSelectedOpenMontageJob()
        XCTAssertEqual(model.currentOpenMontageJob?.id, "newest")
        XCTAssertEqual(model.openMontageJobs.map(\.id), ["older", "newest"])
        XCTAssertEqual(model.openMontageJobs.first?.isHistoryMetadataOnly, true)

        model.selectOpenMontageHistory("older")
        XCTAssertEqual(model.displayedOpenMontageJob?.id, "older")
        XCTAssertEqual(model.openMontageJobsReadback, .loading)
        XCTAssertNil(model.currentOpenMontageJob)
        XCTAssertNil(model.selectedOpenMontageContext)

        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .seconds(3))
        while model.openMontageJobsReadback == .loading && clock.now < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(model.openMontageJobsReadback, .ready)
        XCTAssertEqual(model.currentOpenMontageJob?.id, "older")
        XCTAssertEqual(model.currentOpenMontageJob?.canExecute, true)
        XCTAssertEqual(model.openMontageJobs.last?.isHistoryMetadataOnly, true)
    }
}
