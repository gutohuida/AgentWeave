import type { HistoryAction, HistoryKind, HistoryKindName, HistoryPreview } from '@/api/history'
import { formatCount } from '@/lib/format'

export const KIND_LABELS: Record<HistoryKindName, string> = {
  traces: 'Traces',
  test_results: 'Test results',
  agent_output: 'Run output',
  event_log: 'Event log',
}

export const ACTION_LABELS: Record<HistoryAction, string> = { delete: 'Delete', archive: 'Archive first' }

/** A window shortened but not yet saved, with the preview the user is asked about. */
export interface PendingShortening {
  kind: HistoryKindName
  from: number
  to: number
  preview: HistoryPreview
}

export function megabytes(value: number): string {
  return value < 0.1 && value > 0 ? '<0.1 MB' : `${value.toLocaleString(undefined, { maximumFractionDigits: 1 })} MB`
}

/** What the preview says will happen, in words that name where the rows go. */
export function previewSentence(pending: PendingShortening, archivePath: string | null): string {
  const { preview } = pending
  const rows = `${formatCount(preview.rows)} ${preview.rows === 1 ? 'row' : 'rows'} (about ${megabytes(preview.approx_mb)})`
  if (preview.rows === 0) return `Nothing is older than ${pending.to} days now, so no rows leave at the next pass.`
  return preview.action === 'archive'
    ? `At the next pass ${rows} older than ${pending.to} days will leave the live database and be copied to the archive${archivePath ? ` at ${archivePath}` : ''}.`
    : `At the next pass ${rows} older than ${pending.to} days will be deleted. They are not archived and cannot be recovered.`
}

export function archiveStateWords(kind: HistoryKind): string {
  if (kind.archive_state === 'active') return 'Archive active'
  if (kind.archive_state === 'stopped') return `Archive stopped${kind.archive_stopped_reason ? `: ${kind.archive_stopped_reason}` : ''}`
  return 'Archive not used'
}
