import { useEffect, useRef, useState } from 'react'
import { ProfileNameLink } from '@/components/profiles/ProfileNameLink'
import { Icon } from '@/components/common/Icon'
import { StatePill, type Tone } from '@/components/common/StatePill'
import { Timeline, TimelineItem } from '@/components/common/Timeline'
import { Expander } from '@/components/common/Expander'
import { EvidenceProof as Proof, EvidenceReviews as Reviews } from '@/components/evidence/EvidenceProof'
import { EvidenceLink } from '@/components/evidence/EvidenceLink'
import { ConversationLink } from '@/components/agents/ConversationLink'
import { TraceButton } from '@/components/traces/TraceDrawer'
import { useTaskStory, type StoryEvent, type TaskStory as Story } from '@/api/tasks'
import { hubDate } from '@/lib/hubTime'
import { useConfigStore } from '@/store/configStore'
import { openTraces } from '@/store/tracesRequestStore'
import { evidenceTone, statusTone } from '@/lib/storyTones'
import { formatAiCreditAmount, formatAiCredits } from '@/components/accounting/accountingDisplay'
import { LoadingThread } from '@/components/common/LoadingThread'
import { baseFromRemoteDetail, baseFromRemoteHead } from '@/lib/baseFromRemote'

/**
 * A task's whole story (slice task-story of the visibility roadmap): a summary that answers "is
 * this done?", then everything that happened to the task, oldest first, in the order the Hub's
 * `/story` route returns it. Evidence opens into its proof: the requirement's wording beside what
 * demonstrates it, the command and its output, the diff of the work, and every review of it.
 */

const STATUS_LABEL: Record<string, string> = {
  pending: 'pending',
  assigned: 'assigned',
  in_progress: 'in progress',
  completed: 'completed',
  under_review: 'under review',
  approved: 'approved',
  revision_needed: 'sent back',
  rejected: 'rejected',
  blocked: 'waiting on you',
}

/** How long an arrival glows (`aw-fresh` in styles/story.css runs 1.6s). */
const FRESH_MS = 1700

function money(value: number | null | undefined): string {
  if (value == null) return '—'
  if (value > 0 && value < 0.01) return '<$0.01'
  return `$${value.toFixed(2)}`
}

/** A run row's cost: dollars where its runner priced the work, Copilot's AI credits where it
 * charged them, both if it reported both; null when nothing was reported. Credits are never
 * converted to dollars. */
function spend(usd: number | null, nano: number | null): string | null {
  const credits = formatAiCredits(nano)
  if (usd == null) return credits
  return credits ? `${money(usd)} · ${credits}` : money(usd)
}

/** The summary's Cost cell: the headline on the value line, which never wraps, and its unit and
 * extras on the line under it, so `12.04` / `AI credits · 1 req` fits a narrow cell. */
function costCell(summary: Story['summary']): { value: string; sub: string | null } {
  const credits = formatAiCreditAmount(summary.ai_nano_aiu)
  const sub: string[] = []
  let value = money(summary.cost_usd)
  if (summary.cost_usd != null) {
    if (credits) sub.push(`+ ${credits} AI credits`)
  } else if (credits) {
    value = credits
    sub.push('AI credits')
  }
  if (summary.premium_requests) sub.push(`${summary.premium_requests} req`)
  return { value, sub: sub.length ? sub.join(' · ') : null }
}

function count(value: number | null | undefined): string {
  if (value == null) return ''
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M tokens`
  if (value >= 1_000) return `${Math.round(value / 1_000)}k tokens`
  return `${value} tokens`
}

function duration(seconds: number | null): string | null {
  if (seconds == null) return null
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`
}

function when(value: string | null): { label: string; exact: string } | null {
  if (!value) return null
  const date = hubDate(value)
  const seconds = Math.round((Date.now() - date.getTime()) / 1000)
  let label: string
  if (seconds < 45) label = 'just now'
  else if (seconds < 3600) label = `${Math.round(seconds / 60)}m ago`
  else if (seconds < 86400) label = `${Math.round(seconds / 3600)}h ago`
  else label = date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
  return { label, exact: date.toLocaleString() }
}

function Time({ value }: { value: string | null }) {
  const at = when(value)
  return at ? <time title={at.exact}>{at.label}</time> : null
}

