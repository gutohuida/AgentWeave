import { Icon } from '@/components/common/Icon'
import { Button } from '@/components/ui/button'
import { hostName, type BuildPullRequest, type CiCheck, type CiRead } from '@/api/pullRequests'
import { formatAgo, formatDateTime } from '@/lib/format'
import '@/styles/ci-checks.css'

/* A pull request and its CI checks, drawn as Hub rows (mock, `ui-polish-pr-checks-…`, 2026-12-09).
 * Presentational: the build card's container passes the pull request and Check now; the task's
 * landing passes only `ci`. Applying it replaces `CiState`'s body and the grey `.aw-spec-message`
 * box `BuildStatusStrip` wraps `PullRequestLine` in; the test ids are `CiState`'s own. */

type Mark = 'passed' | 'failed' | 'pending' | 'neutral'

/** A check's state as its mark, word and icon. Each state has its own icon shape, so a greyscale
 *  screenshot still tells them apart (P21, fct-d5d85d2ce98c). */
const CHECK_MARK: Record<CiCheck['state'], { mark: Mark; word: string; icon: string }> = {
  failed: { mark: 'failed', word: 'Failed', icon: 'cancel' },
  pending: { mark: 'pending', word: 'Pending', icon: 'schedule' },
  passed: { mark: 'passed', word: 'Passed', icon: 'check_circle' },
}

const CI_MARK: Record<NonNullable<CiRead['state']>, { mark: Mark; word: string; icon: string }> = {
  pending: { mark: 'pending', word: 'Checks running', icon: 'schedule' },
  passed: { mark: 'passed', word: 'Checks passed', icon: 'check_circle' },
  failed: { mark: 'failed', word: 'Checks failed', icon: 'cancel' },
  failing_on_main: { mark: 'failed', word: 'Failing on main too', icon: 'cancel' },
  superseded: { mark: 'neutral', word: 'Superseded by a later push', icon: 'remove_circle' },
  not_finished: { mark: 'pending', word: 'Not finished', icon: 'circle_dashed' },
}

/** What the same check did on main's latest commit, said for the operator: whether this pull
 *  request is what broke it. */
const MAIN_WORDS: Record<NonNullable<CiCheck['main_result']>, string> = {
  failed: 'Fails on main too',
  passed: 'Passes on main',
  none: 'No result on main',
}

const ORDER: Record<CiCheck['state'], number> = { failed: 0, pending: 1, passed: 2 }

/** Failed checks first, then pending, then passed: what needs the operator rises (P26). Within a
 *  state the Hub's own order is kept. */
function orderedChecks(checks: readonly CiCheck[]): CiCheck[] {
  return checks
    .map((check, index) => ({ check, index }))
    .sort((a, b) => ORDER[a.check.state] - ORDER[b.check.state] || a.index - b.index)
    .map(({ check }) => check)
}

/** "2 failed · 1 pending · 4 passed", leaving out a state with none. */
function countLine(checks: readonly CiCheck[]): string {
  const counts = { failed: 0, pending: 0, passed: 0 }
  for (const check of checks) counts[check.state] += 1
  return (['failed', 'pending', 'passed'] as const)
    .filter((state) => counts[state] > 0)
    .map((state) => `${counts[state]} ${state}`)
    .join(' · ')
}

function StateMark({ mark, word, icon, testId }: { mark: Mark; word: string; icon: string; testId?: string }) {
  return (
    <span className="aw-ci-state" data-mark={mark} data-testid={testId}>
      <Icon name={icon} size={14} className="aw-ci-state-icon" />
      <span>{word}</span>
    </span>
  )
}

function Asked({ at, now, testId, host = 'GitHub' }: { at: string | null | undefined; now?: Date; testId: string; host?: string }) {
  if (!at) return <span data-testid={testId}>{host} not asked yet</span>
  return (
    <span data-testid={testId}>
      asked {host}{' '}
      <time dateTime={at} title={formatDateTime(at, now)}>
        {formatAgo(at, now)} ago
      </time>
    </span>
  )
}

function CheckRow({ check, testId, host }: { check: CiCheck; testId: string; host: string }) {
  const mark = CHECK_MARK[check.state]
  const main = check.main_result ? MAIN_WORDS[check.main_result] : null
  const body = (
    <>
      <StateMark {...mark} />
      <span className="aw-ci-name">{check.name}</span>
      {main ? (
        <span className="aw-ci-main" data-main={check.main_result}>
          {main}
        </span>
      ) : (
        <span />
      )}
      {check.url ? (
        <Icon name="open_in_new" size={13} className="aw-ci-out" />
      ) : (
        <span className="aw-ci-nolink">No link</span>
      )}
    </>
  )
  const label = `${check.name}, ${mark.word.toLowerCase()}${main ? `, ${main.toLowerCase()}` : ''}`
  return (
    <li data-testid={`${testId}-check`} data-state={check.state}>
      {check.url ? (
        <a
          className="aw-ci-row"
          href={check.url}
          target="_blank"
          rel="noreferrer"
          aria-label={`${label}. Open its run on ${host}`}
          title={`Open its run on ${host}`}
        >
          {body}
        </a>
      ) : (
        <div className="aw-ci-row" data-link="none" aria-label={`${label}. ${host} gave no link`} title={`${host} gave no link for this check`}>
          {body}
        </div>
      )}
    </li>
  )
}

