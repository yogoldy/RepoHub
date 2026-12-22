"""An unchanged folder is read about once a day; anything that may have changed is read at once."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import repohub
from content_checks import (DAY, CheckMemory, RoutineChecks, check_interval, due_after, low_priority,
                            outdated_after)
from repohub import Hub, workspace_id
from source_tree import change_stamp, fingerprint, tree_entries


def edit_keeping_size_and_time(path, text):
    before = path.stat()
    assert before.st_size == len(text)
    path.write_text(text)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


class CheckTimingTests(unittest.TestCase):
    def test_old_default_becomes_daily_and_a_chosen_value_is_kept(self):
        self.assertEqual(check_interval({}), DAY)
        self.assertEqual(check_interval({'verification_seconds': 900}), DAY)
        self.assertEqual(check_interval({'verification_seconds': 3600}), 3600)
        self.assertEqual(check_interval({'verification_seconds': 0}), 0)
        self.assertEqual(check_interval({'verification_seconds': 900, 'content_check_seconds': 900}), 900)
        for broken in (True, 'often', None, -5, float('nan'), float('inf')):
            self.assertEqual(check_interval({'content_check_seconds': broken}), DAY)

    def test_checks_are_spread_within_a_day_and_wait_longer_on_battery(self):
        moments = [due_after('folder-%d' % number, DAY, 'adapter') for number in range(40)]
        self.assertTrue(all(0.75 * DAY <= moment <= DAY for moment in moments))
        self.assertGreater(max(moments) - min(moments), DAY / 8)
        for power in ('battery', 'unknown'):
            self.assertEqual(due_after('folder-1', DAY, power), 2 * moments[1])
            self.assertLess(due_after('folder-1', DAY, power), outdated_after(DAY))

    def test_one_routine_check_leaves_room_before_the_next_except_when_overdue(self):
        now = [0]
        checks = RoutineChecks(lambda: now[0])
        self.assertTrue(checks.due('a', DAY, DAY, 'adapter'))
        checks.finished(40, DAY)
        now[0] = 199
        self.assertFalse(checks.due('b', DAY, DAY, 'adapter'))
        self.assertTrue(checks.due('b', outdated_after(DAY), DAY, 'battery'))
        now[0] = 200
        self.assertTrue(checks.due('b', DAY, DAY, 'adapter'))
        self.assertFalse(checks.due('b', 0.7 * DAY, DAY, 'adapter'))

    def test_low_priority_always_ends(self):
        with self.assertRaises(ValueError):
            with low_priority():
                raise ValueError('the work failed')

    def test_unreadable_or_incomplete_saved_answers_are_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'content-checks.json'
            memory = CheckMemory(path, repohub.atomic_json)
            for text in ('', '[]', '{"version":2,"checks":{}}', '{"version":1,"checks":[]}',
                         '{"version":1,"checks":{"a":{"state":"matched"}}}'):
                path.write_text(text)
                self.assertEqual(memory.load(), {})


class ContentCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.repo = self.base / 'repos/Example'
        self.repo.mkdir(parents=True)
        self.file = self.repo / 'work.txt'
        self.file.write_text('first')
        (self.base / 'cloud').mkdir()
        self.config = {'repos_root': str(self.base / 'repos'), 'backup_root': str(self.base / 'cloud/Backups'),
                       'state_dir': str(self.base / 'state'), 'retention': 'latest', 'verification_seconds': 900}
        self.hub = Hub(self.config)
        self.hub.backup()
        self.key = workspace_id('Example')

    def row(self, hub=None):
        return (hub or self.hub).status['repos'][0]

    def reads(self):
        return patch('repohub.verify_current', wraps=repohub.verify_current)

    def age_answer(self, seconds):
        old = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        self.hub.verifications[self.key]['checked_at'] = old

    def test_unchanged_folder_is_read_daily_not_every_fifteen_minutes(self):
        with self.reads() as verify:
            for age in (0, 901, DAY // 2):
                self.age_answer(age)
                self.hub.scan()
            self.assertEqual(verify.call_count, 0)
            self.assertEqual(self.row()['verification']['state'], 'matched')
            self.hub.power = 'adapter'
            self.age_answer(DAY)
            self.hub.scan()
            self.assertEqual(verify.call_count, 1)
            self.hub.scan(force=True)
            self.assertEqual(verify.call_count, 2)

    def test_edit_that_keeps_size_and_modified_time_is_caught_by_the_next_scan(self):
        saved = tree_entries(self.repo)
        edit_keeping_size_and_time(self.file, 'other')
        changed = tree_entries(self.repo)
        self.assertEqual(fingerprint(saved), fingerprint(changed))
        self.assertNotEqual(change_stamp(saved), change_stamp(changed))
        self.hub.scan(deep=False)
        self.assertNotEqual(self.row()['verification']['state'], 'matched')
        self.hub.scan()
        self.assertEqual(self.row()['verification']['state'], 'different')
        self.assertTrue(self.row()['needs_backup'])

    def test_such_an_edit_is_backed_up_by_a_scheduled_run_without_a_scan(self):
        before = self.hub.index[self.key]['sha256']
        edit_keeping_size_and_time(self.file, 'other')
        self.hub.backup(reason='scheduled')
        self.assertNotEqual(self.hub.index[self.key]['sha256'], before)

    def test_scheduled_run_reuses_a_recent_check_and_a_manual_backup_never_does(self):
        with self.reads() as verify:
            def times():  # The app's own saved data is backed up too, and is not counted here.
                return sum(call.args[0] == self.repo for call in verify.call_args_list)
            self.hub.backup(reason='scheduled')
            self.assertEqual(times(), 0)
            self.hub.backup(reason='manual')
            self.assertEqual(times(), 1)
            self.age_answer(DAY)
            self.hub.backup(reason='scheduled')
            self.assertEqual(times(), 2)
        self.assertEqual(self.hub.status['backup']['errors'], [])

    def test_restart_reuses_an_answer_only_for_the_same_folder_and_archive(self):
        with self.reads() as verify:
            again = Hub(self.config)
            again.scan()
            self.assertEqual((verify.call_count, self.row(again)['verification']['state']), (0, 'matched'))
            edit_keeping_size_and_time(self.file, 'other')
            again = Hub(self.config)
            again.scan()
            self.assertEqual((verify.call_count, self.row(again)['verification']['state']), (1, 'different'))

    def test_archive_replaced_while_the_app_was_closed_is_noticed(self):
        archive = Path(self.hub.index[self.key]['archive'])
        info, data = archive.stat(), bytearray(archive.read_bytes())
        data[len(data) // 2] ^= 1
        archive.write_bytes(data)
        os.utime(archive, ns=(info.st_atime_ns, info.st_mtime_ns))
        again = Hub(self.config)
        again.scan()
        self.assertEqual(self.row(again)['verification']['state'], 'error')
        self.assertTrue(self.row(again)['needs_backup'])

    def test_finished_upload_costs_one_archive_read_and_keeps_the_time_of_the_check(self):
        archive = Path(self.hub.index[self.key]['archive'])
        self.age_answer(3600)
        checked = self.hub.verifications[self.key]['checked_at']
        info = archive.stat()
        os.utime(archive, ns=(info.st_atime_ns, info.st_mtime_ns))  # Only the change time moves, as after an upload.
        with self.reads() as verify:
            self.hub.scan()
            self.assertEqual(verify.call_count, 0)
        self.assertEqual(self.row()['verification']['state'], 'matched')
        self.assertEqual(self.row()['verification']['checked_at'], checked)

    def test_answers_of_forgotten_folders_are_not_kept(self):
        self.hub.verifications['gone'] = dict(self.hub.verifications[self.key])
        self.hub.backup(reason='scheduled')
        self.hub.scan()
        self.assertNotIn('gone', self.hub.verifications)

    def test_included_folder_gets_the_same_checks(self):
        outside = self.base / 'elsewhere'
        outside.mkdir()
        (outside / 'notes.txt').write_text('kept outside')
        (self.repo / 'linked').symlink_to(outside)
        self.hub.scan()
        choices = {'linked_folders': {'linked': 'include'}, 'checkouts': 'committed_only'}
        self.hub.save_outside_choices(self.key, {
            'choices': choices, 'revision': self.hub.outside_status(self.key)['revision']})
        self.hub.backup()
        with self.reads() as verify:
            self.hub.backup(reason='scheduled')
            self.assertEqual(verify.call_count, 0)
        self.hub.scan()
        self.assertFalse(self.row()['needs_backup'])
        edit_keeping_size_and_time(outside / 'notes.txt', 'KEPT outside')
        for scan in ({}, {}, {'deep': False}, {'force': True}, {}):
            self.hub.scan(**scan)
            self.assertTrue(self.row()['needs_backup'], 'An answer that the contents differ is not forgotten')
        reopened = Hub(self.hub.config)
        reopened.scan()
        self.assertTrue(reopened.status['repos'][0]['needs_backup'])
        before = self.hub.index[self.key]['linked']['linked']['sha256']
        self.hub.backup(reason='scheduled')
        self.assertNotEqual(self.hub.index[self.key]['linked']['linked']['sha256'], before)
        self.hub.scan()
        self.assertFalse(self.row()['needs_backup'])
        with self.reads() as verify:
            self.hub.scan()
            self.assertEqual(verify.call_count, 0)
            self.hub.scan(force=True)
            self.assertEqual(verify.call_count, 2, 'A rescan reads the repo and its included folder')
        saved = Path(self.hub.index[self.key]['linked']['linked']['archive'])
        data, info = bytearray(saved.read_bytes()), saved.stat()
        data[100] ^= 1
        saved.write_bytes(data)
        os.utime(saved, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.hub.scan()
        self.assertTrue(self.row()['needs_backup'], 'A damaged archive of an included folder is noticed')
        self.hub.backup(reason='scheduled')
        self.hub.scan()
        self.assertFalse(self.row()['needs_backup'])


if __name__ == '__main__':
    unittest.main()
