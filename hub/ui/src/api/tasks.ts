import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ApiError, fetchWithAuth, getJson, patchJson, postJson, putJson } from './client'
import { useConfigStore } from '@/store/configStore'
import { neutraliseFileMentions } from '@/lib/fileMentions'
import type { BuildPullRequest, CiRead } from './pullRequests'
import type { EvidencePiece } from './spec'
import type { QuarantineExcuse } from './quarantine'
import type { CheckState } from '@/lib/checkState'
import type { Spend } from '@/components/accounting/spend'

/**
 * One thing the Hub decided to tell the operator at approval rather than refuse (F169):
 * `requirement` is a `contract`-rigor requirement that was not verified (or is invalid), and
 * `awaiting_evidence` is evidence nobody has judged yet, whose commit merges when it is accepted.
 * Carried only on the response to the approving request; nothing persists it.
 */
export type ApprovalReportEntry =
  | { kind: 'requirement'; identifier: string; requirement_id?: string; state: string; remedy: string }
  | {
      kind: 'awaiting_evidence'
      evidence_id: string
      identifier?: string
      commit_sha?: string | null
      target_branch?: string | null
    }

export interface Task {
  id: string
  /** `BPS-3`: what a person calls this task; `id` stays what everything references. */
  readable_id?: string | null
  project_id: string
  title: string
  description?: string
  status: string
  priority: string
  assignee?: string
  assigner?: string
  assignee_status?: string | null
  assignee_status_msg?: string | null
  assignee_last_seen?: string | null
  /** The holder this task waits for while they run another turn, and since when (F1112). */
  waiting_on?: string | null
  waiting_since?: string | null
  /** The stage the task has really reached (`hub/task_stage.py`), when it entered it, its detail
   *  (short commit id, why a landing did not happen) and what it waits on. */
  stage?: string | null
  stage_since?: string | null
  stage_detail?: string | null
  stage_waits_on?: string | null
  requirements?: string[]
  acceptance_criteria?: string[]
  deliverables?: string[]
  notes?: string
  created_at: string
  updated: string
  /** What happens when a run bound to this task ends without the task moving. */
  divergence_policy: DivergencePolicy
  /** Non-empty only on the response to the request that approved this task (F169). */
  approval_report?: ApprovalReportEntry[]
  escalation_agent?: string | null
  /** A run dropped this task and nothing has moved it since. */
  has_open_divergence: boolean
  /**
   * What a `blocked` task is waiting for, in words. Null on every other status.
   *
   * A blocked task stays in the In Progress column rather than moving to one of its own, so this
   * is most of what tells the operator the card is waiting on *them* rather than merely stalled.
   */
  blocked_reason?: string | null
  /**
   * What a run bound to this task is waiting on *you* to answer, right now — in the same words
   * `blocked_reason` uses on a task that parked.
   *
   * The ordinary wait now moves the status: the task parks the moment the agent asks (F14). This
   * covers the two waits the status cannot — a task that could not park (`under_review`, `pending`,
   * `assigned`), and a batch whose first answer released the task while the run waits on the rest.
   * Derived per request, never stored.
   */
  awaiting_answer_reason?: string | null
  /**
   * This work went ahead without *your* answer to a question it stopped for (F60).
   *
   * Distinct from the wait above, and drawn distinctly: a wait is a live ask you can still answer,
   * this is a decision already taken. Permanent — answering the question afterwards does not clear
   * it, because that is the moment the record matters most.
   */
  proceeded_without_answer_reason?: string | null
  /** The specification document this work is against, and — where a document declared this task —
   *  the key it was declared under. */
  spec_document_id?: string | null
  spec_task_key?: string | null
  /** The build covering this task, the level it is built at, and the builder it was declared
   *  with (`a-build-has-a-driver-a-level-and-its-people`). All null outside a build. */
  build_id?: string | null
  level?: 'fast' | 'reviewed' | 'gated' | null
  builder?: string | null
  /** The PR its build lands as, where it does (`a-build-lands-as-one-pull-request`). */
  pull_request?: BuildPullRequest | null
  /** Who checks it, where its build names a checker: the task's own, else the build's default
   *  (`hand-only-places-on-the-board`). Derived by the Hub per request; null outside a build. */
  checker?: string | null
  /** True when the builder / checker is the build's default rather than one the task names
   *  (`added-task-people`); the board marks each 'by default'. */
  builder_by_default?: boolean
  checker_by_default?: boolean
  /**
   * The requirement identifiers this task serves, in the form they are submitted in.
   *
   * `requirements` is the caller's verbatim prose and can say things no identifier can;
   * these are the checked links the approval gate actually enforces. The board showed only
   * the prose, so a card could not tell you whether it was tied to the specification at all.
   */
  requirement_ids?: string[]
  requirement_links?: RequirementLink[]
  unresolved_requirements?: { reference: string; reason: string }[]
  /** `TaskDependency` read from both ends — enough to render an edge without a second fetch
   *  (`task-dependencies` task 7.1). Absent on a response that never attached dependencies. */
  prerequisites?: TaskDependencyRef[]
  dependents?: TaskDependencyRef[]
  /** `"gated"` | `"gated_on_rejected"` | `"running_on_regressed"` | `null` — derived per request,
   *  never stored (task 7.2, design D1). */
  dependency_state?: string | null
  /** What the latest approval did to the repository (`TaskIntegrationSummary`), riding on the list
   *  response so the board can say "not merged" without a per-card fetch. Absent from an older Hub,
   *  and null for a task never approved. */
  latest_integration?: LatestIntegration | null
  /** How many of the latest check run's checks failed, not counting ones on the known-failing list
   *  (`task-card-and-story-redesign` FR-5). Null where no check has run; absent from an older Hub. */
  failed_checks?: number | null
  /** The task's latest check, its kind and state, as the Hub chose it (`task_stage.check_state`);
   *  null where none ran, absent from an older Hub. */
  check_state?: CheckState | null
  /** Approved, and its work is still in the landing queue on its way to main. */
  waiting_to_land?: boolean
  /** Why nobody is handed this task: the cap or window of the finished build whose flow holds it. */
  queue_held_reason?: string | null
}

