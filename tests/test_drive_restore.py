"""Restoring encrypted copies through the real worker program, and by hand with only age and tar."""
import json
import os
from pathlib import Path
import pty
import select
import signal
import subprocess
import sys
import time
from unittest.mock import patch

import age_tools
from drive_client import DriveClient, DriveError
from drive_copies import NOTE, label_bytes, split_label
from drive_fixture import DriveCase
from drive_restore import DriveRestore
import fake_google
from restore_engine import Cancelled, WorkFolders

ROOT = Path(__file__).resolve().parents[1]


class WorkerCase(DriveCase):
    def setUp(self):
        super().setUp()
        self.restores = self.base / "Repo Hub Restores"
        self.backup("Example-1", "first", left_out=[{"path": "node_modules", "rebuild": "npm install", "files": 1, "bytes": 2}])
        self.choose("Example-1", "1001")
        self.codes, self.messages = [self.code], []

    def start(self, job, script=None):
        script = script or ("import sys; sys.path.insert(0, sys.argv[1])\nimport drive_worker\n"
                            "drive_worker.main(api=sys.argv[2], timeout=2, sleep=lambda seconds: None)")
        worker = subprocess.Popen([sys.executable, "-B", "-c", script, str(ROOT), self.google.address], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={"PATH": "/nowhere"})
        self.addCleanup(lambda: [stream.close() for stream in (worker.stdin, worker.stdout, worker.stderr)])
        self.addCleanup(worker.wait)
        self.addCleanup(worker.kill)
        self.tell(worker, {"state_dir": str(self.state), "age": str(age_tools.folder() / "age"),
                           "destination": str(self.restores), **job})
        return worker

    @staticmethod
    def tell(worker, message):
        worker.stdin.write(json.dumps(message) + "\n")
        worker.stdin.flush()

    def do(self, job, watch=lambda worker, message: None):
        """Play the app's part until the worker says how it ended."""
        worker = self.start(job)
        for line in worker.stdout:
            message = json.loads(line)
            self.messages.append(message)
            watch(worker, message)
            if message.get("need") == "token":
                self.tell(worker, {"token": self.google.token_for(self.signed_in[message["account"]])})
            elif message.get("need") == "open":
                self.tell(worker, {"opened": age_tools.decrypt(self.codes.pop(0), message["encrypted"], message["plain"])})
            elif message.get("event") == "done":
                self.assertEqual(worker.wait(timeout=10), 0)
                self.assertEqual(worker.stderr.read(), "")
                return message
        self.fail("The worker ended without an answer: " + worker.stderr.read())

    def copy(self):
        self.assertEqual(self.do({"job": "run"})["result"], "finished")
        return self.slot()["current"]["file_id"]

    def restore(self, file_id, **options):
        return self.do({"job": "restore", "account": "1001", "file_id": file_id}, **options)

    def work_folders(self):
        return [path for parent in (self.drive, self.restores) if parent.exists() for path in parent.glob(".repohub-restore-*")]


