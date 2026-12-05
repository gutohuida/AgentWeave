import { useEffect, useRef, useState } from 'react'
import { useQueryClient, type Query, type QueryClient } from '@tanstack/react-query'
import { useConfigStore } from '@/store/configStore'
import type { AgentSummary, ContextUsage } from '@/api/agents'
import type { AgentConversation, ProjectConversations } from '@/api/agentChat'
import type { ProjectSummary } from '@/api/projects'
import { managerRunsKey, type ManagerEndedRun, type ManagerRunningRun } from '@/api/manager'
import { applyStageFrame, watchStageReads } from '@/api/taskStagePush'
import { expectSend } from '@/api/client'

export interface SSEEvent {
  type: string
  data: unknown
  timestamp: string
  severity?: string
}

type SSEListener = (event: SSEEvent) => void

/** 'closed' — not configured, or the last subscriber unmounted.
 * 'connecting' — first-ever connection attempt in flight.
 * 'open' — actively streaming.
 * 'reconnecting' — a previously open (or attempted) connection was lost and
 * a retry is scheduled or in flight. */
export type SSEConnectionState = 'closed' | 'connecting' | 'open' | 'reconnecting'

const SSE_EVENT_TYPES = [
  'message_created',
  'message_read',
  'task_created',
  'task_updated',
  'build_stopped',
  // The operator's stop and resume (`_after_build_change`, spec.py); the scheduler's own stop sends `build_stopped`.
  'build_updated',
  'task_integration_retried',
  'queue_entry_abandoned',
  'operator_notice',
  'question_asked',
  'question_answered',
  'stall_recorded',
  'stall_ended',
  // Main moved outside the Hub (`main_watch`), and the operator marking it seen.
  'main_moved',
  'main_notice_seen',
  // A built slice's next slice offered, taken or declined (`slice_drafting`).
  'next_slice_offered',
  'next_slice_answered',
  // The known-failing list changed (`known_failing`); a flake the gate just recorded.
  'known_failing_changed',
  'quarantine_changed',
  'checks_flaky',
  'agent_heartbeat',
  'agent_created',
  'agent_output',
  'agent_session_changed',
  'session_synced',
  'log_event',
  'context_warning',
  'spec_updated',
  // A conversation's open document was set or cleared (`PUT .../spec-document`).
  'conversation_updated',
  'journey_updated',
  'job_created',
  'job_updated',
  'job_deleted',
  'job_fired',
  // A dashboard was saved by an agent or deleted by the operator (`api/v1/dashboards.py`).
  'dashboard_saved',
  'dashboard_edited',
  'dashboard_deleted',
  // A chapters version was committed (`hub/hub/chapters.py` save): the Thread page refreshes.
  'chapters_updated',
  'loop_stopped',
  'loop_queue_exhausted',
  'loop_archived',
  'loop_control_changed',
  'loop_edit_staged',
  'loop_edit_applied',
  'task_checks_finished',
  // A pre-review run started or got its check slot (`project_checks.announce_started`).
  'task_checks_started',
  'task_landing_changed',
  // A task's stage, derived by the Hub once and pushed to every open page (`task_stage_push`).
  'task_stage',
  'main_sync',
  // A turn's checkout being written, and done (`workspace_preparation`): a task's stage moves
  // into and out of "Preparing checkout".
  'workspace_preparing',
  'workspace_prepared',
  'run_started',
  // A running turn gone quiet for an hour, and its notice going (`quiet_turns`).
  'run_quiet',
  'run_quiet_cleared',
  'run_completed',
  'run_failed',
  'run_stopped',
  'run_interrupted',
  'queue_entry_queued',
  'queue_entry_delivered',
  'queue_entry_withdrawn',
  'queue_entry_released',
  'accounting_budget_updated',
  'queue_chain_suspended',
  'permission_denied',
  'permission_requested',
  'permission_decided',
  'project_created',
  'project_opened',
  'project_relocated',
  'project_settings_updated',
  // A settings proposal made, or applied or discarded (spec agents-propose-settings-changes-..., D6).
  'settings_proposal_created',
  'settings_proposal_decided',
  'agent_archived',
  'agent_unarchived',
  // A manager run started or ended (`manager.manager_run`, and the mender's runs), and failures
  // marked seen (`background-manager-work-you-can-see`).
  'manager_run_started',
  'manager_run_ended',
  'manager_run_seen',
  // The Overview's manager note: one being written, written, or not written (`overview-note`).
  'overview_note_started',
  'overview_note_written',
  'overview_note_failed',
]

/** How many ended runs this window keeps from the stream for the top bar's popover. */
const LIVE_ENDED_KEPT = 20

/** Events that move something the one Overview read (`GET /overview`) shows (design D10): the same
 *  events that refresh its parts, plus the note's own three. */
const OVERVIEW_EVENT = /^(task_(?!stage$)|build_|stall_|question_|permission_|run_|overview_note_)|^(known_failing_changed|checks_flaky|main_moved|main_notice_seen|next_slice_offered|next_slice_answered|accounting_budget_updated|agent_created|agent_archived|agent_unarchived)$/

const MAX_BUFFERED = 200

// The backend pings every 15s (events.py's EventSourceResponse(ping=15)).
// More than 2x that plus margin before declaring a silently-dead connection.
let IDLE_TIMEOUT_MS = 40_000
const IDLE_CHECK_INTERVAL_MS = 5_000

/** Test-only: override the idle-dead-connection threshold so reconnect
 * tests don't need to wait out the real 40s default. */
export function __setIdleTimeoutForTest(ms: number): void {
  IDLE_TIMEOUT_MS = ms
}

const listeners = new Set<SSEListener>()
/** Subscribers notified when the SSE stream reconnects after a previous
 * connection ended. The first connect (initial mount) does NOT fire this —
 * only subsequent reconnects do. Used by useAgentOutput to schedule a
 * one-shot reconciliation poll after the stream was down (M21). */
const reconnectListeners = new Set<() => void>()
let activeStream: { cancel: () => void } | null = null
/** Bumped by every connect attempt and by cancelReconnect: an attempt whose fetch resolves after a
 *  newer attempt or a cancel closes its own stream instead of opening a second one (F1039). */
let connectGeneration = 0
let reconnectTimer: ReturnType<typeof setTimeout> | null = null
let connectedUrl = ''
let connectedKey = ''
let hasEverConnected = false
/** When the stream last went down; a reconnect inside RECONNECT_GRACE_MS of that (a page swap that
 *  unmounts and remounts the last subscriber) missed nothing worth a full re-read. */
let streamDownAt = 0
const RECONNECT_GRACE_MS = 2000
let subscriberCount = 0
let connectingUrl = ''
let connectingKey = ''
const eventBuffer: SSEEvent[] = []

let connectionState: SSEConnectionState = 'closed'
const stateListeners = new Set<(state: SSEConnectionState) => void>()

/** Refetch every open task story (`['project', pid, 'tasks', id, 'story']`) of project *pid*. */
function invalidateTaskStories(queryClient: QueryClient, pid: string | undefined): void {
  requestRefresh(queryClient, {
    predicate: (query) => {
      const key = query.queryKey
      return key[0] === 'project' && key[1] === pid && key[2] === 'tasks' && key[4] === 'story'
    },
  })
}

