import SwiftUI

struct OpenMontageRetimeChoices: Codable, Equatable {
    let jobID: String
    let planSHA256: String
    let workingTimeline: Identity
    let cuts: [Cut]
    struct Identity: Codable, Equatable { let id: String; let name: String }
    struct Point: Codable, Equatable {
        let recordFrame: Int
        let sourceOffsetFrame: Int
        enum CodingKeys: String, CodingKey {
            case recordFrame = "record_frame", sourceOffsetFrame = "source_offset_frame"
        }
    }
    struct Request: Codable, Equatable {
        let cut: Int
        let speed: Double?
        let points: [Point]?
        var payload: JSONValue? {
            guard cut > 0 else { return nil }
            if let speed {
                guard points == nil, speed.isFinite, speed > 0, speed != 1 else { return nil }
                return .object(["cut": .number(Double(cut)), "speed": .number(speed)])
            }
            guard let points, points.count >= 2, points.first?.recordFrame == 0,
                  points.first?.sourceOffsetFrame == 0,
                  zip(points, points.dropFirst()).allSatisfy({ $0.0.recordFrame < $0.1.recordFrame && $0.0.sourceOffsetFrame < $0.1.sourceOffsetFrame }) else { return nil }
            return .object(["cut": .number(Double(cut)), "points": .array(points.map {
                .object(["record_frame": .number(Double($0.recordFrame)),
                         "source_offset_frame": .number(Double($0.sourceOffsetFrame))])
            })])
        }
    }
    struct Option: Codable, Equatable, Identifiable {
        let id: String
        let label: String
        let request: Request
        let segmentSpeeds: [Double]
        let sampleCount: Int
        var displayLabel: String {
            let name = id == "slow-fast" ? "先慢后快" : id == "fast-slow" ? "先快后慢" : label
            return name + " · " + segmentSpeeds.map { String(format: "%.2fx", $0) }.joined(separator: " / ")
        }
        enum CodingKeys: String, CodingKey {
            case id, label, request, segmentSpeeds = "segment_speeds", sampleCount = "sample_count"
        }
    }
    struct Cut: Codable, Equatable, Identifiable {
        var id: Int { cut }
        let cut: Int
        let sourcePath: String
        let recordDurationFrames: Int
        let options: [Option]
        enum CodingKeys: String, CodingKey {
            case cut, sourcePath = "source_path", recordDurationFrames = "record_duration_frames", options
        }
    }
    enum CodingKeys: String, CodingKey {
        case jobID = "job_id", planSHA256 = "plan_sha256", workingTimeline = "working_timeline", cuts
    }
    func matches(_ job: OpenMontageJob) -> Bool {
        job.shotCount > 0 && jobID == job.id && planSHA256 == job.planSHA256 && workingTimeline.id == job.workingTimelineID &&
            workingTimeline.name == job.timelineName && cuts.map(\.cut) == Array(1...max(1, job.shotCount)) &&
            cuts.allSatisfy { cut in
                cut.recordDurationFrames > 0 && Set(cut.options.map(\.id)).count == cut.options.count &&
                    cut.options.allSatisfy { option in
                        option.request.cut == cut.cut && option.request.payload != nil && option.sampleCount >= 3 &&
                            !option.segmentSpeeds.isEmpty && option.segmentSpeeds.allSatisfy { $0.isFinite && $0 > 0 } &&
                            (option.request.points == nil || option.request.points?.last?.recordFrame == cut.recordDurationFrames)
                    }
            }
    }
    func requests(selected: [Int: String]) -> [JSONValue]? {
        guard !selected.isEmpty else { return nil }
        var result: [JSONValue] = []
        for cut in selected.keys.sorted() {
            guard let choice = cuts.first(where: { $0.cut == cut }),
                  let option = choice.options.first(where: { $0.id == selected[cut] }),
                  let payload = option.request.payload else { return nil }
            result.append(payload)
        }
        return result
    }
}

struct OpenMontageRetimePane: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    let job: OpenMontageJob
    @State private var choices: OpenMontageRetimeChoices?
    @State private var selected: [Int: String] = [:]
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("独立变速版本").font(.title2)
                Spacer()
                Button("关闭") { dismiss() }.disabled(model.isBusy)
            }
            Text("保留现有切点和成片时长，只改变所选镜头的推进速度。可用速度受已索引素材范围限制；分段速度按源帧取整，下面显示实际倍率。")
            Button("检查当前镜头的可用速度") {
                Task { choices = await model.inspectOpenMontageRetimes(job); selected = [:] }
            }.disabled(model.isBusy || !job.canPrepareRetimes)
            if let choices {
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        ForEach(choices.cuts) { cut in
                            Picker("镜头 \(cut.cut) · \((cut.sourcePath as NSString).lastPathComponent)", selection: Binding(
                                get: { selected[cut.cut] ?? "" }, set: { value in
                                    if value.isEmpty { selected.removeValue(forKey: cut.cut) } else { selected[cut.cut] = value }
                                })) {
                                Text("保持原速度").tag("")
                                ForEach(cut.options) { option in Text(option.displayLabel).tag(option.id) }
                            }.disabled(model.isBusy)
                        }
                    }
                }
                Button("准备所选变速方案（不导入）") {
                    Task { if await model.prepareOpenMontageRetimes(job, choices: choices, selected: selected) { dismiss() } }
                }.disabled(model.isBusy || choices.requests(selected: selected) == nil)
            }
            if let message = model.message { Text(message).foregroundStyle(.red).textSelection(.enabled) }
            Text("准备会保存备份并初始化原生检查帧，不修改时间线。回到工作台后另行确认一次导入，新版需独立检查变速边界和播放。")
                .font(.caption).foregroundStyle(.secondary)
        }.padding(20).frame(width: 680, height: 580)
    }
}
