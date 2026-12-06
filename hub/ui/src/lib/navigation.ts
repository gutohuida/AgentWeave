import type { AgentSummary } from '@/api/agents'
import { NEW_SESSION_ID } from './constants'

/** What a destination's `conversationId` holds when the operator has deliberately asked for a new
 *  conversation — a record that does not exist yet, because a conversation is created by its first
 *  message and not by the "new" action (design.md).
 *
 *  Distinct from `null`, which means "no conversation named": that one resolves to the agent's most
 *  recent. Collapsing the two is what would make the conversation list, once it loads, silently
 *  replace the empty composer the operator just asked for. */
export const NEW_CONVERSATION_ID = NEW_SESSION_ID

export interface RailProject {
  id: string
  name: string
  agents: AgentSummary[]
}

/** `spec` is a destination again, and deliberately a *different* one from what it was.
 *
 *  It was deleted when the composer gained its Spec pill, because reaching a specification while
 *  working with an agent should not mean leaving the conversation. That is still true and the pill
 *  is still how that is done. This is the other thing: a place to go when the specification is what
 *  you are working on rather than what you are working *beside* — the document and its navigation,
 *  no conversation (operator, 2026-08-10: "just to focus on spec"). */
export const PROJECT_TABS = ['overview', 'thread', 'tasks', 'profiles', 'spec', 'vault', 'dashboards', 'needs'] as const
/** `profiles` is the Profiles index; one profile's own page is the `agent-settings` destination,
 *  shown under the same tab (FR-12, FR-13). */
export type ProjectTab = (typeof PROJECT_TABS)[number]

/** What the top bar draws, in order (leaner-navigation FR-1). Every one is a routable tab, but not
 *  every routable tab is drawn: `thread` (the Chapters view) is reached from the Overview's link,
 *  and is drawn only while it is open (`topBarTabsFor`). Activity, Jobs and Checkpoints are not
 *  destinations at all any more; their addresses resolve to new homes (`RETIRED_PROJECT_TABS`). */
export const TOP_BAR_TABS = ['overview', 'tasks', 'profiles', 'spec', 'vault', 'dashboards'] as const satisfies readonly ProjectTab[]
export type TopBarTab = (typeof TOP_BAR_TABS)[number]

/** Which top-bar tab stands for a routable tab: itself, or Overview for the Needs you page, reached
 *  from the Overview and titled on the page. The Chapters view highlights a tab of its own, because
 *  the active tab is the page's title and Chapters prints none
 *  (`every-overview-control-lands-where-you-can-act-on-it`). */
export function topBarTabFor(tab: ProjectTab): TopBarTab | 'thread' {
  return tab === 'needs' ? 'overview' : tab
}

/** The tabs the bar draws while `tab` is open: Chapters joins them, after Overview, only while it is
 *  the page shown. */
export function topBarTabsFor(tab: ProjectTab | null): readonly ProjectTab[] {
  return tab === 'thread' ? ['overview', 'thread', ...TOP_BAR_TABS.slice(1)] : TOP_BAR_TABS
}

/** What each project tab is called on screen (the top bar, and the palette's Go to group). */
export const TAB_LABELS: Record<ProjectTab, string> = {
  overview: 'Overview',
  thread: 'Chapters',
  tasks: 'Tasks',
  spec: 'Spec',
  vault: 'Vault',
  dashboards: 'Dashboards',
  profiles: 'Profiles',
  needs: 'Needs you',
}

/** Project settings' sections, in the order the side list shows them (grouped there). `general` is
 *  the Project section: General's old id, kept because that is what the route and URLs carry. */
export const ENVIRONMENT_SECTIONS = [
  'general',
  'collaboration',
  'permissions',
  'budgets',
  'instructions',
  'charters',
  'checkpoints',
  'manager',
  'checks',
  'landing',
  'worktrees',
  'jobs',
  'spec-steps',
  'traces',
  'history',
  'logs',
  'diagnostics',
] as const
export type EnvironmentSection = (typeof ENVIRONMENT_SECTIONS)[number]

/** Sections that no longer exist, and the one that holds what they held: General (`settings`),
 *  Quality and Runners all open Project, so a saved link or a toast never lands on a blank page. */
const RETIRED_ENVIRONMENT_SECTIONS: Readonly<Record<string, EnvironmentSection>> = {
  settings: 'general',
  quality: 'general',
  runners: 'general',
}

/** A section id as given by a link or a caller, resolved to one that exists; null if it names none. */
export function resolveEnvironmentSection(raw: string | null | undefined): EnvironmentSection | null {
  if (!raw) return null
  if ((ENVIRONMENT_SECTIONS as readonly string[]).includes(raw)) return raw as EnvironmentSection
  return RETIRED_ENVIRONMENT_SECTIONS[raw] ?? null
}

/** A profile's settings sections: the tabs of its page. Permissions and Checkpoints carry the names
 *  of the project sections they override. */
export const AGENT_SETTINGS_SECTIONS = ['agent', 'running', 'permissions', 'checkpoints', 'workspace', 'runs'] as const
export type AgentSettingsSection = (typeof AGENT_SETTINGS_SECTIONS)[number]

