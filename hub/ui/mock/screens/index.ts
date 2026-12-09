import * as React from 'react'
import type { MockRoute, ScreenProps } from '../routes'

type ScreenComponent = React.ComponentType<ScreenProps>

const Gallery = React.lazy(() => import('./Gallery'))
const TaskRedesign = React.lazy(() => import('./TaskRedesign'))
const Overview = React.lazy(() => import('./Overview'))
const OverviewNext = React.lazy(() => import('./OverviewNext'))
const OverviewBriefing = React.lazy(() => import('./OverviewBriefing'))
const OverviewLanes = React.lazy(() => import('./OverviewLanes'))
const OverviewLive = React.lazy(() => import('./OverviewLive'))
const Needs = React.lazy(() => import('./Needs'))
const Tasks = React.lazy(() => import('./Tasks'))
const Spec = React.lazy(() => import('./Spec'))
const SpecProcess = React.lazy(() => import('./SpecProcess'))
const Vault = React.lazy(() => import('./Vault'))
const Dashboards = React.lazy(() => import('./Dashboards'))
const Jobs = React.lazy(() => import('./Jobs'))
const Activity = React.lazy(() => import('./Activity'))
const Conversation = React.lazy(() => import('./Conversation'))
const Settings = React.lazy(() => import('./Settings'))
const AgentSettings = React.lazy(() => import('./AgentSettings'))
const AppSettings = React.lazy(() => import('./AppSettings'))
const Thread = React.lazy(() => import('./Thread'))
const Traces = React.lazy(() => import('./Traces'))
const Checkpoints = React.lazy(() => import('./Checkpoints'))
const ConversationTrace = React.lazy(() => import('./ConversationTrace'))
const TaskThreads = React.lazy(() => import('./TaskThreads'))
const Roadmap = React.lazy(() => import('./Roadmap'))
const SpecHome = React.lazy(() => import('./SpecHome'))
const SpecThreadUi = React.lazy(() => import('./SpecThreadUi'))
const PreMortem = React.lazy(() => import('./PreMortem'))
const SettingsProposals = React.lazy(() => import('./SettingsProposals'))
const FirstRunPolish = React.lazy(() => import('./FirstRunPolish'))
const UiPolish = React.lazy(() => import('./UiPolish'))
const TaskStages = React.lazy(() => import('./TaskStages'))
const BuildView = React.lazy(() => import('./BuildView'))
const BuildSummaries = React.lazy(() => import('./BuildSummaries'))
const ProfilePools = React.lazy(() => import('./ProfilePools'))
const Profiles = React.lazy(() => import('./Profiles'))
const SpendUnits = React.lazy(() => import('./SpendUnits'))
const OpenCodeRunner = React.lazy(() => import('./OpenCodeRunner'))

export function screenFor(route: MockRoute): ScreenComponent {
  switch (route.kind) {
    case 'gallery':
      return Gallery
    case 'task-redesign':
      return TaskRedesign
    case 'task-threads':
      return TaskThreads
    case 'roadmap':
      return Roadmap
    case 'spec-home':
      return SpecHome
    case 'spec-thread-ui':
      return SpecThreadUi
    case 'pre-mortem':
      return PreMortem
    case 'settings-proposals':
      return SettingsProposals
    case 'spec-process':
      return SpecProcess
    case 'first-run-polish':
      return FirstRunPolish
    case 'ui-polish':
      return UiPolish
    case 'task-stages':
      return TaskStages
    case 'overview-next':
      return OverviewNext
    case 'overview-briefing':
      return OverviewBriefing
    case 'overview-lanes':
      return OverviewLanes
    case 'overview-live':
      return OverviewLive
    case 'thread':
      return Thread
    case 'traces':
      return Traces
    case 'conversation-trace':
      return ConversationTrace
    case 'build':
      return BuildView
    case 'build-summaries':
      return BuildSummaries
    case 'profile-pools':
      return ProfilePools
    case 'spend-units':
      return SpendUnits
    case 'opencode-runner':
      return OpenCodeRunner
    case 'conversation':
      return Conversation
    case 'settings':
      return Settings
    case 'agent-settings':
      return AgentSettings
    case 'app-settings':
      return AppSettings
    case 'tab':
      return { overview: Overview, tasks: Tasks, spec: Spec, vault: Vault, jobs: Jobs, activity: Activity, dashboards: Dashboards, thread: Thread, checkpoints: Checkpoints, profiles: Profiles, needs: Needs }[route.tab]
  }
}

