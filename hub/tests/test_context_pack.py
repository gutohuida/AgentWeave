"""Each task's briefing carries the few items that matter
(`each-task-s-briefing-carries-the-few-items-that-matter`).

Task `pack-selection-and-log`: the lesson matcher, its ranking and the push log, called directly on
`hub.context_pack` (FR-1, FR-2, FR-3, FR-5, FR-8, FR-11). Lessons are real vault entries written by
`lessons.write_candidate` and moved through `vault.update_lesson`; tasks, send-backs and documents
are real rows, and a document's payload is a real file in the project's workspace (which the suite
resolves to the test's `tmp_path`). Task `briefings-carry-the-pack` adds the briefing-level tests
through real firings.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional

import pytest
from sqlalchemy import select

from hub import context_pack, lessons, vault
from hub.db.engine import async_session_factory
from hub.db.models import ContextPush, SpecDocument, Task, TaskTransition

pytestmark = pytest.mark.asyncio

PROJECT = "proj-test"
BETA = "hub/hub/alpha/beta.py"
KNOWLEDGE_VAULT = "spec/capabilities/knowledge-vault/spec.json"


def _private(root: Path) -> Path:
    return root / "private-vault"


def _lesson(
    root: Path,
    *,
    state: str = "candidate",
    verdict: Optional[str] = "stand",
    paths=(),
    capability=None,
    reason_classes=(),
    rule: str = "Guard the empty input.",
    reason: str = "It was sent back for crashing on ''.",
    last_validated: str = "2026-12-01",
) -> str:
    written = lessons.write_candidate(
        root,
        _private(root),
        rule=rule,
        reason=reason,
        cites=["ttr-1"],
        origin={"kind": "send-back", "build": None, "task": None, "transition": "ttr-1"},
        paths=list(paths),
        capability=capability,
        reason_classes=list(reason_classes),
        made_by={"job": "send-back-lessons"},
    )
    challenge = {"verdict": verdict, "reason": "r", "model": "m", "at": "x"} if verdict else None

    def change(block):
        return {**block, "state": state, "challenge": challenge, "last_validated": last_validated}

    vault.update_lesson(root, _private(root), written["id"], change)
    return written["id"]


async def _task(
    task_id: str,
    *,
    files: List[str] = (),
    document: Optional[dict] = None,
    root: Optional[Path] = None,
) -> Task:
    async with async_session_factory() as db:
        task = Task(
            id=task_id,
            project_id=PROJECT,
            title=task_id,
            status="assigned",
            declared_files=list(files),
        )
        if document is not None:
            path = f"spec/changes/{task_id}/spec.json"
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(document), encoding="utf-8")
            db.add(
                SpecDocument(
                    id=f"doc-{task_id}",
                    project_id=PROJECT,
                    path=path,
                    title=task_id,
                    phase="approved",
                    kind="change-spec",
                )
            )
            await db.flush()
            task.spec_document_id = f"doc-{task_id}"
            task.spec_task_key = "only"
        db.add(task)
        await db.commit()
        await db.refresh(task)
        return task


async def _send_back(task_id: str, reason_class: str, n: int = 1) -> None:
    async with async_session_factory() as db:
        db.add(
            TaskTransition(
                id=f"ttr-back-{task_id}-{n}",
                project_id=PROJECT,
                task_id=task_id,
                from_status="under_review",
                to_status="revision_needed",
                actor_kind="run",
                reason_class=reason_class,
                reason="It came back.",
            )
        )
        await db.commit()


async def _brief(root: Path, task: Task, entry_id: str, *, record: bool = True):
    """Select the pack for a build run, render it and log it against *entry_id*, as a composer
    does."""
    async with async_session_factory() as db:
        task = await db.get(Task, task.id)
        pack = await context_pack.build_pack(db, PROJECT, root, _private(root), task)
        if record:
            await context_pack.record(db, PROJECT, entry_id, task.id, "build", pack)
            await db.commit()
    return pack, "\n".join(context_pack.briefing_lines(pack))


async def _rows(entry_id: Optional[str] = None, run_id: Optional[str] = None) -> List[ContextPush]:
    async with async_session_factory() as db:
        query = select(ContextPush).order_by(ContextPush.sequence)
        if entry_id is not None:
            query = query.where(ContextPush.entry_id == entry_id)
        if run_id is not None:
            query = query.where(ContextPush.run_id == run_id)
        return list((await db.execute(query)).scalars().all())


def _ids_in(section: str, ids: List[str]) -> List[str]:
    """The ids of *ids* the section lists, in the order it lists them."""
    return sorted((i for i in ids if i in section), key=section.index)


# ---------------------------------------------------------------------------
# FR-1 lessons-matched-to-the-run
# ---------------------------------------------------------------------------


async def test_path_trigger_matches_declared_file(app, tmp_path) -> None:
    lesson = _lesson(tmp_path, paths=["hub/hub/alpha/**"])
    task = await _task("task-path", files=[BETA])

    pack, section = await _brief(tmp_path, task, "ent-path")

    assert section.startswith(context_pack.SECTION_HEADING)
    assert lesson in section
    line = next(line for line in section.splitlines() if "Shown because it matches" in line)
    assert BETA in line
    assert pack.lessons[0].matched == ["path"]


async def test_path_trigger_matches_a_directory_either_way() -> None:
    assert context_pack.path_matches("hub/hub/alpha/**", BETA)
    assert context_pack.path_matches("hub/hub/alpha/", BETA)
    assert context_pack.path_matches("hub/hub/alpha", BETA)
    assert context_pack.path_matches(BETA, "hub/hub/")
    assert context_pack.path_matches("hub/hub/alpha/**", "hub/hub/")
    assert context_pack.path_matches("**/beta.py", BETA)
    assert context_pack.path_matches("hub/hub/*/beta.py", BETA)
    assert not context_pack.path_matches("hub/hub/*.py", BETA)
    assert not context_pack.path_matches("docs/**", BETA)
    assert not context_pack.path_matches("hub/hub/alph", BETA)


async def test_capability_trigger_matches_document(app, tmp_path) -> None:
    lesson = _lesson(tmp_path, capability=KNOWLEDGE_VAULT)
    document = {
        "tasks": [{"key": "only", "title": "Do it"}],
        "capabilities": {"changes": [KNOWLEDGE_VAULT]},
    }
    task = await _task("task-cap", document=document, root=tmp_path)

    _pack, section = await _brief(tmp_path, task, "ent-cap")

    assert lesson in section
    line = next(line for line in section.splitlines() if "Shown because it matches" in line)
    assert KNOWLEDGE_VAULT in line


async def test_document_declared_files_reach_the_matcher(app, tmp_path) -> None:
    """A task whose declared files are only in its document's payload still matches on them."""
    lesson = _lesson(tmp_path, paths=["hub/hub/alpha/**"])
    document = {"tasks": [{"key": "only", "title": "Do it", "files": [BETA]}]}
    task = await _task("task-docfiles", document=document, root=tmp_path)

    _pack, section = await _brief(tmp_path, task, "ent-docfiles")

    assert lesson in section and BETA in section


