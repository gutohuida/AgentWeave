"""The manager's pre-mortem: its button, its automatic firing, what it lists and what reaches the author.

`the-spec-journey-spends-the-operator-s-attention-only-on-their-decisions`, FR-11 (D7). As in
`test_build_retrospective.py` the worker is faked: a test hands `pre_mortem.run_worker` what the
model would answer, so what is checked is what the Hub does with it. The real spawn is the
acceptance drive's (`scripts/drive/spec_journey_attention_drive.py`, phases 1 and 2).
"""

import asyncio

import pytest
from sqlalchemy import select

from hub import manager, pre_mortem
from hub.db.engine import async_session_factory
from hub.db.models import SpecDocument
from hub.worker import WorkerResult, WorkerUsage

from .test_spec_documents_api import BASE as DOCS
from .test_spec_documents_api import (
    _create,
    _document,
    _submit,
    run_headers,  # noqa: F401  (fixture)
)

P = "proj-test"
BASE = f"/api/v1/projects/{P}"
JOB = "pre-mortem"
PATH = "spec/changes/demo/spec.json"
HAIKU = "claude-haiku-4-5-20251001"
PREVIEW = f"{BASE}/agents/agent-context"

STORY = "The 200ms budget was measured on an idle machine; under load the route took 900ms."


class _Worker:
    """Stands in for `run_worker`: every call answers *answer*, or fails with a spawn failure."""

    def __init__(self, answer=None, *, fail=False) -> None:
        self.answer = answer
        self.fail = fail
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            return WorkerResult("spawn_failed", error="the CLI is not installed")
        answer = self.answer or pre_mortem.PreMortemAnswer(
            findings=[pre_mortem.Finding(story=STORY, requirement="FR-1", cites=["app.py:12"])]
        )
        return WorkerResult(
            "ok",
            parsed=answer,
            usage=WorkerUsage(input_tokens=11, output_tokens=7, cost_usd_micros=900),
            duration_ms=5,
        )


@pytest.fixture
def worker(monkeypatch):
    def install(answer=None, **kwargs):
        fake = _Worker(answer, **kwargs)
        monkeypatch.setattr(pre_mortem, "run_worker", fake)
        return fake

    return install


async def _configure(app, auth_headers, mode="button", **fields):
    created = await app.post(
        f"{BASE}/runners",
        json={"name": "pre-mortem", "cli": "claude", "model": HAIKU},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    patched = await app.patch(
        f"{BASE}/manager/jobs/{JOB}",
        json={"enabled": True, "runner_id": created.json()["id"], "mode": mode, **fields},
        headers=auth_headers,
    )
    assert patched.status_code == 200, patched.text
    return patched.json()


async def _drafted(app, auth_headers, run_headers, path=PATH):  # noqa: F811
    """A change document holding a requirement and its criterion."""
    await _create(app, auth_headers, path=path)
    submitted = await _submit(app, run_headers, _document(), path=path)
    assert submitted.status_code in (200, 201), submitted.text


async def _move(app, auth_headers, path=PATH, **change):
    moved = await app.post(
        f"{DOCS}/documents/journey", params={"path": path}, json=change, headers=auth_headers
    )
    assert moved.status_code == 200, moved.text
    return moved.json()


async def _document_id(path=PATH):
    async with async_session_factory() as session:
        return (
            await session.execute(select(SpecDocument.id).where(SpecDocument.path == path))
        ).scalar_one()


async def _listed(app, auth_headers, path=PATH):
    await pre_mortem.settled()
    listed = await app.get(
        f"{BASE}/manager/jobs/{JOB}/pre-mortems", params={"path": path}, headers=auth_headers
    )
    assert listed.status_code == 200, listed.text
    return listed.json()["pre_mortems"]


async def _firings():
    await pre_mortem.settled()
    async with async_session_factory() as session:
        return await manager.list_firings(session, P, job=JOB)


async def _briefing(app, auth_headers, path=PATH):
    response = await app.get(
        PREVIEW, params={"agent": "claude-1", "spec_document": path}, headers=auth_headers
    )
    assert response.status_code == 200, response.text
    return response.json()["context"]


# pre-mortem-button
@pytest.mark.asyncio
async def test_the_button_fires_once_and_the_route_lists_it(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
):
    fake = worker()
    await _configure(app, auth_headers)
    await _drafted(app, auth_headers, run_headers)

    pressed = await app.post(
        f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH}, headers=auth_headers
    )

    assert pressed.status_code == 202, pressed.text
    (firing,) = await _firings()
    document_id = await _document_id()
    assert firing["job"] == JOB and firing["outcome"] == "written"
    assert firing["subject"] == {"document": document_id, "path": PATH}
    assert firing["trigger"] == pre_mortem.REQUESTED
    assert firing["findings"] == [
        {
            "kind": None,
            "story": STORY,
            "requirement": "FR-1",
            "cites": ["app.py:12"],
            "from_history": False,
        }
    ]
    (listed,) = await _listed(app, auth_headers)
    assert listed["id"] == firing["id"] and listed["outcome"] == "written"
    assert listed["trigger"] == "requested" and listed["model"] == HAIKU
    assert listed["cost_usd_micros"] == 900
    # The read adds each finding's answer, null until the author answers it.
    assert listed["findings"] == [{**f, "answer": None} for f in firing["findings"]]
    # The reader is given the drafted requirement under its identifier, with its criterion.
    (call,) = fake.calls
    assert call["initiator"] == "operator" and call["kind"] == JOB
    assert '"identifier": "FR-1"' in call["prompt"] and '"key": "c1"' in call["prompt"]


