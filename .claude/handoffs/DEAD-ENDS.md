# Dead ends — the durable ledger

Things that do not work on this machine, in this repository, or with these tools, and the symptom
you will see when you hit one. **Append-only.** An entry is never deleted; when it stops being
true it is marked `RESOLVED` with the date and what changed, because "we used to believe this"
is itself worth knowing.

## Why this file exists

Until 2026-09-04 these facts lived only in each handoff's `## Dead ends` section, carried forward
by whichever session happened to write the next handoff. That made survival a coin flip, and the
cost was measured across the 108-handoff chain:

| Fact | Appears in handoff |
|---|---|
| Bash-tool `cd` persists between calls | 0003, 0020, 0024–0027, 0055, 0059, 0068, 0081, 0095–0098, 0106 — **then dropped** |
| `openspec --strict` reads only the first physical line | 0042–0046, **46-handoff gap**, 0093, 0096–0108 |
| `git merge -F -` does not read stdin | 0064, **40-handoff gap**, 0105–0108 |
| `pytest --timeout=` unavailable in `hub/tests/` | 0044, 0052, 0068, 0081, 0087–0088, gap, 0102–0108 |

Every one of those was paid for more than once. The `cd` entry was written down at handoff 0003,
re-learned at least seven times, dropped before 0107 — and cost three failed tool calls on
2026-09-04, during the session that built this file.

Compiled from 1,387 dead-end bullets across 193 handoffs (1,241 unique after dedupe). The same
fact recurred in up to five different phrasings — `npm run lint does not work` alone appears 19
times across 4 wordings. What follows is the deduped set, with the canonical phrasing.

## How to use it

- `/resume` reads this file. `/handoff` appends to it rather than re-copying the list forward.
- **Verify before trusting an entry older than a few weeks.** Entries carry the date they were
  last confirmed. Two facts in the founding set were already false when this file was compiled —
  see `RESOLVED` below — and an inherited-but-stale entry is worse than no entry, because it is
  believed.
- Add an entry the moment something costs you a second attempt. One line, the symptom, the date.

---

## Shell — the Bash tool

- **`cd` persists between calls.** A later call inherits the previous call's working directory.
  A background `pytest hub/tests/` once inherited a `hub/ui` cwd, collected nothing, and
  **exited 0** with "no tests ran". Use absolute paths after any `cd`, and never trust a
  background run's exit code alone — read the tail. *(Confirmed 2026-09-04, three times.)*
- **Long heredocs mangle content.** A ~180-line `cat > file <<'EOF'` through the Bash tool fails.
  Backticks, apostrophes inside Python string literals, and `\n` escapes are all eaten. Use the
  Write/Edit tools for anything longer than a few lines, and `git commit -F <file>` for commit
  messages. *(Confirmed 2026-09-04 — this file was written with Write for exactly this reason.)*
- **A doubled backslash reaches bash as a single one, at any length, even inside single quotes.**
  *Measured 2026-09-12 (day window, F324):* `printf '%s\n' 'a\\b' | od -c` prints `a \ b`, and a
  three-line quoted heredoc carrying `x\\fy` delivers `x\fy`. So `b"\\f"` in Python source sent
  through a heredoc arrives as `b"\f"`, a **form feed**, and a repair meant to put a backslash
  back into `FINDINGS.md` silently rewrote the same U+000C (the file came out byte-identical).
  A single backslash survives, which is why `"\n"` in a commit message looks fine. Anything
  whose meaning depends on a backslash goes in a file written with Write, and a byte-level
  change is spelled as `bytes([0x5C, 0x66])`, not as an escape.
- **Backticks in a double-quoted commit message execute.** `git commit -m "... `foo` ..."` runs
  `foo`. Use `git commit -F <file>`.
- **`git merge -F -` does not read stdin.** Write the message to a file first.
- **`grep -c` returning 0 exits 1**, which kills a `&&` chain. Use `;` or `|| true`.
- **`grep -oE` truncates at the em-dash** in files that use them as separators (`FINDINGS.md`
  headings).
- **A foreground `sleep` is blocked** by the harness, chained before or after another command.
- **A background shell dies at session teardown.** Anything that must outlive the session needs
  WMI (`Invoke-CimMethod Win32_Process Create`), not a backgrounded Bash job.
- **The Bash tool caps at 600s.** `pytest hub/tests/` exceeds it — see below.
- **A piped run reports the last command's exit code.** Use `${PIPESTATUS[0]}` when piping through
  `tail`.
- **`strings` is not available** in this Git Bash. Use `grep -ao`.
- **`grep -P` cannot scan for non-ASCII here.** *(2026-09-13)* It fails with *"-P supports only
  unibyte and UTF-8 locales"* and, in a loop, prints counts of 0 that look like a clean result.
  Scan for Unicode in Python with `PYTHONIOENCODING=utf-8`. Without that variable, printing a
  non-cp1252 character raises `UnicodeEncodeError`.
- **This Git Bash (5.2.37, msys2) forces `LC_CTYPE=C.UTF-8` and cannot be put in a plain C locale.**
  *Measured 2026-09-13 by F332's pre-approval review:* `LC_ALL=C`, `LANG=C`, `LC_CTYPE=C` and
  `POSIX` all leave it in `C.UTF-8`, so the four-hex escape for U+0100 inside `$'…'`
  (backslash, `u`, `0100`) decodes to the UTF-8 bytes `c4 80`. *(Aside: writing that escape
  through Claude Code's Edit tool stored the decoded character `Ā` instead, twice. Spell such
  escapes out in words, or build them from bytes.)* A probe that runs
  `LANG= LC_ALL=` in a hand-built environment shows the C-locale behaviour (the escape kept
  literal) that a spawned agent's bash here does not have. R3 of `a-quote-can-spell-a-slash` drew
  a false "Windows escape" from exactly that probe. Before arguing from bash locale behaviour on
  this machine, check `locale` inside the shell the product actually spawns.
- **`grep -rn ... hub/` times out** — it walks `hub/ui/node_modules`. Scope the path or use the
  Grep tool.

## Python and interpreters

- **Use `py -3.11`, never bare `python`.** `python` resolves to
  `~/AppData/Local/hermes/hermes-agent/venv/Scripts/python` — a different environment that yields
  3 phantom `pty_runner` failures on a tree that is actually green. *(Confirmed 2026-09-04.)*
- **`python` now *has* pytest (9.1.1), which makes this worse, not better.** The old entry read
  "the default python on PATH has no pytest" — it fails loudly no more. It runs, and lies.
  *(Updated 2026-09-04.)*
- **Only Python 3.11 exists on this machine**; 3.12 is CI-only. `black` therefore needs
  `--target-version py311` or it refuses with a safety-check warning.
- **`py -3.11 -c` printing `→` or `—` dies with `UnicodeEncodeError`** — stdout is cp1252. Set
  `PYTHONIOENCODING=utf-8` or avoid the characters.
- **A PowerShell mutate-and-restore corrupts every non-ASCII character in the file** *(2026-09-12,
  u2-reader)*. `Get-Content -Raw` in Windows PowerShell 5.1 reads a BOM-less UTF-8 file as cp1252,
  and `[IO.File]::WriteAllText` writes UTF-8 back: each `—` became `â€"`, 92 characters in
  `mcp_server.py`, the tests still passed, and only `git diff --stat` (586 lines for a ~330-line
  change) showed it. Mutate with `py -3.11` (`open(..., encoding="utf-8")`), and restore with
  `git checkout -- <file>` **only** when the working copy is committed. If it happens anyway,
  `testbed/scratch/night0912/enc_fix.py <file>` reverses the round trip exactly.
- **A `py -3.11` mutate-and-restore with `Path.write_text` turns every file it touches CRLF**
  *(2026-09-15, night iteration 5)*. Text mode on Windows writes `\n` as `\r\n`, so the restore
  is not byte-identical: `git status` then shows a file the change never edited as modified (it was
  `agents.py`, mutated and restored by M12), and `file` reports *with CRLF line terminators*. Git
  normalises at commit, so nothing reaches history, but the tree lies about what changed. Write with
  `write_text(..., newline="\n")` (or `write_bytes`). If it happens anyway: `sed -i 's/\r$//' <file>`.
  **`git checkout -- <file>` does not fix it** *(corrected 2026-10-07)*: under `eol=lf` git sees
  the CRLF file as unchanged and skips the rewrite; `rm <file> && git checkout -- <file>` does.
- **`py -3.11` cannot open a Git Bash `/tmp/...` path.** Use a Windows path.
- **`py -3.11 -c "import hub.main"` from the repo root fails** with an ImportError — this repo's
  `hub/` directory shadows the installed `hub` package. See the Hub section.
- **`shutil.rmtree(..., ignore_errors=True)` is a lie on Windows** — it silently leaves the tree.
- **`sqlite3` is not on PATH.** Use `py -3.11 -c "import sqlite3; ..."`. *(Confirmed 2026-09-04.)*
- **`ruff` and `mypy` are not on PATH in Git Bash.** Use `py -3.11 -m ruff`, `py -3.11 -m mypy`.
  *(Confirmed 2026-09-04.)* **And the failure is silent, which is why this entry keeps being
  re-learned** *(2026-09-09)*: `ruff check src/ hub/ tests/ 2>&1 | tail -5` prints
  `command not found` and then reports **exit 0**, because `$?` is the pipeline's last stage. A
  lint gate written that way reads as a pass while nothing ran. `black` *is* on PATH, so two of
  the three commands in the documented gate work and only the other two lie.
- **`pip` warns about two invalid distributions** in Python311 site-packages (`~gentweave-ai`,
  `~nteragent-framework`) — leftover partial uninstalls. Harmless noise, not a failure.
  *(Observed 2026-09-04.)*
- **The global Python resolves `import hub` to THIS CHECKOUT from any directory**, not only from the
  repo root — `C:\Users\huida\Documents\projects\AgentWeave\hub\hub\__init__.py`, confirmed with cwd
  set to `C:\Users\huida`. The repo-root shadowing entry above understates it. Consequence, found
  live: a `python -m uvicorn hub.main:app` started by the *global* interpreter serves the
  development checkout's code, whatever database it is pointed at. *(Confirmed 2026-09-07.)*
- **A Windows venv `python.exe` re-execs the base interpreter, so process listings name the WRONG
  interpreter.** `Get-CimInstance Win32_Process` reported
  `AppData\Local\Programs\Python\Python311\python.exe` for a server actually launched from
  `agentweave-live\venv\Scripts\python.exe`; `sys.executable` inside the process correctly reported
  the venv. Do not conclude "the wrong Python is running" from a command line alone. Check the
  **parent** process, or `(Get-Process -Id N).Modules` for paths under the venv. *(Confirmed
  2026-09-07, cost one false diagnosis.)*

## pytest

- **`pytest --timeout=` does not work in `hub/tests/`** — `pytest-timeout` is not installed;
  collection fails with exit 4. Use an external timeout. *(Confirmed 2026-09-04.)*
- **`pytest hub/tests/ tests/` in one invocation fails collection.** Both trees contain a
  `test_mcp_server.py`. Run them separately.
- **The Hub suite takes 20–24 minutes** and exceeds the Bash tool's 600s cap. Run it in the
  background or in chunks, and do not poll it.
- **`pytest -q` buffers everything**, so a redirected background run's file lags reality badly.
  A `[ NN%]` marker read from that file is meaningless — measure elapsed time from the process
  (`Get-Process | StartTime`) instead.
- **`pytest <nonexistent_file.py>` runs nothing and reports success-shaped output.** Check the
  collected count, not just the exit code.
- **`gh run view <id> --log-failed | grep -i failed` matches *passing* tests** *(2026-09-12)*: the
  Hub suite has dozens of tests whose names contain `failed`
  (`test_spawn_failure_marks_run_failed PASSED`), so the grep returns twelve green lines and hides
  the red one. Grep for the summary instead: `grep -E "(FAILED|ERROR) tests/|=+ .*(passed|failed).* =+"`.
- **Classify a red `hub-test` by its signature before blaming a commit** *(2026-09-12: 4 of ~11
  runs red that day, every one on a doc-only commit)*. There are **two** known intermittents with
  different signatures:
  - **F292:** a setup `ERROR` with `sqlite3.OperationalError: database is locked`.
  - **F314:** `FAILED test_flow_holds_the_loop_requirements.py::test_a_wide_flows_state_is_still_one_call`,
    `RuntimeError: <asyncio.locks.Lock …> is bound to a different event loop`.

  A red with either signature on a commit that touched no Python is not that commit's.

## git

- **`git worktree add` into the scratchpad fails** with "Filename too long".
  To test or collect an old tree, export only what you need instead: `git archive <sha> hub | tar -x -C <scratch>/h`, then run from there with `PYTHONPATH=<scratch>/h/hub` (used for F382, 2026-09-22).
- **Stage explicit paths.** `git add -A` sweeps in scratch files.
- **CI triggers only on push to `master` and PRs to it.** ~~A feature branch push runs
  nothing.~~ **RESOLVED 2026-09-06 — false as of the merge-gate work.** `ci.yml` now builds
  `autonomous/**` too (a prerequisite for the day window's merge gate, landed circa
  2026-09-04). Confirmed directly: every push to `autonomous/2026-09-04-daily` this session
  (six of them) triggered its own CI run, checkable with
  `gh run list --branch <branch> --limit N --json headSha,conclusion,status,databaseId`.
- **`gh run view --log` and the REST job-logs endpoint both refuse a still-running job.**
  `gh run view <id> --log` prints `run <id> is still in progress; logs will be available when
  it is complete` (exit 0, no content); `gh api repos/<o>/<r>/actions/jobs/<jobid>/logs`
  404s with `BlobNotFound`. There is no CLI-accessible live tail. The only thing you can read
  from an in-progress run is job/step *status* and timestamps —
  `gh run view <id> --json jobs --jq '.jobs[]|{name,status,conclusion}'`, or per-step
  `startedAt`/`completedAt` — which is enough to notice a job has been running far longer
  than its historical ceiling, just not to see why. *(Hit 2026-09-06, diagnosing a 3.5-hour
  `hub-test` hang — F292/F295.)*
- **A backgrounded `gh run watch <id> --exit-status` loses its exit code if anything is
  chained after it.** `Bash({..., run_in_background: true})` reports the exit code of the
  **last command in the string**, not of `gh run watch` specifically — `gh run watch $ID
  --exit-status; echo "DONE=$?"` always notifies "exit code 0" because `echo` always
  succeeds, even when the run actually failed. This is the `run_in_background`/task-
  notification-specific case of the general piping trap two entries up; it cost a session a
  wrong "CI is green" report to the operator on 2026-09-06 (the run had actually failed on an
  unrelated lint error). Run `gh run watch ... --exit-status` **alone**, as the entire
  backgrounded command, so the notification's exit code is the real one.
- **A `.gitignore` entry ending in `/` cannot be un-ignored by a later `!` negation.** Git does
  not descend into an excluded *directory*, so the negation is unreachable and the file stays
  ignored with no error. Exclude the contents instead — `dir/*` plus `!dir/keepme` — which
  leaves the directory itself visible. *(Hit 2026-09-04 adding `.claude/handoffs/*` with an
  exception for `DEAD-ENDS.md`.)*
- **`git check-ignore -v` cannot answer "is this ignored?" when a negation matches.** It prints
  the matching rule — including a `!` rule — and its exit code does not distinguish "ignored"
  from "explicitly un-ignored", so the obvious `&& echo ignored || echo not` test reports the
  opposite of the truth. Verify with `git add <path>` (does it get staged?) or
  `git status --short --untracked-files=all`. *(Hit 2026-09-04.)*
- **A commit made while an unattended window owns the tree must stage explicit paths and land
  immediately.** The window's agent is instructed to "never end an iteration with a dirty
  tree" (`.claude/skills/autonomous-session/scripts/run-iteration.ps1:196`), so any stray
  modified file left sitting will be swept into *its* commit. *(2026-09-04.)*
- **`git branch -d` refuses a branch that IS merged to master when its remote-tracking ref has
  diverged.** The message says so explicitly — "not deleting branch X that is not yet merged to
  `refs/remotes/origin/X`, **even though it is merged to HEAD**" — and is easy to misread as "this
  branch has unmerged work". Before reaching for `-D`, check the remote side directly:
  `git rev-list --count master..origin/<branch>`. Two branches reported this on 2026-09-07 and both
  returned **0**, i.e. nothing was at risk. *(Confirmed 2026-09-07.)*
- **`git worktree remove` needs the worktree's own path, and the branch stays behind.** Removing the
  directory does not delete the branch; run `git worktree prune` afterwards, then delete branches
  separately. Seven worktrees were removed this way on 2026-09-07 (six `agentweave/*` roster
  leftovers under `.agentweave/worktrees/`, plus the sidequest worktree). *(2026-09-07.)*

## openspec

- **`openspec` is on PATH directly** — `npx` is no longer required. *(Updated 2026-09-04; earlier
  entries all said `npx openspec`.)*
- **`openspec validate --strict` reads only a requirement's FIRST PHYSICAL LINE** when looking for
  `SHALL`/`MUST`. A requirement whose keyword is on line 2 is invalid and the message does not say
  why.
- **`openspec` rejects change names starting with a digit**, including date-prefixed ones
  (`2026-08-07-foo`) — and `status --change` rejects them too, not just `new`.
- **`openspec validate` with no target exits "Nothing to validate"** rather than failing. Pass
  `--all --strict` or a named change.
- **There is no `openspec sync` command** — the skill applies deltas by hand.
- **`openspec archive` prefixes the archive directory with the *UTC* date** when the change name
  does not already start with it, so a change archived after local midnight but before UTC midnight
  gets a **double date**. *(2026-09-10.)* `2026-09-07-clearing-instructions-asks-first` archived at
  00:59 local / 23:59 UTC and landed as
  `openspec/changes/archive/2026-09-09-2026-09-07-clearing-instructions-asks-first`. Left as the tool
  produced it — renaming by hand makes the result unreproducible — but do not read the leading date as
  the day the work was done.
- **`openspec archive` updates main specs by default; `--skip-specs` is how a hand-merged sync
  survives it.** *(2026-09-10.)* The bare command advertises "archive a completed change **and update
  main specs**", which would put a mechanical update on top of a file whose value is the judgement
  hand-merged into it. `--skip-specs` and `--no-validate` are **separate** flags, so skipping the spec
  step still validates. Verified by `md5sum` either side of the archive: byte-identical.
- **Clearing `testbed/` deletes evidence that live openspec changes cite.** *(2026-09-08.)* The
  2026-09-07 clean slate emptied `testbed/` to its two tracked files; the still-unapproved change
  `2026-09-07-a-dead-connection-is-never-handed-back-out` cites
  `testbed/scratch/f295/probe_pool.py` in `tasks.md:16` as the measurement that established which
  attributes its guard reads. The probe is gone and the citation is dead. **Before clearing the
  testbed, grep `openspec/changes/` for `testbed/`** — or accept that a proposal's evidence becomes
  unreproducible. (The specific probe was re-derived on 2026-09-08; see the SQLAlchemy section.)

## Node and the Hub UI

- **`cd hub/ui` first.** `npx vitest` from the repo root resolves a different project and picks up
  the wrong config.
- **`scripts/refresh_ui_bundle.py` must be run from the repo root**, not from `hub/`.
- **`cp -r dist/ static/ui/` merges rather than replaces.** Use the script, which is what records
  `ui-build-stamp.json`.
- **`npm test -- --runInBand` is invalid for Vitest.** Use `npm test`.
- **vitest full-suite runs flake on `chartersUi` / `runnersUi`** under a 5s timeout.
- **Adding a hook to a component breaks every test that mocks that component's module.** Nine UI
  test files mock `@/api/questions`; seven mock `@/api/permissions`.

## The Hub at runtime

- **`agentweave --port 8010` cannot start the trial Hub.** The console script is the *installed*
  `agentweave-hub`, whose bundled migrations lag this checkout — it dies with
  `Migration failed: Can't locate revision identified by '00NN'`. Start from `hub/` with uvicorn
  from source. This cost two sessions on 2026-08-24.
- **The Hub cannot be started from this repo's root.** `-m` puts the cwd on `sys.path[0]`, so this
  repo's `hub/` shadows the installed `hub` package and the child dies with
  `ImportError: cannot import name '__version__' from 'hub'` — 60 seconds later, with its output
  already sent to `DEVNULL`. Start from `hub/`.
- **The Hub API rejects `X-API-Key`.** Use `Authorization: Bearer <key>`.
- **A Hub restarted onto a stale database still answers `{"status": "ok"}`.** Health is not a
  database-identity check — confirm which file it serves by hitting the API and comparing mtimes.
- **Static UI changes appear without a restart; Python changes do not.**
- **Restarting the Hub: kill by exact PID and verify the new process**, then re-check. Stale PID
  files (`hub-8010.pid`, `hub.pid`) outlive their processes.
- **`PowerShell`'s `Invoke-RestMethod` swallows error bodies.** Use `curl`.
- **Deleting a Hub database orphans every `.agentweave/project.json` marker that pointed into it,
  and the installed 1.1.0 then refuses those directories.** Adding such a directory fails with
  `project_identity_conflict` — *"marked directory is a copied or orphaned project identity;
  register the copy explicitly as new"*. The error is about a **file on disk**, not about database
  rows, so "I reset the database" does not fix it: delete the stale `project.json` (keep the
  `logs/`, `context/`, `worktrees/` beside it) and the directory registers fresh. Seven orphans
  were left across this machine on 2026-09-07 by exactly this route. **Fixed on master** by
  `8ac12db` ("Adopt an orphaned project marker instead of refusing it") plus `fd3fea4`, which
  recreate the project reusing the marker's id and persist a `project_adopted` event — so this trap
  is specific to builds at or before PyPI 1.1.0. *(Confirmed 2026-09-07.)*
- **A drive agent cannot be told to `sleep 60`.** Claude Code 2.1.269, spawned as a Hub runner,
  answers a standalone `sleep 60` (Bash) and `Start-Sleep -Seconds 60` (PowerShell) with
  `Blocked: standalone sleep 60`, even with `dangerouslyDisableSandbox`. One Haiku agent then gave
  up on the turn; another skipped the step and went on, so the turn was 23–30 s instead of a
  minute. `scripts/drive/t_d1_0912_f319_reach.py` leg A had worked with `sleep 60` on 2026-09-12
  and silently lost its precondition on 2026-09-13: the agent never became the evidence author,
  so the leg measured something else. **Give the agent a real command that takes the time.** The
  harness commits `slow_step.py` (`time.sleep(60)`) into the fixture and says *run
  `python slow_step.py`*. A harness whose timing rests on a `sleep` instruction should also assert
  that the long step actually ran. *(Confirmed 2026-09-13, drive0913r, `run-63cea161a1d6`.)*
- **Reading the operator's `:8000` database: guessed column names fail, so read `pragma
  table_info` first** *(2026-09-13, cost a retry twice)*. `projects` has `working_directory`, not
  `working_dir`. `runs` has `agent` and `started_at`, not `agent_name` and `created_at`. Open it
  only as `sqlite3.connect("file:" + path + "?mode=ro", uri=True)` from `py -3.11`. The path is
  `~/.agentweave/hub/data/agentweave.db`, the default profile, **not** `profiles/live`. This worked
  while that Hub was serving, with no lock trouble. LoopEngine is `proj-03b9c6a6c37a`.
  Transcripts are in `~/.claude/projects/C--Users-huida-Documents-projects-LoopEngine*` (25
  directories, one per worktree, review and task checkout).
  *(2026-09-14, i1b: now 34 and growing — `ls -d`, never a count from here. `runs` has no cost
  column; cost is `turn_usage.api_equivalent_usd_micros` by `run_id`. The message that woke a run is
  `inbound_queue_entries.delivered_in_run_id`. `event_logs` is `event_type`/`data`/`timestamp`.
  Printing agent text from `py -3.11` dies on `cp1252` at the first `→`: start the script with
  `sys.stdout.reconfigure(encoding="utf-8")`.)*
  *(2026-09-14 evening, four more that each cost a retry. **There is no `jobs` table** — it is
  **`ai_jobs`**, and its columns are `cron`, `last_run`, `next_run`, `run_count`, `enabled`,
  `archived_at` — not `schedule` or `last_fired_at`. **`task_transitions`** has `actor_kind`,
  `actor_agent` and `run_id` — there is **no `actor_id`**. **`inbound_queue_entries`** has
  **`state`**, not `status`, and its values are `queued`/`delivered`/`withdrawn`. `tasks` has
  `updated`, not `updated_at`. The reliable move remains `pragma table_info(<t>)` first, and
  `select name from sqlite_master where type='table'` before assuming a table exists at all.)*
- **A drive runner's Haiku is `claude-haiku-4-5-20251001`, not `claude-haiku-4-5`** *(2026-09-15,
  cost one launch)*. `POST /projects/{P}/runners` with the bare name answers 400 *"'claude-haiku-4-5'
  is not a model 'claude' declares"* — the catalog (`hub/hub/model_catalog.py`) holds the dated id,
  with `haiku` as its alias. The playbook and change tasks say "`claude-haiku-4-5`" as prose; write
  the dated id in a harness.
- **Three drive-harness reads that return less than they look like** *(2026-09-15)*.
  `GET /projects/{P}/jobs` hides archived jobs unless `?include_archived=true`, so a "no job left
  enabled" teardown over the default listing cannot see one. `GET /projects/{P}/queue/{agent}` does
  not expose an entry's `task_id` (read it off the message, or `inbound_queue_entries.task_id`
  `mode=ro` on the drive database). A flow's task whose evidence is left `awaiting` cannot be approved
  by any reviewer, so a drive that is about *staffing* should expect `run_diverged` re-staffs after
  each review (F374), not verdicts.
- **A driven agent's own tool call can silently resolve an escape before it ever reaches the
  sandbox check** *(2026-09-15, F332's live drive)*. Asked to run `echo hi > $'..\u0100'` — a bash
  `\uHHHH` escape meant to reach `mcp_server.py`'s reader as six literal ASCII characters — Haiku's
  actual `tool_use` payload carried the *decoded* Unicode character instead, reproduced twice,
  including with an explicit "type the six literal characters, do not resolve this" instruction.
  Confirmed the cause is the model's own text generation, not the transport: a controlled JSON-RPC
  probe sending the literal six-character text through a correct `json.dumps`/`json.loads` round
  trip denies exactly as the unit test predicts. **A live drive cannot exercise a `\u`/`\U`-shaped
  escape (or likely any input an LLM would plausibly "helpfully" normalize) as literal text** —
  design the row's evidence at the unit/wire level instead, and expect the live turn to show
  something else. Not a defect in the sandbox code; recorded as a limit of what natural-language
  agent instruction can deliver verbatim.

## SQLAlchemy and Hub test patterns

- **`async with engine.begin()` does NOT put DDL in a transaction on SQLite** *(measured
  2026-09-10, and five F292 windows had assumed the opposite)*. SQLAlchemy's pysqlite/aiosqlite
  dialect emits no `BEGIN` until a **DML** statement, and `DROP TABLE`/`CREATE TABLE` are DDL. So
  `driver_connection.in_transaction` reads **`False`** after the first `DROP` inside the block, no
  `BEGIN` ever reaches the driver, and each of the ~90 drops in `Base.metadata.drop_all` is its own
  autocommit write transaction — taking and releasing SQLite's write lock ninety times, with a
  window between each for any other connection to take it. **Do not reason about "the transaction"
  around a `drop_all`; there isn't one.** If you need the sequence to be atomic, issue
  `await connection.exec_driver_sql("BEGIN IMMEDIATE")` first, which is what `hub/tests/conftest.py`
  now does. Verify with `in_transaction`, not by reading the `async with`.
- **`database is locked` has two mechanisms and only elapsed time tells them apart** *(measured
  2026-09-10)*. A genuine holder makes you wait out `busy_timeout` and then fail. But in WAL, a
  connection that took a read snapshot and then asks to upgrade to a write is refused
  **immediately, `busy_timeout` ignored, with nothing holding the file** — SQLite returns
  `SQLITE_BUSY` rather than risk deadlock. Measured side by side: **0.000 s** (snapshot, 30 s
  timeout ignored) vs **2.234 s** (real holder, 2 s timeout honoured). **Before hunting for a
  holder, record how long the failing statement waited** — sub-second means there may be no holder
  to find, and every instrument that samples for one will come back empty and look broken.
- **A session-wide SQLAlchemy event listener is a session-wide assertion** *(2026-09-10, cost one
  full-suite run)*. `@event.listens_for(engine.sync_engine, "before_cursor_execute")` registered at
  a test module's import fires for **every statement in the whole session**, not only the ones the
  test caused. A gate asserting *"every `DROP TABLE` ran inside a transaction"* therefore also
  judged `test_migrations.py`'s own `drop_all`, which is supposed to run unguarded — so it **passed
  run alone and failed in the full suite**, which is the direction that gets a test deleted rather
  than fixed. Bound it with a fixture that clears the recorder and is **named before** the fixture
  under test in the signature; pytest sets fixtures up in signature order.
- **A synchronous SQLite call on the event loop deadlocks against ANY open async write** *(measured
  2026-09-13, F351)*. The Hub's async engine (aiosqlite) and anything synchronous on the same file —
  APScheduler's old `SQLAlchemyJobStore`, a `create_engine("sqlite:///…")` — share SQLite's lock
  (journal mode `delete`). If any coroutine has inserted and not yet committed, its commit needs the
  event loop; a sync call made on the loop blocks it while waiting for that lock, so it waits out
  the full 5 s busy timeout and fails `database is locked`. Even a writer that would have held the
  lock for 0 s does it. The signature in a live database is a ~5–6 s gap between two writes a
  request makes back to back. **Never touch the database synchronously from async code in the Hub**
  — `await` it on the async engine, or keep the state off the database entirely.
- **The operator's Hub (port 8000) logs to `DEVNULL`** *(2026-09-13)*: `_hub_native_start` sends
  stdout and stderr nowhere, so a `logger.error` there is unrecoverable. Evidence has to come from
  what the Hub persisted — `event_logs` timestamps, row states — read with
  `sqlite3.connect("file:…?mode=ro", uri=True)`.
- **`session.get(Conversation, "conv-…")` silently never matches** — the primary key is not what
  you think it is. Query explicitly.
- **`session.delete()` refuses a never-flushed object.**
- **`ORDER BY EventLog.id` does not order by recency.** Order by timestamp.
- **`extra: "forbid"` rejects a forbidden *key* regardless of its value** — including `None`.
- **There is no `db_session` fixture.** Use `async_session_factory()` from `hub.db.engine`.
- **The `app` fixture is an httpx client with no `.routes`.**
- **Never read `create_app().routes` directly — this machine's Starlette is two majors behind CI's,
  so the shape you measure locally is not the shape CI sees.** *(Measured 2026-09-09.)* Here:
  starlette **0.52.1** / fastapi **0.136.3**. CI resolves starlette **1.6.0** / fastapi **0.141.1**
  fresh on every run (read off run `34325989834`'s install step), and 1.x stopped flattening
  `include_router` into `app.routes`: it holds `_IncludedRouter` wrappers whose inner `APIRoute`s
  carry *relative* paths. A direct comprehension therefore sees only the routes declared on the app
  itself — `/health`, `/docs`, `/assets`, `/openapi.json` — and every `/api/v1/...` path looks
  absent. **Use `api_route_paths` / `iter_api_routes` from `hub/tests/_routing.py`**, which walks
  either shape. This has now been the same mistake three times (`test_mcp_body_contract`,
  `test_request_strictness`, and `test_mcp_adapter_online`); the third cost **twelve consecutive red
  `hub-test` runs** and held the daily loop's merge gate shut for two days, as the only failure in
  4,032 tests, while passing locally every time it was run.
  **To check a framework-shape assumption against CI without waiting for CI**, build a throwaway
  venv — `py -3.11 -m venv <tmp>`, then `pip install -e ./hub[dev]` and `pip install -e .` into it,
  which resolves the newest allowed starlette exactly as CI does (~4 min). Run the suspect file
  with that interpreter. This is the only local way to see the 1.x route shape; the repo venv
  cannot show it.
- **`run.task_id` is NULL on most runs** — 154 of 202 measured. Read the transition table instead.
- **`run_job` returns 503 in tests** unless `get_scheduler()` is patched.
- **The aiosqlite connection internals the F295 guard reads ARE reachable from a pool listener,
  and the `close` pool event does fire.** *(Re-derived 2026-09-08 against SQLAlchemy 2.0.50 /
  aiosqlite 0.22.1, replacing the deleted `testbed/scratch/f295/probe_pool.py`.)* From a
  `checkout` or `close` listener on `engine.sync_engine`:
  `dbapi_connection` is `AsyncAdapt_aiosqlite_connection` → `._connection` is `aiosqlite.Connection`
  → `._thread` is a `Thread` with a working `.is_alive()`, and `._running` is present. Use
  `getattr(..., None)` for each — the guard is written to no-op when the shape is absent rather
  than crash a healthy checkout.
- **aiosqlite's own guards are two lines later than the change documents cite.** *(2026-09-08,
  aiosqlite 0.22.1.)* `close()`'s `if self._connection is None: return` is at `core.py:202-203`
  (cited as `199-201`, which is the `def` and docstring); `_execute`'s
  `raise ValueError("Connection closed")` is at `core.py:152-153` (cited as `151-152`) and its
  predicate is `not self._running or not self._connection` — **two** conditions, not one. The
  mechanism and the exception text in the citations are right; only the line numbers drift.
- **A payload-shaped model function must be tested against real route ordering.** A fixture in an
  order the route never emits is not evidence (F190: ascending lifecycle events fed to a route
  that returns newest-first, green for a month while the behaviour could not fire).
- **A race test whose mocked dispatch takes no database lock cannot show a concurrency repair
  works** *(2026-09-12, F328)*. R3 of `a-refused-review-leaves-nothing-behind` pinned "an entry
  withdrawn during the dispatch is not counted" with a patched `trigger_agent_directly` that
  recorded nothing, and it passed. A real review dispatch holds SQLite's write lock while it
  records the reviewer. The operator's concurrent `DELETE` waits on that lock and commits *after*
  the re-read the repair relied on. The pre-approval review's test O2 (a real staging, 0.3 s delay)
  measured the repair doing nothing. It is the payload-ordering rule above in another form: **the
  stand-in must take the locks the real thing takes**, or the race you are testing cannot happen.

## Browser and preview tooling

- **`preview_snapshot` returns ~25k tokens.** Use `preview_evaluate` with a targeted expression;
  reserve snapshots for actual visual checks.
- **`preview_evaluate` must return an object**, not a bare array or null, or it fails MCP schema
  validation. Wrap: `(() => ({...}))()`.
- **Radix menu items need dispatched `pointerdown`/`mousedown`/`mouseup`** before `click()`.
- **`requestAnimationFrame` never fires and `ResizeObserver` never delivers** in this environment.
- **`setPointerCapture` is unimplemented in jsdom** and throws.
- **`ta.blur()` does not fire React's `onBlur`** under browser automation.
- **`scripts/uishot.py` cannot capture an authenticated page** — it has no session.
- **`page.goto(..., wait_until="networkidle")` never settles** against the Hub (SSE keeps the
  connection open).
- **Never verify a native window with a screen grab — the operator is using this machine**
  *(2026-09-13, F343)*. `PIL.ImageGrab.grab()` taken to see a pywebview context menu captured the
  operator's full-screen game instead; the probe window was behind it. The images were deleted.
  What worked, and is better evidence anyway: open the window **off-screen and unfocused**
  (`x=-6000, y=-6000, focus=False`; a `hidden=True` window builds no native menu and measures
  nothing), drive it over CDP (`webview.settings["REMOTE_DEBUGGING_PORT"]` + Playwright
  `connect_over_cdp`, which never moves the real cursor), and read the result from the component's
  own event — WebView2's `ContextMenuRequested` lists every menu item, spelling suggestions
  included. **Run a `debug=True` positive control first**: without it, "no menu" cannot be told
  apart from "the instrument cannot see menus", and it was the control that showed a fix reading
  back `True` still produced no menu. Page screenshots from headless Chromium are fine; they show
  only the page.
- **A "can't select / right-click does nothing" report may be the pywebview window, which a browser
  cannot reproduce** *(2026-09-13, F343/F344)*. An investigation driving the bundle in headless
  Chromium found the answer text selectable — correctly, for a browser. The operator's surface is
  the desktop shortcut's pywebview window, whose defaults inject `body { user-select: none }` and
  turn WebView2's context menu off. Ask which window, or check the live Hub's parent process for a
  CLI holding `webview.start()`, before concluding a UI report does not reproduce.

## PowerShell (when driving it from the Bash tool)

- **`@'…'@` here-strings are PowerShell syntax and the Bash tool is Git Bash** — they do not work
  there, and mangle commit messages when attempted. *What it looks like, measured 2026-09-05
  (`6b98bdc`):* `git commit -m @'…'@` succeeds silently and produces a commit whose **subject line
  is a bare `@`**, with the real subject demoted to line 2 and a trailing `@` after the trailer.
  `git log --oneline` then shows `@` where the summary should be. It is not repairable after a
  push under a no-force-push rule, so the cost is permanent — use a Bash heredoc (`-m "$(cat
  <<'EOF' … EOF
  )"`) or repeated `-m` flags.