async def test_reason_class_matches_only_on_rebuild(app, tmp_path) -> None:
    lesson = _lesson(tmp_path, reason_classes=["broken-check"])
    task = await _task("task-rc", files=["unrelated/file.py"])

    _first, first = await _brief(tmp_path, task, "ent-rc-1")
    await _send_back(task.id, "broken-check")
    rebuild, second = await _brief(tmp_path, task, "ent-rc-2")

    assert context_pack.SECTION_HEADING not in first and first == ""
    assert lesson in second
    line = next(line for line in second.splitlines() if "Shown because it matches" in line)
    assert "'broken-check'" in line
    assert rebuild.lessons[0].matched == ["reason_class"]


async def test_unrelated_lesson_not_shown(app, tmp_path) -> None:
    _lesson(
        tmp_path,
        state="promoted",
        paths=["docs/**"],
        capability="spec/capabilities/other/spec.json",
        reason_classes=["flaky"],
    )
    task = await _task("task-unrelated", files=[BETA])

    pack, section = await _brief(tmp_path, task, "ent-unrelated")

    assert section == ""
    assert pack.none_reason == "nothing_matched"
    [row] = await _rows("ent-unrelated")
    assert (row.outcome, row.reason, row.lesson_id) == ("none", "nothing_matched", None)


async def test_shown_again_after_send_back(app, tmp_path) -> None:
    lesson = _lesson(tmp_path, paths=[BETA])
    task = await _task("task-again", files=[BETA])

    first, first_text = await _brief(tmp_path, task, "ent-again-1")
    await _send_back(task.id, "defect")
    second, second_text = await _brief(tmp_path, task, "ent-again-2")

    assert first.lessons[0].shown_again is False and "Shown again" not in first_text
    assert second.lessons[0].lesson_id == lesson and second.lessons[0].shown_again is True
    line = next(line for line in second_text.splitlines() if "Shown again" in line)
    assert "defect" in line
    [row] = [r for r in await _rows("ent-again-2") if r.outcome == "pushed"]
    assert row.shown_again is True


