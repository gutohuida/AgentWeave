"""The Worker: one-shot, out-of-band, schema-validated model calls.

Section 4 of 2026-08-07-conversation-handoff-rework.

**The envelope samples below are captured, not invented.** They are the real stdout of
`claude` 2.1.221 (`--output-format json`) and `codex-cli` 0.146.0 (`exec --json`), recorded
before the parser was written. That ordering matters: the previous attempt at reading these
CLIs — `conversation_titles.title_from_output` — documents its heuristic with a premise that is
no longer true ("Codex prints progress and configuration ahead of its answer"), because in 0.146.0
all of that goes to *stderr* and stdout carries one clean line. A parser written against an
imagined shape passes its own tests and fails on contact.
"""

import dataclasses
import json
import subprocess

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from hub.db.engine import async_session_factory
from hub.db.models import WORKER_OUTCOMES, WorkerInvocation
from hub.runner_adapters.claude import WORKER_SYSTEM_PROMPT
from hub.worker import (
    OUTCOMES,
    _run_worker_process,
    build_worker_command,
    extract_json_object,
    model_is_declared,
    parse_claude_envelope,
    parse_codex_envelope,
    run_worker,
    strict_output_schema,
)

PROJECT = "proj-test"


class Answer(BaseModel):
    objective: str
    state: str
    confidence: float


# Captured verbatim. Kept whole — including `modelUsage` and `iterations`, which the parser never
# reads — because ignoring unknown fields is part of what is being asserted.
CLAUDE_STDOUT = r"""{"is_error":false,"duration_api_ms":4797,"num_turns":1,"stop_reason":"end_turn","session_id":"ffe44ab2-292c-4e8c-9bd2-6035d01b0db0","total_cost_usd":0.015330299999999998,"usage":{"input_tokens":2,"cache_creation_input_tokens":0,"cache_read_input_tokens":47091,"output_tokens":38,"service_tier":"standard","inference_geo":"not_available","iterations":[{"input_tokens":2,"output_tokens":38,"cache_read_input_tokens":47091,"type":"message"}],"speed":"standard"},"modelUsage":{"claude-sonnet-5":{"inputTokens":2,"outputTokens":38,"contextWindow":1000000,"canonicalModel":"claude-sonnet-5","provider":"firstParty"}},"permission_denials":[],"terminal_reason":"completed","subtype":"success","api_error_status":null,"result":"{\"objective\": \"test of one-shot invocation\", \"state\": \"acknowledged\", \"confidence\": 1.0}","ttft_ms":3405,"type":"result","duration_ms":3412,"uuid":"ba76ab49-2bb4-414f-adcc-5f18c295065c"}"""  # noqa: E501

# Captured verbatim, all four events.
CODEX_STDOUT = r"""{"type":"thread.started","thread_id":"019fe277-4166-7351-b25b-e49932218098"}
{"type":"turn.started"}
{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"{\"objective\":\"Test one-shot invocation\",\"state\":\"completed\",\"confidence\":1}"}}
{"type":"turn.completed","usage":{"input_tokens":17590,"cached_input_tokens":11008,"cache_write_input_tokens":0,"output_tokens":20,"reasoning_output_tokens":0}}"""  # noqa: E501

# Captured verbatim from a run that exited 0 with a correct answer. Every line of it is on
# stderr, including one that says ERROR.
CODEX_STDERR = """OpenAI Codex v0.146.0
--------
workdir: C:\\Users\\huida\\Documents\\projects\\AgentWeave\\testbed
model: gpt-5.6-terra
--------
2026-08-08T17:34:00.750985Z ERROR codex_api::endpoint::responses_websocket: \
failed to connect to websocket: HTTP error: 503 Service Unavailable
tokens used
6,602"""


# --------------------------------------------------------------------------- command building


