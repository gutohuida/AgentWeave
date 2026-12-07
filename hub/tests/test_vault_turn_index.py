"""Every turn renders the vault index and logs what it showed (`every-turn-carries-a-small-vault-
index`, task turn-index: FR-1, FR-2, FR-4, FR-5, FR-6, FR-7, FR-9, FR-10, FR-11, FR-12, FR-21).

Real lesson files under the test project's directory, real pins and holds through the operator's
routes, and the context the Hub renders for a run (`_render_hub_agent_context`) read for its
`### Knowledge vault` section. The log is read from `vault_index_shows`, and joined to
`vault_reads` through the agent's dashboard query route, its rows in the order the route returns.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from unittest.mock import patch

import pytest
from sqlalchemy import select

from hub import copilot_acp, lessons, opencode_acp, vault, vault_pins, vault_turn_index
from hub.agent_auth import hash_run_token
from hub.api.v1.agents import _render_hub_agent_context
from hub.db.engine import async_session_factory
from hub.db.models import Agent, Run, Task, VaultIndexShow, VaultRead
from hub.review_turn import ReviewContext

pytestmark = pytest.mark.asyncio

PROJECT = "proj-test"
INDEX = f"/api/v1/projects/{PROJECT}/vault/index"
QUERY = "/api/v1/agent-actions/dashboards/query"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
HEADING = "### Knowledge vault"
TOOL = f"- {vault.TOOL_LINE}"


def _private() -> Path:
    return vault.default_private_location(PROJECT)


def _at(days_ago: float, now: Optional[datetime] = None) -> str:
    when = (now or datetime.now(timezone.utc)) - timedelta(days=days_ago)
    return when.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _lesson(
    root: Path,
    rule: str,
    *,
    state: str = "promoted",
    paths: Iterable[str] = ("calc/split.py",),
    capability: Optional[str] = None,
    reason_classes: Iterable[str] = (),
    helped: Iterable[Tuple[str, str]] = (),
    repeats: Iterable[Tuple[str, str]] = (),
) -> str:
    """A lesson in *state* whose challenge stood; *helped* and *repeats* are (build, at) pairs."""
    written = lessons.write_candidate(
        root,
        _private(),
        rule=rule,
        reason="A reviewer sent it back.",
        cites=["ttr-1"],
        origin={"kind": "send-back", "build": None, "task": None, "transition": "ttr-1"},
        paths=list(paths),
        capability=capability,
        reason_classes=list(reason_classes),
        made_by={"job": "send-back-lessons"},
    )

    def change(block):
        return {
            **block,
            "state": state,
            "challenge": {"verdict": "stand", "reason": "r", "model": "m", "at": "x"},
            "helped": [
                {"build": b, "task": "task-1", "run": "run-1", "at": at} for b, at in helped
            ],
            "repeats": [{"build": b, "entry": "src-x", "at": at} for b, at in repeats],
        }

    vault.update_lesson(root, _private(), written["id"], change)
    return written["id"]


def _scored(root: Path, rule: str, builds: int, **kwargs: Any) -> str:
    """A promoted lesson named in *builds* builds today: its score is *builds*."""
    return _lesson(
        root, rule, helped=[(f"build-{rule}-{n}", _at(0)) for n in range(builds)], **kwargs
    )


async def _pin(app, headers, entry_id: str) -> None:
    got = await app.post(f"{INDEX}/pins", json={"entry_id": entry_id}, headers=headers)
    assert got.status_code == 200, got.text


async def _hold(app, headers, entry_id: str) -> None:
    got = await app.post(f"{INDEX}/holds", json={"entry_id": entry_id}, headers=headers)
    assert got.status_code == 200, got.text


async def _size(app, headers, size: str) -> None:
    got = await app.put(f"{INDEX}/size", json={"size": size}, headers=headers)
    assert got.status_code == 200, got.text


async def _agent(name: str = "vaulter") -> Agent:
    async with async_session_factory() as db:
        row = (
            await db.execute(select(Agent).where(Agent.project_id == PROJECT, Agent.name == name))
        ).scalar_one_or_none()
        if row is None:
            row = Agent(id=f"ag-{name}", project_id=PROJECT, name=name)
            db.add(row)
            await db.commit()
        return row


async def _context(**kwargs: Any) -> Dict[str, Any]:
    agent_row = await _agent()
    async with async_session_factory() as db:
        return await _render_hub_agent_context(
            agent=agent_row.name,
            project_id=PROJECT,
            db=db,
            session_data=None,
            agent_row=agent_row,
            work_dir="/tmp/project",
            access_path="mcp",
            **{"runner": "claude", **kwargs},
        )


def _section(text: str) -> Optional[List[str]]:
    """The `### Knowledge vault` section's lines, or None when *text* carries none."""
    if HEADING not in text:
        return None
    return text[text.index(HEADING) :].split("\n\n")[0].splitlines()


