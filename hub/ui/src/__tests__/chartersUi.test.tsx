import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ChartersSection as ChartersPage } from '@/components/settings/sections/ChartersSection'
import { AgentSettingsPage } from '@/components/agents/AgentSettingsPage'
import { MODEL_CATALOG_FIXTURE } from './support/modelCatalogFixture'
import { chooseMenuOption } from './support/menuSelect'

const createMutate = vi.fn()
const bindMutate = vi.fn()
let chartersError: Error | null = null
let agentsError: Error | null = null

vi.mock('@/api/charters', () => ({
  useCharters: () => chartersError ? { data: undefined, isLoading: false, error: chartersError, refetch: vi.fn() } : ({
    data: [
      {
        id: 'charter-one',
        project_id: 'proj-test',
        name: 'Release Guardian',
        content: 'Verify every release.',
        created_at: '2026-08-03T00:00:00Z',
        updated_at: '2026-08-03T00:00:00Z',
      },
      {
        id: 'charter-two',
        project_id: 'proj-test',
        name: 'Incident Commander',
        content: 'Coordinate incidents.',
        created_at: '2026-08-03T00:00:00Z',
        updated_at: '2026-08-03T00:00:00Z',
      },
    ],
    isLoading: false,
  }),
  useCreateCharter: () => ({ mutate: createMutate, isPending: false }),
  useUpdateCharter: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteCharter: () => ({ mutate: vi.fn(), isPending: false }),
  useBindAgentCharter: () => ({ mutate: bindMutate, isPending: false, isError: false }),
}))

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

vi.mock('@/api/agents', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/agents')>()
  return {
    ...actual,
    useAgentSessions: () => ({ data: { sessions: [] }, isLoading: false }),
    useAgentLaunchability: () => ({ data: undefined }),
    useUpdateAgentReachGrants: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useUpdateAgentPermissionDefault: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useAgents: () => ({
      data: agentsError ? undefined : [
        { name: 'claude', status: 'idle', message_count: 0, active_task_count: 0, charter_id: 'charter-two' },
      ],
      isLoading: false,
      error: agentsError,
    }),
  }
})

vi.mock('@/api/modelCatalog', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/modelCatalog')>()
  return { ...actual, useModelCatalog: () => ({ data: MODEL_CATALOG_FIXTURE, isLoading: false }) }
})

describe('charter management UI', () => {
  beforeEach(() => {
    createMutate.mockReset()
    bindMutate.mockReset()
    chartersError = null
    agentsError = null
  })

  it('says the charters could not be read, rather than waiting on a skeleton', () => {
    chartersError = new Error('500')
    render(<ChartersPage />)
    expect(screen.queryByLabelText('Loading charters')).toBeNull()
    expect(screen.getByRole('alert')).toHaveTextContent('The charters could not be read.')
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument()
  })

  it('warns that a charter shown unbound may be bound when the roster cannot be read', () => {
    agentsError = new Error('500')
    render(<ChartersPage />)
    expect(screen.getByTestId('charters-bound-error')).toHaveTextContent('Which profiles hold each charter could not be read.')
  })

  it('lists charters and submits custom authored content', async () => {
    const user = userEvent.setup()
    render(<ChartersPage />)

    expect(screen.getByText('Release Guardian')).toBeInTheDocument()
    expect(screen.getByText('Verify every release.')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'New charter' }))
    await user.type(screen.getByLabelText('Charter name'), 'Incident Commander')
    await user.type(screen.getByLabelText('Charter content'), 'Coordinate incident response.')
    await user.click(screen.getByRole('button', { name: 'Save' }))

    expect(createMutate).toHaveBeenCalledWith(
      { name: 'Incident Commander', content: 'Coordinate incident response.' },
      expect.any(Object),
    )
  })

  it('puts focus on the Name input when the form opens, and returns it to the opener on Escape (task 1.9)', async () => {
    const user = userEvent.setup()
    render(<ChartersPage />)

    const trigger = screen.getByRole('button', { name: 'New charter' })
    trigger.focus()
    await user.click(trigger)

    expect(screen.getByLabelText('Charter name')).toHaveFocus()

    fireEvent.keyDown(document, { key: 'Escape' })

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
  })

  it('reassigns a charter from the agent settings page', async () => {
    const user = userEvent.setup()
    render(<QueryClientProvider client={new QueryClient()}><AgentSettingsPage agent="claude" section="agent" /></QueryClientProvider>)

    await chooseMenuOption(user, 'Charter for claude', /Release Guardian/)
    expect(bindMutate).toHaveBeenCalledWith({ agent: 'claude', charterId: 'charter-one' }, expect.any(Object))
  })

})
