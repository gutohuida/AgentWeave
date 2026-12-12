"""What a Codex or Copilot turn is estimated to have cost, priced once when it is recorded.

`spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate`, D1/D2/D3. The price table is
code, not data: the operator ruled out overrides, so a price changes only with AgentWeave's own
releases, and every edit to `CODEX_PRICES` bumps `PRICE_TABLE_VERSION`. A turn's estimate is
written beside it with the `price_ref` it was priced by, and never recomputed (FR-6): a later edit
here changes only turns recorded after it.

- **Codex** (FR-4/FR-5): fresh input (input minus cached input) at the input price, cached input at
  the cached-input price, output at the output price. Reasoning is part of output in OpenAI's
  convention (and in what Codex reports, `runner_parsing.py`'s `cache_is_separate_input`), so it
  is not added again. A turn with no input/output breakdown, or whose model has no entry, is not
  priced: it is never guessed at, and counts as unpriced.
- **Copilot** (FR-3): GitHub bills AI credits at a fixed $0.01 each (docs.github.com, usage-based
  billing), and a turn already records its credits as nano-AIU (10^9 per credit), so one constant
  prices every Copilot model.
- **Claude** is not estimated: it reports its own dollars. `claude_billing` says how that figure was
  billed, from the turn's own stream (D3).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class CodexPrice:
    """A Codex model's list price, USD per one million tokens."""

    input_per_mtok_usd: float
    cached_input_per_mtok_usd: float
    output_per_mtok_usd: float


@dataclass(frozen=True)
class Estimate:
    usd_micros: int
    price_ref: str


#: Bumped (to the date of the edit) with every change to `CODEX_PRICES`; part of each Codex
#: turn's `price_ref`, so a stored estimate names the table it was priced by.
PRICE_TABLE_VERSION = "2026-12-12"

#: OpenAI's Standard-tier API prices, short context (<= 272K input tokens), read from
#: https://developers.openai.com/api/docs/pricing on 2026-12-02 (`gpt-6.3-astra` added 2026-12-12),
#: for the Codex models in `model_catalog.py`'s fallback list and the CLI's own models cache. Three
#: of them now have 500K windows (CLI 0.177.3) and a dearer long-context tier above 272K, which this
#: table does not model: a turn past 272K is estimated at the short-context price.
#: Keyed by the model id as `turn_usage.model` records it.
CODEX_PRICES: Dict[str, CodexPrice] = {
    "gpt-6.3-astra": CodexPrice(8.00, 0.40, 40.00),
    "gpt-6.2-astra": CodexPrice(8.00, 0.40, 40.00),
    "gpt-6.2-sol": CodexPrice(2.00, 0.10, 10.00),
    "gpt-6.1-terra": CodexPrice(1.00, 0.05, 5.00),
    "gpt-6.1-sol": CodexPrice(2.00, 0.10, 10.00),
    "gpt-6-astra": CodexPrice(10.00, 1.00, 50.00),
    "gpt-6-sol": CodexPrice(2.00, 0.20, 10.00),
    "gpt-6-luna": CodexPrice(0.10, 0.01, 0.50),
    "gpt-5.6-sol": CodexPrice(5.00, 0.50, 30.00),
    "gpt-5.6-terra": CodexPrice(2.00, 0.20, 12.00),
    "gpt-5.6-luna": CodexPrice(0.20, 0.02, 1.20),
    "gpt-5.5": CodexPrice(5.00, 0.50, 30.00),
}

COPILOT_USD_PER_AI_CREDIT = 0.01
NANO_AIU_PER_AI_CREDIT = 1_000_000_000
COPILOT_PRICE_REF = f"copilot-credit:{COPILOT_USD_PER_AI_CREDIT}"

#: Claude runners whose turns carry a `billing` (D3).
CLAUDE_RUNNERS = ("claude", "claude_proxy")


def codex_estimate(
    model: Optional[str],
    *,
    input_tokens: Optional[int],
    cached_input_tokens: Optional[int],
    output_tokens: Optional[int],
) -> Optional[Estimate]:
    """A Codex turn's estimate, or None when it cannot be priced (FR-5).

    *input_tokens* includes the cached input, as Codex reports it; *output_tokens* includes
    reasoning. A missing cached figure is no cached input; a missing input or output is no
    breakdown at all.
    """
    price = CODEX_PRICES.get(model) if model else None
    if price is None or input_tokens is None or output_tokens is None:
        return None
    cached = cached_input_tokens or 0
    fresh = max(input_tokens - cached, 0)
    # USD per million tokens times tokens is micro-USD directly.
    micros = (
        fresh * price.input_per_mtok_usd
        + cached * price.cached_input_per_mtok_usd
        + output_tokens * price.output_per_mtok_usd
    )
    return Estimate(usd_micros=round(micros), price_ref=f"{PRICE_TABLE_VERSION}:{model}")


def copilot_estimate(ai_nano_aiu: Optional[int]) -> Optional[Estimate]:
    """A Copilot turn's or call's estimate from its recorded credits (FR-3), or None without."""
    if ai_nano_aiu is None:
        return None
    micros = ai_nano_aiu * COPILOT_USD_PER_AI_CREDIT * 1_000_000 / NANO_AIU_PER_AI_CREDIT
    return Estimate(usd_micros=round(micros), price_ref=COPILOT_PRICE_REF)


def _codex_turn(
    model: Optional[str],
    input_tokens: Optional[int],
    cached_input_tokens: Optional[int],
    output_tokens: Optional[int],
    ai_nano_aiu: Optional[int],
) -> Optional[Estimate]:
    return codex_estimate(
        model,
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        output_tokens=output_tokens,
    )


def _copilot_turn(
    model: Optional[str],
    input_tokens: Optional[int],
    cached_input_tokens: Optional[int],
    output_tokens: Optional[int],
    ai_nano_aiu: Optional[int],
) -> Optional[Estimate]:
    return copilot_estimate(ai_nano_aiu)


#: Which runners are estimated, and how. A runner not named here (Claude, which reports its own
#: dollars) records no estimate.
_ESTIMATORS = {"codex": _codex_turn, "copilot": _copilot_turn}


def estimate(
    runner: Optional[str],
    model: Optional[str],
    *,
    input_tokens: Optional[int],
    cached_input_tokens: Optional[int],
    output_tokens: Optional[int],
    ai_nano_aiu: Optional[int],
) -> Optional[Estimate]:
    """The estimate for one recorded turn or worker call of *runner*, or None."""
    estimator = _ESTIMATORS.get(runner or "")
    if estimator is None:
        return None
    return estimator(model, input_tokens, cached_input_tokens, output_tokens, ai_nano_aiu)


def claude_billing(
    runner: Optional[str],
    api_key_source: Optional[str],
    allowance: Any,
) -> Optional[str]:
    """How a Claude turn's reported dollars were billed (D3), or None when it cannot be told.

    `api_key` when the init named a key source other than "none"; `overage` when the rate-limit
    reading says the turn used paid extra usage; `subscription` when the init said "none". A
    `claude_proxy` turn always runs on the key it is configured with, so its stream needs no init.
    """
    if runner not in CLAUDE_RUNNERS:
        return None
    if isinstance(api_key_source, str) and api_key_source and api_key_source != "none":
        return "api_key"
    if isinstance(allowance, dict) and allowance.get("isUsingOverage") is True:
        return "overage"
    if api_key_source == "none":
        return "subscription"
    if runner == "claude_proxy":
        return "api_key"
    return None
