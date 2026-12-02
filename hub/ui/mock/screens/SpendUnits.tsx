import * as React from 'react'
import { SpendFigure } from '@/components/accounting/SpendFigure'
import type { Spend, SpendPart } from '@/components/accounting/spend'
import { UsageWindowsPanel } from '@/components/accounting/UsageWindowsPanel'
import { usagePanelDismissed, type UsageWindowsReading } from '@/components/accounting/usageWindows'
import { ContextUsageIndicator } from '@/components/context/ContextUsageIndicator'
import type { ScreenProps } from '../routes'

/** Spec spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate: every figure in its
 *  harness's unit with its ≈ dollar estimate, the context gauge's usage-window bars, the Overview's
 *  closable usage panel, and the narrowest places a figure sits. The Hub serves none of these
 *  shapes yet, so every payload here is the spec's Contract filled with the criteria's numbers
 *  (// mock state throughout). */

const M = 1_000_000
const CREDIT = 1_000_000_000

function claude(usd: number, approximate: boolean): SpendPart {
  return { runner: 'claude', usd_micros: Math.round(usd * M), approximate, ai_nano_aiu: null, tokens: null, unpriced_turns: 0 }
}
function copilot(credits: number): SpendPart {
  return { runner: 'copilot', usd_micros: Math.round(credits * 0.01 * M), approximate: true, ai_nano_aiu: credits * CREDIT, tokens: null, unpriced_turns: 0 }
}
function codex(usd: number | null, unpriced = 0): SpendPart {
  return {
    runner: 'codex',
    usd_micros: usd == null ? null : Math.round(usd * M),
    approximate: true,
    ai_nano_aiu: null,
    tokens: { total: 1_800_000, input: 1_500_000, cached_input: 1_200_000, output: 300_000, reasoning: 100_000 },
    unpriced_turns: unpriced,
  }
}
function spendOf(parts: SpendPart[]): Spend {
  const priced = parts.filter((p) => p.usd_micros != null)
  return {
    usd_micros: priced.length ? priced.reduce((s, p) => s + (p.usd_micros ?? 0), 0) : null,
    approximate: parts.some((p) => p.approximate),
    unpriced_turns: parts.reduce((s, p) => s + p.unpriced_turns, 0),
    parts,
  }
}

const CASES: Array<{ label: string; criterion: string; today: string; spend: Spend | null }> = [
  { label: 'Claude on an API key', criterion: 'FR-14 claude-api-key-bill', today: '$1.20', spend: spendOf([claude(1.2, false)]) },
  { label: 'Claude on the subscription', criterion: 'FR-14 claude-subscription-approx', today: '$1.20', spend: spendOf([claude(1.2, true)]) },
  { label: 'Copilot', criterion: 'FR-2 estimate-parenthesised', today: '$0.00', spend: spendOf([copilot(340)]) },
  { label: 'Codex, model in the price table', criterion: 'FR-1, FR-4, FR-8', today: '$0.00', spend: spendOf([codex(2.05)]) },
  { label: 'Codex, model not in the table', criterion: 'FR-5 codex-model-missing', today: '$0.00', spend: spendOf([codex(null, 1)]) },
  { label: 'A build across all three', criterion: 'FR-7 mixed-hover-parts', today: '$3.80', spend: spendOf([claude(3.8, false), copilot(340), codex(2.05)]) },
  { label: 'A build with an unpriced Codex turn', criterion: 'FR-5, FR-7', today: '$3.80 (1 unpriced turns)', spend: spendOf([claude(3.8, true), copilot(340), codex(null, 1)]) },
  { label: 'Nothing recorded', criterion: 'FR-9 no-zero-anywhere', today: '$0.00', spend: null },
]

const MIXED = CASES[5]!.spend
const PARTIAL = CASES[6]!.spend

function readingAt(now: Date, observedMinutesAgo: number, fiveHourResetMinutes: number, fiveHour: number, sevenDay: number): UsageWindowsReading {
  const at = (minutes: number) => new Date(now.getTime() + minutes * 60_000).toISOString()
  return {
    observed_at: at(-observedMinutesAgo),
    source_project_id: 'proj-other',
    five_hour: { utilization: fiveHour, resets_at: at(fiveHourResetMinutes) },
    seven_day: { utilization: sevenDay, resets_at: at(60 * 24 * 4 + 300) },
  }
}

const CONTEXT = { status: 'measured', source: 'runner', context_tokens: 680_000, limit_tokens: 1_000_000 }

