"""Startup, shutdown, dropped connections and probes that must not be mistaken for failures."""
import contextlib
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import repohub
from diagnostics import read_events
from repohub import Handler, Hub, ThreadingHTTPServer, workspace_id

ROOT = Path(__file__).resolve().parents[1]


class HelperReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        for name in ('First', 'Second'):
            (self.base / 'repos' / name).mkdir(parents=True)
            (self.base / 'repos' / name / 'work.txt').write_text(name)
        (self.base / 'cloud').mkdir()
        self.config = {'repos_root': str(self.base / 'repos'), 'backup_root': str(self.base / 'cloud/Backups'),
                       'state_dir': str(self.base / 'state'), 'retention': 'latest'}

    def tearDown(self):
        self.temp.cleanup()

    def test_second_copy_never_touches_the_running_copys_state(self):
        Hub(self.config)
        staging = self.base / 'state/staging'
        staging.mkdir(exist_ok=True)
        writing = staging / ('a' * 24 + '.tar.gz')
        writing.write_text('an archive the running copy is still building')
        saved = (self.base / 'state/status.json').read_bytes()
        with socket.socket() as other:
            other.bind(('127.0.0.1', 0))
            other.listen()
            path = self.base / 'config.json'
            path.write_text(json.dumps({**self.config, 'port': other.getsockname()[1]}))
            result = subprocess.run([sys.executable, '-B', str(ROOT / 'repohub.py'), '--config', str(path)],
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertTrue(writing.is_file())
        self.assertEqual((self.base / 'state/status.json').read_bytes(), saved)

    def test_client_that_leaves_early_is_not_a_crash(self):
        hub = Hub(self.config)
        hub.public_status = lambda: {'filler': 'x' * 20_000_000}
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.hub = hub
        finished = threading.Event()
        original = server.shutdown_request

        def shutdown_request(request):
            original(request)
            finished.set()
        server.shutdown_request = shutdown_request
        threading.Thread(target=server.serve_forever, daemon=True).start()
        errors = io.StringIO()
        try:
            with contextlib.redirect_stderr(errors):
                client = socket.create_connection(('127.0.0.1', server.server_port))
                client.sendall(b'GET /api/status HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n' % server.server_port)
                client.recv(10)
                client.close()
                self.assertTrue(finished.wait(10))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(errors.getvalue(), '')

    def test_quitting_finishes_one_archive_and_starts_no_other(self):
        hub = Hub(self.config)
        real, started = repohub.snapshot, []

        def quitting(root, *args, **kwargs):
            started.append(root.name)
            hub.stopping.set()
            return real(root, *args, **kwargs)
        with patch('repohub.snapshot', side_effect=quitting):
            hub.backup()
        self.assertEqual(len(started), 1)
        self.assertEqual(hub.status['backup']['errors'], [])
        self.assertFalse(hub.backup_lock.locked())
        events = [event for event in read_events(hub.diagnostics.directory) if event['event'] == 'backup_paused']
        self.assertEqual([event['reason'] for event in events], ['helper_stopped'])
        # Folders that were not reached stay due instead of waiting a whole interval.
        self.assertEqual(hub.repo_periodic_at, {})

    def test_quitting_during_a_linked_folder_starts_no_further_archive(self):
        repo = next(path for path in (self.base / 'repos').iterdir() if path.is_dir())
        for name in ('first', 'second', 'third'):
            (self.base / 'outside' / name).mkdir(parents=True)
            (self.base / 'outside' / name / 'file').write_text(name)
            (repo / name).symlink_to(self.base / 'outside' / name)
        hub = Hub(self.config)
        key = repohub.workspace_id(repo.name)
        choices = {'linked_folders': dict.fromkeys(('first', 'second', 'third'), 'include'), 'checkouts': 'committed_only'}
        hub.save_outside_choices(key, {'choices': choices, 'revision': hub.outside_status(key)['revision']})
        hub.backup()
        before = hub.index[key]
        for name in ('first', 'second', 'third'):
            (self.base / 'outside' / name / 'file').write_text('changed ' + name)
        real, started = repohub.snapshot, []

        def quitting(root, *args, **kwargs):
            started.append(root.name)
            hub.stopping.set()
            return real(root, *args, **kwargs)
        attempted = []
        with patch('repohub.snapshot', side_effect=quitting):
            hub.backup(keys=[key], attempted_keys=attempted)
        self.assertEqual(started, ['first'])
        self.assertEqual(attempted, [], 'The folder stays due')
        self.assertEqual(hub.status['backup']['errors'], [])
        self.assertEqual(set(hub.index[key]['linked']), {'first', 'second', 'third'})
        self.assertNotEqual(hub.index[key]['linked']['first'], before['linked']['first'])
        self.assertEqual(hub.index[key]['linked']['second'], before['linked']['second'])

    def test_slow_git_does_not_make_a_folder_unavailable(self):
        hub = Hub(self.config)
        hub.backup()
        with patch('repohub.git_info', side_effect=subprocess.TimeoutExpired('git', 12)):
            hub.scan(force=True)
        for row in hub.status['repos']:
            self.assertNotIn('error', row)
            self.assertIsNone(row['changed_files'])
            self.assertEqual(row['verification']['state'], 'matched')

    def test_backup_finishing_during_an_upload_check_is_not_a_cleanup_failure(self):
        hub = Hub(self.config)
        hub.backup()
        key = workspace_id('First')
        previous = hub.index[key]['archive']
        real = subprocess.run

        def slow_check(command, **kwargs):
            if 'cloud-status' not in str(command[0]):
                return real(command, **kwargs)
            requests = json.loads(kwargs['input'])
            (self.base / 'repos/First/work.txt').write_text('edited %s' % time.time_ns())
            hub.backup(keys=[key])
            answer = {item['id']: {'ubiquitous': True, 'uploaded': True} for item in requests}
            return subprocess.CompletedProcess(command, 0, json.dumps(answer), '')
        with patch('repohub.subprocess.run', side_effect=slow_check):
            hub.refresh_cloud()
        self.assertNotEqual(hub.index[key]['archive'], previous)
        self.assertTrue(Path(previous).is_file(), 'the old copy waits for its replacement to be confirmed')
        self.assertFalse([event for event in read_events(hub.diagnostics.directory)
                          if event['event'] == 'retention_failed'])


if __name__ == '__main__':
    unittest.main()