/** What each section is headed, and so what its tab on the profile's page says (FR-13). The ids
 *  stay as they were, because saved links and the settings index carry them. */
export const AGENT_SETTINGS_SECTION_LABELS: Readonly<Record<AgentSettingsSection, string>> = {
  agent: 'Profile',
  running: 'Models',
  permissions: 'Permissions',
  checkpoints: 'Checkpoints',
  workspace: 'Workspace',
  runs: 'Runs',
}

/** The seven sections the five replaced, and the one that holds what each held, so a saved link or a
 *  toast never lands on a blank page. */
const RETIRED_AGENT_SETTINGS_SECTIONS: Readonly<Record<string, AgentSettingsSection>> = {
  identity: 'agent',
  charter: 'agent',
  execution: 'running',
  interaction: 'running',
  access: 'permissions',
  context: 'checkpoints',
}

/** A section id as given by a link or a caller, resolved to one that exists; null if it names none. */
export function resolveAgentSettingsSection(raw: string | null | undefined): AgentSettingsSection | null {
  if (!raw) return null
  if ((AGENT_SETTINGS_SECTIONS as readonly string[]).includes(raw)) return raw as AgentSettingsSection
  return RETIRED_AGENT_SETTINGS_SECTIONS[raw] ?? null
}

/** The operator's own settings, for every project on this Hub. The sections are named for what the
 *  operator is trying to do: turn a sound off, switch to dark, point the app at another Hub. */
export const APP_SETTINGS_SECTIONS = ['notifications', 'appearance', 'connection'] as const
export type AppSettingsSection = (typeof APP_SETTINGS_SECTIONS)[number]
const DEFAULT_APP_SETTINGS_SECTION: AppSettingsSection = APP_SETTINGS_SECTIONS[0]

const DEFAULT_TAB: ProjectTab = 'overview'
const DEFAULT_ENVIRONMENT_SECTION: EnvironmentSection = ENVIRONMENT_SECTIONS[0]
const DEFAULT_AGENT_SETTINGS_SECTION: AgentSettingsSection = AGENT_SETTINGS_SECTIONS[0]

/** The frontend twin of the Hub's `validate_spec_path` (`hub/hub/spec_manifest.py`), kept in
 *  step by hand as that file's own twin already is.
 *
 *  It belongs here because the document arrives as an opaque URL parameter: a destination is the
 *  first thing to see it and the last thing that can refuse it before it becomes a fetch. */
const SPEC_PATH_MAX_LENGTH = 255
// eslint-disable-next-line no-control-regex -- deliberately matches control characters, mirroring validate_spec_path server-side
const SPEC_PATH_CONTROL_CHARS = /[\x00-\x1f\x7f]/

export function isSpecDocumentPath(value: string): boolean {
  if (!value || value.length > SPEC_PATH_MAX_LENGTH) return false
  // Percent-encoding is never used by manifest paths, and allowing it here would let an encoded
  // traversal segment past the checks below — `specBridge`'s link resolution refuses it likewise.
  if (value.includes('\\') || value.includes('%')) return false
  if (value !== value.toLowerCase()) return false
  if (!value.startsWith('spec/') || !value.endsWith('.json') || value === 'spec/index.json') return false
  return value
    .split('/')
    .every(
      (segment) =>
        segment.length > 0 && !segment.startsWith('.') && !SPEC_PATH_CONTROL_CHARS.test(segment),
    )
}

/** An illegal or absent value is *no document*, never an error: someone arriving on a mangled
 *  link should land in the conversation, not on a dead end. */
export function parseSpecDocument(value: string | null | undefined): string | null {
  return typeof value === 'string' && isSpecDocumentPath(value) ? value : null
}

