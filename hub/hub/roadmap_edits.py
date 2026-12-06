"""Changing an approved roadmap's slices (`a-roadmap-that-is-recognisably-a-roadmap`, RTRR-3:
FR-7, FR-8, FR-9).

An approved roadmap refuses submissions, and approvals are scarce: an order change or a removal is
the operator's own act, applied at once with no re-approval and recorded as a document event naming
them. A slice is *added* only by an agent, in a conversation the operator opened with it
(`start_conversation`), through `spec_amendments` (`add_slice`); there is no route that takes a
slice from a hand-filled form.

Which slices may be touched is the slice's state (`slice_progress`), derived on every call:

- moved: Not drafted or Drafting; never Approved, Building or Built;
- removed: Not drafted and named by no change document (archived ones included) -- the refusal
  names that document.

A move that puts a slice ahead of one it builds after is allowed; the roadmap's read carries a
warning on it (`slice_progress.roadmap_view`, derived from the order, not stored).

An agent working on the roadmap (`working_on`) edits it in place with `edit_roadmap`
(`edit-an-approved-roadmap-without-re-approving-it`): the slices and the roadmap's own text in one
act, applied at once while it stays approved, recorded as one `roadmap_edited` event and never
listed for review. A Building or Built slice is not touched, a slice a document names keeps its
key, and the roadmap stays valid. `add_slice` is the same edit, adding one slice.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from . import spec_documents, spec_identity, spec_lifecycle, spec_service
from .db.models import SpecDocument
from .spec_payload import PayloadError, validate_payload

MOVED_EVENT = "slice_moved"
REMOVED_EVENT = "slice_removed"
ADDED_EVENT = "slice_added"
CONVERSATION_EVENT = "slice_conversation_started"

#: The states a slice may be moved from.
MOVABLE = ("Not drafted", "Drafting", "Approved")


class SliceEditRefused(RuntimeError):  # noqa: N818 - "refused" is the outcome, not a fault
    """An edit that may not happen. `status` is the HTTP answer the route gives."""

    def __init__(self, message: str, *, code: str, status: int = 409) -> None:
        self.code = code
        self.status = status
        super().__init__(message)


def _approved_roadmap(document: SpecDocument) -> None:
    if document.kind != "roadmap":
        raise SliceEditRefused(
            f"{document.path} is not a roadmap", code="not_a_roadmap", status=422
        )
    if document.phase != spec_lifecycle.APPROVED:
        raise SliceEditRefused(
            f"{document.path} is {document.phase}; its slices are edited directly until it is "
            "approved",
            code="roadmap_not_approved",
        )


async def _write(
    session: AsyncSession,
    workspace: Any,
    document: SpecDocument,
    mutate,
    *,
    actor: spec_lifecycle.Actor,
    extra_detail: Dict[str, Any],
):
    """Read the roadmap's stored payload, apply `mutate` to a copy, validate and write it."""
    content = spec_documents.read_document(workspace, document.path)
    stored = spec_documents.parse_stored(content)
    if not isinstance(stored, dict):
        raise SliceEditRefused(
            "this roadmap has no readable payload", code="payload_unreadable", status=409
        )
    current = {k: v for k, v in stored.items() if k != spec_identity.IDENTITY_FIELD}
    new_payload = mutate(dict(current))
    try:
        payload = validate_payload(new_payload)
    except PayloadError as exc:
        raise SliceEditRefused(str(exc), code="payload_invalid", status=422) from exc
    await spec_service._apply_and_write(
        session,
        workspace,
        document,
        payload,
        stored,
        content,
        actor=actor,
        extra_detail=extra_detail,
    )


