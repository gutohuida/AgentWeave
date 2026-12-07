"""Vault endpoints -- the project's knowledge vault, as the operator fills and reads it.

`a-vault-the-operator-fills-with-text-and-agents-can-read`: the two settings, uploading a text
source, the map, and reading one entry. The records are files (`hub/hub/vault.py`); agents read the
same map and entries through `agent_actions.py`, and nothing an agent can call writes here.

`the-manager-distils-vault-sources-into-cited-facts`: an upload is distilled into facts after it
is answered, when the job is on, and the distil route runs that again for one source.

`images-and-pdfs-are-vault-sources-too`: a PDF or image is uploaded as a raw body (`/files`) and
its bytes are served back (`/sources/{id}/file`).

`sources-that-disagree-are-pointed-out`: an upload may say when it was said (`dated`), the
contradictions the distillation's check recorded are listed, and the operator resolves one.

`a-working-agent-tells-the-manager-an-entry-is-wrong`: the reports agents filed (through
`agent_actions.py`, the one agent route that writes to the vault) are listed, and the operator
closes one the manager referred.

`a-requirement-is-checked-against-what-the-vault-recorded`: a spec document's warnings from the
vault (`vault_spec_check.py`), and checking a document again now.

`lessons-are-items-with-a-trigger-scope-and-life-cycle` (FR-10): the operator lists the lesson items
by state and retires one with a reason (`lessons.py` makes the change).

`every-turn-carries-a-small-vault-index` (Contract): the operator reads the index every turn
carries, pins and unpins a promoted lesson, keeps one out and lets it back in, and chooses the
index size (`vault_pins.py`). An agent run's credential is refused with 403 on these routes.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    Security,
    status,
)
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ... import (
    distillation,
    lessons,
    project_workspace,
    spec_lifecycle,
    vault,
    vault_access,
    vault_intake,
    vault_pins,
    vault_reports,
    vault_spec_check,
)
from ...agent_auth import _RUN_TOKEN_PREFIX
from ...auth import bearer_scheme, get_project
from ...db.engine import get_session
from ...spec_manifest import SpecPathError, validate_spec_path

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/vault", tags=["vault"])


class SettingsUpdate(BaseModel):
    private_location: Optional[str] = Field(default=None, max_length=1024)
    default_visibility: Optional[str] = Field(default=None, max_length=16)
    # Any JSON value, so a number or a wrong word reaches `vault_pins.set_size`'s own refusal.
    index_size: Optional[Any] = None

    model_config = {"extra": "forbid"}


class SourceUpload(BaseModel):
    name: str = Field(max_length=1000)
    type: str = Field(max_length=64)
    content: str
    visibility: Optional[str] = Field(default=None, max_length=16)
    # YYYY-MM-DD, checked by the vault so a wrong format answers 400 with the reason.
    dated: Optional[str] = Field(default=None, max_length=64)

    model_config = {"extra": "forbid"}


class Resolution(BaseModel):
    stands: Optional[str] = Field(max_length=64)  # required; null means neither fact stands
    note: str = Field(max_length=4000)

    model_config = {"extra": "forbid"}


class LessonRetire(BaseModel):
    reason: str = Field(max_length=4000)

    model_config = {"extra": "forbid"}


class IndexEntry(BaseModel):
    entry_id: str = Field(max_length=64)

    model_config = {"extra": "forbid"}


class IndexSize(BaseModel):
    # Any JSON value, so `5` is refused as `index_size_invalid` rather than as a type error.
    size: Any = None

    model_config = {"extra": "forbid"}


class ReportClose(BaseModel):
    note: str = Field(max_length=4000)

    model_config = {"extra": "forbid"}


async def project_root(session: AsyncSession, project_id: str) -> Path:
    try:
        workspace = await project_workspace.resolve_project_workspace(session, project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": f"Project workspace is unavailable: {exc}",
                "code": exc.code,
                "directory_state": exc.directory_state,
            },
        ) from exc
    return workspace.root


async def roots(session: AsyncSession, project_id: str) -> Tuple[Path, Path]:
    """The project's directory and its effective private location."""
    root = await project_root(session, project_id)
    settings = await vault.get_settings(session, project_id)
    return root, Path(settings["effective_private_location"])


