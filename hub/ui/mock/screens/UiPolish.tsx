import * as React from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { AgentLaunchabilityResponse } from '@/api/agents'
import type { QueueStatus } from '@/api/queue'
import { AgentPostureChips } from '@/components/overview/AgentPostureChips'
import { OverviewView, type AgentStripItem } from '@/components/overview/OverviewView'
import {
  ProfilePostureList,
  ProfileStatusList,
  type PostureFlag,
  type ProfilePostureItem,
  type ProfileStatusItem,
} from '@/components/overview/ProfileStatus'
import { CiChecks, PullRequestChecks } from '@/components/spec/CiChecks'
import { SpecPanelContainer } from '@/components/spec/page/SpecPanelContainer'
import { SpecPanelLoading } from '@/components/spec/page/SpecPanelLoading'
import { CiState, PullRequestLine } from '@/components/spec/PullRequestLine'
import { agentColorVars } from '@/lib/agentColors'
import { toast } from '@/lib/toast'
import { MOCK_NOW, PROJECT_ID } from '../fixtures'
import type { ScreenProps } from '../routes'
import { CI_ASK_FAILED, CI_MIXED, CI_PASSED, PROFILES, PULL_REQUEST } from '../uiPolishMock'
import '@/styles/overview.css'
import '@/styles/overview-tabs.css'
import '@/styles/overview-dashboard.css'
import '@/styles/spec-header.css'

/* The UI polish mock (spec/changes/ui-polish-pr-checks-profile-status-…, items 1 and 2): today's
 * component beside the proposed one, each fed the same hand-written state (`uiPolishMock.ts`). */

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity, refetchOnMount: false } } })
// mock state: the reads today's AgentPostureChips makes, so "Today" is the shipped component.
queryClient.setQueryData<AgentLaunchabilityResponse>(['project', PROJECT_ID, 'agents', 'launchability'], {
  agents: Object.fromEntries(
    PROFILES.map((p) => [p.agent.name, { runnable: !p.cannotRun, reason: p.cannotRun ?? null }]),
  ),
} as unknown as AgentLaunchabilityResponse)
for (const p of PROFILES) {
  queryClient.setQueryData<QueueStatus>(['project', PROJECT_ID, 'queue', p.agent.name, 'status'], {
    agent: p.agent.name,
    waiting_count: p.queueReason ? 2 : 0,
    running: p.state === 'running',
    waiting_reason: p.queueReason,
  })
}

const noop = () => undefined

// mock state: what the operator's screenshot shows answered before the document itself. The spec
// list, the documents read, the document's tasks, drift and the vault check answer; the document
// read (`['project', id, 'spec', path]`) never does, so the shipped container stays loading.
const LOADING_SPEC = 'spec/changes/fix-the-wrong-branch-check/spec.json'
queryClient.setQueryData(['project', PROJECT_ID, 'specs'], {
  specs: [],
  home: null,
  manifest: null,
  missing: [],
  diagnostics: [
    { code: 'index_stale', message: 'The index lists a document that moved.' },
    { code: 'index_stale', message: 'The index lists a document that moved.' },
    { code: 'title_mismatch', message: 'A title differs from the index.' },
  ],
})
queryClient.setQueryData(['project', PROJECT_ID, 'specDocuments'], {
  documents: [
    { id: 'spdoc-fwbrk00000001', path: LOADING_SPEC, title: 'Fix the wrong-branch check', acronym: 'FWBRK', kind: 'change-spec', phase: 'exploring', content_digest: null, updated_at: MOCK_NOW.toISOString() },
  ],
})
queryClient.setQueryData(['project', PROJECT_ID, 'tasks', { spec_document_id: 'spdoc-fwbrk00000001' }], [])
queryClient.setQueryData(['project', PROJECT_ID, 'specDrift', LOADING_SPEC], { drift: [], unwatched: [] })
queryClient.setQueryData(['project', PROJECT_ID, 'vault', 'warnings', LOADING_SPEC], { warnings: [], checked: false })
const said = (what: string) => () => toast({ title: what })

// -- furniture, as FirstRunPolish draws it ------------------------------------------------------

