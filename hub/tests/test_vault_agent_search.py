"""Agents search the vault (`agents-can-search-and-navigate-the-vault` FR-1 to FR-4).

`GET /agent-actions/vault/search-entries` and the `vault_search` tool answer at most five sources
and facts matching a query, best first, each saying why it matched, with the total; filters that
leave nothing say how many match without them. Archived entries and text held on another machine
are never answered. The operator's `GET /vault/search` is unchanged (`test_vault_text_search.py`).
"""

import json
from pathlib import Path
from typing import List, Optional

import pytest

from hub import vault

from .test_vault import _foreign_stub
from .test_vault_readers import AGENT_ACTIONS, _run_headers

QUOTE = "Line one."


def _private(tmp_path: Path) -> Path:
    return tmp_path / "private-vault"


def _source(
    root: Path,
    name: str,
    content: str = "Line one.\nLine two.\n",
    *,
    dated: Optional[str] = None,
    type: str = "document",  # noqa: A002
) -> str:
    return vault.add_source(
        root,
        _private(root),
        name=name,
        type=type,
        content=content,
        visibility="tracked",
        dated=dated,
    )["id"]


def _fact(root: Path, claim: str, *sources: str, aliases: Optional[List[str]] = None) -> str:
    meta = vault.add_fact(
        root,
        _private(root),
        claim=claim,
        citations=[{"source": s, "quote": QUOTE, "line_start": 1, "line_end": 1} for s in sources],
        visibility="tracked",
        made_by={"job": "vault-distillation", "model": "m"},
    )
    if aliases is not None:
        path = root / "knowledge" / "facts" / f"{meta['id']}.json"
        written = json.loads(path.read_text(encoding="utf-8"))
        written["aliases"] = aliases
        path.write_text(json.dumps(written), encoding="utf-8")
    return meta["id"]


def _archive(root: Path, source_id: str) -> None:
    path = root / "knowledge" / "sources" / f"{source_id}.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    meta["archived_at"] = "2026-12-01T00:00:00.000000Z"
    path.write_text(json.dumps(meta), encoding="utf-8")


def _search(root: Path, query: str, **filters):
    return vault.search_entries(root, _private(root), query, **filters)


def test_caps_and_excludes(tmp_path) -> None:
    home = _source(tmp_path, "Release call", dated="2026-11-01")
    facts = [_fact(tmp_path, f"Landing rule number {i}.", home) for i in range(8)]
    archived = _source(tmp_path, "Old landing notes", "landing\n")
    _archive(tmp_path, archived)
    private = _foreign_stub(tmp_path)
    stub = tmp_path / "knowledge" / "sources" / f"{private}.json"
    held = json.loads(stub.read_text(encoding="utf-8"))
    held["name"] = "Landing on another machine"
    stub.write_text(json.dumps(held), encoding="utf-8")

    answer = _search(tmp_path, "landing")
    ids = [hit["id"] for hit in answer["hits"]]
    assert len(ids) == 5
    assert answer["total"] == 8
    assert set(ids) <= set(facts)
    assert archived not in ids and private not in ids
    assert "unfiltered_total" not in answer

    with pytest.raises(vault.VaultError, match="at least 2 characters"):
        _search(tmp_path, "l")
    with pytest.raises(vault.VaultError, match="at least 2 characters"):
        _search(tmp_path, "  x  ")


def test_rank_more_terms_first(tmp_path) -> None:
    old = _source(tmp_path, "Old call", dated="2026-01-01")
    new = _source(tmp_path, "New call", dated="2026-11-01")
    both = _fact(tmp_path, "The generated bundle is refreshed with make ui.", old)
    body = _source(
        tmp_path,
        "UI notes",
        "Never hand-edit the generated files.\nThe bundle ships.\n",
        dated="2026-06-01",
    )
    one = _fact(tmp_path, "Commit the bundle with its source.", new)

    hits = _search(tmp_path, "generated bundle")["hits"]
    ids = [hit["id"] for hit in hits]
    assert ids.index(both) < ids.index(one) < ids.index(body), hits  # facts lead
    assert ids[0] == both


def test_rank_a_rarer_word_weighs_more(tmp_path) -> None:
    home = _source(tmp_path, "Call", dated="2026-01-01")
    for i in range(5):
        _fact(tmp_path, f"Common thing {i}.", home)
    rare = _fact(tmp_path, "A zebra rule.", home)
    common = _fact(tmp_path, "One more common rule.", home)  # newer, but a commoner word
    ids = [hit["id"] for hit in _search(tmp_path, "zebra common")["hits"]]
    assert ids.index(rare) < ids.index(common)


