"""Build-retrospective lessons are marked as lessons (`agents-can-search-and-navigate-the-vault`
FR-7, criterion lesson-mark).

A source the retrospective added, before this change (the manager's, named 'Build retrospective
of ...') or after it (`made_by: {job: build-retrospective}`), and a fact citing only such sources,
read `lesson: true` in search hits, the map and a read; a fact that also cites another source, and
any source the operator or an agent added, do not. Computed on read, never stored, and weighing
nothing in the search's order.
"""

import json
from pathlib import Path

import pytest

from hub import build_retrospective, manager, vault

from .test_vault_readers import AGENT_ACTIONS, _run_headers

BASE = "/api/v1/projects/proj-test"
QUOTE = "Line one."
CONTENT = "Line one.\nThe landing order matters.\n"


def _source(root: Path, private: Path, name: str, dated: str, **who) -> str:
    return vault.add_source(
        root,
        private,
        name=name,
        type="document",
        content=CONTENT,
        visibility="tracked",
        dated=dated,
        **who,
    )["id"]


def _fact(root: Path, private: Path, claim: str, *sources: str) -> str:
    return vault.add_fact(
        root,
        private,
        claim=claim,
        citations=[{"source": s, "quote": QUOTE, "line_start": 1, "line_end": 1} for s in sources],
        visibility="tracked",
        made_by={"job": "vault-distillation", "model": "m"},
    )["id"]


def _fixture(root: Path, private: Path) -> dict:
    ids = {
        "old_lesson": _source(
            root,
            private,
            "Build retrospective of Planner, 2026-11-01",
            "2026-11-01",
            added_by="manager",
        ),
        "new_lesson": _source(
            root,
            private,
            "Build retrospective of Router, 2026-11-02",
            "2026-11-02",
            added_by="manager",
            made_by={"job": vault.LESSON_JOB},
        ),
        "lookalike": _source(
            root, private, "Build retrospective of my own, 2026-11-03", "2026-11-03"
        ),
        "agent_lookalike": _source(
            root,
            private,
            "Build retrospective of theirs, 2026-11-03",
            "2026-11-03",
            added_by="alpha",
        ),
        "plain": _source(root, private, "Release call", "2026-11-04"),
    }
    ids["lesson_fact"] = _fact(root, private, "The landing order is fixed.", ids["old_lesson"])
    ids["mixed_fact"] = _fact(
        root, private, "The landing order is reviewed.", ids["old_lesson"], ids["plain"]
    )
    return ids


LESSONS = {"old_lesson", "new_lesson", "lesson_fact"}


def test_the_retrospective_job_is_named_alike() -> None:
    assert vault.LESSON_JOB == manager.BUILD_RETROSPECTIVE


def test_the_retrospective_records_what_made_its_source() -> None:
    import inspect

    text = inspect.getsource(build_retrospective._add_lessons)
    assert 'made_by={"job": vault.LESSON_JOB}' in text
    assert 'added_by="manager"' in text


