import { fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { AgentBudget } from '@/components/settings/sections/BudgetsSection'
import { GeneralSection as GeneralPart, type ProjectPart } from '@/components/settings/sections/GeneralSection'

/** The sections General split into, all open at once: these tests are about the rows and how they
 *  save, which the split does not change. Which section holds which row is checked on its own below. */
const PARTS: ProjectPart[] = ['general', 'collaboration', 'permissions', 'checks', 'landing', 'checkpoints']
function GeneralSection() {
  return (
    <>
      {PARTS.map((part) => (
        <GeneralPart key={part} part={part} />
      ))}
      <AgentBudget />
    </>
  )
}
import { describeThreshold } from '@/components/environment/describeThreshold'
import { useConfigStore } from '@/store/configStore'
import type { AgentSummary } from '@/api/agents'
import { ApiError } from '@/api/client'
import { chooseMenuOption, menuSelect, openMenuSelect } from './support/menuSelect'

/** Each change is its own save: `update` receives the patch alone, and the options that let the
 *  section answer it. Tests that need an answer call `answer(...)` on the last call. */
const update = vi.fn()
function lastPatch(): Record<string, unknown> {
  return update.mock.calls[update.mock.calls.length - 1][0]
}
function answer(result: { warnings?: string[] } | { error: unknown }) {
  const options = update.mock.calls[update.mock.calls.length - 1][1]
  if ('error' in result) options.onError(result.error)
  else options.onSuccess({ ...settings, ...lastPatch(), warnings: result.warnings })
  options.onSettled?.()
}
const relocate = vi.fn()
const deleteProject = vi.fn()
const project = {
  id: 'proj-a', name: 'Website', working_directory: null, path_display: 'C:/missing/site',
  directory_state: 'missing', last_opened_at: null, last_seen_at: null, hop_budget: 12,
  turn_delivery_cap: 8, agent_budget: 4, token_budget: 10000, allow_agent_jobs: false, agents: [],
}

function makeSettings(): {
  name: string
  hop_budget: number
  turn_delivery_cap: number
  agent_budget: number
  token_budget: number
  allow_agent_jobs: boolean
  conversation_title_mode: 'truncate' | 'generate'
  conversation_title_runner_id: string | null
  checkpoint_mode: 'off' | 'offered' | 'automatic'
  checkpoint_threshold_mode: 'percent' | 'tokens'
  checkpoint_threshold_value: number
  checkpoint_notes_value: number
  checkpoint_runner_id: string | null
  checkpoint_model: string | null
  checkpoint_auto_continue: boolean
  main_branch: string | null
  checks: Array<{ name: string; command: string; timeout_seconds: number; paths?: string[]; fast?: boolean; phase?: 'review' | 'landing' | 'both'; report_path?: string | null; rerun_command?: string | null; disturbed_threshold?: number | null; change_command?: string | null }> | null
  checks_give_way?: boolean
  profiles_run_in_parallel?: boolean
} {
  return {
    name: 'Website',
    hop_budget: 12,
    turn_delivery_cap: 8,
    agent_budget: 4,
    token_budget: 10000,
    allow_agent_jobs: false,
    conversation_title_mode: 'generate',
    conversation_title_runner_id: 'runner-titles',
    checkpoint_mode: 'offered',
    checkpoint_threshold_mode: 'tokens',
    checkpoint_threshold_value: 150_000,
    checkpoint_notes_value: 120_000,
    checkpoint_runner_id: 'runner-haiku',
    checkpoint_model: 'claude-haiku-4-5-20251001',
    checkpoint_auto_continue: false,
    main_branch: null,
    checks: null,
  }
}

let settings = makeSettings()
let settingsError: Error | null = null
const refetchSettings = vi.fn()

let suggestion: { suggestion: string | null; chosen: string | null; is_repository: boolean } = {
  suggestion: 'master',
  chosen: null,
  is_repository: true,
}

type AgentWithCompaction = AgentSummary & { checkpoint_compaction_percent?: number | null }
let projectAgents: AgentWithCompaction[] = []
let projectAgentsFailed = false
let projectsError: Error | null = null
let runnersError: Error | null = null
let usualDurationsError: Error | null = null
let usualDurations: Record<string, { median_seconds: number; longest_seconds: number; passes: number } | null> | undefined

vi.mock('@/api/history', () => ({ useHistorySettings: () => ({ data: undefined }) }))
// The OpenCode sign-ins section on the Project page has its own tests (opencodeSurfaces.test.tsx).
vi.mock('@/api/opencode', () => ({
  useOpenCodeSignIns: () => ({ data: { install: { state: 'ready', version: '2.4.4' }, sources: [], providers: [] }, isLoading: false }),
  useAddOpenCodeProvider: () => ({ mutate: vi.fn(), isPending: false, error: null, reset: vi.fn() }),
  useRemoveOpenCodeProvider: () => ({ mutate: vi.fn(), isPending: false, error: null, reset: vi.fn() }),
}))
vi.mock('@/api/agents', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/agents')>()),
  useAgents: () => ({ data: projectAgents, isLoading: false, isError: projectAgentsFailed }),
}))

vi.mock('@/api/projects', () => ({
  useProjects: () => (projectsError ? { data: undefined, error: projectsError, refetch: vi.fn() } : { data: [project], error: null, refetch: vi.fn() }),
  useProjectSettings: () => ({
    data: settingsError ? undefined : settings, error: settingsError, isError: settingsError !== null, refetch: refetchSettings,
  }),
  useMainBranchSuggestion: () => ({ data: suggestion }),
  useCheckUsualDurations: () => ({ data: usualDurations, error: usualDurationsError }),
  useUpdateProjectSettings: () => ({ mutate: update, isPending: false, error: null }),
  useRelocateProject: () => ({ mutate: relocate, isPending: false, error: null, isError: false }),
  useRepositoryPreview: () => ({ data: undefined, error: null, refetch: vi.fn() }),
  useMakeRepository: () => ({ mutate: vi.fn(), reset: vi.fn(), isPending: false, error: null }),
  useDeleteProject: () => ({
    mutate: deleteProject, isPending: false, error: null, isSuccess: false, reset: vi.fn(),
  }),
}))

