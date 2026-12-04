import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import type { AgentRunFacts, ContextUsage } from './agents'
import { ApiError, deleteJson, getJson, patchJson, postJson } from './client'
import { useConfigStore } from '@/store/configStore'
import { agentListFilter, requestRefresh, useSSE } from '@/hooks/useSSE'
import { NEW_SESSION_ID } from '@/lib/constants'
import { hubDate } from '@/lib/hubTime'
import { coalescedReads, coalescedReadsByGroup } from '@/lib/coalescedReads'

export type TimelineEntryKind = 'operator_input' | 'agent_output' | 'inbound_peer' | 'outbound_peer' | 'settings_proposal'

export type AgentOutputKind =
  | 'text'
  | 'thinking'
  | 'tool_use'
  | 'tool_result'
  | 'status'
  | 'diagnostic'
  | 'error'

/** One entry in the merged conversation timeline (task 8.3) — matches
 * hub/hub/api/v1/agent_chat.py's `TimelineEntry`. */
export interface TimelineEntry {
  id: string
  kind: TimelineEntryKind
  content: string
  timestamp: string
  /** `abandoned` means the Hub stopped trying to deliver it — the input is gone, and this is
   *  the only thing that says so. See `agent_chat.py`'s `TimelineEntry`. */
  delivery_state: 'delivered' | 'queued' | 'abandoned'
  /** The *other* agent's name — set for inbound_peer/outbound_peer only. */
  participant?: string | null
  /** outbound_peer only. Nullable — required by `send_message` going forward, but the column
   *  predates that requirement, so an older row has none. */
  subject?: string | null
  /** agent_output only. */
  output_kind?: AgentOutputKind | null
  payload?: Record<string, unknown> | null
  run_id?: string | null
  sequence?: number | null
  /** operator_input/inbound_peer only. */
  hop_depth?: number | null
  hop_budget_exceeded?: boolean | null
  /** Why the Hub gave up. Set only with `delivery_state === 'abandoned'`. */
  abandoned_reason?: string | null
  /** settings_proposal only: the proposal placed here, at its time (D5). The card reads the
   *  proposal itself from the project's settings-proposals query. */
  proposal_id?: string | null
}

export interface ChatHistoryResponse {
  conversation_id: string | null
  session_id: string | null
  agent: string
  entries: TimelineEntry[]
  /** How every run these `entries` name ended, keyed by `run_id` — the same `RunFacts` shape the
   *  timeline route serves, carried here so the facts arrive on the response that carries the
   *  turns they describe.
   *
   *  The timeline route's map is scoped to its own fifty-event window; this one is scoped to
   *  these entries, so a turn on screen always has its run's row (F274). A lookup miss means
   *  "no run row for this id", never "this run has not ended".
   *
   *  Required rather than optional, matching `AgentTimelineResponse.runs`: the server always
   *  serves the key (`default_factory=dict`), and the only absence a reader has to handle is the
   *  query having no data yet. */
  runs: Record<string, AgentRunFacts>
}

/** Whether a conversation needs the operator, without opening it. `waiting` outranks `running`:
 *  a run blocked on a question is still running, but stopping for the operator is the part they
 *  have to see. */
export type ConversationAttention = 'running' | 'waiting' | 'idle'

/** Where a conversation came from, recorded at creation and immutable. `handoff` and `spec` are
 *  accepted by the Hub with no producer yet. */
export type ConversationOrigin = 'operator' | 'peer' | 'handoff' | 'spec' | 'job'

/** Which loop's firing created this conversation. `label` is the loop's job name, the same
 *  pairing the loops index uses, so one loop is named one way wherever it appears. */
export interface ConversationLoop {
  id: string
  label: string
}

