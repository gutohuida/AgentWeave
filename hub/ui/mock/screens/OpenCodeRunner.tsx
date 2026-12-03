import * as React from 'react'
import { PoolEditor } from '@/components/agents/pool/PoolEditor'
import { OpenCodeAccess, OpenCodeNotices, type OpenCodeInstall, type OpenCodeNeed, type OpenCodeSource } from '@/components/agents/pool/OpenCodeAccess'
import { OpenCodeRepoConfigRow, type OpenCodeRepoConfig } from '@/components/settings/OpenCodeRepoConfigRow'
import { SpendFigure } from '@/components/accounting/SpendFigure'
import type { Spend, SpendPart } from '@/components/accounting/spend'
import { Segmented } from '@/components/ui/segmented'
import { SettingsGroup } from '@/components/ui/settings'
import { toast } from '@/lib/toast'
import type { AgentPoolEntry } from '@/api/agentPool'
import type { ModelCatalogResponse } from '@/api/modelCatalog'
import type { ScreenProps } from '../routes'
import { POOL_CATALOG } from '../poolMock'
import { OPENCODE_PROVIDERS } from '../opencodeProviders'

/** Spec opencode-is-a-fourth-runner: OpenCode in a profile's pool, where its models come from, the
 *  project's switch for a repository's own OpenCode setup, and its spend led by tokens. The Hub
 *  serves none of these shapes yet, so every payload here is the spec's Contract filled in by hand
 *  (// mock state throughout). Models are the free ones the 2026-12-03 probe listed. */

type State = 'ready' | 'missing' | 'old' | 'signed-out'

const STATES = [
  { value: 'ready', label: 'Ready' },
  { value: 'missing', label: 'Not installed' },
  { value: 'old', label: 'Too old' },
  { value: 'signed-out', label: 'A provider signed out' },
] as const

const effort = {
  id: 'effort',
  label: 'Effort',
  kind: 'enum' as const,
  values: ['minimal', 'low', 'medium', 'high', 'xhigh', 'max'].map((id) => ({ id, label: id.charAt(0).toUpperCase() + id.slice(1) })),
  default: null,
  apply: { style: 'none' as const, template: '' },
}

const FREE = "OpenCode's free models"
const model = (id: string, label: string, detail: string, isDefault = false) => ({ id, label, aliases: [], context_window: 200_000, default: isDefault, detail })

function catalogFor(state: State): ModelCatalogResponse {
  const anthropic = [model('anthropic/claude-sonnet-5-5', 'Claude Sonnet 5.5', state === 'signed-out' ? 'Anthropic · not signed in' : 'Anthropic · signed in with OpenCode')]
  return {
    providers: [
      ...POOL_CATALOG.providers,
      {
        provider: 'opencode',
        label: 'OpenCode',
        models: [
          model('opencode/big-pickle', 'Big Pickle', FREE, true),
          model('opencode/deepseek-v4.1-flash-free', 'DeepSeek V4.1 Flash', FREE),
          model('opencode/nemotron-3.5-super-vl-free', 'Nemotron 3.5 Super VL', FREE),
          ...anthropic,
          model('openrouter/qwen-4-coder', 'Qwen 4 Coder', 'OpenRouter · set up here'),
        ],
        controls: [effort],
      },
    ],
  }
}

const entry = (id: string, runner: string, cli: AgentPoolEntry['cli'], m: string, isDefault = false): AgentPoolEntry => ({
  id,
  runner_id: runner,
  runner_name: runner,
  cli,
  model: m,
  effort: null,
  default: isDefault,
})

const POOL: AgentPoolEntry[] = [
  entry('pool-oc-1', 'opencode-big-pickle', 'opencode', 'opencode/big-pickle', true),
  entry('pool-oc-2', 'opencode-sonnet', 'opencode', 'anthropic/claude-sonnet-5-5'),
  entry('pool-oc-3', 'claude-sonnet', 'claude', 'claude-sonnet-5-5'),
]

function installFor(state: State): OpenCodeInstall {
  if (state === 'missing') return { state: 'missing' }
  if (state === 'old') return { state: 'old', version: '2.3.1', required: '2.4.4' }
  return { state: 'ready', version: '2.4.4' }
}

function sourcesFor(state: State, extra: OpenCodeSource[]): OpenCodeSource[] {
  const free: OpenCodeSource = { id: 'opencode', label: 'OpenCode Zen', via: 'free', models: 3 }
  const anthropic: OpenCodeSource = { id: 'anthropic', label: 'Anthropic', via: 'opencode', models: 1 }
  const openrouter: OpenCodeSource = { id: 'openrouter', label: 'OpenRouter', via: 'agentweave', models: 1, envVar: 'OPENROUTER_API_KEY', envVarSet: true }
  return [free, ...(state === 'signed-out' ? [] : [anthropic]), openrouter, ...extra]
}

