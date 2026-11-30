"""Tests for codex_appserver.run_turn — the per-turn orchestrator.

`run_turn` hardcodes spawning `[cli, "app-server"]` (task 2.1's per-turn-process design), so
it can't be pointed at a stand-in script the way `AppServerProcess` itself is tested
(`test_codex_appserver_process.py`). Instead these patch `AppServerProcess.spawn` to return a
scripted fake session — the same real message sequences captured live in
`testbed/scratch/probe_appserver_turn.py` and `probe_appserver_approval.py`, replayed through
`run_turn`'s actual notification-handling loop rather than a fresh guess at the shapes.
"""

import asyncio

import pytest

from hub import codex_appserver
from hub.codex_appserver import TurnOutcome, run_turn


class _FakeSession:
    """Drives `run_turn` through a scripted request/response and notification sequence.

    `responses` maps method name -> the `result` dict `request()` should return.
    `notifications` is consumed in order by `next_notification()`.
    """

    def __init__(self, responses, notifications, *, returncode=None, stderr_tail=""):
        self._responses = dict(responses)
        self._notifications = list(notifications)
        self.sent_requests = []
        self.sent_responses = []
        self._running = True
        self.closed_with_force = None
        # The real session exposes both, and `run_turn` reports them when a process dies. A fake
        # that omits them would let a regression in that reporting pass unnoticed here.
        self.returncode = returncode
        self._stderr_tail = stderr_tail
        self.lost = None
        # The real session's reader stamps this on every message; the quiet check reads it.
        self.last_message_at = None

    async def request(self, method, params, timeout=30.0):
        self.sent_requests.append((method, params))
        return {"id": 0, "result": self._responses[method]}

    async def notify(self, method, params):
        pass

    async def respond(self, request_id, result):
        self.sent_responses.append((request_id, result))

    async def next_notification(self, timeout=None):
        if not self._notifications:
            await asyncio.sleep(0)
            raise asyncio.TimeoutError()
        return self._notifications.pop(0)

    def is_running(self):
        return self._running

    def output_lost(self):
        return self.lost

    def stderr_tail(self, limit=2000):
        return self._stderr_tail

    def process_ended_error(self, message, method=None):
        return codex_appserver.AppServerError(
            message,
            exit_code=self.returncode,
            method=method,
            stderr_tail=self._stderr_tail,
        )

    async def end_commands(self):
        # Recorded among the requests, so a test can tell what a stop did first (F1162).
        self.sent_requests.append(("<end_commands>", None))

    async def close(self, force=False):
        self._running = False
        self.closed_with_force = force


def _patch_spawn(monkeypatch, fake_session):
    async def _fake_spawn(cmd, *, cwd=None, env=None):
        return fake_session

    # `run_turn` resolves the executable *before* it spawns, so patching `spawn` alone still left
    # these 16 tests requiring a real `codex` on PATH — which every developer machine here has and
    # no CI runner does. They were green locally and had never once run in CI, because `hub-test`
    # was failing at its install step. Resolution is `test_pty_runner`'s subject, not this file's:
    # what is under test here is `run_turn`'s notification-handling loop against a scripted session.
    monkeypatch.setattr(codex_appserver, "resolve_executable", lambda cmd: list(cmd))
    monkeypatch.setattr(codex_appserver.AppServerProcess, "spawn", _fake_spawn)


async def _noop(item):
    pass


def _collector(target_list):
    async def _append(item):
        target_list.append(item)

    return _append


THREAD_START_RESULT = {"thread": {"id": "019fd61e-d230-7d61-8d80-5cf5840c94f8"}}
TURN_START_RESULT = {"turn": {"id": "019fd61e-d2fe-7281-a345-b80af4674630"}}

