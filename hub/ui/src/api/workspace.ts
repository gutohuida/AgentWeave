import { useQuery } from '@tanstack/react-query'
import { getJson } from './client'
import { useConfigStore } from '@/store/configStore'

/**
 * Fetched once and cached (design.md's caching mitigation for `composer-intelligence`):
 * the composer's `@path`/`$skill` triggers filter this list client-side per keystroke
 * rather than issuing a request per query.
 */
export function useWorkspacePaths() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<string[]>({
    queryKey: ['project', projectId, 'workspace', 'paths'],
    queryFn: () => getJson<string[]>(`/api/v1/projects/${projectId}/workspace/paths`),
    enabled: isConfigured && !!projectId,
    staleTime: 60_000,
  })
}

export interface WorkspaceFileResponse {
  path: string
  binary: boolean
  size: number
  /** `null` for a binary file — the endpoint never sends binary bytes as text. */
  content: string | null
}

/**
 * One file's content, for the panel shell's files tab (task 5.3, `2026-08-18-one-shell-three-panels`).
 * `enabled` is false while `path` is null so switching away from a file tab (or before one has
 * ever opened) issues no request. With `location: 'worktree'` the file is read from the
 * conversation's agent checkout instead of the project root.
 */
export function useWorkspaceFile(path: string | null, conversationId?: string | null, location: FilesLocation = 'root') {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const inCheckout = location === 'worktree' && !!conversationId
  return useQuery<WorkspaceFileResponse>({
    queryKey: ['project', projectId, 'workspace', 'file', inCheckout ? conversationId : null, location, path],
    queryFn: () =>
      getJson<WorkspaceFileResponse>(
        `/api/v1/projects/${projectId}/workspace/file?path=${encodeURIComponent(path as string)}` +
          (inCheckout ? `&conversation_id=${encodeURIComponent(conversationId)}&location=worktree` : ''),
      ),
    enabled: isConfigured && !!projectId && !!path,
    // A checkout's file changes while the agent works; the turn's end invalidates it.
    staleTime: inCheckout ? 0 : 60_000,
  })
}

export type FilesLocation = 'worktree' | 'root'

/** `GET /workspace/paths` for a conversation: which location, and why it is not the checkout. */
export interface ConversationFiles {
  location: FilesLocation
  state: 'ok' | 'no_checkout'
  /** Plain words for `no_checkout`; never an error code. */
  message?: string | null
  has_checkout: boolean
  branch?: string | null
  paths: string[]
  /** Path -> A, M, D (or R) for what the branch changed since main; only for the checkout. */
  changed: Record<string, string>
}

/** The Files tab's listing. `location` undefined lets the Hub pick: the checkout when there is one. */
export function useConversationFiles(conversationId: string | null, location: FilesLocation | undefined) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<ConversationFiles>({
    queryKey: ['project', projectId, 'workspace', 'listing', conversationId, location ?? 'default'],
    queryFn: () =>
      getJson<ConversationFiles>(
        `/api/v1/projects/${projectId}/workspace/paths?conversation_id=${encodeURIComponent(conversationId as string)}` +
          (location ? `&location=${location}` : ''),
      ),
    enabled: isConfigured && !!projectId && !!conversationId,
    staleTime: 0,
  })
}

/** One live task this agent holds, and where that task's work happens. */
export interface TaskCheckoutInfo {
  task_id: string
  title?: string | null
  status: string
  branch: string
  path: string
  provisioned: boolean
  /**
   * True when this task's work began before per-task isolation, so it runs in the agent's own
   * checkout and has no directory of its own. Without saying so, an operator looking for the
   * task's checkout finds none and concludes the work was lost.
   */
  grandfathered: boolean
}

export interface AgentWorkspaceInfo {
  agent: string
  repo_root: string
  working_dir: string
  /** True when this agent gets its own git worktree; false when it shares the project checkout. */
  isolated: boolean
  branch?: string | null
  provisioned: boolean
  /** Set when isolation cannot be prepared — the same condition that refuses a turn. */
  unavailable_reason?: string | null
  /** The checkouts of the tasks this agent is holding. An agent working three tasks has three,
   *  and this panel used to show only the first. Absent on an older Hub. */
  task_checkouts?: TaskCheckoutInfo[]
}

