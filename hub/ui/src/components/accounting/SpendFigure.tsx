import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { exactSpend, presentSpend, type Spend } from './spend'
import '@/styles/spend.css'

interface SpendFigureProps {
  spend: Spend | null | undefined
  /** Which edge the hover opens from, so it stays inside a narrow container (FR-13). */
  align?: 'start' | 'end'
  /** What a figure with nothing to show renders; nothing by default, never "$0.00" (FR-9). */
  empty?: ReactNode
  className?: string
  /** False inside a row that is itself a button: the hover still opens on the pointer, but the
   *  figure is no tab stop of its own, so the row stays one control. */
  focusable?: boolean
  /** How a partial total is marked on its line: the "partial" badge; `compact`, one amber mark for
   *  a narrow table cell; or `none` where the line under the figure already says so (a tile). The
   *  hover says it in full either way. */
  partialMark?: 'badge' | 'compact' | 'none'
}

function unpricedSentence(n: number): string | null {
  if (n <= 0) return null
  return n === 1 ? '1 turn could not be priced and is not in the total' : `${n} turns could not be priced and are not in the total`
}

/** Every spend figure on screen: the harness's own unit, its ≈ dollar estimate, a mixed total as one
 *  ≈ sum, and the breakdown one hover or focus away (spec
 *  spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate, FR-1, 2, 7, 8, 9, 13, 14). */
/** Where the hover sits: fixed to the window, under the figure, clamped inside the window. A figure
 *  sits in lanes, strips and 360px panels whose overflow would clip an absolutely placed hover
 *  (seen in the mock's 260px Overview lane), so it is placed against the window instead. */
const EDGE = 8
function placeHover(anchor: DOMRect, width: number, height: number, align: 'start' | 'end'): { top: number; left: number } {
  const wanted = align === 'end' ? anchor.right - width : anchor.left
  const left = Math.max(EDGE, Math.min(wanted, window.innerWidth - width - EDGE))
  const below = anchor.bottom + 6
  const top = below + height > window.innerHeight - EDGE && anchor.top - 6 - height >= EDGE ? anchor.top - 6 - height : below
  return { top, left }
}

export function SpendFigure({ spend, align = 'end', empty = null, className, focusable = true, partialMark = 'badge' }: SpendFigureProps) {
  const anchor = useRef<HTMLSpanElement>(null)
  const hover = useRef<HTMLSpanElement>(null)
  const [open, setOpen] = useState(false)
  const [place, setPlace] = useState<{ top: number; left: number } | null>(null)
  useLayoutEffect(() => {
    if (!open || !anchor.current || !hover.current) return
    setPlace(placeHover(anchor.current.getBoundingClientRect(), hover.current.offsetWidth, hover.current.offsetHeight, align))
  }, [open, align])
  const view = presentSpend(spend)
  if (!view) return <>{empty}</>
  const unpricedNote = unpricedSentence(view.unpriced)
  // A single reported bill has nothing behind it to show; every other figure has a breakdown or a caveat.
  const plain = view.rows.length === 1 && !view.rows[0]!.split.length && !view.approximate && !view.unpriced
  const label = [view.headline, view.rows.length > 1 ? view.summary : null, unpricedNote].filter(Boolean).join(', ')
  return (
    <span
      className={`aw-spend${className ? ` ${className}` : ''}`}
      data-testid="spend-figure"
      data-align={align}
      ref={anchor}
      tabIndex={plain || !focusable ? undefined : 0}
      data-open={open || undefined}
      onPointerEnter={plain ? undefined : () => setOpen(true)}
      onPointerLeave={() => { setOpen(false); setPlace(null) }}
      onFocus={plain ? undefined : () => setOpen(true)}
      onBlur={() => { setOpen(false); setPlace(null) }}
      aria-label={`Spend: ${label}`}
      title={exactSpend(spend)}
    >
      <span className="aw-spend-headline">{view.headline}</span>
      {view.unpriced > 0 && partialMark === 'badge' ? <span className="aw-spend-partial">partial</span> : null}
      {view.unpriced > 0 && partialMark === 'compact' ? <span className="aw-spend-partial-mark" aria-hidden="true">*</span> : null}
      {plain ? null : <span ref={hover} className="aw-spend-popover" role="tooltip" style={place ?? undefined} data-placed={place ? true : undefined}>
        <span className="aw-spend-popover-title">{view.rows.length > 1 ? 'Spend by harness' : 'Spend'}</span>
        {view.rows.map((row) => (
          <span key={row.runner} className="aw-spend-part">
            <span className="aw-spend-row">
              <span>{row.label}</span>
              <b>
                {row.native ?? 'no figure'}
                {row.estimate ? <em> {row.estimate}</em> : null}
              </b>
            </span>
            {row.split.map((s) => (
              <span key={s.label} className="aw-spend-row aw-spend-split">
                <span>{s.label}</span>
                <b>{s.value}</b>
              </span>
            ))}
          </span>
        ))}
        {unpricedNote ? <span className="aw-spend-popover-warn">Partial: {unpricedNote}.</span> : null}
        {view.approximate ? (
          <span className="aw-spend-popover-note">≈ marks an estimate at list price, for comparing models. It is not a bill.</span>
        ) : null}
      </span>}
    </span>
  )
}
