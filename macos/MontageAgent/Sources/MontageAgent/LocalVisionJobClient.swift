import Foundation
import Darwin

// MARK: - Closed job plan

/// The one JSON value written to the worker's stdin.  A job plan is deliberately
/// restricted to a JSON object so the worker never has to guess whether stdin is
/// a command stream or a complete request.
struct LocalVisionJobPlan: Encodable, Equatable, Sendable {
    let jsonValue: JSONValue

    init(object: [String: JSONValue]) {
        self.jsonValue = .object(object)
    }

    init(jsonValue: JSONValue) throws {
        guard case .object = jsonValue else {
            throw LocalVisionJobClientError.invalidPlan
        }
        self.jsonValue = jsonValue
    }

    func encode(to encoder: Encoder) throws {
        try jsonValue.encode(to: encoder)
    }
}

// MARK: - Worker configuration

/// Fixed process configuration for one local worker job.  The client only ever
/// supplies the worker script as the Python process's single argv entry; it has
/// no shell, command string, or caller-provided extra argv/environment seam.
struct LocalVisionJobClientConfiguration: Equatable, Sendable {
    let pythonExecutablePath: String
    let workerScriptPath: String
    let workingDirectoryPath: String?

    init(
        pythonExecutablePath: String,
        workerScriptPath: String,
        workingDirectoryPath: String? = nil
    ) {
        self.pythonExecutablePath = pythonExecutablePath
        self.workerScriptPath = workerScriptPath
        self.workingDirectoryPath = workingDirectoryPath
    }
}

// MARK: - Typed NDJSON events

/// The closed event vocabulary emitted by `local_vision_job.py`.
struct LocalVisionJobEvent: Equatable, Sendable {
    enum Kind: String, CaseIterable, Equatable, Sendable {
        case ready
        case batchStarted = "batch_started"
        case itemCompleted = "item_completed"
        case reviewStarted = "review_started"
        case completed
        case failed
        case cancelled

        var isTerminal: Bool {
            switch self {
            case .completed, .failed, .cancelled:
                return true
            case .ready, .batchStarted, .itemCompleted, .reviewStarted:
                return false
            }
        }
    }

    let kind: Kind
    let jobID: String?
    let model: String?
    let batchIndex: Int?
    let batchCount: Int?
    let itemCount: Int?
    let itemIndex: Int?
    let itemID: String?
    let completedItems: Int?
    let totalItems: Int?
    let reviewKind: String?
    let resultPath: String?
    let code: String?
    let message: String?

    init(
        kind: Kind,
        jobID: String? = nil,
        model: String? = nil,
        batchIndex: Int? = nil,
        batchCount: Int? = nil,
        itemCount: Int? = nil,
        itemIndex: Int? = nil,
        itemID: String? = nil,
        completedItems: Int? = nil,
        totalItems: Int? = nil,
        reviewKind: String? = nil,
        resultPath: String? = nil,
        code: String? = nil,
        message: String? = nil
    ) {
        self.kind = kind
        self.jobID = jobID
        self.model = model
        self.batchIndex = batchIndex
        self.batchCount = batchCount
        self.itemCount = itemCount
        self.itemIndex = itemIndex
        self.itemID = itemID
        self.completedItems = completedItems
        self.totalItems = totalItems
        self.reviewKind = reviewKind
        self.resultPath = resultPath
        self.code = code
        self.message = message
    }

    var isTerminal: Bool { kind.isTerminal }
}

// MARK: - Errors

enum LocalVisionJobClientError: Error, Equatable, LocalizedError, Sendable {
    case invalidPlan
    case invalidExecutable
    case invalidWorkerScript
    case invalidWorkingDirectory
    case launchFailed
    case malformedEvent
    case protocolViolation
    case processFailed(Int32)
    case processTerminatedBySignal(Int32)
    case missingTerminalEvent
    case stdinWriteFailed