def _listed(section: List[str]) -> List[str]:
    """The entry ids of the section's lesson lines, in order."""
    return [re.search(r"\((src-[0-9a-f]+)\)$", line).group(1) for line in section[1:-1]]


async def _section_now(**kwargs: Any) -> List[str]:
    rendered = await _context(**kwargs)
    section = _section(rendered["per_turn"])
    assert section is not None, rendered["per_turn"]
    assert section[0] == HEADING and section[-1] == TOOL, section
    return section


# --------------------------------------------------------------------------- FR-1


async def test_every_profile_and_runner_gets_the_index(app, auth_headers, tmp_path) -> None:
    """every-profile: build, review, spec-authoring and conversation turns on all four runners carry
    the same section in the per-turn part (Copilot and OpenCode: their turn input's block)."""
    pinned = _scored(tmp_path, "Pinned rule.", 0)
    other = _scored(tmp_path, "Ranked rule.", 1)
    await _pin(app, auth_headers, pinned)
    async with async_session_factory() as db:
        db.add(Task(id="task-vti-1", project_id=PROJECT, title="Build it", status="in_progress"))
        await db.commit()
    review = ReviewContext(
        task_id="task-vti-1",
        task_title="Build it",
        reviewer="vaulter",
        commit_sha="0" * 40,
        evidence_id="ev-1",
        workspace=tmp_path,
    )
    kinds = {
        "build": {"task_id": "task-vti-1", "task_readable_id": "VTI-1"},
        "review": {"review": review},
        "spec": {"spec_document": "spec/changes/some-change/spec.json"},
        "conversation": {},
    }
    sections = []
    for runner in ("claude", "codex", "copilot", "opencode"):
        for kind, extra in kinds.items():
            rendered = await _context(runner=runner, **extra)
            section = _section(rendered["per_turn"])
            assert section is not None, (runner, kind)
            assert _section(rendered["stable"]) is None, (runner, kind)
            assert "\n".join(section) in rendered["context"], (runner, kind)
            if runner == "copilot":
                block = copilot_acp._context_block(rendered["per_turn"], rendered["tool_surface"])
                assert "\n".join(section) in block
            if runner == "opencode":
                block = opencode_acp._context_block(rendered["per_turn"], rendered["tool_surface"])
                assert "\n".join(section) in block
            sections.append(section)
    assert all(section == sections[0] for section in sections)
    assert _listed(sections[0]) == [pinned, other]


# --------------------------------------------------------------------------- FR-2


async def test_count_cap_keeps_lines_whole(app, auth_headers, tmp_path) -> None:
    """cap-holds: Small, 1 pin, 30 promoted (one with a 663-character rule): the pin and the top 2
    by score, each line whole, then the tool line."""
    await _size(app, auth_headers, "small")
    long_rule = ("Keep the whole rule. " * 40)[:662].strip() + "."
    long_rule = long_rule + "x" * (663 - len(long_rule))
    assert len(long_rule) == 663
    pin = _scored(tmp_path, "The pinned rule.", 0)
    top = _scored(tmp_path, long_rule, 30)
    second = _scored(tmp_path, "Second best.", 20)
    for n in range(28):
        _scored(tmp_path, f"Filler rule {n}.", n % 10)
    await _pin(app, auth_headers, pin)
    section = await _section_now()
    assert len(section) == 1 + 3 + 1, section
    assert _listed(section) == [pin, top, second]
    assert section[2] == f"- When editing calc/split.py: {long_rule} ({top})"


