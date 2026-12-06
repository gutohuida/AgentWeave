import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import * as React from 'react'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { VaultScreen } from '@/components/vault/VaultScreen'
import { Toaster } from '@/components/ui/toast'
import { parseDestination, serializeDestination, vaultDestination, type VaultLessonFilter } from '@/lib/navigation'
import { useToastStore } from '@/lib/toast'
import { useConfigStore } from '@/store/configStore'

/** `lessons-are-items-with-a-trigger-scope-and-life-cycle` FR-10 (operator-lists-and-retires), task
 *  `lessons-in-the-vault-screen`: Lessons is one more filter in the vault library, its state in the
 *  address; each lesson shows its rule, trigger, origin, citations, challenger's reason and repeat
 *  builds in the reader, and the operator retires one with a reason. */

const block = (state: string, rule: string, extra: object = {}) => ({
  state,
  trigger: { paths: ['calc/split.py'], capability: null, reason_classes: ['defect'] },
  rule,
  reason: 'A reviewer sent split() back for crashing on an empty string.',
  example: null,
  cites: ['ttr-1a2b3c', 'chk-9f8e7d'],
  origin: { kind: 'send-back', build: 'build-aaa', task: 'task-1', transition: 'ttr-1a2b3c', source: null },
  repeats: [{ build: 'build-aaa', entry: 'src-x', at: '2026-12-01T09:00:00Z' }],
  challenge: { verdict: 'stand', reason: 'Specific, cited and checkable.', model: 'gpt', at: '2026-12-01T10:00:00Z' },
  closed: null as { by: string; at: string; reason: string } | null,
  last_validated: '2026-12-02',
  ...extra,
})

// As `GET /vault/lessons` answers them: newest first.
const LESSONS = [
  {
    id: 'src-promoted0001',
    name: 'Run the migration test before landing.',
    created_at: '2026-12-04T10:00:00Z',
    lesson: block('promoted', 'Run the migration test before landing.', {
      repeats: [
        { build: 'build-aaa', entry: 'src-x', at: '2026-12-01T09:00:00Z' },
        { build: 'build-bbb', entry: 'src-y', at: '2026-12-03T09:00:00Z', reason: 'Same failure in the router build.' },
      ],
    }),
  },
  { id: 'src-candidate001', name: 'Check the empty input first.', created_at: '2026-12-03T10:00:00Z', lesson: block('candidate', 'Check the empty input first.') },
  {
    id: 'src-rejected0001',
    name: 'Always use tabs.',
    created_at: '2026-12-02T10:00:00Z',
    lesson: block('rejected', 'Always use tabs.', {
      challenge: { verdict: 'reject', reason: 'A style preference, not a lesson.', model: 'gpt', at: '2026-12-02T11:00:00Z' },
      closed: { by: 'challenger', at: '2026-12-02T11:00:00Z', reason: 'A style preference, not a lesson.' },
    }),
  },
  {
    id: 'src-retired00001',
    name: 'Pin starlette.',
    created_at: '2026-12-01T10:00:00Z',
    lesson: block('retired', 'Pin starlette.', {
      closed: { by: 'revalidation', at: '2026-12-05T10:00:00Z', reason: 'calc/split.py is gone' },
    }),
  },
]
const mapEntry = (one: (typeof LESSONS)[number]) => ({
  id: one.id, name: one.name, type: 'lesson', kind: 'source', media_type: 'text/plain', visibility: 'tracked',
  created_at: one.created_at, holder: null, available: true, opening: one.lesson.rule, lesson: true,
})
const NOTE = {
  id: 'src-notenotenote', name: 'Problems', type: 'note', kind: 'source', media_type: 'text/plain',
  visibility: 'tracked', created_at: '2026-11-12T10:00:00Z', holder: null, available: true, opening: 'Open.',
}
const SETTINGS = { private_location: null, effective_private_location: 'C:/v', default_visibility: 'tracked' }

type Routed = { status: number; body: unknown }
let lessons: typeof LESSONS
let lessonsRoute: () => Routed
const calls: Array<{ url: string; method: string; body?: unknown }> = []

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return (
    <QueryClientProvider client={client}>
      {children}
      <Toaster />
    </QueryClientProvider>
  )
}

