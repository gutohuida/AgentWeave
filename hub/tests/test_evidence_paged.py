"""The project-wide evidence list answers a page at a time (screens-stop-repeating-work-on-every-read
FR-7, FR-8, FR-10): newest first, filterable by document and review state, with a total, summaries
only; one piece in full on its own route; and the agent tool unchanged."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from hub.agent_auth import hash_run_token
from hub.db.engine import async_session_factory
from hub.db.models import Agent, RequirementEvidence, Run, SpecRequirement
from hub.spec_payload import SCHEMA_VERSION

BASE = "/api/v1/projects/proj-test/project"
SUBMIT = "/api/v1/agent-actions/spec/documents"
AGENT_EVIDENCE = "/api/v1/agent-actions/spec/evidence"
PATHS = ["spec/changes/paged-one/spec.json", "spec/changes/paged-two/spec.json"]
SUMMARY_FIELDS = {
    "id",
    "requirement_id",
    "identifier",
    "document",
    "kind",
    "summary",
    "actor_kind",
    "actor",
    "review_state",
    "produced_at",
    "task_id",
    "for_current_wording",
}
AGENT_VIEW_FIELDS = {
    "recording_run_live",
    "identifier",
    "id",
    "requirement_id",
    "digest",
    "kind",
    "locator",
    "summary",
    "actor_kind",
    "actor",
    "run_id",
    "task_id",
    "review_state",
    "latest_review",
    "artifact_removed",
    "produced_at",
    "footprint",
    "command",
    "output",
    "covers",
    # The tests a piece names and its probe (`evidence-is-shown-to-fail-without-the-change-and-
    # test-edits-are-visible`, FR-1, FR-6): added to every full view.
    "tests",
    "probe",
    "requirement",
    "superseded_by",
    "for_current_wording",
    "author_record",
    "reviewer_record",
}
START = datetime(2026, 11, 1, tzinfo=timezone.utc)


@pytest.fixture
async def builder():
    async with async_session_factory() as session:
        session.add(Agent(id="ag-pg", project_id="proj-test", name="builder"))
        session.add(
            Run(
                id="run-pg",
                project_id="proj-test",
                agent="builder",
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token("aw_run_pg-secret"),
            )
        )
        await session.commit()
    return {"Authorization": "Bearer aw_run_pg-secret"}


async def _documents(app, auth_headers, run_headers):
    for path in PATHS:
        created = await app.post(
            f"{BASE}/documents", json={"path": path, "title": path}, headers=auth_headers
        )
        assert created.status_code == 201, created.text
        saved = await app.post(
            SUBMIT,
            json={
                "path": path,
                "document": {
                    "schema_version": SCHEMA_VERSION,
                    "kind": "change-spec",
                    "title": path,
                    "requirements": [{"key": "alpha", "statement": "It works", "modal": "MUST"}],
                },
            },
            headers=run_headers,
        )
        assert saved.status_code == 200, saved.text


async def _seed(count_each: int, states=("awaiting",)):
    """`count_each` pieces per document; both documents tie on each minute's timestamp."""
    async with async_session_factory() as session:
        requirements = (await session.execute(select(SpecRequirement))).scalars().all()
        assert len(requirements) == 2
        n = 0
        for i in range(count_each):
            for requirement in requirements:
                session.add(
                    RequirementEvidence(
                        id=f"ev-{n:04d}",
                        project_id="proj-test",
                        requirement_id=requirement.id,
                        digest=requirement.digest,
                        kind="test_result",
                        summary=f"piece {n}",
                        actor_kind="agent",
                        actor="builder",
                        review_state=states[n % len(states)],
                        produced_at=START + timedelta(minutes=i),
                    )
                )
                n += 1
        await session.commit()


async def _walk(app, headers, query=""):
    seen, before, pages = [], None, 0
    while True:
        url = f"{BASE}/spec/evidence?limit=25{query}" + (f"&before={before}" if before else "")
        page = await app.get(url, headers=headers)
        assert page.status_code == 200, page.text
        body = page.json()
        seen.extend(body["evidence"])
        pages += 1
        before = body["next_before"]
        if not before:
            return seen, body["total"], pages