# --------------------------------------------------------------------------- FR-4


async def test_pins_first_in_pin_order(app, auth_headers, tmp_path) -> None:
    """pin-order: pins A then B, a promoted L scoring higher: A, B, L, each once."""
    a = _scored(tmp_path, "Rule A.", 1)
    b = _scored(tmp_path, "Rule B.", 0)
    lesson = _scored(tmp_path, "Rule L.", 5)
    await _pin(app, auth_headers, a)
    await _pin(app, auth_headers, b)
    assert _listed(await _section_now()) == [a, b, lesson]


# --------------------------------------------------------------------------- FR-5


async def test_only_promoted_lessons(app, auth_headers, tmp_path) -> None:
    """states-filtered: of candidate (challenge stood), rejected, retired and promoted, only the
    promoted one; once it is retired, none."""
    vault.add_source(
        tmp_path, _private(), name="Minutes", type="transcript", content="Hi.", visibility="tracked"
    )
    for state in ("candidate", "rejected", "retired"):
        _scored(tmp_path, f"A {state} rule.", 3, state=state)
    promoted = _scored(tmp_path, "The promoted rule.", 1)
    assert _listed(await _section_now()) == [promoted]
    vault.update_lesson(tmp_path, _private(), promoted, lambda b: {**b, "state": "retired"})
    assert _listed(await _section_now()) == []


# --------------------------------------------------------------------------- FR-6


async def test_ranked_by_decaying_score_not_reads(app, auth_headers, tmp_path) -> None:
    """rank-decays: OLD (5 builds 120 days ago, read 50 times), NEW (1 build today) and REVIVED
    (5 builds 120 days ago and one today): REVIVED, NEW, OLD."""
    now = datetime.now(timezone.utc)
    long_ago = _at(120, now)
    old = _lesson(tmp_path, "Old rule.", helped=[(f"b-old-{n}", long_ago) for n in range(5)])
    new = _lesson(tmp_path, "New rule.", helped=[("b-new", _at(0, now))])
    revived = _lesson(
        tmp_path,
        "Revived rule.",
        helped=[*[(f"b-rev-{n}", long_ago) for n in range(5)], ("b-rev-now", _at(0, now))],
    )
    async with async_session_factory() as db:
        for n in range(50):
            db.add(VaultRead(id=f"vr-{n}", project_id=PROJECT, entry_id=old, agent="a", run_id="r"))
        await db.commit()
    scores = {
        lesson: vault_pins.use_score(
            next(one for one in vault.list_lessons(tmp_path, _private()) if one["id"] == lesson)[
                "lesson"
            ],
            now,
        )
        for lesson in (old, new, revived)
    }
    assert round(scores[old], 1) == 0.3 and round(scores[new], 1) == 1.0
    assert round(scores[revived], 1) == 1.3
    assert _listed(await _section_now()) == [revived, new, old]


# --------------------------------------------------------------------------- FR-7