/** The screens the mock bar lists, in review order. */
export const SCREENS: Array<{ id: string; label: string; route: MockRoute }> = [
  { id: 'gallery', label: 'Primitives & motion', route: { kind: 'gallery' } },
  { id: 'overview', label: 'Overview', route: { kind: 'tab', tab: 'overview' } },
  { id: 'overview-next', label: 'Overview, redrawn as a dashboard', route: { kind: 'overview-next', state: 'busy' } },
  { id: 'overview-next-quiet', label: 'Overview, redrawn: quiet', route: { kind: 'overview-next', state: 'quiet' } },
  { id: 'overview-next-trouble', label: 'Overview, redrawn: trouble', route: { kind: 'overview-next', state: 'trouble' } },
  { id: 'overview-briefing', label: 'Overview B, a morning briefing', route: { kind: 'overview-briefing', state: 'busy' } },
  { id: 'overview-briefing-quiet', label: 'Overview B, briefing: quiet', route: { kind: 'overview-briefing', state: 'quiet' } },
  { id: 'overview-live', label: 'Overview, live: tabs and the wired Dashboard', route: { kind: 'overview-live', state: 'busy' } },
  { id: 'overview-live-quiet', label: 'Overview, live: quiet', route: { kind: 'overview-live', state: 'quiet' } },
  { id: 'needs', label: 'Needs you: every kind, with Dismiss', route: { kind: 'tab', tab: 'needs' } },
  { id: 'overview-live-trouble', label: 'Overview, live: trouble', route: { kind: 'overview-live', state: 'trouble' } },
  { id: 'overview-briefing-trouble', label: 'Overview B, briefing: trouble', route: { kind: 'overview-briefing', state: 'trouble' } },
  { id: 'overview-lanes', label: 'Overview C, team lanes', route: { kind: 'overview-lanes', state: 'busy' } },
  { id: 'overview-lanes-quiet', label: 'Overview C, lanes: quiet', route: { kind: 'overview-lanes', state: 'quiet' } },
  { id: 'overview-lanes-trouble', label: 'Overview C, lanes: trouble', route: { kind: 'overview-lanes', state: 'trouble' } },
  { id: 'tasks', label: 'Tasks', route: { kind: 'tab', tab: 'tasks' } },
  { id: 'task-redesign', label: 'Tasks · Card and story redesign', route: { kind: 'task-redesign' } },
  { id: 'spec', label: 'Spec', route: { kind: 'tab', tab: 'spec' } },
  { id: 'task-threads', label: 'Spec · Task threads, three ways', route: { kind: 'task-threads' } },
  { id: 'spec-thread-ui', label: 'Spec · In a thread: phase badge and the created-document offer', route: { kind: 'spec-thread-ui' } },
  { id: 'pre-mortem', label: 'Spec · Pre-mortem section, every state', route: { kind: 'pre-mortem' } },
  { id: 'settings-proposals', label: 'Settings proposals · card, Overview list and badge', route: { kind: 'settings-proposals' } },
  { id: 'spec-process-panel', label: 'Spec · Pre-mortem answered, at the end of the side panel’s Document tab', route: { kind: 'spec-process', view: 'panel' } },
  { id: 'spec-process-page', label: 'Spec · Pre-mortem at the document’s end, and possible backing facts', route: { kind: 'spec-process', view: 'page' } },
  { id: 'ui-polish', label: 'PR checks and Overview profile status, polished', route: { kind: 'ui-polish' } },
  { id: 'first-run-polish', label: 'First run and the Overview read cleanly', route: { kind: 'first-run-polish' } },
  { id: 'task-stages', label: 'Tasks · Every stage and check, on the board, build view and map', route: { kind: 'task-stages' } },
  { id: 'roadmap', label: 'Spec · A roadmap’s own page', route: { kind: 'roadmap' } },
  { id: 'spec-home', label: 'Spec · Home, three ways to relate', route: { kind: 'spec-home' } },
  { id: 'profiles', label: 'Profiles · Every profile and its settings', route: { kind: 'tab', tab: 'profiles' } },
  { id: 'checkpoints', label: 'Checkpoints', route: { kind: 'tab', tab: 'checkpoints' } },
  { id: 'vault', label: 'Vault', route: { kind: 'tab', tab: 'vault' } },
  { id: 'jobs', label: 'Jobs', route: { kind: 'tab', tab: 'jobs' } },
  { id: 'activity', label: 'Activity', route: { kind: 'tab', tab: 'activity' } },
  { id: 'dashboards', label: 'Dashboards', route: { kind: 'tab', tab: 'dashboards' } },
  { id: 'thread', label: 'Thread', route: { kind: 'thread' } },
  { id: 'traces', label: 'Traces', route: { kind: 'traces' } },
  { id: 'build', label: 'Build · One build, every task and run', route: { kind: 'build', buildId: null } },
  { id: 'build-summaries', label: 'Build · Its summaries on the spec page and in the panel', route: { kind: 'build-summaries' } },
  { id: 'spend-units', label: 'Spend · Each harness in its own unit, and Claude usage windows', route: { kind: 'spend-units' } },
  { id: 'opencode-runner', label: 'OpenCode · A fourth runner: pool, sign-ins, repository setup, spend', route: { kind: 'opencode-runner', state: 'ready' } },
  { id: 'pool-build', label: 'Pools · Build chooses a model per task', route: { kind: 'profile-pools', view: 'build' } },
  { id: 'pool-chat', label: 'Pools · The chat picker', route: { kind: 'profile-pools', view: 'chat' } },
  { id: 'conversation-trace', label: 'Conversation · Its trace', route: { kind: 'conversation-trace', conversationId: null } },
  { id: 'conversation', label: 'Conversation', route: { kind: 'conversation', agent: 'Builder', conversationId: 'conv-e3aba2c5956a' } },
  { id: 'conversation-spec', label: 'Conversation · Spec panel', route: { kind: 'conversation', agent: 'Architect', conversationId: 'conv-9cdda4865e0b', panel: 'spec' } },
  { id: 'conversation-specs', label: 'Conversation · Open a spec', route: { kind: 'conversation', agent: 'Architect', conversationId: 'conv-9cdda4865e0b', panel: 'specs' } },
  { id: 'settings', label: 'Settings · Project', route: { kind: 'settings', section: 'general' } },
  { id: 'settings-collaboration', label: 'Settings · Collaboration', route: { kind: 'settings', section: 'collaboration' } },
  { id: 'settings-permissions', label: 'Settings · Permissions', route: { kind: 'settings', section: 'permissions' } },
  { id: 'settings-checks', label: 'Settings · Checks', route: { kind: 'settings', section: 'checks' } },
  { id: 'settings-landing', label: 'Settings · Landing', route: { kind: 'settings', section: 'landing' } },
  { id: 'settings-checkpoints', label: 'Settings · Checkpoints', route: { kind: 'settings', section: 'checkpoints' } },
  { id: 'settings-spec-steps', label: 'Settings · Spec steps', route: { kind: 'settings', section: 'spec-steps' } },
  { id: 'settings-traces', label: 'Settings · Traces', route: { kind: 'settings', section: 'traces' } },
  { id: 'settings-instructions', label: 'Settings · Instructions', route: { kind: 'settings', section: 'instructions' } },
  { id: 'settings-jobs', label: 'Settings · Jobs (moved here)', route: { kind: 'settings', section: 'jobs' } },
  { id: 'settings-logs', label: 'Settings · Logs (moved here)', route: { kind: 'settings', section: 'logs' } },
  { id: 'conversation-checkpoints', label: 'Conversation · Checkpoints tab', route: { kind: 'conversation', agent: 'Builder', conversationId: 'conv-e3aba2c5956a', panel: 'checkpoints' } },
  { id: 'conversation-trace-tab', label: 'Conversation · Trace tab', route: { kind: 'conversation', agent: 'Builder', conversationId: 'conv-e3aba2c5956a', panel: 'trace' } },
  { id: 'settings-manager', label: 'Settings · Manager', route: { kind: 'settings', section: 'manager' } },
  { id: 'settings-charters', label: 'Settings · Charters', route: { kind: 'settings', section: 'charters' } },
  { id: 'settings-runners', label: 'Settings · Runners', route: { kind: 'settings', section: 'runners' } },
  { id: 'settings-budgets', label: 'Settings · Budgets', route: { kind: 'settings', section: 'budgets' } },
  { id: 'app-settings', label: 'App settings · Sound and notifications', route: { kind: 'app-settings', section: 'notifications' } },
  { id: 'app-settings-appearance', label: 'App settings · Appearance', route: { kind: 'app-settings', section: 'appearance' } },
  { id: 'agent-agent', label: 'Agent · Agent', route: { kind: 'agent-settings', agent: 'Builder', section: 'agent' } },
  { id: 'agent-running', label: 'Agent · Running', route: { kind: 'agent-settings', agent: 'Builder', section: 'running' } },
  { id: 'agent-permissions', label: 'Agent · Permissions', route: { kind: 'agent-settings', agent: 'Builder', section: 'permissions' } },
  { id: 'agent-checkpoints', label: 'Agent · Checkpoints', route: { kind: 'agent-settings', agent: 'Builder', section: 'checkpoints' } },
  { id: 'agent-workspace', label: 'Agent · Workspace', route: { kind: 'agent-settings', agent: 'Builder', section: 'workspace' } },
]
