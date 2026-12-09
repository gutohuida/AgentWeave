import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { OverviewClassicScreen as OverviewScreen } from '@/components/overview/OverviewClassicScreen'
import type { AgentSummary } from '@/api/agents'
// @ts-expect-error Vitest runs in Node; the browser bundle never includes this test.
import { readFileSync } from 'node:fs'

// The Overview reads main notices and next-slice offers (`amendments-main-watch-and-the-next-slice`).
const mainNotices: unknown[] = []
const nextSliceOffers: unknown[] = []
const markSeenMutate = vi.fn()
const takeOfferMutate = vi.fn()
const declineOfferMutate = vi.fn()
vi.mock('@/api/checkNotices', () => ({ useCheckNotices: () => ({ data: [], error: null, refetch: () => {} }) }))
vi.mock('@/api/reopeningWarnings', () => ({
  useReopeningWarnings: () => ({ data: [], error: null }),
  useStopReopenedBuild: () => ({ mutate: vi.fn(), isPending: false }),
  useDismissReopeningWarning: () => ({ mutate: vi.fn(), isPending: false }),
}))
vi.mock('@/api/mainNotices', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/mainNotices')>()),
  useOpenMainNotices: () => ({ data: mainNotices, error: null }),
  useMarkMainNoticeSeen: () => ({ mutate: markSeenMutate }),
}))
vi.mock('@/api/nextSlice', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/nextSlice')>()),
  useNextSliceOffers: () => ({ data: nextSliceOffers, error: null }),
  useTakeNextSliceOffer: () => ({ mutate: takeOfferMutate }),
  useDeclineNextSliceOffer: () => ({ mutate: declineOfferMutate }),
}))

/** The Overview's agent list (formerly the agent health grid; re-targeted to the wired
 *  `OverviewScreen` in ui-finesse). Identity colour is on the dot, state is on the row's words. */

const agents: AgentSummary[] = [
  { name: 'claude-stalled', status: 'stalled', message_count: 1, active_task_count: 0, runner_id: 'r1' },
  { name: 'claude-idle', status: 'idle', message_count: 1, active_task_count: 0, runner_id: 'r1' },
  { name: 'claude-running', status: 'running', message_count: 1, active_task_count: 0, runner_id: 'r1' },
]

vi.mock('@/api/agents', () => ({
  useAgents: () => ({ data: agents, isLoading: false }),
}))
vi.mock('@/components/overview/ProjectSetupList', () => ({ ProjectSetupList: () => null }))
vi.mock('@/api/questions', () => ({
  useQuestions: () => ({ data: [] }),
  useAnswerQuestion: () => ({ mutate: vi.fn() }),
  useDeclineQuestion: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false }),
}))
vi.mock('@/api/tasks', () => ({
  useTasks: () => ({ data: { tasks: [], total: 0, has_more: false } }),
  useUpdateTask: () => ({ mutate: vi.fn() }),
  useRetryIntegration: () => ({ mutate: vi.fn(), isPending: false }),
}))
vi.mock('@/api/agentChat', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/agentChat')>()
  return { ...actual, useProjectConversations: () => ({ data: { conversations: [] } }) }
})
vi.mock('@/api/ledger', () => ({ useProjectLedger: () => ({ data: undefined }) }))
vi.mock('@/api/queue', () => ({ useQueueStatuses: () => [] }))
vi.mock('@/api/stalls', () => ({ useOpenStalls: () => ({ data: [] }), useEndStall: () => ({ mutate: vi.fn() }) }))
vi.mock('@/api/knownFailing', () => ({ useKnownFailing: () => ({ data: null }), useDisturbedRuns: () => ({ data: [] }), useClearStableFixTasks: () => ({ mutate: () => {}, isPending: false, data: undefined, error: null }) }))
vi.mock('@/api/quarantine', () => ({ useQuarantine: () => ({ data: null }), useSetNeverQuarantine: () => ({ mutate: () => {}, isPending: false, error: null }), useRemoveNeverQuarantine: () => ({ mutate: () => {}, isPending: false, error: null }) }))
vi.mock('@/api/accounting', () => ({ useAccounting: () => ({ data: undefined }) }))
vi.mock('@/components/overview/AgentPostureChips', () => ({
  AgentPostureChips: ({ agent }: { agent: AgentSummary }) => <div data-testid={`posture-${agent.name}`} />,
}))

const rowFor = (name: string) => screen.getByTestId(`agent-card-${name}`).querySelector('.aw-ovp-row') as HTMLElement
const statusOf = (name: string) => rowFor(name).querySelector('.aw-ovp-status') as HTMLElement

const profilesCss = readFileSync('src/styles/overview-profiles.css', 'utf8')

describe('Gap 6 — the Overview agent list', () => {
  it('says each state in a word, with a mark of its own, and offers no Failed state', () => {
    render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(rowFor('claude-stalled').dataset.state).toBe('stalled')
    expect(rowFor('claude-idle').dataset.state).toBe('idle')
    expect(rowFor('claude-running').dataset.state).toBe('running')
    expect(statusOf('claude-stalled')).toHaveTextContent('Stalled')
    expect(statusOf('claude-idle')).toHaveTextContent('Idle')
    expect(statusOf('claude-running')).toHaveTextContent('Working')
    // Stalled carries an icon, so it reads apart from idle in greyscale (P21).
    expect(statusOf('claude-stalled').querySelector('svg')).not.toBeNull()
    expect(statusOf('claude-idle').querySelector('svg')).toBeNull()
    expect(screen.queryByText('Failed')).toBeNull()
    expect(profilesCss).toMatch(/\[data-state="stalled"\] \.aw-ovp-status-icon[^}]*var\(--amber\)/)
  })

  it('only pulses the mark for a running agent, not a stalled one', () => {
    render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(statusOf('claude-running').querySelector('.aw-ovp-status-mark')).not.toBeNull()
    expect(statusOf('claude-stalled').querySelector('.aw-ovp-status-mark')).toBeNull()
    expect(profilesCss).toMatch(/data-state="running"\] \.aw-ovp-status-mark[^}]*animation/)
  })

  it('gives each agent row a status-bearing accessible name', () => {
    render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(document.querySelector('button[aria-label="Open claude-stalled, Stalled"]')).not.toBeNull()
    expect(document.querySelector('button[aria-label="Open claude-running, Working"]')).not.toBeNull()
  })

  // the-settings-that-gate-collaboration-are-on-the-project-page FR-1, FR-4.
  it('reaches questions and permission decisions with no question open (F636)', () => {
    const onNavigate = vi.fn()
    render(<OverviewScreen onNavigate={onNavigate} />)
    fireEvent.click(screen.getByTestId('overview-questions-link'))
    expect(onNavigate).toHaveBeenCalledWith('questions')
  })

  it("puts each agent's posture beside its row, outside the button that opens the agent", () => {
    const onNavigate = vi.fn()
    render(<OverviewScreen onNavigate={onNavigate} />)
    const posture = screen.getByTestId('posture-claude-idle')
    expect(posture.closest('button')).toBeNull()
    expect(posture.closest('[data-testid="agent-card-claude-idle"]')).not.toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Open claude-idle, Idle' }))
    expect(onNavigate).toHaveBeenCalledWith('agent:claude-idle')
  })
})
