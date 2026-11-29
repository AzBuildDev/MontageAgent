import Foundation

/// Small App-owned recovery marker for a local reference-vision job.  It
/// persists orchestration inputs, mechanical projection and bounded job state;
/// model observations remain in their existing analysis artifacts.
struct ReferenceVisionRecoveryRecord: Codable, Equatable, Sendable {
    static let schemaVersion = 1

    struct MaterialSource: Codable, Equatable, Sendable {
        let kind: String
        let path: String
        let expectedSHA256: String?

        enum CodingKeys: String, CodingKey {
            case kind, path
            case expectedSHA256 = "expected_sha256"
        }

        init(_ source: MontageMaterialSource) {
            kind = source.kind
            path = source.path
            expectedSHA256 = source.expectedSHA256
        }

        var value: MontageMaterialSource? {
            switch kind {
            case "database":
                return .database(path: path, expectedSHA256: expectedSHA256)
            case "inventory" where expectedSHA256 == nil:
                return .inventory(path: path)
            default:
                return nil
            }
        }
    }

    let schemaVersion: Int
    let workspaceRoot: String
    let runRoot: String
    let mode: String
    let profile: String
    let targetDurationSeconds: Double
    let idea: String?
    let materialSource: MaterialSource
    let referenceAnalysis: ReferenceAnalysisResult
    let job: ReferenceVisionJobState
    let canonicalReviewProjection: ReferenceReviewProjection?

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case workspaceRoot = "workspace_root"
        case runRoot = "run_root"
        case mode, profile
        case targetDurationSeconds = "target_duration_seconds"
        case idea
        case materialSource = "material_source"
        case referenceAnalysis = "reference_analysis"
        case job
        case canonicalReviewProjection = "canonical_review_projection"
    }

    init(
        configuration: AppConfiguration,
        state: MontageOrchestrationState,
        analysis: ReferenceAnalysisResult,
        job: ReferenceVisionJobState,
        canonicalReviewProjection: ReferenceReviewProjection?
    ) {
        schemaVersion = Self.schemaVersion
        workspaceRoot = configuration.workspaceRoot
        runRoot = configuration.runRoot
        mode = state.mode.rawValue
        profile = state.profile.rawValue
        targetDurationSeconds = state.targetDurationSeconds
        idea = state.mode == .hybrid ? state.idea : nil
        materialSource = MaterialSource(state.materialSource!)
        referenceAnalysis = analysis
        self.job = job
        self.canonicalReviewProjection = canonicalReviewProjection
    }

    func restoredState(configuration: AppConfiguration) -> MontageOrchestrationState? {
        guard schemaVersion == Self.schemaVersion,
              workspaceRoot == configuration.workspaceRoot,
              runRoot == configuration.runRoot,
              let mode = MontageEntryMode(rawValue: mode),
              mode == .remake || mode == .hybrid,
              let profile = MontageProductionProfile(rawValue: profile),
              let source = materialSource.value,
              job.phase != .idle,
              referenceAnalysis.passesProjectionValidation,
              referenceAnalysis.referenceSourcePath != nil,
              job.totalItems == referenceAnalysis.shotCount,
              job.completedItems >= 0,
              job.completedItems <= job.totalItems,
              job.batchIndex >= 0,
              job.batchCount >= 0,
              job.batchIndex <= job.batchCount else { return nil }

        var state = MontageOrchestrationState.default
        state.workspaceRoot = workspaceRoot
        state.mode = mode
        state.profile = profile
        state.targetDurationSeconds = targetDurationSeconds
        state.idea = idea ?? ""
        state.materialSource = source
        state.referenceVideoPath = referenceAnalysis.referenceSourcePath!
        guard (try? MontageContextSnapshot(state: state)) != nil else { return nil }

        if let projection = canonicalReviewProjection {
            guard projection.passesValidation,
                  projection.mechanicalAnalysisPath == referenceAnalysis.mechanicalAnalysisPath,
                  projection.mechanicalAnalysisSHA256 == referenceAnalysis.mechanicalAnalysisSHA256,
                  projection.referenceFileSHA256 == referenceAnalysis.referenceFileSHA256,
                  projection.shotCount == referenceAnalysis.shotCount,
                  projection.frameCount == referenceAnalysis.frameCount else { return nil }
        }
        if job.phase == .completed, canonicalReviewProjection == nil { return nil }
        if job.phase == .conflict, job.conflicts.isEmpty { return nil }
        return state
    }
}

enum ReferenceVisionRecoveryStore {
    static let filename = ".montage-reference-vision-state.json"

    static func fileURL(runRoot: String) -> URL {
        URL(fileURLWithPath: runRoot, isDirectory: true).appendingPathComponent(filename)
    }

    static func load(runRoot: String) -> ReferenceVisionRecoveryRecord? {
        guard let data = try? Data(contentsOf: fileURL(runRoot: runRoot)) else { return nil }
        return try? JSONDecoder().decode(ReferenceVisionRecoveryRecord.self, from: data)
    }

    static func save(_ record: ReferenceVisionRecoveryRecord) throws {
        let url = fileURL(runRoot: record.runRoot)
        try FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        try encoder.encode(record).write(to: url, options: .atomic)
    }

    static func clear(runRoot: String) {
        try? FileManager.default.removeItem(at: fileURL(runRoot: runRoot))
    }
}

extension ReferenceReviewProjection {
    init(readback: ReferenceReviewReadback) {
        self.init(
            mechanicalAnalysisPath: readback.mechanicalAnalysisPath,
            mechanicalAnalysisSHA256: readback.mechanicalAnalysisSHA256,
            referenceFrameReviewPath: readback.referenceFrameReviewPath,
            referenceFrameReviewSHA256: readback.referenceFrameReviewSHA256,
            qualitySidecarPath: readback.qualitySidecarPath,
            qualitySidecarSHA256: readback.qualitySidecarSHA256,
            referenceFileSHA256: readback.referenceFileSHA256,
            status: readback.status,
            understandingStatus: readback.understandingStatus,
            nextAction: readback.nextAction,
            audioStatus: readback.audioStatus,
            reviewer: readback.reviewer,
            shotCount: readback.shotCount,
            frameCount: readback.frameCount
        )
    }
}
