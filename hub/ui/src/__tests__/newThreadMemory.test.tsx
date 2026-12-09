import { describe, it, expect, vi, beforeEach, beforeAll } from 'vitest'
import { loadAllScreens } from '@/lib/lazyScreens'
import { render, screen, fireEvent, cleanup, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useConfigStore } from '@/store/configStore'
import type { ModelCatalogResponse } from '@/api/modelCatalog'
import { goTo, newConversationDestination, projectDestination } from '@/lib/navigation'
import { setNewThreadChoices } from '@/lib/newThreadChoices'
import { MODEL_CATALOG_FIXTURE } from './support/modelCatalogFixture'
import { composerText, setComposerText } from './testUtils/composerField'

/** The new conversation screen remembers, per project, the agent and every choice set on it
 *  (spec `ui-polish-...-build-count`, FR-8, FR-11, FR-12, FR-13): leaving before sending brings
 *  it all back, and the next New thread starts from the last thread's agent and overrides with
 *  Explore off. Driven through the whole app, as the operator reaches the screen. */

vi.mock('@/api/reopeningWarnings', () => ({
  useReopeningWarnings: () => ({ data: [], error: null }),
  useStopReopenedBuild: () => ({ mutate: vi.fn(), isPending: false }),
  useDismissReopeningWarning: () => ({ mutate: vi.fn(), isPending: false }),
}))
vi.mock('@/hooks/useSSE', () => ({
  useSSEConnectionState: () => 'open',
  useSSE: () => {},
  getBufferedEvents: () => [],
  cancelReconnect: () => {},
  __resetSSEStateForTest: () => {},
}))

const triggers: Array<{ agent: string; overrides?: Record<string, string>; spec_document?: string }> = []
vi.stubGlobal(
  'fetch',
  vi.fn(async (url: string, init?: RequestInit) => {
    const json = (body: unknown) =>
      ({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) }) as unknown as Response
    if (String(url).endsWith('/agent/trigger')) {
      triggers.push(JSON.parse(String(init?.body)))
      return json({ success: true, conversation_id: 'conv-fresh', status: 'running' })
    }
    if (String(url).endsWith('/project/documents') && init?.method === 'POST') {
      return json({ path: 'spec/changes/teal-griffin/spec.json' })
    }
    return json([])
  }),
)

vi.mock('@/api/projects', () => ({
  useProjects: () => ({
    data: [{
      id: 'proj-test', name: 'AgentWeave', working_directory: 'C:/work/AgentWeave',
      path_display: 'C:/work/AgentWeave', directory_state: 'available', last_opened_at: null,
      last_seen_at: null, hop_budget: 20, turn_delivery_cap: 20, agent_budget: 10,
      token_budget: null, allow_agent_jobs: true,
      agents: [
        { id: 'agent-a', name: 'Architect', color_index: 2, status: 'idle', last_seen: null },
        { id: 'agent-d', name: 'Developer', color_index: 3, status: 'idle', last_seen: null },
      ],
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
// Architect runs on Claude, Developer on Codex: one set of choices crosses runners.
const roster = [
  { name: 'Architect', status: 'idle', message_count: 0, active_task_count: 0, color_index: 2, runner: 'claude', runner_id: 'runner-claude' },
  { name: 'Developer', status: 'idle', message_count: 0, active_task_count: 0, color_index: 3, runner: 'codex', runner_id: 'runner-codex' },
]
// Rows a single test adds, such as an archived profile; cleared before each test.
let extraAgents: Array<(typeof roster)[number] & { lifecycle?: 'open' | 'archived' }> = []
vi.mock('@/api/agents', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/agents')>()),
  useAgents: () => ({ data: [...roster, ...extraAgents], isLoading: false }),
}))
vi.mock('@/api/runners', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/runners')>()),
  useRunners: () => ({
    data: [
      { id: 'runner-claude', cli: 'claude', model: 'claude-sonnet-5' },
      { id: 'runner-codex', cli: 'codex', model: 'gpt-5.6-sol' },
    ],
    refetch: vi.fn(),
  }),
}))
// The shared fixture, with an Effort control both CLIs declare.
const CATALOG: ModelCatalogResponse = {
  providers: MODEL_CATALOG_FIXTURE.providers.map((provider) => ({
    ...provider,
    controls: [
      ...provider.controls,
      {
        id: 'effort', label: 'Effort', kind: 'enum' as const,
        values: [{ id: 'low', label: 'Low' }, { id: 'high', label: 'High' }],
        default: 'low', apply: { style: 'flag' as const, template: '--effort {value}' },
      },
    ],
  })),
}
vi.mock('@/api/modelCatalog', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/modelCatalog')>()),
  useModelCatalog: () => ({ data: CATALOG }),
}))
vi.mock('@/api/spec', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/spec')>()),
  useSpecList: () => ({ data: { specs: [], home: null, diagnostics: [], missing: [] }, isLoading: false, refetch: () => {} }),
  useSpecDocuments: () => ({ data: { documents: [] } }),
  useSpecEvents: () => {},
}))
vi.mock('@/components/layout/SetupModal', () => ({ SetupModal: () => null }))
vi.mock('@/components/agents/ConversationView', () => ({
  ConversationView: (props: { conversationId: string | null }) => (
    <div data-testid="conv" data-id={props.conversationId ?? ''} />
  ),
}))

