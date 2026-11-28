import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { OverviewBody, OverviewNeed } from '@/api/overview'
import { NeedsScreen } from '@/components/overview/NeedsScreen'
import { NeedsView } from '@/components/overview/NeedsView'
import type { Stall } from '@/api/stalls'
import { TaskStallNotice } from '@/components/stalls/TaskStallNotice'
import { parseDestination, projectDestination, serializeDestination, topBarTabFor } from '@/lib/navigation'
import { useConfigStore } from '@/store/configStore'

/** The Needs you page (`every-overview-control-lands-where-you-can-act-on-it`). The Hub read is
 *  stubbed in the order `GET /overview` answers (ranked: main, merge, stall, question, review,
 *  permission, check, offer, reopening, main_moved), and every act goes through a stubbed `fetch`,
 *  so the requests asserted are the ones the page really sends. */

const NOW = new Date(2026, 10, 28, 12, 0, 0)
const ago = (minutes: number) => new Date(NOW.getTime() - minutes * 60_000).toISOString()
const need = (n: Partial<OverviewNeed> & Pick<OverviewNeed, 'id' | 'kind' | 'title' | 'action' | 'target'>): OverviewNeed => ({
  rank: 1,
  agent: null,
  waiting_since: ago(10),
  ...n,
})

/** One of every kind, flagged as the Hub flags them (FR-7). */
const EVERY: OverviewNeed[] = [
  need({ id: 'main', kind: 'main', title: 'master fails', action: 'Open checks', dismissable: false, target: { type: 'check', id: null } }),
  need({ id: 'merge-task-m', kind: 'merge', title: 'Lexer did not land', action: 'Try again', dismissable: false, target: { type: 'task', id: 'task-m' } }),
  need({ id: 'stall-st1', kind: 'stall', title: 'Checks unjudged', action: 'Open', dismissable: true, target: { type: 'task', id: 'task-s' } }),
  need({ id: 'stall-st2', kind: 'stall', title: 'Loop stopped', action: 'Open', dismissable: true, target: { type: 'none', id: null } }),
  need({ id: 'question-q1', kind: 'question', agent: 'Developer', title: 'Which port?', action: 'Answer', dismissable: true, target: { type: 'thread', id: 'q1', conversation_id: 'conv-q' } }),
  need({ id: 'review-task-r', kind: 'review', title: 'Port the lexer', action: 'Review', dismissable: false, target: { type: 'task', id: 'task-r' } }),
  need({ id: 'permission-p1', kind: 'permission', agent: 'Developer', title: 'Developer asks to use Bash', action: 'Allow or deny', dismissable: true, target: { type: 'permission', id: 'p1', conversation_id: 'conv-p' } }),
  need({ id: 'check-hub-tests', kind: 'check', title: 'hub-tests could not run', action: 'Open checks', dismissable: false, target: { type: 'check', id: 'hub-tests' } }),
  need({ id: 'offer-spec/road/spec.json#s2', kind: 'offer', title: 'Draft the next slice: S2', action: 'Draft', waiting_since: null, dismissable: true, target: { type: 'spec', id: null, path: 'spec/road/spec.json' } }),
  need({ id: 'reopening-b1', kind: 'reopening', title: 'Build reopened', action: 'Open the build', dismissable: true, target: { type: 'build', id: 'b1' } }),
  need({ id: 'main_moved-n1', kind: 'main_moved', title: 'master moved outside the Hub', action: 'Mark seen', dismissable: true, target: { type: 'setting', id: 'n1' } }),
]

function body(needs: OverviewNeed[]): OverviewBody {
  return {
    generated_at: NOW.toISOString(),
    visit: null,
    needs,
    running: [],
    finished: [],
    spend: { days: [], token_budget: null },
    main: { state: 'green', branch: 'master', held_landings: 0, fails_on_main: 0, flaky: 0, detail: null },
    builds: [],
    note: null,
    note_writing: false,
    note_last_attempt: null,
  }
}

vi.mock('@/api/agents', () => ({ useAgents: () => ({ data: [], error: null, refetch: vi.fn() }) }))
let openStalls: Stall[] = []
vi.mock('@/api/stalls', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/stalls')>()),
  useOpenStalls: () => ({ data: openStalls }),
}))
vi.mock('@/components/stalls/StallRemedies', () => ({
  StallRemedies: ({ stall }: { stall: Stall }) => <div data-testid="remedies">{stall.remedies?.join(',')}</div>,
}))
const goTo = vi.fn()
vi.mock('@/lib/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/navigation')>()),
  goTo: (destination: unknown) => goTo(destination),
}))

