import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import type { Question } from '@/api/questions'
import type { Stall } from '@/api/stalls'
import type { QuarantineBody } from '@/api/quarantine'
import type { ClearStableResult, DisturbedRun, KnownFailingEntry } from '@/api/knownFailing'
import { OverviewClassicScreen as OverviewScreen } from '@/components/overview/OverviewClassicScreen'
import { useTaskFilterStore } from '@/store/taskFilterStore'

// The Overview reads main notices and next-slice offers (`amendments-main-watch-and-the-next-slice`).
const mainNotices: unknown[] = []
const nextSliceOffers: unknown[] = []
const markSeenMutate = vi.fn()
const takeOfferMutate = vi.fn()
const declineOfferMutate = vi.fn()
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

/** What the wired Overview lists as needing the operator, running, and finished — each from the
 *  hook that owns it, in the order those routes return. */

let questions: Question[] = []
let questionsError: Error | null = null
let ledgerError: Error | null = null
let accountingData: Record<string, unknown> = { budget: { exhausted: false } }
let queueStatuses: Array<Record<string, unknown>> = []
let openStalls: Stall[] = []
const answerMutate = vi.fn()
const updateTaskMutate = vi.fn()

vi.mock('@/api/agents', () => ({
  useAgents: () => ({ data: [{ name: 'builder', status: 'idle', message_count: 0, active_task_count: 0, runner_id: 'r1' }], isLoading: false }),
}))
vi.mock('@/components/overview/ProjectSetupList', () => ({ ProjectSetupList: () => null }))
vi.mock('@/components/overview/ProjectFirstRun', () => ({ ProjectFirstRun: () => null }))
vi.mock('@/api/questions', () => ({
  useQuestions: () => ({ data: questionsError ? undefined : questions, error: questionsError }),
  useAnswerQuestion: () => ({ mutate: answerMutate }),
  useDeclineQuestion: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false }),
}))
vi.mock('@/api/tasks', () => ({
  useTasks: () => ({
    data: {
      tasks: [
        {
          id: 'task-9',
          title: 'Rename the parser',
          status: 'approved',
          latest_integration: { outcome: 'failed', reason: 'the project folder has uncommitted changes', target_branch: 'master', created_at: '2026-10-20T09:00:00Z' },
        },
        // The shape the tasks route returns for a task the operator alone can move on.
        {
          id: 'task-11',
          title: 'Wire the exporter',
          status: 'blocked',
          assignee: 'builder',
          blocked_reason: 'needs the staging credentials',
          updated: '2026-10-20T09:30:00Z',
          latest_integration: null,
        },
      ],
      total: 2,
      has_more: false,
    },
  }),
  useUpdateTask: () => ({ mutate: updateTaskMutate }),
  useRetryIntegration: () => ({ mutate: vi.fn(), isPending: false }),
  useTask: () => ({ data: { id: 'task-11', readable_id: 'WIRE-1', title: 'Wire the exporter', builder: 'builder', checker: 'QA' } }),
}))
vi.mock('@/api/agentChat', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/agentChat')>()
  return {
    ...actual,
    useProjectConversations: () => ({
      data: {
        conversations: [
          { id: 'conv-1', agent: 'builder', title: 'Port the lexer', attention: 'running', lifecycle: 'open', updated_at: '2026-10-20T09:58:00Z', created_at: '2026-10-20T09:00:00Z' },
        ],
      },
    }),
  }
})
vi.mock('@/api/ledger', () => ({
  useProjectLedger: () => (ledgerError ? { data: undefined, error: ledgerError } : {
    data: {
      merges: [{ id: 'm1', task_id: 'task-2', task_title: 'Add the tokenizer', outcome: 'merged', target_branch: 'master', actor_kind: 'operator', actor: null, at: '2026-10-20T08:00:00Z' }],
      spend: { total_usd: 3.5, total_tokens: 120000, worker_usd: 0, by_day: [], by_agent: [{ agent: 'builder', usd: 3.5, tokens: 120000, turns: 4 }], by_task: [] },
    },
  }),
}))
vi.mock('@/api/queue', () => ({ useQueueStatuses: () => queueStatuses }))
const endStallMutate = vi.fn()
const nameCheckerMutate = vi.fn()
vi.mock('@/api/stalls', () => ({
  useOpenStalls: () => ({ data: openStalls }),
  useEndStall: () => ({ mutate: endStallMutate }),
  useNameChecker: () => ({ mutate: nameCheckerMutate, isPending: false }),
}))
let knownFailing: KnownFailingEntry[] | null = null
let knownFailingError: Error | null = null
const knownFailingRefetch = vi.fn()
let disturbedRuns: DisturbedRun[] = []
let clearResult: ClearStableResult | undefined
const clearMutate = vi.fn()
vi.mock('@/api/knownFailing', () => ({
  useKnownFailing: () => ({ data: knownFailing, error: knownFailingError, refetch: knownFailingRefetch }),
  useDisturbedRuns: () => ({ data: disturbedRuns }),
  useClearStableFixTasks: () => ({ mutate: clearMutate, isPending: false, data: clearResult, error: null }),
}))
let quarantineBody: QuarantineBody | null = null
const setMarkMutate = vi.fn()
const removeMarkMutate = vi.fn()
vi.mock('@/api/quarantine', () => ({
  useQuarantine: () => ({ data: quarantineBody, error: null, refetch: () => {} }),
  useSetNeverQuarantine: () => ({ mutate: setMarkMutate, isPending: false, error: null }),
  useRemoveNeverQuarantine: () => ({ mutate: removeMarkMutate, isPending: false, error: null }),
}))
vi.mock('@/api/checkNotices', () => ({ useCheckNotices: () => ({ data: [], error: null, refetch: () => {} }) }))
vi.mock('@/api/accounting', () => ({ useAccounting: () => ({ data: accountingData }) }))
vi.mock('@/components/overview/AgentPostureChips', () => ({ AgentPostureChips: () => null }))

