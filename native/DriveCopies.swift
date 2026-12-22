import Foundation
import Network

/// What the app asks a person. The app shows dialogs; checks answer for the person.
@MainActor protocol DriveQuestions: AnyObject {
    func explainFirstUse() -> Bool
    func confirmAccount(_ email: String) -> Bool
    func confirmFolder(_ name: String, email: String, leaving earlier: String?) -> Bool
    func unlinkKeepingCopies(_ email: String) -> DriveKeepChoice
    func confirmDeletion(of name: String, email: String) -> Bool
    func confirmNewCode(replacing: Bool) -> Bool
    func showCode(_ code: String) -> Bool
    func askForCode(problem: String?) -> String?
    func confirmStartOver() -> Bool
    func notice(_ title: String, _ detail: String)
}

enum DriveKeepChoice { case keep, delete, cancel }

/// drive/settings.json. The app writes it, the worker reads it. It holds no secret.
struct DriveSettings: Codable, Equatable {
    struct Account: Codable, Equatable {
        var email: String
        var linked_at: String
    }
    var schema = 1
    var recipient: String?
    var key_id: String?
    var accounts: [String: Account] = [:]
    var folders: [String: String] = [:]
}

/// Linking accounts, the recovery code, each folder's choice, and when the worker runs.
/// The helper and its web server know nothing about any of this.
@MainActor final class DriveCopies {
    struct Setup {
        let google: GoogleAccounts
        let vault: DriveVault
        let code: RecoveryCode
        let worker: DriveWorker.Command
        let stateDirectory: URL
        let restoreDirectory: URL
        let openBrowser: (URL) -> Void
    }

    static let runEvery: TimeInterval = 30 * 60

    private let setup: Setup
    private weak var person: DriveQuestions?
    /// Called when there is something new to show.
    var changed: () -> Void = {}

    private(set) var settings = DriveSettings()
    private(set) var recordsUnreadable = false
    private var status: [String: Any] = [:]
    private var worker: DriveWorker?
    private var workerIsRoutine = false
    private var signIn: GoogleSignIn?
    private var access: [String: GoogleAccess] = [:]
    private var signedOut: Set<String> = []
    private var others: [String: [[String: Any]]] = [:]
    private var activity: [String: Any]?
    private(set) var restored: [String: Any]?
    private(set) var results: [String: [String: Any]] = [:]  // By file, how each restore ended since the app opened.
    private(set) var restoring = false  // Also between two folders. An app update waits for it.
    private var stopped = false  // Cancel also ends what would come after the current folder.
    private var lastRun = Date.distantPast
    private var network: NWPathMonitor?
    private(set) var networkAllows = false
    private var leftoversChecked = false
    private var busy = false  // One thing a person started at a time.

    private var folder: URL { setup.stateDirectory.appendingPathComponent("drive") }
    private var settingsFile: URL { folder.appendingPathComponent("settings.json") }

    init(setup: Setup, person: DriveQuestions) {
        self.setup = setup
        self.person = person
        if FileManager.default.fileExists(atPath: settingsFile.path) {
            if let data = try? Data(contentsOf: settingsFile), let saved = try? JSONDecoder().decode(DriveSettings.self, from: data),
               saved.schema == 1 {
                settings = saved
            } else {
                recordsUnreadable = true
            }
        }
        readStatus()
    }

    // MARK: - Saved state

    private func save(_ new: DriveSettings) throws {
        guard !recordsUnreadable else { throw GoogleFailure.unexpected }
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        try encoder.encode(new).write(to: settingsFile, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: settingsFile.path)
        settings = new
    }