/** A trimmed echo of the newest `TaskIntegration` row (`hub/hub/schemas/tasks.py`). */
export interface LatestIntegration {
  outcome: 'merged' | 'skipped' | 'failed'
  reason: string
  commit_sha: string | null
  target_branch: string | null
  created_at: string
  /** Whether a retry could change the outcome; the Hub classifies it (`is_retryable`), so a card
   *  never matches the reason's sentence. */
  retryable: boolean
}

/** A prerequisite or dependent named on a `Task` — enough to draw an edge without fetching the
 *  other end of it. `spec_document_id` is null for a hand-made task and is what lets a board draw
 *  a prerequisite outside its own document as an off-board reference naming that document
 *  (`task-dependencies` task 8.7), rather than a bare title with nowhere to point. */
export interface TaskDependencyRef {
  id: string
  readable_id?: string | null
  title: string
  status: string
  spec_document_id?: string | null
  /** The task's stage and check state, as the task list derives them (`task_stage.py`), so every
   *  surface words one task alike (`task-stages-in-the-build-view-and-dependency-map` FR-11). */
  stage?: string | null
  check_state?: CheckState | null
}

/** One checked tie between a task and a requirement. `statement` is null where the document no
 *  longer words the requirement, which is what a retired one is. */
export interface RequirementLink {
  identifier: string
  requirement_id: string
  document_id: string
  state: string
  anchor?: string | null
  key?: string | null
  statement?: string | null
  modal?: string | null
  /** True only for evidence rejected against the requirement's *current* digest. Kept independent
   *  of coverage's `rejected` state: this stays true even after a later acceptance moves coverage
   *  on to `verified` — see `hub/hub/api/v1/tasks.py`. */
  has_rejected_evidence?: boolean
  rejected_evidence_count?: number
  latest_rejection_reason?: string | null
}

export type DivergencePolicy = 'surface' | 'retry' | 'escalate'

export const DIVERGENCE_POLICY_LABELS: Record<DivergencePolicy, string> = {
  surface: 'Tell me',
  retry: 'Try again once',
  escalate: 'Hand to another profile',
}

/**
 * What approving a task did to the repository — including the times it did nothing.
 *
 * A skipped merge with a stated reason is the answer to "my approved work is not on main", so the
 * skips matter as much as the merges and are not filtered out here.
 */
export interface TaskIntegration {
  id: string
  commit_sha: string | null
  source_branch: string | null
  target_branch: string | null
  outcome: 'merged' | 'skipped' | 'failed'
  reason: string
  /** Commits that landed alongside `commit_sha` because a merge brings in a commit's whole
   *  ancestry, not its diff alone (F58). Empty means nothing rode along. */
  rode_along_commits: string[]
  mechanism: string
  actor_kind: string
  actor: string
  created_at: string
  /** Whether pressing "Try again" could produce a different answer. Decided by the Hub, which owns
   *  the reasons — the UI used to infer it by matching one reason's sentence, which offered a
   *  button on every reason nobody had thought about. Optional so a response from an older Hub
   *  renders no button rather than a button that cannot help. */
  retryable?: boolean
}

export function useTaskIntegrations(taskId: string, enabled: boolean) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<{ integrations: TaskIntegration[] }>({
    queryKey: ['project', projectId, 'task', taskId, 'integrations'],
    queryFn: () =>
      getJson<{ integrations: TaskIntegration[] }>(
        `/api/v1/projects/${projectId}/tasks/${taskId}/integrations`,
      ),
    enabled: isConfigured && !!projectId && enabled,
  })
}

/** One check's outcome inside a run. `exit_code` is null when it ran past its timeout. */
export interface TaskCheckResult {
  name: string
  exit_code: number | null
  timed_out: boolean
  duration_seconds: number
  output_tail: string
  /** True when this check fails on main too, so the failure is not the task's work. */
  preexisting?: boolean
  /** True when the check names paths and the work changed none of them: not run, and it passes. */
  skipped?: boolean
  /** Why it was skipped, naming its paths. */
  reason?: string
  /** True when the command for a change ran, with the files the task changed; false when a check
   *  with one ran in full, `full_because` saying why. Absent for a check without one. */
  sized_to_change?: boolean
  changed_file_count?: number
  full_because?: string
  /** Set when many tests failed at once and every one passed when re-run: information, not a
   *  failure (`a-disturbed-check-run-is-not-a-pile-of-flaky-tests`, FR-2). */
  disturbed?: { failed: number; passed_on_rerun: number; threshold: number }
  /** Failures quarantine excused (`quarantine.RESULT_KEY`): named here, never counted against the
   *  check. `first` is present where they were all its failures. */
  quarantine?: { tests?: QuarantineExcuse[]; first?: unknown; changed_file?: unknown }
  /** The first run of a check that failed and then passed when re-run. */
  flaky?: { first?: { output_tail?: string } }
  /** `could_not_run`: the check's command could not start. Neither passed nor failed, and never
   *  the work's (`a-check-that-cannot-run-says-so...`). */
  outcome?: string
  /** The program the shell could not find (`eslint`). */
  missing_program?: string | null
  /** Why the command could not be started at all, where no program was named. */
  spawn_error?: string | null
  /** Dependency links that failed in the check's checkout. */
  dependency_link_failures?: { name: string; reason: string }[]
}

/** A check of a landing batch that could not run, as the landing record names it. */
export interface CouldNotRunCheck {
  name: string
  missing_program?: string | null
  spawn_error?: string | null
  dependency_link_failures?: { name: string; reason: string }[]
}

/** One run of the project's checks on the work this task's approval would merge. */
export interface TaskCheckRun {
  id: string
  /** `superseded`: the main branch moved before it finished; a run on the new tip replaces it. */
  state: 'running' | 'passed' | 'failed' | 'error' | 'interrupted' | 'superseded'
  main_sha: string
  target_shas: string[]
  merged_sha: string | null
  results: TaskCheckResult[]
  error: string
  started_at: string | null
  ended_at: string | null
}

