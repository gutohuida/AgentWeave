"""Putting approved work into the product.

Approval is the moment the system records that work is good. Until this module existed, that was all
it recorded: the work stayed on the agent's branch, `master` kept whatever it had, and "approved" and
"shipped" were unrelated facts. B3 made the gap reportable (`verified, not integrated`); this closes
it.

Three rules shape everything here, and each exists because the naive version damages a repository:

**Merge a commit, never a branch.** `worktrees.branch_name` is per *agent*, so one builder's branch
carries every task it ever worked on. Merging the branch when one task is approved would ship the
others. The accepted evidence already names the commit the work was demonstrated at; that is what
goes in, and anything committed after it stays out.

**Never merge into a branch nobody named.** `requirement_evidence.MAIN_BRANCH_NAMES` guesses, and is
right to — a wrong guess in a read-only report costs an `unknown`. A wrong guess here writes commits
into a branch the operator did not choose, so the target is explicit configuration or there is no
merge.

**Never push.** No remote is contacted by anything in this file. That is what keeps the whole
feature unable to damage anything shared, and it is asserted by test as well as by intent.
"""

from __future__ import annotations

import contextvars
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Collection, Dict, List, Optional, Tuple

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import blocking, git_facts, requirement_evidence, traces, worktrees
from .db.models import (
    EvidenceFootprint,
    RequirementEvidence,
    Task,
    TaskIntegration,
    TaskRequirementLink,
)
from .subprocess_windows import no_console_kwargs
from .utils import short_id

logger = logging.getLogger(__name__)

MERGED = "merged"
SKIPPED = "skipped"
FAILED = "failed"

# Why nothing was merged, in words that name the thing the operator would change. Each is a state of
# the world rather than an error: none of them means anything went wrong, and approval succeeds
# through all of them.
NO_MAIN_BRANCH = "this project has no main branch set — choose one in the project's settings"
# The approval preview's answer when git itself failed (a timeout, or git missing): not "nothing to
# merge", which would be false for a task that may well have a branch, and never a 500
# (`the-approval-preview-asks-the-gates-merge-question`, D1).
GIT_UNANSWERED = (
    "the Hub could not ask git what approval would merge; approval asks again when pressed"
)
NOT_A_REPOSITORY = "this project is not a git repository, so there is nothing to merge"
# A `failed` reason, not a skip: git could not be read for a project the Hub has already worked in
# through git (F820), so the row is retryable and quotes git's own words.
GIT_UNREADABLE = "git could not be read in the project's folder, so nothing was merged: {error}"
NOTHING_TO_MERGE = "no accepted evidence names a commit, so there is nothing to merge"
# Both of these used to end "and the next approval will merge". By the time the operator reads one
# the task is already `approved`, and restating a status is deliberately a no-op — so following the
# instruction provably did nothing: the request succeeded, no attempt was recorded, and the main
# branch did not move. Measured on 2026-08-14. They name the retry instead, which is on screen
# already: `TaskIntegrationNote.tsx` renders "Try again" for both.
CHECKOUT_DIRTY = (
    "the project's checkout has uncommitted changes to tracked files — commit or stash them, "
    "then retry the integration"
)
CHECKOUT_ELSEWHERE = (
    "the project's checkout is on {current}, not {target} — switch to {target}, then retry the "
    "integration"
)
# Not a failure, and emphatically not a merge. `git merge <ancestor>` prints "Already up to date",
# exits 0 and creates nothing, so without this guard a no-op was recorded as work reaching the
# product — which is the one thing this record exists to distinguish.
ALREADY_INTEGRATED = "{commit} is already in {target}; there was nothing to merge"
# The evidence-free route's own empty answer. Distinct from `NOTHING_TO_MERGE`, which is a statement
# about *evidence* and would be a lie for a task whose merge evidence does not govern: it covers a
# grandfathered task (one migration `0095` stamped onto the per-agent scheme), a task whose turn
# never provisioned a checkout,
# and a branch deleted by hand. Deliberately does not fall back to the agent branch — that branch
# carries every task the agent ever worked on, which is the one thing this module refuses to merge.
NO_TASK_BRANCH = "this task has no branch of its own, so there is nothing to merge"
# Built where the failure happens (`task_transition_service.integrate_task`), stated here so it is
# one of the reasons `SKIP_REASONS` enumerates rather than a sentence only the classifier's absence
# would notice.
WORKSPACE_UNAVAILABLE = "the project's workspace is unavailable: {error}"

#: Every reason a `SKIPPED` row can carry, as templates. The point is totality, not lookup: a test
#: asserts `is_retryable` answers for each member, so a tenth reason added later without a
#: classification fails the suite instead of quietly losing — or gaining — a button.
SKIP_REASONS = (
    NO_MAIN_BRANCH,
    NOT_A_REPOSITORY,
    NOTHING_TO_MERGE,
    NO_TASK_BRANCH,
    CHECKOUT_DIRTY,
    CHECKOUT_ELSEWHERE,
    ALREADY_INTEGRATED,
    WORKSPACE_UNAVAILABLE,
)

#: The stems of the skip reasons a retry can clear, matched rather than compared (design D7). Three
#: of the reasons above are `.format()` templates, so a dict keyed on the constants would classify
#: six and drop the rest into "unclassified" — which under the inverted default below means no
#: button on a dirty checkout, the single most retryable outcome there is.
_RETRYABLE_STEMS = (
    "the project's checkout has uncommitted changes",
    "the project's checkout is on ",
    "the project's workspace is unavailable",
)


