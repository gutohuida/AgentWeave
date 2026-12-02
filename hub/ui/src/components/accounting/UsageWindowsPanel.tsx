import { Icon } from '@/components/common/Icon'
import { formatAgoLong, formatDateTime } from '@/lib/format'
import { UsageWindowBars } from './UsageWindowBars'
import type { UsageWindowsReading } from './usageWindows'
import '@/styles/spend.css'

/** The Overview's Claude usage panel (FR-17): shown once a subscription run has been seen, kept while
 *  the reading goes stale, closable until a newer reading arrives. Presentational: the container
 *  decides whether it is closed (design D5). */
export function UsageWindowsPanel({
  reading,
  now,
  onClose,
}: {
  reading: UsageWindowsReading | null | undefined
  now: Date
  onClose: () => void
}) {
  if (!reading) return null
  return (
    <section className="aw-usage-panel" aria-label="Claude subscription usage" data-testid="usage-windows-panel">
      <header className="aw-usage-panel-head">
        <span className="aw-usage-panel-title">Claude subscription usage</span>
        <span className="aw-usage-panel-age" title={formatDateTime(reading.observed_at, now)}>
          read {formatAgoLong(reading.observed_at, now)}
        </span>
        <button type="button" data-slot="usage-panel-close" className="aw-usage-panel-close" aria-label="Close Claude usage" onClick={onClose}>
          <Icon name="close" size={14} />
        </button>
      </header>
      <UsageWindowBars reading={reading} now={now} />
      <p className="aw-usage-panel-note">From the newest Claude run on this Hub, in any project. Closing hides it until the next run.</p>
    </section>
  )
}
