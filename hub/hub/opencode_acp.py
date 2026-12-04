"""One OpenCode turn over ACP (`opencode-is-a-fourth-runner`, D1, D4, D5; task `acp-transport`).

`opencode acp` speaks the same Agent Client Protocol as Copilot's `--acp`, so this module reuses
`copilot_acp`'s client rather than copying it: its process (`ACPProcess`), its event mapper (as a
subclass), its Workspace-only judge (`_judge`), its permission answer (`once`/`reject` only, never
`always`) and its refusal follow-up text. What differs is OpenCode's, and each difference rests on
a recording in `hub/tests/fixtures/opencode/` (v2.4.4; the README there says what each showed):

- **The Hub's tools come through ACP.** Over ACP, OpenCode starts the servers `session/new` (or
  `session/load`) names in `mcpServers`, not its config's `mcp` entry (`acp-mcp.jsonl`); the server
  inherits the run's environment. A model reaches them inside OpenCode's code-mode `execute` tool as
  `tools.agentweave.<tool>(...)`, and that call is one permission request for `execute` whose
  `rawInput.code` is the code. It is the Hub's own only when every tool the code names is one of the
  Hub's; any other namespace (OpenCode's `automation`, which runs shell commands without asking
  again, was recorded doing so) is the operator's under Ask me and refused under the workspace
  postures.
- **Every request reaches the judge.** The Hub's config sets every permission to `ask`, so reads,
  searches and the sub-agent tool ask too. Reads and searches inside the workspace (or a reach
  grant) are allowed under every posture; a sub-agent's start is allowed, its own calls are judged.
- **A refusal ends the prompt** (`stopReason: cancelled`, `acp-tool_rejected.jsonl`) and the same
  session takes a follow-up prompt, which continues the work (D5, established on the recording).
  So a prompt the Hub's or the operator's refusal cancelled is followed once, within the run, by the
  refusal said in the Hub's voice -- Copilot's F660 continuation, keyed on `cancelled`.
- **Sub-agents run in the background.** OpenCode's `subagent` tool returns at once ("working in the
  background"); the child's calls arrive in the parent's session, marked with
  `_meta["opencode/child-session"]` and a `<child session>:` call id, and can come after the
  parent's prompt has answered (`acp-subagent*.jsonl`). OpenCode reports no end of a background
  sub-agent over ACP, so a turn that started one keeps its process after the prompt answers and
  listens until OpenCode has sent nothing for `BACKGROUND_SETTLE_SECONDS` with no request waiting
  on an answer; a Stop ends that wait at once. A refusal inside a sub-agent ends only that call.
- **A missing session** is `-32602 Invalid params: session not found` (`acp-resume.jsonl`).
- **Stop** is `session/cancel`; OpenCode answers the prompt `cancelled` within a second
  (`acp-cancel.jsonl`).
- **Compaction** is a `session_info_update` whose `_meta["opencode/compaction"]` goes `started`
  then `completed` (`acp-compaction.jsonl`).
- **Usage** is `usage_update {used, size, cost: {amount}}` (the context meter, against the window
  OpenCode reports) and each prompt result's `usage` (this prompt's tokens: `inputTokens` excludes
  the cached read, `totalTokens` is the context used).
- **A command's output is not streamed.** A command printing every second for 150 s produced no
  message at all until it ended (`acp-printing.jsonl`), so there is no streamed output to count as
  activity, or to store.

Nothing here imports `hub.db` or `hub.api`; the adapter imports this module inside `run_turn`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import copilot_acp
from .codex_appserver import AppServerError
from .copilot_acp import (
    ALLOW,
    ASK_OPERATOR,
    HUB_MCP_TOOLS,
    REJECT,
    ACPProcess,
    CallFacts,
    CopilotACPError,
    CopilotEventMapper,
    TurnOutcome,
    permission_answer,
    refusal_continuation_text,
)
from .model_catalog import FULL_ACCESS_PERMISSION_MODE, WORKSPACE_PERMISSION_MODE
from .opencode_home import HUB_MCP_SERVER_NAME, MIN_VERSION, MIN_VERSION_TEXT, parse_version
from .runner_events import (
    AccountingSample,
    ContextUsageSample,
    RunEvent,
    diagnostic_event,
    error_event,
    status_event,
)

if TYPE_CHECKING:
    from .runner_adapters.base import RpcCallbacks, RpcTurnRequest

logger = logging.getLogger(__name__)

PERMISSION_METHOD = "session/request_permission"
#: `session/load` of a session OpenCode does not have (recorded): `-32602`, "session not found".
INVALID_PARAMS_CODE = -32602
SESSION_NOT_FOUND_TEXT = "session not found"
#: How long a turn whose prompt has answered waits for OpenCode to fall silent while a background
#: sub-agent it started may still be working. Restarted by anything OpenCode sends; never applied
#: while a request waits on an answer (the operator's card included).
BACKGROUND_SETTLE_SECONDS = 60.0
CANCEL_GRACE_SECONDS = copilot_acp.CANCEL_GRACE_SECONDS
POLL_SECONDS = copilot_acp.POLL_SECONDS
SESSION_REQUEST_TIMEOUT_SECONDS = copilot_acp.SESSION_REQUEST_TIMEOUT_SECONDS
REFUSAL_CONTINUATIONS_PER_TURN = copilot_acp.REFUSAL_CONTINUATIONS_PER_TURN

#: Opens the first prompt block of every turn, as Copilot's does: a resumed session holds earlier
#: turns' blocks, which may name another workspace or access path, and a block starting with `/`
#: would run as an OpenCode command.
OPENCODE_TURN_CONTEXT_HEAD = (
    "AgentWeave context for this turn. Where it differs from earlier turns of this conversation, "
    "this turn's context is the one that holds."
)

_FULL = FULL_ACCESS_PERMISSION_MODE
_MANUAL = "manual"
_ACCEPT_EDITS = "acceptEdits"

#: OpenCode's own tool names (its `toolCall.name`), by what the Hub judges them as.
_EDIT_TOOLS = frozenset({"write", "edit", "apply_patch", "patch", "multiedit"})
_READ_TOOLS = frozenset({"read", "glob", "grep", "list", "lsp"})
_FETCH_TOOLS = frozenset({"webfetch", "websearch", "fetch", "codesearch"})
_SHELL_TOOLS = frozenset({"shell", "bash"})
#: Tools that touch nothing outside the session itself: its plan and its own questions.
_SESSION_TOOLS = frozenset({"todowrite", "todoread", "question", "skill"})
SUBAGENT_TOOL = "subagent"
CODE_TOOL = "execute"

#: The card's and the refusal's label, by tool name.
OPENCODE_PERMISSION_LABELS: Dict[str, str] = {
    "shell": "a shell command",
    "bash": "a shell command",
    "write": "a file write",
    "edit": "a file edit",
    "apply_patch": "a file patch",
    "patch": "a file patch",
    "multiedit": "a file edit",
    "read": "a file read",
    "glob": "a file search",
    "grep": "a file search",
    "list": "a folder listing",
    "lsp": "a code lookup",
    "webfetch": "a web address",
    "fetch": "a web address",
    "websearch": "a web search",
    "codesearch": "a web search",
    SUBAGENT_TOOL: "an OpenCode sub-agent",
}
OTHER_REQUEST_LABEL = "an OpenCode request this Hub does not recognise"
CODE_UNCHECKED_REASON = (
    "OpenCode's execute tool runs code that calls {names}, which this Hub cannot check against "
    "your workspace"
)

# `tools.<ns>.<tool>` and `tools["<ns>"]["<tool>"]` (and mixed); anything else naming `tools`
# makes the code unreadable to this check.
_NAME = r"[A-Za-z_$][\w$]*"
_TOOLS_REF = re.compile(
    r"\btools\s*(?:\.\s*(?P<ns>" + _NAME + r")|\[\s*(?P<q>[\"'`])(?P<nsq>[^\"'`]+)(?P=q)\s*\])"
    r"\s*(?:\.\s*(?P<tool>" + _NAME + r")|\[\s*(?P<q2>[\"'`])(?P<toolq>[^\"'`]+)(?P=q2)\s*\])?"
)
_TOOLS_WORD = re.compile(r"\btools\b")


def code_tools(code: Any) -> Optional[List[Tuple[str, Optional[str]]]]:
    """Every `(namespace, tool)` an `execute` call's code names, or None when the code names
    `tools` in a way this check cannot read (aliased, indexed by a variable, ...). A namespace named
    without a tool is `(namespace, None)`."""
    if not isinstance(code, str):
        return None
    found: List[Tuple[str, Optional[str]]] = []
    spans: List[Tuple[int, int]] = []
    for match in _TOOLS_REF.finditer(code):
        ns = match.group("ns") or match.group("nsq")
        tool = match.group("tool") or match.group("toolq")
        found.append((ns, tool))
        spans.append(match.span())
    for word in _TOOLS_WORD.finditer(code):
        if not any(start <= word.start() < end for start, end in spans):
            return None
    return found


def hub_tools_of(code: Any) -> Optional[List[str]]:
    """The Hub tools an `execute` call's code calls, when it calls those and nothing else; else
    None. Code that calls no tool at all is not the Hub's either."""
    named = code_tools(code)
    if not named:
        return None
    tools: List[str] = []
    for ns, tool in named:
        if ns != HUB_MCP_SERVER_NAME or tool is None or tool not in HUB_MCP_TOOLS:
            return None
        if tool not in tools:
            tools.append(tool)
    return tools