# Trimmed from a real captured sequence (probe_appserver_turn.py): agentMessage -> commandExecution
# -> tokenUsage -> final agentMessage -> turn/completed.
_HAPPY_PATH_NOTIFICATIONS = [
    {
        "method": "item/completed",
        "params": {"item": {"type": "agentMessage", "text": "I'm on it.", "phase": "commentary"}},
    },
    {
        "method": "item/started",
        "params": {"item": {"type": "commandExecution", "id": "call_1", "command": "echo hi"}},
    },
    {
        "method": "item/completed",
        "params": {
            "item": {
                "type": "commandExecution",
                "id": "call_1",
                "aggregatedOutput": "hi\n",
                "exitCode": 0,
            }
        },
    },
    {
        "method": "thread/tokenUsage/updated",
        "params": {
            "tokenUsage": {
                "last": {"inputTokens": 100, "outputTokens": 10},
                "modelContextWindow": 200000,
            }
        },
    },
    {
        "method": "item/completed",
        "params": {"item": {"type": "agentMessage", "text": "OK", "phase": "final_answer"}},
    },
    {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
]


class TestRunTurnHappyPath:
    @pytest.mark.asyncio
    async def test_completed_turn_emits_events_in_order_and_returns_completed(self, monkeypatch):
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=list(_HAPPY_PATH_NOTIFICATIONS),
        )
        _patch_spawn(monkeypatch, fake)

        events = []
        usages = []
        accountings = []

        outcome = await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="do the thing",
            model="gpt-5.6-luna",
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_collector(events),
            on_usage=_collector(usages),
            on_accounting=_collector(accountings),
        )

        assert outcome == TurnOutcome(
            thread_id="019fd61e-d230-7d61-8d80-5cf5840c94f8", status="completed", error=None
        )
        kinds = [e.kind for e in events]
        assert kinds == ["text", "tool_use", "tool_result", "text"]
        assert usages[0].limit_tokens == 200000
        assert accountings[0].total_tokens is not None or accountings[0].input_tokens == 100
        assert fake.closed_with_force is False

    @pytest.mark.asyncio
    async def test_resume_uses_thread_resume_not_thread_start(self, monkeypatch):
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/resume": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
            ],
        )
        _patch_spawn(monkeypatch, fake)

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="continue",
            model=None,
            resume_thread_id="019fd481-71f1-7e90-98dc-9033753492bc",
            yolo=False,
            mcp_command=None,
            on_event=_noop,
        )

        methods_called = [m for m, _ in fake.sent_requests]
        assert "thread/resume" in methods_called
        assert "thread/start" not in methods_called
        resume_params = next(p for m, p in fake.sent_requests if m == "thread/resume")
        assert resume_params["threadId"] == "019fd481-71f1-7e90-98dc-9033753492bc"

    @pytest.mark.asyncio
    async def test_on_thread_started_fires_before_turn_start_and_before_any_event(
        self, monkeypatch
    ):
        """Task 2.8's integration needs the thread id before any `on_event` call, to bind
        `Conversation.provider_session_id` the same way the `exec` path resolves
        `session_id` before that line's own events are recorded."""
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=list(_HAPPY_PATH_NOTIFICATIONS),
        )
        _patch_spawn(monkeypatch, fake)

        calls = []

        async def _on_thread_started(thread_id):
            calls.append(("thread_started", thread_id))

        async def _on_event(event):
            calls.append(("event", event.kind))

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_on_event,
            on_thread_started=_on_thread_started,
        )

        assert calls[0] == ("thread_started", "019fd61e-d230-7d61-8d80-5cf5840c94f8")
        assert all(call[0] == "event" for call in calls[1:])
        methods_called = [m for m, _ in fake.sent_requests]
        assert methods_called.index("thread/start") < methods_called.index("turn/start")

    @pytest.mark.asyncio
    async def test_mcp_command_is_registered_in_thread_start_config(self, monkeypatch):
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
            ],
        )
        _patch_spawn(monkeypatch, fake)

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=["python", "mcp_server.py"],
            on_event=_noop,
        )

        start_params = next(p for m, p in fake.sent_requests if m == "thread/start")
        mcp_config = start_params["config"]["mcp_servers"]["agentweave"]
        assert mcp_config["command"] == "python"
        assert mcp_config["args"] == ["mcp_server.py"]
        assert "HUB_URL" in mcp_config["env_vars"]
        # F461: the configured question wait must be forwarded to the tool server too.
        assert "AW_QUESTION_TIMEOUT" in mcp_config["env_vars"]


class TestRunTurnServerRequests:
    @pytest.mark.asyncio
    async def test_command_approval_is_answered_via_decide_approval(self, monkeypatch):
        # Real captured shape (probe_appserver_approval.py), minus the fields run_turn ignores.
        approval_request = {
            "id": 0,
            "method": "item/commandExecution/requestApproval",
            "params": {"command": "write outside workspace"},
        }
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                approval_request,
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ],
        )
        _patch_spawn(monkeypatch, fake)

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_noop,
        )

        assert fake.sent_responses == [(0, {"decision": "decline"})]

    @pytest.mark.asyncio
    async def test_yolo_approves_command_execution(self, monkeypatch):
        approval_request = {
            "id": 0,
            "method": "item/commandExecution/requestApproval",
            "params": {},
        }
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                approval_request,
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ],
        )
        _patch_spawn(monkeypatch, fake)

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=True,
            mcp_command=None,
            on_event=_noop,
        )

        assert fake.sent_responses == [(0, {"decision": "accept"})]