    var errorDescription: String? {
        switch self {
        case .invalidPlan:
            return "本地视觉任务计划必须是可编码的 JSON 对象"
        case .invalidExecutable:
            return "本地视觉 Python 可执行文件无效"
        case .invalidWorkerScript:
            return "本地视觉 worker 脚本无效"
        case .invalidWorkingDirectory:
            return "本地视觉 worker 工作目录无效"
        case .launchFailed:
            return "无法启动本地视觉 worker"
        case .malformedEvent:
            return "本地视觉 worker 返回了格式无效的 NDJSON 事件"
        case .protocolViolation:
            return "本地视觉 worker 返回了违反协议的事件"
        case .processFailed(let code):
            return "本地视觉 worker 退出码 \(code)"
        case .processTerminatedBySignal(let signal):
            return "本地视觉 worker 被信号 \(signal) 终止"
        case .missingTerminalEvent:
            return "本地视觉 worker 退出但未返回终态事件"
        case .stdinWriteFailed:
            return "写入本地视觉任务计划失败"
        }
    }
}

// MARK: - Public integration handle

/// A running local vision job.  `cancel()` is idempotent and sends the worker
/// through SIGTERM → bounded grace → SIGKILL if necessary.
final class LocalVisionJobHandle: @unchecked Sendable {
    let events: AsyncThrowingStream<LocalVisionJobEvent, Error>
    private let cancelAction: () -> Void

    init(
        events: AsyncThrowingStream<LocalVisionJobEvent, Error>,
        cancel: @escaping () -> Void
    ) {
        self.events = events
        self.cancelAction = cancel
    }

    func cancel() {
        cancelAction()
    }
}

/// Long-running local Qwen worker client.  Each `start(plan:)` launches one
/// independent process; callers consume `handle.events` and retain the handle
/// while the job is in flight.
final class LocalVisionJobClient: @unchecked Sendable {
    static let readChunkSize = 64 * 1024
    static let maxEventLineBytes = 4 * 1024 * 1024
    static let terminationGrace: TimeInterval = 1.0
    static let terminalExitGrace: TimeInterval = 1.0
    static let exitDrainGrace: TimeInterval = 2.0

    let configuration: LocalVisionJobClientConfiguration

    init(configuration: LocalVisionJobClientConfiguration) {
        self.configuration = configuration
    }

    /// Launches the fixed Python executable with the fixed worker script as a
    /// direct argv array, writes exactly one JSON plan, then closes stdin.
    func start(plan: LocalVisionJobPlan) throws -> LocalVisionJobHandle {
        let planData: Data
        do {
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.sortedKeys]
            planData = try encoder.encode(plan)
        } catch {
            throw LocalVisionJobClientError.invalidPlan
        }
        guard !planData.isEmpty else {
            throw LocalVisionJobClientError.invalidPlan
        }

        let validated = try Self.validate(configuration)
        let (stream, continuation) = AsyncThrowingStream<LocalVisionJobEvent, Error>.makeStream(
            bufferingPolicy: .unbounded
        )
        let run = LocalVisionJobRun(
            planData: planData,
            validatedConfiguration: validated,
            continuation: continuation
        )
        continuation.onTermination = { [weak run] termination in
            if case .cancelled = termination {
                run?.cancel()
            }
        }

        do {
            try run.launch()
        } catch {
            run.abortBeforeReturning()
            throw error
        }

