"""The Copilot SDK transport (`copilot-runs-through-its-sdk-with-a-context-window-you-choose`,
task `sdk-transport`, D5-D9), driven through a fake SDK client.

The fake plays what the real SDK 2.0.5 on CLI 1.0.118 was measured sending on 2026-12-01: events
by their wire names with camelCase payloads, permission requests to the session's handler, and
`session.idle` (`aborted: true` after `abort()`) as the end of a turn. Each scenario is a script
the fake session runs once the prompt is sent.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from hub import checkpoint_trigger, copilot_sdk, quiet_turns, run_waits
from hub.output_recording import resolve_usage_limit
from hub.runner_adapters.base import RpcCallbacks, RpcTurnRequest
from hub.runner_adapters.copilot import CopilotAdapter, CopilotSdkTransport

CLI = Path("C:/fake/copilot.exe") if os.name == "nt" else Path("/fake/copilot")


# --- The fake SDK ----------------------------------------------------------------------------------


class FakeRequest:
    """An SDK permission request: `kind` plus the camelCase wire fields, as `to_dict` gives."""

    def __init__(self, data: Dict[str, Any]) -> None:
        self._data = dict(data)
        self.kind = data["kind"]

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._data)


class FakeSdk:
    @staticmethod
    def approve_once() -> Any:
        return ("approve",)

    @staticmethod
    def reject(feedback: Optional[str] = None) -> Any:
        return ("reject", feedback)


class FakeSession:
    def __init__(self, client: "FakeClient", session_id: str, options: Dict[str, Any]) -> None:
        self.client = client
        self.session_id = session_id
        self.options = options
        self.sent: List[str] = []
        self.aborted = asyncio.Event()
        self.abort_calls = 0
        self.decisions: List[Any] = []
        self.disconnected = False
        self.plan_reads = 0
        self.rpc = SimpleNamespace(plan=SimpleNamespace(read_sql_todos=self._read_sql_todos))

    async def _read_sql_todos(self) -> Any:
        """`session.rpc.plan.read_sql_todos()`: the real SDK's result type over the client's
        current todo rows, as the CLI returns them (camelCase)."""
        from copilot.rpc import PlanReadSQLTodosResult

        self.plan_reads += 1
        return PlanReadSQLTodosResult.from_dict({"rows": [dict(r) for r in self.client.todos]})

    def emit(self, event_type: str, data: Optional[Dict[str, Any]] = None, agent_id=None) -> None:
        self.options["events"]["on_event"](
            SimpleNamespace(type=event_type, data=dict(data or {}), agent_id=agent_id)
        )

    async def send(self, prompt: str) -> str:
        self.sent.append(prompt)
        asyncio.get_running_loop().create_task(self._play())
        return "request-1"

    async def _play(self) -> None:
        for step in self.client.script:
            kind = step[0]
            if kind == "event":
                self.emit(*step[1:])
            elif kind == "permission":
                handler = self.options["permissions"]["on_request"]
                self.decisions.append(await handler(FakeRequest(step[1]), {"session_id": "s"}))
            elif kind == "sleep":
                await asyncio.sleep(step[1])
            elif kind == "call":
                await step[1](self)
            elif kind == "until_aborted":
                await self.aborted.wait()
                self.emit("abort", {"reason": "user_initiated"})
                self.emit("session.idle", {"aborted": True})
                return
            await asyncio.sleep(0)
        self.emit("session.idle", {"mode": "interactive"})

    async def abort(self) -> None:
        self.abort_calls += 1
        self.aborted.set()

    async def disconnect(self) -> None:
        self.disconnected = True


class FakeClient:
    def __init__(self, script: List[Any], *, known_sessions=()) -> None:
        self.script = script
        self.known_sessions = set(known_sessions)
        self.started = False
        self.stopped = False
        self.created: List[Dict[str, Any]] = []
        self.resumed: List[tuple] = []
        self.session: Optional[FakeSession] = None
        self.todos: List[Dict[str, Any]] = []

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def force_stop(self) -> None:
        self.stopped = True

    async def create_session(self, **options: Any) -> FakeSession:
        self.created.append(options)
        self.session = FakeSession(self, "sdk-new-1", options)
        return self.session

    async def resume_session(self, session_id: str, **options: Any) -> FakeSession:
        self.resumed.append((session_id, options))
        if session_id not in self.known_sessions:
            raise RuntimeError(
                "JSON-RPC Error -32603: Request session.resume failed with message: Failed to "
                f"load session events: Session not found: {session_id}"
            )
        self.session = FakeSession(self, session_id, options)
        return self.session


@pytest.fixture
def sdk(monkeypatch):
    """Patches the transport's three seams; `sdk.client` is the next turn's fake client."""
    holder = SimpleNamespace(client=FakeClient([]), version="1.0.118", made=[])

    async def version(executable, env):
        return holder.version

    def make_client(sdk_names, *, executable, env, cwd):
        holder.made.append({"executable": executable, "env": env, "cwd": cwd})
        return holder.client

    monkeypatch.setattr(copilot_sdk, "installed_cli_version", version)
    monkeypatch.setattr(copilot_sdk, "import_sdk", lambda: FakeSdk)
    monkeypatch.setattr(copilot_sdk, "make_client", make_client)
    monkeypatch.setattr(copilot_sdk, "resolve_copilot_executable", lambda cli: CLI)
    monkeypatch.setattr(copilot_sdk, "POLL_SECONDS", 0.01)
    return holder


def make_req(tmp_path: Path, **overrides: Any) -> RpcTurnRequest:
    fields: Dict[str, Any] = {
        "cli": "copilot",
        "cwd": str(tmp_path),
        "env": {"PATH": os.environ.get("PATH", ""), "AW_RUN_ID": "run-sdk-1"},
        "prompt": "Do the task.",
        "model": "claude-sonnet-5.5",
        "resume_session_id": None,
        "yolo": False,
        "mcp_command": None,
        "config_overrides": None,
        "permission_mode": None,
        "workspace": str(tmp_path),
        "extra_flags": None,
        "restrict_spec_writes": False,
        "agent": "Developer",
        "stable_context": "You are Developer.",
    }
    fields.update(overrides)
    return RpcTurnRequest(**fields)


class Recorder:
    def __init__(self, *, approve: Optional[List[bool]] = None, stop_when=None) -> None:
        self.events: List[Any] = []
        self.usage: List[Any] = []
        self.accounting: List[Any] = []
        self.sessions: List[str] = []
        self.cards: List[Dict[str, Any]] = []
        self.refusals: List[Dict[str, Any]] = []
        self.missing: List[str] = []
        self._approve = list(approve or [])
        self.stop_when = stop_when
        self.on_approval = None

    def callbacks(self, quiet=None) -> RpcCallbacks:
        async def on_event(event):
            self.events.append(event)

        async def on_usage(sample):
            self.usage.append(sample)

        async def on_accounting(sample):
            self.accounting.append(sample)

        async def on_session(session_id):
            self.sessions.append(session_id)

        async def request_approval(method, subject):
            self.cards.append(subject)
            if self.on_approval is not None:
                await self.on_approval()
            return self._approve.pop(0) if self._approve else False

        async def on_refusal(method, subject):
            self.refusals.append(subject)

        async def on_missing(session_id):
            self.missing.append(session_id)

        return RpcCallbacks(
            on_event=on_event,
            on_usage=on_usage,
            on_accounting=on_accounting,
            on_session=on_session,
            should_interrupt=lambda: bool(self.stop_when and self.stop_when()),
            request_approval=request_approval,
            on_refusal=on_refusal,
            on_session_missing=on_missing,
            quiet=quiet,
        )

    def kinds(self) -> List[str]:
        return [event.kind for event in self.events]


async def run(req: RpcTurnRequest, recorder: Recorder, quiet=None):
    return await asyncio.wait_for(copilot_sdk.run_turn(req, recorder.callbacks(quiet)), 30)


# --- Registration ----------------------------------------------------------------------------------


def test_the_adapter_returns_the_sdk_transport_for_sdk_and_acp_otherwise():
    adapter = CopilotAdapter()
    assert isinstance(adapter.transport([], "sdk"), CopilotSdkTransport)
    assert type(adapter.transport([], "acp")).__name__ == "CopilotAcpTransport"
    assert type(adapter.transport([], None)).__name__ == "CopilotAcpTransport"
    # D2: its sessions are stored under their own identity.
    assert adapter.transport([], "sdk").session_cli == copilot_sdk.SDK_SESSION_CLI == "copilot-sdk"
    assert adapter.transport([], "sdk").context_window_source == "reported"


# --- uses-installed-cli, old-cli-refused (FR-3) ----------------------------------------------------


def test_the_client_is_started_on_the_resolved_installed_cli_and_downloads_nothing(tmp_path):
    """The real SDK's runtime connection, built by the transport's own `make_client`: a spawned
    stdio child on the executable ACP resolves, never the in-process default that loads a
    downloaded runtime."""
    real = copilot_sdk.import_sdk()
    captured: Dict[str, Any] = {}

    class CapturingClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    names = SimpleNamespace(runtime=real.runtime, client=CapturingClient)
    copilot_sdk.make_client(names, executable=CLI, env={"A": "1"}, cwd=str(tmp_path))
    runtime = captured["runtime"]
    assert type(runtime).__name__ == "SpawnedStdioRuntimeConnection"
    assert runtime.path == str(CLI)
    assert runtime.working_directory == str(tmp_path)
    assert captured["mode"] == "coding-agent"


async def test_a_turn_resolves_the_cli_as_acp_does_and_forbids_a_download(
    sdk, tmp_path, monkeypatch
):
    asked: List[Any] = []

    def resolve(cli):
        asked.append(cli)
        return CLI

    monkeypatch.setattr(copilot_sdk, "resolve_copilot_executable", resolve)
    pinned = str(tmp_path / "copilot.exe")
    env = {"PATH": "x", "COPILOT_CLI_PATH": "/somewhere/else"}
    outcome = await run(make_req(tmp_path, cli=pinned, env=env), Recorder())
    assert outcome.status == "completed"
    # `copilot_probe.resolve_copilot_executable`, the function `copilot_acp.run_turn` resolves its
    # executable with, given the runner's pinned CLI.
    assert asked == [pinned]
    made = sdk.made[0]
    assert made["executable"] == CLI
    assert made["env"]["COPILOT_SKIP_CLI_DOWNLOAD"] == "1"
    assert "COPILOT_CLI_PATH" not in made["env"]


async def test_the_version_probe_asks_without_auto_update(monkeypatch):
    seen: List[tuple] = []

    class Proc:
        async def communicate(self):
            return b"GitHub Copilot CLI 1.0.91.\nRun 'copilot update' to check for updates.\n", b""

    async def spawn(*argv, **kwargs):
        seen.append(argv)
        return Proc()

    monkeypatch.setattr(copilot_sdk.asyncio, "create_subprocess_exec", spawn)
    assert await copilot_sdk.installed_cli_version(CLI, {}) == "1.0.91"
    assert seen == [(str(CLI), "--no-auto-update", "--version")]


async def test_an_old_cli_is_refused_before_any_session(sdk, tmp_path):
    sdk.version = "1.0.98"
    recorder = Recorder()
    with pytest.raises(copilot_sdk.CopilotSDKError) as raised:
        await run(make_req(tmp_path), recorder)
    assert raised.value.error_code == "copilot_cli_too_old"
    assert "1.0.98" in str(raised.value)
    assert copilot_sdk.SDK_MIN_CLI_VERSION in str(raised.value)
    # Refused before a client existed, so no session either.
    assert sdk.made == [] and sdk.client.created == [] and recorder.sessions == []
    errors = [e for e in recorder.events if e.kind == "error"]
    assert errors and errors[0].payload["code"] == "copilot_cli_too_old"


async def test_a_completed_sdk_run_records_the_installed_cli_version(app, sdk, tmp_path):
    """The version the gate read reaches `runs.runner_version` through the RPC executor (FR-3,
    the session reports the installed CLI's version); the drive of 2026-12-02 found it NULL."""
    from hub.api.v1 import agent_trigger
    from hub.db.engine import async_session_factory
    from hub.db.models import Conversation, Run

    async with async_session_factory() as db:
        db.add(
            Conversation(id="conv-sdk-v", project_id="proj-test", agent="sdkv", lifecycle="open")
        )
        db.add(
            Run(id="run-sdk-v", project_id="proj-test", agent="sdkv", conversation_id="conv-sdk-v")
        )
        await db.commit()
    req = make_req(tmp_path)

    async def start_turn(cb):
        return await copilot_sdk.run_turn(
            req,
            RpcCallbacks(
                on_event=cb.on_event,
                on_usage=cb.on_usage,
                on_accounting=cb.on_accounting,
                on_session=cb.on_session,
                on_session_missing=cb.on_session_missing,
                should_interrupt=cb.should_interrupt,
                on_refusal=cb.on_refusal,
                request_approval=lambda method, subject: asyncio.sleep(0, result=False),
                quiet=cb.quiet,
            ),
        )

    await asyncio.wait_for(
        agent_trigger._execute_rpc_run(
            runner="copilot",
            session_cli=copilot_sdk.SDK_SESSION_CLI,
            start_turn=start_turn,
            refusal_label=CopilotSdkTransport().refusal_label,
            project_id="proj-test",
            agent="sdkv",
            run_id="run-sdk-v",
            conversation_id="conv-sdk-v",
            model="claude-sonnet-5.5",
            work_dir=None,
        ),
        30,
    )
    async with async_session_factory() as db:
        run_row = await db.get(Run, "run-sdk-v")
    assert run_row.status == "completed"
    assert run_row.runner_version == "1.0.118"


async def test_a_cli_the_sdk_handshake_refuses_is_reported_too_old(sdk, tmp_path):
    async def refuse():
        raise RuntimeError(
            "SDK protocol version mismatch: SDK supports versions 4-4, but server reports "
            "version 3."
        )

    sdk.client.start = refuse
    with pytest.raises(copilot_sdk.CopilotSDKError) as raised:
        await run(make_req(tmp_path), Recorder())
    assert raised.value.error_code == "copilot_cli_too_old"
    assert sdk.client.created == []


async def test_a_missing_sdk_fails_the_turn_as_unavailable(sdk, tmp_path, monkeypatch):
    def missing():
        raise ImportError("No module named 'copilot'")

    monkeypatch.setattr(copilot_sdk, "import_sdk", missing)
    with pytest.raises(copilot_sdk.CopilotSDKError) as raised:
        await run(make_req(tmp_path), Recorder())
    assert raised.value.error_code == "copilot_sdk_unavailable"
    assert sdk.made == []


# --- compaction-on-at-defaults (FR-12), and the tier (D7) ------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"permission_mode": "bypassPermissions"},
        {"permission_mode": "manual", "restrict_spec_writes": True},
        {"agent_config": {"copilot_github_mcp": True}, "control_overrides": {"effort": "high"}},
    ],
)
async def test_every_session_keeps_copilots_compaction_and_asks_for_the_long_tier(
    sdk, tmp_path, overrides
):
    await run(make_req(tmp_path, **overrides), Recorder())
    options = sdk.client.created[0]
    # No `infinite_sessions` override anywhere: Copilot's own compaction, at its own thresholds.
    assert "state" not in options
    assert "infinite_sessions" not in str(options)
    assert options["inference"]["context_tier"] == "long_context"


