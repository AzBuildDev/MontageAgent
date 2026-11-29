import SwiftUI
import AVKit

@MainActor
final class OpenMontagePlayback: ObservableObject {
    let player: AVPlayer
    @Published private(set) var isPlaying = false
    @Published private(set) var elapsedSeconds = 0.0
    @Published private(set) var durationSeconds = 0.0
    @Published private(set) var error: String?

    init(path: String) {
        player = AVPlayer(url: URL(fileURLWithPath: path))
    }

    var positionLabel: String {
        "\(Self.timestamp(elapsedSeconds)) / \(durationSeconds > 0 ? Self.timestamp(durationSeconds) : "--:--")"
    }

    static func timestamp(_ seconds: Double) -> String {
        let value = seconds.isFinite ? max(0, seconds).rounded() : 0
        return String(format: "%02.0f:%02.0f", floor(value / 60), floor(value.truncatingRemainder(dividingBy: 60)))
    }

    func refresh() {
        isPlaying = player.timeControlStatus != .paused
        let elapsed = player.currentTime().seconds
        elapsedSeconds = elapsed.isFinite ? max(0, elapsed) : 0
        let duration = player.currentItem?.duration.seconds ?? 0
        durationSeconds = duration.isFinite ? max(0, duration) : 0
        error = player.currentItem?.status == .failed ? player.currentItem?.error?.localizedDescription : nil
    }

    func play() {
        player.play()
        refresh()
    }

    func pause() {
        player.pause()
        refresh()
    }

    func togglePlayback() {
        // Read native state as the system player's own controls can also pause.
        if player.timeControlStatus == .paused { play() } else { pause() }
    }

    func restart() {
        player.seek(to: .zero, toleranceBefore: .zero, toleranceAfter: .zero)
        play()
    }
}

struct OpenMontagePreviewPlayer: View {
    @StateObject private var playback: OpenMontagePlayback
    private let clock = Timer.publish(every: 0.25, on: .main, in: .common).autoconnect()

    init(path: String) {
        _playback = StateObject(wrappedValue: OpenMontagePlayback(path: path))
    }

    var body: some View {
        VStack(spacing: 8) {
            VideoPlayer(player: playback.player)
            HStack {
                Button(playback.isPlaying ? "暂停播放" : "继续播放") { playback.togglePlayback() }
                Button("从头播放") { playback.restart() }
                Spacer()
                Text(playback.positionLabel).monospacedDigit()
                    .accessibilityLabel("播放进度 \(playback.positionLabel)")
            }
            if let error = playback.error { Text("无法播放：\(error)").foregroundStyle(.red) }
        }
        .onAppear { playback.play() }
        .onReceive(clock) { _ in playback.refresh() }
        .onDisappear { playback.pause() }
    }
}
