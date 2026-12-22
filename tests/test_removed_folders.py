"""Folders deleted from a monitored parent, unreachable storage, and one problem for each folder."""
import copy
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

import repohub
from repohub import Hub, SourceChanged, atomic_json, load_json, workspace_id
from status_health import ProblemTracker
import workspace_registry


class RemovedFolderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.home = self.base / 'repos'
        for name in ('Kept', 'Finished', 'Retired'):
            (self.home / name).mkdir(parents=True)
            (self.home / name / 'work.txt').write_text(name)
        (self.base / 'cloud').mkdir()
        self.config = {'repos_root': str(self.home), 'backup_root': str(self.base / 'cloud/Backups'),
                       'state_dir': str(self.base / 'state'), 'retention': 'latest'}
        self.hub = Hub(self.config)
        self.hub.backup()

    def tearDown(self):
        self.temp.cleanup()

    def problems(self, hub, seconds=3600):
        """Problems shown once every waiting period has passed, with the checks kept fresh."""
        tracker = ProblemTracker()
        hub.refresh_cloud()  # A fresh check; without the native adapter the answer is "unknown".
        status = hub.public_status()
        tracker.update(status, time.time())
        return tracker.update(status, time.time() + seconds)

    def folder_problems(self, hub):
        # Synthetic archives are never in iCloud, so only the upload state is unknown here.
        return [item for item in self.problems(hub, 600) if 'Upload' not in item['detail']]

    def test_deleted_folder_leaves_counts_and_problems_but_keeps_its_backup(self):
        key = workspace_id('Finished')
        saved = copy.deepcopy(self.hub.index[key])
        shutil.rmtree(self.home / 'Finished')
        self.hub.scan()
        self.hub.backup()
        self.assertEqual({row['name'] for row in self.hub.status['repos']}, {'Kept', 'Retired'})
        self.assertEqual(self.hub.status['backup']['errors'], [])
        self.assertEqual(self.folder_problems(self.hub), [])
        shown = self.hub.public_status()['removed']
        self.assertEqual([item['name'] for item in shown], ['Finished'])
        self.assertEqual(shown[0]['backup_location']['created_at'], saved['completed_at'])
        self.assertEqual(self.hub.index[key], saved)
        self.assertTrue(Path(saved['archive']).is_file())

    def test_kept_backup_of_a_deleted_folder_never_expires(self):
        key = workspace_id('Retired')
        archive = Path(self.hub.index[key]['archive'])
        shutil.rmtree(self.home / 'Retired')
        self.hub.scan()
        year_later = time.time() + 400 * 86400
        with patch('repohub.time.time', return_value=year_later):
            self.hub.backup()
            self.hub.refresh_cloud()
        self.assertTrue(archive.is_file())
        self.assertIn(key, self.hub.index)

    def test_upgrade_retires_problems_saved_for_already_deleted_folders(self):
        """The state an older version leaves: deleted folders still active, failed and alerting."""
        gone = ['Finished', 'Retired']
        registry_path = self.hub.registry.path
        before = json.loads(registry_path.read_text())
        for name in gone:
            shutil.rmtree(self.home / name)
        atomic_json(registry_path, before)
        status_path = self.hub.state_dir / 'status.json'
        status = load_json(status_path, {})
        status['backup'] = {'running': False, 'finished_at': '2026-01-01T00:00:00+00:00', 'errors': [
            {'repo': name, 'repo_id': workspace_id(name), 'error': 'Folder unavailable.'} for name in gone]}
        atomic_json(status_path, status)
        atomic_json(self.hub.state_dir / 'problem-episodes.json', {
            prefix + workspace_id(name) + suffix: {'since': 1, 'marker': None, 'detail': 'old', 'id': name + prefix}
            for name in gone for prefix, suffix in (('', ':copy'), ('backup:', ''))})
        upgraded = Hub(self.config)
        result = upgraded.public_status()
        self.assertEqual([row['name'] for row in result['repos']], ['Kept'])
        self.assertEqual({item['name'] for item in result['removed']}, set(gone))
        self.assertEqual(result['backup']['errors'], [])
        self.assertEqual(result['problems'], [])
        self.assertFalse([key for key in upgraded.problem_tracker.episodes if any(
            workspace_id(name) in key for name in gone)])

    def test_missing_parent_is_one_problem_and_removes_nothing(self):
        self.home.rename(self.base / 'unplugged')
        self.hub.scan()
        self.assertEqual(len(self.hub.status['repos']), 3)
        self.assertEqual(self.hub.status['removed'], [])
        self.hub.backup()
        shown = self.folder_problems(self.hub)
        self.assertEqual([item['id'].rsplit(':', 1)[0] for item in shown], ['hub:home'])
        self.assertEqual(shown[0]['action'], 'folders')
        (self.base / 'unplugged').rename(self.home)
        self.hub.scan()
        self.assertFalse([row for row in self.hub.status['repos'] if row.get('error')])

    def test_replaced_parent_removes_nothing(self):
        self.home.rename(self.base / 'original')
        self.home.mkdir()
        self.hub.scan()
        self.assertEqual(len(self.hub.repositories()), 3)
        self.assertEqual([item['id'].rsplit(':', 1)[0] for item in self.folder_problems(self.hub)], ['hub:home'])

    def test_unreadable_folder_or_storage_is_never_treated_as_deleted(self):
        target = str(self.home / 'Kept')
        real = workspace_registry.os.lstat
        for error in (PermissionError(13, 'denied'), OSError(5, 'io'), OSError(6, 'device')):
            def failing(path, *args, **kwargs):
                if str(path) == target:
                    raise error
                return real(path, *args, **kwargs)
            with patch('workspace_registry.os.lstat', side_effect=failing):
                self.assertFalse(workspace_registry.definitely_deleted(target))
        self.assertFalse(workspace_registry.definitely_deleted('/Volumes/RepoHub-Not-Mounted/project'))
        self.assertFalse(workspace_registry.definitely_deleted('/Volumes/RepoHub-Not-Mounted'))

    def test_home_replaced_by_a_link_is_one_problem_and_the_helper_still_starts(self):
        self.home.rename(self.base / 'moved')
        self.home.symlink_to(self.base / 'moved')
        archives = {key: item['archive'] for key, item in self.hub.index.items()}
        self.hub.scan()
        self.hub.backup()
        for hub in (self.hub, Hub(self.config)):
            hub.scan()
            self.assertEqual(hub.registry.home_state, 'changed')
            self.assertEqual(len(hub.status['repos']), 3)
            self.assertEqual([item['id'].rsplit(':', 1)[0] for item in self.folder_problems(hub)], ['hub:home'])
        for name in ('Kept', 'Finished', 'Retired'):
            self.assertEqual(self.hub.index[workspace_id(name)]['archive'], archives[workspace_id(name)])
        self.home.unlink()
        (self.base / 'moved').rename(self.home)
        self.hub.scan()
        self.assertEqual(self.hub.registry.home_state, 'accessible')
        self.assertFalse([row for row in self.hub.status['repos'] if row.get('error')])

    @unittest.skipIf(os.geteuid() == 0, 'Permissions do not apply to root')
    def test_blocked_home_asks_for_access_instead_of_a_drive(self):
        self.home.chmod(0)
        try:
            self.hub.scan()
            shown = self.folder_problems(self.hub)
        finally:
            self.home.chmod(0o755)
        self.assertEqual([(item['id'].rsplit(':', 1)[0], item['action']) for item in shown], [('hub:home', 'access')])
        self.assertIn('denied access', shown[0]['detail'])
        self.assertEqual(self.hub.status['removed'], [])

    def test_chosen_folders_on_one_missing_drive_are_one_problem(self):
        drive = self.base / 'drive'
        for name in ('One', 'Two', 'Three'):
            (drive / name).mkdir(parents=True)
        config = {**self.config, 'repos_root': None, 'state_dir': str(self.base / 'other-state'),
                  'backup_root': str(self.base / 'cloud/Other'),
                  'sources': {'mode': 'manual', 'paths': [str(drive / name) for name in ('One', 'Two', 'Three')]}}
        hub = Hub(config)
        hub.backup()
        (drive / 'One').rename(self.base / 'elsewhere')
        hub.scan()
        self.assertEqual([item['repo_id'] is None for item in self.folder_problems(hub)], [False])
        drive.rename(self.base / 'unplugged')
        hub.scan()
        hub.backup()
        shown = self.folder_problems(hub)
        self.assertEqual([(item['name'], item['action']) for item in shown], [('drive', 'folders')])
        self.assertIn('3 of your folders', shown[0]['detail'])

    def test_home_that_changes_during_discovery_removes_nothing(self):
        real = workspace_registry.source_identity
        shutil.rmtree(self.home / 'Finished')
        answers = []

        def identity(path):
            if Path(path) == self.home:
                answers.append(path)
                if len(answers) > 1:
                    raise OSError(6, 'device disappeared')
            return real(path)
        with patch('workspace_registry.source_identity', side_effect=identity):
            self.assertIn(workspace_id('Finished'), self.hub.registry.refresh())
        self.assertNotIn(workspace_id('Finished'), self.hub.registry.refresh())

    def test_returning_folder_keeps_its_identity_and_a_different_one_needs_review(self):
        key = workspace_id('Finished')
        saved = copy.deepcopy(self.hub.index[key])
        (self.home / 'Finished').rename(self.base / 'elsewhere')
        self.hub.scan()
        (self.base / 'elsewhere').rename(self.home / 'Finished')
        self.hub.scan(force=True)
        row = next(row for row in self.hub.status['repos'] if row['id'] == key)
        self.assertEqual(row['verification']['state'], 'matched')
        self.assertEqual(self.hub.status['removed'], [])
        (self.home / 'Finished').rename(self.base / 'elsewhere')
        self.hub.scan()
        (self.home / 'Finished').mkdir()
        (self.home / 'Finished/other.txt').write_text('a new project with the same name')
        self.hub.backup()
        self.assertEqual(self.hub.index[key], saved)
        shown = [item for item in self.folder_problems(self.hub) if item['repo_id'] == key]
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0]['action'], 'folders')

    def test_renaming_only_the_letter_case_keeps_backups_running(self):
        key = workspace_id('Kept')
        (self.home / 'Kept').rename(self.home / 'kept')
        if not (self.home / 'Kept').exists():
            self.skipTest('case-sensitive volume')
        self.hub.scan()
        (self.home / 'kept/work.txt').write_text('edited after renaming')
        self.hub.backup()
        restarted = Hub(self.config)
        self.assertEqual(len(restarted.repositories()), 3)
        self.assertIn(key, restarted.repositories())
        self.assertEqual(self.hub.status['backup']['errors'], [])


