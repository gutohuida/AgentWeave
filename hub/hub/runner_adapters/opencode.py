"""The OpenCode adapter (`opencode-is-a-fourth-runner`, D1): one RPC transport, `opencode acp`, run
in the agent's Hub-owned OpenCode home (`opencode_home`, D2-D4).

The turn itself is `opencode_acp.run_turn`, which reuses `copilot_acp`'s ACP client; the home,
its config and the sign-ins are prepared by the trigger before the `Run` row exists
(`agent_trigger._prepare_opencode_turn`). OpenCode has no stream transport. `opencode_acp` and
`opencode_home` are imported inside the members that call them where they would load more than
this package may (design D1 of `each-runner-cli-is-one-adapter`).

The one-shot members serve the Hub's background calls, which task `background-calls` builds;
until then an OpenCode runner cannot serve one, and says so (`one_shot` raises
`FileNotFoundError`, which every caller turns into its own "could not spawn" outcome).
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

from ..codex_appserver import TurnOutcome
from .base import (
    AccessAxes,
    LaunchVerdict,
    RpcCallbacks,
    RpcTransport,
    RpcTurnRequest,
    RunnerAdapter,
    StreamTransport,
)
from .one_shot import WorkerUsage

#: How OpenCode names the Hub's tools to its model (recorded, `acp-mcp.jsonl`): inside its
#: `execute` tool's code, as `tools.agentweave.<tool>(...)`.
OPENCODE_MCP_TOOL_PREFIX = "tools.agentweave."
_XDG_VARIABLES = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")


def _request_label(subject: Mapping[str, Any]) -> str:
    return str(subject.get("tool_name") or "an OpenCode request")


class OpenCodeAcpTransport(RpcTransport):
    """OpenCode's RPC transport: an ACP peer the Hub drives (`opencode_acp.run_turn`)."""

    # OpenCode starts the servers `session/new` names, but the Hub's tool server announces itself
    # only when called; the run is told the surface the trigger described before spawn.
    tests_mcp_before_first_prompt = False
    # The stable context is a file the Hub-written opencode.json names under `instructions`
    # (recorded: it reaches the model; the workspace's AGENTS.md does not, with the repository's
    # config off), rewritten at every launch.
    instruction_channel = "opencode.json instructions"
    # `usage_update.size`, the window of the model the session runs (FR-9).
    context_window_source = "reported"
    session_cli = "opencode"

    def posture_for(self, permission_mode: Optional[str]) -> Optional[str]:
        from .. import copilot_acp

        return copilot_acp.posture_for(permission_mode)

    def permission_card_label(self, method: str, subject: Mapping[str, Any]) -> str:
        return _request_label(subject)

    def refusal_label(self, method: str, subject: Mapping[str, Any]) -> str:
        return _request_label(subject)

    def workspace_verdict(
        self, method: str, subject: Mapping[str, Any], workspace: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        # Worked out inside the turn, before the card is requested -- read here, never recomputed.
        verdict = subject.get("workspace_verdict")
        return verdict if isinstance(verdict, dict) else None

    async def run_turn(self, req: RpcTurnRequest, cb: RpcCallbacks) -> TurnOutcome:
        from .. import opencode_acp, opencode_home

        command = opencode_home.opencode_command()
        if not command:
            raise FileNotFoundError(
                "OpenCode isn't installed on this computer. Install OpenCode "
                f"{opencode_home.MIN_VERSION_TEXT} or newer from opencode.ai, then try again."
            )
        if req.cli:
            command = [req.cli]
        return await opencode_acp.run_turn(req, cb, executable=command)  # type: ignore[return-value]


_RPC_TRANSPORT = OpenCodeAcpTransport()


class OpenCodeAdapter(RunnerAdapter):
    """OpenCode, over ACP in a Hub-owned home."""

    name = "opencode"
    binary = "opencode"
    display_name = "OpenCode"
    catalog_provider = "opencode"
    mcp_tool_prefix = OPENCODE_MCP_TOOL_PREFIX
    host_tool_note = (
        "OpenCode reaches these AgentWeave tools from inside its execute tool, as "
        "`await tools.agentweave.<tool>({...})`. Its own subagent tool starts an OpenCode "
        "sub-agent, not an AgentWeave agent; these AgentWeave tools are the only way to reach "
        "AgentWeave profiles or the operator."
    )
    # `None`: the Hub's MCP child inherits the run's environment (recorded, `acp-mcp.jsonl`).
    mcp_env_names = None
    # Its rows carry the ACP kinds Copilot's do (`workspace_writes.OPENCODE_WRITE_TOOLS` is the same
    # set), which `CopilotAdapter` already declares; each kind is declared by one adapter.
    write_tool_kinds: Mapping[str, str] = {}
    one_shot_takes_schema = False
    # RECORDED: with the repository's own config off, OpenCode does not read the workspace's
    # AGENTS.md (`acp-mcp.jsonl`), so the Hub puts the project's instructions into the context.
    reads_agents_md = False
    # DOCUMENTED: OpenCode compacts once a session's context overflows the model's input limit;
    # the Hub's checkpoint policy reads it as its own default point.
    compaction_percent = 95

    def launchability(self, agent: str, config: Mapping[str, Any]) -> LaunchVerdict:
        from ..opencode_home import launch_verdict

        try:
            return launch_verdict(config)  # type: ignore[return-value]
        except Exception as exc:  # noqa: BLE001 - a verdict must never raise
            return {
                "runner": "opencode",
                "cli": self.binary,
                "present": False,
                "authorized": False,
                "runnable": False,
                "reason": f"The Hub could not check OpenCode ({type(exc).__name__}: {exc}).",
            }

    def collaboration(
        self, flags: Optional[Sequence[str]], *, yolo: bool
    ) -> Tuple[bool, Optional[str]]:
        # Every OpenCode turn answers its requests over ACP, whatever its flags.
        return True, None

    def guard_env(
        self, proc_env: Optional[Dict[str, str]], config: Mapping[str, Any]
    ) -> Optional[Dict[str, str]]:
        # Always a full environment, with nothing of the user's OpenCode in it: the trigger then
        # points it at the agent's home (`opencode_home.run_env`, FR-4).
        base = proc_env if proc_env is not None else dict(os.environ)
        return {
            k: v
            for k, v in base.items()
            if not k.upper().startswith("OPENCODE_") and k.upper() not in _XDG_VARIABLES
        }

    def transport(
        self, flags: Optional[Sequence[str]], transport: Optional[str] = None
    ) -> StreamTransport | RpcTransport:
        return _RPC_TRANSPORT

    def stream_transport(self) -> Optional[StreamTransport]:
        return None

    def posture_at_rest(self, axes: AccessAxes, *, yolo: bool) -> str:
        from .. import copilot_acp

        return copilot_acp.posture_for(None, yolo=yolo)

    def one_shot(
        self,
        purpose: Literal["worker", "title"],
        *,
        model: Optional[str],
        prompt: str,
        output_schema_path: Optional[str] = None,
        system: Optional[str] = None,
        schema: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        raise FileNotFoundError(
            "OpenCode runners cannot serve the Hub's background calls yet "
            "(opencode-is-a-fourth-runner, task background-calls)."
        )

    def parse_one_shot(self, stdout: str) -> Tuple[Optional[str], WorkerUsage, Optional[str]]:
        return None, WorkerUsage(), "OpenCode one-shot calls are not built yet"
