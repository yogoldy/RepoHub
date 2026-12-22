import Foundation
import Security

/// Plays the person: gives the prepared answers and remembers what was asked.
@MainActor final class Person: DriveQuestions {
    var agrees = true
    var keep = DriveKeepChoice.keep
    var codes: [String] = []
    var shownCode = ""
    var notices: [String] = []
    var asked: [String] = []
    var whenAskedForCode: () -> Void = {}

    func explainFirstUse() -> Bool { asked.append("first use"); return agrees }
    func confirmAccount(_ email: String) -> Bool { asked.append("account " + email); return agrees }
    func confirmFolder(_ name: String, email: String, leaving earlier: String?) -> Bool {
        asked.append("folder \(name) \(email)" + (earlier.map { " leaving " + $0 } ?? "")); return agrees
    }
    func unlinkKeepingCopies(_ email: String) -> DriveKeepChoice { asked.append("unlink " + email); return keep }
    func confirmDeletion(of name: String, email: String) -> Bool { asked.append("delete " + name); return agrees }
    func confirmNewCode(replacing: Bool) -> Bool { asked.append(replacing ? "replace code" : "new code"); return agrees }
    func showCode(_ code: String) -> Bool { shownCode = code; return agrees }
    func askForCode(problem: String?) -> String? {
        if let problem = problem { notices.append(problem) }
        whenAskedForCode()
        return codes.isEmpty ? nil : codes.removeFirst()
    }
    func confirmStartOver() -> Bool { agrees }
    func notice(_ title: String, _ detail: String) { notices.append(title) }
}

@main struct DriveChecks {
    static let google = CommandLine.arguments[1]
    static let age = URL(fileURLWithPath: CommandLine.arguments[2])
    static let base = URL(fileURLWithPath: CommandLine.arguments[3])
    static let python = CommandLine.arguments[4]
    static let root = CommandLine.arguments[5]

    static func control(_ message: [String: Any] = [:]) async -> [String: Any] {
        var request = URLRequest(url: URL(string: google + "/control")!)
        request.httpMethod = "POST"
        request.httpBody = try! JSONSerialization.data(withJSONObject: message)
        let (data, _) = try! await URLSession.shared.data(for: request)
        return try! JSONSerialization.jsonObject(with: data) as! [String: Any]
    }

    static func copies(_ account: String) async -> Int { (await control()["copies"] as! [String: Int])[account]! }
    static func signIns(_ account: String) async -> Int { (await control()["refresh"] as! [String: String]).values.filter { $0 == account }.count }

    /// Every file under the app's folder, to prove that a secret isn't in any of them.
    static func filesContain(_ secret: String) -> Bool {
        let files = FileManager.default.enumerator(at: base, includingPropertiesForKeys: nil)!.compactMap { $0 as? URL }
        return files.contains { $0.pathExtension != "keychain" && (try? Data(contentsOf: $0))?.range(of: Data(secret.utf8)) != nil }
    }