function short(sha: string | null | undefined): string {
  return sha ? sha.slice(0, 8) : ''
}

function Summary({ story }: { story: Story }) {
  const { summary, task } = story
  const { accepted, rejected, awaiting } = summary.evidence
  // K: held at its commit by a send-back that did not name it as failing; counted apart from
  // rejected, which it is not.
  const held = summary.evidence.held ?? 0
  const merged = summary.merged[summary.merged.length - 1]
  const cost = costCell(summary)
  return (
    <div className="aw-story-summary" data-testid={`task-story-summary-${task.id}`}>
      <div>
        <span className="aw-story-label">State</span>
        <span>
          <StatePill key={task.status} tone={statusTone(task.status)}>
            {STATUS_LABEL[task.status] ?? task.status}
          </StatePill>
        </span>
      </div>
      <div>
        <span className="aw-story-label">Cost</span>
        <span className="aw-story-value" title={count(summary.tokens) || undefined}>
          {cost.value}
        </span>
        {cost.sub ? (
          <span className="aw-story-sub" title={cost.sub}>
            {cost.sub}
          </span>
        ) : null}
      </div>
      <div>
        <span className="aw-story-label">Runs</span>
        <span className="aw-story-value">
          {summary.runs > 0 ? (
            <button
              type="button"
              className="aw-link"
              data-testid={`task-story-runs-open-${task.id}`}
              title="Open these runs in Activity → Traces"
              onClick={() => {
                const project = useConfigStore.getState().selectedProjectId
                if (project) openTraces(project, { task: task.id, label: `task ${task.title}` })
              }}
            >
              {summary.runs}
            </button>
          ) : (
            summary.runs
          )}
        </span>
      </div>
      <div>
        <span className="aw-story-label aw-story-label-row">
          Evidence
          {accepted + awaiting + rejected + held > 0 ? (
            <EvidenceLink focus={task.id} testId={`task-story-evidence-open-${task.id}`}>
              See all
            </EvidenceLink>
          ) : null}
        </span>
        <span className="aw-counts">
          {accepted + awaiting + rejected + held === 0 ? <small className="aw-tl-meta">none yet</small> : null}
          {accepted ? <span className="tone-green">{accepted} accepted</span> : null}
          {awaiting ? <span className="tone-amber">{awaiting} waiting</span> : null}
          {rejected ? <span className="tone-red">{rejected} rejected</span> : null}
          {held ? (
            <span className="tone-neutral" title="Not named as failing when the task was sent back; recorded again at the next commit">
              {held} held
            </span>
          ) : null}
        </span>
      </div>
      <div>
        <span className="aw-story-label">Merged</span>
        <span className="aw-story-value" title={merged ?? undefined}>
          {merged ? short(merged) : <small>not yet</small>}
        </span>
      </div>
    </div>
  )
}

function EvidenceItem({
  event,
  index,
  fresh,
}: {
  event: Extract<StoryEvent, { kind: 'evidence' }>
  index: number
  fresh: boolean
}) {
  const [open, setOpen] = useState(false)
  const piece = event.evidence
  const proofId = `proof-${piece.id}`
  return (
    <TimelineItem
      tone="purple"
      icon="fact_check"
      index={index}
      fresh={fresh}
      testId={`story-event-${event.id}`}
      head={
        <>
          <span>
            Evidence for <code>{piece.requirement?.identifier ?? 'a requirement'}</code>
          </span>
          <StatePill key={piece.review_state} tone={evidenceTone(piece.review_state)}>
            {piece.review_state}
          </StatePill>
          {piece.superseded_by ? <span className="aw-tl-meta">replaced by a later piece</span> : null}
        </>
      }
      meta={
        <>
          {piece.actor_kind === 'operator' ? 'you' : piece.actor} · <Time value={event.at} />
        </>
      }
    >
      {piece.summary ? (
        <p className="aw-story-clamp text-[12.5px] leading-relaxed" style={{ color: 'var(--text-2)' }} title={piece.summary}>
          {piece.summary}
        </p>
      ) : null}
      <Reviews reviews={event.reviews} />
      <div>
        <button
          type="button"
          className="aw-link"
          aria-expanded={open}
          aria-controls={proofId}
          onClick={() => setOpen((value) => !value)}
          data-testid={`evidence-proof-toggle-${piece.id}`}
        >
          <Icon name="chevron_right" size={12} aria-hidden="true" />
          {open ? 'Hide the proof' : 'Show the proof'}
        </button>
      </div>
      <Expander open={open} id={proofId}>
        <Proof piece={piece} open={open} />
      </Expander>
    </TimelineItem>
  )
}

