from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select

import hub.api.v1.agent_trigger as agent_trigger
from hub.db.engine import async_session_factory
from hub.db.models import Conversation, InboundQueueEntry, Run
from hub.file_mentions import (
    MENTION_NOTICE,
    neutralise_file_mentions,
    restore_file_mentions,
)
from hub.inbound_queue import (
    can_start,
    deliver_entries_with_run,
    format_turn_prompt,
    new_entry,
    queued_entries,
    return_run_entries,
)
from hub.turn_scheduler import schedule_agent

from ._background_runs import await_background_runs


@pytest.mark.asyncio
async def test_operator_and_agent_entries_share_ordered_typed_queue(app):
    async with async_session_factory() as db:
        operator = new_entry(
            project_id="proj-test",
            agent="queue-order-target",
            origin_type="operator",
            content="first",
            hop_depth=0,
        )
        peer = new_entry(
            project_id="proj-test",
            agent="queue-order-target",
            origin_type="agent",
            origin_agent="user",
            content="second",
            hop_depth=1,
        )
        db.add_all([operator, peer])
        await db.commit()
        rows = await queued_entries(db, "proj-test", "queue-order-target")

    assert [row.content for row in rows] == ["first", "second"]
    assert [(row.origin_type, row.origin_agent) for row in rows] == [
        ("operator", None),
        ("agent", "user"),
    ]


@pytest.mark.asyncio
async def test_delivery_and_run_creation_are_one_commit(app):
    async with async_session_factory() as db:
        entries = [
            new_entry(
                project_id="proj-test",
                agent="atomic-target",
                origin_type="operator",
                content=str(i),
                hop_depth=i,
            )
            for i in range(3)
        ]
        db.add_all(entries)
        await db.commit()
        run = Run(
            id="run-atomic",
            project_id="proj-test",
            agent="atomic-target",
            status="running",
            turn_depth=0,
        )
        delivered = await deliver_entries_with_run(
            db,
            project_id="proj-test",
            agent="atomic-target",
            entry_ids=[entry.id for entry in entries[:2]],
            run=run,
        )

    assert [entry.content for entry in delivered] == ["0", "1"]
    async with async_session_factory() as db:
        assert await db.get(Run, "run-atomic") is not None
        waiting = await queued_entries(db, "proj-test", "atomic-target")
        assert [entry.content for entry in waiting] == ["2"]


@pytest.mark.asyncio
async def test_interrupted_run_returns_delivered_entries(app):
    async with async_session_factory() as db:
        entry = new_entry(
            project_id="proj-test",
            agent="retry-target",
            origin_type="operator",
            content="retry",
            hop_depth=0,
        )
        db.add(entry)
        await db.commit()
        run = Run(
            id="run-retry",
            project_id="proj-test",
            agent="retry-target",
            status="running",
            turn_depth=0,
        )
        await deliver_entries_with_run(
            db,
            project_id="proj-test",
            agent="retry-target",
            entry_ids=[entry.id],
            run=run,
        )
        returned = await return_run_entries(db, run.id)
        await db.commit()
        waiting = await queued_entries(db, "proj-test", "retry-target")

    assert returned == [entry.id]
    assert [row.id for row in waiting] == [entry.id]


def test_hop_budget_and_inline_prompt_use_typed_origin():
    deep = new_entry(
        project_id="p",
        agent="a",
        origin_type="agent",
        origin_agent="user",
        content="peer",
        hop_depth=7,
    )
    operator = new_entry(
        project_id="p", agent="a", origin_type="operator", content="reset", hop_depth=0
    )
    assert can_start([deep], 6) is False
    assert can_start([deep, operator], 6) is True
    prompt = format_turn_prompt([deep, operator])
    assert 'Agent "user" (hop 7):\npeer' in prompt
    assert "Operator (hop 0):\nreset" in prompt