async def test_lesson_line_names_trigger(app, auth_headers, tmp_path) -> None:
    """line-has-trigger: each kind of trigger as 'lesson line' composes it, every line ending with
    its entry id."""
    await _size(app, auth_headers, "large")
    path = _scored(tmp_path, "Path rule.", 5, paths=["hub/a.py"])
    capability = _scored(
        tmp_path, "Capability rule.", 4, paths=[], capability="spec/capabilities/vault/spec.json"
    )
    reason = _scored(tmp_path, "Reason rule.", 3, paths=[], reason_classes=["evidence-only"])
    three = _scored(
        tmp_path,
        "Three rule.",
        2,
        paths=["hub/b.py"],
        capability="spec/capabilities/vault/spec.json",
        reason_classes=["defect", "regression"],
    )
    five = _scored(tmp_path, "Five rule.", 1, paths=[f"p{n}.py" for n in range(5)])
    section = await _section_now()
    assert section[1:-1] == [
        f"- When editing hub/a.py: Path rule. ({path})",
        f"- When working on spec/capabilities/vault/spec.json: Capability rule. ({capability})",
        f"- After an 'evidence-only' send-back: Reason rule. ({reason})",
        "- When editing hub/b.py, working on spec/capabilities/vault/spec.json, or after a "
        f"'defect' or 'regression' send-back: Three rule. ({three})",
        f"- When editing p0.py, p1.py, p2.py or 2 more: Five rule. ({five})",
    ]


# --------------------------------------------------------------------------- FR-21


async def test_kept_out_lesson_leaves_the_turn_index(app, auth_headers, tmp_path) -> None:
    """kept-out-leaves-index (the turn's half): Small, X highest, Y, Z; X kept out lists Y and Z,
    and logs X left out as held_out; let back in, X is first again."""
    await _size(app, auth_headers, "small")
    x = _scored(tmp_path, "Rule X.", 3)
    y = _scored(tmp_path, "Rule Y.", 2)
    z = _scored(tmp_path, "Rule Z.", 1)
    await _hold(app, auth_headers, x)
    rendered = await _context()
    assert _listed(_section(rendered["per_turn"])) == [y, z]
    assert {"entry_id": x, "position": None, "outcome": "left_out", "reason": "held_out"} in (
        rendered["vault_index_shows"]
    )
    assert any(one["id"] == x for one in vault.list_lessons(tmp_path, _private()))
    refused = await app.post(f"{INDEX}/pins", json={"entry_id": x}, headers=auth_headers)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "held_out"
    got = await app.delete(f"{INDEX}/holds/{x}", headers=auth_headers)
    assert got.status_code == 200, got.text
    assert _listed(await _section_now()) == [x, y, z]


async def test_index_route_and_turn_agree(app, auth_headers, tmp_path) -> None:
    """The view's route and the turn's renderer give the same list (algorithm 'index
    selection')."""
    await _size(app, auth_headers, "small")
    ids = [_scored(tmp_path, f"Rule {n}.", n) for n in range(5)]
    await _pin(app, auth_headers, ids[0])
    await _hold(app, auth_headers, ids[4])
    body = (await app.get(INDEX, headers=auth_headers)).json()
    shown = [one["entry_id"] for one in body["pinned"] + body["ranked"]]
    section = await _section_now()
    assert _listed(section) == shown == [ids[0], ids[3], ids[2]]
    assert section[1:-1] == [
        vault_pins.turn_line(one["line"], one["entry_id"])
        for one in body["pinned"] + body["ranked"]
    ]


# --------------------------------------------------------------------------- FR-9, FR-10, FR-11


async def _shows(run_id: str) -> List[Tuple[Optional[str], Optional[int], str, Optional[str]]]:
    async with async_session_factory() as db:
        rows = await db.execute(
            select(
                VaultIndexShow.entry_id,
                VaultIndexShow.position,
                VaultIndexShow.outcome,
                VaultIndexShow.reason,
            ).where(VaultIndexShow.run_id == run_id)
        )
        return sorted(rows.all(), key=lambda r: (r[1] is None, r[1] or 0, r[0] or ""))


async def _record_for_run(run_id: str) -> None:
    """Render a run's context and stage its log as the trigger does, in one transaction."""
    agent_row = await _agent()
    async with async_session_factory() as db:
        rendered = await _render_hub_agent_context(
            agent=agent_row.name,
            project_id=PROJECT,
            db=db,
            session_data=None,
            agent_row=agent_row,
            runner="claude",
        )
        await vault_turn_index.record(db, PROJECT, run_id, rendered["vault_index_shows"])
        await db.commit()


