import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { chooseMenuOption } from './support/menuSelect'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useConfigStore } from '@/store/configStore'
import { AgentSettingsPage } from '@/components/agents/AgentSettingsPage'
import type { AgentSummary } from '@/api/agents'
import { MODEL_CATALOG_FIXTURE } from './support/modelCatalogFixture'

const thresholdMutate = vi.fn()
const modeMutate = vi.fn()
const grantMutate = vi.fn()
let roster: AgentSummary[] = []

vi.mock('@/api/runners', () => ({
  useUpdateRunner: () => ({ mutate: vi.fn(), isPending: false }),
  useRunners: () => ({ data: [], isLoading: false }),
  useBindAgentRunner: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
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

vi.mock('@/api/workspace', () => ({
  useAgentWorkspace: () => ({ data: undefined, isLoading: false }),
}))

vi.mock('@/api/modelCatalog', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/modelCatalog')>()
  return { ...actual, useModelCatalog: () => ({ data: MODEL_CATALOG_FIXTURE, isLoading: false }) }
})

// The profile's own checkpoints, newest first as the route returns them.
const listedFilters: Array<Record<string, unknown>> = []
vi.mock('@/api/checkpoints', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/checkpoints')>()
  const row = (id: string, title: string, created_at: string) => ({
    id, title, created_at, conversation_id: 'conv-7', agent: 'claude-1', trigger: 'operator', status: 'ready' as const,
    lineage_id: id, body: 'Body', covered_runs: [], files_changed: ['src/parser.ts'],
  })
  return {
    ...actual,
    useProjectCheckpoints: (filters: Record<string, unknown> = {}) => {
      listedFilters.push(filters)
      return {
        data: { checkpoints: [row('ckpt-2', 'Tighten the parser', '2026-11-22T12:00:00Z'), row('ckpt-1', 'First pass', '2026-11-21T12:00:00Z')], lineage: null },
        isLoading: false, error: null, refetch: () => {},
      }
    },
    useCheckpointNotes: () => ({ data: { notes: [] }, error: null, refetch: () => {} }),
  }
})

/** The project's saved threshold, which an agent with no override of its own inherits (D10). */
/** `null` stands for a project settings read that failed. */
let projectThreshold: { checkpoint_mode?: string; checkpoint_threshold_mode: 'percent' | 'tokens' | null; checkpoint_threshold_value: number | null } | null = {
  checkpoint_mode: 'offered',
  checkpoint_threshold_mode: 'percent',
  checkpoint_threshold_value: 90,
}

vi.mock('@/api/projects', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/projects')>()
  return {
    ...actual,
    useProjectSettings: () =>
      projectThreshold === null
        ? { data: undefined, isLoading: false, isError: true }
        : { data: projectThreshold, isLoading: false, isError: false },
  }
})

vi.mock('@/api/agents', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/agents')>()
  return {
    ...actual,
    useAgentSessions: () => ({ data: { sessions: [] }, isLoading: false }),
    useAgentLaunchability: () => ({ data: undefined }),
    useAgents: () => ({ data: roster, isLoading: false }),
    useArchiveAgent: () => ({ mutate: vi.fn(), isPending: false, error: null }),
    useUpdateAgentDescription: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useUpdateAgentReachGrants: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useUpdateAgentPermissionDefault: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useUpdateAgentCheckpointOverride: () => ({
      mutate: thresholdMutate, isPending: false, isError: false,
    }),
    useUpdateAgentCheckpointMode: () => ({ mutate: modeMutate, isPending: false, isError: false }),
    useUpdateAgentGrant: () => ({ mutate: grantMutate, isPending: false, isError: false }),
  }
})

/** `checkpoint_compaction_percent` lands at task 3.4 (design D10) -- not yet a field on
 *  `AgentSummary`. Widened locally so fixtures can carry it ahead of that task without weakening
 *  the real type signature everywhere else in this file. */
type AgentWithCompaction = AgentSummary & { checkpoint_compaction_percent?: number | null }

function agent(overrides: Partial<AgentWithCompaction> = {}): AgentSummary {
  return {
    name: 'claude-1',
    status: 'idle',
    message_count: 0,
    active_task_count: 0,
    runner: 'claude',
    ...overrides,
  } as unknown as AgentSummary
}

