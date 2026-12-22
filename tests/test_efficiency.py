"""Doing less work must never mean claiming more: what is skipped, and what is always done again."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import repohub
import source_tree
from diagnostics import DiagnosticLog, read_events
from repohub import Hub, workspace_id


class EfficiencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.repo = self.base / 'repos/Example'
        self.repo.mkdir(parents=True)
        (self.repo / 'work.txt').write_text('first')
        (self.base / 'cloud').mkdir()
        self.hub = Hub({'repos_root': str(self.base / 'repos'), 'backup_root': str(self.base / 'cloud/Backups'),
                        'state_dir': str(self.base / 'state'), 'retention': 'latest'})
        self.hub.backup()
        self.key = workspace_id('Example')

    def tearDown(self):
        self.temp.cleanup()

    def row(self):
        return self.hub.status['repos'][0]

    def test_first_edit_after_a_match_is_compared_at_once_and_later_edits_wait(self):
        self.assertEqual(self.row()['verification']['state'], 'matched')
        with patch('repohub.verify_current', wraps=repohub.verify_current) as verify:
            (self.repo / 'work.txt').write_text('second')
            self.hub.scan()
            self.assertEqual((verify.call_count, self.row()['verification']['state']), (1, 'different'))
            for number in range(3):
                (self.repo / 'work.txt').write_text('edit %d' % number)
                self.hub.scan()
                self.assertTrue(self.row()['needs_backup'])
                self.assertEqual(self.row()['verification']['state'], 'different')
            self.assertEqual(verify.call_count, 1)
            self.hub.scan(force=True)
            self.assertEqual(verify.call_count, 2)

    def test_answer_that_project_files_match_is_never_kept_after_an_edit(self):
        def git(*arguments):
            subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                            *arguments], check=True, capture_output=True)
        git('init', '-q')
        git('add', '-A')
        git('commit', '-qm', 'one')
        self.hub.backup()
        git('commit', '-qm', 'two', '--allow-empty')
        self.hub.scan()
        counts = self.row()['verification']['changes']['counts']
        self.assertEqual((counts['repo_files'], counts['git_data'] > 0), (0, True))
        (self.repo / 'work.txt').write_text('important new work')
        self.hub.scan()
        self.assertEqual(self.row()['verification']['changes']['counts']['repo_files'], 1)

    def test_edited_folder_is_compared_again_once_it_settles(self):
        (self.repo / 'work.txt').write_text('second')
        self.hub.scan()
        (self.repo / 'work.txt').write_text('first')
        self.hub.scan()
        self.assertEqual(self.row()['verification']['state'], 'different', 'still the earlier, cautious answer')
        earlier = self.hub.verifications[self.key]
        earlier['checked_at'] = repohub.datetime.fromtimestamp(
            time.time() - repohub.EDITED_RECHECK_SECONDS - 1, repohub.timezone.utc).isoformat()
        self.hub.scan()
        self.assertEqual(self.row()['verification']['state'], 'matched')
        self.assertFalse(self.row()['needs_backup'])

    def age_answer(self, seconds):
        self.hub.verifications[self.key]['checked_at'] = repohub.datetime.fromtimestamp(
            time.time() - seconds, repohub.timezone.utc).isoformat()

    def test_edited_folder_that_takes_long_to_read_waits_longer_but_never_past_the_limit(self):
        (self.repo / 'work.txt').write_text('second')
        self.hub.scan()
        self.hub.scan()
        for reading, waited, compared in ((20, 399, 0), (20, 401, 1), (3600, 599, 0), (3600, 601, 1), (0, 59, 0), (0, 61, 1)):
            with self.subTest(reading=reading, waited=waited):
                self.hub.compare_seconds[self.key] = reading
                self.age_answer(waited)
                with patch('repohub.verify_current', wraps=repohub.verify_current) as verify:
                    (self.repo / 'work.txt').touch()
                    self.hub.previous_signatures[self.key] = repohub.fingerprint(repohub.tree_entries(self.repo))
                    self.hub.scan()
                    self.assertEqual(verify.call_count, compared)
                    self.assertTrue(self.row()['needs_backup'])
        self.hub.compare_seconds[self.key] = 3600
        with patch('repohub.verify_current', wraps=repohub.verify_current) as verify:
            self.hub.scan(force=True)
            self.assertEqual(verify.call_count, 1, 'a person asking never waits')
        self.hub.backup()
        self.hub.compare_seconds[self.key] = 3600
        (self.repo / 'work.txt').write_text('third')
        self.hub.scan()
        self.assertEqual(self.row()['verification']['state'], 'different', 'the first change after a match is compared at once')

    def test_long_comparison_that_files_kept_interrupting_waits_longer_too(self):
        (self.repo / 'work.txt').write_text('second')
        clock = [1000.0]
        def slow(*arguments, **options):
            clock[0] += 25
            raise repohub.SourceChanged('changed')
        with patch('repohub.time.monotonic', lambda: clock[0]), patch('repohub.verify_current', side_effect=slow) as verify:
            self.hub.scan()
            self.assertEqual((verify.call_count, self.row()['verification']['state']), (1, 'changing'))
            clock[0] += 499
            self.hub.scan()
            self.assertEqual((verify.call_count, self.row()['verification']['state']), (1, 'changing'))
            self.assertTrue(self.row()['needs_backup'])
            clock[0] += 2
            self.hub.scan()
            self.assertEqual(verify.call_count, 2)

    def test_finder_only_answer_is_never_kept_after_a_real_edit(self):
        (self.repo / '.DS_Store').write_text('view')
        self.hub.scan()
        self.assertFalse(self.row()['needs_backup'])
        (self.repo / 'work.txt').write_text('a real edit')
        self.hub.scan()
        self.assertTrue(self.row()['needs_backup'])

    def test_backup_after_a_kept_answer_copies_the_newest_contents(self):
        for text in ('second', 'third'):
            (self.repo / 'work.txt').write_text(text)
            self.hub.scan()
        self.hub.backup()
        self.assertEqual(repohub.archive_manifest(self.hub.index[self.key]['archive'], 'Example'),
                         repohub.content_manifest(self.repo))
        self.assertEqual(self.row()['verification']['state'], 'matched')

    def test_remembered_manifest_is_used_only_for_the_exact_verified_archive(self):
        cache = source_tree.ManifestCache(self.base / 'manifests')
        saved = self.hub.index[self.key]
        packed, digest = source_tree.pack_archive(saved['archive'], 'Example')
        signature = saved['content_signature']
        self.assertEqual(digest, saved['sha256'])
        cache.store(digest, packed)
        self.assertEqual(cache.load(digest, signature), packed)
        self.assertEqual(cache.path(digest).stat().st_mode & 0o777, 0o600)
        self.assertIsNone(cache.load(digest, 'another signature'))
        self.assertIsNone(cache.load('0' * 64, signature))
        cache.store(digest, {**packed, 'work.txt': source_tree.pack_file(0o644, 5, b'x' * 32)})
        self.assertIsNone(cache.load(digest, signature), 'altered contents are not believed')
        cache.path(digest).write_bytes(b'not a manifest')
        self.assertIsNone(cache.load(digest, signature))
        # A damaged compressed stream raises its own error type; it must not stop backups.
        cache.store(digest, packed)
        for position in range(10, cache.path(digest).stat().st_size, 7):
            cache.store(digest, packed)
            stored = bytearray(cache.path(digest).read_bytes())
            stored[position] ^= 0xFF
            cache.path(digest).write_bytes(stored)
            self.assertIn(cache.load(digest, signature), (None, packed))
        cache.path(digest).write_bytes(b'\x1f\x8b\x08' + bytes(7) + b'\xff' * 40)
        self.assertIsNone(cache.load(digest, signature))
        self.assertFalse(cache.path(digest).exists(), 'An unusable copy is removed')
        cache.store(digest, packed)
        cache.keep_only([])
        self.assertEqual(list((self.base / 'manifests').iterdir()), [])

    def test_remembered_manifest_gives_the_same_answer_and_never_hides_a_damaged_archive(self):
        saved = self.hub.index[self.key]
        (self.repo / 'work.txt').write_text('second')
        (self.repo / 'added.txt').write_text('new')
        plain = repohub.verify_current(self.repo, saved)
        with patch('repohub.MANIFEST_CACHE_BYTES', 0):
            repohub.verify_current(self.repo, saved, self.hub.manifests)
            with patch('source_tree.read_archive', side_effect=AssertionError('read again')):
                remembered = repohub.verify_current(self.repo, saved, self.hub.manifests)
            self.assertEqual({**plain, 'checked_at': None}, {**remembered, 'checked_at': None})
            damaged = bytearray(Path(saved['archive']).read_bytes())
            damaged[len(damaged) // 2] ^= 1
            Path(saved['archive']).write_bytes(damaged)
            with self.assertRaisesRegex(RuntimeError, 'checksum failed'):
                repohub.verify_current(self.repo, saved, self.hub.manifests)

    def test_file_edited_without_a_visible_time_change_is_found_by_hashing(self):
        info = (self.repo / 'work.txt').stat()
        (self.repo / 'work.txt').write_text('FIRST')
        os.utime(self.repo / 'work.txt', ns=(info.st_atime_ns, info.st_mtime_ns))
        result = repohub.verify_current(self.repo, self.hub.index[self.key])
        self.assertEqual(result['state'], 'different')

    def test_files_disappearing_while_listing_is_a_change_not_a_missing_folder(self):
        real = source_tree.walk
        calls = []

        def busy(base, *_):
            calls.append(base)
            if len(calls) < 3:
                raise FileNotFoundError(2, 'removed while listing')
            return real(base)
        with patch('source_tree.walk', side_effect=busy):
            self.hub.scan(force=False)
        self.assertNotIn('error', self.row())
        with patch('source_tree.walk', side_effect=FileNotFoundError(2, 'always busy')):
            with self.assertRaises(source_tree.SourceChanged):
                source_tree.tree_entries(self.repo)
        with self.assertRaises(FileNotFoundError):
            source_tree.tree_entries(self.base / 'repos/Missing')

    def test_git_counts_are_asked_again_when_files_change_or_get_old(self):
        with patch('repohub.git_info', return_value={'is_git': False}) as git:
            self.hub.git_facts(self.repo, 'one')
            self.hub.git_facts(self.repo, 'one')
            self.assertEqual(git.call_count, 1)
            self.hub.git_facts(self.repo, 'two')
            self.assertEqual(git.call_count, 2)
            signature, _, facts = self.hub.git_answers[self.repo]
            self.hub.git_answers[self.repo] = (signature, time.monotonic() - repohub.GIT_SECONDS - 1, facts)
            self.hub.git_facts(self.repo, 'two')
            self.assertEqual(git.call_count, 3)

    def test_quiet_scans_and_upload_checks_write_nothing_until_something_changes(self):
        self.hub.refresh_cloud()
        self.hub.scan()
        with patch('repohub.atomic_json', wraps=repohub.atomic_json) as write:
            for _ in range(5):
                self.hub.scan()
                self.hub.refresh_cloud()
            self.assertEqual(write.call_count, 0)
            self.assertLess(time.time() - repohub.datetime.fromisoformat(self.hub.status['scanned_at']).timestamp(), 30)
            (self.repo / 'work.txt').write_text('second')
            self.hub.scan()
            self.assertGreater(write.call_count, 0)
        saved = json.loads((self.base / 'state/status.json').read_text())
        self.assertTrue(saved['repos'][0]['needs_backup'])

    def test_uploads_are_checked_closely_only_while_they_advance(self):
        self.hub.cloud_states = {'a': {'state': 'uploaded'}, 'b': {'state': 'pending'}}
        self.hub.upload_changed_at = time.monotonic()
        self.assertEqual(self.hub.cloud_interval(), 5)
        self.hub.upload_changed_at -= repohub.UPLOAD_ACTIVE_SECONDS + 1
        self.assertEqual(self.hub.cloud_interval(), 20)
        self.hub.upload_changed_at = time.monotonic()
        self.hub.cloud_states['b']['state'] = 'uploaded'
        self.assertEqual(self.hub.cloud_interval(), 20)
        self.hub.upload_check_due.clear()
        (self.repo / 'work.txt').write_text('second')
        self.hub.backup()
        self.assertTrue(self.hub.upload_check_due.is_set(), 'a new archive is checked without waiting')

    def test_unchanged_status_is_logged_once_then_hourly(self):
        clock = [1000.0]
        self.hub.evidence.monotonic = lambda: clock[0]
        self.hub.evidence.baseline_at = None
        count = lambda: sum(event['event'] == 'status_repo' for event in read_events(self.hub.diagnostics.directory))
        self.hub.public_status()
        first = count()
        for _ in range(4):
            self.hub.scan()
            self.hub.public_status()
        self.assertEqual(count(), first)
        clock[0] += 3601
        self.hub.scan()
        self.hub.public_status()
        self.assertEqual(count(), first + 1)
        (self.repo / 'work.txt').write_text('second')
        self.hub.scan()
        self.hub.public_status()
        self.assertEqual(count(), first + 2)

    def test_diagnostics_stay_within_their_limit_without_listing_the_folder_each_time(self):
        log = DiagnosticLog(self.base / 'log', file_bytes=2000, total_bytes=6000)
        with patch.object(log, '_files', wraps=log._files) as listing:
            for number in range(200):
                self.assertTrue(log.emit('heartbeat', uptime_seconds=number))
                self.assertLessEqual(sum(path.stat().st_size for path in (self.base / 'log').iterdir()), 6000)
        self.assertLess(listing.call_count, 200)

    def test_rescan_requested_during_a_quiet_check_still_reads_everything(self):
        real = repohub.verify_current
        with patch('repohub.verify_current', side_effect=real) as verify:
            self.hub.scan()
            self.assertEqual(verify.call_count, 0)
            original = self.hub.tree_facts

            requests = iter([True])

            def requested_meanwhile(*args):
                if next(requests, False):
                    self.hub.scan(force=True)
                return original(*args)
            with patch.object(self.hub, 'tree_facts', side_effect=requested_meanwhile):
                self.hub.scan()
            self.assertEqual(verify.call_count, 1)
        self.assertFalse(self.hub.rescan_due)


if __name__ == '__main__':
    unittest.main()
