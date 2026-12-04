import * as React from 'react'
import type { SettingsProposal, SettingsProposalEntry, SettingsProposalRefusal } from '@/api/settingsProposals'
import { Icon } from '@/components/common/Icon'
import { Button } from '@/components/ui/button'
import { Input, Textarea } from '@/components/ui/input'
import { MenuSelect } from '@/components/ui/menu'
import { Switch } from '@/components/ui/switch'
import { formatAgo, formatDateTime } from '@/lib/format'
import {
  applyBody,
  decidedByLabel,
  draftValue,
  formatSettingValue,
  groupEntries,
  isEdited,
  keptEntries,
  proposedByLabel,
  valueKind,
  type ProposalDraft,
} from './settingsProposalModel'
import '@/styles/settings-proposals.css'

export interface SettingsProposalCardProps {
  proposal: SettingsProposal
  /** This view's edits and removals. The container holds it; nothing is saved until Apply. */
  draft: ProposalDraft
  onDraftChange: (draft: ProposalDraft) => void
  /** Apply the settings left in the card, as edited. All or nothing (FR-9). */
  onApply: (entries: ReturnType<typeof applyBody>['body']['entries']) => void
  onDiscard: () => void
  /** Which request is in flight; both controls wait for it. */
  pending?: 'apply' | 'discard' | null
  /** The settings a refused Apply named; nothing was saved, and the draft stays as it was. */
  refusals?: SettingsProposalRefusal[] | null
  /** Any other failure to apply or discard, in words. */
  error?: string | null
  /** In the conversation the agent is implied; on Overview the card says who and links back. */
  place: 'conversation' | 'overview'
  onOpenConversation?: () => void
  now: Date
}

const STATUS: Record<SettingsProposal['status'], { label: string; icon: string }> = {
  open: { label: 'Waiting for you', icon: 'hand' },
  applied: { label: 'Applied', icon: 'check_circle' },
  discarded: { label: 'Discarded', icon: 'block' },
}

/** One settings proposal: every setting an agent would change, with what it is now, what the agent
 *  proposes and why (FR-5, FR-6, FR-7). While open, the operator edits values, removes rows and
 *  applies or discards it (FR-15); once decided it is a record of who did what. The same component
 *  is the object in the conversation and the row on Overview (FR-14). Presentational. */
