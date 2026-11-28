import * as React from 'react'
import { useAgents } from '@/api/agents'
import { dismissNeed, isDismissable, markNoticeSeen, retryLanding, useRefreshNeeds } from '@/api/needs'
import { useOverview, type OverviewNeed } from '@/api/overview'
import { QueryErrorNotice } from '@/components/common/QueryErrorNotice'
import { useConfigStore } from '@/store/configStore'
import { NeedsView, type DismissAllSummary, type NeedsRow } from './NeedsView'
import { useOverviewOpeners, type OverviewScreenProps } from './overviewLiveModel'

/** The Needs you page, wired: the Overview's one read (`GET /overview`, every need, uncapped), and
 *  each act sent through its kind's own route. A row leaves when the Hub stops listing it, never
 *  because a call returned (FR-3): every act ends by reading the Overview again. */

type RowState = { busy?: boolean; refusal?: string | null }

export function NeedsScreen(props: OverviewScreenProps) {
  const projectId = useConfigStore((state) => state.selectedProjectId)
  const overview = useOverview()
  // A failed read only loses a profile's colour; it is said, not shown blank.
  const { data: agents = [], error: agentsError, refetch: refetchAgents } = useAgents()
  const open = useOverviewOpeners(projectId ?? '', props)
  const refresh = useRefreshNeeds(projectId)
  const [states, setStates] = React.useState<Record<string, RowState>>({})
  const [dismissingAll, setDismissingAll] = React.useState(false)
  const [summary, setSummary] = React.useState<DismissAllSummary | null>(null)
  // Every need this page has shown, by id: what a confirmation named, and a refused row the Hub has
  // since stopped listing (decided elsewhere), which stays to say why its close was refused.
  const shown = React.useRef(new Map<string, OverviewNeed>())
  if (!projectId) return null

  const setRow = (id: string, state: RowState) => setStates((all) => ({ ...all, [id]: state }))
  const act = (need: OverviewNeed, run: (projectId: string, need: OverviewNeed) => Promise<string | null>) => {
    setRow(need.id, { busy: true })
    void run(projectId, need).then(async (refusal) => {
      setRow(need.id, { refusal })
      await refresh()
    })
  }
  const dismissAll = (ids: string[]) => {
    const closable = ids.map((id) => shown.current.get(id)).filter((n): n is OverviewNeed => !!n && isDismissable(n))
    setDismissingAll(true)
    setSummary(null)
    setStates((all) => ({ ...all, ...Object.fromEntries(closable.map((n) => [n.id, { busy: true }])) }))
    // Each independently: one refusal never stops the rest (FR-2).
    void Promise.all(closable.map((n) => dismissNeed(projectId, n))).then(async (refusals) => {
      setStates((all) => ({ ...all, ...Object.fromEntries(closable.map((n, i) => [n.id, { refusal: refusals[i] }])) }))
      setSummary({ closed: refusals.filter((r) => r == null).length, refused: refusals.filter((r) => r != null).length })
      setDismissingAll(false)
      await refresh()
    })
  }

  if (overview.error) {
    return (
      <div className="aw-ov-placeholder">
        <QueryErrorNotice failures={[['the Overview', overview.error, overview.refetch]]} />
      </div>
    )
  }
  if (overview.data === null) {
    return (
      <p className="aw-ov-placeholder" role="status">
        Restart the Hub to see what needs you here.
      </p>
    )
  }
  if (!overview.data) {
    return (
      <p className="aw-ov-placeholder aw-delayed" role="status">
        Loading what needs you…
      </p>
    )
  }

  const listed = overview.data.needs
  for (const n of listed) shown.current.set(n.id, n)
  const listedIds = new Set(listed.map((n) => n.id))
  // A refused row stays, in its rank, until the page is left; the rest leave with the Hub's list.
  const gone = [...shown.current.values()].filter((n) => !listedIds.has(n.id) && states[n.id]?.refusal)
  const needs = [...listed, ...gone].sort((a, b) => a.rank - b.rank)
  const rows: NeedsRow[] = needs.map((n) => (listedIds.has(n.id) ? toRow(n) : goneRow(n)))
  function goneRow(n: OverviewNeed): NeedsRow {
    return { ...toRow(n), onOpen: null, onVerb: null, dismissable: false, note: 'No longer waiting on you.' }
  }
  function toRow(n: OverviewNeed): NeedsRow {
    const opens = n.target.type !== 'none' && n.kind !== 'main_moved'
    const onOpen = opens ? () => open.openTarget(n.target, n.agent) : null
    const onVerb =
      n.kind === 'main_moved' ? () => act(n, markNoticeSeen) : n.kind === 'merge' ? () => act(n, retryLanding) : onOpen
    const state = states[n.id] ?? {}
    return {
      id: n.id,
      kind: n.kind,
      agent: n.agent,
      colorIndex: n.agent ? agents.find((a) => a.name === n.agent)?.color_index : undefined,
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

  return (
    <>
      <QueryErrorNotice failures={[['the profiles', agentsError, refetchAgents]]} />
      <NeedsView
        rows={rows}
        now={new Date()}
        onDismiss={(id) => {
          const need = needs.find((n) => n.id === id)
          if (need) act(need, dismissNeed)
        }}
        onDismissAll={dismissAll}
        dismissingAll={dismissingAll}
        summary={summary}
        onBack={() => props.onNavigate('overview')}
      />
    </>
  )
}
