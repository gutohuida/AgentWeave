import { formatCost, formatCostExact, formatCount, formatWhole } from '@/lib/format'
import { NANO_AIU_PER_AI_CREDIT } from './accountingDisplay'

/** The `spend` object every route serving a spend figure carries (spec
 *  spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate, Contract). Money is micros. */
export type SpendRunner = 'claude' | 'copilot' | 'codex' | 'opencode' | (string & {})

export interface SpendTokens {
  total: number | null
  input: number | null
  cached_input: number | null
  output: number | null
  reasoning: number | null
}

export interface SpendPart {
  runner: SpendRunner
  usd_micros: number | null
  approximate: boolean
  ai_nano_aiu: number | null
  tokens: SpendTokens | null
  unpriced_turns: number
}

export interface Spend {
  usd_micros: number | null
  approximate: boolean
  unpriced_turns: number
  parts: SpendPart[]
}

const RUNNER_LABEL: Record<string, string> = { claude: 'Claude', copilot: 'Copilot', codex: 'Codex', opencode: 'OpenCode' }
const PART_ORDER = ['claude', 'copilot', 'codex', 'opencode']

/** A harness the Hub names that this display does not know (a future runner) keeps its own name. */
function labelOf(runner: string): string {
  return RUNNER_LABEL[runner] ?? runner
}

function plus(a: number | null, b: number | null | undefined): number | null {
  return b == null ? a : (a ?? 0) + b
}

const TOKEN_KEYS = ['total', 'input', 'cached_input', 'output', 'reasoning'] as const

/** Several `spend` objects summed into one, by harness: hub/hub/spend.py `Spend.merge` over views, for
 *  a figure the UI totals itself (a build's timeline group, a set of runs). Unknowns stay null. */
export function mergeSpends(spends: Array<Spend | null | undefined>): Spend {
  const parts = new Map<string, SpendPart>()
  for (const spend of spends) {
    for (const theirs of spend?.parts ?? []) {
      const part = parts.get(theirs.runner)
      if (!part) {
        parts.set(theirs.runner, { ...theirs, tokens: theirs.tokens ? { ...theirs.tokens } : null })
        continue
      }
      part.usd_micros = plus(part.usd_micros, theirs.usd_micros)
      part.approximate = part.approximate || theirs.approximate
      part.ai_nano_aiu = plus(part.ai_nano_aiu, theirs.ai_nano_aiu)
      part.unpriced_turns += theirs.unpriced_turns
      if (theirs.tokens) {
        const mine = part.tokens ?? { total: null, input: null, cached_input: null, output: null, reasoning: null }
        for (const key of TOKEN_KEYS) mine[key] = plus(mine[key], theirs.tokens[key])
        part.tokens = mine
      }
    }
  }
  const rank = (r: string) => (PART_ORDER.includes(r) ? PART_ORDER.indexOf(r) : PART_ORDER.length)
  const list = [...parts.values()].sort((a, b) => rank(a.runner) - rank(b.runner) || a.runner.localeCompare(b.runner))
  const priced = list.filter((p) => p.usd_micros != null)
  return {
    usd_micros: priced.length ? priced.reduce((sum, p) => sum + (p.usd_micros ?? 0), 0) : null,
    approximate: priced.some((p) => p.approximate),
    unpriced_turns: list.reduce((sum, p) => sum + p.unpriced_turns, 0),
    parts: list,
  }
}

/** A dollar amount from micros: "<$0.01" under a cent, never "$0.00" for a measured figure. */
function dollars(micros: number): string {
  return formatCost(micros / 1_000_000)
}

/** AI credits as the operator reads them: "340", "3.4", "<0.01". Zero and unknown are null (FR-9). */
export function formatCreditCount(nano: number | null | undefined): string | null {
  if (typeof nano !== 'number' || !Number.isFinite(nano) || nano <= 0) return null
  const credits = nano / NANO_AIU_PER_AI_CREDIT
  if (credits < 0.01) return '<0.01'
  if (credits < 10) return String(Number(credits.toFixed(2)))
  return formatCount(Math.round(credits))
}

function creditsLabel(nano: number | null): string | null {
  const count = formatCreditCount(nano)
  return count == null ? null : `${count} AI credits`
}

/** Every token, cached input included (FR-1): the recorded total, or the parts' sum where the
 *  harness reported parts only (`input` is already fresh input, so the three parts are the whole). */
function totalOf(tokens: SpendTokens | null): number | null {
  if (!tokens) return null
  if (tokens.total != null) return tokens.total
  const parts = [tokens.input, tokens.cached_input, tokens.output].filter((v): v is number => v != null)
  return parts.length ? parts.reduce((a, b) => a + b, 0) : null
}