# ---------------------------------------------------------------------------
# FR-2 only-promoted-or-stood-lessons
# ---------------------------------------------------------------------------


async def test_ineligible_states_never_pushed(app, tmp_path) -> None:
    promoted = _lesson(tmp_path, state="promoted", paths=[BETA])
    stood = _lesson(tmp_path, paths=[BETA])
    unchallenged = _lesson(tmp_path, verdict=None, paths=[BETA])
    rejected = _lesson(tmp_path, state="rejected", verdict="reject", paths=[BETA])
    retired = _lesson(tmp_path, state="retired", verdict="reject", paths=[BETA])
    task = await _task("task-states", files=[BETA])

    _pack, section = await _brief(tmp_path, task, "ent-states")

    every = [promoted, stood, unchallenged, rejected, retired]
    assert _ids_in(section, every) == [promoted, stood]
    skipped = {r.lesson_id: r.reason for r in await _rows("ent-states") if r.outcome == "skipped"}
    assert skipped == {unchallenged: "unchallenged", rejected: "rejected", retired: "retired"}
    # Only the candidate is labelled as one.
    assert f"**{stood}** (candidate)" in section
    assert f"**{promoted}** (candidate)" not in section


async def test_everything_ineligible_says_so(app, tmp_path) -> None:
    unchallenged = _lesson(tmp_path, verdict=None, paths=[BETA])
    task = await _task("task-allin", files=[BETA])

    pack, section = await _brief(tmp_path, task, "ent-allin")

    assert section == "" and pack.none_reason == "all_ineligible"
    rows = await _rows("ent-allin")
    assert [(r.outcome, r.lesson_id, r.reason) for r in rows] == [
        ("skipped", unchallenged, "unchallenged"),
        ("none", None, "all_ineligible"),
    ]


async def test_an_archived_lesson_is_not_considered(app, tmp_path) -> None:
    lesson = _lesson(tmp_path, paths=[BETA])
    vault.archive_source(tmp_path, _private(tmp_path), lesson, actor=vault.OPERATOR)
    task = await _task("task-archived", files=[BETA])

    pack, section = await _brief(tmp_path, task, "ent-archived")

    assert section == "" and pack.none_reason == "nothing_matched"


# ---------------------------------------------------------------------------
# FR-3 at-most-three-promoted-first
# ---------------------------------------------------------------------------


async def test_cap_order_and_determinism(app, tmp_path) -> None:
    rc = "defect"
    promoted = _lesson(tmp_path, state="promoted", paths=[BETA], last_validated="2026-01-01")
    two_a = _lesson(tmp_path, paths=[BETA], reason_classes=[rc], last_validated="2026-02-01")
    two_b = _lesson(tmp_path, paths=[BETA], reason_classes=[rc], last_validated="2026-03-01")
    one_old = _lesson(tmp_path, paths=[BETA], last_validated="2026-04-01")
    one_new = _lesson(tmp_path, paths=[BETA], last_validated="2026-11-01")
    task = await _task("task-cap3", files=[BETA])
    await _send_back(task.id, rc)

    first, first_text = await _brief(tmp_path, task, "ent-cap3-1", record=False)
    second, second_text = await _brief(tmp_path, task, "ent-cap3-2", record=False)

    every = [promoted, two_a, two_b, one_old, one_new]
    # Promoted first, then the two-dimension candidates, the more recently validated first.
    assert [i.lesson_id for i in first.lessons] == [promoted, two_b, two_a]
    assert _ids_in(first_text, every) == [promoted, two_b, two_a]
    assert [i.lesson_id for i in second.lessons] == [i.lesson_id for i in first.lessons]
    assert first_text == second_text
    assert [i.rank for i in first.lessons] == [1, 2, 3]
    # The skipped one-dimension candidates are over the cap.
    assert {s.lesson_id: s.reason for s in first.skips} == {
        one_new: "over_cap",
        one_old: "over_cap",
    }


