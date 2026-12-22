import Foundation

/// Runs drive_worker.py for one job and answers its questions. They only talk through the worker's own pipes.
@MainActor final class DriveWorker {
    struct Command {
        let program: URL
        let arguments: [String]
    }

    private let process = Process()
    private let input = Pipe()
    private let output = Pipe()
    private var received = Data()
    private var outcome: [String: Any]?
    private var finished: (([String: Any]) -> Void)?

    var progress: ([String: Any]) -> Void = { _ in }
    /// Returns the answer for a question, such as an access token.
    var answer: ([String: Any]) async -> [String: Any] = { _ in [:] }

    init(command: Command) {
        process.executableURL = command.program
        process.arguments = command.arguments
        process.environment = ["HOME": NSHomeDirectory(), "TMPDIR": NSTemporaryDirectory()]
        process.standardInput = input
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        _ = fcntl(input.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1)
    }

    /// Does the job and returns how it ended. A worker that disappears counts as interrupted.
    func run(_ job: [String: Any]) async -> [String: Any] {
        await withCheckedContinuation { continuation in
            finished = { continuation.resume(returning: $0) }
            output.fileHandleForReading.readabilityHandler = { handle in
                let data = handle.availableData
                DispatchQueue.main.async { MainActor.assumeIsolated { self.receive(data) } }
            }
            do {
                try process.run()
                send(job)
            } catch {
                end()
            }
        }
    }

    func stop() {
        guard process.isRunning else { return }
        try? input.fileHandleForWriting.close()
        process.terminate()
        // It may be waiting for a slow connection. Everything it needs to continue is already on disk.
        let process = self.process
        DispatchQueue.global().asyncAfter(deadline: .now() + 5) {
            if process.isRunning { kill(process.processIdentifier, SIGKILL) }
        }
    }

    private func send(_ message: [String: Any]) {
        guard var line = try? JSONSerialization.data(withJSONObject: message) else { return }
        line.append(10)
        try? input.fileHandleForWriting.write(contentsOf: line)
    }

    private func receive(_ data: Data) {
        guard !data.isEmpty else { return end() }
        received.append(data)
        while let newline = received.firstIndex(of: 10) {
            let line = received[received.startIndex..<newline]
            received = Data(received[received.index(after: newline)...])
            guard let message = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any] else { continue }
            if message["event"] as? String == "done" {
                outcome = message
            } else if message["need"] != nil {
                Task { self.send(await self.answer(message)) }
            } else {
                progress(message)
            }
        }
    }

    private func end() {
        output.fileHandleForReading.readabilityHandler = nil
        try? input.fileHandleForWriting.close()
        let answer = finished
        finished = nil
        answer?(outcome ?? ["result": "interrupted"])
    }
}
