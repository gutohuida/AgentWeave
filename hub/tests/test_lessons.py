"""Lesson items: their shape, their life cycle and how agents reach them
(`lessons-are-items-with-a-trigger-scope-and-life-cycle`, task `lesson-store-and-search`).

- FR-1 `item-carries-its-fields`: a lesson is a `lesson` vault entry carrying its trigger, rule,
  reason, citations, state, origin and last-validated day; one with no trigger or no citation is
  refused before anything is written.
- FR-7 `promoted-on-recurrence`, `single-send-back-stays-candidate`, `promoted-on-failing-check`:
  the challenge is recorded directly through `lessons.py`; promotion is Hub code (D2, D8).
- FR-3 `no-distillation-of-lessons` is in `test_vault_distillation.py`; FR-12
  `search-defaults-to-promoted` in `test_vault_agent_search.py`.
- FR-12 `no-lesson-in-briefings` (a guard): promoted lessons matching a task's files reach no
  builder or reviewer briefing, pre-mortem prompt or turn context.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hub import lessons, vault
from hub.db.engine import async_session_factory
from hub.db.models import Task, TaskCheckRun, TaskTransition

from .test_vault_readers import AGENT_ACTIONS, _run_headers

PROJECT = "proj-test"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def _private(root: Path) -> Path:
    return root / "private-vault"


def _origin(kind="send-back", *, build="build-1", task=None, transition="ttr-1", source=None):
    return {"kind": kind, "build": build, "task": task, "transition": transition, "source": source}


def _candidate(root: Path, rule="Handle the empty input before splitting.", **overrides):
    fields = {
        "rule": rule,
        "reason": "A reviewer sent split() back for crashing on ''.",
        "cites": ["ttr-1"],
        "origin": _origin(),
        "paths": ["calc/split.py"],
        "reason_classes": ["defect"],
        "example": "if not text: return []",
        "made_by": {"job": "send-back-lessons"},
    }
    fields.update(overrides)
    return lessons.write_candidate(root, _private(root), **fields)


# ---------------------------------------------------------------------------
# FR-1 item-carries-its-fields
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "origin",
    [
        _origin("retrospective", transition=None),
        _origin("send-back", task="task-a"),
        _origin("one-time-pass", build=None, transition=None, source="src-0123456789ab"),
    ],
)
def test_a_candidate_reads_back_with_every_field(tmp_path, origin) -> None:
    written = _candidate(tmp_path, origin=origin, capability="spec/capabilities/calc")
    entry = vault.read_entry(tmp_path, _private(tmp_path), written["id"])

    assert entry["type"] == "lesson"
    block = entry["lesson"]
    assert block["state"] == "candidate"
    assert block["trigger"] == {
        "paths": ["calc/split.py"],
        "capability": "spec/capabilities/calc",
        "reason_classes": ["defect"],
    }
    assert block["rule"] == "Handle the empty input before splitting."
    assert block["reason"].startswith("A reviewer sent split() back")
    assert block["example"] == "if not text: return []"
    assert block["cites"] == ["ttr-1"]
    assert block["origin"]["kind"] == origin["kind"]
    assert block["last_validated"] == datetime.now().date().isoformat()
    assert block["challenge"] is None and block["closed"] is None
    # The origin build counts as the lesson's first build; the one-time pass has none.
    assert lessons.builds(block) == ([origin["build"]] if origin["build"] else [])
    # The rule is in the text, so lexical search finds it.
    assert "Handle the empty input" in entry["content"]
    # Stored as a tracked file under knowledge/, like every other tracked source.
    meta = json.loads(
        (tmp_path / "knowledge" / "sources" / f"{written['id']}.json").read_text(encoding="utf-8")
    )
    assert meta["type"] == "lesson" and meta["lesson"] == block


@pytest.mark.parametrize(
    "overrides, refused",
    [
        ({"paths": [], "reason_classes": [], "capability": None}, "trigger"),
        ({"cites": []}, "citation"),
        ({"rule": "  "}, "rule"),
        ({"reason": ""}, "reason"),
    ],
)
def test_a_lesson_missing_a_field_is_refused_and_nothing_written(
    tmp_path, overrides, refused
) -> None:
    with pytest.raises(vault.VaultError, match=refused):
        _candidate(tmp_path, **overrides)
    assert not (tmp_path / "knowledge" / "sources").exists() or not list(
        (tmp_path / "knowledge" / "sources").glob("*.json")
    )


def test_the_store_itself_refuses_a_lesson_with_no_block_or_a_bad_one(tmp_path) -> None:
    common = {"name": "A lesson", "content": "text\n", "visibility": "tracked"}
    with pytest.raises(vault.VaultError, match="lesson block"):
        vault.add_source(tmp_path, _private(tmp_path), type="lesson", **common)
    block = _candidate(tmp_path)["lesson"]
    with pytest.raises(vault.VaultError, match="citation"):
        vault.add_source(
            tmp_path, _private(tmp_path), type="lesson", lesson={**block, "cites": []}, **common
        )
    with pytest.raises(vault.VaultError, match="Only a lesson"):
        vault.add_source(tmp_path, _private(tmp_path), type="document", lesson=block, **common)


@pytest.mark.asyncio
async def test_vault_read_answers_the_lesson_block(app, auth_headers, tmp_path) -> None:
    """Through the agent's `vault_read` route, as an agent reads it."""
    settings = await app.get(f"/api/v1/projects/{PROJECT}/vault/settings", headers=auth_headers)
    private = Path(settings.json()["effective_private_location"])
    written = lessons.write_candidate(
        tmp_path,
        private,
        rule="Handle the empty input.",
        reason="Sent back twice.",
        cites=["ttr-9"],
        origin=_origin(),
        paths=["calc/split.py"],
        made_by={"job": "send-back-lessons"},
    )
    headers = await _run_headers("run-lesson-read", "reader")
    got = await app.get(f"{AGENT_ACTIONS}/vault/entries/{written['id']}", headers=headers)
    assert got.status_code == 200, got.text
    assert got.json()["type"] == "lesson"
    assert got.json()["lesson"]["trigger"]["paths"] == ["calc/split.py"]
    assert got.json()["lesson"]["cites"] == ["ttr-9"]


