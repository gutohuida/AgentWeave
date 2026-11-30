import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, act } from '@testing-library/react'
import { QueryClient, QueryClientProvider, useQuery, type QueryKey } from '@tanstack/react-query'
import { useConfigStore } from '@/store/configStore'
import { useSSE, cancelReconnect, __resetSSEStateForTest, GATHER_SPACING_MS } from '@/hooks/useSSE'
import { useAgentChatHistory, useAgentRecentChat } from '@/api/agentChat'
import { useAgentTimeline, useAgentOutput, useAgents } from '@/api/agents'
import { useCheckpoints, useProjectCheckpoints } from '@/api/checkpoints'
import { useLogs } from '@/api/logs'
import { usePendingPermissionRequests } from '@/api/permissions'
import { useQueuedEntries, useQueueStatus } from '@/api/queue'
import { useSpecEvents } from '@/api/spec'
import { useSessionSync } from '@/api/status'
import { useUpdateTask } from '@/api/tasks'

// `live-updates-stop-causing-request-bursts` (spdoc-8cf55f0e5d0f), task gather-events: stream
// events are gathered into one refetch per resource (FR-1, FR-2), the event-to-resource map is
// what it was (FR-3), and a click, the open chat and a reconnect are not gathered (FR-4, FR-5,
// FR-8). Driven through the real stream, with fake timers and a fetch counting requests per path.

// @ts-expect-error no node typings in the UI project
const fs = (await import('node:fs')) as { readFileSync: (p: string, enc: string) => string }

const P = 'p'
const enc = new TextEncoder()
let push: (text: string) => void = () => {}
let drop: () => void = () => {}
let streamFails = false
let hits: Record<string, number> = {}
let hold: ((path: string) => Promise<Response> | null) | null = null

function frame(type: string, data: object): string {
  return `event: ${type}\ndata: ${JSON.stringify({ project_id: P, ...data })}\n\n`
}

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
}

function bodyFor(path: string): unknown {
  if (path.includes('/chat/')) return { conversation_id: 'c1', session_id: null, agent: 'a', entries: [], runs: {} }
  if (path.endsWith('/tasks')) return { tasks: [], total: 0, has_more: false }
  if (path.match(/\/tasks\/[^/]+$/)) return { id: 't1', status: 'approved' }
  return []
}

function installFetch() {
  ;(globalThis as unknown as { fetch: unknown }).fetch = vi.fn().mockImplementation(async (url: string, init?: RequestInit) => {
    const path = String(url).replace(/^https?:\/\/[^/]+/, '')
    if (path.endsWith('/api/v1/events')) {
      if (streamFails) throw new Error('down')
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          push = (text) => controller.enqueue(enc.encode(text))
          drop = () => controller.close()
        },
      })
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
    }
    const name = `${init?.method ?? 'GET'} ${path.split('?')[0]}`
    hits[name] = (hits[name] ?? 0) + 1
    const held = hold?.(path)
    if (held) return held
    return json(bodyFor(path))
  })
}

/** A query read through the mocked fetch, so its requests are counted under `path`. */
function useRead(queryKey: QueryKey, path: string) {
  return useQuery({
    queryKey,
    queryFn: async () => (await fetch(`http://hub.test${path}`)).json(),
    staleTime: Infinity,
  })
}

const get = (path: string) => hits[`GET ${path}`] ?? 0

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

function newClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } })
}

beforeEach(() => {
  __resetSSEStateForTest()
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
  hits = {}
  hold = null
  streamFails = false
  useConfigStore.setState({
    apiKey: 'aw_live_TESTKEY',
    hubUrl: 'http://hub.test',
    selectedProjectId: P,
    isConfigured: true,
    bootstrapState: 'ready',
  })
  installFetch()
})

afterEach(() => {
  cancelReconnect()
  __resetSSEStateForTest()
  vi.useRealTimers()
})

