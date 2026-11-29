import SwiftUI
import AVKit

struct MontageProjectViewer: View {
    let job: OpenMontageJob?
    let frames: [OpenMontageReviewFrame]
    @Binding var selectedShot: Int?

    var body: some View {
        let videoPath = job?.hdrMasterOutputPath ?? job?.finalOutput ?? job?.picturePreview
        let frame = selectedShot.flatMap { cut in frames.first { $0.cutIndex == cut } } ?? frames.first
        let showsVideo = selectedShot == nil && videoPath != nil
        VStack(spacing: 0) {
            HStack {
                Text("预览").font(.headline).accessibilityAddTraits(.isHeader)
                if !showsVideo, let frame {
                    Text("镜头 \(frame.cutIndex)").foregroundStyle(.secondary)
                }
                Spacer()
                if !showsVideo && videoPath != nil {
                    Button(job?.finalOutput != nil || job?.hdrMasterOutputPath != nil ? "显示成片" : "显示视频预览") {
                        selectedShot = nil
                    }
                }
            }
            .controlSize(.small)
            .padding(.horizontal, 11)
            .frame(height: 36)
            Divider()
            ZStack {
                Color.black
                if showsVideo, let videoPath {
                    MontageInlinePlayer(path: videoPath).id(videoPath)
                } else if let frame {
                    GeometryReader { proxy in
                        OpenMontageFrameImage(path: frame.path, height: proxy.size.height)
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                            .id(frame.id)
                    }
                } else {
                    Label(job == nil ? "选择项目查看画面" : "还没有预览画面", systemImage: "play.rectangle")
                        .foregroundStyle(.white.opacity(0.72))
                }
            }
        }
    }
}

struct MontageShotStrip: View {
    let job: OpenMontageJob?
    let frames: [OpenMontageReviewFrame]
    @Binding var selectedShot: Int?

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("镜头顺序").font(.headline).accessibilityAddTraits(.isHeader)
                Spacer()
                if let job {
                    Text("\(job.shotCount) 个镜头 · \(job.durationSeconds, specifier: "%.1f") 秒")
                        .font(.callout).foregroundStyle(.secondary)
                }
            }
            .padding(.horizontal, 11)
            .frame(height: 33)
            Divider()
            if frames.isEmpty {
                Text(job == nil ? "选择项目" : "提取画面后，这里会显示镜头。")
                    .font(.callout).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ScrollView(.horizontal) {
                    LazyHStack(spacing: 7) {
                        ForEach(frames) { frame in
                            Button {
                                selectedShot = frame.cutIndex
                            } label: {
                                VStack(spacing: 3) {
                                    OpenMontageFrameImage(path: frame.path, height: 52, maxPixelSize: 240)
                                        .frame(width: 94)
                                        .accessibilityHidden(true)
                                    Text("镜头 \(frame.cutIndex)").font(.caption)
                                }
                                .padding(3)
                            }
                            .buttonStyle(.bordered)
                            .tint(selectedShot == frame.cutIndex ? .accentColor : nil)
                            .accessibilityAddTraits(selectedShot == frame.cutIndex ? .isSelected : [])
                        }
                    }
                    .padding(.horizontal, 9)
                    .padding(.vertical, 5)
                }
            }
        }
        .background(MontageAppearance.surface)
    }
}

private struct MontageInlinePlayer: NSViewRepresentable {
    let path: String

    func makeNSView(context: Context) -> AVPlayerView {
        let view = AVPlayerView()
        view.controlsStyle = .inline
        view.showsFrameSteppingButtons = true
        view.videoGravity = .resizeAspect
        view.player = AVPlayer(url: URL(fileURLWithPath: path))
        return view
    }

    func updateNSView(_ view: AVPlayerView, context: Context) {}

    static func dismantleNSView(_ view: AVPlayerView, coordinator: Void) {
        view.player?.pause()
        view.player = nil
    }
}