function setConnectionState(next: SSEConnectionState): void {
  if (next === connectionState) return
  connectionState = next
  stateListeners.forEach((cb) => {
    try {
      cb(next)
    } catch {
      // Swallow listener errors so one bad subscriber doesn't break the chain.
    }
  })
}

export function getSSEConnectionState(): SSEConnectionState {
  return connectionState
}

/** Subscribe to connection-state transitions (closed/connecting/open/
 * reconnecting). Returns an unsubscribe function. */
export function onSseStateChange(cb: (state: SSEConnectionState) => void): () => void {
  stateListeners.add(cb)
  return () => {
    stateListeners.delete(cb)
  }
}

export function getBufferedEvents(): SSEEvent[] {
  return eventBuffer.slice()
}

/** Subscribe to "the client may have missed events". The callback fires after
 * every reconnect (NOT the initial connect) and whenever the Hub reports a
 * `stream_gap`, i.e. that it dropped events this client's queue had no room
 * for. Returns an unsubscribe function. */
export function onSseReconnect(cb: () => void): () => void {
  reconnectListeners.add(cb)
  return () => {
    reconnectListeners.delete(cb)
  }
}

function fireReconnect(): void {
  reconnectListeners.forEach((cb) => {
    try {
      cb()
    } catch {
      // Swallow listener errors so one bad subscriber doesn't break the chain.
    }
  })
}

export function cancelReconnect(): void {
  connectGeneration += 1
  if (reconnectTimer) {
    clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
  if (activeStream) {
    activeStream.cancel()
    activeStream = null
    streamDownAt = Date.now()
  }
  connectedUrl = ''
  connectedKey = ''
  connectingUrl = ''
  connectingKey = ''
  setConnectionState('closed')
}

/**
 * Test-only helper. Resets the module-level SSE state so unit tests are
 * deterministic. Not intended for production use.
 */
export function __resetSSEStateForTest(): void {
  cancelReconnect()
  invalidators.forEach((i) => i.unsubReconnect())
  invalidators.clear()
  listeners.clear()
  reconnectListeners.clear()
  hasEverConnected = false
  streamDownAt = 0
  subscriberCount = 0
  eventBuffer.length = 0
  IDLE_TIMEOUT_MS = 40_000
}

function dispatchEvent(type: string, data: unknown): void {
  try {
    const obj = (data ?? {}) as Record<string, unknown>
    const severity = typeof obj?.severity === 'string' ? obj.severity : undefined
    const sseEvent: SSEEvent = { type, data, timestamp: new Date().toISOString(), severity }
    eventBuffer.push(sseEvent)
    if (eventBuffer.length > MAX_BUFFERED) eventBuffer.shift()
    listeners.forEach((fn) => fn(sseEvent))
  } catch {
    // ignore malformed events
  }
}

/**
 * Parse a chunk of SSE bytes into events. SSE format:
 *   event: <type>\n
 *   data: <json>\n
 *   \n
 * We accumulate a partial line buffer for the rare case a chunk splits a frame.
 */
function feedSSEChunk(buffer: string, chunk: string): { remaining: string; events: Array<{ type: string; data: string }> } {
  const combined = buffer + chunk
  const events: Array<{ type: string; data: string }> = []
  const frames = combined.split(/\r?\n\r?\n/)
  // All but the last entry are complete frames
  const remaining = frames.pop() ?? ''
  for (const frame of frames) {
    let eventType = 'message'
    const dataLines: string[] = []
    for (const line of frame.split(/\r?\n/)) {
      if (line.startsWith('event:')) {
        eventType = line.slice(6).trim()
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trim())
      }
    }
    if (dataLines.length > 0) {
      events.push({ type: eventType, data: dataLines.join('\n') })
    }
  }
  return { remaining, events }
}

function scheduleReconnect(hubUrl: string, apiKey: string): void {
  if (subscriberCount === 0) return
  if (reconnectTimer) clearTimeout(reconnectTimer)
  reconnectTimer = setTimeout(() => connect(hubUrl, apiKey), 3000)
}

