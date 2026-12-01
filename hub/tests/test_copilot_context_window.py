"""The Copilot context window (`copilot-runs-through-its-sdk-with-a-context-window-you-choose`,
task `context-window`, D3/D4, FR-4, FR-5).

The profile's default is `Agent.config.copilot_context_window` (absent reads as the long window); a
conversation chooses its own through the catalog control `context_tier`, on an SDK runner only; the
turn's tier resolves conversation -> profile -> long_context and reaches the SDK session.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from hub.copilot_acp import TurnOutcome
from hub.copilot_sdk import context_tier
from hub.model_catalog import get_provider, validate_overrides
from hub.runner_adapters.copilot import CopilotSdkTransport
from hub.runner_events import text_event

from ._background_runs import await_background_runs

PROJECT = "proj-test"
BASE = f"/api/v1/projects/{PROJECT}"


class _Req:
    def __init__(self, control_overrides=None, agent_config=None):
        self.control_overrides = control_overrides
        self.agent_config = agent_config


def test_the_tier_resolves_conversation_then_profile_then_long():
    assert context_tier(_Req()) == "long_context"
    assert context_tier(_Req(agent_config={"copilot_context_window": "default"})) == "default"
    both = _Req({"context_tier": "long_context"}, {"copilot_context_window": "default"})
    assert context_tier(both) == "long_context"
    assert context_tier(_Req({"context_tier": "default"})) == "default"
    # A stored value that is neither tier is not passed to the SDK.
    assert context_tier(_Req({"context_tier": "huge"}, {"copilot_context_window": "x"})) == (
        "long_context"
    )


def test_context_tier_is_offered_on_an_sdk_runner_and_never_on_acp():
    control = get_provider("copilot").control("context_tier")
    assert [(v.id, v.label) for v in control.values] == [
        ("default", "Standard"),
        ("long_context", "Long"),
    ]
    assert control.default == "long_context"
    # The pre-F780 `context` control stays undeclared.
    assert get_provider("copilot").control("context") is None

    accepted, rejection = validate_overrides(
        "copilot", {"context_tier": "default"}, transport="sdk"
    )
    assert rejection is None and accepted == {"context_tier": "default"}

    for transport in (None, "acp"):
        accepted, rejection = validate_overrides(
            "copilot", {"context_tier": "default"}, transport=transport
        )
        assert accepted == {} and rejection is not None
        assert rejection.control == "context_tier"
        # A value the conversation already stores (the composer re-sends it) is dropped, not
        # refused.
        accepted, rejection = validate_overrides(
            "copilot",
            {"effort": "high", "context_tier": "default"},
            stored_controls={"context_tier": "default"},
            transport=transport,
        )
        assert rejection is None and accepted == {"effort": "high"}


def test_an_undeclared_tier_value_is_refused_on_an_sdk_runner():
    accepted, rejection = validate_overrides("copilot", {"context_tier": "huge"}, transport="sdk")
    assert accepted == {} and rejection is not None and "huge" in rejection.reason


# --- Through the Hub ------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _copilot_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    exe = tmp_path / "copilot.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr("hub.copilot_probe.resolve_copilot_executable", lambda override: exe)


async def _agent_on(app, auth_headers, add_agent, name: str, transport: str) -> None:
    await add_agent(name)
    created = await app.post(
        f"{BASE}/runners",
        json={"name": f"{name}-r", "cli": "copilot", "transport": transport},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    bound = await app.patch(
        f"{BASE}/agents/{name}", json={"runner_id": created.json()["id"]}, headers=auth_headers
    )
    assert bound.status_code == 200, bound.text


async def _run(app, auth_headers, name: str, **body):
    requests: list = []

    async def _turn(self, req, cb):
        requests.append(req)
        await cb.on_session("sdk-1")
        await cb.on_event(text_event("ok"))
        return TurnOutcome(session_id="sdk-1", status="completed")

    with patch.object(CopilotSdkTransport, "run_turn", _turn):
        response = await app.post(
            f"{BASE}/agent/trigger",
            json={"agent": name, "message": "hi", "session_mode": "new", **body},
            headers=auth_headers,
        )
        if response.status_code == 200:
            await await_background_runs()
    return response, requests


@pytest.mark.asyncio
async def test_a_profile_never_set_runs_on_the_long_window_and_the_settings_say_so(
    app, auth_headers, add_agent
):
    await _agent_on(app, auth_headers, add_agent, "win-1", "sdk")
    response, requests = await _run(app, auth_headers, "win-1")
    assert response.status_code == 200, response.text
    assert context_tier(requests[0]) == "long_context"
    listed = await app.get(f"{BASE}/agents", headers=auth_headers)
    config = next(a for a in listed.json() if a["name"] == "win-1")["config"] or {}
    assert config.get("copilot_context_window") is None  # absent reads as long_context


@pytest.mark.asyncio
async def test_a_profile_set_to_standard_runs_its_turns_on_standard(app, auth_headers, add_agent):
    await _agent_on(app, auth_headers, add_agent, "win-2", "sdk")
    patched = await app.patch(
        f"{BASE}/agents/win-2",
        json={"config": {"copilot_context_window": "default"}},
        headers=auth_headers,
    )
    assert patched.status_code == 200, patched.text
    listed = await app.get(f"{BASE}/agents", headers=auth_headers)
    config = next(a for a in listed.json() if a["name"] == "win-2")["config"]
    assert config["copilot_context_window"] == "default"
    _, requests = await _run(app, auth_headers, "win-2")
    assert context_tier(requests[0]) == "default"


@pytest.mark.asyncio
async def test_a_bad_profile_window_is_refused(app, auth_headers, add_agent):
    await _agent_on(app, auth_headers, add_agent, "win-3", "sdk")
    refused = await app.patch(
        f"{BASE}/agents/win-3",
        json={"config": {"copilot_context_window": "huge"}},
        headers=auth_headers,
    )
    assert refused.status_code == 400
    assert "copilot_context_window" in refused.json()["detail"]


@pytest.mark.asyncio
async def test_a_conversation_chooses_its_window_before_its_first_turn(
    app, auth_headers, add_agent
):
    await _agent_on(app, auth_headers, add_agent, "win-4", "sdk")
    response, requests = await _run(
        app, auth_headers, "win-4", overrides={"context_tier": "default"}
    )
    assert response.status_code == 200, response.text
    assert context_tier(requests[0]) == "default"


@pytest.mark.asyncio
async def test_a_change_after_the_session_exists_applies_from_the_next_turn(
    app, auth_headers, add_agent
):
    # Measured against the real SDK (2.0.5, CLI 1.0.118): a resumed session takes the tier it is
    # resumed with, so the change is accepted rather than refused.
    await _agent_on(app, auth_headers, add_agent, "win-5", "sdk")
    first, _ = await _run(app, auth_headers, "win-5")
    conversation_id = first.json()["conversation_id"]
    second, requests = await _run(
        app,
        auth_headers,
        "win-5",
        conversation_id=conversation_id,
        session_mode="resume",
        session_id="sdk-1",
        overrides={"context_tier": "default"},
    )
    assert second.status_code == 200, second.text
    assert context_tier(requests[0]) == "default"


@pytest.mark.asyncio
async def test_an_acp_runner_is_offered_no_window(app, auth_headers, add_agent):
    await _agent_on(app, auth_headers, add_agent, "win-6", "acp")
    response, _ = await _run(app, auth_headers, "win-6", overrides={"context_tier": "default"})
    assert response.status_code == 400, response.text
    assert "context window" in response.text
