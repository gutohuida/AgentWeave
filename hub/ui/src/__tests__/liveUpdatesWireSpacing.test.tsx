import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, act } from '@testing-library/react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { useConfigStore } from '@/store/configStore'
import { useSSE, cancelReconnect, __resetSSEStateForTest, GATHER_MS, GATHER_SPACING_MS } from '@/hooks/useSSE'
import { getJson } from '@/api/client'
import { buildReadKey, useBuildRead } from '@/api/buildRead'
import { useProjectConversations } from '@/api/agentChat'

// `live-updates-stop-causing-request-bursts` (spdoc-8cf55f0e5d0f), task drive-calm-residue (LUSCR-5):
// what the acceptance drive still found after the gatherer (runs 021029, 021536). A check's later
// requests leave the browser late, queued for the tab's few connections, so the spacing between two
// reads of one resource holds between the requests as sent; and the build read's own ask for the
// task list is answered by a task list read sent beside it.

/** Resource Timing, as the browser reports it: each request's entry, with when it left. */
let report: ((entries: PerformanceResourceTiming[]) => void) | null = null
class FakeObserver {
  constructor(callback: (list: { getEntries: () => PerformanceEntry[] }) => void) {
    report = (entries) => callback({ getEntries: () => entries })
  }
  observe() {}
  disconnect() {}
}
vi.stubGlobal('PerformanceObserver', FakeObserver)

const P = 'p'
const HUB = 'http://hub.test'
const enc = new TextEncoder()
let push: (text: string) => void = () => {}
let hits: Record<string, number> = {}
/** How late each request to a path leaves after it is handed over. */
let lag: Record<string, number> = {}
let stage = 'building'

function frame(type: string, data: object): string {
  return `event: ${type}\ndata: ${JSON.stringify({ project_id: P, ...data })}\n\n`
}

function bodyFor(path: string): unknown {
  if (path.includes('/project/builds/')) {
    return { build: { id: 'b1', state: 'running' }, tasks: [{ id: 't1', stage, check_state: null }] }
  }
  return []
}

beforeEach(() => {
  __resetSSEStateForTest()
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date', 'performance'] })
  hits = {}
  lag = {}
  stage = 'building'
  useConfigStore.setState({ apiKey: 'aw_live_TESTKEY', hubUrl: HUB, selectedProjectId: P, isConfigured: true, bootstrapState: 'ready' })
  ;(globalThis as unknown as { fetch: unknown }).fetch = vi.fn().mockImplementation(async (url: string) => {
    const path = String(url).replace(HUB, '')
    if (path.endsWith('/api/v1/events')) {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          push = (text) => controller.enqueue(enc.encode(text))
        },
      })
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
    }
    hits[path] = (hits[path] ?? 0) + 1
    const handed = performance.now()
    const late = lag[path] ?? 0
    await new Promise((r) => setTimeout(r, late + 20))
    report?.([{ name: String(url), startTime: handed, requestStart: handed + late } as PerformanceResourceTiming])
    return new Response(JSON.stringify(bodyFor(path)), { status: 200, headers: { 'Content-Type': 'application/json' } })
  })
})

afterEach(() => {
  cancelReconnect()
  __resetSSEStateForTest()
  vi.useRealTimers()
})

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

const TASKS = `/api/v1/projects/${P}/tasks`
const READ = `/api/v1/projects/${P}/project/builds/b1/tasks`