        return LocalVisionJobHandle(events: stream) { [run] in
            run.cancel()
        }
    }

    fileprivate struct ValidatedConfiguration: Sendable {
        let pythonExecutablePath: String
        let workerScriptPath: String
        let workingDirectoryPath: String
    }

    private static func validate(_ configuration: LocalVisionJobClientConfiguration) throws -> ValidatedConfiguration {
        guard isAbsoluteNonNULPath(configuration.pythonExecutablePath),
              FileManager.default.isExecutableFile(atPath: configuration.pythonExecutablePath),
              isRegularFile(configuration.pythonExecutablePath) else {
            throw LocalVisionJobClientError.invalidExecutable
        }
        guard isAbsoluteNonNULPath(configuration.workerScriptPath),
              isRegularFile(configuration.workerScriptPath) else {
            throw LocalVisionJobClientError.invalidWorkerScript
        }

        let workingDirectoryPath = configuration.workingDirectoryPath
            ?? URL(fileURLWithPath: configuration.workerScriptPath).deletingLastPathComponent().path
        guard isAbsoluteNonNULPath(workingDirectoryPath),
              isDirectory(workingDirectoryPath) else {
            throw LocalVisionJobClientError.invalidWorkingDirectory
        }

        return ValidatedConfiguration(
            pythonExecutablePath: configuration.pythonExecutablePath,
            workerScriptPath: configuration.workerScriptPath,
            workingDirectoryPath: workingDirectoryPath
        )
    }

    private static func isAbsoluteNonNULPath(_ path: String) -> Bool {
        path.hasPrefix("/") && !path.contains("\0")
    }

    private static func isRegularFile(_ path: String) -> Bool {
        var directory = ObjCBool(false)
        return FileManager.default.fileExists(atPath: path, isDirectory: &directory) && !directory.boolValue
    }

    private static func isDirectory(_ path: String) -> Bool {
        var directory = ObjCBool(false)
        return FileManager.default.fileExists(atPath: path, isDirectory: &directory) && directory.boolValue
    }
}

// MARK: - Process run

private final class LocalVisionJobRun: @unchecked Sendable {
    private let lock = NSLock()
    private let planData: Data
    private let configuration: LocalVisionJobClient.ValidatedConfiguration
    private let continuation: AsyncThrowingStream<LocalVisionJobEvent, Error>.Continuation

    private let process: Process
    private let stdin: Pipe
    private let stdout: Pipe
    private let stderr: Pipe

    private var stdoutReaderTask: Task<Void, Never>?
    private var stderrReaderTask: Task<Void, Never>?
    private var watcherTask: Task<Void, Never>?
    private var writerTask: Task<Void, Never>?
    private var kernelExitMonitor: KernelExitMonitor?

    private var stdinClosed = false
    private var readHandlesClosed = false
    private var stdoutEOF = false
    private var stderrEOF = false
    private var processLaunched = false
    private var processExited = false
    private var exitInfo: BridgeExitStatus?
    private var stdoutEOFWatchdogScheduled = false
    private var exitWatchdogScheduled = false

    private var streamFinished = false
    private var terminalEventSeen = false
    private var cancellationRequested = false
    private var termSent = false
    private var killSent = false

    private var stdoutFramer = LocalVisionNDJSONFramer()

    init(
        planData: Data,
        validatedConfiguration: LocalVisionJobClient.ValidatedConfiguration,
        continuation: AsyncThrowingStream<LocalVisionJobEvent, Error>.Continuation
    ) {
        self.planData = planData
        self.configuration = validatedConfiguration
        self.continuation = continuation
        self.process = Process()
        self.stdin = Pipe()
        self.stdout = Pipe()
        self.stderr = Pipe()
    }

    deinit {
        kernelExitMonitor?.stop()
        closeStdin()
        closeReadHandles()
        if processLaunched && !processExited {
            kill(process.processIdentifier, SIGKILL)
        }
    }

