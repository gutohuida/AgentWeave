/** A settings proposal as the operator routes serve it (spec
 *  `agents-propose-settings-changes-the-operator-edits-and-applies`, decision D4). An agent names
 *  settings it would change; only the operator's Apply changes anything.
 *
 *  The project's proposals are one query, `['project', pid, 'settings-proposals']`, read with
 *  `status=all`: the conversation keeps a decided proposal as a record (D5), Overview lists the open
 *  ones (FR-14) and the top bar counts them (D8), all from the same read, so no two views of one
 *  proposal disagree. `settings_proposal_created` and `settings_proposal_decided` refresh it (D6). */

import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { ApiError, getJson, postJson, readableApiError } from './client'
import { useConfigStore } from '@/store/configStore'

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

/** The query every view of the project's proposals reads. */
export function settingsProposalsKey(projectId: string | null | undefined) {
  return ['project', projectId, 'settings-proposals'] as const
}

/** Every proposal in the selected project, open and decided, newest first as the route returns them. */
export function useSettingsProposals() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery({
    queryKey: settingsProposalsKey(projectId),
    queryFn: () =>
      getJson<SettingsProposalList>(`/api/v1/projects/${projectId}/settings-proposals?status=all`).then((r) => r.proposals),
    enabled: isConfigured && !!projectId,
  })
}

/** How many proposals wait on the operator: the top bar's Overview badge (D8). Zero while unread. */
export function useOpenSettingsProposalCount(): number {
  const { data } = useSettingsProposals()
  return (data ?? []).filter((p) => p.status === 'open').length
}

/** What Apply or Discard came to. `notOpen` is 409 `proposal_not_open`: somebody decided it first,
 *  in another view, and the proposal as it is now came back with the refusal (D6). It is how the
 *  proposal ended, never an error. */
export type SettingsProposalOutcome =
  | { kind: 'done'; proposal: SettingsProposal; warnings: string[] }
  | { kind: 'refused'; refusals: SettingsProposalRefusal[] }
  | { kind: 'notOpen'; proposal: SettingsProposal }
  | { kind: 'failed'; message: string }

/** The structured part of a refusal: FastAPI puts it under `detail`; a handler may answer it bare. */
function refusalBody(error: unknown): Record<string, unknown> | null {
  if (!(error instanceof ApiError)) return null
  try {
    const parsed = JSON.parse(error.message) as Record<string, unknown>
    const detail = parsed?.detail
    if (detail && typeof detail === 'object' && !Array.isArray(detail)) return detail as Record<string, unknown>
    return parsed && typeof parsed === 'object' ? parsed : null
  } catch {
    return null
  }
}

const REFUSED_WORDS: Record<string, string> = {
  no_entries: 'Every setting was removed, so there is nothing to apply.',
  setting_not_in_proposal: 'A setting that is not in this proposal cannot be applied with it.',
}

/** Read a refused Apply or Discard as one of the outcomes above. */
export function settingsProposalOutcome(error: unknown, fallback: string): SettingsProposalOutcome {
  const body = refusalBody(error)
  const code = typeof body?.code === 'string' ? body.code : null
  if (code === 'proposal_not_open' && body?.proposal && typeof body.proposal === 'object') {
    return { kind: 'notOpen', proposal: body.proposal as SettingsProposal }
  }
  if (code === 'apply_refused' && Array.isArray(body?.refusals)) {
    return { kind: 'refused', refusals: body.refusals as SettingsProposalRefusal[] }
  }
  if (code && code in REFUSED_WORDS) return { kind: 'failed', message: REFUSED_WORDS[code]! }
  return { kind: 'failed', message: readableApiError(error, fallback) }
}

/** Put *proposal* in the list as it is now, so every view shows it at once, then read the list again. */
function settle(queryClient: QueryClient, projectId: string | null, proposal: SettingsProposal) {
  const key = settingsProposalsKey(projectId)
  queryClient.setQueryData<SettingsProposal[]>(key, (rows) =>
    rows ? rows.map((row) => (row.id === proposal.id ? proposal : row)) : rows,
  )
  void queryClient.invalidateQueries({ queryKey: key })
}

/** Apply and Discard for one proposal. Each resolves to an outcome rather than throwing: a refusal
 *  is something the card shows, not something that went wrong. */
export function useDecideSettingsProposal() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  const base = `/api/v1/projects/${projectId}/settings-proposals`
  const after = (outcome: SettingsProposalOutcome) => {
    if (outcome.kind === 'done' || outcome.kind === 'notOpen') settle(queryClient, projectId, outcome.proposal)
    return outcome
  }
  const apply = useMutation({
    mutationFn: ({ id, entries }: { id: string; entries: SettingsProposalApplyBody['entries'] }) =>
      postJson<SettingsProposal & { warnings?: string[] }>(`${base}/${id}/apply`, { entries }).then(
        (r): SettingsProposalOutcome => ({ kind: 'done', proposal: r, warnings: r.warnings ?? [] }),
        (error: unknown) => settingsProposalOutcome(error, 'The Hub did not apply this proposal.'),
      ),
    onSuccess: after,
  })
  const discard = useMutation({
    mutationFn: ({ id }: { id: string }) =>
      postJson<SettingsProposal>(`${base}/${id}/discard`).then(
        (r): SettingsProposalOutcome => ({ kind: 'done', proposal: r, warnings: [] }),
        (error: unknown) => settingsProposalOutcome(error, 'The Hub did not discard this proposal.'),
      ),
    onSuccess: after,
  })
  return { apply, discard }
}
