import { SettingsRow } from '@/components/ui/settings'
import { Segmented } from '@/components/ui/segmented'

/** Whether a repository's own OpenCode setup applies to this project's OpenCode agents
 *  (`opencode-is-a-fourth-runner` FR-13, the project's `opencode_repo_config`). */
export type OpenCodeRepoConfig = 'ignored' | 'honoured'

const OPTIONS = [
  { value: 'ignored', label: 'Ignored' },
  { value: 'honoured', label: 'Honoured' },
] as const

/**
 * A row of the project's Permissions page: whether the OpenCode configuration committed to the
 * repository (its opencode.json and .opencode folder: plugins, agents, commands, permission rules,
 * tools) applies to the project's OpenCode agents. Ignored unless the operator says otherwise (D7).
 * Presentational: the page saves `onChange` through its own settings hook.
 */
export function OpenCodeRepoConfigRow({
  value,
  onChange,
  pending = false,
}: {
  value: OpenCodeRepoConfig
  onChange: (next: OpenCodeRepoConfig) => void
  pending?: boolean
}) {
  return (
    <SettingsRow
      label="The repository's own OpenCode setup"
      description={
        value === 'honoured'
          ? "Profiles on OpenCode use the plugins, commands, rules and the rest of the OpenCode setup committed to this repository. AgentWeave's permissions, tools and compaction still win, and if a run changes those files the next turn waits for you to allow it."
          : "Profiles on OpenCode ignore the OpenCode setup committed to this repository, so a plugin or rule in it can't change what they may do. Its AGENTS.md instructions are still read."
      }
      changed={value !== 'ignored'}
      onReset={() => onChange('ignored')}
      control={
        <Segmented<OpenCodeRepoConfig>
          label="The repository's own OpenCode setup"
          value={value}
          options={OPTIONS}
          onChange={(next) => {
            if (!pending && next !== value) onChange(next)
          }}
        />
      }
    />
  )
}