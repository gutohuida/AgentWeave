import { presentUsageWindows, usageColor, type UsageWindowsReading } from './usageWindows'
import '@/styles/spend.css'

/** The Claude subscription's five-hour and seven-day windows as two bars, each with its percentage
 *  and reset (FR-16, FR-17, FR-18). Used in the context gauge's hover and the Overview's panel. */
export function UsageWindowBars({ reading, now }: { reading: UsageWindowsReading | null | undefined; now: Date }) {
  const bars = presentUsageWindows(reading, now)
  if (!bars) return null
  return (
    <span className="aw-usage-bars" data-testid="usage-windows">
      {bars.map((bar) => (
        <span key={bar.key} className="aw-usage-bar" data-window={bar.key} data-reset={bar.reset || undefined}>
          <span className="aw-usage-bar-head">
            <span>{bar.label}</span>
            <b>{bar.percent}%</b>
          </span>
          <span
            className="aw-usage-bar-track"
            role="meter"
            aria-label={`${bar.label} used`}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={bar.percent}
          >
            <span style={{ width: `${bar.percent}%`, background: usageColor(bar.percent) }} />
          </span>
          <span className="aw-usage-bar-when" title={bar.whenExact}>
            {bar.when}
          </span>
        </span>
      ))}
    </span>
  )
}
