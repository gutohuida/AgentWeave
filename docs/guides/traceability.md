---
description: How to answer "who made this, and why?" — task stories, requirement stories, evidence, traces, the ledger and usage.
---

# Traceability

*Nothing appears out of thin air.* For anything an agent produced, AgentWeave can tell you who
made it, on whose instruction, against which requirement, with what proof, at what cost, and who
approved it. This page shows where each of those answers lives.

## Start from the work: the task story

Open any task and its **Story** is the whole history, in time order, cause before effect:

- who created it, and from which specification;
- every status move, with **who** made it (you, an agent, or the Hub itself), from which run, and
  why;
- every run that worked on it, with model, duration, tokens and cost, and links to its
  **conversation** and its **trace**;
- every piece of evidence: the summary, the command and output (**Show the proof**), and the
  reviewer's verdict with its reasoning;
- checks, questions asked of you, divergences, and the **merge**: which commit landed on which
  branch.

A strip at the top sums it up: state, cost, runs, evidence, and the merged commit.

<figure class="aw-shot" markdown>
![A task story: created by planner, two builder runs, a resolved divergence, evidence accepted by reviewer with its reasoning, merged into main](../assets/screenshots/task-story-light.webp#only-light)
![A task story: created by planner, two builder runs, a resolved divergence, evidence accepted by reviewer with its reasoning, merged into main](../assets/screenshots/task-story-dark.webp#only-dark)
</figure>

## Start from the intent: the requirement story

On the **Spec** tab, every requirement opens to its story:

- **How it changed.** Each wording it has had, as word-level diffs, with who changed it and when.
- **Evidence.** What proved it, for which wording.
- **Tasks.** What served it.
- **Drift.** Whether the files its evidence was about have changed since.

The evidence is tied to the exact wording it proved. When a requirement is reworded, old evidence
becomes *stale*, and it never silently counts for the new statement.

## Start from the code: commits

Every merge AgentWeave makes is an ordinary git commit on your main branch (*Integrate INV-1: Round tax half-up to the
cent*; its body names the merged commit), made by `AgentWeave <agentweave@localhost>`. The commit it merges is the one the
accepted evidence names. From a commit you can find the task, and from the task, everything above.

## What one turn did: traces

Every agent turn is recorded as a **trace**: a waterfall of the run, its model calls, tool calls,
permission waits, questions to you, and message deliveries, each with its timing and attributes.
Open it from the **trace** button on a turn, a run in a task story, or **Trace of the last turn**
in a conversation's menu.

The Hub's own work, such as API requests and background jobs, is traced too, with content
redacted. Under **Project settings → Traces** you can download traces as OTLP JSON, or
send them to your own OpenTelemetry collector. Export is off by default.

## What the project did: the ledger

**Project settings → Budgets** shows the project's ledger, its account book, built only from what the Hub recorded:

- **Spent**: dollars (an API-equivalent estimate, where the runner reports one) and tokens;
- **Merged into main**, and anything approved but skipped;
- **Divergences**: runs that ended without doing what they were bound to;
- **Tasks**, by where they came from;
- spend by day, by agent and by task, and the messages between agents.

<figure class="aw-shot" markdown>
![The ledger: spent, merged into main, divergences and tasks, with spend by day, agent and task](../assets/screenshots/ledger-light.webp#only-light)
![The ledger: spent, merged into main, divergences and tasks, with spend by day, agent and task](../assets/screenshots/ledger-dark.webp#only-dark)
</figure>

**Project settings → Logs** has the project's raw event stream, which you can filter and pause.
**Project settings → Traces** holds the project-wide traces view; a request to see a task's or a
spec's runs' traces opens it showing those runs. In a thread, **Trace of this thread** and **Trace
of the latest run** open a Trace tab in its side panel.

## History retention

**Project settings → History** decides how long each kind of history stays in the live database,
in whole days, and what happens to older rows: **archive** or **delete**.

| Kind | Default |
|---|---|
| Traces | 14 days, archived |
| Test results | 14 days, archived |
| Agent output | 90 days, archived |
| Event log | 30 days, deleted |

- **Some history is always kept.** Agents' text output, each test's newest 100 results (so its
  flake rate does not change), and everything a checkpoint cites.
- **The archive is a SQLite file per project**, beside the Hub's data unless you choose another
  folder. A row leaves the live database only once the archive holds an identical copy; while the
  archive cannot be written, nothing of that kind is removed and the page says why.
- **Dashboards read both.** A dashboard query over these four tables reads live and archived rows
  as one, so a saved panel answers the same after its rows move.
- The page shows each kind's row count, size and oldest row. Before a shorter window is saved, it
  shows how much the next pass will remove and asks you to confirm.
- Deleting a project leaves its archive in place; the confirmation names its path.

## Usage, honestly

- Every run records its usage as **measured** (from what the provider reported) or
  **unavailable**. Unavailable is never shown as zero.
- Spend leads with each harness's own unit: **dollars** for Claude, **AI credits** for Copilot,
  **total tokens** (cached input included) for Codex. Hover a Codex figure for its fresh input,
  cached input, output and reasoning tokens.
- A Copilot, Codex or OpenCode figure carries a dollar estimate after it, marked approximate, for example
  *340 AI credits (≈ $3.40)*. Copilot is priced at $0.01 a credit; Codex at its model's input,
  cached-input and output prices. OpenCode shows tokens, with its dollar figure marked approximate. The estimate is fixed when the turn is recorded. A Codex turn
  with no token breakdown, or on a model with no price, has no estimate and counts as unpriced.
- A Claude figure is a bill when the turn ran on an API key or paid extra usage, and is marked
  approximate when it ran on a subscription's included allowance or the Hub cannot tell.
- A total across harnesses is one approximate dollar figure, with each harness's part on hover,
  and says when it leaves turns unpriced. A build's dollar cap counts the estimates.
- The Hub's own background model calls (titles, checkpoints, vault work) are counted, and shown
  as *by the Hub*.

## Identity is never self-declared

All of this holds only because attribution cannot be forged. Each run gets its own short-lived
credential, and the Hub decides who is acting from that credential alone. Nothing an agent writes
in a request can change who it is. An agent cannot approve its own work, decide its own evidence,
or move a specification's phase.
