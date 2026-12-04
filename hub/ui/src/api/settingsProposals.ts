/** A settings proposal as the operator routes serve it (spec
 *  `agents-propose-settings-changes-the-operator-edits-and-applies`, decision D4). An agent names
 *  settings it would change; only the operator's Apply changes anything.
 *
 *  Types only for now: the mock feeds these to the components, and the `ui` task adds the fetchers
 *  and the `['project', pid, 'settings-proposals']` query beside them. */

/** A setting's value as the Hub stores it: whatever its settings route takes. */
export type SettingValue = string | number | boolean | null | SettingValue[] | { [key: string]: SettingValue }

/** What kind of value a setting takes, from the Hub's settings registry (D2), so the card edits it
 *  with the right control instead of guessing from the value. */
export type SettingValueType = 'number' | 'boolean' | 'text' | 'list' | 'choice' | 'structured'

/** One allowed value of a `choice` setting: the stored value and the words its Settings screen uses. */
export interface SettingChoice {
  value: string
  label: string
  description?: string | null
}

export type SettingsProposalStatus = 'open' | 'applied' | 'discarded'

/** `agent` when an agent's tool made it; `manager` when Hub code did (no agent, no conversation). */
export type SettingsProposalSource = 'agent' | 'manager'

export interface SettingsProposalEntry {
  /** The dotted address (`project.checks.ui-lint.timeout_seconds`). Never shown: a `title` at most. */
  setting: string
  /** What the setting is called on its own screen ("Timeout"). */
  label: string
  /** Where it lives ("Checks ▸ ui-lint"); the card groups its rows by this. */
  group: string
  value_type: SettingValueType
  /** The allowed values of a `choice` setting, in the order its Settings screen lists them; null
   *  for every other type. */
  options: SettingChoice[] | null
  /** The setting may be left unset (null), as an optional budget or threshold can. */
  nullable: boolean
  /** Why the agent wants it changed. Always present: a proposal without one is refused. */
  purpose: string
  value_at_proposal: SettingValue
  proposed_value: SettingValue
  /** Read when the response was built (FR-6). */
  current_value: SettingValue
  /** `current_value` differs from `value_at_proposal` (FR-7). */
  changed_since_proposal: boolean
  /** Apply saved this row. False while open, after a discard, and for a row removed before Apply;
   *  `applied_value` alone cannot say so, because Apply may save null to clear a setting. */
  applied: boolean
  /** What Apply saved; null when `applied` is false. */
  applied_value: SettingValue
}

export interface SettingsProposal {
  id: string
  source: SettingsProposalSource
  from_agent: string | null
  run_id: string | null
  conversation_id: string | null
  summary: string
  status: SettingsProposalStatus
  created_at: string
  decided_by: string | null
  decided_at: string | null
  entries: SettingsProposalEntry[]
}

/** `GET /api/v1/projects/{project_id}/settings-proposals?status=…`, newest first. */
export interface SettingsProposalList {
  proposals: SettingsProposal[]
}

/** The body of `POST …/settings-proposals/{id}/apply`: the settings left in the card, as edited. */
export interface SettingsProposalApplyBody {
  entries: Array<{ setting: string; value: SettingValue }>
}

/** One setting a refused Apply names (422 `apply_refused`); nothing was saved. */
export interface SettingsProposalRefusal {
  setting: string
  label: string
  reason: string
}
