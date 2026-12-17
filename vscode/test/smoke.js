// Smoke test: the extension against a real `tour.py serve`, with a stand-in `vscode` module.
// Builds a throwaway repo and tour in a temp dir, so it touches no real tour.
//   node review-together/vscode/test/smoke.js
'use strict';
const assert = require('assert');
const cp = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const Module = require('module');

const TOUR = path.resolve(__dirname, '../../scripts/tour.py');
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'rt-smoke-'));
const repo = path.join(tmp, 'repo');
const cache = path.join(tmp, 'cache');
process.env.REVIEW_TOGETHER_CACHE = cache;
const sh = (cmd, cwd = repo) => cp.execSync(cmd, { cwd, env: process.env, encoding: 'utf8', shell: '/bin/bash' });
const sleep = ms => new Promise(r => setTimeout(r, ms));

// ---------------------------------------------------------------- the PR
fs.mkdirSync(repo);
sh('git init -q && git config user.email t@t && git config user.name t');
sh(`seq 1 60 > multi.txt; seq 1 30 > gone.txt; seq 100 140 > old.txt; printf 'p\\nq' > nonl.txt; printf 'a\\nb' > both.txt
    git add -A && git commit -qm base
    sed -i '3s/.*/three/;30d;55a\\inserted' multi.txt; git rm -q gone.txt; git mv old.txt new.txt
    sed -i '20s/.*/changed/' new.txt; printf 'p\\nq\\n' > nonl.txt; printf 'a\\nb\\n' > added.txt; printf 'a\\nc' > both.txt
    git add -A && git commit -qm head`);
sh(`python3 ${TOUR} init HEAD~1...HEAD`);
const dir = fs.readFileSync(path.join(cache, 'CURRENT'), 'utf8').trim();
// hunks: h1 added.txt, h2 both.txt, h3 gone.txt, h4-h6 multi.txt, h7 new.txt, h8 nonl.txt
fs.writeFileSync(path.join(dir, 'plan.json'), JSON.stringify({
  order: 'bottom-up', overview: 'A synthetic PR.',
  upfront: [{ title: 'Delete gone.txt outright?', body: 'Nothing reads it.' }],
  steps: [
    { title: 'multi.txt', why: 'three hunks', steps: [
      { title: 'line 3', refs: ['h4'] },
      { title: 'drop 30, insert after 55', refs: ['h5', 'h6'] }] },
    { title: 'Rename with a change', refs: ['file:new.txt'] },
    { title: 'Deleted file', refs: ['h3'] },
    { title: 'Newline and new file', refs: ['h8', 'h2', 'h1'] },
  ],
}));
assert.match(sh(`python3 ${TOUR} check -d ${dir}`), /plan check OK/);
const server = cp.spawn('python3', [TOUR, 'serve', '-d', dir], { env: process.env, stdio: 'ignore' });

