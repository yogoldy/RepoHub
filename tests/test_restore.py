"""A folder must come back exactly, into a new place, without touching anything that exists."""
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import unicodedata
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import restore_engine
from diagnostic_export import EVENTS
from repohub import Handler, Hub, ThreadingHTTPServer, atomic_json, snapshot, workspace_id
from restore_engine import Cancelled, Restore, RestoreFailed, WorkFolders
from restore_engine import free_name, volume_of
from restore_service import DAY, PRACTICE_SECONDS, QUIET_START_SECONDS, RestoreService
from source_tree import pack_source, tree_entries

NANOSECONDS = 1_700_000_000_123_456_789


def describe(root):
    """Names, permissions, contents, link targets and exact times of everything, and of the folder itself."""
    entries = tree_entries(root)
    info = os.stat(root)
    return ([entry if stat.S_ISREG(entry[1]) else (entry[0], entry[1], entry[3], entry[4]) for entry in entries],
            pack_source(root, entries), stat.S_IMODE(info.st_mode), info.st_mtime_ns)


def make_folder(root):
    root.mkdir(parents=True)
    (root / '.git').mkdir()
    (root / '.git/HEAD').write_text('ref: refs/heads/main\n')
    (root / '.env').write_text('IGNORED=synthetic')
    (root / 'uncommitted.txt').write_text('not in Git yet')
    (root / 'empty').mkdir()
    (root / 'Caf\u00e9 \u2603').mkdir()
    (root / 'Caf\u00e9 \u2603/na\u00efve.txt').write_text('accents')
    (root / 'shared').mkdir()
    (root / 'shared/file').write_text('open to everyone')
    os.chmod(root / 'shared', 0o777)
    os.chmod(root / 'shared/file', 0o666)
    (root / 'run.sh').write_text('#!/bin/sh\n')
    os.chmod(root / 'run.sh', 0o4755)
    (root / 'locked').mkdir()
    (root / 'locked/readonly').write_text('do not change')
    os.chmod(root / 'locked/readonly', 0o400)
    (root / 'inside').symlink_to('shared/file')
    (root / 'outside').symlink_to('/nowhere/synthetic')
    os.link(root / 'uncommitted.txt', root / 'same-file')
    (root / 'large').write_bytes(os.urandom(300_000))
    for path in sorted(root.rglob('*'), reverse=True):
        os.utime(path, ns=(NANOSECONDS, NANOSECONDS), follow_symlinks=False)
    os.chmod(root / 'locked', 0o555)
    os.chmod(root, 0o750)
    os.utime(root, ns=(NANOSECONDS, NANOSECONDS))


