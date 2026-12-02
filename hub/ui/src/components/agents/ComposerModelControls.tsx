import { useEffect, useRef, useState } from 'react'
import { Icon } from '@/components/common/Icon'
import { Button } from '@/components/ui/button'
import { ModelPicker } from './ModelPicker'
import { ChatChoiceControls } from './pool/ChatModelPicker'
import { CHAT_RUNNER_KEY, chatChoice, isEntryControl } from './pool/poolModel'
import type { AgentPoolEntry } from '@/api/agentPool'
import { useModelCatalog, providerForRunner, type ControlDescriptor } from '@/api/modelCatalog'
import type { Runner } from '@/api/runners'
import { providerRunnerModelLabel, withheldStoredModel } from '@/lib/runnerProvider'

/** The AgentWeave counterpart of t3code's `composerControlClassName` (design.md Decision
 * 1) — every composer trigger (model, effort, conversation routing, target agent) renders
 * through this, on the `Button` primitive's `ghost`/`pill` combination, so they cannot
 * drift into their own private visual dialect the way `ControlPill` used to. `ghost`
 * supplies "no border or fill at rest, hover brightens fill only"; `pill` supplies content
 * height with no radius of its own, so `rounded-full` here is the only rounding rule in
 * play — never fighting a size variant's own radius class for specificity. */
export const composerControlClassName =
  'rounded-full text-[var(--text-2)] hover:text-[var(--text)]'

interface ComposerModelControlsProps {
  /** The target agent's bound runner CLI (e.g. "claude", "codex") — resolves which
   * catalog provider's models/controls are offered. Re-derives the moment this changes,
   * so switching the composer's target agent switches the offered catalog with it. */
  runner: string | undefined | null
  /** The bound runner's transport. The context window is the SDK's, so it is offered on `sdk` only. */
  runnerTransport?: 'acp' | 'sdk' | null
  /** The profile's default window: what the picker shows until the conversation chooses its own. */
  profileContextWindow?: 'default' | 'long_context'
  /** Effective values at rest: an explicit override, or (when absent) the resolved
   * default — the caller is responsible for that resolution so this component only ever
   * renders what it's given, with no catalog knowledge of its own beyond rendering it. */
  effectiveModel: string | null
  effectiveControls: Record<string, string>
  onChangeModel: (modelId: string) => void
  onChangeControl: (controlId: string, value: string) => void
  /** The agent's runner sends its model to a model provider (`a-copilot-agent-uses-hooks-and-its-own-agents`
   * design D7): every run uses the runner's model, `effectiveModel`, and a run cannot choose
   * another, so it is shown and not offered. Its other controls are the CLI's and stay offered. */
  modelIsRunners?: boolean
  /** Bumped by the composer when the operator accepts `/model`; opens the model picker. */
  modelPickerRequest?: number
  /** The bound runner's own model: what the next turn runs on when `effectiveModel` is a model
   * the bound CLI does not offer (`rebinding-an-agents-runner-starts-clean`, FR-10). Omitted, the
   * stored model is shown as it always was. */
  runnerModel?: string | null
  /** The agent's pool. Given and not empty, the chat's model picker lists it first and then every
   *  catalog model (`a-profile-s-pool-and-a-new-chat-can-use-any-model-of-any-provider`, FR-3),
   *  with the effort as its own control (FR-6). */
  pool?: AgentPoolEntry[]
  agentName?: string
  /** The chat's overrides as the composer will send them: what the next turn runs on is read
   *  from these (`chatChoice`). */
  chatOverrides?: Record<string, string>
  /** The CLI the conversation started on; null before its first turn. */
  poolStartedOn?: string | null
  onChangeChatOverrides?: (overrides: Record<string, string>) => void
  /** The project's runners, to name a stored choice on a runner the pool does not hold. */
  runners?: Array<Pick<Runner, 'id' | 'cli' | 'model' | 'transport'>>
}

/** A compact "Label: Value ▾" trigger + popover listbox — the one interaction shape every
 * catalog-driven control (model, effort, any future one) shares. Exported so
 * ComposerConversationRouting can reuse the same shape for a non-catalog pill
 * (conversation destination isn't a model-catalog control, but the interaction is
 * identical). */
