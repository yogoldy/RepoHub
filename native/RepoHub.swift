import AppKit
import WebKit
import UserNotifications

final class HubDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, UNUserNotificationCenterDelegate, WKScriptMessageHandler {
    var statusItem: NSStatusItem!
    let popover = NSPopover()
    var popoverWebView: WKWebView!
    var lastNotificationData: Data?
    var notificationInFlight = false
    var permissionRequestInFlight = false
    var unavailableSince: Date?
    var notificationsEnabled: Bool { UserDefaults.standard.object(forKey: "notificationsEnabled") as? Bool ?? true }
    var polling: Timer?
    var lastPoll = Date.distantPast
    var backupRunning = false
    var lastStatus: [String: Any]?
    var lastStatusAt = Date.distantPast
    var sourcePicker: NSOpenPanel?
    var setupWebView: WKWebView?
    var offeredSetup = false
    var packaged: PackagedApplication?
    var updates: AppUpdates?
    var hasLoadedMenu = false
    var startScreen: StartScreen?
    var setupCover: StartScreen?
    var startClock = StartClock()
    var startPolling: Timer?
    var statusInFlight = false
    var statusGeneration = 0
    var lastAppliedStatusGeneration = 0
    var address = URL(string: "http://127.0.0.1:8767/")!
    var reportedConflict = false
    var drive: DriveCopies?
    let driveDialogs = DriveDialogs()

