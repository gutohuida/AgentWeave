"""The manager distils vault sources into cited facts.

`the-manager-distils-vault-sources-into-cited-facts` (Tier 2). The worker is faked throughout: a
test hands `distillation.run_worker` the facts a model would answer, so what is checked is what the
Hub does with them -- where quotes are found, which facts are kept, what is written where, and
what is recorded. The real spawn is the acceptance drive's (`scripts/drive/d1016_distillation.py`).
"""

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import literal_column, select

from hub import distillation, manager, vault
from hub.db.engine import async_session_factory
from hub.db.models import EventLog
from hub.worker import WorkerResult

BASE = "/api/v1/projects/proj-test"
JOB = "vault-distillation"
HAIKU = "claude-haiku-4-5-20251001"
TRANSCRIPT = (
    "Kickoff with Acme.\n"
    "Dana: customers may return goods\n"
    "within 30 days of purchase.\n"
    "Dana: the refund limit is 437 euros.\n"
)


class _Worker:
    """Stands in for `run_worker`: answers each call with the next scripted answer.

    An answer is a list of (claim, [quotes]) pairs, or None for a spawn that failed."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.calls: list = []

    async def __call__(self, **kwargs) -> WorkerResult:
        self.calls.append(kwargs)
        answer = self.answers.pop(0) if self.answers else []
        if callable(answer):
            answer = answer(kwargs["prompt"])
        if answer is None:
            return WorkerResult("spawn_failed", error="boom")
        parsed = distillation.Distilled(
            facts=[distillation.FactDraft(claim=claim, quotes=quotes) for claim, quotes in answer]
        )
        return WorkerResult("ok", parsed=parsed)


@pytest.fixture
def worker(monkeypatch):
    def install(*answers) -> _Worker:
        fake = _Worker(*answers)
        monkeypatch.setattr(distillation, "run_worker", fake)
        return fake

    return install


async def _runner(app, auth_headers, model=HAIKU) -> str:
    payload = {"name": "distiller", "cli": "claude", "model": model}
    created = await app.post(f"{BASE}/runners", json=payload, headers=auth_headers)
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _enable(app, auth_headers, **fields) -> dict:
    patched = await app.patch(
        f"{BASE}/manager/jobs/{JOB}", json={"enabled": True, **fields}, headers=auth_headers
    )
    assert patched.status_code == 200, patched.text
    return patched.json()


async def _upload(app, auth_headers, content=TRANSCRIPT, **fields) -> dict:
    body = {"name": "Acme kickoff", "type": "transcript", "content": content, **fields}
    created = await app.post(f"{BASE}/vault/sources", json=body, headers=auth_headers)
    assert created.status_code == 201, created.text
    return created.json()


async def _distil(app, auth_headers, source_id: str):
    return await app.post(f"{BASE}/vault/sources/{source_id}/distil", headers=auth_headers)


async def _firings() -> list:
    async with async_session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(EventLog)
                    .where(EventLog.event_type == manager.FIRED_EVENT)
                    .order_by(EventLog.timestamp, literal_column("event_logs.rowid"))
                )
            )
            .scalars()
            .all()
        )
    return [row.data for row in rows if (row.data or {}).get("job") == JOB]


def _facts(folder: Path) -> list:
    if not folder.is_dir():
        return []
    return [
        json.loads(path.read_text(encoding="utf-8")) for path in sorted(folder.glob("fct-*.json"))
    ]


def _files(root: Path) -> list:
    if not root.exists():
        return []
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# distillation-job
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_job_is_listed_disabled_with_nothing_chosen(app, auth_headers) -> None:
    listed = await app.get(f"{BASE}/manager/jobs", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    job = next(job for job in listed.json()["jobs"] if job["key"] == JOB)
    assert job["enabled"] is False
    assert job["runner_id"] is None and job["model"] is None
    assert job["trigger"] == "source_uploaded"
    assert job["title"] and job["description"]


@pytest.mark.asyncio
async def test_the_jobs_model_wins_over_the_runners(app, auth_headers, worker) -> None:
    fake = worker([], [])
    runner_id = await _runner(app, auth_headers)
    await _enable(app, auth_headers, runner_id=runner_id)
    source = await _upload(app, auth_headers)
    assert fake.calls[-1]["model"] == HAIKU
    assert fake.calls[-1]["runner_id"] == runner_id

    await _enable(app, auth_headers, model="claude-sonnet-5-5")
    answered = await _distil(app, auth_headers, source["id"])
    assert answered.status_code == 202, answered.text
    assert fake.calls[-1]["model"] == "claude-sonnet-5-5"


@pytest.mark.asyncio
async def test_with_no_runner_nothing_is_spawned_or_recorded(app, auth_headers, worker) -> None:
    fake = worker()
    await _enable(app, auth_headers)
    source = await _upload(app, auth_headers)
    refused = await _distil(app, auth_headers, source["id"])
    assert refused.status_code == 409, refused.text
    assert "runner" in refused.json()["detail"].lower()
    assert fake.calls == []
    # Nothing spawned; the upload's own background start says it did nothing and why (F626),
    # and the refused Distil adds nothing to that.
    for _ in range(50):
        firings = await _firings()
        if firings:
            break
        await asyncio.sleep(0.1)
    assert [(f["outcome"], "no runner" in f["detail"]) for f in firings] == [("failed", True)]


# ---------------------------------------------------------------------------
# fact-cited
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_quotes_are_found_in_the_source_and_unfound_ones_drop_the_fact(
    app, auth_headers, worker, tmp_path
) -> None:
    worker(
        [
            ("The refund limit without approval is 437 euros.", ["the refund limit is 437 euros."]),
            # The model joined two lines with one space: found with whitespace collapsed.
            (
                "Goods may be returned within 30 days.",
                ["customers may return goods within 30 days of purchase."],
            ),
            ("Deliveries happen on weekdays.", ["Deliveries happen only on weekdays."]),
        ]
    )
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    source = await _upload(app, auth_headers)

    facts = {fact["claim"]: fact for fact in _facts(tmp_path / "knowledge" / "facts")}
    assert set(facts) == {
        "The refund limit without approval is 437 euros.",
        "Goods may be returned within 30 days.",
    }
    refund = facts["The refund limit without approval is 437 euros."]
    assert refund["id"].startswith("fct-") and len(refund["id"]) == 16
    assert refund["visibility"] == "tracked"
    assert refund["made_by"] == {"job": JOB, "model": HAIKU}
    assert refund["citations"] == [
        {
            "source": source["id"],
            "quote": "the refund limit is 437 euros.",
            "line_start": 4,
            "line_end": 4,
        }
    ]
    returns = facts["Goods may be returned within 30 days."]["citations"][0]
    assert (returns["line_start"], returns["line_end"]) == (2, 3)

    [firing] = await _firings()
    assert firing["outcome"] == "written"
    assert firing["subject"] == {"source": source["id"]}
    assert firing["trigger"] == "source_uploaded"
    assert firing["model"] == HAIKU
    assert "2 facts stored" in firing["detail"] and "1 dropped" in firing["detail"]


def test_locate_spans_and_misses() -> None:
    text = "one\ntwo three\nfour\n  five   six\n"
    assert distillation.locate(text, "two three") == (2, 2)
    assert distillation.locate(text, "three\nfour") == (2, 3)
    assert distillation.locate(text, "three four five six") == (2, 4)
    assert distillation.locate(text, "seven") is None
    assert distillation.locate(text, "   ") is None


# ---------------------------------------------------------------------------
# pieces-and-firings
# ---------------------------------------------------------------------------


def _long_source() -> str:
    return "".join(f"line {i:05d} ".ljust(99, "x") + "\n" for i in range(1200))


def test_pieces_are_at_most_the_limit_and_end_at_a_line_break() -> None:
    text = _long_source()
    assert len(text) == 120_000
    pieces = distillation.pieces(text)
    assert len(pieces) == 3
    assert "".join(pieces) == text
    for piece in pieces:
        assert len(piece) <= distillation.PIECE_CHARS
        assert piece.endswith("\n")


def _quote_first_line(prompt: str):
    marker = prompt.index("line ", prompt.index(distillation.SOURCE_START))
    line = prompt[marker : prompt.index("\n", marker)]
    return [(f"A fact from {line[:10]}.", [line])]


@pytest.mark.asyncio
async def test_each_piece_is_one_spawn_and_one_firing(app, auth_headers, worker) -> None:
    fake = worker(_quote_first_line, None, _quote_first_line)
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    await _upload(app, auth_headers, content=_long_source())
    assert len(fake.calls) == 3
    assert [f["outcome"] for f in await _firings()] == ["written", "failed", "written"]
    assert all(call["kind"] == JOB for call in fake.calls)


# ---------------------------------------------------------------------------
# distil-on-upload, distil-route
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_disabled_job_spawns_nothing_on_upload(app, auth_headers, worker, tmp_path) -> None:
    fake = worker()
    runner_id = await _runner(app, auth_headers)
    await _enable(app, auth_headers, runner_id=runner_id)
    patched = await app.patch(
        f"{BASE}/manager/jobs/{JOB}", json={"enabled": False}, headers=auth_headers
    )
    assert patched.status_code == 200
    source = await _upload(app, auth_headers)
    assert fake.calls == []
    assert await _firings() == []
    assert not (tmp_path / "knowledge" / "facts").exists()

    refused = await _distil(app, auth_headers, source["id"])
    assert refused.status_code == 409, refused.text
    assert "disabled" in refused.json()["detail"].lower()


@pytest.mark.asyncio
async def test_the_route_refuses_what_it_cannot_distil(app, auth_headers, worker, tmp_path) -> None:
    worker()
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    missing = await _distil(app, auth_headers, "src-ffffffffffff")
    assert missing.status_code == 404, missing.text

    sources = tmp_path / "knowledge" / "sources"
    sources.mkdir(parents=True)
    stub = {
        "id": "src-0123456789ab",
        "name": "Colleague's notes",
        "type": "note",
        "visibility": "private",
        "created_at": "2026-10-01T00:00:00.000000Z",
        "holder": "colleague-laptop",
    }
    (sources / "src-0123456789ab.json").write_text(json.dumps(stub), encoding="utf-8")
    foreign = await _distil(app, auth_headers, "src-0123456789ab")
    assert foreign.status_code == 409, foreign.text
    assert "colleague-laptop" in foreign.json()["detail"]


@pytest.mark.asyncio
async def test_a_run_that_stores_nothing_keeps_the_facts_and_one_that_stores_replaces(
    app, auth_headers, worker, tmp_path
) -> None:
    worker(
        [("Refunds up to 437 euros need no approval.", ["the refund limit is 437 euros."])],
        [("Invented.", ["not in the source at all"])],
        [("Returns within 30 days.", ["within 30 days of purchase."])],
    )
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    source = await _upload(app, auth_headers)
    folder = tmp_path / "knowledge" / "facts"
    [first] = _facts(folder)

    assert (await _distil(app, auth_headers, source["id"])).status_code == 202
    assert [fact["id"] for fact in _facts(folder)] == [first["id"]]

    assert (await _distil(app, auth_headers, source["id"])).status_code == 202
    kept, replacement = sorted(_facts(folder), key=lambda f: "superseded_at" not in f)
    assert replacement["claim"] == "Returns within 30 days."
    assert "superseded_at" not in replacement
    # The earlier fact is superseded, not deleted: same id, claim and citations.
    assert kept["id"] == first["id"] and kept["superseded_by"] == source["id"]
    assert kept["claim"] == first["claim"] and kept["citations"] == first["citations"]
    assert [f["outcome"] for f in await _firings()] == ["written", "empty", "written"]


@pytest.mark.asyncio
async def test_ac_moved_keeps_id(app, auth_headers, worker, tmp_path) -> None:
    quote = "the refund limit is 437 euros."
    worker(
        [("Refunds up to 437 euros need no approval.", [quote])],
        [("Refunds up to 437 euros need no approval.", [quote])],
    )
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    source = await _upload(app, auth_headers)
    folder = tmp_path / "knowledge" / "facts"
    [first] = _facts(folder)
    assert first["citations"][0]["line_start"] == 4

    path = tmp_path / "knowledge" / "sources" / f"{source['id']}.md"
    path.write_text("Preface.\nMore preface.\n" + TRANSCRIPT, encoding="utf-8")
    assert (await _distil(app, auth_headers, source["id"])).status_code == 202

    [again] = _facts(folder)
    assert again["id"] == first["id"]
    assert "superseded_at" not in again
    assert (again["citations"][0]["line_start"], again["citations"][0]["line_end"]) == (6, 6)


@pytest.mark.asyncio
async def test_an_edit_inserting_lines_and_changing_one_fact(
    app, auth_headers, worker, tmp_path
) -> None:
    note = "Problems\nF-1 the map is slow: open\nF-2 the tab flickers: open\n"
    f1, f2 = "F-1 the map is slow: open", "F-2 the tab flickers: open"
    worker(
        [("Problems", ["Problems"]), ("F-1 is open", [f1]), ("F-2 is open", [f2])],
        [
            ("Problems", ["Problems"]),
            ("Owner is the platform team", ["Owner: the platform team."]),
            ("Reviewed weekly", ["Reviewed weekly."]),
            ("F-1 is cleared", ["F-1 the map is slow: cleared"]),
            ("F-2 is open", [f2]),
        ],
    )
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    source = await _upload(app, auth_headers, content=note)
    folder = tmp_path / "knowledge" / "facts"
    by_claim = {f["claim"]: f for f in _facts(folder)}
    header, old_f1, old_f2 = (by_claim[c] for c in ("Problems", "F-1 is open", "F-2 is open"))

    path = tmp_path / "knowledge" / "sources" / f"{source['id']}.md"
    path.write_text(
        "Problems\nOwner: the platform team.\nReviewed weekly.\n"
        "F-1 the map is slow: cleared\nF-2 the tab flickers: open\n",
        encoding="utf-8",
    )
    assert (await _distil(app, auth_headers, source["id"])).status_code == 202

    now = {f["id"]: f for f in _facts(folder)}
    assert now[header["id"]]["citations"][0]["line_start"] == 1
    assert now[old_f2["id"]]["citations"][0]["line_start"] == 5
    assert "superseded_at" not in now[old_f2["id"]]
    assert now[old_f1["id"]]["superseded_by"] == source["id"]
    claims = {f["claim"] for f in now.values() if "superseded_at" not in f}
    assert {"Owner is the platform team", "Reviewed weekly", "F-1 is cleared"} <= claims


@pytest.mark.asyncio
async def test_ac_superseded(app, auth_headers, worker, tmp_path) -> None:
    worker(
        [
            ("Refunds up to 437 euros need no approval.", ["the refund limit is 437 euros."]),
            ("Returns within 30 days.", ["within 30 days of purchase."]),
        ],
        [("Returns within 30 days.", ["within 30 days of purchase."])],
        [("Returns within 30 days.", ["within 30 days of purchase."])],
    )
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    source = await _upload(app, auth_headers)
    folder = tmp_path / "knowledge" / "facts"
    by_claim = {f["claim"]: f for f in _facts(folder)}
    a = by_claim["Refunds up to 437 euros need no approval."]

    assert (await _distil(app, auth_headers, source["id"])).status_code == 202
    after_first = next(f for f in _facts(folder) if f["id"] == a["id"])
    assert after_first["claim"] == a["claim"] and after_first["citations"] == a["citations"]
    assert after_first["superseded_by"] == source["id"]
    stamp = after_first["superseded_at"]

    # Pressing Distil again with no change neither revives nor supersedes A a second time.
    assert (await _distil(app, auth_headers, source["id"])).status_code == 202
    again = next(f for f in _facts(folder) if f["id"] == a["id"])
    assert again["superseded_at"] == stamp

    entries = (await app.get(f"{BASE}/vault/map", headers=auth_headers)).json()["entries"]
    row = next(e for e in entries if e["id"] == a["id"])
    assert row["superseded_by"] == source["id"] and row["superseded_at"] == stamp

    from hub import vault as vault_module

    read = vault_module.read_entry(tmp_path, tmp_path / "private", a["id"])
    assert read is not None and "SUPERSEDED" in read["content"]
    warnings = vault_module.fact_warnings(tmp_path, tmp_path / "private", [a["id"]])
    assert not any("no longer in the vault" in w["message"] for w in warnings[a["id"]])


# ---------------------------------------------------------------------------
# private-facts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_private_sources_facts_stay_private(
    app, auth_headers, worker, tmp_path, tmp_path_factory
) -> None:
    private = tmp_path_factory.mktemp("private-vault")
    put = await app.put(
        f"{BASE}/vault/settings", json={"private_location": str(private)}, headers=auth_headers
    )
    assert put.status_code == 200, put.text
    note = "Internal.\nRule CANARY-9d1e: invoices above 5,000 euros need two signatures.\n"
    worker([("Invoices above 5,000 euros need two signatures.", ["Rule CANARY-9d1e: invoices"])])
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    source = await _upload(app, auth_headers, content=note, visibility="private")

    [fact] = _facts(private / "facts")
    assert fact["visibility"] == "private"
    assert fact["citations"][0]["source"] == source["id"]
    stub = json.loads(
        (tmp_path / "knowledge" / "facts" / f"{fact['id']}.json").read_text(encoding="utf-8")
    )
    assert stub["visibility"] == "private" and stub["sources"] == [source["id"]]
    assert "claim" not in stub and "citations" not in stub
    leaked = [
        p
        for p in _files(tmp_path)
        if not p.startswith(".git/")
        and any(
            marker in (tmp_path / p).read_text(encoding="utf-8", errors="replace")
            for marker in ("CANARY-9d1e", "5,000")
        )
    ]
    assert leaked == []


def test_a_tracked_fact_never_cites_a_private_source(tmp_path) -> None:
    private = tmp_path / "private"
    source = vault.add_source(
        tmp_path / "proj", private, name="n", type="note", content="a\n", visibility="private"
    )
    with pytest.raises(vault.VaultError):
        vault.add_fact(
            tmp_path / "proj",
            private,
            claim="c",
            citations=[{"source": source["id"], "quote": "a", "line_start": 1, "line_end": 1}],
            visibility="tracked",
            made_by={"job": JOB, "model": None},
        )


# ---------------------------------------------------------------------------
# facts-in-map
# ---------------------------------------------------------------------------


async def _run_headers(run_id: str, agent: str) -> dict:
    from hub.agent_auth import hash_run_token
    from hub.db.models import Agent, Run

    token = f"aw_run_{run_id}-secret"
    async with async_session_factory() as db:
        db.add(Agent(id=f"agent-{agent}", project_id="proj-test", name=agent))
        db.add(
            Run(
                id=run_id,
                project_id="proj-test",
                agent=agent,
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token(token),
            )
        )
        await db.commit()
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_facts_are_in_the_map_and_read_as_cards(app, auth_headers, worker, tmp_path) -> None:
    worker([("Refunds up to 437 euros need no approval.", ["the refund limit is 437 euros."])])
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    source = await _upload(app, auth_headers)
    facts_dir = tmp_path / "knowledge" / "facts"
    foreign = {
        "id": "fct-0123456789ab",
        "kind": "fact",
        "visibility": "private",
        "holder": "colleague-laptop",
        "created_at": "2026-10-01T00:00:00.000000Z",
        "sources": ["src-0123456789ab"],
    }
    (facts_dir / "fct-0123456789ab.json").write_text(json.dumps(foreign), encoding="utf-8")
    [fact] = [f for f in _facts(facts_dir) if f["id"] != "fct-0123456789ab"]

    listed = (await app.get(f"{BASE}/vault/map", headers=auth_headers)).json()["entries"]
    by_id = {entry["id"]: entry for entry in listed}
    assert by_id[source["id"]]["kind"] == "source"
    assert by_id[fact["id"]]["kind"] == "fact"
    assert by_id[fact["id"]]["sources"] == [source["id"]]
    assert by_id[fact["id"]]["opening"] == "Refunds up to 437 euros need no approval."
    assert by_id["fct-0123456789ab"]["available"] is False
    assert by_id["fct-0123456789ab"]["opening"] is None
    # A source's facts follow it in the map.
    ids = [entry["id"] for entry in listed]
    assert ids.index(fact["id"]) == ids.index(source["id"]) + 1

    for url, headers in (
        (f"{BASE}/vault/entries/{fact['id']}", auth_headers),
        (
            f"/api/v1/agent-actions/vault/entries/{fact['id']}",
            await _run_headers("run-fact-reader", "reader"),
        ),
    ):
        read = await app.get(url, headers=headers)
        assert read.status_code == 200, read.text
        card = read.json()
        assert card["kind"] == "fact"
        assert card["claim"] == "Refunds up to 437 euros need no approval."
        assert card["citations"][0]["line_start"] == 4
        assert "the refund limit is 437 euros." in card["content"]
        assert source["id"] in card["content"] and "line 4" in card["content"]

    stub = await app.get(f"{BASE}/vault/entries/fct-0123456789ab", headers=auth_headers)
    assert stub.status_code == 200 and stub.json()["content"] is None
    assert "colleague-laptop" in stub.json()["note"]


# ---------------------------------------------------------------------------
# distilled-aliases (`agents-can-search-and-navigate-the-vault` FR-8)
# ---------------------------------------------------------------------------


class _AliasWorker(_Worker):
    """Answers (claim, [quotes], [aliases]) triples."""

    async def __call__(self, **kwargs) -> WorkerResult:
        self.calls.append(kwargs)
        answer = self.answers.pop(0) if self.answers else []
        parsed = distillation.Distilled(
            facts=[
                distillation.FactDraft(claim=claim, quotes=quotes, aliases=aliases)
                for claim, quotes, aliases in answer
            ]
        )
        return WorkerResult("ok", parsed=parsed)


@pytest.mark.asyncio
async def test_distilled_aliases(app, auth_headers, monkeypatch, tmp_path) -> None:
    """distilled-aliases: each stored fact has 1-5 aliases, none in its claim; vault_read shows
    them; search finds the fact by its alias; the prompt version moved on."""
    from .test_vault_readers import AGENT_ACTIONS, _run_headers

    seven = ["reimbursement", "money back", "payout cap", "ceiling", "max", "threshold", "quota"]
    fake = _AliasWorker(
        [
            (
                "The refund limit without approval is 437 euros.",
                ["the refund limit is 437 euros."],
                seven,
            ),
            (
                "Goods may be returned within 30 days.",
                ["customers may return goods within 30 days of purchase."],
                ["returned goods", "return window"],  # the first is already in the claim
            ),
        ]
    )
    monkeypatch.setattr(distillation, "run_worker", fake)
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    await _upload(app, auth_headers)

    assert distillation.PROMPT_VERSION != "vault-distillation-1"
    assert fake.calls[0]["prompt_version"] == distillation.PROMPT_VERSION
    assert "aliases" in fake.calls[0]["prompt"]
    facts = {fact["claim"]: fact for fact in _facts(tmp_path / "knowledge" / "facts")}
    refund = facts["The refund limit without approval is 437 euros."]
    returns = facts["Goods may be returned within 30 days."]
    assert refund["aliases"] == seven[:5]
    assert returns["aliases"] == ["return window"]
    for fact in facts.values():
        assert 1 <= len(fact["aliases"]) <= 5
        assert all(alias.casefold() not in fact["claim"].casefold() for alias in fact["aliases"])

    headers = await _run_headers("run-aliases", "alpha")
    read = await app.get(f"{AGENT_ACTIONS}/vault/entries/{refund['id']}", headers=headers)
    assert read.status_code == 200, read.text
    assert read.json()["aliases"] == seven[:5]
    assert "Aliases: reimbursement; money back" in read.json()["content"]

    found = await app.get(
        f"{AGENT_ACTIONS}/vault/search-entries", params={"query": "reimbursement"}, headers=headers
    )
    assert found.status_code == 200, found.text
    [hit] = found.json()["hits"]
    assert hit["id"] == refund["id"]
    assert hit["matched"] == [{"term": "reimbursement", "where": "alias"}]


# ---------------------------------------------------------------------------
# lessons-are-items-with-a-trigger-scope-and-life-cycle FR-3 no-distillation-of-lessons
# ---------------------------------------------------------------------------


async def _lesson(app, auth_headers, tmp_path) -> str:
    from hub import lessons

    settings = await app.get(f"{BASE}/vault/settings", headers=auth_headers)
    return lessons.write_candidate(
        tmp_path,
        Path(settings.json()["effective_private_location"]),
        rule="Refund limit checks guard the empty basket.",
        reason="A reviewer sent the refund check back for an empty basket.",
        cites=["ttr-1"],
        origin={"kind": "send-back", "build": "build-1", "task": None, "transition": "ttr-1"},
        paths=["refunds.py"],
        made_by={"job": "send-back-lessons"},
    )["id"]


@pytest.mark.asyncio
async def test_a_lesson_is_never_distilled(app, auth_headers, worker, tmp_path) -> None:
    """With the job enabled and a runner chosen, a lesson fires no distillation (D6), while a
    business source still does; the operator's distil route refuses the lesson by name."""
    fake = worker([("The refund limit is 437 euros.", ["Dana: the refund limit is 437 euros."])])
    await _enable(app, auth_headers, runner_id=await _runner(app, auth_headers))
    lesson_id = await _lesson(app, auth_headers, tmp_path)

    await distillation.distil_in_background("proj-test", lesson_id, trigger=distillation.CHANGED)
    assert fake.calls == []
    assert await _firings() == []

    refused = await _distil(app, auth_headers, lesson_id)
    assert refused.status_code == 409, refused.text
    assert "lesson is not distilled" in refused.json()["detail"]
    assert fake.calls == [] and await _firings() == []

    business = await _upload(app, auth_headers)
    assert len(fake.calls) == 1
    assert [f["subject"]["source"] for f in await _firings()] == [business["id"]]
    # No fact cites the lesson.
    assert all(lesson_id not in f["sources"] for f in _facts(tmp_path / "knowledge" / "facts"))


