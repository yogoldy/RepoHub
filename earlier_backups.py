"""Find and open the backups of another Mac, or of an earlier installation, to get folders back from them.

Every backup folder has a list, index.json. It names each archive where the Mac that made it saw it, so here
the same file is looked up inside the folder that the person opened. Nothing in that folder is ever changed.
"""
import json
import os
from pathlib import Path
import re
import stat
import tarfile
import threading

from outside_items import valid_link_path

LIST_NAME = "index.json"
OWN_DATA = "repohub-data"
CLOUD = "Library/Mobile Documents/com~apple~CloudDocs"
LIST_BYTES = 64 * 1024 ** 2
SHA256 = re.compile(r"[0-9a-f]{64}")
ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
GROUPS = ("linked", "checkouts", "removed")


class NoBackups(FileNotFoundError):
    pass


def read_list(folder):
    """The list in a backup folder, or None when there is none. One that can't be understood raises ValueError."""
    path = Path(folder) / LIST_NAME
    try:
        kind = path.lstat()
    except FileNotFoundError:
        if os.path.lexists(path.with_name("." + LIST_NAME + ".icloud")):  # How macOS 13 shows a file that isn't here yet.
            raise ValueError("The list of backups in this folder isn\u2019t downloaded from iCloud yet. Download it in Finder first.")
        return None
    if not stat.S_ISREG(kind.st_mode) or kind.st_size > LIST_BYTES:
        raise ValueError("The list of backups in this folder can\u2019t be read.")
    try:
        value = json.loads(path.read_bytes())
    except (ValueError, RecursionError) as error:
        raise ValueError("The list of backups in this folder can\u2019t be read.") from error
    if not isinstance(value, dict) or not all(isinstance(entry, dict) for entry in value.values()):
        raise ValueError("The list of backups in this folder can\u2019t be read.")
    return value


def holds_other_backups(folder, known):
    """Whether a backup folder's list names a backup that `known`, this Mac's own list, doesn't."""
    try:
        saved = read_list(folder)
    except ValueError:
        return True  # Whatever it is, it must not be written over.
    return any(entry.get("sha256") != (known.get(key) or {}).get("sha256") for key, entry in (saved or {}).items())


def find_archive(folder, recorded):
    """The recorded archive inside this folder, whatever the folder was called on the Mac that made it."""
    parts = Path(recorded).parts[1:] if isinstance(recorded, str) and recorded.startswith("/") else ()
    if ".." in parts:
        return None
    for start in range(len(parts)):
        path = folder.joinpath(*parts[start:])
        try:
            if stat.S_ISREG(path.lstat().st_mode) and path.parent.resolve() == path.parent:
                return str(path)
        except (OSError, ValueError):
            continue
    return None


def usable(name):
    return isinstance(name, str) and name not in ("", ".", "..") and "/" not in name and "\0" not in name


def cleaned(entry, folder):
    """One backup's record with only what a restore needs, each value checked. None if its archive isn't here."""
    if not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str) or not SHA256.fullmatch(entry["sha256"]):
        return None
    archive = find_archive(folder, entry.get("archive"))
    if archive is None:
        return None
    result = {"archive": archive, "sha256": entry["sha256"]}
    for name in ("completed_at", "content_signature"):
        if isinstance(entry.get(name), str):
            result[name] = entry[name]
    for name in ("archive_bytes", "source_bytes", "source_files"):
        result[name] = entry[name] if type(entry.get(name)) is int and entry[name] >= 0 else 0
    left_out = entry["left_out"] if isinstance(entry.get("left_out"), list) else []
    result["left_out"] = [{"path": item["path"], "rebuild": item["rebuild"]} for item in left_out
                          if isinstance(item, dict) and all(isinstance(item.get(key), str) for key in ("path", "rebuild"))]
    return result


def opened_list(folder, saved):
    """The records that can be restored from here, and how many archives are missing.

    A folder whose own archive is missing still offers its separate parts.
    """
    index, missing = {}, 0
    for key, entry in saved.items():
        if key == OWN_DATA or not ID.fullmatch(key):
            continue
        own = cleaned(entry, folder)
        missing += own is None
        current = own or {}
        current["name"] = (entry["name"] if usable(entry.get("name"))
                           else Path(own["archive"]).parent.name if own else key)
        for group in GROUPS:
            for name, part in (entry[group].items() if isinstance(entry.get(group), dict) else ()):
                record = cleaned(part, folder)
                label = part.get("name") if group == "removed" and isinstance(part, dict) else name
                # A linked folder is named by its path inside its repo, such as assets/photos.
                if record is None or not valid_link_path(name) or not valid_link_path(label):
                    missing += 1
                else:
                    current.setdefault(group, {})[name] = {**record, "name": label}
        if own or any(group in current for group in GROUPS):
            index[key] = current
    return index, missing


