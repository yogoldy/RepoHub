"""Evidence about observed changes and displayed status; never changes backup policy."""
from collections import OrderedDict
import hashlib
import json
import math
from datetime import datetime
from pathlib import Path
import threading
import time
from diagnostics import diagnostic_ref

PHASES = {'background', 'stale', 'error', 'copying', 'changed', 'verifying', 'ready', 'uploading', 'pending', 'unknown'}
LABELS = {'Project files match', 'Status outdated', 'Needs attention', 'Backing up', 'Checking for changes',
          'Files changing', 'First backup pending', 'Files changed', 'Finder metadata changed', 'Git data changed',
          'Finder / Git data changed', 'Backup needs updating', 'Verifying', 'Backed up',
          'Uploading', 'Waiting for iCloud', 'Awaiting confirmation'}


# Fixed, shareable UI vocabulary. No repo names, paths or exception text enter it.
PRESENTATION_TEXT = {
    'ready': ('backed_up', 'Backed up', 'Your files are backed up.'),
    'background': ('backed_up', 'Files match', 'Your project files and Git match the backup.'),
    'finder': ('backed_up', 'Only Finder metadata changed', 'Only Finder metadata changed.'),
    'finder_pending': ('backup_pending', 'Only Finder metadata changed', 'Only Finder metadata changed.'),
    'git': ('backup_pending', 'Only Git data changed', 'Only Git data changed.'),
    'git_finder': ('backup_pending', 'Only Git and Finder metadata changed', 'Only Git and Finder metadata changed.'),
    'view_settings': ('backed_up', 'Only Finder view settings changed', 'Only Finder view settings changed.'),
    'metadata': ('backup_pending', 'Only file metadata changed', 'Only file metadata changed.'),
    'git_metadata': ('backup_pending', 'Only Git and file metadata changed', 'Only Git and file metadata changed.'),
    'unclassified': ('backup_pending', 'Changes need verification', 'RepoHub hasn’t established which files changed.'),
    'first': ('backup_pending', 'First backup pending', 'Your first backup is pending.'),
    'edits': ('backup_pending', 'Edits confirmed', 'RepoHub confirmed edits.'),
    'changed': ('backup_pending', 'Backup pending', 'RepoHub is waiting to back up this repo.'),
    'changing': ('working', 'Checking again', 'Files changed during the scan.'),
    'verifying': ('working', 'Scanning', 'RepoHub is scanning for changes…'),
    'copying': ('working', 'Creating backup', 'RepoHub is creating your backup…'),
    'uploading': ('working', 'Uploading', 'macOS is uploading your backup…'),
    'pending': ('upload_unconfirmed', 'Awaiting upload confirmation', 'macOS hasn’t confirmed the upload yet.'),
    'stale': ('status_unavailable', 'Current status unavailable', 'RepoHub can’t get current backup status.'),
    'stale_waiting': ('status_unavailable', 'Waiting for fresh checks', 'Waiting for fresh backup status.'),
    'error': ('failure', 'Needs attention — failure', 'Needs attention — failure.'),
    'unknown': ('upload_unconfirmed', 'Upload status unavailable', 'RepoHub can’t read the upload status.'),
}


def presentation_text(facts, phase, version='status-clarity-1'):
    code = phase
    if phase in {'uploading', 'pending'} and (not facts['archive_ref']
            or facts['cloud_archive_ref'] != facts['archive_ref']):
        code = 'unknown'
    if phase == 'changed':
        same_archive = facts['verification_archive_ref'] == facts['archive_ref']
        counts = facts['counts']
        confirmed = (facts['verification_state'] == 'different' and same_archive
                     and (counts['repo_files'] > 0 or counts['git_data'] > 0))
        code = 'first' if not facts['has_backup'] else 'edits' if confirmed else 'changed'
    elif phase == 'verifying' and facts['verification_state'] == 'changing':
        code = 'changing'
    if version == 'status-clarity-2':
        if phase == 'background':
            code = 'finder'
        elif (phase == 'changed' and facts['has_backup'] and facts['archive_ref']
              and facts['verification_state'] == 'different'
              and facts['verification_archive_ref'] == facts['archive_ref']
              and facts['counts_complete'] and facts['counts']['repo_files'] == 0):
            counts = facts['counts']
            if counts['git_data'] > 0:
                code = 'git_finder' if counts['finder_metadata'] > 0 else 'git'
            elif counts['finder_metadata'] > 0:
                code = 'finder_pending'
    if version in {'status-clarity-3', 'status-clarity-4', 'status-clarity-5', 'status-clarity-6', 'status-clarity-7'}:
        if phase == 'background':
            code = 'view_settings'
        elif phase == 'changed' and facts['has_backup']:
            counts = facts['counts']
            complete = (facts['counts_complete'] and facts['archive_ref']
                        and facts['verification_archive_ref'] == facts['archive_ref']
                        and facts['verification_state'] == 'different' and any(counts.values()))
            if not complete:
                code = 'unclassified'
            elif counts['repo_files'] == 0:
                code = ('git_metadata' if counts['finder_metadata'] else 'git') if counts['git_data'] else 'metadata'
    if phase == 'stale' and version == 'status-clarity-7':
        code = 'stale_waiting'
    category, label, headline = PRESENTATION_TEXT.get(code, PRESENTATION_TEXT['unknown'])
    return {'category': category, 'display_label': label, 'display_headline': headline}


