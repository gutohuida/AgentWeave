"""Instance-operator authentication and explicit project route contracts."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from hub.agent_auth import hash_run_token
from hub.db.engine import async_session_factory
from hub.db.models import Agent, AgentHeartbeat, ApiKey, OperatorCredential, Project, Run, Task


async def _add_second_project() -> None:
    async with async_session_factory() as session:
        session.add(Project(id="proj-second", name="Second Project"))
        await session.commit()


@pytest.mark.asyncio
async def test_instance_operator_credential_lists_every_project(app, auth_headers) -> None:
    await _add_second_project()

    response = await app.get("/api/v1/projects", headers=auth_headers)

    assert response.status_code == 200
    assert {project["id"] for project in response.json()} == {"proj-test", "proj-second"}


@pytest.mark.asyncio
async def test_project_collection_includes_safe_live_agent_summary(app, auth_headers) -> None:
    async with async_session_factory() as session:
        session.add(
            Agent(
                id="agent-project-summary",
                project_id="proj-test",
                name="summary-agent",
                color_index=3,
            )
        )
        session.add(
            AgentHeartbeat(
                id="heartbeat-project-summary",
                project_id="proj-test",
                agent="summary-agent",
                status="running",
                timestamp=datetime.now(timezone.utc),
            )
        )
        await session.commit()

    response = await app.get("/api/v1/projects", headers=auth_headers)
    project = next(item for item in response.json() if item["id"] == "proj-test")
    assert project["agents"] == [
        {
            "id": "agent-project-summary",
            "name": "summary-agent",
            "color_index": 3,
            "status": "running",
            "last_seen": project["agents"][0]["last_seen"],
        }
    ]
    assert project["agents"][0]["last_seen"] is not None
    assert "path_key" not in project


@pytest.mark.asyncio
async def test_project_summary_reports_running_for_a_run_with_no_heartbeat(
    app, auth_headers
) -> None:
    """A Hub-triggered run posts no heartbeat, so the rail's own endpoint has to
    read `runs` the way /agents does — otherwise the rail dot stays grey for the
    whole run while every other surface shows green."""
    async with async_session_factory() as session:
        session.add(
            Agent(
                id="agent-live-run",
                project_id="proj-test",
                name="live-run-agent",
                color_index=1,
            )
        )
        session.add(
            Run(
                id="run-live-no-heartbeat",
                project_id="proj-test",
                agent="live-run-agent",
                status="running",
                capability_token_hash=hash_run_token("token-live-run"),
            )
        )
        await session.commit()

    response = await app.get("/api/v1/projects", headers=auth_headers)
    project = next(item for item in response.json() if item["id"] == "proj-test")
    summary = next(a for a in project["agents"] if a["name"] == "live-run-agent")

    assert summary["status"] == "running"
    # `last_seen` used to be asserted NULL here, which pinned the defect this test's own docstring
    # objects to: the rail read heartbeats for the timestamp while reading `runs` for the status,
    # so a live agent was "running" and "no activity yet" at the same time (2026-08-23 drive, F17).
    # It is now derived from the run, like the status beside it.
    assert summary["last_seen"] is not None


@pytest.mark.asyncio
async def test_project_summary_agrees_with_agents_endpoint_during_a_run(app, auth_headers) -> None:
    """The rail and the panels read different endpoints; they must not disagree
    about whether the same agent is running."""
    async with async_session_factory() as session:
        session.add(
            Agent(
                id="agent-parity",
                project_id="proj-test",
                name="parity-agent",
                color_index=2,
            )
        )
        session.add(
            Run(
                id="run-parity",
                project_id="proj-test",
                agent="parity-agent",
                status="running",
                capability_token_hash=hash_run_token("token-parity"),
            )
        )
        await session.commit()

    projects = await app.get("/api/v1/projects", headers=auth_headers)
    project = next(item for item in projects.json() if item["id"] == "proj-test")
    rail_status = next(a["status"] for a in project["agents"] if a["name"] == "parity-agent")

    agents = await app.get("/api/v1/projects/proj-test/agents", headers=auth_headers)
    panel_status = next(a["status"] for a in agents.json() if a["name"] == "parity-agent")

    assert rail_status == panel_status == "running"


@pytest.mark.asyncio
async def test_project_summary_is_idle_once_the_run_finishes(app, auth_headers) -> None:
    """Only `status == "running"` counts; a completed run must not pin the dot green."""
    async with async_session_factory() as session:
        session.add(
            Agent(
                id="agent-finished-run",
                project_id="proj-test",
                name="finished-run-agent",
                color_index=4,
            )
        )
        session.add(
            Run(
                id="run-finished",
                project_id="proj-test",
                agent="finished-run-agent",
                status="completed",
                capability_token_hash=hash_run_token("token-finished"),
            )
        )
        await session.commit()

    response = await app.get("/api/v1/projects", headers=auth_headers)
    project = next(item for item in response.json() if item["id"] == "proj-test")
    summary = next(a for a in project["agents"] if a["name"] == "finished-run-agent")

    assert summary["status"] == "idle"


@pytest.mark.asyncio
async def test_project_scoped_api_key_is_not_an_operator_credential(app) -> None:
    legacy_key = "aw_live_legacy_project_key_123456"
    async with async_session_factory() as session:
        session.add(ApiKey(id=legacy_key, project_id="proj-test", label="legacy", revoked=False))
        await session.commit()

    response = await app.get("/api/v1/projects", headers={"Authorization": f"Bearer {legacy_key}"})

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_operator_project_paths_isolate_task_resources(app, auth_headers) -> None:
    await _add_second_project()

    created = await app.post(
        "/api/v1/projects/proj-second/tasks",
        json={"title": "Second only"},
        headers=auth_headers,
    )
    first = await app.get("/api/v1/projects/proj-test/tasks", headers=auth_headers)
    second = await app.get("/api/v1/projects/proj-second/tasks", headers=auth_headers)

    assert created.status_code == 201
    assert first.status_code == 200
    assert first.json()["tasks"] == []
    assert first.json()["total"] == 0
    assert [task["title"] for task in second.json()["tasks"]] == ["Second only"]
    async with async_session_factory() as session:
        task = await session.scalar(select(Task).where(Task.title == "Second only"))
        assert task is not None
        assert task.project_id == "proj-second"


@pytest.mark.asyncio
async def test_unknown_project_id_is_rejected_before_resource_access(app, auth_headers) -> None:
    response = await app.get("/api/v1/projects/proj-does-not-exist/tasks", headers=auth_headers)
    assert response.status_code == 404
    assert response.json()["detail"] == "Project not found"


@pytest.mark.asyncio
async def test_run_credential_cannot_choose_an_operator_project_path(app) -> None:
    token = "aw_run_operator-boundary-test"
    async with async_session_factory() as session:
        session.add(
            Run(
                id="run-operator-boundary",
                project_id="proj-test",
                agent="bounded",
                status="running",
                capability_token_hash=hash_run_token(token),
            )
        )
        await session.commit()

    response = await app.get(
        "/api/v1/projects/proj-test/tasks",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 401


def test_operator_credential_model_has_no_project_binding() -> None:
    assert "project_id" not in OperatorCredential.__table__.columns


@pytest.mark.asyncio
async def test_open_get_and_relocate_existing_project(app, auth_headers, tmp_path) -> None:
    original = tmp_path / "original"
    relocated = tmp_path / "relocated"
    original.mkdir()

    opened = await app.post(
        "/api/v1/projects/open",
        json={"path": str(original)},
        headers=auth_headers,
    )
    assert opened.status_code == 200, opened.text
    project_id = opened.json()["id"]
    assert opened.json()["path_display"] == str(original.resolve())
    assert opened.json()["directory_state"] == "available"

    detail = await app.get(f"/api/v1/projects/{project_id}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["id"] == project_id

    original.rename(relocated)
    moved = await app.post(
        f"/api/v1/projects/{project_id}/relocate",
        json={"path": str(relocated)},
        headers=auth_headers,
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["id"] == project_id
    assert moved.json()["path_display"] == str(relocated.resolve())


@pytest.mark.asyncio
async def test_create_project_returns_agents_state_path_and_budgets(
    app, auth_headers, tmp_path
) -> None:
    target = tmp_path / "created"
    created = await app.post(
        "/api/v1/projects/create",
        json={"path": str(target), "name": "Created Project"},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["name"] == "Created Project"
    assert body["path_display"] == str(target.resolve())
    assert body["directory_state"] == "available"
    assert body["agents"] == []
    assert body["hop_budget"] == 6
    assert body["turn_delivery_cap"] == 10
    assert body["agent_budget"] == 8
    assert body["token_budget"] is None
    assert body["allow_agent_jobs"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "relative",
    [
        pytest.param("workspace/..", id="traversal-final-segment"),
        pytest.param("missing-parent/child", id="missing-parent"),
        pytest.param("a/b", id="nested-name-under-missing-parent"),
    ],
)
async def test_create_project_refuses_a_name_that_is_not_one_new_directory(
    app, auth_headers, tmp_path, relative
) -> None:
    # The dialog refuses these early (`projectNameProblem`); the route is the other half of the
    # same rule (F565): whatever joined path arrives, it creates at most one new directory and
    # leaves the parent exactly as it was.
    (tmp_path / "workspace").mkdir()
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))

    refused = await app.post(
        "/api/v1/projects/create",
        json={"path": str(tmp_path / relative), "name": "Nope"},
        headers=auth_headers,
    )

    assert 400 <= refused.status_code < 500, refused.text
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == before


@pytest.mark.asyncio
async def test_project_settings_update_is_validated_and_atomic(app, auth_headers) -> None:
    updated = await app.put(
        "/api/v1/projects/proj-test/settings",
        json={
            "name": "Renamed",
            "hop_budget": 9,
            "turn_delivery_cap": 4,
            "agent_budget": 12,
            "token_budget": 5000,
            "allow_agent_jobs": True,
        },
        headers=auth_headers,
    )
    assert updated.status_code == 200, updated.text
    # `warnings` is the save's answer (F541), not a setting: nothing to warn of here, and the
    # GET below is the settings themselves.
    saved = updated.json()
    assert saved.pop("warnings") == []
    assert saved == {
        "name": "Renamed",
        "hop_budget": 9,
        "turn_delivery_cap": 4,
        "agent_budget": 12,
        "token_budget": 5000,
        "allow_agent_jobs": True,
        # Defaulted rather than required, so a body written before the field still validates —
        # and defaults to costing nothing, because a settings save must not start spending
        # tokens on titles.
        "conversation_title_mode": "truncate",
        "conversation_title_runner_id": None,
        # A new project starts at "offered", changed 2026-08-19. The rule this line has always
        # encoded is unchanged and still holds: a settings save must not start spending tokens,
        # and must not start cutting conversations over. "offered" does neither — it only makes
        # the option reachable, and `CheckpointPolicy.automatic` is what acts unasked. What "off"
        # additionally bought was invisibility: a loop's continuity between firings *is* its
        # checkpoint, so a fresh project's loops silently had no memory (human-only check 13.2).
        # An existing project is untouched — `server_default` stays "off" and no migration
        # rewrites it, which is the upgrade-safety half of the original reasoning.
        "checkpoint_mode": "offered",
        "checkpoint_threshold_mode": None,
        "checkpoint_threshold_value": None,
        "checkpoint_notes_value": None,
        "checkpoint_runner_id": None,
        # reach-1019: no project default posture and no grants until the operator sets them.
        "default_permission_mode": None,
        "reach_grants": None,
        "checkpoint_model": None,
        # Off: a successor waits for an explicit Continue rather than starting a turn nobody
        # asked for. Off must not mean "type a message to get it moving", which was the friction
        # this setting exists to remove.
        "checkpoint_auto_continue": False,
        # Null, and null is what stops approval merging anywhere. A branch inferred here would be a
        # branch nobody chose, written to on the first approval after an upgrade.
        "main_branch": None,
        "checks": None,
        "checks_give_way": False,
        # The five default test-file patterns (`evidence-is-shown-to-fail-without-the-change-and-
        # test-edits-are-visible`, FR-13).
        "test_paths": ["tests/**", "**/test_*", "**/*_test.*", "**/*.test.*", "**/*.spec.*"],
        # Quarantine's defaults (FR-9 of `the-slow-checks-run-once-per-landing-...-quarantined`).
        "quarantine_threshold": 0.05,
        "quarantine_exit_passes": 20,
        # Off: one turn per profile at a time, as before
        # (`one-profile-runs-many-turns-at-once-on-different-tasks`, FR-15).
        "profiles_run_in_parallel": False,
        # Null: no generated paths until the operator sets them, so every conflict sends back as ever.
        "generated_files": None,
        # Off until the operator turns it on: pushing publishes the work
        # (`a-build-lands-as-one-pull-request`, FR-1).
        "pr_landing": False,
        # Off for a new project; its default follows PR landing (`local-and-github-main-stay-in-
        # sync`, D9).
        "main_sync": False,
        # `auto` until the operator changes it (`the-pull-request-host-is-one-interface`, FR-4).
        "pr_host": "auto",
        # Off, with no names, asking every 2 minutes for at most 60
        # (`the-pr-s-ci-is-the-full-check`, FR-1, FR-10).
        "pr_ci_full_check": False,
        "pr_ci_check_names": [],
        "pr_ci_interval_minutes": 2,
        "pr_ci_cutoff_minutes": 60,
        # Ignored until the operator says otherwise (`opencode-is-a-fourth-runner`, FR-13).
        "opencode_repo_config": "ignored",
    }
    queue_settings = await app.get(
        "/api/v1/projects/proj-test/queue/settings", headers=auth_headers
    )
    assert queue_settings.json() == {
        "hop_budget": 9,
        "turn_delivery_cap": 4,
        "agent_budget": 12,
        "allow_agent_jobs": True,
    }

    invalid = await app.put(
        "/api/v1/projects/proj-test/settings",
        json={
            "name": "Must not persist",
            "hop_budget": 0,
            "turn_delivery_cap": "many",
            "agent_budget": 1,
            "token_budget": -1,
            "allow_agent_jobs": False,
        },
        headers=auth_headers,
    )
    assert invalid.status_code == 422
    fields = {error["loc"][-1] for error in invalid.json()["detail"]}
    assert {"hop_budget", "turn_delivery_cap", "token_budget"} <= fields

    unchanged = await app.get("/api/v1/projects/proj-test/settings", headers=auth_headers)
    assert unchanged.status_code == 200
    assert unchanged.json()["name"] == "Renamed"


@pytest.mark.asyncio
async def test_setup_token_returns_operator_credential_without_project_selection(app) -> None:
    response = await app.get("/api/v1/setup/token", headers={"Host": "localhost"})
    assert response.status_code == 200
    assert response.json() == {"api_key": "aw_live_testkey_abcdefgh"}


@pytest.mark.asyncio
async def test_setup_token_does_not_fall_back_to_a_project_api_key(app) -> None:
    async with async_session_factory() as session:
        operator = await session.get(OperatorCredential, "aw_live_testkey_abcdefgh")
        assert operator is not None
        operator.revoked = True
        await session.commit()

    response = await app.get("/api/v1/setup/token", headers={"Host": "localhost"})
    assert response.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_path", "response_type"),
    [
        # `tasks` answers an object since F202: a bare array could not say it had been cut at
        # `limit`, and the cut takes the newest rows.
        ("/api/v1/projects/proj-test/tasks", dict),
        ("/api/v1/projects/proj-test/agents", list),
        (
            "/api/v1/projects/proj-test/agent/rostered/conversations",
            list,
        ),
        ("/api/v1/projects/proj-test/jobs", list),
        ("/api/v1/projects/proj-test/project/specs", dict),
        ("/api/v1/projects/proj-test/logs", list),
    ],
)
async def test_explicit_project_resource_routes_preserve_response_contracts(
    app, auth_headers, project_path: str, response_type: type
) -> None:
    # An agent's conversations are refused for a name nothing is recorded under (F194).
    async with async_session_factory() as session:
        session.add(Agent(id="agt-rostered", project_id="proj-test", name="rostered"))
        await session.commit()
    response = await app.get(project_path, headers=auth_headers)

    assert response.status_code == 200
    assert isinstance(response.json(), response_type)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy_path",
    [
        "/api/v1/tasks",
        "/api/v1/agents",
        "/api/v1/agent/missing/conversations",
        "/api/v1/jobs",
        "/api/v1/project/specs",
        "/api/v1/logs",
    ],
)
async def test_implicit_legacy_project_routes_are_removed(
    app, auth_headers, legacy_path: str
) -> None:
    response = await app.get(legacy_path, headers=auth_headers)

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_settings_change_can_name_only_what_it_changes(app, auth_headers) -> None:
    """The handler has always merged onto what is stored. Nothing could reach that merge.

    `ProjectSettings` has five required fields, so a body naming only the field it wanted to change
    was refused by request validation before the handler ran — and the comment promising that
    omission means unchanged described behaviour no client could obtain. Found when the only way to
    set a project's main branch turned out to be resending every other setting with it.
    """
    before = await app.get("/api/v1/projects/proj-test/settings", headers=auth_headers)
    assert before.status_code == 200, before.text
    original = before.json()

    changed = await app.put(
        "/api/v1/projects/proj-test/settings",
        json={"token_budget": 4242},
        headers=auth_headers,
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["token_budget"] == 4242

    # Everything the body did not name is exactly as it was.
    after = changed.json()
    for field, value in original.items():
        if field == "token_budget":
            continue
        assert after[field] == value, f"{field} changed without being named"


@pytest.mark.asyncio
async def test_half_a_paired_setting_is_accepted_when_the_project_holds_the_other(
    app, auth_headers
) -> None:
    """Cross-field rules are judged against the merged settings, not against the fragment.

    Validating the fragment would refuse a lone notes value for wanting a threshold the project
    already has — which is why the update model carries per-field constraints and not
    `validate_threshold`.
    """
    settings = (await app.get("/api/v1/projects/proj-test/settings", headers=auth_headers)).json()
    settings.update(
        {
            "checkpoint_mode": "offered",
            "checkpoint_threshold_mode": "tokens",
            "checkpoint_threshold_value": 150_000,
            "checkpoint_notes_value": 120_000,
        }
    )
    seeded = await app.put(
        "/api/v1/projects/proj-test/settings", json=settings, headers=auth_headers
    )
    assert seeded.status_code == 200, seeded.text

    alone = await app.put(
        "/api/v1/projects/proj-test/settings",
        json={"checkpoint_notes_value": 100_000},
        headers=auth_headers,
    )
    assert alone.status_code == 200, alone.text
    assert alone.json()["checkpoint_notes_value"] == 100_000
    assert alone.json()["checkpoint_threshold_value"] == 150_000


@pytest.mark.asyncio
async def test_a_partial_change_can_still_clear_a_field(app, auth_headers) -> None:
    """Omission means unchanged, so clearing has to stay separately expressible."""
    await app.put(
        "/api/v1/projects/proj-test/settings",
        json={"token_budget": 4242},
        headers=auth_headers,
    )
    cleared = await app.put(
        "/api/v1/projects/proj-test/settings",
        json={"token_budget": None},
        headers=auth_headers,
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["token_budget"] is None


@pytest.mark.asyncio
async def test_a_partial_change_is_still_validated(app, auth_headers) -> None:
    refused = await app.put(
        "/api/v1/projects/proj-test/settings",
        json={"hop_budget": 0},
        headers=auth_headers,
    )
    assert refused.status_code == 422, refused.text

    unknown = await app.put(
        "/api/v1/projects/proj-test/settings",
        json={"not_a_setting": 1},
        headers=auth_headers,
    )
    assert unknown.status_code == 422, unknown.text