export interface AgentConversation {
  id: string
  agent: string
  provider_session_id: string | null
  lifecycle: 'open' | 'archived'
  /** Null until the first message names it. Never render `id` as the label — see
   *  `conversationLabel` below. */
  title: string | null
  title_set_by_operator: boolean
  origin: ConversationOrigin
  /**
   * Set only when a loop firing created this thread; null otherwise.
   *
   * `origin === 'job'` cannot stand in for it — a plain scheduled job carries the same origin and
   * has no loop. Optional so a Hub predating the field degrades to "no marker" rather than to a
   * crash.
   */
  loop?: ConversationLoop | null
  /** How the latest Claude turn was billed; usage-window bars show for `subscription` and
   *  `overage` only (FR-16). */
  claude_billing?: 'subscription' | 'api_key' | 'overage' | null
  /**
   * How full *this* conversation's context is — not its agent's.
   *
   * `AgentSummary.context_usage` is one reading per agent, the newest across all of that agent's
   * threads. The composer is conversation-scoped, so reading the agent's value showed whichever
   * conversation last reported, in every conversation: measured on the trial Hub 2026-08-19,
   * agent `verifier` had three conversations at 18.56%, 16.6% and 15.9%, and all three composers
   * showed 15.9%.
   *
   * Null when this conversation has produced no reading yet — deliberately without falling back
   * to the agent's, since that fallback is the bug.
   */
  context_usage?: ContextUsage | null
  attention: ConversationAttention
  /** Where this conversation stands with its checkpoint threshold. `due` warns; `dismissed`
   *  does not warn again while there is still room to keep working, because re-asking an
   *  operator who said "not yet" is the same as not letting them say it; `final` is the one
   *  exception — near the window a dismissal has run out of room, and that warning carries no
   *  dismiss action because dismissal was already spent to reach it. */
  checkpoint_warning?: 'due' | 'dismissed' | 'final' | null
  created_at: string
  updated_at: string
  archived_at?: string | null
  /** Control id -> value (e.g. {"model": "claude-opus-5", "effort": "high"}). Null/empty
   * means the conversation inherits its agent's runner and the catalog's defaults. */
  runtime_overrides?: Record<string, string> | null
  /** The CLI the conversation's latest run launched on; null before a run recorded one. A started
   *  chat chooses only among its pool's entries on that CLI
   *  (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-its-pool`, FR-9). Absent from an
   *  older Hub. */
  started_cli?: string | null
  /**
   * The task this thread is about, if it is about one.
   *
   * Every turn here binds to it and is checked at its end — which is the whole reason the operator
   * has to be able to see it. A binding that silently governs whether work is checked, and cannot
   * be read anywhere, is the mechanism enforcing invisibly.
   */
  task_id?: string | null
  /** The checkpoint the operator started this conversation from, when they did. */
  started_from_checkpoint_id?: string | null
  /** The operator started it, wrote in it, or it was cut over from one of theirs
   *  (profiles-threads-and-builds-everywhere D1). Absent from an older Hub. */
  operator_thread?: boolean
  /** Its newest message or run, ISO-8601; what the sidebar's threads are ordered by. */
  last_activity_at?: string | null
}

export interface ProjectConversations {
  conversations: AgentConversation[]
  /** Archived rows are excluded from `conversations`, so their count has to be carried
   *  separately — a "Show archived (N)" control cannot state N from a list that omitted them. */
  archived_count: number
  /** The same count per agent, for the agent row's own "Show archived (N)". Agents with none
   *  are absent, not zero. Optional so a Hub that predates it degrades to "nothing archived"
   *  rather than to a crash. */
  archived_by_agent?: Record<string, number>
}

/** What navigation shows for a conversation. A conversation with no message yet is labelled as
 *  new; its identifier is never a label, on any surface. */
export function conversationLabel(conversation: AgentConversation): string {
  return conversation.title?.trim() || 'New thread'
}

export function useAgentConversations(agent: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()

  // The conversation lists refresh from useSSE's one shared handler.
  useSSE()

  return useQuery<AgentConversation[]>({
    queryKey: ['project', projectId, 'agent', agent, 'conversations'],
    queryFn: () =>
      getJson<AgentConversation[]>(`/api/v1/projects/${projectId}/agent/${agent}/conversations`),
    enabled: isConfigured && !!projectId && !!agent,
  })
}

/** Every conversation in one project, across its agents — what the rail draws.
 *
 * One request rather than one per expanded agent: the tree groups these by agent and the recency
 * view lists them as they come, so switching views costs nothing and expanding an agent shows its
 * conversations immediately instead of starting a fetch.
 *
 * `projectId` is explicit rather than taken from the config store, because the rail renders every
 * registered project, not only the selected one. */
export function useProjectConversations(projectId: string | null, lifecycle: 'open' | 'archived' = 'open') {
  const { isConfigured } = useConfigStore()

  useSSE()

  return useQuery<ProjectConversations>({
    queryKey: ['project', projectId, 'conversations', lifecycle],
    // The rail mounts one of these per registered project: the reads one render starts travel
    // together (`coalescedReads`), and a read on its own is the per-project route as before.
    queryFn: () => readProjectConversations(lifecycle, projectId as string),
    enabled: isConfigured && !!projectId,
  })
}

