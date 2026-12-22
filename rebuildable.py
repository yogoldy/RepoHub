"""Find folders that a project can build again, such as node_modules, and the choice to leave them out.

Leaving something out of a backup is only safe when it can be made again. A folder therefore
qualifies only if everything below holds, and any doubt or failed question keeps it in the backup:

* it has a well-known name, and the project file that rebuilds it is beside it;
* it is a real folder, not a link;
* the Git repo it belongs to ignores it and tracks nothing in it;
* it holds no Git checkout and, at its top, no settings file or database that a person may have put there.
"""
from fnmatch import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
import unicodedata

from safe_git import run_git

KEEP_ANSWER_SECONDS = 1800  # A scan asks Git again after this, or at once when one of its files changed.
MEASURED_SECONDS = 300
REPO_KEY = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
PERSONAL = (".env*", "*.sqlite", "*.sqlite3", "*.db")
NODE_LOCKS = (("pnpm-lock.yaml", "pnpm install"), ("yarn.lock", "yarn install"), ("bun.lock", "bun install"),
              ("bun.lockb", "bun install"), ("package-lock.json", "npm install"))
PYTHON_FILES = (("uv.lock", "uv sync"), ("poetry.lock", "poetry install"), ("Pipfile.lock", "pipenv sync"),
                ("requirements.txt", "python3 -m venv {name} && {name}/bin/pip install -r requirements.txt"),
                ("pyproject.toml", "python3 -m venv {name} && {name}/bin/pip install ."))

# For each name: the files beside it that rebuild it with the command that does, what must be
# inside it to prove that a tool made it, and where that tool keeps Git checkouts of its own.
KINDS = {
    "node_modules": {"beside": (*NODE_LOCKS, ("package.json", "npm install"))},
    ".venv": {"beside": PYTHON_FILES, "inside": ("pyvenv.cfg",)},
    "venv": {"beside": PYTHON_FILES, "inside": ("pyvenv.cfg",)},
    ".build": {"beside": (("Package.swift", "swift build"),), "checkouts": ("checkouts/", "repositories/")},
    "DerivedData": {"beside": (("*.xcodeproj", "Build in Xcode"), ("*.xcworkspace", "Build in Xcode"),
                               ("Package.swift", "Build in Xcode")), "checkouts": ("SourcePackages/", "*/SourcePackages/")},
    "target": {"beside": (("Cargo.toml", "cargo build"),), "inside": (".rustc_info.json", "CACHEDIR.TAG")},
    "Pods": {"beside": (("Podfile.lock", "pod install"),), "inside": ("Manifest.lock",)},
    ".next": {"beside": tuple(("next.config." + ending, "npm run build") for ending in ("js", "mjs", "cjs", "ts"))},
}


class Chooser:
    """Decides, while a folder is being listed, which directories are left out.

    Earlier answers are used again only while the files Git's answer depends on are the same.
    """
    def __init__(self, root, answers=None, clock=time.monotonic):
        self.root, self.clock = Path(root), clock
        self.earlier, self.answers = answers or {}, {}

    def __call__(self, relative):
        """True when this directory, found below the root, is left out."""
        if relative.rpartition("/")[2] not in KINDS:
            return False
        if relative not in self.answers:
            state = self.state(relative)
            earlier = self.earlier.get(relative)
            if earlier and state and earlier[0] == state and self.clock() - earlier[1] < KEEP_ANSWER_SECONDS:
                self.answers[relative] = earlier
            else:
                self.answers[relative] = (state, self.clock(), examine(self.root, relative))
        return self.answers[relative][2] is not None

    def left_out(self):
        return [answer[2] for _, answer in sorted(self.answers.items()) if answer[2]]

    def state(self, relative):
        """Identity of every file that decides the answer, without asking Git."""
        try:
            owner = owning_repo(self.root, relative)
            if owner is None:
                return None
            folder = (self.root / relative).parent
            names = sorted(name for name, _ in KINDS[Path(relative).name]["beside"] if "*" not in name)
            watched = [folder / name for name in names]
            while True:
                watched.append(folder / ".gitignore")
                if folder == owner:
                    break
                folder = folder.parent
            watched.append(self.root / relative / ".gitignore")
            control = git_directory(owner)
            watched += [control / "index", control / "config", control / "info/exclude"]
            return [file_identity(path) for path in watched]
        except (OSError, ValueError):
            return None