def _slices(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [dict(s) for s in payload.get("slices") or [] if isinstance(s, dict)]


async def move_slice(
    session: AsyncSession,
    workspace: Any,
    roadmap: SpecDocument,
    slice_key: str,
    position: int,
    *,
    actor: spec_lifecycle.Actor,
) -> Dict[str, Any]:
    """Move a slice to the 1-based `position`. The caller commits."""
    from . import slice_progress

    _approved_roadmap(roadmap)
    view = await slice_progress.roadmap_view(session, workspace, roadmap)
    keys = [s["key"] for s in view["slices"]]
    row = next((s for s in view["slices"] if s["key"] == slice_key), None)
    if row is None:
        raise SliceEditRefused(
            f"{roadmap.path} has no slice {slice_key!r}", code="unknown_slice", status=404
        )
    if not 1 <= position <= len(keys):
        raise SliceEditRefused(
            f"position must be from 1 to {len(keys)}", code="position_out_of_range", status=422
        )
    if row["state"] not in MOVABLE:
        raise SliceEditRefused(
            f"slice {slice_key!r} is {row['state']}; only a slice that is Not drafted, Drafting "
            "or Approved is moved",
            code="slice_not_movable",
        )
    before = keys.index(slice_key) + 1
    if before == position:
        return {"moved": False, "slice": slice_key, "from": before, "to": position}

    def mutate(payload: Dict[str, Any]) -> Dict[str, Any]:
        items = _slices(payload)
        item = items.pop(before - 1)
        items.insert(position - 1, item)
        payload["slices"] = items
        return payload

    await _write(
        session,
        workspace,
        roadmap,
        mutate,
        actor=actor,
        extra_detail={"slice_edit": MOVED_EVENT, "slice": slice_key},
    )
    await spec_lifecycle.record_event(
        session,
        roadmap,
        kind=MOVED_EVENT,
        actor=actor,
        detail={"slice": slice_key, "from": before, "to": position},
    )
    return {"moved": True, "slice": slice_key, "from": before, "to": position}


async def remove_slice(
    session: AsyncSession,
    workspace: Any,
    roadmap: SpecDocument,
    slice_key: str,
    *,
    actor: spec_lifecycle.Actor,
) -> Dict[str, Any]:
    """Remove a Not drafted slice no document names. The caller commits."""
    from . import slice_progress

    _approved_roadmap(roadmap)
    view = await slice_progress.roadmap_view(session, workspace, roadmap)
    row = next((s for s in view["slices"] if s["key"] == slice_key), None)
    if row is None:
        raise SliceEditRefused(
            f"{roadmap.path} has no slice {slice_key!r}", code="unknown_slice", status=404
        )
    claimed = await slice_progress._claimed_documents(session, workspace, roadmap)
    named = claimed.get(slice_key)
    if named is not None:
        raise SliceEditRefused(
            f"slice {slice_key!r} is named by {named.path}; a slice a document names is not removed",
            code="slice_named_by_document",
        )
    if row["state"] != slice_progress.NOT_DRAFTED:
        raise SliceEditRefused(
            f"slice {slice_key!r} is {row['state']}; only a slice that is Not drafted is removed",
            code="slice_not_removable",
        )
    dropped = [s["key"] for s in view["slices"] if slice_key in (s["builds_after"] or [])]

    def mutate(payload: Dict[str, Any]) -> Dict[str, Any]:
        items = [s for s in _slices(payload) if s.get("key") != slice_key]
        for item in items:
            if slice_key in (item.get("builds_after") or []):
                item["builds_after"] = [k for k in item["builds_after"] if k != slice_key]
        payload["slices"] = items
        questions = []
        for question in payload.get("open_questions") or []:
            if isinstance(question, dict) and question.get("slice") == slice_key:
                question = {k: v for k, v in question.items() if k != "slice"}
            questions.append(question)
        if payload.get("open_questions"):
            payload["open_questions"] = questions
        return payload

    await _write(
        session,
        workspace,
        roadmap,
        mutate,
        actor=actor,
        extra_detail={"slice_edit": REMOVED_EVENT, "slice": slice_key},
    )
    await spec_lifecycle.record_event(
        session,
        roadmap,
        kind=REMOVED_EVENT,
        actor=actor,
        detail={"slice": slice_key, "title": row["title"], "dropped_from_builds_after": dropped},
    )
    return {"removed": True, "slice": slice_key, "dropped_from_builds_after": dropped}


def add_slice_to_payload(
    payload: Dict[str, Any], change: Optional[Dict[str, Any]], *, added_by: str
) -> tuple[Dict[str, Any], str, Dict[str, Any]]:
    """`payload` with one slice added: (new payload, the slice's key, detail). Pure.

    `change` is `{title, intent?, done?, builds_after?, key?, position?}`; the key is derived from
    the title when left out, the position is 1-based and defaults to the end.
    """
    import re

    from .spec_amendments import AmendmentRefused, _text

    if not isinstance(change, dict):
        raise AmendmentRefused(
            "add_slice needs the slice under change", code="amendment_invalid", field="change"
        )
    title = _text(change.get("title"), "change.title")
    key = change.get("key")
    if not (isinstance(key, str) and key.strip()):
        key = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:64].strip("-") or "slice"
    key = key.strip()
    items = _slices(payload)
    if any(s.get("key") == key for s in items):
        raise AmendmentRefused(
            f"this roadmap already has a slice {key!r}", code="duplicate_key", field="change.key"
        )
    after = change.get("builds_after") or []
    keys = {s.get("key") for s in items}
    if not isinstance(after, list) or any(k not in keys for k in after):
        raise AmendmentRefused(
            "builds_after names only slices the roadmap holds",
            code="amendment_invalid",
            field="change.builds_after",
        )
    position = change.get("position")
    if position is None:
        position = len(items) + 1
    if (
        not isinstance(position, int)
        or isinstance(position, bool)
        or not (1 <= position <= len(items) + 1)
    ):
        raise AmendmentRefused(
            f"position must be from 1 to {len(items) + 1}",
            code="amendment_invalid",
            field="change.position",
        )
    entry = {
        "key": key,
        "title": title,
        "intent": _text(change.get("intent"), "change.intent", required=False),
        "done": _text(change.get("done"), "change.done", required=False),
        "builds_after": list(after),
        "added_after_approval": True,
        "added_by": added_by,
    }
    items.insert(position - 1, entry)
    new = dict(payload)
    new["slices"] = items
    return new, key, {"change": {**entry, "position": position}}


