"""Model-generated titles are an opt-in upgrade over truncation, and never more than that.

The spawn is faked throughout — these tests are about when it happens, what it may overwrite,
and what happens when it doesn't work. That a real `claude`/`codex` invocation prints a usable
title is a live check (tasks 11.9), not something a mock can establish.
"""

import json

import pytest

import hub.conversation_titles as conversation_titles
from hub import manager
from hub.conversation_titles import build_title_command, title_from_output
from hub.conversations import get_conversation_by_id
from hub.db.engine import async_session_factory
from hub.runner_adapters import get_adapter
from hub.worker import _Spawn

# ---------------------------------------------------------------------------
# The pure pieces
# ---------------------------------------------------------------------------


def test_claude_command_is_a_one_shot_prompt() -> None:
    cmd = build_title_command(cli="claude", model="claude-opus-5", prompt="P")
    # `--tools ""`: the excerpt is untrusted text, run in the project's directory (F195).
    # `--strict-mcp-config`: no account connector tools either (F447).
    assert cmd == [
        "claude",
        "--tools",
        "",
        "--strict-mcp-config",
        "--output-format",
        "json",
        "--model",
        "claude-opus-5",
        "-p",
    ]
    assert cmd.stdin == "P"  # on stdin, so no command-line cap applies (F682)
    # One JSON envelope, so the call's usage is counted (F240); none of an agent turn's
    # apparatus: no streaming JSON, no MCP server, no permission mode.
    assert "stream-json" not in cmd
    assert "--mcp-config" not in cmd
    assert "--permission-mode" not in cmd


def test_codex_command_is_a_one_shot_prompt() -> None:
    cmd = build_title_command(cli="codex", model=None, prompt="P")
    assert cmd == [
        "codex",
        "exec",
        "--skip-git-repo-check",
        "--json",
        "--sandbox",
        "read-only",
        "-",
    ]
    assert cmd.stdin == "P"  # on stdin, so no command-line cap applies (GitHub #54)


def test_an_unsupported_cli_builds_nothing() -> None:
    """Refused rather than guessed, the same line `runner_commands.build_command` holds."""
    assert build_title_command(cli="kimi", model=None, prompt="P") is None


def test_the_last_line_is_the_title() -> None:
    """Codex prints progress ahead of its answer; Claude prints only the answer."""
    assert title_from_output("thinking...\nreading files\nFix the checkout flake") == (
        "Fix the checkout flake"
    )


def test_quotes_and_a_trailing_period_are_stripped() -> None:
    assert title_from_output('"Fix the checkout flake."') == "Fix the checkout flake"


def test_empty_output_yields_no_title() -> None:
    assert title_from_output("") == ""
    assert title_from_output("   \n\n  ") == ""


def test_an_over_long_generated_title_is_still_truncated() -> None:
    """The model was asked for 8 words. The stored length is enforced regardless."""
    from hub.db.models import CONVERSATION_TITLE_MAX_LENGTH

    generated = " ".join(["word"] * 200)
    assert len(title_from_output(generated)) <= CONVERSATION_TITLE_MAX_LENGTH


# ---------------------------------------------------------------------------
# When it runs
# ---------------------------------------------------------------------------


async def _sync_agent(app, auth_headers, agent="offline"):
    sync = await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={"data": {"agents": {agent: {"runner": "manual"}}}},
        headers=auth_headers,
    )
    assert sync.status_code == 200, sync.text


async def _conversation(
    app, auth_headers, bind_runner=None, message="Investigate the flaky checkout test"
):
    """Open a conversation, then bind the runner the titler will use.

    Order matters for speed, not correctness: `trigger_agent_directly` refuses to spawn an
    agent with no bound runner, so triggering first keeps the suite from launching a real
    `claude` that is not installed and waiting on it in teardown.
    """
    created = await app.post(
        "/api/v1/projects/proj-test/agent/trigger",
        json={"agent": "offline", "message": message},
        headers=auth_headers,
    )
    assert created.status_code == 200, created.text
    if bind_runner is not None:
        await bind_runner("offline", cli="claude")
    return created.json()["conversation_id"]


async def _set_mode(mode: str, runner_id=None) -> None:
    async with async_session_factory() as session:
        # The conversation-titles job row since 0123; the project columns are no longer read.
        await manager.set_job(
            session, "proj-test", manager.TITLES, enabled=mode == "generate", runner_id=runner_id
        )
        await session.commit()


