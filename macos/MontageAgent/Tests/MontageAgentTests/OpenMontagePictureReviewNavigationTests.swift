import XCTest
import SwiftUI
import AppKit
@testable import MontageAgent

@MainActor
final class OpenMontagePictureReviewNavigationTests: XCTestCase {
    private func job(capture: String? = "/capture.json", id: String = "review", style: Bool = false,
                     sourceColor: Bool = false,
                     frames: [OpenMontageReviewFrame]? = nil) throws -> OpenMontageJob {
        let frames = frames ?? (0..<6).map {
            OpenMontageReviewFrame(path: "/frame-\($0).png", cutIndex: $0 / 3 + 1, recordFrame: 100 + $0 * 10)
        }
        var row: [String: Any] = ["job_id": id, "plan_path": "/plan.json", "plan_sha256": "sha",
            "status": "assembled_pending_audio_render", "shot_count": 2, "duration_seconds": 2,
            "deferred_components": [], "semantic_confirmation_required": false,
            "picture_frames": frames.map { ["path": $0.path, "cut_index": $0.cutIndex, "record_frame": $0.recordFrame] }]
        if let capture { row["frame_capture_receipt"] = capture }
        row["is_source_color_variant"] = sourceColor
        if style {
            row["is_style_variant"] = true
            row["style_comparison_frames"] = frames.map {
                ["path": $0.path, "before_path": "/before\($0.path)", "reference_path": "/reference.png", "applied": true] as [String: Any]
            }
        }
        return try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
    }

    private func complete(_ frame: OpenMontageReviewFrame, in draft: inout OpenMontagePictureReviewDraft) {
        draft.observations[frame.path] = "test-only observation \(frame.recordFrame)"
        draft.confirmedPaths.insert(frame.path)
    }

    func testNavigationKeepsSuppliedOrderAndNeverWritesProgress() throws {
        let original = try XCTUnwrap(job().pictureFrames)
        let frames = Array(original.reversed())
        let draft = OpenMontagePictureReviewDraft()
        var navigation = OpenMontagePictureReviewNavigation()
        for index in frames.indices {
            XCTAssertTrue(navigation.select(index, in: frames))
            XCTAssertEqual(navigation.selectedFrame(in: frames), frames[index])
        }
        XCTAssertTrue(navigation.selectCut(2, in: frames))
        XCTAssertEqual(navigation.selectedIndex, 0)
        XCTAssertTrue(navigation.selectCut(1, in: frames))
        XCTAssertEqual(navigation.selectedIndex, 3)
        XCTAssertTrue(draft.observations.isEmpty)
        XCTAssertTrue(draft.confirmedPaths.isEmpty)
        XCTAssertEqual(draft.completedFrameCount(for: try job()), 0)
        XCTAssertNil(draft.payload(for: try job()))
    }

    func testEmptyAndOutOfBoundsSelectionDoesNotMove() throws {
        let frames = try XCTUnwrap(job().pictureFrames)
        var navigation = OpenMontagePictureReviewNavigation()
        navigation.select(4, in: frames)
        for index in [-1, frames.count, Int.max] {
            XCTAssertFalse(navigation.select(index, in: frames))
            XCTAssertEqual(navigation.selectedIndex, 4)
        }
        XCTAssertFalse(navigation.selectCut(99, in: frames))
        XCTAssertNil(navigation.selectedFrame(in: []))
        navigation.nextUnfinished(in: [], draft: OpenMontagePictureReviewDraft())
        XCTAssertEqual(navigation.selectedIndex, 4)
        navigation.reset()
        XCTAssertEqual(navigation.selectedIndex, 0)
    }

    func testNextUnfinishedSkipsCompleteFramesWrapsAndPreservesDraft() throws {
        let frames = try XCTUnwrap(job().pictureFrames)
        var navigation = OpenMontagePictureReviewNavigation()
        var draft = OpenMontagePictureReviewDraft()
        for frame in frames { complete(frame, in: &draft) }
        draft.confirmedPaths.remove(frames[1].path)
        draft.observations[frames[4].path] = "   "
        let notes = draft.observations
        let checks = draft.confirmedPaths
        navigation.nextUnfinished(in: frames, draft: draft)
        XCTAssertEqual(navigation.selectedIndex, 1)
        navigation.nextUnfinished(in: frames, draft: draft)
        XCTAssertEqual(navigation.selectedIndex, 4)
        navigation.nextUnfinished(in: frames, draft: draft)
        XCTAssertEqual(navigation.selectedIndex, 1)
        XCTAssertEqual(draft.observations, notes)
        XCTAssertEqual(draft.confirmedPaths, checks)
        for frame in frames { complete(frame, in: &draft) }
        navigation.nextUnfinished(in: frames, draft: draft)
        XCTAssertEqual(navigation.selectedIndex, 1)
    }

