// Drives the real Google Drive page against a small stand-in for the panel and the native app.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function open(withBridge = true) {
  const elements = new Map(), messages = [], listeners = {};
  const get = selector => {
    if (!elements.has(selector)) elements.set(selector, {innerHTML: '', textContent: '', hidden: false, disabled: false});
    return elements.get(selector);
  };
  get('#settings-nav-drive').hidden = true;
  const context = vm.createContext({
    $: get, menuState: {repos: [{id: 'Example-1', name: '<b>Example'}, {id: 'Other-2', name: 'Other'}]}, console,
    escape: value => String(value ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`),
    bytes: value => value + ' bytes', when: value => value ? 'Dec 3' : 'Not yet', renderDetail: () => {},
    fetch: () => assert.fail('This page never uses the web server'), api: () => assert.fail('This page never uses the web server'),
    addEventListener: (name, run) => { listeners[name] = run; },
  });
  context.window = context;
  if (withBridge) context.webkit = {messageHandlers: {repoHub: {postMessage: message => messages.push(JSON.parse(JSON.stringify(message)))}}};
  vm.runInContext(fs.readFileSync(__dirname + '/../web/drive-copies.js', 'utf8'), context);
  const press = dataset => get('#drive-page').onclick({target: {closest: () => ({dataset, getAttribute: () => null})}});
  return {get, messages, press, page: context.RepoHubDrive, show: state => listeners.repoHubDrive({detail: state})};
}

const nothing = {code: false, records_unreadable: false, accounts: [], choices: {}, folders: {}, copies: [], key_id: '', others: {},
  waiting_for_network: false};
const accounts = [{id: '1001', email: 'me@one.test', connected: true}, {id: '2002', email: 'me@two.test', connected: false}];
const saved = {account: '1001', state: 'saved', problem: null, lost: null, completed_at: '2026-12-03T10:00:00Z', size: 5, newer: false,
  old_code: false, left_out: false};

{
  const view = open();
  assert.deepEqual(view.messages, [{action: 'drive', command: 'show'}]);
  assert.equal(view.get('#settings-nav-drive').hidden, true, 'Hidden until the app says that this build has the feature');
  view.show(nothing);
  assert.equal(view.get('#settings-nav-drive').hidden, false);
  assert.equal(view.get('#drive-folders').innerHTML, '', 'No folder can be chosen before an account and a code exist');
  assert.match(view.get('#drive-code').innerHTML, /Not created/);
  assert.equal(view.page.detail('Example-1'), '');
  view.show({...nothing, accounts});
  assert.equal(view.get('#drive-folders').innerHTML, '');
}
{
  const view = open();
  const state = {...nothing, code: true, key_id: 'now', accounts, choices: {'Example-1': '1001'}, folders: {'Example-1': saved}};
  view.show(state);
  const folders = view.get('#drive-folders').innerHTML;
  assert(!folders.includes('<b>'), 'Names are escaped');
  assert.match(folders, /Copied Dec 3 · 5 bytes/);
  assert.equal(folders.match(/aria-pressed="true"/g).length, 2, 'One visible choice for each folder');
  assert.match(folders, />one\.test<[\s\S]*>two\.test</, 'Every account is a visible option');
  assert(!/backed up|safe/i.test(folders + view.page.detail('Example-1')), 'It never sounds like the backup status');
  assert.match(view.get('#drive-accounts').innerHTML, /Signed out[\s\S]*data-command="reconnect"/);

  const words = changes => {
    view.show({...state, folders: {'Example-1': {...saved, ...changes}}});
    return view.page.detail('Example-1');
  };
  assert.match(words({problem: 'no_room'}), /Not enough room in Google Drive · Copied Dec 3/, 'A problem keeps the older copy visible');
  assert.match(words({problem: 'something new'}), /Could not be copied/);
  assert.match(words({left_out: true}), /Without rebuildable files/);
  assert.match(words({old_code: true}), /Needs your earlier code/);
  assert.match(words({lost: 'trashed', completed_at: null, state: 'waiting'}), /Moved to the trash in Google Drive · Not copied yet/);
  assert.match(words({account: '2002'}), /Waiting for the first copy/, 'Another account\u2019s copy is not shown as this one');
  view.show({...state, activity: {job: 'run', repo_id: 'Example-1', stage: 'uploading', percent: 43}});
  assert.match(view.page.detail('Example-1'), /Uploading · 43%/);
  assert(!view.get('#drive-folders').innerHTML.includes('disabled'), 'An upload steps aside for the person');

  view.press({command: 'turn_on', repo: 'Other-2', account: '2002'});
  view.press({command: 'turn_off', repo: 'Example-1'});
  assert.deepEqual(view.messages.slice(1), [{action: 'drive', command: 'turn_on', account: '2002', repo_id: 'Other-2'},
    {action: 'drive', command: 'turn_off', repo_id: 'Example-1'}]);

  const copies = [{copy_id: 'c1', file_id: 'f1', account: '1001', repo_id: 'Example-1', name: 'Example', part: '', completed_at: 'x', size: 5,
    key_id: 'now', left_out: false, in_use: true, removing: false},
  {copy_id: 'c2', file_id: 'f2', account: '3003', repo_id: 'Gone-9', name: 'Gone', part: '', completed_at: 'x', size: 6, key_id: 'old',
    left_out: true, in_use: false, removing: false}];
  view.show({...state, copies, others: {'1001': [{file_id: 'f3', size: 7, completed_at: 'x', key_id: null}]}});
  assert.match(view.get('#drive-copies').innerHTML, /3 copies · 18 bytes/);
  assert(!view.get('#drive-copies').innerHTML.includes('Restore'), 'The list is behind one row');
  view.press({command: 'toggle'});
  const list = view.get('#drive-copies').innerHTML;
  assert.equal(list.match(/data-command="restore"/g).length, 2, 'An unlinked account can\u2019t be restored from');
  assert.match(list, /Account not linked · Without rebuildable files · Needs your earlier code/);
  view.show({...state, copies: [{...copies[0], in_use: false, moved: true}]});
  assert.match(view.get('#drive-copies').innerHTML, /Deleted once the new copy is ready/);
  assert(!list.includes('data-command="delete"'), 'A copy in use is turned off first, not deleted here');
  view.show({...state, activity: {job: 'restore', stage: 'comparing', percent: 90}, copies});
  assert.match(view.get('#drive-current').innerHTML, /Comparing every file · 90%[\s\S]*Cancel/);
  assert.match(view.get('#drive-copies').innerHTML, /data-command="restore"[\s\S]*disabled/);
  view.show({...state, restored: {name: 'Example', files: 1, inside: 'Repo Hub Restores', left_out: [{path: 'node_modules', rebuild: 'npm install'}], linked_git: true}});
  assert.match(view.get('#drive-current').innerHTML, /1 file compared[\s\S]*node_modules · npm install[\s\S]*Don\u2019t run Git/);
  view.show({...state, records_unreadable: true});
  assert.match(view.get('#drive-current').innerHTML, /Nothing is copied or deleted[\s\S]*start_over/);
  assert.equal(view.get('#drive-body').hidden, true);
}
{
  const view = open(false);
  view.page.open();
  assert.equal(view.get('#settings-nav-drive').hidden, true, 'Not offered in a browser');
}
console.log('Google Drive page: choices, honest wording and no use of the web server passed');
