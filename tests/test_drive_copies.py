"""Encrypted copies against a fake Google that fails in every way we could think of."""
import hashlib
import json
import os
import random
import subprocess
from unittest.mock import patch

import age_tools
from drive_client import DriveError
from drive_copies import FOLDER_NAME, NOTE, RecordsUnreadable, Records
from drive_fixture import DAY, HOUR, DriveCase
from restore_engine import Cancelled


class DriveCopyTests(DriveCase):
    def setUp(self):
        super().setUp()
        self.backup("Example-1", "first")
        self.choose("Example-1", "1001")

    def second_backup(self, contents="second"):
        self.now += DAY + 1
        return self.backup("Example-1", contents)

    def noise(self, size=1_500_000):
        """Contents that don't compress, so that an upload has several pieces."""
        return random.Random(7).randbytes(size).hex()

    def content(self, item):
        encrypted, plain = self.base / "opened.age", self.base / "opened.tar.gz"
        encrypted.write_bytes(item["bytes"])
        self.assertTrue(age_tools.decrypt(self.code, encrypted, plain))
        return subprocess.run(["/usr/bin/tar", "-xOzf", str(plain), "*/notes.txt"], capture_output=True, check=True).stdout.decode()

    # Copying

    def test_a_chosen_folder_gets_one_encrypted_copy_that_reveals_no_name(self):
        status = self.run_once()
        self.assertEqual(status["folders"]["Example-1"]["state"], "saved")
        (copy,) = self.google.copies("1001")
        self.assertEqual(self.content(copy), "first")
        visible = json.dumps([{key: value for key, value in item.items() if key != "bytes"} for item in self.personal.files.values()])
        archive = self.index["Example-1"]
        for private in ("Example", "source", archive["sha256"], archive["content_signature"]):
            self.assertNotIn(private, visible)
        self.assertNotIn(b"Example", copy["bytes"])
        self.assertEqual(self.google.copies("2002"), [])
        self.assertEqual(self.outgoing(), [])

    def test_a_note_and_a_folder_are_made_once(self):
        self.run_once()
        self.second_backup()
        self.run_once()
        names = sorted(item["name"] for item in self.personal.files.values() if item["appProperties"]["repohub"] != "copy")
        self.assertEqual(names, [NOTE_NAME := "How to open these files.txt", FOLDER_NAME])
        note = next(item for item in self.personal.files.values() if item["name"] == NOTE_NAME)
        self.assertEqual(note["bytes"].decode(), NOTE)
        self.assertNotIn("Example", NOTE)

    def test_an_earlier_note_is_renewed_but_never_one_that_somebody_changed(self):
        self.run_once()
        note = next(item for item in self.personal.files.values() if item["appProperties"]["repohub"] == "note")
        earlier = b"The instructions of an earlier version"

        def copy_again(text, contents):
            records = json.loads((self.state / "drive/state.json").read_text())
            records["places"]["1001"].pop("note_version", None)
            (self.state / "drive/state.json").write_text(json.dumps(records))
            note["bytes"] = contents
            self.second_backup(text)
            with patch("drive_copies.EARLIER_NOTES", {hashlib.sha256(earlier).hexdigest()}):
                self.run_once()
            self.assertEqual([self.content(copy) for copy in self.google.copies("1001")], [text])
        copy_again("second", earlier)
        self.assertEqual(note["bytes"].decode(), NOTE)
        copy_again("third", b"My own remarks")
        self.assertEqual(note["bytes"], b"My own remarks")
        self.google.fail("PATCH", "/upload/", 403, reason="insufficientFilePermissions")
        copy_again("fourth", earlier)
        self.assertEqual(note["bytes"], earlier)

    def test_nothing_is_sent_when_everything_is_off_or_unchanged(self):
        self.choose("Example-1", None)
        self.run_once()
        self.assertEqual(self.google.requests, [])
        self.choose("Example-1", "1001")
        self.run_once()
        before = len(self.google.requests)
        self.now += HOUR
        self.run_once()
        self.assertEqual(len(self.google.requests), before)

    def test_a_changed_folder_is_copied_at_most_once_a_day(self):
        self.run_once()
        self.now += HOUR
        self.backup("Example-1", "second")
        self.assertTrue(self.run_once()["folders"]["Example-1"]["newer"])
        self.assertEqual(self.google.count("POST", "uploadType=resumable"), 1)
        self.now += DAY
        self.assertFalse(self.run_once()["folders"]["Example-1"]["newer"])
        (copy,) = self.google.copies("1001")
        self.assertEqual(self.content(copy), "second")

    def test_included_folders_get_their_own_copy(self):
        self.backup("Example-1", "linked contents", part="linked/assets")
        status = self.run_once()
        self.assertEqual(status["folders"]["Example-1"]["state"], "saved")
        self.assertEqual({self.content(item) for item in self.google.copies("1001")}, {"first", "linked contents"})

    def test_a_reused_name_for_another_source_never_replaces_the_earlier_copy(self):
        self.backup("Example-1", "one checkout", part="checkouts/feature", source="/synthetic/one")
        self.run_once()
        self.now += DAY + 1
        self.backup("Example-1", "another checkout", part="checkouts/feature", source="/synthetic/two")
        self.run_once()
        self.assertEqual({self.content(item) for item in self.google.copies("1001")}, {"first", "one checkout", "another checkout"})

    def test_an_unusable_or_altered_archive_is_never_copied(self):
        self.index["Example-1"]["unusable"] = "contents_differ"
        (self.state / "backups.json").write_text(json.dumps(self.index))
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "backup_unusable")
        entry = self.backup("Example-1", "third")
        with open(entry["archive"], "r+b") as archive:
            archive.seek(30)
            archive.write(b"XX")
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "archive_changed")
        self.assertEqual(self.google.copies("1001"), [])
        self.assertEqual(self.outgoing(), [])

    def test_a_public_key_that_was_not_tested_is_refused(self):
        _, other = age_tools.new_code()
        self.settings["recipient"] = other  # Without the fingerprint that the test of the code recorded.
        self.choose("Example-1", "1001")
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "key_changed")
        self.assertEqual(self.google.count("POST", "/upload/"), 0)

    def test_no_unencrypted_file_is_written_while_encrypting(self):
        seen = []
        def look(**facts):
            if facts.get("stage") == "encrypting":
                seen.append([(path.name, path.read_bytes()[:4]) for path in self.drive.rglob("*") if path.is_file()])
        self.copies(report=look).run()
        self.assertTrue(any(name.endswith(".age") for files in seen for name, _ in files))
        self.assertFalse(any(start.startswith(b"\x1f\x8b") for files in seen for _, start in files))

    # Accounts

    def test_another_signed_in_account_stops_everything(self):
        self.run_once()
        self.second_backup()
        self.signed_in["1001"] = "2002"
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "wrong_account")
        self.assertEqual(self.google.copies("2002"), [])
        self.assertEqual(self.deletions(), [])

    def test_the_account_is_checked_for_every_new_token_before_it_is_used(self):
        self.google.fail("POST", "uploadType=resumable", 401)
        answers = iter(["1001", "2002"])
        self.token = lambda account, refused: self.google.token_for(next(answers))
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "wrong_account")
        self.assertEqual(self.google.copies("2002"), [])

    def test_an_expired_token_is_replaced_and_a_withdrawn_one_asks_to_connect(self):
        self.google.fail("GET", "generateIds", 401)
        self.assertEqual(self.run_once()["folders"]["Example-1"]["state"], "saved")
        self.second_backup()
        def withdrawn(account, refused):
            raise DriveError("signed_out")
        self.token = withdrawn
        status = self.run_once()["folders"]["Example-1"]
        self.assertEqual((status["problem"], status["state"]), ("signed_out", "saved"))
        self.assertEqual(len(self.google.copies("1001")), 1)

    def test_choosing_another_account_keeps_the_copy_in_the_first_one(self):
        self.run_once()
        self.choose("Example-1", "2002")
        status = self.run_once()
        self.assertEqual((len(self.google.copies("1001")), len(self.google.copies("2002"))), (1, 1))
        self.assertEqual(sorted(item["in_use"] for item in status["copies"]), [False, True])

    def move(self, account, earlier="1001", key="Example-1"):
        self.choose(key, account)
        return self.copies().choice_changed(key, earlier)

    def test_after_a_move_the_earlier_copy_is_deleted_only_once_the_new_one_is_confirmed(self):
        self.run_once()
        self.assertTrue(self.move("2002"))
        self.assertEqual([(item["in_use"], item["moved"]) for item in self.status()["copies"]], [(False, True)])
        self.google.fail("PUT", "/upload/", "hang_up", times=50)
        self.run_once()
        self.assertEqual((len(self.google.copies("1001")), self.google.copies("2002"), self.deletions()), (1, [], []))
        self.google.faults.clear()
        self.run_once(again=True)
        self.assertEqual((self.google.copies("1001"), len(self.google.copies("2002"))), ([], 1))
        self.assertEqual([slot["account"] for slot in self.saved().values()], ["2002"])

    def test_after_a_move_the_earlier_copy_stays_while_the_new_one_is_gone_or_unusable(self):
        def trash(google_file):
            google_file["trashed"] = True

        def practice_failed(_):
            (self.state / "unusable-archives.json").write_text("not readable")
        for spoil in (trash, practice_failed):
            with self.subTest(spoil.__name__):
                self.setUp()
                self.backup("Example-1", "first")
                self.choose("Example-1", "1001")
                self.run_once()
                self.move("2002")
                self.google.fail("DELETE", "/", 503, times=50)
                self.run_once()
                self.google.faults.clear()
                (new,) = [slot["current"]["file_id"] for slot in self.saved().values() if slot["account"] == "2002"]
                spoil(self.work.files[new])
                self.google.requests.clear()
                self.run_once(again=True)
                self.assertEqual((len(self.google.copies("1001")), self.deletions()), (1, []))

    def moved_but_not_deleted(self):
        """The new account has its copy, and Google refused to delete the earlier one."""
        self.run_once()
        self.move("2002")
        self.google.fail("DELETE", "/", 503, times=50)
        self.run_once()
        self.google.faults.clear()
        self.assertEqual((len(self.google.copies("1001")), len(self.google.copies("2002"))), (1, 1))

    def test_a_failed_deletion_after_a_move_is_only_repeated_while_the_new_copy_is_proven(self):
        self.moved_but_not_deleted()
        (new,) = [slot["current"]["file_id"] for slot in self.saved().values() if slot["account"] == "2002"]
        self.work.files[new]["trashed"] = True
        self.google.requests.clear()
        self.run_once(again=True)
        self.assertEqual((len(self.google.copies("1001")), self.deletions()), (1, []))
        self.work.files[new]["trashed"] = False
        self.run_once(again=True)
        self.assertEqual((self.google.copies("1001"), len(self.google.copies("2002"))), ([], 1))

    def test_unlinking_the_new_account_leaves_the_earlier_copy(self):
        self.moved_but_not_deleted()
        self.choose("Example-1", None)  # Unlinking turns its folders off, and here deletes its copies.
        copies = self.copies()
        self.assertTrue(copies.remove_chosen([copy_id for copy_id, slot in copies.records.copies.items() if slot["account"] == "2002"]))
        self.assertFalse(any(item["moved"] for item in self.status()["copies"]))
        self.run_once(again=True)
        self.assertEqual((len(self.google.copies("1001")), self.google.copies("2002")), (1, []))
        self.choose("Example-1", "2002")  # Turned on again later. That is no move, and its dialog names no deletion.
        self.run_once(again=True)
        self.assertEqual((len(self.google.copies("1001")), len(self.google.copies("2002"))), (1, 1))

    def test_changing_back_after_a_failed_deletion_keeps_the_earlier_copy(self):
        self.moved_but_not_deleted()
        self.move("1001", earlier="2002")
        self.google.requests.clear()
        self.run_once(again=True)
        self.assertEqual((len(self.google.copies("1001")), self.google.copies("2002")), (1, []))

    def test_changing_back_after_a_deletion_with_a_lost_answer_makes_a_new_copy_at_once(self):
        self.run_once()
        self.move("2002")
        self.google.fail("DELETE", "/", 503, times=50)
        self.run_once()
        self.google.faults.clear()
        (old,) = [slot["current"]["file_id"] for slot in self.saved().values() if slot["account"] == "1001"]
        del self.personal.files[old]
        self.move("1001", earlier="2002")
        self.run_once(again=True)
        self.assertEqual(len(self.google.copies("1001")), 1)

    def test_turning_off_after_a_move_keeps_the_copy_of_a_part_that_is_gone(self):
        self.backup("Example-1", "library", part="linked/Lib")
        self.run_once()
        self.move("2002")
        self.backup("Example-1", "without the part")
        self.move(None, earlier="2002")
        self.run_once(again=True)
        self.assertEqual([slot["part"] for slot in self.saved().values() if slot["current"]], ["linked/Lib"])
        self.assertEqual(len(self.google.copies("1001")), 1)

    def test_an_older_copy_in_the_new_account_never_costs_the_newer_one(self):
        self.run_once()
        self.choose("Example-1", "2002")  # The first copy stays, as after unlinking with Keep.
        self.now += HOUR
        self.backup("Example-1", "second")
        self.run_once()
        self.move("1001", earlier="2002")
        self.run_once()
        self.assertEqual((len(self.google.copies("1001")), len(self.google.copies("2002")), self.deletions()), (1, 1, []))
        self.now += DAY
        self.run_once()
        self.assertEqual((len(self.google.copies("1001")), self.google.copies("2002")), (1, []))

    def test_changing_back_keeps_the_copy_and_turning_off_deletes_every_one(self):
        self.run_once()
        self.move("2002")
        self.choose("Example-1", "1001")  # The app ended before it could report this change.
        self.run_once()
        self.assertEqual((len(self.google.copies("1001")), self.deletions()), (1, []))
        self.move("1001", earlier="2002")
        self.assertFalse(any(slot.get("moved") for slot in self.saved().values() if slot["account"] == "1001"))
        self.move("2002")
        self.assertTrue(self.move(None, earlier="2002"))
        self.assertEqual((self.google.copies("1001"), self.google.copies("2002"), self.saved()), ([], [], {}))

    def test_one_part_that_was_not_copied_again_keeps_its_earlier_copy(self):
        self.backup("Example-1", "library", part="linked/Lib")
        self.run_once()
        self.move("2002")
        self.backup("Example-1", "a newer backup, without the part")
        self.run_once()
        self.assertEqual([slot["part"] for slot in self.saved().values() if slot["account"] == "1001"], ["linked/Lib"])
        self.assertEqual((len(self.google.copies("1001")), len(self.google.copies("2002"))), (1, 1))

    # Replacing

    def test_the_old_copy_is_deleted_only_after_the_new_one_is_confirmed(self):
        self.run_once()
        old = self.slot()["current"]["file_id"]
        self.second_backup()
        def at_deletion(method, path):
            if method == "DELETE":
                self.assertTrue(path.endswith(old))
                self.assertNotEqual(self.slot()["current"]["file_id"], old)
                self.assertEqual([item["file_id"] for item in self.slot()["replaced"]], [old])
                self.assertEqual(len(self.google.copies("1001")), 2)
        self.google.on_request = at_deletion
        self.run_once()
        self.assertEqual(self.deletions(), [old])
        self.assertEqual(len(self.google.copies("1001")), 1)

    def test_a_damaged_upload_is_removed_and_never_replaces_the_good_copy(self):
        self.run_once()
        good = self.slot()["current"]["file_id"]
        self.second_backup()
        self.google.damage_uploads = 1
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "damaged")
        self.assertEqual([item["id"] for item in self.google.copies("1001")], [good])
        self.assertNotIn(good, self.deletions())
        self.now += HOUR
        self.run_once()
        self.assertEqual(self.slot()["current"]["file_id"], good, "It waits before trying again")
        self.run_once(again=True)
        self.assertEqual(self.content(*self.google.copies("1001")), "second")

    def test_a_missing_checksum_is_not_a_confirmation(self):
        self.run_once()
        good = self.slot()["current"]["file_id"]
        self.second_backup()
        self.google.hide_checksums = 1000
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "unconfirmed")
        self.assertEqual(self.slot()["current"]["file_id"], good)
        self.assertEqual(self.deletions(), [])
        self.now += 601
        self.run_once()  # Google still gives none, so the encrypted file is read back.
        self.assertNotEqual(self.slot()["current"]["file_id"], good)
        self.assertEqual(self.deletions(), [], "The replaced copy waits until both can be told apart")
        self.google.hide_checksums = 0
        self.run_once()
        self.assertEqual(self.deletions(), [good])

    def test_a_missing_checksum_doesnt_hide_damage(self):
        self.google.hide_checksums, self.google.damage_uploads = 1000, 1
        self.run_once()
        self.now += 601
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "damaged")
        self.assertIsNone(self.slot()["current"])

    def test_replaced_copies_stay_while_the_new_one_is_gone_or_unusable(self):
        for trouble in ("trashed", "missing", "unusable", "changed"):
            with self.subTest(trouble):
                self.setUp()
                self.run_once()
                old = self.slot()["current"]["file_id"]
                self.google.fail("DELETE", "/drive/v3/files/", 503)
                self.second_backup()
                self.run_once()
                self.assertEqual(len(self.google.copies("1001")), 2)
                new = self.slot()["current"]["file_id"]
                if trouble == "trashed":
                    self.personal.files[new]["trashed"] = True
                elif trouble == "missing":
                    del self.personal.files[new]
                elif trouble == "changed":
                    self.personal.files[new]["bytes"] = b"somebody else's"
                else:
                    self.index["Example-1"]["unusable"] = "contents_differ"
                    (self.state / "backups.json").write_text(json.dumps(self.index))
                self.google.requests.clear()
                self.run_once()
                self.assertIn(old, self.personal.files)
                self.assertEqual(self.deletions(), [])

    def test_a_copy_of_an_unusable_archive_never_replaces_the_good_one_even_after_a_new_backup(self):
        """Its mark leaves the latest backups together with the archive, so it is remembered separately."""
        for sent in (False, True):
            with self.subTest(sent=sent):
                self.setUp()
                self.run_once()
                good = self.slot()["current"]["file_id"]
                bad = self.second_backup()
                if sent:
                    self.google.fail("DELETE", "/drive/v3/files/", 503)
                    self.run_once()  # Confirmed, but the earlier copy could not be deleted yet.
                else:
                    self.google.fail("POST", "/upload/", 503, times=20)
                    self.run_once()  # Encrypted, and nothing sent.
                (self.state / "unusable-archives.json").write_text(json.dumps([bad["sha256"]]))
                self.backup("Example-1", "third")
                self.google.faults.clear()
                current_when_deleting = set()
                def watch(method, path):
                    if method == "DELETE":
                        current_when_deleting.add(self.slot()["current"]["archive_sha256"])
                self.google.on_request = watch
                self.run_once(again=True)
                self.assertEqual(current_when_deleting, {self.index["Example-1"]["sha256"]})
                self.assertNotIn(good, self.personal.files)
                self.assertEqual(self.slot()["current"]["archive_sha256"], self.index["Example-1"]["sha256"],
                                 "The good archive is copied without waiting a day")

    def test_nothing_is_deleted_while_the_list_of_unusable_archives_cant_be_read(self):
        self.run_once()
        self.second_backup()
        (self.state / "unusable-archives.json").write_text("{")
        self.run_once()
        self.assertEqual((len(self.google.copies("1001")), self.deletions()), (2, []))

    def test_an_incomplete_answer_changes_and_deletes_nothing(self):
        for name in ("size", "trashed", "ownedByMe"):
            with self.subTest(name):
                self.setUp()
                self.run_once()
                good = self.slot()["current"]["file_id"]
                self.google.leave_out = name
                self.now += 86401
                self.run_once()
                self.assertEqual(self.slot()["current"]["file_id"], good)
                self.backup("Example-1", "second")
                self.now += 86401
                self.run_once()
                self.assertEqual(self.deletions(), [])
                self.assertIn(good, self.personal.files)

    def test_only_a_recorded_unchanged_file_with_our_marker_is_deleted(self):
        changes = {
            "no marker": lambda item: item.pop("appProperties"),
            "another copy": lambda item: item["appProperties"].update(repohub_copy="0" * 12),
            "another upload": lambda item: item["appProperties"].update(repohub_upload="0" * 16),
            "another owner": lambda item: item.update(ownedByMe=False),
            "new contents": lambda item: item.update(bytes=b"somebody else's"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                self.setUp()
                self.run_once()
                old = self.slot()["current"]["file_id"]
                self.second_backup()
                def alter(method, path):
                    if method == "POST" and "resumable" in path:
                        change(self.personal.files[old])
                self.google.on_request = alter
                self.run_once()
                self.assertIn(old, self.personal.files)
                self.assertEqual(self.deletions(), [])
                self.assertEqual(self.slot()["replaced"], [], "It is forgotten, not asked about for ever")

    def test_unknown_files_and_folders_are_never_deleted(self):
        self.personal.files["stranger"] = {"id": "stranger", "name": "x", "mimeType": "a/b", "trashed": False, "ownedByMe": True,
                                           "createdTime": "", "appProperties": {"repohub": "copy", "repohub_copy": "0" * 12}, "bytes": b"x"}
        self.run_once()
        self.second_backup()
        self.run_once()
        folder = next(key for key, item in self.personal.files.items() if item["name"] == FOLDER_NAME)
        self.assertIn("stranger", self.personal.files)
        self.assertNotIn(folder, self.deletions())
        self.assertEqual(len(self.deletions()), 1)

    # Room

    def test_without_room_for_both_the_old_copy_stays(self):
        self.run_once()
        old = self.slot()["current"]["file_id"]
        self.personal.limit = self.personal.usage() + 60 * 1024 ** 2 // 2
        self.second_backup()
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "no_room")
        self.assertEqual([item["id"] for item in self.google.copies("1001")], [old])
        self.assertEqual((self.deletions(), self.outgoing()), ([], []))
        self.personal.limit = None
        self.assertEqual(self.run_once(again=True)["folders"]["Example-1"]["problem"], None)

    def test_running_out_of_room_when_the_upload_starts_keeps_the_old_copy(self):
        self.run_once()
        self.second_backup()
        self.google.fail("POST", "uploadType=resumable", 403, reason="storageQuotaExceeded")
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "no_room")
        self.assertEqual((len(self.google.copies("1001")), self.deletions(), self.outgoing()), (1, [], []))

    def test_a_full_mac_stops_before_encrypting(self):
        with patch("drive_copies.shutil.disk_usage") as usage:
            usage.return_value.free = 10 ** 6
            self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "mac_full")
        self.assertIsNone(self.slot()["pending"])

    # Interruptions

    def test_every_lost_answer_ends_in_exactly_one_copy(self):
        for method, path in (("GET", "generateIds"), ("POST", "/drive/v3/files?"), ("POST", "uploadType=multipart"),
                             ("POST", "uploadType=resumable"), ("PUT", "/upload/"), ("GET", "/drive/v3/files/"), ("DELETE", "/")):
            for how in ("lose_reply", "hang_up", 503):
                with self.subTest(method=method, path=path, how=how):
                    self.setUp()
                    self.run_once()
                    self.second_backup()
                    self.personal.files = {key: item for key, item in self.personal.files.items()
                                           if item["appProperties"]["repohub"] == "copy"}  # The folder is made again too.
                    self.google.fail(method, path, how)
                    self.run_once(again=True)
                    self.run_once(again=True)
                    (copy,) = self.google.copies("1001")
                    self.assertEqual(self.content(copy), "second")
                    self.assertEqual(sum(item["name"] == FOLDER_NAME for item in self.personal.files.values()), 1)
                    self.assertEqual(self.outgoing(), [])

    def test_a_lost_last_answer_is_looked_up_before_anything_is_sent_again(self):
        self.google.fail("PUT", "/upload/", "lose_reply", after=1)  # The first PUT only asks for the position.
        self.google.fail("PUT", "/upload/", "hang_up", times=50, after=1)
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "offline")
        self.assertEqual(len(self.google.copies("1001")), 1)
        self.google.faults.clear()
        self.google.requests.clear()
        self.assertEqual(self.run_once()["folders"]["Example-1"]["state"], "saved")
        self.assertEqual(self.google.count("PUT", "/upload/") + self.google.count("POST", "/upload/"), 0)

    def test_an_interrupted_upload_continues_where_google_stopped(self):
        self.small_pieces()
        self.backup("Example-1", self.noise())
        self.google.fail("PUT", "/upload/", "hang_up", times=50, after=3)
        self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "offline")
        (session,) = self.google.sessions.values()
        received = len(session["received"])
        self.assertGreater(received, 0)
        self.google.faults.clear()
        self.google.requests.clear()
        self.run_once()
        starts = [headers["Content-Range"] for method, _, headers in self.google.requests if method == "PUT"]
        self.assertTrue(starts[1].startswith(f"bytes {received}-"), starts)
        self.assertEqual(len(self.google.copies("1001")), 1)

    def test_a_stalled_connection_and_a_half_received_piece_recover(self):
        self.small_pieces()
        self.backup("Example-1", self.noise())
        self.google.fail("PUT", "/upload/", "stall", after=1)
        self.google.fail("PUT", "/upload/", ("half", 1000), after=3)
        self.run_once()
        self.assertEqual(self.content(*self.google.copies("1001")), self.noise())

    def test_an_expired_session_starts_again_with_the_same_id(self):
        self.small_pieces()
        self.backup("Example-1", self.noise())
        self.google.fail("PUT", "/upload/", "hang_up", times=50, after=3)
        self.run_once()
        file_id = self.slot()["pending"]["file_id"]
        self.google.faults.clear()
        self.google.sessions.clear()
        self.run_once()
        self.assertEqual([item["id"] for item in self.google.copies("1001")], [file_id])

    def test_a_crash_at_any_saved_step_never_loses_or_doubles_a_copy(self):
        class Crash(BaseException):
            pass
        for step in range(1, 40):
            with self.subTest(step=step):
                self.setUp()
                self.run_once()
                self.second_backup()
                copies, saves = self.copies(), 0
                real = copies.records.save
                def save_then_crash():
                    nonlocal saves
                    real()
                    saves += 1
                    if saves == step:
                        raise Crash()
                copies.records.save = save_then_crash
                try:
                    copies.run()
                except Crash:
                    pass
                else:
                    self.assertGreater(step, 5)
                    return
                self.assertGreaterEqual(len(self.google.copies("1001")), 1)
                self.run_once()
                (copy,) = self.google.copies("1001")
                self.assertEqual(self.content(copy), "second")
                self.assertEqual(self.outgoing(), [])
        self.fail("The run never got to its end")

    def test_stopping_leaves_work_that_the_next_run_finishes(self):
        for moment in (1, 2):  # While encrypting, and while the encrypted file is read back.
            with self.subTest(moment):
                self.setUp()
                calls = iter(range(1, 1000))
                def check():
                    if next(calls) == moment:
                        raise Cancelled()
                with self.assertRaises(Cancelled):
                    self.copies(check=check).run()
                self.assertEqual(self.google.copies("1001"), [])
                self.run_once()
                self.assertEqual(len(self.google.copies("1001")), 1)
                self.assertEqual(self.outgoing(), [])

    # Things people do in Drive

    def test_a_copy_deleted_or_trashed_in_drive_is_noticed_and_made_again(self):
        for lost in ("missing", "trashed", "changed"):
            with self.subTest(lost):
                self.setUp()
                self.run_once()
                file_id = self.slot()["current"]["file_id"]
                if lost == "missing":
                    del self.personal.files[file_id]
                elif lost == "trashed":
                    self.personal.files[file_id]["trashed"] = True
                else:
                    self.personal.files[file_id]["bytes"] = b"somebody else's"
                self.now += DAY + 1
                self.google.fail("POST", "uploadType=resumable", 503, times=20)
                self.assertEqual(self.run_once()["folders"]["Example-1"]["lost"], lost)
                self.google.faults.clear()
                self.assertEqual(self.run_once()["folders"]["Example-1"]["state"], "saved")
                self.assertNotEqual(self.slot()["current"]["file_id"], file_id)
                self.assertEqual(self.deletions(), [file_id] if lost == "trashed" else [])

    def test_a_trashed_drive_folder_is_replaced_and_never_deleted(self):
        self.run_once()
        folder = next(key for key, item in self.personal.files.items() if item["name"] == FOLDER_NAME)
        for item in self.personal.files.values():
            item["trashed"] = True
        self.now += DAY + 1
        self.run_once()
        self.assertEqual(sum(not item["trashed"] and item["name"] == FOLDER_NAME for item in self.personal.files.values()), 1)
        self.assertNotIn(folder, self.deletions())

    def test_an_upload_trashed_before_it_was_confirmed_does_not_block_the_next(self):
        self.google.fail("GET", "/drive/v3/files/", 503, times=50, after=3)
        self.google.fail("PUT", "/upload/", "lose_reply", after=1)
        self.run_once()
        pending = self.slot()["pending"]["file_id"]
        self.google.faults.clear()
        if pending not in self.personal.files:
            self.run_once()
        else:
            self.personal.files[pending]["trashed"] = True
            self.assertEqual(self.run_once()["folders"]["Example-1"]["problem"], "trashed")
            self.run_once()
        self.assertEqual(self.slot()["current"]["file_id"] in self.personal.files, True)
        self.assertEqual(len(self.google.copies("1001")), 1)

    # Turning off, and folders that disappear

    def test_a_folder_that_disappears_keeps_its_copy(self):
        self.run_once()
        self.index.clear()
        (self.state / "backups.json").write_text("{}")
        self.now += 30 * DAY
        self.run_once()
        self.assertEqual((len(self.google.copies("1001")), self.deletions()), (1, []))

    def test_turning_off_keeps_the_copy_and_deleting_it_is_a_separate_choice(self):
        self.run_once()
        self.choose("Example-1", None)
        status = self.run_once()
        self.assertEqual((len(self.google.copies("1001")), self.deletions()), (1, []))
        (kept,) = status["copies"]
        self.assertFalse(kept["in_use"])
        self.assertTrue(self.copies().remove_chosen([kept["copy_id"]]))
        self.assertEqual((self.google.copies("1001"), self.saved()), ([], {}))

    def test_an_interrupted_deletion_is_finished_later(self):
        self.run_once()
        self.choose("Example-1", None)
        (copy_id,) = self.saved()
        self.google.fail("DELETE", "/", "hang_up")
        self.assertFalse(self.copies().remove_chosen([copy_id]))
        self.assertTrue(self.status()["unfinished"])
        self.run_once()
        self.assertEqual((self.google.copies("1001"), self.saved()), ([], {}))

    def test_deleting_a_folders_copy_leaves_a_changed_file_alone(self):
        self.run_once()
        self.choose("Example-1", None)
        (copy_id,) = self.saved()
        file_id = self.slot()["current"]["file_id"]
        self.personal.files[file_id]["bytes"] = b"somebody else's"
        self.copies().remove_chosen([copy_id])
        self.assertIn(file_id, self.personal.files)

    # Recovery code

    def test_a_new_code_makes_a_new_copy_and_old_ones_are_labelled_until_then(self):
        self.run_once()
        self.code, self.settings["recipient"] = age_tools.new_code()
        self.settings["key_id"] = hashlib.sha256(self.settings["recipient"].encode()).hexdigest()[:16]
        self.choose("Example-1", "1001")
        self.assertTrue(self.run_once()["folders"]["Example-1"]["old_code"])
        self.now += DAY + 1
        self.assertFalse(self.run_once()["folders"]["Example-1"]["old_code"])
        self.assertEqual(self.content(*self.google.copies("1001")), "first")

    # Records

    def test_an_account_linked_before_there_is_a_recovery_code_is_no_damage(self):
        # The app leaves out what isn't set yet, instead of writing null.
        del self.settings["recipient"], self.settings["key_id"]
        self.choose("Example-1", None)
        copies = self.copies()
        self.assertEqual((copies.settings.recipient, list(copies.settings.accounts)), (None, ["1001", "2002"]))
        self.backup("Example-1", "first")
        self.choose("Example-1", "1001")
        status = self.run_once()
        self.assertEqual(status["folders"]["Example-1"]["problem"], "key_changed", "nothing is sent without a tested code")
        self.assertEqual((self.google.copies("1001"), self.outgoing()), ([], []))

    def test_settings_that_are_not_a_list_of_choices_stop_everything(self):
        for text in ("[]", "null", "3", '{"schema": 1}', '{"accounts": [], "folders": {}}'):
            with self.subTest(text=text):
                (self.drive / "settings.json").write_text(text)
                self.assertRaises(RecordsUnreadable, self.copies)

    def test_unreadable_records_stop_everything(self):
        self.run_once()
        self.second_backup()
        good = (self.drive / "state.json").read_text()
        self.google.requests.clear()
        for damaged in ("", "{", "[]", '{"schema": 2}', good.replace('"upload_id"', '"other"'), good.replace('"replaced"', '"x"')):
            with self.subTest(damaged[:20]):
                (self.drive / "state.json").write_text(damaged)
                with self.assertRaises(RecordsUnreadable):
                    self.copies()
        (self.drive / "state.json").write_text(good)
        (self.drive / "settings.json").write_text("{")
        with self.assertRaises(RecordsUnreadable):
            self.copies()
        self.assertEqual(self.google.requests, [])

    def test_records_copied_to_another_mac_never_delete_the_first_macs_copy(self):
        self.run_once()
        first = self.slot()["current"]["file_id"]
        self.second_backup()
        self.copies(mac="another-mac").run()
        self.assertIn(first, self.personal.files)
        self.assertEqual(self.deletions(), [])
        self.assertEqual(len(list(self.drive.glob("state-from-another-mac-*.json"))), 1)

    def test_the_mac_is_recognised_again(self):
        self.assertEqual(Records(self.drive).mac, Records(self.drive).mac)
        self.assertRegex(Records(self.drive).mac, "^[0-9a-f]{32}$")

    def test_saved_files_are_private_and_hold_no_token_or_code(self):
        self.google.fail("PUT", "/upload/", "hang_up", times=50)
        self.run_once()
        self.google.faults.clear()
        self.run_once()
        for path in self.drive.rglob("*"):
            if path.is_file():
                self.assertEqual(os.stat(path).st_mode & 0o077, 0, path.name)
                text = path.read_bytes()
                for secret in (b"access-", b"refresh-", self.code.encode(), b"upload_id=" if path.name == "status.json" else b"AGE-SECRET"):
                    self.assertNotIn(secret, text)
