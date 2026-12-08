"""The data note answers the vault funnel per spec document
(`spec-turns-get-the-vault-entries-their-document-needs` FR-7, criterion funnel-query-per-document).

`data_notes.DOCUMENT_FUNNEL_QUERY` is run here as quoted, through the dashboard query path, over
rows written in the order the routes write them: a search, then a later read in the same run.
"""

from datetime import datetime, timedelta, timezone

import pytest

from hub import data_notes
from hub.dashboard_query import run_query
from hub.db.engine import async_session_factory
from hub.db.models import (
    Agent,
    Conversation,
    Run,
    SpecDocument,
    SpecRequirement,
    VaultRead,
    VaultSearch,
)

PROJECT = "proj-test"
T0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)


def _at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _document(doc_id: str, path: str) -> SpecDocument:
    return SpecDocument(id=doc_id, project_id=PROJECT, path=path, title=path)


def _requirement(doc_id: str, facts, state: str = "active") -> SpecRequirement:
    return SpecRequirement(
        id=f"req-{doc_id}-{state}",
        project_id=PROJECT,
        document_id=doc_id,
        identifier="FR-1" if state == "active" else "FR-2",
        key=f"r-{state}",
        state=state,
        digest="d",
        facts=facts,
    )


def _conversation(conv_id: str, doc_id) -> Conversation:
    return Conversation(id=conv_id, project_id=PROJECT, agent="alpha", spec_document_id=doc_id)


def _run(run_id: str, conv_id) -> Run:
    return Run(
        id=run_id,
        project_id=PROJECT,
        agent="alpha",
        status="completed",
        turn_depth=0,
        conversation_id=conv_id,
    )


def _search(search_id: str, run_id: str, shown, at: int) -> VaultSearch:
    return VaultSearch(
        id=search_id,
        project_id=PROJECT,
        agent="alpha",
        run_id=run_id,
        query="refunds",
        filters={},
        shown_ids=shown,
        at=_at(at),
    )


def _read(read_id: str, run_id: str, entry: str, at: int) -> VaultRead:
    return VaultRead(
        id=read_id, project_id=PROJECT, entry_id=entry, agent="alpha", run_id=run_id, at=_at(at)
    )


async def _funnel() -> dict:
    result = await run_query(PROJECT, data_notes.DOCUMENT_FUNNEL_QUERY)
    assert result["columns"] == [
        "Document",
        "Searches",
        "Shown",
        "Read after search",
        "Cited facts",
    ]
    return {row[0]: row[1:] for row in result["rows"]}


async def _write(*rows) -> None:
    async with async_session_factory() as db:
        db.add(Agent(id="agent-alpha", project_id=PROJECT, name="alpha"))
        await db.flush()
        for row in rows:
            db.add(row)
            await db.flush()
        await db.commit()


@pytest.mark.asyncio
async def test_the_per_document_funnel_counts_searches_shown_reads_and_cited(app) -> None:
    await _write(
        _document("doc-a", "spec/a"),
        _document("doc-b", "spec/b"),
        _conversation("conv-a", "doc-a"),
        _conversation("conv-b", "doc-b"),
        _run("run-a", "conv-a"),
        _requirement("doc-a", ["fct-a"]),
        _requirement("doc-a", ["fct-gone"], state="retired"),
        _search("srch-a", "run-a", ["fct-a", "fct-b"], at=10),
        _read("read-a", "run-a", "fct-a", at=20),
    )
    funnel = await _funnel()
    assert funnel["spec/a"] == [1, 2, 1, 1]
    assert funnel["spec/b"] == [0, 0, 0, 0]


@pytest.mark.asyncio
async def test_a_read_before_the_search_or_in_another_run_is_not_counted(app) -> None:
    await _write(
        _document("doc-a", "spec/a"),
        _conversation("conv-a", "doc-a"),
        _run("run-a", "conv-a"),
        _run("run-other", "conv-a"),
        _read("read-before", "run-a", "fct-a", at=5),  # reversed: read first, searched later
        _search("srch-a", "run-a", ["fct-a", "fct-b"], at=10),
        _read("read-elsewhere", "run-other", "fct-b", at=20),  # another run's read
    )
    assert (await _funnel())["spec/a"] == [1, 2, 0, 0]


@pytest.mark.asyncio
async def test_several_conversations_count_each_search_once_and_no_document_counts_for_none(
    app,
) -> None:
    await _write(
        _document("doc-a", "spec/a"),
        _conversation("conv-1", "doc-a"),
        _conversation("conv-2", "doc-a"),
        _conversation("conv-free", None),
        _run("run-1", "conv-1"),
        _run("run-2", "conv-2"),
        _run("run-free", "conv-free"),
        _run("run-none", None),
        _search("srch-1", "run-1", ["fct-a"], at=10),
        _search("srch-2", "run-2", ["fct-a"], at=11),
        _search("srch-free", "run-free", ["fct-a"], at=12),
        _search("srch-none", "run-none", ["fct-a"], at=13),
    )
    assert (await _funnel())["spec/a"] == [2, 2, 0, 0]


def test_the_data_note_quotes_the_per_document_funnel() -> None:
    assert data_notes.DOCUMENT_FUNNEL_QUERY in data_notes.NOTE_TEXT
    assert data_notes.DOCUMENT_FUNNEL_SECTION in data_notes.NOTE_TEXT
