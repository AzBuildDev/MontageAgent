import XCTest
@testable import MontageAgent

final class OpenMontageProductionFlowTests: XCTestCase {
    func testGuidedProgressUsesProductionRecords() throws {
        XCTAssertEqual(GuidedProductionStage(job: nil, preparing: true), .footage)
        XCTAssertEqual(GuidedProductionStage(job: nil, preparing: false), .planning)
        XCTAssertEqual(GuidedProductionStage(job: try job(["status": "assembly_plan_ready"]), preparing: false), .resolve)
        XCTAssertEqual(GuidedProductionStage(job: try job(), preparing: false), .picture)
        XCTAssertEqual(GuidedProductionStage(job: try job(["picture_check_status": "verified_existing"]), preparing: false), .music)
        XCTAssertEqual(GuidedProductionStage(job: try job(["final_status": "started"]), preparing: false), .delivery)
        XCTAssertEqual(GuidedProductionStage(job: try job(["final_status": "completed", "final_output": "/delivery/Film.mp4"]), preparing: false), .delivery)
    }

    func testAutomaticOnlineMusicRequiresEnoughDurationAndOfficialProvider() throws {
        let provider = try XCTUnwrap(URL(string: "https://pixabay.com/music/search/cinematic/"))
        let license = try XCTUnwrap(URL(string: "https://pixabay.com/service/license-summary/"))
        let unrelated = try XCTUnwrap(URL(string: "https://example.com/audio"))
        let candidates = [
            OpenMontageOnlineMusicTrack(id: "short", title: "Short", artist: "A", durationSeconds: 12, sourceURL: provider, licenseURL: license),
            OpenMontageOnlineMusicTrack(id: "external", title: "External", artist: "B", durationSeconds: 45, sourceURL: unrelated, licenseURL: license),
            OpenMontageOnlineMusicTrack(id: "fit", title: "Fit", artist: "C", durationSeconds: 42, sourceURL: provider, licenseURL: license)
        ]
        let search = OpenMontageMusicSearch(searchID: "search", query: "cinematic ambient", tracks: candidates)
        XCTAssertEqual(search.automaticChoice(for: 30)?.id, "fit")
        XCTAssertNil(search.automaticChoice(for: 42))
    }

    func testGuidedHandoffUsesCurrentReadbackAndExactPlan() throws {
        let playable = try job(["final_status": "completed", "final_output": "/delivery/Film.mp4"])
        let handoff = try XCTUnwrap(OneSentenceWorkbenchHandoff(job: playable, readback: .ready,
                                                               nativePending: false, allowsUploads: false))
        XCTAssertEqual(handoff.action, .playFinal)
        XCTAssertTrue(handoff.matches(playable))
        XCTAssertFalse(handoff.matches(try job(["plan_sha256": "changed", "final_status": "completed",
                                                 "final_output": "/delivery/Film.mp4"])))
        XCTAssertNil(OneSentenceWorkbenchHandoff(job: playable, readback: .loading,
                                                nativePending: false, allowsUploads: false))
        XCTAssertNil(OneSentenceWorkbenchHandoff(job: try job(), readback: .ready,
                                                nativePending: false, allowsUploads: false))
        let music = try job(["picture_check_status": "verified_existing"])
        XCTAssertEqual(OneSentenceWorkbenchHandoff(job: music, readback: .ready,
                                                   nativePending: false, allowsUploads: false)?.action, .chooseMusic)
        XCTAssertNil(OneSentenceWorkbenchHandoff(job: music, readback: .ready,
                                                nativePending: true, allowsUploads: false))
    }

    func testWorkbenchLabelsDistinguishAutomaticContinuationFromManualMusicChoice() throws {
        let manual = try job(["picture_check_status": "verified_existing"])
        let automatic = try job([
            "picture_check_status": "verified_existing", "resolve_backend": "blackmagic-official-stdio-v1",
            "official_color_delivery": true, "is_source_color_variant": true
        ])
        func button(for job: OpenMontageJob, readback: OpenMontageJobsReadback = .ready) -> String {
            OpenMontageProductionFlow(job: job, readback: readback).action.workbenchButtonTitle(
                for: job, readback: readback, nativePending: false, allowsUploads: false
            )
        }
        XCTAssertEqual(button(for: manual), "选择配乐")
        XCTAssertEqual(button(for: automatic), "自动配乐并继续制作")
        XCTAssertEqual(button(for: automatic, readback: .loading), "刷新任务结果")
    }

    func testSelectedHEVCAddsALocalDeliveryStepAfterNativeRender() throws {
        let data: [String: Any] = [
            "resolve_backend": "blackmagic-official-stdio-v1", "final_status": "completed",
            "final_output": "/delivery/Film.mp4", "finishing_intent": [
                "film_type": "旅行", "evidence_cuts": [1], "creative_direction": "自然光",
                "delivery": "sdr", "export_format": "hevc"
            ]
        ]
        XCTAssertEqual(OpenMontageContinuationStep.next(job: try job(data), readback: .ready,
            nativePending: true, approvedCapture: nil), .run(.exportCompact))
        let done = try job(data.merging(["compact_delivery_path": "/portable-hevc/Film-HEVC.mp4"]) { _, new in new })
        XCTAssertEqual(OpenMontageProductionFlow(job: done).action, .playFinal)
    }

    func testPartialColorRecoveryRequiresPendingAuthorityAndOpensOnlyPublishedCopy() throws {
        let base: [String: Any] = [
            "resolve_backend": "blackmagic-official-stdio-v1", "shot_count": 6,
            "source_color_execution_status": "failed_requires_inspection",
            "source_color_resume_phase": "last_cut_pending", "source_color_resume_cut": 6
        ]
        let interrupted = try job(base)
        XCTAssertEqual(OpenMontageContinuationStep.next(job: interrupted, readback: .ready,
            nativePending: true, approvedCapture: nil), .run(.resumePartialColor))
        XCTAssertEqual(OpenMontageContinuationStep.next(job: interrupted, readback: .ready,
            nativePending: false, approvedCapture: nil), .present(.inspectColorRecovery))

        var wrongCut = base
        wrongCut["source_color_resume_cut"] = 5
        XCTAssertEqual(OpenMontageContinuationStep.next(job: try job(wrongCut), readback: .ready,
            nativePending: true, approvedCapture: nil), .present(.inspectColorRecovery))

        var published = base
        published["source_color_resume_phase"] = "published"
        published["source_color_child_plan_path"] = "/child/assembly-plan.json"
        XCTAssertEqual(OpenMontageContinuationStep.next(job: try job(published), readback: .ready,
            nativePending: false, approvedCapture: nil), .run(.openColorCopy))
    }