TIMING_STATES = {'scheduled', 'due', 'busy', 'manual', 'unavailable', 'awaiting_edits', 'blocked', 'creating'}
TIMING_REASONS = {'periodic', 'edits', 'manual', 'power_unknown', 'awaiting_edits', 'blocked', 'checks_unavailable', 'active_backup'}
LOCATION_STATES = {'cloud_confirmed', 'local', 'none', 'unavailable'}
INCLUSION_STATES = {'none', 'confirmed_changes', 'git_data', 'metadata', 'git_metadata'}
TIMING_FIELDS = {'schedule_state', 'timing_reason', 'location_state', 'created_at', 'due_at', 'remaining_minutes', 'inclusion_state'}


def timing_receipt(facts, freshness='current'):
    """Expected secondary-line meaning from the immutable observed projection.

    Exact dates stay in memory for comparison only; emitted diagnostics use
    fixed codes and bounded relative minutes, never dates or arbitrary prose.
    """
    schedule = facts.get('schedule_evidence') or {}
    location = facts.get('backup_location') or {}
    result = {'schedule_state': schedule.get('state', 'unavailable'),
              'timing_reason': schedule.get('reason', 'power_unknown'),
              'location_state': location.get('state', 'unavailable'),
              'created_at': location.get('created_at'), 'due_at': schedule.get('due_at'),
              'remaining_minutes': None, 'inclusion_state': 'none'}
    seconds = schedule.get('due_in_seconds')
    if type(seconds) in (int, float) and math.isfinite(seconds) and 0 <= seconds <= 86400:
        result['remaining_minutes'] = math.ceil(seconds / 60)
    if facts['copying']:
        result.update(schedule_state='creating', timing_reason='active_backup', due_at=None, remaining_minutes=None)
    if not facts['fresh']:
        result.update(schedule_state='unavailable', timing_reason='checks_unavailable', due_at=None, remaining_minutes=None)
    if freshness != 'current':
        result.update(schedule_state='unavailable', timing_reason='checks_unavailable', due_at=None,
                      remaining_minutes=None, location_state='unavailable', created_at=None)
    counts = facts['counts']
    confirmed = (freshness == 'current' and facts['fresh'] and not facts['has_error'] and facts['needs_backup']
                 and facts['cloud_state'] != 'error'
                 and facts['has_backup'] and facts['archive_ref'] and facts['counts_complete']
                 and facts['verification_state'] == 'different'
                 and facts['verification_archive_ref'] == facts['archive_ref'])
    if confirmed and not facts['copying']:
        if counts['repo_files']:
            result['inclusion_state'] = 'confirmed_changes'
        elif counts['git_data']:
            result['inclusion_state'] = 'git_metadata' if counts['finder_metadata'] else 'git_data'
        elif counts['finder_metadata']:
            result['inclusion_state'] = 'metadata'
    return result


def validate_timing(row):
    if not isinstance(row, dict) or set(row) != TIMING_FIELDS:
        raise ValueError('Invalid timing receipt fields')
    for field, allowed in [('schedule_state', TIMING_STATES), ('timing_reason', TIMING_REASONS),
                           ('location_state', LOCATION_STATES), ('inclusion_state', INCLUSION_STATES)]:
        if not isinstance(row[field], str) or row[field] not in allowed:
            raise ValueError('Invalid timing code')
    minutes = row['remaining_minutes']
    if minutes is not None and (type(minutes) is not int or not 0 <= minutes <= 1440):
        raise ValueError('Invalid relative timing')
    for field in ('created_at', 'due_at'):
        value = row[field]
        if value is not None:
            if not isinstance(value, str) or len(value) > 64:
                raise ValueError('Invalid timing date')
            try:
                if datetime.fromisoformat(value).tzinfo is None:
                    raise ValueError('Missing timing timezone')
            except ValueError:
                raise ValueError('Invalid timing date') from None



