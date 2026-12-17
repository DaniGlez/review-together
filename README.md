# review-together

Tired of reviewing humongous piles of AI-generated code by eye, the caveman way? Not yet ready either to simply give up and just let Dario take the wheel so that your software-factory-factory merges the code in your name without you ever taking a look at the code? Here's my attempt of a better agent-enhanced manual review workflow.

## What's this!? What's this!?

A [Claude Code](https://claude.com/claude-code) skill for reviewing a pull request together with your agent. It presents the changes in conceptual order and small steps, rather than by file priority; thus, it facilitates manual code review while leveraging agentic assistance. 

This has been built with Claude for Claude, but with some adaptation (or, quite possibly, none at all) it might work well with other agents, though I have not tested that. Similarly, it relies on the GitHub CLI; make sure to adapt it to other git clients / platforms, if needed.

Here's how it works: Claude reads the whole PR first, gives you an architecture overview, puts the design questions worth settling up front, and then walks you through the change step by step: bottom-up (the new type before the code that uses it) or top-down (the entry point before the plumbing). You judge; Claude explains, points out what looks wrong, and posts your inline comments on the PR as you go.

A script verifies that every changed line passes before your eyes. `scripts/tour.py` cuts the diff into hunks, refuses a route that leaves any changed line out, prints each step's lines exactly as they are in the diff, and tracks what you have seen. Large mechanical changes (renames, moved code) are proved by rule, with only the exceptions shown; data files are summarised.

A background `/code-review` runs while you walk; its findings are verified and raised at the steps they concern.

## Displays

- **Terminal:** each step's lines pasted into the chat.
- **Browser:** a live local page you drive with Next/Back, with Claude's notes and a discussion thread per step.
- **VS Code:** native diff editors, a step tree and comment threads, through the extension in [`vscode/`](./vscode).

If you're doing remote development, you might want to forward the browser view or something like that.

### Supported languages

How code is rendered depends on the display:

- **Terminal:** plain diff text, no highlighting.
- **VS Code:** your editor's own syntax highlighting, so whatever languages your VS Code setup supports.
- **Browser:** a small built-in highlighter in `scripts/tour.py` (stdlib only, works offline) that colours keywords, strings, comments, numbers and macros for **Julia** (`.jl`), **Python** (`.py`) and **TOML** (`.toml`). Files in other languages are shown as plain text: every changed line is still there, just without colours.

These are the languages I happen to work in, so please tailor it to yours. Adding a language takes two edits in the "syntax highlighting" section of `scripts/tour.py`: map its file extension to a name in `_LANG` and list its keywords under that name in `_KW`. The tokenizer (`_TOK`) assumes `#` comments, so languages with `//` or `--` comments need a small tweak there too. Similarly, `DATA_EXT` and `TABLE_EXT` decide which files `analyze` suggests summarising as data rather than walking line by line; they include a couple of formats from my own field (`.gfc`, `.sp3`), so swap in whatever your repositories are full of.

## Install (for Claude)

```bash
git clone https://github.com/DaniGlez/review-together ~/.claude/skills/review-together
```

Needs Python 3 and the [GitHub CLI](https://cli.github.com/) (`gh`, logged in). For the VS Code display, build and install the extension once (no npm needed):

```bash
python3 ~/.claude/skills/review-together/vscode/build_vsix.py
code --install-extension ~/.claude/skills/review-together/vscode/review-together-0.1.0.vsix
```

## Use

In Claude Code, inside a clone of the repository:

```
/review-together 123            # a PR number, URL or branch
/review-together origin/main...HEAD   # or unpushed work, as a git range
```

Claude asks for the order and the display, shows the route for you to adjust, and starts. Say "next" to move on, ask anything, or say "comment …" to post.

## Feedback

This is mostly a proof-of-concept, but it seems to work better than just using stuff like the GitHub interface. In keeping with the spirit of vibe coding, this is basically vibe coded; so, as the MIT license says, review and use this code / instructions at your own risk, or just take this idea and make something even better. I'm open to feedback, comments, suggestions, criticisms, and denouncements, but I don't promise an answer.

## License

[MIT](./LICENSE)