async def test_more_recently_validated_ranks_first_within_a_state(app, tmp_path) -> None:
    old = _lesson(tmp_path, paths=[BETA], last_validated="2026-04-01")
    new = _lesson(tmp_path, paths=[BETA], last_validated="2026-11-01")
    task = await _task("task-recent", files=[BETA])

    pack, _section = await _brief(tmp_path, task, "ent-recent", record=False)

    assert [i.lesson_id for i in pack.lessons] == [new, old]


# ---------------------------------------------------------------------------
# FR-5 section-stays-small
# ---------------------------------------------------------------------------


async def test_section_within_bound(app, tmp_path) -> None:
    ids = [
        _lesson(tmp_path, paths=[BETA], rule=f"Rule {n}: " + "x" * 1990, reason="y" * 400)
        for n in range(3)
    ]
    task = await _task("task-bound", files=[BETA])

    _pack, section = await _brief(tmp_path, task, "ent-bound")

    assert len(section) <= context_pack.SECTION_LIMIT
    assert all(lesson in section for lesson in ids)
    assert "vault_read" in section
    # Each rule keeps its beginning.
    assert all(f"Rule {n}:" in section for n in range(3))


async def test_a_short_section_is_not_cut(app, tmp_path) -> None:
    lesson = _lesson(tmp_path, paths=[BETA], rule="Keep it short.", reason="Because.")
    task = await _task("task-short", files=[BETA])

    _pack, section = await _brief(tmp_path, task, "ent-short")

    assert f"**{lesson}** (candidate): Keep it short." in section
    assert "  Why: Because." in section
    assert section.endswith(
        "Where a lesson shaped your work, name its id in your task notes or evidence."
    )


async def test_review_section_within_bound() -> None:
    items = [
        context_pack.PackItem(f"src-{n:012d}", n + 1, "candidate", ["path"], BETA, rule="z" * 3000)
        for n in range(3)
    ]
    section = "\n".join(context_pack.review_lines(items))
    assert section.startswith(context_pack.REVIEW_HEADING)
    assert len(section) <= context_pack.SECTION_LIMIT
    assert all(item.lesson_id in section for item in items)


# ---------------------------------------------------------------------------
# FR-8 every-push-and-skip-logged
# ---------------------------------------------------------------------------


async def test_push_and_skip_rows(app, tmp_path) -> None:
    eligible = [
        _lesson(tmp_path, paths=[BETA], last_validated=f"2026-0{n + 1}-01") for n in range(4)
    ]
    unchallenged = _lesson(tmp_path, verdict=None, paths=[BETA])
    task = await _task("task-log", files=[BETA])

    await _brief(tmp_path, task, "ent-log")

    rows = await _rows("ent-log")
    pushed = [r for r in rows if r.outcome == "pushed"]
    assert [r.rank for r in pushed] == [1, 2, 3]
    assert all(r.matched == ["path"] and r.matched_value == BETA for r in pushed)
    assert all(r.task_id == task.id and r.role == "build" for r in rows)
    assert [r.lesson_id for r in pushed] == list(reversed(eligible))[:3]
    skipped = {r.lesson_id: r.reason for r in rows if r.outcome == "skipped"}
    assert skipped == {eligible[0]: "over_cap", unchallenged: "unchallenged"}
    assert all(r.rank is None for r in rows if r.outcome == "skipped")
    assert not [r for r in rows if r.outcome in ("none", "failed")]


async def test_empty_pack_says_why(app, tmp_path) -> None:
    _lesson(tmp_path, state="promoted", paths=[BETA])
    task = await _task("task-empty")

    pack, section = await _brief(tmp_path, task, "ent-empty")

    assert section == ""
    rows = await _rows("ent-empty")
    assert [(r.outcome, r.reason, r.lesson_id) for r in rows] == [
        ("none", "no_trigger_signals", None)
    ]