export type WorkspaceDestination =
  // `document` is carried on the Spec tab for the same reason the conversation carries one: which
  // document is open is part of where you are, so it survives a reload and can be linked to.
  //
  // `anchor` is the requirement fragment a cross-tab click (a task's requirement chip) arrived
  // with — `design.md` D7. It only ever accompanies a `document`, but is not narrowed to the spec
  // tab in the type for the same reason `document` is not: `projectDestination` is the one place
  // that decides when either survives.
  | {
      kind: 'project'
      projectId: string
      tab: ProjectTab
      document?: string | null
      anchor?: string | null
      // The Spec tab's evidence view (slice evidence-browser), and what it is focused on: a task id
      // (`task-...`) or a requirement's durable id (`spreq-...`; a bare `FR-4` still works, but
      // repeats in every document). Linkable, so every mention of evidence opens the pieces it means.
      // `requirement` (slice requirement-story) is one requirement's story: `document` names its
      // document and `focus` its `FR-n`, the pair the requirement's detail route resolves.
      view?: 'evidence' | 'requirement' | 'build' | null
      focus?: string | null
      // The build view (`view: 'build'`, `focus` the build's id): the task expanded, the run whose
      // trace is open and the task filter — a copied address reopens the same view.
      buildTask?: string | null
      buildRun?: string | null
      buildFilter?: 'needs-you' | null
      // The Thread tab's address (FR-10): the knot to bring into view with its ancestors open.
      knot?: string | null
      // The Vault tab's Lessons filter and the state it shows (`lessons-are-items-with-a-trigger-
      // scope-and-life-cycle` D10, P8): URL `view=lessons`, and `state` unless it is every state.
      vaultLessons?: VaultLessonFilter | null
    }
  // `setting` scrolls to one setting's row. `focus` is the item the section opens (URL `focus`):
  // in Jobs a job id, opened expanded; in Traces a comma-separated list of the runs requested.
  | {
      kind: 'project'
      projectId: string
      tab: 'environment'
      environmentSection: EnvironmentSection
      setting?: string
      focus?: string
      // Settings › Manager: the manager run whose detail it opens (URL `run`).
      run?: string
    }
  // `agent` is null only on the new-conversation surface reached from the recency view, where
  // no agent is implied by where the operator started — that surface asks for one.
  //
  // `document` is the specification document open *beside* this conversation. It lives in the
  // destination rather than in component state so any conversation can open one, and so a reload
  // restores what the operator was looking at — the same property the conversation itself has.
  | {
      kind: 'conversation'
      projectId: string
      agent: string | null
      conversationId: string | null
      document: string | null
      // The checkpoint to open in the thread's Checkpoints panel tab (URL `checkpoint`), or
      // `THREAD_CHECKPOINTS_LIST` for the tab on its list. Consumed once by the conversation view,
      // which then drops it from the address.
      checkpoint?: string | null
    }
  // A checkpoint address whose thread is not in it (`tab=checkpoints&checkpoint=X`, or a
  // `ckptConversation` with no agent): the app looks the owner up, then replaces this with the
  // conversation destination, or the Overview and a toast if the lookup fails (design D2).
  | { kind: 'checkpoint-lookup'; projectId: string; checkpoint: string | null; conversation: string | null }
  // One profile's own page under the Profiles tab, open at one of its settings sections (FR-13).
  // Its own kind rather than an `ENVIRONMENT_SECTIONS` entry: those address a project and carry no
  // subject, so they cannot say *which* profile is open. `agent` is non-null by construction.
  | { kind: 'agent-settings'; projectId: string; agent: string; section: AgentSettingsSection; setting?: string }
  // The operator's own settings. `projectId` is the project the operator came from, kept so the rail
  // and the way back still know where they were; it is null with no project open, which is the
  // point of this being a destination of its own (the app has no other settings entry there).
  | { kind: 'app-settings'; projectId: string | null; section: AppSettingsSection; setting?: string }
  | { kind: 'zero' }

/** A project destination that is one of the tabs (not the project's configuration). */
export type ProjectTabDestination = Exclude<
  Extract<WorkspaceDestination, { kind: 'project' }>,
  { tab: 'environment' }
>

/** Collection-shaped from day one, even while one authenticated project is visible. */
export function buildRailProjects(
  project: { id: string; name: string } | null,
  agents: AgentSummary[],
): RailProject[] {
  return project ? [{ ...project, agents }] : []
}

export function projectDestination(
  projectId: string,
  tab: ProjectTab = DEFAULT_TAB,
  document: string | null = null,
  anchor: string | null = null,
): Extract<WorkspaceDestination, { kind: 'project' }> {
  const parsed = parseSpecDocument(document)
  // Only the Spec tab has anywhere to put one; carrying it on Tasks would be a field nothing reads.
  if (!parsed || tab !== 'spec') return { kind: 'project', projectId, tab }
  // An anchor with no document to scroll it in is not carried either — the same reasoning as
  // `document` itself one line up.
  return anchor
    ? { kind: 'project', projectId, tab, document: parsed, anchor }
    : { kind: 'project', projectId, tab, document: parsed }
}

/** The Thread tab, optionally at one knot's address. A knot address is opaque to the app: the Hub
 *  gave it out and resolves it, so only its length and control characters are checked here. */
export function threadDestination(
  projectId: string,
  knot: string | null = null,
): Extract<WorkspaceDestination, { kind: 'project' }> {
  // eslint-disable-next-line no-control-regex -- deliberately matches control characters
  const cleaned = knot && knot.length <= 300 && !/[\x00-\x1f\x7f]/.test(knot) ? knot : null
  return cleaned
    ? { kind: 'project', projectId, tab: 'thread', knot: cleaned }
    : { kind: 'project', projectId, tab: 'thread' }
}

/** The Vault tab's Lessons filter: every state, or one of a lesson's four. */
export const VAULT_LESSON_FILTERS = ['all', 'candidate', 'promoted', 'rejected', 'retired'] as const
export type VaultLessonFilter = (typeof VAULT_LESSON_FILTERS)[number]

/** The Vault tab, optionally on its Lessons filter at one state. An unknown state opens every one. */
export function vaultDestination(
  projectId: string,
  lessons: string | null = null,
): Extract<WorkspaceDestination, { kind: 'project' }> {
  if (lessons === null) return { kind: 'project', projectId, tab: 'vault' }
  const filter = (VAULT_LESSON_FILTERS as readonly string[]).includes(lessons) ? (lessons as VaultLessonFilter) : 'all'
  return { kind: 'project', projectId, tab: 'vault', vaultLessons: filter }
}