/** The landing batch a task's landing is in (`approved-work-merges-in-batches`). */
export interface TaskLandingBatch {
  id: string
  state: 'checking' | 'held' | 'landing' | 'landed' | 'failed' | 'superseded' | 'interrupted'
  task_ids: string[]
  base_sha: string
  merged_sha: string | null
  check_run_id: string | null
  /** How long it has run (or ran), in seconds. */
  seconds: number
  /** How long the project's previous finished batch took, if there is one. */
  previous_seconds: number | null
  override_reason: string | null
  override_by: 'hub' | 'operator' | null
  error: string
  /** Its checks whose command could not start; absent from a Hub older than that outcome. */
  could_not_run?: CouldNotRunCheck[]
}

/** A known-failing entry as a landing recorded going past it (`known_failing.snapshot`). */
export interface TaskLandingEntry {
  id: string
  check: string
  /** Null when the whole check is listed. */
  test: string | null
  kind: 'fails on main' | 'flaky'
  fix_task_id: string | null
}

/** The task's latest landing: approved work on its way to the main branch. */
export interface TaskLanding {
  id: string
  /** `pushed`: a pull request build's task, pushed to the build branch rather than merged into
   *  main (`pull_requests.PUSHED`); `landed_sha` is then the commit it pushed. */
  state: 'queued' | 'checking' | 'landing' | 'held' | 'landed' | 'pushed' | 'not_landed' | 'sent_back'
  kind: 'approval' | 'retry' | 'resolution' | 'evidence'
  /** Why it was sent back, held or not landed; empty otherwise. */
  reason: string
  /** The prerequisite task it waits on, where it is held for one. */
  waits_on: string | null
  /** The commit main was moved to when it landed, or the commit pushed to the PR when pushed. */
  landed_sha: string | null
  /** A PR build's push with the CI setting on: CI's result on the commit it pushed. */
  ci?: CiRead | null
  override_reason: string | null
  /** The known-failing entries its batch's checks went past, once landed (`known_failing.
   *  went_past`, FR-10): each as it stood then, kept after the entry itself comes off the list.
   *  Absent from a Hub older than the list. */
  went_past?: TaskLandingEntry[]
  /** The quarantined tests its batch's checks excused, once landed (`quarantine.excused_in`);
   *  absent from a Hub older than quarantine. */
  quarantined?: QuarantineExcuse[]
  batch: TaskLandingBatch | null
  /** The checks of the batch that last held this work that could not run; kept when the landing
   *  was queued again with no batch. Absent from a Hub older than that outcome. */
  could_not_run?: CouldNotRunCheck[]
  /** Its place in the project's queue (1 is next), while queued. */
  position: number | null
  queued_at: string | null
}

export interface TaskChecks {
  configured: boolean
  /** Whether any check runs before review. Absent from a Hub older than check phases. */
  before_review?: boolean
  /** The landing-only checks by name: never in a pre-review run, they run at landing. */
  at_landing?: string[]
  running: boolean
  /** Newest first, as the route returns them. */
  runs: TaskCheckRun[]
  /** Absent from a Hub older than the landing queue. */
  landing?: TaskLanding | null
}

/** The landing states the queue is still working on, polled until they settle. */
export const LANDING_IN_FLIGHT: ReadonlyArray<TaskLanding['state']> = ['queued', 'checking', 'landing']

export function useTaskChecks(taskId: string, enabled: boolean) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<TaskChecks>({
    queryKey: ['project', projectId, 'task', taskId, 'checks'],
    // A Hub older than this route answers 404: it has no checks, which is not a failed read.
    // (The bundle can reach a running Hub before that Hub restarts onto the route.)
    queryFn: () =>
      getJson<TaskChecks>(`/api/v1/projects/${projectId}/tasks/${taskId}/checks`).catch(
        (error: unknown) => {
          if (error instanceof ApiError && error.status === 404) {
            return { configured: false, running: false, runs: [] }
          }
          throw error
        },
      ),
    enabled: isConfigured && !!projectId && enabled,
    // A pre-review run announces its start and end (`task_checks_started`/`task_checks_finished`),
    // which refresh this key; only a landing in flight is polled, as its batch moves unannounced.
    refetchInterval: (query) =>
      LANDING_IN_FLIGHT.includes(query.state.data?.landing?.state ?? 'landed') ? 5000 : false,
  })
}

/** Land the batch this task's landing is held in, over failures main shares, with one reason. */
export function useLandHeldLanding(taskId: string) {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: (reason: string) =>
      postJson<{ task_id: string; landing: TaskLanding | null }>(
        `/api/v1/projects/${projectId}/tasks/${taskId}/landing/land`,
        { reason },
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'task'] })
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] })
    },
  })
}

export function useRerunTaskChecks(taskId: string) {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: () =>
      postJson<{ run_id: string | null; running: boolean }>(
        `/api/v1/projects/${projectId}/tasks/${taskId}/checks/run`,
        {},
      ),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'task', taskId, 'checks'] }),
  })
}

/** One accepted move of a task, as `task_transitions` recorded it. */
export interface TaskTransition {
  id: string
  sequence: number
  task_id: string
  from_status: string
  to_status: string
  actor_kind: string
  actor_agent: string | null
  run_id: string | null
  origin: string
  /** Set with `origin: 'job'`: the scheduled job that made the move, and whether it is a flow. */
  job_id?: string | null
  job_name?: string | null
  job_kind?: 'flow' | 'loop' | null
  policy_digest: string | null
  /** Why a move to `revision_needed` was made: one of the six send-back classes and a sentence
   *  (FR-8). Null on every other move, and on a send-back recorded before the Hub kept them. */
  reason_class?: string | null
  reason?: string | null
  /** Whose fault a send-back was, who decided it and whether it is contested
   *  (`every-send-back-says-whose-fault-it-was` FR-11). Absent on a move that is not a send-back. */
  fault?: SendBackFault | null
  created_at: string | null
}