def seed_message(roadmap: SpecDocument, slices: List[Dict[str, Any]]) -> str:
    """What the conversation opens with: the roadmap and how an added slice is recorded."""
    lines = [
        f"The operator wants to add a slice to the approved roadmap {roadmap.title!r} "
        f"({roadmap.path}). Work out with them what the slice delivers, then add it with "
        "`amend_spec_document`:",
        "",
        f'  path="{roadmap.path}", op="add_slice", reason=<why it is needed>,',
        '  change={"title", "intent", "done", "builds_after": [<slice keys>], "position": <1-based>}',
        "",
        "Add one slice. It shows on the roadmap at once, marked as added after approval with your "
        "name, and is recorded in the roadmap's history; nothing waits for review. Its `done` is a "
        "sentence stating the outcome that shows it is finished.",
        "",
        "The roadmap's slices now:",
    ]
    for number, item in enumerate(slices, start=1):
        after = ", ".join(item.get("builds_after") or []) or "nothing"
        lines.append(
            f"{number}. {item['key']} -- {item.get('title')} [{item.get('state')}]; "
            f"builds after {after}. {item.get('intent') or ''}".rstrip()
        )
    return "\n".join(lines)


async def start_conversation(
    session: AsyncSession,
    workspace: Any,
    roadmap: SpecDocument,
    *,
    agent: Optional[str],
) -> Dict[str, Any]:
    """Open a conversation with `agent` (default: the roadmap's author) seeded with the roadmap.
    The caller commits, then schedules the agent. No slice is written here."""
    from . import slice_progress, spec_amendments
    from .builds import open_agents
    from .conversations import name_conversation, new_conversation
    from .inbound_queue import new_entry

    _approved_roadmap(roadmap)
    chosen = (agent or "").strip()
    if not chosen:
        writers = await spec_amendments.authors(session, roadmap)
        chosen = writers[0] if writers else ""
    if not chosen:
        raise SliceEditRefused(
            "this roadmap has no agent author to ask; choose the agent that works the slice out "
            "with the operator",
            code="no_agent",
            status=422,
        )
    if chosen not in await open_agents(session, roadmap.project_id):
        raise SliceEditRefused(
            f"{chosen} is not an open agent of this project", code="agent_not_open", status=422
        )
    view = await slice_progress.roadmap_view(session, workspace, roadmap)
    conversation = new_conversation(project_id=roadmap.project_id, agent=chosen, origin="operator")
    name_conversation(conversation, f"Add a slice to {roadmap.title}")
    session.add(conversation)
    entry = new_entry(
        project_id=roadmap.project_id,
        agent=chosen,
        origin_type="operator",
        content=seed_message(roadmap, view["slices"]),
        hop_depth=0,
        conversation_id=conversation.id,
        spec_document=roadmap.path,
    )
    session.add(entry)
    await spec_lifecycle.record_event(
        session,
        roadmap,
        kind=CONVERSATION_EVENT,
        actor=spec_lifecycle.Actor(kind="operator", name="operator"),
        detail={"agent": chosen, "conversation_id": conversation.id},
    )
    return {"agent": chosen, "conversation_id": conversation.id, "entry_id": entry.id}


