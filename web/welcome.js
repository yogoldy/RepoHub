/* The first question on a Mac that was never set up: start with backups, or get folders back first.
   A backup is named by its folder, part and checksum. A Google Drive copy only by its account and file. */
(function(root) {
  const stages = {downloading: 'Downloading from iCloud', checking: 'Checking', unpacking: 'Unpacking',
    comparing: 'Comparing every file', downloading_copy: 'Downloading', opening: 'Opening'};
  const kinds = {linked_folder: 'Linked folder', checkout: 'Linked checkout', kept_item: 'Removed item'};
  const escape = value => String(value).replace(/[&<>"']/g, mark => '&#' + mark.charCodeAt(0) + ';');
  function day(value) {
    const date = new Date(value);
    if (!value || Number.isNaN(date.getTime())) return '';
    const year = date.getFullYear() === new Date().getFullYear() ? {} : {year: 'numeric'};
    return date.toLocaleDateString(undefined, {month: 'short', day: 'numeric', ...year});
  }
  const count = (number, word) => number + ' ' + word + (number === 1 ? '' : 's');
  function bytes(size) {
    if (!Number.isFinite(size) || size <= 0) return '';
    const units = ['B', 'KB', 'MB', 'GB'];
    let unit = 0;
    while (size >= 1024 && unit < 3) { size /= 1024; unit++; }
    return new Intl.NumberFormat(undefined, {maximumFractionDigits: size < 10 && unit ? 1 : 0}).format(size) + ' ' + units[unit];
  }

  const button = (action, label, data = {}, name = '') => `<button type="button" data-action="${action}"${
    Object.entries(data).map(([key, value]) => ` data-${key}="${escape(value)}"`).join('')}${
    name ? ` aria-label="${escape(label + ' ' + name)}"` : ''}>${label}</button>`;
  const row = (name, detail, right = '', problem = false, percent) => `<div class="settings-row"${problem ? ' data-problem="true"' : ''}>
    <span><strong>${escape(name)}</strong>${detail ? `<small>${escape(detail)}</small>` : ''}${percent === undefined ? ''
      : `<progress max="100" ${percent === null ? '' : `value="${Number(percent)}"`} aria-label="Restore progress"></progress>`}</span>
    <span class="row-buttons">${right}</span></div>`;
  const choice = (action, name, detail) => `<button type="button" class="settings-row" data-action="${action}">
    <span><strong>${name}</strong><small>${detail}</small></span><span class="chevron" aria-hidden="true">›</span></button>`;

  const home = () => choice('setup', 'Set up backups', 'Folders on this Mac')
    + choice('where', 'Get my folders back', 'From iCloud or Google Drive');

  /** Where backups can be. `earlier` comes from the helper, `drive` from the app; without Google there is no `drive`. */
  function places(earlier, drive) {
    const looking = earlier?.state === 'looking';
    const found = earlier?.found || [];
    const folder = (item, index) => row(item.icloud ? 'iCloud Drive' : item.name,
      item.icloud ? item.name + ' · ' + count(item.folders, 'folder') : count(item.folders, 'folder'),
      looking ? '' : button('open', 'Open', {index}, item.name));
    const cloud = found.map((item, index) => item.icloud ? folder(item, index) : '').join('')
      || row('iCloud Drive', looking ? 'Looking for backups' : earlier?.unread ? 'Couldn’t be read' : 'No backups found', looking ? '' : button('look', 'Look again'));
    const unread = !looking && earlier?.unread && found.some(item => item.icloud)
      ? row('iCloud Drive', 'Some folders couldn’t be read', button('look', 'Look again')) : '';
    const chosen = found.map((item, index) => item.icloud ? '' : folder(item, index)).join('');
    let google = '';
    if (drive?.activity?.job === 'link') google = row('Google Drive', 'Finish in your browser', button('drive_cancel', 'Cancel'));
    else if (drive) {
      google = drive.accounts.map(account => row('Google Drive', account.email + (account.connected ? '' : ' · Signed out'),
        account.connected ? button('drive_open', 'Open', {account: account.id}, account.email)
          : button('drive_sign_in', 'Sign in', {account: account.id}, 'to ' + account.email))).join('')
        + row(drive.accounts.length ? 'Another Google account' : 'Google Drive', 'Not linked', button('drive_link', 'Link account'));
    }
    return cloud + unread + google + chosen + row('Somewhere else', 'Another folder or disk', button('choose', 'Choose folder'));
  }

  /** The line and the button of one folder, whatever it comes from. */
  function item(name, detail, restore, data, busy) {
    const again = busy ? '' : button('restore', restore?.state === 'failed' ? 'Try again' : 'Restore', data, name);
    if (restore?.state === 'running') {
      const percent = Number.isFinite(restore.percent) ? restore.percent : null;
      return row(name, (stages[restore.stage] || 'Restoring') + (percent === null ? '' : ' · ' + percent + '%'),
        button('stop', 'Stop'), false, percent);
    }
    if (restore?.state === 'waiting') return row(name, 'Waiting');
    if (restore?.state === 'failed') return row(name, restore.error, again, true);
    if (restore?.state !== 'done') return row(name, detail, again);
    const missing = restore.left_out || [];
    return row(name, ['Restored', restore.folder && restore.folder !== name ? 'As ' + restore.folder : '',
      missing.length ? 'Left out: ' + missing.map(part => part.path + (part.rebuild ? ' (' + part.rebuild + ')' : '')).join(', ') : '',
      restore.linked_git ? 'Its .git file points at the original repo' : ''].filter(Boolean).join(' · '),
      button('show', 'Show in Finder', data, name));
  }

  /** Google Drive copies in the same form as the backups in a folder. Their names are encrypted until they are opened. */
  function copies(drive, account) {
    const now = drive.activity?.job === 'restore' ? drive.activity : null;
    return [...(drive.copies || []).filter(copy => copy.account === account), ...((drive.others || {})[account] || [])].map(copy => {
      const ended = (drive.results || {})[copy.file_id];
      return {file: copy.file_id, active: true, name: ended?.name || copy.name || day(copy.completed_at) || 'Copy',
        completed_at: ended?.name || copy.name ? copy.completed_at : null, archive_bytes: copy.size,
        restore: now?.file_id === copy.file_id ? {state: 'running', ...now}
          : ended ? {...ended, state: ended.result === 'restored' ? 'done' : 'failed', error: ended.message} : null};
    });
  }

  /** `missing`: how many backups the old Mac's list names that aren't in the opened folder. */
  function list(backups, shown, occupied = false, missing = 0) {
    const busy = occupied || backups.some(backup => backup.restore?.state === 'running');
    const line = (backup, index) => item(backup.name, [kinds[backup.kind], day(backup.completed_at),
      bytes(backup.archive_bytes)].filter(Boolean).join(' · '), backup.restore, {index}, busy);
    const some = active => backups.map((backup, index) => backup.active === active ? line(backup, index) : '').join('');
    const others = backups.filter(backup => !backup.active).length;
    return some(true) + (others ? row('No longer backed up', count(others, 'item'),
      `<button type="button" data-action="toggle" aria-expanded="${shown}">${shown ? 'Hide' : 'Show'}</button>`)
      + (shown ? '<div class="indented list-rows">' + some(false) + '</div>' : '') : '')
      + (missing ? row('Not found in this folder', count(missing, 'backup')) : '');
  }

  /**
   * What the one main button does: everything that wasn't tried yet, then setting up.
   * A folder that failed keeps its own Try again, so one damaged backup doesn't keep anyone from setting up.
   */
  function main(backups) {
    const states = backups.filter(backup => backup.active).map(backup => backup.restore?.state);
    if (backups.some(backup => backup.restore?.state === 'running')) return null;
    const allTried = states.every(state => state === 'done' || state === 'failed');
    if (states.length && !(allTried && states.includes('done'))) return {action: 'restore_all', label: 'Restore all'};
    return backups.length ? {action: 'setup', label: 'Set up backups'} : null;
  }

  const model = {home, places, copies, list, main};
  if (typeof module === 'object' && module.exports) { module.exports = model; return; }

  const $ = id => document.getElementById(id);
  let page, screen = 'home', account = null, earlier = null, drive = null, others = false, timer = null, busy = false, lost = false;
  let linking = null, search = null;  // Linked accounts before linking. How far looking in an account has come.
  const send = (command, fields = {}) => page.send('drive', {command, ...fields});
  const backups = () => account ? drive ? copies(drive, account) : [] : earlier?.backups || [];

  function render(focus = false) {
    if (!page || $('welcome').hidden) return;
    const rows = screen === 'list' ? backups() : [];
    const searching = account && search, occupied = !!account && !!drive?.busy;
    const primary = screen === 'list' && !searching && !occupied ? main(rows) : null;
    $('welcome-title').textContent = {home: 'What do you want to do?', where: 'Where are your backups?',
      list: 'Which folders do you want back?'}[screen];
    const html = screen === 'home' ? home() : screen === 'where' ? places(earlier, drive)
      : searching ? row('Google Drive', 'Looking for copies') : rows.length ? list(rows, others, occupied, account ? 0 : earlier?.opened?.missing)
        : row(account ? 'Google Drive' : 'Backups', account ? 'No copies in this account' : 'Reading the list');
    if ($('welcome-list').innerHTML !== html) $('welcome-list').innerHTML = html;
    $('welcome-back').textContent = screen === 'home' ? 'Quit Repo Hub' : 'Back';
    $('welcome-main').hidden = !primary;
    $('welcome-main').textContent = primary?.label || '';
    if (focus) { $('welcome-list').scrollTop = 0; $('welcome-title').focus(); }
  }

  function go(next) {
    screen = next;
    others = false;
    $('welcome-error').textContent = '';
    render(true);
  }

  async function refresh() {
    clearTimeout(timer);
    if ($('welcome').hidden || account || screen === 'home') return;
    try {
      const value = await page.request('/api/earlier');
      if (lost) $('welcome-error').textContent = '';
      lost = false;
      take(value);
    } catch (error) {
      lost = true;
      $('welcome-error').textContent = error.message;
      timer = setTimeout(refresh, 2000);
    }
  }

  function take(value) {
    earlier = value;
    if (earlier.state === 'ready' && earlier.error) {
      if (screen === 'list') go('where');
      $('welcome-error').textContent = earlier.error;
    } else if (screen === 'list' && !account && earlier.state === 'ready' && !earlier.opened) go('where');
    render();
    clearTimeout(timer);
    if (earlier.state === 'looking' || earlier.backups.some(backup => backup.restore?.state === 'running')) timer = setTimeout(refresh, 700);
  }

  async function ask(action, value = {}) {
    if (busy) return;
    busy = true;
    $('welcome-error').textContent = '';
    try { take(await page.request('/api/earlier/' + action, value)); } catch (error) {
      if (screen === 'list' && action === 'open') go('where');
      $('welcome-error').textContent = error.message;
    } finally { busy = false; }
  }

  function openFolder(path) {
    account = search = null;
    earlier = {...earlier, backups: []};
    go('list');
    return ask('open', {path});
  }

  function openAccount(id) {
    // The app does one thing at a time, so during a restore only copies that were found before can be shown.
    const restoring = drive.activity?.job === 'restore';
    if (restoring && !(id in (drive.others || {}))) {
      $('welcome-error').textContent = 'Wait until the current restore ends, or stop it.';
      return;
    }
    account = id;
    search = restoring ? null : 'asked';
    go('list');
    if (!restoring) send('find', {account: id});
  }

  const named = ({repo_id, part, backup}) => ({repo_id, part, backup});
  const actions = {
    setup: () => { $('welcome').hidden = true; clearTimeout(timer); page.leave(); },
    where: () => { account = search = null; go('where'); void ask('look'); send('show'); },
    look: () => ask('look'),
    choose: () => page.choose('chooseEarlierBackups'),
    open: data => openFolder(earlier.found[Number(data.index)].path),
    drive_link: () => { linking = new Set(drive.accounts.map(row => row.id)); send('link'); },
    drive_cancel: () => { linking = null; send('cancel'); },
    drive_sign_in: data => send('reconnect', {account: data.account}),
    drive_open: data => openAccount(data.account),
    toggle: () => { others = !others; render(); },
    stop: () => account ? send('cancel') : ask('stop'),
    restore: data => {
      const chosen = backups()[Number(data.index)];
      return account ? send('restore', {account, file_id: chosen.file}) : ask('restore', {items: [named(chosen)]});
    },
    restore_all: () => account ? send('restore_all', {account}) : ask('restore', {items: backups()
      .filter(backup => backup.active && backup.restore?.state !== 'done').map(named)}),
    show: data => {
      const chosen = backups()[Number(data.index)];
      if (account) send('show_restored', {file_id: chosen.file});
      else page.send('showRestored', {restore_id: chosen.restore.id});
    },
  };

  $('welcome-list').onclick = event => {
    const pressed = event.target.closest('button');
    if (pressed) void actions[pressed.dataset.action]?.(pressed.dataset);
  };
  $('welcome-main').onclick = () => { const primary = main(backups()); if (primary) void actions[primary.action](); };
  $('welcome-back').onclick = () => {
    if (screen === 'home') page.send('quit');
    else if (screen === 'where') go('home');
    else actions.where();
  };
  root.addEventListener('repoHubDrive', event => {
    drive = event.detail;
    if (linking && !drive.busy) {
      const added = drive.accounts.find(row => !linking.has(row.id));
      linking = null;
      if (added && screen === 'where') return openAccount(added.id);
    }
    if (search === 'asked' && drive.busy) search = 'running';
    else if (search === 'running' && !drive.busy) {
      search = null;
      // A search that failed was explained by the app itself.
      if (screen === 'list' && account && !(account in (drive.others || {}))) { account = null; go('where'); }
    }
    render();
  });
  root.addEventListener('repoHubFinderError', event => { $('welcome-error').textContent = event.detail; });

  /** `given`: how setup talks to the helper and the app, and what follows when the person sets up backups. */
  root.RepoHubWelcome = {
    open(given) { page = given; $('welcome').hidden = false; go('home'); send('show'); },
    picked: paths => openFolder(paths[0]),
  };
})(typeof globalThis === 'object' ? globalThis : this);
