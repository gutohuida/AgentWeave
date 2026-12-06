"""Project-scoped workspace-isolation read endpoints.

Read-only views over `worktrees.py`'s git state (task 5, design.md Decision 7): which
writing agents currently have an isolated checkout, and whether any Hub-owned branch
would conflict with another if combined — the "interface identifies which agents diverged"
half of hub-native-runtime's "Divergent changes surface as a conflict" scenario.

Since per-task isolation the conflict half no longer identifies *agents*: a branch can belong
to a task, and two of one agent's tasks can diverge from each other. It names workspaces, and
`ConflictInfo` says why.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ... import project_workspace, worktrees
from ...agent_roster import require_known_agent
from ...auth import get_project
from ...conversations import get_conversation_by_id, thread_of
from ...db.engine import get_session
from ...db.models import Conversation, Project, Task, TaskCollision
from ...launchability import get_agent_config
from ...task_transition_service import TERMINAL_STATUSES
from ...task_workspace import TASK_SCHEME

router = APIRouter(prefix="/worktrees", tags=["worktrees"])


class WorkspaceInfo(BaseModel):
    """One provisioned checkout, and what it belongs to (task 6.3).

    `kind` and `name` rather than `agent`, for the reason `ConflictInfo` gives below: since
    per-task isolation a checkout can belong to a task, and `name` alone puts two namespaces
    in one field with nothing to tell them apart. A task id is not an oddly-named agent.
    """

    kind: str
    name: str
    branch: str
    path: str
    #: A task checkout whose task no longer exists: deleting a task keeps a checkout that held
    #: work (F828), and nothing will release it when the task is approved or rejected (F836).
    task_deleted: bool = False
    #: Whose chat a `"thread"` checkout is (FR-17); None for the other kinds.
    agent: Optional[str] = None


class TaskCheckoutInfo(BaseModel):
    """One of an agent's live tasks, and where that task's work happens (task 6.4).

    `grandfathered` is the distinction the operator cannot otherwise draw. A task whose work
    began before per-task isolation keeps running in the agent's own checkout (design D4), so
    it has no directory of its own — and an operator looking for one and finding nothing would
    reasonably conclude the work was lost.
    """

    task_id: str
    title: Optional[str] = None
    status: str
    branch: str
    path: str
    provisioned: bool
    grandfathered: bool


class ThreadCheckoutInfo(BaseModel):
    """One of an agent's chats with a worktree of its own, and where it works (FR-17)."""

    conversation_id: str
    thread: str
    title: Optional[str] = None
    lifecycle: str
    branch: str
    path: str
    provisioned: bool


class AgentWorkspaceInfo(BaseModel):
    """Where one agent works on disk, without provisioning anything to find out.

    Asked with `conversation_id`, `working_dir` and `branch` are that conversation's: a chat with
    a worktree of its own works there on `thread/<agent>/<thread>`, not in the agent's own (FR-17).
    """

    agent: str
    repo_root: str
    working_dir: str
    isolated: bool
    branch: Optional[str] = None
    provisioned: bool = False
    unavailable_reason: Optional[str] = None
    # An agent working three tasks has three checkouts and this endpoint used to name one of
    # them, so the operator was shown a place two thirds of the work is not (task 6.4).
    task_checkouts: List[TaskCheckoutInfo] = []
    #: The agent's chats with a worktree of their own (FR-17).
    thread_checkouts: List[ThreadCheckoutInfo] = []


class ConflictWorkspaceInfo(BaseModel):
    """One side of a conflict: which checkout it is, and what that checkout belongs to."""

    kind: str
    name: str
    branch: str
    #: Whose chat a `"thread"` side is (FR-17); None for the other kinds.
    agent: Optional[str] = None


class ConflictInfo(BaseModel):
    """`workspaces`, not `agents` (task 6.2).

    A conflict is between two branches, and since per-task isolation a branch can belong to a
    task rather than to an agent — including two tasks held by the *same* agent, which a pair of
    agent names could only have reported as that agent conflicting with itself.
    """

    workspaces: Tuple[ConflictWorkspaceInfo, ConflictWorkspaceInfo]
    paths: List[str]


class WorktreeListing(BaseModel):
    """`GET /worktrees`: the checkouts, and whether this project can have any (F249).

    A bare list could not say "this project is not a repository": it answered `[]`, the same as a
    healthy repository with no checkouts, and the panel then promised checkouts that would never
    come. `repository` and `unavailable_reason` are the per-agent route's own answer, on the list.
    """

    repository: bool
    unavailable_reason: Optional[str] = None
    worktrees: List[WorkspaceInfo]


