// @ts-check
'use strict';
// The parts of the extension that don't need VS Code: finding the tour server, talking
// to it, and turning its route, notes and threads into what the editor shows. Kept
// apart so they can be tested with plain node against a running `tour.py serve`.

const fs = require('fs');
const os = require('os');
const path = require('path');

function cacheDir(override) {
  return override || process.env.REVIEW_TOGETHER_CACHE || path.join(os.homedir(), '.cache', 'review-together');
}

function readTrim(file) {
  try { return fs.readFileSync(file, 'utf8').trim(); } catch { return null; }
}

/** The tour of the last `tour.py init` and the URL its `serve` wrote, if any. */
function discover(override) {
  const dir = readTrim(path.join(cacheDir(override), 'CURRENT'));
  if (!dir) return null;
  const url = readTrim(path.join(dir, 'serve.url'));
  return { dir, url: url ? url.replace(/\/$/, '') : null };
}

class Client {
  /** @param {string} url */
  constructor(url) { this.url = url; }

  async get(p, json = true, timeout = 5000) {
    const r = await fetch(this.url + p, { cache: 'no-store', signal: AbortSignal.timeout(timeout) });
    if (!r.ok) throw Object.assign(new Error(`${p}: HTTP ${r.status}`), { status: r.status });
    return json ? r.json() : r.text();
  }

  async post(p, body) {
    const r = await fetch(this.url + p, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body), signal: AbortSignal.timeout(5000),
    });
    if (!r.ok) throw new Error(`${p}: HTTP ${r.status}`);
  }
}

// A line thread is keyed by the line as Claude reads it in `wait` and passes back to
// `reply --line`: "path:N" on the head side, "base:path:N" on the base side (old path).
function lineKey(side, shownPath, line) {
  return (side === 'base' ? 'base:' : '') + `${shownPath}:${line}`;
}

function parseLineKey(key) {
  const m = /^(base:)?(.*):(\d+)$/.exec(key || '');
  return m ? { side: m[1] ? 'base' : 'head', path: m[2], line: Number(m[3]) } : null;
}

/** The head path of the file a line key names (base keys use the old path). */
function headPathOf(tour, parsed) {
  const f = tour.files.find(x => (parsed.side === 'base' ? x.old_path : x.path) === parsed.path);
  return f ? f.path : null;
}

/** Ids in walking order: the up-front section (if any), then every step. */
function order(tour) {
  return (tour.upfront.length ? ['0'] : []).concat(tour.steps.map(s => s.id));
}

function isUnder(id, parent) {
  return id === parent || id.startsWith(parent + '.');
}

/** A step's fragments; for a parent without lines of its own, those of its subtree. */
function stepFragments(tour, step) {
  if (step.files.length) return step.files;
  return tour.steps.filter(s => isUnder(s.id, step.id)).flatMap(s => s.files);
}

/** The deepest step whose changed lines include this line, or null. */
function stepForLine(tour, side, headPath, line) {
  let best = null;
  for (const s of tour.steps) {
    for (const fr of s.files) {
      if (fr.path !== headPath) continue;
      if (fr[side].some(([a, b]) => a <= line && line <= b) && (!best || s.depth >= best.depth)) best = s;
    }
  }
  return best;
}

/** The overview document, and the 1-based line of each up-front question's heading. */
function overviewDoc(tour) {
  const lines = [`# ${tour.title}`, ''];
  if (tour.url) lines.push(tour.url, '');
  if (tour.overview) lines.push(...tour.overview.split('\n'), '');
  const anchors = {};
  if (tour.upfront.length) {
    lines.push('## Worth judging up front', '',
      'Reply in the thread under a question, or say what to comment. Next (Alt+N) starts the walk.', '');
    tour.upfront.forEach((u, k) => {
      anchors[`0.${k + 1}`] = lines.length + 1;
      lines.push(`### 0.${k + 1} — ${u.title}`, '');
      if (u.body) lines.push(...u.body.split('\n'), '');
    });
  }
  lines.push(`Route: ${tour.order || '?'}, ${tour.steps.length} steps.`, '');
  return { text: lines.join('\n'), anchors };
}

const WHO = { you: 'You', claude: 'Claude', posted: 'Posted' };

function msgComment(m) {
  return { author: WHO[m.who] || m.who, body: m.text };
}

function answers(msgs) {
  return msgs.filter(m => m.who === 'claude' || m.who === 'posted').length;
}

/** A step's thread: its header, Claude's note, then the messages not tied to a line. */
function stepComments(step, note, msgs, isCurrent = false) {
  let head = `**${step.id} — ${step.title}**  (+${step.add} −${step.del})`;
  if (step.why) head += `\n\n${step.why}`;
  if (step.summary) head += '\n\n```text\n' + step.summary + '\n```';
  const out = [{ author: 'Tour', body: head }];
  if (note) out.push({ author: 'Claude', body: note });
  else if (isCurrent) out.push({ author: 'Claude', body: '_writing about this step…_', placeholder: true });
  return out.concat(msgs.map(msgComment));
}

/** Group a step's messages: those on the step itself, and those on each line. */
function splitMessages(msgs) {
  const main = [], lines = new Map();
  for (const m of msgs || []) {
    if (!m.line) { main.push(m); continue; }
    if (!lines.has(m.line)) lines.set(m.line, []);
    lines.get(m.line).push(m);
  }
  return { main, lines };
}

/**
 * Append what the user sent and a "thinking" marker until the server has the message
 * and an answer to it. `p` is {base, you, text}: answers and own messages at send time.
 * Returns [comments, stillPending].
 */
function withPending(p, msgs, comments) {
  if (!p) return [comments, false];
  if (answers(msgs) > p.base) return [comments, false];
  const echoed = msgs.filter(m => m.who === 'you').length > p.you;
  const extra = (echoed ? [] : [{ author: 'You', body: p.text }])
    .concat([{ author: 'Claude', body: '_thinking…_', placeholder: true }]);
  return [comments.concat(extra), true];
}

/** Status-bar mode, as the browser page's dot: on, busy or off. */
function mode(state, pendingCount) {
  if (!state) return 'none';
  if (state.listening) return pendingCount ? 'busy' : 'on';
  return state.busy || pendingCount ? 'busy' : 'off';
}

module.exports = {
  cacheDir, discover, Client, lineKey, parseLineKey, headPathOf, order, isUnder, stepFragments,
  stepForLine, overviewDoc, msgComment, answers, stepComments, splitMessages, withPending, mode,
};