async function connect(hubUrl: string, apiKey: string): Promise<void> {
  if (subscriberCount === 0) return
  // No-op if already connected with the same config
  if (connectedUrl === hubUrl && connectedKey === apiKey && activeStream !== null) {
    return
  }
  // Multiple mounted hooks may ask for the stream in the same render pass.
  // Share the in-flight connection attempt as well as the resulting stream.
  if (connectingUrl === hubUrl && connectingKey === apiKey) return
  connectingUrl = hubUrl
  connectingKey = apiKey
  connectedUrl = hubUrl
  connectedKey = apiKey
  if (activeStream) {
    activeStream.cancel()
    activeStream = null
    streamDownAt = Date.now()
  }
  setConnectionState(hasEverConnected ? 'reconnecting' : 'connecting')
  const generation = ++connectGeneration

  const url = `${hubUrl}/api/v1/events`
  let response: Response
  try {
    response = await fetch(url, {
      headers: { Authorization: `Bearer ${apiKey}` },
    })
  } catch {
    if (generation !== connectGeneration) return
    if (connectingUrl === hubUrl && connectingKey === apiKey) {
      connectingUrl = ''
      connectingKey = ''
    }
    scheduleReconnect(hubUrl, apiKey)
    return
  }
  // F1039: the subscriber unmounted (StrictMode's mount, unmount, mount) or a newer attempt began
  // while this fetch was in flight; that attempt owns the stream now.
  if (generation !== connectGeneration) {
    await response.body?.cancel().catch(() => {})
    return
  }
  if (!response.ok || !response.body) {
    if (connectingUrl === hubUrl && connectingKey === apiKey) {
      connectingUrl = ''
      connectingKey = ''
    }
    scheduleReconnect(hubUrl, apiKey)
    return
  }

  if (subscriberCount === 0) {
    await response.body.cancel()
    return
  }

  if (connectingUrl === hubUrl && connectingKey === apiKey) {
    connectingUrl = ''
    connectingKey = ''
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let cancelled = false
  let lastActivityAt = Date.now()

  const cancel = () => {
    cancelled = true
    if (idleTimer) clearInterval(idleTimer)
    reader.cancel().catch(() => {})
  }
  activeStream = { cancel }
  setConnectionState('open')

  // The backend sends a `: ping` comment every 15s (EventSourceResponse's
  // `ping=15`) precisely so a client can tell a truly dead connection from
  // a quiet one. If the underlying TCP peer dies without closing the socket
  // (e.g. the process is killed rather than shut down), reader.read() never
  // rejects and never resolves `done: true` — it just hangs forever, since
  // no FIN/RST reaches the client. Comment frames don't parse into a named
  // event (feedSSEChunk only emits frames with a `data:` line), so activity
  // has to be tracked at the raw-chunk level, not the event level. Cancel
  // the reader (without setting `cancelled`) once nothing has arrived —
  // not even a ping — for more than twice the ping interval; that failure
  // still flows through the catch/finally below and schedules a reconnect.
  const idleTimer = setInterval(() => {
    if (Date.now() - lastActivityAt > IDLE_TIMEOUT_MS) {
      reader.cancel().catch(() => {})
    }
  }, IDLE_CHECK_INTERVAL_MS)

  // Fire the reconnect hook for any connect after the first one. The first
  // connect is NOT a reconnect — it's the initial subscription. Subscribers
  // (e.g. useAgentOutput) use this to schedule a one-shot reconciliation
  // poll to catch up on events that arrived while the stream was down.
  if (hasEverConnected && Date.now() - streamDownAt > RECONNECT_GRACE_MS) {
    fireReconnect()
  }
  hasEverConnected = true

  ;(async () => {
    try {
      while (!cancelled) {
        const { value, done } = await reader.read()
        lastActivityAt = Date.now()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const { remaining, events } = feedSSEChunk(buffer, '')
        buffer = remaining
        for (const evt of events) {
          // Only dispatch known event types and the unnamed "message" / "connected" keepalive
          if (evt.type === 'message') {
            // keepalive / connected — ignore
            continue
          }
          if (evt.type === 'stream_gap') {
            // Stream metadata, not a project's event: the Hub dropped events for this
            // client. Tell listeners, then run every catch-up (F253).
            let gap: unknown = evt.data
            try {
              gap = JSON.parse(evt.data)
            } catch {
              // keep raw string
            }
            dispatchEvent('stream_gap', gap)
            fireReconnect()
            continue
          }
          if (SSE_EVENT_TYPES.includes(evt.type)) {
            let parsed: unknown = evt.data
            try {
              parsed = JSON.parse(evt.data)
            } catch {
              // keep raw string
            }
            dispatchEvent(evt.type, parsed)
          }
        }
      }
    } catch {
      // stream errored (includes the idle watchdog above cancelling the reader)
    } finally {
      clearInterval(idleTimer)
      if (!cancelled) {
        streamDownAt = Date.now() - RECONNECT_GRACE_MS
        // Stream ended unexpectedly → schedule reconnect
        if (activeStream && activeStream.cancel === cancel) {
          activeStream = null
        }
        setConnectionState('reconnecting')
        scheduleReconnect(hubUrl, apiKey)
      }
    }
  })()
}

/** Live connection state for rendering a stream-health indicator. */
export function useSSEConnectionState(): SSEConnectionState {
  const [state, setState] = useState<SSEConnectionState>(getSSEConnectionState())
  useEffect(() => {
    setState(getSSEConnectionState())
    return onSseStateChange(setState)
  }, [])
  return state
}

/** Refresh the agent roster without its per-agent sub-resources (output seed, lines, timeline):
 *  those keys sit under the same prefix but are fed by their own events. */
export function agentListFilter(pid: string | undefined) {
  return {
    queryKey: ['project', pid, 'agents'],
    predicate: (q: { queryKey: readonly unknown[] }) => q.queryKey.length <= 4,
  }
}

type ReadingHolder = { context_usage?: ContextUsage | null }

/** The reading to keep when *incoming* arrives for a row holding *current*: the newer one, except
 *  that one without a percentage does not displace a complete reading of the same provider session
 *  (the Hub's rule, `usable_context_reading`). */
function nextReading(current: ContextUsage | null | undefined, incoming: ContextUsage): ContextUsage | null | undefined {
  if (!current) return incoming
  if (typeof current.observed_at === 'number' && incoming.observed_at < current.observed_at) return current
  if (
    (incoming.percent === null || incoming.percent === undefined) &&
    current.percent !== null &&
    current.percent !== undefined &&
    current.session_id === incoming.session_id
  ) {
    return current
  }
  return incoming
}

/** Put a `context_warning` reading into the cached roster and conversation lists. Returns false
 *  when the payload names no agent, so the caller refetches instead. */
function applyContextReading(queryClient: QueryClient, pid: string | undefined, data: unknown): boolean {
  const reading = data as (ContextUsage & { agent?: string; conversation_id?: string | null }) | null
  if (!pid || !reading || typeof reading.agent !== 'string' || typeof reading.observed_at !== 'number') {
    return false
  }
  const { agent, conversation_id: conversationId, ...usage } = reading
  const incoming = usage as ContextUsage
  const patch = <T extends ReadingHolder>(row: T): T => {
    const next = nextReading(row.context_usage, incoming)
    return next === row.context_usage ? row : { ...row, context_usage: next }
  }
  queryClient.setQueriesData<AgentSummary[]>(agentListFilter(pid), (rows) =>
    Array.isArray(rows) ? rows.map((r) => (r.name === agent ? patch(r) : r)) : rows,
  )
  if (conversationId) {
    const patchConversation = <T extends { id: string } & ReadingHolder>(rows: T[]) =>
      rows.map((c) => (c.id === conversationId ? patch(c) : c))
    queryClient.setQueriesData<ProjectConversations>(
      { queryKey: ['project', pid, 'conversations'] },
      (current) => (current?.conversations ? { ...current, conversations: patchConversation(current.conversations) } : current),
    )
    queryClient.setQueriesData<AgentConversation[]>(
      { queryKey: ['project', pid, 'agent', agent, 'conversations'] },
      (rows) => (Array.isArray(rows) ? patchConversation(rows) : rows),
    )
  }
  return true
}

/** Whether the cached project list still shows *pid*'s specification set-up item, or lists it as
 *  dismissed. Only then can a `spec_updated` change the list, so evidence and run events do not
 *  refetch every project. */
function listsSpecificationSetup(queryClient: QueryClient, pid: string | undefined): boolean {
  const projects = queryClient.getQueryData<ProjectSummary[]>(['projects'])
  const setup = Array.isArray(projects) ? projects.find((p) => p.id === pid)?.setup : undefined
  if (!setup) return false
  return [...setup.items, ...setup.dismissed].some((item) => item.key === 'specification')
}

function invalidateSpecShownPhase(inv: (f?: InvalidateFilters) => void, pid: string | undefined): void {
  inv({ queryKey: ['project', pid, 'spec'] })
  inv({ queryKey: ['project', pid, 'specs'] })
  inv({ queryKey: ['project', pid, 'specDocuments'] })
}

/** Put a run's start or end into the cached running list (and an end into this window's recent
 *  ends) at once, ahead of the re-read the caller also asks for. Idempotent per run id. */
function applyManagerRun(queryClient: QueryClient, pid: string | undefined, event: SSEEvent): void {
  const run = event.data as (ManagerRunningRun & Partial<ManagerEndedRun>) | null
  if (!pid || !run || typeof run.run_id !== 'string') return
  const { project_id: _drop, ...listed } = run as ManagerRunningRun & Partial<ManagerEndedRun> & { project_id?: string }
  void _drop
  if (event.type === 'manager_run_started') {
    queryClient.setQueryData<ManagerRunningRun[]>(managerRunsKey(pid, 'running'), (rows) =>
      Array.isArray(rows) && !rows.some((r) => r.run_id === run.run_id) ? [...rows, listed] : rows,
    )
  } else if (event.type === 'manager_run_ended') {
    queryClient.setQueryData<ManagerRunningRun[]>(managerRunsKey(pid, 'running'), (rows) =>
      Array.isArray(rows) ? rows.filter((r) => r.run_id !== run.run_id) : rows,
    )
    queryClient.setQueryData<ManagerEndedRun[]>(managerRunsKey(pid, 'ended-live'), (rows) => [
      listed as ManagerEndedRun,
      ...(rows ?? []).filter((r) => r.run_id !== run.run_id),
    ].slice(0, LIVE_ENDED_KEPT))
  }
}

/** Apply one stream event to *queryClient*'s cache. Called once per event per tab (see
 *  `acquireInvalidator`), however many components subscribe. */
function applyInvalidation(queryClient: QueryClient, event: SSEEvent): void {
  const inv = (filters?: InvalidateFilters) => requestRefresh(queryClient, filters)
  const pid = (event.data as { project_id?: string } | null)?.project_id
  if (OVERVIEW_EVENT.test(event.type)) inv({ queryKey: ['project', pid, 'overview'] })
  switch (event.type) {
        case 'message_created':
        case 'message_read':
          inv({ queryKey: ['project', pid, 'messages'] })
          inv({ queryKey: ['project', pid, 'status'] })
          break
        case 'conversation_updated':
          inv({ queryKey: ['project', pid, 'conversation'] })
          break
        case 'task_created':
        case 'spec_updated':
          // Offers and the held document's title and step come from the same read.
          if (event.type === 'spec_updated') inv({ queryKey: ['project', pid, 'conversation'] })
          // Evidence recorded or decided, and a recording run's end, arrive here: each is part of a
          // task's story. The spec page's own listener (`useSpecEvents`) covers the spec queries.
          invalidateTaskStories(queryClient, pid)
          if (event.type === 'spec_updated' && listsSpecificationSetup(queryClient, pid)) {
            // A document created anywhere (an agent, the composer, the documents route) ends the
            // specification set-up item, and only the project list carries it.
            inv({ queryKey: ['projects'] })
          }
          break
        case 'task_updated': {
          // A delete broadcasts `{id, deleted: true}` as it commits, which can reach the page before
          // the 204 does while the drawer still holds the task's story: refetching that key only
          // collects 404s (F824). Everything else under `tasks` still refreshes.
          const data = event.data as { id?: string; deleted?: boolean } | null
          const goneId = data?.deleted === true ? data.id : undefined
          inv({
            queryKey: ['project', pid, 'tasks'],
            ...(goneId ? { predicate: (q) => q.queryKey[3] !== goneId } : {}),
          })
          // An approval merges into main and moves the ledger's lanes (slice project-ledger).
          refreshWorkSoon(queryClient, pid)
          inv({ queryKey: ['project', pid, 'status'] })
          // Neither payload carries `loop_id` (`tasks.py` broadcasts only `id`/`title`/`status`),
          // and `Task.loop_id` is write-once (design D14) so there is no reassignment to track —
          // but a claimed/completed/queued task changes its loop's queue counts and current item,
          // so the loops list/detail refetch here rather than staying stale until something else
          // invalidates them.
          inv({ queryKey: ['project', pid, 'loops'] })
          // The Running tab's builds carry the same counts, and the worker line comes from the loops.
          inv({ queryKey: ['project', pid, 'builds'] })
          // Approving or rejecting a task releases its checkout (F250).
          inv({ queryKey: ['project', pid, 'worktrees'] })
          inv({ queryKey: ['project', pid, 'worktree-conflicts'] })
          // A document reads Building or Done from its tasks (`display_phase`), so a task moving
          // changes the phase every spec view shows; `spec_updated` is not sent for it (F1089).
          invalidateSpecShownPhase(inv, pid)
          break
        }
        case 'build_updated':
        case 'build_stopped':
          // Stopping a build changes the shown phase with no task event and no `spec_updated`.
          invalidateSpecShownPhase(inv, pid)
          inv({ queryKey: ['project', pid, 'builds'] })
          inv({ queryKey: ['project', pid, 'reopeningWarnings'] })
          break
        case 'queue_entry_abandoned': {
          // The Hub stopped trying to deliver something. The queue card is where that shows, and
          // the prefix covers both that agent's entries and its status without naming either.
          const agent = (event.data as { agent?: string } | null)?.agent
          inv({ queryKey: ['project', pid, 'queue', agent] })
          inv({ queryKey: ['project', pid, 'status'] })
          break
        }
        case 'task_integration_retried':
          refreshWorkSoon(queryClient, pid)
          // The note reads a per-task key, and a retry appends a row to exactly one of them.
          inv({
            queryKey: ['project', pid, 'task', (event.data as { task_id?: string } | null)?.task_id, 'integrations'],
          })
          inv({ queryKey: ['project', pid, 'tasks'] })
          break
        case 'manager_run_started':
        case 'manager_run_ended':
        case 'manager_run_seen':
          applyManagerRun(queryClient, pid, event)
          inv({ queryKey: managerRunsKey(pid, 'running') })
          inv({ queryKey: managerRunsKey(pid, 'unseen') })
          if (event.type !== 'manager_run_seen') {
            // A run's start or end moves what these show; none of them is polled.
            if (event.type === 'manager_run_ended') inv({ queryKey: ['project', pid, 'manager', 'activity'] })
            inv({ queryKey: ['project', pid, 'manager', 'runs', 'log'] })
            inv({ queryKey: ['project', pid, 'manager', 'retrospectives'] })
            inv({ queryKey: ['project', pid, 'manager', 'pre-mortems'] })
          }
          break
        case 'stall_recorded':
        case 'stall_ended':
          inv({ queryKey: ['project', pid, 'stalls'] })
          break
        case 'main_moved':
        case 'main_notice_seen':
          inv({ queryKey: ['project', pid, 'mainNotices'] })
          break
        case 'next_slice_offered':
        case 'next_slice_answered':
          inv({ queryKey: ['project', pid, 'nextSliceOffers'] })
          break
        case 'quarantine_changed':
          inv({ queryKey: ['project', pid, 'checks', 'quarantine'] })
          break
        case 'known_failing_changed':
        case 'checks_flaky':
          inv({ queryKey: ['project', pid, 'checks', 'known-failing'] })
          break
        case 'question_asked':
        case 'question_answered':
          inv({ queryKey: ['project', pid, 'questions'] })
          // A build waiting on the question reads Needs you until it is answered (Running tab).
          inv({ queryKey: ['project', pid, 'builds'] })
          inv({ queryKey: ['project', pid, 'loops'] })
          // A card's waits-on line names the asking agent.
          inv({ queryKey: ['project', pid, 'tasks'] })
          inv({ queryKey: ['project', pid, 'status'] })
          break
        case 'agent_created':
          inv({ queryKey: ['project', pid, 'tasks'] })
          inv(agentListFilter(pid))
          inv({ queryKey: ['projects'] })
          // A new agent can turn a stale delivery fresh (design D5,
          // `a-document-says-how-it-will-be-built-and-approval-starts-it`): the strip is computed
          // from the roster, not from the file, so `spec_updated` never fires for it.
          inv({ queryKey: ['project', pid, 'spec'] })
          break
        case 'agent_heartbeat':
          inv({ queryKey: ['project', pid, 'tasks'] })
          inv(agentListFilter(pid))
          inv({ queryKey: ['projects'] })
          break
        case 'main_sync': {
          // The event carries the whole state: the one copy every surface reads is replaced.
          queryClient.setQueryData(['project', pid, 'mainSync'], event.data)
          break
        }
        case 'task_stage':
          // The stage itself, the same frame on every open page at once: the build view, the board
          // and the map move together instead of each when its own read answers (TSBVD-11). The
          // event that moved the stage still refetches those reads; this refetches nothing.
          applyStageFrame(queryClient, pid, event.data)
          break
        case 'task_checks_started':
        case 'task_checks_finished':
        case 'task_landing_changed': {
          // The drawer's Land wait clears on this, without a reload, and the board's cards follow;
          // a landing's state beside Land follows its batch the same way.
          const data = event.data as { task_id?: string } | null
          // A run that ends opens or clears the project's could-not-run notices.
          inv({ queryKey: ['project', pid, 'checkNotices'] })
          inv({
            queryKey: data?.task_id
              ? ['project', pid, 'task', data.task_id, 'checks']
              : ['project', pid, 'task'],
          })
          inv({ queryKey: ['project', pid, 'tasks'] })
          // Running lists each approved task on its way to main with its landing's state, and a
          // build stays there until its last landing lands (`running-shows-landing`).
          // The build view rows carry each task's check state, so every check event refreshes the read.
          inv({ queryKey: ['project', pid, 'builds'] })
          if (event.type !== 'task_landing_changed') inv({ queryKey: ['project', pid, 'buildFigures'] })
          break
        }
        case 'run_quiet':
        case 'run_quiet_cleared':
          // The agent card and the build read the notice from the roster and the build read.
          inv(agentListFilter(pid))
          inv({ queryKey: ['project', pid, 'builds'] })
          break
        case 'run_started':
        case 'run_completed':
        case 'run_failed':
        case 'run_stopped':
        case 'run_interrupted':
          // An open Changes tab follows the turn: what it committed, and what is still uncommitted.
          inv({ queryKey: ['project', pid, 'changes'] })
          // The Files tab follows the same turn: files it created, and the changed marks.
          if (event.type !== 'run_started') inv({ queryKey: ['project', pid, 'workspace'] })
          // A review run starting is what moves its task from Ready for review to In review, so the
          // build view refetches with the board and the map (`same-stage-everywhere`).
          if (event.type === 'run_started') inv({ queryKey: ['project', pid, 'builds', 'read'] })
          // The build's figures (runs, time, cost) move with every run.
          inv({ queryKey: ['project', pid, 'buildFigures'] })
          // A turn's reading is the Hub-wide usage windows' newest (spend-units D7).
          if (event.type !== 'run_started') inv({ queryKey: ['usage-windows'] })
          if (event.type !== 'run_started') {
            // A terminal run status is the moment a loop firing's own JobRun leaves
            // "in_progress" (design D13, task A4.3: `finalize_job_run_for_conversation` runs
            // before this broadcasts) — the loops list/detail's `firing_active` would otherwise
            // stay stuck true until something else happened to refetch it.
            inv({ queryKey: ['project', pid, 'loops'] })
            inv({ queryKey: ['project', pid, 'builds'] })
            // A run's end expires its unanswered permission requests and flips a question's
            // `asker_waiting` without any permission_/question_ event, and those two lists are no
            // longer polled: one refetch per run end (never per line) picks both up.
            inv({ queryKey: ['project', pid, 'permission-requests'] })
            inv({ queryKey: ['project', pid, 'questions'] })
          }
          // Run status is folded into the agents list response (agents.py's
          // agents_with_active_run), and a Hub-triggered run never posts a
          // heartbeat — without this, the running/idle badge would never
          // update for a direct-spawn run.
          inv(agentListFilter(pid))
          // A card is "being worked on" only while a run bound to it is running.
          inv({ queryKey: ['project', pid, 'tasks'] })
          inv({ queryKey: ['project', pid, 'accounting'] })
          // A run's spend and divergence are ledger lanes.
          refreshWorkSoon(queryClient, pid)
          // The rail's running marks; sent after the stage reads this same event asks for.
          inv({ queryKey: ['projects'] })
          // A run belongs to a task's story (its cost, its duration); an open drawer refetches it.
          invalidateTaskStories(queryClient, pid)
          // F250: a turn's checkout is provisioned before `run_started` is sent, and its snapshot
          // commit lands before the terminal event, which is what moves a conflict. Only a mounted
          // Worktrees panel refetches, so the merge-tree check costs nothing while it is closed.
          inv({ queryKey: ['project', pid, 'worktrees'] })
          inv({ queryKey: ['project', pid, 'worktree-conflicts'] })
          break
        case 'accounting_budget_updated':
          inv({ queryKey: ['project', pid, 'accounting'] })
          break
        case 'workspace_preparing':
        case 'workspace_prepared':
          // A turn's checkout is being written, or is done: the thread says so, and a task's
          // stage moves between "Preparing checkout" and its next one.
          inv({ queryKey: ['project', pid, 'preparing'] })
          if ((event.data as { task_id?: string | null })?.task_id) {
            // The board, the map and the build view each read the stage from their own route.
            inv({ queryKey: ['project', pid, 'tasks'] })
            inv({ queryKey: ['project', pid, 'builds', 'read'] })
          }
          break
        case 'queue_entry_queued':
        case 'queue_entry_delivered':
        case 'queue_entry_withdrawn':
        case 'queue_entry_released':
        case 'queue_chain_suspended': {
          const d = event.data as { agent?: string }
          inv(agentListFilter(pid))
          if (d?.agent) {
            inv({ queryKey: ['project', pid, 'queue', d.agent] })
          }
          break
        }
        case 'context_warning':
          // The payload is the reading itself: put it where the roster and the conversation lists
          // show it. Only a payload that cannot be placed falls back to a refetch.
          if (!applyContextReading(queryClient, pid, event.data)) inv(agentListFilter(pid))
          break
        case 'agent_session_changed': {
          const d = event.data as { agent?: string }
          if (d?.agent) {
            inv({ queryKey: ['project', pid, 'agent', d.agent, 'sessions'] })
          }
          break
        }
        case 'dashboard_saved':
        case 'dashboard_edited':
        case 'dashboard_deleted':
          inv({ queryKey: ['project', pid, 'dashboards'] })
          break
        case 'job_created':
        case 'job_updated':
        case 'job_deleted':
        case 'job_fired': {
          inv({ queryKey: ['project', pid, 'jobs'] })
          // A build's loop is a job: its creation and firings change the Running tab's builds.
          inv({ queryKey: ['project', pid, 'builds'] })
          // A firing starts a task's run with no task event, and the build read shows it Building at
          // once: the task list follows, so the board and the map do not lag the build view
          // (`task-stages-in-the-build-view-and-dependency-map`, the three agree at every sample).
          if (event.type === 'job_fired') inv({ queryKey: ['project', pid, 'tasks'] })
          const d = event.data as { id?: string }
          if (d?.id) {
            inv({ queryKey: ['project', pid, 'jobs', d.id] })
          }
          if (event.type !== 'job_fired') {
            // An edit or a new flow from another window: the loops carry the job's settings.
            inv({ queryKey: ['project', pid, 'loops'] })
          }
          if (event.type === 'job_fired') {
            // A firing becoming "in_progress" (design D13, task A4.3) is committed before this
            // broadcasts (`scheduler.py`), so the loops list/detail's `firing_active` is already
            // true by the time a listener refetches.
            inv({ queryKey: ['project', pid, 'loops'] })
          }
          break
        }
        // Task B6.4 (`2026-08-18-a-loop-writes-its-own-queue`): `loop_queue_exhausted` (design D6)
        // is a loop event's first consumer here — none of the six were reaching a listener before
        // this task, because they were absent from `SSE_EVENT_TYPES` above and silently dropped.
        // `loop_stopped`/`loop_queue_exhausted` key their loop id as `loop_id`; the other four
        // (staged/applied edits, control changes, archival) key it as `id` — both are read below
        // rather than assumed to be one or the other.
        case 'loop_stopped':
        case 'loop_queue_exhausted':
        case 'loop_archived':
        case 'loop_control_changed':
        case 'loop_edit_staged':
        case 'loop_edit_applied': {
          inv({ queryKey: ['project', pid, 'loops'] })
          const d = event.data as { loop_id?: string; id?: string }
          const loopId = d?.loop_id ?? d?.id
          if (loopId) {
            inv({ queryKey: ['project', pid, 'loops', loopId] })
          }
          if (event.type === 'loop_edit_applied') {
            // Applying a staged agent writes `job.agent`; a busy-refused or skipped tick
            // broadcasts no `job_fired`, so nothing else would refresh the jobs.
            inv({ queryKey: ['project', pid, 'jobs'] })
          }
          break
        }
        case 'project_created':
        case 'project_opened':
        case 'project_relocated':
          inv({ queryKey: ['projects'] })
          break
        case 'permission_requested':
        case 'permission_decided':
          // Here, not only in `usePendingPermissionRequests`: that hook is mounted by the run
          // panel alone, and the Questions page's decision list (F231) is read with it unmounted.
          inv({ queryKey: ['project', pid, 'permission-requests'] })
          break
        case 'session_synced':
          // A sync that deletes an agent drops it from the rail, which reads the projects summary;
          // `useAgents` refreshes only the roster. The deleted agent's conversations are archived
          // in the same commit (F849), so the conversation lists follow too.
          inv({ queryKey: ['projects'] })
          inv({ queryKey: ['project', pid, 'conversations'] })
          inv(agentListFilter(pid))
          break
        case 'agent_archived':
        case 'agent_unarchived':
          // The rail reads its agents from `['projects']` (F193: an archived agent's conversations
          // are grouped and marked there), and the roster from the agents key.
          inv({ queryKey: ['projects'] })
          inv(agentListFilter(pid))
          // The stale-delivery flag (design D5) follows the roster without a reload: archiving or
          // unarchiving broadcasts this, not `spec_updated`, so the `spec/<path>` query would
          // otherwise stay stale until something else invalidated it.
          inv({ queryKey: ['project', pid, 'spec'] })
          break
        case 'journey_updated':
          // The project's spec steps (`spec/journey.json`) were saved: the project page's list and
          // every document's journey (the phase bar reads it from the documents view) follow.
          // `useSpecEvents` is mounted only on the spec and conversation pages, so this cannot
          // live there: the page that edits the steps is neither.
          inv({ queryKey: ['project', pid, 'specJourney'] })
          inv({ queryKey: ['project', pid, 'specDocuments'] })
          break
        case 'project_settings_updated':
          // `PUT /settings` also writes `token_budget`, the field the accounting routes read, and
          // tells listeners only this event (F237). Without the second key every budget display —
          // the status bar's exhaustion notice among them — kept the old allowance.
          inv({ queryKey: ['projects'] })
          inv({ queryKey: ['project', pid, 'accounting'] })
          // The stored settings, which the Overview's Collaboration block reads: a change made from
          // any other surface would otherwise leave it showing the old value until a reload.
          inv({ queryKey: ['project', pid, 'settings'] })
          // A proposal's rows show each setting's current value, read when the list is (FR-6, FR-7).
          inv({ queryKey: ['project', pid, 'settings-proposals'] })
          break
        case 'settings_proposal_created':
        case 'settings_proposal_decided': {
          // The conversation's card, Overview's list and the top bar's badge all read this (D6).
          inv({ queryKey: ['project', pid, 'settings-proposals'] })
          // A new one takes its place in its conversation's timeline (D5).
          const conversationId = (event.data as { conversation_id?: string | null } | null)?.conversation_id
          if (event.type === 'settings_proposal_created' && conversationId) {
            inv({
              predicate: (q) =>
                q.queryKey[0] === 'project' && q.queryKey[1] === pid && q.queryKey[4] === 'chat' && q.queryKey[5] === conversationId,
            })
          }
          break
        }
      }
  // An event naming a conversation moves the conversation lists (the rail's, and that agent's).
  // A streamed line or reading moves nothing a conversation list shows beyond what is applied in
  // place, so it does not re-read the lists once per line.
  const named = (event.data ?? {}) as { conversation_id?: string; agent?: string }
  if (named.conversation_id && pid && event.type !== 'agent_output' && event.type !== 'context_warning') {
    inv({ queryKey: ['project', pid, 'conversations'] })
    if (named.agent) inv({ queryKey: ['project', pid, 'agent', named.agent, 'conversations'] })
  }
}

type InvalidateFilters = Parameters<QueryClient['invalidateQueries']>[0]

interface Coalescer {
  /** Queries a refresh was asked for while their fetch was in flight: one follow-up each. */
  pending: Set<Query>
}
const coalescers = new WeakMap<QueryClient, Coalescer>()

function coalescerFor(queryClient: QueryClient): Coalescer {
  let c = coalescers.get(queryClient)
  if (c) return c
  const created: Coalescer = { pending: new Set() }
  coalescers.set(queryClient, c = created)
  queryClient.getQueryCache().subscribe((e) => {
    if (e.type !== 'updated' || !created.pending.has(e.query)) return
    if (e.query.state.fetchStatus === 'fetching') return
    created.pending.delete(e.query)
    queryClient.invalidateQueries({ queryKey: e.query.queryKey, exact: true })
  })
  return c
}

/** `invalidateQueries`, except that a query whose request is already in flight is not cancelled
 *  and resent: it gets one follow-up refetch after the first answers, however many asks arrive. */
function invalidateCoalesced(queryClient: QueryClient, filters?: InvalidateFilters): void {
  const inFlight = queryClient
    .getQueryCache()
    .findAll(filters ?? {})
    .filter((q) => q.state.fetchStatus === 'fetching')
  if (inFlight.length === 0) {
    if (filters) queryClient.invalidateQueries(filters)
    else queryClient.invalidateQueries()
    return
  }
  const { pending } = coalescerFor(queryClient)
  inFlight.forEach((q) => pending.add(q))
  const own = filters?.predicate
  queryClient.invalidateQueries({
    ...filters,
    predicate: (q) => !pending.has(q) && (own ? own(q) : true),
  })
}

/** How long the project's work tally waits before it is read again. */
export const WORK_REFRESH_MS = 3000
const workTimers = new Map<string, ReturnType<typeof setTimeout>>()

/** The ledger and the work tally (`/stats`) are each a read over the project's whole history, and
 *  every run and task event moves them: refetch them once per few seconds, not once per event. */
export function refreshWorkSoon(queryClient: QueryClient, projectId: string | undefined): void {
  if (!projectId || workTimers.has(projectId)) return
  workTimers.set(
    projectId,
    setTimeout(() => {
      workTimers.delete(projectId)
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'ledger'] })
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'stats'] })
    }, WORK_REFRESH_MS),
  )
}

