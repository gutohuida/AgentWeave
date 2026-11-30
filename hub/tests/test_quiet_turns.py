"""A quiet Codex or Copilot turn is told to the operator, once, and never acted on.

`a-long-command-does-not-kill-a-codex-or-copilot-turn` FR-3 to FR-9, through the real turn loops
(`codex_appserver.run_turn`, `copilot_acp.run_turn`) with scripted harnesses and a fake clock: the
watch reads the clock it was given, and each scripted harness stamps `last_message_at` on that
clock whenever it sends something, as the real readers do on the loop's. A silent step moves the
clock on and delivers nothing, so the loop's own periodic wake is what notices the hour.

The notice is published through the real `sse_manager`, so the `operator_notice` it turns into is
the one the page and the Windows notifier read.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import pytest

from hub import codex_appserver, copilot_acp, quiet_turns, run_waits
from hub.codex_appserver import run_turn as codex_run_turn
from hub.copilot_acp import run_turn as copilot_run_turn
from hub.operator_notices import NOTICE_EVENT
from hub.sse import sse_manager

from .test_codex_appserver_run_turn import (
    THREAD_START_RESULT,
    TURN_START_RESULT,
    _FakeSession,
)
from .test_codex_appserver_run_turn import _patch_spawn as _patch_codex_spawn
from .test_copilot_acp_run_turn import (
    _END_TURN,
    _OPTIONS,
    AGENT_NAME,
    SESSION_ID,
    WORK,
    _FakeACPSession,
    _new_with,
)
from .test_copilot_acp_run_turn import _patch_spawn as _patch_copilot_spawn

PROJECT = "proj-quiet"
MINUTE = 60.0
HOUR = quiet_turns.QUIET_SECONDS


class Clock:
    def __init__(self) -> None:
        self.t = 10_000.0

    def __call__(self) -> float:
        return self.t


class Stream:
    """What the real SSE manager published for the project."""

    def __init__(self) -> None:
        self._queue = sse_manager.subscribe(PROJECT)
        self.seen: List[tuple] = []

    def drain(self) -> List[tuple]:
        while not self._queue.empty():
            event = self._queue.get_nowait()
            data = event.data
            self.seen.append((event.event, json.loads(data) if isinstance(data, str) else data))
        return self.seen

    def of(self, event_type: str) -> List[Dict[str, Any]]:
        return [data for kind, data in self.drain() if kind == event_type]

    def close(self) -> None:
        sse_manager.unsubscribe(PROJECT, self._queue)


@pytest.fixture
def stream():
    s = Stream()
    yield s
    s.close()


def _watch(clock: Clock, run_id: str = "run-quiet", agent: str = "Coder") -> quiet_turns.QuietWatch:
    return quiet_turns.QuietWatch(
        project_id=PROJECT,
        run_id=run_id,
        agent=agent,
        task_id="task-q",
        build_id="build-q",
        clock=clock,
    )


def _minutes(n: int) -> List[float]:
    return [MINUTE] * n


# --- Codex -------------------------------------------------------------------------------------

_COMPLETED = {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
_INTERRUPTED = {"method": "turn/completed", "params": {"turn": {"status": "interrupted"}}}


def _delta(text: str) -> Dict[str, Any]:
    return {
        "method": "item/commandExecution/outputDelta",
        "params": {"itemId": "call_1", "delta": text},
    }


class _CodexTimeline(_FakeSession):
    """An app-server playing *steps* at the loop's wakes: a number is that many seconds of
    silence (the clock moves on, nothing arrives); a dict is a message sent now; a callable (or
    coroutine function) runs there. Then *last* ends the turn."""

    def __init__(self, steps, clock: Clock, last=_COMPLETED) -> None:
        super().__init__(
            responses={
                "initialize": {},
                "thread/start": THREAD_START_RESULT,
                "turn/start": TURN_START_RESULT,
                "turn/interrupt": {},
            },
            notifications=[],
        )
        self.steps = list(steps)
        self.clock = clock
        self.last = last
        self.last_message_at = None

    async def next_notification(self, timeout=None):
        await asyncio.sleep(0)
        while self.steps:
            step = self.steps.pop(0)
            if asyncio.iscoroutinefunction(step):
                await step()
                continue
            if callable(step):
                step()
                continue
            if isinstance(step, (int, float)):
                self.clock.t += step
                raise asyncio.TimeoutError()
            self.last_message_at = self.clock.t
            return step
        self.last_message_at = self.clock.t
        return self.last


async def _codex_turn(monkeypatch, fake, watch, **kwargs):
    _patch_codex_spawn(monkeypatch, fake)
    events: List[Any] = []

    async def _on_event(event):
        events.append(event)

    outcome = await codex_run_turn(
        cli="codex",
        cwd="/workspace",
        env=None,
        prompt="run the long thing",
        model=None,
        resume_thread_id=None,
        yolo=False,
        mcp_command=None,
        on_event=_on_event,
        quiet=watch,
        **kwargs,
    )
    return outcome, events


def _no_turn_was_touched(fake) -> None:
    """FR-8: nothing was interrupted, cancelled or sent again because of a notice."""
    methods = [m for m, _ in fake.sent_requests]
    assert "turn/interrupt" not in methods
    assert "<end_commands>" not in methods
    assert methods.count("turn/start") == 1


@pytest.mark.asyncio
async def test_a_silent_codex_turn_raises_one_fail_notice_after_an_hour_and_keeps_running(
    monkeypatch, stream
):
    """quiet-notice-after-an-hour (Codex), notice-changes-nothing, and the notice clears at the
    turn's end (notice-clears-on-activity-end-stop)."""
    clock = Clock()
    watch = _watch(clock)
    seen: Dict[str, Any] = {}

    def at_59():
        seen["at_59"] = (quiet_turns.notice_of("run-quiet"), stream.of(quiet_turns.QUIET_EVENT))

    def at_60():
        seen["at_60"] = quiet_turns.notice_of("run-quiet")
        seen["running_at_60"] = fake.is_running()
        seen["methods_at_60"] = [m for m, _ in fake.sent_requests]

    # The check runs at the wake after each silent minute, so a callable placed after N minutes
    # reads what that wake decided only once the next wake has run: one more silent second.
    fake = _CodexTimeline(
        [*_minutes(59), 1.0, at_59, 59.0, 1.0, at_60, *_minutes(5)], clock, last=_COMPLETED
    )

    outcome, _events = await _codex_turn(monkeypatch, fake, watch)

    assert seen["at_59"] == (None, [])
    notice = seen["at_60"]
    assert notice is not None and notice["agent"] == "Coder"
    assert notice["build_id"] == "build-q" and notice["task_id"] == "task-q"
    assert notice["quiet_seconds"] >= HOUR
    assert seen["running_at_60"] is True
    assert "turn/interrupt" not in seen["methods_at_60"]

    raised = stream.of(quiet_turns.QUIET_EVENT)
    notices = stream.of(NOTICE_EVENT)
    assert len(raised) == 1
    assert len(notices) == 1
    assert notices[0]["kind"] == "fail"
    assert notices[0]["title"] == "Something stalled or failed"
    assert notices[0]["agent"] == "Coder"
    assert notices[0]["text"] == "Coder's turn has been quiet for 60 minutes"

    # The turn ended as the app-server said, untouched, and the notice went with it.
    assert outcome.status == "completed"
    _no_turn_was_touched(fake)
    cleared = stream.of(quiet_turns.QUIET_CLEARED_EVENT)
    assert [c["reason"] for c in cleared] == ["ended"]
    assert quiet_turns.notice_of("run-quiet") is None