function question(overrides: Partial<Question> = {}): Question {
  return {
    id: 'q-1',
    project_id: 'proj-1',
    from_agent: 'builder',
    question: 'Keep the old parser behind a flag?',
    blocking: true,
    options: [
      { label: 'Keep it', description: 'Behind a flag for one release.' },
      { label: 'Remove it', description: 'Delete it now.' },
    ],
    answered: false,
    created_at: '2026-10-20T09:55:00Z',
    ...overrides,
  }
}

beforeEach(() => {
  questions = []
  questionsError = null
  ledgerError = null
  accountingData = { budget: { exhausted: false } }
  queueStatuses = []
  openStalls = []
  knownFailing = null
  quarantineBody = null
  setMarkMutate.mockClear()
  removeMarkMutate.mockClear()
  knownFailingError = null
  knownFailingRefetch.mockClear()
  answerMutate.mockClear()
})

afterEach(() => {
  vi.useRealTimers()
})

describe('the wired Overview', () => {
  // leaner-navigation FR-3: the Chapters link asks for the chapters view (App's `thread`).
  it('opens the chapters view from its Chapters link', () => {
    const onNavigate = vi.fn()
    render(<OverviewScreen onNavigate={onNavigate} />)
    fireEvent.click(screen.getByTestId('overview-chapters'))
    expect(onNavigate).toHaveBeenLastCalledWith('thread')
  })

  // leaner-navigation FR-15: the spend button opens the ledger where it now lives, Budgets.
  it('opens Project settings › Budgets from its spend button', () => {
    const onNavigate = vi.fn()
    const { container } = render(<OverviewScreen onNavigate={onNavigate} />)
    fireEvent.click(container.querySelector('[data-slot="spend-line"]')!)
    expect(onNavigate).toHaveBeenLastCalledWith('budgets')
  })

  it('says "seen just now", not "seen now ago", for an entry seen seconds ago', () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-10-20T12:00:00Z'))
    const justNow = '2026-10-20T11:59:50Z'
    knownFailing = [
      {
        id: 'kf-fresh', check: 'hub-tests', test: 'tests/test_a.py::test_red', whole_check: false, kind: 'flaky',
        first_seen: justNow, last_seen: justNow, added_by_run: 'chk-fresh01', passes: 1, fix_task: null,
      },
    ]
    render(<OverviewScreen onNavigate={vi.fn()} />)
    const row = within(screen.getByTestId('known-failing-list')).getByRole('listitem')
    const [first, last] = Array.from(row.querySelectorAll('time'))
    expect(first).toHaveTextContent(/^first seen just now$/)
    expect(last).toHaveTextContent(/^last seen just now$/)
  })

  it('lists the quarantine beside the known-failing list, and sets and removes never-quarantine marks (FR-11, ac-shown-project)', () => {
    quarantineBody = {
      threshold: 0.05,
      exit_passes: 20,
      quarantined: [
        {
          id: 'qt-1', check: 'hub-tests', test: 'tests/test_a.py::test_flaky', flake_rate: 0.1, flips: 2,
          entered_at: '2026-10-20T06:00:00+00:00', passes: 3, passes_to_exit: 20, fix_task_id: 'task-fix-q',
          fix_task: { id: 'task-fix-q', display_id: 'FIX-9', title: 'Fix the flake', status: 'pending', assignee: null },
        },
      ],
      marks: [{ id: 'nqm-1', check: 'hub-tests', test: 'tests/test_g.py::test_guard', marked_at: '2026-10-20T07:00:00+00:00' }],
    }
    render(<OverviewScreen onNavigate={vi.fn()} />)
    const list = screen.getByTestId('quarantine-list')
    const row = within(list).getByTestId('quarantined-qt-1')
    expect(row).toHaveTextContent('tests/test_a.py::test_flaky')
    expect(row.querySelector('[data-slot="q-check"]')).toHaveTextContent('hub-tests')
    expect(row.querySelector('[data-slot="q-rate"]')).toHaveTextContent('0.10')
    expect(row.querySelector('[data-slot="q-passes"]')).toHaveTextContent('3 of 20')
    expect(row.querySelector('[data-slot="q-fix-task"]')).toHaveTextContent('FIX-9')
    fireEvent.click(within(screen.getByTestId('never-quarantine-nqm-1')).getByText('Remove mark'))
    expect(removeMarkMutate).toHaveBeenCalledWith({ check: 'hub-tests', test: 'tests/test_g.py::test_guard' })
    fireEvent.change(screen.getByLabelText('Check name'), { target: { value: 'lint' } })
    fireEvent.change(screen.getByLabelText('Test id'), { target: { value: 'tests/test_z.py::test_z' } })
    fireEvent.click(screen.getByText('Never quarantine a test'))
    expect(setMarkMutate).toHaveBeenCalledWith({ check: 'lint', test: 'tests/test_z.py::test_z' })
  })

  it('shows the known-failing list, each entry with check, test, kind, first and last seen, and a link to its fix task', () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-10-20T12:00:00Z'))
    // `failures-already-known-are-on-a-list-not-re-argued` FR-11, ac-shown. In the route's order:
    // most recently seen first.
    knownFailing = [
      {
        id: 'kf-main', check: 'hub-tests', test: 'tests/test_a.py::test_red', whole_check: false, kind: 'fails on main',
        first_seen: '2026-10-20T06:00:00Z', last_seen: '2026-10-20T09:30:00Z', added_by_run: 'chk-main01', passes: 0,
        fix_task: { id: 'task-fix-red', display_id: 'FIX-2', title: 'Fix tests/test_a.py::test_red', status: 'pending', assignee: null },
      },
      {
        id: 'kf-flaky', check: 'lint', test: 'tests/test_b.py::test_lag', whole_check: false, kind: 'flaky',
        first_seen: '2026-10-19T10:00:00Z', last_seen: '2026-10-20T08:00:00Z', added_by_run: 'chk-task01', passes: 3,
        fix_task: { id: 'task-fix-lag', display_id: 'FIX-1', title: 'Fix tests/test_b.py::test_lag', status: 'pending', assignee: 'DeveloperOpus' },
      },
    ]
    const onNavigate = vi.fn()
    render(<OverviewScreen onNavigate={onNavigate} />)
    const list = screen.getByTestId('known-failing-list')
    expect(within(list).getByRole('heading', { name: /Known failing tests/ })).toHaveTextContent('2')
    const rows = within(list).getAllByRole('listitem')
    expect(rows.map((r) => r.getAttribute('data-testid'))).toEqual(['known-failing-kf-main', 'known-failing-kf-flaky'])

    const main = within(rows[0])
    expect(main.getByText('tests/test_a.py::test_red')).toBeInTheDocument()
    expect(rows[0].querySelector('[data-slot="kf-check"]')).toHaveTextContent('hub-tests')
    expect(rows[0].querySelector('[data-slot="kf-kind"]')).toHaveTextContent('fails on main')
    const [mainFirst, mainLast] = Array.from(rows[0].querySelectorAll('time'))
    expect(mainFirst).toHaveAttribute('dateTime', '2026-10-20T06:00:00Z')
    expect(mainFirst).toHaveTextContent(/^first seen .+ ago$/)
    expect(mainLast).toHaveAttribute('dateTime', '2026-10-20T09:30:00Z')
    expect(mainLast).toHaveTextContent(/^last seen .+ ago$/)

    const flaky = within(rows[1])
    expect(flaky.getByText('tests/test_b.py::test_lag')).toBeInTheDocument()
    expect(rows[1].querySelector('[data-slot="kf-check"]')).toHaveTextContent('lint')
    expect(rows[1].querySelector('[data-slot="kf-kind"]')).toHaveTextContent('flaky')
    const [flakyFirst, flakyLast] = Array.from(rows[1].querySelectorAll('time'))
    expect(flakyFirst).toHaveAttribute('dateTime', '2026-10-19T10:00:00Z')
    expect(flakyLast).toHaveAttribute('dateTime', '2026-10-20T08:00:00Z')

    // The fix-task link opens that task on the Tasks page.
    fireEvent.click(flaky.getByRole('button', { name: /FIX-1/ }))
    expect(useTaskFilterStore.getState().pendingOpenTaskId).toBe('task-fix-lag')
    expect(onNavigate).toHaveBeenLastCalledWith('tasks')
    fireEvent.click(main.getByRole('button', { name: /FIX-2/ }))
    expect(useTaskFilterStore.getState().pendingOpenTaskId).toBe('task-fix-red')

    // Nothing here is a thing that needs the operator: the old flaky row and its actions are gone.
    expect(screen.queryByText(/flaky tests? in the approval checks/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Create a fix task' })).not.toBeInTheDocument()
  })

  it('shows a disturbed run beside the list, not in it (`a-disturbed-check-run-is-not-a-pile-of-flaky-tests` FR-2)', () => {
    knownFailing = []
    disturbedRuns = [
      { id: 'ev-1', run_id: 'chk-burst', task_id: 'task-1', check: 'hub-tests', failed: 5, passed_on_rerun: 5, threshold: 3, tests: [], first_run_output: 'first run printed this', at: '2026-10-20T09:30:00Z' },
    ]
    render(<OverviewScreen onNavigate={vi.fn()} />)
    const list = screen.getByTestId('known-failing-list')
    const disturbed = within(list).getByTestId('disturbed-ev-1')
    expect(disturbed).toHaveTextContent('hub-tests · run chk-burst')
    expect(disturbed).toHaveTextContent('5 failed, 5 passed when re-run')
    expect(disturbed).toHaveTextContent('first run printed this')
    // Not an entry: the list's own heading carries no count.
    expect(within(list).getByRole('heading', { name: /Known failing tests/ })).not.toHaveTextContent('1')
    disturbedRuns = []
  })

  it('closes the fix tasks of tests that left the list and says how many it closed and left (FR-6)', () => {
    knownFailing = []
    render(<OverviewScreen onNavigate={vi.fn()} />)
    fireEvent.click(screen.getByRole('button', { name: /Close fix tasks for tests that left the list/ }))
    expect(clearMutate).toHaveBeenCalledTimes(1)
    clearResult = { closed: 2, left: 1, closed_ids: ['a', 'b'], left_ids: ['c'] }
    clearMutate.mockClear()
    render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.getAllByText(/Closed 2, left 1 open\./).length).toBeGreaterThan(0)
    clearResult = undefined
  })

  it('names a whole-check entry by its check, and says when the list is empty', () => {
    knownFailing = [
      {
        id: 'kf-whole', check: 'typecheck', test: null, whole_check: true, kind: 'fails on main',
        first_seen: '2026-10-20T06:00:00Z', last_seen: '2026-10-20T06:00:00Z', added_by_run: null, passes: 0, fix_task: null,
      },
    ]
    const { rerender } = render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.getByText('The whole typecheck check')).toBeInTheDocument()
    expect(screen.getByText('No fix task')).toBeInTheDocument()

    knownFailing = []
    rerender(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.getByTestId('known-failing-list')).toHaveTextContent('No test is known to fail on main or to flake.')
  })

  it('shows no list on a Hub older than it', () => {
    knownFailing = null
    render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.queryByTestId('known-failing-list')).toBeNull()
  })

  it('lists an open question and answers it inline with the chosen option', () => {
    questions = [question()]
    render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.getByText('Keep the old parser behind a flag?')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Remove it' }))
    expect(answerMutate.mock.calls[0][0]).toEqual({ id: 'q-1', answer: 'Remove it', labels: ['Remove it'] })
  })

  it('puts the question an agent is blocked on first, and claims a wait only for it (F904)', () => {
    // The route returns oldest first, so the non-blocking record is the older row.
    questions = [
      question({ id: 'q-old', question: 'FYI which licence?', blocking: false, created_at: '2026-10-20T08:00:00Z' }),
      question({ id: 'q-new', question: 'Keep the old parser behind a flag?', blocking: true }),
      question({ id: 'q-gone', question: 'Dead ask?', blocking: true, asker_waiting: false, created_at: '2026-10-20T08:30:00Z' }),
    ]
    render(<OverviewScreen onNavigate={vi.fn()} />)
    const titles = Array.from(document.querySelectorAll('.aw-ov-need-title')).map((el) => el.textContent)
    expect(titles.indexOf('Keep the old parser behind a flag?')).toBeLessThan(titles.indexOf('FYI which licence?'))
    expect(titles.indexOf('Keep the old parser behind a flag?')).toBeLessThan(titles.indexOf('Dead ask?'))
    const who = (text: string) => (screen.getByText(text).closest('li') as HTMLElement).querySelector('.aw-ov-agent')
    expect(who('Keep the old parser behind a flag?')).toHaveTextContent('builder is waiting')
    expect(who('FYI which licence?')).toHaveTextContent('builder is asking')
    expect(who('Dead ask?')).toHaveTextContent('builder is asking')
  })

  it('reads the mender’s note as a note, opening the thread it was asked in', () => {
    // A note: non-blocking, its asking turn over. The Hub delivers its answer as a later message,
    // so nobody-is-waiting would be false. A blocking ask whose turn ended still reads as before.
    questions = [
      question({
        id: 'q-note', from_agent: 'mender', question: 'Touch the operator’s notes.txt?', header: 'Dirty checkout',
        blocking: false, asker_waiting: false, conversation_id: 'conv-stall-1',
      }),
      question({ id: 'q-gone', question: 'Dead ask?', blocking: true, asker_waiting: false }),
    ]
    const onOpenConversation = vi.fn()
    render(<OverviewScreen onNavigate={vi.fn()} onOpenConversation={onOpenConversation} />)

    const note = screen.getByText('Touch the operator’s notes.txt?').closest('li') as HTMLElement
    expect(note).toHaveTextContent('Dirty checkout')
    expect(note).not.toHaveTextContent(/nobody is waiting/)
    fireEvent.click(within(note).getByRole('button', { name: 'Open thread' }))
    expect(onOpenConversation).toHaveBeenCalledWith('mender', 'conv-stall-1')

    const gone = screen.getByText('Dead ask?').closest('li') as HTMLElement
    expect(gone).toHaveTextContent('nobody is waiting on this answer any more')
  })

  it('does not offer inline options for a multi-select question', () => {
    questions = [question({ multi_select: true })]
    render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.queryByRole('button', { name: 'Remove it' })).toBeNull()
  })

  it('lists an approved task that did not merge, and opens it on the board', () => {
    // The Hub's own stall says it did not merge (`merge-row-follows-its-stall`): no stall, no row.
    openStalls = [stall({ id: 'stall-9', key: 'integration_failed:task-9', cause: 'integration_failed', task_id: 'task-9', reason: 'the project folder has uncommitted changes' })]
    const onNavigate = vi.fn()
    render(<OverviewScreen onNavigate={onNavigate} />)
    expect(screen.getByText('“Rename the parser” was approved but not merged')).toBeInTheDocument()
    const mergeRow = screen.getByText('“Rename the parser” was approved but not merged').closest('li') as HTMLElement
    fireEvent.click(within(mergeRow).getByRole('button', { name: 'Open task' }))
    expect(useTaskFilterStore.getState().pendingOpenTaskId).toBe('task-9')
    expect(onNavigate).toHaveBeenCalledWith('tasks')
  })

  it('lists a blocked task as waiting on the operator, with its reason and the move that releases it (FR-2)', () => {
    render(<OverviewScreen onNavigate={vi.fn()} />)
    const row = screen.getByText('“Wire the exporter” is waiting on you').closest('li') as HTMLElement
    expect(within(row).getByText(/needs the staging credentials/)).toBeInTheDocument()
    fireEvent.click(within(row).getByRole('button', { name: 'Resume work' }))
    expect(updateTaskMutate).toHaveBeenCalledWith({ id: 'task-11', status: 'in_progress' }, expect.objectContaining({ onError: expect.any(Function) }))
  })

  it('shows a running conversation and opens that conversation', () => {
    const onOpenConversation = vi.fn()
    render(<OverviewScreen onNavigate={vi.fn()} onOpenConversation={onOpenConversation} />)
    const runningNow = screen.getByRole('region', { name: /Running now/ })
    fireEvent.click(within(runningNow).getByRole('button', { name: /Port the lexer/ }))
    expect(onOpenConversation).toHaveBeenCalledWith('builder', 'conv-1')
  })

  it('lists merges from the ledger under Recently finished', () => {
    render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.getByText('Add the tokenizer')).toBeInTheDocument()
    expect(screen.getByText(/approved by you/)).toBeInTheDocument()
  })
})

