import { useOpenStalls } from '@/api/stalls'
import { Icon } from '@/components/common/Icon'
import { STALLED, stallNotice, stallsByTask } from '@/lib/stalls'
import { StallRemedies } from './StallRemedies'
import '@/styles/stalls.css'

/** The open stall on one task, its reason and remedies, as the build page draws it: shown where the
 *  task opens, so a stall's row on the Needs you page lands on what it is about
 *  (`every-overview-control-lands-where-you-can-act-on-it`, FR-4). Nothing while none is open. */
export function TaskStallNotice({ taskId, taskRef }: { taskId: string; taskRef?: string | null }) {
  const { data: stalls = [], error } = useOpenStalls()
  const stall = stallsByTask(stalls).get(taskId)
  if (error) {
    // A failed read is not "no stall": say so, as the build page does.
    return (
      <p className="aw-stall-notice-text" role="alert" data-testid={`task-stall-unread-${taskId}`}>
        <Icon name="alert_triangle" size={14} />
        <span>Couldn’t read the stalls from the Hub, so a stall on this task may not show here.</span>
      </p>
    )
  }
  if (!stall) return null
  return (
    <section className="aw-stall-notice" aria-label={`Stalled: ${taskRef || 'this task'}`} data-testid={`task-stall-${stall.id}`}>
      <p className="aw-stall-notice-text">
        <Icon name={STALLED.icon} size={14} />
        <span>{stallNotice(stall.reason, taskRef)}</span>
      </p>
      <StallRemedies stall={stall} taskRef={taskRef} />
    </section>
  )
}