export type FaultSide = 'work' | 'spec' | 'harness' | 'merge' | 'paperwork' | 'pending'

export interface SendBackFault {
  side: FaultSide | string
  decided_by: string
  basis?: string | null
  contested: boolean
  words?: string
}

/** The operator overrules one send-back's side; the row is then decided by the operator. */
export function useOverruleSide(taskId: string) {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ transitionId, side, reason }: { transitionId: string; side: string; reason?: string }) =>
      putJson<{ transition_id: string; fault: SendBackFault }>(
        `/api/v1/projects/${projectId}/tasks/${taskId}/send-backs/${transitionId}/side`,
        { side, ...(reason ? { reason } : {}) },
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'task', taskId, 'transitions'] })
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] })
    },
  })
}

/** Who moved this task, when, and from what (F203).
 *
 *  The table has been append-only and complete since the transition machine shipped; until this
 *  hook nothing could read it, so an operator who found a task somewhere unexpected had no way to
 *  ask. Fetched only while the drawer holding it is open — it is history, not board data. */
export function useTaskTransitions(taskId: string, enabled: boolean) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<{ transitions: TaskTransition[] }>({
    queryKey: ['project', projectId, 'task', taskId, 'transitions'],
    queryFn: () =>
      getJson<{ transitions: TaskTransition[] }>(
        `/api/v1/projects/${projectId}/tasks/${taskId}/transitions`,
      ),
    enabled: isConfigured && !!projectId && enabled,
  })
}

export interface StoryReview {
  // `held` (K): a send-back did not name the piece as failing.
  decision: 'accepted' | 'rejected' | 'held'
  actor_kind: string
  actor: string
  reason: string | null
  at: string | null
}

/** One event of a task's story, as `GET /tasks/{id}/story` returns it (`hub/hub/task_story.py`). */
export type StoryEvent =
  | { kind: 'created'; id: string; at: string | null; by: string | null }
  | {
      kind: 'transition'
      id: string
      at: string | null
      from: string
      to: string
      actor_kind: string
      actor: string | null
      origin: string
      job: string | null
      /** "flow" when the job's loop draws from a document, else "loop" (F731). */
      job_kind?: 'flow' | 'loop' | null
      run_id: string | null
      override_reason: string | null
      /** Who overrode: the operator with a reason, or the Hub over failures that were not the
       *  task's (`a-red-main-does-not-hold-the-night`). Absent from an older Hub: the operator. */
      override_by?: 'operator' | 'hub' | null
    }
  | {
      kind: 'run'
      id: string
      at: string | null
      agent: string
      status: string
      ended_at: string | null
      duration_seconds: number | null
      model: string | null
      runner: string | null
      cost_usd: number | null
      tokens: number | null
      premium_requests: number | null
      /** Copilot's charge in nano-AIU; null when the run reported none. */
      ai_nano_aiu: number | null
      /** The run's spend in its harness's own unit (spend-units Contract). */
      spend?: Spend | null
      conversation_id: string | null
      error: string | null
    }
  | { kind: 'evidence'; id: string; at: string | null; evidence: EvidencePiece; reviews: StoryReview[] }
  | {
      kind: 'check'
      id: string
      at: string | null
      state: string
      ended_at: string | null
      results: { name?: string; command?: string; exit_code?: number | null; passed?: boolean; skipped?: boolean; outcome?: string; missing_program?: string }[]
      error: string | null
      merged_sha: string | null
    }
  | {
      kind: 'integration'
      id: string
      at: string | null
      outcome: string
      commit_sha: string | null
      source_branch: string | null
      target_branch: string | null
      reason: string | null
      mechanism: string
      actor_kind: string
      actor: string
    }
  | {
      kind: 'divergence'
      id: string
      at: string | null
      agent: string
      run_id: string
      policy: string
      outcome: string
      task_status_at_end: string
      resolved_at: string | null
    }
  | {
      kind: 'question'
      id: string
      at: string | null
      agent: string
      question: string
      answered: boolean
      answer: string | null
      declined: boolean
      wait_ended_at: string | null
    }
  /** A turn for this task the Hub refused, gave up on or withdrew (F711). `at` is when it was
   *  queued: the refusal itself is not timestamped. */
  | {
      kind: 'turn'
      id: string
      at: string | null
      agent: string
      review: boolean
      state: string
      refusal: string | null
      ended_reason: string | null
      attempts: number
      run_id: string | null
    }
  /** Something that went wrong with the task's checkout (F711): today a release that failed. */
  | { kind: 'workspace'; id: string; at: string | null; outcome: string; reason: string | null }
  /** The flow could not staff this task's review (F768); `reason` names the remedy. */
  | { kind: 'review_unstaffed'; id: string; at: string | null; reason: string | null }
  /** Who the Hub put on a review it staffed outside a build; `declared` false means it picked them
   *  because nobody was named (`a-hand-started-task-reaches-review-and-merge`, FR-3). */
  | {
      kind: 'review_staffed'
      id: string
      at: string | null
      reviewer: string | null
      declared: boolean
      reason: string | null
    }
  /** The task's checkout started from the remote's main, not the local one: the sync run for it
   *  could not make the two one commit (`local-and-github-main-stay-in-sync`, FR-10). `state` is the
   *  sync's (`split`, `protected`, `unreachable`, ...); `reason` its sentence, when it gave one. */
  | {
      kind: 'base_from_remote'
      id: string
      at: string | null
      remote: string | null
      branch: string | null
      local: string | null
      remote_tip: string | null
      state: string | null
      reason: string | null
    }

export interface TaskStory {
  task: { id: string; title: string; status: string }
  summary: {
    runs: number
    cost_usd: number | null
    tokens: number | null
    premium_requests: number | null
    ai_nano_aiu: number | null
    /** Every run's spend, by harness (spend-units Contract). */
    spend?: Spend | null
    // `held` (K): a send-back kept the piece at its commit without naming it as failing.
    evidence: { accepted: number; rejected: number; awaiting: number; held?: number }
    merged: string[]
    overrides: number
  }
  /** Oldest first, ties broken cause before effect: the order the route returns and the story reads. */
  events: StoryEvent[]
}

