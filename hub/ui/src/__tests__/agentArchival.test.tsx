import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { AgentSettingsPage } from '@/components/agents/AgentSettingsPage'
import type { AgentSummary } from '@/api/agents'
import { ApiError } from '@/api/client'
import { MODEL_CATALOG_FIXTURE } from './support/modelCatalogFixture'

const archiveMutate = vi.fn()
let archiveError: unknown = null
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

vi.mock('@/api/agents', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/agents')>()
  return {
    ...actual,
    useAgentSessions: () => ({ data: { sessions: [] }, isLoading: false }),
    useAgentLaunchability: () => ({ data: undefined }),
    useUpdateAgentReachGrants: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useUpdateAgentPermissionDefault: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useAgents: () => ({ data: roster, isLoading: false }),
    useArchiveAgent: () => ({ mutate: archiveMutate, isPending: false, error: archiveError }),
    useUpdateAgentDescription: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
  }
})

function agent(overrides: Partial<AgentSummary> = {}): AgentSummary {
  return {
    name: 'codex-1',
    status: 'idle',
    message_count: 0,
    active_task_count: 0,
    lifecycle: 'open',
    ...overrides,
  }
}

function renderIdentity(summary: AgentSummary) {
  roster = [summary]
  return render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent={summary.name} section="agent" /></QueryClientProvider>)
}

vi.mock('@/api/modelCatalog', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/modelCatalog')>()
  return { ...actual, useModelCatalog: () => ({ data: MODEL_CATALOG_FIXTURE, isLoading: false }) }
})

describe('an agent is archived, never deleted', () => {
  beforeEach(() => {
    archiveMutate.mockClear()
    archiveError = null
  })

  it('offers archiving, and no way at all to delete', async () => {
    const user = userEvent.setup()
    renderIdentity(agent())

    const toggle = screen.getByTestId('agent-archive-toggle')
    expect(toggle).toHaveTextContent('Archive…')
    // The absence is the requirement: there is no delete, and the copy says why.
    expect(screen.queryByRole('button', { name: /delete/i })).not.toBeInTheDocument()
    expect(screen.getByText(/A profile is never deleted: its name is the attribution/)).toBeInTheDocument()

    // Asked first; nothing is archived by the first click.
    await user.click(toggle)
    expect(archiveMutate).not.toHaveBeenCalled()
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Archive codex-1' }))
    expect(archiveMutate).toHaveBeenCalledWith({ agent: 'codex-1', archived: true }, expect.anything())
  })

  it('offers the way back once archived', async () => {
    const user = userEvent.setup()
    renderIdentity(agent({ lifecycle: 'archived' }))

    const toggle = screen.getByTestId('agent-archive-toggle')
    expect(toggle).toHaveTextContent('Unarchive codex-1')

    await user.click(toggle)
    expect(archiveMutate).toHaveBeenCalledWith({ agent: 'codex-1', archived: false }, expect.anything())
  })

  it('shows a refusal as the reason it was refused, not as a generic failure', async () => {
    // Archiving is refused rather than resolved while a run is in progress, so the message the
    // server sends is the operator's next instruction and has to survive to the screen.
    archiveError = new ApiError(409, 'codex-1 has a run in progress. Wait for it to finish, or stop it first.')
    renderIdentity(agent())

    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent(/run in progress/i),
    )
  })

  it('offers to discard only the named queued entries and says the loss is permanent', async () => {
    const user = userEvent.setup()
    archiveError = new ApiError(409, JSON.stringify({
      detail: {
        message:
          'codex-1 has 2 queued messages, and nothing delivers to an archived agent, so archiving '
          + 'it now would strand them. Bind a runner so it can deliver them, or discard them to '
          + 'archive the agent now.',
        blocking_queue_entry_count: 2,
        blocking_queue_entry_ids: ['queue-1', 'queue-2'],
      },
    }))
    renderIdentity(agent())

    const remedy = await screen.findByRole('button', { name: /discard 2 queued messages and archive/i })
    expect(remedy).toHaveTextContent(/cannot be undone/i)
    await user.click(remedy)

    expect(archiveMutate).toHaveBeenCalledWith(
      { agent: 'codex-1', archived: true, discardQueueEntryIds: ['queue-1', 'queue-2'] },
      expect.anything(),
    )
  })
})
