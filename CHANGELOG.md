# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---
## [Unreleased]

---
## [2.6.2] - 2026-12-22

A small release: Claude Opus 5.6 and Sonnet 5.6 are in the model catalog, and the `opus` and
`sonnet` aliases run them.

### Changed

- **Claude offers Opus 5.6 and Sonnet 5.6** (`claude-opus-5-6`, `claude-sonnet-5-6`, each with a
  1M context window), matching Claude Code 2.1.355. The `opus` and `sonnet` aliases now run them,
  and Sonnet 5.6 is the default Claude model, so the mender runs on it when you have not chosen
  its model. Opus 5.5 and Sonnet 5.5 stay in the list, and a runner or agent already set to
  either keeps working. Update Claude Code to 2.1.355 or later; older versions still send the
  aliases to 5.5. (#58)

---
## [2.6.1] - 2026-12-14

A small release: long Copilot and Codex background calls no longer fail on Windows, and the model
catalog is refreshed to the newest Claude Code, Codex, Copilot and OpenCode CLIs.

### Changed

- **The model catalog matches the newest CLIs** (Claude Code 2.1.346, Codex 0.177.3, Copilot
  1.0.125, OpenCode 2.5.1). Claude offers `claude-fable-5-2`, and the `fable` alias now runs it.
  Codex's list starts with its new default `gpt-6.3-astra` (priced, so its spend is shown in
  dollars), and `gpt-6.1-sol`'s context window is 500K. Copilot's list is the 35 models Copilot
  itself names; OpenCode's free models are refreshed. A model you already chose that left a list
  keeps working.

### Fixed

- **A long Copilot or Codex conversation gets its checkpoint summary again on Windows.** Copilot
  and Codex background calls (checkpoints, titles and other one-shot calls) put their prompt on the
  command line, which Windows caps at 32,767 characters; a checkpoint prompt is far longer, so it
  failed with `WinError 206` and the conversation kept only its Hub-made title. The prompt now goes
  in on stdin, as Claude's and OpenCode's already did. (#54)

---
## [2.6.0] - 2026-12-10

OpenCode joins Claude, Codex and Copilot as a fourth runner. The knowledge vault becomes something
agents use: they search it, every turn carries a small index of the lessons that matter, and each
task's briefing carries the lessons and facts its work touches. Lessons are learned from send-backs,
each of which now says whose fault it was. Agents can propose settings changes for you to apply, and
reviewers see whether a change's tests really fail without it.

### Added

- **OpenCode is a fourth runner.** Create an OpenCode runner in the app and pick its model from the
  providers it is signed in to, OpenCode's free models included. A provider signed in with
  OpenCode's own login is found without setup, or you add one under **Project settings → OpenCode
  sign-ins**. The Hub warns before a turn when OpenCode is missing, too old or signed out. Turns run
  in a Hub-owned OpenCode with the same timeline, tools, permission postures, context meter and
  background calls as the other runners; spend leads with tokens and an approximate dollar figure.
  **The repository's own OpenCode setup** (Ignored by default, or Honoured) decides whether a
  repository's `opencode.json` and `.opencode/` apply.
- **Agents search the vault.** `vault_search` returns the five best sources and facts for a query,
  with filters by kind, type, date and source; `vault_map` pages through the vault 50 entries at a
  time; `vault_fact_uses` lists the requirements citing a fact. Facts carry aliases, and the
  manager can add them to existing facts in one pass. Every search is recorded for Dashboards.
- **Lessons have a trigger, a rule and a life cycle.** A lesson is its own vault entry naming the
  paths, capability or send-back reason it applies to. Build retrospectives and work- or spec-side
  send-backs produce candidates; a challenger on its own model checks each one; a lesson that
  repeats or stands long enough is promoted, and one whose files are gone is retired. The vault's
  Lessons view lists them by state and lets you retire any.
- **Every turn carries a small vault index.** A **Knowledge vault** section lists pinned lessons
  first, then the most-used promoted ones. **Index size** is Small (3), Medium (7, the default) or
  Large (16). From the vault you pin a lesson, unpin it, or keep it out of the index, and see the
  index exactly as the next turn will carry it.
- **Task briefings carry what applies.** A build briefing shows up to three matching lessons under
  *Shown because*, and the facts its requirements cite with their source passages and any warning.
  The reviewer is shown the same. Whether runs read and name what they were shown is queryable.
- **Every send-back says whose fault it was**: work, spec, harness, merge or paperwork. The Hub
  sets the plain cases, a classifier manager job labels the rest from the check output (and can
  label past send-backs), the builder may contest, and you can overrule. The model record charges a
  model only for work-side send-backs, and spec-side ones to the model that wrote the spec.
- **Agents propose settings changes; you apply them.** A proposal appears in its conversation and
  on the Overview (with a badge counting open ones), showing each setting's current and proposed
  value and why. You can edit values or drop settings, then **Apply** (validated as its own screen
  would) or discard. Agents still cannot change a setting themselves.
- **Evidence is shown to fail without the change.** Test evidence names its tests, each expected to
  fail first or to pass as a guard. At hand-in the Hub runs them on the code before the change and
  flags any outcome that contradicts its mark to the reviewer, who also sees the test lines the
  change removed and the tests it no longer runs. **Test file patterns** says which files are tests.
- **Parallel tasks see what their siblings changed.** A builder is told when another running task
  touches the same files, a hand-in that would not merge cleanly is refused, and landed work is
  merged into running branches it overlaps, with a note to their builders.
- **The pre-mortem learns from this project's past.** It runs once on requirements and once on the
  build's tasks, given the lessons and send-backs that match. Reviewers see its findings, and a
  send-back says which finding it matches; a saved dashboard shows which came true.
- **An approved roadmap can be edited without re-approval** by an agent working on it, as long as
  no Building or Built slice is touched. The roadmap page can now move an Approved slice too.

### Changed

- **Pull-request checks are status marks** with a word, icon and colour, each opening its run, on
  the build screen, the spec page and the task view.
- **The new-thread screen keeps what you left** — text, agent and choices — and a new thread starts
  with the last thread's agent, model, effort and permissions, remembered per project.
- **A build's progress counts approved tasks**, landed or waiting to land.
- **The conversation view lands at the start of the agent's answer** instead of following its end.
- The Overview's profile list and status panel, and the spec side panel's loading state, are
  redrawn.

### Fixed

- Taking a roadmap's *draft the next slice* offer always opens a new conversation for the slice.
- A client resetting during connection no longer leaves the Hub running with no listener on Windows
  (F1226).
- OpenCode writing its sessions no longer makes every model lookup re-run it, which slowed the whole
  app (F1227).

---
## [2.5.0] - 2026-12-03

The Hub stays fast and bounded as a project's history grows. Pull-request builds land every task
and say truthfully what landed, and your local main and the remote's stay one main. Copilot can run
through its SDK with a long context window, a long command no longer ends a Codex or Copilot turn,
and spend is shown in each harness's own unit with a dollar estimate.

### Added

- **History retention.** **Project settings → History** sets, for traces, test results, agent
  output and the event log, how many days each stays in the live database and whether older rows
  are archived or deleted. Defaults: traces and test results 14 days, agent output 90 days (all
  archived), event log 30 days (deleted). Agents' text output, every test's newest 100 results and
  everything a checkpoint cites are always kept. The archive is a SQLite file per project, beside
  the Hub's data unless you choose another folder. The page shows each kind's size and oldest row,
  and a shorter window shows what it will remove before you confirm it. Deleting a project leaves
  its archive in place.
- **Dashboards read archived history.** A dashboard query over traces, test results, agent output
  or the event log reads the project's live and archived rows as one table, so a saved panel
  answers the same after its rows are archived.
- **Main stays in sync with the remote.** With **Keep main in sync with the remote** on (it follows
  pull request landing until you set it), the Hub fetches the remote's main, brings its commits in
  and pushes yours, with a lease and never a force-push. A direct landing is checked on the remote's
  main and pushed before its tasks read landed; a refused push is rebuilt and checked again. When
  both mains moved, a clean merge is pushed; a conflict changes nothing and the Overview and the
  build say the two have split, and why.
- **A pull-request host setting.** **Project settings → Landing → Pull-request host** is *Auto*
  (pick the host from the remote's address) or *GitHub* (a GitHub Enterprise remote, or one reached
  through an ssh alias). Every pull-request call goes through that host, which refuses any CLI call
  outside its allowlist. The Hub still never asks for or stores a host token.
- **Copilot through its SDK.** A Copilot entry in a profile's pool chooses its transport, **ACP** or
  **SDK**. An SDK runner uses the Copilot CLI installed on the machine, and its profile has a
  **Default context window**, **Long** (the default) or **Standard**, that a thread may change
  before its first turn. The context meter measures against the window the turn really ran with.
  Changing the transport starts a new Copilot session on the next turn and keeps the thread.
- **A quiet turn is shown, not killed.** A Codex or Copilot turn with no activity for 60 minutes
  raises a notice naming the agent and how long it has been quiet. Time spent waiting on you does
  not count. The notice clears when the turn shows activity or ends, and never stops the run.
- **Agents follow the code over stale instructions.** Every agent's context opens with a precedence
  rule: where documentation and code disagree, follow the code and name each inconsistency; what you
  recorded in the Hub (an approved spec, your messages and answers, project instructions) wins over
  the code, and the agent raises the conflict with a non-blocking question. Instructions taken from
  a project's `AGENTS.md` are marked as documentation.

### Changed

- **Spend is shown in each harness's own unit.** Claude in dollars, Copilot in AI credits (from the
  recorded nano-AIU, no longer a count of premium requests), Codex in total tokens. Copilot and
  Codex figures carry a dollar estimate in parentheses, marked approximate, fixed when the turn is
  recorded. A total across harnesses is one approximate dollar figure with each part on hover, and
  says when it leaves turns unpriced. A build's dollar cap counts the estimates. A Claude figure on
  a subscription's included allowance is marked approximate. Cost per turn, harness and model is
  queryable in Dashboards.
- **A long command does not end a Codex or Copilot turn.** The Hub no longer ends a turn for how
  long it has run, and no error advises splitting work to fit a time limit.
- **Pull-request builds land every task without hand repairs.** Every push to the build branch
  descends from the last one, a landed task stays landed, a merged PR marks every task pushed to it
  landed, a task with nothing to land counts as done, and a merge-needed send-back names the branch
  to merge. Opening a build from the side panel asks GitHub about its pull request.
- **Evidence is recorded only against a commit on its task's branch.**
- **A half-removed task checkout is recovered** instead of refused; one whose files differ gets a
  fresh checkout and shows where the old folder was left.
- **The Hub stays fast as history grows.** Screens read each spec file once and issue the same
  number of queries however many builds, roadmaps and tasks a project has; the evidence list loads
  a page at a time; live updates are gathered into at most one request per resource a second; the
  Running list stops re-reading finished builds; SQLite's page cache is sized for a multi-GB
  database. Finished conversations the Hub created are archived automatically (readable and
  unarchivable under **Show archived**).

### Removed

- **The *One commit per build* setting.** A stored value is ignored.
- **GitHub-named Hub routes and events**: `GET /main/github`, `POST /main/update` and the
  `main_behind_github` event, replaced by host-neutral ones.

### Fixed

- A CI check name containing a comma, such as `test (ubuntu-latest, 3.11)`, is kept whole, and a
  listed name that no check carries is named (F1218).
- The runner-configuration guard no longer holds a review for files unchanged since the
  merge-base, and an Allow holds for the same content (F1225).

---
## [2.4.0] - 2026-11-24

The project UI gets leaner and says more. The top bar drops to six tabs, the Overview opens on a
Dashboard and a Briefing, background manager work shows while it runs, and the Vault page says what
it holds. Spec authoring asks the operator only what only they can decide, and a pre-mortem reads
each draft before it is approved.

### Added

- **The Overview has Dashboard and Briefing tabs.** The Dashboard opens with a health band
  (Healthy, Needs you or Trouble) and the cause behind it. Below it are what needs you, a main tile,
  a spend tile, what is running, what finished today and the builds in progress. The Briefing gives
  the same picture in sentences, counts what finished since your last visit, and shows a short
  manager note. Drag a tab to choose which one the Overview opens on. Every item opens its detail
  (`0191`).
- **An Overview note manager job.** It writes the Briefing's note on what changed since your last
  visit and anything that looks wrong. It fires when a new visit starts and something changed, or
  when you press **Refresh note**. It never runs on a timer.
