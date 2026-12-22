import copy
import json
import subprocess
import threading
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from repohub import Hub, sha256, atomic_json, utc_now
from status_health import ProblemTracker


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.cloud = self.base / 'cloud'; self.cloud.mkdir()
        self.dest = self.cloud / 'Backups'; self.dest.mkdir()
        self.source = self.base / 'repos/Project'; self.source.mkdir(parents=True)
        (self.source / 'work').write_text('original source')
        self.config = {'repos_root': str(self.source.parent), 'backup_root': str(self.dest),
                       'state_dir': str(self.base / 'state'), 'retention': 'all',
                       '_setup_test_cloud_root': str(self.cloud)}
        self.hub = Hub(self.config)

    def tearDown(self):
        self.temp.cleanup()

    def draft(self, hub=None, destination=None):
        hub = hub or self.hub
        status = hub.setup.status()
        return {key: status[key] for key in ['source', 'settings', 'revision', 'discovery_parent']} | {
            'destination': str(destination or self.dest)}

    def apply(self, hub=None, destination=None):
        hub = hub or self.hub
        draft = self.draft(hub, destination)
        review = hub.setup.review(draft)
        return hub.setup.apply({'draft': draft, 'review': review['review'], 'backup_now': False})

    def test_existing_apply_migrates_names_but_preserves_bytes_ids_settings_and_restart(self):
        self.hub.backup()
        before = copy.deepcopy(self.hub.index)
        key = next(iter(self.hub.repositories()))
        self.hub.repo_settings[key] = copy.deepcopy(self.hub.settings)
        atomic_json(self.hub.repo_settings_path, self.hub.repo_settings)
        self.hub.cloud_states[key] = {'state': 'uploaded', 'archive': before[key]['archive']}
        result = self.apply()
        current = self.hub.index[key]
        self.assertTrue(result['reviewed'])
        self.assertEqual(Path(current['archive']).parent, self.dest / 'Project')
        self.assertEqual(sha256(current['archive']), before[key]['sha256'])
        self.assertEqual(current['sha256'], before[key]['sha256'])
        self.assertEqual(self.hub.cloud_for(key, current)['state'], 'unknown')
        restarted = Hub(self.config)
        self.assertIn(key, restarted.repositories())
        self.assertEqual(restarted.repo_settings[key], self.hub.repo_settings[key])
        self.assertEqual(restarted.index[key], current)
        self.assertFalse(restarted.setup.status()['recovery_required'])

    def test_an_error_from_macos_is_explained_in_words(self):
        for error, words in ((PermissionError(13, 'Permission denied', '/synthetic/private'), 'Access denied'),
                             (FileNotFoundError(2, 'No such file or directory', '/synthetic/private'), 'Folder or storage unavailable'),
                             (ValueError('Choose at least one folder'), 'Choose at least one folder')):
            with self.subTest(words), patch.object(self.hub.setup, 'review', side_effect=error):
                self.hub.setup.operation = {'state': 'checking'}
                self.hub.setup.run('review', {})
                shown = self.hub.setup.snapshot()['error']
                self.assertTrue(shown.startswith(words), shown)
                self.assertNotIn('Errno', shown)
                self.assertNotIn('/synthetic', shown)

    def test_destination_switch_keeps_old_archives_and_requires_new_copy(self):
        self.hub.backup(); before = copy.deepcopy(self.hub.index)
        target = self.cloud / 'New'; target.mkdir()
        self.apply(destination=target)
        key = next(iter(self.hub.repositories()))
        self.assertTrue(self.hub.public_status()['repos'][0]['needs_backup'])
        self.hub.backup()
        self.assertEqual(Path(self.hub.index[key]['archive']).parent, target / 'Project')
        for value in before.values():
            self.assertEqual(sha256(value['archive']), value['sha256'])
        self.assertEqual(Hub(self.config).backups, target)

    def test_fresh_install_is_idle_until_explicit_apply_and_preserves_default_schedule(self):
        config = {**self.config, 'setup_required': True, 'sources': {'mode': 'manual', 'paths': []}}
        config.pop('repos_root'); config['state_dir'] = str(self.base / 'fresh')
        fresh = Hub(config)
        self.assertFalse(fresh.configured)
        with self.assertRaises(ValueError):
            fresh.backup()
        fresh.automatic_tick()
        self.assertFalse((fresh.state_dir / 'backups.json').exists())
        draft = self.draft(fresh)
        draft['source']['paths'] = [str(self.source)]
        with self.assertRaises(FileExistsError):
            fresh.setup.apply({'draft': draft, 'review': 'invented', 'backup_now': False})
        review = fresh.setup.review(draft)
        fresh.setup.apply({'draft': draft, 'review': review['review'], 'backup_now': False})
        self.assertTrue(fresh.configured)
        self.assertEqual(fresh.settings['battery']['frequency_minutes'], 60)
        self.assertFalse((fresh.state_dir / 'backups.json').read_text() != '{}\n')
        self.assertGreater(fresh.last_periodic_at, 0)
        self.assertTrue(Hub(config).configured)

    def test_status_stays_available_while_setup_reads_every_source(self):
        # Re-checking large sources used to run under the global lock and freeze status and the panel.
        draft = self.draft(); review = self.hub.setup.review(draft)
        reading = threading.Event(); release = threading.Event(); outcome = {}
        original = self.hub.setup.candidate
        def slow_candidate(*args, **kwargs):
            reading.set()
            self.assertTrue(release.wait(10))
            return original(*args, **kwargs)
        def run():
            try:
                outcome['result'] = self.hub.setup.apply({'draft': draft, 'review': review['review'], 'backup_now': False})
            except Exception as error:
                outcome['error'] = error
        with patch.object(self.hub.setup, 'candidate', side_effect=slow_candidate):
            worker = threading.Thread(target=run); worker.start()
            self.assertTrue(reading.wait(5))
            self.assertTrue(self.hub.lock.acquire(timeout=1), 'Setup held the global lock while reading sources')
            self.hub.lock.release()
            self.hub.public_status()
            release.set(); worker.join(20)
        self.assertNotIn('error', outcome)
        self.assertTrue((self.hub.data_dir / 'setup.json').exists())

    def test_settings_saved_while_setup_reads_sources_stop_the_apply(self):
        draft = self.draft(); review = self.hub.setup.review(draft)
        original = self.hub.setup.candidate
        def candidate_then_other_change(*args, **kwargs):
            value = original(*args, **kwargs)
            atomic_json(self.hub.settings_path, {**self.hub.settings, 'battery': {
                'frequency_minutes': 15, 'after_edits': False, 'edit_delay_minutes': 5}})
            return value
        with patch.object(self.hub.setup, 'candidate', side_effect=candidate_then_other_change):
            with self.assertRaises(FileExistsError):
                self.hub.setup.apply({'draft': draft, 'review': review['review'], 'backup_now': False})
        self.assertFalse((self.hub.data_dir / 'setup.json').exists())

    def test_stale_busy_denied_and_changed_selection_never_apply_a_partial_draft(self):
        draft = self.draft(); review = self.hub.setup.review(draft)
        baseline = self.hub.registry.path.read_bytes()
        changed = copy.deepcopy(draft); changed['settings']['battery']['frequency_minutes'] = 15
        with self.assertRaises(FileExistsError):
            self.hub.setup.apply({'draft': changed, 'review': review['review'], 'backup_now': False})
        with self.hub.backup_lock, self.assertRaises(FileExistsError):
            self.hub.setup.apply({'draft': draft, 'review': review['review'], 'backup_now': False})
        with patch('setup_service.probe_source', side_effect=PermissionError('synthetic denial')):
            with self.assertRaises(PermissionError):
                self.hub.setup.apply({'draft': draft, 'review': review['review'], 'backup_now': False})
        self.assertEqual(baseline, self.hub.registry.path.read_bytes())
        self.assertFalse((self.hub.data_dir / 'setup.json').exists())
        self.hub.save_settings({'revision': self.hub.settings_status()['revision'],
                                'settings': self.hub.settings})
        atomic_json(self.hub.settings_path, {**self.hub.settings, 'battery': {
            'frequency_minutes': 15, 'after_edits': False, 'edit_delay_minutes': 5}})
        with self.assertRaises(FileExistsError):
            self.hub.setup.apply({'draft': draft, 'review': review['review'], 'backup_now': False})

    def test_existing_continue_and_fresh_cancel_do_not_activate_changes(self):
        source = self.hub.registry.path.read_bytes()
        revision = self.hub.setup.status()['revision']
        self.hub.setup.continue_current({'revision': revision})
        self.assertEqual(source, self.hub.registry.path.read_bytes())
        self.assertIsNone(self.hub.layout.names)
        self.assertTrue(Hub(self.config).setup_record['reviewed'])

    def test_interrupted_metadata_save_blocks_runtime_until_restart_recovers(self):
        self.hub.backup()
        draft = self.draft(); review = self.hub.setup.review(draft)
        original = self.hub.setup.writer
        def fail(path, value):
            if Path(path).name == 'setup.json':
                raise OSError('synthetic storage failure')
            original(path, value)
        self.hub.setup.writer = fail
        with self.assertRaises(OSError):
            self.hub.setup.apply({'draft': draft, 'review': review['review'], 'backup_now': False})
        self.assertTrue(self.hub.setup_recovery_required)
        with self.assertRaises(ValueError):
            self.hub.backup()
        self.assertTrue(Hub(self.config).setup.status()['reviewed'])

    def test_nested_readable_layout_retention_keeps_siblings_until_exact_upload(self):
        other = self.base / 'Other/Project'; other.mkdir(parents=True)
        (other / 'work').write_text('second repo')
        self.hub.retention = 'latest'; self.hub.config['require_upload_before_prune'] = True
        draft = self.draft()
        draft['source'] = {'mode': 'manual', 'paths': [str(self.source), str(other)]}
        review = self.hub.setup.review(draft)
        self.hub.setup.apply({'draft': draft, 'review': review['review'], 'backup_now': False})
        self.hub.backup()
        self.assertEqual(self.hub.status['backup']['errors'], [])
        before = copy.deepcopy(self.hub.index)
        (self.source / 'work').write_text('changed contents')
        self.hub.backup()
        self.assertEqual(self.hub.status['backup']['errors'], [])
        key = next(key for key, path in self.hub.repositories().items() if path == self.source)
        current = self.hub.index[key]
        self.assertNotEqual(current['archive'], before[key]['archive'])
        self.assertTrue(Path(before[key]['archive']).exists(), 'Unconfirmed replacement cannot prune')
        self.hub.cloud_states[key] = {'state': 'uploaded', 'archive': current['archive'], 'checked_at': utc_now()}
        self.hub.retain_current(key, current)
        self.assertFalse(Path(before[key]['archive']).exists())
        for other_key, value in before.items():
            if other_key != key:
                self.assertTrue(Path(value['archive']).exists(), 'Retention cannot touch sibling workspaces')

    def test_first_backup_pending_needs_no_nonexistent_upload_receipt(self):
        self.apply()
        status = self.hub.public_status()
        row = status['repos'][0]
        self.assertIsNone(row['last_backup'])
        self.assertTrue(row['health']['fresh'])
        script = "const p=require('./web/repo-status.js'); const r=JSON.parse(require('fs').readFileSync(0,'utf8')); console.log(JSON.stringify(p.present(r)));"
        process = subprocess.run(['node', '-e', script], input=json.dumps(row), text=True,
                                 capture_output=True, check=True, cwd=Path(__file__).resolve().parents[1])
        display = json.loads(process.stdout)
        self.assertEqual(display['label'], 'First backup pending')
        self.assertFalse(display['ready'])
        problems = ProblemTracker()
        self.assertEqual(problems.update(status, 1000), [])
        self.assertEqual(problems.update(status, 3000), [], 'No nonexistent upload can stall')
        self.hub.backup()
        self.assertFalse(self.hub.public_status()['repos'][0]['health']['fresh'],
                         'An existing archive still requires a fresh cloud observation')

    def test_replaced_draft_source_is_rejected_before_probing_its_new_contents(self):
        draft = self.draft()
        draft['source'] = {'mode': 'manual', 'paths': [str(self.source)]}
        review = self.hub.setup.review(draft)
        self.source.rename(self.source.parent / 'Original')
        self.source.mkdir(); (self.source / 'work').write_text('unapproved replacement')
        with patch('setup_service.probe_source') as probe, self.assertRaises(FileExistsError):
            self.hub.setup.apply({'draft': draft, 'review': review['review'], 'backup_now': False})
        probe.assert_not_called()
        self.assertFalse((self.hub.data_dir / 'setup.json').exists())