const CHECKPOINT_TOKEN = /^[A-Za-z0-9_.:@ -]{1,80}$/

/** A conversation destination's `checkpoint` when it asks for the Checkpoints panel tab on its
 *  list rather than on one checkpoint. Checkpoint ids are `ckpt-...`, so it names none. */
export const THREAD_CHECKPOINTS_LIST = 'all'

export interface CheckpointsAddress {
  checkpoint?: string | null
  agent?: string | null
  trigger?: string | null
  conversation?: string | null
}

/** Where an address into the retired Checkpoints tab now lands (FR-2, design D2): one checkpoint
 *  opens in its thread's side panel and a conversation's list likewise, both through a lookup of
 *  the owner; an agent alone opens that profile's checkpoint list. With nothing named there is no
 *  project-wide list any more, so it opens the project's Checkpoints settings. A value that does
 *  not parse is dropped, never an error. */
export function checkpointsDestination(projectId: string, address: CheckpointsAddress = {}): WorkspaceDestination {
  const clean = (value: string | null | undefined) => (value && CHECKPOINT_TOKEN.test(value) ? value : null)
  const checkpoint = clean(address.checkpoint)
  const conversation = clean(address.conversation)
  const agent = clean(address.agent)
  if (checkpoint || conversation) {
    return { kind: 'checkpoint-lookup', projectId, checkpoint, conversation: checkpoint ? null : conversation }
  }
  if (agent) return agentSettingsDestination(projectId, agent, 'checkpoints')
  return environmentDestination(projectId, 'checkpoints')
}

/** A thread with its Checkpoints panel tab open, on one checkpoint or on its list. */
export function threadCheckpointsDestination(
  projectId: string,
  agent: string,
  conversationId: string,
  checkpoint: string = THREAD_CHECKPOINTS_LIST,
): Extract<WorkspaceDestination, { kind: 'conversation' }> {
  return { ...agentDestination(projectId, agent, conversationId), checkpoint }
}

/** Activity's views, and the Project settings section each now lives in. */
const ACTIVITY_VIEW_HOMES: Readonly<Record<string, EnvironmentSection>> = {
  ledger: 'budgets',
  activity: 'budgets',
  logs: 'logs',
  traces: 'traces',
}

/** Tabs that no longer exist, and how an address naming one resolves to its new home (FR-2,
 *  design D2), beside `RETIRED_ENVIRONMENT_SECTIONS`. Every caller (a URL, a toast, the palette)
 *  goes through `projectAddress`, so a saved link never opens a blank or unknown page. */
const RETIRED_PROJECT_TABS: Readonly<Record<string, (projectId: string, params: URLSearchParams) => WorkspaceDestination>> = {
  activity: (projectId, params) =>
    environmentDestination(projectId, ACTIVITY_VIEW_HOMES[params.get('view') ?? ''] ?? 'budgets'),
  ledger: (projectId) => environmentDestination(projectId, 'budgets'),
  logs: (projectId) => environmentDestination(projectId, 'logs'),
  traces: (projectId, params) => environmentDestination(projectId, 'traces', null, params.get('focus')),
  jobs: (projectId, params) => environmentDestination(projectId, 'jobs', null, params.get('focus')),
  checkpoints: (projectId, params) =>
    checkpointsDestination(projectId, {
      checkpoint: params.get('checkpoint'),
      agent: params.get('ckptAgent'),
      trigger: params.get('ckptTrigger'),
      conversation: params.get('ckptConversation'),
    }),
}

/** What the command palette's Go to group offers: the top bar's tabs, Chapters, and the retired
 *  tabs by their old names, each opening where it now lives. */
export const GO_TO_NAMES = [...TOP_BAR_TABS, 'thread', 'jobs', 'logs', 'traces', 'activity'] as const
export type GoToName = (typeof GO_TO_NAMES)[number]
export const GO_TO_LABELS: Readonly<Record<GoToName, string>> = {
  ...TAB_LABELS,
  jobs: 'Jobs',
  logs: 'Logs',
  traces: 'Traces',
  activity: 'Ledger',
}

/** A project address by tab name, current or retired: the one resolver behind `parseDestination`,
 *  the palette and every caller that names a tab as a string. An unknown name opens the Overview. */
export function projectAddress(
  projectId: string,
  name: string | null | undefined,
  params: URLSearchParams = new URLSearchParams(),
): WorkspaceDestination {
  const retired = name ? RETIRED_PROJECT_TABS[name] : undefined
  if (retired) return retired(projectId, params)
  const tab: ProjectTab = (PROJECT_TABS as readonly string[]).includes(name ?? '') ? (name as ProjectTab) : DEFAULT_TAB
  if (tab === 'thread') return threadDestination(projectId, params.get('knot'))
  if (tab === 'vault') return vaultDestination(projectId, params.get('view') === 'lessons' ? (params.get('state') ?? 'all') : null)
  return projectDestination(projectId, tab, parseSpecDocument(params.get('document')), params.get('anchor'))
}

