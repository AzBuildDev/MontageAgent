import XCTest
import SwiftUI
import AppKit
@testable import MontageAgent

@MainActor
final class OpenMontageManualPictureTests: XCTestCase {
    private func row(id: String = "current", checked: Bool = false) -> [String: Any] {
        var value: [String: Any] = ["job_id": id, "plan_path": "/exact/assembly-plan.json", "plan_sha256": "sha",
            "status": "assembled_pending_audio_render", "shot_count": 1, "duration_seconds": 1,
            "deferred_components": [], "semantic_confirmation_required": false,
            "project_id": "project", "project_name": "Project", "working_timeline_id": "work", "timeline_name": "Duplicate",
            "frame_capture_receipt": "/capture/operation.json",
            "picture_frames": (1...3).map { ["path": "/capture/\($0).png", "cut_index": 1, "record_frame": $0] }]
        if checked { value["picture_check_status"] = "verified_existing"; value["picture_check_method"] = "explicit_frame_observations" }
        return value
    }

    private func withModel(_ work: (AppModel, URL) async throws -> Void) async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("manual-picture-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let script = """
        import json,pathlib,sys,time
        root=pathlib.Path(__file__).resolve().parent.parent
        for line in sys.stdin:
            r=json.loads(line)
            with (root/'commands.log').open('a') as f: f.write(json.dumps(r)+'\\n')
            if r['command']=='list_openmontage_jobs':
                if (root/'slow-readback').exists(): time.sleep(21)
                result={'jobs':json.loads((root/'jobs.json').read_text())}
            elif r['command']=='open_openmontage_working_copy':
                result={'job_id':'current','plan_sha256':'sha','status':'opened_existing_working_copy',
                    'project':{'id':'project','name':'Project'},'working_timeline':{'id':'work','name':'Duplicate'}}
                (root/'opened').write_text('opened')
            else:
                (root/'started').write_text('started')
                while (root/'wait').exists() and not (root/'release').exists(): time.sleep(0.01)
                if (root/'fail').exists() and not (root/'opened').exists():
                    print(json.dumps({'id':r.get('id'),'ok':False,'error':{'code':'failed','message':'current timeline is not this working copy'}}),flush=True)
                    continue
                jobs=json.loads((root/'jobs.json').read_text())
                jobs[0].update(picture_check_status='verified_existing',picture_check_method='explicit_frame_observations')
                if (root/'wrong-method').exists(): jobs[0]['picture_check_method']='explicitly_adopted_ai_observations'
                if (root/'wrong-capture').exists(): jobs[0]['frame_capture_receipt']='/new/capture.json'
                if (root/'wrong-frame').exists(): jobs[0]['picture_frames'][0]['record_frame']=999
                if not (root/'no-readback').exists(): (root/'jobs.json').write_text(json.dumps(jobs))
                result={'status':'picture_checked','receipt_path':'/picture/check.json','final_film':False}
                if (root/'final').exists(): result['final_film']=True
            print(json.dumps({'id':r.get('id'),'ok':True,'result':result}),flush=True)
        """
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        try JSONSerialization.data(withJSONObject: [row(), row(id: "other")]).write(to: root.appendingPathComponent("jobs.json"))
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "manual-picture-\(UUID())"))
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        defaults.set(root.appendingPathComponent("runs").path, forKey: "montage.runRoot")
        let model = AppModel(defaults: defaults)
        await model.refreshOpenMontageJobs()
        model.openMontageWorkbenchSelection.select("current", in: model.openMontageJobs)
        try await work(model, root)
    }

    private func reviews(_ job: OpenMontageJob) throws -> [JSONValue] {
        var draft = OpenMontagePictureReviewDraft()
        for frame in try XCTUnwrap(job.pictureFrames) {
            draft.observations[frame.path] = "test-only observed frame \(frame.recordFrame)"
            draft.confirmedPaths.insert(frame.path)
        }
        return try XCTUnwrap(draft.payload(for: job))
    }

    private func commands(_ root: URL) throws -> [[String: JSONValue]] {
        try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
            .split(separator: "\n").map {
                guard case .object(let command) = try JSONDecoder().decode(JSONValue.self, from: Data($0.utf8)) else {
                    throw NSError(domain: "Test", code: 1)
                }
                return command
            }
    }

    func testExplicitFailureOpenAndRetryPreserveDraftWithoutImplicitNavigationOrApproval() async throws {
        try await withModel { model, root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let notes = try reviews(job)
            try Data().write(to: root.appendingPathComponent("fail"))
            let failed = await model.confirmOpenMontagePictureReview(job, reviews: notes)
            XCTAssertFalse(failed)
            let notice = try XCTUnwrap(model.openMontagePictureReviewNotice)
            XCTAssertTrue(notice.matches(job)); XCTAssertTrue(notice.isError)
            XCTAssertTrue(notice.text.contains("current timeline"))
            XCTAssertEqual(try commands(root).map { $0["command"] }, [.string("list_openmontage_jobs"), .string("commit_openmontage_picture_review")])
            let opened = await model.openOpenMontageWorkingCopy(job)
            XCTAssertTrue(opened)
            XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canRenderPreview)
            let accepted = await model.confirmOpenMontagePictureReview(job, reviews: notes)
            XCTAssertTrue(accepted)
            XCTAssertNil(model.openMontagePictureReviewNotice)
            XCTAssertTrue(try XCTUnwrap(model.currentOpenMontageJob).canRenderPreview)
            XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canConfirmFinal)
            let log = try commands(root)
            XCTAssertEqual(log.map { $0["command"] }, ["list_openmontage_jobs", "commit_openmontage_picture_review",
                "open_openmontage_working_copy", "commit_openmontage_picture_review", "list_openmontage_jobs"].map(JSONValue.string))
            guard case .object(let initial) = log[1]["params"], case .object(let repeated) = log[3]["params"] else { return XCTFail() }
            XCTAssertEqual(initial, repeated)
            XCTAssertEqual(Set(initial.keys), ["workspace_root", "plan_path", "plan_sha256", "reviews"])
            XCTAssertEqual(initial["reviews"], .array(notes))
        }
    }

    func testWrongOrMissingCanonicalReviewCannotCloseSheet() async throws {
        for flag in ["wrong-method", "wrong-capture", "wrong-frame", "no-readback", "final"] {
            try await withModel { model, root in
                let job = try XCTUnwrap(model.currentOpenMontageJob)
                try Data().write(to: root.appendingPathComponent(flag))
                let accepted = await model.confirmOpenMontagePictureReview(job, reviews: try reviews(job))
                XCTAssertFalse(accepted, flag)
                XCTAssertTrue(try XCTUnwrap(model.openMontagePictureReviewNotice).isError)
                XCTAssertEqual(try commands(root).filter { $0["command"] == .string("commit_openmontage_picture_review") }.count, 1)
                if flag == "wrong-capture" {
                    XCTAssertFalse(try XCTUnwrap(model.openMontagePictureReviewNotice).matches(try XCTUnwrap(model.currentOpenMontageJob)))
                }
            }
        }
    }

    func testCompletedCommitWaitsForSlowCanonicalReadbackWithoutResubmitting() async throws {
        try await withModel { model, root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            try Data().write(to: root.appendingPathComponent("slow-readback"))
            let accepted = await model.confirmOpenMontagePictureReview(job, reviews: try reviews(job))
            XCTAssertTrue(accepted)
            XCTAssertNil(model.openMontagePictureReviewNotice)
            XCTAssertTrue(try XCTUnwrap(model.currentOpenMontageJob).canRenderPreview)
            XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canConfirmFinal)
            XCTAssertEqual(try commands(root).map { $0["command"] },
                ["list_openmontage_jobs", "commit_openmontage_picture_review", "list_openmontage_jobs"].map(JSONValue.string))
        }
    }

    func testUnselectedAndStaleJobsCannotSubmit() async throws {
        try await withModel { model, root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            model.openMontageWorkbenchSelection.select("other", in: model.openMontageJobs)
            let accepted = await model.confirmOpenMontagePictureReview(job, reviews: try reviews(job))
            XCTAssertFalse(accepted)
            XCTAssertEqual(try commands(root).count, 1)
            model.configuration.workspaceRoot = root.appendingPathComponent("other").path
            let stale = await model.confirmOpenMontagePictureReview(job, reviews: try reviews(job))
            XCTAssertFalse(stale)
            XCTAssertNil(model.openMontagePictureReviewNotice)
            XCTAssertEqual(try commands(root).count, 1)
        }
    }

    func testLateCommitAfterSelectionChangeNeverClosesOtherTask() async throws {
        try await withModel { model, root in
            try Data().write(to: root.appendingPathComponent("wait"))
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let notes = try reviews(job)
            let task = Task { await model.confirmOpenMontagePictureReview(job, reviews: notes) }
            try await waitForStart(root)
            model.openMontageWorkbenchSelection.select("other", in: model.openMontageJobs)
            try Data().write(to: root.appendingPathComponent("release"))
            let accepted = await task.value
            XCTAssertFalse(accepted)
            XCTAssertEqual(model.currentOpenMontageJob?.id, "other")
            XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canRenderPreview)
            XCTAssertNil(model.openMontagePictureReviewNotice)
        }
    }

    func testLateProfileChangeAndRestoreDiscardsCommit() async throws {
        try await withModel { model, root in
            try Data().write(to: root.appendingPathComponent("wait"))
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            let notes = try reviews(job), original = model.configuration
            let task = Task { await model.confirmOpenMontagePictureReview(job, reviews: notes) }
            try await waitForStart(root)
            model.configuration.workspaceRoot = root.appendingPathComponent("other").path
            model.configuration = original
            try Data().write(to: root.appendingPathComponent("release"))
            let accepted = await task.value
            XCTAssertFalse(accepted)
            XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canRenderPreview)
            XCTAssertEqual(model.openMontageJobsReadback, .notLoaded)
            XCTAssertNil(model.openMontagePictureReviewNotice)
        }
    }

    private func waitForStart(_ root: URL) async throws {
        let deadline = Date().addingTimeInterval(4)
        while !FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path) && Date() < deadline {
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("started").path))
    }

    func testMountedSheetRetainsNotesAfterFailureAndWorkingCopyOpen() async throws {
        try await withModel { model, root in
            let job = try XCTUnwrap(model.currentOpenMontageJob)
            var draft = OpenMontagePictureReviewDraft()
            for frame in try XCTUnwrap(job.pictureFrames) {
                draft.observations[frame.path] = "test-only actual observation \(frame.recordFrame)"
                draft.confirmedPaths.insert(frame.path)
            }
            let notes = draft.observations, checks = draft.confirmedPaths
            let binding = Binding(get: { draft }, set: { draft = $0 })
            let host = NSHostingView(rootView: OpenMontagePictureReviewSheet(job: job, model: model, draft: binding, onClose: {}))
            host.frame = NSRect(x: 0, y: 0, width: 1000, height: 760)
            let window = NSWindow(contentRect: host.frame, styleMask: [.titled], backing: .buffered, defer: false)
            window.contentView = host
            defer { window.orderOut(nil); window.contentView = nil }
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(0.05))
            // The review pane resets an initial unbound draft; refill after its first mount.
            draft.observations = notes; draft.confirmedPaths = checks
            try Data().write(to: root.appendingPathComponent("fail"))
            let accepted = await model.confirmOpenMontagePictureReview(job, reviews: try XCTUnwrap(draft.payload(for: job)))
            XCTAssertFalse(accepted)
            let opened = await model.openOpenMontageWorkingCopy(job)
            XCTAssertTrue(opened)
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(0.05))
            XCTAssertEqual(draft.observations, notes); XCTAssertEqual(draft.confirmedPaths, checks)
            XCTAssertNotNil(draft.payload(for: job))
            XCTAssertTrue(try XCTUnwrap(model.openMontagePictureReviewNotice).matches(job))
            XCTAssertFalse(try XCTUnwrap(model.currentOpenMontageJob).canRenderPreview)
        }
    }
}