def test_rank_ignores_the_lesson_mark(tmp_path) -> None:
    lesson = vault.add_source(
        tmp_path,
        _private(tmp_path),
        name="Build retrospective of X, 2026-11-30",
        type="document",
        content="The merge lesson.\n",
        visibility="tracked",
        dated="2026-11-30",
        added_by="manager",
    )["id"]
    plain = _source(tmp_path, "Plain call", "The merge note.\n", dated="2026-11-29")
    hits = _search(tmp_path, "merge")["hits"]
    assert [h["id"] for h in hits] == [lesson, plain]  # newer first, the mark weighs nothing
    assert [h["lesson"] for h in hits] == [True, False]


def test_hit_shape(tmp_path, monkeypatch) -> None:
    from hub import worker

    def _no_worker(*args, **kwargs):
        raise AssertionError("a search must not ask a model anything")

    monkeypatch.setattr(worker, "run_worker", _no_worker)
    src_a = _source(tmp_path, "Release call")
    long_claim = "The UI bundle is committed with its source. " + "x" * 400
    fact = _fact(tmp_path, long_claim, src_a, aliases=["refresh", "rebuild"])

    answer = _search(tmp_path, "refresh bundle")
    assert answer["total"] == 1
    (hit,) = answer["hits"]
    assert hit["id"] == fact
    assert hit["kind"] == "fact"
    assert hit["text"] == long_claim[:300]
    assert hit["matched"] == [
        {"term": "refresh", "where": "alias"},
        {"term": "bundle", "where": "text"},
    ]
    assert hit["cites"] == [src_a]
    assert hit["lesson"] is False
    assert "'refresh' in an alias" in hit["why"] and src_a in hit["why"]

    source_hit = _search(tmp_path, "release")["hits"][0]
    assert source_hit["kind"] == "source" and "cites" not in source_hit
    assert source_hit["matched"] == [{"term": "release", "where": "name"}]


def test_filter_empty_says_count(tmp_path) -> None:
    home = _source(tmp_path, "Call", dated="2026-11-20")
    facts = {_fact(tmp_path, f"Merge rule {i}.", home) for i in range(3)}

    dated = _search(tmp_path, "merge", since="2026-12-01")
    assert dated["hits"] == [] and dated["total"] == 0
    assert dated["unfiltered_total"] == 3

    kind = _search(tmp_path, "merge", kind="fact")
    assert {hit["id"] for hit in kind["hits"]} == facts
    assert kind["total"] == 3 and "unfiltered_total" not in kind


def test_filter_type_and_source(tmp_path) -> None:
    a = _source(tmp_path, "Merge call", "merge\n", type="transcript")
    b = _source(tmp_path, "Merge rules", "merge\n", type="rules")
    on_a = _fact(tmp_path, "Merge on a.", a)
    _fact(tmp_path, "Merge on b.", b)
    assert [h["id"] for h in _search(tmp_path, "merge", type="rules")["hits"]] == [b]
    assert {h["id"] for h in _search(tmp_path, "merge", source=a)["hits"]} == {a, on_a}
    assert _search(tmp_path, "merge", kind="source", type="fact")["unfiltered_total"] == 4
    for bad in ({"kind": "rule"}, {"type": "memo"}, {"since": "1 Dec"}, {"source": "fct-1"}):
        with pytest.raises(vault.VaultError):
            _search(tmp_path, "merge", **bad)


@pytest.mark.asyncio
async def test_route_answers_the_search(app, auth_headers, tmp_path) -> None:
    from .test_vault_readers import _source as upload

    await upload(app, auth_headers, "Landing call")
    headers = await _run_headers("run-search", "alpha")
    got = await app.get(
        f"{AGENT_ACTIONS}/vault/search-entries", params={"query": "landing"}, headers=headers
    )
    assert got.status_code == 200, got.text
    assert got.json()["total"] == 1
    assert got.json()["hits"][0]["matched"] == [{"term": "landing", "where": "name"}]

    short = await app.get(
        f"{AGENT_ACTIONS}/vault/search-entries", params={"query": "l"}, headers=headers
    )
    assert short.status_code == 400 and "2 characters" in short.json()["detail"]
    bad = await app.get(
        f"{AGENT_ACTIONS}/vault/search-entries",
        params={"query": "landing", "kind": "rule"},
        headers=headers,
    )
    assert bad.status_code == 400 and "kind" in bad.json()["detail"]


