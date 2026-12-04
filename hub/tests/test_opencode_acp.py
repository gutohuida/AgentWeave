"""OpenCode turns over ACP (`opencode-is-a-fourth-runner`, task `acp-transport`).

Every turn here replays traffic the real OpenCode v2.4.4 sent, recorded by
`fixtures/opencode/record_acp.py` (its README says what each recording showed). `_Replay` stands in
for `ACPProcess`: it walks a recording in wire order, delivering each message OpenCode sent to
`run_turn`'s handlers and answering each request `run_turn` makes with the response OpenCode gave
to the recorded client's request of that method; a notification the recorded client sent (a
`session/cancel`) holds the rest of the recording until `run_turn` sends it too. What OpenCode sent
after a prompt's answer (a background sub-agent) is delivered after the answer, as it arrived.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from hub import opencode_acp
from hub.copilot_acp import CopilotACPError, refusal_continuation_text
from hub.provider_allowance import allowance_refusal
from hub.runner_adapters import ADAPTERS, get_adapter
from hub.runner_adapters.base import AccessAxes, RpcCallbacks, RpcTurnRequest

FIXTURES = Path(__file__).parent / "fixtures" / "opencode"


def recording(name: str, workspace: Path) -> List[Dict[str, Any]]:
    text = (FIXTURES / f"acp-{name}.jsonl").read_text(encoding="utf-8")
    if sys.platform != "win32":
        # Recorded on Windows: a path under the workspace is `<WS>\\name`, which on POSIX would
        # name a file beside the workspace, not inside it, and be judged outside.
        text = text.replace("<WS>\\\\", "<WS>/")
    ws = str(workspace).replace("\\", "\\\\")
    return [json.loads(line.replace("<WS>", ws)) for line in text.splitlines() if line.strip()]


class _Replay:
    """`ACPProcess`'s surface, played from a recording."""

    def __init__(self, script, on_notification, on_server_request, *, pace=None) -> None:
        self.script = list(script)
        # With *pace*, each message OpenCode sent is delivered at its recorded time times *pace*.
        self.pace = pace
        self.started: Optional[float] = None
        self.pos = 0
        self.on_notification = on_notification
        self.on_server_request = on_server_request
        self.sent: List[Dict[str, Any]] = []
        self.answers: List[Dict[str, Any]] = []
        self.notified = asyncio.Event()
        self.last_message_at: Optional[float] = None
        self.returncode: Optional[int] = None
        self.closed = False
        self.background: Optional[asyncio.Task] = None

    def is_running(self) -> bool:
        return not self.closed

    def stderr_tail(self) -> str:
        return ""

    async def _deliver(self, msg: Dict[str, Any], t: Optional[float] = None) -> None:
        if self.pace is not None and t is not None:
            loop = asyncio.get_running_loop()
            if self.started is None:
                self.started = loop.time()
            await asyncio.sleep(max(0.0, self.started + t * self.pace - loop.time()))
        self.last_message_at = asyncio.get_running_loop().time()
        if "id" in msg and "method" in msg:
            result = await self.on_server_request(msg["method"], msg.get("params") or {})
            self.answers.append(
                {"method": msg["method"], "params": msg["params"], "result": result}
            )
        else:
            await self.on_notification(msg["method"], msg.get("params") or {})

    async def _play_until_send(self) -> None:
        """Deliver what OpenCode sent next, up to the recorded client's next message."""
        while self.pos < len(self.script):
            entry = self.script[self.pos]
            msg = entry["msg"]
            if entry["dir"] == "send" and "method" in msg:
                return
            self.pos += 1
            if entry["dir"] == "recv" and "method" in msg:
                await self._deliver(msg, entry.get("t"))
            await asyncio.sleep(0)

    async def request(self, method, params, *, timeout=None):
        self.sent.append({"method": method, "params": params})
        if self.background is not None:
            await self.background
            self.background = None
        # Find the recorded client's next request of this method, skipping its answers to
        # OpenCode's requests (ours are made by `run_turn` as the messages are delivered).
        while self.pos < len(self.script):
            entry = self.script[self.pos]
            msg = entry["msg"]
            if entry["dir"] == "send" and msg.get("method") == method and "id" in msg:
                want = msg["id"]
                self.pos += 1
                break
            if entry["dir"] == "send" and "method" in msg and "id" not in msg:
                await self.notified.wait()
                self.notified.clear()
                self.pos += 1
                continue
            if entry["dir"] == "send":
                self.pos += 1
                continue
            self.pos += 1
            if "method" in msg:
                await self._deliver(msg, entry.get("t"))
        else:
            raise AssertionError(f"the recording has no {method} request left")
        while self.pos < len(self.script):
            entry = self.script[self.pos]
            msg = entry["msg"]
            if entry["dir"] == "send" and "method" in msg and "id" not in msg:
                # A notification the recorded client sent (a Stop) holds what follows it.
                await self.notified.wait()
                self.notified.clear()
                self.pos += 1
                continue
            self.pos += 1
            if entry["dir"] == "send":
                continue
            if "method" not in msg and msg.get("id") == want:
                self.last_message_at = asyncio.get_running_loop().time()
                self.background = asyncio.ensure_future(self._play_until_send())
                if "error" in msg:
                    error = msg["error"]
                    raise CopilotACPError(
                        error.get("message"), code=error.get("code"), data=error.get("data")
                    )
                return msg.get("result") or {}
            if "method" in msg:
                await self._deliver(msg, entry.get("t"))
            await asyncio.sleep(0)
        raise AssertionError(f"the recording ended before answering {method}")

    async def notify(self, method, params):
        self.sent.append({"method": method, "params": params, "notification": True})
        self.notified.set()

    async def close(self, *, force=False):
        self.closed = True
        if self.background is not None:
            self.background.cancel()


