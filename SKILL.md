---
name: review-together
description: Walk through a pull request together with the user in logical order instead of file order — architecture first, then top-down or bottom-up — showing every changed line step by step (terminal, live browser page, or VS Code native diffs via its extension), discussing each step, folding in a background /code-review, and posting the user's inline comments as they go. Invoked as /review-together [PR# | URL | branch | base...head].
disable-model-invocation: true
argument-hint: "[PR# | URL | branch | base...head]"
allowed-tools: Bash Read Write Edit Agent AskUserQuestion Skill ToolSearch
---

## Context

Current branch: !`git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "(not a git repo)"`
Open PR for current branch: !`gh pr view --json number,url --jq '"#\(.number) \(.url)"' 2>/dev/null || echo "(none)"`

# Review together

The user reviews PRs faster when the change is read in the order its ideas build on each
other — the new type before the kernel that uses it, the entry point before the plumbing
it drives — rather than in the alphabetical file order GitHub shows. You are the guide:
you plan the route, show each stretch of the diff, explain how it connects to what came
before, and point out what looks wrong. The user does the judging.

One promise is non-negotiable: **every changed line passes before the user's eyes**. A
review that silently skips the "boring" hunk is how bugs get approved. That is why the
route is kept by a script rather than by memory: it cuts the diff into hunks, refuses a
plan that leaves any changed line out, prints each step's lines exactly as they are in the
diff, and tracks what has been shown.

```bash
T="$HOME/.claude/skills/review-together/scripts/tour.py"   # or the scripts/tour.py beside this file
```

Pass `-d <tour dir>` (printed by `init`) to every later command: another session may have
started a different tour since.

## 1. Set up

Work out the target from `$ARGUMENTS`: a PR number, URL or branch, or a git range like
`origin/main...HEAD` for unpushed work. With no argument, use the current branch's PR from
the context above; if there is none, ask.

```bash
python3 $T init <target>      # prints the tour dir, file/hunk counts, and whether a plan exists
```

If the PR is already merged or closed, say so in the overview: the review is then a
read-through (useful for learning or a post-merge audit), comments still post but reach
nobody's queue, and approving no longer applies.

If a plan already exists for the same head commit, the user was here before: show
`outline` (✓ marks what they have seen) and offer to resume or start over (`init --fresh`).
If the head moved, `init` archives the old plan; mention it, and say which steps covered
files that changed again so the user knows what is new. Either way the old walk's notes,
threads and inbox go to the archive with the plan (step ids restart with every plan, so
they would otherwise reappear under the new steps); read them there if they help.

**Start the background code review now**, so its findings are ready by the time the tour
reaches their lines. Use the Agent tool with `subagent_type: "general-purpose"`,
`run_in_background: true`, and `isolation: "worktree"` (so nothing touches the user's
working tree), with a prompt like:

> Review PR <url> (head <oid>) for correctness bugs. Invoke the `code-review` skill via the
> Skill tool with args `high <PR number>` — never `--fix` or `--comment`. Do not push,
> post, or change anything outside your worktree. End your reply with the findings as a
> JSON array of objects with `file`, `line`, `summary`, `failure_scenario` (and `severity`
> if given), or `[]`.

Don't wait for it; carry on. Mention it in one line of the overview (§3) — that it is
running and its findings will be raised at the steps they concern — rather than in a
message of its own. (For a git-range target with no PR, pass
the range instead.)

## 2. Understand the change — silently

Before you say anything about the PR, read all of it:

- `gh pr view <url>` for the description, and `gh issue view` for any linked issue — they
  say what the change is *for*, which is what the order of the tour should serve.
- `python3 $T index -d D --full` — every hunk, every line numbered as `hN` line `k`. This
  numbering is what the plan and comments refer to.
- `python3 $T analyze -d D` — on any PR with renames, moved code or data files (and on any
  PR over a few hundred lines): it lists data-like files, rewrite rules that explain
  removed/added pairs, and blocks of code moved between places. These become the
  mechanical and data steps of §4.