export function ControlPill({
  label,
  valueLabel,
  icon,
  children,
}: {
  label: string
  valueLabel: string
  /** A leading mark (e.g. a provider's brand mark) shown before the value — optional
   * because most pills (Effort, conversation routing) have no icon of their own. */
  icon?: React.ReactNode
  children: (close: () => void) => React.ReactNode
}) {
  const [open, setOpen] = useState(false)
  const rootRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    const closeOnOutsidePointer = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', closeOnOutsidePointer)
    return () => document.removeEventListener('mousedown', closeOnOutsidePointer)
  }, [open])

  return (
    <div ref={rootRef} className="relative">
      <Button
        type="button"
        variant="ghost"
        size="pill"
        onClick={() => setOpen((v) => !v)}
        aria-haspopup="listbox"
        aria-expanded={open}
        className={`${composerControlClassName} min-w-0 max-w-full`}
        // The value is in the tooltip because it is the part that truncates. What the control
        // *is* never does: `Permissions: Edit fi…` is useless, `Permissions: Edit…` is not.
        title={`${label}: ${valueLabel}`}
        // Named in full: where the row is narrow the "Label:" prefix is hidden (F1201).
        aria-label={`${label}: ${valueLabel}`}
      >
        <span className="aw-composer-prefix shrink-0" style={{ color: 'var(--text-3)' }}>{label}: </span>
        {icon}
        <span className="min-w-0 truncate">{valueLabel}</span>
        <span className="shrink-0">▾</span>
      </Button>
      {open && (
        <div
          role="listbox"
          aria-label={label}
          className="absolute left-0 bottom-full mb-1 max-w-64 max-h-56 overflow-y-auto p-1 rounded border z-50"
          style={{
            background: 'var(--surface)',
            borderColor: 'var(--border)',
            boxShadow: '0 8px 24px rgba(0,0,0,0.18)',
          }}
        >
          {children(() => setOpen(false))}
        </div>
      )}
    </div>
  )
}

export function ControlOption({
  active,
  label,
  icon,
  onSelect,
}: {
  active: boolean
  label: string
  icon?: React.ReactNode
  onSelect: () => void
}) {
  return (
    <button
      type="button"
      role="option"
      aria-selected={active}
      data-active={active ? 'true' : 'false'}
      onClick={onSelect}
      className="row-item w-full text-left"
      style={{ color: 'var(--text)' }}
    >
      {active && <Icon name="check" size={14} style={{ color: 'var(--blue)' }} />}
      {icon}
      <span className="min-w-0 flex-1 truncate">{label}</span>
    </button>
  )
}

/** The model a provider runner sends, shown in the pill's place with nothing to open. */
function RunnerModel({ model, label }: { model: string | null; label: string | undefined }) {
  const shown = label ?? model ?? '—'
  return (
    <span
      data-slot="composer-runner-model"
      className={`${composerControlClassName} inline-flex h-8 min-w-0 max-w-full items-center gap-1 px-2.5 text-xs`}
      title={`Model: ${shown}. This profile's runner sends its own model to its provider; change it on the runner.`}
    >
      <span className="aw-composer-prefix shrink-0" style={{ color: 'var(--text-3)' }}>Model: </span>
      <span className="min-w-0 truncate">{shown}</span>
    </span>
  )
}

// The model list gets its own picker (search, grouping, favourites — §4b) rather than the
// generic ControlPill/ControlOption listbox every other pill (Effort, "To") still uses:
// it is the one control the catalog is expected to grow past a flat handful of options.
// See ./ModelPicker.tsx.

function EnumControlPill({
  control,
  effectiveValue,
  onChangeControl,
}: {
  control: ControlDescriptor
  effectiveValue: string | undefined
  onChangeControl: (controlId: string, value: string) => void
}) {
  const value = effectiveValue ?? control.default ?? control.values[0]?.id
  const current = control.values.find((v) => v.id === value)
  return (
    <ControlPill label={control.label} valueLabel={current?.label ?? value ?? '—'}>
      {(close) => (
        <>
          {control.values.map((option) => (
            <ControlOption
              key={option.id}
              active={option.id === value}
              label={option.label}
              onSelect={() => {
                onChangeControl(control.id, option.id)
                close()
              }}
            />
          ))}
        </>
      )}
    </ControlPill>
  )
}

