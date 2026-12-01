import { useEffect, useRef } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { deleteJson, getJson, patchJson, postJson } from './client'
import { useConfigStore } from '@/store/configStore'
import { onSseReconnect, requestRefresh, useSSE, SSEEvent } from '@/hooks/useSSE'
import { hubDate } from '@/lib/hubTime'
import { BACKSTOP_MS } from '@/lib/backstopPoll'
import { PERMISSION_MODE_CONTROL } from './modelCatalog'
import type { ReachGrants } from './projects'
import type { AgentPoolEntry, PoolEntryWrite } from './agentPool'

/** A running turn the harness has sent nothing for in an hour (the Hub's `quiet_turns`). The turn
 *  keeps running; the notice goes when the harness sends something, the turn ends or Stop is pressed. */
export interface QuietNotice {
  run_id: string
  agent: string
  task_id: string | null
  build_id: string | null
  quiet_seconds: number
  quiet_since: string
  raised_at: string
}

/** One of an agent's running runs (`AgentSummary.running_runs`). */
export interface RunningRun {
  run_id: string
  conversation_id: string | null
  task_id: string | null
  started_at: string | null
  /** Set while the turn is quiet; null or absent otherwise (and from an older Hub). */
  quiet?: QuietNotice | null
}

export interface AgentSummary {
  name: string
  /** What this agent is for, in the operator's words. Absent when unset — never "". */
  description?: string | null
  status: string
  latest_status_msg?: string
  last_seen?: string
  message_count: number
  active_task_count: number
  /** "open" or "archived". Only ever "archived" for a caller that asked for archived agents. */
  lifecycle?: 'open' | 'archived'
  /** The profile this agent was folded into; null/absent for one that was not. A folded agent is
   *  archived for good: its history stays readable, and it accepts no new turn. */
  folded_into?: string | null
  runner?: string  // The bound Runner's CLI; "native" when there is no binding
  display_model?: string  // e.g. "Claude", "Kimi", "Minimax" — derived from runner
  context_usage?: ContextUsage
  session_started_at?: string  // ISO timestamp when current session started
  /** The conversation the agent's live run belongs to. `status` is the agent's, not a
   *  conversation's: a screen on another of its conversations reads this to tell the turn is
   *  elsewhere (F844). Null/absent with no run, a run that has no conversation, or an older Hub. */
  running_conversation_id?: string | null
  /** Every running run of this agent, oldest first, each with its conversation and task (FR-11):
   *  with profiles running in parallel there can be several. Absent from an older Hub. */
  running_runs?: RunningRun[]
  runner_options?: Record<string, unknown>  // Runner-specific options (e.g., memory for Codex)
  color_index?: number | null  // Stable palette index, assigned once at registration
  runner_id?: string | null  // Bound Runner record, if any (runner-agent-charter-separation)
  charter_id?: string | null  // Bound Charter record, if any (runner-agent-charter-separation)
  /** How long this agent waits on the operator. `null` means the built-in default. */
  permission_timeout_seconds?: number | null
  question_timeout_seconds?: number | null
  /** What this agent may do when the conversation has not said. `null` is the built-in default. */
  default_permission_mode?: string | null
  /** The posture this agent's next run gets when nobody chose one, as the spawn decides it; and
   *  what clearing its default would give (the same without Full access). Null with no runner
   *  bound; absent from a Hub older than F283's fix, which a reader treats as unknown. */
  permission_mode_at_rest?: string | null
  permission_mode_built_in?: string | null
  /** Whether `permission_mode_built_in` is the project's default rather than the runner's own. */
  permission_mode_from_project?: boolean
  /** This agent's own reach grants, replacing the project's whole; null inherits them. */
  reach_grants?: ReachGrants | null
  /** The project's grants, which this agent has when `reach_grants` is null. */
  project_reach_grants?: ReachGrants | null
  /** Per-agent checkpoint overrides. All null means "inherit the project's". */
  checkpoint_mode?: 'off' | 'offered' | 'automatic' | null
  checkpoint_threshold_mode?: 'percent' | 'tokens' | null
  checkpoint_threshold_value?: number | null
  checkpoint_notes_value?: number | null
  /** The bound runner's own compaction point (95 for Claude and Codex, 80 for Copilot); null with
   *  no bound runner (`a-copilot-run-shows-its-credits` D10). */
  checkpoint_compaction_percent?: number | null
  /** Two independent grants, both closed by default. Summary access is not transcript access. */
  can_read_checkpoints?: boolean
  can_recall?: boolean
  /** Authority over what ships: accepted evidence is what lets approval merge an agent's work. */
  can_accept_evidence?: boolean
  /** The operator's switch for keeping the specification corpus true; off by default, and only the
   *  operator can change it (`an-agent-the-operator-trusts-can-tidy-the-specs`). */
  can_admin_specs?: boolean
  /** The runners and efforts it may run on, one the default (`a-profile-runs-each-task-on-a-runner-
   *  and-model-chosen-from-its-pool`, FR-1). Absent from an older Hub. */
  pool?: AgentPoolEntry[]
  /** Only the keys `ROSTER_CONFIG_KEYS` (hub/hub/api/v1/agents.py) allows back (F244) — a
   *  credential stored under some other key never reaches this listing. */
  config?: {
    /** Copilot's own built-in review agents this agent consults before its verdict (design D8). */
    copilot_review_agents?: string[]
    /** Whether this agent's Copilot spawn loads the built-in GitHub MCP server (design D9). */
    copilot_github_mcp?: boolean
    /** A Copilot SDK profile's default context window: the model's standard window (`default`) or
     *  its long one. Absent reads as `long_context`. */
    copilot_context_window?: 'default' | 'long_context'
  }
}

