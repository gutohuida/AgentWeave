import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { AgentSettingsPage } from '@/components/agents/AgentSettingsPage'
import { PoolEditor } from '@/components/agents/pool/PoolEditor'
import { fromWire } from '@/api/opencode'
import { OpenCodeAccess } from '@/components/agents/pool/OpenCodeAccess'
import { OpenCodeSignInsSection } from '@/components/settings/OpenCodeSignInsSection'
import { PermissionsSettings } from '@/components/settings/GeneralSettings'
import type { AgentSummary } from '@/api/agents'
import type { AgentPoolEntry } from '@/api/agentPool'
import type { ModelCatalogResponse } from '@/api/modelCatalog'
import type { ProjectSettings } from '@/api/projects'
import { MODEL_CATALOG_FIXTURE } from './support/modelCatalogFixture'

/** The OpenCode surfaces, wired to the Hub's routes (`opencode-is-a-fourth-runner`, FR-1, FR-2, FR-3,
 *  FR-13): a pool entry's source, the notices under a pool, the project's sign-ins, and the
 *  repository-config switch. The routes' answers are the shape the Hub serves. */

const signIns = {
  install: { state: 'ready', version: '2.4.4' } as Record<string, unknown>,
  sources: [
    { id: 'opencode', label: 'OpenCode Zen', via: 'free', models: 3 },
    { id: 'openrouter', label: 'OpenRouter', via: 'agentweave', models: 1, envVar: 'OPENROUTER_API_KEY', envVarSet: true },
  ],
  providers: [
    { id: 'openrouter', label: 'OpenRouter', envVar: 'OPENROUTER_API_KEY' },
    { id: 'groq', label: 'Groq', envVar: 'GROQ_API_KEY' },
    { id: 'mistral', label: 'Mistral', envVar: 'MISTRAL_API_KEY' },
  ],
}
const add = vi.fn()
const remove = vi.fn()
let current: typeof signIns = signIns
let roster: AgentSummary[] = []

