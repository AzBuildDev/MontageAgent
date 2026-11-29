import CryptoKit
import Foundation
import XCTest
@testable import MontageAgent

final class RetrievalViewTests: XCTestCase {
    private func source(_ path: String, sha: String) -> RetrievalHit.Source {
        RetrievalHit.Source(relativePath: path, sourceSHA256: sha)
    }

    private func localHit(candidateID: String = "local:clip:shot-1",
                          retrievalKind: String = "local_verified") throws -> RetrievalHit {
        let row: [String: Any] = [
            "clip_id": "clip", "rank": 1, "similarity": 0.0,
            "source": ["relative_path": "coast/clip.mov", "source_sha256": String(repeating: "a", count: 64)],
            "start_seconds": 1.25, "end_seconds": 4.5,
            "index_status": "verified_local", "recall_only": true,
            "review_mode": "local_verified", "semantic_status": "verified",
            "conflict_count": 0, "conflicts": [], "adjudication_reasons": [],
            "editing_authorized": false, "auto_edit": false,
            "retrieval_kind": retrievalKind, "candidate_id": candidateID,
            "summary": "Verified coast and lighthouse.", "camera": "High aerial drift.",
        ]
        return try JSONDecoder().decode(
            RetrievalHit.self, from: JSONSerialization.data(withJSONObject: row))
    }

    func testReadOnlyResultAcceptedAndEditingClaimsRejected() throws {
        let base: [String: Any] = [
            "clip_id": "one", "rank": 1, "similarity": 0.2,
            "source": ["relative_path": "DJI_0576.MP4", "source_sha256": String(repeating: "a", count: 64)],
            "start_seconds": 0.0, "end_seconds": 3.488,
            "index_status": "index_limited", "recall_only": true,
            "review_mode": "fast", "semantic_status": "unverified",
            "conflict_count": 0, "conflicts": [],
            "editing_authorized": false, "auto_edit": false,
        ]
        func response(_ row: [String: Any]) throws -> RetrievalSearchResponse {
            let data = try JSONSerialization.data(withJSONObject: ["result_count": 1, "results": [row]])
            return try JSONDecoder().decode(RetrievalSearchResponse.self, from: data)
        }
        XCTAssertEqual(try response(base).validated().count, 1)
        for (field, value) in [("recall_only", false), ("editing_authorized", true), ("auto_edit", true)] {
            var row = base
            row[field] = value
            XCTAssertThrowsError(try response(row).validated(), "\(field) must not authorize editing")
        }
    }