    func testOriginalGradeCheckpointResumesOnlyWhenOldAuthorityHasRetired() throws {
        for phase in ["originals_verified_pending_duplication", "grades_verified_pending_picture"] {
            let interrupted = try job([
                "resolve_backend": "blackmagic-official-stdio-v1", "shot_count": 4,
                "source_color_execution_status": "failed_requires_inspection", "source_color_resume_phase": phase
            ])
            XCTAssertEqual(OpenMontageContinuationStep.next(job: interrupted, readback: .ready,
                nativePending: false, approvedCapture: nil), .run(.resumePartialColor))
            XCTAssertEqual(OpenMontageContinuationStep.next(job: interrupted, readback: .ready,
                nativePending: true, approvedCapture: nil), .present(.inspectColorRecovery))
            XCTAssertEqual(OpenMontageContinuationStep.next(job: interrupted, readback: .ready,
                nativePending: nil, approvedCapture: nil), .present(.inspectColorRecovery))
        }
    }

    func testColorContinuationRequiresPregradeReviewAndNeverRepeatsFailedGrades() throws {
        let official: [String: Any] = ["resolve_backend": "blackmagic-official-stdio-v1"]
        func step(_ extra: [String: Any], pending: Bool = false) throws -> OpenMontageContinuationStep {
            .next(job: try job(official.merging(extra) { _,new in new }), readback: .ready,
                  nativePending: pending, approvedCapture: nil)
        }
        XCTAssertEqual(try step([:]), .run(.capturePicture))
        let checked = ["picture_check_status":"verified_existing"]
        XCTAssertEqual(try step(checked), .run(.normalizeColor))
        XCTAssertEqual(try step(checked, pending: true), .stop)
        XCTAssertEqual(try step(checked.merging(["source_color_execution_status":"failed_requires_inspection"]) { _,new in new }),
                       .present(.inspectColorRecovery))
        XCTAssertEqual(try step(checked.merging([
            "source_color_execution_status":"source_color_applied_pending_picture_review",
            "source_color_child_plan_path":"/child/assembly-plan.json"
        ]) { _,new in new }), .run(.openColorCopy))
        XCTAssertEqual(try step(["official_color_delivery":true]), .run(.capturePicture))
    }

    func testContinuationStopsAtCloudDecisionAndOnlyAcceptsExactCapture() throws {
        let fields: [String: Any] = ["resolve_backend": "blackmagic-official-stdio-v1",
            "frame_capture_receipt": "/frames.json", "picture_frames": [
                ["path": "/a.png", "cut_index": 1, "record_frame": 0],
                ["path": "/b.png", "cut_index": 1, "record_frame": 10],
                ["path": "/c.png", "cut_index": 1, "record_frame": 20]]]
        let captured = try job(fields)
        func step(_ job: OpenMontageJob, _ capture: String?, pending: Bool? = false) -> OpenMontageContinuationStep {
            .next(job: job, readback: .ready, nativePending: pending, approvedCapture: capture)
        }
        XCTAssertEqual(step(captured, nil), .requestFlash)
        XCTAssertEqual(step(captured, "/other/frames.json"), .requestFlash)
        XCTAssertEqual(step(captured, "/frames.json"), .checkWithFlash)
        XCTAssertEqual(step(captured, "/frames.json", pending: true), .stop)
        XCTAssertEqual(OpenMontageContinuationStep.next(job: captured, readback: .ready,
            nativePending: false, approvedCapture: nil, alwaysAllowFlash: true), .checkWithFlash)
        var interrupted = fields
        var report: [String: Any] = ["status": "failed_requires_inspection",
            "receipt_path": "/report.json", "frame_capture_receipt": "/frames.json", "model_id": "deepseek-flash",
            "completed_batches": 1, "batch_count": 2, "observations": [], "remaining_images": 1]
        interrupted["picture_ai"] = report
        XCTAssertEqual(step(try job(interrupted), nil), .requestFlash)
        XCTAssertEqual(step(try job(interrupted), "/frames.json"), .checkWithFlash)
        report["remaining_images"] = 0
        interrupted["picture_ai"] = report
        XCTAssertEqual(step(try job(interrupted), nil), .restoreFlash)
        var legacy = fields
        legacy["resolve_backend"] = "legacy"
        XCTAssertEqual(step(try job(legacy), "/frames.json"), .present(.reviewPicture))
    }

    func testContinuationUsesReceiptsAndAdmitsOnlyNamedRecoveryWhileQuarantined() throws {
        let base: [String: Any] = ["resolve_backend": "blackmagic-official-stdio-v1",
            "official_recovered_delivery": true, "picture_check_status": "verified_existing"]
        func step(_ fields: [String: Any], pending: Bool? = false) throws -> OpenMontageContinuationStep {
            .next(job: try job(base.merging(fields) { _, new in new }), readback: .ready,
                  nativePending: pending, approvedCapture: nil)
        }
        XCTAssertEqual(try step([:]), .chooseMusic)
        XCTAssertEqual(try step(["music_status":"soundtrack_ready_for_listening",
            "music_receipt_path":"/music.json", "soundtrack_path":"/music.wav"]), .run(.importMusic))
        let applied = ["music_apply_status":"soundtrack_applied_pending_listening_render"]
        XCTAssertEqual(try step(applied), .run(.renderFinal))
        XCTAssertEqual(try step(applied, pending: true), .stop)
        XCTAssertEqual(try step(applied, pending: nil), .stop)
        XCTAssertEqual(try step(["final_status":"completed_delivery_recovery_required"], pending: true),
                       .run(.reconcileCompletedDelivery))
        XCTAssertEqual(try step(["final_status":"completed_delivery_recovery_blocked"], pending: true),
                       .present(.inspectRecord))
        XCTAssertEqual(try step(["final_status":"rendered_pending_review", "final_output":"/Film.mp4",
            "final_receipt_path":"/final.json", "final_audio_mode":"prepared_music"]), .present(.playFinal))
    }