# ---------------------------------------------------------------------------
# FR-7: promotion needs evidence
# ---------------------------------------------------------------------------


async def _challenge(root, lesson_id, verdict="stand", reason="Its citations hold."):
    async with async_session_factory() as db:
        return await lessons.record_challenge(
            db, PROJECT, root, _private(root), lesson_id, verdict=verdict, reason=reason, model="m"
        )


async def _repeat(root, lesson_id, build, entry="src-aaaaaaaaaaaa"):
    async with async_session_factory() as db:
        return await lessons.record_repeat(
            db, PROJECT, root, _private(root), lesson_id, build=build, entry=entry
        )


@pytest.mark.asyncio
async def test_single_send_back_stays_candidate(app, tmp_path) -> None:
    lesson_id = _candidate(tmp_path)["id"]
    block = await _challenge(tmp_path, lesson_id)
    assert block["state"] == "candidate"
    assert block["challenge"]["verdict"] == "stand"


@pytest.mark.asyncio
async def test_promoted_on_recurrence(app, tmp_path) -> None:
    lesson_id = _candidate(tmp_path)["id"]
    await _challenge(tmp_path, lesson_id)
    # The same build again is not a second build.
    assert (await _repeat(tmp_path, lesson_id, "build-1"))["state"] == "candidate"
    block = await _repeat(tmp_path, lesson_id, "build-2")
    assert block["state"] == "promoted"
    assert lessons.builds(block) == ["build-1", "build-2"]
    assert block["closed"] is None


@pytest.mark.asyncio
async def test_a_repeat_before_its_challenge_waits_for_it(app, tmp_path) -> None:
    """Promotion needs a candidate the challenger let stand; the challenge then promotes it."""
    lesson_id = _candidate(tmp_path)["id"]
    assert (await _repeat(tmp_path, lesson_id, "build-2"))["state"] == "candidate"
    assert (await _challenge(tmp_path, lesson_id))["state"] == "promoted"