async def test_a_resumed_session_keeps_compaction_and_the_tier_too(sdk, tmp_path):
    sdk.client = FakeClient([], known_sessions={"sdk-old"})
    await run(make_req(tmp_path, resume_session_id="sdk-old"), Recorder())
    _sid, options = sdk.client.resumed[0]
    assert "state" not in options
    assert options["inference"]["context_tier"] == "long_context"


async def test_session_options_carry_the_model_effort_context_and_hub_server(sdk, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "agentweave-mcp.json").write_text(
        '{"mcpServers": {"agentweave": {"type": "stdio", "command": "aw", "args": [],'
        ' "tools": ["*"], "timeout": 660000}}}',
        encoding="utf-8",
    )
    req = make_req(
        tmp_path,
        env={"COPILOT_HOME": str(home)},
        mcp_command=["aw", "mcp"],
        control_overrides={"effort": "high"},
        per_turn_context="TURN CONTEXT",
    )
    await run(req, Recorder())
    options = sdk.client.created[0]
    assert options["model"] == "claude-sonnet-5.5"
    assert options["inference"]["reasoning_effort"] == "high"
    assert options["mcp"]["servers"]["agentweave"]["command"] == "aw"
    assert options["mcp"]["disabled_servers"] == ["github-mcp-server"]
    assert options["permissions"]["mode"] == "manual"
    assert "You are Developer." in options["system_message"]["content"]
    prompt = sdk.client.session.sent[0]
    assert prompt.startswith(copilot_sdk.COPILOT_TURN_CONTEXT_HEAD)
    assert "TURN CONTEXT" in prompt and prompt.endswith("Do the task.")


