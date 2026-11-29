import Foundation
import XCTest
@testable import MontageAgent

final class PackagedBridgeDiscoveryTests: XCTestCase {
    func testSignedBridgeWinsEvenWhenWorkspaceHasAnotherCopy() {
        let resources = URL(fileURLWithPath: "/Applications/Montage.app/Contents/Resources")
        let packaged = resources.appendingPathComponent("bridge/scripts/macos_app_bridge.py").path
        XCTAssertEqual(MontageWorkspaceDiscovery.bridge(workspace: "/work/source", resources: resources,
                                                       fileExists: { _ in true }), packaged)
    }

    func testDevelopmentExecutableWithoutPackagedBridgeUsesWorkspace() {
        let expected = "/work/source/scripts/macos_app_bridge.py"
        XCTAssertEqual(MontageWorkspaceDiscovery.bridge(workspace: "/work/source", resources: nil), expected)
        XCTAssertEqual(MontageWorkspaceDiscovery.bridge(workspace: "/work/source",
            resources: URL(fileURLWithPath: "/build/debug"), fileExists: { _ in false }), expected)
    }
}
