import Foundation

enum MenuAction: String {
    case requestNotifications, notificationSettings, privacySettings, loginSettings, openBackups, openRepo, showRestored, toggleNotifications, connectGitHub, chooseRepoHome, chooseRepoFolders, chooseBackupDestination, chooseDiscoveryParent, chooseEarlierBackups, openSetup, closeSetup, checkForUpdates, getMenuAppearance, saveMenuAppearance, getUpdateChannel, saveUpdateChannel, drive, quit
}

/// What the panel may ask about Google Drive copies. It names things by ID; the app looks up everything else.
enum DriveCommand: Equatable {
    case show, link, makeCode, tryAgain, cancel, startOver
    case reconnect(account: String), unlink(account: String), find(account: String)
    case choose(repo: String, account: String?), restore(account: String, file: String), delete(copy: String)
    case restoreAll(account: String), showRestored(file: String?)

    /// Before this Mac is set up, a person can only link an account and get folders back from it.
    var allowedInSetup: Bool {
        switch self {
        case .show, .link, .cancel, .reconnect, .find, .restore, .restoreAll, .showRestored: return true
        default: return false
        }
    }

    static func parse(_ payload: [String: Any]) -> DriveCommand? {
        guard payload["action"] as? String == "drive", let command = payload["command"] as? String else { return nil }
        var fields: [String: String] = [:]
        for (name, value) in payload where name != "action" && name != "command" {
            guard let text = value as? String,
                  text.range(of: "^[a-zA-Z0-9_-]{1,128}$", options: .regularExpression) != nil else { return nil }
            fields[name] = text
        }
        let names = Set(fields.keys)
        switch (command, names) {
        case ("show", []): return .show
        case ("link", []): return .link
        case ("make_code", []): return .makeCode
        case ("try_again", []): return .tryAgain
        case ("cancel", []): return .cancel
        case ("start_over", []): return .startOver
        case ("show_restored", []): return .showRestored(file: nil)
        case ("show_restored", ["file_id"]): return .showRestored(file: fields["file_id"]!)
        case ("restore_all", ["account"]): return .restoreAll(account: fields["account"]!)
        case ("reconnect", ["account"]): return .reconnect(account: fields["account"]!)
        case ("unlink", ["account"]): return .unlink(account: fields["account"]!)
        case ("find", ["account"]): return .find(account: fields["account"]!)
        case ("turn_off", ["repo_id"]): return .choose(repo: fields["repo_id"]!, account: nil)
        case ("turn_on", ["repo_id", "account"]): return .choose(repo: fields["repo_id"]!, account: fields["account"]!)
        case ("restore", ["account", "file_id"]): return .restore(account: fields["account"]!, file: fields["file_id"]!)
        case ("delete", ["copy_id"]): return .delete(copy: fields["copy_id"]!)
        default: return nil
        }
    }
}

enum MenuBridge {
    // Foundation may rewrite /private/tmp to /tmp on macOS. Match the helper's
    // real filesystem spelling so a picked alias cannot duplicate a saved path.
    static func canonicalSourcePath(_ url: URL) -> String {
        guard let resolved = realpath(url.path, nil) else {
            return url.resolvingSymlinksInPath().path
        }
        defer { free(resolved) }
        return String(cString: resolved)
    }