async def asked_agents(session: AsyncSession, roadmap: SpecDocument) -> List[str]:
    """The agents the operator opened a slice conversation with."""
    from sqlalchemy import select

    from .db.models import SpecDocumentEvent

    rows = await session.execute(
        select(SpecDocumentEvent.detail).where(
            SpecDocumentEvent.document_id == roadmap.id,
            SpecDocumentEvent.kind == CONVERSATION_EVENT,
        )
    )
    return [str(d["agent"]) for (d,) in rows.all() if isinstance(d, dict) and d.get("agent")]


# ---------------------------------------------------------------------------
# An agent's edit of an approved roadmap (`edit-an-approved-roadmap-without-re-approving-it`)
# ---------------------------------------------------------------------------

#: The history event an agent's edit records: applied at once, never listed for review (FR-2, FR-3).
EDITED_EVENT = "roadmap_edited"
#: The roadmap's own text an edit may replace (FR-1).
TEXT_FIELDS = ("title", "summary", "problem", "design", "scope", "open_questions")
#: What a roadmap's read adds to a slice (`slice_progress.roadmap_view`). An agent passing a read
#: slice back is not editing these, so they are dropped rather than stored.
_READ_VIEW_FIELDS = frozenset(
    {
        "state",
        "document",
        "document_title",
        "tasks_on_main",
        "tasks_total",
        "cost_usd",
        "unpriced_turns",
        "spend",
        "built_at",
        "started_at",
        "waits_for",
        "offers_drafting",
        "retrospective",
        "warning",
    }
)
#: The fewest words a slice's `done` states an outcome in (`spec_completeness._OUTCOME_WORDS`).
_OUTCOME_WORDS = 3


def _refused(message: str, *, code: str, status: int = 409, field: str = "") -> Exception:
    from .spec_amendments import AmendmentRefused

    return AmendmentRefused(message, code=code, status=status, field=field)


async def working_on(session: AsyncSession, workspace: Any, roadmap: SpecDocument) -> List[str]:
    """The agents working on *roadmap* (FR-4, D3): its authors, the agents the operator opened an
    Add a slice conversation with, and every agent that wrote content of a change document, at any
    phase, whose roadmap link names one of its slices."""
    from sqlalchemy import select

    from . import blocking, slice_progress, spec_amendments
    from .db.models import SpecDocumentEvent

    names = [
        *await spec_amendments.authors(session, roadmap),
        *await asked_agents(session, roadmap),
    ]
    stored = await blocking.run(spec_service.roadmap_slices, workspace, roadmap.path)
    keys = {str(item.get("key")) for item in stored}
    rows, payloads = await slice_progress.change_specs(session, workspace, roadmap.project_id)
    linked = []
    for row in rows:
        link = (payloads.get(row.id) or {}).get("roadmap")
        if (
            isinstance(link, dict)
            and link.get("document") == roadmap.path
            and str(link.get("slice")) in keys
        ):
            linked.append(row.id)
    if linked:
        writers = await session.execute(
            select(SpecDocumentEvent.actor)
            .where(
                SpecDocumentEvent.document_id.in_(linked),
                SpecDocumentEvent.kind == "content",
                SpecDocumentEvent.actor_kind == "agent",
            )
            .distinct()
        )
        names.extend(name for (name,) in writers.all() if name)
    return list(dict.fromkeys(names))


def _new_payload(
    current: Dict[str, Any], change: Optional[Dict[str, Any]], *, editor: str
) -> Dict[str, Any]:
    """The stored payload with the change's text fields and slices list replaced (step 4)."""
    if not isinstance(change, dict) or not change:
        raise _refused(
            "edit_roadmap needs `change`: the roadmap's complete new `slices` list and/or any of "
            + ", ".join(TEXT_FIELDS),
            code="amendment_invalid",
            status=422,
            field="change",
        )
    unknown = sorted(set(change) - {"slices", *TEXT_FIELDS})
    if unknown:
        raise _refused(
            f"edit_roadmap changes only slices and {', '.join(TEXT_FIELDS)}; not "
            + ", ".join(unknown),
            code="amendment_invalid",
            status=422,
            field=f"change.{unknown[0]}",
        )
    new = dict(current)
    for field in TEXT_FIELDS:
        if field in change:
            new[field] = change[field]
    if "slices" in change:
        if not isinstance(change["slices"], list):
            raise _refused(
                "change.slices is the roadmap's complete new list of slices",
                code="amendment_invalid",
                status=422,
                field="change.slices",
            )
        stored = {str(s.get("key")): s for s in _slices(current)}
        items = []
        for index, raw in enumerate(change["slices"]):
            if not isinstance(raw, dict):
                raise _refused(
                    "each slice is an object",
                    code="amendment_invalid",
                    status=422,
                    field=f"change.slices[{index}]",
                )
            item = {k: v for k, v in raw.items() if k not in _READ_VIEW_FIELDS}
            before = stored.get(str(item.get("key")))
            if before is None:
                # A slice the roadmap did not hold is marked as an added one is (`add_slice`).
                item["added_after_approval"] = True
                item["added_by"] = editor
            else:
                for mark in ("added_after_approval", "added_by"):
                    item.pop(mark, None)
                    if mark in before:
                        item[mark] = before[mark]
            items.append(item)
        new["slices"] = items
    return new


