"""A requirement is checked against what the vault recorded.

`a-requirement-is-checked-against-what-the-vault-recorded` (Tier 1, spdoc-e4f531e0b926). A
requirement cites vault facts by id; the Hub derives a warning on read for a cited fact that is
disputed, superseded, reported or missing; the manager's spec-vault-check job judges every
requirement against the vault's facts when the operator checks a document; each warning is a
`vault_warning` gap at approval. As in `test_vault_reports.py` the worker is faked: a
test hands `vault_spec_check.run_worker` what the model would answer, so what is checked is what
the Hub keeps of it. The real spawn is the acceptance drive's
(`scripts/drive/d1025_specs_against_vault.py`).
"""

from pathlib import Path

import pytest
from sqlalchemy import select

from hub import manager, vault, vault_spec_check
from hub.db.engine import async_session_factory
from hub.db.models import EventLog, SpecDocument
from hub.spec_documents import parse_stored
from hub.spec_payload import payload_to_dict, validate_payload
from hub.worker import WorkerResult

from ._spec_confirmations import confirm_criteria
from ._spec_versions import content_version
from .test_spec_documents_api import (  # noqa: F401  (run_headers is a fixture)
    PATH,
    _create,
    _document,
    _submit,
    run_headers,
)
from .test_spec_journey_briefing import _place

PROJECT = "/api/v1/projects/proj-test"
DOCS = f"{PROJECT}/project"
JOB = "spec-vault-check"
HAIKU = "claude-haiku-4-5-20251001"
JANUARY = "January call with Acme"
MARCH = "March call with Acme"
TEXT = "Acme call.\nDana: refunds up to 300 euros need no approval.\n"
QUOTE = "Dana: refunds up to 300 euros need no approval."
MISSING = "fct-000000000000"


class _Worker:
    """Stands in for `run_worker`: answers each call with the next scripted list of conflicts,
    each a (requirement, fact, explanation) tuple, or None for a spawn that failed. A dict is the
    model's whole JSON answer, validated as `run_worker` validates it."""

    def __init__(self, *answers, on_call=None) -> None:
        self.answers = list(answers)
        self.calls: list = []
        self.on_call = on_call

    async def __call__(self, **kwargs) -> WorkerResult:
        self.calls.append(kwargs)
        if self.on_call is not None:
            await self.on_call()
        answer = self.answers.pop(0) if self.answers else []
        if answer is None:
            return WorkerResult("spawn_failed", error="boom")
        if isinstance(answer, dict):
            return WorkerResult("ok", parsed=vault_spec_check.CheckAnswer.model_validate(answer))
        conflicts = [
            vault_spec_check.ConflictDraft(requirement=r, fact=f, explanation=e)
            for r, f, e in answer
        ]
        return WorkerResult("ok", parsed=vault_spec_check.CheckAnswer(conflicts=conflicts))


@pytest.fixture
def worker(monkeypatch):
    def install(*answers, on_call=None) -> _Worker:
        fake = _Worker(*answers, on_call=on_call)
        monkeypatch.setattr(vault_spec_check, "run_worker", fake)
        return fake

    return install


async def _private_root(app, auth_headers) -> Path:
    settings = await app.get(f"{PROJECT}/vault/settings", headers=auth_headers)
    return Path(settings.json()["effective_private_location"])


async def _source(app, auth_headers, name: str, dated: str) -> dict:
    body = {"name": name, "type": "transcript", "content": TEXT, "dated": dated}
    created = await app.post(f"{PROJECT}/vault/sources", json=body, headers=auth_headers)
    assert created.status_code == 201, created.text
    return created.json()


async def _fact(app, auth_headers, tmp_path, source: dict, claim: str) -> str:
    meta = vault.add_fact(
        tmp_path,
        await _private_root(app, auth_headers),
        claim=claim,
        citations=[{"source": source["id"], "quote": QUOTE, "line_start": 2, "line_end": 2}],
        visibility=source["visibility"],
        made_by={"job": "vault-distillation", "model": HAIKU},
    )
    return meta["id"]


async def _contradiction(app, auth_headers, tmp_path, facts, presumed) -> str:
    meta = vault.add_contradiction(
        tmp_path,
        await _private_root(app, auth_headers),
        facts=list(facts),
        presumed=presumed,
        explanation="The limit differs.",
        visibility="tracked",
        found_by={"job": "vault-distillation", "model": HAIKU},
    )
    return meta["id"]


