import type { Spend, SpendPart, SpendTokens } from './spend'

/** Route-shaped `spend` objects for tests and mocks (hub/hub/spend.py `Spend.view`), so a fixture
 *  says "$1.20 of Claude on a subscription" without spelling out the Contract each time. */

function part(runner: string, over: Partial<SpendPart>): SpendPart {
  return { runner, usd_micros: null, approximate: false, ai_nano_aiu: null, tokens: null, unpriced_turns: 0, ...over }
}

function of(parts: SpendPart[]): Spend {
  const priced = parts.filter((p) => p.usd_micros != null)
  return {
    usd_micros: priced.length ? priced.reduce((s, p) => s + (p.usd_micros ?? 0), 0) : null,
    approximate: priced.some((p) => p.approximate),
    unpriced_turns: parts.reduce((s, p) => s + p.unpriced_turns, 0),
    parts,
  }
}

/** Claude dollars; `billed` is an API-key or extra-usage turn (no ≈), otherwise approximate. */
export function claudePart(usd: number, { billed = true }: { billed?: boolean } = {}): SpendPart {
  return part('claude', { usd_micros: Math.round(usd * 1_000_000), approximate: !billed })
}

/** Copilot AI credits, with the $0.01-a-credit estimate unless `priced` is false. */
export function copilotPart(credits: number, { priced = true }: { priced?: boolean } = {}): SpendPart {
  return part('copilot', {
    ai_nano_aiu: Math.round(credits * 1_000_000_000),
    usd_micros: priced ? Math.round(credits * 10_000) : null,
    approximate: priced,
    unpriced_turns: priced ? 0 : 1,
  })
}

/** Codex tokens (`input` is fresh input, as the route serves it), with an estimate when `usd` is given. */
export function codexPart(tokens: Partial<SpendTokens>, usd?: number): SpendPart {
  const full: SpendTokens = { total: null, input: null, cached_input: null, output: null, reasoning: null, ...tokens }
  return part('codex', {
    tokens: full,
    usd_micros: usd != null ? Math.round(usd * 1_000_000) : null,
    approximate: usd != null,
    unpriced_turns: usd != null ? 0 : 1,
  })
}

export function spendOf(...parts: SpendPart[]): Spend {
  return of(parts)
}

/** The commonest fixture: a Claude-only figure in dollars. Null `usd` is nothing recorded. */
export function claudeSpend(usd: number | null, opts: { billed?: boolean } = {}): Spend {
  return usd == null ? of([]) : of([claudePart(usd, opts)])
}
