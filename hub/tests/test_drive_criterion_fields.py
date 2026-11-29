"""An acceptance drive's criterion says where it runs, what happens if it cannot, and how it samples.

`specs-catch-missing-refresh-paths-and-under-specified-drives-before-the-build`, task
drive-criterion-fields, through the real routes: an agent's save, its read, `confirm-criteria`, and
the operator's Check and approval. The Check rules themselves are in `test_spec_completeness.py`,
the corpus guard in `test_drive_fields_leave_old_documents_unchanged.py`.
"""

import copy

import pytest
from sqlalchemy import func, select

from hub import mcp_server, spec_completeness, spec_render, spec_service
from hub.db.engine import async_session_factory
from hub.db.models import RequirementDrift
from hub.spec_payload import validate_payload

from .test_criterion_confirmations import _check, _confirm, _criteria_read, _phase
from .test_spec_documents_api import (  # noqa: F401  (run_headers is a fixture)
    AGENT,
    PATH,
    _create,
    _document,
    _submit,
    run_headers,
)
from .test_spec_journey_briefing import _place

FIELDS = {
    "drive": True,
    "runs_on": "a throwaway Hub on a port the drive reserves, never :8000",
    "if_cannot_run": "end with report_cannot_satisfy naming why; no retry",
    "stages": [{"name": "working", "min_seconds": 4}, {"name": "landing", "min_seconds": 2.5}],
    "sample_every_seconds": 1,
}
NAMES = tuple(FIELDS)


def _criterion(**extra):
    return {
        "key": "c1",
        "requirement": "alpha",
        "given": "g",
        "when": "w",
        "then": "t",
        "how_to_check": "py -3.11 scripts/drive/x.py",
        "checked_by": "agent",
        **extra,
    }


async def _save(app, headers, document):
    saved = await _submit(app, headers, document)
    assert saved.status_code == 200, saved.text
    return saved.json()


async def _read(app, headers):
    read = await app.get(AGENT, params={"path": PATH}, headers=headers)
    assert read.status_code == 200, read.text
    return read.json()


async def _drift_rows():
    async with async_session_factory() as session:
        return (await session.execute(select(func.count()).select_from(RequirementDrift))).scalar()


# fields-round-trip-and-show
@pytest.mark.asyncio
async def test_fields_round_trip_and_show(app, auth_headers, run_headers, tmp_path):  # noqa: F811
    await _create(app, auth_headers)
    saved = await _save(
        app, run_headers, _document(acceptance_criteria=[_criterion(**copy.deepcopy(FIELDS))])
    )
    assert "unknown_field" not in {b["code"] for b in saved["blocking"]}

    criterion = (await _criteria_read(app, run_headers))["c1"]
    assert {name: criterion[name] for name in NAMES} == FIELDS

    payload = validate_payload(_document(acceptance_criteria=[_criterion(**copy.deepcopy(FIELDS))]))
    html = spec_render.render_document(
        payload, {"alpha": "FR-1"}, phase="exploring", stored_payload={}
    )
    for shown in (
        "Acceptance drive: yes",
        "Runs on: a throwaway Hub on a port the drive reserves, never :8000",
        "If it cannot run: end with report_cannot_satisfy naming why; no retry",
        "Stages: working (at least 4 s), landing (at least 2.5 s)",
        "Samples every: 1 s",
    ):
        assert spec_render._e(shown) in html, shown

    text = mcp_server.submit_spec_document.__doc__ or ""
    for name in NAMES:
        assert f"`{name}`" in text, name


