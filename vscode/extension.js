// @ts-check
'use strict';
// Review Together for VS Code: a client of `tour.py serve`, like the browser page. It
// shows each step of the tour in a native diff editor, lists the route in the sidebar,
// and carries Claude's notes and the discussion as comment threads on the diff lines.

const vscode = require('vscode');
const path = require('path');
const M = require('./model');

const SCHEME = 'review-together';
const POLL_MS = 700;
const RETRY_MS = 2500;

/** @type {any} */ let tour = null;      // GET /tour
/** @type {any} */ let state = null;     // GET /state
/** @type {any} */ let notes = { notes: {}, threads: {} };
/** @type {M.Client | null} */ let client = null;
/** @type {{dir: string, url: string | null} | null} */ let conn = null;
/** @type {string | null} */ let current = null;
let localAt = 0, tourVer = null, notesVer = null, docVer = 0, headOid = null, announced = false;
let stopped = false, timer = null;
/** thread key -> {base, you, text} for messages sent and not yet answered */
const pending = new Map();
/** thread key -> {thread, asig, sig} */
const threads = new Map();
/** documents that could not be loaded (uri string -> Uri), to load again later */
const failedDocs = new Map();
const RETRY_DOCS_MS = 5000;
let docsRetriedAt = 0;
const PENDING_MAX_MS = 10 * 60 * 1000;   // a "thinking…" marker gives up after this

/** @type {vscode.CommentController} */ let controller;
/** @type {Tree} */ let tree;
/** @type {Provider} */ let provider;
/** @type {vscode.StatusBarItem} */ let status;
/** @type {vscode.TextEditorDecorationType} */ let deco;

const cfg = () => vscode.workspace.getConfiguration('reviewTogether');

// ------------------------------------------------------------------ documents

function fileByPath(p) {
  return tour && tour.files.find(f => f.path === p);
}

/** The base or head text of a changed file, keyed by its head path. */
function docUri(side, headPath) {
  const f = fileByPath(headPath);
  const shown = side === 'base' && f ? f.old_path : headPath;
  return vscode.Uri.from({
    scheme: SCHEME, path: `/${side}/${shown}`,
    query: `file=${encodeURIComponent(headPath)}&v=${docVer}`,
  });
}

function overviewUri() {
  return vscode.Uri.from({ scheme: SCHEME, path: '/tour/Overview.md', query: `v=${docVer}` });
}

function parseUri(uri) {
  if (uri.scheme !== SCHEME) return null;
  const m = /^\/(head|base|tour)\/(.*)$/.exec(uri.path);
  return m ? { side: m[1], shown: m[2], file: new URLSearchParams(uri.query).get('file') } : null;
}

class Provider {
  constructor() {
    this.emitter = new vscode.EventEmitter();
    this.onDidChange = this.emitter.event;
  }

  async provideTextDocumentContent(uri) {
    const u = parseUri(uri);
    if (!u || !client || !tour) {
      failedDocs.set(uri.toString(), uri);
      return '(no review-together tour is being served)';
    }
    if (u.side === 'tour') return M.overviewDoc(tour).text;
    try {
      const text = await client.get(`/file?side=${u.side}&path=${encodeURIComponent(u.file || '')}`, false, 30000);
      failedDocs.delete(uri.toString());
      return text;
    } catch (e) {
      failedDocs.set(uri.toString(), uri);
      return `(could not load ${u.shown}: ${e.message})`;
    }
  }
}

// ---------------------------------------------------------------- the tour view

class Tree {
  constructor() {
    this.emitter = new vscode.EventEmitter();
    this.onDidChangeTreeData = this.emitter.event;
  }

  refresh() { this.emitter.fire(undefined); }

  getTreeItem(item) { return item; }

  getChildren(el) {
    if (!tour) return [];
    if (!el) {
      const top = tour.steps.filter(s => s.depth === 0).map(s => this.step(s));
      return (tour.overview || tour.upfront.length ? [this.overview()] : []).concat(top);
    }
    if (el.kind === 'overview') return tour.upfront.map((u, k) => this.upfront(u, k + 1));
    if (el.kind === 'step') {
      const s = el.step;
      const files = s.files.length > 1 ? s.files.map((f, i) => this.file(s, f, i)) : [];
      const kids = tour.steps.filter(c => c.depth === s.depth + 1 && c.id.startsWith(s.id + '.'));
      return files.concat(kids.map(c => this.step(c)));
    }
    return [];
  }

  icon(id) {
    if (id === current) return new vscode.ThemeIcon('debug-stackframe', new vscode.ThemeColor('charts.blue'));
    if (state && state.shown.includes(id)) return new vscode.ThemeIcon('pass', new vscode.ThemeColor('testing.iconPassed'));
    return new vscode.ThemeIcon('circle-large-outline');
  }

