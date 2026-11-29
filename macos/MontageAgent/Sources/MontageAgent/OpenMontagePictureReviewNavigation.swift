import Foundation

struct OpenMontagePictureReviewGroup: Identifiable, Equatable {
    struct ID: Hashable {
        let cut: Int
        let composite: Bool
    }
    let id: ID
    let frameIndices: [Int]
    let frames: [OpenMontageReviewFrame]

    var title: String {
        id.composite ? "转场 \(id.cut) → \(id.cut + 1)" :
            frames.contains(where: { $0.retimeSample == true }) ? "镜头 \(id.cut) · 变速采样" : "镜头 \(id.cut)"
    }

    func isComplete(in draft: OpenMontagePictureReviewDraft) -> Bool {
        !frames.isEmpty && frames.allSatisfy(draft.isComplete)
    }

    func requiredImagePaths(for job: OpenMontageJob) -> Set<String> {
        let framePaths = Set(frames.map(\.path))
        var paths = framePaths
        for pair in job.styleComparisonFrames ?? [] where framePaths.contains(pair.path) {
            paths.insert(pair.beforePath)
            paths.insert(pair.referencePath)
        }
        return paths
    }
}

/// Navigation does not write observations, confirmations or review receipts.
struct OpenMontagePictureReviewNavigation {
    private(set) var selectedIndex = 0

    func selectedFrame(in frames: [OpenMontageReviewFrame]) -> OpenMontageReviewFrame? {
        frames.indices.contains(selectedIndex) ? frames[selectedIndex] : nil
    }

    @discardableResult
    mutating func select(_ index: Int, in frames: [OpenMontageReviewFrame]) -> Bool {
        guard frames.indices.contains(index) else { return false }
        selectedIndex = index
        return true
    }

    @discardableResult
    mutating func selectCut(_ cut: Int, in frames: [OpenMontageReviewFrame]) -> Bool {
        guard let index = frames.firstIndex(where: { $0.cutIndex == cut }) else { return false }
        return select(index, in: frames)
    }

    mutating func nextUnfinished(in frames: [OpenMontageReviewFrame], draft: OpenMontagePictureReviewDraft) {
        let indices = Array(frames.indices)
        let order = indices.filter { $0 > selectedIndex } + indices.filter { $0 <= selectedIndex }
        if let next = order.first(where: { !draft.isComplete(frames[$0]) }) { selectedIndex = next }
    }

    static func groups(in frames: [OpenMontageReviewFrame]) -> [OpenMontagePictureReviewGroup] {
        let grouped = Dictionary(grouping: frames.indices) {
            OpenMontagePictureReviewGroup.ID(cut: frames[$0].cutIndex, composite: frames[$0].isEffectComposite)
        }
        return grouped.keys.sorted {
            $0.cut == $1.cut ? (!$0.composite && $1.composite) : $0.cut < $1.cut
        }.map { key in
            let indices = grouped[key]!.sorted {
                frames[$0].recordFrame == frames[$1].recordFrame ? $0 < $1 : frames[$0].recordFrame < frames[$1].recordFrame
            }
            return OpenMontagePictureReviewGroup(id: key, frameIndices: indices, frames: indices.map { frames[$0] })
        }
    }

    func selectedGroupIndex(in groups: [OpenMontagePictureReviewGroup]) -> Int? {
        groups.firstIndex { $0.frameIndices.contains(selectedIndex) }
    }

    mutating func selectGroup(_ index: Int, groups: [OpenMontagePictureReviewGroup], frames: [OpenMontageReviewFrame]) {
        guard groups.indices.contains(index), let first = groups[index].frameIndices.first else { return }
        select(first, in: frames)
    }

    mutating func nextUnfinishedGroup(in groups: [OpenMontagePictureReviewGroup], frames: [OpenMontageReviewFrame],
                                      draft: OpenMontagePictureReviewDraft) {
        let current = selectedGroupIndex(in: groups) ?? -1
        let order = groups.indices.filter { $0 > current } + groups.indices.filter { $0 <= current }
        if let next = order.first(where: { !groups[$0].isComplete(in: draft) }) {
            selectGroup(next, groups: groups, frames: frames)
        }
    }

    mutating func reset() { selectedIndex = 0 }

    static func temporalLabel(at index: Int) -> String {
        ["首帧", "中帧", "末帧"].indices.contains(index) ? ["首帧", "中帧", "末帧"][index] : "帧 \(index + 1)"
    }
}