# --- meter-uses-reported-window (FR-6) -------------------------------------------------------------


async def test_the_meter_and_the_checkpoint_policy_use_the_reported_window(
    sdk, tmp_path, monkeypatch
):
    sdk.client = FakeClient(
        [("event", "session.usage_info", {"currentTokens": 300_000, "tokenLimit": 936_000})]
    )
    recorder = Recorder()
    await run(make_req(tmp_path), recorder)
    (sample,) = recorder.usage
    assert sample.context_tokens == 300_000 and sample.limit_tokens == 936_000
    assert sample.percent == pytest.approx(32.05, abs=0.01)
    # What the trigger records: the catalog never replaces the reported window.
    payload = resolve_usage_limit(sample.to_payload("Developer"))
    assert payload["limit_tokens"] == 936_000
    assert payload["percent"] == pytest.approx(32.05, abs=0.01)
    # And what the checkpoint policy is handed to judge its offer against.
    dispatched: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        checkpoint_trigger, "_dispatch", lambda *a, **kw: dispatched.append({"args": a, **kw})
    )
    checkpoint_trigger.consider_from_reading("p", "Developer", "conv-1", payload)
    assert dispatched[0]["percent"] == pytest.approx(32.05, abs=0.01)
    assert dispatched[0]["percent"] < 65  # 300k of 200k would have been past every threshold


