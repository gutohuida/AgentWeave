import type { StoryEvent } from '@/api/tasks'
import { Icon } from '@/components/common/Icon'
import { baseFromRemoteDetail, baseFromRemoteHead, type BaseFromRemote } from '@/lib/baseFromRemote'

/**
 * The drawer's line, above every view, saying this task's checkout started from the remote's main
 * rather than the local one. Read from the story the drawer already holds (`GET /tasks/{id}/story`):
 * the newest such event, which is the route's last, since it returns oldest first. Nothing at all for
 * a task whose checkout started from the shared main -- the ordinary case says nothing.
 */
export function TaskBaseNote({ events }: { events: StoryEvent[] | undefined }) {
  const notes = (events ?? []).filter((event): event is BaseFromRemote => event.kind === 'base_from_remote')
  const newest = notes[notes.length - 1]
  if (!newest) return null
  return (
    <div className="space-y-1" role="note" data-testid="task-base-from-remote">
      <p className="text-[11px] flex items-start gap-1.5 font-semibold" style={{ color: 'var(--amber)' }}>
        <Icon name="call_split" size={12} className="mt-px shrink-0" aria-hidden="true" />
        {baseFromRemoteHead(newest)}
      </p>
      <p className="text-[11px] pl-[18px]" style={{ color: 'var(--text-2)' }}>
        {baseFromRemoteDetail(newest)}
      </p>
    </div>
  )
}