import App from '@/App'

beforeAll(() => loadAllScreens(), 90000)

function renderApp() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}><App /></QueryClientProvider>)
}

/** The rail's New thread: its header button once the project has threads, "Start a thread" before. */
function pressNewThread() {
  fireEvent.click(
    screen.queryByTestId('rail-new-thread-proj-test') ?? screen.getByTestId('rail-threads-empty-proj-test'),
  )
}
const headline = () => screen.getByTestId('new-conversation-headline')
const field = () => screen.getByRole('textbox')
const pill = (label: string) => screen.getByRole('button', { name: new RegExp(`^${label}:`) })
const exploreArmed = () => screen.queryByRole('button', { name: 'Stop exploring' }) !== null

function choose(label: string, option: string) {
  fireEvent.click(pill(label))
  const list = screen.getByRole('listbox', { name: label === 'Model' ? 'Model' : label })
  fireEvent.click(within(list).getByRole('option', { name: option }))
}

/** Architect, Opus, High effort, Ask me, Explore on, and some text. */
async function chooseEverything(text: string) {
  await waitFor(() => expect(screen.getByTestId('new-conversation-surface')).toBeInTheDocument())
  fireEvent.click(screen.getByTestId('new-conversation-agent-Architect'))
  await waitFor(() => expect(headline()).toHaveTextContent('Architect'))
  setComposerText(field(), text)
  choose('Model', 'Opus 5')
  choose('Effort', 'High')
  choose('Permissions', 'Ask me')
  fireEvent.click(screen.getByRole('button', { name: 'Start an exploration' }))
  expect(exploreArmed()).toBe(true)
}

function expectChoices() {
  expect(pill('Model')).toHaveAccessibleName(/Opus 5/)
  expect(pill('Effort')).toHaveAccessibleName('Effort: High')
  expect(pill('Permissions')).toHaveAccessibleName('Permissions: Ask me')
}