    func testDefaultMusicRequiresAttributionAndFitsWithoutLooping() throws {
        func track(_ name: String, _ seconds: Double, _ license: String, _ credit: String?) -> OpenMontageMusicTrack {
            .init(name: name, path: "/" + name, durationSeconds: seconds,
                  metadata: .init(title: nil, artist: nil, description: nil, sourceURL: nil,
                                  licenseURL: license, credit: credit, modifications: nil))
        }
        let license = "https://creativecommons.org/licenses/by/4.0/"
        let library = OpenMontageMusicLibrary(tracks: [
            track("too short", 45, license, "artist"),
            track("no credit", 46, license, nil),
            track("other domain", 46, "https://example.com/licenses/by/4.0", "artist"),
            track("fits", 47, license, "artist"),
            track("long", 60, license, "artist")
        ])
        XCTAssertEqual(library.defaultTrack(for: 45)?.name, "fits")
        XCTAssertNil(library.defaultTrack(for: 60))
    }

    func testOrdinaryColorDeliveryEligibilityRequiresVerifiedPictureAndClosedMusic() throws {
        let ready: [String: Any] = ["resolve_backend":"blackmagic-official-stdio-v1",
            "official_color_delivery":true, "official_recovered_delivery":false,
            "picture_check_status":"verified_existing", "is_source_color_variant":true,
            "music_status":"soundtrack_ready_for_listening", "soundtrack_path":"/sound.wav",
            "music_receipt_path":"/music/operation.json"]
        let prepared = try job(ready)
        XCTAssertTrue(prepared.canPrepareMusic)
        XCTAssertTrue(prepared.canApplyMusic)
        XCTAssertFalse(prepared.canRenderFinal)
        var applied=ready
        applied["music_apply_status"]="soundtrack_applied_pending_listening_render"
        XCTAssertTrue(try job(applied).canRenderFinal)
        for extra: [String: Any] in [["official_color_delivery":false],
            ["picture_check_status":"pending"], ["final_status":"started"],
            ["music_apply_status":"official_music_requires_inspection"]] {
            var blocked=applied
            blocked.merge(extra) { _,new in new }
            XCTAssertFalse(try job(blocked).canRenderFinal)
        }
    }

    func testCreativeDeliveryContinuesFromVerifiedStyleWithoutRepeatingPictureOrColor() throws {
        let parent = try job(["resolve_backend":"blackmagic-official-stdio-v1",
            "official_color_delivery":true, "picture_check_status":"verified_existing",
            "technical_baseline_receipt_path":"/technical/operation.json","creative_finishing_status":"creative_picture_checked",
            "color_balance_execution_status":"balance_picture_checked_pending_style",
            "finishing_intent":["film_type":"雪夜城市氛围短片","delivery":"sdr","evidence_cuts":[1],
                "creative_direction":"保留暖街灯和冷色雪地","style_card":["palette":"冷雪与暖灯",
                    "white_balance":"保留光源差异","contrast_density":"克制","black_point":"轻抬",
                    "highlight_behavior":"保留雪纹","saturation":"轻降","skin_handling":"保留肤色",
                    "texture":"保留原纹理","hdr_constraints":"SDR"]]])
        XCTAssertEqual(OpenMontageContinuationStep.next(job: parent, readback: .ready,
            nativePending: false, approvedCapture: nil), .run(.openCreativeDelivery))
        XCTAssertEqual(OpenMontageContinuationStep.next(job: parent, readback: .ready,
            nativePending: true, approvedCapture: nil), .stop)
        let child = try job(["resolve_backend":"blackmagic-official-stdio-v1",
            "official_color_delivery":true, "picture_check_status":"verified_existing", "is_source_color_variant":true])
        XCTAssertEqual(OpenMontageContinuationStep.next(job: child, readback: .ready,
            nativePending: false, approvedCapture: nil), .chooseMusic)
    }

    func testContinueReopensOnlyTheBoundGainRecovery() throws {
        let intent: [String: Any] = ["film_type": "航拍", "delivery": "sdr", "evidence_cuts": [1],
            "creative_direction": "保留天然光线", "style_card": ["palette": "自然", "white_balance": "中性",
                "contrast_density": "克制", "black_point": "保留", "highlight_behavior": "保留",
                "saturation": "自然", "skin_handling": "保留", "texture": "保留", "hdr_constraints": "SDR"]]
        var fields: [String: Any] = ["resolve_backend": "blackmagic-official-stdio-v1",
            "technical_baseline_receipt_path": "/technical/operation.json", "finishing_intent": intent,
            "color_balance_status": "balance_prepared_pending_native_application",
            "color_balance_execution_status": "balance_gain_ready_to_resume", "color_balance_revision_attempted": true]
        let eligible = try job(fields)
        for pending in [true, false] {
            XCTAssertEqual(OpenMontageContinuationStep.next(job: eligible, readback: .ready,
                nativePending: pending, approvedCapture: nil), .run(.reviseBalanceExposure))
        }
        XCTAssertEqual(OpenMontageContinuationStep.next(job: eligible, readback: .ready,
            nativePending: nil, approvedCapture: nil), .present(.inspectRecord))
        fields["color_balance_execution_status"] = "failed_requires_inspection"
        XCTAssertEqual(OpenMontageContinuationStep.next(job: try job(fields), readback: .ready,
            nativePending: true, approvedCapture: nil), .present(.inspectRecord))
    }

    func testContinueReopensOnlyTheBoundBalanceSave() throws {
        var fields: [String: Any] = ["resolve_backend": "blackmagic-official-stdio-v1",
            "color_balance_receipt_path": "/technical/balance.json",
            "color_balance_execution_status": "balance_save_ready_to_resume"]
        let eligible = try job(fields)
        XCTAssertEqual(OpenMontageContinuationStep.next(job: eligible, readback: .ready,
            nativePending: true, approvedCapture: nil), .run(.applyColorBalance))
        XCTAssertEqual(OpenMontageContinuationStep.next(job: eligible, readback: .ready,
            nativePending: nil, approvedCapture: nil), .present(.inspectRecord))
        fields.removeValue(forKey: "color_balance_receipt_path")
        XCTAssertFalse(try job(fields).canResumeBalanceSave)
    }

    func testContinueAcceptsOnlyAnEligibleCreativeApplyRecovery() throws {
        var fields: [String: Any] = ["resolve_backend": "blackmagic-official-stdio-v1",
            "creative_finishing_receipt_path": "/creative/execution.json",
            "creative_finishing_status": "creative_apply_ready_to_resume"]
        let eligible = try job(fields)
        XCTAssertEqual(OpenMontageContinuationStep.next(job: eligible, readback: .ready,
            nativePending: true, approvedCapture: nil), .run(.applyCreativeFinishing))
        XCTAssertEqual(OpenMontageContinuationStep.next(job: eligible, readback: .ready,
            nativePending: nil, approvedCapture: nil), .present(.inspectRecord))
        fields.removeValue(forKey: "creative_finishing_receipt_path")
        XCTAssertFalse(try job(fields).canResumeCreativeApply)
    }