@pytest.mark.asyncio
async def test_codex_command_output_every_ten_minutes_keeps_the_turn_from_being_quiet(
    monkeypatch, stream
):
    """codex-output-restarts-hour: `outputDelta` every 10 minutes for 90 minutes raises nothing,
    and output-not-on-timeline: the deltas add no event; the finished command shows its output."""
    started = {
        "method": "item/started",
        "params": {"item": {"type": "commandExecution", "id": "call_1", "command": "tick"}},
    }
    finished = {
        "method": "item/completed",
        "params": {
            "item": {
                "type": "commandExecution",
                "id": "call_1",
                "aggregatedOutput": "".join(f"tick {n}\n" for n in range(9)),
                "exitCode": 0,
            }
        },
    }
    steps: List[Any] = [started]
    for n in range(9):
        steps += [*_minutes(10), _delta(f"tick {n}\n")]
    steps += [finished, 1.0]

    clock = Clock()
    fake = _CodexTimeline(steps, clock)
    outcome, events = await _codex_turn(monkeypatch, fake, _watch(clock))

    assert outcome.status == "completed"
    assert stream.of(quiet_turns.QUIET_EVENT) == []
    assert stream.of(NOTICE_EVENT) == []

    # The same command with no deltas records exactly the same events.
    clock = Clock()
    quiet_steps = [started, *_minutes(90), finished, 1.0]
    baseline, baseline_events = await _codex_turn(
        monkeypatch, _CodexTimeline(quiet_steps, clock), _watch(clock, run_id="run-baseline")
    )
    assert baseline.status == "completed"
    assert [(e.kind, e.content) for e in events] == [(e.kind, e.content) for e in baseline_events]
    # And the finished command still shows its whole output, once.
    shown = [e for e in events if "tick 8" in f"{e.content} {e.payload}"]
    assert len(shown) == 1
    # Without the deltas the silent 90 minutes did raise the notice (the control).
    assert len(stream.of(quiet_turns.QUIET_EVENT)) == 1


