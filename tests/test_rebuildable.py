"""Only what a project can build again may be left out, and every check must agree on it."""
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

import rebuildable
import repohub
from repohub import Hub, workspace_id
from source_tree import tree_entries


def git(folder, *arguments):
    subprocess.run(['git', '-C', str(folder), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                    *arguments], check=True, capture_output=True)


def write(path, text='text'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class RebuildableTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.repo = self.base / 'repos/Example'
        self.repo.mkdir(parents=True)
        git(self.repo, 'init', '-q')
        write(self.repo / '.gitignore', 'node_modules/\n.env\n*.sqlite\n.venv/\ntarget/\nbuild/\n.build/\n')
        write(self.repo / 'package.json', '{}')
        write(self.repo / 'package-lock.json', '{}')
        write(self.repo / 'work.txt', 'first')
        write(self.repo / '.env', 'SECRET=synthetic')
        write(self.repo / 'notes.sqlite', 'a local database')
        write(self.repo / 'build/result.txt', 'a generic name is never left out')
        write(self.repo / 'node_modules/tool/index.js', 'x' * 5000)
        write(self.repo / 'node_modules/.bin/tool')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'one')

    def found(self):
        return [item['path'] for item in Hub.suggested_skips(self.repo)]

    def test_only_the_dependency_folder_is_suggested_with_its_size_and_command(self):
        items = Hub.suggested_skips(self.repo)
        self.assertEqual([(item['path'], item['files'], item['bytes'], item['rebuild']) for item in items],
                         [('node_modules', 2, 5004, 'npm install')])
        self.assertIn('package-lock.json', items[0]['because'])

    def test_every_missing_condition_keeps_the_folder(self):
        def without_project_file():
            (self.repo / 'package.json').unlink()
            (self.repo / 'package-lock.json').unlink()
        def not_ignored():
            write(self.repo / '.gitignore', '.env\n')
        def tracked_file():
            git(self.repo, 'add', '-f', 'node_modules/tool/index.js')
        def checkout_inside():
            (self.repo / 'node_modules/mine/.git').mkdir(parents=True)
        def settings_at_the_top():
            write(self.repo / 'node_modules/.env.local')
        def only_the_contents_are_ignored():
            write(self.repo / '.gitignore', 'node_modules/*\n!node_modules/keep\n')
        def no_git():
            os.rename(self.repo / '.git', self.base / 'elsewhere')
        def broken_git():
            (self.repo / '.git/HEAD').unlink()
        def a_link():
            os.rename(self.repo / 'node_modules', self.base / 'moved')
            (self.repo / 'node_modules').symlink_to(self.base / 'moved')
        self.assertEqual(self.found(), ['node_modules'])
        for change in (without_project_file, not_ignored, tracked_file, checkout_inside, settings_at_the_top,
                       only_the_contents_are_ignored, no_git, broken_git, a_link):
            with self.subTest(change.__name__):
                self.doCleanups()
                self.setUp()
                change()
                self.assertEqual(self.found(), [])

    def test_file_tracked_under_other_capital_letters_keeps_the_folder(self):
        write(self.repo / 'Cargo.toml')
        write(self.repo / 'target/.rustc_info.json')
        self.assertEqual(self.found(), ['node_modules', 'target'])
        blob = subprocess.run(['git', '-C', str(self.repo), 'hash-object', '-w', '.gitignore'],
                              check=True, capture_output=True, text=True).stdout.strip()
        git(self.repo, 'update-index', '--add', '--cacheinfo', '100644,' + blob + ',Target/precious.txt')
        self.assertEqual(self.found(), ['node_modules'])

    def test_git_that_fails_or_times_out_keeps_the_folder(self):
        for failure in (OSError('no git'), subprocess.TimeoutExpired('git', 12)):
            with patch('rebuildable.run_git', side_effect=failure):
                self.assertEqual(self.found(), [])

    def test_a_repo_above_the_folder_is_never_asked(self):
        inner = self.repo / 'inner'
        write(inner / 'package.json', '{}')
        write(inner / 'node_modules/a')
        (inner / '.git').mkdir()  # Not a working repo: Git would otherwise use the one above.
        self.assertEqual(self.found(), ['node_modules'])

    def test_other_tools_need_their_own_mark(self):
        write(self.repo / 'Cargo.toml')
        write(self.repo / 'target/debug/app')
        write(self.repo / 'requirements.txt')
        write(self.repo / '.venv/lib/module.py')
        write(self.repo / 'Package.swift')
        write(self.repo / '.build/checkouts/Library/.git/HEAD')
        self.assertEqual(self.found(), ['.build', 'node_modules'])
        write(self.repo / 'target/.rustc_info.json')
        write(self.repo / '.venv/pyvenv.cfg')
        self.assertEqual(self.found(), ['.build', '.venv', 'node_modules', 'target'])
        write(self.repo / '.venv/src/mine/.git/HEAD')  # Installed as editable source: a person may work there.
        self.assertEqual(self.found(), ['.build', 'node_modules', 'target'])

    def test_python_environment_that_ignores_itself_counts_as_ignored(self):
        write(self.repo / '.gitignore', 'node_modules/\n')
        write(self.repo / 'requirements.txt')
        write(self.repo / '.venv/pyvenv.cfg')
        self.assertEqual(self.found(), ['node_modules'])
        write(self.repo / '.venv/.gitignore', '# made by a tool\n*\n')
        self.assertEqual(self.found(), ['.venv', 'node_modules'])
        write(self.repo / '.venv/mine.py', 'kept in Git on purpose')
        git(self.repo, 'add', '-f', '.venv/mine.py')
        self.assertEqual(self.found(), ['node_modules'], 'Its own ignore rule says nothing about tracked files')
        git(self.repo, 'rm', '-q', '--cached', '.venv/mine.py')
        write(self.repo / '.venv/.gitignore', '*\n!keep\n')
        self.assertEqual(self.found(), ['node_modules'])

    def test_workspace_package_uses_the_lock_file_above_it(self):
        write(self.repo / 'pnpm-lock.yaml')
        (self.repo / 'package-lock.json').unlink()
        write(self.repo / 'packages/a/package.json')
        write(self.repo / 'packages/a/node_modules/b')
        items = {item['path']: item['rebuild'] for item in Hub.suggested_skips(self.repo)}
        self.assertEqual(items, {'node_modules': 'pnpm install', 'packages/a/node_modules': 'pnpm install'})

    def test_earlier_answer_is_used_only_while_its_files_are_the_same(self):
        first = rebuildable.Chooser(self.repo)
        tree_entries(self.repo, first)
        with patch('rebuildable.examine', wraps=rebuildable.examine) as examine:
            tree_entries(self.repo, rebuildable.Chooser(self.repo, first.answers))
            self.assertEqual(examine.call_count, 0)
            later = lambda: time.monotonic() + rebuildable.KEEP_ANSWER_SECONDS
            tree_entries(self.repo, rebuildable.Chooser(self.repo, first.answers, clock=later))
            self.assertEqual(examine.call_count, 1)
            git(self.repo, 'add', '-f', 'node_modules/tool/index.js')
            again = rebuildable.Chooser(self.repo, first.answers)
            names = [entry[0] for entry in tree_entries(self.repo, again)]
            self.assertIn('node_modules/tool/index.js', names)
            self.assertEqual(again.left_out(), [])


