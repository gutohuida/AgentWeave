"""Runner endpoints — CRUD for reusable execution capability records.

See openspec/changes/runner-agent-charter-separation/specs/runner-registry/spec.md.
"""

from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import literal_column, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ... import binaries
from ...agent_pool import remove_runner_from_pools
from ...auth import get_project
from ...db.engine import get_session
from ...db.models import Agent, AgentPoolEntry, ManagerJob, Project, Runner
from ...launchability import probe_agent
from ...model_catalog import get_provider, undeclared_model_reason
from ...project_setup import publish_setup_changed
from ...runner_adapters import ADAPTERS
from ...runner_flag_rules import posture_flags_problem
from ...runner_provider import (
    has_provider,
    normalised_provider_config,
    provider_config_problem,
    provider_flags_problem,
    provider_model_problem,
    runner_probe_config,
)
from ...schemas.runners import (
    TRANSPORT_NOT_COPILOT,
    RunnerCreate,
    RunnerResponse,
    RunnerUpdate,
)
from ...utils import short_id

router = APIRouter(prefix="/runners", tags=["runners"])


async def _declared_models(session: AsyncSession, project_id: str, cli: str) -> Any:
    """The provider entry *cli*'s models are judged against in this project: the catalog's, or for
    OpenCode the catalog's plus the models of the providers the project set up through the Hub --
    the same list its model picker offers (`opencode-is-a-fourth-runner` D6)."""
    if cli == "opencode":
        from ...opencode_home import project_catalog

        project_row = await session.get(Project, project_id)
        entry = project_catalog(project_row.opencode_providers if project_row else None)
        if entry is not None:
            return entry
    return get_provider(cli)


def _reject_undeclared_model(
    cli: str, model: Optional[str], current: Optional[str] = None, entry: Any = None
) -> None:
    """Runner management offers catalog models, not free-typed text (runner-registry spec):
    a model is refused only when it is being newly *set* — an already-stored, unrecognised
    model (from before this catalog existed, or a future CLI release) is left alone.

    `current` is the model the runner already records, and passing it is what makes that
    second sentence true rather than accidentally true. It used to hold only because the
    free-text field dropped an untouched model from the request body; a picker's selected
    value *is* the stored model, so every save of a legacy runner carries it back here.
    Refusing that would make such a runner uneditable in every other respect as well
    (runner-registry: "A legacy runner can still be saved"). Moving it to a *different*
    undeclared model, and any undeclared model on create, stay refused.

    `entry` is `_declared_models`' answer for the runner's project; the catalog's when omitted.
    """
    if model is None or model == current:
        return
    provider_entry = entry if entry is not None else get_provider(cli)
    if provider_entry is None or provider_entry.model(model) is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=undeclared_model_reason(cli, model, provider_entry),
        )


def _refuse(problem: Optional[str]) -> None:
    if problem is not None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=problem)


def _checked_provider(
    cli: str, provider_config: Any, model: Optional[str], flags: Optional[List[str]]
) -> dict:
    """A submitted provider, judged with the model and flags the runner will be left with.

    Design D7: the provider's model is sent to its API as is, so it must be a Claude API model id
    (never an alias, never null), and no `--model` in `flags` may override it. An OpenCode
    runner's must be one of its provider's, `<provider>/<model>` (`opencode-is-a-fourth-runner`,
    D6).
    """
    _refuse(provider_config_problem(cli, provider_config))
    _refuse(provider_model_problem(model, provider_config))
    _refuse(provider_flags_problem(flags))
    return normalised_provider_config(provider_config)


@router.post("", response_model=RunnerResponse, status_code=status.HTTP_201_CREATED)
async def create_runner(
    body: RunnerCreate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    binaries.forget()  # D4: which CLIs exist is looked up again when runners change
    # F599: refused before anything else is judged, so the answer names the flag.
    _refuse(posture_flags_problem(body.cli, body.flags))
    provider_config = None
    if body.provider_config is not None:
        provider_config = _checked_provider(body.cli, body.provider_config, body.model, body.flags)
    else:
        _reject_undeclared_model(
            body.cli, body.model, entry=await _declared_models(session, project_id, body.cli)
        )
    runner = Runner(
        id=f"runner-{short_id()}",
        project_id=project_id,
        name=body.name,
        cli=body.cli,
        model=body.model,
        flags=body.flags,
        provider_config=provider_config,
        transport=body.transport,
    )
    session.add(runner)
    try:
        await session.commit()
    except IntegrityError as e:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Runner with that ID already exists"
        ) from e
    await session.refresh(runner)
    return runner


