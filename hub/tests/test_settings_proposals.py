"""Agents propose settings changes; only the operator applies
(`agents-propose-settings-changes-the-operator-edits-and-applies`, task `store-and-agent-tools`).

Criteria: proposal-recorded (FR-1), refuses-unknown-credential-no-purpose (FR-2),
no-agent-write-path (FR-3), every-setting-covered (FR-4), the Hub half of changed-since-shown
(FR-7) and agent-reads-current (FR-13).
"""

import json
from typing import Optional

import pytest
from pydantic import create_model
from sqlalchemy import func, select

from hub import mcp_server, settings_proposals
from hub import settings_registry as registry
from hub.agent_auth import hash_run_token
from hub.db.engine import async_session_factory
from hub.db.models import Charter, Conversation, Run, Runner, SettingsProposal

PROJECT = "proj-test"
SETTINGS = f"/api/v1/projects/{PROJECT}/settings"
PROPOSALS = f"/api/v1/projects/{PROJECT}/settings-proposals"
AGENT_PROPOSE = "/api/v1/agent-actions/settings-proposals"
AGENT_READ = "/api/v1/agent-actions/settings"
CHECK = "unit-tests"
TIMEOUT = f"project.checks.{CHECK}.timeout_seconds"
AGENT = "Developer"
SECRET = "aw_live_" + "s3cr3tvalue" * 3


async def _start_run(agent: str = AGENT, conversation: Optional[str] = "conv-sprop") -> dict:
    """A running run for *agent*, in *conversation*, and the headers its credential sends."""
    token = f"aw_run_sprop-{agent}-{conversation}"
    run_id = f"run-sprop-{agent}"
    async with async_session_factory() as session:
        if conversation is not None:
            session.add(Conversation(id=conversation, project_id=PROJECT, agent=agent))
        session.add(
            Run(
                id=run_id,
                project_id=PROJECT,
                agent=agent,
                status="running",
                turn_depth=0,
                conversation_id=conversation,
                capability_token_hash=hash_run_token(token),
            )
        )
        await session.commit()
    return {"run_id": run_id, "headers": {"Authorization": f"Bearer {token}"}}