    @MainActor static func main() async throws {
        checkAnswers()
        checkCodes()
        precondition(SecKeychainSetUserInteractionAllowed(false) == errSecSuccess)
        var keychain: SecKeychain?
        let password = "synthetic-password"
        precondition(SecKeychainCreate(base.appendingPathComponent("test.keychain").path, UInt32(password.utf8.count), password,
                                       false, nil, &keychain) == errSecSuccess)
        defer { SecKeychainDelete(keychain) }
        let vault = DriveVault(service: "com.leogoldberg.repohub.test.drive", isolatedKeychain: keychain)
        func kept(_ account: String) -> String? { try! vault.token(account: account) }

        let endpoints = GoogleEndpoints(authorize: URL(string: google + "/o/oauth2/v2/auth")!, token: URL(string: google + "/token")!,
                                        revoke: URL(string: google + "/revoke")!, api: URL(string: google)!)
        let accounts = GoogleAccounts(client: GoogleClient(id: "synthetic", secret: "synthetic-secret"), endpoints: endpoints)
        let script = "import sys; sys.path.insert(0, sys.argv[1])\nimport drive_worker\n"
            + "drive_worker.main(api=sys.argv[2], timeout=2, sleep=lambda seconds: None)"
        var signInAddress = ""
        var strangers = true
        let setup = DriveCopies.Setup(
            google: accounts, vault: vault, code: RecoveryCode(tools: age),
            worker: .init(program: URL(fileURLWithPath: python), arguments: ["-B", "-c", script, root, google]),
            stateDirectory: base.appendingPathComponent("state"), restoreDirectory: base.appendingPathComponent("Repo Hub Restores"),
            openBrowser: { url in
                signInAddress = url.absoluteString
                Task.detached {
                    let redirect = URLComponents(url: url, resolvingAgainstBaseURL: false)!.queryItems!
                        .first { $0.name == "redirect_uri" }!.value!
                    // Other requests to the waiting address must not end or steal the sign-in.
                    if strangers {
                        for path in ["/", "/?code=stolen", "/?code=stolen&state=wrong", "/favicon.ico"] {
                            let (_, response) = try await URLSession.shared.data(from: URL(string: redirect + path)!)
                            precondition((response as! HTTPURLResponse).statusCode == 404)
                        }
                    }
                    _ = try? await URLSession.shared.data(from: url)
                }
            })
        let person = Person()
        let drive = DriveCopies(setup: setup, person: person)
        _ = await control(["accounts": [["identity": "1001", "email": "personal@example.test"], ["identity": "2002", "email": "work@example.test"]],
                           "set": ["signing_in": "1001"]])

        // Nothing happens before a person chose something.
        drive.networkChanged(true)
        drive.tick(backupRunning: false)
        var requests = await control()["requests"] as! [[String]]
        precondition(!requests.contains { $0[1] != "/control" })
        await drive.choose(repo: "Example-1", name: "Example", account: "1001")
        precondition(drive.settings == DriveSettings())

        // Declining the explanation or the account links nothing, and the sign-in is withdrawn.
        person.agrees = false
        await drive.link()
        precondition(person.asked == ["first use"] && drive.settings.accounts.isEmpty)
        person.agrees = true
        _ = await control(["set": ["granted_scope": "openid"]])
        await drive.link()
        precondition(drive.settings.accounts.isEmpty && person.notices.last == "Google Drive was not linked.")
        _ = await control(["set": ["granted_scope": GoogleAccounts.scope], "forget_tokens": true])

        // Linking: only drive.file is asked for, and the sign-in is only in the Keychain.
        person.asked = []
        await drive.link()
        precondition(drive.settings.accounts["1001"]?.email == "personal@example.test")
        precondition(person.asked == ["first use", "account personal@example.test"])
        precondition(signInAddress.contains("scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive.file&")
            && signInAddress.contains("code_challenge_method=S256") && signInAddress.contains("redirect_uri=http%3A%2F%2F127.0.0.1%3A"))
        strangers = false
        let refresh = try vault.token(account: "1001")!
        precondition(!filesContain(refresh) && !filesContain("access-"))
        precondition(!String(describing: drive.shown()).contains(refresh))

        // Before there is a recovery code, looking for earlier copies works. Its absence is no damage.
        precondition(drive.settings.recipient == nil)
        await drive.find(in: "1001")
        precondition(!drive.recordsUnreadable && (drive.shown()["others"] as! [String: [[String: Any]]])["1001"]?.isEmpty == true)

        // Another account than the expected one is refused, withdrawn and not saved.
        _ = await control(["set": ["signing_in": "2002"]])
        await drive.link(expected: "1001")
        precondition(person.notices.last == "That is another account." && drive.settings.accounts.count == 1)
        precondition(kept("2002") == nil && kept("1001") == refresh)
        var count = await signIns("2002")
        precondition(count == 0)
        await drive.link()
        precondition(drive.settings.accounts.count == 2)
        // An account that is already linked keeps its access after such a mistake.
        let work = try vault.token(account: "2002")!
        await drive.link(expected: "1001")
        count = await signIns("2002")
        precondition(count >= 1 && kept("2002") == work)

        // A folder can't be chosen without a tested recovery code.
        await drive.choose(repo: "Example-1", name: "Example", account: "1001")
        precondition(drive.settings.folders.isEmpty)
        person.codes = ["nonsense", "AGE-SECRET-KEY-PQ-1" + String(repeating: "Q", count: 58)]
        person.whenAskedForCode = { if person.codes.isEmpty, person.notices.last == "This is not the code that was just shown." { return } }
        await drive.makeCode()
        precondition(drive.settings.recipient == nil, "A code that wasn't pasted back is never used")
        person.whenAskedForCode = { if person.codes.isEmpty { person.codes = ["  " + person.shownCode + "\n"] } }
        await drive.makeCode()
        let code = person.shownCode
        precondition(drive.settings.key_id == RecoveryCode.fingerprint(of: drive.settings.recipient!))
        precondition(!filesContain(code) && !String(describing: drive.shown()).contains(code))
        person.whenAskedForCode = {}

        // The folder's own account is shown before it is turned on; declining changes nothing.
        person.agrees = false
        await drive.choose(repo: "Example-1", name: "Example", account: "1001")
        precondition(drive.settings.folders.isEmpty)
        person.agrees = true
        await drive.choose(repo: "Example-1", name: "Example", account: "1001")
        precondition(person.asked.last == "folder Example personal@example.test")

        // Not on a metered connection, not during a backup, and then by itself.
        drive.networkChanged(false)
        drive.tick(backupRunning: false)
        drive.networkChanged(true)
        drive.tick(backupRunning: true)
        try await Task.sleep(nanoseconds: 300_000_000)
        count = await copies("1001")
        precondition(count == 0)
        drive.tick(backupRunning: false)
        for _ in 0..<200 where (drive.shown()["copies"] as! [Any]).isEmpty { try await Task.sleep(nanoseconds: 50_000_000) }
        count = await copies("1001")
        precondition(count == 1)
        let saved = (drive.shown()["copies"] as! [[String: Any]])[0]
        precondition(saved["account"] as? String == "1001")

        // A metered connection stops a routine upload; it ends without a mistake.
        _ = await control(["faults": [["method": "GET", "path": "/drive/v3/about", "how": "stall"]]])
        async let interrupted = drive.routineRun(again: true)
        try await Task.sleep(nanoseconds: 200_000_000)
        drive.networkChanged(false)
        let ended = await interrupted["result"] as? String
        precondition(["cancelled", "finished"].contains(ended!), ended!)
        drive.networkChanged(true)

        // Restoring needs the right code.
        let other = try RecoveryCode(tools: age).create()
        person.codes = ["nonsense", other.code, code]
        person.notices = []
        await drive.restore(account: "1001", files: [saved["file_id"] as! String])
        precondition(person.notices.count == 2, "\(person.notices)")
        let path = drive.restored!["path"] as! String
        let notes = try String(contentsOfFile: path + "/notes.txt", encoding: .utf8)
        precondition(notes == "synthetic contents")
        precondition((drive.shown()["restored"] as! [String: Any])["path"] == nil)
        precondition(!filesContain(code))

        // A new Mac asks once for the code, brings back what isn't back yet under its own name, and shows no dialog about it.
        var timesAsked = 0
        person.whenAskedForCode = { timesAsked += 1 }
        person.codes = [code]
        let noticesBefore = person.notices.count
        await drive.restore(account: "1001", files: nil, newMac: true)
        precondition(timesAsked == 0, "Everything is back already")
        await drive.choose(repo: "Second-1", name: "Second", account: "1001")
        await drive.routineRun(again: true)
        let again2 = DriveCopies(setup: setup, person: person)
        var waitsForRestore = false
        again2.changed = { if again2.restoring { waitsForRestore = true } }
        await again2.restore(account: "1001", files: nil, newMac: true)
        again2.changed = {}
        precondition(waitsForRestore && !again2.restoring, "An app update waits until every folder is back")
        precondition(timesAsked == 1 && person.notices.count == noticesBefore, "asked \(timesAsked) times")
        precondition((again2.shown()["results"] as! [String: [String: Any]]).values
            .filter { $0["result"] as? String == "restored" }.count == 2)
        await drive.choose(repo: "Second-1", name: "Second", account: nil)
        let back = (again2.shown()["results"] as! [String: [String: Any]])[saved["file_id"] as! String]!
        precondition(back["result"] as? String == "restored" && back["folder"] as? String == "Example" && back["path"] == nil, "\(back)")
        person.whenAskedForCode = {}
        person.codes = []

        // Linking to get folders back explains no extra copy.
        person.asked = []
        let unlinked = DriveCopies(setup: DriveCopies.Setup(
            google: accounts, vault: vault, code: setup.code, worker: setup.worker, stateDirectory: base.appendingPathComponent("new-mac"),
            restoreDirectory: setup.restoreDirectory, openBrowser: setup.openBrowser), person: person)
        person.agrees = false
        await unlinked.link(toRestore: true)
        person.agrees = true
        precondition(!person.asked.contains("first use") && person.asked.count == 1, "\(person.asked)")

        // A sign-in that Google withdrew is reported, and signing in again repairs it.
        _ = await control(["forget_tokens": true])
        let refused = await drive.routineRun(again: true)
        precondition(refused["result"] as? String == "finished")
        await drive.find(in: "1001")
        precondition((drive.shown()["accounts"] as! [[String: Any]]).contains { $0["id"] as? String == "1001" && $0["connected"] as? Bool == false })
        _ = await control(["set": ["signing_in": "1001"]])
        await drive.link(expected: "1001")
        precondition((drive.shown()["accounts"] as! [[String: Any]]).contains { $0["id"] as? String == "1001" && $0["connected"] as? Bool == true })

        _ = await control(["set": ["signing_in": "2002"]])
        await drive.link(expected: "2002")
        _ = await control(["set": ["signing_in": "1001"]])

        // Changing the account names the copy that goes, and cancelling changes nothing.
        person.agrees = false
        await drive.choose(repo: "Example-1", name: "Example", account: "2002")
        precondition(drive.settings.folders["Example-1"] == "1001" && person.asked.last!.contains(" leaving "))
        person.agrees = true
        await drive.choose(repo: "Example-1", name: "Example", account: "2002")
        count = await copies("1001")
        precondition(count == 1, "The earlier copy stays until the new account has its own")
        await drive.routineRun(again: true)
        count = await copies("1001")
        var moved = await copies("2002")
        precondition(count == 0 && moved == 1, "\(count) \(moved)")

        // Off deletes the copy without a question, and turning it on again makes a new one.
        let questions = person.asked.count
        await drive.choose(repo: "Example-1", name: "Example", account: nil)
        moved = await copies("2002")
        precondition(drive.settings.folders.isEmpty && moved == 0 && person.asked.count == questions)
        await drive.choose(repo: "Example-1", name: "Example", account: "1001")
        await drive.routineRun(again: true)
        count = await copies("1001")
        precondition(count == 1)

        // Unlinking with Delete stays linked until every deletion is confirmed.
        person.keep = .delete
        _ = await control(["faults": [["method": "DELETE", "path": "/", "how": 503, "times": 1]]])
        await drive.unlink("1001")
        precondition(drive.settings.accounts["1001"] != nil && person.notices.last == "Not every copy could be deleted.")

        // Choosing Keep afterwards wins, also when the same account is linked again later.
        person.keep = .keep
        await drive.unlink("1001")
        precondition(drive.settings.accounts["1001"] == nil && kept("1001") == nil)
        await drive.link()
        await drive.routineRun(again: true)
        count = await copies("1001")
        precondition(drive.settings.accounts["1001"] != nil && count == 1, "A copy the person kept was deleted")
        person.keep = .delete
        await drive.unlink("1001")
        count = await copies("1001")
        let left = await signIns("1001")
        precondition(drive.settings.accounts["1001"] == nil && count == 0 && left == 0)
        precondition(kept("1001") == nil && kept("2002") != nil)

        // A sign-in of another account in this account's place is removed here, but not withdrawn at Google.
        person.keep = .keep
        await drive.link()
        _ = await control(["set": ["signing_in": "2002"]])
        await drive.link(expected: "2002")
        try vault.save(kept("2002")!, account: "1001")
        await drive.unlink("1001")
        count = await signIns("2002")
        precondition(kept("1001") == nil && count >= 1)

        // Unreadable settings stop everything until the person starts over.
        let settings = base.appendingPathComponent("state/drive/settings.json")
        try Data("{".utf8).write(to: settings)
        let again = DriveCopies(setup: setup, person: person)
        precondition(again.recordsUnreadable)
        again.networkChanged(true)
        again.tick(backupRunning: false)
        await again.link()
        let untouched = try Data(contentsOf: settings)
        precondition(untouched == Data("{".utf8))
        await again.startOver()
        precondition(!again.recordsUnreadable && again.settings == DriveSettings())
        precondition(kept("2002") == nil, "A sign-in without a record could never be unlinked")

        // What a cut-off restore left is removed at the next start, with nothing linked or chosen.
        let leftover = base.appendingPathComponent("state/drive/.repohub-restore-" + String(repeating: "a", count: 24))
        try FileManager.default.createDirectory(at: leftover, withIntermediateDirectories: false)
        try JSONSerialization.data(withJSONObject: [["path": leftover.path, "inode": nil, "volume": nil] as [String: Any?]])
            .write(to: base.appendingPathComponent("state/drive/restore-work.json"))
        let fresh = DriveCopies(setup: setup, person: person)
        fresh.tick(backupRunning: false)
        for _ in 0..<100 where FileManager.default.fileExists(atPath: leftover.path) { try await Task.sleep(nanoseconds: 50_000_000) }
        precondition(!FileManager.default.fileExists(atPath: leftover.path))

        // A worker that can't start or disappears is an interruption, not a success.
        let missing = DriveWorker(command: .init(program: URL(fileURLWithPath: "/nonexistent"), arguments: []))
        let nothing = await missing.run(["job": "run"])
        precondition(nothing["result"] as? String == "interrupted")
        let silent = DriveWorker(command: .init(program: URL(fileURLWithPath: "/usr/bin/true"), arguments: []))
        let nothingEither = await silent.run(["job": "run"])
        precondition(nothingEither["result"] as? String == "interrupted")

        requests = await control()["requests"] as! [[String]]
        precondition(!requests.contains { $0[1].contains(refresh) || $0[1].contains(code) })
        print("Google Drive: sign-in, account checks, recovery code, choices, restore and unlinking passed")
    }

