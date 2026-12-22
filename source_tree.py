"""Read a folder's files and an archive's contents without holding more than needed in memory.

Entries describe names, sizes and times. Manifests describe contents: every regular file is
read and hashed, and a digest is never reused because a size or a timestamp looks the same.
"""
from array import array
import errno
import gzip
import hashlib
import json
import marshal
import os
from pathlib import Path
import re
import stat
import tarfile
import zlib

from workspace_registry import require_source

READ_BYTES = 1024 * 1024
FILE, DIRECTORY, SYMLINK = b"f", b"d", b"l"
CHECKSUM_FAILED = "Backup archive checksum failed; replacement required"


class SourceChanged(RuntimeError):
    """The source was unstable; retry without blaming or replacing its backup."""


def is_socket_or_pipe(mode):
    """Sockets and named pipes are live connection points, not data; they can't be archived or restored."""
    return stat.S_ISSOCK(mode) or stat.S_ISFIFO(mode)


class Listing(list):
    """Sorted entries. The change stamp covers the time macOS itself records for every change.

    It is kept apart from the entries because their fingerprint is saved with existing backups.
    An edit that puts back a file's size and modified time still gets a new change time.
    """
    change_stamp = None


def change_stamp(entries):
    return getattr(entries, "change_stamp", None)  # None never proves that nothing changed.


def tree_entries(root, leave_out=None):
    """Sorted (path, mode, size, modified time, link target) for everything below root.

    A directory for which leave_out(path) is true is not listed, and nothing in it is.
    """
    root = Path(root)
    for _ in range(3):
        require_source(root)
        try:
            found = sorted(walk(str(root), leave_out))
            entries = Listing(item[:5] for item in found)
            entries.change_stamp = hashlib.sha256(array("q", [item[5] for item in found]).tobytes()).hexdigest()
            return entries
        except (FileNotFoundError, NotADirectoryError):
            continue  # A build or an editor removed something between listing and reading it.
    require_source(root)  # A folder that is really gone is reported as unavailable.
    raise SourceChanged("Files are being added and removed; retry later")


def walk(base, leave_out=None):
    """Every entry below base, each with its change time last."""
    pending = [(base, "")]
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as children:
            for child in children:
                info = child.stat(follow_symlinks=False)
                mode = info.st_mode
                relative = prefix + child.name
                link = ""
                if stat.S_ISDIR(mode):
                    if leave_out and leave_out(relative):
                        continue
                    pending.append((child.path, relative + "/"))
                elif stat.S_ISLNK(mode):
                    link = os.readlink(child.path)
                elif not stat.S_ISREG(mode):
                    if is_socket_or_pipe(mode):
                        # Dev servers, Git's file-watcher and other tools leave these behind. They are
                        # skipped everywhere (archive, manifests, fingerprints) so all checks agree.
                        continue
                    raise ValueError(f"Unsupported special file: {relative}")
                yield relative, mode, info.st_size, info.st_mtime_ns, link, info.st_ctime_ns


def fingerprint(entries):
    """SHA-256 of the entries' compact JSON list, built in pieces to keep memory flat."""
    digest = hashlib.sha256(b"[")
    for start in range(0, len(entries), 4096):
        piece = json.dumps(entries[start:start + 4096], separators=(",", ":"))[1:-1]
        digest.update((("," if start else "") + piece).encode())
    digest.update(b"]")
    return digest.hexdigest()


def quick_stamp(entries):
    """Recognizes an identical listing cheaply. In-memory use only; the format may change with Python."""
    digest = hashlib.sha256((change_stamp(entries) or "").encode())
    for start in range(0, len(entries), 4096):
        digest.update(marshal.dumps(entries[start:start + 4096], 2))
    return digest.digest()


def hash_file(path, root, check=lambda: None):
    """Read one regular file completely; return its size and SHA-256 digest."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP) and Path(root).is_dir():
            raise SourceChanged("File was removed or replaced during verification") from error
        raise
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise SourceChanged("File type changed during verification")
        digest = hashlib.sha256()
        request = min(before.st_size + 1, READ_BYTES)
        while block := os.read(descriptor, request):
            digest.update(block)
            check()
        after = os.fstat(descriptor)
        if ((before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise SourceChanged("File changed during content verification")
        return before.st_size, digest.digest()
    finally:
        os.close(descriptor)


# A manifest item is packed into bytes: kind, permissions, then size and hash or the link target.
# A folder with 150,000 files needs a fraction of the memory that one dictionary per file takes.

def pack_file(mode, size, digest):
    return FILE + mode.to_bytes(4) + size.to_bytes(8) + digest


def pack_directory(mode):
    return DIRECTORY + mode.to_bytes(4)


def pack_symlink(mode, target):
    return SYMLINK + mode.to_bytes(4) + os.fsencode(target)


def unpack(item):
    kind, mode = item[:1], int.from_bytes(item[1:5])
    if kind == FILE:
        return {"mode": mode, "kind": "file", "size": int.from_bytes(item[5:13]), "sha256": item[13:].hex()}
    if kind == DIRECTORY:
        return {"mode": mode, "kind": "directory"}
    return {"mode": mode, "kind": "symlink", "target": os.fsdecode(item[5:])}


def unpack_all(packed):
    return {relative: unpack(item) for relative, item in packed.items()}


def packed_signature(packed):
    """The same value as content_signature(unpack_all(packed)), without building that dictionary."""
    digest = hashlib.sha256(b"{")
    names = sorted(packed)
    for start in range(0, len(names), 2048):
        piece = json.dumps({name: unpack(packed[name]) for name in names[start:start + 2048]},
                           sort_keys=True, separators=(",", ":"))[1:-1]
        digest.update((("," if start else "") + piece).encode())
    digest.update(b"}")
    return digest.hexdigest()


def pack_source(root, entries):
    """Hash every regular file; do not reuse digests based on size or timestamps."""
    base, result = str(root) + "/", {}
    for relative, mode, _size, _modified, link in entries:
        permissions = stat.S_IMODE(mode)
        if stat.S_ISREG(mode):
            result[relative] = pack_file(permissions, *hash_file(base + relative, root))
        elif stat.S_ISDIR(mode):
            result[relative] = pack_directory(permissions)
        else:
            result[relative] = pack_symlink(permissions, link)
    return result


class HashingReader:
    """Hash a file's raw bytes while something else reads them, so one read serves both checks."""
    def __init__(self, source):
        self.source, self.digest = source, hashlib.sha256()

    def seekable(self):
        return False

    def read(self, size=-1):
        block = self.source.read(size)
        self.digest.update(block)
        return block

    def finish(self):
        while self.read(READ_BYTES):
            pass
        return self.digest.hexdigest()


