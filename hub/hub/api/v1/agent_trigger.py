"""Agent trigger endpoint — POST /api/v1/agent/trigger

Spawns the target agent's CLI directly and returns a real run identifier immediately.
Claude Code uses a pseudo-terminal (`pty_runner.PtySession`); Codex's non-interactive
``exec --json`` uses a hidden pipe process (`pty_runner.PipeSession`). Output streams live
over the existing SSE channel (`agent_output`, `context_warning`) through the same recording
path a self-reporting agent already uses (`output_recording.py`).

This replaces the message-tag protocol (Decision 2): no synthetic `Message` row, no
`[Session: ...]` / `[NewSession]` text tags, no `execution_confidence` guess about whether
some other process might eventually pick the request up. Session identity is a typed field
on the run record (`Run.session_id`), never text embedded in a message body.

Claude, Codex and Copilot each have a `RunnerAdapter` (`hub.runner_adapters`, design
`each-runner-cli-is-one-adapter`); a Copilot turn's home and context are prepared below
(`_prepare_copilot_turn`) and the turn runs through its adapter's ACP transport. Kimi and OpenCode
are refused with a stated 501 rather than silently mishandled — there is no fallback runtime for
them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from ... import (
    agent_profiles,
    blocking,
    bound_address,
    build_retrospective,
    claude_signin,
    conversation_document,
    flow_advance,
    instance_identity,
    launch_entry,
    mcp_announce,
    project_checks,
    project_workspace,
    quiet_turns,
    readable_ids,
    requirement_evidence,
    review_on_completion,
    review_turn,
    run_liveness,
    run_secrets,
    run_waits,
    runner_config_guard,
    sibling_awareness,
    task_workspace,
    tool_server,
    traces,
    workspace_preparation,
    worktrees,
)
from ...agent_auth import hash_run_token, mint_run_token
from ...agent_roster import require_known_agent
from ...auth import get_project
from ...checkpoint_handover import consider_handover_from_run_end
from ...codex_appserver import (
    AppServerError,
    readable_exit_code,
)
from ...conversation_titles import maybe_generate_title
from ...conversations import (
    conversation_for_provider_session,
    conversation_id_for_run,
    conversation_unavailable_reason,
    foreign_session_cli,
    get_conversation_by_id,
    get_deliverable_conversation,
    give_own_worktree_if_parallel,
    model_withheld_sentence,
    name_conversation,
    new_conversation,
    runner_session_cli,
    session_not_carried_sentence,
    set_provider_session,
    thread_of,
)
from ...db.engine import async_session_factory, get_session
from ...db.models import Agent, Conversation, PermissionRequest, Project, Run, Runner, Task
from ...inbound_queue import (
    CLAUDE_NOT_SIGNED_IN_KIND,
    QueueChangedError,
    abandoned_for_run,
    deliver_entries_with_run,
    new_entry,
    return_run_entries,
    withdraw_refused_entry,
)
from ...launchability import (
    access_path_notice,
    auto_snapshot_notice,
    described_access_path,
    get_agent_config,
    latest_mcp_test,
    plane_surface_summary,
    probe_agent,
    read_only_work_sentence,
    record_harness_mcp_status,
    resolve_agent_env,
    spec_turn_notice,
    writing_agent_work_dir_sentence,
)
from ...model_catalog import (
    FULL_ACCESS_PERMISSION_MODE,
    PERMISSION_MODE_CONTROL,
    model_applies_to_cli,
    render_control_config,
    validate_overrides,
)
from ...output_recording import (
    flush_streamed,
    record_agent_output,
    record_context_usage,
    stream_agent_output,
)
from ...outside_write_record import OutsideWriteRecorder
from ...permission_requests import expire_pending_for_run
from ...provider_allowance import (
    AllowanceRefusal,
    ProviderHold,
    allowance_refusal,
    arm_allowance_wake,
    hold_for_reading,
)
from ...pty_runner import (
    STRUCTURED_OUTPUT_DIMENSIONS,
    PipeSession,
    PtySession,
    strip_ansi_escapes,
    terminate_process_tree,
)
from ...reach import REACH_GRANTS_ENV, describe_reach, effective_grants, grants_env_value
from ...run_divergence import evaluate_run_end, record_response_run
from ...run_task_binding import (
    TaskBindingError,
    bind_run_to_task,
    checkout_held_sentence,
    decided_task_refusal,
    held_task_refusal,
    rebind_conversation,
    resolve_bound_task,
    resolve_task_for_project,
    spec_document_for_task,
    task_checkout_lock,
    tasks_held_by_a_running_turn,
    under_review_refusal,
)
from ...runner_adapters import ADAPTERS, build_command, get_adapter, resolve_access_axes
from ...runner_adapters.base import RpcCallbacks as TransportRpcCallbacks
from ...runner_adapters.base import RpcTransport, RpcTurnRequest, RunnerAdapter, StreamTransport
from ...runner_commands import (
    OPERATOR_PERMISSION_MODES,
    OPERATOR_POSTURE,
    UnsupportedRunnerError,
    posture_needs_approver,
)
from ...runner_events import AccountingSample, OpenToolCalls, diagnostic_event, status_event
from ...runner_provider import has_provider, provider_override_problem, runner_probe_config
from ...scheduler import (
    REVIEWABLE_LOOP_TASK_STATUSES,
    WITH_REVIEWER_LOOP_TASK_STATUSES,
    enter_selected_task,
    finalize_job_run_for_conversation,
    own_review_remedy,
)
from ...schemas.common import RequestModel
from ...spec_manifest import SpecPathError, validate_spec_path
from ...sse import sse_manager
from ...task_transition_service import (
    ORIGIN_ACTOR,
    ORIGIN_JOB,
    ORIGIN_RUNTIME,
    TransitionRefusedError,
)
from ...task_transitions import operator, run_actor
from ...usage_accounting import (
    project_budget_state,
    record_turn_usage,
    settle_claude_session_totals,
    settle_copilot_credits,
    settle_opencode_cost,
)
from ...utils import persist_accepted_event, persist_event, short_id

logger = logging.getLogger(__name__)


async def _latest_mcp_test_or_none(
    session: AsyncSession, project_id: str, agent: str
) -> Optional[str]:
    """`latest_mcp_test`, total: a failed read is no grounds, so the run is told the call command.

    The trigger route catches only `TriggerAgentError`, so anything else raised here would answer
    500 after the operator's message was committed (verification 2026-10-01, finding 13).
    """
    try:
        return await latest_mcp_test(session, project_id, agent)
    except Exception:  # noqa: BLE001 -- no grounds is the safe answer
        logger.warning("reading %s's latest MCP test failed", agent, exc_info=True)
        return None


def run_context_file(work_dir: str, agent: str, run_id: str, *, shared: bool) -> Path:
    """Where a run's canonical context is written (FR-8: no two running runs share one).

    In a checkout only this run stands in -- a task's, a thread's, a review run's, or the agent's
    own, whose turns take turns -- it is `<agent>.md`, as it always was. In a directory several runs
    of one agent may stand in at once (the project directory a read-only agent shares, while the
    project's parallel switch is on), it is named by the run.
    """
    folder = Path(work_dir) / ".agentweave" / "context"
    return folder / (f"{agent}.{run_id}.md" if shared else f"{agent}.md")


def context_file_for(work_dir: str, agent: str, run_id: str) -> Path:
    """The context file *run_id* was given in *work_dir*: its own when it has one."""
    own = run_context_file(work_dir, agent, run_id, shared=True)
    return own if own.exists() else run_context_file(work_dir, agent, run_id, shared=False)


#: The longest prompt passed as a `-p` argument. Windows caps a whole command line at 32,767
#: characters, and the rest of a Claude turn's argv (MCP config, flags, paths) takes a few thousand;
#: a 36,537-character mender brief failed every spawn with "The filename or extension is too long".
PROMPT_ARGV_LIMIT = 24_000


def spill_long_prompt(cmd: List[str], prompt: str, context_file: Path) -> List[str]:
    """*cmd* with an over-long trailing `-p <prompt>` replaced by a pointer to a file holding it.

    A turn's prompt cannot go on stdin as a one-shot's does (F682): the turn runs in a
    pseudo-terminal. So it is written beside the run's context file and the agent is told to read
    it. A prompt that fits, or an argv that does not end in `-p <prompt>`, is returned unchanged.
    """
    if len(prompt) <= PROMPT_ARGV_LIMIT or len(cmd) < 2 or cmd[-2:] != ["-p", prompt]:
        return cmd
    input_file = context_file.with_name(f"{context_file.stem}.input.md")
    input_file.parent.mkdir(parents=True, exist_ok=True)
    input_file.write_text(prompt, encoding="utf-8")
    pointer = (
        f"This turn's input is {len(prompt):,} characters, too long to pass on the command line, "
        f"so it is in the file {input_file}. Read that whole file first (in parts if it is large) "
        "and act on it exactly as if it had been given to you here."
    )
    return cmd[:-1] + [pointer]


def remove_run_context_file(work_dir: Optional[str], agent: str, run_id: str) -> None:
    """Remove a run's own context file once it has ended. Best effort; `<agent>.md` stays."""
    if not work_dir:
        return
    with contextlib.suppress(OSError):
        run_context_file(work_dir, agent, run_id, shared=True).unlink(missing_ok=True)


def make_render_surface(
    *,
    run_id: str,
    agent: str,
    work_dir: Optional[str],
    surfaces: Dict[str, Dict[str, str]],
    on_event: Callable[[Any], Awaitable[None]],
) -> Callable[[str, Optional[bool], Optional[str]], Awaitable[List[str]]]:
    """The `render_surface` a run that tests itself is handed (`a-run-reaches-the-hub-without-mcp`
    D9): `(surface, tested, quote) -> [notice, tool section]`.

    It records what the run was told (`Run.plane_surface`) and, when the test timed out, `absent`
    by the wait's precedence; rewrites the canonical context file with the section for the decided
    surface, so the record of what the agent was told agrees with what it was sent; and, on a
    timeout, stores D12's one status event quoting Copilot's own line. Total: the writes are
    best-effort and logged, because the prompt is what the run is told, and failing it after spawn
    over a record would be worse than a stale record.
    """

    async def render(surface: str, tested: Optional[bool], quote: Optional[str]) -> List[str]:
        chosen = surfaces.get(surface) or {}
        try:
            async with async_session_factory() as db:
                run = await db.get(Run, run_id)
                if run is not None:
                    run.plane_surface = surface
                if tested is False:
                    await record_harness_mcp_status(db, run_id, "absent", source="wait")
                await db.commit()
        except Exception:  # noqa: BLE001
            logger.warning("recording run %s's surface failed", run_id, exc_info=True)
        if chosen.get("context") and work_dir:
            try:
                context_file = context_file_for(work_dir, agent, run_id)
                context_file.write_text(chosen["context"], encoding="utf-8")
            except OSError:
                logger.warning(
                    "rewriting %s's context for its surface failed", agent, exc_info=True
                )
        if tested is False:
            try:
                await on_event(
                    status_event(
                        "plane_surface",
                        summary=plane_surface_summary("absent", surface, quoted=quote),
                    )
                )
            except Exception:  # noqa: BLE001
                logger.warning("storing run %s's surface event failed", run_id, exc_info=True)
        return [text for text in (chosen.get("notice"), chosen.get("tool_surface")) if text]

    return render


async def _record_harness_report(run_id: str, status: str) -> Optional[str]:
    """Record a harness's own report about the Hub's server for this run (D1, source `harness`),
    and return what the run was told (`Run.plane_surface`). Never raises: a failing record leaves
    the run untested, the safe direction, and must not fail the run (R3)."""
    try:
        async with async_session_factory() as db:
            await record_harness_mcp_status(db, run_id, status, source="harness")
            run = await db.get(Run, run_id)
            told = run.plane_surface if run is not None else None
            await db.commit()
        return told
    except Exception:  # noqa: BLE001
        logger.warning("recording run %s's harness MCP status failed", run_id, exc_info=True)
        return None


def prepend_run_path(env: Dict[str, str], directory: Path) -> None:
    """Put *directory* first on the run's `PATH` (`a-run-reaches-the-hub-without-mcp`, D5).

    On Windows the key may be spelled `Path`; the existing key is found case-insensitively and
    reused, so the child never sees two of them (which one a process would read is undefined).
    """
    key = next((k for k in env if k.upper() == "PATH"), "PATH")
    existing = env.get(key, "")
    env[key] = str(directory) + (os.pathsep + existing if existing else "")


#: Each live run's checkout HEAD at spawn (F603), read once at its finalize; cleared when it ends.
_turn_start_heads: Dict[str, str] = {}


async def _carry_mid_turn_claim(
    db: AsyncSession,
    *,
    project_id: str,
    run: Run,
    agent: str,
    worktree: Optional[Path],
    repo_root: Optional[str],
) -> None:
    """Carry a turn's commits onto the task it claimed mid-turn (F603). Best-effort, never raises.

    Reached at finalize for every run; acts only when the run ran in an agent's own checkout and
    ended bound to a task that takes its own. The review and Land read the task's branch, so work
    left on the agent's branch was reviewed as missing and never merged.
    """
    start_head = _turn_start_heads.pop(run.id, None)
    if (
        worktree is None
        or repo_root is None
        or start_head is None
        or run.task_id is None
        or worktrees.task_id_of(worktree) is not None
    ):
        return
    try:
        task = await db.get(Task, run.task_id)
        if task is None or not task_workspace.takes_own_checkout(task):
            return
        holder = (await tasks_held_by_a_running_turn(db, project_id)).get(task.id)
        root = Path(repo_root)
        if holder is not None and holder != agent:
            problem: Optional[str] = (
                f"{holder}'s turn holds {task.display_id}'s checkout, so this turn's work stayed in "
                f"{worktree}"
            )
        else:
            inputs = await task_workspace.resolve_turn_workspace_inputs(
                db, project_id=project_id, repo_root=root, task=task
            )
            problem = await asyncio.to_thread(
                worktrees.carry_turn_work_to_task,
                root,
                worktree,
                start_head,
                task.id,
                inputs.base or "HEAD",
                inputs.prerequisites,
                inputs.approved,
            )
    except Exception as exc:  # noqa: BLE001 -- the run has ended either way
        logger.warning("could not carry run %s's work onto its task", run.id, exc_info=True)
        problem = f"carrying it failed: {exc}"
    if problem is None:
        return
    await persist_event(
        db,
        project_id=project_id,
        event_type="task_work_not_carried",
        agent=agent,
        data={"run_id": run.id, "task_id": run.task_id, "agent": agent, "reason": problem},
        severity="warn",
        commit=False,
    )


WORK_DIR_IN_HUB_DIRECTORY = (
    "Invalid work_dir: it is inside .agentweave/, which holds the Hub's own state and every "
    "agent's isolated workspace, so a turn there would run in another agent's checkout. Choose a "
    "directory of the project itself."
)


def work_dir_in_hub_directory(root: Path, resolved: Path) -> bool:
    """F669: whether a resolved work_dir is the project's `.agentweave/` or inside it. Compared
    case-normalised, so `.AgentWeave` is the same directory where the file system says it is."""
    hub_directory = os.path.normcase(str((root / ".agentweave").resolve(strict=False)))
    target = os.path.normcase(str(resolved))
    return target == hub_directory or target.startswith(hub_directory + os.sep)


#: Background writes of `task_base_from_remote` events (`_note_base_from_remote`).
_base_notes: "set[asyncio.Task[Any]]" = set()


def _note_base_from_remote(project_id: str, note: Dict[str, Any]) -> None:
    """Record on the task that its checkout started from the remote's main (FR-10). In the
    background, in a session of its own: the turn holds its own open transaction, which a second
    writer must not wait on (as `main_sync.before_start`'s row write), and a turn rolled back after
    its checkout exists must not lose the note."""

    async def write() -> None:
        from ...db.engine import async_session_factory
        from ...utils import persist_event

        try:
            async with async_session_factory() as own:
                await persist_event(own, project_id, task_workspace.TASK_BASE_FROM_REMOTE, note)
        except Exception:  # noqa: BLE001 -- the note never stops the turn
            logger.warning("could not record %s for %s", note.get("task_id"), project_id)

    job = asyncio.get_running_loop().create_task(write())
    _base_notes.add(job)
    job.add_done_callback(_base_notes.discard)


async def settle_base_notes() -> None:
    """Wait for every `task_base_from_remote` write scheduled (tests, and shutdown)."""
    while _base_notes:
        await asyncio.gather(*list(_base_notes), return_exceptions=True)


def conversation_turn_running_sentence(conversation_id: str) -> str:
    """Why a start waits on its own conversation (FR-6): one turn at a time, whatever the switch."""
    return (
        f"conversation {conversation_id} already has a turn running; this input starts when that "
        "turn ends"
    )


def shared_workspace_in_use_sentence(agent: str, workspace: Path) -> str:
    """Why a start waits on a workspace another of the agent's runs stands in (FR-8, step 3)."""
    return (
        f"another run of {agent} is working in {workspace}; this input starts there when that "
        "run ends"
    )


def same_directory(first: Optional[str], second: Path) -> bool:
    """Whether a recorded `Run.workspace_dir` names *second*, compared case- and link-normalised."""
    if not first:
        return False
    try:
        return os.path.normcase(str(Path(first).resolve(strict=False))) == os.path.normcase(
            str(second.resolve(strict=False))
        )
    except OSError:
        return False


def untasked_workspace(
    repo_root: Path,
    agent: str,
    config: Dict[str, Any],
    *,
    thread: Optional[str],
    project_is_repo: bool,
) -> Optional[Path]:
    """The worktree an untasked, non-review turn will work in, predicted before anything is
    provisioned (start algorithm, step 3): a thread's own, else the agent's shared one -- the same
    dispatch `worktrees.resolve_turn_workspace` makes for its agent arm.

    `None` where the turn gets no worktree: a read-only agent, or a project that is not a
    repository. Those runs stand in the project directory, as runs of several agents always have,
    each with its own context file and calls directory (FR-8)."""
    if not worktrees.is_writing_agent(config) or not project_is_repo:
        return None
    if thread is not None:
        return worktrees.thread_worktree_path(repo_root, agent, thread)
    return worktrees.worktree_path(repo_root, agent)


def run_calls_dir(work_dir: str, run_id: str) -> Path:
    """A run's own calls directory (FR-8), inside the calls root so the call command and the
    approver accept its files unchanged: given only where several runs of one agent share a
    directory, the project directory while the parallel switch is on."""
    return Path(work_dir) / ".agentweave" / "calls" / run_id


def run_calls_dir_notice(run_id: str) -> str:
    """What a run with its own calls directory is told: the path to write its arguments files in."""
    where = f".agentweave/calls/{run_id}/"
    return (
        f"[AgentWeave] This run's calls directory is `{where}`: other runs of you share this "
        f"workspace, so write each `aw-tool` arguments file there (`{where}1.json`, …) rather "
        "than directly in `.agentweave/calls/`, and name it the same way in the `aw-tool` command."
    )


def remove_run_calls_dir(work_dir: Optional[str], run_id: str) -> None:
    """Remove a run's own calls directory once it has ended. Best effort, and never through a
    link: a junction or symlink there is removed as itself, its target untouched."""
    if not work_dir:
        return
    folder = str(run_calls_dir(work_dir, run_id))
    with contextlib.suppress(OSError):
        if not os.path.lexists(folder):
            return
        if os.path.normcase(os.path.realpath(folder)) != os.path.normcase(
            os.path.join(os.path.realpath(os.path.dirname(folder)), run_id)
        ):
            if os.path.isdir(folder) and os.name == "nt":
                os.rmdir(folder)
            else:
                os.unlink(folder)
        else:
            shutil.rmtree(folder)


def prepare_calls_dir(work_dir: str, *, empty: bool, run_id: Optional[str] = None) -> None:
    """Make `<work_dir>/.agentweave/calls/` a real directory for this turn (design D14).

    The call command reads its arguments files only from there, and the approver gives standing
    only to files there, both refusing when any component is a link. So a `calls` that is a link,
    a junction or a file is removed -- the link itself, never its target's contents -- and a real
    directory made. A `.agentweave` that is itself a link is left alone (it may hold the project
    binding), nothing is created through it, and the turn proceeds: the calls-root rule then
    never matches for this workspace, which is the safe direction. Raises `OSError`.

    `empty` is for a workspace only this turn stands in (`a-call-mode-turn-starts-with-an-empty-
    calls-directory`): an earlier turn's files are removed, because a new conversation cannot know
    they exist and a write tool may refuse to overwrite one (F663). This reverses D14's "the agent
    may reuse them". A shared workspace is never emptied: another agent's file may be in flight.
    Each removal is best effort -- a leftover costs a retry, a refusal would cost the turn.
    """
    root = os.path.realpath(work_dir)
    agentweave = os.path.join(root, ".agentweave")
    calls = os.path.join(agentweave, "calls")
    if os.path.lexists(agentweave) and os.path.normcase(
        os.path.realpath(agentweave)
    ) != os.path.normcase(agentweave):
        logger.warning(
            "%s is a link; the Hub makes no .agentweave/calls/ through it, so the call command's "
            "arguments files have no standing in this workspace",
            agentweave,
        )
        return
    if os.path.lexists(calls):
        linked = os.path.normcase(os.path.realpath(calls)) != os.path.normcase(calls)
        if linked or not os.path.isdir(calls):
            if os.path.isdir(calls) and os.name == "nt":
                os.rmdir(calls)  # a junction or directory symlink: removes the link only
            else:
                os.unlink(calls)
    os.makedirs(calls, exist_ok=True)
    if run_id is not None:
        # FR-8: this run's own folder in a shared directory, which only it stands in.
        if (
            os.path.sep in run_id
            or (os.altsep and os.altsep in run_id)
            or run_id in ("", ".", "..")
        ):
            raise ValueError(f"not a run id: {run_id!r}")
        _prepare_own_calls_dir(os.path.join(calls, run_id))
    if not empty:
        return
    _empty_calls_dir(calls)


def _prepare_own_calls_dir(own: str) -> None:
    """A run's own calls folder: a link there is removed as itself, then a real, empty folder."""
    if os.path.lexists(own) and (
        os.path.normcase(os.path.realpath(own)) != os.path.normcase(own) or not os.path.isdir(own)
    ):
        if os.path.isdir(own) and os.name == "nt":
            os.rmdir(own)
        else:
            os.unlink(own)
    os.makedirs(own, exist_ok=True)
    _empty_calls_dir(own)


def _empty_calls_dir(calls: str) -> None:
    for name in os.listdir(calls):
        entry = os.path.join(calls, name)
        try:
            # A junction is no link to `islink`, and `rmtree` refuses one: compare real paths.
            if os.path.normcase(os.path.realpath(entry)) != os.path.normcase(entry):
                if os.path.isdir(entry) and os.name == "nt":
                    os.rmdir(entry)  # the link only
                else:
                    os.unlink(entry)
            elif os.path.isdir(entry):
                shutil.rmtree(entry)
            else:
                os.unlink(entry)
        except OSError as exc:
            logger.warning("could not remove %s from the calls directory: %s", entry, exc)


router = APIRouter(prefix="/agent", tags=["agent-trigger"])

# A running background task with no other strong reference can be garbage-collected by
# asyncio mid-execution (a well-documented footgun) — this set keeps each run's task alive
# until it finishes, regardless of the triggering request's own lifecycle.
_background_runs: set = set()

# The two live-run registries moved to `run_liveness` (design D3, open question 2): the gate that
# refuses approval while a turn is live has to read them, and `requirement_gate` importing a route
# module would invert the layering. This module is still the only writer; the reads below are
# unchanged apart from the name.
# run_ids whose stop was requested via the endpoint below. `_execute_run`'s own completion
# handling reads this once the process exits to tell "stopped deliberately" (final status
# "stopped") apart from "crashed/exited non-zero on its own" (final status "failed") — the
# exit code alone can't distinguish the two once a forced terminate is involved. The
# app-server path also polls this set directly (`run_turn`'s `should_interrupt`), since it has
# no process handle to terminate from the outside.
_stop_requested: set = set()

# How long a Codex approval waits for the operator, and how often it re-reads the decision.
# Codex holds its JSON-RPC request open throughout; unlike Claude's tool call there is no
# provider-side ceiling measured here, so this matches the Claude approver's budget rather than
# inventing a longer one.
CODEX_OPERATOR_DECISION_TIMEOUT = 120
CODEX_OPERATOR_POLL_SECONDS = 2

# The union of every adapter's transport sentinels (design D5's "the sentinel strip is the union
# over adapters") — flags that pick a runner's transport rather than being real CLI arguments, so
# none of them may leak into `build_command`'s argv. Codex's app-server opt-in/opt-out pair is the
# only member today; a later adapter with its own sentinel (e.g. an ACP opt-out) adds to this set
# without this module naming it by name.
_TRANSPORT_SENTINELS = frozenset().union(*(a.transport_sentinels for a in ADAPTERS.values()))


class TriggerAgentRequest(RequestModel):
    agent: str = Field(..., max_length=64, description="Target agent name (e.g., 'claude')")
    message: str = Field(..., max_length=10000, description="Prompt to send to the agent")
    conversation_id: Optional[str] = Field(default=None, max_length=64)
    session_mode: Optional[str] = Field(
        default=None, max_length=64, description="Deprecated legacy field"
    )
    session_id: Optional[str] = Field(
        default=None, max_length=128, description="Required when session_mode='resume'"
    )
    work_dir: Optional[str] = Field(
        default=None,
        max_length=4096,
        description="Project-relative working directory for the agent process (read-only "
        "agents only; refused for a writing agent, which always gets its isolated worktree)",
    )
    overrides: Optional[Dict[str, str]] = Field(
        default=None,
        description="Runtime control overrides (e.g. {'model': 'claude-opus-5', "
        "'effort': 'high'}), validated against the model catalog and persisted onto the "
        "conversation before it is scheduled.",
    )
    spec_document: Optional[str] = Field(
        default=None,
        max_length=512,
        description="The specification document the operator has open, when the message comes "
        "from the specification workspace. Carried into the canonical turn context, never into "
        "the stored message.",
    )
    task_id: Optional[str] = Field(
        default=None,
        max_length=64,
        description="The task this run is being started for. Binds the run and moves the task to "
        "in_progress when that move is legal. Operator-supplied: an agent cannot bind its own run, "
        "because a run that never binds is never checked at its boundary.",
    )
    review_task_id: Optional[str] = Field(
        default=None,
        max_length=64,
        description="Start this turn as a review of the named task's finished work. The agent's "
        "workspace becomes a detached checkout of the commit that task's most recent evidence "
        "names, and its own working checkout is outside the turn's boundary. Refused when the "
        "task has no evidence naming a commit, because then there is nothing to review.",
    )

    @field_validator("message")
    @classmethod
    def _refuse_an_empty_message(cls, v: str) -> str:
        # A turn with nothing to say is a paid run that can only guess (F620). Continuing a
        # conversation without new words is `POST /conversations/{id}/continue`.
        if not v.strip():
            raise ValueError(
                "message is empty: say what the agent should do, or use Continue on the "
                "conversation to resume without a new message"
            )
        return v

    @field_validator("spec_document")
    @classmethod
    def _validate_spec_document(cls, v: Optional[str]) -> Optional[str]:
        # Same validator the sync endpoint uses, so one definition of a legal specification path
        # serves both the write and the read. An empty string is "no document open", not a path.
        if v is None or v == "":
            return None
        try:
            return validate_spec_path(v)
        except SpecPathError as exc:
            raise ValueError(str(exc)) from exc


BUDGET_PASSED_OVER_NOTE = (
    "The project's token budget is spent. Agent-initiated turns are held for it; this turn ran "
    "because you started it. Raise the budget to let held work resume."
)


class TriggerAgentResponse(BaseModel):
    success: bool
    message: str
    agent: str
    run_id: Optional[str] = None
    status: str
    conversation_id: str
    provider_session_id: Optional[str] = None
    session_id: Optional[str] = None
    queue_entry_id: Optional[str] = None
    waiting_reason: Optional[str] = None
    #: Set when the project's token budget was already spent and this operator trigger ran anyway
    #: (F456). The budget gates autonomous turns only; saying so keeps "it ran" from reading as
    #: "the budget is fine".
    budget_note: Optional[str] = None


class TriggerAgentError(Exception):
    """Raised by `trigger_agent_directly` on any pre-flight rejection.

    Deliberately not `HTTPException` — this function has no FastAPI-request coupling so
    task 3.10's scheduled-job caller (`scheduler.py`) can call it directly. The `/trigger`
    route below catches this and converts it back to an `HTTPException` for HTTP callers.
    """

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        workspace_unavailable: bool = False,
        directory_state: Optional[str] = None,
        transient: bool = False,
        request_level: bool = False,
        agent_wide: bool = False,
        agent_workspace_unavailable: bool = False,
        after_rollback: Optional[Callable[[AsyncSession], Awaitable[None]]] = None,
        retry_later: bool = False,
    ) -> None:
        self.status_code = status_code
        self.detail = detail
        self.workspace_unavailable = workspace_unavailable
        self.directory_state = directory_state
        #: Does this refusal describe a condition that **clears on its own**?
        #:
        #: `schedule_agent` sorts refusals into two buckets, and the terminal one counts a delivery
        #: attempt and withdraws the entry at the third — its own comment gives the reason, that a
        #: refusal raised here "repeats identically forever". That is true of an archived agent or
        #: a review target with no commit, and false of a collision with another turn, which ends
        #: when that turn does. Classifying the second as the first drops the operator's input
        #: after three ticks of an ordinary flow (design D8).
        #:
        #: The classification is asked directly rather than derived from each cause, so a third
        #: transient refusal does not mean editing `schedule_agent` again. `workspace_unavailable`
        #: was the first of them and keeps its own name because it *also* selects an operator
        #: event; it implies this flag rather than duplicating it.
        self.transient = transient or workspace_unavailable
        #: Is this refusal about **what was asked**, rather than about the environment the agent
        #: would have run in?
        #:
        #: A second, independent question from `transient`, and deliberately not its negation.
        #: `transient` asks whether the condition clears on its own, which decides whether a
        #: delivery attempt is counted. This one asks whether waiting could ever help, which
        #: decides whether the caller who submitted the input is told *no* instead of *queued*.
        #:
        #: The non-transient population splits, and the split is the whole point (design D10 of
        #: `2026-08-28-a-refused-request-says-so`). *No runner is bound*, *the runner's CLI is not
        #: on PATH*, *the worktree could not be prepared* are all about the environment: the
        #: product queues that input on purpose so that performing the repair delivers it, which
        #: is what F96 exists to guarantee. Refusing those would delete input the Hub has promised
        #: to keep. *This task is already under review*, *the reviewer is its own author*,
        #: *there is no such agent* are about the request: no repair to the environment makes the
        #: answer different, so the operator should be told now rather than acknowledged and left
        #: waiting for something that will never happen (F108).
        #:
        #: Defaults to `False`, so an unmarked raise site keeps behaving exactly as it did. The
        #: behaviour change is the set of sites that opt in, and nothing else — a raise site added
        #: later stays queued-and-stated until somebody decides otherwise, which is the safe
        #: direction for a flag whose other value discards the operator's input.
        self.request_level = request_level
        #: Does this refusal stop the agent running **at all**, rather than blocking this input in
        #: particular?
        #:
        #: A third question, and independent of both flags above — not a combination of them.
        #: `transient` decides whether the condition clears on its own; `request_level` decides
        #: whether the caller is told *no*; this one decides whether **giving up on the input at
        #: the head of the queue would let anything else run**.
        #:
        #: That is the only question the delivery-attempt counter should be asking (design D3a of
        #: `2026-08-28-a-delivery-attempt-means-a-delivery`). F56 added counting to the refusal
        #: path because "a refusal raised here repeats identically forever, and every entry queued
        #: behind it starves along with it" — true wherever the refused entry is *in the way*, and
        #: false where the refusal stops the agent entirely, because then there is nothing behind
        #: it that dropping it would release. Measured live 2026-08-28 (F114): three messages to an
        #: agent with no runner bound destroyed the first, and two clicks of the Continue button
        #: destroyed it faster, because each one counted an attempt for a delivery nobody made.
        #:
        #: **Marked conservatively, and the axes are independent by design.** The clearest
        #: environment-level-but-entry-specific site is the **task** arm of the workspace `except`
        #: below (`Could not prepare the checkout for task ...`): nothing about the agent is wrong,
        #: and the workspace it failed to prepare is the **task's**, so the entry really is in the
        #: way of everything queued behind it and it goes on counting with no flag at all. The arm
        #: beside it — the agent's *own* workspace — is the case this paragraph used to fold into
        #: that one, and it now carries `agent_workspace_unavailable` instead; see that flag.
        #:
        #: Only refusals that are *certainly* agent-wide are marked, so an unmarked site keeps
        #: counting exactly as it did before the flag existed and no starvation can be
        #: reintroduced by getting this wrong.
        #:
        #: **Measured 2026-09-04, task 5.3 of `a-blocked-agent-workspace-holds-its-input`, and
        #: recorded because it is not what this paragraph claimed.** It cited `:479` — the *no such
        #: agent* refusal — as a site that is "request-level *and* agent-wide". It is not: that
        #: raise passes `request_level=True` and nothing else, and never passed `agent_wide` (F114
        #: marked three sites, `8450831`, and that was not one of them). **No** site in the Hub
        #: raises with both flags set. Whether the missing mark is an oversight — an agent that
        #: does not exist cannot run at all, which is this flag's own definition of agent-wide, and
        #: its queued input is being counted down and withdrawn — is a behaviour question this
        #: change does not touch and F276 in the ledger now carries.
        self.agent_wide = agent_wide
        #: Is this refusal that **the agent's own workspace** could not be prepared?
        #:
        #: The same question as `workspace_unavailable` one scope down: that flag means the
        #: *project's* workspace could not be resolved, this one means the agent's isolated
        #: worktree could not be. `resolve_turn_workspace` prepares one of two things depending on
        #: `takes_task_workspace`, and until this flag existed both failures raised the identical
        #: refusal, so nothing downstream could tell *this agent cannot work anywhere* apart from
        #: *this task's checkout is blocked* (F188).
        #:
        #: **Not a fourth spelling of `agent_wide`** (design D2 of
        #: `a-blocked-agent-workspace-holds-its-input`). `agent_wide` means giving up on the input
        #: at the head of the queue would let **nothing** else run, and its own paragraph above
        #: says only refusals that are *certainly* that are marked. An agent-workspace failure is
        #: not certainly that: a task-bound entry queued behind this one would have run in the
        #: task's checkout, which this failure does not touch. Marking it `agent_wide` would make
        #: the older flag's documented invariant false. Who is starving behind the head of the
        #: queue is a question only the scheduler can answer, because only it holds the queue, so
        #: this flag states the *cause* and `turn_scheduler` draws the conclusion.
        #:
        #: **It does not imply `transient`, unlike `workspace_unavailable`.** A project directory
        #: can come back on its own — a disconnected drive, a restore — and that is why that flag
        #: sets `transient`. A blocked agent worktree cannot: somebody has to remove the directory
        #: and prune. Borrowing `transient` would reach much further than the delivery counter as
        #: well, because `schedule_agent` returns `terminal_failure=not transient` and the job and
        #: flow-step outcomes in `scheduler.py` read it.
        self.agent_workspace_unavailable = agent_workspace_unavailable
        #: A write this refusal owes, run by `turn_scheduler` **after** it rolls back the refused
        #: dispatch (F319) -- on a session holding nothing of the dispatch's staging. F737's hold
        #: opens the operator's question this way: committing it on the dispatch's own session
        #: would make whatever the dispatch staged durable along with it.
        self.after_rollback = after_rollback
        #: Nothing else will ask again: no turn is running whose end re-drains the queue, and the
        #: condition is the machine's rather than the input's (a git that did not finish in time).
        #: `turn_scheduler` tries the agent again after a delay; the attempt is still counted, so a
        #: git that never finishes gives the input up and says so instead of retrying forever.
        self.retry_later = retry_later
        super().__init__(detail)


