# `sdk-printing.jsonl` — spike OCFR-10 (does the OpenCode SDK stream command output?)

Kept apart from `README.md` because that file is still on OCFR-4's unmerged branch; fold this in
as its `sdk-*` section when the two meet.

Recorded on **OpenCode v2.4.4** with **`@opencode/sdk` 2.4.4** (Node 24.14, Windows 11,
2026-12-04) by `record_sdk.py` in this directory:

```bash
py -3.11 -I hub/tests/fixtures/opencode/record_sdk.py                 # about 3 minutes
py -3.11 -I hub/tests/fixtures/opencode/record_sdk.py --sdk-dir D     # reuse an SDK install in D
py -3.11 -I hub/tests/fixtures/opencode/record_sdk.py --model opencode/big-pickle   # a real model
```

`record_sdk.py` npm-installs `@opencode/sdk` pinned to `opencode --version` into a fresh temporary
directory, copies `record_sdk.mjs` beside it and runs it with node. The SDK hosts OpenCode
**in-process** (no listener) in a throwaway XDG home configured as `record_acp.py` configures an
agent's: every permission `ask`, compaction on, `OPENCODE_DISABLE_PROJECT_CONFIG=1`. Nothing reads
or writes the user's own OpenCode home. The same 150-tick printer as `acp-printing.jsonl` runs.

**The model is scripted** (`scripted_model.py`): every free OpenCode model answered
`provider.free-limit` (429) on 2026-12-04 and this machine holds no sign-in. It is a local
OpenAI-compatible `/v1/chat/completions` that streams one call to OpenCode's `shell` tool and, once
the tool result comes back, says `DONE`. OpenCode itself runs the command, asks the permission,
and publishes every event; only the model's words are canned.

Each line is `{"dir": "recv"|"send"|"poll"|"note", "t": <seconds since the host was created>,
...}` in arrival order: `recv` holds the event exactly as `opencode.events.subscribe()` yielded
it, `send` an SDK call the driver made, `poll` a `shell.output` read the driver made every 5 s
while the shell ran. The workspace is `<WS>`, the temporary root `<T>`.

## What it established

- **The SDK's subscription is the serve stream.** `opencode.events.subscribe()` is
  `@opencode/client`'s `event.subscribe`: `GET /api/event`, parsed as `text/event-stream`
  (`@opencode/client` 2.4.4, `dist/chunks/contract-d9s8wkgw.js`, `event.subscribe` near line 1675
  and its `sse` reader near line 72). `@opencode/sdk` only runs the server's router in memory
  ("executes Server's assembled HTTP router in memory, opening no listener", its README), so
  it is the same route `opencode serve` exposes, minus the socket. It has one subscription, with an
  optional `types` filter and an `onActivity` callback that also fires on keepalive frames.
- **No event carries output while the command runs.** The shell starts at line 34
  (`shell.created`) and line 35 (`session.tool.progress`, `metadata: {shellID}`, its only progress
  report). Lines 36–43 are model-catalogue housekeeping at 2.2 s. The next event is
  `shell.exited` at line 73, t = 151.261: **the longest gap is 149.1 s (lines 43 → 73)** on a
  150 s printer. All the output arrives once, in `session.tool.success` (line 75). This matches
  the shell tool's source: it publishes `progress({shellID})` once and then waits for the job
  (`@opencode/core` 2.4.4, `dist/chunks/rpc-9w2x8hdn.js` near line 395).
- **But output can be pulled while it is produced.** `shell.created` names the shell
  (`sh_...`), and `opencode.shell.output({id, cursor})` (`GET /api/shell/{id}/output`) returns
  what it has printed since `cursor`: poll lines 44–72 and 74 each bring the next ~5 ticks
  (line 44 at t = 6.1: `tick 0`–`tick 4`; line 72 at t = 146.3: `tick 140`–`tick 145`). That route
  is part of the server, so `opencode serve` offers it too. A poll can return a cursor short of
  `size` (line 71) and the next poll resumes from it, so nothing is lost.
- Other things the stream carries that ACP did not show: `permission.asked` /
  `permission.replied` (lines 31, 33), `session.usage.updated` per step (lines 77, 87), and
  `session.execution.succeeded` as the turn's end (line 88).
