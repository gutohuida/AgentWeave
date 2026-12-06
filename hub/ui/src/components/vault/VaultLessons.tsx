import * as React from 'react'
import { LESSON_STATES, type LessonState, type VaultLesson, type VaultLessonBlock } from '@/api/vault'
import { Icon } from '@/components/common/Icon'
import { LoadingThread } from '@/components/common/LoadingThread'
import { StatePill, type Tone } from '@/components/common/StatePill'
import { Button } from '@/components/ui/button'
import { Segmented } from '@/components/ui/segmented'
import { formatAgo, formatDateTime, formatDay } from '@/lib/format'
import type { VaultLessonFilter } from '@/lib/navigation'
import { toast } from '@/lib/toast'
import type { VaultActionResult } from './VaultReview'

/** Lesson items in the vault library (`lessons-are-items-with-a-trigger-scope-and-life-cycle`
 *  FR-10, D10): the Lessons filter's list, with a state chip row, and the lesson as the reader shows
 *  it, with Retire. The list is the index and the reader the one detail view (P2, P5); the filter
 *  and state are in the address (P8), held by the container. */

/** The lessons as the container read them: loading, failed, or the list (newest first). */
export type LessonsData =
  | { state: 'loading' }
  | { state: 'error'; message: string; retry: () => void }
  | { state: 'ready'; lessons: VaultLesson[] }

/** Each state as a word and a tone (P21: never colour alone). */
const LESSON_STATE_WORDS: Record<LessonState, { word: string; tone: Tone; detail: string }> = {
  candidate: { word: 'Candidate', tone: 'blue', detail: 'Written from a build; not yet proven.' },
  promoted: { word: 'Promoted', tone: 'green', detail: 'Proven: profiles find it when they search.' },
  rejected: { word: 'Rejected', tone: 'red', detail: 'The challenger judged it weak.' },
  retired: { word: 'Retired', tone: 'neutral', detail: 'No longer holds.' },
}

const FILTER_WORDS: Record<VaultLessonFilter, string> = {
  all: 'All',
  candidate: 'Candidates',
  promoted: 'Promoted',
  rejected: 'Rejected',
  retired: 'Retired',
}

/** What each state's empty list says, and so what to do next (P19). */
const NONE_IN: Record<LessonState, string> = {
  candidate: 'No candidates are waiting. New lessons start here until the challenger judges them and they repeat.',
  promoted:
    'No lesson is promoted yet. A candidate is promoted when it repeats in a second build, or when a failed check it cites was later fixed.',
  rejected: 'The challenger has rejected no lesson.',
  retired: 'No lesson is retired. Retire one from its page when it no longer holds.',
}

const ORIGIN_WORDS: Record<VaultLessonBlock['origin']['kind'], string> = {
  retrospective: 'Build retrospective',
  'send-back': 'A fixed send-back',
  'one-time-pass': 'Older retrospective lessons',
}

const CLOSER_WORDS: Record<NonNullable<VaultLessonBlock['closed']>['by'], string> = {
  operator: 'the operator',
  challenger: 'the challenger',
  revalidation: 'the anchor check',
}

/** What a cited record is, in words; its id is kept for the title and the copy action (P20). */
function citationWord(id: string): string {
  if (id.startsWith('ttr-')) return 'Send-back'
  if (id.startsWith('task-')) return 'Task'
  if (id.startsWith('build-')) return 'Build'
  if (id.startsWith('chk-')) return 'Check run'
  if (id.startsWith('src-')) return 'Vault source'
  if (id.startsWith('fct-')) return 'Vault fact'
  return 'Record'
}

function reasonClassWord(value: string): string {
  const spaced = value.replace(/[-_]/g, ' ')
  return spaced.charAt(0).toUpperCase() + spaced.slice(1)
}

/** The distinct builds a lesson was recorded in, first first. */
function lessonBuilds(block: VaultLessonBlock): VaultLessonBlock['repeats'] {
  const seen = new Set<string>()
  const builds: VaultLessonBlock['repeats'] = []
  for (const repeat of block.repeats ?? []) {
    if (!repeat.build || seen.has(repeat.build)) continue
    seen.add(repeat.build)
    builds.push(repeat)
  }
  return builds
}

