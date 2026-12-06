"""The operator lists lessons by state and retires one (`lessons-are-items-with-a-trigger-scope-and-
life-cycle` FR-10, criterion operator-lists-and-retires; task `lessons-in-the-vault-screen`).

Given a lesson in each of the four states, `GET /vault/lessons?state=` answers only those in that
state, each with its rule, trigger, origin, citations, challenger's reason and repeat builds; `POST
/vault/lessons/{id}/retire` records the operator as who retired it, when and why, and the lesson
stays listed and readable.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hub import lessons, vault

BASE = "/api/v1/projects/proj-test"


def _private() -> Path:
    return vault.default_private_location("proj-test")


def _write(root: Path, rule: str, *, build: str = "build-1", transition: str = "ttr-1") -> str:
    return lessons.write_candidate(
        root,
        _private(),
        rule=rule,
        reason="A reviewer sent it back.",
        cites=[transition, "task-1"],
        origin={
            "kind": "send-back",
            "build": build,
            "task": "task-1",
            "transition": transition,
            "source": None,
        },
        paths=["calc/split.py"],
        reason_classes=["defect"],
        made_by={"job": "send-back-lessons"},
    )["id"]


def _challenge(root: Path, lesson_id: str, verdict: str, reason: str) -> None:
    """The challenger's verdict, recorded as `record_challenge` does without its promotion step."""

    def record(current):
        changed = {
            **current,
            "challenge": {"verdict": verdict, "reason": reason, "model": "m", "at": "2026-12-01"},
        }
        if verdict == "reject":
            changed["state"] = "rejected"
            changed["closed"] = {"by": "challenger", "at": "2026-12-01T00:00:00Z", "reason": reason}
        return changed

    vault.update_lesson(root, _private(), lesson_id, record)


def _four(root: Path) -> dict:
    """A lesson in each state: candidate, promoted (stood and repeated), rejected, retired."""
    ids = {
        "candidate": _write(root, "Check the empty input first."),
        "promoted": _write(root, "Run the migration test before landing.", transition="ttr-2"),
        "rejected": _write(root, "Always use tabs.", transition="ttr-3"),
        "retired": _write(root, "Pin starlette.", transition="ttr-4"),
    }
    _challenge(root, ids["candidate"], "stand", "Specific and cited.")
    _challenge(root, ids["promoted"], "stand", "Repeats a real failure.")
    vault.update_lesson(
        root,
        _private(),
        ids["promoted"],
        lambda b: {
            **b,
            "state": "promoted",
            "repeats": b["repeats"] + [{"build": "build-2", "entry": "src-x", "at": "2026-12-02"}],
        },
    )
    _challenge(root, ids["rejected"], "reject", "A style preference, not a lesson.")
    lessons.retire(root, _private(), ids["retired"], by="revalidation", reason="calc/ is gone")
    return ids


@pytest.mark.asyncio
async def test_lists_by_state(app, auth_headers, tmp_path) -> None:
    ids = _four(tmp_path)
    everything = await app.get(f"{BASE}/vault/lessons", headers=auth_headers)
    assert everything.status_code == 200, everything.text
    assert {one["id"] for one in everything.json()["lessons"]} == set(ids.values())
    for state, lesson_id in ids.items():
        got = await app.get(f"{BASE}/vault/lessons", params={"state": state}, headers=auth_headers)
        assert got.status_code == 200, got.text
        listed = got.json()["lessons"]
        assert [one["id"] for one in listed] == [lesson_id], state
        block = listed[0]["lesson"]
        assert block["state"] == state
        assert block["rule"] and block["trigger"]["paths"] == ["calc/split.py"]
        assert block["origin"]["kind"] == "send-back"
        assert block["cites"][0].startswith("ttr-")
        assert block["challenge"] is None or block["challenge"]["reason"]
    promoted = (
        await app.get(f"{BASE}/vault/lessons", params={"state": "promoted"}, headers=auth_headers)
    ).json()["lessons"][0]["lesson"]
    assert promoted["challenge"]["reason"] == "Repeats a real failure."
    assert [r["build"] for r in promoted["repeats"]] == ["build-1", "build-2"]

    refused = await app.get(f"{BASE}/vault/lessons", params={"state": "open"}, headers=auth_headers)
    assert refused.status_code == 400


@pytest.mark.asyncio
async def test_newest_first_and_archived_left_out(app, auth_headers, tmp_path) -> None:
    older = _write(tmp_path, "The older lesson.")
    newer = _write(tmp_path, "The newer lesson.", transition="ttr-9")
    gone = _write(tmp_path, "Archived as a repeat.", transition="ttr-8")
    vault.archive_source(tmp_path, _private(), gone, actor=vault.OPERATOR)
    got = await app.get(f"{BASE}/vault/lessons", headers=auth_headers)
    assert [one["id"] for one in got.json()["lessons"]] == [newer, older]


@pytest.mark.asyncio
async def test_operator_retires_a_promoted_lesson(app, auth_headers, tmp_path) -> None:
    ids = _four(tmp_path)
    retired = await app.post(
        f"{BASE}/vault/lessons/{ids['promoted']}/retire",
        json={"reason": "  It held only for the old router.  "},
        headers=auth_headers,
    )
    assert retired.status_code == 200, retired.text
    answer = retired.json()
    assert answer["id"] == ids["promoted"]
    assert answer["name"] == "Run the migration test before landing."
    closed = answer["lesson"]["closed"]
    assert answer["lesson"]["state"] == "retired"
    assert closed["by"] == "operator"
    assert closed["reason"] == "It held only for the old router."
    assert closed["at"]

    # Still listed, under retired, and still readable with its whole block.
    listed = (
        await app.get(f"{BASE}/vault/lessons", params={"state": "retired"}, headers=auth_headers)
    ).json()["lessons"]
    assert ids["promoted"] in [one["id"] for one in listed]
    read = await app.get(f"{BASE}/vault/entries/{ids['promoted']}", headers=auth_headers)
    assert read.status_code == 200, read.text
    assert read.json()["lesson"]["closed"]["by"] == "operator"
    assert "Run the migration test" in read.json()["content"]

    again = await app.post(
        f"{BASE}/vault/lessons/{ids['promoted']}/retire",
        json={"reason": "twice"},
        headers=auth_headers,
    )
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_retire_refusals(app, auth_headers, tmp_path) -> None:
    ids = _four(tmp_path)
    blank = await app.post(
        f"{BASE}/vault/lessons/{ids['candidate']}/retire",
        json={"reason": "   "},
        headers=auth_headers,
    )
    assert blank.status_code == 400
    missing = await app.post(
        f"{BASE}/vault/lessons/src-000000000000/retire", json={"reason": "x"}, headers=auth_headers
    )
    assert missing.status_code == 404
    plain = vault.add_source(
        tmp_path,
        _private(),
        name="A call",
        type="document",
        content="Words.\n",
        visibility="tracked",
    )["id"]
    not_a_lesson = await app.post(
        f"{BASE}/vault/lessons/{plain}/retire", json={"reason": "x"}, headers=auth_headers
    )
    assert not_a_lesson.status_code == 404
    unchanged = (
        await app.get(f"{BASE}/vault/lessons", params={"state": "candidate"}, headers=auth_headers)
    ).json()["lessons"]
    assert [one["id"] for one in unchanged] == [ids["candidate"]]
