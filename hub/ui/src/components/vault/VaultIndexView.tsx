import * as React from 'react'
import type { VaultIndex, VaultIndexLine, VaultIndexSize } from '@/api/vault'
import { Icon } from '@/components/common/Icon'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent } from '@/components/ui/dialog'
import { Segmented } from '@/components/ui/segmented'
import { formatScore, formatWhole } from '@/lib/format'
import { toast } from '@/lib/toast'
import { INDEX_SIZES, SCORE_MEANS, renderTurnSection, turnLine } from './vaultIndexModel'
import '@/styles/vault.css'

/** The vault index as the next agent turn carries it (spec every-turn-carries-a-small-vault-index,
 *  FR-20): the size, the operator's pins in pin order, the promoted lessons ranked by their use
 *  score, and those that did not fit. Pin and unpin are here; a refusal is shown in the route's own
 *  words, next to what was tried, and changes nothing on screen.
 *
 *  Presentational: the container reads `GET /vault/index` and answers each action with the new
 *  index or the refusal. */

/** An action's answer: the index after it, or the route's refusal in words. */
export type VaultIndexResult = Promise<{ index: VaultIndex } | { error: string }>

export type VaultIndexRead =
  | { state: 'loading' }
  | { state: 'error'; message: string }
  | { state: 'ready'; index: VaultIndex }

export interface VaultIndexViewProps {
  read: VaultIndexRead
  onPin: (entryId: string) => VaultIndexResult
  onUnpin: (entryId: string) => VaultIndexResult
  onSize: (size: VaultIndexSize) => VaultIndexResult
  /** Keeps a promoted lesson out of every turn's index without retiring it (FR-21). */
  onKeepOut: (entryId: string) => VaultIndexResult
  onLetBackIn: (entryId: string) => VaultIndexResult
  onRetry?: () => void
  /** Opens a lesson in the vault's reader. */
  onOpen?: (entryId: string) => void
  /** Opens the pin dialog for this lesson on mount (a copied link). */
  initialPin?: string | null
}

/** "When editing x: rule" → the trigger and the rule, to set the trigger apart. */
function splitLine(line: string): { when: string | null; rule: string } {
  const at = line.indexOf(': ')
  if (at < 0 || !/^(When|After) /.test(line)) return { when: null, rule: line }
  return { when: line.slice(0, at + 1), rule: line.slice(at + 2) }
}

/** A short, stable name for a lesson's controls. */
function shortName(line: string): string {
  const { rule } = splitLine(line)
  return rule.length > 60 ? `${rule.slice(0, 57).trimEnd()}…` : rule
}

function lessons(n: number): string {
  return `${formatWhole(n)} ${n === 1 ? 'lesson' : 'lessons'}`
}

export function VaultIndexView({ read, onRetry, ...actions }: VaultIndexViewProps) {
  if (read.state === 'loading') return <IndexLoading />
  if (read.state === 'error') {
    return (
      <div className="vault-index" data-testid="vault-index" data-state="error">
        <p className="vault-note" data-tone="amber" role="alert">
          <Icon name="alert_triangle" size={14} />
          <span>
            Could not read the index. {read.message} Agents' turns still start: a turn that cannot read the index goes
            without it.
          </span>
        </p>
        {onRetry ? (
          <Button variant="outline" size="xs" onClick={onRetry} data-testid="vault-index-retry">
            <Icon name="refresh" size={12} />
            Try again
          </Button>
        ) : null}
      </div>
    )
  }
  return <IndexReady index={read.index} {...actions} />
}

