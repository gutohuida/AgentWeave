import * as React from 'react'
import { dismissNeed, isDismissable, markNoticeSeen, retryLanding, useRefreshNeeds } from '@/api/needs'
import type { OverviewNeed } from '@/api/overview'
import type { DismissAllSummary, NeedsRow } from './NeedsView'
import type { OverviewOpeners } from './overviewLiveModel'

/** The waiting items as rows, and every act on them, for the Needs you page and both Overview tabs
 *  alike (`every-overview-control-lands-where-you-can-act-on-it`, FR-3): a verb does the same thing
 *  wherever it is pressed. Each act goes through its kind's own route, and a row leaves when the Hub
 *  stops listing it, never because a call returned: every act ends by reading the Overview again. */

type RowState = { busy?: boolean; refusal?: string | null }

export interface NeedRows {
  rows: NeedsRow[]
  dismiss: (id: string) => void
  /** Closes the named rows, each independently; one refusal never stops the rest (FR-2). */
  dismissAll: (ids: string[]) => void
  dismissingAll: boolean
  summary: DismissAllSummary | null
}

export function useNeedRows(
  projectId: string | null,
  listed: OverviewNeed[] | undefined,
  open: OverviewOpeners,
  colorOf: (agent: string | null) => number | null | undefined,
): NeedRows {
  const refresh = useRefreshNeeds(projectId)
  const [states, setStates] = React.useState<Record<string, RowState>>({})
  const [dismissingAll, setDismissingAll] = React.useState(false)
  const [summary, setSummary] = React.useState<DismissAllSummary | null>(null)
  // Every need these rows have shown, by id: what a confirmation named, and a refused row the Hub has
  // since stopped listing (decided elsewhere), which stays to say why its close was refused.
  const shown = React.useRef(new Map<string, OverviewNeed>())

  const setRow = (id: string, state: RowState) => setStates((all) => ({ ...all, [id]: state }))
  const act = (need: OverviewNeed, run: (projectId: string, need: OverviewNeed) => Promise<string | null>) => {
    if (!projectId) return
    setRow(need.id, { busy: true })
    void run(projectId, need).then(async (refusal) => {
      setRow(need.id, { refusal })
      await refresh()
    })
  }
  const dismissAll = (ids: string[]) => {
    if (!projectId) return
    const closable = ids.map((id) => shown.current.get(id)).filter((n): n is OverviewNeed => !!n && isDismissable(n))
    setDismissingAll(true)
    setSummary(null)
    setStates((all) => ({ ...all, ...Object.fromEntries(closable.map((n) => [n.id, { busy: true }])) }))
    void Promise.all(closable.map((n) => dismissNeed(projectId, n))).then(async (refusals) => {
      setStates((all) => ({ ...all, ...Object.fromEntries(closable.map((n, i) => [n.id, { refusal: refusals[i] }])) }))
      setSummary({ closed: refusals.filter((r) => r == null).length, refused: refusals.filter((r) => r != null).length })
      setDismissingAll(false)
      await refresh()
    })
  }

  const current = listed ?? []
  for (const n of current) shown.current.set(n.id, n)
  const listedIds = new Set(current.map((n) => n.id))
  // A refused row stays, in its rank, until the page is left; the rest leave with the Hub's list.
  const gone = [...shown.current.values()].filter((n) => !listedIds.has(n.id) && states[n.id]?.refusal)
  const needs = [...current, ...gone].sort((a, b) => a.rank - b.rank)

  const toRow = (n: OverviewNeed): NeedsRow => {
    const opens = n.target.type !== 'none' && n.kind !== 'main_moved'
    const onOpen = opens ? () => open.openTarget(n.target, n.agent) : null
    // One-click verbs act where they stand; a decision verb opens the item (FR-3, FR-4).
    const onVerb = n.kind === 'main_moved' ? () => act(n, markNoticeSeen) : n.kind === 'merge' ? () => act(n, retryLanding) : onOpen
    const state = states[n.id] ?? {}
    return {
      id: n.id,
      kind: n.kind,
      agent: n.agent,
      colorIndex: colorOf(n.agent),
      title: n.title,
      at: n.waiting_since ?? null,
      verb: n.action,
      onOpen,
      onVerb,
      note: n.target.type === 'none' ? 'Nothing to open: this stall names no task or thread.' : null,
      dismissable: isDismissable(n),
      busy: state.busy || (dismissingAll && isDismissable(n)),
      refusal: state.refusal ?? null,
    }
  }
  const rows = needs.map((n) =>
    listedIds.has(n.id) ? toRow(n) : { ...toRow(n), onOpen: null, onVerb: null, dismissable: false, note: 'No longer waiting on you.' },
  )

  return {
    rows,
    dismiss: (id) => {
      const need = needs.find((n) => n.id === id)
      if (need) act(need, dismissNeed)
    },
    dismissAll,
    dismissingAll,
    summary,
  }
}