def is_retryable(outcome: str, reason: str) -> bool:
    """Would pressing "Try again" have any chance of a different answer (design D7)?

    **The default inverts.** Today an unrecognised reason gets a button; here it gets none. The
    failure being fixed is precisely a button appearing on a reason nobody thought about, so a skip
    whose reason is not classified is not retryable until somebody decides it is. `SKIP_REASONS`'
    totality test is what makes that safe rather than merely stricter.

    `FAILED` is answered **on the outcome, before the reason is consulted at all**: a failed row
    carries git's own stderr and can never be matched. It is retryable whatever it says — the merge
    was tested clean at approval, so reaching a failure means the world moved, and it can move back.

    The four unretryable skips are not oversights. `NO_MAIN_BRANCH` is re-attempted by saving the
    setting, and a button here would race it; `NOT_A_REPOSITORY` is nothing this screen can change;
    `NOTHING_TO_MERGE` means no commit was ever recorded, and accepting evidence re-attempts by
    itself; `NO_TASK_BRANCH` and `ALREADY_INTEGRATED` describe facts a repeat cannot alter.
    """
    if outcome == FAILED:
        return True
    if outcome != SKIPPED:
        return False
    return any(stem in reason for stem in _RETRYABLE_STEMS)


# How long one git spawn may take. A `ContextVar` so a diagnostic read (the approval-hold predicate,
# `requirement_gate.approval_held_for_operator`) can bound its own spawns at
# `DIAGNOSTIC_GIT_TIMEOUT_SECONDS` without changing the transition's or `integrate`'s 60 seconds.
# `asyncio.to_thread` copies the context, so a spawn moved off the loop reads the caller's value.
GIT_TIMEOUT_SECONDS: contextvars.ContextVar[int] = contextvars.ContextVar(
    "git_timeout_seconds", default=60
)
DIAGNOSTIC_GIT_TIMEOUT_SECONDS = 5

#: Evidence ids read as accepted though still awaiting: the pieces an approval's verdict is about to
#: accept, while the approval asks its git questions before its first write
#: (`approved-work-merges-in-batches`, D3). Empty everywhere else.
ASSUMED_ACCEPTED: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "assumed_accepted", default=frozenset()
)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return traces.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_SECONDS.get(),
        check=False,
        **no_console_kwargs(),
    )


def repository_fault(root: Path) -> Optional[str]:
    """None when *root* is a work tree; otherwise what git said, for a row that must quote it.

    A root once found to be a work tree is remembered while its directory exists (`git_facts`,
    D4); a fault never is, so a passing one (F820) is asked again next time."""

    def _ask() -> Optional[str]:
        result = _git(root, "rev-parse", "--is-inside-work-tree")
        if result.returncode == 0 and result.stdout.strip() == "true":
            return None
        return (result.stderr or result.stdout).strip()[:2000] or "git did not answer"

    if not Path(root).is_dir():
        return _ask()
    return git_facts.fact(
        ("work-tree", git_facts.root_key(root)), _ask, keep=lambda fault: fault is None
    )


def _verified(root: Path, ref: str) -> Optional[str]:
    """`git rev-parse --verify <ref>`: the commit id *ref* names, or None."""
    result = _git(root, "rev-parse", "--verify", ref)
    return (result.stdout.strip() or None) if result.returncode == 0 else None


def resolve(root: Path, ref: str) -> Optional[str]:
    """*ref* as a commit id, resolved once per read request (`git_facts.resolved`)."""
    return git_facts.resolved(root, ref, lambda: _verified(root, ref))


def is_repository(root: Path) -> bool:
    return repository_fault(root) is None


async def repository_proof(session: AsyncSession, task: Task, root: Path) -> bool:
    """Does the Hub already hold something only a working git produced for *task* (F820)?

    `is_repository` answers False for any git failure, and a `.git` moved aside, locked, or a git
    off the PATH for a few seconds looks exactly like a folder that never was a repository. Told
    apart by what exists independently of git's answer now: the task's own worktree directory
    (only `git worktree add` makes it), or evidence whose footprint names a commit. Either one means the
    skip "this project is not a git repository" would be false, and permanent on a screen that
    offers no Retry; the caller records a retryable failure instead.
    """
    try:
        if worktrees.task_worktree_path(root, task.id).exists():
            return True
    except (ValueError, OSError):
        pass
    return any(
        [
            await _targets(session, task, requirement_evidence.ACCEPTED),
            await _targets(session, task, requirement_evidence.AWAITING),
        ]
    )


def detect_main_branch(root: Path) -> Optional[str]:
    """A *suggestion* for the project's main branch, never an assignment.

    Reuses the same names, in the same order, that reporting already tries. The difference between
    this and `requirement_evidence.is_reachable_from_main` is not the guess — it is that nothing
    here acts on the answer until an operator has accepted it.
    """
    if not is_repository(root):
        return None
    for name in requirement_evidence.MAIN_BRANCH_NAMES:
        if _git(root, "rev-parse", "--verify", name).returncode == 0:
            return name
    return None


def branch_exists(root: Path, branch: str) -> bool:
    return resolve(root, branch) is not None


def current_branch(root: Path) -> Optional[str]:
    result = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def has_uncommitted_changes(root: Path, hub_written: Collection[str] = ()) -> bool:
    """Whether *tracked* files have uncommitted modifications.

    *hub_written* names files whose modification is the Hub's own write, byte for byte (F515): a
    document's phase re-render rewrites a file the operator may have committed, and counting that
    blocked every merge of the document's own tasks with a reason naming work that was not theirs.
    Exempting them is as safe as the untracked case below: a merge that would touch one is refused
    by git, and recorded as a failure.

    Untracked files are deliberately not counted. The Hub writes specification documents into the
    project directory, so a project that has ever had a document has untracked content essentially
    permanently — counting it would skip almost every merge, and the reason given would name a
    condition the operator cannot clear without committing files the Hub put there.

    Untracked files are also not a hazard: `git merge` only refuses over one it would overwrite, and
    that refusal is caught and recorded as a failure rather than corrupting anything.
    """
    result = _git(root, "status", "--porcelain", "--untracked-files=no")
    if result.returncode != 0:
        return False
    exempt = set(hub_written)
    # `XY path`, or `XY old -> new` for a rename: a rename is never the Hub's write.
    return any(line[3:] not in exempt for line in result.stdout.splitlines() if line.strip())