/** How long a stream listener's ask for a refresh waits for others to gather with it. */
export const GATHER_MS = 500
/** No resource is read twice by events within this, measured between requests as they leave the
 *  browser: a check's later requests wait behind its earlier ones for the tab's few connections to
 *  the Hub, 100-360 ms (drive runs 021029, 021536), so a spacing measured in the page let two reads
 *  of one resource leave 0.84 s apart. */
export const GATHER_SPACING_MS = 1000
/** Added to the spacing for the two clocks a request's send time and `Date.now()` are read from. */
const SPACING_SLACK_MS = 20
/** How long a check waits, once, for an answered request's send time to be reported. */
const SEND_TIME_WAIT_MS = 50

/** One query's latest request: when it was handed to the browser, and the URL it was sent to. */
interface Sent {
  at: number
  perfAt: number
  url?: string
  settledAt?: number
}

interface Gatherer {
  asks: Array<{ filters?: InvalidateFilters; at: number }>
  /** When this window's asks are resolved to queries; null while no window is open. */
  windowAt: number | null
  /** Each query an ask matched that has not been read since, with the time of its latest ask. */
  owed: Map<Query, number>
  timer: ReturnType<typeof setTimeout> | null
  timerAt: number
  sent: WeakMap<Query, Sent>
  /** The time every request a check sends is stamped with, while it sends them. */
  flushing: number | null
}
const gatherers = new WeakMap<QueryClient, Gatherer>()

