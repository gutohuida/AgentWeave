import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Icon } from '@/components/common/Icon'
import { Button } from '@/components/ui/button'
import { useSSEConnectionState } from '@/hooks/useSSE'
import {
  AgentSummary,
  useAgentOutput,
  useAgents,
  postureAtRest,
} from '@/api/agents'
import {
  conversationErrorMessage,
  conversationLabel,
  archiveConversation,
  renameConversation,
  unarchiveConversation,
  useAgentChatHistory,
  useAgentConversations,
  useAgentRecentChat,
  releaseConversationTask,
  type AgentConversation,
} from '@/api/agentChat'
import { NEW_CONVERSATION_ID, checkpointsDestination, goTo } from '@/lib/navigation'
import type { TraceTarget } from '@/store/panelTabsStore'
import { useQueueStatus, useQueuedEntries, releaseQueueEntry, withdrawQueueEntry } from '@/api/queue'
import { useRunners } from '@/api/runners'
import { useMinuteClock, useUsageWindows } from '@/api/usageWindows'
import { overridesForRunner, runnerSetsModel } from '@/lib/runnerProvider'
import { useWorkspacePaths } from '@/api/workspace'
import { usePreparingWorkspaces } from '@/api/workspacePreparation'
import { ConversationPreparing } from './ConversationPreparing'
import { useSpecDocuments } from '@/api/spec'
import { useAnswerSpecDocumentOffer, useConversationSpecDocuments } from '@/api/conversationSpec'
import { SpecCreatedNote } from '@/components/conversation/SpecCreatedNote'
import {
  continueConversation,
  cutOver,
  dismissCheckpointWarning,
  useCheckpoints,
  useProjectCheckpoints,
} from '@/api/checkpoints'
import { ApiError, deleteJson, readableApiError, readableRefusal } from '@/api/client'
import { useAccounting, useConversationAccounting } from '@/api/accounting'
import { formatAiCredits } from '@/components/accounting/accountingDisplay'
import { useConfigStore } from '@/store/configStore'
import {
  checkpointOperationKey,
  useCheckpointOperationStore,
  writeCheckpoint,
} from '@/store/checkpointOperationStore'
import { AgentTimeline, type TurnNote } from './AgentTimeline'
import { ConversationSettingsProposal } from '@/components/settings-proposals/LiveSettingsProposal'
import { splitProposalEntries } from '@/components/settings-proposals/settingsProposalModel'
import { BannerStack, type ConversationBanner } from './BannerStack'
import { PermissionRequestCard } from './PermissionRequestCard'
import { openPermissionRequestsFor } from '@/lib/pendingPermissions'
import { usePendingPermissionRequests } from '@/api/permissions'
import { activeQuestionFor, isWaitedOn } from '@/lib/pendingQuestions'
import { useAnswerQuestion, useDeclineQuestion, useQuestions } from '@/api/questions'
import { handoffLabel, handoffReason, type HandoffState } from '@/lib/checkpointControl'
import { ConversationBar } from '@/components/conversation/ConversationBar'
import type { ComposerInsertRequest } from '@/components/agents/Composer'
import { foldedComposerReason } from '@/lib/foldPresentation'
import { ConversationComposerDock } from '@/components/conversation/ConversationComposerDock'
import { useDiagnosticsHidden } from '@/lib/diagnosticsPreference'
import { hubDate } from '@/lib/hubTime'
import { toast } from '@/lib/toast'
import { chatStartedOn } from './pool/poolModel'

interface AgentOutputPanelProps {
  agent: AgentSummary
  onBackToProject?: () => void
  /** The conversation-header entry point to this agent's configuration. The other is the agent's
   *  row menu in navigation; both reach the same destination. */
  onOpenAgentSettings?: () => void
  /** The conversation this panel renders, resolved by the destination. `null` means the agent
   *  has none yet, and the next message starts one. */
  conversationId?: string | null
  /** Move the destination. The panel calls this for the moves it causes itself — the trigger
   *  returning a real conversation id for a first message. It never holds the answer; the
   *  destination does. */
  onSelectConversation?: (conversationId: string | null) => void
  /** The specification document the operator has open, when this panel is the specification
   *  workspace's chat. Sent with the trigger so the Hub can name it in the turn context; never
   *  added to the operator's message. `null` on every other surface, and on the Spec page
   *  before a document resolves. */
  specDocumentPath?: string | null
  /** The open document's display name, and the way to choose another. Both come from the
   *  conversation view, which owns the picker; omitted, the composer renders no Spec pill. */
  specDocumentLabel?: string | null
  onOpenSpecPicker?: () => void
  onStartExploration?: () => void
  onStopExploring?: () => void
  /** fix-D15 (F652): Explore was pressed and no document exists yet. Set only while armed: the
   *  next send creates the document through it first, names it on the turn, and withdraws it if
   *  the turn is refused, as a new conversation does. */
  createExploration?: (message: string) => Promise<string>
  /** The document `createExploration` made, once its turn was accepted. */
  onExplorationStarted?: (path: string) => void
  /** Reopen a document not currently attached to this conversation. See Composer's prop of the
   *  same name for why this is distinct from `onOpenSpecPicker`. */
  onOpenExistingSpec?: () => void
  /** Open a document the operator chose from a notice: written to the conversation and shown. */
  onOpenSpecDocument?: (path: string) => void
  specBusy?: boolean
  /** Forwarded to `Composer` verbatim — see its prop of the same name (task 5.4,
   *  `2026-08-18-one-shell-three-panels`). */
  insertRequest?: ComposerInsertRequest | null
  /** Opens or hides the panel shell independently of any attached document (task B5,
   *  `2026-08-18-a-loop-writes-its-own-queue`) — the only way to reach a document-free tenant
   *  like the `loops` index from a bare conversation. Omitted, no toggle renders — every caller
   *  that hosts a shell passes it; `NewConversationSurface`, which has no shell at all, does not. */
  onTogglePanel?: () => void
  /** Whether the shell is currently open, for the toggle's pressed state. Meaningless without
   *  `onTogglePanel`. */
  panelOpen?: boolean
  /** Opens this thread's Checkpoints side-panel tab on one checkpoint, or on its list with `null`
   *  (leaner-navigation FR-8, FR-10). Omitted, a checkpoint opens in its thread through the address. */
  onOpenCheckpointsPanel?: (checkpointId: string | null) => void
  /** Opens the Trace side-panel tab on this thread's trace or one run's (FR-4). Omitted, the ⋯
   *  menu offers no trace. */
  onOpenTracePanel?: (target: TraceTarget) => void
}

/* Both prompts that used to live here are gone, and nothing replaces them.
 *
 * They asked the agent to invoke an `aw-checkpoint` skill AgentWeave never installed and to
 * write beneath `.agentweave/shared/checkpoints/`, a path outside its own worktree — one runtime
 * was sandbox-blocked from it, the other silently created a nested copy nothing reads. The
 * successor was then told to read `.agentweave/shared/context.md`, which nothing has ever
 * written. Both presses reported "Handoff ready", because readiness meant the run had ended.
 *
 * The Hub now generates the checkpoint from the conversation's own record and hands it to the
 * successor as a queued entry, so there is no prompt to send and no file for anyone to find.
 */
interface TriggerResult {
  status: string
  waiting_reason?: string | null
  conversation_id: string
  provider_session_id?: string | null
}

function emptyToUndefined(overrides: Record<string, string>): Record<string, string> | undefined {
  return Object.keys(overrides).length > 0 ? overrides : undefined
}

/** Breathing room above a turn pinned to the top of the viewport — enough that it does not look
 *  clipped against the edge, small enough that it still reads as "the top". */
const TAIL_TOP_PADDING_PX = 8

/** Kept back from the tail spacer so the newest turn never sits flush against the composer. */
const TAIL_BOTTOM_GAP_PX = 24

/** The height the tail spacer has to leave room for: the newest turn, and everything the timeline
 *  renders after it (F348). The working indicator, queued entries and the waiting line all sit
 *  below the newest turn but outside `[data-turn-boundary]`, and sizing the spacer from the turn
 *  alone left their height below the viewport when the turn was pinned — 43px with the indicator
 *  alone, past `handleScroll`'s 40px, so following switched itself off during every running turn.
 *  The timeline is a flex column, so each rendered sibling also brings the column's gap. */
function tailHeight(newest: HTMLElement): number {
  const column = newest.parentElement
  const gap = column ? parseFloat(getComputedStyle(column).rowGap) || 0 : 0
  let height = newest.offsetHeight
  for (let next = newest.nextElementSibling; next; next = next.nextElementSibling) {
    const rendered = (next as HTMLElement).offsetHeight
    if (rendered > 0) height += gap + rendered
  }
  return height
}

/** The interjection tray's own bottom margin (`.conversation-interject-tray`), counted into the
 *  inset it covers. Kept equal to the CSS by hand; it is one number. */
const TRAY_BOTTOM_GAP_PX = 8

/** Room the conversation needs for the tray to float over it. The floating column is capped at 60%
 *  of the conversation's height, so below this it would show less of the question than the inline
 *  placement's largest cap (INLINE_MAX_PX = 0.6 × 240) — measured before this existed: 41px of an
 *  eight-option question at 560px wide, and nothing at all at 420×560, where the project rail
 *  stacks above the panel and leaves the conversation about 68px. */
const FLOAT_MIN_ROOM_PX = 240

/** Inline, the question takes the conversation's room — never more, so the composer and its send
 *  button (which is what confirms a chosen option) stay on screen — between these bounds. The floor
 *  is its header row and the first line of the question: below it the card would show nothing
 *  useful, and only then may it push the composer down, by at most the difference. */
