import * as React from 'react'
import type { SettingValue, SettingValueType, SettingsProposal, SettingsProposalEntry, SettingsProposalRefusal } from '@/api/settingsProposals'
import { countOpen } from '@/components/settings-proposals/settingsProposalModel'

// mock state: no Hub serves settings proposals yet (spec
// agents-propose-settings-changes-the-operator-edits-and-applies). Every proposal below is written
// in D4's `Proposal` shape, as `GET /settings-proposals` would return it. The open ones live in one
// store shared by the conversation, Overview and the top bar's badge, so acting in one place shows
// in the others, as the SSE events will make it in the app (D6).

export const PROPOSALS_NOW = new Date('2026-12-04T21:30:00Z')
const at = (minutesAgo: number) => new Date(PROPOSALS_NOW.getTime() - minutesAgo * 60_000).toISOString()

function entry(
  setting: string,
  label: string,
  group: string,
  before: SettingValue,
  proposed: SettingValue,
  purpose: string,
  extra: Partial<SettingsProposalEntry> = {},
): SettingsProposalEntry {
  // What the registry would say of these fixtures' settings; a choice or an optional one says so in `extra`.
  const sample = proposed ?? before
  const value_type: SettingValueType =
    typeof sample === 'number' ? 'number' : typeof sample === 'boolean' ? 'boolean' : Array.isArray(sample) ? 'list' : 'text'
  return {
    setting,
    label,
    group,
    value_type,
    options: null,
    nullable: false,
    purpose,
    value_at_proposal: before,
    proposed_value: proposed,
    current_value: before,
    changed_since_proposal: false,
    applied: false,
    applied_value: null,
    ...extra,
  }
}

const TIMEOUT = entry(
  'project.checks.ui-lint.timeout_seconds',
  'Timeout (seconds)',
  'Checks ▸ ui-lint',
  120,
  300,
  'It timed out 6 times under load this week; the runs that finished took 95 to 140 seconds.',
)
const GENERATED = entry(
  'project.generated_files',
  'Generated files',
  'Project ▸ Landing',
  null,
  ['hub/hub/static/ui/**'],
  '18 send-backs this week were merge conflicts only in the rebuilt UI bundle. Declared as generated, it is rebuilt on landing instead of merged.',
  { nullable: true },
)
const AGENT_JOBS = entry(
  'project.allow_agent_jobs',
  'Agents may create jobs',
  'Project ▸ Collaboration',
  false,
  true,
  'I would schedule a nightly re-run of the flaky-test sweep instead of asking you each morning.',
)

const CHECKPOINT_MODE = entry(
  'project.checkpoint_mode',
  'Checkpoint mode',
  'Project ▸ Checkpoints',
  'off',
  'offered',
  'My conversation reached 80% of the context window twice today; an offered checkpoint would have let you cut it over without losing the thread.',
  {
    value_type: 'choice',
    options: [
      { value: 'off', label: 'Off', description: 'Conversations are never cut over.' },
      { value: 'offered', label: 'Offered', description: 'You are asked when a conversation is getting full.' },
      { value: 'automatic', label: 'Automatic', description: 'Cut over without asking when it is full.' },
    ],
  },
)
const TOKEN_BUDGET = entry(
  'project.token_budget',
  'Token budget',
  'Project ▸ Budgets',
  2_000_000,
  null,
  'The budget stopped two review runs at 95% today; you said this week that cost does not matter on this project.',
  { nullable: true },
)

const BASE: Omit<SettingsProposal, 'id' | 'entries'> = {
  source: 'agent',
  from_agent: 'Developer',
  run_id: 'run-5c1e0a7d22b4',
  conversation_id: 'conv-e92920dba933',
  summary: 'Give the UI lint check room to finish, and stop merging the rebuilt UI bundle by hand.',
  status: 'open',
  created_at: at(14),
  decided_by: null,
  decided_at: null,
}

/** The proposal the conversation shows, fresh. */
export const FRESH: SettingsProposal = { ...BASE, id: 'sprop-1a2b3c4d5e6f', entries: [TIMEOUT, GENERATED, AGENT_JOBS, CHECKPOINT_MODE] }

/** Same proposal; the draft below edits the timeout and removes the generated-files row. */
export const EDITED: SettingsProposal = { ...FRESH, id: 'sprop-2b3c4d5e6f70', entries: [TIMEOUT, GENERATED, TOKEN_BUDGET] }
export const EDITED_DRAFT = { values: { [TIMEOUT.setting]: '240' }, removed: [GENERATED.setting] }

/** Apply refused: the main branch it names does not exist, so the timeout was not saved either. */
export const REFUSED: SettingsProposal = {
  ...BASE,
  id: 'sprop-3c4d5e6f7081',
  summary: 'Land on the release branch while main is frozen, and give the UI lint check room.',
  entries: [
    TIMEOUT,
    entry(
      'project.main_branch',
      'Main branch',
      'Project ▸ Landing',
      'master',
      'develop',
      'You said in this conversation that main is frozen until the release; approved work should land on the release branch.',
    ),
  ],
}
export const REFUSALS: SettingsProposalRefusal[] = [
  {
    setting: 'project.main_branch',
    label: 'Main branch',
    reason: "This project has no branch named 'develop'. Approval merges into it, so it has to exist first.",
  },
]