async def _spec_phase_for(
    session, project_id: str, spec_document: Optional[str]
) -> Tuple[Optional[str], bool, Optional[str]]:
    """The open document's (phase, is_unwritten, kind), or (None, False, None) when there is no row.

    Failure is silent by design: a turn must not be refused because the phase could not be read.
    The canonical context carries the same statement, so losing the prompt notice degrades to the
    behaviour that existed before it.

    `is_unwritten` is F51's signal: `POST /documents` ("start exploration") writes an initial
    save with `requirements: []`, so `content_digest` is already set by the time an agent's turn
    reads it — that column cannot tell "just created" apart from "genuinely written". What does
    is `requirement_digests`, which is `{}` until a submission carries at least one requirement,
    exactly the state "start exploration" leaves its own document in, and exactly when the open
    document IS the write target rather than incidental context.

    `kind` is the row's `kind` column, passed through to `spec_turn_notice` so only a change-spec
    document is asked how it will be built (D2).
    """
    if not spec_document:
        return None, False, None
    try:
        from ... import spec_lifecycle

        row = await spec_lifecycle.get_document(session, project_id, spec_document)
        if row is None:
            return None, False, None
        return row.phase, not row.requirement_digests, row.kind
    except Exception:  # noqa: BLE001 - a missing phase must never cost the turn
        return None, False, None


async def _review_task_from_entries(
    session: AsyncSession, queue_entry_ids: Optional[List[str]]
) -> Optional[str]:
    """Which task, if any, the queued entries starting this turn ask to have reviewed.

    Refuses rather than picks when two entries in one batch name different tasks. A turn has one
    workspace (design D4), so "review both" is not a thing this can mean, and choosing one silently
    would put the reviewer on one commit while its context named the other.

    Also refuses a batch mixing a review entry with a work entry (design D3, finding F66). The
    scheduler's own narrowing of `selected` (`turn_scheduler.py`) already keeps this from
    happening for anything it assembles, so a mixed batch reaching here can only be one a caller
    hand-built by naming `queue_entry_ids` directly — this is defence in depth, not the primary
    mechanism.
    """
    if not queue_entry_ids:
        return None
    from sqlalchemy import select

    from ...db.models import InboundQueueEntry

    result = await session.execute(
        select(InboundQueueEntry.review_task_id, InboundQueueEntry.task_id).where(
            InboundQueueEntry.id.in_(queue_entry_ids),
        )
    )
    rows = result.all()
    named = {review_task_id for review_task_id, _ in rows if review_task_id}
    if not named:
        return None
    if len(named) > 1:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            "this turn batches requests to review more than one task "
            f"({', '.join(sorted(named))}); a review turn has one workspace and one subject",
            request_level=True,
        )
    review_task_id = named.pop()
    # A "work entry" here means one asserting `task_id` with no `review_task_id` beside it — the
    # same distinction `inbound_queue.entry_kind` makes. An entry naming neither (a plain message
    # riding along) has no kind to conflict with a review and is not counted (the existing
    # `test_entries_agreeing_on_one_review_task_resolve_to_it` pins exactly this).
    work_task_ids = sorted(
        {task_id for review_task_id_col, task_id in rows if review_task_id_col is None and task_id}
    )
    if work_task_ids:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            f"this turn batches a request to review {review_task_id} together with work on "
            f"{', '.join(work_task_ids)}; a turn admits entries of one kind only",
            request_level=True,
        )
    return review_task_id


async def _launch_subject(
    session: AsyncSession,
    *,
    project_id: str,
    conversation: Conversation,
    queue_entry_ids: Optional[List[str]],
    task_id: Optional[str],
    review_task_id: Optional[str],
) -> "tuple[Optional[Task], bool]":
    """The task whose entry this run launches with, and whether it is a review of it (FR-7).

    Reads only, and refuses nothing: the same questions are asked again further down, where their
    refusals belong, so a turn that is going to be refused is refused by the same words in the
    same order as before. A question that would refuse here answers "no task", which launches on
    the default for the one run that never starts.
    """
    try:
        review_id = review_task_id or await _review_task_from_entries(session, queue_entry_ids)
    except TriggerAgentError:
        return None, False
    if review_id:
        task = await session.get(Task, review_id)
        if task is None or task.project_id != project_id:
            return None, False
        return task, True
    try:
        binding = await resolve_bound_task(
            session,
            project_id=project_id,
            conversation=conversation,
            queue_entry_ids=queue_entry_ids,
            task_id=task_id,
        )
    except TaskBindingError:
        return None, False
    return binding.task, False


async def turn_launch_cli(
    session: AsyncSession,
    *,
    project_id: str,
    agent_row: Agent,
    conversation: Conversation,
    queue_entry_ids: List[str],
    initiator: str,
) -> Optional[str]:
    """The CLI a turn of *conversation* from these entries would launch on, staging nothing.

    What the scheduler asks before it lets a provider hold stop the turn (FR-11): the hold is on
    one CLI, and the turn's entry -- its task's, a review's, a chat's choice or the default -- is
    what decides which CLI it meets. Answers the default's CLI where the entry cannot be read.
    """
    task, review = await _launch_subject(
        session,
        project_id=project_id,
        conversation=conversation,
        queue_entry_ids=queue_entry_ids,
        task_id=None,
        review_task_id=None,
    )
    entry = await launch_entry.resolve(
        session,
        agent_row,
        task=task,
        review=review,
        conversation_id=conversation.id,
        chat_runner_id=launch_entry.chat_runner(conversation, initiator=initiator),
        fix=False,
    )
    runner_id = entry.runner_id if entry is not None else agent_row.runner_id
    runner = await session.get(Runner, runner_id) if runner_id else None
    return runner.cli if runner is not None else None


async def _review_cause_from_entries(
    session: AsyncSession, queue_entry_ids: Optional[List[str]], review_task_id: str
) -> "tuple[str, Optional[str]]":
    """The `(origin, job_id)` a review staged for `review_task_id` is recorded with.

    Read off the delivered entries that name the task (`a-flows-own-moves-are-recorded-as-the-flows`,
    D-context): an operator entry among them means the operator asked (`actor`, as before);
    otherwise an entry a scheduled job queued means the job did. A divergence restaff, or a review
    named by the request alone, stays the operator's request -- a cause this change does not name.

    **The Hub's own hand-off to a reviewer** (`mender.hand_to_review` queued by
    `review_on_completion` -- a `job` entry with no job -- or by the mender) is recorded as
    `runtime`, which the caller stages as the reviewer's own run: the Hub acts *as* that run, the
    way it moves a task to `in_progress` when a run binds (HSTRR-6). It fell through to `actor`
    before, staged as the operator, so a task's history said the operator had started a review
    nobody asked for (two acceptance drives, 2026-11-13).
    """
    if not queue_entry_ids:
        return ORIGIN_ACTOR, None
    from sqlalchemy import select

    from ...db.models import InboundQueueEntry

    result = await session.execute(
        select(InboundQueueEntry.origin_type, InboundQueueEntry.job_id).where(
            InboundQueueEntry.id.in_(queue_entry_ids),
            InboundQueueEntry.review_task_id == review_task_id,
        )
    )
    rows = result.all()
    if any(origin_type == "operator" for origin_type, _ in rows):
        return ORIGIN_ACTOR, None
    for origin_type, job_id in rows:
        if origin_type == "job" and job_id:
            return ORIGIN_JOB, job_id
    if any(origin_type in ("job", "mender") for origin_type, _ in rows):
        return ORIGIN_RUNTIME, None
    return ORIGIN_ACTOR, None


async def review_dispatch_refusal(
    session: AsyncSession, task: "Task", *, reviewer: str, thread: Optional[str] = None
) -> "Optional[Tuple[int, str]]":
    """Why *reviewer* may not be dispatched to review *task*, or `None`.

    The read-only half of what `enter_selected_task` would refuse, so the operator's route can
    answer immediately instead of queueing an entry whose turn will never start. Stated here once
    and called from both places rather than written twice: the dispatch is still the authority --
    the flow path never passes through the route -- and this must not drift from it.

    Design D8, D9 and D5, in the order they become knowable; the holder check (F438) comes after
    the author rules (F654), so an author asking to review is told it is the author.

    **Where no agent is recorded as completing the task, an agent that recorded evidence for it is
    its author, and is refused here too** (F306). This is the same rule the transition guards state
    — `_guard_author_is_not_reviewer` refuses that agent's verdict and
    `_guard_reviewer_is_not_the_author` refuses entering review with it as the holder — read from
    the same record through the same function, `agents_that_recorded_evidence_for`, alone and never
    the union. Without it the dispatch finds no completer and permits, the turn runs, and the
    verdict is refused afterwards: a turn paid for whose conclusion has nowhere to go
    (`task-lifecycle-governance`: a review that cannot be staffed is refused before a turn starts).
    """
    # Imported here, not at module scope: this module is imported back by `task_transitions`'s
    # neighbours, and the service imports nothing from the API layer.
    from ...task_transition_service import NEW_THREAD, authorship_reason

    if task.status not in (REVIEWABLE_LOOP_TASK_STATUSES + WITH_REVIEWER_LOOP_TASK_STATUSES):
        return (
            status.HTTP_409_CONFLICT,
            f"Task {task.id} is {task.status!r}, which is not a status a review starts from. "
            f"A review begins from work that is awaiting one. Staffing a reviewer onto this task "
            f"would take it from whoever holds it and move it nowhere.",
        )
    # By thread (D2): *thread* is the lineage the review would run in, where the caller names an
    # existing conversation; otherwise the dispatch opens a new one, which no authoring thread is.
    reason = await authorship_reason(session, task, reviewer, thread=thread or NEW_THREAD)
    if reason is not None:
        # F505: whether or not another agent completed it -- the verdict guard's rule, read alike.
        # One clause, `authorship_reason`, shared with the transition guards (FR-8).
        return (
            status.HTTP_403_FORBIDDEN,
            f"Cannot review task {task.id} as {reviewer!r}: {reason}, so its verdict would be "
            f"refused and the review could never end. {own_review_remedy(task)}",
        )
    # F654: after the author rules, so an author asking to review is told that, not who holds it.
    if (
        task.status in WITH_REVIEWER_LOOP_TASK_STATUSES
        and task.assignee
        and task.assignee != reviewer
        and not await holder_may_be_replaced(session, task, agent=reviewer)
    ):
        return (status.HTTP_409_CONFLICT, await holder_refusal(session, task))
    return None


async def holder_refusal(session: AsyncSession, task: "Task") -> str:
    """The holder check's refusal, written once for both sites (F438).

    "Let the review in flight finish" is true only while a turn of the holder's is running or queued
    on the task (`TaskAttendance.attends`). A holder with none -- a reviewer whose review ended
    without a verdict, outside a recorded restaff -- has no review in flight, and the operator is
    told so rather than sent to wait for one.
    """
    from ...run_task_binding import task_attendance

    attendance = await task_attendance(session, task.project_id)
    if attendance.attends(task.id, task.assignee):
        waiting = "Let the review in flight finish."
    else:
        # F654: the remedy that worked on the sweep -- asking the named reviewer again -- first.
        waiting = (
            f"{task.assignee!r} has no turn running or queued on it, so no review is in flight. "
            f"Ask {task.assignee!r} to review it again (a review turn for {task.assignee!r} on "
            f"this task), or:"
        )
    return f"Task {task.id} is already under review by {task.assignee!r}. {waiting} " + (
        own_review_remedy(task)
    )


async def holder_may_be_replaced(
    session: AsyncSession,
    task: "Task",
    *,
    agent: str,
    queue_entry_ids: Optional[List[str]] = None,
) -> bool:
    """May *agent*'s review replace the holder of this `under_review` task? (D5 of
    `a-flow-stages-its-review-in-the-dispatch`)

    The holder check refuses a review of a task already held by a different **reviewer**, because a
    handover that travels no transition leaves the history unable to explain who holds it. Two
    holders are not that, and since the dispatch stages every review both reach it:

    * **An author** (F70's wedge, F142, F167, F505), by the rule that sent the task to the ladder
      (`assignee_produced_the_work`) -- and only while no turn of its own is on the task: an author
      holder that is running or queued there is attended, and replacing it would put a second
      review beside a live one (operator, 2026-09-24). Both sites.
    * **A recorded restaff**, at the dispatch only: an entry being delivered is the divergence
      response to this holder's own silent review -- `origin_type == "divergence"`, naming the task
      and *agent*, its `divergence_source_run_id` a run of the holder's whose `RunDivergence` was
      `review`/`restaffed` and has no response run yet. That row, the entry and the response run
      explain the handover. A plain request is still refused (option (ii), not (iii)).
    """
    from sqlalchemy import select

    from ...db.models import InboundQueueEntry, RunDivergence
    from ...run_task_binding import task_attendance
    from ...task_transition_service import assignee_produced_the_work

    if await assignee_produced_the_work(session, task):
        attendance = await task_attendance(session, task.project_id)
        return not attendance.attends(task.id, task.assignee)
    if not queue_entry_ids:
        return False
    sources = set(
        (
            await session.execute(
                select(InboundQueueEntry.divergence_source_run_id).where(
                    InboundQueueEntry.id.in_(queue_entry_ids),
                    InboundQueueEntry.origin_type == "divergence",
                    InboundQueueEntry.review_task_id == task.id,
                    InboundQueueEntry.agent == agent,
                    InboundQueueEntry.divergence_source_run_id.isnot(None),
                )
            )
        ).scalars()
    )
    if not sources:
        return False
    restaff = await session.execute(
        select(RunDivergence.id).where(
            RunDivergence.run_id.in_(sorted(sources)),
            RunDivergence.task_id == task.id,
            RunDivergence.agent == task.assignee,
            RunDivergence.policy_applied == "review",
            RunDivergence.outcome == "restaffed",
            RunDivergence.response_run_id.is_(None),
        )
    )
    return restaff.first() is not None


# Bounds and default of a question wait, restated from `mcp_server.py`.
#
# Restated rather than imported, in the direction that is possible: `mcp_server` is spawned
# standalone and may import only stdlib and fastmcp, so it cannot import from here and already
# restates `MIN_WAITING_SECONDS`/`MAX_WAITING_SECONDS` under a comment ending "A test asserts the
# two agree". `test_question_wait_resolution.py` is that test for these.
QUESTION_WAIT_ENV = "AW_QUESTION_TIMEOUT"
QUESTION_WAIT_DEFAULT = 240
QUESTION_WAIT_MIN = 10
QUESTION_WAIT_MAX = 600


def _parse_question_wait(raw: Optional[str]) -> int:
    """`mcp_server._configured_wait`'s rules, Hub-side.

    Anything absent, unparseable or out of range falls back to the default rather than raising —
    the tool will take exactly that fallback, and the Hub's recorded deadline has to describe the
    wait the tool actually performs, not the one the setting intended.
    """
    if not raw:
        return QUESTION_WAIT_DEFAULT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return QUESTION_WAIT_DEFAULT
    return value if QUESTION_WAIT_MIN <= value <= QUESTION_WAIT_MAX else QUESTION_WAIT_DEFAULT


def effective_question_wait(agent_row: Optional[Agent]) -> int:
    """How long *agent_row*'s next run will wait for an answer, in seconds.

    **The Hub owns every input to this, which is why the ask carries nothing** (design D3). Rounds
    1 and 2 of this change had the ask send `wait_seconds` on the agent-facing schema, on the
    stated ground that the Hub could not compute the deadline. It can, and the alternative was not
    merely more expensive but wrong: `wait_seconds` would arrive over the run's own credential, so
    the refusal in `POST /questions/wait-ended` — the thing that keeps an expiry a report of a fact
    rather than a lever — would have compared the report against a number the reporting party
    chose.

    Resolved in the order the spawn below writes the environment, so the two cannot disagree:

    1. the agent's own resolved `env_vars`, which `resolve_agent_env` merges over the Hub's
       environment;
    2. the Hub's own environment, which is what an unconfigured run inherits;
    3. `Agent.question_timeout_seconds`, which this function's caller writes **last** and which
       therefore overrides both;

    then `_configured_wait`'s parse, because the tool applies it to whatever ends up there.
    """
    raw: Optional[str] = None
    env_vars = ((agent_row.config if agent_row is not None else None) or {}).get("env_vars") or {}
    if QUESTION_WAIT_ENV in env_vars:
        raw = str(env_vars[QUESTION_WAIT_ENV])
    else:
        raw = os.environ.get(QUESTION_WAIT_ENV)
    if agent_row is not None and agent_row.question_timeout_seconds is not None:
        raw = str(agent_row.question_timeout_seconds)
    return _parse_question_wait(raw)


class _ReviewCheckoutClaim:
    """A review checkout this call provisioned, until a run takes it over (F326).

    `task-lifecycle-governance`: *"A refused review leaves no checkout behind"*, for any reason.
    `prepare_review_turn` provisions `.agentweave/reviews/<reviewer>` part-way through the trigger,
    and every refusal after it -- the context write, the runner, the Hub's own address, delivery
    itself -- left that checkout registered. Held by the wrapper rather than released at each
    refusal, so a refusal added later is covered without anyone remembering to. Only a checkout
    *this call* provisioned is ever released: a refusal ahead of provisioning ("already running a
    turn") may be looking at a checkout a live review is standing in.
    """

    def __init__(self) -> None:
        self.repo_root: Optional[Path] = None
        self.reviewer: Optional[str] = None
        #: The checkout provisioned: the reviewer's shared one, or this run's own (FR-8).
        self.workspace: Optional[Path] = None
        self.handed_off = False
        #: Held until the call ends; entered at the D8 check (F668).
        self.locks = contextlib.AsyncExitStack()


async def trigger_agent_directly(**kwargs: Any) -> TriggerAgentResponse:
    """Validate and spawn *agent* directly, returning its run identifier.

    The core of what `POST /agent/trigger` does (see that route below), factored out so a
    scheduled job (`scheduler.py`, task 3.10) goes through the exact same direct-execution
    path a manual trigger does — no synthetic `Message` for the watchdog to later detect and
    re-trigger, which is the same class of indirection Decision 2 already removed from the
    manual-trigger path in task 3.5. Raises `TriggerAgentError` on any rejection.

    Takes `_trigger_agent_directly`'s keyword arguments. The wrapper exists for two things: a
    review checkout this call provisioned is released if the call does not end in a started run,
    and a task checkout's D8 lock (F668) is held until the call ends, and so is the task's
    "Preparing checkout" (`workspace_preparation.holding_until_started`).
    """
    claim = _ReviewCheckoutClaim()
    try:
        # A task reads "Preparing checkout" from its checkout's start until its run's row exists,
        # never "Not started" in between (TSBVD-10).
        async with claim.locks, workspace_preparation.holding_until_started():
            return await _trigger_agent_directly(**kwargs, review_claim=claim)
    except BaseException:
        if claim.repo_root is not None and claim.reviewer is not None and not claim.handed_off:
            try:
                if claim.workspace is not None and worktrees.is_review_run_checkout(
                    claim.repo_root, claim.workspace
                ):
                    await asyncio.to_thread(
                        worktrees.release_review_run_checkout, claim.repo_root, claim.workspace
                    )
                else:
                    await asyncio.to_thread(
                        worktrees.release_review_checkout, claim.repo_root, claim.reviewer
                    )
            except Exception:  # noqa: BLE001 — the refusal is what the caller needs to see
                logger.exception("Could not release %s's refused review checkout", claim.reviewer)
        raise


def _archived_to_trigger(agent: str) -> str:
    return f"{agent} is archived and cannot be triggered. Unarchive it first."


def _not_an_agent_to_trigger(agent: str) -> str:
    return (
        f"{agent} is not an agent in this project, so there is nothing to trigger. "
        f"Create it in the Hub UI, or correct the name — if a scheduled job names it, that "
        f"job will keep failing until the name is fixed."
    )