class SkippingBackupTests(RebuildableTests):
    def setUp(self):
        super().setUp()
        (self.base / 'cloud').mkdir(exist_ok=True)
        self.hub = Hub({'repos_root': str(self.base / 'repos'), 'backup_root': str(self.base / 'cloud/Backups'),
                        'state_dir': str(self.base / 'state'), 'retention': 'latest'})
        self.key = workspace_id('Example')

    # The rules themselves are tested once, by the class above.
    for name in [name for name in vars(RebuildableTests) if name.startswith('test_')]:
        locals()[name] = None
    del name

    def choose(self, skip):
        self.hub.save_skipping({'choices': {self.key: skip}, 'revision': self.hub.skip_choices.revision()})

    def saved(self):
        return self.hub.index[self.key]

    def names(self):
        with tarfile.open(self.saved()['archive']) as archive:
            return {name.partition('/')[2] for name in archive.getnames()}

    def row(self):
        return self.hub.status['repos'][0]

    def test_nothing_is_left_out_until_a_person_turns_it_on(self):
        self.hub.backup()
        self.assertIn('node_modules/tool/index.js', self.names())
        self.assertNotIn('left_out', self.saved())
        self.assertNotIn('left_out', self.row())

    def test_turning_it_on_and_off_makes_a_new_archive_and_keeps_the_rule_for_the_old_one(self):
        self.hub.backup()
        complete = self.saved()['archive']
        self.choose(True)
        self.hub.scan()
        self.assertTrue(self.row()['needs_backup'])
        self.hub.backup(reason='scheduled')
        names = self.names()
        self.assertFalse([name for name in names if name.startswith('node_modules')])
        self.assertLessEqual({'.env', 'notes.sqlite', 'build/result.txt', 'package-lock.json', '.git/HEAD'}, names)
        self.assertTrue(Path(complete).is_file())  # macOS hasn't confirmed the new upload.
        for index in (self.hub.state_dir / 'backups.json', self.hub.backups / 'index.json'):
            recorded = json.loads(index.read_text())[self.key]['left_out']
            self.assertEqual([(item['path'], item['rebuild']) for item in recorded], [('node_modules', 'npm install')])
        self.hub.scan()
        self.assertFalse(self.row()['needs_backup'])
        self.assertEqual(self.row()['left_out']['items'], 1)
        self.choose(False)
        self.hub.scan()
        self.assertTrue(self.row()['needs_backup'])
        self.hub.backup(reason='scheduled')
        self.assertIn('node_modules/tool/index.js', self.names())
        self.assertNotIn('left_out', self.saved())

    def test_changes_inside_a_left_out_folder_never_ask_for_a_backup(self):
        self.choose(True)
        self.hub.backup()
        archive = self.saved()['archive']
        write(self.repo / 'node_modules/tool/index.js', 'changed')
        write(self.repo / 'node_modules/new/file.js')
        with patch('repohub.verify_current', wraps=repohub.verify_current) as verify:
            self.hub.scan()
            self.assertEqual(verify.call_count, 0)
        self.assertFalse(self.row()['needs_backup'])
        self.hub.backup(reason='manual')
        self.assertEqual(self.saved()['archive'], archive)
        write(self.repo / 'work.txt', 'second')
        self.hub.scan()
        self.assertTrue(self.row()['needs_backup'])

    def test_file_that_becomes_tracked_is_backed_up_again(self):
        self.choose(True)
        self.hub.backup()
        git(self.repo, 'add', '-f', 'node_modules/tool/index.js')
        self.hub.scan()
        self.assertTrue(self.row()['needs_backup'])
        self.hub.backup(reason='scheduled')
        self.assertIn('node_modules/tool/index.js', self.names())

    def test_nothing_is_published_when_the_answer_changes_during_the_archive(self):
        self.choose(True)
        with patch('rebuildable.still_rebuildable', return_value=False):
            self.hub.backup()
        self.assertNotIn(self.key, self.hub.index)
        self.assertEqual(self.hub.status['backup']['deferred'][0]['repo'], 'Example')

    def test_dependencies_installed_later_are_recorded_without_a_new_archive(self):
        os.rename(self.repo / 'node_modules', self.base / 'aside')
        self.choose(True)
        self.hub.backup()
        archive = self.saved()['archive']
        self.assertNotIn('left_out', self.saved())
        os.rename(self.base / 'aside', self.repo / 'node_modules')
        self.hub.backup(reason='scheduled')
        self.assertEqual(self.saved()['archive'], archive)
        self.assertEqual(self.saved()['left_out'][0]['path'], 'node_modules')

    def test_unreadable_choices_make_a_complete_backup(self):
        self.choose(True)
        self.hub.skip_choices.path.write_text('{"not": "a list"}')
        self.hub.backup()
        self.assertIn('node_modules/tool/index.js', self.names())

    def test_choices_are_checked_and_revisioned(self):
        revision = self.hub.skip_choices.revision()
        for bad in ({}, {'unknown': True}, {self.key: 'yes'}, [self.key], None):
            with self.assertRaises(ValueError):
                self.hub.save_skipping({'choices': bad, 'revision': revision})
        with self.assertRaises(ValueError):
            self.hub.save_skipping({'choices': {self.key: True}, 'revision': revision, 'path': '/'})
        self.choose(True)
        with self.assertRaises(FileExistsError):
            self.hub.save_skipping({'choices': {self.key: False}, 'revision': revision})
        self.assertTrue(self.hub.skip_choices.skips(self.key))

    def test_review_measures_in_the_background_and_changes_nothing(self):
        before = tree_entries(self.repo)
        deadline = time.monotonic() + 10
        while (result := self.hub.skipping_status())['measuring'] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(result['folders'][0]['total'],
                         {'items': 1, 'files': 2, 'bytes': 5004, 'rebuild': ['npm install']})
        self.assertFalse(result['folders'][0]['skip'])
        self.assertEqual(tree_entries(self.repo), before)
        with self.assertRaises(ValueError):
            self.hub.skipping_status('../elsewhere')


if __name__ == '__main__':
    unittest.main()