function stall(overrides: Partial<Stall> = {}): Stall {
  return {
    id: 'stall-1',
    key: 'delivery_refused:task-4',
    cause: 'delivery_refused',
    reason: 'Developer holds task-4, and delivering its turn to them was refused. No firing will retry it',
    task_id: 'task-4',
    loop_id: 'loop-1',
    first_seen_at: '2026-10-23T00:35:00Z',
    last_seen_at: '2026-10-23T00:40:00Z',
    seen_count: 2,
    conversation_id: null,
    mender_turns: 0,
    outcome: 'open',
    outcome_detail: '',
    ended_at: null,
    ...overrides,
  }
}

describe('a stalled project under Needs you', () => {
  it('lists a stall nobody is mending, and opens its task', () => {
    openStalls = [stall()]
    const onNavigate = vi.fn()
    render(<OverviewScreen onNavigate={onNavigate} />)
    const row = screen.getByText('A profile’s run was refused').closest('li') as HTMLElement
    expect(row).toHaveTextContent('No firing will retry it.')
    fireEvent.click(within(row).getByRole('button', { name: 'Open task' }))
    expect(useTaskFilterStore.getState().pendingOpenTaskId).toBe('task-4')
    fireEvent.click(within(row).getByRole('button', { name: 'Dismiss' }))
    expect(endStallMutate).toHaveBeenCalledWith('stall-1', expect.objectContaining({ onError: expect.any(Function) }))
  })

  it('offers a review stall’s remedies beside its notice, in the operator’s words (FR-8, FR-9)', () => {
    openStalls = [
      stall({
        id: 'stall-r',
        key: 'review_unstaffed:task-11',
        cause: 'review_unstaffed',
        task_id: 'task-11',
        reason: "this task names 'QA' as its checker, and that agent has no runner bound",
        remedies: ['name_checker', 'review_yourself'],
      }),
    ]
    const onNavigate = vi.fn()
    render(<OverviewScreen onNavigate={onNavigate} />)
    const row = screen.getByText('Nobody can review a task').closest('li') as HTMLElement
    expect(row).toHaveTextContent("This task names 'QA' as its checker, and that agent has no runner bound.")
    expect(within(row).getByRole('button', { name: 'Review WIRE-1 yourself' })).toBeInTheDocument()
    fireEvent.click(within(row).getByRole('button', { name: 'Name a different checker for WIRE-1' }))
    // The roster's one other profile is the builder, who never checks its own task.
    expect(within(row).getByRole('group', { name: 'Who checks WIRE-1 instead' })).toHaveTextContent('No other profile can check it.')
    expect(onNavigate).not.toHaveBeenCalled()
    expect(nameCheckerMutate).not.toHaveBeenCalled()
  })

  it('says the mender is on a stall it holds, and opens its thread', () => {
    openStalls = [stall({ conversation_id: 'conv-m' })]
    const onOpenConversation = vi.fn()
    render(<OverviewScreen onNavigate={vi.fn()} onOpenConversation={onOpenConversation} />)
    const row = screen.getByText('A profile’s run was refused').closest('li') as HTMLElement
    expect(row).toHaveTextContent('The mender is on it.')
    fireEvent.click(within(row).getByRole('button', { name: 'Open the mender’s thread' }))
    expect(onOpenConversation).toHaveBeenCalledWith('mender', 'conv-m')
  })

  it('folds a merge stall into the merge row rather than listing it twice', () => {
    openStalls = [stall({ id: 'stall-2', key: 'integration_failed:task-9', cause: 'integration_failed', task_id: 'task-9', conversation_id: 'conv-m' })]
    const onOpenConversation = vi.fn()
    render(<OverviewScreen onNavigate={vi.fn()} onOpenConversation={onOpenConversation} />)
    expect(screen.queryByText('Approved work failed to merge')).toBeNull()
    const row = screen.getByText('“Rename the parser” was approved but not merged').closest('li') as HTMLElement
    fireEvent.click(within(row).getByRole('button', { name: 'The mender is on it' }))
    expect(onOpenConversation).toHaveBeenCalledWith('mender', 'conv-m')
  })
})

