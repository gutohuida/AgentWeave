"""The vault index's size, the operator's pins and kept-out lessons (`every-turn-carries-a-small-
vault-index`, task pins-and-size: FR-3, FR-13, FR-15, FR-16, FR-17, FR-18, FR-19, FR-21).

Real routes on the operator plane, real lesson files under the test project's directory. The turn
renderer is the next task's; these tests read the index the route answers, which is the one
selection that renderer reads (algorithm 'index selection').
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

from sqlalchemy import select

from hub import context_pack, lessons, mcp_server, vault, vault_pins
from hub.agent_auth import hash_run_token
from hub.db.engine import async_session_factory
from hub.db.models import Agent, Run, Task, VaultIndexHold, VaultIndexPin

PROJECT = "proj-test"
BASE = f"/api/v1/projects/{PROJECT}/vault"
INDEX = f"{BASE}/index"


def _private() -> Path:
    return vault.default_private_location(PROJECT)


def _at(days_ago: float) -> str:
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return when.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _lesson(
    root: Path,
    rule: str,
    *,
    state: str = "promoted",
    paths=("calc/split.py",),
    capability=None,
    reason_classes=(),
    helped_builds: int = 0,
) -> str:
    """A lesson in *state*, named by builders in *helped_builds* builds today (its score)."""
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
    helped = [
        {"build": f"build-{n}", "task": "task-1", "run": "run-1", "at": _at(0)}
        for n in range(helped_builds)
    ]

    def change(block):
        return {
            **block,
            "state": state,
            "challenge": {"verdict": "stand", "reason": "r", "model": "m", "at": "x"},
            "helped": helped,
        }

    vault.update_lesson(root, _private(), written["id"], change)
    return written["id"]


def _promoted(root: Path, n: int) -> List[str]:
    return [_lesson(root, f"Rule number {i}.") for i in range(n)]


async def _pin(app, headers, entry_id: str):
    return await app.post(f"{INDEX}/pins", json={"entry_id": entry_id}, headers=headers)


async def _hold(app, headers, entry_id: str):
    return await app.post(f"{INDEX}/holds", json={"entry_id": entry_id}, headers=headers)


async def _size(app, headers, size):
    return await app.put(f"{INDEX}/size", json={"size": size}, headers=headers)


async def _index(app, headers) -> dict:
    got = await app.get(INDEX, headers=headers)
    assert got.status_code == 200, got.text
    return got.json()


async def _rows():
    async with async_session_factory() as db:
        pins = (
            await db.execute(select(VaultIndexPin.entry_id).order_by(VaultIndexPin.position))
        ).scalars()
        holds = (await db.execute(select(VaultIndexHold.entry_id))).scalars()
        return list(pins), sorted(holds)


def _ids(items) -> List[str]:
    return [one["entry_id"] for one in items]


# --------------------------------------------------------------------------- FR-13, FR-16


async def test_index_size_choices(app, auth_headers, tmp_path) -> None:
    """size-choices: Small (3), Medium (7), Large (16), Medium by default; a write of 5 refused."""
    settings = await app.get(f"{BASE}/settings", headers=auth_headers)
    assert settings.status_code == 200, settings.text
    assert settings.json()["index_size"] == "medium"
    assert settings.json()["index_sizes"] == [
        {"size": "small", "label": "Small", "lessons": 3},
        {"size": "medium", "label": "Medium", "lessons": 7},
        {"size": "large", "label": "Large", "lessons": 16},
    ]
    body = await _index(app, auth_headers)
    assert (body["size"], body["capacity"], body["room"]) == ("medium", 7, 7)

    for wrong in (5, "5", "huge", None):
        refused = await _size(app, auth_headers, wrong)
        assert refused.status_code == 422, (wrong, refused.text)
        assert refused.json()["detail"]["code"] == "index_size_invalid"
    through_settings = await app.put(
        f"{BASE}/settings", json={"index_size": 5}, headers=auth_headers
    )
    assert through_settings.status_code == 422
    assert through_settings.json()["detail"]["code"] == "index_size_invalid"
    assert (await _index(app, auth_headers))["size"] == "medium"

    chosen = await _size(app, auth_headers, "large")
    assert chosen.status_code == 200, chosen.text
    assert (chosen.json()["size"], chosen.json()["capacity"]) == ("large", 16)
    settings = await app.put(f"{BASE}/settings", json={"index_size": "small"}, headers=auth_headers)
    assert settings.status_code == 200, settings.text
    assert settings.json()["index_size"] == "small"
    assert (await _index(app, auth_headers))["capacity"] == 3


async def test_lowering_below_pins_refused(app, auth_headers, tmp_path) -> None:
    """lowering-refused: 5 pins at Medium; choosing Small is refused naming 5, size stays."""
    for entry_id in _promoted(tmp_path, 5):
        assert (await _pin(app, auth_headers, entry_id)).status_code == 200
    refused = await _size(app, auth_headers, "small")
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "pins_exceed_size"
    assert detail["pinned"] == 5
    assert "5 lessons are pinned" in detail["message"]
    assert "unpinned first" in detail["message"]
    assert (await _index(app, auth_headers))["size"] == "medium"
    assert (await app.get(f"{BASE}/settings", headers=auth_headers)).json()["index_size"] == (
        "medium"
    )


# --------------------------------------------------------------------------- FR-3


async def test_agent_credential_refused(app, auth_headers, tmp_path) -> None:
    """agent-cannot-pin: a run's credential is refused on every index route, nothing changes, and
    no agent tool offers pinning or keeping out."""
    pinned, held, other = _promoted(tmp_path, 3)
    assert (await _pin(app, auth_headers, pinned)).status_code == 200
    assert (await _hold(app, auth_headers, held)).status_code == 200
    async with async_session_factory() as db:
        db.add(Agent(id="ag-pin", project_id=PROJECT, name="builder"))
        db.add(
            Run(
                id="run-pin",
                project_id=PROJECT,
                agent="builder",
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token("aw_run_pin-secret"),
            )
        )
        await db.commit()
    agent = {"Authorization": "Bearer aw_run_pin-secret"}
    before = await _rows()
    calls = [
        app.get(INDEX, headers=agent),
        _pin(app, agent, other),
        app.delete(f"{INDEX}/pins/{pinned}", headers=agent),
        _hold(app, agent, other),
        app.delete(f"{INDEX}/holds/{held}", headers=agent),
        _size(app, agent, "small"),
    ]
    for call in calls:
        answer = await call
        assert answer.status_code == 403, answer.text
        assert answer.json()["detail"]["code"] == "operator_only"
    assert await _rows() == before

    tools = {tool.name for tool in await mcp_server.mcp.list_tools()}
    offering = [t for t in tools if "pin" in t or "hold" in t or "keep" in t or "index" in t]
    assert offering == [], offering


async def test_pin_then_unpin(app, auth_headers, tmp_path) -> None:
    """operator-pins-and-unpins: a pinned lesson comes first, above a higher-scored one; after
    unpinning it is not pinned."""
    high = _lesson(tmp_path, "The most used rule.", helped_builds=3)
    low = _lesson(tmp_path, "A rule used once.", helped_builds=1)
    assert _ids((await _index(app, auth_headers))["ranked"]) == [high, low]
    pinned = await _pin(app, auth_headers, low)
    assert pinned.status_code == 200, pinned.text
    assert _ids(pinned.json()["pinned"]) == [low]
    assert _ids(pinned.json()["ranked"]) == [high]
    assert _ids((await _index(app, auth_headers))["pinned"]) == [low]

    unpinned = await app.delete(f"{INDEX}/pins/{low}", headers=auth_headers)
    assert unpinned.status_code == 200, unpinned.text
    assert unpinned.json()["pinned"] == []
    assert _ids(unpinned.json()["ranked"]) == [high, low]
    again = await app.delete(f"{INDEX}/pins/{low}", headers=auth_headers)
    assert again.status_code == 404
    assert again.json()["detail"]["code"] == "not_pinned"


# --------------------------------------------------------------------------- FR-19


async def test_only_promoted_lessons_pin(app, auth_headers, tmp_path) -> None:
    """non-lesson-pin-refused: a document source, a fact and a candidate lesson are each refused
    naming why; the pin list is unchanged."""
    added = await app.post(
        f"{BASE}/sources",
        json={"name": "Notes", "type": "document", "content": "Some notes."},
        headers=auth_headers,
    )
    assert added.status_code == 201, added.text
    document = added.json()["id"]
    fact = vault.add_fact(
        tmp_path,
        _private(),
        claim="Some notes exist.",
        citations=[{"source": document, "quote": "Some notes.", "line_start": 1, "line_end": 1}],
        visibility="tracked",
        made_by={"job": "t"},
    )["id"]
    candidate = _lesson(tmp_path, "Not yet promoted.", state="candidate")
    retired = _lesson(tmp_path, "Retired already.", state="retired")

    expected = {
        document: ("not_a_lesson", 422, "document"),
        fact: ("not_a_lesson", 422, "fact"),
        candidate: ("not_promoted", 422, "candidate"),
        retired: ("not_promoted", 422, "retired"),
    }
    for entry_id, (code, status, why) in expected.items():
        for refused in (
            await _pin(app, auth_headers, entry_id),
            await _hold(app, auth_headers, entry_id),
        ):
            assert refused.status_code == status, (entry_id, refused.text)
            detail = refused.json()["detail"]
            assert detail["code"] == code
            assert why in detail["message"]
    unknown = await _pin(app, auth_headers, "src-000000000000")
    assert unknown.status_code == 404
    assert await _rows() == ([], [])


# --------------------------------------------------------------------------- FR-17, FR-15


async def test_lesson_pin_uses_its_own_line(app, auth_headers, tmp_path) -> None:
    """lesson-pin-needs-no-text: with 2 pins at Medium, the line shown before pinning is the line
    the pin answers, the turn's text carries it with its id, and 5 more can be pinned."""
    first, second = _promoted(tmp_path, 2)
    lesson = _lesson(
        tmp_path,
        "Run the migration-head tests.",
        paths=("hub/hub/db/models.py",),
        reason_classes=("evidence-only",),
    )
    for entry_id in (first, second):
        assert (await _pin(app, auth_headers, entry_id)).status_code == 200
    before = await _index(app, auth_headers)
    assert before["room"] == 5
    shown = next(one for one in before["ranked"] if one["entry_id"] == lesson)
    assert shown["line"] == (
        "When editing hub/hub/db/models.py, or after an 'evidence-only' send-back: "
        "Run the migration-head tests."
    )
    pinned = await _pin(app, auth_headers, lesson)
    assert pinned.status_code == 200, pinned.text
    after = pinned.json()
    assert after["pinned"][-1] == {"entry_id": lesson, "line": shown["line"]}
    assert after["room"] == 4
    assert vault_pins.turn_line(shown["line"], lesson) == f"- {shown['line']} ({lesson})"


