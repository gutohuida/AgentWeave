"""GitHub Copilot CLI driven through GitHub's Copilot SDK (`copilot-runs-through-its-sdk-with-a-
context-window-you-choose`, design D5-D9).

The SDK (`microsoft-copilot-sdk`, imported as `copilot`) is GitHub's supported client of the CLI's
headless JSON-RPC server. It is the one way into Copilot that both chooses a session's context
window (`inference.context_tier`) and leaves every permission request to the host (D0). This module
is the transport a Copilot runner set to `sdk` runs on; ACP (`copilot_acp`) stays as it is.

What is reused from the ACP path, unchanged (D5): the pure permission judge (`decide_permission`,
`workspace_verdict`, `permission_subject`), the call and server trackers, `CopilotEventMapper`,
`CopilotUsageLedger`, the per-agent `COPILOT_HOME` and its MCP config, and `QuietWatch`. SDK session
events carry the same Copilot event names ACP's raw-event subscription receives, so those reach the
mapper and the ledger as they are; the few the SDK reports differently (assistant text, tool calls, the plan,
the context window) are turned into the ACP update the mapper already reads.

One turn: resolve the installed CLI (the one ACP resolves) -> its version against
`SDK_MIN_CLI_VERSION` -> import the SDK -> start the client on that CLI over stdio (no runtime
download, D6) -> resume the stored session or create one, with `inference.context_tier` and no
`infinite_sessions` override (D7) -> `on_session` -> send the prompt -> map events until the
session is idle. Every failure before the prompt raises `CopilotSDKError` (an `AppServerError`, so
the executor's pre-spawn branch takes it); everything after returns a `TurnOutcome`.

Measured against the real SDK 2.0.5 and CLI 1.0.118 on 2026-12-01 (scratch install, not the
machine's CLI): permission requests reach the host handler for writes; `session.abort()` ends the
turn with `session.idle {aborted: true}`; `session.usage_info` reports `tokenLimit` (872,000 for
claude-haiku-5.5 on `long_context`); `session.usage_checkpoint.totalNanoAiu` is cumulative within
the process; a missing session's resume fails `-32603 "Session not found"`; MCP servers start with
the first prompt, not at `create_session`. CLI 1.0.98 speaks SDK protocol 3 and is refused by the
SDK's own handshake, which is why the gate below exists.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import run_secrets
from .codex_appserver import AppServerError
from .copilot_acp import (
    ALLOW,
    ASK_OPERATOR,
    CANCEL_GRACE_SECONDS,
    COPILOT_RAW_EVENTS,
    COPILOT_TURN_CONTEXT_HEAD,
    GITHUB_MCP_SERVER_NAME,
    POLL_SECONDS,
    SPEC_TURN_EXCLUDED_TOOLS,
    UNRETRYABLE_ERROR_KINDS,
    CallFacts,
    CopilotEventMapper,
    TurnOutcome,
    _is_subagent,
    _mode_name,
    decide_permission,
    hub_server_reports,
    permission_subject,
    posture_for,
    track_call,
    track_servers,
    workspace_verdict,
)
from .copilot_home import MCP_CONFIG_NAME, PRECEDENCE_STATEMENT
from .copilot_probe import parse_version, resolve_copilot_executable
from .copilot_usage import CopilotUsageLedger
from .model_catalog import FULL_ACCESS_PERMISSION_MODE
from .quiet_turns import loop_clock
from .runner_events import (
    ContextUsageSample,
    RunEvent,
    diagnostic_event,
    error_event,
)
from .subprocess_windows import no_console_kwargs

if TYPE_CHECKING:
    from .runner_adapters.base import RpcCallbacks, RpcTurnRequest

logger = logging.getLogger(__name__)

#: The oldest Copilot CLI the SDK transport runs on (D6). `microsoft-copilot-sdk` speaks protocol 4
#: only, which CLI 1.0.98 does not (it reports 3: measured 2026-12-01); the oldest SDK the
#: dependency range admits, 2.0.3, was published against CLI 1.0.116 (its `_cli_version.py`), so
#: that is the version this transport promises to work with.
SDK_MIN_CLI_VERSION = "1.0.116"

#: What an SDK session is stored as (D2), so ACP never resumes it and it never resumes ACP's.
SDK_SESSION_CLI = "copilot-sdk"

#: The window a turn asks for until the profile and conversation choose one (D4): the long tier.
DEFAULT_CONTEXT_TIER = "long_context"
CONTEXT_TIERS = ("default", "long_context")

#: How long `copilot --version` may take.
VERSION_PROBE_TIMEOUT_SECONDS = 30.0

CLI_TOO_OLD = "copilot_cli_too_old"
SDK_UNAVAILABLE = "copilot_sdk_unavailable"

#: The SDK's tool names, by the ACP `kind` the mapper labels and categorises them with.
_TOOL_KINDS: Dict[str, str] = {
    "powershell": "execute",
    "bash": "execute",
    "shell": "execute",
    "read_powershell": "execute",
    "write_powershell": "execute",
    "read_bash": "execute",
    "write_bash": "execute",
    "create": "edit",
    "edit": "edit",
    "str_replace_editor": "edit",
    "apply_patch": "edit",
    "view": "read",
    "read": "read",
    "grep": "search",
    "glob": "search",
    "rg": "search",
    "web_fetch": "fetch",
    "fetch": "fetch",
}

#: An SDK permission request's `kind`, by the ACP `toolCall.kind` the judge reads.
_PERMISSION_KINDS: Dict[str, str] = {
    "shell": "execute",
    "write": "edit",
    "read": "read",
    "url": "fetch",
    "mcp": "other",
}

_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")


class CopilotSDKError(AppServerError):
    """An SDK turn that could not start. `error_code` is the run's error code (D6)."""

    def __init__(self, message: str, *, error_code: Optional[str] = None) -> None:
        self.error_code = error_code
        super().__init__(message)


