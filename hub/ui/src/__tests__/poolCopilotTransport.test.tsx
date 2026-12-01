import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { AgentSettingsPage } from '@/components/agents/AgentSettingsPage'
import { PoolEditor } from '@/components/agents/pool/PoolEditor'
import type { AgentSummary } from '@/api/agents'
import type { AgentPoolEntry } from '@/api/agentPool'
import { MODEL_CATALOG_FIXTURE } from './support/modelCatalogFixture'

// `copilot-runs-through-its-sdk-with-a-context-window-you-choose`, criterion
// toggle-visible-on-runner-form (FR-1, D10). The app makes a runner from a pool entry's provider and
// model and has no runner form of its own, so a Copilot runner's transport is chosen on its entry in
// the profile's pool, the one place a Copilot runner is shown and edited.

const runnerMutate = vi.fn()

// Shaped as `GET /runners` serves them (`RunnerResponse`): `transport` is `acp` or `sdk` on a Copilot
// runner and null on any other.
const RUNNERS = [
  { id: 'r-claude', project_id: 'p', name: 'Claude Sonnet', cli: 'claude', model: 'claude-sonnet-5-5', transport: null, created_at: '', updated_at: '', model_unrecognised: false },
  { id: 'r-codex', project_id: 'p', name: 'Codex', cli: 'codex', model: null, transport: null, created_at: '', updated_at: '', model_unrecognised: false },
  { id: 'r-cop-acp', project_id: 'p', name: 'Copilot auto', cli: 'copilot', model: 'auto', transport: 'acp', created_at: '', updated_at: '', model_unrecognised: false },
  { id: 'r-cop-sdk', project_id: 'p', name: 'Copilot sonnet', cli: 'copilot', model: 'claude-sonnet-4.5', transport: 'sdk', created_at: '', updated_at: '', model_unrecognised: false },
]

vi.mock('@/api/runners', () => ({
  useUpdateRunner: () => ({ mutate: runnerMutate, isPending: false }),
  useRunners: () => ({ data: RUNNERS, isLoading: false }),
  useBindAgentModel: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
  useProviderLaunchability: () => ({ data: undefined }),
  useUpdateAgentWaiting: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
  MIN_WAITING_SECONDS: 10,
  MAX_WAITING_SECONDS: 600,
}))
vi.mock('@/api/charters', () => ({
  useCharters: () => ({ data: [], isLoading: false }),
  useBindAgentCharter: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
}))
vi.mock('@/api/modelCatalog', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/modelCatalog')>()
  return { ...actual, useModelCatalog: () => ({ data: MODEL_CATALOG_FIXTURE, isLoading: false }) }
})

let roster: AgentSummary[] = []
vi.mock('@/api/agents', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/agents')>()
  return {
    ...actual,
    useAgentSessions: () => ({ data: { sessions: [] }, isLoading: false }),
    useAgentLaunchability: () => ({ data: undefined }),
    useAgents: () => ({ data: roster, isLoading: false }),
    useUpdateAgentPool: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
  }
})

const entry = (id: string, runner: (typeof RUNNERS)[number], isDefault = false): AgentPoolEntry => ({
  id,
  runner_id: runner.id,
  runner_name: runner.name,
  cli: runner.cli as AgentPoolEntry['cli'],
  model: runner.model,
  effort: null,
  default: isDefault,
})

const POOL = [entry('e-claude', RUNNERS[0]!, true), entry('e-codex', RUNNERS[1]!), entry('e-acp', RUNNERS[2]!), entry('e-sdk', RUNNERS[3]!)]

const transportGroups = () => screen.queryAllByRole('radiogroup', { name: /^Transport for / })
const checked = (group: HTMLElement) => within(group).getByRole('radio', { checked: true }).textContent