describe('per-agent checkpoint policy', () => {
  beforeEach(() => {
    thresholdMutate.mockReset()
    modeMutate.mockReset()
    grantMutate.mockReset()
    roster = [agent()]
  })

  // The Checkpoints tab is gone (leaner-navigation FR-9): a profile's checkpoints are listed and
  // read on its own page, with a way back to the list, and nothing navigates.
  it('profile-checkpoints-list: lists its checkpoints, opens one in place, and goes back (FR-9)', () => {
    useConfigStore.setState({ selectedProjectId: 'proj-test' })
    window.history.replaceState(null, '', '/?project=proj-test&tab=profiles&profile=claude-1&section=checkpoints')
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(listedFilters).toContainEqual({ agent: 'claude-1' })
    expect(screen.queryByTestId('agent-checkpoints-link')).toBeNull()
    expect(screen.getByText('Its checkpoints · 2')).toBeInTheDocument()
    const list = screen.getByTestId('checkpoints-list')
    fireEvent.click(within(list).getByText('Tighten the parser'))
    expect(screen.getByTestId('checkpoints-panel')).toHaveAttribute('data-view', 'detail')
    expect(screen.getByTestId('checkpoint-detail-title')).toHaveTextContent('Tighten the parser')
    expect(screen.getByTestId('checkpoint-files')).toHaveTextContent('src/parser.ts')
    fireEvent.click(screen.getByText('All checkpoints'))
    expect(screen.getByTestId('checkpoints-list')).toBeInTheDocument()
    expect(window.location.search).toBe('?project=proj-test&tab=profiles&profile=claude-1&section=checkpoints')
  })

  it('names the project’s mode when the agent has none of its own (ac-unset-shows-project)', () => {
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(screen.getByRole('button', { name: 'Checkpoints for claude-1' })).toHaveTextContent('The project’s (Offer me one)')
    expect(screen.getByLabelText('Checkpoint at')).toHaveValue('')
    expect(screen.getByText(/The project’s: 90%/)).toBeInTheDocument()
  })

  it('choosing Off writes once, and the reset hands the mode back to the project', async () => {
    const user = userEvent.setup()
    const view = render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    await chooseMenuOption(user, 'Checkpoints for claude-1', /^Off(?!er)/)
    expect(modeMutate).toHaveBeenCalledTimes(1)
    expect(modeMutate).toHaveBeenCalledWith({ agent: 'claude-1', mode: 'off' }, expect.any(Object))
    view.unmount()

    roster = [agent({ checkpoint_mode: 'off' })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    const row = screen.getByRole('button', { name: 'Checkpoints for claude-1' }).closest('.aw-settings-row') as HTMLElement
    fireEvent.click(within(row).getByRole('button', { name: /^Reset to / }))
    expect(modeMutate).toHaveBeenLastCalledWith({ agent: 'claude-1', mode: null }, expect.any(Object))
    // Turning it off says nothing about the threshold, so nothing was submitted for it.
    expect(thresholdMutate).not.toHaveBeenCalled()
  })

  it('submits a token threshold in canonical units, entered in thousands', async () => {
    const user = userEvent.setup()
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    await user.click(screen.getByRole('radio', { name: 'K tokens' }))
    const input = screen.getByLabelText('Checkpoint at')
    fireEvent.change(input, { target: { value: '120' } })
    fireEvent.blur(input)

    expect(thresholdMutate).toHaveBeenCalledTimes(1)
    expect(thresholdMutate).toHaveBeenCalledWith({ agent: 'claude-1', mode: 'tokens', value: 120_000, notes: null }, expect.any(Object))
  })

  it('clears the whole override when the value is emptied, never half of it', () => {
    // An override that kept its mode while losing its value would be a number in a unit nobody
    // chose — the Hub refuses it, and the control must not be able to ask.
    roster = [agent({ checkpoint_threshold_mode: 'percent', checkpoint_threshold_value: 60 })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    const input = screen.getByLabelText('Checkpoint at')
    fireEvent.change(input, { target: { value: '' } })
    fireEvent.blur(input)

    expect(thresholdMutate).toHaveBeenCalledWith(
      expect.objectContaining({ value: null, mode: null, notes: null }),
      expect.any(Object),
    )
  })
})

describe('per-agent access grants', () => {
  beforeEach(() => {
    grantMutate.mockReset()
    roster = [agent()]
  })

  it('shows both grants closed by default', () => {
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="permissions" /></QueryClientProvider>)
    expect(screen.getByLabelText(/Read other profiles’ checkpoints for claude-1/)).not.toBeChecked()
    expect(screen.getByLabelText(/Recall what a checkpoint cites for claude-1/)).not.toBeChecked()
    // Recall only reaches what a checkpoint it can read cites, so it waits for that grant.
    expect(screen.getByLabelText(/Recall what a checkpoint cites for claude-1/)).toBeDisabled()
  })

  it('grants each one separately', () => {
    // The whole reason there are two: a peer allowed to see what was concluded is not thereby
    // allowed to read everything that agent's tools ever printed.
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="permissions" /></QueryClientProvider>)
    fireEvent.click(screen.getByLabelText(/Read other profiles’ checkpoints for claude-1/))

    expect(grantMutate).toHaveBeenCalledWith(
      { agent: 'claude-1', grant: 'can_read_checkpoints', enabled: true },
      expect.anything(),
    )
    expect(grantMutate).toHaveBeenCalledTimes(1)
  })

  it('reflects a grant that is already open', () => {
    roster = [agent({ can_read_checkpoints: true })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="permissions" /></QueryClientProvider>)
    expect(screen.getByLabelText(/Read other profiles’ checkpoints for claude-1/)).toBeChecked()
    expect(screen.getByLabelText(/Recall what a checkpoint cites for claude-1/)).not.toBeChecked()
    expect(screen.getByLabelText(/Recall what a checkpoint cites for claude-1/)).toBeEnabled()
  })

  it('closes recall with the read grant it depends on', () => {
    roster = [agent({ can_read_checkpoints: true, can_recall: true })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="permissions" /></QueryClientProvider>)
    fireEvent.click(screen.getByLabelText(/Read other profiles’ checkpoints for claude-1/))
    expect(grantMutate).toHaveBeenCalledWith({ agent: 'claude-1', grant: 'can_read_checkpoints', enabled: false }, expect.anything())
    expect(grantMutate).toHaveBeenCalledWith({ agent: 'claude-1', grant: 'can_recall', enabled: false }, expect.anything())
  })

  it('states the read grant reaches every conversation, and does not claim a bound nothing sets', () => {
    // F235: the grant is all-or-nothing across the project. Nothing can restrict a checkpoint's
    // own visibility, so the hint must not suggest one exists.
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="permissions" /></QueryClientProvider>)
    expect(screen.getByText(/every thread in this project/)).toBeInTheDocument()
    expect(screen.queryByText(/visibility/)).not.toBeInTheDocument()
  })
})