- **Manager work is visible while it runs.** Every manager job and the mender announce when a run
  starts and ends. A manager icon sits on the item a run works on: a spec's vault warnings, the
  Vault, a build retrospective. The top bar shows a live count with a popover. **Settings → Manager**
  has a run log grouped by job, with trigger, duration, outcome, cost and the reason for a failure.
  A failed run stays marked until you have seen it.
- **The Vault page opens on an Overview** of what the vault holds. It shows the important facts
  (those contradicted by a spec, cited by a spec or opened by agents), the sources agents open most,
  and what was added last. Facts get a view of their own. One search finds the text in facts, in
  source names and in the text inside documents, with matching lines and their line numbers.
- **A Pre-mortem manager job.** You switch it on per project. It assumes a drafted change shipped
  and failed, and writes down how. It fires when a document's acceptance criteria are written, or
  when you press **Run a pre-mortem**. The author answers each finding, or all of them at once, with
  a note (`answer_pre_mortem`). Until every finding is answered, the Check shows a
  `pre_mortem_unanswered` gap. The pre-mortem shows at the end of the Document tab and on the spec
  page.
- **Requirements name the vault facts they rest on.** A requirement may list in `facts` the facts
  its author used. The spec-vault check also names facts that may back each requirement. The full
  spec page shows these beside the requirement, marked as possible and not confirmed. They raise no
  warning.
- **A thread's side panel has a toggle button**, and Ctrl+Alt+B (Cmd+Option+B on macOS) shows or
  hides it, even from the composer.

### Changed

- **The top bar shows Overview, Tasks, Profiles, Spec, Vault and Dashboards.** The Activity, Jobs,
  Checkpoints and Chapters tabs are gone, and their contents moved:
  - A thread's traces and checkpoints open as tabs in its side panel. A profile's page lists that
    profile's checkpoints.
  - Logs, the project-wide Traces view and Jobs are now sections of Project settings.
  - The ledger is now in Budgets.
  - Chapters is a link on the Overview.

  Old links and command-palette entries still open the new home.
- **The spec journey spends your attention only on your decisions.** At intake, the agent first
  repeats back in plain words what you are trying to achieve, and waits for you to confirm. Then it
  shows how the system works today and how the idea fits. It asks at most three questions per reply,
  each naming why it matters, and offers ideas separately from its questions. It records the size
  and tells you rather than asking. It advances steps itself once there is nothing to ask. It shows
  only the requirements and criteria it is unsure of.
- **At the tasks step the spec author sees every profile's whole pool,** so it can name a
  non-default builder or checker entry.
- **A continued thread keeps its document.** A checkpoint cutover or a continued conversation stays
  bound to the same spec document, and its pre-mortem findings carry over.
- **Threads started by flows, builds and the mender keep their creation-time names**, such as
  `<profile> · work turn 2: <task>`. No model call is spent on titling them.

### Fixed

- The Overview's *finished today* counts from the start of your local day, not from UTC midnight.
- A build retrospective's manager run is matched to its build and labelled by id or path.

### Upgrade notes

- **Migration `0191` runs at the next Hub start.** It adds two tables, `overview_visits` and
  `overview_notes`. No existing row is read or rewritten.
- **The Pre-mortem and Overview note jobs are off until you switch them on** in Settings → Manager.
  Each needs a runner.
- **Bookmarks to the removed tabs** (`activity`, `logs`, `traces`, `jobs`, `checkpoints`, `thread`)
  still work. They redirect to the new home.

---
## [2.3.0] - 2026-11-22

Profiles become what you manage. A profile owns a pool of runners and models, a chat can use any
model of any provider, and duplicate profiles fold into one with their history kept. Landing gets
cheaper and fairer: slow checks run once per landing batch, flaky tests are quarantined, and a
failure is held against a task only when it reproduces there. AgentWeave also updates itself, and a
Hub run from a git checkout updates the same way.

### Added

- **A profile has a pool of runners and models.** A task's builder and checker runs take an entry
  from the pool: the Build choice first, then the spec's recommendation, then the default. They keep
  that entry for every later run and re-review, and each run records what it launched with (`0186`,
  `0187`). A pool entry can name any catalog model by provider and model, and the Hub makes the
  runner for it.
- **A chat can pick any model of any provider.** Only its CLI is fixed after the first run.
- **A Profiles tab, and a page for each profile.** A held profile shows the queue's reason. Profile
  and thread names link to that page from the thread bar, task cards, the build page and the
  Overview. The agent settings screen now lives inside the Profiles tab.
- **Fold duplicate profiles into one.** You see a preview first. Their pools are merged, open work is
  re-pointed and history is kept (`0189`).
- **One profile can run several tasks at once.** This is a per-project switch, off by default. A chat
  opened with it on works in its own worktree on `thread/<agent>/<lineage>` (`0183`, `0184`).
- **Slow checks run once per landing.** Approved work lands in batches, and the landing checks run
  once on the whole batch. A check can run *before review and at landing*, *before review only* or
  *at landing only*. How many checks the Hub runs at once is a Hub setting (default 2) (`0180`).
- **Flaky tests are quarantined.** The Hub keeps a flake rate for each test. A test whose rate is
  above the project's threshold (default 0.05) is quarantined: it still runs, but its failures count
  against no gate. It is released after a run of consecutive passes (default 20). You can mark a
  test *Never quarantine*, and the Overview lists the quarantined tests (`0182`).
- **Landing time is measured.** Each landing batch records when it was ready, when its checks got a
  slot, when they ended and how many runs it took. Every project gets a *Landing time and flaky
  tests* dashboard (`0181`).
- **A check that cannot run says so.** *Could not run* is a result of its own. It is not a pass, it
  is not held against the work, and it lists what was missing.
- **A landing failure is held against a task only when it reproduces there.** A disturbed landing run
  is run again. A failure that reproduces on no task is listed as flaky rather than sent back.
- **The build view** shows every task and run of a build: totals, a timeline per task, checks and
  loops folded in, and the trace, with live updates.
- **The spec home** shows what is being built, what was built and how it relates. A project with no
  specs is offered a start, and a system map proposes capabilities as draft changes.
- **Roadmaps have their own page,** with per-slice progress. A slice drafted from any entry point
  opens at the journey's intake step.
- **Reference a spec from the composer.** Typing `@` lists the project's specs above files, newest
  first. Picking one inserts a box that deletes as a single character and is sent as
  `[spec: <title>](<id>)`.
- **Every spec entry point leads into the journey.** A thread owns the document open in it (`0188`),
  and an agent that creates a document in a thread without one opens it there.
- **A gap left open on purpose.** The author or the operator can acknowledge a gap with a reason,
  and *ready to approve* counts it as handled (`acknowledge_spec_gap`, `0179`).
- **Acceptance criteria are checked against today's code before the build.** An agent confirms each
  criterion as new behaviour or as a guard on behaviour that already holds
  (`confirm_acceptance_criteria`, `0185`).
- **AgentWeave updates itself.** The app checks for a newer release, backs up the database, upgrades
  with pip and verifies the new Hub. If anything fails, it rolls back to the previous version and
  database. The Update button and *Update automatically when I open AgentWeave* are in App settings.
  A Hub run from a git checkout updates from local `master` the same way, and runs the migrations on
  a copy of the database first.
- **Dismiss a build from the sidebar** while it needs you. A new stall, question or stop brings it
  back (`0190`).
- **A thread shows when its checkout is being prepared**, and a new thread opens as soon as it
  exists.

### Changed

- **New words in the app: profile, thread and run** replace agent, conversation and turn, in the app
  and in what agents are told. Tool parameter names such as `to_agent` and `assignee` are
  unchanged.
- **A build with two profiles can no longer deadlock.** Authority goes by profile, and independence
  goes by thread. A builder profile never reviews its own task. Another thread of the checker profile
  may review work that an earlier thread of the same profile completed. A stall names its cause and
  offers its remedies, and a check that is still running is not a stall.
- **The mender wakes only for real stalls.**
- **A chat's model and effort stay in the chat.** They no longer carry into task, review, job or
  peer-message runs.

### Fixed

- **A run whose prompt is too long for the command line still launches.** A prompt over 24,000
  characters is written to a file, and the run is pointed to it. Since 2026-11-18, every mender run
  had failed with "The filename or extension is too long".
- **A git that times out preparing a checkout** is a refusal that is retried. It used to wedge the
  queue while a flow read it as being worked (F1200).
- `--hub-only` started from the Hub folder opened the wrong database (F1181).
- On an editable or checkout install, the window's Update button ran a pip install (F1182).
- An expired Claude sign-in that cannot be renewed was reported as runnable (F1183).
- Creating or opening a project no longer does file and git work on the Hub's event loop (F1198).
- The trace drawer scrolls in the app.

### Upgrade notes

- **Migrations `0179`–`0190` run at the next Hub start.** All are additive: new tables and nullable
  columns, with no existing data rewritten. Two of them also insert rows:
  - `0186` seeds one pool entry for each agent that has a runner, so every agent runs as before.
  - `0181` adds the *Landing time and flaky tests* dashboard to every project.
- **Approving a change document now needs confirmed criteria.** An exploring change document with
  acceptance criteria is refused at approval until every criterion has a current confirmation.
- **Parallel runs of one profile are off** for every project, existing ones included.
- **Quarantine starts empty.**

---
## [2.2.0] - 2026-11-15

A conversation you can work from: a side panel that shows what is running, what the agent changed,
its files, a terminal and any other agent live; dashboards any agent builds from the project's own
data; builds that land as pull requests; and checks that understand any test runner and give way
to the person using the machine.

### Added

- **The conversation side panel.** Beside any conversation, tabs you open and close per project:
  - **Running** — the project's builds, loops and jobs, and what is waiting on you.
  - **Changes** — what the agent changed in its worktree, file by file.
  - **Files** — browse the agent's worktree or the project root.
  - **Terminal** — up to four local shells per conversation, kept alive as you switch
    conversations. Operator-only; nothing is exposed beyond this machine, and agents can only read
    them (`read_shells`).
  - **Watch** — another agent's conversation (or another of this agent's) streaming live and
    read-only, with whether it is working, idle or waiting for your answer, each in its own colour
    and motion. It follows the agent into its next conversation until you pick one by hand,
    remembers your choice per project, and opens the conversation in the main view in one click.
- **Dashboards.** Ask any agent for a view of the project's data and it writes the queries, checks
  their results and saves a dashboard drawn in the app's own chart kinds and colours. Dashboards
  are listed on their own screen, refresh on demand, and animate as they draw. Ask an agent to
  change one and it edits that dashboard in place: an edit on top of a newer one is refused, and
  one step undoes the last edit. Agents read a generated reference of what can be queried, plus a
  vault note on what the data means and where a plain count gives the wrong answer (`0177`,
  `0178`).
- **Builds can land as one pull request** on GitHub instead of merging into `main`. The PR opens as
  a draft at the first approved task and carries the spec, its requirements and the accepted
  evidence. A project can make the PR's CI its full check (`0168`–`0170`).
- **Checks understand any test runner.** A check can name the JUnit XML report it writes and a
  command that reruns named tests, so failing tests are read from the report rather than from
  pytest's console. A second command can run only the tests for the files a task changed.
- **Known failures are on a list,** each with an owner fix task, so they are not re-argued on every
  task. A check run that fails many tests that all pass on rerun counts as one disturbed run, not
  as a pile of flaky tests (`0166`).
- **Checks know their phase and can give way to you:** each check runs before review, at landing
  or both, and a project can let the long checks run at low priority while you use the machine.
  Quick checks stay at normal priority. The build card shows where check time went (`0161`,
  `0164`).
- **Generated files are rebuilt when work lands** instead of sending it back for a clash in them
  alone (`0171`).
- **Traces and checkpoints you can find.** Traces get their own view with filters, grouping and
  stats, and one trace can cover a whole conversation. A Checkpoints tab lists every checkpoint
  with a title and summary, and any checkpoint can start a new conversation with any agent
  (`0163`, `0165`).
- **AgentWeave is its own app on Windows,** with its own name and icon in the taskbar, a pin that
  reopens it, and Windows notifications for what calls you.
- **Find any setting** by name or by what it does, from the settings screens or the command
  palette, and see whether it holds its default, a project value or an agent's own value.
- **A project says what it still needs** on Overview, in the rail and in settings, each item opening
  the action that resolves it (`0175`).
- **A new project starts as a git repository** whose first commit holds an `AGENTS.md`, and an
  existing folder can be made one in one action (`0173`).
