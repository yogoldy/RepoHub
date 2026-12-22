"""Restores that a person starts, and the quiet practice restore about once a month.

A request names a saved backup by its folder, part and checksum. It never contains a path.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import threading
import time

from content_checks import low_priority
from restore_engine import Cancelled, Restore, RestoreFailed, SPACE_RESERVE, WorkFolders, free_name, stored_on_this_mac
from workspace_registry import RESTORES_NAME

DAY = 86400
PRACTICE_SECONDS = 30 * DAY
RETRY_SECONDS = DAY  # After a failure, and after something kept a practice restore from finishing.
QUIET_START_SECONDS = 600  # Leave the first minutes after the app opened to the person.
LATE_SECONDS = 14 * DAY
WAITING = ("power", "backup", "space", "retry")
PRACTICE_SPACE = 10 * 1024 ** 3
STAGES = {"downloading": (0, 0), "checking": (0, 20), "unpacking": (20, 65), "comparing": (65, 100)}


def utc(seconds=None):
    return datetime.fromtimestamp(time.time() if seconds is None else seconds, timezone.utc).isoformat()


def timestamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return None


class RestoreService:
    """Runs one restore at a time. backups() lists what can be restored, freshly from the index."""
    def __init__(self, state_dir, writer, backups, destination, stopping, emit=lambda *a, **k: None, owns_work=True,
                 returned=lambda key, path: None, tested=lambda key, part, backup, reason: None,
                 elsewhere=lambda: []):
        self.state_dir, self.writer, self.backups = Path(state_dir), writer, backups
        self.destination, self.stopping, self.emit = Path(destination), stopping, emit
        self.returned = returned  # Told when a deleted folder is back at its original location.
        self.elsewhere = elsewhere  # Another Mac's backups, only for start_many().
        self.tested = tested  # Told what a practice restore found out about a backup.
        self.lock, self.cancelled = threading.Lock(), threading.Event()
        self.current = None  # The latest restore, shown until the next one or a restart.
        self.finished = None  # Its folder, for "Show in Finder".
        self.waiting = []  # What start_many() restores next.
        self.outcomes = {}  # How each of those restores ended.
        self.folders = WorkFolders(self.state_dir / "restore-work.json", writer)
        self.practice = PracticeRestore(self)
        if owns_work and self.folders.noted():
            self.emit("restore_cleanup", files=self.folders.clean(), result="removed")

    def choices(self, key=None):
        """The saved backups a person can restore, by name, each folder's separate parts after it."""
        found = [item for item in self.backups() if key in (None, item["repo_id"])]
        shown = [{name: item[name] for name in ("repo_id", "part", "name", "backup", "completed_at", "archive_bytes",
                                                "source_bytes", "kind", "left_out", "monitored")}
                 | {"original_free": bool(item["original"] and original_is_free(item["original"]))} for item in found]
        names = {item["repo_id"]: item["name"] for item in found if not item["part"]}
        return sorted(shown, key=lambda item: (names[item["repo_id"]].casefold(), item["repo_id"], item["part"]))

    def start(self, payload):
        if (set(payload) != {"repo_id", "part", "backup", "place"} or payload["place"] not in ("new", "original")
                or not all(isinstance(value, str) for value in payload.values())):
            raise ValueError("Invalid restore request")
        chosen = next((item for item in self.backups() if (item["repo_id"], item["part"], item["backup"])
                       == (payload["repo_id"], payload["part"], payload["backup"])), None)
        if chosen is None:
            raise FileExistsError("This backup was replaced by a newer one. Reopen this page.")
        original = Path(chosen["original"]) if payload["place"] == "original" and chosen["original"] else None
        if payload["place"] == "original" and not (original and original_is_free(original)):
            raise FileExistsError("Something is at the original location. Restore into a new folder instead.")
        with self.lock:
            self.require_idle()
            return self.begin(chosen, original)

    def start_many(self, payload):
        """Restore another Mac's backups one after another, each into a new folder with its own name."""
        items = payload.get("items")
        if (set(payload) != {"items"} or not isinstance(items, list) or not items
                or not all(isinstance(item, dict) and set(item) == {"repo_id", "part", "backup"}
                           and all(isinstance(value, str) for value in item.values()) for item in items)):
            raise ValueError("Invalid restore request")
        known = {backup_id(item): item for item in self.elsewhere()}
        chosen = [known.get(backup_id(item)) for item in items]
        if None in chosen or len({backup_id(item) for item in chosen}) != len(chosen):
            raise FileExistsError("These backups changed. Open the folder again.")
        with self.lock:
            self.require_idle()
            self.waiting = chosen[1:]
            for item in chosen:
                self.outcomes.pop(backup_id(item), None)
            return self.begin(chosen[0], None, plain=True)

    def require_idle(self):
        if self.current and self.current["state"] == "running" or self.practice.active and not self.practice.stop():
            raise FileExistsError("A restore is running. Try again after it finishes.")

    def begin(self, chosen, original, plain=False):
        """With the lock held, start one restore."""
        self.cancelled = threading.Event()
        self.finished = None
        self.current = {"id": secrets.token_hex(12), "state": "running", "stage": "checking", "percent": 0,
                        "repo_id": chosen["repo_id"], "part": chosen["part"], "name": chosen["name"],
                        "place": "original" if original else "new", "started_at": utc()}
        threading.Thread(target=self.work, args=(chosen, original, self.cancelled, plain), daemon=True).start()
        return dict(self.current)

    def stop_many(self):
        with self.lock:
            self.waiting = []
            self.cancelled.set()

    def outcome(self, item):
        """What to show beside one of another Mac's backups, or None when nothing has happened to it."""
        with self.lock:
            current = self.current or {}
            if current.get("state") == "running" and (current["repo_id"], current["part"]) == (item["repo_id"], item["part"]):
                return dict(current)
            if any(backup_id(other) == backup_id(item) for other in self.waiting):
                return {"state": "waiting"}
            ended = self.outcomes.get(backup_id(item))
            return dict(ended) if ended else None

    def work(self, chosen, original, cancelled, plain=False):
        started = time.monotonic()
        outcome = {}
        try:
            self.practice.finished.wait()  # A practice restore was asked to stop first.
            if original:
                parent, name = original.parent, original.name
            else:
                self.destination.mkdir(mode=0o700, exist_ok=True)
                if self.destination.is_symlink() or not self.destination.is_dir():
                    raise RestoreFailed("The folder for restored files can\u2019t be used.", "io_error")
                parent = self.destination
                name = Path(chosen["name"]).name  # A linked folder is named by its path inside its repo.
                if not plain or os.path.lexists(parent / name):
                    name = free_name(parent, name, timestamp(chosen["completed_at"]) or time.time())
            result = Restore(chosen["entry"], self.folders, lambda: self.check(cancelled), self.progress).run(parent, name)
            self.finished = parent / name
            outcome = {"state": "done", "folder": name, "inside": parent.name, "left_out": chosen["left_out"],
                       "linked_git": (parent / name / ".git").is_file(), **result}
            if original:
                try:
                    self.returned(chosen["repo_id"], original)
                except Exception as error:  # The folder is back. A scan asks the person to review it instead.
                    outcome["error_type"] = type(error).__name__
        except Cancelled:
            outcome = {"state": "cancelled"}
        except RestoreFailed as error:
            outcome = {"state": "failed", "error": str(error), "reason": error.reason}
        except Exception as error:
            outcome = {"state": "failed", "error": "The restore stopped unexpectedly. Nothing was kept.",
                       "reason": "unexpected", "error_type": type(error).__name__}
        with self.lock:
            self.current = {**self.current, **outcome, "percent": 100 if outcome["state"] == "done" else None,
                            "finished_at": utc()}
            if plain and outcome["state"] != "cancelled":
                self.outcomes[backup_id(chosen)] = dict(self.current)
                if outcome["state"] == "done":
                    self.outcomes[backup_id(chosen)]["path"] = str(self.finished)
            if self.waiting and outcome["state"] != "cancelled":
                self.begin(self.waiting.pop(0), None, plain=True)
            else:
                self.waiting = []
        self.emit("restore_finished", result=outcome["state"], reason=outcome.get("reason") or "requested",
                  mode="original" if original else "new_folder", files=outcome.get("files"), bytes=outcome.get("bytes"),
                  error_type=outcome.get("error_type"), duration_ms=(time.monotonic() - started) * 1000)

    def check(self, cancelled):
        if cancelled.is_set() or self.stopping.is_set():
            raise Cancelled()

    def progress(self, stage, share):
        low, high = STAGES[stage]
        with self.lock:
            self.current.update(stage=stage, percent=None if stage == "downloading" else round(low + (high - low) * share))

    def cancel(self, payload):
        with self.lock:
            if set(payload) != {"id"} or not self.current or payload["id"] != self.current["id"]:
                raise ValueError("Unknown restore")
            if self.current["state"] == "running":
                self.cancelled.set()
            return dict(self.current)

    def status(self):
        with self.lock:
            current = dict(self.current) if self.current else None
            restored = [{"id": item["id"], "state": "done", "path": item["path"]}
                        for item in self.outcomes.values() if item["state"] == "done"]
        if current and current["state"] == "done" and self.finished:
            current["path"] = str(self.finished)  # The app itself shows it in Finder; it never comes back in a request.
        return {"current": current, "restored": restored, "practice": self.practice.status()}


