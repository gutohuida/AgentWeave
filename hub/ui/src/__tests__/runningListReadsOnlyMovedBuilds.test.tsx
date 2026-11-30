import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, act, cleanup } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useConfigStore } from '@/store/configStore'
import { cancelReconnect, useSSE, __resetSSEStateForTest } from '@/hooks/useSSE'
import { buildReadKey, useBuildRead } from '@/api/buildRead'
import { useRunningItems } from '@/components/panel/useRunningItems'
import { needsLine, type BuildRead, type BuildSummaryModel } from '@/components/builds/buildViewModel'

// `running-list-stops-re-reading-every-build-on-each-live-event` (spdoc-147b58969775): the Running
// list re-reads running builds on every event, and a finished one only when it finishes, starts
// again, or an event names it or a task its last read listed (FR-1, FR-2); its reads are sent at
// low priority, the build view's at high (FR-3); the build view still follows every event (FR-4).
// Driven through the real stream, with fake timers and a fetch counting requests per build.

const P = 'p'
const enc = new TextEncoder()
let push: (text: string) => void = () => {}
let reads: Record<string, number> = {}
let priorities: Record<string, Array<string | undefined>> = {}
let rows: Array<{ id: string; state: 'running' | 'finished' | 'stopped' }> = []
let answers: Record<string, BuildRead> = {}

function frame(type: string, data: object): string {
  return `event: ${type}\ndata: ${JSON.stringify({ project_id: P, ...data })}\n\n`
}

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
}

function row(id: string, state: 'running' | 'finished' | 'stopped') {
  return {
    id, document_id: `d-${id}`, document_title: `Doc ${id}`, state, driver: 'flow', level: 'reviewed', lead: null,
    loop_id: null, loop: null, tasks_total: 1, tasks_done: state === 'running' ? 0 : 1, tasks_landing: 0, landings: [],
    spent_usd: null, stop_reason: null, created_at: '2026-11-30T09:00:00Z', stopped_at: null, needs_operator: null,
    attention_dismissed: false, open_questions: 0, question: null,
  }
}

function answer(id: string, state: 'running' | 'finished' | 'stopped', title = `Doc ${id}`, stalled = false): BuildRead {
  return {
    build: {
      id, document_id: `d-${id}`, document_title: title, document_path: null, state, level: 'reviewed',
      created_at: '2026-11-30T09:00:00Z', stopped_at: null, stop_reason: null, needs_operator: null, attention_dismissed: false,
    },
    tasks: [{
      id: `t-${id}`, ref: `T-${id}`, title: 'Task', status: state === 'running' ? 'in_progress' : 'approved', declared: true,
      builder: 'Coder', checker: 'QA', last_change_at: null, needs_operator: stalled ? { kind: 'stalled' } : null,
      requirements: [], runs: [], send_backs: [],
    }],
    build_runs: [],
    as_of: '2026-11-30T10:00:00Z',
  } as unknown as BuildRead
}

function installFetch() {
  ;(globalThis as unknown as { fetch: unknown }).fetch = vi.fn().mockImplementation(async (url: string, init?: RequestInit & { priority?: string }) => {
    const path = String(url).replace(/^https?:\/\/[^/]+/, '').split('?')[0]
    if (path.endsWith('/api/v1/events')) {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          push = (text) => controller.enqueue(enc.encode(text))
        },
      })
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
    }
    const read = path.match(/\/project\/builds\/([^/]+)\/tasks$/)
    if (read) {
      const id = decodeURIComponent(read[1]!)
      reads[id] = (reads[id] ?? 0) + 1
      ;(priorities[id] ??= []).push(init?.priority)
      return json(answers[id])
    }
    if (path.endsWith('/project/builds')) return json({ builds: rows.map((r) => row(r.id, r.state)) })
    return json([])
  })
}

/** Two steps: a read answering inside the first is drawn, and anything it asks sent, in the second. */
async function advance(ms: number) {
  for (const step of [ms, ms]) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(step)
    })
  }
}

let summaries: Record<string, BuildSummaryModel | undefined> = {}

/** The app's own subscriber (`App.tsx`), so the stream runs whatever the Running list does. */
function RunningList() {
  useSSE()
  summaries = useRunningItems().buildSummaries
  return null
}

function BuildViewOn({ id }: { id: string }) {
  useBuildRead(id)
  return null
}

async function mount(extra: React.ReactNode = null) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <RunningList />
      {extra}
    </QueryClientProvider>,
  )
  await advance(3000)
  reads = {}
  priorities = {}
  return client
}

/** Past the gathering window and its spacing, and the reads the refresh sends. */
const settle = () => advance(3000)

beforeEach(() => {
  __resetSSEStateForTest()
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
  reads = {}
  priorities = {}
  summaries = {}
  rows = [{ id: 'run1', state: 'running' }, { id: 'fin1', state: 'finished' }, { id: 'fin2', state: 'finished' }]
  answers = { run1: answer('run1', 'running'), fin1: answer('fin1', 'finished'), fin2: answer('fin2', 'finished') }
  useConfigStore.setState({
    apiKey: 'aw_live_TESTKEY', hubUrl: 'http://hub.test', selectedProjectId: P, isConfigured: true, bootstrapState: 'ready',
  })
  installFetch()
})

afterEach(() => {
  cleanup()
  cancelReconnect()
  __resetSSEStateForTest()
  vi.useRealTimers()
})