function IndexReady({
  index,
  onPin,
  onUnpin,
  onSize,
  onKeepOut,
  onLetBackIn,
  onOpen,
  initialPin,
}: Omit<VaultIndexViewProps, 'read' | 'onRetry'> & { index: VaultIndex }) {
  const [sizeRefusal, setSizeRefusal] = React.useState<string | null>(null)
  const [rowRefusal, setRowRefusal] = React.useState<{ id: string; error: string } | null>(null)
  const [pinning, setPinning] = React.useState<(VaultIndexLine & { score: number }) | null>(() =>
    initialPin ? ([...index.ranked, ...index.did_not_fit].find((l) => l.entry_id === initialPin) ?? null) : null,
  )
  const [showTurn, setShowTurn] = React.useState(false)
  const empty =
    index.pinned.length === 0 && index.ranked.length === 0 && index.did_not_fit.length === 0 && index.held_out.length === 0
  const sizeName = INDEX_SIZES.find((s) => s.value === index.size)?.label ?? index.size

  const chooseSize = async (size: VaultIndexSize) => {
    if (size === index.size) return
    setSizeRefusal(null)
    const result = await onSize(size)
    if ('error' in result) setSizeRefusal(result.error)
  }

  const unpin = async (id: string) => {
    setRowRefusal(null)
    const result = await onUnpin(id)
    if ('error' in result) return setRowRefusal({ id, error: result.error })
    toast({ title: 'Unpinned', description: 'It is ranked by its score again.' })
  }

  // Keeping out acts at once: it changes only the index, never the lesson, and letting it back in
  // restores exactly what was there (holds have no order), so Undo in the toast is a true undo.
  const keepOut = async (id: string) => {
    setRowRefusal(null)
    const result = await onKeepOut(id)
    if ('error' in result) return setRowRefusal({ id, error: result.error })
    toast({
      title: 'Kept out of the index',
      description: 'It stays promoted, and still reaches task briefings and search.',
      action: { label: 'Undo', onClick: () => void letBackIn(id) },
    })
  }

  const letBackIn = async (id: string) => {
    setRowRefusal(null)
    const result = await onLetBackIn(id)
    if ('error' in result) setRowRefusal({ id, error: result.error })
  }

  const rankedActions = (l: VaultIndexLine & { score: number }) => (
    <>
      <KeepOutButton line={l} onClick={() => keepOut(l.entry_id)} />
      <PinButton line={l} onClick={() => setPinning(l)} />
    </>
  )

  return (
    <div className="vault-index" data-testid="vault-index" data-state={empty ? 'empty' : 'ready'}>
      <p className="vault-index-intro">
        Every run of every agent starts with this list in its context: your pinned lessons first, then the lessons
        that have helped builds most recently. Agents reach the rest of the vault by searching it.
      </p>

      <div className="vault-index-size">
        <span className="vault-index-size-label" id="vault-index-size-label">
          Size
        </span>
        <Segmented
          label="Index size"
          value={index.size}
          onChange={chooseSize}
          options={INDEX_SIZES.map((s) => ({ value: s.value, label: `${s.label} · ${lessons(s.lessons)}` }))}
        />
      </div>
      {sizeRefusal ? (
        <p className="vault-note vault-index-refusal" data-tone="amber" role="alert" data-testid="vault-index-size-refusal">
          <Icon name="alert_triangle" size={14} />
          <span>
            Not changed: {sizeRefusal} The size stays {sizeName}.
          </span>
        </p>
      ) : null}

      {empty ? (
        <div className="vault-index-empty" data-testid="vault-index-empty">
          <p className="vault-index-empty-title">No lessons yet</p>
          <p>
            Every turn carries only the line naming the vault's tools. Lessons come here on their own: a lesson a build
            learns is promoted when it repeats in two builds, when a failed check backs it, or when builders name it in
            approved work in two builds, once the challenger lets it stand. Then it joins this list. You can pin the ones
            you want first.
          </p>
        </div>
      ) : (
        <>
          <IndexSection
            title="Pinned"
            count={`${formatWhole(index.pinned.length)} of ${formatWhole(index.capacity)}`}
            testId="vault-index-pinned"
            none="Nothing pinned. Pin a lesson below to keep it at the top of every turn."
          >
            {index.pinned.map((l, i) => (
              <IndexRow
                key={l.entry_id}
                place={i + 1}
                line={l}
                onOpen={onOpen}
                refusal={rowRefusal?.id === l.entry_id ? rowRefusal.error : null}
                action={
                  <Button
                    variant="ghost"
                    size="xs"
                    data-testid={`vault-index-unpin-${l.entry_id}`}
                    aria-label={`Unpin “${shortName(l.line)}”`}
                    onClick={() => unpin(l.entry_id)}
                  >
                    <Icon name="pin_off" size={12} />
                    Unpin
                  </Button>
                }
              />
            ))}
          </IndexSection>

          <IndexSection
            title="Ranked"
            count={formatWhole(index.ranked.length)}
            testId="vault-index-ranked"
            none={
              index.room === 0
                ? 'Your pins fill the index, so no ranked lesson fits.'
                : index.held_out.length
                  ? 'Every other promoted lesson is kept out.'
                  : 'No other promoted lesson yet.'
            }
          >
            {index.ranked.map((l, i) => (
              <IndexRow
                key={l.entry_id}
                place={index.pinned.length + i + 1}
                line={l}
                score={l.score}
                onOpen={onOpen}
                refusal={rowRefusal?.id === l.entry_id ? rowRefusal.error : null}
                action={rankedActions(l)}
              />
            ))}
          </IndexSection>

          {index.did_not_fit.length ? (
            <IndexSection
              title="Did not fit"
              count={formatWhole(index.did_not_fit.length)}
              testId="vault-index-did-not-fit"
              note="Promoted, but in no turn: each comes in when a lesson above leaves, or with a larger size."
              quiet
            >
              {index.did_not_fit.map((l) => (
                <IndexRow
                  key={l.entry_id}
                  line={l}
                  score={l.score}
                  onOpen={onOpen}
                  refusal={rowRefusal?.id === l.entry_id ? rowRefusal.error : null}
                  action={rankedActions(l)}
                />
              ))}
            </IndexSection>
          ) : null}

          {index.held_out.length ? (
            <IndexSection
              title="Kept out"
              count={formatWhole(index.held_out.length)}
              testId="vault-index-kept-out"
              note="You keep these out of every turn's index. Each stays promoted, and still reaches task briefings and search; only this list leaves it out."
              quiet
            >
              {index.held_out.map((l) => (
                <IndexRow
                  key={l.entry_id}
                  line={l}
                  score={l.score}
                  onOpen={onOpen}
                  refusal={rowRefusal?.id === l.entry_id ? rowRefusal.error : null}
                  action={
                    <Button
                      variant="outline"
                      size="xs"
                      data-testid={`vault-index-let-in-${l.entry_id}`}
                      aria-label={`Let back in “${shortName(l.line)}”`}
                      onClick={() => letBackIn(l.entry_id)}
                    >
                      <Icon name="undo" size={12} />
                      Let back in
                    </Button>
                  }
                />
              ))}
            </IndexSection>
          ) : null}
        </>
      )}

      <div className="vault-index-turn">
        <button
          data-slot="vault-index-turn-toggle"
          type="button"
          className="vault-index-turn-toggle"
          aria-expanded={showTurn}
          aria-controls="vault-index-turn-text"
          data-testid="vault-index-turn-toggle"
          onClick={() => setShowTurn((v) => !v)}
        >
          <Icon name={showTurn ? 'expand_more' : 'chevron_right'} size={14} />
          As agents see it
        </button>
        {showTurn ? (
          <pre id="vault-index-turn-text" className="vault-index-turn-text" data-testid="vault-index-turn-text">
            {renderTurnSection(index)}
          </pre>
        ) : null}
      </div>

      <PinDialog
        line={pinning}
        index={index}
        onClose={() => setPinning(null)}
        onPin={onPin}
      />
    </div>
  )
}