def test_scheduled_job_origin_is_typed_and_has_no_origin_agent():
    job = new_entry(
        project_id="p",
        agent="a",
        origin_type="job",
        content="scheduled",
        hop_depth=0,
    )
    assert format_turn_prompt([job]) == (
        "[AgentWeave inbound queue — delivered inline in arrival order]\n\n"
        "Scheduled job (hop 0):\nscheduled"
    )
    with pytest.raises(ValueError, match="origin_agent"):
        new_entry(
            project_id="p",
            agent="a",
            origin_type="job",
            origin_agent="fake",
            content="invalid",
            hop_depth=0,
        )


def test_checkpoint_and_divergence_origins_are_labelled_not_none():
    # F410: origin_agent is forbidden for every origin_type except "agent" (`new_entry`), so a
    # checkpoint or divergence entry is always stored with origin_agent=None -- the same shape
    # production builds it in (`checkpoint_cutover.new_entry(...)`, `checkpoint_trigger.py`,
    # `run_divergence.py`), none of which pass origin_agent.
    checkpoint = new_entry(
        project_id="p",
        agent="a",
        origin_type="checkpoint",
        content="the checkpoint content",
        hop_depth=0,
    )
    divergence = new_entry(
        project_id="p",
        agent="a",
        origin_type="divergence",
        content="the divergence content",
        hop_depth=0,
    )
    assert checkpoint.origin_agent is None
    assert divergence.origin_agent is None

    prompt = format_turn_prompt([checkpoint, divergence])
    assert "None" not in prompt
    assert "Checkpoint (hop 0):\nthe checkpoint content" in prompt
    assert "Divergence (hop 0):\nthe divergence content" in prompt


def test_agent_to_agent_label_unchanged_by_checkpoint_divergence_fix():
    peer = new_entry(
        project_id="p",
        agent="a",
        origin_type="agent",
        origin_agent="user",
        content="peer message",
        hop_depth=1,
    )
    assert format_turn_prompt([peer]) == (
        "[AgentWeave inbound queue — delivered inline in arrival order]\n\n"
        'Agent "user" (hop 1):\npeer message'
    )


@pytest.mark.asyncio
async def test_queue_settings_defaults_update_and_reject_invalid(app, auth_headers):
    defaults = await app.get("/api/v1/projects/proj-test/queue/settings", headers=auth_headers)
    assert defaults.status_code == 200
    assert defaults.json() == {
        "hop_budget": 6,
        "turn_delivery_cap": 10,
        "agent_budget": 8,
        "allow_agent_jobs": False,
    }

    # The project settings route is the one writer, and the queue view reads what it saved.
    updated = await app.put(
        "/api/v1/projects/proj-test/settings",
        json={"hop_budget": 4, "turn_delivery_cap": 2},
        headers=auth_headers,
    )
    assert updated.status_code == 200
    read_back = await app.get("/api/v1/projects/proj-test/queue/settings", headers=auth_headers)
    assert read_back.json() == {
        "hop_budget": 4,
        "turn_delivery_cap": 2,
        "agent_budget": 8,
        "allow_agent_jobs": False,
    }

    invalid = await app.put(
        "/api/v1/projects/proj-test/settings",
        json={"hop_budget": 0, "turn_delivery_cap": "many"},
        headers=auth_headers,
    )
    assert invalid.status_code == 422

    await app.put(
        "/api/v1/projects/proj-test/settings",
        json={"hop_budget": 6, "turn_delivery_cap": 10},
        headers=auth_headers,
    )


@pytest.mark.asyncio
async def test_the_queue_limits_have_one_writer(app, auth_headers):
    """F196: `PATCH /queue/settings` took `hop_budget: 1001`, which `ProjectSettings` (le=1000)
    cannot read, so `GET` and `PUT /settings` both answered 500 and the settings page could neither
    show nor repair it. The route is gone (decided 2026-09-08, R-3), and with it F198's reset of the
    two fields a body omitted."""
    gone = await app.patch(
        "/api/v1/projects/proj-test/queue/settings",
        json={"hop_budget": 1001, "turn_delivery_cap": 10},
        headers=auth_headers,
    )
    assert gone.status_code == 405

    refused = await app.put(
        "/api/v1/projects/proj-test/settings", json={"hop_budget": 1001}, headers=auth_headers
    )
    assert refused.status_code == 422

    settings = await app.get("/api/v1/projects/proj-test/settings", headers=auth_headers)
    assert settings.status_code == 200
    assert settings.json()["hop_budget"] == 6