    func testMusicReconciliationRequiresOfficialBoundEligibilityAndKeepsImportClosed() throws {
        for stage in ["required", "ready_to_publish", "publication_pending"] {
            let pending = try job(["resolve_backend":"blackmagic-official-stdio-v1",
                "music_apply_status":"official_music_requires_inspection", "music_reconciliation_state":stage,
                "picture_check_status":"verified_existing"])
            XCTAssertTrue(pending.canReconcileMusic)
            XCTAssertFalse(pending.canApplyMusic)
            XCTAssertFalse(pending.canRenderFinal)
            XCTAssertEqual(OpenMontageProductionFlow(job:pending).action,.reconcileMusic)
            XCTAssertEqual(OpenMontageProductionFlow(job:pending,readback:.loading).action,.refresh)
        }
        for extra:[String:Any] in [["music_reconciliation_state":"blocked"],
            ["music_apply_status":"soundtrack_applied_pending_listening_render"], ["resolve_backend":"legacy"],
            ["final_status":"started"]] {
            var fields:[String:Any] = ["resolve_backend":"blackmagic-official-stdio-v1",
                "music_apply_status":"official_music_requires_inspection", "music_reconciliation_state":"required"]
            fields.merge(extra) { _,new in new }
            XCTAssertFalse(try job(fields).canReconcileMusic)
        }
    }
    func testFailedCaptureUsesIndependentContinuationInsteadOfReplayingCapture() throws {
        for (state,action) in [("required",OpenMontageProductionAction.createCaptureContinuation),
                               ("published",.openCaptureContinuation),("incomplete",.inspectRecord)] {
            let failed = try job(["capture_continuation_state":state,"resolve_backend":"blackmagic-official-stdio-v1"])
            XCTAssertFalse(failed.canInspectPicture)
            XCTAssertEqual(OpenMontageProductionFlow(job:failed).action,action)
            XCTAssertEqual(OpenMontageProductionFlow(job:failed,readback:.loading).action,.refresh)
        }
        let fresh = try job(["capture_continuation_source_job_id":"old"])
        XCTAssertTrue(fresh.canInspectPicture)
        XCTAssertEqual(OpenMontageProductionFlow(job:fresh).action,.capturePicture)
        XCTAssertFalse(fresh.canConfirmPictureReview)
    }
    func testNativeRecoveryUsesItsOwnSingleUseBindingNeverHardCutFallback() throws {
        let native: [String: Any] = ["status": "assembly_plan_ready", "native_recovery_status": "prepared_pending_native_import",
            "native_recovery_receipt_path": "/current/native-recovery/preparation.json", "native_recovery_preparation_sha256": "prepared-sha"]
        let prepared = try job(native)
        XCTAssertFalse(prepared.canExecute)
        XCTAssertTrue(prepared.canRecoverNative)
        XCTAssertEqual(OpenMontageProductionFlow(job: prepared).action, .recoverNative)
        XCTAssertEqual(OpenMontageProductionFlow(job: prepared).recordPath(for: prepared), "/current/native-recovery/preparation.json")
        XCTAssertTrue(prepared.executionConfirmation.contains("不继承"))
        XCTAssertFalse(prepared.canRenderFinal)
        for status in ["execution_started", "execution_failed_requires_inspection", "native_recovery_preparation_failed", "unknown"] {
            var fields = native
            fields["native_recovery_status"] = status
            let blocked = try job(fields)
            XCTAssertFalse(blocked.canExecute)
            XCTAssertFalse(blocked.canRecoverNative)
            XCTAssertNotEqual(OpenMontageProductionFlow(job: blocked).action, .recoverNative)
        }
        var missingBinding = native
        missingBinding.removeValue(forKey: "native_recovery_preparation_sha256")
        XCTAssertFalse(try job(missingBinding).canRecoverNative)
    }

    func testNativeColorAttemptTakesPriorityOverMusicStyleAndFinalReceipts() throws {
        for status in ["started", "failed_requires_inspection"] {
            for extra: [String: Any] in [[:],
                ["music_status": "soundtrack_ready_for_listening", "soundtrack_path": "/music.wav", "music_receipt_path": "/music.json"],
                ["music_apply_status": "soundtrack_applied_pending_listening_render"],
                ["final_status": "completed", "final_output": "/Film.mp4", "final_receipt_path": "/final.json"],
                ["reference_style_available": true]] {
                var fields: [String: Any] = ["source_color_execution_status": status,
                    "source_color_execution_path": "/color-attempt.json", "picture_check_status": "verified_existing"]
                fields.merge(extra) { _, new in new }
                let blocked = try job(fields)
                let flow = OpenMontageProductionFlow(job: blocked)
                XCTAssertEqual(flow.action, .inspectColorRecovery)
                XCTAssertTrue(flow.stage.contains(status == "started" ? "等待核对" : "失败待核对"))
                XCTAssertEqual(flow.explanation, blocked.sourceColorInspectionHint)
                XCTAssertEqual(flow.recordPath(for: blocked), "/color-attempt.json")
                XCTAssertEqual(blocked.recoveryAdvice?.recordPath, "/color-attempt.json")
                XCTAssertFalse(blocked.canPrepareMusic)
                XCTAssertFalse(blocked.canApplyMusic)
                XCTAssertFalse(blocked.canRenderFinal)
                XCTAssertFalse(blocked.canPrepareStyle)
                XCTAssertFalse(blocked.canPrepareEffects)
                XCTAssertTrue(blocked.canInspectPicture) // Existing evidence remains accessible.
                XCTAssertTrue(blocked.canRenderPreview)
            }
        }
    }

    func testReadOnlyColorChecksAndSuccessfulChildDoNotBlockProduction() throws {
        for extra: [String: Any] in [[:], ["source_color_status": "inspection_failed"],
            ["source_color_preparation_status": "source_color_preparation_blocked"],
            ["source_color_execution_status": "source_color_applied_pending_picture_review"]] {
            let pending = try job(extra)
            XCTAssertFalse(pending.requiresSourceColorInspection)
            XCTAssertEqual(OpenMontageProductionFlow(job: pending).action, .capturePicture)
            XCTAssertFalse(pending.canRenderFinal)
            var checkedFields = extra
            checkedFields["picture_check_status"] = "verified_existing"
            let checked = try job(checkedFields)
            XCTAssertEqual(OpenMontageProductionFlow(job: checked).action, .chooseMusic)
            XCTAssertTrue(checked.canPrepareMusic)
            XCTAssertTrue(checked.canRenderFinal)
        }
    }

