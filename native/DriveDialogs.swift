import AppKit

/// The dialogs for Google Drive copies. The recovery code only ever appears here, never in a web page.
@MainActor final class DriveDialogs: DriveQuestions {
    private var copiedCode: Int?  // The clipboard's change count after the code was copied.

    private func ask(_ title: String, _ detail: String, _ buttons: [String], accessory: NSView? = nil) -> Int {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = detail
        alert.accessoryView = accessory
        buttons.forEach { alert.addButton(withTitle: $0) }
        if let accessory = accessory {
            alert.window.initialFirstResponder = accessory
            alert.window.sharingType = .none  // Keep a recovery code out of screen sharing and recordings.
        }
        NSApp.activate(ignoringOtherApps: true)
        return alert.runModal().rawValue - NSApplication.ModalResponse.alertFirstButtonReturn.rawValue
    }

    func explainFirstUse() -> Bool {
        ask("Keep an extra copy in Google Drive?",
            "Repo Hub encrypts the folders you choose on this Mac and sends only the encrypted copies to Google, "
                + "which can see their size and date but not their names or contents. "
                + "iCloud stays your main backup. Your browser opens so you can sign in.",
            ["Continue", "Cancel"]) == 0
    }

    func confirmAccount(_ email: String) -> Bool {
        ask("Link \(email)?", "No folder is copied until you turn it on.", ["Link", "Cancel"]) == 0
    }

    func confirmFolder(_ name: String, email: String, leaving earlier: String?) -> Bool {
        ask("Copy \u{201C}\(name)\u{201D} to \(email)?",
            "An encrypted copy goes to this Google Drive at most once a day, when the backup has changed."
                + (earlier.map { " The copy in the Google Drive of \($0) is deleted once the new one is confirmed." } ?? ""),
            [earlier == nil ? "Turn on" : "Change", "Cancel"]) == 0
    }

    func unlinkKeepingCopies(_ email: String) -> DriveKeepChoice {
        let answer = ask("Unlink \(email)?",
                         "Folders that use this account are turned off. Encrypted copies that are in Google Drive now can stay there. "
                            + "Deleting them is permanent. Your iCloud backups are not affected.",
                         ["Unlink and keep copies", "Cancel", "Unlink and delete copies"])
        return answer == 0 ? .keep : answer == 2 ? .delete : .cancel
    }

    func confirmDeletion(of name: String, email: String) -> Bool {
        ask("Delete the copy of \u{201C}\(name)\u{201D}?", "It is deleted permanently from the Google Drive of \(email).",
            ["Cancel", "Delete"]) == 1
    }

    func confirmNewCode(replacing: Bool) -> Bool {
        if replacing {
            return ask("Replace your recovery code?",
                       "New copies will use the new code. Copies that are in Google Drive now still need the old code until "
                        + "Repo Hub replaces them, so keep the old code until the list shows none.",
                       ["Replace", "Cancel"]) == 0
        }
        return ask("Create a recovery code?",
                   "This one code opens all your encrypted copies. Repo Hub shows it once and doesn\u{2019}t keep it. "
                    + "Without it, nobody can open the copies. Have your password manager ready.",
                   ["Create", "Cancel"]) == 0
    }

    func showCode(_ code: String) -> Bool {
        let field = NSTextField(wrappingLabelWithString: code)
        field.font = .monospacedSystemFont(ofSize: 13, weight: .medium)
        field.isSelectable = false  // Only the Copy button marks what it copies as secret.
        field.frame = NSRect(x: 0, y: 0, width: 360, height: 52)
        var answer = 1
        while answer == 1 {
            answer = ask("Your recovery code", "Save it in your password manager now. It is not shown again.",
                         ["I saved it", copiedCode == nil ? "Copy" : "Copy again", "Cancel"], accessory: field)
            if answer == 1 { copy(code) }
        }
        field.stringValue = ""
        // From here the code has to come from where the person saved it.
        clearCopiedCode()
        return answer == 0
    }

    /// This Mac only, and marked so that clipboard histories leave it out.
    private func copy(_ code: String) {
        let clipboard = NSPasteboard.general
        clipboard.prepareForNewContents(with: .currentHostOnly)
        clipboard.setString(code, forType: .string)
        for mark in ["org.nspasteboard.ConcealedType", "org.nspasteboard.TransientType"] {
            clipboard.setString("", forType: NSPasteboard.PasteboardType(mark))
        }
        copiedCode = clipboard.changeCount
    }

    private func clearCopiedCode() {
        if let count = copiedCode, NSPasteboard.general.changeCount == count { NSPasteboard.general.clearContents() }
        copiedCode = nil
    }

    func askForCode(problem: String?) -> String? {
        let field = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 360, height: 24))
        field.placeholderString = "AGE-SECRET-KEY-\u{2026}"
        let answer = ask("Paste your recovery code", problem ?? "Copy it from your password manager.", ["Continue", "Cancel"], accessory: field)
        defer { field.stringValue = "" }
        return answer == 0 ? field.stringValue : nil
    }

    func confirmStartOver() -> Bool {
        ask("Start over with new records?",
            "Repo Hub can\u{2019}t read its records of your Google Drive copies. It sets them aside and makes new copies. "
                + "Copies that are in Google Drive now stay there until you delete them yourself. You may have to link your accounts again.",
            ["Start over", "Cancel"]) == 0
    }

    func notice(_ title: String, _ detail: String) { _ = ask(title, detail, ["OK"]) }
}

extension PackagedApplication {
    /// Everything Google Drive copies need, or nil in a build without its own Google client.
    func driveSetup(openBrowser: @escaping (URL) -> Void) -> DriveCopies.Setup? {
        guard let client = GoogleClient.from(bundle.infoDictionary) else { return nil }
        let home = testMode ? stateDirectory.deletingLastPathComponent() : FileManager.default.homeDirectoryForCurrentUser
        return DriveCopies.Setup(
            google: GoogleAccounts(client: client), vault: DriveVault(service: release.bundle_id + ".google-drive"),
            code: RecoveryCode(tools: resources.appendingPathComponent("age")),
            worker: .init(program: resources.appendingPathComponent("python/bin/python3"),
                          arguments: ["-E", "-s", "-B", resources.appendingPathComponent("runtime/drive_worker.py").path]),
            stateDirectory: stateDirectory, restoreDirectory: home.appendingPathComponent("Repo Hub Restores"),
            openBrowser: openBrowser)
    }
}