@pytest.mark.asyncio
async def test_undelivered_entry_can_be_withdrawn(app, auth_headers):
    await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={"data": {"agents": {"withdraw-manual": {"runner": "manual"}}}},
        headers=auth_headers,
    )
    trigger = await app.post(
        "/api/v1/projects/proj-test/agent/trigger",
        json={"agent": "withdraw-manual", "message": "cancel me"},
        headers=auth_headers,
    )
    entry_id = trigger.json()["queue_entry_id"]
    queue_status = await app.get(
        "/api/v1/projects/proj-test/queue/withdraw-manual/status", headers=auth_headers
    )
    assert queue_status.json()["waiting_count"] == 1
    assert "manual" in queue_status.json()["waiting_reason"].lower()

    withdrawn = await app.delete(
        f"/api/v1/projects/proj-test/queue/entries/{entry_id}", headers=auth_headers
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json()["state"] == "withdrawn"
    second = await app.delete(
        f"/api/v1/projects/proj-test/queue/entries/{entry_id}", headers=auth_headers
    )
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_operator_input_does_not_drain_another_conversation(app, auth_headers, bind_runner):
    await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={
            "data": {
                "agents": {
                    "hop-source": {"runner": "claude"},
                    "hop-target": {"runner": "claude"},
                }
            }
        },
        headers=auth_headers,
    )
    await bind_runner("hop-target", cli="claude")
    async with async_session_factory() as db:
        db.add(
            Run(
                id="run-hop-source",
                project_id="proj-test",
                agent="hop-source",
                status="running",
                turn_depth=6,
            )
        )
        await db.commit()

    with patch("hub.api.v1.agent_trigger.PtySession.spawn") as spawn:
        peer = await app.post(
            "/api/v1/projects/proj-test/messages",
            json={
                "from": "hop-source",
                "to": "hop-target",
                "content": "deep peer work",
                "run_id": "run-hop-source",
            },
            headers=auth_headers,
        )
        assert peer.status_code == 201
        spawn.assert_not_called()

    queued = await app.get(
        "/api/v1/projects/proj-test/queue/hop-target?state=queued", headers=auth_headers
    )
    assert [(row["content"], row["hop_depth"]) for row in queued.json()] == [("deep peer work", 7)]
    queue_status = await app.get(
        "/api/v1/projects/proj-test/queue/hop-target/status", headers=auth_headers
    )
    assert queue_status.json()["waiting_reason"] == "hop budget exhausted"

    fake_session = MagicMock()
    fake_session.pid = 6001
    fake_session.read.side_effect = [
        '{"type":"result","subtype":"success","is_error":false,"session_id":"hop-session"}\n',
        "",
    ]
    fake_session.wait.return_value = 0
    with patch(  # noqa: SIM117
        "hub.api.v1.agent_trigger.PtySession.spawn", MagicMock(return_value=fake_session)
    ):
        with patch("hub.runner_adapters.base.shutil.which", return_value="/usr/bin/claude"):
            reset = await app.post(
                "/api/v1/projects/proj-test/agent/trigger",
                json={"agent": "hop-target", "message": "operator reset"},
                headers=auth_headers,
            )
            assert reset.status_code == 200
            assert reset.json()["status"] == "running"
            tasks = list(agent_trigger._background_runs)
            for task in tasks:
                await task

    async with async_session_factory() as db:
        run = await db.get(Run, reset.json()["run_id"])
        assert run.turn_depth == 0
        result = await db.execute(
            select(InboundQueueEntry).where(InboundQueueEntry.agent == "hop-target")
        )
        entries = list(result.scalars().all())
    assert [entry.state for entry in entries] == ["queued", "delivered"]
    assert entries[0].conversation_id != entries[1].conversation_id


