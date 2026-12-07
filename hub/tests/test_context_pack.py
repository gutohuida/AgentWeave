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
from typing import List, Optional, Tuple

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


# ---------------------------------------------------------------------------
# Task `briefings-carry-the-pack`: the composers, through real firings
# ---------------------------------------------------------------------------

BUILDER, CRITIC = "builder", "critic"
CLOSING = "Where a lesson shaped your work, name its id in your task notes or evidence."


async def _flow_task(
    suffix: str,
    root: Path,
    *,
    files: List[str] = (),
    capabilities: Optional[List[str]] = None,
    status: str = "pending",
) -> Tuple[str, str]:
    """A flow over an approved change document with one task, as materialising leaves it: the
    task's declared files are its spec task's `files`, and the document's payload is a real file
    in the project's workspace. `(job id, task id)`."""
    from hub.db.models import AIJob, Loop

    payload: dict = {"tasks": [{"key": "only", "title": suffix, "files": list(files)}]}
    if capabilities is not None:
        payload["capabilities"] = {"changes": list(capabilities)}
    path = f"spec/changes/flow-{suffix}/spec.json"
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(json.dumps(payload), encoding="utf-8")
    async with async_session_factory() as db:
        db.add(
            AIJob(
                id=f"job-cp-{suffix}",
                project_id=PROJECT,
                name=f"Flow {suffix}",
                agent=BUILDER,
                message="work the queue",
                cron="*/5 * * * *",
                session_mode="new",
                enabled=True,
            )
        )
        db.add(
            SpecDocument(
                id=f"doc-cp-{suffix}",
                project_id=PROJECT,
                path=path,
                title=suffix,
                phase="approved",
                kind="change-spec",
            )
        )
        await db.commit()
        db.add(
            Loop(
                id=f"loop-cp-{suffix}",
                project_id=PROJECT,
                job_id=f"job-cp-{suffix}",
                purpose=suffix,
                spec_document_id=f"doc-cp-{suffix}",
            )
        )
        await db.commit()
        db.add(
            Task(
                id=f"task-cp-{suffix}",
                readable_id=f"CP-{suffix}",
                project_id=PROJECT,
                title=f"Work {suffix}",
                description="Do the work.",
                status=status,
                loop_id=f"loop-cp-{suffix}",
                spec_document_id=f"doc-cp-{suffix}",
                spec_task_key="only",
                declared_files=list(files),
            )
        )
        await db.commit()
    return f"job-cp-{suffix}", f"task-cp-{suffix}"


async def _fire(job_id: str) -> None:
    """One real firing of the flow's job, its turn run by a fake CLI that ends at once."""
    from unittest.mock import patch

    from hub.db.models import AIJob
    from hub.scheduler import JobScheduler

    from .test_agent_trigger import _await_background_run, _fake_pty

    spawn = _fake_pty(['{"type":"result","subtype":"success","is_error":false}\n'])
    with patch("hub.api.v1.agent_trigger.PtySession.spawn", spawn):  # noqa: SIM117
        with patch("hub.runner_adapters.base.shutil.which", return_value="/usr/bin/claude"):
            async with async_session_factory() as db:
                job = await db.get(AIJob, job_id)
                await JobScheduler()._fire_job_internal(job, trigger="scheduled", session=db)
            await _await_background_run()


async def _entries(task_id: str, *, review: bool = False):
    """The queue entries for *task_id*'s build (or review) runs, oldest first."""
    from hub.db.models import InboundQueueEntry

    column = InboundQueueEntry.review_task_id if review else InboundQueueEntry.task_id
    async with async_session_factory() as db:
        return list(
            (
                await db.execute(
                    select(InboundQueueEntry)
                    .where(column == task_id)
                    .order_by(InboundQueueEntry.sequence)
                )
            )
            .scalars()
            .all()
        )


def _section(content: str, heading: str = context_pack.SECTION_HEADING) -> str:
    """The section under *heading* in a briefing, up to and including its closing line."""
    if heading not in content:
        return ""
    rest = content.split(heading, 1)[1]
    end = "verdict notes." if heading == context_pack.REVIEW_HEADING else CLOSING
    return heading + rest.split(end, 1)[0] + end


@pytest.fixture
async def builders(app, auth_headers, bind_runner):
    from .test_review_turn import _roster

    await _roster(app, auth_headers, bind_runner, BUILDER, CRITIC)


