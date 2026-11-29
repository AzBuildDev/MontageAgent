import Foundation

/// Pipe reads and process polling block their thread. Keep those loops off
/// Swift's cooperative executor so other sessions can read and renew deadlines.
enum ClaudeBlockingWork {
    static func run(_ body: @escaping @Sendable () -> Void) async {
        await withCheckedContinuation { (completion: CheckedContinuation<Void, Never>) in
            DispatchQueue.global(qos: .userInitiated).async {
                body()
                completion.resume()
            }
        }
    }
}