/** When each request left the browser, by URL, as Resource Timing reports it. */
const sendTimes = new Map<string, { startTime: number; requestStart: number }>()
let observing = false

function absolute(url: string): string {
  try {
    return new URL(url, globalThis.location?.href).href
  } catch {
    return url
  }
}

function observeSends(): void {
  if (observing) return
  observing = true
  if (typeof PerformanceObserver === 'undefined') return
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries() as PerformanceResourceTiming[]) {
        sendTimes.delete(entry.name)
        sendTimes.set(entry.name, { startTime: entry.startTime, requestStart: entry.requestStart })
        if (sendTimes.size > 500) sendTimes.delete(sendTimes.keys().next().value as string)
      }
    }).observe({ type: 'resource' })
  } catch {
    // No Resource Timing: a request's send time is taken as the time it was handed over.
  }
}

/** When *sent* left on the wire, or undefined while that is not reported (yet, or at all: a
 *  cross-origin Hub reports no `requestStart`). */
function wireTime(sent: Sent): number | undefined {
  const entry = sent.url ? sendTimes.get(sent.url) : undefined
  if (!entry || entry.startTime < sent.perfAt - 5 || entry.requestStart <= 0) return undefined
  return sent.at + Math.max(0, entry.requestStart - sent.perfAt)
}

