"""Builders and reviewers get the facts their requirements cite
(`builders-and-reviewers-get-the-facts-their-requirements-cite`, task `facts-in-briefings`).

The cited-facts section of a build and a review briefing, and its rows in the push log, called on
`hub.context_pack` directly and through the composers that brief a run: a flow's firing, the
hand-assigned start, and a review of work outside a flow. Facts, contradictions and sources are
real vault entries; requirements, their links and documents are real rows, and a document's
payload is a real file in the project's workspace (the suite resolves it to the test's
`tmp_path`). Every criterion but the acceptance drive (`scripts/drive/builds_get_cited_facts.py`).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

import pytest
from sqlalchemy import select

from hub import context_pack, vault
from hub.db.engine import async_session_factory
from hub.db.models import (
    ContextPush,
    ContextPushUse,
    SpecDocument,
    SpecRequirement,
    Task,
    TaskRequirementLink,
)

from .test_context_pack import (
    BETA,
    BUILDER,
    _entries,
    _fire,
    _flow_task,
    _lesson,
    _no_turn,
    _private,
    _sent_back,
    builders,  # noqa: F401 -- the fixture, used by name
)

pytestmark = pytest.mark.asyncio

PROJECT = "proj-test"
HEADING = context_pack.FACTS_HEADING
TEXT = (
    "Capacity meeting.\n"
    "The queue holds at most 50 jobs.\n"
    "Refunds are paid by card.\n"
    "Refunds are paid in cash.\n"
    "Jobs older than a day are dropped.\n"
)
#: Words a section must never use to tell an agent to stop the work over a warning (FR-5).
GATING = (
    r"send (it|the task|the work)? ?back",
    r"\bsend-back\b",
    r"\bblock",
    r"unsatisfiable",
    r"report_cannot_satisfy",
    r"cannot be satisfied",
    r"ask_user",
)


# --- the vault ------------------------------------------------------------------------------------


def _source(root: Path, private: Optional[Path] = None) -> str:
    return vault.add_source(
        root,
        private or _private(root),
        name="Capacity meeting",
        type="transcript",
        content=TEXT,
        visibility="tracked",
    )["id"]


def _fact(
    root: Path,
    source: str,
    claim: str,
    lines: Sequence[Tuple[int, int]] = ((2, 2),),
    private: Optional[Path] = None,
) -> str:
    quotes = TEXT.splitlines()
    return vault.add_fact(
        root,
        private or _private(root),
        claim=claim,
        citations=[
            {
                "source": source,
                "quote": " ".join(quotes[a - 1 : b]),
                "line_start": a,
                "line_end": b,
            }
            for a, b in lines
        ],
        visibility="tracked",
        made_by={"job": "vault-distillation", "model": "haiku"},
    )["id"]


def _contradiction(root: Path, facts: Tuple[str, str], presumed: str) -> str:
    return vault.add_contradiction(
        root,
        _private(root),
        facts=list(facts),
        presumed=presumed,
        explanation="They differ.",
        visibility="tracked",
        found_by={"job": "vault-distillation", "model": "haiku"},
    )["id"]


# --- the spec side --------------------------------------------------------------------------------

Requirement = Tuple[str, str, List[str], str]  # key, identifier, facts, state


def _write_payload(root: Path, path: str, requirements: Iterable[Requirement]) -> None:
    payload = {
        "tasks": [{"key": "only", "title": "only", "files": []}],
        "requirements": [
            {"key": key, "statement": f"{key} holds.", "modal": "MUST", "facts": list(facts)}
            for key, _identifier, facts, _state in requirements
        ],
    }
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(json.dumps(payload), encoding="utf-8")


async def _requirements(
    root: Path,
    task_id: str,
    requirements: Sequence[Requirement],
    *,
    document_id: Optional[str] = None,
    path: Optional[str] = None,
) -> None:
    """*requirements* in a document's payload, as rows with `spec_requirements.facts` left empty
    (AW-311: the column is not what the briefing reads), each linked to *task_id* by hand."""
    document_id = document_id or f"doc-cf-{task_id}"
    path = path or f"spec/changes/cf-{task_id}/spec.json"
    _write_payload(root, path, requirements)
    async with async_session_factory() as db:
        if await db.get(SpecDocument, document_id) is None:
            db.add(
                SpecDocument(
                    id=document_id,
                    project_id=PROJECT,
                    path=path,
                    title=task_id,
                    phase="approved",
                    kind="change-spec",
                )
            )
            await db.flush()
        for key, identifier, _facts, state in requirements:
            requirement_id = f"req-{task_id}-{key}"
            db.add(
                SpecRequirement(
                    id=requirement_id,
                    project_id=PROJECT,
                    document_id=document_id,
                    identifier=identifier,
                    key=key,
                    state=state,
                    digest="d" * 64,
                    facts=[],
                )
            )
            await db.flush()
            db.add(
                TaskRequirementLink(
                    id=f"trl-{task_id}-{key}",
                    project_id=PROJECT,
                    task_id=task_id,
                    requirement_id=requirement_id,
                    actor_kind="agent",
                    actor="Architect",
                )
            )
        await db.commit()


async def _task(task_id: str, *, files: Sequence[str] = (), **fields) -> Task:
    async with async_session_factory() as db:
        task = Task(
            id=task_id,
            project_id=PROJECT,
            title=fields.pop("title", task_id),
            status=fields.pop("status", "assigned"),
            declared_files=list(files),
            **fields,
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)
        return task


async def _brief(root: Path, task_id: str, entry_id: Optional[str], *, run_id=None):
    """Select the pack for a build run, render it and log it, as a composer does."""
    async with async_session_factory() as db:
        task = await db.get(Task, task_id)
        pack = await context_pack.build_pack(db, PROJECT, root, _private(root), task)
        await context_pack.record(db, PROJECT, entry_id, task_id, "build", pack, run_id=run_id)
        await db.commit()
    return pack, "\n".join(context_pack.lines_for(pack, is_review=False))


async def _review(task_id: str, entry_id: Optional[str] = None):
    async with async_session_factory() as db:
        task = await db.get(Task, task_id)
        pack = await context_pack.review(db, PROJECT, task)
        if entry_id is not None:
            await context_pack.record(db, PROJECT, entry_id, task_id, "review", pack)
            await db.commit()
    return pack, "\n".join(context_pack.lines_for(pack, is_review=True))


async def _fact_rows(task_id: str, role: Optional[str] = None) -> List[ContextPush]:
    async with async_session_factory() as db:
        query = select(ContextPush).where(
            ContextPush.task_id == task_id, ContextPush.item_kind == "fact"
        )
        if role is not None:
            query = query.where(ContextPush.role == role)
        return list((await db.execute(query.order_by(ContextPush.sequence))).scalars().all())


def _facts_section(content: str, heading: str = HEADING) -> str:
    """The facts section of a briefing, from its heading to the next section or the end."""
    if heading not in content:
        return ""
    rest = content.split(heading, 1)[1]
    return heading + re.split(r"\n## ", rest, maxsplit=1)[0]


def _fact_line(section: str, fact_id: str) -> str:
    [line] = [line for line in section.splitlines() if f"**{fact_id}**" in line]
    return line


# --- FR-1: every composer carries the section ----------------------------------------------------


async def _flow_with_fact(root: Path, suffix: str) -> Tuple[str, str, str]:
    job, task = await _flow_task(suffix, root, files=[BETA])
    source = _source(root)
    fact = _fact(root, source, "The queue holds at most 50 jobs.")
    await _requirements(
        root,
        task,
        [("cap-the-queue", "FR-1", [fact], "active")],
        document_id=f"doc-cp-{suffix}",
        path=f"spec/changes/flow-{suffix}/spec.json",
    )
    return job, task, fact


@pytest.mark.usefixtures("builders")
async def test_flow_build_and_rebuild_carry_the_section(app, tmp_path) -> None:
    job, task, fact = await _flow_with_fact(tmp_path, "facts")

    await _fire(job)
    await _sent_back(task, "defect")
    await _fire(job)

    first, rebuild = await _entries(task)
    for entry in (first, rebuild):
        section = _facts_section(entry.content)
        assert section.startswith(HEADING), entry.content
        line = _fact_line(section, fact)
        assert line.startswith("- FR-1: ")
        assert "The queue holds at most 50 jobs." in line
    assert [(r.entry_id, r.role, r.fact_id) for r in await _fact_rows(task)] == [
        (first.id, "build", fact),
        (rebuild.id, "build", fact),
    ]


async def test_hand_assigned_start_carries_the_section(app, tmp_path, monkeypatch) -> None:
    from hub import assigned_task_start, turn_scheduler
    from hub.db.models import Agent, InboundQueueEntry

    monkeypatch.setattr(turn_scheduler, "schedule_accepted", _no_turn)
    async with async_session_factory() as db:
        db.add(Agent(id="ag-cf-builder", project_id=PROJECT, name=BUILDER))
        await db.commit()
    await _task(
        "task-cf-hand", status="assigned", assignee=BUILDER, readable_id="CF-hand", title="Hand"
    )
    fact = _fact(tmp_path, _source(tmp_path), "The queue holds at most 50 jobs.")
    await _requirements(tmp_path, "task-cf-hand", [("cap", "FR-3", [fact], "active")])

    await assigned_task_start.start_for_new_holder("task-cf-hand")

    async with async_session_factory() as db:
        [entry] = (
            (
                await db.execute(
                    select(InboundQueueEntry).where(InboundQueueEntry.task_id == "task-cf-hand")
                )
            )
            .scalars()
            .all()
        )
    line = _fact_line(_facts_section(entry.content), fact)
    assert line.startswith("- FR-3: ") and "The queue holds at most 50 jobs." in line
    [row] = await _fact_rows("task-cf-hand")
    assert (row.entry_id, row.role, row.outcome) == (entry.id, "build", "pushed")


# --- FR-2: inline claim and pointer ---------------------------------------------------------------


async def test_a_fact_shows_its_id_claim_and_each_citations_lines(app, tmp_path) -> None:
    source = _source(tmp_path)
    fact = _fact(tmp_path, source, "The queue holds at most 50 jobs.", lines=((2, 2), (4, 5)))
    await _task("task-cf-pointer")
    await _requirements(tmp_path, "task-cf-pointer", [("cap", "FR-1", [fact], "active")])

    _pack, briefing = await _brief(tmp_path, "task-cf-pointer", "ent-cf-pointer")

    line = _fact_line(_facts_section(briefing), fact)
    assert "The queue holds at most 50 jobs." in line
    assert f"(from {source} line 2; {source} lines 4-5)" in line


# --- FR-3: every cited fact, once, from the payload ----------------------------------------------


async def test_hand_linked_facts_listed_once_from_the_payload(app, tmp_path) -> None:
    source = _source(tmp_path)
    a, b, c, d, e = (_fact(tmp_path, source, f"Claim {n}.") for n in "ABCDE")
    await _task("task-cf-dedupe")
    await _requirements(
        tmp_path,
        "task-cf-dedupe",
        [
            ("first", "FR-1", [a], "active"),
            ("second", "FR-2", [a, b, c, d], "active"),
            ("gone", "FR-3", [e], "retired"),
        ],
    )

    pack, briefing = await _brief(tmp_path, "task-cf-dedupe", "ent-cf-dedupe")

    section = _facts_section(briefing)
    for fact in (a, b, c, d):
        assert section.count(fact) == 1, fact
    assert e not in section
    assert _fact_line(section, a).startswith("- FR-1, FR-2: ")
    assert _fact_line(section, b).startswith("- FR-2: ")
    assert [i.fact_id for i in pack.facts] == [a, b, c, d]


# --- FR-4: warned facts are still listed ----------------------------------------------------------


async def test_superseded_and_missing_facts_listed_with_their_warning(app, tmp_path) -> None:
    source = _source(tmp_path)
    old = _fact(tmp_path, source, "Refunds are paid in cash.", lines=((4, 4),))
    new = _fact(tmp_path, source, "Refunds are paid by card.", lines=((3, 3),))
    settled = _contradiction(tmp_path, (old, new), new)
    vault.resolve_contradiction(tmp_path, _private(tmp_path), settled, stands=new, note="Card.")
    gone = "fct-0123456789ab"
    await _task("task-cf-warned")
    await _requirements(tmp_path, "task-cf-warned", [("refunds", "FR-1", [old, gone], "active")])

    pack, briefing = await _brief(tmp_path, "task-cf-warned", "ent-cf-warned")

    section = _facts_section(briefing)
    superseded = section.split(f"**{old}**", 1)[1].split("\n- ", 1)[0]
    assert "Refunds are paid in cash." in superseded
    expected = vault.fact_warnings(tmp_path, _private(tmp_path), [old, gone])
    assert " ".join(expected[old][0]["message"].split()) in superseded
    assert "Warning (superseded)" in superseded
    missing = _fact_line(section, gone)
    assert "Warning (missing)" in missing
    assert " ".join(expected[gone][0]["message"].split()) in missing
    assert [i.warning_kind for i in pack.facts] == ["superseded", "missing"]


# --- FR-5: a warning never stops the work ---------------------------------------------------------


def _warned() -> List[context_pack.FactItem]:
    return [
        context_pack.FactItem(
            fact_id="fct-aaaaaaaaaaaa",
            requirement_ids=["FR-1"],
            claim="Refunds are paid in cash.",
            citations=[{"source": "src-aaaaaaaaaaaa", "line_start": 4, "line_end": 4}],
            warnings=[{"kind": "disputed", "message": "An open contradiction disputes it."}],
        )
    ]


async def test_neither_section_words_a_warning_as_a_gate() -> None:
    build = "\n".join(context_pack.fact_lines(_warned(), is_review=False))
    review = "\n".join(context_pack.fact_lines(_warned(), is_review=True))

    assert "Build to each requirement as approved" in build
    assert "task notes" in build and "conflict" in build
    assert "against each requirement as approved" in review
    assert "verdict notes" in review and "conflict" in review
    for text in (build, review):
        assert "Warning (disputed)" in text
        for pattern in GATING:
            assert not re.search(pattern, text, re.IGNORECASE), (pattern, text)


# --- FR-6: the review shows what the latest build was shown --------------------------------------


async def test_review_shows_what_the_latest_build_was_shown(app, tmp_path) -> None:
    source = _source(tmp_path)
    a = _fact(tmp_path, source, "The queue holds at most 50 jobs.")
    b = _fact(tmp_path, source, "Jobs older than a day are dropped.", lines=((5, 5),))
    await _task("task-cf-review")
    await _requirements(tmp_path, "task-cf-review", [("cap", "FR-1", [a], "active")])
    await _brief(tmp_path, "task-cf-review", "ent-cf-review-build")
    # Amended after the build was briefed: the reviewer is not shown what the builder never was.
    _write_payload(
        tmp_path, "spec/changes/cf-task-cf-review/spec.json", [("cap", "FR-1", [a, b], "active")]
    )
    await _task("task-cf-review-none")
    await _requirements(tmp_path, "task-cf-review-none", [("plain", "FR-1", [], "active")])
    await _brief(tmp_path, "task-cf-review-none", "ent-cf-none-build")

    pack, briefing = await _review("task-cf-review", "ent-cf-review")
    _none_pack, none_briefing = await _review("task-cf-review-none", "ent-cf-none-review")

    section = _facts_section(briefing, context_pack.FACTS_REVIEW_HEADING)
    assert section.startswith(context_pack.FACTS_REVIEW_HEADING)
    assert "check the work respects them" in section
    assert a in section and b not in section
    assert _fact_line(section, a).startswith("- FR-1: ")
    assert [(r.role, r.fact_id) for r in await _fact_rows("task-cf-review", "review")] == [
        ("review", a)
    ]
    assert HEADING not in none_briefing
    assert await _fact_rows("task-cf-review-none") == []


async def test_a_review_of_hand_assigned_work_carries_the_builds_facts(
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
    await _roster(app, auth_headers, bind_runner, "critic")
    await _reviewable_task(commit=sha)
    fact = _fact(repo, _source(repo), "The queue holds at most 50 jobs.")
    _write_payload(repo, "spec/ledger.json", [("fr-1", "FR-1", [fact], "active")])
    async with async_session_factory() as db:
        db.add(
            TaskRequirementLink(
                id="trl-cf-ledger", project_id=PROJECT, task_id="task-1", requirement_id="req-1"
            )
        )
        await db.commit()
    await _brief(repo, "task-1", "ent-cf-ledger-build")

    fake_spawn = _fake_pty(['{"type":"result","subtype":"success","is_error":false}\n'])
    with patch("hub.api.v1.agent_trigger.PtySession.spawn", fake_spawn):  # noqa: SIM117
        with patch("hub.runner_adapters.base.shutil.which", return_value="/usr/bin/claude"):
            triggered = await _trigger_review(app, auth_headers)
            await _await_background_run()
    assert triggered.status_code < 300, triggered.text

    cwd = Path(fake_spawn.call_args.kwargs["cwd"])
    context = (cwd / ".agentweave" / "context" / "critic.md").read_text(encoding="utf-8")
    line = _fact_line(_facts_section(context, context_pack.FACTS_REVIEW_HEADING), fact)
    assert line.startswith("- FR-1: ") and "The queue holds at most 50 jobs." in line
    [row] = await _fact_rows("task-1", "review")
    assert (row.entry_id, row.fact_id, row.outcome) == (None, fact, "pushed")
    assert row.run_id is not None and row.run_id.startswith("run-")


# --- FR-7: the push log ---------------------------------------------------------------------------


async def test_push_rows_carry_the_fact_and_are_deleted_with_the_task(app, tmp_path) -> None:
    from hub import deletion

    source = _source(tmp_path)
    standing = _fact(tmp_path, source, "The queue holds at most 50 jobs.")
    disputed = _fact(tmp_path, source, "Refunds are paid by card.", lines=((3, 3),))
    other = _fact(tmp_path, source, "Refunds are paid in cash.", lines=((4, 4),))
    _contradiction(tmp_path, (disputed, other), other)
    await _task("task-cf-rows")
    await _requirements(
        tmp_path,
        "task-cf-rows",
        [
            ("cap", "FR-1", [standing], "active"),
            ("refunds", "FR-2", [standing, disputed], "active"),
        ],
    )

    await _brief(tmp_path, "task-cf-rows", "ent-cf-rows")

    rows = await _fact_rows("task-cf-rows")
    assert [
        (r.fact_id, r.requirement_ids, r.role, r.outcome, r.shown_in_full, r.warning_kind)
        for r in rows
    ] == [
        (standing, ["FR-1", "FR-2"], "build", "pushed", True, None),
        (disputed, ["FR-2"], "build", "pushed", True, "disputed"),
    ]
    assert {r.entry_id for r in rows} == {"ent-cf-rows"}

    async with async_session_factory() as db:
        await deletion.delete_task(db, await db.get(Task, "task-cf-rows"))
        await db.commit()
    async with async_session_factory() as db:
        left = await db.execute(select(ContextPush).where(ContextPush.task_id == "task-cf-rows"))
        assert left.scalars().all() == []


# --- FR-8: read and named, by the pushed run only ------------------------------------------------


async def test_read_and_named_count_only_for_the_pushed_run(app, tmp_path) -> None:
    from .test_vault_readers import _read, _run_headers

    source = _source(tmp_path)
    a = _fact(tmp_path, source, "The queue holds at most 50 jobs.")
    b = _fact(tmp_path, source, "Jobs older than a day are dropped.", lines=((5, 5),))
    await _task("task-cf-uses")
    await _requirements(tmp_path, "task-cf-uses", [("cap", "FR-1", [a, b], "active")])
    pushed = await _run_headers("run-cf-pushed", "Builder")
    other = await _run_headers("run-cf-other", "Other")
    # Briefed without an entry, so the rows name the run (D8).
    await _brief(tmp_path, "task-cf-uses", None, run_id="run-cf-pushed")

    for headers, run_id in ((pushed, "run-cf-pushed"), (other, "run-cf-other")):
        await _read(app, headers, a)
        await _read(app, headers, a)  # once per push per run
        async with async_session_factory() as db:
            await context_pack.note_named(
                db, PROJECT, run_id, context_pack.TASK_NOTES, f"Followed {b} as cited."
            )
            await db.commit()

    async with async_session_factory() as db:
        uses = (
            await db.execute(
                select(ContextPushUse.run_id, ContextPush.fact_id, ContextPushUse.kind)
                .join(ContextPush, ContextPush.id == ContextPushUse.push_id)
                .add_columns(ContextPushUse.where)
                .order_by(ContextPushUse.sequence)
            )
        ).all()
    assert [tuple(u) for u in uses] == [
        ("run-cf-pushed", a, "read", "vault_read"),
        ("run-cf-pushed", b, "named", "task_notes"),
    ]


# --- FR-9: the section's own budget ---------------------------------------------------------------


async def test_an_overflowing_section_lists_the_rest_by_id(app, tmp_path) -> None:
    source = _source(tmp_path)
    facts = [
        _fact(tmp_path, source, f"Rule {n}: " + "the queue holds at most fifty jobs. " * 12)
        for n in range(8)
    ]
    await _task("task-cf-budget")
    await _requirements(tmp_path, "task-cf-budget", [("cap", "FR-1", facts, "active")])

    pack, briefing = await _brief(tmp_path, "task-cf-budget", "ent-cf-budget")

    section = "\n".join(context_pack.fact_lines(pack.facts, is_review=False))
    assert len(section) <= context_pack.FACTS_LIMIT
    assert sum(len(f) for f in (i.claim for i in pack.facts)) > context_pack.FACTS_LIMIT
    full = [i.shown_in_full for i in pack.facts]
    assert full[0] is True and full[-1] is False
    assert full == sorted(full, reverse=True), "full claims first, then ids only"
    for item in pack.facts:
        line = _fact_line(section, item.fact_id)
        assert line.startswith("- FR-1: ")
        assert ("Rule " in line) is item.shown_in_full
    assert all(f in briefing for f in facts)
    assert [r.shown_in_full for r in await _fact_rows("task-cf-budget")] == full


# --- FR-10: a failed read fails open --------------------------------------------------------------


async def test_a_vault_failure_sends_the_briefing_without_the_section(
    app, tmp_path, monkeypatch
) -> None:
    lesson = _lesson(tmp_path, state="promoted", paths=[BETA])
    fact = _fact(tmp_path, _source(tmp_path), "The queue holds at most 50 jobs.")
    await _task("task-cf-fail", files=[BETA])
    await _requirements(tmp_path, "task-cf-fail", [("cap", "FR-1", [fact], "active")])

    def broken(*_args, **_kwargs):
        raise OSError("the vault is unreadable")

    monkeypatch.setattr(vault, "fact_warnings", broken)
    pack, briefing = await _brief(tmp_path, "task-cf-fail", "ent-cf-fail")

    assert HEADING not in briefing
    assert context_pack.SECTION_HEADING in briefing and lesson in briefing
    [row] = await _fact_rows("task-cf-fail")
    assert (row.outcome, row.fact_id, row.role) == ("failed", None, "build")
    assert row.reason.startswith("facts_failed") and "the vault is unreadable" in row.reason
    async with async_session_factory() as db:
        pushed = await db.scalar(
            select(ContextPush.lesson_id).where(
                ContextPush.task_id == "task-cf-fail", ContextPush.outcome == "pushed"
            )
        )
    assert pushed == lesson
    # The review of a build whose facts failed is shown none, and its lessons all the same.
    _review_pack, review = await _review("task-cf-fail")
    assert context_pack.FACTS_REVIEW_HEADING not in review
    assert context_pack.REVIEW_HEADING in review


async def test_an_unreadable_document_records_a_failed_row(app, tmp_path) -> None:
    await _task("task-cf-nodoc")
    await _requirements(tmp_path, "task-cf-nodoc", [("plain", "FR-1", [], "active")])
    (tmp_path / "spec/changes/cf-task-cf-nodoc/spec.json").write_text("{", encoding="utf-8")

    _pack, briefing = await _brief(tmp_path, "task-cf-nodoc", "ent-cf-nodoc")

    assert HEADING not in briefing
    [row] = await _fact_rows("task-cf-nodoc")
    assert row.outcome == "failed" and row.reason.startswith("facts_failed")


# --- FR-11: uncited briefings are unchanged -------------------------------------------------------


async def test_an_uncited_task_has_no_section_and_no_fact_row(app, tmp_path) -> None:
    await _task("task-cf-uncited")
    await _requirements(tmp_path, "task-cf-uncited", [("plain", "FR-1", [], "active")])
    await _task("task-cf-unlinked")

    for task_id in ("task-cf-uncited", "task-cf-unlinked"):
        pack, briefing = await _brief(tmp_path, task_id, f"ent-{task_id}")
        _review_pack, review = await _review(task_id, f"ent-{task_id}-review")
        assert pack.facts == [] and pack.facts_failed is None
        assert HEADING not in briefing and HEADING not in review
        assert await _fact_rows(task_id) == []