const M = 1_000_000
function opencode(usd: number | null, total: number): SpendPart {
  return {
    runner: 'opencode',
    usd_micros: usd == null ? null : Math.round(usd * M),
    approximate: true,
    ai_nano_aiu: null,
    tokens: { total, input: Math.round(total * 0.2), cached_input: Math.round(total * 0.7), output: Math.round(total * 0.1), reasoning: Math.round(total * 0.03) },
    unpriced_turns: 0,
  }
}
function claude(usd: number): SpendPart {
  return { runner: 'claude', usd_micros: Math.round(usd * M), approximate: true, ai_nano_aiu: null, tokens: null, unpriced_turns: 0 }
}
function spendOf(parts: SpendPart[]): Spend {
  const priced = parts.filter((p) => p.usd_micros != null)
  return {
    usd_micros: priced.length ? priced.reduce((s, p) => s + (p.usd_micros ?? 0), 0) : null,
    approximate: parts.some((p) => p.approximate),
    unpriced_turns: parts.reduce((s, p) => s + p.unpriced_turns, 0),
    parts,
  }
}

const SPEND_CASES: Array<{ label: string; criterion: string; spend: Spend }> = [
  { label: 'A free model (Big Pickle)', criterion: 'FR-12: tokens only, never $0', spend: spendOf([opencode(null, 420_000)]) },
  { label: 'A priced model (Claude Sonnet 5.5 through OpenCode)', criterion: 'FR-12: tokens, then ≈ dollars', spend: spendOf([opencode(1.84, 1_300_000)]) },
  { label: 'A build on Claude Code and OpenCode', criterion: 'Slice 3 FR-7: summed estimate, parts on hover', spend: spendOf([claude(3.8), opencode(1.84, 1_300_000)]) },
]

export default function OpenCodeRunner({ route, go }: ScreenProps) {
  const state: State = route.kind === 'opencode-runner' ? route.state : 'ready'
  const [extra, setExtra] = React.useState<OpenCodeSource[]>([])
  const [repoConfig, setRepoConfig] = React.useState<OpenCodeRepoConfig>('ignored')
  const catalog = React.useMemo(() => catalogFor(state), [state])
  const needs: OpenCodeNeed[] = state === 'signed-out' ? [{ model: 'Claude Sonnet 5.5', provider: 'Anthropic' }] : []

  return (
    <div className="mock-pool-page mock-oc-page">
      <div className="mock-oc-bar">
        <Segmented<State> label="What the Hub found" value={state} options={STATES} onChange={(next) => go({ kind: 'opencode-runner', state: next })} />
      </div>

      <section className="mock-oc-section" aria-label="A profile's Running page">
        <h2>Developer · Running</h2>
        <p className="mock-pool-lede">OpenCode is a fourth provider in the pool. Each model says where it comes from; only what stops one running is said here.</p>
        <PoolEditor
          agentName="Developer"
          pool={POOL}
          catalog={catalog}
          onAdd={(choice) => toast({ title: 'Model added', description: `${choice.model} on ${choice.provider}`, tone: 'success' })}
          onRemove={(e) => toast({ title: 'Model removed', description: e.model ?? '' })}
          onMakeDefault={(e) => toast({ title: 'Default changed', description: e.model ?? '' })}
        />
        <OpenCodeNotices install={installFor(state)} needs={needs} onOpenSources={() => document.getElementById('mock-oc-signins')?.scrollIntoView({ behavior: 'smooth' })} />
      </section>

      <section className="mock-oc-section" id="mock-oc-signins" aria-label="Project settings, General">
        <h2>Project settings · General</h2>
        <OpenCodeAccess
          install={installFor(state)}
          sources={sourcesFor(state, extra)}
          needs={needs}
          providers={OPENCODE_PROVIDERS}
          onAddProvider={(provider, envVar) => {
            setExtra((xs) => [...xs, { id: provider.id, label: provider.label, via: 'agentweave', models: 4, envVar, envVarSet: false }])
            toast({ title: `${provider.label} set up`, description: `AgentWeave reads its key from ${envVar}.`, tone: 'success' })
          }}
          onRemoveProvider={(src) => setExtra((xs) => xs.filter((x) => x.id !== src.id))}
        />
      </section>

      <section className="mock-oc-section" aria-label="Project settings, Permissions">
        <h2>Project settings · Permissions</h2>
        <SettingsGroup title="OpenCode" description="How this project's OpenCode agents treat what is committed to the repository.">
          <OpenCodeRepoConfigRow value={repoConfig} onChange={setRepoConfig} />
        </SettingsGroup>
      </section>

      <section className="mock-oc-section" aria-label="Spend">
        <h2>Spend</h2>
        <table className="mock-spend-table">
          <thead>
            <tr>
              <th>Case</th>
              <th>Shown, with its hover</th>
            </tr>
          </thead>
          <tbody>
            {SPEND_CASES.map((c) => (
              <tr key={c.label}>
                <td>
                  {c.label}
                  <span className="mock-spend-ref">{c.criterion}</span>
                </td>
                <td className="mock-spend-cell">
                  <SpendFigure spend={c.spend} align="start" />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
    </div>
  )
}