function gathererFor(queryClient: QueryClient): Gatherer {
  let g = gatherers.get(queryClient)
  if (g) return g
  observeSends()
  const created: Gatherer = {
    asks: [],
    windowAt: null,
    owed: new Map(),
    timer: null,
    timerAt: Infinity,
    sent: new WeakMap(),
    flushing: null,
  }
  gatherers.set(queryClient, (g = created))
  queryClient.getQueryCache().subscribe((e) => {
    if (e.type !== 'updated') return
    if (e.action.type === 'fetch') {
      // The query function runs in this same call, so the next request handed over is this one's
      // (or, for a read sent later, is passed on to it: `takeSendReceivers`).
      const sent: Sent = { at: created.flushing ?? Date.now(), perfAt: performance.now() }
      created.sent.set(e.query, sent)
      expectSend((url) => (sent.url = absolute(url)))
    } else if (e.action.type === 'success' || e.action.type === 'error') {
      const sent = created.sent.get(e.query)
      if (sent) sent.settledAt = Date.now()
      if (created.owed.has(e.query)) scheduleCheck(queryClient, created, Date.now())
    }
  })
  return g
}

function scheduleCheck(queryClient: QueryClient, g: Gatherer, at: number): void {
  if (g.timer && g.timerAt <= at) return
  if (g.timer) clearTimeout(g.timer)
  g.timerAt = at
  g.timer = setTimeout(() => checkGathered(queryClient, g), Math.max(0, at - Date.now()))
}