class ProblemCountTests(unittest.TestCase):
    def row(self, key, **changes):
        archive = '/backups/%s.tar.gz' % key
        return {'id': key, 'name': key.title(), 'health': {'fresh': True, 'reasons': []},
                'last_backup': {'archive': archive}, 'verification': {'state': 'matched'},
                'cloud': {'state': 'uploaded', 'archive': archive}, **changes}

    def shown(self, status):
        tracker = ProblemTracker()
        tracker.update(status, 0)
        return tracker.update(status, 7200)

    def test_each_folder_counts_once_and_the_first_cause_wins(self):
        gone = self.row('one', error='Folder unavailable.', access={'state': 'unavailable'},
                        verification={'state': 'error'}, cloud={'state': 'error', 'archive': 'a'},
                        health={'fresh': False, 'reasons': ['Repo checks stopped updating']})
        status = {'repos': [gone, self.row('two')], 'health': {'fresh': True},
                  'backup': {'errors': [{'repo': 'One', 'repo_id': 'one', 'error': 'x'}] * 2}}
        shown = self.shown(status)
        self.assertEqual([(item['repo_id'], item['action']) for item in shown], [('one', 'folders')])
        status['repos'][0] = self.row('one')
        shown = self.shown(status)
        self.assertEqual(len(shown), 1)
        self.assertIn('last backup failed', shown[0]['detail'])

    def test_separate_folders_and_app_problems_all_stay_visible(self):
        status = {'repos': [self.row('one', cloud={'state': 'error', 'archive': 'a'}),
                            self.row('two', verification={'state': 'error'})],
                  'health': {'fresh': True}, 'data_cloud': {'state': 'error'},
                  'backup': {'errors': [{'error': 'destination missing'}]}}
        shown = self.shown(status)
        self.assertEqual({item['repo_id'] for item in shown}, {'one', 'two', None})
        self.assertEqual(len(shown), 4)

    def test_stopped_checks_are_one_problem_instead_of_one_per_folder(self):
        stale = {'fresh': False, 'reasons': ['Repo checks stopped updating']}
        status = {'repos': [self.row(key, health=stale) for key in ('one', 'two', 'three')],
                  'health': {'fresh': False}, 'backup': {}}
        self.assertEqual([item['detail'] for item in self.shown(status)], ['Repo checks stopped updating'])
        for row in status['repos']:
            row['health'] = {'fresh': False, 'reasons': ['Upload status needs a fresh check']}
        self.assertEqual([item['detail'] for item in self.shown(status)], ['Upload status needs a fresh check'])
        status['repos'][0] = self.row('one')
        self.assertEqual({item['repo_id'] for item in self.shown(status)}, {'two', 'three'})