    func launch() throws {
        process.executableURL = URL(fileURLWithPath: configuration.pythonExecutablePath)
        process.arguments = [configuration.workerScriptPath]
        process.currentDirectoryURL = URL(fileURLWithPath: configuration.workingDirectoryPath, isDirectory: true)

        // Inherit the process environment without exposing or logging it, and
        // prevent Python from mutating a signed/bundled script directory.
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        process.environment = environment

        process.standardInput = stdin
        process.standardOutput = stdout
        process.standardError = stderr
        do {
            try process.run()
        } catch {
            throw LocalVisionJobClientError.launchFailed
        }
        processLaunched = true

        // BridgeClient already proved that Foundation terminationHandler and
        // isRunning can stop updating in a real GUI lifecycle.  Reuse the same
        // kernel NOTE_EXIT/waitid monitor here so a completed or cancelled
        // vision child cannot leave the App waiting forever.
        let exitSignal = ExitSignal()
        let monitor = KernelExitMonitor(pid: process.processIdentifier, signal: exitSignal)
        kernelExitMonitor = monitor
        monitor.start()

        // The parent keeps only stdin's write end and stdout/stderr's read ends.
        try? stdin.fileHandleForReading.close()
        try? stdout.fileHandleForWriting.close()
        try? stderr.fileHandleForWriting.close()

        stdoutReaderTask = Task.detached(priority: .userInitiated) { [weak self] in
            self?.readStdoutLoop()
        }
        stderrReaderTask = Task.detached(priority: .userInitiated) { [weak self] in
            self?.drainStderrLoop()
        }
        watcherTask = Task.detached(priority: .userInitiated) { [weak self] in
            await exitSignal.waitUnconditionally()
            self?.processDidExit(status: exitSignal.exitStatus)
        }
        writerTask = Task.detached(priority: .userInitiated) { [weak self] in
            self?.writePlanAndCloseStdin()
        }
    }

    func abortBeforeReturning() {
        closeStdin()
        if processLaunched && !processExited {
            kill(process.processIdentifier, SIGTERM)
            scheduleKill(after: LocalVisionJobClient.terminationGrace)
        }
    }

    func cancel() {
        var shouldEmitSyntheticCancelled = false
        lock.lock()
        if !cancellationRequested {
            cancellationRequested = true
            shouldEmitSyntheticCancelled = !streamFinished && !terminalEventSeen
        }
        lock.unlock()

        if shouldEmitSyntheticCancelled {
            emitTerminalAndFinish(LocalVisionJobEvent(kind: .cancelled))
        }
        closeStdin()
        sendTermIfNeeded()
        scheduleKill(after: LocalVisionJobClient.terminationGrace)
    }

    private func writePlanAndCloseStdin() {
        do {
            try stdin.fileHandleForWriting.write(contentsOf: planData)
            try stdin.fileHandleForWriting.write(contentsOf: Data([0x0A]))
            closeStdin()
        } catch {
            closeStdin()
            fail(.stdinWriteFailed)
        }
    }

    private func closeStdin() {
        lock.lock()
        guard !stdinClosed else {
            lock.unlock()
            return
        }
        stdinClosed = true
        lock.unlock()
        try? stdin.fileHandleForWriting.close()
    }

    // MARK: Output readers

    private func readStdoutLoop() {
        let fd = stdout.fileHandleForReading.fileDescriptor
        while true {
            var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let ready = poll(&descriptor, 1, 50)
            if ready < 0 {
                if errno == EINTR { continue }
                stdoutDidReachEOF()
                return
            }
            if ready == 0 { continue }

            if (descriptor.revents & Int16(POLLIN)) != 0 {
                guard let chunk = Self.readAvailable(fd: fd) else { continue }
                if chunk.isEmpty {
                    stdoutDidReachEOF()
                    return
                }
                do {
                    let lines = try stdoutFramer.append(chunk)
                    for line in lines {
                        if isStreamFinished { continue }
                        do {
                            let event = try LocalVisionEventParser.parse(line)
                            accept(event)
                        } catch let error as LocalVisionJobClientError {
                            fail(error)
                            return
                        } catch {
                            fail(.malformedEvent)
                            return
                        }
                    }
                } catch {
                    fail(.malformedEvent)
                    return
                }
            } else if (descriptor.revents & Int16(POLLHUP | POLLERR | POLLNVAL)) != 0 {
                stdoutDidReachEOF()
                return
            }
        }
    }