    func testDolbyIntentPreservesPictureReviewAndWaitsForHDRFinishing() throws {
        let request: [String: Any] = ["film_type": "旅行纪实", "evidence_cuts": [1],
            "creative_direction": "克制，保留日光细节", "delivery": "dolby_vision"]
        let preReview = try job(["finishing_intent": request])
        XCTAssertTrue(preReview.requestsDolbyVision)
        XCTAssertEqual(OpenMontageProductionFlow(job: preReview).action, .capturePicture)
        XCTAssertNil(preReview.finishingEvidence)
        XCTAssertNil(preReview.finishingIntent?.styleCard)
        let nativePreflight = try job(["finishing_intent": request,
            "resolve_backend": "blackmagic-official-stdio-v1"])
        XCTAssertEqual(OpenMontageProductionFlow(job: nativePreflight).action, .capturePicture)
        let card = ["palette": "自然山色", "white_balance": "保留自然昼光", "contrast_density": "中等",
                    "black_point": "保留暗部层次", "highlight_behavior": "保留云层纹理", "saturation": "克制",
                    "skin_handling": "保持自然肤色", "texture": "保留轮廓", "hdr_constraints": "禁用 SDR LUT"]
        let compiled = request.merging(["style_card": card]) { _, new in new }
        let evidence: [String: Any] = ["clips": [["cut_index": 1, "summary": "云层掠过山腰"]], "requested_cut_count": 1]
        let checkedFields: [String: Any] = ["finishing_intent": compiled, "finishing_evidence": evidence,
            "picture_check_status": "verified_existing",
            "resolve_backend": "blackmagic-official-stdio-v1"]
        let checked = try job(checkedFields)
        XCTAssertEqual(checked.finishingIntent?.evidenceCuts, [1])
        XCTAssertEqual(checked.finishingEvidence?.clips.first?.summary, "云层掠过山腰")
        XCTAssertEqual(checked.finishingIntent?.styleCard?.highlightBehavior, "保留云层纹理")
        XCTAssertFalse(checked.canRenderFinal)
        XCTAssertEqual(OpenMontageProductionFlow(job: checked).action, .inspectHDRInputs)
        let inspected = try job(checkedFields.merging(["source_color_receipt_path": "/hdr-preflight.json"]) { _, new in new })
        XCTAssertEqual(OpenMontageProductionFlow(job: inspected).action, .inspectRecord)
        XCTAssertEqual(OpenMontageProductionFlow(job: inspected).recordPath, "/hdr-preflight.json")
        let eligible = try job(checkedFields.merging(["source_color_receipt_path": "/hdr-preflight.json",
            "hdr_technical_can_prepare": true]) { _, new in new })
        XCTAssertEqual(OpenMontageContinuationStep.next(job: eligible, readback: .ready,
            nativePending: false, approvedCapture: nil), .run(.prepareHDRCandidates))
        let candidates = try job(checkedFields.merging(["source_color_receipt_path": "/hdr-preflight.json",
            "hdr_technical_receipt_path": "/hdr-candidates.json"]) { _, new in new })
        XCTAssertEqual(OpenMontageProductionFlow(job: candidates).recordPath, "/hdr-candidates.json")
        XCTAssertFalse(candidates.canRenderFinal)
        let nativeReady = try job(checkedFields.merging(["source_color_receipt_path": "/hdr-preflight.json",
            "hdr_technical_receipt_path": "/hdr-candidates.json", "hdr_native_can_apply": true]) { _, new in new })
        XCTAssertEqual(OpenMontageContinuationStep.next(job: nativeReady, readback: .ready,
            nativePending: false, approvedCapture: nil), .run(.applyHDRCandidates))
        let nativeApplied = try job(checkedFields.merging(["source_color_receipt_path": "/hdr-preflight.json",
            "hdr_technical_receipt_path": "/hdr-candidates.json",
            "hdr_native_status": "hdr_cst_native_roundtrip_pending_pq_render",
            "hdr_native_receipt_path": "/hdr-native.json"]) { _, new in new })
        XCTAssertEqual(OpenMontageProductionFlow(job: nativeApplied).recordPath, "/hdr-native.json")
        XCTAssertEqual(OpenMontageProductionFlow(job: nativeApplied).action, .inspectRecord)
        XCTAssertFalse(nativeApplied.canRenderFinal)
        let managedEligible = try job(checkedFields.merging([
            "hdr_managed_can_prepare": true,
            "hdr_pq_review_status": "hdr_pq_review_measured",
            "hdr_pq_mastering_peak_exceeded": true
        ]) { _, new in new })
        XCTAssertEqual(OpenMontageContinuationStep.next(job: managedEligible, readback: .ready,
            nativePending: false, approvedCapture: nil), .run(.prepareHDRCandidates))
        let managedWaiting = try job(checkedFields.merging([
            "hdr_managed_receipt_path": "/managed-technical.json",
            "hdr_managed_status": "managed_hdr_waiting_source_mapping",
            "hdr_managed_unverified_cuts": [3, 4],
            "hdr_native_can_apply": true
        ]) { _, new in new })
        let waitingFlow = OpenMontageProductionFlow(job: managedWaiting)
        XCTAssertEqual(waitingFlow.action, .inspectRecord)
        XCTAssertEqual(waitingFlow.recordPath, "/managed-technical.json")
        XCTAssertFalse(managedWaiting.canRenderFinal)
        let managedReady = try job(checkedFields.merging([
            "hdr_managed_receipt_path": "/managed-technical.json",
            "hdr_managed_status": "managed_hdr_plan_prepared",
            "hdr_managed_work_can_apply": true
        ]) { _, new in new })
        XCTAssertEqual(OpenMontageContinuationStep.next(job: managedReady, readback: .ready,
            nativePending: false, approvedCapture: nil), .run(.applyHDRCandidates))
        let managedApplied = try job(checkedFields.merging([
            "hdr_managed_receipt_path": "/managed-technical.json",
            "hdr_managed_status": "managed_hdr_plan_prepared",
            "hdr_managed_work_status": "managed_hdr_applied_pending_pq_review",
            "hdr_managed_work_receipt_path": "/managed-work.json"
        ]) { _, new in new })
        XCTAssertEqual(OpenMontageProductionFlow(job: managedApplied).action, .inspectRecord)
        XCTAssertEqual(OpenMontageProductionFlow(job: managedApplied).recordPath, "/managed-work.json")
        XCTAssertFalse(managedApplied.canRenderFinal)
        let managedScan = try job(checkedFields.merging([
            "hdr_managed_receipt_path": "/managed-technical.json",
            "hdr_managed_work_status": "managed_hdr_applied_pending_pq_review",
            "hdr_managed_review_status": "managed_hdr_review_scan_ready"
        ]) { _, new in new })
        XCTAssertEqual(OpenMontageContinuationStep.next(job: managedScan, readback: .ready,
            nativePending: false, approvedCapture: nil), .run(.renderHDRPQReview))
        let managedExcess = try job(checkedFields.merging([
            "hdr_managed_receipt_path": "/managed-technical.json",
            "hdr_managed_work_status": "managed_hdr_applied_pending_pq_review",
            "hdr_managed_review_status": "managed_hdr_pq_review_measured",
            "hdr_managed_review_receipt_path": "/managed-pq-scan.json",
            "hdr_managed_review_peak_exceeded": true
        ]) { _, new in new })
        let excessFlow = OpenMontageProductionFlow(job: managedExcess)
        XCTAssertEqual(excessFlow.stage, "HDR 高光待修正")
        XCTAssertEqual(excessFlow.recordPath, "/managed-pq-scan.json")
        XCTAssertFalse(managedExcess.canRenderFinal)
        let firstHDRStyle = try job(checkedFields.merging([
            "hdr_creative_status": "hdr_creative_flash_required",
            "hdr_managed_review_receipt_path": "/technical-pq-scan.json"
        ]) { _, new in new })
        XCTAssertEqual(OpenMontageContinuationStep.next(job: firstHDRStyle, readback: .ready,
            nativePending: false, approvedCapture: nil), .requestFlash)
        XCTAssertEqual(OpenMontageContinuationStep.next(job: firstHDRStyle, readback: .ready,
            nativePending: false, approvedCapture: "/technical-pq-scan.json"), .run(.prepareCreativeFinishing))
        let freshHDRPicture = try job(checkedFields.merging([
            "hdr_creative_status": "hdr_creative_picture_review_required",
            "hdr_managed_review_receipt_path": "/technical-pq-scan.json",
            "hdr_creative_receipt_path": "/creative-pq-scan.json"
        ]) { _, new in new })
        XCTAssertEqual(OpenMontageContinuationStep.next(job: freshHDRPicture, readback: .ready,
            nativePending: false, approvedCapture: "/technical-pq-scan.json"), .requestFlash)
        XCTAssertEqual(OpenMontageContinuationStep.next(job: freshHDRPicture, readback: .ready,
            nativePending: false, approvedCapture: nil, alwaysAllowFlash: true), .run(.reviewCreativeFinishing))
        for (status, action) in [("hdr_creative_ready_to_prepare", OpenMontageProductionAction.prepareCreativeFinishing),
                                 ("hdr_creative_prepared", .applyCreativeFinishing),
                                 ("hdr_creative_resume_available", .applyCreativeFinishing)] {
            let creative = try job(checkedFields.merging(["hdr_creative_status": status]) { _, new in new })
            XCTAssertEqual(OpenMontageContinuationStep.next(job: creative, readback: .ready,
                nativePending: false, approvedCapture: nil), .run(action))
            XCTAssertFalse(creative.canRenderFinal)
        }
        let measuredCreative = try job(checkedFields.merging([
            "hdr_creative_status": "hdr_creative_pq_reviewed",
            "hdr_creative_receipt_path": "/creative-pq-scan.json",
            "hdr_creative_peak_exceeded": false
        ]) { _, new in new })
        let creativeFlow = OpenMontageProductionFlow(job: measuredCreative)
        XCTAssertEqual(creativeFlow.action, .inspectRecord)
        XCTAssertEqual(creativeFlow.recordPath, "/creative-pq-scan.json")
        XCTAssertFalse(measuredCreative.canRenderFinal)
        let dolbyFields = checkedFields.merging([
            "hdr_creative_status": "hdr_creative_pq_reviewed", "hdr_creative_peak_exceeded": false,
            "hdr_dolby_status": "hdr_dolby_ready"
        ]) { _, new in new }
        XCTAssertEqual(OpenMontageContinuationStep.next(job: try job(dolbyFields), readback: .ready,
            nativePending: false, approvedCapture: nil), .run(.analyzeDolbyVision))
        let unknownDolby = try job(dolbyFields.merging(["hdr_dolby_status": "hdr_dolby_requires_inspection"]) { _, new in new })
        XCTAssertEqual(OpenMontageContinuationStep.next(job: unknownDolby, readback: .ready,
            nativePending: false, approvedCapture: nil), .present(.inspectRecord))
        let pairedDolby = try job(dolbyFields.merging([
            "hdr_dolby_status": "hdr_dolby_metadata_paired_for_pq_reference",
            "hdr_dolby_receipt_path": "/dolby-pair.json"
        ]) { _, new in new })
        XCTAssertEqual(OpenMontageProductionFlow(job: pairedDolby).recordPath, "/dolby-pair.json")
        XCTAssertFalse(pairedDolby.canRenderFinal)
        XCTAssertTrue(pairedDolby.canPrepareMusic)
        XCTAssertEqual(OpenMontageProductionFlow(job: pairedDolby).action, .chooseMusic)
        let soundtrackFields = dolbyFields.merging([
            "hdr_dolby_status": "hdr_dolby_metadata_paired_for_pq_reference",
            "music_status": "soundtrack_ready_for_listening"
        ]) { _, new in new }
        let readyMaster = try job(soundtrackFields)
        XCTAssertEqual(OpenMontageContinuationStep.next(job: readyMaster, readback: .ready,
            nativePending: false, approvedCapture: nil), .run(.exportHDRMaster))
        let exportedMaster = try job(soundtrackFields.merging([
            "hdr_master_status": "hdr_master_pending_playback",
            "hdr_master_output_path": "/Master.mov",
            "hdr_master_receipt_path": "/master-receipt.json"
        ]) { _, new in new })
        XCTAssertFalse(exportedMaster.canPrepareMusic)
        XCTAssertFalse(exportedMaster.canRenderFinal)
        XCTAssertEqual(OpenMontageContinuationStep.next(job: exportedMaster, readback: .ready,
            nativePending: false, approvedCapture: nil), .present(.playHDRMaster))
        var playback = OpenMontageFinalReviewDraft()
        playback.watchedFull = true
        playback.observation = "完整看听，画面和配乐衔接正常。"
        XCTAssertNil(playback.payload(for: exportedMaster))
        playback.audioHeard = true
        XCTAssertNotNil(playback.payload(for: exportedMaster))
        let eligibleCorrection = try job(checkedFields.merging([
            "hdr_managed_receipt_path": "/managed-technical.json",
            "hdr_managed_work_status": "managed_hdr_applied_pending_pq_review",
            "hdr_managed_review_status": "managed_hdr_pq_review_measured",
            "hdr_managed_review_peak_exceeded": true,
            "hdr_managed_peak_can_revise": true
        ]) { _, new in new })
        XCTAssertEqual(OpenMontageContinuationStep.next(job: eligibleCorrection, readback: .ready,
            nativePending: false, approvedCapture: nil), .run(.reviseHDRPQPeak))
        let pendingPQ = try job(checkedFields.merging(["hdr_pq_review_status": "hdr_pq_reconciliation_available"]) { _, new in new })
        XCTAssertEqual(OpenMontageContinuationStep.next(job: pendingPQ, readback: .ready,
            nativePending: true, approvedCapture: nil), .run(.reconcileHDRPQReview))
        let excessivePQ = try job(checkedFields.merging(["hdr_pq_review_status": "hdr_pq_review_measured",
            "hdr_pq_mastering_peak_exceeded": true, "hdr_pq_review_receipt_path": "/pq-review.json"]) { _, new in new })
        let excessiveFlow = OpenMontageProductionFlow(job: excessivePQ)
        XCTAssertEqual(excessiveFlow.action, .inspectRecord)
        XCTAssertEqual(excessiveFlow.stage, "HDR 高光待修正")
        XCTAssertEqual(excessiveFlow.recordPath, "/pq-review.json")
        XCTAssertFalse(excessivePQ.canRenderFinal)
        let baseOnly = try job(checkedFields.merging([
            "finishing_intent": compiled.merging(["delivery": "sdr"]) { _, new in new },
            "status": "assembled_pending_audio_render", "official_color_delivery": true,
            "technical_baseline_receipt_path": "/technical-baseline.json"
        ]) { _, new in new })
        XCTAssertEqual(OpenMontageProductionFlow(job: baseOnly).recordPath, "/technical-baseline.json")
        XCTAssertEqual(OpenMontageProductionFlow(job: baseOnly).action, .inspectRecord)
        XCTAssertFalse(baseOnly.canPrepareMusic)
        XCTAssertFalse(baseOnly.canRenderFinal)
    }