async def _task_with_failed_check(task_id: str, run_id: str, *, approved: bool) -> None:
    async with async_session_factory() as db:
        db.add(Task(id=task_id, project_id=PROJECT, title=task_id, status="approved"))
        await db.commit()
        db.add(
            TaskCheckRun(
                id=run_id,
                project_id=PROJECT,
                task_id=task_id,
                main_sha="a" * 40,
                target_shas=["b" * 40],
                merged_sha="c" * 40,
                state="failed",
                results=[],
                started_at=T0,
                ended_at=T0 + timedelta(minutes=1),
            )
        )
        if approved:
            db.add(
                TaskTransition(
                    id=f"ttr-approve-{task_id}",
                    project_id=PROJECT,
                    task_id=task_id,
                    from_status="under_review",
                    to_status="approved",
                    actor_kind="run",
                    created_at=T0 + timedelta(minutes=30),
                )
            )
        await db.commit()


@pytest.mark.asyncio
async def test_promoted_on_failing_check(app, tmp_path) -> None:
    await _task_with_failed_check("task-origin", "chk-origin00001", approved=True)
    await _task_with_failed_check("task-other", "chk-other000001", approved=True)
    on_origin = _candidate(
        tmp_path,
        cites=["chk-origin00001", "ttr-1"],
        origin=_origin(task="task-origin"),
    )["id"]
    elsewhere = _candidate(
        tmp_path,
        rule="Check the other thing.",
        cites=["chk-other000001"],
        origin=_origin(task="task-origin"),
    )["id"]

    assert (await _challenge(tmp_path, on_origin))["state"] == "promoted"
    assert (await _challenge(tmp_path, elsewhere))["state"] == "candidate"


@pytest.mark.asyncio
async def test_a_failed_check_not_followed_by_approval_promotes_nothing(app, tmp_path) -> None:
    await _task_with_failed_check("task-open", "chk-open0000001", approved=False)
    lesson_id = _candidate(tmp_path, cites=["chk-open0000001"], origin=_origin(task="task-open"))[
        "id"
    ]
    assert (await _challenge(tmp_path, lesson_id))["state"] == "candidate"


@pytest.mark.asyncio
async def test_a_rejected_candidate_keeps_its_reason_and_is_never_promoted(app, tmp_path) -> None:
    lesson_id = _candidate(tmp_path)["id"]
    block = await _challenge(tmp_path, lesson_id, "reject", "ttr-1 does not exist.")
    assert block["state"] == "rejected"
    assert block["closed"]["by"] == "challenger"
    assert block["closed"]["reason"] == "ttr-1 does not exist."
    with pytest.raises(vault.VaultError) as refused:
        await _repeat(tmp_path, lesson_id, "build-2")
    assert refused.value.status == 409
    assert lessons.read(tmp_path, _private(tmp_path), lesson_id)["state"] == "rejected"


@pytest.mark.asyncio
async def test_the_challenger_cannot_promote(app, tmp_path) -> None:
    lesson_id = _candidate(tmp_path)["id"]
    with pytest.raises(vault.VaultError, match="reject or stand"):
        await _challenge(tmp_path, lesson_id, "promote")
    assert lessons.read(tmp_path, _private(tmp_path), lesson_id)["state"] == "candidate"


@pytest.mark.asyncio
async def test_a_failed_later_challenge_retires_a_promoted_lesson(app, tmp_path) -> None:
    lesson_id = _candidate(tmp_path)["id"]
    await _challenge(tmp_path, lesson_id)
    await _repeat(tmp_path, lesson_id, "build-2")
    block = await _challenge(tmp_path, lesson_id, "reject", "The rule overreaches.")
    assert block["state"] == "retired" and block["closed"]["by"] == "challenger"