@dataclass
class Target:
    """One commit to integrate, and the branch it was produced on.

    The three optional fields are for saying *whose* commit this is, and are populated on both
    paths because the accepted path carries them harmlessly. They exist because a refusal has to
    name each piece of evidence it is waiting on, with a route back to its cause: the evidence row,
    the requirement it demonstrates, and the task that recorded it — the task being approved, or
    none, since another task's evidence is never this task's work (`_targets`).

    `requirement_id` is the `spec_requirements.id` foreign key, not the human identifier. The
    identifier lives on `SpecRequirement`, which this module deliberately does not import: reaching
    it would add a join to the *merge* query for a field only a sentence uses. `requirement_gate`
    already imports `SpecRequirement` and resolves it where the sentence is composed.
    """

    commit_sha: str
    branch: Optional[str] = None
    evidence_id: Optional[str] = None
    requirement_id: Optional[str] = None
    task_id: Optional[str] = None


async def _targets(session: AsyncSession, task: Task, review_state: str) -> List[Target]:
    """Every footprint for *task* in *review_state* that names a commit, oldest first, undeduplicated.

    The **filter**, shared by the two callers below so that the refusal and the merge cannot come to
    disagree about what counts. That shared property is exact: the refusal fires precisely when
    acceptance would produce a target that does not exist now. Two independently-written queries
    would drift, and a filter added to one and not the other produces either a refusal nothing can
    clear or a silent non-merge — which is the defect this whole capability exists to end.

    Evidence is reached through `TaskRequirementLink`, and only evidence this task recorded
    counts: **a task's work
    is its own commits** (`a-task-s-checks-and-merges-use-its-own-work-...`, FR-1, D1). A
    requirement is shared by design -- a drive task serves every requirement it drives -- and a
    commit is not, so evidence another task recorded against a shared requirement is that task's
    work and lands through that task's approval alone.

    The empty-`commit_sha` guard belongs to the filter and lives here, although it sat inside
    `integration_targets`' reduction loop until this function existed. Left there, a `git` footprint
    whose `commit_sha` is `""` would refuse an approval that the merge would then silently ignore.

    F520 first let another task's evidence count "once that task is approved". That clause is
    retired (operator, 2026-10-29): it made a sibling's commit the completion check's target, so a
    pass of the sibling's tree was reused for work that broke two tests, and it made a dependent's
    approval wait for a commit of a task it did not depend on. Taskless evidence can establish
    requirement coverage but cannot supply anybody's merge target (F1168).
    """
    assumed = ASSUMED_ACCEPTED.get()
    state_matches = RequirementEvidence.review_state == review_state
    if assumed and review_state == requirement_evidence.ACCEPTED:
        state_matches = or_(state_matches, RequirementEvidence.id.in_(sorted(assumed)))
    elif assumed and review_state == requirement_evidence.AWAITING:
        state_matches = state_matches & RequirementEvidence.id.not_in(sorted(assumed))
    rows = (
        await session.execute(
            select(EvidenceFootprint, RequirementEvidence)
            .join(
                RequirementEvidence,
                RequirementEvidence.id == EvidenceFootprint.evidence_id,
            )
            .join(
                TaskRequirementLink,
                TaskRequirementLink.requirement_id == RequirementEvidence.requirement_id,
            )
            .where(
                TaskRequirementLink.task_id == task.id,
                RequirementEvidence.project_id == task.project_id,
                state_matches,
                EvidenceFootprint.kind == "git",
                EvidenceFootprint.commit_sha.is_not(None),
                RequirementEvidence.task_id == task.id,
                RequirementEvidence.kind != "operator_signoff",
            )
            .order_by(EvidenceFootprint.observed_at.asc())
        )
    ).all()
    return [
        Target(
            commit_sha=footprint.commit_sha,
            branch=footprint.branch,
            evidence_id=evidence.id,
            requirement_id=evidence.requirement_id,
            task_id=evidence.task_id,
        )
        for footprint, evidence in rows
        # Task identity above and branch reachability in merge_targets establish ownership.
        # A descriptive locator does not invalidate the task's own recorded commit.
        if footprint.commit_sha
    ]


async def integration_targets(session: AsyncSession, task: Task) -> List[Target]:
    """The commits to integrate for *task*: the newest accepted footprint per distinct branch.

    Only `accepted` evidence contributes. Evidence still awaiting review has not been judged, and
    rejected evidence has been judged the other way — merging on the strength of either would make
    the review that gates the merge decorative.

    A `paths` footprint contributes nothing: there is no commit, so there is nothing that could be
    merged. That is a supported project shape, not a degraded one.
    """
    # Ordered oldest-first, so the last write per branch leaves the newest commit standing. One
    # target per branch: work produced on two branches has to be merged twice, and silently
    # dropping one of them would integrate half of what was approved.
    newest: Dict[Optional[str], Target] = {}
    for target in await _targets(session, task, requirement_evidence.ACCEPTED):
        newest[target.branch] = target
    return list(newest.values())


def _is_proper_ancestor(root: Path, commit: str, of: str) -> bool:
    """Whether *commit* is a different commit that *of* contains. An unanswerable probe is False."""
    return commit != of and requirement_evidence.is_reachable_from(root, commit, of) is True