def archive_of(path, members):
    """A hand-made archive and the record a backup would have for it."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w:gz') as archive:
        for name, kind, value in members:
            member = tarfile.TarInfo(name)
            member.type, member.mode = kind, 0o755
            if kind == tarfile.REGTYPE:
                member.size = len(value)
            else:
                member.linkname = value
            archive.addfile(member, io.BytesIO(value) if kind == tarfile.REGTYPE else None)
    path.write_bytes(raw.getvalue())
    return {'archive': str(path), 'sha256': hashlib.sha256(raw.getvalue()).hexdigest(), 'source_bytes': 0}


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(lambda: subprocess.run(['/bin/chmod', '-R', 'u+rwX', self.temp.name], capture_output=True))
        self.base = Path(self.temp.name).resolve()
        self.place = self.base / 'restores'
        self.place.mkdir()
        self.folders = WorkFolders(self.base / 'work.json', atomic_json)

    def restore(self, entry, name='Back', **options):
        return Restore(entry, self.folders, **options).run(self.place, name)

    def saved(self):
        make_folder(self.base / 'Example')
        return snapshot(self.base / 'Example', self.base / 'archives', self.base / 'staging')

    def assert_nothing_left(self, *expected):
        self.assertEqual(sorted(path.name for path in self.place.iterdir()), sorted(expected))
        self.assertEqual(self.folders.noted(), [])

    def test_everything_comes_back_exactly(self):
        entry = self.saved()
        before = describe(self.base / 'Example')
        archive = Path(entry['archive']).read_bytes()
        result = self.restore(entry)
        self.assertEqual(describe(self.place / 'Back'), before)
        self.assertEqual((result['different_times'], result['simplified_permissions'], result['downloaded']), (0, 0, False))
        self.assertEqual(os.stat(self.place / 'Back/same-file').st_nlink, 2)
        self.assertEqual(describe(self.base / 'Example'), before)
        self.assertEqual(Path(entry['archive']).read_bytes(), archive)
        self.assert_nothing_left('Back')

    def test_documented_command_brings_permissions_back(self):
        entry = self.saved()
        guide = (Path(__file__).resolve().parents[1] / 'docs/GETTING_STARTED.md').read_text()
        self.assertIn('tar -xpzf "<path to the archive>" -C "$RESTORE"', guide)
        self.assertNotIn('tar -xzf', guide)
        subprocess.run(['/usr/bin/tar', '-xpzf', entry['archive'], '-C', str(self.place)], check=True, umask=0o022)
        def contents(root):  # macOS's tar may spell an accent with two characters; it stays the same file name.
            return {unicodedata.normalize('NFC', name): item for name, item in pack_source(root, tree_entries(root)).items()}
        self.assertEqual(contents(self.place / 'Example'), contents(self.base / 'Example'))

    def test_existing_name_is_never_touched_even_when_empty(self):
        entry = self.saved()
        (self.place / 'Back').mkdir()
        inode = os.stat(self.place / 'Back').st_ino
        with self.assertRaises(RestoreFailed) as failure:
            self.restore(entry)
        self.assertEqual(failure.exception.reason, 'name_taken')
        self.assertEqual((os.stat(self.place / 'Back').st_ino, list((self.place / 'Back').iterdir())), (inode, []))
        self.assert_nothing_left('Back')

    def test_damaged_archive_is_refused_before_anything_is_written(self):
        entry = self.saved()
        data = bytearray(Path(entry['archive']).read_bytes())
        data[len(data) // 2] ^= 1
        Path(entry['archive']).write_bytes(data)
        with patch.object(self.folders, 'create', side_effect=AssertionError('nothing may be written')):
            with self.assertRaises(RestoreFailed) as failure:
                self.restore(entry)
        self.assertEqual((failure.exception.reason, failure.exception.damaged), ('checksum_failed', True))
        self.assert_nothing_left()

    def test_archive_with_other_contents_than_recorded_is_refused(self):
        entry = {**self.saved(), 'content_signature': '0' * 64}
        with self.assertRaises(RestoreFailed) as failure:
            self.restore(entry)
        self.assertEqual(failure.exception.reason, 'contents_differ')
        self.assert_nothing_left()

    def test_unsafe_entries_are_refused_and_write_nothing_outside(self):
        folder, file, link, hard = tarfile.DIRTYPE, tarfile.REGTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE
        root = ('E', folder, '')
        for name, members in {
            'parent': [root, ('E/../out', file, b'x')],
            'absolute': [root, ('/E/out', file, b'x')],
            'other root': [root, ('F/out', file, b'x')],
            'through a link': [root, ('E/link', link, str(self.base)), ('E/link/out', file, b'x')],
            'over a link': [root, ('E/link', link, str(self.base / 'out')), ('E/link', file, b'x')],
            'twice': [root, ('E/a', file, b'x'), ('E/a', file, b'y')],
            'missing parent': [root, ('E/a/b', file, b'x')],
            'empty part': [root, ('E//a', file, b'x')],
            'hard link out': [root, ('E/a', hard, '../../out')],
            'hard link to a link': [root, ('E/a', link, '/etc/hosts'), ('E/b', hard, 'E/a')],
            'pipe': [root, ('E/pipe', tarfile.FIFOTYPE, '')],
            'no root': [('E/a', file, b'x')],
            'dots as root': [('..', folder, '')],
        }.items():
            with self.subTest(name):
                entry = archive_of(self.base / 'made.tar.gz', members)
                with self.assertRaises(RestoreFailed) as failure:
                    self.restore(entry)
                self.assertEqual(failure.exception.reason, 'unsafe_entry')
                self.assertFalse((self.base / 'out').exists())
                self.assert_nothing_left()

    def test_cancelling_at_any_moment_leaves_nothing(self):
        entry, steps = self.saved(), []
        self.restore(entry, 'Counted', check=lambda: steps.append(1))
        for moment in sorted({0, 1, len(steps) // 3, len(steps) // 2, len(steps) - 1}):
            left = [moment]
            def check():
                left[0] -= 1
                if left[0] < 0:
                    raise Cancelled()
            with self.subTest(moment), self.assertRaises(Cancelled):
                self.restore(entry, check=check)
            self.assert_nothing_left('Counted')

    def test_full_disk_is_said_plainly_and_cleaned_up(self):
        entry = self.saved()
        small = type('Usage', (), {'free': restore_engine.SPACE_RESERVE - 1})
        with patch('restore_engine.shutil.disk_usage', return_value=small), self.assertRaises(RestoreFailed) as failure:
            self.restore(entry)
        self.assertEqual(failure.exception.reason, 'not_enough_space')
        with patch.object(Restore, 'write_file', side_effect=OSError(28, 'No space left on device')):
            with self.assertRaises(RestoreFailed) as failure:
                self.restore(entry)
        self.assertEqual((failure.exception.reason, failure.exception.damaged), ('disk_full', False))
        self.assert_nothing_left()

    def test_restored_file_that_differs_is_noticed(self):
        entry, real = self.saved(), Restore.compare
        def tampered(restore, root):
            with open(root / 'large', 'r+b') as file:
                file.write(b'other')
            return real(restore, root)
        with patch.object(Restore, 'compare', tampered), self.assertRaises(RestoreFailed) as failure:
            self.restore(entry)
        self.assertEqual(failure.exception.reason, 'comparison_failed')
        self.assert_nothing_left()

    def test_archive_replaced_while_it_is_read_cannot_be_mixed_in(self):
        entry = self.saved()
        path, before = Path(entry['archive']), describe(self.base / 'Example')
        def progress(stage, _share):
            if stage == 'unpacking' and path.exists():
                path.unlink()  # As when a newer backup was uploaded and this one is removed.
        self.restore(entry, progress=progress)
        self.assertEqual(describe(self.place / 'Back'), before)

    def test_archive_only_in_icloud_is_downloaded_first(self):
        entry, answers = self.saved(), iter([False, False, True])
        with patch('restore_engine.stored_on_this_mac', side_effect=lambda _: next(answers, True)):
            self.assertTrue(self.restore(entry)['downloaded'])
        with patch('restore_engine.stored_on_this_mac', return_value=False), \
                patch('builtins.open', side_effect=TimeoutError(60, 'timed out')):
            with self.assertRaises(RestoreFailed) as failure:
                restore_engine.download(entry['archive'], lambda: None, poll=0.01)
        self.assertEqual((failure.exception.reason, failure.exception.damaged), ('download_failed', False))

    def test_note_stays_while_a_folder_or_its_disk_cannot_be_identified(self):
        work = self.folders.create(self.place)
        (work / 'half').write_text('gigabytes')
        with patch('restore_engine.volume_of', return_value='another disk'):
            self.assertEqual(self.folders.clean(), 0)
        os.rename(self.place, self.base / 'unplugged')
        self.assertEqual(self.folders.clean(), 0)
        os.rename(self.base / 'unplugged', self.place)
        self.assertEqual((self.folders.clean(), work.exists(), self.folders.noted()), (1, False, []))

    def test_trouble_after_the_folder_is_in_place_is_no_failure(self):
        entry = self.saved()
        real = Restore.set_mode
        def refuse_at_the_end(restore, target, mode):
            if (self.place / 'Back').exists():
                raise OSError(5, 'Input/output error')
            return real(restore, target, mode)
        with patch.object(Restore, 'set_mode', refuse_at_the_end), \
                patch('restore_engine.shutil.rmtree', side_effect=OSError(5, 'Input/output error')):
            self.assertEqual(self.restore(entry)['simplified_permissions'], 1)
        self.assertTrue((self.place / 'Back').is_dir())
        self.assertEqual(self.folders.clean(), 1)

    def test_very_long_names_still_get_a_date(self):
        name = free_name(self.place, '\u00e9' * 127, 0)
        self.assertLessEqual(len(os.fsencode(name + ' (99)')), 255)
        self.assertIn(' from ', name)

    def test_old_archive_without_exact_times_still_restores(self):
        source = self.base / 'Example'
        make_folder(source)
        path = self.base / 'old.tar.gz'
        with tarfile.open(path, 'w:gz') as archive:
            archive.add(source, arcname='Example')
        self.restore({'archive': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        self.assertEqual(describe(self.place / 'Back')[1], describe(source)[1])
        self.assertLess(abs(os.stat(self.place / 'Back/large').st_mtime_ns - NANOSECONDS), 1000)

    def test_cleanup_after_a_crash_removes_only_noted_folders(self):
        work = self.folders.create(self.place)
        (work / 'Example/locked').mkdir(parents=True)
        (work / 'Example/locked/file').write_text('half finished')
        os.chmod(work / 'Example/locked', 0o555)
        stranger = self.place / '.repohub-restore-000000000000000000000000'
        stranger.mkdir()
        swapped = self.folders.create(self.place)
        os.rename(swapped, self.base / 'moved')
        swapped.mkdir()
        (swapped / 'mine').write_text('made by someone else')
        self.folders.note(self.place, inode=os.stat(self.place).st_ino, volume=volume_of(self.place))
        WorkFolders(self.base / 'work.json', atomic_json).clean()
        self.assertFalse(work.exists())
        self.assertTrue(stranger.is_dir())
        self.assertEqual((swapped / 'mine').read_text(), 'made by someone else')


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(lambda: subprocess.run(['/bin/chmod', '-R', 'u+rwX', self.temp.name], capture_output=True))
        self.base = Path(self.temp.name).resolve()
        self.home = self.base / 'repos'
        make_folder(self.home / 'Example')
        make_folder(self.home / 'Other')
        (self.base / 'cloud').mkdir()
        self.config = {'repos_root': str(self.home), 'backup_root': str(self.base / 'cloud/Backups'),
                       'state_dir': str(self.base / 'state'), 'retention': 'latest',
                       'restore_root': str(self.base / 'Repo Hub Restores')}
        self.hub = Hub(self.config)
        self.hub.backup()
        self.key = workspace_id('Example')
        self.service = self.hub.restores

    def request(self, **changes):
        return {'repo_id': self.key, 'part': '', 'backup': self.hub.index[self.key]['sha256'], 'place': 'new', **changes}

    def finish(self):
        deadline = time.monotonic() + 20
        while self.service.status()['current']['state'] == 'running' and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.service.status()['current']

    def delete_source(self):
        subprocess.run(['/bin/chmod', '-R', 'u+rwX', str(self.home / 'Example')], check=True)
        subprocess.run(['/bin/rm', '-r', str(self.home / 'Example')], check=True)

    def test_folder_comes_back_beside_the_original(self):
        before = describe(self.home / 'Example')
        for number in (1, 2):
            self.service.start(self.request())
            done = self.finish()
            self.assertEqual(done['state'], 'done', done)
            self.assertEqual(describe(Path(done['path'])), before)
        self.assertEqual(len(list((self.base / 'Repo Hub Restores').iterdir())), 2)
        self.assertEqual(describe(self.home / 'Example'), before)

    def test_deleted_folder_can_return_to_its_place_and_is_backed_up_again(self):
        before = describe(self.home / 'Example')
        with self.assertRaises(FileExistsError):
            self.service.start(self.request(place='original'))
        self.delete_source()
        self.hub.scan()
        self.assertEqual([item['id'] for item in self.hub.status['removed']], [self.key])
        self.assertTrue(self.service.choices(self.key)[0]['original_free'])
        self.service.start(self.request(place='original'))
        self.assertEqual(self.finish()['state'], 'done')
        self.assertEqual(describe(self.home / 'Example'), before)
        self.hub.scan()
        self.assertEqual(self.hub.status['removed'], [])
        row = next(row for row in self.hub.status['repos'] if row['id'] == self.key)
        self.assertNotIn('error', row)
        self.assertEqual(row['verification']['state'], 'matched')

    def test_folder_that_is_back_is_never_reported_as_lost(self):
        os.rename(self.home / 'Example', self.base / 'aside')
        self.service.returned = lambda key, path: (_ for _ in ()).throw(OSError(28, 'No space left on device'))
        self.service.start(self.request(place='original'))
        self.assertEqual(self.finish()['state'], 'done')
        self.assertTrue((self.home / 'Example').is_dir())

    def test_restore_works_without_the_whole_repos_folder(self):
        os.rename(self.home, self.base / 'gone')
        self.hub.scan()
        self.assertFalse(self.service.choices(self.key)[0]['original_free'])
        self.service.start(self.request())
        self.assertEqual(self.finish()['state'], 'done')

    def test_requests_name_a_saved_backup_and_nothing_else(self):
        for changes in ({'path': '/'}, {'place': str(self.base)}, {'part': 5}):
            with self.assertRaises(ValueError):
                self.service.start({**self.request(), **changes})
        for changes in ({'repo_id': '../Other'}, {'backup': '0' * 64}, {'part': 'linked/x'}, {'repo_id': 'repohub-data'}):
            with self.assertRaises(FileExistsError):
                self.service.start(self.request(**changes))
        self.assertFalse((self.base / 'Repo Hub Restores').exists())

    def test_backup_runs_normally_during_a_restore(self):
        before, entered, release = describe(self.home / 'Example'), threading.Event(), threading.Event()
        real = Restore.unpack
        def slow(restore, source, work):
            entered.set()
            release.wait(20)
            return real(restore, source, work)
        with patch.object(Restore, 'unpack', slow):
            self.service.start(self.request())
            self.assertTrue(entered.wait(10))
            with self.assertRaises(FileExistsError):
                self.service.start(self.request())
            (self.home / 'Example/uncommitted.txt').write_text('edited meanwhile')
            old = self.hub.index[self.key]['archive']
            self.hub.backup()
            self.assertEqual(self.hub.status['backup']['errors'], [])
            self.assertNotEqual(self.hub.index[self.key]['archive'], old)
            self.assertTrue(Path(old).exists())
            os.unlink(old)  # What happens once macOS confirms the newer upload.
            release.set()
            done = self.finish()
        self.assertEqual(done['state'], 'done', done)
        self.assertEqual(describe(Path(done['path'])), before)

    def test_cancel_names_the_running_restore(self):
        entered = threading.Event()
        real = Restore.unpack
        def slow(restore, source, work):
            entered.set()
            while True:
                restore.check()
                time.sleep(0.01)
        with patch.object(Restore, 'unpack', slow):
            started = self.service.start(self.request())
            self.assertTrue(entered.wait(10))
            with self.assertRaises(ValueError):
                self.service.cancel({'id': 'other'})
            self.service.cancel({'id': started['id']})
            self.assertEqual(self.finish()['state'], 'cancelled')
        self.assertEqual(list((self.base / 'Repo Hub Restores').iterdir()), [])

    def test_left_out_folders_and_git_pointers_are_reported(self):
        items = [{'path': 'node_modules', 'files': 1, 'bytes': 5, 'rebuild': 'npm install', 'because': 'test'}]
        self.hub.index[self.key]['left_out'] = items
        self.service.start(self.request())
        done = self.finish()
        self.assertEqual((done['left_out'], done['linked_git']), (items, False))

    def test_restored_copies_are_never_monitored(self):
        (self.home / 'Repo Hub Restores/Example').mkdir(parents=True)
        self.hub.scan()
        self.assertEqual(sorted(row['name'] for row in self.hub.status['repos']), ['Example', 'Other'])

    def test_http_routes_keep_every_check(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.hub = self.hub
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = f'http://127.0.0.1:{server.server_port}'
        def send(path, headers, value=None):
            body = json.dumps(value).encode() if value is not None else None
            try:
                with urllib.request.urlopen(urllib.request.Request(origin + path, body, headers)) as answer:
                    return answer.status, json.loads(answer.read())
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.loads(error.read())
        good = {'Origin': origin, 'X-RepoHub-Token': self.hub.csrf, 'Content-Type': 'application/json'}
        for path in ('/api/restore/start', '/api/restore/cancel', '/api/skipping'):
            for bad in ({**good, 'Origin': 'http://example.invalid'}, {**good, 'X-RepoHub-Token': 'x'}, {**good, 'Host': 'x'}):
                self.assertEqual(send(path, bad, self.request())[0], 403)
        code, listed = send('/api/restore/' + self.key, {})
        self.assertEqual((code, [item['name'] for item in listed['backups']]), (200, ['Example']))
        self.assertNotIn('archive', listed['backups'][0])
        self.assertNotIn(str(self.base), json.dumps(listed))
        self.assertEqual(send('/api/restore/start', good, self.request(backup='0' * 64))[0], 409)
        self.assertEqual(send('/api/restore/start', good, self.request())[0], 202)
        self.assertEqual(self.finish()['state'], 'done')


class PracticeTests(ServiceTests):
    for name in [name for name in vars(ServiceTests) if name.startswith('test_')]:
        locals()[name] = None
    del name

    def setUp(self):
        super().setUp()
        self.practice = self.service.practice
        self.practice.opened = float(int(time.time()))  # Whole seconds, so adding days is exact.
        self.now = self.practice.opened + QUIET_START_SECONDS
        self.practice.clock = lambda: self.now
        plenty = type('Usage', (), {'free': 10 ** 15})
        space = patch('restore_service.shutil.disk_usage', return_value=plenty)
        self.space = space.start()
        self.addCleanup(space.stop)

    def tick(self, power='adapter', busy=lambda: False):
        started = self.practice.tick(power if callable(power) else lambda: power, busy)
        self.assertTrue(self.practice.finished.wait(20))
        return started

    def last(self):
        return self.practice.status()['last']

    def assert_no_copy_left(self):
        folder = self.hub.state_dir / 'practice'
        self.assertEqual(list(folder.iterdir()) if folder.exists() else [], [])

    def test_every_backup_gets_a_turn_about_monthly_and_changes_nothing(self):
        before = {path: path.read_bytes() for path in self.hub.backups.rglob('*') if path.is_file()}
        names = []
        for _ in range(3):
            self.assertTrue(self.tick())
            self.assertEqual((self.last()['result'], self.last()['from_icloud']), ('passed', False))
            names.append(self.last()['name'])
            self.assertFalse(self.tick())
            self.now += PRACTICE_SECONDS - 60
            self.assertFalse(self.tick())
            self.now += 60
        self.assertEqual((sorted(names[:2]), names[2]), (['Example', 'Other'], names[0]))
        self.assertEqual({path: path.read_bytes() for path in self.hub.backups.rglob('*') if path.is_file()}, before)
        self.assert_no_copy_left()

    def test_it_waits_for_power_space_backups_and_a_quiet_start(self):
        self.now -= 1
        self.assertFalse(self.tick())
        self.now += 1
        self.assertFalse(self.tick(power='battery'))
        self.assertFalse(self.tick(busy=lambda: True))
        self.space.return_value = type('Usage', (), {'free': 10 ** 9})
        self.assertFalse(self.tick())
        self.assertIsNone(self.practice.status()['waiting'])
        self.now += 15 * DAY
        self.assertEqual(self.practice.status()['waiting'], 'space')
        self.assertIsNone(self.last())

    def test_a_backup_or_a_restore_interrupts_it_and_leaves_no_copy(self):
        busy = iter([False, False, False])
        self.assertTrue(self.tick(busy=lambda: next(busy, True)))
        self.assertIsNone(self.last())
        self.assert_no_copy_left()
        self.assertFalse(self.tick())
        self.now += DAY
        self.assertTrue(self.tick())
        self.assertEqual(self.last()['result'], 'passed')

    def test_backup_only_in_icloud_goes_first_and_is_said(self):
        other = self.hub.index[workspace_id('Other')]['archive']
        with patch('restore_service.stored_on_this_mac', side_effect=lambda path: path != other), \
                patch('restore_engine.stored_on_this_mac', side_effect=[False, True]):
            self.assertTrue(self.tick())
        self.assertEqual((self.last()['name'], self.last()['from_icloud']), ('Other', True))

    def test_damaged_backup_is_one_problem_until_it_is_replaced(self):
        for key in self.hub.index:
            if key != 'repohub-data':
                path = Path(self.hub.index[key]['archive'])
                data = bytearray(path.read_bytes())
                data[100] ^= 1
                path.write_bytes(data)
                break
        damaged = path.read_bytes()
        while not self.practice.status()['failed']:
            self.assertTrue(self.tick())
            self.now += PRACTICE_SECONDS
        self.assertEqual(path.read_bytes(), damaged)
        self.assert_no_copy_left()
        problems = [item for item in self.hub.public_status()['problems'] if 'can\u2019t be restored' in item['detail']]
        self.assertEqual([(item['repo_id'], item['action']) for item in problems], [(key, 'backup')])
        self.hub.backup(keys=[key], reason='manual')
        self.assertEqual(self.practice.status()['failed'], [])

    def damage(self, name):
        path = Path(self.hub.index[workspace_id(name)]['archive'])
        data = bytearray(path.read_bytes())
        data[100] ^= 1
        path.write_bytes(data)
        return path

    def test_damaged_backup_does_not_keep_the_others_waiting(self):
        path = self.damage('Example')
        seen = []
        for _ in range(6):
            self.assertTrue(self.tick())
            seen.append((self.last()['name'], self.last()['result']))
            self.now += PRACTICE_SECONDS
        self.assertGreaterEqual(seen.count(('Other', 'passed')), 2)
        self.assertGreaterEqual(seen.count(('Example', 'failed')), 2)
        self.assertEqual(len(self.practice.status()['failed']), 1)
        path.unlink()  # A person may delete the useless backup of a folder that is gone.
        self.assertEqual(self.practice.status()['failed'], [])

    def test_backup_that_is_always_interrupted_does_not_keep_the_others_waiting(self):
        first = self.practice.next_backup()['name']
        self.assertTrue(self.tick(busy=lambda answers=iter([False]): next(answers, True)))
        self.assertNotEqual(self.practice.next_backup()['name'], first)

    def test_unplugging_the_power_adapter_stops_it(self):
        answers = iter(['adapter'] * 3)
        self.assertTrue(self.tick(power=lambda: next(answers, 'battery')))
        self.assertIsNone(self.last())
        self.assert_no_copy_left()

    def test_backup_that_cannot_be_restored_is_not_called_good_and_is_replaced(self):
        key = workspace_id('Example')
        for reason in ('checksum_failed', 'contents_differ'):
            with self.subTest(reason):
                self.hub.backup()
                self.hub.scan()
                before = self.hub.index[key]['sha256']
                self.hub.practice_result(key, '', before, reason)
                remembered = self.hub.state_dir / 'unusable-archives.json'
                if reason == 'checksum_failed':
                    self.damage('Example')
                self.hub.scan()
                self.assertTrue(next(row for row in self.hub.status['repos'] if row['id'] == key)['needs_backup'])
                archive = self.hub.index[key]['archive']
                self.hub.backup(reason='scheduled')
                self.assertNotEqual(self.hub.index[key]['archive'], archive)
                self.assertNotIn('unusable', self.hub.index[key])
                known = json.loads(remembered.read_text()) if remembered.exists() else []
                self.assertEqual(known, [before] if reason == 'contents_differ' else [],
                                 'The mark outlives the archive, for copies that were made from it')
                self.hub.scan()
                self.assertFalse(next(row for row in self.hub.status['repos'] if row['id'] == key)['needs_backup'])

    def test_odd_saved_data_never_stops_the_app(self):
        for text in ('{"tests":{"x|":5}}', '[]', '{"tests":{},"tried":[]}', 'no json', '{"tests":{"x|":{"at":"now"}}}'):
            for name in ('practice-restore.json', 'first-attempts.json', 'restore-work.json'):
                with self.subTest((name, text)):
                    (self.hub.state_dir / name).write_text(text)
                    hub = Hub(self.config)
                    self.assertEqual(hub.public_status()['restore']['practice']['failed'], [])
                    hub.backup(keys=[self.key])
                    self.assertFalse(hub.status['backup'].get('errors'))
                    (self.hub.state_dir / name).unlink(missing_ok=True)

    def test_trouble_on_this_mac_is_not_called_a_damaged_backup(self):
        with patch.object(Restore, 'write_file', side_effect=OSError(28, 'No space left on device')):
            self.assertTrue(self.tick())
        self.assertEqual((self.practice.status()['failed'], self.last()), ([], None))
        self.assert_no_copy_left()

    def test_crash_midway_is_cleaned_up_at_the_next_start(self):
        folder = self.hub.state_dir / 'practice'
        folder.mkdir(exist_ok=True)
        work = self.service.folders.create(folder)
        (work / 'half').write_text('gigabytes')
        Hub(self.config, owns_staging=False)
        self.assertTrue(work.exists())  # A second copy of the app must not clean up under the first.
        Hub(self.config)
        self.assertFalse(work.exists())

    def test_its_history_survives_a_restart_and_its_events_can_be_shared(self):
        self.assertTrue(self.tick())
        self.assertEqual(Hub(self.config).restores.practice.status()['last'], self.last())
        self.assertLessEqual({'restore_finished', 'practice_restore', 'restore_cleanup', 'skip_choice'}, EVENTS)


if __name__ == '__main__':
    unittest.main()
