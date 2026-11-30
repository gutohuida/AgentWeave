import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useConfigStore } from '@/store/configStore'
import { useSSE, getBufferedEvents, onSseReconnect, __resetSSEStateForTest, GATHER_SPACING_MS } from '@/hooks/useSSE'
import type { ReactNode } from 'react'

function makeSSEResponse(chunks: string[]): Response {
  const encoder = new TextEncoder()
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const c of chunks) controller.enqueue(encoder.encode(c))
      controller.close()
    },
  })
  return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
}

function withQueryClient(node: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return <QueryClientProvider client={client}>{node}</QueryClientProvider>
}

describe('S3 — useSSE auth: Authorization header, no ?token= in URL', () => {
  let fetchSpy: ReturnType<typeof vi.fn>
  let eventSourceCtorCount: number

  beforeEach(() => {
    __resetSSEStateForTest()
    fetchSpy = vi.fn()
    eventSourceCtorCount = 0
    function FakeEventSource() {
      eventSourceCtorCount++
    }
    ;(FakeEventSource as unknown as Record<string, unknown>).prototype = {
      close: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      onerror: null,
      onmessage: null,
      onopen: null,
      readyState: 1,
    }
    // @ts-expect-error - intentional global stub
    globalThis.EventSource = FakeEventSource
    globalThis.fetch = fetchSpy as unknown as typeof fetch
    useConfigStore.setState({
      apiKey: 'aw_live_TESTKEY123',
      hubUrl: 'http://hub.test',
      selectedProjectId: 'proj-test',
      isConfigured: true,
    })
  })

  afterEach(() => {
    __resetSSEStateForTest()
  })

  it('calls fetch with the events URL and an Authorization header (no ?token=)', async () => {
    fetchSpy.mockResolvedValue(makeSSEResponse([]))

    function Probe() {
      useSSE()
      return null
    }
    render(withQueryClient(<Probe />))

    await waitFor(() => expect(fetchSpy).toHaveBeenCalled())
    const [url, init] = fetchSpy.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('http://hub.test/api/v1/events')
    expect(url).not.toContain('?token=')
    expect(url).not.toContain('aw_live_')
    const headers = (init.headers ?? {}) as Record<string, string>
    expect(headers.Authorization).toBe('Bearer aw_live_TESTKEY123')
  })

  it('does not construct a raw EventSource (the legacy leak vector)', async () => {
    fetchSpy.mockResolvedValue(makeSSEResponse([]))

    function Probe() {
      useSSE()
      return null
    }
    render(withQueryClient(<Probe />))

    await waitFor(() => expect(fetchSpy).toHaveBeenCalled())
    expect(eventSourceCtorCount).toBe(0)
  })

  it('dispatches a named SSE event to the buffer and listeners when a chunk arrives', async () => {
    const payload = JSON.stringify({ id: 'msg-1', subject: 'hi' })
    fetchSpy.mockResolvedValue(
      makeSSEResponse([`event: message_created\ndata: ${payload}\n\n`])
    )

    const seen: string[] = []
    function Probe() {
      useSSE((e) => {
        seen.push(e.type)
      })
      return null
    }
    render(withQueryClient(<Probe />))

    await waitFor(() => expect(seen).toContain('message_created'))
    const buffered = getBufferedEvents()
    expect(buffered.some((b) => b.type === 'message_created')).toBe(true)
  })

  it('dispatches session_synced (broadcast by the CLI-roster sync endpoint, consumed by useAgents)', async () => {
    const payload = JSON.stringify({ agents: ['alice'] })
    fetchSpy.mockResolvedValue(
      makeSSEResponse([`event: session_synced\ndata: ${payload}\n\n`])
    )

    const seen: string[] = []
    function Probe() {
      useSSE((e) => {
        seen.push(e.type)
      })
      return null
    }
    render(withQueryClient(<Probe />))

    await waitFor(() => expect(seen).toContain('session_synced'))
  })

  it('dispatches job_created/job_updated/job_deleted/job_fired (broadcast by jobs.py and scheduler.py, previously dropped)', async () => {
    const frames = ['job_created', 'job_updated', 'job_deleted', 'job_fired']
      .map((type) => `event: ${type}\ndata: {"id":"job-1"}\n\n`)
      .join('')
    fetchSpy.mockResolvedValue(makeSSEResponse([frames]))

    const seen: string[] = []
    function Probe() {
      useSSE((e) => {
        seen.push(e.type)
      })
      return null
    }
    render(withQueryClient(<Probe />))

    await waitFor(() =>
      expect(seen).toEqual(expect.arrayContaining(['job_created', 'job_updated', 'job_deleted', 'job_fired']))
    )
  })

  it('dispatches run_started/run_completed/run_failed/run_stopped/run_interrupted (broadcast by agent_trigger.py/run_reconciliation.py, tasks 3.6/3.7/3.8)', async () => {
    const types = ['run_started', 'run_completed', 'run_failed', 'run_stopped', 'run_interrupted']
    const frames = types
      .map((type) => `event: ${type}\ndata: {"agent":"claude","run_id":"run-1"}\n\n`)
      .join('')
    fetchSpy.mockResolvedValue(makeSSEResponse([frames]))

    const seen: string[] = []
    function Probe() {
      useSSE((e) => {
        seen.push(e.type)
      })
      return null
    }
    render(withQueryClient(<Probe />))

    await waitFor(() => expect(seen).toEqual(expect.arrayContaining(types)))
  })

  it(
    'dispatches loop_stopped/loop_queue_exhausted/loop_archived/loop_control_changed/' +
      'loop_edit_staged/loop_edit_applied (task B6.4, 2026-08-18-a-loop-writes-its-own-queue — ' +
      'previously dropped, since none were in SSE_EVENT_TYPES)',
    async () => {
      const types = [
        'loop_stopped',
        'loop_queue_exhausted',
        'loop_archived',
        'loop_control_changed',
        'loop_edit_staged',
        'loop_edit_applied',
      ]
      const frames = types
        .map((type) => `event: ${type}\ndata: {"loop_id":"loop-1"}\n\n`)
        .join('')
      fetchSpy.mockResolvedValue(makeSSEResponse([frames]))

      const seen: string[] = []
      function Probe() {
        useSSE((e) => {
          seen.push(e.type)
        })
        return null
      }
      render(withQueryClient(<Probe />))

      await waitFor(() => expect(seen).toEqual(expect.arrayContaining(types)))
    }
  )

  it('invalidates the loops list and this loop_id on each of the six loop_* events, and on job_fired/a terminal run event', async () => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries')

    const frames = [
      'event: loop_queue_exhausted\ndata: {"project_id":"proj-1","loop_id":"loop-1"}\n\n',
      'event: loop_archived\ndata: {"project_id":"proj-1","id":"loop-2"}\n\n',
      'event: job_fired\ndata: {"project_id":"proj-1","id":"job-1"}\n\n',
      'event: run_completed\ndata: {"project_id":"proj-1","agent":"claude","run_id":"run-1"}\n\n',
    ].join('')
    fetchSpy.mockResolvedValue(makeSSEResponse([frames]))

    function Probe() {
      useSSE()
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>
    )

    await waitFor(() =>
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'loops', 'loop-1'] })
    )
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'loops', 'loop-2'] })
    // job_fired and a terminal run event invalidate the list even with no loop id in their own
    // payload — a firing's own job/run events don't name the loop, only the job/run.
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'loops'] })
  })

  it('refetches the Running tab builds when a task, a question, a run, a job or a build changes (FR-9)', async () => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const events = ['task_updated', 'question_asked', 'question_answered', 'run_completed', 'job_fired', 'build_updated', 'build_stopped']
    for (const type of events) {
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const invalidateSpy = vi.spyOn(client, 'invalidateQueries')
      fetchSpy.mockResolvedValue(makeSSEResponse([`event: ${type}
data: {"project_id":"proj-1","id":"x","agent":"claude","run_id":"run-1"}

`]))
      function Probe() {
        useSSE()
        return null
      }
      const view = render(
        <QueryClientProvider client={client}>
          <Probe />
        </QueryClientProvider>
      )
      await waitFor(() => expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'builds'] }), { timeout: 3000 })
      view.unmount()
    }
  })

  it('refetches the budget displays when the settings route changes the project (F237)', async () => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries')

    // `PUT /settings` broadcasts the merged settings; the stream stamps the project id.
    fetchSpy.mockResolvedValue(makeSSEResponse([
      'event: project_settings_updated\ndata: {"project_id":"proj-1","token_budget":5000}\n\n',
    ]))

    function Probe() {
      useSSE()
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>
    )

    await waitFor(() =>
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'accounting'] })
    )
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['projects'] })
    // The Overview's Collaboration block reads the stored settings, not the project summary
    // (the-settings-that-gate-collaboration-are-on-the-project-page FR-10).
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'settings'] })
  })

  it.each([
    ['shows', true, true],
    ['lists as dismissed', false, true],
    ['no longer carries', false, false],
  ])('spec_updated refetches the project list only while it %s the specification set-up item (PNSOS-5)', async (label, shown, expected) => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const item = { id: 'specification', key: 'specification', dismissable: true, agent: null, provider: null, reason: null, detail: null }
    const listed = label !== 'no longer carries'
    client.setQueryData(['projects'], [
      { id: 'proj-1', setup: { items: listed && shown ? [item] : [], dismissed: listed && !shown ? [item] : [] } },
    ])
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries')
    // What `create_spec_document` and the documents route broadcast; the stream stamps the project id.
    fetchSpy.mockResolvedValue(makeSSEResponse([
      'event: spec_updated\ndata: {"project_id":"proj-1","path":"spec/changes/x/spec.json","phase":"exploring"}\n\n',
    ]))

    function Probe() {
      useSSE()
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>
    )

    await waitFor(() => expect(getBufferedEvents().some((e) => e.type === 'spec_updated')).toBe(true))
    // Stream refreshes are gathered for a window before they are sent.
    await new Promise((resolve) => setTimeout(resolve, GATHER_SPACING_MS))
    const projectsCalls = invalidateSpy.mock.calls.filter(
      (c) => JSON.stringify((c[0] as { queryKey?: unknown[] })?.queryKey) === JSON.stringify(['projects']),
    )
    expect(projectsCalls.length > 0).toBe(expected)
  })

  it('refetches the project steps and every phase bar when the journey is saved', async () => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries')

    // `PUT /project/journey` broadcasts the saved keys; the stream stamps the project id.
    fetchSpy.mockResolvedValue(makeSSEResponse([
      'event: journey_updated\ndata: {"project_id":"proj-1","steps":["intake"]}\n\n',
    ]))

    function Probe() {
      useSSE()
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>
    )

    await waitFor(() =>
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'specJourney'] })
    )
    // The phase bar reads the journey off the documents view.
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'specDocuments'] })
  })

  it.each([
    ['task_updated', '{"project_id":"proj-1","id":"task-1","title":"t","status":"revision_needed"}'],
    ['build_updated', '{"project_id":"proj-1","id":"build-1","state":"stopped"}'],
    ['build_stopped', '{"project_id":"proj-1","build_id":"build-1","document_id":"spdoc-1","reason":"stopped"}'],
  ])('%s refreshes the spec views that show Building or Done (F1089)', async (type, data) => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries')
    fetchSpy.mockResolvedValue(makeSSEResponse([`event: ${type}
data: ${data}

`]))

    function Probe() {
      useSSE()
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>
    )

    for (const key of ['spec', 'specs', 'specDocuments']) {
      await waitFor(() =>
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', key] })
      )
    }
  })

  it('refetches the worktrees panel when a run or a task moves a checkout (F250)', async () => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries')

    fetchSpy.mockResolvedValue(makeSSEResponse([
      'event: run_started\ndata: {"project_id":"proj-1","agent":"claude","run_id":"run-1"}\n\n',
      'event: task_updated\ndata: {"project_id":"proj-1","id":"task-1","status":"approved"}\n\n',
    ]))

    function Probe() {
      useSSE()
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>
    )

    // Both events ask for it; arriving in one gathering window, they refresh it once.
    await waitFor(() => expect(getBufferedEvents().some((e) => e.type === 'task_updated')).toBe(true))
    await new Promise((resolve) => setTimeout(resolve, GATHER_SPACING_MS))
    const worktreeCalls = invalidateSpy.mock.calls.filter(
      ([filters]) => JSON.stringify(filters) === JSON.stringify({ queryKey: ['project', 'proj-1', 'worktrees'] }),
    )
    expect(worktreeCalls.length).toBe(1)
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'worktree-conflicts'] })
  })

  it('a session sync that removes an agent refreshes the rail and the conversations (F850)', async () => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries')

    fetchSpy.mockResolvedValue(makeSSEResponse([
      'event: session_synced\ndata: {"project_id":"proj-1","agents":["alpha"],"removed":["lam"]}\n\n',
    ]))

    function Probe() {
      useSSE()
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>
    )

    // The rail's agents are the projects summary, not the agents key useAgents already refreshes.
    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['projects'] }))
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'conversations'] })
  })

  it('a deleted task is not asked for again while its drawer still holds the story (F824)', async () => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const { useTaskStory } = await import('@/api/tasks')
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
    const storyCalls: string[] = []
    // The Hub broadcasts task_updated {id, deleted: true} the moment the delete commits, which can
    // reach the page before the 204 does; the open drawer's story observer is still mounted then.
    fetchSpy.mockImplementation(async (url: string) => {
      if (String(url).includes('/story')) {
        storyCalls.push(String(url))
        return new Response('{"detail":"gone"}', { status: 404, headers: { 'Content-Type': 'application/json' } })
      }
      return makeSSEResponse([
        'event: task_updated\ndata: {"project_id":"proj-1","id":"task-9","deleted":true}\n\n',
      ])
    })
    useConfigStore.setState({ selectedProjectId: 'proj-1' })
    client.setQueryData(['project', 'proj-1', 'tasks', 'task-9', 'story'], { events: [] })

    function Probe() {
      useSSE()
      useTaskStory('task-9', true)
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>
    )
    await waitFor(() => expect(fetchSpy.mock.calls.length).toBeGreaterThan(0))
    // Let the event be read and the invalidation it causes run its course.
    await new Promise((r) => setTimeout(r, 200))
    expect(storyCalls.filter((u) => u.includes('task-9'))).toEqual([])
  })

  it('refreshes permission decisions and the rail from the central switch (UI-1 review)', async () => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries')

    fetchSpy.mockResolvedValue(makeSSEResponse([
      'event: permission_decided\ndata: {"project_id":"proj-1","id":"perm-1","agent":"claude","status":"allowed"}\n\n',
      'event: agent_unarchived\ndata: {"project_id":"proj-1","name":"ghost"}\n\n',
    ]))

    function Probe() {
      useSSE()
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>
    )

    // F231: the decision list is read with the run panel (and its own listener) unmounted.
    await waitFor(() =>
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['project', 'proj-1', 'permission-requests'] })
    )
    // F193: the rail's agents are the projects summary.
    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['projects'] }))
  })

  it('dispatches permission_denied, so a refused agent is visible rather than silent', async () => {
    // Not in SSE_EVENT_TYPES means dropped client-side before any handler runs, and the
    // operator never learns the agent hit a wall.
    fetchSpy.mockResolvedValue(
      makeSSEResponse([
        'event: permission_denied\ndata: {"agent":"walled","tool_name":"Write","reason":"outside your workspace"}\n\n',
      ])
    )

    const seen: string[] = []
    function Probe() {
      useSSE((e) => {
        seen.push(e.type)
      })
      return null
    }
    render(withQueryClient(<Probe />))

    await waitFor(() => expect(seen).toContain('permission_denied'))
  })

  it('dispatches inbound queue lifecycle events', async () => {
    const types = [
      'queue_entry_queued',
      'queue_entry_delivered',
      'queue_entry_withdrawn',
      'queue_chain_suspended',
    ]
    const frames = types
      .map((type) => `event: ${type}\ndata: {"agent":"claude","entry_id":"entry-1"}\n\n`)
      .join('')
    fetchSpy.mockResolvedValue(makeSSEResponse([frames]))

    const seen: string[] = []
    function Probe() {
      useSSE((e) => {
        seen.push(e.type)
      })
      return null
    }
    render(withQueryClient(<Probe />))

    await waitFor(() => expect(seen).toEqual(expect.arrayContaining(types)))
  })
})

