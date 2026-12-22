"""Put one saved archive back into a new folder, and prove it before anyone can mistake it for done.

Everything happens in a private work folder that the app creates and writes down first. The finished
folder is moved into place in one step that fails if anything already has that name. An existing file
or folder is never opened for writing, merged, replaced or deleted, and nothing restored is ever run.
"""
import ctypes
from decimal import Decimal, InvalidOperation
import errno
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tarfile
import threading
import time
import zlib

import source_tree
from source_tree import HashingReader, READ_BYTES, hash_file, pack_directory, pack_file, pack_symlink, packed_signature
from workspace_registry import volume_uuid

WORK_NAME = re.compile(r"\.repohub-restore-[0-9a-f]{24}")
SPACE_RESERVE = 1024 ** 3  # Never fill the Mac's disk completely.
SPACE_CHECK_BYTES = 64 * 1024 ** 2
NOT_ON_THIS_MAC = 0x40000000  # SF_DATALESS in <sys/stat.h>: the file's contents are only in iCloud.


class RestoreFailed(Exception):
    """A restore that stopped. damaged means the archive itself is at fault."""
    def __init__(self, message, reason, damaged=False):
        super().__init__(message)
        self.reason, self.damaged = reason, damaged


class Cancelled(Exception):
    pass


def damaged(message, reason):
    return RestoreFailed(message, reason, damaged=True)


class WorkFolders:
    """Work folders this app made. Only a folder that still matches its note is ever deleted."""
    def __init__(self, record, writer):
        self.record, self.writer, self.lock = Path(record), writer, threading.Lock()

    def noted(self):
        try:
            value = json.loads(self.record.read_text())
            return [item for item in value if isinstance(item, dict) and isinstance(item.get("path"), str)]
        except (OSError, ValueError, TypeError):
            return []

    def note(self, path, **identity):
        with self.lock:
            others = [item for item in self.noted() if item["path"] != str(path)]
            self.writer(self.record, others + ([{"path": str(path), **identity}] if identity else []))

    def create(self, parent):
        path = Path(parent) / (".repohub-restore-" + secrets.token_hex(12))
        self.note(path, inode=None, volume=None)  # Written first, so a crash can't leave an unknown folder.
        os.mkdir(path, 0o700)
        self.note(path, inode=os.lstat(path).st_ino, volume=volume_of(path))
        return path

    def remove(self, path):
        """Delete one noted work folder, and say whether it is gone. Anything else there is left alone.

        The note stays while the folder can't be identified, for example on a drive that isn't connected.
        """
        item = next((item for item in self.noted() if item["path"] == str(path)), None)
        if item is None or not WORK_NAME.fullmatch(Path(path).name):
            return False
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            if Path(path).parent.is_dir():
                self.note(path)
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        if item.get("inode") is None:
            os.rmdir(path)  # The note was not completed, so nothing can be in it. This fails if there is.
        elif (info.st_ino, volume_of(path)) == (item["inode"], item.get("volume")):
            for directory, _, _ in os.walk(path, topdown=True):
                os.chmod(directory, 0o700)  # A restored folder may not allow deleting its own files.
            shutil.rmtree(path)
        else:
            return False
        self.note(path)
        return True

    def clean(self):
        """After a crash: remove what an interrupted restore left. Returns how many were removed."""
        removed = 0
        for item in self.noted():
            try:
                removed += self.remove(Path(item["path"]))
            except OSError:
                pass  # Its note stays, so the next start tries again.
        return removed


def volume_of(path):
    """An identity of the disk that stays the same after a restart, unlike its device number."""
    try:
        return volume_uuid(path) or None
    except OSError:
        return None


def stored_on_this_mac(path):
    return not getattr(os.stat(path), "st_flags", 0) & NOT_ON_THIS_MAC


def download(path, check, poll=0.5):
    """Wait until iCloud has put the whole archive on this Mac. Returns whether that was needed."""
    if stored_on_this_mac(path):
        return False
    failure = []
    def ask():  # Reading a file that is only in iCloud makes macOS download it, however long it takes.
        try:
            with open(path, "rb", buffering=0) as source:
                source.read(1)
        except OSError as error:
            failure.append(error)
    reader = threading.Thread(target=ask, daemon=True)
    reader.start()
    while not stored_on_this_mac(path):
        check()
        if failure or not reader.is_alive() and not stored_on_this_mac(path):
            raise RestoreFailed("iCloud couldn\u2019t download this backup. Check your connection and try again.", "download_failed")
        reader.join(poll)
    return True


class Watched:
    """A file that reports how far it was read, and stops as soon as the person cancels."""
    def __init__(self, source, check, progress):
        self.source, self.check, self.progress, self.done = source, check, progress, 0

    def read(self, size=-1):
        self.check()
        block = self.source.read(size)
        self.done += len(block)
        self.progress(self.done)
        return block


