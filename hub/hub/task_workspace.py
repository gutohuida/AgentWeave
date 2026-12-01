"""Which workspace a task-bound turn is entitled to, answered from the database (design D1, D4).

`worktrees` is deliberately independent of the DB/session layer, so somebody has to turn "this turn
is bound to task X" into the three plain values `worktrees.resolve_turn_workspace` takes — the task
id it may provision for, the commit its branch is cut from, and the commits its prerequisites
contributed. That is this module, and it is a module rather than another hundred lines of
`agent_trigger` because every one of those three answers has a rule behind it that is worth being
able to test on its own.

**It reads. It never writes.** In particular it never writes `Task.workspace_scheme`: that column is
stamped once by migration `0095` and by nothing else, which is the entire mechanism behind "the
grandfathered set can only shrink" (design D4). `test_task_workspace_scheme.py` scans this package
for every spelling of a write, so the rule is enforced rather than asserted.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, NamedTuple, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import blocking, dependency_gate, readable_ids, task_integration, worktrees
from .db.models import Project, Task, TaskDependency

if TYPE_CHECKING:
    from .main_sync import SyncState

logger = logging.getLogger(__name__)

#: The scheme a task created from here on gets: its own worktree on its own branch.
TASK_SCHEME = "task"

#: The scheme migration `0095` stamped onto every task that had already been worked when per-task
#: isolation shipped. Those tasks keep the shared per-agent checkout for the rest of their lives,
#: because the alternative is starting them clean from the integration base with their own prior
#: work missing (design D4).
AGENT_SCHEME = "agent"


class TurnWorkspace(NamedTuple):
    """What `worktrees.resolve_turn_workspace` needs, and nothing else.

    `task_id` is `None` for every turn that is not getting a task workspace — unbound, grandfathered,
    or carrying an id this product could not have minted. Collapsing those three into one value is
    deliberate: they are three reasons for the same answer, and the caller has no decision left to
    make between them.
    """

    task_id: Optional[str]
    base: Optional[str]
    #: `(prerequisite task id, commit)`: what a *new* branch takes in, each commit the work of the
    #: task named beside it, which its merge commit names (FR-4).
    prerequisites: Tuple[Tuple[str, str], ...]
    #: `(prerequisite task id, commit)` for prerequisites at `approved` only: what an *existing*
    #: branch takes in (F158). Unlike `prerequisites`, no unapproved prerequisite's evidence.
    approved: Tuple[Tuple[str, str], ...] = ()
    #: How a commit message names each task above, both ids (`readable_ids.commit_name`).
    names: Mapping[str, str] = {}


#: The answer for every turn that is not getting a task workspace.
UNBOUND = TurnWorkspace(None, None, ())


def takes_own_checkout(task: Optional[Task]) -> bool:
    """Does *task* get a checkout of its own, rather than the agent's shared one (design D8)?

    One implementation of the question, because two parties ask it. `resolve_turn_workspace_inputs`
    below asks it about the task a turn is bound to; `turn_scheduler` asks it about the tasks other
    queued entries name, to decide whether anything was actually starving behind a refused turn.
    A second copy in the scheduler is how the scheduler's idea of the workspace and the resolver's
    drift apart, which is the failure design D1 rejects one module over.

    Three refusals, and the caller has no decision left to make between them — see the resolver's
    docstring for what each one is. `None` is a refusal too: *no task* and *a task that does not
    take its own checkout* are the same answer to this question, and the scheduler reaches the first
    of them through an id that no longer resolves to a row.

    **The scheme check is spelled `!=` with an early `return False`, and it must stay that way.**
    `test_task_workspace_scheme.py` enforces "only migration 0095 writes this column" with a
    substring scan over lowercased source, and two of the four forms it looks for are contained in
    an equality comparison against this column while neither is contained in an inequality. That
    bluntness is the mechanism rather than a defect in it — the test's own docstring says a scan
    that tried to be cleverer would match its own prose — so the price is that reads of this column
    are written one way, and this is the way.
    """
    if task is None:
        return False
    if task.workspace_scheme != TASK_SCHEME:
        return False
    return _id_complaint(task) is None


def _id_complaint(task: Task) -> Optional[str]:
    """`validate_task_id`'s objection to *task*'s id, or `None` because it has none."""
    try:
        worktrees.validate_task_id(task.id)
    except ValueError as exc:
        return str(exc)
    return None


def _warn_when_the_id_is_why(task: Task) -> None:
    """Say out loud the one refusal a bool cannot carry out to its caller (design D8).

    `takes_own_checkout` returns three answers as one, and that is right for both callers — but one
    of the three deserves a line in the log and the other two do not. An unbound turn and a
    grandfathered task are shapes this product expects; an id `validate_task_id` refuses is a row
    that arrived some other way. So the resolver re-asks the single question whose answer is a
    sentence rather than a fact.

    Silent for a grandfathered task, whose scheme decided the answer before the id was looked at at
    all — exactly as the one combined branch this replaced was. The scheduler does not call this:
    it is inspecting a queue rather than running a turn, and "its turns run in the per-agent
    checkout" is a statement about a turn that is starting.
    """
    if task.workspace_scheme != TASK_SCHEME:
        return
    complaint = _id_complaint(task)
    if complaint is None:
        return
    logger.warning(
        "task %s cannot be given its own workspace (%s); its turns run in the per-agent "
        "checkout, as they did before per-task isolation",
        task.id,
        complaint,
    )


async def resolve_turn_workspace_inputs(
    session: AsyncSession,
    *,
    project_id: str,
    repo_root: Path,
    task: Optional[Task],
) -> TurnWorkspace:
    """The task id, base and prerequisite commits for *task*'s workspace.

    Three ways to get `UNBOUND`, and each is a decision rather than a fallback:

    1. **No task.** The turn is chat, exploration, a question or scheduled work, and gets the
       agent's own workspace (design D3).
    2. **A grandfathered task** (`workspace_scheme == 'agent'`). Read, never recomputed — R1
       proposed deciding this live from a prior run's `snapshot_commit_sha` and it was wrong in both
       halves, in the direction that loses an agent's own work (design D4).
    3. **A task id `validate_task_id` refuses.** Measured rather than anticipated: ids the product
       mints are `task-` followed by hex (`short_id`), but nothing in the schema enforces that, and a
       row that arrived another way must not be able to take every turn on it out. Refusing the turn
       would be an outage; a task branch cannot be cut for an id that cannot become a ref and a path.
       So the turn runs where it ran before — today's behaviour, which is what grandfathering
       already means — and it is logged, because unlike (1) and (2) it is not a shape this product
       expects to see.
    """
    if task is None:
        return UNBOUND
    if not takes_own_checkout(task):
        _warn_when_the_id_is_why(task)
        return UNBOUND

    prerequisites, approved = await _prerequisite_commits(session, task, repo_root)
    named_ids = {task.id, *(pair[0] for pair in (*prerequisites, *approved))}
    return TurnWorkspace(
        task_id=task.id,
        base=await integration_base(session, project_id, repo_root),
        prerequisites=prerequisites,
        approved=approved,
        names={
            row.id: readable_ids.commit_name(row.id, row.readable_id)
            for row in await session.execute(
                select(Task.id, Task.readable_id).where(Task.id.in_(named_ids))
            )
        },
    )


#: The task event saying its checkout started from the remote's main, not the local one
#: (`local-and-github-main-stay-in-sync`, FR-10): `{"task_id", "local", "remote_tip", ...}`.
TASK_BASE_FROM_REMOTE = "task_base_from_remote"


def start_from_shared_main(
    inputs: TurnWorkspace, synced: Optional["SyncState"]
) -> Tuple[TurnWorkspace, Optional[Dict[str, Any]]]:
    """Where a new task checkout is cut, given the sync that ran for it (FR-10, D2, D7).

    No sync (the project does not sync, FR-12), or one that left the two mains one commit: the base
    stands, since it names the local main and the remote holds the same commit. A sync that could
    not make them equal -- split, protected, unreachable, a dirty checkout -- but knows the remote's
    main: the checkout starts from the remote's main as fetched, which is what the work will land
    on, and the second value is the note the task carries (`TASK_BASE_FROM_REMOTE`). Pure."""
    from . import main_sync

    if synced is None or synced.state == main_sync.EQUAL:
        return inputs, None
    tip = synced.remote_tip
    if not tip or tip == synced.local:
        return inputs, None
    note = {
        "task_id": inputs.task_id,
        "local": synced.local,
        "remote_tip": tip,
        "remote": synced.remote,
        "branch": synced.branch,
        "state": synced.state,
        "reason": synced.reason or None,
    }
    return inputs._replace(base=tip), note


def base_from_remote_sentence(note: Mapping[str, Any]) -> str:
    """What the task's turn is told when its checkout started from the remote's main (FR-10)."""
    remote, branch = note.get("remote") or "the remote", note.get("branch") or "main"
    local = (note.get("local") or "")[:12] or "absent"
    why = f" ({note['reason']})" if note.get("reason") else ""
    return (
        f"Main is split: the local {branch} ({local}) and {remote}'s "
        f"({str(note.get('remote_tip'))[:12]}) could not be made one commit{why}, so this "
        f"checkout started from {remote}'s {branch} as fetched, which is what this work lands on."
    )


async def approved_prerequisite_commits(
    session: AsyncSession, task: Task, repo_root: Path
) -> Tuple[Tuple[str, str], ...]:
    """The `(prerequisite, commit)` pairs *task*'s own checkout takes in on every turn (F158), for a
    task that has one; empty otherwise. What approval asks its branch to contain (F695), from the
    same query the turn's top-up uses, so the two cannot name different commits."""
    if not takes_own_checkout(task):
        return ()
    _, approved = await _prerequisite_commits(session, task, repo_root)
    return approved