/** The Spec tab's evidence view, optionally focused on a task id or a requirement identifier. */
export function evidenceDestination(
  projectId: string,
  focus: string | null = null,
): Extract<WorkspaceDestination, { kind: 'project' }> {
  const cleaned = focus && /^[A-Za-z0-9_.:-]{1,80}$/.test(focus) ? focus : null
  return cleaned
    ? { kind: 'project', projectId, tab: 'spec', view: 'evidence', focus: cleaned }
    : { kind: 'project', projectId, tab: 'spec', view: 'evidence' }
}

const BUILD_TOKEN = /^[A-Za-z0-9_.:-]{1,80}$/

export interface BuildViewAddress {
  task?: string | null
  run?: string | null
  filter?: 'all' | 'needs-you' | null
}

/** One build's view: the build, optionally with a task expanded and a run's trace open. A value that
 *  does not parse is dropped; a build id that does not parse lands on the Spec tab. */
export function buildDestination(
  projectId: string,
  buildId: string | null,
  address: BuildViewAddress = {},
): Extract<WorkspaceDestination, { kind: 'project' }> {
  if (!buildId || !BUILD_TOKEN.test(buildId)) return { kind: 'project', projectId, tab: 'spec' }
  const destination: Extract<WorkspaceDestination, { kind: 'project' }> = {
    kind: 'project',
    projectId,
    tab: 'spec',
    view: 'build',
    focus: buildId,
  }
  // eslint-disable-next-line no-control-regex -- deliberately matches control characters
  const clean = (v: string | null | undefined) => (v && v.length <= 200 && !/[\x00-\x1f\x7f]/.test(v) ? v : null)
  const task = clean(address.task)
  const run = clean(address.run)
  if (task) destination.buildTask = task
  if (run) destination.buildRun = run
  if (address.filter === 'needs-you') destination.buildFilter = 'needs-you'
  return destination
}

/** A build view's address as a link, for an anchor's `href`: a copied or new-window address opens
 *  the same build, task and trace. */
export function buildHref(projectId: string, buildId: string, task?: string | null, run?: string | null): string {
  return `${window.location.pathname}${serializeDestination(buildDestination(projectId, buildId, { task, run }))}`
}

/** One requirement's story: how its wording changed and what proved it (slice requirement-story).
 *  A path or identifier that does not parse lands on the document instead, never a dead end. */
export function requirementDestination(
  projectId: string,
  document: string | null,
  identifier: string | null,
): Extract<WorkspaceDestination, { kind: 'project' }> {
  const parsed = parseSpecDocument(document)
  const cleaned = identifier && /^[A-Za-z0-9_.:-]{1,80}$/.test(identifier) ? identifier : null
  if (!parsed || !cleaned) return projectDestination(projectId, 'spec', parsed)
  return { kind: 'project', projectId, tab: 'spec', view: 'requirement', document: parsed, focus: cleaned }
}

/** Navigate from anywhere: push the destination's URL and announce it the way Back does, so the
 *  one `useWorkspaceNavigation` that owns the destination picks it up (no callback threading). */
export function goTo(destination: WorkspaceDestination): void {
  window.history.pushState(null, '', `${window.location.pathname}${serializeDestination(destination)}`)
  window.dispatchEvent(new PopStateEvent('popstate'))
}

export function environmentDestination(
  projectId: string,
  section: EnvironmentSection = DEFAULT_ENVIRONMENT_SECTION,
  /** The row to land on: its label. Part of the location, so a reload or Back returns to it. */
  setting?: string | null,
  /** The item the section opens: a job id in Jobs, a comma-separated run list in Traces. */
  focus?: string | null,
  /** Settings › Manager: the run whose detail it opens, a `mrun-…` or a mender's `run-…` id. */
  run?: string | null,
): Extract<WorkspaceDestination, { kind: 'project' }> {
  const cleanFocus = focus && ENVIRONMENT_FOCUS.test(focus) ? focus : null
  const cleanRun = run && MANAGER_RUN_ID.test(run) ? run : null
  return {
    kind: 'project',
    projectId,
    tab: 'environment',
    environmentSection: resolveEnvironmentSection(section) ?? DEFAULT_ENVIRONMENT_SECTION,
    ...(setting ? { setting } : {}),
    ...(cleanFocus ? { focus: cleanFocus } : {}),
    ...(cleanRun ? { run: cleanRun } : {}),
  }
}

const MANAGER_RUN_ID = /^[A-Za-z0-9_-]{1,80}$/

/** A manager run's detail in Settings › Manager (`background-manager-work-you-can-see`). */
export function managerRunDestination(projectId: string, runId: string): Extract<WorkspaceDestination, { kind: 'project' }> {
  return environmentDestination(projectId, 'manager', null, null, runId)
}

const ENVIRONMENT_FOCUS = /^[A-Za-z0-9_.:,-]{1,2000}$/

/** `document` defaults to null: a conversation owns its document (the Hub holds it), so changing
 *  conversation carries nothing across. Only opening a document, and the specification entry
 *  points, pass one explicitly. */