describe('burst-of-events-one-fetch (FR-1)', () => {
  it('a run end, its task moving and two screens asking cost one request per resource', async () => {
    function Tab() {
      useSSE()
      useRead(['project', P, 'overview', 0], '/overview')
      useRead(['project', P, 'tasks', { excludeArchivedCompleted: true }], '/tasks')
      useRead(['project', P, 'builds'], '/builds')
      useRead(['project', P, 'builds', 'read', 'b1'], '/builds/b1/tasks')
      useRead(['project', P, 'loops', { includeArchived: false }], '/loops')
      useRead(['project', P, 'specs'], '/specs')
      useSpecEvents()
      // A chat history hook for a conversation other than the one whose run ended.
      useAgentChatHistory('a', 'c2')
      return null
    }
    render(
      <QueryClientProvider client={newClient()}>
        <Tab />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    hits = {}
    push(frame('run_completed', { agent: 'a', run_id: 'r1', conversation_id: 'c1', task_id: 't1' }))
    await advance(100)
    push(frame('task_updated', { id: 't1', status: 'completed' }))
    await advance(150)
    push(frame('workspace_prepared', { agent: 'a', task_id: 't1' }))
    await advance(150)
    push(frame('queue_entry_delivered', { agent: 'a', conversation_id: 'c2' }))
    push(frame('spec_updated', { path: 'spec/changes/x/spec.json' }))
    await advance(GATHER_SPACING_MS * 3)
    for (const path of ['/overview', '/tasks', '/builds', '/builds/b1/tasks', '/loops', '/specs']) {
      expect([path, get(path)]).toEqual([path, 1])
    }
    expect(get('/api/v1/projects/p/agent/a/chat/c2')).toBe(1)
  })
})

describe('change-shown-within-a-second (FR-2)', () => {
  it('a task_updated reads the tasks list within a second, and once more after an in-flight read answers', async () => {
    let release: (() => void) | null = null
    function Board() {
      useSSE()
      useRead(['project', P, 'tasks', {}], '/tasks')
      return null
    }
    render(
      <QueryClientProvider client={newClient()}>
        <Board />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    expect(get('/tasks')).toBe(1)
    push(frame('task_updated', { id: 't1', status: 'completed' }))
    await advance(1000)
    expect(get('/tasks')).toBe(2)

    // The next read hangs: an event while it is in flight is answered by one read after it.
    hold = (path) =>
      path === '/tasks' ? new Promise<Response>((resolve) => (release = () => resolve(json(bodyFor(path))))) : null
    await advance(GATHER_SPACING_MS)
    push(frame('task_updated', { id: 't1', status: 'approved' }))
    await advance(1000)
    expect(get('/tasks')).toBe(3)
    hold = null
    push(frame('task_updated', { id: 't1', status: 'approved' }))
    push(frame('task_updated', { id: 't2', status: 'approved' }))
    await advance(GATHER_SPACING_MS * 2)
    expect(get('/tasks')).toBe(3)
    await act(async () => {
      release?.()
    })
    await advance(50)
    expect(get('/tasks')).toBe(4)
    await advance(GATHER_SPACING_MS * 3)
    expect(get('/tasks')).toBe(4)
  })
})

// The fixture LUSCR-1 captured from master (`captureEventResourceMap.test.tsx`); never regenerated here.
type MapFixture = {
  payload: Record<string, unknown>
  catalogue: QueryKey[]
  events: Record<string, { tab: QueryKey[]; tab_after_debounce: QueryKey[]; screens: QueryKey[] }>
}
const FIXTURE = JSON.parse(fs.readFileSync('src/__tests__/fixtures/eventResourceMap.json', 'utf-8')) as MapFixture

function sseEventTypes(): string[] {
  const source = fs.readFileSync('src/hooks/useSSE.ts', 'utf-8')
  const body = source.split('const SSE_EVENT_TYPES = [')[1].split(']')[0]
  return [...body.matchAll(/^\s*'([a-z_]+)',/gm)].map((m) => m[1])
}

/** The keys this task may add to an event type's entry (criterion map-unchanged): none of them yet,
 *  the timers task adds them. */
function allowedAdditions(type: string, key: string): boolean {
  const k = JSON.parse(key) as unknown[]
  if (/^(run_|task_checks_)/.test(type) && k[2] === 'buildFigures') return true
  if (/^manager_run_(started|ended)$/.test(type) && k[2] === 'manager') {
    return k[3] === 'retrospectives' || k[3] === 'pre-mortems' || (k[3] === 'runs' && k[4] === 'log')
  }
  return false
}

describe('map-unchanged (FR-3)', () => {
  it('every event type still refreshes every key the captured map records for it', async () => {
    function Screens() {
      useSSE()
      useSpecEvents()
      useAgentChatHistory('a', 'c1')
      useAgentRecentChat('a')
      useAgentTimeline('a')
      useAgentOutput('a')
      useCheckpoints('c1')
      useProjectCheckpoints()
      useLogs({ live: true })
      usePendingPermissionRequests()
      useQueuedEntries('a')
      useQueueStatus('a')
      useSessionSync()
      return null
    }
    // gcTime: the loop moves the clock 4 s per event type, and past the default 5 minutes the
    // catalogue keys nothing observes would be collected and read as lost.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } } })
    client.setQueryData(['projects'], [{ id: P, setup: { items: [{ key: 'specification' }], dismissed: [] } }])
    const cache = client.getQueryCache()
    for (const queryKey of FIXTURE.catalogue) {
      if (!cache.find({ queryKey, exact: true })) cache.build(client, { queryKey })
    }
    const asked = new Set<string>()
    const original = client.invalidateQueries.bind(client)
    client.invalidateQueries = ((filters?: Parameters<QueryClient['invalidateQueries']>[0], options?: unknown) => {
      cache.findAll(filters ?? {}).forEach((q) => asked.add(JSON.stringify(q.queryKey)))
      return original(filters, options as never)
    }) as QueryClient['invalidateQueries']
    render(
      <QueryClientProvider client={client}>
        <Screens />
      </QueryClientProvider>,
    )
    await advance(4000)
    const types = sseEventTypes()
    expect(types.filter((t) => !(t in FIXTURE.events))).toEqual([])
    const missing: string[] = []
    const added: string[] = []
    for (const type of types) {
      asked.clear()
      push(`event: ${type}\ndata: ${JSON.stringify(FIXTURE.payload)}\n\n`)
      // Past the gathering window and the 3 s debounces (ledger, stats, projects).
      await advance(4000)
      const entry = FIXTURE.events[type]
      const expected = new Set([...entry.tab, ...entry.tab_after_debounce, ...entry.screens].map((k) => JSON.stringify(k)))
      expected.forEach((k) => !asked.has(k) && missing.push(`${type} lost ${k}`))
      asked.forEach((k) => !expected.has(k) && !allowedAdditions(type, k) && added.push(`${type} added ${k}`))
    }
    expect(missing).toEqual([])
    expect(added).toEqual([])
  }, 120_000)
})

describe('click-refreshes-at-once (FR-4)', () => {
  it("approving a task sends the mutation's refetches before 100 ms, with no window", async () => {
    let approve: ((id: string) => void) | null = null
    function Board() {
      useSSE()
      useRead(['project', P, 'tasks', {}], '/tasks')
      useRead(['project', P, 'tasks', 't1', 'moves'], '/tasks/t1/moves')
      const update = useUpdateTask()
      approve = (id) => update.mutate({ id, status: 'approved' })
      return null
    }
    render(
      <QueryClientProvider client={newClient()}>
        <Board />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    hits = {}
    await act(async () => {
      approve?.('t1')
    })
    await advance(99)
    expect(hits['PATCH /api/v1/projects/p/tasks/t1']).toBe(1)
    expect(get('/tasks')).toBeGreaterThanOrEqual(1)
    expect(get('/tasks/t1/moves')).toBeGreaterThanOrEqual(1)
  })
})

describe('chat-run-end-immediate (FR-5)', () => {
  it('output lines cost no request, and the run end reads the history and the roster before 100 ms', async () => {
    function Chat() {
      useAgents()
      useAgentChatHistory('a', 'c1')
      return null
    }
    render(
      <QueryClientProvider client={newClient()}>
        <Chat />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    expect(get('/api/v1/projects/p/agent/a/chat/c1')).toBe(1)
    expect(get('/api/v1/projects/p/agents')).toBe(1)
    hits = {}
    for (let i = 0; i < 5; i += 1) {
      push(
        frame('agent_output', {
          agent: 'a',
          conversation_id: 'c1',
          id: `line-${i}`,
          content: `line ${i}`,
          timestamp: new Date(Date.now()).toISOString(),
          run_id: 'r1',
        }),
      )
      await advance(200)
    }
    await advance(GATHER_SPACING_MS * 2)
    expect(hits).toEqual({})
    push(frame('run_completed', { agent: 'a', run_id: 'r1', conversation_id: 'c1' }))
    await advance(99)
    expect(get('/api/v1/projects/p/agent/a/chat/c1')).toBe(1)
    expect(get('/api/v1/projects/p/agents')).toBe(1)
    // The tab's own gathered ask for the roster is answered by that read, not sent again.
    await advance(GATHER_SPACING_MS * 2)
    expect(get('/api/v1/projects/p/agents')).toBe(1)
  })

  it("the open chat's agent starting a turn shows as working before 100 ms", async () => {
    function Chat() {
      useAgents()
      useAgentChatHistory('a', 'c1')
      return null
    }
    render(
      <QueryClientProvider client={newClient()}>
        <Chat />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    hits = {}
    push(frame('run_started', { agent: 'a', run_id: 'r2' }))
    await advance(99)
    expect(get('/api/v1/projects/p/agents')).toBe(1)
  })
})

describe('reconnect-refreshes-mounted-only (FR-8)', () => {
  it('a 5 s drop reads each board resource once and leaves the cached evidence list alone', async () => {
    const client = newClient()
    client.setQueryData(['project', P, 'specEvidence', 'spec/changes/x/spec.json', 'FR-1'], [])
    function Board() {
      useSSE()
      useRead(['project', P, 'tasks', {}], '/tasks')
      useRead(['project', P, 'builds'], '/builds')
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Board />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    hits = {}
    // The stream ends; the first retry (3 s later) finds the Hub down, the second (6 s) connects.
    streamFails = true
    await act(async () => {
      drop()
    })
    await advance(3500)
    streamFails = false
    await advance(3000)
    expect(get('/tasks')).toBe(1)
    expect(get('/builds')).toBe(1)
    expect(Object.keys(hits).filter((k) => k.includes('evidence'))).toEqual([])
    expect(client.getQueryState(['project', P, 'specEvidence', 'spec/changes/x/spec.json', 'FR-1'])?.isInvalidated).toBe(true)
  })
})