async def test_pin_when_full_is_refused(app, auth_headers, tmp_path) -> None:
    """full-refused: 3 pins at Small; a fourth is refused saying it is full at 3."""
    assert (await _size(app, auth_headers, "small")).status_code == 200
    *three, fourth = _promoted(tmp_path, 4)
    for entry_id in three:
        assert (await _pin(app, auth_headers, entry_id)).status_code == 200
    assert (await _index(app, auth_headers))["room"] == 0
    refused = await _pin(app, auth_headers, fourth)
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "index_full"
    assert "full at 3 lessons" in detail["message"]
    assert (await _rows())[0] == three


# --------------------------------------------------------------------------- FR-18


async def test_retired_or_archived_pin_removed(app, auth_headers, tmp_path) -> None:
    """retired-pin-removed: the challenger retires one pinned lesson and the kept-out one, the
    operator archives the other pinned one; none is in the index or the lists, two places free."""
    one, two, kept = _promoted(tmp_path, 3)
    for entry_id in (one, two):
        assert (await _pin(app, auth_headers, entry_id)).status_code == 200
    assert (await _hold(app, auth_headers, kept)).status_code == 200
    assert (await _index(app, auth_headers))["room"] == 5

    async with async_session_factory() as db:
        for entry_id in (one, kept):
            await lessons.record_challenge(
                db,
                PROJECT,
                tmp_path,
                _private(),
                entry_id,
                verdict="reject",
                reason="It no longer holds.",
                model="m",
            )
        await db.commit()
    archived = await app.post(f"{BASE}/sources/{two}/archive", headers=auth_headers)
    assert archived.status_code == 200, archived.text

    assert await _rows() == ([], [])
    body = await _index(app, auth_headers)
    listed = {
        i for part in ("pinned", "ranked", "did_not_fit", "held_out") for i in _ids(body[part])
    }
    assert listed.isdisjoint({one, two, kept})
    assert body["room"] == 7


