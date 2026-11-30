import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi, beforeAll } from 'vitest'
import { loadAllScreens } from '@/lib/lazyScreens'
import { useConfigStore } from '@/store/configStore'

vi.mock('@/api/reopeningWarnings', () => ({
  useReopeningWarnings: () => ({ data: [], error: null }),
  useStopReopenedBuild: () => ({ mutate: vi.fn(), isPending: false }),
  useDismissReopeningWarning: () => ({ mutate: vi.fn(), isPending: false }),
}))
vi.mock('@/hooks/useSSE', () => ({
  // The rail's live dot reads this; a whole-module mock has to carry it or Sidebar throws.
  useSSEConnectionState: () => 'open',
  useSSE: () => {},
  getBufferedEvents: () => [],
  cancelReconnect: () => {},
  // The Running list's build reads re-read finished builds after a reconnect.
  onSseReconnect: () => () => {},
  __resetSSEStateForTest: () => {},
}))

vi.mock('@/api/agents', () => ({
  useAgents: () => ({
    data: [{
      name: 'claude', status: 'idle', message_count: 0, active_task_count: 0, color_index: 2,
    }],
    isLoading: false,
  }),
}))
// The rail lists the operator's threads (profiles-threads-and-builds-everywhere FR-1): one for
// claude, so a thread row opens its profile's conversation.
vi.mock('@/api/agentChat', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/agentChat')>()
  const thread = (id: string, agent: string) => ({
    id, agent, provider_session_id: null, lifecycle: 'open', title: `Thread ${id}`,
    title_set_by_operator: false, origin: 'operator', attention: 'idle',
    created_at: '2026-11-20T08:00:00Z', updated_at: '2026-11-20T08:00:00Z', operator_thread: true,
  })
  const page = { conversations: [thread('conv-1', 'claude')], archived_count: 0 }
  return {
    ...actual,
    useOperatorThreads: (_projectId: string, lifecycle = 'open') => ({
      data: lifecycle === 'open' ? page : undefined, isError: false, refetch: () => {},
    }),
  }
})

vi.mock('@/api/projects', () => ({
  useProjects: () => ({
    data: [{
      id: 'proj-test', name: 'AgentWeave', working_directory: 'C:/work/AgentWeave',
      path_display: 'C:/work/AgentWeave', directory_state: 'available', last_opened_at: null,
      last_seen_at: null, hop_budget: 20, turn_delivery_cap: 20, agent_budget: 10,
      token_budget: null, allow_agent_jobs: true,
      agents: [{ id: 'agent-claude', name: 'claude', color_index: 2, status: 'idle', last_seen: null }],
    }],
    isLoading: false,
  }),
  fetchProjectSummaries: vi.fn(async () => [{ id: 'proj-test' }]),
  useOpenProject: () => ({ mutate: vi.fn(), reset: vi.fn(), error: null, isPending: false }),
  useCreateProject: () => ({ mutate: vi.fn(), reset: vi.fn(), error: null, isPending: false }),
  useUpdateProjectSettings: () => ({ mutate: vi.fn(), error: null, isPending: false }),
  useRelocateProject: () => ({ mutate: vi.fn(), error: null, isPending: false }),
  useRepositoryPreview: () => ({ data: undefined, error: null, refetch: vi.fn() }),
  useMakeRepository: () => ({ mutate: vi.fn(), reset: vi.fn(), isPending: false, error: null }),
}))
vi.mock('@/api/status', () => ({
  useStatus: () => ({ data: { project_id: 'proj-test', project_name: 'AgentWeave' } }),
  useSessionSync: () => ({ data: undefined }),
}))
vi.mock('@/api/questions', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/questions')>()),
  useQuestions: () => ({ data: [] }),
  useDeclineQuestion: () => ({ mutate: vi.fn(), isPending: false }),
}))