def reduce_by_ancestry(root: Path, accepted: List[Target]) -> List[Target]:
    """The accepted targets (oldest observation first) reduced the way approval merges them.

    A named line of work keeps one target: an incoming commit replaces the incumbent unless it is a
    proper ancestor of it (a reviewer's later footprint at an older commit must not displace the
    author's newer one); where neither contains the other, the later observation wins, as
    `integration_targets` does. Footprints naming no line of work (`""` or NULL) share nothing but
    a missing name, so only a proper ancestor of another kept commit is dropped and every other
    commit is kept; an unanswerable probe keeps both.
    """
    named: Dict[str, Target] = {}
    unnamed: List[Target] = []
    for target in accepted:
        if target.branch:
            incumbent = named.get(target.branch)
            if incumbent is None or not _is_proper_ancestor(
                root, target.commit_sha, incumbent.commit_sha
            ):
                named[target.branch] = target
            continue
        if any(_is_proper_ancestor(root, target.commit_sha, kept.commit_sha) for kept in unnamed):
            continue
        unnamed = [
            kept
            for kept in unnamed
            if kept.commit_sha != target.commit_sha
            and not _is_proper_ancestor(root, kept.commit_sha, target.commit_sha)
        ]
        unnamed.append(target)
    return [*named.values(), *unnamed]


async def awaiting_targets(session: AsyncSession, task: Task) -> List[Target]:
    """Every piece of *task*'s evidence that names a commit and is still waiting to be judged.

    Shares `integration_targets`' filter and deliberately **not** its per-branch reduction. Keying by
    branch answers *what do I merge* — one merge per branch, because merging two commits from the
    same branch twice is pointless. This function is not deciding anything about merging; it is
    enumerating what has not been judged, and a refusal built on it must name each waiting piece
    rather than only how many there are. Two awaiting rows on one branch — one agent, one task, two
    sittings — would collapse to one under the reduction, and the refusal would name one of the two.

    The property the shared filter buys survives the split whole, because that property is about
    **non-emptiness**: a per-branch dedup of a non-empty list is non-empty, so both reductions are
    empty on exactly the same row sets. Sharing the filter buys all of it; the reduction was never
    carrying any.
    """
    return await _targets(session, task, requirement_evidence.AWAITING)


def task_branch_tip(root: Path, task_id: str) -> Optional[str]:
    """The commit at the head of *task_id*'s own branch, or None if it has none (design D6).

    `worktrees.task_branch_name` validates the id and raises for one the product did not mint. That
    is caught rather than propagated, for the reason `task_workspace` already gives about foreign
    ids: an id this module cannot name a branch for simply has no branch, and the caller's answer
    is `NO_TASK_BRANCH` either way — not a 500 in the middle of an approval that has already
    happened.
    """
    try:
        branch = worktrees.task_branch_name(task_id)
    except ValueError:
        return None
    return resolve(root, f"refs/heads/{branch}")


def task_commits_nothing_merges(
    root: Path, task_id: str, main_branch: str, merge_shas: List[str]
) -> tuple[Optional[str], List[str]]:
    """`(branch, commits)`: the commits on *task_id*'s own branch that are on neither *main_branch*
    nor inside any of *merge_shas* -- work approving would leave behind (F681). Oldest first.

    No commits where the task has no branch or git cannot answer: an unknown is not a refusal.

    **A clean merge commit carries no work of its own, so it is not work left behind**
    (task-5cae616b4bd4). The Hub's own "Bring in approved prerequisite work" merge moves a task
    branch past the commit its accepted evidence names; counting that merge here refused every
    approval after it, so the author re-recorded and the reviewer re-accepted the same work -- three
    times on one task. A two-parent merge whose tree is exactly what git's merge of its parents
    produces adds nothing its parents do not hold, and each parent is still judged on its own: one
    on main or inside a merge target is landed, and any other is listed here as before. A merge
    with *any* change of its own (an edited or resolved file) is not that merge and stays listed,
    as does anything git cannot verify.
    """
    tip = task_branch_tip(root, task_id)
    if tip is None:
        return None, []
    branch = worktrees.task_branch_name(task_id)
    # For commit ids the answer is a fact (`git_facts`, D4); the main branch is resolved first.
    main_sha = resolve(root, main_branch) if main_branch else None
    refs = [ref for ref in [main_sha or main_branch, *merge_shas] if ref]

    def _ask() -> Optional[List[str]]:
        excluded = [f"^{ref}" for ref in refs]
        result = _git(root, "rev-list", "--reverse", "--parents", tip, *excluded, "--")
        if result.returncode != 0:
            return None
        commits: List[str] = []
        for line in result.stdout.splitlines():
            fields = line.split()
            if not fields:
                continue
            sha, parents = fields[0], fields[1:]
            if len(parents) == 2 and _is_clean_merge_of(root, sha, parents[0], parents[1]):
                continue
            commits.append(sha)
        return commits

    if all(git_facts.is_full_sha(ref) for ref in [tip, *refs]):
        key = ("left-behind", git_facts.root_key(root), tip, tuple(refs))
        commits = git_facts.fact(key, _ask, keep=lambda answer: answer is not None)
    else:
        commits = _ask()
    return branch, list(commits or [])


def _is_clean_merge_of(root: Path, commit: str, first: str, second: str) -> bool:
    """Whether *commit*'s tree is exactly git's own clean merge of *first* and *second*.

    `merge-tree --write-tree` is plumbing (see `would_conflict`): it writes only objects, so asking
    changes no checkout. False for a conflicting merge, any difference, or a git that cannot
    answer -- the caller then keeps the commit listed, which is the conservative reading.
    """
    merged = _git(root, "merge-tree", "--write-tree", first, second)
    if merged.returncode != 0:
        return False
    lines = merged.stdout.split()
    if not lines:
        return False
    own = _git(root, "rev-parse", "--verify", f"{commit}^{{tree}}")
    return own.returncode == 0 and own.stdout.strip() == lines[0]


async def task_has_requirement_links(session: AsyncSession, task: Task) -> bool:
    """Is this task wired into the evidence chain at all (design D11, task 4.3c)?

    An existence check on `TaskRequirementLink`, not a count of evidence. The question is whether
    the task *can* be demonstrated, which is a fact about how it was created and does not change
    when the first piece of evidence is recorded. Answering it from evidence instead would make the
    merge source depend on when you asked — D10's rejected timing-dependent alternative — so a task
    would merge its branch tip in the morning and its evidence in the afternoon.

    Reached only from the last two arms of `evidence_governs`, so an ordinary task and a loop that
    declared for itself never pay for the query.
    """
    return (
        await session.execute(
            select(TaskRequirementLink.task_id)
            .where(TaskRequirementLink.task_id == task.id)
            .limit(1)
        )
    ).first() is not None


