#!/usr/bin/env python3
"""tour.py — state and coverage keeper for the review-together skill.

A PR diff is cut into hunks with short ids (h1, h2, ...). Claude writes a plan
(plan.json) that orders those hunks — or line ranges inside them — into a tree
of steps. This script guarantees that the plan covers every changed line, prints
each step's lines exactly as they appear in the diff, records which steps have
been shown, serves a live browser view, and posts inline PR comments anchored to
the right diff line.

Commands (run `tour.py <cmd> -h` for options):
  init TARGET        fetch a PR (number/URL/branch) or a git range A...B
  index [--full]     list hunks; --full prints every line numbered
  check              validate plan.json: every changed line covered exactly once
  outline            numbered step tree with sizes and progress
  show STEP          print a step's diff (and mark it shown)
  status             coverage of what has been shown so far
  locate PATH LINE   which hunk/step holds a file line (for review findings)
  comment REF        post an inline PR comment on hunk line(s)
  serve              live browser view that follows `show`

State lives in ~/.cache/review-together/<repo>-<pr>/ (printed by init). Every
command takes -d DIR; without it, the directory of the last `init` is used.
"""
import argparse
import difflib
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CACHE = Path(os.environ.get("REVIEW_TOGETHER_CACHE", Path.home() / ".cache" / "review-together"))
CURRENT = CACHE / "CURRENT"
LEAF_WARN = 30  # changed lines in one step before `check` suggests splitting (aim for ~25)


# ----------------------------------------------------------------- utilities

def die(msg, code=1):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def run(cmd, check=True):
    p = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if check and p.returncode != 0:
        die(f"`{' '.join(cmd)}` failed:\n{p.stderr.strip()}")
    return p


def load(path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text())


def save(path, obj):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False))
    tmp.replace(path)


def resolve_dir(d):
    if d:
        return Path(d).expanduser()
    if CURRENT.exists():
        return Path(CURRENT.read_text().strip())
    die("no tour directory: pass -d DIR or run `init` first")


# ------------------------------------------------------------- diff parsing

def _unquote(p):
    p = p.strip()
    if p.startswith('"') and p.endswith('"'):
        p = p[1:-1].encode().decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
    return p


def _strip_prefix(p):
    p = _unquote(p)
    if p == "/dev/null":
        return None
    return p[2:] if p[:2] in ("a/", "b/") else p


HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")


def parse_diff(text):
    """Return (files, hunks). Each changed line is a (+|-|meta) entry of a hunk."""
    files, hunks = [], {}
    cur = None
    hunk = None
    o = n = 0

    def new_file(line):
        m = re.match(r'^diff --git (?:"?a/)(.*?)"? (?:"?b/)(.*?)"?$', line)
        a, b = (m.group(1), m.group(2)) if m else (None, None)
        return {"path": b or a, "old_path": a, "status": "modified", "notes": [], "hunks": []}

    def close_file():
        if cur is None:
            return
        if not cur["hunks"]:
            # A change with no hunk (rename, mode, binary, empty file) still needs showing.
            hid = f"h{len(hunks) + 1}"
            desc = "; ".join(cur["notes"]) or cur["status"]
            hunks[hid] = {"id": hid, "path": cur["path"], "header": "", "section": "",
                          "lines": [{"t": "meta", "s": desc, "o": None, "n": None}]}
            cur["hunks"].append(hid)

    for raw in text.splitlines():
        if raw.startswith("diff --git "):
            close_file()
            cur = new_file(raw)
            files.append(cur)
            hunk = None
            continue
        if cur is None:
            continue
        if hunk is None or not (raw[:1] in (" ", "+", "-", "\\") or raw == ""):
            # file header region (also re-entered after a hunk when a header-ish line appears)
            if raw.startswith("@@"):
                m = HUNK_RE.match(raw)
                if not m:
                    die(f"unparseable hunk header: {raw}")
                o, n = int(m.group(1)), int(m.group(3))
                hid = f"h{len(hunks) + 1}"
                hunk = {"id": hid, "path": cur["path"], "header": raw, "section": m.group(5),
                        "lines": []}
                hunks[hid] = hunk
                cur["hunks"].append(hid)
                continue
            if raw.startswith("new file mode"):
                cur["status"] = "added"; cur["notes"].append("new file")
            elif raw.startswith("deleted file mode"):
                cur["status"] = "deleted"; cur["notes"].append("deleted file")
            elif raw.startswith("rename from "):
                cur["status"] = "renamed"; cur["old_path"] = _unquote(raw[12:])
            elif raw.startswith("rename to "):
                cur["path"] = _unquote(raw[10:])
                cur["notes"].append(f"renamed from {cur['old_path']}")
            elif raw.startswith("similarity index"):
                cur["notes"].append(raw)
            elif raw.startswith("old mode"):
                cur["notes"].append(raw)
            elif raw.startswith("new mode"):
                cur["notes"].append(raw)
                if cur["status"] == "modified":
                    cur["status"] = "mode"
            elif raw.startswith("Binary files") or raw.startswith("GIT binary patch"):
                cur["status"] = "binary"; cur["notes"].append("binary file changed")
            elif raw.startswith("--- "):
                p = _strip_prefix(raw[4:])
                if p:
                    cur["old_path"] = p
            elif raw.startswith("+++ "):
                p = _strip_prefix(raw[4:])
                if p:
                    cur["path"] = p
                else:
                    cur["path"] = cur["old_path"]
            continue
        t = raw[:1] if raw else " "
        s = raw[1:]
        if t == "\\":
            hunk["lines"].append({"t": "\\", "s": raw, "o": None, "n": None})
        elif t == " ":
            hunk["lines"].append({"t": " ", "s": s, "o": o, "n": n}); o += 1; n += 1
        elif t == "-":
            hunk["lines"].append({"t": "-", "s": s, "o": o, "n": n}); o += 1
        elif t == "+":
            hunk["lines"].append({"t": "+", "s": s, "o": o, "n": n}); n += 1
    close_file()
    for f in files:
        for hid in f["hunks"]:
            hunks[hid]["path"] = f["path"]
            hunks[hid]["old_path"] = f["old_path"]
            hunks[hid]["status"] = f["status"]
    return files, hunks


def changed(line):
    return line["t"] in ("+", "-", "meta")


def counts(hunks, keys):
    a = d = m = 0
    for hid, i in keys:
        t = hunks[hid]["lines"][i]["t"]
        a += t == "+"; d += t == "-"; m += t == "meta"
    return a, d, m


# ---------------------------------------------------------------- the plan

def parse_ref(ref, files, hunks):
    """'h12' | 'h12:3-9,15' | 'file:PATH' -> list of (hid, 0-based line index)."""
    ref = ref.strip()
    if ref.startswith("file:"):
        path = ref[5:]
        fs = [f for f in files if f["path"] == path or f["old_path"] == path]
        if not fs:
            raise ValueError(f"no changed file {path!r}")
        return [(hid, i) for f in fs for hid in f["hunks"] for i in range(len(hunks[hid]["lines"]))]
    m = re.fullmatch(r"(h\d+)(?::(.+))?", ref)
    if not m or m.group(1) not in hunks:
        raise ValueError(f"unknown ref {ref!r}")
    hid, spec = m.group(1), m.group(2)
    nlines = len(hunks[hid]["lines"])
    if not spec:
        return [(hid, i) for i in range(nlines)]
    out = []
    for part in spec.split(","):
        a, _, b = part.partition("-")
        a = int(a); b = int(b) if b else a
        if not (1 <= a <= b <= nlines):
            raise ValueError(f"{ref!r}: range {part} outside 1-{nlines}")
        out += [(hid, i) for i in range(a - 1, b)]
    return out


def number_steps(steps, prefix=""):
    """Flatten the plan tree in tour order, assigning 1, 1.1, 1.2, 2, ..."""
    flat = []
    for k, st in enumerate(steps, 1):
        sid = f"{prefix}{k}"
        st["_id"] = sid
        st["_depth"] = sid.count(".")
        flat.append(st)
        flat += number_steps(st.get("steps", []), sid + ".")
    return flat


def load_plan(d, files, hunks, strict=False):
    plan = load(d / "plan.json")
    if plan is None:
        die(f"no plan at {d / 'plan.json'} — write one first (see SKILL.md)")
    flat = number_steps(plan.get("steps", []))
    errors = []
    for st in flat:
        keys = []
        for r in st.get("refs", []):
            try:
                keys += parse_ref(r, files, hunks)
            except (ValueError, TypeError) as e:
                errors.append(f"step {st['_id']}: {e}")
        st["_keys"] = keys
    if errors and strict:
        die("\n".join(errors))
    return plan, flat, errors


def all_changed(files, hunks):
    return [(hid, i) for f in files for hid in f["hunks"]
            for i, l in enumerate(hunks[hid]["lines"]) if changed(l)]


def step_changed(st, hunks):
    seen, out = set(), []
    for k in st["_keys"]:
        if k not in seen and changed(hunks[k[0]]["lines"][k[1]]):
            seen.add(k); out.append(k)
    return out


def subtree_changed(flat, idx, hunks):
    st = flat[idx]
    keys = list(step_changed(st, hunks))
    for nxt in flat[idx + 1:]:
        if not nxt["_id"].startswith(st["_id"] + "."):
            break
        keys += step_changed(nxt, hunks)
    return keys


# ------------------------------------------------------------- rendering

def fragments(st, hunks, context=2):
    """Group a step's selected lines into displayable segments.

    Yields (hid, segment) where segment is a list of line indices to print: the
    selected lines plus up to `context` neighbouring unchanged lines, never
    borrowing another step's changed lines. Segments keep the order of refs.
    """
    order, sel = [], {}
    for hid, i in st["_keys"]:
        if hid not in sel:
            sel[hid] = set(); order.append(hid)
        sel[hid].add(i)
    for hid in order:
        lines = hunks[hid]["lines"]
        chosen = set(sel[hid])
        for i in sorted(sel[hid]):
            for step in (-1, 1):
                j, c = i + step, 0
                while 0 <= j < len(lines) and c < context and j not in sel[hid]:
                    if lines[j]["t"] == " ":
                        chosen.add(j); c += 1; j += step
                    elif lines[j]["t"] == "\\":
                        j += step
                    else:
                        break
        # "\ No newline" travels with the line before it
        for i in list(chosen):
            if i + 1 < len(lines) and lines[i + 1]["t"] == "\\":
                chosen.add(i + 1)
        idx = sorted(chosen)
        seg = []
        for i in idx:
            if seg and i != seg[-1] + 1:
                yield hid, seg
                seg = []
            seg.append(i)
        if seg:
            yield hid, seg


def seg_header(hunk, seg):
    lines = [hunk["lines"][i] for i in seg]
    real = [l for l in lines if l["t"] in (" ", "+", "-")]
    if not real:
        return None
    oc = sum(l["t"] in (" ", "-") for l in real)
    nc = sum(l["t"] in (" ", "+") for l in real)
    sec = f" {hunk['section']}" if hunk.get("section") else ""
    return f"@@ -{real[0]['o']},{oc} +{real[0]['n']},{nc} @@{sec}"


def render_step_diff(st, hunks):
    out, last_path = [], None
    for hid, seg in fragments(st, hunks):
        h = hunks[hid]
        n = len(h["lines"])
        span = f"lines {seg[0] + 1}-{seg[-1] + 1} of {n}" if (seg[0], seg[-1]) != (0, n - 1) else "whole hunk"
        if h["path"] != last_path:
            old = h.get("old_path") or h["path"]
            out.append(f"--- a/{old}" if h.get("status") != "added" else "--- /dev/null")
            out.append(f"+++ b/{h['path']}" if h.get("status") != "deleted" else "+++ /dev/null")
            last_path = h["path"]
        hdr = seg_header(h, seg)
        if hdr:
            out.append(f"{hdr}   [{hid} {span}]")
        for i in seg:
            l = h["lines"][i]
            if l["t"] == "meta":
                out.append(f"# {h['path']}: {l['s']}   [{hid}]")
            elif l["t"] == "\\":
                out.append(l["s"])
            else:
                out.append(l["t"] + l["s"])
    return "\n".join(out)