const INLINE_MIN_PX = 72
const INLINE_MAX_PX = 144

/** The composer column's `gap-2`, which an inline tray adds below itself. */
const INLINE_GAP_PX = 8

/** Titles are capped at 120 characters; the continuity line is one row of 11px text under the
 *  composer. Shortened here rather than at the source, because the rail wants the whole thing. */
const CONTINUITY_LABEL_MAX = 44
function continuityLabel(conversation: AgentConversation): string {
  const label = conversationLabel(conversation)
  return label.length > CONTINUITY_LABEL_MAX ? `${label.slice(0, CONTINUITY_LABEL_MAX).trimEnd()}…` : label
}

export function AgentOutputPanel({
  agent,
  onBackToProject,
  onOpenAgentSettings,
  conversationId = null,
  onSelectConversation,
  specDocumentPath = null,
  specDocumentLabel = null,
  onOpenSpecPicker,
  onStartExploration,
  onStopExploring,
  createExploration,
  onExplorationStarted,
  onOpenExistingSpec,
  onOpenSpecDocument,
  specBusy = false,
  insertRequest = null,
  onTogglePanel,
  panelOpen = false,
  onOpenCheckpointsPanel,
  onOpenTracePanel,
}: AgentOutputPanelProps) {
  // `lines` is no longer read here. Its only consumer was the effect that watched the output
  // stream for a completed run in order to call a handoff "ready" — the exact inference this
  // capability replaces. The hook itself stays: it keeps the output subscription alive and
  // still answers `isLoading`.
  const { isLoading } = useAgentOutput(agent.name)
  const bottomRef    = useRef<HTMLDivElement>(null)
  const containerRef = useRef<HTMLDivElement>(null)
  /** Height of the blank tail below the newest turn. See the layout effect below. */
  const [tailSpacer, setTailSpacer] = useState(0)
  const [autoscroll, setAutoscroll] = useState(true)
  /** A disclosure clicked while following can resize twice: its own body appears, then the tail
   * spacer shrinks to compensate. Scroll events between those layouts are not operator intent. */
  const preserveFollowingResizeRef = useRef(false)
  const [disclosureResizeSignal, setDisclosureResizeSignal] = useState(0)
  /** The `agent:conversation` this pane has already landed on, so it lands once and not again
   *  every time a streaming response re-measures the tail. */
  const landedOnRef = useRef<string | null>(null)
  /** The newest turn (by its count of turns, not its element: a turn's key moves from its
   *  position to its run id once the run starts, which remounts it) that has already had its one rest at the top of the viewport, or that the
   *  operator has since been taken to the end of. A turn rests once; after that following is
   *  ordinary bottom-following, so scrolling to the bottom yourself still resumes it. */
  const restedTurnRef = useRef<number | null>(null)
  /** The `scrollTop` the view was put at to rest, while it is still there. The scroll event that
   *  assignment raises is not the operator's, and must not read "at the bottom" as following. */
  const restScrollTopRef = useRef<number | null>(null)

  const { apiKey, selectedProjectId: projectId } = useConfigStore()
  const [isSending, setIsSending] = useState(false)
  const onSelectConversationRef = useRef(onSelectConversation)
  onSelectConversationRef.current = onSelectConversation
  /** Where the panel itself last sent the destination — the first message of a new conversation
   *  landing on its real id, or the handoff handing over to a fresh one. The reset below exists
   *  for the operator *leaving* a conversation; a move the panel just made is a continuation of
   *  what it was already doing, and resetting it would wipe the state and the notice set in the
   *  same batch. Recorded as the destination rather than a bare flag so it can only ever suppress
   *  the arrival it was set for. */
  const selfDirectedMoveRef = useRef<string | null | undefined>(undefined)
  const moveTo = (next: string | null) => {
    if (!onSelectConversationRef.current) return
    selfDirectedMoveRef.current = next
    onSelectConversationRef.current(next)
  }
  const [handoffState, setHandoffState] = useState<HandoffState>('idle')
  /** Set once a handoff has been prepared: the conversation on screen is finished, and the next
   *  message must start a fresh one carrying the resume prefix. Local rather than a destination,
   *  because no conversation exists to navigate to yet — moving the destination here would send
   *  the operator to the new-conversation surface and lose the prepared handoff with it. */
  const [startingFresh, setStartingFresh] = useState(false)
  const [sessionNotice, setSessionNotice] = useState<string | null>(null)
  const [submissionError, setSubmissionError] = useState<string | null>(null)
  const [isStopping, setIsStopping] = useState(false)
  const [pendingOverrides, setPendingOverrides] = useState<Record<string, string>>({})
  /** Dismissed in this session, before the stored state has been read back. Cleared on arrival
   *  at another conversation by the reset effect, which is where every per-conversation flag
   *  belongs. */
  const [warningDismissed, setWarningDismissed] = useState(false)
  const [releasedBinding, setReleasedBinding] = useState(false)
  const { data: permissionRequests = [] } = usePendingPermissionRequests()
  const { data: openQuestions = [] } = useQuestions(false)
  const answerQuestion = useAnswerQuestion()
  const declineQuestion = useDeclineQuestion()
  const [questionSelection, setQuestionSelection] = useState<string[]>([])
  // The same selector the card renders from. Deriving it separately here was safe while only one
  // question could be outstanding; with a batch the two could order differently, and the operator
  // would read one question while answering another.
  const pendingQuestion = activeQuestionFor(
    openQuestions,
    agent.name,
    startingFresh ? null : (conversationId ?? null),
  ).question
  /** A permission request the run is blocked on is showing. It floats over the foot of the
   *  conversation in a tray (F345) rather than stacking in the composer's own column, where an
   *  unbounded card squeezed the transcript to nothing and could push the composer itself off the
   *  bottom of the panel. A question is not in the tray: it docks inside the composer's surface,
   *  capped (`DOCKED_MAX_HEIGHT`), because the box below it is where the answer is written. */
  const hasInterjection =
    openPermissionRequestsFor(
      permissionRequests,
      agent.name,
      startingFresh ? null : (conversationId ?? null),
    ).length > 0
  const trayRef = useRef<HTMLDivElement>(null)
  /** The panel, its header and its composer area: the room the conversation has is what the panel
   *  leaves after the other two, read from natural sizes so it does not depend on where the tray
   *  currently sits (see the placement effect). */
  const panelRef = useRef<HTMLDivElement>(null)
  const headerRef = useRef<HTMLDivElement>(null)
  const composerAreaRef = useRef<HTMLDivElement>(null)
  const [inlineCap, setInlineCap] = useState(INLINE_MAX_PX)
  /** How much of the conversation's foot the tray covers. Reserved below the newest entry, so
   *  the end of the conversation can still be scrolled into view above the tray — what a floating
   *  panel costs when it does not do this is the last messages. */
  const [trayInset, setTrayInset] = useState(0)
  const trayInsetRef = useRef(0)
  trayInsetRef.current = trayInset
  /** Where the tray sits. `float` over the conversation's foot when there is room for that;
   *  `inline` in the composer's column when the conversation is too short for a floating tray to
   *  show a useful part of the question — a narrow window, where the project rail stacks above the
   *  panel. Inline, the question takes the conversation's room (`inlineCap`), and pushes the
   *  composer down only to keep its own minimum. */
  const [trayPlacement, setTrayPlacement] = useState<'float' | 'inline'>('float')
  const trayPlacementRef = useRef(trayPlacement)
  trayPlacementRef.current = trayPlacement
  const { data: conversations = [] } = useAgentConversations(agent.name)
  // Read inside the effect below rather than as a dependency: useAgentConversations's
  // mocked (and, across a react-query refetch, sometimes genuinely fresh) array
  // reference changes more often than the value it carries — depending on the array
  // itself re-fires the effect on every such change and loops forever when the derived
  // setState result is itself a new object each time.
  const conversationsRef = useRef(conversations)
  conversationsRef.current = conversations

  // Arriving at a different conversation clears everything that described the last one. The
  // auto-select-most-recent effect that used to sit beside this is gone: it is now part of
  // resolving the destination (`resolveConversationSelection`), which is what makes it possible
  // to *not* auto-select onto the new-conversation surface.
  useEffect(() => {
    const sentTo = selfDirectedMoveRef.current
    selfDirectedMoveRef.current = undefined
    if (sentTo !== undefined && sentTo === conversationId) return
    setHandoffState('idle')
    setStartingFresh(false)
    setWarningDismissed(false)
    setReleasedBinding(false)
    setSessionNotice(null)
    setSubmissionError(null)
    setIsStopping(false)
  }, [agent.name, conversationId])

  // The composer's model/effort pills show the open conversation's own persisted overrides
  // (task: "An override survives reload"). Task 8.4: this still fires on conversation change now
  // that the conversation arrives as a prop rather than as local state.
  useEffect(() => {
    const current = conversationsRef.current.find((c) => c.id === conversationId)
    const seeded = current?.runtime_overrides ?? {}
    // Skip the update when the seeded value is already equivalent — without this, a
    // fresh-but-equal object from a react-query refetch would still trigger a render.
    setPendingOverrides((existing) =>
      JSON.stringify(existing) === JSON.stringify(seeded) ? existing : seeded,
    )
    // conversations.length (not the array itself) re-seeds once the list first arrives,
    // without depending on an identity that changes more often than its content does.
  }, [agent.name, conversationId, conversations.length])


  /* The effect that used to sit here is deleted, not replaced.
   *
   * It watched the output stream for a completed run and, on seeing one, declared "Handoff
   * ready". That is precisely the defect this capability removes: readiness meant the run had
   * ended, so a run that wrote nothing and asked the operator a question was reported ready
   * twice. Readiness is now a property of a checkpoint record that exists and passed its probes,
   * which the Hub decides and `handleCheckpoint` reads from the response.
   */

  function handleScroll() {
    const el = containerRef.current
    if (!el) return
    if (preserveFollowingResizeRef.current) return
    if (restScrollTopRef.current !== null) {
      if (Math.abs(el.scrollTop - restScrollTopRef.current) <= 1) return
      restScrollTopRef.current = null
    }
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40
    setAutoscroll(atBottom)
  }

  function handleTimelineClickCapture(event: React.MouseEvent<HTMLDivElement>) {
    const target = event.target
    if (!(target instanceof Element) || !target.closest('[data-preserve-bottom-on-resize]')) return
    const el = containerRef.current
    if (!el) return
    preserveFollowingResizeRef.current =
      el.scrollHeight - el.scrollTop - el.clientHeight < 40
  }

  /** Move the viewport to the newest entry.
   *
   * Assigns `scrollTop` rather than calling `scrollIntoView({behavior:'smooth'})` or deferring
   * through `requestAnimationFrame`. Both of those are driven by the browser's frame loop, and a
   * document that is not being painted — an unfocused or offscreen window — starves it: measured
   * live, `rAF` never fired and a smooth scroll left `scrollTop` at 0, while a direct assignment
   * landed immediately. Following a conversation must not depend on whether the window happens to
   * be painting.
   *
   * "Newest" means the top of the newest turn while the tail spacer has room for it there, and the
   * very bottom once it does not. Operator, 2026-08-18: "the message that I just sent to look like
   * the first message" — a sent message rises to the top of the viewport with the response
   * streaming into the space below it, instead of the whole conversation lurching upward line by
   * line.
   *
   * With `rest`, which only following passes, a newest turn taller than the viewport does not
   * hand over to bottom-following: it stays with its top (the operator's message) at the top, and
   * following turns off so Jump to newest is offered. Operator, 2026-12-08: following a long answer
   * to its last line meant scrolling back up to read it on every turn. It rests once per turn;
   * landing, Jump to newest and the operator scrolling to the bottom all take it to the end.
   */
  const scrollToNewest = useCallback((options?: { rest?: boolean }) => {
    const el = containerRef.current
    if (!el) return
    const turns = el.querySelectorAll<HTMLElement>('[data-turn-boundary]')
    const newest = turns[turns.length - 1]
    if (tailSpacer > 0 && newest) {
      const delta = newest.getBoundingClientRect().top - el.getBoundingClientRect().top
      el.scrollTop += delta - TAIL_TOP_PADDING_PX
      return
    }
    // Whether the newest turn is long is measured here, not read from `tailSpacer`. In the first
    // layout pass after a turn arrives the spacer is still the previous render's: 0 under a long
    // turn before it, though the new one is short, and 0 under a new conversation's first entry
    // before it is measured at all. Trusting it rested a short answer (and stopped following it)
    // and released a first turn before it grew (QA, CVLSA-1 send-backs). An unlaid-out turn
    // (offsetHeight 0) is not known to be long.
    const overflows =
      !!newest &&
      newest.offsetHeight > 0 &&
      el.clientHeight - trayInsetRef.current - tailHeight(newest) - TAIL_BOTTOM_GAP_PX <= 0
    if (options?.rest && newest && overflows && restedTurnRef.current !== turns.length) {
      restedTurnRef.current = turns.length
      const delta = newest.getBoundingClientRect().top - el.getBoundingClientRect().top
      el.scrollTop += delta - TAIL_TOP_PADDING_PX
      restScrollTopRef.current = el.scrollTop
      setAutoscroll(false)
      return
    }
    // Taken to the end of a turn that already overflows, it does not rest afterwards.
    if (!options?.rest && overflows) restedTurnRef.current = turns.length
    restScrollTopRef.current = null
    el.scrollTop = el.scrollHeight
  }, [tailSpacer])

  const agentIsRunning = agent.status === 'running'
  // F844: `status` is the agent's. When the roster says the live run belongs to a different
  // conversation than the one on screen, this conversation has no turn of its own: no chip, no
  // Stop (which would stop that other run), no "responding" placeholder. A message sent here
  // still queues behind it, which the placeholder says. An older Hub or a run with no
  // conversation leaves the id empty and reads as before.
  //
  // FR-11 (`one-profile-runs-many-turns-at-once-on-different-tasks`): with profiles running in
  // parallel the agent can have several runs, so this conversation is running exactly when one of
  // `running_runs` is its own, whichever started last. A Hub that predates the list sends none,
  // and the single `running_conversation_id` decides as before.
  const runningRuns = agent.running_runs ?? []
  const ownRun = conversationId
    ? runningRuns.find((run) => run.conversation_id === conversationId)
    : undefined
  const elsewhereRun = [...runningRuns]
    .reverse()
    .find((run) => !!run.conversation_id && run.conversation_id !== conversationId)
  const runningConversationId = runningRuns.length > 0
    ? (ownRun ? null : elsewhereRun?.conversation_id ?? null)
    : agent.running_conversation_id ?? null
  const busyElsewhere =
    agentIsRunning && !ownRun && !!runningConversationId && runningConversationId !== conversationId
  const isRunning = agentIsRunning && !busyElsewhere
  useEffect(() => {
    if (!isRunning) setIsStopping(false)
  }, [isRunning])
  const handoffUnavailable = agent.runner === 'manual'
  const interactionLocked =
    agentIsRunning || isSending || handoffState === 'preparing'
  // A prepared handoff closes the conversation on screen even though the destination still names
  // it: nothing further belongs in it, so it stops being the open conversation here.
  const currentConversationId = startingFresh ? undefined : conversationId ?? undefined
  // Sending with nothing open starts a conversation whether or not the operator asked for one
  // explicitly — a brand-new agent has none to continue either.
  const startsFresh = !currentConversationId
  const currentConversation = conversations.find((c) => c.id === currentConversationId)
  // The other conversation's name and whether its turn waits on the operator's own answer: the two
  // things the bar says in place of a chip and a Stop (F844).
  const busyConversation = busyElsewhere
    ? conversations.find((c) => c.id === runningConversationId)
    : undefined
  const busyElsewhereNote =
    busyElsewhere && runningConversationId
      ? {
          title: busyConversation ? conversationLabel(busyConversation) : runningConversationId,
          waitingOnYou:
            openQuestions.some(
              (q) =>
                q.from_agent === agent.name
                && q.conversation_id === runningConversationId
                && isWaitedOn(q)
                && !q.answered
                && !q.declined,
            )
            // F928: a permission card sits in the conversation whose run asked, so from here the
            // note is where the operator learns it is waiting on them.
            || permissionRequests.some(
              (r) =>
                r.agent === agent.name
                && r.conversation_id === runningConversationId
                && r.status === 'pending',
            ),
          onOpen: onSelectConversation ? () => onSelectConversation(runningConversationId) : undefined,
        }
      : null

  const { data: roster = [] } = useAgents()
  const { data: runners = [], refetch: refetchRunners } = useRunners()
  const targetAgentRow = roster.find((a) => a.name === agent.name)
  const targetRunnerRow = runners.find((r) => r.id === targetAgentRow?.runner_id)
  // What the run will do at rest, from the agent rather than from the catalog. The Composer
  // layers the conversation's own overrides on top of this; it sends only those, so showing the
  // agent's default here states what will happen without silently turning it into a choice the
  // operator made for this one conversation.
  const agentDefaultControls = postureAtRest(targetAgentRow)
  const { data: accounting } = useAccounting()
  const { data: conversationUsage } = useConversationAccounting(currentConversationId ?? null)
  const { data: queueStatus } = useQueueStatus(agent.name)
  // A failed read shows no bars rather than a stale or invented figure.
  const { data: usageReading, error: usageError } = useUsageWindows()
  const usageWindows = usageError ? null : (usageReading ?? null)
  const usageNow = useMinuteClock()
  /** Undelivered entries addressed to the conversation on screen. A checkpoint handed to a
   *  successor is exactly this, which is why the Continue control keys on it rather than on
   *  "was this conversation created by a handoff". */
  const { data: queuedEntries = [] } = useQueuedEntries(agent.name)
  /** Deliberately unchanged by F131, and not the fix for it. This gate reads client-side state
   *  in which *another* conversation's older entry does not appear, so it can be satisfied and
   *  the Hub can still start that other conversation's turn instead. It is what makes the
   *  substitution uncommon; it is not what could make it impossible. The honesty lives in what
   *  the answer says, not in whether the button renders. */
  const hasQueuedWork = queuedEntries.some(
    (entry) => entry.conversation_id === currentConversationId,
  )
  const { data: workspacePaths = [] } = useWorkspacePaths()
  // The checkout this conversation's turn is waiting on, while the Hub writes it. A failed read
  // claims nothing either way: the thread behaves as it did before the line existed, rather than
  // trusting the last answer, which may name a checkout that has finished since.
  const { data: preparations = [], isError: preparationsUnknown } = usePreparingWorkspaces()
  const preparation =
    startingFresh || preparationsUnknown
      ? undefined
      : preparations.find((p) => p.conversation_id === currentConversationId)
  // The project's documents: the composer's `@` menu lists them as specs.
  const { data: specDocumentList, isError: specDocumentsFailed } = useSpecDocuments()
  // Change documents an agent created in this conversation, offered to the operator (FR-7).
  const offeredDocuments = useConversationSpecDocuments(projectId, startingFresh ? null : (conversationId ?? null))
  const answerOffer = useAnswerSpecDocumentOffer(projectId, startingFresh ? null : (conversationId ?? null))
  const answerSpecOffer = (path: string, answer: 'open' | 'not_now') =>
    answerOffer.mutate(
      { path, answer },
      {
        onSuccess: () => (answer === 'open' ? onOpenSpecDocument?.(path) : undefined),
        onError: (err) => toast({ title: readableApiError(err, 'The Hub refused this.'), tone: 'error' }),
      },
    )
  /* A change document an agent created here is offered by a quiet line under the message of the
   * turn that created it (F1208), not by a card above the composer. Its wording says what happened,
   * so it holds at any later step. A failed read is said where the line would be, never shown as
   * nothing offered. */
  const specOfferNotes: TurnNote[] = offeredDocuments.error
    ? [
        {
          key: 'spec-offer-read-error',
          runId: null,
          node: (
            <p className="aw-spec-created-note" data-testid="conversation-spec-offer-error">
              Could not read the documents offered here: {readableApiError(offeredDocuments.error, 'the Hub did not answer.')}
            </p>
          ),
        },
      ]
    : (offeredDocuments.data?.offers ?? [])
        .filter((offer) => offer.path !== specDocumentPath)
        .map((offer) => ({
          key: `spec-offer-${offer.path}`,
          runId: offer.run_id ?? null,
          node: (
            <SpecCreatedNote
              path={offer.path}
              title={offer.title}
              createdBy={offer.created_by}
              busy={answerOffer.isPending}
              onOpen={() => answerSpecOffer(offer.path, 'open')}
              onDismiss={() => answerSpecOffer(offer.path, 'not_now')}
            />
          ),
        }))
  const conversationChat = useAgentChatHistory(agent.name, currentConversationId ?? null)
  const recentChat = useAgentRecentChat(agent.name)
  const chat = currentConversationId ? conversationChat : recentChat
  // A settings proposal made here is drawn as a card under the turn that made it, not as a message
  // (spec agents-propose-settings-changes-the-operator-edits-and-applies, D5).
  const { messages: timelineEntries, proposals: proposalsHere } = useMemo(
    () => splitProposalEntries(chat.data?.entries ?? []),
    [chat.data?.entries],
  )
  const proposalNotes: TurnNote[] = proposalsHere.map((p) => ({
    key: `settings-proposal-${p.proposalId}`,
    runId: p.runId,
    node: <ConversationSettingsProposal proposalId={p.proposalId} />,
  }))
  const hasHopHeld = timelineEntries.some(
    (entry) => entry.hop_budget_exceeded && entry.delivery_state === 'queued',
  )
  // This panel reads neither half; it is the only thing that can carry them. Both come off the
  // SAME response, which is the point: `runs` is keyed to the runs `entries` names, so a turn
  // rendered here always has its run's row. Taking it from `useAgentTimeline` instead keyed it
  // to that route's fifty-event window, and a turn whose events had aged out of that window lost
  // its terminal label and its "Worked for Ns" (F274). The timeline route keeps its own map —
  // it is correct for its own events — and this component no longer calls it.
  const runFacts = chat.data?.runs ?? {}
  const sseConnectionState = useSSEConnectionState()
  const [diagnosticsHidden, setDiagnosticsHidden] = useDiagnosticsHidden()
  // The conversation's most recent run: the one that started last, taken from the run rows rather
  // than the order the entries arrive in. The per-turn trace link beside each turn stays.
  const latestRunId =
    Object.entries(runFacts)
      .map(([id, facts]) => ({ id, at: hubDate(facts.started_at).getTime() }))
      .filter((run) => !Number.isNaN(run.at))
      .sort((a, b) => b.at - a.at)[0]?.id ?? null

  /** When the turn running now began, from its run row (the newest one with no end), so the bar's
   *  "working · 2m 14s" reads the same after a reload as it did when the turn started. */
  const runningSince = isRunning
    ? Object.values(runFacts)
        .filter((facts) => !facts.ended_at)
        .map((facts) => hubDate(facts.started_at).getTime())
        .filter((time) => !Number.isNaN(time))
        .sort((a, b) => b - a)[0] ?? null
    : null
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (runningSince === null) return
    setNow(Date.now())
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [runningSince])
  const elapsedSeconds = runningSince !== null ? Math.max(0, Math.round((now - runningSince) / 1000)) : null

  const conversationTarget = currentConversationId && projectId
    ? { projectId, agent: agent.name, conversationId: currentConversationId }
    : null
  const handleRename = (title: string) => {
    if (!conversationTarget) return Promise.resolve()
    return renameConversation({ ...conversationTarget, title }).catch((err: unknown) => {
      toast({ title: conversationErrorMessage(err, 'Could not rename'), tone: 'error' })
      throw err
    })
  }
  const handleArchive = () => {
    if (!conversationTarget) return
    const target = conversationTarget
    // Refused with a reason when a run is live or a queued entry is undelivered; the reason is
    // why this is not fire-and-forget.
    archiveConversation(target).then(
      () =>
        toast({
          title: 'Thread archived',
          action: {
            label: 'Undo',
            onClick: () =>
              void unarchiveConversation(target).catch((err: unknown) =>
                toast({ title: conversationErrorMessage(err, 'Could not unarchive'), tone: 'error' }),
              ),
          },
        }),
      (err: unknown) =>
        toast({ title: conversationErrorMessage(err, 'Could not archive'), tone: 'error' }),
    )
  }

  // Follow the entries the timeline actually renders. This used to depend on `lines` — the
  // legacy raw output log from `useAgentOutput`, which is not what this view shows — so new
  // conversation content grew the DOM without ever scrolling, and unrelated log lines scrolled
  // for content nobody was looking at (2026-08-06-agent-permissions-tool-schemas-and-base-knowledge).
  /* Room below the newest turn so it can sit at the top of the viewport — and no more than that.
   * Sized from the newest turn's own height, so it shrinks as the response streams in and reaches
   * 0 exactly when the turn fills the viewport, at which point following becomes ordinary
   * bottom-following. A fixed spacer (say 60vh) would instead leave a permanent void under short
   * conversations and have to be torn out later, which is visible as a jump. */
  const measureTail = useCallback(() => {
    const el = containerRef.current
    if (!el) return
    const turns = el.querySelectorAll<HTMLElement>('[data-turn-boundary]')
    const newest = turns[turns.length - 1]
    // An unmeasured turn must not drive layout. `offsetHeight === 0` means it has not been laid
    // out yet (or is display:none), and treating that as "zero height" would reserve a spacer the
    // size of the whole viewport and pin a turn nobody can see. Falling back to plain
    // bottom-following is the safe reading in every such case.
    if (!newest || newest.offsetHeight === 0) {
      setTailSpacer(0)
      return
    }
    // The tray's inset is reserved by its own spacer below this one, so the room that pins the
    // newest turn to the top is what is left of the viewport *above* the tray.
    const next = Math.max(
      0,
      el.clientHeight - trayInsetRef.current - tailHeight(newest) - TAIL_BOTTOM_GAP_PX,
    )
    // Only commit a real change: this runs on every entry, and writing an equal value would
    // re-render forever.
    setTailSpacer((prev) => (Math.abs(prev - next) > 1 ? next : prev))
  }, [])

  /* Re-measured whenever the newest turn's height changes, not only when an entry arrives.
   *
   * The spacer is sized so that pinning the newest turn's top leaves the turn and the spacer
   * exactly filling the viewport — which is what makes "pinned to the top of the turn" and "at
   * the bottom of the scroller" the same position, and `handleScroll` therefore keeps following.
   * Folding or unfolding a `Work · N steps` disclosure changes that turn's height without adding
   * an entry, so the old dependency list never re-measured: the spacer stayed sized for the other
   * height, the viewport was no longer at the bottom, following switched itself off, and the
   * viewport fought whoever tried to scroll back down (operator, 2026-08-21: "the bouncing scroll
   * is back — happens when the work pack is expanded").
   *
   * Observing the turn is what makes the measurement honest for *any* height change — a fold, an
   * image, a late-laid-out code block — rather than only the ones we thought to enumerate. The
   * observer cannot feed itself: it writes the spacer's height, and the spacer is not inside the
   * turn being observed. */
  useLayoutEffect(() => {
    measureTail()
    const el = containerRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const turns = el.querySelectorAll<HTMLElement>('[data-turn-boundary]')
    const newest = turns[turns.length - 1]
    if (!newest) return
    const observer = new ResizeObserver(() => {
      measureTail()
      // Force a parent layout pass even when the calculated spacer happens to be unchanged. The
      // disclosure still changed the scroll height and needs its bottom anchor restored.
      if (preserveFollowingResizeRef.current) {
        setDisclosureResizeSignal((signal) => signal + 1)
      }
    })
    observer.observe(newest)
    // And the column holding it: the working indicator or a queued entry appearing below the
    // newest turn changes the tail without resizing the turn (F348).
    if (newest.parentElement) observer.observe(newest.parentElement)
    return () => observer.disconnect()
  }, [timelineEntries.length, isRunning, trayInset, measureTail])

  /* The tray's placement and height, measured whenever either can change — a question arriving, a
   * batch stepping, the operator folding it, the window resizing. Mounted only while something is
   * in it, so an idle conversation runs no observer for it.
   *
   * The room must not depend on the placement it decides, or the tray flips between the two or
   * gets stuck in one. Reading the conversation body's height does depend on it — inline, the tray
   * has taken its own height out of the body, and once the body bottoms out at its padding the
   * shortfall is invisible. So the room is built from sizes that do not move with the tray: the
   * panel's height, less the header, less the composer area's own height with the inline tray
   * (and its gap) taken back out. */
  useLayoutEffect(() => {
    const tray = trayRef.current
    const panel = panelRef.current
    const header = headerRef.current
    const composerArea = composerAreaRef.current
    if (!tray || !panel || !header || !composerArea) {
      setTrayInset(0)
      return
    }
    const measure = () => {
      // Not laid out (display:none, or no layout engine at all): nothing to decide from, so the
      // placement stays as it is rather than reading "no room" off an element that has no size.
      if (panel.getClientRects().length === 0) return
      const column = tray.offsetHeight
      const inline = trayPlacementRef.current === 'inline'
      const composerOwn = composerArea.offsetHeight - (inline ? column + INLINE_GAP_PX : 0)
      const room = panel.clientHeight - header.offsetHeight - composerOwn
      const placement = room >= FLOAT_MIN_ROOM_PX ? 'float' : 'inline'
      if (placement !== trayPlacementRef.current) {
        // Re-measured from the new position, which re-runs this effect.
        setTrayPlacement(placement)
        return
      }
      if (placement === 'inline') {
        const cap = Math.min(INLINE_MAX_PX, Math.max(INLINE_MIN_PX, Math.floor(room - INLINE_GAP_PX)))
        setInlineCap((prev) => (prev === cap ? prev : cap))
      }
      const next = placement === 'float' ? column + TRAY_BOTTOM_GAP_PX : 0
      setTrayInset((prev) => (Math.abs(prev - next) > 1 ? next : prev))
    }
    measure()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(measure)
    for (const el of [tray, panel, header, composerArea]) observer.observe(el)
    return () => observer.disconnect()
  }, [hasInterjection, trayPlacement])

  // `isRunning` is a dependency because the working indicator renders at the foot of the timeline
  // and appears on that transition, not on a new entry. Following only `timelineEntries.length`
  // meant sending a message grew the view by the indicator's height without scrolling to it, so
  // the thing telling the operator the agent had started was below the fold at exactly the moment
  // they were looking for it (operator, 2026-08-18: "when I send a message it doesn't scroll down
  // to the working"). It matters on the way out too: the indicator is replaced by a shorter
  // "Worked for Xs" line, and the view should settle on the newest content either way — except
  // that a long answer resting at its turn's top stays there (see `scrollToNewest`).
  useLayoutEffect(() => {
    const preservingDisclosure = preserveFollowingResizeRef.current
    if (!autoscroll && !preservingDisclosure && restScrollTopRef.current !== null) {
      // Still where a long answer was left resting, and a newer turn has begun: the operator sent
      // again, so its message rises to the top like any other. Scrolling away from the rest
      // position clears the ref, and a turn sent from further up does not move the view.
      const turns = containerRef.current?.querySelectorAll('[data-turn-boundary]')
      if (turns && turns.length > 0 && turns.length !== restedTurnRef.current) {
        restScrollTopRef.current = null
        setAutoscroll(true)
      }
    }
    if (preservingDisclosure) scrollToNewest()
    // Resting waits for landing: opening a conversation still lands at its very end.
    else if (autoscroll)
      scrollToNewest({ rest: landedOnRef.current === `${agent.name}:${currentConversationId ?? ''}` })
    if (preservingDisclosure) preserveFollowingResizeRef.current = false
  }, [
    timelineEntries.length,
    isRunning,
    autoscroll,
    tailSpacer,
    trayInset,
    disclosureResizeSignal,
    scrollToNewest,
    agent.name,
    currentConversationId,
  ])

  // Always the current `scrollToNewest`, reachable without making its identity a dependency.
  // That identity changes with `tailSpacer`, which changes on every measurement of a streaming
  // response — see the landing effect below for why depending on it was the bug.
  const scrollToNewestRef = useRef(scrollToNewest)
  useLayoutEffect(() => {
    scrollToNewestRef.current = scrollToNewest
  }, [scrollToNewest])

  // Switching conversation resumes following, wherever the previous one was left.
  useLayoutEffect(() => {
    setAutoscroll(true)
    landedOnRef.current = null
    restedTurnRef.current = null
    restScrollTopRef.current = null
  }, [agent.name, currentConversationId])

  /* Opening or switching a conversation lands on its newest entry. Nothing did this before, so a
   * conversation with history opened at its oldest message. A layout effect runs after the entries
   * are in the DOM but before paint, so the jump is never visible as a scroll.
   *
   * Landing happens ONCE per conversation, tracked by identity rather than by dependency. This
   * used to list `scrollToNewest` as a dependency, whose identity changes whenever `tailSpacer`
   * does — which is on every measurement of a streaming response. So an effect meant to run on
   * arriving at a conversation re-ran throughout every turn, yanking the viewport back to the
   * newest entry and forcing `autoscroll` back on underneath the operator while they were reading
   * something further up. Against `handleScroll` turning it off again, that reads as the viewport
   * fighting back: operator, 2026-08-20, "when I scroll all the way down it suddenly jumps up a
   * little bit — feels like a bouncing pattern".
   *
   * The entry count is still a dependency, because a conversation's entries usually arrive a
   * render after its identity changes and there is nothing to land on until they do — but the
   * identity guard is what stops it landing again on entry number two.
   */
  useLayoutEffect(() => {
    const identity = `${agent.name}:${currentConversationId ?? ''}`
    if (landedOnRef.current === identity || timelineEntries.length === 0) return
    landedOnRef.current = identity
    scrollToNewestRef.current()
  }, [agent.name, currentConversationId, timelineEntries.length])

  const [foldAllSignal, setFoldAllSignal] = useState(0)

  // Fixed evaluation order so a cleared condition never reshuffles the ones
  // that remain (design.md: "Conditions are reported in a banner stack").
  /**
   * A checkpoint the Hub made on its own, waiting to be acted on.
   *
   * Under `offered` the threshold produces a real, probed checkpoint and broadcasts
   * `checkpoint_ready` — and until now nothing listened, so the offer existed only in the
   * database. Confirmed on a live agent: two checkpoints written, both ready, both probes
   * passed, and the operator reported that checkpointing "did not work". A signal nothing
   * surfaces is the exact defect this capability was built to remove.
   *
   * Only `ready` counts. `unwritten` has nothing to read and `failed` disagreed with the
   * database, and neither is something to offer a successor. A checkpoint already cut over is
   * spent: the Hub keeps it `ready` and records the successor, and pressing it again earns a 409
   * (F542).
   */
  const { data: checkpoints = [] } = useCheckpoints(currentConversationId ?? null)
  // Where this conversation came from and went. Its own checkpoints cannot say: a conversation
  // carried over holds none yet, which is why it used to read as "no checkpoint was taken".
  const { data: conversationLineage, error: lineageError } = useProjectCheckpoints(
    { conversationId: currentConversationId ?? undefined },
    { enabled: Boolean(currentConversationId) },
  )
  // Carried over by a cut-over, or started by the operator from a checkpoint (FR-7): one banner.
  const startedFrom =
    conversationLineage?.lineage?.started_from ?? conversationLineage?.lineage?.started_from_checkpoint ?? null
  const carriedInto = conversationLineage?.lineage?.carried_into ?? null
  /* A checkpoint of this thread opens in its own side panel; one of another thread (the one this
   * thread started from) opens that thread with its panel on it, through the address (FR-10). */
  const openCheckpoint = (checkpointId: string) => {
    if (onOpenCheckpointsPanel && checkpoints.some((checkpoint) => checkpoint.id === checkpointId)) {
      onOpenCheckpointsPanel(checkpointId)
    } else if (projectId) {
      goTo(checkpointsDestination(projectId, { checkpoint: checkpointId }))
    }
  }
  const offeredCheckpoint = checkpoints.find(
    (checkpoint) =>
      checkpoint.status === 'ready'
      && checkpoint.trigger === 'context_pressure'
      && !checkpoint.cut_over_to_conversation_id,
  )

  /**
   * The newest automatic checkpoint, when it did not produce something to hand over (F540).
   *
   * The Hub recorded these failures and broadcast `checkpoint_ready`, but only `ready` was ever
   * rendered, so the operator could not tell an attempt had been made. Only the newest checkpoint
   * counts: once a later one exists (a retry, or an operator-made one) the failure is history.
   * The list is newest first, as the route returns it.
   */
  const latestCheckpoint = checkpoints[0]
  const failedAutomaticCheckpoint =
    latestCheckpoint
    && latestCheckpoint.trigger === 'context_pressure'
    && (latestCheckpoint.status === 'unwritten' || latestCheckpoint.status === 'failed')
      ? latestCheckpoint
      : null
  const failedCheckpointReason = failedAutomaticCheckpoint
    ? failedAutomaticCheckpoint.generation_error
      ?? (failedAutomaticCheckpoint.probe_findings?.length
        ? `it did not pass its checks (${failedAutomaticCheckpoint.probe_findings
            .map((finding) => finding.dimension)
            .join(', ')})`
        : failedAutomaticCheckpoint.status === 'failed'
          ? 'it did not pass its checks'
          : 'no reason was recorded')
    : null

  const handleCutOver = async () => {
    if (!projectId || !offeredCheckpoint || isSending) return
    setIsSending(true)
    try {
      const result = await cutOver(projectId, offeredCheckpoint.id)
      moveTo(result.successor_conversation_id)
      setSessionNotice('Continuing in a new thread')
    } catch (err) {
      console.error('Failed to cut over:', err)
      setSessionNotice(
        err instanceof ApiError && err.status === 409
          ? readableRefusal(
              err,
              'Cannot cut over yet — finish or stop the run, and let queued messages deliver',
            )
          : 'Could not cut over',
      )
    } finally {
      setIsSending(false)
    }
  }

  /**
   * The threshold has been reached and nothing has been spent yet.
   *
   * Under `offered` the Hub no longer generates on its own: generating billed a model call
   * whether or not the operator wanted one, and at a low threshold billed it again every turn.
   * The warning hands the decision over instead, and dismissing it is final for this
   * conversation — re-asking someone who said "not yet" is the same as not letting them say it.
   */
  const checkpointWarning = conversations.find(
    (item) => item.id === currentConversationId,
  )?.checkpoint_warning

  const checkpointDue = !warningDismissed && checkpointWarning === 'due'

  /**
   * The dismissal has run out of room.
   *
   * Deliberately not guarded by `warningDismissed`. That flag exists to hide the *first* warning
   * between the click and the refetch that confirms it — and this state is only reachable because
   * that click happened, so the flag is true by definition every time this matters. Reading it
   * here would hide the one warning that cannot be hidden.
   */
  const checkpointFinal = checkpointWarning === 'final'

  const handleDismissWarning = async () => {
    if (!projectId || !currentConversationId) return
    try {
      // Hidden here and persisted there. The local flag makes the banner go away on the click
      // rather than on the next refetch; the stored state is what keeps it away afterwards.
      setWarningDismissed(true)
      await dismissCheckpointWarning(projectId, currentConversationId)
    } catch (err) {
      console.error('Failed to dismiss the checkpoint warning:', err)
    }
  }

  /**
   * The task every turn in this thread is bound to, and checked against at its end.
   *
   * Shown because the binding is otherwise invisible: it decides whether work is checked, it now
   * survives across turns, and an operator who cannot see it cannot tell why a thread keeps
   * attributing turns to something they have moved on from. Releasing is the one thing nothing
   * infers on their behalf.
   */
  // Hidden here and dropped there, the same shape as the checkpoint dismissal: the banner goes on
  // the click, and the refetch is what keeps it gone.
  const boundTaskId = releasedBinding
    ? null
    : conversations.find((item) => item.id === currentConversationId)?.task_id

  const bannerCandidates: Array<ConversationBanner | null> = [
    boundTaskId
      ? {
          id: 'conversation-task-binding',
          // Neither an offer nor a problem: it is a statement of what this thread is for.
          tone: 'info' as const,
          message: `Every turn here counts towards task ${boundTaskId}, and is checked when it ends.`,
          secondaryAction: {
            label: 'Work on something else',
            onClick: () => {
              if (!projectId || !currentConversationId) return
              setReleasedBinding(true)
              void releaseConversationTask(projectId, agent.name, currentConversationId).catch(
                (err) => {
                  // Put it back. A binding that looks released but is not would leave the operator
                  // believing this thread no longer counts towards the task while it still does.
                  setReleasedBinding(false)
                  console.error('Failed to release the conversation binding:', err)
                },
              )
            },
          },
        }
      : null,
    checkpointDue
      ? {
          id: 'checkpoint-due',
          tone: 'offer' as const,
          message:
            'This thread has reached its checkpoint threshold. Nothing has been written '
            + 'yet — checkpoint now, or dismiss this and keep working.',
          // Called through a closure: `handleCheckpoint` is declared below, and referencing it
          // directly here would read it before its binding is initialised.
          action: {
            label: 'Checkpoint now',
            onClick: () => void handleCheckpoint(),
            pending: isSending,
          },
          secondaryAction: { label: 'Dismiss', onClick: () => void handleDismissWarning() },
        }
      : null,
    checkpointFinal
      ? {
          id: 'checkpoint-final',
          // A problem, not an offer: what happens next if nothing is done is the loss itself.
          tone: 'problem' as const,
          message:
            'This thread is nearly out of context. If nothing is written now it will be '
            + 'compacted by the CLI, and what survives will be a summary nobody wrote.',
          action: {
            label: 'Checkpoint now',
            onClick: () => void handleCheckpoint(),
            pending: isSending,
          },
          // No secondary action, deliberately. Dismissal was already spent to get here.
        }
      : null,
    failedAutomaticCheckpoint
      ? {
          id: 'checkpoint-failed',
          tone: 'problem' as const,
          message:
            `The automatic checkpoint for this thread failed: ${failedCheckpointReason}. `
            + 'Nothing was handed over — try again, or keep working.',
          action: {
            label: 'Retry checkpoint',
            onClick: () => void handleCheckpoint(),
            pending: isSending,
          },
          secondaryAction: { label: 'View checkpoint', onClick: () => openCheckpoint(failedAutomaticCheckpoint.id) },
        }
      : null,
    offeredCheckpoint
      ? {
          id: 'checkpoint-offered',
          tone: 'offer' as const,
          message:
            'A checkpoint is ready for this thread. Cutting over continues in a new one '
            + 'and archives this.',
          action: { label: 'Cut over', onClick: handleCutOver, pending: isSending },
          secondaryAction: { label: 'View checkpoint', onClick: () => openCheckpoint(offeredCheckpoint.id) },
        }
      : null,
    startedFrom
      ? {
          id: 'checkpoint-started-from',
          tone: 'info' as const,
          message: `This thread started from the checkpoint “${startedFrom.title?.trim() || 'an earlier checkpoint'}”.`,
          secondaryAction: { label: 'View checkpoint', onClick: () => openCheckpoint(startedFrom.checkpoint_id) },
        }
      : null,
    carriedInto
      ? {
          id: 'checkpoint-carried-into',
          tone: 'info' as const,
          message: 'This thread was carried over into a new one.',
          secondaryAction: { label: 'View checkpoint', onClick: () => openCheckpoint(carriedInto.checkpoint_id) },
        }
      : null,
    lineageError
      ? { id: 'checkpoint-lineage-unread', message: 'Couldn’t read where this thread came from or went. Checkpoints may be missing here.' }
      : null,
    submissionError ? { id: 'run-failure', message: submissionError } : null,
    sseConnectionState === 'reconnecting'
      ? { id: 'stream-loss', message: 'Live updates are disconnected — reconnecting…' }
      : null,
    // F653: no banner for hop-held entries. The timeline's own note above them says why they
    // wait and what releases them, and each carries Continue and Discard; a red band here was a
    // third explanation, styled as a failure.
  ]
  const banners: ConversationBanner[] = bannerCandidates.filter(
    (banner): banner is ConversationBanner => banner !== null,
  )

  const handleWithdraw = (entryId: string) => {
    if (!projectId) return
    void withdrawQueueEntry(projectId, entryId)
  }

  const postTrigger = async (
    triggerMessage: string,
    conversationId?: string,
    agentName: string = agent.name,
    overrides?: Record<string, string>,
    specDocument?: string,
  ): Promise<TriggerResult> => {
    const response = await fetch(`/api/v1/projects/${projectId}/agent/trigger`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${apiKey}`,
      },
      body: JSON.stringify({
        agent: agentName,
        message: triggerMessage,
        conversation_id: conversationId,
        overrides,
        // Where the operator is looking, not what they said. The Hub renders it into the turn
        // context and never into the stored message. Omitted entirely when there is nothing
        // open, so the Hub is told "no document" rather than an empty string to interpret.
        spec_document: specDocument ?? specDocumentPath ?? undefined,
      }),
    })
    if (!response.ok) {
      // Carry the body, not just the number (F108). The Hub now refuses a request it will never
      // honour — a review of a task somebody else took, a name that is on no roster — and the
      // refusal's own sentence is the only place the remedy is written. Thrown as `ApiError` so
      // `readableApiError` can find `detail` in it, the same way every hook-based call site
      // already does.
      throw new ApiError(response.status, await response.text())
    }
    return (await response.json()) as TriggerResult
  }

  // A 200 response does not mean the agent actually ran — the Hub can accept the input and
  // still leave it queued (no worktree yet, still running, etc). `status` tells the two
  // apart; without checking it here, a queued trigger looked identical to a running one and
  // the operator got no feedback at all (the "sent a message and nothing happened" report).
  const queuedNotice = (result: TriggerResult, fallback: string): string | null =>
    result.status === 'queued' ? (result.waiting_reason ?? fallback) : null

  const handleStop = async () => {
    if (!apiKey || !projectId || !isRunning || isStopping) return
    setIsStopping(true)
    try {
      // FR-10: stop this conversation's own run, not whichever of the agent's runs is newest.
      const target = ownRun ? `?run_id=${encodeURIComponent(ownRun.run_id)}` : ''
      const response = await fetch(`/api/v1/projects/${projectId}/agent/${agent.name}/stop${target}`, {
        method: 'POST',
        headers: { 'Authorization': `Bearer ${apiKey}` },
      })
      if (!response.ok) {
        throw new Error(`Stop failed with status ${response.status}`)
      }
      // Left true: the status chip flips away from "running" once the process actually
      // exits (via the run_stopped SSE event's agents-query invalidation), and the effect
      // above clears isStopping at that point. Clearing it here instead would let the
      // button be clicked again mid-shutdown.
    } catch (err) {
      console.error('Failed to stop run:', err)
      setIsStopping(false)
    }
  }

  const handleDeliverNow = async () => {
    // This used to post an operator message and rely on it dragging the held entries along:
    // "any operator-origin entry is depth 0, so it unblocks a hop-budget-suspended chain and
    // drains it in the same turn". That was the leak (F5) — the scheduler now filters the batch
    // by depth, so an operator message releases nothing and this button would have silently
    // stopped working while still claiming to deliver.
    //
    // Release each held entry explicitly instead. The endpoint schedules the agent itself, so
    // there is no message to invent and nothing said on the operator's behalf.
    if (!apiKey || !projectId || isSending) return
    const heldIds = timelineEntries.filter((entry) => entry.hop_budget_exceeded).map((e) => e.id)
    if (heldIds.length === 0) return
    setIsSending(true)
    try {
      for (const entryId of heldIds) await releaseQueueEntry(projectId, entryId)
    } catch (err) {
      console.error('Failed to continue the held chain:', err)
    } finally {
      setIsSending(false)
    }
  }

  const handleRelease = (entryId: string) => {
    if (!projectId) return
    void releaseQueueEntry(projectId, entryId)
  }

  /** Start the queued work without inventing a message to carry it.
   *
   * Shown when a conversation has undelivered queued entries and no run — which is exactly the
   * state a successor is in the moment it is handed its checkpoint. */
  const handleContinue = async () => {
    if (!apiKey || !projectId || !currentConversationId || agentIsRunning || isSending) return
    setIsSending(true)
    try {
      const result = await continueConversation(projectId, currentConversationId)
      if (result.started) {
        setSessionNotice('Continuing…')
      } else if (result.started_conversation_id) {
        // A turn began, in another conversation of this agent (F131). The server has already
        // distinguished waiting-behind-other-input from nothing-was-queued; render its reason
        // rather than composing a second sentence here, which is how the two drift apart. All
        // this adds is which conversation ran — by its label, never by its identifier.
        const started = conversationsRef.current.find(
          (item) => item.id === result.started_conversation_id,
        )
        setSessionNotice(
          `Not started — ${result.waiting_reason ?? 'unknown'}. ` +
            `${started ? conversationLabel(started) : 'Another thread'} started instead.`,
        )
      } else {
        setSessionNotice(`Not started — ${result.waiting_reason ?? 'unknown'}`)
      }
    } catch (err) {
      console.error('Failed to continue:', err)
      setSessionNotice('Could not start the queued work')
    } finally {
      setIsSending(false)
    }
  }

  /** Take a checkpoint and continue in a successor.
   *
   * Two Hub calls, no agent turn. Generation reads the conversation's record, so this works
   * whether or not the agent is cooperative, idle, or has anything left to say — which is the
   * whole point of moving it Hub-side. The successor is handed the checkpoint as a queued
   * entry, so the operator's next message needs no prefix and carries no instructions.
   */
  const handleCheckpoint = async () => {
    if (!apiKey || !projectId || !currentConversationId || agentIsRunning || isSending) return
    setIsSending(true)
    setHandoffState('preparing')
    setSessionNotice('Writing checkpoint…')
    try {
      const result = await writeCheckpoint(projectId, currentConversationId, agent.name)
      if (!result) {
        setHandoffState('idle')
        const operation = useCheckpointOperationStore.getState().operations[
          checkpointOperationKey(projectId, currentConversationId)
        ]
        setSessionNotice(operation?.message ?? 'Checkpoint request failed')
        return
      }
      setHandoffState('idle')
      moveTo(result.successor_conversation_id)
      setSessionNotice('Checkpoint written — continuing in a new thread')
    } catch (err) {
      console.error('Failed to checkpoint:', err)
      setHandoffState('idle')
      setSessionNotice(
        err instanceof ApiError && err.status === 409
          ? 'Cannot checkpoint yet — finish or stop the run, and let queued messages deliver'
          : 'Failed to write checkpoint',
      )
    } finally {
      setIsSending(false)
    }
  }

  /** Answer the waiting question, from whichever the operator supplied.
   *
   * Typed text wins over a selection: someone who bothered to write meant it, and the options
   * were only ever an offer. */
  const answerPendingQuestion = async (
    typedMessage: string,
    // Passed explicitly by the single-choice path, which answers in the same click that makes
    // the selection: `setQuestionSelection` has not applied yet at that point, so reading the
    // state here would see the previous (empty) value and send nothing at all.
    chosenLabels?: string[],
  ): Promise<void> => {
    if (!pendingQuestion) return
    const typed = typedMessage.trim()
    const labels = typed ? [] : (chosenLabels ?? questionSelection)
    if (!typed && labels.length === 0) return
    await answerQuestion.mutateAsync({
      id: pendingQuestion.id,
      answer: typed || labels.join(', '),
      labels,
    })
    setQuestionSelection([])
  }

  /** Close a question without answering it, and drop any selection made against it. */
  const handleDeclineQuestion = (questionId: string) => {
    setQuestionSelection([])
    declineQuestion.mutate({ id: questionId })
  }

  const handleQuestionToggle = (label: string) => {
    if (!pendingQuestion) return
    if (pendingQuestion.multi_select !== true) {
      // Single choice answers outright. The selection is set first so the row paints as chosen
      // in the same frame as the click, rather than after the round-trip.
      setQuestionSelection([label])
      void answerPendingQuestion('', [label])
        .then(() => undefined)
        .catch(() => setQuestionSelection([]))
      return
    }
    setQuestionSelection((current) =>
      current.includes(label) ? current.filter((l) => l !== label) : [...current, label],
    )
  }

  const handleComposerSubmit = async (typedMessage: string): Promise<void> => {
    // A waiting question owns the composer until it is answered — otherwise the operator's
    // reply becomes a new message and the agent keeps waiting for one that never comes. One nobody
    // waits on has no such claim (F804): its options still answer it, but typed text is a message,
    // not an answer the agent will never receive.
    if (pendingQuestion && (pendingQuestion.asker_waiting !== false || !typedMessage.trim())) {
      await answerPendingQuestion(typedMessage)
      return
    }
    if (!apiKey || !projectId) throw new Error('Not configured')
    setIsSending(true)
    setSubmissionError(null)
    // A message always goes to the agent whose conversation this is. The composer used to
    // offer a target-agent picker that could redirect a submission elsewhere, leaving no trace
    // in the conversation the operator was looking at (operator: "Let's remove the ability and
    // the buttons that enable the user from one screen to send message to another agent. Is
    // counter intuitive.").
    // No prefix. A successor created by a cutover already has its checkpoint waiting in its
    // queue, so the operator's message is only their message — where it used to be prepended
    // with instructions to go and find two files that were never written.
    const outgoingMessage = typedMessage
    if (startsFresh) setSessionNotice('Starting new thread…')
    // fix-D15 (F652): an armed Explore creates its document now, before the turn, so the first
    // message reaches the agent with the document attached. A failed create still sends: losing
    // the operator's message is the worse loss.
    let explorationPath: string | undefined
    if (createExploration) {
      explorationPath = await createExploration(outgoingMessage).catch(() => undefined)
    }
    let accepted = false
    try {
      const result = await postTrigger(
        outgoingMessage,
        currentConversationId,
        agent.name,
        emptyToUndefined(overridesForRunner(pendingOverrides, targetRunnerRow)),
        explorationPath,
      )
      accepted = true
      // A chat on a model outside the pool may have made the project a runner for it (FR-10 of
      // `a-profile-s-pool-and-a-new-chat-can-use-any-model-of-any-provider`); the picker names
      // the chat's stored choice by that runner.
      if (pendingOverrides.provider) void refetchRunners()
      if (explorationPath) onExplorationStarted?.(explorationPath)
      if (result.conversation_id !== currentConversationId) moveTo(result.conversation_id)
      if (startsFresh) {
        // The fresh conversation exists now, so the panel stops overriding the destination —
        // the reset effect will not do it, having recognised its own move.
        setStartingFresh(false)
        setHandoffState('idle')
      }
      const notice = queuedNotice(result, `${agent.name} is not available to receive it right now`)
      if (notice) {
        setSessionNotice(`Queued — ${notice}`)
      }
    } catch (err) {
      // A turn that never started leaves no document behind (F330, F652). Best effort: the
      // refusal is what the operator needs to read.
      if (explorationPath && !accepted) {
        void deleteJson(`/api/v1/projects/${projectId}/project/documents/${explorationPath}`).catch(
          () => undefined,
        )
      }
      console.error('Failed to send message:', err)
      // The server's own sentence where there is one. "Failed to send message" is accurate and
      // useless; the refusal says which task, who holds it, and what to do instead — and before
      // F108 the operator at least read that much, wrongly labelled as a wait. Ending up worse
      // informed than the bug is not a fix.
      const stated = readableRefusal(err, 'Failed to send message')
      setSubmissionError(stated)
      setSessionNotice(stated)
      throw err
    } finally {
      setIsSending(false)
    }
  }

  // Rendered in exactly one of two places — floating over the conversation, or inline in the
  // composer's column — as `trayPlacement` decides.
  const interjections = (
    <PermissionRequestCard
      requests={permissionRequests}
      agent={agent.name}
      conversationId={startingFresh ? null : (conversationId ?? null)}
    />
  )

  const checkpointReason = handoffReason(
    handoffUnavailable,
    currentConversationId,
    interactionLocked,
    handoffState,
  )

  return (
    <div
      ref={panelRef}
      className="flex flex-col h-full overflow-hidden"
      style={{ background: 'var(--bg)' }}
      data-testid="conversation-panel"
    >
      <ConversationBar
        usageWindows={usageWindows}
        now={usageNow}
        barRef={headerRef}
        agent={agent}
        conversation={currentConversation ?? null}
        title={currentConversation ? conversationLabel(currentConversation) : 'New thread'}
        onRename={conversationTarget ? handleRename : undefined}
        isRunning={isRunning}
        busyElsewhere={busyElsewhereNote}
        elapsedSeconds={elapsedSeconds}
        isStopping={isStopping}
        onStop={handleStop}
        checkpointLabel={handoffLabel(handoffState)}
        checkpointDisabledReason={checkpointReason}
        onCheckpoint={handleCheckpoint}
        // The conversation's own running total — distinct from the per-turn figure beside each
        // "Worked for Xs" line, and from the project-wide total in the Budgets panel. Waits for at
        // least one measured turn so a brand-new conversation shows nothing rather than "0 tokens".
        totalTokens={
          conversationUsage && conversationUsage.measured_turns > 0
            ? conversationUsage.total_tokens ?? null
            : null
        }
        creditsLabel={formatAiCredits(conversationUsage?.ai_nano_aiu)}
        checkpointCount={checkpoints.length}
        diagnosticsHidden={diagnosticsHidden}
        onToggleDiagnostics={() => setDiagnosticsHidden(!diagnosticsHidden)}
        onFoldAll={() => setFoldAllSignal((n) => n + 1)}
        onOpenCheckpoints={
          currentConversationId && projectId
            ? () =>
                onOpenCheckpointsPanel
                  ? onOpenCheckpointsPanel(null)
                  : goTo(checkpointsDestination(projectId, { conversation: currentConversationId }))
            : undefined
        }
        onOpenConversationTrace={
          onOpenTracePanel && currentConversationId && latestRunId ? () => onOpenTracePanel({ scope: 'thread' }) : undefined
        }
        onOpenTrace={
          onOpenTracePanel && latestRunId ? () => onOpenTracePanel({ scope: 'run', runId: latestRunId }) : undefined
        }
        onOpenAgentSettings={onOpenAgentSettings}
        onTogglePanel={onTogglePanel}
        panelOpen={panelOpen}
        onBackToProject={onBackToProject}
        onArchive={conversationTarget ? handleArchive : undefined}
      />

      {/* Output body. The return-to-newest control used to float over its lower edge — which put
          an interactive element on top of whatever entry happened to be scrolled under it, and
          landed on the run's completion line often enough to be reported. It is a row of its own
          now: it costs ~28px only while following is suspended, and overlaps nothing. */}
      <div className="flex min-h-0 flex-1 flex-col">
      <div className="relative flex min-h-0 flex-1 flex-col">
      <div
        ref={containerRef}
        onScroll={handleScroll}
        onClickCapture={handleTimelineClickCapture}
        data-testid="conversation-output"
        // Inline, the question is using the conversation's room, and 44px of padding around no
        // visible content would only push the composer further down.
        className={`flex-1 overflow-y-auto ${hasInterjection && trayPlacement === 'inline' ? '' : 'py-[22px]'}`}
        style={{ background: 'var(--bg)' }}
      >
        {isLoading || chat.isLoading ? (
          <p className="font-mono text-xs italic px-5" style={{ color: 'var(--text-3)', fontFamily: "'JetBrains Mono', monospace" }}>Loading output…</p>
        ) : (
          <AgentTimeline
            agent={agent}
            entries={timelineEntries}
            roster={roster}
            runs={runFacts}
            queueStatus={queueStatus}
            isRunning={isRunning}
            onDeliverNow={handleDeliverNow}
            onWithdraw={handleWithdraw}
            onRelease={handleRelease}
            foldAllSignal={foldAllSignal}
            recentTurns={accounting?.recent_turns}
            turnNotes={[...specOfferNotes, ...proposalNotes]}
          />
        )}
        <div aria-hidden="true" data-testid="conversation-tail-spacer" style={{ height: tailSpacer }} />
        <div aria-hidden="true" data-testid="conversation-tray-inset" style={{ height: trayInset }} />
        <div ref={bottomRef} />
      </div>

        {/* Above the composer, not in the timeline: the agent is blocked right now and the
            operator is answering under its timeout, so this must be where they already are
            rather than somewhere they have to scroll to. It floats over the conversation's foot
            instead of taking the composer column's height (F345): capped, scrolling inside
            itself, foldable, and with its height reserved below the newest entry so the end of
            the conversation still scrolls into view above it. */}
        {hasInterjection && trayPlacement === 'float' && (
          <div className="conversation-interject-tray" data-testid="conversation-interject-tray">
            <div ref={trayRef} className="conversation-interject-tray-column">
              {interjections}
            </div>
          </div>
        )}
      </div>

        {/* Not a pause/resume toggle — the spec removed that, because scroll position already
            expresses whether to follow. This states a different intent ("take me back"), and so
            appears only while following is suspended. */}
        {!autoscroll && (
          <div className="flex shrink-0 justify-center pb-2">
            <button
              onClick={() => {
                scrollToNewest()
                setAutoscroll(true)
              }}
              aria-label="Jump to newest"
              title="Jump to newest"
              className="flex items-center gap-1.5 rounded-full px-3 py-1.5 text-[11.5px] font-medium"
              style={{
                background: 'var(--surface-3)',
                border: '1px solid var(--border-hi)',
                color: 'var(--text)',
                boxShadow: '0 2px 10px rgba(0,0,0,0.28)',
              }}
            >
              <Icon name="expand_more" size={13} />
              Jump to newest
            </button>
          </div>
        )}
      </div>

      <ConversationComposerDock
        areaRef={composerAreaRef}
        questions={pendingQuestion ? openQuestions : []}
        conversationId={startingFresh ? null : (conversationId ?? null)}
        selected={questionSelection}
        onToggleOption={handleQuestionToggle}
        onDecline={handleDeclineQuestion}
        isResponding={answerQuestion.isPending}
        isDeclining={declineQuestion.isPending}
        composer={{
          key: `${agent.name}::${currentConversationId ?? NEW_CONVERSATION_ID}`,
          agent: agent.name,
          projectId: projectId ?? '',
          conversationId: currentConversationId ?? null,
          isRunning,
          placeholder: busyElsewhere
            ? `${agent.name} is busy in another thread — a message here will queue`
            : undefined,
          onSubmit: handleComposerSubmit,
          // A folded agent's history is read-only: the turn is refused naming the profile.
          disabledReason: foldedComposerReason(agent),
          workspacePaths,
          specDocuments: specDocumentList?.documents,
          specDocumentsStatus: specDocumentList ? undefined : specDocumentsFailed ? 'error' : 'loading',
          runner: targetRunnerRow?.cli ?? null,
          runnerTransport: targetRunnerRow?.transport ?? null,
          profileContextWindow: targetAgentRow?.config?.copilot_context_window ?? 'long_context',
          effectiveModel: targetRunnerRow?.model ?? null,
          modelIsRunners: runnerSetsModel(targetRunnerRow),
          // At rest the Permissions pill has to show what the run will actually do. The Hub
          // applies the agent's default when the conversation states none, so without this the
          // pill would sit at the catalog default while the run went elsewhere.
          effectiveControls: agentDefaultControls,
          pendingOverrides,
          onPendingOverridesChange: setPendingOverrides,
          pool: targetAgentRow?.pool,
          runners,
          poolStartedOn: startingFresh
            ? null
            : chatStartedOn(
                targetAgentRow?.pool ?? [],
                conversations.find((c) => c.id === currentConversationId),
              ),
          onOpenSpecPicker,
          onStartExploration,
          onStopExploring,
          specArmed: Boolean(createExploration),
          onOpenExistingSpec,
          specBusy,
          specDocumentLabel,
          insertRequest,
        }}
      >
          <BannerStack banners={banners} />

          {/* A successor is handed its checkpoint as a queued entry and then waits. Without this
              the only way to start it was to type a message, which is a strange thing to invent
              when the work is already described. Shown only when there is queued work and no run
              — otherwise the composer is the right control. */}
          {/* Not for hop-held work (F653): that has its own Continue on the entry. */}
          <ConversationPreparing agent={agent.name} preparation={preparation} />

          {/* Not while its checkout is being prepared: that work is already starting. */}
          {hasQueuedWork && !agentIsRunning && !hasHopHeld && !preparation && (
            <div className="flex items-center gap-2">
              <Button
                variant="primary"
                size="xs"
                data-testid="conversation-continue"
                disabled={isSending}
                onClick={handleContinue}
              >
                <Icon name="play_arrow" size={14} />
                Continue
              </Button>
              <span className="text-[11px]" style={{ color: 'var(--text-3)' }}>
                {agent.name} has work waiting — start it without sending a message.
              </span>
            </div>
          )}

          <span
          data-testid="session-continuity"
          className="flex items-center gap-1"
          style={{
            fontSize: 11,
            color: startsFresh ? 'var(--blue)' : 'var(--text-3)',
          }}
        >
          <Icon
            name={
              handoffState === 'preparing' ? 'hourglass_top' : startsFresh ? 'move_up' : 'link'
            }
            size={14}
          />
          {/* A conversation is named by its title here as it is everywhere else — the identifier
              this used to print is not a label (spec: "Conversations are labelled by title"). */}
          {sessionNotice
            || (startsFresh
              ? 'Next message starts a fresh thread'
              : currentConversation
                ? `Continuing ${continuityLabel(currentConversation)}`
                : 'Continuing this thread')}
          </span>

          {/* Too little conversation for a floating tray to show the question: it sits here
              instead, capped at the room the conversation had, so the composer stays put. */}
          {hasInterjection && trayPlacement === 'inline' && (
            <div
              ref={trayRef}
              className="conversation-interject-tray-column is-inline"
              data-testid="conversation-interject-inline"
              style={{ maxHeight: inlineCap }}
            >
              {interjections}
            </div>
          )}
      </ConversationComposerDock>
    </div>
  )
}