function IndexSection({
  title,
  count,
  note,
  none,
  quiet,
  testId,
  children,
}: {
  title: string
  count: string
  note?: string
  none?: string
  quiet?: boolean
  testId: string
  children: React.ReactNode
}) {
  const rows = React.Children.toArray(children)
  return (
    <section className="vault-index-section" aria-label={title} data-testid={testId} data-quiet={quiet ? 'true' : undefined}>
      <p className="vault-group-head">
        {title}
        <span>{count}</span>
      </p>
      {note ? <p className="vault-index-note">{note}</p> : null}
      {rows.length ? <ol className="vault-index-rows">{rows}</ol> : <p className="vault-index-none">{none}</p>}
    </section>
  )
}

function IndexRow({
  place,
  line,
  score,
  action,
  refusal,
  onOpen,
}: {
  /** Its place in the turn's list; absent for a lesson no turn carries. */
  place?: number
  line: VaultIndexLine
  score?: number
  action: React.ReactNode
  refusal?: string | null
  onOpen?: (entryId: string) => void
}) {
  const { when, rule } = splitLine(line.line)
  const text = (
    <>
      {when ? <span className="vault-index-when">{when} </span> : null}
      <span className="vault-index-rule">{rule}</span>
    </>
  )
  return (
    <li className="vault-index-row" data-testid={`vault-index-row-${line.entry_id}`}>
      <span className="vault-index-place" aria-hidden={place === undefined}>
        {place !== undefined ? formatWhole(place) : '–'}
      </span>
      {onOpen ? (
        <button
          data-slot="vault-index-line"
          type="button"
          className="vault-index-line"
          title={`Open this lesson (${line.entry_id})`}
          onClick={() => onOpen(line.entry_id)}
        >
          {text}
        </button>
      ) : (
        <span className="vault-index-line" title={line.entry_id}>
          {text}
        </span>
      )}
      <span className="vault-index-end">
        {score !== undefined ? <Score value={score} id={line.entry_id} /> : null}
        {action}
      </span>
      {refusal ? (
        <p className="vault-note vault-index-row-refusal" data-tone="amber" role="alert">
          <Icon name="alert_triangle" size={14} />
          <span>{refusal}</span>
        </p>
      ) : null}
    </li>
  )
}