/** Applied: the operator lowered the timeout to 240 and removed the generated-files row first. */
export const APPLIED: SettingsProposal = {
  ...EDITED,
  id: 'sprop-4d5e6f708192',
  status: 'applied',
  decided_by: 'operator',
  decided_at: at(3),
  entries: [
    { ...TIMEOUT, current_value: 240, applied: true, applied_value: 240 },
    { ...GENERATED },
    { ...TOKEN_BUDGET, current_value: null, applied: true, applied_value: null },
  ],
}

/** The timeout was changed in Settings after the agent proposed it. */
export const CHANGED: SettingsProposal = {
  ...BASE,
  id: 'sprop-5e6f708192a3',
  created_at: at(26 * 60),
  summary: 'Give the UI lint check room to finish.',
  entries: [{ ...TIMEOUT, current_value: 180, changed_since_proposal: true }],
}

/** From the Hub's manager: no agent, no conversation. Discarded on Overview. */
export const DISCARDED: SettingsProposal = {
  id: 'sprop-708192a3b4c5',
  source: 'manager',
  from_agent: null,
  run_id: null,
  conversation_id: null,
  summary: 'The hub-tests check timed out on 9 of the last 40 landings.',
  status: 'discarded',
  created_at: at(3 * 60),
  decided_by: 'operator',
  decided_at: at(2 * 60),
  entries: [
    entry(
      'project.checks.hub-tests.timeout_seconds',
      'Timeout (seconds)',
      'Checks ▸ hub-tests',
      900,
      1200,
      'Each of the 9 timed-out runs was past 880 seconds and still passing tests when it was stopped.',
    ),
  ],
}

const MANAGER_OPEN: SettingsProposal = { ...DISCARDED, id: 'sprop-6f708192a3b4', status: 'open', decided_by: null, decided_at: null, created_at: at(42) }

// ── The shared store: what `['project', pid, 'settings-proposals']` would hold. ──

let live: SettingsProposal[] = [{ ...FRESH, id: 'sprop-live-conversation' }, MANAGER_OPEN, { ...CHANGED, id: 'sprop-live-changed' }]
const listeners = new Set<() => void>()
const subscribe = (fn: () => void) => {
  listeners.add(fn)
  return () => listeners.delete(fn)
}
const set = (next: SettingsProposal[]) => {
  live = next
  listeners.forEach((fn) => fn())
}

export function useLiveProposals(): SettingsProposal[] {
  return React.useSyncExternalStore(subscribe, () => live)
}

export function useOpenProposalCount(): number {
  return countOpen(useLiveProposals())
}

export function liveConversationProposal(proposals: SettingsProposal[]): SettingsProposal {
  return proposals.find((p) => p.id === 'sprop-live-conversation')!
}

export type ApplyOutcome =
  | { ok: true; proposal: SettingsProposal }
  | { ok: false; refusals: SettingsProposalRefusal[] }
  | { ok: false; notOpen: SettingsProposal }

/** What the apply route would answer for this proposal: refused (nothing saved) when any value
 *  cannot be saved, else the proposal applied. One no longer open is answered with itself, as 409
 *  `proposal_not_open` does. */
export function decideApply(proposal: SettingsProposal, entries: Array<{ setting: string; value: SettingValue }>): ApplyOutcome {
  if (proposal.status !== 'open') return { ok: false, notOpen: proposal }
  const refusals: SettingsProposalRefusal[] = []
  for (const e of entries) {
    const label = proposal.entries.find((x) => x.setting === e.setting)?.label ?? e.setting
    if (typeof e.value === 'number' && e.value <= 0) refusals.push({ setting: e.setting, label, reason: 'A timeout must be at least 1 second.' })
    if (e.setting === 'project.main_branch' && e.value !== 'master') {
      refusals.push({ setting: e.setting, label, reason: `This project has no branch named '${String(e.value)}'. Approval merges into it, so it has to exist first.` })
    }
  }
  if (refusals.length > 0) return { ok: false, refusals }
  const saved = new Map(entries.map((e) => [e.setting, e.value]))
  return {
    ok: true,
    proposal: {
      ...proposal,
      status: 'applied',
      decided_by: 'operator',
      decided_at: PROPOSALS_NOW.toISOString(),
      entries: proposal.entries.map((e) =>
        saved.has(e.setting) ? { ...e, applied: true, applied_value: saved.get(e.setting)!, current_value: saved.get(e.setting)!, changed_since_proposal: false } : e,
      ),
    },
  }
}

export function discarded(proposal: SettingsProposal): SettingsProposal {
  return proposal.status !== 'open' ? proposal : { ...proposal, status: 'discarded', decided_by: 'operator', decided_at: PROPOSALS_NOW.toISOString() }
}

export function mockApply(id: string, entries: Array<{ setting: string; value: SettingValue }>): ApplyOutcome {
  const outcome = decideApply(live.find((p) => p.id === id)!, entries)
  if (outcome.ok) set(live.map((p) => (p.id === id ? outcome.proposal : p)))
  return outcome
}

export function mockDiscard(id: string): SettingsProposal {
  const next = discarded(live.find((p) => p.id === id)!)
  set(live.map((p) => (p.id === id ? next : p)))
  return next
}

/** Put every proposal back as it was, for another look. */
export function resetProposals() {
  set([{ ...FRESH, id: 'sprop-live-conversation' }, MANAGER_OPEN, { ...CHANGED, id: 'sprop-live-changed' }])
}