function Ago({ at, now }: { at: string; now: Date }) {
  return (
    <time dateTime={at} title={formatDateTime(at, now)}>
      {formatAgo(at, now)}
    </time>
  )
}

function StateChip({ state }: { state: LessonState }) {
  const word = LESSON_STATE_WORDS[state]
  return (
    <StatePill tone={word.tone} title={word.detail} testId="vault-lesson-state">
      {word.word}
    </StatePill>
  )
}

function matches(lesson: VaultLesson, query: string): boolean {
  const q = query.trim().toLowerCase()
  if (!q) return true
  const b = lesson.lesson
  return [b.rule, b.reason, ...b.trigger.paths, b.trigger.capability ?? ''].some((text) => text.toLowerCase().includes(q))
}

export function VaultLessonList({
  data,
  filter,
  onFilter,
  query,
  onClearQuery,
  selectedId,
  onOpen,
  onOpenManager,
  now,
}: {
  data: LessonsData
  filter: VaultLessonFilter
  onFilter: (next: VaultLessonFilter) => void
  /** The library's search, which narrows the lessons by rule, reason and trigger. */
  query: string
  onClearQuery: () => void
  selectedId: string | null
  onOpen: (id: string) => void
  /** Settings › Manager, where the jobs that write lessons are switched on. */
  onOpenManager?: () => void
  now: Date
}) {
  const all = React.useMemo(() => (data.state === 'ready' ? data.lessons : []), [data])
  const counts = React.useMemo(() => {
    const c: Record<string, number> = {}
    for (const one of all) c[one.lesson.state] = (c[one.lesson.state] ?? 0) + 1
    return c
  }, [all])
  const inState = filter === 'all' ? all : all.filter((one) => one.lesson.state === filter)
  const shown = inState.filter((one) => matches(one, query))
  const ready = data.state === 'ready'
  return (
    <div className="vault-lessons" data-testid="vault-lessons">
      <Segmented
        label="Lesson state"
        size="xs"
        className="self-start"
        value={filter}
        onChange={onFilter}
        options={(['all', ...LESSON_STATES] as VaultLessonFilter[]).map((value) => ({
          value,
          label: FILTER_WORDS[value],
          // Counts only once the list is read: an unread count is not a zero (checklist 6).
          ...(ready ? { count: value === 'all' ? all.length : (counts[value] ?? 0) } : {}),
        }))}
      />
      {data.state === 'loading' ? (
        <LoadingThread label="Loading lessons" />
      ) : data.state === 'error' ? (
        <div className="vault-note" data-tone="amber" role="alert" data-testid="vault-lessons-error">
          <Icon name="alert_triangle" size={14} />
          <span className="flex-1">{data.message}</span>
          <Button variant="outline" size="xs" onClick={data.retry}>
            Try again
          </Button>
        </div>
      ) : all.length === 0 ? (
        <div className="vault-list-none" data-testid="vault-lessons-none">
          <p>
            No lessons yet. The build retrospective and fixed send-backs write them as builds finish, and a challenger on
            another model judges each one.
          </p>
          {onOpenManager ? (
            <Button variant="ghost" size="xs" onClick={onOpenManager}>
              Open the manager’s jobs
            </Button>
          ) : null}
        </div>
      ) : inState.length === 0 ? (
        <div className="vault-list-none" data-testid="vault-lessons-none-in-state">
          <p>{NONE_IN[filter as LessonState]}</p>
          <Button variant="ghost" size="xs" onClick={() => onFilter('all')}>
            Show all lessons
          </Button>
        </div>
      ) : shown.length === 0 ? (
        <div className="vault-list-none" data-testid="vault-lessons-no-match">
          <p>No lesson matches “{query.trim()}”.</p>
          <Button variant="ghost" size="xs" onClick={onClearQuery}>
            Clear search
          </Button>
        </div>
      ) : (
        <ul className="vault-lesson-rows" aria-label="Lessons">
          {shown.map((one) => (
            <LessonRow key={one.id} lesson={one} active={one.id === selectedId} onOpen={() => onOpen(one.id)} now={now} />
          ))}
        </ul>
      )}
    </div>
  )
}

