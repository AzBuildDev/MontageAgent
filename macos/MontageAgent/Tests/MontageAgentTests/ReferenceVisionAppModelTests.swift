import XCTest
import Foundation
@testable import MontageAgent

final class ReferenceVisionAppModelTests: XCTestCase {
    private let shaA = String(repeating: "a", count: 64)
    private let shaB = String(repeating: "b", count: 64)
    private let shaC = String(repeating: "c", count: 64)
    private let shaD = String(repeating: "d", count: 64)

    private struct Fixture {
        let root: URL
        let model: AppModel
        let store: MontageOrchestrationStore
        let analysis: ReferenceAnalysisResult
    }

    private func analysis(root: URL) -> ReferenceAnalysisResult {
        let container = root.appendingPathComponent("runs/.reference-analysis/analysis-chat-1")
        return ReferenceAnalysisResult(
            analysisID: "analysis-chat-1",
            analysisContainerPath: container.path,
            mechanicalAnalysisPath: container.appendingPathComponent("reference_mechanical_analysis.json").path,
            analyzerReceiptPath: container.appendingPathComponent("reference_video_analyzer_receipt.json").path,
            referenceSourcePath: root.appendingPathComponent("reference.mov").path,
            referenceFileSHA256: shaA,
            mechanicalAnalysisSHA256: shaB,
            shots: [ReferenceAnalysisShot(
                shotID: "shot-1",
                inSeconds: 0,
                outSeconds: 2,
                frames: [ReferenceAnalysisFrame(
                    index: 0,
                    timeSeconds: 1,
                    absolutePath: container.appendingPathComponent("frames/frame-0.png").path,
                    sha256: shaC
                )]
            )],
            audioStatus: "audio_not_reviewed",
            understandingStatus: "mechanical_only",
            nextAction: "agent_frame_review_required"
        )
    }

    private func preparedObject(for analysis: ReferenceAnalysisResult) -> [String: Any] {
        [
            "schema_version": 1,
            "job_kind": "reference_frame_review",
            "job_id": "reference-analysis-chat-1",
            "provider": "local_qwen",
            "model_id": ReferenceVisionPreparedJob.fixedModelID,
            "model_revision": ReferenceVisionPreparedJob.fixedModelRevision,
            "input_kind": "frames",
            "mechanical_analysis_path": analysis.mechanicalAnalysisPath,
            "mechanical_analysis_sha256": analysis.mechanicalAnalysisSHA256,
            "reference_file_sha256": analysis.referenceFileSHA256,
            "total_items": 1,
            "batch_count": 1,
            "plan": ["schema_version": 1],
        ]
    }

    private func conflictObject(for analysis: ReferenceAnalysisResult) -> [String: Any] {
        [
            "status": "review_conflict",
            "job_id": "reference-analysis-chat-1",
            "vision_job_id": "reference-analysis-chat-1",
            "vision_status": "review_conflict",
            "conflict_count": 1,
            "conflicts": [[
                "shot_id": "shot-1",
                "kind": "hard",
                "field": "day_night",
                "generator": "day",
                "reviewer": "night",
            ]],
            "advisory_count": 0,
            "advisories": [],
            "canonical_review_created": false,
            "mechanical_analysis_path": analysis.mechanicalAnalysisPath,
        ]
    }

    private func passObject(for analysis: ReferenceAnalysisResult) -> [String: Any] {
        let container = URL(fileURLWithPath: analysis.analysisContainerPath)
        return [
            "status": "verified",
            "job_id": "reference-analysis-chat-1",
            "vision_job_id": "reference-analysis-chat-1",
            "vision_status": "review_passed",
            "conflict_count": 0,
            "conflicts": [],
            "advisory_count": 0,
            "advisories": [],
            "canonical_review_created": true,
            "mechanical_analysis_path": analysis.mechanicalAnalysisPath,
            "mechanical_analysis_sha256": analysis.mechanicalAnalysisSHA256,
            "reference_frame_review_path": container.appendingPathComponent("reference_frame_review.json").path,
            "reference_frame_review_sha256": shaC,
            "quality_sidecar_path": container.appendingPathComponent("reference_quality_sidecar.json").path,
            "quality_sidecar_sha256": shaD,
            "reference_file_sha256": analysis.referenceFileSHA256,
            "understanding_status": "visual_reviewed_strict",
            "next_action": "reference_run_ready",
            "audio_status": "audio_not_reviewed",
            "reviewer": "agent_visual_review",
            "shot_count": 1,
            "frame_count": 1,
        ]
    }