    func testProgressRequiresBothCurrentPathNoteAndExplicitCheck() throws {
        let job = try job()
        let frames = try XCTUnwrap(job.pictureFrames)
        var draft = OpenMontagePictureReviewDraft()
        draft.confirmedPaths.insert(frames[0].path)
        draft.observations[frames[1].path] = "note without check"
        complete(frames[2], in: &draft)
        draft.observations[frames[2].path] = " \n "
        complete(frames[3], in: &draft)
        draft.observations[frames[3].path] = String(repeating: "x", count: 2001)
        complete(frames[4], in: &draft)
        draft.observations[frames[4].path] = String(repeating: "x", count: 2000)
        draft.observations["/old-capture.png"] = "old checked observation"
        draft.confirmedPaths.insert("/old-capture.png")
        XCTAssertEqual(draft.completedFrameCount(for: job), 1)
        XCTAssertEqual(draft.completedShotCount(for: job), 0)
        XCTAssertNil(draft.payload(for: job))
        for frame in frames.prefix(3) { complete(frame, in: &draft) }
        XCTAssertEqual(draft.completedShotCount(for: job), 1)
        XCTAssertNil(draft.payload(for: job))
    }

    func testCompletedShotsRequireExactlyThreeFramesAndValidCut() throws {
        let frames = [1, 1, 2, 2, 2, 3, 3, 3].enumerated().map {
            OpenMontageReviewFrame(path: "/\($0.offset).png", cutIndex: $0.element, recordFrame: $0.offset)
        }
        let job = try job(frames: frames)
        var draft = OpenMontagePictureReviewDraft()
        for frame in frames { complete(frame, in: &draft) }
        XCTAssertEqual(draft.completedShotCount(for: job), 1)
        XCTAssertNil(draft.payload(for: job))
    }