    private func drainStderrLoop() {
        let fd = stderr.fileHandleForReading.fileDescriptor
        while true {
            var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let ready = poll(&descriptor, 1, 50)
            if ready < 0 {
                if errno == EINTR { continue }
                stderrDidReachEOF()
                return
            }
            if ready == 0 { continue }

            if (descriptor.revents & Int16(POLLIN)) != 0 {
                guard let chunk = Self.readAvailable(fd: fd) else { continue }
                if chunk.isEmpty {
                    stderrDidReachEOF()
                    return
                }
                // Deliberately discard stderr.  It is drained continuously to
                // prevent back-pressure, but it is never logged or surfaced as
                // an unbounded string that could contain secrets or prompts.
                _ = chunk.count
            } else if (descriptor.revents & Int16(POLLHUP | POLLERR | POLLNVAL)) != 0 {
                stderrDidReachEOF()
                return
            }
        }
    }

    private static func readAvailable(fd: Int32) -> Data? {
        var buffer = [UInt8](repeating: 0, count: LocalVisionJobClient.readChunkSize)
        while true {
            let count = buffer.withUnsafeMutableBytes { raw -> Int in
                Darwin.read(fd, raw.baseAddress, raw.count)
            }
            if count < 0, errno == EINTR { continue }
            if count < 0, errno == EAGAIN || errno == EWOULDBLOCK { return nil }
            if count <= 0 { return Data() }
            return Data(buffer.prefix(count))
        }
    }

    private var isStreamFinished: Bool {
        lock.lock()
        defer { lock.unlock() }
        return streamFinished
    }

    private func stdoutDidReachEOF() {
        var partialLine: Data?
        lock.lock()
        if stdoutEOF {
            lock.unlock()
            return
        }
        partialLine = stdoutFramer.finish()
        lock.unlock()

        if let partialLine {
            do {
                let event = try LocalVisionEventParser.parse(partialLine)
                accept(event)
            } catch let error as LocalVisionJobClientError {
                fail(error)
            } catch {
                fail(.malformedEvent)
            }
        }

        lock.lock()
        stdoutEOF = true
        let shouldWatchForPrematureExit = !processExited && !streamFinished && !stdoutEOFWatchdogScheduled
        if shouldWatchForPrematureExit {
            stdoutEOFWatchdogScheduled = true
        }
        lock.unlock()

        if shouldWatchForPrematureExit {
            Task.detached(priority: .utility) { [weak self] in
                try? await Task.sleep(nanoseconds: Self.nanoseconds(LocalVisionJobClient.exitDrainGrace))
                self?.failIfStdoutClosedBeforeProcessExit()
            }
        }
        maybeFinishAfterProcessExit()
        closeReadHandlesIfBothEOF()
    }

    private func stderrDidReachEOF() {
        lock.lock()
        stderrEOF = true
        lock.unlock()
        closeReadHandlesIfBothEOF()
    }

    private func failIfStdoutClosedBeforeProcessExit() {
        lock.lock()
        let shouldFail = !processExited && !streamFinished
        lock.unlock()
        if shouldFail {
            fail(.protocolViolation)
        }
    }

    // MARK: Event lifecycle

    private func accept(_ event: LocalVisionJobEvent) {
        if event.isTerminal {
            emitTerminalAndFinish(event)
            scheduleTerminalProcessShutdown()
            return
        }

        lock.lock()
        guard !streamFinished, !terminalEventSeen, !cancellationRequested else {
            lock.unlock()
            return
        }
        lock.unlock()
        continuation.yield(event)
    }

    private func emitTerminalAndFinish(_ event: LocalVisionJobEvent) {
        lock.lock()
        guard !terminalEventSeen, !streamFinished else {
            lock.unlock()
            return
        }
        terminalEventSeen = true
        streamFinished = true
        lock.unlock()

        continuation.yield(event)
        continuation.finish()
    }

    private func fail(_ error: LocalVisionJobClientError) {
        lock.lock()
        guard !streamFinished else {
            lock.unlock()
            return
        }
        streamFinished = true
        lock.unlock()

        continuation.finish(throwing: error)
        closeStdin()
        sendTermIfNeeded()
        scheduleKill(after: LocalVisionJobClient.terminationGrace)
    }

    // MARK: Process lifecycle

