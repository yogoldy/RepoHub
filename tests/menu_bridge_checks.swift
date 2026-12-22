import Foundation

@main struct MenuBridgeTests {
    static func main() {
        let url = URL(string: "http://127.0.0.1:8767/menu.html")!
        let setup = URL(string: "http://127.0.0.1:8767/setup.html")!
        let channelSave: [String: Any] = ["action": "saveUpdateChannel", "channel": "dev",
            "revision": "initial", "request_id": String(repeating: "a", count: 24)]
        precondition(MenuBridge.action(body: channelSave, frameURL: url, isMainFrame: true) == .saveUpdateChannel)
        precondition(MenuBridge.action(body: channelSave, frameURL: setup, isMainFrame: true,
                                      expectedPage: "/setup.html") == nil)
        precondition(MenuBridge.action(body: channelSave, frameURL: url, isMainFrame: false) == nil)
        for bad in ["foreign", "https://outside.invalid/feed.xml", ""] {
            var message = channelSave
            message["channel"] = bad
            precondition(MenuBridge.action(body: message, frameURL: url, isMainFrame: true) == nil)
        }
        var extra = channelSave
        extra["feed"] = "https://outside.invalid/feed.xml"
        precondition(MenuBridge.action(body: extra, frameURL: url, isMainFrame: true) == nil)
        for field in ["experimental_channels", "experimentalUpdateChannelsEnabled", "enabled"] {
            var message = channelSave
            message[field] = true
            precondition(MenuBridge.action(body: message, frameURL: url, isMainFrame: true) == nil)
        }
        precondition(MenuBridge.action(body: ["action": "enableExperimentalChannels"],
            frameURL: url, isMainFrame: true) == nil)
        for field in ["request_id", "revision"] {
            var message = channelSave
            message[field] = "untrusted"
            precondition(MenuBridge.action(body: message, frameURL: url, isMainFrame: true) == nil)
        }
        for action in ["chooseBackupDestination", "chooseDiscoveryParent", "chooseRepoFolders", "chooseEarlierBackups"] {
            let body = ["action": action, "request_id": String(repeating: "b", count: 24)]
            precondition(MenuBridge.action(body: body, frameURL: setup, isMainFrame: true) == nil)
            precondition(MenuBridge.action(body: body, frameURL: setup, isMainFrame: true,
                                          expectedPage: "/setup.html")?.rawValue == action)
            precondition(MenuBridge.action(body: body, frameURL: setup, isMainFrame: false,
                                          expectedPage: "/setup.html") == nil)
        }
        precondition(MenuBridge.action(body: ["action": "connectGitHub"], frameURL: setup,
                                      isMainFrame: true, expectedPage: "/setup.html") == nil)
        var count = 0
        let restoreID = String(repeating: "c", count: 24)
        precondition(MenuBridge.action(body: ["action": "showRestored", "restore_id": restoreID],
                                       frameURL: url, isMainFrame: true) == .showRestored)
        for bad: [String: Any] in [["action": "showRestored"], ["action": "showRestored", "restore_id": "/Users"],
                                   ["action": "showRestored", "restore_id": restoreID, "path": "/"]] {
            precondition(MenuBridge.action(body: bad, frameURL: url, isMainFrame: true) == nil)
        }
        let folder = NSTemporaryDirectory()
        func finished(_ changes: [String: Any]) -> [String: Any] {
            ["restore": ["current": ["id": restoreID, "state": "done", "path": folder].merging(changes) { $1 }]]
        }
        precondition(MenuBridge.restoredFolderURL(id: restoreID, status: finished([:])) != nil)
        precondition(MenuBridge.restoredFolderURL(id: String(repeating: "d", count: 24), status: finished([:])) == nil)
        for changes in [["state": "running"], ["path": "relative"], ["path": folder + "/missing-synthetic"], ["path": "/etc/hosts"]] {
            precondition(MenuBridge.restoredFolderURL(id: restoreID, status: finished(changes)) == nil)
        }
        func drive(_ fields: [String: Any], page: URL = url, expected: String = "/menu.html") -> DriveCommand? {
            let body = fields.merging(["action": "drive"]) { $1 }
            guard MenuBridge.action(body: body, frameURL: page, isMainFrame: true, expectedPage: expected) == .drive else { return nil }
            return DriveCommand.parse(body)
        }
        precondition(drive(["command": "link"]) == .link)
        precondition(drive(["command": "turn_on", "repo_id": "Example-1", "account": "1001"]) == .choose(repo: "Example-1", account: "1001"))
        precondition(drive(["command": "turn_off", "repo_id": "Example-1"]) == .choose(repo: "Example-1", account: nil))
        precondition(drive(["command": "restore", "account": "1001", "file_id": "abc"]) == .restore(account: "1001", file: "abc"))
        for bad: [String: Any] in [["command": "link", "account": "1001"], ["command": "unlink"], ["command": "nothing"], [:],
                                   ["command": "turn_on", "repo_id": "Example-1"], ["command": "turn_off", "repo_id": "../other"],
                                   ["command": "turn_on", "repo_id": "Example-1", "account": "1001", "email": "x"],
                                   ["command": "restore", "account": "1001", "file_id": "a/b"], ["command": "unlink", "account": 5],
                                   ["command": "make_code", "code": "AGE-SECRET-KEY-PQ-1"], ["command": "restore", "account": "1001", "file_id": "abc", "path": "x"]] {
            precondition(drive(bad) == nil, "\(bad)")
        }
        // Before setup a person can link an account and get folders back, and nothing else.
        let account = ["account": "1001"]
        for (command, fields) in [("show", [:]), ("link", [:]), ("cancel", [:]), ("reconnect", account), ("find", account),
                                  ("restore_all", account), ("restore", ["account": "1001", "file_id": "abc"]),
                                  ("show_restored", ["file_id": "abc"])] as [(String, [String: String])] {
            precondition(drive(fields.merging(["command": command]) { $1 }, page: setup, expected: "/setup.html") != nil, command)
        }
        for (command, fields) in [("make_code", [:]), ("start_over", [:]), ("try_again", [:]), ("unlink", account),
                                  ("turn_on", ["repo_id": "a", "account": "1001"]), ("turn_off", ["repo_id": "a"]),
                                  ("delete", ["copy_id": "a"])] as [(String, [String: String])] {
            precondition(drive(fields.merging(["command": command]) { $1 }) != nil, command)
            precondition(drive(fields.merging(["command": command]) { $1 }, page: setup, expected: "/setup.html") == nil, command)
        }
        precondition(MenuBridge.action(body: ["action": "chooseEarlierBackups", "request_id": String(repeating: "b", count: 24)],
                                       frameURL: url, isMainFrame: true) == nil, "Only a new Mac opens another Mac's backups")
        let several: [String: Any] = ["restore": ["current": ["id": "x", "state": "running"],
                                                  "restored": [["id": restoreID, "state": "done", "path": folder]]]]
        precondition(MenuBridge.restoredFolderURL(id: restoreID, status: several) != nil)
        precondition(MenuBridge.restoredFolderURL(id: "x", status: several) == nil)
        precondition(MenuBridge.isReportIssueURL(URL(string:"https://github.com/yogoldy/RepoHub/issues/12")!))
        // The issues list the panel links to is allowed; look-alikes and other paths are not.
        precondition(MenuBridge.isReportIssueURL(URL(string:"https://github.com/yogoldy/RepoHub/issues")!))
        for bad in ["http://github.com/yogoldy/RepoHub/issues/12", "https://github.com/other/RepoHub/issues/12",
                    "https://github.com/yogoldy/RepoHub/pull/12", "https://evil.example/yogoldy/RepoHub/issues/12",
                    "https://github.com/yogoldy/RepoHub/issues/12?secret=value", "https://github.com/yogoldy/RepoHub/issues/12#fragment",
                    "https://user@github.com/yogoldy/RepoHub/issues/12", "https://github.com:443/yogoldy/RepoHub/issues/12",
                    "https://github.com/yogoldy/RepoHub/issues/new",
                    "https://github.com/yogoldy/RepoHub/issues/0", "https://github.com/yogoldy/RepoHub/issues/12/edit"] {
            precondition(!MenuBridge.isReportIssueURL(URL(string:bad)!)); count += 1
        }
        for action in ["requestNotifications", "notificationSettings", "privacySettings", "loginSettings", "openBackups", "toggleNotifications", "connectGitHub", "checkForUpdates", "quit"] {
            precondition(MenuBridge.action(body: ["action":action], frameURL: url, isMainFrame: true)?.rawValue == action)
            count += 1
        }
        for badURL in ["https://127.0.0.1:8767/menu.html", "http://127.0.0.1:8768/menu.html",
                       "http://localhost:8767/menu.html", "http://example.com:8767/menu.html",
                       "http://127.0.0.1:8767/", "http://127.0.0.1:8767/views/123/menu.html"] {
            precondition(MenuBridge.action(body: ["action":"openBackups"], frameURL: URL(string:badURL), isMainFrame: true) == nil)
            count += 1
        }
        for body: Any in ["openBackups", ["action":"openPath"], ["action":"openBackups", "path":"/outside"],
                          ["action":42], [:] as [String:Any]] {
            precondition(MenuBridge.action(body: body, frameURL: url, isMainFrame: true) == nil)
            count += 1
        }
        precondition(MenuBridge.action(body: ["action":"quit"], frameURL: url, isMainFrame: false) == nil)
        precondition(MenuBridge.action(body: ["action":"quit"], frameURL: nil, isMainFrame: true) == nil)
        count += 2
        precondition(MenuBridge.action(body:["action":"connectGitHub", "token":"forbidden"], frameURL:url, isMainFrame:true) == nil)
        for picker in ["chooseRepoHome", "chooseRepoFolders"] {
            let valid: [String:Any] = ["action":picker, "request_id":String(repeating:"a",count:24)]
            precondition(MenuBridge.action(body:valid,frameURL:url,isMainFrame:true)?.rawValue == picker); count += 1
            for bad: Any in [["action":picker], ["action":picker,"request_id":"../path"],
                             ["action":picker,"request_id":42], ["action":picker,"request_id":String(repeating:"a",count:24),"path":"/outside"]] {
                precondition(MenuBridge.action(body:bad,frameURL:url,isMainFrame:true) == nil); count += 1
            }
            precondition(MenuBridge.action(body:valid,frameURL:url,isMainFrame:false) == nil); count += 1
            precondition(MenuBridge.action(body:valid,frameURL:URL(string:"http://127.0.0.1:8767/views/test/index.html"),isMainFrame:true) == nil); count += 1
        }
        let updateBody: [String: Any] = ["action": "checkForUpdates"]
        let testURL = URL(string: "http://127.0.0.1:8780/menu.html")!
        precondition(MenuBridge.action(body: updateBody, frameURL: testURL, isMainFrame: true) == nil)
        precondition(MenuBridge.action(body: updateBody, frameURL: testURL, isMainFrame: true, expectedPort: 8780) == .checkForUpdates)
        precondition(MenuBridge.action(body: ["action": "checkForUpdates", "url": "https://outside.example"], frameURL: url, isMainFrame: true) == nil)
        count += 3
        let repoBody: [String: Any] = ["action":"openRepo", "repo_id":"Example-1234567890"]
        precondition(MenuBridge.action(body: repoBody, frameURL: url, isMainFrame: true) == .openRepo)
        count += 1
        for body: Any in [["action":"openRepo"], ["action":"openRepo", "repo_id":"../outside"],
                          ["action":"openRepo", "repo_id":"/Users/private"],
                          ["action":"openRepo", "repo_id":""], ["action":"openRepo", "repo_id":42],
                          ["action":"openRepo", "repo_id":String(repeating:"a",count:129)],
                          ["action":"openRepo", "repo_id":"Example", "path":"/outside"]] {
            precondition(MenuBridge.action(body: body, frameURL: url, isMainFrame: true) == nil)
            count += 1
        }
        precondition(MenuBridge.action(body: repoBody, frameURL: url, isMainFrame: false) == nil)
        count += 1
        let fixture = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("repohub-finder-" + UUID().uuidString)
        let root = fixture.appendingPathComponent("repos"), repo = root.appendingPathComponent("Example")
        let outside = fixture.appendingPathComponent("Outside"), linked = root.appendingPathComponent("Linked")
        let files = FileManager.default
        try! files.createDirectory(at: repo, withIntermediateDirectories: true)
        try! files.createDirectory(at: outside, withIntermediateDirectories: true)
        try! files.createSymbolicLink(at: linked, withDestinationURL: outside)
        defer { try? files.removeItem(at: fixture) }
        func status(_ name: String, _ path: String, _ rootPath: String? = nil) -> [String:Any] {
            ["repos_root":rootPath ?? root.path, "repos":[["id":"Example", "name":name, "path":path]]]
        }
        precondition(MenuBridge.repositoryURL(id: "Example", status: status("Example",repo.path))?.path == repo.path)
        count += 1
        for value in [status("Example",outside.path), status("../Outside",outside.path),
                      status("Linked",linked.path), status("Missing",root.appendingPathComponent("Missing").path),
                      status("Example",repo.path,"relative"), status("Example","relative"),
                      status("..",root.path), status("",root.path)] {
            precondition(MenuBridge.repositoryURL(id:"Example", status:value) == nil)
            count += 1
        }
        precondition(MenuBridge.repositoryURL(id:"missing",status:status("Example",repo.path)) == nil)
        count += 1
        let manualPath = MenuBridge.canonicalSourcePath(outside)
        precondition(MenuBridge.canonicalSourcePath(linked) == manualPath)
        let aliasRoot = URL(fileURLWithPath: "/tmp").appendingPathComponent("repohub-picker-" + UUID().uuidString)
        try! files.createDirectory(at: aliasRoot, withIntermediateDirectories: true)
        defer { try? files.removeItem(at: aliasRoot) }
        precondition(MenuBridge.canonicalSourcePath(aliasRoot) == "/private" + aliasRoot.path)
        count += 2
        var manual: [String: Any] = ["source_mode":"manual", "repos":[["id":"Outside-id", "name":"Outside", "path":manualPath]],
                                    "workspace_sources":[["id":"Outside-id", "path":manualPath]]]
        precondition(MenuBridge.repositoryURL(id:"Outside-id",status:manual).map(MenuBridge.canonicalSourcePath) == manualPath)
        manual["workspace_sources"] = [["id":"Other-id", "path":manualPath]]
        precondition(MenuBridge.repositoryURL(id:"Outside-id",status:manual) == nil)
        manual["workspace_sources"] = [["id":"Outside-id", "path":repo.path]]
        precondition(MenuBridge.repositoryURL(id:"Outside-id",status:manual) == nil)
        manual["workspace_sources"] = [["id":"Outside-id", "path":manualPath], ["id":"Outside-id", "path":manualPath]]
        precondition(MenuBridge.repositoryURL(id:"Outside-id",status:manual) == nil)
        manual["workspace_sources"] = [["id":"Outside-id", "path":manualPath], ["id":"Outside-id", "path":repo.path]]
        precondition(MenuBridge.repositoryURL(id:"Outside-id",status:manual) == nil)
        manual["workspace_sources"] = "invalid"
        precondition(MenuBridge.repositoryURL(id:"Outside-id",status:manual) == nil)
        count += 6
        let firstDestination = outside.appendingPathComponent("Chosen Backups")
        let secondDestination = outside.appendingPathComponent("Another Destination")
        try! files.createDirectory(at: firstDestination, withIntermediateDirectories: true)
        try! files.createDirectory(at: secondDestination, withIntermediateDirectories: true)
        func backupStatus(_ path: Any, configured: Bool = true) -> [String: Any] {
            ["backup_root": path, "setup": ["configured": configured]]
        }
        let firstPath = MenuBridge.canonicalSourcePath(firstDestination)
        let secondPath = MenuBridge.canonicalSourcePath(secondDestination)
        precondition(MenuBridge.backupDirectoryURL(status: backupStatus(firstPath)).map(MenuBridge.canonicalSourcePath) == firstPath)
        precondition(MenuBridge.backupDirectoryURL(status: backupStatus(secondPath)).map(MenuBridge.canonicalSourcePath) == secondPath)
        count += 2
        let archiveFile = outside.appendingPathComponent("archive.tar.gz")
        try! Data("not a folder".utf8).write(to: archiveFile)
        let missing = MenuBridge.canonicalSourcePath(outside) + "/Missing Destination"
        for value in [backupStatus(firstPath, configured: false), backupStatus("relative"),
                      backupStatus(42), backupStatus(firstPath + "/../Chosen Backups"),
                      backupStatus(firstPath + "\0"), backupStatus(MenuBridge.canonicalSourcePath(archiveFile)),
                      backupStatus(missing), backupStatus(linked.appendingPathComponent("Chosen Backups").path),
                      ["backup_root": firstPath], ["setup": ["configured": true]]] {
            precondition(MenuBridge.backupDirectoryURL(status: value) == nil)
            count += 1
        }
        precondition(!files.fileExists(atPath: missing))
        count += 1
        print("\(count) menu bridge checks passed")
    }
}
