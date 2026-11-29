import XCTest
import SwiftUI
import AppKit
@testable import MontageAgent

@MainActor
final class ToolActivityPanelTests: XCTestCase {
    func testInterruptedRowShowsUnknownOutcomeAndUpdatesSameNativeRow() {
        let view = ToolActivityScrollView()
        var activity = ClaudeToolActivity(id: "pending", name: "montage_prepare_openmontage",
                                          detail: "请求保留", state: .running)
        view.update([activity])
        let row = view.rows[0]
        activity.state = .interrupted
        view.update([activity])
        XCTAssertTrue(view.rows[0] === row)
        XCTAssertEqual(row.rootView.activity.detail, "请求保留")
        let model = ToolActivityRowModel(activity: row.rootView.activity)
        XCTAssertEqual(model.stateTitle, "已中断")
        XCTAssertEqual(model.completionFootnote, ToolActivityRowModel.interruptionFootnote)
        XCTAssertNotEqual(model.completionFootnote, ToolActivityRowModel.completionFootnote)
        XCTAssertNotNil(row.accessibilityChildren())
    }

    private func activities(_ count: Int) -> [ClaudeToolActivity] {
        (0..<count).map {
            ClaudeToolActivity(id: "tool-\($0)", name: "montage_search_retrieval_v2",
                               detail: String(repeating: "complete evidence preview ", count: 20),
                               state: .succeeded, runProjection: nil)
        }
    }

    func testExpandedHistoryStaysBoundedAsToolCountGrows() {
        for count in [1, 7, 100] {
            let view = NSHostingView(rootView: ToolActivityPanel(activities: activities(count), isExpanded: true))
            view.frame = NSRect(x: 0, y: 0, width: 700, height: 600)
            view.layoutSubtreeIfNeeded()
            XCTAssertGreaterThan(view.fittingSize.height, 160)
            XCTAssertLessThan(view.fittingSize.height, 210)
        }
    }

    func testHistoryStartsCollapsedAndRetainsEveryActivity() {
        let history = activities(100)
        let panel = ToolActivityPanel(activities: history)
        XCTAssertEqual(panel.activities.count, 100)
        let view = NSHostingView(rootView: panel)
        view.frame = NSRect(x: 0, y: 0, width: 700, height: 600)
        view.layoutSubtreeIfNeeded()
        XCTAssertGreaterThan(view.fittingSize.height, 0)
        XCTAssertLessThan(view.fittingSize.height, 50)
    }

    func testExpandedHistorySupportsLiveUpdatesAndAccessibilityTraversal() {
        let view = NSHostingView(rootView: ToolActivityPanel(activities: activities(18), isExpanded: true))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 700, height: 600),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = view
        defer { window.close() }

        for count in [18, 19, 100, 7] {
            var history = activities(count)
            history[count - 1].state = .running
            view.rootView = ToolActivityPanel(activities: history, isExpanded: true)
            view.layoutSubtreeIfNeeded()
            XCTAssertEqual(view.rootView.activities.count, count)
            XCTAssertLessThan(view.fittingSize.height, 210)
            XCTAssertNotNil(view.accessibilityChildren())

            history[count - 1].state = .succeeded
            view.rootView = ToolActivityPanel(activities: history, isExpanded: true)
            view.layoutSubtreeIfNeeded()
            XCTAssertNotNil(view.accessibilityChildren())
        }
    }

    func testNativeHistoryScrollsBothEndsAndPreservesUpdatedRowIdentity() {
        let view = ToolActivityScrollView()
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 700, height: 160),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = view
        defer { window.close() }
        var history = activities(100)
        view.update(history)
        window.contentView?.layoutSubtreeIfNeeded()
        XCTAssertEqual(view.rows.count, 100)
        let last = view.rows[99]
        XCTAssertNotNil(last.accessibilityChildren())
        XCTAssertTrue(view.documentView!.isFlipped)
        XCTAssertGreaterThan(view.documentView!.frame.height, view.contentView.bounds.height)
        let bottom = view.documentView!.frame.height - view.contentView.bounds.height
        view.contentView.scroll(to: NSPoint(x: 0, y: bottom))
        view.reflectScrolledClipView(view.contentView)
        XCTAssertEqual(view.contentView.bounds.origin.y, bottom, accuracy: 1)

        history[99].state = .failed
        view.update(history)
        XCTAssertTrue(view.rows[99] === last)
        XCTAssertEqual(last.rootView.activity.state, .failed)
        view.contentView.scroll(to: .zero)
        view.reflectScrolledClipView(view.contentView)
        XCTAssertEqual(view.contentView.bounds.origin.y, 0, accuracy: 1)
        history.append(activities(101)[100])
        view.update(history)
        view.layoutSubtreeIfNeeded()
        XCTAssertEqual(view.rows.count, 101)
        for row in view.rows {
            XCTAssertEqual(row.frame.width, view.contentView.bounds.width, accuracy: 1)
        }
        XCTAssertTrue(view.rows[99] === last)
        view.update(Array(history.prefix(7)))
        XCTAssertEqual(view.rows.count, 7)
        XCTAssertTrue(view.rows[0].rootView.activity.id == "tool-0")
    }
}