@pytest.mark.asyncio
async def test_the_button_is_refused_while_the_job_is_off_and_nothing_fires(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
):
    fake = worker()
    await _drafted(app, auth_headers, run_headers)

    pressed = await app.post(
        f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH}, headers=auth_headers
    )

    assert pressed.status_code == 409
    assert "Pre-mortem job is off" in pressed.json()["detail"]
    assert await _firings() == [] and fake.calls == []


@pytest.mark.asyncio
async def test_the_button_answers_404_for_an_unknown_document_and_409_with_no_runner(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
):
    worker()
    await _drafted(app, auth_headers, run_headers)
    unknown = await app.post(
        f"{BASE}/manager/jobs/{JOB}/run",
        json={"path": "spec/changes/nope/spec.json"},
        headers=auth_headers,
    )
    await app.patch(f"{BASE}/manager/jobs/{JOB}", json={"enabled": True}, headers=auth_headers)
    no_runner = await app.post(
        f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH}, headers=auth_headers
    )
    listed_unknown = await app.get(
        f"{BASE}/manager/jobs/{JOB}/pre-mortems",
        params={"path": "spec/changes/nope/spec.json"},
        headers=auth_headers,
    )

    assert unknown.status_code == 404
    assert no_runner.status_code == 409 and "no runner" in no_runner.json()["detail"]
    assert listed_unknown.status_code == 404
    assert await _firings() == []


@pytest.mark.asyncio
async def test_a_button_whose_reader_finds_nothing_or_fails_is_listed_unwritten(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
):
    worker(pre_mortem.PreMortemAnswer(findings=[]))
    await _configure(app, auth_headers)
    await _drafted(app, auth_headers, run_headers)
    await app.post(f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH}, headers=auth_headers)
    await pre_mortem.settled()
    worker(fail=True)
    await app.post(f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH}, headers=auth_headers)

    failed, empty = await _listed(app, auth_headers)

    assert (failed["outcome"], empty["outcome"]) == ("failed", "empty")
    assert failed["findings"] == empty["findings"] == []
    assert "### Pre-mortem findings" not in await _briefing(app, auth_headers)