# ------------------------------------------- mechanical changes and data files
#
# Two step kinds let a large, uniform change be reviewed by its rule instead of line by
# line, without giving up the guarantee that nothing passes unexamined:
#   "kind": "mechanical" — "rules": [{"from": ..., "to": ..., "regex": false}], optional
#       "ignore_indent": true. Every removed line, rewritten by the rules, must equal an
#       added line of the step (renames, signature propagation, code moved between
#       places). Such pairs are *proved* and listed by location; every line no rule
#       explains is an exception, shown in full.
#   "kind": "data" — tables, fixtures, generated files: summarised (counts, keys, a
#       sample), with the full diff in a side file and folded on the browser page.
#       `status` reports these lines as summarized, not shown.

DATA_EXT = {".csv", ".tsv", ".dat", ".json", ".obj", ".stl", ".gfc", ".sp3", ".npy", ".bin"}
TABLE_EXT = {".toml", ".xml", ".yaml", ".yml", ".txt"}
SAMPLE_LINES = 6
DATA_SHOW_ALL = 12   # a data step this small is shown whole, so it counts as shown


def apply_rules(text, rules):
    for r in rules or []:
        if r.get("regex"):
            text = re.sub(r["from"], r["to"], text)
        else:
            text = text.replace(r["from"], r["to"])
    return text


def match_lines(a, b):
    """Pair equal entries of a and b, preferring long runs; returns [(i, j)], each used once."""
    pos = {}
    for j, t in enumerate(b):
        pos.setdefault(t, []).append(j)
    used = [False] * len(b)
    pairs, i, expect = [], 0, 0
    while i < len(a):
        best_len, best_j = 0, None
        for j in sorted(pos.get(a[i], ()), key=lambda j: abs(j - expect))[:200]:
            if used[j]:
                continue
            n = 0
            while i + n < len(a) and j + n < len(b) and not used[j + n] and a[i + n] == b[j + n]:
                n += 1
            if n > best_len:
                best_len, best_j = n, j
        if best_len:
            for n in range(best_len):
                used[best_j + n] = True
                pairs.append((i + n, best_j + n))
            i += best_len
            expect = best_j + best_len
        else:
            i += 1
    return pairs


def _norm(indent):
    return (lambda t: t.strip()) if indent else (lambda t: t.rstrip())


_TRIVIAL_WORDS = {"end", "else", "begin", "try", "catch", "finally", "do", "then", "fi", "done",
                  "pass", "return", "break", "continue", "end)", "end,", "end;"}


def _trivial(text):
    t = text.strip()
    return not t or t in _TRIVIAL_WORDS or re.fullmatch(r"[\W_]+", t) is not None


def mechanical(st, hunks):
    """(pairs, exceptions, by_rule): proved (minus_key, plus_key) pairs and unexplained keys."""
    keys = step_changed(st, hunks)
    L = lambda k: hunks[k[0]]["lines"][k[1]]
    minus = [k for k in keys if L(k)["t"] == "-"]
    plus = [k for k in keys if L(k)["t"] == "+"]
    norm, rules = _norm(st.get("ignore_indent")), st.get("rules", [])
    a = [norm(apply_rules(L(k)["s"], rules)) for k in minus]
    b = [norm(L(k)["s"]) for k in plus]
    pairs = [(minus[i], plus[j]) for i, j in match_lines(a, b)]
    # A blank line or a lone `end` matches one almost anywhere: it counts as proved only when it
    # travelled with real code (a non-trivial pair within 3 lines on both sides), else it is shown.
    real = [(m, q) for m, q in pairs if not _trivial(L(m)["s"])]
    near = lambda x, y: x[0] == y[0] and abs(x[1] - y[1]) <= 3
    pairs = [(m, q) for m, q in pairs
             if not _trivial(L(m)["s"]) or any(near(m, m2) and near(q, q2) for m2, q2 in real)]
    matched = {k for p in pairs for k in p}
    by_rule = sum(norm(L(m)["s"]) != norm(L(q)["s"]) for m, q in pairs)
    return pairs, [k for k in keys if k not in matched], by_rule


def compress(nums):
    nums = sorted(set(nums))
    out, start, prev = [], None, None
    for x in nums + [None]:
        if x is not None and prev is not None and x == prev + 1:
            prev = x
            continue
        if start is not None:
            out.append(f"{start}" if start == prev else f"{start}-{prev}")
        start = prev = x
    return ", ".join(out)


def pair_blocks(pairs, hunks):
    """Group consecutive proved pairs into (src_hid, dst_hid, [pairs]) blocks."""
    blocks = []
    for m, q in pairs:
        if blocks:
            sh, dh, ps = blocks[-1]
            pm, pq = ps[-1]
            if sh == m[0] and dh == q[0] and m[1] > pm[1] and q[1] > pq[1] \
                    and m[1] - pm[1] <= 3 and q[1] - pq[1] <= 3:
                ps.append((m, q))
                continue
        blocks.append((m[0], q[0], [(m, q)]))
    return blocks


def render_mechanical(st, hunks):
    pairs, exc, by_rule = mechanical(st, hunks)
    total = len(step_changed(st, hunks))
    proved = 2 * len(pairs)
    L = lambda k: hunks[k[0]]["lines"][k[1]]
    out = []
    rules = st.get("rules", [])
    for r in rules:
        out.append(f"Rule: `{r['from']}` → `{r['to']}`" + ("  (regex)" if r.get("regex") else ""))
    if not rules:
        out.append("No rewrite rule: removed lines must reappear unchanged (moved or re-added).")
    if st.get("ignore_indent"):
        out.append("Indentation ignored when comparing.")
    reindented = sum(L(m)["s"].rstrip() != L(q)["s"].rstrip() and L(m)["s"].strip() == L(q)["s"].strip()
                     for m, q in pairs)
    out.append(f"Proved: {proved} of {total} changed lines ({len(pairs)} removed/added pairs: "
               f"{by_rule} rewritten by the rules, {len(pairs) - by_rule} identical"
               + (f", {reindented} of them re-indented" if st.get("ignore_indent") else "") + ").")
    inplace, moved = {}, []
    for sh, dh, ps in pair_blocks(pairs, hunks):
        src, dst = hunks[sh]["path"], hunks[dh]["path"]
        if sh == dh:
            inplace.setdefault(dst, []).extend(L(q)["n"] for _, q in ps)
        else:
            o = [L(m)["o"] for m, _ in ps]; n = [L(q)["n"] for _, q in ps]
            moved.append(f"  {src}:{min(o)}-{max(o)} → {dst}:{min(n)}-{max(n)}  ({len(ps)} lines)")
    if inplace:
        out.append("Rewritten in place (new line numbers):")
        out += [f"  {path}: {compress(ns)}" for path, ns in inplace.items()]
    if moved:
        out.append("Moved (old location → new location):")
        out += moved
    out.append(f"Exceptions: {len(exc)} changed lines no rule explains" +
               (" — shown in full below." if exc else " — none."))
    return "\n".join(out), exc


def _delim(path, sample):
    """The field separator: the candidate that splits every sample line the same number of times."""
    if Path(path).suffix.lower() == ".toml":
        return "="
    best = None
    for c in (",", ";", "\t", "|"):
        ns = {t.count(c) for t in sample if t.strip()}
        if len(ns) == 1 and next(iter(ns)) > 0 and (best is None or next(iter(ns)) > best[1]):
            best = (c, next(iter(ns)))
    return best[0] if best else None


def git(meta):
    """git, run in the tour's repo (recorded by init; older tours: the current folder)."""
    return ["git"] + (["-C", meta["repo_dir"]] if meta.get("repo_dir") else [])


def head_text(meta, path):
    oid = meta.get("headRefOid")
    if not oid or not (meta.get("kind") == "range" or meta.get("local_head")):
        return None
    p = run(git(meta) + ["show", f"{oid}:{path}"], check=False)
    return p.stdout if p.returncode == 0 else None


def render_data(st, hunks, meta):
    keys = step_changed(st, hunks)
    L = lambda k: hunks[k[0]]["lines"][k[1]]
    by_file = {}
    for k in keys:
        by_file.setdefault(hunks[k[0]]["path"], []).append(k)
    out, sample = [], []
    for path, ks in by_file.items():
        ad = sum(L(k)["t"] == "+" for k in ks); dl = sum(L(k)["t"] == "-" for k in ks)
        st_ = hunks[ks[0][0]].get("status", "modified")
        line = f"{path}  ({st_}, +{ad} −{dl})"
        text = head_text(meta, path) if st_ not in ("deleted", "binary") else None
        if st_ == "binary" and meta.get("headRefOid"):
            sz = run(git(meta) + ["cat-file", "-s", f"{meta['headRefOid']}:{path}"], check=False)
            if sz.returncode == 0:
                line += f", {int(sz.stdout):,} bytes at head"
        d = _delim(path, [L(k)["s"] for k in ks[:50]])
        if text is not None:
            rows = text.splitlines()
            line += f", {len(rows)} lines at head"
            if d and d != "=" and rows:
                line += f"; {rows[0].count(d) + 1} columns: {rows[0][:160]}"
        out.append(line)
        split = (lambda t: t.split(d, 1)[0].strip()) if d else (lambda t: (t.split() or [""])[0])
        rem = {split(L(k)["s"]): k for k in ks if L(k)["t"] == "-" and L(k)["s"].strip()}
        add = {split(L(k)["s"]): k for k in ks if L(k)["t"] == "+" and L(k)["s"].strip()}
        n_rem = sum(L(k)["t"] == "-" and bool(L(k)["s"].strip()) for k in ks)
        n_add = sum(L(k)["t"] == "+" and bool(L(k)["s"].strip()) for k in ks)
        keyed = (rem or add) and len(rem) >= 0.8 * n_rem and len(add) >= 0.8 * n_add
        if keyed:
            rs, as_ = set(rem), set(add)
            ex = lambda xs: ", ".join(sorted(xs)[:4]) + (" …" if len(xs) > 4 else "")
            out.append(f"  by first field: {len(as_ - rs)} added ({ex(as_ - rs)}), "
                       f"{len(rs - as_)} removed ({ex(rs - as_)}), {len(rs & as_)} changed "
                       f"({ex(rs & as_)})")
            both = sorted(rs & as_)
            if d and d != "=" and both:
                header = (text.splitlines()[0] if text else "").split(d)
                cols = {}
                for key in both:
                    f0, f1 = L(rem[key])["s"].split(d), L(add[key])["s"].split(d)
                    for c in range(max(len(f0), len(f1))):
                        if (f0[c] if c < len(f0) else None) != (f1[c] if c < len(f1) else None):
                            cols[c] = cols.get(c, 0) + 1
                name = lambda c: header[c] if c < len(header) and header[c] else f"#{c + 1}"
                top = sorted(cols.items(), key=lambda x: -x[1])
                out.append(f"  columns changed in those {len(both)} rows: "
                           + ", ".join(f"{name(c)} ({n})" for c, n in top[:10])
                           + (f", and {len(top) - 10} more" if len(top) > 10 else ""))
            pick = [rem[k_] for k_ in both[:2]] + [add[k_] for k_ in both[:2]]
            pick += [add[k_] for k_ in sorted(as_ - rs)[:2]] + [rem[k_] for k_ in sorted(rs - as_)[:2]]
            sample += sorted(pick, key=lambda k_: (k_[0], k_[1]))
        else:
            half = SAMPLE_LINES // 2
            sample += ks[:half] + ks[-half:] if len(ks) > SAMPLE_LINES else ks
    if len(keys) <= DATA_SHOW_ALL:
        sample = keys
    return "\n".join(out), list(dict.fromkeys(sample))


