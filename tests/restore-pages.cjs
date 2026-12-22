// Drives the real restore and rebuildable-file pages against a small stand-in for the panel.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const elements = new Map();
const get = selector => {
  if (!elements.has(selector)) elements.set(selector, {innerHTML: '', textContent: '', hidden: false, disabled: false,
    listeners: {}, addEventListener(name, run) { this.listeners[name] = run; }});
  return elements.get(selector);
};
const requests = [], messages = [], answers = {};
let failure = null, detailRenders = 0;
const context = vm.createContext({
  $: get, menuState: {repos: []}, sessionToken: '', console, clearTimeout, URLSearchParams,
  setTimeout: () => 0,
  escape: value => String(value ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`),
  bytes: value => value + ' bytes', when: value => value ? 'Dec 3' : 'Not yet',
  renderDetail: () => { detailRenders++; }, nativeAction: action => messages.push({action}),
  api: async (path, payload) => {
    requests.push({path, payload});
    if (path === '/api/session') return {token: 'fresh'};
    if (payload && failure) throw new Error(failure);
    return structuredClone(answers[path]);
  },
});
context.window = context;
context.window.webkit = {messageHandlers: {repoHub: {postMessage: message => messages.push({...message})}}};
for (const file of ['restore.js', 'rebuildable.js']) {
  vm.runInContext(fs.readFileSync(__dirname + '/../web/' + file, 'utf8'), context);
}
const plain = value => JSON.parse(JSON.stringify(value));
const press = dataset => ({target: {closest: () => ({dataset})}});

(async () => {
  const backup = {repo_id: 'Example-1', part: '', name: '<b>Example', backup: 'a'.repeat(64), completed_at: '2026-12-03T10:00:00Z',
    archive_bytes: 5, kind: 'folder', left_out: [], original_free: false};
  const removed = {...backup, repo_id: 'Gone-2', name: 'Gone', original_free: true,
    left_out: [{path: 'node_modules', rebuild: 'npm install', bytes: 9}]};
  const page = context.RepoHubRestore;
  answers['/api/restore'] = {backups: [backup, removed], current: null, practice: {last: null, waiting: null}};
  await page.open(null);
  const list = get('#restore-list').innerHTML;
  assert(!list.includes('<b>'), 'Names are escaped');
  assert.equal(list.match(/data-action="new"/g).length, 2);
  assert.equal(list.match(/data-action="original"/g).length, 1, 'Put back is offered only when nothing is there');
  assert.match(list, /Without rebuildable files/);
  assert.equal(requests.filter(item => item.payload).length, 0, 'Opening the page starts nothing');

  answers['/api/restore/start'] = {};
  answers['/api/restore'].current = {id: 'c'.repeat(24), state: 'running', stage: 'unpacking', percent: 43, name: 'Gone'};
  get('#restore-page').onclick(press({action: 'original', index: '1'}));
  await new Promise(setImmediate);
  assert.deepEqual(plain(requests.find(item => item.path === '/api/restore/start').payload),
    {repo_id: 'Gone-2', part: '', backup: 'a'.repeat(64), place: 'original'}, 'No path is ever sent');
  assert.match(get('#restore-current').innerHTML, /Unpacking · 43%/);
  assert.equal(get('#restore-list').innerHTML.match(/ disabled /g).length, 3, 'One restore at a time');
  answers['/api/restore/cancel'] = {};
  get('#restore-page').onclick(press({action: 'cancel'}));
  await new Promise(setImmediate);
  assert.deepEqual(plain(requests.find(item => item.path === '/api/restore/cancel').payload), {id: 'c'.repeat(24)});

  const done = {id: 'c'.repeat(24), state: 'done', name: 'Gone', files: 1, inside: 'Repo Hub Restores',
    different_times: 0, simplified_permissions: 0, left_out: removed.left_out, linked_git: true};
  answers['/api/restore'].current = done;
  await page.open(null);
  const finished = get('#restore-current').innerHTML;
  for (const text of [/1 file compared/, /In Repo Hub Restores/, /npm install/, /Don’t run Git in this copy/]) assert.match(finished, text);
  get('#restore-page').onclick(press({action: 'show'}));
  assert.deepEqual(messages, [{action: 'showRestored', restore_id: done.id}], 'Finder is asked by ID');
  assert.match(page.markup({backups: [], current: {...done, state: 'failed', error: 'Damaged <i>'}}).current, /was not restored/);
  assert(!page.markup({backups: [], current: {...done, state: 'failed', error: 'Damaged <i>'}}).current.includes('<i>'));
  assert.match(page.markup({backups: [], current: {...done, state: 'cancelled'}}).current, /Nothing was kept/);

  const last = {at: '2026-12-03T10:00:00Z', result: 'passed', from_icloud: true};
  assert.equal(page.practiceLine({last, waiting: null}), 'Last practice restore: Dec 3, passed from iCloud');
  assert.match(page.practiceLine({last, waiting: 'power'}), /Next one waiting for the power adapter/);
  assert.equal(page.practiceLine({last: null, waiting: null}), '', 'Quiet until there is something to say');

  const skipping = context.RepoHubRebuildable;
  const item = {path: 'web/node_modules', files: 3, bytes: 50, rebuild: 'npm install'};
  const row = {repo_id: 'Example-1', name: 'Example', skip: false, items: [item], total: {bytes: 50}};
  answers['/api/skipping'] = {revision: 'r1', measuring: false,
    folders: [row, {...row, repo_id: 'Plain-2', name: 'Plain', items: [], total: {bytes: 0}}]};
  await skipping.open();
  assert.match(get('#skipping-list').innerHTML, /node_modules · 50 bytes/);
  assert(!get('#skipping-list').innerHTML.includes('Plain'), 'Folders with nothing to leave out are not listed');
  assert.equal(get('#skipping-all').hidden, false);
  assert.equal(requests.filter(entry => entry.path === '/api/skipping' && entry.payload).length, 0, 'Off until chosen');
  failure = 'This choice changed. Reopen this page before saving.';
  const toggle = {target: {closest: () => ({dataset: {skip: 'Example-1'}})}};
  get('#skipping-list').onclick(toggle);
  await new Promise(setImmediate);
  assert.equal(get('#skipping-error').textContent, failure);
  assert.match(get('#skipping-list').innerHTML, /aria-pressed="false"/, 'A failed save changes nothing on screen');
  failure = null;
  answers['/api/skipping'] = {revision: 'r2'};
  get('#skipping-all').onclick();
  await new Promise(setImmediate);
  assert.deepEqual(plain(requests.at(-1).payload), {choices: {'Example-1': true}, revision: 'r1'});
  assert.match(get('#skipping-list').innerHTML, /aria-pressed="true"/);
  assert.equal(get('#skipping-all').hidden, true);
  assert.match(skipping.detail('Example-1'), /Leave out rebuildable files/);
  assert.equal(skipping.detail('Plain-2'), '');
  skipping.leave();
  assert(detailRenders > 0);
  console.log('Restore and rebuildable pages: explicit starts, no paths, escaping, one restore, failed saves passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