export interface AgentLaunchability {
  runner?: string
  present: boolean
  authorized: boolean
  runnable: boolean
  reason?: string | null
  /** Only meaningful for an agent the Hub can trigger directly (a bound Runner) and
   * only once `runnable` already holds — `null` means "not applicable", not "unready".
   * See openspec/changes/2026-08-06-agent-messaging-delivery/tasks.md §6. */
  collaboration_ready?: boolean | null
  collaboration_reason?: string | null
}

export interface AgentLaunchabilityResponse {
  agents: Record<string, AgentLaunchability>
}

/** Either `runner_id` or both `provider` and `model` — not both, not neither. See
 * `OperatorAgentCreate` in hub/hub/api/v1/agents.py for the same contract. */
export type AgentCreate =
  | { name: string; runner_id: string; charter_id?: string }
  | { name: string; provider: string; model: string; charter_id?: string }

export interface CreatedAgent {
  id: string
  name: string
  runner_id: string
  charter_id?: string | null
  color_index: number
}

export interface ContextUsage {
  status: ContextUsageStatus
  source: string
  basis?: ContextUsageBasis | null
  context_tokens?: number | null
  limit_tokens?: number | null
  percent?: number | null
  model?: string | null
  session_id?: string | null
  observed_at: number
  breakdown?: ContextUsageBreakdown | null
}

export type ContextUsageStatus = 'measured' | 'estimated' | 'unsupported' | 'unavailable'

export type ContextUsageBasis =
  | 'provider_context'
  | 'latest_request_input'
  | 'provider_reported_ratio'
  | 'cumulative_delta'

export interface ContextUsageBreakdown {
  input_tokens?: number
  output_tokens?: number
  cache_read_tokens?: number
  cache_creation_tokens?: number
  reasoning_tokens?: number
  cached_input_tokens?: number
}

export interface AgentTimelineEvent {
  id: string
  event_type: string
  timestamp: string
  summary: string
  data: Record<string, unknown>
}