def test_the_claude_command_asks_for_json_and_is_not_an_agent_turn():
    cmd = build_worker_command(cli="claude", model="claude-haiku-4-5-20251001", prompt="hi")
    # The whole argv, pinned (F420): `--tools ""` is what leaves a worker reading untrusted
    # transcript text with nothing to act with, and a regression that drops it must fail here.
    # `--strict-mcp-config` removes the account's connector tools, which `--tools ""` leaves (F447).
    # `--setting-sources ""` and `--system-prompt` keep the operator's settings, memory and
    # `CLAUDE.md`, and Claude Code's coding-agent prompt, out of a worker call (2026-11-27).
    assert cmd == [
        "claude",
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--no-session-persistence",
        "--disable-slash-commands",
        "--system-prompt",
        WORKER_SYSTEM_PROMPT,
        "--output-format",
        "json",
        "--model",
        "claude-haiku-4-5-20251001",
        "-p",
    ]
    assert cmd.stdin == "hi"  # on stdin, so no command-line cap applies (F682)
    assert build_worker_command(cli="claude", model=None, prompt="hi") == [
        "claude",
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--no-session-persistence",
        "--disable-slash-commands",
        "--system-prompt",
        WORKER_SYSTEM_PROMPT,
        "--output-format",
        "json",
        "-p",
    ]
    # The spec is explicit: a worker invocation carries no streaming protocol, no tool server,
    # no permission posture, no injected context. Pin it, because the tempting fix for any
    # future worker problem is to borrow a flag from `build_command`.
    for forbidden in ("--permission-mode", "--mcp-config", "--allowedTools", "stream-json"):
        assert forbidden not in cmd


def test_the_codex_command_asks_for_jsonl_and_passes_the_prompt_on_stdin():
    cmd = build_worker_command(
        cli="codex",
        model="gpt-5.6-terra",
        prompt="hi",
        output_schema_path="C:/tmp/checkpoint-schema.json",
    )
    assert cmd[:4] == ["codex", "exec", "--skip-git-repo-check", "--json"]
    assert cmd[-1] == "-", "`-` tells codex its prompt is on stdin (GitHub #54)"
    assert cmd.stdin == "hi"
    assert "--ephemeral" in cmd
    assert [cmd[cmd.index("--sandbox") + 1], cmd[cmd.index("--output-schema") + 1]] == [
        "read-only",
        "C:/tmp/checkpoint-schema.json",
    ]
    # `-p` is `--profile` for codex, not the prompt. Passing it here would silently look for a
    # config profile named after the entire prompt.
    assert "-p" not in cmd


def test_codex_output_schema_is_strict_at_every_object():
    schema = strict_output_schema(Answer)
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["objective", "state", "confidence"]


def test_an_unsupported_cli_gets_no_guessed_invocation():
    assert build_worker_command(cli="gemini", model=None, prompt="hi") is None


def test_a_model_is_checked_against_the_catalog_before_anything_is_spawned():
    assert model_is_declared("claude", "claude-haiku-4-5-20251001")
    assert model_is_declared("codex", "gpt-5.6-terra")
    assert model_is_declared("claude", None)  # the CLI's own default
    assert not model_is_declared("claude", "gpt-5.6-terra")  # a codex model on the claude CLI
    assert not model_is_declared("claude", "a-model-nobody-declares")
    # A declared alias is itself an accepted choice (`a-model-alias-is-a-model-choice`), matching
    # `runners._reject_undeclared_model` exactly — both gates go through `ProviderDescriptor.model`.
    assert model_is_declared("claude", "haiku")


# --------------------------------------------------------------------------- JSON extraction


def test_the_last_complete_json_object_wins():
    """Models append rather than prepend: a disobedient one narrates first, or fences."""
    assert extract_json_object('{"a": 1}') == {"a": 1}
    assert extract_json_object('Here is the object:\n{"a": 1}\n') == {"a": 1}
    assert extract_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json_object('{"a": 1}\nOn reflection:\n{"a": 2}') == {"a": 2}
    # Nested objects are not candidates. A scan that treated every `{` as a start would return
    # the innermost trailing one — this is the bug the real claude envelope, whose `usage`,
    # `iterations` and `modelUsage` are all nested objects, caught immediately.
    assert extract_json_object('{"a": {"b": 1}}') == {"a": {"b": 1}}
    assert extract_json_object('{"a": {"b": 1}}\ntrailing prose') == {"a": {"b": 1}}
    assert extract_json_object("no json at all") is None
    assert extract_json_object("") is None
    # A bare array is not an object, and the schema layer expects an object.
    assert extract_json_object("[1, 2, 3]") is None