class TestRunTurnConfigOverrides:
    """F99 — config-style controls reach `thread/start`.

    Codex's Effort control renders to `-c model_reasoning_effort=<value>` in the argv
    `build_command` produces, and app-server ignores argv entirely: it takes the same overrides
    as `thread/start`'s `config` object. Measured live 2026-08-28 against CLI 0.146.0 — a bogus
    value passed this way is rejected by the provider exactly as `codex exec -c` is, and a valid
    one is written to the rollout's `turn_context` as `"effort": "xhigh"`. So the map is honoured,
    and these assert the Hub actually fills it.
    """

    @pytest.mark.asyncio
    async def test_config_overrides_reach_thread_start(self, monkeypatch):
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
            ],
        )
        _patch_spawn(monkeypatch, fake)

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            config_overrides={"model_reasoning_effort": "xhigh"},
            on_event=_noop,
        )

        start_params = next(p for m, p in fake.sent_requests if m == "thread/start")
        assert start_params["config"]["model_reasoning_effort"] == "xhigh"

    @pytest.mark.asyncio
    async def test_config_overrides_and_mcp_server_share_one_config(self, monkeypatch):
        """The two inputs to `config` are unrelated and must not evict each other — the map used
        to be built only `if mcp_command`, which is the shape that dropped every control."""
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
            ],
        )
        _patch_spawn(monkeypatch, fake)

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=["python", "mcp_server.py"],
            config_overrides={"model_reasoning_effort": "high"},
            on_event=_noop,
        )

        config = next(p for m, p in fake.sent_requests if m == "thread/start")["config"]
        assert config["model_reasoning_effort"] == "high"
        assert config["mcp_servers"]["agentweave"]["command"] == "python"

    @pytest.mark.asyncio
    async def test_no_config_key_when_there_is_nothing_to_put_in_it(self, monkeypatch):
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
            ],
        )
        _patch_spawn(monkeypatch, fake)

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            config_overrides={},
            on_event=_noop,
        )

        assert "config" not in next(p for m, p in fake.sent_requests if m == "thread/start")


class TestRunTurnPlanUpdates:
    """F102 — the agent's plan reaches the timeline on the app-server transport.

    Captured live 2026-08-28: a codex turn asked for a plan emits
    `turn/plan/updated` with `{"plan": [{"step": ..., "status": "pending"}, ...]}` — a
    notification, not an item. `map_item_to_events` carried a branch for `("todoList",
    "planUpdate")` item types that `ThreadItem` has never had, so the plan was invisible on the
    default transport while the code meant to show it looked present. Same dead-branch shape as
    F100's `turn/failed`, found by sweeping the same class.
    """

    @staticmethod
    async def _drive(monkeypatch, notifications):
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                *notifications,
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ],
        )
        _patch_spawn(monkeypatch, fake)
        events = []
        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_collector(events),
        )
        return events

    @staticmethod
    def _plan(*steps):
        return {
            "method": "turn/plan/updated",
            "params": {
                "threadId": "t",
                "turnId": "u",
                "explanation": None,
                "plan": [{"step": step, "status": status} for step, status in steps],
            },
        }

    @pytest.mark.asyncio
    async def test_a_plan_notification_becomes_a_plan_status_event(self, monkeypatch):
        events = await self._drive(
            monkeypatch,
            [self._plan(("Lint the project", "pending"), ("Run the tests", "pending"))],
        )

        assert [e.kind for e in events] == ["status"]
        assert events[0].payload["phase"] == "plan"
        # Same summary shape `exec`'s todo_list items produce (task 2.5: one timeline, two
        # transports) — steps joined, statuses not rendered.
        assert events[0].content == "Lint the project; Run the tests"

    @pytest.mark.asyncio
    async def test_a_plan_whose_only_change_is_a_step_status_is_not_repeated(self, monkeypatch):
        """Statuses are not part of the summary, so a re-send that only moves one carries
        nothing new — and a plan is re-sent on every step transition."""
        events = await self._drive(
            monkeypatch,
            [
                self._plan(("Lint the project", "pending"), ("Run the tests", "pending")),
                self._plan(("Lint the project", "completed"), ("Run the tests", "inProgress")),
            ],
        )

        assert len(events) == 1

    @pytest.mark.asyncio
    async def test_a_genuinely_changed_plan_is_reported_again(self, monkeypatch):
        events = await self._drive(
            monkeypatch,
            [
                self._plan(("Lint the project", "pending")),
                self._plan(("Lint the project", "completed"), ("Ship it", "pending")),
            ],
        )

        assert [e.content for e in events] == [
            "Lint the project",
            "Lint the project; Ship it",
        ]