- **Bash-style quote escaping breaks PowerShell here-strings.** Keep each shell's syntax in its
  own tool.
- **`[System.Security.Cryptography.RandomNumberGenerator]::Fill()` does not exist on Windows
  PowerShell 5.1, and the failure is silent in the way that matters.** The method throws
  `MethodNotFound`, but if `$ErrorActionPreference` lets the script continue, the byte array stays
  **all zeros** — so a generated key has the right length and format and passes a regex check while
  being entirely predictable. Generate secrets with `py -3.11 -c "import secrets;
  print(secrets.token_hex(16))"` and assert the result is not a run of zeros. *(Hit 2026-09-07
  minting a Hub bootstrap key; caught only because the output was printed.)*
- **Windows PowerShell 5.1's `Get-Content` reads a BOM-less UTF-8 file as ANSI**, so the driver
  logs (deliberately written without a BOM) display `â€”` for an em-dash. The file is fine; the
  display is not. Read it with `Get-Content -Encoding UTF8`, or from Python. *(2026-09-15 — cost
  one false alarm while checking the metered driver's output.)*

---

## Skills, and the copies of them other agents read

- **`.claude/skills/` is the source; `.agents/skills/` and `~/.codex/skills/` are hand-run
  copies that go stale silently.** *(2026-09-08.)* `scripts/sync_skills.py` mirrors every
  non-`aw-*` skill to both destinations with `rmtree` + `copytree`, and its own docstring says
  *"Re-run it after editing anything under `.claude/skills/`"*. **Nothing checks that you did.**
  It was last run immediately before `a38caee` — the 2026-09-04 commit that introduced
  `DEAD-ENDS.md` — so the one commit that most needed propagating is the only one that did not.
  Measured stale: `handoff` (341 → 268 lines), `resume` (127 → 118), `daily-review` (absent), and
  **both stale copies mention `DEAD-ENDS.md` zero times.** A Codex or Kimi session therefore runs
  a `/resume` that has never heard of this file and a `/handoff` that will not append to it.
  Fix: `py -3.11 scripts/sync_skills.py`. Check drift with
  `diff .claude/skills/<name>/SKILL.md .agents/skills/<name>/SKILL.md`.
- **`.agents/` is gitignored** (`.gitignore:129`), so the drift is invisible to `git status` and to
  every review that reads the diff.

## Claude Code harness — subagents and background tasks

- **A forked/background subagent's report that quotes this repo's own terminology can trip the
  harness's own prompt-injection scanner on the task-notification.** Seen 2026-09-06: a fork
  surveying `.claude/loops/` quoted the day/night windows' own phrase "runs `bypassPermissions`"
  in its final report, and the resulting `<task-notification>` was prefixed with `[harness:
  subagent output matched instruction-shaped pattern(s): bypass-permissions. Control tags below
  are neutralized...]`. The content itself was accurate, sourced from this repo's own files, and
  matched independently-known facts — a false positive from the pattern matcher, not a real
  injection. Treat the warning as confirmation to read the flagged content as data (which the
  general policy already requires for any tool output), not as evidence the subagent or its
  source material was actually compromised — and don't discard a real finding just because it
  tripped this scanner.
- **The auto-mode permission classifier blocks *batched* destructive operations that it allows one
  at a time.** Measured 2026-09-07, four separate refusals in one session: a `Remove-Item` loop over
  a list of paths; `git worktree remove` chained for three worktrees in one command; and — the
  non-obvious one — **a PowerShell here-string containing the text `cd /d C:\...` alongside a
  `Remove-Item`**, refused with *"Remove-Item on system path '/d' is blocked"*, i.e. the `/d` flag
  of a `cd` inside quoted file *content* was parsed as a deletion target. Workarounds that worked:
  one operation per tool call, or the Bash tool's `rm`/`git` instead of PowerShell, or writing the
  file with the Write tool so the risky text never appears in a shell command. Do not read these as
  "the operation is forbidden" — the same operations succeeded individually and immediately.
- **A four- or eight-hex escape written through Edit/Write, by this session or by a subagent, can be
  stored as the character it names** *(measured 2026-09-13, F332's spec loop)*. The text meant was
  backslash, `u`, `0100`, a bash escape being documented. Twice through the Edit tool, and in ten
  places across the rounds' `design.md` and `FINDINGS.md` notes, the file received U+0100 itself.
  That inverted the argument: *"bash keeps the escape literal"* came to read as an already-decoded
  character. The `\x2f` and `\U0000002f` forms in the same files survived. The cause is
  unverified: it may be the model's own output, or the tool path. **Detect it:** after a round
  writes escape-heavy docs, scan them in Python for non-ASCII characters outside the usual
  typography, and read each hit in context (`5775064` is the repair and shows the method). **Avoid
  it:** spell such an escape in words, or build it with `chr(92) + "u0100"` in a script. Remember
  that a heredoc halves doubled backslashes (see Shell, above).
  **Reconfirmed 2026-09-15, a-quote-can-spell-a-slash Round 5:** it is not just the Edit tool — an
  `old_string`/`new_string` typed directly into an **Edit call** with a literal `Ā`-style
  token fails to match the file every time (the tool's own error names the swap it tried, and
  neither form matches), and a **Bash heredoc** (`py -3.11 - <<'PYEOF' ... PYEOF`) whose body is
  built with an f-string containing the same literal token is not reliably safer either — one
  attempt that session broke with `unexpected EOF while looking for matching` even though the
  heredoc delimiter was quoted, most likely because the Bash tool's own invocation re-parses the
  whole command as one shell string, so a body with many literal single quotes (bash `$'...'`
  syntax quoted as *text*, not run) can desync bracket/quote counting before the heredoc's own
  literalness would apply. **What worked reliably, every time, the rest of that session:** build
  the replacement text in a Python script using `chr(92)` (and `chr(0xNN)` for any other
  character worth spelling exactly, e.g. `chr(0xe9)` for é) rather than typing the escape or the
  character directly, **write that script to a file with the Write tool**, then run it as
  `py -3.11 <scriptfile>` — a plain file argument, not a heredoc — with every file write using
  `open(path, "w", encoding="utf-8", newline="\n")` to also dodge the separate CRLF trap below.
  Verify afterward with a non-ASCII character scan (the detection method above) before trusting
  the result.
  **Reconfirmed again 2026-09-15, same change, Round 6's fix-writing (this session):** the trap is
  not specific to `Ā` — a fresh Edit call typing `߿` and, separately, ` ` directly
  each landed as the raw character in `design.md`/`tasks.md`/`test-guide.md`, discovered only
  because this session's scan checked a wider codepoint range than the previous one used (the
  earlier scan's exclusion list was too narrow and missed ` ` on the first pass — **scan for
  every codepoint above 0x7F except a small, explicit allowlist of intentional typography**, not
  for "anything past some high threshold"). A short `\x`-style two-hex token (`\xd7`, `\c` forms)
  survived every Edit call this session without corruption; only 4-hex `\u` tokens did not. The
  fix script method above remains the reliable one and was used again, successfully, for all three
  files.
  **Reconfirmed 2026-09-15, F332 implementation session — the trap can hit the SEARCH string, not
  only the replacement.** An `Edit` call whose `old_string` contained a typed ` ` token (meant
  to match six literal characters already in `test-guide.md`) silently failed to match, twice, even
  though the target text was visibly present on a `Read` of the same lines. The tool's own mismatch
  diagnostic showed the string it had actually tried to match with the escape already collapsed to
  the raw character — i.e. the corruption happened to the argument as typed in the tool call itself,
  before any comparison against the file. A `Read` of the file is not proof the corruption is only
  in what gets written; check what the Edit tool reports it searched for, or skip straight to the
  Write-a-script method for any edit that needs to reference an existing `\uXXXX`/`\UXXXXXXXX` token
  by name, not only for the ones being newly inserted.

- **Driving `claude -p` from Python: pass the prompt on stdin, never as an argv element**
  *(2026-09-10, cost one full four-run measurement)*. `shutil.which("claude")` on this machine
  resolves to `C:\Users\huida\AppData\Roaming\npm\claude.CMD` — an npm **batch-file** shim. Two
  traps follow, and the second is silent:
  - `subprocess.run(["claude", ...])` raises `FileNotFoundError: [WinError 2]` because
    `CreateProcess` will not resolve a bare name to `.CMD`. Fix: `shutil.which` it first. Loud, so
    harmless.
  - **A multi-line prompt passed as an argument is truncated at its first newline**, because a
    batch file ends its line there. The run still succeeds, exit 0, valid JSON — and every model
    replied *"I don't see a command in your message."* Four runs, four plausible-looking results,
    all measuring nothing. **Read a result that says the model did not see your input as a
    delivery failure, not a model failure.** Fix: `subprocess.run([...], input=prompt)` with no
    positional prompt — `claude -p` reads stdin — which also sidesteps every quoting problem in a
    prompt full of `$`, quotes and backslashes.
- **`--dangerously-skip-permissions` is the discriminator between a *static* refusal and an
  *approval* refusal** *(2026-09-10)*. The harness's `permission_denials` records carry a
  `tool_name` and the `tool_input`, and **no reason field** — so "the command analyser rejected
  this shape" and "`acceptEdits` had nobody to answer" look identical, and the model's own
  narration about which one happened is unreliable prose. Re-run the same shape with the approval
  gate removed: what still fails is static, what now executes never was. This is what showed F301's
  five "refusal classes" to be reasons a command *needs approval* rather than reasons it is
  forbidden.
- **An interactive session can run a whole spec loop as sequential Opus subagents** *(measured
  2026-09-12)*. For `a-refused-review-leaves-nothing-behind`, R1 took 32 min, R2 24 min, R3 19 min,
  and the pre-approval review 15 min: about 1.5 h from nothing to an approvable change. **Each of
  the four found a real defect in the one before.** What made it work:
  - Each prompt names the binding verdict, the previous round's own "attack this" list, and the
    rule to re-derive against the code rather than re-read.
  - Each round commits and pushes its own work, with explicit paths.
  - Each reviewer is told to modify no tracked file and to leave the tree clean, because the 22:55
    arm refuses a dirty tree.
  - An operator question a round raises is put to the operator with `AskUserQuestion` **while the
    next round runs on the recommended answer**, which costs no wall-clock time.

- **The built-in `Explore` subagent inherits the main session's model — Opus, here** *(measured
  2026-09-15; the docs date the change to v2.1.198)*. Every Explore spawn in the 09-14 windows and
  in the 09-15 interactive session ran on `claude-opus-5` ($8.49 for three Explore reports that
  morning). `.claude/agents/Explore.md` now overrides it with `model: sonnet`; verified with an Opus
  main session: the Explore turn landed on `claude-sonnet-5` in `modelUsage`. A project agent named
  `Explore` does replace the built-in. Spawns that pass `model: "opus"` explicitly (the REV) are
  unaffected.
- **Headless `claude -p` waits 600 s for background tasks after the turn ends, then kills them**
  *(driver-day.log:4827, 2026-09-14)*: *"Background tasks still running after 600s; terminating.
  Set CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0 to wait indefinitely."* It killed a background REV
  after 54 calls ($8), and three iterations ended with their test suites still running. The driver
  now sets the ceiling to 60 minutes via `usage-policy.json` `env` — not `0`, so a hung task cannot
  hold an iteration until the 2-hour task limit.
