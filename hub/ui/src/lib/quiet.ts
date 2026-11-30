import type { RunningRun } from '@/api/agents'
import { formatDuration } from '@/lib/format'
import { hubDate } from '@/lib/hubTime'

/** What a quiet turn's notice says. The turn is still running: this is a sign to look, never a
 *  verdict, and ending it stays the operator's (Stop). */
export function quietWords(quiet: { quiet_since: string }, now: Date = new Date()): string {
  const seconds = Math.max(0, (now.getTime() - hubDate(quiet.quiet_since).getTime()) / 1000)
  return `Nothing from the harness for ${formatDuration(seconds)}. The turn is still running; press Stop to end it.`
}

/** The notice of an agent's quiet running turn, or undefined when none is quiet. */
export function quietOfRuns(runs: RunningRun[] | undefined, now: Date = new Date()): { text: string } | undefined {
  const quiet = (runs ?? []).find((r) => r.quiet)?.quiet
  return quiet ? { text: quietWords(quiet, now) } : undefined
}
