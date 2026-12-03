# Recorded OpenCode behaviour

Recordings of the real OpenCode that `opencode-is-a-fourth-runner`'s tests replay (D9: each task
records what its own tests replay). Each file names the task that recorded it.

## `home-recording.json` — task `opencode-home-and-sign-in` (OCFR-3)

Recorded on **OpenCode v2.4.4** (Windows 11, 2026-12-03) by `record_home.py` in this directory:

```bash
py -3.11 -I hub/tests/fixtures/opencode/record_home.py            # about a minute
py -3.11 -I hub/tests/fixtures/opencode/record_home.py --no-network   # skips the model turns
```

Every probe runs in throwaway XDG homes under a fresh temporary directory (written as `<T>`); it
never reads or writes the user's own OpenCode home, and every key in it is fake. The model turns
use OpenCode's free `opencode/big-pickle`.

What it established, and what `hub/hub/opencode_home.py` relies on:

- **D7, a repository's config is kept out by `OPENCODE_DISABLE_PROJECT_CONFIG=1`** (`repo_config`).
  With it, `debug config` lists only the home's config layer, the build agent's permissions carry
  none of the repository's rules, a turn asked to write is refused under the home's `"*": "ask"`
  (a non-interactive run auto-rejects), and the repository's `.opencode/plugin/` does not load.
  Without it, the repository's `opencode.json` (`edit`/`bash` allow) let the write through and the
  plugin loaded.
- **D7 honoured: the Hub still wins through `OPENCODE_CONFIG_CONTENT`.** That variable is
  OpenCode's last config layer (`honoured_with_content`): with the repository layer on, its
  `"*": "ask"` comes after the repository's allows, and the write is refused again. The
  repository's plugin loads, as honouring means.
- **Running any OpenCode command inside a repository loads that repository's plugin**, `auth list`
  included (`auth_in_repo_project_on`). The Hub's reads of the user's sign-ins therefore run in a
  Hub-owned directory with `OPENCODE_DISABLE_PROJECT_CONFIG=1`.
- **The four XDG variables keep the user's own config out** (`user_setup`): pointed at a Hub
  home, the user's config directory (an extra MCP server, a plugin, allow-all) is not a source.
- **D6, `{env:NAME}` in a provider entry supplies the key** (`env_key`): a provider whose
  `options.apiKey` is `{env:AW_PROBE_KEY}` sent `Bearer <that variable's value>`, and no file in
  the home held the value afterwards. So a Hub-set provider is written as `{env:<api_key_var>}`.
- **D6, sign-ins round-trip with `auth export` / `auth import`** (`credentials`). Export prints
  `[{id, integrationID, label, active, value: {type: "key"|"oauth"|"external", ...}}]`; import
  reads that from stdin. Import **merges and skips an id already present** (a rotated key is not
  replaced, an empty import removes nothing), so the Hub's copy first logs out every credential
  the agent's home holds (`auth logout <integration> <id>`) and then imports the user's export.
- **Reading the user's sign-ins changes no config or credential**, but OpenCode's own server
  appends its log and touches its database's WAL when it opens a data directory
  (`read_by_hub.user_data_files_changed`). The Hub reads with only `XDG_DATA_HOME` pointing at
  the user's data; config, state and cache are Hub-owned scratch, so the user's config and
  plugins are neither read nor run.
- OpenCode drops a config key it does not know without an error, so the Hub's config keys are
  pinned by tests rather than trusted to fail loudly.

## `acp-*.jsonl` — task `acp-transport` (OCFR-4)

Recorded on **OpenCode v2.4.4** (Windows 11, 2026-12-03) by `record_acp.py` in this directory:

```bash
py -3.11 -I hub/tests/fixtures/opencode/record_acp.py [scenario ...]   # all: about 8 minutes
```

Each scenario runs `opencode acp` in a throwaway XDG home configured as the Hub configures an
agent's (every permission `ask`, compaction on, the repository's config off), on the free
`opencode/big-pickle`. Each line is `{"dir": "send"|"recv", "t": <seconds>, "msg": <JSON-RPC>}` in
wire order; the workspace is `<WS>`, the temporary root `<T>`. `acp-summary.json` holds what each
scenario established. `hub/tests/test_opencode_acp.py` replays them through `opencode_acp.run_turn`.

What they established, and what `hub/hub/opencode_acp.py` relies on:

- **`tool_allowed` / `resume`**: a write raises `session/request_permission` with options `once`,
  `always`, `reject` (kinds `allow_once`, `allow_always`, `reject_once`); `usage_update {used,
  size, cost: {amount, currency}}`; the prompt result's `usage` is the prompt's own (`inputTokens`
  excludes `cachedReadTokens`; `totalTokens` is the context used). `session/load` in a new process
  replays the history as `session/update`s, then the session continues. A missing session is
  `-32602 "Invalid params: session not found: <id>"`.
- **`tool_rejected` (D5)**: answering `reject` fails the tool and ends the prompt
  `stopReason: cancelled`; a follow-up `session/prompt` in the same session continues the work
  (`end_turn`). So the Hub follows a refusal-cancelled prompt once, in the same run.
- **`cancel`**: `session/cancel` during a running command ends the prompt `cancelled` within 0.1 s.
- **`printing`**: a command printing a line every second for 150 s sent **no message at all**
  until it ended (longest gap 150 s), and its output arrived once, in the closing update. OpenCode
  v2.4.4 does not stream a command's output over ACP.
- **`compaction`**: `/compact` sends `session_info_update` with `_meta["opencode/compaction"]`
  `{status: started|completed, reason: manual}` (automatic compaction reports `reason` other than
  `manual`, unrecorded).
- **`subagent` / `subagent_allowed`**: OpenCode's `subagent` tool (kind `think`) asks permission,
  then returns at once ("working in the background (sessionID: ...)", `rawOutput.metadata.status:
  running`). The child's calls arrive in the parent session with `_meta["opencode/child-session"]`
  and a `<child session id>:` call id; its permission request can arrive **after the parent's
  prompt answered**. Refused, the child stops and nothing more arrives; allowed, the child works and
  the parent then continues by itself with no prompt and no closing message. No ACP message reports
  that a background sub-agent finished (nor does `session/list`, probed by hand).
- **`mcp`**: over ACP, OpenCode starts the MCP servers `session/new` names in `mcpServers`
  (stdio), **not** its config's `mcp` entry (which `debug config` parses but no ACP session
  starts); the server inherits the process environment. The model reaches its tools through
  OpenCode's code-mode `execute` tool, writing `tools.agentweave.<tool>(...)`, and the call is one
  `session/request_permission` for `execute` (kind `other`) with the code in `rawInput.code`.
  Code naming OpenCode's own `automation` namespace ran a shell command that asked no further
  permission. A config `instructions` file reaches the model; with `OPENCODE_DISABLE_PROJECT_CONFIG`
  the workspace's AGENTS.md does **not**.
- **`provider_error`**: `session/set_config_option {configId: "model"}` selects a model (read back
  in `configOptions`); a provider's refusal is a `session/prompt` error `-32000` with `data: {}`
  and only a message ("Authentication required: ..."). A quota refusal could not be provoked on
  the free models; the replay test feeds the same shape with a quota message.