/** The score, with what it counts on hover and on focus. */
function Score({ value, id }: { value: number; id: string }) {
  const tip = `vault-index-score-tip-${id}`
  return (
    <span className="vault-index-score" tabIndex={0} aria-describedby={tip} data-testid={`vault-index-score-${id}`}>
      <span className="vault-index-score-label">Score</span> {formatScore(value)}
      <span className="vault-index-score-tip" role="tooltip" id={tip}>
        {SCORE_MEANS}
      </span>
    </span>
  )
}

function KeepOutButton({ line, onClick }: { line: VaultIndexLine; onClick: () => void }) {
  return (
    <Button
      variant="ghost"
      size="xs"
      data-testid={`vault-index-keep-out-${line.entry_id}`}
      aria-label={`Keep out “${shortName(line.line)}”`}
      title="Keep it out of every turn's index. It stays promoted."
      onClick={onClick}
    >
      <Icon name="block" size={12} />
      Keep out
    </Button>
  )
}

function PinButton({ line, onClick }: { line: VaultIndexLine; onClick: () => void }) {
  return (
    <Button
      variant="outline"
      size="xs"
      data-testid={`vault-index-pin-${line.entry_id}`}
      aria-label={`Pin “${shortName(line.line)}”`}
      onClick={onClick}
    >
      <Icon name="pin" size={12} />
      Pin
    </Button>
  )
}

/** Confirms a pin: the line exactly as turns will carry it, and how many more can be pinned. No
 *  text is asked for. A refusal stays in the dialog, in the route's words. */
function PinDialog({
  line,
  index,
  onClose,
  onPin,
}: {
  line: VaultIndexLine | null
  index: VaultIndex
  onClose: () => void
  onPin: VaultIndexViewProps['onPin']
}) {
  const [refusal, setRefusal] = React.useState<string | null>(null)
  const [busy, setBusy] = React.useState(false)
  const [shown, setShown] = React.useState<VaultIndexLine | null>(line)
  React.useEffect(() => {
    if (line) {
      setShown(line)
      setRefusal(null)
    }
  }, [line])

  const confirm = async () => {
    if (!shown) return
    setBusy(true)
    const result = await onPin(shown.entry_id)
    setBusy(false)
    if ('error' in result) setRefusal(result.error)
    else onClose()
  }

  const room =
    index.room === 0
      ? `None can be pinned: all ${lessons(index.capacity)} are pinned.`
      : `${formatWhole(index.room)} more can be pinned.`

  return (
    <Dialog open={line !== null} onOpenChange={(open) => (open ? null : onClose())}>
      <DialogContent
        title="Pin this lesson"
        description="Every turn of every agent will carry it after the lessons already pinned."
        width={600}
        footer={
          <>
            <Button variant="ghost" size="sm" onClick={onClose}>
              Cancel
            </Button>
            <Button variant="primary" size="sm" onClick={confirm} disabled={busy} data-testid="vault-index-pin-confirm">
              <Icon name="pin" size={13} />
              Pin
            </Button>
          </>
        }
      >
        {shown ? (
          <div className="vault-index-pin" data-testid="vault-index-pin-dialog">
            <p className="vault-index-pin-label">As turns will carry it</p>
            <pre className="vault-index-turn-text">- {turnLine(shown)}</pre>
            <p className="vault-index-pin-room" data-testid="vault-index-pin-room">
              {room}
            </p>
            {refusal ? (
              <p className="vault-note" data-tone="amber" role="alert" data-testid="vault-index-pin-refusal">
                <Icon name="alert_triangle" size={14} />
                <span>Not pinned: {refusal}</span>
              </p>
            ) : null}
          </div>
        ) : null}
      </DialogContent>
    </Dialog>
  )
}

function IndexLoading() {
  return (
    <div className="vault-index aw-delayed" data-testid="vault-index" data-state="loading" aria-busy="true" aria-label="Reading the index">
      <div className="vault-index-skeleton" style={{ width: '62%' }} />
      <div className="vault-index-skeleton" style={{ width: 320, height: 28 }} />
      {[0, 1, 2, 3, 4].map((i) => (
        <div key={i} className="vault-index-skeleton" style={{ height: 34 }} />
      ))}
    </div>
  )
}