/** Where one agent works on disk. Reading it provisions nothing: the Hub answers from the paths
 *  it would use, so an agent that has never run still says where it will work. */
export function useAgentWorkspace(agent: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<AgentWorkspaceInfo>({
    queryKey: ['project', projectId, 'worktrees', agent],
    queryFn: () =>
      getJson<AgentWorkspaceInfo>(`/api/v1/projects/${projectId}/worktrees/${agent}`),
    enabled: isConfigured && !!projectId && !!agent,
  })
}

/** One Hub-owned checkout under the project's repo root, and what it belongs to. */
export interface WorkspaceInfo {
  /** `'agent'` or `'task'`. Two namespaces share this list, and `name` alone cannot separate them. */
  kind: string
  name: string
  branch: string
  path: string
  /** A task checkout whose task was deleted: it held work, so it was kept (F836). */
  task_deleted?: boolean
}

/** `GET /worktrees`. `repository: false` is a project whose directory is not a git repository,
 *  which has no checkouts to list and never will until it is one (F249); `unavailable_reason` is
 *  the Hub's sentence for it. */
export interface WorktreeListing {
  repository: boolean
  unavailable_reason?: string | null
  worktrees: WorkspaceInfo[]
}

/**
 * Every provisioned checkout in the project, agent and task alike.
 *
 * Reading it provisions nothing — the Hub answers from git's own registration, so an empty list
 * means no checkout exists rather than that none was created for the asking.
 */
export function useWorktrees() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<WorktreeListing>({
    queryKey: ['project', projectId, 'worktrees'],
    queryFn: () => getJson<WorktreeListing>(`/api/v1/projects/${projectId}/worktrees`),
    enabled: isConfigured && !!projectId,
  })
}

/** One side of a conflict: `kind` is `'agent'`, `'task'` or `'main'` (the project's main branch,
 *  checked since F245), and `name` is the agent's name, the task's id, or the branch. */
export interface ConflictWorkspace {
  kind: string
  name: string
  branch: string
}

/** Two workspaces whose branches would not merge cleanly, and the files they collide on. */
export interface WorktreeConflict {
  workspaces: [ConflictWorkspace, ConflictWorkspace]
  paths: string[]
}

/** One thing the Hub detected or did about two tasks changing the same files (a `task_collisions` row). */
export interface HubAction {
  id: string
  kind: string
  task_id: string
  other_task_id?: string | null
  paths: string[]
  target?: string | null
  commit_sha?: string | null
  detail: string
  created_at: string
}

/** `GET /worktrees/conflicts`, shaped like `WorktreeListing` (F249). `hub_actions` is the last
 *  week of what the Hub detected and did, newest first. */
export interface ConflictListing {
  repository: boolean
  unavailable_reason?: string | null
  conflicts: WorktreeConflict[]
  hub_actions?: HubAction[]
}

/**
 * `GET /worktrees/conflicts` — every pair of Hub-owned branches that `git merge-tree` says would
 * conflict, each also checked against the main branch (F241: computed, correct, and read by
 * nothing until this).
 *
 * Keyed apart from `['project', id, 'worktrees', …]` on purpose: `useAgentWorkspace` keys one
 * agent's checkout as `['worktrees', <agent>]`, and an agent may be named `conflicts` (F248).
 * Every pair is a merge-tree, so this is not polled; `useSSE` refetches it on the events that
 * move a branch (F250).
 */
export function useWorktreeConflicts() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<ConflictListing>({
    queryKey: ['project', projectId, 'worktree-conflicts'],
    queryFn: () => getJson<ConflictListing>(`/api/v1/projects/${projectId}/worktrees/conflicts`),
    enabled: isConfigured && !!projectId,
  })
}