- **A trusted agent can tidy the specs:** fold built changes into capabilities, create and edit
  capabilities, and mark documents superseded, each act listed for you with its reason (`0172`).
  A change names the capabilities it changes while it is being written.
- **Every spec has a short tag** shown on its task cards (`0176`).

### Changed

- **AgentWeave is now licensed under the Apache License 2.0** (previously MIT). Releases up to and
  including 2.1.0 remain available under MIT. Apache 2.0 stays permissive and adds an explicit
  patent grant and contribution terms. `NOTICE` names the project's copyright and acknowledgements.
- **The starter charters are the seven software ones.** Underwriter and Underwriting Approver are no
  longer seeded into new projects; projects that already have them keep them.
- **The board shows where each task really stands,** all the way to "on main": how long it has been
  there, what it waits on, who built it and who reviews it. Finished tasks leave the default board,
  and the spec filter lists the most recently active specs first. Cards and the story view are
  redesigned around visual state.
- **Work is done when it has landed on `main`,** not when it is approved.
- **Tasks outside a flow move freely:** approve without a reviewer, send straight back, close as
  done by another task or commit, or cancel, one at a time or several at once.
- **Settings are reorganised** so each sits where its name says, every row holds long values
  without breaking, and every setting except Instructions saves on change.
- **The spec header and the Build dialog are redesigned,** and the header shrinks to one line once
  you scroll.
- **The "Hub may override checks" setting is removed** (`0167`): known failures are handled by the
  known-failing list instead.

### Fixed

- **Evidence review sends work back only for what is wrong with it.** A reviewer who can reproduce
  the demonstration accepts it on the current work, instead of a full round trip for evidence
  recorded at a commit that has since moved (`0174`).
- **A hand-started task reaches review and merge** like a flow's.
- **A check run still going when `main` moves finishes and counts** instead of being restarted; a
  run that never judged the work is recorded as such (`0162`).

### Upgrading

- Upgrading runs migrations `0161` through `0178` on first start. None rewrites existing rows;
  `0167` drops a setting. Back up the database with SQLite's
  backup API first, as always.

---
## [2.1.0] - 2026-11-02

Builds that choose their people, ship in batches and keep moving: a spec now carries its build
plan, every task arrives with a recommended builder and checker, and the Hub stops holding work
hostage to failures that are not its own.

### Changed

- **The `proposed` phase is retired.** Check reports a document's readiness without moving it, and
  approval goes straight from `exploring` (migration `0149` moves any `proposed` document back to
  `exploring`). The lifecycle is now `exploring → approved → archived`, plus `current`.
- **Document rigor is retired.** Approval's evidence rule is each task's level; open contract and
  gate tasks keep their rule as a level, and pending edit proposals are marked stale (`0153`).
- **A spec names its people in one place.** The build plan (driver, level, builders, checker,
  per-task picks) lives in the spec, replacing seven overlapping fields, and Build opens with it
  (`0152`, `0156`).

### Added

- **Recommended builder and checker per task**, each with a one-sentence reason weighing the
  agent's model, cost and the task's complexity. A checker is never the task's builder, a missing
  pick warns without blocking, and a pick who is no longer open is flagged on Build.
- **A per-model record** any agent can read: tasks built, send-backs by reason class and
  API-equivalent cost, each with its sample size.
- **Follow-ups reopen a finished build** at its level, landing and people, with an Overview warning
  naming the spec, the task, who filed it and how long the build had been finished. A stopped build
  or an archived spec stays stopped (`0159`).
- **Readable ticket ids** such as `ETCRB-4`, shown on the board and accepted wherever a task id is
  (`0158`).
- **The board filters to one spec, no spec, or all.**
- **Build retrospectives:** a finished spec's build is read as a whole and its pitfalls recorded.
- **Approved work merges in batches,** and the Hub watches `main` so it can tell its own merges from
  anyone else's (`0154`, `0155`).
- **Vault sources can be edited, replaced and archived.**

### Fixed

- **Checks run before anyone reviews,** and an approval over check failures that are provably not
  the task's (they fail on `main` too, or pass when rerun alone) lands with a recorded override
  instead of holding the night (`0151`).
- **Each piece of evidence is judged on its own:** a send-back rejects only the pieces named as
  failing and holds the rest (`0150`); every send-back says why (`0157`).
- **A task's checks and merges use its own work,** and a live run is never reset.
- **Every task can always be moved on;** transitions the operator did not make one by one carry a
  note (`0147`), and a waiting task keeps its checker (`0160`).
- **Rebinding an agent's runner starts clean:** a conversation's session records which CLI made it,
  so a Claude agent is never handed a Copilot session (`0148`).
- **Same-file overlaps reach the operator:** declared paths are normalised before comparison, and
  paths outside the repository are refused.
- **Worktree removal never follows a junction** into the main checkout.
- **The mender wakes only for real stalls,** and the Spec page reopens the spec you were reading.

### Upgrading

- Upgrading runs migrations `0147` through `0160` on first start. `0149` rewrites live rows (any
  `proposed` document returns to `exploring`); back up the database with SQLite's backup API first.

## [2.0.0] - 2026-10-26

The first release since 1.1.0, and a large one: a spec-driven development loop that runs in the
Hub, flows that staff, review and integrate work on their own, runners beyond Claude, a knowledge
vault, and a performance overhaul for weaker machines.

### Breaking

- **A Hub that is not told which database to open refuses to start.** `agentweave-hub`, a bare
  `uvicorn hub.main:app` or any launch that skips the CLI must set `DATABASE_URL`; 1.1.0 fell back
  to a default file. Bare `agentweave` still resolves its profile and sets it, and the Docker image
  now sets `DATABASE_URL=sqlite+aiosqlite:////app/data/agentweave.db` itself (`-e` overrides it).
- **SQLite runs in WAL** (`synchronous=FULL`, a bounded WAL file). A running Hub's database now
  lives in three files (`agentweave.db`, `-wal`, `-shm`): **copying the `.db` file alone is no longer
  a backup.** Use SQLite's backup API or `VACUUM INTO`. If WAL cannot be set (a network share), the
  Hub opens in the journal it has and says so in its startup line.
- **Trace spans are kept for 14 days by default,** swept by the Hub off the request path. Set the
  window per project in the trace settings. Agent outputs, events, messages, runs and tasks are
  never pruned.
- **No more guessing that an agent asked a question.** The detector that read a turn's trailing
  prose as a question is gone (migration `0082`); an agent that needs an answer calls `ask_user`.
- Upgrading runs migrations `0082` through `0146` on first start.

### Specifications in the Hub

- The `spec/` corpus is owned by the Hub: capability and change documents, requirements, tasks,
  evidence and coverage, with the lifecycle `exploring → proposed → approved → archived`.
- Requirements trace to tasks and evidence; approval asks that every requirement a task touches is
  covered by accepted evidence.
- Roadmaps split large work into slices, each with its own document.

### Flows

- A document says how it will be built (`delivery`): a flow fires on a schedule, staffs builders
  from the project's agents, stages reviews, and stops when its queue is done.
- Tasks have dependencies, a board, and governed transitions (`pending → … → approved`); work
  happens in per-task worktrees and is merged into the main branch on approval.
- Flows advance as soon as their work moves (completed, sent back, approved), not only on their tick.
- A stall detector raises stuck work, and the Hub's mender agent can be briefed to unstick it. It is
  never staffed as a builder or reviewer, and it can hand finished work to its reviewer.

### Approval checks

- The operator configures the project's checks; approval runs them on the merged result.
- A passing result is reused when the merged tree is identical, so the Hub's own prerequisite
  merges and unrelated main moves no longer force a re-run.
- A failure is re-run once before it counts against the task. One that passes the second time is
  recorded as flaky, approval goes on, and **the Overview lists the flaky tests** with "Create a fix
  task" and "Dismiss".
- `pytest -n auto` in a check is sized to a third of the CPUs; a failing suite keeps the start of its
  tracebacks.
- Accepted evidence survives a clean prerequisite merge into the task branch.

### Runners and agents

- Runners for Claude, GitHub Copilot (ACP) and Codex (app-server), one registry, model catalog and
  provider allowance holds; usage and spend accounting per turn.
- Charters, agent configuration, permissions with operator approval cards, sandboxed runs, quiet
  hours, and conversations with checkpoints, hand-off and a workspace side panel.

### Knowledge vault

- Sources (notes, documents, transcripts, decisions) distilled into cited facts, with contradictions
  tracked; tracked or private per entry.

### Performance

Measured on a copy of a real operator database:

- **The Hub's event loop no longer waits on git, the filesystem or process spawns.** Turn start
  froze every request for 4.1 s, now 14 ms; approval for 3.1 s, now 14 ms. Unchanged git facts are
  cached by commit id, and streamed output lines are written in batches (6.2 ms of loop time per
  line, now 0.9 ms).
- **Reads under write load:** p90 2.4 s, now 90 ms.
- **List routes:** `/agents`, `/conversations` 0.7–1.0 s, now about 20 ms; `GET /loops` 2.5 s, now
  about 0.2 s; open event streams no longer hold a database connection each.
- **The dashboard:** one live event refreshes each thing once; first open goes from 43 requests to
  14, the first script from 1.5 MB to 565 KB, screens load as their own chunks, and a streaming
  1,000-row conversation drops 9% of frames instead of 98% at a 6x-throttled CPU.

### Fixed

- Hundreds of defects found by driving the product end to end, recorded in
  `scripts/drive/FINDINGS.md`, each with a test that failed before its fix.

---
## [1.1.0] - 2026-08-19

Two capabilities, and three bugs found by driving the product rather than reading it.

### One shell beside a conversation

Specification documents, the workspace file tree and the loops index each used to mean something
different by "open on the right". They are one surface now, with one set of rules.

- **A tab strip you control.** The plus affordance offers whatever is not already open. An index tab
  launches a keyed detail tab for the item picked in it — a document tab is keyed by document id, so
  it survives a rename rather than dangling.
- **Opening a file replaces the file tree.** The tree is a launcher, and in a narrow column a tab
  spent on the thing that only got you here is a tab wasted. The loops index deliberately does not
  behave that way: it is a governance glance, not navigation, and stays open beside a drill-down.
- **Tab configuration is per project; width is one global preference.** Persisted state is versioned
  and reconciled against what still exists, and never restores an empty shell.
- **File reading is bounded.** The content endpoint's allowlist matches the workspace listing
  exactly, refuses oversized files rather than truncating them, and distinguishes binary content
  before trying to render it.
- The strip and the plus affordance are fully keyboard operable.

### A loop writes its own queue

A recurring job with a stated purpose and a stop condition is a **loop**, and a loop now carries
work rather than just firing a message.

- **Its queue is the tasks that name it**, written by exactly two mechanisms and no other: a
  specification document it declares as its source, or its creator adding one directly. An agent
  that is the loop's executor but not its creator is refused and told to use `ask_user` instead.
- **A firing claims its current item before the turn begins**, deterministically, rather than
  leaving the choice to the agent's judgement — and resumes an item a previous firing left
  unfinished instead of stranding it.
- **Continuity is by checkpoint, not by resumed session.** A loop refuses `session_mode="resume"`,
  so every firing opens a new conversation and the previous firing's checkpoint is composed into the
  next firing's briefing, bounded. A project that cannot produce a checkpoint is told so when the
  loop is created, rather than leaving it to be discovered several firings later.
- **Edits stage and apply at the next firing, never during one.** The loop panel shows each staged
  value beside the one still in force, labelled in words, and says explicitly that a firing already
  running keeps the definition it was briefed with.
- **Loops and jobs are archivable, never deletable**, so the record of what ran survives. A running
  loop cannot be archived at all, and how a loop ended is a distinct value rather than only a
  written reason.
- **Control over queue extension is per loop and delegable**, defaulting to the operator.
- New MCP tool: `create_loop`. Refused outright without a stop condition — a loop that cannot stop
  is not created.

### Loop activity stays legible

Because every firing opens a new conversation, an active loop would otherwise bury the threads you
started. Measured on a real project: one agent, 20 conversations, 11 of them firings across 5 loops,
interleaved by recency with the 9 that were typed, and nothing on the row telling them apart.

- A conversation created by a firing **names the loop it came from** and links to that loop's
  existing record. A plain scheduled job's conversation shows nothing, which is a distinction the
  conversation's origin alone cannot make.
