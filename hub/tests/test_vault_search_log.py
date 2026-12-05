"""Agents' vault searches are logged, and the use funnel is a dashboard query
(`agents-can-search-and-navigate-the-vault` FR-10, criterion funnel-queryable).

Every answered agent search writes its agent, run, query, filters and the ids it showed to
`vault_searches`; every first-page read writes its run to `vault_reads`; the requirement index
writes the facts each requirement cites to `spec_requirements.facts`. The funnel query quoted in
the data note (`data_notes.FUNNEL_QUERY`) is run here as quoted, through the dashboard query path.
"""

import asyncio

import pytest
from sqlalchemy import select

from hub import data_notes, vault_access
from hub.dashboard_query import query_reference, run_query
from hub.db.engine import async_session_factory
from hub.db.models import SpecRequirement, VaultRead, VaultSearch

from ._spec_confirmations import confirm_criteria
from .test_spec_documents_api import PATH, _create, _submit, run_headers  # noqa: F401
from .test_vault_readers import AGENT_ACTIONS, _run_headers
from .test_vault_spec_check import JANUARY, _fact, _payload, _requirement, _source


async def _search(app, headers, query: str, **filters):
    got = await app.get(
        f"{AGENT_ACTIONS}/vault/search-entries", params={"query": query, **filters}, headers=headers
    )
    assert got.status_code == 200, got.text
    return got.json()


async def _read(app, headers, entry_id: str):
    got = await app.get(f"{AGENT_ACTIONS}/vault/entries/{entry_id}", headers=headers)
    assert got.status_code == 200, got.text


async def _logged_searches():
    async with async_session_factory() as db:
        return list((await db.execute(select(VaultSearch).order_by(VaultSearch.at))).scalars())


@pytest.mark.asyncio
async def test_funnel_queryable(app, auth_headers, run_headers, tmp_path) -> None:  # noqa: F811
    january = await _source(app, auth_headers, JANUARY, "2026-01-10")
    x = await _fact(app, auth_headers, tmp_path, january, "Refunds up to 300 need none.")
    y = await _fact(app, auth_headers, tmp_path, january, "Refunds are paid in euros.")
    await _create(app, auth_headers)
    saved = await _submit(
        app, run_headers, _payload(_requirement("r1", "Refunds are logged.", [y])), path=PATH
    )
    assert saved.status_code == 200, saved.text
    await confirm_criteria(PATH)

    headers = await _run_headers("run-funnel", "alpha")
    other = await _run_headers("run-other", "beta")
    # A read by another run, and a read before any search, are not reads after a search.
    await _read(app, other, x)
    answer = await _search(app, headers, "refunds", kind="fact")
    shown = [hit["id"] for hit in answer["hits"]]
    assert x in shown and y in shown
    await asyncio.sleep(0.01)
    await _read(app, headers, x)

    logged = await _logged_searches()
    assert len(logged) == 1
    row = logged[0]
    assert (row.agent, row.run_id, row.query) == ("alpha", "run-funnel", "refunds")
    assert row.filters == {"kind": "fact"}
    assert row.shown_ids == shown
    async with async_session_factory() as db:
        reads = [(r.entry_id, r.run_id) for r in (await db.execute(select(VaultRead))).scalars()]
        cites = {
            r.identifier: r.facts for r in (await db.execute(select(SpecRequirement))).scalars()
        }
    assert sorted(reads) == sorted([(x, "run-other"), (x, "run-funnel")])
    assert list(cites.values()) == [[y]]

    result = await run_query("proj-test", data_notes.FUNNEL_QUERY)
    assert result["columns"] == ["Entry", "Shown", "Read after search", "Cited by requirements"]
    funnel = {r[0]: r[1:] for r in result["rows"]}
    assert funnel[x] == [1, 1, 0]
    assert funnel[y] == [1, 0, 1]


@pytest.mark.asyncio
async def test_a_failing_log_write_never_fails_the_search(app, auth_headers, monkeypatch) -> None:
    await _source(app, auth_headers, JANUARY, "2026-01-10")
    headers = await _run_headers("run-unlogged", "alpha")

    async def broken(*_args, **_kwargs):
        raise RuntimeError("database is busy")

    monkeypatch.setattr(vault_access, "record_search", broken)
    answer = await _search(app, headers, "refunds")
    assert "hits" in answer and "total" in answer
    assert await _logged_searches() == []


@pytest.mark.asyncio
async def test_a_refused_search_is_not_logged(app, auth_headers) -> None:
    headers = await _run_headers("run-short", "alpha")
    got = await app.get(
        f"{AGENT_ACTIONS}/vault/search-entries", params={"query": "r"}, headers=headers
    )
    assert got.status_code == 400
    assert await _logged_searches() == []


def test_the_data_note_describes_the_tables_and_the_funnel() -> None:
    text = data_notes.NOTE_TEXT
    for name in ("vault_searches", "vault_reads", "spec_requirements.facts", "shown_ids"):
        assert name in text
    assert data_notes.FUNNEL_QUERY in text
    reference = query_reference(["vault_searches", "vault_reads", "spec_requirements"])
    tables = {t["name"]: t for t in reference["tables"]}
    assert {"vault_searches", "vault_reads", "spec_requirements"} <= set(tables)