/** The screen as the app mounts it: the Lessons filter held by the address (here, a state). */
function Screen({ start = 'all' as VaultLessonFilter | null, seen }: { start?: VaultLessonFilter | null; seen?: (f: VaultLessonFilter | null) => void }) {
  const [filter, setFilter] = React.useState<VaultLessonFilter | null>(start)
  return (
    <VaultScreen
      lessons={filter}
      onLessons={(next) => {
        seen?.(next)
        setFilter(next)
      }}
    />
  )
}

beforeEach(() => {
  calls.length = 0
  lessons = structuredClone(LESSONS)
  lessonsRoute = () => ({ status: 200, body: { lessons } })
  useToastStore.setState({ items: [] })
  useConfigStore.setState({ apiKey: 'aw_live_test', hubUrl: 'http://hub', isConfigured: true, selectedProjectId: 'proj-a' })
  vi.stubGlobal(
    'fetch',
    vi.fn((url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined
      calls.push({ url, method, body })
      let routed: Routed | undefined
      if (url.endsWith('/vault/map')) routed = { status: 200, body: { entries: [...lessons.map(mapEntry), NOTE] } }
      else if (url.endsWith('/vault/settings')) routed = { status: 200, body: SETTINGS }
      else if (url.endsWith('/vault/lessons')) routed = lessonsRoute()
      else if (method === 'POST' && url.includes('/vault/lessons/') && url.endsWith('/retire')) {
        const id = url.split('/vault/lessons/')[1]!.split('/')[0]!
        const one = lessons.find((l) => l.id === id)!
        one.lesson = { ...one.lesson, state: 'retired', closed: { by: 'operator', at: new Date().toISOString(), reason: body.reason } }
        routed = { status: 200, body: one }
      } else if (url.includes('/vault/entries/')) {
        const id = url.split('/vault/entries/')[1]!.split('?')[0]!
        const one = lessons.find((l) => l.id === id)
        routed = one
          ? { status: 200, body: { ...mapEntry(one), lesson: one.lesson, content: one.lesson.rule, next_offset: null, note: null, version: 'v', changes: [] } }
          : undefined
      }
      const { status, body: answer } = routed ?? { status: 404, body: { detail: 'Not Found' } }
      return Promise.resolve(new Response(JSON.stringify(answer), { status }))
    }),
  )
})

afterEach(() => {
  vi.unstubAllGlobals()
})

const rows = () => within(screen.getByRole('list', { name: 'Lessons' })).getAllByRole('button')