    private func readStatus() {
        guard let data = try? Data(contentsOf: folder.appendingPathComponent("status.json")),
              let value = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], value["schema"] as? Int == 1 else { return }
        status = value
    }

    private var savedCopies: [[String: Any]] { status["copies"] as? [[String: Any]] ?? [] }

    /// Everything the panel shows. It contains no token, code or file address.
    func shown() -> [String: Any] {
        var value: [String: Any] = [
            "code": settings.recipient != nil, "records_unreadable": recordsUnreadable,
            "accounts": settings.accounts.sorted { $0.value.email < $1.value.email }.map {
                ["id": $0.key, "email": $0.value.email, "connected": !signedOut.contains($0.key)] as [String: Any]
            },
            "choices": settings.folders, "folders": status["folders"] ?? [String: Any](),
            "copies": savedCopies, "key_id": settings.key_id ?? "", "others": others,
            "busy": busy, "waiting_for_network": network != nil && !networkAllows]
        if let activity = activity { value["activity"] = activity }
        if let restored = restored { value["restored"] = restored.filter { $0.key != "path" } }
        value["results"] = results.mapValues { $0.filter { $0.key != "path" } }
        return value
    }

    // MARK: - Running the worker

    /// Called with every status check. With nothing chosen and nothing unfinished it returns at once.
    func tick(backupRunning: Bool) {
        guard !cleanUp() else { return }
        guard settings.recipient != nil, !settings.accounts.isEmpty, !recordsUnreadable,
              !settings.folders.isEmpty || status["unfinished"] as? Bool == true else { return }
        watchNetwork()
        guard networkAllows, !backupRunning, !busy, worker == nil,
              Date().timeIntervalSince(lastRun) >= Self.runEvery else { return }
        Task { await routineRun() }
    }

    /// A restore that was cut off can leave an unencrypted folder, so this doesn't depend on any setting.
    private func cleanUp() -> Bool {
        guard !leftoversChecked, !busy, worker == nil else { return false }
        leftoversChecked = true
        let note = folder.appendingPathComponent("restore-work.json")
        guard let data = try? Data(contentsOf: note), (try? JSONSerialization.jsonObject(with: data) as? [Any])?.isEmpty != true else { return false }
        Task { leftoversChecked = await perform(["job": "clean"], routine: true)["result"] as? String == "finished" }
        return true
    }

    private func watchNetwork() {
        guard network == nil else { return }
        let monitor = NWPathMonitor()
        monitor.pathUpdateHandler = { [weak self] path in
            let allowed = path.status == .satisfied && !path.isExpensive && !path.isConstrained
            DispatchQueue.main.async { MainActor.assumeIsolated { self?.networkChanged(allowed) } }
        }
        monitor.start(queue: DispatchQueue(label: "repohub.drive.network"))
        network = monitor
    }

    /// A metered or Low Data Mode connection also stops an upload that is under way. It continues later.
    func networkChanged(_ allowed: Bool) {
        networkAllows = allowed
        if !allowed, workerIsRoutine { worker?.stop() }
        changed()
    }

    @discardableResult
    func routineRun(again: Bool = false) async -> [String: Any] {
        lastRun = Date()
        let outcome = await perform(["job": "run", "again": again], routine: true)
        if outcome["result"] as? String == "interrupted" || outcome["result"] as? String == "cancelled" {
            lastRun = Date().addingTimeInterval(60 - Self.runEvery)  // Look again in a minute.
        }
        return outcome
    }

    private func perform(_ job: [String: Any], routine: Bool = false, code: String? = nil) async -> [String: Any] {
        guard worker == nil else { return ["result": "busy"] }
        let worker = DriveWorker(command: setup.worker)
        self.worker = worker
        workerIsRoutine = routine
        worker.progress = { [weak self] in
            self?.activity = $0.merging(job.filter { ["job", "file_id"].contains($0.key) }) { old, _ in old }
            self?.changed()
        }
        worker.answer = { [weak self] question in
            guard let self = self else { return [:] }
            if question["need"] as? String == "token" { return await self.token(for: question) }
            guard question["need"] as? String == "open", let code = code,
                  let encrypted = question["encrypted"] as? String, let plain = question["plain"] as? String else { return [:] }
            let tool = self.setup.code
            let opened = await Task.detached {
                tool.open(URL(fileURLWithPath: encrypted), into: URL(fileURLWithPath: plain), code: code)
            }.value
            return ["opened": opened]
        }
        let fixed: [String: Any] = ["state_dir": setup.stateDirectory.path, "age": setup.code.tools.appendingPathComponent("age").path,
                                    "destination": setup.restoreDirectory.path]
        let outcome = await worker.run(job.merging(fixed) { $1 })
        self.worker = nil
        activity = nil
        if outcome["result"] as? String == "records_unreadable" { recordsUnreadable = true }
        readStatus()
        changed()
        return outcome
    }

    /// Stop an upload before something a person asked for. What was sent so far is kept.
    private func stopRoutine() async {
        guard workerIsRoutine else { return }
        worker?.stop()
        while worker != nil { try? await Task.sleep(nanoseconds: 20_000_000) }
    }

    private func token(for question: [String: Any]) async -> [String: Any] {
        guard let account = question["account"] as? String, settings.accounts[account] != nil else { return ["failure": "signed_out"] }
        if question["refused"] as? Bool != true, let known = access[account], known.expires > Date() { return ["token": known.token] }
        access[account] = nil
        do {
            guard let saved = try setup.vault.token(account: account) else { throw GoogleFailure.signedOut }
            let new = try await setup.google.refresh(saved)
            access[account] = new
            signedOut.remove(account)
            return ["token": new.token]
        } catch GoogleFailure.signedOut {
            signedOut.insert(account)
            return ["failure": "signed_out"]
        } catch {
            return ["failure": "offline"]  // Also a locked Keychain: try again later.
        }
    }

    // MARK: - What a person can do

    /// Run one action at a time, after any routine upload has stopped.
    private func act(_ action: () async -> Void) async {
        guard !busy else { return }
        busy = true
        await stopRoutine()
        await action()
        busy = false
        lastRun = .distantPast  // Continue, or begin with the new choice, at the next status check.
        changed()
    }

    /// Link an account, or sign in again to `expected`. Another account than the expected one is never saved.
    /// `toRestore`: the person wants folders back, so there is no extra copy to explain.
    func link(expected: String? = nil, toRestore: Bool = false) async {
        await act {
            if let expected = expected, settings.accounts[expected] == nil { return }
            guard !recordsUnreadable, toRestore || !settings.accounts.isEmpty || person?.explainFirstUse() == true else { return }
            activity = ["job": "link"]
            changed()
            let session = GoogleSignIn(accounts: setup.google, openBrowser: setup.openBrowser)
            signIn = session
            defer {
                signIn = nil
                activity = nil
            }
            let grant: GoogleGrant
            do { grant = try await session.run() } catch {
                switch error as? GoogleFailure {
                case .cancelled: break
                case .notAllowed: person?.notice("Google Drive was not linked.", "Google didn\u{2019}t give Repo Hub permission to save files.")
                case .offline: person?.notice("Google could not be reached.", "Check your connection and try again.")
                default: person?.notice("Google Drive was not linked.", "Google gave an unexpected answer. Try again.")
                }
                return
            }
            let known = settings.accounts[grant.account] != nil
            if let expected = expected, grant.account != expected {
                await discard(grant, known: known)
                person?.notice("That is another account.", "You signed in as \(grant.email). Nothing was changed. "
                    + "Sign in as \(settings.accounts[expected]?.email ?? "the linked account").")
                return
            }
            guard known || person?.confirmAccount(grant.email) == true else { return await discard(grant, known: known) }
            do {
                var new = settings
                new.accounts[grant.account] = .init(email: grant.email, linked_at: ISO8601DateFormatter().string(from: Date()))
                try setup.vault.save(grant.refreshToken, account: grant.account)
                try save(new)
                access[grant.account] = grant.access
                signedOut.remove(grant.account)
            } catch {
                await discard(grant, known: known)
                if !known { try? setup.vault.remove(account: grant.account) }
                person?.notice("The sign-in could not be saved.", "The Keychain or RepoHub\u{2019}s own folder can\u{2019}t be written.")
            }
        }
    }

    /// Google withdraws access for the whole account, so an account that is already linked is left alone.
    private func discard(_ grant: GoogleGrant, known: Bool) async {
        if !known { _ = await setup.google.revoke(grant.refreshToken) }
    }

    func unlink(_ account: String) async {
        await act {
            guard let email = settings.accounts[account]?.email, let person = person else { return }
            let choice = person.unlinkKeepingCopies(email)
            guard choice != .cancel else { return }
            var new = settings
            new.folders = new.folders.filter { $0.value != account }
            guard (try? save(new)) != nil else { return }
            if choice == .keep {
                // Also withdraws an earlier deletion that didn't finish; it must not continue after linking again.
                guard await perform(["job": "keep", "account": account])["result"] as? String == "finished" else {
                    person.notice("The account could not be unlinked now.", "\(email) stays linked. Try again.")
                    return
                }
            } else {
                let outcome = await perform(["job": "remove", "account": account])
                guard outcome["result"] as? String == "finished" else {
                    person.notice("Not every copy could be deleted.", "\(email) stays linked, so that you can try again.")
                    return
                }
            }
            let token: String?
            do { token = try setup.vault.token(account: account) } catch {
                person.notice("The Keychain can\u{2019}t be read now.", "\(email) stays linked. Try again.")
                return
            }
            let withdrawn = token == nil ? false : await setup.google.withdraw(token!, account: account)
            new.accounts[account] = nil
            do {
                try setup.vault.remove(account: account)
                try save(new)
            } catch {
                person.notice("The sign-in could not be removed.", "Try again.")
                return
            }
            access[account] = nil
            others[account] = nil
            signedOut.remove(account)
            if !withdrawn {
                person.notice("\(email) is unlinked on this Mac.", "Google didn\u{2019}t confirm that access was withdrawn. "
                    + "You can check it at myaccount.google.com/connections.")
            }
        }
    }

    /// Turn a folder on for one account, or off with nil. `name` comes from the helper, never from the page.
    /// Off deletes its copy at once. After a change of account the earlier copy goes once the new one is confirmed.
    func choose(repo: String, name: String, account: String?) async {
        await act {
            guard let person = person, !recordsUnreadable, settings.folders[repo] != account else { return }
            let earlier = settings.folders[repo]
            let hadCopy = savedCopies.contains { $0["repo_id"] as? String == repo && $0["account"] as? String == earlier }
            if let account = account {
                guard settings.recipient != nil, let email = settings.accounts[account]?.email,
                      person.confirmFolder(name, email: email, leaving: hadCopy ? settings.accounts[earlier!]?.email : nil) else { return }
            }
            var new = settings
            new.folders[repo] = account
            guard (try? save(new)) != nil else {
                person.notice("The choice could not be saved.", "Nothing was changed.")
                return
            }
            if let earlier = earlier {
                let outcome = await perform(["job": "choice_changed", "account": earlier, "repo_id": repo])
                guard hadCopy else { return }
                let finished = outcome["result"] as? String == "finished"
                if account == nil, !finished {
                    noticeAboutDeletion(outcome)
                } else if account == nil, savedCopies.contains(where: { $0["repo_id"] as? String == repo }) {
                    // One kept on purpose earlier, or of an included folder that is gone from this Mac.
                    person.notice("An earlier copy stays in Google Drive.", "You can restore or delete it in the list of copies.")
                } else if !finished {
                    person.notice("The earlier copy stays for now.", "You can delete it in the list of copies.")
                }
            }
        }
    }

    func deleteCopy(_ copyID: String) async {
        await act {
            guard let copy = savedCopies.first(where: { $0["copy_id"] as? String == copyID }), copy["in_use"] as? Bool != true,
                  let account = copy["account"] as? String, let email = settings.accounts[account]?.email,
                  let name = copy["name"] as? String, person?.confirmDeletion(of: name, email: email) == true else { return }
            let outcome = await perform(["job": "remove", "account": account, "copy_id": copyID])
            noticeAboutDeletion(outcome)
        }
    }

    /// Promise another try only when the worker has recorded what to delete.
    private func noticeAboutDeletion(_ outcome: [String: Any]) {
        switch outcome["result"] as? String {
        case "finished": break
        case "not_all_removed":
            person?.notice("The copy could not be deleted yet.", "Repo Hub will try again while the account is linked.")
        case "in_use": person?.notice("This copy is in use.", "Turn its folder off first.")
        default: person?.notice("The copy was not deleted.", "It is still in the list of copies, where you can delete it.")
        }
    }

    /// Create or replace the recovery code. Nothing is saved until the pasted code has opened a test file.
    func makeCode() async {
        await act {
            guard let person = person, !recordsUnreadable, person.confirmNewCode(replacing: settings.recipient != nil) else { return }
            guard let made = try? setup.code.create() else {
                person.notice("A recovery code could not be made.", "Nothing was changed.")
                return
            }
            guard person.showCode(made.code) else { return }
            var problem: String?
            while let typed = person.askForCode(problem: problem) {
                guard let code = RecoveryCode.cleaned(typed), setup.code.opens(code, recipient: made.recipient) else {
                    problem = "This is not the code that was just shown."
                    continue
                }
                var new = settings
                new.recipient = made.recipient
                new.key_id = RecoveryCode.fingerprint(of: made.recipient)
                if (try? save(new)) == nil { person.notice("The recovery code could not be saved.", "Nothing was changed.") }
                return
            }
        }
    }

    /// Look in Drive for copies that this Mac has no record of.
    func find(in account: String) async {
        await act {
            guard settings.accounts[account] != nil else { return }
            activity = ["job": "list"]
            changed()
            let outcome = await perform(["job": "list", "account": account])
            if let found = outcome["others"] as? [[String: Any]] {
                others[account] = found
            } else {
                person?.notice("Google Drive could not be searched.", Self.words(for: outcome))
            }
        }
    }

    /// Restore these copies one after another, or with nil every copy that isn't back yet. The code is asked for once.
    /// On a new Mac each folder gets its own name back and the page shows how each one ended.
    func restore(account: String, files: [String]?, newMac: Bool = false) async {
        await act {
            guard let person = person, settings.accounts[account] != nil else { return }
            let all = savedCopies.filter { $0["account"] as? String == account } + (others[account] ?? [])
            let copies = all.filter {
                guard let file = $0["file_id"] as? String else { return false }
                return files?.contains(file) ?? (results[file]?["result"] as? String != "restored")
            }
            guard !copies.isEmpty else { return }
            var problem: String?
            var opening: (code: String, key: String)?
            func opens(_ copy: [String: Any], _ key: String) -> Bool { copy["key_id"] as? String == nil || copy["key_id"] as? String == key }
            while opening == nil {
                guard let typed = person.askForCode(problem: problem) else { return }
                if let code = RecoveryCode.cleaned(typed), let recipient = setup.code.recipient(of: code) {
                    let key = RecoveryCode.fingerprint(of: recipient)
                    if copies.contains(where: { opens($0, key) }) { opening = (code, key) }
                    problem = copies.count == 1 ? "This code belongs to other copies. This copy needs the code from when it was made."
                        : "This code opens none of these copies."
                } else {
                    problem = "This is not a recovery code."
                }
            }
            stopped = false
            restoring = true
            defer { restoring = false }
            leftoversChecked = false
            for copy in copies {
                let file = copy["file_id"] as! String
                guard opens(copy, opening!.key) else {
                    results[file] = ["result": "failed", "message": "Needs an earlier recovery code"]
                    continue
                }
                restored = nil
                results[file] = nil
                activity = ["job": "restore", "file_id": file, "stage": "downloading_copy", "percent": 0]
                changed()
                let outcome = await perform(["job": "restore", "account": account, "file_id": file, "own_name": newMac], code: opening!.code)
                if outcome["result"] as? String == "restored" {
                    restored = outcome
                    results[file] = outcome
                } else if outcome["result"] as? String != "cancelled" {
                    if newMac { results[file] = ["result": "failed", "message": Self.words(for: outcome)] } else {
                        person.notice("The folder was not restored.", Self.words(for: outcome))
                    }
                }
                if stopped { return }
            }
        }
    }

    func tryAgain() async {
        guard !busy, worker == nil else { return }
        await routineRun(again: true)
    }

    func cancel() {
        signIn?.cancel()
        stopped = true
        if !workerIsRoutine { worker?.stop() }
    }

    /// Records that can't be read are set aside, never deleted. Copies in Drive stay and can be found again.
    func startOver() async {
        await act {
            guard recordsUnreadable, person?.confirmStartOver() == true else { return }
            if FileManager.default.fileExists(atPath: settingsFile.path),
               (try? JSONDecoder().decode(DriveSettings.self, from: Data(contentsOf: settingsFile))) == nil {
                // Without records nobody could unlink these accounts, so their sign-ins must not stay behind.
                do { for account in try setup.vault.accounts() { try setup.vault.remove(account: account) } } catch {
                    person?.notice("The Keychain can\u{2019}t be read now.", "Nothing was changed. Try again.")
                    return
                }
                access = [:]
                let aside = folder.appendingPathComponent("settings-set-aside-\(Int(Date().timeIntervalSince1970)).json")
                guard (try? FileManager.default.moveItem(at: settingsFile, to: aside)) != nil else { return }
                settings = DriveSettings()
            }
            recordsUnreadable = false
            let outcome = await perform(["job": "start_over"])
            if outcome["result"] as? String != "finished" { recordsUnreadable = true }
        }
    }

    /// The app is quitting. The worker also stops by itself when its pipe closes.
    func stop() {
        signIn?.cancel()
        worker?.stop()
        network?.cancel()
    }

    static func words(for outcome: [String: Any]) -> String {
        if let message = outcome["message"] as? String, outcome["reason"] as? String != "wrong_account",
           outcome["reason"] as? String != "signed_out" { return message }
        switch outcome["reason"] as? String {
        case "signed_out": return "Sign in to this account again."
        case "wrong_account": return "Google answered for another account. Nothing was changed."
        case "offline", "busy": return "Google could not be reached. Try again."
        default: return "Something unexpected happened. Nothing was changed."
        }
    }
}
