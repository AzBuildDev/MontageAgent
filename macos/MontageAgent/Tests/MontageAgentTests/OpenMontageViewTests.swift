import XCTest
@testable import MontageAgent

final class OpenMontageViewTests: XCTestCase {
    func testWordCardColorReadbackKeepsColorAndPlaybackGatesWithoutClaimingAReference() throws {
        let row: [String: Any] = ["is_style_variant": true, "reference_style_available": false,
            "style_comparison_frames": [], "style_framing_policy": "uniform_16_9"]
        let technical = try guidedJob(row)
        XCTAssertTrue(technical.isStyleVariant == true) // Keep the existing color-review requirement.
        XCTAssertEqual(technical.styleVariantSummary, "独立调色副本；原版本保留。")
        XCTAssertFalse(technical.styleFramingSummary.contains("参考"))
        XCTAssertFalse(technical.canConfirmFinal)
        var reference = row;reference["reference_style_available"] = true
        XCTAssertFalse(try guidedJob(reference).isWordCardColorVariant)
        var unknown = row;unknown.removeValue(forKey: "reference_style_available")
        XCTAssertFalse(try guidedJob(unknown).isWordCardColorVariant)
    }
    func testTextureReadbackControlsReadinessWithoutApprovingPictureOrOutput() throws {
        XCTAssertEqual(OpenMontageTexture.allCases.map(\.rawValue), ["none", "subtle_grain"])
        let fields: [String: Any] = ["reference_style_available": true, "picture_check_status": "verified_existing",
            "style_status": "style_prepared_pending_execution", "style_receipt_path": "/prepared.json",
            "style_ready_count": 0, "style_layout_count": 0, "shot_count": 3,
            "style_matching_policy": "scene_palette_v2_no_rgb_skin_gate", "style_framing_policy": "uniform_16_9",
            "style_texture_policy": "subtle_grain", "style_texture_count": 3]
        let ready = try guidedJob(fields)
        XCTAssertTrue(ready.canExecuteStyle)
        XCTAssertTrue(ready.styleTextureSummary.contains("3 个镜头"))
        XCTAssertFalse(ready.canConfirmFinal)
        for change: [String: Any] in [["style_texture_policy": "none"], ["style_texture_policy": "unknown"],
            ["style_texture_count": 2], ["picture_check_status": "pending"], ["style_execution_status": "started"]] {
            var invalid = fields; invalid.merge(change) { _, new in new }
            XCTAssertFalse(try guidedJob(invalid).canExecuteStyle)
        }
        XCTAssertTrue(try guidedJob().styleTextureSummary.contains("历史方案"))
        XCTAssertTrue(OpenMontageTexture.subtleGrain.explanation.contains("不是对参考颗粒的自动测量"))
    }

    func testActivityMessageExplainsOnlyCurrentBusyStateAndNeverClaimsReadiness() throws {
        let states: [OpenMontageJobsReadback] = [.notLoaded, .loading, .ready, .failed("internal_error")]
        for state in states {
            XCTAssertNil(state.activityMessage(isBusy: false))
            let busy = try XCTUnwrap(state.activityMessage(isBusy: true))
            XCTAssertTrue(busy.contains("完成后可继续操作"))
            XCTAssertFalse(busy.contains("已连接"))
            XCTAssertFalse(busy.contains("已批准"))
            XCTAssertFalse(busy.contains("internal_error"))
            XCTAssertEqual(busy.contains("读取已有制作任务"), state == .loading)
            for isBusy in [false, true] {
                let conversation = try XCTUnwrap(state.activityMessage(isBusy: isBusy, conversationRunning: true))
                XCTAssertTrue(conversation.contains("对话任务正在进行"))
                XCTAssertFalse(conversation.contains("读取已有制作任务"))
            }
        }
        XCTAssertTrue(try XCTUnwrap(OpenMontageJobsReadback.loading.activityMessage(isBusy: true))
            .contains("不会重新执行剪辑"))
    }

    func testPreparedMusicDescriptionUsesReceiptRatherThanCurrentDraftOrApproval() throws {
        let cases: [(String, String?, String)] = [
            ("reference_audio", "reduce_vocals", "本地分离后的伴奏候选"),
            ("reference_audio", "full_mix", "未做人声分离"),
            ("reference_audio", "future_treatment", "处理方式未识别"),
            ("registered_library", nil, "曲库配乐"),
            ("provided_music", nil, "你的音乐")]
        for (source, treatment, text) in cases {
            var fields: [String: Any] = ["music_source_kind": source]
            if let treatment { fields["music_reference_audio_treatment"] = treatment }
            let job = try guidedJob(fields)
            XCTAssertTrue(job.musicPreparationDescription.contains(text))
            XCTAssertNil(job.musicApplyStatus)
            XCTAssertNil(job.finalStatus)
        }
        let oldJob = try guidedJob([:])
        XCTAssertTrue(oldJob.musicPreparationDescription.contains("历史回执未记录"))
        let incompleteReference = try guidedJob(["music_source_kind": "reference_audio"])
        XCTAssertTrue(incompleteReference.musicPreparationDescription.contains("处理方式未识别"))
    }

    func testEffectsPreparationAndExecutionNeverReuseAttemptOrPictureApproval() throws {
        let fields: [String: Any] = ["picture_check_status": "verified_existing",
            "effects_preparation_status": "effects_prepared_pending_native_import",
            "effects_receipt_path": "/job/effects-new/operation.json", "effects_prepared_count": 2]
        let prepared = try guidedJob(fields)
        XCTAssertTrue(prepared.canPrepareEffects)
        XCTAssertTrue(prepared.canExecuteEffects)
        for status in ["started", "failed_requires_inspection", "native_effect_variant_pending_review", "effects_variant_pending_review"] {
            var attempted = fields; attempted["effects_execution_status"] = status
            let job = try guidedJob(attempted)
            XCTAssertFalse(job.canExecuteEffects)
            XCTAssertEqual(job.canPrepareEffects, status != "started")
        }
        for extra in [["picture_check_status": "pending"], ["is_effects_variant": true],
                      ["effects_preparation_status": "preparing"], ["style_framing_policy": "follow_reference", "style_layout_count": 2]] as [[String: Any]] {
            var invalid = fields; invalid.merge(extra) { _, new in new }
            XCTAssertFalse(try guidedJob(invalid).canPrepareEffects)
            XCTAssertFalse(try guidedJob(invalid).canExecuteEffects)
        }
        XCTAssertNil(prepared.finalStatus)
    }

