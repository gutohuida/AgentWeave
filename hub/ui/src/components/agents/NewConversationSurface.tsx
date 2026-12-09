import { useEffect, useRef, useState } from 'react'
import { postureAtRest, useAgents } from '@/api/agents'
import { useRunners } from '@/api/runners'
import { overridesTheAgentAccepts, runnerSetsModel } from '@/lib/runnerProvider'
import { useModelCatalog } from '@/api/modelCatalog'
import { useWorkspacePaths } from '@/api/workspace'
import { useSpecDocuments, useSpecEvents } from '@/api/spec'
import { Icon } from '@/components/common/Icon'
import { cliLabel } from '@/components/agents/pool/poolModel'
import { Button } from '@/components/ui/button'
import { ApiError, deleteJson, postJson, readableRefusal } from '@/api/client'
import { ConversationComposerDock } from '@/components/conversation/ConversationComposerDock'
import {
  NewConversationIntro,
  type ConversationStarter,
} from '@/components/conversation/NewConversationIntro'
import { agentColorVars } from '@/lib/agentColors'
import { setComposerDraft } from '@/lib/composerDrafts'
import { getNewThreadChoices, setNewThreadChoices } from '@/lib/newThreadChoices'
import { useProjectHasNoWork } from '@/api/firstRun'
import { useConfigStore } from '@/store/configStore'
import { useSSE } from '@/hooks/useSSE'

/** Ways to start, offered under the intro. Picking one puts its message in the composer — not
 *  sent: the operator edits and sends. */
const STARTERS: ConversationStarter[] = [
  { label: 'Pick up the next task', message: 'Look at the open tasks assigned to you and start on the most important one.', icon: 'task_alt' },
  { label: 'Catch up on today', message: 'Summarize what changed in the project today and what is still open.', icon: 'event_note' },
  { label: 'Review the latest work', message: 'Review the most recent merged change against its requirements and report anything missing.', icon: 'fact_check' },
]

/** What fits a project with no task and no specification: there is nothing to pick up, catch up on
 *  or review yet (`useProjectHasNoWork`). */
const EMPTY_PROJECT_STARTERS: ConversationStarter[] = [
  // Arms Explore (F1205): the starter exists to start a spec, and without Explore the first turn
  // only interviewed and the spec that followed was not the thread's own.
  { label: 'Describe a change you want', message: 'I want to change this project. Interview me about what I want, then write it up as a specification for me to approve.', icon: 'edit_note', explore: true },
  { label: 'Explain this codebase to me', message: 'Explain how this codebase is laid out and what it does, so I know where a change would go.', icon: 'travel_explore' },
]

interface NewConversationSurfaceProps {
  projectId: string
  /** Visible project context for the unsent message. The persistent header also exposes the
   * switcher, but the composer repeats the scope at the decision point so a message cannot look
   * detached from the project it will mutate. */
  projectName?: string
  /** Who the first message goes to. Pre-selected when the operator started from an agent's row
   *  menu, null when they started from the recency view — but a *default*, never a binding: the
   *  roster below stays live either way. Null opens on the agent this project's new thread last
   *  had (`lib/newThreadChoices.ts`), when it is still in the roster. */
  agent: string | null
  /** Retarget the unsent message. Starting from an agent's row is a shortcut, not a commitment;
   *  arriving with an agent pre-selected and finding the other rows dead is worse than arriving
   *  with none (operator, 2026-08-08). */
  onChooseAgent: (agent: string) => void
  /** Called once the first message has created the conversation. */
  /** `document` is set when the operator declared an exploration before writing. */
  onStarted: (agent: string, conversationId: string, document?: string) => void
  onBackToProject?: () => void
}

/**
 * Where a conversation begins.
 *
 * Composer-primary, deliberately: the alternative is an empty transcript with a composer stuck to
 * the bottom of it, which reads as a conversation that has lost its messages. Nothing is written
 * to the Hub here — a conversation is created by its first message (design.md), so abandoning this
 * surface leaves no record and no untitled row in the tree.
 *
 * The chosen agent lives in the destination rather than in local state, for the same reason the
 * open conversation does: two sources of truth for "who is this for" is how a pre-selected agent
 * ends up outranking the one the operator just clicked.
 */
