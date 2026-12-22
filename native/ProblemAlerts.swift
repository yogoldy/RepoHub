import Foundation

enum ProblemAlerts {
    // Once per persisted problem episode, grouped, with a 30-minute cooldown.
    static func pending(_ problems: [[String: Any]], seen: Set<String>, lastNotice: Double, now: Double) -> [[String: Any]] {
        guard now - lastNotice >= 1800 else { return [] }
        return problems.filter { problem in
            guard let id = problem["id"] as? String, problem["name"] is String,
                  problem["detail"] is String else { return false }
            return !seen.contains(id)
        }
    }
}

/// What was already announced, oldest first. The list is kept short instead of growing for as long
/// as the app is used. Entries that could still be announced again are never dropped.
enum NoticeHistory {
    static func adding(_ new: [String], to saved: [String], keeping current: Set<String>,
                       limit: Int = 2000) -> [String] {
        let added = Set(new)
        let all = saved.filter { !added.contains($0) } + new
        var surplus = max(0, all.count - limit)
        return all.filter { key in
            guard surplus > 0, !current.contains(key) else { return true }
            surplus -= 1
            return false
        }
    }
}