class DriveRestoreTests(WorkerCase):
    def test_a_copy_comes_back_complete_into_a_new_folder(self):
        file_id = self.copy()
        first = self.restore(file_id)
        self.assertEqual(first["result"], "restored")
        self.assertEqual((Path(first["path"]) / "notes.txt").read_text(), "first")
        self.assertEqual(first["left_out"], [{"path": "node_modules", "rebuild": "npm install"}], "Never called complete")
        self.codes = [self.code]
        second = self.restore(file_id)
        self.assertNotEqual(first["path"], second["path"])
        self.assertEqual(self.work_folders(), [])
        self.assertEqual({path.name for path in self.restores.iterdir()}, {first["folder"], second["folder"]})

    def test_a_new_mac_finds_opens_and_checks_a_copy_without_any_record(self):
        file_id = self.copy()
        for name in ("state.json", "status.json", "settings.json"):
            (self.drive / name).unlink()
        (self.state / "backups.json").unlink()
        listed = self.do({"job": "list", "account": "1001"})
        self.assertEqual([item["file_id"] for item in listed["others"]], [file_id])
        result = self.restore(file_id)
        self.assertEqual((result["name"], result["left_out"][0]["path"]), ("Example", "node_modules"))
        self.assertEqual((Path(result["path"]) / "notes.txt").read_text(), "first")

    def test_a_new_mac_gets_the_own_name_only_when_nothing_has_it(self):
        file_id = self.copy()
        job = {"job": "restore", "account": "1001", "file_id": file_id, "own_name": True}
        self.assertEqual(self.do(job)["folder"], "Example")
        (self.restores / "Example/notes.txt").write_text("changed since")
        self.codes = [self.code]
        self.assertRegex(self.do(job)["folder"], r"^Example from ")
        self.assertEqual((self.restores / "Example/notes.txt").read_text(), "changed since")

    def test_every_page_of_copies_is_listed(self):
        for number in range(5):
            self.google.store(self.personal, {"id": f"other{number}", "appProperties": {"repohub": "copy"}}, b"x")
        self.assertEqual(len(self.do({"job": "list", "account": "1001"})["others"]), 5)

    def test_a_wrong_code_restores_nothing(self):
        file_id = self.copy()
        self.codes = [age_tools.new_code()[0]]
        result = self.restore(file_id)
        self.assertEqual((result["result"], result["reason"]), ("failed", "not_opened"))
        self.assertFalse(self.restores.exists())
        self.assertEqual(self.work_folders(), [])

    def test_a_changed_missing_or_foreign_file_is_not_restored(self):
        file_id = self.copy()
        item = self.personal.files[file_id]
        good = dict(item)
        for reason, change in (("copy_changed", lambda: item.update(bytes=item["bytes"][:-1] + b"X")),
                               ("not_a_copy", lambda: item.pop("appProperties")),
                               ("copy_missing", lambda: self.personal.files.pop(file_id))):
            with self.subTest(reason):
                self.personal.files[file_id] = item
                item.update(good)
                change()
                self.assertEqual(self.restore(file_id)["reason"], reason)
        self.assertFalse(self.restores.exists())

    def test_a_copy_that_holds_something_else_than_recorded_is_refused(self):
        file_id = self.copy()
        state = json.loads((self.drive / "state.json").read_text())
        next(iter(state["copies"].values()))["current"]["archive_sha256"] = "0" * 64
        (self.drive / "state.json").write_text(json.dumps(state))
        self.assertEqual(self.restore(file_id)["reason"], "checksum_failed")
        self.assertEqual(self.work_folders(), [])

    def test_another_account_is_never_used_for_a_restore(self):
        file_id = self.copy()
        self.signed_in["1001"] = "2002"
        self.assertEqual(self.restore(file_id)["reason"], "wrong_account")

    def test_a_broken_download_continues(self):
        file_id = self.copy()
        self.google.fail("GET", "alt=media", ("half", 700))
        self.google.fail("GET", "alt=media", 503)
        self.assertEqual(self.restore(file_id)["result"], "restored")
        ranges = [headers.get("Range") for method, path, headers in self.google.requests if "alt=media" in path]
        self.assertEqual(ranges, [None, "bytes=700-", "bytes=700-"])

    def test_the_copy_opens_with_only_age_and_tar(self):
        file_id = self.copy()
        folder = self.base / "by hand"
        folder.mkdir()
        (folder / "NAME.tar.gz.age").write_bytes(self.personal.files[file_id]["bytes"])
        done = subprocess.run(["/bin/sh", "-c", 'age --decrypt -i - "NAME.tar.gz.age" | tar -xpzf -'], cwd=folder,
                              input=self.code.encode(), capture_output=True,
                              env={"PATH": str(age_tools.folder()) + ":/usr/bin:/bin"})
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual((folder / "Example/notes.txt").read_text(), "first")

    def paste_the_steps(self, shell, home, code):
        """Paste the note's lines into a real terminal window, then the code, as a person would."""
        lines = NOTE[NOTE.index("\n(\n") + 1:NOTE.index("\n)\n") + 3]
        guide = (ROOT / "docs/DRIVE_COPIES.md").read_text()
        self.assertIn("".join("   " + line + "\n" for line in lines.splitlines()), guide, "The guide and the note differ")
        terminal, inside = pty.openpty()
        self.addCleanup(os.close, terminal)
        child = subprocess.Popen(shell, cwd=home, stdin=inside, stdout=inside, stderr=inside, start_new_session=True,
                                 env={"HOME": str(home), "PATH": str(age_tools.folder()) + ":/usr/bin:/bin", "TERM": "dumb"})
        os.close(inside)
        shown = b""

        def wait_for(text):  # At the start of a line, so the pasted lines themselves don't count.
            nonlocal shown
            deadline = time.monotonic() + 20
            while b"\n" + text not in shown:
                ready = select.select([terminal], [], [], max(0, deadline - time.monotonic()))[0]
                self.assertTrue(ready, "Terminal never showed %r, only %r" % (text, shown[-600:]))
                shown += os.read(terminal, 4096)
        try:
            time.sleep(0.5)
            os.write(terminal, lines.replace("\n", "\r").encode())
            wait_for(b"Paste your recovery code, then press Return. It stays hidden: ")
            time.sleep(0.3)
            os.write(terminal, code.encode() + b"\r")
            wait_for(b"Finished. Look in")
        finally:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        self.assertNotIn(code.encode(), shown, "The code must stay hidden")
        return shown.decode()

    def test_the_note_works_when_pasted_in_terminal(self):
        """Only a real terminal shows whether a person gets asked, sees an answer, and keeps the code hidden."""
        file_id = self.copy()
        for shell in (["/bin/zsh", "-f", "-i"], ["/bin/bash", "--norc", "--noprofile", "-i"]):
            with self.subTest(shell[0]):
                home = self.base / Path(shell[0]).name
                (home / "Downloads").mkdir(parents=True)
                (home / "Downloads/repohub-0123-2026-12-22.tar.gz.age").write_bytes(self.personal.files[file_id]["bytes"])
                wrong = self.paste_the_steps(shell, home, "AGE-SECRET-KEY-PQ-WRONG")
                self.assertIn("NOT OPENED: " + str(home), wrong)
                self.assertNotIn("OPENED: Example", wrong)
                self.assertIn("OPENED: Example", self.paste_the_steps(shell, home, self.code))
                opened = home / "Opened copies/repohub-0123-2026-12-22.tar.gz/Example/notes.txt"
                self.assertEqual(opened.read_text(), "first")
                opened.write_text("changed since")
                self.assertIn("NOT OPENED: " + str(home), self.paste_the_steps(shell, home, self.code))
                self.assertEqual(opened.read_text(), "changed since")

    def test_a_label_is_only_read_from_its_exact_form(self):
        path = self.base / "sample"
        for contents, label in ((label_bytes({"name": "x", "left_out": []}) + b"rest", {"name": "x", "left_out": []}),
                                (b"\x1f\x8b\x08\x00 an ordinary archive", {}), (label_bytes({"left_out": []})[:-3], {})):
            path.write_bytes(contents)
            with open(path, "rb") as source:
                self.assertEqual(split_label(source), label)
                self.assertEqual(source.read(), b"rest" if label else contents)