    // Only the exact top-level menu page gets fixed actions. Repo IDs are resolved
    // from fresh helper status; page-supplied paths/URLs/commands are never accepted.
    static func action(body: Any, frameURL: URL?, isMainFrame: Bool, expectedPort: Int = 8767,
                       expectedPage: String = "/menu.html") -> MenuAction? {
        guard isMainFrame, let url = frameURL, url.scheme == "http",
              ["/menu.html", "/setup.html"].contains(expectedPage),
              url.host == "127.0.0.1", url.port == expectedPort, url.path == expectedPage,
              let payload = body as? [String: Any], let raw = payload["action"] as? String,
              let action = MenuAction(rawValue: raw) else { return nil }
        if expectedPage == "/setup.html" {
            let permitted: Set<MenuAction> = [.chooseRepoHome, .chooseRepoFolders, .chooseBackupDestination,
                .chooseDiscoveryParent, .chooseEarlierBackups, .privacySettings, .notificationSettings, .requestNotifications,
                .loginSettings, .closeSetup, .showRestored, .drive, .quit]
            guard permitted.contains(action) else { return nil }
        } else if action == .chooseEarlierBackups { return nil }
        if action == .openRepo {
            guard Set(payload.keys) == ["action", "repo_id"], let id = payload["repo_id"] as? String,
                  id.range(of: "^[a-zA-Z0-9_-]{1,128}$", options: .regularExpression) != nil else { return nil }
        } else if action == .showRestored {
            guard Set(payload.keys) == ["action", "restore_id"], let id = payload["restore_id"] as? String,
                  id.range(of: "^[a-f0-9]{24}$", options: .regularExpression) != nil else { return nil }
        } else if [.chooseRepoHome, .chooseRepoFolders, .chooseBackupDestination, .chooseDiscoveryParent,
                   .chooseEarlierBackups].contains(action) {
            guard Set(payload.keys) == ["action", "request_id"], let id = payload["request_id"] as? String,
                  id.range(of: "^[a-f0-9]{24}$", options: .regularExpression) != nil else { return nil }
        } else if action == .getUpdateChannel || action == .saveUpdateChannel {
            let keys: Set<String> = action == .getUpdateChannel
                ? ["action", "request_id"] : ["action", "request_id", "channel", "revision"]
            guard Set(payload.keys) == keys, let id = payload["request_id"] as? String,
                  id.range(of: "^[a-f0-9]{24}$", options: .regularExpression) != nil else { return nil }
            if action == .saveUpdateChannel {
                guard let channel = payload["channel"] as? String,
                      ["stable", "dev"].contains(channel),
                      let revision = payload["revision"] as? String,
                      revision == "initial" || UUID(uuidString: revision) != nil else { return nil }
            }
        } else if action == .getMenuAppearance || action == .saveMenuAppearance {
            let keys: Set<String> = action == .getMenuAppearance
                ? ["action", "request_id"] : ["action", "request_id", "mode", "revision"]
            guard Set(payload.keys) == keys, let id = payload["request_id"] as? String,
                  id.range(of: "^[a-f0-9]{24}$", options: .regularExpression) != nil else { return nil }
            if action == .saveMenuAppearance {
                guard let mode = payload["mode"] as? String, MenuBarCountMode(rawValue: mode) != nil,
                      let revision = payload["revision"] as? String,
                      MenuBarCountMode(rawValue: revision) != nil else { return nil }
            }
        } else if action == .drive {
            guard let command = DriveCommand.parse(payload),
                  expectedPage != "/setup.html" || command.allowedInSetup else { return nil }
        } else if payload.count != 1 { return nil }
        return action
    }

    static func isReportIssueURL(_ url: URL) -> Bool {
        url.scheme == "https" && url.host == "github.com" && url.port == nil && url.user == nil && url.password == nil
            && url.query == nil && url.fragment == nil
            && url.path.range(of: "^/yogoldy/RepoHub/issues(/[1-9][0-9]*)?$", options: .regularExpression) != nil
    }

    static func repositoryURL(id: String, status: [String: Any]) -> URL? {
        guard let repos = status["repos"] as? [[String: Any]],
              let repo = repos.first(where: { $0["id"] as? String == id }),
              let path = repo["path"] as? String, path.hasPrefix("/"),
              let name = repo["name"] as? String, !name.isEmpty,
              name != ".", name != "..", !name.contains("/") else { return nil }
        let item = URL(fileURLWithPath: path).standardizedFileURL
        if status["workspace_sources"] != nil {
            // Registry-backed status resolves exact approved IDs; arbitrary
            // paths from web messages are still never accepted.
            guard let sources = status["workspace_sources"] as? [[String: Any]] else { return nil }
            let approved = sources.filter { $0["id"] as? String == id }
            guard approved.count == 1, approved[0]["path"] as? String == path,
                  canonicalSourcePath(item) == path else { return nil }
        } else {
            // Compatibility with the installed single-root helper.
            guard let rootPath = status["repos_root"] as? String, rootPath.hasPrefix("/") else { return nil }
            let root = URL(fileURLWithPath: rootPath).standardizedFileURL
            guard item == root.appendingPathComponent(name).standardizedFileURL,
                  item.resolvingSymlinksInPath().deletingLastPathComponent() == root.resolvingSymlinksInPath() else { return nil }
        }
        guard let values = try? item.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey]),
              values.isDirectory == true, values.isSymbolicLink != true else { return nil }
        return item
    }

    /// The folder of the restore that the helper itself reports as finished. The page only names its ID.
    static func restoredFolderURL(id: String, status: [String: Any]) -> URL? {
        guard let report = status["restore"] as? [String: Any],
              let restore = ([report["current"] as? [String: Any]].compactMap { $0 } + (report["restored"] as? [[String: Any]] ?? []))
                .first(where: { $0["id"] as? String == id }), restore["state"] as? String == "done",
              let path = restore["path"] as? String, path.hasPrefix("/"), !path.contains("\0") else { return nil }
        let item = URL(fileURLWithPath: path)
        guard let values = try? item.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey]),
              values.isDirectory == true, values.isSymbolicLink != true else { return nil }
        return item
    }

    static func backupDirectoryURL(status: [String: Any]) -> URL? {
        guard let setup = status["setup"] as? [String: Any], setup["configured"] as? Bool == true,
              let path = status["backup_root"] as? String,
              path.hasPrefix("/"), !path.contains("\0") else { return nil }
        let item = URL(fileURLWithPath: path)
        // The helper owns destination selection. Never substitute the old default,
        // accept a page-supplied path, or follow a redirected/unavailable directory.
        guard canonicalSourcePath(item) == path,
              let values = try? item.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey]),
              values.isDirectory == true, values.isSymbolicLink != true else { return nil }
        return item
    }
}