@pytest.mark.asyncio
async def test_a_codex_turn_quiet_for_three_hours_publishes_one_notice_shown_throughout(
    monkeypatch, stream
):
    """one-notice-per-quiet-period."""
    clock = Clock()
    shown: List[bool] = []

    def look():
        shown.append(quiet_turns.notice_of("run-quiet") is not None)

    steps: List[Any] = [*_minutes(60), 1.0]
    for _ in range(120):
        steps += [look, MINUTE]
    fake = _CodexTimeline(steps, clock)

    outcome, _ = await _codex_turn(monkeypatch, fake, _watch(clock))

    assert outcome.status == "completed"
    assert len(shown) == 120 and all(shown)
    assert len(stream.of(quiet_turns.QUIET_EVENT)) == 1
    assert len([n for n in stream.of(NOTICE_EVENT) if n["kind"] == "fail"]) == 1
    _no_turn_was_touched(fake)


@pytest.mark.asyncio
async def test_a_codex_message_clears_the_notice_and_a_new_quiet_hour_raises_a_new_one(
    monkeypatch, stream
):
    """notice-clears-on-activity-end-stop (activity), and a further 60 minutes raise anew."""
    clock = Clock()
    seen: Dict[str, Any] = {}
    message = {
        "method": "item/completed",
        "params": {"item": {"type": "agentMessage", "text": "still here", "phase": "commentary"}},
    }

    def after_message():
        seen["after_message"] = quiet_turns.notice_of("run-quiet")

    def after_second_hour():
        seen["after_second_hour"] = quiet_turns.notice_of("run-quiet")

    fake = _CodexTimeline(
        [*_minutes(61), message, 1.0, after_message, *_minutes(59), 1.0, after_message]
        + [*_minutes(1), 1.0, after_second_hour],
        clock,
    )
    outcome, _ = await _codex_turn(monkeypatch, fake, _watch(clock))

    assert outcome.status == "completed"
    assert seen["after_message"] is None
    assert seen["after_second_hour"] is not None
    assert len(stream.of(quiet_turns.QUIET_EVENT)) == 2
    cleared = stream.of(quiet_turns.QUIET_CLEARED_EVENT)
    assert [c["reason"] for c in cleared] == ["activity", "ended"]
    _no_turn_was_touched(fake)


