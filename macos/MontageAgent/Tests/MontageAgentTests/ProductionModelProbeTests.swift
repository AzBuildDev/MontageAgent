import XCTest
@testable import MontageAgent

final class ProductionModelProbeTests: XCTestCase {
    func testDeepSeekProbeDisablesThinkingAndOnlySendsImagesForPictureModels() throws {
        let endpoint = ProductionModelBinding.builtIn.baseURL
        let pro = try ProductionModelProfile(name: "Pro", baseURL: endpoint, model: "deepseek-v4-pro", usesExistingDeepSeekKey: true)
        let flash = try ProductionModelProfile(name: "Flash", baseURL: endpoint, model: "deepseek-flash", usesExistingDeepSeekKey: true)
        XCTAssertFalse(pro.supportsPictureReview)
        XCTAssertTrue(flash.supportsPictureReview)
        for profile in [pro, flash] {
            let request = try ProductionModelProbe.request(profile, key: "test-only")
            let body = try XCTUnwrap(JSONSerialization.jsonObject(with: XCTUnwrap(request.httpBody)) as? [String: Any])
            XCTAssertEqual(body["model"] as? String, profile.binding.model)
            XCTAssertEqual(body["thinking"] as? [String: String], ["type": "disabled"])
            let messages = try XCTUnwrap(body["messages"] as? [[String: Any]])
            let parts = try XCTUnwrap(messages.first?["content"] as? [[String: Any]])
            XCTAssertEqual(parts.filter { $0["type"] as? String == "image" }.count, profile.supportsPictureReview ? 1 : 0)
        }
        XCTAssertThrowsError(try ProductionModelProfile(name: "Other", baseURL: "https://example.invalid", model: "vision",
                                                       usesExistingDeepSeekKey: true))
    }

    func testCredentialAndPictureRejectionsGiveDifferentFeedback() throws {
        try ProductionModelProbe.checkStatus(200)
        for code in [401, 403] {
            XCTAssertThrowsError(try ProductionModelProbe.checkStatus(code)) { error in
                guard case .refusedCredential(code)? = error as? ProductionModelError else {
                    return XCTFail("Expected credential rejection for HTTP \(code), got \(error)")
                }
            }
        }
        for code in [400, 415, 422] {
            XCTAssertThrowsError(try ProductionModelProbe.checkStatus(code)) { error in
                guard case .refusedImageProbe(code)? = error as? ProductionModelError else {
                    return XCTFail("Expected picture rejection for HTTP \(code), got \(error)")
                }
            }
        }
        XCTAssertThrowsError(try ProductionModelProbe.checkStatus(503)) { error in
            guard case .requestFailed(503)? = error as? ProductionModelError else {
                return XCTFail("Expected API request failure, got \(error)")
            }
        }
    }
}
