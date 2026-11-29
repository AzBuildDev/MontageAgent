import XCTest
import Foundation
@testable import MontageAgent

final class OneSentenceProductionTests: XCTestCase {
    private func configuration(_ root: String = "/tmp/one-sentence") -> AppConfiguration {
        AppConfiguration(workspaceRoot: root, pythonExecutable: "/usr/bin/python3",
            runRoot: root + "/runs", claudeExecutable: "/tmp/fake-claude")
    }

    private func state(_ root: String = "/tmp/one-sentence") -> MontageOrchestrationState {
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot(root)
        state.setMaterialSource(.database(path: root + "/index.sqlite", expectedSHA256: nil))
        return state
    }

    private func draft(_ request: String = "剪一条 45 秒的旅行短片") -> OneSentenceProductionDraft {
        .init(request: request, configuration: configuration(), state: state(), existingJobIDs: [])
    }

    private func job(_ id: String = "new", root: String = "/tmp/one-sentence",
                     extra: [String: Any] = [:]) throws -> OpenMontageJob {
        var value: [String: Any] = ["job_id": id, "plan_path": root + "/\(id).json",
            "plan_sha256": String(repeating: "a", count: 64), "status": "assembly_plan_ready",
            "shot_count": 1, "duration_seconds": 45, "deferred_components": [],
            "semantic_confirmation_required": false]
        value.merge(extra) { _, new in new }
        return try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: value))
    }

    func testExplicitNaturalLanguageDurationAndExistingDefaults() {
        for (request, seconds) in [("旅行45秒", 45.0), ("旅行四十五秒", 45), ("一分钟短片", 60),
                                   ("1.5分钟", 90), ("一分半", 90), ("半分钟", 30), ("2 minutes", 120)] {
            let result = OneSentenceProductionDraft.duration(in: request)
            XCTAssertEqual(result.seconds, seconds, request)
            XCTAssertFalse(result.needsAnswer, request)
        }
        for request in ["开头5秒，结尾10秒", "0秒", "3601秒", "-5秒", "一分钟半"] {
            XCTAssertTrue(OneSentenceProductionDraft.duration(in: request).needsAnswer, request)
        }
        XCTAssertEqual(draft("轻快的旅行短片").durationSeconds, 30)
        var existing = state(); existing.setTargetDuration(75)
        let reuse = OneSentenceProductionDraft(request: "轻快旅行", configuration: configuration(), state: existing, existingJobIDs: [])
        XCTAssertEqual(reuse.durationSeconds, 75)
        XCTAssertEqual(draft().proposedState.targetDurationSeconds, 45)
    }

    func testFrameRateAndExportChoiceBindThePreparedPlan() throws {
        var intake = draft()
        XCTAssertEqual(intake.frameRate, .source)
        XCTAssertEqual(intake.exportFormat, .hevc)
        intake.frameRate = .fps25
        intake.exportFormat = .h264
        XCTAssertTrue(intake.prompt.contains("timeline_frame_rate=\"25\""))
        XCTAssertTrue(intake.prompt.contains("export_format=\"h264\""))
        let session = OneSentenceProductionSession(draft: intake, state: intake.proposedState)
        func candidate(_ rate: String, _ format: String) throws -> OpenMontageJob {
            try job(extra: ["finishing_intent": ["film_type": "旅行", "evidence_cuts": [1],
                "creative_direction": "自然光", "delivery": "sdr",
                "timeline_frame_rate": rate, "export_format": format]])
        }
        XCTAssertTrue(session.matchesProductionPreferences(try candidate("25", "h264")))
        XCTAssertFalse(session.matchesProductionPreferences(try candidate("30", "h264")))
        XCTAssertFalse(session.matchesProductionPreferences(try candidate("25", "hevc")))
        XCTAssertFalse(session.matchesProductionPreferences(try job()))
    }

    func testPreparedTaskMustCarryTheSelectedPictureRouteSeparatelyFromPlanner() throws {
        let intake = draft()
        let planner = try ProductionModelProfile(name: "Planner", baseURL: ProductionModelBinding.builtIn.baseURL,
                                                 model: "deepseek-v4-pro").binding
        let flash = try ProductionModelProfile(name: "Picture", baseURL: ProductionModelBinding.builtIn.baseURL,
                                               model: "deepseek-flash").binding
        let session = OneSentenceProductionSession(draft: intake, state: intake.proposedState,
                                                    productionModel: planner, pictureModel: flash)
        func payload(_ binding: ProductionModelBinding) throws -> Any {
            try JSONSerialization.jsonObject(with: JSONEncoder().encode(binding))
        }
        let plan = ["production_model": try payload(planner), "picture_model": try payload(flash)]
        let selected = try job(extra: plan)
        XCTAssertTrue(session.matchesProductionPreferences(selected))
        XCTAssertEqual(selected.pictureProvider, flash)
        XCTAssertFalse(session.matchesProductionPreferences(try job(extra: ["production_model": try payload(planner)])))
        XCTAssertFalse(session.matchesProductionPreferences(try job(extra: ["production_model": try payload(planner),
                                                                              "picture_model": try payload(.builtIn)])))
        XCTAssertNil(try job(extra: ["production_model": try payload(planner), "picture_model": try payload(.builtIn)]).pictureProvider)
    }

    func testIntakeCollectsMissingItemsAndDoesNotMutateBaseline() {
        let original = MontageOrchestrationState.default
        let value = OneSentenceProductionDraft(request: "复刻参考片，先5秒后10秒", configuration: configuration(),
            state: original, existingJobIDs: [])
        XCTAssertTrue(value.durationNeedsAnswer)
        XCTAssertTrue(value.issues.contains { $0.contains("素材") })
        XCTAssertTrue(value.issues.contains { $0.contains("参考") })
        XCTAssertTrue(value.issues.contains { $0.contains("时长") })
        XCTAssertEqual(original.materialSource, nil)
        XCTAssertEqual(value.baseline.idea, "")
        XCTAssertNil(value.proposedState.runProjection)
        XCTAssertEqual(value.proposedState.engineHealth, .unknown)
    }

    func testInvalidRequirementsAndUnsupportedAspectDoNotSilentlyDefault() {
        for text in ["", "\0", String(repeating: "x", count: 10001)] {
            XCTAssertFalse(draft(text).issues.isEmpty)
        }
        for text in ["竖屏旅行", "方形短片", "9：16旅行", "2.35:1旅行", "vertical travel"] {
            var value = draft(text)
            XCTAssertTrue(value.requestsOtherAspect, text)
            XCTAssertFalse(value.issues.isEmpty, text)
            value.useSupportedLandscape = true
            XCTAssertTrue(value.issues.isEmpty, text)
            XCTAssertTrue(value.prompt.contains("用户已明确同意"))
        }
        XCTAssertFalse(draft("16:9旅行").requestsOtherAspect)
        var value = draft()
        value.durationSeconds = .nan
        XCTAssertFalse(value.issues.isEmpty)
        value.durationSeconds = 0
        XCTAssertFalse(value.issues.isEmpty)
    }

    func testLocalReferenceUnsupportedAndNoApprovalIsInvented() {
        var value = draft("复刻参考视频 45秒")
        value.referenceVideoPath = "/tmp/reference.mp4"
        value.source = .localVerifiedFTS(.init(workspace: configuration().workspaceRoot,
            databasePath: configuration().workspaceRoot + "/semantic_databases/local-verified/a.sqlite",
            contractPath: configuration().workspaceRoot + "/semantic_databases/local-verified/a.json",
            databaseSHA256: String(repeating: "a", count: 64), contractSHA256: String(repeating: "b", count: 64),
            mediaRoot: "/tmp/media"))
        XCTAssertTrue(value.issues.contains { $0.contains("暂不支持参考复刻") })
        XCTAssertTrue(value.prompt.contains("不代替这些批准"))
        XCTAssertTrue(value.prompt.contains("不得自动提交验收"))
        XCTAssertNil(value.proposedState.runProjection)
    }

    func testPlanningPromptSeparatesMaterialEvidenceTechnicalRestoreAndHDRDelivery() throws {
        let prompt = draft("用所选素材做一条 45 秒的杜比视界短片").prompt
        let analysis = try XCTUnwrap(prompt.range(of: "判断它能支撑什么类型的片子"))
        let restore = try XCTUnwrap(prompt.range(of: "技术还原读回后再根据片型"))
        let hdr = try XCTUnwrap(prompt.range(of: "再做 Dolby Vision 分析和输出元数据核验"))
        XCTAssertLessThan(analysis.lowerBound, restore.lowerBound)
        XCTAssertLessThan(restore.lowerBound, hdr.lowerBound)
        XCTAssertTrue(prompt.contains("不能自行替换交付格式"))
    }

    func testDeliveryUsesOriginalRequestAndRejectsConflictingFlashPlan() throws {
        let standard = try job()
        let dolby = try job(extra: ["finishing_intent": ["film_type": "旅行纪实", "evidence_cuts": [1],
            "creative_direction": "自然光", "delivery": "dolby_vision"]])
        for (request, delivery) in [
            ("旅行45秒", OneSentenceDelivery.sdr),
            ("杜比视界45秒旅行短片", .dolbyVision),
            ("旅行45秒，导出 DolbyVision", .dolbyVision),
            ("用杜比视界素材输出 SDR", .sdr),
            ("之前说做杜比视界，最后改成SDR", .sdr),
            ("参考杜比视界的高光做45秒", .sdr),
            ("用 Dolby Vision 参考视频，导出杜比视界", .dolbyVision),
            ("不要导出杜比视界", .sdr),
            ("Export without Dolby Vision", .sdr),
        ] {
            let value = draft(request)
            let matching = delivery == .sdr ? standard : dolby
            let conflicting = delivery == .sdr ? dolby : standard
            var session = OneSentenceProductionSession(draft: value, state: value.proposedState)
            session.preparedPlan = .init(path: matching.planPath, sha256: matching.planSHA256)
            XCTAssertEqual(session.delivery, delivery, request)
            XCTAssertFalse(session.bindNewJob([conflicting], selected: conflicting), request)
            XCTAssertFalse(session.claimConnection(job: conflicting), request)
            XCTAssertTrue(session.bindNewJob([matching], selected: matching), request)
            XCTAssertTrue(session.claimConnection(job: matching), request)
        }
    }

    func testOnlyUniqueNewCanonicalJobCanBindAndConnectionIsOnceOnly() throws {
        let value = draft()
        var session = OneSentenceProductionSession(draft: value, state: value.proposedState)
        let new = try job(), other = try job("other")
        session.preparedPlan = .init(path: new.planPath, sha256: new.planSHA256)
        XCTAssertFalse(session.bindNewJob([new, other], selected: new))
        XCTAssertFalse(session.bindNewJob([new], selected: other))
        session.preparedPlan = .init(path: new.planPath, sha256: new.planSHA256)
        XCTAssertTrue(session.bindNewJob([new], selected: new))
        XCTAssertFalse(session.claimConnection(job: other))
        XCTAssertTrue(session.claimConnection(job: new))
        XCTAssertFalse(session.claimConnection(job: new))
        let changed = try job(extra: ["plan_sha256": String(repeating: "b", count: 64)])
        XCTAssertFalse(session.bindNewJob([changed], selected: changed))
        XCTAssertNil(session.nextPrompt(for: changed))
        var disabled = value; disabled.automaticallyConnect = false
        var denied = OneSentenceProductionSession(draft: disabled, state: disabled.proposedState)
        denied.preparedPlan = .init(path: new.planPath, sha256: new.planSHA256)
        XCTAssertTrue(denied.bindNewJob([new], selected: new))
        XCTAssertFalse(denied.claimConnection(job: new))
    }

    func testSelectedModelHandsCapturedSDRFramesToItsWorkbenchOnce() throws {
        let value = draft()
        let profile = try ProductionModelProfile(name: "Studio", baseURL: "https://studio.example.test/anthropic",
                                                 model: "studio-vision")
        let binding = try JSONSerialization.jsonObject(with: JSONEncoder().encode(profile.binding))
        let headers: [String: Any] = ["resolve_backend": ResolveConnection.officialBackend, "production_model": binding]
        let ready = try job(extra: headers)
        var session = OneSentenceProductionSession(draft: value, state: value.proposedState, productionModel: profile.binding)
        session.preparedPlan = .init(path: ready.planPath, sha256: ready.planSHA256)
        let withoutProvider = try job(extra: ["resolve_backend": ResolveConnection.officialBackend])
        XCTAssertFalse(session.bindNewJob([withoutProvider], selected: withoutProvider))
        XCTAssertTrue(session.bindNewJob([ready], selected: ready))
        let captured = try job(extra: headers.merging([
            "status": "assembled_pending_audio_render", "frame_capture_receipt": "/frames.json",
            "picture_frames": (1...3).map { ["path": "/frame-\($0).png", "cut_index": 1, "record_frame": $0] },
        ]) { _, new in new })
        XCTAssertEqual(captured.pictureModelID, "studio-vision")
        XCTAssertEqual(OpenMontageContinuationStep.next(job: captured, readback: .ready,
            nativePending: false, approvedCapture: nil, alwaysAllowFlash: true), .checkWithFlash)
        XCTAssertNil(session.nextPrompt(for: captured))
        XCTAssertTrue(session.claimProductionWorkbench(for: captured))
        XCTAssertFalse(session.claimProductionWorkbench(for: captured))
    }

    func testHDRWorkbenchHandoffRequiresAReviewedFreshPlanAndClaimsItOnce() throws {
        let value = draft("用所选素材做一条 45 秒杜比视界短片")
        let intent: [String: Any] = ["film_type": "旅行纪实", "evidence_cuts": [1],
            "creative_direction": "自然光", "delivery": "dolby_vision"]
        let headers: [String: Any] = ["resolve_backend": ResolveConnection.officialBackend, "finishing_intent": intent]
        let ready = try job(extra: headers)
        var session = OneSentenceProductionSession(draft: value, state: value.proposedState)
        session.preparedPlan = .init(path: ready.planPath, sha256: ready.planSHA256)
        XCTAssertTrue(session.bindNewJob([ready], selected: ready))
        let assembled = headers.merging(["status": "assembled_pending_audio_render"]) { _, new in new }
        let pending = try job(extra: assembled)
        XCTAssertEqual(OpenMontageProductionFlow(job: pending).action, .capturePicture)
        XCTAssertFalse(session.claimProductionWorkbench(for: pending))
        let reviewed = assembled.merging(["picture_check_status": "verified_existing"]) { _, new in new }
        let stale = try job(extra: reviewed.merging(["plan_sha256": String(repeating: "b", count: 64)]) { _, new in new })
        XCTAssertFalse(session.claimProductionWorkbench(for: stale))
        let blocked = try job(extra: reviewed.merging(["source_color_execution_status": "failed_requires_inspection"]) { _, new in new })
        XCTAssertFalse(session.claimProductionWorkbench(for: blocked))
        let accepted = try job(extra: reviewed)
        XCTAssertEqual(OpenMontageProductionFlow(job: accepted).action, .inspectHDRInputs)
        XCTAssertNil(session.nextPrompt(for: accepted))
        XCTAssertTrue(session.claimProductionWorkbench(for: accepted))
        XCTAssertFalse(session.claimProductionWorkbench(for: accepted))
    }

    func testCompletedIdleConnectionHandoffRequiresFreshPlanAndExactAcceptedPriorTask() throws {
        let new = try job("new")
        let prior = try job("old", extra: ["status": "assembled_pending_audio_render", "final_status": "completed"])
        var raw: [String: Any] = ["format": "montage-internal-connection-1", "workspace": "/tmp/one-sentence",
            "state": "verified", "message": "", "can_prepare": false, "can_verify": true,
            "can_install": false, "can_cancel": false, "unresolved_count": 0, "request_count": 0,
            "plan_path": prior.planPath, "session_id": "old-session"]
        func status(_ changes: [String: Any] = [:]) throws -> InternalResolveConnection {
            var value = raw; value.merge(changes) { _, new in new }
            return try JSONDecoder().decode(InternalResolveConnection.self,
                from: JSONSerialization.data(withJSONObject: value))
        }
        XCTAssertTrue(OneSentenceProductionSession.canFinishCompletedConnection(try status(), newJob: new, priorJob: prior))
        for change in [["state": "busy"], ["state": "code_changed"], ["unresolved_count": 1],
                       ["can_verify": false], ["plan_path": new.planPath],
                       ["recovery_scope": "independent_fresh_task"]] as [[String: Any]] {
            XCTAssertFalse(OneSentenceProductionSession.canFinishCompletedConnection(try status(change),
                newJob: new, priorJob: prior))
        }
        XCTAssertFalse(OneSentenceProductionSession.canFinishCompletedConnection(try status(), newJob: prior, priorJob: prior))
        let unaccepted = try job("old", extra: ["final_status": "rendered_pending_review"])
        XCTAssertFalse(OneSentenceProductionSession.canFinishCompletedConnection(try status(), newJob: new, priorJob: unaccepted))
        raw["plan_path"] = new.planPath
        XCTAssertFalse(OneSentenceProductionSession.canFinishCompletedConnection(try status(), newJob: new, priorJob: prior))
    }

    func testProgressIsAtMostOnceAndUnknownResultsNeverAdvance() throws {
        let value = draft(), new = try job()
        var session = OneSentenceProductionSession(draft: value, state: value.proposedState)
        session.preparedPlan = .init(path: new.planPath, sha256: new.planSHA256)
        XCTAssertTrue(session.bindNewJob([new], selected: new))
        XCTAssertNotNil(session.nextPrompt(for: new))
        XCTAssertNil(session.nextPrompt(for: new))
        for status in ["execution_started", "failed", "outcome_unknown", "failed_requires_inspection"] {
            XCTAssertNil(session.nextPrompt(for: try job(extra: ["status": status])), status)
        }
        let assembled = try job(extra: ["status": "assembled_pending_audio_render"])
        XCTAssertNotNil(session.nextPrompt(for: assembled))
        XCTAssertNil(session.nextPrompt(for: assembled))
        let accepted = try job(extra: ["status": "assembled_pending_audio_render", "picture_check_status": "verified_existing"])
        XCTAssertNotNil(session.nextPrompt(for: accepted))
        XCTAssertNil(session.nextPrompt(for: accepted))
    }

    func testColorAttemptStopsAutomaticProgressWithoutConsumingNextStage() throws {
        let value = draft()
        let accepted = try job(extra: ["status": "assembled_pending_audio_render",
            "picture_check_status": "verified_existing"])
        var session = OneSentenceProductionSession(draft: value, state: value.proposedState)
        session.preparedPlan = .init(path: accepted.planPath, sha256: accepted.planSHA256)
        XCTAssertTrue(session.bindNewJob([try job()], selected: try job()))
        for status in ["started", "failed_requires_inspection"] {
            let blocked = try job(extra: ["status": "assembled_pending_audio_render",
                "picture_check_status": "verified_existing", "source_color_execution_status": status])
            XCTAssertTrue(blocked.canRenderPreview)
            XCTAssertNil(session.nextPrompt(for: blocked))
            XCTAssertTrue(session.promptedStages.isEmpty)
            XCTAssertFalse(session.waitingForInput)
        }
        XCTAssertNotNil(session.nextPrompt(for: accepted))
        XCTAssertNil(session.nextPrompt(for: accepted))
    }

    func testOfficialInitialConnectionRequiresFreshExactTaskAndClearAcceptedCapabilities() throws {
        let config = configuration()
        let fresh = try job(extra: ["resolve_backend": ResolveConnection.officialBackend])
        func status(_ change: [String: Any] = [:]) throws -> ResolveConnection {
            var data: [String: Any] = ["format": "montage-resolve-connection-1",
                "workspace": MontageWorkspaceDiscovery.canonicalPath(config.workspaceRoot),
                "backend": ResolveConnection.officialBackend, "state": "not_running", "message": "not running",
                "read_verified": false, "write_ready": false, "write_capabilities": [],
                "native_write_pending": false, "production_commands": ["execute_openmontage_edit"],
                "plan_path": fresh.planPath, "plan_sha256": fresh.planSHA256]
            data.merge(change) { _, new in new }
            return try JSONDecoder().decode(ResolveConnection.self, from: JSONSerialization.data(withJSONObject: data))
        }
        XCTAssertTrue(OneSentenceProductionSession.canStartOfficialInitialConnection(try status(), configuration: config, job: fresh))
        XCTAssertFalse(OneSentenceProductionSession.canStartOfficialInitialConnection(nil, configuration: config, job: fresh))
        for change in [["native_write_pending": true], ["native_write_pending": NSNull()],
                       ["production_commands": []], ["production_commands": NSNull()],
                       ["state": "connected", "read_verified": true], ["plan_sha256": "changed"],
                       ["plan_path": fresh.planPath + ".other"], ["write_ready": true]] as [[String: Any]] {
            XCTAssertFalse(OneSentenceProductionSession.canStartOfficialInitialConnection(try status(change), configuration: config, job: fresh), "\(change)")
        }
        XCTAssertFalse(OneSentenceProductionSession.canStartOfficialInitialConnection(try status(), configuration: config, job: try job()))
        let completed = try job(extra: ["resolve_backend": ResolveConnection.officialBackend, "status": "assembled_pending_audio_render"])
        XCTAssertFalse(OneSentenceProductionSession.canStartOfficialInitialConnection(try status(), configuration: config, job: completed))
    }

    func testInitialConnectionUsesFreshTaskAfterRetirementWithoutReplayingOldPlan() throws {
        let fresh = try job()
        func status(_ change: [String: Any] = [:]) throws -> InternalResolveConnection {
            var data: [String: Any] = ["format": "montage-internal-connection-1", "workspace": "/tmp/one-sentence",
                "state": "verified", "message": "retired", "can_prepare": true, "can_verify": false,
                "can_install": false, "can_cancel": false, "request_count": 1, "unresolved_count": 0,
                "plan_path": "/tmp/one-sentence/old.json", "recovery_scope": "independent_fresh_task"]
            data.merge(change) { _, new in new }
            return try JSONDecoder().decode(InternalResolveConnection.self, from: JSONSerialization.data(withJSONObject: data))
        }
        XCTAssertTrue(OneSentenceProductionSession.canStartInitialConnection(try status(), job: fresh))
        for change in [["plan_path": fresh.planPath], ["unresolved_count": 1], ["can_prepare": false],
                       ["recovery_scope": "unknown"], ["state": "busy"]] as [[String: Any]] {
            XCTAssertFalse(OneSentenceProductionSession.canStartInitialConnection(try status(change), job: fresh))
        }
        XCTAssertTrue(OneSentenceProductionSession.canStartInitialConnection(
            try status(["state": "stopped", "recovery_scope": NSNull()]), job: fresh))
        XCTAssertFalse(OneSentenceProductionSession.canStartInitialConnection(
            try status(["state": "waiting_start"]), job: fresh))
        XCTAssertTrue(OneSentenceProductionSession.canStartInitialConnection(
            try status(["state": "waiting_start", "plan_path": fresh.planPath]), job: fresh))
        let assembled = try job(extra: ["status": "assembled_pending_audio_render"])
        XCTAssertFalse(OneSentenceProductionSession.canStartInitialConnection(try status(), job: assembled))
    }

    func testInitialTurnToolAttemptCannotBeRepeatedEvenWhenChatCompletes() throws {
        let value = draft(), new = try job()
        var session = OneSentenceProductionSession(draft: value, state: value.proposedState)
        session.preparedPlan = .init(path: new.planPath, sha256: new.planSHA256)
        XCTAssertTrue(session.bindNewJob([new], selected: new))
        session.noteToolAttempts([.init(id: "tool", name: "mcp__montage-engine__montage_execute_openmontage_edit",
            detail: "", state: .failed)], jobID: new.id)
        XCTAssertNil(session.nextPrompt(for: new))
    }

    func testFailedCapturePromptsIndependentMetadataContinuationWithoutConsumingNewCaptureStage() throws {
        let value=draft()
        let prepared=try job()
        let failed=try job(extra:["status":"assembled_pending_audio_render","capture_continuation_state":"required"])
        var session=OneSentenceProductionSession(draft:value,state:value.proposedState)
        session.preparedPlan = .init(path:prepared.planPath,sha256:prepared.planSHA256)
        XCTAssertTrue(session.bindNewJob([prepared],selected:prepared))
        XCTAssertTrue(session.nextPrompt(for:failed)?.contains("montage_create_openmontage_capture_continuation") == true)
        XCTAssertNil(session.nextPrompt(for:failed))
        session.noteToolAttempts([.init(id:"metadata",name:"mcp__montage-engine__montage_create_openmontage_capture_continuation",
            detail:"",state:.failed)],jobID:failed.id)
        let assembled=try job(extra:["status":"assembled_pending_audio_render"])
        XCTAssertNotNil(session.nextPrompt(for:assembled))
    }

    func testCanonicalChildRequiresPublishedParentRelationshipAndIndependentReview() throws {
        let value = draft(), new = try job(), child = try job("child", extra: ["status": "assembled_pending_audio_render"])
        var session = OneSentenceProductionSession(draft: value, state: value.proposedState)
        session.preparedPlan = .init(path: new.planPath, sha256: new.planSHA256)
        XCTAssertTrue(session.bindNewJob([new], selected: new))
        session.followCanonicalChild(parent: new, child: child)
        XCTAssertEqual(session.jobID, new.id)
        let parent = try job(extra: ["source_color_execution_status": "source_color_applied_pending_picture_review",
                                    "source_color_child_plan_path": child.planPath])
        let conflictingChild = try job("child", extra: ["finishing_intent": ["film_type": "旅行纪实",
            "evidence_cuts": [1], "creative_direction": "自然光", "delivery": "dolby_vision"]])
        session.followCanonicalChild(parent: parent, child: conflictingChild)
        XCTAssertEqual(session.jobID, new.id)
        session.followCanonicalChild(parent: parent, child: child)
        XCTAssertEqual(session.jobID, child.id)
        XCTAssertNotNil(session.nextPrompt(for: child)) // capture fresh evidence, never inherit root review
        XCTAssertNil(session.nextPrompt(for: child))
        XCTAssertFalse(session.claimConnection(job: child)) // no first-assembly launch on a color copy
    }

    private static func prepareEvent(_ job: OpenMontageJob) -> ClaudeSessionEvent {
        .toolFinished(.init(id: "prepare", name: "mcp__montage-engine__montage_prepare_openmontage_edit",
            detail: "", state: .succeeded,
            oneSentencePreparedPlan: .init(path: job.planPath, sha256: job.planSHA256)))
    }


    func testPreparedPlanRequiresExactSuccessfulEnvelopeAndTool() throws {
        let payload: [String: Any] = ["ok": true, "result": ["status": "assembly_plan_ready",
            "plan_path": "/tmp/plan.json", "plan_sha256": String(repeating: "a", count: 64)]]
        let text = String(data: try JSONSerialization.data(withJSONObject: payload, options: .withoutEscapingSlashes), encoding: .utf8)!
        let name = "mcp__montage-engine__montage_prepare_openmontage_edit"
        XCTAssertNotNil(OneSentencePreparedPlan.extract(from: text, toolName: name))
        XCTAssertNil(OneSentencePreparedPlan.extract(from: text, toolName: "tool"))
        XCTAssertNil(OneSentencePreparedPlan.extract(from: text.replacingOccurrences(of: "true", with: "false"), toolName: name))
        XCTAssertNil(OneSentencePreparedPlan.extract(from: text.replacingOccurrences(of: "/tmp/plan.json", with: "/tmp/../plan.json"), toolName: name))
        XCTAssertNil(OneSentencePreparedPlan.extract(from: "[{\"type\":\"text\",\"text\":\"hello\"}]", toolName: name))
    }

    func testPrepareIdentityComesOnlyFromActualSuccessfulToolResult() throws {
        let content = "{\"ok\":true,\"result\":{\"status\":\"assembly_plan_ready\",\"plan_path\":\"/tmp/plan.json\",\"plan_sha256\":\"" + String(repeating: "a", count: 64) + "\"}}"
        for (name, failed, expected) in [("mcp__montage-engine__montage_prepare_openmontage_edit", false, true),
                                         ("mcp__montage-engine__montage_prepare_openmontage_edit", true, false),
                                         ("other", false, false)] {
            var names = ["p": name]
            let line: [String: Any] = ["type": "user", "message": ["content": [["type": "tool_result",
                "tool_use_id": "p", "is_error": failed, "content": content]]]]
            let raw = String(data: try JSONSerialization.data(withJSONObject: line), encoding: .utf8)!
            guard case .event(.toolFinished(let activity)) = ClaudeNDJSONStreamParser.parseLine(raw, runningToolNames: &names) else {
                return XCTFail("Expected actual tool result")
            }
            XCTAssertEqual(activity.oneSentencePreparedPlan != nil, expected)
        }
    }

    @MainActor
    func testExplicitReferenceRequiresReferenceAndOwnFootageWithoutAutomaticLocalDiscovery() async throws {
        let (app, _, runner, root) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        app.orchestrationStore.updateMaterialSource(nil)
        var discoveryStarted = false
        await app.prepareOneSentenceProduction("剪一条 30 秒的短片", explicitlyUsesReference: true, sourceReader: {
            discoveryStarted = true
            return .database(path: root.path + "/library.sqlite", expectedSHA256: nil)
        })
        var intake = try XCTUnwrap(app.oneSentenceDraft)
        XCTAssertFalse(discoveryStarted)
        XCTAssertTrue(intake.needsReference)
        XCTAssertEqual(intake.proposedState.mode, .hybrid)
        XCTAssertTrue(intake.issues.contains { $0.contains("参考") })
        XCTAssertTrue(intake.issues.contains { $0.contains("素材") })
        intake.referenceVideoPath = root.path + "/reference.mp4"
        intake.source = .database(path: root.path + "/library.sqlite", expectedSHA256: nil)
        XCTAssertTrue(intake.issues.isEmpty)
        XCTAssertTrue(runner.prompts.isEmpty)
    }

    @MainActor
    func testFreshReadbackIncludesPreviouslyUncachedForeignPlan() async throws {
        let (app, _, _, root) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        await app.refreshOpenMontageJobs()
        let foreign = try job("foreign", root: root.path)
        try JSONEncoder().encode([foreign]).write(to: root.appendingPathComponent("jobs.json"))
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertEqual(app.oneSentenceDraft?.existingJobIDs, [foreign.id])
    }

    @MainActor
    func testForeignPlanWithoutPrepareReceiptNeverContinues() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let foreign = try job("foreign", root: root.path)
        runner.action = { _ in
            try JSONEncoder().encode([foreign]).write(to: root.appendingPathComponent("jobs.json"))
            return [.completed]
        }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 1)
    }

    @MainActor
    func testUnsentDraftPausesAutomaticContinuationAndUserAnswerKeepsSession() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let ready = try job(root: root.path)
        runner.action = { count in
            if count == 1 {
                try JSONEncoder().encode([ready]).write(to: root.appendingPathComponent("jobs.json"))
                chat.composerDraft = "我还在输入"
                return [Self.prepareEvent(ready), .completed]
            }
            return [.textDelta("请提供配乐"), .completed]
        }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(chat.composerDraft, "我还在输入")
        XCTAssertEqual(runner.prompts.count, 1)
        XCTAssertTrue(app.continueOneSentenceWithAnswer("使用本地曲目", chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts[1], "使用本地曲目")
        XCTAssertTrue(app.continueOneSentenceWithAnswer("补充路径", chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 3)
    }

    @MainActor
    func testMusicQuestionCanReceiveNaturalReplyButAttemptedWriteCannotReplay() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let ready = try job(root: root.path)
        let accepted = try job(root: root.path, extra: ["status": "assembled_pending_audio_render",
            "picture_check_status": "verified_existing"])
        runner.action = { count in
            if count == 1 {
                try JSONEncoder().encode([ready]).write(to: root.appendingPathComponent("jobs.json"))
                return [Self.prepareEvent(ready), .completed]
            }
            if count == 2 { try JSONEncoder().encode([accepted]).write(to: root.appendingPathComponent("jobs.json")) }
            if count == 4 {
                return [.toolFinished(.init(id: "music-write", name: "mcp__montage-engine__montage_prepare_openmontage_music",
                    detail: "attempted", state: .succeeded)), .completed]
            }
            return [.textDelta("请提供已授权的本地配乐路径"), .completed]
        }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 3)
        XCTAssertTrue(app.continueOneSentenceWithAnswer("使用本地已授权曲目", chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 4)
        XCTAssertFalse(app.continueOneSentenceWithAnswer("再试一次", chat: chat))
        app.resumeOneSentenceAfterReview(chat: chat)
        XCTAssertEqual(runner.prompts.count, 4)
    }

    func testForeignOrMissingPrepareIdentityCannotBindCanonicalJob() throws {
        let value = draft(), candidate = try job()
        for receipt in [nil, OneSentencePreparedPlan(path: "/tmp/foreign.json", sha256: candidate.planSHA256),
                        OneSentencePreparedPlan(path: candidate.planPath, sha256: String(repeating: "b", count: 64))] {
            var session = OneSentenceProductionSession(draft: value, state: value.proposedState)
            session.preparedPlan = receipt
            XCTAssertFalse(session.bindNewJob([candidate], selected: candidate))
        }
    }

    @MainActor
    func testMultiplePrepareReceiptsStopBeforeAutomaticExecution() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let ready = try job(root: root.path)
        runner.action = { _ in
            try JSONEncoder().encode([ready]).write(to: root.appendingPathComponent("jobs.json"))
            let duplicate = ClaudeSessionEvent.toolFinished(ClaudeToolActivity(id: "prepare-2",
                name: "mcp__montage-engine__montage_prepare_openmontage_edit", detail: "", state: .succeeded,
                oneSentencePreparedPlan: .init(path: ready.planPath, sha256: ready.planSHA256)))
            return [Self.prepareEvent(ready), duplicate, .completed]
        }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 1)
        XCTAssertTrue(app.oneSentenceNotice?.contains("准备回执") == true)
    }

    @MainActor
    func testOneSentenceHDRDelegatesToTheWorkbenchWithoutASecondPlanningPrompt() async throws {
        let (app, chat, runner, root) = try fixture(allowHDRInspect: true)
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let intent: [String: Any] = ["film_type": "旅行纪实", "evidence_cuts": [1],
            "creative_direction": "自然光", "delivery": "dolby_vision"]
        let headers: [String: Any] = ["resolve_backend": ResolveConnection.officialBackend, "finishing_intent": intent]
        let ready = try job(root: root.path, extra: headers)
        let reviewed = try job(root: root.path, extra: headers.merging([
            "status": "assembled_pending_audio_render", "picture_check_status": "verified_existing"
        ]) { _, new in new })
        runner.action = { step in
            switch step {
            case 1:
                try JSONEncoder().encode([ready]).write(to: root.appendingPathComponent("jobs.json"))
                return [Self.prepareEvent(ready), .completed]
            case 2:
                try JSONEncoder().encode([reviewed]).write(to: root.appendingPathComponent("jobs.json"))
                return [.completed]
            default:
                XCTFail("Unexpected chat prompt after the HDR handoff")
                return [.completed]
            }
        }
        await app.prepareOneSentenceProduction("45 秒旅行片，导出杜比视界")
        var value = try XCTUnwrap(app.oneSentenceDraft)
        value.automaticallyConnect = false
        XCTAssertTrue(app.startOneSentenceProduction(value, chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 2)
        let commands = try String(contentsOf: root.appendingPathComponent("commands.log"), encoding: .utf8)
        XCTAssertEqual(commands.split(separator: "\n").filter { $0 == "inspect_openmontage_source_color" }.count, 1)
        let receipt = URL(fileURLWithPath: try XCTUnwrap(app.currentOpenMontageJob?.sourceColorReceiptPath))
        XCTAssertEqual(receipt.lastPathComponent, "inspection.json")
        XCTAssertEqual(receipt.deletingLastPathComponent().lastPathComponent, root.lastPathComponent)
    }

    private final class Runner: ClaudeSessionRunning {
        var prompts: [String] = []
        var contexts: [String] = []
        var action: ((Int) throws -> [ClaudeSessionEvent])?
        func start(prompt: String, montageContextJSON: String, resumeSessionID: String?) throws -> ClaudeRunHandle {
            prompts.append(prompt); contexts.append(montageContextJSON)
            let events = try action?(prompts.count) ?? [.textDelta("等待明确缺项"), .completed]
            let (stream, continuation) = AsyncThrowingStream<ClaudeSessionEvent, Error>.makeStream()
            for event in events { continuation.yield(event) }
            continuation.finish()
            return ClaudeRunHandle(events: stream, cancel: {})
        }
    }

    @MainActor
    private func fixture(allowHDRInspect: Bool = false) throws -> (AppModel, ClaudeChatModel, Runner, URL) {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("one-sentence-tests-\(UUID())")
        try FileManager.default.createDirectory(at: root.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        let bridge = """
        import json, pathlib, sys
        root = pathlib.Path(__file__).resolve().parent.parent
        for line in sys.stdin:
            r = json.loads(line)
            with (root / 'commands.log').open('a') as f: f.write(r['command'] + '\\n')
            if r['command'] == 'inspect_openmontage_source_color' and \(allowHDRInspect ? "True" : "False"):
                jobs = json.loads((root/'jobs.json').read_text())
                assert len(jobs) == 1 and jobs[0]['plan_path'] == r['params']['plan_path']
                assert jobs[0]['plan_sha256'] == r['params']['plan_sha256']
                assert jobs[0]['picture_check_status'] == 'verified_existing'
                jobs[0]['source_color_receipt_path'] = str(root/'inspection.json')
                (root/'jobs.json').write_text(json.dumps(jobs))
                result = {'status':'inspected'}
            elif r['command'] == 'list_openmontage_jobs':
                result = {'jobs':json.loads((root/'jobs.json').read_text())}
                if \(allowHDRInspect ? "True" : "False"): result['native_write_pending'] = False
            else:
                raise RuntimeError('Unexpected operation')
            print(json.dumps({'id':r.get('id'), 'ok':True, 'result':result}), flush=True)
        """
        try bridge.write(to: root.appendingPathComponent("scripts/macos_app_bridge.py"), atomically: true, encoding: .utf8)
        try "[]".write(to: root.appendingPathComponent("jobs.json"), atomically: true, encoding: .utf8)
        let defaults = try XCTUnwrap(UserDefaults(suiteName: "one-sentence-tests-\(UUID())"))
        defaults.set(root.path, forKey: "montage.workspaceRoot")
        defaults.set("/usr/bin/python3", forKey: "montage.pythonExecutable")
        let store = MontageOrchestrationStore(state: state(root.path))
        let app = AppModel(store: store, defaults: defaults)
        let runner = Runner()
        let chat = ClaudeChatModel(runnerProvider: { runner }, contextProvider: { app.chatContextSnapshot },
            conversationContextProvider: { app.chatConversationContext }, intakeStore: store)
        chat.bindComposer(to: root.path)
        return (app, chat, runner, root)
    }

    @MainActor
    private func waitUntilStopped(_ app: AppModel) async throws {
        let deadline = Date().addingTimeInterval(5)
        while app.isRunningOneSentence, Date() < deadline { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertFalse(app.isRunningOneSentence)
    }

    @MainActor
    func testPreparingAndCancellingCardNeverSendsOrMutatesIntake() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let original = app.orchestrationStore.state
        chat.composerDraft = "制作45秒旅行"
        await app.prepareOneSentenceProduction(chat.composerDraft)
        XCTAssertNotNil(app.oneSentenceDraft)
        XCTAssertEqual(app.orchestrationStore.state, original)
        XCTAssertTrue(runner.prompts.isEmpty)
        app.oneSentenceDraft = nil
        XCTAssertEqual(chat.composerDraft, "制作45秒旅行")
        let commands = try String(contentsOf: root.appendingPathComponent("commands.log"))
        XCTAssertEqual(commands.split(separator: "\n"), ["list_openmontage_jobs"])
    }

    @MainActor
    func testOneConfirmationFillsRealContextSendsOnceAndRejectsDoubleClick() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        await app.prepareOneSentenceProduction("旅行四十五秒")
        let value = try XCTUnwrap(app.oneSentenceDraft)
        XCTAssertTrue(app.startOneSentenceProduction(value, chat: chat))
        XCTAssertFalse(app.startOneSentenceProduction(value, chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 1)
        XCTAssertEqual(app.orchestrationStore.state.targetDurationSeconds, 45)
        XCTAssertEqual(app.orchestrationStore.state.idea, "旅行四十五秒")
        XCTAssertNil(app.orchestrationStore.state.runProjection)
        XCTAssertTrue(try XCTUnwrap(runner.contexts.first).contains("45"))
        XCTAssertNil(app.oneSentenceDraft)
        XCTAssertTrue(app.oneSentenceNotice?.contains("直接补充回答") == true)
    }

    @MainActor
    func testPreplanClarificationAndReadOnlyDiscoveryContinueOriginalConfirmedRequest() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let ready = try job(root: root.path)
        runner.action = { count in
            if count == 1 {
                return [.toolFinished(.init(id: "guidance", name: "mcp__montage-engine__montage_read_openmontage_guidance",
                    detail: "read", state: .succeeded)), .textDelta("更喜欢什么情绪？"), .completed]
            }
            if count == 2 { return [.textDelta("希望保留哪些生活细节？"), .completed] }
            if count == 3 {
                try JSONEncoder().encode([ready]).write(to: root.appendingPathComponent("jobs.json"))
                return [Self.prepareEvent(ready), .completed]
            }
            return [.textDelta("等待执行批准"), .completed]
        }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 1)
        XCTAssertTrue(app.continueOneSentenceWithAnswer("宁静温暖", chat: chat))
        XCTAssertFalse(app.continueOneSentenceWithAnswer("重复发送", chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 2)
        XCTAssertTrue(app.continueOneSentenceWithAnswer("雪街行人", chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 4)
        XCTAssertEqual(runner.prompts[1], "宁静温暖")
        XCTAssertEqual(runner.prompts[2], "雪街行人")
        XCTAssertEqual(app.orchestrationStore.state.idea, "旅行45秒")
        XCTAssertEqual(app.orchestrationStore.state.targetDurationSeconds, 45)
        XCTAssertEqual(app.currentOpenMontageJob?.id, ready.id)
        XCTAssertNil(app.oneSentenceDraft)
    }

    @MainActor
    func testPreplanUnknownToolOrAttemptedWriteCannotBecomeClarificationWait() async throws {
        for name in ["Read", "mcp__montage-engine__montage_unknown", "mcp__montage-engine__montage_prepare_openmontage_edit",
                     "mcp__montage-engine__montage_inspect_openmontage_source_color"] {
            let (app, chat, runner, root) = try fixture()
            defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
            runner.action = { _ in [.toolFinished(.init(id: "not-no-write", name: name, detail: "", state: .succeeded)),
                                    .textDelta("请补充？"), .completed] }
            await app.prepareOneSentenceProduction("旅行45秒")
            XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
            try await waitUntilStopped(app)
            XCTAssertFalse(app.continueOneSentenceWithAnswer("继续", chat: chat), name)
            XCTAssertEqual(runner.prompts.count, 1)
        }
    }

    @MainActor
    func testPreplanEarlierCompletedDiscoveryCannotBeRewrittenAcrossAnswers() async throws {
        for newName in ["mcp__montage-engine__montage_read_openmontage_guidance",
                        "mcp__montage-engine__montage_list_music_library"] {
            let (app, chat, runner, root) = try fixture()
            defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
            runner.action = { count in
                [.toolFinished(.init(id: "frozen-read", name: count == 1
                    ? "mcp__montage-engine__montage_read_openmontage_guidance" : newName,
                    detail: count == 1 ? "original read" : "rewritten read", state: .succeeded)),
                 .textDelta("请补充"), .completed]
            }
            await app.prepareOneSentenceProduction("旅行45秒")
            XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
            try await waitUntilStopped(app)
            XCTAssertTrue(app.continueOneSentenceWithAnswer("温暖", chat: chat))
            try await waitUntilStopped(app)
            XCTAssertFalse(app.continueOneSentenceWithAnswer("再补充", chat: chat))
            XCTAssertEqual(runner.prompts.count, 2)
        }
    }

    @MainActor
    func testPreplanSameSelectedIDWithChangedPlanSHARejectsAnswer() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let old = try job("old", root: root.path)
        try JSONEncoder().encode([old]).write(to: root.appendingPathComponent("jobs.json"))
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        let changed = try job("old", root: root.path, extra: ["plan_sha256": String(repeating: "b", count: 64)])
        try JSONEncoder().encode([changed]).write(to: root.appendingPathComponent("jobs.json"))
        await app.refreshOpenMontageJobs()
        XCTAssertFalse(app.continueOneSentenceWithAnswer("温暖", chat: chat))
        XCTAssertEqual(runner.prompts.count, 1)
    }

    @MainActor
    func testPreplanCancelAndExplicitNewProductionCannotConsumeOldAnswer() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        app.cancelOneSentenceProduction()
        XCTAssertFalse(app.continueOneSentenceWithAnswer("温暖", chat: chat))
        await app.prepareOneSentenceProduction("另做30秒雪景")
        XCTAssertEqual(app.oneSentenceDraft?.request, "另做30秒雪景")
        XCTAssertFalse(app.continueOneSentenceWithAnswer("旧回答", chat: chat))
        XCTAssertEqual(runner.prompts.count, 1)
    }

    @MainActor
    func testPreplanIntakeChangeAndRestoreCannotResumeOldAnswer() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        app.orchestrationStore.updateTargetDuration(60)
        app.orchestrationStore.updateTargetDuration(45)
        XCTAssertFalse(app.continueOneSentenceWithAnswer("温暖", chat: chat))
        XCTAssertEqual(runner.prompts.count, 1)
    }

    @MainActor
    func testPreplanSelectionChangeAndRestoreCannotResumeOldAnswer() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let first = try job("first", root: root.path), second = try job("second", root: root.path)
        try JSONEncoder().encode([first, second]).write(to: root.appendingPathComponent("jobs.json"))
        await app.refreshOpenMontageJobs()
        app.openMontageWorkbenchSelection.select(first.id, in: app.openMontageJobs)
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        app.openMontageWorkbenchSelection.select(second.id, in: app.openMontageJobs)
        app.openMontageWorkbenchSelection.select(first.id, in: app.openMontageJobs)
        XCTAssertFalse(app.continueOneSentenceWithAnswer("温暖", chat: chat))
        XCTAssertEqual(runner.prompts.count, 1)
    }

    @MainActor
    func testPreplanSelectionChangeAndRestoreDuringModelTurnCannotWait() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let first = try job("first", root: root.path), second = try job("second", root: root.path)
        try JSONEncoder().encode([first, second]).write(to: root.appendingPathComponent("jobs.json"))
        await app.refreshOpenMontageJobs()
        app.openMontageWorkbenchSelection.select(first.id, in: app.openMontageJobs)
        runner.action = { _ in
            app.openMontageWorkbenchSelection.select(second.id, in: app.openMontageJobs)
            app.openMontageWorkbenchSelection.select(first.id, in: app.openMontageJobs)
            return [.textDelta("请补充"), .completed]
        }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        XCTAssertFalse(app.continueOneSentenceWithAnswer("温暖", chat: chat))
        XCTAssertEqual(runner.prompts.count, 1)
    }

    @MainActor
    func testSourceDiscoveryCannotPublishCardAfterIntakeChangeAndRestore() async throws {
        let (app, _, runner, root) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = try XCTUnwrap(app.orchestrationStore.state.materialSource)
        app.orchestrationStore.updateMaterialSource(nil)
        let duration = app.orchestrationStore.state.targetDurationSeconds
        await app.prepareOneSentenceProduction("旅行45秒", sourceReader: {
            app.orchestrationStore.updateTargetDuration(60)
            app.orchestrationStore.updateTargetDuration(duration)
            return source
        })
        XCTAssertNil(app.oneSentenceDraft)
        XCTAssertTrue(runner.prompts.isEmpty)
    }

    @MainActor
    func testLateSourceDiscoveryCannotCrossWorkspaceAndMissingSourceIsOneCard() async throws {
        let (app, _, _, root) = try fixture()
        defer { try? FileManager.default.removeItem(at: root) }
        app.orchestrationStore.updateMaterialSource(nil)
        await app.prepareOneSentenceProduction("旅行45秒", sourceReader: {
            throw OpenMontageConfigurationError.message("索引缺失")
        })
        XCTAssertTrue(try XCTUnwrap(app.oneSentenceDraft).issues.contains { $0.contains("素材") })
        XCTAssertTrue(app.oneSentenceDraft?.discoveryNotice?.contains("索引缺失") == true)
        app.oneSentenceDraft = nil
        await app.prepareOneSentenceProduction("旅行45秒", sourceReader: {
            app.updateConfiguration(workspaceRoot: root.path + "/other", pythonExecutable: "/usr/bin/python3", runRoot: root.path + "/other/runs")
            return .database(path: root.path + "/old.sqlite", expectedSHA256: nil)
        })
        XCTAssertNil(app.oneSentenceDraft)
        XCTAssertNil(app.orchestrationStore.state.materialSource)
    }

    @MainActor
    func testChangingIntakeAfterConfirmBeforeTaskRunsPreventsSend() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        app.orchestrationStore.updateMaterialSource(.inventory(path: root.path + "/other.json"))
        try await waitUntilStopped(app)
        XCTAssertTrue(runner.prompts.isEmpty)
        XCTAssertTrue(app.oneSentenceNotice?.contains("范围或所选任务已变化") == true)
    }

    @MainActor
    func testToolFailureThenNormalCompletionReadsBackWithoutAutomaticRetry() async throws {
        for toolState in [ClaudeToolActivityState.failed, .interrupted] {
            let (app, chat, runner, root) = try fixture()
            defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
            runner.action = { _ in
                [.toolFinished(.init(id: "bad", name: "mcp__montage-engine__montage_inspect_openmontage_picture",
                    detail: "unknown", state: toolState)), .textDelta("工具未完成"), .completed]
            }
            await app.prepareOneSentenceProduction("旅行45秒")
            XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
            try await waitUntilStopped(app)
            XCTAssertEqual(runner.prompts.count, 1)
            XCTAssertTrue(app.oneSentenceNotice?.contains("自动衔接停止") == true)
            XCTAssertEqual(try String(contentsOf: root.appendingPathComponent("commands.log"))
                .split(separator: "\n").count, 2)
        }
    }

    @MainActor
    func testCanonicalPlanAutomaticallyContinuesAndUnchangedStageNeverResends() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let ready = try job(root: root.path)
        runner.action = { count in
            if count == 1 { try JSONEncoder().encode([ready]).write(to: root.appendingPathComponent("jobs.json")) }
            return (count == 1 ? [Self.prepareEvent(ready)] : []) + [.textDelta("已生成计划"), .completed]
        }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 2)
        XCTAssertTrue(try XCTUnwrap(runner.prompts.last).contains("申请执行批准"))
        XCTAssertEqual(app.currentOpenMontageJob?.id, ready.id)
        XCTAssertEqual(app.currentOpenMontageJob?.status, "assembly_plan_ready")
        XCTAssertFalse(app.oneSentenceNotice?.contains("已完成成片") == true)
    }

    @MainActor
    func testReviewReadbackWhileBusyResumesExactlyOnceWhenIdle() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let ready = try job(root: root.path)
        let frames = (1...3).map { ["path": root.path + "/frame\($0).png", "cut_index": 1, "record_frame": $0] as [String: Any] }
        let review = try job(root: root.path, extra: ["status": "assembled_pending_audio_render",
            "frame_capture_receipt": root.path + "/capture.json", "picture_frames": frames])
        XCTAssertTrue(review.canConfirmPictureReview)
        runner.action = { count in
            if count == 1 { try JSONEncoder().encode([ready]).write(to: root.appendingPathComponent("jobs.json")) }
            if count == 2 { try JSONEncoder().encode([review]).write(to: root.appendingPathComponent("jobs.json")) }
            return (count == 1 ? [Self.prepareEvent(ready)] : []) + [.textDelta("阶段已结束"), .completed]
        }
        await app.prepareOneSentenceProduction("旅行45秒")
        XCTAssertTrue(app.startOneSentenceProduction(try XCTUnwrap(app.oneSentenceDraft), chat: chat))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 2)
        XCTAssertTrue(app.oneSentenceNotice?.contains("请查看并确认") == true)
        var accepted = try JSONSerialization.jsonObject(with: JSONEncoder().encode(review)) as! [String: Any]
        accepted["picture_check_status"] = "verified_existing"
        accepted["picture_check_method"] = "explicit_frame_observations"
        try JSONSerialization.data(withJSONObject: [accepted]).write(to: root.appendingPathComponent("jobs.json"))
        await app.refreshOpenMontageJobs()
        app.isBusy = true
        app.resumeOneSentenceAfterReview(chat: chat)
        XCTAssertEqual(runner.prompts.count, 2)
        app.isBusy = false
        await Task.yield()
        try await Task.sleep(for: .milliseconds(30))
        try await waitUntilStopped(app)
        XCTAssertEqual(runner.prompts.count, 3)
        XCTAssertTrue(try XCTUnwrap(runner.prompts.last).contains("技术色彩"))
    }

    @MainActor
    func testSelectionChangedBeforeConfirmationIsRejected() async throws {
        let (app, chat, runner, root) = try fixture()
        defer { app.cancelOneSentenceProduction(); try? FileManager.default.removeItem(at: root) }
        let old = try job("old", root: root.path), recent = try job("recent", root: root.path)
        try JSONEncoder().encode([old, recent]).write(to: root.appendingPathComponent("jobs.json"))
        await app.prepareOneSentenceProduction("旅行45秒")
        let value = try XCTUnwrap(app.oneSentenceDraft)
        app.openMontageWorkbenchSelection.select(old.id, in: app.openMontageJobs)
        XCTAssertFalse(app.startOneSentenceProduction(value, chat: chat))
        XCTAssertTrue(runner.prompts.isEmpty)
        XCTAssertEqual(app.orchestrationStore.state.idea, "")
    }
    func testOnlyASealedNewRenderGenerationCanProgressAfterAnEarlierRenderAttempt() throws {
        let value=draft()
        let flags: [String:Any] = ["status":"assembled_pending_audio_render","resolve_backend":"blackmagic-official-stdio-v1",
            "official_recovered_delivery":true,"picture_check_status":"verified_existing",
            "music_apply_status":"soundtrack_applied_pending_listening_render","final_attempt_generation":1]
        let prepared=try job(),old=try job(extra:flags)
        var session=OneSentenceProductionSession(draft:value,state:value.proposedState)
        session.preparedPlan = .init(path:prepared.planPath,sha256:prepared.planSHA256)
        XCTAssertTrue(session.bindNewJob([prepared],selected:prepared))
        session.noteToolAttempts([.init(id:"render-1",name:"mcp__montage-engine__montage_render_openmontage_final",detail:"",state:.failed)],jobID:old.id,renderGeneration:1)
        XCTAssertNil(session.nextPrompt(for:old))
        var nextFlags=flags;nextFlags["final_attempt_generation"]=2
        let next=try job(extra:nextFlags)
        XCTAssertTrue(session.nextPrompt(for:next)?.contains("导出") == true)
        XCTAssertNil(session.nextPrompt(for:next))
    }

}
