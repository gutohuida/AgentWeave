import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { getJson, fetchWithAuth } from './client'
import { useConfigStore } from '@/store/configStore'
import { requestRefresh, useSSE } from '@/hooks/useSSE'
import { coalescedReads, coalescedReadsByGroup } from '@/lib/coalescedReads'

export interface QueueStatus {
  agent: string
  waiting_count: number
  running: boolean
  waiting_reason: string | null
}

export interface QueueEntry {
  id: string
  agent: string
  origin_type: string
  content: string
  state: string
  conversation_id: string | null
}

/** Undelivered entries for one agent, so a conversation can tell whether the work waiting is
 *  addressed to *it*. `useQueueStatus` answers only "how many for this agent", which would put a
 *  Continue control on every conversation the agent has. */
export function useQueuedEntries(agent: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()

  useSSE((event) => {
    const d = (event.data ?? {}) as { agent?: string; project_id?: string }
    if (d.project_id !== projectId || !agent || d.agent !== agent) return
    if (event.type.startsWith('queue_entry') || event.type.startsWith('run_')) {
      requestRefresh(queryClient, { queryKey: ['project', projectId, 'queue', agent, 'entries'] })
    }
  })

  return useQuery<QueueEntry[]>({
    queryKey: ['project', projectId, 'queue', agent, 'entries'],
    queryFn: () =>
      getJson<QueueEntry[]>(`/api/v1/projects/${projectId}/queue/${agent}?state=queued`),
    enabled: isConfigured && !!projectId && !!agent,
  })
}

/** Backs task 8.6 (waiting-entry count + the reason an agent isn't running) —
 * both fields already computed server-side by the Phase 6 queue endpoint, so
 * this is a thin read hook, not new logic. */
export function useQueueStatus(agent: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()

  useSSE((event) => {
    const d = (event.data ?? {}) as { agent?: string; project_id?: string }
    if (d.project_id !== projectId || !agent || d.agent !== agent) return
    if (
      event.type === 'run_started' || event.type === 'run_completed'
      || event.type === 'run_failed' || event.type === 'run_stopped'
      || event.type === 'run_interrupted'
      || event.type === 'queue_entry_queued' || event.type === 'queue_entry_delivered'
      || event.type === 'queue_entry_withdrawn' || event.type === 'queue_chain_suspended'
      || event.type === 'queue_entry_released'
    ) {
      requestRefresh(queryClient, { queryKey: ['project', projectId, 'queue', agent, 'status'] })
    }
  })

  return useQuery<QueueStatus>({
    queryKey: ['project', projectId, 'queue', agent, 'status'],
    queryFn: () => readQueueStatus(projectId as string, agent as string),
    enabled: isConfigured && !!projectId && !!agent,
  })
}

/** Every listed agent's queue status at once, under the same keys `useQueueStatus` uses, so the two
 *  share one cache entry per agent. This hook does not subscribe to the stream itself: it is read
 *  beside the Overview's agent cards, each of which mounts `useQueueStatus` and invalidates its key. */
export function useQueueStatuses(agents: string[]): QueueStatus[] {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQueries({
    queries: agents.map((agent) => ({
      queryKey: ['project', projectId, 'queue', agent, 'status'],
      queryFn: () => readQueueStatus(projectId as string, agent),
      enabled: isConfigured && !!projectId,
    })),
    combine: (results) => results.flatMap((result) => (result.data ? [result.data] : [])),
  })
}

/** The Overview reads every agent's status at once: those reads travel as one request
 *  (`coalescedReads`), and a status read on its own is the per-agent route as before. */
const readQueueStatus = coalescedReadsByGroup<QueueStatus>((projectId) =>
  coalescedReads(
    (agent) => getJson<QueueStatus>(`/api/v1/projects/${projectId}/queue/${agent}/status`),
    async (agents) => {
      const query = agents.map((agent) => `agent=${encodeURIComponent(agent)}`).join('&')
      const body = await getJson<{ statuses: Record<string, QueueStatus>; missing: string[] }>(
        `/api/v1/projects/${projectId}/queue-status?${query}`,
      )
      return { found: body.statuses, missing: body.missing }
    },
    (agent) =>
      `${agent} is not a profile in this project: nothing here is recorded under that name. Correct the name, or create the profile in the Hub UI.`,
  ),
)

/** Withdraws an undelivered queue entry (spec: "Undelivered entries can be
 * withdrawn"). The Phase 6 endpoint already enforces "not yet delivered". */
export async function withdrawQueueEntry(projectId: string, entryId: string): Promise<void> {
  await fetchWithAuth(`/api/v1/projects/${projectId}/queue/entries/${entryId}`, {
    method: 'DELETE',
  })
}

/** Continues a chain the hop budget is holding: re-bases the entry to depth 0 and delivers it
 *  on the next turn. Refused with a stated reason if the budget is not what is holding it — the
 *  entry would still be waiting afterwards, and saying "continued" would name the wrong thing. */
export async function releaseQueueEntry(projectId: string, entryId: string): Promise<void> {
  await fetchWithAuth(`/api/v1/projects/${projectId}/queue/entries/${entryId}/release`, {
    method: 'POST',
  })
}
