import * as React from 'react'
import type { OverviewNeedKind } from '@/api/overview'
import { Icon } from '@/components/common/Icon'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent } from '@/components/ui/dialog'
import { agentColorVars } from '@/lib/agentColors'
import { formatAgo, formatCount, formatDateTime } from '@/lib/format'
import '@/styles/overview-dashboard.css'
import '@/styles/needs.css'

/** The Needs you page (`every-overview-control-lands-where-you-can-act-on-it`, FR-1..FR-4, FR-6):
 *  every item waiting on the operator, none cut off. A row is three controls side by side, never
 *  one inside another: the item itself (opens it), its verb (acts in place, or opens it for a
 *  decision), and Dismiss where the Hub says it may close. Presentational: props in, callbacks out;
 *  the confirmation is the only state it holds. */

const NEED_WORDS: Record<OverviewNeedKind, { icon: string; word: string }> = {
  question: { icon: 'help_circle', word: 'Question' },
  merge: { icon: 'call_split', word: 'Not landed' },
  review: { icon: 'fact_check', word: 'Review' },
  permission: { icon: 'lock', word: 'Permission' },
  stall: { icon: 'build', word: 'Stalled' },
  main: { icon: 'call_split', word: 'Main' },
  offer: { icon: 'edit_note', word: 'Offer' },
  check: { icon: 'build', word: 'Check' },
  reopening: { icon: 'restart_alt', word: 'Reopened' },
  main_moved: { icon: 'git_merge', word: 'Main moved' },
}

export interface NeedsRow {
  id: string
  kind: OverviewNeedKind
  agent: string | null
  colorIndex?: number | null
  title: string
  /** Null when the Hub does not know how long it has waited: no time is shown (FR-6). */
  at: string | null
  /** The verb, a button of its own: "Answer", "Mark seen", "Try again". */
  verb: string
  /** Opens the item. Null when there is nothing to open. */
  onOpen: (() => void) | null
  /** A line under the title, said in words: why a stall offers nothing to open (FR-4). */
  note?: string | null
  /** What the verb does: acts where the row stands (Mark seen, Try again), or opens the item. */
  onVerb: (() => void) | null
  /** Whether a Dismiss button is offered: only what the Hub marks dismissable (FR-7). */
  dismissable: boolean
  /** An action on this row is in flight. */
  busy?: boolean
  /** Why the last action on this row was refused, or a retry's failure, in words (FR-2, FR-3). */
  refusal?: string | null
}

export interface DismissAllSummary {
  closed: number
  refused: number
}

export interface NeedsViewProps {
  rows: NeedsRow[]
  now: Date
  onDismiss: (id: string) => void
  /** Closes the rows the confirmation named, each independently; called only once it is confirmed. */
  onDismissAll: (ids: string[]) => void
  dismissingAll?: boolean
  /** What the last Dismiss all did, said until the next one. */
  summary?: DismissAllSummary | null
  /** Back to the Overview. */
  onBack?: () => void
}

const itemWord = (n: number) => `${formatCount(n)} ${n === 1 ? 'item' : 'items'}`

/** Both numbers, always: how many closed and how many could not (FR-2). */
function summaryWords(summary: DismissAllSummary): string {
  const closed = `${itemWord(summary.closed)} closed`
  return summary.refused === 0
    ? `${closed}; 0 could not be closed.`
    : `${closed}; ${formatCount(summary.refused)} could not be closed, each says why on its row.`
}