async def _task_has_evidence(session: AsyncSession, task: Task) -> bool:
    """Has any evidence been recorded for *task*, in whatever state and against whatever requirement?"""
    return (
        await session.execute(
            select(RequirementEvidence.id).where(RequirementEvidence.task_id == task.id).limit(1)
        )
    ).first() is not None


async def _task_is_in_the_evidence_chain(session: AsyncSession, task: Task) -> bool:
    """A requirement link or any evidence, in one statement: a firing asks this of each finished
    task in a flow, and the board's statement budget counts it."""
    return (
        await session.execute(
            select(
                or_(
                    exists().where(TaskRequirementLink.task_id == task.id),
                    exists().where(RequirementEvidence.task_id == task.id),
                )
            )
        )
    ).scalar_one()


async def evidence_governs(session: AsyncSession, task: Task) -> bool:
    """Does accepted evidence decide what *task*'s approval merges (design D5, D10, D11)?

    Five answers, in this order, and the order is the design (after step 0 below: a fix task the
    Hub filed merges its branch tip):

    1. **No loop** → yes. An ordinary task is untouched by any of this.
    2. **The loop id does not resolve** → yes. A dangling id decides nothing.
    3. **The loop declared** → the operator said, in either direction, and the operator wins over
       both defaults below.
    4. **The loop has a document** → yes, unless the task links no requirement and carries no
       evidence. It is a *flow*, and `Loop` is a flow's row too (D10). A document's requirements are
       the evidence chain, so a flat "a loop merges its branch tip" default here would switch every
       flow onto a commit no reviewer accepted and degrade `approval-refuses-unaccepted-evidence` to
       an advisory product-wide. A task outside that chain is the one exception: nothing tells its
       builder what to record, and a document with no requirements leaves nothing to record against,
       so it could never be reviewed or merged and held every firing behind it (d1101, 2026-11-01).
       Its approved review is the gate, as F622 made it for a task with no loop, and evidence once
       recorded keeps deciding (D10).
    5. **Otherwise** → whether the task carries a requirement link (D11). A documentless loop's task
       created with `requirement_ids` gets real links, and `record_evidence` resolves against the
       *project's* index rather than a document's, so that task merges its evidence **today**.
       Stopping at step 4 would silently switch it to its branch tip, a commit no reviewer
       accepted.

    `session.get` rather than a `select`, deliberately: `merge_situation` and `integrate_task` both
    ask this within one approval and one session, so the PK get is answered from the identity map
    the second time and a `select` would not be.
    """
    if getattr(task, "merges_branch_tip", False):
        # 0. **A fix task the Hub filed** (`a-red-main-does-not-hold-the-night`): it serves no
        # requirement, so in a flow whose document makes evidence govern it could record nothing,
        # had no review target and merged nothing. Recorded on the task, and asked before the
        # loop, so the Hub's own task is reviewed and landed at its branch tip in any loop.
        return False
    if task.loop_id is None:
        return True
    from .db.models import Loop

    loop = await session.get(Loop, task.loop_id)
    if loop is None:
        return True
    if loop.work_needs_evidence is not None:
        return loop.work_needs_evidence
    if loop.spec_document_id is not None:
        return await _task_is_in_the_evidence_chain(session, task)
    return await task_has_requirement_links(session, task)


async def review_alone_gates(session: AsyncSession, task: Task) -> bool:
    """Whether *task*'s approved review is the whole gate (F622, decision D7, operator 2026-10-15).

    A loopless task with no requirement link **and** no evidence of any kind -- a task made by
    hand, outside every document. Nothing could ever be recorded for it in a project with no
    requirements, so where evidence governs its Land skipped with `NOTHING_TO_MERGE` and its review
    was refused as missing evidence, and its work never reached main. It merges, and is reviewed
    at, its own branch tip instead. A task with evidence keeps evidence governing (D10: the source
    is not switched once evidence exists).

    A fix task the Hub filed (`merges_branch_tip`) is gated by its review alone in any loop
    (`a-red-main-does-not-hold-the-night`).
    """
    if getattr(task, "merges_branch_tip", False):
        return True
    if task.loop_id is not None or await task_has_requirement_links(session, task):
        return False
    return not await _task_has_evidence(session, task)


async def merge_targets(session: AsyncSession, task: Task, root: Path) -> List[Target]:
    """What approving *task* would actually merge — the commits, whatever their source (design D5).

    `integration_targets`' accepted footprints, reduced by ancestry (`reduce_by_ancestry`, so a
    descendant commit outranks a later observation of an older one), where evidence governs, and at most one branch-tip `Target` where it does
    not. `integration_targets` itself is **not** modified and stays a pure database query; the
    branch-tip answer needs a `rev-parse`, which is why this one takes a repository root and that
    one does not.

    The branch tip is the answer for exactly one population: a task on a documentless loop with no
    requirement link of any kind — the set for which `integration_targets` is structurally empty
    forever, because there is no requirement any evidence could ever be recorded against.

    An empty list means different things on the two routes, and the callers say so rather than
    collapsing them: `NOTHING_TO_MERGE` where evidence governs, `NO_TASK_BRANCH` where it does not.
    """
    if await evidence_governs(session, task) and not await review_alone_gates(session, task):
        accepted = await _targets(session, task, requirement_evidence.ACCEPTED)
        # A task-bound row can still have been captured from a recorder's unrelated checkout.
        # Where the task has its own branch, only commits actually on that branch can land.
        tip = await blocking.run(task_branch_tip, root, task.id)
        if tip:
            accepted = [
                target
                for target in accepted
                if await blocking.run(
                    requirement_evidence.is_reachable_from, root, target.commit_sha, tip
                )
                is True
            ]
        return await blocking.run(reduce_by_ancestry, root, accepted)
    tip = await blocking.run(task_branch_tip, root, task.id)
    if tip is None:
        return []
    # The three evidence fields stay None: there is no evidence row to point at, and `Target`'s
    # docstring says they exist so a refusal can name what it is waiting on. A refusal about
    # unaccepted evidence cannot arise for a target that came from a branch.
    return [Target(commit_sha=tip, branch=worktrees.task_branch_name(task.id), task_id=task.id)]


