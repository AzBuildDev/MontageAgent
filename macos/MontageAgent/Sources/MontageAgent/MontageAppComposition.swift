import Foundation
import Combine

/// B2c 生产 wiring：把「唯一 AppModel（含唯一 orchestration Store）」与
/// ClaudeChatModel 组合成 App 启动可用的单一单元，并保持可测试。
///
/// 约束（与 ClaudeChatModel/AppModel 现有契约一致）：
/// - 每轮 contextProvider 现取 `appModel.chatContextSnapshot`；它以同一
///   Store 为 mode/source/run 真值，并附加 App canonical 本地视觉摘要；
///   Store 未配置完整时只提供无工具权限的 conversation context；
///   完整制作上下文与执行授权仍走原来的严格边界；
/// - 每轮 runnerProvider 按 `appModel.configuration` 的当前 workspaceRoot
///   构造 `ClaudeSessionConfiguration`（mcpConfigPath 默认推导为
///   `workspaceRoot/.claude/montage-mcp.json`），绝不永久捕获启动时
///   configuration；跨 workspace 不 resume 由 Chat 侧快照对比保证；
/// - `chatModel.onMontageToolSucceeded` 只把成功载荷转交
///   `appModel.handleAgentToolFinished`（AppModel 守门 canonical readback）；
///   本层不调用 Bridge 写命令、不触 Resolve、不伪造 Engine ready/run complete；
/// - 测试注入 makeAppModel / makeRunner（fake runner），不启动真实
///   Claude/Resolve/正式 DB。
@MainActor
struct MontageAppComposition {
    let appModel: AppModel
    let chatModel: ClaudeChatModel
    let runtime: ClaudeAppRuntime

    /// - Parameters:
    ///   - makeAppModel: 生产默认 `AppModel()`（读 UserDefaults 选定 workspace）；
    ///     测试注入共享 store/临时 workspace 的 AppModel。
    ///   - makeRunner: 每轮按「当前 configuration 的 workspaceRoot」构造 runner；
    ///     生产默认 `ClaudeSessionClient(configuration:)`，测试注入 fake。
    init(
        makeAppModel: @MainActor () -> AppModel = {
            AppModel(draftStore: MontageProductionDraftStore(defaults: .standard))
        },
        makeRunner: ((ClaudeSessionConfiguration) -> ClaudeSessionRunning)? = nil
    ) {
        let appModel = makeAppModel()
        self.appModel = appModel
        let initialConfiguration = ClaudeSessionConfiguration(
            executablePath: appModel.configuration.claudeExecutable,
            workspaceRoot: appModel.configuration.workspaceRoot
        )
        let runtime = ClaudeAppRuntime(configuration: initialConfiguration)
        self.runtime = runtime
        runtime.bindPhase18ALiveHandoff(
            appModel.$phase18aLiveHandoff.eraseToAnyPublisher()
        )
        runtime.bindPhase18ABootstrapDirective(
            appModel.$phase18aBootstrapDirective.eraseToAnyPublisher()
        )
        runtime.onSelectedOpenMontageReadback { [weak appModel] in
            await appModel?.refreshOpenMontageForAgentAdmission() ?? false
        }
        runtime.bindSelectedOpenMontageReadiness(
            appModel.$openMontageJobsReadback.map { $0 == .ready }.eraseToAnyPublisher()
        )
        runtime.bindLocalProductionSource(
            appModel.orchestrationStore.$state.map { $0.materialSource?.localBinding }.eraseToAnyPublisher()
        )
        runtime.bindSelectedOpenMontageContext(
            appModel.$selectedOpenMontageContext.eraseToAnyPublisher()
        )
        runtime.bindCandidateReviewDirective(
            appModel.$candidateReviewDirective.eraseToAnyPublisher()
        )
        runtime.bindPhase18BDirective(
            appModel.$phase18BExecutionDirective.eraseToAnyPublisher()
        )
        runtime.onPhase18ABootstrapCompletion { [weak appModel] completion in
            Task { @MainActor in
                await appModel?.handlePhase18ABootstrapCompletion(completion)
            }
        }
        runtime.onPhase18AAssemblyCompletion { [weak appModel] completion in
            Task { @MainActor in
                await appModel?.handlePhase18AAssemblyCompletion(completion)
            }
        }
        runtime.onCandidateReviewCompletion { [weak appModel] completion in
            Task { @MainActor in
                await appModel?.handleCandidateReviewCompletion(completion)
            }
        }
        runtime.onPhase18BCompletion { [weak appModel] completion in
            Task { @MainActor in
                await appModel?.handlePhase18BCompletion(completion)
            }
        }
        let chatModel = ClaudeChatModel(
            runnerProvider: { [weak appModel] in
                guard let appModel, !appModel.isPreparingRuntime else { return nil }
                var configuration = ClaudeSessionConfiguration(
                    executablePath: appModel.configuration.claudeExecutable,
                    workspaceRoot: appModel.configuration.workspaceRoot
                )
                configuration.productionModel = appModel.runningProductionModel
                configuration.pictureModel = appModel.runningPictureModel
                if let makeRunner { return makeRunner(configuration) }
                runtime.configure(configuration)
                return runtime
            },
            resetSession: { runtime.resetSession() },
            contextProvider: { [weak appModel] in
                appModel?.chatContextSnapshot
            },
            contextEncoder: { try $0.makeSystemContextJSON() },
            conversationContextProvider: { [weak appModel] in
                appModel?.chatConversationContext
            },
            intakeStore: appModel.orchestrationStore
        )
        chatModel.onMontageToolSucceeded = { [weak appModel] success in
            guard let appModel else { return }
            Task { @MainActor in
                await appModel.handleAgentToolFinished(
                    toolName: success.toolName,
                    projection: success.projection,
                    referenceAnalysisProjection: success.referenceAnalysisProjection,
                    referenceReviewProjection: success.referenceReviewProjection,
                    phase18ALiveHandoffProjection: success.phase18ALiveHandoffProjection,
                    phase18ABootstrapHandoffProjection: success.phase18ABootstrapHandoffProjection,
                    candidateReviewHandoffProjection: success.candidateReviewHandoffProjection
                )
            }
        }
        self.chatModel = chatModel
    }
}