/**
 * CI on a PR's head commit (`the-pr-s-ci-is-the-full-check`, FR-9) as Hub rows: the overall state
 * with the counts, the commit, when the Hub last asked, then one row per check, each a link out to
 * its run on GitHub. Nothing where the project's CI setting never read one.
 */
export function CiChecks({
  ci,
  testId = 'build-ci',
  now,
  hideAsked = false,
  host = 'GitHub',
}: {
  ci: CiRead | null | undefined
  testId?: string
  now?: Date
  /** Under a pull request asked at the same moment, said once there. */
  hideAsked?: boolean
  host?: string
}) {
  if (!ci) return null
  const overall = ci.state ? CI_MARK[ci.state] : { mark: 'neutral' as const, word: 'Not read yet', icon: 'circle_dashed' }
  const checks = orderedChecks(ci.checks)
  return (
    <section className="aw-ci" aria-label="CI checks" data-testid={testId}>
      <div className="aw-ci-head">
        <StateMark {...overall} testId={`${testId}-state`} />
        {checks.length ? <span className="aw-ci-count tabular">{countLine(checks)}</span> : null}
        <span className="aw-ci-meta">
          {ci.head_sha ? (
            <code className="aw-ci-sha" title={ci.head_sha}>
              {ci.head_sha.slice(0, 7)}
            </code>
          ) : null}
          {hideAsked ? null : <Asked at={ci.last_asked_at} now={now} testId={`${testId}-asked`} host={host} />}
        </span>
      </div>
      {checks.length ? (
        <ul className="aw-ci-list" data-testid={`${testId}-checks`}>
          {checks.map((check) => (
            <CheckRow key={check.name} check={check} testId={testId} host={host} />
          ))}
        </ul>
      ) : null}
      {ci.error ? (
        <p className="aw-ci-error" role="alert" data-testid={`${testId}-error`}>
          <Icon name="error" size={14} />
          {host} said: {ci.error}
        </p>
      ) : null}
    </section>
  )
}

const PR_STATE_WORDS: Record<NonNullable<BuildPullRequest['state']>, string> = {
  draft: 'Draft',
  ready: 'Ready for review',
  merged: 'Merged',
  closed: 'Closed',
}

/**
 * A build's pull request and its checks as one region (`a-build-lands-as-one-pull-request`,
 * FR-13): its link out, its state, when the Hub last asked, Check now, and GitHub's error. It
 * takes the place of `PullRequestLine` in its grey box on the build card.
 */
export function PullRequestChecks({
  pullRequest,
  onCheckNow,
  checking = false,
  checkError,
  now,
  showChecks = true,
}: {
  pullRequest: BuildPullRequest | null | undefined
  onCheckNow?: () => void
  checking?: boolean
  checkError?: string | null
  now?: Date
  /** The task's drawer shows the pull request alone; its checks are on the build. */
  showChecks?: boolean
}) {
  if (!pullRequest) return null
  const { url, number, state, last_asked_at: askedAt, error } = pullRequest
  const host = hostName(pullRequest)
  return (
    <section className="aw-pr" aria-label="Pull request" data-testid="build-pull-request">
      <div className="aw-pr-head">
        <Icon name="call_split" size={14} className="aw-pr-icon" />
        {url ? (
          <a className="aw-pr-link" href={url} target="_blank" rel="noreferrer" data-testid="build-pull-request-link" title={`Open the pull request on ${host}`}>
            Pull request {number != null ? `#${number}` : ''}
            <Icon name="open_in_new" size={12} />
          </a>
        ) : (
          <span className="aw-pr-title">Pull request not opened yet</span>
        )}
        {state ? (
          <span className="aw-pr-state" data-state={state} data-testid="build-pull-request-state">
            {PR_STATE_WORDS[state]}
          </span>
        ) : null}
        <span className="aw-ci-meta">
          <Asked at={askedAt} now={now} testId="build-pull-request-asked" host={host} />
          {onCheckNow ? (
            <Button size="xs" variant="ghost" disabled={checking} onClick={onCheckNow} data-testid="build-pull-request-check">
              {checking ? 'Asking…' : 'Check now'}
            </Button>
          ) : null}
        </span>
      </div>
      {error ? (
        <p className="aw-ci-error" role="alert" data-testid="build-pull-request-error">
          <Icon name="error" size={14} />
          {host} said: {error}
        </p>
      ) : null}
      {checkError ? (
        <p className="aw-ci-error" role="alert">
          <Icon name="error" size={14} />
          {checkError}
        </p>
      ) : null}
      {showChecks ? <CiChecks ci={pullRequest.ci} now={now} host={host} hideAsked={!!askedAt && pullRequest.ci?.last_asked_at === askedAt} /> : null}
    </section>
  )
}