async def _trigger_agent_directly(
    *,
    project_id: str,
    agent: str,
    message: str,
    conversation_id: str,
    work_dir: Optional[str] = None,
    session: AsyncSession,
    queue_entry_ids: Optional[List[str]] = None,
    turn_depth: Optional[int] = None,
    initiator: str = "operator",
    spec_document: Optional[str] = None,
    task_id: Optional[str] = None,
    divergence_source_run_id: Optional[str] = None,
    review_task_id: Optional[str] = None,
    review_claim: _ReviewCheckoutClaim,
) -> TriggerAgentResponse:
    from sqlalchemy import select

    try:
        worktrees.validate_agent_name(agent)
    except ValueError as exc:
        raise TriggerAgentError(status.HTTP_400_BAD_REQUEST, str(exc), request_level=True) from exc

    # A folded name launches nothing, whichever path got here (FR-5); asked before the conversation
    # so the refusal names the profile rather than a conversation that is archived or closed.
    folded_refusal = await agent_profiles.folded_refusal(session, project_id, agent)
    if folded_refusal:
        raise TriggerAgentError(status.HTTP_409_CONFLICT, folded_refusal, request_level=True)

    conversation = await get_deliverable_conversation(
        session,
        project_id=project_id,
        agent=agent,
        conversation_id=conversation_id,
        by="trigger",
    )
    if conversation is None:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            await conversation_unavailable_reason(
                session, project_id=project_id, agent=agent, conversation_id=conversation_id
            ),
        )

    agent_row_result = await session.execute(
        select(Agent).where(Agent.project_id == project_id, Agent.name == agent)
    )
    agent_row = agent_row_result.scalars().first()
    if agent_row is None:
        # Says the agent is absent, not that it lacks a runner (F33). The old wording sent the
        # operator to configure a roster entry that was never there — measured 2026-08-25, where a
        # job for a mistyped agent reported "has no runner bound" every five minutes. The
        # `runner_id is None` branch below is the case that message actually describes.
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT, _not_an_agent_to_trigger(agent), request_level=True
        )
    if agent_row.runner_id is None:
        config = await get_agent_config(project_id, agent, session)
        probe = probe_agent(agent, config)
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            probe["reason"] or f"{agent} is not currently launchable.",
            agent_wide=True,
        )
    if agent_row.lifecycle == "archived":
        # `agent-configuration`'s spec states "nothing runs an archived agent" as the reason a
        # blocked send need not open a new conversation as a workaround — that sentence is only
        # true if this is enforced here, the one choke point both a manual trigger and a queued
        # delivery (`turn_scheduler.py`) go through. Without it, an archived agent that was
        # queued or triggered directly before archiving (or by a caller that names it explicitly)
        # would still spawn a real run and inherit whatever authority its name carries — the
        # D15 gap `2026-08-19-a-loop-writes-its-own-queue`'s A5.3 documented as surviving the
        # literal name-reuse scenario a unique index already blocks.
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            _archived_to_trigger(agent),
            request_level=True,
        )
    # Which entry of the agent's pool this run launches with (`a-profile-runs-each-task-on-a-
    # runner-and-model-chosen-from-its-pool`, FR-7, FR-8, FR-13): a task's builder or review run
    # its task's entry, every other run the pool's default. Decided before anything reads the
    # runner, because the runner is what the probe, the adapter and the command are built from. A
    # first run of a task's role fixes its entry on the task, staged with this dispatch, so a
    # refusal below rolls it back with everything else.
    launch_task, launch_review = await _launch_subject(
        session,
        project_id=project_id,
        conversation=conversation,
        queue_entry_ids=queue_entry_ids,
        task_id=task_id,
        review_task_id=review_task_id,
    )
    entry = await launch_entry.resolve(
        session,
        agent_row,
        task=launch_task,
        review=launch_review,
        conversation_id=conversation.id,
        chat_runner_id=launch_entry.chat_runner(conversation, initiator=initiator),
    )
    runner_row = await session.get(
        Runner, entry.runner_id if entry is not None else agent_row.runner_id
    )
    if runner_row is None or entry is None:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            f"{agent}'s bound runner no longer exists.",
            agent_wide=True,
        )

    config = await get_agent_config(project_id, agent, session)
    # The bound Runner record is now the sole source of which CLI/model to launch —
    # legacy config-dict runner/model keys (from session-synced or self-registered
    # config) are superseded, not merged. See
    # openspec/changes/runner-agent-charter-separation/specs/runner-registry/spec.md.
    # With its `provider_config`, which the probe judges and `resolve_agent_env` (below) carries
    # to the Copilot `guard_env` (slice 5 D7).
    config.update(runner_probe_config(runner_row, await session.get(Project, project_id)))
    probe = probe_agent(agent, config)
    runner = probe["runner"]

    # Checked before launchability: whether we know how to spawn this runner at all is a
    # more fundamental, permanent gate than whether its CLI happens to be on PATH right
    # now, and keeps the response deterministic regardless of what's installed on the Hub
    # host (an unimplemented runner is still unimplemented even if its CLI is present).
    adapter = get_adapter(runner)
    if adapter is None:
        raise TriggerAgentError(
            status.HTTP_501_NOT_IMPLEMENTED,
            f"Direct spawn for runner {runner!r} is not implemented yet "
            f"(supported: {', '.join(ADAPTERS)}). "
            "This runner has no Hub-owned execution adapter.",
            request_level=True,
        )

    if not probe["runnable"]:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            probe["reason"] or f"{agent} is not currently launchable.",
            agent_wide=True,
        )

    # The start algorithm (`one-profile-runs-many-turns-at-once-on-different-tasks`). Step 5 first,
    # so a project with the switch off is answered exactly as before this change: one running run
    # per agent. The agent's running runs' directories are kept for step 3 further down.
    gate_project = await session.get(Project, project_id)
    parallel = bool(gate_project is not None and gate_project.profiles_run_in_parallel)
    agent_running_dirs: List[Optional[str]] = list(
        (
            await session.execute(
                select(Run.workspace_dir).where(
                    Run.project_id == project_id, Run.agent == agent, Run.status == "running"
                )
            )
        )
        .scalars()
        .all()
    )
    if agent_running_dirs and not parallel:
        raise TriggerAgentError(status.HTTP_409_CONFLICT, f"{agent} already has a run in progress.")
    # Step 1, whatever the switch: a conversation has one running turn at a time, so two processes
    # never resume one provider session (FR-6). Asked of every run, not only this agent's: the
    # conversation is the subject.
    conversation_running = await session.execute(
        select(Run.id)
        .where(
            Run.project_id == project_id,
            Run.conversation_id == conversation.id,
            Run.status == "running",
        )
        .limit(1)
    )
    if conversation_running.scalar() is not None:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            conversation_turn_running_sentence(conversation.id),
            # It clears when that turn ends, whose run-end re-drain starts this one.
            transient=True,
        )

    # Resolution order (design.md): conversation.runtime_overrides -> runner.model / runner
    # defaults -> catalog control defaults. Overrides were already validated against the
    # catalog when the operator set them (`trigger_agent`'s /trigger handler), so they are
    # trusted here rather than re-validated per turn.
    # FR-10: a chat's own model and effort are the operator's choice in that chat, and travel no
    # further: a task's run, a review, a job firing and a peer message launch with their entry's.
    conversation_overrides = launch_entry.entry_overrides(
        dict(conversation.runtime_overrides or {}), entry, chat=initiator == "operator"
    )
    if has_provider(runner_row.provider_config):
        # A provider runner's model is the runner's, whatever the conversation stores: one stored
        # before the runner gained a provider, or before the agent was rebound to it, is a `copilot`
        # catalog id the provider's API does not know. Left in place, not applied, so rebinding
        # back restores it (design D7, R3).
        model = config.get("model")
        withheld_model = None
    else:
        # A stored model the bound CLI does not offer is not passed to it (F1024: Copilot was
        # launched with Claude's `haiku`, ran its own default, and the Hub recorded `haiku`). It
        # stays on the conversation, so the composer's next send is not refused for re-sending it
        # and rebinding back to its CLI applies it again (`rebinding-an-agents-runner-starts-clean`
        # D4).
        stored_model = conversation_overrides.get("model")
        withheld_model = (
            stored_model
            if stored_model and not model_applies_to_cli(runner_row.cli, stored_model)
            else None
        )
        model = (None if withheld_model else stored_model) or config.get("model")
    control_overrides = {k: v for k, v in conversation_overrides.items() if k != "model"}
    # The agent's default posture sits between the conversation's own choice and the built-in
    # fallback. It has to be applied here rather than only in the composer, because a run
    # triggered by a peer message or a scheduled job has no composer to state one — and those are
    # exactly the runs where "what may this agent do unattended" is the question being asked.
    #
    # A default that routes calls through an approver (`manual`, `workspace`) is not inherited by a
    # run that has none -- `hub_client: "cli"` injects no tool server -- because it would reach
    # Claude as `--permission-mode manual` with nobody to answer: every write refused, no card, no
    # Activity line (F933). Such a run keeps the runner's own at-rest posture. Read from the same
    # axes the run is given, which also decide `mcp_command` below.
    hub_client = config.get("hub_client")
    # Read before the sentinel strip further down — `resolve_access_axes` needs the runner's
    # **raw** `Runner.flags` (design D4): axis 2 for a Codex app-server run depends on whether the
    # opt-out sentinel is present, which the strip would already have removed.
    runner_flags = list(runner_row.flags or [])
    axes = resolve_access_axes(adapter, hub_client=hub_client, flags=runner_flags)

    def _inheritable(posture: Optional[str]) -> bool:
        return bool(posture) and not (axes.approvals == "none" and posture_needs_approver(posture))

    if (
        _inheritable(agent_row.default_permission_mode)
        and PERMISSION_MODE_CONTROL not in control_overrides
    ):
        control_overrides[PERMISSION_MODE_CONTROL] = agent_row.default_permission_mode
    # Then the project's, for every agent with none of its own (reach-1019, D1), and the reach
    # grants this agent's judge decides with: its own, replacing the project's whole, or theirs.
    project_row = await session.get(Project, project_id)
    if (
        project_row is not None
        and _inheritable(project_row.default_permission_mode)
        and PERMISSION_MODE_CONTROL not in control_overrides
    ):
        control_overrides[PERMISSION_MODE_CONTROL] = project_row.default_permission_mode
    run_grants = effective_grants(
        project_row.reach_grants if project_row is not None else None, agent_row.reach_grants
    )
    try:
        workspace_root = await project_workspace.resolve_project_workspace(session, project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            f"Project workspace is unavailable: {exc}",
            workspace_unavailable=True,
            directory_state=exc.directory_state,
        ) from exc
    repo_root = workspace_root.root
    # The run's `AW_REACH_GRANTS`, with `{temp}`/`{project}` resolved: what the judge decides with
    # and what the turn context tells the agent, from one value so the two cannot disagree.
    granted = grants_env_value(run_grants, project_root=str(repo_root))

    # Which task this turn is about, answered before *anything* is provisioned for it (D2) —
    # before the review checkout, before the worktree, and before the turn context is rendered.
    #
    # Two problems, one answer. A builder triggered on a task could not find the document it was
    # implementing: the read tool documents its argument as "the path, as given in your turn
    # context", and a task-triggered context gave no path and no document id. Observed twice in one
    # run, in two conversations — the second time it blocked recording evidence entirely, and the
    # agents worked around it by messaging each other for the path. And a turn naming a task the
    # project does not have used to be refused only *after* its worktree was on disk, so a mistyped
    # id left a checkout and a branch behind for an agent that never ran.
    #
    # Below `resolve_project_workspace`, deliberately: an unavailable project directory is the more
    # actionable of two simultaneous truths, so it keeps its 409 and its `directory_state`. Above
    # every `work_dir` and review-turn refusal, equally deliberately: the task id is the more
    # specific statement, and it is what decides which workspace the turn would have had at all.
    # `hub/tests/test_task_resolved_before_workspace.py` pins all four of those answers.
    #
    # Reads only. The staging that acts on this stays where it is, below, before delivery.
    binding = await resolve_bound_task(
        session,
        project_id=project_id,
        conversation=conversation,
        queue_entry_ids=queue_entry_ids,
        task_id=task_id,
    )
    yolo = bool(config.get("yolo"))
    # A session is resumed only by the CLI that made it. One known to be another CLI's is given up
    # and a new one started: Copilot alone survives being handed a foreign id, and a Claude launch
    # handed Copilot's failed the operator's turn twice (F1023). The decision is made here, where
    # every turn passes (manual, queued, job, peer), and not at the rebind, which an unbind or a
    # deleted runner leaves with no previous CLI to compare. A session of unknown CLI is resumed as
    # before (`rebinding-an-agents-runner-starts-clean` D1, D3).
    # Compared as the runner's session identity, not its bare CLI, so a Copilot runner switched
    # between ACP and the SDK gives up the other transport's session too (`copilot-runs-through-
    # its-sdk-with-a-context-window-you-choose` D2).
    session_cli = runner_session_cli(runner, runner_row.transport)
    crossed_from = foreign_session_cli(conversation, session_cli)
    resume_session_id = None if crossed_from else conversation.provider_session_id
    session_mode = "resume" if resume_session_id else "new"
    env = resolve_agent_env(runner, config)

    # Task 5.1/5.2: a writing agent gets its own git worktree, isolated from every other
    # agent's (Decision 7). A custom work_dir cannot override that isolation. Read-only
    # agents may retain the existing project-relative work_dir behavior.
    #
    # Only where there *is* isolation to override. A project directory that is not a git
    # repository has none, so refusing there would be a guard with no subject.
    # Off the loop (`blocking`, D1): every git call of a turn start runs in a thread, so the
    # seconds a large checkout's `worktree add` takes freeze no other request.
    project_is_repo = await blocking.run(worktrees.is_git_repo, repo_root)
    # A review turn's workspace is decided before anything else, because it replaces the ordinary
    # resolution rather than adjusting it (design D4: exactly one workspace per review turn).
    #
    # Read off the queue entries when the caller did not name one, exactly as `task_id` is: the
    # scheduler starts this turn from a later call than the one that queued the request, so an
    # argument alone would be gone by the time the turn exists.
    if not review_task_id:
        review_task_id = await _review_task_from_entries(session, queue_entry_ids)
    # A read-only agent holds no task's work (F425). Its turn bound to a task would get no checkout
    # of its own (`takes_task_workspace` asks `is_writing_agent`), so it would run, unsnapshotted,
    # in the project directory. This is the one place an assignment becomes writing, whichever of
    # the doors assigned it, so it is the guarantee; the doors refuse earlier only to be legible.
    # Above every workspace decision, and a review turn is exempt: reviewing is the intended use.
    if binding.task is not None and not review_task_id and not worktrees.is_writing_agent(config):
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            read_only_work_sentence(agent, binding.task.id),
            # About what was asked: no repair to the environment makes this turn safe to start.
            request_level=True,
        )
    # Minted before the review is staged, so a review the Hub started by itself is recorded as this
    # run's move rather than the operator's (HSTRR-6). Only a string until the `Run` row is written
    # below, and a refused dispatch rolls the staged transition back with everything else.
    run_id = f"run-{short_id()}"
    review_context = None
    if review_task_id:
        if work_dir:
            raise TriggerAgentError(
                status.HTTP_400_BAD_REQUEST,
                "work_dir cannot be combined with a review turn: a review turn's workspace is the "
                "checkout of the commit under review.",
                request_level=True,
            )
        # **Staffing the review, and every refusal it can raise, before the checkout exists.**
        #
        # Finding F76: this path provisioned the reviewer's detached checkout and staffed nothing,
        # so the reviewer did the work and then met four correct refusals with no exit between
        # them -- it could not move the task (still assigned to its author), record evidence, or
        # report. The flow path has staffed since F45; the same statement is called here, so one
        # operation stops having two behaviours.
        #
        # Before `prepare_review_turn`, not after (design D10): `run-task-binding` requires that a
        # request which is going to be refused leaves no workspace behind. Free to do here because
        # `apply_transition` neither commits nor flushes -- the staffing joins this dispatch's
        # transaction as pending state, and a refusal below (including `ReviewTurnRefused` from
        # the provisioning that now follows) leaves it pending, uncommitted.
        #
        # Pending is not abandoned, and this comment used to claim it was: this function does not
        # roll back, and its caller used to commit the session it was handed, staging and all, so
        # a review refused for a pruned commit left the task staffed for a review that did not
        # happen (F319). It is abandoned because `turn_scheduler.schedule_agent` -- the one caller
        # -- rolls the session back as the first thing it does with a `TriggerAgentError`, before
        # it records the refusal (`a-refused-review-leaves-nothing-behind`, design D1). A second
        # caller has to do the same, and
        # `test_a_refused_review_leaves_nothing_behind.py::test_trigger_agent_directly_has_one_caller`
        # fails when one appears, so that it has to be read first.
        try:
            review_task = await resolve_task_for_project(session, review_task_id, project_id)
        except TaskBindingError as exc:
            raise TriggerAgentError(status.HTTP_409_CONFLICT, str(exc), request_level=True) from exc

        # Design D8, and the reason this guard is here rather than inside `enter_selected_task`:
        # that function writes the assignee *before* its status branch, and the branch has no
        # `else`. So staffing a task that is neither awaiting review nor already in review would
        # reassign it and travel no transition -- taking live work from the agent doing it and
        # moving it nowhere. The flow path cannot reach that (its ladder only selects reviewable
        # tasks), so a guard inside the shared function would sit where it could never fire. The
        # operator names a task id directly, and the only other check on this route asks whether
        # evidence names a commit, which is true of tasks that are still `in_progress`.
        if review_task.status not in (
            REVIEWABLE_LOOP_TASK_STATUSES + WITH_REVIEWER_LOOP_TASK_STATUSES
        ):
            raise TriggerAgentError(
                status.HTTP_409_CONFLICT,
                f"Task {review_task.id} is {review_task.status!r}, which is not a status a review "
                f"starts from. A review begins from work that is awaiting one. Staffing a reviewer "
                f"onto this task would take it from whoever holds it and move it nowhere.",
                request_level=True,
            )
        # Design D9. The `under_review` branch below is idempotent in its *status* but not in its
        # assignee, which is written unconditionally -- so dispatching a review for a task already
        # held by someone else would replace the holder and travel no transition, leaving a
        # handover this task's append-only history could not explain. Reached on the flow path
        # too, since the dispatch stages a flow's review (`a-flow-stages-its-review-in-the-
        # dispatch`, D1): its F70 recovery meets the author it replaces here, and a divergence
        # restaff meets the silent reviewer. `holder_may_be_replaced` lets exactly those two, and
        # is read before anything is staged.
        if (
            review_task.status in WITH_REVIEWER_LOOP_TASK_STATUSES
            and review_task.assignee
            and review_task.assignee != agent
            and not await holder_may_be_replaced(
                session, review_task, agent=agent, queue_entry_ids=queue_entry_ids
            )
        ):
            raise TriggerAgentError(
                status.HTTP_409_CONFLICT,
                await holder_refusal(session, review_task),
                request_level=True,
            )
        try:
            review_origin, review_job_id = await _review_cause_from_entries(
                session, queue_entry_ids, review_task.id
            )
            await enter_selected_task(
                session,
                review_task,
                agent=agent,
                is_review=True,
                origin=review_origin,
                job_id=review_job_id,
                # The Hub's own review is staged as the reviewer's run, whose id is already
                # minted above; the operator's and a job's stay the operator's authority.
                actor=(run_actor(run_id, agent) if review_origin == ORIGIN_RUNTIME else operator()),
            )
        except TransitionRefusedError as exc:
            # The guard's own sentence, not a restatement of it: it already names the remedy for
            # whichever actor is asking (design D4), and the operator meets the same words here as
            # they would attempting the transition directly. This is the case where the named
            # reviewer is the task's own author -- `enter_selected_task` writes the assignee first,
            # so what `_guard_reviewer_is_not_the_author` compares against is the reviewer being
            # dispatched.
            raise TriggerAgentError(
                status.HTTP_403_FORBIDDEN, str(exc), request_level=True
            ) from exc

        try:
            review_context = await review_turn.prepare_review_turn(
                session,
                project_id=project_id,
                reviewer=agent,
                task_id=review_task_id,
                repo_root=repo_root,
                # FR-8: while the parallel switch is on, two reviews by one agent may run at once,
                # so each run checks the work out in its own detached worktree.
                run_id=(
                    run_id
                    if project_row is not None and project_row.profiles_run_in_parallel
                    else None
                ),
            )
        except review_turn.ReviewTurnRefused as exc:
            # Task 3.4. The reason comes from the resolver unchanged, so the operator reads why
            # there is nothing to review rather than that something failed.
            raise TriggerAgentError(status.HTTP_409_CONFLICT, str(exc), request_level=True) from exc
        # Provisioned now; from here until a run takes it over, a refusal releases it (F326).
        review_claim.repo_root = repo_root
        review_claim.reviewer = agent
        review_claim.workspace = review_context.workspace

    if work_dir and worktrees.is_writing_agent(config) and project_is_repo:
        raise TriggerAgentError(
            status.HTTP_400_BAD_REQUEST,
            writing_agent_work_dir_sentence(agent),
            request_level=True,
        )
    # F695: sentences provisioning returns about the checkout it handed over (a prerequisite merge
    # left for the author), rendered with the turn's notices below. Only the resolver's arm sets it.
    workspace_notes: Tuple[str, ...] = ()
    if work_dir:
        # Task 3.3: work_dir is resolved as a project-relative path, never an absolute
        # or escaping one — resolve_relative rejects traversal, absolute paths, control
        # characters, and symlink escapes in one place.
        try:
            resolved_work_dir = workspace_root.resolve_relative(work_dir)
        except project_workspace.ProjectPathError as exc:
            raise TriggerAgentError(
                status.HTTP_400_BAD_REQUEST,
                f"Invalid work_dir: {exc}",
                request_level=True,
            ) from exc
        if work_dir_in_hub_directory(workspace_root.root, resolved_work_dir):
            raise TriggerAgentError(
                status.HTTP_400_BAD_REQUEST, WORK_DIR_IN_HUB_DIRECTORY, request_level=True
            )
        effective_work_dir = str(resolved_work_dir)
        isolated_workspace: Optional[Path] = None
        # Not isolated, so the renderer never reads it; named on every branch so mypy sees one
        # type and a future branch cannot inherit a stale value from the one above it.
        workspace_branch: Optional[str] = None
    elif review_context is not None:
        # Task 3.1: the review checkout replaces `resolve_agent_workspace` outright. The agent's own
        # working worktree is not part of this turn, which is what makes the wrong directory
        # *outside the boundary* rather than merely the wrong choice.
        effective_work_dir = str(review_context.workspace)
        isolated_workspace = review_context.workspace
        # A review checkout is detached (`ensure_review_checkout`), so it is on no branch at all.
        # The renderer's review block says so in its own words and never reaches the branch
        # sentence, which is why this is `None` rather than the reviewer's own branch.
        workspace_branch = None
    else:
        # Which workspace this turn is about, not whose turn it is (design D3). A turn bound to a
        # task executes in that task's own checkout, so approving one task cannot merge another
        # task's commits along with it (F58); a turn bound to nothing gets the agent's own
        # workspace, exactly as before. `binding` was resolved above precisely so this line could
        # ask (D2), and the three values below are resolved in the Hub layer because `worktrees`
        # does not read the database.
        turn_workspace = await task_workspace.resolve_turn_workspace_inputs(
            session,
            project_id=project_id,
            repo_root=repo_root,
            task=binding.task,
        )
        # A task's checkout admits one writing turn at a time (design D8). This is the invariant
        # that used to follow for free from one-checkout-per-agent: the per-agent refusal at the
        # top of this function is per *agent*, `resolve_bound_task` never consults `Task.assignee`,
        # and `bind_run_to_task` fills `assignee` only when it is empty — so before this line an
        # operator starting task T on `builder-2` while `builder-1` was already running on it
        # handed two live processes the same working directory on the same branch.
        #
        # **Scoped by `takes_task_workspace`, not by a restatement of it.** D8 names three
        # exemptions — a review turn, a read-only agent, a grandfathered task — and each is a case
        # where refusing would forbid something that is safe today. All three are already answered
        # by *which workspace this turn gets*: a review turn never reaches this branch at all
        # (`review_context` pre-empts it above), and read-only, non-repository and grandfathered
        # turns share a checkout that two agents have always shared. Asking the resolver's own
        # predicate is what keeps the refusal and the isolation from drifting apart.
        #
        # Below `resolve_turn_workspace_inputs` because that call is the grandfathering read and
        # reads only; above `resolve_turn_workspace` because that call is the first thing that
        # *provisions*. Nothing is on disk when this refuses.
        # Asked once, off the loop: the refusal, the catch-up, the error's scope and the branch
        # sentence below all ask this same predicate about the same inputs.
        takes_task = await blocking.run(
            worktrees.takes_task_workspace, repo_root, config, turn_workspace.task_id
        )
        if takes_task:
            # F668: taken before the read and held until this call ends, so a second agent's
            # read waits for the first turn's committed `Run` row instead of racing it.
            # The same exclusion the Hub's merge of landed work takes (`task_checkout_lock`).
            lock = task_checkout_lock(project_id, turn_workspace.task_id)
            await review_claim.locks.enter_async_context(lock)
            holder = (await tasks_held_by_a_running_turn(session, project_id)).get(
                turn_workspace.task_id
            )
            # Step 2, whatever the switch (FR-7): by this agent too. While the switch is off a
            # turn of this agent's was already refused above, so only the switch on reaches it.
            if holder is not None:
                raise TriggerAgentError(
                    status.HTTP_409_CONFLICT,
                    checkout_held_sentence(holder, turn_workspace.task_id),
                    # It clears when that turn ends, so the queue entry waits rather than counting
                    # a delivery attempt towards abandonment (design D8, and `turn_scheduler`).
                    transient=True,
                )

        # F607: an untasked turn in the agent's own worktree reads it as the project's code, so it
        # is brought up to the same base a task branch is cut from. A task checkout has its own
        # base and catch-up; this is asked only for the agent arm.
        catch_up_to = (
            await task_workspace.integration_base(session, project_id, repo_root)
            if not takes_task and worktrees.is_writing_agent(config) and project_is_repo
            else None
        )
        # FR-13: a chat the operator opened while the parallel switch was on works in its own
        # worktree on `thread/<agent>/<thread>`; every other untasked turn keeps the agent's own.
        thread = None if takes_task else thread_of(conversation)
        # Step 3, whatever the switch (FR-8): a writing turn outside a task's checkout works in a
        # directory of the agent's -- its shared worktree, a thread's own, or the project directory
        # where there is no repository -- and waits while another run of the agent stands there.
        # Before provisioning, which catches that worktree up with the main branch. A thread is
        # asked too: a checkpoint's successor conversation carries on in its predecessor's tree.
        if not takes_task:
            shared = untasked_workspace(
                repo_root, agent, config, thread=thread, project_is_repo=project_is_repo
            )
            if shared is not None and any(
                same_directory(directory, shared) for directory in agent_running_dirs
            ):
                raise TriggerAgentError(
                    status.HTTP_409_CONFLICT,
                    shared_workspace_in_use_sentence(agent, shared),
                    transient=True,
                )
        # A task worktree about to be created asks GitHub, in the background, about the
        # project's open PRs (`a-build-lands-as-one-pull-request`, FR-9): the turn never waits.
        creating = takes_task and not await blocking.run(
            lambda: worktrees.task_worktree_path(repo_root, turn_workspace.task_id).exists()
        )
        # F1197 (AW-152): a stale `index.lock` in the checkout this turn gets is the Hub's to clear
        # only while no run of this agent or bound to this task is live -- agents run their own git
        # there. The per-agent refusal above already holds for the agent; this asks the task too.
        clear_stale_lock = not await run_liveness.has_running_turn(
            session,
            project_id,
            agent=agent,
            task_id=turn_workspace.task_id if takes_task else None,
        )
        base_note: Optional[Dict[str, Any]] = None
        if creating:
            # A task's checkout starts from the shared main: one sync runs first, so the
            # operator's commits are on the remote and the remote's on the local main
            # (`local-and-github-main-stay-in-sync`, FR-6, FR-8). A no-op, with no network call,
            # where the project does not sync (FR-12). Where the sync could not make the two one
            # commit, the checkout starts from the remote's main as fetched instead, and the
            # task says so (FR-10).
            from ... import main_sync

            synced = await main_sync.before_start(project_id)
            turn_workspace, base_note = task_workspace.start_from_shared_main(
                turn_workspace, synced
            )
        try:
            async with (
                workspace_preparation.preparing(
                    project_id,
                    agent=agent,
                    task_id=turn_workspace.task_id if takes_task else None,
                    conversation_id=conversation.id,
                ),
                traces.work(
                    "worktree_create",
                    project_id,
                    **{"aw.agent": agent, "aw.task.id": turn_workspace.task_id},
                ),
            ):
                # Serialized with every other worktree creation, release and merge, as they
                # were while they ran on the loop (`blocking.run_serialized`, D5).
                resolved = await blocking.run_serialized(
                    worktrees.resolve_turn_workspace,
                    repo_root,
                    agent,
                    config,
                    task_id=turn_workspace.task_id,
                    base=turn_workspace.base,
                    prerequisites=turn_workspace.prerequisites,
                    approved=turn_workspace.approved,
                    names=turn_workspace.names,
                    catch_up_to=catch_up_to,
                    clear_stale_lock=clear_stale_lock,
                    thread=thread,
                )
        except subprocess.SubprocessError as exc:
            # A git that did not finish while preparing the checkout (`TimeoutExpired`). Not a
            # `GitCommandError`, so before this it escaped the trigger: the input stayed queued
            # with no reason and no count, nothing re-drained it, and a flow read the task as
            # being worked by a turn that never existed (2026-11-21).
            where = (
                f"the checkout for task {turn_workspace.task_id}"
                if takes_task
                else f"{agent}'s workspace"
            )
            raise TriggerAgentError(
                status.HTTP_409_CONFLICT,
                f"Git did not finish preparing {where} ({type(exc).__name__}); "
                "the Hub will try again shortly",
                retry_later=True,
            ) from exc
        except (worktrees.GitCommandError, worktrees.IsolationUnavailableError) as exc:
            if isinstance(exc, worktrees.CheckoutLockedError):
                _report_locked_checkout(
                    project_id,
                    agent=agent,
                    task_id=turn_workspace.task_id if takes_task else None,
                    lock=exc.lock,
                    detail=f"{agent}'s turn could not start: {exc}",
                )
            # Which workspace failed? `resolve_turn_workspace` prepares the **task's** checkout or
            # the **agent's** own, and both arms raise these two exception types carrying no scope.
            # So ask the predicate the resolver itself obeys — the same call the one-turn-per-task
            # refusal above already makes (design D1 of
            # `a-blocked-agent-workspace-holds-its-input`), never the exception's type and never a
            # path parsed out of its message. A classification derived from a message is one that
            # breaks the next time the message improves, and phase 4 of that change improves these.
            if takes_task:
                raise TriggerAgentError(
                    status.HTTP_409_CONFLICT,
                    f"Could not prepare the checkout for task {turn_workspace.task_id}: {exc}",
                ) from exc
            raise TriggerAgentError(
                status.HTTP_409_CONFLICT,
                (
                    f"Could not prepare this chat's own workspace for {agent}: {exc}"
                    if thread is not None and worktrees.is_writing_agent(config) and project_is_repo
                    else f"Could not prepare {agent}'s own workspace: {exc}"
                ),
                # Not `agent_wide`, and not `transient` — see the flag's own paragraph. It says
                # what failed; `turn_scheduler` decides whether anything was starving behind it.
                agent_workspace_unavailable=True,
            ) from exc
        workspace = resolved.path
        workspace_notes = resolved.notes
        if takes_task and binding.task is not None:
            own = worktrees.task_worktree_path(repo_root, turn_workspace.task_id)
            if not same_directory(str(own), workspace):
                # The task's own folder was left behind and this turn runs in a fresh checkout
                # beside it (FR-11). The task says where the old one is (D6), written so that a
                # turn rolled back after this point cannot lose it: in a session of its own, and
                # derived again by a later turn while the task's notes do not yet carry it.
                note = resolved.replaced_note
                if note is None and replaced_checkout_marker(own) not in str(
                    binding.task.notes or ""
                ):
                    note = await blocking.run(
                        worktrees.replacement_note, repo_root, turn_workspace.task_id, workspace
                    )
                if note is not None:
                    _note_replaced_checkout(project_id, turn_workspace.task_id, own, note)
                # A conversation that ran in the old folder is not resumed here; the turn starts
                # from the task's brief (D2). Asked of where the session last ran, so a rollback
                # of the turn that made the replacement does not carry the old session over.
                if resume_session_id is not None and not await _session_last_ran_in(
                    session, conversation.id, resume_session_id, workspace
                ):
                    resume_session_id = None
                    session_mode = "new"
        if creating:
            from ... import pull_requests

            pull_requests.notice(project_id, "a task worktree was created")
        if base_note is not None:
            workspace_notes = (
                *workspace_notes,
                task_workspace.base_from_remote_sentence(base_note),
            )
            _note_base_from_remote(project_id, base_note)
        effective_work_dir = str(workspace)
        isolated_workspace = workspace if workspace != repo_root else None
        # Task 6.5. Same argument as `effective_work_dir` above: computed here, from the same
        # inputs `resolve_turn_workspace` was just given, so the sentence the agent reads cannot
        # disagree with the branch its process is standing on.
        workspace_branch = await blocking.run(
            worktrees.turn_branch_name,
            repo_root,
            agent,
            config,
            task_id=turn_workspace.task_id,
            thread=thread,
        )

    # F737: the workspace's runner configuration is compared with what it held at its last
    # launch, once the directory this turn starts in is final and before anything of the turn is
    # written there. A change holds the turn -- transient, so its input stays queued and is not
    # counted -- and the operator's question is opened after the scheduler's rollback.
    # The project's OpenCode setting decides whether a change to the repository's OpenCode files
    # holds the turn (`opencode-is-a-fourth-runner` D7); they are fingerprinted either way.
    guard_project = await session.get(Project, project_id)
    hold = await runner_config_guard.hold_if_changed(
        session,
        project_id=project_id,
        agent=agent,
        conversation_id=conversation.id,
        workspace_dir=effective_work_dir,
        project_root=str(repo_root),
        queue_entry_ids=queue_entry_ids,
        opencode_repo_config=(
            guard_project.opencode_repo_config if guard_project is not None else "ignored"
        ),
    )
    if hold is not None:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            hold.detail,
            transient=True,
            after_rollback=hold.open_question,
        )

    # Resolved here rather than beside the notice it used to sit with, because the canonical
    # context is materialized just below and has to describe the operations in the idiom of the
    # path this run will actually take. Its arguments were both bound long before this point and
    # neither is reassigned in between, so the call moved up without changing what it returns; the
    # single value is reused for the turn-start notice further down. Notice and description now
    # cannot disagree about the same turn.
    #
    # **Two values, and the difference between them is §4 of
    # `2026-09-07-an-agent-without-mcp-is-not-told-it-has-nothing`.** `axes` (design D4) is what
    # the run is *given*: `axes.tool_surface` decides `mcp_command` below, and through that the
    # run's permission posture (`runner_commands.build_command` emits `--permission-prompt-tool`
    # only where a server is injected); `axes.plane` is the value `described_path` and the context
    # renderer's `access_path` keyword both take. `described_path` is what the run is *told*, and
    # it never asserts a tool surface the Hub has no grounds to believe this harness will honour.
    # They are separate because the requirement forbids a truer description from silently widening
    # permission: the operator's `hub_client` moves both, an inference moves only the second.
    # `hub_client`, `runner_flags` and `axes` are resolved above, with the inherited posture that
    # needs them (F933).
    # A transport whose harness starts its MCP servers before the first prompt (Copilot) tests
    # this run itself and is told after that test (`a-run-reaches-the-hub-without-mcp` D9); the
    # pre-spawn description below is then only the fallback it replaces.
    tests_first = adapter.transport(
        runner_flags, runner_row.transport
    ).tests_mcp_before_first_prompt
    described_path = described_access_path(
        axes.plane,
        override=hub_client,
        latest=await _latest_mcp_test_or_none(session, project_id, agent),
    )

    # Build context from current Hub-owned state for every turn. Runners consume a file,
    # so materialize the canonical response inside the effective workspace immediately
    # before command construction; an edited charter is therefore visible on the next run.
    from .agents import _get_session_data, _render_hub_agent_context

    # `binding` was resolved above, before any workspace was provisioned (D2).
    task_document = await spec_document_for_task(session, binding.task)

    session_data = await _get_session_data(project_id, session)
    # Keyword form, so each argument keeps its comment; rendered once per surface (D9).
    render_kwargs: Dict[str, Any] = dict(  # noqa: C408
        agent=agent,
        project_id=project_id,
        db=session,
        session_data=session_data,
        agent_row=agent_row,
        # How this run reaches the capability plane, so the tool section describes the operations
        # the way this run can actually perform them (injected calls, or HTTP requests).
        access_path=described_path,
        # This run's own question wait, which the call-command form states (D7).
        question_timeout=effective_question_wait(agent_row),
        # The directory the run will actually execute in. Passed rather than recomputed so the
        # text an agent reads cannot disagree with the process's own cwd — agents were resolving
        # paths against the project root while running in a worktree, and every such read and
        # write was refused.
        work_dir=effective_work_dir,
        isolated=isolated_workspace is not None,
        workspace_branch=workspace_branch,
        # A writing agent working in the project directory is doing so because there is no
        # repository to cut a worktree from — the only remaining path through
        # `resolve_agent_workspace`. Told apart from a read-only agent sharing by choice,
        # because an agent that does not know there is no repository proposes branches,
        # offers to commit, and reads a failed `git status` as a broken environment.
        isolation_unavailable=worktrees.is_writing_agent(config) and not project_is_repo,
        # Which harness this is, so the tool list names each tool by its actual callable name
        # where that name is known (`agents.py`'s `is_claude_family`) rather than leaving the
        # reader to apply a prefix that collides with a same-named host tool (F139).
        runner=runner,
        # Which specification document the operator has open, when the message came from the
        # specification workspace. Deliberately here and not prepended to `message`: the message
        # is the durable record of what the operator said, and re-reading the conversation later
        # must not show them saying something they did not.
        spec_document=spec_document,
        # The document the bound task implements, which is a different claim from the one above:
        # that one is where the operator happens to be looking, this one is what the work is
        # against. Rendered as its own block for exactly that reason.
        task_spec_document=task_document,
        task_id=binding.task.id if binding.task is not None else None,
        task_readable_id=binding.task.readable_id if binding.task is not None else None,
        # The other half of design D4: the boundary above enforces *where*, this states *what*.
        # A reviewer that is not told it is reviewing will helpfully fix the bug itself and report
        # the work as verified.
        review=review_context,
        # reach-1019: what the agent is told about reaching outside the workspace must be what
        # the judge will decide, or it refuses itself work it was granted (drive 2026-10-19).
        reach=describe_reach(
            (control_overrides or {}).get(PERMISSION_MODE_CONTROL)
            or (FULL_ACCESS_PERMISSION_MODE if config.get("yolo") else None),
            # Codex keeps its own sandbox; grants are not applied to it (design D4).
            granted if adapter.applies_reach_grants else None,
            spec_turn=bool(spec_document),
        ),
    )
    rendered_context = await _render_hub_agent_context(**render_kwargs)
    # D9: a run that tests itself is told after its test, so both surfaces' renderings are made
    # now, while the session is at hand; its transport picks one with `render_surface`.
    surfaces: Optional[Dict[str, Dict[str, str]]] = None
    if tests_first:
        surfaces = {}
        for surface in ("mcp", "shim"):
            rendered = (
                rendered_context
                if surface == described_path
                else await _render_hub_agent_context(**{**render_kwargs, "access_path": surface})
            )
            surfaces[surface] = {
                "notice": access_path_notice(
                    surface,
                    tool_prefix=(adapter.mcp_tool_prefix or "") if surface == "mcp" else "",
                    shell_may_lack_network=adapter.shell_may_lack_network,
                ),
                "tool_surface": rendered.get("tool_surface") or "",
                "context": rendered["context"],
            }
    # FR-8: named by the run only where several runs of this agent may stand in one directory at
    # once -- the project directory, while the parallel switch is on. Off, it is what it was.
    shares_directory = (
        isolated_workspace is None
        and project_row is not None
        and project_row.profiles_run_in_parallel
    )
    context_file = run_context_file(effective_work_dir, agent, run_id, shared=shares_directory)

    def _write_context() -> None:
        context_file.parent.mkdir(parents=True, exist_ok=True)
        context_file.write_text(rendered_context["context"], encoding="utf-8")

    # This file, the calls directory and the tool server below are written off the loop like a turn
    # start's git: under load one `mkdir` here held every request for 130 to 410 ms.
    try:
        await blocking.run(_write_context)
    except OSError as exc:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            f"Could not materialize canonical context for {agent}: {exc}",
        ) from exc
    # Where the call command's arguments files go (`a-run-reaches-the-hub-without-mcp`, D14),
    # made beside the context, and refused the same way when it cannot be. Emptied only where
    # this turn alone stands (F663): a shared directory may hold another agent's file in flight.
    try:
        await blocking.run(
            prepare_calls_dir,
            effective_work_dir,
            empty=isolated_workspace is not None,
            run_id=run_id if shares_directory else None,
        )
    except (OSError, ValueError) as exc:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            f"Could not materialize canonical context for {agent}: {exc}",
        ) from exc

    # Task 4.5: tell the agent, at turn start, which access path is in use — never offer
    # one that isn't actually available in this environment. `described_path` was resolved above
    # the context materialization, which needs the same value. The prefix is grounded the same way
    # the tool list's is: known only for a Claude-family run described as having the injected surface
    # (F139).
    notice_prefix = (adapter.mcp_tool_prefix or "") if described_path == "mcp" else ""
    notices = (
        []
        if tests_first
        else [
            access_path_notice(
                described_path,
                tool_prefix=notice_prefix,
                shell_may_lack_network=adapter.shell_may_lack_network,
            )
        ]
    )
    # F52: told once, up front, rather than discovered turn after turn by an agent that treats a
    # refused git command as work lost. `review_context is None` matches the condition `worktree`
    # is computed under below (a review checkout is read-only and never snapshotted); an agent with
    # no worktree at all (`isolated_workspace is None`) has nothing this notice would help with.
    if isolated_workspace is not None and review_context is None:
        notices.append(auto_snapshot_notice())
    # FR-8: where runs of this agent share the directory, this run's arguments files go in a
    # folder of its own, so no two running runs share one calls directory.
    if shares_directory and (tests_first or described_path == "shim"):
        notices.append(run_calls_dir_notice(run_id))
    notices.extend(workspace_notes)
    # F567: a shared dependency directory that could not be linked into this checkout is told to
    # the agent here and recorded on the run below (`setup_events`), with the reason and the
    # remedy, rather than found by the agent as a build that fails for no reason it can see.
    setup_events: List[Any] = []
    # The crossing is said to the operator (a diagnostic recorded before anything the runner emits,
    # on all three transports) and to the agent (the head of its prompt) in the same words: the
    # conversation it is shown continuing is one it has no memory of (`the-crossing-is-said`).
    # The withheld model is said on a turn that starts a session only, so once per session.
    if crossed_from is not None:
        crossing_sentence = session_not_carried_sentence(agent, crossed_from, session_cli)
        notices.insert(0, crossing_sentence)
        setup_events.append(
            diagnostic_event(
                stream="runner",
                severity="info",
                summary=crossing_sentence,
                code="runner.session_not_carried",
                facts={"agent": agent, "from_cli": crossed_from, "to_cli": session_cli},
            )
        )
    if withheld_model is not None and resume_session_id is None:
        setup_events.append(
            diagnostic_event(
                stream="runner",
                severity="info",
                summary=model_withheld_sentence(agent, withheld_model, runner, model),
                code="runner.model_withheld",
                facts={
                    "agent": agent,
                    "stored_model": withheld_model,
                    "cli": runner,
                    "ran_model": model,
                },
            )
        )
    if isolated_workspace is not None:
        # Off the loop: it asks git which `package.json` files are tracked, like every other git
        # call of a turn start (`turn-starts-approvals-and-evidence-never-freeze-the-hub`).
        # Off the loop: it asks git which `package.json` files are tracked, like every other git
        # call of a turn start (`turn-starts-approvals-and-evidence-never-freeze-the-hub`).
        link_failures = await blocking.run(
            worktrees.shared_dependency_link_failures, repo_root, isolated_workspace
        )
        if link_failures:
            link_sentence = worktrees.dependency_link_failure_sentence(link_failures)
            notices.append(f"[AgentWeave] {link_sentence}")
            setup_events.append(
                diagnostic_event(
                    stream="workspace",
                    severity="warning",
                    summary=link_sentence,
                    code="workspace.dependency_link_failed",
                    facts={"failed": [{"name": f.name, "reason": f.reason} for f in link_failures]},
                )
            )
    # A specification turn says so beside the operator's message, not only in the system context.
    # Three live runs had the phase block, the precedence statement and the tool list all correctly
    # delivered, and reached for a different workflow anyway: what an agent weighs against the
    # request is what arrives with the request. Prepended rather than merged into `message`, which
    # stays the durable record of what the operator actually said — the same division
    # `access_path_notice` has always used.
    spec_phase, spec_is_unwritten, spec_kind = await _spec_phase_for(
        session, project_id, spec_document
    )
    spec_notice = spec_turn_notice(
        spec_phase,
        path=spec_document,
        is_unwritten=spec_is_unwritten,
        kind=spec_kind,
        # F1161: a run told the call command keeps its arguments-file write, and is told so.
        access_path=described_path,
    )
    if spec_notice and surfaces is not None:
        # A run that tests itself is told its surface after the test (D9), so the sentence worded
        # for that surface rides with the access notice it agrees with (F1191).
        for surface, entry in surfaces.items():
            told_spec = spec_turn_notice(
                spec_phase,
                path=spec_document,
                is_unwritten=spec_is_unwritten,
                kind=spec_kind,
                access_path=surface,
            )
            if told_spec:
                entry["notice"] = f"{entry['notice']}\n\n{told_spec}"
    elif spec_notice:
        notices.append(spec_notice)
    prompt = "\n\n".join([*notices, message])
    # The pinned tool server and its `aw-tool` launchers, for **every** run
    # (`a-run-reaches-the-hub-without-mcp`, D5): the call command is the same file in call mode,
    # and a run given no tool server needs it most. One that cannot be made refuses the run rather
    # than telling it a command that does not exist.
    try:
        server_path = await blocking.run(tool_server.pinned_server_path)
        launcher_dir = await blocking.run(tool_server.PIN.launcher_dir)
    except (OSError, ValueError) as exc:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            f"Could not materialize the tool server for {agent}: {exc}",
        ) from exc
    mcp_command = [sys.executable, str(server_path)] if axes.tool_surface == "mcp" else None

    # `run_transport` is the adapter's answer for these raw flags (Codex: app-server unless the
    # runner opts out with `--no-app-server`). It reads them before the strip below, to decide
    # whether the trigger builds argv at all (design D6: a stream transport gets one
    # through `build_command`; an RPC transport builds its own, inside `run_turn`). The strip
    # itself is the union of every adapter's `transport_sentinels` (design D5) — neither sentinel
    # is a real CLI argument, and either would otherwise leak into `build_command`'s argv
    # unchanged.
    run_transport = adapter.transport(runner_flags, runner_row.transport)
    runner_flags = [f for f in runner_flags if f not in _TRANSPORT_SENTINELS]

    copilot_turn: Optional[_CopilotTurn] = None
    if runner == "opencode":
        # As Copilot's below: OpenCode's RPC transport builds its own spawn, and its Hub-owned
        # home is made current here, before the `Run` row exists (`opencode-is-a-fourth-runner`).
        copilot_turn = await _prepare_opencode_turn(
            project_id=project_id,
            agent=agent,
            config=config,
            control_overrides=control_overrides,
            rendered_context=rendered_context,
            described_path=described_path,
            runner_flags=runner_flags,
            restrict_spec_writes=bool(spec_document),
            repo_config=(
                guard_project.opencode_repo_config if guard_project is not None else "ignored"
            ),
        )
        cmd: List[str] = []
    elif runner == "copilot":
        # An RPC transport builds its own argv inside its `run_turn` (`a-copilot-agent-runs-over-
        # acp` D1/D3): nothing here renders Copilot argv, so `build_command` is not asked -- it
        # would answer 501. What the turn needs instead is prepared, and every refusal is raised,
        # before the `Run` row exists.
        copilot_turn = await _prepare_copilot_turn(
            project_id=project_id,
            agent=agent,
            config=config,
            model=model,
            control_overrides=control_overrides,
            rendered_context=rendered_context,
            described_path=described_path,
            mcp_command=mcp_command,
            runner_flags=runner_flags,
            restrict_spec_writes=bool(spec_document),
        )
        copilot_turn.surfaces = surfaces
        cmd = []
    elif run_transport is not None and run_transport.kind == "stream":
        try:
            cmd = build_command(
                runner=runner,
                cli=probe["cli"],
                prompt=prompt,
                model=model,
                context_file=context_file,
                session_id=resume_session_id,
                yolo=yolo,
                mcp_command=mcp_command,
                extra_flags=runner_flags,
                # F4 (`openspec/changes/2026-08-17-authoring-rigor-and-scope`, design D6): a turn
                # triggered with a specification document open loses file-write tools,
                # mechanically, regardless of phase, rigor or permission posture -- a role
                # boundary, not a rigor gate.
                restrict_spec_writes=bool(spec_document),
                # D16: a spec turn told the call command keeps the write its arguments file needs.
                described_access_path=described_path,
                control_overrides=control_overrides,
            )
            cmd = await blocking.run(spill_long_prompt, cmd, prompt, context_file)
        except UnsupportedRunnerError as exc:
            raise TriggerAgentError(
                status.HTTP_501_NOT_IMPLEMENTED, str(exc), request_level=True
            ) from exc
    else:
        # An RPC transport (Codex app-server today) builds its own spawn argv inside
        # `run_turn`, from `RpcTurnRequest` — nobody downstream reads an unused `cmd` (design D6).
        cmd = []

    run_token = mint_run_token()

    # Task 4.1: identity is established here, once, by the Hub — never asserted by the
    # agent itself. Every tool call this run makes reads AW_AGENT_IDENTITY from its own
    # process environment; no tool accepts a caller-supplied identity. `env=None` meant
    # "inherit the Hub's own environment unchanged" (resolve_agent_env's contract) — that
    # base must be preserved, not replaced, when adding these two keys.
    env = dict(env) if env is not None else dict(os.environ)
    env["AW_AGENT_IDENTITY"] = agent
    env["AW_RUN_ID"] = run_id
    env["AW_RUN_TOKEN"] = run_token
    # The boundary the "Workspace only" posture enforces. Deliberately the same
    # `effective_work_dir` passed to the context renderer above as "Your workspace": the boundary
    # the agent is *told* about and the one that is *enforced* must come from one value, or an
    # agent can be refused at a line it was never shown.
    env["AW_WORKSPACE_DIR"] = effective_work_dir
    # What the operator granted beyond it (reach-1019, D3), read by the same judge. Always written
    # or removed: a value inherited from the Hub's own environment must never stand in for it.
    if granted:
        env[REACH_GRANTS_ENV] = granted
    else:
        env.pop(REACH_GRANTS_ENV, None)
    # The runner's own defaults (F677: Claude's background tasks off; FR-9: Haiku's tool search
    # off). An agent's `env_vars` win.
    for name, value in adapter.run_env(model).items():
        env.setdefault(name, value)
    # The call command, first on the run's `PATH` whatever its surface (D5).
    prepend_run_path(env, launcher_dir)
    # Which approver posture this run is under. The approval tool serves both, and only this
    # tells it whether to decide against the workspace itself or put the call to the operator.
    if (control_overrides or {}).get("permission_mode") in OPERATOR_PERMISSION_MODES:
        env["AW_PERMISSION_POSTURE"] = OPERATOR_POSTURE
    # How long this agent waits on the operator. Set only when configured — an absent variable is
    # what tells the tool to use its own default, so writing one unconditionally would turn every
    # agent into a configured one and freeze today's numbers.
    if agent_row.permission_timeout_seconds is not None:
        env["AW_DECISION_TIMEOUT"] = str(agent_row.permission_timeout_seconds)
    if agent_row.question_timeout_seconds is not None:
        env["AW_QUESTION_TIMEOUT"] = str(agent_row.question_timeout_seconds)
    # The spec-admin switch, so the run's tool server lists `tidy_spec_document` only when it is on
    # (`mcp_server.SWITCHED_TOOLS`). Always written or removed, like the grants above: the Hub's own
    # environment must never stand in for it. The Hub refuses the call whatever the list says.
    if agent_row.can_admin_specs:
        env["AW_CAN_ADMIN_SPECS"] = "1"
    else:
        env.pop("AW_CAN_ADMIN_SPECS", None)
    if turn_depth is not None:
        env["AW_TURN_DEPTH"] = str(turn_depth)
    explicit_hub_url = os.environ.get("HUB_URL")
    if explicit_hub_url:
        env["HUB_URL"] = explicit_hub_url
    else:
        observed = bound_address.get()
        if observed is None:
            raise TriggerAgentError(
                status.HTTP_409_CONFLICT,
                "Cannot determine the Hub's own address for this run: no HUB_URL is set "
                "in the Hub's environment and no bound address has been observed from an "
                "incoming connection yet. Set HUB_URL explicitly, or retry once the Hub "
                "has served at least one request.",
                # The refusal's own last sentence is the classification: it clears the moment a
                # request arrives. Left terminal, `schedule_agent` counted a delivery attempt for
                # every agent the startup re-drain touched — and that re-drain runs in `lifespan`,
                # before any request has been served, so it could not have succeeded. Three
                # restarts with a run in flight and the operator's message was withdrawn with
                # "the Hub stopped retrying", for a condition that had already stopped.
                transient=True,
            )
        # The agent is always spawned as a local subprocess of the Hub (native mode);
        # only the observed *port* corrects the defect (settings.aw_port can silently
        # diverge from where uvicorn actually bound). The host is always loopback.
        _, observed_port = observed
        env["HUB_URL"] = f"http://127.0.0.1:{observed_port}"
    # A parent service environment may contain operator credentials. Never pass them
    # through to a spawned run: AW_RUN_TOKEN is the run's complete authority.
    env.pop("HUB_API_KEY", None)
    env.pop("HUB_PROJECT_ID", None)
    # The same principle covers the Hub's own service configuration, which is not run
    # authority either. DATABASE_URL is the sharpest case: `_hub_native_start` exports it
    # into the Hub's environment (cli.py), so without this every spawned agent inherits a
    # writable handle to the operator's live database — and `pytest hub/tests/`, the command
    # this repository's own instructions tell an agent to run, has fixtures that drop every
    # table in whatever DATABASE_URL names. AW_BOOTSTRAP_API_KEY is the instance operator
    # credential and AW_TICKET_SECRET signs SSE tickets; an agent holding either can act as
    # the operator rather than as its run.
    env.pop("DATABASE_URL", None)
    env.pop("AW_BOOTSTRAP_API_KEY", None)
    env.pop("AW_TICKET_SECRET", None)
    if copilot_turn is not None and copilot_turn.finish_env is not None:
        # OpenCode's: the run's environment pointed at the agent's Hub-owned home, last, so no
        # `env_vars` entry can move it out (FR-4); the MCP child inherits it with the rest.
        env = copilot_turn.finish_env(env)
    elif copilot_turn is not None:
        # Set last, after `env_vars` were merged, so no entry can move the run out of its
        # Hub-owned home (D4); the MCP child inherits it with the rest (D3).
        env["COPILOT_HOME"] = str(copilot_turn.home)

    run = Run(
        id=run_id,
        project_id=project_id,
        agent=agent,
        session_id=resume_session_id,
        conversation_id=conversation.id,
        status="running",
        turn_depth=turn_depth,
        initiator=initiator,
        capability_token_hash=hash_run_token(run_token),
        instance_id=instance_identity.get(),
        divergence_source_run_id=divergence_source_run_id,
        # Design D7. The same value the process is given as its cwd, so the record and the
        # process cannot disagree — the argument `workspace_branch` above is made for, applied to
        # the directory rather than the branch. Written here rather than at either runner's
        # finalisation because the Claude/Codex split happens later and *inside* `_execute_run`,
        # so there is one write and no way for the two spawn paths to differ.
        workspace_dir=effective_work_dir,
        # What this run was told it reaches the Hub with (`a-run-reaches-the-hub-without-mcp` D1),
        # the same value its notice and tool section were rendered from above.
        plane_surface=None if tests_first else described_path,
        # What it launched with (FR-12): the same runner, model and effort the command was built
        # from, so the record and the process cannot disagree.
        runner_id=runner_row.id,
        model=model,
        effort=(control_overrides or {}).get("effort"),
    )

    # The binding, and the automatic move it causes, are staged here — before delivery, which is
    # what commits — so a bound run whose task never moved cannot exist as a partial write.
    #
    # *Which* task it is was resolved further up, before the context was rendered, because the
    # context has to be able to name the specification the work implements. That resolution reads
    # only, and nothing below feeds back into it.
    bound_task, task_was_named, delegated_source_run_id = binding
    if delegated_source_run_id is not None:
        # Carried from the queue entry rather than passed in: the Hub queued this response in an
        # earlier call, and the retry bound cannot see its own source unless the entry brings it.
        run.divergence_source_run_id = delegated_source_run_id
        # The divergence record could not name its response when it was written — the answer was
        # queued, and only becomes a run here, whenever the agent was next free.
        await record_response_run(session, delegated_source_run_id, run.id)

    if task_was_named and bound_task is not None:
        # This turn named a task, so the thread follows it. The more specific statement wins, and
        # the operator does not have to release an old binding before starting something else here.
        rebind_conversation(conversation, bound_task)

    if bound_task is not None:
        await bind_run_to_task(session, run, bound_task)

    # The run's trace root, carrying the prompt it was given, staged beside the run so the two
    # commit together and a refused delivery takes both back (trace-1019, D1).
    try:
        traces.start_run(
            session,
            run,
            prompt=prompt,
            runner=runner,
            model=model,
            task_id=bound_task.id if bound_task is not None else None,
            runner_name=runner_row.name,
            launch_source=entry.source,
            launch_role=entry.role,
            events=entry.events,
        )
    except Exception:  # noqa: BLE001 -- a defect in the bookkeeping never refuses the turn
        logger.warning("starting the trace of run %s failed", run_id, exc_info=True)

    if crossed_from is not None:
        # The old session is given up in the commit that creates the run (the next lines), not
        # before: a start that is refused changes nothing. It has to go, or the first-writer rule
        # (`_bind` below) would refuse the new CLI's session after the turn had already run.
        set_provider_session(conversation, None, None)

    if review_context is not None:
        # What the turn context showed a reviewer of work outside a flow, logged against this run
        # and committed with it (`each-task-s-briefing-carries-the-few-items-that-matter`, D8).
        from ... import context_pack

        reviewed = await session.get(Task, review_context.task_id)
        outside_flow = await context_pack.outside_flow_review(session, reviewed)
        if outside_flow is not None and reviewed is not None:
            await context_pack.record(
                session,
                project_id,
                None,
                reviewed.id,
                context_pack.REVIEW,
                outside_flow,
                run_id=run_id,
            )

    # What this run's vault index showed, staged beside the run so the two commit together
    # (`every-turn-carries-a-small-vault-index`, FR-9). From the rendering the run was given.
    from ... import vault_turn_index

    await vault_turn_index.record(
        session, project_id, run_id, rendered_context.get("vault_index_shows") or []
    )

    delivered = []
    if queue_entry_ids:
        try:
            delivered = await deliver_entries_with_run(
                session,
                project_id=project_id,
                agent=agent,
                entry_ids=queue_entry_ids,
                run=run,
            )
        except QueueChangedError as exc:
            # F338's review: a bare `RuntimeError` here escaped `turn_scheduler._attempt_turn`,
            # which catches only this type -- `POST /messages` answered 500 after committing the
            # message, and a re-drain stopped at the first agent that raised. Losing the claim to
            # a withdrawal means nothing is left to do *now*: transient, so the scheduler re-reads
            # what is still queued and counts nothing against it.
            raise TriggerAgentError(
                status.HTTP_409_CONFLICT,
                "This turn's input changed while it was being started (withdrawn or delivered "
                "elsewhere); nothing was delivered.",
                transient=True,
            ) from exc
    else:
        session.add(run)
        await session.commit()

    # A provider runner's key, resolved into this run's environment, is scrubbed by its exact value
    # from everything the run records (slice 5 D7, review finding 2). Registered just before the
    # task exists and forgotten when it ends, however it ends.
    run_secrets.register(
        run_id,
        [
            env.get("COPILOT_PROVIDER_API_KEY"),
            # An OpenCode runner's Hub-set providers' keys (`opencode-is-a-fourth-runner` D6).
            *(env.get(var) for var in (copilot_turn.secret_vars if copilot_turn else ())),
        ],
    )
    # F603: where the turn started, so its commits can be carried onto a task it claims mid-turn.
    # Only an author's isolated checkout: a review turn's is not its work.
    if isolated_workspace is not None and review_context is None:
        start_head = await blocking.run(worktrees.head_of, isolated_workspace)
        if start_head is not None:
            _turn_start_heads[run_id] = start_head
    # Register execution immediately after the atomic Run + delivery commit. Event rows are
    # observability; a transient failure while writing one must never strand a running Run
    # whose queue entries are already marked delivered but which has no process task.
    # The executor runs inside the run's trace, not the request that started it (trace-hub-wide
    # D5): an event it emits lands on the run's root.
    task = asyncio.create_task(
        traces.within_run(
            project_id,
            run_id,
            _execute_run(
                project_id=project_id,
                agent=agent,
                run_id=run_id,
                conversation_id=conversation.id,
                runner=runner,
                cmd=cmd,
                model=model,
                work_dir=effective_work_dir,
                known_session_id=resume_session_id,
                # The project root, already resolved above for the worktree work. `_execute_run` needs
                # it to tell one of this project's other checkouts from somewhere else entirely when a
                # tool call declares an absolute path (task 4.3).
                repo_root=str(repo_root),
                env=env,
                # A **review** turn passes None, deliberately. `_execute_run` snapshots this directory
                # when the turn ends, and a reviewer is not an author: there is nothing of its to
                # preserve, and committing on a detached HEAD moves the checkout off the very commit
                # the review was about. Observed live on 2026-08-24 — `critic` reviewed `90aa643` and
                # the checkout ended at `886124f`, an orphan commit of three `.pyc` files that running
                # the tests had touched.
                worktree=None if review_context is not None else isolated_workspace,
                copilot_turn=copilot_turn,
                setup_events=setup_events,
                adapter=adapter,
                transport=run_transport,
                # A run told the MCP form by declaration keeps being told it; D12's event says so.
                declared_mcp=hub_client == "mcp",
                told_access_path=described_path,
                # The stream transports carry it in `cmd`; an RPC transport reads no argv, so the
                # restriction has to arrive by its own parameter or it reaches nothing (F462).
                restrict_spec_writes=bool(spec_document),
                # F325: the canonical context, for a transport that reads no argv to find the
                # context file on (Codex app-server). The same text the file above holds.
                developer_instructions=rendered_context["context"],
                # D9: both surfaces, for an RPC transport that tests itself (Codex, F1191).
                surfaces=surfaces,
                cli=probe["cli"],
                prompt=prompt,
                yolo=yolo,
                mcp_command=mcp_command,
                permission_mode=(control_overrides or {}).get("permission_mode"),
                # Config-style controls (Codex's Effort) render to `-c KEY=VALUE` in `cmd`, and `cmd`
                # is unused on the app-server transport — so they reached nothing there until this was
                # passed separately (F99). Rendered from the same catalog declaration `build_command`
                # renders above; the app-server path merges it into `thread/start`'s `config`.
                config_overrides=(
                    render_control_config(
                        adapter.catalog_provider,
                        control_overrides,
                    )
                    if control_overrides
                    else {}
                ),
            ),
        )
    )
    _background_runs.add(task)
    task.add_done_callback(_background_runs.discard)
    task.add_done_callback(lambda _task: run_secrets.forget(run_id))
    task.add_done_callback(lambda _task: _turn_start_heads.pop(run_id, None))
    # The run owns the review checkout now; nothing after this is a refusal of it (F326).
    review_claim.handed_off = True

    try:
        await persist_event(
            session,
            project_id,
            "run_triggered",
            {
                "agent": agent,
                "run_id": run_id,
                "conversation_id": conversation.id,
                "session_mode": session_mode,
                "initiator": initiator,
            },
            agent=agent,
        )
        for entry in delivered:
            payload = {
                "entry_id": entry.id,
                "agent": agent,
                "run_id": run_id,
                "conversation_id": conversation.id,
                "hop_depth": entry.hop_depth,
            }
            await persist_event(session, project_id, "queue_entry_delivered", payload, agent=agent)
            await sse_manager.broadcast(project_id, "queue_entry_delivered", payload)
    except Exception:
        logger.exception(
            "Run %s started but its trigger/delivery events could not be persisted", run_id
        )

    return TriggerAgentResponse(
        success=True,
        message=f"{agent} started (run {run_id}).",
        agent=agent,
        run_id=run_id,
        status="running",
        conversation_id=conversation.id,
        provider_session_id=resume_session_id,
        session_id=resume_session_id,
    )