# --- approval-card-from-sdk (FR-10) ----------------------------------------------------------------


def _write(path: Path, call_id: str) -> Dict[str, Any]:
    return {
        "kind": "write",
        "toolCallId": call_id,
        "fileName": str(path),
        "intention": "Create file",
        "diff": "+hi",
        "canOfferSessionApproval": True,
    }


async def test_the_judge_decides_what_it_can_and_the_operator_only_the_rest(sdk, tmp_path):
    outside = tmp_path.parent / "elsewhere" / "x.txt"
    sdk.client = FakeClient(
        [
            ("permission", _write(tmp_path / "in.txt", "c1")),
            ("permission", _write(outside, "c2")),
        ]
    )
    recorder = Recorder()
    await run(make_req(tmp_path, permission_mode=None), recorder)  # Workspace only
    allowed, refused = sdk.client.session.decisions
    assert allowed == ("approve",)
    assert refused[0] == "reject" and "outside" in (refused[1] or "")
    # Neither reached the operator; the Hub's own refusal is recorded as one.
    assert recorder.cards == []
    assert [r["tool_name"] for r in recorder.refusals] == ["a file change"]


async def test_ask_me_puts_each_request_on_a_card_approve_once_and_decline_once(sdk, tmp_path):
    sdk.client = FakeClient(
        [
            ("permission", _write(tmp_path / "a.txt", "c1")),
            ("permission", _write(tmp_path / "b.txt", "c2")),
        ]
    )
    recorder = Recorder(approve=[True, False])
    await run(make_req(tmp_path, permission_mode="manual"), recorder)
    assert [card["tool_name"] for card in recorder.cards] == ["a file change", "a file change"]
    assert recorder.cards[0]["tool_input"]["fileName"] == str(tmp_path / "a.txt")
    approved, declined = sdk.client.session.decisions
    assert approved == ("approve",)
    assert declined == ("reject", "the operator did not approve it")
    # The operator's decline is theirs, recorded through the card, not as the Hub's refusal.
    assert recorder.refusals == []