/** A task's whole story (slice task-story). Keyed under `tasks`, so `task_updated` refreshes it;
 *  `useSSE` also refreshes it on evidence and run events. A Hub that predates the route answers
 *  404, which the drawer reads as "no story here" and keeps its details view. */
export function useTaskStory(taskId: string, enabled: boolean) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<TaskStory>({
    queryKey: ['project', projectId, 'tasks', taskId, 'story'],
    queryFn: () => getJson<TaskStory>(`/api/v1/projects/${projectId}/tasks/${taskId}/story`),
    enabled: isConfigured && !!projectId && enabled,
    retry: false,
  })
}

/**
 * What approving this task *would* write, before it is approved (F9).
 *
 * Approval is the only act in the product that changes the operator's own repository — it
 * cherry-picks the commit named by each accepted piece of evidence into the project's main branch.
 * The refusal path already explained itself ("no accepted evidence names a commit"); the
 * *successful* path announced nothing at all, and an operator clicking approve on a task board was
 * writing to their main branch without being told.
 *
 * Read-only and cheap on the server: same source as the merge (`integration_targets` plus
 * `Project.main_branch`), no git subprocess, no conflict probe. This is a sentence, not a gate.
 */
export interface TaskIntegrationPreview {
  task_id: string
  main_branch: string | null
  targets: { commit_sha: string; source_branch: string | null }[]
  /** Whether approval will *try* a merge. Not whether it will succeed: that is checked at approval,
   *  which refuses a conflict (F156; the old name `will_merge` overstated it and is retired). */
  will_attempt_merge: boolean
  /** What the gate's own conflict probe answers now: one entry per target that would not merge
   *  cleanly, `[]` when all merge cleanly, null where the question could not be asked (F141). Absent
   *  from a Hub older than the field, which reads the same as null. */
  conflicts?: { commit_sha: string; source_branch: string | null; paths: string[] }[] | null
  /** Why nothing will be merged, or, when something will be tried, the Hub's sentence saying so. */
  reason: string
}

export function useTaskIntegrationPreview(taskId: string, enabled: boolean) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<TaskIntegrationPreview>({
    queryKey: ['project', projectId, 'task', taskId, 'integration-preview'],
    queryFn: () =>
      getJson<TaskIntegrationPreview>(
        `/api/v1/projects/${projectId}/tasks/${taskId}/integration-preview`,
      ),
    enabled: isConfigured && !!projectId && enabled,
  })
}

/**
 * Attempt the merge again for an approved task whose work is not in the product.
 *
 * Approving again cannot re-run it — restating a status is a no-op — so without this the reason
 * text on the note asks for a remediation that accomplishes nothing.
 */
export function useRetryTaskIntegration(taskId: string) {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: () =>
      postJson<{ integrations: TaskIntegration[] }>(
        `/api/v1/projects/${projectId}/tasks/${taskId}/integrations/retry`,
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['project', projectId, 'task', taskId, 'integrations'],
      })
    },
  })
}

/** `useRetryTaskIntegration`, for a host that holds many tasks (the board): the task is named on
 *  each call rather than bound when the hook is created. Refreshes the board's own list too, since
 *  `latest_integration` rides on it. */
export function useRetryIntegration() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: (taskId: string) =>
      postJson<{ integrations: TaskIntegration[] }>(
        `/api/v1/projects/${projectId}/tasks/${taskId}/integrations/retry`,
      ),
    onSuccess: (_result, taskId) => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'task', taskId, 'integrations'] })
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] })
    },
  })
}

/** One page of the ledger. `total` counts every task matching the filters, not this page (F202). */
export type TaskPage = { tasks: Task[]; total: number; has_more: boolean }

/** The largest page the Hub serves (`limit` is `le=1000` on the route). Asked for explicitly
 *  because the default is 100, the order is oldest-first, and the rows a default page drops are
 *  therefore the *newest* — which is how a board rendered 82 cards for a project with 241 tasks
 *  and said "100 tasks" above them (F202). Past 1000 the answer says `has_more`, and the board
 *  says so on the screen rather than silently rendering a prefix. */
const PAGE_SIZE = 1000

/** Every task of one document, past one page if need be (`useTasks`' scoped read). */
async function readScope(projectId: string | null, specDocumentId: string): Promise<TaskPage> {
  const url = `/api/v1/projects/${projectId}/tasks?spec_document_id=${encodeURIComponent(specDocumentId)}&limit=${PAGE_SIZE}`
  const first = await getJson<TaskPage>(url)
  const tasks = [...first.tasks]
  let page = first
  while (page.has_more && page.tasks.length > 0) {
    page = await getJson<TaskPage>(`${url}&offset=${tasks.length}`)
    tasks.push(...page.tasks)
  }
  return { tasks, total: Math.max(first.total, tasks.length), has_more: false }
}

/** `specDocumentId`, `noSpec`, `loopId` and `excludeArchivedCompleted` each scope the same query on
 *  the Hub (a precedence chain, `hub/hub/api/v1/tasks.py`), so callers pick one. `specDocumentId`
 *  and `noSpec` are the board's scopes: exactly one document's tasks, or exactly the tasks of none,
 *  in every status. */
