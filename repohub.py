#!/usr/bin/env python3
"""Local repo hub: snapshots, status JSON, and scoped JSON storage for HTML views."""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import secrets
import signal
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as StandardThreadingHTTPServer
from socketserver import TCPServer
from urllib.parse import unquote, urlparse
import urllib.request
from backup_policy import BackupScheduler, default_settings, validate_settings, power_source, project_schedule
from status_health import annotate_health, ProblemTracker, age, backup_location
from diagnostics import DiagnosticLog, diagnostic_ref
from diagnostic_export import allow_app_version
from update_evidence import update_evidence
from backup_lifecycle import BackupLifecycle
from change_evidence import ChangeEvidence
from content_checks import (CheckMemory, ERROR_RECHECK_SECONDS, RoutineChecks, check_interval, low_priority,
                            same_folder)
from backup_changes import finder_only_difference, edit_entries
from access_checks import access_failure, login_state, probe_source, probe_destination
from workspace_registry import (RESTORES_NAME, WorkspaceRegistry, missing_parent, overlaps, require_source,
                                workspace_id)
from backup_layout import BackupLayout, LayoutTransaction
from destination_policy import require_destination
from git_discovery import GitDiscovery
import outside_items
import rebuildable
from outside_items import OutsideChoices
from safe_git import run_git
from saved_files import atomic_json
from earlier_backups import EarlierBackups
from restore_service import RestoreService
from setup_service import SetupService
import source_tree
from source_tree import (SourceChanged, change_stamp, fingerprint, hash_archive as sha256, pack_archive, pack_source,
                         packed_signature, quick_stamp, tree_entries, unpack, unpack_all)
from report_preview import preview_report
from report_delivery import send_report, connection_status, delivery_status, case_path, read_private

WEB = Path(__file__).parent / "web"
NAME = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
ARCHIVE_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}\.\d{6}Z\.tar\.gz$")
LINKED = "::linked::"  # Upload-status IDs for included-folder archives.
CHECKOUT = "::checkout::"  # Upload-status IDs for included-checkout archives.
KEPT = {"linked": "linked:", "checkouts": "checkout:"}
KEPT_FIELDS = {"kind", "name", "reason", "removed_at", "keep_until"}
EDITED_RECHECK_SECONDS = 60  # A folder known to need a backup is compared again this soon after edits stop,
EDITING_RECHECK_SECONDS = 300  # or this often while they continue.
RECHECK_SHARE, LONGEST_RECHECK_SECONDS = 20, 600  # A folder that takes long to read waits longer: 20 times as long.
GIT_SECONDS, LINKED_GIT_SECONDS = 300, 60  # Oldest Git counts shown for a folder whose files didn't change.
STATUS_SECONDS = 300  # Oldest times in the saved copy of the status while nothing changes.
CLEANUP_SECONDS = 300  # Look for replaced archives this often even when no backup or upload changed.
UPLOAD_ACTIVE_SECONDS = 600  # Uploads are checked closely while they advance, and calmly after this.
KEEP_WINDOW = timedelta(days=30)  # Authorized automatic deletion window for removed outside items.


def source_unreachable(path):
    """True when an outside folder can't be reached now, as opposed to having been deleted.

    A folder on a drive under /Volumes that isn't mounted, or one that exists but can't be
    read, may come back. Its last backup must not start the deletion countdown: an
    unplugged or failed drive is exactly when that backup matters.
    """
    if not path:
        return False
    try:
        os.stat(path)
    except FileNotFoundError:
        parts = Path(path).parts
        if len(parts) > 2 and parts[1] == "Volumes":
            return not os.path.ismount(os.path.join("/", parts[1], parts[2]))
        return False
    except OSError:
        return True  # Present but unreadable (permissions, I/O error): not deleted.
    return False


def user_file(relative):
    """False for Git's own data and Finder's view files, which are not edits by a person."""
    name = relative.rpartition("/")[2]
    return name != ".DS_Store" and not name.startswith("._") and ".git" not in relative.split("/")


def set_left_out(entry, left_out):
    """Record beside the backup, also in index.json, what it doesn't contain and how to rebuild it."""
    entry.pop("left_out", None)
    if left_out:
        entry["left_out"] = left_out


def set_outside(entry, outside):
    """Record a repo's included linked folders, checkouts and kept items on its index entry."""
    for field in ("linked", "checkouts", "removed"):
        if outside.get(field):
            entry[field] = outside[field]
        else:
            entry.pop(field, None)


def first_attempts(path):
    """Saved first attempts. Anything unreadable is dropped, which costs at most one more archive."""
    try:
        saved = load_json(path, {})
        for outside in saved.values():
            for group in outside.values():
                for entry in group.values():
                    if not all(isinstance(entry[field], str) for field in ("archive", "sha256", "source")):
                        raise ValueError("Invalid first attempt")
        return saved
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


# Times and counters that advance by themselves. They are saved with the next real change.
ADVANCING = {"scan_id", "scanned_at", "scan_checked_at", "checked_at", "cloud_checked_at", "verifying", "percent"}


def lasting_values(value):
    """The same value without the fields that change even when nothing happened."""
    if isinstance(value, dict):
        return {key: lasting_values(item) for key, item in value.items() if key not in ADVANCING}
    if isinstance(value, list):
        return [lasting_values(item) for item in value]
    return value


def atomic_json_if_changed(path, value):
    try:
        if load_json(path, None) == value:
            return False
    except (ValueError, OSError):
        pass
    atomic_json(path, value)
    return True


def content_manifest(root, entries=None):
    """Hash every regular file; do not reuse digests based on size or timestamps."""
    entries = tree_entries(root) if entries is None else entries
    result = unpack_all(pack_source(root, entries))
    if entries != tree_entries(root):
        raise SourceChanged("Repo changed during content verification; retry later")
    return result


def archive_manifest(path, root_name):
    """Read all stored file bytes without extracting; validate paths and link records."""
    return unpack_all(pack_archive(path, root_name)[0])