function LessonRow({ lesson, active, onOpen, now }: { lesson: VaultLesson; active: boolean; onOpen: () => void; now: Date }) {
  const b = lesson.lesson
  const builds = lessonBuilds(b).length
  return (
    <li className="vault-row" data-active={active ? 'true' : 'false'}>
      <button
        data-slot="vault-row-main"
        type="button"
        className="vault-row-main"
        data-testid={`vault-lesson-${lesson.id}`}
        aria-current={active ? 'true' : undefined}
        aria-label={`Open lesson: ${b.rule}`}
        onClick={onOpen}
      >
        <span className="vault-row-text">
          <span className="vault-lesson-row-head">
            <StateChip state={b.state} />
            <span className="vault-row-name">{b.rule}</span>
          </span>
          <span className="vault-row-meta">
            <span>{ORIGIN_WORDS[b.origin.kind] ?? b.origin.kind}</span>
            <span>
              Added <Ago at={lesson.created_at} now={now} />
            </span>
            <span>
              In <span className="tabular-nums">{builds}</span> {builds === 1 ? 'build' : 'builds'}
            </span>
            {b.trigger.paths.length ? <span className="vault-lesson-path">{b.trigger.paths.join(', ')}</span> : null}
          </span>
        </span>
      </button>
    </li>
  )
}

/** One lesson as the reader shows it: its rule and why, when it applies, where it came from and
 *  what it cites, the challenger's word, the builds it repeated in, how it closed, and Retire. */
