import Foundation
import CryptoKit
import Darwin

/// Evidence for clearing only our print-only probe from a cancelled empty session.
struct CancelledConsoleProbe: Equatable {
    let text: String
    let marker: String
    let workDirectory: URL
    let sessionDirectory: URL
    let hashes: [String: String]

    private static func isCanonical(_ url: URL) -> Bool {
        // Foundation rewrites /private/var to /var on macOS, even though /var
        // is the symlink. Compare the actual filesystem path instead.
        guard let resolved = Darwin.realpath(url.path, nil) else { return false }
        defer { free(resolved) }
        return String(cString: resolved) == url.path
    }

    private static func bytes(_ url: URL) throws -> Data {
        guard isCanonical(url) else {
            throw ResolveConsoleStartError.message("旧探针记录路径包含别名，未清理输入。")
        }
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw ResolveConsoleStartError.message("无法读取旧探针记录，未清理输入。") }
        defer { close(fd) }
        var before = stat(), after = stat(), final = stat()
        guard fstat(fd, &before) == 0, before.st_mode & S_IFMT == S_IFREG,
              before.st_uid == getuid(), before.st_mode & 0o022 == 0,
              before.st_nlink == 1, before.st_size > 0, before.st_size <= 65_536 else {
            throw ResolveConsoleStartError.message("旧探针记录类型、大小或权限异常，未清理输入。")
        }
        let data = try FileHandle(fileDescriptor: fd, closeOnDealloc: false).read(upToCount: 65_537) ?? Data()
        func same(_ a: stat, _ b: stat) -> Bool {
            a.st_dev == b.st_dev && a.st_ino == b.st_ino && a.st_size == b.st_size
                && a.st_mtimespec.tv_sec == b.st_mtimespec.tv_sec && a.st_mtimespec.tv_nsec == b.st_mtimespec.tv_nsec
                && a.st_ctimespec.tv_sec == b.st_ctimespec.tv_sec && a.st_ctimespec.tv_nsec == b.st_ctimespec.tv_nsec
                && a.st_mode == b.st_mode && a.st_nlink == b.st_nlink
        }
        guard data.count == before.st_size, fstat(fd, &after) == 0, lstat(url.path, &final) == 0,
              same(before, after), same(after, final) else {
            throw ResolveConsoleStartError.message("旧探针记录读取时发生变化，未清理输入。")
        }
        return data
    }

    private static func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    static func find(text: String, workDirectory: URL) throws -> Self? {
        guard let range = text.range(of: #"^print\('MONTAGE_START_CHECK_[0-9A-F]{32}'\)$"#, options: .regularExpression),
              range.lowerBound == text.startIndex, range.upperBound == text.endIndex else { return nil }
        guard isCanonical(workDirectory) else { return nil }
        let marker = String(text.dropFirst(7).dropLast(2))
        let folders = try FileManager.default.contentsOfDirectory(at: workDirectory, includingPropertiesForKeys: nil)
            .filter { $0.lastPathComponent.range(of: #"^resolve-connection-[0-9a-f]{32}$"#, options: .regularExpression) != nil }
        guard folders.count <= 2048 else { return nil }
        let candidates = folders.filter {
            (try? FileManager.default.attributesOfItem(atPath: $0.appendingPathComponent("software-probe-\(marker).json").path)) != nil
        }
        guard candidates.count == 1, let folder = candidates.first else { return nil }
        let session = folder.appendingPathComponent("session")
        let names = try FileManager.default.contentsOfDirectory(atPath: session.path)
        guard Set(names) == ["session.json", "host-cancelled.json"],
              (try? FileManager.default.attributesOfItem(atPath: folder.appendingPathComponent("software-start-submitted.json").path)) == nil else { return nil }
        var hashes: [String: String] = [:]
        func object(_ url: URL) throws -> [String: Any] {
            let data = try bytes(url)
            hashes[url.path] = digest(data)
            guard let value = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                throw ResolveConsoleStartError.message("旧探针记录无效，未清理输入。")
            }
            return value
        }
        let probe = try object(folder.appendingPathComponent("software-probe-\(marker).json"))
        let queue = try object(session.appendingPathComponent("session.json"))
        let cancelled = try object(session.appendingPathComponent("host-cancelled.json"))
        let connection = try object(folder.appendingPathComponent("connection.json"))
        guard probe["marker"] as? String == marker, probe["phase"] as? String == "prepared",
              ["systemEvents", "axConfirm"].contains(probe["route"] as? String ?? ""),
              let at = probe["at"] as? Double, at.isFinite,
              let details = cancelled["details"] as? [String: Any],
              let cancelledAt = details["cancelled_at"] as? Double, cancelledAt.isFinite, cancelledAt >= at,
              queue["schema"] as? String == "resolve-internal-session/v1",
              let sessionID = queue["session_id"] as? String, !sessionID.isEmpty,
              cancelled["schema"] as? String == "resolve-internal-host-record/v1",
              cancelled["kind"] as? String == "cancelled", cancelled["session_id"] as? String == sessionID,
              connection["format"] as? String == "montage-internal-connection-1",
              connection["session_id"] as? String == sessionID,
              connection["session_sha256"] as? String == hashes[session.appendingPathComponent("session.json").path] else { return nil }
        for (path, expected) in hashes where try digest(bytes(URL(fileURLWithPath: path))) != expected {
            throw ResolveConsoleStartError.message("旧探针记录发生变化，未清理输入。")
        }
        guard Set(try FileManager.default.contentsOfDirectory(atPath: session.path)) == Set(names) else { return nil }
        return Self(text: text, marker: marker, workDirectory: workDirectory, sessionDirectory: session, hashes: hashes)
    }

    func revalidate() throws {
        guard try Self.find(text: text, workDirectory: workDirectory) == self else {
            throw ResolveConsoleStartError.message("旧探针所属会话已改变，未清理输入。")
        }
    }

    func recordCleared(in directory: URL) throws {
        let data = try JSONSerialization.data(withJSONObject: ["status": "cancelled_print_probe_cleared",
            "marker": marker, "source_session": sessionDirectory.path, "source_hashes": hashes,
            "cleared_at": Date().timeIntervalSince1970])
        try data.write(to: directory.appendingPathComponent("software-probe-cleanup-\(UUID().uuidString).json"), options: .withoutOverwriting)
    }
}
