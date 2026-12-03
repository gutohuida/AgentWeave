"""A Codex or Copilot turn is priced once, when it is recorded; a Claude turn records how it was
billed (`spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate`, FR-3/4/5/6/14, D1-D3).

Every end of every agent turn -- Codex app-server and exec, Copilot over ACP and through its SDK,
Claude's stream -- records its accounting through `usage_accounting.record_turn_usage`, and every
worker call through `worker.record_invocation`, so those two are the seams. The Claude cases drive
real stream-json lines through the trigger, in the order the CLI emits them (`system/init`, then a
`rate_limit_event`, `result` last); the subscription transcript's shape is the live Haiku turn
observed 2026-12-02 (apiKeySource "none", isUsingOverage false). The API-key and overage shapes are
from Claude Code's documentation, not an observed run.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from sqlalchemy import select

from hub import pricing
from hub.db.engine import async_session_factory
from hub.db.models import Project, Run, TurnUsage, WorkerInvocation
from hub.runner_adapters.one_shot import WorkerUsage
from hub.runner_events import AccountingSample
from hub.usage_accounting import record_turn_usage
from hub.worker import WorkerResult, record_invocation
from tests.test_agent_trigger import _await_background_run, _fake_pty

PROJECT = "proj-priced"
TEST_MODEL = "gpt-test-priced"


async def _record(run_id: str, runner: str, sample: AccountingSample) -> TurnUsage:
    async with async_session_factory() as db:
        if await db.get(Project, PROJECT) is None:
            db.add(Project(id=PROJECT, name="Priced"))
            await db.flush()
        db.add(Run(id=run_id, project_id=PROJECT, agent="Dev"))
        await db.flush()
        row = await record_turn_usage(
            db, run_id=run_id, project_id=PROJECT, agent="Dev", runner=runner, sample=sample
        )
        await db.commit()
        await db.refresh(row)
        return row


async def _reread(run_id: str) -> TurnUsage:
    async with async_session_factory() as db:
        return (await db.execute(select(TurnUsage).where(TurnUsage.run_id == run_id))).scalar_one()


def _codex(model: str = TEST_MODEL, **tokens) -> AccountingSample:
    values = {
        "input_tokens": 1_500_000,
        "cache_read_tokens": 1_200_000,
        "output_tokens": 300_000,
        "reasoning_tokens": 100_000,
        "total_tokens": 1_800_000,
    }
    values.update(tokens)
    return AccountingSample(source="codex_appserver", model=model, **values)


@pytest.fixture
def test_price(monkeypatch):
    """A table entry with distinct prices per category, so a mispriced category shows."""
    monkeypatch.setitem(pricing.CODEX_PRICES, TEST_MODEL, pricing.CodexPrice(2.0, 0.5, 10.0))
    return pricing.CODEX_PRICES[TEST_MODEL]


# -- Copilot (FR-3) ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_copilot_turn_and_worker_call_are_priced_at_a_cent_per_credit(app) -> None:
    """criterion copilot-rate: 3,400,000,000 nano-AIU is $0.034; 1,000,000,000 is $0.01."""
    turn = await _record(
        "run-copilot-rate",
        "copilot",
        AccountingSample(source="copilot_calls", ai_nano_aiu=3_400_000_000, premium_requests=1.0),
    )
    assert turn.estimated_usd_micros == 34_000
    assert turn.price_ref == "copilot-credit:0.01"
    # The reported column keeps meaning what the harness reported (D1): Copilot reports none.
    assert turn.api_equivalent_usd_micros is None
    assert turn.billing is None

    async with async_session_factory() as db:
        db.add(Project(id="proj-test-worker", name="Worker"))
        await db.commit()
    invocation_id = await record_invocation(
        project_id="proj-test-worker",
        kind="title",
        prompt_version="t1",
        runner_id=None,
        cli="copilot",
        model=None,
        conversation_id=None,
        result=WorkerResult(
            "ok", answer_text="Title", usage=WorkerUsage(ai_nano_aiu=1_000_000_000), exit_code=0
        ),
    )
    async with async_session_factory() as db:
        call = await db.get(WorkerInvocation, invocation_id)
    assert call.estimated_usd_micros == 10_000
    assert call.price_ref == "copilot-credit:0.01"


# -- Codex (FR-4, FR-5) -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_turn_is_priced_by_category_without_counting_reasoning_twice(
    app, test_price
) -> None:
    """criterion codex-category-price: 300,000 fresh x input + 1,200,000 cached x cached input +
    300,000 output x output; the 100,000 reasoning tokens are already inside output."""
    row = await _record("run-codex-price", "codex", _codex())
    expected = round(
        300_000 * test_price.input_per_mtok_usd
        + 1_200_000 * test_price.cached_input_per_mtok_usd
        + 300_000 * test_price.output_per_mtok_usd
    )
    assert expected == 600_000 + 600_000 + 3_000_000
    assert row.estimated_usd_micros == expected
    assert row.price_ref == f"{pricing.PRICE_TABLE_VERSION}:{TEST_MODEL}"
    assert row.api_equivalent_usd_micros is None
    assert row.total_tokens == 1_800_000


@pytest.mark.asyncio
async def test_codex_worker_call_is_priced_by_the_same_table(app, test_price) -> None:
    async with async_session_factory() as db:
        db.add(Project(id="proj-codex-worker", name="Worker"))
        await db.commit()
    invocation_id = await record_invocation(
        project_id="proj-codex-worker",
        kind="probe",
        prompt_version="p1",
        runner_id=None,
        cli="codex",
        model=TEST_MODEL,
        conversation_id=None,
        result=WorkerResult(
            "ok",
            answer_text="ok",
            usage=WorkerUsage(input_tokens=1_000, cache_read_tokens=400, output_tokens=100),
            exit_code=0,
        ),
    )
    async with async_session_factory() as db:
        call = await db.get(WorkerInvocation, invocation_id)
    assert call.estimated_usd_micros == round(600 * 2.0 + 400 * 0.5 + 100 * 10.0)


@pytest.mark.asyncio
async def test_codex_turn_whose_model_is_not_in_the_table_stores_tokens_and_no_estimate(
    app,
) -> None:
    """criterion codex-model-missing, recording half: tokens kept, no estimate, no price."""
    row = await _record("run-codex-missing", "codex", _codex(model="gpt-not-in-the-table"))
    assert row.status == "measured"
    assert row.total_tokens == 1_800_000
    assert row.estimated_usd_micros is None
    assert row.price_ref is None


@pytest.mark.asyncio
async def test_codex_turn_reporting_only_a_total_is_not_priced(app, test_price) -> None:
    """criterion codex-breakdown-missing: no input/output breakdown, never guessed at."""
    sample = AccountingSample(source="codex_token_count", model=TEST_MODEL, total_tokens=50_000)
    row = await _record("run-codex-total-only", "codex", sample)
    assert row.total_tokens == 50_000
    assert row.estimated_usd_micros is None
    assert row.price_ref is None


# -- Priced once (FR-6) -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_price_change_keeps_old_turns_and_prices_new_ones(app, monkeypatch) -> None:
    """criterion price-change-keeps-old: the table swapped between two recordings."""
    monkeypatch.setitem(pricing.CODEX_PRICES, TEST_MODEL, pricing.CodexPrice(2.0, 0.5, 10.0))
    monkeypatch.setattr(pricing, "PRICE_TABLE_VERSION", "2026-12-02")
    first = await _record("run-before-change", "codex", _codex())
    assert first.estimated_usd_micros == 4_200_000

    monkeypatch.setitem(pricing.CODEX_PRICES, TEST_MODEL, pricing.CodexPrice(4.0, 0.5, 10.0))
    monkeypatch.setattr(pricing, "PRICE_TABLE_VERSION", "2027-01-15")
    second = await _record("run-after-change", "codex", _codex())

    reread = await _reread("run-before-change")
    assert reread.estimated_usd_micros == 4_200_000
    assert reread.price_ref == f"2026-12-02:{TEST_MODEL}"
    assert second.estimated_usd_micros == 4_200_000 + 300_000 * 2
    assert second.price_ref == f"2027-01-15:{TEST_MODEL}"


@pytest.mark.asyncio
async def test_a_retried_record_does_not_reprice_the_turn(app, monkeypatch) -> None:
    """`record_turn_usage` returns the existing row on retry; a new price never reaches it."""
    monkeypatch.setitem(pricing.CODEX_PRICES, TEST_MODEL, pricing.CodexPrice(2.0, 0.5, 10.0))
    first = await _record("run-retried", "codex", _codex())
    monkeypatch.setitem(pricing.CODEX_PRICES, TEST_MODEL, pricing.CodexPrice(9.0, 9.0, 90.0))
    async with async_session_factory() as db:
        again = await record_turn_usage(
            db,
            run_id="run-retried",
            project_id=PROJECT,
            agent="Dev",
            runner="codex",
            sample=_codex(),
        )
    assert again.estimated_usd_micros == first.estimated_usd_micros == 4_200_000


def test_every_codex_model_the_catalog_offers_has_a_price() -> None:
    """D2: the table is filled for the Codex models in `model_catalog.py`'s fallback list."""
    from hub.model_catalog import CATALOG

    codex = CATALOG["codex"]
    missing = [m.id for m in codex.models if m.id not in pricing.CODEX_PRICES]
    assert missing == []