- Whatever surrounding code you need to understand it. The PR head need not be checked
  out: `init` fetches it into a private ref and prints how to read any file at the head
  commit (`git show <head oid>:<path>`). Use the commit id, not `FETCH_HEAD`, which other
  sessions overwrite.
- **Test the PR's claims of completeness against the code.** "The other callers are
  handled", "no other trigger has this shape", "every writer has a reader" are exactly the
  claims a reviewer takes on trust and a bug hides behind. Enumerate the set yourself
  (grep the subtypes, the call sites) and raise what the claim missed.

## 3. Architecture overview

Give the user the map before the first line of code:

```
## PR #N — <title>
**Goal:** what problem this solves, in 1–3 sentences (from the description/issue).
**Shape:** the components touched and how they connect — a small ASCII diagram when more
than two pieces interact (who calls what, which new type flows where).
**Size:** files, +/−, and how that splits: implementation / tests / docs / mechanical.
**Worth judging up front:** design decisions to weigh before the details — a new
abstraction, a behaviour change, a breaking change, a choice between alternatives.
Numbered, one or two lines each.
```

The up-front list is a preview here: each item comes back as a question of its own, to
answer or comment on, right before step 1 (§4, "Up-front questions"). Don't ask about
them yet.

Then ask both remaining choices in one AskUserQuestion call:

1. **Order**: top-down or bottom-up, with your recommendation first and the reason.
   - *Bottom-up* when the PR introduces building blocks (types, helpers, kernels) that the
     higher-level change is built from: the user can't judge a use without knowing the parts.
   - *Top-down* when the PR is driven by a behaviour change at an entry point and the lower
     changes serve it, or for refactors: show the new flow first, then the pieces it moved.
   - In a layered codebase (e.g. IR → kernels → backend → user API → tests) the layers are
     the natural skeleton either way.
2. **Display** (see §5): terminal, browser page, or VS Code. Recommend the browser above
   roughly 300 changed lines: pasting all of them into the chat gets slow to read and to
   write. Below that, recommend the terminal. Recommend VS Code instead of the browser when
   the user works in VS Code and the Review Together extension is installed (`code
   --list-extensions | grep -q daniglez.review-together`): the same loop, in native
   diff editors with the whole file around each change.

If AskUserQuestion isn't available, ask the same two questions in plain text and wait.

## 4. Plan the route

Write `<tour dir>/plan.json`:

```json
{
  "order": "bottom-up",
  "overview": "Short markdown summary shown at the top of the browser page.",
  "upfront": [
    {"title": "A new RateLimiter class instead of an option on Client",
     "body": "Two classes to keep in step; a `rate_limit=` keyword on `Client` would reuse its retry logic. Worth it?"}
  ],
  "steps": [
    {"title": "New class RateLimiter", "why": "the type the rest of the PR builds on",
     "refs": ["h3:4-12"]},
    {"title": "Its constructor and argument checks", "refs": ["h3:13-30", "h4"]},
    {"title": "Tests", "why": "three testsets, one per behaviour",
     "steps": [
       {"title": "a burst over the limit waits", "refs": ["h20:1-25"]},
       {"title": "the window resets after a minute", "refs": ["h20:26-60"]}
     ]}
  ]
}
```

- `upfront` holds the "Worth judging up front" items of the overview, one per decision,
  with a markdown `body` saying what to weigh and your view. They are numbered 0.1, 0.2 …
  and come before step 1 (see "Up-front questions" below). Leave it out when there is
  nothing to judge before the details.
- Steps are numbered by position (1, 1.1, 1.2, 2 …); don't write ids.
- A ref is `hN` (whole hunk), `hN:a-b,c` (lines of the hunk as numbered by `index --full`),
  or `file:<path>` (every hunk of a file). Split a hunk with ranges when it mixes ideas.
  A range may include context lines; only changed lines count towards coverage, and
  `show` adds a little context around each fragment anyway.
