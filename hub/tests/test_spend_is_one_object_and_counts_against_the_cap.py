"""`spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate`, task spend-on-routes.

Every route that serves a spend figure carries one `spend` object (D4, the Contract), and a build's
dollar cap counts the estimates of its Copilot and Codex turns (FR-10, D6). The rows are written as
`usage_accounting.record_turn_usage` writes them (estimate and billing fixed at record time), and
read back through the routes the app reads.
"""

import pytest

from hub import builds
from hub.db.engine import async_session_factory
from hub.db.models import Build, Run, TurnUsage
from hub.spend import Spend, of_usages

from .test_a_build_has_a_driver_a_level_and_its_people import (
    BASE,
    TASKS,
    P,
    _approved,
    _build,
    _document,
    _roster_rows,
    _tasks_by_key,
    author_headers,  # noqa: F401, F811 -- a fixture, used by name
)

CLAUDE_380 = {
    "runner": "claude",
    "api_equivalent_usd_micros": 3_800_000,
    "billing": "subscription",
    "total_tokens": 900,
}
COPILOT_340 = {
    "runner": "copilot",
    "ai_nano_aiu": 340_000_000_000,
    "premium_requests": 12.0,
    "estimated_usd_micros": 3_400_000,
    "price_ref": "copilot-credit:0.01",
    "total_tokens": 5_000,
}
CODEX_18M = {
    "runner": "codex",
    "model": "gpt-6.2-sol",
    "input_tokens": 1_500_000,
    "cache_read_tokens": 1_200_000,
    "output_tokens": 300_000,
    "reasoning_tokens": 100_000,
    "total_tokens": 1_800_000,
    "estimated_usd_micros": 2_050_000,
    "price_ref": "2026-12-02:gpt-6.2-sol",
}


def _turn(n: int, **fields) -> TurnUsage:
    return TurnUsage(
        id=f"usage-{n}",
        run_id=f"run-{n}",
        project_id=P,
        agent="dev",
        status="measured",
        **fields,
    )


async def _a_build(app, auth_headers, author_headers, **settings):  # noqa: F811
    await _roster_rows("dev")
    await _approved(app, auth_headers, author_headers, _document())
    built = await _build(app, auth_headers, driver="hand", level="fast", **settings)
    return built.json()["build_outcome"]["build"]["id"], (await _tasks_by_key())["t1"]


async def _turns_on(task_id: str, *rows) -> None:
    async with async_session_factory() as db:
        for n, fields in enumerate(rows):
            db.add(
                Run(id=f"run-{n}", project_id=P, agent="dev", task_id=task_id, status="completed")
            )
            await db.flush()
            db.add(_turn(n, **fields))
        await db.commit()


# --- the spend object --------------------------------------------------------------------------


def test_a_codex_turn_leads_with_all_its_tokens_cached_input_included():
    """codex-native-tokens: 1.5M input (1.2M cached) + 0.3M output reads 1.8M tokens, and its
    distribution is fresh 0.3M, cached 1.2M, output 0.3M (reasoning 0.1M inside it)."""
    spend = of_usages([_turn(0, **CODEX_18M)])

    (part,) = spend["parts"]
    assert part["runner"] == "codex"
    assert part["tokens"] == {
        "total": 1_800_000,
        "input": 300_000,
        "cached_input": 1_200_000,
        "output": 300_000,
        "reasoning": 100_000,
    }
    assert part["ai_nano_aiu"] is None
    assert part["usd_micros"] == 2_050_000 and part["approximate"] is True
    assert spend["unpriced_turns"] == 0


def test_a_claude_only_figure_is_dollars_with_no_credits_or_tokens_part():
    """claude-native-dollars: only a Claude part, in dollars; billed on a key, so not approximate."""
    spend = of_usages(
        [_turn(0, runner="claude", api_equivalent_usd_micros=1_200_000, billing="api_key")]
    )

    assert spend == {
        "usd_micros": 1_200_000,
        "approximate": False,
        "unpriced_turns": 0,
        "parts": [
            {
                "runner": "claude",
                "usd_micros": 1_200_000,
                "approximate": False,
                "ai_nano_aiu": None,
                "tokens": None,
                "unpriced_turns": 0,
            }
        ],
    }