@pytest.mark.asyncio
async def test_stop_clears_the_codex_notice_and_raises_no_other(monkeypatch, stream):
    """notice-clears-on-activity-end-stop (Stop)."""
    clock = Clock()
    stop = {"pressed": False}
    seen: Dict[str, Any] = {}

    def press_stop():
        seen["before_stop"] = quiet_turns.notice_of("run-quiet")
        stop["pressed"] = True

    def after_stop():
        seen["after_stop"] = quiet_turns.notice_of("run-quiet")
        seen["cleared_before_end"] = [
            c["reason"] for c in stream.of(quiet_turns.QUIET_CLEARED_EVENT)
        ]

    fake = _CodexTimeline(
        [*_minutes(61), press_stop, 1.0, after_stop, *_minutes(90)], clock, last=_INTERRUPTED
    )
    outcome, _ = await _codex_turn(
        monkeypatch, fake, _watch(clock), should_interrupt=lambda: stop["pressed"]
    )

    assert seen["before_stop"] is not None
    assert seen["after_stop"] is None
    assert seen["cleared_before_end"] == ["stopped"]
    assert outcome.status == "interrupted"
    assert len(stream.of(quiet_turns.QUIET_EVENT)) == 1
    assert [c["reason"] for c in stream.of(quiet_turns.QUIET_CLEARED_EVENT)] == ["stopped"]


@pytest.mark.asyncio
async def test_a_codex_approval_awaited_inline_is_not_quiet_and_the_hour_counts_from_its_end(
    monkeypatch, stream
):
    """operator-wait-not-quiet, Codex inline approval (`codex_appserver.run_turn` awaits
    `request_approval` in its loop): 70 minutes on the card raise nothing; the hour then counts
    from the answer, so the notice comes 60 quiet minutes later."""
    clock = Clock()
    seen: Dict[str, Any] = {}

    async def _card(method, subject):
        # What `_await_operator_permission` brackets the card with, around 70 minutes of waiting.
        run_waits.begin("run-quiet", "perm-1", 1e12)
        clock.t += 70 * MINUTE
        seen["during"] = quiet_turns.notice_of("run-quiet")
        run_waits.end("run-quiet", "perm-1")
        return True

    def at(label):
        def _look():
            seen[label] = quiet_turns.notice_of("run-quiet")

        return _look

    approval = {"id": 7, "method": "item/commandExecution/requestApproval", "params": {}}
    fake = _CodexTimeline(
        # A look reads what the wake after the silence before it decided: 1 s, 59 min 1 s and
        # 60 min after the card was answered.
        [approval, 1.0, at("right_after"), HOUR - 60.0, at("at_59"), 59.0, at("at_60")],
        clock,
    )
    outcome, _ = await _codex_turn(
        monkeypatch, fake, _watch(clock), posture="operator", request_approval=_card
    )

    assert outcome.status == "completed"
    assert fake.sent_responses == [(7, {"decision": "accept"})]
    assert seen["during"] is None
    assert seen["right_after"] is None
    assert seen["at_59"] is None
    assert seen["at_60"] is not None
    assert len(stream.of(quiet_turns.QUIET_EVENT)) == 1


@pytest.mark.asyncio
async def test_a_codex_turn_with_an_open_blocking_question_is_not_quiet(app, monkeypatch, stream):
    """operator-wait-not-quiet, Codex blocking question: asked and answered through the real
    routes, which begin and end the run's wait."""
    from .test_a_late_answer_is_delivered import answer
    from .test_a_task_waits_while_its_run_waits import AUTH, make_agent, make_run, one

    run_id = "run-asks-quietly"
    await make_agent("asker")
    headers = await make_run(run_id, agent="asker")
    clock = Clock()
    asked: Dict[str, str] = {}
    seen: Dict[str, Any] = {}

    async def ask():
        response = await app.post(
            "/api/v1/agent-actions/questions", headers=headers, json=one(blocking=True)
        )
        assert response.status_code == 201, response.text
        asked["id"] = response.json()["id"]

    async def answer_it():
        seen["during"] = quiet_turns.notice_of(run_id)
        await answer(app, AUTH, asked["id"], "blue")

    def at(label):
        def _look():
            seen[label] = quiet_turns.notice_of(run_id)

        return _look

    fake = _CodexTimeline(
        [ask, *_minutes(70), 1.0, answer_it, 1.0, at("right_after"), *_minutes(59), 1.0]
        + [at("at_59"), MINUTE, 1.0, at("at_60")],
        clock,
    )
    outcome, _ = await _codex_turn(monkeypatch, fake, _watch(clock, run_id=run_id, agent="asker"))

    assert outcome.status == "completed"
    assert seen["during"] is None
    assert seen["right_after"] is None
    assert seen["at_59"] is None
    assert seen["at_60"] is not None
    assert len(stream.of(quiet_turns.QUIET_EVENT)) == 1


