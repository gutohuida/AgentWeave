import { Button } from '@/components/ui/button'
import { readableApiError } from '@/api/client'
import {
  useCheckBuildPullRequest,
  type BuildPullRequest,
  type CiRead,
  hostName,
} from '@/api/pullRequests'
import { useMainSync, useSyncMainNow } from '@/api/mainSync'
import { formatDateTime } from '@/lib/format'

const CI_STATE_WORDS: Record<string, string> = {
  pending: 'pending',
  passed: 'passed',
  failed: 'failed',
  failing_on_main: 'failing on main too',
  superseded: 'superseded by a later push',
  not_finished: 'not finished',
}

const MAIN_WORDS: Record<string, string> = {
  failed: 'also failing on main',
  passed: 'passes on main',
  none: 'main had no result',
}

/**
 * CI on a PR's head commit (`the-pr-s-ci-is-the-full-check`, FR-9): its state, the commit, each
 * counted check with its state and link, when the Hub last asked, and GitHub's error from a failed
 * ask. Nothing where the project's CI setting never read one.
 */
export function CiState({
  ci,
  host = 'GitHub',
  testId = 'build-ci',
}: {
  ci: CiRead | null | undefined
  host?: string
  testId?: string
}) {
  if (!ci) return null
  const sha = ci.head_sha ? ci.head_sha.slice(0, 7) : null
  return (
    <div className="aw-spec-message-text" data-testid={testId}>
      <span>
        CI{' '}
        <span data-testid={`${testId}-state`}>{ci.state ? (CI_STATE_WORDS[ci.state] ?? ci.state) : 'not read yet'}</span>
        {sha ? ` · ${sha}` : ''}
        {' · '}
        <span data-testid={`${testId}-asked`}>
          {ci.last_asked_at ? `asked ${host} ${formatDateTime(ci.last_asked_at)}` : `${host} not asked yet`}
        </span>
      </span>
      {ci.checks.length ? (
        <ul data-testid={`${testId}-checks`}>
          {ci.checks.map((check) => (
            <li key={check.name} data-testid={`${testId}-check`}>
              {check.url ? (
                <a href={check.url} target="_blank" rel="noreferrer">
                  {check.name}
                </a>
              ) : (
                check.name
              )}
              {' · '}
              {check.state}
              {check.main_result ? ` · ${MAIN_WORDS[check.main_result] ?? check.main_result}` : ''}
            </li>
          ))}
        </ul>
      ) : null}
      {ci.error ? (
        <div role="alert" data-testid={`${testId}-error`}>
          CI could not be judged: {ci.error}
        </div>
      ) : null}
    </div>
  )
}

/**
 * The pull request a build lands as, on the build card and on each of its tasks
 * (`a-build-lands-as-one-pull-request`, FR-13): its link, its state (draft, ready, merged,
 * closed), when the Hub last asked its host, and the host's error from a failed push or ask. With
 * `buildId`, 'check now' asks the host and waits for the answer.
 */
export function PullRequestLine({
  pullRequest,
  buildId,
}: {
  pullRequest: BuildPullRequest | null | undefined
  buildId?: string
}) {
  const check = useCheckBuildPullRequest()
  if (!pullRequest) return null
  const { url, number, state, last_asked_at: askedAt, error } = pullRequest
  const host = hostName(pullRequest)
  return (
    <div className="aw-spec-message-text" data-testid="build-pull-request">
      <span>
        Pull request{' '}
        {url ? (
          <a href={url} target="_blank" rel="noreferrer" data-testid="build-pull-request-link">
            {number != null ? `#${number}` : url}
          </a>
        ) : (
          'not opened yet'
        )}
        {state ? (
          <>
            {' · '}
            <span data-testid="build-pull-request-state">{state}</span>
          </>
        ) : null}
        {' · '}
        <span data-testid="build-pull-request-asked">
          {askedAt ? `asked ${host} ${formatDateTime(askedAt)}` : `${host} not asked yet`}
        </span>
      </span>
      {buildId ? (
        <Button
          size="xs"
          variant="ghost"
          disabled={check.isPending}
          onClick={() => check.mutate({ buildId })}
          data-testid="build-pull-request-check"
        >
          {check.isPending ? 'Asking…' : 'Check now'}
        </Button>
      ) : null}
      {error ? (
        <div role="alert" data-testid="build-pull-request-error">
          {host} said: {error}
        </div>
      ) : null}
      {check.isError ? (
        <div role="alert">{readableApiError(check.error, `The Hub could not ask ${host}.`)}</div>
      ) : null}
      {buildId ? <CiState ci={pullRequest.ci} host={host} /> : null}
    </div>
  )
}