# -- Claude billing (FR-14, D3) ---------------------------------------------------------------

SESSION = "b1c2d3e4-0000-4000-8000-000000000014"


def _init(api_key_source):
    line = {
        "type": "system",
        "subtype": "init",
        "session_id": SESSION,
        "claude_code_version": "2.1.320",
        "tools": [],
        "mcp_servers": [],
    }
    if api_key_source is not None:
        line["apiKeySource"] = api_key_source
    return json.dumps(line)


def _rate_limit(using_overage: bool):
    return json.dumps(
        {
            "type": "rate_limit_event",
            "session_id": SESSION,
            "rate_limit_info": {
                "status": "allowed",
                "resetsAt": 1796250000,
                "rateLimitType": "five_hour",
                "overageStatus": "rejected",
                "isUsingOverage": using_overage,
                "unifiedWindows": {
                    "five_hour": {"utilization": 0.03, "resetsAt": 1796250000},
                    "seven_day": {"utilization": 0.47, "resetsAt": 1796565600},
                },
            },
        }
    )


_RESULT = json.dumps(
    {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "session_id": SESSION,
        "num_turns": 1,
        "total_cost_usd": 1.20,
        "usage": {
            "input_tokens": 3,
            "cache_creation_input_tokens": 1000,
            "cache_read_input_tokens": 2000,
            "output_tokens": 40,
        },
    }
)