async def test_full_access_asks_copilot_for_allow_all_and_never_a_spec_turn(sdk, tmp_path):
    await run(make_req(tmp_path, permission_mode="bypassPermissions"), Recorder())
    assert sdk.client.created[0]["permissions"]["mode"] == "allow-all"
    sdk.client = FakeClient([])
    await run(
        make_req(tmp_path, permission_mode="bypassPermissions", restrict_spec_writes=True),
        Recorder(),
    )
    options = sdk.client.created[0]
    assert options["permissions"]["mode"] == "manual"
    assert options["tools"]["excluded_tools"] == list(copilot_sdk.SPEC_TURN_EXCLUDED_TOOLS)


# --- credits-meter-compaction-from-sdk (FR-10) -----------------------------------------------------


async def test_credits_meter_and_compaction_come_from_the_sdks_events(sdk, tmp_path):
    sdk.client = FakeClient(
        [
            ("event", "session.usage_info", {"currentTokens": 700_000, "tokenLimit": 936_000}),
            ("event", "assistant.message", {"content": "Working on it."}),
            (
                "event",
                "session.compaction_start",
                {"currentTokens": 750_000, "tokenLimit": 936_000},
            ),
            (
                "event",
                "session.compaction_complete",
                {
                    "success": True,
                    "preCompactionTokens": 750_000,
                    "postCompactionTokens": 90_000,
                    "tokenLimit": 936_000,
                    "trigger": "auto",
                },
            ),
            ("event", "session.usage_info", {"currentTokens": 90_000, "tokenLimit": 936_000}),
            ("event", "session.usage_checkpoint", {"totalNanoAiu": 123_000_000.0}),
        ]
    )
    recorder = Recorder()
    outcome = await run(make_req(tmp_path), recorder)
    assert outcome.status == "completed"
    (accounting,) = recorder.accounting
    assert accounting.session_nano_aiu_total == 123_000_000
    assert accounting.credit_session_new is True
    assert [s.context_tokens for s in recorder.usage] == [700_000, 90_000]
    assert all(s.limit_tokens == 936_000 for s in recorder.usage)
    compacted = [
        e for e in recorder.events if e.kind == "status" and e.payload["phase"] == "compacted"
    ]
    assert len(compacted) == 1
    assert "750,000 → 90,000 tokens of 936,000" in compacted[0].payload["summary"]
    # In the order it happened: the reply before the compaction card.
    assert recorder.kinds().index("text") < recorder.events.index(compacted[0])


