"""OpenCode's models in the catalog (`opencode-is-a-fourth-runner`, FR-1, Contract).

Ids are `<provider>/<model>`, each model's `detail` says where it comes from, and each offers its
own effort levels from OpenCode's. They are read from OpenCode's own cache of the models.dev
catalogue; the literal is the fallback. The cache entries below have the shape of the real
`~/.cache/opencode/models.json` (OpenCode v2.4.4, 2026-12-03).
"""

from __future__ import annotations

import json

import pytest

import hub.model_catalog as model_catalog
from hub.agent_pool import offered_efforts
from hub.model_catalog import (
    CATALOG,
    OPENCODE_EFFORTS,
    OpenCodeSource,
    catalog_source,
    get_provider,
    model_efforts,
    validate_overrides,
)


def _entry(model_id, name, *, cost=0, status=None, efforts=None, context=200_000):
    entry = {
        "id": model_id,
        "name": name,
        "limit": {"context": context, "output": 32_000},
        "cost": {"input": cost, "output": cost, "cache_read": 0},
        "reasoning_options": [] if efforts is None else [{"type": "effort", "values": efforts}],
    }
    if status:
        entry["status"] = status
    return entry


def _cache() -> dict:
    return {
        "opencode": {
            "id": "opencode",
            "name": "OpenCode",
            "env": ["OPENCODE_API_KEY"],
            "models": {
                "big-pickle": _entry("big-pickle", "Big Pickle"),
                "hy4-flash-free": _entry(
                    "hy4-flash-free", "Hy4 flash Free", efforts=["none", "high"], context=1_048_576
                ),
                "glm-5-free": _entry("glm-5-free", "GLM 5 Free", status="deprecated"),
                "mistral-large-4": _entry("mistral-large-4", "Mistral Large 4", cost=0.68),
            },
        },
        "anthropic": {
            "id": "anthropic",
            "name": "Anthropic",
            "env": ["ANTHROPIC_API_KEY"],
            "models": {
                "claude-sonnet-5-5": _entry(
                    "claude-sonnet-5-5", "Claude Sonnet 5.5", cost=3, efforts=["low", "high"]
                ),
            },
        },
    }


@pytest.fixture
def opencode_cache(tmp_path, monkeypatch):
    path = tmp_path / "models.json"
    path.write_text(json.dumps(_cache()), encoding="utf-8")
    monkeypatch.setattr(model_catalog, "_opencode_cache_path", lambda: path)
    monkeypatch.setattr(model_catalog, "_opencode_cache_memo", None)
    return path


def _models(provider="opencode"):
    return {m.id: m for m in get_provider(provider).models}


def test_the_fallback_offers_opencodes_free_models_as_provider_slash_model():
    # No cache (conftest points the path at a missing file): the literal probed list.
    models = _models()
    assert models == {m.id: m for m in CATALOG["opencode"].models}
    assert len(models) == 10
    assert all(model_id.startswith("opencode/") for model_id in models)
    assert {m.detail for m in models.values()} == {"OpenCode's free models"}
    assert [m.id for m in models.values() if m.default] == ["opencode/big-pickle"]
    assert catalog_source("opencode").kind == "built_in"


def test_the_cache_offers_the_free_models_not_deprecated_with_their_own_efforts(opencode_cache):
    models = _models()
    assert sorted(models) == ["opencode/big-pickle", "opencode/hy4-flash-free"]
    hy4 = models["opencode/hy4-flash-free"]
    assert (hy4.label, hy4.context_window, hy4.detail) == (
        "Hy4 flash Free",
        1_048_576,
        "OpenCode's free models",
    )
    # `none` is not one of OpenCode's contract levels; `default` always is.
    assert hy4.efforts == ("high", "default")
    assert models["opencode/big-pickle"].efforts == ("default",)
    assert models["opencode/big-pickle"].default is True
    assert catalog_source("opencode").kind == "cli_cache"


def test_a_signed_in_source_offers_its_paid_models_with_its_detail(opencode_cache, monkeypatch):
    monkeypatch.setattr(
        model_catalog,
        "opencode_sources",
        lambda hub_set=(): (
            OpenCodeSource("opencode", "OpenCode's free models", free_only=True),
            OpenCodeSource("anthropic", "Anthropic · signed in with OpenCode"),
        ),
    )
    sonnet = _models()["anthropic/claude-sonnet-5-5"]
    assert sonnet.detail == "Anthropic · signed in with OpenCode"
    assert sonnet.efforts == ("low", "high", "default")


def test_a_corrupt_cache_falls_back_to_the_literal(opencode_cache):
    opencode_cache.write_text("{not json", encoding="utf-8")
    assert _models() == {m.id: m for m in CATALOG["opencode"].models}
    assert "unreadable" in catalog_source("opencode").reason


def test_effort_is_held_to_the_chosen_models_own_levels(opencode_cache):
    assert [v.id for v in CATALOG["opencode"].control("effort").values] == list(OPENCODE_EFFORTS)
    assert model_efforts("opencode", "opencode/hy4-flash-free") == ["high", "default"]
    assert offered_efforts("opencode", "opencode/hy4-flash-free") == ["high", "default"]
    accepted, rejection = validate_overrides(
        "opencode", {"model": "opencode/hy4-flash-free", "effort": "high"}
    )
    assert rejection is None and accepted["effort"] == "high"
    _, rejection = validate_overrides(
        "opencode", {"effort": "low"}, stored_model="opencode/hy4-flash-free"
    )
    assert rejection is not None and "offers: high, default" in rejection.reason


def test_other_providers_efforts_are_their_controls_as_before():
    for cli in ("claude", "codex", "copilot"):
        control = CATALOG[cli].control("effort")
        assert model_efforts(cli, CATALOG[cli].models[0].id) == [v.id for v in control.values]
        assert all(m.detail is None and m.efforts is None for m in CATALOG[cli].models)


@pytest.mark.asyncio
async def test_the_catalog_route_serves_detail_and_efforts(app, auth_headers, opencode_cache):
    body = (await app.get("/api/v1/model-catalog", headers=auth_headers)).json()
    providers = {p["provider"]: p for p in body["providers"]}
    assert list(providers) == ["claude", "codex", "copilot", "opencode"]
    hy4 = next(m for m in providers["opencode"]["models"] if m["id"] == "opencode/hy4-flash-free")
    assert hy4["detail"] == "OpenCode's free models"
    assert hy4["efforts"] == ["high", "default"]
    assert providers["opencode"]["source"]["kind"] == "cli_cache"
    for cli in ("claude", "codex", "copilot"):
        assert all(m["detail"] is None and m["efforts"] is None for m in providers[cli]["models"])
