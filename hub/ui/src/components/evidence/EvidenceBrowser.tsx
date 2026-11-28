import { useMemo, useState, type CSSProperties } from 'react'
import { Icon } from '@/components/common/Icon'
import { StatePill } from '@/components/common/StatePill'
import { Expander } from '@/components/common/Expander'
import { EvidenceProof, EvidenceReviews } from '@/components/evidence/EvidenceProof'
import {
  forEarlierWording,
  useEvidenceDetail,
  useEvidencePages,
  useEvidenceReviews,
  useSpecList,
  type EvidencePiece,
  type EvidenceSummary,
} from '@/api/spec'
import { useTasks } from '@/api/tasks'
import { evidenceTone, statusTone } from '@/lib/storyTones'
import { hubDate } from '@/lib/hubTime'
import { RequirementLink } from '@/components/spec/RequirementLink'
import { LoadingThread } from '@/components/common/LoadingThread'

/**
 * Every piece of evidence in the project, in one place (slice evidence-browser).
 *
 * Agents record evidence and the reviewing agent's verdict decides it (vis-D1, vis-D4); this is
 * where the operator inspects what was decided, after the fact. Filter by state, agent or search,
 * group by requirement or by task, and open any piece into its proof. `focus` (a task id or a
 * requirement identifier, from the URL) narrows it to what a link elsewhere meant.
 */

/** A list row as the piece the rows draw: what the page carries, and the rest once it is opened. */
function fromSummary(row: EvidenceSummary, titles: Map<string, string>): EvidencePiece {
  return {
    id: row.id,
    summary: row.summary,
    kind: row.kind,
    locator: null,
    actor_kind: row.actor_kind,
    actor: row.actor,
    run_id: null,
    task_id: row.task_id,
    review_state: row.review_state,
    for_current_wording: row.for_current_wording,
    latest_review: null,
    produced_at: row.produced_at,
    footprint: null,
    requirement_id: row.requirement_id ?? undefined,
    requirement: row.identifier
      ? {
          identifier: row.identifier,
          statement: null,
          document: row.document
            ? { path: row.document, title: titles.get(row.document) ?? row.document }
            : null,
        }
      : null,
  }
}

type StateFilter = 'all' | 'awaiting' | 'accepted' | 'rejected' | 'held' | 'earlier'

/** Which chip a piece counts under. One recorded for an earlier wording is its own state (F691):
 *  its verdict is about words the requirement no longer says, so it is not "accepted" evidence. */
function stateOf(piece: EvidencePiece): StateFilter {
  return forEarlierWording(piece) ? 'earlier' : (piece.review_state as StateFilter)
}

/** What a focus names: a task (`task-…`), a requirement by its durable id (`spreq-…`, what links
 *  send, since `FR-n` repeats in every document), or a bare identifier (an older link). */
function matchesFocus(piece: EvidencePiece, focus: string): boolean {
  if (focus.startsWith('task-')) return piece.task_id === focus
  if (focus.startsWith('spreq-')) return piece.requirement_id === focus
  return piece.requirement?.identifier === focus
}

function requirementKey(piece: EvidencePiece): string {
  return piece.requirement_id ?? piece.requirement?.identifier ?? '—'
}
type Grouping = 'requirement' | 'task'

const STATE_LABEL: Record<StateFilter, string> = {
  all: 'All',
  awaiting: 'Waiting',
  accepted: 'Accepted',
  rejected: 'Rejected',
  // K: not named as failing when its task was sent back; recorded again at the next commit.
  held: 'Held',
  earlier: 'Earlier wording',
}