async def test_the_plan_is_read_after_todos_change_and_shown_as_acp_shows_it(sdk, tmp_path):
    """`session.todos_changed` carries no payload; the SDK's docs say to read the todos after
    each one. Each read becomes the 'plan' status ACP's `plan` update produces, once per change."""

    def set_todos(*rows):
        async def apply(session):
            session.client.todos = [dict(row) for row in rows]

        return apply

    write = {"id": "t1", "title": "Write the parser", "status": "in_progress"}
    test = {"id": "t2", "description": "Test the parser", "status": "pending"}
    sdk.client = FakeClient(
        [
            ("event", "session.todos_changed", {}),  # no rows yet: nothing to show
            ("sleep", 0.2),
            ("call", set_todos(write, test)),
            ("event", "session.todos_changed", {}),
            ("event", "session.plan_changed", {"operation": "update"}),  # same plan: no repeat
            ("sleep", 0.2),  # the turn reads each change before the rows move on
            ("call", set_todos({**write, "status": "done"}, test, {"title": "Ship it"})),
            ("event", "session.todos_changed", {}),
            ("event", "assistant.message", {"content": "Planned."}),
        ]
    )
    recorder = Recorder()
    outcome = await run(make_req(tmp_path), recorder)
    assert outcome.status == "completed"
    assert sdk.client.session.plan_reads == 4
    plans = [e for e in recorder.events if e.kind == "status" and e.payload["phase"] == "plan"]
    assert [e.payload["summary"] for e in plans] == [
        "Write the parser; Test the parser",
        "Write the parser; Test the parser; Ship it",
    ]