    static func checkAnswers() {
        func answer(_ target: String) -> Result<String, GoogleFailure>? { GoogleSignIn.answer(to: target, state: "right") }
        if case .success("abc")? = answer("/?state=right&code=abc") {} else { preconditionFailure() }
        if case .failure(.notAllowed)? = answer("/?state=right&error=access_denied") {} else { preconditionFailure() }
        for target in ["/?code=abc", "/?state=wrong&code=abc", "/other?state=right&code=abc", "/?state=right&state=wrong&code=abc", "/"] {
            precondition(answer(target) == nil, target)
        }
        let good: [String: Any] = ["RepoHubGoogleClientID": "1234567890-abc.apps.googleusercontent.com", "RepoHubGoogleClientSecret": "s"]
        precondition(GoogleClient.from(good) != nil && GoogleClient.from(nil) == nil && GoogleClient.from([:]) == nil)
        precondition(GoogleClient.from(good.merging(["RepoHubGoogleClientID": "elsewhere.example"]) { $1 }) == nil)
        for url in [GoogleEndpoints.google.authorize, GoogleEndpoints.google.token, GoogleEndpoints.google.revoke, GoogleEndpoints.google.api] {
            precondition(url.scheme == "https" && (url.host == "accounts.google.com" || url.host!.hasSuffix(".googleapis.com")))
        }
    }

    static func checkCodes() {
        let tool = RecoveryCode(tools: age)
        let (one, two) = (try! tool.create(), try! tool.create())
        precondition(one.code != two.code && tool.recipient(of: one.code) == one.recipient)
        precondition(tool.opens(one.code, recipient: one.recipient) && !tool.opens(two.code, recipient: one.recipient))
        precondition(RecoveryCode.cleaned(" " + one.code + "\n") == one.code)
        for bad in ["", "AGE-SECRET-KEY-1ABC", one.recipient, one.code + "A", one.code + "\n-o /tmp/x"] {
            precondition(RecoveryCode.cleaned(bad) == nil)
        }
    }
}
