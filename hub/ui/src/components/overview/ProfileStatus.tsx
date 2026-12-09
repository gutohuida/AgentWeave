import * as React from 'react'
import { SpendFigure } from '@/components/accounting/SpendFigure'
import { presentSpend, type Spend } from '@/components/accounting/spend'
import { ProfileLink } from '@/components/agents/ProfileLink'
import { Icon } from '@/components/common/Icon'
import { agentColorVars } from '@/lib/agentColors'
import { formatMoney } from '@/lib/format'
import '@/styles/profiles.css'
import '@/styles/overview-profiles.css'

/* Profile status on the Overview, in both places it appears (mock, `ui-polish-pr-checks-…`,
 * 2026-12-09): the Profiles list (`OverviewView`) and the Profile status panel (`OverviewScreen`'s
 * `ProfilesPanel`). Both are presentational; their containers map `useAgents` and the posture
 * reads to these props, so applying them is wiring. They speak the Profiles tab's status
 * vocabulary (`aw-pf-status`), so a profile reads the same on every screen. */

/** The Overview's agent states (`AgentStripItem['state']`). The mock's proposed `error` ("Failed")
 *  state is not built: no read says a profile's last turn failed, so it would never show. */
export type ProfileState = 'running' | 'waiting' | 'stalled' | 'idle' | 'no-runner'

/** Each state's word and its mark. The marks differ in shape as well as colour, so a greyscale
 *  screenshot still tells them apart (P21, fct-d5d85d2ce98c): a filled dot, a hand, a pause, an
 *  alert, a ring and an empty square. */
const STATUS: Record<ProfileState, { word: string; icon?: string }> = {
  running: { word: 'Working' },
  waiting: { word: 'Needs you', icon: 'hand' },
  stalled: { word: 'Stalled', icon: 'pause' },
  idle: { word: 'Idle' },
  'no-runner': { word: 'No runner' },
}

function profileStatusWord(state: ProfileState): string {
  return STATUS[state].word
}

/** A profile's status: the word carries it, the mark and its colour accompany it. */
export function ProfileStatusBadge({ state }: { state: ProfileState }) {
  const { word, icon } = STATUS[state]
  return (
    <span className="aw-ovp-status" data-state={state}>
      {icon ? (
        <Icon name={icon} size={13} className="aw-ovp-status-icon" />
      ) : (
        <span className="aw-ovp-status-mark" aria-hidden="true" />
      )}
      {word}
    </span>
  )
}

function Identity({ name, colorIndex, profile }: { name: string; colorIndex?: number | null; profile?: { href: string; onOpen: () => void } }) {
  return (
    <span className="aw-ovp-who">
      <span className="aw-ovp-edge" style={{ background: agentColorVars(colorIndex).accent }} aria-hidden="true" />
      {profile ? (
        <ProfileLink name={name} href={profile.href} onOpen={profile.onOpen} className="aw-ovp-name aw-profile-link-quiet">
          {name}
        </ProfileLink>
      ) : (
        <span className="aw-ovp-name">{name}</span>
      )}
    </span>
  )
}

export interface ProfileStatusItem {
  name: string
  colorIndex?: number | null
  state: ProfileState
  /** One sentence: what it is doing, or when it was last active. Its whole text is in the title. */
  doing: string
  /** Null when none of its turns was priced: shown as "unpriced", never $0.00 (P18). */
  usd: number | null
  /** Its spend by harness, shown in place of `usd` where served. */
  spend?: Spend | null
  /** Set while a running turn has been quiet for an hour: how long, in words. */
  quiet?: { text: string }
  /** Controls of the profile's own, under the row and never inside its button. */
  extra?: React.ReactNode
  profile?: { href: string; onOpen: () => void }
  onOpen: () => void
}

/**
 * The Overview's Profiles list: one dense row per profile on one grid, so names, status words,
 * what each is doing and the spend line up down the page (P1, P3, P4). The row opens the
 * profile's conversation; its name and the settings control open the profile's page.
 */
export function ProfileStatusList({ items }: { items: readonly ProfileStatusItem[] }) {
  return (
    <ul className="aw-ovp-list" aria-label="Profiles">
      {items.map((item) => {
        const word = profileStatusWord(item.state)
        return (
          <li key={item.name} className="aw-ovp-item" data-testid={`agent-card-${item.name}`}>
            <button
              data-slot="agent-row-open"
              type="button"
              className="aw-ovp-cover"
              onClick={item.onOpen}
              aria-label={`Open ${item.name}, ${word}`}
            />
            <div className="aw-ovp-row" data-state={item.state}>
              <Identity name={item.name} colorIndex={item.colorIndex} profile={item.profile} />
              <ProfileStatusBadge state={item.state} />
              <span className="aw-ovp-doing" title={item.doing}>
                {item.doing}
              </span>
              <span className="aw-ovp-spend tabular" data-unknown={item.usd == null && !presentSpend(item.spend) ? 'true' : undefined} title="Spent so far">
                {presentSpend(item.spend) ? (
                  <SpendFigure spend={item.spend} focusable={false} />
                ) : item.usd != null ? (
                  formatMoney(item.usd)
                ) : (
                  'unpriced'
                )}
              </span>
              {item.profile ? (
                <button
                  type="button"
                  data-slot="icon-button"
                  className="aw-icon-button aw-ovp-settings"
                  aria-label={`${item.name} settings`}
                  title={`${item.name} settings`}
                  onClick={item.profile.onOpen}
                >
                  <Icon name="settings" size={14} />
                </button>
              ) : (
                <span />
              )}
            </div>
            {item.quiet ? (
              <div className="aw-quiet-notice" data-testid={`agent-quiet-${item.name}`} role="status">
                <Icon name="schedule" size={13} />
                <b>Quiet:</b>
                <span>{item.quiet.text}</span>
              </div>
            ) : null}
            {item.extra ? <div className="aw-ovp-extra">{item.extra}</div> : null}
          </li>
        )
      })}
    </ul>
  )
}