class WorkerTests(WorkerCase):
    def test_deleting_is_limited_to_the_chosen_account_folder_and_copy(self):
        self.backup("Other-2", "other")
        self.choose("Other-2", "2002")
        self.do({"job": "run"})
        self.choose("Example-1", "2002")
        self.do({"job": "run"})
        count = lambda: (len(self.google.copies("1001")), len(self.google.copies("2002")))
        self.assertEqual(count(), (1, 2))
        self.do({"job": "remove", "account": "2002", "copy_id": "000000000000"})
        self.do({"job": "choice_changed", "account": "1001", "repo_id": "Other-2"})
        self.assertEqual(count(), (1, 2))
        self.choose("Example-1", None)
        self.assertEqual(self.do({"job": "choice_changed", "account": "2002", "repo_id": "Example-1"})["result"], "finished")
        self.assertEqual(count(), (1, 1))
        self.assertEqual(self.do({"job": "remove", "account": "1001"})["result"], "finished")
        self.assertEqual(count(), (0, 1))

    def test_a_part_that_is_gone_from_this_mac_keeps_its_copy_when_the_folder_is_turned_off(self):
        self.backup("Example-1", "library", part="linked/Lib")
        self.do({"job": "run"})
        self.assertEqual(len(self.google.copies("1001")), 2)
        del self.index["Example-1"]["linked"]
        (self.state / "backups.json").write_text(json.dumps(self.index))
        self.choose("Example-1", None)
        self.assertEqual(self.do({"job": "choice_changed", "account": "1001", "repo_id": "Example-1"})["result"], "finished")
        left, = self.saved().values()
        self.assertEqual((left["part"], len(self.google.copies("1001"))), ("linked/Lib", 1))

    def test_a_copy_in_use_is_never_deleted_from_an_older_list(self):
        file_id = self.copy()
        copy_id, = self.saved()
        self.assertEqual(self.do({"job": "remove", "account": "1001", "copy_id": copy_id})["result"], "in_use")
        self.assertIn(file_id, self.personal.files)

    def test_choosing_to_keep_withdraws_a_deletion_that_did_not_finish(self):
        file_id = self.copy()
        self.choose("Example-1", None)
        self.google.fail("DELETE", "/drive/v3/files/", 503, times=20)
        self.assertEqual(self.do({"job": "remove", "account": "1001"})["result"], "not_all_removed")
        self.google.faults.clear()
        self.assertEqual(self.do({"job": "keep", "account": "1001"})["result"], "finished")
        self.do({"job": "run", "again": True})
        self.assertIn(file_id, self.personal.files)

    def test_keeping_an_accounts_copies_also_withdraws_a_move(self):
        file_id = self.copy()
        self.choose("Example-1", "2002")
        self.do({"job": "choice_changed", "account": "1001", "repo_id": "Example-1"})
        self.do({"job": "keep", "account": "1001"})
        self.do({"job": "run", "again": True})
        self.assertIn(file_id, self.personal.files)
        self.assertEqual(len(self.google.copies("2002")), 1)

    def test_an_interrupted_restore_drops_the_unencrypted_archive_first_and_is_cleaned_later(self):
        file_id = self.copy()
        def kill(worker, message):
            if message.get("need") == "open":
                Path(message["plain"]).write_bytes(b"unencrypted")
                worker.kill()
                worker.wait()
                raise Cancelled
        with self.assertRaises(Cancelled):
            self.restore(file_id, watch=kill)
        self.assertEqual(len(list(self.drive.glob(".repohub-restore-*/copy.tar.gz"))), 1)
        self.assertEqual(self.do({"job": "clean"})["result"], "finished")
        self.assertEqual(list(self.drive.glob(".repohub-restore-*")), [])

        found = []
        def check():
            if any(message.get("stage") == "unpacking" for message in said):
                raise Cancelled()
        def remove(folders, path):
            found.append(list(self.drive.glob(".repohub-restore-*/copy.tar.gz")))
            return original(folders, path)
        said, original = [], WorkFolders.remove
        restore = DriveRestore(self.drive, self.restores, lambda encrypted, plain: age_tools.decrypt(self.code, encrypted, plain),
                               check, lambda **facts: said.append(facts))
        with patch.object(WorkFolders, "remove", remove), self.assertRaises(Cancelled):
            restore.run(DriveClient("1001", lambda refused: self.google.token_for("1001"), self.google.address), file_id, None)
        self.assertEqual(found[0], [], "The unencrypted archive is gone before anything slow is removed")

    def test_the_worker_never_repeats_a_secret(self):
        self.google.fail("GET", "generateIds", 401)
        file_id = self.copy()
        self.restore(file_id)
        said = json.dumps(self.messages)
        for secret in (self.code, "access-", "upload_id=", "personal@example.test"):
            self.assertNotIn(secret, said)

    def test_two_workers_never_run_at_once(self):
        waiting = self.start({"job": "run"})
        while json.loads(waiting.stdout.readline()).get("need") != "token":
            pass
        script = ("import sys; sys.path.insert(0, sys.argv[1])\nimport drive_worker\ndrive_worker.LOCK_WAIT_SECONDS = 0.3\n"
                  "drive_worker.main(api=sys.argv[2])")
        second = self.start({"job": "run"}, script)
        self.assertEqual(json.loads(second.stdout.readline()), {"event": "done", "result": "busy"})

    def test_the_worker_ends_when_the_app_is_gone_or_asks(self):
        for end in (lambda worker: worker.stdin.close(), lambda worker: worker.send_signal(signal.SIGTERM)):
            worker = self.start({"job": "run"})
            while json.loads(worker.stdout.readline()).get("need") != "token":
                pass
            end(worker)
            worker.wait(timeout=5)
            self.assertIn('"cancelled"', worker.stdout.read())

    def test_unreadable_records_are_only_set_aside_when_asked(self):
        file_id = self.copy()
        (self.drive / "state.json").write_text("{")
        self.assertEqual(self.do({"job": "run"})["result"], "records_unreadable")
        self.assertEqual(self.do({"job": "remove", "account": "1001"})["result"], "records_unreadable")
        self.assertEqual(self.restore(file_id)["result"], "restored", "Restoring doesn't need the records")
        self.assertEqual(self.do({"job": "start_over"})["result"], "finished")
        self.assertEqual(len(list(self.drive.glob("state-set-aside-*.json"))), 1)
        self.assertEqual(self.do({"job": "run"})["result"], "finished")
        self.assertIn(file_id, self.personal.files, "The earlier copy is no longer recorded, so it stays")

    def test_an_unexpected_failure_is_reported_by_its_kind_only(self):
        answer = self.do({"job": "synthetic private words"})
        self.assertEqual(answer, {"event": "done", "result": "failed", "reason": "unexpected", "error_type": "ValueError"})