    func testColorRecoveryNavigationRequiresCurrentExactSelectionAndFreshReadback() throws {
        let displayed = try job(["source_color_execution_status": "failed_requires_inspection"])
        func canOpen(_ selected: OpenMontageJob?, readback: OpenMontageJobsReadback = .ready, busy: Bool = false) -> Bool {
            OpenMontageProductionFlow.canOpenColorRecovery(displayed: displayed, selected: selected,
                                                          readback: readback, isBusy: busy)
        }
        XCTAssertTrue(canOpen(displayed))
        XCTAssertEqual(OpenMontageProductionFlow(job: displayed).action.title, "查看失败与恢复")
        XCTAssertFalse(canOpen(nil))
        XCTAssertFalse(canOpen(displayed, readback: .loading))
        XCTAssertFalse(canOpen(displayed, busy: true))
        for changed: [String: Any] in [["job_id": "other"], ["plan_path": "/other/assembly-plan.json"],
                                      ["plan_sha256": "changed"], ["source_color_execution_status": "source_color_applied_pending_picture_review"]] {
            var fields: [String: Any] = ["source_color_execution_status": "failed_requires_inspection"]
            fields.merge(changed) { _, new in new }
            XCTAssertFalse(canOpen(try job(fields)))
        }
        XCTAssertEqual(OpenMontageProductionFlow(job: displayed, readback: .loading).action, .refresh)
    }

