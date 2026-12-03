import * as React from 'react'
import { Icon } from '@/components/common/Icon'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { MenuSelect, type SelectOption } from '@/components/ui/menu'
import { SettingsGroup, SettingsNotice, SettingsRow } from '@/components/ui/settings'
import '@/styles/settings.css'
import '@/styles/profile-pool.css'

/** What the Hub found when it looked for OpenCode on this computer (`opencode-is-a-fourth-runner`
 *  FR-2): installed at a version it can drive, missing, or older than it needs. */
export type OpenCodeInstall =
  | { state: 'ready'; version: string }
  | { state: 'missing' }
  | { state: 'old'; version: string; required: string }

/** One place OpenCode's models come from (FR-3, D6): its own free models, a provider the user signed
 *  in to with OpenCode itself, or one set up here, whose key is read from a variable in AgentWeave's
 *  environment. `models` is how many of the catalog's OpenCode models it gives. */
export interface OpenCodeSource {
  id: string
  label: string
  via: 'free' | 'opencode' | 'agentweave'
  models: number
  /** The variable's name, for a provider set up here; the key itself is never in the app. */
  envVar?: string
  /** Whether AgentWeave's environment holds that variable right now. */
  envVarSet?: boolean
}

/** A pool entry whose model's provider is not signed in, so it cannot run (FR-2). */
export interface OpenCodeNeed {
  model: string
  provider: string
}

const VAR_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/

/**
 * Where an OpenCode profile's models come from, on its Running page under its pool (spec
 * `opencode-is-a-fourth-runner`, FR-2 and FR-3). Presentational: the Hub computes every source
 * fresh when the page opens (D6) and may refuse an addition; `error` is its refusal.
 */
export function OpenCodeAccess({
  install,
  sources,
  needs = [],
  providerChoices,
  error = null,
  pending = false,
  onAddProvider,
  onRemoveProvider,
}: {
  install: OpenCodeInstall
  sources: OpenCodeSource[]
  needs?: OpenCodeNeed[]
  /** Providers OpenCode can reach that are not signed in yet. */
  providerChoices: SelectOption<string>[]
  error?: string | null
  pending?: boolean
  onAddProvider: (provider: string, envVar: string) => void
  onRemoveProvider: (source: OpenCodeSource) => void
}) {
  const [provider, setProvider] = React.useState('')
  const [envVar, setEnvVar] = React.useState('')
  const varName = envVar.trim()
  const varValid = VAR_NAME.test(varName)
  const envVarId = React.useId()
  const refresh = 'Sign in or out with OpenCode itself; AgentWeave sees it the next time this page opens or an agent starts.'

  return (
    <SettingsGroup
      title="Where OpenCode's models come from"
      description="AgentWeave runs its own copy of OpenCode for agents. Only your sign-ins carry over from yours: none of your OpenCode settings, plugins or tools do."
    >
      {install.state === 'missing' ? (
        <SettingsNotice tone="warning" title="OpenCode isn't installed on this computer" testId="opencode-missing">
          OpenCode agents can't run until it is. Install OpenCode from opencode.ai, then open this page again.
        </SettingsNotice>
      ) : install.state === 'old' ? (
        <SettingsNotice tone="warning" title={`OpenCode ${install.version} is older than AgentWeave needs`} testId="opencode-old">
          AgentWeave needs OpenCode {install.required} or newer. Update OpenCode, then open this page again.
        </SettingsNotice>
      ) : null}
      {needs.map((need) => (
        <SettingsNotice key={need.model} tone="warning" title={`${need.model} can't run: ${need.provider} isn't signed in`}>
          Sign in to {need.provider} with OpenCode, or add it below.
        </SettingsNotice>
      ))}

      <SettingsRow
        label="Signed in"
        description={install.state === 'ready' ? `OpenCode ${install.version}. ${refresh}` : refresh}
        stacked
        control={
          <ul className="aw-pool-list" aria-label="Where OpenCode's models come from">
            {sources.map((source) => (
              <li key={source.id} className="aw-pool-entry">
                <Icon name={source.via === 'agentweave' ? 'lock' : source.via === 'free' ? 'check_circle' : 'verified_user'} size={14} />
                <span className="aw-pool-entry-text">
                  <span className="aw-pool-entry-label">{source.label}</span>
                  <span className="aw-pool-entry-detail">{sourceDetail(source)}</span>
                </span>
                {source.via === 'agentweave' ? (
                  <>
                    <span className="aw-oc-status" data-tone={source.envVarSet ? 'ok' : 'warn'}>
                      <Icon name={source.envVarSet ? 'check' : 'warning'} size={12} />
                      {source.envVarSet ? 'Key found' : 'Variable not set'}
                    </span>
                    <button
                      data-slot="icon-button"
                      type="button"
                      className="aw-icon-button"
                      aria-label={`Remove ${source.label}`}
                      title={`Remove ${source.label}`}
                      aria-disabled={pending ? 'true' : undefined}
                      onClick={() => {
                        if (!pending) onRemoveProvider(source)
                      }}
                    >
                      <Icon name="close" size={13} />
                    </button>
                  </>
                ) : null}
              </li>
            ))}
          </ul>
        }
      />

      <SettingsRow
        label="Add a provider through AgentWeave"
        description="For a provider you'd rather not sign in to with OpenCode. AgentWeave keeps only the name of the variable that holds the key, never the key."
        stacked
        control={
          <div className="aw-pool-block">
            <div className="aw-pool-add-controls">
              <MenuSelect<string> label="Provider" value={provider} onChange={setProvider} options={providerChoices} placeholder="Choose a provider" maxWidth={220} />
              <label className="sr-only" htmlFor={envVarId}>
                Variable holding the key
              </label>
              <Input
                id={envVarId}
                className="aw-oc-var"
                placeholder="Variable holding the key"
                value={envVar}
                spellCheck={false}
                autoComplete="off"
                onChange={(e) => setEnvVar(e.target.value)}
              />
              <Button
                variant="outline"
                size="sm"
                disabled={!provider || !varValid || pending}
                onClick={() => {
                  onAddProvider(provider, varName)
                  setProvider('')
                  setEnvVar('')
                }}
              >
                <Icon name="add" size={13} /> Add
              </Button>
            </div>
            {varName && !varValid ? <p className="aw-pool-refusal">A variable name is letters, digits and underscores, and doesn't start with a digit.</p> : null}
            {error ? (
              <p className="aw-pool-refusal" role="alert">
                <Icon name="warning" size={13} /> {error}
              </p>
            ) : null}
          </div>
        }
      />
    </SettingsGroup>
  )
}

function modelCount(n: number): string {
  return n === 1 ? '1 model' : `${n} models`
}

function sourceDetail(source: OpenCodeSource): string {
  if (source.via === 'free') return `OpenCode's free models · ${modelCount(source.models)}, no sign-in needed`
  if (source.via === 'opencode') return `Signed in with OpenCode · ${modelCount(source.models)}`
  return `Set up here · key read from ${source.envVar ?? 'a variable'} · ${modelCount(source.models)}`
}