@pytest.mark.asyncio
async def test_a_business_type_filter_returns_no_lesson(app, auth_headers, tmp_path) -> None:
    lesson_id = await _lesson(app, auth_headers, tmp_path)
    settings = await app.get(f"{BASE}/vault/settings", headers=auth_headers)
    private = Path(settings.json()["effective_private_location"])
    await _upload(app, auth_headers, name="Refund basket call", type="document")

    for state in (None, "candidate"):
        found = vault.search_entries(tmp_path, private, "refund basket", state=state)
        assert lesson_id in [h["id"] for h in found["hits"]] or state is None
        for business in ("transcript", "document", "rules", "example", "note", "decision"):
            hits = vault.search_entries(
                tmp_path, private, "refund basket", type=business, state=state
            )["hits"]
            assert lesson_id not in [h["id"] for h in hits], business


@pytest.mark.asyncio
async def test_each_background_distillation_is_one_distil_work_span(
    app, auth_headers, monkeypatch, tmp_path
) -> None:
    """`distil_in_background` is what `traced_work("distil")` wraps, with its source and trigger;
    the lesson lookup it makes first opens no span of its own."""
    import contextlib

    from hub import traces

    opened: list = []

    @contextlib.asynccontextmanager
    async def work(kind, project_id, *, quiet=False, **attributes):
        opened.append((kind, project_id, attributes))
        yield None

    monkeypatch.setattr(traces, "work", work)
    lesson_id = await _lesson(app, auth_headers, tmp_path)
    await distillation.distil_in_background("proj-test", lesson_id, trigger=distillation.CHANGED)
    assert await distillation._is_lesson("proj-test", lesson_id) is True
    assert opened == [
        (
            "distil",
            "proj-test",
            {"aw.vault.source.id": lesson_id, "aw.work.trigger": distillation.CHANGED},
        )
    ]
