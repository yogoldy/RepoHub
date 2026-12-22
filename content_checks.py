"""When a folder's contents must be read again, and which earlier answers may still be used.

Every scan lists each folder. Reading all contents again is only needed when that listing or
the saved archive changed, and about once a day as a safety net for what a listing can't show.
"""
from contextlib import contextmanager
import ctypes
import hashlib
import json
import math
from pathlib import Path
import sys
import time

DAY = 86400
OLD_DEFAULT_SECONDS = 900  # Every earlier version wrote this into each new config.json by itself.
ERROR_RECHECK_SECONDS = 900  # A folder or archive that couldn't be read is tried again this often.
SAVED_VERSION = 1


def check_interval(config):
    """Seconds between full content checks of an unchanged folder.

    `content_check_seconds` is always respected. In the older `verification_seconds`, 900 is what
    the app wrote on its own, so only another value was chosen by a person.
    """
    for name, automatic in (("content_check_seconds", None), ("verification_seconds", OLD_DEFAULT_SECONDS)):
        value = config.get(name)
        if type(value) in (int, float) and math.isfinite(value) and value >= 0 and value != automatic:
            return value
    return DAY


def outdated_after(interval):
    """Seconds after which an answer is too old to show as current, even on a laptop kept on battery."""
    return 2 * interval + max(120, interval / 4)


def due_after(key, interval, power):
    """Seconds after which this folder is checked again while nothing about it changes.

    Each folder has its own moment in the last quarter of the interval, so folders that were
    checked together drift apart. Without the power adapter a check waits up to twice as long.
    """
    share = int.from_bytes(hashlib.sha256(key.encode()).digest()[:4]) / 2 ** 32
    moment = interval * (0.75 + 0.25 * share)
    return moment if power == "adapter" else 2 * moment


class RoutineChecks:
    """Leaves time between the daily checks, so they never become one long burst of reading."""
    def __init__(self, clock=time.monotonic):
        self.clock, self.next_at = clock, float("-inf")

    def due(self, key, seconds, interval, power):
        if seconds >= outdated_after(interval):
            return True  # For example after a long sleep: get back to a current answer first.
        return seconds >= due_after(key, interval, power) and self.clock() >= self.next_at

    def finished(self, duration, interval):
        self.next_at = self.clock() + min(max(60, 5 * duration), interval / 100)


def same_folder(answer, listing):
    """True when nothing in the folder changed since this answer, by names, sizes, times and change times."""
    return bool(answer.get("change_stamp") and answer["change_stamp"] == listing.get("change_stamp")
                and answer.get("signature") == listing.get("signature"))


class CheckMemory:
    """Saves the latest answers, so a restart doesn't have to read every folder again.

    A saved answer is only ever a candidate: it is used after the folder's listing, including the
    change times that programs can't set, and the archive file are found to be exactly the same.
    """
    def __init__(self, path, writer):
        self.path, self.writer = Path(path), writer

    def load(self):
        try:
            if self.path.is_symlink():
                return {}
            value = json.loads(self.path.read_text())
            checks = value["checks"] if value["version"] == SAVED_VERSION else {}
            return {key: answer for key, answer in checks.items() if self.usable(answer)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}  # Everything is read again instead.

    @staticmethod
    def usable(answer):
        return (isinstance(answer, dict) and answer.get("state") in ("matched", "different")
                and all(isinstance(answer.get(name), str)
                        for name in ("checked_at", "signature", "change_stamp", "archive"))
                and isinstance(answer.get("archive_stamp"), list))

    def save(self, answers):
        """Best effort: an answer that can't be saved only costs one extra check after a restart."""
        try:
            self.writer(self.path, {"version": SAVED_VERSION, "checks": {
                key: answer for key, answer in answers.items() if self.usable(answer)}}, indent=None)
        except OSError:
            pass


@contextmanager
def low_priority():
    """Let other programs read the disk and use the processor first while this thread works."""
    if sys.platform != "darwin":
        yield
        return
    system = ctypes.CDLL(None)
    disk, this_thread, default_io, throttled_io = 0, 1, 0, 3  # <sys/resource.h>
    default_class, utility_class = 0x15, 0x11  # <sys/qos.h>
    system.setiopolicy_np(disk, this_thread, throttled_io)
    system.pthread_set_qos_class_self_np(utility_class, 0)
    try:
        yield
    finally:
        system.setiopolicy_np(disk, this_thread, default_io)
        system.pthread_set_qos_class_self_np(default_class, 0)