const SYNC_WORDS: Record<string, string> = {
  syncing: 'is syncing with',
  behind: 'is behind',
  ahead: 'is ahead of',
  split: 'is split from',
  unreachable: 'cannot reach',
  credentials: 'cannot sign in to',
  protected: 'is protected on',
  rejected: 'was refused by',
  dirty: 'has uncommitted changes against',
}

const plural = (n: number) => `${n} commit${n === 1 ? '' : 's'}`

/**
 * Where the local main stands against the remote's (`local-and-github-main-stay-in-sync`, FR-11, D8):
 * silent while the two are equal or the project does not sync, else the state in words, for a split
 * the commits each side lacks, the reason and the conflicting files, and Sync now. Shown on the
 * Overview and on every running build's page; the `main_sync` event replaces the one copy they read.
 */
export function MainSyncNotice() {
  const { data: sync, isError } = useMainSync()
  const syncNow = useSyncMainNow()
  if (isError && !sync) {
    return (
      <div className="aw-spec-message" role="status" data-testid="main-sync-unknown">
        Could not read how main stands against the remote.
      </div>
    )
  }
  if (!sync || sync.state === 'equal') return null
  const remote = sync.remote ?? 'the remote'
  const reason = sync.reason ?? ''
  // The Hub's reason for a split already counts both sides and names the files: say each once.
  const counted =
    (sync.state === 'split' || sync.state === 'ahead' || sync.state === 'behind') &&
    !(reason.includes(`${sync.local_only} commit`) && reason.includes(`${sync.remote_only} `))
  const files = sync.conflicting_files.filter((f) => !reason.includes(f))
  return (
    <div className="aw-spec-message" role="status" data-testid="main-sync" data-state={sync.state}>
      <span className="aw-spec-message-text">
        <span data-testid="main-sync-state">
          {sync.branch} {SYNC_WORDS[sync.state] ?? sync.state} {remote}
        </span>
        {counted ? (
          <span data-testid="main-sync-counts">
            {' · '}
            {sync.state !== 'behind' ? `${plural(sync.local_only)} here that ${remote} lacks` : ''}
            {sync.state === 'split' ? ', ' : ''}
            {sync.state !== 'ahead' ? `${plural(sync.remote_only)} on ${remote} that this main lacks` : ''}
          </span>
        ) : null}
        {sync.reason ? (
          <span data-testid="main-sync-reason">
            {' · '}
            {sync.reason}
          </span>
        ) : null}
        {files.length ? (
          <span data-testid="main-sync-files">
            {' · conflicts in '}
            {files.join(', ')}
          </span>
        ) : null}
      </span>
      <Button
        size="xs"
        variant="ghost"
        disabled={syncNow.isPending || sync.state === 'syncing'}
        onClick={() => syncNow.mutate()}
        data-testid="main-sync-now"
      >
        {syncNow.isPending ? 'Syncing…' : 'Sync now'}
      </Button>
      {syncNow.isError ? (
        <span role="alert">{readableApiError(syncNow.error, 'The Hub could not sync.')}</span>
      ) : null}
    </div>
  )
}