class TestRunTurnMcpStartupFailure:
    """F101 — the Hub's own MCP server failing to start is the loudest thing that can happen
    to a turn, and it used to be the quietest.

    Live capture, 2026-08-28: `mcpServer/startupStatus/updated` reported
    `status: "failed"` with *"MCP client for `agentweave` failed to start: … connection closed:
    initialize response"*, the notification was dropped, the agent answered "Unavailable" when
    asked for an AgentWeave tool, and the run finalised `completed` with `Run.error` NULL. An
    agent with no collaboration surface — no messages, evidence, task updates or questions —
    looked exactly like an agent that had simply done nothing.
    """

    @staticmethod
    def _fake(notifications):
        return _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                *notifications,
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ],
        )

    @staticmethod
    def _startup(name, status, error=None):
        return {
            "method": "mcpServer/startupStatus/updated",
            "params": {"name": name, "status": status, "error": error},
        }

    async def _drive(self, monkeypatch, notifications):
        fake = self._fake(notifications)
        _patch_spawn(monkeypatch, fake)
        events = []
        outcome = await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=["python", "mcp_server.py"],
            on_event=_collector(events),
        )
        return outcome, events

    @pytest.mark.asyncio
    async def test_own_server_failing_to_start_is_reported_and_names_the_consequence(
        self, monkeypatch
    ):
        outcome, events = await self._drive(
            monkeypatch,
            [
                self._startup("agentweave", "starting"),
                self._startup(
                    "agentweave",
                    "failed",
                    "MCP client for `agentweave` failed to start: connection closed",
                ),
            ],
        )

        assert [e.kind for e in events] == ["error"]
        assert events[0].payload["code"] == "codex_mcp_server_failed"
        assert "no AgentWeave tools" in events[0].content
        assert "connection closed" in events[0].content
        # Not a turn failure: a model with no tools may still be useful, and that is the
        # operator's call to make — but only if they are told.
        assert outcome.status == "completed"

    @pytest.mark.asyncio
    async def test_a_repeated_failure_notification_is_reported_once(self, monkeypatch):
        """The app-server repeats every startup transition; measured live, twice each."""
        failure = self._startup("agentweave", "failed", "connection closed")
        _, events = await self._drive(monkeypatch, [failure, failure])

        assert len(events) == 1

    @pytest.mark.asyncio
    async def test_starting_ready_and_cancelled_are_not_reported(self, monkeypatch):
        """`cancelled` is on the path a failing server takes to `failed` — reporting it would
        report the same failure twice under two names."""
        _, events = await self._drive(
            monkeypatch,
            [
                self._startup("agentweave", "starting"),
                self._startup("agentweave", "cancelled"),
                self._startup("agentweave", "ready"),
            ],
        )

        assert events == []

    @pytest.mark.asyncio
    async def test_another_servers_failure_is_reported_without_claiming_this_turn_is_toolless(
        self, monkeypatch
    ):
        """`codex_apps` and anything else in the operator's own Codex config: worth saying,
        but it costs this Hub's collaboration surface nothing."""
        _, events = await self._drive(monkeypatch, [self._startup("codex_apps", "failed", "boom")])

        assert len(events) == 1
        assert "codex_apps" in events[0].content
        assert "no AgentWeave tools" not in events[0].content