/** Where each of the story's runs happened, so a transition a run made can link to it. */
type RunPlaces = Map<string, { agent: string; conversation_id: string }>

function renderEvent(event: StoryEvent, index: number, fresh: boolean, runs: RunPlaces) {
  const common = { index, fresh, testId: `story-event-${event.id}` }
  switch (event.kind) {
    case 'created':
      return (
        <TimelineItem
          key={`created-${event.id}`}
          {...common}
          tone="neutral"
          icon="add"
          head={<span>Created{event.by ? <> by <strong>{event.by}</strong></> : null}</span>}
          meta={<Time value={event.at} />}
        />
      )
    case 'transition': {
      const who =
        event.origin === 'job'
          ? event.job
            ? `${event.job_kind === 'flow' ? 'Flow' : 'Loop'} ${event.job}`
            : 'A scheduled job'
          : event.origin === 'checks'
            ? // The project's checks returned work their run failed (operator's authority, not act).
              'The project’s checks'
            : event.actor_kind === 'operator'
              ? 'You'
              : event.actor ?? 'A run'
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone={statusTone(event.to)}
          icon="arrow_forward"
          head={
            <>
              <strong>{who}</strong>
              <Icon name="arrow_forward" size={11} aria-label={event.origin === 'runtime' ? 'was moved to' : 'moved it to'} />
              <span title={`from ${STATUS_LABEL[event.from] ?? event.from}`}>
                <StatePill tone={statusTone(event.to)}>{STATUS_LABEL[event.to] ?? event.to}</StatePill>
              </span>
            </>
          }
          meta={
            <>
              <Time value={event.at} />
              {event.run_id && runs.get(event.run_id) ? (
                <>
                  {' · '}
                  <ConversationLink
                    agent={runs.get(event.run_id)!.agent}
                    conversationId={runs.get(event.run_id)!.conversation_id}
                    testId={`story-transition-run-${event.id}`}
                  >
                    thread
                  </ConversationLink>
                </>
              ) : null}
            </>
          }
        >
          {event.override_reason ? (
            event.override_by === 'hub' ? (
              <div className="aw-callout tone-blue" data-testid={`story-override-${event.id}`} data-override-by="hub">
                <strong>Approved by the Hub over failures that were not this task's.</strong> {event.override_reason}
              </div>
            ) : (
              <div className="aw-callout tone-amber" data-testid={`story-override-${event.id}`} data-override-by="operator">
                <strong>Approved over failing checks.</strong> {event.override_reason}
              </div>
            )
          ) : null}
        </TimelineItem>
      )
    }
    case 'run': {
      const running = event.status === 'running'
      const failed = ['failed', 'interrupted', 'stopped'].includes(event.status)
      const parts = [event.model, duration(event.duration_seconds)].filter(Boolean)
      const cost = spend(event.cost_usd, event.ai_nano_aiu)
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone={failed ? 'red' : 'blue'}
          icon="smart_toy"
          live={running}
          head={
            <span>
              <strong><ProfileNameLink name={event.agent} className="aw-profile-link-quiet" /></strong>
              {running ? ' is working' : ''}
            </span>
          }
          aside={cost ? <span title={count(event.tokens) || undefined}>{cost}</span> : undefined}
          meta={
            <>
              {parts.length ? `${parts.join(' · ')} · ` : ''}
              {failed ? `${event.status} · ` : ''}
              <Time value={event.at} />
              {event.conversation_id ? (
                <>
                  {' · '}
                  <ConversationLink
                    agent={event.agent}
                    conversationId={event.conversation_id}
                    testId={`story-run-conversation-${event.id}`}
                  >
                    thread
                  </ConversationLink>
                </>
              ) : null}
              {/* A run event's id is the run's own id (`task_story.py`), which is what a trace
                  is keyed by. */}
              {' · '}
              <TraceButton runId={event.id} label="trace" testId={`story-run-trace-${event.id}`} />
            </>
          }
        >
          {event.error ? <div className="aw-callout tone-red">{event.error}</div> : null}
        </TimelineItem>
      )
    }
    case 'evidence':
      return <EvidenceItem key={event.id} event={event} index={index} fresh={fresh} />
    case 'check': {
      const cannot = event.results.filter((r) => r.outcome === 'could_not_run')
      const failing = event.results.filter(
        (r) => r.outcome !== 'could_not_run' && !r.skipped && (r.passed === false || (r.exit_code ?? 0) !== 0),
      )
      // A check that could not run is its own state: not the work's failure, never a pass.
      const onlyCouldNotRun = cannot.length > 0 && failing.length === 0
      const tone: Tone = onlyCouldNotRun
        ? 'amber'
        : event.state === 'passed'
          ? 'green'
          : event.state === 'failed'
            ? 'red'
            : event.state === 'running'
              ? 'blue'
              : 'amber'
      const skipped = event.results.filter((r) => r.skipped)
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone={tone}
          icon="task_alt"
          live={event.state === 'running'}
          head={<span>{onlyCouldNotRun ? 'Checks could not run' : `Checks ${event.state}`}</span>}
          meta={<Time value={event.at} />}
        >
          {cannot.length ? (
            <div className="aw-callout tone-amber">
              {cannot.map((r) => `${r.name ?? r.command} could not run${r.missing_program ? `: ${r.missing_program} was not found` : ''}`).join('; ')}
            </div>
          ) : null}
          {failing.length ? (
            <div className="aw-callout tone-red">
              {failing.map((r) => r.name ?? r.command).filter(Boolean).join(', ')}
            </div>
          ) : null}
          {skipped.length ? (
            <div className="aw-callout">
              {skipped.map((r) => r.name ?? r.command).filter(Boolean).join(', ')} skipped (no matching changes)
            </div>
          ) : null}
          {event.error ? <div className="aw-callout tone-amber">{event.error}</div> : null}
        </TimelineItem>
      )
    }
    case 'integration': {
      const merged = event.outcome === 'merged'
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone={merged ? 'green' : 'amber'}
          icon="call_split"
          head={
            <span>
              {merged ? (
                <>
                  <strong>Merged</strong> into {event.target_branch ?? 'main'}
                </>
              ) : (
                <>
                  <strong>Not merged</strong>
                  {event.outcome !== 'skipped' ? ` (${event.outcome})` : ''}
                </>
              )}
            </span>
          }
          meta={
            <>
              {event.commit_sha ? `${short(event.commit_sha)} · ` : ''}
              {event.source_branch ? `${event.source_branch} · ` : ''}
              <Time value={event.at} />
            </>
          }
        >
          {!merged && event.reason ? <div className="aw-callout tone-amber">{event.reason}</div> : null}
        </TimelineItem>
      )
    }
    case 'divergence':
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone="amber"
          icon="warning"
          head={
            <span>
              <strong>{event.agent}</strong>’s turn ended with the task still{' '}
              {STATUS_LABEL[event.task_status_at_end] ?? event.task_status_at_end}
            </span>
          }
          meta={
            <>
              {event.outcome}
              {event.resolved_at ? ' · resolved' : ''} · <Time value={event.at} />
            </>
          }
        />
      )
    case 'question':
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone="amber"
          icon="help_circle"
          head={
            <span>
              <strong>{event.agent}</strong> asked you
            </span>
          }
          meta={<Time value={event.at} />}
        >
          <div className="aw-callout tone-amber">
            {event.question}
            {event.answered && event.answer ? (
              <>
                <br />
                <strong>You answered:</strong> {event.answer}
              </>
            ) : event.declined ? (
              <>
                <br />
                <strong>You declined.</strong>
              </>
            ) : null}
          </div>
        </TimelineItem>
      )
    case 'turn': {
      const what = event.review ? 'review' : 'turn'
      const head =
        event.state === 'abandoned'
          ? `’s ${what} was given up`
          : event.state === 'withdrawn'
            ? `’s ${what} was withdrawn`
            : event.state === 'delivered'
              ? `’s ${what} was refused before it ran`
              : `’s ${what} is held`
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone="amber"
          icon="warning"
          head={
            <span>
              <strong>{event.agent}</strong>
              {head}
            </span>
          }
          meta={
            <>
              queued <Time value={event.at} />
              {event.attempts > 0 ? ` · ${event.attempts} ${event.attempts === 1 ? 'attempt' : 'attempts'}` : ''}
            </>
          }
        >
          {event.refusal || event.ended_reason ? (
            <div className="aw-callout tone-amber">{event.ended_reason ?? event.refusal}</div>
          ) : null}
        </TimelineItem>
      )
    }
    case 'workspace':
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone="amber"
          icon="warning"
          head={<span>The task’s checkout could not be released</span>}
          meta={<Time value={event.at} />}
        >
          {event.reason ? <div className="aw-callout tone-amber">{event.reason}</div> : null}
        </TimelineItem>
      )
    case 'review_unstaffed':
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone="amber"
          icon="warning"
          head={<span>Nobody could be found to review this</span>}
          meta={<Time value={event.at} />}
        >
          {event.reason ? <div className="aw-callout tone-amber">{event.reason}</div> : null}
        </TimelineItem>
      )
    case 'review_staffed':
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone="neutral"
          icon="person_add"
          head={
            <span>
              {event.declared ? (
                <>
                  {event.reviewer ? <ProfileNameLink name={event.reviewer} className="aw-profile-link-quiet" /> : 'A profile'} reviews it, as its named checker
                </>
              ) : (
                <>
                  The Hub picked {event.reviewer ? <ProfileNameLink name={event.reviewer} className="aw-profile-link-quiet" /> : 'a profile'} to review it: nobody was declared
                </>
              )}
            </span>
          }
          meta={<Time value={event.at} />}
        >
          {event.reason ? <div>{event.reason}</div> : null}
        </TimelineItem>
      )
    case 'base_from_remote':
      return (
        <TimelineItem
          key={event.id}
          {...common}
          tone="amber"
          icon="call_split"
          head={<span>{baseFromRemoteHead(event)}</span>}
          meta={<Time value={event.at} />}
        >
          <div>{baseFromRemoteDetail(event)}</div>
        </TimelineItem>
      )
  }
}

