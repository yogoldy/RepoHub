"""Freshness and persistent problems, independent of archive verification."""
from collections import Counter
from datetime import datetime
from pathlib import PurePath

from content_checks import check_interval, outdated_after

CONTENTS_OLD = "Contents haven\u2019t been compared recently"


def age(value, now):
    try:
        stamp = datetime.fromisoformat(value).timestamp()
        return max(0, now - stamp) if stamp <= now + 30 else float("inf")
    except (TypeError, ValueError, AttributeError):
        return float("inf")


def upload_expected(row):
    """A first backup has no archive whose upload could be checked or stalled."""
    return bool(row.get('last_backup') or row.get('cloud', {}).get('archive'))


def annotate_health(status, config, now):
    scan_limit = max(120, config.get("scan_seconds", 30) * 4)
    cloud_limit = max(45, config.get("cloud_seconds", 5) * 6)
    hash_limit = outdated_after(check_interval(config))
    scan_old = age(status.get("scanned_at"), now) > scan_limit
    for row in status.get("repos", []):
        cloud = row.get("cloud", {})
        verification = row.get("verification", {})
        reasons = []
        # A completed per-repository check remains useful while a larger scan
        # is still running. Missing or expired evidence must never become fresh.
        row_scan_old = age(row.get("scan_checked_at", status.get("scanned_at")), now) > scan_limit
        if row_scan_old:
            reasons.append("Repo checks stopped updating")
        if upload_expected(row) and age(cloud.get("checked_at"), now) > cloud_limit:
            reasons.append("Upload status needs a fresh check")
        if (verification.get("state") == "matched" or verification.get("ignored_finder_only") is True) and age(verification.get("checked_at"), now) > hash_limit:
            reasons.append(CONTENTS_OLD)
        row["health"] = {"fresh": not reasons, "reasons": reasons}
    status["health"] = {"fresh": not scan_old, "scan_max_age_seconds": scan_limit,
                        "cloud_max_age_seconds": cloud_limit, "hash_max_age_seconds": hash_limit}


CONTENTS_OLD_DELAY = 4 * 3600  # After a long sleep the daily checks catch up by themselves first.

# One folder shows one problem: the first of these that applies and has lasted long enough.
# Fixing the first cause often clears the others, which are usually its consequences.
CAUSES = ("source", "restore", "backup", "deferred", "upload", "verification", "copying", "stalled", "stale")
SOURCE_PROBLEMS = {
    "changed": ("A different folder is now at this location. Review it before backing it up.", "folders"),
    "unavailable": ("Folder not found. Reconnect its drive, or review your folder list.", "folders"),
    "blocked": ("macOS denied access to this folder. Check its permissions.", "access"),
}
HOME_PROBLEMS = {
    "unavailable": ("The folder that holds your repos can\u2019t be found. Reconnect its drive, or choose it again.", "folders"),
    "changed": ("Your repos folder was moved or replaced. Review it before backing it up.", "folders"),
    "blocked": ("macOS denied access to the folder that holds your repos. Check its permissions.", "access"),
}