/**
 * Renders the target agent's provider's models and controls, entirely from the catalog —
 * no provider name, model id, or control id is hardcoded here
 * (2026-08-04-hub-model-control-and-provisioning). Renders nothing for a provider the
 * catalog doesn't declare (e.g. runner not yet resolved) rather than guessing.
 */
export function ComposerModelControls({
  runner,
  runnerTransport = null,
  profileContextWindow = 'long_context',
  effectiveModel,
  effectiveControls,
  onChangeModel,
  onChangeControl,
  modelIsRunners = false,
  modelPickerRequest = 0,
  runnerModel,
  pool,
  agentName,
  chatOverrides = {},
  poolStartedOn = null,
  onChangeChatOverrides,
  runners,
}: ComposerModelControlsProps) {
  const { data: catalog } = useModelCatalog()
  const usePool = Boolean(pool && pool.length > 0 && onChangeChatOverrides)
  const choice = usePool ? chatChoice(catalog, pool!, chatOverrides, runners) : undefined
  const providerId = providerForRunner(choice?.cli ?? runner)
  const provider = catalog?.providers.find((p) => p.provider === providerId)
  if (!provider) return null

  // The window is the SDK's: it is offered when the runner this chat will run on is on that
  // transport, and shows the profile's default until the conversation chooses its own (D4).
  const chosenRunnerId = choice?.entry?.runner_id ?? chatOverrides[CHAT_RUNNER_KEY]
  const chosenTransport = chosenRunnerId
    ? (runners?.find((candidate) => candidate.id === chosenRunnerId)?.transport ?? null)
    : runnerTransport
  const offered = (control: ControlDescriptor) =>
    control.id !== 'context_tier' || chosenTransport === 'sdk'
  const effectiveFor = (control: ControlDescriptor) =>
    effectiveControls[control.id] ?? (control.id === 'context_tier' ? profileContextWindow : undefined)

  if (usePool && onChangeChatOverrides) {
    // The chat's own choice: the pool first, then the catalog, beside its own effort pill
    // (FR-3, FR-6); the CLI's other controls (the posture) stay, read from the chosen CLI.
    return (
      <>
        <ChatChoiceControls
          agentName={agentName ?? 'This profile'}
          pool={pool!}
          catalog={catalog}
          provider={provider}
          current={choice}
          chatOverrides={chatOverrides}
          startedOn={poolStartedOn}
          onChange={onChangeChatOverrides}
          openRequest={modelPickerRequest}
        />
        {provider.controls
          .filter((control) => control.kind === 'enum' && !isEntryControl(control.id) && offered(control))
          .map((control) => (
            <EnumControlPill
              key={control.id}
              control={control}
              effectiveValue={effectiveFor(control)}
              onChangeControl={onChangeControl}
            />
          ))}
      </>
    )
  }

  // A model the conversation stores that this CLI does not offer is not what the next turn runs
  // (the Hub withholds it): the pill reads the runner's model, and a line names the stored one.
  // The stored model stays in the overrides the composer sends back.
  const withheld = modelIsRunners ? null : withheldStoredModel(catalog, runner, effectiveModel)
  const pillModel = withheld ? (runnerModel ?? null) : effectiveModel

  return (
    <>
      {modelIsRunners ? (
        <RunnerModel model={effectiveModel} label={providerRunnerModelLabel(catalog, effectiveModel)} />
      ) : (
        <ModelPicker
          provider={provider}
          effectiveModel={pillModel}
          onChangeModel={onChangeModel}
          openRequest={modelPickerRequest}
        />
      )}
      {withheld && (
        <span
          data-testid="composer-withheld-model"
          className="min-w-0 truncate text-[11px]"
          style={{ color: 'var(--text-3)' }}
          title={`${withheld} is this thread's model. ${provider.label} does not offer it, so the next run uses the runner's model. It is kept, and applies again if the profile is bound back to a runner that offers it.`}
        >
          {withheld} is not offered by {provider.label}
        </span>
      )}
      {provider.controls
        .filter((control) => control.kind === 'enum' && offered(control))
        .map((control) => (
          <EnumControlPill
            key={control.id}
            control={control}
            effectiveValue={effectiveFor(control)}
            onChangeControl={onChangeControl}
          />
        ))}
    </>
  )
}
