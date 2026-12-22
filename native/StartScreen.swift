import AppKit

/// What the helper says while it looks at every folder for the first time after a start.
struct StartProgress: Equatable {
    let checked: Int
    let total: Int?

    /// Nil for anything but the helper's own "still starting" reply.
    static func from(code: Int?, data: Data?) -> StartProgress? {
        guard code == 503, let data = data,
              let reply = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let starting = reply["starting"] as? [String: Any],
              let checked = starting["checked"] as? Int, checked >= 0 else { return nil }
        let total = (starting["total"] as? Int).flatMap { $0 >= checked && $0 > 0 ? $0 : nil }
        return StartProgress(checked: checked, total: total)
    }

    var detail: String {
        guard let total = total else { return "Getting ready…" }
        return "Checking your folders: \(checked) of \(total)"
    }
}

/// Decides when a start stops being ordinary. Until then the menu bar shows no warning.
struct StartClock {
    static let answerLimit: TimeInterval = 20
    static let folderLimit: TimeInterval = 120
    private var progress: StartProgress?
    private var since: Date

    init(now: Date = Date()) { since = now }

    /// Returns true while everything is as expected.
    mutating func observe(_ new: StartProgress?, now: Date = Date()) -> Bool {
        if let new = new, new != progress { progress = new; since = now }
        return now.timeIntervalSince(since) < (progress == nil ? Self.answerLimit : Self.folderLimit)
    }
}

/// Covers a page that has nothing to show yet, in the panel's own colors.
final class StartScreen: NSView {
    private let title = NSTextField(labelWithString: "Starting Repo Hub")
    private let detail = NSTextField(wrappingLabelWithString: "Getting ready…")
    private let track = NSView()
    private let bar = NSView()
    private var barWidth: NSLayoutConstraint!

    private static func color(_ hex: Int) -> NSColor {
        NSColor(srgbRed: CGFloat(hex >> 16 & 255) / 255, green: CGFloat(hex >> 8 & 255) / 255,
                blue: CGFloat(hex & 255) / 255, alpha: 1)
    }

    init(words: Bool = true) {
        super.init(frame: .zero)
        wantsLayer = true
        layer?.backgroundColor = Self.color(0x10151d).cgColor
        guard words else { return }
        let symbol = NSImageView()
        symbol.image = NSImage(systemSymbolName: "square.stack.3d.up", accessibilityDescription: nil)?
            .withSymbolConfiguration(.init(pointSize: 34, weight: .light))
        symbol.contentTintColor = Self.color(0xe7bc72)
        title.font = .systemFont(ofSize: 17, weight: .semibold)
        title.textColor = Self.color(0xeef2f8)
        detail.font = .monospacedDigitSystemFont(ofSize: 13, weight: .regular)
        detail.textColor = Self.color(0x99a9bc)
        detail.alignment = .center
        detail.isSelectable = false
        detail.preferredMaxLayoutWidth = 380
        for (view, hex) in [(track, 0x2c3747), (bar, 0xe7bc72)] {
            view.wantsLayer = true
            view.layer?.backgroundColor = Self.color(hex).cgColor
            view.layer?.cornerRadius = 1.5
            view.translatesAutoresizingMaskIntoConstraints = false
        }
        track.addSubview(bar)
        track.isHidden = true
        let stack = NSStackView(views: [symbol, title, detail, track])
        stack.orientation = .vertical
        stack.spacing = 8
        stack.setCustomSpacing(16, after: symbol)
        stack.setCustomSpacing(18, after: detail)
        stack.translatesAutoresizingMaskIntoConstraints = false
        addSubview(stack)
        barWidth = bar.widthAnchor.constraint(equalToConstant: 0)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: centerYAnchor, constant: -20),
            detail.widthAnchor.constraint(lessThanOrEqualToConstant: 380),
            track.widthAnchor.constraint(equalToConstant: 180), track.heightAnchor.constraint(equalToConstant: 3),
            bar.leadingAnchor.constraint(equalTo: track.leadingAnchor), bar.topAnchor.constraint(equalTo: track.topAnchor),
            bar.bottomAnchor.constraint(equalTo: track.bottomAnchor), barWidth])
    }

    required init?(coder: NSCoder) { nil }

    func show(_ progress: StartProgress) {
        title.stringValue = "Starting Repo Hub"
        detail.stringValue = progress.detail
        track.isHidden = progress.total == nil
        if let total = progress.total { barWidth.constant = 180 * CGFloat(progress.checked) / CGFloat(total) }
    }

    func show(problem: String, _ text: String) {
        title.stringValue = problem
        detail.stringValue = text
        track.isHidden = true
    }

    /// Lies over the page until the page has loaded.
    func cover(_ page: NSView) {
        frame = page.bounds
        autoresizingMask = [.width, .height]
        page.addSubview(self)
    }
}