export function agentDestination(
  projectId: string,
  agent: string,
  conversationId: string | null = null,
  document: string | null = null,
): Extract<WorkspaceDestination, { kind: 'conversation' }> {
  return { kind: 'conversation', projectId, agent, conversationId, document: parseSpecDocument(document) }
}

/** Open, change, or close the document beside a conversation without disturbing anything else
 *  about where the operator is. `null` closes it. */
export function withDocument(
  destination: Extract<WorkspaceDestination, { kind: 'conversation' }>,
  document: string | null,
): Extract<WorkspaceDestination, { kind: 'conversation' }> {
  return { ...destination, document: parseSpecDocument(document) }
}

export function agentSettingsDestination(
  projectId: string,
  agent: string,
  section: AgentSettingsSection = DEFAULT_AGENT_SETTINGS_SECTION,
  setting?: string | null,
): Extract<WorkspaceDestination, { kind: 'agent-settings' }> {
  return { kind: 'agent-settings', projectId, agent, section, ...(setting ? { setting } : {}) }
}

/** A profile's page as a link, for an anchor's `href`: a copied or new-window address opens the
 *  same profile at the same section. */
export function profileHref(projectId: string, agent: string, section?: AgentSettingsSection): string {
  return `${window.location.pathname}${serializeDestination(agentSettingsDestination(projectId, agent, section))}`
}

export function appSettingsDestination(
  projectId: string | null,
  section: AppSettingsSection = DEFAULT_APP_SETTINGS_SECTION,
  setting?: string | null,
): Extract<WorkspaceDestination, { kind: 'app-settings' }> {
  return { kind: 'app-settings', projectId, section, ...(setting ? { setting } : {}) }
}

/** The project a destination belongs to, or null when it belongs to none (the zero state, and App
 *  settings opened with no project). */
export function destinationProjectId(destination: WorkspaceDestination): string | null {
  return destination.kind === 'zero' ? null : destination.projectId
}

/** The composer-primary surface for a conversation that does not exist yet.
 *
 * `agent` is null when the operator started from the recency view: no agent is implied there, so
 * the surface requires one to be chosen before the first message can be sent. */
export function newConversationDestination(
  projectId: string,
  agent: string | null = null,
  document: string | null = null,
): Extract<WorkspaceDestination, { kind: 'conversation' }> {
  return {
    kind: 'conversation',
    projectId,
    agent,
    conversationId: NEW_CONVERSATION_ID,
    document: parseSpecDocument(document),
  }
}

export function isNewConversationDestination(destination: WorkspaceDestination): boolean {
  return destination.kind === 'conversation' && destination.conversationId === NEW_CONVERSATION_ID
}

export interface SelectableConversation {
  id: string
  agent: string
}

/** Which conversation a destination actually opens.
 *
 * `AgentOutputPanel` used to answer this itself: it held `selectedConversationId`, seeded it from
 * the destination, auto-selected `conversations[0]` once the list loaded, and reported changes back
 * upward — two sources of truth kept in step by effects.
 *
 * The auto-select is not deleted along with that state; it is what makes activating an agent open
 * something. It moves here, where it can also be made *not* to fire for the new-conversation
 * surface — otherwise the operator's empty composer is replaced by their most recent thread the
 * moment the conversation list resolves.
 *
 * `conversations` must already be ordered most recent activity first; the project listing endpoint
 * orders it, and re-sorting here would put the destination and the rail out of step. */
export function resolveConversationSelection(
  destination: WorkspaceDestination,
  conversations: SelectableConversation[],
): string | null {
  if (destination.kind !== 'conversation') return null
  if (destination.conversationId === NEW_CONVERSATION_ID) return null
  if (destination.conversationId) return destination.conversationId
  return conversations.find((conversation) => conversation.agent === destination.agent)?.id ?? null
}

/** Returns true when the destination has entered an area with its own
 *  navigation (configuration). The Sidebar derives its section mode from
 *  this; the destination itself still uses `tab: 'environment'` so deep
 *  links continue to resolve. */
export function isConfigurationDestination(
  destination: WorkspaceDestination,
): destination is Extract<WorkspaceDestination, { kind: 'project'; tab: 'environment' }> {
  return destination.kind === 'project' && destination.tab === 'environment'
}

/** The agent-scoped counterpart. Kept separate from `isConfigurationDestination` rather than
 *  widened into it: that one is a type guard onto the environment shape, and callers narrow on it
 *  to read `environmentSection`. */
export function isAgentSettingsDestination(
  destination: WorkspaceDestination,
): destination is Extract<WorkspaceDestination, { kind: 'agent-settings' }> {
  return destination.kind === 'agent-settings'
}

/** The Spec screen, which takes the rail over for its own navigation the way configuration does.
 *
 *  A screen that needs navigation uses the rail rather than growing a second one beside it
 *  (operator: "two navigations are weird"). Kept as its own predicate rather than folded into
 *  `isSectionedDestination`: that one is a type guard callers narrow on to read a section, and
 *  this destination has no section. */
