import AppKit

@main struct StartScreenChecks {
    static func reply(_ text: String) -> Data { Data(text.utf8) }

    static func main() {
        let half = StartProgress.from(code: 503, data: reply("{\"starting\":{\"checked\":12,\"total\":37}}"))
        precondition(half == StartProgress(checked: 12, total: 37))
        precondition(half?.detail == "Checking your folders: 12 of 37")
        let early = StartProgress.from(code: 503, data: reply("{\"starting\":{\"checked\":0,\"total\":null}}"))
        precondition(early?.detail == "Getting ready…")
        for (code, text) in [(200, "{\"starting\":{\"checked\":1,\"total\":2}}"), (503, "{\"error\":\"x\"}"), (503, "not JSON"),
                             (503, "{\"starting\":{\"checked\":-1,\"total\":2}}"), (500, "{\"starting\":{\"checked\":1}}")] {
            precondition(StartProgress.from(code: code, data: reply(text)) == nil, text)
        }
        precondition(StartProgress.from(code: nil, data: nil) == nil)
        precondition(StartProgress.from(code: 503, data: reply("{\"starting\":{\"checked\":5,\"total\":2}}"))?.total == nil)

        // A slow start is ordinary while it moves on. One that never answers, or stops, is not.
        let start = Date(timeIntervalSince1970: 0)
        func at(_ seconds: Double) -> Date { start.addingTimeInterval(seconds) }
        var silent = StartClock(now: start)
        precondition(silent.observe(nil, now: at(19)) && !silent.observe(nil, now: at(21)))
        var slow = StartClock(now: start)
        for step in 0..<10 { precondition(slow.observe(StartProgress(checked: step, total: 10), now: at(Double(step) * 100))) }
        precondition(slow.observe(StartProgress(checked: 9, total: 10), now: at(1019)))
        precondition(!slow.observe(StartProgress(checked: 9, total: 10), now: at(1021)))

        // The page underneath stays hidden, in the panel's dark color, until the screen is taken away.
        let page = NSView(frame: NSRect(x: 0, y: 0, width: 580, height: 640))
        let screen = StartScreen()
        screen.cover(page)
        screen.show(half!)
        page.layoutSubtreeIfNeeded()
        precondition(screen.frame == page.bounds && page.subviews == [screen])
        let words = screen.subviews[0].subviews.compactMap { $0 as? NSTextField }
        precondition(words.count == 2 && words.allSatisfy { $0.frame.height < 24 }, "The progress stays on one line")
        draw(screen, "progress")
        screen.show(problem: "Another copy of Repo Hub is running",
                    "Quit the other copy, then open this one again. Your backups have not been changed.")
        page.layoutSubtreeIfNeeded()
        draw(screen, "problem")
        print("start screen checks passed")
    }

    static func draw(_ view: NSView, _ name: String) {
        let image = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
        view.cacheDisplay(in: view.bounds, to: image)
        let corner = image.colorAt(x: 3, y: 3)!.usingColorSpace(.sRGB)!
        precondition(corner.brightnessComponent < 0.2, "The start screen must be dark, never white")
        if CommandLine.arguments.count > 1 {
            try! image.representation(using: .png, properties: [:])!
                .write(to: URL(fileURLWithPath: CommandLine.arguments[1]).appendingPathComponent(name + ".png"))
        }
    }
}