# pre-mortem-automatic
@pytest.mark.asyncio
async def test_automatic_fires_on_leaving_the_criteria_steps_and_not_for_a_fix(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
):
    fake = worker()
    await _configure(app, auth_headers, mode="automatic")
    large, small, fix = (f"spec/changes/{name}/spec.json" for name in ("large", "small", "fix"))
    for path, size, step in (
        (large, "large", "acceptance"),
        (small, "small", "requirements-and-acceptance"),
        (fix, "fix", "intake"),
    ):
        await _drafted(app, auth_headers, run_headers, path=path)
        await _move(app, auth_headers, path=path, size=size, step=step)
    assert await _firings() == [], "reaching a criteria step fires nothing"

    await _move(app, auth_headers, path=large, step="approach")
    await _move(app, auth_headers, path=small, step="tasks")
    await _move(app, auth_headers, path=fix, step="tasks")

    firings = await _firings()
    fired_for = sorted(f["subject"]["path"] for f in firings)
    assert fired_for == sorted([large, small])
    assert all(f["trigger"] == pre_mortem.CRITERIA_WRITTEN for f in firings)
    assert all(f["outcome"] == "written" for f in firings)
    assert len(fake.calls) == 2 and {c["initiator"] for c in fake.calls} == {"autonomous"}
    assert await _listed(app, auth_headers, path=fix) == []


@pytest.mark.asyncio
async def test_a_firing_that_completes_while_a_second_looks_for_one_is_not_fired_twice(
    app, auth_headers, run_headers, tmp_path, worker, monkeypatch  # noqa: F811
):
    """Two leaves in quick succession: the second must not fire once the first has completed, even
    when the first completes between the second's look for a completed firing and its claim (CI,
    2026-11-24: an empty firing was listed twice)."""
    fake = worker(pre_mortem.PreMortemAnswer(findings=[]))
    looked_once = asyncio.Event()

    async def answers_after_the_second_look(**kwargs):
        await looked_once.wait()
        return await fake(**kwargs)

    monkeypatch.setattr(pre_mortem, "run_worker", answers_after_the_second_look)
    await _configure(app, auth_headers, mode="automatic")
    await _drafted(app, auth_headers, run_headers)
    document_id = await _document_id()
    first = asyncio.get_running_loop().create_task(pre_mortem._fire_automatic(P, document_id))
    while (P, document_id, pre_mortem.REQUIREMENTS) not in pre_mortem._running:
        await asyncio.sleep(0.01)

    looked = pre_mortem.has_completed

    async def looks_then_lets_the_first_finish(db, project_id, doc_id, *rest):
        found = await looked(db, project_id, doc_id, *rest)
        if asyncio.current_task() is not first and not first.done():
            looked_once.set()
            await first
        return found

    monkeypatch.setattr(pre_mortem, "has_completed", looks_then_lets_the_first_finish)
    await asyncio.wait_for(pre_mortem._fire_automatic(P, document_id), timeout=20)
    looked_once.set()  # a second leave that never looked must still let the first finish
    await asyncio.wait_for(first, timeout=20)

    assert [f["outcome"] for f in await _firings()] == ["empty"]
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_button_only_mode_fires_on_no_advance(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
):
    fake = worker()
    await _configure(app, auth_headers, mode="button")
    await _drafted(app, auth_headers, run_headers)
    await _move(app, auth_headers, size="large", step="acceptance")

    await _move(app, auth_headers, step="approach")

    assert await _firings() == [] and fake.calls == []


@pytest.mark.asyncio
async def test_automatic_does_not_fire_moving_back_or_while_the_job_is_off(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
):
    fake = worker()
    await _drafted(app, auth_headers, run_headers)
    await _move(app, auth_headers, size="large", step="acceptance")
    await _move(app, auth_headers, step="approach")  # the job is off: nothing
    await pre_mortem.settled()  # judged when it fires, so let it fire before switching on
    await _configure(app, auth_headers, mode="automatic")
    await _move(app, auth_headers, step="acceptance")

    await _move(app, auth_headers, step="requirements")  # back: the criteria were not written

    assert await _firings() == [] and fake.calls == []


@pytest.mark.asyncio
async def test_automatic_with_no_runner_records_that_it_did_nothing(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
):
    fake = worker()
    await app.patch(
        f"{BASE}/manager/jobs/{JOB}",
        json={"enabled": True, "mode": "automatic"},
        headers=auth_headers,
    )
    await _drafted(app, auth_headers, run_headers)
    await _move(app, auth_headers, size="large", step="acceptance")

    await _move(app, auth_headers, step="approach")

    (firing,) = await _firings()
    assert firing["outcome"] == "failed" and "no runner" in firing["detail"]
    assert fake.calls == []