    private func advisoryPassObject(for analysis: ReferenceAnalysisResult) -> [String: Any] {
        var value = passObject(for: analysis)
        value["advisory_count"] = 1
        value["advisories"] = [[
            "shot_id": "shot-1",
            "kind": "advisory",
            "field": "day_night",
            "generator": "day",
            "reviewer": "night",
        ]]
        return value
    }

    private func reviewReadbackObject(for analysis: ReferenceAnalysisResult) -> [String: Any] {
        let projection = passObject(for: analysis)
        return [
            "schema_version": 1,
            "gate_scope": "structure_coverage_hash_gate_only",
            "reference_source_path": analysis.referenceSourcePath!,
            "status": projection["status"]!,
            "understanding_status": projection["understanding_status"]!,
            "next_action": projection["next_action"]!,
            "audio_status": projection["audio_status"]!,
            "reviewer": projection["reviewer"]!,
            "mechanical_analysis_path": projection["mechanical_analysis_path"]!,
            "mechanical_analysis_sha256": projection["mechanical_analysis_sha256"]!,
            "reference_frame_review_path": projection["reference_frame_review_path"]!,
            "reference_frame_review_sha256": projection["reference_frame_review_sha256"]!,
            "quality_sidecar_path": projection["quality_sidecar_path"]!,
            "quality_sidecar_sha256": projection["quality_sidecar_sha256"]!,
            "reference_file_sha256": projection["reference_file_sha256"]!,
            "shot_count": 1,
            "frame_count": 1,
            "shots": [[
                "id": "shot-1",
                "in_seconds": 0.0,
                "out_seconds": 2.0,
                "frame_indices": [1],
                "frame_reads": [["index": 1, "read": true, "observation": "Visible person walks on a street"]],
                "subject": "Visible person on a street",
                "action": "The person walks forward",
                "timing": "The action develops across the shot",
                "composition": "Medium-wide layered composition",
                "movement": "Camera follows the subject",
                "lighting": "Soft daylight",
                "quality_control": "Image is sharp and usable",
                "editorial_use": "Useful connective story beat",
            ]],
        ]
    }