    private func job(_ extra: [String: Any] = [:]) throws -> OpenMontageJob {
        var row: [String: Any] = ["job_id": "current", "plan_path": "/current/assembly-plan.json",
            "plan_sha256": "sha", "status": "assembled_pending_audio_render", "shot_count": 1,
            "duration_seconds": 15, "deferred_components": [], "semantic_confirmation_required": false]
        row.merge(extra) { _, new in new }
        return try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
    }

    func testIdeaFlowFollowsRealReceiptsWithoutApprovingAnything() throws {
        let plan = try job(["status": "assembly_plan_ready"])
        XCTAssertEqual(OpenMontageProductionFlow(job: plan).action, .execute)
        let assembled = try job()
        XCTAssertEqual(OpenMontageProductionFlow(job: assembled).action, .capturePicture)
        XCTAssertFalse(assembled.canConfirmFinal)
        let captured = try job(["frame_capture_receipt": "/frames.json", "picture_frames": [
            ["path": "/a.png", "cut_index": 1, "record_frame": 0],
            ["path": "/b.png", "cut_index": 1, "record_frame": 10],
            ["path": "/c.png", "cut_index": 1, "record_frame": 20]]])
        XCTAssertEqual(OpenMontageProductionFlow(job: captured).action, .reviewPicture)
        XCTAssertFalse(captured.canRenderFinal)
        let checked = try job(["picture_check_status": "verified_existing"])
        XCTAssertEqual(OpenMontageProductionFlow(job: checked).action, .chooseMusic)
        XCTAssertTrue(checked.canRenderFinal) // Explicit silent export remains available.
        let music = try job(["picture_check_status": "verified_existing",
            "music_status": "soundtrack_ready_for_listening", "soundtrack_path": "/music.wav",
            "music_receipt_path": "/music.json"])
        XCTAssertEqual(OpenMontageProductionFlow(job: music).action, .importMusic)
        XCTAssertFalse(music.canConfirmFinal)
        let applied = try job(["picture_check_status": "verified_existing",
            "music_apply_status": "soundtrack_applied_pending_listening_render"])
        XCTAssertEqual(OpenMontageProductionFlow(job: applied).action, .renderFinal)
        XCTAssertFalse(applied.canConfirmFinal)
    }