class TestRunTurnFailureModes:
    @pytest.mark.asyncio
    async def test_turn_completed_with_failed_status_is_a_failure(self, monkeypatch):
        """F100 — `turn/completed` means the turn ENDED, not that it succeeded.

        CLI 0.146.0's `ServerNotification` schema has no `turn/failed` at all; a provider error
        arrives as `turn/completed` carrying `turn.status == "failed"` and a `TurnError`. Reading
        the method name alone reported a 400 as a completed run with zero output and no error.
        This payload is the live one, captured 2026-08-28.
        """
        provider_error = (
            '{"type": "error", "error": {"type": "invalid_request_error", "message": '
            '"[ReasoningEffortParam] [reasoning.effort] [invalid_enum_value] Invalid value."}, '
            '"status": 400}'
        )
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "019fd61e-d230-7d61-8d80-5cf5840c94f8",
                        "turn": {
                            "id": "t1",
                            "items": [],
                            "status": "failed",
                            "error": {"message": provider_error, "codexErrorInfo": "other"},
                        },
                    },
                }
            ],
        )
        _patch_spawn(monkeypatch, fake)

        events = []
        outcome = await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_collector(events),
        )

        assert outcome.status == "failed"
        assert "invalid_enum_value" in outcome.error
        assert [e.kind for e in events] == ["error"]

    @pytest.mark.asyncio
    async def test_turn_completed_with_interrupted_status_is_not_a_completion(self, monkeypatch):
        """A turn stopped by something other than this Hub's own `should_interrupt`."""
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                {
                    "method": "turn/completed",
                    "params": {"turn": {"id": "t1", "items": [], "status": "interrupted"}},
                }
            ],
        )
        _patch_spawn(monkeypatch, fake)

        outcome = await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_noop,
        )

        assert outcome.status == "interrupted"

    @pytest.mark.asyncio
    async def test_turn_failed_notification_is_reported(self, monkeypatch):
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                {"method": "turn/failed", "params": {"error": {"message": "model unavailable"}}}
            ],
        )
        _patch_spawn(monkeypatch, fake)

        events = []
        outcome = await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_collector(events),
        )

        assert outcome.status == "failed"
        assert "model unavailable" in outcome.error
        assert events[0].kind == "error"

    @pytest.mark.asyncio
    async def test_process_death_mid_turn_fails_fast_not_after_full_timeout(self, monkeypatch):
        """Task 2.7: process death mid-turn ends the turn at once, with no time limit to fall
        back on (`a-long-command-does-not-kill-a-codex-or-copilot-turn`, real-failures-still-end-
        turn)."""
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[],  # process "dies" before anything else arrives
        )
        fake._running = False  # simulate the process having already exited
        _patch_spawn(monkeypatch, fake)

        outcome = await asyncio.wait_for(
            run_turn(
                cli="codex",
                cwd="/workspace",
                env=None,
                prompt="hi",
                model=None,
                resume_thread_id=None,
                yolo=False,
                mcp_command=None,
                on_event=_noop,
            ),
            timeout=10,  # there is no deadline: without the death check this would never end
        )

        assert outcome.status == "failed"
        assert "ended" in outcome.error

    @pytest.mark.asyncio
    async def test_lost_output_with_the_process_alive_fails_fast_not_after_full_timeout(
        self, monkeypatch
    ):
        """A child the Hub can no longer hear must end the turn, not leave it shown as working."""
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[],
        )
        fake.lost = "the Hub stopped reading the app-server's output: ValueError()"
        _patch_spawn(monkeypatch, fake)

        outcome = await asyncio.wait_for(
            run_turn(
                cli="codex",
                cwd="/workspace",
                env=None,
                prompt="hi",
                model=None,
                resume_thread_id=None,
                yolo=False,
                mcp_command=None,
                on_event=_noop,
            ),
            timeout=10,
        )

        assert outcome.status == "failed"
        assert "stopped reading" in outcome.error
        assert fake.closed_with_force is not None

    @pytest.mark.asyncio
    async def test_a_silent_turn_longer_than_the_old_limit_completes(self, monkeypatch):
        """`a-long-command-does-not-kill-a-codex-or-copilot-turn` FR-1: twelve silent minutes --
        an 11-minute command with nothing on its output -- and then the turn's end. The loop's
        clock is moved a minute on at every silent second it waits, so the old 600 s deadline
        would have cut it at the tenth; with no deadline it ends as the app-server reports."""
        loop = asyncio.get_running_loop()
        real_time = loop.time
        offset = {"s": 0.0}
        monkeypatch.setattr(loop, "time", lambda: real_time() + offset["s"])
        silent_minutes = {"n": 0}

        class _SilentCommand(_FakeSession):
            async def next_notification(self, timeout=None):
                if self._notifications:
                    return self._notifications.pop(0)
                if silent_minutes["n"] < 12:
                    silent_minutes["n"] += 1
                    offset["s"] += 60.0
                    await asyncio.sleep(0)
                    raise asyncio.TimeoutError()
                return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

        fake = _SilentCommand(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[],
        )
        _patch_spawn(monkeypatch, fake)

        # No `wait_for` guard: its timer runs on the same moved clock and would fire first.
        outcome = await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_noop,
        )

        assert silent_minutes["n"] == 12
        assert outcome.status == "completed"
        assert outcome.error is None

    def test_run_turn_takes_no_turn_timeout(self):
        import inspect

        assert "turn_timeout" not in inspect.signature(run_turn).parameters
        assert not hasattr(codex_appserver, "DEFAULT_TURN_TIMEOUT_SECONDS")
        assert not hasattr(codex_appserver, "TURN_TIMEOUT_ERROR_KIND")