async def _title(conversation_id: str):
    async with async_session_factory() as session:
        conversation = await get_conversation_by_id(session, conversation_id)
        return conversation.title, conversation.title_set_by_operator


def _answered(text: str) -> _Spawn:
    """What a Claude title call prints since F240: one JSON envelope carrying the answer."""
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": text,
        "usage": {"input_tokens": 3, "output_tokens": 5},
    }
    return _Spawn("ok", stdout=json.dumps(envelope))


def _fake_spawn(monkeypatch, output: str, calls=None):
    """*output* is the answer the model gives, or None for a crash, non-zero exit or timeout."""

    def _run(cmd, cwd, env=None):
        if calls is not None:
            calls.append(cmd)
        if output is None:
            return _Spawn("nonzero_exit", exit_code=1, error="exit 1: no stderr")
        return _answered(output)

    monkeypatch.setattr(conversation_titles, "_run_titler", _run)


@pytest.mark.asyncio
async def test_generation_is_off_by_default(app, auth_headers, bind_runner, monkeypatch) -> None:
    """A migration must not start spending the operator's tokens."""
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    calls = []
    _fake_spawn(monkeypatch, "Generated title", calls)

    assert (
        await conversation_titles.generate_conversation_title(
            project_id="proj-test", conversation_id=conversation_id
        )
        is None
    )
    assert calls == [], "nothing may be spawned while the setting is off"
    assert (await _title(conversation_id))[0] == "Investigate the flaky checkout test"


