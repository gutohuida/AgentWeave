import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, act } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useConfigStore } from '@/store/configStore'
import { useSSE, cancelReconnect, __resetSSEStateForTest, __setIdleTimeoutForTest } from '@/hooks/useSSE'
import { useBuildRead } from '@/api/buildRead'
import { useBuildFigures } from '@/api/buildFigures'
import { useTaskChecks } from '@/api/tasks'
import { useConversationChanges } from '@/api/changes'
import { useBuildRetrospectives, useManagerActivity, usePreMortems } from '@/api/manager'

// `live-updates-stop-causing-request-bursts` (spdoc-8cf55f0e5d0f), task timers: timers stay only
// where data moves without an event (FR-6, FR-7, FR-9, FR-10). Driven through the real stream with
// fake timers and a fetch counting requests per path.

const P = 'p'
const enc = new TextEncoder()
let push: (text: string) => void = () => {}
let hits: Record<string, number> = {}
let checksBody: unknown = { configured: true, running: true, runs: [{ state: 'running' }] }
let buildRunning = true

function frame(type: string, data: object): string {
  return `event: ${type}\ndata: ${JSON.stringify({ project_id: P, ...data })}\n\n`
}

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
}

function bodyFor(path: string): unknown {
  if (path.includes('/builds/b1/tasks')) return { build: { state: buildRunning ? 'running' : 'done' }, tasks: [] }
  if (path.includes('/figures')) return { id: 'b1', runs: 0 }
  if (path.endsWith('/checks')) return checksBody
  if (path.includes('/changes')) return { state: 'ok', agent: 'a', turn: [], since_base: [], running: true, working_now: [] }
  if (path.includes('/manager/activity')) return { firings: [] }
  if (path.includes('retrospectives')) return { retrospectives: [] }
  if (path.includes('pre-mortems')) return { pre_mortems: [] }
  return []
}

function installFetch() {
  ;(globalThis as unknown as { fetch: unknown }).fetch = vi.fn().mockImplementation(async (url: string) => {
    const path = String(url).replace(/^https?:\/\/[^/]+/, '')
    if (path.endsWith('/api/v1/events')) {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          push = (text) => controller.enqueue(enc.encode(text))
        },
      })
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
    }
    const name = path.split('?')[0]
    hits[name] = (hits[name] ?? 0) + 1
    return json(bodyFor(path))
  })
}

const get = (suffix: string) =>
  Object.entries(hits)
    .filter(([path]) => path.endsWith(suffix))
    .reduce((n, [, count]) => n + count, 0)

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

function mount(Tab: () => null) {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 5000 } } })}>
      <Tab />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  __resetSSEStateForTest()
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
  hits = {}
  buildRunning = true
  checksBody = { configured: true, running: true, runs: [{ state: 'running' }] }
  useConfigStore.setState({
    apiKey: 'aw_live_TESTKEY',
    hubUrl: 'http://hub.test',
    selectedProjectId: P,
    isConfigured: true,
    bootstrapState: 'ready',
  })
  __setIdleTimeoutForTest(10 * 60_000)
  installFetch()
})

afterEach(() => {
  cancelReconnect()
  __resetSSEStateForTest()
  vi.useRealTimers()
})

describe('idle-spec-page-silent / running-build-no-timer (FR-6)', () => {
  it('a spec page and a running build send nothing in a quiet minute', async () => {
    mount(function Tab() {
      useSSE()
      useBuildRead('b1')
      useBuildRetrospectives('spec/changes/x/spec.json')
      usePreMortems('spec/changes/x/spec.json')
      useManagerActivity()
      return null
    })
    await advance(2000)
    hits = {}
    await advance(60_000)
    expect(hits).toEqual({})
  })
})

describe('announced-data-follows-events (FR-6)', () => {
  it('manager_run_ended re-reads retrospectives, pre-mortems and activity once within a second', async () => {
    mount(function Tab() {
      useSSE()
      useBuildRetrospectives('spec/changes/x/spec.json')
      usePreMortems('spec/changes/x/spec.json')
      useManagerActivity()
      return null
    })
    await advance(2000)
    hits = {}
    push(frame('manager_run_ended', { run_id: 'm1', job: 'build-retrospective' }))
    await advance(1000)
    expect(get('/retrospectives')).toBe(1)
    expect(get('/pre-mortems')).toBe(1)
    expect(get('/manager/activity')).toBe(1)
  })
})

describe('figures-every-fifteen-seconds (FR-9)', () => {
  it('reads at 15 s, restarts on an event, never in between', async () => {
    mount(function Tab() {
      useSSE()
      useBuildFigures([{ id: 'b1', state: 'running' }])
      return null
    })
    await advance(1000)
    expect(get('/figures')).toBe(1)
    await advance(14_000) // 15 s after the first request
    expect(get('/figures')).toBe(2)
    await advance(14_000)
    expect(get('/figures')).toBe(2)
    await advance(1_500) // ~30 s
    expect(get('/figures')).toBe(3)
    await advance(13_000)
    expect(get('/figures')).toBe(3)
    push(frame('task_checks_finished', { task_id: 't1' }))
    await advance(1_000)
    expect(get('/figures')).toBe(4)
    await advance(13_000) // the 15 s restarted at the event's read
    expect(get('/figures')).toBe(4)
    await advance(2_500)
    expect(get('/figures')).toBe(5)
  })

  it('reads a finished build once', async () => {
    mount(function Tab() {
      useSSE()
      useBuildFigures([{ id: 'b1', state: 'done' as never }])
      return null
    })
    await advance(60_000)
    expect(get('/figures')).toBe(1)
  })
})

describe('pre-review-checks-no-timer / landing-keeps-timer (FR-10)', () => {
  it('pre-review checks follow their events, not a timer', async () => {
    mount(function Tab() {
      useSSE()
      useTaskChecks('t1', true)
      return null
    })
    await advance(1000)
    hits = {}
    await advance(30_000)
    expect(get('/checks')).toBe(0)
    checksBody = { configured: true, running: false, runs: [{ state: 'passed' }] }
    push(frame('task_checks_finished', { task_id: 't1' }))
    await advance(1000)
    expect(get('/checks')).toBe(1)
  })

  it('a queued landing is read about every 5 seconds', async () => {
    checksBody = { configured: true, running: false, runs: [], landing: { state: 'queued' } }
    mount(function Tab() {
      useTaskChecks('t1', true)
      return null
    })
    await advance(1000)
    hits = {}
    await advance(15_000)
    expect(get('/checks')).toBeGreaterThanOrEqual(2)
    expect(get('/checks')).toBeLessThanOrEqual(4)
  })
})

describe('changes-quiet-when-agent-quiet (FR-7)', () => {
  it('follows output lines at most once per 3 s and the turn end, with no timer', async () => {
    mount(function Tab() {
      useSSE()
      useConversationChanges('c1')
      return null
    })
    await advance(1000)
    await advance(30_000)
    expect(get('/changes')).toBe(1)
    for (let i = 0; i < 10; i++) {
      push(frame('agent_output', { agent: 'a', conversation_id: 'c1', id: `o${i}`, content: 'x' }))
      await advance(150)
    }
    await advance(4000)
    expect(get('/changes')).toBe(2)
    const before = get('/changes')
    push(frame('run_completed', { agent: 'a', run_id: 'r1', conversation_id: 'c1' }))
    await advance(1500)
    expect(get('/changes')).toBe(before + 1)
    await advance(30_000)
    expect(get('/changes')).toBe(before + 1)
  })
})
