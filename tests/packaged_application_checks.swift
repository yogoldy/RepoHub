import Foundation
import CryptoKit

@main enum Checks {
    static func main() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".app")
        defer { try? FileManager.default.removeItem(at: root) }
        let contents = root.appendingPathComponent("Contents")
        let resources = contents.appendingPathComponent("Resources")
        try FileManager.default.createDirectory(at: resources, withIntermediateDirectories: true)
        let identity = "com.leogoldberg.repohub.test.integrity." + UUID().uuidString.lowercased()
        let info: [String: Any] = ["CFBundleIdentifier": identity, "RepoHubTestMode": true,
                    "CFBundleVersion": "100", "CFBundleShortVersionString": "0.2.0"]
        let infoData = try PropertyListSerialization.data(fromPropertyList: info, format: .xml, options: 0)
        try infoData.write(to: contents.appendingPathComponent("Info.plist"))
        let data = Data("original helper".utf8)
        let helper = resources.appendingPathComponent("helper.py")
        try data.write(to: helper)
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        let manifest: [String: Any] = ["schema": 1, "source_revision": String(repeating: "a", count: 40),
            "build": "100", "version": "0.2.0", "bundle_id": info["CFBundleIdentifier"]!,
            "files": ["helper.py": ["sha256": digest]]]
        try JSONSerialization.data(withJSONObject: manifest).write(to: resources.appendingPathComponent("release.json"))
        let bundle = Bundle(url: root)!
        _ = try PackagedApplication.verify(resources: resources, bundle: bundle)
        let application = try PackagedApplication(bundle: bundle)
        defer { try? FileManager.default.removeItem(at: application.stateDirectory.deletingLastPathComponent()) }
        let initialConfig = try Data(contentsOf: application.configURL)
        let config = try JSONSerialization.jsonObject(with: initialConfig) as! [String: Any]
        precondition(config["setup_required"] as? Bool == true)
        precondition(config["port"] as? Int == 8879)
        precondition(application.testMode)
        _ = try PackagedApplication(bundle: bundle)
        let retainedConfig = try Data(contentsOf: application.configURL)
        precondition(retainedConfig == initialConfig)
        let preferences = UserDefaults(suiteName: identity)!
        defer { preferences.removePersistentDomain(forName: identity) }
        preferences.set(["channel": "dev", "revision": UUID().uuidString],
            forKey: UpdateChannelSettings.key)
        // The answer comes from the last status check, never from waiting for the helper.
        let idle: [String: Any] = ["backup": ["running": false]]
        precondition(HelperActivity.from(status: idle, age: 5, restoringCopy: false) == .idle)
        precondition(HelperActivity.from(status: ["backup": ["running": true]], age: 5, restoringCopy: false) == .busy)
        precondition(HelperActivity.from(status: [:], age: 5, restoringCopy: false) == .busy)
        precondition(HelperActivity.from(status: idle.merging(["restore": ["current": ["state": "running"]]]) { $1 }, age: 5, restoringCopy: false) == .busy)
        precondition(HelperActivity.from(status: idle.merging(["restore": ["current": ["state": "done"]]]) { $1 }, age: 5, restoringCopy: false) == .idle)
        precondition(HelperActivity.from(status: ["backup": ["running": true]], age: 61, restoringCopy: false) == .unavailable)
        precondition(HelperActivity.from(status: nil, age: 0, restoringCopy: false) == .unavailable)
        precondition(HelperActivity.from(status: idle, age: 5, restoringCopy: true) == .busy)
        let ordinaryUpdates = AppUpdates(application: application, preferences: preferences)
        ordinaryUpdates.record("ready", reason: "matching_helper")
        let updateFile = application.stateDirectory.appendingPathComponent("update-status.json")
        func updateEvidence() throws -> [String: String] {
            try JSONSerialization.jsonObject(with: Data(contentsOf: updateFile)) as! [String: String]
        }
        var update = try updateEvidence()
        precondition(update["update_channel"] == "stable")
        precondition(update["experimental_channels"] == "disabled")
        precondition(ordinaryUpdates.channelSettings()["channel"] == update["update_channel"])
        preferences.set(true, forKey: UpdateChannelSettings.experimentalKey)
        ordinaryUpdates.record("checking", reason: "user_requested")
        update = try updateEvidence()
        precondition(update["update_channel"] == "stable")
        let experimentalUpdates = AppUpdates(application: application, preferences: preferences)
        experimentalUpdates.record("ready", reason: "matching_helper")
        update = try updateEvidence()
        precondition(update["update_channel"] == "dev")
        precondition(update["experimental_channels"] == "enabled")
        precondition(experimentalUpdates.channelSettings()["channel"] == update["update_channel"])
        precondition(experimentalUpdates.channelSettings()["experimental_channels"]
            == update["experimental_channels"])
        precondition(update["source_revision"] == manifest["source_revision"] as? String)
        precondition(update["build"] == "100")
        let afterUpdateEvidence = try Data(contentsOf: application.configURL)
        precondition(afterUpdateEvidence == initialConfig)
        func rejected() {
            do {
                _ = try PackagedApplication.verify(resources: resources, bundle: bundle)
                fatalError("A mixed package was accepted")
            } catch {}
        }
        try Data("changed".utf8).write(to: helper)
        rejected()
        try data.write(to: helper)
        let extra = resources.appendingPathComponent("unexpected.py")
        try Data("foreign".utf8).write(to: extra)
        rejected()
        try FileManager.default.removeItem(at: extra)
        try FileManager.default.removeItem(at: helper)
        rejected()
        try FileManager.default.createSymbolicLink(at: helper, withDestinationURL: URL(fileURLWithPath: "/etc/passwd"))
        rejected()
        let outcomes: [(Bool, Bool, Int?, String, String)] = [
            (true, false, 1001, "ready", "no_update"),
            (true, false, 4007, "ready", "user_cancelled"),
            (false, false, nil, "ready", "check_finished"),
            (false, true, 1, "waiting", "backup_busy"),
            (false, false, 1001, "failed", "sparkle_aborted"),
            (true, false, 3001, "failed", "sparkle_aborted")]
        for (sparkle, busy, code, phase, reason) in outcomes {
            let result = UpdateCycleOutcome.result(isSparkle: sparkle, isBackupBusy: busy, code: code)
            precondition(result.0 == phase && result.1 == reason)
        }
        let conflictURL = application.stateDirectory.appendingPathComponent("helper-conflict.json")
        precondition(application.helperConflict() == nil)
        try JSONSerialization.data(withJSONObject: ["reason": "another_copy_running", "own_build": "100",
                                                    "other_build": "99"]).write(to: conflictURL)
        precondition(application.helperConflict()?["other_build"] as? String == "99")
        try JSONSerialization.data(withJSONObject: ["reason": "another_copy_running", "own_build": "99"]).write(to: conflictURL)
        precondition(application.helperConflict() == nil)
        try JSONSerialization.data(withJSONObject: ["reason": "port_in_use", "own_build": "100"]).write(to: conflictURL)
        precondition(application.helperConflict() == nil)
        try FileManager.default.removeItem(at: conflictURL)
        let elsewhere = application.stateDirectory.appendingPathComponent("elsewhere.json")
        try JSONSerialization.data(withJSONObject: ["reason": "another_copy_running", "own_build": "100"]).write(to: elsewhere)
        try FileManager.default.createSymbolicLink(at: conflictURL, withDestinationURL: elsewhere)
        precondition(application.helperConflict() == nil)
        print("Native package identity and altered/missing/foreign/escaping-resource checks passed")
    }
}