- **Consecutive firings of one loop collapse into one expandable row.** Grouping is strictly
  consecutive, so it never reorders a list sorted by recency. A firing waiting for you still says so
  on the collapsed row, and the row opens itself if it holds the conversation you are reading.

### Fixed

- **Every relative time in the app was stale by the machine's UTC offset.** SQLite stores no
  timezone, so datetimes came back naive and JavaScript read them as local time. An edit staged
  seconds earlier rendered as "about 1 hour ago". Fixed at all 27 call sites, with a guard test so
  the next component to render a timestamp cannot quietly reintroduce it.
- **The context fill showed the wrong conversation.** An agent's context reading is one number
  across every thread it owns, and the conversation header was reading it — so every conversation
  showed whichever had reported most recently. Measured on real data: three conversations at 18.56%,
  16.6% and 15.9% all displayed 15.9%.
- **A refusal named a process with no mechanism behind it.** An agent told that adding to its own
  loop's queue "needs operator approval" had no way to request it, and the operator never learned
  anything was wanted. The message now names `ask_user` as the route out.
- A firing interrupted by a crash could leave a loop reporting itself as still firing; it now
  reconciles on restart.

### Changed

- **New projects start with checkpointing `offered`** rather than `off`. Existing projects are
  untouched. Note that a checkpoint runner still has to be chosen before a checkpoint can actually
  be produced — the mode defaults, the runner does not.
- **`agentweave-ai` now requires `agentweave-hub>=1.1.0`.** The floor had been left at `1.0.0` since
  it was introduced, which the release process describes as tracking the current version.
- Brand marks (`simple-icons`) are used for runners and file types where one is actually published,
  and only at a colour that clears a contrast floor against both light and dark backgrounds.

### Not in this release

- The Hub still serialises naive datetimes; the timestamp fix is consumer-side only. Correcting it
  at the serialisation boundary would remove the class of bug rather than its instances.
- An agent's request to extend a loop it does not control is not routed to the operator as a
  one-click accept — it now knows to ask, which is not the same thing.

---
## [1.0.1] - 2026-08-17

Legibility, found by driving the product rather than reading it.

### Changed
- **A turn's work is answerable at a glance.** The work block lost its box, and its header now says
  what is inside — files written, and failed calls in red — so the decision to expand can be made
  without expanding. Expanding a call renders the command it actually ran instead of repeating its
  label, and lays it out underneath rather than beside. An edit shows `+N −N` before it is opened.
- **Per-tool icons cover every runner.** Codex's `shell` and every `agentweave.*` MCP call rendered
  the same fallback wrench, so the icons could not be scanned. Only Claude's tool names were mapped.
- **A ticket opens as a centred panel** over a dimmed board rather than a narrow side tab, and now
  carries more than the card it came from: status with its change control beside it, priority,
  assignee with the agent's live state, created/updated, and the spec key it was declared under.
- **Spec documents colour by meaning.** Phase, unresolved questions and evidence limits take a tone;
  a summary line counts requirements by modal above the fold. `kind` stays neutral deliberately —
  it is a category, not a state. Applies to newly rendered documents.
- **A turn no longer ends with its cost.** The figure still reaches the accounting tables, which is
  where spend belongs.

### Fixed
- **The command palette ranked conversations above everything.** A conversation's whole opening
  prompt was its search text, so a prompt naming a task, a document and an agent matched all three
  and Enter never reached what was typed.

---
## [1.0.0] - 2026-08-17

**AgentWeave is one product with one version.** `agentweave-ai` and `agentweave-hub` are released
together from a single `v*` tag, and `pip install agentweave-ai` now installs the whole thing.

This release is the end of a rewrite, not an increment. Between 0.42.0 and here, 81 changes were
designed, built and archived, and 67 database migrations landed. The product that existed at 0.42.0
— a multi-runtime CLI with a watchdog, a filesystem and git collaboration substrate, and 56
commands — is gone. What replaced it is a local application: you install one package, run one
command, and work in a window.

### The shape of it now

- **The Hub is the only runtime.** It owns execution, state and identity. There is no second
  runtime, no filesystem collaboration substrate and no git transport. The CLI does only what
  cannot be done from inside the app: start it, diagnose why it will not start, stop it, reset it.
- **Runners, agents and charters replaced fixed roles.** A runner is reusable execution capability
  (a CLI, a model, flags); an agent is an addressable identity bound to at most one runner and one
  charter; a charter is an editable markdown behaviour contract injected into turn context. Nine
  starter charters ship. The old fixed role enum, its role files and every role-derived API and UI
  field are gone.
- **Operator-in-the-loop.** An agent can stop and involve you rather than guess: a permissions
  posture per run, `ask_user` for 1–4 structured questions, and a backstop that flags a completed
  run whose final text asks a question it never routed. Timeouts are per-agent.
- **A specification flow the Hub owns.** Documents with a real lifecycle — exploring, proposed,
  approved, archived — plus capability documents holding current behaviour outside that machine.
  Requirements carry stable identifiers that survive rewording and reordering; evidence names what
  produced it and what it was produced against; coverage is one computation with one precedence.
  Rigor (sketch, contract, gate) decides whether an agent edits a document directly or proposes an
  edit for you to accept.
- **Scheduled jobs, and loops.** A job carrying a purpose and an optional stop condition is a loop;
  its queue is the tasks that name it.
- **Accounting and budgets.** Normalised token telemetry per turn, aggregated per agent and per
  project, presented as allowance-first and explicitly API-equivalent — and reported as unavailable
  rather than as zero when a runner does not say.
- **Local multi-project.** One Hub owns many projects, each bound to a working directory, each
  isolated in its own database rows and its own event stream.

### Breaking

- **Python 3.11 or newer.** The floor was `>=3.8`, which had stopped being true: the CLI's job is
  to start the Hub, and the Hub has always required 3.11 — so a 3.8 user could install the CLI and
  then not run the product. With `agentweave-ai` now depending on `agentweave-hub`, it is
  unsatisfiable rather than merely misleading.
- **`agentweave-ai` now depends on `agentweave-hub`.** This is the point: one install. If you were
  installing both by hand, stop; if you were installing only `agentweave-ai`, you now get a working
  product instead of a CLI that could not start anything.
- **One tag releases everything. The `hub-v*` tag scheme is retired.** Releases and Docker images
  already published under it are untouched and keep working, but nothing new is published there.
  A pinned `hub-v*` image tag will simply stop receiving updates.
- **51 of the 56 CLI commands are gone.** What remains: bare `agentweave` (start the app),
  `doctor`, `status`, `stop`, `reset`. In particular `agentweave init`, `agentweave hub start` and
  the entire agent, message, task, session and role command families no longer exist — the app is
  where that work happens. Bare `agentweave` replaces `agentweave hub start`, and
  `agentweave --docker` replaces `agentweave hub start --docker`.
- **Deleted and not coming back:** the watchdog, the messaging subsystem, the local and git
  transports, the role subsystem, and pilot mode with its session-registration mechanism. HTTP to
  the Hub is the only transport.
- **`agentweave.yml` is no longer read or written.** Configuration lives in the Hub.

### Fixed in this release specifically

- **The documented Docker install did not work.** `hub/docker-compose.yml` defaulted to
  `agentweave-hub:audit`, a local development build, while the documentation told users to download
  that file and run `docker compose up -d`. It now defaults to the published
  `ghcr.io/gutohuida/agentweave-hub:latest`.
- **Which database a Docker deployment used depended on the directory it was launched from.** The
  compose file had no project `name:`, so Compose derived one — and the real name of the `hub-data`
  volume — from the launch directory's basename.
- **A single-agent project was told about a team.** Turn context appended a `### Team` section
  unconditionally, listing the reader and then instructing it to address peers. A project with one
  agent now gets no team section at all.
- **`alembic downgrade` could not roll back past the capability-document migration**, and, once
  fixed, could not roll forward again. Both directions of `0074` now rewrite rows while neither the
  constraint they satisfy nor the one they will satisfy is in force.
- **A loop with `stop_when_queue_empties` disabled itself on its first tick** if it was created
  before its work existed. "Empty" now means drained: the condition arms only once the queue has
  held a task.
- **The documentation build had been failing since July**, on 34 broken links, and the Hub test job
  in CI had been failing since July on a missing import. Both fixed; the legacy multi-runtime
  documentation is kept in the repository for history but no longer published.

### Not in this release

Stated so it is not mistaken for an oversight: charters have no scope or default-skills structure
and scope is not enforced; there is no skill-invocation surface and no agent templates; and the
desktop shell is still a chromeless browser window rather than a native one.

---
## [0.42.0] - 2026-07-24

### Added (CLI)
- **New `spec` role.** An AI-native role specialized in authoring and maintaining the project spec as self-contained HTML (`spec/spec.html` plus per-change `spec/changes/<name>/spec.html`), following the bundled `aw-spec` HTML conventions (RFC 2119 modal verbs, requirement IDs, non-goals, `[NEEDS CLARIFICATION]` markers, approval gate). Registered in `constants.VALID_ROLE_IDS`, `roles.json`, and `roles.py`, with a role guide at `templates/roles/spec.md` (mirrored to `hub/data/roles/spec.md`).
- **`aw-setup` nudges spec-first on fresh projects.** When a scaffolded project has no spec, `aw-setup` proposes starting lean with a single `spec`-role agent that interviews the user and produces `spec/spec.html` before the full roster interview.
- **`agentweave spec push`.** Manually pushes local spec HTML files to the Hub (HTTP transport only); the watchdog also pushes new/changed spec files automatically while running.
- **Generated `spec.html` is now navigable and theme-aware.** The `aw-spec-propose` HTML conventions and skeleton gained a sticky scroll-spy table of contents, a sticky header with a live task-progress bar, and a three-layer light/dark CSS variable scheme (`prefers-color-scheme` plus an explicit `data-theme` override) so specs look right both standalone and inside the Hub.
- **`aw-setup`/`aw-setup-agent`/`aw-setup-proxy` always ask which model to use** for each agent instead of silently accepting a runner's default model.

### Added (Hub)
- **Spec tab.** A new Hub UI page renders the project spec HTML in a sandboxed iframe with a spec picker (living spec + change specs), a manual refresh button, and an embedded chat panel for talking to the spec agent (default: the agent with the `spec` role) to edit the spec live. Auto-refreshes on the `spec_updated` SSE event.
- **Spec storage endpoints.** `POST /api/v1/project/specs/sync`, `GET /api/v1/project/specs`, `GET /api/v1/project/spec` backed by a new `project_specs` table (Alembic migration `0009`), with path validation and a `spec_updated` SSE broadcast on sync.
- **Spec viewer matches the dashboard's theme and no longer blanks on in-page navigation.** The Spec page stamps the Hub's active light/dark mode onto the rendered spec document and injects an anchor-click interceptor so TOC/cross-reference links scroll within the sandboxed iframe instead of triggering a failed top-level navigation.

---
## [0.41.0] - 2026-07-20

### Added (CLI)
- **Project-setup skills installed by `init`.** Seven new skill templates are generated into `.claude/skills/` and `.agents/skills/` alongside the existing `aw-*` skills: `aw-setup` (guided end-to-end project setup — mode, Hub none/local/remote, agents/runners, roles, security guardrails, API keys, then `activate` + `doctor`), `aw-setup-agent` (add/reconfigure one agent: runner picker, model, roles, env, yolo/pilot), `aw-setup-hub` (local Docker/native Hub lifecycle and remote-Hub connection), `aw-setup-transport` (local vs git vs http, incl. `--cluster` workspaces), `aw-setup-roles` (full 20-role catalog with assignment via CLI or `agentweave.yml`), `aw-setup-proxy` (claude_proxy providers, `.env` keys, `switch`/`run`), and `aw-setup-security` (the `quality:` guardrails — `review_required`, `echo_chamber_guard`, `dependency_check`, `attribution_tag`, `docs_threshold` — plus guardian/security roles and a secrets-hygiene checklist).
- **Spec-workflow skills overhauled to SDD best practices.** `aw-spec-propose`, `aw-spec-apply`, and `aw-spec-archive` now author an authoritative HTML `spec.html` with structured requirements (`FR-*`), status gates, approval tracking, and bundled conventions; markdown artifacts are replaced by the single HTML spec.

### Changed (CLI)
- **Deployment skill fixed.** `aw-deploy` now reads PyPI's canonical `info.version` instead of string-sorting release keys (which incorrectly reported `0.9.7` as the latest), uses Git-Bash-compatible `pwd -W`, and distinguishes CLI (`v*`) from Hub (`hub-v*`) tags.