def _compared(item: Dict[str, Any]) -> tuple:
    return (
        item.get("title"),
        item.get("intent") or "",
        item.get("done") or "",
        list(item.get("builds_after") or []),
    )


def _touched(before: List[Dict[str, Any]], after: List[Dict[str, Any]]) -> Dict[str, Any]:
    """What an edit changes about the slices. A changed key reads as one slice removed and
    another added, which is how FR-6 treats it."""
    old = {str(s.get("key")): s for s in before}
    new = {str(s.get("key")): s for s in after}
    common_before = [k for k in old if k in new]
    common_after = [k for k in new if k in old]
    return {
        "changed": [k for k in common_after if _compared(old[k]) != _compared(new[k])],
        "added": [k for k in new if k not in old],
        "removed": [k for k in old if k not in new],
        "order_changed": common_before != common_after,
    }


def _moved(old_order: List[str], new_order: List[str], locked: List[str]) -> set:
    """The slices an order change moved: those outside the longest run kept in order. Fewest moves
    first; between explanations as short, the one that moves a locked slice least, so moving
    another slice past a locked one never reads as moving the locked one."""
    weight = {k: len(old_order) + 1 + (1 if k in locked else 0) for k in old_order}
    rows, cols = len(old_order), len(new_order)
    best = [[0] * (cols + 1) for _ in range(rows + 1)]
    for i in range(rows - 1, -1, -1):
        for j in range(cols - 1, -1, -1):
            if old_order[i] == new_order[j]:
                best[i][j] = weight[old_order[i]] + best[i + 1][j + 1]
            else:
                best[i][j] = max(best[i + 1][j], best[i][j + 1])
    kept, i, j = set(), 0, 0
    while i < rows and j < cols:
        if old_order[i] == new_order[j]:
            kept.add(old_order[i])
            i, j = i + 1, j + 1
        elif best[i + 1][j] >= best[i][j + 1]:
            i += 1
        else:
            j += 1
    return set(old_order) - kept


def _locked_violations(
    before: List[Dict[str, Any]],
    after: List[Dict[str, Any]],
    states: Dict[str, str],
    touched: Dict[str, Any],
) -> List[str]:
    """Each Building or Built slice the edit touches (D2), as `'key' is State`: changed, removed,
    a slice it builds after removed, moved itself, or the order among the locked slices changed.
    Moving another slice past one does not touch it."""
    from . import slice_progress

    locked_states = (slice_progress.BUILDING, slice_progress.BUILT)
    locked = [str(s.get("key")) for s in before if states.get(str(s.get("key"))) in locked_states]
    if not locked:
        return []
    new_keys = [str(s.get("key")) for s in after]
    reordered = [k for k in locked if k in new_keys] != [k for k in new_keys if k in locked]
    removed = set(touched["removed"])
    old_common = [str(s.get("key")) for s in before if str(s.get("key")) in new_keys]
    moved = _moved(old_common, [k for k in new_keys if k in old_common], locked)
    out = []
    for item in before:
        key = str(item.get("key"))
        if key not in locked:
            continue
        if (
            key in removed
            or key in touched["changed"]
            or key in moved
            or any(str(k) in removed for k in item.get("builds_after") or [])
            or reordered
        ):
            out.append(f"{key!r} is {states[key]}")
    return out


def _roadmap_invalid(payload: Dict[str, Any], before: List[Dict[str, Any]]) -> Optional[str]:
    """FR-7's rules that the payload validator leaves to completeness: the roadmap holds a slice,
    a `done` the edit wrote states an outcome, and no open question names a slice it does not
    hold. A `done` the edit left as it was is not judged here."""
    items = _slices(payload)
    if not items:
        return "a roadmap with no slices plans nothing; keep at least one slice"
    was = {str(s.get("key")): str(s.get("done") or "") for s in before}
    for item in items:
        done = str(item.get("done") or "")
        if was.get(str(item.get("key"))) != done and len(done.split()) < _OUTCOME_WORDS:
            return (
                f"slice {item.get('key')!r} does not say how anyone can tell it is finished; "
                "state the outcome that shows it is done"
            )
    keys = {str(s.get("key")) for s in items}
    for question in payload.get("open_questions") or []:
        if isinstance(question, dict) and question.get("slice") and question["slice"] not in keys:
            return (
                f"an open question names slice {question['slice']!r}, which this roadmap does "
                "not hold"
            )
    return None