@pytest.fixture
def replay(monkeypatch):
    holder: Dict[str, Any] = {}

    def use(script, *, pace=None):
        async def spawn(cmd, *, cwd=None, env=None, on_notification=None, on_server_request=None):
            holder["argv"] = cmd
            holder["cwd"] = cwd
            holder["session"] = _Replay(script, on_notification, on_server_request, pace=pace)
            return holder["session"]

        monkeypatch.setattr(opencode_acp.ACPProcess, "spawn", staticmethod(spawn))
        return holder

    monkeypatch.setattr(opencode_acp, "BACKGROUND_SETTLE_SECONDS", 0.5)
    return use


class _Calls:
    def __init__(self, *, approve=True, stop_when=None) -> None:
        self.events: List[Any] = []
        self.usage: List[Any] = []
        self.accounting: List[Any] = []
        self.sessions: List[str] = []
        self.missing: List[str] = []
        self.cards: List[Dict[str, Any]] = []
        self.refusals: List[Dict[str, Any]] = []
        self.approve = approve
        self.stop_when = stop_when
        self.stop = False

    def callbacks(self) -> RpcCallbacks:
        async def on_event(event):
            self.events.append(event)
            if self.stop_when is not None and self.stop_when(event):
                self.stop = True

        async def on_usage(sample):
            self.usage.append(sample)

        async def on_accounting(sample):
            self.accounting.append(sample)

        async def on_session(session_id):
            self.sessions.append(session_id)

        async def on_missing(session_id):
            self.missing.append(session_id)

        async def request_approval(method, subject):
            self.cards.append(dict(subject))
            return self.approve(subject) if callable(self.approve) else self.approve

        async def on_refusal(method, subject):
            self.refusals.append(dict(subject))

        return RpcCallbacks(
            on_event=on_event,
            on_usage=on_usage,
            on_accounting=on_accounting,
            on_session=on_session,
            should_interrupt=lambda: self.stop,
            request_approval=request_approval,
            on_refusal=on_refusal,
            on_session_missing=on_missing,
        )

    def kinds(self, kind: str) -> List[Any]:
        return [e for e in self.events if e.kind == kind]

    def codes(self) -> List[Optional[str]]:
        return [(e.payload or {}).get("code") for e in self.events]


def _request(workspace: Path, **overrides: Any) -> RpcTurnRequest:
    values: Dict[str, Any] = dict(  # noqa: C408
        cli=None,
        cwd=str(workspace),
        env={"HUB_URL": "http://127.0.0.1:8010", "AW_RUN_ID": "run-oc"},
        prompt="Write notes.txt.",
        model="opencode/big-pickle",
        resume_session_id=None,
        yolo=False,
        mcp_command=None,
        config_overrides=None,
        permission_mode="workspace",
        workspace=str(workspace),
        extra_flags=None,
        restrict_spec_writes=False,
        per_turn_context="Your task is OCFR-4.",
        tool_surface_context="Your tools: tools.agentweave.send_message",
    )
    values.update(overrides)
    return RpcTurnRequest(**values)


async def _turn(workspace, calls, **overrides):
    return await opencode_acp.run_turn(
        _request(workspace, **overrides), calls.callbacks(), executable=["opencode"]
    )


def _session_of(name: str) -> str:
    for line in (FIXTURES / f"acp-{name}.jsonl").read_text(encoding="utf-8").splitlines():
        msg = json.loads(line)["msg"]
        result = msg.get("result") or {}
        if result.get("sessionId"):
            return result["sessionId"]
        if msg.get("method") == "session/load":
            return msg["params"]["sessionId"]
    raise AssertionError(name)


# --- turn-parity ---------------------------------------------------------------------------------