vi.mock('@/api/runners', () => ({
  useRunners: () => runnersError ? { data: undefined, error: runnersError } : ({
    data: [
      { id: 'runner-haiku', name: 'Haiku 4.5', cli: 'claude', model: null },
      { id: 'runner-titles', name: 'Titler', cli: 'claude', model: 'claude-opus-5' },
      { id: 'runner-cop', name: 'Copilot', cli: 'copilot', model: 'claude-haiku-4.5' },
    ],
  }),
}))

vi.mock('@/api/modelCatalog', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/modelCatalog')>()),
  useModelCatalog: () => ({
    data: {
      providers: [{
        provider: 'copilot',
        models: [
          { id: 'claude-haiku-4.5', label: 'Copilot Haiku 4.5', aliases: [], context_window: 200_000 },
        ],
      }, {
        provider: 'claude',
        models: [
          { id: 'claude-haiku-4-5-20251001', label: 'Haiku 4.5', aliases: ['haiku'], context_window: 200_000 },
          { id: 'claude-opus-5', label: 'Opus 5', aliases: ['opus'], context_window: 1_000_000 },
        ],
      }],
    },
  }),
}))

/** Types into a committed field and leaves it, which is what saves it. */
function commit(label: string, value: string) {
  const field = screen.getByLabelText(label)
  fireEvent.change(field, { target: { value } })
  fireEvent.blur(field)
}