class TestRunTurnInterrupt:
    @pytest.mark.asyncio
    async def test_should_interrupt_sends_turn_interrupt_and_force_closes(self, monkeypatch):
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
                "turn/interrupt": {},
            },
            notifications=[
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
            ],
        )
        _patch_spawn(monkeypatch, fake)

        outcome = await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_noop,
            should_interrupt=lambda: True,
        )

        assert outcome.status == "interrupted"
        assert "turn/interrupt" in [m for m, _ in fake.sent_requests]
        assert fake.closed_with_force is True
        # F1162: the turn's commands are ended before the interrupt, while the tree is whole.
        methods = [m for m, _ in fake.sent_requests]
        assert methods.index("<end_commands>") < methods.index("turn/interrupt")

    @pytest.mark.asyncio
    async def test_a_stop_the_app_server_never_answers_still_ends_the_turn(self, monkeypatch):
        """stop-ends-quiet-turn: with no time limit to fall back on, a stopped turn whose
        app-server never reports the end is ended as interrupted after the grace, and closed
        with force so the command it was running is ended."""
        monkeypatch.setattr(codex_appserver, "INTERRUPT_GRACE_SECONDS", 0.3)
        fake = _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
                "turn/interrupt": {},
            },
            notifications=[],  # a silent command, and no turn/completed after the interrupt
        )
        _patch_spawn(monkeypatch, fake)

        outcome = await asyncio.wait_for(
            run_turn(
                cli="codex",
                cwd="/workspace",
                env=None,
                prompt="hi",
                model=None,
                resume_thread_id=None,
                yolo=False,
                mcp_command=None,
                on_event=_noop,
                should_interrupt=lambda: True,
            ),
            timeout=10,
        )

        assert outcome.status == "interrupted"
        assert outcome.error is None
        assert fake.closed_with_force is True
        assert "<end_commands>" in [m for m, _ in fake.sent_requests]


class TestRunTurnReportsRefusals:
    """A refusal this runtime decides by itself has to reach the operator.

    Claude's refusals reach the event log through `approve_tool_call`, which is a
    `--permission-prompt-tool` flag and therefore Claude-only. A Codex agent declined by its own
    sandbox produced nothing: no event, no SSE frame, no line in the timeline. Found live, when a
    reviewing agent was refused permission to write its own review file, said so in prose, and the
    Hub's durable record showed a clean run.

    `decide_approval` stays pure -- `test_codex_appserver.py` asserts that as a table -- so the
    reporting is the caller's, and these cover the caller.
    """

    @staticmethod
    def _approval(method="item/commandExecution/requestApproval", params=None):
        return {"id": 0, "method": method, "params": params or {"command": "rm -rf /"}}

    @staticmethod
    def _session(request):
        return _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                request,
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ],
        )

    async def _run(self, monkeypatch, request, **kwargs):
        fake = self._session(request)
        _patch_spawn(monkeypatch, fake)
        refusals = []

        async def _on_refusal(method, subject):
            refusals.append((method, subject))

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_noop,
            on_refusal=_on_refusal,
            **kwargs,
        )
        return fake, refusals

    @pytest.mark.asyncio
    async def test_a_decline_is_reported(self, monkeypatch):
        fake, refusals = await self._run(monkeypatch, self._approval())

        assert fake.sent_responses == [(0, {"decision": "decline"})]
        assert len(refusals) == 1
        method, subject = refusals[0]
        assert method == "item/commandExecution/requestApproval"
        assert subject["command"] == "rm -rf /"

    @pytest.mark.asyncio
    async def test_an_outside_workspace_decline_is_reported(self, monkeypatch):
        """The posture that produced the live finding: `workspace`, refusing a path outside it."""
        request = self._approval(params={"command": "ls", "cwd": "/somewhere/else"})
        fake, refusals = await self._run(
            monkeypatch, request, posture="workspace", workspace="/workspace"
        )

        assert fake.sent_responses == [(0, {"decision": "decline"})]
        assert [method for method, _ in refusals] == ["item/commandExecution/requestApproval"]

    @pytest.mark.asyncio
    async def test_an_accepted_action_is_not_reported(self, monkeypatch):
        """An event per allowed action buries the refusals among them."""
        fake, refusals = await self._run(
            monkeypatch,
            self._approval(params={"command": "ls", "cwd": "/workspace/sub"}),
            posture="workspace",
            workspace="/workspace",
        )

        assert fake.sent_responses == [(0, {"decision": "accept"})]
        assert refusals == []

    @pytest.mark.asyncio
    async def test_an_operator_answered_refusal_is_not_reported_twice(self, monkeypatch):
        """That path already records the refusal through the request the operator answered.

        Telling them twice that one action was refused is worse than the silence this fixes.
        """
        fake = self._session(self._approval())
        _patch_spawn(monkeypatch, fake)
        refusals = []

        async def _on_refusal(method, subject):
            refusals.append((method, subject))

        async def _ask(method, subject):
            return False  # the operator refuses

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_noop,
            posture="operator",
            request_approval=_ask,
            on_refusal=_on_refusal,
        )

        assert fake.sent_responses == [(0, {"decision": "decline"})]
        assert refusals == []

    @pytest.mark.asyncio
    async def test_an_unrecognised_method_decline_is_reported(self, monkeypatch):
        _, refusals = await self._run(
            monkeypatch, self._approval(method="something/new", params={})
        )
        assert [method for method, _ in refusals] == ["something/new"]

    @pytest.mark.asyncio
    async def test_a_turn_without_a_reporter_still_answers_every_request(self, monkeypatch):
        """`on_refusal` is optional, and silence must never become a deadlock."""
        fake = self._session(self._approval())
        _patch_spawn(monkeypatch, fake)

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_noop,
        )

        assert fake.sent_responses == [(0, {"decision": "decline"})]


