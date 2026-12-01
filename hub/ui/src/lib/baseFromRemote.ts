import type { StoryEvent } from '@/api/tasks'

export type BaseFromRemote = Extract<StoryEvent, { kind: 'base_from_remote' }>

/** Why the two mains could not be made one commit, by the sync's state (`main_sync.STATES`); a
 *  state not named here reads as the two not being one commit, never as the raw word. */
function whyNotOne(state: string | null, remote: string, branch: string): string {
  switch (state) {
    case 'split':
      return `the local ${branch} is split`
    case 'protected':
      return `${remote}'s ${branch} does not accept the Hub's push`
    case 'rejected':
      return `${remote} refused the Hub's push`
    case 'unreachable':
      return `${remote} could not be reached`
    case 'credentials':
      return `the Hub could not sign in to ${remote}`
    case 'dirty':
      return `the local checkout has uncommitted changes`
    default:
      return `the local ${branch} and ${remote}'s are not one commit`
  }
}

/** "Started from origin/main: the local main is split" -- the one sentence the drawer's line and
 *  the story's row both say (`local-and-github-main-stay-in-sync`, FR-10). */
export function baseFromRemoteHead(event: BaseFromRemote): string {
  const remote = event.remote || 'the remote'
  const branch = event.branch || 'main'
  return `Started from ${remote}/${branch}: ${whyNotOne(event.state, remote, branch)}`
}

/** Why, in the sync's own words where it gave them, and which commits the two mains were. */
export function baseFromRemoteDetail(event: BaseFromRemote): string {
  const remote = event.remote || 'the remote'
  const branch = event.branch || 'main'
  const local = event.local ? event.local.slice(0, 7) : 'none'
  const tip = event.remote_tip ? event.remote_tip.slice(0, 7) : 'unknown'
  const why = event.reason ? `${event.reason.replace(/\.$/, '')}. ` : ''
  return (
    `${why}The sync could not make the local ${branch} (${local}) and ${remote}'s (${tip}) one ` +
    `commit, so this checkout was cut from ${remote}'s ${branch}, which is where this work lands.`
  )
}
