import CryptoKit
import Foundation

/// The recovery code is an age private key. It is made, tested and used here, through pipes to age's own
/// programs. It is never written to a file, passed as an argument or given to another part of RepoHub.
struct RecoveryCode {
    enum Failure: Error { case unavailable }

    let tools: URL  // The folder with age and age-keygen.

    struct New {
        let code: String
        let recipient: String
    }

    /// Runs a program with an empty environment, so that age looks for no plugin. `input` must be short.
    private func run(_ program: String, _ arguments: [String], input: Data) throws -> (ended: Bool, output: Data) {
        let process = Process()
        process.executableURL = tools.appendingPathComponent(program)
        process.arguments = arguments
        process.environment = [:]
        let (entrance, exit) = (Pipe(), Pipe())
        process.standardInput = entrance
        process.standardOutput = exit
        process.standardError = FileHandle.nullDevice
        _ = fcntl(entrance.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1)
        do { try process.run() } catch { throw Failure.unavailable }
        try? entrance.fileHandleForWriting.write(contentsOf: input)
        try? entrance.fileHandleForWriting.close()
        let output = exit.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return (process.terminationReason == .exit && process.terminationStatus == 0, output)
    }

    func create() throws -> New {
        let result = try run("age-keygen", [], input: Data())
        let lines = String(decoding: result.output, as: UTF8.self).split(separator: "\n").map(String.init)
        guard result.ended, let code = lines.compactMap(Self.cleaned).first,
              let recipient = lines.first(where: { $0.hasPrefix("# public key: ") })?.dropFirst(14),
              recipient.hasPrefix("age1pq1") else { throw Failure.unavailable }
        return New(code: code, recipient: String(recipient))
    }

    /// The code in what the person pasted, or nil when it isn't one.
    static func cleaned(_ text: String) -> String? {
        let code = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return code.range(of: "^AGE-SECRET-KEY-PQ-1[A-Z0-9]{58}$", options: .regularExpression) == nil ? nil : code
    }

    /// Tells codes apart without revealing anything about them. drive_copies.py makes the same value.
    static func fingerprint(of recipient: String) -> String {
        String(SHA256.hash(data: Data(recipient.utf8)).map { String(format: "%02x", $0) }.joined().prefix(16))
    }

    func recipient(of code: String) -> String? {
        guard let result = try? run("age-keygen", ["-y", "-"], input: Data((code + "\n").utf8)), result.ended else { return nil }
        return String(decoding: result.output, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// Prove that this code opens what the public key encrypts, with a small made-up file.
    func opens(_ code: String, recipient: String) -> Bool {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent("repohub-code-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: folder) }
        let sample = Data(UUID().uuidString.utf8)
        do {
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
            let encrypted = folder.appendingPathComponent("test.age")
            let plain = folder.appendingPathComponent("test")
            guard try run("age", ["--encrypt", "-r", recipient, "-o", encrypted.path], input: sample).ended,
                  open(encrypted, into: plain, code: code) else { return false }
            return try Data(contentsOf: plain) == sample
        } catch {
            return false
        }
    }

    func open(_ encrypted: URL, into plain: URL, code: String) -> Bool {
        (try? run("age", ["--decrypt", "-i", "-", "-o", plain.path, encrypted.path], input: Data((code + "\n").utf8)).ended) == true
    }
}