# --- What OpenCode reported about a call ---------------------------------------------------------


def child_session(update: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The `_meta["opencode/child-session"]` a sub-agent's update or request carries."""
    meta = update.get("_meta") if isinstance(update, Mapping) else None
    child = meta.get("opencode/child-session") if isinstance(meta, dict) else None
    return child if isinstance(child, dict) and child.get("id") else None


def track_call(calls: Dict[str, CallFacts], update: Mapping[str, Any]) -> None:
    """Feed one `tool_call`/`tool_call_update` into `calls`, keyed by `toolCallId`: OpenCode's
    own tool name, and for a code call that reaches only the Hub's tools, the server and tool."""
    call_id = update.get("toolCallId")
    if not isinstance(call_id, str) or not call_id:
        return
    previous = calls.get(call_id)
    name = update.get("name") if isinstance(update.get("name"), str) else None
    name = name or (previous.tool_name if previous else None)
    raw = update.get("rawInput") if isinstance(update.get("rawInput"), dict) else {}
    server = previous.mcp_server if previous else None
    tool = previous.mcp_tool if previous else None
    if name == CODE_TOOL and raw.get("code") is not None:
        hub = hub_tools_of(raw.get("code"))
        server, tool = (HUB_MCP_SERVER_NAME, ",".join(hub)) if hub else (None, None)
    subagent = bool(child_session(update)) or (previous.subagent if previous else False)
    calls[call_id] = CallFacts(tool_name=name, mcp_server=server, mcp_tool=tool, subagent=subagent)


# --- The judge -----------------------------------------------------------------------------------


def _tool_call(params: Mapping[str, Any]) -> Dict[str, Any]:
    tool_call = params.get("toolCall") if isinstance(params, Mapping) else None
    return tool_call if isinstance(tool_call, dict) else {}


def _decision(outcome: str, reason: str) -> Dict[str, Any]:
    return {"outcome": outcome, "reason": reason}


def _paths(tool_call: Mapping[str, Any], *keys: str) -> List[str]:
    raw = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
    out: List[str] = []
    for loc in tool_call.get("locations") or []:
        if isinstance(loc, dict) and isinstance(loc.get("path"), str) and loc["path"]:
            out.append(loc["path"])
    for key in keys:
        value = raw.get(key)
        if isinstance(value, str) and value and value not in out:
            out.append(value)
    return out


def _canonical(posture: Optional[str]) -> str:
    return copilot_acp._canonical_posture(posture)


def _name_of(tool_call: Mapping[str, Any], calls: Mapping[str, CallFacts]) -> Optional[str]:
    name = tool_call.get("name")
    if isinstance(name, str) and name:
        return name
    facts = calls.get(tool_call.get("toolCallId") or "")
    return facts.tool_name if facts is not None else None


def _decide(
    params: Mapping[str, Any],
    *,
    posture: str,
    workspace: str,
    hub_url: str,
    calls: Mapping[str, CallFacts],
    spec_turn: bool,
    grants: str,
) -> Dict[str, Any]:
    tool_call = _tool_call(params)
    name = _name_of(tool_call, calls)
    raw = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
    judged = _canonical(posture)

    if name == CODE_TOOL:
        if hub_tools_of(raw.get("code")):
            return _decision(ALLOW, "the Hub's own tools")
        named = code_tools(raw.get("code"))
        names = ", ".join(sorted({ns for ns, _tool in named or []})) or "no tool it could read"
        if judged == _MANUAL:
            return _decision(ASK_OPERATOR, "the operator answers under Ask me")
        if judged == _FULL:
            return _decision(ALLOW, "Full access")
        return _decision(REJECT, CODE_UNCHECKED_REASON.format(names=names))

    if name == SUBAGENT_TOOL or name in _SESSION_TOOLS:
        # A sub-agent's own calls each reach this judge; starting it, or updating the session's
        # own plan, touches nothing.
        return _decision(ALLOW, "an OpenCode sub-agent" if name == SUBAGENT_TOOL else "its plan")

    if name in _READ_TOOLS:
        paths = _paths(tool_call, "path", "filePath") or ([workspace] if workspace else [])
        verdict = copilot_acp._judge(
            [("Read", {"path": p}) for p in paths],
            workspace=workspace,
            hub_url=hub_url,
            grants=grants,
        )
        if verdict["outcome"] == ALLOW:
            return verdict
        if judged == _MANUAL:
            return _decision(ASK_OPERATOR, "the operator answers under Ask me")
        if judged == _FULL:
            return _decision(ALLOW, "Full access")
        return verdict

    if name in _FETCH_TOOLS:
        if judged == _MANUAL:
            return _decision(ASK_OPERATOR, "the operator answers under Ask me")
        if judged == _ACCEPT_EDITS:
            return _decision(REJECT, "Edit files allows file changes inside the workspace only")
        # Claude's `WebFetch` parity, as Copilot's `web_fetch`.
        return _decision(ALLOW, "a web fetch")

    if name in _EDIT_TOOLS or name in _SHELL_TOOLS:
        # In Copilot's vocabulary: an edit names its files, a command its text.
        kind = "edit" if name in _EDIT_TOOLS else "execute"
        adapted = dict(tool_call)
        adapted["kind"] = kind
        if kind == "edit":
            paths = _paths(tool_call, "path", "filePath")
            adapted["locations"] = [{"path": p} for p in paths]
        return copilot_acp.decide_permission(
            {**params, "toolCall": adapted},
            posture=posture,
            workspace=workspace,
            hub_url=hub_url,
            calls={},
            spec_turn=spec_turn,
            grants=grants,
        )

    if judged == _MANUAL:
        return _decision(ASK_OPERATOR, "the operator answers under Ask me")
    if judged == _FULL:
        return _decision(ALLOW, "Full access")
    return _decision(REJECT, "not a request this Hub decides")


def decide_permission(
    params: Mapping[str, Any],
    *,
    posture: Optional[str],
    workspace: Optional[str],
    hub_url: Optional[str],
    calls: Mapping[str, CallFacts],
    spec_turn: bool = False,
    grants: Optional[str] = None,
) -> Dict[str, Any]:
    """Decide one OpenCode `session/request_permission`: `{"outcome": ALLOW|REJECT|ASK_OPERATOR,
    "reason"}`. Pure and total, as Copilot's: a raise while deciding is a REJECT. Blocking (the
    workspace judge reads the filesystem): call it through `asyncio.to_thread`."""
    try:
        return _decide(
            params,
            posture=posture or WORKSPACE_PERMISSION_MODE,
            workspace=workspace or "",
            hub_url=hub_url or "",
            calls=calls or {},
            spec_turn=bool(spec_turn),
            grants=grants or "",
        )
    except Exception as exc:  # noqa: BLE001 - a judge that raises must still answer
        logger.warning("Deciding an OpenCode permission request failed: %s", exc, exc_info=True)
        return _decision(REJECT, f"this Hub could not decide the request ({type(exc).__name__})")


def workspace_verdict(
    params: Mapping[str, Any],
    workspace: Optional[str],
    *,
    hub_url: Optional[str] = None,
    calls: Optional[Mapping[str, CallFacts]] = None,
    grants: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """What Workspace only would decide, for an Ask me card. Never raises."""
    try:
        decided = decide_permission(
            params,
            posture=WORKSPACE_PERMISSION_MODE,
            workspace=workspace,
            hub_url=hub_url,
            calls=calls or {},
            grants=grants,
        )
        verdict = {"allow": decided["outcome"] == ALLOW, "reason": decided["reason"]}
        if verdict["allow"] and _tool_call(params).get("name") in _SHELL_TOOLS:
            verdict["reason"] = f"{verdict['reason']}; a shell command is read, not sandboxed"
        return verdict
    except Exception:  # noqa: BLE001 - a card detail must never fail the card
        return None


def permission_label(params: Mapping[str, Any], calls: Mapping[str, CallFacts]) -> str:
    """The readable name of what a request asks for, for the card and a refusal row. A sub-agent's
    request says so."""
    tool_call = _tool_call(params)
    name = _name_of(tool_call, calls)
    raw = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
    if name == CODE_TOOL:
        hub = hub_tools_of(raw.get("code"))
        if hub:
            label = ", ".join(f"{HUB_MCP_SERVER_NAME}/{tool}" for tool in hub)
        else:
            named = sorted({ns for ns, _tool in code_tools(raw.get("code")) or []})
            label = "OpenCode code calling " + (", ".join(named) if named else "unreadable tools")
    else:
        label = OPENCODE_PERMISSION_LABELS.get(name or "", OTHER_REQUEST_LABEL)
    if child_session(tool_call):
        label = f"a sub-agent's {label.removeprefix('a ').removeprefix('an ')}"
    return label[:128]


def permission_subject(params: Mapping[str, Any], calls: Mapping[str, CallFacts]) -> Dict[str, Any]:
    """What a request asks about, in the shape the card and the refusal recorder read."""
    tool_call = _tool_call(params)
    raw = tool_call.get("rawInput")
    tool_input: Dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    locations = tool_call.get("locations")
    if isinstance(locations, list) and locations:
        tool_input["locations"] = locations
    child = child_session(tool_call)
    return {
        "tool_name": permission_label(params, calls),
        "tool_input": tool_input,
        "kind": tool_call.get("kind"),
        "tool_call_id": tool_call.get("toolCallId"),
        "subagent": bool(child),
    }


# --- The event mapper ----------------------------------------------------------------------------

_TOOL_LABELS: Dict[str, Tuple[str, str]] = {
    **dict.fromkeys(_SHELL_TOOLS, ("shell", "command")),
    **dict.fromkeys(_EDIT_TOOLS, ("edit", "file_change")),
    **{name: (name, "other") for name in _READ_TOOLS | _FETCH_TOOLS | _SESSION_TOOLS},
    SUBAGENT_TOOL: (SUBAGENT_TOOL, "other"),
}


class OpenCodeEventMapper(CopilotEventMapper):
    """Copilot's mapper, reading OpenCode's tool names and its compaction and sub-agent reports."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        #: Background sub-agents this turn started, by their session id.
        self.subagents: Dict[str, Dict[str, Any]] = {}

    def _label(self, update: Mapping[str, Any]) -> Tuple[str, str]:
        call_id = update.get("toolCallId")
        facts = self.calls.get(call_id) if isinstance(call_id, str) else None
        if facts is not None and facts.mcp_server:
            return f"{facts.mcp_server}-{facts.mcp_tool or '?'}", "mcp"
        name = update.get("name") if isinstance(update.get("name"), str) else None
        name = name or (facts.tool_name if facts is not None else None)
        if name in _TOOL_LABELS:
            return _TOOL_LABELS[name]
        if name:
            return name, "other"
        return super()._label(update)

    def on_session_update(self, update: Mapping[str, Any]) -> List[RunEvent]:
        if not isinstance(update, Mapping):
            return []
        kind = update.get("sessionUpdate")
        if kind == "session_info_update":
            return self.flush() + self._opencode_compaction(update)
        events = super().on_session_update(update)
        if kind == "tool_call_update" and update.get("status") == "completed":
            events += self._subagent_started(update)
        return events

    def _opencode_compaction(self, update: Mapping[str, Any]) -> List[RunEvent]:
        meta = update.get("_meta") if isinstance(update.get("_meta"), dict) else {}
        report = meta.get("opencode/compaction")
        if not isinstance(report, dict):
            return []
        state = report.get("status")
        reason = report.get("reason")
        how = "as requested" if reason == "manual" else "automatically"
        facts = {"trigger": reason if isinstance(reason, str) and reason else None}
        if state == "completed":
            return [
                status_event(
                    "compacted", summary=f"OpenCode compacted this conversation {how}.", facts=facts
                )
            ]
        if state == "failed":
            return [
                diagnostic_event(
                    stream="opencode",
                    severity="warning",
                    summary="OpenCode's compaction failed; the conversation was not compacted.",
                    code="opencode.compaction_failed",
                    facts=facts,
                )
            ]
        return []

    def _subagent_started(self, update: Mapping[str, Any]) -> List[RunEvent]:
        call_id = update.get("toolCallId")
        facts = self.calls.get(call_id) if isinstance(call_id, str) else None
        if facts is None or facts.tool_name != SUBAGENT_TOOL:
            return []
        raw_output = update.get("rawOutput") if isinstance(update.get("rawOutput"), dict) else {}
        meta = raw_output.get("metadata") if isinstance(raw_output.get("metadata"), dict) else {}
        session = meta.get("sessionID")
        if not isinstance(session, str) or not session or session in self.subagents:
            return []
        raw = update.get("rawInput") if isinstance(update.get("rawInput"), dict) else {}
        name = raw.get("description") or raw.get("agent") or "An OpenCode sub-agent"
        self.subagents[session] = {"call_id": call_id, "status": meta.get("status")}
        return [
            status_event(
                "subagent_started",
                summary=f"{name} started",
                facts={"call_id": call_id, "agent_name": raw.get("agent"), "session": session},
            )
        ]


# --- Usage ---------------------------------------------------------------------------------------


def usage_sample(
    update: Mapping[str, Any], *, model: Optional[str]
) -> Optional[ContextUsageSample]:
    """`usage_update {used, size}` as the context meter's sample, against the window OpenCode
    reports for the model the session runs (FR-9)."""
    sample = copilot_acp.usage_sample(update, model=model)
    if sample is not None:
        sample.source = "opencode_acp"
    return sample


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


#: The key `usage_accounting.settle_opencode_cost` reads: the session's cost, as OpenCode's
#: `usage_update.cost.amount` last reported it, in micro-dollars.
SESSION_COST_KEY = "opencode_cost_usd_micros"


@dataclass
class OpenCodeUsageLedger:
    """One turn's accounting: each prompt's `usage` added up, and the session's cost as the last
    `usage_update` stated it (settled against the session's previous turn when the run is
    recorded)."""

    model: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    prompts: int = 0
    cost_micros: Optional[int] = None
    refusal: Optional[Dict[str, Any]] = None
    _seen: Dict[str, bool] = field(default_factory=dict)

    @property
    def refused(self) -> bool:
        return self.refusal is not None

    def observe_prompt_result(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        self.prompts += 1
        for key, attr in (
            ("inputTokens", "input_tokens"),
            ("outputTokens", "output_tokens"),
            ("cachedReadTokens", "cache_read_tokens"),
            ("cachedWriteTokens", "cache_write_tokens"),
            ("thoughtTokens", "reasoning_tokens"),
            ("totalTokens", "total_tokens"),
        ):
            value = _int(usage.get(key))
            if value is not None:
                setattr(self, attr, getattr(self, attr) + value)
                self._seen[attr] = True

    def observe_usage_update(self, update: Mapping[str, Any]) -> None:
        cost = update.get("cost") if isinstance(update.get("cost"), dict) else {}
        amount = cost.get("amount")
        currency = cost.get("currency")
        if (
            isinstance(amount, (int, float))
            and not isinstance(amount, bool)
            and amount >= 0
            and currency in (None, "USD")
        ):
            self.cost_micros = int(round(amount * 1_000_000))

    def finish(self) -> Optional[AccountingSample]:
        if not self.prompts and self.cost_micros is None and self.refusal is None:
            return None
        sample = AccountingSample(
            source="opencode_acp",
            model=self.model,
            allowance=self.refusal,
            session_totals=(
                {SESSION_COST_KEY: self.cost_micros} if self.cost_micros is not None else None
            ),
        )
        if self.prompts:
            for attr in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "reasoning_tokens",
                "total_tokens",
            ):
                setattr(sample, attr, getattr(self, attr) if self._seen.get(attr) else None)
        return sample


#: A provider's usage refusal, read from OpenCode's error text: it reports none in a structured
#: field (recorded: a provider's refusal is `-32000` with `data: {}`).
_USAGE_REFUSAL_RE = re.compile(
    r"rate.?limit|quota|usage limit|insufficient[_ ](?:credit|balance|quota|funds)|"
    r"too many requests|\b429\b|credit balance|billing",
    re.IGNORECASE,
)
_RETRY_AFTER_RE = re.compile(r"retry(?:ing)?[ -]after[:\s]+(\d+)\s*(ms|s|sec|seconds?)?", re.I)
_AUTH_RE = re.compile(r"authentication required|unauthori[sz]ed|invalid api key|\b401\b", re.I)


def usage_refusal(message: str, provider: str, *, now: float) -> Optional[Dict[str, Any]]:
    """The allowance reading a provider's usage refusal writes (`provider_allowance`), or None.
    `resetsAt` only when the provider said when: without one there is nothing to hold until, as
    for Claude and Copilot."""
    if not isinstance(message, str) or not _USAGE_REFUSAL_RE.search(message):
        return None
    reading: Dict[str, Any] = {"status": "rejected", "provider": provider}
    retry = _RETRY_AFTER_RE.search(message)
    if retry:
        seconds = int(retry.group(1))
        if (retry.group(2) or "s").lower() == "ms":
            seconds = max(1, seconds // 1000)
        reading["resetsAt"] = int(now + seconds)
    return reading


# --- The turn ------------------------------------------------------------------------------------


def _options(response: Mapping[str, Any]) -> List[Dict[str, Any]]:
    options = response.get("configOptions") if isinstance(response, Mapping) else None
    return [o for o in options if isinstance(o, dict)] if isinstance(options, list) else []


def _current(options: Sequence[Mapping[str, Any]], option_id: str) -> Optional[str]:
    for option in options:
        if option.get("id") == option_id:
            value = option.get("currentValue")
            return value if isinstance(value, str) else None
    return None


def _offered(options: Sequence[Mapping[str, Any]], option_id: str) -> Optional[List[str]]:
    for option in options:
        if option.get("id") == option_id:
            return [
                str(v.get("value"))
                for v in option.get("options") or []
                if isinstance(v, dict) and v.get("value") is not None
            ]
    return None


def _is_missing_session(exc: CopilotACPError) -> bool:
    return exc.code in (INVALID_PARAMS_CODE, copilot_acp.SESSION_NOT_FOUND_CODE) and (
        SESSION_NOT_FOUND_TEXT in str(exc).lower() or exc.code == copilot_acp.SESSION_NOT_FOUND_CODE
    )


def mcp_servers(mcp_command: Optional[Sequence[str]]) -> List[Dict[str, Any]]:
    """The Hub's tool server as ACP's `mcpServers` entry (stdio). Its environment is the run's,
    inherited (recorded), so `env` names nothing."""
    if not mcp_command:
        return []
    return [
        {
            "name": HUB_MCP_SERVER_NAME,
            "command": str(mcp_command[0]),
            "args": [str(part) for part in mcp_command[1:]],
            "env": [],
        }
    ]


def _context_block(per_turn: Optional[str], tools: Optional[str]) -> str:
    parts = [OPENCODE_TURN_CONTEXT_HEAD]
    for part in (per_turn, tools):
        if part and part.strip():
            parts.append(part)
    return "\n\n".join(parts)


async def run_turn(
    req: "RpcTurnRequest", cb: "RpcCallbacks", *, executable: Sequence[str]
) -> TurnOutcome:
    """Drive one OpenCode turn and return how it ended.

    Order: spawn `opencode acp` with the run's environment (the trigger made it the agent's
    Hub-owned home) -> `initialize` (version gate) -> `session/load` of the conversation's session,
    or `session/new` (a missing session starts a new one, said to the operator) -> `on_session`
    -> the model and effort, read back -> `session/prompt` with this turn's context and the
    message. A refusal that cancelled the prompt is followed once (D5); a background sub-agent is
    waited for. Raises only before the prompt is written; returns a `TurnOutcome` after.
    """
    posture = copilot_acp.posture_for(req.permission_mode, yolo=req.yolo)
    spec_turn = bool(req.restrict_spec_writes)
    env = req.env or {}
    run_grants = env.get("AW_REACH_GRANTS") or ""
    run_hub_url = env.get("HUB_URL")
    run_id = env.get("AW_RUN_ID")
    workspace = req.workspace
    session_cwd = req.cwd or workspace
    if not session_cwd:
        raise CopilotACPError("An OpenCode turn needs a working directory for its session.")
    on_event = cb.on_event

    calls: Dict[str, CallFacts] = {}
    ledger = OpenCodeUsageLedger(model=req.model)
    mapper = OpenCodeEventMapper(told_access_path=req.told_access_path, requested_model=req.model)
    mapper.calls = calls
    quiet = cb.quiet
    state: Dict[str, Any] = {
        "armed": False,
        "session_id": None,
        "session": None,
        "cancel_sent_at": None,
        "interrupted": False,
        "last_refusal": None,
        "root_activity": 0,
        "pending_requests": 0,
        "root_session": None,
    }

    async def emit(events: List[RunEvent]) -> None:
        for event in events:
            await on_event(event)

    async def send_cancel() -> None:
        if state["cancel_sent_at"] is not None or state["session"] is None:
            return
        state["cancel_sent_at"] = asyncio.get_running_loop().time()
        with contextlib.suppress(Exception):
            await state["session"].notify("session/cancel", {"sessionId": state["session_id"]})

    async def check_interrupt() -> None:
        if state["interrupted"]:
            return
        try:
            stop = cb.should_interrupt()
        except Exception:  # noqa: BLE001 - a broken stop check is not a stop
            return
        if stop:
            state["interrupted"] = True
            await send_cancel()

    async def on_notification(method: str, params: Dict[str, Any]) -> None:
        if method != "session/update":
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if kind in ("tool_call", "tool_call_update"):
            track_call(calls, update)
        if not state["armed"]:
            return  # replayed history, available commands: dropped
        if kind == "usage_update":
            ledger.observe_usage_update(update)
            sample = usage_sample(update, model=ledger.model)
            if sample is not None:
                await cb.on_usage(sample)
            return
        if kind == "agent_message_chunk" and mapper._chunk_text(update).strip():
            state["root_activity"] += 1
            state["last_refusal"] = None
        elif kind == "tool_call" and not child_session(update):
            state["root_activity"] += 1
            refusal = state["last_refusal"]
            if refusal is not None and update.get("toolCallId") != refusal["tool_call_id"]:
                state["last_refusal"] = None
        await emit(mapper.on_session_update(update))
        await check_interrupt()

    def record_refusal(subject: Mapping[str, Any], *, operator: bool, no_channel: bool) -> None:
        # A sub-agent's refusal ends only its call: the turn is not continued for it (FR-10).
        if subject.get("subagent"):
            return
        if operator and subject.get("card_status") == "expired":
            reason = "nobody answered the approval card in time"
        elif operator:
            reason = None
        elif no_channel:
            reason = "no operator channel was available to approve it"
        else:
            reason = subject.get("reason") or "the Hub could not decide it"
        state["last_refusal"] = {
            "tool_call_id": subject.get("tool_call_id"),
            "label": subject.get("tool_name") or "a tool call",
            "reason": reason,
            "decided_by": "operator" if operator else "hub",
            "card_expired": operator and subject.get("card_status") == "expired",
        }

    async def answer_permission(params: Dict[str, Any]) -> Dict[str, Any]:
        tool_call = _tool_call(params)
        track_call(calls, tool_call)
        subject = permission_subject(params, calls)
        call_id = tool_call.get("toolCallId")
        if state["armed"] and subject["subagent"] and call_id not in mapper._tools:
            # A sub-agent's call can reach the Hub only as its request (recorded): it is put on
            # the timeline here, so the sub-agent's activity shows (FR-10).
            await emit(mapper.on_session_update({**tool_call, "sessionUpdate": "tool_call"}))
        asked_operator = False
        try:
            decided = await asyncio.to_thread(
                decide_permission,
                params,
                posture=posture,
                workspace=workspace,
                hub_url=run_hub_url,
                calls=dict(calls),
                spec_turn=spec_turn,
                grants=run_grants,
            )
            outcome = decided.get("outcome")
            if outcome == ASK_OPERATOR:
                asked_operator = True
                allowed = False
                subject["workspace_verdict"] = await asyncio.to_thread(
                    workspace_verdict,
                    params,
                    workspace,
                    hub_url=run_hub_url,
                    calls=dict(calls),
                    grants=run_grants,
                )
                allowed = bool(await cb.request_approval(PERMISSION_METHOD, subject))
            else:
                allowed = outcome == ALLOW
            subject["reason"] = decided.get("reason")
        except Exception:  # noqa: BLE001 - a client error while deciding answers reject
            logger.warning("answering an OpenCode permission request failed", exc_info=True)
            allowed = False
        result = permission_answer(params, allowed)
        if not allowed:
            record_refusal(subject, operator=asked_operator, no_channel=False)
            if subject.get("subagent"):
                await emit(
                    mapper.flush()
                    + mapper.on_session_update(
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": call_id,
                            "status": "failed",
                            "rawOutput": {"error": "refused"},
                        }
                    )
                    + [
                        diagnostic_event(
                            stream="opencode",
                            severity="info",
                            summary=(
                                f"A sub-agent's call was refused ({subject['tool_name']}); only "
                                "that call was refused, and the turn continues."
                            ),
                            code="opencode.subagent_call_refused",
                            facts={"tool_call_id": subject.get("tool_call_id")},
                        )
                    ]
                )
            if not asked_operator:
                with contextlib.suppress(Exception):
                    await cb.on_refusal(PERMISSION_METHOD, subject)
        return result

    async def on_server_request(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == PERMISSION_METHOD:
            state["pending_requests"] += 1
            try:
                return await answer_permission(params)
            finally:
                state["pending_requests"] -= 1
                if state["armed"]:
                    await check_interrupt()
        raise CopilotACPError(f"Method not found: {method}", code=copilot_acp.METHOD_NOT_FOUND_CODE)

    async def deliver_accounting(outcome: TurnOutcome) -> TurnOutcome:
        try:
            sample = ledger.finish()
            if sample is not None:
                await cb.on_accounting(sample)
        except Exception:  # noqa: BLE001 - a returned outcome is never turned into a raise
            logger.warning("recording an OpenCode turn's usage failed", exc_info=True)
        return outcome

    session = await ACPProcess.spawn(
        [*executable, "acp"],
        cwd=session_cwd,
        env=req.env,
        on_notification=on_notification,
        on_server_request=on_server_request,
    )
    state["session"] = session
    prompt_written = False
    try:
        init = await session.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        info = init.get("agentInfo") if isinstance(init.get("agentInfo"), dict) else {}
        version = info.get("version")
        parsed = parse_version(version if isinstance(version, str) else "")
        if parsed is None or parsed < MIN_VERSION:
            shown = version if isinstance(version, str) and version else "(unknown version)"
            raise CopilotACPError(
                f"OpenCode {shown} is older than the {MIN_VERSION_TEXT} AgentWeave needs. Upgrade "
                "it (opencode upgrade), then try again."
            )

        new_params = {"cwd": session_cwd, "mcpServers": mcp_servers(req.mcp_command)}
        response: Dict[str, Any] = {}
        session_id: Optional[str] = None
        if req.resume_session_id:
            try:
                response = await session.request(
                    "session/load",
                    {"sessionId": req.resume_session_id, **new_params},
                    timeout=SESSION_REQUEST_TIMEOUT_SECONDS,
                )
                session_id = req.resume_session_id
            except CopilotACPError as exc:
                if not _is_missing_session(exc):
                    raise
                await on_event(
                    diagnostic_event(
                        stream="opencode",
                        severity="info",
                        summary=(
                            f"OpenCode had no saved session {req.resume_session_id}; a new one was "
                            "started, and the earlier turns of this conversation are not in it."
                        ),
                        code="opencode.session_missing",
                    )
                )
                if cb.on_session_missing is not None:
                    await cb.on_session_missing(req.resume_session_id)
        if session_id is None:
            response = await session.request(
                "session/new", new_params, timeout=SESSION_REQUEST_TIMEOUT_SECONDS
            )
            session_id = response.get("sessionId") if isinstance(response, dict) else None
            if not isinstance(session_id, str) or not session_id:
                raise CopilotACPError("OpenCode's session/new answered no sessionId.")
        state["session_id"] = session_id
        await cb.on_session(session_id)

        options = _options(response)
        # The model the runner names, read back; OpenCode keeps its own when it cannot.
        if req.model and _current(options, "model") != req.model:
            try:
                chosen = await session.request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "model", "value": req.model},
                )
                options = _options(chosen) or options
            except CopilotACPError as exc:
                logger.info("OpenCode refused the model %s: %s", req.model, exc)
        running = _current(options, "model")
        if req.model and running != req.model:
            raise CopilotACPError(
                f"OpenCode could not run the model {req.model}"
                + (f" (it offered {running})" if running else "")
                + ". Check that its provider is signed in."
            )
        ledger.model = running or req.model
        effort = (req.control_overrides or {}).get("effort")
        if effort:
            for option_id in ("effort", "variant", "reasoning"):
                offered = _offered(options, option_id)
                if offered is None:
                    continue
                if effort in offered and _current(options, option_id) != effort:
                    with contextlib.suppress(CopilotACPError):
                        chosen = await session.request(
                            "session/set_config_option",
                            {"sessionId": session_id, "configId": option_id, "value": effort},
                        )
                        options = _options(chosen) or options
                break
        # The agent OpenCode runs as: its default `build`, never `plan` left from a load.
        if _current(options, "mode") not in (None, "build"):
            with contextlib.suppress(CopilotACPError):
                await session.request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "mode", "value": "build"},
                )

        blocks = [
            {
                "type": "text",
                "text": _context_block(req.per_turn_context, req.tool_surface_context),
            },
            {"type": "text", "text": req.prompt},
        ]
        state["armed"] = True
        prompt_written = True
        outcome = await _await_prompt(
            session,
            session_id,
            blocks,
            state=state,
            mapper=mapper,
            ledger=ledger,
            emit=emit,
            check_interrupt=check_interrupt,
            quiet=quiet,
            run_id=run_id,
        )
        return await deliver_accounting(outcome)
    finally:
        if quiet is not None:
            quiet.end()
        forced = bool(state.get("close_forced")) if prompt_written else False
        await session.close(force=forced)


async def _send_and_wait(
    session: Any,
    session_id: str,
    blocks: List[Dict[str, Any]],
    *,
    state: Dict[str, Any],
    ledger: OpenCodeUsageLedger,
    check_interrupt: Any,
    quiet: Any,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[BaseException]]:
    """One prompt, waited for with no time limit (FR-8): it ends on the result, a failure, or
    `CANCEL_GRACE_SECONDS` after a Stop. Every poll hands the quiet watch the moment OpenCode last
    sent anything."""
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(
        session.request("session/prompt", {"sessionId": session_id, "prompt": blocks}, timeout=None)
    )
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=POLL_SECONDS)
            if done:
                break
            await check_interrupt()
            if quiet is not None:
                if state["interrupted"]:
                    quiet.stop()
                else:
                    # A wait on the operator's card pauses the watch itself (`run_waits`).
                    quiet.check(getattr(session, "last_message_at", None))
            sent = state["cancel_sent_at"]
            if sent is not None and loop.time() - sent >= CANCEL_GRACE_SECONDS:
                break
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
    result: Optional[Dict[str, Any]] = None
    failure: Optional[str] = None
    error: Optional[BaseException] = None
    if not task.cancelled():
        error = task.exception()
        if isinstance(error, (AppServerError, asyncio.TimeoutError, OSError)):
            failure = str(error) or type(error).__name__
        elif error is not None:
            logger.warning("OpenCode's prompt ended with an unexpected error", exc_info=error)
            failure = f"{type(error).__name__}: {error}"
        else:
            result = task.result()
    if isinstance(result, dict):
        ledger.observe_prompt_result(result.get("usage"))
    return result, failure, error


async def _settle_background(
    session: Any, *, state: Dict[str, Any], check_interrupt: Any, quiet: Any
) -> None:
    """After the prompt answered, while a background sub-agent may still be working: listen until
    OpenCode has sent nothing for `BACKGROUND_SETTLE_SECONDS` and nothing waits on an answer, the
    process ends, or a Stop (whose cancel is given its grace)."""
    loop = asyncio.get_running_loop()
    while session.is_running():
        await asyncio.sleep(POLL_SECONDS)
        await check_interrupt()
        sent = state["cancel_sent_at"]
        if sent is not None:
            if loop.time() - sent >= CANCEL_GRACE_SECONDS:
                return
            continue
        if quiet is not None:
            quiet.check(getattr(session, "last_message_at", None))
        if state["pending_requests"]:
            continue
        last = getattr(session, "last_message_at", None) or loop.time()
        if loop.time() - last >= BACKGROUND_SETTLE_SECONDS:
            return


async def _await_prompt(
    session: Any,
    session_id: str,
    blocks: List[Dict[str, Any]],
    *,
    state: Dict[str, Any],
    mapper: OpenCodeEventMapper,
    ledger: OpenCodeUsageLedger,
    emit: Any,
    check_interrupt: Any,
    quiet: Any,
    run_id: Optional[str],
) -> TurnOutcome:
    """The prompt, at most `REFUSAL_CONTINUATIONS_PER_TURN` follow-ups after a refusal cancelled
    it (D5), the wait for background sub-agents, and how the turn ended."""

    async def say(code: str, severity: str, summary: str, facts: Dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            await emit(
                mapper.flush()
                + [
                    diagnostic_event(
                        stream="opencode",
                        severity=severity,
                        summary=summary,
                        code=code,
                        facts=facts,
                    )
                ]
            )

    result, failure, error = await _send_and_wait(
        session,
        session_id,
        blocks,
        state=state,
        ledger=ledger,
        check_interrupt=check_interrupt,
        quiet=quiet,
    )
    stop_reason = (result or {}).get("stopReason")
    logger.info("OpenCode prompt 1 of run %s ended: stopReason=%r", run_id, stop_reason)
    continuations = 0
    ended_on_refusal = False
    continuation_failure: Optional[str] = None
    while True:
        refusal = state["last_refusal"]
        if not (
            refusal is not None
            and stop_reason in ("cancelled", "end_turn")
            and failure is None
            and not state["interrupted"]
            and state["cancel_sent_at"] is None
        ):
            break
        await check_interrupt()
        if state["interrupted"]:
            break
        facts = copilot_acp._refusal_facts(refusal, continuations)
        if continuations >= REFUSAL_CONTINUATIONS_PER_TURN:
            ended_on_refusal = True
            await say(
                "opencode.turn_ended_on_refusal",
                "warning",
                f"The turn ended on a refused call ({facts['label']}): {facts['reason']}.",
                facts,
            )
            break
        text = refusal_continuation_text(refusal)
        await say(
            "opencode.refusal_continued",
            "info",
            f"OpenCode ended the turn on a refused call ({facts['label']}): {facts['reason']}. "
            "The Hub told it why and asked it to continue.",
            facts,
        )
        state["last_refusal"] = None
        continuations += 1
        activity_before = state["root_activity"]
        result, failed, error = await _send_and_wait(
            session,
            session_id,
            [{"type": "text", "text": text}],
            state=state,
            ledger=ledger,
            check_interrupt=check_interrupt,
            quiet=quiet,
        )
        if state["interrupted"]:
            break
        if failed is not None or result is None:
            failed = failed or "OpenCode's follow-up prompt returned no result"
            if state["root_activity"] > activity_before:
                continuation_failure = failed
            else:
                ended_on_refusal = True
                await say(
                    "opencode.refusal_continuation_failed",
                    "warning",
                    f"The Hub's follow-up after a refused call ({facts['label']}) failed "
                    f"({failed}); the turn ended on the refusal.",
                    {**facts, "error": failed},
                )
            break
        stop_reason = result.get("stopReason")

    if (
        mapper.subagents
        and failure is None
        and not state["interrupted"]
        and state["cancel_sent_at"] is None
    ):
        await emit(mapper.flush())
        await _settle_background(session, state=state, check_interrupt=check_interrupt, quiet=quiet)
    await emit(mapper.finish())

    state["close_forced"] = bool(
        state["cancel_sent_at"] is not None or failure is not None or result is None
    )
    error_kind: Optional[str] = None
    retryable: Optional[bool] = None
    if failure is not None and isinstance(error, CopilotACPError):
        provider = (ledger.model or "opencode").split("/", 1)[0]
        reading = usage_refusal(str(error), provider, now=_now())
        if reading is not None:
            ledger.refusal = reading
            error_kind, retryable = "quota", False
            failure = f"OpenCode's provider {provider} refused the turn: {error}"
        elif _AUTH_RE.search(str(error)):
            error_kind, retryable = "authentication", False
        await emit([error_event(code=f"opencode.{error_kind or 'error'}", message=str(failure))])
    # A prompt cancelled with no refusal behind it was cancelled by a Stop or by OpenCode itself.
    cancelled = stop_reason == "cancelled" and not continuations and state["last_refusal"] is None
    if state["interrupted"] or cancelled:
        status, err = "interrupted", None
    elif failure is not None:
        status, err = "failed", failure
    elif continuation_failure is not None:
        status, err = "failed", continuation_failure
    else:
        status, err = "completed", None
    return TurnOutcome(
        session_id=session_id,
        status=status,
        error=err,
        exit_code=session.returncode,
        stderr_tail=session.stderr_tail() or None,
        retryable=retryable,
        error_kind=error_kind,
        stop_reason=stop_reason,
        ended_on_refusal=ended_on_refusal,
        refusal_continuations=continuations,
    )


def _now() -> float:
    return time.time()