/**
 * Separate from the checkpoint grants above, deliberately.
 *
 * Those widen what an agent may read; this decides whether work is allowed to merge. The column
 * has existed since migration 0068 with no schema, no route and no control, so
 * `requirement_evidence.may_accept` refused every agent in every project — a capability enforced
 * everywhere and grantable nowhere.
 */
describe('evidence acceptance grant', () => {
  beforeEach(() => {
    grantMutate.mockReset()
    roster = [agent()]
  })

  it('is closed by default, because it is authority over what ships', () => {
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="permissions" /></QueryClientProvider>)
    expect(screen.getByLabelText(/Accept evidence for claude-1/)).not.toBeChecked()
  })

  it('is granted on its own, without touching the checkpoint grants', () => {
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="permissions" /></QueryClientProvider>)
    fireEvent.click(screen.getByLabelText(/Accept evidence for claude-1/))
    expect(grantMutate).toHaveBeenCalledWith(
      { agent: 'claude-1', grant: 'can_accept_evidence', enabled: true },
      expect.anything(),
    )
    expect(grantMutate).toHaveBeenCalledTimes(1)
  })

  it('reflects a grant that is already open', () => {
    roster = [agent({ can_accept_evidence: true })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="permissions" /></QueryClientProvider>)
    expect(screen.getByLabelText(/Accept evidence for claude-1/)).toBeChecked()
  })

  it('says what it does not confer', () => {
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="permissions" /></QueryClientProvider>)
    expect(screen.getByText(/cannot accept its own/)).toBeInTheDocument()
  })
})