async def _delivered_run_id(entry_id: str) -> Optional[str]:
    """The run that took *entry_id*, or None when it is still queued or cannot be read."""
    from ...db.models import InboundQueueEntry

    try:
        async with async_session_factory() as own:
            entry = (
                await own.execute(select(InboundQueueEntry).where(InboundQueueEntry.id == entry_id))
            ).scalar_one_or_none()
            if entry is not None and entry.state == "delivered":
                return entry.delivered_in_run_id
    except Exception:
        logger.warning("Could not re-read queue entry %s after a failed start", entry_id)
    return None


@router.post("/trigger", response_model=TriggerAgentResponse)
async def trigger_agent(
    body: TriggerAgentRequest,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Append input to an AgentWeave conversation and schedule it when possible."""
    from sqlalchemy import select

    project_id, _ = project
    # Past here both are stored ids: they bind runs and find conversations.
    if body.task_id:
        body.task_id = await readable_ids.resolve(session, project_id, body.task_id)
    if body.review_task_id:
        body.review_task_id = await readable_ids.resolve(session, project_id, body.review_task_id)
    try:
        worktrees.validate_agent_name(body.agent)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if body.session_mode is not None and body.session_mode not in ("new", "resume"):
        raise HTTPException(status_code=400, detail="session_mode must be 'new' or 'resume'")
    if body.session_mode == "resume" and not body.session_id:
        raise HTTPException(
            status_code=400, detail="session_id is required when session_mode='resume'"
        )

    # Mirrors the same guards in `trigger_agent_directly` — see its comment for why this is the
    # one invariant that makes "nothing runs an archived agent" true rather than aspirational.
    # Asked here, before a conversation is opened or an entry queued: the dispatch's own refusal
    # came after both, so a typo left an open conversation the rail filed as "agent archived"
    # and a withdrawn entry (F645).
    await agent_profiles.require_not_folded(session, project_id, body.agent)
    lifecycle = (
        await session.execute(
            select(Agent.lifecycle).where(Agent.project_id == project_id, Agent.name == body.agent)
        )
    ).scalar_one_or_none()
    if lifecycle is None:
        raise HTTPException(status_code=409, detail=_not_an_agent_to_trigger(body.agent))
    if lifecycle == "archived":
        raise HTTPException(
            status_code=409,
            detail=_archived_to_trigger(body.agent),
        )

    try:
        workspace_root = await project_workspace.resolve_project_workspace(session, project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        project_workspace.raise_workspace_http_error(exc)

    config = await get_agent_config(project_id, body.agent, session)
    # Mirrors the same guard in `trigger_agent_directly`, including its repository condition:
    # there is no isolation to override in a project that is not a git repository.
    if (
        body.work_dir
        and worktrees.is_writing_agent(config)
        and worktrees.is_git_repo(workspace_root.root)
    ):
        raise HTTPException(
            status_code=400,
            detail=writing_agent_work_dir_sentence(body.agent),
        )
    if body.work_dir:
        try:
            resolved_work_dir = workspace_root.resolve_relative(body.work_dir)
        except project_workspace.ProjectPathError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid work_dir: {exc}") from exc
        if work_dir_in_hub_directory(workspace_root.root, resolved_work_dir):
            raise HTTPException(status_code=400, detail=WORK_DIR_IN_HUB_DIRECTORY)

    conversation: Optional[Conversation] = None
    if body.conversation_id is not None:
        conversation = await get_deliverable_conversation(
            session,
            project_id=project_id,
            agent=body.agent,
            conversation_id=body.conversation_id,
            by="trigger",
        )
        if conversation is None:
            raise HTTPException(
                status_code=409,
                detail=await conversation_unavailable_reason(
                    session,
                    project_id=project_id,
                    agent=body.agent,
                    conversation_id=body.conversation_id,
                ),
            )
    elif body.session_mode == "resume" and body.session_id:
        conversation = await conversation_for_provider_session(
            session,
            project_id=project_id,
            agent=body.agent,
            provider_session_id=body.session_id,
        )
        if conversation is None:
            conversation = new_conversation(
                project_id=project_id, agent=body.agent, origin="operator"
            )
            # Typed by the operator: which CLI made it is not known.
            set_provider_session(conversation, body.session_id, None)
            await give_own_worktree_if_parallel(session, conversation)
            session.add(conversation)
    else:
        if body.task_id:
            # Start work on a task resumes this agent's conversation for it (decision fix-D13): the
            # newest open one still bound to the task. Opening a new one each time made the agent
            # re-read the repository from scratch (wpc-obs-2, ~355k tokens). Only Start work sends
            # a task here; the composer's new conversation does not, and stays clean below.
            conversation = (
                (
                    await session.execute(
                        select(Conversation)
                        .where(
                            Conversation.project_id == project_id,
                            Conversation.agent == body.agent,
                            Conversation.task_id == body.task_id,
                            Conversation.lifecycle == "open",
                        )
                        .order_by(Conversation.updated_at.desc(), Conversation.sequence.desc())
                        .limit(1)
                    )
                )
                .scalars()
                .first()
            )
        if conversation is None:
            # This route queues its entry as `origin_type="operator"` below; the conversation it
            # opens is the same act.
            # No inheritance here, deliberately. `agent-conversation-workspace` requires that a
            # conversation the *operator* starts begins clean — they are looking at the composer
            # and can choose. What this change fixes is the conversation a peer or a job opens,
            # where nobody was asked.
            conversation = new_conversation(
                project_id=project_id, agent=body.agent, origin="operator"
            )
            # FR-13: a chat the operator opens while the parallel switch is on gets its own
            # worktree and branch, provisioned at its first writing turn.
            await give_own_worktree_if_parallel(session, conversation)
            session.add(conversation)

    if body.task_id:
        # Refused now, while the operator is looking at the response, rather than at spawn — a
        # request that names a task the project does not have is a mistake, not a reason to start
        # an unbound run whose boundary is then never checked.
        named_task = await resolve_task_for_project(session, body.task_id, project_id)
        # And one refusal more, for the same reason (F79). A task the operator has already approved
        # or rejected takes no new work: `resolve_bound_task` drops the binding when it meets one,
        # so without this the request would be answered `200` and the run would start silently
        # ignoring the task it was asked about — the same shape as F78, where following the
        # product's own instruction returned success and changed nothing.
        #
        # **Here rather than in `resolve_bound_task`.** This route does not run the turn; it queues
        # an entry, and the task reaches `resolve_bound_task` as a *delegation*, where dropping the
        # binding is the right disposition and refusing is not (see that function). The explicit
        # branch there is reached only by a caller passing `task_id` to `trigger_agent_directly`,
        # and its one caller never does — a guard placed there would be tested, correct, and unable
        # to fire.
        decided = decided_task_refusal(named_task)
        if decided is not None:
            raise HTTPException(status_code=409, detail=decided)
        # Another agent's task, or finished work waiting on a review (F687): the binding this start
        # makes skips the claim guard, so the same rule is asked of the start.
        held = held_task_refusal(named_task, body.agent)
        if held is not None:
            raise HTTPException(status_code=409, detail=held)
        # Work under review is judged through review_task_id; task_id is its author's (F687).
        reviewing = await under_review_refusal(session, named_task, body.agent)
        if reviewing is not None:
            raise HTTPException(status_code=409, detail=reviewing)
        # The dependency gate, asked of the start rather than of the status move it implies
        # (F619): on the same edges `task_transition_service` gates, a run started here did the
        # whole task, every move was then refused, and its peer mail kept a chain of turns going.
        # Started work is not asked: a prerequisite regressing under it is flagged, not stopped.
        if named_task.status in ("pending", "assigned"):
            from ...dependency_gate import evaluate as evaluate_dependencies

            dependency_refusal = await evaluate_dependencies(session, named_task)
            if dependency_refusal.refuses:
                raise HTTPException(status_code=409, detail=dependency_refusal.to_dict())

    if body.review_task_id:
        # Same reasoning, and one refusal more: a task with no evidence naming a commit cannot be
        # reviewed at all, and the operator should learn that here rather than by watching a run
        # start and immediately fail.
        review_target = await session.get(Task, body.review_task_id)
        if review_target is None or review_target.project_id != project_id:
            # The operator's sentence, not the delegation one `resolve_task_for_project` speaks to
            # an agent (F731).
            raise HTTPException(
                status_code=404,
                detail=f"There is no task {body.review_task_id!r} in this project to review.",
            )
        # The status first (F731): a pending task was refused as "has no branch to review", true
        # but beside the point -- nothing about it is awaiting a review yet.
        # The named conversation's thread, where the operator continues one (D2).
        early = await review_dispatch_refusal(
            session,
            review_target,
            reviewer=body.agent,
            thread=(conversation.lineage_id or conversation.id) if conversation else None,
        )
        if early is not None:
            raise HTTPException(status_code=early[0], detail=early[1])
        from ...task_integration import review_target as resolve_review_target

        target = await resolve_review_target(session, review_target)
        if not target.resolved:
            raise HTTPException(status_code=409, detail=target.refusal)
        # The same three questions `trigger_agent_directly` asks before it staffs the review,
        # asked again here so the operator gets an answer instead of an acknowledgement.
        #
        # **Found by driving it** (design D11). The dispatch-time refusals are correct and the
        # task is left untouched, but `turn_scheduler` catches `TriggerAgentError` and records it
        # as the entry's `waiting_reason`, so `POST /agent/trigger` answered
        # `200 {"success": true, "status": "queued"}` with the refusal's own sentence buried in a
        # field named for something else. An operator who asks for a review that can never happen
        # is told it succeeded. Duplicated rather than moved: the flow path reaches
        # `trigger_agent_directly` without passing through this route, so the checks below are the
        # operator's answer and the ones there remain the authority. Asked above, before the
        # target, so the status speaks first.

    if body.overrides:
        agent_row_result = await session.execute(
            select(Agent).where(Agent.project_id == project_id, Agent.name == body.agent)
        )
        agent_row = agent_row_result.scalars().first()
        if agent_row is None or agent_row.runner_id is None:
            raise HTTPException(
                status_code=409, detail=f"{body.agent} has no runner bound; cannot set overrides."
            )
        stored_overrides = dict(conversation.runtime_overrides or {})
        bound_runner = await session.get(Runner, agent_row.runner_id)
        if (
            bound_runner is not None
            and has_provider(bound_runner.provider_config)
            and launch_entry.CHAT_PROVIDER_KEY not in body.overrides
        ):
            # Before the catalog: on a provider runner a bare per-run model is refused outright
            # (design D7). A model named with its provider is a catalog model on its own plain
            # runner, never the provider runner, so it is judged below like any other.
            problem = provider_override_problem(body.overrides)
            if problem is not None:
                raise HTTPException(status_code=400, detail=problem)
        # Any catalog model, in the pool or not, and once the chat has a turn only one of the CLI
        # it started on (`a-profile-s-pool-and-a-new-chat-can-use-any-model-of-any-provider`,
        # FR-10, FR-11). The pool is not changed. The answer names the chosen runner, which is
        # the one the rest is judged against.
        try:
            requested, runner_row = await launch_entry.bound_chat_overrides(
                session,
                agent_row,
                dict(body.overrides),
                stored=stored_overrides,
                conversation_id=conversation.id,
            )
        except launch_entry.ChatChoiceRefusalError as refusal:
            raise HTTPException(status_code=400, detail=refusal.message) from refusal
        if runner_row is None:
            raise HTTPException(
                status_code=409, detail=f"{body.agent}'s bound runner no longer exists."
            )
        chosen_runner = requested.pop(launch_entry.CHAT_RUNNER_KEY, None)
        if has_provider(runner_row.provider_config):
            # Before the catalog check: the per-run model is refused outright here, not judged
            # against the `copilot` catalog that would accept one (design D7).
            problem = provider_override_problem(requested)
            if problem is not None:
                raise HTTPException(status_code=400, detail=problem)
        accepted, rejection = validate_overrides(
            runner_row.cli,
            requested,
            stored_model=stored_overrides.get("model"),
            stored_controls=stored_overrides,
            transport=runner_row.transport,
        )
        if rejection is not None:
            raise HTTPException(status_code=400, detail=rejection.reason)
        if chosen_runner is not None:
            accepted[launch_entry.CHAT_RUNNER_KEY] = chosen_runner
        # Overrides are stored per conversation, not per agent — the runner binding
        # this validated against is unchanged (design.md: "Rejected: overrides on the
        # agent").
        conversation.runtime_overrides = accepted

    if body.spec_document:
        # A message sent under a document makes it this conversation's own (FR-11, design D3),
        # Explore's first message included. A message with none leaves the conversation's as it
        # is: only stopping exploring clears it. A path no document row has attaches nothing, and
        # the turn still goes, as it always has.
        with contextlib.suppress(LookupError):
            await conversation_document.set_by_path(session, conversation, body.spec_document)

    entry = new_entry(
        project_id=project_id,
        agent=body.agent,
        origin_type="operator",
        content=body.message,
        hop_depth=0,
        session_mode=body.session_mode,
        session_id=body.session_id,
        conversation_id=conversation.id,
        work_dir=body.work_dir,
        spec_document=body.spec_document,
        # Carried on the entry rather than held for the spawn, so an operator starting work from a
        # board card binds through the same path a delegation does. The scheduler may start this
        # agent's turn from a later call than this one, and anything held only here would be gone.
        task_id=body.task_id,
        review_task_id=body.review_task_id,
    )
    session.add(entry)
    conversation.updated_at = entry.arrived_at
    name_conversation(conversation, body.message)
    await session.commit()
    payload = {
        "entry_id": entry.id,
        "agent": body.agent,
        "conversation_id": conversation.id,
        "origin_type": "operator",
        "hop_depth": 0,
    }
    # The input is committed, so it is accepted whatever happens next (F349). The event goes
    # through its own session and never raises, and the start through `schedule_accepted`, which
    # retries a locked database instead of answering 500 for input that is in the queue.
    await persist_accepted_event(project_id, "queue_entry_queued", payload, agent=body.agent)
    await sse_manager.broadcast(project_id, "queue_entry_queued", payload)

    from ...turn_scheduler import schedule_accepted

    budget_was_spent = (await project_budget_state(session, project_id))["exhausted"]
    scheduled = await schedule_accepted(project_id, body.agent)
    if scheduled.scheduling_failed:
        # The start raised, possibly after a run took this input: "queued" would then be false.
        # Re-read the entry in a fresh session; if that fails too, "accepted" is what is known.
        delivered_run_id = await _delivered_run_id(entry.id)
        if delivered_run_id is not None:
            return TriggerAgentResponse(
                success=True,
                message=f"{body.agent} started (run {delivered_run_id}).",
                agent=body.agent,
                run_id=delivered_run_id,
                status="running",
                conversation_id=conversation.id,
                provider_session_id=conversation.provider_session_id,
                session_id=conversation.provider_session_id,
                queue_entry_id=entry.id,
            )
    # While the switch is on one pass can start a turn in several conversations; this request's
    # answer is about its own.
    scheduled = scheduled.about(conversation.id)
    # The scheduler picks the conversation of the *oldest* eligible entry across this
    # agent's whole queue, which is not necessarily the conversation this request just
    # appended to (spec `agent-conversation-workspace`: "Different conversations never
    # share one provider turn"). When it picked a different one, this caller's input is
    # still queued: report that, and this request's own conversation, rather than another
    # conversation's run — the response must always describe the input it accepted (same
    # spec: "the response contains the new conversation_id whether its status is running
    # or queued").
    if scheduled.response is not None and scheduled.response.conversation_id == conversation.id:
        response = scheduled.response
        response.queue_entry_id = entry.id
        if budget_was_spent:
            # The scheduler refuses autonomous turns on a spent budget and deliberately lets an
            # operator's through (`turn_scheduler.py`, the `initiator == "autonomous"` gate).
            # Neither the answer nor the timeline said the gate had been passed over (F456).
            response.budget_note = BUDGET_PASSED_OVER_NOTE
            await persist_event(
                session,
                project_id,
                "token_budget_passed_over",
                {
                    "agent": body.agent,
                    "run_id": response.run_id,
                    "conversation_id": conversation.id,
                    "message": BUDGET_PASSED_OVER_NOTE,
                },
                agent=body.agent,
                severity="warn",
            )
        return response
    refusal = scheduled.refusal
    if refusal is not None and entry.id in refusal.entry_ids:
        # F108: this request asked for something the Hub will never do, and until now it was told
        # `200 {"success": true, "status": "queued"}` with the refusal's own sentence delivered in
        # a field named for waiting. The refusal carries its own status because the Hub has already
        # distinguished these correctly — 403 for reviewing your own work, 409 for a target in the
        # wrong state — and flattening them here would discard that.
        #
        # Only when the refusal names *this* entry. `schedule_agent` builds its turn from the
        # oldest eligible entry across the whole queue, so the refusal frequently belongs to
        # another conversation; answering it to whoever happened to arrive would report a refusal
        # about input this caller never submitted and cannot act on.
        if await withdraw_refused_entry(session, project_id, entry.id, refusal.detail):
            # The queue has to agree with the answer, and the operator has to be told it does.
            # `queue_entry_queued` was already broadcast a few lines above, so a silent withdrawal
            # leaves them holding an error *and* a queue card still counting the input — the same
            # disagreement this whole change removes, moved one surface over (design D12).
            #
            # `queue_entry_withdrawn`, not `queue_entry_abandoned`: that one means the Hub gave up
            # after trying, carries an attempt count and a run id, and gets its own operator-facing
            # treatment. Nothing was ever tried here and nobody gave up — the request was answered.
            withdrawn_payload = {"entry_id": entry.id, "agent": body.agent}
            await persist_event(
                session,
                project_id,
                "queue_entry_withdrawn",
                withdrawn_payload,
                agent=body.agent,
            )
            await sse_manager.broadcast(project_id, "queue_entry_withdrawn", withdrawn_payload)
        raise HTTPException(status_code=refusal.status_code, detail=refusal.detail)
    waiting_reason = scheduled.waiting_reason
    if scheduled.response is not None:
        waiting_reason = (
            "an older conversation's queued input is being delivered first "
            f"(run {scheduled.response.run_id})"
        )
    elif refusal is not None:
        # A refusal that names other entries describes a conversation this caller did not ask
        # about, cannot act on, and may not be entitled to read. Say what is true of *this* input
        # instead — the same treatment the success path above already gives the same mismatch.
        #
        # Only reachable for a request-level refusal, and that is why this branch is safe. An
        # environment-level one produces no `refusal` at all and keeps stating its own sentence
        # here, which is right: "no runner is bound to this agent" is true of the agent, not of
        # one conversation, so every caller waiting on that agent needs to read it.
        waiting_reason = "queued behind other input for this agent"
    return TriggerAgentResponse(
        success=True,
        message=f"Input queued for {body.agent}.",
        agent=body.agent,
        status="queued",
        conversation_id=conversation.id,
        provider_session_id=conversation.provider_session_id,
        session_id=conversation.provider_session_id,
        queue_entry_id=entry.id,
        waiting_reason=waiting_reason,
    )


class StopAgentResponse(BaseModel):
    success: bool
    message: str
    agent: str
    run_id: str
    status: str


@router.post("/{agent}/stop", response_model=StopAgentResponse)
async def stop_agent_run(
    agent: str,
    run_id: Optional[str] = Query(default=None, max_length=64),
    conversation_id: Optional[str] = Query(default=None, max_length=64),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Interrupt one of the agent's in-progress direct-spawn runs.

    Force-terminates the owned PTY process. `_execute_run`'s own read/wait loop observes
    the exit and does the actual status/broadcast bookkeeping (see `_stop_requested` above)
    — this endpoint only signals intent and terminates the process, it does not itself mark
    the Run row, since that must happen only after the process has actually exited.

    `run_id` or `conversation_id` names which run (`one-profile-runs-many-turns-at-once-on-
    different-tasks`, FR-10): with profiles running in parallel an agent can have several, and
    stopping "the newest" stopped whichever turn happened to start last, not the one the operator
    pressed Stop in. With neither named, the agent's only running run is stopped; with more than
    one, nothing is stopped and the answer says to name one.
    """
    from sqlalchemy import select

    project_id, _ = project

    query = select(Run).where(
        Run.project_id == project_id, Run.agent == agent, Run.status == "running"
    )
    if run_id is not None:
        query = query.where(Run.id == run_id)
    if conversation_id is not None:
        query = query.where(Run.conversation_id == conversation_id)
    running = list((await session.execute(query.order_by(Run.started_at.desc()))).scalars().all())
    if not running:
        # F192: after the run lookup, so a removed agent's still-running turn can be stopped; a
        # name nothing is recorded under is a typo, not an idle agent.
        await require_known_agent(session, project_id, agent)
        if run_id is not None or conversation_id is not None:
            named = f"run {run_id}" if run_id is not None else f"conversation {conversation_id}"
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"{agent} has no run in progress in {named}.",
            )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{agent} has no run in progress.",
        )
    if len(running) > 1:
        # Only reachable with no target named (a run id names one run, and a conversation has at
        # most one running turn): guessing would stop a turn the operator did not choose.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"{agent} has {len(running)} runs in progress "
                f"({', '.join(r.id for r in running)}); name the one to stop with run_id "
                "or conversation_id."
            ),
        )
    run = running[0]

    pty = run_liveness.active_ptys.get(run.id)
    if pty is not None:
        _stop_requested.add(run.id)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: pty.terminate(force=True))
    elif run.id in run_liveness.active_app_server_runs:
        # No process handle to terminate directly (codex_appserver.run_turn owns the
        # subprocess internally) — `_stop_requested` is itself the signal: `run_turn`'s
        # `should_interrupt` polls this same set and sends `turn/interrupt` within one poll
        # interval (task 2.7).
        _stop_requested.add(run.id)
    else:
        # Spawned but not yet registered, or already past its read/wait loop — either way
        # there's nothing left to terminate; the run's own completion handling will settle
        # its final status shortly.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{agent}'s run is not in a stoppable state right now.",
        )

    return StopAgentResponse(
        success=True,
        message=f"Stop signal sent to {agent} (run {run.id}).",
        agent=agent,
        run_id=run.id,
        status="stopping",
    )