type Call = { method: string; path: string; body: unknown }
let calls: Call[] = []
let listed: OverviewNeed[] = []
/** What the Hub answers each POST: the default closes the thing and drops it from the next read. */
let answer: (call: Call) => { status: number; body: unknown } = () => ({ status: 200, body: {} })

function respond(status: number, payload: unknown) {
  return Promise.resolve(new Response(JSON.stringify(payload), { status, headers: { 'Content-Type': 'application/json' } }))
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(NOW)
  useConfigStore.setState({ selectedProjectId: 'proj-a', isConfigured: true, hubUrl: '', apiKey: 'k' })
  calls = []
  listed = [...EVERY]
  answer = () => ({ status: 200, body: {} })
  vi.stubGlobal('fetch', (url: string, init: RequestInit = {}) => {
    const path = url.replace(/^.*\/api\/v1\/projects\/proj-a/, '')
    const method = init.method ?? 'GET'
    if (method === 'GET' && path.startsWith('/overview')) return respond(200, body(listed))
    const call = { method, path, body: init.body ? JSON.parse(String(init.body)) : null }
    calls.push(call)
    const out = answer(call)
    if (out.status < 300) listed = listed.filter((n) => !closes(n, call))
    return respond(out.status, out.body)
  })
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  goTo.mockReset()
})

/** Whether *call* closes *n* in the stub Hub: each kind's own route. */
function closes(n: OverviewNeed, call: Call): boolean {
  const routes: Record<string, string> = {
    'question-q1': '/questions/q1/decline',
    'permission-p1': '/permission-requests/p1/decide',
    'stall-st1': '/stalls/st1/end',
    'stall-st2': '/stalls/st2/end',
    'main_moved-n1': '/main-notices/n1/seen',
    'offer-spec/road/spec.json#s2': '/project/documents/next-slice/decline',
    'reopening-b1': '/project/builds/b1/reopening-warning/dismiss',
  }
  return routes[n.id] === call.path
}

const onNavigate = vi.fn()
const onOpenConversation = vi.fn()
function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <NeedsScreen onNavigate={onNavigate} onOpenConversation={onOpenConversation} />
    </QueryClientProvider>,
  )
}
const rowOf = (title: string) => screen.getByText(title).closest('li')!
const dismissable = EVERY.filter((n) => n.dismissable)

