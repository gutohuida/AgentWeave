import { describe, it, expect, vi, beforeEach, beforeAll } from 'vitest'
import { loadAllScreens } from '@/lib/lazyScreens'
import { render, screen, fireEvent, cleanup, within, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { useConfigStore } from '@/store/configStore'
import { usePanelTabsStore, loopTabId } from '@/store/panelTabsStore'

// Stub useSSE so it doesn't try to connect. The module is mocked globally for
// the test file — we just need to confirm the App's tree wiring is right.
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

// Real network calls must never escape a mounted-App test — App.tsx's real,
// unmocked hooks (useAgents, useProjects, etc.) would otherwise fire genuine
// fetch() requests and produce unhandled rejections against a fake host.
vi.stubGlobal(
  'fetch',
  vi.fn(async () => ({ ok: true, status: 200, json: async () => [] }) as unknown as Response),
)

// The rail lists the operator's threads (profiles-threads-and-builds-everywhere FR-1): one each
// for claude and codex, so a thread row opens its profile's conversation.
vi.mock('@/api/agentChat', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/agentChat')>()
  const thread = (id: string, agent: string) => ({
    id, agent, provider_session_id: null, lifecycle: 'open', title: `Thread ${id}`,
    title_set_by_operator: false, origin: 'operator', attention: 'idle',
    created_at: '2026-11-20T08:00:00Z', updated_at: '2026-11-20T08:00:00Z', operator_thread: true,
  })
  const page = { conversations: [thread('conv-1', 'claude'), thread('conv-2', 'codex')], archived_count: 0 }
  return {
    ...actual,
    useOperatorThreads: (projectId: string, lifecycle = 'open') => ({
      data: lifecycle !== 'open' ? undefined : projectId === 'proj-test' ? page : { conversations: [], archived_count: 0 },
      isError: false,
      refetch: () => {},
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
      agents: [
        { id: 'agent-claude', name: 'claude', color_index: 2, status: 'idle', last_seen: null },
        { id: 'agent-codex', name: 'codex', color_index: 4, status: 'idle', last_seen: null },
      ],
    }, {
      id: 'proj-other', name: 'Client work', working_directory: 'C:/work/client',
      path_display: 'C:/work/client', directory_state: 'available', last_opened_at: null,
      last_seen_at: null, hop_budget: 20, turn_delivery_cap: 20, agent_budget: 10,
      token_budget: null, allow_agent_jobs: true, agents: [],
    }],
    isLoading: false,
  }),
  fetchProjectSummaries: vi.fn(async () => [{ id: 'proj-test' }]),
  useOpenProject: () => ({ mutate: vi.fn(), reset: vi.fn(), error: null, isPending: false }),
  useCreateProject: () => ({ mutate: vi.fn(), reset: vi.fn(), error: null, isPending: false }),
  useProjectSettings: () => ({ data: undefined, isError: false, error: null }),
  useUpdateProjectSettings: () => ({ mutate: vi.fn(), error: null, isPending: false }),
  useRelocateProject: () => ({ mutate: vi.fn(), error: null, isPending: false }),
  useRepositoryPreview: () => ({ data: undefined, error: null, refetch: vi.fn() }),
  useMakeRepository: () => ({ mutate: vi.fn(), reset: vi.fn(), isPending: false, error: null }),
}))
vi.mock('@/api/agents', () => ({
  useAgents: () => ({
    data: [
      { name: 'claude', status: 'idle', message_count: 0, active_task_count: 0, color_index: 2 },
      { name: 'codex', status: 'idle', message_count: 0, active_task_count: 0, color_index: 4 },
    ],
    isLoading: false,
  }),
}))

