import { useAgents } from '@/api/agents'
import { useOverview } from '@/api/overview'
import { QueryErrorNotice } from '@/components/common/QueryErrorNotice'
import { useConfigStore } from '@/store/configStore'
import { NeedsView } from './NeedsView'
import { useOverviewOpeners, type OverviewScreenProps } from './overviewLiveModel'
import { useNeedRows } from './useNeedRows'

/** The Needs you page, wired: the Overview's one read (`GET /overview`, every need, uncapped), and
 *  each act sent through its kind's own route (`useNeedRows`, shared with the Overview's rows). */

export function NeedsScreen(props: OverviewScreenProps) {
  const projectId = useConfigStore((state) => state.selectedProjectId)
  const overview = useOverview()
  // A failed read only loses a profile's colour; it is said, not shown blank.
  const { data: agents = [], error: agentsError, refetch: refetchAgents } = useAgents()
  const open = useOverviewOpeners(projectId ?? '', props)
  const needs = useNeedRows(projectId, overview.data?.needs, open, (name) =>
    name ? agents.find((a) => a.name === name)?.color_index : undefined,
  )
  if (!projectId) return null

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

  return (
    <>
      <QueryErrorNotice failures={[['the profiles', agentsError, refetchAgents]]} />
      <NeedsView
        rows={needs.rows}
        now={new Date()}
        onDismiss={needs.dismiss}
        onDismissAll={needs.dismissAll}
        dismissingAll={needs.dismissingAll}
        summary={needs.summary}
        onBack={() => props.onNavigate('overview')}
      />
    </>
  )
}