# pre-mortem-reaches-author
@pytest.mark.asyncio
async def test_the_briefing_carries_the_latest_written_findings(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
):
    await _configure(app, auth_headers)
    await _drafted(app, auth_headers, run_headers)
    assert "### Pre-mortem findings" not in await _briefing(app, auth_headers)

    worker()
    await app.post(f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH}, headers=auth_headers)
    await pre_mortem.settled()
    newer = "Nobody checks the route returns 404 for a trailing slash."
    worker(pre_mortem.PreMortemAnswer(findings=[pre_mortem.Finding(story=newer, cites=[])]))
    await app.post(f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH}, headers=auth_headers)
    await pre_mortem.settled()
    worker(fail=True)  # a failed firing after them does not hide the written one
    await app.post(f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH}, headers=auth_headers)
    await pre_mortem.settled()

    text = await _briefing(app, auth_headers)

    assert text.count("### Pre-mortem findings") == 1
    block = text[text.index("### Pre-mortem findings") :]
    assert newer in block and STORY not in block
    assert "Fix what you can" in block and "Bring the rest to the operator as questions" in block


@pytest.mark.asyncio
async def test_the_briefing_of_a_document_with_no_firing_has_no_heading(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
):
    worker()
    await _configure(app, auth_headers)
    await _drafted(app, auth_headers, run_headers)
    other = "spec/changes/other/spec.json"
    await _drafted(app, auth_headers, run_headers, path=other)
    await app.post(f"{BASE}/manager/jobs/{JOB}/run", json={"path": other}, headers=auth_headers)
    await pre_mortem.settled()

    assert "### Pre-mortem findings" in await _briefing(app, auth_headers, path=other)
    assert "### Pre-mortem findings" not in await _briefing(app, auth_headers)


def test_a_finding_names_a_requirement_only_by_one_of_the_documents_identifiers():
    answer = pre_mortem.PreMortemAnswer(
        findings=[
            pre_mortem.Finding(story="a", requirement="FR-1"),
            pre_mortem.Finding(story="b", requirement="alpha"),
            pre_mortem.Finding(story="c", requirement="FR-99"),
            pre_mortem.Finding(story="  "),
        ]
    )

    kept = pre_mortem.kept_findings(answer, {"alpha": "FR-1"})

    assert [(f["story"], f["requirement"]) for f in kept] == [
        ("a", "FR-1"),
        ("b", "FR-1"),
        ("c", None),
    ]


def test_a_finding_keeps_its_kind_one_to_seven_and_anything_else_is_none():
    answer = pre_mortem.PreMortemAnswer(
        findings=[
            pre_mortem.Finding(story=name, kind=kind)
            for name, kind in (("a", 3), ("b", 7), ("c", None), ("d", 9), ("e", "x"))
        ]
    )

    kept = pre_mortem.kept_findings(answer, {})

    assert [f["kind"] for f in kept] == [3, 7, None, None, None]
    assert set(pre_mortem.PROMPT_VERSIONS.values()).isdisjoint({"pre-mortem-1", "pre-mortem-2"})
    # Each pass's prompt names its own failure kinds (FR-2, FR-3).
    requirements = pre_mortem.prompt_for("requirements", {})
    build = pre_mortem.prompt_for("build", {})
    for number in range(1, 8):
        mine, other = (build, requirements) if number in (4, 7) else (requirements, build)
        assert f"\n{number}. " in mine and f"\n{number}. " not in other


@pytest.mark.asyncio
async def test_a_save_past_the_criteria_step_fires_once_and_a_failing_runner_is_capped(
    app, auth_headers, run_headers, worker  # noqa: F811
):
    fake = worker(fail=True)
    await _configure(app, auth_headers, mode="automatic")
    await _drafted(app, auth_headers, run_headers)
    await _move(app, auth_headers, size="large", step="approach")
    await _firings()
    for _ in range(5):
        saved = await _submit(app, run_headers, _document(), path=PATH)
        assert saved.status_code in (200, 201), saved.text
        await pre_mortem.settled()

    firings = await _firings()
    assert len(firings) == 3 and len(fake.calls) == 3
    assert all(f["outcome"] == "failed" for f in firings)