class ClientTests(DriveCase):
    def test_a_redirect_is_never_followed_with_the_token(self):
        elsewhere = type(self.google)().start()
        self.addCleanup(elsewhere.stop)
        def redirect(handler):
            handler.answer(302, headers={"Location": elsewhere.address + "/drive/v3/about"})
        with patch("fake_google.ROUTES", (("GET", "/drive/v3/about", redirect), *fake_google.ROUTES)):
            with self.assertRaises(DriveError):
                self.client("1001").free_bytes()
        self.assertEqual(elsewhere.requests, [])

    def test_an_upload_address_outside_google_is_refused(self):
        client = self.client("1001")
        self.google.address, real = "http://127.0.0.1:1", self.google.address
        client.api = real
        with self.assertRaises(DriveError) as failure:
            client.start_upload({"id": "x"}, 5)
        self.assertEqual(failure.exception.reason, "unexpected")

    def test_a_not_found_page_from_something_else_is_no_answer(self):
        self.google.fail("GET", "/drive/v3/files/", 404, reason="somethingElse")
        with self.assertRaises(DriveError):
            self.client("1001").look("x")
        self.assertIsNone(self.client("1001").look("x"))

    def test_a_refused_token_is_replaced_once_and_then_reported(self):
        self.google.fail("GET", "/drive/v3/about", 401, times=9)
        with self.assertRaises(DriveError) as failure:
            self.client("1001").free_bytes()
        self.assertEqual(failure.exception.reason, "signed_out")

    def test_no_limit_means_room(self):
        self.assertIsNone(self.client("1001").free_bytes())
        self.personal.limit = 10
        self.assertEqual(self.client("1001").free_bytes(), 10)