// ------------------------------------------------------- a stand-in vscode
const calls = [], made = [], messages = [], fired = [], closed = [];
let onActive = null;
const registry = new Map();
let tree, provider, status;
class Uri {
  constructor(o) { Object.assign(this, o); }
  static from(o) { return new Uri({ scheme: o.scheme, path: o.path || '', query: o.query || '' }); }
  static parse(s) { return new Uri({ scheme: 'http', path: s, query: '' }); }
  static file(p) { return new Uri({ scheme: 'file', path: p, query: '' }); }
  toString() { return `${this.scheme}:${this.path}${this.query ? '?' + this.query : ''}`; }
}
class EventEmitter {
  constructor() { this.fns = []; this.event = f => { this.fns.push(f); return { dispose() {} }; }; }
  fire(x) { this.fns.forEach(f => f(x)); }
}
class Range { constructor(a, b, c, d) { this.start = { line: a, character: b }; this.end = { line: c, character: d }; } }
class ThemeIcon { constructor(id, color) { this.id = id; this.color = color; } }
ThemeIcon.File = new ThemeIcon('file');
const disposable = { dispose() {} };
const vscode = {
  Uri, EventEmitter, Range, ThemeIcon,
  TreeItem: class { constructor(label, cs) { this.label = label; this.collapsibleState = cs; } },
  TabInputText: class { constructor(uri) { this.uri = uri; } },
  ThemeColor: class { constructor(id) { this.id = id; } },
  MarkdownString: class { constructor(v) { this.value = v; } },
  TreeItemCollapsibleState: { None: 0, Collapsed: 1, Expanded: 2 },
  CommentMode: { Editing: 0, Preview: 1 },
  CommentThreadCollapsibleState: { Collapsed: 0, Expanded: 1 },
  StatusBarAlignment: { Left: 1 }, OverviewRulerLane: { Left: 1 },
  TextEditorRevealType: { InCenterIfOutsideViewport: 2, AtTop: 3 },
  comments: {
    createCommentController: () => ({
      createCommentThread(uri, range, comments) {
        const t = { uri, range, comments, disposed: false, dispose() { this.disposed = true; } };
        made.push(t);
        return t;
      },
      dispose() {},
    }),
  },
  commands: {
    registerCommand(name, fn) { registry.set(name, fn); return disposable; },
    async executeCommand(name, ...args) {
      if (registry.has(name)) return registry.get(name)(...args);
      if (name !== 'setContext') calls.push([name, ...args]);
    },
  },
  window: {
    visibleTextEditors: [],
    showTextDocument: async uri => { calls.push(['showTextDocument', uri]); return { document: { uri }, revealRange() {} }; },
    showInformationMessage: async m => { messages.push(m); },
    showWarningMessage: async m => { messages.push(m); },
    showErrorMessage: async m => { messages.push(m); },
    createStatusBarItem: () => (status = { show() { this.shown = true; }, hide() { this.shown = false; }, dispose() {} }),
    createTextEditorDecorationType: () => disposable,
    registerTreeDataProvider: (id, p) => { tree = p; return disposable; },
    onDidChangeVisibleTextEditors: () => disposable,
    onDidChangeActiveTextEditor: f => { onActive = f; return disposable; },
    tabGroups: { activeTabGroup: { activeTab: null }, close: async t => { closed.push(t); } },
  },
  workspace: {
    getConfiguration: () => ({ get: k => ({ followCurrent: true, cacheDir: '' })[k] }),
    registerTextDocumentContentProvider: (s, p) => { provider = p; p.onDidChange(u => fired.push(u.toString())); return disposable; },
  },
  env: { openExternal: async () => true },
};
const load = Module._load;
Module._load = function (req, ...rest) { return req === 'vscode' ? vscode : load.call(this, req, ...rest); };

// ------------------------------------------------------------------ checks
const live = () => made.filter(t => !t.disposed);
const byLabel = l => live().find(t => t.label === l);
const bodies = t => t.comments.map(c => `${c.author.name}: ${c.body.value}`);
const replyFile = text => { const f = path.join(tmp, `r${Date.now()}.md`); fs.writeFileSync(f, text); return f; };
async function until(what, fn, ms = 5000) {
  for (const end = Date.now() + ms; Date.now() < end; await sleep(100)) if (fn()) return;
  throw new Error(`timed out waiting for: ${what}`);
}
const state = () => {
  try { return JSON.parse(fs.readFileSync(path.join(dir, 'state.json'), 'utf8')); } catch { return { shown: [] }; }
};