async def integration_base(session: AsyncSession, project_id: str, repo_root: Path) -> str:
    """What a task branch is cut from: the branch approval will merge *into* (design D1).

    `Project.main_branch` when it is set **and resolves**, and the project checkout's `HEAD`
    otherwise. Both halves matter. Cutting from `HEAD` unconditionally — which is what
    `ensure_worktree` does for an agent branch — makes the merge base with the integration target
    whatever branch or detached commit the operator's checkout happens to be sitting on. And a
    `main_branch` naming a ref this repository does not have would fail the `worktree add` outright,
    turning a stale setting into a refused turn where today's behaviour is available and harmless.
    """
    project = await session.get(Project, project_id)
    main_branch = project.main_branch if project is not None else None
    if main_branch and await blocking.run(task_integration.branch_exists, repo_root, main_branch):
        return main_branch
    return "HEAD"


async def _prerequisite_commits(
    session: AsyncSession, task: Task, repo_root: Path
) -> Tuple[Tuple[Tuple[str, str], ...], Tuple[Tuple[str, str], ...]]:
    """Every `(prerequisite, commit)` *task*'s direct prerequisites contributed, in a stable order —
    and, second, those of prerequisites at `approved`, which an existing branch takes in.

    **Each commit is the prerequisite's own** (`a-task-s-checks-and-merges-use-its-own-work-...`,
    FR-3): `merge_targets` names only evidence the prerequisite recorded, so a commit of a task the
    dependent does not depend on -- one serving a requirement with the prerequisite -- is never
    brought in, nor required at approval. The pair carries the producing task to the merge's label.

    **Direct only, and that is sufficient rather than approximate.** If A → B → C and each link was
    provisioned under this scheme, B's branch already carries A's work, so merging B's commits into
    C brings A's along (design D1, "transitivity is free"). A grandfathered link breaks that chain,
    which is why grandfathering is per-task and self-extinguishing.

    The commits come from `task_integration.merge_targets`, which is already exactly this question —
    *what would approving this task have merged*. Calling it rather than restating it is the point:
    "which commit is this task's work" having two implementations is the drift that produced F58 in
    the first place, and that argument is what moved this from `integration_targets` to
    `merge_targets` (design D12) once a second answer to the same question existed.

    **Why this is not merely nicer.** `task-dependencies` SHALLs that a task's isolated checkout
    contains the work of every prerequisite it was permitted to start on, *"whether or not that work
    reached the project's main branch"* — and it names the dirty and parked checkouts
    (`task_integration.py:329-335`, both of which skip the merge while approval stands) as the
    reasons the requirement exists. An evidence-free loop task's prerequisite work would otherwise
    reach its successor only through the main branch, which is the exact dependence that sentence
    forbids.

    **The `approved` filter is load-bearing, and it applies to the branch-tip route only.** This
    function's previous docstring defended `integration_targets` on the grounds that anything else
    *"would carry work nobody accepted into a checkout an agent is about to write in"*. On the
    evidence route that filter is automatic — nothing is a target until a reviewer accepts it, at
    any status. On the branch-tip route there is no automatic filter at all: an in-progress
    prerequisite's tip is a real commit, and on that route approval *is* the acceptance, which is
    why the status check restores exactly the property the sentence above is defending.

    **Applying it to both routes would have been a regression, and F159 is why** (design D12 said
    to, unconditionally; found while implementing it). The dependency gate does not make a
    prerequisite `approved` by the time this runs: a task branch is cut at **dispatch**
    (`pending -> assigned`), one edge before the gate fires, and `agent_trigger` consults no
    dependency gate at all (F158). So at the moment prerequisites are seeded, an unapproved
    prerequisite carrying accepted evidence is the ordinary case, not an exotic one — and it seeds
    that checkout today. A blanket status check would have stopped it, breaching the same
    requirement D12 exists to satisfy, in the other direction.

    Resolved on every task-bound turn: the first answer seeds a branch being created, the second
    tops up one that exists (F158, `a-task-checkout-catches-up-with-its-approved-prerequisites`).
    Only `approved` prerequisites are chased into an existing branch — a prerequisite still being
    worked would otherwise push unapproved work into a checkout an agent is writing in, the property
    F159's paragraph above defends. It costs one query for a task with no prerequisites at all.
    """
    prerequisites = (
        (
            await session.execute(
                select(Task)
                .join(TaskDependency, TaskDependency.depends_on_task_id == Task.id)
                .where(TaskDependency.task_id == task.id)
                # Deterministic, so the merge order of two prerequisites is a property of the data
                # rather than of the database's row order.
                .order_by(Task.id)
            )
        )
        .scalars()
        .all()
    )
    commits: List[Tuple[str, str]] = []
    approved: List[Tuple[str, str]] = []
    for prerequisite in prerequisites:
        governed = await task_integration.evidence_governs(session, prerequisite)
        is_approved = prerequisite.status == dependency_gate.MET_STATUS
        if not governed and not is_approved:
            continue
        for target in await task_integration.merge_targets(session, prerequisite, repo_root):
            if target.commit_sha and target.commit_sha not in {sha for _, sha in commits}:
                commits.append((prerequisite.id, target.commit_sha))
            if is_approved and target.commit_sha:
                pair = (prerequisite.id, target.commit_sha)
                if pair not in approved:
                    approved.append(pair)
    return tuple(commits), tuple(approved)