function Panel({ id, title, lede, children }: { id: string; title: string; lede?: string; children: React.ReactNode }) {
  return (
    <section className="mock-frp-panel" aria-labelledby={id} id={`panel-${id}`}>
      <h2 id={id}>{title}</h2>
      {lede ? <p>{lede}</p> : null}
      {children}
    </section>
  )
}

function Pair({ state, today, proposed, stack = false }: { state?: string; today: React.ReactNode; proposed: React.ReactNode; stack?: boolean }) {
  return (
    <div>
      {state ? <p className="mock-frp-cap" style={{ color: 'var(--text-2)' }}>{state}</p> : null}
      <div className="mock-frp-pair" data-stack={stack ? 'true' : undefined}>
        <div className="mock-frp-box">
          <p className="mock-frp-cap">Today</p>
          {today}
        </div>
        <div className="mock-frp-box">
          <p className="mock-frp-cap" data-kind="proposed">Proposed</p>
          {proposed}
        </div>
      </div>
    </div>
  )
}

// -- 1. A pull request's checks -----------------------------------------------------------------

function ChecksPanel() {
  const [checking, setChecking] = React.useState(false)
  const checkNow = () => {
    setChecking(true)
    window.setTimeout(() => setChecking(false), 1200)
  }
  return (
    <Panel
      id="ui-polish-checks"
      title="1. A pull request’s checks, on the build card"
      lede="Each check is a row with its state as a word and an icon of its own shape; the row is the link to its run on GitHub, highlighted on hover with the way-out icon. Failed checks rise to the top; a failing check says what main does, so “Passes on main” (this pull request broke it) stands out from “Fails on main too”."
    >
      <Pair
        state="Seven checks: two failed, two pending (one without a link), three passed"
        today={
          <div className="aw-spec-messages"><div className="aw-spec-message">
            <PullRequestLine pullRequest={PULL_REQUEST} buildId="build-mock" />
          </div></div>
        }
        proposed={<div className="aw-spec-messages"><PullRequestChecks pullRequest={PULL_REQUEST} onCheckNow={checkNow} checking={checking} now={MOCK_NOW} /></div>}
      />
      <Pair
        state="All passed"
        today={
          <div className="aw-spec-messages"><div className="aw-spec-message">
            <PullRequestLine pullRequest={{ ...PULL_REQUEST, state: 'merged', ci: CI_PASSED }} buildId="build-mock" />
          </div></div>
        }
        proposed={<div className="aw-spec-messages"><PullRequestChecks pullRequest={{ ...PULL_REQUEST, state: 'merged', ci: CI_PASSED }} onCheckNow={checkNow} now={MOCK_NOW} /></div>}
      />
    </Panel>
  )
}

function LandingPanel() {
  return (
    <Panel
      id="ui-polish-landing"
      title="1b. The same checks on a task’s landing (task drawer, 360px)"
      lede="CiState is shared with TaskLanding; the proposed CiChecks takes its place there with the same rows. Narrow, what main does moves under the check’s name."
    >
      <Pair
        state="Mixed states"
        today={
          <div style={{ width: 360 }} className="space-y-1 text-[11px]">
            <p style={{ color: 'var(--amber)' }}>Waiting for the pull request’s checks.</p>
            <CiState ci={CI_MIXED} testId="task-ci-mock" />
          </div>
        }
        proposed={
          <div style={{ width: 360 }} className="space-y-1">
            <p style={{ color: 'var(--text-2)', fontSize: 12, margin: '0 0 6px' }}>Waiting for the pull request’s checks.</p>
            <CiChecks ci={CI_MIXED} testId="task-ci-mock" now={MOCK_NOW} />
          </div>
        }
      />
      <Pair
        state="GitHub refused the last ask"
        today={
          <div style={{ width: 360 }} className="space-y-1 text-[11px]">
            <CiState ci={CI_ASK_FAILED} testId="task-ci-mock-err" />
          </div>
        }
        proposed={
          <div style={{ width: 360 }}>
            <CiChecks ci={CI_ASK_FAILED} testId="task-ci-mock-err" now={MOCK_NOW} />
          </div>
        }
      />
    </Panel>
  )
}