  overview() {
    const n = tour.upfront.length;
    const it = new vscode.TreeItem(n ? '0  Up front' : 'Overview',
      n ? vscode.TreeItemCollapsibleState.Expanded : vscode.TreeItemCollapsibleState.None);
    Object.assign(it, {
      kind: 'overview', id: 'overview',
      description: n ? `${n} question${n > 1 ? 's' : ''} before the walk` : '',
      iconPath: current === '0' ? this.icon('0') : new vscode.ThemeIcon('book'),
      command: { command: 'reviewTogether.goto', title: 'Open', arguments: ['0'] },
    });
    return it;
  }

  upfront(u, k) {
    const it = new vscode.TreeItem(`0.${k}  ${u.title}`);
    Object.assign(it, {
      kind: 'upfront', id: `upfront:${k}`, iconPath: new vscode.ThemeIcon('question'),
      tooltip: u.body ? new vscode.MarkdownString(u.body) : undefined,
      command: { command: 'reviewTogether.goto', title: 'Open', arguments: ['0', { question: `0.${k}` }] },
    });
    return it;
  }

  step(s) {
    const hasKids = s.files.length > 1 || tour.steps.some(c => c.id.startsWith(s.id + '.'));
    const it = new vscode.TreeItem(`${s.id}  ${s.title}`,
      hasKids ? vscode.TreeItemCollapsibleState.Expanded : vscode.TreeItemCollapsibleState.None);
    Object.assign(it, {
      kind: 'step', step: s, id: `step:${s.id}`,
      description: `+${s.add} −${s.del}` + (s.kind ? ` · ${s.kind}` : ''),
      tooltip: s.why ? new vscode.MarkdownString(s.why) : undefined,
      iconPath: this.icon(s.id),
      command: { command: 'reviewTogether.goto', title: 'Go to step', arguments: [s.id] },
    });
    return it;
  }

  file(s, f, i) {
    const rs = [...f.head.map(([a, b]) => a === b ? `${a}` : `${a}–${b}`),
                ...f.base.map(([a, b]) => `−${a === b ? a : `${a}–${b}`}`)];
    const it = new vscode.TreeItem(path.basename(f.path));
    Object.assign(it, {
      kind: 'file', id: `file:${s.id}:${i}`, resourceUri: vscode.Uri.file(f.path),
      description: `${path.dirname(f.path)}  ${rs.join(', ')}`,
      iconPath: vscode.ThemeIcon.File,
      command: { command: 'reviewTogether.goto', title: 'Open', arguments: [s.id, { file: i }] },
    });
    return it;
  }
}

// ------------------------------------------------------------------- moving

async function goto(id, opts = {}) {
  if (!tour || !client) return;
  current = id;
  localAt = Date.now();
  if (id === '0') {
    client.post('/goto', { id: '0' }).catch(() => {});
    await openOverview(opts.question);
  } else {
    client.post('/goto', { id }).catch(e => vscode.window.showWarningMessage(`Review Together: ${e.message}`));
    if (state && !state.shown.includes(id)) state.shown.push(id);
    await openStep(id, opts.file || 0);
  }
  afterMove();
}

function move(k) {
  if (!tour) return;
  const ids = M.order(tour);
  const i = ids.indexOf(current || '');
  goto(ids[Math.min(Math.max(i < 0 ? 0 : i + k, 0), ids.length - 1)]);
}

async function openOverview(question) {
  const ed = await vscode.window.showTextDocument(overviewUri(), { preview: false });
  const line = question ? M.overviewDoc(tour).anchors[question] : 1;
  if (line) {
    const r = new vscode.Range(line - 1, 0, line - 1, 0);
    ed.revealRange(r, vscode.TextEditorRevealType.AtTop);
  }
}

async function openStep(id, i) {
  const s = tour.steps.find(x => x.id === id);
  if (!s) return;
  const fr = M.stepFragments(tour, s)[s.files.length ? i : 0];
  if (!fr) return;
  const left = docUri('base', fr.path), right = docUri('head', fr.path);
  const line = Math.max(1, fr.reveal || 1) - 1;
  const at = new vscode.Range(line, 0, line, 0);
  const title = `${path.basename(fr.path)} — ${s.id} ${s.title}`;
  await vscode.commands.executeCommand('vscode.diff', left, right, title, { preview: false, selection: at });
  // a deleted file has an empty head: scroll the base side to the step instead
  const base = fr.status === 'deleted' && fr.anchor ? fr.anchor.line - 1 : null;
  for (const ed of vscode.window.visibleTextEditors) {
    const u = ed.document.uri.toString();
    if (u === right.toString()) ed.revealRange(at, vscode.TextEditorRevealType.InCenterIfOutsideViewport);
    if (u === left.toString() && base !== null) {
      ed.revealRange(new vscode.Range(base, 0, base, 0), vscode.TextEditorRevealType.InCenterIfOutsideViewport);
    }
  }
}