export default function SpendUnits({ now }: ScreenProps) {
  const [openAll, setOpenAll] = React.useState(true)
  const live = React.useMemo(() => readingAt(now, 6, 175, 0.03, 0.47), [now])
  const expired = React.useMemo(() => readingAt(now, 320, -5, 0.8, 0.47), [now])
  // mock state: the Overview's reading and its closed key, as browser storage would hold them.
  const [seen, setSeen] = React.useState<UsageWindowsReading | null>(live)
  const [dismissedAt, setDismissedAt] = React.useState<string | null>(null)
  const panelReading = seen && !usagePanelDismissed(seen, dismissedAt) ? seen : null

  return (
    <div className={openAll ? 'mock-spend mock-spend-open' : 'mock-spend'}>
      <div className="mock-spend-bar">
        <button type="button" data-slot="mock-spend-hovers" onClick={() => setOpenAll((v) => !v)}>
          {openAll ? 'Close the hovers (hover each figure yourself)' : 'Show every hover open'}
        </button>
      </div>

      <section>
        <h2>Each figure, today and proposed</h2>
        <table className="mock-spend-table">
          <thead>
            <tr>
              <th>Case</th>
              <th>Today</th>
              <th>Proposed, with its hover</th>
            </tr>
          </thead>
          <tbody>
            {CASES.map((c) => (
              <tr key={c.label}>
                <td>
                  {c.label}
                  <span className="mock-spend-ref">{c.criterion}</span>
                </td>
                <td className="mock-spend-today">{c.today}</td>
                <td className="mock-spend-cell">
                  <SpendFigure spend={c.spend} align="start" empty={<span className="mock-spend-empty">no amount shown</span>} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>

      <section>
        <h2>The context gauge’s hover (FR-16, FR-18)</h2>
        <div className="mock-spend-gauges">
          <figure>
            <figcaption>Claude on the subscription</figcaption>
            <div className="mock-spend-gauge">
              <ContextUsageIndicator value={CONTEXT} usageWindows={live} now={now} />
            </div>
          </figure>
          <figure>
            <figcaption>The 5-hour window has reset since the reading</figcaption>
            <div className="mock-spend-gauge">
              <ContextUsageIndicator value={CONTEXT} usageWindows={expired} now={now} />
            </div>
          </figure>
          <figure>
            <figcaption>Codex, or Claude on an API key: no bars</figcaption>
            <div className="mock-spend-gauge">
              <ContextUsageIndicator value={CONTEXT} now={now} />
            </div>
          </figure>
        </div>
      </section>

      <section>
        <h2>The Overview’s usage panel (FR-17)</h2>
        <div className="mock-spend-controls">
          <button type="button" data-slot="mock-spend-run" onClick={() => setSeen(readingAt(now, 0, 174, 0.05, 0.48))}>
            Simulate a new Claude subscription run
          </button>
          <button type="button" data-slot="mock-spend-never" onClick={() => setSeen(null)}>
            No subscription run seen yet
          </button>
        </div>
        <div className="mock-spend-overview">
          {panelReading ? (
            <UsageWindowsPanel reading={panelReading} now={now} onClose={() => setDismissedAt(panelReading.observed_at)} />
          ) : (
            <p className="mock-spend-empty">{seen ? 'Closed: it comes back with the next Claude run.' : 'Not shown: no Claude subscription run has been seen.'}</p>
          )}
        </div>
      </section>

      <section>
        <h2>The narrowest places a figure sits (FR-13)</h2>
        <p className="mock-spend-hint">Each row copies its surface’s width and type; the figure is the shared component, in the place its figure takes today.</p>
        <div className="mock-spend-narrow">
          <figure style={{ width: 360 }}>
            <figcaption>Side panel, Running tab (360px)</figcaption>
            <div className="mock-spend-row">
              <span className="mock-spend-row-title">Build 3 · Spend in native units</span>
              <SpendFigure spend={PARTIAL} />
            </div>
          </figure>
          <figure style={{ width: 360 }}>
            <figcaption>Spec header, build status strip (360px panel)</figcaption>
            <div className="mock-spend-row mock-spend-strip">
              <span>Spent</span>
              <SpendFigure spend={MIXED} align="start" />
              <span>of $25.00 cap</span>
            </div>
          </figure>
          <figure style={{ width: 260 }}>
            <figcaption>Overview lanes, spend today (260px lane)</figcaption>
            <div className="mock-spend-row">
              <span className="mock-spend-row-title">Developer</span>
              <SpendFigure spend={CASES[3]!.spend} />
            </div>
            <div className="mock-spend-row">
              <span className="mock-spend-row-title">QA</span>
              <SpendFigure spend={CASES[2]!.spend} />
            </div>
          </figure>
        </div>
      </section>
    </div>
  )
}