    func testFinalPlaybackNeverBecomesAutomaticConfirmationOrAnotherExport() throws {
        for audio in ["picture_only", "prepared_music"] {
            let pending = try job(["picture_check_status": "verified_existing",
                "final_status": "rendered_pending_review", "final_output": "/Film.mp4",
                "final_receipt_path": "/final.json", "final_audio_mode": audio])
            XCTAssertEqual(OpenMontageProductionFlow(job: pending).action, .playFinal)
            XCTAssertNil(OpenMontageFinalReviewDraft().payload(for: pending))
            let done = try job(["final_status": "completed", "final_output": "/Film.mp4"])
            XCTAssertEqual(OpenMontageProductionFlow(job: done).action, .playFinal)
            XCTAssertFalse(done.canConfirmFinal)
        }
        let missing = try job(["final_status": "rendered_pending_review", "final_output": "/Film.mp4"])
        XCTAssertEqual(OpenMontageProductionFlow(job: missing).action, .inspectRecord)
        XCTAssertFalse(missing.canConfirmFinal)
    }

    func testActiveFailedAndUnknownOperationsNeverRepeatWrites() throws {
        for status in ["execution_failed_requires_inspection", "partial_execution_requires_inspection", "unknown"] {
            let failed = try job(["status": status, "execution_record_path": "/attempt.json"])
            XCTAssertEqual(OpenMontageProductionFlow(job: failed).action, .inspectRecord)
            XCTAssertFalse(failed.canExecute)
        }
        XCTAssertEqual(OpenMontageProductionFlow(job: try job(["status": "execution_started"])).action, .refresh)
        for status in ["started", "reinspecting"] {
            let active = try job(["picture_check_status": "verified_existing", "final_status": status])
            XCTAssertEqual(OpenMontageProductionFlow(job: active).action, .refresh)
        }
        for status in ["failed_requires_inspection", "rendered_pending_inspection", "unknown"] {
            let failed = try job(["picture_check_status": "verified_existing", "final_status": status])
            XCTAssertEqual(OpenMontageProductionFlow(job: failed).action, .inspectRecord)
        }
        for status in ["started", "failed_requires_inspection", "unknown"] {
            let failed = try job(["picture_check_status": "verified_existing", "music_apply_status": status,
                "music_apply_receipt_path": "/music-attempt.json"])
            let flow = OpenMontageProductionFlow(job: failed)
            XCTAssertEqual(flow.action, .inspectRecord)
            XCTAssertEqual(flow.recordPath(for: failed), "/music-attempt.json")
            XCTAssertFalse(failed.canApplyMusic)
        }
    }

    func testReinspectionRequiresExactExistingGate() throws {
        for final in ["rendered_pending_inspection", "failed_requires_inspection", "rendered_pending_review"] {
            let pending = try job(["final_status": final, "final_can_reinspect": true,
                "final_receipt_path": "/final.json"])
            XCTAssertTrue(pending.canReinspectFinal)
            XCTAssertEqual(OpenMontageProductionFlow(job: pending).action, .reinspectFinal)
            XCTAssertFalse(pending.canConfirmFinal)
        }
        let unbound = try job(["final_status": "failed_requires_inspection", "final_can_reinspect": true])
        XCTAssertEqual(OpenMontageProductionFlow(job: unbound).action, .inspectRecord)
    }

    func testPartialAndLegacyFramesAreCapturedAgainNotApproved() throws {
        for fields in [["picture_frames": [["path": "/a.png", "cut_index": 1, "record_frame": 0]]],
                       ["frame_capture_receipt": "/frames.json"],
                       ["picture_check_status": "pending"]] as [[String: Any]] {
            let partial = try job(fields)
            XCTAssertEqual(OpenMontageProductionFlow(job: partial).action, .capturePicture)
            XCTAssertFalse(partial.canConfirmPictureReview)
        }
    }

    func testReferenceFlowContinuesItsIndependentVariantWithoutInheritingPictureApproval() throws {
        let unprepared = try job(["picture_check_status": "verified_existing", "reference_style_available": true])
        XCTAssertEqual(OpenMontageProductionFlow(job: unprepared).action, .chooseStyle)
        let prepared = try job(["picture_check_status": "verified_existing", "reference_style_available": true,
            "style_status": "style_prepared_pending_execution", "style_receipt_path": "/style.json",
            "style_ready_count": 1, "style_matching_policy": "scene_palette_v2_no_rgb_skin_gate"])
        XCTAssertEqual(OpenMontageProductionFlow(job: prepared).action, .applyStyle)
        XCTAssertTrue(prepared.canExecuteStyle)
        let parent = try job(["picture_check_status": "verified_existing", "reference_style_available": true,
            "style_execution_status": "styled_variant_pending_review", "styled_job_id": "child"])
        let flow = OpenMontageProductionFlow(job: parent)
        XCTAssertEqual(flow.action, .openStyleVersion)
        XCTAssertTrue(flow.explanation.contains("单独检查"))
        let child = try job(["is_style_variant": true, "reference_style_available": true])
        XCTAssertEqual(OpenMontageProductionFlow(job: child).action, .capturePicture)
        let rejected = try job(["style_review_status": "style_rejected"])
        XCTAssertEqual(OpenMontageProductionFlow(job: rejected).action, .inspectRecord)
        XCTAssertFalse(rejected.canInspectPicture)
        for field in [["style_status": "preparing"], ["style_execution_status": "started"]] {
            var values: [String: Any] = ["picture_check_status": "verified_existing"]
            values.merge(field) { _, new in new }
            XCTAssertEqual(OpenMontageProductionFlow(job: try job(values)).action, .refresh)
        }
    }

    func testStaleReadbackOffersOnlyRefreshEvenWithExecutableOrExportableCache() throws {
        for cached in [try job(["status": "assembly_plan_ready"]),
                       try job(["picture_check_status": "verified_existing"]),
                       try job(["final_status": "completed", "final_output": "/Film.mp4"])] {
            for state in [OpenMontageJobsReadback.notLoaded, .loading, .failed("Python unavailable")] {
                let flow = OpenMontageProductionFlow(job: cached, readback: state)
                XCTAssertEqual(flow.action, .refresh)
                XCTAssertEqual(flow.stage, "刷新任务")
                XCTAssertFalse(flow.explanation.isEmpty)
            }
        }
    }
}