def still_backed_up(folder, saved):
    """The folders that Mac was still backing up, from the settings it saved beside its backups. None if unknown."""
    record = cleaned(saved.get(OWN_DATA), folder)
    try:
        with tarfile.open(record["archive"], "r:gz") as archive:
            member = next(item for item in archive if item.name.endswith("data/workspace-registry.json"))
            if not member.isreg() or member.size > LIST_BYTES:
                return None
            rows = json.loads(archive.extractfile(member).read())["workspaces"]
            return {row["id"] for row in rows if row["active"]}
    except (OSError, EOFError, ValueError, RecursionError, KeyError, TypeError, StopIteration, tarfile.TarError):
        return None


class EarlierBackups:
    """What a new installation can bring back. Reading waits for iCloud, so it happens on its own thread."""
    def __init__(self, cloud_root=None):
        self.cloud = Path(cloud_root) if cloud_root else Path.home() / CLOUD
        self.lock = threading.Lock()
        self.turn = 0
        self.state = {"state": "idle", "found": [], "unread": False, "error": None, "opened": None}
        self.index, self.active = {}, set()

    def status(self):
        with self.lock:
            return dict(self.state)

    def records(self):
        """The opened folder's records, and which of its folders that Mac was still backing up."""
        with self.lock:
            return (self.index, self.active) if self.state["opened"] else ({}, set())

    def begin(self, work, **shown):
        with self.lock:
            self.turn += 1
            turn = self.turn
            self.state.update(state="looking", error=None, **shown)
        threading.Thread(target=self.run, args=(work, turn), daemon=True).start()
        return self.status()

    def run(self, work, turn):
        try:
            result = work()
        except Exception as error:  # The page waits for an answer, whatever the folder contained.
            words = str(error) if isinstance(error, (NoBackups, ValueError)) else "macOS couldn\u2019t read this folder."
            result = {"error": words}
        with self.lock:
            if turn == self.turn:  # Otherwise the person has already chosen something else.
                records = result.pop("records", None)
                if records:
                    self.index, self.active = records
                self.state.update(state="ready", **result)

    def look(self):
        """Backup folders at the top of iCloud Drive, the usual place."""
        def work():
            try:
                found, unread = self.within(self.cloud)
                return {"found": found, "unread": unread}
            except FileNotFoundError:
                return {"found": [], "unread": False}  # iCloud Drive is off. A folder can still be chosen.
            except OSError:
                return {"found": [], "unread": True}
        return self.begin(work)

    def open(self, path):
        """Open the folder that a person chose, or the backup folder directly inside it."""
        if not isinstance(path, str) or not path.startswith("/") or "\0" in path:
            raise ValueError("Choose a folder")

        def work():
            folder = Path(path).resolve()
            saved = read_list(folder)
            if not saved:
                found, unread = self.within(folder)
                if len(found) != 1:
                    if found:
                        return {"found": [item for item in self.status()["found"] if item["icloud"]]
                                + [{**item, "icloud": False} for item in found]}
                    if unread:
                        raise PermissionError("A folder inside couldn't be read")
                    raise NoBackups("There are no Repo Hub backups in this folder.")
                folder = Path(found[0]["path"])
                saved = read_list(folder)
            index, missing = opened_list(folder, saved)
            if not index:
                raise NoBackups("The backups on this folder\u2019s list aren\u2019t in it.")
            active = still_backed_up(folder, saved)
            return {"opened": {"path": str(folder), "name": folder.name, "missing": missing},
                    "records": (index, set(index) if active is None else active)}
        return self.begin(work, opened=None)

    @staticmethod
    def within(parent):
        """The backup folders directly inside, and whether anything there couldn't be read."""
        found, unread = [], False
        for folder in sorted(Path(parent).iterdir()):
            try:
                if folder.name.startswith(".") or folder.is_symlink() or not folder.is_dir():
                    continue
                saved = read_list(folder) or {}
            except ValueError:
                unread = unread or os.path.lexists(folder / ("." + LIST_NAME + ".icloud"))
                continue  # Any other file with this name is not a list of backups.
            except OSError:
                unread = True
                continue
            keys = {key for key, entry in saved.items() if key != OWN_DATA and entry.get("archive")}
            if keys:
                active = still_backed_up(folder, saved)
                found.append({"path": str(folder), "name": folder.name, "icloud": True,
                              "folders": len(keys if active is None else keys & active)})
        return found, unread