@pytest.mark.usefixtures("builders")
async def test_flow_build_briefing_lists_a_path_matched_lesson(app, tmp_path) -> None:
    lesson = _lesson(tmp_path, paths=["hub/hub/alpha/**"])
    job, task = await _flow_task("path", tmp_path, files=[BETA])

    await _fire(job)

    [entry] = await _entries(task)
    section = _section(entry.content)
    assert lesson in section
    assert f"the declared file {BETA}" in section
    [row] = [r for r in await _rows(entry.id) if r.outcome == "pushed"]
    assert (row.lesson_id, row.role, row.rank, row.matched) == (lesson, "build", 1, ["path"])


async def _status(task_id: str) -> str:
    async with async_session_factory() as db:
        return (await db.get(Task, task_id)).status


async def _sent_back(task_id: str, reason_class: str, n: int = 1) -> None:
    """The task back with its builder, as a reviewer's verdict leaves it."""
    await _send_back(task_id, reason_class, n)
    async with async_session_factory() as db:
        task = await db.get(Task, task_id)
        task.status = "revision_needed"
        task.assignee = BUILDER
        await db.commit()


@pytest.mark.usefixtures("builders")
async def test_flow_build_briefing_lists_a_capability_matched_lesson(app, tmp_path) -> None:
    lesson = _lesson(tmp_path, capability=KNOWLEDGE_VAULT)
    job, task = await _flow_task("cap", tmp_path, capabilities=[KNOWLEDGE_VAULT])

    await _fire(job)

    [entry] = await _entries(task)
    section = _section(entry.content)
    assert lesson in section
    assert f"the capability {KNOWLEDGE_VAULT}" in section


@pytest.mark.usefixtures("builders")
async def test_flow_reason_class_matches_only_on_the_rebuild(app, tmp_path) -> None:
    lesson = _lesson(tmp_path, reason_classes=["broken-check"])
    job, task = await _flow_task("rc", tmp_path, files=[BETA])

    await _fire(job)
    [first] = await _entries(task)
    assert context_pack.SECTION_HEADING not in first.content

    await _sent_back(task, "broken-check")
    await _fire(job)

    first, rebuild = await _entries(task)
    section = _section(rebuild.content)
    assert lesson in section
    assert "the send-back's reason class 'broken-check'" in section
    assert "Shown again" not in section, "the first build was not shown it"


@pytest.mark.usefixtures("builders")
async def test_flow_unrelated_lesson_not_shown(app, tmp_path) -> None:
    _lesson(
        tmp_path,
        state="promoted",
        paths=["docs/**"],
        capability="spec/capabilities/other/spec.json",
        reason_classes=["flaky"],
    )
    job, task = await _flow_task("unrelated", tmp_path, files=[BETA])

    await _fire(job)

    [entry] = await _entries(task)
    assert context_pack.SECTION_HEADING not in entry.content
    assert [(r.outcome, r.reason) for r in await _rows(entry.id)] == [("none", "nothing_matched")]


@pytest.mark.usefixtures("builders")
async def test_flow_section_content(app, tmp_path) -> None:
    promoted = _lesson(
        tmp_path, state="promoted", paths=[BETA], rule="Promoted rule.", reason="Promoted why."
    )
    candidate = _lesson(tmp_path, paths=[BETA], rule="Candidate rule.", reason="Candidate why.")
    job, task = await _flow_task("content", tmp_path, files=[BETA])

    await _fire(job)

    [entry] = await _entries(task)
    section = _section(entry.content)
    assert section.startswith("## Shown because")
    assert _ids_in(section, [promoted, candidate]) == [promoted, candidate]
    for text in ("Promoted rule.", "Promoted why.", "Candidate rule.", "Candidate why."):
        assert text in section
    assert f"**{candidate}** (candidate)" in section
    assert f"**{promoted}** (candidate)" not in section and f"**{promoted}**:" in section
    assert section.count(f"the declared file {BETA}") == 2
    assert section.endswith(CLOSING)


@pytest.mark.usefixtures("builders")
async def test_flow_shown_again_after_send_back(app, tmp_path) -> None:
    lesson = _lesson(tmp_path, paths=[BETA])
    job, task = await _flow_task("again", tmp_path, files=[BETA])

    await _fire(job)
    await _sent_back(task, "defect")
    await _fire(job)

    first, rebuild = await _entries(task)
    assert "Shown again" not in _section(first.content)
    section = _section(rebuild.content)
    assert lesson in section
    assert "Shown again after the send-back (defect)" in section
    [row] = [r for r in await _rows(rebuild.id) if r.outcome == "pushed"]
    assert row.lesson_id == lesson and row.shown_again is True