async def _stand_at(path, step, size="large"):
    """Put the stored document at *step* without a step move, as a document created there or
    stored under a former name stands."""
    async with async_session_factory() as session:
        document = (
            await session.execute(select(SpecDocument).where(SpecDocument.path == path))
        ).scalar_one()
        document.step = step
        document.size = size
        await session.commit()


async def _save(app, run_headers):  # noqa: F811
    saved = await _submit(app, run_headers, _document(), path=PATH)
    assert saved.status_code in (200, 201), saved.text


async def _fires_nothing_more(app, auth_headers, run_headers, fake):  # noqa: F811
    await _move(app, auth_headers, step="tasks")
    await _save(app, run_headers)
    await _firings()
    assert len(fake.calls) == 1


# step-jump-fires
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["a", "c", "d", "e"])
async def test_a_document_standing_past_the_criteria_step_fires_once_however_it_got_there(
    app, auth_headers, run_headers, worker, case  # noqa: F811
):
    fake = worker()
    await _configure(app, auth_headers, mode="automatic")
    await _drafted(app, auth_headers, run_headers)
    if case == "a":
        await _move(app, auth_headers, size="large", step="intake")
        assert await _firings() == []
        await _move(app, auth_headers, step="build")
    elif case == "c":
        await _move(app, auth_headers, size="small", step="requirements-and-acceptance")
        assert await _firings() == []
        await _move(app, auth_headers, step="build")
    elif case == "d":
        await _stand_at(PATH, "build")
        assert await _firings() == []
        await _save(app, run_headers)
    else:
        await _stand_at(PATH, "delivery")
        assert await _firings() == []
        await _save(app, run_headers)
    firings = await _firings()
    assert len(firings) == 1 and len(fake.calls) == 1
    await _fires_nothing_more(app, auth_headers, run_headers, fake)


@pytest.mark.asyncio
async def test_a_document_moving_through_acceptance_one_step_at_a_time_fires_once(
    app, auth_headers, run_headers, worker  # noqa: F811
):
    fake = worker()
    await _configure(app, auth_headers, mode="automatic")
    await _drafted(app, auth_headers, run_headers)
    await _move(app, auth_headers, size="large", step="requirements")
    await _move(app, auth_headers, step="acceptance")
    assert await _firings() == []
    await _move(app, auth_headers, step="approach")
    assert len(await _firings()) == 1
    await _fires_nothing_more(app, auth_headers, run_headers, fake)


@pytest.mark.asyncio
async def test_a_move_back_to_requirements_fires_nothing(
    app, auth_headers, run_headers, worker  # noqa: F811
):
    fake = worker()
    await _configure(app, auth_headers, mode="automatic")
    await _drafted(app, auth_headers, run_headers)
    await _move(app, auth_headers, size="large", step="acceptance")
    await _move(app, auth_headers, step="requirements")
    await _save(app, run_headers)
    assert await _firings() == [] and fake.calls == []


@pytest.mark.asyncio
async def test_two_quick_saves_past_the_criteria_step_fire_once(
    app, auth_headers, run_headers, worker  # noqa: F811
):
    fake = worker()
    await _configure(app, auth_headers, mode="automatic")
    await _drafted(app, auth_headers, run_headers)
    await _stand_at(PATH, "approach")
    await asyncio.gather(_save(app, run_headers), _save(app, run_headers))
    assert len(await _firings()) == 1 and len(fake.calls) == 1


# the-pre-mortem-is-grounded-in-this-project-s-past-failures: two passes (FR-1, FR-6, FR-11)

FILES = [{"key": "t1", "description": "Build it", "requirements": ["alpha"], "files": ["app.py"]}]
NO_FILES = [
    {"key": "t1", "description": "Build it", "requirements": ["alpha"], "files": []},
    {"key": "t2", "description": "Test it", "requirements": ["alpha"]},
]
#: The fields every firing records today (FR-11).
FIRING_FIELDS = {
    "job",
    "trigger",
    "subject",
    "runner_id",
    "cli",
    "model",
    "outcome",
    "detail",
    "duration_ms",
    "usage",
    "answer",
    "findings",
    "prompt_version",
}


async def _save_tasks(app, run_headers, tasks, path=PATH):  # noqa: F811
    saved = await _submit(app, run_headers, _document(tasks=tasks), path=path)
    assert saved.status_code in (200, 201), saved.text


