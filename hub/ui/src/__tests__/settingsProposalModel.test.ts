import { describe, expect, it } from 'vitest'
import type { SettingsProposal, SettingsProposalEntry } from '@/api/settingsProposals'
import {
  EMPTY_DRAFT,
  applyBody,
  countOpen,
  formatSettingValue,
  groupEntries,
  isEdited,
  valueKind,
} from '@/components/settings-proposals/settingsProposalModel'

const row = (setting: string, group: string, before: SettingsProposalEntry['proposed_value'], proposed: SettingsProposalEntry['proposed_value']): SettingsProposalEntry => ({
  setting,
  label: setting,
  group,
  value_type: typeof (proposed ?? before) === 'number' ? 'number' : typeof (proposed ?? before) === 'boolean' ? 'boolean' : Array.isArray(proposed ?? before) ? 'list' : 'text',
  options: null,
  nullable: false,
  purpose: 'why',
  value_at_proposal: before,
  proposed_value: proposed,
  current_value: before,
  changed_since_proposal: false,
  applied: false,
  applied_value: null,
})

const proposal: SettingsProposal = {
  id: 'sprop-1',
  source: 'agent',
  from_agent: 'Developer',
  run_id: null,
  conversation_id: null,
  summary: '',
  status: 'open',
  created_at: '2026-12-04T21:00:00Z',
  decided_by: null,
  decided_at: null,
  entries: [
    row('project.checks.ui-lint.timeout_seconds', 'Checks ▸ ui-lint', 120, 300),
    row('project.generated_files', 'Project', null, ['dist/**']),
    row('project.allow_agent_jobs', 'Project', false, true),
  ],
}

describe('settings proposal model', () => {
  it('reads each value in words', () => {
    expect(formatSettingValue(null)).toBe('Not set')
    expect(formatSettingValue(true)).toBe('On')
    expect(formatSettingValue(1200)).toBe('1,200')
    expect(formatSettingValue(['a', 'b'])).toBe('a, b')
    expect(formatSettingValue([])).toBe('None')
  })

  it('edits with the registry type, and reads a choice by its label', () => {
    expect(proposal.entries.map(valueKind)).toEqual(['number', 'list', 'boolean'])
    const mode: SettingsProposalEntry = {
      ...row('project.checkpoint_mode', 'Project', 'off', 'offered'),
      value_type: 'choice',
      options: [
        { value: 'off', label: 'Off' },
        { value: 'offered', label: 'Offered' },
      ],
    }
    expect(formatSettingValue('offered', mode)).toBe('Offered')
    const withMode = { ...proposal, entries: [mode] }
    expect(applyBody(withMode, { values: { 'project.checkpoint_mode': 'sometimes' }, removed: [] }).errors).toEqual({
      'project.checkpoint_mode': 'Choose one of the options.',
    })
  })

  it('clears an optional setting from an empty editor, and refuses an empty required one', () => {
    const budget: SettingsProposalEntry = { ...row('project.token_budget', 'Project', 2000000, null), value_type: 'number', nullable: true }
    expect(applyBody({ ...proposal, entries: [budget] }, EMPTY_DRAFT).body.entries).toEqual([{ setting: 'project.token_budget', value: null }])
    const required = applyBody(proposal, { values: { 'project.checks.ui-lint.timeout_seconds': '' }, removed: [] })
    expect(required.errors).toEqual({ 'project.checks.ui-lint.timeout_seconds': 'Enter a number.' })
  })

  it('groups rows by where they live, in first-appearance order', () => {
    expect(groupEntries(proposal.entries).map((g) => [g.group, g.entries.length])).toEqual([
      ['Checks ▸ ui-lint', 1],
      ['Project', 2],
    ])
  })

  it('applies exactly the rows left, with the values as edited (FR-15)', () => {
    const draft = { values: { 'project.checks.ui-lint.timeout_seconds': '240' }, removed: ['project.generated_files'] }
    expect(applyBody(proposal, draft)).toEqual({
      body: {
        entries: [
          { setting: 'project.checks.ui-lint.timeout_seconds', value: 240 },
          { setting: 'project.allow_agent_jobs', value: true },
        ],
      },
      errors: {},
    })
    expect(isEdited(proposal.entries[0]!, draft)).toBe(true)
    expect(isEdited(proposal.entries[0]!, { values: { 'project.checks.ui-lint.timeout_seconds': '300' }, removed: [] })).toBe(false)
  })

  it('sends nothing when every row is removed, and names a value that does not parse', () => {
    expect(applyBody(proposal, { values: {}, removed: proposal.entries.map((e) => e.setting) }).body.entries).toEqual([])
    const bad = applyBody(proposal, { ...EMPTY_DRAFT, values: { 'project.checks.ui-lint.timeout_seconds': 'abc' } })
    expect(bad.errors).toEqual({ 'project.checks.ui-lint.timeout_seconds': 'Enter a number.' })
  })

  it('counts only open proposals for the badge (FR-16)', () => {
    expect(countOpen([proposal, { ...proposal, id: 'b', status: 'applied' }, { ...proposal, id: 'c' }])).toBe(2)
  })
})