/** Every lifecycle status a run can be in; `started` is the only one that is not terminal.
 *
 *  It lives here, beside the response that carries it, rather than in `lib/agentTimelineModel`
 *  where it used to: the timeline route now *states* a run's status (renaming `Run.status`'s
 *  `running` to `started` at the boundary, design D5), so this is a wire value rather than
 *  something the client reduces its way to. */
export type RunLifecycleStatus =
  | 'started'
  | 'completed'
  | 'failed'
  | 'stopped'
  | 'interrupted'

/** What a run's own row records about how it went — the server's `RunFacts`.
 *
 *  Read from `Run`, never from which lifecycle events happen to have landed in the window, so
 *  a run whose terminal event is outside the window still reports its outcome. */
export interface AgentRunFacts {
  status: RunLifecycleStatus
  exit_code?: number | null
  started_at: string
  ended_at?: string | null
  error?: string | null
  /** Where this run wrote outside its workspace, `Run.outside_workspace_writes` verbatim: null is
   *  "not observed", `[]` "observed, nothing left". Each element carries `kind`; one destination
   *  is `{kind, name, tool, path, calls}`, and past the bound one `{kind: "overflow", destinations}`. */
  outside_workspace_writes?: OutsideWrite[] | null
}

export interface OutsideWrite {
  kind: string
  name?: string | null
  tool?: string
  path?: string
  calls?: number
  destinations?: number
}

/** The timeline response: the events, and the facts of the runs those events name.
 *
 *  `runs` is keyed by `run_id` and holds a row for exactly the runs the returned events name.
 *  A lookup miss therefore means "no run row for this id", never "this run has not ended". */
export interface AgentTimelineResponse {
  events: AgentTimelineEvent[]
  runs: Record<string, AgentRunFacts>
}

export interface AgentOutputLine {
  id: string
  agent: string
  session_id?: string
  content: string
  timestamp: string
  kind?: StreamEventKind | null
  payload?: Record<string, unknown> | null
  run_id?: string | null
  sequence?: number | null
}

export type StreamEventKind =
  | 'text' | 'thinking' | 'tool_use' | 'tool_result'
  | 'status' | 'diagnostic' | 'error'

export interface AgentSession {
  id: string
  type: string
  path: string
  last_active?: string
  started_at?: string
}

/** Which agents a caller wants. `open` is the default everywhere an agent is *offered*.
 *
 *  `all` exists for the one surface that must still resolve an archived agent — its own
 *  configuration page, which is where unarchiving happens. */
export type AgentLifecycleFilter = 'open' | 'archived' | 'all'

export function useAgents(lifecycle: AgentLifecycleFilter = 'open') {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()

  // Invalidate immediately when the CLI pushes a session_synced SSE event
  // session_synced refreshes the roster from useSSE's one shared handler.
  useSSE()

  // Invalidated by session_synced above and by agent_heartbeat/context_warning
  // in useSSE.ts's central switch; a lost connection is now visible (the
  // StatusBar "Reconnecting…" indicator) and self-heals via the
  // invalidateQueries() reconciliation on reconnect, so the poll fallback
  // this used to need is no longer necessary.
  return useQuery<AgentSummary[]>({
    // The filter is part of the key: an "all" fetch must not overwrite the open roster every
    // other surface reads, or opening one settings page would put archived agents in the rail.
    queryKey: ['project', projectId, 'agents', ...(lifecycle === 'open' ? [] : [lifecycle])],
    queryFn: () =>
      getJson<AgentSummary[]>(
        `/api/v1/projects/${projectId}/agents${lifecycle === 'open' ? '' : `?lifecycle=${lifecycle}`}`,
      ),
    enabled: isConfigured && !!projectId,
  })
}