async def review_target(
    session: AsyncSession, task: Task, root: Optional[Path] = None
) -> requirement_evidence.ReviewTarget:
    """The commit a review turn for *task* is handed — the one answer every caller shares (F510).

    Where evidence governs the merge, unchanged: `commit_for_task_review`, the most recent evidence
    naming a commit, refused with its own sentence when there is none. Where it does not, the commit
    approval would merge: the tip of the task's branch, the same sha `merge_targets` returns. A task
    with no branch is refused as having no branch to review — never as missing evidence, which such a
    task structurally never has.

    *root* is the repository; omitted, it is resolved from the project, and only on the branch-tip
    arm, so an evidence-governed task never pays for it.
    """
    if await evidence_governs(session, task) and not await review_alone_gates(session, task):
        return await requirement_evidence.commit_for_task_review(session, task.id)
    if root is None:
        from .project_workspace import resolve_project_workspace

        try:
            root = (await resolve_project_workspace(session, task.project_id)).root
        except Exception as exc:  # noqa: BLE001 -- a refusal, not a fault
            return requirement_evidence.ReviewTarget(
                refusal=f"task {task.id} has no branch to review: the project's repository "
                f"could not be located ({getattr(exc, 'detail', None) or exc})"
            )
    tip = await blocking.run(task_branch_tip, root, task.id)
    if tip is None:
        return requirement_evidence.ReviewTarget(
            refusal=f"task {task.id} has no branch to review. Its work was never committed to a "
            "task branch, so there is no commit for a reviewer to be given."
        )
    return requirement_evidence.ReviewTarget(
        commit_sha=tip, branch=worktrees.task_branch_name(task.id)
    )


def commits_riding_along(root: Path, main_branch: str, commit_sha: str) -> List[str]:
    """Every commit `merge --no-ff <commit_sha>` would bring into *main_branch* besides the commit
    itself (F58).

    `git rev-list <main_branch>..<commit_sha>` walks history and touches nothing — same cost class
    as `would_conflict`, and must run *before* the merge: once `commit_sha` is reachable from
    `main_branch`, the same command reports nothing, because it now is. Oldest first, so a caller
    reads the ancestry in the order it was actually built.
    """
    result = _git(root, "rev-list", "--reverse", f"{main_branch}..{commit_sha}")
    if result.returncode != 0:
        return []
    shas = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return [sha for sha in shas if sha != commit_sha]


def would_conflict(root: Path, commit: str, main_branch: str) -> List[str]:
    """The paths that would conflict, or an empty list for a clean merge.

    `git merge-tree --write-tree` is plumbing: it touches neither the working tree nor the index of
    any checkout, so asking this question costs nothing and changes nothing. That is what makes it
    safe to ask *before* approving rather than discovering the answer mid-merge, with a transition
    already recorded and a repository half-changed.
    """
    # Asked of commit ids, whose merge never changes (`git_facts`, D4); names are resolved first.
    base = resolve(root, main_branch) or main_branch
    head = commit if git_facts.is_full_sha(commit) else (resolve(root, commit) or commit)

    def _ask() -> Tuple[int, List[str]]:
        result = _git(root, "merge-tree", "--write-tree", "--name-only", base, head)
        if result.returncode == 0:
            return 0, []
        paths: List[str] = []
        # First stdout line is the (conflicted) tree OID; conflicted paths follow, one per line,
        # until the blank line before git's human-readable messages.
        for line in result.stdout.splitlines()[1:]:
            if not line.strip():
                break
            paths.append(line.strip())
        # A non-zero exit with no parsed paths still means "would not merge cleanly"; saying so
        # without naming a file is worse than saying nothing, so the caller gets a marker.
        return result.returncode, paths or ["(unknown path)"]

    if git_facts.is_full_sha(base) and git_facts.is_full_sha(head):
        # 0 (clean) and 1 (conflicts) are answers; any other exit is git failing, not a fact.
        _code, paths = git_facts.fact(
            ("merge-tree", git_facts.root_key(root), base, head),
            _ask,
            keep=lambda answer: answer[0] in (0, 1),
        )
    else:
        _code, paths = _ask()
    return list(paths)


@dataclass
class IntegrationResult:
    outcome: str
    reason: str = ""
    commit_sha: Optional[str] = None
    source_branch: Optional[str] = None
    target_branch: Optional[str] = None
    merged: List[str] = field(default_factory=list)
    # Commits that landed alongside `commit_sha` because `merge --no-ff` merges a commit's whole
    # ancestry (F58). Populated only when `outcome` is `merged`; empty means nothing rode along.
    rode_along: List[str] = field(default_factory=list)
    # The merge commit `merge --no-ff` made (HEAD after it), for a `merged` outcome: how the main
    # watch knows this move of main was the Hub's own (`main_watch`).
    merged_sha: Optional[str] = None


def checkout_obstacle(
    root: Path, main_branch: str, hub_written: Collection[str] = ()
) -> Optional[str]:
    """Why the project's checkout cannot take a merge right now, or `None` where it can.

    The checkout's half of `integrate`'s preconditions, on its own so the approval preview asks the
    same question approval will (F715): it said "merges cleanly as of now" over a dirty checkout,
    and approval then recorded the merge `skipped`. Returns the reason `integrate` records.
    """
    if has_uncommitted_changes(root, hub_written):
        return CHECKOUT_DIRTY
    on = current_branch(root)
    if on != main_branch:
        return CHECKOUT_ELSEWHERE.format(current=on or "a detached HEAD", target=main_branch)
    return None