/** How many routine steps in a row fold into one row that opens. */
const FOLD_AT = 4
const ROUTINE_MOVES: ReadonlySet<string> = new Set(['pending', 'assigned', 'in_progress', 'under_review'])

/** A step that went as expected and needs no reading to follow the task: a hand-off, a claim, a run
 *  that ended normally, evidence not rejected, checks that passed. Milestones (created, completed,
 *  approved, sent back, landed or not, closed), every failure and anything waiting on the operator
 *  are never routine, so folding can hide only what went as expected
 *  (`task-card-and-story-redesign`, FR-6; the milestone list is the spec's open question). */
function isRoutine(event: StoryEvent): boolean {
  switch (event.kind) {
    case 'transition':
      return ROUTINE_MOVES.has(event.to) && !event.override_reason
    case 'run':
      return !['failed', 'interrupted', 'stopped', 'running'].includes(event.status) && !event.error
    case 'evidence':
      return event.evidence.review_state !== 'rejected'
    case 'check':
      return event.state === 'passed'
    default:
      return false
  }
}

function actorOf(event: StoryEvent): string | null {
  switch (event.kind) {
    case 'run':
      return event.agent
    case 'transition':
      return event.actor_kind === 'operator' ? 'you' : event.actor
    case 'evidence':
      return event.evidence.actor_kind === 'operator' ? 'you' : event.evidence.actor
    default:
      return null
  }
}