    private func processDidExit(status: BridgeExitStatus) {
        lock.lock()
        guard !processExited else {
            lock.unlock()
            return
        }
        processExited = true
        exitInfo = status
        let shouldScheduleWatchdog = !stdoutEOF && !exitWatchdogScheduled
        if shouldScheduleWatchdog {
            exitWatchdogScheduled = true
        }
        lock.unlock()

        if shouldScheduleWatchdog {
            Task.detached(priority: .utility) { [weak self] in
                try? await Task.sleep(nanoseconds: Self.nanoseconds(LocalVisionJobClient.exitDrainGrace))
                self?.finishAfterExitDrainDeadline()
            }
        }
        maybeFinishAfterProcessExit()
        closeReadHandlesIfBothEOF()
    }

    private func finishAfterExitDrainDeadline() {
        lock.lock()
        let shouldFinish = processExited && !streamFinished
        lock.unlock()
        guard shouldFinish else { return }

        // A child or descendant that retained a pipe write end must not keep the
        // App's stream alive forever.  The process is already reaped here; close
        // the read ends after the bounded drain window and deliver the safe
        // status-only failure.
        maybeFinishAfterProcessExit(force: true)
        closeReadHandles()
    }

    private func maybeFinishAfterProcessExit(force: Bool = false) {
        lock.lock()
        guard processExited, !streamFinished, let exitInfo else {
            lock.unlock()
            return
        }
        guard force || stdoutEOF else {
            lock.unlock()
            return
        }
        let cancellation = cancellationRequested
        lock.unlock()

        if cancellation {
            emitTerminalAndFinish(LocalVisionJobEvent(kind: .cancelled))
            return
        }

        switch exitInfo {
        case .exited(let status):
            if status == 0 {
                fail(.missingTerminalEvent)
            } else {
                fail(.processFailed(status))
            }
        case .signalled(let signal, _):
            fail(.processTerminatedBySignal(signal))
        case .unknown:
            fail(.protocolViolation)
        }
    }

    private func closeReadHandlesIfBothEOF() {
        lock.lock()
        let shouldClose = stdoutEOF && stderrEOF
        lock.unlock()
        if shouldClose { closeReadHandles() }
    }

    private func closeReadHandles() {
        lock.lock()
        guard !readHandlesClosed else {
            lock.unlock()
            return
        }
        readHandlesClosed = true
        lock.unlock()
        try? stdout.fileHandleForReading.close()
        try? stderr.fileHandleForReading.close()
    }

    // MARK: Bounded cancellation/escalation

    private func scheduleTerminalProcessShutdown() {
        Task.detached(priority: .utility) { [weak self] in
            try? await Task.sleep(nanoseconds: Self.nanoseconds(LocalVisionJobClient.terminalExitGrace))
            guard let self else { return }
            self.closeStdin()
            self.sendTermIfNeeded()
            self.scheduleKill(after: LocalVisionJobClient.terminationGrace)
        }
    }

    private func sendTermIfNeeded() {
        lock.lock()
        guard processLaunched, !termSent, !processExited else {
            lock.unlock()
            return
        }
        termSent = true
        lock.unlock()
        kill(process.processIdentifier, SIGTERM)
    }

    private func scheduleKill(after delay: TimeInterval) {
        Task.detached(priority: .utility) { [weak self] in
            try? await Task.sleep(nanoseconds: Self.nanoseconds(delay))
            self?.killIfStillRunning()
        }
    }

    private func killIfStillRunning() {
        lock.lock()
        guard processLaunched, !killSent, !processExited else {
            lock.unlock()
            return
        }
        killSent = true
        let pid = process.processIdentifier
        lock.unlock()
        kill(pid, SIGKILL)
    }

    private static func nanoseconds(_ seconds: TimeInterval) -> UInt64 {
        UInt64(max(0, seconds) * 1_000_000_000)
    }
}

// MARK: - NDJSON framing and decoding

private struct LocalVisionNDJSONFramer {
    private var buffer = Data()