@router.get("", response_model=List[RunnerResponse])
async def list_runners(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    # `runners` has a String primary key, so it is a rowid table: the rowid breaks a created_at
    # tie in insert order (F177).
    result = await session.execute(
        select(Runner)
        .where(Runner.project_id == project_id)
        .order_by(Runner.created_at, literal_column("runners.rowid"))
    )
    return result.scalars().all()


@router.get("/launchability")
async def list_runner_launchability(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    result = await session.execute(select(Runner).where(Runner.project_id == project_id))
    project_row = await session.get(Project, project_id)
    return {
        "runners": {
            runner.id: probe_agent(runner.name, runner_probe_config(runner, project_row))
            for runner in result.scalars().all()
        }
    }


@router.get("/launchability-by-provider")
async def list_provider_launchability(
    project: Tuple[str, str] = Depends(get_project),
):
    """Launchability per catalog provider, independent of whether a runner row exists yet.

    Backs agent creation by provider and model (2026-08-04-hub-model-control-and-provisioning
    design.md): the operator must see a provider's launchability *before* choosing a model, and
    no runner exists yet to probe at that point.
    """
    del project
    # `ADAPTERS` is `RUNNER_CLIS`, in its order (design D2; `CopilotAdapter` closed F471/F475), so
    # every runner a `Runner` row can name is listed here.
    return {"providers": {cli: probe_agent(cli, {"runner": cli}) for cli in ADAPTERS}}


@router.get("/{runner_id}", response_model=RunnerResponse)
async def get_runner(
    runner_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    runner = await session.get(Runner, runner_id)
    if runner is None or runner.project_id != project_id:
        raise HTTPException(status_code=404, detail="Runner not found")
    return runner


@router.patch("/{runner_id}", response_model=RunnerResponse)
async def update_runner(
    runner_id: str,
    body: RunnerUpdate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Change a runner: validated, written, committed, then followed up, each step its own function
    so a settings proposal's Apply runs the same ones
    (`agents-propose-settings-changes-the-operator-edits-and-applies`, D3)."""
    project_id, _ = project
    binaries.forget()  # D4: which CLIs exist is looked up again when runners change
    runner = await session.get(Runner, runner_id)
    if runner is None or runner.project_id != project_id:
        raise HTTPException(status_code=404, detail="Runner not found")
    change = await validate_runner_update(session, project_id, runner, body)
    write_runner_update(runner, change)
    await session.commit()
    await session.refresh(runner)
    await after_runner_update_commit(project_id)
    return runner


@dataclass
class RunnerChange:
    """A runner change `validate_runner_update` accepted: the body, and the provider it leaves."""

    body: RunnerUpdate
    provider_config: Any


async def validate_runner_update(
    session: AsyncSession, project_id: str, runner: Runner, body: RunnerUpdate
) -> RunnerChange:
    """Judge *body* against *runner*: raises `HTTPException` with the Runners screen's refusal,
    having written nothing."""
    model_sent = "model" in body.model_fields_set
    model = body.model if model_sent else runner.model
    flags = body.flags if body.flags is not None else runner.flags
    provider_sent = "provider_config" in body.model_fields_set and (
        body.provider_config is not None or has_provider(runner.provider_config)
    )
    # Every check runs before any attribute is assigned, so a refusal stores nothing.
    if provider_sent and body.provider_config is not None:
        # Adding or replacing a provider changes which catalog the *stored* model must come from,
        # so the pair it leaves behind is judged as on create, with no legacy exemption (D7, R3).
        provider_config = _checked_provider(runner.cli, body.provider_config, model, flags)
    elif provider_sent:
        # Removing it: the model left behind must be the CLI's own again, or null.
        try:
            _reject_undeclared_model(
                runner.cli, model, entry=await _declared_models(session, project_id, runner.cli)
            )
        except HTTPException as exc:
            exc.detail = (
                f"Without its model provider this runner runs on {runner.cli}'s own models, so "
                f"choose one of them (or none) in the same change. {exc.detail}"
            )
            raise
        provider_config = None
    elif has_provider(runner.provider_config):
        provider_config = runner.provider_config
        if model_sent:
            _refuse(provider_model_problem(model, runner.provider_config))
        if body.flags is not None:
            _refuse(provider_flags_problem(flags))
    else:
        provider_config = runner.provider_config
        # `model` is gated on whether the field was *sent*, not on whether it is non-None:
        # a picker's unset option sends an explicit `null` to mean "the provider's default",
        # and Pydantic gives that the same value as an absent key. `name` and `flags` keep
        # the `is not None` gate deliberately — design.md, "The fix distinguishes absent from
        # explicit-null ... for `model` only".
        if model_sent:
            _reject_undeclared_model(
                runner.cli,
                body.model,
                current=runner.model,
                entry=await _declared_models(session, project_id, runner.cli),
            )

    transport_sent = "transport" in body.model_fields_set
    if transport_sent and body.transport is not None and runner.cli != "copilot":
        # D1: a 422, as on create, where the schema can see the CLI.
        raise HTTPException(status_code=422, detail=TRANSPORT_NOT_COPILOT)

    if body.flags is not None:
        # F599. Only flags this request sends: a runner already storing one stays editable in
        # every other respect -- it is refused at launch until its flags are fixed (D2).
        _refuse(posture_flags_problem(runner.cli, body.flags))

    return RunnerChange(body=body, provider_config=provider_config)


def write_runner_update(runner: Runner, change: RunnerChange) -> None:
    """Write a validated change to *runner*, without committing."""
    if change.body.name is not None:
        runner.name = change.body.name
    if "model" in change.body.model_fields_set:
        runner.model = change.body.model
    if change.body.flags is not None:
        runner.flags = change.body.flags
    runner.provider_config = change.provider_config
    if "transport" in change.body.model_fields_set:
        # Changing it drops every conversation's session made on the other transport at that
        # conversation's next turn (D2, `foreign_session_cli`); a turn already running finishes
        # on the transport it started on.
        runner.transport = change.body.transport


async def after_runner_update_commit(project_id: str) -> None:
    """A new model or provider changes whether the agents bound to it can run (their set-up
    items)."""
    await publish_setup_changed(project_id)


@router.delete("/{runner_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_runner(
    runner_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    binaries.forget()  # D4: which CLIs exist is looked up again when runners change
    runner = await session.get(Runner, runner_id)
    if runner is None or runner.project_id != project_id:
        raise HTTPException(status_code=404, detail="Runner not found")

    bound = await session.execute(
        select(Agent.name, Agent.lifecycle).where(
            Agent.project_id == project_id, Agent.runner_id == runner_id
        )
    )
    bound_rows = bound.all()
    open_names = [name for name, lifecycle in bound_rows if lifecycle != "archived"]
    # A runner an open agent's pool holds is bound to it too, default or not: deleting it would
    # take an entry out of a pool the operator chose, and a task chosen on it would fall back.
    pooled = await session.execute(
        select(Agent.name)
        .join(AgentPoolEntry, AgentPoolEntry.agent_id == Agent.id)
        .where(
            AgentPoolEntry.project_id == project_id,
            AgentPoolEntry.runner_id == runner_id,
            Agent.lifecycle != "archived",
        )
    )
    open_names = sorted(set(open_names) | set(pooled.scalars().all()))
    # F589/F595: agents are not the only holders. A manager job's runner and the project's checkpoint
    # runner are bare ids with no foreign key, so deleting the runner left them dangling: the job
    # silently did nothing, and every later settings save answered 400 on the stale id.
    job_names = (
        (
            await session.execute(
                select(ManagerJob.job).where(
                    ManagerJob.project_id == project_id, ManagerJob.runner_id == runner_id
                )
            )
        )
        .scalars()
        .all()
    )
    checkpoint_holder = (
        await session.execute(
            select(Project.id).where(
                Project.id == project_id, Project.checkpoint_runner_id == runner_id
            )
        )
    ).scalar_one_or_none()
    holders = []
    if open_names:
        holders.append(f"agent(s): {', '.join(open_names)}")
    if job_names:
        holders.append(f"background job(s): {', '.join(sorted(job_names))}")
    if checkpoint_holder is not None:
        holders.append("the project's checkpoint runner setting")
    if holders:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Runner is bound to {'; '.join(holders)}. Unbind before deleting.",
        )

    # An archived agent runs nothing, so its binding only kept the runner undeletable (F532). The
    # agent and its history stay; it just no longer names a runner (`agent_lifecycle`: agents are
    # archived, never deleted).
    # Archived agents' pools lose the entry; a pool that loses its default promotes its next one.
    await remove_runner_from_pools(session, project_id, runner_id)
    if bound_rows:
        await session.execute(
            update(Agent)
            .where(
                Agent.project_id == project_id,
                Agent.runner_id == runner_id,
                Agent.lifecycle == "archived",
            )
            .values(runner_id=None)
        )

    await session.delete(runner)
    await session.commit()
    return None