async def _claude_turn(app, auth_headers, bind_runner, agent, lines) -> TurnUsage:
    sync = await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={"data": {"agents": {agent: {"runner": "claude"}}}},
        headers=auth_headers,
    )
    assert sync.status_code == 200
    await bind_runner(agent, cli="claude")
    fake_spawn = _fake_pty([line + "\n" for line in lines])
    with patch("hub.api.v1.agent_trigger.PtySession.spawn", fake_spawn):  # noqa: SIM117
        with patch("hub.runner_adapters.base.shutil.which", return_value="/usr/bin/claude"):
            resp = await app.post(
                "/api/v1/projects/proj-test/agent/trigger",
                json={"agent": agent, "message": "hi"},
                headers=auth_headers,
            )
            assert resp.status_code == 200, resp.text
            run_id = resp.json()["run_id"]
            await _await_background_run()
    return await _reread(run_id)


@pytest.mark.asyncio
async def test_a_subscription_turn_records_subscription_billing(
    app, auth_headers, bind_runner
) -> None:
    """criterion claude-subscription-approx, recording half."""
    usage = await _claude_turn(
        app, auth_headers, bind_runner, "sub-claude", [_init("none"), _rate_limit(False), _RESULT]
    )
    assert usage.billing == "subscription"
    assert usage.api_equivalent_usd_micros == 1_200_000
    assert usage.estimated_usd_micros is None


@pytest.mark.asyncio
async def test_an_api_key_turn_records_api_key_billing(app, auth_headers, bind_runner) -> None:
    """criterion claude-api-key-bill, recording half: no rate_limit_event at all."""
    usage = await _claude_turn(
        app, auth_headers, bind_runner, "key-claude", [_init("ANTHROPIC_API_KEY"), _RESULT]
    )
    assert usage.billing == "api_key"
    assert usage.api_equivalent_usd_micros == 1_200_000


@pytest.mark.asyncio
async def test_an_overage_turn_records_overage_billing(app, auth_headers, bind_runner) -> None:
    """criterion claude-overage-bill, recording half."""
    usage = await _claude_turn(
        app, auth_headers, bind_runner, "over-claude", [_init("none"), _rate_limit(True), _RESULT]
    )
    assert usage.billing == "overage"


@pytest.mark.asyncio
async def test_a_turn_with_no_init_records_no_billing(app, auth_headers, bind_runner) -> None:
    """criterion claude-unknown-approx, recording half: a cost but no init, so how it was billed
    cannot be told and nothing is guessed (shown approximate by the display)."""
    usage = await _claude_turn(app, auth_headers, bind_runner, "early-claude", [_RESULT])
    assert usage.api_equivalent_usd_micros == 1_200_000
    assert usage.billing is None


def test_claude_billing_rule() -> None:
    """D3 in full, including the runner this cannot be read from a stream for."""
    over = {"isUsingOverage": True}
    under = {"isUsingOverage": False}
    assert pricing.claude_billing("claude", "ANTHROPIC_API_KEY", None) == "api_key"
    assert pricing.claude_billing("claude", "none", under) == "subscription"
    assert pricing.claude_billing("claude", "none", over) == "overage"
    assert pricing.claude_billing("claude", None, over) == "overage"
    assert pricing.claude_billing("claude", None, under) is None
    assert pricing.claude_billing("claude", None, None) is None
    assert pricing.claude_billing("claude_proxy", None, None) == "api_key"
    assert pricing.claude_billing("codex", "none", over) is None