async def test_a_turn_maps_its_tool_call_message_and_usage(replay, tmp_path):
    """Criterion hub-tools-and-instructions (what the transport sends) and FR-5's timeline, on
    `acp-tool_allowed.jsonl`."""
    held = replay(recording("tool_allowed", tmp_path))
    calls = _Calls()
    outcome = await _turn(tmp_path, calls, mcp_command=["py", "-I", "mcp_server.py"])

    assert outcome.status == "completed" and outcome.stop_reason == "end_turn"
    assert held["argv"] == ["opencode", "acp"]
    session = held["session"]
    new = next(s for s in session.sent if s["method"] == "session/new")
    # The Hub's tool server is named over ACP, where OpenCode starts it (`acp-mcp.jsonl`).
    assert new["params"]["mcpServers"] == [
        {"name": "agentweave", "command": "py", "args": ["-I", "mcp_server.py"], "env": []}
    ]
    prompt = next(s for s in session.sent if s["method"] == "session/prompt")["params"]["prompt"]
    assert prompt[0]["text"].startswith(opencode_acp.OPENCODE_TURN_CONTEXT_HEAD)
    assert "Your task is OCFR-4." in prompt[0]["text"]
    assert "tools.agentweave.send_message" in prompt[0]["text"]
    assert prompt[1] == {"type": "text", "text": "Write notes.txt."}
    # The write was judged inside the workspace and allowed once, never always.
    assert [a["result"] for a in session.answers] == [
        {"outcome": {"outcome": "selected", "optionId": "once"}}
    ]
    assert calls.cards == [] and calls.refusals == []

    uses = calls.kinds("tool_use")
    assert [(u.payload["tool"], u.payload["category"]) for u in uses] == [("edit", "file_change")]
    assert calls.kinds("tool_result") and not calls.kinds("tool_result")[0].payload.get("is_error")
    assert [e.content for e in calls.kinds("text")] == ["DONE"]
    assert calls.sessions == [_session_of("tool_allowed")]


async def test_usage_meets_the_context_meter_and_the_turns_accounting(replay, tmp_path):
    """Criterion context-measured-against-model-window: the meter's denominator is the window
    OpenCode reported for the model (`usage_update.size`), not a fixed figure."""
    replay(recording("tool_allowed", tmp_path))
    calls = _Calls()
    await _turn(tmp_path, calls)

    script = recording("tool_allowed", tmp_path)
    reported = next(
        e["msg"]["params"]["update"]
        for e in script
        if ((e["msg"].get("params") or {}).get("update") or {}).get("sessionUpdate")
        == "usage_update"
    )
    usage = next(
        e["msg"]["result"]["usage"] for e in script if (e["msg"].get("result") or {}).get("usage")
    )
    (sample,) = calls.usage
    assert sample.source == "opencode_acp" and sample.status == "measured"
    assert (sample.context_tokens, sample.limit_tokens) == (reported["used"], reported["size"])
    assert reported["size"] == 200000  # big-pickle's window, as OpenCode reported it
    assert sample.percent == round(reported["used"] / reported["size"] * 100, 2)
    assert sample.model == "opencode/big-pickle"

    (accounting,) = calls.accounting
    assert (accounting.input_tokens, accounting.output_tokens) == (
        usage["inputTokens"],
        usage["outputTokens"],
    )
    assert (accounting.cache_read_tokens, accounting.total_tokens) == (
        usage["cachedReadTokens"],
        usage["totalTokens"],
    )
    assert accounting.model == "opencode/big-pickle"
    # OpenCode priced the free model at zero: the session cost is kept, and no estimate.
    assert accounting.session_totals == {opencode_acp.SESSION_COST_KEY: 0}
    assert accounting.reported_estimate_usd_micros is None


async def test_a_follow_up_resumes_the_same_session(replay, tmp_path):
    """Criterion resume-fresh-and-stop (a), on `acp-resume.jsonl`: the history `session/load`
    replays is not put on the timeline again."""
    sid = _session_of("resume")
    held = replay(recording("resume", tmp_path))
    calls = _Calls()
    outcome = await _turn(tmp_path, calls, resume_session_id=sid, prompt="What did you create?")

    assert outcome.status == "completed" and outcome.session_id == sid
    load = next(s for s in held["session"].sent if s["method"] == "session/load")
    assert load["params"]["sessionId"] == sid
    assert not any(s["method"] == "session/new" for s in held["session"].sent)
    assert calls.sessions == [sid] and calls.missing == []
    # Only this turn's answer: the replayed write and its prompt are dropped.
    assert calls.kinds("tool_use") == []
    assert [e.content for e in calls.kinds("text")] == ["notes.txt"]


async def test_a_missing_session_starts_a_new_one_and_says_so(replay, tmp_path):
    """Criterion resume-fresh-and-stop (c): OpenCode's `-32602 session not found`
    (`acp-resume.jsonl`) starts a fresh session, and the operator is told earlier turns are not
    in it."""
    missing = [
        e
        for e in recording("resume", tmp_path)
        if e["msg"].get("method") == "session/load" or (e["msg"].get("error") or {}).get("code")
    ][-2:]
    script = missing + [
        e for e in recording("tool_allowed", tmp_path) if e["msg"].get("method") != "initialize"
    ]
    init = recording("tool_allowed", tmp_path)[:2]
    replay(init + script)
    calls = _Calls()
    outcome = await _turn(tmp_path, calls, resume_session_id="ses_doesnotexist0000000000")

    assert outcome.status == "completed"
    assert calls.missing == ["ses_doesnotexist0000000000"]
    assert calls.sessions == [_session_of("tool_allowed")]
    notice = next(
        e for e in calls.events if (e.payload or {}).get("code") == "opencode.session_missing"
    )
    assert "earlier turns of this conversation are not in it" in notice.content