def test_retire_and_revalidate(tmp_path) -> None:
    root, private = tmp_path, _private(tmp_path)
    kept = _candidate(root)["id"]
    gone = _candidate(root, rule="Another rule.")["id"]

    assert lessons.revalidate(root, private, kept, today="2026-12-24")["last_validated"] == (
        "2026-12-24"
    )
    block = lessons.revalidate(root, private, gone, gone="calc/split.py is gone from main.")
    assert block["state"] == "retired"
    assert block["closed"]["by"] == "revalidation"
    assert block["closed"]["reason"] == "calc/split.py is gone from main."

    block = lessons.retire(root, private, kept, by="operator", reason="Wrong.")
    assert block["state"] == "retired" and block["closed"]["by"] == "operator"
    with pytest.raises(vault.VaultError) as again:
        lessons.retire(root, private, kept, by="operator", reason="Again.")
    assert again.value.status == 409
    # Retired lessons stay readable.
    assert vault.read_entry(root, private, kept)["lesson"]["state"] == "retired"
    with pytest.raises(vault.VaultError) as unknown:
        lessons.retire(root, private, "src-000000000000", by="operator", reason="x")
    assert unknown.value.status == 404


# ---------------------------------------------------------------------------
# FR-12 no-lesson-in-briefings (a guard)
# ---------------------------------------------------------------------------

LESSON_RULE = "Zebra rule: always guard the empty frobnicate input."


def _promoted_lesson(root: Path, private: Path) -> str:
    written = lessons.write_candidate(
        root,
        private,
        rule=LESSON_RULE,
        reason="It was sent back.",
        cites=["ttr-1"],
        origin=_origin(),
        paths=["calc/split.py"],
        made_by={"job": "send-back-lessons"},
    )
    vault.update_lesson(root, private, written["id"], lambda b: {**b, "state": "promoted"})
    return written["id"]


@pytest.mark.asyncio
async def test_no_lesson_reaches_a_briefing_a_pre_mortem_or_the_turn_context(
    app, auth_headers, add_agent, tmp_path
) -> None:
    from hub import pre_mortem

    from .test_copilot_context_split import _fixture, _render

    settings = await app.get(f"/api/v1/projects/{PROJECT}/vault/settings", headers=auth_headers)
    private = Path(settings.json()["effective_private_location"])
    lesson_id = _promoted_lesson(tmp_path, private)
    # It is there to be found: a search finds it.
    assert [h["id"] for h in vault.search_entries(tmp_path, private, "zebra")["hits"]] == [
        lesson_id
    ]

    # The builder and reviewer briefings now carry matching lessons on purpose: that is
    # `each-task-s-briefing-carries-the-few-items-that-matter` FR-4 and FR-7, tested in
    # `test_context_pack.py`. The pre-mortem's passes now carry matching lessons on purpose too
    # (`the-pre-mortem-is-grounded-in-this-project-s-past-failures` FR-2, FR-3, tested in
    # `test_pre_mortem_history.py`): the build pass matches this lesson on its task's file, and the
    # requirements pass, which matches on capability alone, still carries none. The turn context's
    # vault section now lists promoted lessons with their ids (`every-turn-carries-a-small-vault-
    # index` FR-1, retiring the 2026-10-09 rule that it name no entry; tested in
    # `test_vault_turn_index.py`).
    from hub import pre_mortem_history

    payload = {
        "title": "Split handles empty input",
        "tasks": [{"key": "fix-split", "title": "Fix split", "files": ["calc/split.py"]}],
    }
    prompts: dict[str, str] = {}
    for pass_ in pre_mortem.PASSES:
        async with async_session_factory() as db:
            history = await pre_mortem_history.assemble(
                db, PROJECT, "doc-split", payload, pass_ == pre_mortem.BUILD
            )
        prompts[pass_] = pre_mortem.prompt_for(
            pass_, pre_mortem.pass_input(pass_, payload, {}, history)
        )
    assert lesson_id not in prompts["requirements"] and "Zebra rule" not in prompts["requirements"]
    assert lesson_id in prompts["build"] and "Zebra rule" in prompts["build"]

    await _fixture(app, auth_headers, add_agent)
    turn = (await _render())["context"]
    section = turn[turn.index("### Knowledge vault") :].split(chr(10) * 2)[0]
    assert f"({lesson_id})" in section and "Zebra rule" in section
    assert turn.count(lesson_id) == 1