@pytest.mark.asyncio
async def test_lesson_mark(app, auth_headers, tmp_path, monkeypatch) -> None:
    private = vault.default_private_location("proj-test")
    ids = _fixture(tmp_path, private)
    expected = {key: key in LESSONS for key in ids}
    by_id = {entry_id: key for key, entry_id in ids.items()}

    # Search: every entry holds 'landing'.
    found = vault.search_entries(tmp_path, private, "landing")
    assert found["total"] == len(ids)
    headers = await _run_headers("run-lessons", "alpha")
    routed = await app.get(
        f"{AGENT_ACTIONS}/vault/search-entries", params={"query": "landing"}, headers=headers
    )
    assert routed.status_code == 200, routed.text
    for hit in routed.json()["hits"]:
        assert hit["lesson"] is expected[by_id[hit["id"]]], hit

    # All seven, five at a time by kind, so each is seen as a hit.
    hits = []
    for kind in ("source", "fact"):
        hits += vault.search_entries(tmp_path, private, "landing", kind=kind)["hits"]
    assert {by_id[h["id"]]: h["lesson"] for h in hits} == expected

    # Read each, through the agents' route.
    for key, entry_id in ids.items():
        got = await app.get(f"{AGENT_ACTIONS}/vault/entries/{entry_id}", headers=headers)
        assert got.status_code == 200, got.text
        assert got.json()["lesson"] is expected[key], key

    # The map, through the agents' route.
    mapped = await app.get(f"{AGENT_ACTIONS}/vault/map", headers=headers)
    assert mapped.status_code == 200, mapped.text
    listed = {e["id"]: e["lesson"] for e in mapped.json()["entries"]}
    assert {by_id[i]: mark for i, mark in listed.items()} == expected

    # The mark weighs nothing: the order is the same with it ignored.
    ranked = [h["id"] for h in hits]
    monkeypatch.setattr(vault, "source_is_lesson", lambda meta: False)
    unmarked = []
    for kind in ("source", "fact"):
        unmarked += vault.search_entries(tmp_path, private, "landing", kind=kind)["hits"]
    assert [h["id"] for h in unmarked] == ranked
    assert not any(h["lesson"] for h in unmarked)


def test_lesson_is_not_stored(tmp_path) -> None:
    private = tmp_path / "private-vault"
    ids = _fixture(tmp_path, private)
    for directory in ("sources", "facts"):
        for path in (tmp_path / "knowledge" / directory).glob("*.json"):
            assert "lesson" not in json.loads(path.read_text(encoding="utf-8")), path
    assert vault.read_entry(tmp_path, private, ids["new_lesson"])["lesson"] is True


@pytest.mark.asyncio
async def test_an_agent_named_manager_adding_a_retrospective_lookalike_is_not_a_lesson(
    app, auth_headers, tmp_path
) -> None:
    """'manager' is a name an agent profile may hold, and the older rule reads `added_by`
    'manager' plus the name: every add by path records `made_by`, so neither door's source is
    read as a retrospective's."""
    from .test_vault_paths import _run_headers as _path_run_headers

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "Build retrospective of x.md").write_bytes(b"The landing order matters.\n")
    (workspace / "Build retrospective of y.md").write_bytes(b"The landing order is fixed.\n")
    headers = await _path_run_headers("run-manager", "manager", workspace)

    by_agent = await app.post(
        f"{AGENT_ACTIONS}/vault/paths",
        json={"paths": ["Build retrospective of x.md"], "distil": False},
        headers=headers,
    )
    assert by_agent.status_code == 200, by_agent.text
    by_operator = await app.post(
        f"{BASE}/vault/paths",
        json={"paths": [str(workspace / "Build retrospective of y.md")], "distil": False},
        headers=auth_headers,
    )
    assert by_operator.status_code == 200, by_operator.text
    agent_source = by_agent.json()["results"][0]["source"]
    operator_source = by_operator.json()["results"][0]["source"]
    assert agent_source["added_by"] == "manager"
    assert agent_source["name"].startswith("Build retrospective of ")

    private = vault.default_private_location("proj-test")
    stored = tmp_path / "knowledge" / "sources"
    for source, made_by in (
        (agent_source, {"agent": "manager"}),
        (operator_source, {"operator": True}),
    ):
        assert vault.read_entry(tmp_path, private, source["id"])["lesson"] is False
        meta = json.loads((stored / f"{source['id']}.json").read_text("utf-8"))
        assert meta.get("made_by") == made_by

    for hit in vault.search_entries(tmp_path, private, "landing")["hits"]:
        assert hit["lesson"] is False, hit
    got = await app.get(f"{AGENT_ACTIONS}/vault/entries/{agent_source['id']}", headers=headers)
    assert got.status_code == 200, got.text
    assert got.json()["lesson"] is False