# --- The installed CLI (D6) -----------------------------------------------------------------------


def cli_too_old_message(installed: Optional[str]) -> str:
    shown = installed or "(unknown version)"
    return (
        f"Copilot CLI {shown} is older than {SDK_MIN_CLI_VERSION}, the oldest version the SDK "
        "transport runs on. Update it with `copilot update` or npm, or set this runner's "
        "transport to ACP."
    )


def cli_version_supported(version: Optional[str]) -> bool:
    parsed = parse_version(version)
    minimum = parse_version(SDK_MIN_CLI_VERSION)
    return parsed is not None and minimum is not None and parsed >= minimum


async def installed_cli_version(executable: Path, env: Optional[Dict[str, str]]) -> Optional[str]:
    """`copilot --no-auto-update --version`'s dotted version, or None when it printed none. Raises
    `OSError` when the executable cannot be run.

    `--no-auto-update` because the SDK starts the server with it: without it the CLI hands off to
    an update it downloaded itself, and reports that one (measured 2026-12-01: 1.0.118 without the
    flag, 1.0.91 with it, from the same executable, whose server then spoke protocol 3)."""
    proc = await asyncio.create_subprocess_exec(
        str(executable),
        "--no-auto-update",
        "--version",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL,
        env=env,
        **no_console_kwargs(),
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), VERSION_PROBE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        raise
    found = _VERSION_RE.search(out.decode("utf-8", "replace"))
    return found.group(1) if found else None


# --- The SDK (D8) ---------------------------------------------------------------------------------


def import_sdk() -> Any:
    """The SDK's names this transport uses, or `ImportError`. One seam, so a test can stand a fake
    client in for the real one."""
    import copilot
    from copilot import CopilotClient, RuntimeConnection
    from copilot.rpc import PermissionDecisionApproveOnce, PermissionDecisionReject

    class _Sdk:
        module = copilot
        client = CopilotClient
        runtime = RuntimeConnection
        approve_once = PermissionDecisionApproveOnce
        reject = PermissionDecisionReject

    return _Sdk


def make_client(sdk: Any, *, executable: Path, env: Dict[str, str], cwd: str) -> Any:
    """A client on *executable* over stdio: never the SDK's in-process default, which loads a
    runtime the SDK downloads (D6)."""
    runtime = sdk.runtime.for_spawned_stdio(path=str(executable), env=env, working_directory=cwd)
    return sdk.client(mode="coding-agent", runtime=runtime)


def _approve(sdk: Any) -> Any:
    return sdk.approve_once()


def _reject(sdk: Any, reason: Optional[str]) -> Any:
    # Unlike ACP's `reject_once`, the SDK's rejection carries the reason to the model (F660's
    # follow-up prompt exists only because ACP's could not).
    return sdk.reject(feedback=reason) if reason else sdk.reject()


# --- Events ---------------------------------------------------------------------------------------


def event_parts(event: Any) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """`(type, data, envelope)` of one SDK session event, in the wire's own camelCase: the shape
    ACP's raw events have, which the trackers and the mapper read. The envelope carries `agentId`
    for a subagent's event."""
    kind = getattr(event, "type", None)
    kind = getattr(kind, "value", kind)
    raw_type = getattr(event, "raw_type", None)
    if kind == "unknown" and isinstance(raw_type, str):
        kind = raw_type
    data: Any = getattr(event, "data", None)
    if data is not None and hasattr(data, "to_dict"):
        try:
            data = data.to_dict()
        except Exception:  # noqa: BLE001 - an unreadable payload is an empty one
            data = {}
    envelope: Dict[str, Any] = {}
    agent_id = getattr(event, "agent_id", None)
    if isinstance(agent_id, str) and agent_id:
        envelope["agentId"] = agent_id
    return (
        kind if isinstance(kind, str) else "",
        data if isinstance(data, dict) else {},
        envelope,
    )


