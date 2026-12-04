import type {
  SettingValue,
  SettingValueType,
  SettingsProposal,
  SettingsProposalApplyBody,
  SettingsProposalEntry,
} from '@/api/settingsProposals'
import type { TimelineEntry } from '@/api/agentChat'
import { formatWhole } from '@/lib/format'

/** The pure rules behind the settings-proposal card: how a value reads, how it is edited, and what
 *  Apply sends. The card and the Overview list both render through these, so the two views of one
 *  proposal never disagree. */

/** How a value is edited: the registry's type for the setting (D2, D4). */
export type ValueKind = SettingValueType

export function valueKind(entry: SettingsProposalEntry): ValueKind {
  return entry.value_type
}

/** A value in the operator's words: "Not set", "On", "1,200", "a, b". A choice reads as its label. */
export function formatSettingValue(value: SettingValue, entry?: SettingsProposalEntry): string {
  if (value === null) return 'Not set'
  if (entry?.value_type === 'choice' && typeof value === 'string') {
    return entry.options?.find((o) => o.value === value)?.label ?? value
  }
  if (typeof value === 'boolean') return value ? 'On' : 'Off'
  if (typeof value === 'number') return Number.isInteger(value) ? formatWhole(value) : String(value)
  if (typeof value === 'string') return value === '' ? 'Empty' : value
  if (Array.isArray(value) && value.every((v) => typeof v === 'string')) return value.length === 0 ? 'None' : value.join(', ')
  return JSON.stringify(value)
}

/** What the operator has done to a proposal in this view, before Apply. Never saved: the Apply
 *  body carries the final set (D4), so each view keeps its own draft. */
export interface ProposalDraft {
  /** Editor contents per setting, for the rows the operator changed. Booleans stay booleans. */
  values: Record<string, string | boolean>
  /** Settings removed from the proposal, in the order they were removed. */
  removed: string[]
}

export const EMPTY_DRAFT: ProposalDraft = { values: {}, removed: [] }

/** A value as its editor holds it. */
export function editorText(value: SettingValue, kind: ValueKind): string | boolean {
  if (kind === 'boolean') return value === true
  if (value === null) return ''
  if (kind === 'list' && Array.isArray(value)) return value.join('\n')
  if (kind === 'structured') return JSON.stringify(value, null, 2)
  return String(value)
}

export function draftValue(entry: SettingsProposalEntry, draft: ProposalDraft): string | boolean {
  return entry.setting in draft.values ? draft.values[entry.setting]! : editorText(entry.proposed_value, valueKind(entry))
}

type Parsed = { ok: true; value: SettingValue } | { ok: false; error: string }

/** An editor's contents back into a value, or what is wrong with them. An empty editor is "Not set"
 *  where the setting may be unset. */
export function parseEditor(text: string | boolean, entry: SettingsProposalEntry): Parsed {
  if (typeof text === 'boolean') return { ok: true, value: text }
  const kind = valueKind(entry)
  if (text.trim() === '' && entry.nullable && kind !== 'list') return { ok: true, value: null }
  if (kind === 'choice') {
    return entry.options?.some((o) => o.value === text) ? { ok: true, value: text } : { ok: false, error: 'Choose one of the options.' }
  }
  if (kind === 'number') {
    const trimmed = text.trim()
    const n = Number(trimmed)
    return trimmed !== '' && Number.isFinite(n) ? { ok: true, value: n } : { ok: false, error: 'Enter a number.' }
  }
  if (kind === 'list') {
    return { ok: true, value: text.split('\n').map((line) => line.trim()).filter(Boolean) }
  }
  if (kind === 'structured') {
    try {
      return { ok: true, value: JSON.parse(text) as SettingValue }
    } catch {
      return { ok: false, error: 'This is not valid JSON.' }
    }
  }
  return { ok: true, value: text }
}

function same(a: SettingValue, b: SettingValue): boolean {
  return JSON.stringify(a) === JSON.stringify(b)
}

/** The operator changed this row's value from the agent's. */
export function isEdited(entry: SettingsProposalEntry, draft: ProposalDraft): boolean {
  if (!(entry.setting in draft.values)) return false
  const parsed = parseEditor(draft.values[entry.setting]!, entry)
  return !parsed.ok || !same(parsed.value, entry.proposed_value)
}

/** The rows still in the proposal, in the order the agent gave them. */
export function keptEntries(proposal: SettingsProposal, draft: ProposalDraft): SettingsProposalEntry[] {
  return proposal.entries.filter((e) => !draft.removed.includes(e.setting))
}

/** Rows grouped by where their settings live, groups in the order they first appear (FR-5). */
export function groupEntries(entries: SettingsProposalEntry[]): Array<{ group: string; entries: SettingsProposalEntry[] }> {
  const groups: Array<{ group: string; entries: SettingsProposalEntry[] }> = []
  for (const entry of entries) {
    const found = groups.find((g) => g.group === entry.group)
    if (found) found.entries.push(entry)
    else groups.push({ group: entry.group, entries: [entry] })
  }
  return groups
}

/** The Apply body, or the rows whose editors do not hold a value. Empty when every row was removed:
 *  Apply is then unavailable (FR-15). */
export function applyBody(
  proposal: SettingsProposal,
  draft: ProposalDraft,
): { body: SettingsProposalApplyBody; errors: Record<string, string> } {
  const errors: Record<string, string> = {}
  const entries: SettingsProposalApplyBody['entries'] = []
  for (const entry of keptEntries(proposal, draft)) {
    const parsed = parseEditor(draftValue(entry, draft), entry)
    if (parsed.ok) entries.push({ setting: entry.setting, value: parsed.value })
    else errors[entry.setting] = parsed.error
  }
  return { body: { entries }, errors }
}

/** Who decided it, in words: the Hub records the operator as `operator`. */
export function decidedByLabel(decidedBy: string | null): string {
  if (!decidedBy || decidedBy === 'operator' || decidedBy === 'user') return 'you'
  return decidedBy
}

/** Who made it, in words. */
export function proposedByLabel(proposal: SettingsProposal): string {
  if (proposal.source === 'manager' || !proposal.from_agent) return 'The Hub’s manager'
  return proposal.from_agent
}

export function countOpen(proposals: SettingsProposal[]): number {
  return proposals.filter((p) => p.status === 'open').length
}

/** A conversation's timeline split for drawing (D5): its messages, and the settings proposals among
 *  them, each to be drawn under the turn of the run that made it, so it sits after the messages
 *  that led to it and before the next one. In the order the chat route returns them. */
export function splitProposalEntries(entries: TimelineEntry[]): {
  messages: TimelineEntry[]
  proposals: Array<{ proposalId: string; runId: string | null }>
} {
  const messages: TimelineEntry[] = []
  const proposals: Array<{ proposalId: string; runId: string | null }> = []
  for (const entry of entries) {
    if (entry.kind === 'settings_proposal') proposals.push({ proposalId: entry.proposal_id ?? entry.id, runId: entry.run_id ?? null })
    else messages.push(entry)
  }
  return { messages, proposals }
}
