import Foundation

/// A read-only discovery result belongs to one confirmation card and one
/// selection. It is never an import receipt or permission to start production.
struct OneSentenceSourceHandoff {
    struct Context: Equatable {
        let draftID: UUID?
        let configuration: AppConfiguration
        let baseline: MontageProductionDraft
        let existingJobIDs: Set<String>
        let selectedJobID: String?
        let jobsReady: Bool

        func matches(_ draft: OneSentenceProductionDraft) -> Bool {
            draftID == draft.id && configuration == draft.configuration &&
                baseline == draft.baseline && existingJobIDs == draft.existingJobIDs &&
                selectedJobID == draft.initialSelectedJobID && jobsReady
        }
    }

    struct Attempt: Equatable {
        let id = UUID()
        let context: Context
        let source: MontageMaterialSource?
    }

    private(set) var pending: Attempt?

    mutating func begin(draft: OneSentenceProductionDraft, context: Context) -> Attempt? {
        guard context.matches(draft), pending == nil else { return nil }
        let attempt = Attempt(context: context, source: draft.source)
        pending = attempt
        return attempt
    }

    func accepts(_ attempt: Attempt, draft: OneSentenceProductionDraft,
                 context: Context, cancelled: Bool) -> Bool {
        !cancelled && pending == attempt && context == attempt.context &&
            context.matches(draft) && draft.source == attempt.source
    }

    /// An older completion cannot clear a newer in-flight attempt.
    @discardableResult
    mutating func finish(_ attempt: Attempt) -> Bool {
        guard pending == attempt else { return false }
        pending = nil
        return true
    }

    mutating func cancel() { pending = nil }
}