vi.mock('@/api/opencode', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/opencode')>()),
  useOpenCodeSignIns: () => ({ data: current, isLoading: false, error: null }),
  useAddOpenCodeProvider: () => ({ mutate: add, isPending: false, error: null, reset: vi.fn() }),
  useRemoveOpenCodeProvider: () => ({ mutate: remove, isPending: false, error: null, reset: vi.fn() }),
}))
vi.mock('@/store/configStore', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/store/configStore')>()
  const useConfigStore = Object.assign(
    (selector?: (s: unknown) => unknown) => (selector ? selector({ selectedProjectId: 'proj-a' }) : { isConfigured: true }),
    actual.useConfigStore,
  )
  return { ...actual, useConfigStore }
})
vi.mock('@/api/runners', () => ({
  useUpdateRunner: () => ({ mutate: vi.fn(), isPending: false }),
  useRunners: () => ({ data: [], isLoading: false }),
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
  return { ...actual, useModelCatalog: () => ({ data: CATALOG, isLoading: false }) }
})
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

const free = { id: 'opencode/big-pickle', label: 'Big Pickle', aliases: [], context_window: null, default: true, detail: "OpenCode's free models" }
const CATALOG: ModelCatalogResponse = {
  providers: [
    ...MODEL_CATALOG_FIXTURE.providers,
    {
      provider: 'opencode',
      label: 'OpenCode',
      models: [free, { ...free, id: 'anthropic/claude-sonnet-5-5', label: 'Claude Sonnet 5.5', default: false, detail: 'Anthropic · signed in with OpenCode' }],
      controls: [],
    },
  ],
}

const wrap = (ui: React.ReactElement) => render(<QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>)
const entryOf = (id: string, model: string, isDefault = false, cli: AgentPoolEntry['cli'] = 'opencode'): AgentPoolEntry => ({
  id,
  runner_id: `r-${id}`,
  runner_name: id,
  cli,
  model,
  effort: null,
  default: isDefault,
})

beforeEach(() => {
  add.mockReset()
  remove.mockReset()
  current = signIns
})

describe('OpenCode in a pool', () => {
  it("names where an OpenCode entry's model comes from, from the catalog's model detail", () => {
    wrap(
      <PoolEditor
        agentName="Developer"
        pool={[entryOf('e1', 'opencode/big-pickle', true)]}
        catalog={CATALOG}
        pending={false}
        error={null}
        onAdd={vi.fn()}
        onRemove={vi.fn()}
        onMakeDefault={vi.fn()}
      />,
    )
    expect(screen.getByText("OpenCode · OpenCode's free models")).toBeTruthy()
  })
})

describe("OpenCode sign-ins on the project's settings", () => {
  it('lists where the models come from and removes a provider set up here', async () => {
    wrap(<OpenCodeSignInsSection projectId="proj-a" />)
    expect(screen.getByText('OpenCode sign-ins')).toBeTruthy()
    expect(screen.getByText(/OpenCode's free models · 3 models/)).toBeTruthy()
    expect(screen.getByText('Key found')).toBeTruthy()
    await userEvent.click(screen.getByRole('button', { name: 'Remove OpenRouter' }))
    expect(remove.mock.calls[0]![0]).toBe('openrouter')
  })

  it("searches OpenCode's provider list, suggests the usual variable, and adds by id and variable name", async () => {
    wrap(<OpenCodeSignInsSection projectId="proj-a" />)
    const search = screen.getByRole('combobox', { name: 'Provider to set up' })
    await userEvent.click(search)
    await userEvent.type(search, 'gro')
    await userEvent.click(within(screen.getByRole('listbox', { name: 'Providers' })).getByText('Groq'))
    const variable = screen.getByPlaceholderText('Variable holding the key') as HTMLInputElement
    expect(variable.value).toBe('GROQ_API_KEY')
    await userEvent.click(screen.getByRole('button', { name: /Add$/ }))
    expect(add).toHaveBeenCalledTimes(1)
    expect(add.mock.calls[0]![0]).toEqual({ provider: 'groq', apiKeyVar: 'GROQ_API_KEY' })
  })

  it('picks a provider the route answers with no usual variable, leaving the variable for the operator', async () => {
    // The route's real shape: 302.AI has `env_var: null` in OpenCode 2.4.4's catalogue.
    const wire = fromWire({
      install: { state: 'ready', version: '2.4.4' },
      sources: [],
      providers: [
        { id: '302ai', label: '302.AI', env_var: null },
        { id: 'groq', label: 'Groq', env_var: 'GROQ_API_KEY' },
      ],
    })
    const onAdd = vi.fn()
    render(<OpenCodeAccess install={wire.install} sources={wire.sources} providers={wire.providers} onAddProvider={onAdd} onRemoveProvider={vi.fn()} />)
    const search = screen.getByRole('combobox', { name: 'Provider to set up' })
    await userEvent.click(search)
    await userEvent.type(search, '302')
    await userEvent.click(within(screen.getByRole('listbox', { name: 'Providers' })).getByText('302.AI'))
    const variable = screen.getByPlaceholderText('Variable holding the key') as HTMLInputElement
    expect(variable.value).toBe('')
    expect((screen.getByRole('button', { name: /Add$/ }) as HTMLButtonElement).disabled).toBe(true)
    await userEvent.type(variable, 'AI302_KEY')
    await userEvent.click(screen.getByRole('button', { name: /Add$/ }))
    expect(onAdd).toHaveBeenCalledWith(expect.objectContaining({ id: '302ai' }), 'AI302_KEY')
  })

  it('shows the install notice when OpenCode is not installed', () => {
    current = { ...signIns, install: { state: 'missing' } }
    wrap(<OpenCodeSignInsSection projectId="proj-a" />)
    expect(screen.getByTestId('opencode-missing')).toBeTruthy()
  })
})

describe("OpenCode notices under a profile's pool", () => {
  function renderRunning(pool: AgentPoolEntry[], open = vi.fn()) {
    roster = [{ name: 'Developer', status: 'idle', message_count: 0, active_task_count: 0, runner: 'opencode', runner_id: 'r-e1', pool }]
    return wrap(<AgentSettingsPage agent="Developer" section="running" onOpenOpenCodeSignIns={open} />)
  }

  it('says OpenCode is missing, and old, naming both versions', () => {
    current = { ...signIns, install: { state: 'missing' } }
    const view = renderRunning([entryOf('e1', 'opencode/big-pickle', true)])
    expect(screen.getByTestId('opencode-missing')).toBeTruthy()
    view.unmount()
    current = { ...signIns, install: { state: 'old', version: '2.3.1', required: '2.4.4' } }
    renderRunning([entryOf('e1', 'opencode/big-pickle', true)])
    const old = screen.getByTestId('opencode-old').textContent ?? ''
    expect(old).toContain('2.3.1')
    expect(old).toContain('2.4.4')
  })

  it('names a model whose provider is signed out and opens the sign-ins from it', () => {
    const open = vi.fn()
    renderRunning([entryOf('e1', 'opencode/big-pickle', true), entryOf('e2', 'anthropic/claude-sonnet-5-5')], open)
    expect(screen.getByText(/claude-sonnet-5-5 can't run: anthropic isn't signed in/)).toBeTruthy()
    expect(screen.queryByText(/big-pickle can't run/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Open OpenCode sign-ins' }))
    expect(open).toHaveBeenCalledTimes(1)
  })

  it('shows no notice for a pool without an OpenCode entry', () => {
    renderRunning([entryOf('e1', 'claude-sonnet-5-5', true, 'claude')])
    expect(screen.queryByTestId('opencode-missing')).toBeNull()
    expect(screen.queryByText(/can't run/)).toBeNull()
  })
})

describe("the repository's OpenCode setup on Permissions", () => {
  const props = { runnerOptions: [], modelOptions: [], permissionModes: [], folder: '', folderAvailable: true, onDeleteProject: vi.fn() }
  const settingsOf = (config?: 'ignored' | 'honoured') => ({ name: 'Website', ...(config ? { opencode_repo_config: config } : {}) }) as unknown as ProjectSettings

  it('shows ignored by default and saves honoured as opencode_repo_config', async () => {
    const onChange = vi.fn()
    render(<PermissionsSettings {...props} settings={settingsOf('ignored')} onChange={onChange} />)
    const group = screen.getByRole('radiogroup', { name: "The repository's own OpenCode setup" })
    expect(within(group).getByRole('radio', { name: 'Ignored' }).getAttribute('aria-checked')).toBe('true')
    await userEvent.click(within(group).getByRole('radio', { name: 'Honoured' }))
    await waitFor(() => expect(onChange).toHaveBeenCalled())
    expect(onChange.mock.calls[0]![0]).toEqual({ opencode_repo_config: 'honoured' })
  })

  it('reads a setting the Hub did not send as ignored', () => {
    render(<PermissionsSettings {...props} settings={settingsOf()} onChange={vi.fn()} />)
    const group = screen.getByRole('radiogroup', { name: "The repository's own OpenCode setup" })
    expect(within(group).getByRole('radio', { name: 'Ignored' }).getAttribute('aria-checked')).toBe('true')
  })
})