/** The operator's own threads in one project (`operator_threads=true`, D1 of
 *  profiles-threads-and-builds-everywhere): what the sidebar lists. Archived ones are read only
 *  when `enabled`, once the operator asks for them. Shares the `conversations` key prefix, so
 *  every invalidation of a project's listings refreshes these too. */
export function useOperatorThreads(projectId: string, lifecycle: 'open' | 'archived' = 'open', enabled = true) {
  const { isConfigured } = useConfigStore()

  useSSE()

  return useQuery<ProjectConversations>({
    queryKey: ['project', projectId, 'conversations', lifecycle, 'operator'],
    queryFn: () => readProjectConversations(`${lifecycle}&operator_threads=true`, projectId),
    enabled: isConfigured && enabled,
  })
}

/** How many projects one `GET /api/v1/conversations` may name (`agent_chat.py`'s own limit). */
const SIDEBAR_LISTING_LIMIT = 200

/** Grouped by the query string after `lifecycle=`, so the plain and the operator-only listings
 *  each travel in their own coalesced request. */
const readProjectConversations = coalescedReadsByGroup<ProjectConversations>((lifecycle) =>
  coalescedReads(
    (projectId) =>
      getJson<ProjectConversations>(`/api/v1/projects/${projectId}/conversations?lifecycle=${lifecycle}`, { background: true }),
    async (projectIds) => {
      const query = projectIds.map((id) => `project_id=${encodeURIComponent(id)}`).join('&')
      const body = await getJson<{ projects: Record<string, ProjectConversations>; missing: string[] }>(
        `/api/v1/conversations?${query}&lifecycle=${lifecycle}`,
        { background: true },
      )
      return { found: body.projects, missing: body.missing }
    },
    () => 'Project not found',
    SIDEBAR_LISTING_LIMIT,
  ),
)

/** What the Hub said when it refused, rather than the raw response body.
 *
 * Archiving is refused with a stated reason (a live run, an undelivered queue entry) and that
 * reason is the entire point of the refusal — surfacing "409" instead would leave the operator
 * with a row menu that silently does nothing. */
export function conversationErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    try {
      const detail = (JSON.parse(error.message) as { detail?: unknown }).detail
      if (typeof detail === 'string' && detail.trim()) return detail
    } catch {
      // Not a JSON body — fall through to the caller's wording.
    }
  }
  return fallback
}

interface ConversationRef {
  projectId: string
  agent: string
  conversationId: string
}

function conversationPath({ projectId, agent, conversationId }: ConversationRef): string {
  return `/api/v1/projects/${projectId}/agent/${agent}/conversations/${conversationId}`
}

/** Invalidates by the project prefix, so both the open and the archived listing refetch — an
 *  archive moves a row from one to the other, and refreshing only the one the operator was
 *  looking at leaves the other stale. */
function useConversationMutation<Variables extends ConversationRef>(
  run: (variables: Variables) => Promise<AgentConversation>,
) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: run,
    onSuccess: (_data, { projectId, agent }) => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'conversations'] })
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'agent', agent, 'conversations'] })
    },
  })
}

/** Plain functions for the conversation bar, which is rendered in tests without a
 *  QueryClientProvider (see `releaseConversationTask`). The Hub broadcasts `conversation_updated`
 *  for each, and both conversation listings refetch on it, so nothing is left stale. */
export function renameConversation(variables: ConversationRef & { title: string }): Promise<AgentConversation> {
  return patchJson<AgentConversation>(conversationPath(variables), { title: variables.title })
}

export function archiveConversation(variables: ConversationRef): Promise<AgentConversation> {
  return postJson<AgentConversation>(`${conversationPath(variables)}/archive`)
}

export function unarchiveConversation(variables: ConversationRef): Promise<AgentConversation> {
  return postJson<AgentConversation>(`${conversationPath(variables)}/unarchive`)
}

export function useRenameConversation() {
  return useConversationMutation<ConversationRef & { title: string }>(renameConversation)
}

/**
 * Stop attributing this thread's turns to the task it is bound to.
 *
 * The operator's half of the release rule. The other half is automatic — approving or rejecting the
 * task releases every thread bound to it. Nothing infers a release from what the conversation seems
 * to be about, because a wrong guess silently stops checking runs.
 *
 * A plain function rather than a mutation hook, matching `dismissCheckpointWarning` and
 * `withdrawQueueEntry`: the panel that calls it is rendered in tests without a QueryClientProvider,
 * so a hook here would make every one of those tests fail on a provider they do not need.
 */