def compact_timing_receipt(timing):
    """Meaning of a card's short line, independently derived from scheduler evidence."""
    state = timing['schedule_state']
    if state in {'scheduled', 'due'}:
        kind = 'backup' if timing['inclusion_state'] != 'none' else 'check'
        due_at = timing['due_at'] if state == 'scheduled' else None
        if state == 'scheduled' and due_at is None:
            return {'kind': 'unavailable', 'due_at': None}
        return {'kind': kind, 'due_at': due_at}
    return {'kind': state if state in TIMING_STATES else 'unavailable', 'due_at': None}


def validate_card_timing(row, selected):
    card = row['card_timing']
    kinds = (TIMING_STATES - {'scheduled', 'due'}) | {'check', 'backup'}
    if (not isinstance(card, dict) or set(card) != {'kind', 'due_at', 'text_matches'}
            or not isinstance(card['kind'], str) or card['kind'] not in kinds
            or type(card['text_matches']) is not bool):
        raise ValueError('Invalid card timing observation')
    validate_timing({**row['timing'], 'due_at': card['due_at']})
    if row['repo_id'] == selected:
        detail = row['detail_timing']
        if (not isinstance(detail, dict) or set(detail) != {'receipt', 'text_matches'}
                or type(detail['text_matches']) is not bool):
            raise ValueError('Invalid expanded timing observation')
        validate_timing(detail['receipt'])


def repo_facts(row):
    backup, verification, cloud = row.get('last_backup') or {}, row.get('verification') or {}, row.get('cloud') or {}
    counts = verification.get('changes', {}).get('counts', {})
    counts = {kind: counts.get(kind, 0) for kind in ('finder_metadata', 'git_data', 'repo_files')}
    return {'repo_ref': diagnostic_ref(row['id']), 'archive_ref': diagnostic_ref(backup.get('archive')), 'run_id': backup.get('run_id'),
            'source_signature': row.get('signature'), 'backup_signature': backup.get('signature'),
            'content_signature': verification.get('content_signature'),
            'archive_content_signature': verification.get('archive_content_signature'),
            'verification_state': verification.get('state'),
            'needs_backup': row.get('needs_backup'),
            'ignored_finder_only': verification.get('ignored_finder_only') is True,
            'backup_required': verification.get('backup_required'), 'edit_signature': row.get('edit_signature'), 'metadata_changed': row.get('signature') != backup.get('signature'),
            'counts': counts}


def change_reason(row, facts):
    state, counts = facts['verification_state'], facts['counts']
    if row.get('error'):
        return 'scan_error'
    if state == 'changing':
        return 'source_changed_during_verification'
    if state == 'error':
        return 'verification_error'
    if not row.get('last_backup'):
        return 'first_backup_pending'
    if state == 'checking':
        return 'awaiting_hash_check'
    if state == 'matched' and not facts['needs_backup']:
        return 'timestamp_only_match' if facts['metadata_changed'] else 'contents_match'
    if state == 'different':
        if facts['ignored_finder_only']:
            return 'finder_metadata_ignored'
        if counts['repo_files']:
            return 'repo_files_differ'
        if counts['finder_metadata'] and not counts['git_data']:
            return 'finder_metadata_only'
        if counts['git_data'] and not counts['finder_metadata']:
            return 'git_data_only'
        if counts['finder_metadata'] or counts['git_data']:
            return 'finder_and_git_data'
        return 'content_difference_unclassified'
    if state == 'matched' and row.get('linked_pending'):
        return 'included_folder_changed'
    return 'backup_pending_unclassified'


