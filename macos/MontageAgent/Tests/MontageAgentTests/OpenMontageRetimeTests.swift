import XCTest
@testable import MontageAgent

final class OpenMontageRetimeTests: XCTestCase {
    private func row() -> [String: Any] {
        let normal: [[String: Any]] = [124, 136, 147].map {
            ["path": "/normal-\($0).png", "cut_index": 2, "record_frame": $0]
        }
        let speed: [[String: Any]] = [100, 106, 111, 112, 113, 118, 123].map { frame in
            var row: [String: Any] = ["path": "/speed-\(frame).png", "cut_index": 1,
                "record_frame": frame, "retime_sample": true]
            if ![100, 112, 123].contains(frame) { row["frame_kind"] = "native_retime" }
            return row
        }
        return ["job_id": "speed-job", "plan_path": "/speed-plan.json", "plan_sha256": "plan",
            "status": "assembled_pending_audio_render", "shot_count": 2, "duration_seconds": 2,
            "deferred_components": [], "semantic_confirmation_required": false,
            "working_timeline_id": "speed-timeline", "timeline_name": "Speed",
            "is_retime_variant": true, "retime_count": 1, "retime_frame_count": 7,
            "frame_capture_receipt": "/new-speed-capture.json", "picture_frames": speed + normal]
    }
    private func decode(_ row: [String: Any]) throws -> OpenMontageJob {
        try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
    }
    func testExtraBoundarySamplesDoNotReplaceTheThreeBaseFramesOrConfirmThemselves() throws {
        let job = try decode(row())
        XCTAssertTrue(job.canConfirmPictureReview)
        XCTAssertFalse(job.canRenderFinal)
        XCTAssertFalse(job.canRenderPreview)
        var draft = OpenMontagePictureReviewDraft()
        let frames = try XCTUnwrap(job.pictureFrames)
        for frame in frames where !frame.isRetimeExtra {
            draft.observations[frame.path] = "synthetic current-frame observation"
            draft.confirmedPaths.insert(frame.path)
        }
        XCTAssertEqual(draft.completedShotCount(for: job), 1)
        XCTAssertNil(draft.payload(for: job))
        for frame in frames where frame.isRetimeExtra {
            draft.observations[frame.path] = "synthetic speed-boundary observation"
            draft.confirmedPaths.insert(frame.path)
        }
        XCTAssertEqual(draft.payload(for: job)?.count, 10)
        XCTAssertEqual(draft.completedShotCount(for: job), 2)
        let groups = OpenMontagePictureReviewNavigation.groups(in: frames)
        XCTAssertEqual(groups.map { $0.frames.count }, [7, 3])
        XCTAssertTrue(groups[0].title.contains("变速"))
    }
    func testShotProgressRequiresEverySpeedBoundaryNoteAndCheck() throws {
        let job = try decode(row())
        let frames = try XCTUnwrap(job.pictureFrames)
        var draft = OpenMontagePictureReviewDraft()
        for frame in frames {
            draft.observations[frame.path] = "synthetic current-frame observation"
            draft.confirmedPaths.insert(frame.path)
        }
        let extra = try XCTUnwrap(frames.first(where: \.isRetimeExtra))
        draft.confirmedPaths.remove(extra.path)
        XCTAssertEqual(draft.completedShotCount(for: job), 1)
        XCTAssertNil(draft.payload(for: job))
        draft.confirmedPaths.insert(extra.path)
        draft.observations[extra.path] = " \n "
        XCTAssertEqual(draft.completedShotCount(for: job), 1)
        XCTAssertNil(draft.payload(for: job))
        draft.observations[extra.path] = "synthetic boundary observation"
        XCTAssertEqual(draft.completedShotCount(for: job), 2)
        XCTAssertEqual(draft.payload(for: job)?.count, frames.count)
    }
    func testMissingDuplicatedOrUnlabelledSpeedSamplesCannotBeConfirmed() throws {
        let original = row()
        var cases: [[String: Any]] = []
        var changed = original
        changed["retime_frame_count"] = 6
        cases.append(changed)
        changed = original
        changed["retime_count"] = 2
        cases.append(changed)
        changed = original
        var frames = try XCTUnwrap(original["picture_frames"] as? [[String: Any]])
        frames[1]["record_frame"] = 100
        changed["picture_frames"] = frames
        cases.append(changed)
        changed = original
        frames = try XCTUnwrap(original["picture_frames"] as? [[String: Any]])
        frames[1]["retime_sample"] = false
        changed["picture_frames"] = frames
        cases.append(changed)
        changed = original
        changed["is_retime_variant"] = false
        cases.append(changed)
        for candidate in cases { XCTAssertFalse(try decode(candidate).canConfirmPictureReview) }
    }
    func testStyledSpeedChildDoesNotReuseOldNormalSpeedComparisonFrames() throws {
        var row = row()
        row["is_style_variant"] = true
        row["style_comparison_frames"] = []
        XCTAssertTrue(try decode(row).canConfirmPictureReview)
    }
    func testSpeedChildCannotEnterUnimplementedNormalSpeedMutationPaths() throws {
        var row = row()
        row["picture_check_status"] = "verified_existing"
        row["final_status"] = "rendered_pending_review"
        row["final_audio_mode"] = "picture_only"
        row["reference_style_available"] = true
        let job = try decode(row)
        XCTAssertTrue(job.canRenderFinal)
        XCTAssertTrue(job.canPrepareEffects)
        XCTAssertFalse(job.canPrepareRetimes)
        XCTAssertTrue(job.canCreateMusicVersion)
        XCTAssertTrue(job.canPrepareStyle)
    }
    func testSpeedEffectsPreparationStillRequiresCurrentReviewNoInsetAndNoActiveAttempt() throws {
        var value = row()
        value["picture_check_status"] = "verified_existing"
        XCTAssertTrue(try decode(value).canPrepareEffects)
        for invalid: [String: Any] in [["picture_check_status": "pending"],
            ["is_effects_variant": true], ["effects_preparation_status": "preparing"],
            ["effects_execution_status": "started"],
            ["style_framing_policy": "follow_reference", "style_layout_count": 1]] {
            XCTAssertFalse(try decode(value.merging(invalid) { _, new in new }).canPrepareEffects)
        }
        value["effects_preparation_status"] = "effects_prepared_pending_native_import"
        value["effects_receipt_path"] = "/new/operation.json"
        value["effects_prepared_count"] = 1
        XCTAssertTrue(try decode(value).canExecuteEffects)
        value["effects_execution_status"] = "failed_requires_inspection"
        XCTAssertFalse(try decode(value).canExecuteEffects)
        XCTAssertTrue(try decode(value).canPrepareEffects)
    }
    func testJointReviewIncludesAdditionalBlendCurveBoundariesWithoutCountingThemAsSingleSource() throws {
        var value = row()
        let composites: [[String: Any]] = [117, 118, 123, 124, 129, 130].map {
            ["path": "/composite-\($0).png", "cut_index": 1, "record_frame": $0, "frame_kind": "native_effect"]
        }
        let base = try XCTUnwrap(value["picture_frames"] as? [[String: Any]])
        value["picture_frames"] = base + composites
        value["is_effects_variant"] = true
        value["effects_count"] = 1
        value["effects_frame_count"] = 6
        let job = try decode(value)
        XCTAssertTrue(job.canConfirmPictureReview)
        XCTAssertTrue(job.musicVersionSummary.contains("转场"))
        var draft = OpenMontagePictureReviewDraft()
        for frame in try XCTUnwrap(job.pictureFrames) where !frame.isEffectComposite {
            draft.observations[frame.path] = "synthetic current speed or clip observation"
            draft.confirmedPaths.insert(frame.path)
        }
        XCTAssertNil(draft.payload(for: job))
        for frame in try XCTUnwrap(job.pictureFrames) where frame.isEffectComposite {
            draft.observations[frame.path] = "synthetic composite observation"
            draft.confirmedPaths.insert(frame.path)
        }
        XCTAssertEqual(draft.payload(for: job)?.count, 16)
        value["effects_frame_count"] = 5
        XCTAssertFalse(try decode(value).canConfirmPictureReview)
        value["effects_frame_count"] = 6
        var repeated = composites
        repeated[2]["record_frame"] = 118
        value["picture_frames"] = base + repeated
        XCTAssertFalse(try decode(value).canConfirmPictureReview)
        value["picture_frames"] = base + composites
        value["retime_frame_count"] = 6
        XCTAssertFalse(try decode(value).canConfirmPictureReview)
    }
    func testSpeedReferenceStyleNeedsUniformPreparationAndNoInheritedStyleOrAppliedMusic() throws {
        var value = row()
        value["picture_check_status"] = "verified_existing"
        value["reference_style_available"] = true
        value["style_status"] = "style_prepared_pending_execution"
        value["style_receipt_path"] = "/speed-style/operation.json"
        value["style_ready_count"] = 2
        value["style_layout_count"] = 0
        value["style_layout_status"] = "not_requested"
        value["style_framing_policy"] = "uniform_16_9"
        value["style_matching_policy"] = "scene_palette_v2_no_rgb_skin_gate"
        XCTAssertTrue(try decode(value).canExecuteStyle)
        for invalid: [String: Any] in [["style_framing_policy": "follow_reference"],
            ["style_layout_count": 1], ["is_style_variant": true],
            ["music_apply_status": "soundtrack_applied_pending_listening_render"],
            ["picture_check_status": "pending"], ["style_matching_policy": "old-policy"]] {
            XCTAssertFalse(try decode(value.merging(invalid) { _, new in new }).canExecuteStyle)
        }
    }
    func testFreshSpeedStyleRequiresEveryComparisonIncludingExtraBoundaryFrames() throws {
        var value = row()
        value["is_style_variant"] = true
        value["retime_style_applied"] = true
        XCTAssertFalse(try decode(value).canConfirmPictureReview)
        let frames = try XCTUnwrap(value["picture_frames"] as? [[String: Any]])
        let pairs: [[String: Any]] = frames.map {
            $0.merging(["before_path": "/old-\($0["record_frame"]!).png", "reference_path": "/reference.png",
                "applied": true, "layout_applied": false]) { _, new in new }
        }
        value["style_comparison_frames"] = pairs
        let child = try decode(value)
        XCTAssertTrue(child.canConfirmPictureReview)
        XCTAssertTrue(child.canRejectStyle)
        XCTAssertTrue(child.styleVariantSummary.contains("参考调色"))
        value["style_comparison_frames"] = pairs.filter { $0["frame_kind"] == nil }
        XCTAssertFalse(try decode(value).canConfirmPictureReview)
    }
    func testSpeedMusicRevisionRequiresCurrentExportAndOwnedAudioAndFreshChildReview() throws {
        for mode in ["picture_only", "prepared_music"] {
            var value = row()
            value["picture_check_status"] = "verified_existing"
            value["final_status"] = "rendered_pending_review"
            value["final_audio_mode"] = mode
            if mode == "prepared_music" { value["music_apply_status"] = "soundtrack_applied_pending_listening_render" }
            let parent = try decode(value)
            XCTAssertTrue(parent.canCreateMusicVersion)
            XCTAssertTrue(parent.musicVersionConfirmation.contains("保留原变速曲线"))
            for invalid: [String: Any] in [["picture_check_status": "pending"], ["final_status": "started"],
                ["music_apply_status": "failed_requires_inspection"], ["final_audio_mode": "unknown"]] {
                XCTAssertFalse(try decode(value.merging(invalid) { _, new in new }).canCreateMusicVersion)
            }
            value["revision_parent_job_id"] = parent.id
            value["picture_check_status"] = "pending"
            value.removeValue(forKey: "final_status")
            value.removeValue(forKey: "final_audio_mode")
            value.removeValue(forKey: "music_apply_status")
            let child = try decode(value)
            XCTAssertFalse(child.canCreateMusicVersion)
            XCTAssertFalse(child.canRenderFinal)
            XCTAssertTrue(child.styleVariantSummary.contains("画面与变速曲线"))
            XCTAssertFalse(child.styleVariantSummary.contains("已接入配乐"))
        }
    }
    func testIndependentPreparationRequiresSeparateExecutionReadback() throws {
        var row = row()
        row["is_retime_variant"] = false
        row["picture_check_status"] = "verified_existing"
        row["retime_preparation_status"] = "retime_prepared_pending_native_import"
        row["retime_receipt_path"] = "/parent/retime-one/operation.json"
        row["retime_prepared_count"] = 1
        XCTAssertTrue(try decode(row).canExecuteRetimes)
        for status in ["started", "failed_requires_inspection", "retime_variant_pending_review"] {
            row["retime_execution_status"] = status
            XCTAssertFalse(try decode(row).canExecuteRetimes)
        }
    }
    func testChoicesBindCurrentTimelineAndSelectionProducesOnlyExplicitRequestedCuts() throws {
        let job = try decode(row())
        let request = OpenMontageRetimeChoices.Request(cut: 1, speed: 0.5, points: nil)
        let option = OpenMontageRetimeChoices.Option(id: "half", label: "0.5x", request: request,
            segmentSpeeds: [0.5], sampleCount: 3)
        let choices = OpenMontageRetimeChoices(jobID: job.id, planSHA256: job.planSHA256,
            workingTimeline: .init(id: "speed-timeline", name: "Speed"), cuts: [
                .init(cut: 1, sourcePath: "/synthetic/a.mov", recordDurationFrames: 24, options: [option]),
                .init(cut: 2, sourcePath: "/synthetic/b.mov", recordDurationFrames: 24, options: [])])
        XCTAssertTrue(choices.matches(job))
        XCTAssertEqual(choices.requests(selected: [1: "half"]), [request.payload!])
        XCTAssertNil(choices.requests(selected: [:]))
        XCTAssertNil(choices.requests(selected: [2: "half"]))
        XCTAssertNil(choices.requests(selected: [1: "missing"]))
        let other = OpenMontageRetimeChoices(jobID: "other", planSHA256: job.planSHA256,
            workingTimeline: choices.workingTimeline, cuts: choices.cuts)
        XCTAssertFalse(other.matches(job))
    }
    func testReverseFreezeNoopAndCombinedRequestCannotReachBridge() {
        for speed in [0.0, -1, 1, .infinity, .nan] {
            XCTAssertNil(OpenMontageRetimeChoices.Request(cut: 1, speed: speed, points: nil).payload)
        }
        let points = [OpenMontageRetimeChoices.Point(recordFrame: 0, sourceOffsetFrame: 0),
                      .init(recordFrame: 12, sourceOffsetFrame: 0), .init(recordFrame: 24, sourceOffsetFrame: 12)]
        XCTAssertNil(OpenMontageRetimeChoices.Request(cut: 1, speed: nil, points: points).payload)
        XCTAssertNil(OpenMontageRetimeChoices.Request(cut: 1, speed: 0.5, points: points).payload)
    }
}