function afterMove() {
  tree.refresh();
  syncThreads(true);
  decorate();
  updateStatus();
}

/** Mark the current step's changed lines in whatever diff editors show its files. */
function decorate() {
  const s = tour && tour.steps.find(x => x.id === current);
  const frs = s ? M.stepFragments(tour, s) : [];
  for (const ed of vscode.window.visibleTextEditors) {
    const u = parseUri(ed.document.uri);
    if (!u || u.side === 'tour') continue;
    const ranges = [];
    for (const fr of frs) {
      if (fr.path !== u.file) continue;
      for (const [a, b] of fr[u.side]) ranges.push(new vscode.Range(a - 1, 0, b - 1, 0));
    }
    ed.setDecorations(deco, ranges);
  }
}

/**
 * A side opened on its own (from the Comments panel, or a restored tab) shows no diff:
 * replace it with the diff of its file, at the same line.
 */
async function asDiff(ed) {
  const u = ed && parseUri(ed.document.uri);
  if (!u || u.side === 'tour' || !u.file || !tour) return;
  const tab = vscode.window.tabGroups.activeTabGroup.activeTab;
  if (!tab || !(tab.input instanceof vscode.TabInputText)) return;   // already a diff
  if (tab.input.uri.toString() !== ed.document.uri.toString()) return;
  const line = ed.selection.active.line;
  await vscode.window.tabGroups.close(tab);
  const left = docUri('base', u.file), right = docUri('head', u.file);
  const at = new vscode.Range(line, 0, line, 0);
  await vscode.commands.executeCommand('vscode.diff', left, right, `${path.basename(u.file)} — review`,
    u.side === 'head' ? { preview: false, selection: at } : { preview: false });
  if (u.side === 'base') {
    for (const e of vscode.window.visibleTextEditors) {
      if (e.document.uri.toString() === left.toString()) e.revealRange(at, vscode.TextEditorRevealType.InCenter);
    }
  }
}

// ------------------------------------------------------------------- threads

function toComment(c) {
  return {
    body: new vscode.MarkdownString(c.body),
    mode: vscode.CommentMode.Preview,
    author: { name: c.author },
    contextValue: c.placeholder ? 'placeholder' : 'msg',
  };
}

function ensureThread(key, uri, line, label, comments, live) {
  live.add(key);
  const asig = `${uri.toString()}#${line}`;
  let t = threads.get(key);
  if (t && t.asig !== asig) {
    t.thread.dispose();
    threads.delete(key);
    t = null;
  }
  if (!t) {
    const th = controller.createCommentThread(uri, new vscode.Range(line - 1, 0, line - 1, 0), []);
    th.contextValue = 'rt';
    th.canReply = true;
    th.collapsibleState = vscode.CommentThreadCollapsibleState.Collapsed;
    t = { thread: th, asig, sig: '' };
    threads.set(key, t);
  }
  t.thread.label = label;
  const sig = JSON.stringify(comments);
  if (sig !== t.sig) {
    t.thread.comments = comments.map(toComment);
    t.sig = sig;
  }
}

function pendingFor(key, msgs, comments) {
  const p = pending.get(key);
  if (p && Date.now() - p.at > PENDING_MAX_MS) {   // the answer went elsewhere: stop waiting
    pending.delete(key);
    return comments;
  }
  const [out, still] = M.withPending(p, msgs, comments);
  if (!still) pending.delete(key);
  return out;
}

