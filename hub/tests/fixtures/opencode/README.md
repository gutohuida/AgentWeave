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
