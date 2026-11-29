import { useState } from 'react'
import { readableApiError } from '@/api/client'
import {
  fetchHistoryPreview,
  useChooseArchiveFolder,
  useHistorySettings,
  useUpdateHistoryPolicy,
  type HistoryAction,
  type HistoryKind,
} from '@/api/history'
import { SettingsLoading, SettingsNotice, SettingsPage } from '@/components/ui/settings'
import { toast } from '@/lib/toast'
import { useConfigStore } from '@/store/configStore'
import { HistorySettings } from '../HistorySettings'
import { KIND_LABELS, type PendingShortening } from '../historyView'

const HEADING = { icon: 'archive', title: 'History', description: 'How long each kind of history stays in the live database.' }

/** Project settings → History, on the Hub. A window that gets shorter is previewed first and saved
 *  with `confirm_removal` only when the user confirms; anything else applies on change. */
export function HistorySection() {
  const projectId = useConfigStore((state) => state.selectedProjectId)
  const { data: settings, error, refetch } = useHistorySettings()
  const update = useUpdateHistoryPolicy()
  const folder = useChooseArchiveFolder()
  const [pending, setPending] = useState<PendingShortening | null>(null)
  const [checking, setChecking] = useState<HistoryKind['kind'] | null>(null)
  const [failure, setFailure] = useState<string | null>(null)
  const [resetKey, setResetKey] = useState(0)

  if (error && !settings) {
    return (
      <SettingsPage {...HEADING}>
        <SettingsNotice tone="error" title="History settings could not be loaded." action={{ label: 'Retry', onClick: () => void refetch() }}>
          <p>{readableApiError(error, 'The Hub did not return a reason.')}</p>
        </SettingsNotice>
      </SettingsPage>
    )
  }
  if (!settings || !projectId) {
    return (
      <SettingsPage {...HEADING}>
        <SettingsLoading label="Loading history settings" rows={6} />
      </SettingsPage>
    )
  }

  const refused = (err: unknown, fallback: string) => {
    const reason = readableApiError(err, fallback)
    setFailure(reason)
    toast({ title: 'Not saved', description: reason, tone: 'error' })
  }

  const save = (
    kind: HistoryKind,
    input: { window_days?: number | null; action?: HistoryAction; confirm_removal?: boolean },
    said: string,
    done?: () => void,
  ) => {
    setFailure(null)
    update.mutate(
      { kind: kind.kind, input },
      {
        onSuccess: () => {
          done?.()
          toast({ title: said, tone: 'success' })
        },
        onError: (err) => {
          done?.()
          refused(err, 'The setting could not be saved.')
        },
      },
    )
  }

  const changeWindow = async (kind: HistoryKind, days: number | null) => {
    const target = days ?? kind.window_days_default
    if (target >= kind.window_days) {
      save(kind, { window_days: days }, `${KIND_LABELS[kind.kind]} kept for ${target} days`)
      return
    }
    setFailure(null)
    setChecking(kind.kind)
    try {
      const preview = await fetchHistoryPreview(projectId, kind.kind, target)
      setPending({ kind: kind.kind, from: kind.window_days, to: target, preview })
    } catch (err) {
      setResetKey((key) => key + 1)
      refused(err, 'What would leave could not be worked out, so the window was not changed.')
    } finally {
      setChecking(null)
    }
  }

  const confirm = () => {
    if (!pending) return
    const kind = settings.kinds.find((item) => item.kind === pending.kind)
    if (!kind) return
    save(kind, { window_days: pending.to, confirm_removal: true }, `${KIND_LABELS[kind.kind]} kept for ${pending.to} days`, () => setPending(null))
  }

  return (
    <HistorySettings
      settings={settings}
      now={new Date()}
      pending={pending}
      resetKey={resetKey}
      checking={checking}
      saving={update.isPending}
      notices={
        <>
          {failure ? (
            <SettingsNotice tone="error" title="That change was not saved." testId="history-refusal">
              <p>{failure}</p>
            </SettingsNotice>
          ) : null}
          {folder.data?.warning ? (
            <SettingsNotice tone="warning" title="Archive folder changed" testId="history-folder-warning">
              <p>{folder.data.warning}</p>
            </SettingsNotice>
          ) : null}
        </>
      }
      onWindow={(kind, days) => void changeWindow(kind, days)}
      onAction={(kind, action) => save(kind, { action }, `${KIND_LABELS[kind.kind]}: ${action === 'archive' ? 'archived first' : 'deleted'}`)}
      onConfirmShortening={confirm}
      onCancelShortening={() => {
        setPending(null)
        setResetKey((key) => key + 1)
      }}
      onFolder={(value) => {
        setFailure(null)
        folder.mutate(value, {
          onSuccess: () => toast({ title: value ? 'Archive folder changed' : 'Archive folder back to the default', tone: 'success' }),
          onError: (err) => refused(err, 'The folder could not be used.'),
        })
      }}
    />
  )
}