async def test_retired_by_operator_and_on_disk_both_free_the_pin(
    app, auth_headers, tmp_path
) -> None:
    """The operator's retire route deletes the row; a state change made on the files alone (as
    revalidation does) is dropped at the next read."""
    by_route, on_disk = _promoted(tmp_path, 2)
    for entry_id in (by_route, on_disk):
        assert (await _pin(app, auth_headers, entry_id)).status_code == 200
    retired = await app.post(
        f"{BASE}/lessons/{by_route}/retire", json={"reason": "Gone."}, headers=auth_headers
    )
    assert retired.status_code == 200, retired.text
    assert (await _rows())[0] == [on_disk]
    lessons.revalidate(tmp_path, _private(), on_disk, gone="calc/ is gone")
    assert (await _index(app, auth_headers))["pinned"] == []
    assert await _rows() == ([], [])


# --------------------------------------------------------------------------- FR-21


async def test_kept_out_lesson_leaves_only_the_index(app, auth_headers, tmp_path) -> None:
    """kept-out-leaves-index: at Small with X highest, keeping X out lists Y and Z only; X stays
    promoted and matched by the context pack; pinning X is refused held_out; let back in, X is
    first again."""
    assert (await _size(app, auth_headers, "small")).status_code == 200
    x = _lesson(tmp_path, "X: the most used rule.", helped_builds=3)
    y = _lesson(tmp_path, "Y: used twice.", helped_builds=2)
    z = _lesson(tmp_path, "Z: used once.", helped_builds=1)
    assert _ids((await _index(app, auth_headers))["ranked"]) == [x, y, z]

    held = await _hold(app, auth_headers, x)
    assert held.status_code == 200, held.text
    assert _ids(held.json()["ranked"]) == [y, z]
    assert _ids(held.json()["held_out"]) == [x]
    assert held.json()["held_out"][0]["score"] == 3.0
    assert held.json()["room"] == 3
    assert lessons.read(tmp_path, _private(), x)["state"] == "promoted"

    async with async_session_factory() as db:
        task = Task(
            id="task-kept",
            project_id=PROJECT,
            title="t",
            status="assigned",
            declared_files=["calc/split.py"],
        )
        db.add(task)
        await db.commit()
        pack = await context_pack.build_pack(db, PROJECT, tmp_path, _private(), task)
    assert x in [item.lesson_id for item in pack.lessons]

    refused = await _pin(app, auth_headers, x)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == {
        "code": "held_out",
        "message": "this lesson is kept out of the index; let it back in first.",
    }

    back = await app.delete(f"{INDEX}/holds/{x}", headers=auth_headers)
    assert back.status_code == 200, back.text
    assert _ids(back.json()["ranked"]) == [x, y, z]
    assert back.json()["held_out"] == []