describe('Needs you page', () => {
  it('has its own address, which reload keeps, under the Overview tab (FR-1)', () => {
    const address = serializeDestination(projectDestination('proj-a', 'needs'))
    expect(parseDestination(address)).toMatchObject({ kind: 'project', tab: 'needs' })
    expect(topBarTabFor('needs')).toBe('overview')
  })

  it('lists every need the read returns, in its order, none cut off (FR-1)', async () => {
    renderPage()
    const list = await screen.findByRole('list', { name: 'Needs you' })
    const titles = within(list).getAllByRole('listitem').map((li) => li.querySelector('.aw-od-row-title')?.textContent)
    expect(titles).toEqual(EVERY.map((n) => n.title))
    expect(titles).not.toEqual([...EVERY].reverse().map((n) => n.title))
  })

  it('offers Dismiss only where the Hub marks the need dismissable; no flag, no button (FR-7)', async () => {
    renderPage()
    await screen.findByText('Which port?')
    for (const n of EVERY) {
      const button = within(rowOf(n.title)).queryByRole('button', { name: `Dismiss: ${n.title}` })
      expect(Boolean(button), n.id).toBe(n.dismissable === true)
    }
    cleanup()
    const noFlag = { id: 'q', kind: 'question' as const, agent: null, title: 'Old Hub question', at: null, verb: 'Answer', onOpen: vi.fn(), onVerb: vi.fn(), dismissable: false }
    render(<NeedsView rows={[noFlag]} now={NOW} onDismiss={vi.fn()} onDismissAll={vi.fn()} />)
    expect(screen.queryByRole('button', { name: /^Dismiss/ })).toBeNull()
  })

  it('Dismiss declines a question through its own route, and the row leaves on the next read (FR-2)', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Dismiss: Which port?' }))
    await waitFor(() => expect(screen.queryByText('Which port?')).toBeNull())
    expect(calls).toEqual([{ method: 'POST', path: '/questions/q1/decline', body: {} }])
  })

  it('Dismiss ends a stall as the operator, with outcome resolved', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Dismiss: Checks unjudged' }))
    await waitFor(() => expect(calls).toHaveLength(1))
    expect(calls[0]).toMatchObject({ path: '/stalls/st1/end', body: { outcome: 'resolved' } })
  })

  it('Dismiss all asks first, naming the count, and cancelling closes nothing (FR-2)', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: /^Dismiss all/ }))
    const dialog = await screen.findByRole('dialog')
    expect(dialog).toHaveTextContent(`Dismiss ${dismissable.length} items?`)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(calls).toEqual([])
    expect(within(screen.getByRole('list', { name: 'Needs you' })).getAllByRole('listitem')).toHaveLength(EVERY.length)
  })

  it('Dismiss all closes each kind through its own route and leaves what must be done (FR-2)', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: /^Dismiss all/ }))
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: `Dismiss ${dismissable.length} items` }))
    await screen.findByText(`${dismissable.length} items closed; 0 could not be closed.`)
    expect(calls.map((c) => c.path).sort()).toEqual([
      '/main-notices/n1/seen',
      '/permission-requests/p1/decide',
      '/project/builds/b1/reopening-warning/dismiss',
      '/project/documents/next-slice/decline',
      '/questions/q1/decline',
      '/stalls/st1/end',
      '/stalls/st2/end',
    ])
    expect(calls.find((c) => c.path.endsWith('/decide'))?.body).toEqual({ allow: false })
    expect(calls.find((c) => c.path.endsWith('next-slice/decline'))?.body).toEqual({ path: 'spec/road/spec.json', slice: 's2' })
    await waitFor(() => expect(screen.queryByText('Which port?')).toBeNull())
    for (const n of EVERY.filter((x) => !x.dismissable)) expect(screen.getByText(n.title)).toBeInTheDocument()
  })

  it('Dismiss all keeps a refused close on its row, with the reason, and counts both (FR-2)', async () => {
    answer = (call) =>
      call.path === '/permission-requests/p1/decide' || call.path === '/permission-requests/p1/dismiss'
        ? { status: 409, body: { detail: 'this request was already allowed; the run has moved on' } }
        : { status: 200, body: {} }
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: /^Dismiss all/ }))
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: `Dismiss ${dismissable.length} items` }))
    await screen.findByText(`${dismissable.length - 1} items closed; 1 could not be closed, each says why on its row.`)
    await waitFor(() => expect(screen.queryByText('Which port?')).toBeNull())
    expect(within(rowOf('Developer asks to use Bash')).getByRole('alert')).toHaveTextContent('this request was already allowed; the run has moved on')
  })

  it('closes what the confirmation named; one decided elsewhere meanwhile stays, with why (FR-2)', async () => {
    answer = (call) =>
      call.path.startsWith('/permission-requests/p1/')
        ? { status: 409, body: { detail: 'this request was already allowed; the run has moved on' } }
        : { status: 200, body: {} }
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: /^Dismiss all/ }))
    const dialog = await screen.findByRole('dialog')
    // Allowed in its thread while the confirmation is open: the Hub stops listing it.
    listed = listed.filter((n) => n.id !== 'permission-p1')
    fireEvent.click(within(dialog).getByRole('button', { name: `Dismiss ${dismissable.length} items` }))
    await screen.findByText(`${dismissable.length - 1} items closed; 1 could not be closed, each says why on its row.`)
    expect(calls.some((c) => c.path === '/permission-requests/p1/decide')).toBe(true)
    await waitFor(() => expect(screen.queryByText('Which port?')).toBeNull())
    const row = rowOf('Developer asks to use Bash')
    expect(within(row).getByRole('alert')).toHaveTextContent('already allowed')
    expect(within(row).queryByRole('button')).toBeNull()
  })

  it('a permission that expired meanwhile is dismissed rather than denied', async () => {
    answer = (call) => (call.path === '/permission-requests/p1/decide' ? { status: 409, body: { detail: 'this request was already expired' } } : { status: 200, body: {} })
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Dismiss: Developer asks to use Bash' }))
    await waitFor(() => expect(calls.map((c) => c.path)).toEqual(['/permission-requests/p1/decide', '/permission-requests/p1/dismiss']))
  })

  it('Mark seen marks the notice where it stands; the page stays (FR-3)', async () => {
    renderPage()
    fireEvent.click(within(rowOf(await screen.findByText('master moved outside the Hub').then((el) => el.textContent!))).getByRole('button', { name: 'Mark seen' }))
    await waitFor(() => expect(screen.queryByText('master moved outside the Hub')).toBeNull())
    expect(calls).toEqual([{ method: 'POST', path: '/main-notices/n1/seen', body: {} }])
    expect(goTo).not.toHaveBeenCalled()
    expect(onNavigate).not.toHaveBeenCalled()
  })

  it('Try again retries in place; a retry that fails again keeps the row with its reason (FR-3)', async () => {
    answer = (call) =>
      call.path === '/tasks/task-m/integrations/retry'
        ? { status: 200, body: { integrations: [{ outcome: 'failed', reason: 'merge conflict in hub/hub/overview.py' }] } }
        : { status: 200, body: {} }
    renderPage()
    fireEvent.click(within(rowOf(await screen.findByText('Lexer did not land').then((el) => el.textContent!))).getByRole('button', { name: 'Try again' }))
    expect(await within(rowOf('Lexer did not land')).findByRole('alert')).toHaveTextContent('merge conflict in hub/hub/overview.py')
    expect(calls.map((c) => c.path)).toEqual(['/tasks/task-m/integrations/retry'])
    expect(goTo).not.toHaveBeenCalled()
  })

  it('a stall on a task opens the task; one with neither opens nothing and says so (FR-4)', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Stalled: Checks unjudged. Opens it' }))
    expect(onNavigate).toHaveBeenCalledWith('tasks')
    const inert = rowOf('Loop stopped')
    expect(within(inert).queryByRole('button', { name: /Opens it/ })).toBeNull()
    expect(within(inert).queryByRole('button', { name: /^Open:/ })).toBeNull()
    expect(inert).toHaveTextContent('Nothing to open: this stall names no task or thread.')
  })

  it('Answer opens the asking conversation (FR-4)', async () => {
    renderPage()
    fireEvent.click(within(rowOf(await screen.findByText('Which port?').then((el) => el.textContent!))).getByRole('button', { name: 'Answer' }))
    expect(onOpenConversation).toHaveBeenCalledWith('Developer', 'conv-q')
  })

  it('an offer with no waiting time shows none, and no 1970 date anywhere (FR-6)', async () => {
    renderPage()
    const row = rowOf(await screen.findByText('Draft the next slice: S2').then((el) => el.textContent!))
    expect(row.querySelector('[title]:not(button)')).toBeNull()
    expect(document.body.textContent).not.toMatch(/1970/)
  })
})

