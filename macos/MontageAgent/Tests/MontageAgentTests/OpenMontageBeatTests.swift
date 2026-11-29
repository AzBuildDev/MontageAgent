import XCTest
@testable import MontageAgent

final class OpenMontageBeatTests: XCTestCase {
    private func jobWithAlignment(_ value: [String: Any]?) throws -> OpenMontageJob {
        var row: [String: Any] = ["job_id": "beat", "plan_path": "/beat/assembly-plan.json",
            "plan_sha256": "sha", "status": "assembly_plan_ready", "shot_count": 3,
            "duration_seconds": 7.2, "deferred_components": [], "semantic_confirmation_required": false,
            "rhythm_method": "estimated_beat_events_on_nominal_frame_grid"]
        if let value { row["rhythm_alignment"] = value }
        return try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
    }

    func testVerifiedTimingShowsScopeAndDoesNotCreatePlaybackApproval() throws {
        let job = try jobWithAlignment(["status": "verified_sampled_timing",
            "native_cuts": ["boundary_count": 11, "maximum_error_frames": 0],
            "encoded_audio_windows": [["start_seconds": 0, "status": "matched", "lag_seconds": 0],
                ["start_seconds": 15, "status": "matched", "lag_seconds": 0],
                ["start_seconds": 30, "status": "matched", "lag_seconds": 0]]])
        let summary = try XCTUnwrap(job.rhythmAlignmentSummary)
        XCTAssertTrue(summary.contains("11 个"))
        XCTAssertTrue(summary.contains("3 段"))
        XCTAssertTrue(summary.contains("估计"))
        XCTAssertTrue(summary.contains("不代表逐帧"))
        XCTAssertFalse(job.canConfirmFinal)
        XCTAssertEqual(OpenMontageProductionFlow(job: job).action, .execute)
    }

    func testUnverifiedChangedSilentAndFailedResultsNeverShowPassedTiming() throws {
        for status in ["music_changed", "pending_music", "picture_only", "cut_mismatch",
                       "audio_mismatch", "audio_unverifiable", "pending_inspection", "unknown_future_state"] {
            let job = try jobWithAlignment(["status": status])
            XCTAssertFalse(try XCTUnwrap(job.rhythmAlignmentSummary).contains("核对通过"), status)
            XCTAssertFalse(job.canConfirmFinal)
        }
        XCTAssertTrue(try XCTUnwrap(jobWithAlignment(nil).rhythmAlignmentSummary).contains("尚未验证"))
    }

    func testVerifiedDissolveTimingNamesMidpointsNotHardCutsOrPlaybackApproval() throws {
        let job = try jobWithAlignment(["status": "verified_sampled_timing",
            "native_cuts": ["boundary_count": 11, "maximum_error_frames": 0, "transition_boundary_count": 2],
            "encoded_audio_windows": [["start_seconds": 0, "status": "matched", "lag_seconds": 0]]])
        XCTAssertEqual(job.rhythmAlignment?.nativeCuts?.transitionBoundaryCount, 2)
        let summary = try XCTUnwrap(job.rhythmAlignmentSummary)
        XCTAssertTrue(summary.contains("2 处为叠化中点，不是硬切"))
        XCTAssertTrue(summary.contains("估计"))
        XCTAssertFalse(job.canConfirmFinal)
        let legacy = try jobWithAlignment(["status": "verified_sampled_timing",
            "native_cuts": ["boundary_count": 11, "maximum_error_frames": 0]])
        XCTAssertNil(legacy.rhythmAlignment?.nativeCuts?.transitionBoundaryCount)
        XCTAssertFalse(try XCTUnwrap(legacy.rhythmAlignmentSummary).contains("叠化中点"))
    }

    func testMusicDraftWarningsTrackEveryBoundParameterAndDoNotTreatBestWindowAsExactOffset() {
        let request = OpenMontageRhythmMusic(sourcePath: "/music.wav", offsetSeconds: 0,
            fadeInSeconds: 0.5, fadeOutSeconds: 1, targetLUFS: -18)
        let original = request.draft
        XCTAssertTrue(request.matches(original))
        var beginning = original
        beginning.startMode = "from_start"
        beginning.offsetSeconds = 99 // Ignored by from_start, no false mismatch.
        XCTAssertTrue(request.matches(beginning))
        let edits: [(inout OpenMontageMusicDraft) -> Void] = [
            { $0.path = "/new.wav" }, { $0.offsetSeconds = 1 }, { $0.startMode = "best_window" },
            { $0.fadeInSeconds = 1 }, { $0.fadeOutSeconds = 2 }, { $0.targetLUFS = -20 },
            { $0.loop = true }, { $0.sourceChoice = .reference }]
        for edit in edits {
            var changed = original
            edit(&changed)
            XCTAssertFalse(request.matches(changed))
        }
        var recommended = original
        recommended.sourceChoice = .recommended
        XCTAssertTrue(request.matches(recommended)) // Same local file, not a new track.
    }

