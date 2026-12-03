import { formatDateTime, formatIn } from '@/lib/format'
import { hubDate } from '@/lib/hubTime'

/** `GET /api/v1/usage-windows` (spec spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate,
 *  Contract): the newest Claude subscription reading on the Hub, whatever its project. */
export interface UsageWindow {
  utilization: number
  resets_at: string
}

export interface UsageWindowsReading {
  observed_at: string
  source_project_id: string
  five_hour: UsageWindow
  seven_day: UsageWindow
}

export interface UsageWindowBar {
  key: 'five_hour' | 'seven_day'
  label: string
  /** 0 to 100; 0 once the window's reset has passed since the reading (FR-18). */
  percent: number
  reset: boolean
  /** "resets in 3h", or "reset Dec 2, 15:00" once passed. */
  when: string
  whenExact: string
}

function barOf(key: UsageWindowBar['key'], label: string, window: UsageWindow, now: Date): UsageWindowBar {
  const resetsAt = hubDate(window.resets_at)
  const reset = resetsAt.getTime() <= now.getTime()
  const percent = reset ? 0 : Math.max(0, Math.min(100, Math.round(window.utilization * 100)))
  return {
    key,
    label,
    percent,
    reset,
    when: reset ? `reset ${formatDateTime(resetsAt, now)}` : `resets ${formatIn(resetsAt, now)}`,
    whenExact: formatDateTime(resetsAt, now),
  }
}

export function presentUsageWindows(reading: UsageWindowsReading | null | undefined, now: Date): UsageWindowBar[] | null {
  if (!reading) return null
  return [barOf('five_hour', '5-hour limit', reading.five_hour, now), barOf('seven_day', '7-day limit', reading.seven_day, now)]
}

/** A bar's fill by level; the percentage is always printed beside it, so colour is never alone. */
export function usageColor(percent: number): string {
  if (percent >= 90) return 'var(--red)'
  if (percent >= 70) return 'var(--amber)'
  return 'var(--blue)'
}

/** Browser storage key for a closed panel, holding the `observed_at` it was closed at (Contract). */
export const USAGE_PANEL_DISMISSED_KEY = 'aw.usageWindows.dismissedObservedAt'

/** Closed only while the newest reading is the one it was closed at: a newer run shows it again. */
export function usagePanelDismissed(reading: UsageWindowsReading | null | undefined, dismissedAt: string | null): boolean {
  return reading != null && dismissedAt === reading.observed_at
}