- **One idea per step, and small.** Size follows the idea, not a quota: a new struct, a
  new method, a changed default or a new invariant gets its own step even at 3–10 lines,
  because each is a separate thing to judge. About 25 changed lines is a ceiling, not a
  target — roughly what can be judged without scrolling back; `check` warns above 30.
  Several short steps cost the user only a "next" each; one long step costs attention.
  What merely tags along with an idea (its export, an alias, a one-line registration)
  rides in that idea's step rather than getting one of its own.
- **Cut at statement boundaries.** When splitting a hunk with ranges, cut at a blank line or
  between whole statements, never inside a multi-line call, `@test`, or expression; `check`
  warns when a cut looks like it splits one.
- **Hierarchy for groups**: when several leaves share a theme (testsets, a family of
  methods, call sites of a renamed function), give them a parent step whose `why` is the
  overview; the parent is shown first, as a map of its children, then each child.
- **Tests**: by default a group near the end, one leaf per testset, so each is judged
  against implementation the user has already seen. If a testset only makes sense beside
  its code, put it right after that code instead.
- **Mechanical changes** (renames, signature propagation, code moved between files) get
  `"kind": "mechanical"` — see "Large mechanical changes and data" below. Small ones (a
  dozen lines) can simply be a normal step, discussed in one sentence.
- **Data** (tables, fixtures, meshes, generated files such as durations or lockfiles) gets
  `"kind": "data"`.
- User-guide pages, changelog, version bumps and generated files go last — unless the
  data *is* the change (a table refresh, a regenerated fixture), in which case it comes
  first and the code that reacts to it follows. A docstring is
  not "docs" in this sense: it is the contract of the code beside it and goes in that
  code's step (or the step right after it).

```bash
python3 $T check -d D      # must print "plan check OK" — fix every UNCOVERED range it lists
python3 $T outline -d D    # the route, with sizes
```

Never start the walk with a failing check. Paste the outline into the chat and say "go,
or adjust?" — the user may want to reorder or merge; edit, re-check, continue.

### Up-front questions

Once the route is agreed, and before step 1, put each `upfront` item to the user on its
own, so a design objection is settled (or posted) before they spend attention on the
details it would change:

- **Terminal** (and VS Code without the extension): one AskUserQuestion call, one question per item (at most 4 per
  call; more items take further calls). The header is `0.k`, the question is the item's
  title and the gist of its body, and the options are *Looks fine*, *Discuss first* and
  *Post a comment*, with your recommendation first. Then act on the answers: talk through
  each *Discuss first* item in the chat and wait for the user; post each *Post a comment*
  item as in "Posting comments as you go" — on the changed line that embodies the decision
  (e.g. the new struct's definition), or `--general` when no line fits; a free-text answer
  is a remark to discuss or post as it says. When all are settled, start step 1. Without
  AskUserQuestion, list them numbered and ask for a verdict on each in plain text.
- **Browser**: the page opens on section 0, a box per item with its own thread and reply
  box, above step 1. Messages typed there arrive as `[at step 0.k] …`: answer with
  `reply --step 0.k`, and post comments from there as from any step (then `reply --step
  0.k` with the link). The user starts the walk with Next; don't wait on the items.
- **VS Code extension**: as the browser; the items are in an overview document that opens
  first, one comment thread per item.

### Large mechanical changes and data

Hundreds of identical rename lines or thousands of table rows bury the few lines that
matter. Two step kinds let the script vouch for the bulk, so the user reviews a rule and
its exceptions instead of a wall:

```json
{"title": "Rename fetch_user → get_user", "kind": "mechanical",
 "rules": [{"from": "fetch_user", "to": "get_user"}], "refs": ["h1", "h2", "h5"]},
{"title": "Move the parser tests to their own file", "kind": "mechanical",
 "ignore_indent": true, "refs": ["h2", "h3"]},
{"title": "Refreshed exchange-rate table", "kind": "data", "refs": ["file:data/rates.csv"]}
```

- **mechanical**: every removed line, rewritten by the `rules` (literal by default,
  `"regex": true` for a regex with `\1` groups), must equal an added line of the step —
  with no rules, it must reappear unchanged, which is how moved code is proved. Proved
  pairs are listed by location ("rewritten in place: file: lines", "moved: A:690-1119 →
  B:2-431"); every changed line no rule explains is an **exception, shown in full** —
  that is where the bugs in a rename PR hide (a call re-wrapped, an argument changed in
  passing). `check` reports how much each mechanical step proves; refine the rules until
  the exceptions are only the real edits. Keep the rules few and exact: a broad rule like
  `user` → `account` proves too much to be a meaningful claim.
- **data**: summarised per file — size at head, columns, rows added / removed / changed by
  their first field, which columns changed in the changed rows, and a short before/after
  sample. The full diff goes to a side file (printed by `show`) and folds open on the
  browser page. Data lines count as *summarized*, not shown, and `status` says so.

Proved and summarized lines count as reviewed — the user chose this trade: a proof by
rule is a stronger check of 400 identical lines than their eyes would be. Say so in the
overview when the route has such steps ("the 430 moved lines are proved identical, not
pasted"), and paste them or open the side file if the user asks. Use `ignore_indent` only
when the code really was re-indented (`analyze` marks those blocks); without it the claim
is "byte-identical", which is stronger.

Discuss these steps by what the summary reveals: does the rule match the PR's stated
intent, are the exceptions all legitimate, do the changed columns and row counts make
sense (e.g. "916 new rows, 804 revised, none removed"), is anything in the
sample odd. Offer to open the side file if the user wants to look further.

## 5. Displays

The steps are the same in every display; only where the lines appear changes.

- **Terminal**: `show` prints a header line, for mechanical and data steps a summary,
  and the step's lines already inside a ```` ```diff ```` fence (made longer when the
  lines themselves contain a fence). Paste all of it **verbatim and complete** — every line, no `...`, no "(similar changes omitted)",
  no paraphrase, even for blank or trivial lines. Copy from the tool output rather than
  retyping: a digit changed in transcription is a review of a diff that doesn't exist. Bash output is not reliably visible to the user, so your
  message is the only place they see the lines. If a step feels too long to paste, it is
  too long to review: split it in the plan, re-run `check`, and continue. Leave out only
  the `──── tour status` footer.
- **Browser**: the user drives the tour from the page; see "The browser loop" below.
- **VS Code**, with the Review Together extension: the browser loop below, with VS Code
  as the page. Start `serve` without `--open`; the extension finds the server by itself,
  offers to start, and opens each step as a native diff (base ↔ head) scrolled to its
  lines. Your notes and the discussion are comment threads on each step's first changed
  line, and the user can start a thread on any line. Everything else (notes one step
  ahead, a `wait` always running, `reply`, posting) is the same.
  Without the extension, offer to install it once: `python3 <this skill's dir>/vscode/build_vsix.py`
  prints the `.vsix` path, then `code --install-extension <it>` and the user reloads the
  window. If they'd rather not, run `code <tour dir>/current-step.diff` once; every `show`
  rewrites that file and VS Code reloads it, and the walk runs as in the terminal minus
  pasting the lines.

### The browser loop

(The VS Code extension is a second page over the same server: what follows applies to it
too, with "box" meaning a comment thread.)

The page shows every step with syntax-highlighted lines, your commentary for each step
in a blue box under its title, and a discussion thread plus a reply box under its code.
The user moves with `n`/`→` and `p`/`←`, by clicking a step box or the sidebar, or with
the Back/Next buttons. Each move happens instantly in the page and marks the step shown
(that counts as seen: its lines are on screen). You are not in that loop, so stay ahead
of it:

1. Start the server once: `python3 $T serve -d D --open` (background; it prints its URL).
2. Write your commentary for a step as markdown in `<tour dir>/notes/<step>.md` (e.g.
   `notes/2.1.md`), the same content the terminal step message would carry, minus the
   diff. Write the first two before the user starts. The page picks notes up live.
3. Then always have a listener running: `python3 $T wait -d D` with
   `run_in_background: true`. It exits with one line when the page needs you, and you
   are notified; read its output file, act, and start a new `wait`. There is only one
   listener per tour; a new one replaces the old, which exits printing `replaced by a
   newer listener`: ignore that one.
   - `moved to X; notes needed: X, Y`: write the missing notes (the current step and
     the next one), so the commentary is already there when the user arrives. Getting
     two or three steps ahead is fine on quick steps (tests).
   - `[at step X] <text>`: the user typed in step X's box (`0.k` is an up-front
     question). It is already in that step's
     thread, with a "thinking" indicator. Answer by writing a markdown file and running
     `python3 $T reply -d D --step X --file F`, which ends the indicator. Keep the
     answer in the thread rather than editing the note, so the note stays commentary.
   - `[at step X, line P:N] <text>` (VS Code only): the user started a thread on line N
     of file P at the head, or of the old file P at the base when written `base:P:N`.
     Answer with `reply -d D --step X --line P:N --file F` (the line exactly as printed),
     so the answer lands in that thread. To post a review comment there, `locate -d D P N`
     (add `--old` for a base line) gives the hunk ref for `comment`; pass it `--step X
     --line P:N` too, so the posted link closes that thread's "thinking" marker.
   - A message in a step's box that says what to raise ("comment this", "raise the
     nits", or a plain review remark like "this name is unclear") is the request to
     post: post it, as below. `comment` adds a link to the thread of the step that shows
     the commented lines automatically; if the discussion was in another step, `reply`
     there with the link.
4. The user may also type in the terminal: answer there, and attach a summary to the
   relevant step with `reply` so the page stays the record.

The page's markdown understands `code`, **bold**, *italic*, [links](url), bullets,
`>` quotes, `#` headings and fenced code; numbered lists show as typed; not tables. After changing `tour.py` itself, restart the
server and ask the user to reload once.

## 6. The walk

In the terminal display (and VS Code without the extension), for each step, in order
(parents included). In the browser and the VS Code extension, the same content goes into
notes and threads, as above:

1. `python3 $T show -d D <step>` — this prints the lines and records them as shown.
2. Write the step:

   ```
   ### 2.3 — <title>   (+18 −4 · step 9/21 · 41% of the diff)   ← the header `show` prints
   <one line: why this comes now / how it connects to the previous step>
   <the diff, in terminal mode: everything `show` printed between the header and the
    status footer, context lines included>
   <what it does — the non-obvious parts; skip narrating what the code plainly says>
   <concerns: verified code-review findings on these lines, and anything you noticed —
    bugs, missing cases, style, unclear names — each with file:line>
   → next: 2.4 <title>
   ```

   For a parent step, replace the "(overview — substeps …)" line `show` prints with your
   own overview of its children (for testsets: what each pins down and which earlier step
   it exercises), then continue straight into its first child in the same message — a map
   alone isn't worth a round trip.
3. **Stop and wait.** The user drives the pace:
   - "n", "next", "ok", "go" → next step.
   - A question → answer it (read code, run something if needed), then offer next again.
   - "comment …" or agreeing that a concern should be raised → post it (flow below), then
     go on to the next step in the same message.
   - "back", "show 1.2 again" → `show` that step again.
   - "faster" → combine consecutive steps into one message while their changed lines add
     up to about 25 (a little over is fine; a parent's overview costs nothing) — each
     still shown in full, with its own header.
   - "skip the discussion" → keep showing every step's lines, without commentary.

Be brief by default: the point is speed. A sentence of why plus the real concerns beats a
paragraph restating the diff.

### Posting comments as you go

The user asking for a comment *is* the approval: post it straight away, without a second
round of "post this?". A pending draft keeps the point on the user's mind while they are
trying to move on to the next step; a posted comment lets them drop it. Only the user's
request triggers a post: a concern you raised yourself waits until they say to comment
on it.

When the user asks for a comment ("comment: …", "yes, raise it", "comment on that"):

1. If it is a question ("why is X only checked on write?"), check the code first. If the answer settles
   it, tell them and don't post (they can still say "post it anyway"); otherwise let the
   answer make the comment sharper.
2. Write it in the user's voice — they are the reviewer and it posts from their account.
   Short, concrete, with a suggested fix when there is one; no mention of Claude.
3. Write the body to a file with the Write tool (e.g. `<tour dir>/comment-3.md`) and post:

   ```bash
   python3 $T comment -d D h12:5-9 --body-file <tour dir>/comment-3.md
   ```

   The ref is hunk-relative (`hN:k` or `hN:a-b`); the script finds the path, the file line
   and the diff side (LEFT for removed lines) and posts an inline review comment on the
   head commit. A comment about something the diff doesn't contain (a missing docstring,
   an untouched caller) goes on the changed line that prompted it, naming the real
   `file:line` in the body; use `--general` when no changed line fits.

   If `comment` refuses because the PR head moved since `init` (the author pushed during
   the review), tell the user: the comment would land on the old commit as outdated, and
   the new commits aren't in the tour. Offer to rerun `init`, which archives the walk, and
   re-plan what changed; post with `--allow-moved` only if they want it on the old commit.
4. In the same message, show what was posted — anchor, body, URL — and carry on with the
   next step (it is the user's "then next" in one go). If they want it changed, "amend it"
   or "delete it" is one command, using the number `comment` printed:

   ```bash
   python3 $T comment -d D --amend 3 --body-file <tour dir>/comment-3.md
   python3 $T comment -d D --delete 3
   ```

Always pass bodies as files: a body built inside a double-quoted shell string turns
`` ` `` `$` `"` into `\`` `\$` `\"` in the posted comment.

### Folding in the code review

When the background agent's notification arrives, take its findings one by one:

- **Verify each before raising it**: read the code yourself. A finding that doesn't hold up
  is dropped silently — the reviewer agent is often wrong in confident language.
- `python3 $T locate -d D <file> <line>` tells you which hunk and step hold the line.
- Hold a verified finding until its step and raise it there as a concern. If its step was
  already shown, raise it at the next pause ("a finding on step 1.2 came in: …"). Findings
  on lines outside the diff go in the wrap-up.

## 7. Wrap up

```bash
python3 $T status -d D     # must say COMPLETE (exit 0)
```

If any data lines were summarized rather than shown, say so in the summary, with how
many and where the full diffs are — the user should never believe they saw lines they
only saw counted.

Fold the wrap-up into the last step's message rather than spending another "next" on it.
If `status` doesn't say COMPLETE, show the steps it lists first — the tour isn't done until
every changed line has been seen. Then summarise: steps walked, comments posted (with URLs),
findings raised and dropped, and open questions the user wanted to follow up. List the
concerns you raised that the user didn't comment on, numbered, and offer to post any of
them in one go ("post 1 and 3") — a real bug shouldn't end the tour unposted just because
the conversation moved on. If the
background review hasn't reported yet, say so and offer to wait for it; its findings can
still be raised (and commented on) after the walk. Approving or
requesting changes is the user's call: do it (`gh pr review … --body-file`) only when they
ask. In the browser or VS Code, put the wrap-up in the last step's thread too, and keep the server
and a listener running while the user may still act from the page; stop both (by task
id) once they say they're done. Remove the code review's worktree if
it was left behind: check with `git -C <worktree> status --short` and that its branch has
no commits beyond `origin/main`, then `git worktree remove <path>` and delete the branch.
