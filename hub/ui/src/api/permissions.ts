import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { getJson, postJson } from './client'
import { useConfigStore } from '@/store/configStore'
import { backstopAfterFailure } from '@/lib/backstopPoll'
import { requestRefresh, useSSE } from '@/hooks/useSSE'

export interface PermissionRequest {
  id: string
  agent: string
  run_id: string | null
  /** F928: the conversation whose run asked, so the card sits in that one. Null for a request
   *  raised outside a conversation, and absent from a Hub older than the field (both mean: show it
   *  wherever the agent is open). */
  conversation_id?: string | null
  tool_name: string
  tool_use_id: string
  tool_input: Record<string, unknown>
  /** What "Workspace only" would decide for this call, as advice; null when none was worked out,
   *  and absent from a Hub older than the field (both mean: say nothing). */
  workspace_verdict?: { allow: boolean; reason: string } | null
  /** F679: the subagent whose call this is, resolved from the run's stream; null for the agent's
   *  own call, and absent from a Hub older than the field. */
  subagent?: { parent_call_id: string; description: string | null; type: string | null } | null
  status: 'pending' | 'allowed' | 'denied' | 'expired'
  /** The operator has seen this expired request and cleared it from view. */
  dismissed: boolean
  created_at: string
  decided_at: string | null
  decided_by: string | null
}

/** Permission requests waiting on the operator, and the ones that stopped waiting.
 *
 * A run blocks while one of these is pending and gives up after its own timeout, so this
 * refetches on a short interval as well as on SSE: arriving late is the same as not arriving,
 * and a dropped event would leave an agent waiting for a card that never appeared.
 *
 * Expired ones are fetched too. A card that silently disappeared would be indistinguishable
 * from a bug, and would withhold the thing the operator most needs to know: the agent gave up
 * and proceeded without them.
 */
export function usePendingPermissionRequests() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()

  useSSE((event) => {
    const d = (event.data ?? {}) as { project_id?: string }
    if (
      (event.type === 'permission_requested' || event.type === 'permission_decided') &&
      d.project_id === projectId
    ) {
      requestRefresh(queryClient, { queryKey: ['project', projectId, 'permission-requests'] })
    }
  })

  return useQuery<PermissionRequest[]>({
    queryKey: ['project', projectId, 'permission-requests'],
    queryFn: () =>
      getJson<PermissionRequest[]>(
        `/api/v1/projects/${projectId}/permission-requests?include_expired=true`
      ),
    enabled: isConfigured && !!projectId,
    refetchInterval: backstopAfterFailure,
  })
}

export function useDecidePermissionRequest() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ id, allow }: { id: string; allow: boolean }) =>
      postJson(`/api/v1/projects/${projectId}/permission-requests/${id}/decide`, { allow }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'permission-requests'] })
    },
  })
}

/** Clear an expired request the operator has finished looking at.
 *
 * Expired cards accumulate deliberately — a run of missed decisions is worth seeing — but a pile
 * that cannot be cleared stops carrying information. This is the acknowledgement, not a decision:
 * the request keeps whatever terminal status it reached.
 */
export function useDismissPermissionRequest() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ id }: { id: string }) =>
      postJson(`/api/v1/projects/${projectId}/permission-requests/${id}/dismiss`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'permission-requests'] })
    },
  })
}

/**
 * The newest 100 permission requests, answered ones included (`pending_only=false`) — F231.
 *
 * `decide_permission_request` keeps every row on purpose, and the only query the app issued
 * returned pending and expired ones, so an approval reached no screen: an operator who allowed a
 * command yesterday had no way to see what they had allowed. Fetched only when asked for.
 */
export function usePermissionDecisions(enabled: boolean) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<PermissionRequest[]>({
    queryKey: ['project', projectId, 'permission-requests', 'decided'],
    queryFn: () =>
      getJson<PermissionRequest[]>(
        `/api/v1/projects/${projectId}/permission-requests?pending_only=false`,
      ),
    enabled: isConfigured && !!projectId && enabled,
  })
}