async def test_review_run_rows(app, tmp_path) -> None:
    l1 = _lesson(tmp_path, state="promoted", paths=[BETA], rule="Rule one.")
    l2 = _lesson(tmp_path, paths=[BETA], rule="Rule two.")
    l3 = _lesson(tmp_path, verdict=None, paths=[BETA])
    shown = await _task("task-rev", files=[BETA])
    await _brief(tmp_path, shown, "ent-rev-build")

    async with async_session_factory() as db:
        task = await db.get(Task, shown.id)
        review = await context_pack.review(db, PROJECT, task)
        await context_pack.record(db, PROJECT, "ent-rev-review", task.id, "review", review)
        await db.commit()
    section = "\n".join(context_pack.review_lines(review.lessons))

    assert section.startswith(context_pack.REVIEW_HEADING)
    assert _ids_in(section, [l1, l2, l3]) == [l1, l2]
    assert "Rule one." in section and "Rule two." in section
    assert section.endswith("Where a lesson was not followed, name its id in your verdict notes.")
    rows = await _rows("ent-rev-review")
    assert [(r.outcome, r.role, r.lesson_id, r.rank) for r in rows] == [
        ("pushed", "review", l1, 1),
        ("pushed", "review", l2, 2),
    ]

    # A review whose builder's selection failed records why it shows none.
    failed = await _task("task-rev-failed", files=[BETA])
    async with async_session_factory() as db:
        await context_pack.record(
            db,
            PROJECT,
            "ent-revf-build",
            failed.id,
            "build",
            context_pack.Pack(failed="selection_failed: OSError: gone"),
        )
        await db.commit()
        task = await db.get(Task, failed.id)
        review = await context_pack.review(db, PROJECT, task)
        await context_pack.record(db, PROJECT, "ent-revf-review", task.id, "review", review)
        await db.commit()
    assert context_pack.review_lines(review.lessons) == []
    rows = await _rows("ent-revf-review")
    assert [(r.outcome, r.reason, r.role) for r in rows] == [
        ("none", "builder_selection_failed", "review")
    ]


async def test_review_with_no_entry_records_the_run(app, tmp_path) -> None:
    """A review with no queue entry (a hand-assigned task's reviewer, D8) is keyed by its run."""
    lesson = _lesson(tmp_path, paths=[BETA])
    task = await _task("task-rev-run", files=[BETA])
    await _brief(tmp_path, task, "ent-revrun-build")

    async with async_session_factory() as db:
        review = await context_pack.review(db, PROJECT, task)
        await context_pack.record(
            db, PROJECT, None, task.id, "review", review, run_id="run-reviewer"
        )
        await db.commit()

    [row] = await _rows(run_id="run-reviewer")
    assert (row.entry_id, row.role, row.lesson_id, row.outcome) == (
        None,
        "review",
        lesson,
        "pushed",
    )


async def test_reviewer_none_when_builder_none(app, tmp_path) -> None:
    task = await _task("task-rev-none", files=[BETA])
    await _brief(tmp_path, task, "ent-revnone-build")

    async with async_session_factory() as db:
        review = await context_pack.review(db, PROJECT, task)

    assert review.lessons == [] and context_pack.review_lines(review.lessons) == []
    assert review.none_reason == "nothing_matched"


# ---------------------------------------------------------------------------
# FR-11 briefing-fails-open
# ---------------------------------------------------------------------------


async def test_selection_failure_fails_open(app, tmp_path, monkeypatch) -> None:
    _lesson(tmp_path, paths=[BETA])
    task = await _task("task-fail", files=[BETA])

    def broken(*_args, **_kwargs):
        raise OSError("the vault is unreadable")

    monkeypatch.setattr(vault, "list_lessons", broken)
    pack, section = await _brief(tmp_path, task, "ent-fail")

    assert section == "" and pack.lessons == []
    [row] = await _rows("ent-fail")
    assert row.outcome == "failed" and row.lesson_id is None
    assert row.reason.startswith("selection_failed")
    assert "the vault is unreadable" in row.reason


async def test_a_log_failure_leaves_the_callers_transaction_whole(
    app, tmp_path, monkeypatch
) -> None:
    """`record` never raises, and what the caller staged still commits (D5's rollback)."""
    task = await _task("task-logfail", files=[BETA])
    # Every row gets the same id, so the second briefing's row breaks the unique constraint.
    monkeypatch.setattr(context_pack, "_id", lambda: "cpush-duplicate")
    pack = context_pack.Pack(none_reason="nothing_matched")
    async with async_session_factory() as db:
        await context_pack.record(db, PROJECT, "ent-logfail-1", task.id, "build", pack)
        db.add(
            TaskTransition(
                id="ttr-logfail",
                project_id=PROJECT,
                task_id=task.id,
                from_status="assigned",
                to_status="in_progress",
                actor_kind="run",
            )
        )
        await context_pack.record(db, PROJECT, "ent-logfail-2", task.id, "build", pack)
        await db.commit()
    async with async_session_factory() as db:
        assert await db.scalar(select(TaskTransition.id).where(TaskTransition.id == "ttr-logfail"))
    assert [r.entry_id for r in await _rows()] == ["ent-logfail-1"]
