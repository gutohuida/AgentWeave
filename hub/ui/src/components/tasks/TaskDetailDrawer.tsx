import { useEffect, useMemo, useRef, useState } from 'react'
import { ProfileNameLink } from '@/components/profiles/ProfileNameLink'
import { formatDistanceToNow } from 'date-fns'
import { Icon } from '@/components/common/Icon'
import { PriorityBadge, StatusBadge } from '@/components/common/Badge'
import { readableApiError } from '@/api/client'
import {
  ApprovalReportEntry,
  DIVERGENCE_POLICY_LABELS,
  DivergencePolicy,
  Task,
  useAddTaskDependency,
  useAllowedTransitions,
  useTaskMoves,
  useDeleteTask,
  useLandTask,
  useRemoveTaskDependency,
  useRenameTask,
  useSetDivergenceHandling,
  useTaskIntegrationPreview,
  useTaskStory,
  useTaskChecks,
  useRerunTaskChecks,
  useTasks,
  useReassignTask,
  useUpdateTask,
} from '@/api/tasks'
import { useAgents } from '@/api/agents'
import { useSpecCoverageMany, useSpecDocuments } from '@/api/spec'
import { TaskTransitionHistory } from '@/components/tasks/TaskTransitionHistory'
import { FAULT_SIDE_OPTIONS } from '@/lib/faultSides'
import { LandingRemedies, LandWait } from '@/components/tasks/LandingRefusal'
import { TaskLanding } from '@/components/tasks/TaskLanding'
import { PullRequestLine } from '@/components/spec/PullRequestLine'
import { gateBodyOf, overrideOffered, type GateBody } from '@/components/tasks/gateRefusal'
import { TaskIntegrationNote } from '@/components/tasks/TaskIntegrationNote'
import { TaskBaseNote } from '@/components/tasks/TaskBaseNote'
import { TaskStallNotice } from '@/components/stalls/TaskStallNotice'
import { TaskStory } from '@/components/tasks/TaskStory'
import { TaskWorkView } from '@/components/tasks/TaskViews'
import { EvidenceLink } from '@/components/evidence/EvidenceLink'
import { RowMenu } from '@/components/layout/RowMenu'
import { CloseForm } from './LooseTaskActions'
import { buildDestination, buildHref, goTo } from '@/lib/navigation'
import { useConfigStore } from '@/store/configStore'
import { useDialogFocus } from '@/hooks/useDialogFocus'
import { hubDate } from '@/lib/hubTime'
import { builderAndReviewer } from '@/lib/taskStage'
import { TaskStageWord } from '@/components/tasks/TaskStageWord'

/**
 * What approving this task is about to write, said beside the control that does it (F9).
 *
 * An inline note, deliberately not a dialog: approval is the correct, designed behaviour and a
 * confirmation step would teach the operator to dismiss it. What was missing is only the sentence —
 * approving merges the accepted evidence's commit into the project's main branch (`merge --no-ff`,
 * `task_integration`), and the working tree on disk changes. That is the single most consequential act in the product and it
 * used to happen unannounced.
 *
 * Rendered only where approval is actually reachable from here, so a pending card carries no
 * warning about a merge that is several transitions away.
 */
/** A control that cannot act looks it: dimmed and not-allowed, never only inert. */
const DISABLED_LOOK = { opacity: 0.45, cursor: 'not-allowed' } as const

function ApprovalWritesNote({ taskId, canApprove }: { taskId: string; canApprove: boolean }) {
  const { data } = useTaskIntegrationPreview(taskId, canApprove)
  if (!canApprove || !data) return null

  // The skipped case is not a warning — nothing will be written — but it is still the answer to
  // "where did my approved work go", and saying it *before* approval is cheaper than saying it
  // after. Neutral weight, since no repository changes.
  // F156: the route cannot know the merge will succeed, only that approval will try it — the gate
  // checks for conflicts at approval and refuses there. So the field is `will_attempt_merge`, and
  // the Hub's own sentence saying exactly that is shown beside it.
  if (!data.will_attempt_merge) {
    return (
      <p
        data-testid={`task-approval-writes-${taskId}`}
        className="text-[11px] mt-2 px-2 py-1.5 rounded"
        style={{
          color: 'var(--text-2)',
          background: 'var(--surface-3)',
          border: '1px solid var(--border)',
        }}
      >
        <Icon name="info" size={12} /> Approving will not merge anything: {data.reason}.
      </p>
    )
  }

  // F141: the preview asks the gate's own conflict question, so a refusal it predicts is said here,
  // before Approve is pressed, in the refusal's tone, naming each path.
  if (data.conflicts?.length) {
    return (
      <p
        data-testid={`task-approval-writes-${taskId}`}
        className="text-[11px] mt-2 px-2 py-1.5 rounded"
        style={{
          color: 'var(--red)',
          background: 'color-mix(in srgb, var(--red) 10%, transparent)',
          border: '1px solid color-mix(in srgb, var(--red) 25%, transparent)',
        }}
      >
        <Icon name="alert_triangle" size={12} /> The Hub: {data.reason}.{' '}
        {data.conflicts.map((conflict) => (
          <span key={conflict.commit_sha}>
            {conflict.paths.map((path) => (
              <code key={path} className="text-[11px] mr-1">
                {path}
              </code>
            ))}
          </span>
        ))}
      </p>
    )
  }

  return (
    <p
      data-testid={`task-approval-writes-${taskId}`}
      className="text-[11px] mt-2 px-2 py-1.5 rounded"
      style={{
        color: 'var(--amber)',
        background: 'color-mix(in srgb, var(--amber) 10%, transparent)',
        border: '1px solid color-mix(in srgb, var(--amber) 25%, transparent)',
      }}
    >
      <Icon name="alert_triangle" size={12} /> Approving writes to your repository: it merges{' '}
      {data.targets.map((target, index) => (
        <span key={target.commit_sha}>
          {index > 0 ? ' and ' : ''}
          <code className="text-[11px]">{target.commit_sha.slice(0, 12)}</code>
          {target.source_branch ? ` from ${target.source_branch}` : ''}
        </span>
      ))}{' '}
      into <strong>{data.main_branch}</strong>.{data.reason ? ` The Hub: ${data.reason}.` : ''}
    </p>
  )
}

/** F169: the approval went through, and these are what it went through *despite*. Stated in the
 *  drawer that approved it, because the response carrying them is the only record there is. */
function ApprovalReport({ taskId, entries }: { taskId: string; entries: ApprovalReportEntry[] }) {
  return (
    <div
      role="status"
      data-testid={`task-approval-report-${taskId}`}
      className="text-[11px] p-2 rounded"
      style={{
        color: 'var(--text-2)',
        background: 'color-mix(in srgb, var(--amber) 8%, transparent)',
        border: '1px solid color-mix(in srgb, var(--amber) 25%, transparent)',
      }}
    >
      <p className="font-medium" style={{ color: 'var(--amber)' }}>
        Approved, with {entries.length === 1 ? 'one thing' : `${entries.length} things`} to know.
        This is shown once: the Hub does not keep it.
      </p>
      <ul className="mt-1 space-y-0.5">
        {entries.map((entry, index) => (
          <li key={index}>
            {entry.kind === 'requirement'
              ? `${entry.identifier || 'A requirement'} is ${entry.state.replace(/_/g, ' ')}: ${entry.remedy.replace(/\.+$/, '')}.`
              : `Evidence ${entry.evidence_id}${entry.identifier ? ` for ${entry.identifier}` : ''} is still awaiting review; ${entry.commit_sha ? `its commit ${entry.commit_sha.slice(0, 12)} merges` : 'it merges'}${entry.target_branch ? ` into ${entry.target_branch}` : ''} when it is accepted.`}
            {entry.kind !== 'requirement' ? (
              <>
                {' '}
                <EvidenceLink focus={taskId} testId={`task-approval-report-evidence-${taskId}-${index}`}>
                  See it
                </EvidenceLink>
              </>
            ) : null}
          </li>
        ))}
      </ul>
    </div>
  )
}

type TaskView = 'story' | 'work' | 'details'

/** Story | Work | Details, a segmented switch whose thumb slides between them. Work is what the task
 *  is checked against and how that stands (`task-card-and-story-redesign`). */