# -------------------------------------------------------------- commands

def cmd_init(a):
    target = a.target
    rng = ".." in target and not target.startswith("http")
    if rng:
        diff = run(["git", "diff", "--find-renames", "--no-color", "--no-ext-diff", target]).stdout
        top = run(["git", "rev-parse", "--show-toplevel"]).stdout.strip()
        base, _, head = target.partition("...") if "..." in target else target.partition("..")
        head_oid = run(["git", "rev-parse", head or "HEAD"]).stdout.strip()
        meta = {"kind": "range", "range": target, "title": f"{Path(top).name} {target}",
                "headRefOid": head_oid, "body": ""}
        slug = f"{Path(top).name}-{re.sub(r'[^A-Za-z0-9]+', '_', target)}"
    else:
        fields = ("number,url,title,body,author,state,isDraft,baseRefName,headRefName,headRefOid,"
                  "additions,deletions,changedFiles,closingIssuesReferences,commits")
        p = run(["gh", "pr", "view", target, "--json", fields], check=False)
        if p.returncode != 0:
            p = run(["gh", "pr", "view", target, "--json", fields.replace(",closingIssuesReferences", "")])
        meta = json.loads(p.stdout)
        meta["kind"] = "pr"
        m = re.match(r"https://github.com/([^/]+)/([^/]+)/pull/(\d+)", meta["url"])
        meta["owner"], meta["repo"] = m.group(1), m.group(2)
        meta["commits"] = [{"oid": c["oid"][:9], "headline": c["messageHeadline"]}
                           for c in meta.get("commits", [])]
        slug = f"{meta['owner']}-{meta['repo']}-{meta['number']}"
        if not (CACHE / slug).exists() and (CACHE / f"{meta['repo']}-{meta['number']}" / "meta.json").exists():
            slug = f"{meta['repo']}-{meta['number']}"   # a tour started before the owner was in the name
        # Make the head commit readable locally (git show <oid>:<path>) without touching
        # FETCH_HEAD, which parallel sessions overwrite.
        remotes = run(["git", "remote", "-v"], check=False).stdout
        meta["local_head"] = False
        remote = None
        if f"{meta['owner']}/{meta['repo']}".lower() in remotes.lower():
            remote = next((l.split()[0] for l in remotes.splitlines()
                           if f"{meta['owner']}/{meta['repo']}".lower() in l.lower()), "origin")
            run(["git", "fetch", "-q", remote,
                 f"+pull/{meta['number']}/head:refs/review-together/pr-{meta['number']}"], check=False)
            meta["local_head"] = run(["git", "cat-file", "-e", meta["headRefOid"]], check=False).returncode == 0
        p = run(["gh", "pr", "diff", meta["url"], "--color", "never"], check=False)
        if p.returncode == 0:
            diff = p.stdout
        elif meta["local_head"]:
            # GitHub refuses very large diffs: make the same three-dot diff locally
            base_ref = f"refs/review-together/base-{meta['number']}"
            run(["git", "fetch", "-q", remote, f"+refs/heads/{meta['baseRefName']}:{base_ref}"])
            diff = run(["git", "diff", "--find-renames", "--no-color", "--no-ext-diff",
                        f"{base_ref}...{meta['headRefOid']}"]).stdout
            print(f"note: `gh pr diff` failed ({p.stderr.strip()[:120]}); using the local diff "
                  f"{meta['baseRefName']}...{meta['headRefOid'][:9]}")
        else:
            die(f"`gh pr diff` failed and the PR head isn't available locally to diff instead:\n"
                f"{p.stderr.strip()}")
    meta["repo_dir"] = run(["git", "rev-parse", "--show-toplevel"], check=False).stdout.strip()
    d = Path(a.dir).expanduser() if a.dir else CACHE / slug
    d.mkdir(parents=True, exist_ok=True)
    old = load(d / "meta.json")
    if old and old.get("headRefOid") != meta["headRefOid"] and (d / "plan.json").exists():
        arch = _archive(d, f"prev-{old['headRefOid'][:9]}", TOUR_FILES + ("index.json", "diff.patch"))
        print(f"note: head moved {old['headRefOid'][:9]} -> {meta['headRefOid'][:9]}; "
              f"previous plan, state, notes and threads archived in {arch}")
    elif a.fresh and any((d / f).exists() for f in TOUR_FILES):
        arch = _archive(d, time.strftime("fresh-%Y%m%d-%H%M%S"), TOUR_FILES)
        print(f"note: previous plan, state, notes and threads archived in {arch}")
    files, hunks = parse_diff(diff)
    (d / "diff.patch").write_text(diff)
    save(d / "meta.json", meta)
    save(d / "index.json", {"files": files, "hunks": hunks})
    CACHE.mkdir(parents=True, exist_ok=True)
    CURRENT.write_text(str(d))
    total = all_changed(files, hunks)
    ad, dl, mt = counts(hunks, total)
    print(f"tour dir: {d}")
    print(f"{meta['title']}")
    print(f"{len(files)} files, {len(hunks)} hunks, +{ad} -{dl}" + (f", {mt} file-level changes" if mt else ""))
    oid = meta["headRefOid"]
    if meta.get("kind") == "range" or meta.get("local_head"):
        print(f"head {oid} — read any file at the head with: git show {oid[:12]}:<path>")
    else:
        print(f"head {oid} — not available locally; read files with: "
              f"gh api repos/{meta.get('owner')}/{meta.get('repo')}/contents/<path>?ref={oid[:12]} -H 'Accept: application/vnd.github.raw'")
    st = load(d / "state.json")
    if (d / "plan.json").exists():
        shown = len((st or {}).get("shown", []))
        print(f"existing plan found ({shown} steps shown so far) — resume with `outline`, "
              f"or rerun init with --fresh to start over")


# What belongs to one walk of a tour. Step ids restart at 1 with every plan, so notes and
# threads left behind would show up under the new plan's steps.
TOUR_FILES = ("plan.json", "state.json", "notes", "thread.jsonl", "inbox.jsonl", "inbox.done",
              "current-step.diff", "full")


def _archive(d, name, names):
    arch = d / name
    arch.mkdir(exist_ok=True)
    for f in names:
        if (d / f).exists():
            (d / f).replace(arch / f)
    return arch


def _index(d):
    idx = load(d / "index.json")
    if idx is None:
        die(f"{d} has no index.json — run init")
    return idx["files"], idx["hunks"], load(d / "meta.json", {})


def cmd_index(a):
    d = resolve_dir(a.dir)
    files, hunks, _ = _index(d)
    if a.full:
        print("columns: hunk line (use in refs) · file line (new side; old side for −) · "
              "mark (+ added, - removed, · context) · text")
    for f in files:
        print(f"\n=== {f['path']}  ({f['status']}{'; ' + '; '.join(f['notes']) if f['notes'] else ''})")
        for hid in f["hunks"]:
            h = hunks[hid]
            ad, dl, mt = counts(hunks, [(hid, i) for i in range(len(h["lines"]))])
            print(f"  {hid:>5}  +{ad:<4} -{dl:<4} {len(h['lines']):>4} lines  {h['header'] or h['lines'][0]['s']}")
            if a.full:
                for i, l in enumerate(h["lines"], 1):
                    ln = l["n"] if l["t"] != "-" else l["o"]
                    mark = {"meta": "#", "\\": "\\", " ": "·"}.get(l["t"], l["t"])
                    txt = l["s"][2:] if l["t"] == "\\" else l["s"]
                    print(f"  {i:>4} {ln if ln is not None else '':>5} {mark} {txt}")


def cmd_check(a):
    d = resolve_dir(a.dir)
    files, hunks, _ = _index(d)
    plan, flat, errors = load_plan(d, files, hunks)
    owner = {}
    dups = []
    for st in flat:
        for k in step_changed(st, hunks):
            if k in owner and owner[k] != st["_id"]:
                dups.append((k, owner[k], st["_id"]))
            owner.setdefault(k, st["_id"])
    total = all_changed(files, hunks)
    missing = [k for k in total if k not in owner]
    for e in errors:
        print(f"ERROR {e}")
    if missing:
        print(f"UNCOVERED: {len(missing)} of {len(total)} changed lines are in no step:")
        by = {}
        for hid, i in missing:
            by.setdefault(hid, []).append(i)
        for hid, ids in by.items():
            rs, start, prev = [], ids[0], ids[0]
            for i in ids[1:] + [None]:
                if i is not None and i == prev + 1:
                    prev = i; continue
                rs.append(f"{start + 1}" if start == prev else f"{start + 1}-{prev + 1}")
                if i is not None:
                    start = prev = i
            first = hunks[hid]["lines"][ids[0]]
            print(f"  {hid}:{','.join(rs)}  ({hunks[hid]['path']})  e.g. {first['t']}{first['s'][:70]}")
    if dups:
        print(f"DUPLICATED: {len(dups)} changed lines appear in more than one step "
              f"(allowed, but each should have one home):")
        seen = set()
        for (hid, i), s1, s2 in dups:
            if (hid, s1, s2) in seen:
                continue
            seen.add((hid, s1, s2))
            print(f"  {hid} line {i + 1}: steps {s1} and {s2}")
    for st in flat:
        for r in st.get("refs", []):
            m = re.fullmatch(r"(h\d+):(.+)", r.strip())
            if not m or m.group(1) not in hunks:
                continue
            lines = hunks[m.group(1)]["lines"]
            for part in m.group(2).split(","):
                a_, _, b_ = part.partition("-")
                for cut in {int(a_) - 1, int(b_ or a_)}:  # boundary sits between lines cut-1 and cut (0-based)
                    if 0 < cut < len(lines) and _mid_statement(lines[cut - 1]["s"], lines[cut]["s"]):
                        print(f"WARN step {st['_id']}: {r} cuts between lines {cut} and {cut + 1} of "
                              f"{m.group(1)}, which look like one statement — move the cut to a blank line "
                              f"or statement boundary")
        if not st.get("steps") and not st.get("refs"):
            print(f"WARN step {st['_id']} '{st.get('title', '')}' has neither refs nor substeps")
        n = len(step_changed(st, hunks))
        if st.get("refs") and n == 0:
            print(f"WARN step {st['_id']} refs only unchanged context lines")
        if st.get("kind") == "mechanical":
            pairs, exc, by_rule = mechanical(st, hunks)
            print(f"INFO step {st['_id']} mechanical: {2 * len(pairs)}/{n} lines proved, "
                  f"{len(exc)} exceptions shown in full")
            if not pairs:
                print(f"WARN step {st['_id']}: its rules prove nothing — check the rules or drop the kind")
            n = len(exc)
        elif st.get("kind") == "data":
            n = 0
        elif st.get("kind"):
            print(f"ERROR step {st['_id']}: unknown kind {st['kind']!r} (mechanical or data)")
            errors.append("kind")
        if n > LEAF_WARN:
            print(f"WARN step {st['_id']} has {n} changed lines — consider splitting it")
    up = plan.get("upfront", [])
    if not isinstance(up, list) or not all(isinstance(u, dict) and u.get("title") for u in up):
        print("ERROR upfront must be a list of objects, each with a title (and a markdown body)")
        errors.append("upfront")
    elif up:
        print(f"INFO {len(up)} up-front questions, asked before step 1 (as 0.1–0.{len(up)})")
    if errors or missing:
        print("plan check FAILED")
        sys.exit(1)
    print(f"plan check OK: {len(flat)} steps cover all {len(total)} changed lines")