@pytest.mark.usefixtures("builders")
async def test_flow_sibling_section_alongside_three_lessons(app, tmp_path) -> None:
    from hub import sibling_awareness
    from hub.db.models import TaskCollision

    lessons_ = [
        _lesson(tmp_path, paths=[BETA], last_validated=f"2026-0{n + 1}-01") for n in range(4)
    ]
    job, task = await _flow_task("sibling", tmp_path, files=[BETA])
    async with async_session_factory() as db:
        db.add(
            sibling_awareness.new_row(
                project_id=PROJECT,
                kind="brought_in",
                task_id=task,
                other_task_id="task-cp-other",
                paths=[BETA],
                detail="CP-other landed and changed hub/hub/alpha/beta.py.",
            )
        )
        await db.commit()
    # What the sibling section renders, read in a transaction that is then thrown away so the
    # note is still undelivered when the flow fires.
    async with async_session_factory() as db:
        expected = "\n".join(await sibling_awareness.briefing_lines(db, await db.get(Task, task)))
        await db.rollback()
    assert "CP-other landed" in expected

    await _fire(job)

    [entry] = await _entries(task)
    assert expected in entry.content, "the sibling section, byte for byte"
    section = _section(entry.content)
    assert "CP-other landed" not in section, "sibling notes stay outside the lessons section"
    assert entry.content.index(expected) < entry.content.index(context_pack.SECTION_HEADING)
    assert len(_ids_in(section, lessons_)) == 3
    async with async_session_factory() as db:
        delivered = await db.scalar(
            select(TaskCollision.id).where(
                TaskCollision.task_id == task, TaskCollision.kind == "note_delivered"
            )
        )
    assert delivered is not None


@pytest.mark.usefixtures("builders")
async def test_flow_push_and_skip_rows(app, tmp_path) -> None:
    eligible = [
        _lesson(tmp_path, paths=[BETA], last_validated=f"2026-0{n + 1}-01") for n in range(4)
    ]
    unchallenged = _lesson(tmp_path, verdict=None, paths=[BETA])
    job, task = await _flow_task("rows", tmp_path, files=[BETA])

    await _fire(job)

    [entry] = await _entries(task)
    rows = await _rows(entry.id)
    pushed = [r for r in rows if r.outcome == "pushed"]
    assert [(r.rank, r.matched) for r in pushed] == [(1, ["path"]), (2, ["path"]), (3, ["path"])]
    assert {r.lesson_id: r.reason for r in rows if r.outcome == "skipped"} == {
        eligible[0]: "over_cap",
        unchallenged: "unchallenged",
    }
    assert all(r.task_id == task and r.role == "build" for r in rows)


@pytest.mark.usefixtures("builders")
async def test_flow_selection_failure_fails_open(app, tmp_path, monkeypatch) -> None:
    _lesson(tmp_path, paths=[BETA])
    job, task = await _flow_task("broken", tmp_path, files=[BETA])

    def broken(*_args, **_kwargs):
        raise OSError("the vault is unreadable")

    monkeypatch.setattr(vault, "list_lessons", broken)
    await _fire(job)

    [entry] = await _entries(task)
    assert context_pack.SECTION_HEADING not in entry.content
    assert "## Current task" in entry.content, "the briefing still goes out"
    assert entry.delivered_in_run_id is not None, "and its run started"
    [row] = await _rows(entry.id)
    assert row.outcome == "failed" and row.reason.startswith("selection_failed")


async def _repo(tmp_path: Path, bind_project_workspace) -> Tuple[Path, str]:
    """A git repository bound as the project's workspace, with the builder's work committed on a
    branch that is not main: what a review is given. `(root, commit)`."""
    from .test_agent_trigger import _init_repo
    from .test_review_turn import _author_commit

    repo = _init_repo(tmp_path / "repo")
    sha = _author_commit(repo, filename="beta.py", body="x = 1\n")
    await bind_project_workspace(repo)
    return repo, sha