// Stub every page component with a marker div that includes the page id in
// its testid. This lets us assert which page is mounted without depending
// on the real components' data fetching.
vi.mock('@/components/overview/OverviewScreen', () => ({
  OverviewScreen: ({ onNavigate }: { onNavigate?: (p: string) => void }) => (
    <div data-testid="page-overview">
      <button onClick={() => onNavigate?.('tasks')}>go to tasks</button>
      <button onClick={() => onNavigate?.('questions')}>Answer</button>
      <button onClick={() => onNavigate?.('logs')}>open logs</button>
      <button onClick={() => onNavigate?.('activity')}>open ledger</button>
      <button onClick={() => onNavigate?.('thread')}>Chapters</button>
    </div>
  ),
}))
vi.mock('@/components/tasks/TasksScreen', () => ({
  TasksScreen: () => <div data-testid="page-tasks" />,
}))
// There is no Spec page and no Spec tab any more — a specification is opened from the composer's
// Spec pill, in the conversation the operator is already in. Mocked so the conversation view's
// inventory query never reaches the network.
// Partial mock: `importOriginal` keeps every export this file does not override real, so
// adding one to `@/api/spec` does not break a test that never used it. The whole-module form
// this replaced failed the moment the module grew `useSpecDocuments`.
vi.mock('@/api/spec', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/spec')>()),
  useSpecList: () => ({
    data: { specs: [{ path: 'spec/spec.json' }], home: 'spec/spec.json', diagnostics: [], missing: [] },
    isLoading: false,
    refetch: () => {},
  }),
  useSpec: () => ({ data: undefined, refetch: () => {} }),
  useSpecEvents: () => {},
}))
vi.mock('@/components/jobs/JobsScreen', () => ({
  JobsScreen: () => <div data-testid="page-jobs" />,
}))
vi.mock('@/components/questions/QuestionsPanel', () => ({
  QuestionsPanel: () => <div data-testid="page-questions-inline" />,
}))
vi.mock('@/components/thread/ThreadScreen', () => ({
  ThreadScreen: ({ knot }: { knot: string | null }) => <div data-testid="page-thread" data-knot={knot ?? ''} />,
}))
// The owner lookup behind a retired checkpoint address (leaner-navigation D2).
const findCheckpointOwner = vi.fn()
vi.mock('@/api/checkpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/checkpoints')>()),
  findCheckpointOwner: (...args: unknown[]) => findCheckpointOwner(...args),
}))
vi.mock('@/components/settings/ProjectSettingsScreen', () => ({
  ProjectSettingsScreen: ({ section, onSelectSection }: { section: string; onSelectSection: (s: string) => void }) => (
    <div data-testid="page-settings" data-section={section}>
      <button onClick={() => onSelectSection('worktrees')}>Worktrees section</button>
    </div>
  ),
}))
vi.mock('@/components/agents/AgentOutputPanel', () => ({
  AgentOutputPanel: () => <div data-testid="page-conversation" />,
}))
vi.mock('@/components/spec/SpecPage', () => ({
  SpecPage: ({ onOpenLoop }: { onOpenLoop?: (loop: { id: string; agent: string }) => void }) => (
    <div data-testid="page-spec">
      <button onClick={() => onOpenLoop?.({ id: 'loop-9', agent: 'claude' })}>open flow</button>
    </div>
  ),
}))

// Stub the layout chrome too so the test focuses on routing.
vi.mock('@/components/layout/SetupModal', () => ({
  SetupModal: () => null,
}))

import App from '@/App'

function withQueryClient(node: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return <QueryClientProvider client={client}>{node}</QueryClientProvider>
}

// The screens App opens on demand (`lazyScreens`) are loaded first, as `prefetchScreens` does in
// the app once it is idle, so a click renders its screen at once, as the assertions expect.
beforeAll(() => loadAllScreens(), 90000)