async def test_shown_log_queryable(app, auth_headers, tmp_path) -> None:
    """log-joins-reads: showed A and B, left C out as full and D as kept out, then read A; the
    dashboard query joining the log to vault_reads on run id returns each so."""
    await _size(app, auth_headers, "small")
    a = _scored(tmp_path, "Rule A.", 0)
    b = _scored(tmp_path, "Rule B.", 4)
    d = _scored(tmp_path, "Rule D.", 9)
    c = _scored(tmp_path, "Rule C.", 1)
    _scored(tmp_path, "Rule E.", 3)
    await _pin(app, auth_headers, a)
    await _hold(app, auth_headers, d)
    secret = "aw_run_vti-log-secret"
    async with async_session_factory() as db:
        db.add(
            Run(
                id="run-vti-log",
                project_id=PROJECT,
                agent="vaulter",
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token(secret),
            )
        )
        await db.commit()
    await _record_for_run("run-vti-log")
    async with async_session_factory() as db:
        db.add(
            VaultRead(
                id="vr-a", project_id=PROJECT, entry_id=a, agent="vaulter", run_id="run-vti-log"
            )
        )
        await db.commit()
    sql = """select s.entry_id as "Entry", s.outcome as "Outcome", s.reason as "Reason",
       exists (select 1 from vault_reads r
               where r.run_id = s.run_id and r.entry_id = s.entry_id) as "Read"
from vault_index_shows s
where s.run_id = 'run-vti-log' and s.entry_id is not null
order by s.position is null, s.position, s.entry_id"""
    got = await app.post(QUERY, json={"sql": sql}, headers={"Authorization": f"Bearer {secret}"})
    assert got.status_code == 200, got.text
    rows = {row[0]: tuple(row[1:]) for row in got.json()["rows"]}
    assert got.json()["rows"][0][0] == a and got.json()["rows"][1][0] == b
    assert rows[a] == ("shown", None, 1)
    assert rows[b] == ("shown", None, 0)
    assert rows[c] == ("left_out", "index_full", 0)
    assert rows[d] == ("left_out", "held_out", 0)


async def test_empty_index_recorded(app, auth_headers, tmp_path) -> None:
    """empty-recorded: a vault with no pin and no promoted lesson gives the heading and the tool
    line, and a 'none' row for the run."""
    vault.add_source(
        tmp_path, _private(), name="Minutes", type="transcript", content="Hi.", visibility="tracked"
    )
    _scored(tmp_path, "Only a candidate.", 2, state="candidate")
    assert await _section_now() == [HEADING, TOOL]
    await _record_for_run("run-vti-empty")
    assert await _shows("run-vti-empty") == [(None, None, "none", None)]


async def test_empty_vault_carries_no_section(app, auth_headers, tmp_path) -> None:
    """A vault whose agents' map lists nothing (here: one candidate lesson) carries no section, and
    the log says why."""
    _scored(tmp_path, "Only a candidate.", 2, state="candidate")
    rendered = await _context()
    assert _section(rendered["context"]) is None
    assert rendered["vault_index_shows"] == [
        {"entry_id": None, "position": None, "outcome": "none", "reason": "vault_empty"}
    ]


async def test_unreadable_pins_fail_open(app, auth_headers, tmp_path, monkeypatch) -> None:
    """unreadable-pins: the turn's context renders, without the section, and the log names the
    pin list."""
    _scored(tmp_path, "A rule.", 1)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("no such table: vault_index_pins")

    monkeypatch.setattr(vault_pins, "pin_ids", broken)
    rendered = await _context()
    assert _section(rendered["context"]) is None
    assert "## Charter" in rendered["context"]
    await _record_for_run("run-vti-pins")
    assert await _shows("run-vti-pins") == [(None, None, "failed", "pins_unreadable")]