export function useArchiveAgent() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: async ({
      agent,
      archived,
      discardQueueEntryIds = [],
    }: {
      agent: string
      archived: boolean
      discardQueueEntryIds?: string[]
    }) => {
      for (const entryId of discardQueueEntryIds) {
        await deleteJson(`/api/v1/projects/${projectId}/queue/entries/${entryId}`)
      }
      return postJson<{ name: string; lifecycle: string }>(
        `/api/v1/projects/${projectId}/agents/${agent}/${archived ? 'archive' : 'unarchive'}`,
        {},
      )
    },
    onSuccess: () => {
      // Every roster variant, not just the open one — the settings page is reading `all`, and it
      // is the surface the operator is looking at when this resolves.
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' &&
          query.queryKey[1] === projectId &&
          query.queryKey[2] === 'agents',
      })
      // The rail's agent list is the projects summary (open agents only), so an archive or an
      // unarchive moves a conversation between the tree and its Archived agents group (F193).
      queryClient.invalidateQueries({ predicate: (query) => query.queryKey[0] === 'projects' })
    },
  })
}

/** One reason a fold cannot go ahead (`GET .../agents/{name}/fold`, `refusals`). */
export interface FoldRefusal {
  code: string
  message: string
  ids: string[]
}

/** A setting where the source differs from the profile; the profile's value is the one kept. The
 *  values are whatever the setting is (a runner, a charter, a flag, a policy object). */
export interface FoldSettingDifference {
  setting: string
  source: unknown
  profile: unknown
}

/** One open reference to the source that the fold re-points to the profile. */
export interface FoldOpenWork {
  kind: string
  id: string
  field: string
  title: string
}

/** What folding one agent into another would do, and every reason it cannot (read-only). */
export interface FoldPreview {
  source: string
  profile: string
  can_fold: boolean
  refusals: FoldRefusal[]
  setting_differences: FoldSettingDifference[]
  pool_entries_added: AgentPoolEntry[]
  open_work: FoldOpenWork[]
  /** The one profile setting a fold can write (a pool-less profile takes the source's runner). */
  profile_changes?: Array<{ setting: string; profile: unknown; after: unknown }>
}

/** The preview of folding `agent` into `into`; idle until a profile is chosen. */
export function useFoldPreview(agent: string, into: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<FoldPreview>({
    queryKey: ['project', projectId, 'agent-fold-preview', agent, into],
    queryFn: () =>
      getJson<FoldPreview>(
        `/api/v1/projects/${projectId}/agents/${agent}/fold?into=${encodeURIComponent(into ?? '')}`,
      ),
    enabled: isConfigured && !!projectId && !!into,
    // A preview is an answer about now: never reuse one the operator did not just ask for.
    staleTime: 0,
    gcTime: 0,
  })
}

/** Fold `agent` into `into`: one way. Refreshes every roster and the rail, as an archive does. */
export function useFoldAgent() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, into }: { agent: string; into: string }) =>
      postJson<{ name: string; folded_into: string }>(
        `/api/v1/projects/${projectId}/agents/${agent}/fold`,
        { into },
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({
        predicate: (query) => query.queryKey[0] === 'project' && query.queryKey[1] === projectId,
      })
      queryClient.invalidateQueries({ predicate: (query) => query.queryKey[0] === 'projects' })
    },
  })
}

/** The description bound to `MAX_DESCRIPTION_CHARS` in hub/hub/api/v1/agents.py. The API is the
 *  real guard; the input's maxLength stops the operator typing past it rather than being the only
 *  thing that catches it. */
export const MAX_AGENT_DESCRIPTION_CHARS = 256

/** Set or clear what this agent is for. `null` and a blank string are the same thing to the API,
 *  which normalizes both to no description. */
export function useUpdateAgentDescription() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, description }: { agent: string; description: string | null }) =>
      patchJson(`/api/v1/projects/${projectId}/agents/${agent}`, { description }),
    onSuccess: () => {
      // Every roster variant: the settings page reads `all`, and it is the surface being looked at.
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' &&
          query.queryKey[1] === projectId &&
          query.queryKey[2] === 'agents',
      })
    },
  })
}