### Added (Hub v0.34.0)
- Maintenance release; no notable Hub-side changes.

---
## [Hub 0.34.1] - 2026-07-20

### Fixed (Hub)
- **Hub PyPI publishing switched to OIDC trusted publishing.** The `publish-hub` job in `.github/workflows/publish.yml` now uses `pypa/gh-action-pypi-publish` with `permissions: id-token: write` instead of a stored `PYPI_API_TOKEN`, matching the trusted publisher configured on PyPI for `agentweave-hub`.

---
## [0.40.0] - 2026-07-20

### Added (CLI)
- **Seven AI-native agent roles.** Added function-first roles alongside the existing 13 human-title roles: `coordinator` (orchestrate/decompose/delegate in parallel), `model_router` (route each task to the best agent/model by difficulty × capability × cost, with a cheap-first cascade), `explorer` (reconnaissance, condensed cited findings), `implementer` (stack-agnostic executor), `verifier` (evidence-gated evaluation — never open-ended "reflect and revise"), `guardian` (AI-specific safety: slopsquatting, prompt injection, over-broad scopes, secrets), and `context_keeper` (curate shared memory, fight context rot). These reflect where multi-agent frameworks and research have converged — roles named by cognitive function rather than job title — and fill gaps (model routing, long-session memory) that no human-title role covers. All ship with empty `_default_for`, so existing agent defaults are unchanged; the 13 human-title roles remain fully supported and can be combined with the new roles (e.g. `implementer` + `frontend_dev`).

### Changed (CLI)
- **`VALID_ROLE_IDS` consolidated to a single source of truth.** The role-ID list is now defined once in `constants.py` and re-exported from `roles.py`, removing the prior duplication that had to be kept in sync by hand.

### Added (Hub v0.33.0)
- **Native Hub mode support.** Companion Hub-side changes for `agentweave hub start --native`: `uvicorn`-based start/stop/status lifecycle, bootstrap `.env` scaffolding with a generated API key, and Alembic migrations run automatically on first start.
- **Hub-aware CLI transport routing.** Hub REST endpoints now back the CLI's `task`/`agents`/`question`/`msg` commands so tasks and messages created via the CLI are visible in the Hub dashboard.
- **Hub PyPI packaging workflow.** `publish.yml` gained a `publish-hub` job (triggered on `hub-v*` tags) that builds the React UI, bundles it with Alembic migrations into the wheel, and publishes `agentweave-hub` to PyPI.

---
## [0.39.0] - 2026-07-02

### Added (CLI)
- **Native Hub mode (no Docker).** `agentweave hub start --native` runs the Hub via `uvicorn` without Docker: scaffolds `~/.agentweave/hub/.env` with a generated API key on first run, runs Alembic migrations, and manages a cross-platform PID file for the start/stop/status lifecycle. `--no-detach` runs in the foreground for development. The Docker path now suggests `--native` when Docker is unavailable.
- **GitHub Copilot CLI runner.** New `copilot` runner type with JSONL (`--output-format json`) stdout parsing, UUID session resume (`--resume=<uuid>`), auth-failure detection, and CLI-based MCP registration. `AGENT_RUNNER_DEFAULTS["copilot"]` now defaults to the `copilot` runner (previously `manual`).
- **Hub-aware CLI.** `task create/list/show/update` now route through the active transport layer, so tasks created via the CLI are visible to the Hub (previously local-filesystem only). Added `--json` output to `inbox`, `task`, and `agents`; new `agentweave agents list`, `agentweave question ask/get`, and `agentweave msg peek` commands.
- **`hub_client` config (`auto`/`cli`/`mcp`).** Session- and per-agent-level setting that lets the watchdog ping agents with CLI commands (`agentweave inbox --mark-read`) instead of MCP tool calls, so any agent type works in MCP-restricted environments.
- **Comprehensive `agentweave.yml` template on `init`.** Fully commented reference covering every runner, plus `jobs`, `quality`, and `opencode` sections; no longer requires `pyyaml` at generation time.
- **Hub PyPI packaging.** `publish.yml` gains a `publish-hub` job (on `hub-v*` tags) that builds the UI, packages migrations + static UI into the wheel, and publishes `agentweave-hub` to PyPI.
- **Documented Copilot CLI model selection.** The `copilot` runner already forwarded a configured `model` (e.g. `claude-opus-4.5`, `claude-sonnet-4-5`) via `--model`; the `agentweave.yml` template now shows this with an example, and `_agent_ping_cmd` gained dedicated test coverage for the flag alongside `--yolo`/`--allow-all-tools` and `--resume=<uuid>`.

### Security (CLI)
- **Native Hub now binds to `127.0.0.1` instead of `0.0.0.0`.** Binding to all interfaces exposed the unauthenticated `GET /api/v1/setup/token` endpoint — which returns the bootstrap API key and gates only on RFC1918 source IPs (all of `10/8` and `172.16-31`) — to other hosts on a corporate LAN. Loopback binding closes this without affecting same-machine CLI discovery or the Docker deployment.
- **Native `.env` is written `0600` on POSIX.** The scaffolded `~/.agentweave/hub/.env` holds the bootstrap API key and ticket secret; it was previously created world-readable (umask default). Now restricted to the owner, matching the existing `transport.json` handling.

