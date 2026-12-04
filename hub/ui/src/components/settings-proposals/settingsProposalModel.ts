import type {
  SettingValue,
  SettingsProposal,
  SettingsProposalApplyBody,
  SettingsProposalEntry,
} from '@/api/settingsProposals'
import { formatWhole } from '@/lib/format'

/** The pure rules behind the settings-proposal card: how a value reads, how it is edited, and what
 *  Apply sends. The card and the Overview list both render through these, so the two views of one
 *  proposal never disagree. */

/** How a value is edited. Read from the values themselves: D4's shape carries no type. */
export type ValueKind = 'boolean' | 'number' | 'text' | 'list' | 'structured'

function kindOf(value: SettingValue): ValueKind | null {
  if (value === null) return null
  if (typeof value === 'boolean') return 'boolean'
  if (typeof value === 'number') return 'number'
  if (typeof value === 'string') return 'text'
  if (Array.isArray(value)) return value.every((v) => typeof v === 'string') ? 'list' : 'structured'
  return 'structured'
}

/** The proposed value decides; a null one falls back to the other values the row knows. */
export function valueKind(entry: SettingsProposalEntry): ValueKind {
  return kindOf(entry.proposed_value) ?? kindOf(entry.current_value) ?? kindOf(entry.value_at_proposal) ?? 'text'
}

/** A value in the operator's words: "Not set", "On", "1,200", "a, b". */
export function formatSettingValue(value: SettingValue): string {
  if (value === null) return 'Not set'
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

/** An editor's contents back into a value, or what is wrong with them. */
export function parseEditor(text: string | boolean, kind: ValueKind): Parsed {
  if (typeof text === 'boolean') return { ok: true, value: text }
  if (kind === 'number') {
    const trimmed = text.trim()
    if (trimmed === '') return { ok: false, error: 'Enter a number.' }
    const n = Number(trimmed)
    return Number.isFinite(n) ? { ok: true, value: n } : { ok: false, error: 'Enter a number.' }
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
  const parsed = parseEditor(draft.values[entry.setting]!, valueKind(entry))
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
    const parsed = parseEditor(draftValue(entry, draft), valueKind(entry))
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