export interface PostureGrant {
  key: string
  label: string
  /** What the grant allows, in the operator's words: the chip's tooltip. */
  title: string
  on: boolean
}

export interface PostureFlag {
  label: string
  title?: string
  /** Where its fix is; a flag without one is a read that failed. */
  onOpen?: () => void
}

export interface ProfilePostureItem {
  name: string
  colorIndex?: number | null
  state: ProfileState
  grants: readonly PostureGrant[]
  flags: readonly PostureFlag[]
  /** A sentence under the row: why it cannot run. */
  reason?: string | null
  /** What Details opens (the posture's `dl`), rendered by the container. */
  details?: React.ReactNode
  profile?: { href: string; onOpen: () => void }
}

/**
 * The Overview's Profile status panel: per profile, its status, the three grants as toggles that
 * say on or off in words and an icon (not by colour), what is missing as amber flags that open
 * their fix, and its details behind one disclosure (P6, P21, P23).
 */
export function ProfilePostureList({
  items,
  onToggleGrant,
  pending,
  error,
}: {
  items: readonly ProfilePostureItem[]
  onToggleGrant: (agent: string, grant: string, enabled: boolean) => void
  /** The grant being changed, as `agent:grant`, disabled until the Hub answers. */
  pending?: string | null
  error?: string | null
}) {
  const [open, setOpen] = React.useState<string | null>(null)
  return (
    <>
      {error ? (
        <p role="alert" className="aw-ovp-alert">
          <Icon name="error" size={14} /> {error}
        </p>
      ) : null}
      <ul className="aw-ovp-posture-list" aria-label="Profile status">
        {items.map((item) => {
          const expanded = open === item.name
          const detailsId = `ovp-details-${item.name}`
          return (
            <li key={item.name} className="aw-ovp-posture" data-state={item.state}>
              <div className="aw-ovp-posture-row">
                <Identity name={item.name} colorIndex={item.colorIndex} profile={item.profile} />
                <ProfileStatusBadge state={item.state} />
                <span className="aw-ovp-grants" role="group" aria-label={`${item.name} may`}>
                  {item.grants.map((grant) => {
                    const id = `${item.name}:${grant.key}`
                    return (
                      <button
                        key={grant.key}
                        type="button"
                        data-slot="posture-grant"
                        className="aw-ovp-grant"
                        data-on={grant.on ? 'true' : 'false'}
                        aria-pressed={grant.on}
                        title={`${grant.title}. ${grant.on ? 'On' : 'Off'}: click to turn ${grant.on ? 'off' : 'on'}.`}
                        disabled={pending === id}
                        data-testid={`agent-grant-${item.name}-${grant.key}`}
                        onClick={() => onToggleGrant(item.name, grant.key, !grant.on)}
                      >
                        <Icon name={grant.on ? 'check' : 'remove_circle'} size={12} />
                        {grant.label}
                      </button>
                    )
                  })}
                </span>
                <button
                  type="button"
                  data-slot="posture-details"
                  className="aw-ovp-disclosure"
                  aria-expanded={expanded}
                  aria-controls={detailsId}
                  data-testid={`agent-details-toggle-${item.name}`}
                  onClick={() => setOpen(expanded ? null : item.name)}
                >
                  Details
                  <Icon name="expand_more" size={14} className="aw-ovp-chevron" />
                </button>
              </div>
              {item.flags.length ? (
                <div className="aw-ovp-flags">
                  {item.flags.map((flag) =>
                    flag.onOpen ? (
                      <button key={flag.label} type="button" data-slot="posture-flag" className="aw-ovp-flag" title={flag.title} onClick={flag.onOpen}>
                        <Icon name="warning" size={12} />
                        {flag.label}
                        <Icon name="chevron_right" size={12} />
                      </button>
                    ) : (
                      <span key={flag.label} className="aw-ovp-flag" title={flag.title}>
                        <Icon name="warning" size={12} />
                        {flag.label}
                      </span>
                    ),
                  )}
                  {item.reason ? <span className="aw-ovp-reason">{item.reason}</span> : null}
                </div>
              ) : null}
              {expanded ? (
                <div id={detailsId} className="aw-ovp-details">
                  {item.details}
                </div>
              ) : null}
            </li>
          )
        })}
      </ul>
    </>
  )
}