describe('the new conversation screen remembers its agent and choices', () => {
  beforeEach(() => {
    cleanup()
    localStorage.clear()
    triggers.length = 0
    extraAgents = []
    window.history.pushState(null, '', '?project=proj-test&conversation=__new__')
    useConfigStore.setState({
      apiKey: 'aw_live_TESTKEY', hubUrl: 'http://hub.test', selectedProjectId: 'proj-test',
      isConfigured: true, bootstrapState: 'ready', mode: 'light',
    })
  })

  it('ac-unsent-restored: leaving before sending and coming back shows everything as it was', async () => {
    renderApp()
    await chooseEverything('Half a thought')

    goTo(projectDestination('proj-test'))
    await waitFor(() => expect(screen.queryByTestId('new-conversation-surface')).not.toBeInTheDocument())
    pressNewThread()

    await waitFor(() => expect(headline()).toHaveTextContent('Architect'))
    expect(composerText(field())).toBe('Half a thought')
    expectChoices()
    expect(exploreArmed()).toBe(true)
  })

  it('ac-carry-forward: the next New thread starts from the last one, Explore off and empty', async () => {
    renderApp()
    await chooseEverything('Start something')
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(screen.getByTestId('conv')).toHaveAttribute('data-id', 'conv-fresh'))
    expect(triggers[0]).toMatchObject({
      agent: 'Architect',
      overrides: { model: 'claude-opus-5', effort: 'high', permission_mode: 'manual' },
    })

    pressNewThread()

    await waitFor(() => expect(headline()).toHaveTextContent('Architect'))
    expectChoices()
    expect(exploreArmed()).toBe(false)
    expect(composerText(field())).toBe('')
    expect(screen.queryByTestId('composer-disabled-reason')).not.toBeInTheDocument()
    expect(screen.getByTestId('new-conversation-agent-Architect')).toHaveAttribute('aria-pressed', 'true')
  })

  it('ac-choices-survive-reopen (component half): a fresh app reads the remembered set', async () => {
    const first = renderApp()
    await chooseEverything('Start something')
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(screen.getByTestId('conv')).toBeInTheDocument())
    first.unmount()

    window.history.pushState(null, '', '?project=proj-test&conversation=__new__')
    renderApp()
    await waitFor(() => expect(headline()).toHaveTextContent('Architect'))
    expectChoices()
    expect(exploreArmed()).toBe(false)
  })

  it('ac-carry-forward-explicit-agent: a row names its own agent and keeps the other choices', async () => {
    setNewThreadChoices('proj-test', {
      agent: 'Architect',
      overrides: { effort: 'high', permission_mode: 'manual' },
      explore: false,
    })
    renderApp()
    goTo(newConversationDestination('proj-test', 'Developer'))

    await waitFor(() => expect(headline()).toHaveTextContent('Developer'))
    expect(screen.getByTestId('new-conversation-agent-Developer')).toHaveAttribute('aria-pressed', 'true')
    expect(pill('Effort')).toHaveAccessibleName('Effort: High')
    expect(pill('Permissions')).toHaveAccessibleName('Permissions: Ask me')
  })

  it('ac-remembered-agent-gone: an agent no longer in the roster is not chosen, and nothing fails', async () => {
    setNewThreadChoices('proj-test', { agent: 'Reviewer', overrides: { effort: 'high' }, explore: false })
    renderApp()

    await waitFor(() => expect(headline()).toHaveTextContent('Who should work on this?'))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    for (const name of ['Architect', 'Developer']) {
      expect(screen.getByTestId(`new-conversation-agent-${name}`)).toHaveAttribute('aria-pressed', 'false')
    }
    expect(screen.getByTestId('composer-disabled-reason')).toHaveTextContent('Choose a profile to start')
  })

  it('ac-remembered-agent-gone (archived): a remembered agent since archived is not chosen either', async () => {
    extraAgents = [{
      name: 'Reviewer', status: 'idle', message_count: 0, active_task_count: 0, color_index: 4,
      runner: 'claude', runner_id: 'runner-claude', lifecycle: 'archived',
    }]
    setNewThreadChoices('proj-test', { agent: 'Reviewer', overrides: {}, explore: false })
    renderApp()

    await waitFor(() => expect(headline()).toHaveTextContent('Who should work on this?'))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByTestId('composer-disabled-reason')).toHaveTextContent('Choose a profile to start')
  })

  it('ac-override-runner-filter: a remembered model the chosen runner does not offer is not sent', async () => {
    setNewThreadChoices('proj-test', {
      agent: 'Architect',
      overrides: { model: 'claude-opus-5', effort: 'high', permission_mode: 'manual' },
      explore: false,
    })
    renderApp()
    await waitFor(() => expect(headline()).toHaveTextContent('Architect'))

    // Developer runs on Codex, which offers no Claude model.
    fireEvent.click(screen.getByTestId('new-conversation-agent-Developer'))
    await waitFor(() => expect(headline()).toHaveTextContent('Developer'))
    setComposerText(field(), 'Go')
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    await waitFor(() => expect(triggers).toHaveLength(1))
    expect(triggers[0].agent).toBe('Developer')
    expect(triggers[0].overrides).toEqual({ effort: 'high', permission_mode: 'manual' })
  })
})