def file_identity(path):
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def owning_repo(root, relative):
    """The closest folder above this one, no higher than root, that has its own Git data."""
    folder = (Path(root) / relative).parent
    while True:
        if os.path.lexists(folder / ".git"):
            return folder
        if folder == Path(root):
            return None
        folder = folder.parent


def git_directory(owner):
    control = owner / ".git"
    if stat.S_ISDIR(os.lstat(control).st_mode):
        return control
    text = control.read_bytes()[:4096].decode()
    if not text.startswith("gitdir: "):
        raise ValueError("Unrecognized Git pointer file")
    return owner / text.removeprefix("gitdir: ").strip()


def examine(root, relative):
    """What is left out and how to rebuild it, or None when this directory must be kept."""
    try:
        found = rebuilding_file(Path(root), relative)
        owner = owning_repo(root, relative)
        if not found or owner is None or not ignored_and_untracked(owner, Path(root) / relative):
            return None
        size = contents(Path(root) / relative, KINDS[Path(relative).name])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if size is None:
        return None
    file, command = found
    return {"path": relative, "files": size[0], "bytes": size[1], "rebuild": command.format(name=Path(relative).name),
            "because": f"{file} rebuilds it, Git ignores it and tracks nothing in it"}


def rebuilding_file(root, relative):
    """The project file beside this directory and its command, if a tool really made the directory."""
    path = root / relative
    kind = KINDS[path.name]
    if not stat.S_ISDIR(os.lstat(path).st_mode):
        return None
    inside = kind.get("inside")
    if inside and not any(is_file(path / name) for name in inside):
        return None
    beside = sorted(os.listdir(path.parent))
    for pattern, command in kind["beside"]:
        for name in beside:
            if fnmatch(name, pattern) and (is_file(path.parent / name) or pattern.startswith("*.") and is_folder(path.parent / name)):
                if name == "package.json":  # In a workspace the lock file is in a folder further up.
                    command = closest_lock_command(root, path.parent) or command
                return name, command
    return None


def closest_lock_command(root, folder):
    while folder != root and root in folder.parents:
        folder = folder.parent
        for name, command in NODE_LOCKS:
            if is_file(folder / name):
                return command
    return None


def is_file(path):
    identity = file_identity(path)
    return identity is not None and stat.S_ISREG(identity[1])


def is_folder(path):
    identity = file_identity(path)
    return identity is not None and stat.S_ISDIR(identity[1])


def ignored_and_untracked(owner, path):
    name = os.fsencode(path.relative_to(owner))
    # Python's own tools write a .gitignore inside the environment that ignores everything in it.
    asked = name + b"/.gitignore" if ignores_itself(path) else name
    ignored = run_git(owner, "check-ignore", "-z", "--stdin", stdin=asked + b"\0", stay_inside=True)
    if ignored.returncode != 0 or ignored.stdout != asked + b"\0":
        return False
    # The whole index, compared here: on a Mac, Git may know the same folder by other capital letters or accents.
    tracked = run_git(owner, "ls-files", "-z", stay_inside=True)
    folder = same_name(os.fsdecode(name)) + "/"
    return tracked.returncode == 0 and not any(
        (same_name(os.fsdecode(item)) + "/").startswith(folder) for item in tracked.stdout.split(b"\0") if item)


def same_name(path):
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def ignores_itself(path):
    if not is_file(path / ".gitignore"):
        return False
    lines = [line.strip() for line in (path / ".gitignore").read_bytes()[:4096].splitlines()]
    return [line for line in lines if line and not line.startswith(b"#")] == [b"*"]