    func testEffectsChoicesAreBoundAndOnlyEligibleExplicitSelectionsCompile() throws {
        let job = try guidedJob(["shot_count": 3])
        let choices = OpenMontageEffectsChoices(jobID: job.id, planSHA256: job.planSHA256,
            durationFrames: 12, timelineFPS: 24, choices: [
                .init(afterCut: 1, eligible: true, reason: ""), .init(afterCut: 2, eligible: false, reason: "no handles")])
        XCTAssertTrue(choices.matches(job, duration: 12))
        XCTAssertFalse(choices.matches(job, duration: 24))
        XCTAssertNil(choices.requests(selected: []))
        XCTAssertNil(choices.requests(selected: [2]))
        XCTAssertNil(choices.requests(selected: [1, 2]))
        let data = try JSONEncoder().encode(try XCTUnwrap(choices.requests(selected: [1])))
        let payload = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [[String: Any]])
        XCTAssertEqual(payload.count, 1)
        XCTAssertEqual(payload[0]["duration_frames"] as? Int, 12)
        XCTAssertEqual(payload[0]["after_cut"] as? Int, 1)
        XCTAssertEqual(payload[0]["kind"] as? String, "cross_dissolve")
        let wrong = OpenMontageEffectsChoices(jobID: "other", planSHA256: job.planSHA256,
            durationFrames: 12, timelineFPS: 24, choices: choices.choices)
        XCTAssertFalse(wrong.matches(job, duration: 12))
        let incomplete = OpenMontageEffectsChoices(jobID: job.id, planSHA256: job.planSHA256,
            durationFrames: 12, timelineFPS: 24, choices: [choices.choices[0]])
        XCTAssertFalse(incomplete.matches(job, duration: 12))
    }

    func testEffectChildReviewRequiresAllClipsAndSeparateCompositeObservations() throws {
        var frames: [[String: Any]] = (1...3).flatMap { cut in
            (0..<3).map { index in ["path": "/clip-\(cut)-\(index).png", "cut_index": cut, "record_frame": cut * 24 + index] }
        }
        let composites: [[String: Any]] = (0..<5).map { index in
            ["path": "/effect-\(index).png", "cut_index": 1, "record_frame": 45 + index, "frame_kind": "native_effect"]
        }
        frames += composites
        var fields: [String: Any] = ["shot_count": 3, "is_effects_variant": true, "effects_count": 1,
            "effects_frame_count": 5, "is_style_variant": true, "frame_capture_receipt": "/fresh.json", "picture_frames": frames]
        let job = try guidedJob(fields)
        XCTAssertTrue(job.canConfirmPictureReview)
        XCTAssertFalse(job.canRejectStyle)
        var draft = OpenMontagePictureReviewDraft()
        for frame in try XCTUnwrap(job.pictureFrames).filter({ !$0.isEffectComposite }) {
            draft.observations[frame.path] = "single clip observed"
            draft.confirmedPaths.insert(frame.path)
        }
        XCTAssertEqual(draft.completedShotCount(for: job), 3)
        XCTAssertNil(draft.payload(for: job))
        for frame in try XCTUnwrap(job.pictureFrames).filter(\.isEffectComposite) {
            draft.observations[frame.path] = "actual dissolve composite observed"
            draft.confirmedPaths.insert(frame.path)
        }
        XCTAssertEqual(draft.payload(for: job)?.count, 14)
        fields["picture_frames"] = Array(frames.dropLast())
        XCTAssertFalse(try guidedJob(fields).canConfirmPictureReview)
        fields["picture_frames"] = frames
        fields["is_effects_variant"] = false
        XCTAssertFalse(try guidedJob(fields).canConfirmPictureReview)
    }

    func testTwoFrameDissolveHasFourDistinctSamplesNotAnInventedFifth() throws {
        let clips: [[String: Any]] = (1...2).flatMap { cut in
            (0..<3).map { index in ["path": "/clip-\(cut)-\(index).png", "cut_index": cut, "record_frame": cut * 24 + index] }
        }
        let composites: [[String: Any]] = (0..<4).map { index in
            ["path": "/effect-\(index).png", "cut_index": 1, "record_frame": 45 + index, "frame_kind": "native_effect"]
        }
        let job = try guidedJob(["shot_count": 2, "is_effects_variant": true, "effects_count": 1,
            "effects_frame_count": 4, "frame_capture_receipt": "/fresh.json", "picture_frames": clips + composites])
        XCTAssertTrue(job.canConfirmPictureReview)
        XCTAssertEqual(job.pictureFrames?.filter(\.isEffectComposite).count, 4)
    }

    func testTaskReadbackFailureAndLoadingCannotClaimEmptyWorkspaceOrFreshCache() {
        for phase in [OpenMontageJobsReadback.notLoaded, .loading, .failed("permission wait")] {
            XCTAssertFalse(phase.emptyMessage.contains("尚无项目"))
            XCTAssertNil(phase.notice(hasCachedJobs: false))
            XCTAssertNotNil(phase.notice(hasCachedJobs: true))
        }
        XCTAssertTrue(OpenMontageJobsReadback.ready.emptyMessage.contains("尚无项目"))
        XCTAssertNil(OpenMontageJobsReadback.ready.notice(hasCachedJobs: true))
    }
    func testReferenceFramingIsAnIndependentChoiceAndActualReceiptWins() throws {
        XCTAssertEqual(OpenMontageReferenceFraming.allCases.map(\.rawValue), ["uniform_16_9", "follow_reference", "follow_reference_animation", "follow_reference_position"])
        XCTAssertTrue(OpenMontageReferenceFraming.uniform16x9.explanation.contains("不复制灰底小画框"))
        XCTAssertTrue(OpenMontageReferenceFraming.uniform16x9.explanation.contains("有限 SDR 参考配色在独立风格版本"))
        XCTAssertTrue(OpenMontageReferenceFraming.uniform16x9.explanation.contains("基础组装不自动调色"))
        XCTAssertTrue(OpenMontageReferenceFraming.followReference.explanation.contains("移除边缘主体"))
        let historical = try guidedJob()
        XCTAssertTrue(historical.styleFramingSummary.contains("历史方案"))
        let uniform = try guidedJob(["reference_style_available": true, "picture_check_status": "verified_existing",
            "style_status": "style_prepared_pending_execution", "style_receipt_path": "/prepared.json",
            "style_ready_count": 18, "style_layout_count": 0,
            "style_matching_policy": "scene_palette_v2_no_rgb_skin_gate", "style_framing_policy": "uniform_16_9"])
        XCTAssertTrue(uniform.canExecuteStyle)
        XCTAssertTrue(uniform.styleFramingSummary.contains("统一 16:9"))
        XCTAssertNil(uniform.finalStatus)
        let contradictory = try guidedJob(["reference_style_available": true, "picture_check_status": "verified_existing",
            "style_status": "style_prepared_pending_execution", "style_receipt_path": "/prepared.json",
            "style_ready_count": 18, "style_layout_count": 3, "style_layout_status": "prepared_pending_native_execution",
            "style_matching_policy": "scene_palette_v2_no_rgb_skin_gate", "style_framing_policy": "uniform_16_9"])
        XCTAssertFalse(contradictory.canExecuteStyle)
        XCTAssertFalse(contradictory.canCreateStyleAfterFailure)
        let reference = try guidedJob(["style_framing_policy": "follow_reference"])
        XCTAssertTrue(reference.styleFramingSummary.contains("跟随参考画幅"))
        XCTAssertFalse(reference.canExecuteStyle)
        XCTAssertFalse(reference.canConfirmFinal)
    }

    func testAnimatedReferenceChoiceNeedsFreshPreparationAndBlocksUnboundSpeedOrEffects() throws {
        let fields: [String: Any] = ["reference_style_available": true, "picture_check_status": "verified_existing",
            "style_status": "style_prepared_pending_execution", "style_receipt_path": "/prepared.json",
            "style_ready_count": 0, "style_layout_count": 1, "style_layout_status": "prepared_pending_native_execution",
            "style_matching_policy": "scene_palette_v2_no_rgb_skin_gate", "style_framing_policy": "follow_reference_animation"]
        let ready = try guidedJob(fields)
        XCTAssertTrue(ready.canExecuteStyle)
        XCTAssertFalse(ready.canPrepareRetimes)
        XCTAssertFalse(ready.canPrepareEffects)
        XCTAssertFalse(ready.canConfirmFinal)
        XCTAssertTrue(ready.styleFramingSummary.contains("不复原任意移动"))
        for changed: [String: Any] in [["style_layout_status": "pending"], ["style_framing_policy": "unknown"],
            ["is_retime_variant": true], ["picture_check_status": "pending"]] {
            var invalid = fields; invalid.merge(changed) { _, new in new }
            XCTAssertFalse(try guidedJob(invalid).canExecuteStyle)
        }
        XCTAssertTrue(OpenMontageReferenceFraming.followReferenceAnimation.explanation.contains("三个测量样本"))
        XCTAssertTrue(OpenMontageReferenceFraming.followReferencePosition.explanation.contains("输出空间平移"))
        XCTAssertTrue(OpenMontageReferenceFraming.followReferencePosition.explanation.contains("画框与遮罩共用原生路径"))
    }

    func testTextureSummaryUsesActualPictureCheckWithoutGrantingFinalApproval() throws {
        let fields: [String: Any] = ["style_texture_policy": "subtle_grain", "style_texture_count": 2,
            "picture_check_status": "verified_existing"]
        let checked = try guidedJob(fields)
        XCTAssertTrue(checked.styleTextureSummary.contains("当前画面检查已完成"))
        XCTAssertFalse(checked.styleTextureSummary.contains("仍需画面检查"))
        XCTAssertFalse(checked.canConfirmFinal)
        var pending = fields; pending["picture_check_status"] = "pending"
        XCTAssertTrue(try guidedJob(pending).styleTextureSummary.contains("仍需画面检查"))
    }

    func testThreeMusicSourcesRequireTheirOwnInputWithoutReusingAnotherChoice() {
        XCTAssertEqual(Set(OpenMontageMusicSource.allCases.map(\.rawValue)), ["recommended", "reference", "provided"])
        var draft = OpenMontageMusicDraft(path: "/my.wav", startMode: "manual", offsetSeconds: 8,
            fadeInSeconds: 0.25, fadeOutSeconds: 1.5, targetLUFS: -20)
        XCTAssertNotNil(draft.options(duration: 15))
        draft.selectSource(.reference)
        XCTAssertEqual(draft.path, "")
        XCTAssertEqual(draft.startMode, "from_start")
        XCTAssertEqual(draft.offsetSeconds, 0)
        XCTAssertNil(draft.options(duration: 15))
        draft.referenceRightsConfirmed = true
        draft.removeReferenceVocals = true
        XCTAssertNotNil(draft.options(duration: 15))
        XCTAssertFalse(draft.loop)
        XCTAssertEqual(draft.fadeInSeconds, 0.25)
        XCTAssertEqual(draft.fadeOutSeconds, 1.5)
        XCTAssertEqual(draft.targetLUFS, -20)
        draft.selectSource(.recommended)
        XCTAssertFalse(draft.referenceRightsConfirmed)
        XCTAssertFalse(draft.removeReferenceVocals)
        XCTAssertNil(draft.options(duration: 15))
        draft.path = "/library.wav"
        draft.selectSource(.provided)
        XCTAssertEqual(draft.path, "")
        XCTAssertNil(draft.options(duration: 15))
    }

    func testLibrarySelectionUsesRegisteredDataAndChangesOnlyDraftPath() throws {
        let value = """
        {"tracks":[{"name":"winter.wav","path":"/library/winter.wav","duration_seconds":45,"metadata":{"title":"Winter","credit":"Composer CC BY","description":"Artist describes slow piano"}}]}
        """
        let library = try JSONDecoder().decode(OpenMontageMusicLibrary.self, from: Data(value.utf8))
        let track = try XCTUnwrap(library.tracks.first)
        XCTAssertEqual(track.displayName, "Winter")
        XCTAssertEqual(track.rightsNote, "Composer CC BY")
        var draft = OpenMontageMusicDraft(path: "/old.wav", startMode: "manual", offsetSeconds: 2,
            loop: false, fadeInSeconds: 0.25, fadeOutSeconds: 1.25, targetLUFS: -20)
        let before = draft.options(duration: 15)
        draft.selectLibraryTrack(track)
        XCTAssertEqual(draft.path, track.path)
        XCTAssertEqual(draft.options(duration: 15), before)
        XCTAssertFalse(draft.loop)
    }

    func testUnregisteredMusicDoesNotInventRightsTitleOrDuration() throws {
        let value = """
        {"tracks":[{"name":"unknown.wav","path":"/library/unknown.wav","duration_seconds":null,"metadata":{}}]}
        """
        let track = try XCTUnwrap(JSONDecoder().decode(OpenMontageMusicLibrary.self, from: Data(value.utf8)).tracks.first)
        XCTAssertEqual(track.displayName, "unknown.wav")
        XCTAssertTrue(track.rightsNote.contains("尚未登记"))
        XCTAssertNil(track.durationSeconds)
        XCTAssertNil(track.metadata.description)
    }
    private func guidedJob(_ overrides: [String: Any] = [:]) throws -> OpenMontageJob {
        var value: [String: Any] = ["job_id": "guided", "plan_path": "/assembly-plan.json", "plan_sha256": "sha",
            "status": "assembled_pending_audio_render", "shot_count": 1, "duration_seconds": 15,
            "deferred_components": [], "semantic_confirmation_required": false]
        value.merge(overrides) { _, new in new }
        return try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: value))
    }

    func testOfficialDeliveryRecoveryOnlyOffersBoundPreparedMusic() throws {
        let base: [String: Any] = ["resolve_backend": "blackmagic-official-stdio-v1", "official_recovered_delivery": true,
            "picture_check_status": "verified_existing", "music_apply_status": "soundtrack_applied_pending_listening_render"]
        let ready = try guidedJob(base)
        XCTAssertTrue(ready.canRenderFinal)
        var pending = base; pending["final_status"] = "publication_recovery_pending"
        let recovering = try guidedJob(pending)
        XCTAssertEqual(OpenMontageProductionFlow(job: recovering).action, .recoverFinalPublication)
        pending["final_status"] = "publication_recovery_blocked"
        let blocked = try guidedJob(pending)
        XCTAssertFalse(blocked.canRenderFinal)
        XCTAssertEqual(OpenMontageProductionFlow(job: blocked).action, .inspectRecord)
        pending["final_status"] = NSNull(); pending["official_recovered_delivery"] = false
        XCTAssertFalse(try guidedJob(pending).canRenderFinal)
    }

    func testOfficialTaskDoesNotOfferUnmigratedLegacyFeatures() throws {
        let job = try guidedJob(["resolve_backend":"blackmagic-official-stdio-v1",
            "picture_check_status":"verified_existing", "reference_style_available":true,
            "project_name":"p", "timeline_name":"t", "project_id":"pid", "working_timeline_id":"tid"])
        XCTAssertTrue(job.canRenderPreview, "picture approval remains available for supported official delivery")
        XCTAssertFalse(job.canOpenWorkingCopy)
        XCTAssertFalse(job.canPrepareStyle)
        XCTAssertFalse(job.canPrepareRetimes)
        XCTAssertFalse(job.canPrepareEffects)
        XCTAssertFalse(job.canPrepareEnergyRhythm)
    }

    func testRecoveryAdvicePreservesUnknownCauseAndExistingActionGates() throws {
        let failed = try guidedJob(["status": "execution_failed_requires_inspection", "execution_record_path": "/attempt.json"])
        XCTAssertTrue(try XCTUnwrap(failed.recoveryAdvice).detail.contains("没有保存具体错误"))
        XCTAssertEqual(failed.recoveryAdvice?.recordPath, "/attempt.json")
        XCTAssertFalse(failed.canExecute)
        XCTAssertFalse(failed.canRenderFinal)
        let described = try guidedJob(["status": "execution_failed_requires_inspection", "execution_failure_message": "Resolve not connected"])
        XCTAssertEqual(described.recoveryAdvice?.detail, "Resolve not connected")
        let started = try guidedJob(["status": "execution_started"])
        XCTAssertTrue(try XCTUnwrap(started.recoveryAdvice).detail.contains("不能据此判断进程仍在运行"))
        XCTAssertFalse(started.canExecute)
        XCTAssertNil(try guidedJob(["status": "assembly_plan_ready"]).recoveryAdvice)
        XCTAssertNil(try guidedJob(["final_status": "completed"]).recoveryAdvice)
    }

    func testFinalFailureRecoveryKeepsReinspectionAndExplicitNewOutputSeparate() throws {
        let failed = try guidedJob(["picture_check_status": "verified_existing", "final_status": "failed_requires_inspection",
                                   "final_can_reinspect": true, "final_receipt_path": "/operation.json"])
        XCTAssertTrue(try XCTUnwrap(failed.recoveryAdvice).detail.contains("不重新渲染"))
        XCTAssertTrue(failed.canReinspectFinal)
        XCTAssertTrue(failed.canRenderFinal, "explicit rendering still writes a separate new output; recovery must not remove this capability")
        XCTAssertFalse(failed.canConfirmFinal)
        let old = try guidedJob(["final_status": "failed_requires_inspection"])
        XCTAssertTrue(try XCTUnwrap(old.recoveryAdvice).detail.contains("没有可用的重检绑定"))
        XCTAssertFalse(old.canReinspectFinal)
    }

    func testMusicAndStyleRecoveryAdviceDoesNotCreateNewActionPermission() throws {
        let music = try guidedJob(["music_apply_status": "failed_requires_inspection", "music_apply_receipt_path": "/music/operation.json"])
        XCTAssertEqual(music.recoveryAdvice?.recordPath, "/music/operation.json")
        XCTAssertTrue(try XCTUnwrap(music.recoveryAdvice).detail.contains("不重复导入"))
        XCTAssertFalse(music.canApplyMusic)
        XCTAssertFalse(music.canRenderFinal)
        let style = try guidedJob(["style_execution_status": "failed_requires_inspection", "style_execution_receipt_path": "/style/operation.json"])
        XCTAssertEqual(style.recoveryAdvice?.recordPath, "/style/operation.json")
        XCTAssertFalse(style.canExecuteStyle)
        XCTAssertFalse(style.canCreateStyleAfterFailure)
        let rejected = try guidedJob(["style_review_status": "style_rejected", "is_style_variant": true])
        XCTAssertTrue(try XCTUnwrap(rejected.recoveryAdvice).title.contains("未被采用"))
        XCTAssertFalse(rejected.canInspectPicture)
        XCTAssertFalse(rejected.canRenderFinal)
    }

    func testWorkbenchFollowsNewestWithoutHidingOtherVersionsOrChangingReceipts() throws {
        let old = try guidedJob(["job_id": "old", "final_status": "completed"])
        let latest = try guidedJob(["job_id": "latest"])
        let newer = try guidedJob(["job_id": "newer", "reference_style_available": true])
        var selection = OpenMontageWorkbenchSelection()
        XCTAssertNil(selection.current(in: []))
        XCTAssertEqual(selection.current(in: [old, latest]), latest)
        XCTAssertEqual(selection.current(in: [old, latest, newer]), newer)
        selection.select(old.id, in: [old, latest, newer])
        XCTAssertEqual(selection.current(in: [old, latest, newer]), old)
        XCTAssertEqual(selection.pinnedJobID, "old")
        XCTAssertFalse(old.canCreateMusicVersion)
        XCTAssertFalse(latest.canConfirmFinal)
        XCTAssertEqual(old.finalStatus, "completed")
        XCTAssertNil(newer.finalStatus)
        XCTAssertTrue(newer.workbenchTitle.contains("参考复刻"))
        XCTAssertTrue(latest.workbenchTitle.contains("素材剪辑"))
        selection.reset()
        XCTAssertEqual(selection.current(in: [old, latest, newer]), newer)
    }

    func testWorkbenchPinnedFailedJobDoesNotJumpWhenNewJobsArrive() throws {
        let failed = try guidedJob(["job_id": "failed", "status": "execution_failed_requires_inspection"])
        let latest = try guidedJob(["job_id": "latest"])
        let newer = try guidedJob(["job_id": "newer"])
        var selection = OpenMontageWorkbenchSelection()
        selection.select(failed.id, in: [failed, latest])
        selection.reconcile([failed, latest, newer])
        XCTAssertEqual(selection.current(in: [failed, latest, newer]), failed)
        XCTAssertTrue(failed.workbenchTitle.contains("未完成"))
        XCTAssertFalse(failed.canExecute)
        selection.select("not-present", in: [failed, latest, newer])
        XCTAssertEqual(selection.current(in: [failed, latest, newer]), failed)
        selection.select(newer.id, in: [failed, latest, newer])
        XCTAssertNil(selection.pinnedJobID)
        XCTAssertEqual(selection.current(in: [failed, latest, newer]), newer)
    }

    func testWorkbenchRemovedSelectionCannotReturnAsGhostAndWorkspaceResetFollowsNewRoot() throws {
        let old = try guidedJob(["job_id": "old", "plan_path": "/first/plan.json"])
        let latest = try guidedJob(["job_id": "latest"])
        var selection = OpenMontageWorkbenchSelection()
        selection.select(old.id, in: [old, latest])
        selection.reconcile([latest])
        XCTAssertNil(selection.pinnedJobID)
        XCTAssertEqual(selection.current(in: [old, latest]), latest)
        selection.select(old.id, in: [old, latest])
        selection.reset()
        let differentWorkspace = try guidedJob(["job_id": "new-root", "plan_path": "/second/plan.json"])
        XCTAssertEqual(selection.current(in: [differentWorkspace]), differentWorkspace)
        selection.reconcile([])
        XCTAssertNil(selection.current(in: []))
        XCTAssertNil(selection.pinnedJobID)
    }

    func testOptionalSubtitleAndEndTagDoNotPretendToBlockCompletedOutput() throws {
        XCTAssertNil(try guidedJob().deferredComponentsSummary)
        let complete = try guidedJob(["final_status": "completed", "deferred_components": ["subtitles", "end_tag"]])
        XCTAssertEqual(complete.deferredComponentsSummary, "可选项：字幕、片尾（不阻塞导出）")
        XCTAssertTrue(complete.statusLabel.contains("确认"))
        let mixed = try guidedJob(["deferred_components": ["music", "end_tag", "render"]])
        XCTAssertTrue(try XCTUnwrap(mixed.deferredComponentsSummary).contains("画面组装未包含：music、render"))
        XCTAssertFalse(try XCTUnwrap(mixed.deferredComponentsSummary).contains("待完成"))
        XCTAssertEqual(mixed.deferredComponents, ["music", "end_tag", "render"])
    }

    func testInlineMusicClosesOnTaskScopeChangeButNotSameTaskRefresh() throws {
        let old = try guidedJob(["job_id": "old"])
        let latest = try guidedJob(["job_id": "latest"])
        let newer = try guidedJob(["job_id": "newer"])
        var selection = OpenMontageWorkbenchSelection()
        selection.toggleMusic(for: latest.id)
        selection.reconcile([old, latest])
        XCTAssertEqual(selection.musicJobID, latest.id)
        selection.select(latest.id, in: [old, latest])
        XCTAssertEqual(selection.musicJobID, latest.id)
        selection.select(old.id, in: [old, latest])
        XCTAssertNil(selection.musicJobID)
        selection.toggleMusic(for: old.id)
        selection.toggleMusic(for: old.id)
        XCTAssertNil(selection.musicJobID)
        selection.toggleMusic(for: old.id)
        selection.reset()
        XCTAssertNil(selection.musicJobID)
        selection.toggleMusic(for: latest.id)
        selection.reconcile([old, latest, newer])
        XCTAssertNil(selection.musicJobID)
        selection.toggleMusic(for: newer.id)
        selection.reconcile([])
        XCTAssertNil(selection.musicJobID)
        XCTAssertFalse(newer.canApplyMusic)
    }

    func testExportedSilentPictureRequiresIndependentMusicVersionAndNeverDirectImport() throws {
        let music: [String: Any] = ["picture_check_status": "verified_existing",
            "music_status": "soundtrack_ready_for_listening", "soundtrack_path": "/music.wav",
            "music_receipt_path": "/operation.json", "music_loop": false]
        XCTAssertTrue(try guidedJob(music).canApplyMusic)
        for state in ["completed", "rendered_pending_review"] {
            let exported = try guidedJob(music.merging(["final_status": state, "final_audio_mode": "picture_only"]) { _, new in new })
            XCTAssertTrue(exported.canCreateMusicVersion)
            XCTAssertFalse(exported.canPrepareMusic)
            XCTAssertFalse(exported.canApplyMusic)
            XCTAssertFalse(exported.canPrepareEnergyRhythm)
        }
        for changes: [String: Any] in [["final_status": "started"], ["final_status": "failed_requires_inspection"],
            ["final_status": "completed", "final_audio_mode": "prepared_music"],
            ["final_status": "completed", "final_audio_mode": "picture_only", "picture_check_status": "pending"],
            ["final_status": "completed", "final_audio_mode": "picture_only", "music_apply_status": "failed_requires_inspection"]] {
            let job = try guidedJob(music.merging(changes) { _, new in new })
            XCTAssertFalse(job.canCreateMusicVersion)
            XCTAssertFalse(job.canApplyMusic)
        }
    }

    func testExportedSoundtrackAndEffectsOfferIndependentMusicCopyOnlyWithCurrentBinding() throws {
        for effects in [false, true] {
            for status in ["completed", "rendered_pending_review"] {
                let values: [String: Any] = ["picture_check_status": "verified_existing",
                    "final_status": status, "final_audio_mode": "prepared_music", "is_effects_variant": effects,
                    "music_apply_status": "soundtrack_applied_pending_listening_render"]
                let job = try guidedJob(values)
                XCTAssertTrue(job.canCreateMusicVersion)
                XCTAssertFalse(job.canApplyMusic)
                XCTAssertFalse(job.canPrepareMusic)
                XCTAssertFalse(job.canPrepareEnergyRhythm)
                XCTAssertTrue(job.musicVersionConfirmation.contains("只移除新副本"))
                XCTAssertTrue(job.musicVersionConfirmation.contains("保留镜头、转场、调色和画幅"))
                for invalid: [String: Any] in [["picture_check_status": "pending"],
                    ["music_apply_status": "failed_requires_inspection"], ["music_apply_status": "started"],
                    ["final_status": "rendered_pending_inspection"], ["final_audio_mode": "unknown"]] {
                    XCTAssertFalse(try guidedJob(values.merging(invalid) { _, new in new }).canCreateMusicVersion)
                }
            }
        }
        let silent = try guidedJob(["picture_check_status": "verified_existing", "final_status": "completed",
            "final_audio_mode": "picture_only", "is_effects_variant": true])
        XCTAssertTrue(silent.canCreateMusicVersion)
        XCTAssertTrue(silent.musicVersionConfirmation.contains("新副本保持无声"))
        XCTAssertFalse(silent.musicVersionConfirmation.contains("移除"))
    }

    func testEffectMusicChildSummaryKeepsEffectsButDoesNotClaimOldMusicOrApproval() throws {
        let child = try guidedJob(["is_effects_variant": true, "is_style_variant": true,
            "revision_parent_job_id": "original"])
        XCTAssertTrue(child.styleVariantSummary.contains("保留上一版画面与转场"))
        XCTAssertFalse(child.styleVariantSummary.contains("已有配乐"))
        XCTAssertFalse(child.canCreateMusicVersion)
        XCTAssertFalse(child.canConfirmFinal)
    }

    func testMusicVersionStartsUnapprovedAndPreservesStyleWithoutPretendingNewApplication() throws {
        let child = try guidedJob(["revision_parent_job_id": "old", "is_style_variant": true,
                                   "picture_check_status": "pending"])
        XCTAssertEqual(child.revisionParentJobID, "old")
        XCTAssertTrue(child.canInspectPicture)
        XCTAssertTrue(child.canPrepareMusic)
        XCTAssertFalse(child.canRenderFinal)
        XCTAssertFalse(child.canCreateMusicVersion)
        XCTAssertFalse(child.canConfirmFinal)
        XCTAssertFalse(child.canRejectStyle)
        XCTAssertTrue(child.styleVariantSummary.contains("保留上一版参考画面"))
        XCTAssertFalse(child.styleVariantSummary.contains("已有独立"))
        let complete = try guidedJob(["revision_parent_job_id": "old", "is_style_variant": true, "final_status": "completed"])
        XCTAssertTrue(complete.styleVariantSummary.contains("已有独立的画面和播放确认"))
        XCTAssertFalse(complete.styleVariantSummary.contains("需重新检查"))
    }

    func testNextStepDistinguishesPreparationPictureMusicExportAndPlayback() throws {
        XCTAssertTrue(try guidedJob(["status": "assembly_plan_ready"]).nextStepHint.contains("确认方案"))
        XCTAssertTrue(try guidedJob().nextStepHint.contains("提取画面"))
        let frames = (0..<3).map { ["path": "/frame-\($0).png", "cut_index": 1, "record_frame": $0] as [String: Any] }
        XCTAssertTrue(try guidedJob(["picture_frames": frames, "frame_capture_receipt": "/frames/operation.json"]).nextStepHint.contains("填写观察"))
        XCTAssertTrue(try guidedJob(["picture_check_status": "verified_existing"]).nextStepHint.contains("无声"))
        XCTAssertTrue(try guidedJob(["picture_check_status": "verified_existing", "music_status": "soundtrack_ready_for_listening",
            "soundtrack_path": "/music.wav", "music_receipt_path": "/music/operation.json"]).nextStepHint.contains("试听已准备"))
        XCTAssertTrue(try guidedJob(["picture_check_status": "verified_existing", "music_apply_status": "soundtrack_applied_pending_listening_render"]).nextStepHint.contains("导出带配乐"))
        for mode in ["picture_only", "prepared_music"] {
            let pending = try guidedJob(["final_status": "rendered_pending_review", "final_output": "/Film.mp4",
                "final_receipt_path": "/final/operation.json", "final_audio_mode": mode])
            XCTAssertTrue(pending.nextStepHint.contains(mode == "picture_only" ? "完整无声" : "听完配乐"))
            XCTAssertFalse(pending.nextStepHint.contains("已完成"))
        }
        XCTAssertTrue(try guidedJob(["final_status": "completed"]).nextStepHint.hasPrefix("已完成"))
    }

    func testNextStepNeverPromotesFailedActiveRejectedOrIncompleteReadback() throws {
        for state in ["execution_failed_requires_inspection", "partial_execution_requires_inspection", "unknown"] {
            let job = try guidedJob(["status": state])
            XCTAssertTrue(job.nextStepHint.contains("不要重复"))
            XCTAssertFalse(job.nextStepHint.contains("已完成"))
        }
        XCTAssertTrue(try guidedJob(["status": "execution_started"]).nextStepHint.contains("不重复生成"))
        XCTAssertTrue(try guidedJob(["music_apply_status": "failed_requires_inspection"]).nextStepHint.contains("不重复导入"))
        for state in ["started", "reinspecting"] {
            XCTAssertTrue(try guidedJob(["final_status": state]).nextStepHint.contains("等待"))
        }
        let failed = try guidedJob(["final_status": "failed_requires_inspection", "final_can_reinspect": true,
            "final_receipt_path": "/final/operation.json"])
        XCTAssertTrue(failed.nextStepHint.contains("不会重新渲染"))
        XCTAssertFalse(failed.canConfirmFinal)
        XCTAssertTrue(try guidedJob(["final_status": "rendered_pending_review"]).nextStepHint.contains("信息不足"))
        let rejected = try guidedJob(["style_review_status": "style_rejected", "final_status": "completed"])
        XCTAssertTrue(rejected.nextStepHint.contains("原任务"))
        XCTAssertFalse(rejected.canRenderFinal)
    }

    func testStyleSummaryUsesActualAppliedColorAndLayoutNotPreparedCounts() throws {
        func summary(color: Bool, layout: Bool?, complete: Bool = false) throws -> String {
            var frame: [String: Any] = ["path": "/after.png", "before_path": "/before.png", "reference_path": "/ref.png", "applied": color]
            if let layout { frame["layout_applied"] = layout }
            return try guidedJob(["is_style_variant": true, "style_comparison_frames": [frame],
                "style_layout_count": 3, "style_ready_count": 18,
                "final_status": complete ? "completed" : "rendered_pending_review"]).styleVariantSummary
        }
        XCTAssertTrue(try summary(color: true, layout: true).contains("配色与画幅"))
        XCTAssertTrue(try summary(color: false, layout: true).contains("画幅布局"))
        XCTAssertTrue(try summary(color: true, layout: nil).contains("参考配色副本"))
        XCTAssertFalse(try summary(color: false, layout: nil).contains("配色与画幅"))
        XCTAssertTrue(try summary(color: true, layout: true, complete: true).contains("已有独立的画面和播放确认"))
        XCTAssertFalse(try summary(color: true, layout: true).contains("下一步"))
        XCTAssertFalse(try summary(color: true, layout: true).contains("确认后再导出"))
    }

    func testStyleSummaryLeavesStageGuidanceToNextStepWithoutPromotingPlaybackApproval() throws {
        let pending = try guidedJob(["is_style_variant": true, "picture_check_status": "verified_existing",
            "final_status": "rendered_pending_review", "final_output": "/Film.mp4",
            "final_receipt_path": "/final/operation.json", "final_audio_mode": "prepared_music"])
        XCTAssertTrue(pending.nextStepHint.contains("听完配乐"))
        XCTAssertEqual(pending.styleVariantSummary, "独立参考风格副本；原版本保留。")
        XCTAssertFalse(pending.styleVariantSummary.contains("确认后再导出"))
        XCTAssertFalse(pending.styleVariantSummary.contains("已有独立的画面和播放确认"))
        XCTAssertEqual(pending.finalStatus, "rendered_pending_review")
        for state in ["started", "reinspecting"] {
            let active = try guidedJob(["is_style_variant": true, "final_status": state])
            XCTAssertTrue(active.nextStepHint.contains("等待"))
            XCTAssertEqual(active.styleVariantSummary, "独立参考风格副本；原版本保留。")
            XCTAssertFalse(active.canConfirmFinal)
        }
        let failed = try guidedJob(["is_style_variant": true, "final_status": "failed_requires_inspection",
            "final_can_reinspect": true, "final_receipt_path": "/final/operation.json"])
        XCTAssertTrue(failed.nextStepHint.contains("不会重新渲染"))
        XCTAssertEqual(failed.styleVariantSummary, "独立参考风格副本；原版本保留。")
        XCTAssertFalse(failed.canConfirmFinal)
        let rejected = try guidedJob(["is_style_variant": true, "style_review_status": "style_rejected"])
        XCTAssertTrue(rejected.nextStepHint.contains("回到原任务"))
        XCTAssertFalse(rejected.canRenderFinal)
        let unchecked = try guidedJob(["is_style_variant": true])
        XCTAssertTrue(unchecked.nextStepHint.contains("提取画面"))
        let checked = try guidedJob(["is_style_variant": true, "picture_check_status": "verified_existing"])
        XCTAssertTrue(checked.nextStepHint.contains("选择本地配乐"))
    }

    func testMusicVersionSummaryNeverAsksToRepeatCompletedPreparation() throws {
        for state in ["started", "reinspecting", "rendered_pending_review", "failed_requires_inspection"] {
            let job = try guidedJob(["revision_parent_job_id": "parent", "final_status": state,
                "picture_check_status": "verified_existing", "final_audio_mode": "prepared_music",
                "final_output": "/Film.mp4", "final_receipt_path": "/operation.json"])
            XCTAssertEqual(job.musicVersionSummary, "独立配乐版本，保留上一版画面；原时间线和成片不变。")
            XCTAssertEqual(job.styleVariantSummary, job.musicVersionSummary)
            XCTAssertFalse(job.musicVersionSummary.contains("需重新检查"))
            XCTAssertFalse(job.musicVersionSummary.contains("已有独立的画面和播放确认"))
            XCTAssertFalse(job.nextStepHint.contains("已完成"))
            if state == "rendered_pending_review" {
                XCTAssertTrue(job.nextStepHint.contains("听完配乐"))
            }
        }
        let styled = try guidedJob(["revision_parent_job_id": "parent", "is_style_variant": true])
        XCTAssertEqual(styled.musicVersionSummary, "独立配乐版本，保留上一版参考画面；原时间线和成片不变。")
        let completed = try guidedJob(["revision_parent_job_id": "parent", "final_status": "completed"])
        XCTAssertTrue(completed.musicVersionSummary.contains("已有独立的画面和播放确认"))
    }

    func testEnergyRhythmRequiresCurrentCheckedIdeaMusicAndNeverRetimesReference() throws {
        let data = """
        {"jobs":[{"job_id":"job","plan_path":"/assembly-plan.json","plan_sha256":"sha","status":"assembled_pending_audio_render","shot_count":3,"duration_seconds":7.2,"deferred_components":[],"semantic_confirmation_required":false,"picture_check_status":"verified_existing","music_status":"soundtrack_ready_for_listening","soundtrack_path":"/music.wav","music_receipt_path":"/operation.json","music_loop":false}]}
        """
        func job(_ raw: String) throws -> OpenMontageJob {
            try JSONDecoder().decode(OpenMontageJobList.self, from: Data(raw.utf8)).jobs[0]
        }
        XCTAssertTrue(try job(data).canPrepareEnergyRhythm)
        for changed in [data.replacingOccurrences(of: "verified_existing", with: "pending"),
                        data.replacingOccurrences(of: "soundtrack_ready_for_listening", with: "preparing"),
                        data.replacingOccurrences(of: "assembled_pending_audio_render", with: "assembly_plan_ready"),
                        data.replacingOccurrences(of: ",\"music_receipt_path\":\"/operation.json\"", with: ""),
                        data.replacingOccurrences(of: "\"music_status\":", with: "\"reference_style_available\":true,\"music_status\":"),
                        data.replacingOccurrences(of: "\"music_status\":", with: "\"is_style_variant\":true,\"music_status\":"),
                        data.replacingOccurrences(of: "\"music_status\":", with: "\"is_effects_variant\":true,\"music_status\":"),
                        data.replacingOccurrences(of: "\"music_loop\":false", with: "\"music_loop\":true"),
                        data.replacingOccurrences(of: ",\"music_loop\":false", with: ""),
                        data.replacingOccurrences(of: "\"music_status\":", with: "\"music_apply_status\":\"started\",\"music_status\":") ] {
            XCTAssertFalse(try job(changed).canPrepareEnergyRhythm)
        }
    }

    func testEnergyVariantDecodesChangesAndPrefillsExactManualMusicWithoutGrantingExecution() throws {
        let data = """
        {"jobs":[{"job_id":"new","plan_path":"/assembly-plan.json","plan_sha256":"newsha","status":"assembly_plan_ready","shot_count":3,"duration_seconds":7.2,"deferred_components":[],"semantic_confirmation_required":false,"rhythm_source_job_id":"original","rhythm_changes":[{"boundary_index":1,"old_seconds":2.4,"new_seconds":2,"energy_step_lufs":12}],"rhythm_music_request":{"source_path":"/owned.wav","offset_seconds":1.25,"fade_in_seconds":0.1,"fade_out_seconds":0.2,"target_lufs":-18}}]}
        """
        let job = try JSONDecoder().decode(OpenMontageJobList.self, from: Data(data.utf8)).jobs[0]
        XCTAssertEqual(job.rhythmSourceJobID, "original")
        XCTAssertEqual(job.rhythmChanges?.first?.newSeconds, 2)
        XCTAssertTrue(job.canExecute) // This only exposes a separate execution confirmation.
        XCTAssertFalse(job.canInspectPicture)
        XCTAssertFalse(job.canApplyMusic)
        XCTAssertFalse(job.canPrepareEnergyRhythm)
        XCTAssertFalse(job.canConfirmFinal)
        let draft = try XCTUnwrap(job.rhythmMusicRequest?.draft)
        XCTAssertEqual(draft.path, "/owned.wav")
        XCTAssertEqual(draft.startMode, "manual")
        XCTAssertFalse(draft.loop)
        XCTAssertEqual(draft.options(duration: 7.2)?["offset_seconds"], .number(1.25))
        XCTAssertEqual(draft.options(duration: 7.2)?["fade_out_seconds"], .number(0.2))
    }

    func testStyleExecutionIsExplicitOneShotAndNeverInheritsPictureApproval() throws {
        let data = """
        {"jobs":[{"job_id":"job","plan_path":"/workspace/assembly-plan.json","plan_sha256":"sha","status":"assembled_pending_audio_render","shot_count":1,"duration_seconds":15,"deferred_components":[],"semantic_confirmation_required":false,"picture_check_status":"verified_existing","reference_style_available":true,"style_status":"style_prepared_pending_execution","style_receipt_path":"/style/operation.json","style_ready_count":1,"style_total_count":1,"style_matching_policy":"scene_palette_v2_no_rgb_skin_gate"}]}
        """
        func job(_ raw: String) throws -> OpenMontageJob {
            try JSONDecoder().decode(OpenMontageJobList.self, from: Data(raw.utf8)).jobs[0]
        }
        XCTAssertTrue(try job(data).canExecuteStyle)
        let pendingLayout = data.replacingOccurrences(of: "\"style_total_count\":1", with: "\"style_total_count\":1,\"style_layout_count\":3,\"style_layout_status\":\"prepared_pending_bridge_validation\"")
        let measured = try job(pendingLayout)
        XCTAssertEqual(measured.styleLayoutCount, 3)
        XCTAssertTrue(measured.canPrepareStyle)
        XCTAssertFalse(measured.canExecuteStyle)
        XCTAssertFalse(measured.canCreateStyleAfterFailure)
        XCTAssertFalse(measured.canConfirmFinal)
        for changed in [data.replacingOccurrences(of: "verified_existing", with: "pending"),
            data.replacingOccurrences(of: "\"style_ready_count\":1", with: "\"style_ready_count\":0"),
            data.replacingOccurrences(of: "\"style_total_count\":1", with: "\"style_total_count\":1,\"is_style_variant\":true"),
            data.replacingOccurrences(of: "\"style_total_count\":1", with: "\"style_total_count\":1,\"music_apply_status\":\"started\""),
            data.replacingOccurrences(of: "style_prepared_pending_execution", with: "preparing")] {
            XCTAssertFalse(try job(changed).canExecuteStyle)
        }
        for state in ["started", "failed_requires_inspection", "styled_variant_pending_review", "style_rejected"] {
            let attempted = try job(data.replacingOccurrences(of: "\"style_total_count\":1", with: "\"style_total_count\":1,\"style_execution_status\":\"\(state)\""))
            XCTAssertFalse(attempted.canExecuteStyle)
            XCTAssertEqual(attempted.canPrepareStyle, ["failed_requires_inspection", "style_rejected"].contains(state))
            XCTAssertEqual(attempted.canCreateStyleAfterFailure, ["failed_requires_inspection", "style_rejected"].contains(state))
        }
        let rejected = data.replacingOccurrences(of: "\"style_total_count\":1", with: "\"style_total_count\":1,\"style_execution_status\":\"style_rejected\",\"style_reprepare_required\":true")
        XCTAssertTrue(try job(rejected).canPrepareStyle)
        XCTAssertFalse(try job(rejected).canCreateStyleAfterFailure)
        XCTAssertFalse(try job(data.replacingOccurrences(of: "scene_palette_v2_no_rgb_skin_gate", with: "old_policy")).canExecuteStyle)
    }

    func testStyledFramesRequireColorComparisonAndFreshExplicitConfirmation() throws {
        let data = """
        {"jobs":[{"job_id":"variant","plan_path":"/assembly-plan.json","plan_sha256":"sha","status":"assembled_pending_audio_render","shot_count":1,"duration_seconds":1,"deferred_components":[],"semantic_confirmation_required":false,"is_style_variant":true,"frame_capture_receipt":"/operation.json","picture_frames":[{"path":"/a.png","cut_index":1,"record_frame":0},{"path":"/b.png","cut_index":1,"record_frame":12},{"path":"/c.png","cut_index":1,"record_frame":23}],"style_comparison_frames":[{"path":"/a.png","before_path":"/old-a.png","reference_path":"/ref.png","applied":true},{"path":"/b.png","before_path":"/old-b.png","reference_path":"/ref.png","applied":true},{"path":"/c.png","before_path":"/old-c.png","reference_path":"/ref.png","applied":true}]}]}
        """
        let job = try JSONDecoder().decode(OpenMontageJobList.self, from: Data(data.utf8)).jobs[0]
        XCTAssertTrue(job.canConfirmPictureReview)
        XCTAssertTrue(job.canRejectStyle)
        XCTAssertFalse(job.canRenderFinal)
        var draft = OpenMontagePictureReviewDraft()
        XCTAssertNil(draft.payload(for: job))
        for frame in job.pictureFrames ?? [] {
            draft.observations[frame.path] = "对照参考和原帧，海面颜色与暗部细节可接受，无几何问题"
            draft.confirmedPaths.insert(frame.path)
        }
        XCTAssertEqual(draft.payload(for: job)?.count, 3)
        if case .object(let row) = draft.payload(for: job)?.first {
            XCTAssertEqual(row["color_acceptable"], .bool(true))
        } else { XCTFail("missing explicit color flag") }
        let changed = data.replacingOccurrences(of: "\"path\":\"/c.png\",\"before_path\"", with: "\"path\":\"/stale.png\",\"before_path\"")
        let stale = try JSONDecoder().decode(OpenMontageJobList.self, from: Data(changed.utf8)).jobs[0]
        XCTAssertFalse(stale.canConfirmPictureReview)
        XCTAssertNil(draft.payload(for: stale))
        let rejected = data.replacingOccurrences(of: "\"is_style_variant\":true", with: "\"is_style_variant\":true,\"style_review_status\":\"style_rejected\"")
        let rejectedJob = try JSONDecoder().decode(OpenMontageJobList.self, from: Data(rejected.utf8)).jobs[0]
        XCTAssertFalse(rejectedJob.canConfirmPictureReview)
        XCTAssertFalse(rejectedJob.canRejectStyle)
        XCTAssertFalse(rejectedJob.canRenderFinal)
        XCTAssertNil(draft.payload(for: rejectedJob))
    }

    func testLayoutOnlyAndCompletedRevisionRequireFreshPreparationWithoutInheritingApproval() throws {
        let data = """
        {"job_id":"parent","plan_path":"/assembly-plan.json","plan_sha256":"sha","status":"assembled_pending_audio_render","shot_count":3,"duration_seconds":3,"deferred_components":[],"semantic_confirmation_required":false,"picture_check_status":"verified_existing","reference_style_available":true,"style_status":"style_prepared_pending_execution","style_receipt_path":"/new/operation.json","style_ready_count":0,"style_layout_count":3,"style_layout_status":"prepared_pending_native_execution","style_matching_policy":"scene_palette_v2_no_rgb_skin_gate"}
        """
        func job(_ raw: String) throws -> OpenMontageJob { try JSONDecoder().decode(OpenMontageJob.self, from: Data(raw.utf8)) }
        XCTAssertTrue(try job(data).canExecuteStyle)
        XCTAssertFalse(try job(data).canConfirmFinal)
        let completed = String(data.dropLast()) + ",\"style_execution_status\":\"style_completed\",\"style_reprepare_required\":false}"
        XCTAssertTrue(try job(completed).canPrepareStyle)
        XCTAssertTrue(try job(completed).canCreateStyleAfterCompletion)
        XCTAssertFalse(try job(completed).canExecuteStyle)
        XCTAssertFalse(try job(completed.replacingOccurrences(of:"\"style_reprepare_required\":false",with:"\"style_reprepare_required\":true")).canCreateStyleAfterCompletion)
        XCTAssertFalse(try job(completed.replacingOccurrences(of:"prepared_pending_native_execution",with:"prepared_pending_bridge_validation")).canCreateStyleAfterCompletion)
        XCTAssertFalse(try job(completed.replacingOccurrences(of:"style_completed",with:"styled_variant_pending_review")).canCreateStyleAfterCompletion)
    }
    func testStylePreparationRequiresReferenceAndCheckedPictureWithoutGrantingApplyOrCompletion() throws {
        let data = """
        {"jobs":[{"job_id":"job","plan_path":"/workspace/assembly-plan.json","plan_sha256":"sha","status":"assembled_pending_audio_render","shot_count":1,"duration_seconds":15,"deferred_components":[],"semantic_confirmation_required":false,"picture_check_status":"verified_existing","reference_style_available":true,"style_status":"style_prepared_pending_execution","style_receipt_path":"/style/operation.json","style_ready_count":1,"style_total_count":1}]}
        """
        func job(_ raw: String) throws -> OpenMontageJob {
            try JSONDecoder().decode(OpenMontageJobList.self, from: Data(raw.utf8)).jobs[0]
        }
        let prepared = try job(data)
        XCTAssertTrue(prepared.canPrepareStyle)
        XCTAssertFalse(prepared.canConfirmFinal)
        XCTAssertFalse(prepared.statusLabel.contains("成片已导出"))
        for changed in [data.replacingOccurrences(of: "\"reference_style_available\":true", with: "\"reference_style_available\":false"),
            data.replacingOccurrences(of: ",\"reference_style_available\":true", with: ""),
            data.replacingOccurrences(of: "verified_existing", with: "pending"),
            data.replacingOccurrences(of: "style_prepared_pending_execution", with: "preparing"),
            data.replacingOccurrences(of: "assembled_pending_audio_render", with: "assembly_plan_ready")] {
            XCTAssertFalse(try job(changed).canPrepareStyle)
        }
    }
    func testReinspectionNeedsCanonicalBindingAndNeverUnlocksPlaybackConfirmation() throws {
        let data = """
        {"jobs":[{"job_id":"job","plan_path":"/workspace/assembly-plan.json","plan_sha256":"sha","status":"assembled_pending_audio_render","shot_count":1,"duration_seconds":15,"deferred_components":[],"semantic_confirmation_required":false,"picture_check_status":"verified_existing","final_status":"failed_requires_inspection","final_receipt_path":"/operation.json","final_can_reinspect":true}]}
        """
        func job(_ raw: String) throws -> OpenMontageJob {
            try JSONDecoder().decode(OpenMontageJobList.self, from: Data(raw.utf8)).jobs[0]
        }
        XCTAssertTrue(try job(data).canReinspectFinal)
        XCTAssertFalse(try job(data).canConfirmFinal)
        for changed in [data.replacingOccurrences(of: "\"final_can_reinspect\":true", with: "\"final_can_reinspect\":false"),
            data.replacingOccurrences(of: ",\"final_can_reinspect\":true", with: ""),
            data.replacingOccurrences(of: ",\"final_receipt_path\":\"/operation.json\"", with: ""),
            data.replacingOccurrences(of: "failed_requires_inspection", with: "completed"),
            data.replacingOccurrences(of: "assembled_pending_audio_render", with: "assembly_plan_ready")] {
            XCTAssertFalse(try job(changed).canReinspectFinal)
        }
        for status in ["started", "reinspecting"] {
            let active = try job(data.replacingOccurrences(of: "failed_requires_inspection", with: status))
            XCTAssertFalse(active.canReinspectFinal)
            XCTAssertFalse(active.canRenderFinal)
        }
        let pending = try job(data.replacingOccurrences(of: "failed_requires_inspection", with: "rendered_pending_inspection"))
        XCTAssertTrue(pending.canReinspectFinal)
        XCTAssertFalse(pending.canRenderFinal)
        XCTAssertFalse(pending.canConfirmFinal)
    }
    func testFinalExportAndConfirmationStaySeparateFromAssemblyAndPlayerOpen() throws {
        let data = """
        {"jobs":[{"job_id":"job","plan_path":"/workspace/assembly-plan.json","plan_sha256":"sha","status":"assembled_pending_audio_render","shot_count":1,"duration_seconds":15,"deferred_components":[],"semantic_confirmation_required":false,"picture_check_status":"verified_existing","music_apply_status":"soundtrack_applied_pending_listening_render","final_status":"rendered_pending_review","final_output":"/Film.mp4","final_receipt_path":"/operation.json","final_audio_mode":"prepared_music"}]}
        """
        func job(_ raw: String) throws -> OpenMontageJob {
            try JSONDecoder().decode(OpenMontageJobList.self, from: Data(raw.utf8)).jobs[0]
        }
        let rendered = try job(data)
        XCTAssertTrue(rendered.canRenderFinal)
        XCTAssertTrue(rendered.canConfirmFinal)
        XCTAssertTrue(rendered.statusLabel.contains("待播放"))
        var review = OpenMontageFinalReviewDraft()
        XCTAssertNil(review.payload(for: rendered))
        review.watchedFull = true; review.observation = "完整检查画面与结尾"
        XCTAssertNil(review.payload(for: rendered))
        review.audioHeard = true
        XCTAssertNotNil(review.payload(for: rendered))
        let silent = try job(data.replacingOccurrences(of: "prepared_music", with: "picture_only"))
        XCTAssertNil(review.payload(for: silent))
        review.audioHeard = false
        XCTAssertNotNil(review.payload(for: silent))
        let done = try job(data.replacingOccurrences(of: "rendered_pending_review", with: "completed"))
        XCTAssertFalse(done.canConfirmFinal)
        XCTAssertTrue(done.statusLabel.contains("已导出并确认"))
        for status in ["failed_requires_inspection", "started"] {
            XCTAssertFalse(try job(data.replacingOccurrences(of: "soundtrack_applied_pending_listening_render", with: status)).canRenderFinal)
        }
        XCTAssertFalse(try job(data.replacingOccurrences(of: "verified_existing", with: "pending")).canRenderFinal)
        XCTAssertFalse(try job(data.replacingOccurrences(of: "rendered_pending_review", with: "started")).canRenderFinal)
        XCTAssertFalse(try job(data.replacingOccurrences(of: ",\"final_output\":\"/Film.mp4\"", with: "")).canConfirmFinal)
    }
    func testMusicImportRequiresExactPreparedReceiptAndNeverRepeatsAnAttempt() throws {
        let data = """
        {"jobs":[{"job_id":"job","plan_path":"/workspace/assembly-plan.json","plan_sha256":"sha","status":"assembled_pending_audio_render","shot_count":1,"duration_seconds":15,"deferred_components":[],"semantic_confirmation_required":false,"picture_check_status":"verified_existing","music_status":"soundtrack_ready_for_listening","soundtrack_path":"/music.wav","music_receipt_path":"/receipt.json"}]}
        """
        func job(_ raw: String) throws -> OpenMontageJob {
            try JSONDecoder().decode(OpenMontageJobList.self, from: Data(raw.utf8)).jobs[0]
        }
        XCTAssertTrue(try job(data).canApplyMusic)
        for status in ["started", "failed_requires_inspection", "soundtrack_applied_pending_listening_render"] {
            XCTAssertFalse(try job(data.replacingOccurrences(of: "\"music_status\":", with: "\"music_apply_status\":\"\(status)\",\"music_status\":")).canApplyMusic)
        }
        for changed in [data.replacingOccurrences(of: "verified_existing", with: "pending"),
            data.replacingOccurrences(of: "soundtrack_ready_for_listening", with: "failed"),
            data.replacingOccurrences(of: ",\"music_receipt_path\":\"/receipt.json\"", with: ""),
            data.replacingOccurrences(of: "assembled_pending_audio_render", with: "assembly_plan_ready")] {
            XCTAssertFalse(try job(changed).canApplyMusic)
        }
    }
    func testMusicDraftRequiresSelectedFileAndExplicitFiniteOptions() {
        var draft = OpenMontageMusicDraft()
        XCTAssertNil(draft.options(duration: 15))
        draft.path = "/local/music.wav"
        XCTAssertNotNil(draft.options(duration: 15))
        XCTAssertEqual(draft.options(duration: 15)?["target_lufs"], .number(-18))
        XCTAssertEqual(draft.options(duration: 15)?["loop"], .bool(false))
        draft.offsetSeconds = .nan
        XCTAssertNil(draft.options(duration: 15))
        draft.offsetSeconds = 0
        draft.fadeOutSeconds = 30
        XCTAssertNil(draft.options(duration: 15))
        draft.fadeOutSeconds = 1
        draft.startMode = "download"
        XCTAssertNil(draft.options(duration: 15))
    }

    func testPictureConfirmationNeedsEveryCurrentFrameObservation() throws {
        let data = """
        {"jobs":[{"job_id":"job","plan_path":"/workspace/assembly-plan.json","plan_sha256":"abc","status":"assembled_pending_audio_render","shot_count":1,"duration_seconds":1,"deferred_components":[],"semantic_confirmation_required":false,"frame_capture_receipt":"/workspace/operation.json","picture_frames":[{"path":"/1.png","cut_index":1,"record_frame":0},{"path":"/2.png","cut_index":1,"record_frame":12},{"path":"/3.png","cut_index":1,"record_frame":23}]}]}
        """
        let job = try JSONDecoder().decode(OpenMontageJobList.self, from: Data(data.utf8)).jobs[0]
        XCTAssertTrue(job.canConfirmPictureReview)
        var draft = OpenMontagePictureReviewDraft()
        XCTAssertNil(draft.payload(for: job))
        for frame in job.pictureFrames ?? [] {
            draft.observations[frame.path] = "画面方向正常，没有待修正的镜像或边框"
            draft.confirmedPaths.insert(frame.path)
        }
        XCTAssertEqual(draft.payload(for: job)?.count, 3)
        draft.observations["/2.png"] = " \n"
        XCTAssertNil(draft.payload(for: job))
        draft.observations["/2.png"] = "正常"
        draft.confirmedPaths.remove("/3.png")
        XCTAssertNil(draft.payload(for: job))
        let changed = data.replacingOccurrences(of: "/1.png", with: "/fresh1.png")
        let fresh = try JSONDecoder().decode(OpenMontageJobList.self, from: Data(changed.utf8)).jobs[0]
        XCTAssertNil(draft.payload(for: fresh))
        for invalid in [data.replacingOccurrences(of: "\"shot_count\":1", with: "\"shot_count\":2"),
            data.replacingOccurrences(of: "\"frame_capture_receipt\":\"/workspace/operation.json\",", with: ""),
            data.replacingOccurrences(of: "assembled_pending_audio_render", with: "assembly_plan_ready")] {
            let incomplete = try JSONDecoder().decode(OpenMontageJobList.self, from: Data(invalid.utf8)).jobs[0]
            XCTAssertFalse(incomplete.canConfirmPictureReview)
        }
    }

    func testPreviewReadbackDoesNotTurnExtractedFramesIntoApproval() throws {
        let data = """
        {"jobs":[{"job_id":"openmontage-app-test","plan_path":"/workspace/work/openmontage-app-test/assembly-plan.json","plan_sha256":"abc","status":"assembled_pending_audio_render","shot_count":1,"duration_seconds":1,"deferred_components":["music"],"semantic_confirmation_required":false,"picture_check_status":"pending","preview_status":"frames_ready_for_review","picture_preview":"/workspace/preview.mp4","picture_frames":[{"path":"/workspace/frame.png","cut_index":1,"record_frame":100}]}]}
        """
        let job = try JSONDecoder().decode(OpenMontageJobList.self, from: Data(data.utf8)).jobs[0]
        XCTAssertTrue(job.canInspectPicture)
        XCTAssertFalse(job.canRenderPreview)
        XCTAssertEqual(job.pictureFrames?.first?.recordFrame, 100)
        XCTAssertTrue(job.statusLabel.contains("未完成"))
        let checked = data.replacingOccurrences(of: "\"pending\"", with: "\"verified_existing\"")
        XCTAssertTrue(try JSONDecoder().decode(OpenMontageJobList.self, from: Data(checked.utf8)).jobs[0].canRenderPreview)
        for status in ["assembly_plan_ready", "execution_failed_requires_inspection", "partial_execution_requires_inspection"] {
            let failed = checked.replacingOccurrences(of: "assembled_pending_audio_render", with: status)
            let value = try JSONDecoder().decode(OpenMontageJobList.self, from: Data(failed.utf8)).jobs[0]
            XCTAssertFalse(value.canInspectPicture)
            XCTAssertFalse(value.canRenderPreview)
        }
    }

    func testJobReadbackCannotTurnAssemblyIntoFinishedFilm() throws {
        let data = """
        {"jobs":[{"job_id":"openmontage-app-test","plan_path":"/workspace/work/openmontage-app-test/assembly-plan.json","plan_sha256":"abc","status":"assembled_pending_audio_render","shot_count":6,"duration_seconds":25.25,"deferred_components":["end_tag"],"semantic_confirmation_required":false,"project_name":"_mcp_test","timeline_name":"OpenMontage Assembly","project_export":"/workspace/work/openmontage-app-test/test.drp"}]}
        """.data(using: .utf8)!
        let list = try JSONDecoder().decode(OpenMontageJobList.self, from: data)
        let job = try XCTUnwrap(list.jobs.first)
        XCTAssertFalse(job.canExecute)
        XCTAssertFalse(job.semanticConfirmationRequired)
        XCTAssertTrue(job.statusLabel.contains("未完成"))
        XCTAssertEqual(job.timelineName, "OpenMontage Assembly")
        for status in ["partial_execution_requires_inspection", "execution_failed_requires_inspection", "execution_started"] {
            let changed = String(data: data, encoding: .utf8)!.replacingOccurrences(of: "assembled_pending_audio_render", with: status)
            let readback = try JSONDecoder().decode(OpenMontageJobList.self, from: Data(changed.utf8))
            XCTAssertFalse(readback.jobs[0].canExecute)
        }
    }
}
