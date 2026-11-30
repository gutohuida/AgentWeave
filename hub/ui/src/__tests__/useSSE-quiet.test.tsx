import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, waitFor, act } from '@testing-library/react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { useConfigStore } from '@/store/configStore'
import { useSSE, cancelReconnect, __resetSSEStateForTest, GATHER_MS, GATHER_SPACING_MS } from '@/hooks/useSSE'

// The quiet notice appears and clears live: both events refetch the agent roster and the builds.
const enc = new TextEncoder()
let push: (text: string) => void = () => {}

function frame(type: string, data: object): string {
  return `event: ${type}\ndata: ${JSON.stringify({ project_id: 'p', ...data })}\n\n`
}

describe('run_quiet and run_quiet_cleared', () => {
  beforeEach(() => {
    __resetSSEStateForTest()
    useConfigStore.setState({ apiKey: 'aw_live_TESTKEY', hubUrl: 'http://hub.test', selectedProjectId: 'p', isConfigured: true, bootstrapState: 'ready' })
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
  })

  it.each(['run_quiet', 'run_quiet_cleared'])('%s refetches the agent roster and the builds', async (type) => {
    let agents = 0
    let builds = 0
    let unrelated = 0
    function Probe() {
      useSSE()
      useQuery({ queryKey: ['project', 'p', 'agents'], queryFn: async () => ++agents, staleTime: Infinity })
      useQuery({ queryKey: ['project', 'p', 'builds', 'read', 'b-1'], queryFn: async () => ++builds, staleTime: Infinity })
      useQuery({ queryKey: ['project', 'p', 'mainAgainstGitHub'], queryFn: async () => ++unrelated, staleTime: Infinity })
      return null
    }
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <Probe />
      </QueryClientProvider>,
    )
    await waitFor(() => expect(agents + builds + unrelated).toBe(3))
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30))
      push(frame(type, { run_id: 'run-1', agent: 'Coder' }))
      // Stream refreshes are gathered: past the window and the spacing from the mount's reads.
      await new Promise((r) => setTimeout(r, GATHER_MS + GATHER_SPACING_MS + 150))
    })
    expect(agents).toBe(2)
    expect(builds).toBe(2)
    expect(unrelated).toBe(1)
  })
})