def contents(path, kind):
    """(files, bytes) below path, or None when it holds something a tool would not rebuild."""
    files = size = 0
    pending = [(str(path), "")]
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as children:
            for child in children:
                relative = prefix + child.name
                if child.name == ".git" and not any(fnmatch(relative, place + "*") for place in kind.get("checkouts", ())):
                    return None
                if not prefix and any(fnmatch(child.name.lower(), pattern) for pattern in PERSONAL):
                    return None
                if child.is_dir(follow_symlinks=False):
                    pending.append((child.path, relative + "/"))
                elif child.is_file(follow_symlinks=False):
                    files += 1
                    size += child.stat(follow_symlinks=False).st_size
    return files, size


def frozen(items):
    """The same decision for every listing made for one archive."""
    return frozenset(item["path"] for item in items).__contains__


def still_rebuildable(root, items):
    """Ask everything again, just before an archive without these directories is published."""
    return all(examine(root, item["path"]) for item in items)


def summary(items):
    """What a status line needs."""
    return {"items": len(items), "files": sum(item["files"] for item in items),
            "bytes": sum(item["bytes"] for item in items),
            "rebuild": sorted({item["rebuild"] for item in items})}


class SkipChoices:
    """Which folders leave rebuildable directories out. Off unless a person turned it on."""
    def __init__(self, path, writer):
        self.path, self.writer = Path(path), writer

    def raw(self):
        if self.path.is_symlink():
            raise ValueError("The file with skip choices is redirected")
        return self.path.read_bytes() if self.path.exists() else None

    def revision(self):
        raw = self.raw()
        return hashlib.sha256(raw).hexdigest() if raw is not None else "none"

    def load(self):
        raw = self.raw()
        value = json.loads(raw) if raw is not None else []
        if not isinstance(value, list) or not all(isinstance(key, str) and REPO_KEY.fullmatch(key) for key in value):
            raise ValueError("Invalid skip choices")
        return set(value)

    def skips(self, key):
        try:
            return key in self.load()
        except (OSError, ValueError):
            return False  # An unreadable choice makes a larger, complete backup.

    def save(self, choices, revision, known):
        if (not isinstance(choices, dict) or not choices or not set(choices) <= set(known)
                or not all(type(value) is bool for value in choices.values())):
            raise ValueError("Invalid skip choices")
        if revision != self.revision():
            raise FileExistsError("This choice changed. Reopen this page before saving.")
        chosen = self.load() | {key for key, skip in choices.items() if skip}
        self.writer(self.path, sorted(chosen - {key for key, skip in choices.items() if not skip}))


class Review:
    """Measures what each folder could leave out, on request and one folder at a time."""
    def __init__(self, examine_folder, clock=time.monotonic):
        self.examine_folder, self.clock = examine_folder, clock
        self.lock, self.results, self.waiting, self.worker = threading.Lock(), {}, [], None

    def request(self, folders):
        """{key: measured items, or None while they are being measured} for {key: path}."""
        with self.lock:
            fresh = {key: result[1] for key, result in self.results.items()
                     if self.clock() - result[0] < MEASURED_SECONDS}
            self.waiting += [(key, path) for key, path in folders.items()
                             if key not in fresh and key not in [item[0] for item in self.waiting]]
            if self.waiting and not (self.worker and self.worker.is_alive()):
                self.worker = threading.Thread(target=self.measure, daemon=True)
                self.worker.start()
            return {key: fresh.get(key) for key in folders}

    def measure(self):
        while True:
            with self.lock:
                if not self.waiting:
                    self.worker = None
                    return
                key, path = self.waiting[0]
            try:
                items = self.examine_folder(path)
            except (OSError, ValueError, RuntimeError):
                items = []  # Nothing is suggested for a folder that can't be read.
            with self.lock:
                self.results[key] = (self.clock(), items)
                self.waiting.pop(0)