// -- 2. Profile status on the Overview ----------------------------------------------------------

const GRANTS = [
  { key: 'can_accept_evidence', label: 'evidence', title: 'May accept or reject evidence; approval merges nothing until evidence is accepted' },
  { key: 'can_read_checkpoints', label: 'checkpoints', title: "May read other profiles' checkpoints" },
  { key: 'can_recall', label: 'recall', title: 'May read the recorded output behind those checkpoints' },
] as const

const profileLink = (name: string) => ({ href: `#agent-settings/${name}/agent`, onOpen: said(`Opens ${name}’s page`) })

function todayStrip(): AgentStripItem[] {
  return PROFILES.map((p) => ({
    name: p.agent.name,
    colorIndex: p.agent.color_index,
    // Today has no failed state: a profile whose last turn failed reads as idle.
    state: p.state === 'error' ? 'idle' : p.state,
    doing: p.doing,
    usd: p.usd,
    profile: profileLink(p.agent.name),
    onOpen: noop,
  }))
}

function proposedStrip(): ProfileStatusItem[] {
  return PROFILES.map((p) => ({
    name: p.agent.name,
    colorIndex: p.agent.color_index,
    state: p.state,
    doing: p.doing,
    usd: p.usd,
    profile: profileLink(p.agent.name),
    onOpen: said(`Opens ${p.agent.name}’s conversation`),
  }))
}

function ProfilesListPanel() {
  return (
    <Panel
      id="ui-polish-profiles-list"
      title="2a. The Overview’s Profiles list"
      lede="One grid down the list, as on the Profiles tab: name, then the status as a word with a mark of its own shape (a working dot, a hand for needs you, a pause, an alert, a ring for idle, an empty square for no runner), what it is doing cut to one line with the whole line on hover, and the spend right-aligned. A failed last turn is a state of its own (proposed: today it reads as idle). An unpriced spend says so."
    >
      <Pair
        stack
        state="Six profiles, one per state, and a long “doing” line"
        today={
          <div className="mock-frp-frame mock-ui-polish-overview">
            <OverviewView
              needs={[]}
              running={[]}
              finished={[]}
              agents={todayStrip()}
              spend={{ usd: 85.65, tokens: 18_400_000, period: 'this week' }}
              onOpenLedger={noop}
              now={MOCK_NOW}
            />
          </div>
        }
        proposed={
          <div className="mock-ui-polish-widths">
            <div>
              <p className="mock-frp-note">In the Overview’s column (424px): what it is doing moves under the name.</p>
              <div className="mock-frp-frame" style={{ width: 424, padding: '10px 14px', background: 'var(--bg)' }}>
                <h2 className="aw-ov-heading" style={{ marginBottom: 6 }}>Profiles</h2>
                <ProfileStatusList items={proposedStrip()} />
              </div>
            </div>
            <div style={{ flex: 1, minWidth: 0 }}>
              <p className="mock-frp-note">Wide (a full-width Overview).</p>
              <div className="mock-frp-frame" style={{ padding: '10px 14px', background: 'var(--bg)' }}>
                <h2 className="aw-ov-heading" style={{ marginBottom: 6 }}>Profiles</h2>
                <ProfileStatusList items={proposedStrip()} />
              </div>
            </div>
          </div>
        }
      />
    </Panel>
  )
}

function flagsOf(p: (typeof PROFILES)[number]): PostureFlag[] {
  const flags: PostureFlag[] = []
  if (!p.agent.charter_id) flags.push({ label: 'No charter', onOpen: said('Opens the profile’s charter setting') })
  if (!p.agent.runner_id) flags.push({ label: 'No runner', onOpen: said('Opens the profile’s runner setting') })
  if (p.cannotRun) flags.push({ label: 'Can’t run', title: p.cannotRun, onOpen: said('Opens the profile’s runner setting') })
  if (p.queueReason === 'hop budget exhausted') flags.push({ label: 'Held by hop budget', title: 'Open the hop budget in Project settings', onOpen: said('Opens Project settings › Collaboration') })
  return flags
}