def tool_kind(data: Mapping[str, Any]) -> str:
    """The ACP `kind` of a started tool: `other` for an MCP tool, whose label comes from `calls`."""
    if data.get("mcpServerName"):
        return "other"
    name = str(data.get("toolName") or "").lower()
    return _TOOL_KINDS.get(name, "other")


def tool_call_update(data: Mapping[str, Any]) -> Dict[str, Any]:
    """`tool.execution_start` as the ACP `tool_call` update the mapper turns into a `tool_use`."""
    arguments = data.get("arguments")
    raw_input = arguments if isinstance(arguments, dict) else {}
    if arguments is not None and not isinstance(arguments, dict):
        raw_input = {"arguments": arguments}
    update: Dict[str, Any] = {
        "sessionUpdate": "tool_call",
        "toolCallId": data.get("toolCallId"),
        "title": data.get("toolTitle") or data.get("toolName"),
        "kind": tool_kind(data),
        "rawInput": raw_input,
        "status": "in_progress",
    }
    path = raw_input.get("path") or raw_input.get("fileName")
    if isinstance(path, str) and path:
        update["locations"] = [{"path": path}]
    return update


def tool_result_update(data: Mapping[str, Any]) -> Dict[str, Any]:
    """`tool.execution_complete` as the terminal ACP `tool_call_update`."""
    success = data.get("success") is True
    text = ""
    result = data.get("result")
    if isinstance(result, dict) and isinstance(result.get("content"), str):
        text = result["content"]
    error = data.get("error")
    if not text and isinstance(error, dict) and isinstance(error.get("message"), str):
        text = error["message"]
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": data.get("toolCallId"),
        "status": "completed" if success else "failed",
        "content": [{"type": "content", "content": {"type": "text", "text": text}}],
    }


def usage_sample(data: Mapping[str, Any], *, model: Optional[str]) -> Optional[ContextUsageSample]:
    """`session.usage_info {currentTokens, tokenLimit}` as the context meter's sample (D5, FR-6):
    the window is the one Copilot reports for this session, never the catalog's."""
    used = data.get("currentTokens")
    limit = data.get("tokenLimit")
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        return None
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit <= 0:
        return ContextUsageSample(
            status="unavailable",
            source="copilot_sdk",
            basis=None,
            context_tokens=int(used),
            limit_tokens=None,
            model=model,
        )
    return ContextUsageSample(
        status="measured",
        source="copilot_sdk",
        basis="provider_context",
        context_tokens=int(used),
        limit_tokens=int(limit),
        model=model,
    )


#: The SDK events after which the session's plan is read again (FR-10): `session.todos_changed` is
#: signal-only, and the SDK's own docs say to read the todos after each one.
PLAN_EVENTS: Tuple[str, ...] = ("session.todos_changed", "session.plan_changed")

#: How long reading the plan may take before the turn goes on without it.
PLAN_READ_TIMEOUT_SECONDS = 10.0


