"""OpenCode as a runner CLI (`opencode-is-a-fourth-runner`, task `registry-and-migration`).

FR-1: an OpenCode runner is created and edited through the runner routes, with a model from the
catalog or a Hub-set provider (`provider_config` `{type: "opencode", provider, api_key_var}`), and
is usable as a profile's runner and pool entry. FR-6: flags that would set the model or widen the
posture are refused, naming the flag. FR-13: the project's `opencode_repo_config` setting,
`ignored` by default. With the change's adapter registered, an installed runner is runnable.
"""

from __future__ import annotations

import pytest

from hub.agent_pool import cli_label
from hub.launchability import probe_agent
from hub.runner_flag_rules import posture_flags_problem
from hub.runner_provider import (
    copilot_provider_env,
    is_provider_model,
    one_shot_model,
    stored_provider_config,
)
from hub.traces import PROVIDERS
from hub.workspace_writes import OPENCODE_WRITE_TOOLS, WRITE_TOOLS

BASE = "/api/v1/projects/proj-test"
RUNNERS = f"{BASE}/runners"
FREE = "opencode/big-pickle"
OPENROUTER = {"type": "opencode", "provider": "openrouter", "api_key_var": "OPENROUTER_API_KEY"}


async def _create(app, auth_headers, **body):
    payload = {"name": "OpenCode", "cli": "opencode", **body}
    return await app.post(RUNNERS, json=payload, headers=auth_headers)


def _refusal(response, status: int = 400) -> str:
    assert response.status_code == status, response.text
    return str(response.json()["detail"])


# --------------------------------------------------------------------------- create and edit