async def test_a_plan_that_cannot_be_read_does_not_fail_the_turn(sdk, tmp_path):
    async def broken(session):
        async def refuse():
            raise RuntimeError("JSON-RPC Error -32601: Method not found")

        session.rpc.plan.read_sql_todos = refuse

    sdk.client = FakeClient(
        [
            ("call", broken),
            ("event", "session.todos_changed", {}),
            ("event", "assistant.message", {"content": "Done."}),
        ]
    )
    recorder = Recorder()
    outcome = await run(make_req(tmp_path), recorder)
    assert outcome.status == "completed"
    assert "plan" not in [e.payload.get("phase") for e in recorder.events if e.kind == "status"]
    assert "text" in recorder.kinds()


# --- resume-stop-tools-from-sdk (FR-10) ------------------------------------------------------------


async def test_a_second_turn_resumes_calls_a_hub_tool_and_stops(sdk, tmp_path):
    hub_server = {"name": "agentweave", "status": "connected"}
    tool_start = {
        "toolCallId": "call-hub",
        "toolName": "agentweave-send_message",
        "mcpServerName": "agentweave",
        "mcpToolName": "send_message",
        "arguments": {"to_agent": "QA", "subject": "hi", "content": "done"},
    }
    sdk.client = FakeClient(
        [
            ("event", "session.mcp_servers_loaded", {"servers": [hub_server]}),
            ("event", "assistant.message", {"content": "Telling QA."}),
            ("event", "tool.execution_start", tool_start),
            (
                "permission",
                {
                    "kind": "mcp",
                    "toolCallId": "call-hub",
                    "serverName": "agentweave",
                    "toolName": "send_message",
                    "toolTitle": "send_message",
                    "readOnly": False,
                    "args": tool_start["arguments"],
                },
            ),
            (
                "event",
                "tool.execution_complete",
                {"toolCallId": "call-hub", "success": True, "result": {"content": "sent"}},
            ),
            (
                "event",
                "tool.execution_start",
                {
                    "toolCallId": "c2",
                    "toolName": "powershell",
                    "arguments": {"command": "Start-Sleep 600"},
                },
            ),
            ("until_aborted",),
        ],
        known_sessions={"sdk-stored"},
    )
    stop = {"now": False}
    recorder = Recorder(stop_when=lambda: stop["now"])

    async def press_stop_when_the_command_starts():
        while "c2" not in [e.call_id for e in recorder.events]:
            await asyncio.sleep(0.01)
        stop["now"] = True

    presser = asyncio.ensure_future(press_stop_when_the_command_starts())
    outcome = await run(make_req(tmp_path, resume_session_id="sdk-stored"), recorder)
    await presser
    # Resumed, never created.
    assert [sid for sid, _ in sdk.client.resumed] == ["sdk-stored"]
    assert sdk.client.created == []
    assert recorder.sessions == ["sdk-stored"]
    # The Hub's own tool is allowed by the judge, with no card, and the call is on the timeline.
    assert sdk.client.session.decisions == [("approve",)]
    assert recorder.cards == []
    tool_uses = [e for e in recorder.events if e.kind == "tool_use"]
    assert tool_uses[0].payload["tool"] == "agentweave-send_message"
    assert [e.kind for e in recorder.events if e.call_id == "call-hub"] == [
        "tool_use",
        "tool_result",
    ]
    assert "text" in recorder.kinds()
    # Stop sent `abort` once and ended the turn.
    assert sdk.client.session.abort_calls == 1
    assert outcome.status == "interrupted" and outcome.session_id == "sdk-stored"


async def test_a_stored_session_copilot_no_longer_has_starts_a_new_one(sdk, tmp_path):
    sdk.client = FakeClient([], known_sessions=set())
    recorder = Recorder()
    outcome = await run(make_req(tmp_path, resume_session_id="sdk-gone"), recorder)
    assert recorder.missing == ["sdk-gone"]
    assert recorder.sessions == ["sdk-new-1"] and outcome.session_id == "sdk-new-1"
    assert recorder.accounting[0].credit_session_new is True


# --- no-turn-deadline-on-sdk, streamed-output-is-activity-on-sdk (FR-11) ---------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(copilot_sdk, "loop_clock", fake)
    return fake


def _watch(clock: FakeClock, published: List[tuple]) -> quiet_turns.QuietWatch:
    return quiet_turns.QuietWatch(
        project_id="p",
        run_id="run-sdk-1",
        agent="Developer",
        publish=lambda pid, kind, data: published.append((kind, data)),
        clock=clock,
    )