describe('Project settings → General, applied on change', () => {
  beforeEach(() => {
    update.mockReset()
    relocate.mockReset()
    suggestion = { suggestion: 'master', chosen: null, is_repository: true }
    settings = makeSettings()
    settingsError = null
    refetchSettings.mockReset()
    projectAgents = []
    projectAgentsFailed = false
    projectsError = null
    runnersError = null
    usualDurations = undefined
    usualDurationsError = null
    useConfigStore.setState({ selectedProjectId: 'proj-a' })
  })

  it('says the project could not be read, rather than waiting on a skeleton for it', () => {
    projectsError = new Error('500')
    render(<GeneralPart />)
    expect(screen.queryByLabelText('Loading project settings')).toBeNull()
    expect(screen.getByRole('alert')).toHaveTextContent("This project's settings could not be loaded.")
  })

  it('warns that the checkpoint runner menu is incomplete when the runners cannot be read', () => {
    runnersError = new Error('500')
    render(<GeneralPart part="checkpoints" />)
    expect(screen.getByTestId('settings-runners-error')).toHaveTextContent("This project's runners could not be read.")
  })

  it('says the agent-jobs switch covers jobs, flows and loops, as the refusal does (F639)', () => {
    render(<GeneralSection />)
    expect(screen.getByRole('switch', { name: 'Profiles may start jobs, flows and loops' })).toHaveAttribute('aria-checked', 'false')
    expect(screen.getByText(/asking to start a job, flow or loop is refused/)).toBeInTheDocument()
  })

  it('shows profiles running in parallel off, turns it on and back off (FR-15, ac-switch-default)', async () => {
    // `one-profile-runs-many-turns-at-once-on-different-tasks`: absent from an older Hub reads off.
    const user = userEvent.setup()
    const { unmount } = render(<GeneralSection />)
    const toggle = screen.getByRole('switch', { name: 'Profiles run in parallel' })
    expect(toggle).toHaveAttribute('aria-checked', 'false')
    await user.click(toggle)
    expect(lastPatch()).toEqual({ profiles_run_in_parallel: true })
    unmount()
    settings = { ...makeSettings(), profiles_run_in_parallel: true }
    render(<GeneralSection />)
    const on = screen.getByRole('switch', { name: 'Profiles run in parallel' })
    expect(on).toHaveAttribute('aria-checked', 'true')
    await user.click(on)
    expect(lastPatch()).toEqual({ profiles_run_in_parallel: false })
  })

  it('offers the branch approval merges into, where the integration note sends you', () => {
    render(<GeneralSection />)
    commit('Main branch', 'trunk')
    expect(update).toHaveBeenCalledTimes(1)
    expect(lastPatch()).toEqual({ main_branch: 'trunk' })
  })

  it('adds a check, and saves none as null when the last is removed', async () => {
    const user = userEvent.setup()
    const { unmount } = render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: /Add check/ }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText('Name'), 'tests')
    await user.type(within(dialog).getByLabelText('Command'), 'pytest -q')
    await user.click(within(dialog).getByRole('button', { name: 'Add check' }))
    expect(lastPatch()).toEqual({ checks: [{ name: 'tests', command: 'pytest -q', timeout_seconds: 900 }] })
    unmount()

    settings = { ...makeSettings(), checks: [{ name: 'tests', command: 'pytest -q', timeout_seconds: 900 }] }
    update.mockReset()
    render(<GeneralSection />)
    fireEvent.click(screen.getByRole('button', { name: 'Remove tests' }))
    expect(lastPatch()).toEqual({ checks: null })
  })

  it('shows the saved checks in order and reorders them', () => {
    settings = {
      ...makeSettings(),
      checks: [
        { name: 'lint', command: 'ruff check .', timeout_seconds: 120 },
        { name: 'tests', command: 'pytest -q', timeout_seconds: 900 },
      ],
    }
    render(<GeneralSection />)
    expect(screen.getByTestId('project-check-0')).toHaveTextContent('lint')
    expect(screen.getByTestId('project-check-1')).toHaveTextContent('tests')
    expect(screen.getByRole('button', { name: 'Move lint up' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Move tests up' }))
    expect((lastPatch().checks as Array<{ name: string }>).map((check) => check.name)).toEqual(['tests', 'lint'])
  })

  it('edits a saved check in place', async () => {
    const user = userEvent.setup()
    settings = { ...makeSettings(), checks: [{ name: 'lint', command: 'ruff check .', timeout_seconds: 120 }] }
    render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: 'Edit lint' }))
    const dialog = await screen.findByRole('dialog')
    const command = within(dialog).getByLabelText('Command')
    expect(command).toHaveValue('ruff check .')
    await user.clear(command)
    await user.type(command, 'ruff check src')
    await user.click(within(dialog).getByRole('button', { name: 'Save check' }))
    expect(lastPatch()).toEqual({ checks: [{ name: 'lint', command: 'ruff check src', timeout_seconds: 120 }] })
  })

  it('scopes a check to the paths it covers (checks-wait-less FR-6)', async () => {
    const user = userEvent.setup()
    render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: /Add check/ }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText('Name'), 'hub-tests')
    await user.type(within(dialog).getByLabelText('Command'), 'pytest hub')
    await user.type(within(dialog).getByLabelText('Paths'), 'hub/**{enter}constraints-dev.txt{enter}hub/**')
    await user.click(within(dialog).getByRole('button', { name: 'Add check' }))
    expect(lastPatch()).toEqual({
      checks: [{ name: 'hub-tests', command: 'pytest hub', timeout_seconds: 900, paths: ['hub/**', 'constraints-dev.txt'] }],
    })
  })

  it('marks a check fast, within the two minutes a completion waits (checks-run-before-anyone-reviews FR-1)', async () => {
    const user = userEvent.setup()
    render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: /Add check/ }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText('Name'), 'lint')
    await user.type(within(dialog).getByLabelText('Command'), 'ruff check .')
    const fast = within(dialog).getByRole('switch', { name: 'Fast' })
    expect(fast).toHaveAttribute('aria-checked', 'false')
    await user.click(fast)
    expect(fast).toHaveAttribute('aria-checked', 'true')
    // The default 900 s is past what a fast check may take: refused before the save.
    expect(within(dialog).getByRole('button', { name: 'Add check' })).toBeDisabled()
    await user.clear(within(dialog).getByLabelText('Time limit'))
    await user.type(within(dialog).getByLabelText('Time limit'), '60')
    await user.click(within(dialog).getByRole('button', { name: 'Add check' }))
    expect(lastPatch()).toEqual({
      checks: [{ name: 'lint', command: 'ruff check .', timeout_seconds: 60, fast: true }],
    })
  })

  it('shows a saved fast check as fast and can make it not fast', async () => {
    const user = userEvent.setup()
    settings = {
      ...makeSettings(),
      checks: [{ name: 'lint', command: 'ruff check .', timeout_seconds: 60, fast: true }],
    }
    render(<GeneralSection />)
    expect(screen.getByTestId('project-check-fast-0')).toHaveTextContent('fast')
    await user.click(screen.getByRole('button', { name: 'Edit lint' }))
    const dialog = await screen.findByRole('dialog')
    const fast = within(dialog).getByRole('switch', { name: 'Fast' })
    expect(fast).toHaveAttribute('aria-checked', 'true')
    await user.click(fast)
    await user.click(within(dialog).getByRole('button', { name: 'Save check' }))
    expect(lastPatch()).toEqual({ checks: [{ name: 'lint', command: 'ruff check .', timeout_seconds: 60 }] })
  })

  // checks-know-their-phase-and-give-way-to-the-user, FR-1 ac-phase-default: a check saved before
  // phases reads as both, in the row and in its dialog.
  it('shows a check saved without a phase as running both before review and at landing', async () => {
    const user = userEvent.setup()
    settings = {
      ...makeSettings(),
      checks: [{ name: 'hub-tests', command: 'pytest hub', timeout_seconds: 900 }],
    }
    render(<GeneralSection />)
    expect(screen.queryByTestId('project-check-phase-0')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Edit hub-tests' }))
    await screen.findByRole('dialog')
    expect(menuSelect('Runs')).toHaveTextContent('Before review and at landing')
  })

  // FR-1 ac-phase-set: one check set to landing, the other left as both.
  it('saves one check as landing-only and leaves the other as both', async () => {
    const user = userEvent.setup()
    settings = {
      ...makeSettings(),
      checks: [
        { name: 'lint', command: 'ruff check .', timeout_seconds: 60 },
        { name: 'hub-tests', command: 'pytest hub', timeout_seconds: 900 },
      ],
    }
    render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: 'Edit hub-tests' }))
    await screen.findByRole('dialog')
    await chooseMenuOption(user, 'Runs', /At landing only/)
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Save check' }))
    expect(lastPatch()).toEqual({
      checks: [
        { name: 'lint', command: 'ruff check .', timeout_seconds: 60 },
        { name: 'hub-tests', command: 'pytest hub', timeout_seconds: 900, phase: 'landing' },
      ],
    })
  })

  it('says a landing-only check is landing-only in its row', () => {
    settings = {
      ...makeSettings(),
      checks: [{ name: 'hub-tests', command: 'pytest hub', timeout_seconds: 900, phase: 'landing' }],
    }
    render(<GeneralSection />)
    expect(screen.getByTestId('project-check-phase-0')).toHaveTextContent('at landing only')
  })

  // checks-report-which-tests-failed-in-any-language FR-8 settings-examples.
  it('shows the report path and re-run command fields with five examples, the id form and the whole-check note', async () => {
    const user = userEvent.setup()
    settings = {
      ...makeSettings(),
      checks: [{ name: 'unit', command: 'npx vitest run', timeout_seconds: 900, report_path: 'report.xml', rerun_command: 'node rerun-vitest.mjs {tests}' }],
    }
    render(<GeneralSection />)
    expect(screen.getByTestId('project-check-report-0')).toHaveTextContent('report report.xml, re-runs by test')
    await user.click(screen.getByRole('button', { name: 'Edit unit' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByLabelText('Report path')).toHaveValue('report.xml')
    expect(within(dialog).getByLabelText('Re-run command')).toHaveValue('node rerun-vitest.mjs {tests}')
    const examples = within(dialog).getAllByTestId('check-report-example').map((li) => li.textContent ?? '')
    expect(examples).toHaveLength(5)
    for (const [i, runner] of ['pytest', 'Vitest or Jest', 'Node’s test runner', 'Go (gotestsum)', 'cargo-nextest'].entries()) {
      expect(examples[i].startsWith(`${runner}:`)).toBe(true)
      expect(examples[i]).toContain('{tests}')
    }
    expect(within(dialog).getByTestId('check-report-id-form')).toHaveTextContent(/classname and name joined by ::/)
    expect(within(dialog).getByTestId('check-report-id-form')).toHaveTextContent(/as separate arguments/)
    expect(within(dialog).getByTestId('check-report-whole-note')).toHaveTextContent(/without a report is judged as a whole/)
    expect(within(dialog).getByTestId('check-report-whole-note')).toHaveTextContent(/nothing is re-run or narrowed test by test/)
  })

  it('saves a report path and re-run command, and sends neither when they are empty', async () => {
    const user = userEvent.setup()
    const view = render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: /Add check/ }))
    let dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText('Name'), 'unit')
    await user.type(within(dialog).getByLabelText('Command'), 'pytest --junitxml=report.xml')
    await user.type(within(dialog).getByLabelText('Report path'), ' report.xml ')
    // userEvent reads `{` as a key descriptor; `{{` types one brace.
    await user.type(within(dialog).getByLabelText('Re-run command'), 'python rerun_pytest.py {{tests}')
    await user.click(within(dialog).getByRole('button', { name: 'Add check' }))
    expect(lastPatch()).toEqual({
      checks: [{ name: 'unit', command: 'pytest --junitxml=report.xml', timeout_seconds: 900, report_path: 'report.xml', rerun_command: 'python rerun_pytest.py {tests}' }],
    })
    settings = { ...makeSettings(), checks: lastPatch().checks as typeof settings.checks }
    view.unmount()
    render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: 'Edit unit' }))
    dialog = await screen.findByRole('dialog')
    await user.clear(within(dialog).getByLabelText('Report path'))
    await user.clear(within(dialog).getByLabelText('Re-run command'))
    await user.click(within(dialog).getByRole('button', { name: 'Save check' }))
    expect(lastPatch()).toEqual({ checks: [{ name: 'unit', command: 'pytest --junitxml=report.xml', timeout_seconds: 900 }] })
  })

  // `a-disturbed-check-run-is-not-a-pile-of-flaky-tests` FR-7 ac-threshold.
  it('sets the disturbed threshold beside the report and re-run command, refusing less than 2', async () => {
    const user = userEvent.setup()
    settings = {
      ...makeSettings(),
      checks: [{ name: 'unit', command: 'pytest', timeout_seconds: 900, report_path: 'report.xml', rerun_command: 'python rerun.py {tests}' }],
    }
    render(<GeneralSection />)
    expect(screen.getByTestId('project-check-report-0')).toHaveTextContent('disturbed at 3')
    await user.click(screen.getByRole('button', { name: 'Edit unit' }))
    const dialog = await screen.findByRole('dialog')
    const field = within(dialog).getByLabelText('Disturbed threshold')
    expect(field).toHaveValue('')
    await user.type(field, '1')
    expect(within(dialog).getByRole('alert')).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: 'Save check' })).toBeDisabled()
    await user.clear(field)
    await user.type(field, '6')
    await user.click(within(dialog).getByRole('button', { name: 'Save check' }))
    expect(lastPatch().checks).toEqual([
      { name: 'unit', command: 'pytest', timeout_seconds: 900, report_path: 'report.xml', rerun_command: 'python rerun.py {tests}', disturbed_threshold: 6 },
    ])
  })

  it('has no threshold field for a check without a report and re-run command', async () => {
    const user = userEvent.setup()
    settings = { ...makeSettings(), checks: [{ name: 'unit', command: 'npm test', timeout_seconds: 900 }] }
    render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: 'Edit unit' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).queryByLabelText('Disturbed threshold')).not.toBeInTheDocument()
  })

  // FR-1 placeholder-required: said in the dialog before the save.
  it('refuses a re-run command without {tests} before the save', async () => {
    const user = userEvent.setup()
    settings = { ...makeSettings(), checks: [{ name: 'unit', command: 'npm test', timeout_seconds: 900 }] }
    render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: 'Edit unit' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText('Re-run command'), 'npm test --')
    expect(within(dialog).getByRole('alert')).toHaveTextContent('{tests}')
    expect(within(dialog).getByRole('button', { name: 'Save check' })).toBeDisabled()
    await user.type(within(dialog).getByLabelText('Re-run command'), ' {{tests}')
    expect(within(dialog).getByRole('button', { name: 'Save check' })).toBeEnabled()
  })

  // CCROT FR-7 st-ac1: the command for a change needs {changed_files}; one with it is saved and read back.
  it('refuses a command for a change without {changed_files}, and saves one with it', async () => {
    const user = userEvent.setup()
    settings = { ...makeSettings(), checks: [{ name: 'unit', command: 'npm test', timeout_seconds: 900 }] }
    const view = render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: 'Edit unit' }))
    let dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText('Command for a change'), 'npm test --')
    expect(within(dialog).getByRole('alert')).toHaveTextContent('{changed_files}')
    expect(within(dialog).getByRole('button', { name: 'Save check' })).toBeDisabled()
    await user.type(within(dialog).getByLabelText('Command for a change'), ' {{changed_files}')
    await user.click(within(dialog).getByRole('button', { name: 'Save check' }))
    expect(lastPatch()).toEqual({
      checks: [{ name: 'unit', command: 'npm test', timeout_seconds: 900, change_command: 'npm test -- {changed_files}' }],
    })
    settings = { ...makeSettings(), checks: lastPatch().checks as typeof settings.checks }
    view.unmount()
    render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: 'Edit unit' }))
    dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByLabelText('Command for a change')).toHaveValue('npm test -- {changed_files}')
  })

  // FR-4 ac-fast-refused: said in the dialog before the save, and the Hub's own refusal is shown.
  it('refuses a fast check that is landing-only, before and after the save', async () => {
    const user = userEvent.setup()
    settings = {
      ...makeSettings(),
      checks: [{ name: 'lint', command: 'ruff check .', timeout_seconds: 60, fast: true }],
    }
    render(<GeneralSection />)
    await user.click(screen.getByRole('button', { name: 'Edit lint' }))
    const dialog = await screen.findByRole('dialog')
    await chooseMenuOption(user, 'Runs', /At landing only/)
    expect(within(dialog).getByText(/a fast check gates a profile's completion before review, so it cannot be landing-only/i)).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: 'Save check' })).toBeDisabled()
    expect(update).not.toHaveBeenCalled()
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    // A save that reaches the Hub anyway (another client) is refused there, and the refusal is shown.
    await user.click(screen.getByRole('switch', { name: 'Checks give way to me' }))
    answer({
      // The shape the settings route answers: pydantic's errors, the model validator's sentence.
      error: new ApiError(422, JSON.stringify({
        detail: [{
          type: 'value_error',
          loc: ['checks', 0],
          msg: "Value error, 'lint' is fast, and a fast check gates an agent's completion before review, so it cannot be landing-only.",
        }],
      })),
    })
    expect(await screen.findByTestId('settings-save-refusal')).toHaveTextContent(/cannot be landing-only/)
  })

  it('has no “Hub may override checks” switch, and saving another setting sends nothing of it', async () => {
    // `failures-already-known-are-on-a-list-not-re-argued` FR-15, ac-setting-gone: the route
    // refuses the field, so a save that still sent it would fail.
    const user = userEvent.setup()
    render(<GeneralSection />)
    expect(screen.queryByRole('switch', { name: "Land over failures that are not the task's" })).not.toBeInTheDocument()
    expect(screen.queryByTestId('project-checks-auto-override')).not.toBeInTheDocument()
    expect(screen.queryByText(/also fails on main, or passed when rerun on its own/)).not.toBeInTheDocument()
    await user.click(screen.getByRole('switch', { name: 'Checks give way to me' }))
    expect(lastPatch()).toEqual({ checks_give_way: true })
    expect(lastPatch()).not.toHaveProperty('checks_auto_override')
  })

  it('shows how long each check usually takes beside its time limit, or that none has passed yet', () => {
    settings = {
      ...makeSettings(),
      checks: [
        { name: 'suite', command: 'pytest', timeout_seconds: 900 },
        { name: 'lint', command: 'ruff check .', timeout_seconds: 120 },
      ],
    }
    usualDurations = { suite: { median_seconds: 252, longest_seconds: 29.5, passes: 20 }, lint: null }
    render(<GeneralSection />)
    expect(screen.getByTestId('project-check-0')).toHaveTextContent('900s limit · usually 4m 12s, at most 29.5s')
    expect(screen.getByTestId('project-check-usual-0')).toHaveAttribute('title', 'The median and longest of its last 20 passing runs in this project')
    expect(screen.getByTestId('project-check-1')).toHaveTextContent('120s limit · no passing runs yet')
  })

  it('says nothing about usual durations while they are unknown', () => {
    settings = { ...makeSettings(), checks: [{ name: 'suite', command: 'pytest', timeout_seconds: 900 }] }
    render(<GeneralSection />)
    expect(screen.queryByTestId('project-check-usual-0')).not.toBeInTheDocument()
  })

  it('says when the usual durations could not be read', () => {
    settings = { ...makeSettings(), checks: [{ name: 'suite', command: 'pytest', timeout_seconds: 900 }] }
    usualDurationsError = new Error('Hub unreachable')
    render(<GeneralSection />)
    expect(screen.getByTestId('project-checks-usual-unreadable')).toHaveTextContent('could not be read')
  })

  it('offers the switch for checks giving way to the operator, off by default', async () => {
    const user = userEvent.setup()
    render(<GeneralSection />)
    const toggle = screen.getByRole('switch', { name: 'Checks give way to me' })
    expect(toggle).toHaveAttribute('aria-checked', 'false')
    await user.click(toggle)
    expect(lastPatch()).toEqual({ checks_give_way: true })
  })

  it('shows the quarantine threshold and exit settings at their defaults, and saves a change of each (FR-9)', async () => {
    const user = userEvent.setup()
    render(<GeneralSection />)
    const threshold = screen.getByRole('textbox', { name: 'Quarantine threshold' })
    const exit = screen.getByRole('textbox', { name: 'Passes to leave quarantine' })
    expect(threshold).toHaveValue('0.05')
    expect(exit).toHaveValue('20')
    await user.clear(threshold)
    await user.type(threshold, '0.2')
    await user.tab()
    expect(lastPatch()).toEqual({ quarantine_threshold: 0.2 })
    await user.clear(exit)
    await user.type(exit, '5')
    await user.tab()
    expect(lastPatch()).toEqual({ quarantine_exit_passes: 5 })
  })

  // FR-13 of `evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible`: the route
  // reads back the five defaults where the project keeps none, and the row shows them unchanged.
  const DEFAULT_TEST_PATHS = ['tests/**', '**/test_*', '**/*_test.*', '**/*.test.*', '**/*.spec.*']

  it('shows the five default test file patterns, unchanged, as the route reads them back (FR-13)', () => {
    settings = Object.assign(makeSettings(), { test_paths: DEFAULT_TEST_PATHS })
    render(<GeneralSection />)
    const field = screen.getByRole('textbox', { name: 'Test file patterns' })
    expect(field).toHaveValue(DEFAULT_TEST_PATHS.join('\n'))
    expect(screen.queryByRole('button', { name: 'Reset to the five defaults' })).toBeNull()
  })

  it('saves test file patterns one per line, and an emptied list as null, the defaults (FR-13)', async () => {
    const user = userEvent.setup()
    settings = Object.assign(makeSettings(), { test_paths: DEFAULT_TEST_PATHS })
    render(<GeneralSection />)
    const field = screen.getByRole('textbox', { name: 'Test file patterns' })
    await user.clear(field)
    await user.type(field, 'spec/**')
    await user.tab()
    expect(lastPatch()).toEqual({ test_paths: ['spec/**'] })
    await user.clear(field)
    await user.tab()
    expect(lastPatch()).toEqual({ test_paths: null })
  })

  it('marks changed test file patterns and resets them to the defaults (FR-13)', async () => {
    const user = userEvent.setup()
    settings = Object.assign(makeSettings(), { test_paths: ['spec/**'] })
    render(<GeneralSection />)
    expect(screen.getByRole('textbox', { name: 'Test file patterns' })).toHaveValue('spec/**')
    await user.click(screen.getByRole('button', { name: 'Reset to the five defaults' }))
    expect(lastPatch()).toEqual({ test_paths: null })
  })

  it('says checks marked fast keep normal priority when checks give way', () => {
    render(<GeneralSection />)
    expect(screen.getByText(/Checks marked fast keep normal priority/)).toBeInTheDocument()
  })

  it('shows the paths of a saved check and keeps them through an edit', async () => {
    const user = userEvent.setup()
    settings = {
      ...makeSettings(),
      checks: [{ name: 'hub-tests', command: 'pytest hub', timeout_seconds: 900, paths: ['hub/**', 'constraints-dev.txt'] }],
    }
    render(<GeneralSection />)
    expect(screen.getByTestId('project-check-paths-0')).toHaveTextContent('hub/** +1')
    await user.click(screen.getByRole('button', { name: 'Edit hub-tests' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByLabelText('Paths')).toHaveValue('hub/**\nconstraints-dev.txt')
    await user.clear(within(dialog).getByLabelText('Paths'))
    await user.click(within(dialog).getByRole('button', { name: 'Save check' }))
    expect(lastPatch()).toEqual({ checks: [{ name: 'hub-tests', command: 'pytest hub', timeout_seconds: 900 }] })
  })

  it('offers the detected branch without choosing it', () => {
    render(<GeneralSection />)
    // A suggestion is safe for a report and unsafe for a write, so it is a placeholder and a
    // button — not a value already sitting in the field.
    expect(screen.getByLabelText('Main branch')).toHaveValue('')
    expect(screen.getByLabelText('Main branch')).toHaveAttribute('placeholder', 'master')
    expect(update).not.toHaveBeenCalled()
    fireEvent.click(screen.getByText('Use “master”'))
    expect(lastPatch()).toEqual({ main_branch: 'master' })
  })

  it('clears the choice back to nothing merging', () => {
    settings = { ...makeSettings(), main_branch: 'main' }
    render(<GeneralSection />)
    commit('Main branch', '   ')
    expect(lastPatch()).toEqual({ main_branch: null })
  })

  it('does not offer a branch for a project that is not a repository', () => {
    suggestion = { suggestion: null, chosen: null, is_repository: false }
    render(<GeneralSection />)
    expect(screen.getByLabelText('Main branch')).toBeDisabled()
    expect(screen.queryByText(/^Use “/)).not.toBeInTheDocument()
    expect(screen.getByText(/not a git repository/)).toBeInTheDocument()
  })

  it('offers to make the folder a git repository beside it, only when it is not one', () => {
    const missing = project.directory_state
    project.directory_state = 'available'
    try {
      suggestion = { suggestion: null, chosen: null, is_repository: false }
      const { unmount } = render(<GeneralSection />)
      expect(screen.getByRole('button', { name: /make this a git repository/i })).toBeInTheDocument()
      unmount()
      suggestion = { suggestion: 'master', chosen: null, is_repository: true }
      render(<GeneralSection />)
      expect(screen.queryByRole('button', { name: /make this a git repository/i })).toBeNull()
    } finally {
      project.directory_state = missing
    }
  })

  it('saves each setting on its own, sending only what changed', () => {
    render(<GeneralSection />)
    commit('Name', 'Storefront')
    expect(lastPatch()).toEqual({ name: 'Storefront' })
    commit('Hop budget', '15')
    expect(lastPatch()).toEqual({ hop_budget: 15 })
    fireEvent.click(screen.getByRole('switch', { name: 'Profiles may start jobs, flows and loops' }))
    expect(lastPatch()).toEqual({ allow_agent_jobs: true })
    expect(update).toHaveBeenCalledTimes(3)
  })

  it('refuses a value outside its range on the field, and never sends it', () => {
    render(<GeneralSection />)
    commit('Hop budget', '0')
    expect(screen.getByLabelText('Hop budget')).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('alert')).toHaveTextContent('At least 1.')
    expect(update).not.toHaveBeenCalled()
  })

  it('saves once when Enter commits and the field then loses focus', () => {
    render(<GeneralSection />)
    const field = screen.getByLabelText('Hop budget')
    fireEvent.change(field, { target: { value: '20' } })
    fireEvent.keyDown(field, { key: 'Enter' })
    fireEvent.blur(field)
    expect(update).toHaveBeenCalledTimes(1)
  })

  it('holds each setting on the one section the operator expects, none on two', () => {
    const rowsOf = (part: ProjectPart) => {
      const { unmount } = render(<GeneralPart part={part} />)
      const labels = [...document.querySelectorAll('.aw-settings-row-label')].map((n) => n.textContent ?? '')
      unmount()
      return labels
    }
    const has = (labels: string[], ...names: string[]) => names.every((name) => labels.some((label) => label.includes(name)))
    expect(has(rowsOf('general'), 'Name', 'Folder')).toBe(true)
    expect(has(rowsOf('collaboration'), 'Profiles may start jobs', 'Hop budget', 'Deliveries per turn')).toBe(true)
    expect(has(rowsOf('collaboration'), 'Profile budget')).toBe(false)
    expect(has(rowsOf('permissions'), 'Default permissions')).toBe(true)
    expect(has(rowsOf('checks'), 'Generated files')).toBe(true)
    expect(has(rowsOf('landing'), 'Main branch')).toBe(true)
    expect(has(rowsOf('landing'), 'Generated files')).toBe(false)
    expect(has(rowsOf('general'), 'Hop budget')).toBe(false)
  })

  it('leaves the token limit to Budgets: no field on any section', () => {
    render(<GeneralSection />)
    expect(screen.queryByLabelText(/token budget/i)).toBeNull()
    commit('Hop budget', '9')
    expect(lastPatch()).toEqual({ hop_budget: 9 })
  })

  it('says profile budget caps agents an agent asks for, not agents running at once', () => {
    render(<GeneralSection />)
    const row = screen.getByLabelText('Profile budget').closest('.aw-settings-row') as HTMLElement
    expect(row.textContent).toMatch(/a profile asking for another is refused/i)
    expect(row.textContent).toMatch(/Adding one yourself is never limited/)
    expect(row.textContent).not.toMatch(/at the same time/i)
  })

  it('keeps directory repair as a distinct Locate action', () => {
    render(<GeneralSection />)
    expect(screen.getByText('Missing')).toBeInTheDocument()
    expect(screen.getByText('C:/missing/site')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('New directory path'), { target: { value: 'D:/restored/site' } })
    fireEvent.click(screen.getByText('Locate project'))
    expect(relocate).toHaveBeenCalledWith({ path: 'D:/restored/site' }, expect.anything())
    expect(update).not.toHaveBeenCalled()
  })

  it('opens the type-to-confirm dialog to delete the project', () => {
    render(<GeneralSection />)
    fireEvent.click(screen.getByRole('button', { name: 'Delete project…' }))
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(deleteProject).not.toHaveBeenCalled()
  })

  it('never sends a field it was not asked to change (the title fields stay with Manager)', () => {
    // The defect a whole-form save kept re-creating: a copy loaded earlier writing back over a
    // change made in another section since. A patch cannot carry what it did not change.
    render(<GeneralSection />)
    commit('Name', 'Renamed')
    const sent = lastPatch()
    expect(sent).toEqual({ name: 'Renamed' })
    expect(sent).not.toHaveProperty('conversation_title_mode')
    expect(sent).not.toHaveProperty('token_budget')
  })

  it('collects a token threshold in thousands and stores it canonically', () => {
    render(<GeneralSection />)
    // Stored as 150000, shown as 150 — the unit an operator thinks in.
    expect(screen.getByLabelText('Checkpoint at')).toHaveValue('150')
    expect(menuSelect('Threshold unit')).toHaveTextContent('K tokens')
    commit('Checkpoint at', '120')
    expect(lastPatch()).toEqual({ checkpoint_threshold_mode: 'tokens', checkpoint_threshold_value: 120_000 })
  })

  it('collects the notes point in the threshold’s own unit', () => {
    render(<GeneralSection />)
    expect(screen.getByLabelText('Ask for notes at')).toHaveValue('120')
    commit('Ask for notes at', '100')
    expect(lastPatch()).toEqual({ checkpoint_notes_value: 100_000 })
  })

  it('shows the threshold in both readings when the window is known', () => {
    render(<GeneralSection />)
    expect(screen.getByText(/150k — 75% of 200k/)).toBeInTheDocument()
  })

  it('clears the whole threshold when the value is emptied, never half of it', () => {
    // A mode with no value would read as a number in a unit nobody chose.
    render(<GeneralSection />)
    commit('Checkpoint at', '')
    expect(lastPatch()).toEqual({
      checkpoint_threshold_mode: null,
      checkpoint_threshold_value: null,
      checkpoint_notes_value: null,
    })
  })

  it('clears a stored threshold when its unit changes, rather than reading it in the other', async () => {
    const user = userEvent.setup()
    render(<GeneralSection />)
    await chooseMenuOption(user, 'Threshold unit', /% of window/)
    expect(lastPatch()).toEqual({
      checkpoint_threshold_mode: null,
      checkpoint_threshold_value: null,
      checkpoint_notes_value: null,
    })
  })

  it('shows no conversation title controls: they moved to Manager', () => {
    render(<GeneralSection />)
    expect(screen.queryByLabelText('Thread titles')).toBeNull()
    expect(screen.queryByLabelText('Thread title runner')).toBeNull()
  })

  it("names the project's checkpoint model on every checkpoint-runner choice, whatever each runner records (F268)", async () => {
    const user = userEvent.setup()
    render(<GeneralSection />)
    const options = await openMenuSelect(user, 'Checkpoint runner')
    const haiku = options.find((o) => o.textContent?.startsWith('Haiku 4.5'))
    const titler = options.find((o) => o.textContent?.startsWith('Titler'))
    expect(haiku).toHaveTextContent('Haiku 4.5 · claude')
    expect(titler).toHaveTextContent('Haiku 4.5 · claude')
  })

  it('names each runner by its own model once checkpoint_model is cleared (F268)', async () => {
    const user = userEvent.setup()
    settings.checkpoint_model = null
    render(<GeneralSection />)
    const options = await openMenuSelect(user, 'Checkpoint runner')
    expect(options.find((o) => o.textContent?.startsWith('Haiku 4.5'))).toHaveTextContent('Provider default · claude')
    expect(options.find((o) => o.textContent?.startsWith('Titler'))).toHaveTextContent('Opus 5 · claude')
  })

  it('offers a model alias as a choice of its own, naming what it now points at', async () => {
    const user = userEvent.setup()
    render(<GeneralSection />)
    const options = await openMenuSelect(user, 'Checkpoint model')
    expect(options.map((o) => o.textContent)).toEqual(
      expect.arrayContaining([expect.stringContaining('haiku, the latest'), expect.stringContaining('Now Opus 5')]),
    )
  })
})

describe('F807 switching the checkpoint runner to a CLI that does not declare the stored model', () => {
  beforeEach(() => {
    update.mockReset()
    settings = makeSettings()
    settings.checkpoint_model = 'haiku'
    settingsError = null
    projectAgents = []
    useConfigStore.setState({ selectedProjectId: 'proj-a' })
  })

  it('clears the model the new runner does not declare, in the same save', async () => {
    const user = userEvent.setup()
    render(<GeneralSection />)
    await chooseMenuOption(user, 'Checkpoint runner', /^Copilot/)
    expect(update).toHaveBeenCalledWith(
      expect.objectContaining({ checkpoint_runner_id: 'runner-cop', checkpoint_model: null }),
      expect.anything(),
    )
  })

  it('keeps a model the new runner does declare (an alias of the same CLI)', async () => {
    const user = userEvent.setup()
    render(<GeneralSection />)
    await chooseMenuOption(user, 'Checkpoint runner', /^Titler/)
    expect(update).toHaveBeenCalledWith({ checkpoint_runner_id: 'runner-titles' }, expect.anything())
  })

  it('offers each runner its own model, not an override its CLI cannot run', async () => {
    const user = userEvent.setup()
    render(<GeneralSection />)
    const options = await openMenuSelect(user, 'Checkpoint runner')
    expect(options.find((o) => o.textContent?.startsWith('Copilot'))).not.toHaveTextContent('haiku (latest)')
    expect(options.find((o) => o.textContent?.startsWith('Haiku 4.5'))).toHaveTextContent('haiku (latest) · claude')
  })
})

describe('threshold readings', () => {
  it('matches checkpoint_policy.describe_threshold on the same examples', () => {
    // Restated in TypeScript rather than fetched, so this pins the two against each other.
    expect(describeThreshold('tokens', 150_000, 200_000)).toBe('150k — 75% of 200k')
    expect(describeThreshold('percent', 75, 200_000)).toBe('75% — 150k of 200k')
    expect(describeThreshold('tokens', 150_000, null)).toBe('150k')
    expect(describeThreshold('percent', 80, null)).toBe('80%')
  })
})

/** Task 1.18(b), design D10: a project percent threshold shown lowered for any bound agent whose
 *  runner compacts below 95, naming that agent. */
describe('project-level checkpoint-ceiling notice (task 1.18(b), design D10)', () => {
  beforeEach(() => {
    settings = makeSettings()
    settings.checkpoint_threshold_mode = 'percent'
    settings.checkpoint_threshold_value = 80
    settings.checkpoint_notes_value = 70
    projectAgentsFailed = false
    settingsError = null
  })

  it('says so when the project agents could not be read', () => {
    projectAgents = []
    projectAgentsFailed = true
    render(<GeneralSection />)
    expect(screen.queryByText(/profiles could not be read/)).toBeInTheDocument()
  })

  it('names an agent whose runner compacts below the configured threshold', () => {
    projectAgents = [
      { name: 'cop-1', status: 'idle', message_count: 0, active_task_count: 0, runner: 'copilot', checkpoint_compaction_percent: 80 },
    ]
    render(<GeneralSection />)
    expect(screen.getByTestId('ceiling-note')).toHaveTextContent(/Lowered to 77%/)
    expect(screen.getByTestId('ceiling-note')).toHaveTextContent(/cop-1/)
  })

  it('shows nothing when every bound agent compacts at the C=95 default', () => {
    projectAgents = [
      { name: 'claude-1', status: 'idle', message_count: 0, active_task_count: 0, runner: 'claude', checkpoint_compaction_percent: 95 },
    ]
    render(<GeneralSection />)
    expect(screen.queryByText(/Lowered to/)).not.toBeInTheDocument()
  })
})

describe('F197 a failed settings query', () => {
  beforeEach(() => {
    settingsError = new ApiError(500, JSON.stringify({ detail: 'settings route is down' }))
    refetchSettings.mockReset()
    useConfigStore.setState({ selectedProjectId: 'proj-a' })
  })

  it('names the failure with a Retry instead of a skeleton that never ends, and shows no rows', () => {
    render(<GeneralPart part="collaboration" />)
    expect(screen.getByRole('alert')).toHaveTextContent(/settings could not be loaded/i)
    expect(screen.getByRole('alert')).toHaveTextContent('settings route is down')
    expect(screen.queryByLabelText('Loading project settings')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Hop budget')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(refetchSettings).toHaveBeenCalledTimes(1)
  })
})

describe('F728 a save answers warnings, and the page shows them', () => {
  beforeEach(() => {
    settings = makeSettings()
    settingsError = null
    update.mockReset()
    useConfigStore.setState({ selectedProjectId: 'proj-a' })
  })

  it('lists what the Hub warned of after the save', async () => {
    const warning = 'The profile budget is now 2, but 3 agents are open.'
    render(<GeneralSection />)
    commit('Profile budget', '2')
    answer({ warnings: [warning] })
    expect(await screen.findByTestId('settings-save-warnings')).toHaveTextContent(warning)
  })

  it('shows no warning list for a save that warned of nothing', () => {
    render(<GeneralSection />)
    commit('Profile budget', '6')
    answer({ warnings: [] })
    expect(screen.queryByTestId('settings-save-warnings')).not.toBeInTheDocument()
  })

  it('names a refused save in the page, with the Hub’s reason', async () => {
    render(<GeneralSection />)
    commit('Profile budget', '6')
    answer({ error: new ApiError(422, JSON.stringify({ detail: 'notes must sit below the threshold' })) })
    expect(await screen.findByTestId('settings-save-refusal')).toHaveTextContent('notes must sit below the threshold')
  })
})