/** The story's events as rows and folds, in the route's order. */
function groupRoutine(events: StoryEvent[]): Array<{ fold: false; event: StoryEvent; index: number } | { fold: true; id: string; events: Array<{ event: StoryEvent; index: number }> }> {
  const out: Array<{ fold: false; event: StoryEvent; index: number } | { fold: true; id: string; events: Array<{ event: StoryEvent; index: number }> }> = []
  let run: Array<{ event: StoryEvent; index: number }> = []
  const flush = () => {
    if (run.length >= FOLD_AT) out.push({ fold: true, id: `fold-${run[0].event.kind}-${run[0].event.id}`, events: run })
    else for (const item of run) out.push({ fold: false, ...item })
    run = []
  }
  events.forEach((event, index) => {
    if (isRoutine(event)) {
      run.push({ event, index })
      return
    }
    flush()
    out.push({ fold: false, event, index })
  })
  flush()
  return out
}

function FoldedSteps({ id, count, actors, from, to, index, onOpen, events }: { id: string; count: number; actors: string[]; from: string | null; to: string | null; index: number; onOpen: () => void; events: StoryEvent[] }) {
  // Folding hides the rows, never their links: each run's trace and conversation stay reachable.
  const runs = events.filter((event): event is Extract<StoryEvent, { kind: 'run' }> => event.kind === 'run')
  return (
    <TimelineItem
      tone="neutral"
      icon="more_horiz"
      index={index}
      testId={`story-fold-${id}`}
      head={
        <button type="button" className="aw-link" aria-expanded={false} onClick={onOpen} data-testid={`story-fold-open-${id}`}>
          {count} routine steps
        </button>
      }
      meta={
        <>
          {actors.length ? `${actors.slice(0, 3).join(', ')}${actors.length > 3 ? '…' : ''} · ` : ''}
          <Time value={from} />
          {to && to !== from ? (
            <>
              {' – '}
              <Time value={to} />
            </>
          ) : null}
        </>
      }
    >
      {runs.length ? (
        <div className="aw-tl-meta" style={{ display: 'flex', flexWrap: 'wrap', gap: '2px 10px' }}>
          {runs.map((run) => (
            <span key={run.id}>
              {run.agent}
              {run.conversation_id ? (
                <>
                  {' · '}
                  <ConversationLink agent={run.agent} conversationId={run.conversation_id} testId={`story-run-conversation-${run.id}`}>
                    thread
                  </ConversationLink>
                </>
              ) : null}
              {' · '}
              <TraceButton runId={run.id} label="trace" testId={`story-run-trace-${run.id}`} />
            </span>
          ))}
        </div>
      ) : null}
    </TimelineItem>
  )
}

