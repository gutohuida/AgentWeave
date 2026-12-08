# AGENTS.md — guide for any AI coding agent working on AgentWeave

**The full guide is [`CLAUDE.md`](CLAUDE.md). Read it. It is not Claude-specific despite the name;
it is simply the file this repository's own tooling loads automatically.**

This file exists because Codex, Kimi, OpenCode and others look for `AGENTS.md` rather than
`CLAUDE.md`. It deliberately does **not** restate the guide: two documents describing the same
repository is how both of them end up wrong (this one once documented, for weeks, a watchdog, a Git
transport and a role system that had all been deleted). Below is only what you need before you
have read `CLAUDE.md`.

## The things that catch everybody

- **This repository is AgentWeave's source code first.** It is also built with AgentWeave
  (dogfooding), so `.agentweave/` (gitignored) and `spec/` (tracked) at the root are real project
  state: never delete them as cleanup. Throwaway runs of the product belong in `testbed/`.
- **Specifications live in `spec/`, owned by the Hub** — change them through the app or the Hub's
  tools, never by editing `spec.json`. `openspec/specs/` is frozen; don't edit it.
- **Don't point a Hub you are editing at this repo**, and never touch the operator's Hub on
  `:8000` (see `CLAUDE.md`, "The Hubs on this machine").
- **Don't invoke `aw-*` skills here.** They are a feature AgentWeave ships to its users.
- **Deleted, and not to be recreated:** `watchdog.py`, `messaging.py`, `runner.py`,
  `transport/local.py`, `transport/git.py`, the role subsystem. The Hub owns execution.
- **No heavy test runs on this machine.** Use `py -3.11`, never bare `python`. Run the tests for
  what you changed and `py -3.11 scripts/checks/sweep_check.py`; the full Hub suite is the pull
  request's CI. Commands: `CLAUDE.md`, "Quick commands".

Never mark a task complete because a plan exists. Only working, verified implementation closes one.

## Skills

Hand-written skills live in `.claude/skills/`; Claude Code and OpenCode read them there.
`make sync-skills` mirrors them to `.agents/skills/` (Kimi) and `~/.codex/skills/` (Codex has no
project-level discovery).