export function releaseConversationTask(
  projectId: string,
  agent: string,
  conversationId: string,
): Promise<AgentConversation> {
  return deleteJson<AgentConversation>(
    `/api/v1/projects/${projectId}/agent/${agent}/conversations/${conversationId}/task`,
  )
}

export function useArchiveConversation() {
  return useConversationMutation<ConversationRef>(archiveConversation)
}

export function useUnarchiveConversation() {
  return useConversationMutation<ConversationRef>(unarchiveConversation)
}

const QUEUE_EVENT_TYPES = new Set([
  'queue_entry_queued',
  'queue_entry_delivered',
  'queue_entry_withdrawn',
  'queue_entry_released',
  'queue_chain_suspended',
  // The scheduler's give-up path has no run (`turn_scheduler.py`'s `_report_abandoned_entries`),
  // so `RUN_TERMINAL_EVENT_TYPES` below never fires for it — this is the only refresh signal an
  // abandonment without a run gets (`an-undelivered-message-says-how-its-last-attempt-ended`).
  'queue_entry_abandoned',
])

/** A run reaching a terminal status. These are here because the chat response carries `runs`
 *  now, and that map is only as fresh as the query it rides on.
 *
 *  The run row — not the streamed status line — is what `AgentTimeline` treats as authoritative
 *  for a turn's outcome, and the row is written by the code that broadcasts these four. An
 *  operator **stop** is the case with no cover at all: `stop_agent_run`
 *  (`agent_trigger.py:1571-1627`) force-terminates the process and writes no `AgentOutput` row,
 *  so nothing this predicate already matched will fire, and `run_stopped` is the only event a
 *  chat listener hears about that run ending. On the paths that do write a terminal status line,
 *  the `agent_output` event and the run row's commit are separate broadcasts, so a refetch
 *  triggered by the output alone can read the row while it still says `started`; these are what
 *  correct that.
 *
 *  Not `run_started` — a deliberate divergence from `eventBelongsToTimeline`, which takes it. A
 *  starting run adds nothing to a chat response that is not already carried by the
 *  `queue_entry_delivered` above it (the delivered entry names the new run in the same commit
 *  that creates it — see `AgentTimeline`'s `anotherRunIsUnderway`), and the conversation-scoped
 *  response is unbounded, so an extra refetch of it is a real cost.
 *
 *  `run_interrupted` is here for the case a subscribed client *can* see: any broadcast of it
 *  while clients are connected (for example from a Stop, should
 *  `stop-clears-a-run-an-earlier-hub-left-running` land) settles the `runs` map through this set.
 *  It does not rescue the Hub-restart case: `reconcile_interrupted_runs()` is awaited inside the
 *  lifespan (`main.py:402`, before `yield`), so that broadcast goes out before uvicorn serves
 *  anything and no reconnecting client can be subscribed yet. That case is served by `useSSE`'s
 *  reconnect handler, which invalidates every query (`useSSE.ts:404-412`). */
const RUN_TERMINAL_EVENT_TYPES = new Set([
  'run_completed',
  'run_failed',
  'run_stopped',
  'run_interrupted',
])

/** True if an SSE event names `agent` as its target, across the various
 * payload shapes used by message_created (`to` or `recipient`), agent_output
 * (`agent`), the queue lifecycle events (`agent`) that move entries
 * between the undelivered and delivered states this timeline renders, and the
 * run-terminal events (`agent`) that settle the `runs` map those turns are labelled from. */
export function eventTargetsAgent(eventType: string, data: unknown, agent: string): boolean {
  if (
    eventType !== 'message_created' &&
    eventType !== 'agent_output' &&
    !QUEUE_EVENT_TYPES.has(eventType) &&
    !RUN_TERMINAL_EVENT_TYPES.has(eventType)
  ) {
    return false
  }
  const d = (data ?? {}) as Record<string, unknown>
  return d.to === agent || d.recipient === agent || d.agent === agent
}

/** One streamed `agent_output` payload as the history route would return it. */
function outputPayloadToEntry(d: Record<string, unknown>): TimelineEntry | null {
  if (typeof d.id !== 'string' || typeof d.timestamp !== 'string') return null
  return {
    id: d.id,
    kind: 'agent_output',
    content: typeof d.content === 'string' ? d.content : '',
    timestamp: d.timestamp,
    delivery_state: 'delivered',
    output_kind: (d.kind as AgentOutputKind | undefined) ?? null,
    payload: (d.payload as Record<string, unknown> | null | undefined) ?? null,
    run_id: (d.run_id as string | null | undefined) ?? null,
    sequence: (d.sequence as number | null | undefined) ?? null,
  }
}