# --------------------------------------------------------------------------- envelope parsing


def test_the_real_claude_envelope_yields_its_answer_and_its_usage():
    answer, usage, error = parse_claude_envelope(CLAUDE_STDOUT)
    assert error is None
    assert extract_json_object(answer) == {
        "objective": "test of one-shot invocation",
        "state": "acknowledged",
        "confidence": 1.0,
    }
    # `input_tokens` counts only what was *not* served from cache — 2, against 47091 cache reads.
    # Folding them together would misreport the call by four orders of magnitude.
    assert usage.input_tokens == 2
    assert usage.cache_read_tokens == 47091
    assert usage.output_tokens == 38
    assert usage.cost_usd_micros == 15330


def test_a_claude_error_envelope_is_an_error_but_still_reports_what_it_cost():
    stdout = (
        '{"is_error":true,"subtype":"error_max_turns","usage":{"input_tokens":5,'
        '"output_tokens":0},"result":null}'
    )
    answer, usage, error = parse_claude_envelope(stdout)
    assert answer is None
    assert "error_max_turns" in error
    assert usage.input_tokens == 5


def test_the_real_codex_jsonl_yields_its_answer_and_its_usage():
    answer, usage, error = parse_codex_envelope(CODEX_STDOUT)
    assert error is None
    assert extract_json_object(answer) == {
        "objective": "Test one-shot invocation",
        "state": "completed",
        "confidence": 1,
    }
    assert usage.input_tokens == 17590
    assert usage.cache_read_tokens == 11008
    assert usage.output_tokens == 20
    assert usage.reasoning_tokens == 0


def test_an_unrecognised_codex_event_does_not_discard_a_good_answer():
    """The stream is an event log. A future CLI adding an event is not a reason to fail."""
    stdout = CODEX_STDOUT + '\n{"type":"something.new","payload":{"whatever":true}}\nnot json'
    answer, _, error = parse_codex_envelope(stdout)
    assert error is None
    assert answer is not None


def test_codex_with_no_agent_message_is_an_error_not_a_silent_empty():
    answer, _, error = parse_codex_envelope('{"type":"turn.started"}')
    assert answer is None
    assert "no agent message" in error


# --------------------------------------------------------------------------- the spawn


def test_the_spawn_closes_stdin(monkeypatch):
    """Load-bearing, and discovered the hard way: given an open stdin, `codex exec` blocks on
    "Reading additional input from stdin..." indefinitely — observed for over six minutes with
    zero bytes written. Without this the timeout is the only thing that ends the call, and it
    ends it having achieved nothing."""
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr("hub.worker.resolve_executable", lambda cmd: cmd)
    monkeypatch.setattr(subprocess, "run", fake_run)
    _run_worker_process(["codex", "exec"], None, 5)
    assert seen["stdin"] is subprocess.DEVNULL


def test_stderr_is_never_a_failure_signal(monkeypatch):
    """A successful codex run writes its banner, its token count *and* transport errors to
    stderr while exiting 0. Only the exit code and the parse decide success."""

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=CODEX_STDOUT, stderr=CODEX_STDERR)

    monkeypatch.setattr("hub.worker.resolve_executable", lambda cmd: cmd)
    monkeypatch.setattr(subprocess, "run", fake_run)
    spawn = _run_worker_process(["codex", "exec"], None, 5)
    assert spawn.outcome == "ok"
    assert "ERROR" in CODEX_STDERR  # the trap is real, and the parser walked past it


# --------------------------------------------------------------------------- outcomes, end to end


def _patch_spawn(monkeypatch, *, stdout="", returncode=0, stderr="", raises=None):
    def fake_run(cmd, **kwargs):
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr("hub.worker.resolve_executable", lambda cmd: cmd)
    monkeypatch.setattr(subprocess, "run", fake_run)


async def _invocations():
    async with async_session_factory() as db:
        rows = (await db.execute(select(WorkerInvocation))).scalars().all()
        return list(rows)


