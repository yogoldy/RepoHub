"""Keep one encrypted copy per chosen folder in Google Drive, and never risk the last good one.

The rules, and every deletion with its guard, are explained in docs/DRIVE_COPIES_SAFETY.md. This module
reads the backup records but never writes them, and it never touches an iCloud archive.
"""
import contextlib
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time

from content_checks import low_priority
from drive_client import CHUNK_BYTES, FOLDER_TYPE, PAUSES, DriveError
from restore_engine import RestoreFailed, SPACE_RESERVE, download
from restore_service import timestamp, utc
from saved_files import atomic_json

DAY = 86400
CHECKSUM_WAIT_SECONDS = 600
LATE_FILE_SECONDS = 8 * DAY  # An upload session lasts a week. After this its file can't appear any more.
HOLD_SECONDS = 6 * 3600  # Before trying again when waiting alone doesn't help.
HELD = {"no_room", "damaged", "refused", "mac_full", "key_changed", "archive_changed"}
WHOLE_ACCOUNT = {"offline", "signed_out", "wrong_account"}
DRIVE_MARGIN = 50 * 1024 ** 2
RECIPIENT = re.compile(r"age1pq1[02-9ac-hj-np-z]{1900,2100}")
FOLDER_NAME = "Repo Hub copies"
NOTE_NAME = "How to open these files.txt"
NOTE = r"""These files are encrypted copies made by Repo Hub, a backup app for the Mac.
Each one is a folder, packed with tar and gzip and encrypted with age (https://age-encryption.org).

To open one in Repo Hub: Settings > Google Drive copies > Restore.

To open them without Repo Hub:
1. Download the files you need. Their names don't say which folder is inside, so if you
   aren't sure, download them all. You see each folder's name when it is opened.
2. On a Mac without Repo Hub, install the free program age, version 1.3 or newer.
3. Open the app Terminal, paste all of the lines below and press Return.
4. It asks for your recovery code. Paste it and press Return. You won't see it.
5. Wait for the word OPENED. The folders are then in "Opened copies" in your home folder.

(
set -o pipefail
PATH="$PATH:/Applications/Repo Hub.app/Contents/Resources/age"
printf 'Paste your recovery code, then press Return. It stays hidden: '
read -rs CODE; echo
mkdir -p ~/"Opened copies"
for FILE in ~/Downloads/repohub-*.age; do
  OUT=~/"Opened copies/$(basename "$FILE" .age)"
  if mkdir "$OUT" && age --decrypt -i <(printf '%s\n' "$CODE") "$FILE" | tar -xpzf - -C "$OUT"
  then echo "OPENED: $(ls "$OUT")"
  else echo "NOT OPENED: $FILE"; rmdir "$OUT" 2>/dev/null
  fi
done
echo 'Finished. Look in the folder "Opened copies" in your home folder.'
)

Without the recovery code nobody can open these files.
Please don't edit, rename or move them. Repo Hub replaces them itself.
"""
NOTE_VERSION = hashlib.sha256(NOTE.encode()).hexdigest()
EARLIER_NOTES = {"33173689d5875fdec316f8ec00b7b10f705794f6216851b266e3e14be06aacb4"}
LABEL_START = b"\x1f\x8b\x08\x10\x00\x00\x00\x00\x00\x03"  # An empty gzip part whose comment is the label.
LABEL_END = b"\x00\x03\x00" + b"\x00" * 8
LABEL_BYTES = 256 * 1024


class RecordsUnreadable(Exception):
    """state.json or settings.json exists but can't be understood. Nothing may be sent or deleted."""


def key_fingerprint(recipient):
    """Tells recovery codes apart. It is made from the public key and reveals nothing about the code."""
    return hashlib.sha256(recipient.encode()).hexdigest()[:16]


def this_mac():
    """A fixed value for this Mac, so that records copied to another one are noticed."""
    identity, no_wait = (ctypes.c_ubyte * 16)(), (ctypes.c_long * 2)(0, 0)
    if ctypes.CDLL(None, use_errno=True).gethostuuid(identity, no_wait):
        raise OSError(ctypes.get_errno(), "This Mac could not be identified")
    return hashlib.sha256(b"repohub-drive:" + bytes(identity)).hexdigest()[:32]


def label_bytes(label):
    text = json.dumps(label).encode("ascii")
    if len(text) > LABEL_BYTES:
        text = json.dumps({**label, "left_out": label["left_out"][:200], "left_out_shortened": True}).encode("ascii")
    if len(text) > LABEL_BYTES:
        raise ValueError("Label too long")
    return LABEL_START + text + LABEL_END