async def test_a_turn_sending_events_for_over_ten_minutes_ends_only_on_idle(sdk, clock, tmp_path):
    async def ten_minutes_pass(session):
        clock.now += 60.0

    script: List[Any] = [("event", "tool.execution_start", {"toolCallId": "t", "toolName": "bash"})]
    for minute in range(15):
        script += [
            ("call", ten_minutes_pass),
            ("event", "assistant.message", {"content": f"{minute}"}),
        ]
    sdk.client = FakeClient(script)
    recorder = Recorder()
    published: List[tuple] = []
    outcome = await run(make_req(tmp_path), recorder, quiet=_watch(clock, published))
    assert outcome.status == "completed"
    assert sdk.client.session.abort_calls == 0
    assert len([e for e in recorder.events if e.kind == "text"]) == 15
    assert published == []


async def test_streamed_output_is_activity_and_silence_raises_one_notice_that_clears(
    sdk, clock, tmp_path
):
    def minutes(n):
        async def advance(session):
            clock.now += n * 60.0
            await asyncio.sleep(0.05)  # the turn loop looks while nothing arrives

        return advance

    script: List[Any] = [("event", "tool.execution_start", {"toolCallId": "t", "toolName": "bash"})]
    # Over an hour of output every five minutes: never quiet.
    for chunk in range(14):
        script += [
            ("call", minutes(5)),
            (
                "event",
                "tool.shell_output",
                {"toolCallId": "t", "text": f"line {chunk}", "sequence": chunk},
            ),
        ]
    published: List[tuple] = []
    checkpoint: Dict[str, int] = {}

    async def note(session):
        checkpoint["after_streaming"] = len(published)

    # Then sixty silent minutes, then one event.
    script += [("call", note), ("call", minutes(61))]

    async def note_raised(session):
        checkpoint["after_silence"] = len(published)

    script += [
        ("call", note_raised),
        ("event", "tool.shell_output", {"toolCallId": "t", "text": "late", "sequence": 99}),
        ("sleep", 0.05),
    ]
    sdk.client = FakeClient(script)
    await run(make_req(tmp_path), Recorder(), quiet=_watch(clock, published))
    assert checkpoint["after_streaming"] == 0
    assert [kind for kind, _ in published][: checkpoint["after_silence"]] == ["run_quiet"]
    assert [kind for kind, _ in published] == ["run_quiet", "run_quiet_cleared"]
    assert published[1][1]["reason"] == "activity"


async def test_seventy_minutes_on_an_approval_card_is_not_quiet(sdk, clock, tmp_path):
    sdk.client = FakeClient([("permission", _write(tmp_path / "a.txt", "c1"))])
    recorder = Recorder(approve=[True])

    async def operator_takes_seventy_minutes():
        # What `_await_operator_permission` does around the card (agent_trigger.py).
        run_waits.begin("run-sdk-1", "card", time.time() + 3600 * 2)
        try:
            for _ in range(7):
                clock.now += 600.0
                await asyncio.sleep(0.03)
        finally:
            run_waits.end("run-sdk-1", "card")

    recorder.on_approval = operator_takes_seventy_minutes
    published: List[tuple] = []
    outcome = await run(
        make_req(tmp_path, permission_mode="manual"), recorder, quiet=_watch(clock, published)
    )
    assert outcome.status == "completed"
    assert recorder.cards and published == []
    run_waits.clear("run-sdk-1")


async def test_stop_ends_the_quiet_watch(sdk, clock, tmp_path):
    sdk.client = FakeClient([("until_aborted",)])
    published: List[tuple] = []
    watch = _watch(clock, published)

    stop = {"now": False}
    recorder = Recorder(stop_when=lambda: stop["now"])

    async def silence_then_stop():
        await asyncio.sleep(0.05)
        clock.now += 3601.0
        await asyncio.sleep(0.05)
        stop["now"] = True

    presser = asyncio.ensure_future(silence_then_stop())
    outcome = await run(make_req(tmp_path), recorder, quiet=watch)
    await presser
    assert outcome.status == "interrupted"
    assert [kind for kind, _ in published] == ["run_quiet", "run_quiet_cleared"]
    assert published[1][1]["reason"] == "stopped"