// F253: the Hub tells a client whose queue overflowed with a `stream_gap` frame (no project_id);
// the client dispatches it, then runs its reconnect catch-ups.
describe('useSSE — a stream_gap frame', () => {
  const CONNECTED = 'event: connected\ndata: connected\n\n'
  const TASK = 'event: task_updated\ndata: {"id":"t-1","status":"completed","project_id":"proj-a"}\n\n'
  const GAP = 'event: stream_gap\ndata: {"dropped":10,"severity":"warn"}\n\n'

  beforeEach(() => {
    __resetSSEStateForTest()
    useConfigStore.setState({
      apiKey: 'aw_live_TESTKEY123',
      hubUrl: 'http://hub.test',
      selectedProjectId: 'proj-a',
      isConfigured: true,
    })
  })

  afterEach(() => {
    __resetSSEStateForTest()
  })

  async function runStream(chunks: string[]) {
    globalThis.fetch = vi.fn().mockResolvedValue(makeSSEResponse(chunks)) as unknown as typeof fetch
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const invalidate = vi.spyOn(client, 'invalidateQueries')
    const reconnects = vi.fn()
    const off = onSseReconnect(reconnects)
    const seen: string[] = []
    // Exactly ONE useSSE() is mounted: each mounted hook registers its own invalidate-everything
    // reconnect listener, so the once-counts below are exact only with a single hook.
    function Probe() {
      useSSE((e) => {
        seen.push(e.type)
      })
      return null
    }
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>,
    )
    await waitFor(() => expect(seen).toContain('stream_gap'))
    off()
    return { seen, invalidate, reconnects }
  }

  it('is dispatched after the event it follows and triggers one catch-up', async () => {
    const { seen, invalidate, reconnects } = await runStream([CONNECTED, TASK, GAP])
    expect(seen.indexOf('stream_gap')).toBeGreaterThan(seen.indexOf('task_updated'))
    expect(reconnects).toHaveBeenCalledTimes(1)
    const everything = invalidate.mock.calls.filter((c) => c.length === 0)
    expect(everything).toHaveLength(1)
  })

  it('still catches up once when the gap arrives before the event', async () => {
    const { seen, invalidate, reconnects } = await runStream([CONNECTED, GAP, TASK])
    await waitFor(() => expect(seen).toContain('task_updated'))
    expect(reconnects).toHaveBeenCalledTimes(1)
    expect(invalidate.mock.calls.filter((c) => c.length === 0)).toHaveLength(1)
  })
})
