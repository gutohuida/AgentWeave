import { Button } from '@/components/ui/button'
import { readableApiError } from '@/api/client'
import {
  useCheckBuildPullRequest,
  type BuildPullRequest,
  type CiRead,
  hostName,
} from '@/api/pullRequests'
import { useMainSync, useSyncMainNow } from '@/api/mainSync'
import { CiChecks, PullRequestChecks } from '@/components/spec/CiChecks'

/**
 * CI on a PR's head commit (`the-pr-s-ci-is-the-full-check`, FR-9) as Hub rows (`CiChecks`): the
 * task landing's own entry, keeping its test ids. Nothing where the project's CI setting never read one.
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
  return <CiChecks ci={ci} host={host} testId={testId} />
}

/**
 * The pull request a build lands as, on the build card and on each of its tasks
 * (`a-build-lands-as-one-pull-request`, FR-13), drawn as `PullRequestChecks`. With `buildId`,
 * 'check now' asks the host and waits for the answer.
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
  const host = hostName(pullRequest)
  return (
    <PullRequestChecks
      pullRequest={pullRequest}
      onCheckNow={buildId ? () => check.mutate({ buildId }) : undefined}
      checking={check.isPending}
      checkError={check.isError ? readableApiError(check.error, `The Hub could not ask ${host}.`) : null}
      showChecks={!!buildId}
    />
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