/**
 * Task 1.18(b), design D10 ("Thresholds derived from the compaction point") and review finding 5.
 *
 * `checkpoint_compaction_percent` does not exist on `AgentSummary` yet (lands task 3.4), and none
 * of these notices are built yet (`resolve_policy`'s new fields land earlier in the group; the UI
 * lines themselves are this task's own work, not yet written in `CheckpointOverrideSetting`). Every
 * assertion below is expected to fail today -- confirming the gap, not a crash -- through
 * `queryByText`, so a missing node reads as "expected null to be in the document" rather than an
 * uncaught `getByText` throw.
 */
describe('checkpoint ceiling notices (task 1.18(b), design D10)', () => {
  beforeEach(() => {
    thresholdMutate.mockReset()
    modeMutate.mockReset()
    grantMutate.mockReset()
    projectThreshold = { checkpoint_mode: 'offered', checkpoint_threshold_mode: null, checkpoint_threshold_value: null }
  })

  it('says so when the inherited project threshold could not be read', () => {
    projectThreshold = null
    roster = [agent({ checkpoint_compaction_percent: 95 })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(screen.queryByText(/project’s threshold could not be read/)).toBeInTheDocument()
  })

  it('an agent with no override is judged against the project threshold it inherits (task 6.3)', () => {
    projectThreshold = { checkpoint_threshold_mode: 'percent', checkpoint_threshold_value: 96 }
    roster = [agent({ checkpoint_compaction_percent: 95 })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(screen.queryByText(/threshold of 96% is lowered to 92%/)).toBeInTheDocument()
  })

  it('names the runner\'s own compaction point for a Copilot-bound agent with no configured threshold', () => {
    roster = [agent({ checkpoint_compaction_percent: 80 })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(screen.queryByText(/compacts at about 80%/)).toBeInTheDocument()
    expect(screen.queryByText(/fires by 77% at the latest/)).toBeInTheDocument()
  })

  it('shows no compaction-point line for an agent at the C=95 default', () => {
    roster = [agent({ checkpoint_compaction_percent: 95 })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(screen.queryByText(/compacts at about/)).not.toBeInTheDocument()
  })

  it('shows no compaction-point line for an agent with no bound runner (null compaction percent)', () => {
    roster = [agent({ checkpoint_compaction_percent: null })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(screen.queryByText(/compacts at about/)).not.toBeInTheDocument()
  })

  it('review finding 5: a 96% override past the C=95 final warning says it is lowered to 92%', () => {
    roster = [agent({
      checkpoint_compaction_percent: 95,
      checkpoint_threshold_mode: 'percent',
      checkpoint_threshold_value: 96,
    })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(screen.queryByText(/lowered to 92%/)).toBeInTheDocument()
    expect(screen.queryByText(/Claude compacts at about 95%/)).toBeInTheDocument()
  })

  it('a 92% override at the final warning itself is not reported as lowered', () => {
    roster = [agent({
      checkpoint_compaction_percent: 95,
      checkpoint_threshold_mode: 'percent',
      checkpoint_threshold_value: 92,
    })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(screen.queryByText(/lowered to 92%/)).not.toBeInTheDocument()
  })

  it('Q7 decided (b): a 95% override past the ceiling is also reported as lowered to 92%', () => {
    roster = [agent({
      checkpoint_compaction_percent: 95,
      checkpoint_threshold_mode: 'percent',
      checkpoint_threshold_value: 95,
    })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(screen.queryByText(/lowered to 92%/)).toBeInTheDocument()
  })

  it('a token override on a Copilot-bound agent reports the token-or-percent ceiling', () => {
    roster = [agent({
      checkpoint_compaction_percent: 80,
      checkpoint_threshold_mode: 'tokens',
      checkpoint_threshold_value: 150_000,
    })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(
      screen.queryByText(/fires at 150000 tokens or at 77% of its window/),
    ).toBeInTheDocument()
  })

  it('a Claude token override is not given a ceiling line -- its token threshold is not lowered', () => {
    roster = [agent({
      checkpoint_compaction_percent: 95,
      checkpoint_threshold_mode: 'tokens',
      checkpoint_threshold_value: 150_000,
    })]
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude-1" section="checkpoints" /></QueryClientProvider>)
    expect(screen.queryByText(/fires at 150000 tokens/)).not.toBeInTheDocument()
  })
})