@pytest.mark.asyncio
async def test_generation_replaces_the_truncated_title(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    calls = []
    _fake_spawn(monkeypatch, "Checkout flake investigation", calls)

    result = await conversation_titles.generate_conversation_title(
        project_id="proj-test", conversation_id=conversation_id
    )

    assert result == "Checkout flake investigation"
    assert (await _title(conversation_id)) == ("Checkout flake investigation", False)
    assert calls and calls[0][0] == "claude"


@pytest.mark.asyncio
async def test_an_operator_title_is_never_replaced(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    renamed = await app.patch(
        f"/api/v1/projects/proj-test/agent/offline/conversations/{conversation_id}",
        json={"title": "Mine"},
        headers=auth_headers,
    )
    assert renamed.status_code == 200, renamed.text
    await _set_mode("generate")
    calls = []
    _fake_spawn(monkeypatch, "Something the model preferred", calls)

    assert (
        await conversation_titles.generate_conversation_title(
            project_id="proj-test", conversation_id=conversation_id
        )
        is None
    )
    assert calls == [], "an operator's title is not even worth spawning for"
    assert (await _title(conversation_id)) == ("Mine", True)


@pytest.mark.asyncio
async def test_a_failed_spawn_leaves_the_truncated_title(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    _fake_spawn(monkeypatch, None)  # what `_run_titler` returns for a crash, non-zero exit, timeout

    assert (
        await conversation_titles.generate_conversation_title(
            project_id="proj-test", conversation_id=conversation_id
        )
        is None
    )
    assert (await _title(conversation_id))[0] == "Investigate the flaky checkout test"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spawn, reason",
    [
        (_Spawn("nonzero_exit", exit_code=1, error="exited 1: auth expired"), "auth expired"),
        (_Spawn("ok", stdout="not json at all"), "no json envelope"),
    ],
)
async def test_a_failed_firing_says_why_in_the_managers_activity(
    app, auth_headers, bind_runner, monkeypatch, spawn, reason
) -> None:
    """F740: the vault jobs record their reason; a failed title firing said only "failed"."""
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    monkeypatch.setattr(conversation_titles, "_run_titler", lambda cmd, cwd, env=None: spawn)

    await conversation_titles.generate_conversation_title(
        project_id="proj-test", conversation_id=conversation_id
    )

    listed = await app.get(
        "/api/v1/projects/proj-test/manager/activity?job=conversation-titles",
        headers=auth_headers,
    )
    assert listed.status_code == 200, listed.text
    [firing] = listed.json()["firings"]
    assert firing["outcome"] == "failed"
    assert firing["detail"] and reason in firing["detail"].lower(), firing


def test_an_unsupported_cli_is_unreachable_today_and_still_guarded() -> None:
    """`ck_runners_cli` and the runner API both refuse anything but claude/codex, so the
    titler's own check cannot fire from a stored row. It is kept for the day a third CLI is
    wired in, and covered where it can be exercised: the command builder returns nothing."""
    assert get_adapter("kimi") is None
    assert build_title_command(cli="kimi", model=None, prompt="P") is None


@pytest.mark.asyncio
async def test_an_agent_with_no_runner_is_a_no_op(app, auth_headers, monkeypatch) -> None:
    sync = await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={"data": {"agents": {"offline": {"runner": "manual"}}}},
        headers=auth_headers,
    )
    assert sync.status_code == 200
    conversation_id = await _conversation(app, auth_headers)
    await _set_mode("generate")
    calls = []
    _fake_spawn(monkeypatch, "Never used", calls)

    assert (
        await conversation_titles.generate_conversation_title(
            project_id="proj-test", conversation_id=conversation_id
        )
        is None
    )
    assert calls == []


@pytest.mark.asyncio
async def test_a_rename_during_generation_wins(app, auth_headers, bind_runner, monkeypatch) -> None:
    """The model thinks for seconds. The operator can rename inside that window."""
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")

    def _run_and_rename(cmd, cwd, env=None):
        import asyncio

        async def _rename():
            async with async_session_factory() as session:
                conversation = await get_conversation_by_id(session, conversation_id)
                conversation.title = "Mine"
                conversation.title_set_by_operator = True
                await session.commit()

        asyncio.run(_rename())
        return _answered("Something the model preferred")

    monkeypatch.setattr(conversation_titles, "_run_titler", _run_and_rename)

    assert (
        await conversation_titles.generate_conversation_title(
            project_id="proj-test", conversation_id=conversation_id
        )
        is None
    )
    assert (await _title(conversation_id)) == ("Mine", True)


@pytest.mark.asyncio
async def test_titling_writes_no_run_row(app, auth_headers, bind_runner, monkeypatch) -> None:
    """A `Run` under the agent's name would make it look busy: `turn_scheduler.schedule_agent`
    and `trigger_agent_directly` both gate on a running run for that agent."""
    from sqlalchemy import select

    from hub.db.models import Run

    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    _fake_spawn(monkeypatch, "Checkout flake investigation")

    async with async_session_factory() as session:
        before = len((await session.execute(select(Run.id))).scalars().all())

    await conversation_titles.generate_conversation_title(
        project_id="proj-test", conversation_id=conversation_id
    )

    async with async_session_factory() as session:
        after = len((await session.execute(select(Run.id))).scalars().all())
    assert after == before


@pytest.mark.asyncio
async def test_titling_adds_no_timeline_entry(app, auth_headers, bind_runner, monkeypatch) -> None:
    """The exchange with the titler is not part of the conversation it names."""
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    _fake_spawn(monkeypatch, "Checkout flake investigation")

    before = await app.get(
        f"/api/v1/projects/proj-test/agent/offline/chat/{conversation_id}", headers=auth_headers
    )
    await conversation_titles.generate_conversation_title(
        project_id="proj-test", conversation_id=conversation_id
    )
    after = await app.get(
        f"/api/v1/projects/proj-test/agent/offline/chat/{conversation_id}", headers=auth_headers
    )

    assert len(after.json()["entries"]) == len(before.json()["entries"])


@pytest.mark.asyncio
async def test_the_wrapper_swallows_everything(app, auth_headers, monkeypatch) -> None:
    """`maybe_generate_title` runs on a completed run. It must never turn one into a failure."""

    async def _explode(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(conversation_titles, "generate_conversation_title", _explode)
    await conversation_titles.maybe_generate_title(
        project_id="proj-test", conversation_id="conv-anything"
    )
    await conversation_titles.maybe_generate_title(project_id="proj-test", conversation_id=None)


@pytest.mark.asyncio
async def test_the_setting_round_trips_through_the_operator_api(
    app, auth_headers, bind_runner
) -> None:
    await _sync_agent(app, auth_headers)
    # Safe to bind before anything else here: this test never triggers a run.
    await bind_runner("offline", cli="claude")
    runners = await app.get("/api/v1/projects/proj-test/runners", headers=auth_headers)
    runner_id = runners.json()[0]["id"]

    current = await app.get("/api/v1/projects/proj-test/settings", headers=auth_headers)
    assert current.status_code == 200, current.text
    assert current.json()["conversation_title_mode"] == "truncate"

    body = {
        **current.json(),
        "conversation_title_mode": "generate",
        "conversation_title_runner_id": runner_id,
    }
    updated = await app.put("/api/v1/projects/proj-test/settings", json=body, headers=auth_headers)
    assert updated.status_code == 200, updated.text

    reread = await app.get("/api/v1/projects/proj-test/settings", headers=auth_headers)
    assert reread.json()["conversation_title_mode"] == "generate"
    assert reread.json()["conversation_title_runner_id"] == runner_id


@pytest.mark.asyncio
async def test_a_runner_from_another_project_is_rejected(app, auth_headers) -> None:
    current = await app.get("/api/v1/projects/proj-test/settings", headers=auth_headers)
    body = {
        **current.json(),
        "conversation_title_mode": "generate",
        "conversation_title_runner_id": "runner-does-not-exist",
    }
    rejected = await app.put("/api/v1/projects/proj-test/settings", json=body, headers=auth_headers)
    assert rejected.status_code == 400
    assert "Unknown runner" in rejected.json()["detail"]


# ---------------------------------------------------------------------------
# F195: where it runs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_titler_runs_in_the_projects_own_directory(
    app, auth_headers, bind_runner, monkeypatch, tmp_path
) -> None:
    """The spawn inherited the Hub process's directory, so it read whatever `CLAUDE.md` sat above
    the Hub's launch point instead of the project's. `_default_project_workspace` resolves every
    project to this test's `tmp_path`, so that is where the titler has to run."""
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    directories = []

    def _run(cmd, cwd, env=None):
        directories.append(cwd)
        return _answered("Checkout flake investigation")

    monkeypatch.setattr(conversation_titles, "_run_titler", _run)
    await conversation_titles.generate_conversation_title(
        project_id="proj-test", conversation_id=conversation_id
    )

    assert directories == [str(tmp_path)]


@pytest.mark.asyncio
async def test_a_project_with_no_resolvable_directory_is_not_titled(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    import hub.project_workspace as project_workspace

    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    calls = []
    _fake_spawn(monkeypatch, "Should never be written", calls)

    async def _unbound(session, project_id, **kwargs):
        raise project_workspace.ProjectWorkspaceUnavailable(
            "project has no bound working directory",
            code="project_workspace_unbound",
            directory_state="unbound",
        )

    monkeypatch.setattr(project_workspace, "resolve_project_workspace", _unbound)
    result = await conversation_titles.generate_conversation_title(
        project_id="proj-test", conversation_id=conversation_id
    )

    assert result is None
    assert calls == []
    assert (await _title(conversation_id))[0] != "Should never be written"


# ---------------------------------------------------------------------------
# F422: a title is paid for once, not once per turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_second_turn_on_a_titled_conversation_makes_no_model_call(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    """`maybe_generate_title` is what both run-completion paths in `agent_trigger` call after every
    turn. The excerpt is the opening message and the first reply, so it does not move after the
    first turn -- and each later turn used to pay for the same title again."""
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    calls = []
    _fake_spawn(monkeypatch, "Checkout flake investigation", calls)

    for _turn in range(3):
        await conversation_titles.maybe_generate_title(
            project_id="proj-test", conversation_id=conversation_id
        )

    assert len(calls) == 1, "one title, one model call"
    assert (await _title(conversation_id)) == ("Checkout flake investigation", False)


@pytest.mark.asyncio
async def test_a_first_reply_arriving_later_is_worth_one_more_title(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    """A first turn that wrote no text reply is titled from the opening message alone. The reply a
    later turn writes changes the excerpt, and that -- only that -- earns one more call."""
    from hub.output_recording import record_agent_output

    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    prompts = []

    def _run(cmd, cwd, env=None):
        prompts.append(cmd.stdin)  # F682: Claude reads stdin
        return _answered(f"Title {len(prompts)}")

    monkeypatch.setattr(conversation_titles, "_run_titler", _run)

    await conversation_titles.maybe_generate_title(
        project_id="proj-test", conversation_id=conversation_id
    )
    async with async_session_factory() as session:
        await record_agent_output(
            session,
            "proj-test",
            "offline",
            content="The flake is a race in the payment mock.",
            session_id=None,
            conversation_id=conversation_id,
            kind="text",
        )
        await session.commit()
    for _turn in range(2):
        await conversation_titles.maybe_generate_title(
            project_id="proj-test", conversation_id=conversation_id
        )

    assert len(prompts) == 2
    assert "race in the payment mock" not in prompts[0]
    assert "race in the payment mock" in prompts[1]
    assert (await _title(conversation_id))[0] == "Title 2"


@pytest.mark.asyncio
async def test_a_later_runs_text_does_not_become_the_first_reply(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    """`sequence` restarts at 0 on every run, as both run paths in `agent_trigger` stream it. A
    second run whose text lands on a lower sequence than the first run's used to become the
    "first reply", so the excerpt changed and the conversation was titled again."""
    from datetime import timedelta

    from hub.output_recording import record_agent_output

    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    prompts = []

    def _run(cmd, cwd, env=None):
        prompts.append(cmd.stdin)  # F682: Claude reads stdin
        return _answered(f"Title {len(prompts)}")

    monkeypatch.setattr(conversation_titles, "_run_titler", _run)

    async with async_session_factory() as session:
        first = await record_agent_output(
            session,
            "proj-test",
            "offline",
            content="First run: the flake is a race in the payment mock.",
            session_id=None,
            conversation_id=conversation_id,
            kind="text",
            sequence=7,
        )
        await session.commit()
        first_at = first.timestamp
    await conversation_titles.maybe_generate_title(
        project_id="proj-test", conversation_id=conversation_id
    )

    async with async_session_factory() as session:
        second = await record_agent_output(
            session,
            "proj-test",
            "offline",
            content="Second run: I added a retry.",
            session_id=None,
            conversation_id=conversation_id,
            kind="text",
            sequence=0,
        )
        second.timestamp = first_at + timedelta(seconds=30)
        await session.commit()
    await conversation_titles.maybe_generate_title(
        project_id="proj-test", conversation_id=conversation_id
    )

    assert len(prompts) == 1, "the second run's text must not re-title the conversation"
    assert "race in the payment mock" in prompts[0]
    assert (await _title(conversation_id))[0] == "Title 1"


@pytest.mark.asyncio
async def test_a_failed_generation_is_retried_on_the_next_turn(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    """Only a written title is remembered. A crash, non-zero exit or timeout wrote nothing, so the
    next turn tries again rather than leaving the truncated title in place for good."""
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    outputs = iter(["", "Checkout flake investigation"])
    calls = []

    def _run(cmd, cwd, env=None):
        calls.append(cmd)
        return _answered(next(outputs))

    monkeypatch.setattr(conversation_titles, "_run_titler", _run)

    for _turn in range(2):
        await conversation_titles.maybe_generate_title(
            project_id="proj-test", conversation_id=conversation_id
        )

    assert len(calls) == 2
    assert (await _title(conversation_id))[0] == "Checkout flake investigation"


@pytest.mark.asyncio
async def test_another_conversations_title_does_not_count_as_this_ones(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    """The record is matched on the conversation id inside the event's payload. Another
    conversation opened with the same words has the same excerpt digest, and its title must not
    stand in for this one's."""
    from hub.utils import persist_event

    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    async with async_session_factory() as session:
        conversation = await get_conversation_by_id(session, conversation_id)
        digest = conversation_titles.excerpt_digest(
            await conversation_titles._excerpt(session, conversation)
        )
        await persist_event(
            session,
            "proj-test",
            "conversation_titled",
            {
                "conversation_id": "conv-someone-else",
                "agent": "offline",
                "title": "Their title",
                "excerpt_digest": digest,
            },
            agent="offline",
        )
    calls = []
    _fake_spawn(monkeypatch, "Checkout flake investigation", calls)

    await conversation_titles.maybe_generate_title(
        project_id="proj-test", conversation_id=conversation_id
    )

    assert len(calls) == 1
    assert (await _title(conversation_id))[0] == "Checkout flake investigation"


@pytest.mark.asyncio
async def test_a_title_the_model_escaped_is_stored_restored(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    """F409 D7: the prompt was neutralised, so the model may echo a backslash-at; none is stored."""
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers, bind_runner)
    await _set_mode("generate")
    _fake_spawn(monkeypatch, r"Fix \@scope build")

    result = await conversation_titles.generate_conversation_title(
        project_id="proj-test", conversation_id=conversation_id
    )

    assert result == "Fix @scope build"
    assert (await _title(conversation_id)) == ("Fix @scope build", False)


# ---------------------------------------------------------------------------
# Copilot (`a-copilot-agent-runs-over-acp` task 1.14, design D14)
# ---------------------------------------------------------------------------

from pathlib import Path  # noqa: E402

from hub.copilot_probe import CopilotExecutableNotFound  # noqa: E402

_ONESHOT = Path(__file__).parent / "fixtures" / "copilot_acp" / "oneshot_ok.jsonl"
_EXE = "C:/npm/node_modules/@github/copilot/node_modules/@github/copilot-win32-x64/copilot.exe"


def test_the_copilot_title_command_keeps_the_projects_instructions(monkeypatch) -> None:
    monkeypatch.setattr("hub.copilot_probe.resolve_copilot_executable", lambda o: Path(_EXE))
    cmd = build_title_command(cli="copilot", model=None, prompt="P")
    assert cmd[0] == str(Path(_EXE))
    assert "--no-custom-instructions" not in cmd, "the titler runs there for the project memory"
    assert "--excluded-tools=builtin:*,mcp:*,custom:*" in cmd
    assert not any(arg.startswith("--available-tools") for arg in cmd)
    assert cmd is not None, "copilot still has a one-shot title invocation without an adapter"


async def _copilot_conversation(app, auth_headers, bind_runner):
    await _sync_agent(app, auth_headers)
    conversation_id = await _conversation(app, auth_headers)
    await bind_runner("offline", cli="copilot")
    await _set_mode("generate")
    return conversation_id


@pytest.mark.asyncio
async def test_a_copilot_conversation_is_titled_from_the_answer_not_the_json(
    app, auth_headers, bind_runner, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("hub.copilot_probe.resolve_copilot_executable", lambda o: Path(_EXE))
    conversation_id = await _copilot_conversation(app, auth_headers, bind_runner)
    seen = {}

    def _run(cmd, cwd, env=None):
        seen["env"] = env
        return _Spawn("ok", stdout=_ONESHOT.read_text(encoding="utf-8"))

    monkeypatch.setattr(conversation_titles, "_run_titler", _run)
    result = await conversation_titles.generate_conversation_title(
        project_id="proj-test", conversation_id=conversation_id
    )
    assert result == "ok"
    assert seen["env"]["COPILOT_HOME"].endswith("worker")


@pytest.mark.asyncio
async def test_an_unresolvable_copilot_titles_nothing(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    def _missing(override):
        raise CopilotExecutableNotFound("not found")

    monkeypatch.setattr("hub.copilot_probe.resolve_copilot_executable", _missing)
    conversation_id = await _copilot_conversation(app, auth_headers, bind_runner)
    calls = []
    _fake_spawn(monkeypatch, "never", calls)
    result = await conversation_titles.generate_conversation_title(
        project_id="proj-test", conversation_id=conversation_id
    )
    assert result is None
    assert calls == []


@pytest.mark.asyncio
async def test_a_title_is_produced_on_an_opencode_runner(
    app, auth_headers, bind_runner, monkeypatch
) -> None:
    """FR-11: the titler gives OpenCode its worker home (every tool denied) and reads its answer
    from `opencode run --format json`'s events."""
    from hub import opencode_home

    monkeypatch.setattr(opencode_home, "opencode_command", lambda: ["/bin/opencode"])
    monkeypatch.setattr(opencode_home, "copy_sign_ins", lambda home: 0)
    await _sync_agent(app, auth_headers)
    created = await app.post(
        "/api/v1/projects/proj-test/agent/trigger",
        json={"agent": "offline", "message": "Investigate the flaky checkout test"},
        headers=auth_headers,
    )
    assert created.status_code == 200, created.text
    await bind_runner("offline", cli="opencode", model="opencode/big-pickle")
    await _set_mode("generate")
    seen = []

    def _run(cmd, cwd, env=None):
        seen.append((list(cmd), env))
        events = [
            {"type": "step_start", "part": {}},
            {"type": "text", "part": {"text": "Checkout flake investigation"}},
            {
                "type": "step_finish",
                "part": {"cost": 0, "tokens": {"input": 3, "output": 5, "cache": {}}},
            },
        ]
        return _Spawn("ok", stdout="\n".join(json.dumps(e) for e in events))

    monkeypatch.setattr(conversation_titles, "_run_titler", _run)

    result = await conversation_titles.generate_conversation_title(
        project_id="proj-test", conversation_id=created.json()["conversation_id"]
    )

    assert result == "Checkout flake investigation"
    ((cmd, env),) = seen
    assert cmd[:4] == ["/bin/opencode", "run", "--format", "json"]
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["permission"] == {"*": "deny"}
    assert "proj-test" in env["XDG_CONFIG_HOME"] and "_worker" in env["XDG_CONFIG_HOME"]