/** Replaces the agent's whole pool (FR-3); the Hub refuses an entry its model does not offer, or
 *  a pool that drops the default without naming another, and changes nothing. */
export function useUpdateAgentPool() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, pool }: { agent: string; pool: PoolEntryWrite[] }) =>
      patchJson(`/api/v1/projects/${projectId}/agents/${agent}`, { pool }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' && query.queryKey[1] === projectId && query.queryKey[2] === 'agents',
      })
    },
  })
}

/** The agent's default posture. `null` clears it back to the built-in default.
 *
 * Writing this also rewrites the legacy `config.yolo` flag server-side — they are the same
 * choice at two ages, not two settings, and the Hub keeps them saying one thing. */
export function useUpdateAgentPermissionDefault() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, mode }: { agent: string; mode: string | null }) =>
      patchJson(`/api/v1/projects/${projectId}/agents/${agent}`, {
        default_permission_mode: mode,
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' &&
          query.queryKey[1] === projectId &&
          query.queryKey[2] === 'agents',
      })
    },
  })
}

/** An agent's own reach grants (reach-1019): an object replaces the project's whole, null
 *  inherits them again. */
export function useUpdateAgentReachGrants() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, grants }: { agent: string; grants: ReachGrants | null }) =>
      patchJson(`/api/v1/projects/${projectId}/agents/${agent}`, { reach_grants: grants }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' &&
          query.queryKey[1] === projectId &&
          query.queryKey[2] === 'agents',
      })
    },
  })
}

/**
 * An agent's checkpoint override, applied as a whole threshold or not at all.
 *
 * Mode and value travel together. Sending one without the other is refused by the Hub, because an
 * agent inheriting `percent` and supplying `150` would read as 150% and never fire — configured
 * to look at, inert in practice.
 */
export function useUpdateAgentCheckpointOverride() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, mode, value, notes }: {
      agent: string
      mode: 'percent' | 'tokens' | null
      value: number | null
      notes: number | null
    }) =>
      patchJson(`/api/v1/projects/${projectId}/agents/${agent}`, {
        checkpoint_threshold_mode: value === null ? null : mode,
        checkpoint_threshold_value: value,
        checkpoint_notes_value: value === null ? null : notes,
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' &&
          query.queryKey[1] === projectId &&
          query.queryKey[2] === 'agents',
      })
    },
  })
}

/** Whether this agent checkpoints at all, independently of the threshold it uses. Null inherits. */
export function useUpdateAgentCheckpointMode() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, mode }: { agent: string; mode: string | null }) =>
      patchJson(`/api/v1/projects/${projectId}/agents/${agent}`, { checkpoint_mode: mode }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' &&
          query.queryKey[1] === projectId &&
          query.queryKey[2] === 'agents',
      })
    },
  })
}

/** One of the two access grants. Separate calls, because they are separate permissions. */
export function useUpdateAgentGrant() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, grant, enabled }: {
      agent: string
      grant: 'can_read_checkpoints' | 'can_recall' | 'can_accept_evidence' | 'can_admin_specs'
      enabled: boolean
    }) => patchJson(`/api/v1/projects/${projectId}/agents/${agent}`, { [grant]: enabled }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' &&
          query.queryKey[1] === projectId &&
          query.queryKey[2] === 'agents',
      })
    },
  })
}

/** Which of Copilot's own built-in review agents this agent consults before its verdict (design
 *  D8). Sent as the whole list, like the checkpoint override above — a toggle computes the next
 *  list and sends that, rather than one entry at a time. */
export function useUpdateAgentReviewAgents() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, agents }: { agent: string; agents: string[] }) =>
      patchJson(`/api/v1/projects/${projectId}/agents/${agent}`, {
        config: { copilot_review_agents: agents },
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' &&
          query.queryKey[1] === projectId &&
          query.queryKey[2] === 'agents',
      })
    },
  })
}