# fields-change-no-confirmation
@pytest.mark.asyncio
async def test_fields_change_no_confirmation(
    app, auth_headers, run_headers, tmp_path  # noqa: F811
):
    await _create(app, auth_headers)
    await _save(app, run_headers, _document(acceptance_criteria=[_criterion()]))
    assert (await _confirm(app, run_headers, ("c1", "new"))).status_code == 200
    drift_before = await _drift_rows()

    # Added, then each changed in turn.
    changes = [
        copy.deepcopy(FIELDS),
        {**copy.deepcopy(FIELDS), "drive": False},
        {**copy.deepcopy(FIELDS), "runs_on": "somewhere else"},
        {**copy.deepcopy(FIELDS), "if_cannot_run": "something else"},
        {**copy.deepcopy(FIELDS), "stages": [{"name": "only", "min_seconds": 9}]},
        {**copy.deepcopy(FIELDS), "sample_every_seconds": 3},
        copy.deepcopy(FIELDS),
    ]
    for fields in changes:
        saved = await _save(app, run_headers, _document(acceptance_criteria=[_criterion(**fields)]))
        assert "criteria_unconfirmed" not in {b["code"] for b in saved["blocking"]}, fields
        confirmation = (await _criteria_read(app, run_headers))["c1"]["confirmation"]
        assert confirmation["current"] is True, fields

    # Read and submitted back unchanged: every field as it was, the confirmation still current.
    read = await _read(app, run_headers)
    resubmitted = _document(requirements=read["requirements"])
    del resubmitted["acceptance_criteria"]
    await _save(app, run_headers, resubmitted)
    criterion = (await _criteria_read(app, run_headers))["c1"]
    assert {name: criterion[name] for name in NAMES} == FIELDS
    assert criterion["confirmation"]["current"] is True
    assert await _drift_rows() == drift_before


def _everything_drawn():
    """A change whose drive task's criteria carry no drive mark, with a drive criterion elsewhere
    that states neither where nor if-not, and stages that cannot be sampled."""
    requirements = [
        {"key": "alpha", "statement": "It drives", "modal": "MUST"},
        {"key": "beta", "statement": "It is built", "modal": "MUST"},
    ]
    criteria = [
        _criterion(),
        _criterion(
            key="c2", requirement="beta", drive=True, stages=[{"name": "brief", "min_seconds": 0.4}]
        ),
        _criterion(
            key="c3", requirement="beta", stages=[{"name": "untimed"}], sample_every_seconds=2
        ),
    ]
    person = {
        "builder": "Developer",
        "builder_reason": "it is small",
        "checker": "QA",
        "checker_reason": "another profile",
    }
    tasks = [
        {
            "key": "drive",
            "description": "Write the drive",
            "requirements": ["alpha"],
            "files": ["d.py"],
            **person,
        },
        {
            "key": "build",
            "description": "Build it",
            "requirements": ["beta"],
            "depends_on": ["drive"],
            "files": ["b.py"],
            **person,
        },
    ]
    return _document(requirements=requirements, acceptance_criteria=criteria, tasks=tasks)


NEW_CODES = {
    "drive_criterion_unmarked",
    "drive_criterion_incomplete",
    "drive_stage_unsampled",
    "drive_sampling_unstated",
}


# never-refuses
@pytest.mark.asyncio
async def test_never_refuses(app, auth_headers, run_headers, tmp_path, monkeypatch):  # noqa: F811
    async def unanswered(session, document):
        return [
            spec_completeness.Finding(
                "pre_mortem_unanswered", "pre_mortem", "1 of 1 pre-mortem findings unanswered"
            )
        ]

    monkeypatch.setattr(spec_service, "_pre_mortem_gap", unanswered)
    await _create(app, auth_headers)
    await _place(step="build", size="large")
    await _save(app, run_headers, _everything_drawn())
    confirmed = await _confirm(app, run_headers, ("c1", "new"), ("c2", "new"), ("c3", "new"))
    assert confirmed.status_code == 200, confirmed.text

    expected = NEW_CODES | {"pre_mortem_unanswered"}
    saved = await _save(app, run_headers, _everything_drawn())
    assert saved["blocking"] == []
    assert expected <= {w["code"] for w in saved["warnings"]}

    checked = await _check(app, auth_headers)
    assert checked["blocking"] == []
    assert expected <= {w["code"] for w in checked["warnings"]}

    asked = await _phase(app, auth_headers, "approved")
    assert asked.status_code == 409, asked.text
    detail = asked.json()["detail"]
    assert detail["code"] == "approval_warnings"
    assert "blocking" not in detail
    assert expected <= {w["code"] for w in detail["warnings"]}

    approved = await _phase(app, auth_headers, "approved", approve_anyway=True)
    assert approved.status_code == 200, approved.text
    assert approved.json()["phase"] == "approved"