async def _completed_by_builder(task_id: str, commit: str) -> None:
    """The builder hands the work in, through the state machine, with evidence naming its commit,
    so the flow staffs a reviewer."""
    from datetime import datetime, timezone

    from hub.db.models import EvidenceFootprint, RequirementEvidence, SpecRequirement
    from hub.task_transition_service import apply_transition
    from hub.task_transitions import run_actor

    async with async_session_factory() as db:
        task = await db.get(Task, task_id)
        db.add(
            SpecRequirement(
                id=f"req-{task_id}",
                project_id=PROJECT,
                document_id=task.spec_document_id,
                identifier="FR-1",
                key="fr-1",
                digest="d" * 64,
            )
        )
        db.add(
            RequirementEvidence(
                id=f"ev-{task_id}",
                project_id=PROJECT,
                requirement_id=f"req-{task_id}",
                task_id=task_id,
                digest="d" * 64,
                kind="commit",
                actor_kind="agent",
                actor=BUILDER,
                summary="done",
                produced_at=datetime.now(timezone.utc),
            )
        )
        db.add(
            EvidenceFootprint(
                id=f"fp-{task_id}",
                project_id=PROJECT,
                evidence_id=f"ev-{task_id}",
                kind="git",
                commit_sha=commit,
                branch="agentweave/builder",
                observed_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()
        task = await db.get(Task, task_id)
        actor = run_actor(run_id=f"run-{task_id}-built", agent=BUILDER)
        if task.status != "in_progress":
            await apply_transition(db, task, "in_progress", actor)
        await apply_transition(db, task, "completed", actor)
        await db.commit()


@pytest.mark.usefixtures("builders")
async def test_flow_reviewer_shown_the_builders_lessons(
    app, tmp_path, bind_project_workspace
) -> None:
    root, sha = await _repo(tmp_path, bind_project_workspace)
    l1 = _lesson(root, state="promoted", paths=[BETA], rule="Rule one.")
    l2 = _lesson(root, paths=[BETA], rule="Rule two.")
    job, task = await _flow_task("review", root, files=[BETA])
    await _fire(job)
    # Eligible and matching, but written after the build was briefed: the builder never saw it.
    l3 = _lesson(root, state="promoted", paths=[BETA], rule="Rule three.")
    await _completed_by_builder(task, sha)

    await _fire(job)

    [review] = await _entries(task, review=True)
    assert review.agent == CRITIC
    section = _section(review.content, context_pack.REVIEW_HEADING)
    assert section.startswith(context_pack.REVIEW_HEADING)
    assert _ids_in(section, [l1, l2, l3]) == [l1, l2]
    assert "Rule three." not in review.content
    assert section.endswith("Where a lesson was not followed, name its id in your verdict notes.")
    assert context_pack.SECTION_HEADING not in review.content
    rows = await _rows(review.id)
    assert [(r.outcome, r.role, r.lesson_id) for r in rows] == [
        ("pushed", "review", l1),
        ("pushed", "review", l2),
    ]


@pytest.mark.usefixtures("builders")
async def test_flow_reviewer_none_when_builder_none(app, tmp_path, bind_project_workspace) -> None:
    root, sha = await _repo(tmp_path, bind_project_workspace)
    job, task = await _flow_task("review-none", root, files=[BETA])
    await _fire(job)
    await _completed_by_builder(task, sha)

    await _fire(job)

    [review] = await _entries(task, review=True)
    assert context_pack.REVIEW_HEADING not in review.content
    assert [(r.outcome, r.role, r.reason) for r in await _rows(review.id)] == [
        ("none", "review", "nothing_matched")
    ]


async def _no_turn(project_id, agent):
    from types import SimpleNamespace

    return SimpleNamespace(waiting_reason=None)


async def test_hand_assigned_send_back_gets_the_section(app, tmp_path, monkeypatch) -> None:
    from hub import assigned_task_start, turn_scheduler
    from hub.db.models import Agent, InboundQueueEntry

    monkeypatch.setattr(turn_scheduler, "schedule_accepted", _no_turn)
    lesson = _lesson(tmp_path, reason_classes=["defect"])
    async with async_session_factory() as db:
        db.add(Agent(id="ag-cp-builder", project_id=PROJECT, name=BUILDER))
        db.add(
            Task(
                id="task-cp-hand",
                readable_id="CP-hand",
                project_id=PROJECT,
                title="Hand-assigned work",
                description="Do the work.",
                status="revision_needed",
                assignee=BUILDER,
            )
        )
        await db.commit()
    await _send_back("task-cp-hand", "defect")

    await assigned_task_start.start_for_new_holder("task-cp-hand")

    async with async_session_factory() as db:
        [entry] = (
            (
                await db.execute(
                    select(InboundQueueEntry).where(InboundQueueEntry.task_id == "task-cp-hand")
                )
            )
            .scalars()
            .all()
        )
    section = _section(entry.content)
    assert lesson in section
    assert "the send-back's reason class 'defect'" in section
    assert entry.content.index("Why it came back") < entry.content.index("## Shown because")
    [row] = [r for r in await _rows(entry.id) if r.outcome == "pushed"]
    assert (row.lesson_id, row.role, row.matched) == (lesson, "build", ["reason_class"])


async def test_hand_created_first_build_says_why_it_is_empty(
    app, auth_headers, tmp_path, monkeypatch
) -> None:
    from hub import assigned_task_start, turn_scheduler
    from hub.db.models import Agent, InboundQueueEntry

    monkeypatch.setattr(turn_scheduler, "schedule_accepted", _no_turn)
    _lesson(tmp_path, state="promoted", paths=[BETA])
    async with async_session_factory() as db:
        db.add(Agent(id="ag-cp-builder", project_id=PROJECT, name=BUILDER))
        db.add(
            Task(
                id="task-cp-bare",
                readable_id="CP-bare",
                project_id=PROJECT,
                title="Bare work",
                status="pending",
                assignee=BUILDER,
            )
        )
        await db.commit()

    moved = await app.patch(
        f"/api/v1/projects/{PROJECT}/tasks/task-cp-bare",
        json={"status": "assigned"},
        headers=auth_headers,
    )
    assert moved.status_code == 200, moved.text
    await assigned_task_start.settled()

    async with async_session_factory() as db:
        entry_id = await db.scalar(
            select(InboundQueueEntry.id).where(InboundQueueEntry.task_id == "task-cp-bare")
        )
    assert entry_id is not None
    assert [(r.outcome, r.reason, r.lesson_id) for r in await _rows(entry_id)] == [
        ("none", "no_trigger_signals", None)
    ]


async def test_non_flow_reviewer_shown_the_builders_lessons(
    app, auth_headers, bind_runner, bind_project_workspace, tmp_path, monkeypatch
) -> None:
    from unittest.mock import patch

    from hub import worktrees

    from .test_agent_trigger import _await_background_run, _fake_pty, _init_repo
    from .test_review_turn import (
        _REAL_ENSURE_REVIEW_CHECKOUT,
        _author_commit,
        _reviewable_task,
        _roster,
        _trigger_review,
    )

    repo = _init_repo(tmp_path / "repo")
    sha = _author_commit(repo, filename="ledger.py", body="x = 1\n")
    await bind_project_workspace(repo)
    monkeypatch.setattr(worktrees, "ensure_review_checkout", _REAL_ENSURE_REVIEW_CHECKOUT)
    await _roster(app, auth_headers, bind_runner, CRITIC)
    await _reviewable_task(commit=sha)
    l1 = _lesson(repo, paths=["ledger.py"], rule="Rule one.")
    # The hand-assigned build was shown L1, as its briefing recorded it.
    async with async_session_factory() as db:
        task = await db.get(Task, "task-1")
        task.declared_files = ["ledger.py"]
        await db.commit()
        pack = await context_pack.build_pack(db, PROJECT, repo, _private(repo), task)
        await context_pack.record(db, PROJECT, "ent-hand-build", task.id, "build", pack)
        await db.commit()
    assert [i.lesson_id for i in pack.lessons] == [l1]

    fake_spawn = _fake_pty(['{"type":"result","subtype":"success","is_error":false}\n'])
    with patch("hub.api.v1.agent_trigger.PtySession.spawn", fake_spawn):  # noqa: SIM117
        with patch("hub.runner_adapters.base.shutil.which", return_value="/usr/bin/claude"):
            triggered = await _trigger_review(app, auth_headers)
            await _await_background_run()
    assert triggered.status_code < 300, triggered.text

    cwd = Path(fake_spawn.call_args.kwargs["cwd"])
    context = (cwd / ".agentweave" / "context" / f"{CRITIC}.md").read_text(encoding="utf-8")
    assert context_pack.REVIEW_HEADING in context
    assert l1 in context and "Rule one." in context
    async with async_session_factory() as db:
        rows = list(
            (
                await db.execute(
                    select(ContextPush).where(
                        ContextPush.task_id == "task-1", ContextPush.role == "review"
                    )
                )
            )
            .scalars()
            .all()
        )
    [row] = rows
    assert (row.entry_id, row.lesson_id, row.outcome) == (None, l1, "pushed")
    assert row.run_id is not None and row.run_id.startswith("run-")
