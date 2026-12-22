"""What a person sees, and what the update check hears, while the helper looks at every folder for the first time."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler
import urllib.error
import urllib.request

from repohub import ThreadingHTTPServer
import update_recovery

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = 'com.leogoldberg.repohub.test.start'
CHILD = """
import sys, time
from pathlib import Path
import repohub
root = Path(sys.argv[1])
original, listing = repohub.load_json, repohub.Hub.folder_listing
release = {'source_revision': 'a' * 40, 'build': '21', 'bundle_id': 'com.leogoldberg.repohub.test.start'}
repohub.load_json = lambda path, default: release if Path(path).name == 'release.json' else original(path, default)
def held(self, key, folder):
    if self.starting and self.starting['checked'] == 1:
        while not (root / 'go').exists(): time.sleep(.02)
    return listing(self, key, folder)
repohub.Hub.folder_listing = held
repohub.Hub.automatic_tick = lambda self: None
repohub.Hub.refresh_cloud = lambda self: None
sys.argv = ['repohub.py', '--config', str(root / 'config.json'), '--bundled']
repohub.main()
"""
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class StartTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()

    def test_the_helper_says_how_far_it_is_and_does_nothing_else_until_ready(self):
        for name in ('One private name', 'Two', 'Three'):
            (self.base / 'repos' / name).mkdir(parents=True)
            (self.base / 'repos' / name / 'work.txt').write_text(name)
        (self.base / 'cloud').mkdir()
        probe = ThreadingHTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler)
        port = probe.server_port
        probe.server_close()
        (self.base / 'config.json').write_text(json.dumps({
            'repos_root': str(self.base / 'repos'), 'backup_root': str(self.base / 'cloud/Backups'), 'port': port,
            'state_dir': str(self.base / 'state'), 'cloud_helper': '/nonexistent-test-provider', 'scan_seconds': 3600}))
        url = 'http://127.0.0.1:%d' % port

        def ask(path, data=None):
            try:
                with OPENER.open(urllib.request.Request(url + path, data=data), timeout=2) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                return error.code, json.load(error)
            except OSError:
                return None, {}
        child = subprocess.Popen([sys.executable, '-B', '-c', CHILD, str(self.base)], cwd=ROOT,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 20
            while ask('/api/status')[1].get('starting') != {'checked': 1, 'total': 3}:
                self.assertLess(time.monotonic(), deadline, 'The helper never said how far it is')
                time.sleep(.02)
            code, reply = ask('/api/status')
            self.assertEqual(code, 503)
            self.assertEqual(reply['application_release']['build'], '21')
            self.assertNotIn('private name', json.dumps(reply))
            self.assertNotIn('repos', reply)
            for path in ('/menu.html', '/api/session', '/api/settings'):
                self.assertEqual(ask(path)[0], 503, path)
            self.assertEqual(ask('/api/backup', b'{}')[0], 403)
            (self.base / 'go').touch()
            while ask('/api/status')[0] != 200:
                self.assertLess(time.monotonic(), deadline, 'The helper never became ready')
                time.sleep(.02)
            code, status = ask('/api/status')
            self.assertEqual(len(status['repos']), 3)
            self.assertNotIn('starting', status)
            child.send_signal(signal.SIGTERM)
            self.assertEqual(child.wait(timeout=10), 0)
        finally:
            (self.base / 'go').touch()
            if child.poll() is None:
                child.kill()
            child.wait()

    def guard(self, replies, build='21'):
        """Run the update check against a helper that gives these answers, one per question."""
        answers = iter(replies)

        class Helper(BaseHTTPRequestHandler):
            def do_GET(self):
                nonlocal last
                last = next(answers, last)
                body = json.dumps(last if last == 'ready' else {
                    'starting': {'checked': last, 'total': 9}, 'application_release': {'build': build}}).encode()
                if last == 'ready':
                    body = json.dumps({'application_release': {'build': build, 'bundle_id': BUNDLE}}).encode()
                self.send_response(200 if last == 'ready' else 503)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *arguments):
                pass
        last = None
        server = ThreadingHTTPServer(('127.0.0.1', 0), Helper)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        record = {'port': server.server_port, 'target_build': '21', 'bundle_id': BUNDLE}
        clock = [0.0]
        try:
            with patch.object(update_recovery, 'validate_record', return_value=(self.base, self.base, self.base)), \
                    patch.object(update_recovery, 'app_info', return_value={'CFBundleIdentifier': 'gave up'}), \
                    patch.object(update_recovery.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(update_recovery.time, 'sleep', side_effect=lambda s: clock.__setitem__(0, clock[0] + 100)):
                return update_recovery.guard(record), clock[0]
        finally:
            server.shutdown()
            server.server_close()

    def test_a_slow_first_check_never_undoes_a_good_update(self):
        # Every question is 100 seconds apart, so this start takes 15 minutes: far more than the two-minute limit.
        self.assertEqual(self.guard([0, 0, 0, 1, 1, 1, 1, 1, 2, 'ready'])[0], 'healthy')

    def test_a_start_that_stops_or_crashes_again_and_again_is_still_given_up(self):
        result, waited = self.guard([0, 1, 2] + [0, 1, 2] * 20)
        self.assertEqual(result, 'identity_changed')
        self.assertLessEqual(waited, 1300)
        result, waited = self.guard([0, 1, 2, 3, 'ready'], build='20')
        self.assertEqual((result, waited <= 200), ('identity_changed', True), 'Only the new build may ask for more time')

    @unittest.skipUnless(sys.platform == 'darwin', 'Needs AppKit')
    def test_the_start_screen_is_dark_and_warns_only_when_something_is_wrong(self):
        subprocess.run(['/usr/bin/xcrun', 'swiftc', '-module-cache-path', str(self.base / 'modules'),
                        str(ROOT / 'native/StartScreen.swift'), str(ROOT / 'tests/start_screen_checks.swift'),
                        '-o', str(self.base / 'checks')], check=True, capture_output=True, timeout=120)
        picture = [os.environ['REPOHUB_TEST_PICTURES']] if os.environ.get('REPOHUB_TEST_PICTURES') else []
        shown = subprocess.run([str(self.base / 'checks'), *picture], capture_output=True, text=True, timeout=30)
        self.assertEqual(shown.returncode, 0, shown.stderr)


if __name__ == '__main__':
    unittest.main()
