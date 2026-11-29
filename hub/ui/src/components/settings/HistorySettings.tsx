import * as React from 'react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent } from '@/components/ui/dialog'
import { Segmented } from '@/components/ui/segmented'
import { SettingsGroup, SettingsPage, SettingsRow } from '@/components/ui/settings'
import type { HistoryAction, HistoryArchive, HistoryKind, HistoryKindName, HistorySettings as Settings } from '@/api/history'
import { formatCount, formatDateTime } from '@/lib/format'
import { hubDate } from '@/lib/hubTime'
import { ACTION_LABELS, KIND_LABELS, archiveStateWords, megabytes, previewSentence, type PendingShortening } from './historyView'
import { CommittedInput } from './CommittedInput'
import { wholeNumber } from './settingsOptions'

/**
 * Project settings → History (`history-stays-bounded`, FR-9, FR-12, FR-14). One group per kind of
 * history with its figures as the last pass measured them, its window, and what happens to rows
 * that leave it. Figures are stored, never counted on open (vault src-0b85ea5a1d1d P1: density,
 * chrome receding; P6-style state words in plain language rather than codes).
 */

function figures(kind: HistoryKind, now: Date): string {
  if (kind.measured_at === null || kind.rows === null) return 'Not measured yet — the next pass measures it.'
  const oldest = kind.oldest_at ? `oldest ${formatDateTime(kind.oldest_at, now)}` : 'nothing held'
  return `${formatCount(kind.rows)} rows · ${megabytes(kind.approx_mb ?? 0)} · ${oldest} · measured ${formatDateTime(hubDate(kind.measured_at), now)}`
}

export function HistorySettings({
  settings,
  now,
  notices,
  resetKey = 0,
  pending,
  checking,
  saving,
  onWindow,
  onAction,
  onConfirmShortening,
  onCancelShortening,
  onFolder,
}: {
  settings: Settings
  now: Date
  notices?: React.ReactNode
  /** Changes when a typed window was not saved, so its field goes back to the stored value. */
  resetKey?: number
  pending: PendingShortening | null
  /** A preview is being fetched for the kind. */
  checking: HistoryKindName | null
  saving: boolean
  onWindow: (kind: HistoryKind, days: number | null) => void
  onAction: (kind: HistoryKind, action: HistoryAction) => void
  onConfirmShortening: () => void
  onCancelShortening: () => void
  onFolder: (folder: string | null) => void
}) {
  const { archive } = settings
  return (
    <SettingsPage
      icon="archive"
      title="History"
      description="How long each kind of history stays in the live database. Older rows are deleted, or copied to this project's archive first."
    >
      {notices}
      {settings.kinds.map((kind) => (
        <SettingsGroup key={kind.kind} title={KIND_LABELS[kind.kind]}>
          <SettingsRow
            label="Held now"
            description={figures(kind, now)}
            control={<span className="aw-row-value" data-testid={`history-rows-${kind.kind}`}>{kind.rows === null ? '—' : `${formatCount(kind.rows)} rows`}</span>}
          />
          <SettingsRow
            label="Keep for"
            htmlFor={`history-window-${kind.kind}`}
            description={`Rows older than this leave. The default is ${kind.window_days_default} days.`}
            changed={kind.window_days_chosen}
            origin={{ kind: 'changed', other: `${kind.window_days_default} days` }}
            onReset={() => onWindow(kind, null)}
            control={
              <CommittedInput
                key={resetKey}
                id={`history-window-${kind.kind}`}
                numeric
                width={72}
                suffix="days"
                disabled={checking === kind.kind || saving}
                value={String(kind.window_days)}
                validate={wholeNumber(1, 3650, 'days')}
                onCommit={(value) => onWindow(kind, Number(value))}
              />
            }
          />
          <SettingsRow
            label="When rows leave"
            description={`${archiveStateWords(kind)}.`}
            changed={kind.action_chosen}
            origin={{ kind: 'changed', other: ACTION_LABELS[kind.action_default] }}
            control={
              <Segmented
                label={`${KIND_LABELS[kind.kind]}: when rows leave`}
                value={kind.action}
                onChange={(action) => onAction(kind, action)}
                options={[
                  { value: 'delete', label: ACTION_LABELS.delete },
                  { value: 'archive', label: ACTION_LABELS.archive },
                ]}
              />
            }
          />
        </SettingsGroup>
      ))}
      <ArchiveFolder archive={archive} onFolder={onFolder} />
      <Dialog open={pending !== null} onOpenChange={(open) => !open && onCancelShortening()}>
        {pending ? (
          <DialogContent
            title={`Keep ${KIND_LABELS[pending.kind].toLowerCase()} for ${pending.to} days instead of ${pending.from}?`}
            description={previewSentence(pending, archive.path)}
            footer={
              <>
                <Button variant="ghost" size="sm" onClick={onCancelShortening}>
                  Cancel
                </Button>
                <Button variant={pending.preview.action === 'delete' && pending.preview.rows > 0 ? 'destructive' : 'primary'} size="sm" disabled={saving} onClick={onConfirmShortening} data-testid="history-confirm">
                  {pending.preview.action === 'archive' ? 'Shorten and archive' : 'Shorten'}
                </Button>
              </>
            }
          >
            <p className="text-xs" style={{ color: 'var(--text-3)' }} data-testid="history-preview-figures">
              {formatCount(pending.preview.rows)} rows · {megabytes(pending.preview.approx_mb)} ·{' '}
              {pending.preview.action === 'archive' ? 'archived' : 'deleted'}
            </p>
          </DialogContent>
        ) : null}
      </Dialog>
    </SettingsPage>
  )
}

function ArchiveFolder({ archive, onFolder }: { archive: HistoryArchive; onFolder: (folder: string | null) => void }) {
  return (
    <SettingsGroup title="Archive" description="Rows that are archived are copied here before they leave. The archive keeps everything; it has no window of its own.">
      <SettingsRow
        label="Archive folder"
        htmlFor="history-archive-folder"
        description={
          archive.path
            ? `${archive.path} — ${archive.exists && archive.size_mb !== null ? megabytes(archive.size_mb) : 'not written yet'}`
            : 'No archive location is available.'
        }
        changed={!archive.folder_default}
        onReset={() => onFolder(null)}
        origin={{ kind: 'changed', other: 'beside the Hub’s data' }}
        control={
          <CommittedInput
            id="history-archive-folder"
            width={280}
            placeholder="Folder"
            value={archive.folder ?? ''}
            validate={(draft) => (draft.trim() ? null : 'Name a folder, or use reset for the default.')}
            onCommit={(value) => onFolder(value)}
          />
        }
      >
        {archive.previous_path ? (
          <p className="aw-row-note" data-testid="history-previous-archive">
            The previous archive at {archive.previous_path} is no longer written to. It is left where it is.
          </p>
        ) : null}
      </SettingsRow>
    </SettingsGroup>
  )
}