async def terminate_all_active_runs() -> int:
    """Terminate every currently-tracked run's process tree (task 3.9: a clean Hub
    shutdown must not leave an agent process, or anything it spawned, orphaned).

    Called from `main.py`'s `lifespan()` teardown. Deliberately does not touch any `Run`
    row's DB status — a shutdown-then-restart is picked up by `run_reconciliation.py`'s
    `reconcile_interrupted_runs()` on the next boot (task 3.8), which is the single place
    that owns transitioning a run's persisted status; duplicating that here risks the two
    disagreeing about *when* a run's status actually changes.

    An app-server run has no process handle here to kill directly — the same
    `_stop_requested` signal `stop_agent_run` uses is the only lever available, so this is
    best-effort within `run_turn`'s poll interval, not an immediate kill like the PTY/pipe
    case. `run_turn`'s own `finally` still closes its subprocess once its loop notices.

    Returns the number of runs terminated or signalled to stop.
    """
    loop = asyncio.get_running_loop()
    ptys = list(run_liveness.active_ptys.values())
    for pty in ptys:
        await loop.run_in_executor(None, lambda p=pty: terminate_process_tree(p.pid, force=True))
    app_server_run_ids = list(run_liveness.active_app_server_runs)
    _stop_requested.update(app_server_run_ids)
    return len(ptys) + len(app_server_run_ids)


async def _restamp_evidence_footprints(
    db: AsyncSession,
    *,
    project_id: str,
    run_id: str,
    worktree: Optional[Path],
    snapshot_sha: Optional[str],
) -> None:
    """Point this run's evidence at the commit that contains its work.

    Evidence is recorded mid-turn, while the work is still uncommitted, so it can only name the
    commit the turn started from. `snapshot_worktree` has just made the commit that actually holds
    the work, and this is the first moment the right answer is knowable.

    Best-effort, and for the same reason the snapshot above it is: a git failure here must not turn
    a finished run into a failed one. A run that never reaches this point keeps the stale footprint,
    which is the pre-existing behaviour rather than a new one.
    """
    if worktree is None:
        return
    try:
        project = await db.get(Project, project_id)
        await requirement_evidence.restamp_run_footprints(
            db,
            project_id=project_id,
            run_id=run_id,
            root=worktree,
            commit_sha=snapshot_sha,
            main_branch=project.main_branch if project else None,
        )
    except Exception:  # noqa: BLE001 - never worsen a run's outcome over a footprint
        logger.warning("Could not re-stamp evidence footprints for run %s", run_id, exc_info=True)


async def _report_abandoned_entries(
    db: AsyncSession, project_id: str, agent: str, run_id: str
) -> None:
    """Tell the operator about input the Hub has stopped trying to deliver.

    Retrying without limit is indistinguishable from being stuck, so the Hub eventually gives up —
    but a message dropped silently is worse than one dropped loudly. Emitted at `warn`, because
    something the operator or another agent said is not going to be acted on.
    """
    abandoned = await abandoned_for_run(db, run_id)
    for entry in abandoned:
        payload = {
            "entry_id": entry.id,
            "agent": agent,
            "run_id": run_id,
            "attempts": entry.delivery_attempts,
            "reason": entry.abandoned_reason,
            "conversation_id": entry.conversation_id,
        }
        await persist_event(
            db, project_id, "queue_entry_abandoned", payload, agent=agent, severity="warn"
        )
        await sse_manager.broadcast(project_id, "queue_entry_abandoned", payload)


def _transport_failure_fields(exc: BaseException, conversation_id: Optional[str]) -> dict:
    """What a run that never got going can say about why.

    The normal-completion broadcast carries `exit_code`/`conversation_id`; this path carried only
    a string, so the two shapes disagreed exactly where diagnosis is hardest. `getattr` because
    this `except` also catches `FileNotFoundError`/`OSError`/`TimeoutError`, which carry none of
    these — an absent fact is reported as absent rather than invented.
    """
    return {
        # `or type(...)`: a bare `TimeoutError` stringifies to '' (F789).
        "error": str(exc) or type(exc).__name__,
        # Rendered, not raw — this dict is broadcast for display. See `_runtime_failure_fields`.
        "exit_code": readable_exit_code(getattr(exc, "exit_code", None)),
        "method": getattr(exc, "method", None),
        # Absent until 2026-08-14, so the tail could only surface by having been composed into
        # `str(exc)`. Of the three facts this dict was written to report — exit code, method,
        # stderr tail — only the first two were ever in it.
        "stderr_tail": getattr(exc, "stderr_tail", None) or None,
        "conversation_id": conversation_id,
    }


def _runtime_failure_fields(outcome, lifecycle_event: str) -> dict:
    """What the app-server itself did, for a turn that failed without raising.

    The pre-spawn path reports this through `_transport_failure_fields`, off an `AppServerError`.
    A turn that fails once it is under way has no exception at all — `run_turn` returns a failed
    `TurnOutcome` — so these facts have to be lifted off the outcome instead. Until they were, a
    killed app-server produced a `run_failed` carrying only the synthetic exit code.

    Only on a failure, and only for facts that exist: a completed run has nothing to explain, and
    a key that is present but null invites a reader to render "exit: null".

    The status is **rendered**, not raw. Measured 2026-08-15 against a live Hub: this payload went
    out as `runtime_exit_code: 4294967295` while `run.error` for the same run said `exit -1`, so one
    death was described by three numbers. D3 put normalisation "where the value is composed for a
    human" and kept recorded values raw — a broadcast payload is the former, not the latter, and
    reading it as the latter is what produced the defect. `TurnOutcome.exit_code` and
    `AppServerError.exit_code` still hold what the platform reported; every surface a person reads
    now renders it.
    """
    if lifecycle_event != "run_failed":
        return {}
    fields = {}
    if getattr(outcome, "exit_code", None) is not None:
        fields["runtime_exit_code"] = readable_exit_code(outcome.exit_code)
    if getattr(outcome, "stderr_tail", None):
        fields["stderr_tail"] = outcome.stderr_tail
    return fields


def _runtime_turn_fields(outcome) -> dict:
    """How a turn ended, from the facts its runner reports (F660 D1): Copilot's last stop reason,
    whether a refusal ended the turn, and how many follow-ups the Hub sent. Read by `getattr`, so
    an outcome without them (Codex) adds nothing; empty values are omitted, as
    `_runtime_failure_fields` omits its own."""
    fields = {}
    stop_reason = getattr(outcome, "stop_reason", None)
    if isinstance(stop_reason, str) and stop_reason:
        fields["stop_reason"] = stop_reason
    if getattr(outcome, "ended_on_refusal", False) is True:
        fields["ended_on_refusal"] = True
    continuations = getattr(outcome, "refusal_continuations", 0)
    if isinstance(continuations, int) and continuations > 0:
        fields["refusal_continuations"] = continuations
    return fields


_RUN_LIFECYCLE_EVENTS = ("run_started", "run_completed", "run_failed", "run_stopped")


async def _broadcast_run_lifecycle(
    db: AsyncSession,
    project_id: str,
    event_type: str,
    *,
    agent: str,
    run_id: str,
    **fields,
) -> None:
    """Persist + SSE-broadcast one of the typed run-lifecycle events.

    A distinct, named event per phase (rather than folding everything into the
    generic `agent_output` stream) is what lets the UI render "run started" /
    "run failed" as first-class states instead of grepping status text out of
    output lines — see design.md's Typed activity stream section.
    """
    assert event_type in _RUN_LIFECYCLE_EVENTS
    # Scrubbed of the run's registered secrets (slice 5 D7): a failure's `error` and `stderr_tail` can
    # quote a provider key the runtime echoed.
    # Who started the turn, from the run itself (operator, 2026-10-23): "operator" when the
    # operator's message controlled it, "autonomous" for a flow's, a job's or a peer's
    # (turn_scheduler). The app sounds "an agent replied to you" on an operator's finished turn and
    # stays silent on everyday traffic; nothing else in the payload tells the two apart.
    if "initiator" not in fields:
        run_row = await db.get(Run, run_id)
        fields["initiator"] = run_row.initiator if run_row is not None else None
    payload = run_secrets.scrub(run_id, {"agent": agent, "run_id": run_id, **fields})
    # L9-1's rule — "a broadcast payload is a display surface" — applied here rather than at each
    # caller, which is how the pty path came to miss it: `_transport_failure_fields` and
    # `_runtime_failure_fields` render, and the Claude path passes `exit_code=exit_code` straight
    # from the process. Killing an agent then told the operator `Run failed (exit 4294967295)`,
    # which is the exact sentence loop 8 filed. `readable_exit_code` is idempotent, so the two
    # callers that already render are unaffected. `Run.exit_code` in the database stays raw (D3).
    for key in ("exit_code", "runtime_exit_code"):
        if key in payload:
            payload[key] = readable_exit_code(payload[key])
    await persist_event(
        db,
        project_id,
        event_type,
        payload,
        agent=agent,
        severity="warn" if event_type == "run_failed" else "info",
    )
    await sse_manager.broadcast(project_id, event_type, payload)
    from ... import stalls

    if agent == stalls.MENDER:
        # The mender's runs are manager runs too (`background-manager-work-you-can-see` FR-1).
        await stalls.announce_mender_run(db, project_id, event_type, run_id, payload)


#: Seconds between attempts at an observational write that met SQLite's lock (F359). Each attempt
#: already waits out the engine's own `busy_timeout` before it fails, so these only space retries.
OBSERVATION_RETRY_DELAYS: Tuple[float, ...] = (0.5, 2.0)


async def _record_streamed_line(db, project_id: str, agent: str, **kwargs: Any):  # noqa: ANN001
    """What a streamed line is written through when its batch is (`stream_agent_output`):
    `record_agent_output`, looked up when the line is written."""
    return await record_agent_output(db, project_id, agent, **kwargs)


async def _record_observation(write, *, run_id: str, what: str, drop: bool = True) -> None:
    """Run *write* (`async (db) -> None`) on a fresh session, surviving SQLite's write lock.

    F359: a streamed output row or usage reading is the run's bookkeeping about the agent, not the
    agent's work. Every one was written unguarded inside the read loop, so a `database is locked`
    on one of them reached the run's `except`, marked the run failed, and skipped the snapshot and
    evidence re-point a finished run gets -- while the agent process ran on, unobserved, and
    finished the work anyway (measured on `:8000`: 304 outputs in, then failed, work committed by
    the next run two minutes later). Losing one timeline row is the smaller harm, so a lock is
    retried and then dropped with a warning. Anything else still propagates: an unexpected error is
    a defect, and swallowing it would hide every output of every run.

    `drop=False` retries the same way but re-raises a lock that outlasts the retries, for a write
    the run cannot go on without (the provider session binding).
    """
    for delay in (*OBSERVATION_RETRY_DELAYS, None):
        try:
            async with async_session_factory() as db:
                await write(db)
            return
        except OperationalError as exc:
            if "database is locked" not in str(exc):
                raise
            if delay is None:
                if not drop:
                    raise
                logger.warning(
                    "Dropped %s for run %s: the database stayed locked through %d attempts",
                    what,
                    run_id,
                    len(OBSERVATION_RETRY_DELAYS) + 1,
                )
                return
            await asyncio.sleep(delay)


async def _close_open_calls(open_calls: OpenToolCalls, record, *, final_status: str, run_id: str):
    """Record a closing `tool_result` for each call a stopped or failed run left open (F666).

    Called by both executors after their status map settles and before the `Run` commit, so the
    rows take the run's next sequence numbers, the status line still comes last, and `run_stopped`
    never refetches a run whose card is still open. A completed run is left alone: an open call
    there is a runner defect worth seeing, and the timeline reads it as "no result" (wpc7-c). A
    write that raises is logged and skipped; it must not turn a stopped run into a failed one.
    """
    if final_status not in ("stopped", "failed"):
        return
    closing = open_calls.closing_events()
    if not closing:
        return
    # Streamed lines are written in batches (D3), so a closing row's write happens at the flush:
    # the run's own lines are written first, as they would have been already, and the closing rows'
    # flush is the write that is logged and skipped.
    await flush_streamed(run_id)
    for event in closing:
        try:
            await record(event)
        except Exception:  # noqa: BLE001 - see the docstring
            logger.warning(
                "Could not close tool call %s of run %s", event.call_id, run_id, exc_info=True
            )
    try:
        await flush_streamed(run_id)
    except Exception:  # noqa: BLE001 - see the docstring
        logger.warning("Could not close the tool calls of run %s", run_id, exc_info=True)


def _log_abnormal_run_end(exc: BaseException, *, run_id: str, agent: str, label: str) -> None:
    """How a run that ended on an exception is reported, for the two transports (F298).

    Split off the two call sites because one of the things they catch is not an error.
    `except (Exception, asyncio.CancelledError)` exists in both handlers principally for
    event-loop teardown cancelling an orphaned background task -- the case each handler's
    comment block names -- and that case is a Hub the operator asked to stop, doing exactly
    what it was asked. Reporting it with `logger.exception` put an `ERROR` and a full
    traceback into the log of every clean shutdown with a turn in flight, indistinguishable
    from a crash to an operator reading the console and to anything grepping for `ERROR`.

    So a `CancelledError` is reported as a cancellation, at WARNING and without a stack
    trace, and everything else keeps the message and the traceback it always had. The
    wording deliberately does not say *shutdown*: nothing at this point distinguishes a
    teardown cancellation from any other, and a cancellation is a deliberate act either way.
    What the handler then does is unchanged -- the row is still marked, the tail still runs,
    and the `CancelledError` is still re-raised.
    """
    if isinstance(exc, asyncio.CancelledError):
        logger.warning(
            "The %s %s for %r was cancelled before it finished; marking it failed and "
            "re-raising the cancellation",
            label,
            run_id,
            agent,
        )
    else:
        logger.exception("Unhandled error in %s %s for %r", label, run_id, agent)


