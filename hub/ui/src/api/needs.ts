import { useQueryClient } from '@tanstack/react-query'
import { ApiError, postJson, readableApiError } from './client'
import type { OverviewNeed } from './overview'
import type { TaskIntegration } from './tasks'

/** Acting on what waits on the operator, from the Needs you page
 *  (`every-overview-control-lands-where-you-can-act-on-it`). Each kind is closed through its own
 *  route, the one the screen that owns it already uses, so a Dismiss here is the same act as there.
 *  Every call resolves to the refusal in words, or null; none throws, so Dismiss all can run each
 *  close independently and count what closed. */

const base = (projectId: string) => `/api/v1/projects/${projectId}`

/** The thing a need is about, from the id the Hub gave it (`<kind>-<subject>`, `overview.py`). */
function subjectOf(need: OverviewNeed): string {
  const prefix = `${need.kind}-`
  return need.id.startsWith(prefix) ? need.id.slice(prefix.length) : need.id
}

/** The request each dismissable kind is closed with (FR-2). */
async function close(projectId: string, need: OverviewNeed): Promise<void> {
  const p = base(projectId)
  switch (need.kind) {
    case 'question':
      // Declined, and its asker learns it on its next poll.
      await postJson(`${p}/questions/${need.target.id ?? subjectOf(need)}/decline`)
      return
    case 'permission': {
      const id = need.target.id ?? subjectOf(need)
      try {
        await postJson(`${p}/permission-requests/${id}/decide`, { allow: false })
      } catch (refused) {
        // One that expired since the read is dismissed instead; anything else keeps the refusal.
        if (!(refused instanceof ApiError) || refused.status !== 409) throw refused
        try {
          await postJson(`${p}/permission-requests/${id}/dismiss`)
        } catch {
          throw refused
        }
      }
      return
    }
    case 'stall':
      await postJson(`${p}/stalls/${subjectOf(need)}/end`, { outcome: 'resolved', detail: '' })
      return
    case 'main_moved':
      await postJson(`${p}/main-notices/${need.target.id ?? subjectOf(need)}/seen`, {})
      return
    case 'offer': {
      // `offer-<roadmap>#<slice>`; the roadmap also rides on the target's path.
      const subject = subjectOf(need)
      const hash = subject.lastIndexOf('#')
      await postJson(`${p}/project/documents/next-slice/decline`, {
        path: need.target.path ?? subject.slice(0, hash),
        slice: hash >= 0 ? subject.slice(hash + 1) : null,
      })
      return
    }
    case 'reopening':
      await postJson(`${p}/project/builds/${need.target.id ?? subjectOf(need)}/reopening-warning/dismiss`, {})
      return
    default:
      throw new Error('not dismissable')
  }
}

/** Only what the Hub marks dismissable; a need without the flag (an older Hub) is not (FR-7). */
export function isDismissable(need: Pick<OverviewNeed, 'dismissable'>): boolean {
  return need.dismissable === true
}

/** Close one need: null when the Hub took it, else the refusal in words. */
export async function dismissNeed(projectId: string, need: OverviewNeed): Promise<string | null> {
  if (!isDismissable(need)) return 'This cannot be dismissed; it closes when the work is done.'
  try {
    await close(projectId, need)
    return null
  } catch (error) {
    return readableApiError(error, 'The Hub could not close this.')
  }
}

/** Mark a main notice seen, where it stands (FR-3). */
export async function markNoticeSeen(projectId: string, need: OverviewNeed): Promise<string | null> {
  try {
    await postJson(`${base(projectId)}/main-notices/${need.target.id ?? subjectOf(need)}/seen`, {})
    return null
  } catch (error) {
    return readableApiError(error, 'The notice could not be marked seen.')
  }
}

/** Try an unlanded approval's landing again (FR-3). A retry that did not land answers with the
 *  latest attempt's reason, so the row can keep saying why. */
export async function retryLanding(projectId: string, need: OverviewNeed): Promise<string | null> {
  const taskId = need.target.id ?? subjectOf(need)
  try {
    const view = await postJson<{ integrations?: TaskIntegration[] }>(`${base(projectId)}/tasks/${taskId}/integrations/retry`)
    const latest = view.integrations?.[view.integrations.length - 1]
    if (latest && latest.outcome !== 'merged') return latest.reason || 'It did not land again.'
    return null
  } catch (error) {
    return readableApiError(error, 'The landing could not be tried again.')
  }
}

/** Re-read the Overview (every day-start key) after an act, so a row leaves only when the Hub
 *  stops listing it. */
export function useRefreshNeeds(projectId: string | null) {
  const client = useQueryClient()
  return () => client.invalidateQueries({ queryKey: ['project', projectId, 'overview'] })
}