async def test_stop_cancels_the_session_and_the_run_is_stopped(replay, tmp_path):
    """Criterion resume-fresh-and-stop (d), on `acp-cancel.jsonl`: Stop is `session/cancel`, and
    OpenCode's `cancelled` ends the turn as interrupted."""
    held = replay(recording("cancel", tmp_path))
    calls = _Calls(stop_when=lambda e: e.kind == "tool_use")
    outcome = await _turn(tmp_path, calls, permission_mode="bypassPermissions")

    assert outcome.status == "interrupted" and outcome.stop_reason == "cancelled"
    cancels = [s for s in held["session"].sent if s.get("notification")]
    assert cancels == [
        {
            "method": "session/cancel",
            "params": {"sessionId": _session_of("cancel")},
            "notification": True,
        }
    ]
    assert outcome.refusal_continuations == 0


async def test_a_provider_quota_refusal_holds_the_queue_and_is_not_retried(replay, tmp_path):
    """Criterion usage-refusal-holds-queue. A quota refusal could not be provoked on the free
    models; its shape is the recorded provider refusal (`acp-provider_error.jsonl`: `-32000`,
    `data: {}`) with a quota message."""
    script = recording("provider_error", tmp_path)
    for entry in script:
        error = entry["msg"].get("error")
        if error:
            error["message"] = "Rate limit exceeded: your quota is spent. Retry after 3600 s."
    replay(script)
    calls = _Calls()
    before = time.time()
    outcome = await _turn(tmp_path, calls, model="anthropic/claude-haiku-4-5")

    assert outcome.status == "failed"
    assert outcome.error_kind == "quota" and outcome.retryable is False
    assert "anthropic refused the turn" in outcome.error
    (accounting,) = calls.accounting
    refusal = allowance_refusal(accounting.allowance)
    assert refusal is not None and refusal.provider == "anthropic"
    assert before + 3599 <= refusal.resets_at.timestamp() <= time.time() + 3601


async def test_a_signed_out_provider_fails_unretryably(replay, tmp_path):
    """The recorded refusal as it came: `Authentication required`."""
    replay(recording("provider_error", tmp_path))
    calls = _Calls()
    outcome = await _turn(tmp_path, calls, model="anthropic/claude-haiku-4-5")
    assert outcome.status == "failed"
    assert outcome.error_kind == "authentication" and outcome.retryable is False
    assert calls.accounting == [] or calls.accounting[0].allowance is None


# --- approvals-and-posture -----------------------------------------------------------------------


async def test_a_refused_card_is_told_and_the_agent_continues_in_the_same_run(replay, tmp_path):
    """Criterion refusal-does-not-end-work, on `acp-tool_rejected.jsonl`: OpenCode ends the
    prompt `cancelled` on a refusal (D5); the Hub follows it once, in the same session, and the
    run completes rather than ending as cancelled."""
    held = replay(recording("tool_rejected", tmp_path))
    calls = _Calls(approve=False)
    outcome = await _turn(tmp_path, calls, permission_mode="manual")

    assert outcome.status == "completed" and outcome.refusal_continuations == 1
    (card,) = calls.cards
    assert card["tool_name"] == "a file write"
    assert card["tool_input"]["path"] == "notes.txt"
    assert card["workspace_verdict"]["allow"] is True
    assert [a["result"]["outcome"]["optionId"] for a in held["session"].answers] == ["reject"]
    prompts = [s for s in held["session"].sent if s["method"] == "session/prompt"]
    assert len(prompts) == 2
    refusal = {"label": "a file write", "decided_by": "operator", "reason": None}
    assert prompts[1]["params"]["prompt"] == [
        {"type": "text", "text": refusal_continuation_text(refusal)}
    ]
    assert prompts[1]["params"]["sessionId"] == _session_of("tool_rejected")
    assert "opencode.refusal_continued" in calls.codes()
    # The operator's own refusal is recorded through the card they answered, not here.
    assert calls.refusals == []


async def test_the_hubs_own_refusal_is_recorded_and_told(replay, tmp_path):
    """Criterion postures-govern: under Workspace only, a write outside the workspace is refused
    by the Hub, recorded as a refusal (`permission_denied`, through `on_refusal`) and told."""
    other = tmp_path / "other"
    replay(recording("tool_rejected", other))
    ws = tmp_path / "ws"
    ws.mkdir()
    calls = _Calls()
    outcome = await _turn(ws, calls, permission_mode="workspace")

    assert outcome.status == "completed" and outcome.refusal_continuations == 1
    assert calls.cards == []
    (refused,) = calls.refusals
    assert refused["tool_name"] == "a file write" and "outside" in refused["reason"]


