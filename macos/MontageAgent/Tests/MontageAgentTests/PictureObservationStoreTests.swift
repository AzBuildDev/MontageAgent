import XCTest
@testable import MontageAgent

final class PictureObservationStoreTests: XCTestCase {
    func testReopenRestoresTextWithoutApproval() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let scope = PictureObservationStore.Scope(job: "job", plan: "plan", evidence: ["frame": "hash"])
        try PictureObservationStore(directory: root).save(["frame": "实际观察"], scope: scope)
        let restored = try PictureObservationStore(directory: root).load(scope)
        var draft = OpenMontagePictureReviewDraft(); draft.observations = restored
        XCTAssertEqual(restored["frame"], "实际观察")
        XCTAssertTrue(draft.confirmedPaths.isEmpty)
        for other in [PictureObservationStore.Scope(job: "other", plan: "plan", evidence: scope.evidence),
                      .init(job: "job", plan: "changed", evidence: scope.evidence),
                      .init(job: "job", plan: "plan", evidence: ["frame": "changed"])] {
            XCTAssertTrue(try PictureObservationStore(directory: root).load(other).isEmpty)
        }
    }
    func testInvalidAndForeignNotesCannotReplaceDraft() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let store = PictureObservationStore(directory: root)
        let scope = PictureObservationStore.Scope(job: "job", plan: "plan", evidence: ["frame": "hash"])
        try store.save(["frame": "saved"], scope: scope)
        XCTAssertThrowsError(try store.save(["other": "foreign"], scope: scope))
        XCTAssertThrowsError(try store.save(["frame": String(repeating: "x", count: 2001)], scope: scope))
        XCTAssertEqual(try store.load(scope), ["frame": "saved"])
    }
    func testChangedEvidenceBytesInvalidateSavedText() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let frame = root.appendingPathComponent("frame")
        try Data("original".utf8).write(to: frame)
        let original = try PictureObservationStore.scope(job: "job", plan: "plan", paths: [frame.path])
        let store = PictureObservationStore(directory: root.appendingPathComponent("drafts"))
        try store.save([frame.path: "original observation"], scope: original)
        try Data("changed".utf8).write(to: frame)
        let changed = try PictureObservationStore.scope(job: "job", plan: "plan", paths: [frame.path])
        XCTAssertNotEqual(changed, original)
        XCTAssertTrue(try store.load(changed).isEmpty)
    }
    func testCorruptRecordFailsWithoutAcceptance() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let store = PictureObservationStore(directory: root)
        let scope = PictureObservationStore.Scope(job: "job", plan: "plan", evidence: ["frame": "hash"])
        try store.save(["frame": "saved"], scope: scope)
        let file = try XCTUnwrap(FileManager.default.contentsOfDirectory(at: root, includingPropertiesForKeys: nil).first)
        try Data("broken".utf8).write(to: file)
        XCTAssertThrowsError(try store.load(scope))
    }
}
