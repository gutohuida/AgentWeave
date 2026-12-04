# Recorded OpenCode behaviour: `opencode serve`

A section of this directory's `README.md` (on OCFR-4's branch, not yet merged when this was
written); kept as its own file so the two branches do not both add `README.md`. Fold it in once
both have landed.

## `serve-*.jsonl` — spike OCFR-8 (prerequisite of OCFR-4)

Recorded on **OpenCode v2.4.4** (Windows 11, 2026-12-04) by `record_serve.py` in this directory:

```bash
py -3.11 -I hub/tests/fixtures/opencode/record_serve.py [scenario ...]       # printing: ~3 minutes
py -3.11 -I hub/tests/fixtures/opencode/record_serve.py --analyse            # summary from the files
RECORD_SECONDS=10 py -3.11 -I hub/tests/fixtures/opencode/record_serve.py    # a dry run
```

Each scenario runs `opencode serve --hostname 127.0.0.1 --port 4917` in a throwaway XDG home
configured exactly as `record_acp.py` configures one (as the Hub configures an agent's: every
permission `ask`, compaction on, `OPENCODE_DISABLE_PROJECT_CONFIG=1`), on the free
`opencode/big-pickle`. It never touches the user's own OpenCode home. Each line is
`{"dir": "send"|"resp"|"recv", "t": <seconds since spawn>, "msg": ...}` in receive order: `send`
and `resp` are the recorder's HTTP calls and their answers, `recv` one server-sent event from
`GET /api/event` (`{"event", "id", "data"}`, `data` parsed). The temporary root is `<T>`, the
workspace `<WS>`, the server's password `<PASSWORD>`. `serve-summary.json` holds what each
scenario established.

What `printing` established (the same steady printer as `acp-printing`, a line a second for 150 s):

- **The API.** `opencode serve` prints `server listening on ...` and `server password <p>`; every
  `/api/*` route takes HTTP Basic `opencode:<p>` (a Bearer token is refused). `GET /openapi.json`
  is the schema. The recorder used `POST /api/session` (`{model: {providerID, id}, location:
  {directory}}`), `POST /api/session/{id}/prompt` (`{text}`, answered at once with the inbox
  item: the turn runs asynchronously), `POST /api/session/{id}/permission/{per_id}/reply`
  (`{decision: once|always|reject}`), and `GET /api/shell/{sh_id}` / `GET
  /api/shell/{sh_id}/output?cursor=<byte offset>`. A turn ends with
  `session.execution.succeeded|failed|interrupted`.
- **SSE frames carry no `event:` field**: the type is `data.type`, the payload `data.data`. An
  empty `data:` frame arrives every 15 s as a keepalive (lines 49, 62, ... 166).
- **The event stream does not stream a command's output either.** After `shell.created` and one
  `session.tool.progress` (line 44, t=6.672, `metadata: {shellID}` only), nothing but keepalives
  arrives until `shell.exited` (line 171, t=156.797): **150.1 s** without a typed event. The
  output arrives once, whole, in `session.tool.success` (line 172, `content[0].text`).
- **The output is readable while it is produced, by pulling.** `GET /api/shell/{sh_id}/output`
  from the last `cursor` returned 5 new ticks every 5 s throughout the run (30 polls with output,
  first at line 48, t=11.672). The shell's id comes from `shell.created`
  (`data.data.info.id`, and `info.metadata.callID` names the tool call).