class TestFileChangeApprovalNamesTheFiles:
    """F107: the operator's card said "a file change" and nothing else.

    Codex's `item/fileChange/requestApproval` genuinely carries no paths -- verified against
    `codex app-server generate-json-schema` at CLI 0.146.0, whose `FileChangeRequestApprovalParams`
    has only `itemId`, `startedAtMs`, `threadId`, `turnId`, `grantRoot` and `reason`. But the
    `fileChange` *item* the approval names does carry them, and it arrives first: on the live drive
    of 2026-08-28 07:52 the item was persisted at 06:53:14.339 and the request created at
    06:53:14.352. So the Hub already holds the filenames when it builds the card.

    These cover the wiring rather than the shape -- `test_permission_approver.py` covers the shape.
    The turn loop is where a refactor would quietly stop recording items, and then the card would
    go back to naming a category with no test noticing.
    """

    ITEM_ID = "item-9c1"
    APPROVAL_METHOD = "item/fileChange/requestApproval"

    @staticmethod
    def _item(item_id, changes):
        return {
            "method": "item/started",
            "params": {"item": {"id": item_id, "type": "fileChange", "changes": changes}},
        }

    @classmethod
    def _session(cls, notifications):
        return _FakeSession(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
            },
            notifications=[
                *notifications,
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ],
        )

    async def _ask(self, monkeypatch, notifications, **kwargs):
        """Run a turn under the operator posture and return every subject it put on a card."""
        fake = self._session(notifications)
        _patch_spawn(monkeypatch, fake)
        asked = []

        async def _request_approval(method, subject):
            asked.append((method, subject))
            return True

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_noop,
            posture="operator",
            request_approval=_request_approval,
            **kwargs,
        )
        return fake, asked

    @pytest.mark.asyncio
    async def test_the_card_names_the_file_the_approval_refers_to(self, monkeypatch):
        """The defect itself: `rm -rf ~` and a README edit used to render the same card."""
        _, asked = await self._ask(
            monkeypatch,
            [
                self._item(
                    self.ITEM_ID,
                    [{"path": "/workspace/ask-me-probe.txt", "kind": {"type": "add"}, "diff": "P"}],
                ),
                {
                    "id": 0,
                    "method": self.APPROVAL_METHOD,
                    "params": {"itemId": self.ITEM_ID, "grantRoot": None, "reason": None},
                },
            ],
        )

        assert len(asked) == 1
        assert asked[0][1]["paths"] == ["/workspace/ask-me-probe.txt"]

    @pytest.mark.asyncio
    async def test_every_file_in_a_multi_file_patch_is_named(self, monkeypatch):
        """One approval covers the whole patch, so a card naming one of its files under-reports."""
        _, asked = await self._ask(
            monkeypatch,
            [
                self._item(
                    self.ITEM_ID,
                    [
                        {"path": "a.py", "kind": {"type": "add"}, "diff": ""},
                        {"path": "b.py", "kind": {"type": "delete"}, "diff": ""},
                    ],
                ),
                {
                    "id": 0,
                    "method": self.APPROVAL_METHOD,
                    "params": {"itemId": self.ITEM_ID, "grantRoot": None, "reason": None},
                },
            ],
        )

        assert asked[0][1]["paths"] == ["a.py", "b.py"]

    @pytest.mark.asyncio
    async def test_the_right_item_is_named_when_the_turn_has_seen_several(self, monkeypatch):
        """Resolution is by id, not by recency -- a turn patches more than one file per turn."""
        _, asked = await self._ask(
            monkeypatch,
            [
                self._item("item-other", [{"path": "wrong.py", "kind": {}, "diff": ""}]),
                self._item(self.ITEM_ID, [{"path": "right.py", "kind": {}, "diff": ""}]),
                self._item("item-later", [{"path": "also-wrong.py", "kind": {}, "diff": ""}]),
                {
                    "id": 0,
                    "method": self.APPROVAL_METHOD,
                    "params": {"itemId": self.ITEM_ID, "grantRoot": None, "reason": None},
                },
            ],
        )

        assert asked[0][1]["paths"] == ["right.py"]

    @pytest.mark.asyncio
    async def test_an_unresolvable_item_falls_back_rather_than_inventing_a_path(self, monkeypatch):
        """The ordering held live, but a card that guessed would be worse than one that admits it.

        `paths` is absent rather than empty, so the UI falls through to `grantRoot`/`reason`
        exactly as it did before F107 instead of rendering an empty list as "no files".
        """
        _, asked = await self._ask(
            monkeypatch,
            [
                {
                    "id": 0,
                    "method": self.APPROVAL_METHOD,
                    "params": {"itemId": "never-seen", "grantRoot": "/w", "reason": "edit"},
                },
            ],
        )

        assert asked[0][1] == {"grantRoot": "/w", "reason": "edit"}

    @pytest.mark.asyncio
    async def test_a_refusal_the_runtime_decided_names_the_files_too(self, monkeypatch):
        """The refusal record had the same blind spot: it named a root, or nothing at all."""
        fake = self._session(
            [
                self._item(self.ITEM_ID, [{"path": "/outside/x.py", "kind": {}, "diff": ""}]),
                {
                    "id": 0,
                    "method": self.APPROVAL_METHOD,
                    "params": {"itemId": self.ITEM_ID, "grantRoot": None, "reason": None},
                },
            ]
        )
        _patch_spawn(monkeypatch, fake)
        refusals = []

        async def _on_refusal(method, subject):
            refusals.append((method, subject))

        await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=None,
            on_event=_noop,
            on_refusal=_on_refusal,
        )

        assert fake.sent_responses == [(0, {"decision": "decline"})]
        assert refusals[0][1]["paths"] == ["/outside/x.py"]