def _requirement(key: str, statement: str, facts=None) -> dict:
    requirement = {"key": key, "statement": statement, "modal": "MUST"}
    if facts is not None:
        requirement["facts"] = facts
    return requirement


def _payload(*requirements) -> dict:
    keys = [r["key"] for r in requirements]
    criteria = [
        {
            "key": f"c-{key}",
            "requirement": key,
            "given": "g",
            "when": "w",
            "then": "t",
            "how_to_check": "a test",
            "checked_by": "agent",
        }
        for key in keys
    ]
    tasks = [{"key": "t1", "description": "Build it", "requirements": keys}]
    return _document(requirements=list(requirements), acceptance_criteria=criteria, tasks=tasks)


async def _saved(app, run_headers, *requirements) -> None:  # noqa: F811
    saved = await _submit(app, run_headers, _payload(*requirements))
    assert saved.status_code == 200, saved.text
    await confirm_criteria(PATH)


async def _warnings(app, auth_headers, path: str = PATH) -> list:
    listed = await app.get(f"{PROJECT}/vault/warnings", params={"path": path}, headers=auth_headers)
    assert listed.status_code == 200, listed.text
    return listed.json()["warnings"]


async def _enable(app, auth_headers) -> None:
    runner = await app.post(
        f"{PROJECT}/runners",
        json={"name": "checker", "cli": "claude", "model": HAIKU},
        headers=auth_headers,
    )
    assert runner.status_code == 201, runner.text
    patched = await app.patch(
        f"{PROJECT}/manager/jobs/{JOB}",
        json={"enabled": True, "runner_id": runner.json()["id"]},
        headers=auth_headers,
    )
    assert patched.status_code == 200, patched.text


async def _check(app, auth_headers):
    await _place(step="build", size="large")
    checked = await app.post(f"{DOCS}/documents/check", params={"path": PATH}, headers=auth_headers)
    assert checked.status_code == 200, checked.text
    return checked.json()


async def _check_now(app, auth_headers, path: str = PATH):
    return await app.post(
        f"{PROJECT}/vault/warnings/check", params={"path": path}, headers=auth_headers
    )


async def _firings() -> list:
    async with async_session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(EventLog)
                    .where(EventLog.event_type == manager.FIRED_EVENT)
                    .order_by(EventLog.timestamp, EventLog.id)
                )
            )
            .scalars()
            .all()
        )
    return [row.data for row in rows if (row.data or {}).get("job") == JOB]