/** A Copilot SDK profile's default context window, used by every flow and task run of it and by a
 *  conversation that does not choose its own (D3). */
export function useUpdateAgentContextWindow() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, window }: { agent: string; window: 'default' | 'long_context' }) =>
      patchJson(`/api/v1/projects/${projectId}/agents/${agent}`, {
        config: { copilot_context_window: window },
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' &&
          query.queryKey[1] === projectId &&
          query.queryKey[2] === 'agents',
      })
    },
  })
}

/** Whether this agent's Copilot spawn loads the built-in GitHub MCP server (design D9). */
export function useUpdateAgentGithubMcp() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ agent, enabled }: { agent: string; enabled: boolean }) =>
      patchJson(`/api/v1/projects/${projectId}/agents/${agent}`, {
        config: { copilot_github_mcp: enabled },
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === 'project' &&
          query.queryKey[1] === projectId &&
          query.queryKey[2] === 'agents',
      })
    },
  })
}

export function useCreateAgent() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: (agent: AgentCreate) =>
      postJson<CreatedAgent>(`/api/v1/projects/${projectId}/agents`, agent),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'agents'] })
      queryClient.invalidateQueries({ predicate: (query) => query.queryKey[0] === 'projects' })
    },
  })
}

export function useAgentLaunchability() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<AgentLaunchabilityResponse>({
    queryKey: ['project', projectId, 'agents', 'launchability'],
    queryFn: () =>
      getJson<AgentLaunchabilityResponse>(`/api/v1/projects/${projectId}/agents/launchability`),
    enabled: isConfigured && !!projectId,
    staleTime: 30_000,
  })
}

/** True if an SSE event carries one of the three source rows the timeline
 * endpoint merges (Message, EventLog, AgentHeartbeat) for the given agent. */
export function eventBelongsToTimeline(event: SSEEvent, name: string): boolean {
  const d = (event.data ?? {}) as Record<string, unknown>
  switch (event.type) {
    case 'message_created':
      return d.from === name || d.to === name || d.recipient === name
    case 'log_event':
    case 'agent_heartbeat':
    case 'permission_denied':
    case 'question_not_asked': // retired backstop; kept so old event_logs rows still route
    case 'run_started':
    case 'run_completed':
    case 'run_failed':
    case 'run_stopped':
    case 'run_interrupted':
      return d.agent === name
    default:
      return false
  }
}

export function useAgentTimeline(name: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()

  useSSE((event) => {
    const d = (event.data ?? {}) as { project_id?: string }
    if (name && d.project_id === projectId && eventBelongsToTimeline(event, name)) {
      requestRefresh(queryClient, { queryKey: ['project', projectId, 'agents', name, 'timeline'] })
    }
  })

  return useQuery<AgentTimelineResponse>({
    queryKey: ['project', projectId, 'agents', name, 'timeline'],
    queryFn: () =>
      getJson<AgentTimelineResponse>(`/api/v1/projects/${projectId}/agents/${name}/timeline`),
    enabled: isConfigured && !!projectId && !!name,
  })
}

// Global cache for agent output lines that persists across component mounts.
// Keyed by "<projectId>:<agentName>" — an agent name is only unique within
// its own project, so two projects' same-named agents must not share a slot.
const linesCache = new Map<string, AgentOutputLine[]>()