@pytest.mark.asyncio
async def test_delivery_cap_defers_entries_to_following_turns(app, auth_headers, bind_runner):
    await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={"data": {"agents": {"cap-target": {"runner": "claude"}}}},
        headers=auth_headers,
    )
    await bind_runner("cap-target", cli="claude")
    from hub.db.models import Project

    async with async_session_factory() as db:
        project = await db.get(Project, "proj-test")
        project.turn_delivery_cap = 2
        conversation = Conversation(
            id="conv-cap-target",
            project_id="proj-test",
            agent="cap-target",
            lifecycle="open",
        )
        db.add_all(
            [conversation]
            + [
                new_entry(
                    project_id="proj-test",
                    agent="cap-target",
                    origin_type="operator",
                    content=f"item {index}",
                    hop_depth=0,
                    session_mode="new",
                    conversation_id=conversation.id,
                )
                for index in range(3)
            ]
        )
        await db.commit()

    def completed_session(pid, session_id):
        session = MagicMock()
        session.pid = pid
        session.read.side_effect = [
            '{"type":"result","subtype":"success","is_error":false,'
            f'"session_id":"{session_id}"}}\n',
            "",
        ]
        session.wait.return_value = 0
        return session

    spawn = MagicMock(
        side_effect=[completed_session(7001, "cap-1"), completed_session(7002, "cap-2")]
    )
    with patch("hub.api.v1.agent_trigger.PtySession.spawn", spawn):  # noqa: SIM117
        with patch("hub.runner_adapters.base.shutil.which", return_value="/usr/bin/claude"):
            result = await schedule_agent("proj-test", "cap-target")
            assert result.response is not None
            await await_background_runs()

    async with async_session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(InboundQueueEntry)
                    .where(InboundQueueEntry.agent == "cap-target")
                    .order_by(InboundQueueEntry.sequence)
                )
            )
            .scalars()
            .all()
        )
        project = await db.get(Project, "proj-test")
        project.turn_delivery_cap = 10
        await db.commit()

    run_ids = [entry.delivered_in_run_id for entry in rows]
    assert run_ids[0] == run_ids[1]
    assert run_ids[2] != run_ids[1]
    assert spawn.call_count == 2


@pytest.mark.asyncio
async def test_queue_status_probes_the_bound_runner_not_the_agent_name(
    app, auth_headers, bind_runner
):
    """The reported reason must come from the runner the agent is bound to.

    Probing without the Runner overlay falls through to `LEGACY_RUNNER_CLI["native"] is
    None`, whose fallback is the agent's own name — so an agent called
    `codex-spec` bound to the `codex` runner was reported as
    "Runner CLI 'codex-spec' was not found in PATH". It was launchable. The
    false reason masked the real one, which at the time was that its project
    had no git repository for an isolated worktree — no longer a blocker, but
    the masking is the defect this test pins.
    """
    # The agent row must exist before a runner can be bound to it.
    await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={"data": {"agents": {"codex-spec": {}}}},
        headers=auth_headers,
    )
    await bind_runner("codex-spec", cli="codex")

    await app.post(
        "/api/v1/projects/proj-test/agent/trigger",
        json={"agent": "codex-spec", "message": "hello"},
        headers=auth_headers,
    )

    status = await app.get(
        "/api/v1/projects/proj-test/queue/codex-spec/status", headers=auth_headers
    )

    assert status.status_code == 200
    assert "codex-spec' was not found" not in (status.json().get("waiting_reason") or "")


@pytest.mark.asyncio
async def test_queue_status_does_not_report_a_missing_repository_as_a_blocker(
    app, auth_headers, bind_runner
):
    """A project with no git repository stops nothing, so nothing may say it does.

    This reason existed while a writing agent was refused in a non-repository
    project. It runs in the project directory now, so naming the repository
    would describe a state that blocks no turn — and send the operator to fix
    something that is not broken.

    The entry is queued directly rather than through the trigger, because the
    suite stubs worktree provisioning away: a triggered turn starts, and then
    there is nothing waiting to explain.
    """
    await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={"data": {"agents": {"needs-a-repo": {}}}},
        headers=auth_headers,
    )
    await bind_runner("needs-a-repo", cli="claude")

    async with async_session_factory() as session:
        session.add(
            InboundQueueEntry(
                id="entry-needs-a-repo",
                project_id="proj-test",
                agent="needs-a-repo",
                origin_type="operator",
                content="hello",
                hop_depth=0,
                state="queued",
            )
        )
        await session.commit()

    status = await app.get(
        "/api/v1/projects/proj-test/queue/needs-a-repo/status", headers=auth_headers
    )

    assert status.status_code == 200
    # The project root under the autouse workspace fixture is a bare tmp_path, not a repo.
    reason = status.json()["waiting_reason"] or ""
    assert "git" not in reason.lower(), reason
    assert "repository" not in reason.lower(), reason