export function NeedsView({ rows, now, onDismiss, onDismissAll, dismissingAll = false, summary = null, onBack }: NeedsViewProps) {
  // The rows the confirmation names, fixed when it opens: confirming closes exactly those, even if a
  // live update changed the list meanwhile.
  const [named, setNamed] = React.useState<string[] | null>(null)
  const confirming = named !== null
  const closable = rows.filter((r) => r.dismissable)
  return (
    <div className="aw-od aw-needs" data-slot="needs-page" data-testid="needs-page">
      <div className="aw-needs-head">
        {onBack ? (
          <button type="button" data-slot="needs-back" className="aw-needs-back" onClick={onBack} title="Back to the Overview">
            <Icon name="arrow_left" size={14} /> Overview
          </button>
        ) : null}
        <h1 id="needs-heading" className="aw-needs-title">
          Needs you
        </h1>
        <span className="aw-od-badge tabular" data-tone={rows.length > 0 ? 'amber' : undefined} aria-label={`${itemWord(rows.length)} waiting`}>
          {rows.length}
        </span>
        {closable.length > 0 ? (
          <Button
            variant="outline"
            size="sm"
            className="aw-needs-all"
            data-testid="needs-dismiss-all"
            disabled={dismissingAll}
            onClick={() => setNamed(closable.map((r) => r.id))}
            aria-label={`Dismiss all ${itemWord(closable.length)} that can be dismissed`}
          >
            <Icon name="close" size={14} /> {dismissingAll ? 'Dismissing…' : 'Dismiss all'}
          </Button>
        ) : null}
      </div>
      {summary ? (
        <p className="aw-needs-summary" role="status" data-slot="needs-summary" data-testid="needs-dismiss-summary" data-refused={summary.refused > 0 ? 'true' : 'false'}>
          <Icon name={summary.refused > 0 ? 'alert_triangle' : 'check_circle'} size={15} /> {summaryWords(summary)}
        </p>
      ) : null}

      {rows.length === 0 ? (
        <p className="aw-od-calm">
          <Icon name="check_circle" size={16} /> Nothing is waiting on you.
        </p>
      ) : (
        <ul className="aw-od-rows aw-needs-rows" aria-labelledby="needs-heading">
          {rows.map((row) => (
            <NeedsItem key={row.id} row={row} now={now} onDismiss={() => onDismiss(row.id)} />
          ))}
        </ul>
      )}

      <Dialog open={confirming} onOpenChange={(open) => (open ? null : setNamed(null))}>
        {named ? (
          <DialogContent
            title={`Dismiss ${itemWord(named.length)}?`}
            description="Each is closed for good: questions are declined and the profiles that asked are told, permission requests denied, stalls ended, notices marked seen, offers and warnings dismissed. Reviews and work that has to be done stay."
            footer={
              <>
                <Button variant="ghost" size="sm" onClick={() => setNamed(null)} autoFocus data-testid="needs-dismiss-all-cancel">
                  Cancel
                </Button>
                <Button
                  variant="destructive"
                  size="sm"
                  data-testid="needs-dismiss-all-confirm"
                  onClick={() => {
                    setNamed(null)
                    onDismissAll(named)
                  }}
                >
                  Dismiss {itemWord(named.length)}
                </Button>
              </>
            }
          />
        ) : null}
      </Dialog>
    </div>
  )
}

/** One waiting item: the item itself, its verb and (where offered) Dismiss, side by side. Shared by
 *  the Needs you page and both Overview tabs, so a verb does the same thing wherever it is pressed.
 *  Without `onDismiss` no Dismiss is drawn: the Overview leaves closing to the page. */
export function NeedsItem({ row, now, onDismiss }: { row: NeedsRow; now: Date; onDismiss?: () => void }) {
  const kind = NEED_WORDS[row.kind]
  const label = `${kind.word}: ${row.title}`
  const titleId = `need-title-${row.id}`
  const body = (
    <>
      <span className="aw-od-kind">
        <Icon name={kind.icon} size={15} />
        <span>{kind.word}</span>
      </span>
      <span className="aw-od-row-main">
        <span className="aw-od-row-title" id={titleId}>
          {row.title}
        </span>
        <span className="aw-od-row-sub">
          {row.agent ? (
            <span className="aw-od-agent">
              <span className="aw-od-agent-dot" style={{ background: agentColorVars(row.colorIndex).accent }} aria-hidden />
              {row.agent}
            </span>
          ) : null}
          {row.at ? <span title={formatDateTime(row.at, now)}>{formatAgo(row.at, now)}</span> : null}
          {row.note ? <span className="aw-needs-note">{row.note}</span> : null}
        </span>
      </span>
    </>
  )
  return (
    <li className="aw-needs-item" data-testid="need-row" data-need-id={row.id} data-kind={row.kind} data-busy={row.busy ? 'true' : undefined}>
      {row.onOpen ? (
        <button type="button" data-slot="needs-open" data-testid="need-open" className="aw-od-row aw-needs-open" onClick={row.onOpen} title={`Opens “${row.title}”`} aria-label={`${label}. Opens it`}>
          {body}
        </button>
      ) : (
        <div className="aw-od-row aw-needs-open" data-testid="need-open" data-inert="true">
          {body}
        </div>
      )}
      <span className="aw-needs-controls">
        {row.onVerb ? (
          // Named by the verb alone, as the operator reads it; the title it acts on is its description.
          <Button variant="outline" size="xs" disabled={row.busy} onClick={row.onVerb} aria-describedby={titleId} data-testid="need-verb">
            {row.verb}
          </Button>
        ) : null}
        {row.dismissable && onDismiss ? (
          <Button variant="ghost" size="xs" disabled={row.busy} onClick={onDismiss} data-testid="need-dismiss" aria-label={`Dismiss: ${row.title}`} title="Closes it for good">
            Dismiss
          </Button>
        ) : null}
      </span>
      {row.refusal ? (
        <p className="aw-needs-refusal" role="alert" data-testid="need-reason">
          <Icon name="alert_triangle" size={13} /> {row.refusal}
        </p>
      ) : null}
    </li>
  )
}