    func testBeatVariantDecodesWithoutPretendingItsOnsetStrengthIsLoudnessOrApproval() throws {
        let raw = """
        {"job_id":"beat","plan_path":"/beat/assembly-plan.json","plan_sha256":"newsha","status":"assembly_plan_ready","shot_count":3,"duration_seconds":7.2,"deferred_components":[],"semantic_confirmation_required":false,"rhythm_source_job_id":"parent","rhythm_method":"estimated_beat_events_on_nominal_frame_grid","rhythm_changes":[{"boundary_index":1,"old_seconds":2.4,"new_seconds":2.0,"beat_onset_strength":0.8}],"rhythm_music_request":{"source_path":"/music.wav","offset_seconds":1.25,"fade_in_seconds":0.1,"fade_out_seconds":0.2,"target_lufs":-18}}
        """
        let job = try JSONDecoder().decode(OpenMontageJob.self, from: Data(raw.utf8))
        XCTAssertEqual(job.rhythmChanges?.first?.beatOnsetStrength, 0.8)
        XCTAssertNil(job.rhythmChanges?.first?.energyStepLUFS)
        XCTAssertTrue(job.rhythmSummary.contains("节拍"))
        XCTAssertTrue(job.rhythmSummary.contains("播放检查"))
        XCTAssertEqual(OpenMontageProductionFlow(job: job).action, .execute)
        XCTAssertFalse(job.canApplyMusic)
        XCTAssertFalse(job.canConfirmFinal)
        XCTAssertFalse(job.canRenderFinal)
        XCTAssertEqual(job.rhythmMusicRequest?.draft.offsetSeconds, 1.25)
        XCTAssertEqual(job.rhythmMusicRequest?.draft.startMode, "manual")
    }

    func testLegacyEnergyVariantDoesNotAcquireBeatClaim() throws {
        let raw = """
        {"job_id":"energy","plan_path":"/energy/assembly-plan.json","plan_sha256":"sha","status":"assembly_plan_ready","shot_count":3,"duration_seconds":7.2,"deferred_components":[],"semantic_confirmation_required":false,"rhythm_source_job_id":"parent","rhythm_changes":[{"boundary_index":1,"old_seconds":2.4,"new_seconds":2,"energy_step_lufs":12}]}
        """
        let job = try JSONDecoder().decode(OpenMontageJob.self, from: Data(raw.utf8))
        XCTAssertNil(job.rhythmMethod)
        XCTAssertEqual(job.rhythmChanges?.first?.energyStepLUFS, 12)
        XCTAssertNil(job.rhythmChanges?.first?.beatOnsetStrength)
        XCTAssertTrue(job.rhythmSummary.contains("不是逐拍"))
    }

    func testModesUseSeparateFixedCommandsAndExplicitLimitedPreparationText() {
        XCTAssertEqual(OpenMontageRhythmMode.energy.command, "prepare_openmontage_energy_rhythm")
        XCTAssertEqual(OpenMontageRhythmMode.beat.command, "prepare_openmontage_beat_rhythm")
        XCTAssertNotEqual(OpenMontageRhythmMode.energy.title, OpenMontageRhythmMode.beat.title)
        XCTAssertTrue(OpenMontageRhythmMode.beat.explanation.contains("估计"))
        XCTAssertTrue(OpenMontageRhythmMode.beat.explanation.contains("原版"))
        XCTAssertTrue(OpenMontageRhythmMode.beat.explanation.contains("只准备"))
    }

    @MainActor
    func testAppDispatchBindsBeatRequestAndRejectsStaleCanonicalJob() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("beat-app-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let script = """
        import json,pathlib,sys
        root=pathlib.Path(__file__).resolve().parent.parent
        for line in sys.stdin:
            r=json.loads(line)
            with (root/'commands.log').open('a') as log: log.write(json.dumps(r)+'\\n')
            result={'jobs':json.loads((root/'jobs.json').read_text())} if r['command']=='list_openmontage_jobs' else {'status':'assembly_plan_ready'}
            print(json.dumps({'id':r.get('id'),'ok':True,'result':result}),flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        let row: [String: Any] = ["job_id": "current", "plan_path": root.appendingPathComponent("assembly-plan.json").path,
            "plan_sha256": "sha", "status": "assembled_pending_audio_render", "shot_count": 3,
            "duration_seconds": 15, "deferred_components": [], "semantic_confirmation_required": false,
            "picture_check_status": "verified_existing", "music_status": "soundtrack_ready_for_listening",
            "soundtrack_path": "/music.wav", "music_receipt_path": "/current/operation.json", "music_loop": false]
        try JSONSerialization.data(withJSONObject: [row]).write(to: root.appendingPathComponent("jobs.json"))
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "beat-app-\(UUID())"))
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        defaults.set(root.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        let model = AppModel(defaults: defaults)
        await model.refreshOpenMontageJobs()
        let job = try XCTUnwrap(model.currentOpenMontageJob)
        let prepared = await model.prepareOpenMontageRhythm(job, mode: .beat)
        XCTAssertTrue(prepared)
        let lines = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8).split(separator: "\n")
        let requests = try lines.map { try JSONDecoder().decode(JSONValue.self, from: Data($0.utf8)) }
        guard case .object(let request) = requests[1], case .object(let params) = request["params"] else { return XCTFail("missing beat request") }
        XCTAssertEqual(request["command"], .string("prepare_openmontage_beat_rhythm"))
        XCTAssertEqual(Set(params.keys), ["workspace_root", "plan_path", "plan_sha256", "music_receipt_path"])
        XCTAssertEqual(params["music_receipt_path"], .string("/current/operation.json"))
        XCTAssertEqual(requests.count, 3) // list, prepare, list; never execute.
        model.updateConfiguration(workspaceRoot: root.appendingPathComponent("another").path,
            pythonExecutable: "/usr/bin/python3", runRoot: root.appendingPathComponent("another/runs").path)
        let stale = await model.prepareOpenMontageRhythm(job, mode: .beat)
        XCTAssertFalse(stale)
        XCTAssertEqual(try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8).split(separator: "\n").count, 3)
    }
}