vi.mock('@/components/overview/OverviewScreen', () => ({
  OverviewScreen: ({ onNavigate }: { onNavigate: (destination: string) => void }) => (
    <div data-testid="project-overview">
      <button onClick={() => onNavigate('agent:claude')}>Open claude from overview</button>
    </div>
  ),
}))
vi.mock('@/components/agents/AgentOutputPanel', () => ({
  AgentOutputPanel: ({ agent, onBackToProject }: {
    agent: { name: string }
    onBackToProject: () => void
  }) => (
    <div data-testid="agent-conversation">
      <header data-testid="conversation-header">
        <button onClick={onBackToProject}>Back to project</button>
        <span>{agent.name}</span>
      </header>
    </div>
  ),
}))

vi.mock('@/components/tasks/TasksScreen', () => ({ TasksScreen: () => <div /> }))
vi.mock('@/components/questions/QuestionsPanel', () => ({ QuestionsPanel: () => <div /> }))
vi.mock('@/components/jobs/JobsScreen', () => ({ JobsScreen: () => <div /> }))
vi.mock('@/components/settings/ProjectSettingsScreen', () => ({ ProjectSettingsScreen: () => <div /> }))
vi.mock('@/components/spec/SpecPage', () => ({ SpecPage: () => <div /> }))
vi.mock('@/components/layout/SetupModal', () => ({ SetupModal: () => null }))

import App from '@/App'

function withClient(node: ReactNode) {
  return (
    <QueryClientProvider client={new QueryClient()}>
      {node}
    </QueryClientProvider>
  )
}

// The screens App opens on demand (`lazyScreens`) are loaded first, as `prefetchScreens` does in
// the app once it is idle, so a click renders its screen at once, as the assertions expect.
beforeAll(() => loadAllScreens(), 90000)

describe('phase 1 conversation-first shell', () => {
  beforeEach(() => {
    cleanup()
    window.history.pushState(null, '', '/')
    useConfigStore.setState({
      apiKey: 'aw_live_TESTKEY',
      selectedProjectId: 'proj-test',
      isConfigured: true,
      bootstrapState: 'ready',
      mode: 'light',
    })
  })

  it('keeps project-name navigation separate from expansion', () => {
    render(withClient(<App />))
    expect(screen.getByTestId('project-overview')).toBeInTheDocument()
    // The thread's edge takes its profile's colour (claude's color_index is 2).
    expect(screen.getByTestId('rail-thread-conv-1-edge').style.background).toBe('var(--agent-3)')
    fireEvent.click(screen.getByTestId('project-expander-proj-test'))
    expect(screen.queryByTestId('rail-thread-conv-1')).not.toBeInTheDocument()
    expect(screen.getByTestId('project-overview')).toBeInTheDocument()
    fireEvent.click(screen.getByTestId('project-name-proj-test'))
    expect(screen.getByTestId('project-overview')).toBeInTheDocument()
  })

  it.each(['rail', 'overview'])('opens claude directly from the %s', (source) => {
    render(withClient(<App />))
    fireEvent.click(source === 'rail'
      ? screen.getByTestId('rail-thread-conv-1')
      : screen.getByText('Open claude from overview'))
    expect(screen.getByTestId('agent-conversation')).toBeInTheDocument()
    expect(screen.queryByTestId('project-overview')).not.toBeInTheDocument()
    expect(screen.queryByText('Select an agent to view details.')).not.toBeInTheDocument()
    expect(screen.getAllByTestId('conversation-header')).toHaveLength(1)
  })

  it('returns to the containing project in one action', () => {
    render(withClient(<App />))
    fireEvent.click(screen.getByTestId('rail-thread-conv-1'))
    fireEvent.click(screen.getByText('Back to project'))
    expect(screen.getByTestId('project-overview')).toBeInTheDocument()
  })

  it('does not offer Agents or Messages destinations', () => {
    render(withClient(<App />))
    expect(screen.queryByTestId('nav-agents')).not.toBeInTheDocument()
    expect(screen.queryByTestId('nav-messages')).not.toBeInTheDocument()
  })
})