async def _document_step(path=PATH):
    async with async_session_factory() as session:
        return (
            await session.execute(select(SpecDocument.step).where(SpecDocument.path == path))
        ).scalar_one()


def _passes(firings):
    """Each firing's (pass, trigger, outcome), oldest first."""
    return [(f.get("pass"), f["trigger"], f["outcome"]) for f in reversed(firings)]


# passes-stage-once
@pytest.mark.asyncio
async def test_each_pass_fires_once_after_its_trigger_however_often_it_is_saved(
    app, auth_headers, run_headers, worker  # noqa: F811
):
    fake = worker()
    await _configure(app, auth_headers, mode="automatic")
    await _drafted(app, auth_headers, run_headers)
    await _move(app, auth_headers, size="small", step="requirements-and-acceptance")
    for _ in range(3):
        await _save_tasks(app, run_headers, [])
    assert await _firings() == [], "neither pass fires at the criteria step"
    assert (await _document_step()) == "requirements-and-acceptance"

    # Saving tasks moves the small document past its criteria step (by content): the requirements
    # pass, and a build pass staged that finds no task files to read.
    for _ in range(3):
        await _save_tasks(app, run_headers, NO_FILES)
    assert (await _document_step()) in ("tasks", "build")
    assert _passes(await _firings()) == [("requirements", "criteria_written", "written")]

    for _ in range(3):
        await _save_tasks(app, run_headers, FILES)
    await _move(app, auth_headers, step="build")
    await _save_tasks(app, run_headers, FILES)

    firings = await _firings()
    assert _passes(firings) == [
        ("requirements", "criteria_written", "written"),
        ("build", "tasks_written", "written"),
    ]
    build, requirements = firings
    assert requirements["prompt_version"] == "pre-mortem-requirements-1"
    assert build["prompt_version"] == "pre-mortem-build-1"
    assert len(fake.calls) == 2
    first, second = fake.calls
    assert first["prompt_version"] == "pre-mortem-requirements-1"
    assert second["prompt_version"] == "pre-mortem-build-1"
    # The build pass reads the tasks with their files; the requirements pass does not.
    assert '"files": [' in second["prompt"] and '"tasks": [' not in first["prompt"]
    listed = await _listed(app, auth_headers)
    assert [(f["pass"], f["prompt_version"]) for f in listed] == [
        ("build", "pre-mortem-build-1"),
        ("requirements", "pre-mortem-requirements-1"),
    ]


@pytest.mark.asyncio
async def test_a_document_reaching_tasks_with_files_in_one_move_writes_both_passes_in_order(
    app, auth_headers, run_headers, worker  # noqa: F811
):
    fake = worker()
    await _configure(app, auth_headers, mode="automatic")
    await _drafted(app, auth_headers, run_headers)
    await _save_tasks(app, run_headers, FILES)
    await _move(app, auth_headers, size="small", step="requirements-and-acceptance")
    assert await _firings() == []

    await _move(app, auth_headers, step="tasks")

    assert [p for p, _, _ in _passes(await _firings())] == ["requirements", "build"]
    assert [c["prompt_version"] for c in fake.calls] == [
        "pre-mortem-requirements-1",
        "pre-mortem-build-1",
    ]


# passes-cap-separate
@pytest.mark.asyncio
async def test_a_requirements_pass_that_hit_its_cap_leaves_the_build_pass_its_own(
    app, auth_headers, run_headers, worker  # noqa: F811
):
    worker(fail=True)
    await _configure(app, auth_headers, mode="automatic")
    await _drafted(app, auth_headers, run_headers)
    await _move(app, auth_headers, size="small", step="tasks")
    for _ in range(4):
        await _save_tasks(app, run_headers, NO_FILES)
        await pre_mortem.settled()
    assert _passes(await _firings()) == [("requirements", "criteria_written", "failed")] * 3

    worker()
    await _save_tasks(app, run_headers, FILES)

    passes = _passes(await _firings())
    assert passes[-1] == ("build", "tasks_written", "written") and len(passes) == 4

    # The build pass has a cap of its own: three failed attempts, then nothing more.
    other = "spec/changes/other/spec.json"
    worker(fail=True)
    await _drafted(app, auth_headers, run_headers, path=other)
    await _move(app, auth_headers, path=other, size="fix", step="tasks")
    for _ in range(5):
        await _save_tasks(app, run_headers, FILES, path=other)
        await pre_mortem.settled()
    on_other = [f for f in await _firings() if f["subject"]["path"] == other]
    assert _passes(on_other) == [("build", "tasks_written", "failed")] * 3