type Verdict = { kind: 'gone' | 'mark' | 'answered' | 'now' } | { kind: 'wait'; at?: number }

/** What one query owes an ask made at *askedAt*. An ask is answered, at no cost, by a request that
 *  left after it; a query whose request is in flight is decided when that answers; any other is
 *  read `GATHER_SPACING_MS` after its last request left, or now if that has passed. */
function verdictFor(g: Gatherer, cache: ReturnType<QueryClient['getQueryCache']>, q: Query, askedAt: number, now: number): Verdict {
  if (cache.get(q.queryHash) !== q) return { kind: 'gone' }
  // Nothing shows it: marked stale for its next mount, not read.
  if (!q.isActive()) return { kind: 'mark' }
  const sent = g.sent.get(q)
  if (sent && sent.at >= askedAt) return { kind: 'answered' }
  if (q.state.fetchStatus === 'fetching') return { kind: 'wait' }
  let wire = sent ? wireTime(sent) : undefined
  if (sent?.url && wire === undefined && sendTimes.size > 0 && now - (sent.settledAt ?? 0) < SEND_TIME_WAIT_MS) {
    // Answered moments ago, and its send time not reported yet: look again shortly.
    return { kind: 'wait', at: (sent.settledAt ?? now) + SEND_TIME_WAIT_MS }
  }
  wire ??= sent?.at
  if (wire !== undefined && wire > askedAt) return { kind: 'answered' }
  const at = wire === undefined ? now : spacedSend(wire, askedAt)
  return at <= now ? { kind: 'now' } : { kind: 'wait', at }
}

/** When a read owed an ask made at *askedAt* is sent, its last request having left at *wire*: no
 *  sooner than `GATHER_SPACING_MS` after that request, and no later than that long after the ask, so
 *  it is both spaced from the last read and within a second of the event. The slack goes first when
 *  the two cannot both have it: an event landing 8 ms after a read (drive run 040036) put a slacked
 *  read 1.014 s after it. */
function spacedSend(wire: number, askedAt: number): number {
  const spaced = wire + GATHER_SPACING_MS
  return Math.max(spaced, Math.min(spaced + SPACING_SLACK_MS, askedAt + GATHER_SPACING_MS - SPACING_SLACK_MS))
}

/** The project collection is a read over every project, seconds on a large Hub: it is sent after
 *  the stage reads of the same check, so it does not take their connections first. */
const readsProjects = (filters?: InvalidateFilters) => filters?.queryKey?.[0] === 'projects'

/** Resolve the window's asks to the cached queries they match, and read each query that is due
 *  once, however many events and listeners asked for it (`verdictFor`); the rest stay owed and are
 *  looked at again when they are due or their request answers. An ask whose queries are all due is
 *  sent with its own filters, as it was asked. */