def merge_message(sha: str, task_label: Optional[str] = None) -> str:
    """The merge commit's message: the task it lands when known (AW-130), then the sha it merges.

    The subject is what `git log --oneline` shows in the user's history, so it names the task's
    display id and title; the original `Integrate approved work <sha>` line stays as the body.
    """
    line = f"Integrate approved work {sha[:12]}"
    if not task_label:
        return line
    return f"Integrate {task_label}\n\n{line}"


def integrate(
    root: Path,
    target: Target,
    main_branch: str,
    *,
    hub_written: Collection[str] = (),
    task_label: Optional[str] = None,
) -> IntegrationResult:
    """Merge one commit into *main_branch*, locally.

    Preconditions are checked here rather than assumed, and each failure returns a `skipped` with a
    reason naming what to change. Approval is never rolled back by anything this returns: the merge
    is what did or did not happen, not the judgement that the work was good.
    """
    base = IntegrationResult(
        outcome=SKIPPED,
        commit_sha=target.commit_sha,
        source_branch=target.branch,
        target_branch=main_branch,
    )

    if not branch_exists(root, main_branch):
        base.reason = NO_MAIN_BRANCH
        return base

    # Before any question about the working tree. Whether a commit is already in the target is a
    # fact about the commit and the target alone, so an operator mid-edit deserves the true reason
    # rather than "commit or stash and the next approval will merge" — which would be false.
    #
    # `is True` only: `None` means the ref did not resolve and `False` means it is genuinely not
    # there. An unknown commit makes `merge-base` exit non-zero, falls through, and lets git fail
    # with its own message, which is the honest outcome.
    if requirement_evidence.is_reachable_from(root, target.commit_sha, main_branch) is True:
        base.reason = ALREADY_INTEGRATED.format(commit=target.commit_sha[:12], target=main_branch)
        return base

    obstacle = checkout_obstacle(root, main_branch, hub_written)
    if obstacle is not None:
        base.reason = obstacle
        return base

    # Computed before the merge runs: once it succeeds, `target.commit_sha` is reachable from
    # `main_branch` and the same query would report nothing rode along, because it now looks
    # identical to what was always there.
    rode_along = commits_riding_along(root, main_branch, target.commit_sha)

    # The identity is supplied, never assumed. A project whose repository has no configured
    # `user.email` is an ordinary project — git simply refuses to commit there — and the Hub
    # already supplies its own for worktree snapshots. Without the same here, the Hub could create
    # an agent's commits and then fail to merge them, which is what the first real run of this path
    # did: "Committer identity unknown … unable to auto-detect email address".
    result = _git(
        root,
        "-c",
        f"user.name={worktrees.COMMIT_IDENTITY[0]}",
        "-c",
        f"user.email={worktrees.COMMIT_IDENTITY[1]}",
        "merge",
        "--no-ff",
        "-m",
        merge_message(target.commit_sha, task_label),
        target.commit_sha,
    )
    if result.returncode != 0:
        # The merge was tested clean before approval, so reaching here means the world moved
        # underneath it. The transition stands and coverage reports `verified, not integrated`,
        # which is a true account of what happened.
        _git(root, "merge", "--abort")
        base.outcome = FAILED
        base.reason = (result.stderr or result.stdout).strip()[:2000] or "the merge failed"
        return base

    base.outcome = MERGED
    base.reason = ""
    base.rode_along = rode_along
    head = _git(root, "rev-parse", "HEAD")
    if head.returncode == 0 and head.stdout.strip():
        base.merged_sha = head.stdout.strip()
        # Known to the watch at once, before the record that carries it commits: a look between
        # the merge and that commit must not raise the Hub's own merge.
        from . import main_watch

        main_watch.note_own_merge(base.merged_sha)
    return base


def record(
    session: AsyncSession,
    task: Task,
    result: IntegrationResult,
    *,
    actor_kind: str,
    actor: str,
) -> TaskIntegration:
    """Append what happened. There is no update path and no delete path, by design."""
    row = TaskIntegration(
        id=f"tint-{short_id()}",
        project_id=task.project_id,
        task_id=task.id,
        commit_sha=result.commit_sha,
        source_branch=result.source_branch,
        target_branch=result.target_branch,
        outcome=result.outcome,
        reason=result.reason,
        rode_along_commits=",".join(result.rode_along),
        merged_sha=result.merged_sha,
        mechanism="local",
        actor_kind=actor_kind,
        actor=actor,
    )
    session.add(row)
    return row