async def _record_run_failure_tail(
    *,
    project_id: str,
    agent: str,
    run_id: str,
    conversation_id: str,
    runner: str,
    exc: BaseException,
) -> None:
    """The tail an abnormally-ended run needs, shared by both transports (design D3).

    One body, two callers -- `_execute_run`'s read loop and `_execute_rpc_run` -- because the
    differences that would justify duplicating it are not in this body. What
    genuinely differs between the transports is each caller's `finally` (`active_ptys` against
    `active_app_server_runs`), and that is deliberately left where it is.

    **The relabel is conditional; the release is not.** That distinction is the whole of F286. A
    row that already reached a terminal status must not be relabelled `failed` because
    bookkeeping downstream of it raised -- that guard is correct and is kept. Whether this run
    still holds design D8's task checkout is a different question with a different answer: a run
    that has ended has ended, whichever status it ended on, so the agents parked behind it have
    to be re-evaluated either way. Gating the release on the relabel made the *cleanly completed*
    run the one case that stranded its own queue. Driven 2026-09-04 before this was written: a
    run that reached `completed` (exit 0, `error` null) left the entry behind it `queued`,
    `delivery_attempts=0`, with no successor run, for as long as it was watched -- until an
    unrelated settings save happened to re-drain the project and delivered it in 0.36s.

    Returns nothing. Each caller keeps its own `logger.exception` and its own `CancelledError`
    re-raise, since only the caller knows what it is re-raising into.

    *exc* is typed `BaseException` rather than `Exception` because `CancelledError` is neither --
    see `_execute_run`'s handler for the measurement behind catching it at all.
    """
    # Every line the run streamed is stored before it is reported failed (D3). Best-effort here:
    # this path is already handling a failure, and the write must not replace it with another.
    try:
        await flush_streamed(run_id)
    except Exception:  # noqa: BLE001
        logger.warning("Could not store run %s's streamed output", run_id, exc_info=True)
    async with async_session_factory() as db:
        run = await db.get(Run, run_id)
        # A row that is gone, or one that had already reached a terminal status before this
        # exception happened, is left exactly as it is: whatever failed is downstream of a turn
        # that already succeeded or failed cleanly, and overwriting it here would let unrelated
        # bookkeeping failures relabel a completed run as failed. What that no longer suppresses
        # is the release below.
        if run is not None and run.status == "running":
            run.status = "failed"
            run.error = run_secrets.scrub(run_id, str(exc) or type(exc).__name__)
            run.ended_at = datetime.now(timezone.utc)
            await expire_pending_for_run(db, run_id)
            # The last terminal site either transport reaches, and the only one reached without
            # knowing whether the turn produced telemetry -- so `sample=None`, an explicitly
            # unavailable outcome, for the same reason `_execute_run`'s `FileNotFoundError`
            # branch records one for a run that never spawned at all. Idempotent: a turn that had
            # already parsed its result recorded a measured outcome, and `record_turn_usage`
            # returns that existing row rather than overwriting it.
            await record_turn_usage(
                db,
                run_id=run_id,
                project_id=project_id,
                agent=agent,
                runner=runner,
                sample=None,
            )
            # Design D13, task A4.3 -- same as the other finalize sites.
            await finalize_job_run_for_conversation(db, conversation_id, "failed")
            returned = await return_run_entries(db, run_id)
            await db.commit()
            await _report_abandoned_entries(db, project_id, agent, run_id)
            await _broadcast_run_lifecycle(
                db,
                project_id,
                "run_failed",
                agent=agent,
                run_id=run_id,
                **_transport_failure_fields(exc, conversation_id),
            )
            for entry_id in returned:
                payload = {"entry_id": entry_id, "agent": agent, "run_id": run_id}
                await persist_event(db, project_id, "queue_entry_queued", payload, agent=agent)
                await sse_manager.broadcast(project_id, "queue_entry_queued", payload)

    from ...turn_scheduler import redrain_queued_agents

    # Unconditional, and not gated on the relabel above -- nor on `returned`, which is the gate it
    # replaced earlier. A run that ends releases the task checkout it held whether it ended
    # cleanly, failed, or was relabelled by nobody at all, and an agent parked behind it by design
    # D8 has to be re-evaluated whether or not *this* run handed anything back. Both gates fail
    # the same way: the hold outlives the holder.
    #
    # Project-scoped rather than "agents waiting on the task this run held", for the reason given
    # in full at `_execute_run`'s success-path call.
    await redrain_queued_agents(project_id)


# Wake tasks in flight, held so the event loop does not drop a task nobody references.
_decision_wake_tasks: "set[asyncio.Task[None]]" = set()


def _wake_decision_waiters(project_id: str, run_id: str) -> None:
    """Tell each agent held from a decision on *run_id*'s rows that they are open now (design D7).

    Called right after the registry release, on both transports, and **synchronous**: it takes the
    waiters in the same stretch as the pop, so a refusal cannot fall between them, and hands the
    queue writes to a background task. Nothing here may raise into a finished run.
    """
    waiters = run_liveness.take_decision_waiters(run_id)
    if not waiters:
        return
    try:
        task = asyncio.get_running_loop().create_task(
            _queue_decision_notes(project_id, run_id, waiters)
        )
    except RuntimeError:
        return
    _decision_wake_tasks.add(task)
    task.add_done_callback(_decision_wake_tasks.discard)


async def _announce_run_end_to_open_views(project_id: str, run_id: str) -> None:
    """Tell an open view that *run_id*, which recorded evidence, has ended (D4).

    Sent after the registry release, never at `run_completed`, which fires before it: a view
    refetching there could read `recording_run_live: true` again and nothing would refresh it a
    second time. Never raises into a finished run.
    """
    try:
        await sse_manager.broadcast(project_id, "spec_updated", {"run_ended": run_id})
    except Exception:  # noqa: BLE001
        logger.warning("Could not announce run %s's end to open views", run_id, exc_info=True)


