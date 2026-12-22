const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const model = require('../web/welcome.js');

const text = html => html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
const drive = {accounts: [], copies: [], others: {}, results: {}, busy: false};
const folder = {name: 'Backups', path: '/cloud/Backups', folders: 5, icloud: true};

assert.match(text(model.places({state: 'ready', found: [folder]}, null)), /iCloud Drive Backups · 5 folders Open Somewhere else/);
assert.doesNotMatch(model.places({state: 'ready', found: []}, null), /Google/, 'A build without Google offers no Google');
assert.match(text(model.places({state: 'looking', found: []}, drive)), /Looking for backups Google Drive Not linked Link account/);
assert.match(text(model.places({state: 'ready', found: [{...folder, folders: 1}]}, {...drive, accounts: [
  {id: '1', email: 'a@example.test', connected: false}]})), /1 folder Open .*a@example\.test · Signed out Sign in/);
assert.match(text(model.places({state: 'ready', found: [], unread: true}, null)), /iCloud Drive Couldn’t be read Look again/);
assert.match(text(model.places({state: 'ready', found: [folder], unread: true}, null)), /5 folders Open iCloud Drive Some folders couldn’t be read Look again/);
assert.match(text(model.places(null, {...drive, activity: {job: 'link'}})), /Finish in your browser Cancel/);

const backup = (name, restore = null, active = true) => ({repo_id: name, part: '', backup: 'x', name, active, kind: 'folder',
  completed_at: '2020-12-21T12:00:00+00:00', archive_bytes: 48 * 1024 * 1024, restore});
assert.match(text(model.list([backup('Notes')], false)), /^Notes Dec 21, 2020 · 48 MB Restore$/);
assert.doesNotMatch(model.list([backup('<img src=x>')], false), /<img/, 'A name is text');
const during = [backup('A', {state: 'running', stage: 'unpacking', percent: 40}), backup('B', {state: 'waiting'}), backup('C')];
assert.match(text(model.list(during, false)), /^A Unpacking · 40% Stop B Waiting C Dec 21, 2020 · 48 MB$/);
assert.equal(model.main(during), null);
assert.match(text(model.list([backup('A', {state: 'failed', error: 'Damaged'})], false)), /^A Damaged Try again$/);
assert.match(text(model.list([backup('A', {state: 'done', folder: 'A from 2020', left_out: [{path: 'node_modules', rebuild: 'npm ci'}],
  linked_git: true})], false)), /Restored · As A from 2020 · Left out: node_modules \(npm ci\) · Its \.git file points at the original repo Show in Finder/);
const mixed = [backup('A', {state: 'done', folder: 'A'}), backup('Old', null, false)];
assert.match(text(model.list(mixed, false)), /^A Restored Show in Finder No longer backed up 1 item Show$/);
assert.match(model.list(mixed, true), /class="indented list-rows">[\s\S]*Old/);
assert.deepEqual(model.main(mixed), {action: 'setup', label: 'Set up backups'}, 'Folders nobody backs up any more are not waited for');
assert.deepEqual(model.main([backup('A', {state: 'failed'}), backup('B')]), {action: 'restore_all', label: 'Restore all'});
assert.deepEqual(model.main([backup('A', {state: 'failed'}), backup('B', {state: 'done'}), backup('C')]), {action: 'restore_all', label: 'Restore all'});
const damaged = [backup('A', {state: 'failed', error: 'Damaged'}), backup('B', {state: 'done'})];
assert.deepEqual(model.main(damaged), {action: 'setup', label: 'Set up backups'}, 'One damaged backup does not keep a new Mac from being set up');
assert.match(text(model.list(damaged, false)), /A Damaged Try again/);
assert.deepEqual(model.main([backup('A', {state: 'failed'})]), {action: 'restore_all', label: 'Restore all'}, 'Nothing came back, such as after a wrong code');

assert.match(text(model.list(mixed, false, false, 7)), /Not found in this folder 7 backups$/);

const copy = {file_id: 'f1', size: 1024, completed_at: '2020-12-21T12:00:00Z'};
const known = {...drive, others: {1: [copy]}};
assert.match(text(model.list(model.copies(known, '1'), false)), /^Dec 21, 2020 1 KB Restore$/, 'The name is encrypted until it is opened');
assert.match(text(model.list(model.copies({...known, results: {f1: {result: 'restored', name: 'Notes', folder: 'Notes'}}}, '1'), false)), /^Notes Restored Show in Finder$/);
assert.match(text(model.list(model.copies({...known, activity: {job: 'restore', file_id: 'f1', stage: 'opening', percent: 45}}, '1'), false)), /Opening · 45% Stop/);
assert.doesNotMatch(model.list(model.copies(known, '1'), false, true), /Restore/, 'Nothing else starts between two folders');