describe('phase 5 App.tsx: rail-only navigation, tabs own project content', () => {
  beforeEach(() => {
    cleanup()
    window.history.pushState(null, '', '/')
    useConfigStore.setState({
      apiKey: 'aw_live_TESTKEY',
      hubUrl: 'http://hub.test',
      selectedProjectId: 'proj-test',
      isConfigured: true,
      bootstrapState: 'ready',
      mode: 'light',
    })
  })

  it('renders the default tab (overview) on initial mount', () => {
    render(withQueryClient(<App />))
    expect(screen.getByTestId('page-overview')).toBeInTheDocument()
  })

  it('does not mount any project page not selected', () => {
    render(withQueryClient(<App />))
    for (const id of ['page-tasks', 'page-spec', 'page-settings', 'page-thread']) {
      expect(screen.queryByTestId(id)).not.toBeInTheDocument()
    }
  })

  it('the rail carries no top-level destinations for project pages', () => {
    render(withQueryClient(<App />))
    for (const id of [
      'nav-tasks', 'nav-spec', 'nav-jobs', 'nav-activity', 'nav-environment',
      'nav-questions', 'nav-logs', 'nav-quality', 'nav-instructions',
      'nav-runners', 'nav-charters',
    ]) {
      expect(screen.queryByTestId(id)).not.toBeInTheDocument()
    }
  })

  it('switches tabs via the project tab bar', () => {
    render(withQueryClient(<App />))
    fireEvent.click(screen.getByTestId('project-tab-tasks'))
    expect(screen.queryByTestId('page-overview')).not.toBeInTheDocument()
    expect(screen.getByTestId('page-tasks')).toBeInTheDocument()

    fireEvent.click(screen.getByTestId('project-tab-overview'))
    expect(screen.queryByTestId('page-tasks')).not.toBeInTheDocument()
    expect(screen.getByTestId('page-overview')).toBeInTheDocument()
  })

  // leaner-navigation FR-1 (tabs-exact).
  it("draws exactly Overview, Tasks, Profiles, Spec, Vault, Dashboards as the bar's tabs, in order", () => {
    render(withQueryClient(<App />))
    const bar = screen.getByRole('navigation', { name: 'Project views' })
    const tabs = within(bar)
      .getAllByRole('button', { hidden: true })
      .filter((button) => button.getAttribute('data-slot') === 'topbar-tab' && button.getAttribute('data-testid') !== 'project-tab-more')
    // The label is the button's first text; a count badge may follow it.
    expect(tabs.map((tab) => tab.firstChild?.textContent)).toEqual(['Overview', 'Tasks', 'Profiles', 'Spec', 'Vault', 'Dashboards'])
    for (const gone of ['activity', 'jobs', 'checkpoints', 'thread']) {
      expect(screen.queryByTestId(`project-tab-${gone}`)).not.toBeInTheDocument()
    }
  })

  // leaner-navigation FR-3: Chapters is reached from the Overview, which stays highlighted there.
  it("opens Chapters from the Overview's link, with a Chapters tab of its own current", () => {
    render(withQueryClient(<App />))
    fireEvent.click(screen.getByText('Chapters'))
    expect(screen.getByTestId('page-thread')).toBeInTheDocument()
    expect(window.location.search).toContain('tab=thread')
    expect(screen.getByTestId('project-tab-thread')).toHaveAttribute('aria-current', 'page')
    expect(screen.getByTestId('project-tab-overview')).not.toHaveAttribute('aria-current')
  })

  it('opens a knot address on the chapters view with that knot', () => {
    window.history.pushState(null, '', '?project=proj-test&tab=thread&knot=k-4')
    render(withQueryClient(<App />))
    expect(screen.getByTestId('page-thread')).toHaveAttribute('data-knot', 'k-4')
  })

  it('reflects the active tab in the URL', () => {
    render(withQueryClient(<App />))
    fireEvent.click(screen.getByTestId('project-tab-tasks'))
    expect(window.location.search).toContain('tab=tasks')
  })

  it('switches projects from the persistent header and drops scoped destination state', () => {
    window.history.pushState(
      null,
      '',
      '?project=proj-test&agent=claude&conversation=conv-1&document=spec%2Fspec.json',
    )
    render(withQueryClient(<App />))

    fireEvent.keyDown(screen.getByTestId('project-switcher'), { key: 'Enter' })
    fireEvent.click(screen.getByRole('menuitem', { name: 'Client work' }))

    expect(window.location.search).toContain('project=proj-other')
    expect(window.location.search).toContain('tab=overview')
    expect(window.location.search).not.toContain('agent=')
    expect(window.location.search).not.toContain('conversation=')
    expect(window.location.search).not.toContain('document=')
    expect(useConfigStore.getState().selectedProjectId).toBe('proj-other')
    expect(screen.getByTestId('project-switcher')).toHaveTextContent('Client work')
  })

  it('offers the Spec tab as a place to focus on the specification', () => {
    // Both routes exist and mean different things: the tab is the specification as the thing you
    // are working on, the composer's Spec pill is it as the thing you are working beside.
    render(withQueryClient(<App />))
    fireEvent.click(screen.getByTestId('project-tab-spec'))

    expect(window.location.search).toContain('tab=spec')
    expect(screen.getByTestId('page-spec')).toBeInTheDocument()
    // No conversation on this screen — that is the whole point of it.
    expect(screen.queryByTestId('page-conversation')).not.toBeInTheDocument()
  })

  it('the Spec screen opens the flow loop tab and goes to its agent with no document (F377 e2)', () => {
    // The loop tab lives in the conversation panel, which the Spec screen does not mount. Passing
    // the document along would let ConversationView's mount effect open the document's tab in
    // front of the loop, so the destination carries none.
    window.history.pushState(null, '', '/?project=proj-test&tab=spec&document=spec%2Fchanges%2Fx%2Fspec.json')
    render(withQueryClient(<App />))
    fireEvent.click(screen.getByText('open flow'))

    const panel = usePanelTabsStore.getState().projects['proj-test']
    expect(panel.activeTabId).toBe(loopTabId('loop-9'))
    expect(panel.isOpen).toBe(true)
    expect(window.location.search).toContain('agent=claude')
    expect(window.location.search).not.toContain('document=')
  })

  it('Overview surfaces Questions inline without changing tab', () => {
    render(withQueryClient(<App />))
    fireEvent.click(screen.getByText('Answer'))
    expect(screen.getByTestId('page-questions-inline')).toBeInTheDocument()
    expect(window.location.search).toContain('tab=overview')
  })

  // The Board/Dependencies toggle is the Tasks screen's own (tasksScreen.test.tsx); the App only
  // mounts it.
  it('mounts the Tasks screen from its tab', () => {
    render(withQueryClient(<App />))
    fireEvent.click(screen.getByTestId('project-tab-tasks'))
    expect(screen.getByTestId('page-tasks')).toBeInTheDocument()
    expect(screen.getByTestId('project-tab-tasks')).toHaveAttribute('aria-current', 'page')
  })

  // leaner-navigation FR-2: Activity's views live in Project settings now.
  it('the logs route opens Settings › Logs, and the ledger route Settings › Budgets', () => {
    render(withQueryClient(<App />))
    fireEvent.click(screen.getByText('open logs'))
    expect(screen.getByTestId('page-settings')).toHaveAttribute('data-section', 'logs')
    expect(window.location.search).toContain('section=logs')
    fireEvent.click(screen.getByTestId('project-tab-overview'))
    fireEvent.click(screen.getByText('open ledger'))
    expect(screen.getByTestId('page-settings')).toHaveAttribute('data-section', 'budgets')
  })

  it.each([
    ['tab=activity', 'budgets'],
    ['tab=activity&view=logs', 'logs'],
    ['tab=traces', 'traces'],
    ['tab=jobs', 'jobs'],
    ['tab=checkpoints', 'checkpoints'],
  ])('opens a saved %s link on its new home in Project settings (%s)', (query, section) => {
    window.history.pushState(null, '', `?project=proj-test&${query}`)
    render(withQueryClient(<App />))
    expect(screen.getByTestId('page-settings')).toHaveAttribute('data-section', section)
  })

  it("opens a saved checkpoint link on its thread, once the checkpoint's owner is looked up", async () => {
    // An earlier case leaves a flow's tab open in this project's side panel; this one is about the address.
    usePanelTabsStore.setState({ projects: {} })
    findCheckpointOwner.mockResolvedValueOnce({ agent: 'claude', conversationId: 'conv-1' })
    window.history.pushState(null, '', '?project=proj-test&tab=checkpoints&checkpoint=ckpt-7')
    render(withQueryClient(<App />))
    expect(await screen.findByTestId('page-conversation')).toBeInTheDocument()
    expect(findCheckpointOwner).toHaveBeenCalledWith('proj-test', { checkpoint: 'ckpt-7', conversation: null })
    const params = new URLSearchParams(window.location.search)
    expect(params.get('agent')).toBe('claude')
    expect(params.get('conversation')).toBe('conv-1')
    // The thread opens with its Checkpoints panel tab on that checkpoint, and the address drops the
    // checkpoint once it has been consumed (leaner-navigation FR-10, D4).
    await waitFor(() => expect(new URLSearchParams(window.location.search).get('checkpoint')).toBeNull())
    const panel = usePanelTabsStore.getState().projects['proj-test']
    expect(panel.tabs.map((tab) => tab.id)).toContain('checkpoints')
    expect(panel.activeTabId).toBe('checkpoints')
    expect(usePanelTabsStore.getState().targets['proj-test']?.checkpoints).toEqual({ checkpointId: 'ckpt-7' })
    expect(new URLSearchParams(window.location.search).get('conversation')).toBe('conv-1')
  })

  it('lands on the Overview, not a blank page, when the checkpoint cannot be found', async () => {
    findCheckpointOwner.mockResolvedValueOnce(null)
    window.history.pushState(null, '', '?project=proj-test&tab=checkpoints&checkpoint=ckpt-gone')
    render(withQueryClient(<App />))
    expect(await screen.findByTestId('page-overview')).toBeInTheDocument()
    expect(window.location.search).toContain('tab=overview')
  })

  it('opens Project settings at General from the top bar and from a project row, with its own section nav', () => {
    render(withQueryClient(<App />))
    fireEvent.click(screen.getByTestId('topbar-settings'))
    expect(screen.getByTestId('page-settings')).toHaveAttribute('data-section', 'general')
    expect(screen.getByTestId('topbar-settings')).toHaveAttribute('aria-current', 'page')
    // No tab is current while settings are open.
    expect(screen.getByTestId('project-tab-overview')).not.toHaveAttribute('aria-current')

    fireEvent.click(screen.getByText('Worktrees section'))
    expect(screen.getByTestId('page-settings')).toHaveAttribute('data-section', 'worktrees')
    expect(window.location.search).toContain('worktrees')

    fireEvent.click(screen.getByTestId('project-tab-overview'))
    fireEvent.click(screen.getAllByRole('button', { name: /^Configure /i })[0])
    expect(screen.getByTestId('page-settings')).toHaveAttribute('data-section', 'general')
    // The rail stays the project tree on a settings screen (operator, 2026-10-20).
    expect(screen.getByTestId('rail-project-proj-test')).toBeInTheDocument()
  })

  it.each(['settings', 'quality', 'runners'])('opens Project when a saved link names the removed %s section', (old) => {
    window.history.pushState(null, '', `?project=proj-test&tab=environment&section=${old}`)
    render(withQueryClient(<App />))
    expect(screen.getByTestId('page-settings')).toHaveAttribute('data-section', 'general')
  })

  it('mounts a direct agent conversation URL straight into the conversation view', () => {
    window.history.pushState(null, '', '?project=proj-test&agent=claude&conversation=conv-1')
    render(withQueryClient(<App />))
    expect(screen.getByTestId('page-conversation')).toBeInTheDocument()
    expect(screen.queryByTestId('page-overview')).not.toBeInTheDocument()
  })

  /* Reversed (every-spec-entry-point-leads-into-the-journey, FR-12): a conversation owns its
   * document, so opening another agent's conversation does not carry this one across. */
  it('does not carry an open document to another agent', () => {
    window.history.pushState(
      null, '',
      '?project=proj-test&agent=claude&conversation=conv-1&document=spec%2Fspec.json',
    )
    render(withQueryClient(<App />))

    fireEvent.click(screen.getByTestId('rail-thread-conv-2'))

    expect(window.location.search).toContain('agent=codex')
    expect(window.location.search).not.toContain('document=')
  })

  it('keeps it closed when it was closed', () => {
    window.history.pushState(null, '', '?project=proj-test&agent=claude&conversation=conv-1')
    render(withQueryClient(<App />))

    fireEvent.click(screen.getByTestId('rail-thread-conv-2'))

    expect(window.location.search).toContain('agent=codex')
    expect(window.location.search).not.toContain('document')
  })

  it('does not resurrect a document when arriving from a project tab', () => {
    // The memory is of what is on screen, not a preference that outlives leaving the surface.
    window.history.pushState(
      null, '',
      '?project=proj-test&agent=claude&conversation=conv-1&document=spec%2Fspec.json',
    )
    render(withQueryClient(<App />))
    // The project tab bar only exists on a project destination, so leave the conversation first.
    fireEvent.click(screen.getByTestId('project-name-proj-test'))
    fireEvent.click(screen.getByTestId('rail-thread-conv-1'))

    expect(window.location.search).toContain('agent=claude')
    expect(window.location.search).not.toContain('document')
  })
})