export function useTasks(options?: {
  excludeArchivedCompleted?: boolean
  loopId?: string
  specDocumentId?: string
  noSpec?: boolean
  /** Every task of each of these documents, in every status (the board's Building scope). An empty
   *  list is a scope with nothing in it, not an unscoped read. */
  specDocumentIds?: string[]
}) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const excludeArchivedCompleted = options?.excludeArchivedCompleted ?? false
  const loopId = options?.loopId
  const specDocumentId = options?.specDocumentId
  const noSpec = options?.noSpec ?? false
  const specDocumentIds = options?.specDocumentIds
  return useQuery<TaskPage>({
    queryKey: ['project', projectId, 'tasks', { excludeArchivedCompleted, loopId, ...(specDocumentId ? { specDocumentId } : {}), ...(noSpec ? { noSpec } : {}), ...(specDocumentIds ? { specDocumentIds: [...specDocumentIds].sort() } : {}) }],
    queryFn: async () => {
      if (specDocumentIds) {
        const pages = await Promise.all(specDocumentIds.map((id) => readScope(projectId, id)))
        const tasks = pages.flatMap((page) => page.tasks).sort((x, y) => x.created_at.localeCompare(y.created_at))
        return { tasks, total: tasks.length, has_more: false }
      }
      const params = new URLSearchParams()
      if (specDocumentId) params.set('spec_document_id', specDocumentId)
      else if (noSpec) params.set('no_spec', 'true')
      else if (loopId) params.set('loop_id', loopId)
      else if (excludeArchivedCompleted) params.set('exclude_archived_completed', 'true')
      params.set('limit', String(PAGE_SIZE))
      const url = `/api/v1/projects/${projectId}/tasks?${params.toString()}`
      const first = await getJson<TaskPage>(url)
      // A board scope shows every task in it: past one page, read the rest rather than a prefix.
      if (!(specDocumentId || noSpec) || !first.has_more) return first
      const tasks = [...first.tasks]
      let page = first
      while (page.has_more && page.tasks.length > 0) {
        page = await getJson<TaskPage>(`${url}&offset=${tasks.length}`)
        tasks.push(...page.tasks)
      }
      return { tasks, total: Math.max(first.total, tasks.length), has_more: false }
    },
    enabled: isConfigured && !!projectId,
  })
}

/** One task by id, whatever its status or its document's archival: the drawer's fallback for a
 *  task opened from elsewhere (a Thread knot, the palette) that the board's page does not hold,
 *  because the board loads with `excludeArchivedCompleted`. Keyed under `tasks`, so the same
 *  invalidations that refresh the board refresh it. */
export function useTask(taskId: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<Task>({
    queryKey: ['project', projectId, 'tasks', taskId],
    queryFn: () => getJson<Task>(`/api/v1/projects/${projectId}/tasks/${encodeURIComponent(taskId ?? '')}`),
    enabled: isConfigured && !!projectId && !!taskId,
  })
}

/** Every task one specification document declared, regardless of status or the document's own
 *  phase — an explicit scope never hides anything. Its own hook rather than `useTasks({
 *  specDocumentId })`: the two exist for different callers (one small link fetching one document's
 *  tasks; the whole board fetching everything it will render). */
export function useDocumentTasks(documentId: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<Task[]>({
    queryKey: ['project', projectId, 'tasks', { spec_document_id: documentId }],
    // Unwrapped to `Task[]` here: one document's tasks are a list its callers render, and the
    // page is the whole of it below `PAGE_SIZE`. The route answers `{tasks, total, has_more}`
    // since F202, so the unwrap happens once, here, rather than at each call site.
    queryFn: async () => {
      const page = await getJson<TaskPage>(
        `/api/v1/projects/${projectId}/tasks?spec_document_id=${encodeURIComponent(documentId ?? '')}&limit=${PAGE_SIZE}`,
      )
      return page.tasks
    },
    enabled: isConfigured && !!projectId && !!documentId,
  })
}

/** One edge in a board's graph: `task_id` depends on `depends_on_task_id`. */
export interface TaskBoardEdge {
  task_id: string
  depends_on_task_id: string
}

export interface TaskBoard {
  spec_document_id: string | null
  tasks: Task[]
  edges: TaskBoardEdge[]
}

/**
 * One document's tasks and the edges between them, in one call (`task-dependencies` task 7.3,
 * design D9). `specDocumentId` of `null` is not "nothing selected" — it names the standing
 * "no document" board (every hand-made task, which per design D5 can never have an edge), so this
 * stays enabled for it rather than treating null as disabled the way `useDocumentTasks` does.
 */
export function useTaskBoard(specDocumentId: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<TaskBoard>({
    queryKey: ['project', projectId, 'tasks', 'board', specDocumentId],
    queryFn: () => {
      const qs = specDocumentId ? `?spec_document_id=${encodeURIComponent(specDocumentId)}` : ''
      return getJson<TaskBoard>(`/api/v1/projects/${projectId}/tasks/board${qs}`)
    },
    enabled: isConfigured && !!projectId,
  })
}

/** The picker: every board that has tasks, with outstanding counts (task 7.4, design D9). */
export interface TaskBoardSummary {
  spec_document_id: string | null
  title: string | null
  /** The spec's short tag; null for the no-spec board. */
  tag?: string | null
  total: number
  outstanding: number
  /** When a task of this board was last created or moved (ISO). Boards come newest first. */
  last_activity?: string
}

export function useTaskBoards() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<{ boards: TaskBoardSummary[] }>({
    queryKey: ['project', projectId, 'tasks', 'boards'],
    queryFn: () => getJson<{ boards: TaskBoardSummary[] }>(`/api/v1/projects/${projectId}/tasks/boards`),
    enabled: isConfigured && !!projectId,
  })
}

export function useUpdateTask() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    // `blocked_reason` is required by the Hub when the status is `blocked`, and ignored otherwise —
    // so it is sent only when present rather than as a null the validator would still have to
    // reject. `assignee` names who holds the task after the move: a review hand-off sends the
    // reviewer, because moving completed work into review while its author holds it is refused.
    mutationFn: ({
      id,
      status,
      blocked_reason,
      assignee,
      fault_side,
    }: {
      id: string
      status: string
      blocked_reason?: string
      assignee?: string
      fault_side?: string
    }) =>
      patchJson<Task>(`/api/v1/projects/${projectId}/tasks/${id}`, {
        status,
        ...(fault_side ? { fault_side } : {}),
        ...(blocked_reason ? { blocked_reason } : {}),
        ...(assignee ? { assignee } : {}),
      }),
    onSuccess: (_task, { id }) => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] })
      // The menu's moves belong to the holder, which this move may have changed.
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks', id, 'moves'] })
    },
  })
}

