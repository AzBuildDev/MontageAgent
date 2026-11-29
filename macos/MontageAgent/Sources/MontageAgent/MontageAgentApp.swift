import SwiftUI

@main
struct MontageAgentApp: App {
    @AppStorage(MontageLanguage.preferenceKey) private var language: MontageLanguage = .english
    @StateObject private var model: AppModel
    @StateObject private var chatModel: ClaudeChatModel
    @StateObject private var runtime: ClaudeAppRuntime
    @Environment(\.scenePhase) private var scenePhase

    init() {
        // B2c：单一 composition 创建唯一 AppModel 与同一 chatModel；Chat 的
        // context/runner 每轮从 AppModel 现取（含跨 workspace 切换），
        // AppModel 仍拥有用户选中的 workspace 与唯一 orchestration store。
        let composition = MontageAppComposition()
        _model = StateObject(wrappedValue: composition.appModel)
        _chatModel = StateObject(wrappedValue: composition.chatModel)
        _runtime = StateObject(wrappedValue: composition.runtime)
    }

    var body: some Scene {
        WindowGroup("Montage Agent") {
            ContentView()
                .environmentObject(model)
                .environmentObject(chatModel)
                .environmentObject(runtime)
                .environment(\.locale, language.locale)
                .frame(minWidth: 980, minHeight: 650)
                // 自动 bootstrap 只在窗口真正激活（前台）时启动外部 Python；
                // 后台拉起（如 Computer Use 的 get_app_state）不触发，避免
                // 冷启动阶段 bridge 请求误超时。手动刷新不受 scenePhase 限制。
                .task(id: scenePhase) {
                    guard AppModel.shouldAutoBootstrap(scenePhase: scenePhase) else { return }
                    await model.load()
                }
        }
        .commands {
            CommandGroup(after: .newItem) { Button(language.text("刷新运行")) { Task { await model.load() } }.keyboardShortcut("r", modifiers: [.command]) }
        }
    }
}
