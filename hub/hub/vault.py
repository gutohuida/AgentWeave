"""The knowledge vault: business sources the operator gives a project, and the map agents read.

`a-vault-the-operator-fills-with-text-and-agents-can-read`, the first vault slice of the roadmap
`the-knowledge-vault-and-its-manager-roadmap`.

**Files are the record** (roadmap D2). A source is two files: `sources/<id>.md`, the text exactly
as given and never rewritten, and `sources/<id>.json`, its metadata. A tracked source lives under
the project's `knowledge/` directory, so a colleague who pulls the repository has it. A private
source lives at the project's private location, outside the repository. Only a stub (its
metadata, never its text) is written under `knowledge/`, so colleagues can see that the entry
exists and whose machine holds it (D3, D6). Nothing here keeps an index: the map is built from the
files on every read (D5), which is why a colleague's pulled entries need no import.

**Facts** (`the-manager-distils-vault-sources-into-cited-facts`) are one file each,
`facts/<id>.json`, written by the manager's distillation job (`distillation.py`), never by an
agent. A fact holds its claim and citations (source, quote, line span) and lives where its source
does: a private source's facts are private, with a stub under `knowledge/facts` that names its
sources and holder but never its claim.

**Contradictions** (`sources-that-disagree-are-pointed-out`) are one file each,
`contradictions/<id>.json`, written by the distillation job's check and resolved by the operator.
A contradiction cites two facts and presumes the one whose source was said later (a source's
`dated`, else the day it was uploaded). It is private when either fact is, with a claimless stub
under `knowledge/contradictions`. Whether a fact is disputed, presumed or superseded is derived
from these files on every read; a fact's own file is never rewritten. Resolving writes a source of
type `decision` naming both facts, the one that stands and the operator's note.

**Reports** (`a-working-agent-tells-the-manager-an-entry-is-wrong`) are one file each,
`reports/<id>.json`: a working agent's message that an entry is wrong, filed through the agent
route, and what the manager's vault-reports job (`vault_reports.py`) or the operator made of it.
A report quotes its entry, so it is private when the entry is, and then written only at the private
location, with no stub. A corrected report supersedes its fact by the new one; a referred one marks
it disputed until the operator closes it. Both are derived on read, like contradictions.

**One storage interface** (D9). Every read and write goes through `storage`, whose only
implementation is the local filesystem. A root is an opaque string, so a later cloud backend is a
second implementation, not a rewrite.

**The private location is never inside the project** (D3, operator 2026-10-09). A folder in the
working tree can be swept into a commit, or become tracked when `.gitignore` changes. The
project's worktrees live inside it too (`.agentweave/worktrees`).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import platform
import re
import secrets
import shutil
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Protocol,
    Set,
    Tuple,
)

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import hub_writes
from .db.models import Project, VaultSettings
from .project_workspace import canonical_path_key

TYPES = ("transcript", "document", "rules", "example", "note", "decision", "lesson")
DECISION = "decision"
#: A lesson item (`lessons-are-items-with-a-trigger-scope-and-life-cycle` D1): a tracked source
#: whose meta carries a `lesson` block, never distilled; every other type is a business type.
LESSON = "lesson"
LESSON_STATES = ("candidate", "promoted", "rejected", "retired")
LESSON_ORIGINS = ("retrospective", "send-back", "one-time-pass")
VISIBILITIES = ("tracked", "private")
DEFAULT_VISIBILITY = "tracked"

MAX_NAME_CHARS = 200
MAX_CONTENT_BYTES = 1_048_576
MAX_FILE_BYTES = 10 * 1_048_576
TEXT_MEDIA_TYPE = "text/plain"
PAGE_CHARS = 50_000
OPENING_CHARS = 300

TRACKED_DIRECTORY = "knowledge"
SOURCES = "sources"
FACTS = "facts"
CONTRADICTIONS = "contradictions"
REPORTS = "reports"

_ID_RE = re.compile(r"^src-[0-9a-f]{12}$")
_FACT_ID_RE = re.compile(r"^fct-[0-9a-f]{12}$")
_CTR_ID_RE = re.compile(r"^ctr-[0-9a-f]{12}$")
_RPT_ID_RE = re.compile(r"^rpt-[0-9a-f]{12}$")
_DATED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# What a private fact's stub under knowledge/facts holds: never the claim, which is the knowledge.
_FACT_STUB_KEYS = (
    "id",
    "kind",
    "visibility",
    "holder",
    "created_at",
    "sources",
    "superseded_by",
    "superseded_at",
)
# A private contradiction's stub: which two facts, never what either claims or why they disagree.
_CTR_STUB_KEYS = ("id", "kind", "visibility", "holder", "created_at", "facts")


def _is_webp(data: bytes) -> bool:
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


#: The file types a source may be: media type -> (extension, what its bytes begin with, the word
#: a note uses for it). The extension names the stored file, `sources/<id>.<ext>`.
FILE_TYPES: Dict[str, Tuple[str, Any, str]] = {
    "application/pdf": ("pdf", lambda data: data.startswith(b"%PDF-"), "PDF"),
    "image/png": ("png", lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"), "image"),
    "image/jpeg": ("jpg", lambda data: data.startswith(b"\xff\xd8\xff"), "image"),
    "image/gif": ("gif", lambda data: data[:6] in (b"GIF87a", b"GIF89a"), "image"),
    "image/webp": ("webp", _is_webp, "image"),
}


class VaultError(ValueError):
    """A request the vault refuses. `status` is the HTTP status the route answers with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


class VaultStorage(Protocol):
    """Where vault records are kept. *root* is opaque to callers; *relative* uses `/`."""

    def write(self, root: str, relative: str, data: bytes) -> None: ...

    def read(self, root: str, relative: str) -> Optional[bytes]: ...

    def list(self, root: str, directory: str) -> List[str]:
        """The names of the files directly inside *directory*, sorted."""
        ...

    def delete(self, root: str, relative: str) -> None:
        """Remove one file; a file that is not there is not an error."""
        ...


_BUSY_RETRIES = 8
_BUSY_WAIT = 0.01