describe('the act helpers', () => {
  it('a need with no dismissable flag is refused without a request', async () => {
    const { dismissNeed } = await import('@/api/needs')
    const old = { ...EVERY[4]! }
    delete old.dismissable
    await act(async () => {
      expect(await dismissNeed('proj-a', old)).toMatch(/cannot be dismissed/)
    })
    expect(calls).toEqual([])
  })
})

describe('a stall opens its task with its reason and remedies (FR-4)', () => {
  it('the task opened shows the stall notice and the remedies', () => {
    openStalls = [
      {
        id: 'st1', key: 'k', cause: 'checks_unjudged', reason: 'Checks have not judged task-0123456789ab for 2 hours',
        task_id: 'task-0123456789ab', loop_id: null, first_seen_at: ago(60), last_seen_at: ago(1), seen_count: 3,
        conversation_id: null, mender_turns: 0, outcome: 'open', outcome_detail: '', ended_at: null, remedies: ['review_yourself'],
      },
    ]
    render(<TaskStallNotice taskId="task-0123456789ab" taskRef="EOCLW-3" />)
    const notice = screen.getByRole('region', { name: 'Stalled: EOCLW-3' })
    expect(notice).toHaveTextContent('Checks have not judged EOCLW-3 for 2 hours.')
    expect(within(notice).getByTestId('remedies')).toHaveTextContent('review_yourself')
    cleanup()
    render(<TaskStallNotice taskId="task-other" taskRef="X-1" />)
    expect(screen.queryByRole('region')).toBeNull()
  })
})