async def _queue_decision_notes(
    project_id: str, recording_run_id: str, waiters: Dict[str, run_liveness.DecisionWaiter]
) -> None:
    from ...db.models import EvidenceFootprint, InboundQueueEntry, RequirementEvidence
    from ...turn_scheduler import schedule_agent

    for agent, waiter in waiters.items():
        try:
            async with async_session_factory() as db:
                rows = (
                    (
                        await db.execute(
                            select(RequirementEvidence)
                            .where(RequirementEvidence.id.in_(waiter.evidence_ids))
                            .where(RequirementEvidence.review_state == "awaiting")
                            .order_by(RequirementEvidence.produced_at, RequirementEvidence.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                if not rows:
                    continue
                refusing = await db.get(Run, waiter.refusing_run_id)
                conversation = (
                    await get_conversation_by_id(db, refusing.conversation_id) if refusing else None
                )
                if (
                    conversation is None
                    or conversation.lifecycle != "open"
                    or conversation.agent != agent
                ):
                    logger.warning(
                        "no open conversation to tell %s that %s are decidable",
                        agent,
                        ", ".join(r.id for r in rows),
                    )
                    continue
                delivered = (
                    (
                        await db.execute(
                            select(InboundQueueEntry)
                            .where(InboundQueueEntry.delivered_in_run_id == waiter.refusing_run_id)
                            .order_by(InboundQueueEntry.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )
                # The workspace of the turn that was refused: a reviewer resumes in its review
                # checkout. A directly-triggered turn has no delivered entry and carries neither.
                carrying = next((e for e in delivered if e.review_task_id), None) or next(
                    (e for e in delivered if e.task_id), None
                )
                prints = {
                    fp.evidence_id: fp
                    for fp in (
                        await db.execute(
                            select(EvidenceFootprint).where(
                                EvidenceFootprint.evidence_id.in_([r.id for r in rows])
                            )
                        )
                    )
                    .scalars()
                    .all()
                }
                named = ", ".join(
                    f"{r.id} now names commit "
                    f"{(prints[r.id].commit_sha or 'none')[:7] if r.id in prints else 'none'}"
                    for r in rows
                )
                ids = ", ".join(r.id for r in rows)
                entry = new_entry(
                    project_id=project_id,
                    agent=agent,
                    origin_type="evidence",
                    content=(
                        f"You tried to decide {ids} while run {recording_run_id} was still "
                        "recording them, and the Hub held the decision. That run has ended; "
                        f"{named}. They are open for a decision now — read them again first if "
                        "the commit changed what you were judging."
                    ),
                    hop_depth=0,
                    conversation_id=conversation.id,
                    task_id=carrying.task_id if carrying else None,
                    review_task_id=carrying.review_task_id if carrying else None,
                )
                db.add(entry)
                await db.commit()
            await schedule_agent(project_id, agent)
        except Exception:  # noqa: BLE001 -- never worth failing a finished turn over
            logger.warning(
                "could not tell %s that evidence from run %s is decidable",
                agent,
                recording_run_id,
                exc_info=True,
            )


def replaced_checkout_marker(old: Path) -> str:
    """The opening of the replaced-checkout note (FR-11) for the folder *old*: what a task's notes
    carry once it has been written, and what keeps it from being written twice."""
    return f"Checkout {old} was left behind:"


def _note_on_task(task: Task, line: str) -> None:
    """Add *line* to *task*'s notes, keeping what they held."""
    notes = task.notes
    if notes is None or notes == "":
        task.notes = line
    elif isinstance(notes, list):
        task.notes = [*notes, line]
    else:
        task.notes = f"{notes}\n\n{line}"


#: Background writes of replaced-checkout notes (`_note_replaced_checkout`).
_replaced_notes: "set[asyncio.Task[Any]]" = set()


def _note_replaced_checkout(project_id: str, task_id: str, old: Path, note: str) -> None:
    """Append *note* to the task's notes unless they already say *old* was left behind (FR-11, D6).

    In the background, in a session of its own, as `_note_base_from_remote`: the turn holds its own
    open transaction, which a second writer must not wait on, and a turn refused or held after its
    replacement checkout exists is rolled back -- which must not take the note with it, since the
    checkout it describes stays on disk.
    """

    async def write() -> None:
        try:
            async with async_session_factory() as own:
                task = await own.get(Task, task_id)
                if task is None or task.project_id != project_id:
                    return
                if replaced_checkout_marker(old) in str(task.notes or ""):
                    return
                _note_on_task(task, note)
                await own.commit()
        except Exception:  # noqa: BLE001 -- the note never stops the turn; a later turn retries
            logger.warning("could not note the replaced checkout of %s", task_id, exc_info=True)

    job = asyncio.get_running_loop().create_task(write())
    _replaced_notes.add(job)
    job.add_done_callback(_replaced_notes.discard)


async def settle_replaced_checkout_notes() -> None:
    """Wait for every replaced-checkout note scheduled (tests, and shutdown)."""
    while _replaced_notes:
        await asyncio.gather(*list(_replaced_notes), return_exceptions=True)


async def _session_last_ran_in(
    session: AsyncSession, conversation_id: str, session_id: str, workspace: Path
) -> bool:
    """Whether provider session *session_id*'s newest run that recorded a directory ran in
    *workspace*. True when none recorded one: nothing says it ran anywhere else."""
    last = (
        await session.execute(
            select(Run.workspace_dir)
            .where(
                Run.conversation_id == conversation_id,
                Run.session_id == session_id,
                Run.workspace_dir.isnot(None),
            )
            .order_by(Run.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return last is None or same_directory(last, workspace)


def _report_locked_checkout(
    project_id: str, *, agent: str, task_id: Optional[str], lock: Path, detail: str
) -> None:
    """A lock the Hub may not clear blocks an agent's or task's checkout (F1197, AW-152): a stall
    names the file for the mender, as a review checkout's does (`review_turn`). The same checkout
    blocked again is the same stall, counted."""
    from ... import stalls

    stalls.report(
        project_id,
        cause="delivery_refused",
        subject=task_id or agent,
        text=f"{lock} blocks the checkout of {task_id or agent}. {detail}",
        task_id=task_id,
    )


async def _snapshot_turn(
    *, project_id: str, agent: str, run_id: str, worktree: Path
) -> Optional[str]:
    """Commit what the turn left in *worktree* (task 5.3), and return the commit, or `None`.

    Best-effort: a git failure here must not turn a completed or failed run into something worse
    than it already is. A stale `index.lock` is cleared first when no other run of this agent or
    bound to this checkout's task is live (F1197, AW-152); one that stays raises a stall naming it.
    `blocking.run` carries the run's trace into the thread, so the snapshot's git is in the run's
    trace (trace-hub-wide D2).
    """
    task_id = worktrees.task_id_of(worktree)
    try:
        async with async_session_factory() as db:
            busy = await run_liveness.has_running_turn(
                db, project_id, agent=agent, task_id=task_id, excluding_run_id=run_id
            )
    except Exception:  # noqa: BLE001 -- not knowing keeps the lock, and the snapshot still runs
        logger.warning("Could not ask whether %s's checkout is in use", agent, exc_info=True)
        busy = True
    try:
        return await blocking.run(
            worktrees.snapshot_worktree,
            worktree,
            agent,
            message=await readable_ids.snapshot_message(worktree, agent),
            clear_stale_lock=not busy,
        )
    except worktrees.CheckoutLockedError as exc:
        logger.warning("Could not snapshot %r's worktree after run %s: %s", agent, run_id, exc)
        _report_locked_checkout(
            project_id,
            agent=agent,
            task_id=task_id,
            lock=exc.lock,
            detail=f"The Hub could not commit what {agent}'s run {run_id} left there: {exc}",
        )
    except worktrees.GitCommandError:
        logger.warning(
            "Could not snapshot %r's worktree after run %s", agent, run_id, exc_info=True
        )
    return None


async def _release_review_run_checkout(work_dir: Optional[str]) -> None:
    """Remove a review run's own checkout once the run has ended (FR-8), and nothing else.

    Only a `worktrees.review_run_path` is touched: the repository is the one that checkout belongs
    to (`<repo>/.agentweave/reviews/<agent>.<run>`). Best effort -- a checkout left behind is
    removed by the next cleanup pass, never at the cost of the run's own ending.
    """
    if not work_dir:
        return
    worktree = Path(work_dir)
    repo_root = worktree.parent.parent.parent
    if not worktrees.is_review_run_checkout(repo_root, worktree):
        return
    try:
        await blocking.run_serialized(worktrees.release_review_run_checkout, repo_root, worktree)
    except Exception:  # noqa: BLE001 -- the run has ended either way
        logger.warning("Could not remove the review checkout %s", worktree, exc_info=True)


async def _execute_run(
    *,
    project_id: str,
    agent: str,
    run_id: str,
    conversation_id: str,
    runner: str,
    cmd: list,
    model: Optional[str],
    work_dir: Optional[str],
    known_session_id: Optional[str],
    repo_root: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    worktree: Optional[Path] = None,
    cli: Optional[str] = None,
    prompt: Optional[str] = None,
    yolo: bool = False,
    mcp_command: Optional[List[str]] = None,
    permission_mode: Optional[str] = None,
    config_overrides: Optional[Dict[str, str]] = None,
    copilot_turn: Optional["_CopilotTurn"] = None,
    adapter: Optional[RunnerAdapter] = None,
    transport: Optional[StreamTransport | RpcTransport] = None,
    declared_mcp: bool = False,
    told_access_path: Optional[str] = None,
    restrict_spec_writes: bool = False,
    setup_events: Sequence[Any] = (),
    developer_instructions: Optional[str] = None,
    surfaces: Optional[Dict[str, Dict[str, str]]] = None,
) -> None:
    """Background task: spawn, capture output, persist Run/AgentOutput, broadcast SSE.

    *worktree*, when given, is this run's isolated git worktree (task 5.1) — its
    working directory *is* `work_dir` here, but `_execute_run` needs the fact that it's
    an isolated worktree specifically (not just "some cwd") to know whether to snapshot
    it once the run ends (task 5.3's conflict detection needs real commits to compare).

    An RPC *transport* (task 2.8; Codex's app-server, Copilot's ACP) selects a completely
    separate execution path — `_execute_rpc_run` below, given *adapter*/*transport* (design D9) —
    since an RPC transport has no PTY/pipe subprocess for this function's own read/wait loop to drive;
    `cli`/`prompt`/`yolo`/`mcp_command` are only meaningful for that path (`cmd` is empty for it —
    the caller builds argv only for a stream transport, design D6; app-server has no argv, it
    speaks JSON-RPC). Anything the caller renders *into* that argv therefore has to arrive here by
    its own parameter or it reaches nothing: `permission_mode` was rescued by hand, and
    `config_overrides` — every config-style control, Codex's Effort today — is the rest of that
    class (F99).

    *adapter*/*transport* are the trigger's own `get_adapter(runner)`/`adapter.transport(flags)`
    (design D9); a Copilot turn hands *transport* to `_execute_copilot_run`. On the stream
    path, *transport* supplies `spawn_kind`, `map_events` and `usage_from`, so this function reads
    no runner literal to pick between Claude and Codex's `exec` transport.

    *setup_events* are notices the trigger decided about how this run's workspace was set up (a
    shared dependency directory that could not be linked in, F567). Every execution path records
    them first, in the run's own timeline, before anything the runner emits.

    *repo_root* is the project's own root directory, `ProjectWorkspace`'s answer as the trigger
    body already computed it. It arrives by parameter for the same reason as everything above and
    for one more: `OutsideWriteRecorder` needs it on every tool call to tell a write into another
    checkout under the project from one that left the project entirely, and re-reading the project
    row inside the callback would be a query per tool call to answer a question that is constant
    for the whole run. `None` is a project whose root could not be resolved, and classification
    then stops at *inside or outside this run's workspace*.
    """
    if copilot_turn is not None:
        assert transport is not None and transport.kind == "rpc"
        await _execute_copilot_run(
            transport=transport,
            project_id=project_id,
            agent=agent,
            run_id=run_id,
            conversation_id=conversation_id,
            prompt=prompt or "",
            model=model,
            work_dir=work_dir,
            known_session_id=known_session_id,
            repo_root=repo_root,
            yolo=yolo,
            mcp_command=mcp_command,
            env=env,
            worktree=worktree,
            permission_mode=permission_mode,
            turn=copilot_turn,
            setup_events=setup_events,
            runner=runner,
        )
        return

    if transport is not None and transport.kind == "rpc":
        assert adapter is not None
        await _execute_rpc_run(
            adapter,
            transport,
            project_id=project_id,
            agent=agent,
            run_id=run_id,
            conversation_id=conversation_id,
            cli=cli,
            prompt=prompt,
            model=model,
            work_dir=work_dir,
            known_session_id=known_session_id,
            repo_root=repo_root,
            yolo=yolo,
            mcp_command=mcp_command,
            env=env,
            worktree=worktree,
            permission_mode=permission_mode,
            config_overrides=config_overrides,
            told_access_path=told_access_path,
            restrict_spec_writes=restrict_spec_writes,
            pre_turn_events=setup_events,
            developer_instructions=developer_instructions,
            surfaces=surfaces,
        )
        return

    assert transport is not None and transport.kind == "stream"
    loop = asyncio.get_running_loop()

    try:
        if transport.spawn_kind == "pipe":
            pty = await loop.run_in_executor(
                None,
                lambda: PipeSession.spawn(cmd, cwd=work_dir, env=env),
            )
        else:
            pty = await loop.run_in_executor(
                None,
                lambda: PtySession.spawn(
                    cmd,
                    cwd=work_dir,
                    env=env,
                    dimensions=STRUCTURED_OUTPUT_DIMENSIONS,
                ),
            )
    # Was `except FileNotFoundError`, which is one way a spawn fails out of many. A corrupt or
    # non-executable runner binary raises `OSError` (`[WinError 193] %1 is not a valid Win32
    # application`), a denied one `PermissionError`, and pywinpty's own failures neither — and
    # every one of those escaped this coroutine entirely. The `Run` row stayed `running` forever,
    # so `POST /agent/trigger`'s "already has a run in progress" guard refused that agent every
    # subsequent turn, and the exception went to asyncio's unretrieved-task handler where nothing
    # reads it. The recovery was to restart the Hub. `except Exception` does not catch
    # `CancelledError`, which is a `BaseException` in 3.8+, so real cancellation still propagates.
    except Exception as exc:  # noqa: BLE001 — a spawn that fails any way at all still ends the run
        async with async_session_factory() as db:
            run = await db.get(Run, run_id)
            if run:
                run.status = "failed"
                run.error = run_secrets.scrub(run_id, str(exc) or type(exc).__name__)
                run.ended_at = datetime.now(timezone.utc)
                # Nothing spawned, so nothing can have asked — swept anyway, because the rule is
                # "a terminal run leaves nothing pending", not "the paths where we expect some".
                await expire_pending_for_run(db, run_id)
                await record_turn_usage(
                    db,
                    run_id=run_id,
                    project_id=project_id,
                    agent=agent,
                    runner=runner,
                    sample=None,
                )
            # Design D13, task A4.3 — same as `_execute_run`'s success-path finalize below;
            # a spawn that never started still ends the firing that queued it.
            await finalize_job_run_for_conversation(db, conversation_id, "failed")
            returned = await return_run_entries(db, run_id)
            await db.commit()
            await _report_abandoned_entries(db, project_id, agent, run_id)
            await _broadcast_run_lifecycle(
                db,
                project_id,
                "run_failed",
                agent=agent,
                run_id=run_id,
                **_transport_failure_fields(exc, conversation_id),
            )
            for entry_id in returned:
                payload = {"entry_id": entry_id, "agent": agent, "run_id": run_id}
                await persist_event(db, project_id, "queue_entry_queued", payload, agent=agent)
                await sse_manager.broadcast(project_id, "queue_entry_queued", payload)
        # This branch `return`s before the `schedule_agent` the normal path runs at its end, so
        # without this an entry handed back here waits for something else to drain it. Nothing
        # does on a timer: `redrain_queued_agents` is reachable only from project open, settings
        # save and relocate. Measured — an entry sat `queued` at one attempt until an unrelated
        # settings save drove the second, which is a limit protecting nobody.
        from ...turn_scheduler import redrain_queued_agents

        # A re-drain, not `schedule_agent(project_id, agent)`, and unconditional rather than
        # gated on `returned` — F90. `redrain_queued_agents` schedules every agent that has an
        # entry queued, which is a strict superset: `schedule_agent` returns "queue is empty" for
        # an agent with nothing waiting, so this agent's own entries are still picked up, and so
        # is the agent parked behind the task checkout this run was holding (design D8). A spawn
        # that never started still ends the run, and the run ending is what frees that checkout.
        await redrain_queued_agents(project_id)
        return

    run_liveness.active_ptys[run_id] = pty
    # One recorder for the whole run, built here so `_flush_line` closes over it (task 4.3a).
    # `work_dir` is `effective_work_dir` — the same value that reached `AW_WORKSPACE_DIR` and
    # `Run.workspace_dir` — and never a workspace recomputed from the agent's name (design D4).
    outside_writes = OutsideWriteRecorder(
        project_id=project_id,
        agent=agent,
        run_id=run_id,
        workspace_dir=work_dir,
        project_root=repo_root,
    )
    try:

        async def _write_pid(db):  # noqa: ANN001, ANN202
            run = await db.get(Run, run_id)
            if run:
                run.pid = pty.pid
                await db.commit()

        # F517: the process is already running, so a lock here must not fail the run; the pid is
        # what stop and liveness read, so a lock that outlasts the retries still raises.
        await _record_observation(_write_pid, run_id=run_id, what="pid", drop=False)
        async with async_session_factory() as db:
            await _broadcast_run_lifecycle(
                db,
                project_id,
                "run_started",
                agent=agent,
                run_id=run_id,
                runner=runner,
                model=model,
            )

        # After the spawn succeeded, so a run that never started stays NULL rather than claiming
        # it was watched and found clean. Writes `[]`; see `OutsideWriteRecorder.watch`.
        await outside_writes.watch()

        session_id = known_session_id
        binding_conflict: Optional[str] = None
        accounting_sample: Optional[AccountingSample] = None
        # F1145: each model message's own usage, by message id, for a turn with no final report.
        message_accounting: Dict[str, AccountingSample] = {}
        runner_version: Optional[str] = None
        # F697: the turn's last context reading, which estimates a stopped turn's interrupted call.
        last_context_tokens: Optional[int] = None
        # AW-126: the CLI said it is signed out; the same input would fail the same way.
        signed_out = False
        sequence = 0
        buffer = ""
        plane_event_stored = False
        open_calls = OpenToolCalls()

        async def _record_events(events: Sequence[Any]) -> None:
            nonlocal sequence
            for event in events:
                open_calls.note(event)
                sequence += 1
                # F488: joined across the run's text, beside `sequence` and outside the retried
                # write, so the carried text follows the timeline's order and takes each event once.
                recorded = run_secrets.scrub_stream(run_id, event)
                # Shown at once, written with the lines around it (`stream_agent_output`, D3 of
                # `turn-starts-approvals-and-evidence-never-freeze-the-hub`): one session and one
                # commit per burst, not per line. Written before this run is reported finished.
                # Through `_record_observation` still, on the session it opens (which touches the
                # database only for a session's first line), so a lock there is survived as before.
                await _record_observation(
                    lambda db, event=recorded, sequence=sequence: stream_agent_output(
                        project_id,
                        agent,
                        content=event.content,
                        session_id=session_id,
                        conversation_id=conversation_id,
                        kind=event.kind,
                        payload=event.payload,
                        run_id=run_id,
                        sequence=sequence,
                        db=db,
                        record=_record_streamed_line,
                        retry_delays=OBSERVATION_RETRY_DELAYS,
                    ),
                    run_id=run_id,
                    what=f"output {sequence}",
                )
                # Task 4.3a. After the output row, not before: the timeline entry is what the
                # operator is shown, and this is observational bookkeeping about it.
                await outside_writes.note(event)

        async def _flush_line(raw_line: str) -> None:
            nonlocal accounting_sample, binding_conflict, plane_event_stored, session_id, sequence
            nonlocal runner_version, last_context_tokens, signed_out
            # ConPTY output is control-sequence-laden, not plain text (live-verified — see
            # pty_runner.strip_ansi_escapes's docstring) — every line needs stripping before
            # a JSON-parse attempt, not just the first (e.g. a trailing cursor-restore
            # sequence ConPTY appends after the child exits arrives as its own line).
            line = strip_ansi_escapes(raw_line.rstrip("\r"))
            if not line.strip():
                return
            parsed = transport.map_events(line, model=model)
            if parsed.runner_version:
                runner_version = parsed.runner_version
            if getattr(parsed, "auth_failure", False):
                signed_out = True
            if getattr(parsed, "claude_turn_ok", False):
                claude_signin.forget()  # a turn completed: the mark was lifted another way
            if getattr(parsed, "login_unrenewable", False):
                claude_signin.mark_unrenewable()  # F1183: launchability says so until re-login
            # Resolve session_id from *this* line before writing its own events, so the row
            # that establishes the session carries it too, not just subsequent rows. Once this run
            # is bound to the session a line names, binding it again writes nothing and was a
            # session, two reads and a commit on every line (D3): it is skipped.
            if parsed.session_id and (
                parsed.session_id != session_id or binding_conflict is not None
            ):
                prior_conflict, prior_session_id = binding_conflict, session_id

                async def _bind(db) -> None:
                    nonlocal binding_conflict, session_id
                    # Every attempt starts from the same state, so one that met the lock and was
                    # retried leaves nothing half-applied behind it.
                    binding_conflict, session_id = prior_conflict, prior_session_id
                    run = await db.get(Run, run_id)
                    conversation = await get_conversation_by_id(db, conversation_id)
                    if conversation is None:
                        binding_conflict = "Conversation disappeared during provider binding"
                    elif conversation.provider_session_id is None:
                        set_provider_session(conversation, parsed.session_id, runner)
                        conversation.updated_at = datetime.now(timezone.utc)
                        session_id = parsed.session_id
                    elif conversation.provider_session_id == parsed.session_id:
                        if conversation.provider_session_cli is None:
                            # This CLI just named the session as its own: now it is known.
                            set_provider_session(conversation, parsed.session_id, runner)
                        session_id = parsed.session_id
                    else:
                        binding_conflict = (
                            "Provider session binding conflict: "
                            f"expected {conversation.provider_session_id!r}, "
                            f"received {parsed.session_id!r}"
                        )
                    if run and binding_conflict is None:
                        run.session_id = session_id
                    await db.commit()
                    if binding_conflict is not None:
                        await persist_event(
                            db,
                            project_id,
                            "conversation_binding_conflict",
                            {
                                "agent": agent,
                                "run_id": run_id,
                                "conversation_id": conversation_id,
                                "error": binding_conflict,
                            },
                            agent=agent,
                            severity="warn",
                        )

                # F359, from the round's review: this is the first write of every run -- its most
                # contended moment -- and it was the one left unguarded, so a lock here still failed
                # the run and now also terminated it mid-work. Retried like every streamed row, but
                # never dropped: the binding decides which provider session is resumed, so if the
                # lock outlasts the retries the run still fails, loudly, rather than going on
                # unbound.
                await _record_observation(
                    _bind, run_id=run_id, what="the provider session binding", drop=False
                )
                if binding_conflict is not None:
                    return
            # The harness's own report about the Hub's server (`a-run-reaches-the-hub-without-mcp`
            # D1): Claude's `init`. Only for a run given the server -- one given none was never
            # tested, whatever its harness loads from elsewhere. A negative adds one status event
            # saying how this run reached the Hub (D12), worded for what it was told.
            events = list(parsed.events)
            if parsed.harness_mcp_status is not None and mcp_command:
                told = await _record_harness_report(run_id, parsed.harness_mcp_status)
                if parsed.harness_mcp_status in ("absent", "failed") and not plane_event_stored:
                    plane_event_stored = True
                    events.append(
                        status_event(
                            "plane_surface",
                            summary=plane_surface_summary(
                                parsed.harness_mcp_status, told, declared_mcp=declared_mcp
                            ),
                        )
                    )
            await _record_events(events)
            if parsed.usage is not None:
                if isinstance(parsed.usage.context_tokens, int):
                    last_context_tokens = parsed.usage.context_tokens
                usage_payload = parsed.usage.to_payload(agent)
                await _record_observation(
                    lambda db: record_context_usage(db, project_id, agent, usage_payload),
                    run_id=run_id,
                    what="a context-usage reading",
                )
            if parsed.accounting is not None:
                accounting_sample = (
                    parsed.accounting
                    if accounting_sample is None
                    else accounting_sample.merged(parsed.accounting)
                )
            if parsed.message_accounting is not None:
                message_id, own = parsed.message_accounting
                message_accounting[message_id] = own

        # F567: how the workspace was set up comes before anything the runner says.
        await _record_events(setup_events)

        while True:
            # On the stream readers' own threads (`blocking.read_stream`, D2): this read blocks
            # for the whole turn, and on the default executor it took a thread every
            # `asyncio.to_thread` in the Hub shares.
            chunk = await blocking.read_stream(pty.read)
            if not chunk:
                break
            buffer += chunk
            while "\n" in buffer:
                raw_line, buffer = buffer.split("\n", 1)
                await _flush_line(raw_line)
        if buffer.strip():
            await _flush_line(buffer)

        exit_code = await blocking.read_stream(pty.wait)

        if session_id:
            post_run_accounting = await loop.run_in_executor(
                None,
                lambda: transport.usage_from(session_id=session_id, env=env, model=model),
            )
            if post_run_accounting is not None:
                accounting_sample = (
                    post_run_accounting
                    if accounting_sample is None
                    else accounting_sample.merged(post_run_accounting)
                )

        # F1145: a turn killed before its runner's final report (BLAOP-6's 33-minute failed run)
        # recorded no tokens although every message it sent reported its own. Its messages' usage
        # stands in, unpriced; a final report, when one came, always wins.
        if message_accounting and (
            accounting_sample is None or accounting_sample.total_tokens is None
        ):
            from_messages = AccountingSample.summed(list(message_accounting.values()))
            if from_messages is not None:
                accounting_sample = (
                    from_messages
                    if accounting_sample is None
                    else accounting_sample.merged(from_messages)
                )

        remove_run_context_file(work_dir, agent, run_id)
        remove_run_calls_dir(work_dir, run_id)
        await _release_review_run_checkout(work_dir)
        snapshot_sha: Optional[str] = None
        if worktree is not None:
            # Task 5.3 needs real commits to compare branches with `git merge-tree` —
            # an agent's turn just ends with dirty files in its worktree otherwise, which
            # a conflict check has nothing to diff against. Best-effort: a git failure here
            # must not turn a completed/failed run into something worse than it already is.
            snapshot_sha = await _snapshot_turn(
                project_id=project_id, agent=agent, run_id=run_id, worktree=worktree
            )

        # A deliberate stop (task 3.7) also exits the read loop and reaches this same
        # point — force-terminating a process rarely yields exit code 0, so without this
        # check a stop would be misreported as "failed". Checked before the exit-code
        # branch below so a stop always wins regardless of what the process happened to
        # exit with.
        if binding_conflict is not None:
            final_status, lifecycle_event = "failed", "run_failed"
        elif run_id in _stop_requested:
            final_status, lifecycle_event = "stopped", "run_stopped"
        elif exit_code == 0:
            final_status, lifecycle_event = "completed", "run_completed"
        else:
            final_status, lifecycle_event = "failed", "run_failed"
        await _close_open_calls(
            open_calls,
            lambda event: _record_events([event]),
            final_status=final_status,
            run_id=run_id,
        )
        # Every line this run streamed is stored before anything reports it finished (D3).
        await flush_streamed(run_id)

        # The provider's refusal on usage grounds, when this run's recorded reading is one
        # (`a-spent-allowance-holds-the-queue`, D2 and D5). `held` is the hold that reading
        # establishes, whatever the run's status; `refusal` is set only for a failed run whose
        # input goes back uncounted.
        refusal: Optional[AllowanceRefusal] = None
        held: Optional[ProviderHold] = None
        async with async_session_factory() as db:
            run = await db.get(Run, run_id)
            if run is None:
                # Loud on purpose. This was a bare `if run:` with no `else`, so a finalize that
                # could not see its own row did nothing and said nothing: no exception, no log and
                # no `error` field, while the row stays `running` for good.
                # `turn_scheduler.schedule_agent` then refuses every later turn for the agent
                # (`turn_scheduler.py:37-43`) and `trigger_agent` answers 200/`queued` to each, so
                # the agent goes quietly deaf while every surface still reads "running". That is
                # the same unbounded outage the `except` handler below was widened to prevent,
                # reached by a second route — and a run that ends but cannot record that it ended
                # is a defect wherever it comes from, so it is reported rather than swallowed.
                logger.error(
                    "Run %s for %r finished (%s, exit %r) but its row was not visible to the "
                    "finalizing session, so the terminal status could not be recorded. The row "
                    "stays 'running' and the agent will queue every later turn.",
                    run_id,
                    agent,
                    final_status,
                    exit_code,
                )
            if run:
                run.status = final_status
                run.exit_code = exit_code
                if binding_conflict is not None:
                    run.error = binding_conflict
                run.ended_at = datetime.now(timezone.utc)
                # NULL when the turn changed nothing — `snapshot_worktree` commits only a dirty
                # tree. A checkpoint reads these to say what its conversation changed.
                run.snapshot_commit_sha = snapshot_sha
                await _carry_mid_turn_claim(
                    db,
                    project_id=project_id,
                    run=run,
                    agent=agent,
                    worktree=worktree,
                    repo_root=repo_root,
                )
                # Evidence this run recorded named the commit the turn *started* from, because the
                # work was still uncommitted then. The commit above is the one that holds it.
                await _restamp_evidence_footprints(
                    db,
                    project_id=project_id,
                    run_id=run_id,
                    worktree=worktree,
                    snapshot_sha=snapshot_sha,
                )
                # Compare this branch with its running siblings' off the request path
                # (`parallel-tasks-see-what-their-siblings-changed`, D3).
                sibling_awareness.schedule_turn_end_comparison(run_id)
                # A run that is over has stopped waiting on anything, so nothing it opened may
                # still read as answerable. In the same transaction as `ended_at`: the two facts
                # must not be separable by a reader.
                await expire_pending_for_run(db, run_id)
                run.runner_version = runner_version
                # F678: a resumed Claude turn reports its session's running totals; recorded as
                # the difference from the session's previous turn, subagents included.
                accounting_sample = await settle_claude_session_totals(
                    db,
                    accounting_sample,
                    project_id=project_id,
                    agent=agent,
                    session_id=run.session_id,
                    runner_version=runner_version,
                )
                usage = await record_turn_usage(
                    db,
                    run_id=run_id,
                    project_id=project_id,
                    agent=agent,
                    runner=runner,
                    sample=accounting_sample,
                    # F697: a stopped turn's interrupted call is in no CLI report; its input is at
                    # least the turn's last context reading. Kept only if unmeasured, so a runner
                    # whose stop still reports usage records no estimate.
                    estimated_input_tokens=(
                        last_context_tokens if final_status == "stopped" else None
                    ),
                )
                # Inside `if run`, deliberately (D2, D5): only a *recorded* reading holds the
                # queue, because the hold is derived from this row. A run whose row the finalizing
                # session could not see records nothing, so an uncounted requeue or a wake there
                # would describe a hold that does not exist.
                held = hold_for_reading(usage.allowance, usage.observed_at, run_id)
                recognised = allowance_refusal(usage.allowance)
                # And only a reset still ahead of the run's end. A `rejected` reading whose reset
                # has already passed states no wait with an end; uncounted, the hold's floor would
                # retry it once a minute for ever, never given up. Counted, the limits end it.
                if (
                    recognised is not None
                    and final_status == "failed"
                    and binding_conflict is None
                    and recognised.resets_at > run.ended_at
                ):
                    refusal = recognised
            # Outside the `if run` guard, and before the commit that closes this block. A run that
            # ended abnormally is carrying input nobody else will hand back, and the spawn-failure
            # branch above already reads this way — a run row that has vanished still has entries.
            # Until this existed, `return_run_entries` was reachable only from the two *pre-spawn*
            # `except` blocks, so a runtime that died once the turn was under way came back as a
            # failed status here and its entries stayed `delivered` at zero attempts: never
            # retried, never abandoned, never reported. A deliberate stop is `stopped`, not
            # `failed`, so it keeps its input.
            #
            # A binding conflict is excluded, and it is the one failure that has to be. It is
            # raised *after* the turn ran — the agent did the work and streamed its output — so the
            # input was processed rather than lost, and re-delivering it makes the agent redo a
            # completed turn. Worse, the retry would defeat the check it comes from: at
            # `RESUME_RETRY_LIMIT` the conversation gives up its provider session, so the third
            # attempt binds the very session id the conflict refused, and a misbehaving CLI
            # overwrites the binding this check exists to protect.
            #
            # Design D13, task A4.3: if this run's conversation belongs to a job's loop firing,
            # that firing is no longer "in progress" once the agent's own turn has ended, one
            # way or the other. A no-op for the common case of a run that was never a firing.
            #
            # Except a refusal (D10): its input is going back to the queue to be delivered at the
            # reset, so the firing has not failed. The run that finally delivers it flips the row,
            # whatever it ends as; flipped here, that run would find no `in_progress` row and the
            # history would read `failed` for an instruction that was carried out.
            if refusal is None:
                await finalize_job_run_for_conversation(db, conversation_id, final_status)
            returned = (
                await return_run_entries(
                    db,
                    run_id,
                    refusal=refusal,
                    retryable=False if signed_out else None,
                    failure_kind=CLAUDE_NOT_SIGNED_IN_KIND if signed_out else None,
                )
                if final_status == "failed" and binding_conflict is None
                else []
            )
            await db.commit()
            # A flow whose task this run was bound to fires now rather than at its tick: the
            # run's end is when its finished work becomes reviewable (`flow_advance`). Never raises.
            flow_advance.after_run(project_id, run_id)
            # A build retrospective its approval started waits for this run's end and cost.
            build_retrospective.after_run(project_id, run_id)
            # The run's work is committed now; a completed task it was bound to gets its checks
            # (approval-runs-the-projects-checks). Never raises, so it sits beside the wake.
            if await project_checks.configured_for(db, project_id):
                project_checks.after_run(project_id, run_id)
            # Finished work no build reviews finds its reviewer (FR-2 of
            # `a-hand-started-task-reaches-review-and-merge`). Never raises.
            review_on_completion.after_run(project_id, run_id)
            # The wake, immediately after the commit and above anything else that can raise (D5).
            # Everything below shares this `try`, whose failure tail skips the rest, and a wake
            # placed below it would be lost to any exception there until the next restart. For
            # any status: the hold is derived from the reading, so a `completed` run that ended
            # with a refusal holds the queue too, and without a wake nothing would come back.
            if held is not None:
                arm_allowance_wake(project_id, agent, held.hold_until, runner)
                held_payload = {
                    "agent": agent,
                    "run_id": run_id,
                    "hold_until": held.hold_until.isoformat(),
                    "resets_at": held.resets_at.isoformat(),
                    "limit_type": held.limit_type,
                    "entry_ids": list(returned),
                }
                await persist_event(
                    db, project_id, "queue_agent_held", held_payload, agent=agent, severity="warn"
                )
                await sse_manager.broadcast(project_id, "queue_agent_held", held_payload)
            # The run boundary. After the commit, so the check reads the run's final state, and
            # outside the `if run` block for the same reason — a missing run row is not a
            # divergence, and `evaluate_run_end` says so itself.
            #
            # Skipped when this run's input went back to the queue, exactly as
            # `run_reconciliation.py:59` skips it: the work is about to be handed to a new run that
            # will bind to the same task, so nothing has been dropped. The condition is on the
            # returned set rather than on `final_status` — a failed run whose entries were all
            # abandoned on this attempt has genuinely dropped its work and must still be evaluated.
            if not returned:
                await evaluate_run_end(run_id)
                # The author's handover (finding F43). Beside the divergence check because it is
                # the same boundary asking the mirrored question: that one is "did this run drop
                # the work", this one is "did it finish work somebody else now has to read". Both
                # runners reach it for the reason the divergence check does -- the boundary is
                # AgentWeave's, not either agent's. Not awaited: generation is a ~19s CLI spawn,
                # and it self-declines for anything that is not a flow agent handing over with
                # notes already recorded for its reviewer.
                consider_handover_from_run_end(run_id)
            await _report_abandoned_entries(db, project_id, agent, run_id)
            await _broadcast_run_lifecycle(
                db,
                project_id,
                lifecycle_event,
                agent=agent,
                run_id=run_id,
                conversation_id=conversation_id,
                session_id=session_id,
                exit_code=exit_code,
            )
            for entry_id in returned:
                payload = {"entry_id": entry_id, "agent": agent, "run_id": run_id}
                await persist_event(db, project_id, "queue_entry_queued", payload, agent=agent)
                await sse_manager.broadcast(project_id, "queue_entry_queued", payload)
            # Persisted *and* broadcast, through the one writer that does both. This was a bare
            # `sse_manager.broadcast`, so the line existed only for as long as the live stream did.
            #
            # Design D6, re-argued from measurement 2026-09-02. The row that satisfies the
            # client's `isSuccessCompletionEntry` today is written by a different producer — the
            # stream parser at `runner_parsing.py:356` — and only for a Claude-family runner that
            # announced a clean turn (`parse_claude_line` is selected at `:1867`;
            # `status_event("completed")` occurs exactly once in the Hub). So this line is the
            # only settled signal a **stopped, failed or binding-conflicted** run has ever had on
            # either runner, and the only one a **Codex** run has ever had for any outcome at all.
            # It also carries the exit code, which was otherwise unrecoverable the moment the
            # stream ended.
            #
            # The justification that used to sit here — that AgentOutputPanel's "Handoff" flow
            # scans the output stream for this line — is stale: that effect was deleted
            # (`AgentOutputPanel.tsx:148-151`). The consumer that matters is `lastRunSettled`
            # (`AgentTimeline.tsx:115`), and it reads the *persisted* row, so the shape below is
            # what has to be preserved. The key set is unchanged; only the id differs, because
            # `record_agent_output` mints `out-{short_id()}` and takes no override. Nothing in
            # `hub/ui/src` keys on the old deterministic `status-{run_id}`.
            #
            # `phase` stays "completed" even for a stopped/failed run — it means "the run has
            # ended", not "it succeeded" — and `AgentTimeline.tsx:430` returns null for it either
            # way. The row is durable rather than visible; the visible outcome is the terminal
            # label the timeline route's `runs` map carries.
            #
            # Through `_record_observation`, on its own session, like every streamed row (F359):
            # the terminal status is already committed, so a lock here must not throw the rest of
            # this block -- the title, the re-drain -- onto the failure path.
            await _record_observation(
                lambda status_db: record_agent_output(
                    status_db,
                    project_id,
                    agent,
                    content=f"Run {final_status} (exit {exit_code}).",
                    session_id=session_id,
                    conversation_id=conversation_id,
                    kind="status",
                    payload={"phase": "completed", "exit_code": exit_code},
                    run_id=run_id,
                    sequence=sequence + 1,
                ),
                run_id=run_id,
                what="the run's closing status row",
            )

        # After the response has landed, so the titler sees the exchange rather than the
        # opening line alone, and so nothing the operator is waiting on is delayed by it.
        await maybe_generate_title(project_id=project_id, conversation_id=conversation_id)

        # A turn ending with queued entries starts the next turn without waiting for
        # operator input. The scheduler itself applies the hop budget and drain cap.
        from ...turn_scheduler import redrain_queued_agents

        # Every agent with something queued, not just this one (F90).
        #
        # `schedule_agent(project_id, agent)` was here, and it is right for the ordinary case: a
        # turn that ended with its own entries queued starts the next one. It is not enough for a
        # hold that belongs to another agent. A task's checkout admits one writing turn at a time
        # (design D8), and the agent refused by that rule is refused *transiently* — the entry
        # keeps its delivery attempts, stays `queued`, and `turn_scheduler` says "the next tick
        # tries again". There is no tick. `redrain_queued_agents` is reachable from project open,
        # settings save and relocate, and from nowhere else, so the entry waited on an unrelated
        # operator action.
        #
        # Measured on 2026-08-28: `builder` held a task, `reviewer`'s turn on the same task was
        # parked, `builder` finished, and four minutes later every agent was idle with the entry
        # still `queued` at zero attempts and `waiting_reason: null`. A settings save delivered it
        # instantly.
        #
        # Project-scoped rather than "agents waiting on the task this run held", deliberately. The
        # invariant is that a run ending frees whatever it held, and the task checkout is only
        # today's instance of that; scoping to the task would be correct now and silently
        # incomplete for the next hold anyone adds. Cheap either way — the query returns only
        # agents that actually have something queued, and `schedule_agent` refuses a busy one.
        #
        # A superset of what it replaces rather than an addition to it: `schedule_agent` answers
        # "queue is empty" for an agent with nothing waiting, so re-draining covers this agent's
        # own entries too and calling both would schedule it twice.
        await redrain_queued_agents(project_id)
    except (Exception, asyncio.CancelledError) as exc:
        # Every step above this point is inside the same `try` and none of it is wrapped
        # individually — so an exception anywhere between the spawn succeeding and this turn's
        # own bookkeeping (title generation, the next-turn scheduler, ...) used to leave the
        # `Run` row exactly where the spawn-success commit put it: `status="running"`, forever.
        # `turn_scheduler.schedule_agent` refuses a new turn while one is `running`
        # (`turn_scheduler.py:37-43`), so the agent silently queued every future trigger instead
        # of running it — an unbounded outage with no error anywhere a human would see. Measured
        # live in CI (`test_a_conversation_whose_model_changed_attributes_usage_per_turn`,
        # 2026-08-17): `run_liveness.active_ptys` and `_background_runs` both empty — the task
        # had genuinely finished — while the `Run` row still read `running` with `error=None`,
        # which ruled out every regular `Exception` (an `except Exception` guard here, tried
        # first, changed nothing — same symptom, same `error=None` on the next CI run).
        # `CancelledError` is a `BaseException` in Python 3.8+, not an `Exception`, and nothing
        # in this codebase calls `.cancel()` on this task (`_stop_requested` is a cooperative
        # flag the read loop checks itself, not a cancellation) — but that only means no *known*
        # caller does; a test transport or event-loop teardown cancelling an orphaned background
        # task is exactly the kind of thing that would vanish from view rather than log
        # anything, since asyncio's own default handler does not warn on an unretrieved
        # `CancelledError` the way it does for everything else. Re-raised below, once the row is
        # marked, to preserve real cancellation semantics for anything that legitimately depends
        # on it propagating.
        _log_abnormal_run_end(exc, run_id=run_id, agent=agent, label="run")
        # F359: a run recorded as failed must not leave its agent running. Nothing reads the
        # process's output past this point, and the tail below releases the queue -- so a live
        # process here would go on writing into the same worktree as the next turn it frees.
        # Best-effort: the failure record matters more than confirming the kill.
        try:
            if pty.isalive():
                await asyncio.get_running_loop().run_in_executor(
                    None, lambda: pty.terminate(force=True)
                )
        except Exception:  # noqa: BLE001
            logger.exception("Could not terminate run %s's process after it failed", run_id)
        await _record_run_failure_tail(
            project_id=project_id,
            agent=agent,
            run_id=run_id,
            conversation_id=conversation_id,
            runner=runner,
            exc=exc,
        )
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        run_liveness.active_ptys.pop(run_id, None)
        _wake_decision_waiters(project_id, run_id)
        recorded_evidence = run_id in run_liveness.runs_that_recorded_evidence
        run_liveness.runs_that_recorded_evidence.discard(run_id)
        _stop_requested.discard(run_id)
        # Last, and after the two synchronous releases above, deliberately. This is the only
        # `await` in this block: a cancelled task raises `CancelledError` at its first await
        # point, and anything after it would be skipped — so nothing that must happen goes below
        # it. Every destination is already on the row; this only makes `calls` exact, and losing
        # it is what `OutsideWriteRecorder.flush` documents as safe to lose.
        await outside_writes.flush()
        if recorded_evidence:
            await _announce_run_end_to_open_views(project_id, run_id)


def _decision_timeout(env: Optional[Dict[str, str]]) -> int:
    """This run's permission wait, from the same environment variable the Claude path uses.

    Read from `env` rather than threaded as another parameter because the trigger already put it
    there for the MCP process, and one carrier for one setting means the two transports cannot
    drift apart. Anything unparseable or out of range falls back, matching `mcp_server`'s rule.
    """
    # Imported here, not at module scope: `.agents` imports this module back.
    from .agents import MAX_WAITING_SECONDS, MIN_WAITING_SECONDS

    raw = (env or {}).get("AW_DECISION_TIMEOUT")
    if not raw:
        return CODEX_OPERATOR_DECISION_TIMEOUT
    try:
        value = int(raw)
    except ValueError:
        return CODEX_OPERATOR_DECISION_TIMEOUT
    if MIN_WAITING_SECONDS <= value <= MAX_WAITING_SECONDS:
        return value
    return CODEX_OPERATOR_DECISION_TIMEOUT


async def _await_operator_permission(
    *,
    project_id: str,
    agent: str,
    run_id: str,
    method: str,
    subject: Dict[str, object],
    timeout_seconds: Optional[int] = None,
    label: Optional[str] = None,
    tool_input: Optional[Dict[str, object]] = None,
    workspace_verdict: Optional[Dict[str, object]] = None,
) -> bool:
    """Open a permission request for an RPC runner's approval and wait for the operator.

    `label` and `tool_input` are what the card shows. Every caller passes `label` — Codex's from
    `CodexAppServerTransport.permission_card_label` (design D9), Copilot's from its own request's
    `tool_name`, because Copilot's requests share one method and differ by kind
    (`a-copilot-agent-runs-over-acp` D8, *Operator posture*) — `method` is the fallback for a
    caller that cannot supply one.

    `workspace_verdict` is what "Workspace only" would decide, from the runner's own check, stored
    for the card as advice (`an-ask-me-card-says-what-workspace-only-would-decide`, D1/D5). It
    answers nothing.

    The Codex counterpart of `mcp_server._ask_operator`, and it holds the same line: a turn is
    suspended, not failed, while this waits, so the wait is bounded and running out denies.
    Codex is waiting on a JSON-RPC response the whole time.
    """
    request_id = f"perm-{short_id()}"
    # A command quoting the run's provider key is stored and broadcast with it scrubbed (slice 5
    # D7): the card, its label and the advice all describe the request's own input.
    tool_name = run_secrets.scrub(run_id, label or method)
    async with async_session_factory() as db:
        db.add(
            PermissionRequest(
                id=request_id,
                project_id=project_id,
                agent=agent,
                run_id=run_id,
                conversation_id=await conversation_id_for_run(db, run_id),
                tool_name=tool_name,
                tool_use_id="",
                tool_input=run_secrets.scrub(
                    run_id, dict(tool_input if tool_input is not None else subject)
                ),
                workspace_verdict=run_secrets.scrub(run_id, workspace_verdict),
                status="pending",
            )
        )
        await db.commit()
    await sse_manager.broadcast(
        project_id,
        "permission_requested",
        {
            "id": request_id,
            "agent": agent,
            "tool_name": tool_name,
            "run_id": run_id,
        },
    )

    wait_seconds = (
        timeout_seconds if timeout_seconds is not None else CODEX_OPERATOR_DECISION_TIMEOUT
    )
    deadline = asyncio.get_event_loop().time() + wait_seconds
    # The card is the operator's wait, not the turn going quiet, whichever runner asked: Codex
    # awaits it inline, Copilot inside its request handler (`a-long-command-...` FR-6).
    run_waits.begin(run_id, request_id, time.time() + wait_seconds)
    try:
        while asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(CODEX_OPERATOR_POLL_SECONDS)
            async with async_session_factory() as db:
                row = await db.get(PermissionRequest, request_id)
                status_now = row.status if row is not None else "denied"
            if status_now == "allowed":
                return True
            if status_now in ("denied", "expired"):
                # The bool cannot tell a Deny from nobody answering; the runner reads this (F784).
                subject["card_status"] = status_now
                return False
    finally:
        run_waits.end(run_id, request_id)

    async with async_session_factory() as db:
        row = await db.get(PermissionRequest, request_id)
        if row is not None and row.status == "pending":
            row.status = "expired"
            await db.commit()
    subject["card_status"] = "expired"
    return False


async def _run_task_and_build(run_id: str) -> Tuple[Optional[str], Optional[str]]:
    """The task *run_id* works and the build that task belongs to, each None when it has none."""
    try:
        async with async_session_factory() as db:
            run = await db.get(Run, run_id)
            task_id = run.task_id if run is not None else None
            task = await db.get(Task, task_id) if task_id else None
            return task_id, (task.build_id if task is not None else None)
    except Exception:  # the notice still names the agent without them
        logger.warning("reading run %s's task and build failed", run_id, exc_info=True)
        return None, None


@dataclass
class RpcCallbacks:
    """What the RPC executor hands a transport's `run_turn` (slice 1's `RpcCallbacks`, built
    here because slice 1 is not; `a-copilot-agent-runs-over-acp` task 7.1)."""

    on_event: Callable[[Any], Awaitable[None]]
    on_usage: Callable[[Any], Awaitable[None]]
    on_accounting: Callable[[Any], Awaitable[None]]
    on_session: Callable[[str], Awaitable[None]]
    #: Copilot's D7: the saved session named nothing that exists, so a new one is being started
    #: and the conversation's old binding may be replaced, the one exception to first-writer.
    on_session_missing: Callable[[str], Awaitable[None]]
    should_interrupt: Callable[[], bool]
    on_refusal: Callable[[str, Dict[str, Any]], Awaitable[None]]
    #: The run's quiet watch, handed on to the transport's turn loop (`quiet_turns`).
    quiet: Optional["quiet_turns.QuietWatch"] = None


@dataclass
class _CopilotTurn:
    """What `trigger_agent_directly` prepared for one Copilot turn (`a-copilot-agent-runs-over-acp`
    D4, D5, D18): the fields slice 1's `RpcTurnRequest` would carry, plus the home."""

    home: Path
    per_turn_context: str
    tool_surface_context: str
    stable_context: str
    control_overrides: Dict[str, str]
    told_access_path: str
    restrict_spec_writes: bool
    extra_flags: List[str]
    cli: Optional[str]
    pre_turn_events: List[Any]
    #: Both surfaces' notice, tool section and canonical context (D9), for `render_surface`.
    surfaces: Optional[Dict[str, Dict[str, str]]] = None
    #: `RpcTurnRequest.agent_config`: only the keys the turn reads (slice 5, finding 14).
    agent_config: Dict[str, Any] = field(default_factory=dict)
    #: OpenCode's: the run's finished environment pointed at the agent's home (`opencode_home`).
    #: None for Copilot, whose home is named by `COPILOT_HOME`.
    finish_env: Optional[Callable[[Dict[str, str]], Dict[str, str]]] = None
    #: Variables whose values are keys, scrubbed from everything the run records.
    secret_vars: Tuple[str, ...] = ()


async def _prepare_copilot_turn(
    *,
    project_id: str,
    agent: str,
    config: Dict[str, Any],
    model: Optional[str],
    control_overrides: Dict[str, str],
    rendered_context: Dict[str, Any],
    described_path: str,
    mcp_command: Optional[List[str]],
    runner_flags: List[str],
    restrict_spec_writes: bool,
) -> _CopilotTurn:
    """Resolve the executable and make the agent's home current, before any `Run` exists.

    Both refusals are `agent_wide` (D4, R3): an unwritable home or a missing executable stops every
    turn of this agent and nothing else, so the input is held and no delivery attempt counts
    against it. An unflagged refusal would withdraw the operator's message at the third attempt
    for a condition they repair outside the Hub. The home is rewritten here with this turn's
    model and effort (D4 (c)), so the agent file's frontmatter always equals the spawn flags.
    """
    from ...copilot_env import copilot_env_removal_sentence, copilot_guard_env
    from ...copilot_home import ensure_copilot_home
    from ...copilot_probe import resolve_copilot_executable
    from ...runner_events import diagnostic_event

    cli = config.get("cli")
    try:
        resolve_copilot_executable(str(cli) if cli else None)
    except FileNotFoundError as exc:
        raise TriggerAgentError(status.HTTP_409_CONFLICT, str(exc), agent_wide=True) from exc
    try:
        home = await asyncio.to_thread(
            ensure_copilot_home,
            project_id,
            agent,
            stable_context=rendered_context.get("stable") or "",
            model=model,
            effort=control_overrides.get("effort"),
            mcp_command=mcp_command,
        )
    except (OSError, ValueError) as exc:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            f"Could not write {agent}'s Copilot home: {exc}",
            agent_wide=True,
        ) from exc

    events: List[Any] = []
    _filtered, removed = copilot_guard_env({}, config.get("env_vars") or {})
    for name in removed:
        events.append(
            diagnostic_event(
                stream="copilot",
                severity="warning",
                summary=copilot_env_removal_sentence(name),
                code="copilot.permission_override_removed",
                facts={"name": name},
            )
        )
    if home.removed:
        events.append(
            diagnostic_event(
                stream="copilot",
                severity="warning",
                summary=(
                    "Removed from this agent's Copilot home, because AgentWeave did not write "
                    f"them and they could decide its permissions: {', '.join(home.removed)}."
                ),
                code="copilot.home_repaired",
                facts={"removed": list(home.removed)},
            )
        )
    agent_config: Dict[str, Any] = {
        # Read as `is True` (D9): a stored "true" or 1 is not the operator's choice.
        "copilot_github_mcp": config.get("copilot_github_mcp")
        is True
    }
    # D3: the profile's default window, which a conversation's own `context_tier` overrides.
    if config.get("copilot_context_window") in ("default", "long_context"):
        agent_config["copilot_context_window"] = config["copilot_context_window"]
    # D8a: the review agents the rendered bullet named, never the stored setting (a non-review
    # turn names none). Absent when empty: the turn reads only the keys it uses (finding 14).
    review_agents = rendered_context.get("copilot_review_agents") or []
    if review_agents:
        agent_config["review_agents"] = list(review_agents)
    return _CopilotTurn(
        home=home.path,
        per_turn_context=rendered_context.get("per_turn") or "",
        tool_surface_context=rendered_context.get("tool_surface") or "",
        stable_context=rendered_context.get("stable") or "",
        control_overrides=dict(control_overrides),
        told_access_path=described_path,
        restrict_spec_writes=restrict_spec_writes,
        extra_flags=list(runner_flags),
        cli=str(cli) if cli else None,
        pre_turn_events=events,
        agent_config=agent_config,
    )


async def _prepare_opencode_turn(
    *,
    project_id: str,
    agent: str,
    config: Dict[str, Any],
    control_overrides: Dict[str, str],
    rendered_context: Dict[str, Any],
    described_path: str,
    runner_flags: List[str],
    restrict_spec_writes: bool,
    repo_config: str,
) -> _CopilotTurn:
    """Make the agent's OpenCode home current for this turn, before any `Run` exists
    (`opencode-is-a-fourth-runner` D2, D4, D6): the Hub-written config with the agent's stable
    context as its `instructions`, and the user's sign-ins copied in. Both refusals are
    `agent_wide`, as Copilot's: OpenCode missing, or a home that cannot be written or filled, stops
    every turn of this agent and is repaired outside the Hub."""
    from ... import opencode_home
    from ...runner_events import diagnostic_event

    if not opencode_home.opencode_command() and not config.get("cli"):
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            "OpenCode isn't installed on this computer. Install OpenCode "
            f"{opencode_home.MIN_VERSION_TEXT} or newer from opencode.ai, then try again.",
            agent_wide=True,
        )
    providers = opencode_home.launch_providers(
        config.get("opencode_providers"), config.get("provider_config")
    )
    try:
        launch = await asyncio.to_thread(
            opencode_home.prepare_agent_launch,
            project_id,
            agent,
            base_env={},
            stable_context=rendered_context.get("stable") or "",
            repo_config=repo_config,
            providers=providers,
        )
    except (OSError, ValueError, opencode_home.OpenCodeError) as exc:
        raise TriggerAgentError(
            status.HTTP_409_CONFLICT,
            f"Could not prepare {agent}'s OpenCode home: {exc}",
            agent_wide=True,
        ) from exc

    events: List[Any] = []
    if launch.removed:
        events.append(
            diagnostic_event(
                stream="opencode",
                severity="warning",
                summary=(
                    "Removed from this agent's OpenCode home, because AgentWeave did not write "
                    "them and they could decide its permissions or tools: "
                    f"{', '.join(launch.removed)}."
                ),
                code="opencode.home_repaired",
                facts={"removed": list(launch.removed)},
            )
        )

    def _finish_env(env: Dict[str, str]) -> Dict[str, str]:
        return opencode_home.run_env(
            env, launch.home, config=launch.config, repo_config=repo_config, providers=providers
        )

    cli = config.get("cli")
    return _CopilotTurn(
        home=launch.home.path,
        per_turn_context=rendered_context.get("per_turn") or "",
        tool_surface_context=rendered_context.get("tool_surface") or "",
        stable_context=rendered_context.get("stable") or "",
        control_overrides=dict(control_overrides),
        told_access_path=described_path,
        restrict_spec_writes=restrict_spec_writes,
        extra_flags=list(runner_flags),
        cli=str(cli) if cli else None,
        pre_turn_events=events,
        finish_env=_finish_env,
        secret_vars=tuple(p.api_key_var for p in providers),
    )


async def _execute_copilot_run(
    *,
    transport: RpcTransport,
    project_id: str,
    agent: str,
    run_id: str,
    conversation_id: str,
    prompt: str,
    model: Optional[str],
    work_dir: Optional[str],
    known_session_id: Optional[str],
    yolo: bool,
    mcp_command: Optional[List[str]],
    env: Optional[Dict[str, str]],
    worktree: Optional[Path],
    turn: _CopilotTurn,
    repo_root: Optional[str] = None,
    permission_mode: Optional[str] = None,
    setup_events: Sequence[Any] = (),
    runner: str = "copilot",
) -> None:
    """A Copilot (or OpenCode, *runner*) turn over ACP, through *transport* (`CopilotAdapter`'s, so
    `copilot_acp.run_turn`) and the executor it shares with Codex. Only how the turn is started
    lives here (D18): Copilot's request carries the context `_prepare_copilot_turn` rendered, and
    its card carries the request's own input, which Codex's does not."""
    request = RpcTurnRequest(
        cli=turn.cli,
        cwd=work_dir,
        env=env,
        prompt=prompt,
        model=model,
        resume_session_id=known_session_id,
        yolo=yolo,
        mcp_command=mcp_command,
        config_overrides=None,
        permission_mode=permission_mode,
        workspace=work_dir,
        extra_flags=turn.extra_flags,
        restrict_spec_writes=turn.restrict_spec_writes,
        agent=agent,
        per_turn_context=turn.per_turn_context,
        tool_surface_context=turn.tool_surface_context,
        stable_context=turn.stable_context,
        control_overrides=turn.control_overrides,
        told_access_path=turn.told_access_path,
        agent_config=turn.agent_config,
    )

    async def _start_turn(cb: RpcCallbacks):
        return await transport.run_turn(
            request,
            TransportRpcCallbacks(
                on_event=cb.on_event,
                on_usage=cb.on_usage,
                on_accounting=cb.on_accounting,
                on_session=cb.on_session,
                on_session_missing=cb.on_session_missing,
                should_interrupt=cb.should_interrupt,
                on_refusal=cb.on_refusal,
                quiet=cb.quiet,
                # D1/D9: this run's own test, for a run given the server.
                on_mcp_status=(
                    (lambda status: _record_harness_report(run_id, status)) if mcp_command else None
                ),
                await_mcp_announce=(
                    (
                        lambda: mcp_announce.wait(
                            run_id,
                            mcp_announce.MCP_ANNOUNCE_WAIT_SECONDS,
                            should_interrupt=cb.should_interrupt,
                        )
                    )
                    if mcp_command
                    else None
                ),
                render_surface=make_render_surface(
                    run_id=run_id,
                    agent=agent,
                    work_dir=work_dir,
                    surfaces=turn.surfaces or {},
                    on_event=cb.on_event,
                ),
                request_approval=lambda method, subject: _await_operator_permission(
                    project_id=project_id,
                    agent=agent,
                    run_id=run_id,
                    method=method,
                    subject=subject,
                    timeout_seconds=_decision_timeout(env),
                    label=transport.permission_card_label(method, subject),
                    tool_input=subject.get("tool_input") or {},
                    # Worked out by the turn with Copilot's own Workspace-only judge (D5).
                    workspace_verdict=transport.workspace_verdict(method, subject, work_dir),
                ),
            ),
        )

    await _execute_rpc_run(
        runner=runner,
        # The transport the turn started on decides what its session is stored as (D2), so a
        # runner switched mid-turn still records this turn's session as the transport's that made
        # it.
        session_cli=transport.session_cli or runner,
        start_turn=_start_turn,
        refusal_label=transport.refusal_label,
        project_id=project_id,
        agent=agent,
        run_id=run_id,
        conversation_id=conversation_id,
        model=model,
        work_dir=work_dir,
        known_session_id=known_session_id,
        env=env,
        worktree=worktree,
        repo_root=repo_root,
        pre_turn_events=[*setup_events, *turn.pre_turn_events],
    )


async def _execute_rpc_run(
    adapter: Optional[RunnerAdapter] = None,
    transport: Optional[RpcTransport] = None,
    *,
    runner: Optional[str] = None,
    session_cli: Optional[str] = None,
    start_turn: Optional[Callable[[RpcCallbacks], Awaitable[Any]]] = None,
    refusal_label: Optional[Callable[[str, Dict[str, Any]], str]] = None,
    project_id: str,
    agent: str,
    run_id: str,
    conversation_id: str,
    cli: Optional[str] = None,
    prompt: Optional[str] = None,
    model: Optional[str] = None,
    work_dir: Optional[str] = None,
    known_session_id: Optional[str] = None,
    yolo: bool = False,
    mcp_command: Optional[List[str]] = None,
    env: Optional[Dict[str, str]] = None,
    worktree: Optional[Path] = None,
    repo_root: Optional[str] = None,
    permission_mode: Optional[str] = None,
    config_overrides: Optional[Dict[str, str]] = None,
    extra_flags: Optional[List[str]] = None,
    restrict_spec_writes: bool = False,
    pre_turn_events: Sequence[Any] = (),
    told_access_path: Optional[str] = None,
    developer_instructions: Optional[str] = None,
    surfaces: Optional[Dict[str, Dict[str, str]]] = None,
) -> None:
    """The executor every RPC transport shares (Codex `app-server`, Copilot ACP).

    The transport owns the process and the JSON-RPC exchange; *start_turn* starts one turn with
    the callbacks this function builds. Everything else -- the `Run` row, its `AgentOutput` rows,
    usage accounting, the refusal record, lifecycle broadcasts, the worktree snapshot and the
    run's end -- is the same whichever transport produced it (task 2.5's stated goal), so a
    Copilot run is indistinguishable downstream from a Codex one. `runner` names it wherever the
    record needs a runner, never a literal (`a-copilot-agent-runs-over-acp` D11/D18).

    *pre_turn_events* are recorded before the turn starts: notices the trigger decided about this
    turn's setup (Copilot's removed environment names, its repaired home), which belong in the
    run's own timeline rather than in a log.

    *repo_root* is `_execute_run`'s own parameter, passed straight through — see its docstring.

    *adapter*/*transport* (design D9) are the caller's alternative to passing *runner*/
    *start_turn*/*refusal_label* directly: given a real `RunnerAdapter` and its `RpcTransport`
    (Codex `app-server` today), this function builds the `RpcTurnRequest`/`RpcCallbacks` itself
    and drives `transport.run_turn`, so a caller with an adapter does not hand-build a closure
    that reimplements what the transport already knows how to do. `_execute_copilot_run` passes
    `runner`/`start_turn`/`refusal_label` instead, because a Copilot request carries the context
    `_prepare_copilot_turn` rendered and its card carries the request's input
    (`a-copilot-agent-runs-over-acp` D11/D18); its `start_turn` still drives its adapter's
    `transport.run_turn`. The two styles are mutually exclusive, never both given.
    """
    if adapter is not None and transport is not None:
        runner = adapter.name
        request = RpcTurnRequest(
            cli=cli,
            cwd=work_dir,
            env=env,
            prompt=prompt,
            model=model,
            resume_session_id=known_session_id,
            yolo=yolo,
            mcp_command=mcp_command,
            config_overrides=config_overrides,
            permission_mode=permission_mode,
            workspace=work_dir,
            # Declared gap (design D11): neither reaches an RPC transport yet, so a specification
            # turn keeps its write tools on this path (filed, task 6.2).
            extra_flags=extra_flags or [],
            restrict_spec_writes=restrict_spec_writes,
            # What this run was told (D12): the runner's own MCP failure message is worded for it.
            told_access_path=told_access_path,
            # F325: the canonical context; argv carries it on the stream transports.
            developer_instructions=developer_instructions,
            # D9: what a transport that tests itself is told, by surface (F1191).
            surfaces=surfaces,
        )
        # The harness's report about the Hub's server, recorded only for a run given it (D1).
        on_mcp_status = (
            (lambda status: _record_harness_report(run_id, status)) if mcp_command else None
        )

        async def _adapter_start_turn(cb: RpcCallbacks) -> Any:
            return await transport.run_turn(
                request,
                TransportRpcCallbacks(
                    on_event=cb.on_event,
                    on_usage=cb.on_usage,
                    on_accounting=cb.on_accounting,
                    on_session=cb.on_session,
                    should_interrupt=cb.should_interrupt,
                    on_refusal=cb.on_refusal,
                    on_mcp_status=on_mcp_status,
                    quiet=cb.quiet,
                    # D9: a transport that tests itself records and is told after its test.
                    render_surface=(
                        make_render_surface(
                            run_id=run_id,
                            agent=agent,
                            work_dir=work_dir,
                            surfaces=surfaces,
                            on_event=cb.on_event,
                        )
                        if surfaces is not None
                        else None
                    ),
                    request_approval=lambda method, subject: _await_operator_permission(
                        project_id=project_id,
                        agent=agent,
                        run_id=run_id,
                        method=method,
                        subject=subject,
                        timeout_seconds=_decision_timeout(env),
                        label=transport.permission_card_label(method, subject),
                        workspace_verdict=transport.workspace_verdict(method, subject, work_dir),
                    ),
                ),
            )

        def _adapter_refusal_label(method: str, subject: Dict[str, Any]) -> str:
            return transport.refusal_label(method, subject)

        start_turn = _adapter_start_turn
        refusal_label = _adapter_refusal_label

    assert runner is not None and start_turn is not None and refusal_label is not None
    if session_cli is None:
        session_cli = (transport.session_cli if transport is not None else None) or runner
    run_liveness.active_app_server_runs.add(run_id)
    # The run's quiet hour (`a-long-command-does-not-kill-a-codex-or-copilot-turn` FR-3): told
    # once, never acted on. Bound to the run's task and build when it has them, so the build shows it.
    quiet: Optional[quiet_turns.QuietWatch] = None
    # The same recorder `_execute_run` builds, for the same run-long reasons — this transport
    # never reaches `_flush_line`, so without its own instance and its own `note` call below the
    # change would cover two transports of three (task 4.3b).
    outside_writes = OutsideWriteRecorder(
        project_id=project_id,
        agent=agent,
        run_id=run_id,
        workspace_dir=work_dir,
        project_root=repo_root,
    )
    try:
        async with async_session_factory() as db:
            await _broadcast_run_lifecycle(
                db,
                project_id,
                "run_started",
                agent=agent,
                run_id=run_id,
                runner=runner,
                model=model,
            )

        # `_execute_run`'s counterpart, at the same point of the run: writes `[]` so that a clean
        # run on this transport is distinguishable from an unwatched one too.
        await outside_writes.watch()

        quiet_task_id, quiet_build_id = await _run_task_and_build(run_id)
        quiet = quiet_turns.QuietWatch(
            project_id=project_id,
            run_id=run_id,
            agent=agent,
            task_id=quiet_task_id,
            build_id=quiet_build_id,
        )

        session_id = known_session_id
        binding_conflict: Optional[str] = None
        accounting_sample: Optional[AccountingSample] = None
        sequence = 0

        async def _forget_missing_session(old_id: str) -> None:
            # Copilot's D7 exception to the first-writer rule: `session/load` answered -32002, so
            # the stored id names nothing that exists. Only that exact id is cleared, so the new
            # session binds through `_bind_session_id` as a first write. A binding that already
            # moved on is left alone and conflicts there, as any other would.
            nonlocal session_id
            async with async_session_factory() as db:
                conversation = await get_conversation_by_id(db, conversation_id)
                if conversation is not None and conversation.provider_session_id == old_id:
                    set_provider_session(conversation, None, None)
                    conversation.updated_at = datetime.now(timezone.utc)
                    await db.commit()
            if session_id == old_id:
                session_id = None

        async def _bind_session_id(thread_id: str) -> None:
            # Mirrors `_execute_run._flush_line`'s conversation-binding logic (same
            # conflict/first-writer rules), fired once per turn instead of once per line —
            # app-server hands the Hub its session identity up front, `exec` reveals it
            # mid-stream.
            nonlocal binding_conflict, session_id
            async with async_session_factory() as db:
                run = await db.get(Run, run_id)
                conversation = await get_conversation_by_id(db, conversation_id)
                if conversation is None:
                    binding_conflict = "Conversation disappeared during provider binding"
                elif conversation.provider_session_id is None:
                    set_provider_session(conversation, thread_id, session_cli)
                    conversation.updated_at = datetime.now(timezone.utc)
                    session_id = thread_id
                elif conversation.provider_session_id == thread_id:
                    if conversation.provider_session_cli is None:
                        # This CLI just named the session as its own: now it is known.
                        set_provider_session(conversation, thread_id, session_cli)
                    session_id = thread_id
                else:
                    binding_conflict = (
                        "Provider session binding conflict: "
                        f"expected {conversation.provider_session_id!r}, received {thread_id!r}"
                    )
                if run and binding_conflict is None:
                    run.session_id = session_id
                await db.commit()
                if binding_conflict is not None:
                    await persist_event(
                        db,
                        project_id,
                        "conversation_binding_conflict",
                        {
                            "agent": agent,
                            "run_id": run_id,
                            "conversation_id": conversation_id,
                            "error": binding_conflict,
                        },
                        agent=agent,
                        severity="warn",
                    )

        open_calls = OpenToolCalls()

        async def _on_event(event) -> None:
            nonlocal sequence
            open_calls.note(event)
            sequence += 1
            # F488: in the same synchronous step as `sequence`, so two interleaved calls scrub in
            # the timeline's order; bound to the write, so a retry never scrubs again.
            recorded = run_secrets.scrub_stream(run_id, event)
            # As `_execute_run`'s stream: shown at once, written in batches (D3).
            await _record_observation(
                lambda db, event=recorded, sequence=sequence: stream_agent_output(
                    project_id,
                    agent,
                    content=event.content,
                    session_id=session_id,
                    conversation_id=conversation_id,
                    kind=event.kind,
                    payload=event.payload,
                    run_id=run_id,
                    sequence=sequence,
                    db=db,
                    record=_record_streamed_line,
                    retry_delays=OBSERVATION_RETRY_DELAYS,
                ),
                run_id=run_id,
                what=f"output {sequence}",
            )
            # Task 4.3b — the same call `_flush_line` makes, on the same recorder class, in the
            # same position relative to the output row.
            await outside_writes.note(event)

        async def _on_usage(usage) -> None:
            usage_payload = usage.to_payload(agent)
            await _record_observation(
                lambda db: record_context_usage(db, project_id, agent, usage_payload),
                run_id=run_id,
                what="a context-usage reading",
            )

        async def _on_accounting(accounting) -> None:
            nonlocal accounting_sample
            accounting_sample = (
                accounting if accounting_sample is None else accounting_sample.merged(accounting)
            )

        async def _on_refusal(method: str, subject: Dict[str, Any]) -> None:
            """Record a refusal this runtime decided by itself.

            Claude's refusals reach the event log through `approve_tool_call`, which is a
            `--permission-prompt-tool` flag and therefore Claude-only. A Codex agent declined by
            its own sandbox produced nothing at all: not an event, not an SSE frame, not a line in
            the timeline. Found live -- a reviewing agent was refused permission to write its own
            review file and said so in prose, while the Hub's durable record showed a clean run.
            """
            reason = subject.get("reason") or ""
            # `paths` before `grantRoot`: a refused file change now names the files it wanted
            # (F107), and the root it asked to be granted is the coarser fallback for the case
            # where the turn never saw the item.
            # Copilot's subject carries the request's own input (`copilot_acp.permission_subject`).
            copilot_input = subject.get("tool_input")
            copilot_input = copilot_input if isinstance(copilot_input, dict) else {}
            detail = (
                subject.get("command")
                or subject.get("paths")
                or subject.get("grantRoot")
                or copilot_input.get("command")
                or copilot_input.get("fileName")
                or copilot_input.get("path")
                or copilot_input.get("url")
                or ""
            )
            # The refused command can quote the run's provider key, as a card's can (D7).
            label = run_secrets.scrub(run_id, refusal_label(method, subject))
            async with async_session_factory() as db:
                await persist_event(
                    db,
                    project_id=project_id,
                    event_type="permission_denied",
                    agent=agent,
                    data=run_secrets.scrub(
                        run_id,
                        {
                            "agent": agent,
                            "tool_name": label,
                            "reason": reason or (f"outside {agent}'s workspace" if detail else ""),
                            "detail": (
                                detail if isinstance(detail, str) else " ".join(map(str, detail))
                            ),
                            "run_id": run_id,
                            "decided_by": "runtime",
                        },
                    ),
                    severity="warn",
                )
            await sse_manager.broadcast(
                project_id,
                "permission_denied",
                {"agent": agent, "tool_name": label, "run_id": run_id},
            )

        for event in pre_turn_events:
            await _on_event(event)

        try:
            outcome = await start_turn(
                RpcCallbacks(
                    on_event=_on_event,
                    on_usage=_on_usage,
                    on_accounting=_on_accounting,
                    on_session=_bind_session_id,
                    on_session_missing=_forget_missing_session,
                    should_interrupt=lambda: run_id in _stop_requested,
                    on_refusal=_on_refusal,
                    quiet=quiet,
                )
            )
        except (FileNotFoundError, AppServerError, asyncio.TimeoutError, OSError) as exc:
            # Mirrors `_execute_run`'s own early-spawn-failure handling: nothing was ever
            # delivered to the agent, so returned queue entries go back to "queued" rather
            # than being recorded against a run that never really started.
            await flush_streamed(run_id)  # its pre-turn notices, before it reads as failed (D3)
            async with async_session_factory() as db:
                run = await db.get(Run, run_id)
                if run:
                    run.status = "failed"
                    run.error = run_secrets.scrub(run_id, str(exc) or type(exc).__name__)
                    run.ended_at = datetime.now(timezone.utc)
                    # See `_execute_run`'s spawn-failure branch.
                    await expire_pending_for_run(db, run_id)
                    await record_turn_usage(
                        db,
                        run_id=run_id,
                        project_id=project_id,
                        agent=agent,
                        runner=runner,
                        sample=None,
                    )
                # Design D13, task A4.3 — see `_execute_run`'s spawn-failure branch.
                await finalize_job_run_for_conversation(db, conversation_id, "failed")
                returned = await return_run_entries(db, run_id)
                await db.commit()
                await _report_abandoned_entries(db, project_id, agent, run_id)
                await _broadcast_run_lifecycle(
                    db,
                    project_id,
                    "run_failed",
                    agent=agent,
                    run_id=run_id,
                    **_transport_failure_fields(exc, conversation_id),
                )
                for entry_id in returned:
                    payload = {"entry_id": entry_id, "agent": agent, "run_id": run_id}
                    await persist_event(db, project_id, "queue_entry_queued", payload, agent=agent)
                    await sse_manager.broadcast(project_id, "queue_entry_queued", payload)
            # See `_execute_run`'s spawn-failure branch: this one `return`s too, so the entries it
            # hands back need the same push.
            from ...turn_scheduler import redrain_queued_agents

            # See `_execute_run`'s spawn-failure branch: a re-drain, unconditionally, so this
            # run's task checkout stops holding anyone back.
            await redrain_queued_agents(project_id)
            return

        remove_run_context_file(work_dir, agent, run_id)
        remove_run_calls_dir(work_dir, run_id)
        await _release_review_run_checkout(work_dir)
        snapshot_sha: Optional[str] = None
        if worktree is not None:
            # Same best-effort snapshot as `_execute_run` — a git failure here must not turn
            # a completed/failed run into something worse than it already is.
            snapshot_sha = await _snapshot_turn(
                project_id=project_id, agent=agent, run_id=run_id, worktree=worktree
            )

        # A deliberate stop reaches here as `TurnOutcome.status == "interrupted"` (run_turn's
        # own `should_interrupt` handling), the app-server equivalent of exec's
        # `run_id in _stop_requested` check — that same set is what `should_interrupt` above
        # polled to decide to send `turn/interrupt` in the first place.
        if binding_conflict is not None:
            final_status, lifecycle_event = "failed", "run_failed"
        elif outcome.status == "interrupted":
            final_status, lifecycle_event = "stopped", "run_stopped"
        elif outcome.status == "completed":
            final_status, lifecycle_event = "completed", "run_completed"
        else:
            final_status, lifecycle_event = "failed", "run_failed"
        # No process exit code exists for this transport; 0/1 keeps `Run.exit_code` and the
        # "Run {status} (exit {code})" status line meaningful to the same UI code that reads
        # them for the exec path (AgentOutputPanel's handoff-detection, see below).
        exit_code = 0 if final_status == "completed" else 1
        await _close_open_calls(open_calls, _on_event, final_status=final_status, run_id=run_id)
        # Every line this run streamed is stored before anything reports it finished (D3).
        await flush_streamed(run_id)

        # `_execute_run`'s refusal branch, which slice 1 left out of this executor
        # (`a-copilot-run-shows-its-credits` D8, task 5.3). Inert for Codex: no Codex sample
        # carries an allowance reading.
        refusal: Optional[AllowanceRefusal] = None
        held: Optional[ProviderHold] = None
        async with async_session_factory() as db:
            run = await db.get(Run, run_id)
            if run:
                run.status = final_status
                run.exit_code = exit_code
                if binding_conflict is not None:
                    run.error = binding_conflict
                elif outcome.error:
                    run.error = run_secrets.scrub(run_id, outcome.error)
                # The CLI version the transport read before the turn (the SDK's version gate,
                # FR-3); an outcome without one (Codex, ACP) leaves the column as it was.
                outcome_version = getattr(outcome, "runner_version", None)
                if isinstance(outcome_version, str) and outcome_version:
                    run.runner_version = outcome_version[:64]
                run.ended_at = datetime.now(timezone.utc)
                # NULL when the turn changed nothing — see `_execute_run`.
                run.snapshot_commit_sha = snapshot_sha
                await _carry_mid_turn_claim(
                    db,
                    project_id=project_id,
                    run=run,
                    agent=agent,
                    worktree=worktree,
                    repo_root=repo_root,
                )
                # See `_execute_run`.
                await _restamp_evidence_footprints(
                    db,
                    project_id=project_id,
                    run_id=run_id,
                    worktree=worktree,
                    snapshot_sha=snapshot_sha,
                )
                # Compare this branch with its running siblings' off the request path
                # (`parallel-tasks-see-what-their-siblings-changed`, D3).
                sibling_awareness.schedule_turn_end_comparison(run_id)
                # See `_execute_run`. A no-op on the Codex path's own approvals, which expire
                # themselves at their `asyncio.TimeoutError` — the guard is `status == "pending"`,
                # so arriving second changes nothing rather than double-writing.
                await expire_pending_for_run(db, run_id)
                # Copilot's credits are settled against the session's earlier runs here, in the
                # finalising session (D4). It acts only on a sample the Copilot ledger produced,
                # so this executor names no runner, and it never raises (D11).
                settled = await settle_copilot_credits(
                    db,
                    accounting_sample,
                    project_id=project_id,
                    agent=agent,
                    session_id=session_id,
                )
                # OpenCode's dollar estimate, settled the same way against the session's last
                # recorded cost (FR-12). It acts only on an OpenCode sample, and never raises.
                settled = await settle_opencode_cost(
                    db,
                    settled,
                    project_id=project_id,
                    agent=agent,
                    session_id=session_id,
                )
                usage = await record_turn_usage(
                    db,
                    run_id=run_id,
                    project_id=project_id,
                    agent=agent,
                    runner=runner,
                    sample=settled,
                )
                # As `_execute_run`: only a recorded reading holds, and only a failed run whose
                # reset is still ahead goes back uncounted.
                held = hold_for_reading(usage.allowance, usage.observed_at, run_id)
                recognised = allowance_refusal(usage.allowance)
                if (
                    recognised is not None
                    and final_status == "failed"
                    and binding_conflict is None
                    and recognised.resets_at > run.ended_at
                ):
                    refusal = recognised
            # See `_execute_run`. This is the path a killed app-server actually takes: `run_turn`
            # returns a failed `TurnOutcome` rather than raising, so the pre-spawn `except` above
            # never sees it. A stop arrives as `outcome.status == "interrupted"` → `stopped`, and
            # keeps its input. A binding conflict is excluded for the reason given there.
            #
            # See `_execute_run`'s identical call — design D13, task A4.3. Skipped under a
            # refusal for the reason given there: the firing is delivered at the reset.
            if refusal is None:
                await finalize_job_run_for_conversation(db, conversation_id, final_status)
            # F489: Copilot names a failure no retry can fix; Codex's outcome has no such field.
            returned = (
                await return_run_entries(
                    db,
                    run_id,
                    refusal=refusal,
                    retryable=getattr(outcome, "retryable", None),
                    failure_kind=getattr(outcome, "error_kind", None),
                )
                if final_status == "failed" and binding_conflict is None
                else []
            )
            await db.commit()
            # A flow whose task this run was bound to fires now rather than at its tick: the
            # run's end is when its finished work becomes reviewable (`flow_advance`). Never raises.
            flow_advance.after_run(project_id, run_id)
            # A build retrospective its approval started waits for this run's end and cost.
            build_retrospective.after_run(project_id, run_id)
            # The run's work is committed now; a completed task it was bound to gets its checks
            # (approval-runs-the-projects-checks). Never raises, so it sits beside the wake.
            if await project_checks.configured_for(db, project_id):
                project_checks.after_run(project_id, run_id)
            # Finished work no build reviews finds its reviewer (FR-2 of
            # `a-hand-started-task-reaches-review-and-merge`). Never raises.
            review_on_completion.after_run(project_id, run_id)
            # The wake, immediately after the commit, for the reason `_execute_run` gives.
            if held is not None:
                arm_allowance_wake(project_id, agent, held.hold_until, runner)
                held_payload = {
                    "agent": agent,
                    "run_id": run_id,
                    "hold_until": held.hold_until.isoformat(),
                    "resets_at": held.resets_at.isoformat(),
                    "limit_type": held.limit_type,
                    "entry_ids": list(returned),
                }
                await persist_event(
                    db, project_id, "queue_agent_held", held_payload, agent=agent, severity="warn"
                )
                await sse_manager.broadcast(project_id, "queue_agent_held", held_payload)
            # The run boundary, as in `_execute_run`. Both runners reach it, because the check sits
            # at a boundary AgentWeave owns rather than inside either agent. Skipped when the input
            # went back to the queue, for the reason given there.
            if not returned:
                await evaluate_run_end(run_id)
                # The author's handover (finding F43). Beside the divergence check because it is
                # the same boundary asking the mirrored question: that one is "did this run drop
                # the work", this one is "did it finish work somebody else now has to read". Both
                # runners reach it for the reason the divergence check does -- the boundary is
                # AgentWeave's, not either agent's. Not awaited: generation is a ~19s CLI spawn,
                # and it self-declines for anything that is not a flow agent handing over with
                # notes already recorded for its reviewer.
                consider_handover_from_run_end(run_id)
            await _report_abandoned_entries(db, project_id, agent, run_id)
            # `exit_code` above is the synthetic 0/1 this transport has to invent, because there is
            # no per-turn process status; `AgentOutputPanel.tsx` reads it to detect a handoff and
            # the status line derives from it, so its meaning is fixed. The runtime's own status
            # travels beside it under its own name — one death used to report two numbers with
            # nothing to say which was which. Omitted, not nulled, where there is nothing to say.
            await _broadcast_run_lifecycle(
                db,
                project_id,
                lifecycle_event,
                agent=agent,
                run_id=run_id,
                conversation_id=conversation_id,
                session_id=session_id,
                exit_code=exit_code,
                **_runtime_failure_fields(outcome, lifecycle_event),
                **_runtime_turn_fields(outcome),
            )
            for entry_id in returned:
                payload = {"entry_id": entry_id, "agent": agent, "run_id": run_id}
                await persist_event(db, project_id, "queue_entry_queued", payload, agent=agent)
                await sse_manager.broadcast(project_id, "queue_entry_queued", payload)
            # Persisted and broadcast through the same one writer as `_execute_run`'s identical
            # line, for the reason given there in full. This transport is where it matters most:
            # neither Codex transport emits a completion sentinel of its own
            # (`parse_codex_line`'s only `status_event` is "plan", `runner_parsing.py:574`; the
            # app-server's only one is "plan", `codex_appserver.py:544`), so before this a Codex
            # run had no settled signal for *any* outcome, a clean completion included.
            #
            # Through `_record_observation`, as `_execute_run`'s identical row is (F359, F555):
            # the terminal status is already committed, so a lock here must not throw the title
            # and the redrain after it onto the failure path.
            await _record_observation(
                lambda status_db: record_agent_output(
                    status_db,
                    project_id,
                    agent,
                    content=f"Run {final_status} (exit {exit_code}).",
                    session_id=session_id,
                    conversation_id=conversation_id,
                    kind="status",
                    payload={
                        "phase": "completed",
                        "exit_code": exit_code,
                        **_runtime_turn_fields(outcome),
                    },
                    run_id=run_id,
                    sequence=sequence + 1,
                ),
                run_id=run_id,
                what="the run's closing status row",
            )

        await maybe_generate_title(project_id=project_id, conversation_id=conversation_id)

        from ...turn_scheduler import redrain_queued_agents

        # See `_execute_run`: the same release, for the same reason.
        await redrain_queued_agents(project_id)
    except (Exception, asyncio.CancelledError) as exc:
        # This path had no `except` of its own until F286's requirement 2. `_execute_run` calls
        # this function *before* its own `try` (`:1824`), so anything raised here propagated out
        # of both and left the `Run` row exactly where the run-started commit put it:
        # `status="running"`, forever. `turn_scheduler.schedule_agent` then refuses every future
        # turn for that agent, which is the unbounded outage `_execute_run`'s handler was written
        # for -- the same wedge, on the transport that never got the fix. `CancelledError` is
        # caught and re-raised here for the reason that handler's comment block measures.
        #
        # `_runtime_failure_fields` is deliberately not reachable from here. It needs a
        # `TurnOutcome`, and `outcome` is unbound whenever the raise precedes `run_turn`
        # returning -- which is most of what this `except` exists to catch. The pre-spawn
        # `except` above uses `_transport_failure_fields` for exactly that reason, and so does
        # the shared tail.
        _log_abnormal_run_end(exc, run_id=run_id, agent=agent, label="app-server run")
        await _record_run_failure_tail(
            project_id=project_id,
            agent=agent,
            run_id=run_id,
            conversation_id=conversation_id,
            runner=runner,
            exc=exc,
        )
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        run_liveness.active_app_server_runs.discard(run_id)
        _wake_decision_waiters(project_id, run_id)
        # After the release and the wake, which nothing that could raise may precede. The turn
        # loop ends the quiet watch as the turn ends; this is for a turn that never reached its loop.
        if quiet is not None:
            quiet.end()
        run_waits.clear(run_id)
        recorded_evidence = run_id in run_liveness.runs_that_recorded_evidence
        run_liveness.runs_that_recorded_evidence.discard(run_id)
        _stop_requested.discard(run_id)
        # See `_execute_run`'s identical last line, including why it is last.
        await outside_writes.flush()
        if recorded_evidence:
            await _announce_run_end_to_open_views(project_id, run_id)


@router.get("/sessions/{agent}")
async def get_agent_sessions(
    agent: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Get unique session IDs for an agent from AgentOutput table.

    Returns sessions that the agent has generated output for, ordered by recency.
    Each session includes last_active (most recent output) and started_at (first output).
    """
    from sqlalchemy import func, select

    from ...db.models import AgentOutput

    project_id, _ = project
    await require_known_agent(session, project_id, agent)

    # Group by session_id to get first and last output timestamps per session
    q = (
        select(
            AgentOutput.session_id,
            func.max(AgentOutput.timestamp).label("last_active"),
            func.min(AgentOutput.timestamp).label("started_at"),
        )
        .where(
            AgentOutput.project_id == project_id,
            AgentOutput.agent == agent,
            AgentOutput.session_id.isnot(None),
        )
        .group_by(AgentOutput.session_id)
        .order_by(func.max(AgentOutput.timestamp).desc())
    )
    result = await session.execute(q)
    rows = result.all()

    # F189: the directory each session's turns actually ran in -- `Run.workspace_dir`, the value
    # handed to the process as its cwd (design D7) -- newest run first, so a session that moved
    # reports where it is now. This was a hardcoded `.agentweave/agents/<agent>-session.json`, the
    # shape of the deleted CLI session subsystem, which nothing writes; the Workspace section
    # rendered it as "where the agent's work actually happened". `None` for a session none of
    # whose runs recorded one (rows older than the column), which the UI already leaves blank.
    directories: Dict[str, str] = {}
    session_ids = [row.session_id for row in rows if row.session_id]
    if session_ids:
        run_rows = await session.execute(
            select(Run.session_id, Run.workspace_dir)
            .where(
                Run.project_id == project_id,
                Run.agent == agent,
                Run.session_id.in_(session_ids),
                Run.workspace_dir.isnot(None),
            )
            .order_by(Run.started_at.desc())
        )
        for session_id, workspace_dir in run_rows.all():
            directories.setdefault(session_id, workspace_dir)

    sessions = [
        {
            "id": row.session_id,
            "type": "agent",
            "path": directories.get(row.session_id),
            "last_active": row.last_active.isoformat() if row.last_active else None,
            "started_at": row.started_at.isoformat() if row.started_at else None,
        }
        for row in rows
        if row.session_id
    ]

    return {"sessions": sessions}