export function isSpecDestination(
  destination: WorkspaceDestination,
): destination is {
  kind: 'project'
  projectId: string
  tab: 'spec'
  document?: string | null
  anchor?: string | null
  view?: 'evidence' | null
  focus?: string | null
} {
  return destination.kind === 'project' && destination.tab === 'spec'
}

/** Serializes a destination into a URL search string (including the leading
 *  `?`, or `''` for the zero-project state). No provider session identifier is
 *  ever part of this shape — only AgentWeave's own project/agent/conversation
 *  identity. */
export function serializeDestination(destination: WorkspaceDestination): string {
  if (destination.kind === 'zero') return ''
  const params = new URLSearchParams()
  if (destination.kind === 'app-settings') {
    if (destination.projectId) params.set('project', destination.projectId)
    params.set('appSettings', destination.section)
    if (destination.setting) params.set('setting', destination.setting)
    return `?${params.toString()}`
  }
  params.set('project', destination.projectId)
  if (destination.kind === 'agent-settings') {
    params.set('tab', 'profiles')
    params.set('profile', destination.agent)
    if (destination.section !== DEFAULT_AGENT_SETTINGS_SECTION) params.set('section', destination.section)
    if (destination.setting) params.set('setting', destination.setting)
    return `?${params.toString()}`
  }
  if (destination.kind === 'conversation') {
    if (destination.agent) params.set('agent', destination.agent)
    if (destination.conversationId) params.set('conversation', destination.conversationId)
    // Re-checked on the way out as well as on the way in: a destination is constructed in more
    // places than it is parsed, and an illegal path must never reach the URL to be pasted on.
    if (destination.document && isSpecDocumentPath(destination.document)) {
      params.set('document', destination.document)
    }
    if (destination.checkpoint) params.set('checkpoint', destination.checkpoint)
    return `?${params.toString()}`
  }
  if (destination.kind === 'checkpoint-lookup') {
    // Written as the retired address it stands for, so a reload looks the owner up again.
    params.set('tab', 'checkpoints')
    if (destination.checkpoint) params.set('checkpoint', destination.checkpoint)
    else if (destination.conversation) params.set('ckptConversation', destination.conversation)
    return `?${params.toString()}`
  }
  params.set('tab', destination.tab)
  if (destination.tab === 'environment') {
    params.set('section', destination.environmentSection ?? DEFAULT_ENVIRONMENT_SECTION)
    if (destination.setting) params.set('setting', destination.setting)
    if (destination.focus) params.set('focus', destination.focus)
    if (destination.run) params.set('run', destination.run)
  }
  if (destination.tab === 'vault' && destination.vaultLessons) {
    params.set('view', 'lessons')
    if (destination.vaultLessons !== 'all') params.set('state', destination.vaultLessons)
    return `?${params.toString()}`
  }
  if (destination.tab === 'thread' && destination.knot) {
    params.set('knot', destination.knot)
    return `?${params.toString()}`
  }
  if (destination.tab === 'spec' && destination.view === 'evidence') {
    params.set('view', 'evidence')
    if (destination.focus) params.set('focus', destination.focus)
    return `?${params.toString()}`
  }
  if (destination.tab === 'spec' && destination.view === 'build' && destination.focus) {
    params.set('view', 'build')
    params.set('focus', destination.focus)
    if (destination.buildTask) params.set('task', destination.buildTask)
    if (destination.buildRun) params.set('run', destination.buildRun)
    if (destination.buildFilter) params.set('filter', destination.buildFilter)
    return `?${params.toString()}`
  }
  if (
    destination.tab === 'spec' &&
    destination.view === 'requirement' &&
    destination.document &&
    isSpecDocumentPath(destination.document) &&
    destination.focus
  ) {
    params.set('view', 'requirement')
    params.set('document', destination.document)
    params.set('focus', destination.focus)
    return `?${params.toString()}`
  }
  if (destination.tab === 'spec' && destination.document && isSpecDocumentPath(destination.document)) {
    params.set('document', destination.document)
    if (destination.anchor) params.set('anchor', destination.anchor)
  }
  return `?${params.toString()}`
}

/** Parses a URL search string into a requested destination, or `null` when no
 *  project is named at all (the zero-project / unspecified case). Unknown or
 *  missing tab/section values are coerced to their defaults; validating the
 *  project ID itself against the registered collection is `resolveDestination`'s
 *  job, not this function's — parsing must not require knowing what projects
 *  exist. */
