import * as React from 'react'
import { useQuery } from '@tanstack/react-query'
import { getJson } from './client'
import { useConfigStore } from '@/store/configStore'
import {
  USAGE_PANEL_DISMISSED_KEY,
  usagePanelDismissed,
  type UsageWindowsReading,
} from '@/components/accounting/usageWindows'

export const USAGE_WINDOWS_KEY = ['usage-windows'] as const

/** The newest Claude subscription reading on the Hub, whatever its project (design D5). It is
 *  refetched with the run events that already refresh turn usage and when the window regains focus
 *  (D7). Null until a subscription run has been seen, or on a Hub older than the route. */
export function useUsageWindows() {
  const isConfigured = useConfigStore((state) => state.isConfigured)
  return useQuery<UsageWindowsReading | null>({
    queryKey: USAGE_WINDOWS_KEY,
    queryFn: () =>
      getJson<{ reading: UsageWindowsReading | null }>('/api/v1/usage-windows').then(
        (body) => body.reading ?? null,
        (error: unknown) => {
          if ((error as { status?: number })?.status === 404) return null
          throw error
        },
      ),
    enabled: isConfigured,
    refetchOnWindowFocus: true,
  })
}

/** The clock the reset-to-0 rule reads: re-rendered on a one-minute timer, so a window whose reset
 *  passes turns to 0 without a request (D7, FR-18). */
export function useMinuteClock(): Date {
  const [now, setNow] = React.useState(() => new Date())
  React.useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 60_000)
    return () => window.clearInterval(timer)
  }, [])
  return now
}

function readDismissed(): string | null {
  try {
    return window.localStorage.getItem(USAGE_PANEL_DISMISSED_KEY)
  } catch {
    return null
  }
}

/** Whether the Overview's panel is closed, and the action that closes it. Closing stores the
 *  `observed_at` it was closed at, so a newer reading shows it again with no reload. */
export function useUsagePanelDismissal(reading: UsageWindowsReading | null | undefined) {
  const [dismissedAt, setDismissedAt] = React.useState<string | null>(readDismissed)
  const close = React.useCallback(() => {
    if (!reading) return
    try {
      window.localStorage.setItem(USAGE_PANEL_DISMISSED_KEY, reading.observed_at)
    } catch {
      // Storage unavailable: closed for this page only.
    }
    setDismissedAt(reading.observed_at)
  }, [reading])
  return { closed: usagePanelDismissed(reading, dismissedAt), close }
}
