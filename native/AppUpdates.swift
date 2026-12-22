import AppKit
#if canImport(Sparkle)
import Sparkle
#endif

enum UpdateChannel: String, CaseIterable {
    case stable, dev

    var feedURL: String {
        let base = "https://github.com/yogoldy/RepoHub/releases/"
        return self == .stable ? base + "latest/download/appcast.xml"
            : base + "download/repohub-channel-" + rawValue + "/appcast.xml"
    }

    func accepts(_ itemChannel: String?) -> Bool {
        self == .stable ? itemChannel == nil || itemChannel == "" : itemChannel == rawValue
    }
}

enum UpdateChannelSettings {
    static let key = "updateChannelSelection"
    static let experimentalKey = "experimentalUpdateChannelsEnabled"

    static func experimentalEnabled(in defaults: UserDefaults = .standard) -> Bool {
        // Only an explicit Boolean opt-in enables experimental offers.
        guard let value = defaults.object(forKey: experimentalKey) as? NSNumber,
              CFGetTypeID(value) == CFBooleanGetTypeID() else { return false }
        return value.boolValue
    }

    static func settings(in defaults: UserDefaults = .standard,
                         experimentalEnabled: Bool? = nil) -> [String: String] {
        let enabled = experimentalEnabled ?? self.experimentalEnabled(in: defaults)
        let fallback = ["channel": "stable", "revision": "initial",
                        "experimental_channels": enabled ? "enabled" : "disabled"]
        guard let saved = defaults.dictionary(forKey: key) as? [String: String],
              let channel = saved["channel"], UpdateChannel(rawValue: channel) != nil,
              let revision = saved["revision"], UUID(uuidString: revision) != nil else {
            return fallback
        }
        return ["channel": enabled ? channel : "stable", "revision": revision,
                "experimental_channels": enabled ? "enabled" : "disabled"]
    }

    static func selected(in defaults: UserDefaults = .standard,
                         experimentalEnabled: Bool? = nil) -> UpdateChannel {
        UpdateChannel(rawValue: settings(in: defaults,
            experimentalEnabled: experimentalEnabled)["channel"]!)!
    }

    static func save(channel: String, revision: String,
                     in defaults: UserDefaults = .standard,
                     experimentalEnabled: Bool? = nil) -> String {
        guard UpdateChannel(rawValue: channel) != nil else { return "invalid" }
        let enabled = experimentalEnabled ?? self.experimentalEnabled(in: defaults)
        guard enabled || channel == "stable" else { return "experimental_disabled" }
        guard settings(in: defaults, experimentalEnabled: enabled)["revision"] == revision else {
            return "conflict"
        }
        defaults.set(["channel": channel, "revision": UUID().uuidString], forKey: key)
        return "saved"
    }
}

enum UpdateCycleOutcome {
    static func result(isSparkle: Bool, isBackupBusy: Bool, code: Int?,
                       isChannelMismatch: Bool = false) -> (String, String) {
        if isBackupBusy { return ("waiting", "backup_busy") }
        if isChannelMismatch { return ("failed", "channel_mismatch") }
        // Values from the pinned Sparkle SUErrors.h. These are normal outcomes,
        // despite Sparkle reporting them through its error callback.
        if code == nil { return ("ready", "check_finished") }
        if isSparkle && code == 1001 { return ("ready", "no_update") }
        if isSparkle && code == 4007 { return ("ready", "user_cancelled") }
        return ("failed", "sparkle_aborted")
    }
}

enum HelperActivity {
    case idle, busy, unavailable

    static let longestAge: TimeInterval = 60

    /// A backup, or a restore that a person is waiting for, comes before an update.
    /// `restoringCopy`: the app itself is restoring from Google Drive, which the helper knows nothing about.
    static func from(status: [String: Any]?, age: TimeInterval, restoringCopy: Bool) -> HelperActivity {
        if restoringCopy { return .busy }
        guard let status = status, age <= longestAge else { return .unavailable }
        guard let backup = status["backup"] as? [String: Any],
              backup["running"] as? Bool == false else { return .busy }
        let restore = (status["restore"] as? [String: Any])?["current"] as? [String: Any]
        return restore?["state"] as? String == "running" ? .busy : .idle
    }
}

// Sparkle handles archive authentication and replacement. This adapter owns the
// helper shutdown boundary; a successful download alone is not an installed app.
final class AppUpdates: NSObject {
    let application: PackagedApplication
    // Read once per launch: changing developer preferences cannot switch policy
    // halfway through an update session. Quit/reopen after changing the opt-in.
    private let experimentalChannelsEnabled: Bool
    private let preferences: UserDefaults
    /// What the app's regular status check last heard. Sparkle asks on the main thread and needs an
    /// answer at once, so asking the helper here would freeze the panel.
    var helperActivity: () -> HelperActivity = { .unavailable }
    #if canImport(Sparkle)
    private var controller: SPUStandardUpdaterController!
    #endif

    init(application: PackagedApplication, preferences: UserDefaults = .standard) {
        self.application = application
        self.preferences = preferences
        self.experimentalChannelsEnabled = UpdateChannelSettings.experimentalEnabled(in: preferences)
        super.init()
        #if canImport(Sparkle)
        controller = SPUStandardUpdaterController(startingUpdater: true, updaterDelegate: self, userDriverDelegate: nil)
        #endif
    }

    @objc func checkForUpdates() {
        #if canImport(Sparkle)
        record("checking", reason: "user_requested")
        controller.checkForUpdates(nil)
        #else
        let alert = NSAlert()
        alert.messageText = "Updates are unavailable in this development build."
        alert.runModal()
        #endif
    }