@pytest.mark.parametrize(
    "billing, approximate",
    [("subscription", True), (None, True), ("overage", False), ("api_key", False)],
)
def test_a_claude_figure_is_a_bill_only_on_a_key_or_paid_overage(billing, approximate):
    spend = of_usages(
        [_turn(0, runner="claude", api_equivalent_usd_micros=1_200_000, billing=billing)]
    )
    assert spend["approximate"] is approximate
    assert spend["parts"][0]["approximate"] is approximate


def test_an_unpriceable_codex_turn_shows_its_tokens_and_counts_unpriced():
    """codex-model-missing / codex-breakdown-missing at the total: no estimate, its tokens, and
    one unpriced turn; the priced one beside it still leads the dollars."""
    unknown_model = {**CODEX_18M, "model": "gpt-unlisted", "estimated_usd_micros": None}
    only_total = {"runner": "codex", "model": "gpt-6.2-sol", "total_tokens": 4_000}

    spend = of_usages([_turn(0, **CODEX_18M), _turn(1, **unknown_model), _turn(2, **only_total)])

    assert spend["usd_micros"] == 2_050_000
    assert spend["unpriced_turns"] == 2
    (part,) = spend["parts"]
    assert part["unpriced_turns"] == 2
    assert part["tokens"]["total"] == 1_800_000 * 2 + 4_000


def test_nothing_recorded_is_no_amount_and_no_part():
    assert Spend().view() == {
        "usd_micros": None,
        "approximate": False,
        "unpriced_turns": 0,
        "parts": [],
    }


def test_the_flattened_figures_read_back_the_same_object():
    tally = Spend()
    for n, fields in enumerate((CLAUDE_380, COPILOT_340, CODEX_18M)):
        tally.add_usage(_turn(n, **fields))
    assert Spend.from_flat(tally.flat()).view() == tally.view()


# --- the routes --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_mixed_build_reads_one_approximate_total_with_each_harness_part(
    app, auth_headers, author_headers  # noqa: F811
):
    """mixed-hover-parts (server half): Claude $3.80 + Copilot 340 credits (≈ $3.40) + Codex 1.8M
    tokens (≈ $2.05) is ≈ $9.25 on the build read, the build list, the build's own view and the
    task story, each with the three native parts."""
    build_id, t1 = await _a_build(app, auth_headers, author_headers)
    await _turns_on(t1.id, CLAUDE_380, COPILOT_340, CODEX_18M)

    read = (await app.get(f"{BASE}/builds/{build_id}/tasks", headers=auth_headers)).json()
    rows = (await app.get(f"{BASE}/builds", headers=auth_headers)).json()["builds"]
    (row,) = [r for r in rows if r["id"] == build_id]
    story = (await app.get(f"{TASKS}/{t1.id}/story", headers=auth_headers)).json()

    for spend in (read["build"]["spend"], row["spend"], story["summary"]["spend"]):
        assert spend["usd_micros"] == 9_250_000
        assert spend["approximate"] is True
        assert spend["unpriced_turns"] == 0
        claude, copilot, codex = spend["parts"]
        assert (claude["runner"], claude["usd_micros"]) == ("claude", 3_800_000)
        assert (copilot["runner"], copilot["ai_nano_aiu"]) == ("copilot", 340_000_000_000)
        assert (codex["runner"], codex["tokens"]["total"]) == ("codex", 1_800_000)
    (task,) = [t for t in read["tasks"] if t["id"] == t1.id]
    assert task["spend"]["usd_micros"] == 9_250_000
    assert {r["spend"]["parts"][0]["runner"] for r in task["runs"]} == {
        "claude",
        "copilot",
        "codex",
    }
    # The existing fields stay (D4): the reported Claude dollars, now with the estimates beside.
    assert row["spent_usd"] == 9.25