let ext;
async function main() {
  await sleep(800);
  ext = require('../extension.js');
  ext.activate({ subscriptions: [] });
  await until('the tour and its threads', () => live().length >= 7);

  // the route in the sidebar
  const top = tree.getChildren();
  assert.deepStrictEqual(top.map(i => i.label),
    ['0  Up front', '1  multi.txt', '2  Rename with a change', '3  Deleted file', '4  Newline and new file']);
  assert.deepStrictEqual(tree.getChildren(top[0]).map(i => i.label), ['0.1  Delete gone.txt outright?']);
  assert.deepStrictEqual(tree.getChildren(top[1]).map(i => i.label), ['1.1  line 3', '1.2  drop 30, insert after 55']);
  assert.deepStrictEqual(tree.getChildren(top[4]).map(i => i.label), ['nonl.txt', 'both.txt', 'added.txt']);

  // one thread per step and per up-front question, each on its step's first changed line
  const where = l => { const t = byLabel(l); return `${t.uri.path}:${t.range.start.line + 1}`; };
  assert.strictEqual(where('1.1 — line 3'), '/head/multi.txt:3');
  assert.strictEqual(where('1.2 — drop 30, insert after 55'), '/base/multi.txt:30');
  assert.strictEqual(where('2 — Rename with a change'), '/head/new.txt:20');
  assert.strictEqual(where('3 — Deleted file'), '/base/gone.txt:1');
  assert.strictEqual(where('4 — Newline and new file'), '/head/nonl.txt:2');
  assert.strictEqual(where('0.1 — Delete gone.txt outright?'), '/tour/Overview.md:9');
  assert.strictEqual(byLabel('1.1 — line 3').comments.length, 1, 'no "writing…" on steps away from the current one');

  // documents: the base side of a renamed file is its old text, rebuilt from the diff
  const t2 = byLabel('2 — Rename with a change');
  const base = await provider.provideTextDocumentContent(Uri.from({ scheme: 'review-together', path: '/base/old.txt', query: 'file=new.txt' }));
  assert.strictEqual(base, sh('git show HEAD~1:old.txt'));
  const head = await provider.provideTextDocumentContent(t2.uri);
  assert.strictEqual(head, sh('git show HEAD:new.txt'));
  const both = await provider.provideTextDocumentContent(Uri.from({ scheme: 'review-together', path: '/base/both.txt', query: 'file=both.txt' }));
  assert.strictEqual(both, 'a\nb', 'no final newline invented when neither side has one');
  // a document that fails to load is loaded again once the server answers
  const missing = Uri.from({ scheme: 'review-together', path: '/head/nope.txt', query: 'file=nope.txt' });
  assert.match(await provider.provideTextDocumentContent(missing), /could not load/);
  await until('failed document re-requested', () => fired.includes(missing.toString()));
  assert.match(await provider.provideTextDocumentContent(Uri.from({ scheme: 'review-together', path: '/tour/Overview.md' })),
    /### 0\.1 — Delete gone\.txt outright\?/);

  // moving: Next from nowhere opens the up-front section, then step 1
  await registry.get('reviewTogether.next')();
  await until('goto 0 recorded', () => state().current === '0');
  assert.strictEqual(calls.at(-1)[0], 'showTextDocument');
  await registry.get('reviewTogether.next')();
  await until('goto 1 recorded', () => state().current === '1');
  const diff = calls.at(-1);
  assert.strictEqual(diff[0], 'vscode.diff');
  assert.strictEqual(diff[1].path, '/base/multi.txt');
  assert.strictEqual(diff[2].path, '/head/multi.txt');
  await registry.get('reviewTogether.goto')('1.2');
  await until('goto 1.2 recorded', () => state().current === '1.2' && state().shown.includes('1.2'));
  assert.strictEqual(calls.at(-1)[4].selection.start.line, 29, 'step 1.2 opens at its deletion');
  assert.strictEqual(byLabel('1.2 — drop 30, insert after 55').collapsibleState, 1, 'current thread expanded');
  assert.strictEqual(byLabel('1.1 — line 3').collapsibleState, 0, 'other threads collapsed');
  assert.match(bodies(byLabel('1.2 — drop 30, insert after 55'))[1], /writing about this step/, 'current step says it is being written');

  // a note written by Claude appears in the step's thread
  fs.mkdirSync(path.join(dir, 'notes'), { recursive: true });
  fs.writeFileSync(path.join(dir, 'notes', '1.2.md'), 'Line 30 goes; `inserted` comes in after 55.');
  await until('note in thread', () => bodies(byLabel('1.2 — drop 30, insert after 55'))[1].startsWith('Claude: Line 30'));

  // replying in a step's thread: pending, then answered
  const t12 = byLabel('1.2 — drop 30, insert after 55');
  await registry.get('reviewTogether.send')({ thread: t12, text: 'why drop 30?' });
  assert.match(bodies(t12).at(-1), /thinking/);
  assert.match(status.text, /working/);
  sh(`python3 ${TOUR} reply -d ${dir} --step 1.2 --file ${replyFile('It was a duplicate.')}`);
  await until('answer in thread', () => bodies(t12).at(-1) === 'Claude: It was a duplicate.');
  assert.deepStrictEqual(bodies(t12).slice(-2), ['You: why drop 30?', 'Claude: It was a duplicate.']);

  // a new thread on a head line: tagged with its line and the step that holds it
  const mine = { uri: Uri.from({ scheme: 'review-together', path: '/head/multi.txt', query: 'file=multi.txt&v=1' }),
                 range: new Range(54, 0, 54, 0), comments: [], dispose() { this.disposed = true; } };
  await registry.get('reviewTogether.send')({ thread: mine, text: 'is this the right place?' });
  assert.strictEqual(mine.label, 'On multi.txt:55 · step 1.2');
  sh(`python3 ${TOUR} reply -d ${dir} --step 1.2 --line multi.txt:55 --file ${replyFile('Yes.')}`);
  await until('line answer', () => mine.comments.length === 2 && mine.comments[1].body.value === 'Yes.');
  assert.ok(!mine.disposed, 'the user-made thread is kept and reused');

  // a new thread on a base line of a deleted file
  const gone = { uri: Uri.from({ scheme: 'review-together', path: '/base/gone.txt', query: 'file=gone.txt&v=1' }),
                 range: new Range(4, 0, 4, 0), comments: [], dispose() { this.disposed = true; } };
  await registry.get('reviewTogether.send')({ thread: gone, text: 'who read this?' });
  assert.strictEqual(gone.label, 'On base:gone.txt:5 · step 3');

  // an up-front question
  await registry.get('reviewTogether.send')({ thread: byLabel('0.1 — Delete gone.txt outright?'), text: 'agreed' });

  // what Claude's listener receives
  const waited = sh(`timeout 5 python3 ${TOUR} wait -d ${dir}`);
  assert.match(waited, /\[at step 1\.2\] why drop 30\?/);
  assert.match(waited, /\[at step 1\.2, line multi\.txt:55\] is this the right place\?/);
  assert.match(waited, /\[at step 3, line base:gone\.txt:5\] who read this\?/);
  assert.match(waited, /\[at step 0\.1\] agreed/);

  // "n" in a reply box moves on, like the page
  await registry.get('reviewTogether.send')({ thread: t12, text: 'n' });
  await until('moved to 2', () => state().current === '2');

  // the browser page shows the line-tagged messages too
  const page = await (await fetch(fs.readFileSync(path.join(dir, 'serve.url'), 'utf8').trim() + '/notes')).json();
  assert.match(page.threads['1.2'], /on <code>multi\.txt:55<\/code>/);

  // moved elsewhere (browser page): the extension follows after its grace period
  await sleep(2100);
  await fetch(fs.readFileSync(path.join(dir, 'serve.url'), 'utf8').trim() + '/goto',
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: '3' }) });
  await until('follow to step 3', () => calls.at(-1)[0] === 'vscode.diff' && calls.at(-1)[2].path === '/head/gone.txt');

  // a side opened on its own (Comments panel) is replaced by the diff, at the same line
  const lone = Uri.from({ scheme: 'review-together', path: '/head/new.txt', query: 'file=new.txt&v=1' });
  const tab = { input: new vscode.TabInputText(lone) };
  vscode.window.tabGroups.activeTabGroup.activeTab = tab;
  await onActive({ document: { uri: lone }, selection: { active: { line: 19 } } });
  await until('diff replaces the lone tab', () => closed.includes(tab) && calls.at(-1)[0] === 'vscode.diff');
  assert.strictEqual(calls.at(-1)[2].path, '/head/new.txt');
  assert.strictEqual(calls.at(-1)[4].selection.start.line, 19);
  vscode.window.tabGroups.activeTabGroup.activeTab = null;

  // the server only takes JSON from its own origin
  const url = new URL(fs.readFileSync(path.join(dir, 'serve.url'), 'utf8').trim());
  const raw = (method, p, headers, body) => new Promise((ok, bad) => {
    const r = require('http').request({ host: '127.0.0.1', port: url.port, method, path: p, headers }, res => { res.resume(); ok(res.statusCode); });
    r.on('error', bad); r.end(body);
  });
  assert.strictEqual(await raw('POST', '/say', { 'Content-Type': 'text/plain' }, '{"text":"x"}'), 415, 'text/plain refused');
  assert.strictEqual(await raw('POST', '/say', { 'Content-Type': 'application/json', Origin: 'https://evil.example' }, '{"text":"x"}'), 403, 'foreign Origin refused');
  assert.strictEqual(await raw('GET', '/state', { Host: 'evil.example:80' }), 403, 'foreign Host refused');
  assert.strictEqual(await raw('GET', '/state', {}), 200);

  // the Overview stays open even without up-front questions
  const plan = JSON.parse(fs.readFileSync(path.join(dir, 'plan.json'), 'utf8'));
  delete plan.upfront;
  fs.writeFileSync(path.join(dir, 'plan.json'), JSON.stringify(plan));
  await until('plan without up-front reloaded', () => tree.getChildren()[0].label === 'Overview');
  await registry.get('reviewTogether.overview')();
  await until('server at the overview', () => state().current === '0');
  await sleep(2600);
  assert.strictEqual(calls.at(-1)[0], 'showTextDocument', 'did not jump back to a step');

  assert.deepStrictEqual(messages.filter(m => !/^Review Together: .* steps\)$/.test(m)), [], 'no warnings or errors');
  console.log('smoke test OK');
}

main().catch(e => { console.error(e); process.exitCode = 1; }).finally(() => {
  if (ext) ext.deactivate();
  server.kill();
  fs.rmSync(tmp, { recursive: true, force: true });
});
