"""The project's OpenCode sign-ins (`opencode-is-a-fourth-runner`, Contract, FR-2, FR-3, D6).

`GET /projects/{id}/opencode/sign-ins` answers where the project's OpenCode models come from,
computed now: whether OpenCode is installed at a version the Hub drives (`install`), the
`sources` (OpenCode's free models, the providers the user signed in to with OpenCode, the
providers set up here with whether the Hub's environment holds each one's variable), and the
`providers` OpenCode's own catalogue offers, each with the variable its key usually sits in.

`POST /projects/{id}/opencode/providers` sets one up by provider id and variable *name*;
`DELETE /projects/{id}/opencode/providers/{provider}` removes it. The key itself is never sent,
stored or returned: only the variable's name is, and a refusal never repeats a submitted value.
Removing a provider leaves the runners already set up with it as they are; each carries its own
`provider_config`.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Tuple

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from ... import opencode_home
from ...auth import get_project
from ...db.engine import get_session
from ...db.models import Project
from ...runner_provider import opencode_hub_provider_problem
from ...schemas.common import RequestModel

router = APIRouter(prefix="/opencode", tags=["opencode"])


class OpenCodeProviderIn(RequestModel):
    provider: Any = None
    api_key_var: Any = None


def _stored(project: Project) -> List[opencode_home.HubProvider]:
    return opencode_home.hub_providers(project.opencode_providers)


def _sign_ins(hub_set: List[opencode_home.HubProvider]) -> Dict[str, Any]:
    install = opencode_home.install_verdict()
    sources = opencode_home.signed_in_sources(hub_set)
    providers = [
        {"id": p["id"], "label": p["label"], "env_var": p["env_var"]}
        for p in opencode_home.catalogue_providers()
    ]
    return {
        "install": install,
        "sources": [source.as_dict() for source in sources],
        "providers": providers,
    }


async def _project(session: AsyncSession, project_id: str) -> Project:
    row = await session.get(Project, project_id)
    if row is None:  # `get_project` has already answered 404 for a missing project
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    return row


@router.get("/sign-ins")
async def get_sign_ins(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    row = await _project(session, project[0])
    # OpenCode is run to answer (its version, the user's sign-ins): off the event loop.
    return await asyncio.to_thread(_sign_ins, _stored(row))


@router.post("/providers")
async def add_provider(
    body: OpenCodeProviderIn,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    problem = opencode_hub_provider_problem(body.provider, body.api_key_var)
    if problem is not None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=problem)
    known = {p["id"] for p in await asyncio.to_thread(opencode_home.catalogue_providers)}
    if known and body.provider not in known:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "That provider is not in OpenCode's provider list. Choose one of the providers "
                "this route's sign-ins answer lists."
            ),
        )
    row = await _project(session, project[0])
    kept = [p for p in _stored(row) if p.provider != body.provider]
    kept.append(opencode_home.HubProvider(body.provider, body.api_key_var))
    row.opencode_providers = [{"provider": p.provider, "api_key_var": p.api_key_var} for p in kept]
    await session.commit()
    return await asyncio.to_thread(_sign_ins, kept)


@router.delete("/providers/{provider}")
async def remove_provider(
    provider: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    row = await _project(session, project[0])
    stored = _stored(row)
    kept = [p for p in stored if p.provider != provider]
    if len(kept) == len(stored):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No provider by that id is set up for this project.",
        )
    row.opencode_providers = [
        {"provider": p.provider, "api_key_var": p.api_key_var} for p in kept
    ] or None
    await session.commit()
    return await asyncio.to_thread(_sign_ins, kept)