def _params(name: str, kind: str, raw: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {
        "sessionId": "ses_x",
        "toolCall": {
            "toolCallId": f"call_{name}",
            "name": name,
            "kind": kind,
            "rawInput": raw,
            **extra,
        },
        "options": [
            {"optionId": "once", "kind": "allow_once"},
            {"optionId": "always", "kind": "allow_always"},
            {"optionId": "reject", "kind": "reject_once"},
        ],
    }


def _mcp_codes() -> Dict[str, str]:
    summary = json.loads((FIXTURES / "acp-summary.json").read_text(encoding="utf-8"))["mcp"]
    hub = summary["permissions_asked_for_mcp_call"][0]["rawInput"]["code"]
    other = summary["permissions_asked_for_execute_write"][0]["rawInput"]["code"]
    return {"hub": hub, "automation": other}


@pytest.mark.parametrize(
    "posture,inside,outside,command,hub_code,other_code",
    [
        ("manual", "ALLOW_OR_ASK", "ASK_OPERATOR", "ASK_OPERATOR", "ALLOW", "ASK_OPERATOR"),
        ("workspace", "ALLOW", "REJECT", "*", "ALLOW", "REJECT"),
        ("acceptEdits", "ALLOW", "REJECT", "REJECT", "ALLOW", "REJECT"),
        ("bypassPermissions", "ALLOW", "ALLOW", "ALLOW", "ALLOW", "ALLOW"),
    ],
)
async def test_each_posture_governs_writes_commands_and_code(
    tmp_path, posture, inside, outside, command, hub_code, other_code
):
    """Criterion postures-govern, per posture, as Copilot's judge decides them. A code call that
    reaches only the Hub's tools (recorded in `acp-mcp.jsonl`) is the Hub's own in every posture;
    one that reaches OpenCode's `automation` (recorded running a shell command) is not."""
    ws = str(tmp_path)

    def decide(params):
        return opencode_acp.decide_permission(
            params, posture=posture, workspace=ws, hub_url="http://127.0.0.1:8010", calls={}
        )["outcome"]

    write_in = _params("write", "edit", {"path": str(tmp_path / "a.txt")})
    write_out = _params("write", "edit", {"path": str(tmp_path.parent / "elsewhere" / "a.txt")})
    shell = _params("shell", "execute", {"command": "git status", "cwd": ws})
    codes = _mcp_codes()
    hub = _params("execute", "other", {"code": codes["hub"]})
    other = _params("execute", "other", {"code": codes["automation"]})

    got_inside = decide(write_in)
    assert got_inside == ("ASK_OPERATOR" if inside == "ALLOW_OR_ASK" else inside)
    assert decide(write_out) == outside
    if command != "*":
        assert decide(shell) == command
    assert decide(hub) == hub_code
    assert decide(other) == other_code


async def test_a_read_inside_the_workspace_never_raises_a_card(tmp_path):
    """Every OpenCode tool asks (the Hub's `"*": "ask"`); a read or search inside the workspace is
    allowed by the judge under every posture, Ask me included, and one outside goes to the card."""
    ws = str(tmp_path)
    for posture in ("manual", "workspace", "acceptEdits"):
        inside = _params("read", "read", {"path": str(tmp_path / "x.py")})
        grep = _params("grep", "search", {"pattern": "x"})
        for params in (inside, grep):
            assert (
                opencode_acp.decide_permission(
                    params, posture=posture, workspace=ws, hub_url="http://h", calls={}
                )["outcome"]
                == "ALLOW"
            )
    outside = _params("read", "read", {"path": str(tmp_path.parent / "secret.txt")})
    assert (
        opencode_acp.decide_permission(
            outside, posture="manual", workspace=ws, hub_url="http://h", calls={}
        )["outcome"]
        == "ASK_OPERATOR"
    )


def test_code_calls_are_the_hubs_only_when_every_name_is_a_hub_tool():
    assert opencode_acp.hub_tools_of(
        'const r = await tools.agentweave.get_task({ task_id: "X" }); return r;'
    ) == ["get_task"]
    assert opencode_acp.hub_tools_of('await tools["agentweave"]["send_message"]({})') == [
        "send_message"
    ]
    for code in (
        "await tools.agentweave.get_task({}); await tools.automation.create({})",
        "const t = tools; await t.automation.create({})",
        "await tools.agentweave.not_a_hub_tool({})",
        "await tools.agentweave[name]({})",
        "return 1",
    ):
        assert opencode_acp.hub_tools_of(code) is None, code


async def test_card_labels_name_what_is_asked(tmp_path):
    codes = _mcp_codes()
    label = opencode_acp.permission_label
    assert label(_params("shell", "execute", {"command": "ls"}), {}) == "a shell command"
    assert label(_params("execute", "other", {"code": codes["hub"]}), {}) == "agentweave/get_task"
    assert label(_params("execute", "other", {"code": codes["automation"]}), {}) == (
        "OpenCode code calling automation"
    )
    child = _params(
        "write",
        "edit",
        {"path": "sub.txt"},
        _meta={"opencode/child-session": {"id": "ses_c", "parentID": "ses_p"}},
    )
    assert label(child, {}) == "a sub-agent's file write"


async def test_a_spec_turn_writes_no_file(tmp_path):
    params = _params("write", "edit", {"path": str(tmp_path / "a.txt")})
    decided = opencode_acp.decide_permission(
        params,
        posture="bypassPermissions",
        workspace=str(tmp_path),
        hub_url="http://h",
        calls={},
        spec_turn=True,
    )
    assert decided["outcome"] == "REJECT"


# --- sub-agents ----------------------------------------------------------------------------------


async def test_a_refused_sub_agent_call_ends_only_that_call(replay, tmp_path):
    """Criterion sub-agents-governed, on `acp-subagent.jsonl`: OpenCode's sub-agent runs in the
    background, its write arriving after the parent's prompt answered. The card is raised, the
    refusal ends only the sub-agent's call (no follow-up prompt), and the turn completes."""
    held = replay(recording("subagent", tmp_path))
    calls = _Calls(approve=False)
    outcome = await _turn(tmp_path, calls, permission_mode="manual")

    assert outcome.status == "completed" and outcome.refusal_continuations == 0
    (card,) = calls.cards
    assert card["tool_name"] == "a sub-agent's file write" and card["subagent"] is True
    answers = [a["result"]["outcome"]["optionId"] for a in held["session"].answers]
    assert answers == ["once", "reject"]  # the sub-agent's start, then its refused write
    prompts = [s for s in held["session"].sent if s["method"] == "session/prompt"]
    assert len(prompts) == 1
    assert "opencode.subagent_call_refused" in calls.codes()
    # Its activity is on the timeline: its start, and the call it made.
    phases = [e.payload.get("phase") for e in calls.kinds("status")]
    assert "subagent_started" in phases
    assert any(
        u.payload["tool"] == "edit" and "sub.txt" in json.dumps(u.payload)
        for u in calls.kinds("tool_use")
    )


async def test_an_allowed_sub_agent_is_waited_for_after_the_prompt(replay, tmp_path):
    """`acp-subagent_allowed.jsonl`: the parent goes on by itself once its sub-agent finishes,
    after its prompt answered; the turn keeps listening until OpenCode falls silent."""
    replay(recording("subagent_allowed", tmp_path))
    calls = _Calls(approve=True)
    outcome = await _turn(tmp_path, calls, permission_mode="manual")
    assert outcome.status == "completed"
    texts = " ".join(e.content for e in calls.kinds("text"))
    assert "PARENT-DONE" in texts


# --- compaction ----------------------------------------------------------------------------------


async def test_a_compaction_shows_on_the_timeline(replay, tmp_path):
    """Criterion compaction-always-on, the timeline's half (`acp-compaction.jsonl`)."""
    sid = _session_of("compaction")
    script = recording("compaction", tmp_path)
    # The recording's second prompt (`/compact`) is this turn: skip its first.
    first_answer = next(
        i for i, e in enumerate(script) if (e["msg"].get("result") or {}).get("stopReason")
    )
    new_answer = next(
        i for i, e in enumerate(script) if (e["msg"].get("result") or {}).get("configOptions")
    )
    replay(script[: new_answer + 1] + script[first_answer + 1 :])
    calls = _Calls()
    outcome = await _turn(tmp_path, calls, resume_session_id=None, prompt="/compact")
    assert outcome.status == "completed"
    del sid
    (compacted,) = [e for e in calls.kinds("status") if e.payload.get("phase") == "compacted"]
    assert compacted.content == "OpenCode compacted this conversation as requested."


# --- turn-rules ----------------------------------------------------------------------------------


async def test_a_long_command_streams_nothing_and_nothing_is_stored(replay, tmp_path):
    """`acp-printing.jsonl`: a command printing every second for 150 s sent no message until it
    ended, so there is no streamed output to store as run events; the turn has no clock."""
    entries = recording("printing", tmp_path)
    times = [e["t"] for e in entries if e["dir"] == "recv"]
    assert max(b - a for a, b in zip(times, times[1:], strict=False)) > 140
    replay(entries)
    calls = _Calls()
    outcome = await _turn(tmp_path, calls, permission_mode="bypassPermissions")
    assert outcome.status == "completed"
    results = calls.kinds("tool_result")
    assert len(results) == 1  # the command's whole output once, at its end; no partial rows


class _Quiet:
    def __init__(self) -> None:
        self.checked: List[Optional[float]] = []
        self.ended = False
        self.stopped = False

    def check(self, at=None):
        self.checked.append(at)

    def stop(self):
        self.stopped = True

    def end(self, reason="ended"):
        self.ended = True


async def test_the_quiet_watch_is_fed_what_opencode_last_sent(replay, tmp_path):
    """Criterion no-turn-clock-and-quiet-notice: the prompt's wait hands the run's quiet watch the
    moment OpenCode last sent anything, at every poll, and ends it with the turn. The watch's own
    raise-once and clear rules are slice 1's (`quiet_turns`), shared with Codex and Copilot."""
    replay(recording("tool_allowed", tmp_path))
    calls = _Calls()
    quiet = _Quiet()
    cb = calls.callbacks()
    cb = RpcCallbacks(**{**cb.__dict__, "quiet": quiet})
    await opencode_acp.run_turn(_request(tmp_path), cb, executable=["opencode"])
    assert quiet.ended


#: Both printing recordings are replayed at a hundredth of their recorded time, with the quiet
#: period scaled to match: 30 s, far longer than 1.19.6's ~1 s between output updates and far
#: shorter than 2.4.4's 150 s of silence.
PACE = 0.01
SCALED_QUIET_SECONDS = 30 * PACE


async def _paced_printing_turn(name, replay, tmp_path, monkeypatch):
    from hub import quiet_turns

    monkeypatch.setattr(quiet_turns, "QUIET_SECONDS", SCALED_QUIET_SECONDS)
    monkeypatch.setattr(opencode_acp, "POLL_SECONDS", 0.02)
    replay(recording(name, tmp_path), pace=PACE)
    published: List[str] = []
    watch = quiet_turns.QuietWatch(
        project_id="proj-oc",
        run_id=f"run-{name}",
        agent="oc",
        publish=lambda project, event, data: published.append(event),
    )
    calls = _Calls()
    cb = calls.callbacks()
    cb = RpcCallbacks(**{**cb.__dict__, "quiet": watch})
    outcome = await opencode_acp.run_turn(
        _request(tmp_path, permission_mode="bypassPermissions"), cb, executable=["opencode"]
    )
    return outcome, calls, published


async def test_streamed_command_output_restarts_the_quiet_period(replay, tmp_path, monkeypatch):
    """Criterion streamed-output-is-activity, on the one OpenCode that streams a running command's
    output over ACP: `acp-printing-1.19.6-run2.jsonl` (opencode-ai 1.19.6) sent the printer's
    output as `tool_call_update` `in_progress` once a second for 150 s (lines 18-167). Replayed at
    its recorded pace through the prompt's poll loop, each update restarts the quiet period, so
    no notice is raised although the command outlasts it many times over; and the output is
    not stored as it streams, only once in the call's result. 1.19.6 is below `MIN_VERSION`, so
    the version gate is moved for this replay alone (operator, 2026-12-04: the criterion keeps
    its wording and is shown on this recording until a 2.x release streams, opencode#62191)."""
    monkeypatch.setattr(opencode_acp, "MIN_VERSION", (1, 0, 0))
    entries = recording("printing-1.19.6-run2", tmp_path)
    streamed = [
        e
        for e in entries
        if e["dir"] == "recv"
        and ((e["msg"].get("params") or {}).get("update") or {}).get("status") == "in_progress"
        and ((e["msg"].get("params") or {}).get("update") or {}).get("content")
    ]
    times = [e["t"] for e in streamed]
    assert len(streamed) > 140 and times[-1] - times[0] > 140
    assert max(b - a for a, b in zip(times, times[1:], strict=False)) < 2
    outcome, calls, published = await _paced_printing_turn(
        "printing-1.19.6-run2", replay, tmp_path, monkeypatch
    )
    assert outcome.status == "completed"
    assert published == []  # never quiet: no notice raised, so none cleared
    (result,) = calls.kinds("tool_result")
    assert "tick 149" in (result.content or "") + json.dumps(result.payload, default=str)
    holding_output = [
        e
        for e in calls.events
        if "tick 1" in (e.content or "") + json.dumps(e.payload, default=str)
    ]
    assert holding_output == [result]  # 150 streamed updates, one stored row


async def test_a_silent_command_still_raises_the_quiet_notice(replay, tmp_path, monkeypatch):
    """The other side of the same criterion, on the supported OpenCode 2.4.4: `acp-printing.jsonl`
    sent nothing for the 150 s its command printed, so at the same pace and quiet period the
    notice is raised once and cleared when OpenCode speaks again. An open command is not counted
    as activity (operator, 2026-12-04)."""
    outcome, calls, published = await _paced_printing_turn(
        "printing", replay, tmp_path, monkeypatch
    )
    assert outcome.status == "completed"
    assert published.count(quiet_event()) == 1
    assert published[-1] != quiet_event()


def quiet_event() -> str:
    from hub.quiet_turns import QUIET_EVENT

    return QUIET_EVENT


# --- the adapter ---------------------------------------------------------------------------------


def test_opencode_is_registered():
    adapter = get_adapter("opencode")
    assert adapter is ADAPTERS["opencode"] and adapter.name == "opencode"
    transport = adapter.transport(None)
    assert transport.kind == "rpc" and transport.session_cli == "opencode"
    assert adapter.stream_transport() is None
    assert adapter.reads_agents_md is False
    assert adapter.mcp_tool_prefix == "tools.agentweave."
    axes = AccessAxes(tool_surface="mcp", approvals="rpc", plane="mcp")
    assert adapter.posture_at_rest(axes, yolo=False) == "workspace"
    assert adapter.posture_at_rest(axes, yolo=True) == "bypassPermissions"


def test_the_guard_keeps_nothing_of_the_users_opencode():
    env = get_adapter("opencode").guard_env(
        {
            "PATH": "p",
            "OPENCODE_CONFIG": "/u/x.json",
            "opencode_config_dir": "/u",
            "XDG_CONFIG_HOME": "/u/.config",
            "XDG_CACHE_HOME": "/u/.cache",
        },
        {},
    )
    assert env == {"PATH": "p"}


def test_the_session_cost_key_is_the_accountings():
    from hub.usage_accounting import OPENCODE_SESSION_COST_KEY

    assert opencode_acp.SESSION_COST_KEY == OPENCODE_SESSION_COST_KEY


# --- the trigger ---------------------------------------------------------------------------------


@pytest.fixture
def opencode_ready(tmp_path, monkeypatch):
    """The OCFR-3 fake OpenCode (its sign-ins and version), its homes under *tmp_path*, and the
    turn itself captured: `opencode_acp.run_turn` is replaced by a fake that reports what a real
    one would and records what it was handed."""
    from hub import model_catalog, opencode_home
    from tests.test_opencode_home import _CACHE, FAKE

    cache = tmp_path / "cache" / "opencode" / "models.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps(_CACHE), encoding="utf-8")
    monkeypatch.setattr(model_catalog, "_opencode_cache_path", lambda: cache)
    monkeypatch.setattr(model_catalog, "_opencode_cache_memo", None)
    user_data = tmp_path / "user" / "data"
    user_data.mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(user_data))
    monkeypatch.setattr(opencode_home, "opencode_command", lambda: [sys.executable, str(FAKE)])
    monkeypatch.setattr(
        opencode_home, "user_credential_store", lambda: user_data / "opencode" / "fake.json"
    )
    root = tmp_path / "opencode-homes"
    monkeypatch.setattr(opencode_home, "opencode_root", lambda: root)

    turns: List[Dict[str, Any]] = []
    costs = iter([1.5, 2.0, 2.0])

    async def fake_run_turn(req, cb, *, executable):
        session = req.resume_session_id or "ses_trigger_1"
        await cb.on_session(session)
        from hub.runner_events import text_event

        await cb.on_event(text_event("done"))
        ledger = opencode_acp.OpenCodeUsageLedger(model=req.model)
        ledger.observe_prompt_result(
            {"inputTokens": 120, "outputTokens": 30, "totalTokens": 9000, "cachedReadTokens": 8850}
        )
        ledger.observe_usage_update({"cost": {"amount": next(costs), "currency": "USD"}})
        await cb.on_accounting(ledger.finish())
        turns.append({"req": req, "executable": executable})
        return opencode_acp.TurnOutcome(
            session_id=session, status="completed", stop_reason="end_turn"
        )

    monkeypatch.setattr(opencode_acp, "run_turn", fake_run_turn)
    return {"turns": turns, "root": root}


