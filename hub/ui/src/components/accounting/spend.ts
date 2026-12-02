import { formatCost, formatCostExact, formatCount, formatWhole } from '@/lib/format'
import { NANO_AIU_PER_AI_CREDIT } from './accountingDisplay'

/** The `spend` object every route serving a spend figure carries (spec
 *  spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate, Contract). Money is micros. */
export type SpendRunner = 'claude' | 'copilot' | 'codex'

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

const RUNNER_LABEL: Record<SpendRunner, string> = { claude: 'Claude', copilot: 'Copilot', codex: 'Codex' }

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

function tokensLabel(tokens: SpendTokens | null): string | null {
  const total = tokens?.total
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
  const fresh = tokens.input != null ? Math.max(0, tokens.input - (tokens.cached_input ?? 0)) : null
  const rows: Array<[string, number | null]> = [
    ['Fresh input', fresh],
    ['Cached input', tokens.cached_input],
    ['Output', tokens.output],
    ['Reasoning, within output', tokens.reasoning],
  ]
  return rows.filter(([, v]) => v != null).map(([label, v]) => ({ label, value: formatWhole(v as number) }))
}

function rowOf(part: SpendPart): SpendRow {
  const isClaude = part.runner === 'claude'
  const money = part.usd_micros != null && part.usd_micros > 0 ? dollars(part.usd_micros) : null
  return {
    runner: part.runner,
    label: RUNNER_LABEL[part.runner],
    native: isClaude ? (money ? `${part.approximate ? '≈ ' : ''}${money}` : null) : nativeOf(part),
    estimate: isClaude ? null : money ? `≈ ${money}` : null,
    split: part.runner === 'codex' ? splitOf(part.tokens) : [],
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

/** The exact dollar figure behind the headline, for a title: "$9.2513". */
export function exactSpend(spend: Spend | null | undefined): string | undefined {
  return spend?.usd_micros != null ? formatCostExact(spend.usd_micros / 1_000_000) : undefined
}