def _mid_statement(before, after):
    """Heuristic: does a cut between these two lines split one statement?"""
    b, a = before.rstrip(), after.strip()
    if not b.strip() or not a:
        return False
    return (b[-1] in "([{,=+-*/\\|&<>" or b.endswith((" and", " or", " &&", " ||"))
            or a[0] in ")]}" or a.startswith(("&&", "||", ".", "where ")))


def _state(d):
    return load(d / "state.json", {"shown": [], "current": None, "comments": []})


def cmd_outline(a):
    d = resolve_dir(a.dir)
    files, hunks, meta = _index(d)
    plan, flat, errors = load_plan(d, files, hunks)
    st = _state(d)
    print(f"{meta.get('title', '')}   order: {plan.get('order', '?')}")
    for k, u in enumerate(plan.get("upfront", []), 1):
        if k == 1:
            print(f"{'▶' if st.get('current') == '0' else ' '} 0      Up front, before the walk")
        print(f"    0.{k:<4} {u.get('title', '') if isinstance(u, dict) else u}")
    for k, s in enumerate(flat):
        ad, dl, mt = counts(hunks, subtree_changed(flat, k, hunks))
        mark = "✓" if s["_id"] in st["shown"] else ("▶" if s["_id"] == st.get("current") else " ")
        size = f"+{ad} -{dl}" + (f", {mt} file-level" if mt else "")
        print(f"{mark} {'  ' * s['_depth']}{s['_id']:<6} {s.get('title', '')}  ({size})")
    if errors:
        print("\n".join(f"ERROR {e}" for e in errors))


def _coverage(d, files, hunks, flat, st):
    """(reviewed, summarized, total): lines shown or proved, and data lines summarized."""
    shown, summ = set(), set()
    for s in flat:
        if s["_id"] in st["shown"]:
            keys = step_changed(s, hunks)
            (summ if s.get("kind") == "data" and len(keys) > DATA_SHOW_ALL else shown).update(keys)
    total = set(all_changed(files, hunks))
    summ -= shown
    return len(shown & total) + len(summ & total), len(summ & total), len(total)


def cmd_show(a):
    d = resolve_dir(a.dir)
    files, hunks, meta = _index(d)
    plan, flat, errors = load_plan(d, files, hunks, strict=True)
    ids = [s["_id"] for s in flat]
    if a.step not in ids:
        die(f"no step {a.step}; steps are {', '.join(ids)}")
    k = ids.index(a.step)
    s = flat[k]
    own = step_changed(s, hunks)
    kids = [c for c in flat[k + 1:] if c["_id"].startswith(s["_id"] + ".") and c["_depth"] == s["_depth"] + 1]
    # a parent with no lines of its own is sized by its subtree, and labelled as an overview
    ad, dl, mt = counts(hunks, own if own or not kids else subtree_changed(flat, k, hunks))
    size = f"+{ad} −{dl}" + (f", {mt} file-level" if mt else "") + ("" if own or not kids else " in substeps")
    kind = s.get("kind")
    summary = ""
    if kind == "mechanical":
        summary, exc = render_mechanical(s, hunks)
        body = render_step_diff({"_keys": exc}, hunks) if exc else ""
    elif kind == "data":
        summary, sample = render_data(s, hunks, meta)
        body = render_step_diff({"_keys": sample}, hunks)
    else:
        body = render_step_diff(s, hunks) if s["_keys"] else ""
    side = None
    if kind in ("mechanical", "data"):
        side = d / "full" / f"step-{s['_id']}.diff"
        side.parent.mkdir(exist_ok=True)
        side.write_text(render_step_diff(s, hunks) + "\n")
    st = _state(d)
    if not a.no_mark:
        if s["_id"] not in st["shown"]:
            st["shown"].append(s["_id"])
        st["current"] = s["_id"]
        save(d / "state.json", st)
    done, summarized, total = _coverage(d, files, hunks, flat, st)
    # position in the tour (deterministic, whatever order `show` was called in)
    upto = set()
    for prev in flat[:k + 1]:
        upto.update(step_changed(prev, hunks))
    header = (f"### {s['_id']} — {s.get('title', '')}   ({size} · step {k + 1}/{len(flat)} · "
              f"{100 * len(upto) // max(total, 1)}% of the diff)")
    if not body and not kind:
        body = "(overview — substeps: " + "; ".join(f"{c['_id']} {c.get('title', '')}" for c in kids) + ")"
    if kind == "data":
        summary += f"\nSample ({len(sample)} of {len(own)} changed lines; all of them: {side}):"
    elif side:
        summary += f"\nEvery line of this step: {side}"
    commented = "".join(f"# {l}\n" for l in summary.splitlines())
    (d / "current-step.diff").write_text(
        f"# {header.lstrip('# ')}\n{commented}{body}\n" + (side.read_text() if side and kind == "data" else ""))
    print(header)
    if summary:
        print(summary)
    if body and s["_keys"]:
        # a fence longer than any backtick run inside (docstrings carry ```julia blocks)
        fence = "`" * max(3, 1 + max((len(m) for m in re.findall(r"`+", body)), default=0))
        print(f"{fence}diff\n{body}\n{fence}")
    elif body:
        print(body)
    nxt = flat[k + 1] if k + 1 < len(flat) else None
    print(f"\n──── tour status (not part of the step) ────\n"
          f"reviewed {done}/{total} changed lines ({100 * done // max(total, 1)}%"
          f"{f', {summarized} of them summarized data' if summarized else ''}) · "
          f"next: {nxt['_id'] + ' ' + nxt.get('title', '') if nxt else 'none — run status'}")


def cmd_status(a):
    d = resolve_dir(a.dir)
    files, hunks, _ = _index(d)
    plan, flat, errors = load_plan(d, files, hunks)
    st = _state(d)
    done, summarized, total = _coverage(d, files, hunks, flat, st)
    unshown = [s for s in flat if s["_id"] not in st["shown"] and step_changed(s, hunks)]
    print(f"reviewed {done}/{total} changed lines; {len(st['shown'])}/{len(flat)} steps shown")
    if summarized:
        print(f"  of which {summarized} were data lines summarized, not shown one by one "
              f"(full diffs in {d / 'full'})")
    if unshown:
        print("not yet shown: " + ", ".join(f"{s['_id']} {s.get('title', '')}" for s in unshown))
    owner = set()
    for s in flat:
        owner.update(step_changed(s, hunks))
    missing = [k for k in all_changed(files, hunks) if k not in owner]
    if missing:
        print(f"WARNING: {len(missing)} changed lines are in no step — run check")
    if done == total and not missing:
        print("COMPLETE: every changed line has been shown"
              + (", proved by a rule, or summarized as data" if summarized or any(
                  s.get("kind") == "mechanical" for s in flat) else ""))
    for k, c in enumerate(st.get("comments", []), 1):
        if not c.get("deleted"):
            print(f"comment {k}: {c.get('url', '(dry run)')}  {c['where']}")
    sys.exit(0 if done == total and not missing else 2)


def _path_matches(f, path):
    """The file is PATH, or PATH is a tail of it in whole components (x.py matches a/x.py, not ax.py)."""
    return path in (f["path"], f["old_path"]) or any(
        p and p.endswith("/" + path) for p in (f["path"], f["old_path"]))


def cmd_locate(a):
    d = resolve_dir(a.dir)
    files, hunks, _ = _index(d)
    plan = load(d / "plan.json")
    flat = []
    if plan:
        _, flat, _ = load_plan(d, files, hunks)
    side = "o" if a.old else "n"
    hits = []
    for f in files:
        if not _path_matches(f, a.path):
            continue
        for hid in f["hunks"]:
            for i, l in enumerate(hunks[hid]["lines"]):
                if l[side] == a.line and l["t"] in (" ", "-" if a.old else "+"):
                    steps = [s["_id"] for s in flat if (hid, i) in s["_keys"]]
                    hits.append(f"{hid}:{i + 1}  {l['t']}{l['s'][:80]}  steps: {', '.join(steps) or '-'}")
    if not hits:
        nearest = [(hid, abs((hunks[hid]["lines"][0][side] or 0) - a.line)) for f in files
                   if _path_matches(f, a.path) for hid in f["hunks"]]
        print(f"{a.path}:{a.line} is not in the diff"
              + (f"; nearest hunk {min(nearest, key=lambda x: x[1])[0]}" if nearest else ""))
        sys.exit(1)
    print("\n".join(hits))


def cmd_analyze(a):
    """Suggest data steps, rewrite rules and moved blocks for planning a large PR."""
    d = resolve_dir(a.dir)
    files, hunks, meta = _index(d)
    L = lambda k: hunks[k[0]]["lines"][k[1]]
    print("== Data-like files (candidates for \"kind\": \"data\")")
    any_ = False
    for f in files:
        ks = [(h, i) for h in f["hunks"] for i, l in enumerate(hunks[h]["lines"]) if changed(l)]
        ext = Path(f["path"]).suffix.lower()
        txt = [L(k)["s"] for k in ks]
        numeric = sum(bool(re.fullmatch(r"[\s\d.,;:eE+\-\[\]\"'=TZ/]*", t)) for t in txt) / max(len(txt), 1)
        if ext in DATA_EXT or (ext in TABLE_EXT and len(ks) >= 80) or (len(ks) >= 80 and numeric > 0.6):
            any_ = True
            print(f"  file:{f['path']}   {len(ks)} changed lines" + (f", {numeric:.0%} numeric" if numeric > 0.3 else ""))
    if not any_:
        print("  none")

    # positional pairs: in each run of k removed lines followed by k added lines
    pairs = []
    for h in hunks.values():
        ls, i = h["lines"], 0
        while i < len(ls):
            if ls[i]["t"] != "-":
                i += 1; continue
            j = i
            while j < len(ls) and ls[j]["t"] in ("-", "\\"):
                j += 1
            k = j
            while k < len(ls) and ls[k]["t"] in ("+", "\\"):
                k += 1
            rem = [x for x in range(i, j) if ls[x]["t"] == "-"]
            add = [x for x in range(j, k) if ls[x]["t"] == "+"]
            if len(rem) == len(add):
                pairs += [((h["id"], r), (h["id"], q)) for r, q in zip(rem, add)]
            i = max(k, i + 1)
    tok = lambda t: re.findall(r"\w+|[^\w\s]+|\s+", t)
    cand, freq = {}, {}
    for m, q in pairs:
        a_, b_ = tok(L(m)["s"]), tok(L(q)["s"])
        ops = [o for o in difflib.SequenceMatcher(None, a_, b_, autojunk=False).get_opcodes() if o[0] != "equal"]
        for op, i1, i2, j1, j2 in ops:
            frm, to = "".join(a_[i1:i2]).strip(), "".join(b_[j1:j2]).strip()
            if op == "replace" and frm and to:
                cand.setdefault((frm, to), set()).add(hunks[m[0]]["path"])
                freq[(frm, to)] = freq.get((frm, to), 0) + 1
    cand = {r: cand[r] for r in sorted(freq, key=freq.get, reverse=True)[:50] if freq[r] >= 2}
    cnt = {}
    for m, q in pairs:
        for (frm, to) in cand:
            if frm in L(m)["s"] and apply_rules(L(m)["s"], [{"from": frm, "to": to}]).rstrip() == L(q)["s"].rstrip():
                cnt[(frm, to)] = cnt.get((frm, to), 0) + 1
    top = sorted(((n, r) for r, n in cnt.items() if n >= 2), reverse=True)[:8]
    print("\n== Rewrite rules that alone explain removed/added pairs (candidates for \"kind\": \"mechanical\")")
    if not top:
        print("  none")
    for n, (frm, to) in top:
        fs = sorted(cand[(frm, to)])
        print(f"  {{\"from\": {json.dumps(frm)}, \"to\": {json.dumps(to)}}}   {n} pairs, in {len(fs)} files"
              f" ({', '.join(fs[:3])}{' …' if len(fs) > 3 else ''})")

    minus = [k for f in files for h in f["hunks"] for k in ((h, i) for i, l in enumerate(hunks[h]["lines"])) if L(k)["t"] == "-"]
    plus = [k for f in files for h in f["hunks"] for k in ((h, i) for i, l in enumerate(hunks[h]["lines"])) if L(k)["t"] == "+"]
    mp = match_lines([L(k)["s"].strip() for k in minus], [L(k)["s"].strip() for k in plus])
    blocks = [b for b in pair_blocks([(minus[i], plus[j]) for i, j in mp], hunks)
              if len(b[2]) >= a.min_move and (b[0] != b[1])]
    print(f"\n== Moved blocks: ≥{a.min_move} removed lines reappearing elsewhere "
          f"(candidates for \"kind\": \"mechanical\" with no rules; add \"ignore_indent\": true only "
          f"for a block marked re-indented)")
    if not blocks:
        print("  none")
    for sh, dh, ps in sorted(blocks, key=lambda b: -len(b[2]))[:20]:
        (m0, q0), (m1, q1) = ps[0], ps[-1]
        reind = sum(L(m)["s"].rstrip() != L(q)["s"].rstrip() for m, q in ps)
        print(f"  {sh}:{m0[1] + 1}-{m1[1] + 1} ({hunks[sh]['path']}:{L(m0)['o']}-{L(m1)['o']})  →  "
              f"{dh}:{q0[1] + 1}-{q1[1] + 1} ({hunks[dh]['path']}:{L(q0)['n']}-{L(q1)['n']})   {len(ps)} lines"
              + (f", {reind} re-indented" if reind else ", identical"))