export function useAgentOutput(name: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()
  const nameRef = useRef(name)
  const isInitialMount = useRef(true)
  // M21 gap-timer + poll refs. The polling effect arms the timer and
  // publishes the current `poll` function into `pollRef.current`. The SSE
  // handler (registered at module/listener level, no closure over the
  // effect) reads `pollRef.current` and re-arms the gap timer so a
  // continuous stream of events keeps the timer from firing, while a
  // quiet stream lets the timer fire a single reconciliation poll.
  const gapTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const pollRef = useRef<(() => void) | null>(null)
  nameRef.current = name

  const cacheKey = `${projectId ?? 'null'}:${name ?? 'null'}`

  // Seed from REST on mount / agent change - using React Query for caching
  const { data: initialData, isLoading: isLoadingInitial } = useQuery<AgentOutputLine[]>({
    queryKey: ['project', projectId, 'agents', name, 'output', 'seed'],
    queryFn: () =>
      getJson<AgentOutputLine[]>(`/api/v1/projects/${projectId}/agents/${name}/output?limit=200`),
    enabled: isConfigured && !!projectId && !!name,
    staleTime: 1000 * 60 * 5, // 5 minutes
  })

  // Sync initial data to cache on first mount or agent change
  useEffect(() => {
    if (!name || !initialData) return

    // On initial mount or agent change, merge server data with cache
    // Server data takes precedence for deduplication
    if (isInitialMount.current) {
      const existingIds = new Set((linesCache.get(cacheKey) || []).map(l => l.id))
      const newFromServer = initialData.filter(l => !existingIds.has(l.id))

      if (newFromServer.length > 0 || !linesCache.has(cacheKey)) {
        const merged = [...(linesCache.get(cacheKey) || []), ...newFromServer]
        // Sort by timestamp to ensure correct order
        merged.sort((a, b) => hubDate(a.timestamp).getTime() - hubDate(b.timestamp).getTime())
        linesCache.set(cacheKey, merged)
        // Trigger re-render by invalidating the custom query key
        queryClient.invalidateQueries({ queryKey: ['project', projectId, 'agents', name, 'lines'] })
      }
      isInitialMount.current = false
    }
  }, [name, projectId, cacheKey, initialData, queryClient])

  // Reset isInitialMount when agent changes
  useEffect(() => {
    isInitialMount.current = true
  }, [name, projectId])

  // Get current lines from cache (using a dummy query to trigger re-renders)
  const { data: lines = [] } = useQuery<AgentOutputLine[]>({
    queryKey: ['project', projectId, 'agents', name, 'lines'],
    queryFn: () => linesCache.get(cacheKey) || [],
    enabled: !!projectId && !!name,
    staleTime: Infinity,
    initialData: () => linesCache.get(cacheKey) || [],
  })

  const isLoading = isLoadingInitial && lines.length === 0

  // Reconcile on SSE gap or reconnect (M21). Replaces the previous
  // unconditional `setInterval(poll, 2000)` with a one-shot gap timer
  // that's reset every time an SSE event arrives for this agent. If the
  // stream goes quiet for >30 s the timer fires a single reconciliation
  // poll; any subsequent SSE event resets it again. SSE reconnects also
  // fire a poll since events may have arrived while the stream was down.
  useEffect(() => {
    if (!isConfigured || !projectId || !name) return

    let disposed = false

    const armGapTimer = () => {
      if (disposed) return
      if (gapTimerRef.current) clearTimeout(gapTimerRef.current)
      gapTimerRef.current = setTimeout(() => {
        gapTimerRef.current = null
        pollRef.current?.()
      }, BACKSTOP_MS)
    }

    const poll = async () => {
      if (disposed) return
      try {
        const currentLines = linesCache.get(cacheKey) || []
        const lastTimestamp = currentLines[currentLines.length - 1]?.timestamp
        const since = lastTimestamp
          ? `&since=${encodeURIComponent(lastTimestamp)}`
          : ''
        const newLines = await getJson<AgentOutputLine[]>(
          `/api/v1/projects/${projectId}/agents/${name}/output?limit=50${since}`,
        )
        if (!disposed && newLines.length > 0) {
          const existingIds = new Set((linesCache.get(cacheKey) || []).map(l => l.id))
          const uniqueNew = newLines.filter(l => !existingIds.has(l.id))
          if (uniqueNew.length > 0) {
            const merged = [...(linesCache.get(cacheKey) || []), ...uniqueNew]
            merged.sort((a, b) => hubDate(a.timestamp).getTime() - hubDate(b.timestamp).getTime())
            linesCache.set(cacheKey, merged)
            queryClient.invalidateQueries({ queryKey: ['project', projectId, 'agents', name, 'lines'] })
          }
        }
      } catch {
        // SSE is the primary source. A failed read is retried one backstop later; a successful
        // one is not followed by another until the stream next speaks and goes quiet.
        armGapTimer()
      }
    }

    // Publish poll to the ref so the SSE handler (handleSSE.current) can
    // re-arm the gap timer around a fresh `poll()` invocation.
    pollRef.current = () => { void poll() }
    armGapTimer()

    // Initial poll on mount to seed from REST.
    void poll()

    // Reconnect handler: SSE just re-established after being down.
    // Poll once to catch up on any events the stream missed.
    const unsubscribe = onSseReconnect(poll)

    return () => {
      disposed = true
      if (gapTimerRef.current) {
        clearTimeout(gapTimerRef.current)
        gapTimerRef.current = null
      }
      pollRef.current = null
      unsubscribe()
    }
  }, [isConfigured, projectId, name, cacheKey, queryClient])

  // Append new lines from SSE and reset the gap timer on each event so the
  // poll only fires when the stream is actually quiet.
  const handleSSE = useRef<(e: SSEEvent) => void>(() => {})
  handleSSE.current = (event: SSEEvent) => {
    if (event.type !== 'agent_output') return
    const d = event.data as AgentOutputLine & { project_id?: string }
    if (d.agent !== nameRef.current || d.project_id !== projectId) return

    const agentKey = cacheKey
    const newLine: AgentOutputLine = {
      id: d.id,
      agent: d.agent,
      session_id: d.session_id,
      content: d.content,
      timestamp: d.timestamp,
      kind: d.kind,
      payload: d.payload,
      run_id: d.run_id,
      sequence: d.sequence,
    }

    // Reset the gap timer — a fresh event means the stream is alive.
    // pollRef is non-null while the polling useEffect is mounted.
    if (pollRef.current) {
      if (gapTimerRef.current) clearTimeout(gapTimerRef.current)
      gapTimerRef.current = setTimeout(() => {
        gapTimerRef.current = null
        pollRef.current?.()
      }, BACKSTOP_MS)
    }

    const current = linesCache.get(agentKey) || []
    if (current.some(l => l.id === newLine.id)) return
    linesCache.set(agentKey, [...current, newLine])
    queryClient.invalidateQueries({ queryKey: ['project', projectId, 'agents', d.agent, 'lines'] })
  }

  useSSE((event) => handleSSE.current(event))

  return { lines, isLoading }
}

export function useAgentSessions(agentName: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<{ sessions: AgentSession[] }>({
    queryKey: ['project', projectId, 'agent', agentName, 'sessions'],
    queryFn: () =>
      getJson<{ sessions: AgentSession[] }>(
        `/api/v1/projects/${projectId}/agent/sessions/${agentName}`,
      ),
    enabled: isConfigured && !!projectId && !!agentName,
  })
}

const NO_KNOWN_POSTURE: Record<string, string> = {}

/** What a composer's Permissions pill shows before the operator touches it: the agent's own
 *  default, else the posture its run gets at rest, else nothing (and the pill falls back to the
 *  catalog). The one reader for every composer, so no two can disagree about the same agent
 *  (F283, `the-permissions-pill-shows-the-posture-the-run-gets` D3). Shown, never sent: the
 *  Composer sends only the operator's own overrides. */
export function postureAtRest(agentRow: AgentSummary | undefined | null): Record<string, string> {
  const posture = agentRow?.default_permission_mode ?? agentRow?.permission_mode_at_rest
  return posture ? { [PERMISSION_MODE_CONTROL]: posture } : NO_KNOWN_POSTURE
}