    func applicationDidFinishLaunching(_ notification: Notification) {
        if PackagedApplication.enabled, let other = NSRunningApplication.runningApplications(
            withBundleIdentifier: Bundle.main.bundleIdentifier ?? "").first(where: {
                $0.processIdentifier != ProcessInfo.processInfo.processIdentifier
                    && $0.bundleURL?.resolvingSymlinksInPath() != Bundle.main.bundleURL.resolvingSymlinksInPath() }) {
            let alert = NSAlert()
            alert.messageText = "Another copy of RepoHub is already running."
            alert.informativeText = "It is running from " + (other.bundleURL?.deletingLastPathComponent().path ?? "another folder")
                + ". Quit that copy and keep one RepoHub app installed, then open RepoHub again. Your backups have not been changed."
            alert.runModal()
            NSApp.terminate(nil)
            return
        }
        if PackagedApplication.enabled {
            do {
                let application = try PackagedApplication()
                packaged = application
                address = application.address
                try application.startHelper()
                updates = AppUpdates(application: application)
                updates?.helperActivity = { [weak self] in
                    guard let self = self else { return .unavailable }
                    return HelperActivity.from(status: self.lastStatus, age: Date().timeIntervalSince(self.lastStatusAt),
                                               restoringCopy: self.drive?.restoring == true)
                }
                drive = application.driveSetup(openBrowser: { NSWorkspace.shared.open($0) })
                    .map { DriveCopies(setup: $0, person: driveDialogs) }
                drive?.changed = { [weak self] in self?.showDrive() }
            } catch {
                let alert = NSAlert()
                alert.messageText = "RepoHub could not start this app version."
                alert.informativeText = "Its package or configuration could not be verified. Your backups have not been changed."
                alert.runModal()
                NSApp.terminate(nil)
                return
            }
        }
        NSApp.setActivationPolicy(.accessory)
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.image = NSImage(systemSymbolName: "square.stack.3d.up", accessibilityDescription: "Repo Hub")
        statusItem.button?.setAccessibilityLabel("Repo Hub backup status")
        statusItem.button?.target = self
        statusItem.button?.action = #selector(togglePopover)
        let configuration = WKWebViewConfiguration()
        configuration.userContentController.add(self, name: "repoHub")
        let view = WKWebView(frame: NSRect(x: 0, y: 0, width: 580, height: 640), configuration: configuration)
        view.navigationDelegate = self
        view.underPageBackgroundColor = NSColor(calibratedRed: 0.063, green: 0.082, blue: 0.114, alpha: 1)
        let controller = NSViewController()
        controller.view = view
        popover.contentViewController = controller
        popover.contentSize = NSSize(width: 580, height: 640)
        popover.appearance = NSAppearance(named: .darkAqua)
        popover.behavior = .transient
        popoverWebView = view
        let screen = StartScreen()
        screen.cover(view)
        startScreen = screen
        let menu = NSMenu()
        let check = NSMenuItem(title: "Check for Updates…", action: #selector(checkForUpdates), keyEquivalent: "")
        check.target = self
        menu.addItem(check)
        let quit = NSMenuItem(title: "Quit RepoHub", action: #selector(quit), keyEquivalent: "q")
        quit.target = self
        menu.addItem(quit)
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        appItem.submenu = menu
        mainMenu.addItem(appItem)
        mainMenu.addItem(editMenu())
        NSApp.mainMenu = mainMenu
        UNUserNotificationCenter.current().delegate = self
        updateNotificationStatus()
        pollStatus()
        polling = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in self?.pollIfDue() }
        polling?.tolerance = 1
        // Until the helper is ready, ask often, so that the panel fills as soon as it can.
        startPolling = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] timer in
            guard let self = self, !self.hasLoadedMenu else { timer.invalidate(); return }
            if !self.statusInFlight { self.pollStatus() }
        }
        // Opening the panel at every login would be intrusive; a login launch stays in the menu bar.
        if !CommandLine.arguments.contains("--background") && !LoginItem.launchedAsLoginItem() { showPopover() }
    }

    /// The menu isn't visible, but without it Command-V does nothing in a dialog's text field.
    func editMenu() -> NSMenuItem {
        let menu = NSMenu(title: "Edit")
        menu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        menu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        menu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        menu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        let item = NSMenuItem()
        item.submenu = menu
        return item
    }

    // MARK: - Google Drive copies

    /// Give the panel what it shows, directly. None of this goes through the local web server.
    func showDrive() {
        guard let drive = drive, let data = try? JSONSerialization.data(withJSONObject: drive.shown()),
              let json = String(data: data, encoding: .utf8) else { return }
        for view in [hasLoadedMenu ? popoverWebView : nil, setupWebView] {
            view?.evaluateJavaScript("window.dispatchEvent(new CustomEvent('repoHubDrive',{detail:" + json + "}))")
        }
    }

    /// `newMac`: asked for before this Mac is set up, to get folders back.
    func driveAction(_ command: DriveCommand, newMac: Bool = false) {
        guard let drive = drive else { return }
        switch command {
        case .show: showDrive()
        case .cancel: drive.cancel()
        case .showRestored(let file):
            let restored = file == nil ? drive.restored : drive.results[file!]
            if let path = restored?["path"] as? String, !NSWorkspace.shared.selectFile(path, inFileViewerRootedAtPath: "") {
                finderNotice("The restored folder was moved or renamed.")
            }
        default:
            Task {
                switch command {
                case .link: await drive.link(toRestore: newMac)
                case .reconnect(let account): await drive.link(expected: account)
                case .unlink(let account): await drive.unlink(account)
                case .makeCode: await drive.makeCode()
                case .tryAgain: await drive.tryAgain()
                case .startOver: await drive.startOver()
                case .find(let account): await drive.find(in: account)
                case .restore(let account, let file): await drive.restore(account: account, files: [file], newMac: newMac)
                case .restoreAll(let account): await drive.restore(account: account, files: nil, newMac: true)
                case .delete(let copy): await drive.deleteCopy(copy)
                case .choose(let repo, let account):
                    // The name comes from the helper's own list, so a page can't show another one.
                    let repos = lastStatus?["repos"] as? [[String: Any]] ?? []
                    if let name = repos.first(where: { $0["id"] as? String == repo })?["name"] as? String {
                        await drive.choose(repo: repo, name: name, account: account)
                    }
                case .show, .cancel, .showRestored: break
                }
                if command != .tryAgain { showPopover() }
            }
        }
    }

    // MARK: - Start at login

    private var lastLoginItemCheck = Date.distantPast

    /// Register the app as a login item once, after setup is complete, and keep the helper's
    /// readiness check informed of the real state. Checked at most once a minute.
    func manageLoginItem(status: [String: Any]) {
        guard let packaged = packaged, !packaged.testMode,
              Date().timeIntervalSince(lastLoginItemCheck) >= 60 else { return }
        lastLoginItemCheck = Date()
        let identifier = Bundle.main.bundleIdentifier ?? ""
        let agents = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/LaunchAgents")
        var state = LoginItem.currentState(bundleIdentifier: identifier, agentsDirectory: agents)
        let setup = status["setup"] as? [String: Any]
        let handledKey = "loginItemHandled"
        let action = LoginItemPolicy.action(
            setupComplete: setup?["configured"] as? Bool == true && setup?["reviewed"] as? Bool == true,
            handled: UserDefaults.standard.bool(forKey: handledKey), state: state)
        if action == .register {
            // Whatever happens, do not try again on a later launch: the user stays in control.
            UserDefaults.standard.set(true, forKey: handledKey)
            do {
                try LoginItem.register()
            } catch {
                packaged.noteLoginItemFailure()
            }
            state = LoginItem.currentState(bundleIdentifier: identifier, agentsDirectory: agents)
        }
        LoginItem.writeState(state, to: packaged.stateDirectory)
    }

    /// Poll every 5 seconds while someone is looking, work is under way or the helper isn't ready.
    /// Otherwise only the menu bar symbol depends on it, and every 15 seconds is enough.
    func pollIfDue() {
        let watching = popover.isShown || setupWebView != nil || !hasLoadedMenu
            || unavailableSince != nil || backupRunning
        if watching || Date().timeIntervalSince(lastPoll) >= 14 { pollStatus() }
    }

    func pollStatus() {
        lastPoll = Date()
        statusGeneration += 1
        let generation = statusGeneration
        updateNotificationStatus()
        var statusRequest = URLRequest(url: address.appendingPathComponent("api/status"))
        statusRequest.timeoutInterval = 8
        statusInFlight = true
        URLSession.shared.dataTask(with: statusRequest) { [weak self] data, response, error in
            guard let self = self else { return }
            let starting = StartProgress.from(code: (response as? HTTPURLResponse)?.statusCode, data: data)
            // An error reply such as {"error": ...} is JSON too; only a 200 is a status report.
            let status = (response as? HTTPURLResponse)?.statusCode == 200
                ? data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } : nil
            DispatchQueue.main.async {
                if generation == self.statusGeneration { self.statusInFlight = false }
                guard generation > self.lastAppliedStatusGeneration else { return }
                self.lastAppliedStatusGeneration = generation
                if (starting != nil || !self.hasLoadedMenu) && status == nil {
                    let expected = self.startClock.observe(starting)
                    if let starting = starting { self.startScreen?.show(starting) }
                    if expected {
                        self.unavailableSince = nil
                        self.statusItem.button?.title = ""
                        self.statusItem.button?.toolTip = "Repo Hub is starting"
                        self.statusItem.button?.setAccessibilityLabel("Repo Hub is starting")
                        return
                    }
                    if starting == nil {
                        self.startScreen?.show(problem: "Repo Hub can't start its backup helper",
                                               "Repo Hub keeps trying. Your backups have not been changed.")
                    }
                }
                guard error == nil, let status = status else {
                    self.lastStatus = nil
                    self.statusItem.button?.title = " !"
                    self.statusItem.button?.toolTip = "Repo Hub: backup helper unavailable"
                    self.statusItem.button?.setAccessibilityLabel("RepoHub: backup helper unavailable")
                    if self.unavailableSince == nil { self.unavailableSince = Date() }
                    if let since = self.unavailableSince, Date().timeIntervalSince(since) >= 120 {
                        self.notifyProblems([["id":"helper:" + String(since.timeIntervalSince1970), "name":"Repo Hub", "detail":"The backup helper has been unavailable for two minutes."]])
                    }
                    return
                }
                if let packaged = self.packaged {
                    if packaged.helper?.isRunning != true, packaged.helperConflict() != nil {
                        self.statusItem.button?.title = " !"
                        self.statusItem.button?.toolTip = "RepoHub: another copy of RepoHub is running"
                        self.statusItem.button?.setAccessibilityLabel("RepoHub: another copy of RepoHub is running")
                        self.startScreen?.show(problem: "Another copy of Repo Hub is running",
                                               "Quit the other copy, then open this one again. Your backups have not been changed.")
                        self.updates?.record("failed", reason: "another_copy_running")
                        if !self.reportedConflict {
                            self.reportedConflict = true
                            let alert = NSAlert()
                            alert.messageText = "Another copy of RepoHub is running."
                            alert.informativeText = "This copy's backup helper could not start because another RepoHub copy is using it. Quit the other copy and keep one RepoHub app installed, then reopen this one. Your backups have not been changed."
                            alert.runModal()
                        }
                        return
                    }
                    guard packaged.matches(status) else {
                        self.statusItem.button?.title = " !"
                        self.statusItem.button?.toolTip = "RepoHub: application components do not match"
                        self.statusItem.button?.setAccessibilityLabel("RepoHub: application components do not match")
                        self.startScreen?.show(problem: "Parts of Repo Hub don't match",
                                               "Quit Repo Hub, install it again and open it. Your backups have not been changed.")
                        self.updates?.record("failed", reason: "component_mismatch")
                        return
                    }
                }
                if !self.hasLoadedMenu {
                    self.popoverWebView.load(URLRequest(url: self.address.appendingPathComponent("menu.html")))
                    self.hasLoadedMenu = true
                    self.updates?.record("ready", reason: "matching_helper")
                }
                self.startClock = StartClock()
                self.unavailableSince = nil
                self.lastStatus = status
                self.lastStatusAt = Date()
                self.backupRunning = (status["backup"] as? [String: Any])?["running"] as? Bool == true
                if !self.offeredSetup, let setup = status["setup"] as? [String: Any],
                   setup["configured"] as? Bool != true || setup["reviewed"] as? Bool != true {
                    self.offeredSetup = true
                    self.openSetup()
                }
                let repos = status["repos"] as? [[String: Any]] ?? []
                self.manageLoginItem(status: status)
                self.drive?.tick(backupRunning: self.backupRunning)
                self.renderMenuBar(status: status, generation: generation)
                self.notifyProblems(status["problems"] as? [[String: Any]] ?? [])
                self.notifyReadyBackups(repos)
            }
        }.resume()
    }

    func renderMenuBar(status: [String: Any], generation: Int) {
        let mode = MenuAppearance.saved()
        guard let expression = MenuAppearance.expression(status: status, mode: mode) else { return }
        popoverWebView.evaluateJavaScript(expression) { [weak self] value, error in
            guard let self = self, generation == self.lastAppliedStatusGeneration,
                  MenuAppearance.saved() == mode else { return }
            guard error == nil, let display = MenuAppearance.rendered(value, mode: mode) else {
                self.statusItem.button?.title = " !"
                self.statusItem.button?.toolTip = "RepoHub: menu bar status unavailable"
                self.statusItem.button?.setAccessibilityLabel("RepoHub: menu bar status unavailable")
                return
            }
            self.statusItem.button?.title = display.title
            self.statusItem.button?.toolTip = display.tooltip
            self.statusItem.button?.setAccessibilityLabel(display.tooltip)
            var observed = value as? [String: Any] ?? [:]
            observed["title"] = self.statusItem.button?.title ?? ""
            if let data = try? JSONSerialization.data(withJSONObject: [status, observed]),
               let json = String(data: data, encoding: .utf8) {
                self.popoverWebView.evaluateJavaScript(
                    "window.RepoHubMenuAppearance?.recordNative(..." + json + ")"
                )
            }
        }
    }

    func menuAppearance(action: MenuAction, body: [String: Any]) {
        guard let requestID = body["request_id"] as? String else { return }
        let result: String
        if action == .saveMenuAppearance, let mode = body["mode"] as? String,
           let revision = body["revision"] as? String {
            result = MenuAppearance.save(mode: mode, revision: revision)
        } else {
            result = "loaded"
        }
        var detail = MenuAppearance.settings()
        detail["request_id"] = requestID
        detail["result"] = result
        guard let data = try? JSONSerialization.data(withJSONObject: detail),
              let json = String(data: data, encoding: .utf8) else { return }
        popoverWebView.evaluateJavaScript(
            "window.dispatchEvent(new CustomEvent('repoHubMenuAppearance',{detail:" + json + "}))"
        )
        if result == "saved" { pollStatus() }
    }

    func requestNotifications() {
        guard !permissionRequestInFlight else { return }
        permissionRequestInFlight = true
        UserDefaults.standard.set("pending", forKey: "notificationRequest")
        updateNotificationStatus()
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, error in
            DispatchQueue.main.async {
                self.permissionRequestInFlight = false
                UserDefaults.standard.set(error == nil ? "completed" : "failed", forKey: "notificationRequest")
                self.updateNotificationStatus()
            }
        }
    }

    func updateNotificationStatus() {
        UNUserNotificationCenter.current().getNotificationSettings { settings in
            DispatchQueue.main.async {
                let permission: String
                switch settings.authorizationStatus {
                case .authorized, .provisional: permission = "allowed"
                case .denied: permission = "denied"
                case .notDetermined: permission = "waiting"
                default: permission = "unknown"
                }
                let request = BackupReadiness.permissionRequest(saved: UserDefaults.standard.string(forKey: "notificationRequest"), inFlight: self.permissionRequestInFlight)
                let status: [String: Any] = ["enabled": self.notificationsEnabled, "permission": permission,
                    "request": request]
                let state = self.packaged?.stateDirectory ?? FileManager.default.homeDirectoryForCurrentUser
                    .appendingPathComponent("Library/Application Support/RepoHub")
                let path = state.appendingPathComponent("notifications.json")
                if let data = try? JSONSerialization.data(withJSONObject: status, options: [.sortedKeys]), data != self.lastNotificationData {
                    do {
                        try data.write(to: path, options: .atomic)
                        self.lastNotificationData = data
                        self.popoverWebView.evaluateJavaScript("window.dispatchEvent(new Event('repoHubNotificationsChanged'))")
                    } catch { print("Notification preference save failed:", error.localizedDescription) }
                }
            }
        }
    }

    @objc func toggleNotifications() {
        UserDefaults.standard.set(!notificationsEnabled, forKey: "notificationsEnabled")
        if notificationsEnabled { requestNotifications() }
        updateNotificationStatus()
        pollStatus()
    }

    func notifyReadyBackups(_ repos: [[String: Any]]) {
        guard notificationsEnabled, !notificationInFlight else { return }
        let history = UserDefaults.standard.stringArray(forKey: "notifiedBackups") ?? []
        let ready = BackupReadiness.pendingNotifications(repos, seen: Set(history))
        guard !ready.isEmpty else { return }
        notificationInFlight = true
        UNUserNotificationCenter.current().getNotificationSettings { settings in
            DispatchQueue.main.async {
                guard settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional else {
                    self.notificationInFlight = false
                    return
                }
                let content = UNMutableNotificationContent()
                content.title = ready.count == 1 ? "\(ready[0].name) backup ready" : "\(ready.count) backups ready"
                content.body = "Checked and uploaded to iCloud." + (ready.count > 1 ? "\n" + ready.map { $0.name }.joined(separator: ", ") : "")
                content.sound = .default
                let request = UNNotificationRequest(identifier: "repohub-ready-" + UUID().uuidString, content: content, trigger: nil)
                UNUserNotificationCenter.current().add(request) { error in
                    DispatchQueue.main.async {
                        self.notificationInFlight = false
                        if error == nil {
                            UserDefaults.standard.set(NoticeHistory.adding(ready.map { $0.key }, to: history,
                                keeping: BackupReadiness.currentKeys(repos)), forKey: "notifiedBackups")
                        } else { print("Completion notification failed:", error!.localizedDescription) }
                    }
                }
            }
        }
    }

    func notifyProblems(_ problems: [[String: Any]]) {
        guard notificationsEnabled, !notificationInFlight else { return }
        let defaults = UserDefaults.standard
        let history = defaults.stringArray(forKey: "notifiedProblems") ?? []
        let ready = ProblemAlerts.pending(problems, seen: Set(history),
            lastNotice: defaults.double(forKey: "lastProblemNotice"), now: Date().timeIntervalSince1970)
        guard !ready.isEmpty else { return }
        notificationInFlight = true
        UNUserNotificationCenter.current().getNotificationSettings { settings in
            DispatchQueue.main.async {
                guard settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional else {
                    self.notificationInFlight = false
                    return
                }
                let content = UNMutableNotificationContent()
                content.title = "Repo Hub needs attention"
                content.body = ready.prefix(3).map { "\($0["name"] as? String ?? "Repo"): \($0["detail"] as? String ?? "Check backups")" }.joined(separator: "\n")
                content.sound = .default
                let request = UNNotificationRequest(identifier: "repohub-problem-" + UUID().uuidString, content: content, trigger: nil)
                UNUserNotificationCenter.current().add(request) { error in
                    DispatchQueue.main.async {
                        self.notificationInFlight = false
                        if error == nil {
                            defaults.set(NoticeHistory.adding(ready.compactMap { $0["id"] as? String }, to: history,
                                keeping: Set(problems.compactMap { $0["id"] as? String })), forKey: "notifiedProblems")
                            defaults.set(Date().timeIntervalSince1970, forKey: "lastProblemNotice")
                        } else { print("Problem notification failed:", error!.localizedDescription) }
                    }
                }
            }
        }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound])
    }

    @objc func togglePopover() {
        if popover.isShown { popover.performClose(nil) } else { showPopover() }
    }

    func showPopover() {
        guard let button = statusItem.button else { return }
        NSApp.activate(ignoringOtherApps: true)
        popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        pollStatus()
        let activeView = setupWebView ?? popoverWebView!
        activeView.window?.title = setupWebView == nil ? "Repo Hub Backups" : "RepoHub Setup"
        activeView.window?.makeKey()
        activeView.window?.makeFirstResponder(activeView)
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        let isSetup = message.webView === setupWebView
        guard (message.webView === popoverWebView || isSetup),
              let action = MenuBridge.action(body: message.body, frameURL: message.frameInfo.request.url,
                                             isMainFrame: message.frameInfo.isMainFrame, expectedPort: address.port ?? 8767,
                                             expectedPage: isSetup ? "/setup.html" : "/menu.html") else { return }
        switch action {
        case .openBackups: openBackups()
        case .openRepo:
            if let body = message.body as? [String: Any], let id = body["repo_id"] as? String { openRepository(id) }
        case .showRestored:
            if let body = message.body as? [String: Any], let id = body["restore_id"] as? String { showRestored(id) }
        case .requestNotifications:
            UserDefaults.standard.set(true, forKey: "notificationsEnabled")
            requestNotifications()
        case .notificationSettings: NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension")!)
        case .privacySettings: NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_FilesAndFolders")!)
        case .loginSettings: NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.LoginItems-Settings.extension")!)
        case .toggleNotifications: toggleNotifications()
        case .connectGitHub:
            if packaged?.testMode != true { GitHubConnection.configure() }
        case .checkForUpdates: checkForUpdates()
        case .getUpdateChannel, .saveUpdateChannel:
            if let body = message.body as? [String: Any] { updateChannel(action: action, body: body) }
        case .getMenuAppearance, .saveMenuAppearance:
            if let body = message.body as? [String: Any] { menuAppearance(action: action, body: body) }
        case .drive:
            if let body = message.body as? [String: Any], let command = DriveCommand.parse(body) { driveAction(command, newMac: isSetup) }
        case .openSetup: openSetup()
        case .closeSetup: closeSetup()
        case .chooseRepoHome, .chooseRepoFolders, .chooseBackupDestination, .chooseDiscoveryParent, .chooseEarlierBackups:
            if let body = message.body as? [String: Any], let id = body["request_id"] as? String {
                chooseSources(multiple: action == .chooseRepoFolders, requestID: id,
                              sender: message.webView, purpose: action)
            }
        case .quit: quit()
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url else { decisionHandler(.cancel); return }
        if navigationAction.navigationType == .linkActivated && MenuBridge.isReportIssueURL(url) {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        let page = webView === setupWebView ? "/setup.html" : "/menu.html"
        decisionHandler(url.scheme == "http" && url.host == "127.0.0.1" && url.port == address.port && url.path == page ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in
            guard let self = self else { return }
            webView.load(URLRequest(url: self.address.appendingPathComponent(webView === self.setupWebView ? "setup.html" : "menu.html")))
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if webView === popoverWebView {
            startScreen?.removeFromSuperview()
            startScreen = nil
        } else if webView === setupWebView {
            setupCover?.removeFromSuperview()
            setupCover = nil
        }
        pollStatus()
    }

    func openSetup() {
        if setupWebView == nil {
            let configuration = WKWebViewConfiguration()
            configuration.userContentController.add(self, name: "repoHub")
            let view = WKWebView(frame: NSRect(origin: .zero, size: popover.contentSize), configuration: configuration)
            setupWebView = view
            view.navigationDelegate = self
            view.underPageBackgroundColor = NSColor(calibratedRed: 0.063, green: 0.082, blue: 0.114, alpha: 1)
            let cover = StartScreen(words: false)
            cover.cover(view)
            setupCover = cover
            view.load(URLRequest(url: address.appendingPathComponent("setup.html")))
        }
        // Retain the menu web view for shared status presentation while setup
        // occupies the same panel. Dismissing the panel keeps the unsaved draft.
        popover.contentViewController?.view = setupWebView!
        showPopover()
    }

    func closeSetup() {
        popover.contentViewController?.view = popoverWebView
        setupWebView = nil
        setupCover = nil
        pollStatus()
        showPopover()
    }

    func updateChannel(action: MenuAction, body: [String: Any]) {
        guard let requestID = body["request_id"] as? String else { return }
        var detail: [String: String]
        if let updates = updates {
            let result: String
            if action == .saveUpdateChannel, let channel = body["channel"] as? String,
               let revision = body["revision"] as? String {
                result = updates.saveChannel(channel, revision: revision)
            } else {
                result = "loaded"
            }
            detail = updates.channelSettings()
            detail["result"] = result
        } else {
            // Development builds have no updater. Answer instead of leaving the page waiting.
            detail = ["result": "unavailable"]
        }
        detail["request_id"] = requestID
        guard let data = try? JSONSerialization.data(withJSONObject: detail),
              let json = String(data: data, encoding: .utf8) else { return }
        popoverWebView.evaluateJavaScript(
            "window.dispatchEvent(new CustomEvent('repoHubUpdateChannel',{detail:" + json + "}))"
        )
    }

    func chooseSources(multiple: Bool, requestID: String, sender: WKWebView? = nil,
                       purpose: MenuAction = .chooseRepoFolders) {
        guard sourcePicker == nil else { return }
        let target = sender ?? popoverWebView!
        let inSetup = target === setupWebView
        let panel = NSOpenPanel()
        sourcePicker = panel
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = multiple
        panel.canCreateDirectories = purpose == .chooseBackupDestination
        switch purpose {
        case .chooseBackupDestination:
            panel.title = "Choose a backup folder in iCloud Drive"
            panel.message = "Your repo folders will be stored directly inside this folder."
            panel.directoryURL = packaged?.testMode == true
                ? packaged?.stateDirectory.deletingLastPathComponent().appendingPathComponent("cloud")
                : FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Mobile Documents/com~apple~CloudDocs")
        case .chooseDiscoveryParent:
            panel.title = "Choose a parent folder to scan for Git repos"
            panel.message = "Review discovered repos before adding them. Nothing is enabled automatically."
        case .chooseEarlierBackups:
            panel.title = "Choose the folder with your backups"
            panel.message = "Choose the folder with your backups."
        default:
            panel.title = multiple ? "Choose individual repo folders" : "Choose a repo-home folder"
            panel.message = multiple ? "Each selected folder is one repo. You can add more in setup." : "Immediate subfolders of this folder will be monitored as repos."
        }
        panel.prompt = "Choose"
        popover.behavior = .applicationDefined
        // A popover floats above an independent NSOpenPanel. Hide it while the
        // picker is active; its WebKit draft survives and is reopened on return.
        popover.performClose(nil)
        NSApp.activate(ignoringOtherApps: true)
        let completion: (NSApplication.ModalResponse) -> Void = { [weak self] response in
            guard let self = self else { return }
            let detail: [String: Any] = ["request_id": requestID, "cancelled": response != .OK,
                                        "paths": response == .OK ? panel.urls.map { MenuBridge.canonicalSourcePath($0) } : []]
            self.sourcePicker = nil
            self.popover.behavior = .transient
            self.showPopover()
            guard let data = try? JSONSerialization.data(withJSONObject: detail),
                  let json = String(data: data, encoding: .utf8) else { return }
            let event = inSetup ? "repoHubSetupPicked" : "repoHubSourcesPicked"
            target.evaluateJavaScript("window.dispatchEvent(new CustomEvent('" + event + "',{detail:" + json + "}))")
        }
        panel.begin(completionHandler: completion)
    }

    func finderNotice(_ message: String) {
        guard let data = try? JSONSerialization.data(withJSONObject: [message]),
              let json = String(data: data, encoding: .utf8) else { return }
        (setupWebView ?? popoverWebView).evaluateJavaScript("window.dispatchEvent(new CustomEvent('repoHubFinderError',{detail: " + json + "[0]}))")
    }

    func openRepository(_ id: String) {
        var request = URLRequest(url: address.appendingPathComponent("api/status"))
        request.timeoutInterval = 8
        URLSession.shared.dataTask(with: request) { [weak self] data, response, error in
            let status = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            let target = status.flatMap { MenuBridge.repositoryURL(id: id, status: $0) }
            DispatchQueue.main.async {
                guard let self = self else { return }
                guard error == nil, (response as? HTTPURLResponse)?.statusCode == 200, let target = target else {
                    self.finderNotice("Could not find this repo on your Mac. Refresh its status and try again.")
                    return
                }
                // Show the folder in Finder. open() would launch a folder that is a package, such as X.app.
                if !NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: target.path) { self.finderNotice("Finder could not open this repo.") }
            }
        }.resume()
    }

    func showRestored(_ id: String) {
        var request = URLRequest(url: address.appendingPathComponent("api/status"))
        request.timeoutInterval = 8
        URLSession.shared.dataTask(with: request) { [weak self] data, response, error in
            let status = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            let target = status.flatMap { MenuBridge.restoredFolderURL(id: id, status: $0) }
            DispatchQueue.main.async {
                guard let self = self else { return }
                guard error == nil, (response as? HTTPURLResponse)?.statusCode == 200, let target = target else {
                    self.finderNotice("The restored folder was moved or renamed.")
                    return
                }
                if !NSWorkspace.shared.selectFile(target.path, inFileViewerRootedAtPath: "") { self.finderNotice("Finder could not show the restored folder.") }
            }
        }.resume()
    }

    @objc func openBackups() {
        var request = URLRequest(url: address.appendingPathComponent("api/status"))
        request.timeoutInterval = 8
        URLSession.shared.dataTask(with: request) { [weak self] data, response, error in
            let status = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            let target = status.flatMap { MenuBridge.backupDirectoryURL(status: $0) }
            DispatchQueue.main.async {
                guard let self = self else { return }
                guard error == nil, (response as? HTTPURLResponse)?.statusCode == 200, let target = target else {
                    self.finderNotice("The selected backup folder is unavailable. Review it in Settings and try again.")
                    return
                }
                if !NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: target.path) { self.finderNotice("Finder could not open your backup folder.") }
            }
        }.resume()
    }
    @objc func checkForUpdates() { updates?.checkForUpdates() }
    @objc func quit() { NSApp.terminate(nil) }
    func applicationWillTerminate(_ notification: Notification) {
        drive?.stop()
        packaged?.stopHelper()
    }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showPopover()
        return true
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
}

@main enum RepoHubMain {
    static func main() {
        if CommandLine.arguments.dropFirst().first == "--bundled-helper" {
            guard PackagedApplication.enabled else { exit(64) }
            do { exit(try PackagedApplication().runHelper()) } catch { exit(78) }
        }
        let application = NSApplication.shared
        let delegate = HubDelegate()
        application.delegate = delegate
        withExtendedLifetime(delegate) { application.run() }
    }
}
