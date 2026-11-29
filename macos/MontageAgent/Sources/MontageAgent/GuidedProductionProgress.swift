import SwiftUI

enum GuidedProductionStage: Int, CaseIterable {
    case footage, planning, resolve, picture, music, delivery

    var title: String {
        switch self {
        case .footage: return "素材"
        case .planning: return "选片"
        case .resolve: return "DaVinci 剪辑"
        case .picture: return "检查与调色"
        case .music: return "配乐"
        case .delivery: return "导出"
        }
    }

    var icon: String {
        switch self {
        case .footage: return "folder"
        case .planning: return "film.stack"
        case .resolve: return "timeline.selection"
        case .picture: return "slider.horizontal.3"
        case .music: return "music.note"
        case .delivery: return "square.and.arrow.up"
        }
    }

    init(job: OpenMontageJob?, preparing: Bool) {
        guard !preparing else { self = .footage; return }
        guard let job else { self = .planning; return }
        let action = OpenMontageProductionFlow(job: job).action
        switch action {
        case .execute, .recoverNative: self = .resolve
        case .chooseMusic, .importMusic, .reconcileMusic: self = .music
        case .renderFinal, .recoverFinalPublication, .reconcileDeliverySettings, .reconcileDeliveryStart,
             .reconcileCompletedDelivery, .playFinal, .reinspectFinal, .exportHDRMaster, .exportCompact, .playHDRMaster:
            self = .delivery
        case .refresh, .inspectRecord:
            if job.finalStatus != nil || job.hdrMasterOutputPath != nil { self = .delivery }
            else if job.musicApplyStatus != nil { self = .music }
            else { self = .picture }
        default: self = .picture
        }
    }
}

struct GuidedProductionProgress: View {
    let stage: GuidedProductionStage
    let running: Bool
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        HStack(spacing: 14) {
            Image(systemName: stage.icon)
                .font(.title2.weight(.medium))
                .frame(width: 52, height: 52)
                .montageGlassSurface(in: Circle())
                .accessibilityHidden(true)
            Text(stage.title)
                .font(.system(size: 34, weight: .semibold))
                .accessibilityLabel("当前阶段：\(stage.title)")
                .accessibilityAddTraits(.isHeader)
            if running {
                if reduceMotion {
                    Text("进行中").foregroundStyle(.secondary)
                } else {
                    ProgressView().controlSize(.small).accessibilityLabel("进行中")
                }
            }
        }
        .accessibilityIdentifier("guided-production-progress")
    }
}

struct GuidedProductionStageTrack: View {
    let stage: GuidedProductionStage
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Namespace private var marker

    var body: some View {
        // Step Track reference: https://guanmo-ai.github.io/ui-moments/gallery/originals/gestures.html#step-track
        // Canonical stages can return for another review. Only mark the current stage.
        HStack(spacing: 4) {
            ForEach(GuidedProductionStage.allCases, id: \.rawValue) { step in
                VStack(spacing: 6) {
                    Image(systemName: step.icon).font(.system(size: 16, weight: .medium))
                    Text(step.title).font(.system(size: 12, weight: .medium))
                        .lineLimit(1).minimumScaleFactor(0.85)
                }
                .foregroundStyle(step == stage ? Color.primary : Color.secondary)
                .frame(maxWidth: .infinity, minHeight: 48)
                .background {
                    if step == stage {
                        RoundedRectangle(cornerRadius: 10).fill(Color.accentColor.opacity(0.19))
                            .matchedGeometryEffect(id: "active-stage", in: marker)
                    }
                }
            }
        }
        .animation(reduceMotion ? nil : .smooth(duration: 0.22), value: stage)
        .accessibilityHidden(true)
    }
}
