"""GET /api/v1/model-catalog — the provider/model/control descriptors, read-only.

Not project-scoped (see model_catalog.py's module docstring and design.md): the catalog is
static and identical for every project, so this only requires operator authentication, the same
as the project-listing endpoint.
"""

from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ...auth import get_operator
from ...db.engine import get_session
from ...db.models import OperatorCredential, Project
from ...model_catalog import catalog_source, opencode_provider_with, providers
from ...schemas.model_catalog import ModelCatalogResponse, ProviderDescriptorResponse

router = APIRouter(tags=["model-catalog"])


@router.get("/model-catalog", response_model=ModelCatalogResponse)
async def get_model_catalog(
    project_id: Optional[str] = Query(None),
    operator: OperatorCredential = Depends(get_operator),
    session: AsyncSession = Depends(get_session),
):
    """With `project_id`, OpenCode's models also include those of the providers that project set
    up through the Hub (`opencode-is-a-fourth-runner` D6); the rest is the same for every project.
    """
    del operator
    listed = providers()
    if project_id is not None:
        from ...opencode_home import catalogue_providers, hub_providers

        project = await session.get(Project, project_id)
        hub_set = hub_providers(project.opencode_providers if project is not None else None)
        if hub_set:
            labels = {p["id"]: p["label"] for p in catalogue_providers()}
            opencode = opencode_provider_with(
                [(p.provider, labels.get(p.provider, p.provider)) for p in hub_set]
            )
            listed = [opencode if p.provider == "opencode" else p for p in listed]
    return ModelCatalogResponse(
        providers=[
            ProviderDescriptorResponse.from_descriptor(p, source=catalog_source(p.provider))
            for p in listed
        ]
    )