/**
 * Give an open task to any open agent (F1114). The answer's `next_turn` says what that started, or
 * why it started nothing; a refusal is the Hub's own sentence.
 */
export function useReassignTask() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ id, agent }: { id: string; agent: string }) =>
      postJson<Task & { next_turn?: string | null }>(
        `/api/v1/projects/${projectId}/tasks/${id}/reassign`,
        { agent },
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] })
    },
  })
}

/**
 * Link requirements to a task, added to what it serves. The remedy a landing refusal offers when
 * accepted evidence reaches no link (`every-task-can-always-be-moved-on`, FR-11).
 */
export function useLinkTaskRequirements() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ id, requirement_ids }: { id: string; requirement_ids: string[] }) =>
      patchJson<Task>(`/api/v1/projects/${projectId}/tasks/${id}`, { requirement_ids }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['project', projectId] }),
  })
}

/**
 * Accept or reject one piece of evidence by id, from beside the refusal that waits on it. The same
 * route the spec page's evidence chip uses; here the operator has no document open, so every key
 * the decision can move is invalidated.
 */
export function useDecideEvidencePiece() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({
      id,
      decision,
      reason,
    }: {
      id: string
      decision: 'accepted' | 'rejected'
      reason: string
    }) =>
      postJson<unknown>(`/api/v1/projects/${projectId}/project/spec/evidence/${id}/decision`, {
        decision,
        reason,
      }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['project', projectId] }),
  })
}

/**
 * Rename a task's title in place.
 *
 * Separate from `useUpdateTask` because that hook takes `status` as required and always sends it —
 * renaming a `blocked` task through it would restate `blocked` without `blocked_reason` and the
 * route would refuse the whole PATCH. Follows the `useLandTask` precedent: a different act must not
 * share the status mutation's pending state.
 */
export function useRenameTask() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ id, title }: { id: string; title: string }) =>
      patchJson<Task>(`/api/v1/projects/${projectId}/tasks/${id}`, { title }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] }),
  })
}

/**
 * Land completed work: release the author's hold, pass it through review, approve it — one call.
 *
 * Separate from `useUpdateTask` because it is not a status change the operator picks off the map.
 * It is one action the Hub composes out of three transitions, and it is refused on approval's own
 * terms — including while the task's agent still has a turn running. Sharing the mutation would put
 * both under one pending state and make "Land it" look like a move to `under_review` in flight.
 */
export function useLandTask() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    // *override_checks_reason*: land over failing checks, saying why (F605). Only checks can be
    // overridden; every other refusal still stands.
    mutationFn: ({ id, override_checks_reason }: { id: string; override_checks_reason?: string }) =>
      postJson<Task>(
        `/api/v1/projects/${projectId}/tasks/${id}/land`,
        override_checks_reason ? { override_checks_reason } : undefined,
      ),
    onSuccess: (_task, { id }) => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] })
      // The merge is the point of the action, and the note that reports it reads a different key.
      queryClient.invalidateQueries({
        queryKey: ['project', projectId, 'task', id, 'integrations'],
      })
    },
  })
}

/** Delete a task and what exists only for it (F532). 204 carries no body, so this reads none;
 *  the Hub refuses with 409 while a run bound to the task is in progress. */
export function useDeleteTask() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: async ({ id }: { id: string }) => {
      await fetchWithAuth(`/api/v1/projects/${projectId}/tasks/${id}`, { method: 'DELETE' })
    },
    onSuccess: (_void, { id }) => {
      // F824: the task is gone, so nothing may ask for it again. Invalidating the whole `tasks`
      // prefix refetched the dead task's own story while the drawer was still mounted (404, over
      // and over), and left its card on the board until the list's refetch landed. Its own keys are
      // left alone, not removed: removing a query a mounted observer holds only makes the observer
      // build it again and refetch. They are collected once the drawer lets go.
      queryClient.setQueriesData<{ tasks?: { id: string }[]; total?: number }>(
        { queryKey: ['project', projectId, 'tasks'] },
        (page) => {
          if (!page || !Array.isArray(page.tasks) || !page.tasks.some((t) => t.id === id)) return page
          return {
            ...page,
            tasks: page.tasks.filter((t) => t.id !== id),
            ...(typeof page.total === 'number' ? { total: page.total - 1 } : {}),
          }
        },
      )
      queryClient.invalidateQueries({
        queryKey: ['project', projectId, 'tasks'],
        predicate: (q) => q.queryKey[3] !== id,
      })
    },
  })
}

/** Declare that `id` depends on `dependsOn` (`POST /tasks/{id}/dependencies`). A refusal — the
 *  Hub's cycle, missing-task or self sentence — arrives as an `ApiError` the drawer reads with
 *  `readableApiError`; a repeated declaration is a 201 `duplicate`, not an error. */
export function useAddTaskDependency() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ id, dependsOn }: { id: string; dependsOn: string }) =>
      postJson<{ task_id: string; depends_on: string; outcome: string }>(
        `/api/v1/projects/${projectId}/tasks/${id}/dependencies`,
        { depends_on: dependsOn },
      ),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] }),
  })
}

/** Withdraw a declared dependency (`DELETE /tasks/{id}/dependencies/{dependsOn}`, 204). */
export function useRemoveTaskDependency() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: async ({ id, dependsOn }: { id: string; dependsOn: string }) => {
      await fetchWithAuth(`/api/v1/projects/${projectId}/tasks/${id}/dependencies/${dependsOn}`, {
        method: 'DELETE',
      })
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] }),
  })
}

/**
 * How this task's neglect should be answered.
 *
 * Separate from `useUpdateTask` because it is a different kind of act: that one moves the task
 * through its lifecycle and can be refused by the transition machine, this one records a standing
 * instruction and cannot. Sharing a mutation would put both under one pending state, so setting a
 * policy would look like a status change in flight.
 */
