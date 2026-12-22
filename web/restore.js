/* Bring a saved backup back into a new folder. A request names a backup, never a path. */
(function(root) {
  const stages = {downloading: 'Downloading from iCloud', checking: 'Checking the backup',
    unpacking: 'Unpacking', comparing: 'Comparing every file'};
  const kinds = {linked_folder: 'Linked folder', checkout: 'Linked checkout', kept_item: 'Removed item'};
  let report = null, repoId = null, error = '', busy = false, generation = 0, timer = null;

  const files = count => count.toLocaleString() + (count === 1 ? ' file' : ' files');
  const row = (name, detail, right, extra = '') => `<div class="settings-row"${extra}><span><strong>${escape(name)}</strong>
    <small>${escape(detail)}</small></span><span class="row-buttons">${right}</span></div>`;
  const button = (action, label, attributes = '') =>
    `<button type="button" data-action="${action}" ${attributes}>${label}</button>`;

  /** The restore that runs now, or how the latest one ended. */
  function currentMarkup(current) {
    if (!current) return '';
    if (current.state === 'running') {
      const percent = Number.isFinite(current.percent) ? current.percent : null;
      return row('Restoring ' + current.name, stages[current.stage] + (percent === null ? '' : ' · ' + percent + '%'),
        button('cancel', 'Cancel')) + `<progress max="100" ${percent === null ? '' : `value="${percent}"`}
        aria-label="Restore progress"></progress>`;
    }
    if (current.state === 'cancelled') return row(current.name, 'Cancelled · Nothing was kept', '');
    if (current.state === 'failed') return row(current.name + ' was not restored', current.error, '', ' data-problem="true"');
    let markup = row(current.name + ' restored',
      [files(current.files) + ' compared', 'In ' + current.inside,
        current.different_times ? files(current.different_times) + ' with another date' : '',
        current.simplified_permissions ? files(current.simplified_permissions) + ' without special permissions' : '']
        .filter(Boolean).join(' · '), button('show', 'Show in Finder'));
    const missing = current.left_out || [];
    if (missing.length) {
      markup += row('Rebuild what the backup left out', missing.map(item => item.path).join(', ') + ' · '
        + [...new Set(missing.map(item => item.rebuild))].join(' · '), '');
    }
    if (current.linked_git) markup += row('Don\u2019t run Git in this copy', 'Its .git file points at the original repo', '');
    return markup;
  }

  function backupMarkup(item, index, running) {
    const detail = [kinds[item.kind], when(item.completed_at), bytes(item.archive_bytes),
      item.left_out.length ? 'Without rebuildable files' : ''].filter(Boolean).join(' · ');
    const disabled = `data-index="${index}" ${running ? 'disabled' : ''} aria-label=`;
    return row(item.name, detail, (item.original_free ? button('original', 'Put back', disabled + `"Put ${escape(item.name)} back"`) : '')
      + button('new', 'Restore', disabled + `"Restore ${escape(item.name)} into a new folder"`));
  }

  function practiceLine(practice) {
    const waiting = {power: 'waiting for the power adapter', space: 'waiting for free space',
      backup: 'waiting for backups to finish', retry: 'will try again'}[practice?.waiting];
    const last = practice?.last;
    if (!last) return waiting ? 'Practice restore: ' + waiting : '';
    return 'Last practice restore: ' + new Date(last.at).toLocaleDateString(undefined, {month: 'short', day: 'numeric'})
      + ', ' + last.result + (last.from_icloud ? ' from iCloud' : '') + (waiting ? ' · Next one ' + waiting : '');
  }

  function markup(value) {
    const running = value.current?.state === 'running';
    return {current: currentMarkup(value.current),
      list: value.backups.map((item, index) => backupMarkup(item, index, running)).join(''),
      practice: practiceLine(value.practice)};
  }

  function render() {
    const shown = report ? markup(report) : {current: '', list: '', practice: ''};
    for (const [id, html] of [['restore-current', shown.current], ['restore-list', shown.list]]) {
      if ($('#' + id).innerHTML !== html) $('#' + id).innerHTML = html;
    }
    $('#restore-label').textContent = !report ? 'Reading your backups…' : report.backups.length
      ? 'Restore into a new folder' : 'No backups yet';
    $('#restore-practice').textContent = shown.practice;
    $('#restore-error').textContent = error;
  }

  async function refresh() {
    const current = generation;
    clearTimeout(timer);
    try {
      const value = await api('/api/restore' + (repoId ? '/' + encodeURIComponent(repoId) : ''));
      if (current !== generation) return;
      report = value;
    } catch (failure) {
      if (current !== generation) return;
      error = failure.message;
    }
    render();
    if (report?.current?.state === 'running') timer = setTimeout(refresh, 1000);
  }

  async function open(id) {
    generation++;
    repoId = id;
    report = null;
    error = '';
    render();
    await refresh();
  }

  function leave() {
    generation++;
    clearTimeout(timer);
    return true;
  }

  async function send(path, payload) {
    if (busy) return;
    busy = true;
    error = '';
    try {
      sessionToken = (await api('/api/session')).token;
      await api(path, payload);
    } catch (failure) {
      error = failure.message;
    } finally {
      busy = false;
      await refresh();
    }
  }

  $('#restore-page').onclick = event => {
    const pressed = event.target.closest('button');
    const action = pressed?.dataset.action;
    if (action === 'show') root.webkit?.messageHandlers?.repoHub
      ? root.webkit.messageHandlers.repoHub.postMessage({action: 'showRestored', restore_id: report.current.id})
      : nativeAction('showRestored');
    else if (action === 'cancel') void send('/api/restore/cancel', {id: report.current.id});
    else if (action) {
      const item = report.backups[Number(pressed.dataset.index)];
      void send('/api/restore/start', {repo_id: item.repo_id, part: item.part, backup: item.backup, place: action});
    }
  };
  root.RepoHubRestore = {open, leave, markup, practiceLine};
})(window);