# --- Copilot -----------------------------------------------------------------------------------


class _CopilotTimeline(_FakeACPSession):
    """`_FakeACPSession` with the clock: ``{"advance": s}`` moves it on with nothing sent and lets
    the prompt's poll loop wake; ``{"call": fn}`` runs *fn* there. Every entry the harness sends
    stamps `last_message_at`."""

    def __init__(self, script, clock: Clock) -> None:
        super().__init__(script)
        self.clock = clock
        self.last_message_at = None

    async def request(self, method, params, *, timeout=30.0):
        self.sent_requests.append((method, params))
        while self._script:
            entry = self._script.pop(0)
            if "advance" in entry:
                self.clock.t += entry["advance"]
                await asyncio.sleep(copilot_acp.POLL_SECONDS * 3)
                continue
            if "call" in entry:
                result = entry["call"]()
                if asyncio.iscoroutine(result):
                    await result
                continue
            self.last_message_at = self.clock.t
            if "response" in entry:
                return entry["response"]
            if "notification" in entry:
                await self._on_notification(entry["notification"], entry.get("params", {}))
                continue
            if "server_request" in entry:
                req = entry["server_request"]
                result = await self._on_server_request(req["method"], req["params"])
                self.sent_responses.append((req.get("id"), result))
                continue
            raise AssertionError(f"unrecognised script entry: {entry!r}")
        raise AssertionError(f"script exhausted before a response to {method!r}")


def _advance(minutes: int) -> List[Dict[str, Any]]:
    return [{"advance": MINUTE}] * minutes


async def _copilot_turn(monkeypatch, fake, watch, **overrides):
    monkeypatch.setattr(copilot_acp, "POLL_SECONDS", 0.002)
    _patch_copilot_spawn(monkeypatch, fake)

    async def _drop(_item):
        pass

    kwargs = {
        "cwd": WORK,
        "env": {"AW_RUN_ID": watch.run_id},
        "prompt": "Run the long thing.",
        "model": None,
        "resume_session_id": None,
        "agent": AGENT_NAME,
        "per_turn_context": "## Workspace\n- root: C:\\work",
        "tool_surface_context": "## Tools\n- agentweave-list_tasks",
        "stable_context": None,
        "control_overrides": None,
        "told_access_path": "mcp",
        "permission_mode": "acceptEdits",
        "workspace": WORK,
        "restrict_spec_writes": False,
        "extra_flags": None,
        "on_event": _drop,
        "on_session": _drop,
        "quiet": watch,
    }
    kwargs.update(overrides)
    return await copilot_run_turn(**kwargs)


def _copilot_untouched(fake) -> None:
    """FR-8 for Copilot: no `session/cancel`, and the prompt was sent once."""
    assert [m for m, _ in fake.sent_notifications if m == "session/cancel"] == []
    assert [m for m, _ in fake.sent_requests].count("session/prompt") == 1


@pytest.mark.asyncio
async def test_a_silent_copilot_turn_raises_one_fail_notice_after_an_hour_and_keeps_running(
    monkeypatch, stream
):
    """quiet-notice-after-an-hour (Copilot), notice-changes-nothing."""
    clock = Clock()
    seen: Dict[str, Any] = {}

    def look(label):
        def _look():
            seen[label] = (quiet_turns.notice_of("run-copilot"), fake.is_running())

        return _look

    fake = _CopilotTimeline(
        _new_with()
        + _advance(59)
        + [{"call": look("at_59")}]
        + _advance(1)
        + [{"call": look("at_60")}]
        + _advance(30)
        + [_END_TURN],
        clock,
    )
    outcome = await _copilot_turn(monkeypatch, fake, _watch(clock, run_id="run-copilot"))

    assert seen["at_59"] == (None, True)
    notice, running = seen["at_60"]
    assert running is True
    assert notice is not None and notice["agent"] == "Coder"
    assert outcome.status == "completed", outcome.error
    _copilot_untouched(fake)
    notices = stream.of(NOTICE_EVENT)
    assert [(n["kind"], n["agent"]) for n in notices] == [("fail", "Coder")]
    assert len(stream.of(quiet_turns.QUIET_EVENT)) == 1
    assert [c["reason"] for c in stream.of(quiet_turns.QUIET_CLEARED_EVENT)] == ["ended"]
    assert quiet_turns.notice_of("run-copilot") is None


