import * as React from 'react'
import { useQueries, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { getJson } from './client'
import { onSseReconnect, refreshClock, requestRefresh, useSSE, type SSEEvent } from '@/hooks/useSSE'
import { useConfigStore } from '@/store/configStore'
import type { BuildRead } from '@/components/builds/buildViewModel'

/** The key sits under `['project', pid, 'builds']`, which the event stream already invalidates on
 *  every task and run event and on a build starting or stopping. */
export const buildReadKey = (projectId: string | null | undefined, buildId: string) =>
  ['project', projectId, 'builds', 'read', buildId] as const

function readUrl(projectId: string | null | undefined, buildId: string): string {
  return `/api/v1/projects/${projectId}/project/builds/${encodeURIComponent(buildId)}/tasks`
}

/** The builds a build view has open, by project and build id, counted per mounted view. A read of
 *  one of them is the page the operator is looking at, whichever consumer's request it is. */
const openInBuildView = new Map<string, number>()
const openKey = (projectId: string | null | undefined, buildId: string) => `${projectId}/${buildId}`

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
async function readBuild(
  queryClient: QueryClient,
  projectId: string | null | undefined,
  buildId: string,
  forView: boolean,
): Promise<BuildRead> {
  const asOf = refreshClock(queryClient)
  // The two consumers share one cached read, and a refetch runs whichever one's function the query
  // last held: the build view's open build is read at high priority either way, and the Running
  // list's other reads go behind the page's own (`running-list-reads-go-behind-the-page`).
  const first = forView || openInBuildView.has(openKey(projectId, buildId))
  const read = await getJson<BuildRead>(readUrl(projectId, buildId), first ? { first: true } : { background: true })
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
  const key = buildId ? openKey(projectId, buildId) : null
  // The view's own requests are high priority anyway; this lifts the Running list's refetch of it.
  React.useEffect(() => {
    if (!key) return
    openInBuildView.set(key, (openInBuildView.get(key) ?? 0) + 1)
    return () => {
      const left = (openInBuildView.get(key) ?? 1) - 1
      if (left > 0) openInBuildView.set(key, left)
      else openInBuildView.delete(key)
    }
  }, [key])
  return useQuery({
    queryKey: buildReadKey(projectId, buildId ?? ''),
    queryFn: () => readBuild(queryClient, projectId, buildId ?? '', true),
    enabled: isConfigured && !!projectId && !!buildId,
    // No timer: every task, run and check event refreshes this key, and a reconnect refreshes all.
    // The last answer stays on screen while the next one is read: nothing jumps.
    placeholderData: (previous) => previous,
  })
}

/** The ids an event names: a build (`build_id`, or `id` on a build event) and a task (`task_id`, or
 *  `id` on a task event). */
function namedBy(event: SSEEvent): { buildId?: string; taskId?: string } {
  const data = (event.data ?? {}) as { id?: unknown; build_id?: unknown; task_id?: unknown }
  const str = (v: unknown) => (typeof v === 'string' && v ? v : undefined)
  const id = str(data.id)
  return {
    buildId: str(data.build_id) ?? (event.type.startsWith('build_') ? id : undefined),
    taskId: str(data.task_id) ?? (event.type.startsWith('task_') ? id : undefined),
  }
}

/** The reads of several builds, by build id, for the compact summaries. A running build follows
 *  every event the stream refreshes builds on; a finished one is read when it first appears and
 *  again only when it finishes, starts again, or an event names it or a task its last read listed
 *  (`only-running-builds-are-re-read`, `a-finished-build-is-read-once`). Otherwise its observer here
 *  is switched off, so the stream's refresh skips it unless a build view has it open, which keeps
 *  following every event of its build. Measured 2026-11-30: re-reading 30 builds per event cost the
 *  Hub about 2.5 s. */
export function useBuildReads(builds: Array<{ id: string; running: boolean }>): Record<string, BuildRead | undefined> {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const queryClient = useQueryClient()
  // When each finished build was last asked for again; it is read while its answer is older.
  const [asked, setAsked] = React.useState<Record<string, number>>({})
  const ask = React.useCallback(
    (ids: string[]) => {
      if (ids.length === 0) return
      const at = Date.now()
      setAsked((was) => ({ ...was, ...Object.fromEntries(ids.map((id) => [id, at])) }))
      for (const id of ids) {
        // Read once asked, even where nothing else marked the answer stale.
        requestRefresh(queryClient, { queryKey: buildReadKey(projectId, id), exact: true })
      }
    },
    [queryClient, projectId],
  )
  // A build the list moved from running to finished is read once more, for its final summary.
  const wasRunning = React.useRef<Record<string, boolean>>({})
  React.useEffect(() => {
    const finished = builds.filter((b) => !b.running && wasRunning.current[b.id]).map((b) => b.id)
    wasRunning.current = Object.fromEntries(builds.map((b) => [b.id, b.running]))
    ask(finished)
  }, [builds, ask])
  const buildsRef = React.useRef(builds)
  buildsRef.current = builds
  // Events missed while the stream was down may have named any of them.
  React.useEffect(
    () => onSseReconnect(() => ask(buildsRef.current.filter((b) => !b.running).map((b) => b.id))),
    [ask],
  )
  useSSE((event) => {
    const { buildId, taskId } = namedBy(event)
    if (!buildId && !taskId) return
    const named = buildsRef.current
      .filter((b) => !b.running)
      .filter((b) => {
        if (b.id === buildId) return true
        const last = queryClient.getQueryData<BuildRead>(buildReadKey(projectId, b.id))
        return !!taskId && !!last?.tasks?.some((t) => t.id === taskId)
      })
      .map((b) => b.id)
    ask(named)
  })
  const results = useQueries({
    queries: builds.map((build) => {
      const key = buildReadKey(projectId, build.id)
      const state = queryClient.getQueryState<BuildRead>(key)
      const last = state?.data
      const wanted =
        build.running ||
        !last ||
        // Its last read was sent while it still ran: the list's finished state is newer.
        last.build?.state === 'running' ||
        (asked[build.id] ?? 0) > (state?.dataUpdatedAt ?? 0)
      return {
        queryKey: key,
        queryFn: () => readBuild(queryClient, projectId, build.id, false),
        enabled: isConfigured && !!projectId && wanted,
      }
    }),
  })
  const byId: Record<string, BuildRead | undefined> = {}
  builds.forEach((build, i) => {
    byId[build.id] = results[i]?.data ?? undefined
  })
  return byId
}
