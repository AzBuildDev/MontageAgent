import Foundation
import SwiftUI

struct OpenMontageAudioSeparationRuntime: Decodable, Equatable {
    let available: Bool
    let message: String
}

struct OpenMontageAudioSeparationPane: View {
    @EnvironmentObject private var model: AppModel
    @Binding var removeVocals: Bool
    @State private var runtime: OpenMontageAudioSeparationRuntime?
    @State private var error: String?
    @State private var confirmingSetup = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Toggle("减少参考音轨中的人声（本地分离）", isOn: $removeVocals)
                .disabled(model.isBusy || runtime?.available != true)
            Text("关闭时保留完整原音轨。开启后只处理所选片段，另存人声和伴奏候选；可能残留旁白、环境声或产生分离失真，不会自动批准试听。")
                .font(.caption).foregroundStyle(.secondary)
            if let runtime {
                Text(runtime.message).font(.caption).foregroundStyle(.secondary)
                if !runtime.available {
                    Button("准备本地音轨分离组件…") { confirmingSetup = true }.disabled(model.isBusy)
                }
            }
            if let error { Text(error).font(.caption).foregroundStyle(.red).textSelection(.enabled) }
            Button("重新检查分离组件") {
                Task { await refresh() }
            }.disabled(model.isBusy)
        }
        .task(id: model.configuration) { await refresh() }
        .alert("下载本地音轨分离组件？", isPresented: $confirmingSetup) {
            Button("取消", role: .cancel) {}
            Button("下载并准备") {
                Task {
                    runtime = await model.prepareAudioSeparationRuntime()
                    if runtime == nil { removeVocals = false }
                }
            }
        } message: {
            Text("下载固定 Demucs 依赖和模型到新建的独立环境。保留原环境与素材，不上传音视频、不调用付费 API。安装可能需要几分钟。")
        }
    }

    @MainActor private func refresh() async {
        do {
            let result = try await model.inspectAudioSeparationRuntime()
            guard !Task.isCancelled else { return }
            runtime = result
            error = nil
            if result?.available != true { removeVocals = false }
        } catch {
            guard !Task.isCancelled else { return }
            runtime = nil
            removeVocals = false
            self.error = error.localizedDescription
        }
    }
}