# no-files-no-build-pass
@pytest.mark.asyncio
async def test_a_document_whose_tasks_declare_no_files_stages_no_build_pass(
    app, auth_headers, run_headers, worker  # noqa: F811
):
    worker()
    await _configure(app, auth_headers, mode="automatic")
    await _drafted(app, auth_headers, run_headers)
    await _move(app, auth_headers, size="small", step="tasks")
    await _save_tasks(app, run_headers, NO_FILES)
    await _save_tasks(app, run_headers, [])

    assert [p for p, _, _ in _passes(await _firings())] == ["requirements"]
    assert not pre_mortem.declares_files({"tasks": NO_FILES})
    assert not pre_mortem.declares_files({"tasks": [{"key": "t", "files": ["  "]}]})
    assert pre_mortem.declares_files({"tasks": FILES})


# button-refuses-empty-build
@pytest.mark.asyncio
async def test_a_build_pass_request_with_no_task_files_is_refused_and_a_requirements_one_runs(
    app, auth_headers, run_headers, worker  # noqa: F811
):
    fake = worker()
    await _configure(app, auth_headers)
    await _drafted(app, auth_headers, run_headers)
    await _save_tasks(app, run_headers, NO_FILES)
    run = f"{BASE}/manager/jobs/{JOB}/run"

    refused = await app.post(run, json={"path": PATH, "pass": "build"}, headers=auth_headers)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "no_task_files"
    assert "files" in refused.json()["detail"]["reason"]
    await pre_mortem.settled()
    assert await _firings() == [] and fake.calls == []

    started = await app.post(run, json={"path": PATH, "pass": "requirements"}, headers=auth_headers)
    assert started.status_code == 202, started.text
    unknown = await app.post(run, json={"path": PATH, "pass": "later"}, headers=auth_headers)
    assert unknown.status_code == 422
    await _save_tasks(app, run_headers, FILES)
    built = await app.post(run, json={"path": PATH, "pass": "build"}, headers=auth_headers)
    assert built.status_code == 202, built.text

    assert _passes(await _firings()) == [
        ("requirements", "requested", "written"),
        ("build", "requested", "written"),
    ]


# firing-fields-kept
@pytest.mark.asyncio
async def test_a_firing_of_either_pass_carries_every_field_a_firing_records(
    app, auth_headers, run_headers, worker  # noqa: F811
):
    worker()
    await _configure(app, auth_headers)
    await _drafted(app, auth_headers, run_headers)
    await _save_tasks(app, run_headers, FILES)
    for pass_ in pre_mortem.PASSES:
        pressed = await app.post(
            f"{BASE}/manager/jobs/{JOB}/run",
            json={"path": PATH, "pass": pass_},
            headers=auth_headers,
        )
        assert pressed.status_code == 202, pressed.text
        await pre_mortem.settled()
    worker(fail=True)
    await app.post(
        f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH, "pass": "build"}, headers=auth_headers
    )

    firings = await _firings()
    assert [f["pass"] for f in firings] == ["build", "build", "requirements"]
    for firing in firings:
        assert set(firing) >= FIRING_FIELDS, FIRING_FIELDS - set(firing)
        assert firing["prompt_version"] == pre_mortem.PROMPT_VERSIONS[firing["pass"]]
    for firing in firings[1:]:
        (finding,) = firing["findings"]
        assert set(finding) == {"kind", "story", "requirement", "cites", "from_history"}
        assert firing["usage"]["cost_usd_micros"] == 900 and firing["duration_ms"] == 5


def test_a_firing_recorded_before_the_passes_reads_as_the_requirements_pass():
    assert pre_mortem.pass_of({"outcome": "written"}) == "requirements"
    assert pre_mortem.pass_of(None) == "requirements"
    assert pre_mortem.pass_of({"pass": "build"}) == "build"
