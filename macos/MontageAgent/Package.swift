// swift-tools-version: 5.10
import PackageDescription

let package = Package(
    name: "MontageAgent",
    platforms: [.macOS(.v14)],
    products: [
        .executable(name: "MontageAgent", targets: ["MontageAgent"])
    ],
    targets: [
        .executableTarget(name: "MontageAgent"),
        .testTarget(name: "MontageAgentTests", dependencies: ["MontageAgent"])
    ]
)
