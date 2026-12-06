"""An approved roadmap's slices are reordered, removed and added after approval
(`a-roadmap-that-is-recognisably-a-roadmap`, RTRR-3: FR-7, FR-8, FR-9).

The operator moves and removes (their own acts, applied at once, recorded as document events); only
an agent adds, in a conversation the operator opened with it. Each refusal and each history row has
a test here.
"""

# ruff: noqa: F811

import pytest
from sqlalchemy import select

from hub.db.engine import async_session_factory
from hub.db.models import Agent, SpecDocument, SpecDocumentEvent

from .test_next_slice_offer import _agents, _move, land  # noqa: F401 -- fixtures
from .test_spec_roadmaps import (  # noqa: F401 -- fixtures
    AGENT_DOCS,
    BASE,
    _agent_create,
    _agent_submit,
    _approve,
    _propose,
    _proposed_slice,
    _queued,
    _roadmap,
    _run,
    planner,
    scheduled,
)

MOVE = f"{BASE}/documents/slices/move"
REMOVE = f"{BASE}/documents/slices/remove"
CONVERSATION = f"{BASE}/documents/slices/conversation"
AMEND = "/api/v1/agent-actions/spec/documents/amend"


def _five():
    def one(key, after=()):
        return {
            "key": key,
            "title": f"Slice {key}",
            "intent": f"{key} outcome",
            "done": f"{key} is built",
            "builds_after": list(after),
        }

    return [one("s1"), one("s2", ["s1"]), one("s3"), one("s4", ["s3"]), one("s5")]


async def _roadmap_of_five(app, auth_headers, planner):
    path = await _agent_create(app, planner, kind="roadmap", title="The plan")
    saved = await _agent_submit(app, planner, path, _roadmap(slices=_five()))
    assert saved.status_code == 200, saved.text
    assert (await _propose(app, auth_headers, path))["blocking"] == []
    approved = await _approve(app, auth_headers, path)
    assert approved.status_code == 200, approved.text
    return path