async def _run(**overrides):
    kwargs = {
        "project_id": PROJECT,
        "kind": "checkpoint",
        "prompt": "Summarise.",
        "prompt_version": "checkpoint/1",
        "output_model": Answer,
        "cli": "claude",
        "model": "claude-haiku-4-5-20251001",
        "runner_id": "run-abc",
        "conversation_id": "conv-1",
        # The operator's call: never gated, so these tests see the spawn (F240's gate has its own).
        "initiator": "operator",
    }
    kwargs.update(overrides)
    return await run_worker(**kwargs)


@pytest.mark.asyncio
async def test_a_good_answer_is_parsed_validated_and_recorded(app, monkeypatch):
    _patch_spawn(monkeypatch, stdout=CLAUDE_STDOUT)
    result = await _run()

    assert result.ok
    assert isinstance(result.parsed, Answer)
    assert result.parsed.state == "acknowledged"
    assert result.usage.output_tokens == 38
    assert result.duration_ms is not None

    rows = await _invocations()
    assert len(rows) == 1
    row = rows[0]
    # Task 4.4's list, in full.
    assert row.prompt_version == "checkpoint/1"
    assert row.runner_id == "run-abc"
    assert row.model == "claude-haiku-4-5-20251001"
    assert row.cli == "claude"
    assert row.kind == "checkpoint"
    assert row.conversation_id == "conv-1"
    assert row.outcome == "ok"
    assert row.duration_ms is not None
    assert row.output_tokens == 38
    assert row.cost_usd_micros == 15330
    assert row.error is None
    assert result.invocation_id == row.id