# ---------------------------------------------------------------------------
# cites-kept
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_requirement_keeps_the_facts_it_cites_and_refuses_anything_else(
    app, auth_headers, run_headers, tmp_path  # noqa: F811
) -> None:
    import json

    await _create(app, auth_headers)
    source = await _source(app, auth_headers, JANUARY, "2026-01-10")
    cited = [
        await _fact(app, auth_headers, tmp_path, source, "Responds within 200ms."),
        await _fact(app, auth_headers, tmp_path, source, "Responds within 300ms."),
    ]
    await _saved(app, run_headers, _requirement("alpha", "It responds within 200ms", cited))

    stored = json.loads((tmp_path / PATH).read_text(encoding="utf-8"))
    assert stored["requirements"][0]["facts"] == cited
    # Read back as the Hub reads a stored file, and written out again unchanged.
    payload = validate_payload(parse_stored((tmp_path / PATH).read_text(encoding="utf-8")))
    assert payload.requirements[0].facts == cited
    assert payload_to_dict(payload)["requirements"][0]["facts"] == cited

    refused = await _submit(
        app, run_headers, _payload(_requirement("alpha", "It responds", ["refunds", 300]))
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["field"].startswith("requirements[0]")
    refused = await _submit(
        app, run_headers, _payload(_requirement("alpha", "It responds", ["refunds"]))
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["field"] == "requirements[0].facts"
    assert "fct-" in refused.json()["detail"]["message"]

    # A requirement that cites nothing stores as before: no facts key at all.
    await _saved(app, run_headers, _requirement("alpha", "It responds within 200ms"))
    stored = json.loads((tmp_path / PATH).read_text(encoding="utf-8"))
    assert "facts" not in stored["requirements"][0]


@pytest.mark.asyncio
async def test_a_requirement_citing_an_unknown_fact_is_refused_and_nothing_is_written(
    app, auth_headers, run_headers, tmp_path  # noqa: F811
) -> None:
    await _create(app, auth_headers)
    before = (tmp_path / PATH).read_text(encoding="utf-8")
    refused = await _submit(app, run_headers, _payload(_requirement("x", "It responds", [MISSING])))
    assert refused.status_code == 422, refused.text
    message = refused.json()["detail"]["message"]
    assert "'x'" in message and MISSING in message
    assert (tmp_path / PATH).read_text(encoding="utf-8") == before

    # The operator's document route refuses the same payload the same way.
    operator = await app.put(
        f"{DOCS}/documents/{PATH}/content",
        json={"document": _payload(_requirement("x", "It responds", [MISSING]))},
        headers=auth_headers,
    )
    assert operator.status_code == 422, operator.text
    message = operator.json()["detail"]["message"]
    assert "'x'" in message and MISSING in message
    assert (tmp_path / PATH).read_text(encoding="utf-8") == before


@pytest.mark.asyncio
async def test_archived_superseded_and_private_facts_are_accepted(
    app, auth_headers, run_headers, tmp_path  # noqa: F811
) -> None:
    import json

    await _create(app, auth_headers)
    live = await _source(app, auth_headers, JANUARY, "2026-01-10")
    old = await _source(app, auth_headers, MARCH, "2026-03-01")
    fact_live = await _fact(app, auth_headers, tmp_path, live, "Refunds up to 300 need none.")
    fact_old = await _fact(app, auth_headers, tmp_path, old, "Refunds up to 500 need none.")
    await _contradiction(app, auth_headers, tmp_path, [fact_live, fact_old], fact_old)
    archived = await app.post(f"{PROJECT}/vault/sources/{old['id']}/archive", headers=auth_headers)
    assert archived.status_code == 200, archived.text
    # A private fact is known here by its stub alone, its claim held on another machine.
    stub = tmp_path / "knowledge" / "facts" / "fct-feedfacefeed.json"
    stub.write_text(
        '{"id": "fct-feedfacefeed", "visibility": "private", "sources": [], '
        '"created_at": "2026-01-01T00:00:00+00:00"}',
        encoding="utf-8",
    )
    cited = [fact_live, fact_old, "fct-feedfacefeed"]
    await _saved(app, run_headers, _requirement("alpha", "It responds", cited))
    stored = json.loads((tmp_path / PATH).read_text(encoding="utf-8"))
    assert stored["requirements"][0]["facts"] == cited


def test_the_schema_tells_an_author_to_cite_fact_ids() -> None:
    from hub.spec_payload import Requirement

    description = Requirement.model_json_schema()["properties"]["facts"]["description"]
    assert "fct-" in description and "vault_search" in description and "vault_read" in description


# ---------------------------------------------------------------------------
# derived
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cited_facts_carry_warnings_derived_from_the_vault(
    app, auth_headers, run_headers, tmp_path  # noqa: F811
) -> None:
    january = await _source(app, auth_headers, JANUARY, "2026-01-10")
    march = await _source(app, auth_headers, MARCH, "2026-03-01")
    disputed = await _fact(app, auth_headers, tmp_path, january, "Refunds up to 300 need none.")
    newer = await _fact(app, auth_headers, tmp_path, march, "Refunds up to 500 need none.")
    old = await _fact(app, auth_headers, tmp_path, january, "Refunds are paid in cash.")
    replacing = await _fact(app, auth_headers, tmp_path, march, "Refunds go to the card.")
    reported = await _fact(app, auth_headers, tmp_path, january, "Refunds take a day.")
    favoured = await _fact(app, auth_headers, tmp_path, january, "Refunds are in euros.")
    against = await _fact(app, auth_headers, tmp_path, march, "Refunds are in dollars.")
    private = await _private_root(app, auth_headers)

    await _contradiction(app, auth_headers, tmp_path, (disputed, newer), newer)
    settled = await _contradiction(app, auth_headers, tmp_path, (old, replacing), replacing)
    resolved = await app.post(
        f"{PROJECT}/vault/contradictions/{settled}/resolve",
        json={"stands": replacing, "note": "Card only since March."},
        headers=auth_headers,
    )
    assert resolved.status_code == 200, resolved.text
    report = vault.add_report(
        tmp_path,
        private,
        entry_id=reported,
        message="REPORT-MSG: it takes a week.",
        reporter={"agent": "helper"},
    )
    vault.settle_report(
        tmp_path,
        private,
        report["id"],
        status="referred",
        answer="Cannot tell.",
        reviewed_by={"job": "vault-reports", "model": HAIKU},
    )
    pending = await _contradiction(app, auth_headers, tmp_path, (favoured, against), against)
    gone = await _fact(app, auth_headers, tmp_path, january, "Refunds need a form.")

    await _create(app, auth_headers)
    await _saved(
        app,
        run_headers,
        _requirement("r-disputed", "Refunds up to 300 need no approval.", [disputed]),
        _requirement("r-superseded", "Refunds are paid in cash.", [old]),
        _requirement("r-reported", "Refunds take a day.", [reported]),
        _requirement("r-missing", "Refunds need a form.", [gone]),
        _requirement("r-favoured", "Refunds are in euros.", [favoured]),
    )
    vault.delete_fact(tmp_path, private, gone)

    warnings = await _warnings(app, auth_headers)
    by_key = {}
    for warning in warnings:
        by_key.setdefault(warning["key"], []).append(warning)
    assert [w["kind"] for w in by_key["r-disputed"]] == ["disputed"]
    assert [w["kind"] for w in by_key["r-superseded"]] == ["superseded"]
    assert [w["kind"] for w in by_key["r-reported"]] == ["reported"]
    assert [w["kind"] for w in by_key["r-missing"]] == ["missing"]
    assert [w["kind"] for w in by_key["r-favoured"]] == ["disputed"]

    first = by_key["r-disputed"][0]
    assert first["fact"] == disputed and first["identifier"] == "FR-1"
    assert first["statement"] == "Refunds up to 300 need no approval."
    assert JANUARY in first["message"] and MARCH in first["message"]
    assert "Refunds up to 500 need none." in first["message"]
    superseded = by_key["r-superseded"][0]["message"]
    assert replacing in superseded and MARCH in superseded and JANUARY in superseded
    assert "REPORT-MSG: it takes a week." in by_key["r-reported"][0]["message"]
    assert JANUARY in by_key["r-reported"][0]["message"]
    assert gone in by_key["r-missing"][0]["message"]
    # Document order: requirement, then its facts.
    assert [w["key"] for w in warnings] == [
        "r-disputed",
        "r-superseded",
        "r-reported",
        "r-missing",
        "r-favoured",
    ]

    # Resolved in the cited fact's favour, and the report closed: both warnings clear.
    resolved = await app.post(
        f"{PROJECT}/vault/contradictions/{pending}/resolve",
        json={"stands": favoured, "note": "Euros it is."},
        headers=auth_headers,
    )
    assert resolved.status_code == 200, resolved.text
    closed = await app.post(
        f"{PROJECT}/vault/reports/{report['id']}/close",
        json={"note": "A day is right."},
        headers=auth_headers,
    )
    assert closed.status_code == 200, closed.text
    keys = [w["key"] for w in await _warnings(app, auth_headers)]
    assert keys == ["r-disputed", "r-superseded", "r-missing"]


@pytest.mark.asyncio
async def test_the_warnings_route_answers_404_for_an_unknown_document_and_empty_for_none(
    app, auth_headers, run_headers  # noqa: F811
) -> None:
    missing = await app.get(
        f"{PROJECT}/vault/warnings",
        params={"path": "spec/changes/nothing/spec.json"},
        headers=auth_headers,
    )
    assert missing.status_code == 404, missing.text
    await _create(app, auth_headers)
    assert await _warnings(app, auth_headers) == []
    await _saved(app, run_headers, _requirement("alpha", "It responds within 200ms"))
    assert await _warnings(app, auth_headers) == []


@pytest.mark.asyncio
async def test_the_warnings_route_says_whether_a_check_ever_ran(
    app, auth_headers, run_headers  # noqa: F811
) -> None:
    """F946: `[]` was all the route said both for "checked, nothing contradicts" and for "never
    checked", so the header read "Vault agrees" on a project whose check job is off."""
    await _create(app, auth_headers)
    await _saved(app, run_headers, _requirement("alpha", "It responds within 200ms"))
    listed = await app.get(f"{PROJECT}/vault/warnings", params={"path": PATH}, headers=auth_headers)
    assert listed.json() == {"warnings": [], "checked": False, "possible_facts": []}, listed.text


@pytest.mark.asyncio
async def test_check_now_on_a_disabled_job_names_where_to_turn_it_on(
    app, auth_headers, run_headers  # noqa: F811
) -> None:
    """F946: the 409 said only "The spec vault check job is disabled." -- no way out."""
    await _create(app, auth_headers)
    refused = await _check_now(app, auth_headers)
    assert refused.status_code == 409, refused.text
    assert "Project settings" in refused.json()["detail"], refused.text
    assert "Manager" in refused.json()["detail"], refused.text


# ---------------------------------------------------------------------------
# job
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_job_is_listed_disabled_with_nothing_chosen(app, auth_headers) -> None:
    listed = await app.get(f"{PROJECT}/manager/jobs", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    job = next(job for job in listed.json()["jobs"] if job["key"] == JOB)
    assert job["trigger"] == "document_proposed"
    assert job["enabled"] is False and job["runner_id"] is None and job["model"] is None


@pytest.mark.asyncio
async def test_a_check_fires_one_vault_check_keeping_only_conflicts_that_name_real_ids(
    app, auth_headers, run_headers, worker, tmp_path  # noqa: F811
) -> None:
    january = await _source(app, auth_headers, JANUARY, "2026-01-10")
    fact = await _fact(app, auth_headers, tmp_path, january, "Refunds up to 300 need none.")
    await _enable(app, auth_headers)
    await _create(app, auth_headers)
    await _saved(
        app,
        run_headers,
        _requirement("r1", "Refunds up to 300 euros need no approval.", [fact]),
        _requirement("r2", "Refunds up to 3,000 euros need no approval."),
    )

    seen_phases = []

    async def phase_at_spawn() -> None:
        async with async_session_factory() as db:
            seen_phases.append(
                (
                    await db.execute(select(SpecDocument.phase).where(SpecDocument.path == PATH))
                ).scalar_one()
            )

    fake = worker(
        [
            ("r2", fact, "3,000 is above the 300 limit."),
            ("r9", fact, "No such requirement."),
            ("r1", "fct-ffffffffffff", "No such fact."),
        ],
        None,
        on_call=phase_at_spawn,
    )

    checked = await _check(app, auth_headers)
    assert checked["ready"] is True
    # The spawn ran after the Check answered, and the Check moved nothing.
    assert seen_phases == ["exploring"]
    assert len(fake.calls) == 1
    prompt = fake.calls[0]["prompt"]
    assert "r2" in prompt and "Refunds up to 3,000 euros need no approval." in prompt
    assert fact in prompt and "Refunds up to 300 need none." in prompt
    assert fake.calls[0]["model"] == HAIKU
    assert fake.calls[0]["output_model"] is vault_spec_check.CheckAnswer

    firings = await _firings()
    assert len(firings) == 1
    fired = firings[0]
    assert fired["trigger"] == "document_proposed" and fired["outcome"] == "written"
    assert fired["subject"] == {"document": PATH, "content_version": checked["content_version"]}
    assert fired["conflicts"] == [
        {
            "requirement": "r2",
            "fact": fact,
            "statement": "Refunds up to 3,000 euros need no approval.",
            "explanation": "3,000 is above the 300 limit.",
        }
    ]
    conflicts = [w for w in await _warnings(app, auth_headers) if w["kind"] == "conflict"]
    assert [(w["key"], w["fact"], w["identifier"]) for w in conflicts] == [("r2", fact, "FR-2")]
    assert JANUARY in conflicts[0]["message"]

    # Checked again through the route: the spawn fails, recorded as one more firing, and the
    # newest firing is the document's current judgement.
    again = await _check_now(app, auth_headers)
    assert again.status_code == 202, again.text
    firings = await _firings()
    assert [(f["trigger"], f["outcome"]) for f in firings] == [
        ("document_proposed", "written"),
        ("requested", "failed"),
    ]
    assert [w for w in await _warnings(app, auth_headers) if w["kind"] == "conflict"] == []

    # Disabled: 409 and nothing spawned. Unknown document: 404.
    patched = await app.patch(
        f"{PROJECT}/manager/jobs/{JOB}", json={"enabled": False}, headers=auth_headers
    )
    assert patched.status_code == 200, patched.text
    refused = await _check_now(app, auth_headers)
    assert refused.status_code == 409, refused.text
    assert (
        await _check_now(app, auth_headers, "spec/changes/nothing/spec.json")
    ).status_code == 404
    assert len(fake.calls) == 2 and len(await _firings()) == 2


@pytest.mark.asyncio
async def test_check_now_with_nothing_to_compare_says_so_instead_of_queueing(
    app, auth_headers, run_headers, worker, tmp_path  # noqa: F811
) -> None:
    """F735: on a document with no requirements, "check now" answered 202 queued and nothing
    fired or was recorded. Each idle case now answers 409 naming what is missing."""
    fake = worker([])
    await _enable(app, auth_headers)
    await _create(app, auth_headers)
    refused = await _check_now(app, auth_headers)
    assert refused.status_code == 409, refused.text
    assert "no requirements" in refused.json()["detail"]

    await _saved(app, run_headers, _requirement("r1", "Refunds up to 300 need no approval."))
    refused = await _check_now(app, auth_headers)
    assert refused.status_code == 409, refused.text
    assert "no current fact" in refused.json()["detail"]

    january = await _source(app, auth_headers, JANUARY, "2026-01-10")
    await _fact(app, auth_headers, tmp_path, january, "Refunds up to 300 need none.")
    assert (await _check_now(app, auth_headers)).status_code == 202
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_a_disabled_job_spawns_nothing_on_a_check(
    app, auth_headers, run_headers, worker, tmp_path  # noqa: F811
) -> None:
    january = await _source(app, auth_headers, JANUARY, "2026-01-10")
    await _fact(app, auth_headers, tmp_path, january, "Refunds up to 300 need none.")
    fake = worker([])
    await _create(app, auth_headers)
    await _saved(app, run_headers, _requirement("r1", "Refunds up to 3,000 need none."))
    assert (await _check(app, auth_headers))["ready"] is True
    assert fake.calls == [] and await _firings() == []


# ---------------------------------------------------------------------------
# reworded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_conflict_judged_against_an_earlier_wording_is_not_shown(
    app, auth_headers, run_headers, tmp_path  # noqa: F811
) -> None:
    january = await _source(app, auth_headers, JANUARY, "2026-01-10")
    fact = await _fact(app, auth_headers, tmp_path, january, "Refunds up to 300 need none.")
    await _create(app, auth_headers)
    r1 = _requirement("r1", "Refunds up to 300 euros need no approval.")
    await _saved(app, run_headers, r1, _requirement("r2", "Refunds up to 3,000 need none."))
    async with async_session_factory() as db:
        await manager.record_firing(
            db,
            "proj-test",
            job=JOB,
            trigger="document_proposed",
            subject={"document": PATH},
            runner_id="runner-x",
            cli="claude",
            model=HAIKU,
            outcome="written",
            detail="1 conflict kept",
            duration_ms=1,
            usage=None,
            extra={
                "conflicts": [
                    {
                        "requirement": "r2",
                        "fact": fact,
                        "statement": "Refunds up to 3,000 need none.",
                        "explanation": "Above the limit.",
                    }
                ]
            },
        )
    assert [(w["key"], w["kind"]) for w in await _warnings(app, auth_headers)] == [
        ("r2", "conflict")
    ]

    await _saved(app, run_headers, r1, _requirement("r2", "Refunds up to 250 need none."))
    assert await _warnings(app, auth_headers) == []


async def _firing_with_conflicts(conflicts: list) -> None:
    async with async_session_factory() as db:
        await manager.record_firing(
            db,
            "proj-test",
            job=JOB,
            trigger="document_proposed",
            subject={"document": PATH},
            runner_id="runner-x",
            cli="claude",
            model=HAIKU,
            outcome="written",
            detail=f"{len(conflicts)} conflict kept",
            duration_ms=1,
            usage=None,
            extra={"conflicts": conflicts},
        )


@pytest.mark.asyncio
async def test_a_conflict_against_a_fact_since_overruled_or_gone_is_not_shown(
    app, auth_headers, run_headers, tmp_path  # noqa: F811
) -> None:
    """F588: the page kept a conflict naming a fact the operator had overruled (its message still
    said that fact "supersedes" another), or one that no longer exists, until a check was pressed.
    """
    january = await _source(app, auth_headers, JANUARY, "2026-01-10")
    march = await _source(app, auth_headers, "march.txt", "2026-03-10")
    kept = await _fact(app, auth_headers, tmp_path, january, "Refunds up to 300 need none.")
    overruled = await _fact(app, auth_headers, tmp_path, march, "Refunds up to 500 need none.")
    ctr = await _contradiction(app, auth_headers, tmp_path, [kept, overruled], presumed=overruled)
    await _create(app, auth_headers)
    await _saved(app, run_headers, _requirement("r1", "Refunds up to 300 euros need none."))
    await _firing_with_conflicts(
        [
            {
                "requirement": "r1",
                "fact": fact,
                "statement": "Refunds up to 300 euros need none.",
                "explanation": "Differs.",
            }
            for fact in (overruled, "fct-ffffffffffff")
        ]
    )
    shown = await _warnings(app, auth_headers)
    # Open still, the overruled-to-be fact is shown; the one that is not in the vault is not.
    assert [w["fact"] for w in shown] == [overruled]

    resolved = await app.post(
        f"{PROJECT}/vault/contradictions/{ctr}/resolve",
        json={"stands": kept, "note": "January was right"},
        headers=auth_headers,
    )
    assert resolved.status_code == 200, resolved.text
    assert await _warnings(app, auth_headers) == []


# ---------------------------------------------------------------------------
# gaps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_warning_is_a_vault_warning_gap_and_approve_anyway_still_approves(
    app, auth_headers, run_headers, tmp_path  # noqa: F811
) -> None:
    await _create(app, auth_headers)
    await _place_at_the_end()
    source = await _source(app, auth_headers, JANUARY, "2026-01-10")
    gone = await _fact(app, auth_headers, tmp_path, source, "Refunds need a form.")
    await _saved(app, run_headers, _requirement("alpha", "It responds within 200ms", [gone]))
    vault.delete_fact(tmp_path, await _private_root(app, auth_headers), gone)

    checked = await _check(app, auth_headers)
    # A vault warning is a gap Approve lists, so Check does not call the document ready.
    assert checked["ready"] is False and checked["blocking"] == []

    phase = f"{DOCS}/documents/phase"
    refused = await app.post(
        phase,
        params={"path": PATH, "to": "approved"},
        json={"reason": "", "content_version": await content_version(app, auth_headers, PATH)},
        headers=auth_headers,
    )
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "approval_warnings"
    gaps = [w for w in detail["warnings"] if w["code"] == "vault_warning"]
    assert [g["where"] for g in gaps] == ["requirements[0]"]
    assert gone in gaps[0]["message"]

    approved = await app.post(
        phase,
        params={"path": PATH, "to": "approved"},
        json={
            "content_version": await content_version(app, auth_headers, PATH),
            "reason": "",
            "approve_anyway": True,
        },
        headers=auth_headers,
    )
    assert approved.status_code == 200, approved.text
    listed = await app.get(f"{DOCS}/documents", headers=auth_headers)
    row = next(d for d in listed.json()["documents"] if d["path"] == PATH)
    assert row["phase"] == "approved"
    assert "vault_warning" in {w["code"] for w in row["approval_warnings_overridden"]}


async def _place_at_the_end():
    """The document's step is the journey's last, so `steps_skipped` does not colour what this
    test asks (a save moving the step by content is the steps slice)."""
    from .test_spec_journey_briefing import _place

    await _place(step="build", size="large")


# ---------------------------------------------------------------------------
# possible-facts-rule, possible-not-final (the-spec-process-uses-what-the-hub-already-knows
# FR-9, FR-10)
# ---------------------------------------------------------------------------


async def _possible_facts(app, auth_headers, path: str = PATH) -> list:
    listed = await app.get(f"{PROJECT}/vault/warnings", params={"path": path}, headers=auth_headers)
    assert listed.status_code == 200, listed.text
    return listed.json()["possible_facts"]


@pytest.mark.asyncio
async def test_the_check_names_possible_backing_facts_in_its_one_call_by_the_conflicts_rules(
    app, auth_headers, run_headers, worker, tmp_path  # noqa: F811
) -> None:
    january = await _source(app, auth_headers, JANUARY, "2026-01-10")
    refunds = await _fact(app, auth_headers, tmp_path, january, "Refunds up to 300 need none.")
    cards = await _fact(app, auth_headers, tmp_path, january, "Refunds go to the card.")
    await _enable(app, auth_headers)
    await _create(app, auth_headers)
    a = _requirement("r-a", "Refunds up to 300 euros need no approval.")
    await _saved(app, run_headers, a, _requirement("r-b", "Refunds are paid to the card."))
    fake = worker(
        {
            "conflicts": [],
            "possible_facts": [
                {"requirement": "r-a", "fact": refunds},
                {"requirement": "r-b", "fact": cards},
                {"requirement": "r-a", "fact": MISSING},
                {"requirement": "r-z", "fact": cards},
            ],
        },
        {
            "conflicts": [{"requirement": "r-a", "fact": cards, "explanation": "Cash or card."}],
            "possible_facts": [{"requirement": "r-a"}],
        },
    )

    await _check(app, auth_headers)
    assert len(fake.calls) == 1
    prompt = fake.calls[0]["prompt"]
    assert "possible_facts" in prompt and "possibly back" in prompt
    fired = (await _firings())[-1]
    assert fired["outcome"] == "written" and fired["conflicts"] == []
    # The nonexistent fact and requirement are dropped when kept, not only when read.
    assert [(p["requirement"], p["fact"]) for p in fired["possible_facts"]] == [
        ("r-a", refunds),
        ("r-b", cards),
    ]
    assert await _possible_facts(app, auth_headers) == [
        {
            "requirement": "FR-1",
            "fact": refunds,
            "claim": "Refunds up to 300 need none.",
            "source": JANUARY,
        },
        {
            "requirement": "FR-2",
            "fact": cards,
            "claim": "Refunds go to the card.",
            "source": JANUARY,
        },
    ]
    # Possible facts are never warnings.
    assert await _warnings(app, auth_headers) == []

    # B reworded: its possible fact was judged against the old wording, so it is not answered.
    await _saved(app, run_headers, a, _requirement("r-b", "Refunds are paid in cash or card."))
    assert [p["requirement"] for p in await _possible_facts(app, auth_headers)] == ["FR-1"]

    # A malformed possible-facts part costs nothing of the conflicts, and the newest firing is
    # current: A's possible fact from the first firing is no longer answered.
    again = await _check_now(app, auth_headers)
    assert again.status_code == 202, again.text
    assert len(fake.calls) == 2
    fired = (await _firings())[-1]
    assert fired["outcome"] == "written" and fired["possible_facts"] == []
    assert [(c["requirement"], c["fact"]) for c in fired["conflicts"]] == [("r-a", cards)]
    assert [(w["key"], w["kind"]) for w in await _warnings(app, auth_headers)] == [
        ("r-a", "conflict")
    ]
    assert await _possible_facts(app, auth_headers) == []


def test_a_possible_facts_part_that_is_missing_or_malformed_is_dropped_whole() -> None:
    conflict = {"requirement": "r1", "fact": "fct-1", "explanation": "x"}
    for part in (None, "fct-1", {"r1": "fct-1"}, [{"requirement": "r1", "fact": 3}], ["fct-1"]):
        body = {"conflicts": [conflict]}
        if part is not None:
            body["possible_facts"] = part
        answer = vault_spec_check.CheckAnswer.model_validate(body)
        assert answer.possible_facts == [] and len(answer.conflicts) == 1, part
    # The schema a schema-taking runner (Codex) is handed still types the part.
    schema = vault_spec_check.CheckAnswer.model_json_schema()
    assert schema["properties"]["possible_facts"]["type"] == "array"


@pytest.mark.asyncio
async def test_a_disputed_possible_fact_raises_no_warning_and_is_not_a_listed_fact(
    app, auth_headers, run_headers, tmp_path  # noqa: F811
) -> None:
    january = await _source(app, auth_headers, JANUARY, "2026-01-10")
    march = await _source(app, auth_headers, MARCH, "2026-03-01")
    disputed = await _fact(app, auth_headers, tmp_path, january, "Refunds up to 300 need none.")
    newer = await _fact(app, auth_headers, tmp_path, march, "Refunds up to 500 need none.")
    await _contradiction(app, auth_headers, tmp_path, (disputed, newer), newer)
    await _create(app, auth_headers)
    statement = "Refunds up to 300 euros need no approval."
    await _saved(app, run_headers, _requirement("r1", statement))
    async with async_session_factory() as db:
        await manager.record_firing(
            db,
            "proj-test",
            job=JOB,
            trigger="document_proposed",
            subject={"document": PATH},
            runner_id="runner-x",
            cli="claude",
            model=HAIKU,
            outcome="written",
            detail="1 possible backing fact kept",
            duration_ms=1,
            usage=None,
            extra={
                "conflicts": [],
                "possible_facts": [{"requirement": "r1", "fact": disputed, "statement": statement}],
            },
        )

    # Served, with its claim, beside the warnings: a cited fact this disputed would warn.
    assert await _possible_facts(app, auth_headers) == [
        {
            "requirement": "FR-1",
            "fact": disputed,
            "claim": "Refunds up to 300 need none.",
            "source": JANUARY,
        }
    ]
    assert await _warnings(app, auth_headers) == []
    # It is not a fact the requirement lists: the document is unchanged, so no read built on a
    # requirement's `facts` (the cited-fact warnings, the facts' uses) counts it as a citation.
    stored = parse_stored((tmp_path / PATH).read_text(encoding="utf-8"))
    assert [r["facts"] for r in vault_spec_check.requirements_of(stored)] == [[]]

    # Once the author lists it, it is a cited fact (and warns), no longer a possible one.
    await _saved(app, run_headers, _requirement("r1", statement, [disputed]))
    assert await _possible_facts(app, auth_headers) == []
    assert [(w["key"], w["kind"]) for w in await _warnings(app, auth_headers)] == [
        ("r1", "disputed")
    ]