    func testFullPayloadRetainsEveryFrameAndExistingCaptureComparisonGates() throws {
        let job = try job(style: true)
        let frames = try XCTUnwrap(job.pictureFrames)
        var draft = OpenMontagePictureReviewDraft()
        for frame in frames { complete(frame, in: &draft) }
        let payload = try XCTUnwrap(draft.payload(for: job))
        XCTAssertEqual(payload.count, 6)
        for (frame, value) in zip(frames, payload) {
            guard case .object(let row) = value else { return XCTFail("missing frame row") }
            XCTAssertEqual(row["path"], .string(frame.path))
            for key in ["orientation_correct", "mirror_checked", "framing_acceptable", "color_acceptable"] {
                XCTAssertEqual(row[key], .bool(true))
            }
        }
        XCTAssertNil(draft.payload(for: try self.job(capture: nil, style: true)))
        var incomplete = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(job)) as? [String: Any])
        incomplete["style_comparison_frames"] = Array((incomplete["style_comparison_frames"] as? [[String: Any]] ?? []).dropLast())
        let missingComparison = try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: incomplete))
        XCTAssertNil(draft.payload(for: missingComparison))
        let newerFrames = frames.map { OpenMontageReviewFrame(path: "/new\($0.path)", cutIndex: $0.cutIndex, recordFrame: $0.recordFrame) }
        let newJob = try self.job(capture: "/new-capture.json", frames: newerFrames)
        XCTAssertEqual(draft.completedFrameCount(for: newJob), 0)
        XCTAssertNil(draft.payload(for: newJob))
    }

    func testSourceColorReviewRequiresEveryObservationAndExplicitConfirmationBeforeColorPayload() throws {
        let current = try job(sourceColor: true)
        XCTAssertEqual(current.isSourceColorVariant, true)
        XCTAssertTrue(current.requiresColorReview)
        XCTAssertTrue(current.canConfirmPictureReview)
        let frames = try XCTUnwrap(current.pictureFrames)
        XCTAssertTrue(current.pictureObservationPrompt(for: frames[0]).contains("颜色"))
        XCTAssertTrue(current.pictureConfirmationLabel.contains("颜色可接受"))
        XCTAssertFalse(current.pictureConfirmationLabel.contains("参考"))
        var draft = OpenMontagePictureReviewDraft()
        XCTAssertNil(draft.payload(for: current))
        for frame in frames { complete(frame, in: &draft) }
        for frame in frames {
            var missingObservation = draft
            missingObservation.observations.removeValue(forKey: frame.path)
            XCTAssertNil(missingObservation.payload(for: current))
            var unchecked = draft
            unchecked.confirmedPaths.remove(frame.path)
            XCTAssertNil(unchecked.payload(for: current))
        }
        let payload = try XCTUnwrap(draft.payload(for: current))
        XCTAssertEqual(payload.count, frames.count)
        for value in payload {
            guard case .object(let row) = value else { return XCTFail("missing frame row") }
            XCTAssertEqual(row["color_acceptable"], .bool(true))
        }
        XCTAssertNil(draft.payload(for: try job(capture: nil, sourceColor: true)))
    }

    func testOrdinaryPictureReviewDoesNotEmitColorApproval() throws {
        let current = try job()
        XCTAssertFalse(current.requiresColorReview)
        var draft = OpenMontagePictureReviewDraft()
        for frame in try XCTUnwrap(current.pictureFrames) { complete(frame, in: &draft) }
        for value in try XCTUnwrap(draft.payload(for: current)) {
            guard case .object(let row) = value else { return XCTFail("missing frame row") }
            XCTAssertNil(row["color_acceptable"])
        }
    }

    func testTemporalLabels() {
        XCTAssertEqual((0..<3).map(OpenMontagePictureReviewNavigation.temporalLabel), ["首帧", "中帧", "末帧"])
        XCTAssertEqual(OpenMontagePictureReviewNavigation.temporalLabel(at: 3), "帧 4")
    }

    func testGroupsSortByCutAndTimeWithoutChangingCanonicalPayloadOrder() throws {
        let original = try XCTUnwrap(job().pictureFrames)
        let shuffled = [original[5], original[1], original[3], original[0], original[4], original[2]]
        let current = try job(frames: shuffled)
        let groups = OpenMontagePictureReviewNavigation.groups(in: shuffled)
        XCTAssertEqual(groups.map(\.title), ["镜头 1", "镜头 2"])
        XCTAssertEqual(groups[0].frames, Array(original.prefix(3)))
        XCTAssertEqual(groups[1].frameIndices, [2, 4, 0])
        var draft = OpenMontagePictureReviewDraft()
        for frame in shuffled { complete(frame, in: &draft) }
        let payload = try XCTUnwrap(draft.payload(for: current))
        XCTAssertEqual(payload.compactMap { value -> String? in
            if case .object(let row) = value, case .string(let path) = row["path"] { return path }
            return nil
        }, shuffled.map(\.path))
        XCTAssertTrue(OpenMontagePictureReviewNavigation.groups(in: []).isEmpty)
    }

    func testGroupConfirmationNeedsEveryNoteAndReadableImageAndOnlyConfirmsThisGroup() throws {
        let current = try job()
        let frames = try XCTUnwrap(current.pictureFrames)
        let group = OpenMontagePictureReviewNavigation.groups(in: frames)[0]
        var draft = OpenMontagePictureReviewDraft()
        let paths = Set(frames.map(\.path))
        XCTAssertFalse(draft.confirmGroup(group, for: current, readablePaths: paths))
        XCTAssertTrue(draft.confirmedPaths.isEmpty)
        for frame in group.frames { draft.observations[frame.path] = "test-only frame \(frame.recordFrame)" }
        let notes = draft.observations
        XCTAssertFalse(draft.confirmGroup(group, for: current, readablePaths: paths.subtracting([group.frames[1].path])))
        XCTAssertTrue(draft.confirmedPaths.isEmpty)
        for invalid in [" \n ", String(repeating: "x", count: 2001)] {
            draft.observations[group.frames[1].path] = invalid
            XCTAssertFalse(draft.confirmGroup(group, for: current, readablePaths: paths))
        }
        draft.observations = notes
        XCTAssertTrue(draft.confirmGroup(group, for: current, readablePaths: paths))
        XCTAssertEqual(draft.confirmedPaths, Set(group.frames.map(\.path)))
        XCTAssertEqual(draft.observations, notes)
        XCTAssertEqual(draft.completedShotCount(for: current), 1)
        XCTAssertNil(draft.payload(for: current))
        draft.confirmedPaths.remove(group.frames[1].path)
        XCTAssertFalse(group.isComplete(in: draft))
        XCTAssertNil(draft.payload(for: current))
    }

    func testGroupStyleConfirmationRequiresReferenceAndBeforeImagesAndCurrentCapture() throws {
        let current = try job(style: true)
        let group = OpenMontagePictureReviewNavigation.groups(in: try XCTUnwrap(current.pictureFrames))[0]
        var draft = OpenMontagePictureReviewDraft()
        for frame in group.frames { draft.observations[frame.path] = "test-only style \(frame.recordFrame)" }
        let paths = group.requiredImagePaths(for: current)
        XCTAssertEqual(paths.count, 7)
        for path in paths {
            XCTAssertFalse(draft.confirmGroup(group, for: current, readablePaths: paths.subtracting([path])))
            XCTAssertTrue(draft.confirmedPaths.isEmpty)
        }
        XCTAssertFalse(draft.confirmGroup(group, for: try job(capture: nil, style: true), readablePaths: paths))
        XCTAssertTrue(draft.confirmGroup(group, for: current, readablePaths: paths))
        XCTAssertNil(draft.payload(for: current))
    }

    func testGroupNavigationWrapsAndPreservesSingleFrameSelectionAndDraft() throws {
        let frames = try XCTUnwrap(job().pictureFrames)
        let groups = OpenMontagePictureReviewNavigation.groups(in: frames)
        var navigation = OpenMontagePictureReviewNavigation()
        var draft = OpenMontagePictureReviewDraft()
        for frame in groups[0].frames { complete(frame, in: &draft) }
        navigation.select(1, in: frames)
        XCTAssertEqual(navigation.selectedGroupIndex(in: groups), 0)
        let notes = draft.observations, checks = draft.confirmedPaths
        navigation.nextUnfinishedGroup(in: groups, frames: frames, draft: draft)
        XCTAssertEqual(navigation.selectedIndex, 3)
        navigation.selectGroup(-1, groups: groups, frames: frames)
        navigation.selectGroup(groups.count, groups: groups, frames: frames)
        XCTAssertEqual(navigation.selectedIndex, 3)
        draft.confirmedPaths.remove(frames[0].path)
        navigation.nextUnfinishedGroup(in: groups, frames: frames, draft: draft)
        XCTAssertEqual(navigation.selectedIndex, 0)
        XCTAssertEqual(draft.observations, notes)
        XCTAssertEqual(draft.confirmedPaths, checks.subtracting([frames[0].path]))
        navigation.nextUnfinishedGroup(in: [], frames: [], draft: draft)
        XCTAssertEqual(navigation.selectedIndex, 0)
    }

    func testClipAndCompositeGroupsStaySeparateAndSharedPathsCannotBeApproved() throws {
        let current = try job()
        var row = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(current)) as? [String: Any])
        var frames = try XCTUnwrap(row["picture_frames"] as? [[String: Any]])
        let composites: [[String: Any]] = (0..<5).map {
            ["path": "/effect-\($0).png", "cut_index": 1, "record_frame": 125 + $0, "frame_kind": "native_effect"]
        }
        frames += composites
        row["picture_frames"] = frames; row["is_effects_variant"] = true
        row["effects_count"] = 1; row["effects_frame_count"] = 5
        let effects = try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
        let groups = OpenMontagePictureReviewNavigation.groups(in: try XCTUnwrap(effects.pictureFrames))
        XCTAssertEqual(groups.map(\.title), ["镜头 1", "转场 1 → 2", "镜头 2"])
        XCTAssertEqual(groups.map { $0.frames.count }, [3, 5, 3])
        var draft = OpenMontagePictureReviewDraft()
        for group in groups where !group.id.composite {
            for frame in group.frames { draft.observations[frame.path] = "test-only clip \(frame.recordFrame)" }
            XCTAssertTrue(draft.confirmGroup(group, for: effects, readablePaths: group.requiredImagePaths(for: effects)))
        }
        XCTAssertNil(draft.payload(for: effects))
        XCTAssertFalse(groups[1].isComplete(in: draft))
        frames[6]["path"] = frames[0]["path"]
        row["picture_frames"] = frames
        let duplicated = try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
        XCTAssertFalse(duplicated.canConfirmPictureReview)
        XCTAssertFalse(draft.confirmGroup(groups[0], for: duplicated, readablePaths: groups[0].requiredImagePaths(for: duplicated)))
    }

    func testMountedPanePreservesSameCaptureDraftAndResetsChangedCaptureOrJob() throws {
        var draft = OpenMontagePictureReviewDraft()
        let initial = try job()
        let binding = Binding(get: { draft }, set: { draft = $0 })
        let host = NSHostingView(rootView: OpenMontagePictureReviewPane(job: initial, draft: binding))
        host.frame = NSRect(x: 0, y: 0, width: 780, height: 500)
        let window = NSWindow(contentRect: host.frame, styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = host
        defer { window.orderOut(nil); window.contentView = nil }
        func render(_ job: OpenMontageJob) {
            host.rootView = OpenMontagePictureReviewPane(job: job, draft: binding)
            host.layoutSubtreeIfNeeded()
            host.displayIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(0.05))
        }
        render(initial)
        let frame = try XCTUnwrap(initial.pictureFrames?.first)
        complete(frame, in: &draft)
        render(initial)
        XCTAssertTrue(draft.isComplete(frame))
        render(try job(capture: "/new-capture.json", style: true))
        XCTAssertTrue(draft.observations.isEmpty)
        XCTAssertTrue(draft.confirmedPaths.isEmpty)
        complete(frame, in: &draft)
        render(try job(capture: "/new-capture.json", id: "other", style: true))
        XCTAssertTrue(draft.observations.isEmpty)
        XCTAssertTrue(draft.confirmedPaths.isEmpty)
        XCTAssertGreaterThan(host.bounds.height, 0)
    }
}
