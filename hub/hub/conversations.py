"""Stable AgentWeave conversation identity helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Set

from sqlalchemy import exists, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .db.models import (
    CONVERSATION_ORIGINS,
    CONVERSATION_TITLE_MAX_LENGTH,
    Checkpoint,
    Conversation,
    InboundQueueEntry,
    Message,
    PermissionRequest,
    Question,
    Run,
)
from .utils import short_id


def title_from_message(text: str, *, limit: int = CONVERSATION_TITLE_MAX_LENGTH) -> str:
    """Name a conversation from its first message. Pure — no database, no model.

    Truncates at a word boundary, so a title never ends mid-word. Returns "" when the message
    has no text to name it with; the caller leaves the title unset rather than storing a blank.

    One case has no clean answer: a single "word" longer than the limit (a URL, a pasted blob).
    Backing off to a word boundary would return nothing at all, so it is cut at the limit —
    storing something readable beats storing nothing.
    """
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed[:limit]
    boundary = cut.rfind(" ")
    if boundary <= 0:
        return cut
    return cut[:boundary].rstrip()


#: The posture that is never carried into a conversation the operator did not open. Removing
#: every check is a deliberate choice for a thread being watched; reaching runs started by a peer
#: or a job, by a route the operator cannot see, is not what choosing it meant.
UNINHERITED_PERMISSION_MODE = "bypassPermissions"

#: And the posture that is never carried into a conversation **nobody is watching**, which is a
#: narrower case with the same sentence behind it. `manual` routes every tool call to a card and
#: waits; a job fires on a schedule, at an hour chosen precisely because the operator is elsewhere.
#: Measured live on 2026-08-28: a loop fired at 23:45, inherited `manual` from an interactive
#: conversation the operator had used two hours earlier, and spent the next eight minutes opening
#: cards and timing them out one by one — `Edit` denied after 120s, then `Bash`, then `PowerShell`
#: — producing a turn that "completed" having been refused everything it tried.
#:
#: Dropped rather than replaced, exactly as `bypassPermissions` is: the agent's own
#: `default_permission_mode` and then the catalog default are what should decide an unwatched
#: turn's posture, and they already do when nothing is inherited.
UNINHERITED_BY_A_SCHEDULE_PERMISSION_MODE = "manual"

#: `Conversation.origin` for a firing. The only origin where the operator's absence is structural
#: rather than incidental — a peer message usually follows something they just did.
SCHEDULED_ORIGIN = "job"


#: Overrides a pool entry decides, so never copied into another conversation (FR-10).
UNINHERITED_OVERRIDE_KEYS = frozenset({"model", "effort"})


async def inherit_runtime_overrides(session: AsyncSession, conversation: Conversation) -> None:
    """Carry the agent's most recent runtime overrides into a conversation that states none.

    Overrides are held per conversation, and a trigger naming no conversation opens a new one. The
    operator's interface always names one; a job and a peer message do not. Without this, an
    operator sets a posture, an agent hands work to another agent, that agent replies — and the run
    which follows has a posture nobody chose, silently, in the middle of configured work.

    This gives a starting point, not a shared setting: the values are copied, so changing one
    conversation's overrides later leaves the other's alone. `checkpoint_cutover` already does the
    same thing at the handoff boundary, for the same stated reason.

    Two postures are held back, and which two depends on who opened the conversation — see the
    constants above. `bypassPermissions` never travels; `manual` never travels into a firing,
    because a posture that waits for a person is not a posture for a turn that runs at 03:00.

    The model and the effort never travel (`a-profile-runs-each-task-on-a-runner-and-model-chosen-
    from-its-pool`, FR-10): a model tried in a chat is that chat's, and every conversation opened
    here — a task's, a review's, a job's, a peer message's — launches on its pool entry instead.
    """
    if conversation.runtime_overrides:
        return
    result = await session.execute(
        select(Conversation.runtime_overrides)
        .where(
            Conversation.project_id == conversation.project_id,
            Conversation.agent == conversation.agent,
            Conversation.id != conversation.id,
            Conversation.runtime_overrides.is_not(None),
        )
        # `sequence`, not `created_at`: two conversations created inside the same clock tick
        # (Windows' default timer granularity is ~15.6ms) tie on `created_at`, and the tie is
        # broken arbitrarily by whatever order SQLite happens to return matching rows in — not by
        # which one is actually more recent. `sequence` is monotonic and gapless-enough to answer
        # "most recent" correctly even inside one tick.
        .order_by(Conversation.sequence.desc())
        .limit(1)
    )
    previous = result.scalars().first()
    if not previous:
        return
    withheld = {UNINHERITED_PERMISSION_MODE}
    if conversation.origin == SCHEDULED_ORIGIN:
        withheld.add(UNINHERITED_BY_A_SCHEDULE_PERMISSION_MODE)
    inherited = {
        key: value
        for key, value in previous.items()
        if key not in UNINHERITED_OVERRIDE_KEYS
        and not (key == "permission_mode" and value in withheld)
    }
    conversation.runtime_overrides = inherited or None


def new_conversation(*, project_id: str, agent: str, origin: str) -> Conversation:
    """Build an unsaved conversation.

    `origin` is required rather than defaulted: a conversation's provenance can only be known
    where it is created, and a default would silently record every peer- and job-created
    conversation as something the operator started.
    """
    if origin not in CONVERSATION_ORIGINS:
        raise ValueError(f"origin must be one of {CONVERSATION_ORIGINS}, got {origin!r}")
    now = datetime.now(timezone.utc)
    conversation_id = f"conv-{short_id()}"
    return Conversation(
        id=conversation_id,
        project_id=project_id,
        agent=agent,
        lifecycle="open",
        origin=origin,
        # Its own lineage until a checkpoint cutover says otherwise
        # (`checkpoint_cutover.py`, conversations-continue phase 2).
        lineage_id=conversation_id,
        # Decided where the operator opens a chat (`give_own_worktree_if_parallel`); no other.
        own_worktree=False,
        created_at=now,
        updated_at=now,
    )


async def give_own_worktree_if_parallel(session: AsyncSession, conversation: Conversation) -> None:
    """Give a chat the operator is opening a worktree of its own when the project's "profiles run
    in parallel" switch is on (`one-profile-runs-many-turns-at-once-on-different-tasks`, FR-13).

    Called only where the operator opens a chat; every other conversation keeps the agent's shared
    worktree. Decided here, once: the conversation keeps what it was given whatever the switch does
    later. Nothing is provisioned until the chat's first writing turn.
    """
    from .db.models import Project

    if conversation.origin != "operator":
        return
    project = await session.get(Project, conversation.project_id)
    conversation.own_worktree = bool(project is not None and project.profiles_run_in_parallel)


def thread_of(conversation: Conversation) -> Optional[str]:
    """The thread name a conversation with its own worktree works under, or None for one without.

    The lineage, not the id: a checkpoint cutover replaces the id and keeps the line of work, and
    the successor carries on in the same worktree on the same branch.
    """
    if not conversation.own_worktree:
        return None
    return conversation.lineage_id or conversation.id


def set_provider_session(
    conversation: Conversation, session_id: Optional[str], cli: Optional[str]
) -> None:
    """The one place a conversation's provider session is set or cleared.

    A session is resumed only by the CLI that created it, so the CLI is recorded beside the id and
    the two are never written apart (`rebinding-an-agents-runner-starts-clean`, D2). *cli* is the
    CLI that created the session, or None when that is not known: a session the operator typed, a
    job's stored id, one an agent reported about itself. A cleared session has no CLI. Not
    committing: the caller's transaction decides when the write lands.

    `test_rebinding_an_agents_runner_starts_clean.py` refuses an assignment of either column
    anywhere else in the package.
    """
    conversation.provider_session_id = session_id
    conversation.provider_session_cli = cli if session_id is not None else None


#: The `provider_session_cli` of a session Copilot's SDK made. An ACP session keeps `copilot`: the
#: same CLI, but the SDK is never handed an ACP id, nor ACP an SDK one
#: (`copilot-runs-through-its-sdk-with-a-context-window-you-choose` D2).
COPILOT_SDK_SESSION_CLI = "copilot-sdk"


def runner_session_cli(cli: str, transport: Optional[str]) -> str:
    """The session identity of a runner of *cli* on *transport*: what `provider_session_cli`
    holds for a session its turns make, and what `foreign_session_cli` compares with (D2).
    `copilot-sdk` for a Copilot runner on the SDK; the bare CLI otherwise, NULL transport included.
    """
    if cli == "copilot" and transport == "sdk":
        return COPILOT_SDK_SESSION_CLI
    return cli


def foreign_session_cli(conversation: Conversation, session_cli: str) -> Optional[str]:
    """The CLI whose session *conversation* holds, when it is not *session_cli*'s own.

    *session_cli* is the bound runner's session identity (`runner_session_cli`), not its bare CLI,
    so a Copilot runner switched between ACP and the SDK gives up the other transport's session.

    None when the conversation holds no session or the session is *session_cli*'s own, and when its
    CLI is not known: that session is resumed as it always was -- except by an SDK turn, which
    treats it as ACP's (`copilot`), since every Copilot session stored before D2 was made over ACP
    and the SDK must never be handed one.
    """
    if not conversation.provider_session_id:
        return None
    held = conversation.provider_session_cli
    if held is None:
        return "copilot" if session_cli == COPILOT_SDK_SESSION_CLI else None
    return held if held != session_cli else None


def _session_cli_label(cli: str) -> str:
    return "Copilot over the SDK" if cli == COPILOT_SDK_SESSION_CLI else cli


def session_not_carried_sentence(agent: str, from_cli: str, to_cli: str) -> str:
    """What the operator reads in the conversation and the agent reads at the head of its prompt
    when its runner's CLI changed under a conversation that had a session: one sentence, so the
    two cannot disagree (`the-crossing-is-said`). *from_cli*/*to_cli* are session identities, so
    a Copilot runner switched between its transports is said as that (D2)."""
    copilot_pair = {from_cli, to_cli} == {"copilot", COPILOT_SDK_SESSION_CLI}
    if copilot_pair:
        to_label = "the SDK" if to_cli == COPILOT_SDK_SESSION_CLI else "ACP"
        from_label = "ACP" if to_cli == COPILOT_SDK_SESSION_CLI else "the SDK"
        return (
            f"{agent}'s runner now reaches Copilot over {to_label}; this conversation's earlier "
            f"turns ran over {from_label}, and a Copilot session made over {from_label} is not "
            f"continued over {to_label}, so they are not in this session. This turn starts a new "
            f"one."
        )
    to_label, from_label = _session_cli_label(to_cli), _session_cli_label(from_cli)
    return (
        f"{agent} now runs on {to_label}; this conversation's earlier turns ran on {from_label}, "
        f"and {to_label} cannot continue a {from_label} session, so they are not in this session. "
        f"This turn starts a new one."
    )


def model_withheld_sentence(agent: str, model: str, cli: str, ran: Optional[str]) -> str:
    """What the conversation says when a stored model is not passed to the CLI that does not offer
    it (`a-withheld-model-is-said`). The stored model stays on the conversation."""
    runs_on = ran or f"{cli}'s default model"
    return (
        f"{model}, this conversation's model, is not offered by {cli}: {agent}'s turn runs on "
        f"{runs_on}. {model} is kept, and applies again if {agent} is bound back to a runner "
        f"that offers it."
    )


def name_conversation(conversation: Conversation, text: str) -> None:
    """Name an unnamed conversation from the message being queued into it.

    A no-op once the conversation has a title, so it is safe to call on every queued entry and
    so neither a later message nor a generated title can displace what named the thread.
    """
    if conversation.title:
        return
    title = title_from_message(text)
    if title:
        conversation.title = title


async def get_conversation_by_id(
    db: AsyncSession, conversation_id: Optional[str]
) -> Optional[Conversation]:
    """Look a conversation up by its stable `conv-` id.

    Not `session.get(Conversation, conversation_id)`: the primary key is `sequence`, an
    autoincrement integer, not `id` — `session.get()` looks up by primary key, so it would compare
    a `conv-…` string against an integer column and never match. Every call site that used to read
    `db.get(Conversation, ...)` reads this instead.
    """
    if conversation_id is None:
        return None
    result = await db.execute(select(Conversation).where(Conversation.id == conversation_id))
    return result.scalar_one_or_none()


async def get_open_conversation(
    db: AsyncSession, *, project_id: str, agent: str, conversation_id: str
) -> Optional[Conversation]:
    conversation = await get_conversation_by_id(db, conversation_id)
    if (
        conversation is None
        or conversation.project_id != project_id
        or conversation.agent != agent
        or conversation.lifecycle != "open"
    ):
        return None
    return conversation


async def get_deliverable_conversation(
    db: AsyncSession, *, project_id: str, agent: str, conversation_id: str, by: str
) -> Optional[Conversation]:
    """`get_open_conversation` for a delivery naming the conversation: one the Hub archived is
    reopened and answered too (FR-15). One the operator archived still answers None, so the caller
    refuses it as before."""
    conversation = await get_conversation_by_id(db, conversation_id)
    if (
        conversation is None
        or conversation.project_id != project_id
        or conversation.agent != agent
        or not reachable_for_delivery(conversation)
    ):
        return None
    await reopen_for_delivery(db, conversation, by=by)
    return conversation


async def conversation_unavailable_reason(
    db: AsyncSession, *, project_id: str, agent: str, conversation_id: str
) -> str:
    """Why `get_open_conversation` found nothing, and what would work instead (F191).

    One sentence used to cover every cause, so a typo, another agent's thread and an archived one
    read alike and none named a repair. An unknown id and another project's read the same, so the
    refusal does not tell a caller that a conversation exists elsewhere.
    """
    fresh = f"or omit conversation_id to start a new conversation with {agent}"
    conversation = await get_conversation_by_id(db, conversation_id)
    if conversation is None or conversation.project_id != project_id:
        return f"No conversation {conversation_id} in this project. Check the id, {fresh}."
    if conversation.agent != agent:
        return (
            f"Conversation {conversation_id} is {conversation.agent}'s, not {agent}'s. "
            f"Address it to {conversation.agent}, {fresh}."
        )
    return f"Conversation {conversation_id} is archived. Unarchive it to continue it, {fresh}."


async def latest_open_conversation(
    db: AsyncSession, *, project_id: str, agent: str
) -> Optional[Conversation]:
    result = await db.execute(
        select(Conversation)
        .where(
            Conversation.project_id == project_id,
            Conversation.agent == agent,
            Conversation.lifecycle == "open",
        )
        # `sequence`, not `created_at`, breaks an `updated_at` tie: see the reasoning on the
        # `.order_by(Conversation.sequence.desc())` call above, in `inherit_runtime_overrides`.
        .order_by(Conversation.updated_at.desc(), Conversation.sequence.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


def _deliverable():
    """`reachable_for_delivery` as a WHERE clause."""
    return or_(Conversation.lifecycle == "open", Conversation.archived_by == ARCHIVED_BY_HUB)


async def peer_bound_conversation(
    db: AsyncSession,
    *,
    project_id: str,
    recipient: str,
    sender_conversation_id: Optional[str],
    sender: str,
) -> Optional[Conversation]:
    """The open conversation a peer message from this sender is bound to, if one exists.

    Keyed on the *sender's* conversation, so a sender's separate lines of work reach separate
    recipient threads and a second message on the same line reaches the same one. The Hub and the
    scheduler have no source conversation, so their traffic keys on the sender's identity instead
    — one stable thread per system sender, rather than falling back to recency.

    Filters on `open` and takes the newest: a binding whose thread the operator archived resolves
    to the successor bound to the same sender, not to the archived one. A thread the Hub archived
    counts as open (FR-15): the caller reopens it with `reopen_for_delivery` before delivering.

    Matched on the sender's *lineage*, not its bare id: a cutover mints the sender a new
    conversation id, and without this widening every message sent from a successor would fail to
    find the thread already bound to its predecessor and mint a second one. The bare-id equality
    stays alongside it — a sender conversation id with no `Conversation` row of its own (the Hub
    and the scheduler pass identifiers that were never rows to begin with) has no lineage to look
    up, so the literal match is what still finds it.
    """
    conditions = [
        Conversation.project_id == project_id,
        Conversation.agent == recipient,
        _deliverable(),
    ]
    if sender_conversation_id:
        sender_lineage = (
            select(Conversation.lineage_id)
            .where(Conversation.id == sender_conversation_id)
            .scalar_subquery()
        )
        lineage_siblings = select(Conversation.id).where(Conversation.lineage_id == sender_lineage)
        conditions.append(
            or_(
                Conversation.bound_sender_conversation_id == sender_conversation_id,
                Conversation.bound_sender_conversation_id.in_(lineage_siblings),
            )
        )
    else:
        # Both halves matter: without the NULL check a senderless message could resolve onto a
        # thread bound to one of that sender's conversations, which is a different binding.
        conditions.append(Conversation.bound_sender_agent == sender)
        conditions.append(Conversation.bound_sender_conversation_id.is_(None))
    result = await db.execute(
        select(Conversation).where(*conditions).order_by(Conversation.sequence.desc()).limit(1)
    )
    return result.scalar_one_or_none()


async def reply_bound_conversation(
    db: AsyncSession,
    *,
    project_id: str,
    recipient: str,
    sender_conversation_id: Optional[str],
) -> Optional[Conversation]:
    """The conversation a reply continues, resolved by reading the sender's own binding backwards.

    design.md D2: `peer_bound_conversation` answers "which of the recipient's threads is bound to
    *my* line of work" — a question that only has an answer once someone has replied to the sender
    before. The first reply in an exchange finds nothing there, because the binding was written in
    the other direction when the sender's thread was minted. This answers the question the data can
    actually answer: "what did my own thread's binding point at, and is that the recipient?"

    Succeeds only when the sender's conversation names a `bound_sender_conversation_id` that is
    itself owned by the recipient — so a message to a *third* agent never continues an unrelated
    thread, and a named conversation owned by neither address in this exchange is not treated as a
    reply target. Resolves to the newest **open** conversation in that named conversation's lineage
    (D3), not the named conversation itself, so a cutover on the recipient's side does not strand a
    reply on an archived predecessor. One the Hub archived counts as open, as in
    `peer_bound_conversation`.

    Called strictly after `peer_bound_conversation` and only on its miss (D1) — reverse resolution
    can only fire where the forward lookup would otherwise have minted, so every delivery that
    resolves today resolves identically.
    """
    if not sender_conversation_id:
        return None
    src = await get_conversation_by_id(db, sender_conversation_id)
    if src is None or not src.bound_sender_conversation_id:
        return None
    named = await get_conversation_by_id(db, src.bound_sender_conversation_id)
    if named is None or named.project_id != project_id or named.agent != recipient:
        return None
    result = await db.execute(
        select(Conversation)
        .where(
            Conversation.project_id == project_id,
            Conversation.agent == recipient,
            Conversation.lineage_id == named.lineage_id,
            _deliverable(),
        )
        .order_by(Conversation.sequence.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def conversation_for_provider_session(
    db: AsyncSession,
    *,
    project_id: str,
    agent: str,
    provider_session_id: str,
) -> Optional[Conversation]:
    result = await db.execute(
        select(Conversation).where(
            Conversation.project_id == project_id,
            Conversation.agent == agent,
            Conversation.provider_session_id == provider_session_id,
        )
    )
    return result.scalar_one_or_none()


async def backfill_titles(db: AsyncSession, conversations: List[Conversation]) -> None:
    """Name any conversation that predates titling, from its first message.

    Lazy rather than a data migration (design.md's migration plan): a migration would have to
    reproduce `title_from_message` in SQL, and a conversation whose entries were pruned has no
    title to derive either way. Untitled rows are listed as new, never as their identifier.

    One query for the whole page, and it commits only when something was actually named.
    """
    untitled = [c.id for c in conversations if not c.title]
    if not untitled:
        return

    rows = await db.execute(
        select(InboundQueueEntry.conversation_id, InboundQueueEntry.content)
        .where(InboundQueueEntry.conversation_id.in_(untitled))
        .order_by(InboundQueueEntry.conversation_id, InboundQueueEntry.arrived_at)
    )
    first_message: Dict[str, str] = {}
    for conversation_id, content in rows:
        if conversation_id and conversation_id not in first_message:
            first_message[conversation_id] = content

    named = False
    for conversation in conversations:
        if conversation.title:
            continue
        title = title_from_message(first_message.get(conversation.id, ""))
        if title:
            conversation.title = title
            named = True
    if named:
        await db.commit()


async def conversation_id_for_run(db: AsyncSession, run_id: Optional[str]) -> Optional[str]:
    """The conversation a run belongs to, for stamping onto a row the run creates.

    Read once at creation rather than joined at read time — see design.md, "Attention state is
    denormalised onto the three blocking tables".
    """
    if not run_id:
        return None
    result = await db.execute(select(Run.conversation_id).where(Run.id == run_id))
    return result.scalar_one_or_none()


async def archivable(db: AsyncSession, conversation: Conversation) -> Optional[str]:
    """Why this conversation cannot be archived, or None when it can be.

    Two obstructions, both refused rather than resolved. Stopping a live run from a row menu
    destroys work with no undo. An undelivered queue entry is worse than a preference:
    `latest_open_conversation` filters on `open`, so archiving strands the entry permanently —
    the next peer message opens a fresh conversation and nothing ever delivers the old one.
    """
    if conversation.lifecycle == "archived":
        return None

    running = await db.execute(
        select(Run.id)
        .where(Run.conversation_id == conversation.id, Run.status == "running")
        .limit(1)
    )
    if running.scalar_one_or_none() is not None:
        return "This conversation has a run in progress. Wait for it to finish, or stop it first."

    queued = await db.execute(
        select(InboundQueueEntry.id)
        .where(
            InboundQueueEntry.conversation_id == conversation.id,
            InboundQueueEntry.state == "queued",
        )
        .limit(1)
    )
    if queued.scalar_one_or_none() is not None:
        return (
            "This conversation has messages waiting to be delivered. Archiving it would strand "
            "them, because nothing delivers into an archived conversation."
        )
    return None


async def conversation_attention(
    db: AsyncSession, conversation_ids: Iterable[str]
) -> Dict[str, str]:
    """Map each conversation id to "running", "waiting" or "idle".

    Waiting outranks running: a run blocked on a question is still a running process, but what
    the operator needs to see is that it stopped for them.
    """
    ids: List[str] = list(conversation_ids)
    if not ids:
        return {}

    attention: Dict[str, str] = dict.fromkeys(ids, "idle")

    running = await db.execute(
        select(Run.conversation_id).where(Run.conversation_id.in_(ids), Run.status == "running")
    )
    for cid in running.scalars():
        if cid:
            attention[cid] = "running"

    # The two arms answer the same question and are now shaped alike. The permission arm has
    # always selected `pending`, which excludes `expired`, because permission expiry has been a
    # modelled state since `expire_permission_request` shipped; the question arm had no expired
    # state to exclude until `wait_ended_at` (`a-task-waits-while-its-run-waits`, design D6).
    #
    # The exclusion matters most here of all the readers, because this requirement states its own
    # reason and that reason expires with the wait: the waiting state must be distinguishable from
    # the running one *"because a waiting run consumes its configured timeout while the operator is
    # unaware of it"*. Once the timeout is spent and the run has gone back to work, the rail would
    # say "waiting on the operator" — outranking `running`, deliberately — about a run that is
    # running and waiting for nothing. That is F14's own defect, inverted, on the conversation rail.
    waiting_queries = (
        # `created_by_run_id` naming a run that is no longer `running` is inert too: nobody is
        # awake to receive the answer, exactly as `asker_waiting` reads it (F909). The wait's
        # expiry is swept later, so `wait_ended_at` alone keeps "waiting" up for minutes after the
        # turn ended. An unrecorded asker stays presumed waiting.
        select(Question.conversation_id).where(
            Question.conversation_id.in_(ids),
            Question.answered.is_(False),
            Question.wait_ended_at.is_(None),
            # Correlated on the run's primary key rather than `NOT IN` every finished run, which
            # built the project's whole run history into a temporary table on each read (FR-13).
            ~exists().where(Run.id == Question.created_by_run_id, Run.status != "running")
            | Question.created_by_run_id.is_(None),
        ),
        select(PermissionRequest.conversation_id).where(
            PermissionRequest.conversation_id.in_(ids), PermissionRequest.status == "pending"
        ),
    )
    for query in waiting_queries:
        result = await db.execute(query)
        for cid in result.scalars():
            if cid:
                attention[cid] = "waiting"

    return attention


async def operator_thread_ids(db: AsyncSession, project_id: str) -> Set[str]:
    """The project's conversations that are the operator's threads (profiles-threads-and-builds-
    everywhere, FR-1, FR-2, design D1).

    A conversation is the operator's when the operator wrote in it, or it was cut over at a
    checkpoint from one that is, or a peer message sent from one that is opened it. Decided by what was written, never by `Conversation.origin`:
    that column defaults to "operator", and the Hub's own task starts carry it.

    What counts as the operator writing:

    - an `origin_type="operator"` queue entry bound to no task and no review. The composer, an
      operator message, an answer to a question and the operator's note on a report all write
      one. A task's own briefing also carries `origin_type="operator"` (`assigned_task_start`,
      the board's "Start work" and "Review with"), and always names the task it starts, which is
      what leaves it out: a task build or review run is not a thread until the operator writes
      in it. The composer names no task on a follow-up, so writing into such a run lists it.
    - a Message with sender "operator" (`schemas/messages.OPERATOR_SENDER`), whatever it names.
    - starting the conversation from a checkpoint (`checkpoint_start`): the operator chose to.

    And a thread an agent opened by a peer message sent from one of the operator's threads, or
    from one of those in turn (AW-304): the operator asked for that work, so they can follow it.
    """
    # Each read below is shaped to a partial index of migration 0196 (FR-13), which SQLite uses
    # only when the query names the index's condition literally: hence the literal `'operator'`.
    written: Set[str] = set()
    entries = await db.execute(
        select(InboundQueueEntry.conversation_id)
        .where(
            InboundQueueEntry.project_id == project_id,
            InboundQueueEntry.origin_type == literal_column("'operator'"),
            InboundQueueEntry.task_id.is_(None),
            InboundQueueEntry.review_task_id.is_(None),
            InboundQueueEntry.conversation_id.is_not(None),
        )
        .distinct()
    )
    written.update(entries.scalars())
    messages = await db.execute(
        select(Message.conversation_id)
        .where(
            Message.project_id == project_id,
            Message.sender == "operator",
            Message.conversation_id.is_not(None),
        )
        .distinct()
    )
    written.update(messages.scalars())
    started = await db.execute(
        select(Conversation.id).where(
            Conversation.project_id == project_id,
            Conversation.started_from_checkpoint_id.is_not(None),
        )
    )
    written.update(started.scalars())

    # The checkpoint chain, predecessor -> successor, followed forward only: a successor counts
    # through its predecessor, and a predecessor does not become the operator's because somebody
    # wrote in what it was cut over to.
    cutovers = await db.execute(
        select(Checkpoint.conversation_id, Checkpoint.cut_over_to_conversation_id).where(
            Checkpoint.project_id == project_id,
            Checkpoint.cut_over_to_conversation_id.is_not(None),
        )
    )
    successors: Dict[str, List[str]] = {}
    for predecessor, successor in cutovers.all():
        successors.setdefault(predecessor, []).append(successor)
    # The delegation chain, sender's conversation -> the recipient thread its peer message was
    # bound to, followed forward only (AW-304): a thread an agent opens from one of the
    # operator's threads is work the operator set in motion. Only a message sent from a run
    # binds this, so a task build, review, mender or job run never gets in this way, and the
    # thread a delegation came from does not become the operator's through its recipient.
    delegations = await db.execute(
        select(Conversation.bound_sender_conversation_id, Conversation.id).where(
            Conversation.project_id == project_id,
            Conversation.bound_sender_conversation_id.is_not(None),
        )
    )
    for sender_conversation, recipient_conversation in delegations.all():
        successors.setdefault(sender_conversation, []).append(recipient_conversation)
    threads: Set[str] = set()
    frontier = [cid for cid in written if cid]
    while frontier:
        cid = frontier.pop()
        if cid in threads:
            continue
        threads.add(cid)
        frontier.extend(successors.get(cid, ()))
    return threads


async def last_activity(db: AsyncSession, conversations: List[Conversation]) -> Dict[str, datetime]:
    """Each conversation's newest message or run: what a thread list orders by (design D1).

    The newest of its queue entries, messages and runs' starts and ends, and its creation when it
    has none. Not `updated_at`, which a rename or an archive also moves.
    """
    activity: Dict[str, datetime] = {
        row.id: _aware(row.created_at) or row.created_at for row in conversations
    }
    ids = list(activity)
    if not ids:
        return activity
    queries = (
        select(InboundQueueEntry.conversation_id, func.max(InboundQueueEntry.arrived_at))
        .where(InboundQueueEntry.conversation_id.in_(ids))
        .group_by(InboundQueueEntry.conversation_id),
        select(Message.conversation_id, func.max(Message.timestamp))
        .where(Message.conversation_id.in_(ids))
        .group_by(Message.conversation_id),
        select(Run.conversation_id, func.max(Run.started_at))
        .where(Run.conversation_id.in_(ids))
        .group_by(Run.conversation_id),
        select(Run.conversation_id, func.max(Run.ended_at))
        .where(Run.conversation_id.in_(ids), Run.ended_at.is_not(None))
        .group_by(Run.conversation_id),
    )
    for query in queries:
        for cid, moment in (await db.execute(query)).all():
            moment = _aware(moment)
            if cid in activity and moment is not None and moment > activity[cid]:
                activity[cid] = moment
    return activity


def _aware(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is not None and moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


#: `Conversation.archived_by` (migration `0195`). NULL is neither: archived before the column, or by
#: a cutover or an agent's removal, and treated as the operator's would be.
ARCHIVED_BY_OPERATOR = "operator"
ARCHIVED_BY_HUB = "hub"
#: The event a delivery writes when it reopens a conversation the Hub archived (FR-15).
REOPENED_FOR_DELIVERY = "conversation_reopened_for_delivery"


def archive(conversation: Conversation, *, by: Optional[str] = None) -> None:
    """Mark a conversation archived, recording who did. Callers check `archivable` first."""
    conversation.lifecycle = "archived"
    conversation.archived_at = datetime.now(timezone.utc)
    conversation.archived_by = by


def unarchive(conversation: Conversation) -> None:
    """Reopen an archived conversation. Always permitted — nothing is blocked by reopening."""
    conversation.lifecycle = "open"
    conversation.archived_at = None
    conversation.archived_by = None


def reachable_for_delivery(conversation: Conversation) -> bool:
    """Whether a delivery may land in this conversation: open, or archived by the Hub (FR-15).

    The Hub archives a conversation because it looked finished, not because anybody closed it, so
    input that comes back to it is delivered there rather than starting without its history. One
    the operator archived stays closed to deliveries, as before.
    """
    return conversation.lifecycle == "open" or conversation.archived_by == ARCHIVED_BY_HUB


async def reopen_for_delivery(db: AsyncSession, conversation: Conversation, *, by: str) -> None:
    """Reopen a Hub-archived conversation a delivery resolved to, and record it; a no-op on an open
    one. *by* names the delivery (`trigger`, `peer_message`, `sent_back_task`). Staged in *db*'s
    transaction, so a delivery that rolls back leaves it archived."""
    if conversation.lifecycle == "open":
        return
    from .utils import persist_event

    unarchive(conversation)
    await persist_event(
        db,
        conversation.project_id,
        REOPENED_FOR_DELIVERY,
        {"conversation_id": conversation.id, "by": by},
        agent=conversation.agent,
        commit=False,
    )


async def sent_back_task_conversation(
    db: AsyncSession, *, project_id: str, agent: str, task_id: str
) -> Optional[Conversation]:
    """The conversation *agent* last worked *task_id* in, for the turn that redoes it after a
    send-back (FR-15): open, or archived by the Hub and reopened here. None when there is none, or
    when the newest one was archived by the operator or cut over, and the turn opens a fresh one as
    before.

    Found by the agent's runs on the task, because approving a task releases the conversations
    bound to it (`run_task_binding.release_conversations_bound_to`).
    """
    result = await db.execute(
        select(Conversation)
        .join(Run, Run.conversation_id == Conversation.id)
        .where(
            Conversation.project_id == project_id,
            Conversation.agent == agent,
            Run.task_id == task_id,
            Run.agent == agent,
        )
        .order_by(Run.started_at.desc())
        .limit(1)
    )
    conversation = result.scalars().first()
    if conversation is None or not reachable_for_delivery(conversation):
        return None
    await reopen_for_delivery(db, conversation, by="sent_back_task")
    return conversation