class FailureHistoryTests(unittest.TestCase):
    setUp = RemovedFolderTests.setUp
    tearDown = RemovedFolderTests.tearDown

    def fail(self, name):
        import repohub
        real = repohub.snapshot

        def failing(root, *args, **kwargs):
            if root.name == name:
                raise OSError(5, 'synthetic read failure')
            return real(root, *args, **kwargs)
        (self.home / name / 'work.txt').write_text('changed')
        with patch('repohub.snapshot', side_effect=failing):
            self.hub.backup()

    def test_backing_up_another_folder_does_not_hide_a_failure(self):
        self.fail('Kept')
        failed = [item['repo_id'] for item in self.hub.status['backup']['errors']]
        self.assertEqual(failed, [workspace_id('Kept')])
        self.hub.backup(keys=[workspace_id('Retired')])
        self.assertEqual([item['repo_id'] for item in self.hub.status['backup']['errors']], failed)
        self.assertEqual([item['repo_id'] for item in Hub(self.config).status['backup']['errors']], failed)
        self.hub.backup(keys=[workspace_id('Kept')])
        self.assertEqual(self.hub.status['backup']['errors'], [])

    def test_retrying_keeps_the_same_problem_instead_of_alerting_again(self):
        self.fail('Kept')
        key = 'backup:' + workspace_id('Kept')
        self.hub.public_status()
        first = self.hub.problem_tracker.episodes[key]['id']
        seen = []
        import repohub

        def observed(root, *args, **kwargs):
            if root.name == 'Kept':
                self.hub.public_status()
                seen.append(self.hub.problem_tracker.episodes[key]['id'])
            raise OSError(5, 'still failing')
        with patch('repohub.snapshot', side_effect=observed):
            self.hub.backup(keys=[workspace_id('Kept')])
        self.hub.public_status()
        self.assertEqual(seen, [first])
        self.assertEqual(self.hub.problem_tracker.episodes[key]['id'], first)

    def test_failure_survives_a_crash_while_it_is_being_retried(self):
        self.fail('Kept')
        saved = []

        def crash(root, *args, **kwargs):
            saved.append((self.base / 'state/status.json').read_bytes())
            raise OSError(5, 'still failing')
        with patch('repohub.snapshot', side_effect=crash):
            self.hub.backup(keys=[workspace_id('Kept')])
        (self.base / 'state/status.json').write_bytes(saved[0])
        restarted = Hub(self.config)
        self.assertEqual([item['repo_id'] for item in restarted.status['backup']['errors']], [workspace_id('Kept')])

    def test_waiting_for_files_to_settle_does_not_solve_an_earlier_failure(self):
        self.fail('Kept')
        with patch('repohub.snapshot', side_effect=SourceChanged('busy')):
            self.hub.backup(keys=[workspace_id('Kept')])
        self.assertEqual([item['repo_id'] for item in self.hub.status['backup']['errors']], [workspace_id('Kept')])
        self.hub.backup(keys=[workspace_id('Kept')])
        self.assertEqual(self.hub.status['backup']['errors'], [])

    def test_failure_of_the_whole_run_survives_a_restart(self):
        (self.base / 'cloud').rename(self.base / 'offline')
        self.hub.backup()
        self.assertEqual(len(self.hub.status['backup']['errors']), 1)
        restarted = Hub(self.config)
        self.assertEqual(len(restarted.status['backup']['errors']), 1)
        (self.base / 'offline').rename(self.base / 'cloud')
        restarted.backup()
        self.assertEqual(restarted.status['backup']['errors'], [])

    def test_folder_that_settles_back_to_its_backup_is_not_reported(self):
        key = workspace_id('Kept')
        (self.home / 'Kept/work.txt').write_text('for a moment')
        with patch('repohub.snapshot', side_effect=SourceChanged('busy')):
            self.hub.backup(keys=[key])
        self.assertIn(key, self.hub.deferred_since)
        (self.home / 'Kept/work.txt').write_text('Kept')
        self.hub.scan(force=True)
        row = next(row for row in self.hub.status['repos'] if row['id'] == key)
        self.assertEqual((row['verification']['state'], row['needs_backup'], row['backup_deferred_since']),
                         ('matched', False, None))

    def test_app_data_that_never_settles_is_reported(self):
        real = repohub.snapshot

        def busy(root, *args, **kwargs):
            if root == self.hub.data_dir:
                raise SourceChanged('busy')
            return real(root, *args, **kwargs)
        (self.hub.data_dir / 'extra.json').write_text('{}')
        with patch('repohub.snapshot', side_effect=busy):
            self.hub.backup()
        status = {'repos': [], 'health': {'fresh': True}, 'backup': {},
                  'data_deferred_since': self.hub.status['data_deferred_since']}
        tracker = ProblemTracker()
        tracker.update(status, 0)
        self.assertEqual([item['name'] for item in tracker.update(status, 3601)], ['Saved app data'])
        self.hub.backup()
        self.assertIsNone(self.hub.status['data_deferred_since'])

    def test_folder_that_never_settles_is_retried_quietly_and_then_reported(self):
        import source_tree
        key = workspace_id('Kept')
        saved = copy.deepcopy(self.hub.index[key])
        real = source_tree.pack_source

        def busy(root, entries):
            result = real(root, entries)
            if Path(root).name == 'Kept':
                (Path(root) / 'work.txt').write_text(str(time.time_ns()))
            return result
        (self.home / 'Kept/work.txt').write_text('changed')
        with patch('repohub.pack_source', side_effect=busy):
            self.hub.backup()
        self.assertEqual(self.hub.index[key], saved)
        self.assertEqual(self.hub.status['backup']['errors'], [])
        self.assertEqual([item['repo_id'] for item in self.hub.status['backup']['deferred']], [key])
        self.hub.refresh_cloud()
        status = self.hub.public_status()
        status['repos'] = [row for row in status['repos'] if row['id'] == key]
        for row in status['repos']:
            row['health'] = {'fresh': True, 'reasons': []}
        tracker = ProblemTracker()
        tracker.update(status, 0)
        self.assertEqual(tracker.update(status, 1000), [])
        shown = tracker.update(status, 3601)
        self.assertEqual([(item['repo_id'], item['action']) for item in shown], [(key, 'show')])
        self.hub.backup()
        self.assertIsNone(next(row for row in self.hub.status['repos'] if row['id'] == key)['backup_deferred_since'])
        self.assertNotEqual(self.hub.index[key]['archive'], saved['archive'])

    def test_file_removed_while_archiving_is_a_retry_and_a_bad_archive_is_a_failure(self):
        import repohub
        root = self.home / 'Kept'
        (root / 'temporary').write_text('x')
        real_add = repohub.tarfile.TarFile.add

        def vanishing(archive, name, *args, **kwargs):
            if Path(name).name == 'temporary':
                Path(name).unlink()
            return real_add(archive, name, *args, **kwargs)
        with patch('repohub.tarfile.TarFile.add', vanishing), self.assertRaises(repohub.SourceChanged):
            repohub.snapshot(root, self.base / 'out', self.base / 'staging')
        packed, digest = repohub.pack_archive(self.hub.index[workspace_id('Kept')]['archive'], 'Kept')
        with patch('repohub.pack_archive', return_value=({**packed, 'extra': b'd'}, digest)):
            with self.assertRaisesRegex(RuntimeError, 'match the files') as caught:
                repohub.snapshot(root, self.base / 'out', self.base / 'staging')
        self.assertNotIsInstance(caught.exception, repohub.SourceChanged)
        self.assertFalse((self.base / 'out').exists())


if __name__ == '__main__':
    unittest.main()