async def _seed_check(app, auth_headers, timeout: int = 120) -> None:
    response = await app.put(
        SETTINGS,
        json={"checks": [{"name": CHECK, "command": "pytest", "timeout_seconds": timeout}]},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text


async def _proposal_count() -> int:
    async with async_session_factory() as session:
        return await session.scalar(select(func.count()).select_from(SettingsProposal))


async def _first(model):
    async with async_session_factory() as session:
        return (
            (await session.execute(select(model).where(model.project_id == PROJECT)))
            .scalars()
            .first()
        )


async def _every_setting() -> dict:
    """Every proposable setting's raw value, unredacted, for a byte-for-byte comparison."""
    async with async_session_factory() as session:
        reader = registry.Reader(session, PROJECT)
        values = {}
        for address in await reader.every_address():
            values[address.setting] = (await reader.describe(address))["value"]
        return json.loads(json.dumps(values, sort_keys=True, default=str))


# ---------------------------------------------------------------------------
# proposal-recorded (FR-1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_proposal_is_recorded_with_its_agent_run_and_conversation(
    app, auth_headers, add_agent, monkeypatch
):
    await add_agent(AGENT)
    await _seed_check(app, auth_headers)
    run = await _start_run()
    broadcasts = []

    async def _broadcast(project_id, event_type, data):
        broadcasts.append((project_id, event_type, data))

    monkeypatch.setattr(settings_proposals.sse_manager, "broadcast", _broadcast)
    before = await _every_setting()

    response = await app.post(
        AGENT_PROPOSE,
        json={
            "summary": "Give the tests room and declare the bundle",
            "entries": [
                {"setting": TIMEOUT, "value": 300, "purpose": "It timed out twice under load."},
                {
                    "setting": "project.generated_files",
                    "value": {"paths": ["dist/**"], "command": "npm run build"},
                    "purpose": "The bundle conflicts on every landing.",
                },
            ],
        },
        headers=run["headers"],
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "open"
    assert [entry["setting"] for entry in body["entries"]] == [TIMEOUT, "project.generated_files"]
    assert body["entries"][0]["label"] == "Timeout (seconds)"
    async with async_session_factory() as session:
        rows = (await session.execute(select(SettingsProposal))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert (row.source, row.from_agent, row.run_id, row.conversation_id) == (
        "agent",
        AGENT,
        run["run_id"],
        "conv-sprop",
    )
    assert [entry["setting"] for entry in row.entries] == [TIMEOUT, "project.generated_files"]
    assert row.entries[0]["value_at_proposal"] == 120
    assert row.entries[0]["proposed_value"] == 300
    assert row.entries[1]["value_at_proposal"] is None
    assert broadcasts == [
        (
            PROJECT,
            "settings_proposal_created",
            {"id": row.id, "status": "open", "conversation_id": "conv-sprop"},
        )
    ]
    # Creating a proposal changes no setting (FR-3).
    assert await _every_setting() == before


@pytest.mark.asyncio
async def test_hub_code_proposes_with_no_agent_and_no_conversation(app, auth_headers):
    await _seed_check(app, auth_headers)
    async with async_session_factory() as session:
        proposal = await settings_proposals.create(
            session,
            PROJECT,
            source="manager",
            entries=[{"setting": TIMEOUT, "value": 600, "purpose": "Harness send-backs."}],
            summary="From the manager",
        )
    listed = (await app.get(PROPOSALS, headers=auth_headers)).json()["proposals"]
    assert [(p["id"], p["source"], p["from_agent"], p["conversation_id"]) for p in listed] == [
        (proposal.id, "manager", None, None)
    ]


# ---------------------------------------------------------------------------
# refuses-unknown-credential-no-purpose (FR-2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, code",
    [
        ("unknown", "unknown_setting"),
        ("unknown_target", "unknown_setting"),
        ("env_vars", "credential_setting"),
        ("token_in_flags", "credential_value"),
        ("no_purpose", "purpose_missing"),
        ("overlap", "overlapping_settings"),
    ],
)
async def test_a_malformed_proposal_is_refused_naming_the_entry_and_records_nothing(
    app, auth_headers, add_agent, case, code
):
    await add_agent(AGENT, config={"env_vars": {"API_TOKEN": "x"}})
    await _seed_check(app, auth_headers)
    run = await _start_run()
    runner = await _first(Runner)
    good = {"setting": "project.hop_budget", "value": 8, "purpose": "Longer chains."}
    offending = {
        "unknown": {"setting": "project.no_such_setting", "value": 1, "purpose": "x"},
        "unknown_target": {
            "setting": "project.checks.no-such-check.timeout_seconds",
            "value": 1,
            "purpose": "x",
        },
        "env_vars": {
            "setting": f"agent.{AGENT}.config.env_vars",
            "value": {"API_TOKEN": "y"},
            "purpose": "x",
        },
        "token_in_flags": {
            "setting": f"runner.{runner.id}.flags",
            "value": ["--verbose", f"--api-key={SECRET}"],
            "purpose": "x",
        },
        "no_purpose": {"setting": TIMEOUT, "value": 300, "purpose": "  "},
        "overlap": {"setting": "project.hop_budget", "value": 9, "purpose": "Again."},
    }[case]

    response = await app.post(
        AGENT_PROPOSE, json={"entries": [good, offending]}, headers=run["headers"]
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == code
    assert detail["entry"] == 1
    assert detail["setting"] == offending["setting"]
    assert SECRET not in response.text
    assert await _proposal_count() == 0


@pytest.mark.asyncio
async def test_a_proposal_with_no_entries_is_refused(app):
    run = await _start_run()
    response = await app.post(AGENT_PROPOSE, json={"entries": []}, headers=run["headers"])
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "no_entries"
    assert await _proposal_count() == 0


# ---------------------------------------------------------------------------
# no-agent-write-path (FR-3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_agent_credential_writes_no_setting(app, auth_headers, add_agent):
    await add_agent(AGENT)
    await _seed_check(app, auth_headers)
    run = await _start_run()
    headers = run["headers"]
    runner = await _first(Runner)
    charter = await _first(Charter)
    created = await app.post(
        f"/api/v1/projects/{PROJECT}/jobs",
        json={"name": "nightly", "agent": AGENT, "message": "go", "cron": "0 3 * * *"},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    before = await _every_setting()

    writes = [
        ("PUT", SETTINGS, {"hop_budget": 99}),
        ("PATCH", f"/api/v1/projects/{PROJECT}/runners/{runner.id}", {"model": "x"}),
        ("PATCH", f"/api/v1/projects/{PROJECT}/charters/{charter.id}", {"content": "x"}),
        ("PATCH", f"/api/v1/projects/{PROJECT}/agents/{AGENT}", {"description": "x"}),
        ("PATCH", f"/api/v1/projects/{PROJECT}/jobs/{job_id}", {"enabled": False}),
        ("PATCH", f"/api/v1/projects/{PROJECT}/manager/jobs/titles", {"enabled": True}),
    ]
    for method, path, body in writes:
        response = await app.request(method, path, json=body, headers=headers)
        assert response.status_code == 401, (method, path, response.status_code, response.text)

    # The job tools are the named exception, and refused while allow_agent_jobs is off.
    job_calls = [
        (
            "POST",
            "/api/v1/agent-actions/jobs",
            {"name": "n", "agent": AGENT, "message": "m", "cron": "0 3 * * *"},
        ),
        ("PATCH", f"/api/v1/agent-actions/jobs/{job_id}", {"enabled": False}),
        ("POST", f"/api/v1/agent-actions/jobs/{job_id}/run", None),
        ("POST", f"/api/v1/agent-actions/jobs/{job_id}/archive", None),
    ]
    for method, path, body in job_calls:
        response = await app.request(method, path, json=body, headers=headers)
        assert response.status_code == 403, (method, path, response.status_code, response.text)

    # Proposing and reading change nothing either.
    proposed = await app.post(
        AGENT_PROPOSE,
        json={"entries": [{"setting": "project.allow_agent_jobs", "value": True, "purpose": "x"}]},
        headers=headers,
    )
    assert proposed.status_code == 201, proposed.text
    assert (await app.get(AGENT_READ, headers=headers)).status_code == 200

    assert await _every_setting() == before


def test_no_agent_action_route_is_a_settings_route(app):
    """The agent plane reaches no settings handler: each is mounted under the operator's project
    routes only, behind the operator credential."""
    from hub.api.v1 import agents, charters, manager, projects, runners
    from hub.api.v1.agent_actions import router as agent_router

    settings_handlers = {
        projects.update_project_settings,
        runners.update_runner,
        charters.update_charter,
        agents.patch_agent,
        manager.update_manager_job,
    }
    assert not {route.endpoint for route in agent_router.routes} & settings_handlers


def test_the_tools_call_their_routes(monkeypatch):
    seen = []
    monkeypatch.setattr(
        mcp_server,
        "_hub_request",
        lambda method, path, body=None, params=None, **_: seen.append((method, path, body, params))
        or {},
    )
    entries = [{"setting": TIMEOUT, "value": 300, "purpose": "x"}]
    mcp_server.propose_settings_change(entries, summary="s")
    mcp_server.read_settings("project.")
    assert seen == [
        ("POST", "/settings-proposals", {"entries": entries, "summary": "s"}, None),
        ("GET", "/settings", None, {"prefix": "project."}),
    ]
    assert {"propose_settings_change", "read_settings"} <= set(mcp_server._CALLABLE_TOOLS)


# ---------------------------------------------------------------------------
# every-setting-covered (FR-4)
# ---------------------------------------------------------------------------


def _operator_settable_fields() -> dict:
    """Every operator-settable field, by registry kind, derived from the settings models."""
    from hub.api.v1 import manager
    from hub.api.v1.agents import _PATCH_AGENT_FIELDS, ROSTER_CONFIG_KEYS
    from hub.api.v1.projects import ProjectCheck, ProjectSettings
    from hub.schemas import jobs
    from hub.schemas.charters import CharterUpdate
    from hub.schemas.runners import RunnerUpdate

    return {
        "project": set(ProjectSettings.model_fields),
        "check": set(ProjectCheck.model_fields),
        "agent": set(_PATCH_AGENT_FIELDS),
        "agent_config": set(ROSTER_CONFIG_KEYS) | {"env_vars"},
        "runner": set(RunnerUpdate.model_fields),
        "charter": set(CharterUpdate.model_fields),
        "job": set(jobs.JobUpdate.model_fields),
        "manager_job": set(manager.JobUpdate.model_fields),
    }


def _coverage_problems(fields_by_kind: dict) -> list:
    problems = []
    kinds = registry.kinds()
    for kind_key, fields in fields_by_kind.items():
        kind = kinds[kind_key]
        proposable, excluded = set(kind.proposable), set(kind.excluded)
        for name in sorted(proposable & excluded):
            problems.append(f"{kind_key}.{name} is both proposable and excluded")
        for name in sorted(fields - proposable - excluded):
            problems.append(f"{kind_key}.{name} is neither proposable nor excluded")
    return problems


def test_every_operator_setting_is_proposable_or_excluded():
    assert _coverage_problems(_operator_settable_fields()) == []


def test_a_field_added_to_a_settings_model_without_listing_it_fails():
    from hub.api.v1.projects import ProjectSettings

    grown = create_model("Grown", __base__=ProjectSettings, brand_new_setting=(int, 1))
    fields = _operator_settable_fields()
    fields["project"] = set(grown.model_fields)
    assert _coverage_problems(fields) == [
        "project.brand_new_setting is neither proposable nor excluded"
    ]


def test_every_proposable_setting_has_words_and_a_known_type():
    for kind in registry.kinds().values():
        for name, spec in kind.proposable.items():
            assert spec.label and spec.value_type in registry.VALUE_TYPES, (kind.key, name)
            assert (spec.options is not None) == (spec.value_type == "choice"), (kind.key, name)
            if kind.key == "project":
                assert spec.section, name
    assert "env_vars" in registry.kinds()["agent_config"].excluded


# ---------------------------------------------------------------------------
# changed-since-shown, the Hub half (FR-7)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_setting_changed_since_the_proposal_shows_both_values(app, auth_headers, add_agent):
    await add_agent(AGENT)
    await _seed_check(app, auth_headers, timeout=120)
    run = await _start_run()
    created = await app.post(
        AGENT_PROPOSE,
        json={
            "entries": [
                {"setting": TIMEOUT, "value": 300, "purpose": "Timed out."},
                {"setting": "project.checkpoint_mode", "value": "offered", "purpose": "Full."},
            ]
        },
        headers=run["headers"],
    )
    proposal_id = created.json()["id"]
    await _seed_check(app, auth_headers, timeout=180)

    one = await app.get(f"{PROPOSALS}/{proposal_id}", headers=auth_headers)
    assert one.status_code == 200, one.text
    timeout, mode = one.json()["entries"]
    assert timeout["current_value"] == 180
    assert timeout["value_at_proposal"] == 120
    assert timeout["proposed_value"] == 300
    assert timeout["changed_since_proposal"] is True
    assert (timeout["label"], timeout["group"], timeout["value_type"]) == (
        "Timeout (seconds)",
        f"Checks ▸ {CHECK}",
        "number",
    )
    assert (timeout["applied"], timeout["applied_value"]) == (False, None)
    assert mode["changed_since_proposal"] is False
    assert mode["value_type"] == "choice"
    assert [option["value"] for option in mode["options"]] == ["off", "offered", "automatic"]

    listed = await app.get(PROPOSALS, headers=auth_headers)
    assert [p["id"] for p in listed.json()["proposals"]] == [proposal_id]
    assert (await app.get(f"{PROPOSALS}?status=applied", headers=auth_headers)).json() == {
        "proposals": []
    }
    assert (await app.get(f"{PROPOSALS}/sprop-nope", headers=auth_headers)).status_code == 404
    # The operator routes take the operator's credential, never a run's.
    assert (await app.get(PROPOSALS, headers=run["headers"])).status_code == 401


# ---------------------------------------------------------------------------
# agent-reads-current (FR-13)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_agent_reads_current_settings_and_never_a_credential(app, auth_headers, add_agent):
    await add_agent(AGENT, config={"env_vars": {"API_TOKEN": SECRET}, "read_only": False})
    await _seed_check(app, auth_headers, timeout=120)
    await _seed_check(app, auth_headers, timeout=180)
    runner = await _first(Runner)
    async with async_session_factory() as session:
        row = await session.get(Runner, runner.id)
        row.flags = ["--verbose", f"--api-key={SECRET}"]
        await session.commit()
    run = await _start_run()

    timeout = await app.get(AGENT_READ, params={"prefix": TIMEOUT}, headers=run["headers"])
    agent = await app.get(AGENT_READ, params={"prefix": f"agent.{AGENT}."}, headers=run["headers"])
    every = await app.get(AGENT_READ, headers=run["headers"])

    assert timeout.status_code == 200, timeout.text
    assert timeout.json()["settings"] == [
        {
            "setting": TIMEOUT,
            "label": "Timeout (seconds)",
            "group": f"Checks ▸ {CHECK}",
            "value": 180,
        }
    ]
    agent_settings = {item["setting"]: item["value"] for item in agent.json()["settings"]}
    assert agent_settings[f"agent.{AGENT}.config.read_only"] is False
    assert not any("env_vars" in setting for setting in agent_settings)
    for response in (timeout, agent, every):
        assert "aw_" not in response.text
    flags = {item["setting"]: item["value"] for item in every.json()["settings"]}[
        f"runner.{runner.id}.flags"
    ]
    assert flags[0] == "--verbose" and "<redacted>" in flags[1]