/** Bring every thread in line with the route, the notes and the server's threads. */
function syncThreads(moved) {
  if (!tour) return;
  const live = new Set();
  for (const s of tour.steps) {
    if (!s.anchor) continue;
    const { main, lines } = M.splitMessages(notes.threads[s.id]);
    const comments = pendingFor(s.id, main, M.stepComments(s, notes.notes[s.id], main, s.id === current));
    ensureThread(s.id, docUri(s.anchor.side, s.anchor.path), s.anchor.line, `${s.id} — ${s.title}`, comments, live);
    for (const [lk, msgs] of lines) {
      const p = M.parseLineKey(lk);
      const headPath = p && M.headPathOf(tour, p);
      if (!p || !headPath) continue;
      const key = `${s.id}|${lk}`;
      ensureThread(key, docUri(p.side, headPath), p.line, `On ${lk} · step ${s.id}`,
        pendingFor(key, msgs, msgs.map(M.msgComment)), live);
    }
  }
  const ov = M.overviewDoc(tour);
  tour.upfront.forEach((u, k) => {
    const id = `0.${k + 1}`;
    const msgs = notes.threads[id] || [];
    const comments = [{ author: 'Up front', body: `**${id} — ${u.title}**` }].concat(msgs.map(M.msgComment));
    ensureThread(id, overviewUri(), ov.anchors[id], `${id} — ${u.title}`, pendingFor(id, msgs, comments), live);
  });
  // a thread the user just started is kept until the server echoes it
  for (const [key, t] of threads) {
    if (!live.has(key) && !pending.has(key)) {
      t.thread.dispose();
      threads.delete(key);
    }
  }
  if (moved) {
    for (const [key, t] of threads) {
      const here = current === '0' ? key.startsWith('0.') : key === current || key.startsWith(`${current}|`);
      t.thread.collapsibleState = here ? vscode.CommentThreadCollapsibleState.Expanded
        : vscode.CommentThreadCollapsibleState.Collapsed;
    }
  }
}

function keyOf(thread) {
  for (const [k, t] of threads) if (t.thread === thread) return k;
  return null;
}

/** The reply box's Send: a message for Claude in that thread's step. */
async function send(reply) {
  const th = reply.thread, text = (reply.text || '').trim();
  if (!text || !tour || !client) return;
  if (/^(n|next)$/i.test(text)) return move(1);
  if (/^(p|back)$/i.test(text)) return move(-1);
  let key = keyOf(th), step, line = null;
  if (key) {
    const bar = key.indexOf('|');
    [step, line] = bar < 0 ? [key, null] : [key.slice(0, bar), key.slice(bar + 1)];
  } else {
    // a new thread the user started on a line of the diff
    const u = parseUri(th.uri);
    if (!u || u.side === 'tour' || !u.file) { th.dispose(); return; }
    const n = th.range ? th.range.start.line + 1 : 1;
    const f = fileByPath(u.file);
    line = M.lineKey(u.side, u.side === 'base' && f ? f.old_path : u.file, n);
    const s = M.stepForLine(tour, u.side, u.file, n);
    step = s ? s.id : (current && current !== '0' ? current : tour.steps[0].id);
    key = `${step}|${line}`;
    const had = threads.get(key);
    if (had && had.thread !== th) {
      th.dispose();
    } else {
      Object.assign(th, { contextValue: 'rt', label: `On ${line} · step ${step}` });
      threads.set(key, { thread: th, asig: `${th.uri.toString()}#${n}`, sig: '' });
    }
  }
  const msgs = (notes.threads[step] || []).filter(m => (m.line || null) === line);
  pending.set(key, { base: M.answers(msgs), you: msgs.filter(m => m.who === 'you').length, text, at: Date.now() });
  syncThreads(false);
  updateStatus();
  try {
    await client.post('/say', line ? { text, step, line } : { text, step });
  } catch (e) {
    pending.delete(key);
    vscode.window.showErrorMessage(`Review Together: could not send — ${e.message}`);
    syncThreads(false);
  }
}

// ------------------------------------------------------------------- polling

function setContext(active) {
  vscode.commands.executeCommand('setContext', 'reviewTogether.active', active);
  vscode.commands.executeCommand('setContext', 'reviewTogether.hasPlan', !!tour);
}

function reset() {
  for (const t of threads.values()) t.thread.dispose();
  threads.clear();
  pending.clear();
  tour = state = null;
  notes = { notes: {}, threads: {} };
  current = tourVer = notesVer = headOid = null;
  announced = false;
  docVer++;
}