def exact_mtime(member):
    """Nanoseconds. The extended header has the exact text; tarfile itself rounds it."""
    try:
        return int(Decimal(member.pax_headers["mtime"]) * 10 ** 9)
    except (KeyError, InvalidOperation, ValueError, OverflowError):
        return int(member.mtime * 10 ** 9)


class Restore:
    def __init__(self, entry, folders, check=lambda: None, progress=lambda stage, share: None):
        """entry is the saved backup's record; check() raises Cancelled when the work must stop."""
        self.entry, self.folders, self.check, self.progress = entry, folders, check, progress
        self.archived, self.times, self.directories = {}, {}, []
        self.root_member = None
        self.simplified = 0  # Special permission bits that macOS refused.
        self.unchecked = 0

    def run(self, parent, name=None):
        """Restore into parent/name, or only prove that it can be done when no name is given."""
        parent = Path(parent)
        archive = self.entry["archive"]
        try:
            self.progress("downloading", 0)
            downloaded = download(archive, self.check)
            with open(archive, "rb", buffering=0) as source:
                self.check_checksum(source)
                self.require_space(parent, self.entry.get("source_bytes", 0) + 4096 * self.entry.get("source_files", 0))
                work = self.folders.create(parent)
                try:
                    self.unpack(source, work)
                    different_times = self.compare(work / self.root_member.name)
                    if name is not None:
                        self.move_into_place(work / self.root_member.name, parent / name)
                finally:
                    try:
                        self.folders.remove(work)
                    except OSError:
                        pass  # Its note stays, so the next start removes it. The outcome above still counts.
        except FileNotFoundError as error:
            raise RestoreFailed("This backup is no longer in the backup folder. Reopen this page.", "archive_missing") from error
        except OSError as error:
            if error.errno in (errno.ENOSPC, errno.EDQUOT):
                raise RestoreFailed("This Mac ran out of space. Nothing was kept.", "disk_full") from error
            raise RestoreFailed("macOS couldn\u2019t read or write a file: " + (error.strerror or "unknown error"), "io_error") from error
        files = [item for item in self.archived.values() if item[:1] == source_tree.FILE]
        return {"files": len(files), "entries": len(self.archived), "bytes": sum(int.from_bytes(item[5:13]) for item in files),
                "downloaded": downloaded, "different_times": different_times, "simplified_permissions": self.simplified}

    def check_checksum(self, source):
        digest = HashingReader(self.watch(source, "checking"))
        if digest.finish() != self.entry["sha256"]:
            raise damaged("This backup is damaged: its contents no longer match its recorded checksum.", "checksum_failed")

    def watch(self, source, stage):
        source.seek(0)
        size = max(1, os.fstat(source.fileno()).st_size)
        return Watched(source, self.check, lambda done: self.progress(stage, min(1, done / size)))

    @staticmethod
    def require_space(parent, needed):
        if shutil.disk_usage(parent).free < needed + SPACE_RESERVE:
            raise RestoreFailed("There isn\u2019t enough free space on this Mac for this folder.", "not_enough_space")

    def unpack(self, source, work):
        # The bytes are hashed again while they are unpacked, so what was checked is what is used.
        hashed = HashingReader(self.watch(source, "unpacking"))
        try:
            with gzip.GzipFile(fileobj=hashed, mode="rb") as plain, tarfile.open(fileobj=plain, mode="r|") as archive:
                while (member := archive.next()) is not None:
                    archive.members.clear()  # tarfile otherwise keeps a record of every file it has read.
                    self.place(archive, member, work)
        except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile) as error:
            raise damaged("This backup is damaged and can\u2019t be unpacked.", "unreadable_archive") from error
        if hashed.finish() != self.entry["sha256"]:
            raise damaged("This backup changed while it was being read. Try again.", "checksum_failed")
        if self.root_member is None:
            raise damaged("This backup is empty.", "unreadable_archive")
        recorded = self.entry.get("content_signature")
        if recorded and packed_signature(self.archived) != recorded:
            raise damaged("This backup doesn\u2019t contain what was recorded when it was made.", "contents_differ")
        for path, relative, member in reversed(self.directories):  # Last, because writing files changes them.
            self.archived[relative] = pack_directory(self.set_mode(path, member.mode))
            os.utime(path, ns=(exact_mtime(member),) * 2)

    def place(self, archive, member, work):
        """Create one entry. Its parent must be a folder made by this restore, so a link is never followed."""
        if self.root_member is None:
            if not member.isdir() or "/" in member.name or member.name in ("", ".", "..") or "\0" in member.name:
                raise damaged("This backup has an unexpected layout.", "unsafe_entry")
            self.root_member = member
            os.mkdir(work / member.name, 0o700)
            return
        root = self.root_member.name
        relative = member.name.removeprefix(root + "/")
        parts = relative.split("/")
        parent = "/".join(parts[:-1])
        if (not member.name.startswith(root + "/") or any(part in ("", ".", "..") for part in parts) or "\0" in relative
                or relative in self.archived or parent and self.archived.get(parent, b"")[:1] != source_tree.DIRECTORY):
            raise damaged("This backup contains an unsafe path. Nothing was restored.", "unsafe_entry")
        path = work / root / relative
        self.times[relative] = exact_mtime(member)
        if member.isdir():
            os.mkdir(path, 0o700)
            self.archived[relative] = pack_directory(member.mode)
            self.directories.append((path, relative, member))
        elif member.issym():
            os.symlink(member.linkname, path)
            os.chmod(path, member.mode, follow_symlinks=False)
            os.utime(path, ns=(self.times[relative],) * 2, follow_symlinks=False)
            self.archived[relative] = pack_symlink(member.mode, member.linkname)
        elif member.islnk():
            target = member.linkname.removeprefix(root + "/")
            original = self.archived.get(target, b"")
            if not member.linkname.startswith(root + "/") or original[:1] != source_tree.FILE:
                raise damaged("This backup contains an unsafe link. Nothing was restored.", "unsafe_entry")
            os.link(work / root / target, path)
            self.archived[relative] = original
        elif member.isfile():
            self.archived[relative] = self.write_file(archive.extractfile(member), member, path, self.times[relative])
        else:
            raise damaged("This backup contains an entry that isn\u2019t a file, folder or link.", "unsafe_entry")

    def write_file(self, contents, member, path, modified):
        digest = hashlib.sha256()
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb", buffering=0) as target:
            while block := contents.read(READ_BYTES):
                digest.update(block)
                view = memoryview(block)
                while view:
                    view = view[target.write(view):]
                self.unchecked += len(block)
                if self.unchecked >= SPACE_CHECK_BYTES:
                    self.unchecked = 0
                    self.require_space(path.parent, 0)
            mode = self.set_mode(target.fileno(), member.mode)
            os.utime(target.fileno(), ns=(modified, modified))
        return pack_file(mode, member.size, digest.digest())

    def set_mode(self, target, mode):
        """Set the permissions, without the rare special bits when macOS doesn't allow those."""
        try:
            os.chmod(target, mode)
        except PermissionError:
            raise
        except OSError:
            if mode <= 0o777:
                raise
            os.chmod(target, mode & 0o777)
        kept = stat.S_IMODE(os.stat(target).st_mode)  # macOS can also drop them without an error.
        if kept != mode and kept == mode & 0o777:
            self.simplified += 1
            return kept
        return mode

    def compare(self, root):
        """Read everything back. Contents, permissions, empty folders and links must all be the same."""
        entries = source_tree.tree_entries(root)
        total, done, restored, different_times = max(1, sum(entry[2] for entry in entries)), 0, {}, 0
        for relative, mode, size, modified, link in entries:
            self.check()
            permissions = stat.S_IMODE(mode)
            if stat.S_ISREG(mode):
                restored[relative] = pack_file(permissions, *hash_file(str(root / relative), root, self.check))
            elif stat.S_ISDIR(mode):
                restored[relative] = pack_directory(permissions)
            else:
                restored[relative] = pack_symlink(permissions, link)
            different_times += modified != self.times.get(relative)
            done += size
            self.progress("comparing", min(1, done / total))
        if restored != self.archived:
            raise RestoreFailed("The restored files don\u2019t match the backup. Nothing was kept.", "comparison_failed")
        return different_times

    def move_into_place(self, finished, final):
        self.check()
        folder = os.open(finished, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            rename_to_new_name(finished, final)
            # Only now: a folder that its owner may not write to can't be moved.
            self.set_mode(folder, self.root_member.mode)
            os.utime(folder, ns=(exact_mtime(self.root_member),) * 2)
        except OSError:
            if os.path.lexists(finished):
                raise
            self.simplified += 1  # The folder is in place and compared, so this is no failure.
        finally:
            os.close(folder)


def rename_to_new_name(source, target):
    """Rename that fails when the name is taken, even by an empty folder, with no moment in between."""
    rename_exclusive = 0x4  # RENAME_EXCL in <stdio.h>
    system = ctypes.CDLL(None, use_errno=True)
    if system.renamex_np(os.fsencode(source), os.fsencode(target), rename_exclusive):
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise RestoreFailed("Something with this name already exists there. Nothing was changed.", "name_taken")
        raise OSError(code, os.strerror(code))


def free_name(parent, name, when):
    """A new, readable folder name that nothing uses yet."""
    while len(os.fsencode(name)) > 220:  # A file name has at most 255 bytes, with the date.
        name = name[:-1]
    label = f"{name} from {time.strftime('%Y-%m-%d %H.%M', time.localtime(when))}"
    number = 1
    while os.path.lexists(Path(parent) / (candidate := label if number == 1 else f"{label} ({number})")):
        number += 1
    return candidate