describe('drive-build-tab-calm: spacing holds between requests as sent (FR-1)', () => {
  it('a read that left 300 ms late answers the asks before it, and the next leaves a second after it', async () => {
    function Board() {
      useSSE()
      useQuery({ queryKey: ['project', P, 'tasks', {}], queryFn: () => getJson(TASKS), staleTime: Infinity })
      return null
    }
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <Board />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    expect(hits[TASKS]).toBe(1)
    lag[TASKS] = 300
    push(frame('task_updated', { id: 't1', status: 'completed' }))
    await advance(GATHER_MS)
    expect(hits[TASKS]).toBe(2) // handed over now, leaves 300 ms later
    await advance(100)
    // Before that read leaves: it answers this event too.
    push(frame('task_updated', { id: 't1', status: 'approved' }))
    await advance(300)
    // After it left: owed one read, a second after the last one left (GATHER_MS + 300 + 1000).
    push(frame('task_updated', { id: 't2', status: 'approved' }))
    await advance(850) // 1750 ms after the first event: the last read left at 800
    expect(hits[TASKS]).toBe(2)
    await advance(100)
    expect(hits[TASKS]).toBe(3)
    await advance(GATHER_SPACING_MS * 3)
    expect(hits[TASKS]).toBe(3)
  })

  it('an event landing 8 ms after a read is answered a second after that read, not past a second after the event', async () => {
    // Drive run 040036: a read left 8 ms before run_started, and the read owed to run_started left
    // 1.014 s after it, the spacing's slack added on top of a second from the earlier read.
    function Board() {
      useSSE()
      useQuery({ queryKey: ['project', P, 'tasks', {}], queryFn: () => getJson(TASKS), staleTime: Infinity })
      return null
    }
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <Board />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    push(frame('task_updated', { id: 't1', status: 'completed' }))
    await advance(GATHER_MS)
    expect(hits[TASKS]).toBe(2) // left now
    await advance(8)
    push(frame('run_started', { agent: 'a', run_id: 'r1', task_id: 't1' }))
    await advance(990) // 998 ms after the last read left: not yet
    expect(hits[TASKS]).toBe(2)
    await advance(4) // 1002 ms after it, 994 ms after the event
    expect(hits[TASKS]).toBe(3)
    await advance(GATHER_SPACING_MS * 3)
    expect(hits[TASKS]).toBe(3)
  })
})

describe('drive-build-tab-calm: a read sent a task later is spaced by when it left (FR-1)', () => {
  it('a conversation listing, sent by the coalesced reads after its query starts, is spaced by its own send', async () => {
    const CONV = `/api/v1/projects/${P}/conversations?lifecycle=open`
    function Rail() {
      useSSE()
      useProjectConversations(P)
      return null
    }
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <Rail />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    expect(hits[CONV]).toBe(1)
    lag[CONV] = 300
    push(frame('queue_entry_delivered', { agent: 'a', conversation_id: 'c1' }))
    await advance(GATHER_MS + 400)
    expect(hits[CONV]).toBe(2) // left at 800
    push(frame('run_started', { agent: 'a', run_id: 'r1', conversation_id: 'c1' }))
    await advance(850) // 1750: within a second of when the last one left
    expect(hits[CONV]).toBe(2)
    await advance(100)
    expect(hits[CONV]).toBe(3)
  })
})

describe('drive-build-tab-calm: the build read asks for the task list through the gatherer (FR-1)', () => {
  function View() {
    useSSE()
    useBuildRead('b1')
    useQuery({ queryKey: ['project', P, 'tasks', {}], queryFn: () => getJson(TASKS), staleTime: Infinity })
    return null
  }

  it('a run end reads the build and the task list once each, though the build read finds a stage moved', async () => {
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <View />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    expect([hits[READ], hits[TASKS]]).toEqual([1, 1])
    stage = 'landing'
    push(frame('run_completed', { agent: 'a', run_id: 'r1', task_id: 't1' }))
    await advance(GATHER_SPACING_MS * 4)
    expect([hits[READ], hits[TASKS]]).toEqual([2, 2])
  })

  it('a move only the build read found reads the task list once, gathered', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <View />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    stage = 'landing'
    await act(async () => {
      void client.invalidateQueries({ queryKey: buildReadKey(P, 'b1') })
    })
    await advance(100)
    expect([hits[READ], hits[TASKS]]).toEqual([2, 1])
    await advance(GATHER_MS)
    expect(hits[TASKS]).toBe(2)
    await advance(GATHER_SPACING_MS * 3)
    expect([hits[READ], hits[TASKS]]).toEqual([2, 2])
  })
})