assert.match(fs.readFileSync('web/setup.css', 'utf8'), /#welcome-list \{[^}]*grid-auto-rows: max-content/, 'A long list never squeezes a tall row');

class Node {
  constructor() { this.children = []; this.hidden = false; this.textContent = ''; this.innerHTML = ''; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this[name] = value; }
  querySelector() { return {focus() {}}; }
  focus() {}
}
const turn = async () => { for (let index = 0; index < 20; index++) await new Promise(resolve => setImmediate(resolve)); };

async function page(newInstall, fails = () => false) {
  const html = fs.readFileSync('web/setup.html', 'utf8');
  const nodes = Object.fromEntries([...html.matchAll(/id="([^"]+)"/g)].map(match => [match[1], new Node()]));
  assert.match(html, /<main id="welcome" class="welcome" hidden>/);
  assert.match(html, /<main id="setup-form" class="setup-shell" hidden>/);
  nodes.welcome.hidden = nodes['setup-form'].hidden = true;
  nodes.steps.children = Array.from({length: 5}, () => new Node());
  const posted = [], native = [], listeners = {};
  let earlier = {state: 'ready', found: [folder], error: null, opened: null, backups: []};
  const answers = {
    '/api/session': () => ({token: 't'}),
    '/api/setup': () => ({configured: !newInstall, new_install: newInstall, source: {mode: 'manual', paths: []}, workspaces: [],
      destination: '', revision: 'r', settings: {battery: {}, adapter: {}}}),
    '/api/earlier': () => earlier, '/api/earlier/look': () => earlier,
    '/api/earlier/open': () => (earlier = {...earlier, opened: {name: 'Backups'}, backups: [backup('A'), backup('Old', null, false)]}),
    '/api/earlier/restore': () => (earlier = {...earlier, backups: [backup('A', {state: 'done', id: 'i', folder: 'A'}), backup('Old', null, false)]}),
  };
  const context = vm.createContext({
    console, clearTimeout, setTimeout: (run, delay) => setTimeout(run, delay / 100), Uint8Array, crypto: require('node:crypto').webcrypto,
    document: {getElementById: id => nodes[id], createElement: () => new Node(), createTextNode: value => ({textContent: value})},
    addEventListener: (name, run) => { (listeners[name] ||= []).push(run); },
    webkit: {messageHandlers: {repoHub: {postMessage: value => native.push({...value})}}},
    fetch: async (path, options = {}) => {
      if (fails(path)) throw new Error('Load failed');
      if (options.body) posted.push({path, ...JSON.parse(options.body)});
      return {ok: true, json: async () => structuredClone(answers[path]())};
    },
  });
  for (const file of ['welcome.js', 'setup.js']) vm.runInContext(fs.readFileSync('web/' + file, 'utf8'), context);
  await turn();
  const press = async (action, data = {}) => {
    assert.match(nodes['welcome-list'].innerHTML, new RegExp(`data-action="${action}"`));
    const pressed = {dataset: {action, ...data}};
    nodes['welcome-list'].onclick({target: {closest: () => pressed}});
    await turn();
  };
  const tell = async (name, detail) => { for (const run of listeners[name]) await run({detail}); await turn(); };
  return {nodes, posted, native, press, tell, answers};
}

(async () => {
  const updated = await page(false);
  assert.equal(updated.nodes.welcome.hidden, true, 'An update never asks');
  assert.equal(updated.nodes['setup-form'].hidden, false);
  assert.equal(updated.nodes.back.disabled, true);

  const unanswered = await page(false, path => path === '/api/setup');
  unanswered.nodes.back.onclick();
  assert.equal(unanswered.nodes.welcome.hidden, true, 'Back never asks when the settings could not be loaded');

  let offline = false;
  const interrupted = await page(true, path => offline && path === '/api/earlier');
  const opened = {state: 'ready', found: [folder], error: null, opened: {name: 'Backups', missing: 2}};
  interrupted.answers['/api/earlier/open'] = () => ({...opened, backups: [backup('A', {state: 'running', stage: 'unpacking', percent: 40})]});
  interrupted.answers['/api/earlier'] = () => ({...opened, backups: [backup('A', {state: 'done', id: 'i', folder: 'A'})]});
  await interrupted.press('where');
  offline = true;
  await interrupted.press('open', {index: '0'});
  await new Promise(resolve => setTimeout(resolve, 60));
  assert.equal(interrupted.nodes['welcome-error'].textContent, 'Load failed');
  offline = false;
  await new Promise(resolve => setTimeout(resolve, 100));
  assert.match(text(interrupted.nodes['welcome-list'].innerHTML), /^A Restored .*Not found in this folder 2 backups$/, 'One lost answer does not end the updates');
  assert.equal(interrupted.nodes['welcome-error'].textContent, '');

  const fresh = await page(true);
  const {nodes, native, posted, press, tell} = fresh;
  assert.equal(nodes.welcome.hidden, false);
  assert.equal(nodes['setup-form'].hidden, true);
  await press('setup');
  assert.equal(nodes.welcome.hidden, true);
  assert.equal(nodes['setup-form'].hidden, false);
  assert.equal(nodes.back.disabled, false);
  nodes.back.onclick();
  assert.equal(nodes.welcome.hidden, false, 'Back from the first step returns to the question');
  await press('where');
  await press('open', {index: '0'});
  assert.equal(nodes['welcome-title'].textContent, 'Which folders do you want back?');
  assert.equal(nodes['welcome-main'].textContent, 'Restore all');
  nodes['welcome-main'].onclick();
  await turn();
  assert.deepEqual(posted.at(-1), {path: '/api/earlier/restore', items: [{repo_id: 'A', part: '', backup: 'x'}]});
  await press('show', {index: '0'});
  assert.deepEqual(native.at(-1), {action: 'showRestored', restore_id: 'i'});
  assert.equal(nodes['welcome-main'].textContent, 'Set up backups');

  nodes['welcome-back'].onclick();
  await turn();
  await press('choose');
  const asked = native.at(-1);
  assert.equal(asked.action, 'chooseEarlierBackups');
  await tell('repoHubSetupPicked', {request_id: asked.request_id, cancelled: true, paths: []});
  assert.equal(nodes['welcome-title'].textContent, 'Where are your backups?');
  const pickers = () => native.filter(message => message.action === 'chooseEarlierBackups').length;
  const before = pickers();
  await press('choose');
  await press('choose');
  assert.equal(pickers(), before + 1, 'A second click asks for no second picker, whose answer would never come');
  await tell('repoHubSetupPicked', {request_id: native.at(-1).request_id, cancelled: false, paths: ['/disk/Backups']});
  assert.deepEqual(posted.at(-1), {path: '/api/earlier/open', path: '/disk/Backups'});

  nodes['welcome-back'].onclick();
  await turn();
  await tell('repoHubDrive', drive);
  await press('drive_link');
  const linked = {...drive, accounts: [{id: '1', email: 'a@example.test', connected: true}]};
  await tell('repoHubDrive', {...drive, busy: true, activity: {job: 'link'}});
  await tell('repoHubDrive', linked);
  assert.deepEqual(native.at(-1), {action: 'drive', command: 'find', account: '1'}, 'Linking goes straight on to the copies');
  await tell('repoHubDrive', linked);
  await tell('repoHubDrive', {...linked, busy: true, activity: {job: 'list'}});
  await tell('repoHubDrive', {...linked, busy: true});
  assert.match(nodes['welcome-list'].innerHTML, /Looking for copies/, 'The search has not ended yet');
  await tell('repoHubDrive', {...linked, others: {1: [copy]}});
  nodes['welcome-main'].onclick();
  assert.deepEqual(native.at(-1), {action: 'drive', command: 'restore_all', account: '1'});
  await press('restore', {index: '0'});
  assert.deepEqual(native.at(-1), {action: 'drive', command: 'restore', account: '1', file_id: 'f1'});
  const other = {id: '2', email: 'b@example.test', connected: true};
  const restoring = {...linked, accounts: [...linked.accounts, other], others: {1: [copy]}, busy: true,
    activity: {job: 'restore', file_id: 'f1', stage: 'opening', percent: 45}};
  await tell('repoHubDrive', restoring);
  nodes['welcome-back'].onclick();
  await turn();
  await press('drive_open', {account: '2'});
  assert.match(nodes['welcome-error'].textContent, /current restore/, 'Another account cannot be searched meanwhile');
  assert.equal(nodes['welcome-title'].textContent, 'Where are your backups?');
  await press('drive_open', {account: '1'});
  await tell('repoHubDrive', restoring);
  assert.match(nodes['welcome-list'].innerHTML, /data-action="stop"/, 'Coming back during a restore still offers Stop');
  await tell('repoHubDrive', linked);

  nodes['welcome-back'].onclick();
  await turn();
  await press('drive_open', {account: '1'});
  await tell('repoHubDrive', {...linked, busy: true, activity: {job: 'list'}});
  await tell('repoHubDrive', linked);
  assert.equal(nodes['welcome-title'].textContent, 'Where are your backups?', 'A search that failed goes back');
  console.log('A new install is asked first; an update never is');
})().catch(error => { console.error(error); process.exitCode = 1; });