def cmd_comment(a):
    d = resolve_dir(a.dir)
    files, hunks, meta = _index(d)
    if meta.get("kind") != "pr":
        die("comments need a GitHub PR tour")
    if a.amend or a.delete:
        return _comment_fix(d, meta, a)
    if not a.body_file:
        die("--body-file is required")
    if not a.dry_run and not a.allow_moved:
        p = run(["gh", "pr", "view", meta["url"], "--json", "headRefOid", "--jq", ".headRefOid"], check=False)
        now = p.stdout.strip()
        if p.returncode == 0 and now and now != meta["headRefOid"]:
            die(f"the PR head moved from {meta['headRefOid'][:9]} to {now[:9]} since `init`: a comment "
                f"would land on the old commit and show as outdated. Rerun `init` (the plan is "
                f"archived) and re-plan the steps that changed, or pass --allow-moved to post anyway.")
    body = Path(a.body_file).read_text()
    if a.general:
        payload = None
        cmd = ["gh", "pr", "comment", meta["url"], "--body-file", a.body_file]
        where = "PR conversation"
    else:
        if not a.ref:
            die("give a REF like h12:7 or h12:5-9 (or --general)")
        m = re.fullmatch(r"(h\d+):(\d+)(?:-(\d+))?", a.ref)
        if not m or m.group(1) not in hunks:
            die(f"bad ref {a.ref!r}: expected hN:LINE or hN:A-B")
        h = hunks[m.group(1)]
        i, j = int(m.group(2)) - 1, int(m.group(3) or m.group(2)) - 1
        if not (0 <= i <= j < len(h["lines"])):
            die(f"{a.ref}: outside 1-{len(h['lines'])}")

        def anchor(l):
            if l["t"] == "-":
                return "LEFT", l["o"]
            if l["t"] in ("+", " "):
                return "RIGHT", l["n"]
            die(f"{a.ref}: cannot anchor a comment on a '{l['t']}' line")

        side, line = anchor(h["lines"][j])
        payload = {"body": body, "commit_id": meta["headRefOid"], "path": h["path"],
                   "line": line, "side": side}
        if i != j:
            ss, sl = anchor(h["lines"][i])
            payload.update(start_line=sl, start_side=ss)
        where = f"{h['path']}:{payload.get('start_line', line)}" + (f"-{line}" if i != j else "") + f" ({side})"
        pf = d / "comment_payload.json"
        save(pf, payload)
        cmd = ["gh", "api", f"repos/{meta['owner']}/{meta['repo']}/pulls/{meta['number']}/comments",
               "-X", "POST", "--input", str(pf)]
    if a.dry_run:
        print(f"would post on {where}:")
        print(json.dumps(payload, indent=1, ensure_ascii=False) if payload else body)
        return
    p = run(cmd)
    url, cid = p.stdout.strip(), None
    if payload:
        try:
            j = json.loads(p.stdout)
            url, cid = j["html_url"], j["id"]
        except (ValueError, KeyError):
            pass
    st = _state(d)
    st.setdefault("comments", []).append({"where": where, "url": url, "ref": a.ref, "id": cid})
    save(d / "state.json", st)
    print(f"comment {len(st['comments'])} posted on {where}: {url}")
    step = st.get("current")
    if a.ref:   # attach to the step that shows the commented lines, if one does
        try:
            files, hunks, _ = _index(d)
            keys = set(parse_ref(a.ref, files, hunks))
            for x in load_plan(d, files, hunks)[1]:
                if keys & set(x["_keys"]):
                    step = x["_id"]
                    break
        except (SystemExit, Exception):
            pass
    body_line = body.strip().splitlines()[0] if body.strip() else ""
    if a.step:
        step = a.step
    _thread_add(d, step, "posted", f"[comment {len(st['comments'])}]({url}) on `{where}`: "
                + (body_line[:140] + ("…" if len(body_line) > 140 else "")), a.line)


def _comment_fix(d, meta, a):
    """Amend or delete an inline comment this tour posted (numbered as `status` lists them)."""
    st = _state(d)
    k = a.amend or a.delete
    cs = st.get("comments", [])
    if not (1 <= k <= len(cs)) or not cs[k - 1].get("id"):
        die(f"no inline comment {k} in this tour (have {len(cs)}; PR-conversation comments "
            f"can't be amended here)")
    c = cs[k - 1]
    ep = f"repos/{meta['owner']}/{meta['repo']}/pulls/comments/{c['id']}"
    if a.delete:
        run(["gh", "api", ep, "-X", "DELETE"])
        c["deleted"] = True
        save(d / "state.json", st)
        print(f"deleted comment {k} ({c['where']})")
        return
    if not a.body_file:
        die("--amend needs --body-file")
    pf = d / "comment_payload.json"
    save(pf, {"body": Path(a.body_file).read_text()})
    run(["gh", "api", ep, "-X", "PATCH", "--input", str(pf)])
    print(f"amended comment {k} ({c['where']}): {c['url']}")


# ------------------------------------------------------------ live browser

CSS = """
:root{--bg:#fff;--fg:#1f2328;--mut:#59636e;--line:#d1d9e0;--add:#dafbe1;--addg:#aceebb;--del:#ffebe9;--delg:#ffcecb;--hl:#fff8c5;--acc:#0969da}
:root[data-theme=dark]{--bg:#0d1117;--fg:#e6edf3;--mut:#9198a1;--line:#30363d;--add:#12261e;--addg:#1f4429;--del:#25171c;--delg:#4c1f24;--hl:#2d2a12;--acc:#4493f8}@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#0d1117;--fg:#e6edf3;--mut:#9198a1;--line:#30363d;--add:#12261e;--addg:#1f4429;--del:#25171c;--delg:#4c1f24;--hl:#2d2a12;--acc:#4493f8}}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
nav{position:fixed;top:0;left:0;bottom:0;width:300px;overflow:auto;border-right:1px solid var(--line);padding:12px;font-size:13px}
nav a{display:block;color:var(--fg);text-decoration:none;padding:2px 4px;border-radius:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
nav a.shown::before{content:"✓ ";color:#1a7f37}nav a.cur{background:var(--hl);font-weight:600}
main{margin-left:300px;padding:16px 28px;max-width:1200px}
h1{font-size:20px;margin:0 0 4px}.mut{color:var(--mut)}
section.step{border:1px solid var(--line);border-radius:8px;margin:18px 0;padding:10px 14px;scroll-margin-top:12px}
section.step{cursor:pointer}section.step.cur{outline:3px solid var(--acc);cursor:auto}
section.step.seen:not(.cur){opacity:.5}section.step.seen:not(.cur):hover{opacity:.9}
.writing{color:var(--mut);font-style:italic}
.thread-slot{margin:10px 0 2px 28px}.thread-slot:empty{display:none}
.thread-slot .msg{margin:6px 0;padding:4px 12px;border-radius:6px;border-left:3px solid var(--line)}
.thread-slot .msg .who{font-size:12px;font-weight:600;margin-right:6px;color:var(--mut)}
.thread-slot .msg.you{background:rgba(127,127,127,.08)}
.thread-slot .msg.claude{border-left-color:var(--acc);background:rgba(9,105,218,.05)}.thread-slot .msg.claude .who{color:var(--acc)}
.thread-slot .msg.posted{border-left-color:#1a7f37;background:rgba(26,127,55,.06)}.thread-slot .msg.posted .who{color:#1a7f37}
.thread-slot .msg p{margin:2px 0}
.thinking{color:var(--mut)}.dots i{font-style:normal;animation:blink 1.4s infinite both;font-weight:700}
.dots i:nth-child(2){animation-delay:.2s}.dots i:nth-child(3){animation-delay:.4s}
@keyframes blink{0%,80%,100%{opacity:.15}40%{opacity:1}}
.claude a,.msg a,.ov a,.why a{color:var(--acc)}span.q{display:inline-block;border-left:3px solid var(--line);padding-left:8px;color:var(--mut)}
table.d .k{color:#cf222e}table.d .s{color:#0a3069}table.d .c{color:#6e7781;font-style:italic}
table.d .nu{color:#0550ae}table.d .m{color:#8250df}table.d .t{color:#953800}
:root[data-theme=dark] table.d .k{color:#ff7b72}:root[data-theme=dark] table.d .s{color:#a5d6ff}:root[data-theme=dark] table.d .c{color:#8b949e}
:root[data-theme=dark] table.d .nu{color:#79c0ff}:root[data-theme=dark] table.d .m{color:#d2a8ff}:root[data-theme=dark] table.d .t{color:#ffa657}@media(prefers-color-scheme:dark){:root:not([data-theme=light]) table.d .k{color:#ff7b72}:root:not([data-theme=light]) table.d .s{color:#a5d6ff}:root:not([data-theme=light]) table.d .c{color:#8b949e}
:root:not([data-theme=light]) table.d .nu{color:#79c0ff}:root:not([data-theme=light]) table.d .m{color:#d2a8ff}:root:not([data-theme=light]) table.d .t{color:#ffa657}}section.step h2{font-size:16px;margin:0}
.why{color:var(--mut);margin:2px 0 8px}
b.h1,b.h2{font-size:15px;display:inline-block;margin-top:6px}b.h3,b.h4{display:inline-block;margin-top:4px}
table.d{border-collapse:collapse;width:100%;font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace}
table.d td{padding:0 6px;white-space:pre-wrap;word-break:break-all;vertical-align:top}
table.d td.n{color:var(--mut);text-align:right;width:1%;min-width:3.5em;user-select:none;white-space:nowrap;word-break:normal}
tr.add td{background:var(--add)}tr.add td.n{background:var(--addg)!important}
tr.del td{background:var(--del)}tr.del td.n{background:var(--delg)!important}
tr.hdr td{color:var(--mut);background:transparent;padding-top:6px}tr.file td{font-weight:600;padding-top:10px}
.ov{border-left:3px solid var(--line);padding-left:12px}
pre.summ{white-space:pre-wrap;font:12px/1.5 ui-monospace,monospace;background:rgba(127,127,127,.08);padding:8px;border-radius:6px}
.claude{border-left:3px solid var(--acc);padding:2px 12px;margin:6px 0 10px;background:rgba(9,105,218,.05);border-radius:0 6px 6px 0}
.claude .who{font-size:12px;color:var(--acc);font-weight:600}
main{padding-bottom:90px}
#bar{position:fixed;left:300px;right:0;bottom:0;display:flex;gap:8px;align-items:center;padding:10px 28px;border-top:1px solid var(--line);background:var(--bg)}
.reply{margin:8px 0 2px 28px}section.step:not(.cur) .reply{display:none}
.reply input{width:100%;font:inherit;padding:6px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg)}
#bar{justify-content:flex-end}
.dot{width:10px;height:10px;border-radius:50%;flex:none;background:#8c959f}
.dot.on{background:#1a7f37;box-shadow:0 0 0 3px rgba(26,127,55,.2)}
.dot.busy{background:#bf8700;animation:pulse 1.2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}#bar .st{flex:1;text-align:left}
#bar input{flex:1;font:inherit;padding:6px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg)}
#bar button{font:inherit;padding:6px 14px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);cursor:pointer}
#bar button.pri{background:var(--acc);color:#fff;border-color:var(--acc)}
#bar .st{font-size:12px;color:var(--mut);min-width:220px;text-align:right}
.issue{border:1px solid var(--line);border-left:4px solid #bf8700;border-radius:6px;padding:6px 12px;margin:10px 0}
.issue h3{font-size:14px;margin:2px 0 6px}.issue .reply{margin-left:0}.issue .thread-slot{margin-left:0}
details.fold{margin-top:8px}details.fold summary{cursor:pointer;color:var(--acc)}code{background:rgba(127,127,127,.15);padding:0 3px;border-radius:3px}
"""

