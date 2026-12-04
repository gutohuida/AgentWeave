"""Model-generated conversation titles — an opt-in upgrade, never the only source.

Truncation is the floor. A conversation is named the moment its first message lands
(`conversations.name_conversation`), so the rail never shows an identifier and everything here
failing changes nothing structural. That is what lets this whole module be best-effort.

**No `Run` row is recorded, deliberately.** `design.md` reasoned that a titling spawn should be
"a one-shot run bound to no conversation", `Run.conversation_id` being nullable. Recording one
would break the agent: `turn_scheduler.schedule_agent` and `trigger_agent_directly` both gate on
`Run.project_id == p, Run.agent == a, Run.status == "running"`, so a titling run under the
agent's name makes the agent look busy and stalls its queue until the title returns. The spawn is
not a turn — it produces no output rows, no timeline entry, and no context cost — so it is
recorded as an event instead.

Since `the-hubs-background-jobs-are-configured-on-a-manager-page` this is the manager's first job
(`manager.TITLES`): its row says whether it runs, on which runner and with which model, and every
spawn is recorded as one `manager_job_fired` event -- written, empty or failed.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import Dict, List, Optional

from sqlalchemy import select

from . import manager, project_workspace, traces
from .conversations import get_conversation_by_id, title_from_message
from .db.engine import async_session_factory
from .db.models import (
    Agent,
    AgentOutput,
    Conversation,
    EventLog,
    InboundQueueEntry,
    Project,
    Runner,
)
from .file_mentions import restore_file_mentions
from .runner_adapters import get_adapter
from .runner_provider import damaged_provider, runner_probe_config
from .utils import persist_event

logger = logging.getLogger(__name__)

# How long a title is worth waiting for. It runs after the agent's response has already landed,
# so nothing is blocked on it; running out just leaves the truncated title in place.
TITLE_TIMEOUT_SECONDS = 45

#: How a title call is recorded among the worker calls (F240). `worker_invocations.prompt_version`
#: is required, and the titler's prompt had no version until its calls were counted.
TITLE_KIND = "conversation_title"
TITLE_PROMPT_VERSION = "conversation-title/1"

# Many conversations can start at once — a fan-out of delegations, a restored session. Without a
# bound, each one spawns a process. Two at a time keeps a burst from becoming a fork bomb while
# still clearing a backlog quickly.
MAX_CONCURRENT_TITLE_RUNS = 2
_gate = asyncio.Semaphore(MAX_CONCURRENT_TITLE_RUNS)

# How much of the exchange the titler sees. Enough to name the thread, bounded so a long first
# message cannot turn a title into an expensive call.
_EXCERPT_LIMIT = 1500

_PROMPT = (
    "Write a short title for the conversation below, naming what it is about.\n\n"
    "Rules: at most 8 words. No quotation marks, no trailing period, no preamble, no "
    "explanation. Reply with the title and nothing else.\n\n"
    "--- conversation ---\n{excerpt}\n--- end ---"
)


def build_title_command(*, cli: str, model: Optional[str], prompt: str) -> Optional[List[str]]:
    """The one-shot invocation, or None when this CLI has no supported one.

    Deliberately not `runner_commands.build_command`: that builds an *agent turn* — streaming
    JSON, an MCP server, a permission posture, a context file. None of it applies to a process
    that reads one prompt and prints one line.

    Claude and Codex go through their adapter's `one_shot` (design D8) — no tools, on either CLI
    (F195's review). Since F195 the titler runs in the project's own directory on an excerpt of
    the transcript, which is untrusted text -- a prompt injection in it must find nothing to act
    with. `--tools ""` removes every built-in tool and still reads the project's `CLAUDE.md`,
    which is the point of running there; measured 2026-09-23 with F195's ZEBRA control,
    `--restricted` and `--setting-sources ""` both drop that memory as well, so neither is used.
    The project's own settings hooks still run, as they do in its sessions. `--strict-mcp-config`
    (with no `--mcp-config`) also removes the account's claude.ai connectors, which `--tools ""`
    leaves; measured 2026-09-24 to keep `CLAUDE.md` (F447).
    """
    adapter = get_adapter(cli)
    if adapter is not None:
        # Copilot's raises `FileNotFoundError` when its executable cannot be resolved, and keeps
        # the project's custom instructions, since the titler runs there so its memory applies
        # (`a-copilot-agent-runs-over-acp` D14).
        return adapter.one_shot("title", model=model, prompt=prompt)
    return None


def title_from_output(output: str) -> str:
    """Pull a usable title out of whatever the CLI printed.

    Takes the last non-empty line, not the first: Codex prints progress and configuration
    ahead of its answer, while Claude prints only the answer. Quotes and a trailing period are
    stripped because models add them despite being asked not to.
    """
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return ""
    candidate = lines[-1].strip().strip("\"'").rstrip(".").strip()
    return title_from_message(candidate)


def _run_titler(cmd: List[str], cwd: str, env: Optional[Dict[str, str]] = None):
    """Blocking spawn, classified as a worker's is (`worker._Spawn`); never raises into the caller.

    The worker's own runner since F240, so a title call's outcome (spawn failure, non-zero exit,
    timeout) is recorded in the same words as every other worker call's."""
    from .worker import _run_worker_process

    return _run_worker_process(cmd, cwd, TITLE_TIMEOUT_SECONDS, env)


async def _excerpt(db, conversation: Conversation) -> str:
    """The opening message and the agent's first reply, as the titler sees them."""
    first_message = (
        await db.execute(
            select(InboundQueueEntry.content)
            .where(InboundQueueEntry.conversation_id == conversation.id)
            .order_by(InboundQueueEntry.arrived_at, InboundQueueEntry.id)
            .limit(1)
        )
    ).scalar_one_or_none() or ""

    first_reply = (
        await db.execute(
            select(AgentOutput.content)
            .where(
                AgentOutput.conversation_id == conversation.id,
                AgentOutput.kind == "text",
            )
            # Time first: `sequence` restarts at 0 on every run, so ordering by it alone let a
            # later run's text become the "first reply", changing the excerpt and paying for a
            # new title from a later turn (Round 6 review of F422, measured on `:8000`).
            .order_by(AgentOutput.timestamp, AgentOutput.sequence, AgentOutput.id)
            .limit(1)
        )
    ).scalar_one_or_none() or ""

    parts = []
    if first_message:
        parts.append(f"Operator: {first_message[:_EXCERPT_LIMIT]}")
    if first_reply:
        parts.append(f"Agent: {first_reply[:_EXCERPT_LIMIT]}")
    return "\n\n".join(parts)


def excerpt_digest(excerpt: str) -> str:
    """What a generated title was made from, recorded on its `conversation_titled` event."""
    return hashlib.sha256(excerpt.encode("utf-8")).hexdigest()


async def _already_titled_from(db, conversation: Conversation, digest: str) -> bool:
    """Whether the latest generated title for *conversation* was made from this same excerpt (F422).

    `maybe_generate_title` runs after every completed turn, and `_excerpt` reads only the opening
    message and the first reply, so after the first turn the excerpt never changes: without this,
    every turn paid for another model call producing the title the conversation already had. The
    record is the `conversation_titled` event the write below already persists -- no new column,
    and the event log is never pruned. The digest rather than "any title at all" so the one case
    where the excerpt does move is still titled again: a first turn that wrote no text reply is
    titled from the opening message alone, and the reply a later turn writes is worth a better
    title. An event written before F422 carries no digest, so such a conversation is titled once
    more and then stops. A failed generation writes no event, so it is retried on the next turn.
    """
    latest = (
        await db.execute(
            select(EventLog.data)
            .where(
                EventLog.project_id == conversation.project_id,
                EventLog.event_type == "conversation_titled",
                EventLog.data["conversation_id"].as_string() == conversation.id,
            )
            .order_by(EventLog.timestamp.desc(), EventLog.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return isinstance(latest, dict) and latest.get("excerpt_digest") == digest


async def _resolve_runner(
    db, project: Project, job_runner_id: Optional[str], agent_name: str
) -> Optional[Runner]:
    """The runner that does the titling: the job's choice, else the agent's own."""
    if job_runner_id:
        runner = await db.get(Runner, job_runner_id)
        if runner is not None and runner.project_id == project.id:
            return runner
    agent = (
        (
            await db.execute(
                select(Agent).where(Agent.project_id == project.id, Agent.name == agent_name)
            )
        )
        .scalars()
        .first()
    )
    if agent is not None and agent.runner_id:
        return await db.get(Runner, agent.runner_id)
    return None


async def generate_conversation_title(*, project_id: str, conversation_id: str) -> Optional[str]:
    """Upgrade a conversation's truncated title to a generated one, if the project asked for it.

    Every exit before the spawn is a silent no-op: off by default, an operator's title is never
    replaced, and an unsupported or unbound runner is not a reason to guess an invocation.
    Returns the stored title, or None when nothing was written.
    """
    async with async_session_factory() as db:
        conversation = await get_conversation_by_id(db, conversation_id)
        if conversation is None or conversation.project_id != project_id:
            return None
        if conversation.title_set_by_operator:
            return None
        # A thread a flow, job, build or the mender started was titled when it was created
        # (`flow-threads-get-standard-titles`): no model is called for it.
        if conversation.origin in ("job", "mender"):
            return None

        project = await db.get(Project, project_id)
        job = await manager.get_job_row(db, project_id, manager.TITLES)
        if project is None or job is None or not job.enabled:
            return None

        excerpt = await _excerpt(db, conversation)
        if not excerpt.strip():
            return None
        # Before the runner is even resolved: a title already made from this excerpt is not a
        # model call at all, so nothing downstream of choosing one applies to it (F422).
        digest = excerpt_digest(excerpt)
        if await _already_titled_from(db, conversation, digest):
            return None

        runner = await _resolve_runner(db, project, job.runner_id, conversation.agent)
        if runner is None or get_adapter(runner.cli) is None:
            return None
        if damaged_provider(runner.provider_config):
            # Not titled on the GitHub subscription instead (slice 5 D7): the truncated title is
            # the floor, as for any runner that cannot spawn.
            return None
        agent_name = conversation.agent
        # The job's model, else the runner's (title-is-a-job): titling need not cost what the
        # runner's turns cost.
        model = job.model or runner.model

        # F195: the project's own directory, resolved here rather than passed in. A `cwd`
        # parameter existed and no caller ever supplied it, so every titling spawn inherited the
        # Hub process's directory and read whatever `CLAUDE.md` sat above the Hub's launch point
        # (measured: a project's "titles MUST begin with ZEBRA" was ignored, the AgentWeave
        # repository's own memory read instead). A project whose directory cannot be resolved is
        # not titled -- the truncated title is the floor, and a title written under another
        # directory's instructions is worse than it.
        try:
            workspace = await project_workspace.resolve_project_workspace(db, project_id)
        except project_workspace.ProjectWorkspaceError:
            return None
        cwd = str(workspace.root)

    from .worker import WorkerResult, budget_blocks_autonomy, one_shot_env, record_invocation

    async def _recorded(result) -> None:
        # Every title call is a worker call, so its tokens join the project total and the budget
        # like a checkpoint's (F240); the manager firing below stays its job record.
        await record_invocation(
            project_id=project_id,
            kind=TITLE_KIND,
            prompt_version=TITLE_PROMPT_VERSION,
            runner_id=runner.id,
            cli=runner.cli,
            model=model,
            conversation_id=conversation_id,
            result=result,
            prompt=_PROMPT.format(excerpt=excerpt),
        )

    try:
        cmd = build_title_command(
            cli=runner.cli, model=model, prompt=_PROMPT.format(excerpt=excerpt)
        )
        # The runner's own model provider, or none (slice 5 D7, finding 1).
        env = one_shot_env(runner.cli, runner_probe_config(runner, project))
    except FileNotFoundError as exc:
        # The CLI could not be resolved (Copilot's executable, D14): no title, the floor.
        logger.debug("conversation titling could not resolve %s: %s", runner.cli, exc)
        return None
    if cmd is None:
        return None

    # From here a model is called, or the budget says why not: one run, announced when it starts
    # and ended with a record however it ends (`manager.manager_run`).
    async with manager.manager_run(
        project_id,
        job=manager.TITLES,
        trigger="turn_completed",
        subject={"conversation_id": conversation_id},
        initiator=manager.AUTONOMOUS,
    ) as run:
        run.uses(runner_id=runner.id, cli=runner.cli, model=model)
        # Always autonomous: nobody asked for this title. At a spent budget it is not spawned and the
        # truncated title stays, which is already the titler's floor.
        gated = await budget_blocks_autonomy(project_id)
        if gated is not None:
            await _recorded(gated)
            # F721: the job's record too, as a vault job's paused call leaves one, so the Manager's
            # activity says why no title came instead of showing nothing.
            async with async_session_factory() as db:
                await manager.record_firing(
                    db,
                    project_id,
                    job=manager.TITLES,
                    trigger="turn_completed",
                    subject={"conversation_id": conversation_id},
                    runner_id=runner.id,
                    cli=runner.cli,
                    model=model,
                    outcome="failed",
                    detail=f"Did not run: {gated.error}",
                    duration_ms=0,
                    usage=None,
                )
            return None

        async with _gate:
            started = time.monotonic()
            spawn = await asyncio.to_thread(_run_titler, cmd, cwd, env)
            duration_ms = int((time.monotonic() - started) * 1000)
        output: Optional[str] = None
        if spawn.outcome == "ok":
            # Every CLI answers in JSON since F240, so its usage is read like any worker's; titled
            # from the raw stream, a conversation would be named after a fragment of JSON (R2). An
            # unparseable envelope titles nothing, the titler's existing floor.
            answer, envelope_usage, error = get_adapter(runner.cli).parse_one_shot(spawn.stdout)
            result = WorkerResult(
                "unparseable" if error is not None else "ok",
                answer_text=answer,
                usage=envelope_usage,
                exit_code=spawn.exit_code,
                duration_ms=duration_ms,
                error=error,
            )
            output = answer if error is None else None
        else:
            result = WorkerResult(
                spawn.outcome, exit_code=spawn.exit_code, duration_ms=duration_ms, error=spawn.error
            )
        await _recorded(result)
        usage = manager.usage_record(result.usage)
        failed = output is None

        title = "" if failed else title_from_output(restore_file_mentions(output or ""))

        async def _fired(db, outcome: str, detail: Optional[str]) -> None:
            await manager.record_firing(
                db,
                project_id,
                job=manager.TITLES,
                trigger="turn_completed",
                subject={"conversation_id": conversation_id},
                runner_id=runner.id,
                cli=runner.cli,
                model=model,
                outcome=outcome,
                detail=detail,
                duration_ms=duration_ms,
                usage=usage,
                answer=manager.cut_answer(output),
            )

        if not title:
            # F740: a failure says why (the spawn's or the envelope's error), as a vault job's does.
            reason = (result.error or result.outcome) if failed else None
            async with async_session_factory() as db:
                await _fired(db, "failed" if failed else "empty", reason)
            return None

        async with async_session_factory() as db:
            conversation = await get_conversation_by_id(db, conversation_id)
            # Re-read rather than reuse: the operator may have renamed it while the model thought.
            # The spawn still happened, so it is still recorded, as producing nothing that was kept.
            if conversation is None or conversation.title_set_by_operator:
                await _fired(db, "empty", None)
                return None
            conversation.title = title
            await db.commit()
            await _fired(db, "written", title)
            await persist_event(
                db,
                project_id,
                "conversation_titled",
                {
                    "conversation_id": conversation_id,
                    "agent": agent_name,
                    "title": title,
                    "excerpt_digest": digest,
                },
                agent=agent_name,
            )
        return title


@traces.traced_work(
    "conversation_title", quiet=True, attributes={"gen_ai.conversation.id": "conversation_id"}
)
async def maybe_generate_title(*, project_id: str, conversation_id: Optional[str]) -> None:
    """Fire-and-forget wrapper for the run-completion path. Never raises, never delays a turn."""
    if not conversation_id:
        return
    try:
        await generate_conversation_title(project_id=project_id, conversation_id=conversation_id)
    except Exception:  # noqa: BLE001 — a title is never worth failing a completed run over
        logger.debug("conversation titling failed", exc_info=True)