function ViewSwitch({
  view,
  onChange,
  taskId,
  withStory,
}: {
  view: TaskView
  onChange: (view: TaskView) => void
  taskId: string
  /** False against a Hub without the story route: Work and Details are still offered. */
  withStory: boolean
}) {
  const options: { key: TaskView; label: string }[] = [
    ...(withStory ? [{ key: 'story' as const, label: 'Story' }] : []),
    { key: 'work', label: 'Work' },
    { key: 'details', label: 'Details' },
  ]
  const active = options.findIndex((option) => option.key === view)
  return (
    <div className="aw-segmented" role="group" aria-label="Task view">
      <span
        className="aw-segmented-thumb"
        aria-hidden="true"
        style={{ width: `calc(${100 / options.length}% - 2px)`, transform: `translateX(${active * 100}%)` }}
      />
      {options.map((option) => (
        <button
          key={option.key}
          type="button"
          aria-pressed={view === option.key}
          data-testid={`task-view-${option.key}-${taskId}`}
          onClick={() => onChange(option.key)}
        >
          {option.label}
        </button>
      ))}
    </div>
  )
}

/** The Work view with how each requirement's evidence stands: the coverage of every document the
 *  task's links name, the same read the card's tally makes (`useRequirementTallies`). Read only
 *  while Work is open. */
function WorkView({
  task,
  documentPathById,
  ...rest
}: Omit<React.ComponentProps<typeof TaskWorkView>, 'coverage'> & { documentPathById: ReadonlyMap<string, string> }) {
  const paths = useMemo(
    () =>
      Array.from(
        new Set(
          (task.requirement_links ?? [])
            .map((link) => documentPathById.get(link.document_id))
            .filter((path): path is string => Boolean(path)),
        ),
      ),
    [task.requirement_links, documentPathById],
  )
  const queries = useSpecCoverageMany(paths)
  const coverage = new Map<string, string>()
  for (const query of queries) {
    for (const requirement of query.data?.requirements ?? []) coverage.set(requirement.requirement_id, requirement.state)
  }
  return <TaskWorkView task={task} coverage={coverage} {...rest} />
}

function statusLabel(status: string): string {
  return status.replace(/_/g, ' ')
}

/** One labelled fact in the ticket's field block. */
function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="min-w-0">
      <p className="text-[11px] mb-0.5" style={{ color: 'var(--text-3)' }}>
        {label}
      </p>
      <div className="text-[12.5px] min-w-0" style={{ color: 'var(--text)' }}>
        {children}
      </div>
    </div>
  )
}

/** Absolute time for the title attribute — "2 days ago" is the right density for a field, but
 *  the exact stamp is what someone reconciling against a log actually needs. */
function exactTime(value: string): string {
  const parsed = hubDate(value)
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString()
}

function relativeTime(value: string): string {
  const parsed = hubDate(value)
  return Number.isNaN(parsed.getTime()) ? value : formatDistanceToNow(parsed, { addSuffix: true })
}

interface TaskDetailDrawerProps {
  task: Task | null
  onClose: () => void
  /** Threaded straight to the requirement chips (F4) — clicking one from inside the drawer
   *  navigates exactly the way clicking one on the collapsed card does. */
  onOpenRequirement?: (documentPath: string, anchor: string) => void
  /** The view it opens on; Story when absent. A stall's "Review it yourself" opens Details, where
   *  the operator's review is (Land it). */
  initialView?: TaskView
}

/**
 * The task, opened — everything the card's old inline expansion held (`design.md` D8), unchanged
 * in behaviour, with room to read it.
 *
 * A centred panel over a dimmed backdrop — reversing this file's original right-side geometry on
 * the operator's own judgement, 2026-08-17: *"I don't want a ticket that takes the whole screen
 * like navigating to a new screen. Just that central popup that floats in the middle slightly
 * obfuscating the background to focus on the ticket."*
 *
 * The argument the drawer was built on — that a right edge keeps the board's column context
 * visible — did not survive contact: the panel read as a grey tab bolted to the side, and the
 * column it came from is not what someone reading a ticket is looking for. Dimming the board
 * instead says plainly that the ticket is the subject, and it is not a full screen, so the board
 * is still there to return to. It closes the way every other dialog here does: click outside,
 * or Escape.
 */