class TestApprovalLabel:
    def test_the_refused_action_reads_as_a_thing(self):
        """The timeline renders "{agent} refused {tool_name}"."""
        assert codex_appserver.approval_label("item/commandExecution/requestApproval") == "Bash"
        assert codex_appserver.approval_label("item/fileChange/requestApproval") == "Write"

    def test_an_unknown_method_is_passed_through_rather_than_hidden(self):
        assert codex_appserver.approval_label("future/method") == "future/method"


class TestRunTurnRecordsTheHubsServer:
    """`a-run-reaches-the-hub-without-mcp` 2.6 (design D1, D12): Codex app-server's own
    `mcpServer/startupStatus/updated` for the Hub's server is a harness report -- `ready` is
    `connected`, `failed` is `failed` -- and its failure message is worded for what the run was
    told. Every other status, and every other server, reports nothing."""

    async def _drive(self, monkeypatch, notifications, *, told=None, on_mcp_status=None):
        fake = TestRunTurnMcpStartupFailure._fake(notifications)
        _patch_spawn(monkeypatch, fake)
        events = []
        outcome = await run_turn(
            cli="codex",
            cwd="/workspace",
            env=None,
            prompt="hi",
            model=None,
            resume_thread_id=None,
            yolo=False,
            mcp_command=["python", "mcp_server.py"],
            on_event=_collector(events),
            told_access_path=told,
            on_mcp_status=on_mcp_status,
        )
        return outcome, events

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status, reported",
        [("ready", ["connected"]), ("failed", ["failed"]), ("starting", []), ("cancelled", [])],
    )
    async def test_the_own_servers_status_is_reported(self, monkeypatch, status, reported):
        seen = []

        async def record(value):
            seen.append(value)

        startup = TestRunTurnMcpStartupFailure._startup
        await self._drive(
            monkeypatch,
            [startup("agentweave", status, "x"), startup("other", "ready")],
            on_mcp_status=record,
        )
        assert seen == reported

    @pytest.mark.asyncio
    async def test_a_raising_recorder_never_fails_the_turn(self, monkeypatch):
        async def boom(value):
            raise RuntimeError("database is locked")

        startup = TestRunTurnMcpStartupFailure._startup
        outcome, _ = await self._drive(
            monkeypatch, [startup("agentweave", "ready")], on_mcp_status=boom
        )
        assert outcome.status == "completed"

    @pytest.mark.asyncio
    async def test_a_run_told_the_call_command_is_not_told_it_had_no_tools(self, monkeypatch):
        """Review fix 6: "this turn had no AgentWeave tools" is false for a run told `aw-tool`."""
        startup = TestRunTurnMcpStartupFailure._startup
        _, events = await self._drive(
            monkeypatch, [startup("agentweave", "failed", "connection closed")], told="shim"
        )
        (event,) = events
        assert event.payload["code"] == "codex_mcp_server_failed"
        assert "aw-tool" in event.content
        assert "no AgentWeave tools" not in event.content
        assert "connection closed" in event.content

    @pytest.mark.asyncio
    async def test_a_run_told_mcp_keeps_todays_message(self, monkeypatch):
        startup = TestRunTurnMcpStartupFailure._startup
        _, events = await self._drive(
            monkeypatch, [startup("agentweave", "failed", "connection closed")], told="mcp"
        )
        (event,) = events
        assert "no AgentWeave tools" in event.content
