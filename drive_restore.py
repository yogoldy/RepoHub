"""Bring an encrypted copy back from Google Drive, under the same rules as a restore from iCloud.

The recovery code never comes here: the app itself runs age on the downloaded file. The unpacking, the
comparison and the move into a new folder are those of restore_engine.
"""
import hashlib
import json
import os
from pathlib import Path
import tarfile
import time

from drive_client import DriveError
from drive_copies import split_label
from restore_engine import Restore, RestoreFailed, WorkFolders, damaged, free_name
from restore_service import timestamp
from saved_files import atomic_json

STAGES = {"downloading_copy": (0, 45), "opening": (45, 50), "checking": (50, 55), "unpacking": (55, 80), "comparing": (80, 100)}


def recorded_copy(folder, account, file_id):
    """What this Mac recorded about a copy, or None. Unreadable records don't keep anyone from restoring."""
    try:
        copies = json.loads((Path(folder) / "state.json").read_text())["copies"].values()
        return next((record for slot in copies if slot["account"] == account
                     for record in [slot["current"], *slot["replaced"]] if record and record["file_id"] == file_id), None)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def copies_in_drive(client, recorded):
    """Every copy in the account, also those made by another Mac or an earlier installation."""
    return [{"file_id": item["id"], "size": int(item.get("size") or 0), "completed_at": item.get("createdTime"),
             "key_id": item["appProperties"].get("repohub_key")}
            for item in client.marked("copy") if item.get("ownedByMe") is True and item["id"] not in recorded]


def usable_name(name):
    return isinstance(name, str) and name not in ("", ".", "..") and "/" not in name and "\0" not in name


class DriveRestore:
    def __init__(self, folder, destination, open_copy, check=lambda: None, report=lambda **facts: None):
        """open_copy(encrypted, plain) asks the app to decrypt one file, and returns whether it did."""
        self.folder, self.destination, self.open_copy = Path(folder), Path(destination), open_copy
        self.check, self.report = check, report
        self.folders = WorkFolders(self.folder / "restore-work.json", atomic_json)

    def progress(self, stage, share):
        if stage in STAGES:
            low, high = STAGES[stage]
            self.report(event="progress", stage=stage, percent=round(low + (high - low) * share))

    def run(self, client, file_id, record=None, own_name=False):
        """own_name: keep the folder's own name when nothing has it yet, for a Mac that is being set up."""
        try:
            return self.restore(client, file_id, record, own_name)
        except DriveError as error:
            raise RestoreFailed("The copy could not be downloaded from Google Drive.", error.reason) from error
        except OSError as error:
            raise RestoreFailed("macOS couldn\u2019t read or write a file: " + (error.strerror or "unknown error"), "io_error") from error

    def restore(self, client, file_id, record, own_name):
        found = client.look(file_id)
        if found is None:
            raise RestoreFailed("This copy is no longer in Google Drive.", "copy_missing")
        if (found.get("appProperties") or {}).get("repohub") != "copy" or found.get("ownedByMe") is not True:
            raise RestoreFailed("This file is not a copy made by Repo Hub.", "not_a_copy")
        size, digest = int(found.get("size") or 0), found.get("sha256Checksum")
        if record:
            if size != record["size"] or digest not in (None, record["sha256"]):
                raise RestoreFailed("This copy was changed in Google Drive.", "copy_changed")
            digest = record["sha256"]
        Restore.require_space(self.folder, 2 * size)
        work = self.folders.create(self.folder)
        try:
            encrypted, plain = work / "copy.age", work / "copy.tar.gz"
            self.download(client, file_id, encrypted, size, digest)
            self.progress("opening", 0)
            if not self.open_copy(encrypted, plain) or not plain.is_file():
                raise RestoreFailed("The copy could not be opened with this recovery code.", "not_opened")
            encrypted.unlink()
            entry, name, left_out = self.opened(plain, record or {})
            self.destination.mkdir(mode=0o700, exist_ok=True)
            if self.destination.is_symlink() or not self.destination.is_dir():
                raise RestoreFailed("The folder for restored files can\u2019t be used.", "io_error")
            when = timestamp(entry["completed_at"]) or timestamp(found.get("createdTime")) or time.time()
            final = name if own_name and not os.path.lexists(self.destination / name) else free_name(self.destination, name, when)

            def check():
                try:
                    self.check()
                except BaseException:
                    plain.unlink(missing_ok=True)  # First, because removing many files can outlast this program.
                    raise
            result = Restore(entry, self.folders, check, self.progress).run(self.destination, final)
            return {**result, "name": name, "folder": final, "inside": self.destination.name, "path": str(self.destination / final),
                    "left_out": left_out, "linked_git": (self.destination / final / ".git").is_file()}
        finally:
            try:
                self.folders.remove(work)
            except OSError:
                pass  # Its note stays, so the next start removes it.

    def download(self, client, file_id, target, size, expected):
        digest, progress = hashlib.sha256(), self.progress

        class Hashed:
            def write(self, block):
                digest.update(block)
                output.write(block)
        with open(target, "xb") as output:
            received = client.download(file_id, Hashed(), lambda done: progress("downloading_copy", min(1, done / max(1, size))))
        if received != size or expected and digest.hexdigest() != expected:
            raise damaged("The downloaded copy doesn\u2019t match what Google Drive reports.", "checksum_failed")

    def opened(self, plain, record):
        """Check the decrypted archive, and describe it in the way restore_engine expects."""
        whole, archive = hashlib.sha256(), hashlib.sha256()
        with open(plain, "rb") as source:
            label = split_label(source)
            start = source.tell()
            source.seek(0)
            whole.update(source.read(start))
            while block := source.read(1024 ** 2):
                self.check()
                whole.update(block)
                archive.update(block)
        known = {**label, **{name: value for name, value in record.items() if value is not None}}
        if known.get("archive_sha256") not in (None, archive.hexdigest()):
            raise damaged("This copy doesn\u2019t contain the backup it was made from.", "checksum_failed")
        signature, left_out = known.get("content_signature"), known.get("left_out")
        entry = {"archive": str(plain), "sha256": whole.hexdigest(), "completed_at": known.get("backup_at"),
                 "content_signature": signature if isinstance(signature, str) else None,
                 **{name: known[name] if type(known.get(name)) is int and known[name] >= 0 else 0
                    for name in ("source_bytes", "source_files")}}
        name = label.get("name") if usable_name(label.get("name")) else self.root_name(plain)
        left_out = [{"path": str(item["path"]), "rebuild": str(item.get("rebuild", ""))} for item in left_out or []
                    if isinstance(item, dict) and "path" in item]
        return entry, name, left_out

    @staticmethod
    def root_name(plain):
        try:
            with tarfile.open(plain, "r|gz") as archive:
                first = archive.next()
        except (tarfile.TarError, EOFError, OSError):
            first = None
        return first.name if first and usable_name(first.name) else "Restored folder"