def plan_update(rows: Any) -> Optional[Dict[str, Any]]:
    """The session's todo rows (`session.plan.readSqlTodos`) as the ACP `plan` update the mapper
    turns into the timeline's 'plan' status, or None when there is no step to show."""
    entries: List[Dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        data = row.to_dict() if hasattr(row, "to_dict") else row
        if not isinstance(data, Mapping):
            continue
        text = data.get("title") or data.get("description")
        if isinstance(text, str) and text.strip():
            entries.append({"content": text.strip(), "status": data.get("status") or "pending"})
    if not entries:
        return None
    return {"sessionUpdate": "plan", "entries": entries}


async def read_plan_rows(session: Any) -> Any:
    """The session's todo rows, read through the SDK's plan API; a failure reads as none."""
    try:
        result = await asyncio.wait_for(
            session.rpc.plan.read_sql_todos(), PLAN_READ_TIMEOUT_SECONDS
        )
    except Exception:  # noqa: BLE001 - a plan that cannot be read is not a failed turn
        logger.debug("reading a Copilot SDK session's plan failed", exc_info=True)
        return []
    return getattr(result, "rows", None) or []


# --- Permissions (D7) -----------------------------------------------------------------------------


def permission_params(request: Mapping[str, Any], calls: Dict[str, CallFacts]) -> Dict[str, Any]:
    """An SDK permission request in the ACP `session/request_permission` shape the pure judge
    reads (`toolCall.kind`/`rawInput`/`locations`). An MCP request the turn has no start for is
    entered into *calls* from the request's own `serverName`/`toolName`, as ACP's raw
    `permission.requested` is (`track_call`). A kind this Hub has no rule for keeps its own name,
    which the judge refuses under every posture but Ask me and Full access."""
    kind = str(request.get("kind") or "")
    call_id = request.get("toolCallId")
    raw: Dict[str, Any] = {}
    locations: List[Dict[str, Any]] = []
    if kind == "shell":
        raw["command"] = request.get("fullCommandText")
    elif kind == "write":
        for key in ("fileName", "resolvedPath"):
            value = request.get(key)
            if isinstance(value, str) and value:
                locations.append({"path": value})
        raw["fileName"] = request.get("fileName")
        if isinstance(request.get("diff"), str):
            raw["diff"] = request["diff"]
    elif kind == "read":
        raw["path"] = request.get("path")
    elif kind == "url":
        raw["url"] = request.get("url")
    elif kind == "mcp":
        args = request.get("args")
        raw = dict(args) if isinstance(args, dict) else {}
        server = request.get("serverName")
        tool = request.get("toolName")
        if isinstance(call_id, str) and call_id and call_id not in calls and server:
            calls[call_id] = CallFacts(
                tool_name=f"{server}-{tool}" if tool else None,
                mcp_server=str(server),
                mcp_tool=str(tool) if tool else None,
            )
    if request.get("requestSandboxBypass") is True:
        raw["requestSandboxBypass"] = True
    tool_call: Dict[str, Any] = {
        "toolCallId": call_id,
        "kind": _PERMISSION_KINDS.get(kind, kind or "unknown"),
        "rawInput": raw,
        "title": request.get("intention") or request.get("toolTitle"),
    }
    if locations:
        tool_call["locations"] = locations
    return {"toolCall": tool_call}


# --- One turn -------------------------------------------------------------------------------------


def context_tier(req: "RpcTurnRequest") -> str:
    """The window a turn's session is created or resumed with, every turn (D4): the conversation's
    own `context_tier`, else the profile's `copilot_context_window`, else the long-context tier.
    Measured against SDK 2.0.5 and CLI 1.0.118: a resumed session takes the tier it is resumed
    with (872,000 on `long_context`, 100,000 on `default`, either way round), so a change applies
    from the next turn."""
    for value in (
        (req.control_overrides or {}).get("context_tier"),
        (req.agent_config or {}).get("copilot_context_window"),
    ):
        if value in CONTEXT_TIERS:
            return str(value)
    return DEFAULT_CONTEXT_TIER


def _mcp_servers(env: Mapping[str, str]) -> Dict[str, Any]:
    """The Hub's own MCP server, from the home's `agentweave-mcp.json` (the file ACP names with
    `--additional-mcp-config`), as the session's `mcp.servers`."""
    home = env.get("COPILOT_HOME")
    if not home:
        raise CopilotSDKError(
            "A Copilot run given the MCP form has no COPILOT_HOME to find its MCP config in."
        )
    path = Path(home) / MCP_CONFIG_NAME
    try:
        servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers")
    except (OSError, ValueError, AttributeError) as exc:
        raise CopilotSDKError(f"The Hub's MCP config {path} could not be read: {exc}") from exc
    if not isinstance(servers, dict):
        raise CopilotSDKError(f"The Hub's MCP config {path} names no servers.")
    return servers


def _system_message(stable_context: Optional[str]) -> Dict[str, Any]:
    """The run's stable context, appended to Copilot's own system prompt behind the same
    precedence statement the ACP agent file carries. No agent file is selected: a repository
    agent of the same name cannot then stand in for it."""
    parts = [PRECEDENCE_STATEMENT]
    if stable_context and stable_context.strip():
        parts.append(stable_context.strip())
    return {"mode": "append", "content": "\n\n".join(parts)}


def _prompt_text(req: "RpcTurnRequest") -> str:
    """The per-turn context, the tool section, then the operator's message. It never starts with
    `/`, so it is never run as a slash command."""
    parts = [COPILOT_TURN_CONTEXT_HEAD]
    for part in (req.per_turn_context, req.tool_surface_context):
        if part and part.strip():
            parts.append(part)
    parts.append(req.prompt)
    return "\n\n".join(parts)


def session_options(
    req: "RpcTurnRequest", *, posture: str, on_permission: Callable[..., Any]
) -> Dict[str, Any]:
    """The keyword options a session is created or resumed with (D7). There is deliberately no
    `state.infinite_sessions`: Copilot's automatic compaction stays on at its own thresholds
    (FR-12). Permission requests go to *on_permission* in `manual` mode, so each is the Hub's to
    answer; only a run judged Full access (and never a spec turn) asks for `allow-all`, as the ACP
    posture step turns `allow_all` on."""
    spec_turn = bool(req.restrict_spec_writes)
    env = req.env or {}
    options: Dict[str, Any] = {
        "working_directory": req.cwd or req.workspace,
        "system_message": _system_message(req.stable_context),
        "permissions": {
            "on_request": on_permission,
            "mode": (
                "allow-all"
                if posture == FULL_ACCESS_PERMISSION_MODE and not spec_turn
                else "manual"
            ),
        },
        "inference": {"context_tier": context_tier(req)},
    }
    if req.model and req.model != "auto":
        options["model"] = req.model
    effort = (req.control_overrides or {}).get("effort")
    if effort:
        options["inference"]["reasoning_effort"] = effort
    mcp: Dict[str, Any] = {}
    if req.mcp_command:
        mcp["servers"] = _mcp_servers(env)
    if (req.agent_config or {}).get("copilot_github_mcp") is not True:
        # ACP's `--disable-builtin-mcps` (slice 5 D9): the GitHub server loads only on the toggle.
        mcp["disabled_servers"] = [GITHUB_MCP_SERVER_NAME]
    if mcp:
        options["mcp"] = mcp
    if spec_turn:
        options["tools"] = {"excluded_tools": list(SPEC_TURN_EXCLUDED_TOOLS)}
    return options


def _connection_lost(client: Any) -> bool:
    """Whether the SDK reports its connection to the CLI gone. Read defensively: these are the
    client's own fields, and a client that does not have them is taken as connected."""
    if getattr(client, "_connection_lost", False) is True:
        return True
    return getattr(client, "_state", "connected") in ("disconnected", "error")


async def run_turn(req: "RpcTurnRequest", cb: "RpcCallbacks") -> TurnOutcome:
    """Drive one Copilot turn through the SDK and return how it ended (see the module docstring).

    There is no time limit (FR-11): the wait ends on `session.idle`, on a lost connection, or
    `CANCEL_GRACE_SECONDS` after a Stop. It wakes every `POLL_SECONDS` to check for a Stop and to
    hand the run's quiet watch the moment the SDK last sent anything for the turn, so streamed
    command output counts as activity (D9); waits on the operator are excluded by `run_waits`,
    which the approval callback holds."""
    posture = posture_for(req.permission_mode, yolo=req.yolo)
    spec_turn = bool(req.restrict_spec_writes)
    env = dict(req.env) if req.env is not None else dict(os.environ)
    # The installed CLI only (D6): the SDK must never fetch a runtime of its own.
    env["COPILOT_SKIP_CLI_DOWNLOAD"] = "1"
    env.pop("COPILOT_CLI_PATH", None)
    session_cwd = req.cwd or req.workspace
    if not session_cwd:
        raise CopilotSDKError("A Copilot turn needs a working directory for its session.")
    run_grants = env.get("AW_REACH_GRANTS") or ""
    run_hub_url = env.get("HUB_URL")
    github_mcp = (req.agent_config or {}).get("copilot_github_mcp") is True
    quiet = cb.quiet

    # The SDK starts Copilot's server itself, and a session's options are its whole
    # configuration: a runner's argv flags have nowhere to go, so none is passed, and the
    # operator is told rather than left to think one applied.
    flags = [str(flag) for flag in (req.extra_flags or []) if str(flag).strip()]
    if flags:
        await cb.on_event(
            diagnostic_event(
                stream="copilot",
                severity="warning",
                summary=(
                    f"The runner flags {' '.join(flags)} were not passed to Copilot: a runner on "
                    "the SDK transport passes no flags."
                ),
                code="copilot.runner_flag_removed",
                facts={"flags": flags},
            )
        )

    # The same executable an ACP turn on this machine resolves (FR-3), version-gated before any
    # session exists.
    executable = resolve_copilot_executable(req.cli)
    try:
        version = await installed_cli_version(executable, env)
    except asyncio.TimeoutError as exc:
        raise CopilotSDKError(f"`{executable} --no-auto-update --version` did not answer.") from exc
    if not cli_version_supported(version):
        message = cli_too_old_message(version)
        await cb.on_event(error_event(code=CLI_TOO_OLD, message=message))
        raise CopilotSDKError(message, error_code=CLI_TOO_OLD)
    try:
        sdk = import_sdk()
    except ImportError as exc:
        message = (
            "This runner is set to the SDK transport, but the Copilot SDK "
            f"(microsoft-copilot-sdk) cannot be imported: {exc}. Reinstall the Hub, or set the "
            "runner's transport to ACP."
        )
        await cb.on_event(error_event(code=SDK_UNAVAILABLE, message=message))
        raise CopilotSDKError(message, error_code=SDK_UNAVAILABLE) from exc

    loop = asyncio.get_running_loop()
    calls: Dict[str, CallFacts] = {}
    servers: Dict[str, List[Dict[str, Any]]] = {}
    ledger = CopilotUsageLedger()
    mapper = CopilotEventMapper(
        told_access_path=req.told_access_path,
        requested_model=req.model,
        calls=calls,
        github_mcp=github_mcp,
        review_agents=[
            name
            for name in ((req.agent_config or {}).get("review_agents") or [])
            if isinstance(name, str)
        ],
    )
    inbox: "asyncio.Queue[Tuple[str, Dict[str, Any], Dict[str, Any]]]" = asyncio.Queue()
    state: Dict[str, Any] = {
        "armed": False,
        "idle": False,
        "aborted": False,
        "interrupted": False,
        "abort_sent_at": None,
        "forced_failure": None,
        "last_event_at": loop_clock(),
        "judged_posture": posture,
        "unverified_reported": False,
    }

    def on_sdk_event(event: Any) -> None:
        """The SDK's listener; it may run on the SDK's reader thread. Stamps activity (D9) and
        hands the event to the turn's own loop."""
        try:
            parts = event_parts(event)
        except Exception:  # noqa: BLE001 - a listener must never raise into the SDK
            logger.debug("an SDK event could not be read", exc_info=True)
            return

        def deliver() -> None:
            state["last_event_at"] = loop_clock()
            inbox.put_nowait(parts)

        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(deliver)

    async def emit(events: List[RunEvent]) -> None:
        for event in events:
            await cb.on_event(event)

    async def fail_turn(event: RunEvent, message: str) -> None:
        if state["forced_failure"] is None:
            state["forced_failure"] = message
            await emit(mapper.flush() + [event])
        await send_abort()

    async def judge(params: Dict[str, Any], posture_now: str) -> Dict[str, Any]:
        return await asyncio.to_thread(
            decide_permission,
            params,
            posture=posture_now,
            workspace=req.workspace,
            hub_url=run_hub_url,
            calls=dict(calls),
            spec_turn=spec_turn,
            servers={k: [dict(e) for e in v] for k, v in servers.items()},
            github_mcp=github_mcp,
            grants=run_grants,
        )

    async def answer_permission(request: Mapping[str, Any]) -> Tuple[bool, Optional[str]]:
        """The ACP path's D8 answer: the judge, then the operator's card for what it sends them.
        Every request gets exactly one answer; any failure while deciding refuses."""
        params = permission_params(request, calls)
        subject = permission_subject(params, calls, github_mcp=github_mcp)
        asked_operator = False
        reason: Optional[str] = None
        try:
            decided = await judge(params, state["judged_posture"])
            if decided.get("hub_server_unverified") and not state["unverified_reported"]:
                state["unverified_reported"] = True
                await cb.on_event(
                    diagnostic_event(
                        stream="copilot",
                        severity="warning",
                        summary=(
                            "Copilot's agentweave server could not be confirmed as the Hub's own "
                            f"({decided['hub_server_unverified']}); its calls are judged as any "
                            "other server's this turn."
                        ),
                        code="copilot.hub_server_unverified",
                    )
                )
            outcome = decided.get("outcome")
            reason = decided.get("reason")
            if outcome == ASK_OPERATOR:
                asked_operator = True
                allowed = False
                if cb.request_approval is not None:
                    subject["workspace_verdict"] = await asyncio.to_thread(
                        workspace_verdict,
                        params,
                        req.workspace,
                        hub_url=run_hub_url,
                        calls=dict(calls),
                        servers={k: [dict(e) for e in v] for k, v in servers.items()},
                        github_mcp=github_mcp,
                        grants=run_grants,
                    )
                    allowed = bool(await cb.request_approval("session/request_permission", subject))
                    reason = None if allowed else "the operator did not approve it"
                else:
                    reason = "no operator channel was available to approve it"
            else:
                allowed = outcome == ALLOW
            subject["reason"] = reason
        except Exception:  # noqa: BLE001 - a failure while deciding refuses
            logger.warning("answering a Copilot SDK permission request failed", exc_info=True)
            allowed = False
            reason = "the Hub could not decide it"
        if not allowed and not asked_operator and cb.on_refusal is not None:
            # A refusal this Hub made by itself; the operator's is recorded through their card.
            with contextlib.suppress(Exception):
                await cb.on_refusal("session/request_permission", subject)
        return allowed, reason

    async def on_permission(request: Any, invocation: Any) -> Any:
        """The SDK's permission handler. Answered on the turn's own loop, whichever loop the SDK
        calls it from, since the judge and the operator's card belong to the Hub's."""
        data = request.to_dict() if hasattr(request, "to_dict") else dict(request or {})
        if hasattr(request, "kind") and "kind" not in data:
            data["kind"] = request.kind
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            allowed, reason = await answer_permission(data)
        else:
            allowed, reason = await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(answer_permission(data), loop)
            )
        # The answer is activity too: the hour counts from when the wait ended (FR-11).
        loop.call_soon_threadsafe(stamp_activity)
        return _approve(sdk) if allowed else _reject(sdk, reason)

    def stamp_activity() -> None:
        state["last_event_at"] = loop_clock()

    async def send_abort() -> None:
        if state["abort_sent_at"] is not None or state.get("session") is None:
            return
        state["abort_sent_at"] = loop.time()
        with contextlib.suppress(Exception):
            await state["session"].abort()

    async def check_interrupt() -> None:
        if state["interrupted"] or cb.should_interrupt is None:
            return
        try:
            stop = cb.should_interrupt()
        except Exception:  # noqa: BLE001 - a broken stop check is not a stop
            return
        if stop:
            state["interrupted"] = True
            await send_abort()

    async def handle(event_type: str, data: Dict[str, Any], envelope: Dict[str, Any]) -> None:
        track_call(calls, event_type, data, envelope)
        track_servers(servers, event_type, data)
        if cb.on_mcp_status is not None and req.mcp_command:
            for reported in hub_server_reports(event_type, data):
                with contextlib.suppress(Exception):
                    await cb.on_mcp_status(reported)
        if not state["armed"]:
            return
        subagent = _is_subagent(envelope, data)
        if event_type == "session.error":
            try:
                logged = json.dumps(run_secrets.scrub(env.get("AW_RUN_ID"), data), default=str)
            except Exception:  # noqa: BLE001
                logged = "<unavailable>"
            logger.warning("Copilot SDK session.error payload=%s", logged[:2000])
        with contextlib.suppress(Exception):
            ledger.observe_event(event_type, data)
        if event_type == "tool.execution_start":
            await emit(mapper.on_raw_event(event_type, data, envelope))
            if not subagent:
                await emit(mapper.on_session_update(tool_call_update(data)))
            return
        if event_type == "tool.execution_complete":
            if not subagent:
                await emit(mapper.on_session_update(tool_result_update(data)))
            await emit(mapper.on_raw_event(event_type, data, envelope))
            return
        if event_type in COPILOT_RAW_EVENTS:
            await emit(mapper.on_raw_event(event_type, data, envelope))
        if subagent:
            return
        if event_type == "assistant.message":
            content = data.get("content")
            if isinstance(content, str) and content.strip():
                chunk = {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": content},
                }
                await emit(mapper.on_session_update(chunk) + mapper.flush())
        elif event_type == "assistant.reasoning":
            content = data.get("content")
            if isinstance(content, str) and content.strip():
                chunk = {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": content},
                }
                await emit(mapper.on_session_update(chunk))
        elif event_type in PLAN_EVENTS:
            update = plan_update(await read_plan_rows(state["session"]))
            if update is not None:
                await emit(mapper.on_session_update(update))
        elif event_type == "session.usage_info":
            sample = usage_sample(
                data, model=mapper.resolved_model or mapper.substituted_model or req.model
            )
            if sample is not None and cb.on_usage is not None:
                await cb.on_usage(sample)
        elif event_type == "session.mode_changed":
            new_mode = data.get("newMode") or data.get("mode")
            if _mode_name(new_mode) == "autopilot" and state["judged_posture"] != (
                FULL_ACCESS_PERMISSION_MODE
            ):
                message = (
                    "Copilot switched this session into autopilot, which approves every action "
                    "on its own; AgentWeave cancelled the turn."
                )
                await fail_turn(
                    error_event(code="copilot_posture_escalated", message=message), message
                )
        elif event_type == "session.idle":
            state["idle"] = True
            state["aborted"] = data.get("aborted") is True

    async def drain() -> None:
        while not inbox.empty():
            await handle(*inbox.get_nowait())

    client = make_client(sdk, executable=executable, env=env, cwd=session_cwd)
    session_was_new = False
    session_id: Optional[str] = None
    try:
        try:
            await client.start()
        except Exception as exc:
            text = str(exc) or type(exc).__name__
            if "protocol version" in text.lower():
                message = cli_too_old_message(version) + f" ({text})"
                await cb.on_event(error_event(code=CLI_TOO_OLD, message=message))
                raise CopilotSDKError(message, error_code=CLI_TOO_OLD) from exc
            raise CopilotSDKError(f"The Copilot SDK could not start {executable}: {text}") from exc

        options = session_options(req, posture=posture, on_permission=on_permission)
        options["events"] = {"on_event": on_sdk_event}
        session: Any = None
        if req.resume_session_id:
            try:
                session = await client.resume_session(req.resume_session_id, **options)
                session_id = req.resume_session_id
            except Exception as exc:
                if "session not found" not in str(exc).lower():
                    raise CopilotSDKError(
                        f"Copilot could not resume session {req.resume_session_id}: {exc}"
                    ) from exc
                await cb.on_event(
                    diagnostic_event(
                        stream="copilot",
                        severity="info",
                        summary=(
                            f"Copilot had no saved session {req.resume_session_id}; a new one was "
                            "started."
                        ),
                        code="copilot.session_missing",
                    )
                )
                if cb.on_session_missing is not None:
                    await cb.on_session_missing(req.resume_session_id)
        if session is None:
            try:
                session = await client.create_session(**options)
            except Exception as exc:
                raise CopilotSDKError(f"Copilot could not create a session: {exc}") from exc
            session_id = getattr(session, "session_id", None)
            if not isinstance(session_id, str) or not session_id:
                raise CopilotSDKError("Copilot's SDK session has no session id.")
            session_was_new = True
        state["session"] = session
        assert session_id is not None
        if cb.on_session is not None:
            await cb.on_session(session_id)
        # Anything that arrived before the prompt is fed to the trackers only (as ACP's replayed
        # history): it produces no event.
        await drain()

        state["armed"] = True
        prompt_refused = False
        try:
            await session.send(_prompt_text(req))
        except Exception as exc:  # noqa: BLE001 - after a session exists, returned, not raised
            state["forced_failure"] = f"Copilot did not accept the prompt: {exc}"
            prompt_refused = True
        while not prompt_refused:
            await drain()
            if state["idle"]:
                break
            await check_interrupt()
            if quiet is not None:
                if state["interrupted"]:
                    quiet.stop()
                else:
                    quiet.check(state["last_event_at"])
            if _connection_lost(client):
                if state["forced_failure"] is None and not state["interrupted"]:
                    state["forced_failure"] = "Copilot's runtime ended before the turn finished."
                break
            sent = state["abort_sent_at"]
            if sent is not None and loop.time() - sent >= CANCEL_GRACE_SECONDS:
                break
            with contextlib.suppress(asyncio.TimeoutError):
                parts = await asyncio.wait_for(inbox.get(), POLL_SECONDS)
                await handle(*parts)
        await drain()
        await emit(mapper.finish())

        error_kind: Optional[str] = None
        if state["forced_failure"] is not None:
            status, error = "failed", state["forced_failure"]
        elif state["interrupted"] or state["aborted"]:
            status, error = "interrupted", None
        elif mapper.root_error is not None:
            status, error = "failed", mapper.root_error
            error_kind = mapper.root_error_kind
        elif ledger.refused:
            status, error = "failed", "Copilot refused the turn: the plan's quota is spent."
        else:
            status, error = "completed", None
        outcome = TurnOutcome(
            session_id=session_id,
            status=status,
            error=error,
            retryable=False if error_kind in UNRETRYABLE_ERROR_KINDS else None,
            error_kind=error_kind,
            stop_reason="cancelled" if status == "interrupted" else "end_turn",
            runner_version=version,
        )
        if cb.on_accounting is not None:
            try:
                await cb.on_accounting(ledger.finish(session_was_new=session_was_new))
            except Exception:  # noqa: BLE001 - a returned outcome is never turned into a raise
                logger.warning("recording a Copilot SDK turn's usage failed", exc_info=True)
        return outcome
    finally:
        if quiet is not None:
            quiet.end()
        session = state.get("session")
        if session is not None:
            with contextlib.suppress(Exception):
                await session.disconnect()
        with contextlib.suppress(Exception):
            if state["abort_sent_at"] is not None or state["forced_failure"] is not None:
                await client.force_stop()
            else:
                await client.stop()


__all__ = [
    "CLI_TOO_OLD",
    "DEFAULT_CONTEXT_TIER",
    "SDK_MIN_CLI_VERSION",
    "SDK_SESSION_CLI",
    "SDK_UNAVAILABLE",
    "CopilotSDKError",
    "run_turn",
]
