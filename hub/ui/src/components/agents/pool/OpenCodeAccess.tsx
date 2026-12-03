import * as React from 'react'
import { Icon } from '@/components/common/Icon'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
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

/** One provider OpenCode can reach, from its own catalogue, with the variable its key usually sits in. */
export interface OpenCodeProviderChoice {
  id: string
  label: string
  envVar: string
}

/** A pool entry whose model's provider is not signed in, so it cannot run (FR-2). */
export interface OpenCodeNeed {
  model: string
  provider: string
}

const VAR_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/
const SHOWN_MATCHES = 8

/** What stops OpenCode agents running: OpenCode missing or too old, or a model whose provider is not
 *  signed in. Shown on a profile's Running page under its pool, and above the project's sources. */
export function OpenCodeNotices({ install, needs = [], onOpenSources }: { install: OpenCodeInstall; needs?: OpenCodeNeed[]; onOpenSources?: () => void }) {
  const open = onOpenSources ? { label: 'Open OpenCode sign-ins', onClick: onOpenSources } : undefined
  return (
    <>
      {install.state === 'missing' ? (
        <SettingsNotice tone="warning" title="OpenCode isn't installed on this computer" testId="opencode-missing">
          OpenCode profiles can't run until it is. Install OpenCode from opencode.ai, then open this page again.
        </SettingsNotice>
      ) : install.state === 'old' ? (
        <SettingsNotice tone="warning" title={`OpenCode ${install.version} is older than AgentWeave needs`} testId="opencode-old">
          AgentWeave needs OpenCode {install.required} or newer. Update OpenCode, then open this page again.
        </SettingsNotice>
      ) : null}
      {needs.map((need) => (
        <SettingsNotice key={need.model} tone="warning" title={`${need.model} can't run: ${need.provider} isn't signed in`} action={open}>
          Sign in to {need.provider} with OpenCode, or set it up in the project's OpenCode sign-ins.
        </SettingsNotice>
      ))}
    </>
  )
}

/**
 * Where the project's OpenCode models come from, in project settings (spec
 * `opencode-is-a-fourth-runner`, FR-2 and FR-3; one place, operator 2026-12-03). Presentational: the
 * Hub computes every source fresh when the page opens (D6) and may refuse an addition; `error` is its
 * refusal.
 */
export function OpenCodeAccess({
  install,
  sources,
  needs = [],
  providers,
  error = null,
  pending = false,
  onAddProvider,
  onRemoveProvider,
}: {
  install: OpenCodeInstall
  sources: OpenCodeSource[]
  needs?: OpenCodeNeed[]
  /** Every provider OpenCode's catalogue knows; those already listed in `sources` are left out. */
  providers: OpenCodeProviderChoice[]
  error?: string | null
  pending?: boolean
  onAddProvider: (provider: OpenCodeProviderChoice, envVar: string) => void
  onRemoveProvider: (source: OpenCodeSource) => void
}) {
  const [provider, setProvider] = React.useState<OpenCodeProviderChoice | null>(null)
  const [envVar, setEnvVar] = React.useState('')
  const varName = envVar.trim()
  const varValid = VAR_NAME.test(varName)
  const envVarId = React.useId()
  const listed = new Set(sources.map((s) => s.id))
  const choosable = providers.filter((p) => !listed.has(p.id))
  const refresh = 'Sign in or out with OpenCode itself; AgentWeave sees it the next time this page opens or a profile starts.'

  function choose(next: OpenCodeProviderChoice | null) {
    // The provider's usual variable is suggested, unless the operator already typed their own.
    if (next && (!envVar || envVar === provider?.envVar)) setEnvVar(next.envVar)
    setProvider(next)
  }

  return (
    <SettingsGroup
      title="OpenCode sign-ins"
      description="Where this project's OpenCode models come from. AgentWeave runs its own copy of OpenCode for profiles, and only your sign-ins carry over from yours: none of your OpenCode settings, plugins or tools do."
    >
      <OpenCodeNotices install={install} needs={needs} />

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
              <ProviderSearch providers={choosable} value={provider} onChange={choose} />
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
                  if (!provider) return
                  onAddProvider(provider, varName)
                  setProvider(null)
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

/** A type-to-search choice over OpenCode's whole provider list (several hundred; P26): the first
 *  matches by name, arrow keys to move, Enter to choose, Escape to close. */
function ProviderSearch({
  providers,
  value,
  onChange,
}: {
  providers: OpenCodeProviderChoice[]
  value: OpenCodeProviderChoice | null
  onChange: (next: OpenCodeProviderChoice | null) => void
}) {
  const [query, setQuery] = React.useState('')
  const [open, setOpen] = React.useState(false)
  const [active, setActive] = React.useState(0)
  const listId = React.useId()
  const q = query.trim().toLowerCase()
  const all = q ? providers.filter((p) => p.label.toLowerCase().includes(q) || p.id.includes(q)) : providers
  const shown = all.slice(0, SHOWN_MATCHES)

  function pick(p: OpenCodeProviderChoice) {
    onChange(p)
    setQuery('')
    setOpen(false)
  }

  return (
    <div className="aw-oc-search">
      <Input
        role="combobox"
        aria-label="Provider to set up"
        aria-expanded={open}
        aria-controls={listId}
        aria-autocomplete="list"
        aria-activedescendant={open && shown[active] ? `${listId}-${active}` : undefined}
        placeholder={`Search ${providers.length} providers`}
        value={open ? query : value?.label ?? ''}
        onFocus={() => {
          setOpen(true)
          setActive(0)
        }}
        onBlur={() => setOpen(false)}
        onChange={(e) => {
          setQuery(e.target.value)
          setActive(0)
          setOpen(true)
          if (value) onChange(null)
        }}
        onKeyDown={(e) => {
          if (e.key === 'ArrowDown') {
            e.preventDefault()
            setOpen(true)
            setActive((i) => Math.min(i + 1, shown.length - 1))
          } else if (e.key === 'ArrowUp') {
            e.preventDefault()
            setActive((i) => Math.max(i - 1, 0))
          } else if (e.key === 'Enter' && open && shown[active]) {
            e.preventDefault()
            pick(shown[active]!)
          } else if (e.key === 'Escape') {
            setOpen(false)
          }
        }}
      />
      {open ? (
        <ul id={listId} role="listbox" aria-label="Providers" className="aw-oc-search-list">
          {shown.length === 0 ? (
            <li className="aw-oc-search-none" role="presentation">
              No provider matches “{query.trim()}”.
            </li>
          ) : (
            shown.map((p, i) => (
              <li
                key={p.id}
                id={`${listId}-${i}`}
                role="option"
                aria-selected={i === active}
                className="aw-oc-search-option"
                data-active={i === active ? 'true' : undefined}
                onMouseDown={(e) => {
                  e.preventDefault()
                  pick(p)
                }}
                onMouseEnter={() => setActive(i)}
              >
                <span>{p.label}</span>
                <span className="aw-oc-search-var">{p.envVar}</span>
              </li>
            ))
          )}
          {all.length > shown.length ? (
            <li className="aw-oc-search-none" role="presentation">
              {all.length - shown.length} more. Keep typing to narrow.
            </li>
          ) : null}
        </ul>
      ) : null}
    </div>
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