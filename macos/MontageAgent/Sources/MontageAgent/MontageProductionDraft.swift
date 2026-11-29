import Foundation

/// User inputs only; no run, review, permission token or engine-health fields.
struct MontageProductionDraft: Codable, Equatable, Sendable {
    let workspaceRoot: String
    let mode: MontageEntryMode
    let profile: MontageProductionProfile
    let targetDurationSeconds: Double
    let idea: String
    let materialSource: MontageMaterialSource?
    let referenceVideoPath: String

    init(state: MontageOrchestrationState) {
        workspaceRoot = state.workspaceRoot
        mode = state.mode
        profile = state.profile
        targetDurationSeconds = state.targetDurationSeconds
        idea = state.idea
        materialSource = state.materialSource
        referenceVideoPath = state.referenceVideoPath
    }

    func restoredState(workspaceRoot: String) -> MontageOrchestrationState? {
        guard self.workspaceRoot == workspaceRoot else { return nil }
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot(workspaceRoot)
        state.setMode(mode)
        state.setProfile(profile)
        state.setTargetDuration(targetDurationSeconds)
        state.setIdea(idea)
        state.setMaterialSource(materialSource)
        state.setReferenceVideo(referenceVideoPath)
        return state
    }
}

/// Local App preferences, separate from the frozen Windows database/protocol.
struct MontageProductionDraftStore {
    let defaults: UserDefaults

    static func key(workspaceRoot: String) -> String {
        "montage.productionDraft." + workspaceRoot
    }

    func load(workspaceRoot: String) -> MontageProductionDraft? {
        guard let data = defaults.data(forKey: Self.key(workspaceRoot: workspaceRoot)),
              let draft = try? JSONDecoder().decode(MontageProductionDraft.self, from: data),
              draft.workspaceRoot == workspaceRoot else { return nil }
        return draft
    }

    func save(_ draft: MontageProductionDraft) {
        guard !draft.workspaceRoot.isEmpty,
              let data = try? JSONEncoder().encode(draft) else { return }
        defaults.set(data, forKey: Self.key(workspaceRoot: draft.workspaceRoot))
    }
}