export function SettingsProposalCard({
  proposal,
  draft,
  onDraftChange,
  onApply,
  onDiscard,
  pending = null,
  refusals = null,
  error = null,
  place,
  onOpenConversation,
  now,
}: SettingsProposalCardProps) {
  const open = proposal.status === 'open'
  const busy = pending !== null
  const kept = open ? keptEntries(proposal, draft) : proposal.entries
  const removed = open ? proposal.entries.filter((e) => draft.removed.includes(e.setting)) : []
  const { body, errors } = applyBody(proposal, draft)
  const refusedBy = new Map((refusals ?? []).map((r) => [r.setting, r]))
  const status = STATUS[proposal.status]
  const by = proposedByLabel(proposal)
  const titleId = React.useId()
  const applyCount = body.entries.length
  const canApply = open && applyCount > 0 && Object.keys(errors).length === 0 && !busy

  const setValue = (setting: string, value: string | boolean) =>
    onDraftChange({ ...draft, values: { ...draft.values, [setting]: value } })
  const resetValue = (setting: string) => {
    const values = { ...draft.values }
    delete values[setting]
    onDraftChange({ ...draft, values })
  }
  const remove = (setting: string) => onDraftChange({ ...draft, removed: [...draft.removed, setting] })
  const putBack = (setting: string) => onDraftChange({ ...draft, removed: draft.removed.filter((s) => s !== setting) })

  return (
    <article
      className="aw-sprop"
      data-status={proposal.status}
      data-place={place}
      data-testid="settings-proposal"
      data-proposal-id={proposal.id}
      aria-labelledby={titleId}
    >
      <header className="aw-sprop-head">
        <Icon name="settings" size={14} className="aw-sprop-head-icon" />
        <h3 id={titleId} className="aw-sprop-title">
          {place === 'overview' || proposal.source === 'manager' ? `${by} proposes` : 'Proposed'} a settings change
        </h3>
        <time className="aw-sprop-when" dateTime={proposal.created_at} title={formatDateTime(proposal.created_at, now)}>
          {formatAgo(proposal.created_at, now)}
        </time>
        <span className="aw-sprop-status" data-status={proposal.status} role="status">
          <Icon name={status.icon} size={12} />
          {status.label}
        </span>
      </header>

      {proposal.summary ? <p className="aw-sprop-summary">{proposal.summary}</p> : null}

      {place === 'overview' && proposal.conversation_id && onOpenConversation ? (
        <button type="button" data-slot="sprop-open-conversation" className="aw-sprop-link aw-sprop-from" onClick={onOpenConversation}>
          Open the conversation with {by}
        </button>
      ) : null}

      <div className="aw-sprop-cols" aria-hidden="true">
        <span>Setting</span>
        <span>Now</span>
        <span>{open ? 'Proposed' : proposal.status === 'applied' ? 'Saved' : 'Proposed'}</span>
        <span />
      </div>

      {groupEntries(kept).map(({ group, entries }) => (
        <section key={group} className="aw-sprop-group" aria-label={group}>
          <h4 className="aw-sprop-group-name">{group}</h4>
          {entries.map((entry) => (
            <Row
              key={entry.setting}
              entry={entry}
              proposal={proposal}
              draft={draft}
              by={by}
              busy={busy}
              parseError={errors[entry.setting] ?? null}
              refusal={refusedBy.get(entry.setting) ?? null}
              onValue={(v) => setValue(entry.setting, v)}
              onReset={() => resetValue(entry.setting)}
              onRemove={() => remove(entry.setting)}
            />
          ))}
        </section>
      ))}

      {removed.length > 0 ? (
        <ul className="aw-sprop-removed" aria-label="Removed from this proposal">
          {removed.map((entry) => (
            <li key={entry.setting}>
              <Icon name="remove_circle" size={12} />
              <span>
                Removed: {entry.group} ▸ {entry.label}
              </span>
              <button
                type="button"
                data-slot="sprop-put-back"
                className="aw-sprop-link"
                disabled={busy}
                aria-label={`Put ${entry.label} back in the proposal`}
                onClick={() => putBack(entry.setting)}
              >
                Put back
              </button>
            </li>
          ))}
        </ul>
      ) : null}

      {refusals && refusals.length > 0 ? (
        <p className="aw-sprop-alert" role="alert" data-testid="settings-proposal-refused">
          <Icon name="error" size={14} />
          <span>
            Nothing was saved. {refusals.length === 1 ? `${refusals[0]!.label} was refused` : `${refusals.length} settings were refused`}
            ; change or remove {refusals.length === 1 ? 'it' : 'them'} and apply again.
          </span>
        </p>
      ) : null}
      {error ? (
        <p className="aw-sprop-alert" role="alert">
          <Icon name="error" size={14} />
          <span>{error}</span>
        </p>
      ) : null}

      <footer className="aw-sprop-foot">
        {open ? (
          <>
            <span className="aw-sprop-foot-note">
              {applyCount === 0
                ? 'Every setting was removed. Put one back, or discard the proposal.'
                : 'Apply saves every setting above, or none.'}
            </span>
            <Button
              variant="ghost"
              size="sm"
              disabled={busy}
              aria-label="Discard settings proposal"
              data-testid="settings-proposal-discard"
              onClick={onDiscard}
            >
              {pending === 'discard' ? 'Discarding…' : 'Discard'}
            </Button>
            <Button
              variant="primary"
              size="sm"
              disabled={!canApply}
              aria-label="Apply settings proposal"
              data-testid="settings-proposal-apply"
              onClick={() => onApply(body.entries)}
            >
              {pending === 'apply' ? 'Applying…' : applyCount === 1 ? 'Apply 1 setting' : `Apply ${applyCount} settings`}
            </Button>
          </>
        ) : (
          <span className="aw-sprop-foot-note">
            {status.label} by {decidedByLabel(proposal.decided_by)}
            {proposal.decided_at ? (
              <>
                {' · '}
                <time dateTime={proposal.decided_at}>{formatDateTime(proposal.decided_at, now)}</time>
              </>
            ) : null}
          </span>
        )}
      </footer>
    </article>
  )
}