@pytest.mark.asyncio
async def test_a_copilot_update_clears_the_notice(monkeypatch, stream):
    """notice-clears-on-activity-end-stop (activity), Copilot: any ACP message counts."""
    clock = Clock()
    seen: Dict[str, Any] = {}
    update = {
        "notification": "session/update",
        "params": {
            "sessionId": SESSION_ID,
            "update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "x"},
        },
    }
    fake = _CopilotTimeline(
        _new_with()
        + _advance(61)
        + [update]
        + _advance(1)
        + [{"call": lambda: seen.update(after=quiet_turns.notice_of("run-copilot"))}]
        + [_END_TURN],
        clock,
    )
    outcome = await _copilot_turn(monkeypatch, fake, _watch(clock, run_id="run-copilot"))

    assert outcome.status == "completed", outcome.error
    assert seen["after"] is None
    assert [c["reason"] for c in stream.of(quiet_turns.QUIET_CLEARED_EVENT)] == ["activity"]


@pytest.mark.asyncio
async def test_a_copilot_turn_with_an_open_permission_card_is_not_quiet(monkeypatch, stream):
    """operator-wait-not-quiet, Copilot permission card: the prompt's poll loop keeps looking
    while the card is open, and the run's wait holds the hour; it counts from the answer."""
    clock = Clock()
    seen: Dict[str, Any] = {}

    async def _card(method, subject):
        run_waits.begin("run-copilot", "perm-c", 1e12)
        for _ in range(70):
            clock.t += MINUTE
            await asyncio.sleep(copilot_acp.POLL_SECONDS * 3)
        seen["during"] = quiet_turns.notice_of("run-copilot")
        run_waits.end("run-copilot", "perm-c")
        return True

    def look(label):
        return {"call": lambda: seen.update({label: quiet_turns.notice_of("run-copilot")})}

    ask = {
        "server_request": {
            "id": 9,
            "method": "session/request_permission",
            "params": {
                "sessionId": SESSION_ID,
                "toolCall": {
                    "toolCallId": "call_shell",
                    "title": "Run a shell command",
                    "kind": "execute",
                    "status": "pending",
                    "rawInput": {"command": "rm -rf build"},
                },
                "options": _OPTIONS,
            },
        }
    }
    fake = _CopilotTimeline(
        _new_with()
        + [ask, look("right_after")]
        + _advance(59)
        + [look("at_59")]
        + _advance(1)
        + [look("at_60"), _END_TURN],
        clock,
    )
    outcome = await _copilot_turn(
        monkeypatch,
        fake,
        _watch(clock, run_id="run-copilot"),
        permission_mode="manual",
        request_approval=_card,
    )

    assert outcome.status == "completed", outcome.error
    assert "during" in seen, "the card was never asked"
    assert seen["during"] is None
    assert seen["right_after"] is None
    assert seen["at_59"] is None
    assert seen["at_60"] is not None
    assert len(stream.of(quiet_turns.QUIET_EVENT)) == 1


@pytest.mark.asyncio
async def test_stop_clears_the_copilot_notice(monkeypatch, stream):
    """notice-clears-on-activity-end-stop (Stop), Copilot."""
    clock = Clock()
    stop = {"pressed": False}
    seen: Dict[str, Any] = {}

    def press():
        seen["before"] = quiet_turns.notice_of("run-copilot")
        stop["pressed"] = True

    cancelled = {"response": {"stopReason": "cancelled"}}
    fake = _CopilotTimeline(
        _new_with()
        + _advance(61)
        + [{"call": press}]
        + _advance(1)
        + [{"call": lambda: seen.update(after=quiet_turns.notice_of("run-copilot"))}]
        + [cancelled],
        clock,
    )
    outcome = await _copilot_turn(
        monkeypatch,
        fake,
        _watch(clock, run_id="run-copilot"),
        should_interrupt=lambda: stop["pressed"],
    )

    assert outcome.status == "interrupted"
    assert seen["before"] is not None
    assert seen["after"] is None
    assert [c["reason"] for c in stream.of(quiet_turns.QUIET_CLEARED_EVENT)] == ["stopped"]


