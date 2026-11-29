import Foundation
import CryptoKit

/// Text drafts only: restoring a draft never restores approval checkboxes.
struct PictureObservationStore {
    struct Scope: Codable, Equatable {
        let job: String
        let plan: String
        let evidence: [String: String]
    }
    struct Record: Codable {
        let scope: Scope
        let observations: [String: String]
    }
    let directory: URL
    static let live = Self(directory: FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        .appendingPathComponent("MontageAgent/PictureObservationDrafts", isDirectory: true))

    static func scope(job: String, plan: String, paths: [String]) throws -> Scope {
        var evidence: [String: String] = [:]
        for path in paths {
            let url = URL(fileURLWithPath: path)
            let attributes = try FileManager.default.attributesOfItem(atPath: path)
            guard attributes[.type] as? FileAttributeType == .typeRegular,
                  let size = attributes[.size] as? NSNumber, size.intValue <= 32 * 1024 * 1024 else {
                throw CocoaError(.fileReadCorruptFile)
            }
            evidence[path] = SHA256.hash(data: try Data(contentsOf: url)).map { String(format: "%02x", $0) }.joined()
        }
        return Scope(job: job, plan: plan, evidence: evidence)
    }
    private func file(_ scope: Scope) throws -> URL {
        let encoder = JSONEncoder(); encoder.outputFormatting = .sortedKeys
        let key = SHA256.hash(data: try encoder.encode(scope)).map { String(format: "%02x", $0) }.joined()
        return directory.appendingPathComponent(key + ".json")
    }
    func save(_ observations: [String: String], scope: Scope) throws {
        guard observations.count <= 4096,
              observations.allSatisfy({ scope.evidence[$0.key] != nil && $0.value.count <= 2000 }) else {
            throw CocoaError(.fileWriteInvalidFileName)
        }
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                               attributes: [.posixPermissions: 0o700])
        let data = try JSONEncoder().encode(Record(scope: scope, observations: observations))
        guard data.count <= 4 * 1024 * 1024 else { throw CocoaError(.fileWriteOutOfSpace) }
        try data.write(to: file(scope), options: .atomic)
    }
    func load(_ scope: Scope) throws -> [String: String] {
        let url = try file(scope)
        guard FileManager.default.fileExists(atPath: url.path) else { return [:] }
        let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
        guard attributes[.type] as? FileAttributeType == .typeRegular,
              let size = attributes[.size] as? NSNumber, size.intValue <= 4 * 1024 * 1024 else {
            throw CocoaError(.fileReadCorruptFile)
        }
        let record = try JSONDecoder().decode(Record.self, from: Data(contentsOf: url))
        guard record.scope == scope, record.observations.count <= 4096,
              record.observations.allSatisfy({ scope.evidence[$0.key] != nil && $0.value.count <= 2000 }) else {
            throw CocoaError(.fileReadCorruptFile)
        }
        return record.observations
    }
}