export function parseDestination(search: string): WorkspaceDestination | null {
  const params = new URLSearchParams(search)
  const projectId = params.get('project')
  // App settings need no project: they are the one destination a bare address can name.
  const rawAppSection = params.get('appSettings')
  if (rawAppSection !== null) {
    const section: AppSettingsSection = (APP_SETTINGS_SECTIONS as readonly string[]).includes(rawAppSection)
      ? (rawAppSection as AppSettingsSection)
      : DEFAULT_APP_SETTINGS_SECTION
    return appSettingsDestination(projectId || null, section, params.get('setting'))
  }
  if (!projectId) return null

  const agent = params.get('agent')
  const conversation = params.get('conversation')

  // A profile's page (FR-13): the Profiles tab naming one profile, at one section.
  const rawTab = params.get('tab')
  const profile = params.get('profile')
  if (rawTab === 'profiles' && profile) {
    const section = resolveAgentSettingsSection(params.get('section')) ?? DEFAULT_AGENT_SETTINGS_SECTION
    return agentSettingsDestination(projectId, profile, section, params.get('setting'))
  }

  // The address the retired settings screen had, kept so a saved link opens the profile's page.
  // Checked *before* the conversation branch, and deliberately so: that branch claims any URL
  // carrying an `agent`, so testing it first would resolve every settings link to a chat.
  // `settings` without an `agent` is not a destination — there is no agent to configure — so it
  // falls through rather than being coerced to one.
  const rawSettingsSection = params.get('settings')
  if (agent && rawSettingsSection !== null) {
    const section = resolveAgentSettingsSection(rawSettingsSection) ?? DEFAULT_AGENT_SETTINGS_SECTION
    return agentSettingsDestination(projectId, agent, section, params.get('setting'))
  }

  // The agentless new-conversation surface has no `agent` to key on, so the sentinel is what
  // identifies it — otherwise a reload there would land on the project overview.
  if (agent || conversation === NEW_CONVERSATION_ID) {
    const destination: Extract<WorkspaceDestination, { kind: 'conversation' }> = {
      kind: 'conversation',
      projectId,
      agent,
      conversationId: conversation,
      // An illegal path resolves to "no document", never to an error page.
      document: parseSpecDocument(params.get('document')),
    }
    const checkpoint = params.get('checkpoint')
    if (checkpoint && CHECKPOINT_TOKEN.test(checkpoint)) destination.checkpoint = checkpoint
    return destination
  }

  if (rawTab === 'environment') {
    const rawSection = params.get('section')
    return environmentDestination(
      projectId,
      resolveEnvironmentSection(rawSection) ?? DEFAULT_ENVIRONMENT_SECTION,
      params.get('setting'),
      params.get('focus'),
      params.get('run'),
    )
  }
  // Every tab but Spec's views, retired tabs included, resolves in one place.
  if (rawTab !== 'spec') return projectAddress(projectId, rawTab, params)
  const tab = rawTab
  if (tab === 'spec' && params.get('view') === 'evidence') {
    return evidenceDestination(projectId, params.get('focus'))
  }
  if (tab === 'spec' && params.get('view') === 'build') {
    return buildDestination(projectId, params.get('focus'), {
      task: params.get('task'),
      run: params.get('run'),
      filter: params.get('filter') === 'needs-you' ? 'needs-you' : null,
    })
  }
  if (tab === 'spec' && params.get('view') === 'requirement') {
    return requirementDestination(projectId, params.get('document'), params.get('focus'))
  }
  return projectDestination(projectId, tab, parseSpecDocument(params.get('document')), params.get('anchor'))
}

export interface ResolveDestinationOptions {
  /** `null` means the project collection has not finished loading yet — a
   * requested project ID is trusted provisionally rather than treated as
   * unknown, so the URL doesn't flicker to a fallback before the real
   * collection arrives. */
  availableProjectIds: string[] | null
  lastOpenedProjectId: string | null
}

/** Applies design.md's fallback order: keep a requested destination whose
 * project is registered, else the last-opened available project, else the
 * first available project, else the zero-project state. */
export function resolveDestination(
  requested: WorkspaceDestination | null,
  { availableProjectIds, lastOpenedProjectId }: ResolveDestinationOptions,
): WorkspaceDestination {
  if (requested && requested.kind === 'app-settings') {
    // Never replaced by another destination: it works with no project. The project it names is kept
    // while it is registered; one it does not name (a bare address) or that is gone falls back to the
    // last-opened project, so the way back still has somewhere to go.
    const registered = (id: string | null): id is string =>
      id !== null && (availableProjectIds === null || availableProjectIds.includes(id))
    const projectId = registered(requested.projectId)
      ? requested.projectId
      : registered(lastOpenedProjectId)
        ? lastOpenedProjectId
        : null
    return projectId === requested.projectId ? requested : { ...requested, projectId }
  }
  if (requested && requested.kind !== 'zero') {
    if (availableProjectIds === null || availableProjectIds.includes(requested.projectId)) {
      return requested
    }
  }
  if (availableProjectIds === null) {
    return lastOpenedProjectId ? projectDestination(lastOpenedProjectId) : { kind: 'zero' }
  }
  if (lastOpenedProjectId && availableProjectIds.includes(lastOpenedProjectId)) {
    return projectDestination(lastOpenedProjectId)
  }
  if (availableProjectIds.length > 0) {
    return projectDestination(availableProjectIds[0])
  }
  return { kind: 'zero' }
}

/** Open a conversation by address, as a link would: the app reads where it is from the address. A
 *  document opens with it only when the conversation's own is named (the Hub holds the rest). */
export function openConversationAt(projectId: string, agent: string, conversationId: string, document?: string | null) {
  window.history.pushState(null, '', serializeDestination(agentDestination(projectId, agent, conversationId, document)))
  window.dispatchEvent(new PopStateEvent('popstate'))
}