# ---------------------------------------------------------------------------
# `a-spent-allowance-holds-the-queue` 4.1 and 4.3 — the status route names the hold (design D9).
# ---------------------------------------------------------------------------


async def _status_reason(app, auth_headers, agent):
    response = await app.get(
        f"/api/v1/projects/proj-test/queue/{agent}/status", headers=auth_headers
    )
    assert response.status_code == 200
    return response.json()["waiting_reason"]


@pytest.mark.asyncio
async def test_queue_status_names_the_hold_for_input_queued_during_it(app, auth_headers):
    """An entry with no `waiting_reason` of its own reads the hold sentence, derived live."""
    from hub.provider_allowance import hold_sentence

    from .test_a_held_agent_is_busy import _hold, _queue, _the_hold

    await _hold("status-held")
    await _queue("status-held", "conv-status-held")

    reason = await _status_reason(app, auth_headers, "status-held")

    assert reason == hold_sentence("status-held", await _the_hold("status-held"))
    assert "five-hour usage limit" in reason


@pytest.mark.asyncio
async def test_queue_status_does_not_name_the_hold_when_an_operator_message_will_probe(
    app, auth_headers
):
    """Operator input newer than the refusal is tried once, so the next turn does not wait (D4)."""
    from .test_a_held_agent_is_busy import _hold, _queue

    await _hold("status-probe")
    await _queue("status-probe", "conv-status-probe")
    # On a conversation of its own, behind the autonomous head: the probe is keyed on the whole queue.
    await _queue("status-probe", "conv-status-probe-operator", origin_type="operator")

    reason = await _status_reason(app, auth_headers, "status-probe")

    assert "usage limit" not in (reason or ""), reason


@pytest.mark.asyncio
async def test_queue_status_names_no_hold_once_it_has_ended(app, auth_headers, monkeypatch):
    """The input the refusal returned is still queued, but the reset has passed (4.3, Round 2).

    Probing is stubbed runnable so that nothing above the stored-reason fallback answers first:
    a hold sentence stored on the entry would then be what the route reports.
    """
    import hub.api.v1.inbound_queue as queue_api
    from hub.provider_allowance import AllowanceRefusal

    from .test_a_held_agent_is_busy import _end_every_hold, _hold

    agent = "status-ended"
    await _hold(agent)
    async with async_session_factory() as db:
        db.add(Conversation(id="conv-status-ended", project_id="proj-test", agent=agent))
        db.add(Run(id="run-status-ended", project_id="proj-test", agent=agent, status="failed"))
        entry = new_entry(
            project_id="proj-test",
            agent=agent,
            origin_type="operator",
            content="do the thing",
            hop_depth=0,
            conversation_id="conv-status-ended",
        )
        entry.state = "delivered"
        entry.delivered_in_run_id = "run-status-ended"
        db.add(entry)
        await db.commit()
        refusal = AllowanceRefusal(resets_at=datetime.now(timezone.utc) + timedelta(hours=1))
        assert await return_run_entries(db, "run-status-ended", refusal=refusal) == [entry.id]
        await db.commit()
    monkeypatch.setattr(queue_api, "probe_agent", lambda _agent, _config: {"runnable": True})
    _end_every_hold(monkeypatch)

    reason = await _status_reason(app, auth_headers, agent)

    assert reason is None


# --- an-at-mention-an-agent-wrote-reads-no-file (F409), tasks 1.1 to 1.5 ---


