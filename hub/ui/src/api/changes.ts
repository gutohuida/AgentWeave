import { useEffect, useRef } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useSSE } from '@/hooks/useSSE'
import { getJson } from './client'
import { useConfigStore } from '@/store/configStore'

export type ChangesState = 'ok' | 'empty' | 'no_checkout' | 'unreadable'
export type ChangesScope = 'turn' | 'branch'

/** One changed file, as the Hub lists it: no diff body, which is fetched when the file is selected. */
export interface ChangedFile {
  path: string
  /** A added, M modified, D deleted, R renamed. */
  status: string
  added: number
  removed: number
  binary: boolean
  old_path?: string | null
}

/** `GET /conversations/{id}/changes`. */
export interface ConversationChanges {
  state: ChangesState
  /** Plain words for `no_checkout` / `unreadable`; never an error code. */
  message?: string | null
  agent: string
  branch?: string | null
  base?: string | null
  task?: { id: string; readable_id?: string | null; title?: string | null } | null
  turn: ChangedFile[]
  since_base: ChangedFile[]
  running: boolean
  working_now: string[]
}

/** `GET /conversations/{id}/changes/patch`. */
export interface ChangePatch {
  path: string
  patch: string
  binary: boolean
  truncated: boolean
  total_lines: number
}

/** While a turn runs, output lines of the conversation re-read its uncommitted files, at most this
 *  often; the turn's end is a run event, which refreshes the key once more. No timer. */
export const CHANGES_FOLLOW_MS = 3000

export function useConversationChanges(conversationId: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()
  const trailing = useRef<ReturnType<typeof setTimeout> | null>(null)
  const queryKey = ['project', projectId, 'changes', conversationId]
  const keyText = JSON.stringify(queryKey)

  useEffect(
    () => () => {
      if (trailing.current) clearTimeout(trailing.current)
      trailing.current = null
    },
    [keyText],
  )

  useSSE((event) => {
    if (event.type !== 'agent_output' || !conversationId || !projectId) return
    const d = (event.data ?? {}) as { project_id?: string; conversation_id?: string | null }
    if (d.project_id !== projectId || d.conversation_id !== conversationId) return
    // The first line of a quiet period starts one wait; one ask covers every line inside it.
    if (trailing.current) return
    trailing.current = setTimeout(() => {
      trailing.current = null
      void queryClient.invalidateQueries({ queryKey, exact: true })
    }, CHANGES_FOLLOW_MS)
  })

  return useQuery<ConversationChanges>({
    queryKey,
    queryFn: () =>
      getJson<ConversationChanges>(`/api/v1/projects/${projectId}/conversations/${conversationId}/changes`),
    enabled: isConfigured && !!projectId && !!conversationId,
  })
}

export function useChangePatch(conversationId: string | null, path: string | null, scope: ChangesScope) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<ChangePatch>({
    queryKey: ['project', projectId, 'changes', conversationId, 'patch', scope, path],
    queryFn: () =>
      getJson<ChangePatch>(
        `/api/v1/projects/${projectId}/conversations/${conversationId}/changes/patch?path=${encodeURIComponent(
          path as string,
        )}&scope=${scope}`,
      ),
    enabled: isConfigured && !!projectId && !!conversationId && !!path,
  })
}
