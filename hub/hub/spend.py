"""One spend shape for every route that serves a spend figure.

`spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate`, D4 and the Contract. Each route
keeps the fields it served before and adds a `spend` object beside them:

    spend: {
      usd_micros: int | null,    # reported + estimated dollars; null when neither was recorded
      approximate: bool,         # any part estimated, or a Claude part not billed (FR-14)
      unpriced_turns: int,       # turns with neither a reported nor an estimated figure
      parts: [{runner, usd_micros, approximate, ai_nano_aiu, tokens, unpriced_turns}],
    }

A part is one harness: `claude` (with `claude_proxy`), `copilot`, `codex`, `opencode`, or a runner this module
does not know, under its own name. `ai_nano_aiu` is carried on the Copilot part and `tokens` on the
Codex part, which are those harnesses' own units (FR-1); `tokens.total` counts cached input, and
`tokens.input` is the fresh input (input minus cached), so `input + cached_input + output` is the
total and `reasoning` is part of `output` (FR-8). Only parts with something recorded are listed.

The figures are read as they were stored (D1): nothing here prices a turn. A turn with neither
column counts as unpriced, and a Claude figure is a bill only when its `billing` says so.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import case, func

#: The harness a runner's spend belongs to. A runner not named keeps its own name.
_PART_OF: Dict[str, str] = {
    "claude": "claude",
    "claude_proxy": "claude",
    "copilot": "copilot",
    "codex": "codex",
    "opencode": "opencode",
}

#: The harnesses whose own unit is tokens (FR-1): their parts carry `tokens`.
_TOKEN_HARNESSES = frozenset({"codex", "opencode"})

#: The harnesses whose own unit is AI credits: their parts carry `ai_nano_aiu`.
_CREDIT_HARNESSES = frozenset({"copilot"})

#: A Claude figure billed as real money (D3); every other reported figure is approximate.
BILLED = ("api_key", "overage")

_TOKEN_KEYS = ("total", "input", "cached_input", "output", "reasoning")

#: The key prefix of `Spend.flat`.
FLAT_PREFIX = "spend."


def part_of(runner: Optional[str]) -> str:
    return _PART_OF.get(runner or "", runner or "unknown")


class _Part:
    __slots__ = (
        "runner",
        "reported",
        "estimated",
        "approximate",
        "nano",
        "tokens",
        "unpriced",
        "turns",
    )

    def __init__(self, runner: str) -> None:
        self.runner = runner
        self.reported: Optional[int] = None
        self.estimated: Optional[int] = None
        self.approximate = False
        self.nano: Optional[int] = None
        self.tokens: Dict[str, Optional[int]] = dict.fromkeys(_TOKEN_KEYS)
        self.unpriced = 0
        self.turns = 0

    @property
    def usd(self) -> Optional[int]:
        if self.reported is None and self.estimated is None:
            return None
        return (self.reported or 0) + (self.estimated or 0)

    def recorded(self) -> bool:
        return (
            self.usd is not None
            or bool(self.nano)
            or bool(self.tokens["total"])
            or self.unpriced > 0
        )

    def view(self) -> Dict[str, Any]:
        tokens = None
        if self.runner in _TOKEN_HARNESSES and any(v for v in self.tokens.values()):
            tokens = dict(self.tokens)
        return {
            "runner": self.runner,
            "usd_micros": self.usd,
            "approximate": self.approximate,
            "ai_nano_aiu": self.nano if self.runner in _CREDIT_HARNESSES else None,
            "tokens": tokens,
            "unpriced_turns": self.unpriced,
        }


def _plus(a: Optional[int], b: Any) -> Optional[int]:
    if b is None:
        return a
    return (a or 0) + int(b)


class Spend:
    """Spend summed over turns and worker calls, by harness, as the Contract's `spend` object."""

    def __init__(self) -> None:
        self._parts: Dict[str, _Part] = {}

    def _part(self, runner: Optional[str]) -> _Part:
        name = part_of(runner)
        part = self._parts.get(name)
        if part is None:
            part = self._parts[name] = _Part(name)
        return part

    def add(
        self,
        runner: Optional[str],
        *,
        reported: Optional[int] = None,
        estimated: Optional[int] = None,
        billing: Optional[str] = None,
        ai_nano_aiu: Optional[int] = None,
        input_tokens: Optional[int] = None,
        cached_input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        reasoning_tokens: Optional[int] = None,
        total_tokens: Optional[int] = None,
    ) -> "Spend":
        """Add one turn's (or worker call's) stored figures."""
        part = self._part(runner)
        part.turns += 1
        part.reported = _plus(part.reported, reported)
        part.estimated = _plus(part.estimated, estimated)
        if estimated is not None and reported is None:
            part.approximate = True
        if reported is not None and billing not in BILLED:
            part.approximate = True
        if reported is None and estimated is None:
            part.unpriced += 1
        part.nano = _plus(part.nano, ai_nano_aiu)
        self._add_tokens(
            part,
            input_tokens=input_tokens,
            cached=cached_input_tokens,
            output=output_tokens,
            reasoning=reasoning_tokens,
            total=total_tokens,
        )
        return self

    @staticmethod
    def _add_tokens(
        part: _Part,
        *,
        input_tokens: Optional[int],
        cached: Optional[int],
        output: Optional[int],
        reasoning: Optional[int],
        total: Optional[int],
    ) -> None:
        fresh = None
        if input_tokens is not None:
            fresh = max(int(input_tokens) - int(cached or 0), 0)
        for key, value in (
            ("total", total),
            ("input", fresh),
            ("cached_input", cached),
            ("output", output),
            ("reasoning", reasoning),
        ):
            part.tokens[key] = _plus(part.tokens[key], value)

    def add_usage(self, usage: Any) -> "Spend":
        """Add a `TurnUsage` row (or anything with its column names)."""
        return self.add(
            getattr(usage, "runner", None),
            reported=usage.api_equivalent_usd_micros,
            estimated=getattr(usage, "estimated_usd_micros", None),
            billing=getattr(usage, "billing", None),
            ai_nano_aiu=getattr(usage, "ai_nano_aiu", None),
            input_tokens=usage.input_tokens,
            cached_input_tokens=usage.cache_read_tokens,
            output_tokens=usage.output_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            total_tokens=usage.total_tokens,
        )

    def add_invocation(self, call: Any) -> "Spend":
        """Add a `WorkerInvocation` row."""
        return self.add(
            call.cli,
            reported=call.cost_usd_micros,
            estimated=call.estimated_usd_micros,
            billing=call.billing,
            ai_nano_aiu=call.ai_nano_aiu,
            input_tokens=call.input_tokens,
            cached_input_tokens=call.cache_read_tokens,
            output_tokens=call.output_tokens,
            reasoning_tokens=call.reasoning_tokens,
            total_tokens=call.total_tokens,
        )

    def add_worker_usage(self, cli: Optional[str], usage: Optional[Dict[str, Any]]) -> "Spend":
        """Add a worker call's usage as a manager firing records it (`WorkerUsage` as a dict, with
        the estimate `manager.record_firing` fixed beside it). Nothing for a call with none."""
        if not isinstance(usage, dict):
            return self
        return self.add(
            cli,
            reported=usage.get("cost_usd_micros"),
            estimated=usage.get("estimated_usd_micros"),
            billing=usage.get("billing"),
            ai_nano_aiu=usage.get("ai_nano_aiu"),
            input_tokens=usage.get("input_tokens"),
            cached_input_tokens=usage.get("cache_read_tokens"),
            output_tokens=usage.get("output_tokens"),
            reasoning_tokens=usage.get("reasoning_tokens"),
            total_tokens=_worker_total(cli, usage),
        )

    @classmethod
    def from_view(cls, view: Optional[Dict[str, Any]]) -> "Spend":
        """A tally from a `spend` object, so served objects can be summed again."""
        tally = cls()
        for shown in (view or {}).get("parts") or []:
            part = tally._part(shown.get("runner"))
            if shown.get("usd_micros") is not None:
                # A served part does not say which share was estimated; an approximate one is
                # counted as estimated, so a sum stays approximate.
                if shown.get("approximate"):
                    part.estimated = _plus(part.estimated, shown["usd_micros"])
                else:
                    part.reported = _plus(part.reported, shown["usd_micros"])
            part.approximate = part.approximate or bool(shown.get("approximate"))
            part.unpriced += int(shown.get("unpriced_turns") or 0)
            part.nano = _plus(part.nano, shown.get("ai_nano_aiu"))
            for key, value in (shown.get("tokens") or {}).items():
                if key in part.tokens:
                    part.tokens[key] = _plus(part.tokens[key], value)
        return tally

    def add_group(self, row: Any) -> "Spend":
        """Add one row of `grouped_columns`'s select, already summed per runner."""
        part = self._part(row.spend_runner)
        part.turns += int(row.spend_turns or 0)
        part.reported = _plus(part.reported, row.spend_reported)
        part.estimated = _plus(part.estimated, row.spend_estimated)
        if int(row.spend_approximate or 0):
            part.approximate = True
        part.unpriced += int(row.spend_unpriced or 0)
        part.nano = _plus(part.nano, row.spend_nano)
        self._add_tokens(
            part,
            input_tokens=row.spend_input,
            cached=row.spend_cached,
            output=row.spend_output,
            reasoning=row.spend_reasoning,
            total=row.spend_total,
        )
        return self

    def merge(self, other: "Spend") -> "Spend":
        for name, theirs in other._parts.items():
            part = self._part(name)
            part.turns += theirs.turns
            part.reported = _plus(part.reported, theirs.reported)
            part.estimated = _plus(part.estimated, theirs.estimated)
            part.approximate = part.approximate or theirs.approximate
            part.unpriced += theirs.unpriced
            part.nano = _plus(part.nano, theirs.nano)
            for key in _TOKEN_KEYS:
                part.tokens[key] = _plus(part.tokens[key], theirs.tokens[key])
        return self

    def flat(self, prefix: str = FLAT_PREFIX) -> Dict[str, Optional[int]]:
        """The tally as plain summable numbers, `<prefix><harness>.<figure>`, for a caller that sums
        dicts of numbers (`work_tally._Acc`); `from_flat` reads them back. Unknowns stay None."""
        out: Dict[str, Optional[int]] = {}
        for name, part in self._parts.items():
            key = f"{prefix}{name}."
            out[key + "turns"] = part.turns
            out[key + "reported"] = part.reported
            out[key + "estimated"] = part.estimated
            out[key + "approximate"] = 1 if part.approximate else 0
            out[key + "unpriced"] = part.unpriced
            out[key + "nano"] = part.nano
            for token_key in _TOKEN_KEYS:
                out[f"{key}tok.{token_key}"] = part.tokens[token_key]
        return out

    @classmethod
    def from_flat(cls, values: Dict[str, Any], prefix: str = FLAT_PREFIX) -> "Spend":
        tally = cls()
        for flat_key, value in values.items():
            if not flat_key.startswith(prefix) or value is None:
                continue
            name, _, figure = flat_key[len(prefix) :].partition(".")
            part = tally._part(name)
            if figure == "turns":
                part.turns += int(value)
            elif figure == "reported":
                part.reported = _plus(part.reported, value)
            elif figure == "estimated":
                part.estimated = _plus(part.estimated, value)
            elif figure == "approximate":
                part.approximate = part.approximate or bool(value)
            elif figure == "unpriced":
                part.unpriced += int(value)
            elif figure == "nano":
                part.nano = _plus(part.nano, value)
            elif figure.startswith("tok."):
                token_key = figure[4:]
                part.tokens[token_key] = _plus(part.tokens[token_key], value)
        return tally

    @property
    def usd_micros(self) -> Optional[int]:
        """Reported plus estimated dollars, or None when no part has either."""
        values = [p.usd for p in self._parts.values() if p.usd is not None]
        return sum(values) if values else None

    @property
    def estimated_micros(self) -> int:
        """The estimated share of `usd_micros` (D6's stop reason)."""
        return sum(p.estimated or 0 for p in self._parts.values())

    @property
    def unpriced_turns(self) -> int:
        return sum(p.unpriced for p in self._parts.values())

    @property
    def approximate(self) -> bool:
        return any(p.approximate for p in self._parts.values() if p.usd is not None)

    def view(self) -> Dict[str, Any]:
        """The Contract's `spend` object."""
        order = {name: i for i, name in enumerate(("claude", "copilot", "codex", "opencode"))}
        parts = sorted(
            (p for p in self._parts.values() if p.recorded()),
            key=lambda p: (order.get(p.runner, len(order)), p.runner),
        )
        return {
            "usd_micros": self.usd_micros,
            "approximate": self.approximate,
            "unpriced_turns": self.unpriced_turns,
            "parts": [p.view() for p in parts],
        }