class ProblemTracker:
    """Persist one episode per cause; reset only on observed recovery."""
    def __init__(self, saved=None):
        self.episodes = saved or {}

    @staticmethod
    def observe(status, now):
        """Every current cause: key -> name, detail, delay, marker, folder, cause, action."""
        observed = {}

        def add(key, name, detail, delay, marker=None, *, repo_id=None, cause="stale", action="show"):
            observed[key] = {"name": name, "detail": detail, "delay": delay, "marker": marker,
                             "repo_id": repo_id, "cause": cause, "action": action}

        rows = status.get("repos", [])
        # An actively progressing full scan is expected to make old scan data
        # temporarily unavailable. Bound suppression so stalled scans still alert.
        scan_progressing = age(status.get("full_scan_progress_at"), now) <= 300
        home = status.get("source_home_state")
        home_gone = home in HOME_PROBLEMS
        if home_gone:
            detail, action = HOME_PROBLEMS[home]
            add("hub:home", "Your repos folder", detail, 120, home, action=action)
        # Individually chosen folders can share a missing parent, such as an unplugged drive.
        gone = Counter(row["missing_parent"] for row in rows if row.get("error") and row.get("missing_parent"))
        shared_gone = {} if home_gone else {path: count for path, count in gone.items() if count > 1}
        for path, count in shared_gone.items():
            add("hub:parent:" + path, PurePath(path).name,
                f"Not found, with {count} of your folders in it. Reconnect its drive, or review your folder list.",
                120, action="folders")
        explained = {row["id"] for row in rows if row.get("error")
                     and (home_gone or row.get("missing_parent") in shared_gone)}
        # When every folder is out of date for the same reason, the cause is that check, not each folder.
        reasons = [set(row.get("health", {}).get("reasons") or []) for row in rows
                   if not row.get("health", {}).get("fresh", False)]
        shared = sorted(set.intersection(*reasons)) if len(rows) > 1 and len(reasons) == len(rows) else []
        hub_stale = bool(shared) or not rows and not status.get("health", {}).get("fresh", False)
        if hub_stale:
            detail = shared[0] if shared else "Repo checks stopped updating"
            add("hub:stale", "Repo Hub", detail, CONTENTS_OLD_DELAY if shared == [CONTENTS_OLD]
                else 600 if scan_progressing and rows else 120, action="rescan")
        for row in rows:
            key, name = row["id"], row["name"]
            health = row.get("health", {})
            scan_only = health.get("reasons") == ["Repo checks stopped updating"]
            if not health.get("fresh", False) and not hub_stale:
                delay = (CONTENTS_OLD_DELAY if health.get("reasons") == [CONTENTS_OLD]
                         else 600 if scan_progressing and scan_only else 120)
                add(key + ":stale", name, "Status outdated", delay, repo_id=key)
            if row.get("error"):
                if key in explained:
                    continue  # Reported once, for the folder that holds them all.
                detail, action = SOURCE_PROBLEMS.get((row.get("access") or {}).get("state"),
                                                     ("This folder could not be checked.", "show"))
                add(key + ":source", name, detail, 120, repo_id=key, cause="source", action=action)
            elif row.get("verification", {}).get("state") == "error":
                add(key + ":copy", name, "Backup verification needs attention", 120, repo_id=key, cause="verification")
            if row.get("backup_deferred_since"):
                # A busy folder is retried quietly, but not for so long that nobody hears of it.
                add(key + ":deferred", name, "Files keep changing, so its backup can\u2019t finish", 3600,
                    row["backup_deferred_since"], repo_id=key, cause="deferred")
            cloud = row.get("cloud", {})
            if cloud.get("state") == "error":
                add(key + ":upload", name, "iCloud reports an upload problem", 120, cloud.get("archive"),
                    repo_id=key, cause="upload")
            elif upload_expected(row) and cloud.get("state") in {"uploading", "pending", "unknown"}:
                # A changing percentage is evidence of progress, even with 4355.
                add(key + ":upload", name, "Upload has not shown progress for 30 minutes", 1800,
                    (cloud.get("archive"), cloud.get("percent")), repo_id=key, cause="stalled")
        active_ids = {row["id"] for row in rows}
        active_names = {row["name"] for row in rows}
        backup = status.get("backup", {})
        for error in (backup.get("errors") or []) + (backup.get("retrying") or []):
            # Historical failures remain in the backup receipt, but a reviewed
            # removal must also retire that source's active notification episode.
            repo_id = error.get("repo_id")
            if "repo_id" in error and repo_id not in active_ids | {"repohub-data"}:
                continue
            if "repo_id" not in error and "repo" in error and error["repo"] not in active_names:
                continue
            if repo_id in explained:
                continue
            folder = repo_id if repo_id in active_ids else None
            name = "Saved app data" if repo_id == "repohub-data" else error.get("repo", "Repo Hub")
            detail = "The last backup failed" if folder else "The last backup stopped before it finished"
            add("backup:" + (repo_id or name), name, detail, 120,
                repo_id=folder, cause="backup", action="show" if folder else "backup")
        for item in ((status.get("restore") or {}).get("practice") or {}).get("failed") or []:
            folder = item["repo_id"] if item["repo_id"] in active_ids else None
            detail, action = (("Its backup is damaged and can\u2019t be restored. Back it up again.", "backup") if folder else
                              ("Its last backup is damaged and can\u2019t be restored.", "backups"))
            add("practice:" + item["repo_id"] + ":" + item["part"], item["name"], detail, 0,
                item["at"], repo_id=folder, cause="restore", action=action)
        if backup.get("running"):
            current = backup.get("current_repo_id")
            add("copy:running", backup.get("current_repo") or "Repo Hub",
                "Copying the same repo for 30 minutes; check backup progress", 1800,
                (backup.get("started_at"), current or backup.get("current_repo")),
                repo_id=current if current in active_ids else None, cause="copying",
                action="show" if current in active_ids else "rescan")
        if status.get("data_deferred_since"):
            add("saved-data:deferred", "Saved app data", "Files keep changing, so its backup can\u2019t finish", 3600,
                status["data_deferred_since"], cause="deferred", action="backup")
        data = status.get("data_cloud", {})
        if data.get("state") == "error":
            add("saved-data", "Saved app data", "iCloud reports an upload problem", 120, data.get("archive"),
                cause="upload", action="backups")
        return observed

    def update(self, status, now):
        """Return the problems to show: at most one for each folder, each with a next step."""
        observed = self.observe(status, now)
        self.episodes = {key: item for key, item in self.episodes.items() if key in observed}
        issues = {}
        for key, problem in observed.items():
            marker = problem["marker"]
            marker = list(marker) if isinstance(marker, tuple) else marker
            item = self.episodes.get(key)
            if not item or item.get("marker") != marker or item.get("detail") != problem["detail"]:
                item = {"since": now, "marker": marker, "detail": problem["detail"],
                        "id": key + ":" + str(now)}
                self.episodes[key] = item
            if now - item["since"] < problem["delay"]:
                continue
            owner = problem["repo_id"] or key
            rank = CAUSES.index(problem["cause"])
            if owner not in issues or rank < issues[owner][0]:
                issues[owner] = (rank, {"id": item["id"], "name": problem["name"], "detail": problem["detail"],
                                        "repo_id": problem["repo_id"], "action": problem["action"]})
        return [issue for _, issue in issues.values()]


def backup_location(row, now, cloud_limit):
    """Describe the saved archive, independently of newer source changes."""
    backup = row.get("last_backup") or {}
    if not backup:
        return {"state": "none", "created_at": None}
    created = backup.get("completed_at")
    if not backup.get("archive") or not backup.get("sha256") or age(created, now) == float("inf"):
        return {"state": "unavailable", "created_at": None}
    cloud = row.get("cloud") or {}
    uploaded = (cloud.get("state") == "uploaded" and cloud.get("archive") == backup["archive"]
                and age(cloud.get("checked_at"), now) <= cloud_limit)
    return {"state": "cloud_confirmed" if uploaded else "local", "created_at": created}
