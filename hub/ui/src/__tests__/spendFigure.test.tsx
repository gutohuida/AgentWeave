import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { SpendFigure } from '@/components/accounting/SpendFigure'
import { mergeSpends, presentSpend, type Spend } from '@/components/accounting/spend'
import { claudePart, claudeSpend, codexPart, copilotPart, spendOf } from '@/components/accounting/spendFixture'
import { BuildView } from '@/components/builds/BuildView'
import { NO_ADDRESS, type BuildRead, type BuildRunRead } from '@/components/builds/buildViewModel'
import { BuildStatusStrip } from '@/components/spec/BuildStatusStrip'
import { ProjectLedger } from '@/components/activity/ProjectLedger'
import type { SpecBuild } from '@/api/spec'
import type { ProjectLedger as Ledger } from '@/api/ledger'

/**
 * One spend figure on every screen (spec spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate,
 * FR-1, 2, 7, 8, 9, 14). Fixtures are `spend` objects as hub/hub/spend.py `Spend.view` serves them:
 * parts ordered claude, copilot, codex; a Codex part's `input` is fresh input (input minus cached).
 */

vi.mock('@/components/traces/TraceDrawer', () => ({ TraceButton: () => null, TraceDrawerPanel: () => null }))
vi.mock('@/components/activity/ProjectWork', () => ({ ProjectWork: () => null }))

const ledger = vi.hoisted(() => ({ current: null as unknown }))
vi.mock('@/api/ledger', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/ledger')>()
  return { ...actual, useProjectLedger: () => ({ data: ledger.current, isLoading: false, isError: false }) }
})

/** The Codex turn of the criteria: input 1,500,000 of which 1,200,000 cached, output 300,000. */
const CODEX_TOKENS = { total: 1_800_000, input: 300_000, cached_input: 1_200_000, output: 300_000, reasoning: 100_000 }

function headline(spend: Spend): string | undefined {
  render(<SpendFigure spend={spend} />)
  return screen.getByTestId('spend-figure').querySelector('.aw-spend-headline')?.textContent ?? undefined
}

describe('the shared spend display', () => {
  it('codex-native-tokens: a Codex turn leads with all its tokens, cached input counted', () => {
    expect(headline(spendOf(codexPart(CODEX_TOKENS, 2.05)))).toBe('1.8M tokens (≈ $2.05)')
  })

  it('codex-native-tokens: a Codex turn the route served without a total still counts cached input', () => {
    expect(presentSpend(spendOf(codexPart({ input: 300_000, cached_input: 1_200_000, output: 300_000 })))?.headline).toBe('1.8M tokens')
  })

  it('estimate-parenthesised: a Copilot turn of 340 AI credits reads "340 AI credits (≈ $3.40)"', () => {
    expect(headline(spendOf(copilotPart(340)))).toBe('340 AI credits (≈ $3.40)')
  })

  it('claude-subscription-approx: a subscription turn of $1.20 reads "≈ $1.20"', () => {
    expect(headline(claudeSpend(1.2, { billed: false }))).toBe('≈ $1.20')
  })

  it('claude-api-key-bill and claude-overage-bill: a billed Claude turn reads "$1.20" with no ≈', () => {
    expect(headline(claudeSpend(1.2, { billed: true }))).toBe('$1.20')
  })

  it('claude-unknown-approx: a Claude turn whose billing the Hub could not tell is marked ≈', () => {
    // hub/hub/spend.py: a reported figure whose billing is not api_key or overage is approximate.
    expect(headline(spendOf({ ...claudePart(1.2), approximate: true }))).toBe('≈ $1.20')
  })

  it('codex-hover-split: hovering a Codex figure lists fresh input, cached input, output and reasoning', () => {
    render(<SpendFigure spend={spendOf(codexPart(CODEX_TOKENS, 2.05))} />)
    const figure = screen.getByTestId('spend-figure')
    fireEvent.pointerEnter(figure)
    const hover = within(figure).getByRole('tooltip')
    expect(hover).toHaveTextContent('Fresh input300,000')
    expect(hover).toHaveTextContent('Cached input1,200,000')
    expect(hover).toHaveTextContent('Output300,000')
    expect(hover).toHaveTextContent('Reasoning, within output100,000')
  })

  it('no-zero-part: a Codex split category recorded as 0 is no row of the hover', () => {
    render(<SpendFigure spend={spendOf(codexPart({ ...CODEX_TOKENS, reasoning: 0 }, 2.05))} />)
    const figure = screen.getByTestId('spend-figure')
    fireEvent.pointerEnter(figure)
    const hover = within(figure).getByRole('tooltip')
    expect(hover).toHaveTextContent('Output300,000')
    expect(hover).not.toHaveTextContent('Reasoning')
  })

  it('layout-narrow: a partial figure in a table cell carries one mark, and in a tile none', () => {
    const partial = { ...spendOf(codexPart(CODEX_TOKENS, 2.05)), unpriced_turns: 2 }
    const cell = render(<SpendFigure spend={partial} partialMark="compact" />)
    expect(cell.container.querySelector('.aw-spend-partial')).toBeNull()
    expect(cell.container.querySelector('.aw-spend-partial-mark')?.textContent).toBe('*')
    expect(cell.getByTestId('spend-figure')).toHaveAccessibleName(/2 turns could not be priced/)
    cell.unmount()
    const tile = render(<SpendFigure spend={partial} partialMark="none" />)
    expect(tile.container.querySelector('.aw-spend-partial, .aw-spend-partial-mark')).toBeNull()
    expect(tile.getByTestId('spend-figure')).toHaveAccessibleName(/2 turns could not be priced/)
  })

  it('no-zero-part: a part that is zero or not recorded is never printed, and nothing at all shows no amount', () => {
    const { container } = render(<SpendFigure spend={spendOf(claudePart(3.8), copilotPart(0, { priced: false }))} />)
    expect(container).not.toHaveTextContent('0 AI credits')
    expect(container).toHaveTextContent('$3.80')
    const empty = render(<SpendFigure spend={spendOf()} empty="—" />)
    expect(empty.container.textContent).toBe('—')
    expect(render(<SpendFigure spend={null} />).container.textContent).toBe('')
  })

  it('a mixed total sums the parts the UI adds itself the way the Hub does', () => {
    const sum = mergeSpends([spendOf(claudePart(3.8)), spendOf(copilotPart(340)), spendOf(codexPart(CODEX_TOKENS, 2.05))])
    expect(sum.usd_micros).toBe(9_250_000)
    expect(sum.approximate).toBe(true)
    expect(sum.parts.map((p) => p.runner)).toEqual(['claude', 'copilot', 'codex'])
  })
})