def split_label(source):
    """Read the label at the start of an open, decrypted copy and leave the archive's own bytes to read."""
    start = source.read(len(LABEL_START))
    if start != LABEL_START:
        source.seek(0)
        return {}
    rest = source.read(LABEL_BYTES + len(LABEL_END))
    end = rest.find(b"\0")
    if end < 0 or rest[end:end + len(LABEL_END)] != LABEL_END:
        source.seek(0)
        return {}
    source.seek(len(LABEL_START) + end + len(LABEL_END))
    try:
        label = json.loads(rest[:end])
        return label if isinstance(label, dict) else {}
    except ValueError:
        return {}


def file_sha256(path, check=lambda: None):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(1024 ** 2):
            check()
            digest.update(block)
    return digest.hexdigest()


def is_ours(found, copy_id, record):
    """True only for the exact file of this exact upload, owned by the account that was asked."""
    marker = found.get("appProperties")
    return (isinstance(marker, dict) and marker.get("repohub") == "copy" and marker.get("repohub_copy") == copy_id
            and marker.get("repohub_upload") == record["upload_id"] and found.get("id") == record["file_id"]
            and found.get("ownedByMe") is True)


def same_contents(found, record):
    """True or False when Google's size and SHA-256 decide it. None when it gives no checksum."""
    if found.get("size") != str(record["size"]):
        return False
    return None if not found.get("sha256Checksum") else found["sha256Checksum"] == record["sha256"]


class Records:
    """drive/state.json, written before each step that depends on it."""
    def __init__(self, folder, mac=None):
        self.path, self.mac = Path(folder) / "state.json", mac or this_mac()
        try:
            value = json.loads(self.path.read_text())
            if value["schema"] != 1 or not isinstance(value["copies"], dict) or not isinstance(value["places"], dict):
                raise ValueError("Unknown records")
            for slot in value["copies"].values():
                for record in [slot["current"], slot["pending"], *slot["replaced"]]:
                    if record is not None and not (isinstance(record["file_id"], str) and isinstance(record["upload_id"], str)):
                        raise ValueError("Unknown record")
        except FileNotFoundError:
            value = None
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise RecordsUnreadable() from error
        if value and value.get("mac") != self.mac:
            self.set_aside("from-another-mac")
            value = None
        self.value = value or {"schema": 1, "mac": self.mac, "copies": {}, "places": {}}
        self.copies, self.places = self.value["copies"], self.value["places"]

    def set_aside(self, reason):
        os.rename(self.path, self.path.with_name(f"state-{reason}-{time.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3)}.json"))

    def save(self):
        atomic_json(self.path, self.value)


class Settings:
    """drive/settings.json: the public key, the linked accounts and each folder's choice. The app writes it."""
    def __init__(self, folder):
        try:
            value = json.loads((Path(folder) / "settings.json").read_text())
            self.accounts, self.folders = value["accounts"], value["folders"]
            # The app leaves these out until a recovery code was made and tested.
            self.recipient, self.key_id = value.get("recipient"), value.get("key_id")
            if not isinstance(self.accounts, dict) or not isinstance(self.folders, dict):
                raise ValueError("Unknown settings")
        except FileNotFoundError:
            self.recipient, self.key_id, self.accounts, self.folders = None, None, {}, {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise RecordsUnreadable() from error

    def tested_recipient(self):
        """The public key, only if it is the one whose recovery code was pasted back and tested."""
        if (not isinstance(self.recipient, str) or not RECIPIENT.fullmatch(self.recipient)
                or key_fingerprint(self.recipient) != self.key_id):
            raise DriveError("key_changed")
        return self.recipient


def unusable_archives(state_dir):
    """Checksums of archives that a practice restore couldn't restore, or None when that can't be read."""
    try:
        known = json.loads((Path(state_dir) / "unusable-archives.json").read_text())
        return set(known) if isinstance(known, list) else None
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, TypeError):
        return None


def saved_backups(state_dir):
    """The verified archives of every folder: its own, and one for each included folder or checkout."""
    try:
        index = json.loads((Path(state_dir) / "backups.json").read_text())
    except FileNotFoundError:
        return {}
    found = {}
    for key, entry in index.items():
        if key == "repohub-data":
            continue
        parts = [("", entry, entry.get("name") or key)]
        for group in ("linked", "checkouts"):
            parts += [(f"{group}/{name}", item, name) for name, item in sorted((entry.get(group) or {}).items())]
        found[key] = [{"repo_id": key, "part": part, "name": name, "source": item.get("source") if part else None, "entry": item}
                      for part, item, name in parts if item.get("sha256") and item.get("archive")]
    return found