/** Put a streamed output line into a cached history in the place the route would have put it:
 *  in time order among the delivered entries, ahead of the still-queued ones the route appends
 *  last. Returns the same object when the line is already there. */
export function insertStreamedOutput(
  history: ChatHistoryResponse,
  entry: TimelineEntry,
  limit?: number,
): ChatHistoryResponse {
  if (history.entries.some((e) => e.id === entry.id)) return history
  const entries = history.entries.slice()
  let at = entries.length
  while (at > 0 && entries[at - 1].delivery_state === 'queued') at -= 1
  const t = hubDate(entry.timestamp).getTime()
  while (at > 0 && hubDate(entries[at - 1].timestamp).getTime() > t) at -= 1
  entries.splice(at, 0, entry)
  return { ...history, entries: limit && entries.length > limit ? entries.slice(-limit) : entries }
}

/** Apply a streamed output line to a cached history. True when it was applied, false when there
 *  is no cache to apply it to or the event is not a line (the caller then refetches). */
function applyStreamedOutput(
  queryClient: ReturnType<typeof useQueryClient>,
  queryKey: readonly unknown[],
  data: unknown,
  limit?: number,
): boolean {
  const entry = outputPayloadToEntry((data ?? {}) as Record<string, unknown>)
  if (!entry) return false
  if (!queryClient.getQueryData(queryKey)) return false
  queryClient.setQueryData<ChatHistoryResponse>(queryKey, (current) =>
    current ? insertStreamedOutput(current, entry, limit) : current,
  )
  return true
}

export function useAgentChatHistory(agent: string | null, conversationId: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()

  useSSE((event) => {
    const d = (event.data ?? {}) as { project_id?: string; agent?: string; conversation_id?: string | null }
    if (!agent || d.project_id !== projectId) return
    // The open conversation's run starting or ending shows at once, not after a gathering window
    // (`open-chat-immediate`): its history, and whether its agent is working (folded into the
    // roster). `run_started` names no conversation, so a run of this agent naming none counts.
    const openRun =
      !!conversationId &&
      event.type.startsWith('run_') &&
      d.agent === agent &&
      (!d.conversation_id || d.conversation_id === conversationId)
    if (openRun) requestRefresh(queryClient, agentListFilter(projectId ?? undefined), { immediate: true })
    if (eventTargetsAgent(event.type, event.data, agent)) {
      const queryKey = ['project', projectId, 'agent', agent, 'chat', conversationId]
      if (event.type === 'agent_output') {
        // A line carries everything the history route would say about it: apply it, do not
        // re-read the whole conversation. Another conversation's line is not this history's.
        const line = event.data as { conversation_id?: string | null }
        // The history route filters on conversation_id equality, so a line with none is in no
        // conversation's history either.
        if (conversationId && line.conversation_id !== conversationId) return
        if (applyStreamedOutput(queryClient, queryKey, event.data)) return
      }
      requestRefresh(queryClient, { queryKey }, { immediate: openRun })
    }
  })

  return useQuery<ChatHistoryResponse>({
    queryKey: ['project', projectId, 'agent', agent, 'chat', conversationId],
    queryFn: () =>
      getJson<ChatHistoryResponse>(
        `/api/v1/projects/${projectId}/agent/${agent}/chat/${conversationId}`,
      ),
    enabled:
      isConfigured && !!projectId && !!agent && !!conversationId && conversationId !== NEW_SESSION_ID,
  })
}

export function useAgentRecentChat(agent: string | null, limit: number = 50) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()

  useSSE((event) => {
    const d = (event.data ?? {}) as { project_id?: string }
    if (agent && d.project_id === projectId && eventTargetsAgent(event.type, event.data, agent)) {
      const queryKey = ['project', projectId, 'agent', agent, 'chat', 'recent', limit]
      if (event.type === 'agent_output' && applyStreamedOutput(queryClient, queryKey, event.data, limit)) {
        return
      }
      requestRefresh(queryClient, { queryKey })
    }
  })

  return useQuery<ChatHistoryResponse>({
    queryKey: ['project', projectId, 'agent', agent, 'chat', 'recent', limit],
    queryFn: () =>
      getJson<ChatHistoryResponse>(`/api/v1/projects/${projectId}/agent/${agent}/chat?limit=${limit}`),
    enabled: isConfigured && !!projectId && !!agent,
  })
}
