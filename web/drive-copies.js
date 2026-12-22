/* Encrypted copies in Google Drive. The app itself sends this page its state and shows every dialog.
   No sign-in, recovery code or file address ever comes here, and nothing here uses the web server. */
(function(root) {
  const bridge = root.webkit?.messageHandlers?.repoHub;
  const stages = {encrypting: 'Encrypting', uploading: 'Uploading', downloading_copy: 'Downloading', opening: 'Opening',
    checking: 'Checking', unpacking: 'Unpacking', comparing: 'Comparing every file'};
  const problems = {
    offline: 'Google could not be reached', busy: 'Google is busy', signed_out: 'Sign in again',
    wrong_account: 'Another account answered', no_room: 'Not enough room in Google Drive', mac_full: 'Not enough space on this Mac',
    backup_unusable: 'Waiting for a good iCloud backup', backup_not_downloaded: 'iCloud has not downloaded the backup',
    archive_changed: 'The iCloud backup changed', damaged: 'Arrived damaged and was removed', unconfirmed: 'Waiting for Google to confirm',
    trashed: 'Moved to the trash in Google Drive', key_changed: 'Create a new recovery code', refused: 'Google refused the copy',
  };
  const lost = {missing: 'Deleted in Google Drive', trashed: 'Moved to the trash in Google Drive', changed: 'Changed in Google Drive'};
  let state = null, copiesShown = false;

  const send = (command, fields = {}) => bridge?.postMessage({action: 'drive', command, ...fields});
  const row = (name, detail, right = '', extra = '') => `<div class="settings-row"${extra}><span><strong>${escape(name)}</strong>
    ${detail ? `<small>${escape(detail)}</small>` : ''}</span><span class="row-buttons">${right}</span></div>`;
  const button = (command, label, data = {}, name = '') => `<button type="button" data-command="${command}"
    ${Object.entries(data).map(([key, value]) => `data-${key}="${escape(value)}"`).join(' ')}
    ${name ? `aria-label="${escape(label + ' ' + name)}"` : ''} ${occupied() ? 'disabled' : ''}>${label}</button>`;
  /** An upload steps aside for whatever a person does, so it blocks nothing. */
  const occupied = () => !!state.activity && state.activity.job !== 'run';
  const count = (number, word) => number + ' ' + word + (number === 1 ? '' : 's');

  /** The shortest label that still tells the linked accounts apart. */
  function shortNames(accounts) {
    const domains = accounts.map(account => account.email.split('@').at(-1));
    const different = new Set(domains).size === domains.length;
    return new Map(accounts.map((account, index) => [account.id, different ? domains[index] : account.email]));
  }

  /** One line about a folder's copy. It says nothing about the iCloud backup. */
  function describe(repoId) {
    if (!state?.choices[repoId]) return '';
    const activity = state.activity;
    if (activity?.repo_id === repoId && stages[activity.stage]) return stages[activity.stage] + ' · ' + activity.percent + '%';
    const folder = state.folders[repoId];
    if (!folder || folder.account !== state.choices[repoId]) return 'Waiting for the first copy';
    if (folder.state === 'no_backup') return 'Waiting for the first iCloud backup';
    const copied = folder.completed_at ? 'Copied ' + when(folder.completed_at) : 'Not copied yet';
    return [folder.problem ? problems[folder.problem] || 'Could not be copied' : '', folder.lost ? lost[folder.lost] : '',
      folder.state === 'unfinished' && folder.completed_at ? 'Not all parts copied' : '', copied,
      folder.completed_at ? bytes(folder.size) : '', folder.newer ? 'Newer backup waiting' : '',
      folder.left_out ? 'Without rebuildable files' : '', folder.old_code ? 'Needs your earlier code' : ''].filter(Boolean).join(' · ');
  }

  function choice(repo, names) {
    const chosen = state.choices[repo.id];
    const option = (label, account) => `<button type="button" data-command="${account ? 'turn_on' : 'turn_off'}" data-repo="${escape(repo.id)}"
      ${account ? `data-account="${escape(account)}"` : ''} aria-pressed="${account ? chosen === account : !chosen}"
      ${occupied() ? 'disabled' : ''}>${escape(label)}</button>`;
    return `<span class="choices" role="group" aria-label="Google Drive copy of ${escape(repo.name)}">${option('Off', null)}${
      state.accounts.map(account => option(names.get(account.id), account.id)).join('')}</span>`;
  }

  function currentMarkup() {
    const activity = state.activity, restored = state.restored;
    if (activity?.job === 'link') return row('Finish in your browser', 'Waiting for Google', '<button type="button" data-command="cancel">Cancel</button>');
    if (activity?.job === 'list') return row('Looking for copies', 'Google Drive', '<button type="button" data-command="cancel">Cancel</button>');
    if (activity?.job === 'restore') {
      return row('Restoring', stages[activity.stage] + ' · ' + activity.percent + '%', '<button type="button" data-command="cancel">Cancel</button>')
        + `<progress max="100" value="${Number(activity.percent) || 0}" aria-label="Restore progress"></progress>`;
    }
    if (!restored) return '';
    const missing = restored.left_out || [];
    return row(restored.name + ' restored', [restored.files.toLocaleString() + (restored.files === 1 ? ' file' : ' files') + ' compared',
      'In ' + restored.inside].join(' · '), button('show_restored', 'Show in Finder'))
      + (missing.length ? row('Rebuild what the backup left out', missing.map(item => item.path).join(', ') + ' · '
        + [...new Set(missing.map(item => item.rebuild))].join(' · ')) : '')
      + (restored.linked_git ? row('Don\u2019t run Git in this copy', 'Its .git file points at the original repo') : '');
  }

  function accountsMarkup() {
    return state.accounts.map(account => {
      const folders = Object.values(state.choices).filter(id => id === account.id).length;
      return row(account.email, account.connected ? count(folders, 'folder') : 'Signed out',
        (account.connected ? button('find', 'Find copies', {account: account.id}, 'in ' + account.email)
          : button('reconnect', 'Sign in', {account: account.id}, 'to ' + account.email))
        + button('unlink', 'Unlink', {account: account.id}, account.email), account.connected ? '' : ' data-problem="true"');
    }).join('');
  }

  function copiesMarkup() {
    const linked = new Map(state.accounts.map(account => [account.id, account.email]));
    const known = state.copies.map(copy => ({...copy, title: copy.name + (copy.part ? ' (linked)' : '')}));
    const found = Object.entries(state.others).flatMap(([account, copies]) => copies.map(copy => ({...copy, account, title: 'Made by another Mac'})));
    const all = [...known, ...found];
    if (!all.length) return '';
    const total = all.reduce((sum, copy) => sum + copy.size, 0);
    const rows = !copiesShown ? '' : '<div class="indented list-rows">' + all.map(copy => {
      const email = linked.get(copy.account);
      const detail = [when(copy.completed_at), bytes(copy.size), email || 'Account not linked', copy.left_out ? 'Without rebuildable files' : '',
        copy.key_id && copy.key_id !== state.key_id ? 'Needs your earlier code' : '', copy.removing ? 'Deleting' : copy.moved ? 'Deleted once the new copy is ready' : ''].filter(Boolean).join(' · ');
      return row(copy.title, detail, !email || copy.removing ? '' : button('restore', 'Restore', {account: copy.account, file: copy.file_id}, copy.title)
        + (copy.copy_id && !copy.in_use ? button('delete', 'Delete', {copy: copy.copy_id}, copy.title) : ''));
    }).join('') + '</div>';
    return row('Copies in Google Drive', (all.length === 1 ? '1 copy' : all.length + ' copies') + ' · ' + bytes(total),
      `<button type="button" data-command="toggle" aria-expanded="${copiesShown}">${copiesShown ? 'Hide' : 'Show'}</button>`) + rows;
  }

  function markup(repos) {
    if (state.records_unreadable) {
      return {current: row('The records of your copies can\u2019t be read', 'Nothing is copied or deleted', button('start_over', 'Start over'),
        ' data-problem="true"'), accounts: '', code: '', folders: '', copies: ''};
    }
    const names = shortNames(state.accounts);
    const ready = state.accounts.length && state.code;
    return {current: currentMarkup(), accounts: accountsMarkup(),
      code: row('Recovery code', state.code ? 'Tested' : 'Not created', button('make_code', state.code ? 'Replace' : 'Create')),
      folders: !ready ? '' : repos.map(repo => row(repo.name, describe(repo.id), choice(repo, names),
        state.folders[repo.id]?.problem && state.choices[repo.id] ? ' data-problem="true"' : '')).join(''),
      copies: copiesMarkup()};
  }

  function summary() {
    if (!state.accounts.length) return 'An encrypted extra copy';
    const chosen = Object.keys(state.choices);
    const troubled = chosen.filter(id => state.folders[id]?.problem).length;
    return [count(chosen.length, 'folder'), troubled ? troubled + ' waiting' : '', state.waiting_for_network ? 'Waiting for Wi-Fi' : ''].filter(Boolean).join(' · ');
  }

  function render() {
    if (!state) return;
    $('#settings-nav-drive').hidden = false;
    $('#drive-summary').textContent = summary();
    const shown = markup(menuState?.repos || []);
    for (const part of ['current', 'accounts', 'code', 'folders', 'copies']) {
      const place = $('#drive-' + part);
      if (place.innerHTML !== shown[part]) place.innerHTML = shown[part];
    }
    $('#drive-body').hidden = state.records_unreadable;
    $('#drive-link').disabled = occupied();
    $('#drive-folders-heading').hidden = !shown.folders;
    $('#drive-retry').hidden = !Object.keys(state.choices).some(id => state.folders[id]?.problem);
    if (menuState) renderDetail();
  }

  /** The line in one folder's details, only for a folder that has a copy or should have one. */
  const detail = repoId => state?.choices[repoId] ? row('Google Drive copy', describe(repoId)) : '';

  $('#drive-page').onclick = event => {
    const pressed = event.target.closest('button');
    const command = pressed?.dataset.command;
    if (!command || pressed.disabled) return;
    if (command === 'toggle') {
      copiesShown = !copiesShown;
      return render();
    }
    if (pressed.getAttribute?.('aria-pressed') === 'true') return;
    const fields = {};
    for (const [name, field] of [['account', 'account'], ['repo', 'repo_id'], ['file', 'file_id'], ['copy', 'copy_id']]) {
      if (pressed.dataset[name]) fields[field] = pressed.dataset[name];
    }
    send(command, fields);
  };
  root.addEventListener('repoHubDrive', event => {
    state = event.detail;
    if (Object.keys(state.others || {}).length && state.activity?.job === 'list') copiesShown = true;
    render();
  });
  root.RepoHubDrive = {open: () => { render(); send('show'); }, detail};
  send('show');
})(window);