@pytest.mark.asyncio
async def test_codex_worker_enforces_the_output_schema_outside_the_project(app, monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["cwd"] = kwargs["cwd"]
        schema_path = cmd[cmd.index("--output-schema") + 1]
        with open(schema_path, encoding="utf-8") as schema_file:
            seen["schema"] = schema_file.read()
        return subprocess.CompletedProcess(cmd, 0, stdout=CODEX_STDOUT, stderr="")

    monkeypatch.setattr("hub.worker.resolve_executable", lambda cmd: cmd)
    monkeypatch.setattr(subprocess, "run", fake_run)
    result = await _run(cli="codex", model="gpt-5.6-terra")

    assert result.ok
    assert "agentweave-worker-" in seen["cwd"]
    assert '"objective"' in seen["schema"]
    assert "--ephemeral" in seen["cmd"]


@pytest.mark.asyncio
async def test_a_cli_that_fails_is_recorded_not_raised(app, monkeypatch):
    _patch_spawn(monkeypatch, returncode=2, stderr="claude: command failed")
    result = await _run()
    assert result.outcome == "nonzero_exit"
    assert result.exit_code == 2
    assert "command failed" in result.error
    assert (await _invocations())[0].outcome == "nonzero_exit"


@pytest.mark.asyncio
async def test_a_cli_that_times_out_is_recorded_not_raised(app, monkeypatch):
    _patch_spawn(monkeypatch, raises=subprocess.TimeoutExpired(cmd="claude", timeout=180))
    result = await _run()
    assert result.outcome == "timeout"
    assert "180s" in result.error
    assert (await _invocations())[0].outcome == "timeout"


@pytest.mark.asyncio
async def test_a_cli_that_cannot_be_launched_is_recorded_not_raised(app, monkeypatch):
    _patch_spawn(monkeypatch, raises=OSError("No such file or directory: 'claude'"))
    result = await _run()
    assert result.outcome == "spawn_failed"
    assert "OSError" in result.error
    assert (await _invocations())[0].outcome == "spawn_failed"


@pytest.mark.asyncio
async def test_an_answer_that_is_prose_is_unparseable_and_still_billed(app, monkeypatch):
    """The model ignored the instruction and wrote a paragraph. The call still cost money, so
    usage is kept even though the answer is useless."""
    prose = CLAUDE_STDOUT.replace(
        r"{\"objective\": \"test of one-shot invocation\", \"state\": \"acknowledged\", "
        r"\"confidence\": 1.0}",
        "Sure! Here is a summary of the conversation.",
    )
    _patch_spawn(monkeypatch, stdout=prose)
    result = await _run()
    assert result.outcome == "unparseable"
    assert result.usage.output_tokens == 38
    row = (await _invocations())[0]
    assert row.outcome == "unparseable"
    assert row.output_tokens == 38


@pytest.mark.asyncio
async def test_an_envelope_that_is_not_json_at_all_is_unparseable(app, monkeypatch):
    _patch_spawn(monkeypatch, stdout="claude: unrecognised option '--output-format'")
    result = await _run()
    assert result.outcome == "unparseable"
    assert (await _invocations())[0].outcome == "unparseable"


@pytest.mark.asyncio
async def test_an_answer_that_misses_the_schema_is_distinguished_from_prose(app, monkeypatch):
    """Valid JSON, wrong shape. A different problem from prose, and a different fix — so it
    gets its own outcome rather than being folded into `unparseable`."""
    wrong = CLAUDE_STDOUT.replace(
        r"{\"objective\": \"test of one-shot invocation\", \"state\": \"acknowledged\", "
        r"\"confidence\": 1.0}",
        r"{\"objective\": \"only this one\"}",
    )
    _patch_spawn(monkeypatch, stdout=wrong)
    result = await _run()
    assert result.outcome == "schema_invalid"
    assert result.parsed is None
    assert (await _invocations())[0].outcome == "schema_invalid"


@pytest.mark.asyncio
async def test_an_unsupported_cli_is_recorded_without_spawning(app, monkeypatch):
    def explode(*_args, **_kwargs):  # pragma: no cover — the point is that it is not reached
        raise AssertionError("a worker must not spawn an unsupported CLI")

    monkeypatch.setattr(subprocess, "run", explode)
    result = await _run(cli="gemini", model=None)
    assert result.outcome == "unsupported_cli"
    assert (await _invocations())[0].outcome == "unsupported_cli"


@pytest.mark.asyncio
async def test_a_stored_model_the_catalog_no_longer_declares_still_runs(app, monkeypatch, caplog):
    """Validate on write, tolerate at run (`the-copilot-catalog-tracks-the-cli`, fix-D5 wpc3-f).
    Every worker model is a stored one, refused when it was chosen (a runner, a manager job, a
    checkpoint model). One the catalog has since dropped used to stop the background work with
    `unknown_model`; it now runs, with a warning naming the catalog."""
    _patch_spawn(monkeypatch, stdout=CLAUDE_STDOUT)
    with caplog.at_level("WARNING", logger="hub.worker"):
        result = await _run(model="claude-retired-9")
    assert result.outcome == "ok", result.error
    assert "claude-retired-9" in caplog.text and "no longer declares" in caplog.text


@pytest.mark.asyncio
async def test_no_run_row_is_created(app, monkeypatch):
    """The trap `conversation_titles` documents: `turn_scheduler.schedule_agent` and
    `trigger_agent_directly` gate on a running `Run` for the agent, so a worker recorded as a run
    would make that agent look busy and stall its queue until the worker returned."""
    from hub.db.models import Run

    _patch_spawn(monkeypatch, stdout=CLAUDE_STDOUT)
    await _run()
    async with async_session_factory() as db:
        assert (await db.execute(select(Run))).scalars().all() == []


def test_the_outcome_vocabulary_cannot_drift_from_the_check_constraint():
    """`worker.OUTCOMES` and the column constraint are written in two files; a new outcome added
    to one and not the other fails at INSERT time in production and nowhere in the tests."""
    assert tuple(OUTCOMES) == tuple(WORKER_OUTCOMES)


# --------------------------------------------------------------------------- Copilot (task 1.14)
#
# `a-copilot-agent-runs-over-acp` D14. The envelope is task 1.2's capture of a real
# `copilot -p --output-format json` call (build 1.0.88), not an invented shape.

from pathlib import Path  # noqa: E402

import hub.worker as worker_module  # noqa: E402
from hub.copilot_probe import CopilotExecutableNotFound  # noqa: E402
from hub.worker import parse_copilot_envelope  # noqa: E402

ONESHOT_FIXTURE = Path(__file__).parent / "fixtures" / "copilot_acp" / "oneshot_ok.jsonl"
FAKE_EXE = "C:/npm/node_modules/@github/copilot/node_modules/@github/copilot-win32-x64/copilot.exe"


@pytest.fixture()
def copilot_exe(monkeypatch):
    monkeypatch.setattr(
        "hub.copilot_probe.resolve_copilot_executable", lambda override: Path(FAKE_EXE)
    )
    return str(Path(FAKE_EXE))


def test_the_copilot_worker_command_offers_no_tool(copilot_exe):
    cmd = build_worker_command(cli="copilot", model="auto", prompt="P")
    assert cmd[0] == copilot_exe, "the platform executable, never the npm shim"
    assert "-p" not in cmd and "P" not in cmd, "the prompt is piped, never an argument (#54)"
    assert cmd.stdin == "P"
    assert "--excluded-tools=builtin:*,mcp:*,custom:*" in cmd
    assert not any(arg.startswith("--available-tools") for arg in cmd)
    assert "--no-custom-instructions" in cmd
    assert "--output-format" in cmd and cmd[cmd.index("--output-format") + 1] == "json"
    assert "--model" not in cmd, "auto is Copilot's own default"
    assert build_worker_command(cli="copilot", model="gpt-5.5", prompt="P")[-2:] == [
        "--model",
        "gpt-5.5",
    ]


def test_the_captured_copilot_envelope_yields_its_answer():
    answer, usage, error = parse_copilot_envelope(ONESHOT_FIXTURE.read_text(encoding="utf-8"))
    assert (answer, error) == ("ok", None)
    assert usage.input_tokens is None, "the one-shot stream reports no usage tokens (design D3)"


def test_a_copilot_session_error_is_an_error():
    stdout = '{"type":"session.error","data":{"errorType":"quota","message":"No quota left"}}\n'
    answer, _usage, error = parse_copilot_envelope(stdout)
    assert answer is None
    assert "No quota left" in error


def test_the_captured_copilot_checkpoint_is_credited():
    """Design test 1: the capture's one `session.usage_checkpoint` is the whole charge (D1)."""
    text = ONESHOT_FIXTURE.read_text(encoding="utf-8")
    assert '"session.shutdown"' not in text, "the checkpoint, not a shutdown, is the source (D1)"
    answer, usage, error = parse_copilot_envelope(text)
    assert (answer, error) == ("ok", None)
    assert (usage.ai_nano_aiu, usage.premium_requests) == (32_840_000, 1.0)


def _checkpoint_line(nano, premium):
    return json.dumps(
        {
            "type": "session.usage_checkpoint",
            "data": {"totalNanoAiu": nano, "totalPremiumRequests": premium},
        }
    )


def test_a_later_copilot_checkpoint_replaces_the_earlier_one():
    """Design test 3: the last checkpoint wins, and a later unusable figure becomes unknown
    rather than keeping the earlier good one (D1)."""
    stdout = "\n".join([_checkpoint_line(10, 1), _checkpoint_line(25, 2)])
    _answer, usage, _error = parse_copilot_envelope(stdout)
    assert (usage.ai_nano_aiu, usage.premium_requests) == (25, 2.0)

    stdout = "\n".join([_checkpoint_line(10, 1), _checkpoint_line(-1, 2)])
    _answer, usage, _error = parse_copilot_envelope(stdout)
    assert (usage.ai_nano_aiu, usage.premium_requests) == (None, 2.0)


def test_copilot_credits_survive_an_error_exit():
    """Design test 4: the checkpoint is credited on every exit the parser reaches, not only a
    clean answer (D4)."""
    text = ONESHOT_FIXTURE.read_text(encoding="utf-8")
    lines = [
        line for line in text.splitlines() if json.loads(line).get("type") != "assistant.message"
    ]
    error_line = json.dumps(
        {"type": "session.error", "data": {"errorType": "other", "message": "boom"}}
    )
    answer, usage, error = parse_copilot_envelope("\n".join(lines + [error_line]))
    assert answer is None
    assert "boom" in error
    assert (usage.ai_nano_aiu, usage.premium_requests) == (32_840_000, 1.0)

    answer, usage, error = parse_copilot_envelope("\n".join(lines))
    assert answer is None
    assert error == "copilot produced no assistant message"
    assert (usage.ai_nano_aiu, usage.premium_requests) == (32_840_000, 1.0)


def test_a_bad_copilot_checkpoint_figure_is_unknown_field_by_field():
    """Design test 5: a malformed figure drops only its own field (D1)."""
    stdout = _checkpoint_line(-1, 1)
    _answer, usage, _error = parse_copilot_envelope(stdout)
    assert (usage.ai_nano_aiu, usage.premium_requests) == (None, 1.0)

    stdout = json.dumps(
        {
            "type": "session.usage_checkpoint",
            "data": {"totalNanoAiu": True, "totalPremiumRequests": "one"},
        }
    )
    _answer, usage, _error = parse_copilot_envelope(stdout)
    assert (usage.ai_nano_aiu, usage.premium_requests) == (None, None)


def test_a_non_finite_or_oversized_copilot_checkpoint_is_refused():
    """Design test 6 (parser half): `Infinity`, `NaN`, a 400-digit literal and anything above
    `2**53 - 1` are refused, field by field, and the parser never raises (D2)."""
    for bad in (
        '{"totalNanoAiu":Infinity,"totalPremiumRequests":1}',
        '{"totalNanoAiu":NaN,"totalPremiumRequests":1}',
        '{"totalNanoAiu":1' + "0" * 400 + ',"totalPremiumRequests":1}',
        f'{{"totalNanoAiu":{2**53},"totalPremiumRequests":1}}',
    ):
        stdout = json.dumps({"type": "session.usage_checkpoint", "data": json.loads(bad)})
        _answer, usage, _error = parse_copilot_envelope(stdout)
        assert usage.ai_nano_aiu is None, bad
        assert usage.premium_requests == 1.0, bad

    stdout = json.dumps(
        {
            "type": "session.usage_checkpoint",
            "data": {"totalNanoAiu": 2**53 - 1, "totalPremiumRequests": 1},
        }
    )
    _answer, usage, _error = parse_copilot_envelope(stdout)
    assert usage.ai_nano_aiu == 2**53 - 1


@pytest.mark.asyncio
async def test_an_unresolvable_copilot_is_spawn_failed_not_unsupported(app, monkeypatch):
    def _missing(override):
        raise CopilotExecutableNotFound("Copilot was not found; looked for C:/x/copilot.exe")

    monkeypatch.setattr("hub.copilot_probe.resolve_copilot_executable", _missing)
    cleaned = []
    real_tempdir = worker_module.tempfile.TemporaryDirectory

    class _Tracked(real_tempdir):
        def cleanup(self):
            cleaned.append(self.name)
            super().cleanup()

    monkeypatch.setattr(worker_module.tempfile, "TemporaryDirectory", _Tracked)

    def explode(*_args, **_kwargs):  # pragma: no cover
        raise AssertionError("nothing to spawn")

    monkeypatch.setattr(subprocess, "run", explode)
    result = await _run(cli="copilot", model="auto")
    assert result.outcome == "spawn_failed"
    assert "C:/x/copilot.exe" in result.error
    assert cleaned, "the temporary worker directory is still removed"
    assert (await _invocations())[0].outcome == "spawn_failed"


@pytest.mark.asyncio
async def test_the_copilot_spawn_gets_the_worker_home_and_no_token(
    app, monkeypatch, copilot_exe, tmp_path
):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("GH_TOKEN", "ghp_ambient")
    monkeypatch.setenv("COPILOT_ALLOW_ALL", "true")
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=ONESHOT_FIXTURE.read_text(encoding="utf-8"), stderr=""
        )

    monkeypatch.setattr("hub.worker.resolve_executable", lambda cmd: cmd)
    monkeypatch.setattr(subprocess, "run", fake_run)
    await _run(cli="copilot", model="auto")

    env = seen["env"]
    assert env["COPILOT_HOME"] == str(tmp_path / ".agentweave" / "hub" / "copilot-home" / "worker")
    assert "GH_TOKEN" not in {key.upper() for key in env}
    assert "COPILOT_ALLOW_ALL" not in {key.upper() for key in env}