    mutating func append(_ chunk: Data) throws -> [Data] {
        buffer.append(chunk)
        var lines: [Data] = []
        while let newline = buffer.firstIndex(of: 0x0A) {
            let line = buffer.subdata(in: buffer.startIndex..<newline)
            buffer.removeSubrange(buffer.startIndex...newline)
            lines.append(line)
        }
        if buffer.count > LocalVisionJobClient.maxEventLineBytes {
            throw LocalVisionJobClientError.malformedEvent
        }
        return lines
    }

    mutating func finish() -> Data? {
        guard !buffer.isEmpty else { return nil }
        let line = buffer
        buffer.removeAll(keepingCapacity: false)
        return line
    }
}

private enum LocalVisionEventParser {
    static func parse(_ line: Data) throws -> LocalVisionJobEvent {
        var data = line
        if data.last == 0x0D { data.removeLast() }
        guard !data.isEmpty,
              let object = try? JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed]),
              let root = object as? [String: Any] else {
            throw LocalVisionJobClientError.malformedEvent
        }

        guard let type = root["type"] as? String,
              let kind = LocalVisionJobEvent.Kind(rawValue: type) else {
            throw LocalVisionJobClientError.malformedEvent
        }

        let allowed = Set([
            "type", "job_id", "model", "batch_index", "batch_count",
            "item_count", "item_index", "item_id", "completed_items",
            "total_items", "review_kind", "result_path", "code", "message",
        ])
        guard Set(root.keys).isSubset(of: allowed) else {
            throw LocalVisionJobClientError.protocolViolation
        }

        let event = LocalVisionJobEvent(
            kind: kind,
            jobID: try string(in: root, key: "job_id"),
            model: try string(in: root, key: "model"),
            batchIndex: try integer(in: root, key: "batch_index"),
            batchCount: try integer(in: root, key: "batch_count"),
            itemCount: try integer(in: root, key: "item_count"),
            itemIndex: try integer(in: root, key: "item_index"),
            itemID: try string(in: root, key: "item_id"),
            completedItems: try integer(in: root, key: "completed_items"),
            totalItems: try integer(in: root, key: "total_items"),
            reviewKind: try string(in: root, key: "review_kind"),
            resultPath: try string(in: root, key: "result_path"),
            code: try string(in: root, key: "code"),
            message: try boundedMessage(in: root)
        )
        try validateRequiredFields(event)
        return event
    }

    private static func validateRequiredFields(_ event: LocalVisionJobEvent) throws {
        let valid: Bool
        switch event.kind {
        case .ready:
            valid = event.jobID != nil && event.model != nil && event.batchCount != nil && event.totalItems != nil
        case .batchStarted:
            valid = event.batchIndex != nil && event.batchCount != nil && event.itemCount != nil
        case .itemCompleted:
            valid = event.itemIndex != nil && event.itemID != nil && event.completedItems != nil && event.totalItems != nil
        case .reviewStarted:
            valid = event.reviewKind != nil
        case .completed:
            valid = event.completedItems != nil && event.totalItems != nil && event.resultPath != nil
        case .failed:
            valid = event.code != nil && event.message != nil
        case .cancelled:
            valid = true
        }
        if !valid { throw LocalVisionJobClientError.protocolViolation }
    }

    private static func string(in object: [String: Any], key: String) throws -> String? {
        guard let value = object[key] else { return nil }
        guard let string = value as? String, !string.isEmpty else {
            throw LocalVisionJobClientError.malformedEvent
        }
        return string
    }

    private static func integer(in object: [String: Any], key: String) throws -> Int? {
        guard let value = object[key] else { return nil }
        guard let number = value as? NSNumber,
              String(cString: number.objCType) != "c",
              number.doubleValue.isFinite,
              number.doubleValue.rounded() == number.doubleValue,
              number.intValue >= 0 else {
            throw LocalVisionJobClientError.malformedEvent
        }
        return number.intValue
    }

    private static func boundedMessage(in object: [String: Any]) throws -> String? {
        guard let value = object["message"] else { return nil }
        guard let message = value as? String, !message.isEmpty else {
            throw LocalVisionJobClientError.malformedEvent
        }
        return String(message.prefix(4096))
    }
}
