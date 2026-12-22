/* What backups could leave out because a project can build it again, and the choice for each folder. */
(function(root) {
  const known = new Map();  // The latest answer for each folder.
  let revision = '', error = '', open = false, saving = false, measuring = false, timer = null, waiting = null;

  function describe(row) {
    if (!row || !row.items) return 'Measuring…';
    if (!row.items.length) return 'Nothing to leave out';
    const names = [...new Set(row.items.map(item => item.path.split('/').at(-1)))];
    return names.join(', ') + ' · ' + bytes(row.total.bytes);
  }
  const switchMarkup = (row, name) => `<button type="button" class="choice-switch" data-skip="${escape(row.repo_id)}"
    aria-pressed="${row.skip}" aria-label="Leave rebuildable files of ${escape(name)} out" ${saving ? 'disabled' : ''}>
    <span class="switch-track"><span></span></span></button>`;
  const rowMarkup = (row, title) => `<div class="settings-row"><span><strong>${escape(title)}</strong>
    <small>${escape(describe(row))}</small></span>${switchMarkup(row, row.name)}</div>`;

  /** The row in one folder's details. Nothing is shown when there is nothing to choose. */
  function detail(repoId) {
    const row = known.get(repoId);
    return row && (row.skip || row.items?.length) ? rowMarkup(row, 'Leave out rebuildable files') : '';
  }

  function page() {
    const rows = [...known.values()].filter(row => row.skip || row.items?.length);
    const total = rows.reduce((sum, row) => sum + (row.total?.bytes || 0), 0);
    return {rows: rows.map(row => rowMarkup(row, row.name)).join(''), all: rows.some(row => !row.skip),
      label: rows.length ? 'Leave out of backups · ' + bytes(total) + (measuring ? ' so far' : '')
        : measuring ? 'Measuring your folders…' : 'Nothing to leave out'};
  }

  function render() {
    if (open) {
      const shown = page();
      if ($('#skipping-list').innerHTML !== shown.rows) $('#skipping-list').innerHTML = shown.rows;
      $('#skipping-label').textContent = shown.label;
      $('#skipping-all').hidden = !shown.all;
      $('#skipping-all').disabled = saving || measuring;
      $('#skipping-error').textContent = error;
    }
    if (menuState) renderDetail();
  }

  function apply(value) {
    revision = value.revision;
    for (const row of value.folders) known.set(row.repo_id, row);
  }

  async function measure(repoId = null) {
    clearTimeout(timer);
    waiting = repoId;
    try {
      const value = await api('/api/skipping' + (repoId ? '/' + encodeURIComponent(repoId) : ''));
      if (waiting !== repoId) return;
      apply(value);
      measuring = value.measuring;
      if (measuring) timer = setTimeout(() => void measure(repoId), 1000);
    } catch (failure) {
      measuring = false;
      error = failure.message;
    }
    render();
  }

  async function choose(choices) {
    if (saving) return;
    saving = true;
    error = '';
    render();
    try {
      sessionToken = (await api('/api/session')).token;
      revision = (await api('/api/skipping', {choices, revision})).revision;
      for (const [id, skip] of Object.entries(choices)) known.get(id).skip = skip;
    } catch (failure) {
      error = failure.message;
      if (!open) $('#notice').textContent = error;
    } finally {
      saving = false;
      render();
    }
  }

  function pressed(event) {
    const id = event.target.closest?.('[data-skip]')?.dataset.skip;
    if (id) void choose({[id]: !known.get(id).skip});
  }
  $('#skipping-list').onclick = pressed;
  $('#technical-panel').addEventListener('click', pressed);
  $('#skipping-all').onclick = () => {
    const left = [...known.values()].filter(row => !row.skip && row.items?.length);
    void choose(Object.fromEntries(left.map(row => [row.repo_id, true])));
  };
  root.RepoHubRebuildable = {
    detail, measure, describe,
    open: () => { open = true; measuring = true; error = ''; known.clear(); render(); return measure(); },
    leave: () => { open = false; clearTimeout(timer); return true; },
  };
})(window);