@pytest.mark.asyncio
async def test_claude_and_codex_spawns_still_inherit_the_hubs_environment(app, monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["env"] = kwargs.get("env", "absent")
        return subprocess.CompletedProcess(cmd, 0, stdout=CLAUDE_STDOUT, stderr="")

    monkeypatch.setattr("hub.worker.resolve_executable", lambda cmd: cmd)
    monkeypatch.setattr(subprocess, "run", fake_run)
    await _run()
    assert seen["env"] is None


@pytest.mark.asyncio
async def test_a_workers_copilot_credits_reach_its_invocation_row(app, monkeypatch):
    """Task 5.4: `run_worker` writes `WorkerUsage.ai_nano_aiu` / `premium_requests` into the
    `worker_invocations` row (migration 0117), so a parser that reads them is recorded."""
    _patch_spawn(monkeypatch, stdout=CLAUDE_STDOUT)
    real_parse = worker_module.parse_envelope

    def _with_credits(cli, stdout):
        answer, usage, error = real_parse(cli, stdout)
        return (
            answer,
            dataclasses.replace(usage, ai_nano_aiu=7_500_000, premium_requests=1.0),
            error,
        )

    monkeypatch.setattr(worker_module, "parse_envelope", _with_credits)
    await _run()
    [row] = await _invocations()
    assert (row.ai_nano_aiu, row.premium_requests) == (7_500_000, 1.0)


@pytest.mark.asyncio
async def test_a_copilot_one_shots_credits_reach_its_invocation_row_unpatched(
    app, monkeypatch, copilot_exe, tmp_path
):
    """Design test 2: through `run_worker` to the `worker_invocations` row, with the real
    (unpatched) parser -- the evidence that test_a_workers_copilot_credits_reach_its_invocation_row
    above, which patches the parser, is not."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    answer_line = json.dumps(
        {
            "type": "assistant.message",
            "data": {"content": '{"objective": "o", "state": "acknowledged", "confidence": 1.0}'},
        }
    )
    lines = []
    for raw in ONESHOT_FIXTURE.read_text(encoding="utf-8").splitlines():
        event = json.loads(raw)
        lines.append(answer_line if event.get("type") == "assistant.message" else raw)
    _patch_spawn(monkeypatch, stdout="\n".join(lines))
    result = await _run(cli="copilot", model="auto")
    assert result.outcome == "ok"
    [row] = await _invocations()
    assert row.outcome == "ok"
    assert (row.ai_nano_aiu, row.premium_requests) == (32_840_000, 1.0)


@pytest.mark.asyncio
async def test_an_oversized_copilot_checkpoint_still_records_one_row(
    app, monkeypatch, copilot_exe, tmp_path
):
    """Design test 6 (run side): a checkpoint whose `totalNanoAiu` is `2**63` would overflow
    SQLite's `BigInteger` column if stored (D2's 64-bit hazard) -- the ceiling refuses it before
    the row is built, so exactly one row is still written, not zero."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    answer_line = json.dumps(
        {
            "type": "assistant.message",
            "data": {"content": '{"objective": "o", "state": "acknowledged", "confidence": 1.0}'},
        }
    )
    lines = []
    for raw in ONESHOT_FIXTURE.read_text(encoding="utf-8").splitlines():
        event = json.loads(raw)
        if event.get("type") == "assistant.message":
            lines.append(answer_line)
        elif event.get("type") == "session.usage_checkpoint":
            event["data"]["totalNanoAiu"] = 2**63
            lines.append(json.dumps(event))
        else:
            lines.append(raw)
    _patch_spawn(monkeypatch, stdout="\n".join(lines))
    result = await _run(cli="copilot", model="auto")
    assert result.outcome == "ok"
    [row] = await _invocations()
    assert (row.ai_nano_aiu, row.premium_requests, row.outcome) == (None, 1.0, "ok")
