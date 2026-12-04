# `run-json-*.jsonl` — spike `OCFR-9`

Kept apart from this directory's `README.md`, which OCFR-4's branch extends with its `acp-*.jsonl`
section, so the two branches merge cleanly; fold it into that README once both have landed.

Recorded on **OpenCode v2.4.4** (Windows 11, 2026-12-04) by `record_run_json.py` in this directory:

```bash
py -3.11 -I hub/tests/fixtures/opencode/record_run_json.py [scenario ...]   # all: about 7 minutes
```

Each scenario runs `opencode run --format json --standalone --model opencode/big-pickle <prompt>`
in a throwaway XDG home configured as `record_acp.py` configures one (every permission `ask`,
compaction on, the repository's config off). The first line is `{"dir": "send", "t": 0, "argv":
[...]}`; every later line is `{"dir": "recv", "stream": "stdout"|"stderr", "t": <seconds since
spawn>, "raw": <the line as printed>}`, in arrival order, the temporary root written `<T>` and the
workspace `<WS>`. `run-json-summary.json` holds what each scenario established. Nothing replays
them yet: they decide OCFR-13's transport choice.

What they established:

- **`printing`** (`--auto`, so the command may run): the printer ran 150 s and stdout carried
  **nothing** from line 2 (`step_start`, t=4.9) to line 3 (t=155.9, longest gap **151.0 s**).
  Line 3 is the one `tool_use` event, `state.status: completed`, with the whole output (`tick 0`
  … `tick 149`) in `state.output`. Command output does **not** arrive as it is produced: this mode
  prints a tool only once it has finished. Event types seen: `step_start`, `tool_use`
  (completed/error only, never pending or running), `step_finish` (with `tokens` and `cost`),
  `text`.
- **`printing_logs`** (`--print-logs --log-level debug`): the same silence on stdout (lines 31→32,
  **151.6 s**), and stderr is silent too for that span (line 31 to the closing
  `Sent HTTP response … /api/event` at line 37). The log shows how `run` works: it spawns
  `opencode serve --stdio --port 0` and reads that server's `/api/event` stream, printing only
  finished parts. Whether that server's event stream itself carries a running command's partial
  output is not recorded here; it is the transport left to spike (`opencode serve`).
- **`printing_ask`** (the Hub's `"*": "ask"`, no `--auto`): every permission is **auto-rejected**
  ("This non-interactive run cannot ask the user for permission, so the request was rejected",
  `tool_use` `state.status: error`, lines 4, 11, 15, 19, 23), announced only as coloured prose on
  stderr (`! permission requested: shell (...); auto-rejecting`, lines 3, 10, 14, 18, 22). There is
  no way for a caller to answer a request: the choice is all-refused or `--auto` (everything not
  explicitly denied runs). The agent then tried OpenCode's `execute` code mode (line 7) and gave up.
- **Isolation**: even with every XDG variable redirected, the standalone server watches and loads
  the user's real `~/.claude/CLAUDE.md`, `~/.claude/skills` and `~/.agents/skills`
  (`printing_logs` lines 15–20). `record_acp.py` and the Hub-owned home (OCFR-3) redirect only XDG
  homes, so the same is presumably true of them.