    func channelSettings() -> [String: String] {
        UpdateChannelSettings.settings(in: preferences, experimentalEnabled: experimentalChannelsEnabled)
    }

    private var selectedChannel: UpdateChannel {
        UpdateChannelSettings.selected(in: preferences, experimentalEnabled: experimentalChannelsEnabled)
    }

    func saveChannel(_ channel: String, revision: String) -> String {
        #if canImport(Sparkle)
        guard !controller.updater.sessionInProgress else { return "busy" }
        do { try requireIdle() } catch { return "busy" }
        let result = UpdateChannelSettings.save(channel: channel, revision: revision,
            in: preferences, experimentalEnabled: experimentalChannelsEnabled)
        if result == "saved" {
            record("ready", reason: "channel_changed")
            controller.updater.resetUpdateCycleAfterShortDelay()
        }
        return result
        #else
        return "unavailable"
        #endif
    }

    func record(_ phase: String, reason: String) {
        let evidence: [String: String] = ["update_phase": phase, "update_reason": reason,
            "update_channel": selectedChannel.rawValue,
            "experimental_channels": experimentalChannelsEnabled ? "enabled" : "disabled",
            "source_revision": application.release.source_revision,
            "build": application.release.build]
        if let data = try? JSONSerialization.data(withJSONObject: evidence, options: [.sortedKeys]) {
            try? data.write(to: application.stateDirectory.appendingPathComponent("update-status.json"), options: .atomic)
        }
    }

    /// Block an update only while an answering helper reports work in progress.
    /// A crashed, broken or mismatched helper must not block the update that may fix it:
    /// with no helper answering, nothing can be writing a backup. A backup that started since
    /// the last status check is safe too: stopping the helper waits for it to finish.
    private func requireIdle() throws {
        switch helperActivity() {
        case .idle: return
        case .unavailable: record("checking", reason: "helper_unavailable")
        case .busy:
            record("waiting", reason: "backup_busy")
            throw NSError(domain: "RepoHubUpdate", code: 1,
                userInfo: [NSLocalizedDescriptionKey: "A backup or restore is running. Check for updates after it finishes."])
        }
    }
}

#if canImport(Sparkle)
extension AppUpdates: SPUUpdaterDelegate {
    func feedURLString(for updater: SPUUpdater) -> String? {
        // Disposable test bundles must keep their explicitly configured fixture feed.
        application.testMode ? nil : selectedChannel.feedURL
    }

    func allowedChannels(for updater: SPUUpdater) -> Set<String> {
        let selected = selectedChannel
        return selected == .stable ? [] : [selected.rawValue]
    }

    func updater(_ updater: SPUUpdater, mayPerform updateCheck: SPUUpdateCheck) throws {
        try requireIdle()
        record("checking", reason: updateCheck == .updatesInBackground ? "scheduled_check" : "user_requested")
    }

    func updater(_ updater: SPUUpdater, shouldProceedWithUpdate item: SUAppcastItem,
                 updateCheck: SPUUpdateCheck) throws {
        try requireIdle()
        guard application.testMode || selectedChannel.accepts(item.channel) else {
            record("failed", reason: "channel_mismatch")
            throw NSError(domain: "RepoHubUpdateChannel", code: 1,
                userInfo: [NSLocalizedDescriptionKey: "This update does not match this Mac's selected channel."])
        }
        record("downloading", reason: "update_available")
    }

    func updater(_ updater: SPUUpdater, shouldPostponeRelaunchForUpdate item: SUAppcastItem,
                 untilInvokingBlock installHandler: @escaping () -> Void) -> Bool {
        record("waiting", reason: "helper_shutdown")
        // SIGTERM in bundled mode waits for the backup lock. It never kills a
        // backup that started after the last status request.
        DispatchQueue.global().async {
            do {
                let recovery = try self.application.prepareRecovery(targetBuild: item.versionString)
                self.application.stopHelper()
                try recovery.run()
                DispatchQueue.main.async {
                    self.record("installing", reason: "helper_stopped")
                    installHandler()
                }
            } catch {
                DispatchQueue.main.async {
                    self.record("failed", reason: "recovery_unavailable")
                    let alert = NSAlert()
                    alert.messageText = "The update is paused because a rollback copy could not be prepared."
                    alert.informativeText = "Your installed app and backups have not been replaced. Quit and reopen RepoHub before retrying."
                    alert.runModal()
                }
            }
        }
        return true
    }

    func updater(_ updater: SPUUpdater, willInstallUpdate item: SUAppcastItem) {
        record("installing", reason: "verified_update")
    }

    func updaterWillRelaunchApplication(_ updater: SPUUpdater) {
        record("relaunching", reason: "verified_update")
    }

    func updater(_ updater: SPUUpdater, didAbortWithError error: Error) {
        // Sparkle owns the detailed native error dialog. Shareable evidence is bounded.
        recordOutcome(error)
    }

    func updater(_ updater: SPUUpdater, didFinishUpdateCycleFor updateCheck: SPUUpdateCheck, error: Error?) {
        recordOutcome(error)
    }

    func userDidCancelDownload(_ updater: SPUUpdater) {
        record("ready", reason: "user_cancelled")
    }

    private func recordOutcome(_ error: Error?) {
        let value = error as NSError?
        let outcome = UpdateCycleOutcome.result(
            isSparkle: value?.domain == SUSparkleErrorDomain,
            isBackupBusy: value?.domain == "RepoHubUpdate" && value?.code == 1,
            code: value?.code,
            isChannelMismatch: value?.domain == "RepoHubUpdateChannel")
        record(outcome.0, reason: outcome.1)
    }
}
#endif