class Copies:
    """All copies of this Mac. client(account) gives a DriveClient; report(**facts) tells the app what happens."""
    def __init__(self, state_dir, age, client, check=lambda: None, report=lambda **facts: None, clock=time.time,
                 sleep=time.sleep, mac=None):
        self.state_dir, self.age, self.make_client = Path(state_dir), Path(age), client
        self.folder = self.state_dir / "drive"
        self.outgoing = self.folder / "outgoing"
        self.outgoing.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.check, self.report, self.clock, self.sleep = check, report, clock, sleep
        self.settings, self.records = Settings(self.folder), Records(self.folder, mac)
        self.clients, self.account_problems = {}, {}
        self.backups, self.unusable = saved_backups(self.state_dir), unusable_archives(self.state_dir)
        self.sweep_outgoing()

    def sweep_outgoing(self):
        """Remove encrypted files here that a crash left behind after their record was finished with."""
        wanted = {slot["pending"]["upload_id"] + ".age" for slot in self.records.copies.values() if slot["pending"]}
        for path in self.outgoing.iterdir():
            if re.fullmatch(r"[0-9a-f]{16}\.age", path.name) and path.name not in wanted:
                path.unlink(missing_ok=True)

    def client(self, account):
        if account not in self.clients:
            self.clients[account] = self.make_client(account)
        return self.clients[account]

    # MARK: One run

    def run(self, again=False):
        """Bring every copy a step further. again also retries what would otherwise wait a while."""
        chosen = {self.slot_for(source, account): source for key, account in self.settings.folders.items()
                  for source in self.backups.get(key, [])}
        for copy_id in chosen:
            self.moved_back(self.records.copies[copy_id])
        for copy_id, slot in list(self.records.copies.items()):
            if copy_id not in chosen and (slot["pending"] or slot["replaced"] or slot.get("removing")):
                with self.problems_noted(slot, again) as wait:
                    if not wait:
                        self.remove(copy_id) if slot.get("removing") else self.wind_down(copy_id)
        for copy_id, source in chosen.items():
            with self.problems_noted(self.records.copies[copy_id], again) as wait:
                if not wait:
                    self.advance(copy_id, source)
        self.delete_moved(chosen, again)
        self.write_status()

    @staticmethod
    def identity(source, account):
        return {"account": account, **{name: source[name] for name in ("repo_id", "part", "source")}}

    def known_slot(self, source, account):
        for copy_id, slot in self.records.copies.items():
            if not slot.get("removing") and all(slot[name] == value for name, value in self.identity(source, account).items()):
                return copy_id
        return None

    def slot_for(self, source, account):
        if copy_id := self.known_slot(source, account):
            return copy_id
        identity = self.identity(source, account)
        copy_id = secrets.token_hex(6)
        self.records.copies[copy_id] = {**identity, "name": source["name"], "current": None, "pending": None,
                                        "replaced": [], "problem": None}
        self.records.save()
        return copy_id

    @contextlib.contextmanager
    def problems_noted(self, slot, again):
        """One folder's problem doesn't stop the others, unless it concerns their whole account."""
        problem = slot.get("problem") or {}
        reason = self.account_problems.get(slot["account"])
        wait = not again and problem.get("reason") in HELD and self.clock() - (timestamp(problem.get("at")) or 0) < HOLD_SECONDS
        try:
            yield wait or reason
            if wait:
                return
        except DriveError as error:
            reason = error.reason
            if reason in WHOLE_ACCOUNT:
                self.account_problems[slot["account"]] = reason
        except RestoreFailed:
            reason = "backup_not_downloaded"
        except OSError:
            reason = "mac_error"
        slot["problem"] = {"reason": reason, "at": utc(self.clock())} if reason else None
        self.records.save()

    def advance(self, copy_id, source):
        slot = self.records.copies[copy_id]
        slot["name"] = source["name"]
        if slot["pending"] and not slot["pending"]["last_piece_at"] and self.found_unusable(slot["pending"]):
            self.forget_pending(slot)  # No file can exist yet, and this one is not worth sending.
        if slot["pending"]:
            self.finish(copy_id)
        if slot["current"] and self.clock() - (timestamp(slot["current"].get("seen_at")) or 0) >= DAY:
            self.look_after_current(copy_id)
        self.delete_replaced(copy_id)
        if self.due(slot, source["entry"]):
            self.begin(copy_id, source)
            self.finish(copy_id)
            self.delete_replaced(copy_id)

    def due(self, slot, entry):
        if entry.get("unusable"):
            raise DriveError("backup_unusable")
        current = slot["current"]
        return current is None or (self.is_newer(entry, current)
                                   and (self.found_unusable(current)
                                        or self.clock() - (timestamp(current["completed_at"]) or 0) >= DAY))

    def is_newer(self, entry, current):
        """An archive with the same contents, or made again without a change, is not worth another upload."""
        changed = entry["sha256"] != current["archive_sha256"] and not (
            entry.get("content_signature") and entry["content_signature"] == current.get("content_signature"))
        return changed or current["key_id"] != self.settings.key_id

    # MARK: Making a copy

    def begin(self, copy_id, source):
        """Encrypt the verified archive into a private file. Nothing is sent yet."""
        slot, entry, client = self.records.copies[copy_id], source["entry"], self.client(self.records.copies[copy_id]["account"])
        recipient = self.settings.tested_recipient()
        expected_bytes = int(os.path.getsize(entry["archive"]) * 1.001) + 2 * LABEL_BYTES
        self.require_room(client, expected_bytes)
        if shutil.disk_usage(self.outgoing).free < expected_bytes + SPACE_RESERVE:
            raise DriveError("mac_full")
        upload_id = secrets.token_hex(8)
        left_out = entry.get("left_out") or []
        slot["pending"] = {
            "file_id": client.new_id(), "upload_id": upload_id, "ready": False, "session": None, "last_piece_at": None,
            "created_at": utc(self.clock()), "key_id": self.settings.key_id, "archive_sha256": entry["sha256"],
            "content_signature": entry.get("content_signature"), "backup_at": entry.get("completed_at"),
            "source_bytes": entry.get("source_bytes"), "source_files": entry.get("source_files"), "left_out": left_out}
        self.records.save()  # First, so that neither the file here nor the one in Drive can be forgotten.
        self.report(event="progress", repo_id=slot["repo_id"], stage="encrypting", percent=0)
        label = {"repohub_copy": 1, "name": source["name"], "part": source["part"], "left_out": left_out,
                 **{name: slot["pending"][name] for name in ("archive_sha256", "content_signature", "backup_at", "source_bytes", "source_files")}}
        with low_priority():
            size, digest = self.encrypt(entry, recipient, label_bytes(label), self.outgoing_file(slot["pending"]), slot["repo_id"])
        slot["pending"].update(size=size, sha256=digest, ready=True)
        self.records.save()

    def outgoing_file(self, record):
        if not re.fullmatch(r"[0-9a-f]{16}", record["upload_id"]):
            raise DriveError("unexpected")
        return self.outgoing / (record["upload_id"] + ".age")

    def encrypt(self, entry, recipient, label, target, repo_id):
        """Stream the archive through age. The unencrypted bytes only ever pass through memory."""
        archive = entry["archive"]
        download(archive, self.check)  # macOS may have kept it only in iCloud.
        descriptor = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as source, \
                os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as encrypted:
            process = subprocess.Popen([str(self.age), "--encrypt", "-r", recipient], stdin=subprocess.PIPE,
                                       stdout=encrypted, stderr=subprocess.DEVNULL, env={})
            finished = False
            try:
                digest, done, total = hashlib.sha256(), 0, max(1, os.fstat(source.fileno()).st_size)
                process.stdin.write(label)
                while block := source.read(1024 ** 2):
                    self.check()
                    digest.update(block)
                    process.stdin.write(block)
                    done += len(block)
                    self.report(event="progress", repo_id=repo_id, stage="encrypting", percent=min(99, 100 * done // total))
                if digest.hexdigest() != entry["sha256"]:
                    raise DriveError("archive_changed")
                process.stdin.close()
                if process.wait(timeout=300) != 0:
                    raise DriveError("encryption_failed")
                os.fsync(encrypted.fileno())
                finished = True
            except (BrokenPipeError, subprocess.TimeoutExpired):
                raise DriveError("encryption_failed") from None
            finally:
                if not finished:
                    process.kill()
                    with contextlib.suppress(OSError):
                        process.stdin.close()
                    process.wait()
                    target.unlink(missing_ok=True)
        return target.stat().st_size, file_sha256(target, self.check)

    def require_room(self, client, needed):
        """Both copies must fit. The old one is never deleted first."""
        free = client.free_bytes()
        if free is not None and free < needed + DRIVE_MARGIN:
            raise DriveError("no_room")

    def finish(self, copy_id):
        """Send what is missing, and confirm it. Safe to call again after any interruption."""
        slot = self.records.copies[copy_id]
        pending, client = slot["pending"], self.client(slot["account"])
        if not pending["ready"]:
            return self.forget_pending(slot)
        for _ in range(3):
            found = client.look(pending["file_id"])
            if found is not None:
                return self.settle(copy_id, found)
            file = self.outgoing_file(pending)
            if not file.is_file() or file.stat().st_size != pending["size"]:
                if self.may_still_arrive(pending):
                    raise DriveError("unconfirmed")
                return self.forget_pending(slot)
            if not pending["session"] and not self.open_session(copy_id, client):
                continue
            if not self.send_rest(slot, client, file):
                pending["session"] = None  # Google no longer knows it. The same id keeps this a single file.
                self.records.save()
        raise DriveError("busy")

    def may_still_arrive(self, pending):
        return bool(pending["last_piece_at"]) and self.clock() - timestamp(pending["last_piece_at"]) < LATE_FILE_SECONDS

    def open_session(self, copy_id, client):
        slot = self.records.copies[copy_id]
        pending = slot["pending"]
        try:
            self.require_room(client, pending["size"])
            pending["session"] = client.start_upload({
                "id": pending["file_id"], "name": f"repohub-{copy_id}-{pending['created_at'][:10]}.tar.gz.age",
                "parents": [self.place(slot["account"], client)], "mimeType": "application/octet-stream",
                "appProperties": {"repohub": "copy", "repohub_copy": copy_id, "repohub_upload": pending["upload_id"],
                                  "repohub_key": pending["key_id"]}}, pending["size"])
        except DriveError as error:
            if error.reason in ("no_room", "refused") and not self.may_still_arrive(pending):
                self.forget_pending(slot)  # Don't keep a large file on this Mac until there is room.
            raise
        if pending["session"] is None and client.look(pending["file_id"]) is None:
            self.forget_pending(slot)  # Google says this id is used, but there is no such file.
            raise DriveError("unexpected")
        self.records.save()
        return pending["session"] is not None

    def send_rest(self, slot, client, file):
        """Send the remaining pieces. False when the session is gone, True when Google has every byte."""
        pending, size, failures, known = slot["pending"], slot["pending"]["size"], 0, None
        with open(file, "rb") as source:
            while True:
                try:
                    position = client.upload_position(pending["session"], size) if known is None else known
                    if position is None:
                        return False
                    if position == size:
                        return True
                    source.seek(position)
                    data = source.read(CHUNK_BYTES)
                    if position + len(data) == size:
                        pending["last_piece_at"] = utc(self.clock())
                        self.records.save()  # From here on the file may exist, whatever the answer is.
                    known = client.send_piece(pending["session"], data, position, size, lambda done: self.report(
                        event="progress", repo_id=slot["repo_id"], stage="uploading", percent=min(99, 100 * done // size)))
                    if known is None:
                        return False
                    if known <= position:
                        raise DriveError("busy")
                    failures = 0
                except DriveError as error:
                    if error.reason not in ("offline", "busy") or failures >= len(PAUSES):
                        raise
                    self.sleep(PAUSES[failures])
                    failures, known = failures + 1, None  # Ask Google how much arrived before sending again.

    def settle(self, copy_id, found):
        """The pending file exists. Make it the current copy only if Google proves that it is intact."""
        slot = self.records.copies[copy_id]
        pending, client = slot["pending"], self.client(slot["account"])
        if not is_ours(found, copy_id, pending):
            self.forget_pending(slot)
            raise DriveError("unexpected")
        if found.get("trashed") is not False:
            slot["replaced"].append(pending)
            self.forget_pending(slot)
            raise DriveError("trashed")
        intact = same_contents(found, pending)
        if intact is None:
            pending.setdefault("no_checksum_since", utc(self.clock()))
            self.records.save()
            if self.clock() - timestamp(pending["no_checksum_since"]) < CHECKSUM_WAIT_SECONDS:
                raise DriveError("unconfirmed")
            intact = self.downloads_intact(client, pending)
        if not intact:
            client.delete(pending["file_id"])
            self.forget_pending(slot)
            raise DriveError("damaged")
        if slot["current"]:
            slot["replaced"].append(slot["current"])
        now = utc(self.clock())
        slot["current"] = {**{name: value for name, value in pending.items() if name not in ("session", "ready")},
                           "completed_at": now, "seen_at": now}
        slot.pop("lost", None)
        self.forget_pending(slot)
        self.report(event="saved", repo_id=slot["repo_id"])

    @staticmethod
    def downloads_intact(client, record):
        """Read the encrypted file back and hash it, for when Google doesn't give a checksum."""
        class Sink:
            digest, size = hashlib.sha256(), 0
            def write(self, block):
                self.digest.update(block)
                self.size += len(block)
        sink = Sink()
        client.download(record["file_id"], sink)
        return (sink.size, sink.digest.hexdigest()) == (record["size"], record["sha256"])

    def forget_pending(self, slot):
        """Drop the pending record, then its encrypted file on this Mac. Files in Drive are not touched."""
        pending, slot["pending"] = slot["pending"], None
        file = self.outgoing_file(pending)
        self.records.save()
        file.unlink(missing_ok=True)

    def place(self, account, client):
        """The id of the app's folder in Drive, made again if the person deleted it. It is never deleted by us."""
        saved = self.records.places.get(account)
        if saved:
            found = client.look(saved["folder"])
            if found and found.get("trashed") is False and found.get("mimeType") == FOLDER_TYPE:
                if not saved.get("note_done"):
                    self.leave_note(saved, client)
                elif saved.get("note_version") != NOTE_VERSION:
                    self.renew_note(saved, client)
                return saved["folder"]
            if found is None and not saved.get("folder_done"):
                return self.make_place(saved, client)
        existing = [item["id"] for item in client.marked("folder") if item.get("ownedByMe") is True]
        saved = {"folder": existing[0] if existing else client.new_id(), "note": client.new_id(),
                 "folder_done": bool(existing), "note_done": bool(existing)}
        self.records.places[account] = saved
        self.records.save()
        return saved["folder"] if existing else self.make_place(saved, client)

    def make_place(self, saved, client):
        client.create({"id": saved["folder"], "name": FOLDER_NAME, "mimeType": FOLDER_TYPE,
                       "appProperties": {"repohub": "folder"}})
        saved["folder_done"] = True
        self.records.save()
        self.leave_note(saved, client)
        return saved["folder"]

    def leave_note(self, saved, client):
        client.create({"id": saved["note"], "name": NOTE_NAME, "mimeType": "text/plain", "parents": [saved["folder"]],
                       "appProperties": {"repohub": "note"}}, NOTE)
        saved.update(note_done=True, note_version=NOTE_VERSION)
        self.records.save()

    def renew_note(self, saved, client):
        """Bring better instructions to a note that is still exactly as an earlier version wrote it."""
        try:
            for note in client.marked("note"):
                if note.get("ownedByMe") is True and note.get("sha256Checksum") in EARLIER_NOTES:
                    client.replace_text(note["id"], NOTE)
        except DriveError:
            return  # The earlier note works too. It never holds up a copy, and the next one tries again.
        saved["note_version"] = NOTE_VERSION
        self.records.save()

    # MARK: Looking after copies

    def look_after_current(self, copy_id):
        """Notice a copy that was deleted, put in the trash or changed in Drive. An unclear answer changes nothing."""
        slot = self.records.copies[copy_id]
        current = slot["current"]
        found = self.client(slot["account"]).look(current["file_id"])
        if found is None:
            slot.update(current=None, lost="missing")
        elif not is_ours(found, copy_id, current) or same_contents(found, current) is False:
            slot.update(current=None, lost="changed")  # Somebody else's contents now. It is never deleted.
        elif found.get("trashed") is not False:
            slot["replaced"].append(current)
            slot.update(current=None, lost="trashed")
        elif same_contents(found, current):
            current["seen_at"] = utc(self.clock())
        self.records.save()

    def delete_replaced(self, copy_id):
        """Delete older copies, only while the current one is proven to be there and usable."""
        slot = self.records.copies[copy_id]
        if not slot["replaced"] or not self.proven(copy_id):
            return
        current, client = slot["current"], self.client(slot["account"])
        for old in list(slot["replaced"]):
            if old["file_id"] != current["file_id"]:
                self.delete_file(client, copy_id, old)
            slot["replaced"].remove(old)
            self.records.save()

    def proven(self, copy_id):
        """Ask Google now whether this copy is there and intact. Its archive must be a usable one."""
        slot = self.records.copies[copy_id]
        current = slot["current"]
        if not current or self.found_unusable(current):
            return False
        found = self.client(slot["account"]).look(current["file_id"])
        return (found is not None and is_ours(found, copy_id, current) and bool(same_contents(found, current))
                and found.get("trashed") is False)

    @staticmethod
    def moved_back(slot):
        """Its folder uses this copy again. Look at it soon, because a deletion may have begun."""
        if slot.pop("moved", None) and slot["current"]:
            slot["current"]["seen_at"] = None

    def successor(self, slot, chosen):
        """The copy that takes this one's place after its folder moved to another account."""
        return next((new for new in chosen if all(self.records.copies[new][name] == slot[name]
                                                  for name in ("repo_id", "part", "source"))), None)

    def delete_moved(self, chosen, again):
        """Delete what a folder left in its earlier account, once the new account has a copy that is at least as new.

        A deletion that fails stays a move, so the new copy is proven again before every further attempt.
        """
        for copy_id, slot in list(self.records.copies.items()):
            new_id = self.successor(slot, chosen) if slot.get("moved") else None
            if new_id is None or not self.records.copies[new_id]["current"] or self.records.copies[new_id]["problem"]:
                continue
            made = [timestamp((self.records.copies[each]["current"] or {}).get("backup_at")) or 0 for each in (new_id, copy_id)]
            if made[0] < made[1]:
                continue
            with self.problems_noted(self.records.copies[new_id], again) as wait:
                proven = not wait and self.proven(new_id)
            if proven:
                with self.problems_noted(slot, again) as wait:
                    if not wait:
                        self.delete_all(copy_id)

    def found_unusable(self, record):
        """True when a practice restore could not restore the very archive this copy was made from.

        The archive may have been replaced since, so the latest backups alone can't tell.
        """
        return self.unusable is None or record["archive_sha256"] in self.unusable or any(source["entry"]["sha256"] == record["archive_sha256"] and source["entry"].get("unusable")
                   for parts in self.backups.values() for source in parts)

    @staticmethod
    def delete_file(client, copy_id, record):
        """Delete one recorded file. One that is gone or was changed by somebody is only forgotten."""
        found = client.look(record["file_id"])
        if found is None or not is_ours(found, copy_id, record):
            return
        intact = same_contents(found, record)
        if intact is None:
            raise DriveError("unconfirmed")  # It can't be told apart from a changed file now. Try again later.
        if intact:
            client.delete(record["file_id"])

    def wind_down(self, copy_id):
        """A folder that is off, or a part that is gone: settle what was started, and send nothing more."""
        slot = self.records.copies[copy_id]
        pending = slot["pending"]
        if pending:
            found = self.client(slot["account"]).look(pending["file_id"]) if pending["last_piece_at"] else None
            if found is not None:
                self.settle(copy_id, found)
            elif not self.may_still_arrive(pending):
                self.forget_pending(slot)
        self.delete_replaced(copy_id)

    def remove(self, copy_id):
        """The person chose to delete this folder's copy. Interrupted work continues in the next run."""
        self.records.copies[copy_id]["removing"] = True
        self.records.save()
        self.delete_all(copy_id)

    def delete_all(self, copy_id):
        slot = self.records.copies[copy_id]
        client = self.client(slot["account"])
        pending = slot["pending"]
        if pending:
            if pending["last_piece_at"]:
                found = client.look(pending["file_id"])
                if found is None and self.may_still_arrive(pending):
                    raise DriveError("unconfirmed")
                if found is not None and is_ours(found, copy_id, pending):
                    client.delete(pending["file_id"])
            self.forget_pending(slot)
        for old in list(slot["replaced"]):
            self.delete_file(client, copy_id, old)
            slot["replaced"].remove(old)
            self.records.save()
        if slot["current"]:
            self.delete_file(client, copy_id, slot["current"])
        del self.records.copies[copy_id]
        self.records.save()

    def of_folder(self, repo_id, account):
        """The copies of what the folder holds now. One of a part that is gone may be its last, so it isn't included."""
        return {self.known_slot(source, account) for source in self.backups.get(repo_id, [])} - {None}

    def in_use(self):
        return {copy_id for repo_id, account in self.settings.folders.items() for copy_id in self.of_folder(repo_id, account)}

    def keep(self, account):
        """The person decided to keep this account's copies: forget deletions that didn't finish."""
        for slot in self.records.copies.values():
            if slot["account"] == account:
                slot.pop("removing", None)
                slot.pop("moved", None)
        self.records.save()
        self.write_status()

    def choice_changed(self, repo_id, earlier):
        """The person turned a folder off or gave it another account. Returns False when a deletion must be tried again.

        Off deletes its copies now. After a move the earlier one stays until the new account has its own.
        """
        account = self.settings.folders.get(repo_id)
        if account is None:
            held = {(source["part"], source["source"]) for source in self.backups.get(repo_id, [])}
            moved = {copy_id for copy_id, slot in self.records.copies.items()
                     if slot.get("moved") and slot["repo_id"] == repo_id and (slot["part"], slot["source"]) in held}
            return self.remove_chosen(self.of_folder(repo_id, earlier) | moved)
        for copy_id in self.of_folder(repo_id, account):
            self.moved_back(self.records.copies[copy_id])
        if account != earlier:
            for copy_id in self.of_folder(repo_id, earlier):
                self.records.copies[copy_id]["moved"] = True
        self.records.save()
        self.write_status()
        return True

    def remove_chosen(self, copy_ids):
        """Returns True when every chosen copy is gone."""
        for copy_id in copy_ids:
            if copy_id in self.records.copies:
                self.records.copies[copy_id]["removing"] = True
        self.records.save()
        for copy_id in copy_ids:
            if slot := self.records.copies.get(copy_id):
                with self.problems_noted(slot, again=True) as wait:
                    if not wait:
                        self.remove(copy_id)
        self.write_status()
        return not any(copy_id in self.records.copies for copy_id in copy_ids)

    # MARK: Status

    def status(self):
        folders, copies = {}, []
        chosen = set()
        for key, account in self.settings.folders.items():
            sources = self.backups.get(key, [])
            pairs = [(self.slot_for(source, account), source) for source in sources]
            chosen.update(copy_id for copy_id, _ in pairs)
            folders[key] = self.folder_status(account, [(self.records.copies[copy_id], source) for copy_id, source in pairs])
        for copy_id, slot in self.records.copies.items():
            if current := slot["current"]:
                copies.append({"copy_id": copy_id, "file_id": current["file_id"], "account": slot["account"], "repo_id": slot["repo_id"],
                               "name": slot["name"], "part": slot["part"], "completed_at": current["completed_at"],
                               "backup_at": current["backup_at"], "size": current["size"], "key_id": current["key_id"],
                               "left_out": bool(current["left_out"]), "in_use": copy_id in chosen, "removing": bool(slot.get("removing")),
                               "moved": bool(slot.get("moved")) and self.successor(slot, chosen) is not None})
        return {"schema": 1, "folders": folders, "copies": sorted(copies, key=lambda item: (item["name"].casefold(), item["part"])),
                "unfinished": any(slot["pending"] or slot["replaced"] or slot.get("removing") for slot in self.records.copies.values()),
                "written_at": utc(self.clock())}

    def folder_status(self, account, pairs):
        currents = [slot["current"] for slot, _ in pairs if slot["current"]]
        problem = next((slot["problem"]["reason"] for slot, _ in pairs if slot["problem"]), None)
        state = ("no_backup" if not pairs else "saved" if len(currents) == len(pairs) else
                 "unfinished" if currents or any(slot["pending"] for slot, _ in pairs) else "waiting")
        return {"account": account, "state": state, "problem": problem,
                "lost": next((slot["lost"] for slot, _ in pairs if slot.get("lost") and not slot["current"]), None),
                "completed_at": min((item["completed_at"] for item in currents), default=None),
                "size": sum(item["size"] for item in currents),
                "newer": any(slot["current"] and self.is_newer(source["entry"], slot["current"]) for slot, source in pairs),
                "old_code": any(item["key_id"] != self.settings.key_id for item in currents),
                "left_out": any(item["left_out"] for item in currents)}

    def write_status(self):
        """For the panel. It holds no address, token or key."""
        ended = [slot for slot in self.records.copies.values() if slot.get("moved") and slot["repo_id"] not in self.settings.folders]
        for slot in ended:  # Its folder is off now, for example because the new account was unlinked. This copy just stays.
            del slot["moved"]
        if ended:
            self.records.save()
        atomic_json(self.folder / "status.json", self.status())