- **`claude -p --output-format json` is one JSON line carrying everything a ledger needs**
  *(2026-09-15)*: `total_cost_usd`, `modelUsage` per model with `costUSD` (includes subagents and
  Claude Code's own Haiku side-calls; `usage` does not), `num_turns`, `subtype`, `is_error`,
  `api_error_status`, `subagent_stats`. `costUSD` is list price and matches $2/$10 (Sonnet 5),
  $1/$5 (Haiku 4.5) per MTok with cache reads at 0.1× and 1-hour writes at 2× input — exactly.
- **`--exclude-dynamic-system-prompt-sections` does not reduce the per-iteration cache write**
  *(measured 2026-09-15)*: after a commit, a fresh `-p` run re-wrote 5,306 tokens without the flag
  and 5,484 with it. Not adopted. Most of the old ~22k per-iteration write was CLAUDE.md and the
  listings after the changing section, which the CLAUDE.md slim addresses instead.
- **Path-scoped `.claude/rules/*.md` (`paths:` frontmatter) do load only on demand** *(probe
  2026-09-15, CLI 2.1.269)*: a marker rule scoped to `hub/ui/src/**` was absent at start and present
  after a Read of `hub/ui/src/main.tsx`.
- **A PreToolUse `Read` hook that exits 2 blocks the Read under `bypassPermissions` too** *(probe
  2026-09-15)* — the model receives the hook's stderr as the error. `large-read-guard.py` relies on
  it, and acts only when the driver sets `AW_AUTONOMOUS=1`.
- **`jq` is not installed on this machine.** The operator's jq-based statusline printed `ctx:--
  api:0%` placeholders for as long as it existed; replaced 2026-09-15 by `~/.claude/statusline.py`
  (the `.sh` is now a one-line `exec py -3.11` wrapper, so `settings.json` did not change).

## The installed CLI (`agentweave` from PyPI, outside this repo)

Facts about driving a *real* AgentWeave instance, learned setting one up at
`C:\Users\huida\agentweave-live` on 2026-09-07. These are about the shipped product, not this
checkout — the dev-repo traps are in "The Hub at runtime" above and still apply there.

- **Every `agentweave` subcommand needs BOTH `--profile` and `--port` when the instance uses a
  named profile** *(measured 2026-09-07)*. Omit them and the CLI looks for the `default` profile,
  finds no native pid file, and **falls back to assuming Docker**. Two concrete consequences on a
  natively-started Hub: `agentweave status` prints `Status: running (docker)` — on a machine where
  the Docker daemon is not even running — and `agentweave stop` fails with
  `failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine`, stopping
  nothing and leaving the port bound. With the flags, both are correct (`running (native)` with a
  PID; stop kills the process pair and frees the port). **The failure mode is a misleading
  diagnostic**: it blames Docker when the real problem is a profile mismatch, which cost this
  session a nearly-filed false bug report. Wrapper at `C:\Users\huida\agentweave-live\hub.ps1`
  exists so the flags are never forgotten.
- **`agentweave doctor` lists runner CLIs it merely *detected on PATH*, not ones it can use**
  *(measured 2026-09-07)*. On this machine it reports `claude, codex, copilot, kimi, opencode` as
  an `[OK]` line. Only **claude** and **codex** can actually be bound to a Runner and spawned —
  `RUNNER_CLIS = ("claude","codex")` in `hub/hub/db/models.py:300`, and the spawn path 501s for
  anything else. Detection is not support, and nothing on the `doctor` output says so.
- **The operator's port-8000 Hub runs this checkout, not the `agentweave-live` PyPI install**
  *(measured 2026-09-13)*. PID 3488's parent was `Python311\Scripts\agentweave.exe` — the system
  Python's **editable** install — on the default profile (`~/.agentweave/hub/data/agentweave.db`,
  head `0102`), while `hub-live-8000.pid` named a dead process and the `live` profile's database
  was untouched since 2026-09-07. Consequences: it runs `uvicorn` without `--reload`, so Python
  edits here reach it only on the operator's restart; but it serves `hub/hub/static/ui` from this
  checkout, so **`refresh_ui_bundle.py` + commit changes the operator's live app on their next
  reload** — check the bundle is compatible with the Python that process loaded (its start time vs
  `git log -- hub/ui/src`) before committing one. CLAUDE.md's 8000 paragraph did not match.
- **The pid the CLI reports at start is not the process holding the port** *(observed
  2026-09-07)*. Native start logs e.g. `Starting Hub (native, PID 17544)` and writes that pid to
  `~/.agentweave/hub/hub-<profile>-<port>.pid`, while a second python process (17208) is the one
  listening. `stop` handles this correctly and kills both — do not "fix" it by killing the
  recorded pid by hand.

## The `spec-queue/` contract — three ways a correct-looking document does nothing, or lies

- **Never write a `---` inside a dated section of `APPROVALS.md` or `DIRECTION.md`** *(2026-09-10,
  written and caught the same evening, only because the operator asked for a review of the night's
  setup)*. In both files `---` is the **inter-section delimiter**: every one of them sits
  immediately before a `## YYYY-MM-DD` heading and nowhere else. `night-window.md` iteration 1
  step 2 reads *"the newest day section only"*, so a rule placed mid-section can end that section
  early — leaving the prose above it and orphaning the `APPROVED` row below. The window then finds
  no token, falls through to the default backlog, **builds nothing, and reports that nothing was
  approved.** Silent, and indistinguishable from a night the operator genuinely did not sit down.
  **Verify by parsing, not by reading**: slice the file from the first `## 20..` heading to the
  second and assert the token you just wrote is inside the slice. Same class as the stale `ORDER:`
  line — a correct-looking approvals file that does nothing.
- **A dated section's *premises* are not protected by the newest-section-only contract — only its
  *instruction* is** *(2026-09-08, found by the day window reconciling its own log)*. A
  `DIRECTION.md` or `ROADMAP.md` section is read as both an order and a description of the world,
  and the world moves under it. The 2026-09-08 `DIRECTION.md` section and `ROADMAP.md` were written
  by one DECIDE session at **00:30** and both assert *"not one carries an approval token"*;
  `0d82d6d` approved all four at **01:24**. The day window read them at **09:01**, 7 h 31 m later,
  and inherited the dead premise into eight iterations of its log without noticing — the queue was
  still right, but only because a second authority (the drain gate) reached the same shape by a
  route that did not depend on it. **Before quoting a dated section's arithmetic, check whether
  `APPROVALS.md` or the file it describes moved after that section's own timestamp**:
  `git log -1 --format='%ad' --date=iso -- spec-queue/APPROVALS.md` against the section's stated
  writing time. The same session's `ROADMAP.md` also contradicted itself, saying "starved of
  verdicts" in its headline and "all four APPROVED" twenty-five lines below — **a long plan file is
  read at whichever line the reader reaches first**, so a closure has to be written at the headline
  too, not only in the row it closes.
- **A verdict token under any but the *newest* dated section is never read** *(2026-09-08)*.
  `APPROVALS.md`'s own header says *"Newest day first. Days below the newest are history and are not
  read."* Three of the four changes approved on 2026-09-08 had their descriptive rows under
  `## 2026-09-07`, `## 2026-09-06` and `## 2026-09-05`; writing `APPROVED` in front of *those* rows
  would have looked entirely correct and been invisible to the FIX window. **Restate the row under
  today's heading** rather than editing a row in history. `DIRECTION.md` has the identical contract
  for the day window.
- **`APPROVED` alone does not get a change built — the default queue is backlog-first**
  *(2026-09-08)*. `spec-queue/README.md`, decided 2026-09-01: unarchived changes first, then open
  findings by severity, and `APPROVED` rows only **third**. Four freshly approved changes sit behind
  8 unarchived changes and the findings list unless an **`ORDER:`** line promotes them — and `ORDER`
  applies to **that night only**, so it needs rewriting every evening with whatever remains.
- **`<change-name>` in a row is the directory name under `openspec/changes/` exactly.** Cheap to
  verify (`test -d openspec/changes/<name>`) and worth doing, because a typo is a row the window
  silently cannot match.
- **Writing *tomorrow's* `DIRECTION.md` section before today's window has fired cancels today's**
  *(2026-09-08)*. Both files read **only the newest dated section**, and `day-window.md` step 5 then
  asks whether that section is dated **today** — so a `## 2026-09-09` heading added on 2026-09-08
  makes the `## 2026-09-08` section below it history, and the 08:55 window takes the *default* queue
  instead of the instruction sitting right there in the file. The symptom is a window that quietly
  does the ordinary thing on a day it was told not to. **Write the section on the morning it
  applies, or after that day's window has fired.** The same shape as the `APPROVALS.md` entry two
  bullets up, in the opposite direction: there, writing under an *older* heading is invisible; here,
  writing under a *newer* one is destructive.
- **A finding's banner saying "no drive exists" is a claim, not a fact — grep the finding's own
  number first** *(2026-09-08)*. The 2026-09-03 banners reopened four severity-A findings on the
  reasoning that an archived openspec change is *"a plan marked done, not a drive of the built
  product"*. Correct reasoning; wrong for **F140**, whose drive was already recorded in
  `FINDINGS.md` twelve thousand lines above, two days before the banner. It cost F140 five days and
  a place on the operator's blocked list. Searching `openspec/changes/archive/` is not the same
  search as searching `FINDINGS.md`. ~~**F154 and F155 still carry that banner and have not had this
  check.**~~ **Checked the same day, and both were the same error**: F154 fixed `001a07d` and driven
  18/18 by `t_f154_wedged_review.py`; F155 fixed `0373867` and driven 23/23 by
  `t_f155_conflict_remedy.py` — both on 2026-08-31, both recorded in `FINDINGS.md`, both banners
  written three days *after* the drive they said was missing. **Three of the four the banner reopened
  were already driven.** The severity-A count went six → five → three in one day with no product code
  written. This is no longer one anecdote about F140: the grep is a standing precondition for
  believing any "not driven" claim on this page, and it costs about ten seconds.

## Unattended runs — failure modes the driver does not detect

- **`STATE-night.json` and `STATE-day.json` are stale between runs by design — do not "repair" one
  before an arm** *(2026-09-08)*. Found `STATE-night.json` carrying `stop_at` three days in the past
  (`2026-09-07T07:00`), a `branch` that had been superseded, and a `parent_sha` far behind master.
  None of it matters: `.claude/loops/arm-cycle.ps1` **rewrites the file wholesale** at arm time —
  fresh `stop_at` (rolled forward a day if the window's `Until` has already passed), `iteration = 0`,
  `current = "compose"`, a new `log_file`, and a settled cycle branch with a current `parent_sha`.
  Editing the stale file by hand before 22:55 changes nothing and risks looking like state the
  window wrote.
- **`arm-cycle.ps1` refuses to arm on a dirty working tree** *(2026-09-08)*. It prints
  `REFUSING: working tree is dirty. Leaving this window unarmed.`, lists the paths, and **exits 3**.
  The Scheduled Task still reports success-ish and the window simply never runs. So uncommitted work
  left in the tree at 22:55 costs the entire night, silently, and the symptom appears only in
  `.claude/autonomous/driver-night.log`. **Leave the tree clean before an armed window's start
  time.**

- **A Claude usage limit turns an autonomous run into a silent no-op loop** *(measured
  2026-09-07)*. The headless CLI printed `You've hit your session limit · resets 7:10pm
  (Europe/Lisbon)` and exited 1. `run-iteration.ps1` logs the child's exit code and exits with it;
  **nothing counts consecutive failures**, so the Scheduled Task kept firing every 5 minutes and
  produced **24 consecutive 2–3 second no-op iterations over ~2 hours** before the limit reset.
  The task stays `Ready`, the state file never changes, and the driver log looks like a run that
  is simply between iterations. Its only self-stopping conditions are a null `next_action` and
  passing `StopAt`; neither covers "the child keeps failing". **Diagnose by comparing
  `iteration start`/`iteration end` timestamps — a healthy iteration takes minutes, a dead one
  takes seconds.**
- **A watcher must grep for the failure signatures, not only the success ones** *(learned the hard
  way, 2026-09-07)*. A background watcher armed for that run filtered on review-page mtime, task
  existence, and a guessed error alternation (`Stopping\.|did not parse|Refusing|not found`). A
  usage-limit death matched **none** of them, so it would have run its full five hours and
  reported "expired" after the run's own stop time — while the operator had been told progress
  would be reported. Silence read as success. Watch for **forward progress** (iteration counter or
  commit count advancing within a bound) rather than for the absence of known errors.
- **A headless iteration that ends its turn to "wait for the monitor" kills its own background
  job 600 s later** *(measured 2026-09-13, night window, iteration 6)*. The iteration backgrounded
  the whole Hub suite at 00:20, armed a monitor, and ended its turn. `driver-night.log` at 00:31:52:
  `Background tasks still running after 600s; terminating. Set
  CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0 to wait indefinitely.` The suite died at 28% with no
  summary line, the iteration exited 0, and its uncommitted ticks were left in the tree for the
  next firing to find. **Under `claude -p`, any job longer than ten minutes must be waited on
  inside the turn.** Use repeated foreground waits of about 9 minutes each (a `py -3.11 -c` poll
  loop on the output file, with the Bash tool's `timeout` at 600000), not a monitor followed by
  the end of the turn. The other fix is to set that variable in the driver's environment. Not done:
  that is the driver's configuration, not a night item.
  **Recurred twice on 2026-09-14** (day window, iterations 16 and 18): each started the suite in
  the background, said it would be notified, and ended. Iteration 18 lost its whole log and state
  that way. A foreground recipe that worked (iteration 19):
  - split `hub/tests/test_*.py` into 10 lists balanced by file size;
  - run each as `timeout 585 py -3.11 -m pytest $(cat cN.txt) -q -p no:cacheprovider`, two or
    three as parallel Bash calls in one message. Each took 2–4 minutes;
  - add `tests/browser/` as an eleventh call, because the top-level glob misses it (72 skips);
  - check that the summed counts match the last whole run's.
- **The morning merge gate is read at ~09:00 and will essentially always find CI mid-run**
  *(2026-09-08, found by the day window itself and confirmed here)*. `AgentWeaveArmDay` fires at
  08:55, the window composes and reads the gate within a few minutes, and the CI suite takes 15–25
  minutes — so the gate's *"CI concluded `success` for this exact commit"* condition is unmet at the
  only moment it is checked. It correctly refuses a stale green from an earlier commit, so the
  landing is deferred to a `gate-retry` item that may or may not get a firing. **A cycle that
  "never lands" is more likely this than a real gate failure** — check `gh run list --branch <cycle>`
  for a *later* success before diagnosing anything else.
- **CI red on `master` usually means `hub-test` alone, and usually means the F292 flake — not your
  change** *(measured 2026-09-08: 4 failures in the last 20 `ci.yml` runs, ~22%, worse than the
  "~1 in 6" previously recorded)*. Confirm before assuming a regression:
  `gh run view <id> --json jobs --jq '.jobs[] | "\(.conclusion)  \(.name)"'`. On 2026-09-08 two
  docs-only commits failed this way while the two around them passed. **The consequence that bites:
  a red `master` keeps the merge gate shut**, so an unrelated flake blocks the cycle from landing.

- **A terminated iteration can leave `AgentWeaveNightLoop` *registered but Disabled*, and the whole
  window then silently never fires** *(measured 2026-09-14 23:30)*. Found at 23:34:
  `Get-ScheduledTask -TaskName AgentWeaveNightLoop` reporting `State: Disabled` with
  `LastTaskResult: 267014` (`SCHED_S_TASK_TERMINATED`) and a `NextRunTime` still ticking forward,
  which makes it *look* scheduled in `Get-ScheduledTaskInfo`. The 23:00 iteration had started,
  composed, committed `1bf256b` at 23:04, and then been killed; `driver-night.log` shows its
  `--- iteration start ---` with **no matching `--- iteration end ---`**.
  **Nothing in the pipeline disables a task.** `run-iteration.ps1` and `install-driver.ps1` only
  ever `Unregister-ScheduledTask` (three sites in the former, one in the latter), and
  `install-tasks.ps1` mentions `Disable-ScheduledTask` only in its own help text. So a `Disabled`
  driver task is always external — a kill, a stop gesture, or a hand-disable — and never the
  loop's own doing. **`State` is the field to check; `NextRunTime` lies.** Re-arm with
  `Enable-ScheduledTask -TaskName AgentWeaveNightLoop`; it keeps the existing trigger and picks up
  at the next 5-minute boundary.
- **Redirecting a window *after* it has composed needs `STATE-*.json` rewritten, not just
  `APPROVALS.md`** *(2026-09-14 23:30)*. `night-window.md`'s iteration 1 is the only firing that
  reads `APPROVALS.md` — *"Only the first firing of the window does this"* — and it writes the
  queue into `STATE-night.json`. Once it has run, editing `APPROVALS.md` changes **nothing** for
  that night, however correct the new `ORDER:` line is. To redirect a live window: write the
  `ORDER:` into `APPROVALS.md` for the record *and* rewrite the state file's `queue`, `current` and
  `next_action`. Write it **atomically** (`json.dump` to `.tmp`, then `os.replace`) — the driver
  fires every 5 minutes and `MultipleInstances IgnoreNew` does not protect a reader from a
  half-written file. Deprioritise the composed items rather than deleting them; they are legitimate
  backlog and the window may reach them.
- **The driver scripts are not in `.claude/loops/`** *(2026-09-14, cost one wrong search)*. That
  directory holds only `arm-cycle.ps1` and `install-tasks.ps1`. `run-iteration.ps1` and
  `install-driver.ps1` — the ones that actually run an iteration and own every stop condition —
  live in **`.claude/skills/autonomous-session/scripts/`** (and a mirror in `.agents/skills/…`).
  `.claude/loops/README.md` names them without saying where they are.

## Working in this checkout while an unattended window is running in it

*Added 2026-09-08. The day and night windows commit into the same working tree an interactive
session is sitting in, on a cycle branch, every few minutes.*

- **Check `git branch --show-current` before doing anything.** After `AgentWeaveArmDay` fires at
  08:55 the checkout is on `autonomous/<date>-daily`, not `master`. Work committed there is fine —
  it reaches `master` through the merge gate — but a session that believes it is on `master` will
  describe its own commits wrongly in a handoff.
- **A dirty tree you did not create is the window mid-iteration, not a problem.** Do not clean it,
  stash it, or commit it. Stage **only** your own explicit paths (the repo rule anyway), commit
  promptly, and push — the exposure window matters, because the playbook tells the window never to
  end an iteration with a dirty tree and unexpected modified files can confuse it.
- **Do not leave your own edits uncommitted while a window runs**, and do not leave them uncommitted
  going into 22:55 — `arm-cycle.ps1` refuses on a dirty tree and the whole night is lost.
- **The same trap has a MORNING mouth at 08:55, and an interactive session is the likeliest thing
  to walk into it** *(2026-09-09, walked into)*. `AgentWeaveArmDay` runs the identical
  `arm-cycle.ps1:118-125` check. A session that commits at 08:45 to leave a clean tree, then opens
  an editor at 08:50, is dirty at 08:55:01 and the **whole day window is skipped** — silently, to a
  hidden console. Ten minutes earlier that same session had written *"committed before 08:55
  deliberately, arm-cycle.ps1:118 refuses on a dirty tree"* into a commit message. Knowing the rule
  is not the same as holding the tree clean **through** the firing instant. **Between about 08:50
  and 08:56, and again 22:50–22:56, either be committed or do not be editing.**
  Detect it with `(Get-ScheduledTaskInfo -TaskName AgentWeaveArmDay).LastTaskResult` — **3 means it
  refused.** Corroborate before believing it: `STATE-day.json` and `driver-day.log` will still carry
  *yesterday's* mtime, and `Get-ScheduledTask AgentWeaveDayLoop` will not exist at all.
- **Re-arming a missed window by hand needs `-StartAt`; a plain re-arm fails in a way that reads
  like a bug** *(2026-09-09)*. `arm-cycle.ps1 -Window day` after 09:00 computes the *next* 09:00 —
  tomorrow — and `install-driver.ps1` dies with `Start 2026-09-10 09:00 is not before stop
  2026-09-09 17:00; the run would have no window.` The override exists and its own comment says it
  is for exactly this: `powershell -File .claude/loops/arm-cycle.ps1 -Window day -StartAt "09:15"`.
  **The failed first attempt is not harmless** — it writes, commits and pushes `STATE-day.json` and
  the day log before the installer runs, so the repo briefly carries an armed-looking state with no
  registered driver. Re-running with `-StartAt` reconciles it (`nothing to commit (state
  unchanged)`), so recover forward rather than reverting the arm commit.
- Concurrent commits interleave without incident: the window's next commit simply takes yours as
  parent. Observed working on 2026-09-08 09:20, with `e964226` landing between the window's
  `101f836` and its following iteration.

- **`git commit -F -` with a heredoc inside an `&&` chain failed once with
  `warning: here-document at line 1 delimited by end-of-file` and `Aborting commit due to empty
  commit message`** *(2026-09-08)*. It had worked several times in the same session, so it is
  intermittent rather than categorical. **The reliable form for a long message: write it to a file
  in the scratchpad with the Write tool, then `git commit -F <that path>`.** Costs one extra tool
  call and never loses a composed message.

- **`git push origin <sha>:master` updates the REMOTE ref and leaves the LOCAL `master` ref stale
  — and the merge gate reads the local one** *(2026-09-11, done, and it produced a false claim)*.
  Pushing a ref directly is the right way to merge while a window owns the working tree, because it
  needs no `git checkout` and so cannot yank the branch out from under a running iteration. But
  `day-window.md`'s gate condition is `git rev-list --count HEAD..master`, which resolves the
  **local** ref. After a direct push the local ref still points at the old sha, so the gate — and
  any window reading it — believes the merge never happened. Today's review page reported `master`
  as `5d928f5`, 26 commits behind, hours after it had been fast-forwarded to `6f7e486`. **Always
  follow a direct push with `git fetch origin master:master`**, which updates the local ref without
  touching the working tree either.
- **The merge gate cannot open while a window is running, and this is structural, not bad luck**
  *(measured by the day window 2026-09-11)*. The loop fires on `PT5M` and every firing ends in a
  commit, so at the start of any firing `HEAD` is at most ~5 minutes old; `ci.yml`'s `hub-test` job
  takes 10–15 minutes. A gate that requires a concluded green run **for HEAD's exact sha** therefore
  finds an in-flight run essentially always, no matter how many days pass. It has opened once ever.
  Checking at the *end* of a long firing helps only if the firing outlasts the build, which a
  25-minute firing does not. **Practical consequence: the gate opens in the gaps between windows, so
  an awake operator is the reliable path** — check the four conditions by hand and push the ref.
  And note the deeper half, measured the same day: **no `HEAD`-shaped rule of any kind can work
  while `F292` stands**, because a documentation-only commit can go red at ~6%.

## Measuring this repository's own documents

*Added 2026-09-08, after an instrument that read `scripts/drive/FINDINGS.md` was wrong four
separate ways in one afternoon. These are about measuring prose, not about any one script.*

- **Writing a census INTO the file it measures changes the census.** Measured, not theorised: the
  classification table published in `c18cb6f` matched the tree it was taken from (`c18cb6f~1`) and
  was **already stale in the commit that carried it**, because the prose naming `F32`, `F108`,
  `F161`, `F162`, `F187` and `F272` beside resolution words fed the cross-section arm six new
  matches. `FINDINGS.md` is an input to `scripts/classify_findings.py`. **Put computed counts
  somewhere the tool does not read** — `ROADMAP.md` — and leave a pointer in the measured file.
- **Reconcile two counts of the same thing the moment they disagree — the gap is the finding.**
  `grep -c` said **297** F-headings and the script said **271**; that 26 sat unexplained for a day.
  It was not a rounding difference: 26 findings had **no section at all** because their headings
  carry no `(A)`-style severity, and **one of them, F77, is open**. No census on that page had ever
  counted it.
- **An instrument that segments a document must be checked against the document's STRUCTURE, not
  only its vocabulary.** The same missing-parenthetical bug meant an unseen heading did not *end*
  the previous section, so **F71's section absorbed F72–F86, 1,223 lines**, and seven findings took
  their verdict from a neighbour's status line — four on the arm the script called trustworthy.
  Vocabulary tests (does "not fixed" read as fixed?) all passed while this was happening.
- **A self-report that does not recompute is a claim, not a measurement.** The same script printed
  *"3 of 5 hand-checked FALSE"* as a **string literal**. By then the true count was 7. This is the
  banner disease in Python: a sentence asserting a fact nobody re-derived.
- **`^#{1,4} F\d+ \(` is not a safe heading pattern for `FINDINGS.md`.** 46 headings lack a
  parenthetical, and headings also come in `(A-)`, `(—)`, `(B?)`, `(C, open)`,
  `(new, severity **B**)`, `(C, was B)`, `(RETRACTED, was B)` and `(C, harness)` forms.
- **A spawned review agent's findings are leads, not verdicts — check them too.** An Opus review
  correctly found both structural defects above, and was **wrong about the cause** of the third,
  asserting the published table *"never reproduced"*. It had reproduced, one commit earlier; the
  agent had not thought to test the parent. Both halves mattered, and only measuring separated them.

- **Backticks in a double-quoted `git commit -m` execute.** *(Re-confirmed 2026-09-08, having
  already been in this file.)* It cost a failed commit with
  `error: pathspec 'the' did not match any file(s)` and `relative: command not found`, because the
  message contained `` `uvicorn hub.main:app` ``. The ledger entry above was right and was not read
  first. **Use `git commit -F <file>` for any message containing backticks — which, in this
  repository, is most of them.**
- **A test for a guard is decorative unless the guard's output is the ONLY route to the asserted
  verdict** *(2026-09-09, found by a surviving mutation)*. Two tests written for
  `scripts/classify_findings.py`'s quotation stripping asserted `RESOLVED` on a fixture that also
  carried a `**Status:** fixed` line. `RESOLVED` is decided before `OPEN`, so both passed with
  `dequote` disabled entirely — the mutation survived and the tests proved nothing. **The fix is in
  the fixture, not the assertion: remove every competing signal, then assert the weaker claim**
  (`!= "OPEN"` rather than `== "RESOLVED"`). Generalises past this file: when a function picks a
  verdict by precedence, a fixture that satisfies a *higher*-precedence branch cannot test a lower
  one.
- **Widening a guard can reveal that an incidental property of the old form was load-bearing**
  *(2026-09-09, cost six verdicts and two wrong diagnoses)*. `NEG_BEFORE` was
  `\b(not|never|...)\W{0,12}$` — which cannot span a word, so it was **line-local by accident.**
  Widened to tolerate intervening words, a finding's *title* immediately reached across a blank line
  to negate its own `**Status:** fixed`, and F16/F27/F46/F58/F95/F100 silently became `UNCLASSIFIED`.
  Two successive hypotheses about the cause were wrong before the pre-match window was printed.
  **When widening a pattern, enumerate what the narrow form was incidentally preventing, and state
  the constraint you intended explicitly** — here, the line bound — rather than inheriting it.
- **Debug a regex by printing the actual matched text and its pre-window, not by reasoning about the
  pattern** *(2026-09-09)*. Two plausible explanations for the six lost verdicts were constructed and
  committed to before the 40 characters preceding the match were printed; both were wrong. One
  `print(repr(pre))` settled it immediately.
- **An `ORDER:` line may name work that is neither a change directory nor an `F<n>`, provided the
  same section defines it** *(2026-09-09, driven)*. Four items — `R1-ratchets`,
  `R2-archive-collision`, `R34-model-catalog`, `DAY1-constraints` — were appended to the line with a
  definition block below giving each a target, a done-condition and its source verdict. The night
  window resolved and completed all four. The format example in `spec-queue/README.md` shows only
  change names and finding numbers; it is an example, not the grammar. **What the window needs is
  resolvability, not a registered id.**
- **A merged branch stops being merged the moment you commit to it again, and
  `arm-cycle.ps1` reads that at firing time, not at merge time** *(2026-09-09, a prediction made and
  then falsified by the predictor)*. After fast-forwarding `master` to the cycle branch, the arm was
  expected to cut a fresh `autonomous/<today>-daily`. A later commit on the branch put it one ahead
  of `master`, so `git branch --merged master` no longer listed it, `$openCycle` found it, and the
  night **continued the old branch**. Both behaviours are correct; the state is read at 22:55.
- **`git rm --cached <path>` followed by `rm <path>` makes a later `git add <path>` fail**
  *(2026-09-09)*: `fatal: pathspec '<path>' did not match any files`, which aborts an `&&` chain. The
  deletion is already staged by the `git rm --cached`, so the `git add` is both unnecessary and
  fatal. To stage a deletion of a tracked file, `git rm <path>` alone is enough.

## Reading the live Hub's own data, and the traps in it

Added 2026-09-16 while measuring where a project's token budget actually went.

- **`turn_usage` in the operator's live database is the authoritative per-run token and cost
  record**, and reading it read-only is safe and sanctioned: open
  `~/.agentweave/hub/data/agentweave.db` as `file:<path>?mode=ro` with `uri=True`. One row per
  Hub-owned run, with `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`
  and `api_equivalent_usd_micros` as the runner reported them. A "turn" is one run, which is many
  provider API calls internally, so per-turn input routinely exceeds any context window - that is
  correct, not a bug in the data. *(verified 2026-09-16)*
- **23% of measured rows carry a NULL `model` and zero tokens.** They are skewed toward same-agent
  continuation turns. Averages over measured rows are sound; **totals are understated**, and any
  claim of the form "N of M turns" must say whether M is the measured population or the subset you
  could classify. Getting this wrong produced a wrong sentence in a proposal this session.
  *(verified 2026-09-16)*
- **`agent_outputs.payload` names the tool under the key `tool`, not `name`, and its `input` is a
  JSON string inside the JSON** - double-encoded. A parser that looks for `name` and reads `input`
  as a dict silently finds nothing, or worse, finds a fallback. This session drew a confident,
  wrong conclusion from exactly that mistake before checking a raw row. Dump one payload before
  trusting any aggregate over this table. *(verified 2026-09-16)*
- **`<project>/.agentweave/tasks/<task-id>/src` is PRODUCT SOURCE, not scratch.** Agents work in a
  per-task worktree under `.agentweave/`. A path classifier that treats everything under
  `.agentweave/` as temporary will report that developers never touched product code. Real scratch
  is `.tmp/`, `.aw_tmp/` and `reviews/<agent>/.scratch-*`. *(verified 2026-09-16)*
- **Agents write into Claude Code's own memory directory**
  (`~/.claude/projects/<mangled-project-path>/memory/`), out of band and invisible to the Hub. In
  one project a reviewing agent had put 60 writes across 16 files there, including per-task review
  notes. If you are auditing what an agent did, that directory is part of the evidence and no Hub
  query will show it to you. *(verified 2026-09-16)*

## Measurement methodology traps

Added 2026-09-16 after one of these reached a committed specification.

- **Never multiply independent marginal maxima and call the product an observed worst case.** A
  figure of "~13,032 characters, observed, from real documents" was written into a proposal and a
  design this session. It was `362 (max criterion length) x 12 (max criteria per requirement) x 3
  (max requirements per task)` - three maxima that co-occur in no document. The real measured worst
  case over the same corpus was 5,462, a 2.4x overstatement, and it had been used to justify adding
  a whole capability to a change. **If a number is a product of other numbers, say so, and measure
  the joint quantity directly.** *(2026-09-16)*
- **Check that the corpus contains an instance of the thing you are sizing.** The same measurement
  sampled 41 spec payloads to size what a *declared task* would carry - and none of those 41
  documents declared any tasks. *(2026-09-16)*
- **A subagent's finding is a claim, not a result.** Three adversarial reviews this session each
  found real blocking defects, and each also asserted at least one thing that did not survive
  checking. Verify a finding before acting on it, especially one you are about to write into a
  spec. *(2026-09-16)*

## Python stdout encoding when printing repository content

- **A `py -3.11` heredoc that prints text drawn from the repo or the database will die on cp1252**
  with `UnicodeEncodeError: 'charmap' codec can't encode character ...`, because the console
  encoding is not UTF-8. It kills the script mid-output, so you get a partial result that looks
  like a short answer. Start any such script with
  `import sys; sys.stdout.reconfigure(encoding="utf-8", errors="replace")`. *(verified 2026-09-16)*

## Starting a Hub from source can land on the operator's real database

- **`hub/config.py:16` used to default `DATABASE_URL` to `Path.home() / ".agentweave" / "hub" /
  "data" / "agentweave.db"` — the operator's live `:8000` database — with no guard.** Any Hub
  started from `hub/` whose `DATABASE_URL` failed to reach the process landed on it silently. The
  2026-09-19 day window hit this: it set the variable, backgrounded `py -3.11 -m uvicorn` with `&`,
  and the variable did not survive a `kill` + `rm` + restart sequence inside one Bash tool call.
  **This is what `a-hub-that-was-not-told-which-database-refuses-to-open-one` (2026-09-22) removed
  — a Hub with no `DATABASE_URL` now refuses to start instead of landing here.** What follows is the
  failure mode this fix removed, kept because a Hub older than that change (or a caller that does
  supply a value) can still land in it: export the variable in the same command as the server, and
  verify from the server's own startup log — since 2026-09-22 the log states the fact directly (the
  Hub's own line, `hub/hub/main.py`'s `lifespan()`, printed before `init_db` runs: absolute path,
  pid, whether the file existed before this process opened it). **On a Hub older than that change**,
  fall back to the weaker tell: a fresh throwaway file logs the whole `0065→0103` migration chain, an
  existing database logs only `Application startup complete`. Do not reconstruct which working
  directory the 2026-09-19 start ran from — the finding never established one, and the two
  candidates (`hub/`'s `.env`, or the home default) name different databases; describe the failure
  as "a DATABASE_URL that did not reach the process", not a location. *(2026-09-19; corrected
  2026-09-22, `a-hub-that-was-not-told-which-database-refuses-to-open-one`)*
- **Verify a claimed corruption before believing it.** That same window reported the file had "only
  18 tables, an empty `alembic_version`, and a schema predating migration 0065". **It does not.**
  Read `mode=ro` the same day: **46 tables, `alembic_version` = `0103`, `integrity_check` = ok, 3
  projects, 348 runs, 87 tasks, 12,500 event_logs.** Whatever produced the 18-table reading was not
  this file. A scary reading about the operator's data is exactly the kind of claim to re-derive
  before acting on it — or before telling them. *(2026-09-19)*
- **The trap fired a second, harmless time the same night, through a different syntax.** The night
  window's `unrh-drive` step used the Bash tool's inline-prefix form,
  `DATABASE_URL="..." AW_BOOTSTRAP_API_KEY="..." py -3.11 -m uvicorn hub.main:app --port 8092`, run
  from `hub/`. The server started and logged a full `0001→0104` migration chain — which looked like
  proof of a fresh file — but the intended profile directory (`~/.agentweave/hub/profiles/
  drive0919c/`) never existed afterward, and the operator's live file's `alembic_version` read
  `0103` both before and after, unchanged, while its `event_logs` count kept growing on its own.
  The env var did not reach the `py` launcher's child either way; the full migration log was real
  but for a database this session never located (most likely reclaimed or pointed at a location
  this session's tools could not see — not resolved). **The fix that worked:** set the env vars in
  PowerShell (`$env:DATABASE_URL = "..."`) before `Start-Process`, and pre-create the target
  directory with `New-Item -ItemType Directory -Force` first. **Corrected 2026-09-22
  (`a-hub-that-was-not-told-which-database-refuses-to-open-one`):** raw `sqlite3`/`aiosqlite` will
  not create a missing parent directory (`OperationalError: unable to open database file`), but
  **the Hub itself does** — `engine.py:346-350` calls `os.makedirs(..., exist_ok=True)` before
  opening. So directory-existence is not just the cheap first check for a crashed start; it is
  stronger than that, because the Hub would have created the directory itself: a profile directory
  that does not exist afterward proves the `DATABASE_URL` never reached the process at all, not
  merely that a launch failed against a missing directory. **To recover: kill the PID group 2's
  line printed** (`hub/hub/main.py`'s `lifespan()`, since 2026-09-22); failing that (an older Hub,
  or a launch that died before that line), **kill only the exact PID `netstat -ano` names as
  `LISTENING` on the target port** — never a blanket `taskkill /IM python.exe`, which does not match
  `pythonw.exe` and is what turned the first occurrence into a real outage; the operator's app can
  be killed by it while `Get-Process` shows no `python`. *(2026-09-19, night window, `unrh-drive`)*

## Telling whether the operator's `:8000` app is running, without touching it

- **Read its scheduler's own heartbeat out of `event_logs`.** The operator's Hub fires a job every
  5 minutes and writes `job_fired` + `queue_entry_queued` rows (and `queue_entry_abandoned` when an
  entry ages out). The **last timestamp is when the process stopped.** This is the only way to
  establish a before/after without starting, probing or calling `:8000`, all of which the standing
  rule forbids. Used 2026-09-19 to establish that a `taskkill /IM python.exe /T` had almost
  certainly killed the operator's live app: events ran at exact 5-minute boundaries from
  `00:00:00` to `09:40:00.704` and then stopped dead. *(2026-09-19)*
- **Those timestamps are UTC; Windows file mtimes are local.** In September that is BST, `+1`. The
  database's mtime read `10:40` for a last event of `09:40` — the same instant, not an hour of
  unexplained activity. Getting this backwards invents a discrepancy that is not there.
  *(2026-09-19)*
- **`taskkill /IM python.exe` does not match `pythonw.exe`.** The operator's app is documented as a
  `pythonw`-hosted pywebview window, so "`Get-Process` finds no python running" is not evidence
  that it was not killed — check the event heartbeat above instead. *(2026-09-19)*

## `scripts/backlog_page.py`'s delta report covers findings only

- **`SINCE LAST GENERATION` reports finding counts and `newly filed: F<n>`, and says nothing about
  requests.** Adding `R4` and `R5` to `spec-queue/REQUESTS.md` on 2026-09-19 moved `requests` 1→3
  and `items` 205→207 in the page's embedded snapshot while the printed report mentioned neither.
  The page itself renders them correctly — only the delta block is blind. To confirm a request
  landed, read the `requests` field out of the `<script type="application/json"
  id="backlog-data">` block rather than trusting the console summary. *(2026-09-19)*

## Waiting for CI without restarting its own clock

- **`gh run watch <id> --exit-status` backgrounded is how you wait for the merge gate**
  *(2026-09-19)*. A full CI run on `autonomous/**` measures **~13-14 minutes**. The gate's problem
  was never the waiting — it was that the *next firing's own commit* moved `HEAD` to an unbuilt sha
  before the wait could pay off. Get the id with
  `gh run list --branch <b> --limit 5 --json databaseId,headSha,status,conclusion,workflowName --jq ...`,
  then `gh run watch <id> --exit-status --interval 30` as a background command. Measured green on
  `a435f48` after ~14 minutes.
- **The four gate conditions are cheap to check and worth checking separately** *(2026-09-19)*:
  `git rev-list --count HEAD..master` is 0; `git status --short` empty and
  `git rev-parse HEAD` == `git rev-parse @{u}`; CI `success` at HEAD's sha; no line-initial
  `HOLD MERGE` in `DIRECTION.md`'s newest section. On 2026-09-19 conditions 1, 2 and 4 had been
  holding for four days and only 3 failed.

## A machine reader needs the row, not the prose — `APPROVALS.md`

- **An approval written only as a `### APPROVED — <name>` heading is invisible** *(2026-09-19)*.
  `backlog_page.py`'s `approvals_rows()` matches `^-\s+(APPROVED|REVISING|REJECTED)\s+(\S+)`, so a
  heading plus an `ORDER:` line parses as **no token at all**, and the page renders an approved
  change as still waiting on the operator. That is how the 2026-09-19 omission was caught. `ORDER:`
  *does* still parse from inside a fenced block, because the regex is line-initial. **Write both the
  prose and the `- APPROVED <name>` row.**
- **`newest_section()` used to take the first `##` positionally** *(fixed 2026-09-19, `a435f48`)*.
  The spec-queue files declare "newest day first" and are hand-written, so the convention is a
  promise nobody enforced — and it had been broken: 09-18 and 09-19 were appended at the *bottom*,
  so every machine read of "the newest approvals section" returned **09-16** for three days. It now
  sorts by the date in the heading. **The night playbook matches on the armed date rather than
  position, so the windows were never at risk — the page was.**

## Exact-string edits on the large `openspec/changes/**` markdown files

- **Do not reconstruct the `old` string from memory for a Python `str.replace`** *(2026-09-19)*.
  These files run to 700-1000 lines with em-dashes, en-dashes and nested emphasis, and a
  reconstructed block silently drops a sentence — three `AssertionError`s this session from exactly
  that. **Grep for a unique first line, read the real block with `sed -n 'A,Bp'`, then replace by
  line index** (`lines[A-1:B] = new`), or copy the block verbatim from the `sed` output.
- **`assert old in t` before every replace.** It converts a silent no-op into a loud failure. Every
  one of this session's three misses was caught by it rather than by re-reading the output.
- **Measured runtime:** `py -3.11 -m pytest hub/tests/test_a_held_agent_is_busy.py
  hub/tests/test_a_task_nothing_will_move_holds_nobody.py -q` → **55 passed in 36.2s**
  (2026-09-19, `7d805df`). Cheap enough to run as a routine guard, unlike the full suite's 15-47
  minutes.

## A round you wrote yourself is not a check

- **2026-09-19, measured twice in one day.** R5 (written interactively) re-derived `D1` of
  `an-unstaffed-review-names-its-holders` against option (f) and found that D1 would revert
  `4b59ee0`. An independent adversarial Opus subagent then found D1 would **also** revert
  `a-spent-allowance-holds-the-queue`, via `agents_held` ORed into the running set **in the very
  expression R5 had quoted**. Measuring the character budget afterwards found a third defect
  (`.;` in the operator's own sentence) that five consecutive rounds had specified past.
- **The pattern to expect: one defect per pass, and each pass finds what the last missed.** Three
  consecutive passes over one change, each finding something new, is the observed rate. Treat "my
  own round says it is clean" as unevidenced, and prefer partial `ORDER:` lines that stop at the
  part whose correctness its own tests can prove.

## `openspec validate --strict` cannot see a contradiction between two requirements

*Measured 2026-09-19 evening.* It validates each requirement in isolation — shape, `SHALL` on the
first physical line, at least one scenario. **Nothing checks one requirement against another, and
nothing checks a requirement against its own scenario list.** A change can therefore pass `--strict`
six times running while:

- two requirements in the **same capability** govern the same operator-visible sentence and
  disagree about what it may say (`a-loop-staffs-the-agent-it-names`, R4-2: the delta's new rule
  needed a third clause in a 409 that `agent-loops:1471` says "SHALL say which of those **two**
  held");
- a requirement's own scenario list holds an unconditional scenario and a strict specialization of
  it with the **opposite** THEN (same change, R4-3);
- the proposal cites as its authority the design section that refutes it (R4-1).

**So a green `--strict` is evidence about form, never about consistency.** The only thing that finds
this class is a pass that reads the artifacts *against each other*. Budget for that explicitly; four
rounds on one change each found exactly one defect, and three of the four were this shape.

## Before working a `backlog_page.py` LEDGER WARNING, read the heuristic that produced it

*Measured 2026-09-19 evening.* The warning *"N findings read 'open' but name a commit sha — verify
before trusting the open count"* tested `state == open AND /[0-9a-f]{7,40}/ in status`. It flagged
**29 rows, of which 2 could possibly be stale.** The dominant shape in `FINDINGS.md` is
**provenance**, not a fix claim — *"Filed by the row-1 sweep (`3280f52`)"*, *"Found 2026-09-06
(`3142a91`)"*, *"measured at unit level on `87dfbf4`"* — all of which name the commit the finding
was **written** at, which is exactly what a correctly-open finding looks like.

**Fixed at `91a8ddf`**: the test now requires a fix verb (`fixed|closed|repaired|resolved|landed|
shipped`) attached to the sha, and reports 2. Both survivors (F53, F352) are correct partial-fix
rows, not stale ones. **The durable lesson outlives the fix:** these warnings are heuristics over
prose written by many sessions, the file says *"none of these is conclusive on its own"*, and an
afternoon can be spent verifying a list that was wrong about 27 of its 29 entries. Read the
generator before believing the count.

## A finding's file citation may not resolve from the repository root

*Measured 2026-09-19 evening.* F52's status line cited `agent_actions.py:940`. There is no such path
at the root — the file is `hub/hub/api/v1/agent_actions.py`, and the line number was right. A bare
filename in `FINDINGS.md` is often a shortened citation written by someone who had the file open,
not a path. **`find . -name "<basename>"` before concluding a finding is stale**, and note that
`.agentweave/tasks/*/` holds full copies of the tree, so a naive `find` returns three hits for one
real file.

## Reconstructing an exact-match `old` string fails on `spec-queue/` files too

*Measured 2026-09-19 evening; extends the `openspec/changes/**` entry above.* The same failure hit
`spec-queue/DIRECTION.md`: an `old` string typed from memory, including a line break placed where it
looked right, did not match and the edit asserted out. **The rule is not about `openspec/changes/`
specifically — it is about any prose file in this repo long enough that you are not looking at the
bytes.** `grep -n` the anchor, read the real line, and `assert old in t` before writing. This is the
fourth session to hit it.

## A second adversarial pass on an already-reviewed change still pays

*2026-09-19 evening, extending "A round you wrote yourself is not a check".* The change
`a-loop-staffs-the-agent-it-names` had R1, an adversarial R2 that returned DO NOT APPROVE with 5
blocking findings, and an R3 that applied all of them — **but R1 and R3 were the same session.** A
fresh adversarial pass (R4) returned DO NOT APPROVE with **eight** blocking findings, six of which
were re-verified at the source and all six held. Two of them were prior findings' own shapes
surviving into R3 in a *new place* (R2-4's "a spec promising an outcome the code does not make"
reappeared in a second paragraph; D9's "a requirement cannot say both" was fixed in prose and left
in the scenario list).

**Running tally across the two sibling changes: seven passes, seven defects, no pass yet finding
nothing.** Treat "the review already ran" as satisfied only if the applying round was a *different*
session from the one that wrote what was reviewed.


## 2026-09-20 (evening) — implementing a change, and probing the approver

- **`ruff`, `black` and `mypy` are NOT on PATH in the Bash tool.** `ruff check ...` returns
  `/usr/bin/bash: line 1: ruff: command not found`, and so do the other two. The CI commands in
  `CLAUDE.md` and in every change's quality-gate tasks are written in CI's spelling, which does not
  work in this shell. **Invoke them as `py -3.11 -m ruff` / `py -3.11 -m black` / `py -3.11 -m
  mypy`.** Measured 2026-09-20. This matters beyond convenience: a task that reads
  *"`ruff check src/ hub/ tests/` — clean"* will look like a **failed gate** to an agent that runs
  it literally, and the honest-looking response to a failed gate is to start changing code.

- **Probing `_decide` (`hub/hub/mcp_server.py`) without `HUB_URL` set gives a false `deny`, with a
  misleading reason.** `_judge_word`'s rule 2 trusts a `$HUB_URL` reference only when
  `trusted and base`, where `base` is `os.environ["HUB_URL"]` **in the approver's own process** —
  the Hub sets it for every run, so a bare probe does not reproduce a real run. Unset, a shape the
  Hub actually allows is refused as *"contains a variable, '~' or a command substitution that the
  shell expands when it runs"*, which reads like a real verdict about the command rather than a
  missing variable in the harness. Measured 2026-09-20 by getting it wrong first, then twice more
  by R2 and R3 independently. **Export `HUB_URL` and `AW_WORKSPACE_DIR` before any `_decide`
  probe.** Note `python -c` is unaffected — it names no `$HUB_URL` word, so rule 2 never fires on
  it, which is exactly why `DECISIONS.md` 1d once picked that shape.

- **A `grep -n` guard in a task compares line NUMBERS, not code, and any annotation pass breaks
  it.** A task guarding "the permission posture is unchanged" was written as
  `grep -n "acceptEdits\|permission-prompt-tool" ... byte-identical to master`. Commit `4bd966e`
  added comment blocks and moved all six matches (57→65, 63→71, 71→79, 73→81, 75→83, 254→269) while
  changing **no code at all**. Drop the `-n` and diff the matched lines' *text*, against **the sha
  the change is being implemented on top of** — not against `master`, which on a working branch
  also contains every unrelated commit since the branch point. Caught by R3 before implementation;
  it would otherwise have fired a false alarm and invited a "fix" to code that was correct.

- **Importing anything from the `hub` package in a scratch script opens the operator's live
  database unless `DATABASE_URL` is set FIRST** (open finding **F388**, fix decided a+b+d and not
  yet built). Set it to a throwaway path **before** the import, not after — `hub.config` reads it at
  import time. Every probe script this session did this deliberately; it is cheap and the failure
  mode is writing to `:8000`'s real data.

## 2026-09-20 — an interactive session sharing the tree with a live scheduled window

- **The unattended driver will commit your uncommitted working-tree edits, under its own message.**
  Commit `51b17bd` (*"chore: commit the operator DECIDE session's approval of item 1"*) is the day
  window's iteration sweeping in this session's in-flight edits to
  `openspec/changes/an-archived-agent-holds-nothing-and-is-offered-nowhere/` and
  `spec-queue/APPROVALS.md` while they were still being written. **`git log --format=%an` does not
  help** — the driver runs as the same git user, so its commits and yours are indistinguishable by
  author; only the message's `day(YYYY-MM-DD)` prefix tells them apart. Working with a window live
  in the same tree: commit in small units as you go, and expect a `Read`/`Edit` to report *"the file
  had been modified on disk"* mid-session. Confirmed 2026-09-20 16:0x.

- **To land a merge while a driver is live in the tree, push the ref — never check out `master`.**
  `git push origin <sha>:master` followed by `git fetch origin master:master` performs the
  fast-forward without the working tree ever leaving the branch, so a firing that runs `git status`
  or the test suite mid-merge sees nothing unusual. A `git checkout master` would have swapped the
  tree under a running iteration. Used 2026-09-20 to land 40 commits; `--is-ancestor` first, so the
  push is provably a fast-forward and not a force.

- **A green local `hub/tests/` run is not evidence that CI will pass, and this has cost real days.**
  F292's `sqlite3.OperationalError: database is locked` **does not reproduce on this machine at
  all**. Measured 2026-09-19/20: 16 consecutive red CI runs across 20 hours and 14 pushes, every one
  of them that signature alone, while the full local suite was green throughout (4459 passed at
  `09237f6`). `night-window.md` step 3 now reads CI's conclusion for the inherited sha for exactly
  this reason. **Never report "the tree is green" from a local run without saying which signal you
  checked.**

- **`tests/test_skill_sync.py` fails locally on a clean tree and passes in CI** — two cases
  (`Kimi + OpenCode (project)`, `Codex (user-level)`), over `autonomous-session/scripts/*.ps1`
  present in the source and absent from the mirrors, plus `backlog` absent from Codex. The
  2026-09-20 day log records this as *"a third reason `pytest tests/` is red and therefore bears on
  the merge gate"*. **That inference is wrong and should not be inherited:** CI concluded `success`
  on both `c6fccc5` and `3d8c02e` with those same local failures present, and on every red run the
  only failing job was `hub-test`. It is a local skill-mirror state artifact, not a gate blocker.

- **`backlog_page.py`'s "changes waiting on the operator" counts only the NEWEST `APPROVALS.md`
  dated section.** Writing a new `## <date>` section makes every approval in yesterday's section
  stop counting, so the figure jumps upward the moment you record today's decisions — 1 → 3 on
  2026-09-20. It is not a bug to go fix blindly: for partly-built changes whose remaining groups
  really are unapproved, the higher number is the honest one. But **the figure also drives
  `loops = 2 if awaiting == 0 else (1 if awaiting == 1 else 0)`**, so recording an approval can
  silently tell the next day window to run zero spec loops. Check that line before reading the
  count as good or bad news.

## 2026-09-21 (evening) — reading a change's state, and moving work out of one

- **A change's `tasks.md` banner can be days stale while its `proposal.md` banner is current.**
  `an-unstaffed-review-names-its-holders/tasks.md` opened with *"STOPPED AT REV, 2026-09-14. Do not
  build any task here"* while `proposal.md` said *"RESOLVED 2026-09-19 — the re-derivation is done"*.
  An interactive session read only `tasks.md`, told the operator the change was stale, and the
  operator answered "reject it" on that false premise (voided minutes later, recorded in
  `DECISIONS.md` `### 2026-09-21 evening`). **Before characterising a change's state to the
  operator, read the top of `proposal.md`, `design.md`'s round log, and `APPROVALS.md`'s rows for
  it — not one file's banner.** *(2026-09-21; that banner is now marked superseded, b065713.)*
- **Moving a task group out of a change is not a `tasks.md` edit — its spec delta has to be trimmed
  too.** A group's requirement text is woven into MODIFIED requirements; archiving the change with
  the text still there syncs SHALLs the code does not meet into `openspec/specs/`. `a-loop-staffs`
  §5 → F400 needed a trim of two requirements and three scenarios, each checked against
  `jobs.py:1349-1361` (07c6298). **Check the delta for every scenario the moved tasks were the only
  implementation of.** *(2026-09-21)*
- **A bash-style path in `DATABASE_URL` creates a stray database under `C:\c\Users\...`.**
  `sqlite+aiosqlite:////c/Users/...` resolves on Windows to a directory named `c` at the drive
  root. Use `C:/Users/...`. Found by the day window's D-2. *(2026-09-21)*
- **`GET /api/v1/events` is an SSE stream and blocks forever**; event history is
  `/events/history`. A drive script piped through `tail` hid that hang for 10 minutes (day window
  D-1). *(2026-09-21)*

## 2026-09-21 (late evening)

- **"No spec mentions it" needs a grep of `openspec/changes/`, not only `openspec/specs/`.** Handoff
  0135 told the operator F376 needed a spec from scratch; `a-refused-capability-reaches-the-operator`
  had been F376's approved, partly built change since 09-18. Before saying a finding has no spec:
  `grep -rln F<nnn> openspec/changes --include=*.md | grep -v archive/`. *(2026-09-21)*
- **A Python heredoc that rewrites a tracked file on Windows turns it CRLF.** `open(p,'w')` in text
  mode writes `
`; git then warns "CRLF will be replaced by LF". Open with `newline=''`, or
  `sed -i 's/
$//'` after. *(2026-09-21)*
- **A test command with an unbalanced quote passes the judge for the wrong reason.** `_lex` reads an
  unclosed quote to the end instead of refusing, so `.""."` lexes to `..` while bash will not run it
  at all. Run a sandbox test row's command in the real shell first (F375 R2-3). *(2026-09-21)*
- **Never add tomorrow's `## <date>` section to `APPROVALS.md` before tonight's night window has
  run.** The night reads the newest section **only if its date is the date it armed**
  (`night-window.md` step 2). A `## 2026-09-22` placed above `## 2026-09-21` at 21:30 would have made
  the 22:55 night read no approvals at all, and tonight's whole ORDER would have been dropped
  silently. Caught before commit. An approval for a future night goes in tonight's section as prose
  with **no** `- APPROVED` token at line start, plus a DECISIONS row, and the next DECIDE session
  copies it forward. *(2026-09-21)*

## 2026-09-22

- **An unborn `HEAD` is not "this repository has no commits".** `git checkout --orphan <name>`
  leaves `HEAD` unborn in a repository whose other branches carry commits, so
  `git rev-parse --verify --quiet HEAD` exits 1 while `git worktree add <path> <branch>` still
  succeeds. A guard built on the `HEAD` check therefore refuses work that git would have done, and
  tells the operator to make a first commit they already made (caught by the Opus review of F347,
  same day it shipped). Ask `git rev-list -n 1 --all` for "any commit anywhere", and ask
  `rev-parse --verify <ref>^{commit}` for the ref the call actually needs. *(2026-09-22)*
- **A backgrounded `pytest ... | tail -N` writes nothing until it exits.** The output file stays
  0 bytes for the whole run, which reads exactly like a job that died. Twice today that prompted a
  second full suite to be started alongside the first (~25 min each). Either drop the pipe, or
  treat "0 bytes and the process is alive" as normal and wait for the completion notification.
  *(2026-09-22)*
- **Never use `-x` when measuring the blast radius of a shape change.** Migrating `GET /tasks` to an
  envelope, `pytest -q -x -k ...` reported "1 failed, 623 passed" and stopped — the real number was
  18 failures across 10 files. The first run read as "almost done" and cost a wasted cycle.
  *(2026-09-22)*
- **A Python `bytes` literal cannot hold non-ASCII**, so editing `FINDINGS.md` through
  `b"""..."""` blocks dies with `SyntaxError: bytes can only contain ASCII literal characters` the
  moment the prose has an em dash — which this ledger's prose always does. Write the note to a file
  in the scratchpad and have the script read it, or use `str` + `encoding="utf-8"`. *(2026-09-22)*
- **The "do not write Python source through a Python-in-heredoc replacement" entry above recurred
  today**, in the same shape: a `"\ntasks:"` inside a replacement string reached
  `scripts/drive/d1_0921_g7_mcp_first_turn.py` as a real newline and broke the literal. The rule is
  not "be careful with escapes"; it is **use Edit for code**. *(2026-09-22)*

- **A Linux-only test failure can be reproduced on this machine, in WSL.** `wsl.exe -d Ubuntu`
  exists and has `uv` plus a real 3.11 at `~/.local/bin/python3.11` (3.12 is the system one). A
  throwaway checkout takes about a minute and does not touch `~/projects/agentweave`:
  `git archive --format=tar -o <scratch>/hub.tar HEAD hub constraints-dev.txt pyproject.toml`, then
  in WSL `tar -xf $(wslpath -a <scratch>/hub.tar)`, `uv venv -p 3.11 .venv`,
  `uv pip install -c constraints-dev.txt -e './hub[dev]'`. Used 2026-09-22 to chase F383's
  `database is locked`, which only ever failed on CI (the Windows tree cannot unlink an open
  database file, so the race differs). Quote the inner command carefully: `$i` and `$(...)` inside
  `wsl.exe -- bash -lc '...'` are mangled, so write loops to a file rather than inlining them.
  *(2026-09-22)*
- **`json.load(open(path))` on Windows reads cp1252 and dies on pip's own report.** `pip install
  --dry-run --report <file>` writes UTF-8, and a package description with a non-Latin-1 byte raises
  `UnicodeDecodeError: 'charmap' codec can't decode byte 0x90`. Pass `encoding='utf-8'`. Piping
  `--report -` does not help either: pip's progress lines land on stdout with the JSON. *(2026-09-22)*

- **A local lint pass over `src/ hub/ tests/` is not CI's lint.** CI's ubuntu-3.11 job also runs
  `ruff check scripts/ --select E9,F63,F7,F82,F401,F841`, and an unused variable in a new
  `scripts/drive/` harness failed three pushes in a row (`229a708`, `24f3655`, `a4d0976`) while
  everything local was green. Run both ruff lines from CLAUDE.md's "Code quality" block before
  pushing anything that adds a drive script. *(2026-09-22)*
- **`python - <<EOF ... assert ...; EOF; next-command` does not stop on the assert.** The `;` runs
  the next command anyway: `openspec archive -y` archived a change while the script meant to tick
  its last task and set its finding's Status had died on an assertion. Chain dependent steps with
  `&&`, or run them as separate calls. *(2026-09-22)*
- **A finding's `**Status:**` line can appear verbatim in other entries** (quoted in addenda). F376's
  appeared 3 times, so `s.count(old) == 1` failed. Anchor on the `## Fnnn` heading and edit the
  line after it. *(2026-09-22)*

- **`await task` on an already-finished task returns without yielding to the event loop.** A
  `while some_set: for t in list(some_set): await t` loop spins forever when a finished task is
  still in the set because its `set.discard` done-callback is queued behind the waiter. That was F394's
  six-hour CI hangs (fixed `f9e6dee`, shared helper `hub/tests/_background_runs.py`). **Tell a spin from
  a wait by the thread-dump shape:** a waiting coroutine leaves the main thread in the selector with no
  test frames; a spinning one shows `_run_once -> handle._run -> <test frame> -> await task`. Use
  `asyncio.gather` and remove what you awaited from the set yourself. *(2026-09-22)*
- **The hub suite fakes `project_workspace.resolve_project_workspace` in every test** (autouse
  `_default_project_workspace` in `hub/tests/conftest.py`). No test sees what the real resolver does to
  the session: F349's per-call `UPDATE projects SET last_seen_at` went unseen for weeks. Restore the
  real one with the `bind_project_workspace` fixture. *(2026-09-22)*
- **`pytest-randomly` is not installed for `py -3.11`, and CI has never used it.** Flake rates in
  FINDINGS measured "under random ordering" (F314's 1-in-8) came from an environment this machine no
  longer has; the same tests run in a fixed order today. To re-measure without randomising anyone else's
  runs (tonight's windows included): `py -3.11 -m pip install --no-deps --target <scratch>/rnd
  pytest-randomly`, then set `PYTHONPATH=<scratch>/rnd` for your runs only. **`-q` hides the
  `Using --randomly-seed=` line**, so drop `-q` if you need the seed. *(2026-09-22)*
- **Run black *after* writing a new file, not before.** `black` over the tree, followed by creating
  a test file, left that file unformatted and turned CI red (`bab861a`). Run CLAUDE.md's full lint
  block as the last step before each push. *(2026-09-22)*
- **`pathlib.Path.write_text` on Windows writes CRLF** into files this checkout keeps as LF in the
  working tree. Git normalises it on add, so it is only noise ("CRLF will be replaced by LF"), but
  edit scripts should use `read_bytes`/`write_bytes` and keep the file's own newline. *(2026-09-22)*
- **A finding whose cited call no longer exists is often already fixed under another finding's
  number.** F279's failing `db.refresh` was deleted by F287's repair; F314's lock error was cured by
  F383's. Check `git log -S'<cited snippet>'` before investigating. A sweep of 90 open B findings found
  only 3 more like that, so the ledger is mostly accurate. *(2026-09-22)*

- **A new hub test that creates an agent passes locally and fails on CI** because this machine has
  `claude` on PATH and CI's runners do not: `POST /agents` answers 409 `Runner CLI 'claude' was not
  found in PATH.` (F117's tests, red on `6c96d75`/`809fa14`/`fea83d8`; fixed by patching
  `hub.launchability.shutil.which` as the sibling tests do). Before pushing a new test, run it with
  `claude`'s dir stripped: `PATH=$(echo "$PATH" | tr ':' '
' | grep -vxF "$(dirname "$(which claude)")" | paste -sd:) py -3.11 -m pytest ...`. *(2026-09-22)*

- **`gh run list --commit <sha>` needs the full 40-character sha.** With a short one it matches
  nothing, the next `gh run watch` gets an empty id, and a background wait fails with "run or job
  ID required". Take the run id from `gh run list --json databaseId,headSha` filtered on
  `headSha|startswith(...)`. *(2026-09-22)*
- **Do not write Python source through a Python-in-heredoc string replacement.** Escapes such as
  `"
"` inside the replacement text reached the file as real newlines, which broke four string
  literals in `scripts/rounds_page.py`. Use the Write/Edit tools for code, and keep the heredoc
  scripts for data files such as the ledger. *(2026-09-22)*
- **F167 has no `## F167 ` heading in `FINDINGS.md`.** Its text sits under F154's write-up (`### F167`)
  and under a `## F167's bound is now measured` section, so any grep for `^## F167 ` misses it.
  Round 0 of `spec-queue/ROUNDS.md` gives it a heading. *(2026-09-22)*
- **`backlog_page.classify` reads only a Status line's first words, and one word is enough to close an entry.** `retired` anywhere in the first 80 characters makes it `retired`, and so does `not a defect` or `does not reproduce`. An open entry annotated "F399 is a duplicate, retired into this entry" read as closed, and the backlog count dropped by one it should not have (F234, fixed within minutes). When annotating an **open** entry, keep those words out of the first 80 characters, and check the regenerated page's "no longer open" list against what you actually closed. *(2026-09-22)*
- **A change under `scripts/drive/` can break the CLI suite.** `tests/test_drive_key_guard.py` imports `scripts/drive/aw.py` and calls `api()`. Making `AW_HUB` required (`40e9efa`) turned all six CLI test jobs red, while only `hub/tests/` had been run locally. After touching `aw.py` or any drive helper, run `py -3.11 -m pytest tests/` too, with `AW_HUB`/`AW_KEY` unset (`env -u AW_HUB -u AW_KEY ...`), since CI has neither. *(2026-09-22)*
- **Mapping a stalled pytest `-q` log to a test: number the list, do not eyeball a `sed -n` range.** N results written means test N finished (pytest writes `.` after the call report and flushes). The hang is in test **N+1**, which is `grep '::' collect.txt | sed -n '<N+1>p'`. Reading the second line of a `sed -n '668,672p'` window as #670 put F382 on the wrong test and closed it wrongly. The Opus review caught it, and F382 was reopened. *(2026-09-22)*

- **`Checkpoint`'s primary key is `sequence`, not `id`, so `db.get(Checkpoint, "ckpt-…")` returns
  None silently.** No error: a walk back through `previous_checkpoint_id` just stopped at the first
  hop and the code read "no predecessor". Use `checkpoints.get_checkpoint_by_id`. Its docstring and
  migration `0088` both say so; the trap is that `db.get` is the natural thing to type and fails
  quietly. Caught only because the legacy-chain test for F130 failed *with* the fix. *(2026-09-22)*
- **A text replacement keyed on an indented line also matches the same line indented deeper.**
  Replacing `'            "from": "sender",\n'` (12 spaces) and then the 16-space form: the
  12-space pattern is a substring of the 16-space line, so the deeper sites got the insertion twice
  (`"run_id"` repeated, caught by ruff F601). Count matches per pattern before and after, or anchor
  on the start of the line. *(2026-09-22)*
- **Some `hub/tests/test_scheduler.py` tests only pass after an earlier test has created the
  schema.** Run alone with `-k`, `test_loop_queue_exhausted_event_names_an_unread_message_to_the_creator`
  (pre-existing) fails with `no such table: runs`; in a batch it passes. To prove a new test there
  fails on the old code, stash the fix and run a batch (`-k "pending or exhausted"`), not the test
  alone. *(2026-09-22)*
- **A full suite started before an edit does not cover it.** Modules are imported at collection, so
  a suite launched for group A and still running when group B's code lands reports on A only, green
  or not. Stashing a product file for a few seconds mid-run is harmless for the same reason. Stop
  it and start one run over the final tree rather than waiting for a result that answers the wrong
  question. *(2026-09-22)*

## 2026-09-23 — interactive work beside a running day window, and in a worktree

- **The day window commits whatever is dirty in the shared checkout.** At its 09:00 firing it found an
  in-progress, uncommitted `hub/hub/model_catalog.py` edit and committed it under its own message
  (`b661766`) without the matching test fixes, so that commit was red on its own. While
  `AgentWeaveDayLoop` is running (every 5 min, ~2 min between iterations), do interactive work in a
  git worktree (`git worktree add .claude/worktrees/<name> -b <branch> origin/<daily branch>`, then
  `EnterWorktree` with `path`) and merge back only between windows, or pause the task for the merge:
  `schtasks /change /tn AgentWeaveDayLoop /disable`, merge, then `/enable`. *(2026-09-23)*
- **From a worktree, `hub` imports from the worktree, but `agentweave` from the main checkout.** The
  editable CLI install points at the main checkout's `src/`, so run CLI tests there as
  `PYTHONPATH=src py -3.11 -m pytest tests/`. `hub.hub` resolves from the cwd and is fine. The
  worktree has no `hub/ui/node_modules`, so `npx vitest` fails to load its config there. *(2026-09-23)*
- **A worktree-isolated session refuses shell commands it cannot prove leave git alone:** heredocs,
  `$(...)`, `sed` with a computed range, `git -C <main>`, piped `powershell`. Write the script to a file
  in the job's tmp and run that, or use the Edit tool. *(2026-09-23)*
- **Stripping `claude` from `PATH` by matching the string "claude" also strips `.claude/...` paths**
  (and left `py` unfindable). Drop only directories that contain a `claude`/`claude.exe`/`claude.cmd`
  executable, and check `command -v claude` is empty afterwards. *(2026-09-23)*
- **Python's `Path.write_text` on Windows writes CRLF.** Git stores LF (`autocrlf`), so commits stay
  clean, but the working copy churns. Use `write_bytes(s.encode())`, or re-checkout the file after
  committing. *(2026-09-23)*
- **Importing `hub` now needs `DATABASE_URL`** (F388, by design): any throwaway script that imports
  `hub.*` must set it, e.g. `DATABASE_URL=sqlite+aiosqlite:///<tmp>/x.db`. *(2026-09-23)*
- **A multi-line `-p` prompt to `claude` via `subprocess` is mangled on Windows** (the `.cmd` shim goes
  through `cmd.exe`; every read came back unparseable). Use `hub.pty_runner.resolve_executable([...])`,
  which unwraps the shim, as the Hub does. *(2026-09-23)*
- **A full Hub suite run beside other process-spawning work gives 12 false failures** in
  `test_pty_runner.py` (11) and `test_lifespan_shutdown.py` (1), `WinptyError: The system cannot find
  the file specified`. Seen twice on 2026-09-23 (the night drive, and a day run beside a live Haiku probe
  and a second pytest). Both files pass alone (32/32). Run the full suite alone. *(2026-09-23)*
- **Codex's model catalog depends on the client version.** `codex debug models` refreshes
  `~/.codex/models_cache.json` for the installed CLI (0.146.0: terra, luna, 5.5);
  `npx -y @openai/codex@<ver> debug models` reads a newer client's catalog without upgrading the
  installed one (0.156.1 added `gpt-6-luna` only, for this account — no `gpt-6-sol`). *(2026-09-23)*
- **`claude --tools ""` keeps the project's `CLAUDE.md`; `--restricted` and `--setting-sources ""` both
  drop it** (measured with a ZEBRA-prefix control on Haiku). For a tool-less call that must still honour
  the project's memory, use `--tools ""` alone. *(2026-09-23)*
- **Check a merge before doing it:** `git merge-tree --write-tree --name-only <a> <b>` lists conflicted
  paths without touching any checkout. And check finding numbers across branches before filing: the
  day window filed F411–F413 while this session filed its own F411/F412 (renumbered F414/F415 in
  `6f5d845`). *(2026-09-23)*

## 2026-09-23 (afternoon) — Round 4 in a worktree, the D-7 gate, and the `:8000` restart

- **In a worktree-isolated session, bash refuses `cd <worktree> && git ...` (a "computed" cd) but
  PowerShell `Set-Location <worktree>; git add ...; git commit -F <file>; git push` works.** Write
  commit messages to a file in the job tmp and pass `-F`. Bash heredocs that merely *mention* git
  (even inside a Python string) are refused too. *(2026-09-23)*
- **The day window's D-7 merge gate starts a new daily branch and deletes `AgentWeaveDayLoop`.** On
  2026-09-23 it fast-forwarded `master` to `4052c33`, created `autonomous/2026-09-24-daily` at
  `6d8eb97`, and switched the shared checkout to it while Round 4 was being built on a worktree
  forked from `autonomous/2026-09-21-daily`. Work forked from the old daily branch must then be
  merged into the *new* one, or the night window runs without it. Check `git branch
  --show-current` in the main checkout before merging back. *(2026-09-23)*
- **Files stored CRLF against `.gitattributes` (`* text=auto eol=lf`) show whole-file churn on the
  first commit that touches them** (`hub/hub/utils.py`, `hub/hub/api/v1/logs.py` did). That is
  git normalising them, and any edit does it; restoring CRLF in the working copy changes nothing
  (`git ls-files --eol` shows `i/lf` after add). Not a mistake to undo. *(2026-09-23)*
- **Restarting `:8000` (only on the operator's say-so), as done 2026-09-23 13:45:** back up first
  (`sqlite3` `.backup` API on `~/.agentweave/hub/data/agentweave.db`, safe while live), then from
  `C:\Users\huida` (not the repo root, whose `hub/` shadows the package) `py -3.11 -m agentweave
  stop`, then `Start-Process C:\Users\huida\Desktop\AgentWeave.lnk` (target `pythonw.exe -m
  agentweave`, cwd `C:\Users\huida`). Verify with `mode=ro` `alembic_version` and
  `curl http://127.0.0.1:8000/health` (`/api/v1/health` is a 404). *(2026-09-23)*
- **A narrow keyword run of the Hub suite is not a substitute for the full one.** Round 4a and 4b
  each passed ~750 keyword-selected tests and were still red: `test_bola.py` and
  `test_hop_budget_bound.py` asserted the old behaviour and matched no keyword. Run the full
  suite (alone) before pushing a behaviour change, not only at the end of the round. *(2026-09-23)*

## 2026-09-23 (evening) — UI-1

- **Editing `hub/ui/src` while a full Hub suite runs changes that run's result.**
  `test_surface_ceilings.py` scans the live UI source (via `scripts/drive/n11_*`) when it reaches
  it, late in the alphabet, so a query hook added mid-run failed the ratchet in a run that was meant
  to test the committed state. Make only non-query edits during a run, or rerun the ratchet after.
  *(2026-09-23)*
- **A Python heredoc that writes `'\n'` into a TS/JS string literal writes a real newline.**
  Tests passed under vitest (esbuild tolerated the multi-line string), while `tsc` and eslint
  rejected them. Use the Edit tool for any replacement that contains a backslash-n. *(2026-09-23)*
- **Changing a response shape the committed bundle reads breaks `:8000` in both directions.** The
  old bundle with new routes, or the new bundle with the old backend, both render wrong screens. A
  round that changes a route the UI reads lands as one merge **plus** a `:8000` restart, and the
  restart is the operator's call. *(2026-09-23)*

## RESOLVED

Kept because "we used to believe this" is worth knowing, and because an entry that quietly
disappears is indistinguishable from one that was forgotten.

- **`npm run lint` does not work at all** *(believed 2026-08-08 → 2026-09-04)*. ESLint 9 needed a
  flat config and the repo had none, so it failed before linting anything; `npx tsc --noEmit` was
  the real check. **RESOLVED: `hub/ui/eslint.config.js` now exists** (verified 2026-09-04). CI
  lints for real again — treat a lint failure as a finding, not as this known breakage.
- **The default `python` on PATH has no pytest** *(believed 2026-08 → 2026-09-04)*. **RESOLVED,
  and replaced by a worse fact:** it now has pytest 9.1.1 and produces phantom failures instead of
  erroring. See the Python section — still use `py -3.11`.
- **`npx openspec …` is required** *(believed 2026-08)*. **RESOLVED:** `openspec` is on PATH
  directly (verified 2026-09-04).

## 2026-09-23 (late evening) — Round 5

- **`pytest … || pytest …` as a "retry" turns a kill into a second full run.** Killing the first
  suite (to re-run on edited code) made the `||` fallback start another full suite, writing to the
  same log with `>`, and it overlapped the intended run for ~20 minutes — two full suites at once,
  and a log whose final summary belonged to the wrong run. Run one suite per command, one log per
  run, and read the task's own output file for the summary. *(2026-09-23)*
- **Python writing files with `Path.write_text` on this machine produces CRLF.** Git normalises it,
  so `git diff` looks small, but the working copy is CRLF until re-written. Use
  `write_bytes(s.encode())` (or `newline=""`). The heredoc `\n`-becomes-a-real-newline trap
  (UI-1 entry above) also still bites in `.py` test files: use Edit for any string holding `\n`.
  *(2026-09-23)*

## 2026-09-24 (night) — bundle rounds R1–R3 by subagents

- **`py -3.11 scripts/rounds_page.py --help` does not print help: it regenerates `ROUNDS.html` and
  every `spec-queue/tracks/B*.html`.** Three round agents ran it to learn the options and rewrote
  the pages as a side effect. Harmless (the pages are derived), but don't run it to "look". The
  only options are `--quiet` and the hidden `--tracks-dir DIR`. *(2026-09-24)*
- **Twelve Opus subagents launched at once took the 5-hour usage window from ~0 to 64% in about
  25 minutes.** Total tokens are the same run serially or in parallel; the problem is the burst
  inside one 5-hour window. An R1 bundle round cost 175k–440k subagent tokens; an R2/R3 with the
  narrow-reading rules cost 130k–280k. Run spec rounds at most one to four at a time. *(2026-09-24)*

## 2026-09-24 (day) — the daily review of the twelve bundles

- **The Artifact tool refuses a `root`/`file_path` outside the working directory**, including the
  job's own `$CLAUDE_JOB_DIR/tmp`. Stage a multi-file artifact under `testbed/scratch/<name>/`
  (gitignored by `testbed/.gitignore`) and publish from there. *(2026-09-24)*
- **R1-R3 rounds repeatedly missed contradicted main-spec SHALLs.** The Opus pre-approval review
  found a needed-but-missing MODIFIED delta in 9 of 14 reviews (B2, B3, B4, B5, B6, B7, B8, B11 and
  the 09-23 F409 change). A round prompt or review prompt must ask explicitly: "grep openspec/specs/
  for every requirement this change makes false; each needs a MODIFIED delta". *(2026-09-24)*
- **Python `write_text` on Windows writes CRLF.** Several fix agents produced CRLF files under
  `openspec/changes/`. Git normalises them on commit (`eol=lf`), so it's harmless, but use
  `write_bytes(...encode())` or `newline="\n"` when a test compares bytes. *(2026-09-24)*
- **Restarting `:8000` (operator's say-so) worked again exactly as the 2026-09-23 entry says**:
  a `mode=ro` check that no run has `status='running'`, then a `.backup` to
  `~/.agentweave/hub/data/agentweave.backup-YYYYMMDD-HHMM.db`, then `py -3.11 -m agentweave stop`
  from `C:\Users\huida`, then `Start-Process C:\Users\huida\Desktop\AgentWeave.lnk`, then
  `/health` 200 and `alembic_version`. *(2026-09-24)*

## 2026-09-24 (afternoon) — security REVISING rounds, rounds page

- **A safety classifier stopped an Opus subagent partway** when its brief asked it to *brainstorm
  ways to escape* the shell judge (a list of evasion techniques: `-EncodedCommand`, `eval`, IFS
  tricks…). It had only read code; nothing was lost. The replacement brief, framed as a design-vs-code
  verification (does each step fire, do the listed cases get refused, what does a raise return),
  ran to completion and still found seven defects. Frame shell-judge rounds that way; leave the
  open-ended attack to the pre-approval review, which ran fine. *(2026-09-24)*
- **Republishing an existing Artifact is refused until this session has read the live page AND
  every published file it will overwrite.** `action: read` with `paths: [...]` into the default
  scratchpad works; the same read with `out_dir` inside the repo was denied by the auto-mode
  classifier. Compare the saved copies with `git show <prev>:<file>` before republishing.
  *(2026-09-24)*
- **A bash heredoc feeding `py -3.11 -` a script full of backticks and quotes failed with
  "unexpected EOF while looking for matching `''"**, writing nothing. Write such scripts to
  `$CLAUDE_JOB_DIR/tmp/*.py` with the Write tool and run the file. *(2026-09-24)*
- **`git push` got a transient GitHub `Internal Server Error`**; an immediate retry succeeded.
  *(2026-09-24)*
- **RESOLVED 2026-09-24:** `scripts/backlog_page.py` `classify` read a `**Status:** closed
  YYYY-MM-DD …` line as `other`, so `ROUNDS.html` counted operator-closed findings (F42, F65,
  F276, F281) as open. It now returns `closed`, and the rounds page counts `closed` as done
  (`b7d976a`).

## 2026-09-24 (evening) — B4 R6–R8, Round 6 in parallel worktrees

- **A test run from an agent worktree's root imports the MAIN checkout**, because the editable
  installs point there. Green counts from a worktree prove nothing unless the run is made from the
  worktree's `hub/` (for Hub tests) or with `PYTHONPATH` set to `<worktree>/hub;<worktree>/src`
  **in Windows form** (`C:/Users/...`; a Git Bash `/c/...` path is mangled into `C:\c\...`). The
  authoritative check is the full suite in the main checkout after merging. *(2026-09-24)*
- **Python `Path.write_text` on Windows writes CRLF**, and git then warns "CRLF will be replaced by
  LF". The commits stay LF (no churn), but to keep the working copy's endings, read and write bytes
  and preserve `\r\n` if the file had it. *(2026-09-24)*
- **Editing anything under `.claude/skills/` fails `tests/test_skill_sync.py`** (two mirrors stale)
  until `py -3.11 scripts/sync_skills.py` is run. The mirrors are gitignored; nothing to commit.
  The autonomous skills are repo-tracked at `.claude/skills/`, not user-level. *(2026-09-24)*
- **`claude --tools ""` does not remove the account's claude.ai connector tools**
  (`mcp__claude_ai_Claude_Docs__*`); `--strict-mcp-config` (no `--mcp-config`) does, and `CLAUDE.md` is
  still read. Asking the model to *list* its tools is not evidence: with no tools it wrote imitation
  tool calls as text. Measure by asking it to use a tool and reading `permission_denials`/`num_turns`
  in the JSON envelope. *(2026-09-24, claude 2.1.280)*
- **The night window shares this checkout and continues `autonomous/<date>-daily` whenever that
  branch is merged into master** (it checks out the existing branch, not master). Once interactive
  work lands on master after a merge, fast-forward the cycle branch to master before 22:55
  (`git branch -f autonomous/<date>-daily master` + push, only when it is an ancestor), or the window
  builds on stale code and the next merge is no longer a fast-forward. *(2026-09-24)*
- **RESOLVED 2026-09-24:** `arm-cycle.ps1`'s dirty-tree refusal threw `ParameterBindingException`
  (`-Value @(..) + @(..)` unparenthesised) instead of logging and exiting 3; parenthesised in `90be828`.

- **2026-09-25 — stripping `claude` from PATH in Git Bash with `tr ':' '\n' | grep -v | paste -sd:`
  breaks winpty spawns**: 12 `test_pty_runner.py`/`test_lifespan_shutdown.py` tests fail with
  `WinptyError: The system cannot find the file specified`, and pass 32/32 with the normal PATH.
  Run those two files separately with the normal PATH (or strip only the npm entry some other way)
  when reproducing CI's no-`claude` suite.

- **2026-09-25 — a real agent turn cannot be held open with `Start-Sleep`**: Claude Code itself
  refuses a standalone `Start-Sleep 90` ("Blocked: standalone Start-Sleep … use Monitor"), so the
  run ends in ~12 s and a "kill the Hub mid-run" drive kills nothing. Hold a turn open with
  `py -3.11 -c "import time\nfor i in range(120): time.sleep(1)"` under `permission_mode:
  workspace`, and confirm the run is `running` and its tool call recorded before killing.
- **2026-09-25 — the `e2e-loop` skill's `e2e.py` harness does not exist** in
  `~/.claude/skills/e2e-loop/` although SKILL.md documents it. Use `scripts/drive/aw.py`
  (`AW_HUB`, `AW_KEY`, `AW_PROJECT`; paths relative to `/api/v1`). A fresh profile's key comes from
  `GET /api/v1/setup/token` (loopback only); fresh profiles write no `bootstrap-key.txt`.
  **Resolved 2026-10-15:** `e2e.py` exists in both `.claude/skills/e2e-loop/` (tracked source)
  and `~/.claude/skills/e2e-loop/`, and was driven end to end on :8031/:8032 that day. The key
  sentence still holds.
- **2026-09-25 — `scripts/backlog_page.py` reads only a line starting `**Status:**`** (the first
  in the section). A dated form like `**Status (2026-09-25): fixed**` is invisible to it and the
  finding stays counted open. Put the new state on a `**Status:**` line and relabel older ones.
- **2026-09-25 — the auto-mode classifier refuses** `git push --force-with-lease` and
  `git push origin --delete` of a branch git counts as unmerged (even when its work reached master
  under other shas) until the operator says so in plain words. Deleting merged branches with
  `git branch -d` / `push --delete` is allowed.
- **2026-09-25 — waiting on CI with `gh run list -L 1`** can match the previous push's completed
  run while the new one is still queued. Select the run by `headSha` of the commit you pushed.
- **2026-09-25 — sweep agents' personal-skill reach (F454)**: a Hub-launched Haiku agent can
  invoke skills from `~/.claude/skills` (it ran `e2e-loop` unprompted from a vague loop purpose).
  Never leave a scratch loop enabled on a drive Hub; archive it the moment its row is done.
- **2026-09-25 — a SAVEPOINT before any write commits on release (pysqlite/aiosqlite)**: with
  SQLAlchemy 2.0.50 + aiosqlite 0.22.1, `session.begin_nested()` issued before the transaction has
  written becomes the outermost transaction, and releasing it commits. It nests only after a flush
  has written something. Rolling a savepoint back also expires every ORM object touched inside it
  (bulk `UPDATE`s included), and reading one afterwards raises `MissingGreenlet`. Carry plain values
  out of a savepoint, never rows. Measured by R2 of `a-document-says-how-it-will-be-built-and-approval-starts-it`.
- **2026-09-27 — a scripted splice anchored on a comment can match the wrong function**: the
  `# F204/F210: every field of the body is optional…` comment appears three times in
  `hub/hub/api/v1/spec.py`; a replace from its first match to the next route deleted ~1,000 lines.
  Anchor on the function's `async def name(` and search forward from there, then check
  `git diff --stat` before going on. Recovery that worked: rebuild the file from `git show HEAD:<path>`
  and re-apply the edits in one script.
- **2026-09-27 — a long python heredoc through the Bash tool can fail to parse** ("unexpected EOF
  while looking for matching `'`") when the script body holds mixed quotes. Write the script to a
  scratchpad file with the Write tool and run `py -3.11 <file>`.
- **2026-09-27 — patching `hub.db.models._now` does not freeze `created_at`**: a column's
  `default=_now` captured the function when the model class was defined. To make a tie, write the
  timestamps into the rows directly. And on an exact tie, SQLite's `ORDER BY created_at DESC`
  happened to return the later-inserted row first, so a mutation dropping a `rowid` tie-break is
  not catchable by a test.
- **2026-09-27 — subagents sharing one working tree must not `git stash`**: two parallel agents
  each ran `git stash` / `stash pop` for fail-before evidence while other agents' uncommitted edits
  were in the tree (it came back intact, by luck). Tell parallel agents to mutate through a scratch
  copy of the file, never stash or `git checkout --` in a shared tree.
- **2026-09-28 — `git mv <dir> <archive-dir>` then `git add <old-dir>` fails the whole `&&` chain**
  with `fatal: pathspec '<old-dir>' did not match any files`: the move already staged the removal
  (same family as the 2026-09-09 `git rm --cached` entry). After a `git mv`, stage only the new path
  and the other edited files; the chain's later `commit` and `push` never ran, and only a `git log`
  afterwards showed the archive commit was missing.
- **2026-09-28 — the auto-mode classifier can return "no verdict (error)" for every Bash and
  PowerShell call for several minutes**, a transient server-side failure, not a denial. Read, Glob
  and Grep still work: git refs can be read straight from `.git/refs/heads/<branch>`,
  `.git/refs/remotes/origin/<branch>` and `.git/packed-refs`. Retrying later worked; do not burn the
  10-in-a-row budget retrying the same call back to back.
- **2026-09-29 — the `ai-digest` routine deletes untracked files a concurrent session creates in
  this repo.** Its post-run guardrail (`~/.claude/routines/ai-digest/run.sh:130-138`) compares
  `git status --porcelain` before and after its run and `rm -f`s every new `??` path, assuming it
  made them. It removed an interactive session's new drive script mid-work. `agentweave-research`
  has the same check but skips deletion on an `autonomous/*` branch; `ai-digest` does not. Until it
  is guarded: when a scheduled routine runs (both fire at login and on schedule), stage a new file
  right away (`git add -N` is enough to make it tracked), or re-check that it still exists before
  committing.
- **2026-09-29 — a test that calls a route which schedules a turn for an agent with a bound
  `claude` runner starts a real `claude` process** wherever `claude` is on PATH, and can pass
  locally for that reason alone (it failed with `claude` off PATH, as in CI). Make
  `hub.turn_scheduler.schedule_agent` inert around such calls, and record `PtySession.spawn` to
  check. Strip `claude` from PATH by removing every directory that holds `claude`/`claude.exe`/
  `claude.cmd` and confirm with `which claude`; a substring grep of PATH misses `AppData/Roaming/npm`.

## 2026-09-30 (handoff 0157, Copilot-over-ACP build)

- **Python edits sent through a Bash heredoc lose backslashes.** A `py -3.11 - <<'PYEOF'` script whose string literals hold `\` or `\n` came out altered or matched nothing, several times (`e71`, `fixdecide`, the `run_turn` traversal). Write the edit script to the scratchpad with the Write tool and run it from there, or use the Edit tool. Confirmed 2026-09-30.
- **The Write tool will overwrite a tracked file you believed was new.** `hub/tests/test_mcp_server_stdio_surface.py` already existed and was replaced whole; recovered with `git checkout --`. Check `git ls-files <path>` before writing a "new" test file. 2026-09-30.
- **Spawning the Hub's `mcp_server.py` with `stderr=PIPE` and never reading it hangs** once the server logs (e.g. on `server/discover`). Use `stderr=DEVNULL` in tests. 2026-09-30.
- **On POSIX, `pty_runner.terminate_process_tree` kills the child's process group.** A child made by `asyncio.create_subprocess_exec` without `start_new_session=True` shares the caller's group, so the kill takes down the caller (the test runner, or the Hub). `copilot_acp.ACPProcess` and the Copilot probe now set it; any new tree-killed spawn must too. Found only by running the tests on Linux. 2026-09-30.
- **Windows path literals in tests are relative names on Linux** (`C:\work`, `..\..\x`), so refusal tests pass on Windows and fail in CI's ubuntu `hub-test`. Run touched tests on Linux before pushing: WSL Ubuntu has a venv at `~/awvenv` (made 2026-09-30 from this checkout with `-c constraints-dev.txt -e ./hub` and `-e ".[dev]"` from `hub/`): `wsl.exe -d Ubuntu -- bash -lc "cd /mnt/c/Users/huida/Documents/projects/AgentWeave/hub && ~/awvenv/bin/python -m pytest tests/<file> -q -p no:cacheprovider"`. Run `wsl.exe --shutdown` afterwards: the running VM slowed the local suite badly.
- **The local full Hub suite took ~100 min today, CI's `hub-test` 18 min** (5,442 tests), with WSL and a drive Hub running beside it. Use CI's run as the full-suite count when the machine is busy. 2026-09-30.
- **Copilot CLI 1.0.88 facts measured in the group 11 drive:** its first launch writes a JSONC `config.json` (a `//` header) and an empty `installed-plugins/` into `COPILOT_HOME`; its `apply_patch` tool call carries `locations: null` with the patch text as `rawInput`; no `session.mcp_servers_loaded` arrives before a prompt; `send_message` from a Copilot agent told "send me a message" goes to itself (F468). 2026-09-30.

- **2026-09-30 — archiving an openspec change moves its `evidence/`, and a full-path grep misses
  code that builds the path in segments.** `bdc8447` archived `a-copilot-agent-runs-over-acp`
  after `grep "openspec/changes/<name>"` found only a comment; `tests/test_model_catalog_drift.py`
  and `hub/tests/test_copilot_acp_mapper.py` built it as `/ "changes" / "<name>" / "evidence"` and
  broke CI (fixed `6c0adea`). Before archiving, grep the **bare change name** outside `openspec/`,
  then run `tests/` as well as `hub/tests/`.
- **2026-09-30 — a Hub must never be started on a copy of `:8000`'s database.** The scheduler would
  fire the operator's real enabled jobs and loops against their real project directories. To test
  a migration on real data, copy with the SQLite backup API from a `mode=ro` connection and run
  `alembic upgrade` alone (config at `hub/hub/alembic.ini`), then delete the copy.
- **2026-09-30 — Claude Code reaps background shells under memory pressure.** A full
  `pytest hub/tests/ -n 8` run in the background was killed ("system is running low on memory")
  while the operator had a game open (`Marvel-Win64-Shipping`, ~11.7 GB of 31.8 GB). The notice says
  not to restart it unasked. Check free memory first (`Get-CimInstance Win32_OperatingSystem`), and
  use **CI's `hub-test` count** for a push instead of a local full run: every push to master runs
  it (~16 min, no `claude` on PATH), and `gh api repos/gutohuida/AgentWeave/actions/jobs/<id>/logs`
  gives the `N passed` line. `gh run view` needs an explicit run id when not interactive.
- **2026-09-30 — the local full Hub suite with `-n 8` takes 5-13 min on this machine when it is
  quiet** (5,4xx tests, `claude` stripped from PATH in PowerShell by dropping only directories that
  hold a `claude` executable). Run vitest *alone*, not beside it: the `dependencyBoard*.test.tsx`
  files fail 1-5 tests under load and pass 36/36 alone.
- **2026-09-30 — Bash tool: a command holding two quoted heredocs, one delimited `EOF`, failed to
  parse** ("unexpected EOF while looking for matching `'`") with Python bodies containing quotes.
  Distinct delimiters (`PYEOF`, `TSEOF`) worked; for long edits, writing the script to the session
  scratchpad and running it is the reliable form.
- **2026-09-30 — a check you run with `;` before `git commit` does not gate the commit.** A
  task-evidence failure scrolled by and the commit went through (`536b6d8`, CI red until
  `6ed8c28`). Chain the gate with `&&`.
- **2026-10-01 — on `proj-d85a82bf4216` a `hub_client: "cli"` Claude run is not tool-less.** The
  operator's `~/.claude.json` registers `agentweave` -> `agentweave-mcp` at local scope for the repo
  root, and agent worktrees (`.agentweave/worktrees/<name>/`) sit inside it, so Claude loads that
  server; it reads the run's `AW_RUN_TOKEN` and sets `Run.mcp_adapter_online_at` though the Hub injected
  nothing. Measure MCP-less behaviour on a project outside this repo (F301 addendum).
  `testbed/scratch/` is inside the repo root too, so it inherits the same server; use `%TEMP%`.
- **2026-10-01 — `Git\usr\bin\bash.exe` launched bare from Python does not translate the Windows
  `PATH`** (a command on it exits 127). Use `Git\bin\bash.exe`, the wrapper, which sets it up.
- **2026-10-01 — `POST /session/sync` takes `{"data": {...}}` and replaces both the stored session
  data and the roster** (any agent row missing from `data.agents` is deleted). `GET /agents` omits archived
  agents, which the sync still deletes if unnamed, so build the payload from `project_sessions.data` plus every `agents`
  row name read `mode=ro` (`scripts/drive/d1001_adapter_claude_unchanged.py`, `roster_sync`).
- **2026-10-01 — `/tmp` is two different directories here.** Git Bash's `/tmp` is
  `%LOCALAPPDATA%\Temp`; Python's `Path("/tmp/x")` on Windows is `C:\tmp\x`. A backup written by
  one and restored by the other copied a **stale** file from an older session over
  `hub/hub/launchability.py` (caught on the next read, restored from `C:\tmp`). Back up and restore
  in the same tool, with a path under the repo or the session scratchpad.
- **2026-10-01 — Python `write_text` on Windows writes CRLF.** It turns `\n` into `\r\n` unless
  given `newline=""`, and this repo is LF (`eol=lf`). Use `read_bytes`/`write_bytes` or the Edit
  tool, and normalise anything a script touched before committing.
- **2026-10-02 — `tests/test_openspec_task_evidence.py` rejects any `<1-9…> failed` / `errors` anywhere
  in a ticked task block that runs a whole suite**, even history ("before the fix, 4 of 6211 failed")
  or another tool's count ("vitest: 1832 passed, 1 failed"). Write prior failures in words, and give
  the final count as `N passed, M skipped, 0 failed at <sha>`. CI's `hub-test` count on the tip is an
  acceptable source. It lives in the CLI suite (`tests/`), so a tick-only commit turns all six CLI
  matrix jobs red while hub-test/ui-test pass.
- **2026-10-02 — `hub/tests/test_surface_ceilings.py` (n11 ratchet, ceiling 97) fails for any new UI
  `useQuery` hook call that does not bind *and use* `error`/`isError`.** Handle the error on screen;
  do not raise the ceiling. It is not caught by any targeted test run, only by the full Hub suite.
- **2026-10-02 — adding a field to `AccountingSample` (`hub/hub/runner_events.py`) breaks
  `hub/tests/test_runner_adapters_events.py`'s golden file** (`fixtures/runner_adapters/
  stream_events_golden.json`): `dataclasses.asdict` puts every field in. Add the field there as
  `null`. The night window missed this for 29 pushes because it only ran "related" test files.
- **2026-10-02 — seeding a `Run` row for an agent without `status=` makes the agent look busy**, so a
  following `POST /agent/trigger` only queues and `db.get(Run, run_id)` is None. Seed
  `status="completed"`.
- **2026-10-02 — vitest `instructionsUnreadEditor.test.tsx` ("still loads, edits, saves and confirms on
  the success path") failed once under the full run and passed 8/8 three times alone.** Load-dependent
  intermittent; not caused by the credits change.
- **2026-10-02 (work PC) — no `py` launcher.** Make a venv with `uv venv -p 3.11` outside the repo and install
  through it. The corporate TLS proxy breaks uv's downloads unless `UV_NATIVE_TLS=1` is set.
- **2026-10-02 (work PC) — `reg.exe` is blocked by policy.** Read the registry with `Get-ItemProperty HKLM:\...`.
- **2026-10-02 (work PC) — the agent's `view` tool is refused by an erroring repo hook.** Read files with
  `Get-Content`; grep still works.
- **2026-10-02 (work PC) — `ConvertFrom-Json` fails on Copilot's cache and `config.json`**: they are JSONC.
  Strip `//` lines first, or parse in Python.
- **2026-10-02 (work PC) — a Copilot runner reads "not signed in" right after `copilot login`** (F483). The
  token is in the Credential Manager; the account pointer (`lastLoggedInUser`, `loggedInUsers`) is in
  `~/.copilot/config.json`, which the Hub's `COPILOT_HOME`s lack. Workaround until fixed: copy those two keys
  into `~/.agentweave/hub/copilot-home/worker/config.json` and into each Copilot agent's home under
  `copilot-home/projects/<pid>/<agent>/config.json` before its first run. **Fixed 2026-10-02 at home** (`sync_account_pointer`,
  `hub/hub/copilot_home.py`): the Hub now copies them itself; the workaround is no longer needed.
- **2026-10-02 (home) — an empty Copilot home still signs in here, through the GitHub CLI.** With no account
  pointer in `COPILOT_HOME`, Copilot falls back to `gh`'s keyring token, and this machine's `gh` is signed in.
  So a Copilot auth bug never reproduces at home as-is: hide `gh` (point `GH_CONFIG_DIR` at an empty dir and
  drop `C:\Program Files\GitHub CLI` from `PATH`) to see what a machine without `gh` sees.
- **2026-10-02 (work PC) — MCP is not blocked for the Hub-launched Copilot** despite the expectation that
  policy blocks it; a run connected and called `agentweave-create_task` over MCP. To exercise `aw-tool` there,
  force it with `--disable-mcp-server agentweave` on the runner.
- **2026-10-03 (home) — a heredoc passed through the Bash tool loses a backslash pair.** A Python
  literal written as two backslashes inside `<<'EOF'` arrived as one, twice running (`unicodeescape`
  SyntaxError on `".claude\loops\..."`, and an `assert` anchor that never matched). Write any script
  containing Windows paths or backslash escapes with the Write tool into the scratchpad, use `r'...'`
  literals, and run it with `py -3.11 <file>`.
- **2026-10-03 (home) — `ruff`/`black` are not on Git Bash's PATH; `ruff: command not found`.** Use
  `py -3.11 -m ruff` and `py -3.11 -m black`. CI runs plain `black --check` (no `--target-version`), and a
  file can pass one variant and fail the other: check both, as 63e44eb learned.
- **2026-10-03 (home) — a mutation check that changes a script's parameter list proves nothing.** Restoring
  `run-iteration.ps1` from HEAD made all 27 driver tests fail, because the tests pass `-GhExecutable`, which
  the old script rejects. Add only the new parameter to the old copy, so that exactly the new tests fail
  (5 of 27 did).
- **2026-10-04 (home) — running a downloaded Copilot binary installs it.** `copilot.exe --version` on
  an `npm pack`-extracted `@github/copilot-win32-x64` prerelease registered it in
  `%LOCALAPPDATA%\copilot\pkg\win32-x64\<ver>`, and the global `copilot` then ran it. The Hubs launch
  with `--no-auto-update`, which pins the newest *stable* version (1.0.91 here), so they were unaffected.
  To read a version's code without installing it, read `pkg\win32-x64\<ver>\app.js`; never run the exe.
- **2026-10-04 (home) — Copilot subagent dispatch over ACP works only when spelled exactly.** The
  `task` tool needs the built-in's lowercase id (`explore`, `code-review`; `Explore` fails with "Unknown
  agent_type"), and on the Free plan a model the plan offers (`claude-haiku-4.5`). Without one, it fails
  with `Model 'sonnet' is not available`. The `custom_agent_prompt` host-effect error is upstream bug
  github/copilot-cli#5030 (custom agents under ACP, 1.0.89+), not something more prompting fixes.
- **2026-10-04 (home) — Python `write_text` on this machine writes CRLF.** With `core.autocrlf=true`,
  the commit is normalized and correct. But stripping the CR in the working copy afterwards leaves the
  file "modified" with an empty diff. Write with `newline="\n"` or `write_bytes`, or restore the file
  with `git checkout -- <file>` once it is committed.
- **2026-10-04 (home) — forcing `_DRIVE_LETTERS = False` on Windows does not give a POSIX reading of a
  backslash word.** `os.path` is still `ntpath`, which reads a leading `\` as a root, so
  `cp n '\~/x'` measures "outside" for the wrong reason. A `posix_only` shell-judge row cannot be
  measured or mutation-checked on this machine (no WSL either); its evidence is the Linux `hub-test` CI
  job, grepped from `gh run view --job <id> --log`.
- **2026-10-04 (home) — the full Hub suite runs in 11–15 minutes with `-n 8`.** `pytest-xdist` 3.8 is
  installed (20 cores). Serial, with other pytest runs alongside, it projected past three hours. CI ran
  it serially until 2026-10-07 (`741f44e`: now `-n auto --dist loadfile`); any failure seen only under `-n`
  needs a serial re-run before it counts -- and then a test fix, not a dropped `-n`.
- **2026-10-04 (home) — measuring which tests a change moved: run the base's tests against the tip's
  code.** `git worktree add --detach <short path> <base>`, then `git checkout master -- hub/hub` inside
  it, and run `py -3.11 -m pytest tests/` from its `hub/` (`-m` puts the cwd first, so `import hub`
  resolves to the worktree; confirm with `hub.__file__`). The same `git worktree add` into the long
  scratchpad path failed with its stderr suppressed; a short path (`C:\Users\huida\awbase`) worked.
  Remove it with `git worktree remove --force`.
- **2026-10-04 (home) — `grep -rn` from the repo root times out (>120 s).** The `.agentweave/` worktrees
  and `node_modules` trees are huge. Use the Grep tool with a `glob` limited to `{hub/tests,openspec,
  scripts,spec-queue}/**`, or name the directories.
- **2026-10-04 (home) — `gh run list --commit` needs the full sha.** A short sha returns nothing,
  silently. Use `$(git rev-parse <sha>)`.
- **2026-10-04 (home) — `sleep` does not wait in a Bash-tool command, even backgrounded.** A
  `for … sleep 60` CI poll ran all 40 iterations in about a minute. A Monitor whose loop waited with
  `ping -n 61 127.0.0.1` delivered no event in 30 minutes. What worked: a `run_in_background` Bash
  call with `until <condition>; do timeout 30 tail -f /dev/null; done`, or simply
  `gh run list` once the runs are known to be done.
- **2026-10-04 (home) — `tests/test_openspec_task_evidence.py` turns all six CLI CI jobs red when a
  suite task is ticked without its count.** It fired twice this session: slice 5 task 2.7 (count only
  in a separate evidence block) and F488 task 3.2 (whose block also quoted an earlier run with
  "2 failed"; it went green once the change was archived). After ticking any "full suite" task,
  run `py -3.11 -m pytest tests/test_openspec_task_evidence.py -q` before pushing, and write
  "<N> passed, <M> skipped at <sha>" on the task itself.
- **2026-10-04 (home) — an agent declared through `session/sync` does not store
  `copilot_review_agents`**, and `PATCH /agents/<name>` then answers 409 "Agent name '<x>' is reserved
  for a configured agent". Route tests that need a stored agent config use the `add_agent` fixture
  (as `test_review_turn_copilot_agents.py` does), then `bind_runner`.
- **2026-10-04 (home) — `testbed/` is gitignored**, so drive scripts there cannot be committed;
  record their names and outcomes in the task's evidence instead.
- **2026-10-04 (home) — printing a non-cp1252 character (`→`) from a Python script to this console
  raises `UnicodeEncodeError`** mid-run (a drive script died after its first POST). Start any
  script that prints product text with `sys.stdout.reconfigure(encoding="utf-8")`.
- **2026-10-04 (home) — several hub sources are CRLF on disk** (`hub/hub/copilot_home.py`,
  `agent_trigger.py`, `agents.py`): a `str.replace` anchor written with `\n` silently misses. In
  patch and mutation scripts, normalise `\r\n` → `\n`, edit, and write back in the file's own
  convention.
- **2026-10-05 (home) — a failed night arm leaves no reason anywhere.** `arm-cycle.ps1`'s `Say` writes to the
  console only, and Task Scheduler keeps just the exit code (`AgentWeaveArmNight` LastTaskResult 1 on 10-04
  22:55; STATE written and committed, `AgentWeaveNightLoop` never registered). Only its dirty-tree refusal
  reaches `driver-night.log`. Likely cause that night (inferred from timestamps): an interactive session
  committing at 22:55:03 and 22:55:12, so `install-driver.ps1:174` saw a dirty tree. Keep interactive
  sessions from committing around 22:55, and check `Get-ScheduledTaskInfo AgentWeaveArmNight` when a night
  log is only its header.
- **2026-10-05 (home) — `git worktree add <old sha>` fails on this machine: "Filename too long"** (the
  `openspec/changes/archive/...` paths). For a before/after comparison of one file, swap the file in with
  `git show <sha>:<path> > <path>`, run, then `git checkout -- <path>`.
- **2026-10-05 (home) — the session's auto-mode classifier refuses two drive moves:** triggering an agent
  with `overrides.permission_mode = "bypassPermissions"`, and disabling a security control (the F490 scrub
  middleware) on a live Hub for a before-drive. Plan drives that need neither; the refused command's other
  edits (e.g. a `sed`) do not happen either.
- **2026-10-05 (home) — Claude agents on `:8010` never reach the Hub's approver.** Their runs carry no MCP
  config, so `runner_commands.py:241` emits no `--permission-prompt-tool`. Any Bash/PowerShell call (e.g.
  pytest) comes back "This command requires approval", with no `permission_*` event, even with
  `overrides.permission_mode = "workspace"`. To drive "a test run inside a run", put a real `running` run's
  credential in the test's environment instead (`testbed/drive1005-f493-f490-f491/f493_env_drive.py`).
- **2026-10-05 (home) — `gh run list --branch master` returned September runs**, not today's pushes. Use
  `gh run list --commit $(git rev-parse <sha>)` for a specific commit.
- **2026-10-05 (home) — a provider path can be driven with no key and no spend.** A `copilot` runner with
  `provider_config.base_url` `http://127.0.0.1:<port>` (local http is allowed) aimed at
  `testbed/drive1005-f493-f490-f491/stub_provider.py`, a fake Anthropic Messages API that streams a scripted
  tool call. The real Copilot CLI runs it, MCP tools included. Start `:8010` with the key variable set to
  a fake value.
- **2026-10-05 (home) — `task_transitions.actor_kind` for an agent's move is `run`, not `agent`.** A
  read-only query filtering `actor_kind = 'agent'` counts zero agent transitions. Filter on
  `actor_kind IN ('agent','run')`, or on `actor_agent IS NOT NULL`.
- **2026-10-05 (home) — a new flow on `:8010` adopts its document's open materialised tasks.** A drive
  flow created on an approved fixture document (`maroon-sphinx`, `scarlet-kraken`) pulled that
  document's pending fixture task into its queue, and a stub agent completed it
  (`task-f08fecf7d087`, `task-a49a5798822f`). Either expect this, or use a document with no open
  tasks.
- **2026-10-05 (home) — a long Bash heredoc of spec prose failed to parse** ("unexpected EOF while
  looking for matching `''") although it was quoted `'EOF'`, and no file was written. Write
  multi-paragraph markdown with the Write tool instead.
- **2026-10-05 (home) — stub-provider agents drive a real flow end to end with no model spend.**
  `testbed/drive1005-f495/stub_provider.py` answers a turn containing "End the review with a
  verdict" with `update_task(revision_needed)`, and any other turn naming a task with
  `update_task(completed)`.
  - Name the stub agents to sort first (`a0-…`), because rung 2 of the reviewer ladder walks agents
    in name order (`scheduler.py:1166`).
  - A job with cron `0 0 1 1 *`, fired with `POST /projects/{pid}/jobs/{id}/run`, steps it one firing
    at a time.

- **2026-10-05 (home) — any Bash heredoc carrying Python with mixed quotes can fail to parse**, not
  only spec prose: `py -3.11 - <<'EOF'` patches failed twice ("unexpected EOF while looking for
  matching"), and nothing was written. What works: write the patch script with the Write tool into
  the scratchpad, then `py -3.11 <script>`. Normalise CRLF inside the script (see the 10-04 entry).
- **2026-10-05 (home) — `POST /project/documents/propose` answers 200 even when it refuses**: the
  phase stays `exploring` and the response carries `blocking`. Only `/documents/phase?to=approved`
  answers 409 with `detail.blocking`. Test and drive on `phase`, not the status code.
- **2026-10-05 (home) — the agent document read is `GET /agent-actions/spec/documents?path=`**
  (there is no `/read`), and Hub document paths are `spec/changes/<name>/spec.html`, not `.md`. A
  drive stub that regexes for `.md` paths finds nothing and silently ends its turn.
- **2026-10-05 (home) — `hub/tests/test_copilot_context_split.py` snapshots the whole Claude turn
  context, tool surface included**, so any change to an `_Operation`'s `args`/`text` in
  `api/v1/agents.py` fails it. Regenerate with `AW_UPDATE_CONTEXT_SNAPSHOT=1` on that one test, then
  read the fixture's diff before committing.
- **2026-10-05 (home) — drive documents land in this repo's `spec/changes/`** (the trial project is
  this checkout) as untracked files. Remove only the drive's own directories after the drive; never
  `git add -A`.
- **2026-10-05 (home) — `Path.write_text` in a patch script turns a whole file CRLF on Windows**
  (text mode translates `\n`). `.gitattributes` (`eol=lf`) normalises it on commit, so the diff
  stays small, but git prints "CRLF will be replaced" warnings and black/ruff see a CRLF file.
  Write with `write_bytes(s.encode("utf-8"))`, or `sed -i 's/\r$//'` afterwards.
- **2026-10-05 (home) — a change-spec carrying requirements cannot be proposed with `tasks: []`**:
  a requirement served by no task blocks proposal. The only way an approval meets "no open linked
  task" is a **re-approval** after reopen (`/documents/phase?to=exploring`, then propose and
  approve again). Do not write a test or scenario for "a slice with no tasks".
- **2026-10-05 (home) — `testbed/drive-slices/stub-requests.jsonl` keeps only the last 1500 chars of
  the turn**, so the system context (duties, open-document notes) is never in it. The stub now
  writes the full request body of a drafting turn to `drafting-full.json`; do the same for any
  other context assertion.
- **2026-10-05 (home) — CI "failures" with no failing test: "The job was not acquired by Runner of
  type hosted even after multiple attempts"** (GitHub capacity, three runs in a row on
  `f17c8e0..0fcdce7`). Read `gh run view <id>` before debugging. Every job that ran passed;
  `gh run rerun <id> --failed` retries only the unacquired ones.
- **2026-10-06 (home) — the Hub's `agent_outputs` stores a tool call as only "Called PowerShell" /
  "tool completed"**, so it cannot show what an agent ran or what a refusal said. Read the Claude
  transcript instead: `runs.session_id` → `~/.claude/projects/<mangled workspace dir>/<session_id>.jsonl`
  (the workspace is the task or agent checkout, e.g. `C--Users-huida-Documents-aw-…--agentweave-worktrees-planner`).
  A resumed session's file holds earlier turns too: filter by the run's `started_at`.
- **2026-10-06 (home) — evidence decision words are `accepted` / `rejected`**, not `accept` /
  `reject` (422 `unknown_decision`). Questions are answered with `PATCH /questions/{id}`
  `{"answer": ..., "labels": [...]}`; the asking column is `questions.from_agent`; runs carry
  `initiator`, not `origin_type`.
- **2026-10-06 (home) — "does this branch still merge?" without touching a checkout:
  `git merge-tree --write-tree master HEAD` (exit 0 = clean)**, the same plumbing
  `task_integration.would_conflict` uses.
- **2026-10-06 (home) — a test `Task` needs an id `task-<hex>` to name a branch**
  (`worktrees.task_branch_name` raises on `task-contract-x`); the briefing fixtures' ids do not.
- **2026-10-06 (home) — parallel tasks of one slice that all edit the same files conflict after the
  first merges, every time** (two real slice drives). That is the product working: the gate
  refuses, the reviewer sends it back, the author merges main. Expect 1-3 extra rounds per slice.
- **2026-10-06 (home) — a trial flow on `:8010` merges approved work into THIS checkout's `master`, and an
  uncommitted tracked file makes the integration `skipped`** ("the project's checkout has uncommitted changes
  to tracked files"). Commit every ledger edit before a review can land; recover with
  `POST /projects/<p>/tasks/<id>/integrations/retry`. The Hub also writes `spec/changes/*` there: commit them.
- **2026-10-06 (home) — Hub DB timestamps (`created_at`, `started_at`, `produced_at`) are UTC**; this machine is
  UTC+1, so a `> '<local time>'` filter silently misses the last hour.
- **2026-10-06 (home) — a flow with no declared reviewer staffs ANY free agent in the roster** (rung 2), stale
  drive agents on stub runners included (F508). Before a real trial flow, archive leftovers (a queued entry
  blocks archiving: `DELETE /projects/<p>/queue/entries/<id>`) or have the planner set `reviewer` per task.
- **2026-10-06 (home) — Git Bash rewrites a leading-slash argument into a Windows path**: `py aw.py POST /jobs`
  sent `/api/v1/projects/<p>C:/Program Files/Git/jobs`. Prefix the command with `MSYS_NO_PATHCONV=1`.
- **2026-10-06 (home) — the night arm (`AgentWeaveArmNight`, 22:55) checks out `autonomous/<date>-daily` IN the
  repo root.** From then until the cycle merges, the trial Hub's merges into master skip ("checkout is on ...")
  and any interactive edit in the root lands in the night's tree. Do interactive work in a separate worktree
  (`git worktree add -b <branch> C:/Users/huida/Documents/<short> <sha>`, short path for "Filename too long").
- **2026-10-06 (home) — `cd` into an agent's `.agentweave/tasks/<task>` worktree moves the session's primary
  directory there.** Use `git -C <path>` / absolute paths to read another worktree; never `cd`.
- **2026-10-06 (home) — evidence an agent records mid-turn names the pre-snapshot commit at record time, and the
  Hub restamps it onto the turn's snapshot when the turn ends** (`evidence_footprints.commit_sha`). An agent
  that reports "my evidence is pinned to the older commit" is reading the record-time value; check the
  footprint row before believing it.
- **2026-10-06 (home) — `ruff check ... && pytest ...` in one background command**: a lint failure silently
  skips the suite and the notification still says "completed (exit 0)" from the tail. Run them separately.
- **2026-10-07 (home) — a Bash-tool heredoc running Python fails with `unexpected EOF while looking for matching
  `''` on some bodies** (long ones mixing quotes and backticks), even with `<<'EOF'`. Nothing runs. Write the
  script to a scratch file with the Write tool and run `py -3.11 <file>` instead.
- **2026-10-07 (home) — editing a migration or `test_migrations.py` while a full `pytest hub/tests` runs in the
  background gives spurious failures**: alembic reads `migrations/versions/*.py` from disk at test time, so
  ~25 `test_migrations.py` tests failed on a head bump made mid-run. Edit Hub code and migrations only
  between suite runs; test-file-only edits are safe once collection is done.
- **2026-10-07 (home) — `npx vitest run | grep … && git commit` commits even when tests fail**: the grep
  succeeds on the summary line. Gate on vitest's own exit code (or read the summary) before committing;
  `0cf3a60` went in with 11 failures this way.
- **2026-10-07 (home) — a SQLAlchemy `JSON` column set to Python `None` stores JSON `null`, not SQL `NULL`**:
  `col.is_(None)` misses ORM-written rows (a migration-added column holds SQL NULL). Filter in Python
  (`row.col is None`) when both can occur.
- **2026-10-07 (home) — `git checkout -- <test file>` to undo a one-line debug edit also discards every
  uncommitted test added to that file.** Undo a debug edit with the Edit tool, or commit first.
- **2026-10-07 (home) — on the Hub, a plain task approved with no evidence merges nothing** (`task_integrations`
  says "no accepted evidence names a commit"), so it offers no commit to dependents either. A drive that needs
  a task's work to flow needs accepted evidence or an evidence-free loop (`work_needs_evidence: false`, whose
  work is the branch tip).
- **2026-10-07 (home) — `utils.persist_event` commits by default.** Called inside a route's or
  `apply_transition`'s uncommitted move it lands the move early; pass `commit=False` there.
- **2026-10-07 (home) — this repo's interactive `agentweave-mcp` targets `:8000`.** `~/.claude.json`
  starts it with no env and `mcp_server.py:221` defaults `HUB_URL` to `http://127.0.0.1:8000`, with no
  run token. Never call the `mcp__agentweave__*` tools from an interactive session here (F526); author
  as the operator through `:8010`'s routes (`scripts/drive/author_change.py`).
- **2026-10-07 (home) — spec payload `modal` accepts only MUST, SHOULD, MAY, SHALL.** `MUST NOT` is a
  422; put the negation in the statement. A refused content `PUT` still lets `close-exploration` and
  `propose` answer 200 (F528) — check `phase == "proposed"`, not the status code.
- **2026-10-07 (home) — Hub test seams that look like they would hold and don't.** `evaluate_run_end`
  dispatches a restaff's response itself (`run_divergence.py:921`), so the state between restaff and
  dispatch is only visible with `hub.turn_scheduler.schedule_agent` patched out. A reviewer with a
  running `Run` is never chosen by the ladder, so a *deferred* review dispatch needs the turn to start
  between the firing's decision and its dispatch (wrap `schedule_agent`). Patch
  `hub.api.v1.agent_trigger._execute_run` to a no-op to read what a successful dispatch committed.
- **2026-10-07 (home) — drive setup facts.** A task created with an assignee starts `pending`, not
  `assigned`. `POST /agent/trigger` with `review_task_id` is refused (409) unless evidence names a
  commit. A flow's width is bounded by free agents, not a setting: two reviewable tasks and two free
  agents fire together. `spec/capabilities/*.html` payloads: read them with
  `hub.spec_payload.extract_payload` (run from `hub/`), not a hand-written regex.

- **2026-10-07 (home, evening) -- a local full Hub suite takes ~39 min serial; use `-n 8`.** The
  2026-10-04 entry above already said so and was not read: two serial runs this session took 39 min
  and (sharing the machine with a second suite and drives) crawled at ~1.5%/min. Run
  `py -3.11 -m pytest tests -n 8` from `hub/`; re-run any `-n`-only failure serially before it counts.
  Operator decision the same evening: push after the targeted tests and let CI run the full suite.
- **2026-10-07 (home) -- `gh run list --workflow ci.yml` returned September runs, not today's.**
  `gh run list --branch master --limit 6` (filter the Docker workflow out by eye) showed the live ones.
- **2026-10-07 (home) -- the heredoc newline trap again, twice:** a Python script fed through a Bash
  heredoc turned a backslash-n inside a string literal into a real newline, both in a generated
  drive script and in a METRICS row. Write any file content containing a newline escape with the
  Write/Edit tools, not through a heredoc-fed script.
- **2026-10-07 (home) -- committing part of one file without `git add -p`** (interactive, unsupported
  here): write the partial version to scratch, then
  `git update-index --cacheinfo 100644,$(git hash-object -w <scratch file>),<path>`. The working
  tree keeps the full version. Used to split F450 from F425 in `task_transition_service.py`.
- **2026-10-07 (home) -- operator evidence footprints pin HEAD at recording time** (F529):
  `POST .../project/spec/evidence` has no commit field, so record it right after the build commit,
  not after later commits, if the footprint should name the work.
- **2026-10-07 (home) -- CORRECTION to the gh entry above: `--branch master` is unreliable too.** It
  showed today's runs once and September's runs four minutes later. Unfiltered
  `gh run list --limit 8` and `gh run list --commit <full sha>` both showed the live runs; use those.
- **2026-10-07 (home, night) -- master CI runs now cancel each other (`741f44e`).** A newer push to
  master cancels the older run, so `cancelled` on a superseded master sha is not red: read the tip's run.
  `check-build` still prints `cancelled` as a failure. `autonomous/**` and PR runs are never cancelled
  (per-sha concurrency groups), because `run-iteration.ps1` counts `cancelled` as red. Pushing code
  and bookkeeping together, in one push, gives one run.
- **2026-10-07 (home, night) -- a pytest log written by PowerShell `*>` here is UTF-8, not UTF-16.**
  Decoding it as UTF-16 turns it to CJK noise; plain `grep -a` reads it.
- **2026-10-07 (home, night) -- after a CI change, read every following run, not just the first.** The
  first `-n auto` run (`075ae20`) was green and the next one (`99d9cdf`) went red by test order (F530);
  it went unnoticed for an hour and was reported as "CI green".
- **2026-10-07 (home) -- `taskkill //F //IM python.exe //FI "WINDOWTITLE eq *pytest*"` is too broad**: it
  could have killed the trial Hub (PID 20292). It matched nothing this time, so the Hub survived by luck.
  Kill by PID, or stop the background task by its ID.
- **2026-10-07 (home) -- `git worktree add <dir> master` fails while the root has master checked out.**
  Use `git worktree add -b <branch> <dir> master`, then `git push origin <branch>:master` and
  `git merge --ff-only origin/master` in the root. A failed `worktree add` followed by `mkdir`/`mv` in the
  same command moved the file into a plain directory. Chain with `&&`.
- **2026-10-07 (home) -- a Codex app-server dispatch test with the real `run_turn` over a fake
  `AppServerProcess` hangs in the run's after-work.** Test the dispatch seam by patching
  `hub.codex_appserver.run_turn`, as F99's test does (`test_agent_trigger_overrides.py`), and test
  `run_turn` on its own with `_FakeSession` (`test_codex_appserver_run_turn.py`).
- **2026-10-07 (home) -- the Write/Edit tools refuse a file moved with `mv` until it is Read at its
  new path.** A refused Write silently left the old draft in place, and that draft was then run as if
  it were the new one.
- **2026-10-07 (home) -- `cancel-in-progress` takes about a minute.** The newer master run shows `pending`
  until the old one turns `cancelled`; that does not mean cancellation is broken.
- **2026-10-07 (home) -- the trial Hub writes spec documents into the root checkout** (this repo's project
  workspace is the root): reconcile and author scripts leave `spec/...` changes in the root's
  `git status`. While the night loop holds the root, they would dirty its tree; run them only when the
  root is on master and free.

- **2026-10-08 (home) -- Git Bash rewrites a `/mnt/c/...` argument to `wsl`** into
  `C:/Program Files/Git/mnt/c/...` ("No such file or directory", exit 127). Prefix `MSYS_NO_PATHCONV=1`.
- **2026-10-08 (home) -- a placement-independent sweep for F530-style leakers exists:**
  `testbed/f530/spawn_recorder.py` (untracked) wraps `PtySession.spawn` and logs each spawn's test and
  whether `shutil.which` was faked at that moment. Run serially (`-n0 -p spawn_recorder`, `PYTHONPATH`
  to the plugin) over the which-patching files: 7 min on Windows, found 3 leakers CI had not reached. The
  guard alone finds them one CI run at a time.
- **2026-10-08 (home) -- the night window's close-out pushed without reading its own CI run** and wrote
  "F530 closed"; that run was red (a 20th leaker). Read the tip's run, the close-out's included, before
  writing any "CI green" claim.
- **2026-10-08 (home) -- `gh run list` filtered by headSha alone can return the `Publish Hub Docker
  image` run** for a master push (1 min, success) instead of CI. Add `--workflow ci.yml`.
- **2026-10-08 (home) -- the operator's `PUT .../documents/{path}/content` returns no `warnings`**; only
  the agent submit route (`/agent-actions/spec/documents`) does. A drive asserting "no warning" on the PUT
  passes vacuously: test warnings at the agent route.
- **2026-10-08 (home) -- an approval's flow is at `approval_outcome.flow`** in the phase response, not
  at a top-level `flow`. A drive that asserted on the wrong key crashed before its `try/finally` and left
  the flow enabled (yearly cron, so it never fired). Put job cleanup around everything after approval.
- **2026-10-08 (home) -- `~/.agentweave/hub/hub-trial-8010.pid` is stale** (said 1062; the Hub was 20292).
  Find the trial Hub by port: `Get-NetTCPConnection -LocalPort 8010 -State Listen`, then its `py.exe` and
  `cmd.exe` parents; stop all three by PID.
- **2026-10-08 (home) -- `black`/`ruff` are not on Git Bash's PATH here**; use `py -3.11 -m black` /
  `py -3.11 -m ruff`.
- **2026-10-08 (home) -- auto mode refused `git merge` of the cycle branch into master** as "Production
  Deploy" (`:8000` runs this checkout) until the operator said "merge" explicitly in the conversation.
- **2026-10-08 (home) -- a drive measuring an agent's MCP path must use the agent's SECOND run.** A new agent is
  told the `aw-tool` call command, not MCP (`launchability.described_access_path`: MCP only on `hub_client: "mcp"` or
  a latest tested run `connected`), so a first-turn drive measures the shim. Read `runs.plane_surface` to see what a
  run was told. The F21 probe lost one round to this.
- **2026-10-08 (home) -- `system/init` does not list claude.ai connectors** even when a run gets them: they attach
  after init. Put `"alwaysLoad": true` on a server in `--mcp-config` (startup then waits for servers) to see the full
  set. Found while probing F21 (F531).
- **2026-10-08 (home) -- `pathlib.Path.write_text` on Windows writes CRLF** (text mode); git's `eol=lf` hides it in the
  diff but leaves a CRLF working copy. Write with `newline="\n"` or bytes when editing tracked files from Python.
- **2026-10-08 (home) -- `hub/tests/fixtures/runner_adapters/capture_goldens.py` is stale**: it imports
  `build_command` from `hub.runner_commands`, which moved to `hub.runner_adapters` in the adapter refactor
  (ImportError), and importing it needs `DATABASE_URL` set. Re-pin `argv_golden.json` with a guarded script
  that computes the new argv and refuses any diff but the intended one (F531 did: 52 Claude cases, one flag).
- **2026-10-08 (home) -- FINDINGS status lines from one daily-review bundle share a long prefix** (three B11
  findings start `**Status:** open — **Decided 2026-09-24 (operator, daily review, bundle B11; ...`); a scripted
  replace must anchor on the finding's own words, or its uniqueness assert fails.
- **2026-10-08 (home) -- a change document reconciled before 2026-10-07 may be in no capability at all.**
  F509's three slices shipped 2026-10-06 and were reconciled into neither openspec nor `spec/`. Before archiving
  an old change, check its requirement is in `spec/capabilities` (grep its key or statement), not just that its
  tasks are approved. `close_change.py --archive` now refuses without both.
- **2026-10-08 (home) -- 16 randomly named `approved` change documents** (`crimson-yeti`, `maroon-kirin`,
  `umber-yeti`, ...) sit in this repo's trial project `proj-d85a82bf4216` with no file under `spec/changes/`;
  some have pending tasks. Unexplained (likely early drive leftovers); not archived, operator not yet asked to
  confirm.
- **2026-10-08 (home) -- `session.get(Model, "<id>")` silently misses on models keyed by `sequence`.** `Conversation` and
  `InboundQueueEntry` have an integer `sequence` primary key and `id` as a plain column, so `session.get` by id returns
  None and an "it is gone" assertion passes vacuously. Query `select(Model).where(Model.id == ...)`. Check
  `Model.__table__.primary_key` before writing a lookup.
- **2026-10-08 (home) -- `POST /agents` on a `claude` runner checks the CLI is on PATH; CI has none.** A test that
  creates its agent that way passes here and 409s on CI. Use the `add_agent` fixture plus `PATCH /agents/{name}`
  `runner_id` (as `test_runners_api._make_runner_bound_agent` does); reproduce CI by stripping
  `/c/Users/huida/AppData/Roaming/npm` from PATH.
- **2026-10-08 (home) -- inline Python passed through the Bash tool fails to parse when its body is quote-heavy.**
  Twice a heredoc carrying a long edit script (triple quotes, JSX, template literals) died with `unexpected EOF
  while looking for matching`, and once a `py -c "..."` with nested triple quotes died the same way; nothing ran,
  so the tree was untouched each time. Write the script to the session scratchpad with the Write tool and run
  `py -3.11 <path>`.
- **2026-10-08 (home) -- the FINDINGS shared-prefix trap, hit again.** A batch status update asserted
  uniqueness on F424's `**Status:** open. Filed 2026-09-24 (daily review, ...` and stopped before
  writing anything, yet the `git commit` chained after it with `;`-style flow still ran and pushed a
  commit whose message claimed the ledger update (`7b23dd1`, corrected by `cd0e6ee`). Anchor each
  replace on the finding's own `## F<n> (` heading and replace inside that block; chain the commit
  with `&&` after the script so a failed assert stops it.
- **2026-10-08 (home) -- a run's tool calls are in `agent_outputs` (`run_id`, `content`, `payload`),
  not `conversations`** (which has no `run_id`). A drive counting a run's calls must query
  `agent_outputs`.
- **2026-10-08 (home) -- the operator's document list is `GET /projects/{id}/project/documents`**, not
  `/project/spec/documents` (that path does not exist).
- **2026-10-08 (home) -- a moved/missing project directory does not make the approval gate raise**:
  `merge_situation` answers None, approval proceeds, integration is recorded skipped. F424's
  `TimeoutExpired`/`OSError` path is reachable only by fault injection at `task_integration._git`.
- **2026-10-08 (home) -- CI on master cancels a run when a newer push lands** (concurrency group):
  `gh run list --limit 1` then shows only the newest; earlier pushes read `cancelled`, not failed.
  Read the newest run's result as the result for the whole range.
- **2026-10-08 (home) -- `openspec archive <name> --skip-specs --yes` archives a change with open
  tasks** (warns, continues). Used to retire a superseded change; prepend a superseded note to its
  proposal.md and tasks.md first so the archive says why.
- **2026-10-08 (home) -- a subagent cannot Write a `report.md`**: the harness refuses `.md` report
  files from subagents ("return findings as text"). Some routed around it through the shell, most
  did not. Brief subagents to return the report in their final message, or to write JSON.
- **2026-10-08 (home) -- a scratch module named `hub.py` shadows the `hub` package** when the
  scratchpad is on `sys.path` before `hub/`; `from hub.spec_payload import ...` then fails or binds
  the wrong module. Name scratch helpers anything else (`awc.py`).
- **2026-10-08 (home) -- `GET /project/spec/coverage` has no `include_retired`**: retired
  requirements are simply absent from it. Read one requirement's state with
  `GET /project/spec/requirements/{FR-n}?document=<path>` (`requirement.state`).
- **2026-10-08 (home) -- `spec/index.json` status is refreshed only by reindex, arrange and delete**,
  not by a phase move (approve/archive leave the index's `status` stale until the next reindex).
  Retiring a capability rebuilds it (F536); other phase moves still do not.
- **2026-10-08 (home) -- a class on a `<button>` cannot set its border or fill**: `index.css`'s global
  `button:not([data-slot="button"]):not(.row-item):not(.row-action)` (specificity 0,3,1) sets `border: 1px solid
  transparent` and `background-color: transparent`, beating any single class. Chips that are buttons set colours
  inline (`aw-chip` + `style`), as `OverviewPage`'s task chips do. Vitest cannot see it; only a screenshot did.
- **2026-10-08 (home) -- Playwright `inner_text()` returns CSS-uppercased text** (`text-transform: uppercase`
  headings read `COLLABORATION`); compare with `all_text_contents()` / `text_content()`.
- **2026-10-08 (home) -- `readableApiError` returns the fallback for a plain `Error`**; a UI test of a refused save
  must build `new ApiError(status, JSON.stringify({ detail: ... }))`, the shape `fetchWithAuth` raises.
- **2026-10-08 (home) -- a change-spec requirement's `modal` must be one of MUST, SHOULD, MAY, SHALL**; "MUST NOT"
  is refused (422 `payload_invalid`). Put the negation in the statement.
- **2026-10-08 (home) -- `projects.evidence_retention` is written by one route and read by nothing** (F558): no
  cleanup exists. Do not offer it as a working setting.
- **2026-10-08 (home) -- a scratch Hub for a UI drive**: `AW_BOOTSTRAP_API_KEY=aw_live_<32 hex>` plus a fresh
  `DATABASE_URL` gives a usable key with no setup; `scripts/drive/d1008_project_page_settings.py` starts and kills its
  own on :8097 and serves the committed bundle (run `scripts/refresh_ui_bundle.py` first).
- **2026-10-08 (home) -- a UI-only change still needs the Hub suite**: `hub/tests/test_surface_ceilings.py` measures
  `hub/ui/src` (n11: every query call site must bind and use its `error`, or be classified). R2/F379 pushed with vitest and
  a drive green and failed CI on it (F559). Run `py -3.11 -m pytest hub/tests/test_surface_ceilings.py -q` before
  pushing any component that calls a query hook.
- **2026-10-08 (home) -- operator document routes take the path as a query string**: `POST
  /project/documents/close-exploration?path=`, `/documents/propose?path=`, `/documents/phase?path=&to=` (a JSON
  `{"path":...}` body answers 422 `query.path missing`). Create is `POST /project/documents` with a JSON body; content
  is `PUT /project/documents/{path}/content` with `{"document": <payload>}`.
- **2026-10-08 (home) -- `pathlib.write_text` on Windows writes CRLF**; git warns and stores LF, so the commit is
  clean, but a byte comparison against the working copy differs. Pass `newline="\n"` when it matters.

## 2026-10-08 (handoff 0183)

- **Run the Hub suite with `-n auto`.** `py -3.11 -m pytest hub/tests -q -n auto` takes about 4 minutes. Serial took about 40
  (2378 s), and two serial runs side by side slowed each other further. xdist is installed. (Confirmed 2026-10-08.)
- **An unquoted heredoc (`<<EOF`) command-substitutes backticks.** A Python edit script fed through `<<EOF` that wrote
  `` `spec_journey.SIZES` `` into a comment ran it as a shell command and left the comment blank. Use `<<'EOF'`, or the
  Edit tool, for anything with backticks. A heredoc with an unbalanced quote also failed to parse outright ("unexpected
  EOF looking for matching `'`"). (Confirmed 2026-10-08.)
- **A trial-Hub task cannot start until its dependency is `approved`.** `completed` is not enough: the PATCH answers 409
  `dependency_unmet`. Work hand-built tasks in dependency order, through under_review → approved.
- **`close_change.py` walked a `completed` task back to `in_progress` (409).** Fixed in `72f39ce`: a completed task now
  goes straight to `/land`.
- **A step duty is not the only instruction an agent reads.** The `ask_user` tool's own description (`agents.py`
  `_operations`, `mcp_server.ask_user`) said "ask everything in one call" and overrode the step's "one question per
  call", so Haiku sent batches of 3. When a briefing tells an agent to do X, grep the tool-surface text for not-X. Only
  a real-agent drive shows this; unit tests on the duty text cannot.
- **Haiku answered through `aw-tool` (the shim: Bash plus Write), not the MCP tools,** in the d1009 drives. So the
  shim and HTTP renderings of the tool surface are what it reads.

### 2026-10-09 (morning session, handoff 0184)

- **A drive script that imports Hub modules (`hub.db.models`, `hub.agent_auth`) must set `DATABASE_URL` first.**
  Importing them loads `hub.config.Settings`, which raises `HubNotToldWhichDatabase` without it. Point it at the
  drive's scratch db, never a default. (d1013's synthetic tester run; confirmed 2026-10-09.)
- **`ruff check --fix` rewrites `Optional[Union[A, B]]` to `Optional[A | B]`; black then re-wraps that line and CI's
  black check fails.** Run black *after* any `ruff --fix`, then `black --check`. Three red CI pushes on 2026-10-09
  (`hub/hub/spec_payload.py`).
- **`review_turn` holds its own `from .project_workspace import resolve_project_workspace`; the test `app` fixture
  patches only the module attribute.** A test reaching `review_turn._declared_reviewer_name` or `test_duty_lines` must
  also `monkeypatch.setattr(review_turn, "resolve_project_workspace", project_workspace.resolve_project_workspace)`,
  or the read fails silently and returns nothing.
- **The app has no `?doc=` URL parameter.** A drive opening a specific spec document in Chromium must click
  `[data-testid="spec-tree-document-<path>"]` after expanding `spec-tree-directory-*` (d1010's recipe); `?doc=` opens
  the first document.
- **A Haiku builder told "change nothing else" still fixed a planted bug in a file its task did not name.** A drive
  that needs a defect to survive the build does the build step itself (commit + operator evidence, as d1008/d1013 do).
- **A flow needs a stop condition or approval starts none** ("The delivery sets no stop condition"); a drive's
  delivery needs `stop_when_queue_empties: true` or a `stop_at`.
- **Python-in-heredoc patches can turn a literal `\n` into a real newline** in the patched file (broke d1013 once),
  and a Bash heredoc containing an unbalanced quote fails to parse outright. For multi-line text use the Write/Edit
  tools.

### 2026-10-09 (midday session, handoff 0185)

- **A second APPROVALS section on the same date is a trap for the night's compose.** Compose reads the
  newest `## <date>` section only, and only if its date is the date the window armed. A window armed by hand
  after midnight (00:30 on 10-09) and the next automatic one (22:55 on 10-09) share a date, so the old
  section's `ORDER:` would be re-queued. Fix used: put the new section on top, and relabel the old heading
  `## 2026-10-09 (early) -- ...; history`. `backlog_page.newest_section` takes the first section, so the
  label is harmless to it. (Confirmed 2026-10-09.)
- **`arm-cycle.ps1` reuses a merged cycle branch of the same date at its old tip.** It names the branch
  `autonomous/<today>-daily`. If that branch exists (even merged), it checks it out as-is, so the night
  starts behind master. After a same-day merge, fast-forward it first:
  `git branch -f autonomous/<date>-daily master && git push origin autonomous/<date>-daily`. Check with
  `arm-cycle.ps1 -Window night -DryRun`. (Confirmed 2026-10-09.)
- **The fold route's `into` is a capability *path*** (`spec/capabilities/<name>/spec.json`), not its name. A
  name gets `400 path must begin with 'spec/'` and writes nothing. `close_change.py --fold-change` now maps
  names to paths.
- **`GET /project/spec?path=` answers JSON `{"path", "content"}`**, not the page. Compare `content`.
- **The embedded payload's script type is `application/agentweave-spec+json`.** In a regex, escape the `+`.
- **`POST /project/spec/evidence` refuses a second piece for the same requirement + task + commit (409,
  duplicate).** A close-out table with two tuples for one requirement on one task keeps only the first.
  Re-running `close_change.py` on a closed change is harmless: everything 409s.
- **A capability cannot be written outside a fold** (`write_document_content` refuses it). A spec-only edit
  to a capability is a small change document with `replaces`, approved, then folded.
- **`POST /projects/create` takes a full path, and `create_new` creates exactly one new directory** under an
  existing canonical parent (`project_lifecycle.py:144-157`). Before calling a name rule "UI-only", read the
  route's service.
- **The PowerShell `Start-Process` launch of `:8010` from `hub/`** (with `$env:DATABASE_URL` set first) logged
  the trial database path and pid. Stopping the old instance meant killing both the `py.exe` launcher and its
  `python.exe` child. The old instance's background launcher then reported "failed" in this session (exit
  127). That is expected, not a problem.

### 2026-10-09 (afternoon session, handoff 0186)

- **The Hub's `claude` model catalog has no `claude-sonnet-5-5`.** Creating a runner with it answers 400 ("not a model 'claude' declares"), and the list offers `claude-sonnet-5` / `sonnet`. Drives use `claude-sonnet-5`. (Confirmed 2026-10-09; not yet a finding.)
- **Operator approval route:** `POST /projects/{P}/project/documents/phase?path=<path>&to=approved` with body `{}`. To approve over warnings, send `{"approve_anyway": true}`.
- **A document written in one PUT always gets 409 `approval_warnings` / `steps_skipped`,** because its recorded step stays `intake`. Approve anyway; this is filed as F574. (Confirmed 2026-10-09.)
- **Proposing a roadmap slice's change document is refused (`roadmap_not_approved`) until the roadmap itself is approved.** This is by design.
- **On a roadmap, any `open_questions` entry with `resolved: false` blocks proposing it** (F573). Put slice-level questions in that slice's `intent`.
- **`ruff` is not on Git Bash's PATH.** Use `py -3.11 -m ruff`.
- **`GET /projects/{P}/tasks?limit=500` rows carry `spec_document_id` and `spec_task_key`.** Filter on those to find a change document's tasks.

### 2026-10-09 (late afternoon session, handoff 0187)

- **The full Hub suite takes 30-52 min on this machine, and `-x` hides failures.** The first run stopped at its first failure after 4407 tests; the rerun without `-x` found 4 more in another file. Run it without `-x`, in the background, and grep the log for `^FAILED`. Also, `cmd > log; tail log` exits 0 even when pytest failed, so don't trust the background task's "exit code 0". (Confirmed 2026-10-09.)
- **Two Hub tests are ratchets that every new table or new UI query trips:**
  - `hub/tests/test_project_delete_api.py` lists every project-scoped table by name. Add a new table to `PROJECT_SCOPED_TABLE_NAMES` and to `_seed_full_project`.
  - `hub/tests/test_surface_ceilings.py` (n11, `scripts/drive/n11_query_error_surface.py`) fails on any UI `useQuery`-hook call outside `api/` that does not bind *and* use its `error`. Handle the error; don't raise the ceiling.
  Neither is in `.claude/rules/`; run both before committing a new table or panel. (Confirmed 2026-10-09.)
- **Editing a CRLF or LF file with Python's default text mode on Windows rewrites its line endings.** Git normalised them on commit, so no churn landed, but `newline=''` with explicit `\r\n` handling is the safe pattern. (Confirmed 2026-10-09.)
- **`grep -rn ... hub/` walks `hub/ui/node_modules` and times out at 120 s.** Use the Grep tool, or limit the search to `hub/hub hub/tests`.
- **After a fold, `spec/index.json` still shows the change as `approved`** until `POST /projects/{P}/project/spec/reindex` (trial Hub, bootstrap key from `~/.agentweave/hub/profiles/trial/bootstrap-key.txt`). Run it, then commit the index.
- **The auto-mode classifier blocked listing `.claude/loops/` straight after `git branch -f autonomous/<date>-daily master && git push`.** The branch move had already succeeded, so `arm-cycle.ps1 -Window night -DryRun` was left to the operator. Expect that check to need the operator.

### 2026-10-09 (evening session, vault-text-sources)

- **The clientless-route ratchet (`test_surface_ceilings.py::test_no_new_route_without_a_client`, `scripts/drive/n10_route_reachability.py`) sees only literal `/api/v1/...` strings at UI call sites.** A URL-building helper (`` `${base(projectId)}/map` ``) hides the client, so each new route counts as having none. Inline the full path in every `getJson`/`postJson`/`putJson` call, as `api/manager.ts` does. Run `py -3.11 scripts/drive/n10_route_reachability.py` to see which routes it counts. (Confirmed 2026-10-09.)
- **A change to an agent's turn context or tool list breaks `test_copilot_context_split.py::test_context_for_a_claude_run_is_unchanged`, a snapshot.** When the change is intended, rewrite the snapshot with `AW_UPDATE_CONTEXT_SNAPSHOT=1 py -3.11 -m pytest hub/tests/test_copilot_context_split.py::test_context_for_a_claude_run_is_unchanged` and commit `hub/tests/fixtures/context_split_claude_snapshot.md`. (Confirmed 2026-10-09.)
- **A new MCP tool has three registries:** `@_tool()` in `hub/hub/mcp_server.py`, an `_Operation` in `hub/hub/api/v1/agents.py` `_operations()` (call mode), and `HUB_MCP_TOOLS` in `hub/hub/copilot_acp.py`. `test_copilot_acp_decide.py` checks that the last one agrees with the MCP server. (Confirmed 2026-10-09.)
- **Agents on a scratch drive Hub reach the tools through call mode (`aw-tool <tool> <file>`), not MCP.** A drive therefore exercises the `_Operation` path. The MCP functions are covered only by unit tests. (Seen in d1015, 2026-10-09.)
- **Some files in this repo are CRLF (for example `scripts/drive/d1015_vault_text_sources.py`), so a Python `str.replace` anchor written with `\n` matches nothing.** An `assert` guard catches it, but a command chained with `;` after it still ran against the unedited file, and passed only because Haiku happened to behave. Use the Edit tool for multi-line edits, or chain with `&&`. (Confirmed 2026-10-09.)
- **Inside a bash heredoc that writes Python source, an escaped `\\n` within a triple-quoted string turned into a real newline in the written file**, which broke a string literal. Separately, a heredoc whose body itself quotes heredoc syntax failed to parse ("unexpected EOF while looking for matching quote"). For large text, use the Write and Edit tools, not heredocs. (Confirmed 2026-10-09.)
- **Drive fixtures must keep the answer out of the map's 300-character `opening`.** Otherwise an agent answers from `vault_map` alone and never calls `vault_read`. d1015 now asserts this at its check 5. (Confirmed 2026-10-09.)
- **RESOLVED 2026-10-09:** the earlier line "The Hub's `claude` model catalog has no `claude-sonnet-5-5` ... not yet a finding" is now finding **F575**. It is still unfixed: drives use `claude-sonnet-5`.

## 2026-10-09 (night session, distillation)

- **The night arm (22:55) runs in the main checkout: it refuses on tracked modifications (exit 3), and otherwise checks out the cycle branch there for the night.** If that branch already exists and is merged into master, the arm checks out the *existing* branch rather than cutting from master, so fast-forward it (`git branch -f autonomous/<date>-daily master && git push origin autonomous/<date>-daily`) after anything you want the night to have. For evening work that runs past 22:55, build in a worktree at a short path (`git worktree add -b <branch> C:\Users\huida\<short> master`); anything the trial Hub writes into `spec/` lands in the main checkout, so close changes before 22:55. (2026-10-09)
- **Vitest runs in a worktree through a junction to the main checkout's `node_modules`:** `cmd //c mklink //J "<worktree>\hub\ui\node_modules" "<main>\hub\ui\node_modules"`. `npm run build`, `tsc`, lint and `scripts/refresh_ui_bundle.py` all work from the worktree too. Hub tests from `<worktree>/hub` import the worktree's `hub` (check `hub.__file__`). (2026-10-09)
- **`scripts/drive/author_change.py` needs `"schema_version": 1` in the payload.** Without it the content write answers 422 `payload_invalid` after the create has already made the (empty) document; rerunning with the field fixed it (409 on create is expected then). (2026-10-09)
- **`ruff` and `black` are not on PATH in PowerShell;** use `py -3.11 -m ruff` / `py -3.11 -m black`. (2026-10-09)

## 2026-10-12 (build window, CI)

- **Local Node is 24, CI's ui-test runs Node 20, and vitest can differ between them.** jsdom's `Blob` has no `stream()`: Node 20's `new Response(jsdomBlob)` throws `TypeError: object.stream is not a function`, while Node 24 silently stringifies it to `"[object Blob]"`. A fetch stub that answers a Blob body therefore passes locally and fails in CI. Build file responses from a string or bytes with a `Content-Type` header. Reproduce CI's Node with `cd hub/ui && npx -y node@20 node_modules/vitest/vitest.mjs run <file>`. vitest swallows `console.log` from a test here; write probe output to a file. (Confirmed 2026-10-12, run 38228757844.)

## 2026-10-15 (full e2e sweep)

- **A Hub started from `hub/` never hits the "no DATABASE_URL → refuse" guard on this machine:** `config.py` reads `.env` in the cwd, and the untracked `hub/.env` (2026-09-09) sets `DATABASE_URL=sqlite+aiosqlite:///data/agentweave.db`. So `env -u DATABASE_URL uvicorn hub.main:app` from `hub/` silently serves and migrates `hub/data/agentweave.db` — a stray, *not* :8000's (`~/.agentweave/hub/data/agentweave.db`). `hubs.md` says that file was deleted 2026-09-07; it was recreated (instance_identity from 2026-09-23) and migrated to 0126 by a probe today. To test the guard, start from a cwd with no `.env`, or move `hub/.env` aside. Always pass `DATABASE_URL` explicitly. (2026-10-15) **Removed 2026-10-15** (operator's OK): `hub/.env` and `hub/data/` are gone, so the guard now fires from `hub/`.
- **Parallel `e2e.py` drives each need `AW_E2E_STATE=<own file>.json`;** without it every `hub-up` overwrites `~/.agentweave/e2e-current.json` and later calls hit another group's Hub. (2026-10-15)

## 2026-10-12 (work PC, Copilot drive — handoff `.claude/work-pc/handoff-0162-...`)

- **Work PC: `git push` answers 403.** Carry work home some other way. Python is not on PATH here; use `~/.agentweave/venv-workpc\Scripts\python.exe`, and set `PYTHONIOENCODING=utf-8` before printing DB rows (cp1252 chokes on `→`). (2026-10-12)
- **A checkpoint answers 409 until `checkpoint_runner_id` is set:** `PUT /api/v1/projects/{P}/settings {"checkpoint_runner_id": "<runner>"}`. (2026-10-12)
- **The `copilot` runner's `permission_mode` is `acceptEdits | bypassPermissions | manual | workspace`;** `full` answers 400. (2026-10-12)
- **On Copilot, a refused tool call ends the turn silently** (WPC-1 in handoff 0162). A Workspace-posture drive that hits a refusal looks like a completed turn with no reply. Drive tasks with `bypassPermissions`, or expect it. Drive agents also have no Python on PATH, so give them the venv path. (2026-10-12)
- **PowerShell 5: `python -c` with nested quotes mangles the code.** Pipe a here-string (`@'...'@ | & $py -`) instead. (2026-10-12)

## 2026-10-15 (interactive fix session)

- **This environment's Bash tool collapses backslash escapes even inside a quoted heredoc (`<<'EOF'`)** when the text is Python source: `'\'` arrived as `'\'` (SyntaxError), and `"'..\\x'"` written into a test arrived halved. For any edit whose text holds backslashes, use the Edit/Write tools, never a heredoc or an inline `py -3.11 -` script. (2026-10-15)
- **`hub/tests/fixtures/runner_adapters/capture_goldens.py` is stale** (imports `build_command` from `hub.runner_commands`; it now lives in `hub.runner_adapters`). Rebuild changed golden cases with the same `build_command` call `test_runner_adapters_argv.py` makes, and assert the diff is only the intended flags. (2026-10-15)
- **With `hub/.env` removed, a bare `import hub.main` refuses** (`HubNotToldWhichDatabase`): pass a throwaway `DATABASE_URL=sqlite+aiosqlite:///<tmp>/x.db` for an import check. The pytest suite sets its own. (2026-10-15)
- **A Haiku agent refuses to echo credential-shaped text on request** ("matches prompt injection techniques"). A redaction drive must have the value reach the reply the way real work does: quoted from a committed file. (2026-10-15)
- **conftest stubs `worktrees.resolve_agent_workspace` and `ensure_task_worktree` to return the repo root** (`_no_real_worktree_provision`). A worktree test must capture the real functions at import, restore them with monkeypatch, and assert the worktree is not the repo -- otherwise it passes without testing anything. (2026-10-15)
- **`test_permission_approver.py::test_another_existing_drive_is_outside` is flaky under xdist** (two workers `subst` the same drive letter); it passes alone. Chain commits with `&&` after a test run, never `;` -- a `;` committed past it once. (2026-10-15)
- **A drive script whose `main()` raises must not print ALL PASS**: append the exception to `failures` in an `except` before `finally` (the 2026-10-15 drives do). (2026-10-15)

## 2026-10-15 (interactive fix session, S3)

- **`POST /tasks/{id}/land` takes only a `completed` task;** an `under_review` one answers 409 "landing carries *completed* work". A drive that moves the task to `under_review` first never reaches the gate, and checks that only look for "no bad sentence" then pass vacuously -- assert the refusal's `detail.code == "gate_unsatisfied"`. (2026-10-15)
- **A drive document approved in one PUT needs `"approve_anyway": True`** on `POST .../documents/phase?to=approved`; without it the answer has no `tasks_created` (approval_warnings, steps_skipped). (2026-10-15)
- **In hub tests, `POST /session/sync` states the whole roster:** a second call for another agent drops the first ("is not an agent in this project"). Sync every agent a test needs in one call. (2026-10-15)
- **`test_pty_runner.py::TestProcessSessionSpawn::test_terminate_stops_a_long_running_process` fails under load** (full xdist suite while scratch Hubs and a drive run); passes 3/3 alone. (2026-10-15)
- **Completing a task starts its check run** (`task_transition_service.py:874`), before any Land; count check runs from after completion when asserting what Land starts. (2026-10-15)
- **`close_change.py` evidence: two rows for one requirement on one task at one commit are refused (409) even when their kinds differ** (test_result vs manual_observation); the first stands. Point them at different tasks or accept the one. (2026-10-15)
- **To show a drive failing "before", start a second scratch Hub on the committed file** (`git show HEAD:<file> > <file>`, `hub-up` on another port and profile, then restore the edited copy from the scratchpad). The Hub keeps the module it imported at startup. Wait for any running pytest first: workers import late. (2026-10-15)

## 2026-10-15 (interactive fix session, S4-S6)

- **Editing a source file while a background full suite runs makes that run unreliable:** xdist workers import late and some tests read source text (`test_title_refusal_precedes_the_transition_and_assignee_write_in_source`). Wait for the run to finish before the next edit, or treat its failures as unproven. (2026-10-15)
- **Load flakes seen in full runs, each passing alone:** `test_project_checks_gate.py::test_asking_without_a_result_starts_a_run_and_answers_at_once` (asserts < 2 s), `test_the_tool_server_pin_is_named_at_startup.py`, `test_database_named_before_opening.py::TestGroup2LineOrderingRealProcess`, `test_task_integration.py::test_a_commit_already_on_main_is_skipped_not_merged`. Re-run alone before believing one. (2026-10-15)
- **Python `Path.write_text` on Windows writes CRLF;** git normalises on commit (`.gitattributes` eol=lf), so it is harmless, but an exact multi-line `str.replace` against a file you read back fails. Read bytes, `replace("\r\n","\n")`, edit, restore the original endings. (2026-10-15)
- **There is no single-document GET under `/project/documents/{path}`;** a drive reads the stored `spec.json` from the project directory. `GET /project/spec/coverage` takes `document=<path>`, not an id. (2026-10-15)
- **`e2e.py agent ... claude <model>` validates against the catalog:** `claude-haiku-4-5` is refused; use the alias `haiku`. `POST /agents` requires a runner; a runnerless agent is made by creating it, then `PATCH {"runner_id": null}`. (2026-10-15)
- **Since F618 (2026-10-15) the roster is the `agents` table and agent-keyed writes need a row;** a test that seeds an "agent" by posting heartbeat/output or by assigning a task to a bare name must `add_agent` it first (F642 refuses an assignee with no open row). (2026-10-15)

## 2026-10-15 (interactive fix session, S6-S8, late)

- **Many repo files have mixed line endings** (an LF file with a few CRLF lines from earlier Python edits): detecting the style with `'\r\n' in s` then wrote CRLF into an LF file and made a later exact match fail. Normalise to `\n` on read, edit, and write `\n` (git stores LF either way). (2026-10-15)
- **Stopping the trial Hub `:8010` (`Stop-Process` on its pid) was refused by the auto-mode classifier** as interfering with a workload. Drive scratch Hubs started with `e2e.py hub-up` (which `hub-down` may stop), and author/fold on `:8010` as it runs; a restart of `:8010` is the operator's to do. (2026-10-15)
- **`git stash` during a background suite run counts as editing source** (see above): that run's one failure passed alone and the run was repeated. Check "fails before" with `git stash` only when no suite is running. (2026-10-15)
- **A Haiku quote drops or keeps a sentence's final period between passes** of the same source; anything keyed on a quote must compare it loosely (case, whitespace runs, trailing punctuation), as `vault.loose_quote` does. (2026-10-15)

## 2026-10-16 (interactive, F662 item 3)

- **Copilot CLI is installed and signed in at home** (`copilot --no-auto-update --version` = 1.0.91), on an **Auto-only plan**: `session/new` lists only `auto` and answers any concrete `--model` with `currentModelId: "auto"` and no `reasoning_effort` option. A no-prompt ACP probe (initialize, `session/new`, `set_config_option`) costs no premium request; `scripts/drive/copilot_session_start_probe.py <model|none> <effort|none> <agent-value> <out.jsonl>` recorded `hub/tests/fixtures/copilot_acp/session_start_1.0.91_grok-4.7_max.jsonl`. Earlier handoffs said "no Copilot at home": that is wrong for session-start probes; a prompted turn would spend the operator's quota, so ask first. (2026-10-16)
- **`author_change.py` payload traps:** `open_questions` items are objects `{"question", "resolved"}`, not strings; `acceptance_criteria[].checked_by` is `agent | operator` (not `human`); `requirements[].modal` is `MUST | SHOULD | MAY | SHALL` (no `MUST NOT`). A 409 on create plus 409 on propose is normal for a document already proposed; the write's 200 is what matters. (2026-10-16)
- **A committed change `spec.json` can be an empty shell** (title and `hub` block only) when only its create ran: handoff 0195 believed `a-substituted-copilot-model-is-reported` was authored. Check `requirements` is non-empty before building on a "proposed" change. (2026-10-16)
- **`openspec archive <name> --skip-specs --yes` still validates the deltas,** and a draft whose requirement has SHALL/MUST off its first line is refused. For an unbuilt draft moved into the app, add `--no-validate` (its deltas are not applied anyway). (2026-10-16)
- **A Haiku drive prompt "Create an AgentWeave task titled X, then stop." makes Haiku ask for description/assignee instead of calling** (void run, f663before). State the fields: "Call the AgentWeave tool create_task with title 'X', description '...' and assignee '<agent>', with no requirements. Do not ask me anything; then stop." (2026-10-16)
- **Call mode on a Claude agent:** `PATCH /projects/{P}/agents/{name} {"config": {"hub_client": "cli"}}` (config is merged). A project under `~/Documents/` (e2e `setup`) is outside this repo, so no local-scope MCP server leaks in. (2026-10-16)
- **Restarting `:8010` works once the operator asks for it** (2026-10-16, "restart for me"): `Stop-Process` on the uvicorn child and its `py.exe` launcher; back up `profiles/trial/agentweave.db` first when a migration is pending; start detached from `hub/` with `DATABASE_URL=sqlite+aiosqlite:///C:/Users/huida/.agentweave/hub/profiles/trial/agentweave.db` (creationflags as `e2e.py hub-up`), log `%TEMP%/agentweave-hub-8010.log`, and write the pid to `~/.agentweave/hub/hub-trial-8010.pid`. Backup: `agentweave.db.bak-2026-10-16-pre0128`. (2026-10-16)

## 2026-10-16 (interactive, F666)

- **Claude Code (2.1.29x) refuses a bare `sleep 240` in its Bash tool** with its own `tool_use_error` ("Blocked: sleep 240 followed by: echo done. To wait for a condition, use Monitor ..."), so the call closes itself as a failed result within a second and a Stop drive never catches it open. A drive that needs a long-running call sleeps in Python: `py -3.11 -c "import time; time.sleep(240)"` (`scripts/drive/d1016_f666_stop_closes_card.py`). (2026-10-16)
- **To rehearse a migration on the operator's real data, copy `:8000`'s database with the sqlite backup API from a `mode=ro` connection, then from `hub/` run `DATABASE_URL=sqlite+aiosqlite:///<copy> py -3.11 -m alembic -c hub/alembic.ini upgrade head`** (without `-c hub/alembic.ini`: "No 'script_location' key found"). Delete the copy afterwards. On 2026-10-16 `:8000` was still at **0109**, so its next restart runs every migration since (0110-0129); the copy upgraded cleanly. (2026-10-16)
- **Claude title calls answer in JSON since F240 (`--output-format json`, codex `--json`)**: a test that fakes `conversation_titles._run_titler` returns a `worker._Spawn` whose stdout is an envelope (`test_title_generation._answered`), not a plain string. (2026-10-16)
- **A new React Query hook call in the UI must read its `error`**, or `hub/tests/test_surface_ceilings.py` fails (a ratchet: "query call sites that ignore their error: N, ceiling N-1", plus an unclassified-site failure). It is a *Hub* test scanning UI source, so the UI suite stays green and only the full Hub suite catches it. Handle the error; never raise the ceiling. (2026-10-16, `useArchivedJobs`)
- **CI's `hub-test` was red from 2026-10-15 to 2026-10-16 on Linux-only failures nobody saw** (F661's `C:\Windows\x` literals, a `.AgentWeave` case variant, two `claude`-on-PATH creations). Check `gh run list --workflow ci.yml` after a push day, not only the local suite. To run a test file under Linux the way CI does, from Git Bash: put the command in a script file and run `MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu -- bash /mnt/c/<path>/script.sh` (without the env var Git Bash rewrites `/mnt/c/...` to `C:/Program Files/Git/mnt/...`; inline `bash -lc` strings with `$(...)` are mangled). Inside, `export PATH=/usr/local/bin:/usr/bin:/bin` so WSL's `/mnt/c` npm `claude` is not found, as on CI; then `~/awvenv/bin/python -m pytest <files>`. `wsl.exe --shutdown` after. 2026-10-16.
- **Two local checks that look green and are not** (2026-10-16): `black --check -q` prints nothing on failure, so read its exit code (or drop `-q`); and a vitest run can report every test passed while CI fails it on an *unhandled error* (a fetch stub answering `{}` where a list query expects an array threw `allLoops.filter is not a function` after a test ended, only on CI's timing). In UI tests, stub unrecognised reads with `[]`, and grep the vitest output for `Unhandled` / `Errors`, not only `Tests`.
- **Writing code through a Bash heredoc that runs Python** (2026-10-17): a `"\\n"` inside a Python `'''...'''` string in `py - <<'EOF'` lands in the target file as a real newline (twice: a TS `split('\n')` and a Python marker constant became unterminated literals); and a heredoc whose body holds apostrophes inside JSON or CSS fails to parse ("unexpected EOF while looking for matching `''"), so nothing runs. Write new files with the Write tool; for edits, use Edit, or a Python script file on disk.
- **The operator's `:8000` serves the UI bundle from this checkout's working tree**, so `scripts/refresh_ui_bundle.py` alone (uncommitted) already reaches their app on reload. Judge UI work through Vite's dev server instead: `AW_DEV_HUB=http://127.0.0.1:<scratch-hub> npx vite --port 5179 --strictPort` from `hub/ui`. **Without `AW_DEV_HUB` Vite proxies to `:8000`.** Point `uiharness.Judge(hub="http://127.0.0.1:5179", key=<that hub's key>)` at it. (2026-10-17)
- **A Terra-shaped replica for UI judging**: `py -3.11 scripts/drive/terra_replica.py --up 8130` copies `:8000`'s DB `mode=ro`, replaces the operator key, turns off jobs, loops and manager jobs, unbinds runners and points Terra at a clone under `~/Documents/aw-replica/`. Its key is in `~/.agentweave/e2e-replica.json`. (2026-10-17)
- **A full Hub suite (`-n auto`) running alongside a Haiku drive** starves the drive: its API call timed out at 60 s (`TimeoutError('timed out')`). Run drives with the machine otherwise idle. (2026-10-17)
- **An alembic downgrade using `batch_alter_table(...).drop_column`** rebuilds the table and reflects its foreign keys, so on a database upgraded from an early revision (no `tasks` table) it raises `NoSuchTableError: tasks` (test_migration_0085 caught it). Use `op.execute("ALTER TABLE t DROP COLUMN c")` (SQLite 3.35+; 3.45 here). (2026-10-17)
- **A new `record_evidence`-style tool argument must also go in `_tool_surface_lines` (`hub/hub/api/v1/agents.py`)**: call-mode (`aw-tool`) agents learn arguments from that catalog, not from the MCP signature, so a Haiku builder silently omitted the new fields until the catalog listed them. `test_tool_surface_matches_server` and the context snapshot (`AW_UPDATE_CONTEXT_SNAPSHOT=1`) must change with it. (2026-10-17)
- **The UI query-error ratchet bit again** (see the 2026-10-16 entry above): five new query sites in the story and evidence views broke `test_surface_ceilings.py`, and the UI suite stayed green. Run `py -3.11 -m pytest tests/test_surface_ceilings.py` from `hub/` after adding any `use*` query call. (2026-10-17)
- **PowerShell `sqlite3.connect(r'file:$db?mode=ro', uri=True)` with a backslash path** opened the wrong file and left an empty `=ro` at the repo root. Use `pathlib.Path(...).as_uri() + "?mode=ro"` from a script file. (2026-10-17)
- **A full Hub suite run hung once** (2026-10-17): after 14 min one xdist worker was spinning on the CPU and the other 19 were idle, with no output (pytest `-q` prints only at the end). Killing it and rerunning with `--timeout=180` (pytest-timeout 2.4.0 is installed) passed 8083 in 6m51s with nothing timed out, so it was a flake. Run the suite with `--timeout=180` so a hang names its test.
- **`MSYS_NO_PATHCONV=1` also stops Git Bash converting a script argument** (2026-10-17): `author_change.py <name> /c/Users/...json` then got `\c\Users\...` and FileNotFoundError. Pass a Windows path (`'C:\Users\...'`) for file arguments in the same command. And `npx vite --port N` binds `localhost` (IPv6) only; add `--host 127.0.0.1` when the Playwright judge targets `127.0.0.1`.
- **Stopping a background `npx vite` task leaves its node process running** (2026-10-17): TaskStop ended the bash wrapper, but `node ...vite.js --port 5180` kept the port and went on proxying to a scratch Hub that had since been stopped, so the next drive saw only 500s and a restart failed on the busy port. Before reusing a Vite port, find the owner (`Get-NetTCPConnection -LocalPort <port> -State Listen` → `Win32_Process` command line) and stop that node process.
- **`hub/tests/fixtures/runner_adapters/capture_goldens.py` is stale** (2026-10-17): it imports `build_command` from `hub.runner_commands` (it lives in `hub.runner_adapters` now) and needs `DATABASE_URL` set. When a Claude flag is added, update `argv_golden.json` with a short script instead (insert the flag after `project,local` in the claude cases) and normalise machine paths in `test_runner_adapters_argv._normalise`.
- **CLI thinking text needs `showThinkingSummaries`** (2026-10-17, CLI 2.1.301): without it `stream-json` thinking blocks are empty. With it Haiku 4.5 returns text; Haiku 5.5 still sends a signed empty block, and Sonnet 5.5 sends none. The Hub now passes it to every Claude run through a settings file (F578).

## 2026-10-18 (interactive, research review)

- **The morning routines do not publish artifacts, and nothing tells you.** Both `~/.claude/routines/agentweave-research/run.sh` and `ai-digest/run.sh` run headless `claude -p`, which has no Artifact tool (their own comments say so). The research report is only a markdown file in `~/.claude/routines/agentweave-research/out/`; none of the 47 reports (2026-09-01 to 10-18) had ever been published. The digest is pushed to the `ai-digest-archive` repo for a cloud "AI Digest Publisher" routine, which **stopped after 2026-10-16** (Oct 17 and 18 unpublished until an interactive session did it; Sep 15 and Sep 29 had also been missed). The archive copies in `~/.claude/routines/ai-digest/archive/digests/` have the html/head/body wrapper stripped and publish as-is with the Artifact tool. Check `Artifact list` against `out/` when the operator says "the artifacts should be published". (2026-10-18)

## 2026-10-18 (interactive, research fixes F675-F679)

- **Claude Code reaps background shells under memory pressure** (2026-10-18): with the trial Hub, a scratch Hub and a full `-n auto` Hub suite plus the UI suite running together, the harness killed the trial Hub `:8010` and the suite at 99% ("stopped because the system is running low on memory") and says not to restart them unasked. Run the two full suites one at a time, or run the touched test files serially (no `-n auto`) when memory is short.
- **RESOLVED 2026-10-18: "CLI thinking text needs `showThinkingSummaries`"** (the 2026-10-17 entry). `--thinking-display summarized` returns text on both Haiku 4.5 (858 chars) and Haiku 5.5 (199; the setting gives 0) on CLI 2.1.301, and is now what every run passes (F578, `e6bc373`).
- **The Claude CLI's cost and `modelUsage` are session totals across `--resume`** (CLI 2.1.301, confirmed 2026-10-18), and `usage` is the turn's main thread only. A `--fork-session` turn inherits its parent's totals under a new session id.
- **Without `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` an `Agent` (subagent) call runs as a background task** on CLI 2.1.301: its result returns at once, then a second `system/init` and `result` follow. Probing subagents by hand needs the variable to match Hub runs.
- **SQLite `LIKE '%Completed%'` is case-insensitive** and also matches "Run completed (exit 0)": a drive check counting `Completed` status rows must use `content = 'Completed'`.
- **A writing agent's workspace is `<project>/.agentweave/worktrees/<agent>`, not the project root**: drive checks for files the agent wrote (or for `../x` escapes) must look there.
- **`capture_goldens.py` is still stale** (see 2026-10-17); stream-event goldens were updated in place by a script that refuses any difference except the new key. Do the same rather than fixing the capture script mid-change.
- **A Python `read_text`/`write_text` edit on Windows rewrites LF files as CRLF**; with `core.autocrlf=true` git normalises it (warning only, diff stays small). For exact multi-line edits read bytes, normalise to `\n`, and write back with the file's own newline.
- **A heredoc whose Python body contains `'''` breaks the Bash tool's quoting** ("unexpected EOF while looking for matching `'`"); write the script to a scratch file and run it instead.

## 2026-10-18 -- parallel worktree agents: three traps

- **Removing a `node_modules` junction with `rm -rf` (or `Remove-Item -Recurse`) deletes the target's contents.** A fix agent's cleanup emptied the main checkout's `hub/ui/node_modules`. Remove a junction with `cmd //c rmdir <path>` (link only). Recovery: `cd hub/ui && npm ci` (about a minute).
- **`py -3.11 -c "import hub"` inside a worktree imports the MAIN checkout's `hub`.** pytest run from the worktree root picks up the worktree's code. When it matters, set `PYTHONPATH=<worktree>/hub;<worktree>/src`.
- **(fixed F749, 2026-10-19)** `e2e.py hub-up` now serves the checkout the script sits in; it printed master's code from a worktree before. A stale copy of the script still needs `AW_REPO_ROOT=<worktree>`.

## 2026-10-18 -- the first full Hub suite after an `mcp_server.py` change can crash collection

When `hub/hub/mcp_server.py` changes, its tool-server digest is new, and several xdist workers race to pin `~/.agentweave/hub/tool-server/<digest>/mcp_server.py` at once. `os.replace` then fails with `PermissionError: [WinError 5]`, and `test_mcp_server_stdio_surface.py` fails collection ("Different tests were collected between gw2 and gw4"). Re-run the suite: the digest is pinned now. Filed as F750.

## 2026-10-19 (interactive)

- **Copilot at home is now signed in to the operator's licensed work account** (supersedes the 2026-10-16 "Auto-only plan" entry). A no-prompt `copilot_session_start_probe.py none none none` lists 22 models (claude-haiku-4.5/5.5, sonnet-5/5.5, opus-5/5.5, gpt-5.x/6, gemini) with `currentModelId: claude-sonnet-5`. Note the probe hard-codes the npm `copilot.exe` (1.0.91) while `copilot --version` on PATH answers 1.0.98: two installs. Prompted turns now spend the work licence's premium requests: say the count before a drive. (2026-10-19)

## 2026-10-19 (interactive, Copilot stall drive)

- **The Hub runs Copilot 1.0.91, not the 1.0.98 that `copilot` on PATH reports.** Both are the *same* npm-installed `copilot.exe` (`%APPDATA%\npm\node_modules\@github\copilot\node_modules\@github\copilot-win32-x64\copilot.exe`, which `resolve_copilot_executable` unwraps from the shim): without `--no-auto-update` it runs the newest build under `%LOCALAPPDATA%\copilot\pkg\win32-x64\` (1.0.98), and with it (the Hub's argv) it runs 1.0.91. Confirmed by the process command line of a live run and by `<exe> --no-auto-update --version`. `runs.runner_version` stays NULL and neither the Copilot process log nor `events.jsonl` (`copilotVersion: 0.0.0`) records the version. (2026-10-19)
- **`Read-Host` does not stall a Copilot turn:** Copilot's shell tool gives the script empty stdin, and it goes on. A stall drive needs a command that runs long, not one that waits for input. This machine's shell also exports `GIT_EDITOR=true`, which a Hub started from it inherits, so `git commit` without `-m` cannot hang here. Don't use it as a silence probe. (2026-10-19)
- **The Copilot process log shows "bypass-permissions mode DISABLED by enterprise policy (fail-closed)" on every start, then "no bypass restriction" 3 ms later** (work account, no server policy). Harmless here. On a machine with a real server policy the second line would not follow. (2026-10-19)

## 2026-10-21 (day sweep, CLI in a sandboxed home)

- **`py -3.11` exits 109 with no output when `USERPROFILE`/`HOME` point at a sandbox folder** (even `py -3.11 -c "print(1)"`), so a sandboxed `agentweave reset`/`doctor` drive silently prints nothing. Call the interpreter directly: `C:/Users/huida/AppData/Local/Programs/Python/Python311/python.exe -m agentweave ...` works under the same variables. (2026-10-21)

## 2026-10-20 (interactive, ui-finesse mocks)

- **index.css's baseline button rule outranks any class.** `button:not([data-slot…]):not(.row-item):not(.row-action)` is specificity (0,3,1), so a `<button className="aw-switch">` lost its background and border to it (transparent) and the switch drew no track. On `ui/finesse-mocks` the rule exempts any `[data-slot]`; every new button or `role="button"` carries `data-slot="<name>"` (no existing button had a slot other than `"button"`, so nothing else moved). (2026-10-20)
- **`src/__tests__/hubTime.test.ts` fails on any `new Date(<arg>)` outside its exempt list.** Parse Hub timestamps with `hubDate()` (`lib/hubTime.ts`); for a typed calendar day or a copy, build `new Date()` and set its fields. (2026-10-20)
- **The Artifact tool refuses a bundle containing U+FFFD** ("replacement character … replace it"). micromark (react-markdown) carries the literal on purpose; build with `esbuild: { charset: 'ascii' }` (done in `hub/ui/vite.mock.config.ts`) so it is emitted as `�`. The tool also only publishes files under the working directory or the session scratchpad: copy `dist-mock/` into the scratchpad first. (2026-10-20)
- **A worktree whose `hub/ui/node_modules` is a junction into the main checkout gets 403s from Vite for fonts** (the real path is outside the worktree root). `server.fs.strict: false` in the mock's Vite config. (2026-10-20)
- **Don't kill processes by command-line match from the Bash tool.** `Stop-Process` on every process whose command line contains `vite.mock.config` also matched the Bash tool's own shell (its command line contained the string), killing the call (exit 255). Run servers with `run_in_background` and stop them by task or by the port's PID. (2026-10-20)
- **Playwright theme captures:** `add_init_script` runs before `documentElement` exists (wrap it in try), and the app transitions `color`/`background` for 250ms, so a screenshot taken right after flipping `data-mode` is mid-fade (white text on light). Add `no-transitions` to `<html>` around the flip (`hub/ui/mock/shoot.py`). (2026-10-20)
- **Never run the Hub suite serially; `| tail` hides that it is slow, not hung.** On 2026-10-20 a serial
  `pytest hub/tests/ -q | tail -8` (8758 tests) had done ~4000 after 47 minutes, about 100 minutes in
  all, and looked hung because tail prints nothing until the end. `-n auto --dist loadfile
  --timeout=300 --timeout-method=thread` (CI's flags) took 11m44s. Under it,
  `test_project_checks_gate.py::test_asking_without_a_result_starts_a_run_and_answers_at_once`
  failed once and passed alone (21/21). (2026-10-21)

## 2026-10-22 (interactive, brand identity)

- **The Hub never served `/favicon.ico`.** `serve_spa` (`hub/hub/main.py`, the `/{full_path:path}` fallback) answers every path outside `/assets` and `/api` with `index.html`, so anything in `hub/ui/public/` that the page links at the root is HTML in the Hub. Put page-linked files through Vite (`<link href="./src/assets/...">` in `hub/ui/index.html`) so they land hashed under `/assets/`. (2026-10-22)
- **`.gitignore` line 80 ignores `*.png` everywhere**, including a Vite-emitted PNG in `hub/hub/static/ui/assets/`: a PNG asset builds fine and is silently left out of the commit, so the committed bundle references a missing file. Use SVG, or `git add -f` it deliberately. (2026-10-22)
- **`hub/ui/mock` does not render on this machine:** `mock/fixtures/*.json` is gitignored and absent here (Vite: "Failed to resolve import ./fixtures/agents.json"). To preview a token or CSS change, drive the trial Hub (:8010) with Playwright and inject the CSS at runtime, or run the worktree's Vite dev server with `AW_DEV_HUB=http://127.0.0.1:8010`. (2026-10-22)
- **Removing a worktree whose `hub/ui/node_modules` is a junction:** run `cmd /c rmdir <worktree>\hub\ui\node_modules` (removes only the junction) BEFORE `git worktree remove`, so nothing can follow it into the main checkout's node_modules. (2026-10-22)
- **`hubVisualLanguage.test.ts` refuses any raw hex in a component**, including an SVG mask's `#fff`/`#000`. Mask luminance is not colour: write `white`/`black`. (2026-10-22)

- **A bash heredoc piped into `py -3.11 -` mangles non-ASCII.** Python decodes that stdin with the
  console codepage, so an em dash in a literal became `â€”` and was stored that way in a vault
  source name (no UI route deletes a vault source). Keep heredoc'd Python ASCII-only, or write the
  script to a file and run it. (2026-10-22)
- **Spec phase routes live under `/api/v1/projects/{id}/project/…`** (the spec router's prefix is
  `/project`): `…/project/documents/propose?path=`, `…/project/documents/phase?path=&to=`. Without
  the extra `/project` they answer 404 `Not Found`, which reads like a wrong id. Approving over gaps
  needs `{"approve_anyway": true}` in the body, not the query. (2026-10-22)
- **A throwaway Hub for screenshots or drives:** `cd hub && DATABASE_URL=sqlite+aiosqlite:///<abs
  path>.db AW_BOOTSTRAP_API_KEY=aw_live_<32 hex> py -3.11 -m uvicorn hub.main:app --port 8012`
  migrates a fresh database on start and serves the committed bundle; register a testbed folder
  with `POST /api/v1/projects/open {"path": …}`. The app's theme is `html[data-mode]`, flipped by
  the top-bar button whose title ends in "mode" (prefers-color-scheme is not read). (2026-10-22)
- **A docs image under `docs/assets/screenshots/` needs `.webp`.** `.gitignore` ignores
  png/jpg/webp everywhere and negates only `docs/assets/screenshots/*.webp`. (2026-10-22)

## 2026-10-23 (interactive, mender build)

- **`git worktree add` into the session scratchpad fails "Filename too long"** (openspec archive paths exceed MAX_PATH under `AppData\Local\Temp\claude\...`). Put worktrees at `.claude/worktrees/<short>`; the `docs` one works.
- **A task outside any loop is evidence-governed: approval merges its accepted evidence commit, not its branch tip** (`task_integration.evidence_governs`, rule 1). Only a documentless loop's task with no requirement link merges `agentweave/task/<id>`'s tip. A drive that commits on the task branch of a plain task gets `NOTHING_TO_MERGE`, not the skip it meant to provoke.
- **`GET /tasks/{id}/integrations` is oldest first.** `[-1]` is the newest; `[0]` read the approval-time row and looked like a wrong outcome.
- **Haiku 4.5's catalog id is `claude-haiku-4-5-20251001`**; `claude-haiku-4-5` is refused by `POST /agents` / the Manager PATCH.
- **`e2e.py hub-up`'s log (`%TEMP%\agentweave-hub-<port>.log`) appends across runs**: grep the *last* `Started server` block, or the first match names an earlier run's checkout.
- **Running the full Hub suite while a drive or `npm run build` runs** fails `test_copilot_acp_refusal_continuation::test_the_continuation_uses_the_remaining_deadline` and `test_mcp_announce::test_wait_returns_soon_after_the_announce_arrives_during_it` (timing); both pass alone. The trial Hub `:8010` also stopped answering (curl HTTP 000) under that load and recovered after.
- **A Python `write_text` edit on Windows leaves CRLF in the working copy**; git warns "CRLF will be replaced by LF" and commits LF (checked: `git show HEAD:<file> | grep -c $'\r'` = 0). Harmless, but the warnings are noise, not churn.
- **A new Overview hook must be mocked in `overviewPage.test.tsx` and `taskCountIsTheLedgersOwn.test.tsx`** too (they mock every hook; an unmocked `useQuery` throws "No QueryClient set").

## 2026-10-23 (day sweep, Checkpoints x Accounting)

- **Copilot's context meter is its own count, not the provider's usage.** A Copilot provider runner on a stub that reports `input_tokens: 190000` per call reads ~40K / 128K in the meter (`usage_update`), and never compacts. To reach Copilot's own compaction (at 80%) and a near-window reading at zero spend, send operator messages of just under the **10,000-character** cap on `/agent/trigger` (anything longer is a 422) into one conversation of a stub agent. About 10 messages of 9,990 characters took one from 35K to 104K and compacted it (`scripts/drive/s1023_ck_fill.py`). (2026-10-23)
- **A stub that numbers its tool calls by step loops on Copilot.** A variant whose steps read 170 KB files (Copilot saves large output to a temp file and the context never grows) made 2,660 requests in 8 minutes and never finished, because the `toolu_<step>` ids repeated. Stop the run with `POST /projects/{p}/agent/{name}/stop`. (2026-10-23)
- **Real Copilot turns are drivable at home** (the operator's licensed account, since 2026-10-19): a `cli: copilot`, `model: claude-haiku-4.5` runner charged 5.51 AI credits and 0.33 premium requests for one task turn. The day log's 2026-10-23 iteration 3 line "Codex/Copilot plans are undrivable" was wrong for Copilot; only Codex is undrivable. (2026-10-23)

## 2026-10-23 (interactive, brand motion and sound)

- **A refused connect on Windows takes 2 s for `127.0.0.1` and 4 s for `localhost`** (two addresses, each retried). `urlopen` of a port nobody holds is therefore a 4 s wait, whatever its timeout says; probe with `socket.create_connection(("127.0.0.1", port), timeout=0.3)` first (`cli._hub_port_accepts`). Measured 2026-10-23.
- **A CLI test that touches a real local port passes here and fails on CI**, because the operator's Hub holds `:8000` on this machine and CI's runners have nothing listening. `tests/conftest.py` now forces `_hub_port_accepts` to answer no; a test that simulates a running Hub patches it to yes. To reproduce CI locally, a pytest plugin forcing the probe closed works (`-p` with an autouse fixture). (2026-10-23)
- **pywebview starts in private mode by default** (`webview.start(private_mode=True)`): the window's localStorage is thrown away on close, so every saved preference resets on each launch. Pass `private_mode=False, storage_path=...` (`cli._app_window_storage`, folder `~/.agentweave/hub/app-window`). (2026-10-23)
- **The app window's origin is `http://localhost:<port>`**, not `127.0.0.1` (the launch URL says localhost), so its localStorage is keyed by `localhost:<port>`. (2026-10-23)
- **Tailwind drops a class in a CSS `@layer` when the source only assembles its name at runtime** (`aw-loading-thread--${size}`): the rule silently never applies. Write the full class names out in the source. (2026-10-23)
- **Window captures with `Graphics.CopyFromScreen` grab whatever window covers the target** (it captured the operator's browser once; deleted). `SetForegroundWindow` is refused by Windows' foreground lock. Use `user32.PrintWindow(hwnd, hdc, 2)` (PW_RENDERFULLCONTENT): it renders the window's own pixels, WebView2 included. Find the window by owning PID with ctypes `EnumWindows`, never by title (the operator's app is also titled AgentWeave). (2026-10-23)
- **In a worktree, `import agentweave` resolves to the main checkout** (the editable install points there): run with `PYTHONPATH=src`. To make a launched Hub serve the worktree's UI bundle too, `PYTHONPATH=src;hub` (the `hub` package resolves to the worktree's `hub/hub`). (2026-10-23)
- **The trial Hub `:8010` writes spec documents into the main checkout**, because this repo is registered there at the repo root. Once master tracks a spec, a trial-Hub content write leaves that tracked file modified in the main checkout (enough to make `arm-cycle.ps1` skip a window). Copy it into the branch, then `git checkout -- <file>` in the main checkout before merging. (2026-10-23)
- **With the main checkout on master, the operator's `:8000` Hub integrates approved work straight onto local master** (its loop merges into the checkout's current branch): 11 "Integrate approved work" / "Auto-snapshot" commits appeared on local master on 2026-10-23 19:23-19:57, unpushed. Check `git log origin/master..master` before pushing master. (2026-10-23)
- **Karplus-Strong at a low sample rate is out of tune**: the delay line is a whole number of samples, so at 22.05 kHz D5/E5 came out ~20-24 cents off. Correct with `playbackRate = f / (sampleRate / N)`, or render at 44.1/48 kHz. Offline WebAudio renders of the same code are not byte-identical between runs (convolver/compressor); pin the committed files' hashes rather than expecting reproducible bytes. (2026-10-23)
- **`scripts/drive/uiharness.Judge` refuses `:8000` and `:8010`**, and `npx vite --port N` listens on IPv6 `localhost` only: point drives at `http://localhost:N`, not `127.0.0.1:N` (ERR_CONNECTION_REFUSED). (2026-10-23)
- **A Bash-tool heredoc holding a long Python payload with mixed quotes failed to parse** ("unexpected EOF while looking for matching `''") and ran nothing, not even the `mkdir` before it. Write such scripts with the Write tool and run the file. (2026-10-23)

## 2026-10-23 (interactive, sounded notifications)

- **In pywebview's WebView2 window, `document.hasFocus()` stays `true` while the window is minimised** (and the page's own `focus`/`blur` events do not follow the host window), so a page cannot tell from the DOM that it is behind. Ask the OS: `GetForegroundWindow()`, compared by owning PID (`cli._foreground_is_ours`, through the window's `js_api` bridge). Measured over CDP on a minimised scratch window, 2026-10-23.
- **A page's `AudioContext` in pywebview's WebView2 starts `suspended` until the operator clicks**, while a context made from `evaluate_js` reads `running` (ExecuteScript counts as a gesture), so test autoplay from a page script or CDP `Runtime.evaluate` with `userGesture: false`. `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--autoplay-policy=no-user-gesture-required` makes it `running`; the variable's arguments are merged with pywebview's own (`--disable-features=ElasticOverscroll` and the rest all appear on the browser's command line). (2026-10-23)
- **App windows that share a storage folder share one WebView2 browser process, and a second window's browser arguments are ignored.** With the operator's app open (`~/.agentweave/hub/app-window`), a scratch launch's `--remote-debugging-port` and autoplay flag never applied. A drive that needs its own arguments runs the CLI with `USERPROFILE`/`HOME` pointed at a testbed folder. The operator's own app takes a new argument only on a launch with no app window already open. (2026-10-23)
- **`git worktree remove --force` (git 2.49.0.windows.1) follows a directory junction inside the worktree and deletes the target's contents.** The `:8000` Hub's task-worktree cleanup emptied the main checkout's `hub/ui/node_modules` twice in one evening through an agent's `node_modules` junction (F1038). Until that is fixed, expect `npm ci` in `hub/ui` after the Hub's flow tasks run; never junction a task worktree's `node_modules`. (2026-10-23)
- **pywebview's `js_api` survives `window.load_url`**: the object passed to `create_window(js_api=...)` with the splash's HTML is still `window.pywebview.api` on the app's URL. Public methods are exposed; names starting with `_` are not. `window.set_title` works from a js_api call's thread. (2026-10-23)

## 2026-10-27 — restarting :8000 from a PowerShell one-liner

- **A `py -3.11 -c "..."` with nested quotes inside a PowerShell command line breaks on `*`,
  `\"` and `$`, and the rest of the line still runs.** A backup written that way failed with
  "The term '*' is not recognized" and the same line then stopped and restarted `:8000` with no
  fresh backup (migration 0149 ran fine, but unprotected). Put the backup in a script file that
  exits non-zero unless `pragma integrity_check` is `ok` and no run is `running`, and make the
  restart script stop on that exit code (`$LASTEXITCODE`), never chain it with `;`. *(2026-10-27)*

## 2026-10-31: the Hub suite started by `Start-Process -WindowStyle Hidden` fails on git, not on the code

Full Hub suite, detached that way, `-n 6`: 103 failed, 92 errors, nearly all `git init` returning 3221225794 (0xC0000142, a process that could not initialise), from about 86% on. The same tests split in two foreground runs at `-n 8` passed 9448 with none failing. Why 0xC0000142 fired was not established. A foreground command also dies at the tool's 10-minute limit, so run the suite in two halves (`ls tests/test_*.py | awk 'NR%2==1'`, then `==0`), about 5.5 minutes each.

## 2026-12-03: `cmd //c rmdir "<junction>"` from Git Bash does not unlink the junction

Git Bash rewrites the arguments (`cmd //c mklink /J …` answers "Invalid switch" the same way). With `2>/dev/null` the failure is silent, and a following `git worktree remove --force` deletes main's `hub/ui/node_modules` through the junction (F1223). To unlink a junction, use PowerShell `(Get-Item <path>).Delete()` or `cmd /c rmdir <path>` *from PowerShell*. Better: `py -3.11 scripts/remove_worktree.py <path>`, which unlinks first. A hook refuses bare `git worktree remove` since 2026-12-03. Measured the same day: `rm -rf`, `Remove-Item -Recurse` (PS 5.1), `rmdir /s`, `shutil.rmtree` and `git clean -fdx` do *not* follow a junction here; only `git worktree remove` does. If `eslint` is "not recognized", restore with `npm install --no-save` in main's `hub/ui`. `npm ci` fails while any vite holds `@esbuild/win32-x64/esbuild.exe`.

## 2026-12-04: a Hub that "loads, then everything disappears" has lost its listener, not its database

- **Python 3.11's proactor loop closes the listening socket on any accept `OSError`**, and `WinError 64` fires when a client resets mid-accept (the app window cancelling requests on load). The process lives on with its open SSE connections, so it looks alive. Check `netstat -ano -p tcp | grep '127.0.0.1:8000 .*LISTENING'` first. Fixed by `hub/hub/proactor_accept.py` (F1226).
- **To see a `:8000` Hub's log**, the detached launch sends it to DEVNULL: run `py -3.11 -m agentweave --no-detach` from `~` (never the repo root). It still opens the app window.