export function NewConversationSurface({
  projectId,
  projectName,
  agent,
  onChooseAgent,
  onStarted,
  onBackToProject,
}: NewConversationSurfaceProps) {
  const { apiKey } = useConfigStore()
  const { data: rosterData } = useAgents()
  const roster = rosterData ?? []
  const { data: runners = [], refetch: refetchRunners } = useRunners()
  const { data: catalog, isError: catalogFailed } = useModelCatalog()
  const { data: workspacePaths = [] } = useWorkspacePaths()
  // The project's documents: the composer's `@` menu lists them as specs, most recently updated
  // first. This surface is mounted outside ConversationView, so it subscribes to `spec_updated`
  // itself; without it an edited document never moved up the menu here.
  const { data: specDocumentList, isError: specDocumentsFailed } = useSpecDocuments()
  useSpecEvents()
  /* What this project's new thread last had: one set of choices, not one per agent (operator,
   * 2026-12-09). Read once; written back as it changes, so leaving before sending and coming back
   * shows it all again (FR-11), and the next thread starts from it (FR-12), across reopening the
   * app (FR-13). An explicit agent wins over the remembered one and becomes it. */
  const [remembered] = useState(() => getNewThreadChoices(projectId))
  const [pendingOverrides, setPendingOverrides] = useState<Record<string, string>>(remembered.overrides)
  const [rememberedAgent, setRememberedAgent] = useState(remembered.agent)
  // An agent named by the destination becomes the remembered one, so pressing New thread from here
  // keeps it rather than reverting to what was remembered when the screen opened.
  useEffect(() => {
    if (agent) setRememberedAgent(agent)
  }, [agent])
  const [error, setError] = useState<string | null>(null)
  /** Bumped when a starter writes the draft, so the composer remounts and reads it. Not keyed by
   *  agent: retargeting is a change of recipient, and a half-written message survives it. */
  const [composerKey, setComposerKey] = useState(0)
  const hasNoWork = useProjectHasNoWork()

  const rememberedRow = roster.find(
    (candidate) => candidate.name === rememberedAgent && candidate.lifecycle !== 'archived',
  )
  // A remembered agent no longer in the roster, or archived, is not chosen: the screen asks
  // "Who should work on this?" as it does with nothing remembered (FR-8).
  const shownAgent = agent ?? rememberedRow?.name ?? null
  const agentRow = roster.find((candidate) => candidate.name === shownAgent)
  const runnerRow = runners.find((runner) => runner.id === agentRow?.runner_id)
  const posture = postureAtRest(agentRow)

  /* Declaring an exploration before the first message is the one case where the intent
   * genuinely precedes the document: there is no conversation to attach one to and no title to
   * name it from. The document is created from that first message, so the armed state lasts
   * exactly as long as it takes to write one. */
  const [exploring, setExploring] = useState(remembered.explore)

  // The recorded agent is the explicit one, else whatever was remembered — unvalidated, so a
  // roster still loading never erases it.
  const recordedAgent = agent ?? rememberedAgent
  useEffect(() => {
    setNewThreadChoices(projectId, { agent: recordedAgent, overrides: pendingOverrides, explore: exploring })
  }, [projectId, recordedAgent, pendingOverrides, exploring])

  /* A choice the shown agent's runner does not accept is neither shown nor sent; it stays
   * remembered, for an agent that does accept it. Without the catalog the composer shows no model
   * or control pills, so no remembered choice is sent unseen: the run takes its defaults. */
  const acceptedOverrides = catalogFailed ? {} : overridesTheAgentAccepts(pendingOverrides, {
    catalog,
    runner: runnerRow,
    pool: agentRow?.pool,
    runners,
  })
  const changeOverrides = (next: Record<string, string>) => {
    const unaccepted = Object.fromEntries(
      Object.entries(pendingOverrides).filter(([key]) => !(key in acceptedOverrides)),
    )
    setPendingOverrides({ ...unaccepted, ...next })
  }

  /* The Hub answers the first message only once it has tried to start the turn, and preparing the
   * agent's checkout can take a while. The conversation exists, and appears in the rail, from the
   * moment the message is accepted (`queue_entry_queued`), so the operator was left on a cleared
   * composer beside a thread they had to open by hand. This follows it the moment it is announced;
   * the response, when it comes, only does so if that has not already happened. */
  const sending = useRef<{ agent: string; document: string | null; started: boolean } | null>(null)
  const open = (conversationId: string) => {
    const send = sending.current
    if (!send || send.started) return
    send.started = true
    // Started: the agent and overrides carry to the next new thread, Explore does not (FR-12).
    // Written now, not by the effect, since this screen is about to close.
    setNewThreadChoices(projectId, { agent: send.agent, overrides: pendingOverrides, explore: false })
    setExploring(false)
    // Two arguments when there is no document, not a third that happens to be undefined.
    if (send.document) onStarted(send.agent, conversationId, send.document)
    else onStarted(send.agent, conversationId)
  }
  useSSE((event) => {
    if (event.type !== 'queue_entry_queued') return
    const queued = (event.data ?? {}) as {
      project_id?: string
      agent?: string
      conversation_id?: string
      origin_type?: string
    }
    if (
      queued.project_id === projectId &&
      queued.agent === sending.current?.agent &&
      queued.origin_type === 'operator' &&
      queued.conversation_id
    ) {
      open(queued.conversation_id)
    }
  })

  const handleSubmit = async (message: string): Promise<void> => {
    if (!shownAgent) return
    const agent = shownAgent
    setError(null)
    const sentOverrides = acceptedOverrides
    const send = { agent, document: null as string | null, started: false }
    sending.current = send

    /* The document is created BEFORE the turn, not after it. Creating it afterwards left the
     * first message — the one that decides how the agent frames the whole exploration — with no
     * document attached, so the turn context carried no phase and no `submit_spec_document`, and
     * the agent reached for a workflow of its own. That was the entire symptom this control was
     * added to fix, and doing the two in the wrong order reproduced it exactly.
     *
     * No path is sent. The Hub mints a placeholder — a colour and an animal — because this is the
     * one moment at which nobody knows what the document is about, and the name this used to
     * derive from the operator's opening sentence outlived the guess that produced it. The agent
     * renames it once the interview settles the subject. */
    let specDocument: string | null = null
    if (exploring) {
      try {
        const created = await postJson<{ path: string }>(
          `/api/v1/projects/${projectId}/project/documents`,
          { title: message.trim().slice(0, 120) },
        )
        specDocument = created.path
        send.document = specDocument
      } catch {
        // A minted name cannot collide, so this is a real failure rather than the document
        // already being there. Send the turn anyway: losing the operator's first message —
        // the one that decides how the agent frames the whole exploration — is the worse loss.
        specDocument = null
      }
    }

    /* A turn that never starts must not leave its document behind (F330): each refused retry used
     * to mint another empty `exploring` placeholder. Withdrawn through the Hub's own delete, which
     * removes the row, the file and its index entry; best effort, since the refusal is what the
     * operator needs to read, and an orphan is the lesser loss. */
    const withdraw = () => {
      if (sending.current === send) sending.current = null
      if (!specDocument) return
      void deleteJson(`/api/v1/projects/${projectId}/project/documents/${specDocument}`).catch(() => undefined)
    }

    let response: Response
    try {
      response = await fetch(`/api/v1/projects/${projectId}/agent/trigger`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${apiKey}` },
        body: JSON.stringify({
          agent,
          message,
          spec_document: specDocument ?? undefined,
          overrides: Object.keys(sentOverrides).length > 0 ? sentOverrides : undefined,
        }),
      })
    } catch (failure) {
      withdraw()
      throw failure
    }
    if (!response.ok) {
      withdraw()
      // The Hub's own sentence, where it has one (F108). It refuses a request it will never
      // honour and says why; 'Could not start the conversation' throws that away and leaves the
      // operator with a dead composer and no remedy.
      const refusal = new ApiError(response.status, await response.text())
      setError(readableRefusal(refusal, 'Could not start the thread'))
      throw refusal
    }
    const result = (await response.json()) as { conversation_id: string }
    // A model outside the pool may have made the project a runner for it (FR-10); the thread's
    // picker names the stored choice by that runner.
    if (sentOverrides.provider) void refetchRunners()
    open(result.conversation_id)
  }

  const agentChooser = (
    <div className="flex flex-col items-center gap-2" style={{ marginTop: 24 }}>
      <p className="text-center text-[11.5px]" style={{ color: 'var(--text-3)' }}>
        Start with a recent profile, or choose another before you send.
      </p>
      <div className="flex flex-wrap justify-center gap-1.5">
        {roster.map((candidate) => {
          const selected = candidate.name === shownAgent
          return (
            <button
              key={candidate.name}
              type="button"
              data-slot="new-conversation-agent"
              className="new-conversation-agent row-item"
              style={{ width: 'auto' }}
              data-testid={`new-conversation-agent-${candidate.name}`}
              data-active={selected ? 'true' : 'false'}
              aria-pressed={selected}
              onClick={() => onChooseAgent(candidate.name)}
            >
              <span
                className="h-2 w-2 shrink-0 rounded-full"
                style={{ background: agentColorVars(candidate.color_index).accent }}
              />
              {candidate.name}
            </button>
          )
        })}
      </div>
    </div>
  )

  return (
    <div className="flex h-full flex-col overflow-hidden" style={{ background: 'var(--bg)' }}>
      <div className="conversation-header-surface aw-convbar" data-testid="conversation-header">
        <span className="aw-convbar-agent">New thread</span>
        {/* The project the unsent message will act on, repeated at the decision point so it
            cannot look detached from it. */}
        <span
          className="aw-chip"
          data-testid="new-conversation-project-context"
          style={{ background: 'var(--surface-2)', borderColor: 'var(--border)', color: 'var(--text-2)' }}
        >
          <Icon name="folder_open" size={13} />
          Project: {projectName ?? projectId}
        </span>
        <div className="aw-convbar-end">
          {onBackToProject && (
            <Button variant="ghost" size="icon-xs" onClick={onBackToProject} aria-label="Back to project" title="Back to project">
              <Icon name="arrow_left" size={15} />
            </Button>
          )}
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto" data-testid="new-conversation-surface">
        {agentRow ? (
          <NewConversationIntro
            agent={agentRow}
            runnerLabel={runnerRow ? cliLabel(runnerRow.cli) : null}
            starters={hasNoWork ? EMPTY_PROJECT_STARTERS : STARTERS}
            headlineTestId="new-conversation-headline"
            onPick={(message, starter) => {
              if (!shownAgent) return
              setComposerDraft(projectId, shownAgent, null, message)
              setComposerKey((key) => key + 1)
              // Turned off again before sending, the message goes as an ordinary one.
              if (starter.explore) setExploring(true)
            }}
          />
        ) : (
          <div className="aw-newconv">
            <span className="new-conversation-icon" aria-hidden="true">
              <Icon name="chat" size={20} />
            </span>
            {/* Unbound, the line is the question that has to be answered first, not decoration. */}
            <h2 className="aw-newconv-title" data-testid="new-conversation-headline">
              {shownAgent ? `New thread with ${shownAgent}` : 'Who should work on this?'}
            </h2>
          </div>
        )}
        {agentChooser}
      </div>

      <ConversationComposerDock
        selected={[]}
        onToggleOption={() => undefined}
        composer={{
          // Read again once the roster answers when no agent was named: the remembered agent is
          // only shown then, and its draft is the one to show (the composer reads it at mount).
          key: agent === null && rosterData === undefined ? `${composerKey}-roster` : composerKey,
          agent: shownAgent ?? 'a profile',
          projectId,
          conversationId: null,
          isRunning: false,
          onSubmit: handleSubmit,
          placeholder: shownAgent ? undefined : 'Choose a profile, then write your first message…',
          disabledReason: shownAgent ? undefined : 'Choose a profile to start',
          workspacePaths,
          specDocuments: specDocumentList?.documents,
          specDocumentsStatus: specDocumentList ? undefined : specDocumentsFailed ? 'error' : 'loading',
          runner: runnerRow?.cli ?? null,
          runnerTransport: runnerRow?.transport ?? null,
          profileContextWindow: agentRow?.config?.copilot_context_window ?? 'long_context',
          effectiveModel: runnerRow?.model ?? null,
          modelIsRunners: runnerSetsModel(runnerRow),
          effectiveControls: posture,
          pendingOverrides: acceptedOverrides,
          onPendingOverridesChange: changeOverrides,
          // A new chat starts on the default and may choose any entry (FR-9).
          pool: agentRow?.pool,
          runners,
          poolStartedOn: null,
          specDocumentLabel: null,
          specArmed: exploring,
          onOpenSpecPicker: () => setExploring(true),
          onStartExploration: () => setExploring(true),
          onStopExploring: () => setExploring(false),
        }}
      >
        {error && (
          <span role="alert" className="text-center text-[11px]" style={{ color: 'var(--red)' }}>
            {error}
          </span>
        )}
      </ConversationComposerDock>
    </div>
  )
}