describe('the vault library’s Lessons filter', () => {
  it('is one more filter beside the type filters, counting every lesson', async () => {
    render(<Screen start={null} />, { wrapper })
    const side = await screen.findByTestId('vault-side-lessons')
    expect(within(screen.getByRole('navigation', { name: 'Vault filters' })).getByTestId('vault-side-lessons')).toBe(side)
    await waitFor(() => expect(side).toHaveTextContent('4'))
    expect(side).toHaveAttribute('aria-pressed', 'false')
  })

  it('lists lessons newest first, as the route answers, each with its state as a word', async () => {
    render(<Screen />, { wrapper })
    await screen.findByRole('list', { name: 'Lessons' })
    expect(rows().map((r) => r.getAttribute('aria-label'))).toEqual(LESSONS.map((l) => `Open lesson: ${l.lesson.rule}`))
    expect(rows().map((r) => within(r).getByTestId('vault-lesson-state').textContent)).toEqual([
      'Promoted',
      'Candidate',
      'Rejected',
      'Retired',
    ])
    // Repeat counts, not ids: no raw id is on screen (P20).
    expect(rows()[0]).toHaveTextContent('In 2 builds')
    expect(screen.getByTestId('vault-lessons').textContent).not.toMatch(/src-|ttr-|build-|chk-/)
  })

  it('filters by state with the state chips, which carry counts and move the address', async () => {
    const seen: Array<VaultLessonFilter | null> = []
    render(<Screen seen={(f) => seen.push(f)} />, { wrapper })
    const chips = await screen.findByRole('radiogroup', { name: 'Lesson state' })
    await waitFor(() => expect(within(chips).getByRole('radio', { name: /Rejected/ })).toHaveTextContent('1'))
    fireEvent.click(within(chips).getByRole('radio', { name: /Promoted/ }))
    expect(seen).toEqual(['promoted'])
    expect(rows()).toHaveLength(1)
    expect(rows()[0]).toHaveAccessibleName('Open lesson: Run the migration test before landing.')
    // Choosing another filter leaves Lessons, in the address too.
    fireEvent.click(screen.getByRole('button', { name: /Notes/ }))
    expect(seen).toEqual(['promoted', null])
    expect(screen.queryByTestId('vault-lessons')).toBeNull()
  })

  it('opens a lesson in the reader with its rule, trigger, origin, citations, challenger reason and builds', async () => {
    render(<Screen start="promoted" />, { wrapper })
    await screen.findByRole('list', { name: 'Lessons' })
    fireEvent.click(rows()[0]!)
    const detail = await screen.findByTestId('vault-lesson-detail')
    // The reader's title reads the rule; the lesson below does not repeat it.
    expect(screen.getByRole('heading', { name: 'Run the migration test before landing.' })).toBeInTheDocument()
    expect(detail).toHaveTextContent('A reviewer sent split() back')
    expect(within(detail).getByTestId('vault-lesson-trigger')).toHaveTextContent('calc/split.py')
    expect(within(detail).getByTestId('vault-lesson-trigger')).toHaveTextContent('Sent back as Defect')
    expect(within(detail).getByTestId('vault-lesson-origin')).toHaveTextContent('A fixed send-back')
    expect(within(detail).getByTestId('vault-lesson-cites')).toHaveTextContent('Send-back')
    expect(within(detail).getByTestId('vault-lesson-cites')).toHaveTextContent('Check run')
    expect(within(detail).getByTestId('vault-lesson-challenge')).toHaveTextContent('Specific, cited and checkable.')
    expect(within(detail).getByTestId('vault-lesson-builds')).toHaveTextContent('Repeated in 2 builds')
    expect(within(detail).getByTestId('vault-lesson-builds')).toHaveTextContent('Same failure in the router build.')
    // Ids only on demand: in titles and copy actions, never in the text.
    expect(detail.textContent).not.toMatch(/src-|ttr-|build-|chk-/)
    expect(within(detail).getByRole('button', { name: 'Copy id of citation 1, Send-back' })).toBeInTheDocument()
    // Relative dates, with the exact one on hover.
    const time = detail.querySelector('time')!
    expect(time.getAttribute('title')).toMatch(/Dec \d+, \d\d:\d\d/)
    // A lesson offers none of a source's edits.
    expect(screen.queryByTestId('vault-edit')).toBeNull()
    expect(screen.queryByTestId('vault-distil')).toBeNull()
  })

  it('retires a promoted lesson with a reason, announces it once, and keeps it readable as retired', async () => {
    render(<Screen start="promoted" />, { wrapper })
    await screen.findByRole('list', { name: 'Lessons' })
    fireEvent.click(rows()[0]!)
    fireEvent.click(await screen.findByRole('button', { name: 'Retire lesson…' }))
    const reason = screen.getByLabelText('Why does it no longer hold?')
    expect(reason).toHaveFocus()
    const confirm = screen.getByRole('button', { name: 'Retire' })
    expect(confirm).toBeDisabled()
    fireEvent.change(reason, { target: { value: 'It held only for the old router.' } })
    fireEvent.click(confirm)
    await waitFor(() => expect(screen.getByTestId('vault-lesson-announce')).toHaveTextContent('Lesson retired.'))
    expect(calls.filter((c) => c.method === 'POST')).toEqual([
      expect.objectContaining({ url: expect.stringMatching(/\/vault\/lessons\/src-promoted0001\/retire$/), body: { reason: 'It held only for the old router.' } }),
    ])
    const detail = screen.getByTestId('vault-lesson-detail')
    await waitFor(() => expect(within(detail).getByTestId('vault-lesson-state')).toHaveTextContent('Retired'))
    expect(within(detail).getByTestId('vault-lesson-closed')).toHaveTextContent('Retired by the operator')
    expect(within(detail).getByTestId('vault-lesson-closed').querySelector('time')).not.toBeNull()
    expect(within(detail).getByTestId('vault-lesson-closed-reason')).toHaveTextContent('It held only for the old router.')
    expect(screen.queryByRole('button', { name: 'Retire lesson…' })).toBeNull()
    expect(screen.getAllByRole('status').filter((s) => s.textContent === 'Lesson retired.')).toHaveLength(1)
  })

  it('shows a refused retire’s reason and keeps the form', async () => {
    render(<Screen start="candidate" />, { wrapper })
    await screen.findByRole('list', { name: 'Lessons' })
    const original = globalThis.fetch
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) =>
        init?.method === 'POST'
          ? Promise.resolve(new Response(JSON.stringify({ detail: 'This lesson is already retired.' }), { status: 409 }))
          : original(url, init),
      ),
    )
    fireEvent.click(rows()[0]!)
    fireEvent.click(await screen.findByRole('button', { name: 'Retire lesson…' }))
    fireEvent.change(screen.getByLabelText('Why does it no longer hold?'), { target: { value: 'x' } })
    fireEvent.click(screen.getByRole('button', { name: 'Retire' }))
    expect(await screen.findByTestId('vault-lesson-retire-refusal')).toHaveTextContent('already retired')
    expect(screen.getByLabelText('Why does it no longer hold?')).toBeInTheDocument()
  })

  it('shows a rejected lesson with who rejected it and why', async () => {
    render(<Screen start="rejected" />, { wrapper })
    await screen.findByRole('list', { name: 'Lessons' })
    fireEvent.click(rows()[0]!)
    const detail = await screen.findByTestId('vault-lesson-detail')
    expect(within(detail).getByTestId('vault-lesson-closed')).toHaveTextContent('Rejected by the challenger')
    expect(within(detail).getByTestId('vault-lesson-closed-reason')).toHaveTextContent('A style preference, not a lesson.')
  })

  it('has three distinct empties, and a failed read is never one of them', { timeout: 10000 }, async () => {
    lessons = lessons.filter((l) => l.lesson.state !== 'retired')
    const { unmount } = render(<Screen start="retired" />, { wrapper })
    expect(await screen.findByTestId('vault-lessons-none-in-state')).toHaveTextContent('No lesson is retired')
    fireEvent.click(screen.getByRole('button', { name: 'Show all lessons' }))
    await screen.findByRole('list', { name: 'Lessons' })
    fireEvent.change(screen.getByLabelText('Search the vault'), { target: { value: 'zebra' } })
    expect(await screen.findByTestId('vault-lessons-no-match')).toHaveTextContent('No lesson matches “zebra”')
    unmount()

    lessons = []
    const second = render(<Screen />, { wrapper })
    expect(await screen.findByTestId('vault-lessons-none')).toHaveTextContent('No lessons yet')
    second.unmount()

    lessonsRoute = () => ({ status: 500, body: { detail: 'The vault could not be read.' } })
    render(<Screen />, { wrapper })
    // The read is tried three times before it is said to have failed (as the map's is).
    const error = await screen.findByTestId('vault-lessons-error', {}, { timeout: 6000 })
    expect(error).toHaveAttribute('role', 'alert')
    expect(screen.queryByTestId('vault-lessons-none')).toBeNull()
    expect(within(error).getByRole('button', { name: 'Try again' })).toBeInTheDocument()
    // An unread count is not a zero.
    expect(within(screen.getByRole('radiogroup', { name: 'Lesson state' })).getByRole('radio', { name: 'Retired' })).not.toHaveTextContent('0')
  })

  it('offers no Lessons filter on a Hub that predates them', async () => {
    lessonsRoute = () => ({ status: 404, body: { detail: 'Not Found' } })
    render(<Screen start={null} />, { wrapper })
    await screen.findByTestId('vault-page')
    await waitFor(() => expect(calls.some((c) => c.url.endsWith('/vault/lessons'))).toBe(true))
    expect(screen.queryByTestId('vault-side-lessons')).toBeNull()
  })
})

describe('the Lessons filter’s address', () => {
  it('round-trips the filter and state', () => {
    for (const filter of ['all', 'candidate', 'promoted', 'rejected', 'retired'] as const) {
      const search = serializeDestination(vaultDestination('proj-a', filter))
      expect(parseDestination(search)).toEqual(vaultDestination('proj-a', filter))
    }
    expect(serializeDestination(vaultDestination('proj-a', 'retired'))).toBe('?project=proj-a&tab=vault&view=lessons&state=retired')
    expect(serializeDestination(vaultDestination('proj-a', 'all'))).toBe('?project=proj-a&tab=vault&view=lessons')
    expect(parseDestination('?project=proj-a&tab=vault&view=lessons&state=bogus')).toEqual(vaultDestination('proj-a', 'all'))
    expect(parseDestination('?project=proj-a&tab=vault')).toEqual({ kind: 'project', projectId: 'proj-a', tab: 'vault' })
  })
})