function Row({
  entry,
  proposal,
  draft,
  by,
  busy,
  parseError,
  refusal,
  onValue,
  onReset,
  onRemove,
}: {
  entry: SettingsProposalEntry
  proposal: SettingsProposal
  draft: ProposalDraft
  by: string
  busy: boolean
  parseError: string | null
  refusal: SettingsProposalRefusal | null
  onValue: (value: string | boolean) => void
  onReset: () => void
  onRemove: () => void
}) {
  const open = proposal.status === 'open'
  const edited = open && isEdited(entry, draft)
  const notApplied = proposal.status === 'applied' && !entry.applied
  return (
    <div
      className="aw-sprop-row"
      data-testid="settings-proposal-row"
      data-setting={entry.setting}
      data-refused={refusal ? 'true' : undefined}
      data-changed={entry.changed_since_proposal ? 'true' : undefined}
    >
      <span className="aw-sprop-label" title={entry.setting}>
        {entry.label}
      </span>
      <span className="aw-sprop-now" data-tabular>
        <span className="aw-sprop-cell-name">Now </span>
        {formatSettingValue(entry.current_value, entry)}
      </span>
      <span className="aw-sprop-proposed">
        {open ? <span className="aw-sprop-cell-name">Proposed</span> : null}
        {open ? (
          <Editor entry={entry} value={draftValue(entry, draft)} busy={busy} invalid={Boolean(parseError || refusal)} onValue={onValue} />
        ) : (
          <span data-tabular className={notApplied ? 'aw-sprop-muted' : undefined}>
            <span className="aw-sprop-cell-name">{proposal.status === 'applied' ? 'Saved ' : 'Proposed '}</span>
            {proposal.status === 'applied'
              ? notApplied
                ? 'Removed before Apply'
                : formatSettingValue(entry.applied_value, entry)
              : formatSettingValue(entry.proposed_value, entry)}
          </span>
        )}
      </span>
      <span className="aw-sprop-row-action">
        {open ? (
          <Button
            variant="ghost"
            size="icon-xs"
            disabled={busy}
            aria-label={`Remove ${entry.label} from the proposal`}
            title="Remove from this proposal"
            onClick={onRemove}
          >
            <Icon name="close" size={13} />
          </Button>
        ) : null}
      </span>

      <p className="aw-sprop-purpose">
        <span className="aw-sprop-purpose-by">Why:</span> {entry.purpose}
      </p>

      {entry.changed_since_proposal && open ? (
        <p className="aw-sprop-note" data-tone="warn">
          <Icon name="warning" size={12} />
          <span>
            Changed since proposed: it was {formatSettingValue(entry.value_at_proposal, entry)} when {by === 'The Hub’s manager' ? 'this was proposed' : `${by} proposed this`}, and is{' '}
            {formatSettingValue(entry.current_value, entry)} now.
          </span>
        </p>
      ) : null}
      {edited ? (
        <p className="aw-sprop-note">
          <Icon name="edit" size={12} />
          <span>
            You changed this. {by === 'The Hub’s manager' ? 'Proposed' : `${by} proposed`} {formatSettingValue(entry.proposed_value, entry)}.
          </span>
          <button type="button" data-slot="sprop-reset" className="aw-sprop-link" disabled={busy} aria-label={`Use the proposed ${entry.label}`} onClick={onReset}>
            Use that
          </button>
        </p>
      ) : null}
      {parseError ? (
        <p className="aw-sprop-note" data-tone="error">
          <Icon name="error" size={12} />
          <span>{parseError}</span>
        </p>
      ) : null}
      {refusal ? (
        <p className="aw-sprop-note" data-tone="error" data-testid="settings-proposal-refusal">
          <Icon name="error" size={12} />
          <span>Refused: {refusal.reason}</span>
        </p>
      ) : null}
    </div>
  )
}

function Editor({
  entry,
  value,
  busy,
  invalid,
  onValue,
}: {
  entry: SettingsProposalEntry
  value: string | boolean
  busy: boolean
  invalid: boolean
  onValue: (value: string | boolean) => void
}) {
  const kind = valueKind(entry)
  const name = `Proposed ${entry.label}`
  if (kind === 'boolean') {
    return (
      <span className="aw-sprop-switch">
        <Switch size="sm" checked={value === true} disabled={busy} aria-label={name} onCheckedChange={onValue} />
        <span>{value === true ? 'On' : 'Off'}</span>
      </span>
    )
  }
  if (kind === 'choice') {
    // "Not set" is a choice of its own where the setting may be unset; '' is its stored stand-in.
    const options = [
      ...(entry.nullable ? [{ value: '', label: 'Not set' }] : []),
      ...(entry.options ?? []).map((o) => ({ value: o.value, label: o.label, detail: o.description ?? undefined })),
    ]
    return (
      <MenuSelect
        value={String(value)}
        onChange={onValue}
        options={options}
        label={name}
        disabled={busy}
        maxWidth={320}
        testId="settings-proposal-choice"
      />
    )
  }
  if (kind === 'list' || kind === 'structured') {
    const text = String(value)
    return (
      <Textarea
        className="aw-sprop-input"
        data-kind={kind}
        aria-label={name}
        aria-invalid={invalid || undefined}
        rows={Math.min(6, Math.max(2, text.split('\n').length))}
        placeholder={kind === 'list' ? 'One per line' : undefined}
        disabled={busy}
        value={text}
        onChange={(e) => onValue(e.target.value)}
      />
    )
  }
  return (
    <Input
      className="aw-sprop-input"
      data-kind={kind}
      data-tabular={kind === 'number' ? '' : undefined}
      inputMode={kind === 'number' ? 'decimal' : undefined}
      aria-label={name}
      aria-invalid={invalid || undefined}
      placeholder={entry.nullable ? 'Not set' : undefined}
      disabled={busy}
      value={String(value)}
      onChange={(e) => onValue(e.target.value)}
    />
  )
}