@pytest.mark.asyncio
async def test_an_opencode_runner_is_created_on_a_free_model_and_reads_back(app, auth_headers):
    created = await _create(app, auth_headers, model=FREE)
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["cli"], body["model"], body["provider_config"], body["transport"]) == (
        "opencode",
        FREE,
        None,
        None,
    )
    assert body["model_unrecognised"] is False
    listed = (await app.get(RUNNERS, headers=auth_headers)).json()
    assert body["id"] in {r["id"] for r in listed}

    moved = await app.patch(
        f"{RUNNERS}/{body['id']}",
        json={"model": "opencode/tidepool-alpha-free"},
        headers=auth_headers,
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["model"] == "opencode/tidepool-alpha-free"


@pytest.mark.asyncio
async def test_a_model_opencode_does_not_offer_is_refused_naming_what_it_offers(app, auth_headers):
    detail = _refusal(await _create(app, auth_headers, model="claude-opus-5-5"))
    assert "'claude-opus-5-5' is not a model 'opencode' declares" in detail
    assert FREE in detail


@pytest.mark.asyncio
async def test_a_transport_stays_copilots(app, auth_headers):
    assert "Only a Copilot runner" in _refusal(
        await _create(app, auth_headers, model=FREE, transport="sdk"), 422
    )
    runner = (await _create(app, auth_headers, model=FREE)).json()
    patched = await app.patch(
        f"{RUNNERS}/{runner['id']}", json={"transport": "acp"}, headers=auth_headers
    )
    assert "Only a Copilot runner" in _refusal(patched, 422)


@pytest.mark.asyncio
async def test_existing_clis_are_still_accepted_and_an_unknown_one_refused(app, auth_headers):
    for cli in ("claude", "codex", "copilot"):
        created = await app.post(
            RUNNERS, json={"name": f"plain {cli}", "cli": cli}, headers=auth_headers
        )
        assert created.status_code == 201, created.text
    refused = await app.post(RUNNERS, json={"name": "k", "cli": "kimi"}, headers=auth_headers)
    assert refused.status_code == 422


# --------------------------------------------------------------------------- a Hub-set provider


@pytest.mark.asyncio
async def test_a_hub_set_provider_is_stored_with_the_variable_name_and_reads_back(
    app, auth_headers
):
    created = await _create(
        app, auth_headers, model="openrouter/qwen-4-coder", provider_config=OPENROUTER
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["provider_config"] == OPENROUTER
    assert body["model_unrecognised"] is False

    wrong = await app.patch(f"{RUNNERS}/{body['id']}", json={"model": FREE}, headers=auth_headers)
    assert "must be named openrouter/<model>" in _refusal(wrong)
    renamed = await app.patch(
        f"{RUNNERS}/{body['id']}", json={"model": "openrouter/kimi-k3"}, headers=auth_headers
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["provider_config"] == OPENROUTER


@pytest.mark.parametrize(
    "provider_config, expected",
    [
        ({**OPENROUTER, "base_url": "https://x"}, "unknown field 'base_url'"),
        ({"type": "anthropic", "api_key_var": "K"}, "provider must be a string"),
        ({**OPENROUTER, "type": "anthropic"}, "type must be 'opencode'"),
        ({**OPENROUTER, "provider": "Open Router"}, "OpenCode's provider ids"),
        ({**OPENROUTER, "api_key_var": "sk-or-v1-abc"}, "the name of an environment variable"),
        ({**OPENROUTER, "api_key_var": "AW_HUB_KEY"}, "the Hub's own credentials"),
        ({"type": "opencode", "provider": "openrouter"}, "api_key_var must be a string"),
    ],
)
@pytest.mark.asyncio
async def test_a_bad_provider_config_is_refused_without_repeating_the_value(
    app, auth_headers, provider_config, expected
):
    response = await _create(
        app, auth_headers, model="openrouter/qwen-4-coder", provider_config=provider_config
    )
    detail = _refusal(response)
    assert expected in detail
    assert "sk-or-v1-abc" not in response.text


@pytest.mark.asyncio
async def test_an_opencode_provider_is_refused_on_a_copilot_runner_and_the_reverse(
    app, auth_headers
):
    copilot = await app.post(
        RUNNERS,
        json={
            "name": "c",
            "cli": "copilot",
            "model": "claude-haiku-4-5-20251001",
            "provider_config": OPENROUTER,
        },
        headers=auth_headers,
    )
    assert "provider_config" in _refusal(copilot)
    opencode = await _create(
        app,
        auth_headers,
        model="claude-haiku-4-5-20251001",
        provider_config={"type": "anthropic", "api_key_var": "MY_ANTHROPIC_KEY"},
    )
    assert "provider must be a string" in _refusal(opencode)


def test_provider_readers_tell_the_two_shapes_apart():
    assert stored_provider_config(OPENROUTER) == OPENROUTER
    assert is_provider_model("openrouter/qwen-4-coder", OPENROUTER)
    assert not is_provider_model("openrouter/", OPENROUTER)
    assert not is_provider_model("claude-haiku-4-5-20251001", OPENROUTER)
    # A Copilot spawn never gets an OpenCode provider's variables.
    assert copilot_provider_env({"PATH": "p"}, OPENROUTER, "openrouter/x") == {"PATH": "p"}

    class _Row:
        provider_config = OPENROUTER
        model = "openrouter/qwen-4-coder"

    assert one_shot_model(_Row(), "claude-opus-5-5") == "openrouter/qwen-4-coder"
    assert one_shot_model(_Row(), "openrouter/kimi-k3") == "openrouter/kimi-k3"


# --------------------------------------------------------------------------- flags (FR-6)


@pytest.mark.parametrize(
    "flags, named",
    [
        (["--model", "opencode/iceman-free"], "--model"),
        (["--model=opencode/iceman-free"], "--model"),
        (["-m", "opencode/iceman-free"], "-m"),
        (["--auto"], "--auto"),
        (["--server", "http://127.0.0.1:28894"], "--server"),
        (["--agent", "build"], "--agent"),
        (["--worktree"], "--worktree"),
        (["-w=other"], "-w"),
    ],
)
@pytest.mark.asyncio
async def test_flags_that_set_the_model_or_widen_the_posture_are_refused_naming_the_flag(
    app, auth_headers, flags, named
):
    detail = _refusal(await _create(app, auth_headers, model=FREE, flags=flags))
    assert f"cannot include {named}:" in detail
    runner = (await _create(app, auth_headers, model=FREE, flags=["--log-level", "warn"])).json()
    patched = await app.patch(
        f"{RUNNERS}/{runner['id']}", json={"flags": flags}, headers=auth_headers
    )
    assert f"cannot include {named}:" in _refusal(patched)


def test_harmless_flags_stand_and_other_clis_rules_are_unchanged():
    assert posture_flags_problem("opencode", ["--log-level", "warn", "--print-logs"]) is None
    # `-m` and `--auto` mean nothing to Claude, and are not refused there.
    assert posture_flags_problem("claude", ["--auto"]) is None
    assert posture_flags_problem("copilot", ["--agent", "x"]) is None


# --------------------------------------------------------------------------- usable everywhere


@pytest.mark.asyncio
async def test_an_opencode_runner_is_a_profiles_runner_and_pool_entry(app, auth_headers, add_agent):
    await add_agent("builder")
    runner = (await _create(app, auth_headers, model=FREE)).json()
    bound = await app.patch(
        f"{BASE}/agents/builder", json={"runner_id": runner["id"]}, headers=auth_headers
    )
    assert bound.status_code == 200, bound.text

    pooled = await app.patch(
        f"{BASE}/agents/builder",
        json={
            "pool": [
                {"runner_id": runner["id"], "default": True},
                {"provider": "opencode", "model": "opencode/tidepool-alpha-free", "effort": "max"},
            ]
        },
        headers=auth_headers,
    )
    assert pooled.status_code == 200, pooled.text
    entries = [(e["cli"], e["model"], e["effort"], e["default"]) for e in pooled.json()["pool"]]
    assert entries == [
        ("opencode", FREE, None, True),
        ("opencode", "opencode/tidepool-alpha-free", "max", False),
    ]

    # Big Pickle offers no effort level of its own, only `default`.
    refused = await app.patch(
        f"{BASE}/agents/builder",
        json={"pool": [{"runner_id": runner["id"], "effort": "high", "default": True}]},
        headers=auth_headers,
    )
    assert refused.status_code == 400, refused.text
    assert "'high'" in refused.text and "default" in refused.text


@pytest.mark.asyncio
async def test_with_its_adapter_registered_an_opencode_runner_is_runnable(
    app, auth_headers, monkeypatch
):
    import hub.opencode_home as opencode_home

    # Installed at a version the Hub drives, on a free model, and `OpenCodeAdapter` registered
    # (`acp-transport`): nothing stands between the runner and a turn.
    monkeypatch.setattr(
        opencode_home, "install_verdict", lambda: {"state": "ready", "version": "2.4.4"}
    )
    runner = (await _create(app, auth_headers, model=FREE)).json()
    verdicts = (await app.get(f"{RUNNERS}/launchability", headers=auth_headers)).json()
    verdict = verdicts["runners"][runner["id"]]
    assert (verdict["runner"], verdict["runnable"]) == ("opencode", True), verdict
    # A stored widening flag still makes it not runnable, naming the flag.
    flagged = probe_agent("x", {"runner": "opencode", "flags": ["--auto"]})
    assert "--auto" in flagged["reason"]


def test_the_per_harness_maps_name_opencode():
    assert cli_label("opencode") == "OpenCode"
    assert PROVIDERS["opencode"] == "opencode"
    assert OPENCODE_WRITE_TOOLS <= WRITE_TOOLS


# --------------------------------------------------------------------------- project setting (FR-13)


@pytest.mark.asyncio
async def test_the_repo_config_setting_defaults_to_ignored_and_takes_only_its_two_values(
    app, auth_headers
):
    settings = f"{BASE}/settings"
    read = await app.get(settings, headers=auth_headers)
    assert read.status_code == 200, read.text
    assert read.json()["opencode_repo_config"] == "ignored"

    saved = await app.put(settings, json={"opencode_repo_config": "honoured"}, headers=auth_headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["opencode_repo_config"] == "honoured"
    assert (await app.get(settings, headers=auth_headers)).json()[
        "opencode_repo_config"
    ] == "honoured"

    refused = await app.put(settings, json={"opencode_repo_config": "always"}, headers=auth_headers)
    assert refused.status_code == 422, refused.text
    assert (await app.get(settings, headers=auth_headers)).json()[
        "opencode_repo_config"
    ] == "honoured"