@pytest.mark.asyncio
async def test_a_build_total_with_an_unlisted_codex_model_says_one_unpriced_turn(
    app, auth_headers, author_headers  # noqa: F811
):
    """codex-model-missing (totals): the build total is partial, with 1 unpriced turn."""
    build_id, t1 = await _a_build(app, auth_headers, author_headers)
    await _turns_on(
        t1.id, CODEX_18M, {**CODEX_18M, "model": "gpt-unlisted", "estimated_usd_micros": None}
    )

    read = (await app.get(f"{BASE}/builds/{build_id}/tasks", headers=auth_headers)).json()
    rows = (await app.get(f"{BASE}/builds", headers=auth_headers)).json()["builds"]
    (row,) = [r for r in rows if r["id"] == build_id]

    for spend in (read["build"]["spend"], row["spend"]):
        assert spend["unpriced_turns"] == 1
        assert spend["usd_micros"] == 2_050_000
        assert spend["parts"][0]["tokens"]["total"] == 3_600_000
    assert row["unpriced_turns"] == 1


@pytest.mark.asyncio
async def test_a_codex_build_past_its_cap_on_estimates_is_stopped_naming_the_estimate(
    app, auth_headers, author_headers  # noqa: F811
):
    """cap-stops-codex-build: a $1 cap and Codex estimates summing to $1.10 refuse the next
    hand-out, and the stop reason says how much of the spend is estimated (D6)."""
    build_id, t1 = await _a_build(app, auth_headers, author_headers)
    await _turns_on(
        t1.id,
        {**CODEX_18M, "estimated_usd_micros": 600_000},
        {**CODEX_18M, "estimated_usd_micros": 500_000},
        {"runner": "codex", "model": "gpt-unlisted", "total_tokens": 10},
    )
    async with async_session_factory() as db:
        build = await db.get(Build, build_id)
        build.budget_cap_usd_micros = 1_000_000
        await db.commit()

        verdict = await builds.may_hand_out(db, build)

    assert verdict.allowed is False
    assert verdict.stop_reason == (
        "the build has spent ≈$1.10 (≈$1.10 of it estimated) of its $1.00 cap; "
        "raise the cap to resume (1 unpriced turns counted as $0)"
    )


@pytest.mark.asyncio
async def test_a_build_under_its_cap_on_estimates_still_hands_out(
    app, auth_headers, author_headers  # noqa: F811
):
    build_id, t1 = await _a_build(app, auth_headers, author_headers)
    await _turns_on(t1.id, {**CODEX_18M, "estimated_usd_micros": 900_000})
    async with async_session_factory() as db:
        build = await db.get(Build, build_id)
        build.budget_cap_usd_micros = 1_000_000
        await db.commit()

        assert (await builds.may_hand_out(db, build)).allowed is True


@pytest.mark.asyncio
async def test_the_accounting_and_ledger_carry_the_same_project_spend(
    app, auth_headers, author_headers  # noqa: F811
):
    """The accounting snapshot and the Activity ledger agree on the project's `spend`."""
    _, t1 = await _a_build(app, auth_headers, author_headers)
    await _turns_on(t1.id, CLAUDE_380, COPILOT_340, CODEX_18M)

    accounting = (await app.get(f"/api/v1/projects/{P}/accounting", headers=auth_headers)).json()
    ledger = (await app.get(f"/api/v1/projects/{P}/ledger", headers=auth_headers)).json()

    assert accounting["project"]["spend"]["usd_micros"] == 9_250_000
    assert ledger["spend"]["spend"] == accounting["project"]["spend"]
    (turn,) = [t for t in accounting["recent_turns"] if t["runner"] == "codex"]
    assert turn["spend"]["parts"][0]["tokens"]["total"] == 1_800_000
    assert turn["estimated_usd_micros"] == 2_050_000


def test_a_manager_firing_is_priced_when_recorded_and_served_in_its_unit():
    """Manager usage and the retrospective's own call: a Copilot firing's estimate is fixed as it
    is recorded (`manager.priced_usage`, D1) and its `spend` leads with AI credits."""
    from hub import manager

    usage = manager.priced_usage("copilot", "gpt-x", {"ai_nano_aiu": 1_000_000_000})
    assert usage == {
        "ai_nano_aiu": 1_000_000_000,
        "estimated_usd_micros": 10_000,
        "price_ref": "copilot-credit:0.01",
    }
    # Recorded once: a usage already priced is not priced again.
    assert manager.priced_usage("copilot", "gpt-x", usage) is usage
    # Claude reports its own dollars and is not estimated.
    claude = {"cost_usd_micros": 5_000, "input_tokens": 10, "output_tokens": 2}
    assert manager.priced_usage("claude", "haiku", claude) is claude

    spend = manager.firing_spend([{"cli": "copilot", "usage": usage}])
    (part,) = spend["parts"]
    assert (part["runner"], part["ai_nano_aiu"], part["usd_micros"]) == (
        "copilot",
        1_000_000_000,
        10_000,
    )
    assert spend["approximate"] is True