describe("a Copilot entry's transport in the pool editor", () => {
  it('shows ACP and SDK on Copilot entries only, preset to each runner\'s saved transport', () => {
    render(
      <PoolEditor
        agentName="Dev"
        pool={POOL}
        catalog={MODEL_CATALOG_FIXTURE}
        onAdd={vi.fn()}
        onRemove={vi.fn()}
        onMakeDefault={vi.fn()}
        transports={{ 'r-cop-acp': 'acp', 'r-cop-sdk': 'sdk' }}
        onSetTransport={vi.fn()}
      />,
    )
    const groups = transportGroups()
    expect(groups).toHaveLength(2)
    for (const group of groups) {
      expect(within(group).getAllByRole('radio').map((option) => option.textContent)).toEqual(['ACP', 'SDK'])
    }
    expect(groups.map(checked)).toEqual(['ACP', 'SDK'])
    // The Claude and Codex rows carry no transport choice.
    const rows = screen.getAllByRole('listitem')
    expect(within(rows[0]!).queryByRole('radiogroup')).toBeNull()
    expect(within(rows[1]!).queryByRole('radiogroup')).toBeNull()
    expect(screen.getByTestId('pool-transport-note')).toHaveTextContent(/starts a new Copilot session/)
  })

  it('reads a Copilot runner it has no transport for as ACP, as a new runner is', () => {
    render(
      <PoolEditor agentName="Dev" pool={[entry('e-new', RUNNERS[2]!, true)]} catalog={MODEL_CATALOG_FIXTURE} onAdd={vi.fn()} onRemove={vi.fn()} onMakeDefault={vi.fn()} transports={{}} onSetTransport={vi.fn()} />,
    )
    expect(transportGroups().map(checked)).toEqual(['ACP'])
  })

  it('asks to save only a change, naming the entry and the transport chosen', () => {
    const onSetTransport = vi.fn()
    render(
      <PoolEditor agentName="Dev" pool={POOL} catalog={MODEL_CATALOG_FIXTURE} onAdd={vi.fn()} onRemove={vi.fn()} onMakeDefault={vi.fn()} transports={{ 'r-cop-acp': 'acp', 'r-cop-sdk': 'sdk' }} onSetTransport={onSetTransport} />,
    )
    const [acpGroup] = transportGroups()
    fireEvent.click(within(acpGroup!).getByRole('radio', { name: 'ACP' }))
    expect(onSetTransport).not.toHaveBeenCalled()
    fireEvent.click(within(acpGroup!).getByRole('radio', { name: 'SDK' }))
    expect(onSetTransport).toHaveBeenCalledWith(POOL[2], 'sdk')
  })

  it('shows no choice where nothing would save it', () => {
    render(<PoolEditor agentName="Dev" pool={POOL} catalog={MODEL_CATALOG_FIXTURE} onAdd={vi.fn()} onRemove={vi.fn()} onMakeDefault={vi.fn()} />)
    expect(transportGroups()).toHaveLength(0)
  })
})

describe("the profile's Models page saves the transport on the runner", () => {
  beforeEach(() => {
    runnerMutate.mockReset()
    roster = [{ name: 'Dev', status: 'idle', message_count: 0, active_task_count: 0, runner: 'copilot', runner_id: 'r-cop-acp', pool: POOL }]
  })

  function renderRunning() {
    return render(
      <QueryClientProvider client={new QueryClient()}>
        <AgentSettingsPage agent="Dev" section="running" />
      </QueryClientProvider>,
    )
  }

  it("presets each Copilot entry to its runner's saved transport, read from the runners", () => {
    renderRunning()
    expect(transportGroups().map(checked)).toEqual(['ACP', 'SDK'])
  })

  it('PATCHes the runner with the chosen transport, both ways', () => {
    renderRunning()
    const [acpGroup, sdkGroup] = transportGroups()
    fireEvent.click(within(acpGroup!).getByRole('radio', { name: 'SDK' }))
    fireEvent.click(within(sdkGroup!).getByRole('radio', { name: 'ACP' }))
    expect(runnerMutate.mock.calls.map((call) => call[0])).toEqual([
      { id: 'r-cop-acp', updates: { transport: 'sdk' } },
      { id: 'r-cop-sdk', updates: { transport: 'acp' } },
    ])
  })
})