    @MainActor
    private func makeFixture(
        start: @escaping LocalVisionJobStart,
        importObject: ((ReferenceAnalysisResult) -> [String: Any])? = nil
    ) throws -> Fixture {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-reference-vision-app-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: root.appendingPathComponent("runs"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: root.appendingPathComponent("log"), withIntermediateDirectories: true)
        let analysis = analysis(root: root)
        try JSONEncoder().encode(analysis).write(to: root.appendingPathComponent("inspect.json"))
        try JSONSerialization.data(withJSONObject: preparedObject(for: analysis)).write(to: root.appendingPathComponent("prepare.json"))
        let resolvedImport = importObject?(analysis) ?? conflictObject(for: analysis)
        try JSONSerialization.data(withJSONObject: resolvedImport).write(to: root.appendingPathComponent("import.json"))
        try JSONSerialization.data(withJSONObject: reviewReadbackObject(for: analysis)).write(to: root.appendingPathComponent("review.json"))
        let analysisObject = try JSONSerialization.jsonObject(with: JSONEncoder().encode(analysis))
        try JSONSerialization.data(withJSONObject: [
            "status": "found", "analysis": analysisObject, "review": reviewReadbackObject(for: analysis)
        ]).write(to: root.appendingPathComponent("reuse.json"))
        let script = #"""
        import json, os, sys
        base = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        request = json.loads(sys.stdin.readline())
        command = request.get("command")
        with open(os.path.join(base, "log", "commands.log"), "a") as handle:
            handle.write(str(command) + "\n")
        names = {
            "find_reference_analysis": "reuse.json",
            "inspect_reference_analysis": "inspect.json",
            "prepare_reference_vision_job": "prepare.json",
            "import_reference_vision_result": "import.json",
            "inspect_reference_frame_review": "review.json",
        }
        if command == "capabilities":
            result = {
                "bridge_version": "recovery-test",
                "workspace_root": base,
                "default_run_root": request.get("params", {}).get("run_root", os.path.join(base, "runs")),
                "commands": [], "modes": ["remake", "hybrid"],
                "profiles": ["story_montage"], "live_resolve": False,
                "cloud": False, "local_vision": None,
            }
            response = {"ok": True, "result": result, "error": None}
        elif command == "list_runs":
            result = {"run_root": request.get("params", {}).get("run_root", os.path.join(base, "runs")), "runs": []}
            response = {"ok": True, "result": result, "error": None}
        elif command not in names:
            response = {"ok": False, "result": None, "error": {"code": "unsupported", "message": "unsupported"}}
        else:
            if command == "find_reference_analysis" and os.path.exists(os.path.join(base, "reuse-delay")):
                import time
                time.sleep(0.25)
            with open(os.path.join(base, names[command])) as handle:
                result = json.load(handle)
            response = {"ok": True, "result": result, "error": None}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()
        """#
        try script.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)

        let defaults = UserDefaults.standard
        let keys = ["montage.workspaceRoot", "montage.pythonExecutable", "montage.runRoot"]
        let old = Dictionary(uniqueKeysWithValues: keys.map { ($0, defaults.object(forKey: $0)) })
        defaults.set(root.path, forKey: keys[0])
        defaults.set("/usr/bin/python3", forKey: keys[1])
        defaults.set(root.appendingPathComponent("runs").path, forKey: keys[2])
        let store = MontageOrchestrationStore()
        let model = AppModel(store: store, localVisionJobStart: start)
        for key in keys {
            if let value = old[key] ?? nil { defaults.set(value, forKey: key) }
            else { defaults.removeObject(forKey: key) }
        }
        store.updateMode(.remake)
        store.updateMaterialSource(.inventory(path: root.appendingPathComponent("media").path))
        store.updateReferenceVideo(analysis.referenceSourcePath!)
        return Fixture(root: root, model: model, store: store, analysis: analysis)
    }

    @MainActor
    private func waitUntil(
        timeout: TimeInterval = 3,
        _ condition: @escaping () -> Bool
    ) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if condition() { return true }
            try? await Task.sleep(for: .milliseconds(20))
        }
        return condition()
    }

    private func commands(in root: URL) -> [String] {
        let text = (try? String(contentsOf: root.appendingPathComponent("log/commands.log"), encoding: .utf8)) ?? ""
        return text.split(separator: "\n").map(String.init)
    }

    @MainActor
    func testReuseExistingCanonicalReferenceDoesNotStartInference() async throws {
        var starts = 0
        let fixture = try makeFixture(start: { _, _ in
            starts += 1
            throw NSError(domain: "unexpected-inference", code: 1)
        })
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        await fixture.model.reuseReferenceAnalysis(sourcePath: fixture.analysis.referenceSourcePath!)
        XCTAssertEqual(fixture.model.referenceAnalysis, fixture.analysis)
        XCTAssertTrue(ReferenceReviewReadiness.evaluate(
            analysis: fixture.model.referenceAnalysis, readback: fixture.model.referenceReviewReadback,
            storeReferenceVideoPath: fixture.store.state.referenceVideoPath
        ).isReady)
        XCTAssertEqual(starts, 0)
        XCTAssertTrue(fixture.model.chatContextSnapshot?.referenceVision?.canonicalReviewReady == true)
        XCTAssertEqual(fixture.model.chatContextSnapshot?.referenceVision?.batchCount, 0)
        XCTAssertEqual(commands(in: fixture.root), ["find_reference_analysis"])
    }

    @MainActor
    func testReuseDropsResponseAfterMaterialContextChanges() async throws {
        let fixture = try makeFixture(start: { _, _ in throw NSError(domain: "unexpected", code: 1) })
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        try Data().write(to: fixture.root.appendingPathComponent("reuse-delay"))
        let request = Task { await fixture.model.reuseReferenceAnalysis(sourcePath: fixture.analysis.referenceSourcePath!) }
        let started = await waitUntil { self.commands(in: fixture.root).contains("find_reference_analysis") }
        XCTAssertTrue(started)
        fixture.store.updateMaterialSource(.inventory(path: fixture.root.appendingPathComponent("other-media").path))
        await request.value
        XCTAssertNil(fixture.model.referenceAnalysis)
        XCTAssertNil(fixture.model.referenceReviewReadback)
    }

    @MainActor
    func testReuseRejectsMismatchedCanonicalReadback() async throws {
        let fixture = try makeFixture(start: { _, _ in throw NSError(domain: "unexpected", code: 1) })
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        var review = reviewReadbackObject(for: fixture.analysis)
        review["mechanical_analysis_sha256"] = shaD
        let analysisObject = try JSONSerialization.jsonObject(with: JSONEncoder().encode(fixture.analysis))
        try JSONSerialization.data(withJSONObject: ["status": "found", "analysis": analysisObject, "review": review])
            .write(to: fixture.root.appendingPathComponent("reuse.json"))
        await fixture.model.reuseReferenceAnalysis(sourcePath: fixture.analysis.referenceSourcePath!)
        XCTAssertNil(fixture.model.referenceAnalysis)
        XCTAssertNil(fixture.model.referenceReviewReadback)
    }

    @MainActor
    private func reopenedModel(
        for fixture: Fixture,
        start: @escaping LocalVisionJobStart
    ) -> AppModel {
        let defaults = UserDefaults.standard
        let keys = ["montage.workspaceRoot", "montage.pythonExecutable", "montage.runRoot"]
        let old = Dictionary(uniqueKeysWithValues: keys.map { ($0, defaults.object(forKey: $0)) })
        defaults.set(fixture.root.path, forKey: keys[0])
        defaults.set("/usr/bin/python3", forKey: keys[1])
        defaults.set(fixture.root.appendingPathComponent("runs").path, forKey: keys[2])
        let model = AppModel(store: MontageOrchestrationStore(), localVisionJobStart: start)
        for key in keys {
            if let value = old[key] ?? nil { defaults.set(value, forKey: key) }
            else { defaults.removeObject(forKey: key) }
        }
        return model
    }

    func testPreparedJobPinsModelAndAnalysisBindings() throws {
        let root = URL(fileURLWithPath: "/tmp/reference-vision-model-test")
        let analysis = analysis(root: root)
        let data = try JSONSerialization.data(withJSONObject: preparedObject(for: analysis))
        let value = try JSONDecoder().decode(JSONValue.self, from: data)
        let job = try ReferenceVisionPreparedJob(jsonValue: value)
        XCTAssertEqual(job.modelID, ReferenceVisionPreparedJob.fixedModelID)
        XCTAssertEqual(job.mechanicalAnalysisSHA256, analysis.mechanicalAnalysisSHA256)
        XCTAssertEqual(job.referenceFileSHA256, analysis.referenceFileSHA256)

        var tampered = preparedObject(for: analysis)
        tampered["model_id"] = "caller-selectable/model"
        let tamperedValue = try JSONDecoder().decode(
            JSONValue.self,
            from: JSONSerialization.data(withJSONObject: tampered)
        )
        XCTAssertThrowsError(try ReferenceVisionPreparedJob(jsonValue: tamperedValue))
    }

    @MainActor
    func testAgentAnalysisCanonicalReadbackStartsExactlyOneVisionJob() async throws {
        let (stream, continuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
        var starts = 0
        let fixture = try makeFixture { _, _ in
            starts += 1
            return LocalVisionJobHandle(events: stream) {
                continuation.yield(LocalVisionJobEvent(kind: .cancelled))
                continuation.finish()
            }
        }
        defer { try? FileManager.default.removeItem(at: fixture.root) }

        await fixture.model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_analyze_reference_video",
            projection: nil,
            referenceAnalysisProjection: fixture.analysis
        )
        XCTAssertEqual(fixture.model.referenceAnalysis, fixture.analysis)
        XCTAssertEqual(fixture.model.referenceVisionJob.phase, .preparing)
        XCTAssertEqual(starts, 1)
        XCTAssertEqual(commands(in: fixture.root), ["inspect_reference_analysis", "prepare_reference_vision_job"])

        await fixture.model.handleAgentToolFinished(
            toolName: "mcp__montage-engine__montage_prepare_reference_vision_job",
            projection: nil
        )
        XCTAssertEqual(starts, 1, "Agent 随后调用 prepare 不得重启同一在途任务")
        fixture.model.cancelReferenceVisionJob()
    }

    @MainActor
    func testProgressEventsReachConflictWithoutCanonicalReview() async throws {
        let (stream, continuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
        let fixture = try makeFixture { _, _ in
            LocalVisionJobHandle(events: stream) {
                continuation.yield(LocalVisionJobEvent(kind: .cancelled))
                continuation.finish()
            }
        }
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        fixture.model.referenceAnalysis = fixture.analysis
        await fixture.model.startReferenceVisionJob(analysis: fixture.analysis)

        continuation.yield(LocalVisionJobEvent(
            kind: .ready,
            jobID: "reference-analysis-chat-1",
            model: ReferenceVisionPreparedJob.fixedModelID,
            batchCount: 1,
            totalItems: 1
        ))
        continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "qwen_generation"))
        let reachedQwen = await waitUntil { fixture.model.referenceVisionJob.phase == .qwenGeneration }
        XCTAssertTrue(reachedQwen)
        continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, itemIndex: 1, itemID: "shot-1", completedItems: 1, totalItems: 1))
        let qwenCompleted = await waitUntil { fixture.model.referenceVisionJob.completedItems == 1 }
        XCTAssertTrue(qwenCompleted)
        continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "gemma_blind_review"))
        let reachedGemma = await waitUntil { fixture.model.referenceVisionJob.phase == .gemmaBlindReview }
        XCTAssertTrue(reachedGemma)
        continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, itemIndex: 1, itemID: "shot-1", completedItems: 1, totalItems: 1))
        continuation.yield(LocalVisionJobEvent(
            kind: .reviewStarted,
            reviewKind: "qwen_semantic_adjudication"
        ))
        let reachedAdjudication = await waitUntil {
            fixture.model.referenceVisionJob.phase == .qwenSemanticAdjudication
        }
        XCTAssertTrue(reachedAdjudication)
        continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, itemIndex: 1, itemID: "shot-1", completedItems: 1, totalItems: 1))
        continuation.yield(LocalVisionJobEvent(
            kind: .completed,
            completedItems: 1,
            totalItems: 1,
            resultPath: fixture.root.appendingPathComponent("runs/.reference-analysis/analysis-chat-1/local_qwen_reference_result.json").path
        ))
        continuation.finish()

        let reachedConflict = await waitUntil { fixture.model.referenceVisionJob.phase == .conflict }
        XCTAssertTrue(reachedConflict)
        XCTAssertEqual(fixture.model.referenceVisionJob.conflicts.map(\.field), ["day_night"])
        XCTAssertNil(fixture.model.referenceReviewReadback)
        let conflictJSON = try XCTUnwrap(fixture.model.chatContextSnapshot).makeSystemContextJSON()
        let conflictObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(conflictJSON.utf8)) as? [String: Any]
        )
        let conflictVision = try XCTUnwrap(conflictObject["reference_vision"] as? [String: Any])
        XCTAssertEqual(conflictVision["status"] as? String, "conflict")
        XCTAssertEqual(conflictVision["blocking_conflict_count"] as? Int, 1)
        XCTAssertEqual(conflictVision["canonical_review_ready"] as? Bool, false)
        XCTAssertEqual(conflictVision["next_action"] as? String, "review_machine_conflicts")
        XCTAssertFalse(conflictJSON.contains("day_night"), "Chat 摘要不得泄漏冲突字段或模型原始结果")
        XCTAssertFalse(conflictJSON.contains("generator"))
        XCTAssertFalse(conflictJSON.contains("reviewer"))
        XCTAssertEqual(commands(in: fixture.root), ["prepare_reference_vision_job", "import_reference_vision_result"])
    }

    @MainActor
    func testExplicitRetryStartsSameAnalysisAgainAfterConflict() async throws {
        let (firstStream, firstContinuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
        let (retryStream, retryContinuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
        var starts = 0
        let fixture = try makeFixture { _, _ in
            starts += 1
            let stream = starts == 1 ? firstStream : retryStream
            return LocalVisionJobHandle(events: stream) {
                if starts == 1 { firstContinuation.finish() }
                else { retryContinuation.finish() }
            }
        }
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        fixture.model.referenceAnalysis = fixture.analysis
        await fixture.model.startReferenceVisionJob(analysis: fixture.analysis)

        firstContinuation.yield(LocalVisionJobEvent(
            kind: .completed,
            completedItems: 1,
            totalItems: 1,
            resultPath: fixture.root.appendingPathComponent("runs/.reference-analysis/analysis-chat-1/local_qwen_reference_result.json").path
        ))
        firstContinuation.finish()
        let reachedConflict = await waitUntil { fixture.model.referenceVisionJob.phase == .conflict }
        XCTAssertTrue(reachedConflict)
        XCTAssertEqual(starts, 1)

        await fixture.model.retryReferenceVisionJob(analysis: fixture.analysis)
        XCTAssertEqual(starts, 2)
        XCTAssertEqual(fixture.model.referenceVisionJob.phase, .preparing)
        XCTAssertTrue(fixture.model.referenceVisionJob.conflicts.isEmpty)
        XCTAssertEqual(commands(in: fixture.root), [
            "prepare_reference_vision_job",
            "import_reference_vision_result",
            "prepare_reference_vision_job",
        ])
        fixture.model.cancelReferenceVisionJob()
    }

    @MainActor
    func testConflictFreeResultCompletesOnlyAfterCanonicalReviewReadback() async throws {
        let (stream, continuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
        let fixture = try makeFixture(
            start: { _, _ in LocalVisionJobHandle(events: stream) { continuation.finish() } },
            importObject: { [self] in passObject(for: $0) }
        )
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        fixture.model.referenceAnalysis = fixture.analysis
        await fixture.model.startReferenceVisionJob(analysis: fixture.analysis)

        continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "qwen_generation"))
        continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, itemIndex: 1, itemID: "shot-1", completedItems: 1, totalItems: 1))
        continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "gemma_blind_review"))
        continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, itemIndex: 1, itemID: "shot-1", completedItems: 1, totalItems: 1))
        continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "qwen_semantic_adjudication"))
        continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, itemIndex: 1, itemID: "shot-1", completedItems: 1, totalItems: 1))
        continuation.yield(LocalVisionJobEvent(
            kind: .completed,
            completedItems: 1,
            totalItems: 1,
            resultPath: fixture.root.appendingPathComponent("runs/.reference-analysis/analysis-chat-1/local_qwen_reference_result.json").path
        ))
        continuation.finish()

        let completed = await waitUntil { fixture.model.referenceVisionJob.phase == .completed }
        XCTAssertTrue(completed)
        XCTAssertNotNil(fixture.model.referenceReviewReadback)
        let completedJSON = try XCTUnwrap(fixture.model.chatContextSnapshot).makeSystemContextJSON()
        let completedObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(completedJSON.utf8)) as? [String: Any]
        )
        let completedVision = try XCTUnwrap(completedObject["reference_vision"] as? [String: Any])
        XCTAssertEqual(completedVision["status"] as? String, "completed")
        XCTAssertEqual(completedVision["canonical_review_ready"] as? Bool, true)
        XCTAssertEqual(
            completedVision["reference_frame_review_path"] as? String,
            fixture.root.appendingPathComponent("runs/.reference-analysis/analysis-chat-1/reference_frame_review.json").path
        )
        XCTAssertEqual(completedVision["next_action"] as? String, "create_reference_run")
        XCTAssertFalse(completedJSON.contains("Visible person walks"), "canonical 画面描述不得整段进入 system context")
        XCTAssertEqual(commands(in: fixture.root), [
            "prepare_reference_vision_job",
            "import_reference_vision_result",
            "inspect_reference_frame_review",
        ])
    }

    @MainActor
    func testAdvisoryResultCompletesAndPreservesVisibleDisagreement() async throws {
        let (stream, continuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
        let fixture = try makeFixture(
            start: { _, _ in LocalVisionJobHandle(events: stream) { continuation.finish() } },
            importObject: { [self] in advisoryPassObject(for: $0) }
        )
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        fixture.model.referenceAnalysis = fixture.analysis
        await fixture.model.startReferenceVisionJob(analysis: fixture.analysis)

        continuation.yield(LocalVisionJobEvent(
            kind: .completed,
            completedItems: 1,
            totalItems: 1,
            resultPath: fixture.root.appendingPathComponent("runs/.reference-analysis/analysis-chat-1/local_qwen_reference_result.json").path
        ))
        continuation.finish()

        let completed = await waitUntil { fixture.model.referenceVisionJob.phase == .completed }
        XCTAssertTrue(completed)
        XCTAssertTrue(fixture.model.referenceVisionJob.conflicts.isEmpty)
        XCTAssertEqual(fixture.model.referenceVisionJob.advisories?.map(\.field), ["day_night"])
        XCTAssertTrue(fixture.model.referenceVisionJob.message?.contains("保留 1 个非阻断分类分歧") == true)
        XCTAssertNotNil(fixture.model.referenceReviewReadback)
    }

    @MainActor
    func testReopenMarksInterruptedWorkerRecoverableAndRestoresInputs() async throws {
        let (stream, continuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
        let fixture = try makeFixture { _, _ in
            LocalVisionJobHandle(events: stream) {
                continuation.yield(LocalVisionJobEvent(kind: .cancelled))
                continuation.finish()
            }
        }
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        fixture.model.referenceAnalysis = fixture.analysis
        await fixture.model.startReferenceVisionJob(analysis: fixture.analysis)
        continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "qwen_generation"))
        continuation.yield(LocalVisionJobEvent(
            kind: .itemCompleted,
            itemIndex: 1,
            itemID: "shot-1",
            completedItems: 1,
            totalItems: 1
        ))
        let progressPersisted = await waitUntil { fixture.model.referenceVisionJob.completedItems == 1 }
        XCTAssertTrue(progressPersisted)
        continuation.yield(LocalVisionJobEvent(
            kind: .reviewStarted,
            reviewKind: "qwen_semantic_adjudication"
        ))
        let adjudicationPersisted = await waitUntil {
            fixture.model.referenceVisionJob.phase == .qwenSemanticAdjudication
        }
        XCTAssertTrue(adjudicationPersisted)
        continuation.yield(LocalVisionJobEvent(
            kind: .itemCompleted,
            itemIndex: 1,
            itemID: "shot-1",
            completedItems: 1,
            totalItems: 1
        ))
        let adjudicationProgressPersisted = await waitUntil {
            fixture.model.referenceVisionJob.completedItems == 1
        }
        XCTAssertTrue(adjudicationProgressPersisted)

        let reopened = reopenedModel(for: fixture) { _, _ in
            throw LocalVisionJobClientError.launchFailed
        }
        XCTAssertEqual(reopened.referenceVisionJob.phase, .failed)
        XCTAssertEqual(reopened.referenceVisionJob.completedItems, 1)
        XCTAssertEqual(reopened.referenceAnalysis, fixture.analysis)
        XCTAssertEqual(reopened.orchestrationStore.state.mode, .remake)
        XCTAssertEqual(
            reopened.orchestrationStore.state.referenceVideoPath,
            fixture.analysis.referenceSourcePath
        )
        XCTAssertTrue(reopened.referenceVisionJob.message?.contains("可重新运行") == true)
        fixture.model.cancelReferenceVisionJob()
    }

    @MainActor
    func testReopenRevalidatesCompletedCanonicalReviewOnLoad() async throws {
        let (stream, continuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream()
        let fixture = try makeFixture(
            start: { _, _ in LocalVisionJobHandle(events: stream) { continuation.finish() } },
            importObject: { [self] in passObject(for: $0) }
        )
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        fixture.model.referenceAnalysis = fixture.analysis
        await fixture.model.startReferenceVisionJob(analysis: fixture.analysis)
        continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "qwen_generation"))
        continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, itemIndex: 1, itemID: "shot-1", completedItems: 1, totalItems: 1))
        continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "gemma_blind_review"))
        continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, itemIndex: 1, itemID: "shot-1", completedItems: 1, totalItems: 1))
        continuation.yield(LocalVisionJobEvent(kind: .reviewStarted, reviewKind: "qwen_semantic_adjudication"))
        continuation.yield(LocalVisionJobEvent(kind: .itemCompleted, itemIndex: 1, itemID: "shot-1", completedItems: 1, totalItems: 1))
        continuation.yield(LocalVisionJobEvent(
            kind: .completed,
            completedItems: 1,
            totalItems: 1,
            resultPath: fixture.root.appendingPathComponent("runs/.reference-analysis/analysis-chat-1/local_qwen_reference_result.json").path
        ))
        continuation.finish()
        let initialCompleted = await waitUntil { fixture.model.referenceVisionJob.phase == .completed }
        XCTAssertTrue(initialCompleted)

        let reopened = reopenedModel(for: fixture) { _, _ in
            throw LocalVisionJobClientError.launchFailed
        }
        XCTAssertEqual(reopened.referenceVisionJob.phase, .importing)
        XCTAssertNil(reopened.referenceReviewReadback, "重启后不得直接信任恢复记录")
        await reopened.load()
        XCTAssertEqual(reopened.referenceVisionJob.phase, .completed)
        XCTAssertNotNil(reopened.referenceReviewReadback)
        XCTAssertEqual(reopened.chatContextSnapshot?.referenceVision?.status, .completed)
        XCTAssertTrue(commands(in: fixture.root).suffix(3).elementsEqual([
            "capabilities", "list_runs", "inspect_reference_frame_review",
        ]))
    }
}