JS = """
const THEMES=['auto','dark','light'];
function applyTheme(t){if(t==='auto')document.documentElement.removeAttribute('data-theme');
 else document.documentElement.setAttribute('data-theme',t);
 const b=document.getElementById('theme');if(b)b.textContent={auto:'◐ Theme: auto',dark:'☾ Theme: dark',light:'☀ Theme: light'}[t]}
function cycleTheme(){const t=THEMES[(THEMES.indexOf(localStorage.getItem('rt-theme')||'auto')+1)%3];
 localStorage.setItem('rt-theme',t);applyTheme(t)}
applyTheme(localStorage.getItem('rt-theme')||'auto');
let cur=null,ver=null,nver=null,pending=null,pendingStep=null,pendingBase=0,localAt=0,threadsCache={};
const answers=h=>((h||'').match(/class="msg (claude|posted)"/g)||[]).length;
const esc=t=>t.replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const THINK='<div class="msg claude thinking"><span class="who">Claude</span>thinking<span class="dots"><i>.</i><i>.</i><i>.</i></span></div>';
const ids=[...document.querySelectorAll('nav a')].map(a=>a.dataset.id);
const sec=id=>document.getElementById('s-'+String(id).replaceAll('.','-'));
const post=(p,o)=>fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(o)});
function highlight(id){if(!id)return;cur=id;
 document.querySelectorAll('.cur').forEach(e=>e.classList.remove('cur'));
 const el=sec(id);if(el){el.classList.add('cur','seen');el.scrollIntoView({behavior:'instant',block:'start'})}
 const a=document.querySelector('nav a[data-id="'+id+'"]');if(a){a.classList.add('cur','shown');a.scrollIntoView({block:'nearest'})}
 writing()}
function writing(){document.querySelectorAll('.claude-slot').forEach(sl=>{
 if(sl.dataset.has)return;
 sl.innerHTML=sl.dataset.id===cur?'<div class="claude writing">Claude is writing about this step…</div>':''})}
function go(id){if(!id||id===cur)return;highlight(id);localAt=Date.now();post('/goto',{id});status()}
function move(k){const i=ids.indexOf(cur);go(ids[Math.min(Math.max(i<0?0:i+k,0),ids.length-1)])}
async function say(m){const text=m.value.trim(),step=m.dataset.id;if(!text)return;
 if(/^(n|next)$/i.test(text)){m.value='';m.blur();move(1);return}
 if(/^(p|back)$/i.test(text)){m.value='';m.blur();move(-1);return}
 pending=text;pendingStep=step;pendingBase=answers(threadsCache[step]);m.value='';
 const sl=document.querySelector('.thread-slot[data-id="'+step+'"]');
 if(sl){sl.insertAdjacentHTML('beforeend','<div class="msg you"><span class="who">You</span>'+esc(text)+'</div>'+THINK)}
 status();const r=await post('/say',{text,step});if(!r.ok){pending=null;status();notes()}}
let lastState=null;
function status(s){s=s||lastState;lastState=s;const e=document.getElementById('st'),d=document.getElementById('dot');if(!e)return;
 const mode=!s?'off':s.listening?(pending?'busy':'on'):(s.busy||pending?'busy':'off');
 if(d)d.className='dot '+mode;
 const keys=' · n/→ next · p/← back · / to type';
 e.textContent=mode==='on'?'Claude is listening'+keys:mode==='busy'?(pending?'Claude is working on “'+pending.slice(0,40)+'”…':'Claude is working…')+keys
  :'Claude is not listening — reply in the terminal'+keys}
document.addEventListener('keydown',ev=>{const t=ev.target;if(t.tagName==='INPUT'||t.tagName==='TEXTAREA'){
  if(ev.key==='Enter'){ev.preventDefault();say(t)}else if(ev.key==='Escape'){t.blur()}return}
 if(ev.metaKey||ev.ctrlKey||ev.altKey)return;
 if(ev.key==='n'||ev.key==='ArrowRight'||ev.key==='j'){ev.preventDefault();move(1)}
 else if(ev.key==='p'||ev.key==='ArrowLeft'||ev.key==='k'){ev.preventDefault();move(-1)}
 else if(ev.key==='/'||ev.key==='c'){ev.preventDefault();const i=sec(cur)&&sec(cur).querySelector('.ask');if(i)i.focus()}});
document.querySelectorAll('nav a').forEach(a=>a.addEventListener('click',ev=>{ev.preventDefault();go(a.dataset.id)}));
document.querySelectorAll('section.step').forEach(el=>el.addEventListener('click',ev=>{
 if(ev.target.closest('a,summary,button,input,.reply,details[open] table'))return;
 if(String(window.getSelection()).length)return;
 const inner=ev.target.closest('section.step');if(inner!==el)return;
 go(el.dataset.id)}));
async function notes(){const r=await fetch('/notes',{cache:'no-store'});const all=await r.json();const n=all.notes;
 threadsCache=all.threads;
 if(pending&&answers(all.threads[pendingStep])>pendingBase){pending=null}
 document.querySelectorAll('.thread-slot').forEach(sl=>{let h=all.threads[sl.dataset.id]||'';
  if(pending&&sl.dataset.id===pendingStep)h+=THINK;
  if(sl.dataset.html!==h){sl.innerHTML=h;sl.dataset.html=h}});
 document.querySelectorAll('.claude-slot').forEach(sl=>{const h=n[sl.dataset.id];
  if(h){if(sl.dataset.html!==h){sl.innerHTML=h;sl.dataset.html=h}sl.dataset.has='1'}
  else{delete sl.dataset.has;delete sl.dataset.html}});
 writing()}
async function poll(){try{const r=await fetch('/state',{cache:'no-store'});const s=await r.json();
 if(ver!==null&&s.version!==ver){location.reload();return}ver=s.version;
 for(const id of s.shown){const a=document.querySelector('nav a[data-id="'+id+'"]');if(a)a.classList.add('shown');
  const el=sec(id);if(el)el.classList.add('seen')}
 if(s.notes_ver!==nver){nver=s.notes_ver;await notes()}
 if(s.current&&s.current!==cur&&Date.now()-localAt>2000)highlight(s.current);
 else if(!s.current&&!cur&&ids[0]==='0')highlight('0');
 status(s);
}catch(e){}setTimeout(poll,700)}poll();
"""


def mini_md(text):
    """Just enough markdown for overview/why/notes: code fences, `code`, **bold**, *italic*,
    links, bullets, `>` quotes and `#` headings; numbered lists show as typed."""
    out, in_code, buf = [], False, []
    for line in (text or "").splitlines():
        if line.strip().startswith("```"):
            if in_code:
                out.append("<pre>" + html.escape("\n".join(buf)) + "</pre>"); buf = []
            in_code = not in_code
            continue
        if in_code:
            buf.append(line); continue
        s = html.escape(line)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"(?<![\w*])\*([^*\s][^*]*)\*(?![\w*])", r"<i>\1</i>", s)
        # [text](url), then bare URLs not already inside an href or a link text
        s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2" target="_blank">\1</a>', s)
        s = re.sub(r'(?<!href=")(?<!">)(https?://[^\s<]+[^\s<.,;:)])', r'<a href="\1" target="_blank">\1</a>', s)
        h = re.match(r"(#{1,4}) (.*)", line)
        if h:
            s = f'<b class="h{len(h.group(1))}">' + s[len(h.group(1)) + 1:] + "</b>"
        elif re.match(r"\s*[-*] ", line):
            s = re.sub(r"^\s*[-*] ", "• ", s, count=1)
        elif line.startswith("&gt; ") or line.startswith("> "):
            s = '<span class="q">' + s[5:] + "</span>"
        out.append(s + "<br>")
    if buf:
        out.append("<pre>" + html.escape("\n".join(buf)) + "</pre>")
    return "\n".join(out)


# ------------------------------------------------------------ syntax highlighting
# A small line-oriented highlighter for the browser page: enough to tell code from
# strings and comments at a glance, stdlib only, works offline.

_KW = {
    "julia": "function end if else elseif for while return struct mutable abstract primitive type "
             "const let begin do module baremodule using import export where in isa try catch "
             "finally macro quote global local break continue true false nothing missing",
    "python": "def class return if elif else for while in not and or is import from as with try "
              "except finally raise yield lambda pass break continue global nonlocal assert del "
              "True False None async await",
    "toml": "true false",
}
_LANG = {".jl": "julia", ".py": "python", ".toml": "toml"}
_TOK = re.compile(r'(?P<com>#.*)|(?P<str>"(?:\\.|[^"\\])*"|(?<![\w)\]}\'])\'(?:\\.|[^\'\\])*\')'
                  r'|(?P<mac>@[A-Za-z_]\w*!?)|(?P<num>\b\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?\b)'
                  r'|(?P<word>[A-Za-z_][\w!]*)')


def lang_of(path):
    return _LANG.get(Path(path).suffix.lower())


def highlight(text, lang, in_doc):
    """(html, in_doc') for one line; in_doc carries an open triple-quoted string across lines."""
    if not lang:
        return html.escape(text), False
    out, i = [], 0
    kw = set(_KW[lang].split())
    while i < len(text):
        if in_doc:
            j = text.find('"""', i)
            end = len(text) if j < 0 else j + 3
            out.append(f'<span class="s">{html.escape(text[i:end])}</span>')
            i, in_doc = end, j < 0
            continue
        if text.startswith('"""', i):
            j = text.find('"""', i + 3)
            end = len(text) if j < 0 else j + 3
            out.append(f'<span class="s">{html.escape(text[i:end])}</span>')
            i, in_doc = end, j < 0
            continue
        m = _TOK.search(text, i)
        if not m or (text.find('"""', i) != -1 and text.find('"""', i) < m.start()):
            stop = text.find('"""', i)
            stop = len(text) if stop == -1 else stop
            if not m or m.start() >= stop:
                out.append(html.escape(text[i:stop]))
                i = stop
                continue
        out.append(html.escape(text[i:m.start()]))
        tok, kind = m.group(), m.lastgroup
        if kind == "word":
            cls = "k" if tok in kw else ("t" if tok[0].isupper() and lang != "toml" else None)
        else:
            cls = {"com": "c", "str": "s", "mac": "m", "num": "nu"}[kind]
        out.append(f'<span class="{cls}">{html.escape(tok)}</span>' if cls else html.escape(tok))
        i = m.end()
    return "".join(out), in_doc