export function LessonDetail({
  id,
  lesson,
  showRule = true,
  onRetire,
  now,
}: {
  id: string
  lesson: VaultLessonBlock
  /** False where the reader's title already reads the whole rule. */
  showRule?: boolean
  /** Answers `{ error }` with the Hub's reason when refused. Absent: no Retire is offered. */
  onRetire?: (id: string, reason: string) => VaultActionResult
  now: Date
}) {
  const [reason, setReason] = React.useState<string | null>(null)
  const [busy, setBusy] = React.useState(false)
  const [refusal, setRefusal] = React.useState<string | null>(null)
  // One polite announcement per retire (P25), in a region that is always there to be read.
  const [announced, setAnnounced] = React.useState('')
  const opener = React.useRef<HTMLButtonElement>(null)
  React.useEffect(() => {
    setReason(null)
    setRefusal(null)
    setAnnounced('')
  }, [id])
  const builds = lessonBuilds(lesson)
  const t = lesson.trigger
  const closeForm = () => {
    setReason(null)
    setRefusal(null)
    // Focus goes back to the control that opened the form (P23).
    requestAnimationFrame(() => opener.current?.focus())
  }
  const submit = async () => {
    if (!onRetire || !reason?.trim()) return
    setBusy(true)
    setRefusal(null)
    try {
      const result = await onRetire(id, reason.trim())
      if (result && 'error' in result) {
        setRefusal(result.error)
        return
      }
      setReason(null)
      setAnnounced('Lesson retired.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="vault-lesson" aria-label="Lesson" data-testid="vault-lesson-detail">
      <div className="vault-lesson-state-line">
        <StateChip state={lesson.state} />
        {lesson.closed ? (
          <span data-testid="vault-lesson-closed">
            {LESSON_STATE_WORDS[lesson.state].word} by {CLOSER_WORDS[lesson.closed.by] ?? lesson.closed.by}{' '}
            <Ago at={lesson.closed.at} now={now} />
          </span>
        ) : (
          <span>{LESSON_STATE_WORDS[lesson.state].detail}</span>
        )}
      </div>
      {lesson.closed ? (
        <p className="vault-lesson-closed-reason" data-testid="vault-lesson-closed-reason">
          {lesson.closed.reason}
        </p>
      ) : null}

      <div>
        {showRule ? <p className="vault-lesson-rule">{lesson.rule}</p> : null}
        <p className="vault-lesson-why">{lesson.reason}</p>
        {lesson.example ? <pre className="vault-lesson-example">{lesson.example}</pre> : null}
      </div>

      <dl className="vault-lesson-facts">
        <div>
          <dt>Applies when</dt>
          <dd data-testid="vault-lesson-trigger">
            {t.paths.length ? (
              <span className="vault-lesson-chips">
                {t.paths.map((path) => (
                  <code key={path}>{path}</code>
                ))}
              </span>
            ) : null}
            {t.capability ? <span>Capability {t.capability}</span> : null}
            {t.reason_classes.length ? <span>Sent back as {t.reason_classes.map(reasonClassWord).join(', ')}</span> : null}
          </dd>
        </div>
        <div>
          <dt>Came from</dt>
          <dd data-testid="vault-lesson-origin">{ORIGIN_WORDS[lesson.origin.kind] ?? lesson.origin.kind}</dd>
        </div>
        <div>
          <dt>Challenger</dt>
          <dd data-testid="vault-lesson-challenge">
            {lesson.challenge ? (
              <>
                <span>
                  {lesson.challenge.verdict === 'stand' ? 'Let it stand' : 'Rejected it'} <Ago at={lesson.challenge.at} now={now} />
                </span>
                <span className="vault-lesson-quote">{lesson.challenge.reason}</span>
              </>
            ) : (
              'Not judged yet'
            )}
          </dd>
        </div>
        <div>
          <dt>Builds</dt>
          <dd data-testid="vault-lesson-builds">
            <span>
              Repeated in <span className="tabular-nums">{builds.length}</span> {builds.length === 1 ? 'build' : 'builds'}
            </span>
            {builds.length ? (
              <ol className="vault-lesson-builds">
                {builds.map((repeat, i) => (
                  <li key={repeat.build}>
                    <span title={repeat.build}>{i === 0 ? 'First build' : `Build ${i + 1}`}</span> <Ago at={repeat.at} now={now} />
                    {repeat.reason ? <span className="vault-lesson-quote">{repeat.reason}</span> : null}
                  </li>
                ))}
              </ol>
            ) : null}
          </dd>
        </div>
        <div>
          <dt>Cites</dt>
          <dd>
            <ul className="vault-lesson-cites" data-testid="vault-lesson-cites">
              {lesson.cites.map((cite, i) => (
                <li key={cite}>
                  <span title={cite}>{citationWord(cite)}</span>
                  <Button
                    variant="ghost"
                    size="icon-xs"
                    aria-label={`Copy id of citation ${i + 1}, ${citationWord(cite)}`}
                    title="Copy id"
                    onClick={() => {
                      void navigator.clipboard?.writeText(cite)
                      toast({ title: 'Id copied', description: cite })
                    }}
                  >
                    <Icon name="content_copy" size={12} />
                  </Button>
                </li>
              ))}
            </ul>
          </dd>
        </div>
        <div>
          <dt>Last checked</dt>
          <dd>{formatDay(lesson.last_validated, now)}</dd>
        </div>
      </dl>

      <p className="sr-only" role="status" aria-live="polite" data-testid="vault-lesson-announce">
        {announced}
      </p>
      {onRetire && lesson.state !== 'retired' ? (
        reason === null ? (
          <Button
            ref={opener}
            variant="outline"
            size="sm"
            className="self-start"
            data-testid="vault-lesson-retire"
            onClick={() => {
              setAnnounced('')
              setReason('')
            }}
          >
            <Icon name="archive" size={14} />
            Retire lesson…
          </Button>
        ) : (
          <form
            className="vault-lesson-retire"
            aria-label="Retire this lesson"
            onSubmit={(e) => {
              e.preventDefault()
              void submit()
            }}
          >
            <label htmlFor={`retire-${id}`}>Why does it no longer hold?</label>
            <textarea
              id={`retire-${id}`}
              className="vault-edit-text"
              data-testid="vault-lesson-retire-reason"
              rows={3}
              autoFocus
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Escape') {
                  e.stopPropagation()
                  closeForm()
                }
              }}
            />
            {refusal ? (
              <p className="vault-note" role="alert" data-tone="amber" data-testid="vault-lesson-retire-refusal">
                <Icon name="alert_triangle" size={14} />
                <span>{refusal}</span>
              </p>
            ) : null}
            <div className="flex gap-2">
              <Button type="submit" variant="destructive" size="sm" data-testid="vault-lesson-retire-confirm" disabled={busy || !reason.trim()}>
                {busy ? 'Retiring…' : 'Retire'}
              </Button>
              <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={closeForm}>
                Cancel
              </Button>
            </div>
          </form>
        )
      ) : null}
    </section>
  )
}