def _worker_total(cli: Optional[str], usage: Dict[str, Any]) -> Optional[int]:
    """A worker call's total tokens: input plus output, as Codex counts them (cached input is
    inside its input). Only a token harness's part shows it."""
    if part_of(cli) not in _TOKEN_HARNESSES:
        return None
    if usage.get("input_tokens") is None and usage.get("output_tokens") is None:
        return None
    return int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)


def of_usages(usages: Iterable[Any]) -> Dict[str, Any]:
    """The `spend` object of some `TurnUsage` rows (None entries are skipped)."""
    tally = Spend()
    for usage in usages:
        if usage is not None:
            tally.add_usage(usage)
    return tally.view()


def empty() -> Dict[str, Any]:
    return Spend().view()


def grouped_columns(model: Any) -> List[Any]:
    """Labelled aggregate columns over *model* (`TurnUsage` or `WorkerInvocation`) that
    `Spend.add_group` reads. Group the select by the first column (`spend_runner`)."""
    reported = getattr(model, "api_equivalent_usd_micros", None)
    if reported is None:
        reported = model.cost_usd_micros
    runner = getattr(model, "runner", None)
    if runner is None:
        runner = model.cli
    estimated = model.estimated_usd_micros
    return [
        runner.label("spend_runner"),
        func.count().label("spend_turns"),
        func.sum(reported).label("spend_reported"),
        func.sum(estimated).label("spend_estimated"),
        func.sum(
            case(
                (
                    reported.is_not(None)
                    & (model.billing.is_(None) | model.billing.not_in(BILLED)),
                    1,
                ),
                (reported.is_(None) & estimated.is_not(None), 1),
                else_=0,
            )
        ).label("spend_approximate"),
        func.sum(case((reported.is_(None) & estimated.is_(None), 1), else_=0)).label(
            "spend_unpriced"
        ),
        func.sum(model.ai_nano_aiu).label("spend_nano"),
        func.sum(model.input_tokens).label("spend_input"),
        func.sum(model.cache_read_tokens).label("spend_cached"),
        func.sum(model.output_tokens).label("spend_output"),
        func.sum(model.reasoning_tokens).label("spend_reasoning"),
        func.sum(model.total_tokens).label("spend_total"),
    ]


def usd(micros: Optional[int]) -> Optional[float]:
    return None if micros is None else round(micros / 1_000_000, 6)