def content_signature(manifest):
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def archive_stamp(path):
    s = Path(path).stat()
    return [s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def summarize_changes(source, saved):
    """Describe hash/path/mode differences without calling background writes user edits."""
    counts = {"finder_metadata": 0, "git_data": 0, "repo_files": 0}
    samples = {category: [] for category in counts}
    for relative in sorted(source.keys() | saved.keys()):
        if source.get(relative) == saved.get(relative):
            continue
        path = Path(relative)
        category = ("finder_metadata" if path.name == ".DS_Store" or path.name.startswith("._")
                    else "git_data" if ".git" in path.parts else "repo_files")
        counts[category] += 1
        if len(samples[category]) < 8:
            samples[category].append({"path": relative, "category": category,
                                     "change": "added" if relative not in saved else "removed" if relative not in source else "modified"})
    # Include representatives of each category so Git internals cannot hide repo files.
    examples = [item for group in samples.values() for item in group[:2]]
    extras = [item for group in samples.values() for item in group[2:]]
    examples.extend(extras[:8 - len(examples)])
    return {"counts": counts, "examples": examples}


MANIFEST_CACHE_BYTES = 4 * 1024 * 1024  # Smaller archives are quicker to read again than to remember.


def saved_manifest(root, current, manifests):
    """What the saved archive contains, from its own verified bytes."""
    recorded = current.get("content_signature")
    cacheable = manifests is not None and recorded and Path(current["archive"]).stat().st_size > MANIFEST_CACHE_BYTES
    if cacheable:
        packed = manifests.load(current["sha256"], recorded)
        if packed is not None:
            return packed
    packed = source_tree.read_archive(current["archive"], current["sha256"], Path(root).name)
    if cacheable:
        manifests.store(current["sha256"], packed)
    return packed


def list_with(root, leave_out):
    """List a folder repeatedly in the same way. Most folders leave nothing out."""
    return (lambda: tree_entries(root, leave_out)) if leave_out else (lambda: tree_entries(root))


def verify_current(root, current, manifests=None, leave_out=None):
    """Compare every source byte with the saved archive, whose own bytes are hashed every time."""
    listing = list_with(root, leave_out)
    entries = listing()
    source = pack_source(root, entries)
    source_digest = packed_signature(source)
    stamp = archive_stamp(current["archive"])
    if sha256(current["archive"]) != current["sha256"]:
        raise RuntimeError(source_tree.CHECKSUM_FAILED)
    if current.get("unusable"):
        raise RuntimeError("A practice restore found that this backup can\u2019t be restored")
    saved = None
    stored_digest = current.get("content_signature")
    if not stored_digest:
        saved = saved_manifest(root, current, manifests)
        stored_digest = packed_signature(saved)
    changes = {}
    ignored_finder_only = False
    if source_digest != stored_digest:
        if saved is None:
            saved = saved_manifest(root, current, manifests)
        # Describe only what differs; most of a large folder is the same on both sides.
        names = [name for name in source.keys() | saved.keys() if source.get(name) != saved.get(name)]
        now = {name: unpack(source[name]) for name in names if name in source}
        before = {name: unpack(saved[name]) for name in names if name in saved}
        changes = summarize_changes(now, before)
        ignored_finder_only = finder_only_difference(now, before)
    if entries != listing():
        raise SourceChanged("Files changed while verifying; retry later")
    if stamp != archive_stamp(current["archive"]):
        raise RuntimeError("Backup archive changed while verifying; retry later")
    return {"state": "matched" if source_digest == stored_digest else "different",
            "checked_at": utc_now(), "signature": fingerprint(entries),
            "change_stamp": change_stamp(entries), "archive": current["archive"], "archive_stamp": stamp,
            "content_signature": source_digest, "archive_content_signature": stored_digest,
            "changes": changes, "ignored_finder_only": ignored_finder_only,
            "backup_required": source_digest != stored_digest and not ignored_finder_only}


def cloud_status(raw):
    percent = raw.get("percent")
    progress = ({"percent": percent, "progress_source": "macOS published progress"}
                if type(percent) in (int, float) and math.isfinite(percent) and 0 <= percent <= 100 else {})
    if raw.get("ubiquitous") is True and raw.get("uploading") is True and raw.get("conflicts") is not True:
        result = {"state": "uploading", **progress}
        if raw.get("error"):
            result.update(last_error=raw["error"], error_code=raw.get("error_code"),
                          detail="macOS reports an upload in progress; it also reports: " + raw["error"])
        return result
    if raw.get("error") or raw.get("conflicts") is True:
        reason = ("connection" if raw.get("error_domain") == "NSCocoaErrorDomain" and raw.get("error_code") == 4355
                  else "storage" if raw.get("error_domain") == "NSCocoaErrorDomain" and raw.get("error_code") == 4354
                  else "conflict" if raw.get("conflicts") is True else "other")
        return {"state": "error", "detail": raw.get("error") or "iCloud has unresolved conflicts",
                "reason": reason, "error_code": raw.get("error_code")}
    if raw.get("ubiquitous") is not True:
        return {"state": "unknown", "detail": "macOS did not identify this as an iCloud item"}
    if raw.get("uploading") is True:
        return {"state": "uploading"}
    if raw.get("uploaded") is True:
        return {"state": "uploaded", "detail": "Upload confirmed by macOS"}
    if raw.get("uploaded") is False:
        return {"state": "pending", **progress}
    return {"state": "unknown", "detail": "macOS did not return upload completion"}


def git_info(root):
    # The filter check below and the status call are separate Git runs; see SECURITY.md.
    def run_with_code(*args):
        result = run_git(root, *args)
        return result.returncode, result.stdout.decode("utf-8", "replace").rstrip("\n")

    def run(*args):
        code, output = run_with_code(*args)
        return None if code else output
    if run("rev-parse", "--is-inside-work-tree") != "true":
        return {"is_git": False, "branch": None, "changed_files": None, "last_commit": None}
    # `git status` hashes modified files through any clean/smudge filter configured for them, and
    # a filter is an arbitrary command. Filters from the user's own global or system config (for
    # example Git LFS) are trusted; one in the repo's own config, including its include files, comes
    # from the repo and is not. Reading config runs nothing, so check first, across every scope
    # Git reads (including the shared and per-worktree repo files and the files they include):
    # with a repo-defined filter present, or if the answer can't be read at all, skip the probe
    # and report the counts as unknown. Submodules are ignored because their own config was not checked.
    code, listing = run_with_code("config", "--show-scope", "--get-regexp",
                                  r"^filter\..*\.(clean|smudge|process)$")
    if code == 1:
        filters_configured = False  # Git's "no match" answer
    elif code == 0:
        filters_configured = any(line.split(None, 1)[0] in ("local", "worktree", "command")
                                 for line in listing.splitlines() if line.strip())
    else:
        filters_configured = True  # Could not tell: fail closed.
    status = None if filters_configured else run("status", "--porcelain=v1", "-z", "--untracked-files=all",
                                                  "--ignore-submodules=all")
    changes = []
    records = iter(status.split("\0") if status is not None else [])
    for record in records:
        if not record:
            continue
        changes.append(record[:2])
        if record[0] in "RC" or record[1] in "RC":
            next(records, None)  # Rename/copy records have a second pathname.
    return {"is_git": True, "branch": run("branch", "--show-current") or "detached HEAD",
            "changed_files": len(changes) if status is not None else None,
            "staged_files": sum(c[0] not in " ?" for c in changes) if status is not None else None,
            "unstaged_files": sum(c[1] not in " ?" for c in changes) if status is not None else None,
            "untracked_files": changes.count("??") if status is not None else None,
            "last_commit": run("log", "-1", "--format=%cI")}


STAGING_NAME = re.compile(r"[0-9a-f]{24}\.tar\.gz")


def clear_stale_staging(staging):
    """Delete half-written archives a crash or power loss left in the staging folder.

    Backups build each archive here and move it to the backup folder only once it is
    verified, so anything still here at startup belongs to an earlier run that never
    finished. They can be many gigabytes and nothing else would ever remove them.
    Only regular files with the exact generated name are removed; anything else is left alone.
    """
    staging = Path(staging)
    if staging.is_symlink() or not staging.is_dir():
        return 0
    removed = 0
    for path in staging.iterdir():
        try:
            if STAGING_NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink():
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def exact_time(modified):
    """Store the time to the nanosecond; tarfile alone rounds it. Every tar program reads this form."""
    sign = "-" if modified < 0 else ""
    def keep(member):
        member.pax_headers = {**member.pax_headers, "mtime": sign + "%d.%09d" % divmod(abs(modified), 10 ** 9)}
        return member
    return keep


def snapshot(root, destination, staging, expected=None, after_archive=None, observe=None, source_check=None,
             leave_out=None):
    """Verify source bytes, stored archive contents, and destination checksum before publication."""
    root, destination, staging = map(Path, (root, destination, staging))
    observe = observe or (lambda stage: None)
    source_check = source_check or (lambda: None)
    source_check()
    observe("source_hashing")
    listing = list_with(root, leave_out)
    before = listing()
    if expected is not None and fingerprint(before) != expected:
        raise SourceChanged("Repo changed before the backup started; retry later")
    contents = pack_source(root, before)
    if before != listing():
        raise SourceChanged("Repo changed during content verification; retry later")
    staging.mkdir(parents=True, exist_ok=True)
    temporary = staging / (secrets.token_hex(12) + ".tar.gz")
    published = None
    try:
        observe("archive_creation")
        with tarfile.open(temporary, "w:gz", compresslevel=1, dereference=False) as archive:
            archive.add(root, arcname=root.name, recursive=False, filter=exact_time(root.stat().st_mtime_ns))
            for relative, _mode, _size, modified, _link in before:
                try:
                    archive.add(root / relative, arcname=root.name + "/" + relative, recursive=False,
                                filter=exact_time(modified))
                except (FileNotFoundError, NotADirectoryError) as error:
                    require_source(root)  # A folder that is really gone is reported as unavailable.
                    raise SourceChanged("A file was removed during the backup; retry later") from error
                archive.members.clear()  # tarfile otherwise keeps a record of every file it has written.
        if after_archive:
            after_archive()
        source_check()
        if before != listing():
            raise SourceChanged("Repo changed during the backup; no snapshot was published")
        observe("archive_verification")
        # The checksum comes from the same read that proved the contents.
        saved, digest = pack_archive(temporary, root.name)
        if pack_source(root, before) != contents:
            raise SourceChanged("Repo content changed during the backup; no snapshot was published")
        if saved != contents:
            raise RuntimeError("The new archive doesn't match the files; no snapshot was published")
        del saved
        if before != listing():
            raise SourceChanged("Repo changed during content verification; retry later")
        source_check()
        destination.mkdir(parents=True, exist_ok=True)
        filename = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S.%fZ") + ".tar.gz"
        published = destination / filename
        observe("archive_transfer")
        shutil.move(str(temporary), str(published))
        observe("destination_verification")
        if sha256(published) != digest:
            raise RuntimeError("Snapshot checksum verification failed")
        source_check()
        return {"completed_at": utc_now(), "archive": str(published), "sha256": digest,
                "signature": fingerprint(before), "change_stamp": change_stamp(before),
                "content_signature": packed_signature(contents),
                "archive_bytes": published.stat().st_size,
                "source_files": sum(stat.S_ISREG(e[1]) for e in before),
                "source_bytes": sum(e[2] for e in before if stat.S_ISREG(e[1]))}
    except BaseException:
        if published:
            published.unlink(missing_ok=True)
        raise
    finally:
        temporary.unlink(missing_ok=True)


class HelperStopping(Exception):
    """Quit was requested before this folder's archive was started."""


def listed_backups(index, paths, monitored):
    """Everything in a list of backups that can be restored: each folder, and each separate part of it."""
    found = []
    for key, current in index.items():
        parts = [("", current, "folder", paths.get(key), current.get("name") or Path(paths.get(key, key)).name)]
        for group, kind in (("linked", "linked_folder"), ("checkouts", "checkout")):
            parts += [(f"{group}/{name}", entry, kind, None, name) for name, entry in (current.get(group) or {}).items()]
        parts += [(f"removed/{item}", entry, "kept_item", None, entry["name"])
                  for item, entry in (current.get("removed") or {}).items()]
        found += [{"repo_id": key, "part": part, "name": name, "kind": kind, "entry": entry, "original": original,
                   "backup": entry["sha256"], "completed_at": entry.get("completed_at"),
                   "archive_bytes": entry.get("archive_bytes"), "source_bytes": entry.get("source_bytes"),
                   "left_out": entry.get("left_out") or [], "monitored": key in monitored}
                  for part, entry, kind, original, name in parts if entry.get("sha256") and entry.get("archive")]
    return found


class Hub:
    def __init__(self, config, owns_staging=True, starting=None):
        config = dict(config)
        self.starting = starting  # Told how far the first check is, for the app's start screen.
        self.trees, self.git_answers, self.previous_signatures, self.changing_until = {}, {}, {}, {}
        self.compare_seconds = {}  # How long the last full comparison of each folder took.
        self.deferred_since = {}  # When a folder's files first kept a backup from finishing.
        self.rescan_due = False  # Rescan was requested while another check was running.
        self.stopping = threading.Event()  # Set on quit: finish the current archive, start no other.
        self.state_dir = Path(config['state_dir']).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.saved_status = (None, 0.0)
        self.cleaned = (None, 0.0)  # What the last complete look for replaced archives covered, and when.
        self.upload_changed_at = time.monotonic()
        self.upload_check_due = threading.Event()  # Set when a new archive needs its upload confirmed.
        self.manifests = source_tree.ManifestCache(self.state_dir / "manifests")
        recovered_setup = LayoutTransaction(self.state_dir, atomic_json).recover()
        self.setup_record = load_json(self.state_dir / 'data/setup.json', {})
        if self.setup_record.get('destination'):
            config['backup_root'] = self.setup_record['destination']['path']
        self.configured = self.setup_record.get('configured', not config.get('setup_required', False))
        self.setup_recovery_required = False
        self.setup_cloud_root = config.get('_setup_test_cloud_root')
        self.config = config
        self.retention = config.get("retention", "all")
        if self.retention not in {"all", "latest"}:
            raise ValueError("Unknown backup retention policy")
        self.root = Path(config["repos_root"]).resolve() if config.get("repos_root") else None
        self.backups = Path(config["backup_root"]).resolve()
        self.state_dir = Path(config["state_dir"]).resolve()
        # Once migrated, the registry is authoritative; the legacy repo-home
        # setting must not block an unrelated saved manual selection.
        if not (self.state_dir / "data/workspace-registry.json").exists() and self.root is not None and (overlaps(self.root, self.backups) or overlaps(self.root, self.state_dir)):
            raise ValueError("Backups and app state must be outside the source repos")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.diagnostics = DiagnosticLog(self.state_dir / "diagnostics")
        if recovered_setup:
            self.diagnostics.emit('setup_recovery', result='complete')
        self.diagnostics.emit("helper_started", build_id=sha256(Path(__file__))[:16])
        removed = clear_stale_staging(self.state_dir / "staging") if owns_staging else 0
        if removed:
            self.diagnostics.emit("stale_staging_removed", files=removed, result="removed")
        self.evidence = ChangeEvidence(self.diagnostics)
        self.lifecycle = BackupLifecycle(self.diagnostics)
        self.lock = threading.RLock()
        self.scan_lock = threading.Lock()
        self.full_scan_progress_at = None
        self.backup_lock = threading.Lock()
        self.csrf = secrets.token_urlsafe(32)
        self.readiness = None
        self.readiness_running = False
        self.readiness_result = 'unchecked'
        self.check_memory = CheckMemory(self.state_dir / "content-checks.json", atomic_json)
        self.verifications = self.check_memory.load()  # Used only while folder and archive are unchanged.
        self.routine_checks = RoutineChecks()
        self.cloud_states = {}
        self.index = load_json(self.state_dir / "backups.json", {})
        self.data_dir = self.state_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.registry = WorkspaceRegistry(self.data_dir / "workspace-registry.json", self.root,
                                          (self.backups, self.state_dir,
                                           *(Path(path) for path in self.setup_record.get('previous_destinations', []))), atomic_json,
                                          config.get('sources', {'mode': 'manual', 'paths': []}))
        self.layout = BackupLayout(self.state_dir, self.backups)
        self.setup = SetupService(self, atomic_json)
        self.archive_digest = sha256
        self.discovery = GitDiscovery((self.backups, self.state_dir,
                                       *(Path(path) for path in self.setup_record.get('previous_destinations', []))),
                                      diagnostics=self.diagnostics)
        self.settings_path = self.data_dir / "settings.json"
        self.settings = validate_settings(load_json(self.settings_path, default_settings()))
        if not self.settings_path.exists():
            atomic_json(self.settings_path, self.settings)
        self.repo_settings_path = self.data_dir / "repo-settings.json"
        self.repo_settings = {key: validate_settings(value) for key, value in
                              load_json(self.repo_settings_path, {}).items()}
        if not self.repo_settings_path.exists():
            atomic_json(self.repo_settings_path, self.repo_settings)
        self.skip_choices = rebuildable.SkipChoices(self.data_dir / "skip-choices.json", atomic_json)
        self.skip_answers = {}  # Which directories each folder's last listing left out, and why.
        self.skip_review = rebuildable.Review(self.suggested_skips)
        self.outside_choices = OutsideChoices(self.data_dir / "outside-choices.json", atomic_json)
        self.outside_detected = {}
        # Included folders that were archived while their repo has never been backed up completely.
        self.first_attempts = first_attempts(self.state_dir / "first-attempts.json")
        saved_clock = load_json(self.state_dir / "schedule-clock.json", {})
        previous_times = [datetime.fromisoformat(item["completed_at"]).timestamp() for item in self.index.values()]
        self.last_periodic_at = saved_clock.get("last_periodic_at", max(previous_times, default=0))
        self.repo_periodic_at = saved_clock.get("repos", {})
        self.scheduler = BackupScheduler(time.monotonic() - max(0, time.time() - self.last_periodic_at))
        self.problem_tracker = ProblemTracker(load_json(self.state_dir / "problem-episodes.json", {}))
        self.power = "unknown"
        self.views = load_json(self.data_dir / "views.json", [])
        previous_backup = load_json(self.state_dir / "status.json", {}).get("backup", {})
        self.previous_backup_run = previous_backup.get("run_id")
        if previous_backup.get("running"):
            self.lifecycle.emit("backup_interrupted", run_id=self.previous_backup_run, reason="helper_restarted", result="unobserved_completion")
        # A failure stays visible across a restart, until that folder is backed up again.
        # One being retried when the helper stopped is still unsolved, and so is a failure of the whole run.
        failures = [item for item in (previous_backup.get("errors") or []) + (previous_backup.get("retrying") or [])
                    if isinstance(item, dict) and (item.get("repo_id") or "repo" not in item)]
        self.status = {"scanned_at": None, "repos": [], "removed": [],
                       "backup": {"running": False, **({"errors": failures} if failures else {})},
                       "repos_root": str(self.root) if self.root else None, "backup_root": str(self.backups)}
        self.earlier = EarlierBackups(self.setup_cloud_root)
        self.restores = RestoreService(
            self.state_dir, atomic_json, self.restorable_backups, config.get("restore_root") or Path.home() / RESTORES_NAME,
            self.stopping, self.diagnostics.emit, owns_work=owns_staging,
            returned=self.registry.folder_restored, tested=self.practice_result, elsewhere=self.earlier_backups)
        self.scan(deep=False)
        self.starting = None

    def repositories(self):
        return self.registry.refresh()

    def readiness_status(self):
        with self.lock:
            result = json.loads(json.dumps(self.readiness or {'checked_at':None,'sources':[], 'destination':{'state':'unchecked'},'background':{'helper':'running','login':'unknown'}}))
            result['running'] = self.readiness_running
            result['result'] = self.readiness_result
            result['notifications'] = load_json(self.state_dir/'notifications.json', {'permission':'unknown'})
            return result

    def start_readiness(self):
        with self.lock:
            if self.readiness_running:raise FileExistsError('Access check already running')
            self.readiness_running = True
            self.readiness_result = "checking"
        threading.Thread(target=self.check_readiness, daemon=True).start()
        return self.readiness_status()

    def check_readiness(self):
        started = time.monotonic()
        if not self.backup_lock.acquire(blocking=False):
            with self.lock:self.readiness_running = False;self.readiness_result = "deferred"
            self.diagnostics.emit('access_readiness', result='deferred', reason='backup_busy')
            return
        if not self.scan_lock.acquire(blocking=False):
            self.backup_lock.release()
            with self.lock:self.readiness_running = False;self.readiness_result = "deferred"
            self.diagnostics.emit('access_readiness', result='deferred', reason='scan_error')
            return
        try:
            sources = []
            for key, path in self.repositories().items():
                try:
                    self.registry.require_workspace(key, path);probe_source(path)
                    self.registry.require_workspace(key, path)
                    outcome = {'state':'accessible','operation':'source_read'}
                except OSError as error:outcome = access_failure(error,'source_read')
                sources.append({'id':key,'name':path.name, **outcome})
                self.diagnostics.emit('access_readiness', repo_ref=diagnostic_ref(key), state=outcome['state'], operation='source_read', error_code=outcome.get('error_code'),result='complete')
            try:
                # Probe the existing destination root; never create a missing mounted path.
                if self.setup_record.get('destination'):
                    require_destination(self.setup_record['destination'])
                probe_destination(self.backups if self.backups.exists() else self.backups.parent)
                destination = {'state':'accessible','operation':'destination_write'}
            except OSError as error:destination = access_failure(error,'destination_write')
            login = login_state(self.state_dir)
            with self.lock:self.readiness_result = 'complete';self.readiness = {'checked_at':utc_now(),'sources':sources,'destination':destination,'background':{'helper':'running','login':login}}
            self.diagnostics.emit('access_readiness', operation='destination_write',state=destination['state'],result='complete',error_code=destination.get('error_code'),duration_ms=(time.monotonic()-started)*1000)
        except Exception as error:
            with self.lock:self.readiness_result = 'failed'
            self.diagnostics.emit('access_readiness',result='failed',error_type=type(error).__name__)
        finally:
            self.scan_lock.release();self.backup_lock.release()
            with self.lock:self.readiness_running = False

    def workspace_status(self):
        return self.registry.status()

    def preview_workspaces(self, payload):
        if set(payload) != {"source", "revision"}:
            raise ValueError("Invalid workspace review request")
        try:
            result = self.registry.review(payload["source"], payload["revision"])
        except (ValueError, OSError):
            self.diagnostics.emit("workspace_review", result="failed")
            raise
        self.diagnostics.emit("workspace_review", result="complete", mode=payload["source"]["mode"],
                              repo_count=len(result["workspaces"]))
        return result

    def save_workspaces(self, payload):
        try:
            return self._save_workspaces(payload)
        except (ValueError, OSError):
            self.diagnostics.emit("workspace_configuration", result="failed")
            raise

    def _save_workspaces(self, payload):
        if set(payload) not in ({"source", "revision"}, {"source", "revision", "review"}):
            raise ValueError("Invalid workspace configuration request")
        if "review" in payload and (not isinstance(payload["review"], str) or not re.fullmatch(r"[0-9a-f]{64}", payload["review"])):
            raise ValueError("Review the folder selection before saving")
        if not self.backup_lock.acquire(blocking=False):
            raise FileExistsError("A backup is running. Try after it finishes.")
        try:
            if not self.scan_lock.acquire(blocking=False):
                raise FileExistsError("A scan is running. Try after it finishes.")
            try:
                result = self.registry.save(payload["source"], payload["revision"], payload.get("review"))
                self.diagnostics.emit("workspace_configuration", result="saved", mode=result["configuration"]["source"]["mode"],
                                      repo_count=sum(r["active"] for r in result["configuration"]["workspaces"]))
            finally:
                self.scan_lock.release()
        finally:
            self.backup_lock.release()
        self.scan(deep=False)
        return result

    def request_selected_action(self, action, payload):
        """Admit an explicit reviewed selection before starting any worker."""
        if action not in {"backup", "scan"} or set(payload) != {"repo_ids", "revision"}:
            raise ValueError("Choose repositories and review the selection again")
        keys = payload["repo_ids"]
        if (not isinstance(keys, list) or not keys or len(keys) > 1000
                or any(not isinstance(key, str) for key in keys)
                or len(set(keys)) != len(keys)):
            raise ValueError("Choose one or more distinct repositories")
        if not self.configured or self.setup_recovery_required:
            raise ValueError("Finish setup before starting this action")
        if not self.backup_lock.acquire(blocking=False):
            raise FileExistsError("A backup is running. Try after it finishes.")
        scan_reserved = False
        handed_off = False
        try:
            if not self.scan_lock.acquire(blocking=False):
                raise FileExistsError("A scan is running. Try after it finishes.")
            scan_reserved = True
            current = self.registry.status()
            if payload["revision"] != current["revision"]:
                raise FileExistsError("Folder selection changed. Choose repositories again.")
            sources = {row["id"]: Path(row["path"]) for row in
                       current["configuration"]["workspaces"] if row["active"]}
            for key in keys:
                if key not in sources:
                    raise ValueError("A selected repository is no longer monitored")
                if action == "backup":
                    require_source(sources[key], canonical_only=True)
                    self.registry.require_workspace(key, sources[key])
            options = {"keys": list(keys), "_lock_held": True} if action == "backup" else {
                "repo_ids": list(keys), "force": True, "_lock_held": True}
            worker = threading.Thread(target=self.backup if action == "backup" else self.scan,
                                      kwargs=options, daemon=True)
            worker.start()
            handed_off = True
        finally:
            if scan_reserved and (action == "backup" or not handed_off):
                self.scan_lock.release()
            if action == "scan" or not handed_off:
                self.backup_lock.release()
        return {"accepted": True, "repo_ids": list(keys)}

    def retry_check(self, repo_id):
        if not isinstance(repo_id, str) or repo_id not in self.repositories():
            raise ValueError("Unknown repo")
        if not self.scan_lock.acquire(blocking=False):
            raise FileExistsError("A check is already running. We'll check again on the next scan.")
        self.diagnostics.emit("scan_retry_requested", repo_ref=diagnostic_ref(repo_id), reason="manual")
        worker = threading.Thread(target=self.scan, kwargs={"force": True, "repo_id": repo_id, "_lock_held": True}, daemon=True)
        try:
            worker.start()
        except BaseException:
            self.scan_lock.release()
            raise

    def scan(self, deep=True, force=False, repo_id=None, _lock_held=False, repo_ids=None):
        if self.setup_recovery_required:
            if _lock_held:
                self.scan_lock.release()
            return
        selected_keys = set(repo_ids) if repo_ids is not None else ({repo_id} if repo_id is not None else None)
        if not _lock_held and not self.scan_lock.acquire(blocking=False):
            if force and selected_keys is None:
                self.rescan_due = True  # The check that is running now does it when it ends.
            return
        if selected_keys is None:
            force, self.rescan_due = force or self.rescan_due, False
            deep = deep or force
        scan_id, scan_started = secrets.token_hex(8), time.monotonic()
        scan_complete = False
        if selected_keys is None:
            with self.lock:
                self.full_scan_progress_at = utc_now()
        self.diagnostics.emit("scan_started", scan_id=scan_id, mode="content" if deep else "metadata", reason="forced" if force else "poll")
        try:
            previous_rows = {row["id"]: row for row in self.status["repos"]}
            rows = []
            repositories = self.repositories()
            for key, root in repositories.items():
                if self.starting is not None:
                    self.starting.update(checked=len(rows), total=len(repositories))
                if selected_keys is not None and key not in selected_keys:
                    if key in previous_rows:
                        rows.append(previous_rows[key])
                    continue
                repo_started = time.monotonic()
                verification_performed = False
                row = {"id": key, "name": root.name, "path": str(root),
                       "scan_id": scan_id, "scan_checked_at": utc_now()}
                try:
                    require_source(root, canonical_only=True)
                    if key != "repohub-data":self.registry.require_workspace(key, root)
                    entries, left_out = self.folder_listing(key, root)
                    facts, links = self.tree_facts(key, entries)
                    if left_out is not None:
                        row["left_out"] = rebuildable.summary(left_out)
                    row.update(self.git_facts(root, facts["signature"]))
                    row.update(facts)
                    row["outside"] = self.detect_outside(key, root, links)
                except Exception as e:
                    self.outside_detected.pop(key, None)
                    row["error"] = str(e)
                    if isinstance(e, OSError):
                        row["access"] = access_failure(e, "source_read")
                        row["error"] = row["access"]["detail"]
                        row["missing_parent"] = missing_parent(root)
                with self.lock:
                    row["last_backup"] = self.index.get(key)
                    row["needs_backup"] = (not row.get("last_backup")
                                           or row.get("signature") != row["last_backup"].get("signature")
                                           or not Path(row["last_backup"]["archive"]).is_file())
                current = row["last_backup"]
                row["verification"] = {"state": "checking"}
                if current and not row.get("error"):
                    row["verification"], verification_performed = self.compare_contents(
                        key, root, row, current, deep, force)
                if row["verification"]["state"] == "matched":
                    # Timestamps/sizes of directories are hints, not content differences.
                    # This cached receipt is bound to the current tree and archive above.
                    row["needs_backup"] = False
                if row["verification"]["state"] == "different":
                    row["needs_backup"] = row["verification"].get("backup_required", True)
                if row["verification"]["state"] == "error":
                    row["needs_backup"] = True
                if current and not self.layout.contains(key, current['archive']):
                    row['needs_backup'] = True
                    row['verification'] = {'state': 'missing'}
                if not row.get("error"):
                    included = self.included_state(key, root, current, deep, force)
                    if any(included.values()):
                        row["included_folders"] = included
                        if included["pending"]:
                            row["needs_backup"] = True
                            row["linked_pending"] = True
                with self.lock:
                    if not row["needs_backup"] and row["verification"]["state"] in ("matched", "different"):
                        self.deferred_since.pop(key, None)  # The files settled and are backed up after all.
                    row["backup_deferred_since"] = self.deferred_since.get(key)
                row["cloud"] = self.cloud_for(key, current)
                self.evidence.repo_checked(row, scan_id, (time.monotonic() - repo_started) * 1000, not verification_performed)
                rows.append(row)
                # Publish only completed checks; never refresh the timestamps of
                # other folders while a slow source is still being examined.
                with self.lock:
                    if selected_keys is None:
                        self.full_scan_progress_at = utc_now()
                    current_rows = self.status["repos"]
                    for index, current_row in enumerate(current_rows):
                        if current_row["id"] == key:
                            current_rows[index] = row
                            break
                    else:
                        current_rows.append(row)
            removed = self.removed_folders()  # Looks at the disk, so not while others wait for the status.
            with self.lock:
                self.scheduler.observe(rows, time.monotonic())
                self.status.update({"scan_id": scan_id, "repos": rows, "removed": removed,
                                    "source_home_state": self.registry.home_state,
                                    "source_mode": self.registry.value["source"]["mode"],
                                    "repos_root": self.registry.value["source"].get("home"),
                                    "workspace_sources": [{"id": row["id"], "path": row["path"]} for row in rows]})
                if selected_keys is None:
                    self.status["scanned_at"] = utc_now()
                self.retire_unmonitored_failures(rows)
                if selected_keys is None:
                    self.forget_unmonitored(rows)
                self.status["verifying"] = None
                self.persist_status()
                scan_complete = True
        finally:
            self.diagnostics.emit("scan_finished", scan_id=scan_id, result="complete" if scan_complete else "failed",
                                  duration_ms=(time.monotonic() - scan_started) * 1000)
            with self.lock:
                self.status["verifying"] = None
                if selected_keys is None:
                    self.full_scan_progress_at = None
            self.scan_lock.release()
        if self.rescan_due and not self.stopping.is_set():
            self.scan(force=True)

    def compare_contents(self, key, root, row, current, deep, force):
        """What is known about the saved backup's contents, and whether they were read again for it.

        An unchanged folder keeps its last answer until its next daily check. A changed folder
        never keeps an answer that it matches.
        """
        answer = self.verifications.get(key, {})
        started = time.monotonic()
        try:
            if self.still_applies(key, answer, row, current, deep):
                if not force and not (deep and self.recheck_due(key, answer)):
                    return answer, False
                routine = not force and answer["state"] != "error"
            else:
                routine = False
                earlier = None if force else self.earlier_answer(key, row, current, answer)
                if earlier or not deep:
                    return earlier or {"state": "checking"}, False
            with self.lock:
                self.status["verifying"] = root.name
                self.persist_status()
            self.changing_until.pop(key, None)
            started = time.monotonic()
            if routine:
                with low_priority():
                    answer = self.verify_folder(key, root, current)
                self.routine_checks.finished(time.monotonic() - started, check_interval(self.config))
            else:
                answer = self.verify_folder(key, root, current)
            self.compare_seconds[key] = time.monotonic() - started
            self.remember(key, answer)
            return answer if same_folder(answer, row) else {"state": "checking"}, True
        except SourceChanged:
            self.compare_seconds[key] = time.monotonic() - started
            answer = {"state": "changing", "checked_at": utc_now(), "reason": "source_changed_during_verification"}
            self.changing_until[key] = (time.monotonic() + self.recheck_wait(key, EDITED_RECHECK_SECONDS), answer)
        except Exception as e:
            answer = {"state": "error", "checked_at": utc_now(), "error": str(e),
                      "signature": row.get("signature"), "change_stamp": row.get("change_stamp")}
            if isinstance(e, OSError):
                answer["access"] = access_failure(e, "verification_read")
                answer["error"] = answer["access"]["detail"]
            try:
                answer.update(archive=current["archive"], archive_stamp=archive_stamp(current["archive"]))
            except OSError:
                pass  # Without them the next scan tries again.
            with self.lock:
                self.verifications[key] = answer
        return answer, True

    def still_applies(self, key, answer, listing, current, deep=True):
        """True while neither the folder nor the saved archive changed since this answer."""
        if answer.get("archive") != current["archive"] or not same_folder(answer, listing):
            return False
        stamp = archive_stamp(current["archive"])
        if answer.get("archive_stamp") == stamp:
            return True
        # iCloud updates only the archive's change time when it finishes an upload. Reading the
        # archive again settles whether it is intact; the unchanged folder doesn't need it.
        if (not deep or answer.get("state") == "error" or answer.get("archive_stamp", [])[:3] != stamp[:3]
                or sha256(current["archive"]) != current["sha256"] or archive_stamp(current["archive"]) != stamp):
            return False
        self.remember(key, {**answer, "archive_stamp": stamp})
        return True

    def recheck_due(self, key, answer):
        seconds = age(answer.get("checked_at"), time.time())
        if answer["state"] == "error":
            return seconds >= ERROR_RECHECK_SECONDS
        return self.routine_checks.due(key, seconds, check_interval(self.config), self.power)

    def remember(self, key, answer):
        with self.lock:
            self.verifications[key] = answer
            self.check_memory.save(self.verifications)

    def recent_match(self, key, saved, entries):
        """The answer of a full check within the last interval that still proves this backup is current."""
        with self.lock:
            answer = self.verifications.get(key, {})
        if not (answer.get("state") == "matched" or answer.get("ignored_finder_only") is True):
            return None
        if age(answer.get("checked_at"), time.time()) >= check_interval(self.config):
            return None
        listing = {"signature": fingerprint(entries), "change_stamp": change_stamp(entries)}
        return self.verifications[key] if self.still_applies(key, answer, listing, saved) else None

    def created_match(self, key, created):
        """Remember a new archive as compared: making it read every file and every stored byte."""
        stamp = created.pop("change_stamp")  # Only for this Mac's memory, not part of the backup record.
        self.remember(key, {"state": "matched", "checked_at": utc_now(), "signature": created["signature"],
                            "change_stamp": stamp, "archive": created["archive"],
                            "archive_stamp": archive_stamp(created["archive"]),
                            "content_signature": created["content_signature"],
                            "archive_content_signature": created["content_signature"]})

    def restorable_backups(self):
        """Every saved backup, also of folders that are gone or no longer monitored."""
        with self.lock:
            index = json.loads(json.dumps({key: value for key, value in self.index.items() if key != "repohub-data"}))
            paths = {row["id"]: row["path"] for row in self.registry.value["workspaces"]}
            monitored = {row["id"] for row in self.registry.value["workspaces"] if row["active"]}
        return listed_backups(index, paths, monitored)

    def earlier_backups(self):
        """The backups in the folder that a person opened before setting up this Mac."""
        index, active = self.earlier.records()
        return [] if self.configured else listed_backups(index, {}, active)

    def earlier_status(self):
        if self.configured:
            raise FileExistsError("This Mac is already set up.")
        rows = [{**{name: item[name] for name in ("repo_id", "part", "name", "backup", "completed_at", "archive_bytes", "kind")},
                 "active": item["monitored"] and item["kind"] != "kept_item", "restore": self.restores.outcome(item)}
                for item in self.earlier_backups()]
        rows.sort(key=lambda item: (item["name"].casefold(), item["repo_id"], item["part"]))
        for row in rows:
            if row["restore"]:
                row["restore"].pop("path", None)
        return {**self.earlier.status(), "backups": rows}

    def earlier_action(self, action, payload):
        if self.configured:
            raise FileExistsError("This Mac is already set up.")
        if action == "restore":
            self.restores.start_many(payload)
        elif action == "open" and set(payload) == {"path"}:
            self.earlier.open(payload["path"])
        elif action in ("look", "stop") and not payload:
            self.earlier.look() if action == "look" else self.restores.stop_many()
        else:
            raise ValueError("Invalid request")
        return self.earlier_status()

    def practice_result(self, key, part, backup, reason):
        """Let the next check and backup know what a practice restore found. reason is None when it passed.

        A damaged backup is compared again at once. One whose checksum is right but that still can't be
        restored is marked, because comparing alone would keep calling it good. The archive stays: the
        next backup replaces it under the usual verified-and-uploaded rule.
        """
        group, _, name = part.partition("/")
        with self.lock:
            entry = self.index.get(key) or {}
            if part:
                entry = (entry.get(group) or {}).get(name) or {}
            if entry.get("sha256") != backup:
                return
            if reason:
                self.verifications.pop(key + {"linked": LINKED, "checkouts": CHECKOUT}.get(group, "") + name, None)
            unusable = reason if reason and reason != "checksum_failed" else None
            if unusable == entry.get("unusable"):
                return
            entry.pop("unusable", None)
            if unusable:
                entry["unusable"] = unusable
            self.remember_unusable(backup, bool(unusable))
            atomic_json(self.state_dir / "backups.json", self.index)

    def remember_unusable(self, backup, unusable):
        """Keep the checksums of archives that can't be restored, also after a new backup replaced them.

        A Google Drive copy made from such an archive must never be the reason to delete an earlier copy.
        """
        path = self.state_dir / "unusable-archives.json"
        try:
            known = json.loads(path.read_text())
            if not isinstance(known, list):
                return
        except FileNotFoundError:
            known = []
        except (OSError, ValueError):
            return  # Unreadable: while it is, nothing is deleted from Google Drive.
        others = [item for item in known if item != backup]
        atomic_json(path, others + ([backup] if unusable else []))

    def removed_folders(self):
        """Folders deleted from the monitored parent whose last backup is still saved."""
        return [{"id": item["id"], "name": item["name"]} for item in self.registry.removed()
                if self.index.get(item["id"])]

    def retire_unmonitored_failures(self, rows):
        """Drop recorded failures of folders that are no longer monitored. Call with self.lock held.

        Nothing else clears a failure except a later attempt: a scan that happens to look
        fine must not hide a backup that failed.
        """
        failures = self.status["backup"].get("errors")
        if failures:
            current = {row["id"] for row in rows} | {None, "repohub-data"}
            self.status["backup"]["errors"] = [item for item in failures if item.get("repo_id") in current]

    def folder_listing(self, key, root, fresh=False):
        """A folder's entries and the rebuildable directories left out of them (None when it skips nothing).

        A backup asks Git again; a scan may use an answer while nothing it depends on changed.
        """
        if key == "repohub-data" or not self.skip_choices.skips(key):
            self.skip_answers.pop(key, None)
            return tree_entries(root), None
        chooser = rebuildable.Chooser(root, None if fresh else self.skip_answers.get(key))
        entries = tree_entries(root, chooser)
        self.skip_answers[key] = chooser.answers
        return entries, chooser.left_out()

    def verify_folder(self, key, root, current, left_out=None):
        """Compare a folder with its backup, leaving out exactly what its listing left out."""
        if left_out is None:
            left_out = [answer[2] for answer in self.skip_answers.get(key, {}).values() if answer[2]]
        if left_out:
            return verify_current(root, current, self.manifests, rebuildable.frozen(left_out))
        return verify_current(root, current, self.manifests)

    @staticmethod
    def suggested_skips(root):
        chooser = rebuildable.Chooser(root)
        tree_entries(root, chooser)
        return chooser.left_out()

    def skipping_status(self, key=None):
        """What could be left out of one folder's backups, or of every folder's, and what is chosen."""
        folders = self.repositories()
        if key is not None:
            if key not in folders:
                raise ValueError("Unknown repo")
            folders = {key: folders[key]}
        chosen, measured = self.skip_choices.load(), self.skip_review.request(folders)
        rows = [{"repo_id": item, "name": root.name, "skip": item in chosen, "items": measured[item],
                 **({"total": rebuildable.summary(measured[item])} if measured[item] is not None else {})}
                for item, root in folders.items()]
        return {"folders": rows, "measuring": any(row["items"] is None for row in rows),
                "revision": self.skip_choices.revision()}

    def save_skipping(self, payload):
        if set(payload) != {"choices", "revision"}:
            raise ValueError("Invalid skip choices")
        with self.lock:
            self.skip_choices.save(payload["choices"], payload["revision"], self.repositories())
            result = {"revision": self.skip_choices.revision(), "skipping": sorted(self.skip_choices.load())}
        for key, skip in payload["choices"].items():
            self.diagnostics.emit("skip_choice", result="saved", reason="turned_on" if skip else "turned_off",
                                  repo_ref=diagnostic_ref(key))
        return result

    def tree_facts(self, key, entries):
        """What the status needs from a file listing, recalculated only when the listing changed.

        Also returns the listing's symbolic links, the only entries the outside review looks at.
        """
        stamp = quick_stamp(entries)
        remembered = self.trees.get(key)
        if not remembered or remembered[0] != stamp:
            files = [entry for entry in entries if stat.S_ISREG(entry[1])]
            latest = max((entry for entry in files if user_file(entry[0])), key=lambda entry: entry[3], default=None)
            facts = {"last_file_change": datetime.fromtimestamp(latest[3] / 1e9, timezone.utc).isoformat() if latest else None,
                     "last_changed_file": latest[0] if latest else None,
                     "files": len(files), "bytes": sum(entry[2] for entry in files),
                     "signature": fingerprint(entries), "change_stamp": change_stamp(entries),
                     "edit_signature": fingerprint(edit_entries(entries))}
            remembered = (stamp, facts, [entry for entry in entries if stat.S_ISLNK(entry[1])])
            self.trees[key] = remembered
        return remembered[1], remembered[2]

    def earlier_answer(self, key, row, current, cached):
        """The earlier "needs a backup" or "still changing" answer to keep while a folder is edited.

        Reading every byte again after each keystroke can only repeat that answer, and the
        backup itself always compares again. A "matched" answer is never kept: the first
        change after it is compared at once. Neither is one that says the project files match,
        because the edit may have been to one of them.
        """
        retry_at, changing = self.changing_until.get(key, (0, None))
        if time.monotonic() < retry_at:
            return changing
        if not (cached.get("state") == "different" and cached.get("backup_required")
                and cached["changes"]["counts"]["repo_files"] > 0
                and cached.get("archive") == current["archive"]
                and cached.get("archive_stamp") == archive_stamp(current["archive"])):
            return None
        settled = self.previous_signatures.get(key) == row.get("signature")
        seconds = age(cached.get("checked_at"), time.time())
        wait = (self.config.get("edited_recheck_seconds", EDITED_RECHECK_SECONDS) if settled else
                self.config.get("editing_recheck_seconds", EDITING_RECHECK_SECONDS))
        return cached if seconds < self.recheck_wait(key, wait) else None

    def recheck_wait(self, key, seconds):
        """How long an edited folder keeps its answer: longer for one that takes long to read.

        Without this, a large folder that some program keeps writing to is read almost without a pause.
        """
        return max(seconds, min(LONGEST_RECHECK_SECONDS, RECHECK_SHARE * self.compare_seconds.get(key, 0)))

    def git_facts(self, root, signature):
        """Branch and change counts, asked again only when a file changed or the answer is old.

        They are information only: a slow or missing Git is not a folder problem.
        """
        # A linked checkout keeps its index and branch outside the folder, so its files can't
        # show every change; ask again sooner.
        lifetime = self.config.get("git_seconds", GIT_SECONDS) if (Path(root) / ".git").is_dir() else LINKED_GIT_SECONDS
        remembered = self.git_answers.get(root)
        if remembered and remembered[0] == signature and time.monotonic() - remembered[1] < lifetime:
            return remembered[2]
        try:
            facts = git_info(root)
        except (OSError, subprocess.SubprocessError):
            facts = {"is_git": (Path(root) / ".git").exists(), "branch": None, "changed_files": None,
                     "staged_files": None, "unstaged_files": None, "untracked_files": None, "last_commit": None}
        self.git_answers[root] = (signature, time.monotonic(), facts)
        return facts

    def forget_unmonitored(self, rows):
        """Drop remembered listings of folders that are gone, and manifests of replaced archives."""
        kept, roots = {row["id"] for row in rows}, {Path(row["path"]) for row in rows}
        self.trees = {key: value for key, value in self.trees.items() if key in kept}
        self.skip_answers = {key: value for key, value in self.skip_answers.items() if key in kept}
        self.git_answers = {root: value for root, value in self.git_answers.items() if root in roots}
        self.previous_signatures = {row["id"]: row.get("signature") for row in rows}
        with self.lock:
            hashes = {entry.get("sha256") for current in self.index.values() if isinstance(current, dict)
                      for entry in [current, *(item for group in ("linked", "checkouts", "removed")
                                               for item in (current.get(group) or {}).values())]}
            known = {key: {key} | {upload_id for _, _, _, upload_id, _ in self.outside_parts(key, current)}
                     for key, current in self.index.items()}
            names = set().union(*known.values())
            self.verifications = {key: value for key, value in self.verifications.items() if key in names}
        self.manifests.keep_only(value for value in hashes if value)

    def persist_status(self):
        """Save what the next start needs. The panel always reads the live status, not this file."""
        lasting = hashlib.sha256(json.dumps(lasting_values(self.status), sort_keys=True).encode()).digest()
        now = time.monotonic()
        saved, saved_at = self.saved_status
        if lasting != saved or now - saved_at >= self.config.get("status_seconds", STATUS_SECONDS):
            atomic_json(self.state_dir / "status.json", self.status, indent=None)
            self.saved_status = (lasting, now)

    def public_status(self):
        with self.lock:
            result = json.loads(json.dumps(self.status))
            result["views"] = self.views
            result["notifications"] = load_json(self.state_dir / "notifications.json", {"permission": "unknown"})
            result["settings"] = self.settings
            result['setup'] = {'configured': self.configured,
                               'reviewed': self.setup_record.get('reviewed', False),
                               'recovery_required': self.setup_recovery_required}
            wall_now, monotonic_now = time.time(), time.monotonic()
            for row in result["repos"]:
                row["schedule_override"] = row["id"] in self.repo_settings
                row["backup_settings"] = self.repo_settings.get(row["id"], self.settings)
                row["schedule_evidence"] = project_schedule(
                    self.scheduler, self.settings, self.power, row, wall_now, monotonic_now,
                    self.last_periodic_at, self.repo_periodic_at,
                    busy=self.backup_lock.locked(), overrides=self.repo_settings)
                row["backup_location"] = backup_location(
                    row, wall_now, max(45, self.config.get("cloud_seconds", 5) * 6))
            for item in result["removed"]:
                saved = self.index.get(item["id"]) or {}
                item["archive_bytes"] = saved.get("archive_bytes")
                item["backup_location"] = backup_location(
                    {"last_backup": saved, "cloud": self.cloud_for(item["id"], saved)}, wall_now,
                    max(45, self.config.get("cloud_seconds", 5) * 6))
            if hasattr(self, "application_release"):
                result["application_release"] = dict(self.application_release)
                update = update_evidence(load_json(self.state_dir / "update-status.json", {}), self.application_release)
                result["application_update"] = update
                if update and update != getattr(self, "last_update_evidence", None):
                    self.diagnostics.emit("application_update", **update,
                                          build_id=diagnostic_ref(self.application_release["source_revision"]))
                    self.last_update_evidence = update
            result["power_source"] = self.power
            result["restore"] = self.restores.status()
            result["full_scan_progress_at"] = self.full_scan_progress_at
            result["observed_at"] = utc_now()
            result["diagnostics"] = self.diagnostics.status()
            annotate_health(result, self.config, time.time())
            result["diagnostic_observation_id"] = self.evidence.observe_status(result)
            before = json.dumps(self.problem_tracker.episodes, sort_keys=True)
            result["problems"] = self.problem_tracker.update(result, time.time())
            if before != json.dumps(self.problem_tracker.episodes, sort_keys=True):
                atomic_json(self.state_dir / "problem-episodes.json", self.problem_tracker.episodes)
            return result

    def settings_status(self):
        with self.lock:
            return {"settings": json.loads(json.dumps(self.settings)),
                    "revision": sha256(self.settings_path), "power_source": self.power}

    def save_settings(self, payload):
        value = validate_settings(payload.get("settings"))
        with self.lock:
            if payload.get("revision") != sha256(self.settings_path):
                raise FileExistsError("Settings changed. Reopen settings before saving.")
            atomic_json(self.settings_path, value)
            self.settings = value
            return self.settings_status()

    def repo_settings_status(self, key):
        with self.lock:
            if key not in self.repositories():
                raise ValueError("Unknown repository")
            return {"settings": json.loads(json.dumps(self.repo_settings.get(key, self.settings))),
                    "defaults": json.loads(json.dumps(self.settings)),
                    "override": key in self.repo_settings,
                    "revision": sha256(self.repo_settings_path),
                    "defaults_revision": sha256(self.settings_path), "power_source": self.power}

    def save_repo_settings(self, key, payload):
        if set(payload) != {"settings", "revision", "defaults_revision"}:
            raise ValueError("Invalid repository settings request")
        value = None if payload["settings"] is None else validate_settings(payload["settings"])
        with self.lock:
            self.repo_settings_status(key)  # Validate the exact current workspace ID.
            if (payload["revision"] != sha256(self.repo_settings_path)
                    or payload["defaults_revision"] != sha256(self.settings_path)):
                raise FileExistsError("Settings changed. Reopen this schedule before saving.")
            updated = dict(self.repo_settings)
            if value is None:
                updated.pop(key, None)
            else:
                updated[key] = value
            atomic_json(self.repo_settings_path, updated)
            self.repo_settings = updated
            return self.repo_settings_status(key)

    def detect_outside(self, key, root, entries):
        """Report outside items; detection never changes backup status."""
        try:
            detected = outside_items.detect(root, entries)
        except (OSError, ValueError, UnicodeError):
            self.outside_detected.pop(key, None)
            return {"state": "unavailable"}
        self.outside_detected[key] = detected
        return outside_items.counts(detected)

    def outside_status(self, key):
        with self.lock:
            if key not in self.repositories():
                raise ValueError("Unknown repository")
            detected = self.outside_detected.get(key)
            if detected is None:
                raise ValueError("Outside items have not been checked yet. Rescan this repo.")
            revision = self.outside_choices.revision()
            choices = self.outside_choices.for_repo(key, detected)
            refusals = self.inclusion_refusals(key, detected)
            kept = self.kept_items(key)
        # Sizes and Git status are measured only when the review page opens.
        return {"repo_id": key, "items": outside_items.review(detected, git_info, refusals),
                "choices": choices, "revision": revision, "kept": kept}

    def save_outside_choices(self, key, payload):
        if set(payload) != {"choices", "revision"}:
            raise ValueError("Invalid outside-item request")
        with self.lock:
            if key not in self.repositories():
                raise ValueError("Unknown repository")
            detected = self.outside_detected.get(key)
            if detected is None:
                raise FileExistsError("Outside items have not been checked yet. Rescan before saving.")
            known = {item["path"] for item in detected["links"] if item["category"] == "linked_folder"}
            outside_items.validate_repo(payload["choices"], known)
            chosen = {path for path, choice in payload["choices"]["linked_folders"].items() if choice == "include"}
            refused = self.inclusion_refusals(key, detected, chosen)
            if refused:
                path, reason = sorted(refused.items())[0]
                self.diagnostics.emit("outside_review", result="failed", reason=reason, repo_ref=diagnostic_ref(key))
                raise ValueError(outside_items.refusal_text(path, reason))
            self.outside_choices.save(key, payload["choices"], payload["revision"], known)
        self.diagnostics.emit("outside_review", result="saved", repo_ref=diagnostic_ref(key))
        return self.outside_status(key)

    def inclusion_guard(self):
        """Locations an included folder must never overlap."""
        return {"repositories": tuple(self.repositories().values()),
                "destinations": (self.backups, *(Path(path) for path in self.setup_record.get("previous_destinations", []))),
                "state": self.state_dir}

    def inclusion_refusals(self, key, detected, chosen=None):
        """Reason codes for linked folders that cannot be archived separately.

        With chosen paths, a later link to an already included folder is a duplicate.
        """
        root = self.repositories()[key]
        guard = self.inclusion_guard()
        refusals = {}
        seen = [] if chosen is not None else None
        for item in detected["links"]:
            if item["category"] != "linked_folder" or (chosen is not None and item["path"] not in chosen):
                continue
            real, reason = outside_items.inclusion_target(root / item["path"], seen=seen, **guard)
            if reason:
                refusals[item["path"]] = reason
            elif seen is not None:
                seen.append(real)
        return refusals

    def outside_plan(self, key, root, detected):
        """Included linked folders and checkouts as (group, name, source, item)."""
        choices = self.outside_choices.for_repo(key, detected)
        plan = [("linked", item["path"], Path(root) / item["path"], item)
                for item in outside_items.included_folders(detected, choices)]
        plan += [("checkouts", item["name"], Path(item["path"]), item)
                 for item in outside_items.included_checkouts(detected, choices, root)]
        return plan

    def outside_directory(self, key, group, name):
        return (self.layout.linked_directory(key, name) if group == "linked"
                else self.layout.checkout_directory(key, name))

    def outside_parts(self, key, current):
        """Archives that join the repo archive in one uploaded set."""
        parts = []
        for group, prefix, label in (("linked", LINKED, "Included folder "), ("checkouts", CHECKOUT, "Linked checkout ")):
            for name, entry in sorted(((current or {}).get(group) or {}).items()):
                parts.append((group, name, label + name, key + prefix + name, entry))
        return parts

    def kept_items(self, key):
        kept = (self.index.get(key) or {}).get("removed") or {}
        return [{"item": item, "kind": entry["kind"], "name": entry["name"], "reason": entry["reason"],
                 "removed_at": entry["removed_at"], "keep_until": entry.get("keep_until"),
                 "ref": diagnostic_ref(entry["archive"])} for item, entry in sorted(kept.items())]

    def included_state(self, key, root, current, deep=False, force=False):
        """Compare included linked folders and checkouts with their saved archives, like the repo itself.

        A different listing always needs a backup. The same listing gets the same content checks as a
        repo: daily, at once when macOS's change times differ, and whenever a person asks.
        """
        current = current or {}
        state = {"included": 0, "checkouts": 0, "pending": 0, "kept": len(current.get("removed") or {})}
        detected = self.outside_detected.get(key)
        if detected is None:
            return state
        try:
            plan = self.outside_plan(key, root, detected)
        except (OSError, ValueError):
            return state
        for group, name, source, _ in plan:
            state["included" if group == "linked" else "checkouts"] += 1
            entry = (current.get(group) or {}).get(name)
            try:
                real = source.resolve(strict=True)
                ok = bool(entry and entry.get("source") == str(real)
                          and Path(entry["archive"]).parent == self.outside_directory(key, group, name)
                          and Path(entry["archive"]).is_file())
                if ok:
                    entries = tree_entries(real)
                    listing = {"signature": fingerprint(entries), "change_stamp": change_stamp(entries)}
                    ok = listing["signature"] == entry.get("signature")
                    if ok:
                        check_id = key + (LINKED if group == "linked" else CHECKOUT) + name
                        known = check_id in self.verifications
                        answer, _ = self.compare_contents(check_id, real, listing, entry, deep, force)
                        ok = (answer["state"] == "matched" or answer.get("ignored_finder_only") is True
                              or answer["state"] == "checking" and not known)
            except (OSError, ValueError, RuntimeError, tarfile.TarError):
                ok = False
            state["pending"] += not ok
        # Saved items that are gone or no longer included move to the keep window at the next backup.
        planned = {(group, name) for group, name, _, _ in plan}
        state["pending"] += sum((group, name) not in planned for group in ("linked", "checkouts")
                                for name in (current.get(group) or {}))
        return state

    def archive_outside(self, key, root, entries, previous, run_id, observe, failures, deferred, full=True):
        """Archive included linked folders and checkouts beside the repo backup, each verified on its own.

        Returns the repo's linked, checkouts and removed maps. An item that cannot be
        archived keeps its last verified archive referenced and is reported for this
        repo. An item that is gone or no longer included moves to the keep window and
        rejoins the set if it returns.
        """
        def fail(detail):
            failures.append({"repo": root.name, "repo_id": key, "error": detail})
        previous = previous or {}
        saved = {group: dict(previous.get(group) or {}) for group in ("linked", "checkouts")}
        removed = dict(previous.get("removed") or {})
        try:
            detected = outside_items.detect(root, entries)
            plan = self.outside_plan(key, root, detected)
        except (OSError, ValueError, UnicodeError) as error:
            fail("Items outside this folder could not be checked: " + str(error))
            return {**saved, "removed": removed}
        result = {"linked": {}, "checkouts": {}}
        if plan:
            observe("included_folders")
        guard = self.inclusion_guard()
        seen = []
        for group, name, source, item in plan:
            label = ("Included folder " if group == "linked" else "Linked checkout ") + name
            kept_key = KEPT[group] + name
            earlier = saved[group].get(name) or removed.get(kept_key)
            check_id = key + (LINKED if group == "linked" else CHECKOUT) + name
            real, refusal = outside_items.inclusion_target(source, seen=seen, **guard)
            if refusal:
                self.lifecycle.emit("included_folder_refused", key=key, run_id=run_id, reason=refusal, result="not_started")
                fail(outside_items.refusal_text(name if group == "linked" else label, refusal))
                if name in saved[group]:
                    result[group][name] = saved[group][name]
                continue
            seen.append(real)
            if self.stopping.is_set():
                if name in saved[group]:
                    result[group][name] = saved[group][name]
                continue  # Quitting: keep what is saved and start no other archive.
            started = time.monotonic()
            try:
                destination = self.outside_directory(key, group, name)
                verified = None
                if (earlier and earlier.get("source") == str(real)
                        and Path(earlier["archive"]).parent == destination
                        and Path(earlier["archive"]).is_file()):
                    try:
                        verified = None if full else self.recent_match(check_id, earlier, tree_entries(real))
                        if not verified:
                            verified = verify_current(real, earlier, self.manifests)
                            self.remember(check_id, verified)
                    except SourceChanged:
                        raise
                    except (RuntimeError, tarfile.TarError):
                        verified = None  # Replace a damaged copy from the source; nothing is pruned first.
                if verified and (verified["state"] == "matched" or verified.get("ignored_finder_only") is True):
                    entry = {k: v for k, v in earlier.items() if k not in KEPT_FIELDS}
                    entry.update(signature=verified["signature"], content_signature=verified["archive_content_signature"])
                    result[group][name] = entry
                    removed.pop(kept_key, None)
                    self.lifecycle.emit("included_folder_archived", key=key, current=entry, result="reused")
                    continue

                def check_source():
                    self.registry.require_workspace(key, root)
                    if self.setup_record.get("destination"):
                        require_destination(self.setup_record["destination"])
                    LayoutTransaction.safe_target(self.backups, destination)
                    if group == "linked":
                        if os.readlink(source) != item["target"] or source.resolve() != real:
                            raise SourceChanged("An included folder's link changed during the backup")
                    elif source.resolve() != real or not (real / ".git").is_file():
                        raise SourceChanged("A linked checkout moved during the backup")
                created = snapshot(real, destination, self.state_dir / "staging", source_check=check_source)
                self.created_match(check_id, created)
                created.update(run_id=run_id, source=str(real))
                if group == "linked":
                    created["target"] = item["target"]
                result[group][name] = created
                removed.pop(kept_key, None)
                self.lifecycle.emit("included_folder_archived", key=key, current=created, result="created",
                                    bytes=created["archive_bytes"], duration_ms=(time.monotonic() - started) * 1000)
            except SourceChanged:
                self.deferred_since.setdefault(key, utc_now())
                deferred.append({"repo": root.name, "repo_id": key, "reason": "source_changed_during_verification"})
                self.lifecycle.emit("verification_deferred", key=key, run_id=run_id, stage="included_folders",
                                    reason="source_changed_during_verification", result="deferred")
                if name in saved[group]:
                    result[group][name] = saved[group][name]
            except Exception as error:
                self.lifecycle.emit("included_folder_failed", key=key, run_id=run_id, severity="error", result="failed",
                                    error_type=type(error).__name__, error_code=getattr(error, "errno", None))
                fail(label + ": " + str(error))
                if name in saved[group]:
                    result[group][name] = saved[group][name]
        # Following Git: a removed checkout or folder is not an error. Its last verified
        # archive stays in a keep window instead of being deleted immediately.
        now = datetime.now(timezone.utc)
        present = {"linked": {i["path"] for i in detected["links"] if i["category"] == "linked_folder"},
                   "checkouts": {i["name"] for i in detected["checkouts"] if i["state"] == "present"}}
        planned = {(group, name) for group, name, _, _ in plan}
        for group in ("linked", "checkouts"):
            for name, entry in saved[group].items():
                if (group, name) in planned:
                    continue
                if name not in present[group] and source_unreachable(entry.get("source")):
                    # Can't reach it right now (for example an unplugged drive): keep the last
                    # verified archive in the set, start no countdown, and report the problem.
                    result[group][name] = entry
                    label = ("Included folder " if group == "linked" else "Linked checkout ") + name
                    fail(label + " is unavailable (is its drive connected?). Its last backup is kept.")
                    self.lifecycle.emit("outside_item_unavailable", key=key, run_id=run_id, result="kept")
                    continue
                reason = "excluded" if name in present[group] else "removed"
                removed[KEPT[group] + name] = {
                    **entry, "kind": group, "name": name, "reason": reason, "removed_at": now.isoformat(),
                    "keep_until": (now + KEEP_WINDOW).isoformat() if self.retention == "latest" else None}
                self.lifecycle.emit("outside_item_kept", key=key, run_id=run_id, reason=reason, result="kept")
        return {**result, "removed": removed}

    def keep_outside_archives(self, key, previous, outside):
        """Record folder and checkout archives that were verified before the repo's own backup failed.

        Otherwise every retry would archive and upload them again. The repo's earlier archive
        stays current, nothing is pruned, and no item enters its keep window here.
        """
        if not outside:
            return
        if not previous:
            # Without a first backup there is no index entry to add them to; the next attempt reads this.
            self.first_attempts[key] = {}
            set_outside(self.first_attempts[key], outside)
            self.save_first_attempts()
            return
        updated = dict(previous)
        kept = {name: entry for name, entry in (previous.get("removed") or {}).items()
                if name in outside["removed"]}
        set_outside(updated, {**{group: {**(previous.get(group) or {}), **outside[group]}
                                 for group in ("linked", "checkouts")}, "removed": kept})
        with self.lock:
            if self.index.get(key) is not previous or updated == previous:
                return
            self.index[key] = updated
            try:
                atomic_json(self.state_dir / "backups.json", self.index)
            except OSError:
                pass  # The failure that brought us here is already being reported.

    def save_first_attempts(self):
        try:
            atomic_json(self.state_dir / "first-attempts.json", self.first_attempts)
        except OSError:
            pass  # At worst those folders are archived once more.

    def delete_kept(self, key, item_key, reason):
        """Delete one kept item's managed archives. The caller holds the backup lock."""
        with self.lock:
            current = self.index.get(key) or {}
            entry = (current.get("removed") or {}).get(item_key)
            active = entry is not None and entry["name"] in (current.get(entry["kind"]) or {})
        if entry is None:
            return 0
        if active:
            raise ValueError("This item is backed up again; nothing was removed")
        directory = self.outside_directory(key, entry["kind"], entry["name"])
        managed = Path(entry["archive"]).parent == directory
        files = []
        if managed:
            if (directory.is_symlink() or (directory.exists() and directory.resolve() != directory)
                    or self.backups not in directory.parents):
                raise ValueError("Refusing to delete outside the managed snapshot folder")
            if directory.is_dir():
                files = [p for p in directory.iterdir() if ARCHIVE_NAME.fullmatch(p.name)
                         and p.is_file() and not p.is_symlink()]
        elif reason == "user_removed":
            raise ValueError("This kept backup is in a previous destination and was left in place")
        # A kept backup in a previous destination is left in place; only its record is dropped.
        for path in files:
            path.unlink()
        if files:
            try:
                directory.rmdir()
            except OSError:
                pass
        with self.lock:
            updated = self.index.get(key)
            if updated and item_key in (updated.get("removed") or {}):
                del updated["removed"][item_key]
                if not updated["removed"]:
                    updated.pop("removed")
                atomic_json(self.state_dir / "backups.json", self.index)
                atomic_json(self.backups / "index.json", self.index)
        self.lifecycle.emit("outside_item_deleted", key=key, reason=reason if managed else "previous_destination",
                            files=len(files), result="removed" if files else "kept")
        return len(files)

    def expire_kept(self, key):
        """Delete kept items whose 30-day window has passed. The caller holds the backup lock."""
        if self.retention != "latest":
            return
        with self.lock:
            kept = dict((self.index.get(key) or {}).get("removed") or {})
        now = time.time()
        for item_key, entry in kept.items():
            try:
                until = entry.get("keep_until")
                if until and datetime.fromisoformat(until).timestamp() <= now:
                    self.delete_kept(key, item_key, "keep_window_expired")
            except Exception as error:
                self.lifecycle.transition("retention_failed", key=key, severity="error", result="deferred",
                                          error_type=type(error).__name__)

    def remove_kept(self, key, payload):
        """Remove now: delete one kept item's archives at the user's request."""
        if (set(payload) != {"item", "ref"} or not isinstance(payload["item"], str)
                or not isinstance(payload["ref"], str)):
            raise ValueError("Invalid removal request")
        if key not in self.repositories():
            raise ValueError("Unknown repository")
        if not self.backup_lock.acquire(blocking=False):
            raise FileExistsError("A backup is running. Try again after it finishes.")
        try:
            with self.lock:
                entry = ((self.index.get(key) or {}).get("removed") or {}).get(payload["item"])
            if entry is None or diagnostic_ref(entry["archive"]) != payload["ref"]:
                raise FileExistsError("This item changed. Reopen this page before removing it.")
            self.delete_kept(key, payload["item"], "user_removed")
        finally:
            self.backup_lock.release()
        return self.outside_status(key)

    def automatic_tick(self):
        if not self.configured or self.setup_recovery_required:
            return
        self.diagnostics.heartbeat(repo_count=len(self.status["repos"]),
                                   scan_running=self.scan_lock.locked(),
                                   backup_running=self.backup_lock.locked())
        source = power_source()
        with self.lock:
            self.power = source
            rows = json.loads(json.dumps(self.status["repos"]))
            # Wall-clock cadence survives sleep/restarts; edit quiet periods use monotonic time.
            self.scheduler.last_periodic = time.monotonic() - max(0, time.time() - self.last_periodic_at)
            self.scheduler.periodic = {key: time.monotonic() - max(0, time.time() - timestamp)
                                       for key, timestamp in self.repo_periodic_at.items()}
            plan = self.scheduler.plan(self.settings, source, rows, time.monotonic(), self.repo_settings)
            plan_run_id = secrets.token_hex(12) if plan else None
            self.lifecycle.schedule(self.scheduler, self.settings, source, rows, time.monotonic(), self.repo_settings, plan, run_id=plan_run_id)
            policies = [self.repo_settings.get(row["id"], self.settings).get(source) for row in rows]
            self.status["schedule"] = {"paused": source == "unknown" or not any(
                policy and (policy["frequency_minutes"] or policy["after_edits"]) for policy in policies)}
        attempted = []
        if plan and self.backup(keys=plan["keys"], reason=plan["reason"], expected_power=source,
                                attempted_keys=attempted, run_id=plan_run_id):
            with self.lock:
                completed = dict(plan)
                completed["keys"] = attempted
                unsettled = self.unsettled_repo_ids()
                # A failed or deferred repo keeps its old timer so it retries soon, not an interval later.
                completed["periodic_keys"] = [key for key in plan.get("periodic_keys", [])
                                              if key in attempted and key not in unsettled]
                self.scheduler.completed(completed, rows, time.monotonic())
                if completed["periodic_keys"]:
                    self.record_periodic_clock(completed["periodic_keys"])

    def unsettled_repo_ids(self):
        """Repos whose latest backup run failed or was deferred. Call with self.lock held."""
        backup = self.status.get("backup") or {}
        return {item.get("repo_id") for item in (backup.get("errors") or []) + (backup.get("deferred") or [])
                if item.get("repo_id")}

    def record_periodic_clock(self, keys=None):
        now = time.time()
        if keys is None:
            self.last_periodic_at = now
            self.repo_periodic_at = {}
        else:
            for key in keys:
                self.repo_periodic_at[key] = now
        atomic_json(self.state_dir / "schedule-clock.json",
                    {"last_periodic_at": self.last_periodic_at, "repos": self.repo_periodic_at})

    def cloud_for(self, key, current):
        """One upload state per repo: every archive in its set must be confirmed."""
        state = self.cloud_one(key, current)
        parts = [(label, self.cloud_one(upload_id, entry)) for _, _, label, upload_id, entry in self.outside_parts(key, current)]
        if not parts or all(part.get("state") == "uploaded" for _, part in parts):
            return state
        notes = {"error": "upload issue", "unknown": "upload status unavailable",
                 "pending": "upload not yet confirmed", "uploading": "uploading"}
        for wanted in ("error", "unknown", "pending", "uploading"):
            for label, part in [(None, state)] + parts:
                if part.get("state") == wanted:
                    combined = {k: v for k, v in part.items() if k not in ("percent", "progress_source")}
                    combined["archive"] = current["archive"]
                    if label is not None:
                        combined["detail"] = label + ": " + (part.get("detail") or notes[wanted])
                    return combined
        return {"state": "unknown", "archive": current["archive"]}

    def cloud_one(self, key, current):
        observed = self.cloud_states.get(key, {})
        if not current or observed.get("archive") != current["archive"]:
            return {"state": "unknown"}
        if age(observed.get("checked_at"), time.time()) > max(45, self.config.get("cloud_seconds", 5) * 6):
            self.lifecycle.transition("upload_stale", key=key, current=current, result="unknown", reason="observation_expired")
            return {"state": "unknown", "detail": "Upload status is outdated", "archive": current["archive"]}
        return observed

    def refresh_cloud(self):
        with self.lock:
            copies = json.loads(json.dumps(self.index))
        requests = [{"id": key, "path": value["archive"]} for key, value in copies.items()
                    if self.layout.contains(key, value['archive'])]
        targets = dict(copies)
        for key, value in copies.items():
            for group, name, _, upload_id, entry in self.outside_parts(key, value):
                try:
                    contained = Path(entry["archive"]).parent == self.outside_directory(key, group, name)
                except ValueError:
                    contained = False
                if contained:
                    requests.append({"id": upload_id, "path": entry["archive"]})
                    targets[upload_id] = entry
        helper = self.config.get("cloud_helper", str(Path(__file__).parent / "cloud-status"))
        try:
            result = subprocess.run([helper], input=json.dumps(requests), text=True,
                                    capture_output=True, timeout=15, check=True)
            raw = json.loads(result.stdout)
            if not isinstance(raw, dict):
                raise ValueError("Invalid upload-status response")
        except Exception as e:
            raw = {r["id"]: {"error": None, "probe_error": str(e)} for r in requests}
        checked = utc_now()
        observed = {}
        for request in requests:
            item = raw.get(request["id"], {})
            if not isinstance(item, dict):
                item = {"probe_error": "Invalid upload-status item"}
            state = cloud_status(item)
            if item.get("probe_error"):
                state = {"state": "unknown", "detail": "Upload-status helper unavailable"}
            self.lifecycle.transition("upload_observed", key=request["id"], current=targets[request["id"]],
                                      state=state["state"], percent=state.get("percent"),
                                      reason=state.get("reason", "helper_unavailable" if item.get("probe_error") else "macos_observation"),
                                      has_error=bool(item.get("error") or item.get("probe_error")),
                                      error_code=item.get("error_code") if type(item.get("error_code")) is int else None)
            observed[request["id"]] = {**state, "archive": request["path"], "checked_at": checked}
        with self.lock:
            progress = {key: (item["state"], item.get("percent"), item["archive"]) for key, item in observed.items()}
            if progress != {key: (item.get("state"), item.get("percent"), item.get("archive"))
                            for key, item in self.cloud_states.items()}:
                self.upload_changed_at = time.monotonic()
            self.cloud_states = observed
            for row in self.status["repos"]:
                row["cloud"] = self.cloud_for(row["id"], row.get("last_backup"))
            self.status["data_cloud"] = self.cloud_for("repohub-data", self.index.get("repohub-data"))
            self.status["cloud_checked_at"] = checked
            self.status["cloud_poll_seconds"] = self.cloud_interval()
            self.persist_status()
        covered = json.dumps([copies, sorted(progress.items())], sort_keys=True)
        cleaned, cleaned_at = self.cleaned
        looked = covered == cleaned and time.monotonic() - cleaned_at < CLEANUP_SECONDS
        if looked and not any(current.get("removed") for current in copies.values()):
            return
        if self.backup_lock.acquire(blocking=False):
            try:
                complete = True
                for key, current in copies.items():
                    if self.superseded(key, current):
                        continue  # A backup finished during this check. The next check covers its archive.
                    if not looked and self.cloud_for(key, current).get("state") == "uploaded":
                        try:
                            self.retain_current(key, current)
                        except Exception as e:
                            complete = False
                            self.lifecycle.transition("retention_failed", key=key, current=current,
                                                      severity="error", result="deferred", error_type=type(e).__name__)
                            print("Retention cleanup deferred:", key, str(e), flush=True)
                    self.expire_kept(key)
                if complete and not looked:
                    self.cleaned = (covered, time.monotonic())
            finally:
                self.backup_lock.release()

    def cloud_interval(self):
        """Check uploads closely while one is under way, and four times less often otherwise."""
        close = self.config.get("cloud_seconds", 5)
        confirmed = all(item.get("state") == "uploaded" for item in self.cloud_states.values())
        if confirmed or time.monotonic() - self.upload_changed_at > UPLOAD_ACTIVE_SECONDS:
            return close * 4
        return close

    def superseded(self, key, current):
        """True when the saved set of archives is no longer the one this observation describes."""
        with self.lock:
            stored = self.index.get(key, {})
            return (stored.get("archive") != current["archive"]
                    or (stored.get("linked") or {}) != (current.get("linked") or {})
                    or (stored.get("checkouts") or {}) != (current.get("checkouts") or {}))

    def retain_current(self, key, current):
        """Remove only managed superseded archives after verifying the retained copy."""
        if self.retention != "latest":
            self.lifecycle.transition("retention_decision", key=key, current=current, reason="keep_all", result="kept")
            return
        if self.superseded(key, current):
            raise ValueError("Refusing cleanup using a superseded upload observation")
        # The repo archive and each included folder or checkout archive form one retained set.
        groups = [(self.layout.directory(key), Path(current["archive"]), current["sha256"])]
        for group, name, _, _, entry in self.outside_parts(key, current):
            groups.append((self.outside_directory(key, group, name), Path(entry["archive"]), entry["sha256"]))
        obsolete = []
        for destination, retained, _ in groups:
            if (destination.is_symlink() or destination.resolve() != destination or self.backups not in destination.parents
                    or retained.parent != destination or retained.is_symlink()
                    or not ARCHIVE_NAME.fullmatch(retained.name)):
                raise ValueError("Refusing cleanup outside the managed snapshot folder")
            obsolete += [p for p in destination.iterdir() if p != retained
                         and ARCHIVE_NAME.fullmatch(p.name) and p.is_file() and not p.is_symlink()]
        if not obsolete:
            self.lifecycle.transition("retention_decision", key=key, current=current, reason="no_superseded_archives", result="kept")
            return
        # Always keep the previous copy until macOS confirms the replacement reached the cloud.
        # This is not configurable: an older or hand-written config must never lose the only
        # uploaded copy. The require_upload_before_prune key is still accepted but ignored.
        if self.cloud_for(key, current).get("state") != "uploaded":
            self.lifecycle.transition("retention_decision", key=key, current=current, reason="awaiting_upload", result="kept")
            return
        for _, retained, digest in groups:
            if sha256(retained) != digest:
                raise RuntimeError("Current archive failed verification; older backups were kept")
        self.lifecycle.emit("retention_verified", key=key, current=current, files=len(obsolete), result="verified")
        for path in obsolete:
            self.lifecycle.emit("prune_started", key=key, current=current, previous_archive_ref=diagnostic_ref(str(path)))
            path.unlink()
            self.lifecycle.emit("prune_finished", key=key, current=current, previous_archive_ref=diagnostic_ref(str(path)), result="removed")

    def backup(self, keys=None, reason="manual", expected_power=None, attempted_keys=None, run_id=None, _lock_held=False):
        if not self.configured or self.setup_recovery_required:
            raise ValueError('Finish setup or recover its interrupted save before starting backups')
        run_id = run_id or secrets.token_hex(12)
        started = time.monotonic()
        if expected_power is not None and power_source() != expected_power:
            self.lifecycle.emit("backup_deferred", run_id=run_id, reason="power_changed", result="not_started")
            return False
        if not _lock_held and not self.backup_lock.acquire(blocking=False):
            self.lifecycle.emit("backup_deferred", run_id=run_id, reason="backup_busy", result="not_started")
            return False
        # Select sources under the same lock as configuration saves. Otherwise
        # a removed source could be archived after the new selection was saved.
        try:
            repositories = self.repositories()
            if keys is not None and (not isinstance(keys, (list, tuple, set)) or any(not isinstance(key, str) or key not in repositories for key in keys)):
                raise ValueError("Backup selection must contain current workspace IDs")
        except BaseException:
            self.backup_lock.release()
            raise
        if keys is not None and not keys:
            self.backup_lock.release()
            return False
        failures = []
        carried = []
        deferred = []
        outcome = "complete"
        self.lifecycle.emit("backup_started", run_id=run_id, previous_run_id=self.status.get("backup", {}).get("run_id") or self.previous_backup_run,
                            reason=reason, mode="all" if keys is None else "selected")
        try:
            with self.lock:
                # Folders this run doesn't reach keep their earlier failures; a partial run can't clear them.
                carried = [item for item in self.status["backup"].get("errors") or []
                           if item.get("repo_id") in repositories or item.get("repo_id") == "repohub-data"]
                self.status["backup"] = {"running": True, "started_at": utc_now(), "current_repo": None, "current_repo_id": None,
                                         "reason": reason, "run_id": run_id, "errors": carried, "retrying": []}
                self.persist_status()
            if self.setup_record.get('destination'):
                require_destination(self.setup_record['destination'])
            if not self.backups.parent.is_dir():
                raise FileNotFoundError(2, "Backup destination unavailable")
            backup_sources = {key: root for key, root in repositories.items() if keys is None or key in keys}
            backup_sources["repohub-data"] = self.data_dir
            for key, root in backup_sources.items():
                if self.stopping.is_set():
                    outcome = "failed" if failures else "partial"
                    self.lifecycle.emit("backup_paused", run_id=run_id, reason="helper_stopped", result="partial")
                    break  # Quitting waits for one archive, not for every remaining folder.
                if expected_power is not None and power_source() != expected_power:
                    outcome = "failed_power_paused" if failures else "power_paused"
                    self.lifecycle.emit("backup_paused", run_id=run_id, reason="power_changed", result="partial")
                    break  # Finish an in-flight archive, then respect the new power source.

                if attempted_keys is not None and key != "repohub-data":
                    attempted_keys.append(key)
                with self.lock:
                    self.status["backup"]["current_repo"] = root.name
                    self.status["backup"]["current_repo_id"] = key
                    # Show this folder's new attempt, while its problem stays open until it succeeds.
                    self.status["backup"]["retrying"] = [item for item in carried if item["repo_id"] == key]
                    retrying = self.status["backup"]["retrying"]
                    waiting_failures = [item for item in carried if item["repo_id"] != key]
                    self.status["backup"]["errors"] = waiting_failures + failures
                    self.persist_status()
                    carried = waiting_failures
                current_archive = None
                previous, outside = None, {}
                stage = "source_inspection"
                repo_started = time.monotonic()
                self.lifecycle.emit("repo_backup_started", key=key, run_id=run_id)
                def observe(value):
                    nonlocal stage
                    stage = value
                    self.lifecycle.emit("archive_stage", key=key, run_id=run_id, stage=value)
                try:
                    destination = self.setup.allocate(key, root)
                    require_source(root, canonical_only=True)
                    if key != "repohub-data":self.registry.require_workspace(key, root)
                    entries, left_out = self.folder_listing(key, root, fresh=True)
                    signature = fingerprint(entries)
                    with self.lock:
                        previous = self.index.get(key)
                    waiting = len(deferred)
                    if key != "repohub-data":
                        counted = (len(failures), len(deferred))
                        outside = self.archive_outside(key, root, entries, previous or self.first_attempts.get(key), run_id, observe, failures, deferred,
                                                       full=reason == "manual")
                        if len(failures) > counted[0]:
                            outcome = "failed"
                        elif len(deferred) > counted[1] and outcome == "complete":
                            outcome = "deferred"
                        stage = "source_inspection"
                    current_archive = (previous or {}).get("archive")
                    verified = None
                    if previous and self.layout.contains(key, previous['archive']) and Path(previous["archive"]).is_file():
                        try:
                            observe("existing_verification")
                            # A scheduled run needs no second full read of a folder that was just checked.
                            verified = None if reason == "manual" else self.recent_match(key, previous, entries)
                            if not verified:
                                verified = self.verify_folder(key, root, previous, left_out or [])
                                self.remember(key, verified)
                        except SourceChanged:
                            raise  # Handled as a typed deferral outside the archive-repair path.
                        except OSError as error:
                            # A cloud placeholder/read failure is not evidence of corruption.
                            # Keep the current backup and let the normal retry policy try again.
                            try:
                                flags = Path(previous["archive"]).stat().st_flags
                                dataless = bool(flags & getattr(stat, "SF_DATALESS", 0x40000000))
                            except (OSError, AttributeError):
                                dataless = None
                            self.lifecycle.emit("verification_deferred", key=key, run_id=run_id,
                                                previous_archive_ref=diagnostic_ref(previous["archive"]),
                                                stage="existing_verification", reason="verification_io_unavailable",
                                                mode="posix", error_code=error.errno, error_type=type(error).__name__,
                                                archive_dataless=dataless, result="deferred")
                            raise
                        except (RuntimeError, tarfile.TarError) as error:
                            self.lifecycle.emit("archive_repair_needed", key=key, run_id=run_id,
                                                previous_archive_ref=diagnostic_ref(previous["archive"]), error_type=type(error).__name__)
                            pass  # Replace a corrupt copy from the intact source; do not prune first.
                    if self.stopping.is_set():
                        raise HelperStopping()
                    if key != "repohub-data":self.registry.require_workspace(key, root)
                    if (verified and self.layout.contains(key, previous['archive'])
                            and (verified["state"] == "matched" or verified.get("ignored_finder_only") is True)):
                        with self.lock:
                            previous["content_signature"] = verified["archive_content_signature"]
                            set_left_out(previous, left_out)
                            set_outside(previous, outside)
                            atomic_json_if_changed(self.state_dir / "backups.json", self.index)
                        self.lifecycle.emit("archive_reused", key=key, run_id=run_id,
                                            archive_ref=diagnostic_ref(previous["archive"]),
                                            reason="finder_only" if verified.get("ignored_finder_only") else "contents_match")
                        observe("publication_recovery")
                        # Finish an interrupted publication/cleanup without making another copy.
                        atomic_json_if_changed(self.backups / "index.json", self.index)
                        self.retain_current(key, previous)
                        self.expire_kept(key)
                        if len(deferred) == waiting:
                            self.deferred_since.pop(key, None)
                        self.lifecycle.emit("repo_backup_finished", key=key, run_id=run_id, result="reused",
                                            archive_ref=diagnostic_ref(previous["archive"]), duration_ms=(time.monotonic()-repo_started)*1000)
                        continue
                    def check_context():
                        if key != 'repohub-data':
                            self.registry.require_workspace(key, root)
                        if self.setup_record.get('destination'):
                            require_destination(self.setup_record['destination'])
                        LayoutTransaction.safe_target(self.backups, destination)
                    def check_left_out():
                        if left_out and not rebuildable.still_rebuildable(root, left_out):
                            raise SourceChanged("A folder that was left out changed during the backup; retry later")
                    result = snapshot(root, destination, self.state_dir / "staging", expected=signature,
                                      observe=observe, source_check=check_context, after_archive=check_left_out,
                                      leave_out=rebuildable.frozen(left_out) if left_out else None)
                    current_archive = result["archive"]
                    self.created_match(key, result)
                    self.lifecycle.emit("archive_verified", key=key, run_id=run_id, archive_ref=diagnostic_ref(current_archive),
                                        backup_hash_ref=diagnostic_ref(result["sha256"]), result="verified")
                    result["run_id"] = run_id
                    result["name"] = root.name
                    set_outside(result, outside)
                    set_left_out(result, left_out)
                    observe("index_publication")
                    with self.lock:
                        self.index[key] = result
                        if self.first_attempts.pop(key, None):
                            self.save_first_attempts()
                        atomic_json(self.state_dir / "backups.json", self.index)
                        atomic_json(self.backups / "index.json", self.index)
                        self.upload_check_due.set()
                        if key == "repohub-data":
                            self.status["data_backup"] = result
                    observe("retention")
                    self.retain_current(key, result)
                    self.expire_kept(key)
                    if len(deferred) == waiting:
                        self.deferred_since.pop(key, None)
                    self.lifecycle.emit("repo_backup_finished", key=key, current=result, result="created",
                                        bytes=result["archive_bytes"], duration_ms=(time.monotonic()-repo_started)*1000)
                except HelperStopping:
                    # Not a failure and not an attempt: this folder stays due, with its earlier problem.
                    outcome = "failed" if failures else "partial"
                    self.keep_outside_archives(key, previous, outside)
                    carried = carried + retrying
                    if attempted_keys is not None and key in attempted_keys:
                        attempted_keys.remove(key)
                except SourceChanged:
                    self.keep_outside_archives(key, previous, outside)
                    carried = carried + retrying  # Waiting for files to settle doesn't solve an earlier failure.
                    # A changing source cannot establish a consistent comparison.
                    # Preserve the archive and the attempt history, without making
                    # later successful scans inherit a permanent backup error.
                    if outcome == "complete":
                        outcome = "deferred"
                    deferred.append({"repo": root.name, "repo_id": key,
                                     "reason": "source_changed_during_verification"})
                    self.deferred_since.setdefault(key, utc_now())
                    verification = {"state": "changing", "checked_at": utc_now(),
                                    "reason": "source_changed_during_verification"}
                    with self.lock:
                        self.verifications[key] = verification
                        for row in self.status["repos"]:
                            if row["id"] == key:
                                row["verification"] = dict(verification)
                                row["needs_backup"] = True
                    self.lifecycle.emit("verification_deferred", key=key, run_id=run_id,
                                        stage=stage, archive_ref=diagnostic_ref(current_archive),
                                        reason="source_changed_during_verification", result="deferred")
                except Exception as e:
                    outcome = "failed"
                    self.keep_outside_archives(key, previous, outside)
                    self.lifecycle.emit("repo_backup_failed", key=key, run_id=run_id, stage=stage, archive_ref=diagnostic_ref(current_archive),
                                        severity="error", result="failed", error_type=type(e).__name__,
                                        error_code=getattr(e, "errno", None), duration_ms=(time.monotonic()-repo_started)*1000)
                    failure = {"repo": root.name, "repo_id": key, "error": str(e)}
                    if isinstance(e, OSError):
                        failure["access"] = access_failure(e, "destination_write" if stage in {"archive_transfer", "destination_verification", "index_publication", "publication_recovery"} else "verification_read" if stage == "existing_verification" else "source_read")
                        failure["error"] = failure["access"]["detail"]
                    failures.append(failure)
            with self.lock:
                note = ("Last backup attempt waited for changing files; previous archives were kept. "
                        "macOS manages iCloud upload." if deferred else
                        "Archives verified locally. macOS manages iCloud upload.")
                self.status["backup"] = {"running": False, "finished_at": utc_now(), "run_id": run_id,
                                         "errors": carried + failures, "deferred": deferred,
                                         "note": note}
                self.status["data_deferred_since"] = self.deferred_since.get("repohub-data")
                self.persist_status()
        except Exception as e:
            outcome = "failed"
            self.lifecycle.emit("backup_failed", run_id=run_id, severity="error", error_type=type(e).__name__)
            with self.lock:
                self.status["backup"] = {"running": False, "finished_at": utc_now(), "run_id": run_id, "errors": carried + failures + [{"error": str(e)}]}
                self.persist_status()
        finally:
            self.lifecycle.emit("backup_finished", run_id=run_id, result=outcome, duration_ms=(time.monotonic()-started)*1000)
            self.backup_lock.release()
            if not self.stopping.is_set():
                self.scan()
            if reason == "manual" and not self.stopping.is_set():
                with self.lock:
                    unsettled = self.unsettled_repo_ids()
                    if keys is None and unsettled:
                        # Reset every repo's timer except the ones that still need an attempt.
                        settled = [row["id"] for row in self.status["repos"] if row["id"] not in unsettled]
                        self.scheduler.manual_completed(time.monotonic(), keys=settled)
                        self.record_periodic_clock(settled)
                    else:
                        settled = [key for key in keys if key not in unsettled] if keys is not None else None
                        self.scheduler.manual_completed(time.monotonic(), keys=settled)
                        self.record_periodic_clock(settled)
        return True

    def data_path(self, key, name):
        if key not in self.repositories() or not NAME.fullmatch(name):
            raise ValueError("Unknown workspace or invalid JSON name")
        return self.data_dir / "workspaces" / key / (name + ".json")

    def register_view(self, key, relative, title):
        root = self.repositories().get(key)
        if root is None:
            raise ValueError("Unknown workspace")
        path = (root / relative).resolve()
        if root not in path.parents or path.suffix.lower() not in {".html", ".htm"} or not path.is_file():
            raise ValueError("Choose an existing HTML file inside that repo")
        if any(p.startswith(".") for p in Path(relative).parts):
            raise ValueError("Hidden folders cannot be registered as views")
        item = {"id": secrets.token_hex(8), "repo_id": key, "title": str(title)[:100] or path.stem,
                "path": path.relative_to(root).as_posix()}
        with self.lock:
            self.views.append(item)
            atomic_json(self.data_dir / "views.json", self.views)
        return item


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    @property
    def hub(self):
        return self.server.hub

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def send(self, data, status=200, kind="application/json", csp=None):
        if isinstance(data, (dict, list)):
            data = json.dumps(data).encode()
        elif isinstance(data, str):
            data = data.encode()
        try:
            self.write_reply(data, status, kind, csp)
        except ConnectionError:
            # The panel closed or timed out before the reply. Nobody is left to tell.
            self.close_connection = True

    def write_reply(self, data, status, kind, csp):
        self.send_response(status)
        self.send_header("Content-Type", kind + ("; charset=utf-8" if kind.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", csp or "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; frame-src 'self'; frame-ancestors 'self'")
        self.end_headers()
        self.wfile.write(data)

    def trusted_host(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def do_GET(self):
        if not self.trusted_host():
            return self.send({"error": "Invalid host"}, 403)
        if self.hub is None:
            return self.send(self.server.starting_reply(), 503)
        path = unquote(urlparse(self.path).path)
        try:
            if path.startswith("/api/repo-settings/"):
                return self.send(self.hub.repo_settings_status(path.removeprefix("/api/repo-settings/")))
            if path.startswith("/api/outside/"):
                return self.send(self.hub.outside_status(path.removeprefix("/api/outside/")))
            if path == "/api/skipping" or path.startswith("/api/skipping/"):
                return self.send(self.hub.skipping_status(path.removeprefix("/api/skipping").removeprefix("/") or None))
            if path == "/api/restore" or path.startswith("/api/restore/"):
                key = path.removeprefix("/api/restore").removeprefix("/") or None
                return self.send({"backups": self.hub.restores.choices(key), **self.hub.restores.status()})
            if path == "/api/readiness":
                return self.send(self.hub.readiness_status())
            if path == "/api/workspaces":
                return self.send(self.hub.workspace_status())
            if path == "/api/earlier":
                return self.send(self.hub.earlier_status())
            if path == '/api/setup':
                return self.send(self.hub.setup.status())
            if path == '/api/setup/operation':
                return self.send(self.hub.setup.snapshot())
            if path == '/api/discovery':
                return self.send(self.hub.discovery.status())
            if path == "/api/settings":
                return self.send(self.hub.settings_status())
            if path == "/api/status":
                return self.send(self.hub.public_status())
            if path == "/api/session":
                if self.headers.get("Sec-Fetch-Site") == "cross-site":
                    return self.send({"error": "Cross-site request blocked"}, 403)
                return self.send({"token": self.hub.csrf})
            if path.startswith("/api/data/"):
                parts = path.split("/")
                if len(parts) != 5:
                    raise ValueError("Invalid JSON path")
                target = self.hub.data_path(parts[3], parts[4])
                raw = target.read_bytes() if target.exists() else b"null"
                return self.send({"value": json.loads(raw), "revision": hashlib.sha256(raw).hexdigest()})
            if path.startswith("/views/"):
                return self.serve_view(path)
            routes = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css",
                      "/view-client.js": "view-client.js", "/notes.html": "notes.html",
                      "/readiness.js": "readiness.js", "/readiness.css": "readiness.css",
                      "/workspace-setup.js": "workspace-setup.js", "/workspace-setup.css": "workspace-setup.css",
                      "/menu.html": "menu.html", "/menu.css": "menu.css", "/menu.js": "menu.js",
                      "/menu-appearance.js": "menu-appearance.js",
                      "/update-channels.js": "update-channels.js",
                      "/outside-items.js": "outside-items.js",
                      "/restore.js": "restore.js", "/rebuildable.js": "rebuildable.js",
                      "/drive-copies.js": "drive-copies.js",
                      "/setup.html": "setup.html", "/setup.js": "setup.js", "/welcome.js": "welcome.js", "/setup.css": "setup.css",
                      "/report.css": "report.css", "/report-preview.js": "report-preview.js", "/repo-status.js": "repo-status.js", "/diagnostics-client.js": "diagnostics-client.js"}
            if path not in routes:
                return self.send({"error": "Not found"}, 404)
            target = WEB / routes[path]
            kind = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if path == "/notes.html":
                return self.send(target.read_bytes(), kind=kind, csp=self.view_csp())
            return self.send(target.read_bytes(), kind=kind)
        except (ValueError, OSError) as e:
            return self.send({"error": str(e)}, 400)

    def view_csp(self):
        # Views are repo-supplied HTML. "sandbox allow-scripts" gives them an opaque origin,
        # so their scripts can't use the app's address, open its pages or read its write token.
        return f"sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' {self.origin}; style-src 'unsafe-inline' {self.origin}; img-src data: blob: {self.origin}; font-src {self.origin}; connect-src 'none'; frame-src 'none'; form-action 'none'; base-uri 'self'; frame-ancestors {self.origin}"

    def serve_view(self, path):
        parts = path.split("/", 3)
        view = next((v for v in self.hub.views if v["id"] == parts[2]), None)
        if not view:
            return self.send({"error": "Unknown view"}, 404)
        root = self.hub.repositories().get(view["repo_id"])
        if root is None:
            return self.send({"error": "Repo unavailable"}, 404)
        relative = parts[3] if len(parts) == 4 else view["path"]
        target = (root / relative).resolve()
        extensions = {".html", ".htm", ".js", ".css", ".png", ".jpg", ".jpeg", ".svg", ".webp", ".ico", ".woff", ".woff2"}
        if root not in target.parents or target.suffix.lower() not in extensions or any(p.startswith(".") for p in Path(relative).parts):
            return self.send({"error": "Asset path blocked"}, 403)
        raw = target.read_bytes()
        if len(raw) > 20 * 1024 * 1024:
            return self.send({"error": "Asset is too large"}, 413)
        if target.suffix.lower() in {".html", ".htm"}:
            injection = b'<script src="/view-client.js"></script>'
            if re.search(br"<head[^>]*>", raw, re.I):
                raw = re.sub(br"(<head[^>]*>)", lambda m: m[0] + injection, raw, count=1, flags=re.I)
            else:
                raw = re.sub(br"^(<!doctype[^>]*>)?", lambda m: m[0] + injection, raw, count=1, flags=re.I)
        return self.send(raw, kind=mimetypes.guess_type(str(target))[0] or "application/octet-stream", csp=self.view_csp())

    def do_POST(self):
        if self.hub is None:
            return self.send({"error": "Request blocked"}, 403)
        if not self.trusted_host() or self.headers.get("Origin") != self.origin or self.headers.get("X-RepoHub-Token") != self.hub.csrf:
            return self.send({"error": "Request blocked"}, 403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 0:
                return self.send({"error": "Invalid Content-Length"}, 400)
            if size > 2 * 1024 * 1024:
                return self.send({"error": "JSON is too large"}, 413)
            payload = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("Request must be an object")
            path = unquote(urlparse(self.path).path)
            if path in {'/api/setup/review', '/api/setup/apply', '/api/setup/continue',
                        '/api/discovery/start', '/api/discovery/cancel'}:
                try:
                    if path == '/api/setup/continue':
                        return self.send(self.hub.setup.continue_current(payload))
                    if path.startswith('/api/setup/'):
                        return self.send(self.hub.setup.start(path.rsplit('/', 1)[1], payload), 202)
                    fields = set(payload)
                    if path.endswith('/start'):
                        valid_fields = fields in ({'parent'}, {'parent', 'destination'})
                    else:
                        valid_fields = fields == {'id'}
                    if not valid_fields:
                        raise ValueError('Invalid discovery request')
                    destination = payload.get('destination', '')
                    if not isinstance(destination, str) or (destination and not Path(destination).is_absolute()):
                        raise ValueError('Invalid draft destination')
                    value = (self.hub.discovery.start(payload['parent'], [destination] if destination else ()) if path.endswith('/start')
                             else self.hub.discovery.cancel(payload['id']))
                    return self.send(value, 202)
                except FileExistsError as error:
                    return self.send({'error': str(error)}, 409)
            if path in {"/api/restore/start", "/api/restore/cancel"}:
                try:
                    return self.send(self.hub.restores.start(payload) if path.endswith("/start")
                                     else self.hub.restores.cancel(payload), 202)
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path in {"/api/earlier/look", "/api/earlier/open", "/api/earlier/restore", "/api/earlier/stop"}:
                try:
                    return self.send(self.hub.earlier_action(path.rsplit("/", 1)[1], payload), 202)
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path == "/api/skipping":
                try:
                    return self.send(self.hub.save_skipping(payload))
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path.startswith("/api/outside/") and path.endswith("/remove"):
                try:
                    return self.send(self.hub.remove_kept(
                        path.removeprefix("/api/outside/").removesuffix("/remove"), payload))
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path.startswith("/api/outside/"):
                try:
                    return self.send(self.hub.save_outside_choices(path.removeprefix("/api/outside/"), payload))
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path.startswith("/api/repo-settings/"):
                try:
                    return self.send(self.hub.save_repo_settings(path.removeprefix("/api/repo-settings/"), payload))
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path == "/api/settings":
                try:
                    return self.send(self.hub.save_settings(payload))
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path == "/api/readiness/check":
                if payload:raise ValueError("Unknown access-check field")
                try:return self.send(self.hub.start_readiness())
                except FileExistsError as error:return self.send({"error":str(error)},409)
            if path == "/api/diagnostics/presentation":
                try:
                    return self.send(self.hub.evidence.presentation(payload))
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path == "/api/diagnostics/menu-bar":
                try:
                    return self.send(self.hub.evidence.menu_bar_presentation(payload))
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path == "/api/workspaces/preview":
                try:
                    return self.send(self.hub.preview_workspaces(payload))
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path == "/api/workspaces":
                try:
                    return self.send(self.hub.save_workspaces(payload))
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
            if path == "/api/reports/connection":
                if payload: raise ValueError("Unknown connection field")
                return self.send(connection_status())
            if path == "/api/reports/send":
                return self.send(send_report(self.hub.state_dir, payload, logger=self.hub.diagnostics))
            if path == "/api/reports/draft":
                if set(payload) != {"report_id"}: raise ValueError("Invalid draft request")
                case = case_path(self.hub.state_dir, payload["report_id"])
                return self.send({"draft":read_private(case / "draft.json"), "delivery":delivery_status(self.hub.state_dir, payload["report_id"])})
            if path == "/api/reports/list":
                if payload: raise ValueError("Unknown report field")
                parent = self.hub.state_dir / "reports"
                if parent.is_symlink(): raise ValueError("Unsafe report directory")
                cases = sorted(parent.glob("*/draft.json"), key=lambda p:p.stat().st_mtime, reverse=True)[:25]
                rows = []
                for file in cases:
                    try:
                        case = case_path(self.hub.state_dir, file.parent.name)
                        draft = read_private(case / "draft.json")
                        rows.append({"report_id":draft["report_id"], "title":draft["title"], "type":draft["type"], **delivery_status(self.hub.state_dir, draft["report_id"])})
                    except (OSError, ValueError, KeyError): continue
                return self.send({"reports":rows})
            if path == "/api/reports/preview":
                return self.send(preview_report(self.hub.state_dir, self.hub.diagnostics.directory, payload), 201)
            if path in {"/api/actions/backup", "/api/actions/scan"}:
                try:
                    result = self.hub.request_selected_action(path.rsplit("/", 1)[1], payload)
                except FileExistsError as error:
                    return self.send({"error": str(error)}, 409)
                except OSError as error:
                    return self.send({"error": access_failure(error, "source_read")["detail"]}, 400)
                return self.send(result, 202)
            if path == "/api/backup":
                # Say so now if nothing will start, instead of reporting "accepted" for a worker
                # that finds setup unfinished or a backup already running.
                if not self.hub.configured or self.hub.setup_recovery_required:
                    return self.send({"error": "Finish setup before starting a backup"}, 409)
                if self.hub.backup_lock.locked():
                    return self.send({"error": "A backup is already running"}, 409)
                threading.Thread(target=self.hub.backup, daemon=True).start()
                return self.send({"accepted": True}, 202)
            if path == "/api/retry-check":
                if set(payload) != {"repo_id"}: raise ValueError("Invalid retry fields")
                try:
                    self.hub.retry_check(payload["repo_id"])
                except FileExistsError as e:
                    return self.send({"error": str(e)}, 409)
                return self.send({"accepted": True}, 202)
            if path == "/api/scan":
                threading.Thread(target=self.hub.scan, kwargs={"force": True}, daemon=True).start()
                return self.send({"accepted": True}, 202)
            if path == "/api/views":
                return self.send(self.hub.register_view(payload["repo_id"], payload["path"], payload.get("title", "")), 201)
            if path.startswith("/api/data/"):
                parts = path.split("/")
                if len(parts) != 5:
                    raise ValueError("Invalid JSON path")
                target = self.hub.data_path(parts[3], parts[4])
                with self.hub.lock:
                    raw = target.read_bytes() if target.exists() else b"null"
                    revision = hashlib.sha256(raw).hexdigest()
                    if payload.get("revision") != revision:
                        return self.send({"error": "This JSON changed since you loaded it. Reload before saving."}, 409)
                    if target.exists():
                        history = self.hub.data_dir / "json-history" / parts[3] / parts[4]
                        history.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(target, history / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%f") + ".json"))
                    atomic_json(target, payload["value"])
                    return self.send({"revision": hashlib.sha256(target.read_bytes()).hexdigest()})
            return self.send({"error": "Not found"}, 404)
        except (ValueError, KeyError, OSError) as e:
            return self.send({"error": str(e)}, 400)


class ThreadingHTTPServer(StandardThreadingHTTPServer):
    """The local helper needs no hostname discovery or reverse DNS."""
    hub = None  # Set once every folder was looked at. Until then only starting_reply is served.
    starting = release = None

    def starting_reply(self):
        """How far the first check is. No folder names, and never mistaken for a status report."""
        reply = {"error": "Repo Hub is starting", "starting": dict(self.starting or {})}
        if self.release:
            reply["application_release"] = dict(self.release)
        return reply

    def server_bind(self):
        if self.server_address[0] != "127.0.0.1":
            raise ValueError("Loopback address required")
        # HTTPServer.server_bind calls socket.getfqdn, which can block on the
        # host's resolver before listen(). Keep TCP binding and explicit facts.
        TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]

    def handle_error(self, request, client_address):
        # A client that hangs up while its request is being read is ordinary, not a crash.
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)



def port_conflict(hub, port, own):
    """Describe whatever holds the helper port without changing it."""
    reason, other = "port_in_use", None
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:%d/api/status" % port, timeout=2) as response:
            status = json.load(response)
        if isinstance(status, dict) and isinstance(status.get("repos"), list):
            reason = "another_copy_running"
            release = status.get("application_release")
            if isinstance(release, dict) and isinstance(release.get("build"), str):
                other = release["build"][:16]
    except (OSError, ValueError):
        pass
    record = {"reason": reason, "port": port, "own_build": (own or {}).get("build"),
              "other_build": other, "detected_at": utc_now()}
    atomic_json(hub.state_dir / "helper-conflict.json", record)
    hub.diagnostics.emit("helper_conflict", result="failed", reason=reason, severity="error")
    return record


def claim_port(config, release):
    """Reserve the helper port, or report who holds it and exit without touching saved state."""
    port = config.get("port", 8767)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler, bind_and_activate=False)
    try:
        server.server_bind()
        return server
    except OSError as error:
        server.server_close()
        if error.errno != errno.EADDRINUSE:
            raise
    # Another RepoHub copy (or another program) owns the port. Record it for the
    # app and the update watchdog instead of exiting with an unexplained traceback.
    state = Path(config["state_dir"]).resolve()
    observer = SimpleNamespace(state_dir=state, diagnostics=DiagnosticLog(state / "diagnostics"))
    conflict = port_conflict(observer, port, release or None)
    print("Helper port %d is in use (%s); this helper is exiting." % (port, conflict["reason"]), flush=True)
    raise SystemExit(75)


def watch_parent(hub, parent, getppid=os.getppid, interval=2.0, stop=None):
    """A bundled helper belongs to the app that started it; never outlive it holding the port."""
    stop = stop or (lambda: os._exit(0))
    while getppid() == parent:
        time.sleep(interval)
    hub.stopping.set()
    hub.backup_lock.acquire()  # An in-flight archive publication finishes first.
    hub.diagnostics.emit("helper_parent_exited", result="complete", reason="parent_exited")
    stop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--backup-once", action="store_true")
    parser.add_argument("--bundled", action="store_true")
    args = parser.parse_args()
    config = load_json(args.config, None)
    if not config:
        raise SystemExit("Missing configuration")
    config.pop('_setup_test_cloud_root', None)
    if args.bundled:
        # The signed native entry point verifies these resources before exec.
        # Override stale external runtime paths in memory, never in saved settings.
        config["cloud_helper"] = str(Path(__file__).parent / "cloud-status")
        release = load_json(Path(__file__).parent.parent / 'release.json', {})
        if str(release.get('bundle_id', '')).startswith('com.leogoldberg.repohub.test.'):
            config['_setup_test_cloud_root'] = str(Path(config['state_dir']).parent / 'cloud')
    release = load_json(Path(__file__).parent.parent / "release.json", {}) if args.bundled else {}
    # Only the copy that owns the port may touch saved state: a second copy's startup would
    # otherwise delete the archive the running copy is still writing.
    server = None if args.backup_once else claim_port(config, release)
    identity = {key: release[key] for key in ("source_revision", "build", "bundle_id")} if args.bundled else None
    if server:
        # The first look at every folder can take a while. Say how far it is instead of not answering.
        server.starting, server.release = {"checked": 0, "total": None}, identity
        server.server_activate()
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
    hub = Hub(config, owns_staging=not args.backup_once, starting=server.starting if server else None)
    if args.bundled:
        hub.application_release = identity
        # Reports and exports say which release produced them, not a fixed "0.1.0".
        if hub.diagnostics.set_app_version(release.get("version")):
            allow_app_version(release["version"])
    if args.backup_once:
        hub.backup()
        return
    if args.bundled:
        def stop_for_update(signum, frame):
            # A newly started backup can race the native idle check. Wait for
            # its actual lock instead of terminating an archive publication.
            hub.stopping.set()
            hub.backup_lock.acquire()
            hub.diagnostics.emit("update_checkpoint", result="complete", reason="helper_stopped")
            raise SystemExit(0)
        signal.signal(signal.SIGTERM, stop_for_update)
    if args.bundled:
        (hub.state_dir / "helper-conflict.json").unlink(missing_ok=True)
        parent = os.getppid()
        if parent != 1:
            threading.Thread(target=watch_parent, args=(hub, parent), daemon=True).start()
    server.hub = hub  # From here on, every request is answered.
    def scans():
        while True:
            time.sleep(config.get("scan_seconds", 30))
            try:
                hub.scan(deep=not hub.status["backup"].get("running"))
            except Exception as e:
                hub.diagnostics.emit("runtime_error", stage="scan", error_type=type(e).__name__)
                print("Scan failed:", e, flush=True)
    def backups():
        while True:
            try:
                hub.automatic_tick()
            except Exception as e:
                hub.diagnostics.emit("runtime_error", stage="scheduler", error_type=type(e).__name__)
                print("Backup scheduler failed:", e, flush=True)
            try:  # Kept apart, so a problem here can never keep a backup from starting.
                hub.restores.practice.tick(lambda: hub.power, lambda: hub.status["backup"].get("running"))
            except Exception as e:
                hub.diagnostics.emit("runtime_error", stage="practice_restore", error_type=type(e).__name__)
                print("Practice restore failed:", e, flush=True)
            time.sleep(15)
    threading.Thread(target=scans, daemon=True).start()
    threading.Thread(target=backups, daemon=True).start()
    def cloud_checks():
        while True:
            started = time.monotonic()
            try:
                hub.refresh_cloud()
            except Exception as e:
                hub.diagnostics.emit("runtime_error", stage="cloud", error_type=type(e).__name__)
                print("Upload-status check failed:", e, flush=True)
            pause = hub.cloud_interval() - (time.monotonic() - started)
            hub.upload_check_due.wait(max(1, pause))
            hub.upload_check_due.clear()
    threading.Thread(target=cloud_checks, daemon=True).start()
    serving.join()


if __name__ == "__main__":
    main()