function Loading() {
  return (
    <LoadingThread label="Loading the story" />
  )
}

export function TaskStory({ taskId }: { taskId: string }) {
  const { data, isLoading, isError } = useTaskStory(taskId, true)
  // Events seen on the first render stay quiet; one that arrives later glows once. Its arrival
  // time is kept, so a refetch inside the glow (a run's events come in bursts) does not cut it off.
  const arrived = useRef<Map<string, number> | null>(null)
  const [unfolded, setUnfolded] = useState<ReadonlySet<string>>(new Set())
  useEffect(() => {
    arrived.current = null
    setUnfolded(new Set())
  }, [taskId])

  if (isLoading) return <Loading />
  if (isError || !data || !Array.isArray(data.events)) return null

  const now = Date.now()
  const firstRender = arrived.current === null
  const times = arrived.current ?? new Map<string, number>()
  const runs: RunPlaces = new Map()
  for (const event of data.events) {
    if (event.kind === 'run' && event.conversation_id) {
      runs.set(event.id, { agent: event.agent, conversation_id: event.conversation_id })
    }
  }
  const row = (event: StoryEvent, index: number) => {
    const key = `${event.kind}-${event.id}`
    if (!times.has(key)) times.set(key, firstRender ? 0 : now)
    const fresh = now - (times.get(key) ?? 0) < FRESH_MS
    return renderEvent(event, fresh ? 0 : index, fresh, runs)
  }
  const items = groupRoutine(data.events).flatMap((item) => {
    if (!item.fold) return [row(item.event, item.index)]
    if (unfolded.has(item.id)) return item.events.map(({ event, index }) => row(event, index))
    const actors = Array.from(new Set(item.events.map(({ event }) => actorOf(event)).filter((a): a is string => Boolean(a))))
    return [
      <FoldedSteps
        key={item.id}
        id={item.id}
        count={item.events.length}
        actors={actors}
        from={item.events[0].event.at}
        to={item.events[item.events.length - 1].event.at}
        index={item.events[0].index}
        events={item.events.map(({ event }) => event)}
        onOpen={() => setUnfolded((current) => new Set(current).add(item.id))}
      />,
    ]
  })
  arrived.current = times

  return (
    <div className="grid gap-4" data-testid={`task-story-${taskId}`}>
      <Summary story={data} />
      <Timeline testId={`task-story-events-${taskId}`}>{items}</Timeline>
    </div>
  )
}