class LocalVaultStorage:
    """The local filesystem. A write goes to a temporary file first and is renamed into place, so
    a reader never sees half a record."""

    @staticmethod
    def _path(root: str, relative: str) -> Path:
        parts = Path(relative).parts
        if not parts or Path(relative).is_absolute() or ".." in parts:
            raise VaultError(f"not a vault path: {relative!r}")
        return Path(root).joinpath(*parts)

    def write(self, root: str, relative: str, data: bytes) -> None:
        path = self._path(root, relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        temporary.write_bytes(data)
        # Windows refuses a rename onto a file another thread is reading at that instant (a
        # change racing a distillation's read of the same record): it is over in milliseconds.
        for attempt in range(_BUSY_RETRIES):
            try:
                os.replace(temporary, path)
                _record_hub_write(root, relative, data)
                return
            except PermissionError:
                if attempt == _BUSY_RETRIES - 1:
                    with contextlib.suppress(OSError):
                        temporary.unlink()
                    raise
                time.sleep(_BUSY_WAIT * (attempt + 1))

    def read(self, root: str, relative: str) -> Optional[bytes]:
        for attempt in range(_BUSY_RETRIES):
            try:
                return self._path(root, relative).read_bytes()
            except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                return None
            except PermissionError:  # being replaced at this instant (see `write`)
                if attempt == _BUSY_RETRIES - 1:
                    raise
                time.sleep(_BUSY_WAIT * (attempt + 1))
        return None

    def list(self, root: str, directory: str) -> List[str]:
        try:
            return sorted(p.name for p in self._path(root, directory).iterdir() if p.is_file())
        except (FileNotFoundError, NotADirectoryError):
            return []

    def delete(self, root: str, relative: str) -> None:
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            self._path(root, relative).unlink()
            _record_hub_write(root, relative, None)


def _record_hub_write(root: str, relative: str, data: Optional[bytes]) -> None:
    """Record a write under a project's tracked `knowledge/` as the Hub's own (F1167), so it does
    not count as an uncommitted change that blocks a landing (`hub_writes`). A private location is
    not the project's checkout, so nothing is recorded for it; neither is a directory that merely
    shares the name, outside a project (no `.agentweave` beside it)."""
    folder = Path(root)
    if folder.name != TRACKED_DIRECTORY or not (folder.parent / ".agentweave").is_dir():
        return
    hub_writes.record(folder.parent, f"{TRACKED_DIRECTORY}/{Path(relative).as_posix()}", data)


storage: VaultStorage = LocalVaultStorage()


# ---------------------------------------------------------------------------
# Locations and settings
# ---------------------------------------------------------------------------


def vaults_root() -> Path:
    """The Hub's own folder for private vaults, one subfolder per project."""
    return Path.home() / ".agentweave" / "hub" / "vaults"


def default_private_location(project_id: str) -> Path:
    return vaults_root() / project_id


def holder_name() -> str:
    """Whose machine holds a private entry: its network name (D7)."""
    return platform.node() or "an unnamed machine"


def _inside(path: Path, parent: Path) -> bool:
    child, ancestor = canonical_path_key(path), canonical_path_key(parent)
    separator = "\\" if child.startswith("windows:") else "/"
    return child == ancestor or child.startswith(ancestor.rstrip(separator) + separator)


def _git_work_tree(path: Path) -> Optional[Path]:
    """The git work tree *path* lies in (an ancestor holding `.git`, a folder or a worktree's
    file), or None."""
    for ancestor in (path, *path.parents):
        if (ancestor / ".git").exists():
            return ancestor
    return None


def check_private_location(
    raw: str,
    project_root: Path,
    other_projects: Iterable[Tuple[str, Path]] = (),
    *,
    choosing: bool = False,
) -> Path:
    """The private location *raw* names, resolved, or `VaultError`. Nothing is created here.

    Refused: a relative path, control characters, anything inside the project (its worktrees
    included), a location whose `sources` folder would fall inside it, anything inside another
    project this Hub registered (*other_projects*, name and directory) or inside any git work
    tree (F610: a private entry there could be committed with that repository just the same), and
    a path that cannot be a folder. Checked on resolved paths, so neither `..` nor a symlink gets
    past it. The folder is made when the first private entry is written, not on choosing it.
    The other-project and work-tree rules are asked when the operator chooses (`choosing`), not on
    each write: the default location under the home folder must not fail because a home folder
    happens to be a repository."""
    if not raw or not raw.strip():
        raise VaultError("The private location is empty.")
    if any(ord(character) < 32 or ord(character) == 127 for character in raw):
        raise VaultError("The private location contains control characters.")
    candidate = Path(raw.strip()).expanduser()
    if not candidate.is_absolute():
        raise VaultError(f"The private location must be an absolute path, not {raw!r}.")
    resolved = candidate.resolve(strict=False)
    root = project_root.resolve(strict=False)
    if _inside(resolved, root) or _inside(resolved / SOURCES, root):
        raise VaultError(
            f"{resolved} is inside the project's directory ({root}). A private entry kept there "
            "could be committed with the repository; choose a folder outside it."
        )
    for name, directory in other_projects:
        other = directory.resolve(strict=False)
        if _inside(resolved, other):
            raise VaultError(
                f"{resolved} is inside the directory of another project, {name} ({other}). A "
                "private entry kept there could be committed with that repository; choose a "
                "folder outside every project."
            )
    work_tree = _git_work_tree(resolved) if choosing else None
    if work_tree is not None:
        raise VaultError(
            f"{resolved} is inside a git work tree ({work_tree}). A private entry kept there "
            "could be committed with that repository; choose a folder outside it."
        )
    existing = next((p for p in (resolved, *resolved.parents) if p.exists()), None)
    if existing is None:
        # F717: not even its drive or share is there, so the first private write would fail. At a
        # write, the location chosen earlier has gone away (a drive unplugged): a conflict.
        raise VaultError(
            f"The private location {resolved} is not reachable: {resolved.anchor or resolved} "
            "does not exist on this machine (a drive or network share that is not present?).",
            status=400 if choosing else 409,
        )
    if not existing.is_dir():
        raise VaultError(
            f"The private location {resolved} cannot be a folder: {existing} is a file."
        )
    return resolved


async def _other_private_locations(
    db: AsyncSession, project_id: str
) -> List[Tuple[str, str, Path]]:
    """Every other project's effective private location: (id, name, location)."""
    rows = await db.execute(
        select(Project.id, Project.name, VaultSettings.private_location)
        .outerjoin(VaultSettings, VaultSettings.project_id == Project.id)
        .where(Project.id != project_id)
    )
    return [
        (other_id, name, Path(chosen) if chosen else default_private_location(other_id))
        for other_id, name, chosen in rows
    ]


def _shared_with(location: Path, others: Iterable[Tuple[str, str, Path]]) -> Optional[str]:
    """The project (name and id) whose private location equals, holds or lies in *location*."""
    for other_id, name, theirs in others:
        if _inside(location, theirs) or _inside(theirs, location):
            return f"{name} ({other_id})"
    return None


async def remove_private_entries(db: AsyncSession, project_id: str) -> None:
    """Remove *project_id*'s private vault entries, for a delete that asks (fix-D1, F592).

    At the Hub's default location the project's whole folder goes; at a location the operator
    chose, only the vault's own folders, and the folder itself if that leaves it empty, because the
    operator may keep other things there. A location equal to, inside or containing another
    project's is refused (`VaultError`, 409) before anything is removed: private files carry no
    project id, so removing them there would remove the other project's too. A removal that fails
    raises `OSError`; the caller deletes no record then, so the operator can retry."""
    row = await db.get(VaultSettings, project_id)
    location = Path(_listed_settings(project_id, row)["effective_private_location"])
    sharer = _shared_with(location, await _other_private_locations(db, project_id))
    if sharer is not None:
        raise VaultError(
            f"The private location {location} is shared with project {sharer}, and its private "
            "files do not say which project they belong to. Delete this project keeping its "
            "private entries, or choose a separate location for one of them first.",
            status=409,
        )
    if not location.exists():
        return
    if row is None or row.private_location is None:
        _remove_tree(location)
        return
    for folder in (SOURCES, FACTS, CONTRADICTIONS, REPORTS):
        if (location / folder).exists():
            _remove_tree(location / folder)
    with contextlib.suppress(OSError):
        location.rmdir()  # only when empty: whatever else the operator keeps there stays


def _remove_tree(path: Path) -> None:
    """`shutil.rmtree`, clearing a read-only bit Windows leaves on a file before giving up."""

    def writable_then_retry(function: Any, target: str, _exc: Any) -> None:
        os.chmod(target, 0o700)
        function(target)

    shutil.rmtree(path, onerror=writable_then_retry)


def _listed_settings(project_id: str, row: Optional[VaultSettings]) -> Dict[str, Any]:
    chosen = row.private_location if row is not None else None
    return {
        "private_location": chosen,
        "effective_private_location": chosen or str(default_private_location(project_id)),
        "default_visibility": row.default_visibility if row is not None else DEFAULT_VISIBILITY,
        # How many lessons every turn's index lists (`every-turn-carries-a-small-vault-index`);
        # chosen through `vault_pins.set_size`, which refuses any other value.
        "index_size": (row.index_size if row is not None else None) or "medium",
    }


async def get_settings(db: AsyncSession, project_id: str) -> Dict[str, Any]:
    return _listed_settings(project_id, await db.get(VaultSettings, project_id))


async def set_settings(
    db: AsyncSession, project_id: str, project_root: Path, fields: Dict[str, Any]
) -> Dict[str, Any]:
    """Store what *fields* names (omitted means unchanged, a null location means the default).
    Everything is checked before anything is stored, so a refusal changes nothing."""
    values: Dict[str, Any] = {}
    if "default_visibility" in fields:
        visibility = fields["default_visibility"]
        if visibility not in VISIBILITIES:
            raise VaultError(f"default_visibility must be tracked or private, not {visibility!r}.")
        values["default_visibility"] = visibility
    if "private_location" in fields:
        raw = fields["private_location"]
        others: List[Tuple[str, Path]] = []
        if raw is not None:
            rows = await db.execute(
                select(Project.name, Project.working_directory).where(
                    Project.id != project_id, Project.working_directory.isnot(None)
                )
            )
            others = [(name, Path(directory)) for name, directory in rows]
        values["private_location"] = (
            None
            if raw is None
            else str(check_private_location(raw, project_root, others, choosing=True))
        )
        # F683: private files carry no project id, so a location another project already uses
        # (its chosen one or its default folder) would show each project the other's entries.
        location = (
            Path(values["private_location"])
            if raw is not None
            else default_private_location(project_id)
        )
        sharer = _shared_with(location, await _other_private_locations(db, project_id))
        if sharer is not None:
            raise VaultError(
                f"The private location {location} is already used by project {sharer}, or holds "
                "or lies inside its location. Private entries do not say which project they "
                "belong to, so each project would read the other's; choose a separate folder."
            )
    row = await db.get(VaultSettings, project_id)
    if row is None:
        row = VaultSettings(project_id=project_id, default_visibility=DEFAULT_VISIBILITY)
        db.add(row)
    for key, value in values.items():
        setattr(row, key, value)
    await db.flush()
    return _listed_settings(project_id, row)


# ---------------------------------------------------------------------------
# Records and the map
# ---------------------------------------------------------------------------


def tracked_root(project_root: Path) -> str:
    return str(project_root / TRACKED_DIRECTORY)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _load(raw: Optional[bytes], entry_id: str) -> Optional[Dict[str, Any]]:
    """A JSON record naming *entry_id* with a known visibility, or None."""
    if raw is None:
        return None
    try:
        meta = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("id") != entry_id:
        return None
    if meta.get("visibility") not in VISIBILITIES or not isinstance(meta.get("created_at"), str):
        return None
    return meta


def _meta(raw: Optional[bytes], entry_id: str) -> Optional[Dict[str, Any]]:
    """A source's metadata, or None for anything that is not one of ours."""
    meta = _load(raw, entry_id)
    if meta is None or not all(isinstance(meta.get(key), str) for key in ("name", "type")):
        return None
    return meta


def _citation_ok(citation: Any) -> bool:
    return (
        isinstance(citation, dict)
        and isinstance(citation.get("source"), str)
        and isinstance(citation.get("quote"), str)
        and isinstance(citation.get("line_start"), int)
        and isinstance(citation.get("line_end"), int)
    )


def _fact_meta(raw: Optional[bytes], entry_id: str) -> Optional[Dict[str, Any]]:
    """A fact's record or stub, or None. A record holds a claim; a stub holds only `sources`."""
    meta = _load(raw, entry_id)
    if meta is None:
        return None
    sources = meta.get("sources")
    if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
        return None
    if "claim" in meta:
        citations = meta.get("citations")
        if not isinstance(meta["claim"], str) or not isinstance(citations, list):
            return None
        if not citations or not all(_citation_ok(c) for c in citations):
            return None
    return meta


def _ids(root: str, directory: str = SOURCES, pattern: "re.Pattern[str]" = _ID_RE) -> List[str]:
    return [
        name[: -len(".json")]
        for name in storage.list(root, directory)
        if name.endswith(".json") and pattern.match(name[: -len(".json")])
    ]


def _opening(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return " ".join(lines)[:OPENING_CHARS]


#: What the build retrospective records as `made_by` on the source it adds; and, for one it added
#: before it recorded that, the `added_by` and the name it wrote then.
LESSON_JOB = "build-retrospective"
_LESSON_ADDED_BY = "manager"
_LESSON_NAME_PREFIX = "Build retrospective of "


def source_is_lesson(meta: Dict[str, Any]) -> bool:
    """Whether a source is a lesson: a `lesson` item, or a build-retrospective document of lessons,
    computed on read and never stored. A retrospective's that records `made_by` says so itself; an
    older one is the manager's with the retrospective's name. Every add since records `made_by`
    (the agent or the operator, `vault_intake.add_all`), so the older rule reaches only sources
    with none: an agent named `manager` adding a file named like a retrospective is not marked,
    and the name alone never marks the operator's."""
    if meta.get("type") == LESSON:
        return True
    made_by = meta.get("made_by")
    if isinstance(made_by, dict):
        return made_by.get("job") == LESSON_JOB
    name = meta.get("name")
    return (
        meta.get("added_by") == _LESSON_ADDED_BY
        and isinstance(name, str)
        and name.startswith(_LESSON_NAME_PREFIX)
    )


def lesson_state(meta: Dict[str, Any]) -> Optional[str]:
    """A lesson item's state, None for any other source."""
    block = meta.get("lesson") if meta.get("type") == LESSON else None
    return block.get("state") if isinstance(block, dict) else None


def _strings(value: Any, field: str) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise VaultError(f"A lesson's {field} is a list of non-empty strings.")
    return [v.strip() for v in value]


def _optional_text(value: Any, field: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise VaultError(f"A lesson's {field} is text or null.")
    return value.strip() or None


def check_lesson(block: Any) -> Dict[str, Any]:
    """A lesson's meta block (the design's Contract), checked and normalised, or `VaultError`.
    Refused without a trigger naming at least one of paths, a capability or a reason class, a
    rule, a reason, at least one citation, a known state and origin, or a last-validated day.
    Whether a citation resolves is the challenger's to judge, not the store's."""
    if not isinstance(block, dict):
        raise VaultError("A lesson needs its lesson block.")
    state = block.get("state")
    if state not in LESSON_STATES:
        raise VaultError(f"A lesson's state is one of {', '.join(LESSON_STATES)}, not {state!r}.")
    trigger = block.get("trigger")
    if not isinstance(trigger, dict):
        raise VaultError("A lesson needs a trigger: paths, a capability or reason classes.")
    paths = _strings(trigger.get("paths") or [], "trigger paths")
    capability = _optional_text(trigger.get("capability"), "trigger capability")
    reason_classes = _strings(trigger.get("reason_classes") or [], "trigger reason classes")
    if not paths and capability is None and not reason_classes:
        raise VaultError(
            "A lesson's trigger names at least one of paths, a capability or a reason class."
        )
    rule, reason = block.get("rule"), block.get("reason")
    if not isinstance(rule, str) or not rule.strip():
        raise VaultError("A lesson needs a rule.")
    if not isinstance(reason, str) or not reason.strip():
        raise VaultError("A lesson needs the reason for its rule.")
    cites = _strings(block.get("cites") or [], "citations")
    if not cites:
        raise VaultError("A lesson needs at least one citation to a Hub record.")
    origin = block.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") not in LESSON_ORIGINS:
        raise VaultError(f"A lesson's origin kind is one of {', '.join(LESSON_ORIGINS)}.")
    repeats = block.get("repeats") or []
    if not isinstance(repeats, list) or not all(
        isinstance(r, dict) and isinstance(r.get("build"), str) for r in repeats
    ):
        raise VaultError("A lesson's repeats are a list of {build, entry, at}.")
    helped = block.get("helped") or []
    if not isinstance(helped, list) or not all(
        isinstance(h, dict) and isinstance(h.get("build"), str) for h in helped
    ):
        raise VaultError("A lesson's helped entries are a list of {build, task, run, at}.")
    for key in ("challenge", "closed"):
        if block.get(key) is not None and not isinstance(block.get(key), dict):
            raise VaultError(f"A lesson's {key} is an object or null.")
    last_validated = block.get("last_validated")
    if not isinstance(last_validated, str):
        raise VaultError("A lesson needs the day it was last validated, YYYY-MM-DD.")
    check_dated(last_validated)
    return {
        "state": state,
        "trigger": {"paths": paths, "capability": capability, "reason_classes": reason_classes},
        "rule": rule.strip(),
        "reason": reason.strip(),
        "example": _optional_text(block.get("example"), "example"),
        "cites": cites,
        "origin": {
            "kind": origin["kind"],
            **{
                key: _optional_text(origin.get(key), f"origin {key}")
                for key in ("build", "task", "transition", "source")
            },
        },
        "repeats": [dict(r) for r in repeats],
        "helped": [dict(h) for h in helped],
        "challenge": block.get("challenge"),
        "closed": block.get("closed"),
        "last_validated": last_validated,
    }


def _fact_is_lesson(fact: "_Fact", records: Dict[str, "_Record"]) -> bool:
    """A fact every cited source of which is a lesson; one citing any other source is not."""
    sources = fact.meta["sources"]
    return bool(sources) and all(
        s in records and source_is_lesson(records[s].meta) for s in sources
    )


class _Record:
    def __init__(self, meta: Dict[str, Any], text_root: Optional[str]) -> None:
        self.meta = meta
        self.text_root = text_root  # None: the text is not on this machine

    def text(self) -> Optional[str]:
        if self.text_root is None:
            return None
        raw = storage.read(self.text_root, f"{SOURCES}/{self.meta['id']}.md")
        return None if raw is None else raw.decode("utf-8", errors="replace")

    @property
    def media_type(self) -> str:
        return self.meta.get("media_type") or TEXT_MEDIA_TYPE

    @property
    def file_kind(self) -> Optional[Tuple[str, str]]:
        """A file source's extension and the word for it, or None for a text source."""
        known = FILE_TYPES.get(self.media_type)
        return None if known is None else (known[0], known[2])

    def file_bytes(self) -> Optional[bytes]:
        """A file source's bytes, None for a text source or one held on another machine."""
        kind = self.file_kind
        if kind is None or self.text_root is None:
            return None
        return storage.read(self.text_root, f"{SOURCES}/{self.meta['id']}.{kind[0]}")

    def version(self) -> Optional[str]:
        """A hash of the source's current text (a file source: its bytes), None when they are not
        on this machine. Computed from the files, so it cannot drift from them (D2)."""
        if self.text_root is None:
            return None
        kind = self.file_kind
        raw = storage.read(
            self.text_root, f"{SOURCES}/{self.meta['id']}.{'md' if kind is None else kind[0]}"
        )
        return None if raw is None else hashlib.sha256(raw).hexdigest()

    @property
    def archived(self) -> bool:
        return isinstance(self.meta.get("archived_at"), str)

    def stale(self) -> bool:
        """Whether the source changed after its facts were drawn: its version is not the one a
        distillation last recorded (D4). A source never changed since this was kept is not stale."""
        drawn = self.meta.get("distilled_version")
        if not isinstance(drawn, str):
            return False
        current = self.version()
        return current is not None and current != drawn

    def listed(self, text: Optional[str]) -> Dict[str, Any]:
        meta = self.meta
        return {
            "id": meta["id"],
            "kind": "source",
            "name": meta["name"],
            "type": meta["type"],
            "media_type": self.media_type,
            "visibility": meta["visibility"],
            "created_at": meta["created_at"],
            "dated": meta.get("dated"),
            "holder": meta.get("holder"),
            # The agent whose run added it by path (`agents-add-files-to-the-vault-by-path`);
            # None for the operator's own uploads and every source written before it.
            "added_by": meta.get("added_by"),
            "lesson": source_is_lesson(meta),
            "archived": self.archived,
            "archived_at": meta.get("archived_at"),
            "available": text is not None,
            "opening": None if text is None else _opening(text),
        }


class _Fact:
    def __init__(self, meta: Dict[str, Any], root: str) -> None:
        self.meta = meta
        self.root = root  # where its record (or, for a stub, the stub) lives

    @property
    def claim(self) -> Optional[str]:
        return self.meta.get("claim")

    def archived(self, records: Dict[str, "_Record"]) -> bool:
        """Whether every source it cites is archived (D7); a fact citing a source that is not
        archived, or not known, is not."""
        sources = self.meta["sources"]
        return bool(sources) and all(s in records and records[s].archived for s in sources)

    def listed(
        self,
        flags: Optional[Dict[str, Any]] = None,
        *,
        stale: bool = False,
        archived: bool = False,
        lesson: bool = False,
    ) -> Dict[str, Any]:
        """As the map lists it, with *flags* (disputed, presumed, superseded_by) derived from the
        contradictions that cite it. *stale*: a source of it changed after it was drawn. *lesson*:
        every source it cites is a build-retrospective lesson."""
        meta, claim = self.meta, self.claim
        marks = dict(flags or _UNDISPUTED)
        marks["stale"] = stale and not meta.get("superseded_at")
        if meta.get("superseded_at"):
            # A distillation that did not keep it; a decision's or a correction's mark wins.
            marks["superseded_by"] = marks.get("superseded_by") or meta.get("superseded_by")
        return {
            **marks,
            "superseded_at": meta.get("superseded_at"),
            "id": meta["id"],
            "kind": "fact",
            "name": claim[:MAX_NAME_CHARS] if claim else "A private fact",
            "type": "fact",
            "lesson": lesson,
            "archived": archived,
            "visibility": meta["visibility"],
            "created_at": meta["created_at"],
            "holder": meta.get("holder"),
            "available": claim is not None,
            "opening": claim,
            "sources": list(meta["sources"]),
        }


def _records(project_root: Path, private_root: Path) -> Dict[str, _Record]:
    tracked, private = tracked_root(project_root), str(private_root)
    records: Dict[str, _Record] = {}
    # Private entries held here first: their full record wins over this repository's stub of them.
    for entry_id in _ids(private):
        meta = _meta(storage.read(private, f"{SOURCES}/{entry_id}.json"), entry_id)
        if meta is not None and meta["visibility"] == "private":
            records[entry_id] = _Record(meta, private)
    for entry_id in _ids(tracked):
        if entry_id in records:
            continue
        meta = _meta(storage.read(tracked, f"{SOURCES}/{entry_id}.json"), entry_id)
        if meta is not None:
            records[entry_id] = _Record(meta, tracked if meta["visibility"] == "tracked" else None)
    return records


def _facts(project_root: Path, private_root: Path) -> Dict[str, _Fact]:
    """Every fact, private records held here winning over their stubs, as for sources."""
    tracked, private = tracked_root(project_root), str(private_root)
    facts: Dict[str, _Fact] = {}
    for fact_id in _ids(private, FACTS, _FACT_ID_RE):
        meta = _fact_meta(storage.read(private, f"{FACTS}/{fact_id}.json"), fact_id)
        if meta is not None and meta["visibility"] == "private" and "claim" in meta:
            facts[fact_id] = _Fact(meta, private)
    for fact_id in _ids(tracked, FACTS, _FACT_ID_RE):
        if fact_id in facts:
            continue
        meta = _fact_meta(storage.read(tracked, f"{FACTS}/{fact_id}.json"), fact_id)
        if meta is None:
            continue
        if meta["visibility"] == "private":
            # Only ever a stub here: a claim found in the repository for a private fact is
            # not shown as though it were tracked.
            meta = {key: meta[key] for key in _FACT_STUB_KEYS if key in meta}
        facts[fact_id] = _Fact(meta, tracked)
    return facts


def fact_ids(project_root: Path, private_root: Path) -> set:
    """The id of every fact the vault holds, whatever became of it: archived, superseded, or a
    private one known here only by its stub."""
    return set(_facts(project_root, private_root))


def _source_date(meta: Dict[str, Any]) -> str:
    """When a source was said: its `dated`, else the day it was uploaded."""
    dated = meta.get("dated")
    return dated if isinstance(dated, str) and dated else meta["created_at"][:10]


def _fact_order(fact: _Fact, records: Dict[str, _Record]) -> Tuple[str, str, str]:
    """What makes one fact newer than another: its source's date, then its source's upload, then
    its own. A fact whose sources are absent counts by its own creation."""
    source = next((records[s] for s in fact.meta["sources"] if s in records), None)
    created = fact.meta["created_at"]
    if source is None:
        return created[:10], created, created
    return _source_date(source.meta), source.meta["created_at"], created


def dated_facts(
    project_root: Path, private_root: Path, *, current_only: bool = False
) -> List[Dict[str, Any]]:
    """Every fact whose claim is on this machine, latest-dated first: its id, claim, sources,
    visibility, date, and `order`, the key that decides which side of a contradiction is
    presumed. With *current_only*, those a decision or a corrected report has superseded are
    left out."""
    records = _records(project_root, private_root)
    superseded = (
        {
            fact_id
            for fact_id, mark in _all_flags(project_root, private_root).items()
            if mark["superseded_by"]
        }
        if current_only
        else set()
    )
    listed = []
    for fact in _facts(project_root, private_root).values():
        if fact.claim is None or fact.meta["id"] in superseded or fact.archived(records):
            continue
        order = _fact_order(fact, records)
        listed.append(
            {
                "id": fact.meta["id"],
                "claim": fact.claim,
                "sources": list(fact.meta["sources"]),
                "visibility": fact.meta["visibility"],
                "date": order[0],
                "order": order,
            }
        )
    return sorted(listed, key=lambda fact: (fact["order"], fact["id"]), reverse=True)


def _is_stale(fact: _Fact, records: Dict[str, _Record]) -> bool:
    """Whether a source of *fact* changed after the fact was drawn."""
    return any(s in records and records[s].stale() for s in fact.meta["sources"])


def _newest_first(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(entries, key=lambda entry: (entry["created_at"], entry["id"]), reverse=True)


def build_map(
    project_root: Path, private_root: Path, *, promoted_lessons_only: bool = False
) -> List[Dict[str, Any]]:
    """Every source, newest first, each followed by the facts that cite it, newest first. A fact
    whose sources are all absent is listed at the end. Facts carry their derived flags. An archived
    source, and a fact whose cited sources are all archived, are left out (D7).

    *promoted_lessons_only* (the agents' map) leaves out every lesson item that is not
    `promoted`, as the agents' search does by default: an agent reaches a candidate, rejected or
    retired lesson only by asking `vault_search` for that state (`lessons-are-items-with-a-
    trigger-scope-and-life-cycle` FR-12)."""
    records = _records(project_root, private_root)
    sources = _newest_first(
        [
            record.listed(record.text())
            for record in records.values()
            if not record.archived
            and not (promoted_lessons_only and lesson_state(record.meta) not in (None, "promoted"))
        ]
    )
    flags = _all_flags(project_root, private_root)
    facts = _newest_first(
        [
            fact.listed(
                flags.get(fact_id),
                stale=_is_stale(fact, records),
                lesson=_fact_is_lesson(fact, records),
            )
            for fact_id, fact in _facts(project_root, private_root).items()
            if not fact.archived(records)
        ]
    )
    known = {source["id"] for source in sources}
    under: Dict[str, List[Dict[str, Any]]] = {}
    orphans: List[Dict[str, Any]] = []
    for fact in facts:
        home = next((s for s in fact["sources"] if s in known), None)
        (under.setdefault(home, []) if home else orphans).append(fact)
    listed: List[Dict[str, Any]] = []
    for source in sources:
        listed.append(source)
        listed.extend(under.get(source["id"], []))
    return listed + orphans


MAP_PAGE = 50


def page_map(
    entries: List[Dict[str, Any]],
    *,
    cursor: Optional[str] = None,
    kind: Optional[str] = None,
    type: Optional[str] = None,  # noqa: A002 -- the filter's own name
    since: Optional[str] = None,
    source: Optional[str] = None,
) -> Dict[str, Any]:
    """One page of *entries* (the map in the order it is shown) for an agent: at most `MAP_PAGE`
    of those passing the filters, `total` under them, and `next_cursor` for the next page (null on the
    last). A cursor is the offset the page starts at; reading every page in turn returns each entry
    once. Raises VaultError (400) for a filter or cursor that is not one."""
    _check_filters(kind, type, since, source)
    try:
        start = int(cursor) if cursor not in (None, "") else 0
        if start < 0:
            raise ValueError
    except ValueError:
        raise VaultError(f"cursor must be one a map page gave, not {cursor!r}.") from None
    dates = {
        e["id"]: (e.get("dated") or e["created_at"][:10]) for e in entries if e["kind"] == "source"
    }

    def day(entry: Dict[str, Any]) -> str:
        if entry["kind"] == "source":
            return dates[entry["id"]]
        home = next((s for s in entry.get("sources", []) if s in dates), None)
        return dates[home] if home else entry["created_at"][:10]

    kept = [
        e
        for e in entries
        if (kind is None or e["kind"] == kind)
        and (type is None or e["type"] == type)
        and (since is None or day(e) >= since)
        and (source is None or e["id"] == source or source in e.get("sources", []))
    ]
    end = start + MAP_PAGE
    return {
        "entries": kept[start:end],
        "total": len(kept),
        "next_cursor": str(end) if end < len(kept) else None,
    }


MIN_SEARCH_CHARS = 2
SEARCH_LINES = 3
SEARCH_LINE_CHARS = 300


def search_text(project_root: Path, private_root: Path, query: str) -> List[Dict[str, Any]]:
    """Each source agents can read whose text holds *query*, ignoring case: how many lines match
    and the first three as {line, text}, 1-based, newest source first. Archived sources and text
    held on another machine are left out. Raises VaultError (400) for a query under two characters.
    """
    needle = query.strip().casefold()
    if len(needle) < MIN_SEARCH_CHARS:
        raise VaultError(f"A search needs at least {MIN_SEARCH_CHARS} characters.")
    hits: List[Dict[str, Any]] = []
    for record in _records(project_root, private_root).values():
        if record.archived:
            continue
        text = record.text()
        if text is None or needle not in text.casefold():
            continue
        found = [
            (number, line.strip())
            for number, line in enumerate(text.splitlines(), start=1)
            if needle in line.casefold()
        ]
        if not found:
            continue
        hits.append(
            {
                "source": record.meta["id"],
                "total": len(found),
                "lines": [{"line": n, "text": _around(t, needle)} for n, t in found[:SEARCH_LINES]],
                "_created": (record.meta["created_at"], record.meta["id"]),
            }
        )
    hits.sort(key=lambda hit: hit["_created"], reverse=True)
    for hit in hits:
        del hit["_created"]
    return hits


def _around(line: str, needle: str) -> str:
    """*line* cut to SEARCH_LINE_CHARS around its first match of *needle*, a third of the room
    before it, so a match deep in a long line is still in the text the UI marks."""
    if len(line) <= SEARCH_LINE_CHARS:
        return line
    at = max(0, line.casefold().find(needle))
    start = max(0, min(at - SEARCH_LINE_CHARS // 3, len(line) - SEARCH_LINE_CHARS))
    return line[start : start + SEARCH_LINE_CHARS]


# ---------------------------------------------------------------------------
# The agents' search
# ---------------------------------------------------------------------------

SEARCH_HITS = 5
HIT_TEXT_CHARS = 300
SEARCH_KINDS = ("source", "fact")
_TERM_RE = re.compile(r"\w+")
# A match in a fact's claim, an alias or a source's name weighs this against one only in a
# source's body.
_STRONG, _BODY = 2.0, 1.0


def _terms(needle: str) -> List[str]:
    """The query's distinct words of two characters or more, in order; the whole query when it has
    none (a query of punctuation, or of one-letter words)."""
    terms: List[str] = []
    for word in _TERM_RE.findall(needle):
        if len(word) >= MIN_SEARCH_CHARS and word not in terms:
            terms.append(word)
    return terms or [needle]


def _aliases(meta: Dict[str, Any]) -> List[str]:
    aliases = meta.get("aliases")
    if not isinstance(aliases, list):
        return []
    return [alias for alias in aliases if isinstance(alias, str)]


MAX_ALIASES = 5
MAX_ALIAS_CHARS = 60


def fact_aliases(claim: str, proposed: Iterable[Any]) -> List[str]:
    """Of *proposed*, the aliases a fact with *claim* may carry, at most `MAX_ALIASES`, in order:
    each a short word or phrase, of at most `MAX_ALIAS_CHARS`, holding a word of two characters or
    more that the claim does not already hold. Search matches a word wherever it occurs in the
    claim's text, so an alias all of whose words the claim holds would find nothing new; that is
    what "already in its claim" means. Duplicates, ignoring case and spacing, are dropped. This is
    the rule whatever a model answered (`agents-can-search-and-navigate-the-vault` FR-8, FR-9)."""
    folded_claim = " ".join((claim or "").split()).casefold()
    kept: List[str] = []
    seen: Set[str] = set()
    for alias in proposed or []:
        if not isinstance(alias, str):
            continue
        text = " ".join(alias.split())
        folded = text.casefold()
        if not text or len(text) > MAX_ALIAS_CHARS or folded in seen:
            continue
        words = [w for w in _TERM_RE.findall(folded) if len(w) >= MIN_SEARCH_CHARS]
        if not any(word not in folded_claim for word in words):
            continue
        seen.add(folded)
        kept.append(text)
        if len(kept) == MAX_ALIASES:
            break
    return kept


class _Candidate(NamedTuple):
    id: str
    kind: str
    type: str
    text: str
    date: Tuple[str, str, str]
    sources: Tuple[str, ...]
    lesson: bool
    # A lesson item's state; None for every other entry.
    state: Optional[str]
    # (where, case-folded text, strong), searched in order: the first that holds a term is where
    # it matched.
    fields: Tuple[Tuple[str, str, bool], ...]


_Found = List[Tuple[str, str, bool]]


def _candidates(project_root: Path, private_root: Path) -> List[_Candidate]:
    """Every entry a search may answer: sources whose text is on this machine and facts whose
    claim is, none of them archived."""
    records = _records(project_root, private_root)
    listed: List[_Candidate] = []
    for record in records.values():
        meta = record.meta
        text = None if record.archived else record.text()
        if text is None:
            continue
        listed.append(
            _Candidate(
                id=meta["id"],
                kind="source",
                type=meta["type"],
                text=meta["name"],
                date=(_source_date(meta), meta["created_at"], meta["created_at"]),
                sources=(meta["id"],),
                lesson=source_is_lesson(meta),
                state=lesson_state(meta),
                fields=(("name", meta["name"].casefold(), True), ("text", text.casefold(), False)),
            )
        )
    for fact in _facts(project_root, private_root).values():
        claim = fact.claim
        if claim is None or fact.archived(records):
            continue
        listed.append(
            _Candidate(
                id=fact.meta["id"],
                kind="fact",
                type="fact",
                text=claim,
                date=_fact_order(fact, records),
                sources=tuple(fact.meta["sources"]),
                lesson=_fact_is_lesson(fact, records),
                state=None,
                fields=(
                    ("text", claim.casefold(), True),
                    ("alias", "\n".join(_aliases(fact.meta)).casefold(), True),
                ),
            )
        )
    return listed


def _matches(candidate: _Candidate, terms: List[str]) -> _Found:
    """Each term *candidate* holds, as (term, where, strong)."""
    found = []
    for term in terms:
        for where, text, strong in candidate.fields:
            if term in text:
                found.append((term, where, strong))
                break
    return found


def _check_filters(
    kind: Optional[str],
    type: Optional[str],
    since: Optional[str],
    source: Optional[str],
    state: Optional[str] = None,
) -> None:
    if state is not None and state not in LESSON_STATES:
        raise VaultError(f"state must be one of {', '.join(LESSON_STATES)}, not {state!r}.")
    if kind is not None and kind not in SEARCH_KINDS:
        raise VaultError(f"kind must be source or fact, not {kind!r}.")
    types = TYPES + ("fact",)
    if type is not None and type not in types:
        raise VaultError(f"type must be one of {', '.join(types)}, not {type!r}.")
    if since is not None:
        try:
            check_dated(since)
        except VaultError:
            raise VaultError(
                f"since must be a day written YYYY-MM-DD, such as 2026-09-01, not {since!r}."
            ) from None
    if source is not None and not _ID_RE.match(source):
        raise VaultError(f"source must be a source id, src- and 12 hex characters, not {source!r}.")


def _passes(
    candidate: _Candidate,
    kind: Optional[str],
    type: Optional[str],
    since: Optional[str],
    source: Optional[str],
    state: Optional[str] = None,
) -> bool:
    """Whether *candidate* passes the filters. A lesson item passes only when promoted, unless
    *state* asks for another; with *state*, only lessons in it pass, and other entries as before
    (`lessons-are-items-with-a-trigger-scope-and-life-cycle` D7)."""
    if candidate.state is not None and candidate.state != (state or "promoted"):
        return False
    return (
        (kind is None or candidate.kind == kind)
        and (type is None or candidate.type == type)
        and (since is None or candidate.date[0] >= since)
        and (source is None or source in candidate.sources)
    )


_WHERE_WORDS = {"text": "its text", "alias": "an alias", "name": "its name"}


def _why(candidate: _Candidate, found: _Found) -> str:
    """The hit's reason line, from what matched and what the entry is; no model writes it."""
    places: Dict[str, List[str]] = {}
    for term, where, _strong in found:
        places.setdefault(where, []).append(repr(term))
    said = "; ".join(f"{', '.join(terms)} in {_WHERE_WORDS[w]}" for w, terms in places.items())
    if candidate.state is not None:
        return f"Matched {said}: a {candidate.state} lesson, dated {candidate.date[0]}."
    lesson = ", a build-retrospective lesson" if candidate.lesson else ""
    if candidate.kind == "fact":
        what = f"a fact{lesson}, citing {', '.join(candidate.sources)}"
    else:
        what = f"a {candidate.type} source{lesson}, dated {candidate.date[0]}"
    return f"Matched {said}: {what}."


def _passage_pointers(
    project_root: Path, private_root: Path, citations: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Each citation as `{source, line_start, line_end, offset}`, where `offset` is the character
    offset into the source's text at which the cited quote begins: what `read_entry` takes. The
    quote is looked for from its first line on; failing that, the offset is that line's start."""
    records = _records(project_root, private_root)
    texts: Dict[str, Optional[str]] = {}
    pointers = []
    for c in citations:
        source = c["source"]
        if source not in texts:
            record = records.get(source)
            texts[source] = record.text() if record is not None else None
        text = texts[source]
        offset = 0
        if text is not None:
            line_start = 0
            for _ in range(max(c["line_start"], 1) - 1):
                newline = text.find("\n", line_start)
                if newline < 0:
                    break
                line_start = newline + 1
            found = text.find(c["quote"], line_start)
            offset = found if found >= 0 else line_start
        pointers.append(
            {
                "source": source,
                "line_start": c["line_start"],
                "line_end": c["line_end"],
                "offset": offset,
            }
        )
    return pointers


def search_entries(
    project_root: Path,
    private_root: Path,
    query: str,
    *,
    kind: Optional[str] = None,
    type: Optional[str] = None,  # noqa: A002 -- the filter's own name
    since: Optional[str] = None,
    source: Optional[str] = None,
    state: Optional[str] = None,
) -> Dict[str, Any]:
    """The agents' search: at most five sources and facts matching *query*, best first, as
    `{hits, total}`, and `unfiltered_total` when filters were given and nothing passed them.

    An entry matches when it holds any of the query's words, ignoring case, in a source's name or
    text or a fact's claim or aliases. More distinct words matched comes first; then a rarer word,
    and a match in a claim, an alias or a name rather than only in a source's body, weigh more;
    then the newer entry. Being a lesson weighs nothing either way. Archived entries and text held
    on another machine are never answered. A lesson item is answered only when promoted, unless
    *state* names another state (D7). Raises VaultError (400) for a query under two characters,
    or a filter that is not one."""
    needle = (query or "").strip().casefold()
    if len(needle) < MIN_SEARCH_CHARS:
        raise VaultError(f"A search needs at least {MIN_SEARCH_CHARS} characters.")
    _check_filters(kind, type, since, source, state)
    terms = _terms(needle)
    candidates = _candidates(project_root, private_root)
    matched = [(c, found) for c in candidates if (found := _matches(c, terms))]
    # A rarer word weighs more: a smoothed inverse document frequency over what may be answered.
    held = {
        term: sum(1 for _c, f in matched if any(t == term for t, _w, _s in f)) for term in terms
    }
    weight = {t: math.log((len(candidates) + 1) / (held[t] + 1)) + 1.0 for t in terms}
    passed = [(c, found) for c, found in matched if _passes(c, kind, type, since, source, state)]

    def rank(item: Tuple[_Candidate, _Found]) -> Tuple[Any, ...]:
        candidate, found = item
        weighed = sum(weight[t] * (_STRONG if strong else _BODY) for t, _w, strong in found)
        return (len(found), round(weighed, 9), candidate.date, candidate.id)

    passed.sort(key=rank, reverse=True)
    # Facts lead: a stable partition keeps the ranking within facts and within the rest.
    passed = [i for i in passed if i[0].kind == "fact"] + [i for i in passed if i[0].kind != "fact"]
    facts = _facts(project_root, private_root)
    hits = []
    for candidate, found in passed[:SEARCH_HITS]:
        hit: Dict[str, Any] = {
            "id": candidate.id,
            "kind": candidate.kind,
            "text": candidate.text[:HIT_TEXT_CHARS],
            "lesson": candidate.lesson,
            "matched": [{"term": t, "where": where} for t, where, _strong in found],
            "why": _why(candidate, found),
        }
        if candidate.kind == "fact":
            hit["cites"] = list(candidate.sources)
            hit["citations"] = _passage_pointers(
                project_root, private_root, facts[candidate.id].meta["citations"]
            )
        if candidate.state is not None:
            hit["state"] = candidate.state
        hits.append(hit)
    answer: Dict[str, Any] = {"hits": hits, "total": len(passed)}
    if not passed and any(value is not None for value in (kind, type, since, source, state)):
        answer["unfiltered_total"] = len(matched)
    return answer


def private_text_is(holder: Optional[str]) -> str:
    """Where a private entry's missing text is, as a clause: held on its holder, or, when the
    holder is this machine, not at its private location (F617: "held on TITAN, not on this
    machine" on TITAN itself, after the entry was removed)."""
    if holder and holder == holder_name():
        return (
            "its text is not at this machine's private location (it was removed, or the private "
            "location changed)"
        )
    return f"its text is held on {holder or 'another machine'}, not on this machine"


def _held_elsewhere(holder: Optional[str]) -> str:
    return f"This entry is private and {private_text_is(holder)}. Ask the operator for it if you need it."


def _lines(citation: Dict[str, Any]) -> str:
    start, end = citation["line_start"], citation["line_end"]
    return f"line {start}" if start == end else f"lines {start}-{end}"


def _card(meta: Dict[str, Any]) -> str:
    """A fact as an agent reads it: the claim, then where each quote is in its source."""
    cited = "\n".join(f'- {c["source"]}, {_lines(c)}: "{c["quote"]}"' for c in meta["citations"])
    aliases = _aliases(meta)
    also = f"Aliases: {'; '.join(aliases)}\n" if aliases else ""
    return f"Fact: {meta['claim']}\n{also}\nCited from:\n{cited}\n"


def _said(fact_id: Optional[str], facts: Dict[str, _Fact]) -> str:
    fact = facts.get(fact_id) if fact_id else None
    claim = fact.claim if fact is not None else None
    return f'{fact_id}: "{claim}"' if claim else f"{fact_id} (its claim is not on this machine)"


def _dispute_lines(
    fact_id: str, contradictions: Dict[str, Dict[str, Any]], facts: Dict[str, _Fact]
) -> List[str]:
    """What a fact's card says about the contradictions citing it, open ones first."""
    lines: List[str] = []
    for record in _open_first(list(contradictions.values())):
        if fact_id not in record["facts"] or "status" not in record:
            continue
        other = next(f for f in record["facts"] if f != fact_id)
        if record["status"] == "open":
            presumed = "this fact" if record["presumed"] == fact_id else other
            lines.append(
                f"DISPUTED: this fact contradicts {_said(other, facts)}. Until the operator "
                f"decides, {presumed} is presumed, its source being the later said. "
                f"(Contradiction {record['id']}.)"
            )
            continue
        resolution = record["resolution"]
        if resolution.get("stands") != fact_id:
            lines.append(
                f"SUPERSEDED by decision {resolution.get('decision')}: the operator resolved its "
                f"contradiction with {_said(other, facts)}. Note: {resolution.get('note')}"
            )
    return lines


def _read_fact(project_root: Path, private_root: Path, fact_id: str) -> Optional[Dict[str, Any]]:
    facts = _facts(project_root, private_root)
    fact = facts.get(fact_id)
    if fact is None:
        return None
    contradictions = _contradictions(project_root, private_root)
    reports = _reports(project_root, private_root)
    flags = _all_flags(project_root, private_root, contradictions, reports)
    records = _records(project_root, private_root)
    entry = fact.listed(
        flags.get(fact_id),
        stale=_is_stale(fact, records),
        archived=fact.archived(records),
        lesson=_fact_is_lesson(fact, records),
    )
    if fact.claim is None:
        entry.update(content=None, next_offset=None, note=_held_elsewhere(entry["holder"]))
        return entry
    content = _card(fact.meta)
    disputes = _dispute_lines(fact_id, contradictions, facts)
    disputes += _report_lines(fact_id, reports, facts)
    if fact.meta.get("superseded_at"):
        disputes.insert(
            0,
            f"SUPERSEDED by a later distillation of {fact.meta.get('superseded_by')} at "
            f"{fact.meta['superseded_at']}: its source was changed (or distilled again) and the "
            "distillation did not draw this claim again. It is kept as it was said.",
        )
    if entry["stale"]:
        disputes.insert(
            0,
            "STALE: its source changed after this fact was drawn, and the source has not been "
            "distilled since. The claim may no longer be true; check the source itself.",
        )
    if entry["archived"]:
        disputes.insert(0, _ARCHIVED_FACT)
    if disputes:
        content += "\n" + "\n".join(disputes) + "\n"
    entry.update(
        claim=fact.claim,
        aliases=_aliases(fact.meta),
        citations=fact.meta["citations"],
        content=content,
        next_offset=None,
        note=None,
    )
    return entry


def read_entry(
    project_root: Path, private_root: Path, entry_id: str, offset: int = 0
) -> Optional[Dict[str, Any]]:
    """One entry with a page of its text (a fact: its card), or None when there is no such entry."""
    if _FACT_ID_RE.match(entry_id):
        return _read_fact(project_root, private_root, entry_id)
    if not _ID_RE.match(entry_id):
        return None
    record = _records(project_root, private_root).get(entry_id)
    if record is None:
        return None
    text = record.text()
    entry = record.listed(text)
    if lesson_state(record.meta) is not None:
        # A lesson item answers its whole block where other sources answer `lesson: true` (D7).
        entry["lesson"] = record.meta["lesson"]
    entry["version"] = record.version()
    entry["stale"] = record.stale()
    entry["changes"] = changes_of(project_root, record)
    kind = record.file_kind
    if text is None:
        note = _held_elsewhere(entry["holder"])
        if kind is not None and record.text_root is not None:
            note = _not_read_yet(kind[1])
        entry.update(content=None, next_offset=None, note=note)
        return entry
    end = offset + PAGE_CHARS
    note = (
        None if kind is None else f"This text was transcribed from the {kind[1]} '{entry['name']}'."
    )
    page = text[offset:end]
    if record.archived:
        page = _ARCHIVED_SOURCE + "\n\n" + page if offset == 0 else page
    entry.update(content=page, next_offset=end if end < len(text) else None, note=note)
    return entry


_ARCHIVED_SOURCE = (
    "ARCHIVED: this source is archived. It is not listed in the vault map or counted, and its "
    "facts are not compared by the checks, until it is restored."
)
_ARCHIVED_FACT = (
    "ARCHIVED: every source this fact cites is archived. It is not listed in the vault map or "
    "compared by the checks until one of them is restored."
)


def _not_read_yet(word: str) -> str:
    """What a file read here but not yet transcribed says when nothing better is known; the read
    route replaces it with what is actually in the way (`distillation.unread_note`, F720)."""
    return (
        f"This {word} has not been read yet, so it has no text. It is read when the vault "
        "distillation job runs on it: enable the job with a Claude runner on the Manager page, "
        "then distil the source."
    )


def unread_word(entry: Dict[str, Any]) -> Optional[str]:
    """The word for a file source `read_entry` found here and not read yet ("image", "PDF"), or
    None for every other entry."""
    known = FILE_TYPES.get(entry.get("media_type") or "")
    if known is None or entry.get("content") is not None:
        return None
    return known[2] if entry.get("note") == _not_read_yet(known[2]) else None


def file_of(
    project_root: Path, private_root: Path, source_id: str
) -> Optional[Tuple[str, Optional[bytes], Optional[str]]]:
    """A file source's media type, its bytes and, when the bytes are on another machine, its
    holder when they are held on another machine -- or None when there is no such file source."""
    if not _ID_RE.match(source_id):
        return None
    record = _records(project_root, private_root).get(source_id)
    if record is None or record.file_kind is None:
        return None
    elsewhere = record.meta.get("holder") or "another machine" if record.text_root is None else None
    return record.media_type, record.file_bytes(), elsewhere


def set_transcription(project_root: Path, private_root: Path, source_id: str, text: str) -> None:
    """Store what a file source says as its text, `sources/<id>.md` beside the file. Refused for
    a text source, an unknown one, or one whose file is on another machine."""
    record = (
        _records(project_root, private_root).get(source_id) if _ID_RE.match(source_id) else None
    )
    if record is None or record.file_kind is None or record.text_root is None:
        raise VaultError(f"No file source '{source_id}' on this machine.", status=404)
    storage.write(record.text_root, f"{SOURCES}/{source_id}.md", text.encode("utf-8"))


def source_digests(project_root: Path, private_root: Path) -> Dict[str, str]:
    """Every source held on this machine by the sha256 of its body: the first source of each
    digest, oldest first. A source written before digests were kept is hashed from its body here;
    one whose body is on another machine has none and is left out."""
    digests: Dict[str, str] = {}
    records = sorted(
        _records(project_root, private_root).values(),
        key=lambda record: (record.meta["created_at"], record.meta["id"]),
    )
    for record in records:
        digest = record.meta.get("sha256")
        if not isinstance(digest, str) and record.text_root is not None:
            kind = record.file_kind
            extension = "md" if kind is None else kind[0]
            body = storage.read(record.text_root, f"{SOURCES}/{record.meta['id']}.{extension}")
            digest = None if body is None else hashlib.sha256(body).hexdigest()
        if isinstance(digest, str):
            digests.setdefault(digest, record.meta["id"])
    return digests


def source_text(
    project_root: Path, private_root: Path, source_id: str
) -> Optional[Tuple[Dict[str, Any], Optional[str]]]:
    """A source's metadata and its whole text (None when held elsewhere); None if unknown."""
    if not _ID_RE.match(source_id):
        return None
    record = _records(project_root, private_root).get(source_id)
    if record is None:
        return None
    return dict(record.meta), record.text()


def check_dated(dated: str) -> None:
    """`VaultError` unless *dated* is a real day written YYYY-MM-DD."""
    try:
        if not _DATED_RE.match(dated):
            raise ValueError(dated)
        date.fromisoformat(dated)
    except ValueError:
        raise VaultError(
            f"dated must be a day written YYYY-MM-DD, such as 2026-09-01, not {dated!r}."
        ) from None


def _checked_fields(
    project_root: Path,
    private_root: Path,
    *,
    name: str,
    type: str,  # noqa: A002 -- the field's own name
    visibility: str,
    dated: Optional[str],
    lesson: Optional[Dict[str, Any]] = None,
) -> str:
    """The fields a source of any kind needs, checked before anything is written; the name,
    stripped. A `lesson` source needs its *lesson* block (`check_lesson`) and is tracked; no other
    type takes one."""
    name = (name or "").strip()
    if not name:
        raise VaultError("A source needs a name.")
    if len(name) > MAX_NAME_CHARS:
        raise VaultError(f"A source's name is at most {MAX_NAME_CHARS} characters.")
    if type not in TYPES:
        raise VaultError(f"type must be one of {', '.join(TYPES)}, not {type!r}.")
    if visibility not in VISIBILITIES:
        raise VaultError(f"visibility must be tracked or private, not {visibility!r}.")
    if type == LESSON:
        check_lesson(lesson)
        if visibility != "tracked":
            raise VaultError("A lesson is tracked.")
    elif lesson is not None:
        raise VaultError("Only a lesson source carries a lesson block.")
    if dated is not None:
        check_dated(dated)
    if visibility == "private":
        # The stored location was checked when it was set; the project may have moved since.
        check_private_location(str(private_root), project_root)
    return name


def _store(
    project_root: Path,
    private_root: Path,
    *,
    name: str,
    type: str,  # noqa: A002 -- the field's own name
    visibility: str,
    dated: Optional[str],
    media_type: str,
    extension: str,
    data: bytes,
    added_by: Optional[str] = None,
    made_by: Optional[Dict[str, Any]] = None,
    entry_id: Optional[str] = None,
    stub: bool = True,
    lesson: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], str]:
    """Write a new source's body as `sources/<id>.<extension>`, then its metadata; answer the
    metadata and where the body went. *added_by* is the agent that added it by path, if one did.
    *entry_id* and *stub* are for a source the Hub seeds (`seed_source`): its fixed id, and no
    stub of a private one under `knowledge/`."""
    entry_id = entry_id or f"src-{secrets.token_hex(6)}"
    meta: Dict[str, Any] = {
        "id": entry_id,
        "name": name,
        "type": type,
        "visibility": visibility,
        "created_at": _now(),
        "holder": holder_name() if visibility == "private" else None,
        "media_type": media_type,
        "dated": dated,
        # What the bulk add compares to skip a duplicate; kept off the private stub below, since
        # a digest of private text would let a colleague confirm a guess at it.
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if added_by is not None:
        meta["added_by"] = added_by
    if made_by is not None:
        meta["made_by"] = made_by
    if lesson is not None:
        meta["lesson"] = lesson
    tracked = tracked_root(project_root)
    body_root = tracked if visibility == "tracked" else str(private_root)
    # The body before its metadata: the .json is what lists an entry, so a failure in between
    # leaves an unlisted file rather than a listed entry with no body.
    storage.write(body_root, f"{SOURCES}/{entry_id}.{extension}", data)
    storage.write(body_root, f"{SOURCES}/{entry_id}.json", _encode(meta))
    if visibility == "private" and stub:
        keys = ["id", "name", "type", "visibility", "created_at", "dated"]
        if media_type != TEXT_MEDIA_TYPE:
            keys.append("media_type")  # so a colleague's checkout can tell a scan from a note
        stub = {key: meta[key] for key in keys}
        stub["holder"] = meta["holder"]
        if added_by is not None:
            stub["added_by"] = added_by
        if made_by is not None:
            stub["made_by"] = made_by
        storage.write(tracked, f"{SOURCES}/{entry_id}.json", _encode(stub))
    return meta, body_root


def add_source(
    project_root: Path,
    private_root: Path,
    *,
    name: str,
    type: str,  # noqa: A002 -- the field's own name
    content: str,
    visibility: str,
    dated: Optional[str] = None,
    added_by: Optional[str] = None,
    made_by: Optional[Dict[str, Any]] = None,
    lesson: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Write a new source and answer it as the map lists it. Checked before anything is written.
    *dated* is the day it was said (YYYY-MM-DD), which decides the newer side of a
    contradiction. *made_by* names who wrote it: a Hub job as `{"job": ...}`, an agent as
    `{"agent": ...}`, the operator as `{"operator": true}`. *lesson* is a `lesson` source's block,
    required for that type and refused for any other (`check_lesson`); `lessons.write_candidate`
    is how the Hub writes one."""
    name = _checked_fields(
        project_root,
        private_root,
        name=name,
        type=type,
        visibility=visibility,
        dated=dated,
        lesson=lesson,
    )
    if lesson is not None:
        lesson = check_lesson(lesson)
    if not content:
        raise VaultError("A source needs some text.")
    if "\x00" in content:
        raise VaultError(
            "This looks like a binary file, not text; the vault takes text, PDFs and images."
        )
    data = content.encode("utf-8")
    if len(data) > MAX_CONTENT_BYTES:
        raise VaultError(
            f"The text is {len(data)} bytes; a source is at most {MAX_CONTENT_BYTES}.", status=413
        )
    meta, body_root = _store(
        project_root,
        private_root,
        name=name,
        type=type,
        visibility=visibility,
        dated=dated,
        media_type=TEXT_MEDIA_TYPE,
        extension="md",
        data=data,
        added_by=added_by,
        made_by=made_by,
        lesson=lesson,
    )
    return _Record(meta, body_root).listed(content)


def seed_source(
    project_root: Path,
    private_root: Path,
    *,
    entry_id: str,
    name: str,
    type: str,  # noqa: A002 -- the field's own name
    content: str,
    added_by: str,
) -> Optional[Dict[str, Any]]:
    """Write a text source the Hub seeds under the fixed *entry_id*, unless the project already
    has one by that id, archived or not; answer it as the map lists it, or None when it was there.

    It is private and leaves no stub under `knowledge/`, so seeding writes nothing into the
    project's folder: opening a folder writes only the Hub's own, and a new project's first
    commit stays clean. The id is the same in every project, so guidance can name it. Never
    rewrites what is there: text agents have appended stays.
    """
    if not _ID_RE.match(entry_id):
        raise VaultError(f"not a source id: {entry_id!r}")
    relative = f"{SOURCES}/{entry_id}.json"
    with _write_lock(project_root, entry_id):
        if (
            storage.read(str(private_root), relative) is not None
            or storage.read(tracked_root(project_root), relative) is not None
        ):
            return None
        meta, body_root = _store(
            project_root,
            private_root,
            name=name,
            type=type,
            visibility="private",
            dated=None,
            media_type=TEXT_MEDIA_TYPE,
            extension="md",
            data=content.encode("utf-8"),
            added_by=added_by,
            entry_id=entry_id,
            stub=False,
        )
    return _Record(meta, body_root).listed(content)


def append_missing_sections(
    project_root: Path,
    private_root: Path,
    entry_id: str,
    sections: List[Tuple[str, str]],
) -> Optional[Dict[str, Any]]:
    """Append to a seeded text source each `(marker, text)` whose *marker* its text does not hold
    yet, in order; answer it as the map lists it, or None when nothing was missing, or when it is
    archived, a file, or not held on this machine. Only ever appends: what is there, agents'
    additions included, stays as it is. Like the seeding itself it records no change and writes
    nothing into the project's folder (a change is listed as the operator's or an agent's, and
    this is neither)."""
    with _write_lock(project_root, entry_id):
        record = _records(project_root, private_root).get(entry_id)
        if (
            record is None
            or record.archived
            or record.text_root is None
            or record.file_kind is not None
        ):
            return None
        text = record.text() or ""
        missing = [added for marker, added in sections if marker not in text]
        if not missing:
            return None
        content = text + "".join(missing)
        data = content.encode("utf-8")
        before = record.version()
        storage.write(record.text_root, f"{SOURCES}/{entry_id}.md", data)
        changes: Dict[str, Any] = {"sha256": hashlib.sha256(data).hexdigest()}
        if "distilled_version" not in record.meta and before is not None:
            changes["distilled_version"] = before
        _save_meta(record, changes)
    return record.listed(content)


def add_file(
    project_root: Path,
    private_root: Path,
    *,
    name: str,
    type: str,  # noqa: A002 -- the field's own name
    media_type: str,
    data: bytes,
    visibility: str,
    dated: Optional[str] = None,
    added_by: Optional[str] = None,
    made_by: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Write a new PDF or image source and answer it as the map lists it. It has no text until it
    is read (`distillation.py` transcribes it): 415 for another media type, 400 for bytes that do
    not begin as that type's do, 413 above MAX_FILE_BYTES."""
    known = FILE_TYPES.get(media_type)
    if known is None:
        raise VaultError(
            f"A file source is one of {', '.join(FILE_TYPES)}, not {media_type!r}.", status=415
        )
    name = _checked_fields(
        project_root, private_root, name=name, type=type, visibility=visibility, dated=dated
    )
    if len(data) > MAX_FILE_BYTES:
        raise VaultError(
            f"The file is {len(data)} bytes; a source is at most {MAX_FILE_BYTES}.", status=413
        )
    if not data or not known[1](data):
        raise VaultError(f"The bytes are not {media_type}: they do not begin as that type does.")
    meta, body_root = _store(
        project_root,
        private_root,
        name=name,
        type=type,
        visibility=visibility,
        dated=dated,
        media_type=media_type,
        extension=known[0],
        data=data,
        added_by=added_by,
        made_by=made_by,
    )
    return _Record(meta, body_root).listed(None)


# ---------------------------------------------------------------------------
# Changing a source (`vault-sources-can-be-edited-replaced-and-archived`)
# ---------------------------------------------------------------------------

#: Who made a change: the operator, or an agent with the run its credential names. Built by the
#: route from the credential, never from a request body.
Actor = Dict[str, Any]
OPERATOR: Actor = {"kind": "operator"}

_write_locks: Dict[Tuple[str, str], threading.Lock] = {}
_write_locks_guard = threading.Lock()


def _write_lock(project_root: Path, source_id: str) -> threading.Lock:
    """The short per-source lock a change holds for its read-check-write. It is not the
    distillation's lock, so a change never waits for a model (D3)."""
    with _write_locks_guard:
        return _write_locks.setdefault((str(project_root), source_id), threading.Lock())


def _changes_name(source_id: str) -> str:
    return f"{SOURCES}/{source_id}.changes.json"


def _read_changes(root: str, source_id: str) -> List[Dict[str, Any]]:
    raw = storage.read(root, _changes_name(source_id))
    if raw is None:
        return []
    try:
        found = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return []
    return [c for c in found if isinstance(c, dict)] if isinstance(found, list) else []


def changes_of(project_root: Path, record: _Record) -> List[Dict[str, Any]]:
    """A source's recorded changes, oldest first: from where its text is, else from the stub's
    copy in this repository."""
    root = record.text_root if record.text_root is not None else tracked_root(project_root)
    return _read_changes(root, record.meta["id"])


def record_change(
    project_root: Path,
    record: _Record,
    action: str,
    actor: Actor,
    detail: Optional[str] = None,
) -> None:
    """Append one change (what, when, who) to the source's `sources/<id>.changes.json`. A private
    source's list is also written under knowledge/, beside its stub: it holds no text."""
    change: Dict[str, Any] = {"action": action, "at": _now(), "by": actor}
    if detail:
        change["detail"] = detail
    tracked = tracked_root(project_root)
    primary = record.text_root if record.text_root is not None else tracked
    changes = _read_changes(primary, record.meta["id"]) + [change]
    storage.write(primary, _changes_name(record.meta["id"]), _encode(changes))
    if primary != tracked:
        storage.write(tracked, _changes_name(record.meta["id"]), _encode(changes))


def _held_record(project_root: Path, private_root: Path, source_id: str) -> _Record:
    """The source whose text is on this machine, or `VaultError` (404, or 409 when held elsewhere)."""
    record = (
        _records(project_root, private_root).get(source_id) if _ID_RE.match(source_id) else None
    )
    if record is None:
        raise VaultError(f"No source '{source_id}'", status=404)
    if record.text_root is None:
        raise VaultError(
            f"This source is private and {private_text_is(record.meta.get('holder'))}; it is "
            "changed on the machine that holds it.",
            status=409,
        )
    return record


def _save_meta(record: _Record, changes: Dict[str, Any]) -> None:
    """Merge *changes* into the source's record, where its text is."""
    assert record.text_root is not None
    record.meta.update(changes)
    storage.write(record.text_root, f"{SOURCES}/{record.meta['id']}.json", _encode(record.meta))


def update_lesson(
    project_root: Path,
    private_root: Path,
    source_id: str,
    change: Callable[[Dict[str, Any]], Dict[str, Any]],
) -> Dict[str, Any]:
    """Replace a lesson's block with *change*(its current block), checked, under the source's
    write lock; answers the new block. `VaultError` 404 for no such lesson. `lessons.py` is the
    only caller: every state change is Hub code (D2)."""
    with _write_lock(project_root, source_id):
        record = _held_record(project_root, private_root, source_id)
        if lesson_state(record.meta) is None:
            raise VaultError(f"No lesson '{source_id}'", status=404)
        block = check_lesson(change(json.loads(json.dumps(record.meta["lesson"]))))
        _save_meta(record, {"lesson": block})
        return block


def list_lessons(project_root: Path, private_root: Path) -> List[Dict[str, Any]]:
    """Every lesson item, archived or not, newest first, as `{id, name, archived, lesson}`."""
    return _lessons_of(_records(project_root, private_root))


def _lessons_of(records: Dict[str, "_Record"]) -> List[Dict[str, Any]]:
    found = [
        {
            "id": r.meta["id"],
            "name": r.meta["name"],
            "created_at": r.meta["created_at"],
            "archived": r.archived,
            "lesson": r.meta["lesson"],
        }
        for r in records.values()
        if lesson_state(r.meta) is not None
    ]
    return _newest_first(found)


def source_version(project_root: Path, private_root: Path, source_id: str) -> Optional[str]:
    """A source's current version (a hash of its text, or of its file's bytes), None when it is
    unknown or not held here."""
    record = _records(project_root, private_root).get(source_id)
    return None if record is None else record.version()


def set_distilled_version(
    project_root: Path, private_root: Path, source_id: str, version: str
) -> None:
    """Record the version a completed distillation drew the source's facts from (D4)."""
    with _write_lock(project_root, source_id):
        record = _records(project_root, private_root).get(source_id)
        if record is None or record.text_root is None:
            return
        _save_meta(record, {"distilled_version": version})


def edit_text(
    project_root: Path,
    private_root: Path,
    source_id: str,
    *,
    content: str,
    version: str,
    actor: Actor,
) -> Dict[str, Any]:
    """Replace a text source's whole text, made from the text at *version*. Refused (409) for a
    file source and when the text is no longer that version; nothing changes then."""
    with _write_lock(project_root, source_id):
        record = _held_record(project_root, private_root, source_id)
        kind = record.file_kind
        if kind is not None:
            raise VaultError(file_not_text(kind[1]), status=409)
        if record.version() != version:
            raise VaultError(
                "This source changed since it was opened, so this edit was not saved. Open it "
                "again to see the current text, then make the edit on that.",
                status=409,
            )
        return _write_text(project_root, record, content, actor)


def agent_actor(agent: str, run_id: str) -> Actor:
    """An agent's change: its name and run, both taken from the run's credential by the route."""
    return {"kind": "agent", "agent": agent, "run_id": run_id}


def _text_record(project_root: Path, private_root: Path, source_id: str) -> _Record:
    """The held text source, or `VaultError` (409 for a file source: changed by replacing it)."""
    record = _held_record(project_root, private_root, source_id)
    kind = record.file_kind
    if kind is not None:
        raise VaultError(file_not_text(kind[1]), status=409)
    return record


def replace_passage(
    project_root: Path,
    private_root: Path,
    source_id: str,
    *,
    old: str,
    new: str,
    actor: Actor,
) -> Dict[str, Any]:
    """Replace the one occurrence of *old* in a text source's text by *new*. Refused (400) when
    *old* is empty, occurs nowhere or occurs more than once, saying which; nothing changes then."""
    if not old:
        raise VaultError("The old text to replace is empty; name the passage to change.")
    with _write_lock(project_root, source_id):
        record = _text_record(project_root, private_root, source_id)
        text = record.text() or ""
        count = text.count(old)
        if count == 0:
            raise VaultError(
                "The old text does not occur in this source, so nothing was changed. Read the "
                "entry again and copy the passage exactly."
            )
        if count > 1:
            raise VaultError(
                f"The old text occurs more than once ({count} times) in this source, so nothing "
                "was changed. Include more of the surrounding text so it occurs exactly once."
            )
        return _write_text(project_root, record, text.replace(old, new, 1), actor, "passage")


def append_text(
    project_root: Path, private_root: Path, source_id: str, *, text: str, actor: Actor
) -> Dict[str, Any]:
    """Add *text* to the end of a text source's text."""
    if not text:
        raise VaultError("There is no text to append.")
    with _write_lock(project_root, source_id):
        record = _text_record(project_root, private_root, source_id)
        return _write_text(project_root, record, (record.text() or "") + text, actor, "append")


def _write_text(
    project_root: Path, record: _Record, content: str, actor: Actor, detail: Optional[str] = None
) -> Dict[str, Any]:
    """Write *content* as a text source's text and record the change; the caller holds the lock."""
    if not content:
        raise VaultError("A source needs some text.")
    if "\x00" in content:
        raise VaultError(
            "This looks like a binary file, not text; the vault takes text, PDFs and images."
        )
    data = content.encode("utf-8")
    if len(data) > MAX_CONTENT_BYTES:
        raise VaultError(
            f"The text is {len(data)} bytes; a source is at most {MAX_CONTENT_BYTES}.", status=413
        )
    assert record.text_root is not None
    before = record.version()
    storage.write(record.text_root, f"{SOURCES}/{record.meta['id']}.md", data)
    changes: Dict[str, Any] = {"sha256": hashlib.sha256(data).hexdigest()}
    if "distilled_version" not in record.meta and before is not None:
        changes["distilled_version"] = before
    _save_meta(record, changes)
    record_change(project_root, record, "edit", actor, detail)
    return record.listed(content)


def file_not_text(word: str) -> str:
    return (
        f"This source is a {word}: its file is changed by replacing it, not by editing its text. "
        "Its text is a transcription the Hub made."
    )


def replace_file(
    project_root: Path,
    private_root: Path,
    source_id: str,
    *,
    media_type: str,
    data: bytes,
    actor: Actor,
) -> Dict[str, Any]:
    """Replace a PDF or image source's file, as an upload is checked: 415 for another media type,
    413 above MAX_FILE_BYTES, 400 for bytes that do not begin as the type's do. The source keeps
    its id and fields; its transcription is discarded, so the next distillation reads the new
    file. 409 for a text source."""
    known = FILE_TYPES.get(media_type)
    if known is None:
        raise VaultError(
            f"A file source is one of {', '.join(FILE_TYPES)}, not {media_type!r}.", status=415
        )
    if len(data) > MAX_FILE_BYTES:
        raise VaultError(
            f"The file is {len(data)} bytes; a source is at most {MAX_FILE_BYTES}.", status=413
        )
    if not data or not known[1](data):
        raise VaultError(f"The bytes are not {media_type}: they do not begin as that type does.")
    with _write_lock(project_root, source_id):
        record = _held_record(project_root, private_root, source_id)
        old = record.file_kind
        if old is None:
            raise VaultError(
                "This source is text: it is changed by editing its text, not by replacing a file.",
                status=409,
            )
        assert record.text_root is not None
        root, source = record.text_root, record.meta["id"]
        before = record.version()
        storage.write(root, f"{SOURCES}/{source}.{known[0]}", data)
        if old[0] != known[0]:
            storage.delete(root, f"{SOURCES}/{source}.{old[0]}")
        storage.delete(root, f"{SOURCES}/{source}.md")  # the earlier file's transcription
        changes: Dict[str, Any] = {
            "media_type": media_type,
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        if "distilled_version" not in record.meta and before is not None:
            changes["distilled_version"] = before
        _save_meta(record, changes)
        tracked = tracked_root(project_root)
        if record.meta["visibility"] == "private":
            stub = _load(storage.read(tracked, f"{SOURCES}/{source}.json"), source)
            if stub is not None:
                stub["media_type"] = media_type
                storage.write(tracked, f"{SOURCES}/{source}.json", _encode(stub))
        record_change(project_root, record, "replace", actor)
        return record.listed(None)


def _set_archived(
    project_root: Path, private_root: Path, source_id: str, *, archive: bool, actor: Actor
) -> Dict[str, Any]:
    """Archive or restore a source, recorded as a change. Archived state lives in the record and,
    for a private source, in its stub too (D1, D7). 409 when it is already in that state."""
    with _write_lock(project_root, source_id):
        record = _held_record(project_root, private_root, source_id)
        if record.archived == archive:
            raise VaultError(
                f"This source is already {'archived' if archive else 'not archived'}.", status=409
            )
        stamp = _now() if archive else None
        assert record.text_root is not None
        if archive:
            record.meta["archived_at"] = stamp
        else:
            record.meta.pop("archived_at", None)
        storage.write(record.text_root, f"{SOURCES}/{source_id}.json", _encode(record.meta))
        tracked = tracked_root(project_root)
        if record.text_root != tracked:
            stub = _load(storage.read(tracked, f"{SOURCES}/{source_id}.json"), source_id)
            if stub is not None:
                if archive:
                    stub["archived_at"] = stamp
                else:
                    stub.pop("archived_at", None)
                storage.write(tracked, f"{SOURCES}/{source_id}.json", _encode(stub))
        record_change(project_root, record, "archive" if archive else "restore", actor)
        return record.listed(record.text())


def archive_source(
    project_root: Path, private_root: Path, source_id: str, *, actor: Actor
) -> Dict[str, Any]:
    """Archive a source; 404 for an unknown one, 409 for one already archived. Reached by the
    operator's POST /vault/sources/{id}/archive (the Vault tab's client) and by the agents' archive
    tool."""
    return _set_archived(project_root, private_root, source_id, archive=True, actor=actor)


def restore_source(
    project_root: Path, private_root: Path, source_id: str, *, actor: Actor
) -> Dict[str, Any]:
    """Restore an archived source; 404 for an unknown one, 409 for one not archived. Reached by the
    operator's POST /vault/sources/{id}/restore and by the agents' restore tool."""
    return _set_archived(project_root, private_root, source_id, archive=False, actor=actor)


def list_archived(project_root: Path, private_root: Path) -> List[Dict[str, Any]]:
    """The archived sources, newest first, for the Vault tab (GET /vault/archived); they are not in the map."""
    return _newest_first(
        [r.listed(r.text()) for r in _records(project_root, private_root).values() if r.archived]
    )


def clear_transcription(project_root: Path, private_root: Path, source_id: str) -> None:
    """Discard a file source's transcription, so the next distillation reads the file again."""
    with _write_lock(project_root, source_id):
        record = _records(project_root, private_root).get(source_id)
        if record is not None and record.file_kind is not None and record.text_root is not None:
            storage.delete(record.text_root, f"{SOURCES}/{source_id}.md")


# ---------------------------------------------------------------------------
# Facts
# ---------------------------------------------------------------------------


def add_fact(
    project_root: Path,
    private_root: Path,
    *,
    claim: str,
    citations: List[Dict[str, Any]],
    visibility: str,
    made_by: Dict[str, Any],
    aliases: Optional[Iterable[Any]] = None,
) -> Dict[str, Any]:
    """Write one fact and answer its record. A tracked fact citing a private source is refused
    (roadmap D3); a private fact also leaves a stub, with no claim, under knowledge/facts.
    *aliases* are kept by `fact_aliases`; a fact left with none has no `aliases` key, and a
    private fact's stub never holds them."""
    claim = (claim or "").strip()
    if not claim:
        raise VaultError("A fact needs a claim.")
    if visibility not in VISIBILITIES:
        raise VaultError(f"visibility must be tracked or private, not {visibility!r}.")
    if not citations or not all(_citation_ok(c) for c in citations):
        raise VaultError("A fact needs at least one citation.")
    records = _records(project_root, private_root)
    for citation in citations:
        cited = records.get(citation["source"])
        if cited is None:
            raise VaultError(f"A fact cites an unknown source {citation['source']!r}.")
        if visibility == "tracked" and cited.meta["visibility"] == "private":
            raise VaultError("A tracked fact may not cite a private source.")

    sources: List[str] = []
    for citation in citations:
        if citation["source"] not in sources:
            sources.append(citation["source"])
    fact_id = f"fct-{secrets.token_hex(6)}"
    meta = {
        "id": fact_id,
        "kind": "fact",
        "claim": claim,
        "citations": [
            {key: c[key] for key in ("source", "quote", "line_start", "line_end")}
            for c in citations
        ],
        "sources": sources,
        "visibility": visibility,
        "created_at": _now(),
        "holder": holder_name() if visibility == "private" else None,
        "made_by": made_by,
    }
    kept = fact_aliases(claim, aliases or [])
    if kept:
        meta["aliases"] = kept
    tracked = tracked_root(project_root)
    root = tracked if visibility == "tracked" else str(private_root)
    storage.write(root, f"{FACTS}/{fact_id}.json", _encode(meta))
    if visibility == "private":
        stub = {key: meta[key] for key in _FACT_STUB_KEYS if key in meta}
        storage.write(tracked, f"{FACTS}/{fact_id}.json", _encode(stub))
    return meta


def loose_quote(quote: str) -> str:
    """A quote compared ignoring case, runs of whitespace and trailing punctuation: a model quotes
    the same line with and without its final period from one pass to the next (F587)."""
    return " ".join(quote.split()).rstrip(".,;:!?\"' ").casefold()


CitationKey = Tuple[str, frozenset]


def citation_key(citations: List[Dict[str, Any]], visibility: str) -> CitationKey:
    """What makes a fact drawn again the same fact: its visibility and its citations as a set, each
    its source, line span and loose quote (`a-redistilled-fact-keeps-its-id`)."""
    return (
        visibility,
        frozenset(
            (c["source"], loose_quote(c["quote"]), c["line_start"], c["line_end"])
            for c in citations
        ),
    )


def span_key(citations: List[Dict[str, Any]], visibility: str) -> CitationKey:
    """What makes a fact drawn again from the same lines the same fact, however it is quoted: its
    visibility and its citations as a set, each its source and line span (F684: a model re-quotes
    the same line from another word on, and the quote alone re-minted the fact)."""
    return (
        visibility,
        frozenset((c["source"], c["line_start"], c["line_end"]) for c in citations),
    )


def quote_key(citations: List[Dict[str, Any]], visibility: str) -> CitationKey:
    """What makes a fact drawn again whose quotes moved the same fact: its visibility and its
    citations as a set, each its source and loose quote, whatever lines the quote is on now."""
    return (
        visibility,
        frozenset((c["source"], loose_quote(c["quote"])) for c in citations),
    )


def facts_by_citations(
    project_root: Path, private_root: Path, source_id: str
) -> Dict[str, Tuple[CitationKey, CitationKey, CitationKey]]:
    """The facts citing *source_id* whose record is here and which no distillation has
    superseded, in id order, each with its `citation_key`, `span_key` and `quote_key`: what a
    re-distil matches its drafts against."""
    found: Dict[str, Tuple[CitationKey, CitationKey, CitationKey]] = {}
    for fact_id, fact in sorted(_facts(project_root, private_root).items()):
        meta = fact.meta
        if source_id in meta["sources"] and meta.get("citations") and not meta.get("superseded_at"):
            found[fact_id] = (
                citation_key(meta["citations"], meta["visibility"]),
                span_key(meta["citations"], meta["visibility"]),
                quote_key(meta["citations"], meta["visibility"]),
            )
    return found


def facts_citing(project_root: Path, private_root: Path, source_id: str) -> List[str]:
    """The ids of the facts, records or stubs, that cite *source_id* and are still current (not
    superseded by an earlier distillation)."""
    return [
        fact_id
        for fact_id, fact in _facts(project_root, private_root).items()
        if source_id in fact.meta["sources"] and not fact.meta.get("superseded_at")
    ]


def _rewrite_fact(
    project_root: Path, private_root: Path, fact_id: str, change: Dict[str, Any]
) -> None:
    """Merge *change* into a fact's record and its stub, wherever each is; keys a stub does not
    hold are written to the record only."""
    if not _FACT_ID_RE.match(fact_id):
        raise VaultError(f"not a fact id: {fact_id!r}")
    tracked, private = tracked_root(project_root), str(private_root)
    for root in (private, tracked):
        raw = storage.read(root, f"{FACTS}/{fact_id}.json")
        meta = _fact_meta(raw, fact_id)
        if meta is None:
            continue
        if "claim" not in meta:
            update = {k: v for k, v in change.items() if k in _FACT_STUB_KEYS}
        else:
            update = change
        storage.write(root, f"{FACTS}/{fact_id}.json", _encode({**meta, **update}))


def supersede_fact(
    project_root: Path, private_root: Path, fact_id: str, *, by: str, at: str
) -> None:
    """Mark a fact superseded by the source whose distillation did not keep it: it stays in the
    vault, claim and citations unchanged (`vault-sources-can-be-edited-replaced-and-archived`)."""
    _rewrite_fact(project_root, private_root, fact_id, {"superseded_by": by, "superseded_at": at})


def relocate_fact(
    project_root: Path, private_root: Path, fact_id: str, citations: List[Dict[str, Any]]
) -> None:
    """Rewrite a kept fact's citations to the lines its quotes are on now."""
    _rewrite_fact(
        project_root,
        private_root,
        fact_id,
        {
            "citations": [
                {key: c[key] for key in ("source", "quote", "line_start", "line_end")}
                for c in citations
            ]
        },
    )


def facts_without_aliases(
    project_root: Path, private_root: Path
) -> Tuple[List[Dict[str, Any]], int]:
    """The facts whose claim this machine holds and that carry no aliases, in id order, each
    `{id, claim}`; and how many it holds that carry some already."""
    wanting: List[Dict[str, Any]] = []
    aliased = 0
    for fact_id, fact in sorted(_facts(project_root, private_root).items()):
        if fact.claim is None:
            continue
        if _aliases(fact.meta):
            aliased += 1
        else:
            wanting.append({"id": fact_id, "claim": fact.claim})
    return wanting, aliased


def set_fact_aliases(
    project_root: Path, private_root: Path, fact_id: str, claim: str, proposed: Iterable[Any]
) -> List[str]:
    """Give the fact *fact_id* the aliases of *proposed* that `fact_aliases` keeps, and change
    nothing else in it: only its record is written (a private fact's stub holds no aliases), and
    only while its claim is still *claim* and it carries none. Answers the aliases written, or
    `[]` when nothing was (none kept, the fact gone, its claim changed, or aliased meanwhile)."""
    if not _FACT_ID_RE.match(fact_id):
        raise VaultError(f"not a fact id: {fact_id!r}")
    kept = fact_aliases(claim, proposed)
    if not kept:
        return []
    private = str(private_root)
    for root in (private, tracked_root(project_root)):
        meta = _fact_meta(storage.read(root, f"{FACTS}/{fact_id}.json"), fact_id)
        if meta is None or "claim" not in meta:
            continue
        if (meta["visibility"] == "private") != (root == private):
            continue  # a private fact's record is only ever the one held here, as `_facts` reads
        if meta["claim"] != claim or _aliases(meta):
            return []
        storage.write(root, f"{FACTS}/{fact_id}.json", _encode({**meta, "aliases": kept}))
        return kept
    return []


def now() -> str:
    """The timestamp a fact is created with, for a caller that must stamp a batch alike."""
    return _now()


def delete_fact(project_root: Path, private_root: Path, fact_id: str) -> None:
    """Remove a fact's record and its stub, wherever each is."""
    if not _FACT_ID_RE.match(fact_id):
        raise VaultError(f"not a fact id: {fact_id!r}")
    for root in (str(private_root), tracked_root(project_root)):
        storage.delete(root, f"{FACTS}/{fact_id}.json")


# ---------------------------------------------------------------------------
# Contradictions
# ---------------------------------------------------------------------------

_UNDISPUTED: Dict[str, Any] = {"disputed": False, "presumed": None, "superseded_by": None}


def _contradiction_meta(raw: Optional[bytes], ctr_id: str) -> Optional[Dict[str, Any]]:
    """A contradiction's record or stub, or None. A record holds a status; a stub only `facts`."""
    meta = _load(raw, ctr_id)
    if meta is None:
        return None
    facts = meta.get("facts")
    if not isinstance(facts, list) or len(facts) != 2 or facts[0] == facts[1]:
        return None
    if not all(isinstance(f, str) and _FACT_ID_RE.match(f) for f in facts):
        return None
    if "status" in meta:
        if meta["status"] not in ("open", "resolved") or meta.get("presumed") not in facts:
            return None
        if meta["status"] == "resolved" and not isinstance(meta.get("resolution"), dict):
            return None
    return meta


def _contradictions(project_root: Path, private_root: Path) -> Dict[str, Dict[str, Any]]:
    """Every contradiction, private records held here winning over their stubs, as for facts."""
    tracked, private = tracked_root(project_root), str(private_root)
    found: Dict[str, Dict[str, Any]] = {}
    for ctr_id in _ids(private, CONTRADICTIONS, _CTR_ID_RE):
        meta = _contradiction_meta(storage.read(private, f"{CONTRADICTIONS}/{ctr_id}.json"), ctr_id)
        if meta is not None and meta["visibility"] == "private" and "status" in meta:
            found[ctr_id] = meta
    for ctr_id in _ids(tracked, CONTRADICTIONS, _CTR_ID_RE):
        if ctr_id in found:
            continue
        meta = _contradiction_meta(storage.read(tracked, f"{CONTRADICTIONS}/{ctr_id}.json"), ctr_id)
        if meta is None:
            continue
        if meta["visibility"] == "private":
            meta = {key: meta[key] for key in _CTR_STUB_KEYS if key in meta}
        found[ctr_id] = meta
    return found


def _open_first(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Open contradictions, then resolved ones, then stubs; newest first within each."""
    rank = {"open": 0, "resolved": 1}
    newest = sorted(records, key=lambda r: (r["created_at"], r["id"]), reverse=True)
    return sorted(newest, key=lambda r: rank.get(r.get("status"), 2))


def _flags(contradictions: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Each cited fact's derived marks: disputed while an open contradiction cites it, presumed
    only when it is the presumed side of every open one, superseded_by the decision of a
    resolved one it did not stand in. A stub, whose status is elsewhere, marks nothing."""
    flags: Dict[str, Dict[str, Any]] = {}
    for record in sorted(contradictions.values(), key=lambda r: (r["created_at"], r["id"])):
        status = record.get("status")
        for fact_id in record["facts"]:
            if status == "open":
                mark = flags.setdefault(fact_id, dict(_UNDISPUTED))
                presumed = record["presumed"] == fact_id
                mark["presumed"] = presumed and (mark["presumed"] is not False)
                mark["disputed"] = True
            elif status == "resolved" and record["resolution"].get("stands") != fact_id:
                mark = flags.setdefault(fact_id, dict(_UNDISPUTED))
                mark["superseded_by"] = record["resolution"].get("decision")
    return flags


def contradiction_between(project_root: Path, private_root: Path, a: str, b: str) -> bool:
    """Whether a contradiction between facts *a* and *b*, either way round, is recorded."""
    wanted = {a, b}
    return any(
        set(record["facts"]) == wanted
        for record in _contradictions(project_root, private_root).values()
    )


def add_contradiction(
    project_root: Path,
    private_root: Path,
    *,
    facts: List[str],
    presumed: str,
    explanation: str,
    visibility: str,
    found_by: Dict[str, Any],
) -> Dict[str, Any]:
    """Write one open contradiction and answer its record; a private one also leaves a stub."""
    if len(facts) != 2 or presumed not in facts or visibility not in VISIBILITIES:
        raise VaultError("A contradiction cites two facts and presumes one of them.")
    ctr_id = f"ctr-{secrets.token_hex(6)}"
    meta = {
        "id": ctr_id,
        "kind": "contradiction",
        "facts": list(facts),
        "presumed": presumed,
        "explanation": (explanation or "").strip(),
        "status": "open",
        "visibility": visibility,
        "holder": holder_name() if visibility == "private" else None,
        "created_at": _now(),
        "found_by": found_by,
        "resolution": None,
    }
    tracked = tracked_root(project_root)
    root = tracked if visibility == "tracked" else str(private_root)
    storage.write(root, f"{CONTRADICTIONS}/{ctr_id}.json", _encode(meta))
    if visibility == "private":
        stub = {key: meta[key] for key in _CTR_STUB_KEYS}
        storage.write(tracked, f"{CONTRADICTIONS}/{ctr_id}.json", _encode(stub))
    return meta


def delete_open_contradictions_citing(
    project_root: Path, private_root: Path, fact_ids: List[str]
) -> List[str]:
    """Remove every open contradiction citing one of *fact_ids*, record and stub. A resolved one
    is kept: it is the history of a decision. Answers the ids removed."""
    gone = set(fact_ids)
    removed = []
    for ctr_id, record in _contradictions(project_root, private_root).items():
        if record.get("status") == "open" and gone & set(record["facts"]):
            for root in (str(private_root), tracked_root(project_root)):
                storage.delete(root, f"{CONTRADICTIONS}/{ctr_id}.json")
            removed.append(ctr_id)
    return removed


def _listed_contradiction(
    record: Dict[str, Any], facts: Dict[str, _Fact], records: Dict[str, _Record]
) -> Dict[str, Any]:
    """A contradiction as the list answers it: the record, with each side's claim and date."""
    listed = {"status": None, "presumed": None, "resolution": None, **record}
    # A presumption holds only while the question is open: once decided, the decision says what
    # stands, and the overruled side kept reading "presumed" on its card (F640). The record keeps
    # what was presumed; the answer does not claim it.
    if listed["status"] == "resolved":
        listed["presumed"] = None
    sides = []
    for fact_id in record["facts"]:
        fact = facts.get(fact_id)
        source = None
        if fact is not None:
            source = next((s for s in fact.meta["sources"] if s in records), None)
        sides.append(
            {
                "id": fact_id,
                "claim": fact.claim if fact is not None else None,
                "source": source,
                "date": _fact_order(fact, records)[0] if fact is not None else None,
                "presumed": listed["presumed"] == fact_id,
                # No record and no stub: deleted, or replaced when its source was distilled again
                # (F617). A private fact held elsewhere has a stub, so it is never "missing".
                "missing": fact is None,
            }
        )
    listed["sides"] = sides
    return listed


def list_contradictions(project_root: Path, private_root: Path) -> List[Dict[str, Any]]:
    """Every contradiction, open first, each with its two sides' claims and dates."""
    facts, records = _facts(project_root, private_root), _records(project_root, private_root)
    return [
        _listed_contradiction(record, facts, records)
        for record in _open_first(list(_contradictions(project_root, private_root).values()))
    ]


def _decision_text(
    record: Dict[str, Any], facts: Dict[str, _Fact], stands: Optional[str], note: str
) -> str:
    first, second = record["facts"]
    chosen = (
        f"The fact that stands is {_said(stands, facts)}." if stands else "Neither fact stands."
    )
    return (
        f"Decision on contradiction {record['id']}, between two facts of the vault:\n"
        f"- {_said(first, facts)}\n- {_said(second, facts)}\n\n{chosen}\n\nNote: {note}\n"
    )


def resolve_contradiction(
    project_root: Path,
    private_root: Path,
    ctr_id: str,
    *,
    stands: Optional[str],
    note: str,
) -> Dict[str, Any]:
    """Record the operator's decision: a `decision` source, then the contradiction resolved,
    answered as the list answers it.

    `VaultError` 404 for an unknown contradiction, 409 for one already resolved or held on
    another machine, 400 for a *stands* that is not one of its facts or an empty note."""
    found = _contradictions(project_root, private_root)
    record = found.get(ctr_id) if _CTR_ID_RE.match(ctr_id) else None
    if record is None:
        raise VaultError(f"No contradiction '{ctr_id}'", status=404)
    if "status" not in record:
        holder = record.get("holder") or "another machine"
        raise VaultError(
            f"This contradiction is private and held on {holder}; it can be resolved there.",
            status=409,
        )
    if record["status"] == "resolved":
        raise VaultError(f"Contradiction {ctr_id} is already resolved.", status=409)
    if stands is not None and stands not in record["facts"]:
        first, second = record["facts"]
        raise VaultError(f"stands must be {first}, {second} or null for neither, not {stands!r}.")
    note = (note or "").strip()
    if not note:
        raise VaultError("A resolution needs a note saying why.")

    facts = _facts(project_root, private_root)
    decision = add_source(
        project_root,
        private_root,
        name=f"Decision on {ctr_id}",
        type=DECISION,
        content=_decision_text(record, facts, stands, note),
        visibility=record["visibility"],
    )
    resolved = dict(record)
    resolved["status"] = "resolved"
    resolved["resolution"] = {
        "stands": stands,
        "note": note,
        "decision": decision["id"],
        "resolved_at": _now(),
    }
    root = tracked_root(project_root) if record["visibility"] == "tracked" else str(private_root)
    storage.write(root, f"{CONTRADICTIONS}/{ctr_id}.json", _encode(resolved))
    return _listed_contradiction(resolved, facts, _records(project_root, private_root))


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

MAX_REPORT_CHARS = 4000
OPEN_REPORTS = ("pending", "referred")
REPORT_STATUSES = ("pending", "corrected", "answered", "referred", "closed")
SETTLED = ("corrected", "answered", "referred")


def _report_meta(raw: Optional[bytes], rpt_id: str) -> Optional[Dict[str, Any]]:
    meta = _load(raw, rpt_id)
    if meta is None or meta.get("status") not in REPORT_STATUSES:
        return None
    if not all(isinstance(meta.get(key), str) for key in ("entry", "message")):
        return None
    if not isinstance(meta.get("reporter"), dict):
        return None
    return meta


def _reports(project_root: Path, private_root: Path) -> Dict[str, Dict[str, Any]]:
    """Every report on this machine: private ones at the private location, tracked ones under
    knowledge/. There are no stubs, and a private report found in the repository is ignored."""
    found: Dict[str, Dict[str, Any]] = {}
    for root, visibility in (
        (str(private_root), "private"),
        (tracked_root(project_root), "tracked"),
    ):
        for rpt_id in _ids(root, REPORTS, _RPT_ID_RE):
            if rpt_id in found:
                continue
            meta = _report_meta(storage.read(root, f"{REPORTS}/{rpt_id}.json"), rpt_id)
            if meta is not None and meta["visibility"] == visibility:
                found[rpt_id] = meta
    return found


def _report_flags(reports: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """A fact named by a corrected report is superseded by its replacement; one named by a
    referred report is disputed. Pending, answered and closed reports mark nothing."""
    flags: Dict[str, Dict[str, Any]] = {}
    for record in sorted(reports.values(), key=lambda r: (r["created_at"], r["id"])):
        if record["status"] == "corrected" and record.get("replaced_by"):
            mark = flags.setdefault(record["entry"], dict(_UNDISPUTED))
            mark["superseded_by"] = record["replaced_by"]
        elif record["status"] == "referred":
            flags.setdefault(record["entry"], dict(_UNDISPUTED))["disputed"] = True
    return flags


def _all_flags(
    project_root: Path,
    private_root: Path,
    contradictions: Optional[Dict[str, Dict[str, Any]]] = None,
    reports: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Each fact's derived marks, from its contradictions and then its reports. A report's
    superseded_by (the new fact) wins over a decision's; disputed holds if either disputes."""
    if contradictions is None:
        contradictions = _contradictions(project_root, private_root)
    if reports is None:
        reports = _reports(project_root, private_root)
    flags = _flags(contradictions)
    for fact_id, mark in _report_flags(reports).items():
        merged = flags.setdefault(fact_id, dict(_UNDISPUTED))
        if mark["superseded_by"]:
            merged["superseded_by"] = mark["superseded_by"]
        if mark["disputed"]:
            merged["disputed"] = True
    return flags


def _report_lines(
    fact_id: str, reports: Dict[str, Dict[str, Any]], facts: Dict[str, _Fact]
) -> List[str]:
    """What a fact's card says about the corrected and referred reports naming it."""
    lines: List[str] = []
    for record in _newest_first([r for r in reports.values() if r["entry"] == fact_id]):
        reporter = record["reporter"].get("agent") or "an agent"
        if record["status"] == "corrected" and record.get("replaced_by"):
            lines.append(
                f"SUPERSEDED by fact {_said(record['replaced_by'], facts)}: {reporter} reported "
                "this fact wrong and the manager corrected it from its source. "
                f"(Report {record['id']}.) The manager's answer: {record.get('answer')}"
            )
        elif record["status"] == "referred":
            lines.append(
                f'DISPUTED by report {record["id"]}: {reporter} said: "{record["message"]}" '
                f"The manager's answer: {record.get('answer')} Until the operator closes the "
                "report, do not treat this fact as settled."
            )
    return lines


# ---------------------------------------------------------------------------
# What a spec requirement citing a fact is warned of
# ---------------------------------------------------------------------------


def _source_named(source_id: str, records: Dict[str, _Record]) -> str:
    record = records.get(source_id)
    if record is None:
        return f"source {source_id}, not on this machine"
    if record.text_root is None:
        return f"a private source held on {record.meta.get('holder') or 'another machine'}"
    return f'"{record.meta["name"]}" ({source_id})'


def _fact_named(fact_id: str, facts: Dict[str, _Fact], records: Dict[str, _Record]) -> str:
    """A fact as a warning names it: its id, its claim, and the sources it was said in."""
    fact = facts.get(fact_id)
    if fact is None:
        return f"{fact_id}, which is no longer in the vault"
    said = f'"{fact.claim}"' if fact.claim else "(a private fact whose claim is held elsewhere)"
    origin = ", ".join(_source_named(s, records) for s in fact.meta["sources"]) or "no source"
    return f"{fact_id}: {said}, from {origin}"


def source_names(project_root: Path, private_root: Path) -> Dict[str, str]:
    """Each source's name by its id, archived ones left out."""
    return {
        source_id: record.meta["name"]
        for source_id, record in _records(project_root, private_root).items()
        if isinstance(record.meta.get("name"), str) and not record.archived
    }


def name_facts(project_root: Path, private_root: Path, fact_ids: List[str]) -> Dict[str, str]:
    """Each of *fact_ids* named as a warning names it."""
    facts, records = _facts(project_root, private_root), _records(project_root, private_root)
    return {fact_id: _fact_named(fact_id, facts, records) for fact_id in fact_ids}


def fact_warnings(
    project_root: Path, private_root: Path, fact_ids: List[str]
) -> Dict[str, List[Dict[str, str]]]:
    """For each of *fact_ids*, what a requirement citing it is warned of, derived from the vault
    as it stands (`a-requirement-is-checked-against-what-the-vault-recorded` FR-2): `disputed` by
    an open contradiction, `superseded` by a decision it did not stand in or by a correction,
    `reported` while a referred report names it, `missing` when no such fact is here. Each is a
    `kind` and a `message` naming both sides' sources. A fact with nothing against it maps to []."""
    facts, records = _facts(project_root, private_root), _records(project_root, private_root)
    contradictions = _contradictions(project_root, private_root)
    reports = _reports(project_root, private_root)
    found: Dict[str, List[Dict[str, str]]] = {}
    for fact_id in dict.fromkeys(fact_ids):
        warnings: List[Dict[str, str]] = []
        found[fact_id] = warnings
        if fact_id not in facts:
            warnings.append(
                {
                    "kind": "missing",
                    "message": (
                        f"It cites {fact_id}, which is no longer in the vault (it was deleted, or "
                        "replaced when its source was distilled again)."
                    ),
                }
            )
            continue
        cited = _fact_named(fact_id, facts, records)
        for record in _open_first(list(contradictions.values())):
            if fact_id not in record["facts"] or "status" not in record:
                continue
            other = next(f for f in record["facts"] if f != fact_id)
            if record["status"] == "open":
                presumed = "the cited fact" if record["presumed"] == fact_id else "the other"
                warnings.append(
                    {
                        "kind": "disputed",
                        "message": (
                            f"It cites {cited}. An open contradiction ({record['id']}) disputes "
                            f"it: {_fact_named(other, facts, records)}. Until the operator "
                            f"decides, {presumed} is presumed, its source being the later said."
                        ),
                    }
                )
                continue
            resolution = record["resolution"]
            stands = resolution.get("stands")
            if stands == fact_id:
                continue
            replaced = (
                f"the fact that stands is {_fact_named(stands, facts, records)}"
                if stands
                else "neither fact stands"
            )
            warnings.append(
                {
                    "kind": "superseded",
                    "message": (
                        f"It cites {cited}, superseded by the operator's decision "
                        f"{resolution.get('decision')} on contradiction {record['id']}: "
                        f"{replaced}."
                    ),
                }
            )
        for record in _newest_first([r for r in reports.values() if r["entry"] == fact_id]):
            reporter = record["reporter"].get("agent") or "an agent"
            if record["status"] == "corrected" and record.get("replaced_by"):
                warnings.append(
                    {
                        "kind": "superseded",
                        "message": (
                            f"It cites {cited}, superseded by "
                            f"{_fact_named(record['replaced_by'], facts, records)}: {reporter} "
                            "reported it wrong and the manager corrected it from its source "
                            f"(report {record['id']})."
                        ),
                    }
                )
            elif record["status"] == "referred":
                warnings.append(
                    {
                        "kind": "reported",
                        "message": (
                            f'It cites {cited}, which {reporter} reported wrong: "'
                            f'{record["message"]}" The manager referred it to the operator '
                            f"(report {record['id']}); until the report is closed the fact is "
                            "not settled."
                        ),
                    }
                )
    return found


def report_target(
    project_root: Path, private_root: Path, entry_id: str
) -> Optional[Dict[str, Any]]:
    """The entry a report may name: a source whose text, or a fact whose claim, is on this
    machine, as `{kind, visibility}`; None for anything else."""
    if _FACT_ID_RE.match(entry_id):
        fact = _facts(project_root, private_root).get(entry_id)
        if fact is None or fact.claim is None:
            return None
        return {"kind": "fact", "visibility": fact.meta["visibility"]}
    if _ID_RE.match(entry_id):
        record = _records(project_root, private_root).get(entry_id)
        if record is None or record.text_root is None:
            return None
        return {"kind": "source", "visibility": record.meta["visibility"]}
    return None


def add_report(
    project_root: Path,
    private_root: Path,
    *,
    entry_id: str,
    message: str,
    reporter: Dict[str, Any],
) -> Dict[str, Any]:
    """File one pending report and answer its record.

    `VaultError` 404 for an entry that is not here, 400 for an empty or over-long message, 409
    naming the report already open on the entry."""
    target = report_target(project_root, private_root, entry_id)
    if target is None:
        raise VaultError(f"No entry '{entry_id}' on this machine to report.", status=404)
    message = (message or "").strip()
    if not message:
        raise VaultError("A report needs a message saying what is wrong.")
    if len(message) > MAX_REPORT_CHARS:
        raise VaultError(f"A report's message is at most {MAX_REPORT_CHARS} characters.")
    for record in _reports(project_root, private_root).values():
        if record["entry"] == entry_id and record["status"] in OPEN_REPORTS:
            raise VaultError(
                f"Entry {entry_id} already has report {record['id']} ({record['status']}); "
                "it is being looked into.",
                status=409,
            )
    visibility = target["visibility"]
    if visibility == "private":
        # The stored location was checked when it was set; the project may have moved since.
        check_private_location(str(private_root), project_root)
    meta = {
        "id": f"rpt-{secrets.token_hex(6)}",
        "kind": "report",
        "entry": entry_id,
        "entry_kind": target["kind"],
        "message": message,
        "reporter": {"agent": reporter.get("agent"), "run_id": reporter.get("run_id")},
        "status": "pending",
        "visibility": visibility,
        "created_at": _now(),
        "answer": None,
        "replaced_by": None,
        "reviewed_by": None,
        "close": None,
    }
    _write_report(project_root, private_root, meta)
    return meta


def _write_report(project_root: Path, private_root: Path, meta: Dict[str, Any]) -> None:
    root = tracked_root(project_root) if meta["visibility"] == "tracked" else str(private_root)
    storage.write(root, f"{REPORTS}/{meta['id']}.json", _encode(meta))


def get_report(project_root: Path, private_root: Path, rpt_id: str) -> Optional[Dict[str, Any]]:
    if not _RPT_ID_RE.match(rpt_id):
        return None
    return _reports(project_root, private_root).get(rpt_id)


def settle_report(
    project_root: Path,
    private_root: Path,
    rpt_id: str,
    *,
    status: str,
    answer: str,
    reviewed_by: Dict[str, Any],
    replaced_by: Optional[str] = None,
) -> Dict[str, Any]:
    """Record the manager's outcome on a pending report: corrected, answered or referred."""
    if status not in SETTLED:
        raise VaultError(f"A report is settled as {', '.join(SETTLED)}, not {status!r}.")
    record = get_report(project_root, private_root, rpt_id)
    if record is None:
        raise VaultError(f"No report '{rpt_id}'", status=404)
    if record["status"] != "pending":
        raise VaultError(f"Report {rpt_id} is {record['status']}, not pending.", status=409)
    settled = dict(record, status=status, answer=(answer or "").strip(), reviewed_by=reviewed_by)
    settled["replaced_by"] = replaced_by
    _write_report(project_root, private_root, settled)
    return settled


def _listed_report(
    record: Dict[str, Any], facts: Dict[str, _Fact], records: Dict[str, _Record]
) -> Dict[str, Any]:
    """A report as the list answers it: the record, with its entry's and replacement's names."""
    entry = record["entry"]
    if entry in facts:
        name = facts[entry].claim
    else:
        name = records[entry].meta["name"] if entry in records else None
    replaced = facts.get(record.get("replaced_by") or "")
    return {
        **record,
        "entry_name": name,
        "replaced_by_claim": replaced.claim if replaced is not None else None,
    }


def list_reports(project_root: Path, private_root: Path) -> List[Dict[str, Any]]:
    """Every report on this machine: pending and referred first, then newest first."""
    facts, records = _facts(project_root, private_root), _records(project_root, private_root)
    newest = _newest_first(list(_reports(project_root, private_root).values()))
    ordered = sorted(newest, key=lambda r: 0 if r["status"] in OPEN_REPORTS else 1)
    return [_listed_report(record, facts, records) for record in ordered]


def close_report(project_root: Path, private_root: Path, rpt_id: str, note: str) -> Dict[str, Any]:
    """The operator closes a referred report with a note, answered as the list answers it.

    `VaultError` 404 for an unknown report, 409 for one that is not referred, 400 for an empty
    note."""
    record = get_report(project_root, private_root, rpt_id)
    if record is None:
        raise VaultError(f"No report '{rpt_id}'", status=404)
    if record["status"] != "referred":
        raise VaultError(
            f"Report {rpt_id} is {record['status']}; only a referred report is closed.",
            status=409,
        )
    note = (note or "").strip()
    if not note:
        raise VaultError("Closing a report needs a note saying what was decided.")
    closed = dict(record, status="closed", close={"note": note, "closed_at": _now()})
    _write_report(project_root, private_root, closed)
    facts, records = _facts(project_root, private_root), _records(project_root, private_root)
    return _listed_report(closed, facts, records)


def _encode(meta: Any) -> bytes:
    return (json.dumps(meta, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


# ---------------------------------------------------------------------------
# The index in every turn
# ---------------------------------------------------------------------------


#: The line every turn's section ends with, shared by the renderer and the index view
#: (`every-turn-carries-a-small-vault-index`, Contract).
TOOL_LINE = (
    "Search the vault with vault_search, read an entry with vault_read, browse it with vault_map."
)


def render_turn_index(lessons: List[Dict[str, Any]]) -> List[str]:
    """The Knowledge vault section of a turn's context: the heading, one line per lesson the index
    selected (each `{entry_id, line}`, pins first, in the order given) as `- {line} ({entry_id})`,
    then the tool line (`every-turn-carries-a-small-vault-index` FR-1, FR-7, FR-10). With no lesson
    it is the heading and the tool line alone. Whether a turn carries it at all is the caller's:
    a vault with no entry carries none."""
    return [
        "### Knowledge vault",
        *(f"- {one['line']} ({one['entry_id']})" for one in lessons),
        f"- {TOOL_LINE}",
    ]


def turn_index_inputs(project_root: Path, private_root: Path) -> Tuple[bool, List[Dict[str, Any]]]:
    """What a turn's index reads from the vault, without building the map (FR-12): whether the vault
    holds an entry an agent's map lists, and every lesson (as `list_lessons`). Only the sources'
    records are read, and the facts' only when no source is listed."""
    records = _records(project_root, private_root)
    listed = any(
        not r.archived and lesson_state(r.meta) in (None, "promoted") for r in records.values()
    )
    if not listed:
        listed = any(
            not fact.archived(records) for fact in _facts(project_root, private_root).values()
        )
    return listed, _lessons_of(records)