@pytest.mark.asyncio
async def test_a_codex_pre_mortem_is_served_with_its_estimate_and_tokens(app):
    """The pre-mortem route (`pre_mortem.list_for_document`): a firing on a Codex manager runner
    is priced as `record_firing` records it, and served as `spend` in tokens with its estimate."""
    from hub import manager, pre_mortem

    async with async_session_factory() as db:
        await manager.record_firing(
            db,
            P,
            job=pre_mortem.JOB,
            trigger="criteria_written",
            subject={"document": "spdoc-premortem"},
            runner_id="runner-codex",
            cli="codex",
            model="gpt-6.2-sol",
            outcome="written",
            detail="Found 1 way the change could fail.",
            duration_ms=10,
            usage={
                "input_tokens": 1_500_000,
                "cache_read_tokens": 1_200_000,
                "output_tokens": 300_000,
                "reasoning_tokens": 100_000,
            },
            extra={"findings": [], "prompt_version": "t"},
        )
        (row,) = await pre_mortem.list_for_document(db, P, "spdoc-premortem")

    # gpt-6.2-sol: 300k fresh x $2 + 1.2M cached x $0.10 + 300k output x $10 per million.
    assert row["cost_usd_micros"] is None
    assert row["spend"]["usd_micros"] == 600_000 + 120_000 + 3_000_000
    assert row["spend"]["approximate"] is True
    (part,) = row["spend"]["parts"]
    assert part["runner"] == "codex"
    assert part["tokens"] == {
        "total": 1_800_000,
        "input": 300_000,
        "cached_input": 1_200_000,
        "output": 300_000,
        "reasoning": 100_000,
    }


# --- OpenCode (opencode-is-a-fourth-runner, FR-12) -------------------------------------------


OPENCODE_PRICED = {
    "runner": "opencode",
    "model": "anthropic/claude-sonnet-5-5",
    "input_tokens": 1_000_000,
    "cache_read_tokens": 700_000,
    "output_tokens": 300_000,
    "reasoning_tokens": 30_000,
    "total_tokens": 1_300_000,
    "estimated_usd_micros": 1_840_000,
    "price_ref": "opencode:reported",
}
OPENCODE_FREE = {
    "runner": "opencode",
    "model": "opencode/big-pickle",
    "input_tokens": 400_000,
    "cache_read_tokens": 300_000,
    "output_tokens": 20_000,
    "total_tokens": 420_000,
}


def test_an_opencode_part_leads_with_tokens_and_a_free_turn_has_no_dollars():
    """FR-12: a priced OpenCode turn is tokens plus an approximate estimate; a free one is tokens
    only (no `$0`), counted as unpriced the way a Codex turn without an estimate is."""
    priced = of_usages([_turn(0, **OPENCODE_PRICED)])
    (part,) = priced["parts"]
    assert part["runner"] == "opencode"
    assert part["tokens"]["total"] == 1_300_000
    assert part["tokens"]["input"] == 300_000 and part["tokens"]["cached_input"] == 700_000
    assert part["usd_micros"] == 1_840_000 and part["approximate"] is True
    assert part["ai_nano_aiu"] is None

    free = of_usages([_turn(1, **OPENCODE_FREE)])
    (part,) = free["parts"]
    assert part["tokens"]["total"] == 420_000
    assert part["usd_micros"] is None
    assert free["usd_micros"] is None
    assert free["unpriced_turns"] == 1


def test_opencode_sorts_after_codex_in_a_mixed_figure():
    spend = of_usages([_turn(0, **OPENCODE_PRICED), _turn(1, **CODEX_18M), _turn(2, **CLAUDE_380)])
    assert [p["runner"] for p in spend["parts"]] == ["claude", "codex", "opencode"]
    assert spend["usd_micros"] == 3_800_000 + 2_050_000 + 1_840_000