describe('unit-event-refreshes-running-builds-only (FR-1)', () => {
  it('a task event of the running build reads that build again and no finished one', async () => {
    await mount()
    expect(summaries.fin1?.title).toBe('Doc fin1')
    push(frame('task_updated', { id: 't-run1', status: 'in_progress' }))
    await settle()
    expect(reads.run1).toBeGreaterThanOrEqual(1)
    expect(reads.fin1 ?? 0).toBe(0)
    expect(reads.fin2 ?? 0).toBe(0)
  })

  it('a run or check event naming no finished build reads none of them', async () => {
    await mount()
    push(frame('run_completed', { agent: 'Coder', run_id: 'r1' }))
    push(frame('task_checks_finished', { task_id: 't-other' }))
    await settle()
    expect(reads.run1).toBeGreaterThanOrEqual(1)
    expect(reads.fin1 ?? 0).toBe(0)
    expect(reads.fin2 ?? 0).toBe(0)
  })
})

describe('unit-finished-build-read-again-when-it-moves (FR-2)', () => {
  it('(a) the list says finished while its last read said running: read again, final summary shown', async () => {
    await mount()
    answers.run1 = answer('run1', 'finished', 'Doc run1 final', true)
    rows = rows.map((r) => (r.id === 'run1' ? { ...r, state: 'finished' } : r))
    push(frame('build_updated', { id: 'other-build' }))
    await settle()
    expect(reads.run1).toBeGreaterThanOrEqual(1)
    expect(summaries.run1?.title).toBe('Doc run1 final')
    expect(summaries.run1?.state).toBe('finished')
    expect(reads.fin1 ?? 0).toBe(0)
    // Once its final read is in, it is not read again on an event about something else.
    reads = {}
    push(frame('task_updated', { id: 't-unrelated' }))
    await settle()
    expect(reads.run1 ?? 0).toBe(0)
  })

  it('(b) a finished build that starts again is read again and followed', async () => {
    const client = await mount()
    answers.fin1 = answer('fin1', 'running', 'Doc fin1 reopened', true)
    rows = rows.map((r) => (r.id === 'fin1' ? { ...r, state: 'running' } : r))
    push(frame('build_updated', { id: 'other-build' }))
    await settle()
    expect(reads.fin1).toBeGreaterThanOrEqual(1)
    expect(summaries.fin1?.title).toBe('Doc fin1 reopened')
    expect(needsLine(client.getQueryData<BuildRead>(buildReadKey(P, 'fin1'))!)).toBe('T-fin1 is stalled')
    expect(reads.fin2 ?? 0).toBe(0)
  })

  it('(c) a task or check event carrying a task its last read listed reads that build again', async () => {
    const client = await mount()
    answers.fin1 = answer('fin1', 'finished', 'Doc fin1 after task', true)
    push(frame('task_updated', { id: 't-fin1', status: 'approved' }))
    await settle()
    expect(reads.fin1).toBe(1)
    expect(summaries.fin1?.title).toBe('Doc fin1 after task')
    expect(needsLine(client.getQueryData<BuildRead>(buildReadKey(P, 'fin1'))!)).toBe('T-fin1 is stalled')
    expect(reads.fin2 ?? 0).toBe(0)

    answers.fin2 = answer('fin2', 'finished', 'Doc fin2 after check')
    push(frame('task_checks_finished', { task_id: 't-fin2' }))
    await settle()
    expect(reads.fin2).toBe(1)
    expect(summaries.fin2?.title).toBe('Doc fin2 after check')
    expect(reads.fin1).toBe(1)
  })
})

describe('unit-running-list-reads-are-background (FR-3)', () => {
  it('the Running list’s build reads reach fetch at low priority; the build view’s at high', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <RunningList />
      </QueryClientProvider>,
    )
    await advance(3000)
    expect(priorities.run1).toEqual(['low'])
    expect(priorities.fin1).toEqual(['low'])
    expect(priorities.fin2).toEqual(['low'])
    cleanup()
    priorities = {}
    const both = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={both}>
        <BuildViewOn id="fin1" />
        <RunningList />
      </QueryClientProvider>,
    )
    await advance(3000)
    expect(priorities.fin1?.length).toBeGreaterThanOrEqual(1)
    expect(priorities.fin1!.every((p) => p === 'high')).toBe(true)
    expect(priorities.fin2).toEqual(['low'])
    // An event's refetch of the open build keeps the build view's priority.
    priorities = {}
    push(frame('run_completed', { agent: 'Coder' }))
    await settle()
    expect(priorities.fin1).toEqual(['high'])
    expect(priorities.run1).toEqual(['low'])
  })
})

describe('guard-build-view-refreshes-on-events (FR-4)', () => {
  // A guard: these hold before the change as after it.
  it('the build view open on a finished build the Running list also shows follows every event', async () => {
    await mount(<BuildViewOn id="fin1" />)
    push(frame('run_completed', { agent: 'Coder' }))
    await settle()
    expect(reads.fin1).toBe(1)
    push(frame('task_updated', { id: 't-unrelated' }))
    await settle()
    expect(reads.fin1).toBe(2)
  })

  it('and on a running build', async () => {
    await mount(<BuildViewOn id="run1" />)
    push(frame('run_started', { agent: 'Coder' }))
    await settle()
    expect(reads.run1).toBe(1)
  })
})