def diff_rows(st, hunks):
    rows, last = [], None
    for hid, seg in fragments(st, hunks):
        h = hunks[hid]
        if h["path"] != last:
            rows.append(f'<tr class="file"><td class="n"></td><td class="n"></td><td>{html.escape(h["path"])}</td></tr>')
            last = h["path"]
        hdr = seg_header(h, seg)
        if hdr:
            rows.append(f'<tr class="hdr"><td class="n"></td><td class="n"></td><td>{html.escape(hdr)}  [{hid}]</td></tr>')
        lang, doc_old, doc_new = lang_of(h["path"]), False, False
        for i in seg:
            l = h["lines"][i]
            cls = {"+": "add", "-": "del", "meta": "hdr"}.get(l["t"], "")
            o = l["o"] if l["t"] in (" ", "-") else ""
            n = l["n"] if l["t"] in (" ", "+") else ""
            mark = l["t"] if l["t"] in "+-" else " "
            if l["t"] == "meta" or l["t"] == "\\":
                body = html.escape(f"# {l['s']}" if l["t"] == "meta" else l["s"])
            elif l["t"] == "-":
                body, doc_old = highlight(l["s"], lang, doc_old)
            elif l["t"] == "+":
                body, doc_new = highlight(l["s"], lang, doc_new)
            else:   # context: both sides agree
                body, doc_new = highlight(l["s"], lang, doc_new)
                doc_old = doc_new
            rows.append(f'<tr class="{cls}"><td class="n">{o}</td><td class="n">{n}</td>'
                        f'<td>{html.escape(mark)}{body}</td></tr>')
    return rows


def _fold(label, st, hunks):
    return (f'<details class="fold"><summary>{html.escape(label)}</summary>'
            f'<table class="d">{"".join(diff_rows(st, hunks))}</table></details>')


def _notes(d):
    out = {}
    nd = d / "notes"
    if nd.is_dir():
        for f in nd.glob("*.md"):
            out[f.stem] = ('<div class="claude"><div class="who">Claude</div>'
                           + mini_md(f.read_text()) + "</div>")
    return out


def render_html(d):
    files, hunks, meta = _index(d)
    plan, flat, errors = load_plan(d, files, hunks)
    nav, body = [], []
    for k, s in enumerate(flat):
        ad, dl, _ = counts(hunks, subtree_changed(flat, k, hunks))
        sid = s["_id"]
        nav.append(f'<a href="#s-{sid.replace(".", "-")}" data-id="{sid}" style="padding-left:{4 + 14 * s["_depth"]}px">'
                   f'{sid} {html.escape(s.get("title", ""))} <span class="mut">+{ad} −{dl}</span></a>')
        kind, pre, post = s.get("kind"), "", ""
        nch = len(step_changed(s, hunks))
        if kind == "mechanical":
            summ, exc = render_mechanical(s, hunks)
            rows = diff_rows({"_keys": exc}, hunks)
            pre = f'<pre class="summ">{html.escape(summ)}</pre>'
            post = _fold(f"All {nch} changed lines of this step, proved ones included", s, hunks)
        elif kind == "data":
            summ, sample = render_data(s, hunks, meta)
            rows = diff_rows({"_keys": sample}, hunks)
            pre = f'<pre class="summ">{html.escape(summ)}</pre><div class="mut">Sample:</div>'
            post = _fold(f"Full data diff ({nch} changed lines)", s, hunks)
        else:
            rows = diff_rows(s, hunks)
        tag = "h2" if s["_depth"] == 0 else "h3"
        body.append(
            f'<section class="step" data-id="{sid}" id="s-{sid.replace(".", "-")}" style="margin-left:{18 * s["_depth"]}px">'
            f'<{tag}>{sid} — {html.escape(s.get("title", ""))} <span class="mut">(+{ad} −{dl})</span></{tag}>'
            + (f'<div class="why">{mini_md(s.get("why", ""))}</div>' if s.get("why") else "")
            + f'<div class="claude-slot" data-id="{sid}"></div>'
            + (f'<div class="ov">{mini_md(s.get("notes", ""))}</div>' if s.get("notes") else "")
            + pre
            + (f'<table class="d">{"".join(rows)}</table>' if rows else "")
            + post
            + f'<div class="thread-slot" data-id="{sid}"></div>'
            + f'<div class="reply"><input class="ask" data-id="{sid}" '
              f'placeholder="Ask about step {sid}, or say what to comment — Enter sends, Esc leaves"></div>'
            + "</section>")
    up = [u for u in plan.get("upfront", []) if isinstance(u, dict)]
    if up:
        nav.insert(0, f'<a href="#s-0" data-id="0" style="padding-left:4px">0 Up front '
                      f'<span class="mut">{len(up)} question{"s" * (len(up) > 1)}</span></a>')
        body.insert(0,
            '<section class="step upfront" data-id="0" id="s-0"><h2>0 — Worth judging up front</h2>'
            '<div class="why">Design questions to settle before the line-by-line walk. Reply under any '
            'of them (or say what to comment); press Next to start the walk.</div>'
            + "".join(
                f'<div class="issue"><h3>0.{k} — {html.escape(u.get("title", ""))}</h3>'
                + (f'<div class="ov">{mini_md(u.get("body", ""))}</div>' if u.get("body") else "")
                + f'<div class="thread-slot" data-id="0.{k}"></div>'
                + f'<div class="reply"><input class="ask" data-id="0.{k}" '
                  f'placeholder="Discuss 0.{k}, or say what to comment — Enter sends, Esc leaves"></div></div>'
                for k, u in enumerate(up, 1))
            + "</section>")
    title = html.escape(meta.get("title", "review"))
    link = f'<a href="{meta["url"]}">{meta["url"]}</a>' if meta.get("url") else ""
    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>Review: {title}</title>"
            f"<style>{CSS}</style></head><body><nav><b>Tour</b> <span class='mut'>({plan.get('order', '')})</span>"
            f"{''.join(nav)}</nav><main><h1>{title}</h1><div class='mut'>{link}</div>"
            + (f"<div class='ov'>{mini_md(plan.get('overview', ''))}</div>" if plan.get("overview") else "")
            + "".join(body) + "</main>"
            + "<div id='bar'><span id='dot' class='dot off'></span><span class='st' id='st'></span>"
              "<button id='theme' onclick='cycleTheme()' title='Switch theme: auto (follows your system) → dark → light'></button>"
              "<button onclick='move(-1)'>‹ Back</button>"
              "<button class='pri' onclick='move(1)'>Next ›</button></div>"
            + f"<script>{JS}</script></body></html>")


INBOX_LOCK = threading.Lock()


def _inbox(d):
    """(last seq written by the page, last seq consumed by `wait`)."""
    f = d / "inbox.jsonl"
    seq = 0
    if f.exists():
        for line in f.read_text().splitlines():
            try:
                seq = max(seq, json.loads(line)["seq"])
            except Exception:
                pass
    done = int((d / "inbox.done").read_text()) if (d / "inbox.done").exists() else 0
    return seq, done


# ------------------------------------------------- editor clients (VS Code)
#
# The VS Code extension is a second client of `serve`. Besides /state, /goto and /say it
# reads /tour (the route with every step's line ranges per file), /file (a file's text at
# the head, or at the base rebuilt from the head and the diff, so line numbers always match
# the hunks) and /notes?raw=1 (notes and threads as markdown).

def _head_content(meta, path):
    oid = meta.get("headRefOid")
    p = run(git(meta) + ["show", f"{oid}:{path}"], check=False)
    if p.returncode == 0:
        return p.stdout
    if meta.get("kind") == "pr":
        from urllib.parse import quote
        p = run(["gh", "api", f"repos/{meta['owner']}/{meta['repo']}/contents/{quote(path)}?ref={oid}",
                 "-H", "Accept: application/vnd.github.raw"], check=False)
        if p.returncode == 0:
            return p.stdout
    return None


def base_from_head(head, f, hunks):
    """The base side of a file: the head text with the file's hunks applied in reverse."""
    if f["status"] == "added":
        return ""
    trailing = head.endswith("\n")
    hl = head.split("\n")[:-1] if trailing else (head.split("\n") if head else [])
    out, pos, old_nl = [], 1, trailing or not head   # an empty head says nothing about the base's end
    for hid in f["hunks"]:
        lines = hunks[hid]["lines"]
        real = [l for l in lines if l["t"] in (" ", "+", "-")]
        if not real:
            continue
        if real[0]["n"] > pos:
            out += hl[pos - 1:real[0]["n"] - 1]
            pos = real[0]["n"]
        prev, base_marked = None, False
        for l in lines:
            t = l["t"]
            if t == " ":
                out.append(l["s"]); pos += 1
            elif t == "-":
                out.append(l["s"])
            elif t == "+":
                pos += 1
            elif t == "\\":
                # "no newline" after a removed/context line is the base's; after an added line
                # it is the head's, which means the base had one unless it was marked too
                if prev in (" ", "-"):
                    old_nl, base_marked = False, True
                elif not base_marked:
                    old_nl = True
            if t != "\\":
                prev = t
    out += hl[pos - 1:]
    return "\n".join(out) + ("\n" if out and old_nl else "")


def file_text(d, path, side):
    files, hunks, meta = _index(d)
    f = next((f for f in files if f["path"] == path), None)
    if f is None:
        return None
    if f["status"] == "binary":
        return "(binary file)\n"
    head = "" if f["status"] == "deleted" else _head_content(meta, path)
    if head is None:
        return None
    return head if side == "head" else base_from_head(head, f, hunks)


def _fragments_by_file(keys, hunks):
    """A step's changed lines, grouped per file: head/base line ranges and where to reveal."""
    out = {}
    for hid, i in keys:
        h = hunks[hid]
        l = h["lines"][i]
        fr = out.setdefault(h["path"], {"path": h["path"], "old_path": h.get("old_path") or h["path"],
                                        "status": h.get("status", "modified"), "head": [], "base": [],
                                        "reveal": None, "anchor": None})
        if l["t"] == "+":
            fr["head"].append(l["n"])
        elif l["t"] == "-":
            fr["base"].append(l["o"])
        if fr["reveal"] is None:
            fr["reveal"] = max(1, l["n"] or 1)
            # the thread goes on the first changed line: a removed line that is replaced
            # anchors on its replacement (head side), a pure deletion on the base side
            if l["t"] == "+":
                fr["anchor"] = {"side": "head", "line": l["n"]}
            elif l["t"] == "-":
                nxt = next((m for m in h["lines"][i + 1:] if m["t"] not in ("-", "\\")), None)
                fr["anchor"] = ({"side": "head", "line": nxt["n"]} if nxt and nxt["t"] == "+"
                                else {"side": "base", "line": l["o"]})
            else:
                fr["anchor"] = {"side": "head" if fr["status"] != "deleted" else "base", "line": 1}
    for fr in out.values():
        for side in ("head", "base"):
            ns, rs = sorted(set(fr[side])), []
            for n in ns:
                if rs and n == rs[-1][1] + 1:
                    rs[-1][1] = n
                else:
                    rs.append([n, n])
            fr[side] = rs
    return list(out.values())


