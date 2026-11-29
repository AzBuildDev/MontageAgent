import XCTest
import AVFoundation
import SwiftUI
import AppKit
@testable import MontageAgent

@MainActor
final class OpenMontagePlaybackTests: XCTestCase {
    private func audioFile() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("montage-playback-\(UUID().uuidString).wav")
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 8000, channels: 1))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 32000))
        buffer.frameLength = 32000
        try XCTUnwrap(buffer.floatChannelData)[0].initialize(repeating: 0, count: 32000)
        let file = try AVAudioFile(forWriting: url, settings: format.settings)
        try file.write(from: buffer)
        return url
    }

    private func ready(_ playback: OpenMontagePlayback) async throws {
        let deadline = Date().addingTimeInterval(5)
        while playback.player.currentItem?.status == .unknown && Date() < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertEqual(playback.player.currentItem?.status, .readyToPlay)
        playback.refresh()
    }

    func testTimestampHandlesLoadingAndRoundsNativeFractionalDurations() {
        for time in [Double.nan, .infinity, -.infinity, -1, 0, 0.499] {
            XCTAssertEqual(OpenMontagePlayback.timestamp(time), "00:00")
        }
        XCTAssertEqual(OpenMontagePlayback.timestamp(0.5), "00:01")
        XCTAssertEqual(OpenMontagePlayback.timestamp(14.998316667), "00:15")
        XCTAssertEqual(OpenMontagePlayback.timestamp(30.08005), "00:30")
        XCTAssertEqual(OpenMontagePlayback.timestamp(59.999), "01:00")
        XCTAssertEqual(OpenMontagePlayback.timestamp(60), "01:00")
        XCTAssertEqual(OpenMontagePlayback.timestamp(3600.2), "60:00")
        let playback = OpenMontagePlayback(path: "/not-an-export.wav")
        XCTAssertEqual(playback.positionLabel, "00:00 / --:--")
        XCTAssertFalse(playback.isPlaying)
    }

    func testNativePauseResumeAndExternalPauseAreReadBack() async throws {
        let url = try audioFile()
        defer { try? FileManager.default.removeItem(at: url) }
        let playback = OpenMontagePlayback(path: url.path)
        playback.player.isMuted = true
        try await ready(playback)
        XCTAssertEqual(playback.durationSeconds, 4, accuracy: 0.001)
        playback.play()
        XCTAssertTrue(playback.isPlaying)
        playback.togglePlayback()
        XCTAssertEqual(playback.player.rate, 0)
        XCTAssertFalse(playback.isPlaying)
        playback.togglePlayback()
        XCTAssertTrue(playback.isPlaying)
        playback.player.pause() // Simulate the native VideoPlayer controls.
        playback.refresh()
        XCTAssertFalse(playback.isPlaying)
        XCTAssertEqual(playback.positionLabel, "00:00 / 00:04")
        playback.togglePlayback()
        playback.pause() // Closing any of the three playback sheets.
        XCTAssertEqual(playback.player.rate, 0)
        XCTAssertFalse(playback.isPlaying)
        XCTAssertNil(playback.error)
    }

    func testRestartSeeksToBeginningWithoutConfirmingReview() async throws {
        let url = try audioFile()
        defer { try? FileManager.default.removeItem(at: url) }
        let playback = OpenMontagePlayback(path: url.path)
        playback.player.isMuted = true
        try await ready(playback)
        await withCheckedContinuation { continuation in
            playback.player.seek(to: CMTime(seconds: 3, preferredTimescale: 8000),
                                 toleranceBefore: .zero, toleranceAfter: .zero) { _ in continuation.resume() }
        }
        playback.refresh()
        XCTAssertEqual(playback.elapsedSeconds, 3, accuracy: 0.01)
        playback.restart()
        let deadline = Date().addingTimeInterval(2)
        while playback.player.currentTime().seconds >= 1 && Date() < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        playback.refresh()
        XCTAssertLessThan(playback.elapsedSeconds, 1)
        XCTAssertTrue(playback.isPlaying)
        playback.pause()
        let review = OpenMontageFinalReviewDraft()
        XCTAssertFalse(review.watchedFull)
        XCTAssertFalse(review.audioHeard)
        XCTAssertTrue(review.observation.isEmpty)
    }

    func testSharedPlayerLaysOutForVideoAndSmallAudioSheet() {
        for size in [NSSize(width: 900, height: 480), NSSize(width: 600, height: 100)] {
            let view = NSHostingView(rootView: OpenMontagePreviewPlayer(path: "/not-an-export.wav"))
            view.frame = NSRect(origin: .zero, size: size)
            view.layoutSubtreeIfNeeded()
            XCTAssertNotNil(view.accessibilityChildren())
            XCTAssertGreaterThan(view.fittingSize.height, 0)
        }
    }
}
