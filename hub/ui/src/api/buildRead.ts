import { useQueries, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { getJson } from './client'
import { refreshClock, requestRefresh } from '@/hooks/useSSE'
import { useConfigStore } from '@/store/configStore'
import type { BuildRead } from '@/components/builds/buildViewModel'

/** The key sits under `['project', pid, 'builds']`, which the event stream already invalidates on
 *  every task and run event and on a build starting or stopping. */
export const buildReadKey = (projectId: string | null | undefined, buildId: string) =>
  ['project', projectId, 'builds', 'read', buildId] as const

function readUrl(projectId: string | null | undefined, buildId: string): string {
  return `/api/v1/projects/${projectId}/project/builds/${encodeURIComponent(buildId)}/tasks`
}

/** Each task's stage and check state, as one comparable line. */
function stagesOf(read: BuildRead | undefined): Map<string, string> {
  return new Map((read?.tasks ?? []).map((task) => [task.id, JSON.stringify([task.stage ?? null, task.check_state ?? null])]))
}

/** Read one build; where the answer moves a task's stage or check state past the one cached, the
 *  task list is refetched too. The board and the map read that list, and a move announces nothing
 *  when it is the read's own poll that found it (Landing checks -> Landing, drive run 132112), so
 *  without this the build view showed Landing while the other two still said Landing checks
 *  (`same-stage-everywhere`). The ask is gathered and dated when this read was sent, so a task list
 *  read sent beside it (one run end asks for both) answers it: asked at once, it read the list a
 *  second time 0.3 s after the first (drive run 021536). */
async function readBuild(queryClient: QueryClient, projectId: string | null | undefined, buildId: string): Promise<BuildRead> {
  const asOf = refreshClock(queryClient)
  const read = await getJson<BuildRead>(readUrl(projectId, buildId), { first: true })
  const before = queryClient.getQueryData<BuildRead>(buildReadKey(projectId, buildId))
  if (before) {
    const was = stagesOf(before)
    if ([...stagesOf(read)].some(([id, now]) => was.has(id) && was.get(id) !== now)) {
      requestRefresh(queryClient, { queryKey: ['project', projectId, 'tasks'] }, { asOf })
    }
  }
  return read
}

/** One build's read (`GET /project/builds/{id}/tasks`): the build view and both summaries draw
 *  from it, so their figures come from the same answer. */
export function useBuildRead(buildId: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()
  return useQuery({
    queryKey: buildReadKey(projectId, buildId ?? ''),
    queryFn: () => readBuild(queryClient, projectId, buildId ?? ''),
    enabled: isConfigured && !!projectId && !!buildId,
    // No timer: every task, run and check event refreshes this key, and a reconnect refreshes all.
    // The last answer stays on screen while the next one is read: nothing jumps.
    placeholderData: (previous) => previous,
  })
}

/** The reads of several builds, by build id, for the compact summaries; the stream refreshes them. */
export function useBuildReads(builds: Array<{ id: string; running: boolean }>): Record<string, BuildRead | undefined> {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()
  const results = useQueries({
    queries: builds.map((build) => ({
      queryKey: buildReadKey(projectId, build.id),
      queryFn: () => readBuild(queryClient, projectId, build.id),
      enabled: isConfigured && !!projectId,
    })),
  })
  const byId: Record<string, BuildRead | undefined> = {}
  builds.forEach((build, i) => {
    byId[build.id] = results[i]?.data ?? undefined
  })
  return byId
}