const NOW = new Date('2026-12-02T12:00:00Z')

function run(id: string, spend: Spend, over: Partial<BuildRunRead> = {}): BuildRunRead {
  return {
    id, role: 'build', agent: 'Developer', model: null, conversation_id: `conv-${id}`,
    started_at: '2026-12-02T09:00:00Z', ended_at: '2026-12-02T09:10:00Z', status: 'completed',
    cost_state: spend.parts.some((p) => p.runner === 'claude') ? 'measured' : 'unpriced',
    cost_usd_micros: spend.parts.find((p) => p.runner === 'claude')?.usd_micros ?? null,
    spend, tokens: null, moves: [], mend: null, ...over,
  }
}

function buildRead(runs: BuildRunRead[]): BuildRead {
  return {
    build: { id: 'build-1', document_id: 'doc-1', document_title: 'A build', document_path: null, state: 'running', level: 'reviewed', created_at: '2026-12-02T08:00:00Z', stopped_at: null, stop_reason: null, needs_operator: null, attention_dismissed: false },
    tasks: runs.map((r, i) => ({
      id: `t-${i}`, ref: `T-${i}`, title: `Task ${i}`, status: 'approved', declared: true, builder: 'Developer', checker: 'QA',
      last_change_at: '2026-12-02T11:00:00Z', needs_operator: null, requirements: [], runs: [r], send_backs: [],
    })),
    build_runs: [],
    as_of: '2026-12-02T12:00:00Z',
  } as unknown as BuildRead
}

function renderBuild(read: BuildRead) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <BuildView read={read} status="ready" now={NOW} address={NO_ADDRESS} onAddressChange={vi.fn()} onRetry={vi.fn()} onOpenDocument={vi.fn()} onOpenConversation={vi.fn()} />
    </QueryClientProvider>,
  )
}

describe('the build view', () => {
  it('mixed-hover-parts: Claude $3.80, Copilot 340 credits and Codex 1.8M tokens read "≈ $9.25", the hover lists each native part', () => {
    renderBuild(buildRead([
      run('claude', spendOf(claudePart(3.8))),
      run('copilot', spendOf(copilotPart(340))),
      run('codex', spendOf(codexPart(CODEX_TOKENS, 2.05))),
    ]))
    const cost = screen.getByTestId('build-cost')
    const figure = within(cost).getByTestId('spend-figure')
    expect(figure.querySelector('.aw-spend-headline')?.textContent).toBe('≈ $9.25')
    expect(figure).toHaveAccessibleName(/\$3\.80 · 340 AI credits · 1\.8M tokens/)
    const hover = within(figure).getByRole('tooltip')
    expect(hover).toHaveTextContent('$3.80')
    expect(hover).toHaveTextContent('340 AI credits')
    expect(hover).toHaveTextContent('1.8M tokens')
  })

  it('claude-native-dollars: a Claude-only task shows a dollar figure and no credits or tokens part', () => {
    renderBuild(buildRead([run('claude', spendOf(claudePart(3.8)))]))
    const cost = screen.getByTestId('build-cost')
    expect(cost).toHaveTextContent('$3.80')
    expect(cost).not.toHaveTextContent(/AI credits|tokens/)
  })

  it('no-zero-anywhere: a build whose runs recorded no spend prints no $0.00, 0 AI credits or 0 tokens', () => {
    const { container } = renderBuild(buildRead([run('quiet', spendOf(), { cost_state: 'unreported', cost_usd_micros: null })]))
    expect(container.textContent).not.toMatch(/\$0\.00|\b0 AI credits|\b0 tokens/)
  })
})