def _raw_entry(origin_type: str, content: str) -> InboundQueueEntry:
    # Built directly, so the unknown-origin row bypasses `new_entry`'s closed set.
    return InboundQueueEntry(
        id="e1",
        project_id="p",
        agent="a",
        origin_type=origin_type,
        origin_agent="peer" if origin_type == "agent" else None,
        content=content,
        hop_depth=0,
    )


@pytest.mark.parametrize("origin", ["agent", "job", "checkpoint", "divergence", "some-new-origin"])
def test_non_operator_content_reaches_the_prompt_with_its_at_signs_escaped(origin):
    prompt = format_turn_prompt([_raw_entry(origin, "see @/etc/passwd and a@b.com")])
    assert r"see \@/etc/passwd and a\@b.com" in prompt
    assert "see @/etc" not in prompt


def test_operator_content_reaches_the_prompt_byte_identical():
    prompt = format_turn_prompt([_raw_entry("operator", "see @/etc/passwd and a@b.com")])
    assert prompt.endswith("Operator (hop 0):\nsee @/etc/passwd and a@b.com")
    assert MENTION_NOTICE not in prompt


def test_a_mixed_turn_escapes_only_the_agent_block_and_says_so_once():
    prompt = format_turn_prompt(
        [_raw_entry("operator", "@src/app.py"), _raw_entry("agent", "@../x")]
    )
    assert "Operator (hop 0):\n@src/app.py" in prompt
    assert "(hop 0):\n\\@../x" in prompt
    assert prompt.count(MENTION_NOTICE) == 1
    lines = prompt.split("\n\n")
    assert lines[1] == MENTION_NOTICE


@pytest.mark.parametrize(
    "echo",
    [
        "Question: does \\@x exist\n\nAnswer: yes",  # (a) question with an at-sign
        "Question: pick\n\nAnswer: Use \\@/x",  # (b) chosen option
    ],
)
def test_the_question_echo_carries_the_notice(echo):
    assert MENTION_NOTICE in format_turn_prompt([_raw_entry("operator", echo)])


def test_an_echo_with_no_at_sign_is_byte_identical():
    prompt = format_turn_prompt([_raw_entry("operator", "Question: q\n\nAnswer: a")])
    assert prompt.endswith("Operator (hop 0):\nQuestion: q\n\nAnswer: a")
    assert MENTION_NOTICE not in prompt


def test_the_notice_has_no_at_sign_and_is_absent_without_an_escape():
    assert "@" not in MENTION_NOTICE
    assert MENTION_NOTICE not in format_turn_prompt([_raw_entry("agent", "plain")])


def test_escaping_does_not_collapse_an_existing_escape():
    text = "a\\@b \ufeff@c \u3000@d \n@e"
    out = neutralise_file_mentions(text)
    assert out.startswith("a\\\\@b")
    for i, ch in enumerate(out):
        if ch == "@":
            assert out[i - 1] == "\\"
    assert restore_file_mentions(out) == text
    prompt = format_turn_prompt([_raw_entry("agent", text)])
    assert out in prompt


@pytest.mark.asyncio
async def test_an_unretryable_failure_is_withdrawn_without_turn_limit_wording(app):
    """F782 is moot (`a-long-command-does-not-kill-a-codex-or-copilot-turn` FR-2): a turn has no
    time limit, so an entry withdrawn after one unretryable attempt names its failure and never a
    Hub turn limit, nor advice to run long commands in the background or split the work."""
    from hub.copilot_acp import TurnOutcome

    outcome = TurnOutcome(
        session_id="sess-cut",
        status="failed",
        error="Copilot refused the turn: the plan's quota is spent.",
        retryable=False,
        error_kind="quota",
    )
    async with async_session_factory() as db:
        entry = new_entry(
            project_id="proj-test",
            agent="cut-target",
            origin_type="operator",
            content="run the 700 s command and wait for it",
            hop_depth=0,
        )
        db.add(entry)
        await db.commit()
        run = Run(
            id="run-cut", project_id="proj-test", agent="cut-target", status="failed", turn_depth=0
        )
        await deliver_entries_with_run(
            db, project_id="proj-test", agent="cut-target", entry_ids=[entry.id], run=run
        )
        # As `_execute_run` passes it for a failed turn.
        returned = await return_run_entries(
            db,
            run.id,
            retryable=getattr(outcome, "retryable", None),
            failure_kind=getattr(outcome, "error_kind", None),
        )
        await db.commit()

    assert returned == []
    async with async_session_factory() as db:
        result = await db.execute(
            select(InboundQueueEntry).where(InboundQueueEntry.agent == "cut-target")
        )
        row = result.scalar_one()
    assert row.state == "withdrawn"
    assert row.delivery_attempts == 1
    assert "`quota`" in row.abandoned_reason
    for leftover in ("turn limit", " s ", "background", "split"):
        assert leftover not in row.abandoned_reason, row.abandoned_reason