def icon_reason(rendered, facts, version=None):
    """Explain the reported presentation; inputs remain recorded independently."""
    # This checks the logged inputs independently of the submitted icon. A claimed
    # green icon never becomes proof of a verified/uploaded archive.
    same_verification = facts['verification_archive_ref'] == facts['archive_ref']
    same_cloud = facts['cloud_archive_ref'] == facts['archive_ref']
    if facts['fresh'] is not True:
        expected, reason = 'stale', 'checks_not_fresh'
    elif facts['has_error'] or facts['cloud_state'] == 'error':
        expected, reason = 'error', 'observed_error'
    elif facts['verification_state'] == 'changing':
        expected, reason = 'verifying', 'source_changed_during_verification'
    elif facts['copying']:
        expected, reason = 'copying', 'active_repo_backup'
    elif facts['needs_backup']:
        if facts['has_backup'] and facts['verification_state'] == 'checking':
            expected, reason = 'verifying', 'awaiting_hash_verification'
        else:
            expected, reason = 'changed', facts['change_reason']
    elif (facts['needs_backup'] is False and facts['ignored_finder_only'] and facts['backup_required'] is False
          and facts['has_backup'] and facts['backup_hash_ref'] and same_verification
          and facts['verification_state'] == 'different'):
        expected, reason = cloud_icon(facts, same_cloud, finder=True)
        if version in {'status-clarity-5', 'status-clarity-6', 'status-clarity-7'} and expected == 'background':
            expected = 'ready'
    elif facts['verification_state'] != 'matched' or not same_verification:
        expected, reason = 'verifying', 'awaiting_hash_verification'
    else:
        expected, reason = cloud_icon(facts, same_cloud)
    if rendered['phase'] != expected or rendered['ready'] != (expected == 'ready'):
        return 'presentation_inputs_disagree'
    return reason


def cloud_icon(facts, same_cloud, finder=False):
    if facts['cloud_state'] == 'uploaded' and same_cloud and facts['archive_ref'] and facts['backup_hash_ref']:
        return ('background', 'finder_only_project_match') if finder else ('ready', 'fresh_hashes_and_upload_confirmed')
    if facts['cloud_state'] == 'uploading':
        return 'uploading', 'macos_uploading'
    if facts['cloud_state'] == 'pending':
        return 'pending', 'macos_upload_pending'
    return 'unknown', 'upload_not_confirmed'


def safe_samples(row):
    result = []
    for item in row.get('verification', {}).get('changes', {}).get('examples', [])[:8]:
        relative = item['path']
        name = Path(relative).name
        known = ('finder_store' if name == '.DS_Store' else 'appledouble' if name.startswith('._')
                 else 'git_index' if relative == '.git/index' else 'git_data' if '.git' in Path(relative).parts
                 else 'repo_file')
        result.append({'path_ref': diagnostic_ref(relative), 'category': item['category'],
                       'change': item['change'], 'known_file': known})
    return result


BASELINE_SECONDS = 3600  # Unchanged facts are written again this often, so any part of the log can be read alone.
COUNTDOWN_FIELDS = {'scan_id', 'verification_checked_at', 'schedule_evidence', 'backup_location'}


def lasting_facts(facts):
    """The facts that say something new when they change; times that only advance do not."""
    schedule = facts.get('schedule_evidence') or {}
    return {**{key: value for key, value in facts.items() if key not in COUNTDOWN_FIELDS},
            'schedule': [schedule.get('state'), schedule.get('reason')],
            'location': (facts.get('backup_location') or {}).get('state')}