### Fixed (CLI)
- **`agentweave inbox` is read-only by default again.** The unreleased default of marking every message read (and, with no `--agent`, draining *all* agents' inboxes) could silently consume messages before their target agent processed them. Marking-as-read now requires an explicit `--mark-read`; the watchdog CLI-mode prompt already passes it.
- **Concurrent Copilot agents with PAT auth.** The `spawn_runner_copilot` serialization lock (needed only for the Windows Credential Manager OAuth race) is now skipped when a PAT (`COPILOT_GITHUB_TOKEN`/`GH_TOKEN`/`GITHUB_TOKEN`) is configured, allowing full concurrency. OAuth users remain serialized.
- **`hub stop`/`hub destroy` no longer risk killing an unrelated process.** After an OS PID recycle the stored PID could belong to a bystander; the native stop/destroy paths now confirm the Hub is actually serving on the recorded port before terminating, and otherwise just clear the stale PID file.
- **Orphaned `uvicorn` on failed native startup.** When the startup health check times out, the spawned process is now terminated instead of being left to linger and bind the port with no PID file to track it.
- **Invalid `agentweave.yml` for names with backslashes/newlines.** The generator only escaped double quotes; a project name containing a Windows path or newline produced a file that failed to parse. Backslashes, quotes, and control characters are now escaped.

---
## [0.38.1] - 2026-06-18

### Fixed (CLI)
- **Python 3.8 compatibility.** Added `from __future__ import annotations` to `src/agentweave/cli.py` and `src/agentweave/watchdog.py` so PEP 585 generic type syntax (`list[...]`, `dict[...]`, `tuple[...]`, `set[...]`) does not fail at runtime on Python 3.8.
- **macOS CI failure.** Changed `tests/test_cli_watch.py::test_cmd_start_does_not_leak_fd_on_posix` to Linux-only; it relies on `/proc/<pid>/fd`, which is not available on macOS.
- **Lint configuration.** Added `UP006` and `UP037` to the ruff ignore list so the new `__future__` annotations do not force a wholesale typing-style rewrite.

---
## [0.38.0] / [Hub 0.32.0] - 2026-06-18

### Fixed (CLI v0.38.0)
- **SPA API key leak (PR 1 / C1).** Removed the code path that injected the live project API key into the Hub single-page-app HTML response.
- **GitTransport data-loss paths (PR 2).** Abort push when `ls-tree` fails after `ls-remote` succeeded; add a local outbox for at-least-once delivery on push failure.
- **GitTransport reliability (PR 2).** Add `subprocess.run(timeout=30)` to all `_run_git` calls; wrap seen-set operations in `lock()` to prevent races; restructure status-update filename parsing; add microsecond precision to `_iso_compact`.
- **HttpTransport data-loss paths (PR 2).** Retry 5xx/429/`URLError` with exponential backoff and honor `Retry-After`; catch `JSONDecodeError` and classify as `hub_invalid_response`; add `timeout=10` to `urllib.request.urlopen` in the MCP server.
- **Atomic archive/move operations (PR 3).** Use `os.replace` and `lock()` for archive operations in local transport and messaging; atomic move-to-completed for task operations.
- **File permissions and response safety (PR 3).** Set POSIX 0600 permissions when writing message/task files; truncate and redact `api_key=` from Hub error bodies; cap Hub response bodies at 10 MB.
- **UTC-aware datetimes (PR 4).** Replaced `datetime.utcnow()` with `datetime.now(timezone.utc)` across CLI, watchdog, and MCP server; standardized heartbeat parsing in `eventlog.py` so malformed lines are logged, not swallowed.
- **Subprocess timeouts and encoding (PR 4).** Added `encoding="utf-8", errors="replace"` to `Popen(text=True)` in watchdog; added `timeout=` to all `subprocess.run` calls in CLI.
- **Atomic `transport.json` write and SHA256 verification (PR 4).** `transport.json` is now written atomically with `chmod 600` on POSIX; downloaded compose/`.env` files are verified against embedded SHA256 checksums.
- **Dead code removal (PR 8).** Deleted 277 lines of unreachable `_build_agent_context` implementation in `cli.py` and `watchdog.py` and removed the duplicate `_load_dotenv` in watchdog.
- **Code quality sweep (PR 11).** Standardized CLI output on print/logging helpers; standardized `Optional[X]` types; split `cmd_init` and `_do_run_agent_subprocess` into helpers under 50 lines each.
- **UUID length (PR 11).** `utils.generate_id` now uses full 32-char UUID4 by default with an optional `uuid_length` parameter.

### Fixed (Hub v0.32.0)
- **Input validation hardening (PR 5).** Role IDs in `/agents/context` are now validated against `^[a-zA-Z0-9_-]{1,64}$` to block path-traversal reads of arbitrary files (S1).
- **Create schemas no longer accept client-supplied IDs or timestamps.** Removed `id`/`timestamp` from `MessageCreate`, `id`/`created_at` from `TaskCreate`, and `id` from `JobCreate`; extra fields are rejected (S5).
- **String length caps added to all Hub schemas.** Agent names, IDs, subjects, titles, and content now enforce `max_length` limits (256 for names/subjects, 10,000 for content, 128 for IDs, etc.) (S6).
- **`/agent/trigger` rejects unsafe `work_dir` values.** Paths containing `..`, `~`, or non-printable characters now return HTTP 400 (S12).
- **`/agent/{agent}/chat` query `limit` is bounded.** Accepts values from 1 to 500 inclusive (M14).
- **`/agents/{name}/register-session` rejects configured-agent name collisions**, matching the existing `register_agent` guard (M16).
- **SSE no longer accepts raw API keys in `?token=`.** All non-SSE endpoints now require the API key in the `Authorization` header. The SSE stream accepts only short-lived signed tickets from the new `/api/v1/events/ticket` endpoint (S3).
- **`list_agents` no longer issues per-agent queries.** Latest heartbeat, message count, active task count, context usage, and session start are now fetched in bulk, eliminating the N+1 query pattern (M15).
- **`update_task` MCP tool no longer sends an unused `agent` parameter** to the REST API (M17).
- **Request body size capped at 1 MB.** A middleware layer returns HTTP 413 for oversized POST bodies before they reach route handlers (bonus).
- **DB migrations run automatically on startup (PR 7 / H5).** `init_db` now invokes `alembic upgrade head` after `Base.metadata.create_all`, wrapped in try/except so dev mode (in-memory SQLite, missing alembic.ini) still works. Closes H5: a deployment that only runs `init_db` no longer misses schema changes that live in Alembic migrations. The alembic command is run in a worker thread so its internal `asyncio.run()` doesn't conflict with the FastAPI lifespan's event loop.
- **`job_runs.error_summary` capped to `String(500)` (PR 7 / DB-4).** Was unbounded `Text` — could grow without limit if a job captured a full agent stack trace. Migration 0007 was edited to use `String(500)` for fresh installs, and migration 0008 alters existing deployments where 0007 already added the column as `Text`.
- **Hub UI security hardening (PR 9).** `useSSE` streams via `fetch()` with `Authorization: Bearer` header (no `?token=` in URL); `configStore` stores API key in `sessionStorage` and only theme/mode in `localStorage`; `ActivityLog` uses ref-synced pause flag; `NEW_SESSION_ID` is a shared constant; added `<ErrorBoundary>` at the App root.
- **Hub UI performance and deduplication (PR 10).** Replaced unconditional 2s output polling with SSE-driven polling; extracted shared agent-status helpers to `lib/agentStatus.tsx`; extracted `<SidebarItem>` component; rewrote `App.tsx` routing as a `PAGES` map that mounts only the active page.

### Added (CLI v0.38.0)
- **Test coverage sweep (PR 12).** +108 tests across CLI and Hub: `tests/test_logging_handlers.py`, `tests/test_runner.py`, enhanced `test_eventlog.py`, `test_locking.py`, `test_http_transport.py`, `test_transport_git.py`; `hub/tests/test_jobs_crud.py`, `hub/tests/test_agent_chat.py`, expanded `hub/tests/test_mcp_server.py`.

### Added (Hub v0.32.0)
- **First Hub UI tests (PR 9).** Vitest + jsdom + Testing Library suite covering SSE auth, config storage, ActivityLog refs, constants, and ErrorBoundary.
- **UI deduplication tests (PR 10).** 41 new vitest tests for `agentStatus`, `SidebarItem`, App mounting, and SSE-only polling.
- **Regression tests in `hub/tests/test_agents.py`** and additions to `hub/tests/test_messages.py`, `hub/tests/test_tasks.py`, and `hub/tests/test_jobs.py` covering the PR 5 validation rules.
- **New `hub/tests/test_bola.py`** multi-tenant isolation test: creates two projects with separate API keys and verifies Project B cannot read Project A's resources on every endpoint (T5).
- **`hub/tests/test_auth.py` additions** for the SSE ticket flow, query-token rejection on REST endpoints, and the 1 MB body-size cap.
- **New `hub/tests/test_migrations.py`** covering migration model types, value-length boundary, fresh-DB alembic round-trip, migration 0008 column alter, `init_db` alembic behavior, and graceful alembic failures.

---
## [0.37.1] - 2026-06-14

### Added (CLI)
- **Per-agent opencode CLI override.** New `AgentConfig.cli` field lets operators pin a specific opencode binary (e.g. an internal build) for a single agent without touching the global path. Falls back to PATH lookup when unset; validated at YAML load time (non-empty string only).
- **Free-form `opencode:` block in `agentweave.yml`.** New top-level section lands verbatim in the generated `opencode.json` (provider, model, env, etc.). Mirrors how teams already share their opencode config.
- **`agentweave.template.yml` and `docs/guides/opencode-models.md`** as documentation/scaffolding for operators.

### Fixed (CLI)
- `test_should_fire_old_last_run` now passes under croniter 6.x (subclasses `datetime.datetime` and honors `tz` in `now()`). The fix is the same change previously shipped on the audit branch as PR 0.5.
- Addressed inherited ruff N806 and mypy no-untyped-def warnings introduced by the opencode commit.

### Changed (Hub v0.31.2)
- Version bumped to v0.31.2 for release parity with CLI v0.37.1. No Hub-specific functional changes in this release.

## [0.31.1] - 2026-05-04

### Fixed (Hub)
- Migration `0007_add_job_run_error_summary` now checks if `job_runs` table exists before altering it. Fixes `sqlite3.OperationalError: no such table: job_runs` on existing databases that predate the `job_runs` table.

## [0.37.0] - 2026-05-04

### Added (CLI)
- New `context_builder.py` module for centralized agent context rendering across CLI, watchdog, Hub, and MCP paths
- Diagnostics v2: context source validation, injection method info, structured health checks for agents and roles
- MCP server exposes `build_agent_context` tool for runtime context generation
- Watchdog context injection with `shared/context.md` (session focus) and mode-aware guidance
- New `aw-spec-technical-explore` skill template for technical deep-dives
- Updated `aw-spec-explore`, `aw-spec-apply`, and `aw-spec-propose` skill templates
- Quality Governance settings surfaced in watchdog prompts when configured

### Added (Hub v0.31.0)
- Agent self-registration endpoint with role resolution and project config support
- Enhanced agent management API with bundled roles fallback and structured responses
- Tests for self-registered agents and runtime diagnostics

### Fixed
- CI failures: pilot mode message separation, test isolation with unique agent names, mypy type errors, ruff lint

## [0.36.0] - 2026-04-29

### Added (CLI)
- New `agentweave doctor` command — runs runtime readiness diagnostics covering session state, transport config, watchdog health, agent context files, and Hub connectivity
- New `src/agentweave/diagnostics.py` module (stdlib-only, zero new dependencies) with secret-redacting checks and structured `DiagnosticResult` output
- Watchdog agent prompts now prepend `shared/context.md` (session focus) and inject Hub/MCP mode guidance, explicitly forbidding CLI relay commands when Hub is active
- Quality Governance settings surfaced in watchdog prompts when configured
- HTTP transport: new `HubTransportError` exception class and structured error helpers

### Added (Hub v0.30.0)
- Job runs now capture and store redacted `error_summary` on failure (new DB column via migration 0007)
- Scheduler fires `job_run_failed` event to the activity log with agent, job, and error context
- New `GET /api/v1/logs/agents` endpoint and per-agent filter on the logs endpoint
- LogsView UI gains an agent filter dropdown; JobCard shows error summaries inline
- Agent trigger endpoint improvements with better diagnostics logging
- Tests for runtime diagnostics (CLI and Hub)

---
## [Hub 0.29.1] - 2026-04-28

### Fixed (Hub v0.29.1)
- Included task-only assignees in the Hub agent list even when a synced session config exists
- Applied Black formatting fixes required by CI

---
## [0.35.0] - 2026-04-28

### Added (CLI)
- Fixed context file paths to use `as_posix()` for codex/opencode launch commands
- Synced documentation with latest implementation updates

### Added (Hub v0.29.0)
- Synced documentation with latest implementation updates

---
## [0.34.0] - 2026-04-27

### Added (CLI)
- **Auto-managed `.gitignore`** — `agentweave init` creates or updates `.gitignore` with a managed AgentWeave runtime-state block (tasks, messages, agents, session, transport, logs, watchdog files)
- **Auto-scaffold `.env`** — `agentweave init` creates a `.env` placeholder for provider API keys if one doesn't exist
- **Per-agent model flag** — Runner invocations now pass the configured model via `--model` for runners that support it
- Improved runner display labels in Hub agent list (shows configured model name)
- Expanded test coverage for init, session, watchdog, constants, and CLI commands

### Added (Hub v0.28.0)
- `update_agent_config` MCP tool now supports clearing a model field when set to null
- Hub agent list reflects per-agent runner type and model in display labels

---
## [0.33.0] - 2026-04-26

### Added (CLI)
- **Project-wide instructions** — `agentweave init` creates `.agentweave/project_instructions.md` placeholder for local transport
- `_build_agent_context` now embeds project instructions (from Hub DB or local file) into per-agent context files `.agentweave/context/<agent>.md`
- Updated `claude_context.md`, `kimi_context.md`, and `aw-collab-start` skill templates to guide agents toward `get_context` MCP tool on HTTP transport

### Added (Hub v0.27.0)
- **Project Instructions page** — New Hub UI screen with markdown textarea for editing per-project rules
  - `GET /api/v1/project/instructions` — returns instructions content (empty string if none set)
  - `PUT /api/v1/project/instructions` — upserts instructions in DB
  - `_load_role_content` prepends Hub instructions before role guides with `---` separator
- Instructions content auto-injected into per-agent context files at launch time

### Fixed
- Agents now reliably receive project-wide instructions regardless of transport mode

---
## [0.32.0] - 2026-04-26

### Added (CLI)
- **Codex skills generation on init** — `agentweave init` now auto-generates Codex-specific skills in `.agents/skills/` for seamless Codex CLI integration

### Added (Hub v0.26.0)
- **Complete UI redesign** — Replaced Material Design 3 with Linear/shadcn-style design system
  - New dark/light token system (`--bg`, `--surface`, `--surface-2`, `--border`, `--text`, etc.)
  - Inter + JetBrains Mono fonts via Google Fonts CDN
  - New 220px labeled sidebar with grouped sections (WORK, COMMUNICATION, OBSERVE)
  - **Overview page** — New default landing page with agent health grid, task summary chips, and activity ticker
  - **Agents page** — Two-panel layout replacing Agents + MissionControl with AgentDetailPanel (Output/Tasks/Messages/Info tabs)
  - **QuestionInterruptCard** — Persistent amber interrupt card for unanswered questions
  - **7-column kanban board** — Added `revision_needed` column; collapsible rejected section; agent filter chips
  - **TaskCard expand/collapse** — Click to reveal full task details (description, requirements, acceptance criteria)
  - Semantic badge color system with rgba tints
  - Agent cards with status pulse dots and context usage bars
  - Grid view toggle for agent cards
  - Compact/Reset session buttons in agent detail header

### Removed
- **MissionControlPage** — Replaced by OverviewPage + unified AgentsPage

---
## [0.31.0] - 2026-04-25

### Added (CLI)
- **Codex runner support** — Full support for OpenAI Codex as an AgentWeave runner
  - Headless execution via `codex exec --json` with JSONL output parsing
  - Thread-based session resumption (`codex exec resume <thread_id>`)
  - Context file injection via `-c model_instructions_file=<path>`
  - Model selection via `--model` flag
  - Memory mode control via `runner_options.memory`
  - Auto-approval bypass when `yolo: true` (`--dangerously-bypass-approvals-and-sandbox`)
  - Context usage monitoring with model-aware token limits
  - Hub UI badge and Mission Control integration
- `runner_options` per-agent configuration in `agentweave.yml`
- Data-driven JSONL session ID extraction (`session_id_field`, `session_event_type`)

### Added (Hub v0.25.0)
- `runner_options` exposed in `AgentSummary` schema and API
- SSE broadcast for `new_session_request` events

### Fixed
- Codex parser handles actual `item.started` / `item.completed` event types
- Run Codex from `.codex-run/` subdir to avoid bootstrap mode while preserving MCP transport discovery
- Absolute context file paths for neutral cwd execution

---
## [0.30.0] - 2026-04-25

### Added (CLI)
- **OpenCode agent support** — New runner type for the OpenCode terminal-based AI coding agent
  - Stable session IDs (`agentweave-{agent}`)
  - File-based MCP registration via auto-generated `opencode.json`
  - Context file injection via `--file` flag
  - Model selection via `--model` flag

---
## [0.29.0] - 2026-04-21

### Added (CLI v0.29.0 / Hub v0.24.0)
- **Auto-mark as read** — `get_inbox()` now automatically archives messages after returning them. Agents no longer need to call `mark_read()` separately in either local or Hub MCP mode.

---
## [0.28.0] - 2026-04-20

### Added (CLI v0.28.0 / Hub v0.23.0)
- **Quality governance framework** — Configurable quality controls via `agentweave.yml`: `review_required`, `docs_threshold`, `echo_chamber_guard`, `attribution_tag`, `dependency_check`
- **QualityConfig** — New dataclass in `config.py` with validation and serialization
- **Hub UI Quality Health panel** — Real-time quality metrics dashboard
- **aw-verify skill** — Structured zero-trust quality review for completed tasks
- **code_decision.md template** — Standardized documentation for AI-generated changes
- **Updated role guides** — All roles now include quality governance awareness
- **Updated skills** — All skills reference quality checks and decision documentation

### Fixed (CLI v0.28.0)
- **CI reliability** — Updated codecov action to v4, added `fail-fast: false` to test matrix
- **MCP test compatibility** — Skip MCP server tests when `fastmcp` is unavailable

---
## [0.27.0] - 2026-04-20

### Added (CLI v0.27.0 / Hub v0.22.0)
- **Agent self-registration** — External agents can join a session dynamically via `register_agent(name, contact_mode)` MCP tool without being pre-declared in `agentweave.yml`
- **Config parity for self-registered agents** — Self-registered agents can store full configuration (`runner`, `model`, `roles`, `yolo`) in a JSON blob, making them indistinguishable from configured agents in the Hub UI
- **PATCH /api/v1/agents/{name}** — Partial config updates for self-registered agents without re-registration
- **MCP tools** — New `register_agent`, `get_context`, `heartbeat`, and `update_agent_config` tools on both CLI and Hub MCP servers
- **Role template bundling** — Hub Docker image now bundles built-in role templates so `get_context` works even when the CLI package isn't installed
- **Liveness indicators** — Hub UI shows online/offline dots for self-registered agents based on heartbeat age
- **Watchdog guards** — Self-registered `poll` agents are skipped by the watchdog for job firing and message triggers

### Fixed (CLI v0.27.0 / Hub v0.22.0)
- **Cross-package import** — Removed `from agentweave.constants import CONTACT_MODES` from Hub code that caused 500 errors in Docker
- **`spawn_cmd` type mismatch** — Aligned Hub MCP `spawn_cmd` type with CLI (`List[str]`)

### Database
- Migration `0005` — Adds `contact_mode`, `self_registered`, `mcp_endpoint`, `spawn_cmd` to `agents` table
- Migration `0006` — Adds `config` JSON column to `agents` table

## [0.26.0] - 2026-04-14

### Added (CLI v0.26.0)
- **`.env` file auto-loading** — AgentWeave now automatically loads a `.env` file from the project root. This makes `claude_proxy` agents (MiniMax, GLM, etc.) work out of the box without manually exporting API keys in the shell. Shell-exported variables still take precedence.
- **Code formatting** — Applied `black` formatting fixes across the codebase.

## [0.25.0] - 2026-04-14

### Added (CLI v0.25.0)
- **`principal` field in `agentweave.yml`** — Declare the principal agent explicitly with `principal: true`
- **Roles reconciliation during activate** — `roles.json` is now cleaned of ghost agents and synced to the Hub automatically

### Fixed (CLI v0.25.0)
- **Principal agent metadata** — `session.set_principal()` now updates both the top-level principal and the per-agent `role` entry, fixing incorrect "delegate" display in the Hub
- **Role persistence** — `agentweave activate` now correctly saves role assignments and copies missing role definitions into `roles.json`

## [0.24.0] - 2026-04-14

### Added (CLI v0.24.0)
- **Activate improvements** — Auto-remove orphaned agents, print explicit Hub sync feedback, and show pilot agent run commands
- **Encoding fixes** — Always use UTF-8 for file reads on Windows
- **Python 3.8 compatibility** — Use `typing.Tuple` instead of `tuple[]`
- **Documentation** — Updated README and docs for `agentweave.yml` workflow, added missing pages to mkdocs nav

### Added (Hub v0.20.0)
- **SPA auto-config** — Inject live API key from database into dashboard `window.__AW_CONFIG__`
- **Session sync cleanup** — Delete orphaned `Agent` rows when agents are removed from session sync

### Fixed (CLI v0.24.0)
- **Code quality** — Fixed mypy type errors, added missing dev dependencies, applied black formatting


## [0.23.0] - 2026-04-13

### Added (CLI v0.23.0)
- **Declarative configuration (`agentweave.yml`)** — New YAML-based project configuration with `agentweave activate` command
- **`python -m agentweave` support** — Added `__main__.py` for module execution
- **Documentation** — Added migration guide and `agentweave.yml` reference documentation
- **Session management improvements** — Updated session and watchdog for new config flow

### Added (Hub v0.19.0)
- **Setup API** — New `/api/v1/setup` endpoints for Hub initialization tokens

### Fixed (CLI v0.23.0)
- **Lint and code quality** — Fixed ruff issues across `cli.py`, `config.py`, and `session.py`

## [0.22.0] - 2026-04-12

### Added (CLI v0.22.0 / Hub v0.18.0)
- **Documentation and Skill Template Updates** — Enhanced user guides and AI skills:
  - New pilot mode documentation with detailed setup and usage guides
  - New AI jobs guide for scheduling recurring agent tasks
  - Updated CLI command reference with new `--agent-file` and session management options
  - Enhanced Hub API documentation with new endpoints
  - Improved skill templates for explore, propose, and team workflows
  - Added watchdog architecture documentation

### Fixed (CLI v0.22.0)
- **BaseTransport compatibility** — Added `register_session` method to BaseTransport ABC for mypy compatibility
- **Code formatting** — Applied black 26.x formatting fixes across the codebase

## [0.21.0] - 2026-04-12

### Added (CLI v0.21.0 / Hub v0.17.0)
- **Pilot Mode for Agent Session Management** — New feature for managing long-running agent sessions:
  - Hub DB `agents` table with `pilot` flag and `registered_session_id` (migration 0004)
  - CLI `session-register` command for registering pilot agents with session IDs
  - Auto-generation of kimi `--agent-file` YAML for seamless pilot mode integration
  - Watchdog pilot mode handling for file monitoring and process management
  - Hub UI updates to display pilot status and session information in AgentInfoTab
  - New MCP tools: `register_session`, `get_agent_config`
  - API endpoints for agent CRUD and session registration

## [0.20.1] - 2026-04-09

### Fixed (CLI v0.20.1)
- **YAML parse error in auto-generated context** — Fixed `_build_agent_context` generating `*` at column 1 (YAML alias marker) which crashed Kimi Code when parsing `--agent-file`
- **Removed unwanted checkpoint nudge** — Removed automatic checkpoint reminder messages after every 20 messages; use `/aw-checkpoint` skill or SSE events instead

### Added (Hub v0.16.0)
- **AI Jobs (Scheduled Tasks)** — New feature for scheduling recurring agent tasks:
  - Create jobs with cron expressions to trigger agents automatically
  - Jobs can start new sessions or resume existing ones
  - Job run history tracking with automatic pruning
  - New API endpoints: `/api/v1/jobs`, `/api/v1/jobs/{id}/run`, `/api/v1/jobs/{id}/toggle`
  - New React components: `JobsPage`, `JobCard`, `JobForm`, `JobHistoryPanel`
  - New MCP tools: `create_job`, `list_jobs`, `get_job`, `toggle_job`, `delete_job`, `run_job`

### Fixed (Hub v0.16.0)
- **Cron auto-run not working** — Fixed APScheduler job store pickling issue where bound methods holding event loops couldn't be serialized; jobs now auto-fire correctly at scheduled times

## [0.20.0] - 2026-04-09

### Added (CLI v0.20.0)
- **Agent pause/resume functionality** — agents can now be paused and resumed via API and CLI
- **Session mission control** — new watchdog session management features for better multi-session handling
- **Enhanced HTTP transport** — improved transport layer with better error handling
- **New agent state constants** — added `AGENT_STATE_PAUSED` and related state management constants

### Added (Hub v0.15.0)
- **Mission Control dashboard enhancements** — improved agent management UI with pause/resume controls
- **Agent state API endpoints** — new endpoints for managing agent paused/active states
- **UI improvements** — updated MissionControlPage with better agent status visualization

## [0.19.0] - 2026-04-07

### Added (CLI)
- **AW-Spec workflow skill templates** — 4 new skills for structured change management:
  - `/aw-spec-explore` — explore an idea and generate structured findings
  - `/aw-spec-propose` — create a structured proposal with design and tasks
  - `/aw-spec-apply` — implement a proposal with optional agent delegation
  - `/aw-spec-archive` — archive completed proposals
- **Documentation updates** — comprehensive docs for multi-role agents, new MCP tools, and dashboard features
- **Watchdog session handling fix** — fixed direct-trigger session persistence with [NewSession] marker

### Added (Hub v0.14.0)
- **Code quality improvements** — black 26.x formatting compatibility fixes

## [0.18.0] - 2026-04-05

### Added (CLI)
- **OpenSpec workflow skill templates** — 4 new skills for structured change management:
  - `aw-spec-explore` — explore an idea and generate structured findings
  - `aw-spec-propose` — create a structured proposal with design and tasks
  - `aw-spec-apply` — implement a proposal with optional agent delegation
  - `aw-spec-archive` — archive completed proposals

### Added (Hub v0.12.0)
- Code quality improvements — black formatting fixes across Hub and CLI



## [0.17.0] - 2026-04-02

### Added (CLI)
- **OpenSpec workflow** — new CLI commands and skills for structured change management:
  - `opsx explore`, `opsx propose`, `opsx apply`, `opsx archive`
- **New `aw-checkpoint` skill template** — save context checkpoints before handoffs
- **Enhanced context management** — updated `ai_context.md`, `claude_context.md`, `kimi_context.md`, and `collab_protocol.md`
- **Watchdog and session improvements** — better session lifecycle handling in CLI

### Added (Hub v0.11.0)
- **Mission Control UI** — new `MissionControlPage` for centralized agent oversight
- **Agent context API** — new `context.ts` endpoint and related backend support
- **MCP server enhancements** — additional tools for agent introspection
- **UI layout updates** — `Sidebar` and `StatusBar` improvements for better navigation
- **Agent trigger and agents API updates** — improved agent configuration and triggering


## [0.16.0] - 2026-04-02

### Added (CLI)
- **AgentWeave skills system** — 8 new collaboration skills in `.claude/skills/`:
  - `aw-collab-start` — orient yourself at the start of an AgentWeave session
  - `aw-delegate` — delegate a task to another agent
  - `aw-done` — mark a task as completed
  - `aw-relay` — generate a relay prompt for manual handoff
  - `aw-review` — request a code review
  - `aw-revise` — accept a revision request
  - `aw-status` — show full collaboration overview
  - `aw-sync` — regenerate agent context files
- **Session-based chat history** in Hub UI — messages now tracked per-session
- **Watchdog session routing fix** — new chat no longer falls back to previous session

### Added (Hub v0.10.0)
- **Database migration 0003** — adds `session_id` column to messages table
- **Three-tier chat history lookup** — exact match, content fallback, time-window heuristic
- **New UI components** — `AgentActivityTab`, `AgentInfoTab` for detailed agent views
- **UI stability fixes** — eliminated blink and lost optimistic messages in chat panel
- **Updated API endpoints** — `agent_chat.py` and `agent_trigger.py` session handling


## [0.15.0] - 2026-03-31

### Added (CLI)
- **Multi-role support for agents** — agents can now have multiple roles assigned simultaneously
- **New `agentweave roles` CLI commands**:
  - `agentweave roles list` — show all agents and their assigned roles
  - `agentweave roles add <agent> <role>` — add a role to an agent
  - `agentweave roles remove <agent> <role>` — remove a role from an agent
  - `agentweave roles set <agent> <role1,role2,...>` — set multiple roles for an agent (replaces existing)
  - `agentweave roles available` — list all available role types with descriptions
- **Role guide markdown files** — automatically copied to `.agentweave/roles/{role}.md` when adding roles
- **Backward compatibility** — legacy `agent_assignments` (single role) auto-converted to `agent_roles` (array)

### Added (Hub v0.9.0)
- **Hub sync for role changes** — roles automatically sync to Hub when HTTP transport is active
- **Multi-role display in dashboard** — agent cards show all assigned roles as badges
- **Hub API updated** — `dev_roles` and `dev_role_labels` arrays in AgentSummary schema


## [0.14.0] - 2026-03-31

### Added (CLI)
- **Documentation site** with MkDocs and Material theme
- **24 documentation pages** covering getting started, guides, reference, architecture, and contributing
- **GitHub Actions workflow** for automatic docs deployment to GitHub Pages
- **Role-based agent system** with `roles.json` configuration and per-role behavioral guides in `roles/*.md` 
- **New guides**: Session modes, Context files, Dashboard usage, FAQ
- **Expanded CLI reference** with all commands including logs, MCP, and context management

### Added (Hub v0.8.0)
- **Agent roles configuration** API endpoints for pushing and retrieving role assignments
- **Documentation site** hosted alongside the project


## [0.13.0] - 2026-03-31

### Fixed (CLI)
- **Watchdog output duplication**: `_parse_claude_stream_line` was emitting the `result` field from the final `result`-type JSONL message, which is a full copy of the already-streamed assistant response. The field is now ignored; only the cost line is emitted from `result` messages.
- **GLM provider config** (`CLAUDE_PROXY_PROVIDERS`): switched GLM base URL from `/paas/v4` (OpenAI-compatible) to `/anthropic` (Anthropic-compatible) and upgraded default model from `glm-4` to `glm-5`.

### Fixed (Hub v0.7.0)
- **Hub dashboard output duplication**: `agent_output` SSE broadcast payload now includes the server-assigned row ID (`id: row.id`). The frontend SSE handler uses this ID directly instead of generating a throwaway `live-*` ID, so the polling deduplication check correctly suppresses the same line when it arrives via the 2-second poll.


## [0.12.0] - 2026-03-30

### Added (CLI)
- **Claude-proxy agent support** (`agentweave agent configure <name> --runner claude_proxy`): run Minimax, GLM, and any OpenAI-compatible model through the Claude Code CLI by injecting `ANTHROPIC_BASE_URL` and `ANTHROPIC_API_KEY` at subprocess level. API keys are never stored — only the env var name is recorded in `session.json`.
- **`agentweave switch <agent>`**: outputs eval-able `export KEY=VALUE` lines to activate a proxy agent in the current shell (`eval $(agentweave switch minimax)`).
- **`agentweave run --agent <name>`**: resolves env vars, builds relay prompt, and launches the Claude subprocess with env overrides — full one-command delegation to a proxy agent.
- **`agentweave relay --run` flag**: combines relay-prompt generation and immediate subprocess execution.
- **`agentweave agent set-session <name> <id>`**: manually register a Claude `--resume` session ID for per-agent conversation continuity.
- **`agentweave agent set-model <name> <model>`**: update the model name for a claude_proxy agent without reconfiguring all env vars.
- **Built-in provider registry** (`CLAUDE_PROXY_PROVIDERS`): minimax and glm ship with default base URLs, api-key-var names, and model names — `agentweave agent configure minimax` works with zero flags.
- **`src/agentweave/runner.py`** (new): shared helpers (`get_agent_env`, `build_claude_proxy_cmd`, `get_claude_session_id`, `save_claude_session_id`) used by both CLI and watchdog to avoid duplicating env-resolution logic.
- **Watchdog env-var injection**: claude_proxy agents are auto-pinged with `ANTHROPIC_BASE_URL` and `ANTHROPIC_API_KEY` injected into the subprocess environment — watchdog works for proxy agents without any manual steps.
- **`agentweave reply` guard**: passing a `msg-...` message ID now prints a clear error directing to `send_message` MCP tool instead of silently returning HTTP 405.
- **MCP protocol enforcement in context templates**: all agent context files (`claude_context.md`, `kimi_context.md`, `collab_protocol.md`, `ai_context.md`) now explicitly forbid `agentweave relay`/`agentweave quick` when MCP tools are available and document all three runner types as watchdog-handled.
- **`testrun/setup.sh`**: new test environment setup script; automatically injects `fastmcp` into the agentweave-ai pipx venv so `agentweave-mcp` starts correctly.
- `docs/kimi-task-hub-mcp-minimax-glm.md`: implementation brief for Hub-side proxy agent changes (used for cross-agent delegation).

### Added (Hub v0.6.0)
- **`runner` field in `AgentSummary`** (`hub/hub/schemas/agents.py`, `hub/hub/api/v1/agents.py`): `GET /api/v1/agents` now returns each agent's runner type (`native` / `claude_proxy` / `manual`) read from the synced `session.json`.
- **`get_agent_config` MCP tool** (11th tool in `hub/hub/mcp_server.py`): agents can query a peer's runner type, base URL, and API key env var name via MCP — enabling orchestrators to understand proxy agents.
- **Runner badge in `AgentCard`** (`hub/ui/src/components/agents/AgentCard.tsx`): dashboard shows amber "proxy" badge for `claude_proxy` agents and grey "manual" badge for manual agents — native agents show no badge.
- **Proxy and manual warnings in trigger panel** (`hub/ui/src/components/agents/AgentMessageSender.tsx`): amber warning for claude_proxy agents (env vars must be set on host watchdog); grey info banner for manual agents (no automation, requires human action).
- **`runner` field in TypeScript `AgentSummary`** (`hub/ui/src/api/agents.ts`): UI type matches API response.


## [0.11.0] - 2026-03-30

### Changed (CLI)
- **Logging migrated to Python `logging` stdlib**: replaced custom `log_event()` with two handlers — `JSONRotatingFileHandler` (writes same JSONL schema to `events.jsonl`, now with 10 MB rotation / 5 backups) and `HubHandler` (forwards INFO/WARNING/ERROR to Hub when HTTP transport active). Resolves file growth, missing stack traces, and absence of logger hierarchy.
- **`push_log()` added to `BaseTransport` as a no-op default**: removes latent `AttributeError` risk on LocalTransport and GitTransport.
- **`_configure_logging()` called at CLI and watchdog startup**: respects `AW_LOG_LEVEL` (default `WARNING`) and `AW_LOG_FILE` env vars for developer tracing.
- `eventlog.py` retains read-path utilities (`get_events`, `format_event`, `write_heartbeat`, `get_heartbeat_age`) — `agentweave log` output is unchanged.

### Added (CLI)
- `docs/logging-guide.md`: comprehensive developer reference covering logging architecture, migration rationale, and per-module log points for CLI and Hub.

### Added (Hub v0.5.0)
- Hub Docker build and `publish.yml` tag filter fix from v0.10.0 release cycle now included in Hub image.


## [0.10.0] - 2026-03-27

### Added (CLI)
- **Yolo mode** (`agentweave yolo --agent <name> --enable/--disable`): per-agent flag to suppress confirmation prompts, enabling fully autonomous agent loops
- **Session sync to Hub**: `session.json` is automatically pushed to the Hub on every save and on watchdog startup — agents appear in the dashboard without manual configuration
- **`push_session()` in HTTP transport**: new method that POSTs session data to `/api/v1/session/sync` endpoint

### Added (Hub v0.4.0)
- **`ProjectSession` table**: stores synced session data (one row per project, upserted on each sync) — agents and their roles are now derived from the session rather than a manual agent list
- **Session sync endpoint** (`POST /api/v1/session/sync`): upserts session data from CLI; called automatically by the watchdog
- **Agent role and yolo fields** in `AgentSummary` schema: `role` (`principal` | `delegate` | `collaborator`) and `yolo` (bool) now surfaced in agent cards
- **Session-based agent discovery**: agents page reads from `ProjectSession` DB table (falls back to filesystem `session.json`) — eliminates need for manual agent configuration

### Removed (Hub)
- **Agent Configurator UI** (`AgentConfigurator.tsx`) and associated manual `/configure` endpoints — replaced by automatic session sync


## [0.1.0] - 2024-03-07

### Added
- Initial release of AgentWeave
- Core session management
- Task creation and management
- Messaging system between agents
- CLI tool (`agentweave` command)
- Python API for programmatic use
- File-based protocol using `.agentweave/` directory
- Support for Claude and Kimi collaboration
- Role-based collaboration (Principal, Delegate, Reviewer)
- Task status tracking (pending → assigned → in_progress → completed → approved)
- Message inbox system
- Example scripts (basic_workflow, parallel_workflow)
- CLI examples (bash and batch)
- Markdown templates for tasks and reviews
- Comprehensive documentation

### Features
- **Session Management**: Initialize and manage collaboration sessions
- **Task Delegation**: Create and assign tasks to agents
- **Status Tracking**: Track task progress through workflow
- **Messaging**: Send messages between agents
- **Inbox System**: Check pending messages
- **Git Integration**: All state stored in Git-trackable files
- **Capability-Based Routing**: Automatic task assignment based on agent strengths


## [0.7.0] - 2026-03-22

### Added (CLI)
- **Auto-generated Claude Code skills on `agentweave init`**: running `init` now writes 8 ready-to-use `.claude/skills/` into the project, personalized with agent names, principal, and mode
  - `/aw-delegate` — delegate a task and auto-generate relay prompt when on local transport
  - `/aw-status` — full collaboration overview (tasks + inboxes + watchdog)
  - `/aw-done` — mark task complete and notify principal (safety-guarded)
  - `/aw-review` — request a code review from the reviewer agent
  - `/aw-relay` — generate relay prompt for manual handoff
  - `/aw-sync` — sync all agent context files from `ai_context.md`
  - `/aw-revise` — accept a revision and notify principal
  - `aw-collab-start` — auto-invoked session checklist (reads role, inbox, tasks)
- **Template improvements** based on multi-agent best practices research (Anthropic, Google ADK, OpenAI Swarm):
  - Security Guardrails section in `claude_context.md`, `kimi_context.md`, `ai_context.md` — hardcoded secrets, shell injection, SSL, path traversal
  - Performance Guardrails section — N+1 queries, blocking I/O, unbounded loops
  - Phase Discipline section — Explore → Plan → Implement → Verify workflow
  - Escalation Path table — 6 clear situations with explicit actions
  - `task_delegation.md` gains 5 new fields: Phase, Constraints, Output Format, Verification, Escalation Path
  - `collab_protocol.md` gains structured Handoff Message Format and Phase-Based Delegation table
  - `review_request.md` gains Review Scope selector and Verification checklist for reviewers
  - `kimi_context.md` synced with `claude_context.md` — Sub-Agent Setup section added
- **`aw-deploy` project skill** at `.claude/skills/aw-deploy/` — full release workflow for maintainers

### Added (Hub v0.3.0)
- **Agent Chat API** (`GET /api/v1/agent/{agent}/chat/{session_id}`): retrieves structured chat history for a given agent session, merging messages and agent output into a unified timeline
- **AgentPromptPanel UI component**: displays per-agent chat history in the dashboard with auto-scroll and live updates
- **AgentPromptMessage UI component**: renders individual chat messages with role-based styling (user vs agent)
- **agentChat API client** (`hub/ui/src/api/agentChat.ts`): React hooks `useAgentChatHistory` and `useAgentRecentChat` for polling agent conversation history


## [0.6.1] - 2026-03-21

### Added (Hub UI v0.2.1)
- **Expandable TaskCard**: tasks now expand inline to show requirements, acceptance criteria, deliverables, and notes
- **Expandable MessageCard**: long messages truncate with click-to-expand; message type and task ID chips in footer; subject shown as a labelled field
- Task interface extended with `assigner`, `requirements`, `acceptance_criteria`, `deliverables`, `notes` fields
- Assigner badge shown on task cards when assigner differs from assignee

### Fixed (Hub)
- `questions.py`: reply message sender changed from `"human"` to `"user"` for consistency with message schema


## [0.6.0] - 2026-03-19

### Added (CLI)
- Agent-specific context templates: `claude_context.md`, `kimi_context.md`, `collab_protocol.md` — generated via `agentweave update-template --agent <name>`
- `collab_protocol.md` template for cross-agent protocol documentation
- Session start checklist and role adherence rules embedded in agent context templates

### Removed (CLI)
- `agents_guide.md` template — replaced by per-agent context templates

### Added (Hub v0.2.0)
- **Agent Trigger endpoint** (`POST /api/v1/agent/trigger`): triggers an agent from the Hub UI; creates a message the host-side watchdog picks up and executes on the host machine — CLIs do not need to run inside Docker
- **Agent session listing** (`GET /api/v1/agent/sessions/{agent}`): returns available CLI sessions for an agent
- **Agent Configurator UI**: component to add/remove configured agents (reads from `session.json` or manual list)
- **Agent Message Sender UI**: compose and send messages to agents directly from the dashboard, with session resume support
- **Agent configure endpoints**: `POST/DELETE/GET /api/v1/agents/configure` for managing the configured agent list per project
- `Icon` common component and `useCopy` hook for the dashboard
- `hub/Dockerfile.dev` for hot-reload development workflow
- Static files support in Hub (`hub/hub/static/`)

### Changed (Hub)
- Major UI refresh across all dashboard components (AgentsPage, ActivityLog, EventRow, AgentCard, AgentOutputPanel, Sidebar, StatusBar, LogLine, LogsView, MessageCard, MessagesFeed, QuestionsPanel, TaskCard, TasksBoard, Badge, EmptyState, SetupModal)
- Tailwind config and global CSS overhaul for consistent dark theme styling


## [0.5.1] - 2026-03-15

### Added
- Hub UI glassmorphism redesign: animated background orbs, frosted glass panels, full dark theme
- Color theme picker in Hub settings (Ocean Deep, Cosmic Purple, Solar Flare, Forest Night, Neon Rose)
- Agent output streaming to Hub UI with thinking block rendering
- Kimi output parser and stderr capture for agent diagnostics
- Watchdog resilience: crash recovery on transient Hub connection errors

### Fixed
- HTTP transport: two bug fixes in MCP server
- CI: all ruff, black, and mypy errors resolved; lint checks scoped to Python 3.11 to avoid black version skew
- pyproject.toml: corrected PEP 621 `license` field format


## [Unreleased]

### Planned
- Web dashboard for visualizing collaboration
- Desktop notifications
- Slack/Discord integration
- Additional agent profiles
- Plugin system
- VS Code extension


## Release Notes Template

```
## [X.Y.Z] - YYYY-MM-DD

### Added
- New features

### Changed
- Changes in existing functionality

### Deprecated
- Soon-to-be removed features

### Removed
- Removed features

### Fixed
- Bug fixes

### Security
- Security improvements
```