async def test_an_opencode_agent_turns_in_its_own_home_and_resumes(
    app, auth_headers, add_agent, bind_runner, opencode_ready
):
    """FR-5 through the trigger: the turn runs in the agent's Hub-owned home (its config, its
    stable context as `instructions`, the run's environment pointed at it), the briefing names the
    Hub's tools as OpenCode's model calls them, a follow-up resumes the session, and each turn
    records its tokens and the dollars OpenCode priced it at, settled per turn (FR-12)."""
    from sqlalchemy import select

    from hub.db.engine import async_session_factory
    from hub.db.models import Run, TurnUsage
    from tests._background_runs import await_background_runs as _await_background_run

    await add_agent("oc-builder")
    await bind_runner("oc-builder", cli="opencode", model="opencode/big-pickle")
    first = await app.post(
        "/api/v1/projects/proj-test/agent/trigger",
        json={"agent": "oc-builder", "message": "edit a file", "session_mode": "new"},
        headers=auth_headers,
    )
    assert first.status_code == 200, first.text
    await _await_background_run()
    conversation = first.json().get("conversation_id")
    second = await app.post(
        "/api/v1/projects/proj-test/agent/trigger",
        json={"agent": "oc-builder", "message": "and again", "conversation_id": conversation},
        headers=auth_headers,
    )
    assert second.status_code == 200, second.text
    await _await_background_run()

    turns = opencode_ready["turns"]
    assert len(turns) == 2
    req = turns[0]["req"]
    home = opencode_ready["root"] / "proj-test" / "agents" / "oc-builder"
    env = req.env
    assert env["XDG_CONFIG_HOME"] == str(home / "config")
    assert env["XDG_DATA_HOME"] == str(home / "data")
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert config["permission"] == {"*": "ask"} and config["compaction"] == {"auto": True}
    instructions = Path(config["instructions"][0])
    assert instructions == home / "instructions" / "agentweave.md"
    assert "oc-builder" in instructions.read_text(encoding="utf-8")
    assert env.get("AW_RUN_TOKEN") and env.get("AW_AGENT_IDENTITY") == "oc-builder"
    assert req.mcp_command  # the Hub's tool server, named over ACP by the transport
    assert "tools.agentweave." in (req.tool_surface_context or "")
    assert req.model == "opencode/big-pickle" and req.agent == "oc-builder"
    assert turns[1]["req"].resume_session_id == "ses_trigger_1"

    async with async_session_factory() as db:
        runs = (await db.execute(select(Run).where(Run.agent == "oc-builder"))).scalars().all()
        assert sorted(r.status for r in runs) == ["completed", "completed"]
        rows = (
            (await db.execute(select(TurnUsage).where(TurnUsage.agent == "oc-builder")))
            .scalars()
            .all()
        )
    by_run = {r.run_id: r for r in rows}
    ordered = [by_run[r.id] for r in sorted(runs, key=lambda r: r.started_at)]
    assert all(r.runner == "opencode" and r.status == "measured" for r in ordered)
    assert [(r.input_tokens, r.output_tokens, r.cache_read_tokens) for r in ordered] == [
        (120, 30, 8850),
        (120, 30, 8850),
    ]
    # $1.50, then the session's $2.00: the second turn cost $0.50.
    assert [r.estimated_usd_micros for r in ordered] == [1_500_000, 500_000]
    assert {r.price_ref for r in ordered} == {"opencode:reported"}