function relative(value: string): string {
  const seconds = Math.round((Date.now() - hubDate(value).getTime()) / 1000)
  if (seconds < 45) return 'just now'
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`
  return hubDate(value).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

function PieceRow({
  piece,
  index,
  taskTitle,
  onOpenTask,
  showRequirement,
}: {
  piece: EvidencePiece
  index: number
  taskTitle: string | null
  onOpenTask: (taskId: string) => void
  /** False when the group already names the requirement, so the row does not repeat it. */
  showRequirement: boolean
}) {
  const [open, setOpen] = useState(false)
  const history = useEvidenceReviews(piece.id, open)
  const detail = useEvidenceDetail(piece.id, open)
  const full = detail.data ?? piece
  const reviews = (history.data?.reviews ?? []).map((review) => ({
    decision: review.decision,
    actor_kind: review.actor_kind,
    actor: review.actor,
    reason: review.reason,
    at: review.created_at,
  }))
  const latest = full.latest_review
  return (
    <li
      className="aw-evidence-row"
      style={{ '--i': index } as CSSProperties}
      data-testid={`evidence-row-${piece.id}`}
      data-open={open ? 'true' : 'false'}
    >
      <button
        type="button"
        className="aw-evidence-head"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
        data-testid={`evidence-row-toggle-${piece.id}`}
      >
        <Icon name="chevron_right" size={13} aria-hidden="true" />
        {showRequirement ? (
          <span className="aw-evidence-req">{piece.requirement?.identifier ?? '—'}</span>
        ) : (
          <span aria-hidden="true" />
        )}
        <span className="aw-evidence-summary">{piece.summary || piece.locator || 'No summary'}</span>
        <span className="aw-evidence-tags">
          {piece.covers === 'partial' ? <StatePill tone="amber">partial</StatePill> : null}
          {piece.superseded_by ? <span className="aw-tl-meta">replaced</span> : null}
          {forEarlierWording(piece) ? (
            <StatePill
              key={`earlier-${piece.review_state}`}
              tone="neutral"
              title="Recorded for an earlier wording of the requirement, so it does not count for what it says now"
              testId={`evidence-row-earlier-${piece.id}`}
            >
              {piece.review_state === 'awaiting' ? 'waiting' : piece.review_state} · earlier wording
            </StatePill>
          ) : (
            <StatePill key={piece.review_state} tone={evidenceTone(piece.review_state)}>
              {piece.review_state === 'awaiting' ? 'waiting' : piece.review_state}
            </StatePill>
          )}
        </span>
      </button>
      <div className="aw-evidence-meta aw-tl-meta">
        {piece.actor_kind === 'operator' ? 'you' : piece.actor} · {relative(piece.produced_at)}
        {piece.task_id ? (
          <>
            {' · '}
            <button
              type="button"
              className="aw-inline-link"
              onClick={() => onOpenTask(piece.task_id as string)}
              data-testid={`evidence-row-task-${piece.id}`}
            >
              {taskTitle ?? piece.task_id}
            </button>
          </>
        ) : null}
        {!open && latest ? (
          <>
            {' · '}
            {latest.decision === 'accepted' || latest.decision === 'held' ? latest.decision : 'rejected'} by{' '}
            {latest.actor_kind === 'operator' ? 'you' : latest.actor}
          </>
        ) : null}
      </div>
      <Expander open={open}>
        <div className="aw-evidence-body">
          {history.isError ? (
            <p className="aw-tl-meta">This piece’s review history could not be read.</p>
          ) : null}
          <EvidenceReviews reviews={reviews} />
          {detail.isError ? (
            <p className="aw-tl-meta">This piece’s proof could not be read.</p>
          ) : detail.data ? (
            <EvidenceProof piece={detail.data} open={open} />
          ) : (
            <LoadingThread label="Loading proof" />
          )}
        </div>
      </Expander>
    </li>
  )
}

export function EvidenceBrowser({
  focus,
  onFocus,
  onOpenTask,
}: {
  focus: string | null
  onFocus: (focus: string | null) => void
  onOpenTask: (taskId: string) => void
}) {
  const [documentFilter, setDocumentFilter] = useState('')
  const { data: specList, isError: specsError } = useSpecList()
  const { data, isLoading, isError, hasNextPage, fetchNextPage, isFetchingNextPage } =
    useEvidencePages(documentFilter || null, true, {
      task: focus?.startsWith('task-') ? focus : undefined,
      requirement: focus?.startsWith('spreq-') ? focus : undefined,
    })
  const { data: taskPage, error: tasksError } = useTasks()
  const [state, setState] = useState<StateFilter>('all')
  const [grouping, setGrouping] = useState<Grouping>(focus?.startsWith('task-') ? 'task' : 'requirement')
  const [agent, setAgent] = useState('')
  const [query, setQuery] = useState('')

  const tasks = useMemo(
    () => new Map((taskPage?.tasks ?? []).map((task) => [task.id, task])),
    [taskPage],
  )
  const documents = useMemo(
    () => (specList?.specs ?? []).map((spec) => ({ path: spec.path, title: spec.title ?? spec.path })),
    [specList],
  )
  const pieces = useMemo(() => {
    const titles = new Map(documents.map((doc) => [doc.path, doc.title]))
    return (data?.pages ?? []).flatMap((page) => page.evidence).map((row) => fromSummary(row, titles))
  }, [data, documents])
  const total = data?.pages[0]?.total ?? 0
  const agents = useMemo(
    () => [...new Set(pieces.map((p) => (p.actor_kind === 'operator' ? 'you' : p.actor)))].sort(),
    [pieces],
  )
  const focused = useMemo(
    () =>
      focus
        ? pieces.filter((p) => matchesFocus(p, focus))
        : pieces,
    [pieces, focus],
  )
  const counts = useMemo(() => {
    const result: Record<StateFilter, number> = {
      all: focused.length,
      awaiting: 0,
      accepted: 0,
      rejected: 0,
      held: 0,
      earlier: 0,
    }
    for (const piece of focused) {
      const key = stateOf(piece)
      if (key in result) result[key] += 1
    }
    return result
  }, [focused])
  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase()
    return focused.filter((p) => {
      if (state !== 'all' && stateOf(p) !== state) return false
      if (agent && (p.actor_kind === 'operator' ? 'you' : p.actor) !== agent) return false
      if (!needle) return true
      return [p.summary, p.locator, p.requirement?.identifier, p.requirement?.statement, p.command]
        .filter(Boolean)
        .some((field) => (field as string).toLowerCase().includes(needle))
    })
  }, [focused, state, agent, query])
  // Newest first within each group, groups ordered by their newest piece: what changed last reads
  // first. The route returns newest first, which is the order kept.
  const groups = useMemo(() => {
    const byKey = new Map<string, EvidencePiece[]>()
    for (const piece of visible) {
      const key = grouping === 'task' ? piece.task_id ?? '—' : requirementKey(piece)
      const list = byKey.get(key) ?? []
      list.push(piece)
      byKey.set(key, list)
    }
    return [...byKey.entries()]
  }, [visible, grouping])

  const focusedRequirement = focus && !focus.startsWith('task-') ? focused[0]?.requirement : null
  const focusLabel = focus
    ? focus.startsWith('task-')
      ? tasks.get(focus)?.title ?? focus
      : focusedRequirement
        ? `${focusedRequirement.identifier}${focusedRequirement.document?.title ? ` · ${focusedRequirement.document.title}` : ''}`
        : focus
    : null
  let rowIndex = 0

  return (
    <div className="aw-evidence-page" data-testid="evidence-browser">
      <header className="aw-evidence-header">
        <div className="grid gap-1">
          <h1 className="text-[18px] font-semibold" style={{ color: 'var(--text)' }}>
            Evidence
          </h1>
          <p className="text-[12.5px]" style={{ color: 'var(--text-2)' }}>
            What profiles recorded to show each requirement is met, and how the reviewing profile decided it.
          </p>
        </div>
        {focusLabel ? (
          <button
            type="button"
            className="aw-focus-chip"
            onClick={() => onFocus(null)}
            data-testid="evidence-focus"
            title="Show all evidence"
          >
            <span>{focusLabel}</span>
            <Icon name="close" size={12} aria-hidden="true" />
          </button>
        ) : null}
      </header>

      <div className="aw-evidence-toolbar">
        <div className="aw-filter-chips" role="group" aria-label="Filter by state">
          {(Object.keys(STATE_LABEL) as StateFilter[]).map((key) => (
            <button
              key={key}
              type="button"
              aria-pressed={state === key}
              onClick={() => setState(key)}
              className={`aw-filter-chip tone-${
                key === 'all' || key === 'earlier' ? 'neutral' : evidenceTone(key)
              }`}
              data-testid={`evidence-filter-${key}`}
            >
              {STATE_LABEL[key]} <span className="aw-filter-count">{counts[key]}</span>
            </button>
          ))}
        </div>
        <div className="aw-evidence-controls">
          <label className="aw-search">
            <Icon name="search" size={13} aria-hidden="true" />
            <input
              id="evidence-search"
              type="search"
              placeholder="Search summaries, commands, requirements"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              data-testid="evidence-search"
            />
          </label>
          <select
            id="evidence-document"
            aria-label="Filter by specification"
            value={documentFilter}
            onChange={(event) => setDocumentFilter(event.target.value)}
            className="aw-select"
            data-testid="evidence-document"
          >
            <option value="">Every specification</option>
            {documents.map((doc) => (
              <option key={doc.path} value={doc.path}>
                {doc.title}
              </option>
            ))}
          </select>
          <select
            id="evidence-agent"
            aria-label="Filter by profile"
            value={agent}
            onChange={(event) => setAgent(event.target.value)}
            className="aw-select"
            data-testid="evidence-agent"
          >
            <option value="">Every profile</option>
            {agents.map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
          <div className="aw-segmented aw-segmented-small" role="group" aria-label="Group by">
            <span
              className="aw-segmented-thumb"
              aria-hidden="true"
              style={{
                width: 'calc(50% - 2px)',
                transform: `translateX(${grouping === 'task' ? 100 : 0}%)`,
              }}
            />
            <button type="button" aria-pressed={grouping === 'requirement'} onClick={() => setGrouping('requirement')}>
              Requirement
            </button>
            <button type="button" aria-pressed={grouping === 'task'} onClick={() => setGrouping('task')} data-testid="evidence-group-task">
              Task
            </button>
          </div>
        </div>
      </div>

      {specsError ? (
        <p className="aw-tl-meta">Specification names could not be read, so the filter lists none.</p>
      ) : null}
      {tasksError ? (
        <p className="aw-tl-meta">Task names could not be read, so tasks are shown by id.</p>
      ) : null}
      {isLoading ? (
        <LoadingThread label="Loading evidence" />
      ) : isError ? (
        <p className="aw-callout tone-red">The Hub did not answer for this project’s evidence. Try again in a moment.</p>
      ) : groups.length === 0 ? (
        <div className="aw-evidence-empty" data-testid="evidence-empty">
          <Icon name="fact_check" size={22} aria-hidden="true" />
          <p>
            {pieces.length === 0
              ? 'No evidence yet. It appears here as profiles record what demonstrates each requirement.'
              : 'Nothing matches these filters.'}
          </p>
          {hasNextPage ? (
            <button
              type="button"
              className="aw-inline-link"
              disabled={isFetchingNextPage}
              onClick={() => void fetchNextPage()}
              data-testid="evidence-more"
            >
              {isFetchingNextPage ? 'Loading…' : 'Show older evidence'}
            </button>
          ) : null}
        </div>
      ) : (
        <div className="grid gap-6">
          {groups.map(([key, list]) => {
            const task = grouping === 'task' ? tasks.get(key) : undefined
            const requirement = grouping === 'requirement' ? list[0]?.requirement : null
            const statement = requirement?.statement ?? null
            return (
              <section key={key} className="aw-evidence-group" data-testid={`evidence-group-${key}`}>
                <div className="aw-evidence-group-head">
                  {grouping === 'requirement' ? (
                    <>
                      <span className="aw-evidence-req">{requirement?.identifier ?? '—'}</span>
                      {statement ? <span className="aw-evidence-statement">{statement}</span> : null}
                      {requirement?.document?.title ? (
                        <span className="aw-tl-meta" title={requirement.document.path}>
                          {requirement.document.title}
                        </span>
                      ) : null}
                      {requirement?.document?.path ? (
                        <RequirementLink
                          document={requirement.document.path}
                          identifier={requirement.identifier}
                          testId={`evidence-group-history-${key}`}
                        />
                      ) : null}
                    </>
                  ) : (
                    <>
                      <button type="button" className="aw-inline-link aw-group-title" onClick={() => task && onOpenTask(task.id)}>
                        {task?.title ?? key}
                      </button>
                      {task ? <StatePill tone={statusTone(task.status)}>{task.status.replace(/_/g, ' ')}</StatePill> : null}
                    </>
                  )}
                  <span className="aw-tl-meta" style={{ marginLeft: 'auto' }}>
                    {list.length} {list.length === 1 ? 'piece' : 'pieces'}
                  </span>
                </div>
                <ol className="aw-evidence-list">
                  {list.map((piece) => (
                    <PieceRow
                      key={piece.id}
                      piece={piece}
                      index={rowIndex++}
                      taskTitle={piece.task_id ? tasks.get(piece.task_id)?.title ?? null : null}
                      onOpenTask={onOpenTask}
                      showRequirement={grouping === 'task'}
                    />
                  ))}
                </ol>
              </section>
            )
          })}
          {hasNextPage ? (
            <div className="grid gap-1 justify-items-start">
              <span className="aw-tl-meta">
                Showing {pieces.length} of {total}; counts and agents cover what is loaded
              </span>
              <button
                type="button"
                className="aw-inline-link"
                disabled={isFetchingNextPage}
                onClick={() => void fetchNextPage()}
                data-testid="evidence-more"
              >
                {isFetchingNextPage ? 'Loading…' : 'Show older evidence'}
              </button>
            </div>
          ) : null}
        </div>
      )}
    </div>
  )
}
