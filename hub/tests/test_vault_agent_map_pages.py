"""The agents' vault map is paged (`agents-can-search-and-navigate-the-vault` FR-5, criterion
map-pages-cover-once); the operator's map route still answers the whole of it."""

import pytest

from hub import vault

from .test_vault_readers import AGENT_ACTIONS, _run_headers

OPERATOR_MAP = "/api/v1/projects/proj-test/vault/map"


def _fill(root, private, sources: int = 120, facts: int = 0) -> list:
    ids = []
    for n in range(sources):
        ids.append(
            vault.add_source(
                root,
                private,
                name=f"Note {n:03d}",
                type="document",
                content=f"Line one.\nNote number {n}.\n",
                visibility="tracked",
                dated=f"2026-01-{(n % 28) + 1:02d}",
            )["id"]
        )
    for n in range(facts):
        vault.add_fact(
            root,
            private,
            claim=f"Claim {n}.",
            citations=[{"source": ids[n], "quote": "Line one.", "line_start": 1, "line_end": 1}],
            visibility="tracked",
            made_by={"job": "vault-distillation", "model": "m"},
        )
    return ids


@pytest.mark.asyncio
async def test_map_pages_cover_once(app, auth_headers, tmp_path) -> None:
    private = vault.default_private_location("proj-test")
    _fill(tmp_path, private, sources=70, facts=50)
    headers = await _run_headers("run-pages", "alpha")

    whole = await app.get(OPERATOR_MAP, headers=auth_headers)
    assert whole.status_code == 200, whole.text
    everything = [e["id"] for e in whole.json()["entries"]]
    assert len(everything) == 120
    assert "next_cursor" not in whole.json()

    seen, sizes, cursor = [], [], None
    while True:
        params = {"cursor": cursor} if cursor else {}
        page = await app.get(f"{AGENT_ACTIONS}/vault/map", params=params, headers=headers)
        assert page.status_code == 200, page.text
        body = page.json()
        assert body["total"] == 120
        sizes.append(len(body["entries"]))
        seen += [e["id"] for e in body["entries"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert sizes == [50, 50, 20]
    assert seen == everything

    sources = await app.get(
        f"{AGENT_ACTIONS}/vault/map", params={"kind": "source"}, headers=headers
    )
    body = sources.json()
    assert body["total"] == 70 and len(body["entries"]) == 50
    assert {e["kind"] for e in body["entries"]} == {"source"}


@pytest.mark.asyncio
async def test_map_refuses_a_bad_filter_or_cursor(app, tmp_path) -> None:
    headers = await _run_headers("run-pages-bad", "alpha")
    for params in ({"kind": "nope"}, {"cursor": "x"}, {"cursor": "-1"}, {"since": "soon"}):
        refused = await app.get(f"{AGENT_ACTIONS}/vault/map", params=params, headers=headers)
        assert refused.status_code == 400, (params, refused.text)


def test_page_map_filters_by_source_and_date() -> None:
    entries = [
        {
            "id": "src-aaaaaaaaaaaa",
            "kind": "source",
            "type": "document",
            "created_at": "2026-02-01T00:00:00",
        },
        {
            "id": "fct-aaaaaaaaaaaa",
            "kind": "fact",
            "type": "fact",
            "created_at": "2026-02-01T00:00:00",
            "sources": ["src-aaaaaaaaaaaa"],
        },
        {
            "id": "src-bbbbbbbbbbbb",
            "kind": "source",
            "type": "rules",
            "dated": "2025-01-01",
            "created_at": "2026-03-01T00:00:00",
        },
    ]
    assert [e["id"] for e in vault.page_map(entries, source="src-aaaaaaaaaaaa")["entries"]] == [
        "src-aaaaaaaaaaaa",
        "fct-aaaaaaaaaaaa",
    ]
    assert vault.page_map(entries, since="2026-01-01")["total"] == 2
    assert vault.page_map(entries, type="rules")["entries"][0]["id"] == "src-bbbbbbbbbbbb"


@pytest.mark.asyncio
async def test_a_read_between_pages_moves_nothing(app, auth_headers, tmp_path) -> None:
    private = vault.default_private_location("proj-test")
    ids = _fill(tmp_path, private, sources=120)
    headers = await _run_headers("run-pages-read", "alpha")
    operator = (await app.get(OPERATOR_MAP, headers=auth_headers)).json()["entries"]
    first = (await app.get(f"{AGENT_ACTIONS}/vault/map", headers=headers)).json()
    seen = [e["id"] for e in first["entries"]]
    late = operator[110]["id"]
    read = await app.get(f"{AGENT_ACTIONS}/vault/entries/{late}", headers=headers)
    assert read.status_code == 200, read.text
    cursor = first["next_cursor"]
    while cursor:
        page = (
            await app.get(f"{AGENT_ACTIONS}/vault/map", params={"cursor": cursor}, headers=headers)
        ).json()
        seen += [e["id"] for e in page["entries"]]
        cursor = page["next_cursor"]
    assert len(seen) == 120 and set(seen) == set(ids)