def _refused(exc: vault.VaultError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


async def read_map(session: AsyncSession, project_id: str) -> Dict[str, Any]:
    root, private = await roots(session, project_id)
    entries = await asyncio.to_thread(vault.build_map, root, private)
    counts = await vault_access.counts_for(session, project_id)
    readers = await vault_access.readers_for(session, project_id)
    return {"entries": vault_access.shape(entries, counts, readers)}


async def read_one(
    session: AsyncSession, project_id: str, entry_id: str, offset: int
) -> Dict[str, Any]:
    root, private = await roots(session, project_id)
    entry = await asyncio.to_thread(vault.read_entry, root, private, entry_id, offset)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No entry '{entry_id}'")
    word = vault.unread_word(entry)
    if word is not None:
        try:
            entry["note"] = await distillation.unread_note(project_id, entry_id, word)
        except Exception:  # noqa: BLE001 -- a note that cannot be refined keeps the general one
            logger.warning("could not say why %s is unread", entry_id, exc_info=True)
    counts = await vault_access.counts_for(session, project_id)
    readers = await vault_access.readers_for(session, project_id)
    return vault_access.annotate(entry, counts.get(entry_id), readers.get(entry_id))


@router.get("/settings")
async def get_vault_settings(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    listed = await vault.get_settings(session, project[0])
    return {**listed, "index_sizes": vault_pins.size_choices()}


@router.put("/settings")
async def put_vault_settings(
    body: SettingsUpdate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    project_id = project[0]
    root = await project_root(session, project_id)
    fields = body.model_dump(exclude_unset=True)
    size = fields.pop("index_size", None)
    try:
        if "index_size" in body.model_fields_set:
            current = await vault.get_settings(session, project_id)
            await vault_pins.set_size(
                session, project_id, root, Path(current["effective_private_location"]), size
            )
        listed = await vault.set_settings(session, project_id, root, fields)
    except vault_pins.IndexRefused as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    except vault.VaultError as exc:
        await session.rollback()
        raise _refused(exc) from exc
    await session.commit()
    return {**listed, "index_sizes": vault_pins.size_choices()}


@router.post("/sources", status_code=status.HTTP_201_CREATED)
async def upload_vault_source(
    body: SourceUpload,
    background: BackgroundTasks,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    project_id = project[0]
    root, private = await roots(session, project_id)
    visibility = body.visibility
    if visibility is None:
        visibility = (await vault.get_settings(session, project_id))["default_visibility"]
    try:
        entry = await asyncio.to_thread(
            vault.add_source,
            root,
            private,
            name=body.name,
            type=body.type,
            content=body.content,
            visibility=visibility,
            dated=body.dated,
        )
    except vault.VaultError as exc:
        raise _refused(exc) from exc
    # After the answer is sent; a no-op when the job is off or has no runner.
    return _distil_after_upload(background, project_id, entry)


def _distil_after_upload(
    background: BackgroundTasks, project_id: str, entry: Dict[str, Any]
) -> Dict[str, Any]:
    """Queue an upload's own distillation, or say in the answer why there is none (F735: a
    decision source is never distilled, and the upload used to answer as if it would be)."""
    if entry.get("type") == vault.DECISION:
        return {**entry, "note": distillation.DECISION_NOT_DISTILLED}
    background.add_task(
        distillation.distil_in_background,
        project_id,
        entry["id"],
        trigger=distillation.UPLOADED,
    )
    return entry


@router.post("/files", status_code=status.HTTP_201_CREATED)
async def upload_vault_file(
    request: Request,
    background: BackgroundTasks,
    name: str = Query(default=""),
    type: str = Query(default=""),  # noqa: A002 -- the field's own name
    visibility: Optional[str] = Query(default=None),
    dated: Optional[str] = Query(default=None),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Store a PDF or an image sent as the raw request body, its fields in the query. 415 for
    another Content-Type, 400 for bytes that are not that type or fields a text upload would
    refuse, 413 above 10 MiB (the size cap is lifted for this route alone, in `main.py`)."""
    project_id = project[0]
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type not in vault.FILE_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"A file source is one of {', '.join(vault.FILE_TYPES)}, not {media_type!r}.",
        )
    data = await request.body()
    root, private = await roots(session, project_id)
    if visibility is None:
        visibility = (await vault.get_settings(session, project_id))["default_visibility"]
    try:
        entry = await asyncio.to_thread(
            vault.add_file,
            root,
            private,
            name=name,
            type=type,
            media_type=media_type,
            data=data,
            visibility=visibility,
            dated=dated,
        )
    except vault.VaultError as exc:
        raise _refused(exc) from exc
    return _distil_after_upload(background, project_id, entry)


class TextEdit(BaseModel):
    """The operator's edit: the whole new text, and the version of the text it was made from."""

    content: str
    version: str = Field(max_length=128)

    model_config = {"extra": "forbid"}


async def after_change(
    project_id: str, root: Path, private: Path, entry: Dict[str, Any], *, reads_files: bool
) -> Dict[str, Any]:
    """What a change answers: the source, its new version, and what becomes of its facts. With the
    distillation job on, the source is distilled again in the background and the answer waits for
    no model; otherwise the facts are stale, and the answer says what to enable (FR-7, FR-9)."""
    source_id = entry["id"]
    answer = {
        **entry,
        "version": await asyncio.to_thread(vault.source_version, root, private, source_id),
    }
    if entry.get("type") == vault.DECISION:
        return {**answer, "stale": False, "note": distillation.DECISION_NOT_DISTILLED}
    facts = await asyncio.to_thread(vault.facts_citing, root, private, source_id)
    reason = await distillation.stale_reason(project_id, reads_files=reads_files)
    if reason is None:
        distillation.request_redistil(project_id, source_id)
        return {
            **answer,
            "stale": False,
            "note": "Saved. The source is being distilled again in the background.",
        }
    if not facts:
        return {**answer, "stale": False, "note": "Saved."}
    return {
        **answer,
        "stale": True,
        "note": f"Saved. The source's facts are stale until it is distilled: {reason}",
    }


@router.put("/sources/{source_id}/text")
async def edit_vault_source(
    source_id: str,
    body: TextEdit,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The operator changes a text source's whole text, naming the version it was read at: 404 for
    an unknown source, 409 for a file source (changed by replacing it), for text that changed
    since that version, and for a source held on another machine."""
    project_id = project[0]
    root, private = await roots(session, project_id)
    try:
        entry = await asyncio.to_thread(
            vault.edit_text,
            root,
            private,
            source_id,
            content=body.content,
            version=body.version,
            actor=vault.OPERATOR,
        )
    except vault.VaultError as exc:
        raise _refused(exc) from exc
    return await after_change(project_id, root, private, entry, reads_files=False)


@router.put("/sources/{source_id}/file")
async def replace_vault_file(
    source_id: str,
    request: Request,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The operator replaces a PDF or image source's file with the raw request body, checked as an
    upload is (415, 400, 413); 409 for a text source. Its transcription is discarded."""
    project_id = project[0]
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type not in vault.FILE_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"A file source is one of {', '.join(vault.FILE_TYPES)}, not {media_type!r}.",
        )
    data = await request.body()
    root, private = await roots(session, project_id)
    try:
        entry = await asyncio.to_thread(
            vault.replace_file,
            root,
            private,
            source_id,
            media_type=media_type,
            data=data,
            actor=vault.OPERATOR,
        )
    except vault.VaultError as exc:
        raise _refused(exc) from exc
    return await after_change(project_id, root, private, entry, reads_files=True)


class PathsAdd(BaseModel):
    """A bulk add by path (`agents-add-files-to-the-vault-by-path`). `distil` has no default: the
    caller states whether the batch is distilled (vault-D2)."""

    paths: List[str] = Field(min_length=1, max_length=vault_intake.MAX_BATCH_FILES)
    distil: bool
    visibility: Optional[str] = Field(default=None, max_length=16)
    type: str = Field(default="document", max_length=64)
    dated: Optional[str] = Field(default=None, max_length=64)

    model_config = {"extra": "forbid"}


async def add_paths(
    session: AsyncSession,
    background: BackgroundTasks,
    project_id: str,
    body: PathsAdd,
    *,
    reach: vault_intake.Reach,
    added_by: Optional[str],
) -> Dict[str, Any]:
    """The bulk add both doors share: 400 for a field that would refuse every file or a batch past
    the limit, 409 when `distil` is true and the job could not run, both before anything is
    written; otherwise one result per file, and the batch's distillation queued as one task."""
    root, private = await roots(session, project_id)
    visibility = body.visibility
    if visibility is None:
        visibility = (await vault.get_settings(session, project_id))["default_visibility"]
    try:
        vault_intake.check_fields(body.type, visibility, body.dated)
        batch = await asyncio.to_thread(vault_intake.expand, body.paths, reach, (root,))
    except vault_intake.IntakeError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    if body.distil:
        try:
            await distillation.check_ready(project_id, reads_files=batch.reads_files)
        except distillation.CannotDistilError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.reason) from exc
    results, texts = await asyncio.to_thread(
        vault_intake.add_all,
        root,
        private,
        batch,
        type=body.type,
        visibility=visibility,
        dated=body.dated,
        added_by=added_by,
    )
    added = [result["source"] for result in results if result["status"] == "added"]
    plan: Dict[str, Any] = {"requested": body.distil, "queued": 0}
    if not body.distil:
        plan["note"] = "Not distilled: distil was false. Distil a source from the Vault tab later."
    elif not added:
        plan["note"] = "Nothing new to distil: no file was added."
    else:
        plan["queued"] = len(added)
        plan["paid_calls"] = distillation.paid_calls(added, texts)
        # An agent's batch is autonomous work, paused by a spent budget; the operator's is theirs.
        trigger = distillation.UPLOADED if added_by is not None else distillation.REQUESTED
        background.add_task(
            distillation.distil_batch,
            project_id,
            [source["id"] for source in added],
            trigger=trigger,
        )
        plan["note"] = (
            f"{len(added)} source(s) queued for distillation, one after another, in the "
            "background; their facts appear in the map as each finishes."
        )
    return {"results": results, "counts": vault_intake.counts(results), "distillation": plan}


@router.post("/paths")
async def add_vault_paths(
    body: PathsAdd,
    background: BackgroundTasks,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Add files and folders by absolute path, read by the Hub: any path it can read natively,
    beneath AW_WORKSPACE_ROOT in Docker mode. One result per file; see `add_paths`."""
    return await add_paths(
        session,
        background,
        project[0],
        body,
        reach=vault_intake.operator_reach(),
        added_by=None,
    )


@router.post("/sources/{source_id}/archive")
async def archive_vault_source(
    source_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The operator archives a source: it and its facts leave the map, the turn's vault line and
    the checks, and stay readable by id. 404 for an unknown source, 409 for one already archived
    or held on another machine."""
    root, private = await roots(session, project[0])
    try:
        archived = await asyncio.to_thread(
            vault.archive_source, root, private, source_id, actor=vault.OPERATOR
        )
    except vault.VaultError as exc:
        raise _refused(exc) from exc
    # An archived lesson leaves the index with its pin or hold (FR-18).
    await vault_pins.release(session, project[0], [source_id])
    await session.commit()
    return archived


@router.post("/sources/{source_id}/restore")
async def restore_vault_source(
    source_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The operator restores an archived source; 409 for one that is not archived."""
    root, private = await roots(session, project[0])
    try:
        return await asyncio.to_thread(
            vault.restore_source, root, private, source_id, actor=vault.OPERATOR
        )
    except vault.VaultError as exc:
        raise _refused(exc) from exc


@router.get("/archived")
async def list_archived_vault_sources(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The archived sources, newest first; the map does not list them."""
    root, private = await roots(session, project[0])
    return {"sources": await asyncio.to_thread(vault.list_archived, root, private)}


@router.get("/lessons")
async def list_vault_lessons(
    state: Optional[str] = Query(default=None, max_length=16),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The lesson items, newest first, each as `{id, name, created_at, lesson}` with its whole
    block; with `state`, only those in it (FR-10). A candidate archived as a repeat of another lesson
    is not listed: its repeat is counted on that lesson. 400 for a state that is not a lesson's."""
    if state is not None and state not in vault.LESSON_STATES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"state must be one of {', '.join(vault.LESSON_STATES)}, not {state!r}.",
        )
    root, private = await roots(session, project[0])
    found = await asyncio.to_thread(vault.list_lessons, root, private)
    return {
        "lessons": [
            {
                "id": one["id"],
                "name": one["name"],
                "created_at": one["created_at"],
                "lesson": one["lesson"],
            }
            for one in found
            if not one["archived"] and (state is None or one["lesson"]["state"] == state)
        ]
    }


@router.post("/lessons/{lesson_id}/retire")
async def retire_vault_lesson(
    lesson_id: str,
    body: LessonRetire,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The operator retires a lesson with a reason: it is recorded as closed by the operator, now,
    and stays readable. Answers `{id, name, lesson}`; 400 for no reason, 404 for no such lesson,
    409 for one already retired."""
    root, private = await roots(session, project[0])
    try:
        block = await asyncio.to_thread(
            lessons.retire, root, private, lesson_id, by="operator", reason=body.reason
        )
    except vault.VaultError as exc:
        raise _refused(exc) from exc
    # A retired lesson leaves the index with its pin or hold (FR-18).
    await vault_pins.release(session, project[0], [lesson_id])
    await session.commit()
    found = await asyncio.to_thread(vault.source_text, root, private, lesson_id)
    name = found[0]["name"] if found is not None else lesson_id
    return {"id": lesson_id, "name": name, "lesson": block}


@router.get("/sources/{source_id}/file")
async def get_vault_file(
    source_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """A file source's bytes with their media type: 404 for an unknown id, a text source or a file
    that is gone, 409 naming the holder when the file is on another machine."""
    root, private = await roots(session, project[0])
    found = await asyncio.to_thread(vault.file_of, root, private, source_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No file '{source_id}'")
    media_type, data, elsewhere = found
    if elsewhere is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This file is private and {vault.private_text_is(elsewhere)}.",
        )
    if data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No file '{source_id}'")
    return Response(content=data, media_type=media_type)


@router.post("/sources/{source_id}/distil", status_code=status.HTTP_202_ACCEPTED)
async def distil_vault_source(
    source_id: str,
    background: BackgroundTasks,
    project: Tuple[str, str] = Depends(get_project),
) -> dict:
    """Distil one source again, in the background: 404 for an unknown source, 409 naming what to
    do when the job is off, has no runner, or the source's text is on another machine."""
    try:
        plan = await distillation.prepare(project[0], source_id)
    except distillation.CannotDistilError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.reason) from exc
    background.add_task(distillation.distil_requested, plan)
    return {"source": source_id, "queued": True}


@router.get("/map")
async def get_vault_map(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await read_map(session, project[0])


@router.get("/search")
async def search_vault_text(
    q: str = Query(...),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The sources whose text holds `q`, ignoring case (`a-vault-page-that-says-what-it-holds`
    FR-9): per source its id, how many lines match and the first three as {line, text}. Archived
    sources and private text held on another machine are not searched; 400 for a query of fewer
    than two characters."""
    root, private = await roots(session, project[0])
    try:
        hits = await asyncio.to_thread(vault.search_text, root, private, q)
    except vault.VaultError as exc:
        raise _refused(exc) from exc
    return {"hits": hits}


@router.get("/entries/{entry_id}")
async def get_vault_entry(
    entry_id: str,
    offset: int = Query(default=0, ge=0),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await read_one(session, project[0], entry_id, offset)


@router.get("/contradictions")
async def get_vault_contradictions(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    root, private = await roots(session, project[0])
    return {"contradictions": await asyncio.to_thread(vault.list_contradictions, root, private)}


@router.post("/contradictions/{contradiction_id}/resolve")
async def resolve_vault_contradiction(
    contradiction_id: str,
    body: Resolution,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The operator's decision: 404 for an unknown contradiction, 409 for one already resolved,
    400 for a fact that is not one of its two or an empty note."""
    root, private = await roots(session, project[0])
    try:
        return await asyncio.to_thread(
            vault.resolve_contradiction,
            root,
            private,
            contradiction_id,
            stands=body.stands,
            note=body.note,
        )
    except vault.VaultError as exc:
        raise _refused(exc) from exc


@router.get("/reports")
async def get_vault_reports(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Every report on this machine, pending and referred first, then newest first."""
    root, private = await roots(session, project[0])
    return {"reports": await asyncio.to_thread(vault.list_reports, root, private)}


@router.post("/reports/{report_id}/review", status_code=status.HTTP_202_ACCEPTED)
async def review_vault_report(
    report_id: str,
    background: BackgroundTasks,
    project: Tuple[str, str] = Depends(get_project),
) -> dict:
    """Look into a pending report again, in the background (F801): 404 for an unknown report,
    409 naming what to do when the job is off or has no runner, or the report is not pending."""
    try:
        plan = await vault_reports.prepare(project[0], report_id)
    except vault_reports.CannotReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.reason) from exc
    background.add_task(vault_reports.review_requested, plan)
    return {"report": report_id, "queued": True}


@router.post("/reports/{report_id}/close")
async def close_vault_report(
    report_id: str,
    body: ReportClose,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The operator closes a referred report: 404 for an unknown report, 409 for one that is not
    referred, 400 for an empty note."""
    root, private = await roots(session, project[0])
    try:
        return await asyncio.to_thread(vault.close_report, root, private, report_id, body.note)
    except vault.VaultError as exc:
        raise _refused(exc) from exc


@router.get("/warnings")
async def get_vault_warnings(
    path: str = Query(...),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """A spec document's warnings from the vault: its cited facts' first, then the conflicts of
    its newest spec-vault-check firing. `checked` says whether that job ever fired on the
    document, so an empty list is "nothing contradicts" or "never asked" (F946). Beside them, and
    never among them, `possible_facts`: the facts that firing named as possibly backing a
    requirement, which nobody has confirmed (FR-9, FR-10). 404 for an unknown document."""
    project_id = project[0]
    try:
        safe = validate_spec_path(path)
    except SpecPathError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if await spec_lifecycle.get_document(session, project_id, safe) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="document not found")
    workspace = await project_workspace.resolve_project_workspace(session, project_id)
    return {
        "warnings": await vault_spec_check.warnings_for(session, workspace, project_id, safe),
        "checked": await vault_spec_check.newest_firing(session, project_id, safe) is not None,
        "possible_facts": await vault_spec_check.possible_facts_for(
            session, workspace, project_id, safe
        ),
    }


@router.get("/fact-uses")
async def get_vault_fact_uses(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """What the project's specs do with each fact (`a-vault-page-that-says-what-it-holds` FR-3):
    the requirements citing it and the conflicts the newest spec-vault-check firing of each
    document found, kept by the rule `GET /vault/warnings` applies. A document whose file cannot
    be read is left out and named in `unreadable` with the reason; the event log failing to read
    answers 503, so the page shows the uses as not read rather than as "no spec uses this fact".
    409 while the project's workspace is unavailable."""
    project_id = project[0]
    root, private = await roots(session, project_id)
    workspace = await project_workspace.resolve_project_workspace(session, project_id)
    listed = [
        (d.path, d.title or "") for d in await spec_lifecycle.list_documents(session, project_id)
    ]
    try:
        firings = await vault_spec_check.newest_firings(session, project_id)
    except Exception as exc:  # noqa: BLE001 -- the reason is answered, never a bare 500
        logger.warning("could not read the spec vault check's firings", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"The spec vault check's findings could not be read: {exc}",
        ) from exc

    # Both are hundreds of small file reads; read side by side, they cost the longer of the two.
    standing: Any = (
        asyncio.to_thread(vault_spec_check.standing_fact_ids, root, private)
        if vault_spec_check.any_conflicts(firings)
        else asyncio.sleep(0, set())
    )
    (documents, unreadable), ids = await asyncio.gather(
        asyncio.to_thread(vault_spec_check.read_documents, workspace, sorted(listed)), standing
    )
    uses = vault_spec_check.fact_uses(documents, firings, lambda: ids)
    return {"uses": uses, "unreadable": unreadable}


@router.post("/warnings/check", status_code=status.HTTP_202_ACCEPTED)
async def check_vault_warnings(
    background: BackgroundTasks,
    path: str = Query(...),
    project: Tuple[str, str] = Depends(get_project),
) -> dict:
    """Check a document against the vault again, in the background: 404 for an unknown document,
    409 naming what to do while the job is off or has no runner, or when there is nothing to
    compare (no requirement, or no current fact)."""
    try:
        plan = await vault_spec_check.prepare(project[0], path)
    except vault_spec_check.CannotCheckError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.reason) from exc
    idle = vault_spec_check.nothing_to_compare(plan)
    if idle is not None:
        # F735: "queued" for a check that would spawn nothing and record nothing was a dead end.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=idle)
    # Announced as a run when it starts and ended on every exit (`manager.manager_run`).
    background.add_task(vault_spec_check.check_requested, plan)
    return {"document": plan.path, "queued": True}


# --------------------------------------------------------------------------- the turn index


async def get_operator_project_only(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    session: AsyncSession = Depends(get_session),
) -> Tuple[str, str]:
    """`get_project`, refusing an agent run's credential with 403: a pin, a hold or the size
    changes every turn of every agent, so only the operator sets them (FR-3)."""
    if credentials is not None and credentials.credentials.startswith(_RUN_TOKEN_PREFIX):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "operator_only",
                "message": "Only the operator reads and changes the vault index; an agent may "
                "suggest a pin in conversation.",
            },
        )
    return await get_project(request, credentials, session)


async def _index_answer(session: AsyncSession, project_id: str, change: Any, *args: Any) -> dict:
    root, private = await roots(session, project_id)
    try:
        body = await change(session, project_id, root, private, *args)
    except vault_pins.IndexRefused as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    await session.commit()
    return body


@router.get("/index")
async def get_vault_index(
    project: Tuple[str, str] = Depends(get_operator_project_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """What the next turn's index carries: `{size, capacity, pinned, ranked, did_not_fit,
    held_out, room}` (Contract)."""
    return await _index_answer(session, project[0], vault_pins.index)


@router.post("/index/pins")
async def pin_vault_lesson(
    body: IndexEntry,
    project: Tuple[str, str] = Depends(get_operator_project_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Pin a promoted lesson; 422 `not_a_lesson` or `not_promoted`, 409 `index_full` or
    `held_out`, 404 `no_entry`."""
    return await _index_answer(session, project[0], vault_pins.pin, body.entry_id)


@router.delete("/index/pins/{entry_id}")
async def unpin_vault_lesson(
    entry_id: str,
    project: Tuple[str, str] = Depends(get_operator_project_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Unpin a lesson; 404 `not_pinned` for one that is not pinned."""
    return await _index_answer(session, project[0], vault_pins.unpin, entry_id)


@router.post("/index/holds")
async def hold_vault_lesson(
    body: IndexEntry,
    project: Tuple[str, str] = Depends(get_operator_project_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Keep a promoted lesson out of the index; 422 `not_a_lesson` or `not_promoted`, 409
    `pinned`, 404 `no_entry`."""
    return await _index_answer(session, project[0], vault_pins.hold, body.entry_id)


@router.delete("/index/holds/{entry_id}")
async def let_vault_lesson_back(
    entry_id: str,
    project: Tuple[str, str] = Depends(get_operator_project_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Let a kept-out lesson back into the index; 404 `not_held` for one not kept out."""
    return await _index_answer(session, project[0], vault_pins.let_back, entry_id)


@router.put("/index/size")
async def put_vault_index_size(
    body: IndexSize,
    project: Tuple[str, str] = Depends(get_operator_project_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Choose the index size; 422 `index_size_invalid`, 409 `pins_exceed_size`."""
    return await _index_answer(session, project[0], vault_pins.set_size, body.size)