describe('the build status strip', () => {
  it('no-zero-anywhere: a build whose spend is unknown prints no $0.00', () => {
    const build = {
      id: 'build-1', state: 'running', driver: 'flow', level: 'reviewed', builders: [], reviewers: [], lead: null,
      budget_cap_usd: 25, spent_usd: null, unpriced_turns: 0, spend: null, window_start: null, window_end: null,
      landing: 'main', stop_reason: null,
    } as unknown as SpecBuild
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BuildStatusStrip build={build} />
      </QueryClientProvider>,
    )
    const spend = screen.getByTestId('spec-build-spend')
    expect(spend).toHaveTextContent('nothing measured yet of $25.00')
    expect(spend).not.toHaveTextContent('$0.00')
  })

  it('shows a mixed build as one ≈ figure against its cap', () => {
    const build = {
      id: 'build-1', state: 'running', driver: 'flow', level: 'reviewed', builders: [], reviewers: [], lead: null,
      budget_cap_usd: 25, spent_usd: 3.8, unpriced_turns: 0,
      spend: spendOf(claudePart(3.8), copilotPart(340), codexPart(CODEX_TOKENS, 2.05)),
      window_start: null, window_end: null, landing: 'main', stop_reason: null,
    } as unknown as SpecBuild
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BuildStatusStrip build={build} />
      </QueryClientProvider>,
    )
    expect(screen.getByTestId('spec-build-spend')).toHaveTextContent(/^≈ \$9\.25/)
  })
})

describe('the Activity ledger', () => {
  it('no-zero-anywhere: a task with no recorded spend shows a dash, never $0.00, 0 AI credits or 0 tokens', () => {
    const value: Ledger = {
      merges: [],
      spend: {
        total_usd: null, total_tokens: 0, worker_usd: 0, unpriced: 0, spend: spendOf(),
        by_day: [{ day: '2026-12-02', usd: null, worker_usd: 0, tokens: 0, spend: spendOf() }],
        by_agent: [],
        by_task: [{ task_id: 'task-a', task_title: 'Quiet task', usd: 0, tokens: 0, turns: 0, spend: spendOf() }],
      },
      divergences: [], messages: [], origins: { spec: 0, loop: 0, agent: 0, operator: 0 }, notices: [],
      totals: { merged: 0, integrations: 0, divergences: 0, open_divergences: 0, tasks: 1 },
    }
    ledger.current = value
    render(<ProjectLedger onOpenTask={vi.fn()} />)
    expect(screen.getByTestId('ledger-total-spend').textContent).toBe('—')
    expect(screen.getByTestId('ledger-spend-by-task')).toHaveTextContent('Quiet task')
    expect(document.body.textContent).not.toMatch(/\$0\.00|\b0 AI credits|\b0 tokens/)
  })
  it('layout-narrow: a partial Spent tile carries one mark, not the badge, takes the wide track, and its line says how many are unpriced', () => {
    const partial = { ...spendOf(copilotPart(340), codexPart(CODEX_TOKENS)), usd_micros: null, unpriced_turns: 605 }
    ledger.current = {
      merges: [],
      spend: { total_usd: null, total_tokens: 6_100_000, worker_usd: 0, unpriced: 605, spend: partial, by_day: [], by_agent: [], by_task: [] },
      divergences: [], messages: [], origins: { spec: 0, loop: 0, agent: 0, operator: 0 }, notices: [],
      totals: { merged: 0, integrations: 0, divergences: 0, open_divergences: 0, tasks: 0 },
    } as Ledger
    render(<ProjectLedger onOpenTask={vi.fn()} />)
    const tile = screen.getByTestId('ledger-total-spend')
    expect(tile.querySelector('.aw-spend-partial')).toBeNull()
    expect(tile.querySelector('.aw-spend-partial-mark')).not.toBeNull()
    expect(tile.parentElement).toHaveClass('aw-story-spend')
    expect(tile.parentElement).toHaveTextContent('605 unpriced')
  })
})