async def edit_roadmap(
    session: AsyncSession,
    workspace: Any,
    roadmap: SpecDocument,
    stored_before: Dict[str, Any],
    existing_content: Optional[str],
    *,
    build: Callable[[Dict[str, Any]], Dict[str, Any]],
    reason: str,
    actor: spec_lifecycle.Actor,
    op: str,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Accept or refuse an agent's edit of an approved roadmap (algorithm 'Accept or refuse an
    edit_roadmap amendment'). The caller commits: the checks read the slices and their states in
    the session that then writes, so one commit holds both (D4).

    `build` makes the new payload from the stored one (identity left out). The roadmap stays
    approved; one `roadmap_edited` event records the agent, the run, the reason and the slices
    touched, and nothing is listed for the operator's review (FR-2)."""
    from . import slice_progress, spec_amendments

    # 1. An approved roadmap.
    if roadmap.kind != "roadmap":
        raise _refused(f"{op} amends a roadmap", code="amendment_invalid", status=422, field="path")
    if roadmap.phase != spec_lifecycle.APPROVED:
        raise _refused(
            f"{roadmap.path} is {roadmap.phase}; it is written directly until it is approved",
            code="roadmap_not_approved",
        )
    # 2. Only an agent working on it.
    allowed = await working_on(session, workspace, roadmap) if actor.kind == "agent" else []
    if actor.kind != "agent" or actor.name not in allowed:
        raise _refused(
            "only an agent working on this roadmap edits it: its author, an agent the operator "
            "opened an Add a slice conversation with, or an author of a change document naming "
            f"one of its slices ({', '.join(allowed) or 'none recorded'})",
            code="not_working_on_roadmap",
            status=403,
        )
    # 3. The stored roadmap and each slice's state, in this transaction.
    view = await slice_progress.roadmap_view(session, workspace, roadmap)
    states = {str(s["key"]): s["state"] for s in view["slices"]}
    current = spec_amendments._without_identity(stored_before)
    # 4. The new payload.
    candidate = build(dict(current))
    before, after = _slices(current), _slices(candidate)
    touched = _touched(before, after)
    text_changed = [f for f in TEXT_FIELDS if current.get(f) != candidate.get(f)]
    if candidate == current:
        return {"op": op, "edited": False}
    # 5. A Building or Built slice stays as it is.
    locked = _locked_violations(before, after, states, touched)
    if locked:
        raise _refused(
            "the edit touches a slice that is Building or Built, which stays as it is: "
            + "; ".join(locked),
            code="slice_locked",
        )
    # 6. A slice a document names is not removed and keeps its key.
    claimed = await slice_progress._claimed_documents(session, workspace, roadmap)
    named = [f"{key!r} by {claimed[key].path}" for key in touched["removed"] if key in claimed]
    if named:
        raise _refused(
            "a slice a document names is not removed and keeps its key; named: " + "; ".join(named),
            code="slice_named_by_document",
        )
    # 7. Still a valid roadmap.
    problem = _roadmap_invalid(candidate, before)
    if problem:
        raise _refused(problem, code="payload_invalid", status=422, field="change")
    try:
        payload = validate_payload(candidate)
    except PayloadError as exc:
        raise _refused(str(exc), code="payload_invalid", status=422, field=exc.field) from exc
    # 8. Write it, still approved, and record one event; nothing waits for review.
    await spec_amendments._apply_and_write(
        session,
        workspace,
        roadmap,
        payload,
        stored_before,
        existing_content,
        actor=actor,
        extra_detail={"roadmap_edit": op},
    )
    detail = {
        "op": op,
        "reason": reason,
        "slices_changed": touched["changed"],
        "slices_added": touched["added"],
        "slices_removed": touched["removed"],
        "order_changed": touched["order_changed"],
        "text_changed": text_changed,
        **(extra or {}),
    }
    event = await spec_lifecycle.record_event(
        session, roadmap, kind=EDITED_EVENT, actor=actor, detail=detail
    )
    return {"edited": True, "event_id": event.id, **detail}