async def test_unreadable_vault_fails_open(app, auth_headers, tmp_path, monkeypatch) -> None:
    """unreadable-vault-guard: the turn's context renders, without the section."""
    _scored(tmp_path, "A rule.", 1)

    def broken(*_args, **_kwargs):
        raise PermissionError("the vault folder cannot be read")

    monkeypatch.setattr(vault, "turn_index_inputs", broken)
    rendered = await _context()
    assert _section(rendered["context"]) is None
    assert "## Charter" in rendered["context"]
    assert rendered["vault_index_shows"] == [
        {"entry_id": None, "position": None, "outcome": "failed", "reason": "vault_unreadable"}
    ]


# --------------------------------------------------------------------------- FR-12


async def test_render_does_not_build_map(app, auth_headers, tmp_path) -> None:
    """no-map-built: with 2,000 entries, rendering a run's context never calls vault.build_map."""
    for i in range(1999):
        vault.add_source(
            tmp_path,
            _private(),
            name=f"Meeting {i:04d}",
            type="transcript",
            content=f"Meeting {i}.",
            visibility="tracked",
        )
    lesson = _scored(tmp_path, "The one lesson.", 1)
    with patch.object(vault, "build_map", side_effect=AssertionError("build_map called")) as spy:
        section = await _section_now()
    assert spy.call_count == 0
    assert _listed(section) == [lesson]


# --------------------------------------------------------------------------- the trigger


@pytest.mark.usefixtures("no_agent_cli_spawn")
async def test_a_triggered_turn_logs_its_index(app, auth_headers, bind_runner, tmp_path) -> None:
    """A real trigger stages the log beside the run it starts: pinned first, ranked second."""
    pinned = _scored(tmp_path, "Pinned rule.", 0)
    other = _scored(tmp_path, "Ranked rule.", 1)
    await _pin(app, auth_headers, pinned)
    sync = await app.post(
        f"/api/v1/projects/{PROJECT}/session/sync",
        json={"data": {"agents": {"reader": {"runner": "claude", "read_only": True}}}},
        headers=auth_headers,
    )
    assert sync.status_code == 200, sync.text
    await bind_runner("reader", cli="claude")
    with patch("hub.runner_adapters.base.shutil.which", return_value="/usr/bin/claude"):
        response = await app.post(
            f"/api/v1/projects/{PROJECT}/agent/trigger",
            json={"agent": "reader", "message": "hello"},
            headers=auth_headers,
        )
    assert response.status_code == 200, response.text
    async with async_session_factory() as db:
        run_ids = list((await db.execute(select(Run.id).where(Run.agent == "reader"))).scalars())
    assert len(run_ids) == 1, response.json()
    assert await _shows(run_ids[0]) == [
        (pinned, 1, "shown", None),
        (other, 2, "shown", None),
    ]


async def test_data_note_names_the_shown_log() -> None:
    """The data note's trap for `vault_index_shows`, beside the pushed-lessons one."""
    from hub import data_notes

    headings = [heading for heading, _text in data_notes.TRAPS]
    at = headings.index(data_notes.VAULT_INDEX_TRAP)
    assert headings[at - 1] == data_notes.PUSHED_LESSONS_TRAP
    trap = dict(data_notes.TRAPS)[data_notes.VAULT_INDEX_TRAP]
    for word in (
        "vault_index_shows",
        "index_full",
        "held_out",
        "failed",
        "vault_empty",
        "vault_reads",
    ):
        assert word in trap
    assert data_notes.VAULT_INDEX_TRAP in data_notes.NOTE_TEXT


def test_turn_section_text_matches_the_view_preview():
    """The index view's preview (vaultIndexModel.renderTurnSection) asserts this same text."""
    from hub import vault

    assert "\n".join(
        vault.render_turn_index([{"entry_id": "src-pin", "line": "When editing x.py: P."}])
    ) == (
        "### Knowledge vault\n"
        "- When editing x.py: P. (src-pin)\n"
        "- Search the vault with vault_search, read an entry with vault_read, browse it with vault_map."
    )
