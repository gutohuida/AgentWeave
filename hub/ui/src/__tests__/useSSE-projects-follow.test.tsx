import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, act } from '@testing-library/react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { useConfigStore } from '@/store/configStore'
import { useSSE, cancelReconnect, __resetSSEStateForTest, GATHER_SPACING_MS } from '@/hooks/useSSE'

// The project collection is read over every registered project. Once read on its own 3 s debounce
// (TSBVD-11), it then answered 2.3-3.0 s after the run events that moved it, outside the gathered
// window (`drive-build-tab-calm`, drive runs 021029 and 021536, LUSCR-5). It is now gathered with
// the stage reads, sent after them in the same check, and read once however many events ask.
const enc = new TextEncoder()
let push: (text: string) => void = () => {}

function frame(type: string, data: object): string {
  return `event: ${type}\ndata: ${JSON.stringify({ project_id: 'p', ...data })}\n\n`
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

describe('run events and heartbeats read the stage first and the project collection after', () => {
  beforeEach(() => {
    __resetSSEStateForTest()
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
    useConfigStore.setState({
      apiKey: 'aw_live_TESTKEY',
      hubUrl: 'http://hub.test',
      selectedProjectId: 'p',
      isConfigured: true,
      bootstrapState: 'ready',
    })
    ;(globalThis as unknown as { fetch: unknown }).fetch = vi.fn().mockImplementation(async () => {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          push = (text) => controller.enqueue(enc.encode(text))
        },
      })
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
    })
  })

  afterEach(() => {
    cancelReconnect()
    __resetSSEStateForTest()
    vi.useRealTimers()
  })

  it.each([
    ['run_started', { agent: 'Developer', run_id: 'run-1' }],
    ['run_completed', { agent: 'Developer', run_id: 'run-1' }],
    ['agent_heartbeat', { agent: 'Developer' }],
  ])('%s reads the task list and then the project collection, once each, within a second', async (type, data) => {
    const order: string[] = []
    function Probe() {
      useSSE()
      useQuery({ queryKey: ['projects'], queryFn: async () => order.push('projects'), staleTime: Infinity })
      useQuery({ queryKey: ['project', 'p', 'tasks'], queryFn: async () => order.push('tasks'), staleTime: Infinity })
      return null
    }
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <Probe />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    order.length = 0
    push(frame(type, data))
    push(frame(type, data))
    await advance(200)
    push(frame(type, data))
    await advance(GATHER_SPACING_MS - 200)
    expect(order).toEqual(['tasks', 'projects'])
    await advance(GATHER_SPACING_MS * 4)
    expect(order).toEqual(['tasks', 'projects'])
  })

  it('an event while the collection is being read is answered by one read after it, a second after the first', async () => {
    let release: (() => void) | null = null
    let reads = 0
    function Probe() {
      useSSE()
      useQuery({
        queryKey: ['projects'],
        queryFn: () => {
          reads += 1
          return reads === 2 ? new Promise((resolve) => (release = () => resolve(reads))) : Promise.resolve(reads)
        },
        staleTime: Infinity,
      })
      return null
    }
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <Probe />
      </QueryClientProvider>,
    )
    await advance(GATHER_SPACING_MS * 2)
    push(frame('run_started', { agent: 'Developer', run_id: 'run-1' }))
    await advance(GATHER_SPACING_MS)
    expect(reads).toBe(2)
    // The read hangs for two seconds; every event meanwhile is owed one read after it answers.
    for (let i = 0; i < 4; i++) {
      push(frame('agent_heartbeat', { agent: 'Developer' }))
      await advance(500)
    }
    expect(reads).toBe(2)
    await act(async () => {
      release?.()
    })
    await advance(50)
    expect(reads).toBe(3)
    await advance(GATHER_SPACING_MS * 3)
    expect(reads).toBe(3)
  })
})