    func testLocalBindingRequiresContainedExactHash() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let file = root.appendingPathComponent("video.mp4")
        let bytes = Data("test-video".utf8)
        try bytes.write(to: file)
        let sha = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
        XCTAssertEqual(try RetrievalMediaBinding.bind(source: source("video.mp4", sha: sha), root: root.path), file)
        XCTAssertThrowsError(try RetrievalMediaBinding.bind(source: source("video.mp4", sha: String(repeating: "0", count: 64)), root: root.path))
        XCTAssertThrowsError(try RetrievalMediaBinding.bind(source: source("../video.mp4", sha: sha), root: root.path))
        XCTAssertThrowsError(try RetrievalMediaBinding.bind(source: source("/video.mp4", sha: sha), root: root.path))
        XCTAssertThrowsError(try RetrievalMediaBinding.bind(source: source("missing.mp4", sha: sha), root: root.path))
        let link = root.appendingPathComponent("outside.mp4")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: URL(fileURLWithPath: "/etc/hosts"))
        XCTAssertThrowsError(try RetrievalMediaBinding.bind(source: source("outside.mp4", sha: sha), root: root.path))
    }

    func testShortlistReconcilesSelectionAndScopesVerificationToRootAndSource() throws {
        let shaA = String(repeating: "a", count: 64)
        let shaB = String(repeating: "b", count: 64)
        func hit(_ id: String, path: String, sha: String, rank: Int) throws -> RetrievalHit {
            let row: [String: Any] = [
                "clip_id": id, "rank": rank, "similarity": 0.2,
                "source": ["relative_path": path, "source_sha256": sha],
                "start_seconds": 0.0, "end_seconds": 1.0,
                "index_status": "index_limited", "recall_only": true,
                "review_mode": "fast", "semantic_status": "unverified",
                "conflict_count": 0, "conflicts": [],
                "editing_authorized": false, "auto_edit": false,
            ]
            return try JSONDecoder().decode(RetrievalHit.self, from: JSONSerialization.data(withJSONObject: row))
        }
        let a = try hit("a", path: "one.mov", sha: shaA, rank: 1)
        let b = try hit("b", path: "two.mov", sha: shaB, rank: 2)
        var state = RetrievalShortlistState()
        state.setSelected(true, hit: a)
        state.setSelected(true, hit: b)
        state.markVerified(URL(fileURLWithPath: "/root-a/one.mov"), hit: a, root: "/root-a")

        XCTAssertNotNil(state.verifiedURL(for: a, root: "/root-a"))
        XCTAssertNil(state.verifiedURL(for: a, root: "/root-b"), "a different root must require a fresh hash")
        XCTAssertNil(state.verifiedURL(for: b, root: "/root-a"), "a different source SHA/path must not share verification")

        state.reconcile(with: [b])
        XCTAssertEqual(state.selectedIDs, [b.id])
        state.clearVerification()
        XCTAssertNil(state.verifiedURL(for: a, root: "/root-a"))
    }

    func testReviewModeAndConflictDetailDecodeForDualModelResult() throws {
        let row: [String: Any] = [
            "clip_id": "dual", "rank": 1, "similarity": 0.4,
            "source": ["relative_path": "dual.mov", "source_sha256": String(repeating: "c", count: 64)],
            "start_seconds": 1.0, "end_seconds": 2.0,
            "index_status": "index_limited", "recall_only": true,
            "review_mode": "conflict_review", "semantic_status": "needs_review",
            "adjudication_reasons": ["soft_conflict", "report_completeness"],
            "conflict_count": 1,
            "conflicts": [["conflict_index": 0, "kind": "soft", "field": "scene.day_night", "detail": "twilight vs night"]],
            "editing_authorized": false, "auto_edit": false,
        ]
        let hit = try JSONDecoder().decode(
            RetrievalHit.self,
            from: JSONSerialization.data(withJSONObject: row)
        )
        XCTAssertEqual(hit.reviewModeTitle, "双模型冲突复核")
        XCTAssertEqual(hit.semanticStatus, "needs_review")
        XCTAssertEqual(hit.reasonTitles, "解释存在分歧、报告信息不完整")
        XCTAssertEqual(hit.conflictCount, 1)
        XCTAssertEqual(hit.conflicts.first?.field, "scene.day_night")
        XCTAssertEqual(hit.conflicts.first?.detail, "twilight vs night")
    }

    func testConflictCountOrMalformedDetailIsRejected() throws {
        let base: [String: Any] = [
            "clip_id": "dual", "rank": 1, "similarity": 0.4,
            "source": ["relative_path": "dual.mov", "source_sha256": String(repeating: "d", count: 64)],
            "start_seconds": 1.0, "end_seconds": 2.0,
            "index_status": "index_limited", "recall_only": true,
            "review_mode": "standard", "semantic_status": "needs_review",
            "conflict_count": 1,
            "conflicts": [["conflict_index": 0, "kind": "soft", "field": "scene.day_night", "detail": "twilight vs night"]],
            "editing_authorized": false, "auto_edit": false,
        ]
        func response(_ row: [String: Any]) throws -> RetrievalSearchResponse {
            try JSONDecoder().decode(
                RetrievalSearchResponse.self,
                from: JSONSerialization.data(withJSONObject: ["result_count": 1, "results": [row]])
            )
        }
        XCTAssertEqual(try response(base).validated().count, 1)
        var wrongCount = base
        wrongCount["conflict_count"] = 2
        XCTAssertThrowsError(try response(wrongCount).validated())
        var badKind = base
        badKind["conflicts"] = [["conflict_index": 0, "kind": "provenance", "field": "x", "detail": "y"]]
        XCTAssertThrowsError(try response(badKind).validated())
    }

    func testLocalCandidateHandoffRequestKeepsRecallAuthorityAndExactFields() throws {
        let configuration = AppConfiguration(
            workspaceRoot: "/workspace", pythonExecutable: "/usr/bin/python3",
            runRoot: "/workspace/runs")
        let hit = try localHit()
        let params = try LocalCandidateReviewHandoffRequest.parameters(
            configuration: configuration,
            databasePath: "/workspace/semantic_databases/local-verified/id/semantic-index.sqlite",
            mediaRoot: "/media", query: "灯塔 港湾", hits: [hit])
        XCTAssertEqual(params["workspace_root"], .string("/workspace"))
        XCTAssertEqual(params["contract_path"], .string(
            "/workspace/semantic_databases/local-verified/id/LOCAL_SEMANTIC_INDEX.json"))
        guard case .array(let rows) = params["selections"],
              case .object(let row) = rows.first else {
            return XCTFail("missing handoff selection")
        }
        XCTAssertEqual(row["candidate_id"], .string("local:clip:shot-1"))
        XCTAssertEqual(row["relative_path"], .string("coast/clip.mov"))
        XCTAssertEqual(row["source_sha256"], .string(String(repeating: "a", count: 64)))
        XCTAssertEqual(row["start_seconds"], .number(1.25))
        XCTAssertEqual(row["end_seconds"], .number(4.5))
        XCTAssertNil(row["editing_authorized"])
        XCTAssertNil(row["phase17_compatible"])

        let windows = try localHit(retrievalKind: "windows_v2")
        XCTAssertThrowsError(try LocalCandidateReviewHandoffRequest.parameters(
            configuration: configuration, databasePath: "/workspace/db.sqlite",
            mediaRoot: "/media", query: "coast", hits: [windows]))
        XCTAssertThrowsError(try LocalCandidateReviewHandoffRequest.parameters(
            configuration: configuration, databasePath: "/workspace/db.sqlite",
            mediaRoot: "/media", query: " ", hits: [hit]))
        XCTAssertThrowsError(try LocalCandidateReviewHandoffRequest.parameters(
            configuration: configuration, databasePath: "/workspace/db.sqlite",
            mediaRoot: "/media", query: "coast", hits: Array(repeating: hit, count: 16)))
    }

    func testLocalCandidateHandoffReceiptRejectsAnyAuthorityOrIdentityDrift() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let sha = String(repeating: "b", count: 64)
        let directory = root.appendingPathComponent("local_candidate_handoffs/\(sha)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let path = directory.appendingPathComponent("local-candidate-review-preparation-handoff.json")
        let handoffBytes = Data("{}\n".utf8)
        try handoffBytes.write(to: path)
        let handoffFileSHA = SHA256.hash(data: handoffBytes)
            .map { String(format: "%02x", $0) }.joined()
        let base: [String: Any] = [
            "format": "montage-local-candidate-review-preparation-handoff-1",
            "status": "source_verified_awaiting_native_v9_evidence",
            "handoff_path": path.path, "handoff_sha256": sha,
            "handoff_file_sha256": handoffFileSHA,
            "database_sha256": String(repeating: "c", count: 64),
            "contract_sha256": String(repeating: "d", count: 64),
            "candidate_count": 1, "candidate_ids": ["local:clip:shot-1"],
            "recall_only": true, "editing_authorized": false,
            "phase17_compatible": false, "run_created": false,
            "next_action": "prepare_native_v9_material_evidence",
            "reused_existing": false,
        ]
        func receipt(_ changes: [String: Any] = [:]) throws -> LocalCandidateReviewHandoffReceipt {
            try JSONDecoder().decode(
                LocalCandidateReviewHandoffReceipt.self,
                from: JSONSerialization.data(withJSONObject: base.merging(changes) { _, new in new }))
        }
        XCTAssertNoThrow(try receipt().validated(
            workspaceRoot: root.path, expectedCandidateIDs: ["local:clip:shot-1"]))
        let rejected: [[String: Any]] = [
            ["format": "other"], ["status": "phase17_ready"],
            ["handoff_sha256": String(repeating: "B", count: 64)],
            ["candidate_count": 2], ["candidate_ids": ["local:other:shot"]],
            ["recall_only": false], ["editing_authorized": true],
            ["phase17_compatible": true], ["run_created": true],
            ["next_action": "attach_phase17"],
        ]
        for changes in rejected {
            XCTAssertThrowsError(try receipt(changes).validated(
                workspaceRoot: root.path, expectedCandidateIDs: ["local:clip:shot-1"]))
        }
        XCTAssertThrowsError(try receipt().validated(
            workspaceRoot: root.path, expectedCandidateIDs: ["local:other:shot"]))
        try Data("{\"tampered\":true}\n".utf8).write(to: path)
        XCTAssertThrowsError(try receipt().validated(
            workspaceRoot: root.path, expectedCandidateIDs: ["local:clip:shot-1"]))
    }

    func testNativeV9CoverageRequiresExactAuthorityCountsAndNextAction() throws {
        let workspace = "/workspace"
        let databasePath = "/workspace/semantic_databases/native-v9/index.sqlite"
        let handoffSHA = String(repeating: "a", count: 64)
        let candidateID = "local:clip:shot-1"
        let base: [String: Any] = [
            "schema_version": 1,
            "format": "montage-local-candidate-native-v9-coverage-1",
            "status": "requires_native_v9_analysis",
            "local_handoff_sha256": handoffSHA,
            "native_v9": [
                "database_path": databasePath,
                "semantic_database_sha256": String(repeating: "b", count: 64),
                "material_inventory_sha256": String(repeating: "c", count: 64),
            ],
            "candidate_count": 1, "available_count": 0, "missing_count": 1,
            "candidates": [[
                "ordinal": 1,
                "candidate_id": candidateID,
                "source_sha256": String(repeating: "e", count: 64),
                "source_in_seconds": 1.0,
                "source_out_seconds": 9.0,
                "native_clip_id": NSNull(),
                "native_attempt_id": NSNull(),
                "segments": [],
                "status": "missing_native_v9_source",
                "reason": "source SHA-256 is absent",
            ]],
            "authority": [
                "recall_only": true, "editing_authorized": false,
                "phase17_compatible": false, "run_created": false,
            ],
            "next_action": "generate_missing_native_v9_evidence",
            "coverage_sha256": String(repeating: "d", count: 64),
        ]
        func coverage(_ changes: [String: Any] = [:]) throws -> LocalCandidateNativeV9Coverage {
            try JSONDecoder().decode(
                LocalCandidateNativeV9Coverage.self,
                from: JSONSerialization.data(withJSONObject: base.merging(changes) { _, new in new }))
        }
        XCTAssertNoThrow(try coverage().validated(
            workspaceRoot: workspace,
            expectedHandoffSHA256: handoffSHA, expectedCandidateIDs: [candidateID]))
        let readyCandidates: [[String: Any]] = [[
            "ordinal": 1,
            "candidate_id": candidateID,
            "source_sha256": String(repeating: "e", count: 64),
            "source_in_seconds": 1.0,
            "source_out_seconds": 9.0,
            "native_clip_id": "clip-v9",
            "native_attempt_id": "attempt-v9",
            "segments": [[
                "segment_index": 0,
                "start_seconds": 0.0,
                "end_seconds": 10.0,
                "current_index_sha256": String(repeating: "f", count: 64),
                "editing_policy_version": "v9-r2",
                "editing_policy_sha256": String(repeating: "1", count: 64),
                "chunk_id": "chunk-0",
                "segment_provenance_receipt_sha256": String(repeating: "2", count: 64),
                "evidence_identities": [],
            ]],
            "status": "native_v9_evidence_available",
            "reason": NSNull(),
        ]]
        XCTAssertNoThrow(try coverage([
            "status": "native_v9_evidence_available",
            "available_count": 1, "missing_count": 0,
            "candidates": readyCandidates,
            "next_action": "select_openmontage_intent_and_build_deterministic_candidate_set",
        ]).validated(workspaceRoot: workspace,
                     expectedHandoffSHA256: handoffSHA, expectedCandidateIDs: [candidateID]))
        XCTAssertThrowsError(try coverage(["available_count": 1]).validated(
            workspaceRoot: workspace,
            expectedHandoffSHA256: handoffSHA, expectedCandidateIDs: [candidateID]))
        XCTAssertThrowsError(try coverage(["next_action": "attach_phase17"]).validated(
            workspaceRoot: workspace,
            expectedHandoffSHA256: handoffSHA, expectedCandidateIDs: [candidateID]))
        XCTAssertThrowsError(try coverage(["schema_version": 2]).validated(
            workspaceRoot: workspace,
            expectedHandoffSHA256: handoffSHA, expectedCandidateIDs: [candidateID]))
        var gapCandidates = readyCandidates
        var gapCandidate = gapCandidates[0]
        var gapSegments = gapCandidate["segments"] as! [[String: Any]]
        gapSegments[0]["start_seconds"] = 2.0
        gapCandidate["segments"] = gapSegments
        gapCandidates[0] = gapCandidate
        XCTAssertThrowsError(try coverage([
            "status": "native_v9_evidence_available",
            "available_count": 1, "missing_count": 0,
            "candidates": gapCandidates,
            "next_action": "select_openmontage_intent_and_build_deterministic_candidate_set",
        ]).validated(workspaceRoot: workspace,
                     expectedHandoffSHA256: handoffSHA, expectedCandidateIDs: [candidateID]))
        XCTAssertThrowsError(try coverage([
            "authority": [
                "recall_only": true, "editing_authorized": true,
                "phase17_compatible": false, "run_created": false,
            ],
        ]).validated(workspaceRoot: workspace,
                     expectedHandoffSHA256: handoffSHA, expectedCandidateIDs: [candidateID]))
        XCTAssertThrowsError(try coverage().validated(
            workspaceRoot: workspace,
            expectedHandoffSHA256: handoffSHA, expectedCandidateIDs: ["local:other:shot"]))
        XCTAssertThrowsError(try coverage([
            "native_v9": [
                "database_path": "/outside/native.sqlite",
                "semantic_database_sha256": String(repeating: "b", count: 64),
                "material_inventory_sha256": String(repeating: "c", count: 64),
            ],
        ]).validated(workspaceRoot: workspace,
                     expectedHandoffSHA256: handoffSHA, expectedCandidateIDs: [candidateID]))
    }

    @MainActor
    func testReadyCoverageTransfersBoundDatabaseAndClearsStaleContext() throws {
        let workspace = "/workspace"
        let candidateID = "local:clip:shot-1"
        let databasePath = "/workspace/semantic_databases/native-v9/index.sqlite"
        let databaseSHA = String(repeating: "b", count: 64)
        let document: [String: Any] = [
            "schema_version": 1,
            "format": "montage-local-candidate-native-v9-coverage-1",
            "status": "native_v9_evidence_available",
            "local_handoff_sha256": String(repeating: "a", count: 64),
            "native_v9": [
                "database_path": databasePath,
                "semantic_database_sha256": databaseSHA,
                "material_inventory_sha256": String(repeating: "c", count: 64),
            ],
            "candidate_count": 1, "available_count": 1, "missing_count": 0,
            "candidates": [[
                "ordinal": 1, "candidate_id": candidateID,
                "source_sha256": String(repeating: "e", count: 64),
                "source_in_seconds": 1.0, "source_out_seconds": 9.0,
                "native_clip_id": "clip-v9", "native_attempt_id": "attempt-v9",
                "segments": [[
                    "segment_index": 0, "start_seconds": 0.0, "end_seconds": 10.0,
                    "current_index_sha256": String(repeating: "f", count: 64),
                    "editing_policy_version": "v9-r2",
                    "editing_policy_sha256": String(repeating: "1", count: 64),
                    "chunk_id": "chunk-0",
                    "segment_provenance_receipt_sha256": String(repeating: "2", count: 64),
                    "evidence_identities": [],
                ]],
                "status": "native_v9_evidence_available", "reason": NSNull(),
            ]],
            "authority": [
                "recall_only": true, "editing_authorized": false,
                "phase17_compatible": false, "run_created": false,
            ],
            "next_action": "select_openmontage_intent_and_build_deterministic_candidate_set",
            "coverage_sha256": String(repeating: "d", count: 64),
        ]
        let coverage = try JSONDecoder().decode(
            LocalCandidateNativeV9Coverage.self,
            from: JSONSerialization.data(withJSONObject: document))
        let store = MontageOrchestrationStore()
        store.updateWorkspaceRoot(workspace)
        store.updateMode(.hybrid)
        store.updateIdea("旧想法")
        store.updateReferenceVideo("/workspace/reference.mov")
        XCTAssertTrue(store.projectRun(
            runID: "run-Abc12345", nextAction: "await_approval:frame_review",
            approvalGate: "frame_review"))

        XCTAssertTrue(LocalCandidateCreativeTransfer.apply(
            query: "  aerial winter fields  ", coverage: coverage,
            workspaceRoot: workspace, store: store))
        XCTAssertEqual(store.state.mode, .create)
        XCTAssertEqual(store.state.idea, "aerial winter fields")
        XCTAssertEqual(store.state.referenceVideoPath, "")
        XCTAssertEqual(store.state.materialSource,
                       .database(path: databasePath, expectedSHA256: databaseSHA))
        XCTAssertNil(store.state.runProjection)
        XCTAssertFalse(LocalCandidateCreativeTransfer.apply(
            query: "  ", coverage: coverage, workspaceRoot: workspace, store: store))

        var missingDocument = document
        missingDocument["status"] = "requires_native_v9_analysis"
        missingDocument["available_count"] = 0
        missingDocument["missing_count"] = 1
        missingDocument["next_action"] = "generate_missing_native_v9_evidence"
        var missingCandidates = missingDocument["candidates"] as! [[String: Any]]
        missingCandidates[0]["native_clip_id"] = NSNull()
        missingCandidates[0]["native_attempt_id"] = NSNull()
        missingCandidates[0]["segments"] = []
        missingCandidates[0]["status"] = "missing_native_v9_source"
        missingCandidates[0]["reason"] = "source SHA-256 is absent"
        missingDocument["candidates"] = missingCandidates
        let missingCoverage = try JSONDecoder().decode(
            LocalCandidateNativeV9Coverage.self,
            from: JSONSerialization.data(withJSONObject: missingDocument))
        let stateBeforeRefusal = store.state
        XCTAssertFalse(LocalCandidateCreativeTransfer.apply(
            query: "another idea", coverage: missingCoverage,
            workspaceRoot: workspace, store: store))
        XCTAssertEqual(store.state, stateBeforeRefusal)
    }
}
