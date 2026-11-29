import SwiftUI

struct OpenMontageMusicSearch: Codable {
    let searchID: String
    let query: String
    let tracks: [OpenMontageOnlineMusicTrack]
    enum CodingKeys: String, CodingKey {
        case query, tracks
        case searchID = "search_id"
    }

    func automaticChoice(for duration: Double) -> OpenMontageOnlineMusicTrack? {
        guard duration.isFinite, duration > 0 else { return nil }
        return tracks.first {
            $0.durationSeconds.isFinite && $0.durationSeconds >= duration + 0.1
                && $0.sourceURL.scheme == "https" && $0.sourceURL.host == "pixabay.com"
                && $0.licenseURL.scheme == "https" && $0.licenseURL.host == "pixabay.com"
        }
    }
}

struct OpenMontageOnlineMusicTrack: Codable, Identifiable, Equatable {
    let id: String
    let title: String
    let artist: String
    let durationSeconds: Double
    let sourceURL: URL
    let licenseURL: URL
    enum CodingKeys: String, CodingKey {
        case id, title, artist
        case durationSeconds = "duration_seconds", sourceURL = "source_url", licenseURL = "license_url"
    }
}

struct OpenMontageAutomaticMusicOffer: Identifiable, Equatable {
    let jobID: String
    let plan: OneSentencePreparedPlan
    let searchID: String
    let track: OpenMontageOnlineMusicTrack

    var id: String { searchID + ":" + track.id }

    func matches(_ job: OpenMontageJob) -> Bool {
        jobID == job.id && plan == OneSentencePreparedPlan(path: job.planPath, sha256: job.planSHA256)
    }
}

struct OpenMontageMusicSearchRequest: Equatable {
    let id = UUID()
    let query: String
    let minimum: Double
    let maximum: Double

    static func make(query: String, duration: Double) -> Self? {
        let text = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, text.count <= 300, duration.isFinite, duration > 0, duration <= 600 else { return nil }
        return Self(query: text, minimum: max(1, duration), maximum: 600)
    }
}

private struct MusicDownloadSelection: Identifiable {
    let id = UUID()
    let searchID: String
    let track: OpenMontageOnlineMusicTrack
}

struct OpenMontageOnlineMusicPane: View {
    @EnvironmentObject private var model: AppModel
    let job: OpenMontageJob
    let select: (OpenMontageMusicTrack) -> Void
    @State private var query = ""
    @State private var request: OpenMontageMusicSearchRequest?
    @State private var result: OpenMontageMusicSearch?
    @State private var error: String?
    @State private var searching = false
    @State private var download: MusicDownloadSelection?
    @State private var acquisitionTask: Task<Void, Never>?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("在线找配乐").font(.headline)
            Text("复用 OpenMontage 的 Pixabay 搜索。只发送曲风描述和时长，不上传素材；先找候选，再单独确认下载。来源描述不代表已经试听或核实版权。")
                .font(.caption).foregroundStyle(.secondary)
            HStack {
                TextField("描述配乐方向，如 quiet cinematic piano", text: $query)
                    .accessibilityIdentifier("online-music-query")
                Button("搜索候选音乐") {
                    request = OpenMontageMusicSearchRequest.make(query: query, duration: job.durationSeconds)
                }.disabled(searching || model.isBusy || OpenMontageMusicSearchRequest.make(query: query, duration: job.durationSeconds) == nil)
                    .accessibilityIdentifier("online-music-search")
            }
            if job.durationSeconds > 600 {
                Text("在线候选当前限600秒；长片可使用本地音乐或明确循环，不会偷偷放宽时长。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if searching { ProgressView("搜索音乐候选，不下载音频…") }
            if let error { Text(error).foregroundStyle(.red).textSelection(.enabled) }
            if let result {
                if result.tracks.isEmpty { Text("没有符合时长的候选。请换一个描述，或选用本地音乐。") }
                ScrollView {
                  VStack(alignment: .leading, spacing: 10) {
                   ForEach(result.tracks) { track in
                    VStack(alignment: .leading, spacing: 4) {
                        HStack {
                            Text(track.title).font(.headline)
                            Text("\(track.durationSeconds, specifier: "%.1f") 秒 · \(track.artist)").font(.caption)
                            Spacer()
                            Button("下载并选用") { download = MusicDownloadSelection(searchID: result.searchID, track: track) }
                                .disabled(model.isBusy || searching)
                        }
                        HStack {
                            Link("来源搜索页", destination: track.sourceURL)
                            Link("授权说明", destination: track.licenseURL)
                        }.font(.caption)
                    }
                   }
                  }
                }.frame(maxHeight: 220)
            }
        }
        .task(id: request) {
            guard let current = request else { return }
            searching = true; error = nil; result = nil
            do {
                let value = try await model.searchOpenMontageMusic(job, query: current.query,
                    minDuration: current.minimum, maxDuration: current.maximum)
                guard !Task.isCancelled, request == current else { return }
                result = value
            } catch {
                if !Task.isCancelled, request == current { self.error = error.localizedDescription }
            }
            if !Task.isCancelled, request == current { searching = false }
        }
        .alert("下载此曲到本地音乐库？", isPresented: Binding(get: { download != nil }, set: { if !$0 { download = nil } }), presenting: download) { choice in
            Button("取消", role: .cancel) { download = nil }
            Button("确认下载并选用") {
                download = nil
                acquisitionTask = Task {
                    if let track = await model.downloadOpenMontageMusic(job, searchID: choice.searchID, trackID: choice.track.id, rightsConfirmed: true),
                       !Task.isCancelled, model.currentOpenMontageJob?.id == job.id {
                        select(track)
                    }
                }
            }
        } message: { choice in
            Text("\(choice.track.title) · \(choice.track.artist)\n只下载所选候选并登记来源；请核对网站授权和你的使用范围。不会自动准备配乐、导入 Resolve 或批准成片。")
        }
        .onDisappear { acquisitionTask?.cancel() }
        .onChange(of: model.configuration) { _, _ in
            request = nil; result = nil; searching = false; download = nil
            acquisitionTask?.cancel()
        }
    }
}
