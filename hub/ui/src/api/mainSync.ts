import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { getJson, postJson } from './client'
import { useConfigStore } from '@/store/configStore'

export type MainSyncState =
  | 'equal'
  | 'syncing'
  | 'behind'
  | 'ahead'
  | 'split'
  | 'unreachable'
  | 'credentials'
  | 'protected'
  | 'rejected'
  | 'dirty'

/** The project's local main against the remote's (`hub/hub/main_sync.py` `MainSyncState.view`):
 *  the one state every surface reads (`local-and-github-main-stay-in-sync`, D8). */
export interface MainSync {
  branch: string
  remote: string | null
  local: string | null
  remote_tip: string | null
  /** Commits the local main holds that the remote's lacks. */
  local_only: number
  /** Commits the remote's main holds that the local lacks. */
  remote_only: number
  state: MainSyncState
  reason: string | null
  conflicting_files: string[]
  last_synced_at: string | null
}

export const mainSyncKey = (projectId: string | null) => ['project', projectId, 'mainSync']

/** The sync's state; `null` where the project has no remote or the setting is off. The `main_sync`
 *  SSE event replaces this copy. */
export function useMainSync() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<MainSync | null>({
    queryKey: mainSyncKey(projectId),
    queryFn: async () =>
      (await getJson<{ sync: MainSync | null }>(`/api/v1/projects/${projectId}/main/sync`, { background: true }))
        .sync,
    enabled: isConfigured && !!projectId,
  })
}

/** Sync now: run one sync and answer its state. */
export function useSyncMainNow() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: async () =>
      (await postJson<{ sync: MainSync | null }>(`/api/v1/projects/${projectId}/main/sync`, {})).sync,
    onSuccess: (sync) => queryClient.setQueryData(mainSyncKey(projectId), sync),
  })
}