function tokensLabel(tokens: SpendTokens | null): string | null {
  const total = totalOf(tokens)
  return total != null && total > 0 ? `${formatCount(total)} tokens` : null
}

/** A part's native figure alone: "$3.80", "340 AI credits", "1.8M tokens"; null when nothing. */
export function nativeOf(part: SpendPart): string | null {
  if (part.runner === 'claude') return part.usd_micros != null && part.usd_micros > 0 ? dollars(part.usd_micros) : null
  if (part.runner === 'copilot') return creditsLabel(part.ai_nano_aiu)
  return tokensLabel(part.tokens)
}

/** A part with nothing recorded in its own unit is left out everywhere (FR-9). */
function shown(parts: SpendPart[]): SpendPart[] {
  return parts.filter((p) => nativeOf(p) != null || (p.usd_micros != null && p.usd_micros > 0))
}

export interface SpendRow {
  runner: SpendRunner
  label: string
  native: string | null
  estimate: string | null
  /** Codex's token split, each category that was recorded (FR-8). */
  split: Array<{ label: string; value: string }>
  unpriced: number
}

export interface SpendPresentation {
  /** The one-line figure (FR-13). Null when there is nothing to show (FR-9). */
  headline: string
  approximate: boolean
  /** Turns the Hub could not price, for the "partial" mark (FR-5, FR-7). */
  unpriced: number
  rows: SpendRow[]
  /** The plain-text breakdown, for an accessible name and a title. */
  summary: string
}

function splitOf(tokens: SpendTokens | null): SpendRow['split'] {
  if (!tokens) return []
  // The route serves `input` as fresh input already (hub/hub/spend.py `_add_tokens`).
  const rows: Array<[string, number | null]> = [
    ['Fresh input', tokens.input],
    ['Cached input', tokens.cached_input],
    ['Output', tokens.output],
    ['Reasoning, within output', tokens.reasoning],
  ]
  // A category recorded as 0 (no reasoning on this turn) is no part to show (FR-9).
  return rows.filter(([, v]) => v != null && v > 0).map(([label, v]) => ({ label, value: formatWhole(v as number) }))
}

function rowOf(part: SpendPart): SpendRow {
  const isClaude = part.runner === 'claude'
  const money = part.usd_micros != null && part.usd_micros > 0 ? dollars(part.usd_micros) : null
  return {
    runner: part.runner,
    label: labelOf(part.runner),
    native: isClaude ? (money ? `${part.approximate ? '≈ ' : ''}${money}` : null) : nativeOf(part),
    estimate: isClaude ? null : money ? `≈ ${money}` : null,
    // Every token-led harness hovers its token split (OpenCode's, `opencode-is-a-fourth-runner` FR-12).
    split: part.runner === 'codex' || part.runner === 'opencode' ? splitOf(part.tokens) : [],
    unpriced: part.unpriced_turns,
  }
}

/** The display rules of FR-1, FR-2, FR-7, FR-9 and FR-14 over one `spend` object. */
export function presentSpend(spend: Spend | null | undefined): SpendPresentation | null {
  if (!spend) return null
  const parts = shown(spend.parts)
  if (!parts.length) return null
  const rows = parts.map(rowOf)
  const unpriced = spend.unpriced_turns
  let headline: string
  if (parts.length === 1) {
    const row = rows[0]!
    headline = row.runner === 'claude' ? row.native ?? '' : row.estimate ? `${row.native} (${row.estimate})` : row.native ?? ''
  } else if (spend.usd_micros != null && spend.usd_micros > 0) {
    headline = `${spend.approximate ? '≈ ' : ''}${dollars(spend.usd_micros)}`
  } else {
    headline = 'unpriced'
  }
  const summary = rows.map((r) => r.native).filter(Boolean).join(' · ')
  return { headline, approximate: spend.approximate, unpriced, rows, summary }
}

/** A figure inside a sentence, where no hover fits: the headline, or `fallback` when the route
 *  served no `spend`, or `none` when it served one with nothing recorded. Never "$0.00" (FR-9). */
export function spendText(spend: Spend | null | undefined, fallback: string, none = 'not reported'): string {
  if (spend == null) return fallback
  return presentSpend(spend)?.headline ?? none
}

/** The exact dollar figure behind the headline, for a title: "$9.2513". */
export function exactSpend(spend: Spend | null | undefined): string | undefined {
  return spend?.usd_micros != null ? formatCostExact(spend.usd_micros / 1_000_000) : undefined
}