async def test_pinned_lesson_cannot_be_kept_out(app, auth_headers, tmp_path) -> None:
    """pinned-cannot-be-kept-out: refused with pinned, saying to unpin it first; it stays pinned."""
    (lesson,) = _promoted(tmp_path, 1)
    assert (await _pin(app, auth_headers, lesson)).status_code == 200
    refused = await _hold(app, auth_headers, lesson)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == {
        "code": "pinned",
        "message": "this lesson is pinned; unpin it first.",
    }
    assert await _rows() == ([lesson], [])


# --------------------------------------------------------------------------- the line and score


def test_lesson_line_composes_every_trigger() -> None:
    """Algorithm 'lesson line': paths, capability and reason classes in that order."""

    def line(**trigger):
        block = {"rule": "Do it.", "trigger": {"paths": [], "capability": None, **trigger}}
        return vault_pins.lesson_line(block)

    assert line(paths=["a.py"]) == "When editing a.py: Do it."
    assert line(capability="spec/capabilities/x/spec.json") == (
        "When working on spec/capabilities/x/spec.json: Do it."
    )
    assert line(reason_classes=["defect"]) == "After a 'defect' send-back: Do it."
    assert line(reason_classes=["evidence-only", "flaky"]) == (
        "After an 'evidence-only' or 'flaky' send-back: Do it."
    )
    assert line(paths=["a.py", "b.py"], capability="cap", reason_classes=["defect"]) == (
        "When editing a.py or b.py, working on cap, or after a 'defect' send-back: Do it."
    )
    assert line(paths=["a", "b", "c", "d", "e"]) == "When editing a, b, c or 2 more: Do it."
    assert line(paths=["a"], capability="cap") == "When editing a, or working on cap: Do it."
    assert vault_pins.lesson_line({"rule": "Alone.", "trigger": {}}) == "Alone."


def test_use_score_decays_and_ignores_reads() -> None:
    """Algorithm 'lesson use score': 0.5 ** (days ÷ 30) per distinct build."""
    now = datetime(2026, 12, 7, tzinfo=timezone.utc)

    def at(days):
        return (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    old = {"helped": [{"build": f"b{i}", "at": at(120)} for i in range(5)], "repeats": []}
    new = {"helped": [{"build": "n", "at": at(0)}], "repeats": []}
    revived = {**old, "repeats": [{"build": "r", "at": at(0)}]}
    scores = [vault_pins.use_score(b, now) for b in (old, new, revived)]
    assert [round(s, 1) for s in scores] == [0.3, 1.0, 1.3]
    same_build_twice = {"helped": [{"build": "n", "at": at(0)}, {"build": "n", "at": at(0)}]}
    assert vault_pins.use_score(same_build_twice, now) == 1.0
    assert vault_pins.use_score({"helped": [], "repeats": []}, now) == 0.0


def test_tool_line_is_the_contracts() -> None:
    assert vault_pins.TOOL_LINE == (
        "Search the vault with vault_search, read an entry with vault_read, browse it with "
        "vault_map."
    )


async def test_pins_keep_pin_order(app, auth_headers, tmp_path) -> None:
    a, b = _promoted(tmp_path, 2)
    for entry_id in (b, a):
        assert (await _pin(app, auth_headers, entry_id)).status_code == 200
    assert _ids((await _index(app, auth_headers))["pinned"]) == [b, a]