function Details({ name }: { name: string }) {
  return (
    <dl className="posture-details">
      <dt>Default permissions</dt><dd>Built-in default (Workspace only)</dd>
      <dt>Runner</dt><dd>{name === 'Kimi' ? 'None bound' : 'Claude Code · Opus 5.5'}</dd>
      <dt>Waits for a permission</dt><dd>300s (default)</dd>
      <dt>Waits for an answer</dt><dd>1800s (default)</dd>
    </dl>
  )
}

function ProfilePanelPanel() {
  const [grants, setGrants] = React.useState(() =>
    Object.fromEntries(PROFILES.map((p) => [p.agent.name, Object.fromEntries(GRANTS.map((g) => [g.key, !!p.agent[g.key]]))])),
  )
  const items: ProfilePostureItem[] = PROFILES.map((p) => ({
    name: p.agent.name,
    colorIndex: p.agent.color_index,
    state: p.state,
    grants: GRANTS.map((g) => ({ ...g, on: grants[p.agent.name]![g.key]! })),
    flags: flagsOf(p),
    reason: p.cannotRun ?? null,
    details: <Details name={p.agent.name} />,
    profile: profileLink(p.agent.name),
  }))
  return (
    <Panel
      id="ui-polish-profile-panel"
      title="2b. The Overview’s Profile status panel"
      lede="A row per profile instead of a card per profile: the same name and status as the list above, the three grants as toggles that say on with a check and off with a dash (not by colour alone), what is missing as amber flags that open their fix, and Details as one disclosure per row."
    >
      <Pair
        stack
        state="The same six profiles"
        today={
          <div className="aw-ov-more-panel">
            <h2>Profile status</h2>
            <ul className="aw-ov-profile-list">
              {PROFILES.map(({ agent: a }) => (
                <li key={a.name} className="aw-ov-profile">
                  <span className="aw-ov-profile-name">
                    <span className="aw-od-agent-dot" style={{ background: agentColorVars(a.color_index).accent }} aria-hidden />
                    {a.name}
                  </span>
                  <AgentPostureChips agent={a} onNavigate={noop} />
                </li>
              ))}
            </ul>
          </div>
        }
        proposed={
          <div className="aw-ov-more-panel">
            <h2>Profile status</h2>
            <ProfilePostureList
              items={items}
              onToggleGrant={(agentName, grant, enabled) =>
                setGrants((all) => ({ ...all, [agentName]: { ...all[agentName], [grant]: enabled } }))
              }
            />
          </div>
        }
      />
    </Panel>
  )
}

// -- 3. The spec side panel while its document loads ---------------------------------------------

/** The side panel at its real width: 360px (its minimum) and 440px (where it opens). */
function PanelFrame({ width, children }: { width: number; children: React.ReactNode }) {
  return (
    <div className="mock-frp-frame mock-ui-polish-panel" style={{ width, height: 560 }}>
      {children}
    </div>
  )
}

function SpecLoadingPanel() {
  return (
    <Panel
      id="ui-polish-spec-loading"
      title="3. The spec side panel while its document loads"
      lede="Today the panel draws the loading thread and, under it, the document's facts banner from reads that answer first. Proposed: the close control, the thread, and a skeleton shaped like the document (header, tabs, summary, requirement rows), shown after the app's short delay and announced once. Nothing from the document, its facts or the page behind until it is ready."
    >
      <Pair
        state="Loading, at the panel's 360px minimum"
        today={
          <PanelFrame width={360}>
            {/* The shipped container: its document read never answers here (no Hub), its banner's reads do. */}
            <SpecPanelContainer path={LOADING_SPEC} onOpenDocument={noop} onClose={noop} />
          </PanelFrame>
        }
        proposed={
          <PanelFrame width={360}>
            <SpecPanelLoading onClose={noop} />
          </PanelFrame>
        }
      />
    </Panel>
  )
}

export default function UiPolish(props: ScreenProps) {
  void props
  return (
    <QueryClientProvider client={queryClient}>
      <div className="mock-frp">
        <ChecksPanel />
        <LandingPanel />
        <ProfilesListPanel />
        <ProfilePanelPanel />
        <SpecLoadingPanel />
      </div>
    </QueryClientProvider>
  )
}
