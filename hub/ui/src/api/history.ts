import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { getJson, putJson } from './client'
import { useConfigStore } from '@/store/configStore'

/**
 * A project's history retention (history-stays-bounded): per kind of history, a window in days and
 * what happens to rows that leave it, with the figures the last maintenance pass measured. A
 * window that shrinks is saved only with `confirm_removal`, after its preview has been shown.
 */

export type HistoryKindName = 'traces' | 'test_results' | 'agent_output' | 'event_log'
export type HistoryAction = 'delete' | 'archive'
export type ArchiveState = 'active' | 'stopped' | 'unused'

export interface HistoryKind {
  kind: HistoryKindName
  window_days: number
  window_days_default: number
  window_days_chosen: boolean
  action: HistoryAction
  action_default: HistoryAction
  action_chosen: boolean
  /** As of the last pass; null until a pass has measured this kind. */
  rows: number | null
  approx_mb: number | null
  oldest_at: string | null
  measured_at: string | null
  archive_state: ArchiveState
  archive_stopped_reason: string | null
}

export interface HistoryArchive {
  path: string | null
  folder: string | null
  folder_default: boolean
  exists: boolean
  size_mb: number | null
  previous_path: string | null
}

export interface HistorySettings {
  kinds: HistoryKind[]
  archive: HistoryArchive
}

/** What a pass at `window_days` would remove of `kind` now, exactly, and what happens to it. */
export interface HistoryPreview {
  kind: HistoryKindName
  window_days: number
  rows: number
  approx_mb: number
  action: HistoryAction
}

export interface HistoryPolicyInput {
  /** Null returns the kind to its default window. */
  window_days?: number | null
  /** Null returns the kind to its default action. */
  action?: HistoryAction | null
  /** Required when the window shrinks; without it the Hub answers 409 `removal_unconfirmed`. */
  confirm_removal?: boolean
}

function settingsKey(projectId: string | null) {
  return ['project', projectId, 'history', 'settings']
}

export function useHistorySettings() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<HistorySettings>({
    queryKey: settingsKey(projectId),
    queryFn: () => getJson<HistorySettings>(`/api/v1/projects/${projectId}/history/settings`),
    enabled: isConfigured && !!projectId,
  })
}

export function fetchHistoryPreview(
  projectId: string,
  kind: HistoryKindName,
  windowDays: number,
  action?: HistoryAction,
): Promise<HistoryPreview> {
  const search = new URLSearchParams({ kind, window_days: String(windowDays) })
  if (action) search.set('action', action)
  return getJson<HistoryPreview>(`/api/v1/projects/${projectId}/history/preview?${search.toString()}`)
}

export function useUpdateHistoryPolicy() {
  const projectId = useConfigStore((state) => state.selectedProjectId)
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ kind, input }: { kind: HistoryKindName; input: HistoryPolicyInput }) =>
      putJson<HistoryKind>(`/api/v1/projects/${projectId}/history/settings/${kind}`, input),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: settingsKey(projectId) })
      // The traces window is the same setting the trace screen shows.
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'traces', 'settings'] })
    },
  })
}

export interface ArchiveFolderResult {
  archive: HistoryArchive
  /** Names the previous archive's path when the folder changed. */
  warning: string | null
}

export function useChooseArchiveFolder() {
  const projectId = useConfigStore((state) => state.selectedProjectId)
  const queryClient = useQueryClient()
  return useMutation({
    /** A null folder returns to the default archive beside the Hub's data. */
    mutationFn: (folder: string | null) =>
      putJson<ArchiveFolderResult>(`/api/v1/projects/${projectId}/history/archive`, { folder }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: settingsKey(projectId) }),
  })
}