describe('a query the Hub did not answer', () => {
  it('names the parts it could not read rather than showing their defaults as fact', () => {
    questionsError = new Error('500')
    ledgerError = new Error('500')
    render(<OverviewScreen onNavigate={vi.fn()} />)
    const notice = screen.getByTestId('query-error-notice')
    expect(notice).toHaveAttribute('role', 'alert')
    expect(notice).toHaveTextContent('Couldn’t read the questions and the ledger from the Hub')
  })

  it('offers Retry, which asks the failed read again, and the line goes once it answers', () => {
    knownFailingError = new Error('500')
    const { rerender } = render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.getByTestId('query-error-notice')).toHaveTextContent('Couldn’t read the known-failing list from the Hub')
    fireEvent.click(within(screen.getByTestId('query-error-notice')).getByRole('button', { name: 'Retry' }))
    expect(knownFailingRefetch).toHaveBeenCalledTimes(1)

    knownFailingError = null
    rerender(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.queryByTestId('query-error-notice')).toBeNull()
  })

  it('says nothing while every query has answered', () => {
    render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.queryByTestId('query-error-notice')).toBeNull()
  })

  describe('the spend line says what the Budgets page says (F952)', () => {
    const usage = (over: Record<string, unknown> = {}) => ({
      input_tokens: 1, output_tokens: 1, total_tokens: 120000, measured_turns: 4, unavailable_turns: 0,
      api_equivalent_usd_micros: 3_500_000, unpriced_turns: 0, ...over,
    })

    it('says how many turns could not be priced', () => {
      accountingData = {
        budget: { exhausted: false },
        project: usage({ unpriced_turns: 1 }),
        agents: [{ agent: 'builder', ...usage({ unpriced_turns: 1 }) }],
        preferred_display: { kind: 'api_equivalent', label: 'API-equivalent estimate', usd_micros: 3_500_000, unpriced_turns: 1 },
      }
      render(<OverviewScreen onNavigate={vi.fn()} />)
      const line = screen.getByRole('button', { name: /so far/ })
      expect(line).toHaveTextContent('$3.50 API-equivalent')
      expect(line).toHaveTextContent('1 turn unpriced')
    })

    it('shows the credits the project reported, not "$0.00", when only credits were reported', () => {
      accountingData = {
        budget: { exhausted: false },
        project: usage({ api_equivalent_usd_micros: null, unpriced_turns: 2, ai_nano_aiu: 280_000_000 }),
        agents: [{ agent: 'builder', ...usage({ api_equivalent_usd_micros: null, unpriced_turns: 2, ai_nano_aiu: 280_000_000 }) }],
        preferred_display: { kind: 'credits', label: 'AI credits', runner: 'copilot', ai_nano_aiu: 280_000_000, premium_requests: null },
      }
      render(<OverviewScreen onNavigate={vi.fn()} />)
      const line = screen.getByRole('button', { name: /so far/ })
      expect(line).toHaveTextContent('0.28 AI credits')
      expect(line).not.toHaveTextContent('$0.00')
    })

    it('names the allowance a subscription project is measured by', () => {
      accountingData = {
        budget: { exhausted: false },
        project: usage(),
        agents: [{ agent: 'builder', ...usage() }],
        preferred_display: { kind: 'allowance', label: 'Rate-limit allowance', allowance: { status: 'allowed', rateLimitType: 'seven_day' }, runner: 'claude' },
      }
      render(<OverviewScreen onNavigate={vi.fn()} />)
      expect(screen.getByRole('button', { name: /so far/ })).toHaveTextContent('Weekly allowance available')
    })

    it('reads an agent with no priced turn as a dash, not $0.00', () => {
      accountingData = {
        budget: { exhausted: false },
        project: usage(),
        agents: [{ agent: 'builder', ...usage({ api_equivalent_usd_micros: null, unpriced_turns: 1 }) }],
        preferred_display: { kind: 'api_equivalent', label: 'API-equivalent estimate', usd_micros: 3_500_000, unpriced_turns: 1 },
      }
      render(<OverviewScreen onNavigate={vi.fn()} />)
      const row = screen.getByTestId('agent-card-builder')
      expect(row).toHaveTextContent('unpriced')
      expect(row).not.toHaveTextContent('$')
    })
  })

  it('names the limit, the use and what is held when the token budget is spent, and links to Budgets (F953)', () => {
    accountingData = { budget: { exhausted: true, limit_tokens: 100_000, used_tokens: 265_821, remaining_tokens: 0 } }
    queueStatuses = [
      { agent: 'builder', waiting_count: 1, running: false, waiting_reason: 'token budget exhausted' },
      { agent: 'other', waiting_count: 2, running: false, waiting_reason: 'agent is busy' },
    ]
    const onNavigate = vi.fn()
    render(<OverviewScreen onNavigate={onNavigate} />)
    const alert = screen.getByRole('alert')
    expect(alert).toHaveTextContent('Token limit reached: 265.8K of 100K')
    expect(alert).toHaveTextContent('1 turn waiting')
    fireEvent.click(within(alert).getByRole('button', { name: /Budgets/ }))
    expect(onNavigate).toHaveBeenCalledWith('budgets')
    // A turn held for the budget is something the operator must act on: the summary says so.
    expect(screen.getByText('1 turn held by the budget')).toBeInTheDocument()
  })

  it('does not count a turn held for another reason as held by the budget (F953)', () => {
    accountingData = { budget: { exhausted: true, limit_tokens: 100_000, used_tokens: 120_000, remaining_tokens: 0 } }
    queueStatuses = [{ agent: 'builder', waiting_count: 3, running: false, waiting_reason: 'agent is busy' }]
    render(<OverviewScreen onNavigate={vi.fn()} />)
    expect(screen.getByRole('alert')).not.toHaveTextContent('waiting')
    expect(screen.queryByText(/held by the budget/)).toBeNull()
  })
})