# --- Where the notice is read, and how it is wired ---------------------------------------------


@pytest.mark.asyncio
async def test_the_agent_card_and_the_build_read_the_quiet_notice(app, auth_headers):
    """quiet-notice-after-an-hour, notice-clears-on-activity-end-stop: the roster's running run
    and the build read's run carry the notice while it is raised, and lose it when it clears."""
    from hub import build_read
    from hub.db.engine import async_session_factory
    from hub.db.models import Build, Run, Task

    from .test_a_task_waits_while_its_run_waits import make_agent

    await make_agent("quiet-one")
    async with async_session_factory() as db:
        db.add(
            Build(
                id="build-quiet",
                project_id="proj-test",
                document_id="spdoc-quiet",
                driver="flow",
                level="reviewed",
            )
        )
        db.add(Task(id="task-quiet", project_id="proj-test", title="Long", build_id="build-quiet"))
        db.add(
            Run(
                id="run-card",
                project_id="proj-test",
                agent="quiet-one",
                status="running",
                initiator="autonomous",
                turn_depth=0,
                task_id="task-quiet",
            )
        )
        await db.commit()

    clock = Clock()
    published: List[tuple] = []
    watch = quiet_turns.QuietWatch(
        project_id="proj-test",
        run_id="run-card",
        agent="quiet-one",
        task_id="task-quiet",
        build_id="build-quiet",
        publish=lambda p, e, d: published.append((e, d)),
        clock=clock,
    )

    async def card() -> Any:
        response = await app.get("/api/v1/projects/proj-test/agents", headers=auth_headers)
        assert response.status_code == 200, response.text
        agent = next(a for a in response.json() if a["name"] == "quiet-one")
        [running] = agent["running_runs"]
        return running["quiet"]

    async def on_build() -> Any:
        async with async_session_factory() as db:
            build = await db.get(Build, "build-quiet")
            read = await build_read.build_read(db, "proj-test", build, None, None)
        [task] = read["tasks"]
        runs = [r for r in task["runs"] if r["id"] == "run-card"]
        return runs[0]["quiet"] if runs else "run missing from the build"

    try:
        assert await card() is None
        assert await on_build() is None

        clock.t += HOUR
        watch.check()
        on_card = await card()
        assert on_card["agent"] == "quiet-one" and on_card["build_id"] == "build-quiet"
        assert on_card["quiet_seconds"] == int(HOUR)
        assert (await on_build())["run_id"] == "run-card"

        watch.note_activity()
        assert await card() is None
        assert await on_build() is None
        assert [e for e, _ in published] == [
            quiet_turns.QUIET_EVENT,
            quiet_turns.QUIET_CLEARED_EVENT,
        ]
    finally:
        watch.end()


@pytest.mark.asyncio
async def test_the_rpc_executor_gives_the_turn_a_watch_bound_to_its_task_and_build(app):
    """The executor makes the run's watch with its task and build, hands it to the turn, and
    ends it with the run, whatever the turn did with it."""
    from unittest.mock import AsyncMock, patch

    from hub.api.v1 import agent_trigger
    from hub.codex_appserver import TurnOutcome
    from hub.db.engine import async_session_factory
    from hub.db.models import Conversation, Run, Task
    from hub.runner_adapters import get_adapter
    from hub.runner_adapters.codex import CodexAppServerTransport

    async with async_session_factory() as db:
        db.add(Conversation(id="conv-q", project_id="proj-test", agent="q", lifecycle="open"))
        db.add(Task(id="task-w", project_id="proj-test", title="W", build_id="build-w"))
        db.add(
            Run(
                id="run-w",
                project_id="proj-test",
                agent="q",
                conversation_id="conv-q",
                task_id="task-w",
            )
        )
        await db.commit()

    handed: Dict[str, Any] = {}

    async def _turn(**kwargs):
        watch = kwargs["quiet"]
        handed["watch"] = watch
        handed["registered"] = quiet_turns._watches.get("run-w") is watch
        return TurnOutcome(thread_id="thread-w", status="completed")

    with patch.object(codex_appserver, "run_turn", AsyncMock(side_effect=_turn)):
        await agent_trigger._execute_rpc_run(
            get_adapter("codex"),
            CodexAppServerTransport(),
            project_id="proj-test",
            agent="q",
            run_id="run-w",
            conversation_id="conv-q",
            cli="codex",
            prompt="hi",
            work_dir=None,
        )

    watch = handed["watch"]
    assert isinstance(watch, quiet_turns.QuietWatch)
    assert (watch.agent, watch.run_id, watch.task_id, watch.build_id) == (
        "q",
        "run-w",
        "task-w",
        "build-w",
    )
    assert handed["registered"] is True
    assert "run-w" not in quiet_turns._watches