# ---------------------------------------------------------------------------
# lessons-are-items-with-a-trigger-scope-and-life-cycle FR-12 search-defaults-to-promoted
# ---------------------------------------------------------------------------


def _lessons_in_every_state(root: Path, private: Path) -> dict:
    """A lesson in each state, all matching "frobnicate"."""
    from hub import lessons

    ids = {}
    for state in vault.LESSON_STATES:
        written = lessons.write_candidate(
            root,
            private,
            rule=f"Frobnicate with care ({state}).",
            reason="A reviewer sent it back.",
            cites=["ttr-1"],
            origin={"kind": "send-back", "build": "build-1", "transition": "ttr-1"},
            paths=["frob.py"],
            made_by={"job": "send-back-lessons"},
        )
        vault.update_lesson(root, private, written["id"], lambda b, s=state: {**b, "state": s})
        ids[state] = written["id"]
    return ids


def test_search_answers_only_promoted_lessons_unless_asked(tmp_path) -> None:
    ids = _lessons_in_every_state(tmp_path, _private(tmp_path))
    note = _source(tmp_path, "Frobnicate notes", "frobnicate\n", type="note")

    plain = _search(tmp_path, "frobnicate")
    assert {h["id"] for h in plain["hits"]} == {ids["promoted"], note}
    promoted = next(h for h in plain["hits"] if h["id"] == ids["promoted"])
    assert promoted["state"] == "promoted" and promoted["lesson"] is True
    assert "a promoted lesson" in promoted["why"]
    assert "state" not in next(h for h in plain["hits"] if h["id"] == note)

    for state in vault.LESSON_STATES:
        asked = _search(tmp_path, "frobnicate", state=state)
        # Lessons in that state only; entries that are not lessons pass as before.
        assert {h["id"] for h in asked["hits"]} == {ids[state], note}, state

    assert _search(tmp_path, "frobnicate", type="note")["hits"][0]["id"] == note
    assert [h["id"] for h in _search(tmp_path, "frobnicate", type="lesson")["hits"]] == [
        ids["promoted"]
    ]
    with pytest.raises(vault.VaultError, match="state"):
        _search(tmp_path, "frobnicate", state="approved")


@pytest.mark.asyncio
async def test_route_search_state(app, auth_headers, tmp_path) -> None:
    settings = await app.get("/api/v1/projects/proj-test/vault/settings", headers=auth_headers)
    ids = _lessons_in_every_state(tmp_path, Path(settings.json()["effective_private_location"]))
    headers = await _run_headers("run-lesson-search", "alpha")

    async def found(**params):
        got = await app.get(
            f"{AGENT_ACTIONS}/vault/search-entries",
            params={"query": "frobnicate", **params},
            headers=headers,
        )
        return got

    plain = await found()
    assert plain.status_code == 200, plain.text
    assert [h["id"] for h in plain.json()["hits"]] == [ids["promoted"]]
    rejected = await found(state="rejected")
    assert [h["id"] for h in rejected.json()["hits"]] == [ids["rejected"]]
    bad = await found(state="approved")
    assert bad.status_code == 400 and "state" in bad.json()["detail"]


@pytest.mark.asyncio
async def test_agent_map_lists_only_the_promoted_lesson(app, auth_headers, tmp_path) -> None:
    """The agents' `vault_map` hides candidate, rejected and retired lessons, as their search
    does by default; the operator's own map still lists every one (LAITS-9)."""
    settings = await app.get("/api/v1/projects/proj-test/vault/settings", headers=auth_headers)
    private = Path(settings.json()["effective_private_location"])
    ids = _lessons_in_every_state(tmp_path, private)
    note = _source(tmp_path, "Frobnicate notes", "frobnicate\n", type="note")
    headers = await _run_headers("run-lesson-map", "alpha")

    got = await app.get(f"{AGENT_ACTIONS}/vault/map", headers=headers)
    assert got.status_code == 200, got.text
    listed = {e["id"] for e in got.json()["entries"]}
    assert listed == {ids["promoted"], note}
    assert got.json()["total"] == 2
    lessons_only = await app.get(
        f"{AGENT_ACTIONS}/vault/map", params={"type": "lesson"}, headers=headers
    )
    assert [e["id"] for e in lessons_only.json()["entries"]] == [ids["promoted"]]

    operator = await app.get("/api/v1/projects/proj-test/vault/map", headers=auth_headers)
    assert operator.status_code == 200, operator.text
    assert set(ids.values()) <= {e["id"] for e in operator.json()["entries"]}
