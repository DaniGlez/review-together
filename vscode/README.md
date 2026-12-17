# Review Together for VS Code

The VS Code display of the `/review-together` skill: the same route, Claude's notes and
discussion as the browser page, but in native diff editors with your theme, syntax
highlighting and the whole file around each change, and with the discussion in VS Code's
own comment threads. (The diffs are virtual documents, so language-server features such
as go-to-definition usually don't work in them.)

It is a client of `tour.py serve`, like the browser page. It finds the tour by itself
(`~/.cache/review-together/CURRENT` → `serve.url`), so there is nothing to configure.

## Install

```bash
python3 build_vsix.py
code --install-extension review-together-0.1.0.vsix
```

No npm needed: the extension is plain JavaScript with no dependencies, and
`build_vsix.py` packs it.

## Use

Run `/review-together` in Claude Code and choose the VS Code display. When Claude
starts the tour server, the **Review Together** view in the activity bar shows the route
and offers to start.

- **Moving:** `Alt+N` next, `Alt+P` back, the arrows in the view's title bar, or click a
  step (in the Review Together view; a thread opened from the Comments panel also opens
  its file as a diff). A step opens as a diff of the file at the base and at the head, scrolled to its
  lines, which are marked with a bar in the gutter. A step spanning several files lists
  them under it.
- **Up front:** when the plan has design questions to settle before the walk, the route
  starts with an overview document that holds them, one thread per question.
- **Talking to Claude:** each step has a thread on its first changed line: the step's
  title and why, Claude's note, then the discussion. Reply there. To ask about a
  particular line, start a new comment on it (the `+` in the gutter): Claude gets the
  line with your message, and the answer comes back in that thread. Typing `n` in a reply
  box moves on, as on the page.
- **Status bar:** whether Claude is listening, working on your message, or not
  listening (then reply in the terminal).

What you type is a message for Claude, not a GitHub comment: say "comment this" and
Claude posts it on the PR from your account, as in the other displays.

The base side is rebuilt from the head and the diff, so its line numbers always match
the tour's hunks, even when the base branch has moved since.

## Settings

- `reviewTogether.followCurrent` (on): when the tour moves elsewhere (the browser page,
  or Claude running `show`), open that step.
- `reviewTogether.cacheDir`: where `tour.py` keeps tours, if not the default.

## Test

```bash
node test/smoke.js
```

Builds a throwaway repo and tour, starts `tour.py serve`, and drives the extension
against it with a stand-in `vscode` module.