def pack_archive(path, root_name):
    """Read all stored file bytes without extracting; validate paths and link records.

    Returns the packed manifest and the SHA-256 of the archive file those bytes came from.
    """
    result, prefix = {}, root_name + "/"
    with open(path, "rb", buffering=0) as raw:
        source = HashingReader(raw)
        # gzip hands tarfile small pieces. tarfile's own "r|gz" mode copies everything one compressed
        # block expands to, again for every file, which takes minutes for very compressible folders.
        with gzip.GzipFile(fileobj=source, mode="rb") as plain, tarfile.open(fileobj=plain, mode="r|") as archive:
            while (member := archive.next()) is not None:
                archive.members.clear()  # tarfile otherwise keeps a record of every file it has read.
                if member.name == root_name and member.isdir():
                    continue
                if not member.name.startswith(prefix):
                    raise RuntimeError("Unexpected archive root")
                relative = member.name[len(prefix):]
                if not relative or ".." in relative.split("/") or relative in result:
                    raise RuntimeError("Unsafe or duplicate archive entry")
                if member.isfile():
                    digest = hashlib.sha256()
                    with archive.extractfile(member) as contents:
                        while block := contents.read(READ_BYTES):
                            digest.update(block)
                    result[relative] = pack_file(member.mode, member.size, digest.digest())
                elif member.islnk():
                    target = result.get(member.linkname[len(prefix):]) if member.linkname.startswith(prefix) else None
                    if not target or target[:1] != FILE:
                        raise RuntimeError("Invalid archive hardlink")
                    result[relative] = FILE + member.mode.to_bytes(4) + target[5:]
                elif member.isdir():
                    result[relative] = pack_directory(member.mode)
                elif member.issym():
                    result[relative] = pack_symlink(member.mode, member.linkname)
                else:
                    raise RuntimeError("Unsupported archive entry")
        return result, source.finish()


def read_archive(path, expected_hash, root_name):
    """The packed manifest of an archive whose bytes still have the recorded checksum."""
    try:
        packed, digest = pack_archive(path, root_name)
    except Exception:
        # Say "damaged" only when the bytes really differ from the verified archive.
        if hash_archive(path) != expected_hash:
            raise RuntimeError(CHECKSUM_FAILED) from None
        raise
    if digest != expected_hash:
        raise RuntimeError(CHECKSUM_FAILED)
    return packed


def hash_archive(path):
    digest = hashlib.sha256()
    with open(path, "rb", buffering=0) as source:
        while block := source.read(READ_BYTES):
            digest.update(block)
    return digest.hexdigest()


class ManifestCache:
    """Remember what a large archive contains, so a changed folder isn't compared by unpacking it again.

    The archive's own bytes are still hashed on every check. A cached manifest is used only for
    that exact archive hash, and only if it reproduces the content signature recorded when the
    archive was verified. Anything else is ignored and the archive is read again.
    """
    NAME = re.compile(r"[0-9a-f]{64}\.manifest\.gz")

    def __init__(self, directory):
        self.directory = Path(directory)

    def path(self, archive_hash):
        return self.directory / (archive_hash + ".manifest.gz")

    def load(self, archive_hash, signature):
        try:
            packed = {}
            with gzip.open(self.path(archive_hash), "rb") as source:
                while header := source.read(8):
                    name = source.read(int.from_bytes(header[:4])).decode("utf-8", "surrogateescape")
                    packed[name] = source.read(int.from_bytes(header[4:]))
            if packed_signature(packed) == signature:
                return packed
        except FileNotFoundError:
            return None
        except (OSError, EOFError, ValueError, OverflowError, MemoryError, zlib.error):
            pass
        self.path(archive_hash).unlink(missing_ok=True)  # Unusable: the archive is read again instead.
        return None

    def store(self, archive_hash, packed):
        """Best effort: a manifest that can't be saved only costs time later."""
        target = self.path(archive_hash)
        temporary = target.with_name(target.name + ".tmp")
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(temporary, "wb") as raw:
                os.fchmod(raw.fileno(), 0o600)
                with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=1, mtime=0) as output:
                    for name, item in packed.items():
                        encoded = name.encode("utf-8", "surrogateescape")
                        output.write(len(encoded).to_bytes(4) + len(item).to_bytes(4) + encoded + item)
            os.replace(temporary, target)
        except OSError:
            temporary.unlink(missing_ok=True)

    def keep_only(self, archive_hashes):
        """Forget archives that are no longer current."""
        wanted = {self.path(value).name for value in archive_hashes}
        try:
            for path in self.directory.iterdir():
                if self.NAME.fullmatch(path.name) and path.name not in wanted and not path.is_symlink():
                    path.unlink(missing_ok=True)
        except OSError:
            pass
