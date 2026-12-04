# Does a newer OpenCode stream a command's output over ACP? — spike OCFR-11

Recorded 2026-12-04 (Windows 11) with `record_acp.py printing`, unmodified, from the OCFR-4
branch (`acp-*.jsonl` there; the scenario is a command printing `tick <i>` every second for 150 s),
each OpenCode installed side by side under `testbed/scratch/` and put first on `PATH` for the run.
The OpenCode the Hub resolves (`@opencode/cli` 2.4.4 on the global npm prefix) was not touched.
Same throwaway Hub-shaped home as the other recordings (every permission `ask`, the repository's
config off), on the free `opencode/big-pickle`.

| File | OpenCode | Longest gap while printing | Streams? |
|---|---|---|---|
| `acp-printing.jsonl` (OCFR-4 branch) | `@opencode/cli` 2.4.4, the newest release | 150.2 s | no |
| `acp-printing-0.0.0-dev-1395.jsonl` | `@opencode/cli` 0.0.0-dev-1395, the newest build (2026-12-04 07:23 UTC) | 150.6 s | **no** |
| `acp-printing-1.19.6.jsonl` | `opencode-ai` 1.19.6, the 1.x line's newest | 56.8 s (once; otherwise ~1 s) | **yes** |
| `acp-printing-1.19.6-run2.jsonl` | `opencode-ai` 1.19.6, again | 1.1 s | **yes** |

- **No release is newer than 2.4.4** (`npm view @opencode/cli dist-tags`: `latest` 2.4.4, released
  2026-12-03; https://github.com/anomalyco/opencode/releases/tag/v2.4.4). Its notes and the 137
  commits on `dev` since name no ACP streaming change, only shell output storage
  (#67159, #67931, #68042).
- **0.0.0-dev-1395 does not stream.** Line 22 answers the permission at t=6.2 s; nothing arrives
  until line 23 (t=156.8 s, a bare `in_progress`), and line 24 (`completed`) carries all 150
  ticks at once. On this build the model reaches `shell` only through code-mode `execute`
  (lines 17, 21: `tools.shell(...)` in `rawInput.code`); asked to call `shell` directly, it still
  went through `execute`, with the same 150.7 s gap (not kept).
- **1.19.6 streams.** The tool is `bash` (line 15). From line 20 each `tool_call_update`
  `in_progress` carries `content` with the output so far, about one per second, and line 115
  (`completed`) holds all 150 ticks. In the first run one gap of 56.8 s (lines 25→26, ticks 6→62)
  came and went once; run 2 streamed 150 updates (lines 18–167, then `completed` at 168) with no
  gap over 1.1 s. The 1.x line is still published (`opencode-ai`, 1.19.6 on 2026-11-17) but it is
  a separate package with an older config schema.
- Upstream: https://github.com/anomalyco/opencode/issues/62173 (open) — "running shell output is
  no longer streamed on in_progress tool_call_update (regression from v1.18)", traced to the 2.0
  rewrite moving live output into the core Shell service, which the ACP bridge never reads. Fix:
  https://github.com/anomalyco/opencode/pull/62191 (open since 2026-11-05, not merged, not in
  dev-1395). Related: https://github.com/anomalyco/opencode/issues/67491 (open, background-shell
  completion over ACP); the original 1.x streaming was
  https://github.com/anomalyco/opencode/pull/14079.