async def newest_per_target(
    session: AsyncSession, task_id: str
) -> Dict[Tuple[Optional[str], Optional[str]], TaskIntegration]:
    """The task's newest integration row per `(commit_sha, target_branch)`."""
    rows = (
        (
            await session.execute(
                select(TaskIntegration)
                .where(TaskIntegration.task_id == task_id)
                .order_by(TaskIntegration.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    return {(row.commit_sha, row.target_branch): row for row in rows}


async def tasks_skipped_for_want_of_a_main_branch(
    session: AsyncSession, project_id: str, *, limit: int = 50
) -> List[Task]:
    """Approved tasks whose most recent integration attempt skipped for want of a main branch.

    `NO_MAIN_BRANCH` reads "choose one in the project's settings". Discharging that instruction at
    the moment the operator follows it is what makes the sentence true — otherwise the system asked
    for something and then ignored it being done, which is what the loop-7 run hit.

    Deliberately only this reason. Naming a branch says nothing about a checkout with uncommitted
    changes or one parked elsewhere, and a merge that failed outright wants a person rather than a
    repetition.

    "Most recent" matters: a task that skipped and was later merged by an explicit retry must not be
    picked up again on the next settings save.
    """
    newest = (
        select(
            TaskIntegration.task_id.label("task_id"),
            func.max(TaskIntegration.created_at).label("at"),
        )
        .where(TaskIntegration.project_id == project_id)
        .group_by(TaskIntegration.task_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(Task)
            .join(TaskIntegration, TaskIntegration.task_id == Task.id)
            .join(
                newest,
                (newest.c.task_id == TaskIntegration.task_id)
                & (newest.c.at == TaskIntegration.created_at),
            )
            .where(
                Task.project_id == project_id,
                Task.status == "approved",
                TaskIntegration.outcome == SKIPPED,
                TaskIntegration.reason == NO_MAIN_BRANCH,
            )
            .order_by(TaskIntegration.created_at.asc())
            .limit(limit)
        )
    ).scalars()
    # `.unique()` is not available on a plain scalars() result here, and a task with two integration
    # rows sharing the newest timestamp would otherwise appear twice and be retried twice.
    seen: List[Task] = []
    for task in rows:
        if task not in seen:
            seen.append(task)
    return seen


async def tasks_awaiting_this_commit(session: AsyncSession, evidence) -> List[Task]:
    """Approved tasks that would merge *evidence*'s commit and have no record of having done so.

    **The condition is a commit that is not in the product, not the reason the previous attempt
    gave.** The sibling above filters on the most recent skip because naming a main branch changes
    the world in exactly one way, so its proxy is exact. Accepting evidence is not like that: it adds
    a *target*, and a task can acquire one whatever its last attempt did. In the mixed case — some
    evidence accepted at approval, some still awaiting — the most recent row is a `merged`, so no
    reason filter can reach it, and the awaiting commit would stay outside the product permanently
    while the task sat terminal at `approved`.

    Only the commit *this task has already merged* is excluded, and only because repeating it could
    append nothing but a row saying nothing happened. A commit that reached the main branch some
    other way is deliberately *not* excluded: `integrate` asks the repository and records
    `ALREADY_INTEGRATED`, which is a fact about the repository the reader does not otherwise have.

    Correctness does not rest on this predicate being exact; only noise does. `integrate` self-guards
    by asking git whether the commit is reachable, before it asks anything about the working tree.
    """
    if not evidence.task_id or evidence.kind == "operator_signoff":
        return []
    footprint = (
        await session.execute(
            select(EvidenceFootprint).where(EvidenceFootprint.evidence_id == evidence.id)
        )
    ).scalar_one_or_none()
    if footprint is None or footprint.kind != "git" or not footprint.commit_sha:
        return []
    if evidence.task_id:
        # F520: evidence another task recorded is a target of no task but its own until that task
        # is approved (`_targets`); re-integrating a sibling here would only record a no-op.
        recording = await session.get(Task, evidence.task_id)
        if recording is not None and recording.status != "approved":
            return []

    already = select(TaskIntegration.task_id).where(
        TaskIntegration.project_id == evidence.project_id,
        TaskIntegration.outcome == MERGED,
        TaskIntegration.commit_sha == footprint.commit_sha,
    )
    rows = (
        await session.execute(
            select(Task)
            .join(TaskRequirementLink, TaskRequirementLink.task_id == Task.id)
            .where(
                TaskRequirementLink.requirement_id == evidence.requirement_id,
                Task.project_id == evidence.project_id,
                Task.id == evidence.task_id,
                Task.status == "approved",
                Task.id.not_in(already),
            )
            .order_by(Task.id.asc())
        )
    ).scalars()
    # One task can hold several integration rows and several links, so the join can repeat it; a
    # duplicate here would attempt the same merge twice and record two rows for one acceptance.
    waiting: List[Task] = []
    for task in rows:
        if task not in waiting:
            waiting.append(task)
    return waiting


async def integrate_what_was_waiting_for_this_evidence(
    session: AsyncSession, evidence, actor
) -> None:
    """Merge the approved work that was waiting for *evidence* to be judged.

    Approval is refused while evidence that would merge sits unaccepted, and that refusal tells the
    reader to accept it. Discharging the instruction at the moment they follow it is what makes the
    sentence true — without this, an approved task whose evidence is accepted afterwards stays
    unmerged, and approving again cannot merge it, because restating a status is a no-op.

    Wrapped, and called *after* the route's commit, exactly as the main-branch sibling is: the
    decision is the operator's or the granted agent's, and it must stand or fall on its own terms. A
    repository failure is recorded as a skip like any other, never as a failure to accept.

    `actor` is whoever *accepted*, not `operator()` — the integration happened because of that
    decision, and a record naming the operator for an agent's decision is a false account of who
    caused it.
    """
    from .task_transition_service import IntegrationRetryRefusedError, retry_integration

    try:
        if evidence.review_state != requirement_evidence.ACCEPTED:
            # A rejection changes nothing that could merge.
            return
        waiting = await tasks_awaiting_this_commit(session, evidence)
        for task in waiting:
            try:
                await retry_integration(session, task, actor, kind="evidence")
            except IntegrationRetryRefusedError:
                continue  # landed is final, or it already lands: the others still do
        if waiting:
            project_id = waiting[0].project_id
            await session.commit()
            # Through the landing queue: lands now without checks (and this waits for it), in
            # the next batch with them (`approved-work-merges-in-batches`).
            from . import landing_queue

            await landing_queue.settle(project_id)
    except Exception:  # noqa: BLE001 - never let a merge undo the decision that asked for it
        logger.warning(
            "Could not integrate the work waiting on evidence %s",
            getattr(evidence, "id", "?"),
            exc_info=True,
        )
        await session.rollback()


async def history_for(session: AsyncSession, task_id: str) -> List[TaskIntegration]:
    return list(
        (
            await session.execute(
                select(TaskIntegration)
                .where(TaskIntegration.task_id == task_id)
                .order_by(TaskIntegration.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