async function tick() {
  if (stopped) return;
  let delay = POLL_MS;
  try {
    const c = M.discover(cfg().get('cacheDir') || undefined);
    if (!c || !c.url) throw new Error('no tour server');
    if (!conn || conn.url !== c.url || conn.dir !== c.dir) {
      reset();
      conn = c;
      client = new M.Client(c.url);
    }
    const s = await /** @type {M.Client} */ (client).get('/state');
    state = s;
    if (failedDocs.size && tour && Date.now() - docsRetriedAt > RETRY_DOCS_MS) {
      docsRetriedAt = Date.now();
      const uris = [...failedDocs.values()];
      failedDocs.clear();
      for (const u of uris) provider.emitter.fire(u);   // VS Code asks for the content again
    }
    if (s.version !== tourVer) {
      try {
        tour = await /** @type {M.Client} */ (client).get('/tour');
      } catch (e) {
        if (e.status !== 404) throw e;
        tour = null;   // no plan yet
      }
      tourVer = s.version;
      if (tour && tour.head !== headOid) {
        if (headOid) docVer++;   // the PR moved: reload every document under new URIs
        headOid = tour.head;
      }
      if (tour) provider.emitter.fire(overviewUri());
      tree.refresh();
      syncThreads(false);
    }
    if (s.notes_ver !== notesVer) {
      notes = await /** @type {M.Client} */ (client).get('/notes?raw=1');
      notesVer = s.notes_ver;
      syncThreads(false);
    }
    if (s.current !== current && Date.now() - localAt > 2000) {
      // moved elsewhere (the browser page, or Claude running `show`): follow
      const was = current;
      current = s.current;
      if (tour && current && was !== null && cfg().get('followCurrent')) {
        if (current === '0') await openOverview(); else await openStep(current, 0);
      }
      afterMove();
    }
    if (tour && !announced) announce();
    setContext(true);
  } catch (e) {
    delay = RETRY_MS;
    state = null;
    setContext(false);
  }
  updateStatus();
  if (!stopped) timer = setTimeout(tick, delay);
}

async function announce() {
  announced = true;
  const where = current ? (current === '0' ? 'the up-front questions' : `step ${current}`) : 'the start';
  const pick = await vscode.window.showInformationMessage(
    `Review Together: ${tour.title} (${tour.steps.length} steps)`, current ? `Resume at ${where}` : 'Start');
  if (pick) goto(current || M.order(tour)[0]);
}

function updateStatus() {
  const m = M.mode(state, pending.size);
  if (m === 'none') { status.hide(); return; }
  const [text, tip] = {
    on: ['$(circle-filled) Claude is listening', 'Type in a thread on the diff; Alt+N / Alt+P move through the tour'],
    busy: ['$(loading~spin) Claude is working…', 'Your message reached Claude'],
    off: ['$(circle-outline) Claude is not listening', 'Nothing is waiting for the page: reply in the terminal'],
  }[m];
  status.text = text;
  status.tooltip = tip;
  status.color = m === 'on' ? new vscode.ThemeColor('testing.iconPassed') : undefined;
  status.show();
}

// ------------------------------------------------------------------ activate

function activate(context) {
  provider = new Provider();
  tree = new Tree();
  controller = vscode.comments.createCommentController('review-together', 'Review Together');
  controller.options = { prompt: 'Reply to Claude, or say what to comment…', placeHolder: 'Message for Claude' };
  controller.commentingRangeProvider = {
    provideCommentingRanges(doc) {
      const u = parseUri(doc.uri);
      if (!u || u.side === 'tour' || doc.lineCount === 0) return [];
      return [new vscode.Range(0, 0, doc.lineCount - 1, 0)];
    },
  };
  status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 100);
  status.command = 'reviewTogether.steps.focus';
  deco = vscode.window.createTextEditorDecorationType({
    isWholeLine: true,
    borderWidth: '0 0 0 3px', borderStyle: 'solid', borderColor: new vscode.ThemeColor('focusBorder'),
    overviewRulerColor: new vscode.ThemeColor('focusBorder'), overviewRulerLane: vscode.OverviewRulerLane.Left,
  });
  const cmd = (name, fn) => vscode.commands.registerCommand(`reviewTogether.${name}`, fn);
  context.subscriptions.push(
    vscode.workspace.registerTextDocumentContentProvider(SCHEME, provider),
    vscode.window.registerTreeDataProvider('reviewTogether.steps', tree),
    controller, status, deco,
    vscode.window.onDidChangeVisibleTextEditors(decorate),
    vscode.window.onDidChangeActiveTextEditor(ed => { asDiff(ed).catch(() => {}); }),
    cmd('next', () => move(1)),
    cmd('back', () => move(-1)),
    cmd('goto', (id, opts) => goto(id, opts)),
    cmd('overview', () => goto('0')),
    cmd('send', send),
    cmd('cancelThread', thread => { if (thread && !keyOf(thread)) thread.dispose(); }),
    cmd('openBrowser', () => conn && conn.url && vscode.env.openExternal(vscode.Uri.parse(conn.url + '/'))),
    cmd('refresh', () => {
      tourVer = notesVer = null;
      docVer++;   // new URIs: every document and thread is loaded again
      if (current && current !== '0') openStep(current, 0); else if (current === '0') openOverview();
    }),
    { dispose: () => { stopped = true; clearTimeout(timer); } },
  );
  setContext(false);
  tick();
}

function deactivate() {
  stopped = true;
  clearTimeout(timer);
}

module.exports = { activate, deactivate };