async def _slices(app, auth_headers, path):
    response = await app.get(f"{BASE}/spec", params={"path": path}, headers=auth_headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _order(app, auth_headers, path):
    return [s["key"] for s in (await _slices(app, auth_headers, path))["slices"]]


async def _phase(path):
    async with async_session_factory() as session:
        return (
            await session.execute(select(SpecDocument.phase).where(SpecDocument.path == path))
        ).scalar_one()


async def _events(path, kind):
    async with async_session_factory() as session:
        document = (
            await session.execute(select(SpecDocument).where(SpecDocument.path == path))
        ).scalar_one()
        rows = await session.execute(
            select(SpecDocumentEvent).where(
                SpecDocumentEvent.document_id == document.id, SpecDocumentEvent.kind == kind
            )
        )
        return list(rows.scalars().all())


@pytest.mark.asyncio
async def test_the_operator_moves_a_not_drafted_slice_at_once(app, auth_headers, planner):
    path = await _roadmap_of_five(app, auth_headers, planner)

    response = await app.post(
        MOVE, json={"path": path, "slice": "s5", "position": 3}, headers=auth_headers
    )

    assert response.status_code == 200, response.text
    body = await _slices(app, auth_headers, path)
    assert [s["key"] for s in body["slices"]] == ["s1", "s2", "s5", "s3", "s4"]
    assert await _phase(path) == "approved", "no re-approval"
    (event,) = await _events(path, "slice_moved")
    assert (event.actor_kind, event.actor) == ("operator", "operator")
    assert event.detail == {"slice": "s5", "from": 5, "to": 3}


@pytest.mark.asyncio
async def test_moving_to_the_slices_own_place_records_nothing(app, auth_headers, planner):
    path = await _roadmap_of_five(app, auth_headers, planner)

    response = await app.post(
        MOVE, json={"path": path, "slice": "s5", "position": 5}, headers=auth_headers
    )

    assert response.status_code == 200 and response.json()["moved"] is False
    assert await _events(path, "slice_moved") == []


@pytest.mark.asyncio
async def test_a_position_outside_the_roadmap_is_refused(app, auth_headers, planner):
    path = await _roadmap_of_five(app, auth_headers, planner)

    response = await app.post(
        MOVE, json={"path": path, "slice": "s5", "position": 6}, headers=auth_headers
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "position_out_of_range"
    assert await _order(app, auth_headers, path) == ["s1", "s2", "s3", "s4", "s5"]


@pytest.mark.asyncio
async def test_operator_moves_approved_slice_but_not_a_built_one(
    app, auth_headers, planner, scheduled
):
    path = await _roadmap_of_five(app, auth_headers, planner)
    slice_path = await _proposed_slice(app, auth_headers, planner, path, key="s1")

    # Drafting may move.
    response = await app.post(
        MOVE, json={"path": path, "slice": "s1", "position": 2}, headers=auth_headers
    )
    assert response.status_code == 200, response.text

    approved = await _approve(app, auth_headers, slice_path)
    assert approved.status_code == 200, approved.text
    (task_id,) = approved.json()["tasks_created"]
    approved_move = await app.post(
        MOVE, json={"path": path, "slice": "s1", "position": 1}, headers=auth_headers
    )
    assert approved_move.status_code == 200, approved_move.text
    assert approved_move.json()["moved"] is True
    assert (await _order(app, auth_headers, path))[0] == "s1"

    await _move(app, auth_headers, task_id, "in_progress", "completed", "under_review", "approved")
    await land(task_id)
    built_refusal = await app.post(
        MOVE, json={"path": path, "slice": "s1", "position": 1}, headers=auth_headers
    )
    assert built_refusal.status_code == 409
    assert built_refusal.json()["detail"]["code"] == "slice_not_movable"
    assert "Built" in built_refusal.json()["detail"]["message"]
    assert len(await _events(path, "slice_moved")) == 2, "only the moves that applied are recorded"


@pytest.mark.asyncio
async def test_moving_a_slice_ahead_of_one_it_builds_after_warns_and_applies(
    app, auth_headers, planner
):
    path = await _roadmap_of_five(app, auth_headers, planner)

    response = await app.post(
        MOVE, json={"path": path, "slice": "s4", "position": 2}, headers=auth_headers
    )

    assert response.status_code == 200, response.text
    by_key = {s["key"]: s for s in (await _slices(app, auth_headers, path))["slices"]}
    assert (await _order(app, auth_headers, path))[1] == "s4"
    assert "s3" in by_key["s4"]["warning"]
    assert by_key["s3"]["warning"] is None and by_key["s5"]["warning"] is None


@pytest.mark.asyncio
async def test_the_operator_removes_a_not_drafted_slice_and_it_is_recorded(
    app, auth_headers, planner
):
    path = await _roadmap_of_five(app, auth_headers, planner)

    response = await app.post(REMOVE, json={"path": path, "slice": "s5"}, headers=auth_headers)

    assert response.status_code == 200, response.text
    assert await _order(app, auth_headers, path) == ["s1", "s2", "s3", "s4"]
    (event,) = await _events(path, "slice_removed")
    assert event.actor == "operator"
    assert event.detail["slice"] == "s5"


@pytest.mark.asyncio
async def test_removing_a_slice_drops_it_from_others_builds_after_and_says_so(
    app, auth_headers, planner
):
    path = await _roadmap_of_five(app, auth_headers, planner)

    response = await app.post(REMOVE, json={"path": path, "slice": "s3"}, headers=auth_headers)

    assert response.status_code == 200, response.text
    assert response.json()["dropped_from_builds_after"] == ["s4"]
    by_key = {s["key"]: s for s in (await _slices(app, auth_headers, path))["slices"]}
    assert by_key["s4"]["builds_after"] == [] and by_key["s2"]["builds_after"] == ["s1"]
    (event,) = await _events(path, "slice_removed")
    assert event.detail["dropped_from_builds_after"] == ["s4"]


@pytest.mark.asyncio
async def test_a_slice_a_document_names_is_not_removed_and_the_refusal_names_it(
    app, auth_headers, planner
):
    path = await _roadmap_of_five(app, auth_headers, planner)
    slice_path = await _proposed_slice(app, auth_headers, planner, path, key="s3")

    response = await app.post(REMOVE, json={"path": path, "slice": "s3"}, headers=auth_headers)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "slice_named_by_document" and slice_path in detail["message"]
    assert "s3" in await _order(app, auth_headers, path)
    assert await _events(path, "slice_removed") == []


@pytest.mark.asyncio
async def test_a_slice_is_edited_only_on_an_approved_roadmap(app, auth_headers, planner):
    path = await _agent_create(app, planner, kind="roadmap", title="Still exploring")
    saved = await _agent_submit(app, planner, path, _roadmap(slices=_five()))
    assert saved.status_code == 200, saved.text

    for route, body in (
        (MOVE, {"slice": "s5", "position": 1}),
        (REMOVE, {"slice": "s5"}),
    ):
        response = await app.post(route, json={"path": path, **body}, headers=auth_headers)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "roadmap_not_approved"


@pytest.mark.asyncio
async def test_add_a_slice_opens_a_conversation_seeded_with_the_roadmap(
    app, auth_headers, planner, scheduled
):
    await _agents("planner")
    path = await _roadmap_of_five(app, auth_headers, planner)

    response = await app.post(CONVERSATION, json={"path": path}, headers=auth_headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["agent"] == "planner", "defaults to the roadmap's author"
    (entry,) = await _queued("planner")
    assert entry.conversation_id == body["conversation_id"]
    assert path in entry.content and "add_slice" in entry.content
    for key in ("s1", "s2", "s3", "s4", "s5"):
        assert key in entry.content, "seeded with the roadmap's slices"
    assert ("proj-test", "planner") in scheduled
    # Nothing was added by hand: the roadmap is as it was.
    assert await _order(app, auth_headers, path) == ["s1", "s2", "s3", "s4", "s5"]
    (event,) = await _events(path, "slice_conversation_started")
    assert event.detail["agent"] == "planner"


@pytest.mark.asyncio
async def test_the_conversation_is_refused_for_an_agent_that_is_not_open(
    app, auth_headers, planner, scheduled
):
    path = await _roadmap_of_five(app, auth_headers, planner)

    response = await app.post(
        CONVERSATION, json={"path": path, "agent": "ghost"}, headers=auth_headers
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "agent_not_open"
    assert await _queued("ghost") == []


@pytest.mark.asyncio
async def test_the_asked_agent_adds_a_slice_marked_and_recorded_not_listed_for_review(
    app, auth_headers, planner, scheduled
):
    await _agents("planner", "scout")
    path = await _roadmap_of_five(app, auth_headers, planner)
    started = await app.post(
        CONVERSATION, json={"path": path, "agent": "scout"}, headers=auth_headers
    )
    assert started.status_code == 200, started.text
    scout = await _run(
        "run-scout", "aw_run_scout-secret", agent="scout", conversation_id="conv-scout"
    )

    response = await app.post(
        AMEND,
        json={
            "path": path,
            "op": "add_slice",
            "reason": "Operator wants a polish slice",
            "how_to_check": "It reads third on the roadmap",
            "change": {
                "title": "Polish pass",
                "intent": "It feels finished",
                "done": "The polish list is empty",
                "builds_after": ["s1"],
                "position": 3,
            },
        },
        headers=scout,
    )

    assert response.status_code == 201, response.text
    assert response.json()["op"] == "add_slice" and response.json()["target"] == "polish-pass"
    body = await _slices(app, auth_headers, path)
    assert [s["key"] for s in body["slices"]] == ["s1", "s2", "polish-pass", "s3", "s4", "s5"]
    added = body["slices"][2]
    assert added["added_after_approval"] is True and added["added_by"] == "scout"
    assert added["builds_after"] == ["s1"] and added["state"] == "Not drafted"
    assert await _phase(path) == "approved"
    # Recorded in the roadmap's history, and nothing waits for the operator's review (FR-2).
    listed = await app.get(f"{BASE}/documents/{path}/amendments", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["amendments"] == []
    (edited,) = await _events(path, "roadmap_edited")
    assert (edited.actor, edited.run_id) == ("scout", "run-scout")
    assert edited.detail["op"] == "add_slice"
    assert edited.detail["reason"] == "Operator wants a polish slice"
    assert edited.detail["slices_added"] == ["polish-pass"]
    (added_event,) = await _events(path, "slice_added")
    assert (added_event.actor, added_event.run_id) == ("scout", "run-scout")


@pytest.mark.asyncio
async def test_an_agent_the_operator_did_not_ask_cannot_add_a_slice(
    app, auth_headers, planner, scheduled
):
    path = await _roadmap_of_five(app, auth_headers, planner)
    async with async_session_factory() as session:
        session.add(Agent(id="ag-other", project_id="proj-test", name="other"))
        await session.commit()
    other = await _run("run-other", "aw_run_other-secret", agent="other", conversation_id="conv-o")

    response = await app.post(
        AMEND,
        json={
            "path": path,
            "op": "add_slice",
            "reason": "I think it is needed",
            "how_to_check": "n/a",
            "change": {"title": "Uninvited"},
        },
        headers=other,
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "not_working_on_roadmap"
    assert await _order(app, auth_headers, path) == ["s1", "s2", "s3", "s4", "s5"]


@pytest.mark.asyncio
async def test_an_added_slice_is_refused_when_it_names_a_missing_slice_or_position(
    app, auth_headers, planner, scheduled
):
    path = await _roadmap_of_five(app, auth_headers, planner)

    for change in (
        {"title": "Bad dependency", "builds_after": ["nope"]},
        {"title": "Bad position", "position": 9},
        {"title": "Duplicate", "key": "s1"},
        {"intent": "no title"},
    ):
        response = await app.post(
            AMEND,
            json={
                "path": path,
                "op": "add_slice",
                "reason": "r",
                "how_to_check": "c",
                "change": change,
            },
            headers=planner,
        )
        assert response.status_code == 422, (change, response.text)
    assert await _order(app, auth_headers, path) == ["s1", "s2", "s3", "s4", "s5"]


@pytest.mark.asyncio
async def test_no_route_adds_a_slice_from_a_form(app, auth_headers, planner):
    path = await _roadmap_of_five(app, auth_headers, planner)

    for route in ("slices", "slices/add", "slices/create"):
        response = await app.post(
            f"{BASE}/documents/{route}",
            json={"path": path, "title": "By hand", "slice": "by-hand"},
            headers=auth_headers,
        )
        assert response.status_code in (404, 405, 422), (route, response.status_code)
    assert await _order(app, auth_headers, path) == ["s1", "s2", "s3", "s4", "s5"]
    assert AGENT_DOCS  # the agent route is the only door


# An agent working on an approved roadmap edits it in place
# (`edit-an-approved-roadmap-without-re-approving-it`, FR-1..FR-7) --------------------------------


def _edited(**changes):
    """The five slices with `changes` ({key: {field: value}}) applied."""
    by_key = {s["key"]: s for s in _five()}
    for key, fields in changes.items():
        by_key[key] = {**by_key[key], **fields}
    return list(by_key.values())


async def _edit(app, headers, path, change, reason="move scope"):
    return await app.post(
        AMEND,
        json={
            "path": path,
            "op": "edit_roadmap",
            "reason": reason,
            "how_to_check": "read the roadmap",
            "change": change,
        },
        headers=headers,
    )


async def _content(path):
    """The roadmap's stored content, phase and history, to show a refusal wrote nothing."""
    async with async_session_factory() as session:
        document = (
            await session.execute(select(SpecDocument).where(SpecDocument.path == path))
        ).scalar_one()
        events = await session.execute(
            select(SpecDocumentEvent.id).where(SpecDocumentEvent.document_id == document.id)
        )
        return document.content_digest, document.phase, sorted(e for (e,) in events.all())


async def _stranger(name):
    await _agents(name)
    return await _run(
        f"run-{name}", f"aw_run_{name}-secret", agent=name, conversation_id=f"conv-{name}"
    )


def _assert_refused(response, status, code, *needles):
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert detail["code"] == code, detail
    for needle in needles:
        assert needle in detail["message"], (needle, detail["message"])


async def _approved_slice(app, auth_headers, headers, path, key):
    slice_path = await _proposed_slice(app, auth_headers, headers, path, key=key)
    approved = await _approve(app, auth_headers, slice_path)
    assert approved.status_code == 200, approved.text
    (task_id,) = approved.json()["tasks_created"]
    return slice_path, task_id


@pytest.mark.asyncio
async def test_one_edit_rewords_two_slices_and_reorders_them_with_one_history_entry(
    app, auth_headers, planner
):
    """multi-slice-edit-is-one-act and history-names-agent-run-slices (FR-1, FR-3)."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    slices = _edited(
        s2={"intent": "s2 outcome, now with the routing from s3"},
        s3={"intent": "s3 outcome without the routing"},
    )
    slices = [slices[0], slices[2], slices[1], slices[3], slices[4]]  # s3 before s2

    response = await _edit(app, planner, path, {"slices": slices, "summary": "A new summary"})

    assert response.status_code == 201, response.text
    body = await _slices(app, auth_headers, path)
    assert [s["key"] for s in body["slices"]] == ["s1", "s3", "s2", "s4", "s5"]
    by_key = {s["key"]: s for s in body["slices"]}
    assert by_key["s2"]["intent"] == "s2 outcome, now with the routing from s3"
    assert by_key["s3"]["intent"] == "s3 outcome without the routing"
    assert await _phase(path) == "approved", "no re-approval"
    (event,) = await _events(path, "roadmap_edited")
    assert (event.actor_kind, event.actor, event.run_id) == ("agent", "planner", "run-planner")
    assert event.detail["reason"] == "move scope"
    assert sorted(event.detail["slices_changed"]) == ["s2", "s3"]
    assert event.detail["order_changed"] is True
    assert event.detail["text_changed"] == ["summary"]
    assert event.detail["slices_added"] == [] and event.detail["slices_removed"] == []


@pytest.mark.asyncio
async def test_the_roadmaps_own_text_is_edited_and_read_back(app, auth_headers, planner):
    """FR-1: the roadmap's own text, shown in its read at once (FR-2)."""
    path = await _roadmap_of_five(app, auth_headers, planner)

    response = await _edit(
        app,
        planner,
        path,
        {
            "title": "The plan, renamed",
            "summary": "A new summary",
            "open_questions": [{"question": "Which carrier first?", "slice": "s2"}],
        },
    )

    assert response.status_code == 201, response.text
    read = await app.get(f"{BASE}/spec", params={"path": path}, headers=auth_headers)
    assert read.status_code == 200, read.text
    assert "A new summary" in read.text and "The plan, renamed" in read.text
    assert "Which carrier first?" in read.text
    (event,) = await _events(path, "roadmap_edited")
    assert event.detail["text_changed"] == ["title", "summary", "open_questions"]
    assert await _phase(path) == "approved"


@pytest.mark.asyncio
async def test_an_added_and_a_reworded_slice_wait_for_no_review(app, auth_headers, planner):
    """no-review-item (FR-2)."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    slices = _edited(s1={"title": "Slice one, reworded"})
    slices.insert(
        2,
        {
            "key": "polish",
            "title": "Polish",
            "intent": "It feels finished",
            "done": "The polish list is empty",
            "builds_after": ["s1"],
        },
    )

    response = await _edit(app, planner, path, {"slices": slices})

    assert response.status_code == 201, response.text
    listed = await app.get(f"{BASE}/documents/{path}/amendments", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["amendments"] == []
    by_key = {s["key"]: s for s in (await _slices(app, auth_headers, path))["slices"]}
    assert by_key["s1"]["title"] == "Slice one, reworded"
    assert by_key["polish"]["added_after_approval"] is True
    assert by_key["polish"]["added_by"] == "planner"
    (event,) = await _events(path, "roadmap_edited")
    assert event.detail["slices_added"] == ["polish"]
    assert event.detail["slices_changed"] == ["s1"]


@pytest.mark.asyncio
async def test_a_slices_change_document_is_approved_after_its_slice_is_edited(
    app, auth_headers, planner, scheduled
):
    """slice-doc-stays-approvable (FR-2)."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    slice_path = await _proposed_slice(app, auth_headers, planner, path, key="s2")

    edited = await _edit(app, planner, path, {"slices": _edited(s2={"intent": "s2, reworded"})})
    assert edited.status_code == 201, edited.text
    approved = await _approve(app, auth_headers, slice_path)

    assert approved.status_code == 200, approved.text
    assert await _phase(slice_path) == "approved"


@pytest.mark.asyncio
async def test_an_agent_not_working_on_the_roadmap_is_refused_and_nothing_is_written(
    app, auth_headers, planner
):
    """stranger-agent-refused (FR-4)."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    other = await _stranger("other")
    before = await _content(path)

    response = await _edit(app, other, path, {"slices": _edited(s2={"intent": "mine now"})})

    _assert_refused(response, 403, "not_working_on_roadmap")
    assert await _content(path) == before


@pytest.mark.asyncio
async def test_the_author_of_a_slices_change_document_edits_another_slice(
    app, auth_headers, planner
):
    """slice-doc-author-allowed (FR-4)."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    zed = await _stranger("zed")
    await _proposed_slice(app, auth_headers, zed, path, key="s2")

    response = await _edit(app, zed, path, {"slices": _edited(s3={"intent": "s3, reworded"})})

    assert response.status_code == 201, response.text
    by_key = {s["key"]: s for s in (await _slices(app, auth_headers, path))["slices"]}
    assert by_key["s3"]["intent"] == "s3, reworded"


@pytest.mark.asyncio
async def test_an_agent_asked_to_add_a_slice_may_edit(app, auth_headers, planner, scheduled):
    """FR-4: an agent the operator opened an Add a slice conversation with."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    scout = await _stranger("scout")
    started = await app.post(
        CONVERSATION, json={"path": path, "agent": "scout"}, headers=auth_headers
    )
    assert started.status_code == 200, started.text

    response = await _edit(app, scout, path, {"slices": _edited(s5={"title": "Fifth"})})

    assert response.status_code == 201, response.text


@pytest.mark.asyncio
async def test_an_edit_touching_a_built_slice_is_refused_whole(
    app, auth_headers, planner, scheduled
):
    """built-slice-refused (FR-5)."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    _, task_id = await _approved_slice(app, auth_headers, planner, path, "s1")
    await _move(app, auth_headers, task_id, "in_progress", "completed", "under_review", "approved")
    await land(task_id)
    assert (await _slices(app, auth_headers, path))["slices"][0]["state"] == "Built"
    before = await _content(path)

    response = await _edit(
        app,
        planner,
        path,
        {"slices": _edited(s1={"intent": "rewritten history"}, s2={"intent": "s2, reworded"})},
    )

    _assert_refused(response, 409, "slice_locked", "'s1' is Built")
    assert await _content(path) == before
    by_key = {s["key"]: s for s in (await _slices(app, auth_headers, path))["slices"]}
    assert by_key["s1"]["intent"] == "s1 outcome" and by_key["s2"]["intent"] == "s2 outcome"


@pytest.mark.asyncio
async def test_moving_a_building_slice_is_refused(app, auth_headers, planner, scheduled):
    """building-slice-refused (FR-5)."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    _, task_id = await _approved_slice(app, auth_headers, planner, path, "s1")
    await _move(app, auth_headers, task_id, "in_progress")
    assert (await _slices(app, auth_headers, path))["slices"][0]["state"] == "Building"
    slices = _five()

    response = await _edit(app, planner, path, {"slices": [*slices[1:3], slices[0], *slices[3:]]})

    _assert_refused(response, 409, "slice_locked", "'s1' is Building")
    assert await _order(app, auth_headers, path) == ["s1", "s2", "s3", "s4", "s5"]


@pytest.mark.asyncio
async def test_a_locked_slice_is_untouched_when_another_moves_past_it(
    app, auth_headers, planner, scheduled
):
    """FR-5: moving a Not drafted slice past a Building one does not touch it; removing a slice it
    builds after does."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    _, task_id = await _approved_slice(app, auth_headers, planner, path, "s2")
    await _move(app, auth_headers, task_id, "in_progress")
    slices = _five()

    moved = await _edit(app, planner, path, {"slices": [slices[4], *slices[:4]]})
    assert moved.status_code == 201, moved.text

    current = (await _slices(app, auth_headers, path))["slices"]
    kept = [
        {k: s[k] for k in ("key", "title", "intent", "done", "builds_after")}
        for s in current
        if s["key"] != "s1"
    ]
    removed = await _edit(app, planner, path, {"slices": kept})
    _assert_refused(removed, 409, "slice_locked", "'s2' is Building")


@pytest.mark.asyncio
async def test_an_approved_slice_with_no_build_is_edited_and_its_document_stays_approved(
    app, auth_headers, planner, scheduled
):
    """approved-slice-editable (FR-5)."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    slice_path, _ = await _approved_slice(app, auth_headers, planner, path, "s1")
    assert (await _slices(app, auth_headers, path))["slices"][0]["state"] == "Approved"

    response = await _edit(app, planner, path, {"slices": _edited(s1={"intent": "s1, reworded"})})

    assert response.status_code == 201, response.text
    assert (await _slices(app, auth_headers, path))["slices"][0]["intent"] == "s1, reworded"
    assert await _phase(slice_path) == "approved"


@pytest.mark.asyncio
async def test_a_slice_a_document_names_is_not_removed_or_rekeyed(app, auth_headers, planner):
    """named-slice-not-removed (FR-6)."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    slice_path = await _proposed_slice(app, auth_headers, planner, path, key="s3")
    before = await _content(path)
    removed = [
        {**s, "builds_after": []} if s["key"] == "s4" else s for s in _five() if s["key"] != "s3"
    ]
    rekeyed = _edited(s3={"key": "s3-renamed"}, s4={"builds_after": ["s3-renamed"]})

    for slices in (removed, rekeyed):
        response = await _edit(app, planner, path, {"slices": slices})
        _assert_refused(response, 409, "slice_named_by_document", "'s3'", slice_path)
    assert await _content(path) == before


@pytest.mark.asyncio
async def test_an_edit_that_leaves_the_roadmap_invalid_is_refused(app, auth_headers, planner):
    """invalid-edit-refused (FR-7), and each of FR-7's other rules."""
    path = await _roadmap_of_five(app, auth_headers, planner)
    before = await _content(path)

    for change, needle in (
        ({"slices": _edited(s2={"builds_after": ["nowhere"]})}, "nowhere"),
        ({"slices": [*_five(), _five()[0]]}, "duplicate slice key"),
        ({"slices": []}, "no slices"),
        ({"slices": _edited(s3={"done": "yes"})}, "finished"),
        ({"open_questions": [{"question": "Which?", "slice": "s9"}]}, "s9"),
    ):
        response = await _edit(app, planner, path, change)
        _assert_refused(response, 422, "payload_invalid", needle)
    assert await _content(path) == before


@pytest.mark.asyncio
async def test_edit_roadmap_is_refused_on_a_change_document(app, auth_headers, planner, scheduled):
    path = await _roadmap_of_five(app, auth_headers, planner)
    slice_path, _ = await _approved_slice(app, auth_headers, planner, path, "s1")

    response = await _edit(app, planner, slice_path, {"summary": "nope"})

    _assert_refused(response, 422, "amendment_invalid")