@pytest.mark.asyncio
async def test_page_is_newest_first_covers_every_piece_once_and_filters(app, auth_headers, builder):
    await _documents(app, auth_headers, builder)
    await _seed(60)

    seen, total, pages = await _walk(app, auth_headers)
    assert total == 120 and len(seen) == 120 and pages == 5
    assert len({row["id"] for row in seen}) == 120
    order = [(row["produced_at"], row["id"]) for row in seen]
    assert order == sorted(order, reverse=True)
    for row in seen:
        assert set(row) == SUMMARY_FIELDS
        for heavy in ("footprint", "author_record", "latest_review", "reviewer_record"):
            assert heavy not in row

    only, only_total, _ = await _walk(app, auth_headers, f"&document={PATHS[0]}")
    assert only_total == 60 and len(only) == 60
    assert {row["document"] for row in only} == {PATHS[0]}


@pytest.mark.asyncio
async def test_page_limit_and_review_state_filter(app, auth_headers, builder):
    await _documents(app, auth_headers, builder)
    await _seed(5, states=("awaiting", "accepted"))

    one = (await app.get(f"{BASE}/spec/evidence?limit=1", headers=auth_headers)).json()
    assert len(one["evidence"]) == 1 and one["total"] == 10 and one["next_before"]
    accepted = (
        await app.get(f"{BASE}/spec/evidence?review_state=accepted", headers=auth_headers)
    ).json()
    assert accepted["total"] == 5
    assert {row["review_state"] for row in accepted["evidence"]} == {"accepted"}
    too_big = await app.get(f"{BASE}/spec/evidence?limit=201", headers=auth_headers)
    assert too_big.status_code == 422


@pytest.mark.asyncio
async def test_detail_reads_one_piece_in_full_and_404s_unknown(app, auth_headers, builder):
    await _documents(app, auth_headers, builder)
    await _seed(1)
    detail = await app.get(f"{BASE}/spec/evidence/ev-0000", headers=auth_headers)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["id"] == "ev-0000"
    for field in ("footprint", "author_record", "latest_review", "reviewer_record", "requirement"):
        assert field in body
    assert (await app.get(f"{BASE}/spec/evidence/nope", headers=auth_headers)).status_code == 404


@pytest.mark.asyncio
async def test_identifier_read_keeps_its_unpaged_shape(app, auth_headers, builder):
    await _documents(app, auth_headers, builder)
    await _seed(3)
    body = (
        await app.get(
            f"{BASE}/spec/evidence?identifier=FR-1&document={PATHS[0]}", headers=auth_headers
        )
    ).json()
    assert set(body) == {"evidence"} and len(body["evidence"]) == 3
    assert "footprint" in body["evidence"][0]


@pytest.mark.asyncio
async def test_agent_list_evidence_unchanged(app, auth_headers, builder):
    """The agent route's pieces and fields as they were before the change: the full view of every
    piece, filtered by identifier, document and review state."""
    await _documents(app, auth_headers, builder)
    await _seed(3, states=("awaiting", "accepted"))

    everything = (await app.get(AGENT_EVIDENCE, headers=builder)).json()
    assert set(everything) == {"evidence"}
    assert len(everything["evidence"]) == 6
    assert all(set(row) == AGENT_VIEW_FIELDS for row in everything["evidence"])

    by_document = (await app.get(f"{AGENT_EVIDENCE}?document={PATHS[1]}", headers=builder)).json()
    assert len(by_document["evidence"]) == 3
    by_state = (await app.get(f"{AGENT_EVIDENCE}?review_state=accepted", headers=builder)).json()
    assert {row["review_state"] for row in by_state["evidence"]} == {"accepted"}
    by_identifier = (
        await app.get(f"{AGENT_EVIDENCE}?identifier=FR-1&document={PATHS[0]}", headers=builder)
    ).json()
    assert len(by_identifier["evidence"]) == 3


@pytest.mark.asyncio
async def test_page_filters_by_task_and_requirement_so_older_pieces_are_reachable(
    app, auth_headers, builder
):
    await _documents(app, auth_headers, builder)
    await _seed(60)
    async with async_session_factory() as session:
        oldest = (
            await session.execute(
                select(RequirementEvidence).order_by(RequirementEvidence.produced_at.asc()).limit(1)
            )
        ).scalar_one()
        oldest.task_id = "task-old"
        requirement_id = oldest.requirement_id
        await session.commit()

    by_task = await app.get(f"{BASE}/spec/evidence?limit=25&task=task-old", headers=auth_headers)
    assert by_task.status_code == 200, by_task.text
    assert [row["id"] for row in by_task.json()["evidence"]] == [oldest.id]
    assert by_task.json()["total"] == 1

    by_requirement = await app.get(
        f"{BASE}/spec/evidence?limit=25&requirement={requirement_id}", headers=auth_headers
    )
    body = by_requirement.json()
    assert body["total"] == 60 and {r["requirement_id"] for r in body["evidence"]} == {
        requirement_id
    }