export function TaskDetailDrawer({ task, onClose, onOpenRequirement, initialView = 'story' }: TaskDetailDrawerProps) {
  const buildProjectId = useConfigStore((state) => state.selectedProjectId)
  // The story is the default view (slice task-story): it answers "is this done, and how did it get
  // here?" before the controls. A Hub that predates `/story` answers 404, and the drawer then keeps
  // the details view without offering a switch that leads nowhere.
  const [view, setView] = useState<TaskView>(initialView)
  // Offered only while the story is loading or has loaded: an error (a Hub before `/story`) or a
  // query that cannot run leaves the details view, with no switch that leads nowhere.
  const story = useTaskStory(task?.id ?? '', task !== null)
  // The Work view's checks: the latest run on the work approval would merge.
  const checksQuery = useTaskChecks(task?.id ?? '', task !== null)
  const latestChecks = checksQuery.data?.runs?.[0] ?? null
  const earlierChecks = checksQuery.data?.runs?.slice(1) ?? []
  // A failed read is said as one, not shown as checks that have not run.
  const checksError = checksQuery.error ? (checksQuery.error instanceof Error ? checksQuery.error.message : String(checksQuery.error)) : null
  const rerunChecks = useRerunTaskChecks(task?.id ?? '')
  const storyAvailable =
    !story.isError && (Array.isArray(story.data?.events) || story.fetchStatus === 'fetching')
  // Without a story the drawer opens on Details, as it always has.
  const shownView: TaskView = view === 'story' && !storyAvailable ? 'details' : view
  const panelRef = useRef<HTMLDivElement>(null)
  const open = task !== null
  const people = task ? builderAndReviewer(task) : { builder: null, reviewer: null }
  const [refusal, setRefusal] = useState<string | null>(null)
  const [sendBackSide, setSendBackSide] = useState('')
  useEffect(() => setSendBackSide(''), [task?.id])
  // Set when Land was refused by failing checks alone: the operator may land anyway, saying why.
  const [checksOverride, setChecksOverride] = useState(false)
  // The gate's structured refusal behind a refused landing, so each cause is shown with its remedy.
  const [refusalBody, setRefusalBody] = useState<GateBody | null>(null)
  // Open while the operator is choosing who reviews a completed task.
  const [pickingReviewer, setPickingReviewer] = useState(false)
  // Which close form a loose task's action opened (`tasks-outside-a-flow-move-freely`, FR-10).
  const [closing, setClosing] = useState<'done_elsewhere' | 'cancelled' | null>(null)
  const [overrideReason, setOverrideReason] = useState('')
  // F169: what the Hub reported instead of refusing when this task was approved. It arrives on the
  // approving response and nowhere else — a refetch answers `[]` — so it is held here for as long
  // as the drawer is open, which is the only copy there will ever be.
  const [approvalReport, setApprovalReport] = useState<ApprovalReportEntry[]>([])
  // Open while the operator is saying what a hand-set block is waiting for. The Hub requires the
  // reason, so a menu that sent the status on its own would offer a move that then fails — the one
  // thing the allowed-transitions endpoint exists to prevent.
  const [blockingReason, setBlockingReason] = useState<string | null>(null)
  const blockingReasonRef = useRef<HTMLInputElement>(null)
  // Whether a reason is being collected, not what it says. The state holds the text, so an effect
  // depending on `blockingReason` itself would re-focus the input on every keystroke.
  const collectingBlockingReason = blockingReason !== null
  // The draft text while the title is being edited; `null` means the title is not in edit mode.
  // Kept separate from `task.title` so Escape can restore the pre-edit value without a round trip.
  const [titleDraft, setTitleDraft] = useState<string | null>(null)
  const [titleError, setTitleError] = useState<string | null>(null)
  const titleInputRef = useRef<HTMLInputElement>(null)
  const titleButtonRef = useRef<HTMLButtonElement>(null)
  // Set when the rename ended by the keyboard (saved or cancelled): the title control takes focus
  // back, since the input that had it is gone (F1031). A blur from clicking elsewhere does not.
  const refocusTitle = useRef(false)
  const editingTitle = titleDraft !== null

  const { data: allowed } = useAllowedTransitions()
  // The mover decision's answer for this task as it is held (FR-8); the map is only the fallback
  // while that answer is unread.
  const { data: taskMoves, error: taskMovesError } = useTaskMoves(task?.id ?? null)
  const updateTask = useUpdateTask()
  const reassignTask = useReassignTask()
  // What the last reassign started, or why it started nothing (F1114).
  const [nextTurn, setNextTurn] = useState<string | null>(null)
  const landTask = useLandTask()
  // Open while the operator confirms a landing, which skips review (FR-4).
  const [confirmingLand, setConfirmingLand] = useState(false)
  const awaitingEvidence = story.data?.summary?.evidence?.awaiting ?? 0
  const deleteTask = useDeleteTask()
  const [confirmingDelete, setConfirmingDelete] = useState(false)
  const cancelDeleteRef = useRef<HTMLButtonElement>(null)
  const deleteButtonRef = useRef<HTMLButtonElement>(null)
  const renameTask = useRenameTask()
  const setHandling = useSetDivergenceHandling()
  const { data: agents } = useAgents()
  const { data: specDocuments } = useSpecDocuments()
  const addDependency = useAddTaskDependency()
  const removeDependency = useRemoveTaskDependency()
  // A failed read must not look like a project with no other tasks to choose (F577).
  const { data: taskPage, error: taskPageError } = useTasks()
  // The "Depends on" picker's choice, and the Hub's sentence when it declined an add.
  const [pickedPrerequisite, setPickedPrerequisite] = useState('')
  const [dependencyRefusal, setDependencyRefusal] = useState<string | null>(null)

  const agentNames = (agents ?? []).map((a) => a.name)
  // Resolves every link in `requirement_links` — not just the ones `requirement_ids` names — so
  // "Serves" below can navigate the same way the card's F4 chips do, without narrowing to the
  // card's subset (see the note on the "Serves" block: this list has always shown every link).
  const documentPathById = useMemo(
    () => new Map((specDocuments?.documents ?? []).map((doc) => [doc.id, doc.path])),
    [specDocuments],
  )

  useEffect(() => {
    setView(initialView)
    setRefusal(null)
    setNextTurn(null)
    setBlockingReason(null)
    // The drawer instance outlives the task it shows; an advisory belongs to the task approved.
    setApprovalReport([])
    setTitleDraft(null)
    setTitleError(null)
    setPickedPrerequisite('')
    setDependencyRefusal(null)
    setConfirmingLand(false)
  }, [task?.id, initialView])

  // The inline confirm takes the keyboard on Cancel, the safe side, like every other confirm (F825).
  useEffect(() => {
    if (confirmingDelete) cancelDeleteRef.current?.focus()
  }, [confirmingDelete])

  useEffect(() => {
    if (!editingTitle && refocusTitle.current) {
      refocusTitle.current = false
      titleButtonRef.current?.focus()
    }
  }, [editingTitle])

  // Same reasoning as the blocking-reason field just below: focus is applied here, once, rather
  // than via `autoFocus`, which would race the drawer's own mount/focus handling.
  useEffect(() => {
    if (editingTitle) {
      titleInputRef.current?.focus()
      titleInputRef.current?.select()
    }
  }, [editingTitle])

  // The reason panel takes the keyboard itself when it appears. `autoFocus` used to do this and was
  // removed: the browser applies it on mount, the row menu's own focus restoration ran afterwards
  // and took the keyboard straight back to the trigger, and the operator's first keystrokes went to
  // the menu instead of the field (`F309`). One mechanism, not two — the menu now stands aside
  // (`RowMenu`, `takesFocus`) and this is the only thing that focuses the input.
  //
  // No `setTimeout` and no `requestAnimationFrame`: nothing is competing for focus any more, so a
  // scheduled focus would be a timing guess with no race left to win.
  useEffect(() => {
    if (collectingBlockingReason) blockingReasonRef.current?.focus()
  }, [collectingBlockingReason])

  useDialogFocus(open, panelRef, onClose)

  // Click-outside-closes, on the board itself rather than a modal backdrop (`design.md` D8) — no
  // full-screen scrim element exists to attach this to, so it is a document-level listener that
  // ignores clicks landing inside the panel. It also has to ignore clicks inside the status menu's
  // own dropdown (`RowMenu`, Radix `DropdownMenu`): Radix portals that content to a sibling of
  // `document.body`, outside `panelRef`, so without this a click on "Move to blocked" would read
  // as a click on the board and close the drawer out from under the menu it just opened.
  useEffect(() => {
    if (!open) return
    const handlePointerDown = (event: MouseEvent) => {
      const target = event.target as Node
      const inPanel = panelRef.current?.contains(target) ?? false
      const inPortaledPopper = target instanceof Element && target.closest('[data-radix-popper-content-wrapper]') !== null
      // Likewise a drawer opened from inside the panel (a run's trace): portalled, so outside
      // `panelRef`, and closing this panel would unmount it with the panel.
      const inOverlayLayer = target instanceof Element && target.closest('[data-aw-overlay-layer]') !== null
      if (!inPanel && !inPortaledPopper && !inOverlayLayer) {
        onClose()
      }
    }
    document.addEventListener('mousedown', handlePointerDown)
    return () => document.removeEventListener('mousedown', handlePointerDown)
  }, [open, onClose])

  if (!task) return null

  const moves = taskMoves?.moves ?? allowed?.transitions?.[task.status] ?? []
  const policy = task.divergence_policy ?? 'surface'
  const blockedAccent = 'var(--purple)'

  return (
    <div
      // The scrim. Dims rather than hides: the board stays legible behind, so the ticket reads as
      // something opened on top of the board and not as a screen navigated to.
      style={{
        position: 'fixed',
        inset: 0,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: '3vh 24px',
        background: 'rgba(0, 0, 0, 0.32)',
        backdropFilter: 'blur(1.5px)',
        zIndex: 50,
      }}
    >
      <div
        ref={panelRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby={`task-drawer-title-wrap-${task.id}`}
        data-testid={`task-drawer-${task.id}`}
        className="task-detail-dialog"
        style={{
          // Wide enough for a description to have a line length worth reading, and capped so it
          // never becomes the full screen. Height follows content up to the viewport, so a short
          // ticket is a short panel rather than a full-height column of empty space.
          width: 'min(760px, 100%)',
          maxHeight: '94vh',
          display: 'flex',
          flexDirection: 'column',
          background: 'var(--surface)',
          border: '1px solid var(--border-hi)',
          borderRadius: 'var(--radius-content, 10px)',
          boxShadow: '0 16px 48px rgba(0,0,0,0.28), inset 0 1px var(--lift-hi)',
          // Deliberately no `overflow: hidden` here, however tempting for the rounded corners:
          // `design.md` D8 requires the body to be the only scrolling element, and a test pins
          // it. Clipping the panel is a cosmetic want; clipping the ticket is a defect.
        }}
      >
      <div
        className="shrink-0 flex items-start justify-between gap-3 px-6 py-4"
        style={{ borderBottom: '1px solid var(--border)' }}
      >
        <div className="min-w-0" id={`task-drawer-title-wrap-${task.id}`}>
          {editingTitle ? (
            <input
              ref={titleInputRef}
              data-testid={`task-drawer-title-input-${task.id}`}
              className="text-base font-semibold leading-snug w-full bg-transparent outline-none"
              style={{ color: 'var(--text)', borderBottom: '1px solid var(--border-hi)' }}
              value={titleDraft ?? ''}
              onChange={(event) => setTitleDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') {
                  event.preventDefault()
                  const nextTitle = (titleDraft ?? '').trim()
                  if (!nextTitle) {
                    setTitleError("A task's title cannot be blank.")
                    return
                  }
                  renameTask.mutate(
                    { id: task.id, title: nextTitle },
                    {
                      onSuccess: () => {
                        refocusTitle.current = true
                        setTitleDraft(null)
                        setTitleError(null)
                      },
                      // The route's own detail is shown as written (same reasoning as the status
                      // refusal above); the old title stays on screen because the draft, not
                      // `task.title`, is what the input renders.
                      onError: (error) =>
                        setTitleError(readableApiError(error, 'The Hub refused this rename.')),
                    },
                  )
                } else if (event.key === 'Escape') {
                  event.preventDefault()
                  refocusTitle.current = true
                  setTitleDraft(null)
                  setTitleError(null)
                }
              }}
              onBlur={() => {
                setTitleDraft(null)
                setTitleError(null)
              }}
            />
          ) : (
            // A heading holding a button: the title stays a heading, and renaming is reachable with
            // Tab and Enter, not only a click (F1031).
            <h2 className="text-base font-semibold leading-snug" style={{ color: 'var(--text)' }}>
              <button
                ref={titleButtonRef}
                type="button"
                data-slot="drawer-title"
                data-testid={`task-drawer-title-${task.id}`}
                aria-label={`Rename “${task.title}”`}
                className="cursor-text rounded text-left font-[inherit] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring)]"
                title="Rename"
                onClick={() => {
                  setTitleError(null)
                  setTitleDraft(task.title)
                }}
              >
                {task.title}
              </button>
            </h2>
          )}
          {titleError && (
            <p className="text-[11px] mt-1" style={{ color: 'var(--amber)' }}>
              {titleError}
            </p>
          )}
          <p className="text-[11px] mt-1 font-mono" style={{ color: 'var(--text-3)' }}>
            {task.readable_id ? (
              <>
                <span data-testid={`task-drawer-readable-id-${task.id}`}>{task.readable_id}</span>
                {' · '}
              </>
            ) : null}
            <span data-testid={`task-drawer-stored-id-${task.id}`}>{task.id}</span>
          </p>
          {/* Who builds it and who checks it, each a way to its profile's page (FR-15). */}
          {(task.builder ?? task.assignee) || task.checker ? (
            <p className="text-[12px] mt-1" style={{ color: 'var(--text-2)' }} data-testid={`task-drawer-people-${task.id}`}>
              {(task.builder ?? task.assignee) ? (
                <>
                  Built by <ProfileNameLink name={(task.builder ?? task.assignee)!} className="aw-profile-link-quiet font-medium" />
                </>
              ) : null}
              {(task.builder ?? task.assignee) && task.checker ? ' · ' : null}
              {task.checker ? (
                <>
                  {(task.builder ?? task.assignee) ? 'checked by ' : 'Checked by '}
                  <ProfileNameLink name={task.checker} className="aw-profile-link-quiet font-medium" />
                </>
              ) : null}
            </p>
          ) : null}
          {task.build_id && buildProjectId ? (
            <a
              className="mt-1 inline-flex items-center gap-1 text-[12px] underline underline-offset-2"
              style={{ color: 'var(--text-2)' }}
              data-testid={`task-drawer-open-build-${task.id}`}
              href={buildHref(buildProjectId, task.build_id, task.readable_id ?? task.id)}
              onClick={(event) => {
                if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return
                event.preventDefault()
                goTo(buildDestination(buildProjectId, task.build_id!, { task: task.readable_id ?? task.id }))
              }}
            >
              Open in its build
              <Icon name="arrow_forward" size={12} />
            </a>
          ) : null}
        </div>
        <button
          data-testid={`task-drawer-close-${task.id}`}
          aria-label="Close"
          onClick={onClose}
          className="shrink-0 p-1 rounded"
          style={{ color: 'var(--text-3)' }}
        >
          <Icon name="close" size={18} />
        </button>
      </div>

      <div className="shrink-0 px-6 pt-3" data-testid={`task-drawer-views-${task.id}`}>
        <ViewSwitch view={shownView} onChange={setView} taskId={task.id} withStory={storyAvailable} />
      </div>

      {/* The scrolling region. Deliberately the only element in this panel with `overflow: auto` —
          everything above and below it is `shrink-0`, so a long description or many chips scrolls
          the content rather than being cut off by a fixed-height ancestor (`design.md` D8's
          no-clipping requirement; `tasks.md` 6.5). */}
      <div
        data-testid={`task-drawer-body-${task.id}`}
        // Wider gutters and more air between blocks. At 480px with `p-4 space-y-3` every section
        // ran into the next and the whole thing read as one wall; the width now allows a real
        // line length, and the sections need to be told apart to benefit from it.
        className={`flex-1 px-6 py-5 space-y-5${storyAvailable ? ' aw-scroll-fade' : ''}`}
        style={{ overflowY: 'auto', minHeight: 0 }}
      >
        {/* Where the failure is read is where it is acted on (F823): the card behind this panel
            carried the only Try again. Above both views, so Story and Details offer it alike. */}
        <TaskIntegrationNote taskId={task.id} status={task.status} />
        {/* FR-10: a checkout cut from the remote's main because main is split says so, in every view. */}
        <TaskBaseNote events={story.data?.events} />
        {/* A stall on this task is said here with its remedies, so its Needs you row lands on it. */}
        {task.status !== 'approved' && task.status !== 'rejected' ? (
          <TaskStallNotice taskId={task.id} taskRef={task.readable_id} />
        ) : null}
        {shownView === 'story' ? (
          <TaskStory taskId={task.id} />
        ) : shownView === 'work' ? (
          <WorkView
            task={task}
            documentPathById={documentPathById}
            checks={latestChecks}
            earlierChecks={earlierChecks}
            checksError={checksError}
            onRerunChecks={() => rerunChecks.mutate()}
            canOpenRequirement={(link) => Boolean(onOpenRequirement && documentPathById.get(link.document_id))}
            onOpenRequirement={
              onOpenRequirement
                ? (link) => {
                    const documentPath = documentPathById.get(link.document_id)
                    if (documentPath) onOpenRequirement(documentPath, link.anchor ? link.anchor.replace(/^#/, '') : link.identifier)
                  }
                : undefined
            }
          />
        ) : (
        <>
        {/* Inline rather than a second modal: the drawer closes on a click outside its panel
            and on Escape, and a nested dialog would take both with it. */}
        {confirmingDelete && (
          <div
            data-testid={`task-delete-confirm-${task.id}`}
            className="mx-3 mb-2 flex flex-wrap items-center gap-2 rounded px-2 py-1.5 text-[11px]"
            style={{ background: 'var(--surface-2)', color: 'var(--text-2)' }}
            // Escape cancels the confirm and only the confirm: it says it answered the key, so the
            // drawer's own handler (a bubble-phase listener on `document`) stands down, as the
            // blocking-reason field does. Focus goes back to Delete (F1030).
            onKeyDown={(event) => {
              if (event.key !== 'Escape') return
              event.preventDefault()
              setConfirmingDelete(false)
              deleteButtonRef.current?.focus()
            }}
          >
            <span className="flex-1">
              Delete this task? Its own prerequisites, links, transitions and evidence go with it.
              This cannot be undone.
              {/* F825: deleting a prerequisite frees whatever waited on it, so the confirm names it. */}
              {(task.dependents ?? []).length > 0 && (
                <span data-testid={`task-delete-releases-${task.id}`} className="block mt-1">
                  {(task.dependents ?? []).length === 1
                    ? '1 task waits on this one: '
                    : `${(task.dependents ?? []).length} tasks wait on this one: `}
                  {(task.dependents ?? []).map((d) => d.title).join(', ')} — they will be free to
                  start.
                </span>
              )}
            </span>
            <button
              type="button"
              ref={cancelDeleteRef}
              className="px-2 py-0.5 rounded hover:bg-[var(--row-hover)]"
              onClick={() => setConfirmingDelete(false)}
              disabled={deleteTask.isPending}
            >
              Cancel
            </button>
            <button
              type="button"
              data-testid="delete-confirm"
              className="px-2 py-0.5 rounded"
              style={{ color: 'var(--red)', border: '1px solid color-mix(in srgb, var(--red) 40%, transparent)' }}
              disabled={deleteTask.isPending}
              onClick={() =>
                deleteTask.mutate(
                  { id: task.id },
                  {
                    onSuccess: () => {
                      setConfirmingDelete(false)
                      onClose()
                    },
                    onError: (error: unknown) => {
                      setConfirmingDelete(false)
                      setRefusal(readableApiError(error, 'The Hub refused to delete this task.'))
                    },
                  },
                )
              }
            >
              {deleteTask.isPending ? 'Deleting…' : 'Delete task'}
            </button>
          </div>
        )}

        {/* Naming what a hand-set block waits for. Required by the Hub, so the control collects it
            rather than sending a status that would be refused. */}
        {blockingReason !== null && (
          <div
            data-testid={`task-block-reason-${task.id}`}
            className="rounded px-2 py-1.5"
            style={{ background: 'var(--surface-3)', border: '1px solid var(--border)' }}
          >
            <label className="text-[11px]" style={{ color: 'var(--text-2)' }}>
              What is this waiting for?
            </label>
            <input
              ref={blockingReasonRef}
              value={blockingReason}
              onChange={(e) => setBlockingReason(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Escape') {
                  // Say we answered the key. The drawer's Escape handler is a bubble-phase listener
                  // on `document` (`useDialogFocus`) and would otherwise close the whole ticket as
                  // well: one Escape has to undo one thing — abandoning this reason — not two.
                  e.preventDefault()
                  setBlockingReason(null)
                }
              }}
              placeholder="e.g. the staging API key"
              className="mt-1 w-full rounded px-2 py-1 text-xs"
              style={{
                background: 'var(--surface-2)',
                border: '1px solid var(--border)',
                color: 'var(--text)',
              }}
            />
            <div className="mt-1.5 flex items-center gap-2">
              <button
                data-testid={`task-block-confirm-${task.id}`}
                // F315: the write and the refetch behind it take a second or two, and a second
                // press in that window wrote the same move again. Pending, it says so and refuses.
                disabled={!blockingReason.trim() || updateTask.isPending}
                aria-busy={updateTask.isPending}
                onClick={() => {
                  const reason = blockingReason.trim()
                  if (!reason) return
                  setRefusal(null)
                  updateTask.mutate(
                    { id: task.id, status: 'blocked', blocked_reason: reason },
                    {
                      onSuccess: () => setBlockingReason(null),
                      onError: (error: unknown) =>
                        setRefusal(readableApiError(error, 'The Hub refused this change.')),
                    },
                  )
                }}
                className="rounded px-2 py-0.5 text-[11px]"
                style={{
                  background: blockingReason.trim() ? blockedAccent : 'var(--surface-3)',
                  color: blockingReason.trim() ? 'var(--bg)' : 'var(--text-3)',
                  border: '1px solid var(--border)',
                }}
              >
                {updateTask.isPending ? 'Marking waiting…' : 'Mark waiting'}
              </button>
              <button
                onClick={() => setBlockingReason(null)}
                className="text-[11px]"
                style={{ color: 'var(--text-3)' }}
              >
                Cancel
              </button>
            </div>
          </div>
        )}

        {/* A refused move. The Hub's detail names the current status and what is reachable from
            it, so it is shown as written rather than replaced with a generic failure — a board
            that offered a move which has since become illegal should say which, not just "error". */}
        {refusal && (
          <p
            data-testid={`task-status-refusal-${task.id}`}
            className="text-[11px] p-2 rounded whitespace-pre-line"
            style={{
              color: 'var(--amber)',
              background: 'color-mix(in srgb, var(--amber) 10%, transparent)',
              border: '1px solid color-mix(in srgb, var(--amber) 25%, transparent)',
            }}
          >
            {refusal}
          </p>
        )}
        {refusal && refusalBody && task.status === 'completed' && (
          <LandingRemedies taskId={task.id} body={refusalBody} />
        )}
        {closing && taskMoves?.closes?.includes(closing) && (
          <CloseForm
            key={closing}
            taskIds={[task.id]}
            outcomes={[closing]}
            onDone={() => setClosing(null)}
            onDismiss={() => setClosing(null)}
          />
        )}
        {pickingReviewer && task.status === 'completed' && (
          <div
            data-testid={`task-review-picker-${task.id}`}
            className="flex flex-wrap items-center gap-2 text-[11px]"
          >
            <span style={{ color: 'var(--text-2)' }}>Who reviews it?</span>
            {(taskMoves?.reviewers ?? []).map((name) => (
              <button
                key={name}
                type="button"
                data-testid={`task-review-pick-${name}`}
                disabled={updateTask.isPending}
                className="px-2 py-0.5 rounded"
                style={{ border: '1px solid var(--border)' }}
                onClick={() =>
                  updateTask.mutate(
                    { id: task.id, status: 'under_review', assignee: name },
                    {
                      onSuccess: () => setPickingReviewer(false),
                      onError: (error: unknown) =>
                        setRefusal(readableApiError(error, 'The Hub refused this change.')),
                    },
                  )
                }
              >
                {name}
              </button>
            ))}
            <button
              type="button"
              className="text-[11px]"
              style={{ color: 'var(--text-3)' }}
              onClick={() => setPickingReviewer(false)}
            >
              Cancel
            </button>
          </div>
        )}
        {refusal && checksOverride && task.status === 'completed' && (
          <div className="flex items-center gap-2 text-[11px]">
            <input
              aria-label="Why land over the failing checks"
              value={overrideReason}
              onChange={(event) => setOverrideReason(event.target.value)}
              placeholder="Why land anyway (recorded with the approval)"
              className="control-field flex-1 px-2 py-1"
            />
            <button
              type="button"
              data-testid={`task-land-anyway-${task.id}`}
              disabled={!overrideReason.trim() || landTask.isPending}
              title={overrideReason.trim() ? undefined : 'Say why you are landing over the failing checks first'}
              className="px-2 py-0.5 rounded"
              style={{
                color: 'var(--amber)',
                border: '1px solid color-mix(in srgb, var(--amber) 35%, transparent)',
                ...(!overrideReason.trim() || landTask.isPending ? DISABLED_LOOK : {}),
              }}
              onClick={() =>
                landTask.mutate(
                  { id: task.id, override_checks_reason: overrideReason.trim() },
                  {
                    onSuccess: (landed) => {
                      setRefusal(null)
                      setChecksOverride(false)
                      setApprovalReport(landed.approval_report ?? [])
                    },
                    onError: (error: unknown) => {
                      const body = gateBodyOf(error)
                      setRefusal(readableApiError(error, 'The Hub refused this landing.'))
                      setRefusalBody(body)
                      setChecksOverride(body ? overrideOffered(body) : false)
                    },
                  },
                )
              }
            >
              Land anyway
            </button>
          </div>
        )}

        {approvalReport.length > 0 && (
          <ApprovalReport taskId={task.id} entries={approvalReport} />
        )}

        {/* F60: the record that this work went ahead without an answer. Above the description
            because it changes how everything below it should be read. */}
        {/* fix-D14 (F659): on an approved task the decision is history: one line. */}
        {task.proceeded_without_answer_reason && task.status === 'approved' && (
          <p
            data-testid={`task-proceeded-history-detail-${task.id}`}
            className="text-[11px]"
            style={{ color: 'var(--text-3)' }}
          >
            Earlier, decided without you:{' '}
            {task.proceeded_without_answer_reason.replace(/^Proceeded without your answer:\s*/, '')}
          </p>
        )}
        {task.proceeded_without_answer_reason && task.status !== 'approved' && (
          <div
            data-testid={`task-proceeded-detail-${task.id}`}
            className="text-[11px] p-2 rounded"
            style={{
              color: 'var(--text-2)',
              background: 'color-mix(in srgb, var(--amber) 10%, transparent)',
              border: '1px solid color-mix(in srgb, var(--amber) 25%, transparent)',
            }}
          >
            <p className="font-medium" style={{ color: 'var(--amber)' }}>Decided without you</p>
            <p className="mt-0.5">{task.proceeded_without_answer_reason}</p>
          </div>
        )}

        {/* Full description */}
        {task.description && (
          <div>
            <p className="text-[11px] font-semibold uppercase tracking-wide mb-1.5" style={{ color: 'var(--text-3)' }}>Description</p>
            <p
              className="text-[12.5px] leading-relaxed p-3 rounded"
              style={{ color: 'var(--text)', background: 'var(--surface-3)', whiteSpace: 'pre-wrap' }}
            >
              {task.description}
            </p>
          </div>
        )}

        {/* What this task waits on. The Hub has always been able to record "B needs A"
            (`POST /tasks/{id}/dependencies`); this is the only place on screen that reaches it.
            The picker offers every other task that is not already a prerequisite — the ones that
            would form a cycle included, because the Hub is what knows and its refusal sentence is
            shown below the control (`design.md` D5, decision night-1010-4), not a guess made here
            that hides a candidate without saying why. */}
        <div data-testid={`task-dependencies-${task.id}`}>
          <p className="text-[11px] font-semibold uppercase tracking-wide mb-1.5" style={{ color: 'var(--text-3)' }}>Waits on</p>
          {(task.prerequisites ?? []).length === 0 ? (
            <p
              className="text-[12.5px]"
              style={{ color: 'var(--text-3)' }}
              data-testid={`task-dependencies-empty-${task.id}`}
            >
              This task depends on nothing.
            </p>
          ) : (
            <ul className="aw-tview-deps">
              {(task.prerequisites ?? []).map((prerequisite) => (
                <li
                  key={prerequisite.id}
                  className="aw-tview-dep"
                  data-testid={`task-dependency-${task.id}-${prerequisite.id}`}
                >
                  <Icon name={prerequisite.status === 'approved' ? 'circle_check_big' : 'circle_dashed'} size={13} />
                  <code className="aw-tcard-id">{prerequisite.readable_id ?? prerequisite.id}</code>
                  <span className="flex-1 min-w-0 truncate">{prerequisite.title}</span>
                  {prerequisite.stage ? (
                    <TaskStageWord stage={prerequisite.stage} check={prerequisite.check_state} size="xs" glyphOnly />
                  ) : (
                    <span className="aw-tview-dep-status">{prerequisite.status.replace(/_/g, ' ')}</span>
                  )}
                  <button
                    type="button"
                    aria-label={`Remove prerequisite ${prerequisite.title}`}
                    data-testid={`task-dependency-remove-${task.id}-${prerequisite.id}`}
                    disabled={removeDependency.isPending}
                    onClick={() => {
                      setDependencyRefusal(null)
                      removeDependency.mutate(
                        { id: task.id, dependsOn: prerequisite.id },
                        {
                          onError: (error) =>
                            setDependencyRefusal(
                              readableApiError(error, 'The Hub could not remove that prerequisite.'),
                            ),
                        },
                      )
                    }}
                    style={{ color: 'var(--text-3)' }}
                  >
                    <Icon name="close" size={14} />
                  </button>
                </li>
              ))}
            </ul>
          )}
          <div className="mt-2 flex items-center gap-2">
            <select
              aria-label="Add a prerequisite"
              data-testid={`task-dependency-picker-${task.id}`}
              value={pickedPrerequisite}
              onChange={(event) => setPickedPrerequisite(event.target.value)}
              className="text-[12.5px] min-w-0 flex-1"
              style={{ background: 'var(--surface-2)', color: 'var(--text)', borderRadius: 6, padding: '4px 6px' }}
            >
              <option value="">Choose a task…</option>
              {(taskPage?.tasks ?? [])
                .filter(
                  (candidate) =>
                    candidate.id !== task.id &&
                    !(task.prerequisites ?? []).some((p) => p.id === candidate.id),
                )
                .map((candidate) => (
                  <option key={candidate.id} value={candidate.id}>
                    {candidate.title} ({candidate.readable_id ?? candidate.id})
                  </option>
                ))}
            </select>
            <button
              type="button"
              data-testid={`task-dependency-add-${task.id}`}
              disabled={!pickedPrerequisite || addDependency.isPending}
              onClick={() => {
                setDependencyRefusal(null)
                addDependency.mutate(
                  { id: task.id, dependsOn: pickedPrerequisite },
                  {
                    onSuccess: () => setPickedPrerequisite(''),
                    onError: (error) =>
                      setDependencyRefusal(
                        readableApiError(error, 'The Hub refused that prerequisite.'),
                      ),
                  },
                )
              }}
              className="text-[12.5px] font-medium"
              style={{ color: 'var(--accent)' }}
            >
              Add
            </button>
          </div>
          {taskPageError && (
            <p
              role="alert"
              className="text-[11px] mt-1"
              style={{ color: 'var(--red)' }}
              data-testid={`task-dependency-picker-error-${task.id}`}
            >
              {readableApiError(taskPageError, "The project's tasks could not be read, so none can be offered.")}
            </p>
          )}
          {dependencyRefusal && (
            <p
              role="alert"
              className="text-[11px] mt-1"
              style={{ color: 'var(--red)' }}
              data-testid={`task-dependency-refusal-${task.id}`}
            >
              {dependencyRefusal}
            </p>
          )}
          {(task.dependents ?? []).length > 0 ? (
            <div className="mt-3" data-testid={`task-dependents-${task.id}`}>
              <p className="text-[11px] mb-1" style={{ color: 'var(--text-2)' }}>Needed by</p>
              <ul className="aw-tview-deps">
                {(task.dependents ?? []).map((dependent) => (
                  <li key={dependent.id} className="aw-tview-dep">
                    <Icon name={dependent.status === 'approved' ? 'circle_check_big' : 'circle_dashed'} size={13} />
                    <code className="aw-tcard-id">{dependent.readable_id ?? dependent.id}</code>
                    <span className="flex-1 min-w-0 truncate">{dependent.title}</span>
                    {dependent.stage ? (
                      <TaskStageWord stage={dependent.stage} check={dependent.check_state} size="xs" glyphOnly />
                    ) : (
                      <span className="aw-tview-dep-status">{dependent.status.replace(/_/g, ' ')}</span>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </div>

        {/* References that named no requirement this project has. Shown rather than dropped:
            a task that quietly lost a reference is the failure the links exist to prevent. */}
        {task.unresolved_requirements && task.unresolved_requirements.length > 0 && (
          <div>
            <p className="text-[11px] font-semibold uppercase tracking-wide mb-1.5" style={{ color: 'var(--text-3)' }}>Unresolved</p>
            <ul className="text-[12.5px] leading-relaxed space-y-1.5" style={{ color: 'var(--text-3)' }}>
              {task.unresolved_requirements.map((item) => (
                <li key={item.reference}>
                  {item.reference} — {item.reason}
                </li>
              ))}
            </ul>
          </div>
        )}

        {/* Requirements, as the caller wrote them */}
        {task.requirements && task.requirements.length > 0 && (
          <div>
            <p className="text-[11px] font-semibold uppercase tracking-wide mb-1.5" style={{ color: 'var(--text-3)' }}>Requirements (as written)</p>
            <ul className="list-disc list-inside text-[12.5px] leading-relaxed space-y-1.5" style={{ color: 'var(--text)' }}>
              {task.requirements.map((req, i) => (
                <li key={i}>{req}</li>
              ))}
            </ul>
          </div>
        )}

        {/* Deliverables */}
        {task.deliverables && task.deliverables.length > 0 && (
          <div>
            <p className="text-[11px] font-semibold uppercase tracking-wide mb-1.5" style={{ color: 'var(--text-3)' }}>Deliverables</p>
            <ul className="list-disc list-inside text-[12.5px] leading-relaxed space-y-1.5" style={{ color: 'var(--text)' }}>
              {task.deliverables.map((deliverable, i) => (
                <li key={i}>{deliverable}</li>
              ))}
            </ul>
          </div>
        )}

        {/* Notes */}
        {task.notes && (
          <div>
            <p className="text-[11px] font-semibold uppercase tracking-wide mb-1.5" style={{ color: 'var(--text-3)' }}>Notes</p>
            <p
              className="text-[12.5px] leading-relaxed p-3 rounded"
              style={{ color: 'var(--text)', background: 'var(--surface-3)', whiteSpace: 'pre-wrap' }}
            >
              {task.notes}
            </p>
          </div>
        )}

        <div className="aw-tview-section" data-testid={`task-facts-${task.id}`}>
          <header><h3>Facts</h3></header>
        {/* The ticket's own facts, together. The card carried status, priority, assignee, agent
            state and age; this panel showed none of them and offered only a bare "…" menu, so
            opening a ticket lost information rather than gaining it — exactly backwards for the
            surface with the most room. */}
        <div
          className="aw-tview-facts-grid"
          style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))' }}
        >
          {/* Where the task is, in the words every other surface uses (FR-11): the Hub's stage and
              its latest check, beside the raw status the control below changes. */}
          {task.stage ? (
            <Field label="Stage">
              <span data-testid={`task-stage-${task.id}`}>
                <TaskStageWord stage={task.stage} check={task.check_state} />
              </span>
            </Field>
          ) : null}
          <Field label="Status">
            <div className="flex items-center gap-2 flex-wrap">
              <StatusBadge status={task.status} />
              {/* The operator's status control, beside the status it changes rather than standing
                  in for it. Offers only the moves the map declares legal from here, so an illegal
                  one is never presented and then refused. */}
              {moves.length > 0 && (
                <RowMenu
              label={`Change status of ${task.title}`}
              testId={`task-status-menu-${task.id}`}
              persistent
              items={moves.map((next) => ({
                id: next,
                label:
                  next === 'under_review' && task.status === 'completed'
                    ? 'Hand to a reviewer…'
                    : `Move to ${statusLabel(next)}`,
                // Only this one leaves a control on screen asking for something. Every other move
                // fires a mutation and leaves nothing to hold the keyboard, so every other move
                // keeps Radix's default and returns focus to the trigger the operator opened.
                takesFocus: next === 'blocked' || (next === 'under_review' && task.status === 'completed'),
                onSelect: () => {
                  setRefusal(null)
                  setRefusalBody(null)
                  if (next === 'under_review' && task.status === 'completed') {
                    // Review is handed to someone: moving it while its author holds it is the move
                    // the Hub refuses, so the operator is asked who reviews instead.
                    setPickingReviewer(true)
                    return
                  }
                  if (next === 'blocked') {
                    // Ask what it is waiting for first. An unexplained block leaves the operator
                    // working out what they are holding up — which is the position they were in
                    // when the card said in progress and nothing was happening.
                    setBlockingReason('')
                    return
                  }
                  updateTask.mutate(
                    { id: task.id, status: next },
                    {
                      onSuccess: (updated) => setApprovalReport(updated.approval_report ?? []),
                      // `ApiError.message` is the raw response body, so a 409 would render as
                      // JSON. `readableApiError` pulls out the sentence the Hub wrote for a
                      // human — which is the whole reason the refusal names the reachable set.
                      onError: (error: unknown) =>
                        setRefusal(readableApiError(error, 'The Hub refused this change.')),
                    },
                  )
                },
                  }))}
                />
              )}
              {taskMovesError && (
                <span
                  role="alert"
                  className="text-[11px]"
                  style={{ color: 'var(--red)' }}
                  data-testid={`task-moves-error-${task.id}`}
                >
                  {readableApiError(
                    taskMovesError,
                    'The moves this task is allowed could not be read, so the menu falls back to the general map.',
                  )}
                </span>
              )}
              {/* F163. Completed work is the operator's to land, and the route to it was three
                  calls of which two begin as refusals: the task is still held by the agent that
                  completed it, and `completed` does not reach `approved`. Both refusals are
                  correct and neither is the operator's mistake, so the product offers the sequence
                  instead of making them rediscover it.

                  A button rather than another entry in the status menu: that menu offers the moves
                  the map declares, one at a time, and this is not one of them — it is one act the
                  Hub composes out of three. Refusals land in the same place a refused move does,
                  including the live-turn one, which is the whole of F162 reached through this
                  door. */}
              {task.status === 'completed' && (
                <button
                  type="button"
                  data-testid={`task-land-${task.id}`}
                  disabled={landTask.isPending}
                  title="Release the author's hold, take it through review, and approve it"
                  className="text-[11px] px-2 py-0.5 rounded"
                  style={{
                    color: 'var(--green)',
                    background: 'color-mix(in srgb, var(--green) 12%, transparent)',
                    border: '1px solid color-mix(in srgb, var(--green) 30%, transparent)',
                    ...(landTask.isPending ? DISABLED_LOOK : {}),
                  }}
                  onClick={() => {
                    setRefusal(null)
                    setRefusalBody(null)
                    setChecksOverride(false)
                    setConfirmingLand(true)
                  }}
                >
                  {landTask.isPending ? 'Landing…' : 'Land it'}
                </button>
              )}
              {/* A task in no flow moves by hand: the actions are what the moves route says the
                  Hub will allow, as plain buttons rather than entries in the status menu. */}
              {taskMoves?.loose && (
                <span data-testid={`task-loose-actions-${task.id}`} className="contents">
                  {task.status === 'completed' && moves.includes('approved') && (
                    <button
                      type="button"
                      data-testid={`task-approve-${task.id}`}
                      disabled={updateTask.isPending}
                      className="text-[11px] px-2 py-0.5 rounded"
                      style={{ border: '1px solid var(--border)' }}
                      onClick={() => {
                        setRefusal(null)
                        setRefusalBody(null)
                        updateTask.mutate(
                          { id: task.id, status: 'approved' },
                          {
                            onSuccess: (updated) => setApprovalReport(updated.approval_report ?? []),
                            onError: (error: unknown) =>
                              setRefusal(readableApiError(error, 'The Hub refused this approval.')),
                          },
                        )
                      }}
                    >
                      Approve
                    </button>
                  )}
                  {(task.status === 'completed' || task.status === 'approved') &&
                    moves.includes('revision_needed') && (
                      <>
                      <select
                        aria-label="Whose fault, if you know"
                        data-testid={`task-send-back-side-${task.id}`}
                        value={sendBackSide}
                        onChange={(e) => setSendBackSide(e.target.value)}
                        className="text-[11px] rounded px-1 py-0.5"
                        style={{ border: '1px solid var(--border)', background: 'var(--surface)' }}
                      >
                        <option value="">Whose fault: decide for me</option>
                        {FAULT_SIDE_OPTIONS.map((o) => (
                          <option key={o.value} value={o.value}>
                            {o.label}
                          </option>
                        ))}
                      </select>
                      <button
                        type="button"
                        data-testid={`task-send-back-${task.id}`}
                        disabled={updateTask.isPending}
                        className="text-[11px] px-2 py-0.5 rounded"
                        style={{ border: '1px solid var(--border)' }}
                        onClick={() => {
                          setRefusal(null)
                          updateTask.mutate(
                            {
                              id: task.id,
                              status: 'revision_needed',
                              ...(sendBackSide ? { fault_side: sendBackSide } : {}),
                            },
                            {
                              onError: (error: unknown) =>
                                setRefusal(readableApiError(error, 'The Hub refused this send-back.')),
                            },
                          )
                        }}
                      >
                        Send back
                      </button>
                      </>
                    )}
                  {taskMoves.closes?.includes('done_elsewhere') && (
                    <button
                      type="button"
                      data-testid={`task-close-done-elsewhere-${task.id}`}
                      className="text-[11px] px-2 py-0.5 rounded"
                      style={{ border: '1px solid var(--border)' }}
                      onClick={() => setClosing('done_elsewhere')}
                    >
                      Close as done elsewhere
                    </button>
                  )}
                  {taskMoves.closes?.includes('cancelled') && (
                    <button
                      type="button"
                      data-testid={`task-cancel-${task.id}`}
                      className="text-[11px] px-2 py-0.5 rounded"
                      style={{ border: '1px solid var(--border)' }}
                      onClick={() => setClosing('cancelled')}
                    >
                      Cancel
                    </button>
                  )}
                </span>
              )}
              {/* Beside Land, in the first viewport: what the landing is waiting for. */}
              {task.status === 'completed' && <LandWait taskId={task.id} />}
              {/* Approved work's way to main: queued, checking in its batch, held, landed or sent
                  back (`approved-work-merges-in-batches`). */}
              {task.status === 'approved' && <TaskLanding taskId={task.id} />}
              {/* The PR its build lands as: link, state, last-asked time, GitHub's error. */}
              {task.pull_request && <PullRequestLine pullRequest={task.pull_request} />}
              {/* F532: the operator's way to take a task off the board for good, rather than
                  rejecting it and leaving it counted. Refused by the Hub while a run is on it. */}
              <button
                type="button"
                ref={deleteButtonRef}
                data-testid={`task-delete-${task.id}`}
                className="text-[11px] px-2 py-0.5 rounded hover:bg-[var(--row-hover)]"
                style={{ color: 'var(--text-3)' }}
                onClick={() => { setRefusal(null); setConfirmingDelete(true) }}
              >
                Delete
              </button>
            </div>
            {/* FR-4 (`a-hand-started-task-reaches-review-and-merge`): one click once merged
                unreviewed work. The operator keeps the power, but knowingly — so Land asks first,
                saying it skips review and how many pieces of evidence nobody has decided. Inline,
                as the delete confirm is, so the drawer's own Escape and outside-click still work. */}
            {confirmingLand && task.status === 'completed' && (
              <div
                data-testid={`task-land-confirm-${task.id}`}
                className="mt-2 flex flex-wrap items-center gap-2 rounded px-2 py-1.5 text-[11px]"
                style={{ background: 'var(--surface-2)', color: 'var(--text-2)' }}
                onKeyDown={(event) => {
                  if (event.key !== 'Escape') return
                  event.preventDefault()
                  setConfirmingLand(false)
                }}
              >
                <span className="flex-1">
                  Land this task without a review? It is approved and merged as it stands; nobody
                  checks it first.
                  {awaitingEvidence > 0 && (
                    <span data-testid={`task-land-unreviewed-${task.id}`} className="block mt-1">
                      {awaitingEvidence === 1
                        ? '1 piece of evidence is unreviewed.'
                        : `${awaitingEvidence} pieces of evidence are unreviewed.`}
                    </span>
                  )}
                </span>
                <button
                  type="button"
                  data-testid={`task-land-cancel-${task.id}`}
                  className="px-2 py-0.5 rounded hover:bg-[var(--row-hover)]"
                  onClick={() => setConfirmingLand(false)}
                >
                  Cancel
                </button>
                <button
                  type="button"
                  data-testid={`task-land-go-${task.id}`}
                  className="px-2 py-0.5 rounded"
                  style={{ color: 'var(--green)', border: '1px solid color-mix(in srgb, var(--green) 40%, transparent)' }}
                  disabled={landTask.isPending}
                  onClick={() => {
                    setConfirmingLand(false)
                    landTask.mutate(
                      { id: task.id },
                      {
                        onSuccess: (landed) => setApprovalReport(landed.approval_report ?? []),
                        onError: (error: unknown) => {
                          const body = gateBodyOf(error)
                          setRefusal(readableApiError(error, 'The Hub refused this landing.'))
                          setRefusalBody(body)
                          setChecksOverride(body ? overrideOffered(body) : false)
                        },
                      },
                    )
                  }}
                >
                  Land without review
                </button>
              </div>
            )}
            {/* F629: Land approves a completed task, so what approving writes is said before
                that press too, not only where `approved` is the next move. */}
            <ApprovalWritesNote
              taskId={task.id}
              canApprove={moves.includes('approved') || task.status === 'completed'}
            />
          </Field>

          <Field label="Priority">
            <PriorityBadge priority={task.priority} />
          </Field>

          <Field label="Assignee">
            {task.assignee ? (
              <span className="flex items-center gap-1.5 min-w-0">
                <span className="truncate">@{task.assignee}</span>
                {/* The agent's own state, which the card showed and this did not — the difference
                    between "assigned to builder" and "builder is working on it right now". */}
                {task.assignee_status && (
                  <span className="text-[11px] shrink-0" style={{ color: 'var(--text-3)' }}>
                    · {task.assignee_status}
                  </span>
                )}
              </span>
            ) : (
              <span style={{ color: 'var(--text-3)' }}>Unassigned</span>
            )}
            {/* F1114. Who holds a task is the operator's, and this is where they say so. The Hub
                refuses what cannot be done (a live run, a read-only agent) in its own words. */}
            {task.status !== 'approved' && task.status !== 'rejected' && (
              <RowMenu
                label={`Reassign ${task.title}`}
                testId={`task-reassign-menu-${task.id}`}
                persistent
                items={(agents ?? [])
                  .filter((agent) => agent.name !== task.assignee)
                  .map((agent) => ({
                    id: agent.name,
                    label: `Give to @${agent.name}`,
                    onSelect: () => {
                      setRefusal(null)
                      setNextTurn(null)
                      reassignTask.mutate(
                        { id: task.id, agent: agent.name },
                        {
                          onSuccess: (updated) => setNextTurn(updated.next_turn ?? null),
                          onError: (error: unknown) =>
                            setRefusal(readableApiError(error, 'The Hub refused this reassignment.')),
                        },
                      )
                    },
                  }))}
              />
            )}
            {nextTurn && (
              <p
                data-testid={`task-next-turn-${task.id}`}
                className="text-[11px] mt-1"
                style={{ color: 'var(--text-3)' }}
              >
                {nextTurn}
              </p>
            )}
          </Field>

          <Field label="Updated">
            <span title={exactTime(task.updated)}>{relativeTime(task.updated)}</span>
          </Field>

          <Field label="Created">
            <span title={exactTime(task.created_at)}>{relativeTime(task.created_at)}</span>
          </Field>

          {task.assigner && (
            <Field label="Assigned by">
              <span className="truncate block">{task.assigner}</span>
            </Field>
          )}

          {task.spec_task_key && (
            <Field label="Declared as">
              <code className="text-[11.5px]">{task.spec_task_key}</code>
            </Field>
          )}

          {/* The build covering it (`a-build-has-a-driver-a-level-and-its-people`): the level its
              approval is governed at, the builder it was declared with, and who checks it. */}
          {people.builder && (
            <Field label="Built by">
              <span data-testid={`task-built-by-${task.id}`}><ProfileNameLink name={people.builder} className="aw-profile-link-quiet" /></span>
            </Field>
          )}
          {people.reviewer && (
            <Field label="Reviewing">
              <span data-testid={`task-reviewing-${task.id}`}><ProfileNameLink name={people.reviewer} className="aw-profile-link-quiet" /></span>
            </Field>
          )}

          {task.build_id && (
            <Field label="Build">
              <span className="truncate block" data-testid={`task-build-${task.id}`}>
                {task.level ? `${task.level[0]!.toUpperCase()}${task.level.slice(1)}` : 'In a build'}
                {task.builder ? <> · builder @<ProfileNameLink name={task.builder} className="aw-profile-link-quiet" /></> : null}
                {task.checker ? <> · checker @<ProfileNameLink name={task.checker} className="aw-profile-link-quiet" /></> : null}
              </span>
            </Field>
          )}
        </div>
        </div>

        {/* Who moved it, when, and under what policy (F203). Below the task's own fields because
            it answers a question asked after reading them, and above the neglect policy because
            that is a setting rather than a record. */}

        <TaskTransitionHistory taskId={task.id} open />

        {/* How this task's neglect is answered. Here, on the task, rather than in a settings
            screen, because it is a routing decision about this work — the cheap agent does it,
            the expensive one picks up what the cheap one dropped — and a policy that can only
            be set through an API is a policy nobody sets. */}
        <div>
          <p className="text-[11px] font-semibold uppercase tracking-wide mb-1.5" style={{ color: 'var(--text-3)' }}>
            If a run ends without moving this
          </p>
          <div className="flex flex-wrap items-center gap-1.5">
            {(Object.keys(DIVERGENCE_POLICY_LABELS) as DivergencePolicy[]).map((option) => {
              const active = policy === option
              return (
                <button
                  key={option}
                  data-testid={`task-policy-${option}-${task.id}`}
                  aria-pressed={active}
                  onClick={() => {
                    if (active) return
                    setRefusal(null)
                    setHandling.mutate(
                      { id: task.id, divergence_policy: option },
                      {
                        onError: (error: unknown) =>
                          setRefusal(readableApiError(error, 'The Hub refused that setting.')),
                      },
                    )
                  }}
                  className="text-[11px] px-2 py-1 rounded transition-colors"
                  style={{
                    background: active
                      ? 'color-mix(in srgb, var(--blue) 14%, transparent)'
                      : 'var(--surface-3)',
                    border: `1px solid ${
                      active ? 'color-mix(in srgb, var(--blue) 35%, transparent)' : 'var(--border)'
                    }`,
                    color: active ? 'var(--blue)' : 'var(--text-2)',
                    fontWeight: active ? 600 : 500,
                  }}
                >
                  {DIVERGENCE_POLICY_LABELS[option]}
                </button>
              )
            })}
          </div>

          {/* Only where it means something. Offering an escalation target under "Tell me"
              would suggest it does something, and it does not. */}
          {policy === 'escalate' && (
            <div className="mt-2">
              <label
                className="text-[11px] block mb-1"
                style={{ color: 'var(--text-3)' }}
                htmlFor={`escalation-agent-${task.id}`}
              >
                Hand it to
              </label>
              <select
                id={`escalation-agent-${task.id}`}
                data-testid={`task-escalation-agent-${task.id}`}
                value={task.escalation_agent ?? ''}
                onChange={(e) => {
                  setRefusal(null)
                  setHandling.mutate(
                    { id: task.id, escalation_agent: e.target.value || null },
                    {
                      onError: (error: unknown) =>
                        setRefusal(readableApiError(error, 'The Hub refused that setting.')),
                    },
                  )
                }}
                className="text-xs w-full p-1.5 rounded"
                style={{ background: 'var(--surface-3)', border: '1px solid var(--border)', color: 'var(--text)' }}
              >
                <option value="">Nobody — just tell me</option>
                {agentNames.map((name) => (
                  <option key={name} value={name}>
                    {name}
                  </option>
                ))}
              </select>
              {!task.escalation_agent && (
                <p className="text-[11px] mt-1" style={{ color: 'var(--text-3)' }}>
                  With nobody named, this behaves the same as “Tell me”.
                </p>
              )}
            </div>
          )}
        </div>
        </>
        )}
      </div>
      </div>
    </div>
  )
}
