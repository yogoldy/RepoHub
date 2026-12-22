#!/usr/bin/env python3
"""One Google Drive job, started by the app and talking only through its own input and output.

The first line of input is the job. After that this program may ask the app for an access token, or to
decrypt a file, one question at a time. It ends when its input closes, so it never outlives the app.
Every message is one line of JSON. Nothing is ever printed about a failure except its kind.
"""
import fcntl
import json
import os
from pathlib import Path
import queue
import signal
import sys
import threading
import time

from drive_client import DriveClient, DriveError, GOOGLE_API
from drive_copies import Copies, RecordsUnreadable
from drive_restore import DriveRestore, copies_in_drive, recorded_copy
from restore_engine import Cancelled, RestoreFailed, WorkFolders
from saved_files import atomic_json

LOCK_WAIT_SECONDS = 10
ANSWER_SECONDS = 900  # The app may have to wait for the person's recovery code.


class Channel:
    def __init__(self, source, target):
        self.source, self.target, self.answers, self.stopped = source, target, queue.Queue(), threading.Event()
        self.shown = None
        threading.Thread(target=self.listen, daemon=True).start()

    def listen(self):
        try:
            for line in self.source:
                self.answers.put(json.loads(line))
        except ValueError:
            pass
        self.stopped.set()

    def check(self):
        if self.stopped.is_set():
            raise Cancelled()

    def say(self, **message):
        if message.get("event") == "progress":
            if message == self.shown:
                return
            self.shown = message
        try:
            self.target.write(json.dumps(message) + "\n")
            self.target.flush()
        except (OSError, ValueError):
            self.stopped.set()

    def receive(self):
        deadline = time.monotonic() + ANSWER_SECONDS
        while time.monotonic() < deadline:
            try:
                return self.answers.get(timeout=0.2)
            except queue.Empty:
                self.check()
        raise Cancelled()

    def ask(self, **question):
        self.say(**question)
        return self.receive()

    def token(self, account, refused):
        answer = self.ask(need="token", account=account, refused=refused is not None)
        if isinstance(answer.get("token"), str) and answer["token"]:
            return answer["token"]
        raise DriveError(answer.get("failure") if answer.get("failure") in ("signed_out", "offline") else "offline")


def only_worker(folder, check):
    """Hold the lock that makes this the only program that writes the records."""
    lock = open(folder / "worker.lock", "a")
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            if time.monotonic() > deadline:
                lock.close()
                return None
            check()
            time.sleep(0.1)


def perform(job, channel, api=GOOGLE_API, **options):
    """Do one job and return what the app needs to know about how it ended."""
    state_dir = Path(job["state_dir"])
    folder = state_dir / "drive"
    folder.mkdir(mode=0o700, exist_ok=True)
    lock = only_worker(folder, channel.check)
    if lock is None:
        return {"result": "busy"}
    with lock:
        WorkFolders(folder / "restore-work.json", atomic_json).clean()

        def client(account):
            return DriveClient(account, lambda refused: channel.token(account, refused), api, channel.check, **options)
        kind = job["job"]
        if kind == "clean":
            return {"result": "finished"}
        if kind == "restore":
            def open_copy(encrypted, plain):
                return channel.ask(need="open", encrypted=str(encrypted), plain=str(plain)).get("opened") is True
            restore = DriveRestore(folder, job["destination"], open_copy, channel.check, channel.say)
            record = recorded_copy(folder, job["account"], job["file_id"])
            return {"result": "restored", **restore.run(client(job["account"]), job["file_id"], record, job.get("own_name") is True)}
        if kind == "start_over":
            state = folder / "state.json"
            if state.exists():
                os.rename(state, folder / time.strftime("state-set-aside-%Y%m%d%H%M%S.json"))
            Copies(state_dir, job["age"], client).write_status()
            return {"result": "finished"}
        copies = Copies(state_dir, job["age"], client, channel.check, channel.say, **({"sleep": options["sleep"]} if "sleep" in options else {}))
        if kind == "run":
            copies.run(again=job.get("again") is True)
            return {"result": "finished"}
        if kind == "remove":
            # Always one account, and optionally one single copy of it.
            chosen = [copy_id for copy_id, slot in copies.records.copies.items() if slot["account"] == job["account"]]
            if "copy_id" in job:
                chosen = [copy_id for copy_id in chosen if copy_id == job["copy_id"]]
            if copies.in_use().intersection(chosen):
                return {"result": "in_use"}  # The page may be older than the choice.
            return {"result": "finished" if copies.remove_chosen(chosen) else "not_all_removed"}
        if kind == "choice_changed":
            return {"result": "finished" if copies.choice_changed(job["repo_id"], job["account"]) else "not_all_removed"}
        if kind == "keep":
            copies.keep(job["account"])
            return {"result": "finished"}
        if kind == "list":
            recorded = {record["file_id"] for slot in copies.records.copies.values()
                        for record in [slot["current"], slot["pending"], *slot["replaced"]] if record}
            return {"result": "finished", "others": copies_in_drive(client(job["account"]), recorded)}
    raise ValueError("Unknown job")


def outcome(job, channel, **options):
    try:
        return perform(job, channel, **options)
    except Cancelled:
        return {"result": "cancelled"}
    except RecordsUnreadable:
        return {"result": "records_unreadable"}
    except RestoreFailed as error:
        return {"result": "failed", "reason": error.reason, "message": str(error)}
    except DriveError as error:
        return {"result": "failed", "reason": error.reason}
    except Exception as error:
        return {"result": "failed", "reason": "unexpected", "error_type": type(error).__name__}


def main(**options):
    os.umask(0o077)
    channel = Channel(sys.stdin, sys.stdout)
    signal.signal(signal.SIGTERM, lambda *_: channel.stopped.set())
    try:
        job = channel.receive()
    except Cancelled:
        return
    channel.say(event="done", **outcome(job, channel, **options))


if __name__ == "__main__":
    main()