class HubAction(BaseModel):
    """One thing the Hub detected or did about two tasks changing the same files: a
    `task_collisions` row (`parallel-tasks-see-what-their-siblings-changed`, FR-9)."""

    id: str
    kind: str
    task_id: str
    other_task_id: Optional[str] = None
    paths: List[str]
    target: Optional[str] = None
    commit_sha: Optional[str] = None
    detail: str
    created_at: str


class ConflictListing(BaseModel):
    """`GET /worktrees/conflicts`, shaped like `WorktreeListing` for the same reason (F249)."""

    repository: bool
    unavailable_reason: Optional[str] = None
    conflicts: List[ConflictInfo]
    # What the Hub detected and did in the last week, newest first, at most 200. Read even when
    # the project is not a repository: the record outlives the checkouts.
    hub_actions: List[HubAction] = []


#: The window and cap of `ConflictListing.hub_actions`.
HUB_ACTIONS_DAYS = 7
HUB_ACTIONS_LIMIT = 200


async def _hub_actions(session: AsyncSession, project_id: str) -> List[HubAction]:
    since = datetime.now(timezone.utc) - timedelta(days=HUB_ACTIONS_DAYS)
    rows = (
        (
            await session.execute(
                select(TaskCollision)
                .where(
                    TaskCollision.project_id == project_id,
                    TaskCollision.created_at >= since,
                    TaskCollision.kind != "predicted_overlap",
                )
                .order_by(TaskCollision.sequence.desc())
                .limit(HUB_ACTIONS_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    return [
        HubAction(
            id=row.id,
            kind=row.kind,
            task_id=row.task_id,
            other_task_id=row.other_task_id,
            paths=list(row.paths or []),
            target=row.target,
            commit_sha=row.commit_sha,
            detail=row.detail or "",
            created_at=row.created_at.isoformat(),
        )
        for row in rows
    ]


def _not_a_repository(repo_root) -> str:
    return (
        f"{repo_root} is not a git repository (or git is not on the Hub's PATH), so agents here "
        "work in the project directory and no isolated checkout is made. A repository with at "
        "least one commit (`git init` and a first commit) would give each writing agent its own."
    )


async def _resolve_repo_root(project_id: str, session: AsyncSession):
    try:
        workspace = await project_workspace.resolve_project_workspace(session, project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return workspace.root


@router.get("", response_model=WorktreeListing)
async def list_worktrees(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> WorktreeListing:
    """List every Hub-owned checkout currently provisioned under this project's repo root —
    task checkouts as well as agent checkouts, each saying which it is (task 6.3).

    Reads git's own registration through `list_workspace_branches` rather than composing an
    answer from the pure path functions, so a checkout registered somewhere unexpected is
    absent instead of being reported at the location it does not occupy.

    **Provisions nothing**, the same promise `get_agent_workspace` makes below and for the same
    reason — stated here rather than merely kept, because this endpoint now has a second
    namespace to be tempted into materializing, and a listing that created what it reports would
    make opening a panel a write.
    """
    project_id, _ = project
    repo_root = await _resolve_repo_root(project_id, session)
    if not worktrees.is_git_repo(repo_root):
        return WorktreeListing(
            repository=False, unavailable_reason=_not_a_repository(repo_root), worktrees=[]
        )
    checkouts = sorted(worktrees.list_workspace_branches(repo_root), key=lambda w: (w.kind, w.name))
    task_ids = [w.name for w in checkouts if w.kind == "task"]
    existing = set(
        (
            await session.execute(
                select(Task.id).where(Task.project_id == project_id, Task.id.in_(task_ids))
            )
        ).scalars()
    )
    return WorktreeListing(
        repository=True,
        worktrees=[
            WorkspaceInfo(
                kind=workspace.kind,
                name=workspace.name,
                branch=workspace.branch,
                path=str(workspace.path),
                task_deleted=workspace.kind == "task" and workspace.name not in existing,
                agent=workspace.agent,
            )
            for workspace in checkouts
        ],
    )


@router.get("/conflicts", response_model=ConflictListing)
async def get_worktree_conflicts(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> ConflictListing:
    """Pairwise-check every provisioned Hub-owned branch against every other's with
    `git merge-tree` and report which workspaces diverge, and on which files. Task checkouts
    are included alongside agent checkouts, and each is also checked against the project's
    main branch, reported as a workspace of kind `"main"` (F245).
    """
    project_id, _ = project
    repo_root = await _resolve_repo_root(project_id, session)
    hub_actions = await _hub_actions(session, project_id)
    if not worktrees.is_git_repo(repo_root):
        return ConflictListing(
            repository=False,
            unavailable_reason=_not_a_repository(repo_root),
            conflicts=[],
            hub_actions=hub_actions,
        )
    # The branch integration merges into: the operator-accepted one, never a guess.
    project_row = await session.get(Project, project_id)
    main_branch = project_row.main_branch if project_row is not None else None
    # F246: a finished task's branch outlives its checkout, and stays in the check while its work
    # has not landed. Not a rejected task's: that work was refused and is not meant to land.
    open_task_ids = list(
        (
            await session.execute(
                select(Task.id).where(Task.project_id == project_id, Task.status != "rejected")
            )
        ).scalars()
    )

    def _check() -> List[worktrees.ConflictReport]:
        retained = worktrees.retained_task_branches(repo_root, open_task_ids, main_branch)
        return worktrees.detect_conflicts(repo_root, main_branch, retained)

    # Every pair is a `git merge-tree`, and the count grows with the square of the branches: in a
    # thread, not on the event loop every other request is waiting on (the round's review).
    reports = await asyncio.to_thread(_check)
    return ConflictListing(
        repository=True,
        conflicts=[
            ConflictInfo(
                workspaces=(
                    _conflict_workspace(report.workspaces[0]),
                    _conflict_workspace(report.workspaces[1]),
                ),
                paths=report.paths,
            )
            for report in reports
        ],
        hub_actions=hub_actions,
    )


def _conflict_workspace(workspace: worktrees.WorkspaceBranch) -> ConflictWorkspaceInfo:
    return ConflictWorkspaceInfo(
        kind=workspace.kind, name=workspace.name, branch=workspace.branch, agent=workspace.agent
    )


async def _thread_checkouts(
    session: AsyncSession, project_id: str, agent: str, repo_root
) -> List[ThreadCheckoutInfo]:
    """*agent*'s chats with a worktree of their own: open ones, and archived ones whose worktree
    is still on disk (FR-14 keeps one with unmerged work).

    Pure path functions, as `_task_checkouts`: nothing is provisioned. One row per thread -- its
    newest conversation, when a cutover carried the line of work on under a new id.
    """
    rows = (
        (
            await session.execute(
                select(Conversation)
                .where(
                    Conversation.project_id == project_id,
                    Conversation.agent == agent,
                    Conversation.own_worktree.is_(True),
                )
                .order_by(Conversation.sequence.desc())
            )
        )
        .scalars()
        .all()
    )
    checkouts: List[ThreadCheckoutInfo] = []
    seen = set()
    for conversation in rows:
        thread = thread_of(conversation)
        if thread is None or thread in seen:
            continue
        seen.add(thread)
        try:
            path = worktrees.thread_worktree_path(repo_root, agent, thread)
            branch = worktrees.thread_branch_name(agent, thread)
        except ValueError:
            continue
        if conversation.lifecycle != "open" and not path.exists():
            continue
        checkouts.append(
            ThreadCheckoutInfo(
                conversation_id=conversation.id,
                thread=thread,
                title=conversation.title,
                lifecycle=conversation.lifecycle,
                branch=branch,
                path=str(path),
                provisioned=path.exists(),
            )
        )
    return checkouts


async def _task_checkouts(
    session: AsyncSession, project_id: str, agent: str, repo_root
) -> List[TaskCheckoutInfo]:
    """The checkouts of the tasks *agent* is currently holding (task 6.4).

    **Live tasks only.** A terminal task's checkout has been released (design D5), so listing it
    would name a directory that is deliberately gone and read as something missing.

    Pure path functions throughout — `task_worktree_path` and `task_branch_name` compute, they do
    not create — so this keeps the endpoint's promise that opening a settings panel provisions
    nothing. `provisioned` is the honest answer for a task whose first turn has not run yet.
    """
    rows = (
        (
            await session.execute(
                select(Task)
                .where(
                    Task.project_id == project_id,
                    Task.assignee == agent,
                    Task.status.notin_(TERMINAL_STATUSES),
                )
                .order_by(Task.id)
            )
        )
        .scalars()
        .all()
    )

    checkouts: List[TaskCheckoutInfo] = []
    for task in rows:
        grandfathered = task.workspace_scheme != TASK_SCHEME
        if grandfathered:
            # No directory of its own: this task's turns run in the agent's own checkout, and
            # saying so is the whole point of the flag. Naming the agent's path here rather than
            # leaving it blank means the operator can still find the work.
            path = worktrees.worktree_path(repo_root, agent)
            branch = worktrees.branch_name(agent)
        else:
            try:
                path = worktrees.task_worktree_path(repo_root, task.id)
                branch = worktrees.task_branch_name(task.id)
            except ValueError:
                # An id this module would refuse to provision a checkout for cannot have one.
                # Skipped rather than reported with a path nothing occupies.
                continue
        checkouts.append(
            TaskCheckoutInfo(
                task_id=task.id,
                title=task.title,
                status=task.status,
                branch=branch,
                path=str(path),
                provisioned=path.exists(),
                grandfathered=grandfathered,
            )
        )
    return checkouts


# Declared after `/conflicts`, which would otherwise be claimed by this route's path parameter.
@router.get("/{agent}", response_model=AgentWorkspaceInfo)
async def get_agent_workspace(
    agent: str,
    conversation_id: Optional[str] = Query(None, max_length=64),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> AgentWorkspaceInfo:
    """Where *agent* works, and whether its isolated checkout exists yet.

    Deliberately does not call `ensure_worktree`: opening an agent's configuration must not
    provision anything. `worktree_path` and `branch_name` are pure, so the answer for an agent
    that has never run is "here is where it will work", which is the useful thing to say — an
    empty panel until the first turn would read as a page that failed to load.
    """
    project_id, _ = project
    try:
        worktrees.validate_agent_name(agent)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # F247: `get_agent_config` answers a usable dict for any name, so without this the route
    # described a workspace for an agent that was never created.
    await require_known_agent(session, project_id, agent)

    repo_root = await _resolve_repo_root(project_id, session)
    config = await get_agent_config(project_id, agent, session)
    isolated = worktrees.is_writing_agent(config)

    if not isolated:
        # A read-only agent shares the primary checkout by design — there is no branch to name
        # and nothing to provision, so saying "not provisioned" would imply something is missing.
        return AgentWorkspaceInfo(
            agent=agent,
            repo_root=str(repo_root),
            working_dir=str(repo_root),
            isolated=False,
            provisioned=True,
        )

    if not worktrees.is_git_repo(repo_root):
        # This agent shares the project directory, like a read-only one — but for a different
        # reason, and the difference is the only thing that tells the operator `git init` would
        # change it. So `isolated` is False (it will not get a branch, and reporting True would
        # promise one) and `provisioned` is True (nothing is missing), with the reason carrying
        # the distinction. Not a failure: the turn runs.
        return AgentWorkspaceInfo(
            agent=agent,
            repo_root=str(repo_root),
            working_dir=str(repo_root),
            isolated=False,
            provisioned=True,
            unavailable_reason=(
                f"{repo_root} is not a git repository, so there is no isolated checkout to "
                "give this agent. It works in the project directory, sharing it with any "
                "other agent here."
            ),
        )

    path = worktrees.worktree_path(repo_root, agent)
    branch = worktrees.branch_name(agent)
    if conversation_id is not None:
        # FR-17: the conversation's own worktree and branch, when it is a chat with one.
        conversation = await get_conversation_by_id(session, conversation_id)
        if (
            conversation is None
            or conversation.project_id != project_id
            or conversation.agent != agent
        ):
            raise HTTPException(
                status_code=404,
                detail=f"{conversation_id} is not a conversation of {agent} in this project",
            )
        thread = thread_of(conversation)
        if thread is not None:
            path = worktrees.thread_worktree_path(repo_root, agent, thread)
            branch = worktrees.thread_branch_name(agent, thread)
    # Task checkouts are listed only here, and that mirrors `takes_task_workspace` rather than
    # restating it: the two returns above are exactly the cases where no turn gets a task
    # workspace — a read-only agent, and a project that is not a repository — so listing task
    # checkouts there would name directories that will never exist.
    return AgentWorkspaceInfo(
        agent=agent,
        repo_root=str(repo_root),
        working_dir=str(path),
        isolated=True,
        branch=branch,
        provisioned=path.exists(),
        task_checkouts=await _task_checkouts(session, project_id, agent, repo_root),
        thread_checkouts=await _thread_checkouts(session, project_id, agent, repo_root),
    )