def test_no_failure_kind_names_a_turn_limit():
    from hub import codex_appserver, copilot_acp, inbound_queue

    assert "turn_timeout" not in copilot_acp.UNRETRYABLE_ERROR_KINDS
    for module in (codex_appserver, copilot_acp, inbound_queue):
        assert not hasattr(module, "TURN_TIMEOUT_ERROR_KIND")
        assert not hasattr(module, "DEFAULT_TURN_TIMEOUT_SECONDS")
    assert "turn limit" not in inbound_queue.unretryable_reason("turn_timeout")


_SIGNED_OUT = "Not logged in · Please run /login"


def test_a_signed_out_claude_is_one_plain_non_retryable_failure():
    """AW-126: Claude's own signed-out output (an assistant line, then an error result) is
    classified as an authentication failure, the duplicate text is dropped and the operator reads
    one plain sentence naming the CLI and what to do."""
    import json

    from hub.runner_parsing import CLAUDE_SIGNED_OUT_MESSAGE, parse_claude_line

    assistant = parse_claude_line(
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": _SIGNED_OUT}]},
                "error": "authentication_failed",
            }
        )
    )
    result = parse_claude_line(
        json.dumps(
            {"type": "result", "subtype": "success", "is_error": True, "result": _SIGNED_OUT}
        )
    )
    assert assistant.auth_failure and result.auth_failure
    assert assistant.events == []
    assert len(result.events) == 1
    assert result.events[0].payload["message"] == CLAUDE_SIGNED_OUT_MESSAGE
    assert "`claude`" in CLAUDE_SIGNED_OUT_MESSAGE and "sign in" in CLAUDE_SIGNED_OUT_MESSAGE
    # A reply that merely mentions it is not the CLI refusing the turn.
    said = parse_claude_line(
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "The user was not logged in."}]},
            }
        )
    )
    assert not said.auth_failure and len(said.events) == 1


@pytest.mark.asyncio
async def test_a_signed_out_claude_entry_is_withdrawn_after_one_attempt(app):
    from hub.inbound_queue import CLAUDE_NOT_SIGNED_IN_KIND
    from hub.runner_parsing import CLAUDE_SIGNED_OUT_MESSAGE

    async with async_session_factory() as db:
        entry = new_entry(
            project_id="proj-test",
            agent="signed-out",
            origin_type="operator",
            content="hello",
            hop_depth=0,
        )
        db.add(entry)
        await db.commit()
        run = Run(
            id="run-so", project_id="proj-test", agent="signed-out", status="failed", turn_depth=0
        )
        await deliver_entries_with_run(
            db, project_id="proj-test", agent="signed-out", entry_ids=[entry.id], run=run
        )
        returned = await return_run_entries(
            db, run.id, retryable=False, failure_kind=CLAUDE_NOT_SIGNED_IN_KIND
        )
        await db.commit()
    assert returned == []
    async with async_session_factory() as db:
        row = (
            await db.execute(
                select(InboundQueueEntry).where(InboundQueueEntry.agent == "signed-out")
            )
        ).scalar_one()
    assert row.state == "withdrawn" and row.delivery_attempts == 1
    assert row.abandoned_reason == CLAUDE_SIGNED_OUT_MESSAGE