@pytest.mark.asyncio
async def test_a_permission_card_is_an_operator_wait_while_it_is_open(app, monkeypatch):
    """`_await_operator_permission`, shared by Codex and Copilot, holds a `run_waits` wait for
    the card's whole life and ends it however the card ends (FR-6)."""
    from hub.api.v1 import agent_trigger

    monkeypatch.setattr(agent_trigger, "CODEX_OPERATOR_POLL_SECONDS", 0.01)
    looks: List[bool] = []

    async def watch_it():
        # The card is written to the database first, so the wait begins a little after the call.
        for _ in range(24):
            looks.append(run_waits.paused("run-card-wait"))
            await asyncio.sleep(0.05)

    allowed, _ = await asyncio.gather(
        agent_trigger._await_operator_permission(
            project_id="proj-test",
            agent="q",
            run_id="run-card-wait",
            method="item/commandExecution/requestApproval",
            subject={"command": "ls"},
            timeout_seconds=2,
            label="a command",
        ),
        watch_it(),
    )

    assert allowed is False  # nobody answered within its two seconds
    assert any(looks)
    # Once open it stayed open until the card ended: no gap while nobody answered.
    first = looks.index(True)
    assert all(looks[first:]), looks
    assert run_waits.paused("run-card-wait") is False


def test_a_quiet_notice_is_a_fail_notice_naming_the_agent_and_how_long():
    from hub.operator_notices import notice_for

    notice = notice_for(PROJECT, "run_quiet", {"agent": "Coder", "quiet_seconds": 3600})
    assert notice is not None
    assert (notice["kind"], notice["title"], notice["agent"]) == (
        "fail",
        "Something stalled or failed",
        "Coder",
    )
    assert notice["text"] == "Coder's turn has been quiet for 60 minutes"
    assert notice_for(PROJECT, "run_quiet_cleared", {"agent": "Coder"}) is None


def test_a_watch_that_cannot_publish_still_leaves_the_turn_alone():
    """FR-8: a failing publish is logged, never raised into the turn loop."""
    clock = Clock()

    def _broken(*_a):
        raise RuntimeError("no stream")

    watch = quiet_turns.QuietWatch(
        project_id=PROJECT, run_id="run-broken", agent="a", publish=_broken, clock=clock
    )
    clock.t += HOUR
    watch.check()
    assert watch.notice is not None
    watch.note_activity()
    watch.end()
    assert quiet_turns.notice_of("run-broken") is None


def test_raising_and_clearing_move_the_read_memo_on_even_when_publishing_fails():
    """The notice is process memory, read through the memoized roster and build reads: raising
    and clearing it move those reads on themselves, so a lost announcement leaves no stale card."""
    from hub import read_memo

    clock = Clock()

    def _broken(*_a):
        raise RuntimeError("no stream")

    watch = quiet_turns.QuietWatch(
        project_id=PROJECT, run_id="run-memo", agent="a", publish=_broken, clock=clock
    )
    try:
        before = read_memo.generation()
        clock.t += HOUR
        watch.check()
        raised = read_memo.generation()
        assert raised > before
        watch.note_activity()
        assert read_memo.generation() > raised
    finally:
        watch.end()
