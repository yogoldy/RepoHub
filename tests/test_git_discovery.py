import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from git_discovery import GitDiscovery
import safe_git
from workspace_registry import source_identity


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.parent = self.base / 'repos'; self.parent.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def repo(self, relative):
        path = self.parent / relative; path.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(path)], check=True)
        (path / 'work').write_text('synthetic source')
        return path

    def wait(self, scan):
        deadline = time.monotonic() + 5
        while scan.status()['state'] == 'running' and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertNotEqual(scan.status()['state'], 'running')
        return scan.status()

    def without_developer_tools(self):
        """A new Mac: /usr/bin/git is a placeholder that opens an install dialog, and xcode-select finds nothing."""
        real, started = subprocess.run, []

        def run(command, *arguments, **options):
            started.append(command[0])
            if command[0] == '/usr/bin/xcode-select':
                return subprocess.CompletedProcess(command, 2, '', 'xcode-select: error: unable to get active developer directory')
            return real(command, *arguments, **options)
        for each in (patch.dict(safe_git.tools, {'asked_at': None, 'found': False}), patch('subprocess.run', side_effect=run),
                     patch('sys.platform', 'darwin'), patch('git_discovery.shutil.which', return_value='/usr/bin/git')):
            each.start(); self.addCleanup(each.stop)
        return started

    def test_a_mac_without_developer_tools_is_never_asked_to_install_them(self):
        first = self.repo('App')
        started = self.without_developer_tools()
        scan = GitDiscovery([]); scan.start(str(self.parent))
        result = self.wait(scan)
        self.assertEqual([row['reason'] for row in result['warnings']], ['git_unavailable'])
        self.assertEqual(result['results'], [])
        for _ in range(2):
            with self.assertRaises(FileNotFoundError):
                safe_git.run_git(first, 'status')
        self.assertEqual(started, ['/usr/bin/xcode-select'], 'asked once, and Git itself was never started')

    def test_tools_that_are_installed_later_are_found_again(self):
        path = self.repo('App')
        started = self.without_developer_tools()
        self.assertFalse(safe_git.git_works())
        safe_git.tools['asked_at'] -= safe_git.TOOLS_SECONDS + 1
        self.assertFalse(safe_git.git_works())
        self.assertEqual(len(started), 2)
        safe_git.tools.update(found=True)
        self.assertEqual(safe_git.run_git(path, 'rev-parse', '--is-inside-work-tree').stdout.strip(), b'true')

    def test_recursive_candidates_do_not_modify_sources_and_show_unsupported_layouts(self):
        first = self.repo('Group/App'); nested = self.repo('Group/App/child')
        (self.parent / 'ordinary').mkdir()
        bad = self.parent / 'bad'; bad.mkdir(); (bad / '.git').write_text('not Git')
        external = self.parent / 'worktree'; external.mkdir()
        (external / '.git').write_text('gitdir: ../Group/App/.git')
        linked = self.repo('linked-objects')
        (linked / '.git/objects').rename(self.base / 'external-objects')
        (linked / '.git/objects').symlink_to(self.base / 'external-objects')
        before = (first / '.git/config').read_bytes()
        scan = GitDiscovery([]); scan.start(str(self.parent)); status = self.wait(scan)
        results = {row['path']: row for row in status['results']}
        self.assertTrue(results[str(first)]['selectable'])
        self.assertTrue(results[str(nested)]['selectable'])
        self.assertFalse(results[str(bad)]['selectable'])
        self.assertEqual(results[str(external)]['reason'], 'external_git_storage')
        self.assertEqual(results[str(linked)]['reason'], 'external_git_storage')
        self.assertEqual(before, (first / '.git/config').read_bytes())
        self.assertNotIn(str(self.parent / 'ordinary'), results)

    def test_protected_paths_and_links_are_not_traversed_and_limits_disclosed(self):
        protected = self.repo('backups/Hidden')
        visible = self.repo('visible/App')
        (self.parent / 'loop').symlink_to(self.parent)
        scan = GitDiscovery([protected.parent]); scan.start(str(self.parent))
        status = self.wait(scan)
        self.assertEqual([row['path'] for row in status['results']], [str(visible)])
        draft = GitDiscovery([]); draft.start(str(self.parent), [str(visible.parent)])
        self.assertNotIn(str(visible), [row['path'] for row in self.wait(draft)['results']])
        bounded = GitDiscovery([], max_directories=1)
        bounded.start(str(self.parent)); status = self.wait(bounded)
        self.assertTrue(status['incomplete'])
        self.assertEqual(status['warnings'][0]['reason'], 'traversal_limit')

    def test_missing_git_cancellation_and_permission_failures_are_not_empty_success(self):
        with patch('git_discovery.shutil.which', return_value=None):
            scan = GitDiscovery([]); scan.start(str(self.parent)); status = self.wait(scan)
        self.assertEqual(status['state'], 'failed')
        diagnostic = Mock()
        scan = GitDiscovery([], diagnostics=diagnostic)
        finishing = threading.Event()
        release = threading.Event()

        def final_identity_check(path):
            if threading.current_thread() is not threading.main_thread():
                finishing.set()
                if not release.wait(5):
                    raise AssertionError('Cancellation test did not release the worker')
            return source_identity(path)

        # Cancel after the final traversal check but before publishing its result.
        # Events make the accepted request independent of runner scheduling speed.
        with patch('git_discovery.source_identity', side_effect=final_identity_check):
            started = scan.start(str(self.parent))
            try:
                self.assertTrue(finishing.wait(5))
                self.assertEqual(scan.cancel(started['id'])['state'], 'running')
            finally:
                release.set()
            status = self.wait(scan)
        self.assertEqual(status['state'], 'cancelled')
        self.assertTrue(status['incomplete'])
        args, fields = diagnostic.emit.call_args
        self.assertEqual(args, ('git_discovery',))
        self.assertEqual(fields['result'], 'partial')
        self.repo('denied')
        original = os.scandir
        def denied(path):
            if Path(path).name == 'denied':
                raise PermissionError('synthetic denial')
            return original(path)
        with patch('git_discovery.os.scandir', denied):
            scan = GitDiscovery([]); scan.start(str(self.parent)); status = self.wait(scan)
        self.assertTrue(status['incomplete'])
        self.assertTrue(status['warnings'])