def tour_json(d):
    files, hunks, meta = _index(d)
    plan, flat, errors = load_plan(d, files, hunks)
    steps = []
    for k, s in enumerate(flat):
        ad, dl, _ = counts(hunks, subtree_changed(flat, k, hunks))
        own = _fragments_by_file(step_changed(s, hunks), hunks)
        sub = own or _fragments_by_file(subtree_changed(flat, k, hunks), hunks)
        summary = None
        try:
            if s.get("kind") == "mechanical":
                summary = render_mechanical(s, hunks)[0]
            elif s.get("kind") == "data":
                summary = render_data(s, hunks, meta)[0]
        except Exception as e:   # a summary is a nicety; never break the route over it
            summary = f"(summary unavailable: {e})"
        steps.append({"id": s["_id"], "title": s.get("title", ""), "why": s.get("why", ""),
                      "depth": s["_depth"], "kind": s.get("kind"), "add": ad, "del": dl,
                      "summary": summary, "files": own,
                      "anchor": dict(sub[0]["anchor"], path=sub[0]["path"]) if sub else None})
    return {"title": meta.get("title", ""), "url": meta.get("url"), "head": meta.get("headRefOid"),
            "dir": str(d), "order": plan.get("order"), "overview": plan.get("overview", ""),
            "upfront": [u for u in plan.get("upfront", []) if isinstance(u, dict)],
            "files": [{"path": f["path"], "old_path": f.get("old_path") or f["path"], "status": f["status"]}
                      for f in files],
            "steps": steps, "errors": errors}


def _threads_raw(d):
    out = {}
    f = d / "thread.jsonl"
    if f.exists():
        for line in f.read_text().splitlines():
            try:
                m = json.loads(line)
            except Exception:
                continue
            out.setdefault(str(m["step"]), []).append(
                {"who": m["who"], "text": m["text"], "line": m.get("line"), "t": m.get("t")})
    return out


def _thread_add(d, step, who, text, line=None):
    with open(d / "thread.jsonl", "a") as f:
        f.write(json.dumps({"step": step, "who": who, "text": text, "t": time.time(),
                            **({"line": line} if line else {})}) + "\n")


def _threads(d):
    out = {}
    f = d / "thread.jsonl"
    if not f.exists():
        return out
    label = {"you": "You", "claude": "Claude", "posted": "Posted"}
    for line in f.read_text().splitlines():
        try:
            m = json.loads(line)
        except Exception:
            continue
        on = f'<span class="mut">on <code>{html.escape(m["line"])}</code> </span>' if m.get("line") else ""
        out.setdefault(str(m["step"]), []).append(
            f'<div class="msg {m["who"]}"><span class="who">{label.get(m["who"], m["who"])}</span>'
            f'{on}{mini_md(m["text"])}</div>')
    return {k: "".join(v) for k, v in out.items()}


def _enqueue(d, text):
    seq, _ = _inbox(d)
    with open(d / "inbox.jsonl", "a") as f:
        f.write(json.dumps({"seq": seq + 1, "text": text, "t": time.time()}) + "\n")


def _pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":   # os.kill(pid, 0) would send CTRL_C_EVENT on Windows
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259     # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def _waiter_alive(d):
    f = d / "wait.pid"
    return f.exists() and _pid_alive(int(f.read_text() or 0))


def cmd_wait(a):
    """Block until the page sends something; print it and exit (run it in the background)."""
    d = resolve_dir(a.dir)
    pidf = d / "wait.pid"
    me = str(os.getpid())
    pidf.write_text(me)   # one listener per tour: an older one sees this and steps aside
    deadline = time.time() + a.timeout
    try:
        while time.time() < deadline:
            if not pidf.exists() or pidf.read_text() != me:
                print("replaced by a newer listener")
                return
            seq, done = _inbox(d)
            if seq > done:
                msgs = []
                for line in (d / "inbox.jsonl").read_text().splitlines():
                    m = json.loads(line)
                    if m["seq"] > done:
                        msgs.append(m)
                (d / "inbox.done").write_text(str(max(m["seq"] for m in msgs)))
                print("FROM THE PAGE: " + "\n".join(m["text"] for m in msgs))
                return
            time.sleep(0.3)
        print("timeout: nothing from the page")
        sys.exit(3)
    finally:
        if pidf.exists() and pidf.read_text() == me:
            pidf.unlink()


def cmd_reply(a):
    """Attach Claude's reply (markdown file) to a step's thread on the browser page."""
    d = resolve_dir(a.dir)
    step = a.step or _state(d).get("current")
    _thread_add(d, step, "claude", Path(a.file).read_text().strip(), a.line)
    print(f"reply attached to step {step}" + (f", line {a.line}" if a.line else ""))


def cmd_serve(a):
    d = resolve_dir(a.dir)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _own_origin(self):
            """Refuse what another web page could send: a foreign Host (DNS rebinding) or Origin."""
            port = self.server.server_address[1]
            mine = {f"127.0.0.1:{port}", f"localhost:{port}"}
            origin = self.headers.get("Origin")
            if self.headers.get("Host") not in mine or (origin and origin.split("://", 1)[-1] not in mine):
                self.send_error(403, "not from the tour page")
                return False
            return True

        def do_GET(self):
            if not self._own_origin():
                return
            if self.path.startswith("/state"):
                st = _state(d)
                ver = "-".join(str(int((d / f).stat().st_mtime_ns)) if (d / f).exists() else "0"
                               for f in ("plan.json", "index.json"))
                nd = d / "notes"
                nver = str(max((f.stat().st_mtime_ns for f in nd.iterdir()), default=0)) if nd.is_dir() else "0"
                if (d / "thread.jsonl").exists():
                    nver += "-" + str((d / "thread.jsonl").stat().st_mtime_ns)
                # busy: a message was taken by `wait` and nothing has answered it since
                done_f = d / "inbox.done"
                answered = max([0.0] + [f.stat().st_mtime for f in (d / "notes").glob("*.md")]
                               + [f.stat().st_mtime for f in [d / "thread.jsonl"] if f.exists()])
                busy = (done_f.exists() and done_f.stat().st_mtime > answered
                        and time.time() - done_f.stat().st_mtime < 900)
                data = json.dumps({"current": st.get("current"), "shown": st.get("shown", []), "version": ver,
                                   "notes_ver": nver, "listening": _waiter_alive(d), "busy": busy})
                ctype = "application/json"
            elif self.path.startswith("/notes?raw"):
                nd = d / "notes"
                notes = {f.stem: f.read_text() for f in nd.glob("*.md")} if nd.is_dir() else {}
                data = json.dumps({"notes": notes, "threads": _threads_raw(d)})
                ctype = "application/json"
            elif self.path.startswith("/notes"):
                data = json.dumps({"notes": _notes(d), "threads": _threads(d)})
                ctype = "application/json"
            elif self.path.startswith("/tour"):
                try:
                    data = json.dumps(tour_json(d))
                except SystemExit:
                    self.send_error(404, "no plan yet")
                    return
                ctype = "application/json"
            elif self.path.startswith("/file"):
                from urllib.parse import urlparse, parse_qs
                q = parse_qs(urlparse(self.path).query)
                text = file_text(d, q.get("path", [""])[0], q.get("side", ["head"])[0])
                if text is None:
                    self.send_error(404, "file not available")
                    return
                data, ctype = text, "text/plain; charset=utf-8"
            else:
                try:
                    data = render_html(d)
                except SystemExit:
                    data = "<p>no plan yet — waiting for plan.json</p><script>setTimeout(()=>location.reload(),2000)</script>"
                ctype = "text/html; charset=utf-8"
            b = data.encode()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_POST(self):
            if not self._own_origin():
                return
            # JSON only: a cross-origin page can send text/plain without a preflight, not JSON
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self.send_error(415, "send application/json")
                return
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            except Exception:
                self.send_error(400)
                return
            with INBOX_LOCK:
                st = _state(d)
                if self.path.startswith("/goto"):
                    files, hunks, _ = _index(d)
                    ids = [x["_id"] for x in load_plan(d, files, hunks)[1]]
                    sid = str(body.get("id"))
                    plan = load(d / "plan.json", {})
                    if sid == "0" and (plan.get("upfront") or plan.get("overview")):
                        st["current"] = sid
                        save(d / "state.json", st)
                        self.send_response(204)
                        self.end_headers()
                        return
                    if sid not in ids:
                        self.send_error(404)
                        return
                    st["current"] = sid
                    if sid not in st["shown"]:
                        st["shown"].append(sid)
                    save(d / "state.json", st)
                    # wake Claude only when a note is missing here or one step ahead
                    k = ids.index(sid)
                    need = [x for x in ids[k:k + 2] if not (d / "notes" / f"{x}.md").exists()]
                    if need:
                        _enqueue(d, f"moved to {sid}; notes needed: {', '.join(need)}")
                elif self.path.startswith("/say"):
                    text = str(body.get("text", ""))[:4000]
                    step = str(body.get("step") or st.get("current"))
                    line = str(body["line"])[:300] if body.get("line") else None
                    _thread_add(d, step, "you", text, line)
                    _enqueue(d, f"[at step {step}" + (f", line {line}" if line else "") + f"] {text}")
                else:
                    self.send_error(404)
                    return
            self.send_response(204)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    (d / "serve.url").write_text(url)
    print(f"serving {url}", flush=True)
    if a.open:
        import webbrowser
        threading.Thread(target=lambda: (time.sleep(0.3), webbrowser.open(url)), daemon=True).start()
    srv.serve_forever()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, **kw):
        p = sub.add_parser(name, **kw)
        p.add_argument("-d", "--dir", help="tour directory (default: last init)")
        p.set_defaults(fn=fn)
        return p

    p = add("init", cmd_init, help="fetch a PR or git range and index its hunks")
    p.add_argument("target", help="PR number, URL or branch; or a git range like origin/main...HEAD")
    p.add_argument("--fresh", action="store_true", help="discard an existing plan/state")
    p = add("reply", cmd_reply, help="attach a reply to a step's thread on the browser page")
    p.add_argument("--file", required=True, help="markdown file with the reply")
    p.add_argument("--step", help="step id (default: the current step)")
    p.add_argument("--line", help="the line a VS Code thread is on, as `wait` printed it (path:N or base:path:N)")
    p = add("wait", cmd_wait, help="block until the browser page sends a message (run in background)")
    p.add_argument("--timeout", type=float, default=3600, help="seconds before giving up (exit 3)")
    p = add("index", cmd_index, help="list hunks")
    p.add_argument("--full", action="store_true", help="print every hunk line, numbered for refs")
    add("check", cmd_check, help="validate plan coverage")
    p = add("analyze", cmd_analyze, help="suggest data steps, rewrite rules and moved blocks")
    p.add_argument("--min-move", type=int, default=5, help="smallest moved block to report")
    add("outline", cmd_outline, help="numbered step tree")
    p = add("show", cmd_show, help="print a step's lines")
    p.add_argument("step")
    p.add_argument("--no-mark", action="store_true", help="do not record the step as shown")
    add("status", cmd_status, help="coverage so far (exit 0 only when complete)")
    p = add("locate", cmd_locate, help="find the hunk/step holding PATH:LINE")
    p.add_argument("path"); p.add_argument("line", type=int)
    p.add_argument("--old", action="store_true", help="LINE is a base-side line number")
    p = add("comment", cmd_comment, help="post an inline PR review comment")
    p.add_argument("ref", nargs="?", help="hN:LINE or hN:A-B (hunk-relative, as in `index --full`)")
    p.add_argument("--body-file")
    p.add_argument("--general", action="store_true", help="post to the PR conversation instead")
    p.add_argument("--amend", type=int, metavar="K", help="replace the body of this tour's comment K")
    p.add_argument("--delete", type=int, metavar="K", help="delete this tour's comment K")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--allow-moved", action="store_true",
                   help="post even though the PR head moved since init (the comment shows as outdated)")
    p.add_argument("--step", help="thread to put the link in (default: the step showing the lines)")
    p.add_argument("--line", help="VS Code line thread to put the link in, as `wait` printed it")
    p = add("serve", cmd_serve, help="live browser view (run in background)")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--open", action="store_true", help="open the page in the default browser")
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