class ChangeEvidence:
    def __init__(self, log, monotonic=time.monotonic):
        self.log = log
        self.monotonic = monotonic
        self.baseline_at = None
        self.logged_facts = {}
        self.logged_menu_bar = None
        self.lock = threading.RLock()
        self.last_repo = {}
        self.snapshots = OrderedDict()
        self.menu_contexts = {}
        self.clients = OrderedDict()
        self.displays = {}

    def repo_checked(self, row, scan_id, duration_ms, cached):
        facts = repo_facts(row)
        reason = change_reason(row, facts)
        details = {**facts, 'reason': reason, 'verification_checked_at': row.get('verification', {}).get('checked_at'),
                   'samples': safe_samples(row)}
        key = row['id']
        with self.lock:
            previous = self.last_repo.get(key)
            if previous != details:
                recorded = self.log.emit('repo_checked', scan_id=scan_id, duration_ms=duration_ms, cached=cached,
                              files=row.get('files'), bytes=row.get('bytes'),
                              previous_signature=previous.get('source_signature') if previous else None, **details)
                if recorded:
                    self.last_repo[key] = details

    def observe_status(self, status):
        projection = {}
        backup = status.get('backup', {})
        for row in status['repos']:
            verification, cloud = row.get('verification', {}), row.get('cloud', {})
            copying = bool(backup.get('running') and (backup.get('current_repo_id') == row['id']
                           if 'current_repo_id' in backup else backup.get('current_repo') == row['name']))
            raw_counts = verification.get('changes', {}).get('counts', {})
            counts_complete = all(type(raw_counts.get(kind)) is int and raw_counts[kind] >= 0
                                  for kind in ('finder_metadata', 'git_data', 'repo_files'))
            schedule_evidence = json.loads(json.dumps(row.get('schedule_evidence', {})))
            schedule_evidence.pop('observed_at', None)
            seconds = schedule_evidence.get('due_in_seconds')
            if type(seconds) in (int, float) and math.isfinite(seconds) and 0 <= seconds <= 86400:
                # Receipts display whole remaining minutes; sub-minute polling is not new evidence.
                schedule_evidence['due_in_seconds'] = math.ceil(seconds / 60) * 60
            projection[row['id']] = {**repo_facts(row), 'counts_complete': counts_complete,
                'change_reason': change_reason(row, repo_facts(row)),
                'active_run_id': backup.get('run_id') if copying else None,
                'verification_archive_ref': diagnostic_ref(verification.get('archive')),
                'verification_signature': verification.get('signature'),
                'verification_checked_at': verification.get('checked_at'),
                'backup_hash_ref': diagnostic_ref((row.get('last_backup') or {}).get('sha256')),
                'has_backup': row.get('last_backup') is not None,
                'fresh': row.get('health', {}).get('fresh'),
                'scan_id': row.get('scan_id', status.get('scan_id')),
                'cloud_state': cloud.get('state'), 'cloud_archive_ref': diagnostic_ref(cloud.get('archive')),
                'percent': cloud.get('percent'), 'has_error': bool(row.get('error') or verification.get('error') or any(
                    (error.get('repo_id') == row['id'] if 'repo_id' in error else error.get('repo') == row['name'])
                    and error.get('error') for error in backup.get('errors', []))),
                'copying': copying,
                'schedule_evidence': schedule_evidence,
                'backup_location': json.loads(json.dumps(row.get('backup_location', {})))}
        menu_context = {'running': bool(backup.get('running')),
                        'has_errors': bool(backup.get('errors')),
                        'data_error': status.get('data_cloud', {}).get('state') == 'error'}
        identity = hashlib.sha256(json.dumps([projection, menu_context], sort_keys=True,
                                           separators=(',', ':')).encode()).hexdigest()[:24]
        with self.lock:
            if identity not in self.snapshots:
                self.snapshots[identity] = projection
                self.menu_contexts[identity] = menu_context
                self.start_baseline()
                lasting = {key: lasting_facts(facts) for key, facts in projection.items()}
                changed = [facts for key, facts in projection.items() if self.logged_facts.get(key) != lasting[key]]
                if changed or lasting.keys() != self.logged_facts.keys():
                    self.log.emit('status_snapshot', observation_id=identity, scan_id=status.get('scan_id'), repo_count=len(projection))
                self.logged_facts = lasting
                for facts in changed:
                    self.log.emit('status_repo', observation_id=identity, scan_id=facts.get('scan_id'),
                                  repo_ref=facts['repo_ref'], archive_ref=facts['archive_ref'], run_id=facts['active_run_id'] or facts['run_id'],
                                  reason=facts['change_reason'],
                                  verification_archive_ref=facts['verification_archive_ref'], cloud_archive_ref=facts['cloud_archive_ref'], copying=facts['copying'],
                                  source_signature=facts['source_signature'], backup_signature=facts['backup_signature'],
                                  verification_state=facts['verification_state'], needs_backup=facts['needs_backup'],
                                  counts=facts['counts'], fresh=facts['fresh'], mode=facts['cloud_state'],
                                  has_error=facts['has_error'], has_backup=facts['has_backup'], backup_hash_ref=facts['backup_hash_ref'],
                                  ignored_finder_only=facts['ignored_finder_only'], backup_required=facts['backup_required'], edit_signature=facts['edit_signature'])
                while len(self.snapshots) > 16:
                    old, _ = self.snapshots.popitem(last=False)
                    self.displays.pop(old, None)
                    self.menu_contexts.pop(old, None)
            self.last_repo = {key: value for key, value in self.last_repo.items() if key in projection}
        return identity

    def start_baseline(self):
        """Forget what was logged once an hour, so everything is recorded again. Call with self.lock held."""
        now = self.monotonic()
        if self.baseline_at is None or now - self.baseline_at >= BASELINE_SECONDS:
            self.baseline_at = now
            self.logged_facts, self.logged_menu_bar = {}, None
            self.clients.clear()

    def menu_bar_presentation(self, payload):
        """Check the native aggregate against the existing diagnostic status oracle."""
        import re
        if (not isinstance(payload, dict) or set(payload) != {
                'observation_id', 'policy_version', 'mode', 'count', 'title'}
                or not isinstance(payload.get('policy_version'), str)
                or payload.get('policy_version') not in {'status-clarity-6', 'status-clarity-7'}
                or not isinstance(payload.get('observation_id'), str)
                or not re.fullmatch(r'[0-9a-f]{24}', payload['observation_id'])
                or not isinstance(payload.get('mode'), str)
                or payload['mode'] not in {'pending', 'edits', 'none'}
                or type(payload.get('count')) is not int or not 0 <= payload['count'] <= 4096
                or not isinstance(payload.get('title'), str)
                or not re.fullmatch(r'(?: [1-9][0-9]{0,3}| [!↻↑])?', payload['title'])):
            raise ValueError('Invalid menu bar observation')
        with self.lock:
            snapshot = self.snapshots.get(payload['observation_id'])
            if snapshot is None:
                raise FileExistsError('Observed status expired; request fresh status')
            context = self.menu_contexts[payload['observation_id']]
            states = []
            for facts in snapshot.values():
                phase = next(phase for phase in sorted(PHASES) if icon_reason(
                    {'phase': phase, 'ready': phase == 'ready'}, facts,
                    payload['policy_version']) != 'presentation_inputs_disagree')
                states.append({'phase': phase, **presentation_text(
                    facts, phase, payload['policy_version'])})
            selected = [row for row in states if row['category'] == 'backup_pending']
            if payload['mode'] == 'edits':
                labels = {PRESENTATION_TEXT[key][1] for key in ('edits', 'git', 'git_metadata', 'metadata')}
                selected = [row for row in selected if row['display_label'] in labels]
            count = 0 if payload['mode'] == 'none' else len(selected)
            title = f' {count}' if count else ''
            if (context['has_errors'] or context['data_error']
                    or any(row['category'] in {'failure', 'status_unavailable'} for row in states)):
                title = ' !'
            elif context['running'] or any(row['phase'] in {'copying', 'verifying'} for row in states):
                title = ' ↻'
            elif not count and any(row['phase'] == 'uploading'
                                   or row['category'] == 'upload_unconfirmed' for row in states):
                title = ' ↑'
            matches = payload['count'] == count and payload['title'] == title
            symbol = {' !': 'attention', ' ↻': 'activity', ' ↑': 'upload', '': 'none'}.get(
                payload['title'], 'count')
            shown = (payload['policy_version'], payload['mode'], payload['count'], symbol, matches)
            if shown != self.logged_menu_bar:
                self.logged_menu_bar = shown
                self.log.emit('menu_bar_presented', observation_id=payload['observation_id'],
                              policy_version=payload['policy_version'], native=True,
                              menu_count_mode=payload['mode'], menu_count=payload['count'],
                              menu_symbol=symbol, result='complete' if matches else 'failed')
            if not matches:
                self.log.emit('menu_bar_disagreement', severity='warning',
                              observation_id=payload['observation_id'], result='failed',
                              reason='presentation_inputs_disagree')
            return {'recorded': True}

    def presentation(self, payload):
        import re
        if not isinstance(payload, dict) or set(payload) not in ({'surface', 'native', 'client_id', 'observation_id', 'policy_version', 'rows'}, {'surface', 'native', 'client_id', 'observation_id', 'policy_version', 'rows', 'client_freshness'}, {'surface', 'native', 'client_id', 'observation_id', 'policy_version', 'rows', 'client_freshness', 'selected_repo_id'}):
            raise ValueError('Invalid presentation diagnostic fields')
        if (not isinstance(payload['surface'], str) or payload['surface'] not in {'menu', 'app'} or type(payload['native']) is not bool
                or not isinstance(payload['client_id'], str) or not re.fullmatch(r'[0-9a-f]{24}', payload['client_id'])
                or not isinstance(payload['observation_id'], str) or not re.fullmatch(r'[0-9a-f]{24}', payload['observation_id'])
                or not isinstance(payload['policy_version'], str)
                or payload['policy_version'] not in {'change-evidence-2', 'status-clarity-1', 'status-clarity-2', 'status-clarity-3', 'status-clarity-4', 'status-clarity-5', 'status-clarity-6', 'status-clarity-7'}
                or not isinstance(payload['rows'], list) or len(payload['rows']) > 4096):
            raise ValueError('Invalid presentation diagnostic values')
        freshness = payload.get('client_freshness', 'current')
        if not isinstance(freshness, str) or freshness not in {'current','request_failed','response_timeout','cache_expired'}:
            raise ValueError('Invalid client freshness')
        with self.lock:
            snapshot = self.snapshots.get(payload['observation_id'])
            if snapshot is None:
                raise FileExistsError('Observed status expired; request fresh status')
            rows = payload['rows']
            timing_frame = payload['policy_version'] in {'status-clarity-4', 'status-clarity-5', 'status-clarity-6', 'status-clarity-7'} and payload['surface'] == 'menu'
            compact_frame = payload['policy_version'] in {'status-clarity-6', 'status-clarity-7'} and payload['surface'] == 'menu'
            selected = payload.get('selected_repo_id')
            if compact_frame and 'selected_repo_id' not in payload:
                raise ValueError('Missing expansion selection')
            if timing_frame and (not isinstance(selected, str) or selected not in snapshot):
                if selected is not None or (snapshot and not compact_frame):
                    raise ValueError('Invalid selected timing repo')
            if not timing_frame and 'selected_repo_id' in payload:
                raise ValueError('Unexpected timing selection')
            modern = payload['policy_version'] in {'status-clarity-1', 'status-clarity-2', 'status-clarity-3', 'status-clarity-4', 'status-clarity-5', 'status-clarity-6', 'status-clarity-7'}
            stale_label = (presentation_text({}, 'stale', payload['policy_version'])['display_label']
                           if modern else 'Status outdated')
            row_fields = {'repo_id', 'phase', 'display_label', 'ready'}
            if modern:
                row_fields |= {'category', 'display_headline'}
            labels = LABELS | {value[1] for value in PRESENTATION_TEXT.values()}
            for row in rows:
                expected_fields = set(row_fields)
                if compact_frame:
                    expected_fields |= {'timing', 'card_timing'}
                    if isinstance(row, dict) and row.get('repo_id') == selected:
                        expected_fields.add('detail_timing')
                elif timing_frame and isinstance(row, dict) and row.get('repo_id') == selected:
                    expected_fields.add('timing')
                if (not isinstance(row, dict) or set(row) != expected_fields
                        or not isinstance(row['repo_id'], str) or row['repo_id'] not in snapshot
                        or not isinstance(row['phase'], str) or row['phase'] not in PHASES
                        or not isinstance(row['display_label'], str) or row['display_label'] not in labels or type(row['ready']) is not bool):
                    raise ValueError('Invalid rendered diagnostic row')
                if modern and (not isinstance(row['category'], str)
                               or row['category'] not in {value[0] for value in PRESENTATION_TEXT.values()}
                               or not isinstance(row['display_headline'], str)
                               or row['display_headline'] not in {value[2] for value in PRESENTATION_TEXT.values()}):
                    raise ValueError('Invalid presentation text')
                if 'timing' in row:
                    validate_timing(row['timing'])
                if compact_frame:
                    validate_card_timing(row, selected)
            expected_repos = set(snapshot)
            if len(rows) != len(expected_repos) or {row['repo_id'] for row in rows} != expected_repos:
                raise ValueError('Presentation must describe the visible observed repo list')
            client, observation = payload['client_id'], payload['observation_id']
            frame_fields = {'view_scope': 'expanded' if selected else 'overview'} if compact_frame else {}
            frame = (payload['surface'], payload['native'], payload['policy_version'], freshness,
                     frame_fields.get('view_scope'), len(rows))
            known_frame, previous, recorded = self.clients.pop(client, (None, {}, {}))
            if frame != known_frame:
                self.log.emit('ui_frame', **frame_fields, client_id=client, observation_id=observation,
                              surface=payload['surface'], native=payload['native'], policy_version=payload['policy_version'], client_freshness=freshness, repo_count=len(rows))
            current, meanings = {}, {}
            displays = self.displays.setdefault(observation, {})
            for row in rows:
                key = row['repo_id']
                signature = (observation, freshness, payload['policy_version'], row['phase'], row['display_label'], row['ready'], row.get('category'), row.get('display_headline'), json.dumps({field: row.get(field) for field in ('timing', 'card_timing', 'detail_timing')}, sort_keys=True))
                current[key] = signature
                repo_ref = snapshot[key]['repo_ref']
                # Every new observation is still checked. Only a new answer, or a wrong one, is written.
                meanings[key] = (freshness, payload['policy_version'], row['phase'], row['display_label'], row['ready'],
                                 row.get('category'), row.get('display_headline'), key == selected,
                                 (row.get('timing') or {}).get('schedule_state'), (row.get('timing') or {}).get('timing_reason'),
                                 (row.get('timing') or {}).get('location_state'), (row.get('timing') or {}).get('inclusion_state'),
                                 lasting_facts(snapshot[key]))
                new_answer = recorded.get(key) != meanings[key]
                if previous.get(key) != signature:
                    reason = (icon_reason(row, snapshot[key], payload['policy_version']) if freshness == 'current' else
                              ('client_' + freshness if row['phase'] == 'stale' and row['ready'] is False and row['display_label'] == stale_label else 'presentation_inputs_disagree'))
                    if modern:
                        expected = presentation_text(snapshot[key], row['phase'], payload['policy_version'])
                        if any(row[field] != value for field, value in expected.items()):
                            reason = 'presentation_inputs_disagree'
                    text_fields = ({field: row[field] for field in ('category', 'display_headline')}
                                   if modern else {})
                    if reason == 'presentation_inputs_disagree':
                        self.log.emit('presentation_input_disagreement', severity='warning', repo_ref=repo_ref,
                                      observation_id=observation, surface=payload['surface'], native=payload['native'],
                                      phase=row['phase'], display_label=row['display_label'], reason=reason)
                    if reason == 'presentation_inputs_disagree':
                        meanings[key] = None  # A recovery from a wrong display is news as well.
                    if new_answer or reason == 'presentation_inputs_disagree':
                        self.log.emit('ui_presented', repo_ref=repo_ref, client_id=client, observation_id=observation,
                                      surface=payload['surface'], native=payload['native'], policy_version=payload['policy_version'],
                                      client_freshness=freshness, **text_fields, phase=row['phase'], display_label=row['display_label'], result='ready' if row['ready'] else 'not_ready',
                                      run_id=snapshot[key]['active_run_id'] or snapshot[key]['run_id'], archive_ref=snapshot[key]['archive_ref'],
                                      reason=reason)
                if 'timing' in row and previous.get(key) != signature:
                    expected_timing = timing_receipt(snapshot[key], freshness)
                    receipts = {'card' if compact_frame else 'detail': row['timing']}
                    if compact_frame and key == selected:
                        receipts['detail'] = row['detail_timing']['receipt']
                    results = {}
                    for timing_surface, receipt in receipts.items():
                        timing_good = receipt == expected_timing
                        if compact_frame and timing_surface == 'card':
                            compact = compact_timing_receipt(expected_timing)
                            timing_good = timing_good and row['card_timing'] == {
                                **compact, 'text_matches': True}
                        elif compact_frame:
                            timing_good = timing_good and row['detail_timing']['text_matches']
                        results[timing_surface] = timing_good
                    if not all(results.values()):
                        meanings[key] = None
                    for timing_surface, timing_good in results.items():
                        if not new_answer and all(results.values()):
                            break
                        safe_fields = {field: receipts[timing_surface][field] for field in
                                       ('schedule_state', 'timing_reason', 'location_state',
                                        'remaining_minutes', 'inclusion_state')}
                        self.log.emit('ui_timing', repo_ref=repo_ref, observation_id=observation,
                                      client_id=client, surface=payload['surface'], native=payload['native'],
                                      timing_surface=timing_surface, policy_version=payload['policy_version'],
                                      client_freshness=freshness,
                                      result='complete' if timing_good else 'failed', **safe_fields)
                        if not timing_good:
                            self.log.emit('timing_disagreement', severity='warning', repo_ref=repo_ref,
                                          observation_id=observation, timing_surface=timing_surface,
                                          result='failed', **safe_fields)
                peers = displays.setdefault(key, {})
                view = (payload['surface'], payload['native'], freshness, payload['policy_version'])
                rendered = (row['phase'], row['display_label'], row['ready'], row.get('category'), row.get('display_headline'))
                for peer, peer_value in peers.items():
                    if peer != view and peer[2:] == view[2:] and peer_value != rendered and previous.get(key) != signature:
                        self.log.emit('presentation_disagreement', severity='warning', repo_ref=repo_ref,
                                      observation_id=observation, client_id=client, surface=payload['surface'], native=payload['native'],
                                      phase=row['phase'], display_label=row['display_label'], result='views_differ')
                peers[view] = rendered
            self.clients[client] = (frame, current, meanings)
            while len(self.clients) > 32:
                self.clients.popitem(last=False)
        return {'recorded': True}