function checkGathered(queryClient: QueryClient, g: Gatherer): void {
  g.timer = null
  g.timerAt = Infinity
  const now = Date.now()
  const cache = queryClient.getQueryCache()
  const sends: Array<InvalidateFilters | undefined> = []
  const taken = new Set<Query>()
  let next = Infinity
  const owe = (q: Query, askedAt: number, at?: number) => {
    if ((g.owed.get(q) ?? -Infinity) < askedAt) g.owed.set(q, askedAt)
    if (at !== undefined) next = Math.min(next, at)
  }
  if (g.windowAt !== null && now >= g.windowAt) {
    g.windowAt = null
    const distinct = new Map<string | number, { filters?: InvalidateFilters; at: number }>()
    g.asks.forEach((ask, i) => {
      const f = ask.filters
      const id = f && !f.predicate ? JSON.stringify([f.queryKey ?? null, f.exact ?? false]) : i
      const seen = distinct.get(id)
      distinct.delete(id)
      distinct.set(id, { filters: f, at: Math.max(ask.at, seen?.at ?? -Infinity) })
    })
    g.asks = []
    const ordered = [...distinct.values()].sort((a, b) => Number(readsProjects(a.filters)) - Number(readsProjects(b.filters)))
    for (const ask of ordered) {
      const queries = cache.findAll(ask.filters ?? {})
      const mine = new Set<Query>()
      let whole = true
      for (const q of queries) {
        if (taken.has(q)) {
          whole = false
          continue
        }
        taken.add(q)
        const askedAt = Math.max(ask.at, g.owed.get(q) ?? -Infinity)
        g.owed.delete(q)
        const verdict = verdictFor(g, cache, q, askedAt, now)
        if (verdict.kind === 'now' || verdict.kind === 'mark') {
          mine.add(q)
        } else {
          whole = false
          if (verdict.kind === 'wait') owe(q, askedAt, verdict.at)
        }
      }
      if (whole) sends.push(ask.filters)
      else if (mine.size > 0) sends.push({ ...ask.filters, predicate: (q) => mine.has(q) })
    }
  }
  const later: Query[] = []
  g.owed.forEach((askedAt, q) => {
    if (taken.has(q)) return
    const verdict = verdictFor(g, cache, q, askedAt, now)
    if (verdict.kind === 'wait') {
      if (verdict.at !== undefined) next = Math.min(next, verdict.at)
      return
    }
    g.owed.delete(q)
    if (verdict.kind === 'now' || verdict.kind === 'mark') later.push(q)
  })
  if (later.length > 0) {
    const projects = (q: Query) => q.queryKey[0] === 'projects'
    for (const group of [later.filter((q) => !projects(q)), later.filter(projects)]) {
      const these = new Set(group)
      if (these.size > 0) sends.push({ predicate: (q) => these.has(q) })
    }
  }
  g.flushing = now
  try {
    for (const filters of sends) void (filters ? queryClient.invalidateQueries(filters) : queryClient.invalidateQueries())
  } finally {
    g.flushing = null
  }
  if (g.windowAt !== null) next = Math.min(next, g.windowAt)
  if (next < Infinity) scheduleCheck(queryClient, g, next)
}

/** The time an ask made now is dated: while a check is sending its requests, that check's time,
 *  so a query function asking from inside one is answered by the requests sent beside it. */
export function refreshClock(queryClient: QueryClient): number {
  return gathererFor(queryClient).flushing ?? Date.now()
}

/** The one way a stream listener asks for a refresh. Asks are gathered for `GATHER_MS`, and then
 *  each cached query they match is read once, however many events and listeners asked for it, and
 *  never within `GATHER_SPACING_MS` of its last request (`checkGathered`). `immediate` skips the
 *  window: only the open chat's live parts use it. `asOf` dates the ask earlier than now: a request
 *  that left after that answers it. The operator's own actions never come here — a mutation calls
 *  `invalidateQueries` itself, which is how a click is told apart from an event. */
export function requestRefresh(
  queryClient: QueryClient,
  filters?: InvalidateFilters,
  options: { immediate?: boolean; asOf?: number } = {},
): void {
  const g = gathererFor(queryClient)
  if (options.immediate) {
    invalidateCoalesced(queryClient, filters)
    return
  }
  const now = Date.now()
  g.asks.push({ filters, at: options.asOf ?? now })
  if (g.windowAt === null) {
    g.windowAt = now + GATHER_MS
    scheduleCheck(queryClient, g, g.windowAt)
  }
}

interface Invalidator {
  count: number
  listener: SSEListener
  unsubReconnect: () => void
}
const invalidators = new Map<QueryClient, Invalidator>()

/** Install the tab's one event-to-cache handler for *queryClient* (reference-counted), plus the
 *  one full refresh on reconnect. Every `useSSE()` call shares it, so N subscribers cost one
 *  refresh per event, not N. Returns the release function. */
function acquireInvalidator(queryClient: QueryClient): () => void {
  let inv = invalidators.get(queryClient)
  if (!inv) {
    const listener: SSEListener = (event) => applyInvalidation(queryClient, event)
    listeners.add(listener)
    // From the first read on, so a read sent before a stage frame is known to be older than it.
    watchStageReads(queryClient)
    const unsubReconnect = onSseReconnect(() => invalidateCoalesced(queryClient))
    inv = { count: 0, listener, unsubReconnect }
    invalidators.set(queryClient, inv)
  }
  inv.count += 1
  const owned = inv
  return () => {
    owned.count -= 1
    if (owned.count <= 0 && invalidators.get(queryClient) === owned) {
      listeners.delete(owned.listener)
      owned.unsubReconnect()
      invalidators.delete(queryClient)
    }
  }
}

export function useSSE(onEvent?: SSEListener) {
  const { hubUrl, apiKey, isConfigured } = useConfigStore()
  const queryClient = useQueryClient()
  const listenerRef = useRef<SSEListener | null>(null)
  // Keep onEvent in a ref so the effect below doesn't need it as a dep.
  // This prevents constant listener teardown/re-add on every render.
  const onEventRef = useRef(onEvent)
  onEventRef.current = onEvent

  useEffect(() => {
    if (!isConfigured) return
    subscriberCount += 1
    connect(hubUrl, apiKey)
    return () => {
      subscriberCount = Math.max(0, subscriberCount - 1)
      // The stream is shared by every useSSE consumer. Only the final
      // subscriber may tear it down; unmounting a page must not interrupt
      // another page's live updates.
      if (subscriberCount === 0) {
        cancelReconnect()
      }
    }
  }, [hubUrl, apiKey, isConfigured])

  // When the user clears their config (e.g. logout), tear down any pending
  // reconnect timer so we don't keep retrying in the background.
  useEffect(() => {
    if (!isConfigured) {
      cancelReconnect()
    }
  }, [isConfigured])

  useEffect(() => {
    if (!isConfigured) return
    return acquireInvalidator(queryClient)
  }, [queryClient, isConfigured])

  useEffect(() => {
    const handler: SSEListener = (event) => onEventRef.current?.(event)
    listenerRef.current = handler
    listeners.add(handler)
    return () => {
      listeners.delete(handler)
      listenerRef.current = null
    }
  }, [queryClient]) // onEvent intentionally omitted — use onEventRef instead
}