def original_is_free(path):
    path = Path(path)
    return not os.path.lexists(path) and path.parent.is_dir() and path.parent.resolve() == path.parent


def backup_id(item):
    return item["repo_id"], item["part"], item["backup"]


def turn_id(item):
    return item["repo_id"] + "|" + item["part"]


def valid_test(test):
    return (isinstance(test, dict) and timestamp(test.get("at")) and test.get("result") in ("passed", "failed")
            and isinstance(test.get("name"), str) and isinstance(test.get("backup"), str))


class PracticeRestore:
    """Restores one backup into a private folder, compares it and deletes that copy again.

    Folders take turns, the ones never tested first. It never changes, replaces, moves or evicts an archive.
    """
    def __init__(self, service, clock=time.time):
        self.service, self.clock, self.path = service, clock, service.state_dir / "practice-restore.json"
        self.opened, self.active = clock(), False
        self.interrupted, self.finished = threading.Event(), threading.Event()
        self.finished.set()
        try:
            saved = json.loads(self.path.read_text())
            tests, tried = ({key: value for key, value in saved[name].items() if valid(value)}
                            for name, valid in (("tests", valid_test), ("tried", timestamp)))
            self.saved = {"tests": tests, "tried": tried, "attempted_at": saved.get("attempted_at"),
                          "due_since": saved.get("due_since"),
                          "waiting": saved.get("waiting") if saved.get("waiting") in WAITING else None}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.saved = {"tests": {}, "tried": {}, "due_since": utc(clock())}

    def next_backup(self):
        """The backup whose turn it is; one that is only in iCloud also proves the download."""
        def turn(item):
            try:
                local = stored_on_this_mac(item["entry"]["archive"])
            except OSError:
                local = True
            # A test that was interrupted also counts as a turn, or one folder could keep the others waiting.
            return (max(self.tested(item).get("at") or "", self.saved["tried"].get(turn_id(item)) or ""),
                    local, item["repo_id"], item["part"])
        return min(self.service.backups(), key=turn, default=None)

    def tested(self, item):
        return self.saved["tests"].get(turn_id(item)) or {}

    def due(self):
        last = max((timestamp(test["at"]) or 0 for test in self.saved["tests"].values()), default=0)
        return (self.clock() - last >= (RETRY_SECONDS if self.second_look() else PRACTICE_SECONDS)
                and self.clock() - (timestamp(self.saved.get("attempted_at")) or 0) >= RETRY_SECONDS)

    def second_look(self):
        """A backup that failed once is tested again a day later. After that it takes turns like the others."""
        return next((test["item"] for test in self.current_failures() if not test.get("again")), None)

    def tick(self, power, backup_running):
        """Start a practice restore when one is due and it bothers nobody. Both arguments are asked again while it runs."""
        if self.active or not self.due() or self.clock() - self.opened < QUIET_START_SECONDS:
            return False
        chosen = self.second_look() or self.next_backup()
        if chosen is None:
            return False
        if self.saved.get("due_since") is None:
            self.saved["due_since"] = utc(self.clock())
        needed = 2 * chosen["entry"].get("source_bytes", 0) + PRACTICE_SPACE + SPACE_RESERVE
        waiting = ("power" if power() != "adapter" else "backup" if backup_running() else
                   "space" if shutil.disk_usage(self.service.state_dir).free < needed else None)
        if waiting:
            if self.saved.get("waiting") != waiting:
                self.saved["waiting"] = waiting
                self.save()
            return False
        with self.service.lock:
            if self.service.current and self.service.current["state"] == "running":
                return False
            self.active = True
            self.interrupted.clear()
            self.finished.clear()
        threading.Thread(target=self.run, args=(chosen, power, backup_running), daemon=True).start()
        return True

    def stop(self):
        """A person's own restore goes first. True once the practice restore was told to stop."""
        self.interrupted.set()
        return True

    def run(self, chosen, power, backup_running):
        started, outcome = time.monotonic(), {"result": "interrupted"}
        def check():
            if self.interrupted.is_set() or self.service.stopping.is_set() or backup_running() or power() != "adapter":
                raise Cancelled()
        try:
            folder = self.service.state_dir / "practice"
            folder.mkdir(mode=0o700, exist_ok=True)
            with low_priority():
                result = Restore(chosen["entry"], self.service.folders, check).run(folder)
            outcome = {"result": "passed", "downloaded": result["downloaded"], "files": result["files"], "bytes": result["bytes"]}
        except Cancelled:
            pass
        except RestoreFailed as error:
            # Only a fault in the backup itself is a failed test. Anything else is tried again later.
            outcome = {"result": "failed" if error.damaged else "interrupted", "reason": error.reason}
        except Exception as error:
            outcome = {"result": "interrupted", "reason": "unexpected", "error_type": type(error).__name__}
        finally:
            self.record(chosen, outcome)
            self.active = False
            self.finished.set()
        self.service.emit("practice_restore", severity="error" if outcome["result"] == "failed" else "info",
                          duration_ms=(time.monotonic() - started) * 1000,
                          mode="from_icloud" if outcome.pop("downloaded", False) else "stored_on_this_mac",
                          **{"reason": "scheduled", **outcome})

    def record(self, chosen, outcome):
        now, failed_before = utc(self.clock()), self.tested(chosen).get("result") == "failed"
        self.saved["attempted_at"] = self.saved["tried"][turn_id(chosen)] = now
        if outcome["result"] == "interrupted":
            self.saved["waiting"] = "retry"
        else:
            self.saved.update(waiting=None, due_since=None)
            self.saved["tests"][turn_id(chosen)] = {
                "again": failed_before and self.tested(chosen).get("backup") == chosen["backup"],
                "at": now, "result": outcome["result"], "name": chosen["name"], "backup": chosen["backup"],
                "from_icloud": outcome.get("downloaded", False)}
            try:
                self.service.tested(chosen["repo_id"], chosen["part"], chosen["backup"],
                                    outcome.get("reason") if outcome["result"] == "failed" else None)
            except OSError:
                pass  # The problem is shown either way.
        self.save()

    def save(self):
        try:
            self.service.writer(self.path, self.saved)
        except OSError:
            pass  # The test itself counts; at worst it is repeated.

    def current_failures(self):
        """Failed tests whose archive is still there. A newer archive settles an old failure, and so does deleting it."""
        if not any(test["result"] == "failed" for test in self.saved["tests"].values()):
            return []
        return [{**self.tested(item), "item": item} for item in self.service.backups()
                if self.tested(item).get("result") == "failed" and self.tested(item).get("backup") == item["backup"]
                and os.path.lexists(item["entry"]["archive"])]

    def status(self):
        last = max(list(self.saved["tests"].values()), key=lambda test: test["at"], default=None)
        since = timestamp(self.saved.get("due_since"))
        late = since is not None and self.saved.get("waiting") and self.clock() - since > LATE_SECONDS
        return {"last": last, "running": self.active, "waiting": self.saved["waiting"] if late else None,
                "failed": [{"repo_id": test["item"]["repo_id"], "part": test["item"]["part"], "name": test["item"]["name"],
                            "monitored": test["item"]["monitored"], "at": test["at"]} for test in self.current_failures()]}