export function useSetDivergenceHandling() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({
      id,
      ...fields
    }: {
      id: string
      divergence_policy?: DivergencePolicy
      escalation_agent?: string | null
    }) => patchJson<Task>(`/api/v1/projects/${projectId}/tasks/${id}`, fields),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] }),
  })
}

export interface RunDivergence {
  id: string
  run_id: string
  agent: string
  task_id: string
  task_status_at_end: string
  run_exit_status: string
  policy_applied: DivergencePolicy
  outcome: 'surfaced' | 'retried' | 'escalated'
  response_run_id?: string | null
  previous_assignee?: string | null
  created_at: string
  resolved_at?: string | null
}

/** Runs that ended holding work nobody moved — including ones since picked up. */
export function useDivergences(openOnly = false) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<RunDivergence[]>({
    queryKey: ['project', projectId, 'divergences', openOnly],
    queryFn: () =>
      getJson<RunDivergence[]>(
        `/api/v1/projects/${projectId}/tasks/divergences/recent?open_only=${openOnly}`,
      ),
    enabled: isConfigured && !!projectId,
  })
}

/** The trigger message for "start work"; the title is neutralised (F409 D8) so an at-sign in it
 *  cannot expand into a file attachment. */
export function startWorkMessage(taskId: string, title: string): string {
  return `Work on task ${taskId}: ${neutraliseFileMentions(title)}`
}

/**
 * Start a run bound to a task.
 *
 * The binding is what makes the run answerable at its boundary, and it is the Hub that sets it —
 * so this is a trigger carrying `task_id`, not a task update. The task moves to in_progress by
 * itself, without the agent being asked.
 */
export function useStartWorkOnTask() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ taskId, agent, title }: { taskId: string; agent: string; title: string }) =>
      postJson<{ run_id?: string; conversation_id: string }>(
        `/api/v1/projects/${projectId}/agent/trigger`,
        {
          agent,
          message: startWorkMessage(taskId, title),
          task_id: taskId,
        },
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] })
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'agents'] })
    },
  })
}

/** The trigger message for "Review with <agent>", neutralised as `startWorkMessage` is. */
export function reviewTaskMessage(taskId: string, title: string): string {
  return `Review task ${taskId}: ${neutraliseFileMentions(title)}`
}

/**
 * Start an agent's review turn on finished work (`review_task_id`), not a work turn: the Hub staffs
 * the reviewer, moves the task to under_review, and the reviewer may decide its evidence and
 * approve (`a-hand-started-task-reaches-review-and-merge`, FR-1).
 */
export function useStartReviewOfTask() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: ({ taskId, agent, title }: { taskId: string; agent: string; title: string }) =>
      postJson<{ run_id?: string; conversation_id: string }>(
        `/api/v1/projects/${projectId}/agent/trigger`,
        {
          agent,
          message: reviewTaskMessage(taskId, title),
          review_task_id: taskId,
        },
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] })
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'agents'] })
    },
  })
}

/** `{ from_status: [reachable...] }` for the operator, as the Hub declares it. */
export type AllowedTransitions = Record<string, string[]>

/**
 * The moves the Hub will actually allow the operator on this task (`GET .../tasks/{id}/moves`): the
 * mover decision's answer for this task as it is held, narrower than the map `useAllowedTransitions`
 * reads, so a menu built from it offers nothing the Hub would refuse.
 */
export interface TaskMoves {
  task_id: string
  status: string
  moves: string[]
  /** Open agents the operator may hand a completed task to for review, never its author. */
  reviewers?: string[]
  /** The task is in no flow or loop, so it moves by hand. */
  loose?: boolean
  /** The closes the Hub will accept for this task now: `done_elsewhere`, `cancelled`. */
  closes?: CloseOutcome[]
}

export type CloseOutcome = 'done_elsewhere' | 'cancelled'

export interface CloseTasksResult {
  outcome: CloseOutcome
  commit: string | null
  closed: { id: string; readable_id?: string | null; status: string }[]
  /** A task that could not close, with the Hub's reason; the others closed anyway. */
  refused: { task: string; reason: string; code: string }[]
}

/** Close loose tasks as done elsewhere (naming a task or a commit on main) or as cancelled. */
export function useCloseTasks() {
  const queryClient = useQueryClient()
  const { selectedProjectId: projectId } = useConfigStore()
  return useMutation({
    mutationFn: (body: {
      tasks: string[]
      outcome: CloseOutcome
      by_task?: string
      commit?: string
      reason?: string
    }) => postJson<CloseTasksResult>(`/api/v1/projects/${projectId}/tasks/close`, body),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project', projectId, 'tasks'] })
    },
  })
}

export function useTaskMoves(taskId: string | null) {
  const { selectedProjectId: projectId } = useConfigStore()
  return useQuery({
    queryKey: ['project', projectId, 'tasks', taskId, 'moves'],
    queryFn: () =>
      getJson<TaskMoves>(
        `/api/v1/projects/${projectId}/tasks/${taskId}/moves`,
      ),
    enabled: !!projectId && !!taskId,
  })
}

/**
 * The transition map, fetched once for the operator rather than per task.
 *
 * The legal set depends on who is asking, so it deliberately does not ride on the task response —
 * a resource that varies by asker breaks what every cache assumes about it, this query key
 * included. And it is not per-task: forty cards in the same status have one answer, not forty.
 * See design D13 of `openspec/changes/2026-08-10-task-transition-machine`.
 *
 * Serving it from the same declaration the Hub enforces is the point. A copy of the map here would
 * drift, and the first symptom would be the card offering a move that is then refused.
 */
export function useAllowedTransitions() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<{ actor_kind: string; transitions: AllowedTransitions }>({
    queryKey: ['project', projectId, 'task-transitions'],
    queryFn: () =>
      getJson<{ actor_kind: string; transitions: AllowedTransitions }>(
        `/api/v1/projects/${projectId}/tasks/transitions/allowed`,
      ),
    enabled: isConfigured && !!projectId,
    // The map changes only when the Hub is redeployed, so refetching it per window focus is noise.
    staleTime: Infinity,
  })
}
