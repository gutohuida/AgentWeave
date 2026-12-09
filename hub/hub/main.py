"""FastAPI application factory + lifespan."""

import asyncio
import contextlib
import gc
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Sequence
from urllib.parse import urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import OperationalError
from starlette.routing import Match

from . import (
    __version__,
    bound_address,
    git_facts,
    instance_identity,
    proactor_accept,
    read_memo,
    run_reconciliation,
    tool_server,
    vault,
)
from .agent_action_scrub import AgentActionScrubMiddleware
from .api.v1 import agent_trigger, v1_router
from .api.v1.agent_trigger import terminate_all_active_runs
from .config import settings
from .db.engine import SQLITE_BUSY_TIMEOUT_SECONDS, describe_journal, engine, init_db
from .inherited_run_env import drop_inherited_run_environment
from .provider_allowance import arm_held_queues
from .run_reconciliation import reconcile_interrupted_runs, reconcile_stale_job_runs
from .run_task_binding import TaskBindingError
from .scheduler import init_scheduler, shutdown_scheduler
from .subprocess_windows import no_console_kwargs
from .task_transition_service import TransitionRefusedError
from .trace_requests import RequestTraceMiddleware
from .traces import install_log_handler
from .version import checkout_state, install_kind

logger = logging.getLogger(__name__)

# Before uvicorn starts serving: on Windows one client resetting during accept otherwise closes
# the listening socket for good (`proactor_accept`).
proactor_accept.install()

UI_DIST = Path(__file__).parent / "static" / "ui"
UI_SRC = Path(__file__).parent.parent / "ui" / "src"

#: Written by `scripts/refresh_ui_bundle.py`, recording the source state the bundle was built from.
#: Not dot-prefixed, so a `cp -r dist static/ui` cannot silently miss it.
UI_BUILD_STAMP = UI_DIST / "ui-build-stamp.json"

#: How long a staleness answer is reused. Two git calls and a small file read is not worth caching
#: for the life of a process — and caching it for the life of a process is why, before this, a real
#: rebuild needed a Hub restart before the warning would clear.
UI_STALENESS_TTL_SECONDS = 30.0

#: How long each git query behind the staleness warning may take before the check gives up and
#: stays silent. A guard against a hung git delaying startup, not a judgement about the answer —
#: tests that assert on the answer set it to None, because a loaded machine (a full suite on many
#: workers) can take longer than this and the warning then silently reads as "not stale".
UI_STALENESS_GIT_TIMEOUT_SECONDS: Optional[float] = 5.0


class UTF8JSONResponse(JSONResponse):
    """Starlette's default `JSONResponse` sends `Content-Type: application/json` with no
    `charset` parameter. JSON is UTF-8 by definition (RFC 8259) so the body itself is
    correct either way — but a client that does not itself default to UTF-8 for an
    unlabelled `application/json` response can decode it wrong. Reproduced live: Windows
    PowerShell 5.1's `Invoke-WebRequest`/`Invoke-RestMethod` is exactly such a client — a
    stored runner name containing an em dash (`Codex CLI — GPT-5.4-Mini`, correct UTF-8
    on the wire and in the database, confirmed by inspecting raw bytes at every layer)
    rendered as `Codex CLI â€” GPT-5.4-Mini` through it, and correctly through curl / a
    browser / PowerShell 7+. See openspec/changes/2026-08-06-agent-messaging-delivery
    design.md, Decision 5 — this replaces that decision's original "double-encoding
    somewhere in the write path" hypothesis, which raw-byte inspection at the DB, the
    HTTP wire, and construction time all ruled out.
    """

    media_type = "application/json; charset=utf-8"


def _git_last_commit_iso(path: Path, *, exclude: Sequence[str] = ()) -> Optional[str]:
    """Return the ISO-8601 commit date of the most recent commit touching `path`.

    `exclude` takes git pathspecs to leave out, for source that cannot change the built output.
    """
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%cI", "--", ".", *(f":(exclude){p}" for p in exclude)],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=UI_STALENESS_GIT_TIMEOUT_SECONDS,
            **no_console_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def ui_source_fingerprint(
    ui_src: Path, *, exclude: Sequence[str] = ("__tests__",)
) -> Optional[str]:
    """A stable hash of the interface source as it actually reads on disk right now.

    Enumerated via `git ls-files` — one subprocess, and it honours .gitignore without
    reimplementing it — and hashed from each working-tree file's *git-normalised* content, obtained
    by `git hash-object` with the clean filter applied. Two properties have to hold at once, and
    each was learned from a false positive that made the warning unclearable:

    - It must not depend on whether content is staged or committed. The first approach hashed `git
      ls-files -s`'s blob ids and folded in `git status --porcelain`'s dirty diff, so a stamp
      recorded against a dirty tree (`scripts/refresh_ui_bundle.py` always runs before `git
      add`/`git commit` — `CLAUDE.md`'s documented build-then-commit order) could never match once
      that same content was committed and porcelain went quiet. Confirmed live at `8898155`/
      `ab7e5fe` — see `known_debts.ui-stale-false-positive`. `git hash-object` reads the working
      tree, so it keeps that property.
    - It must not depend on the checkout's line-ending policy. The second approach hashed raw
      working-tree bytes, which on Windows with `core.autocrlf=true` is a question about the
      checkout rather than about the source: measured 2026-08-27, `hub/ui/src` was byte-identical
      to the commit the stamp named (`git diff` empty, tree clean) with nine tracked files standing
      CRLF on disk against LF in the index, and `/health` reported `ui_stale` regardless. No
      rebuild can clear that, because the next checkout renormalises it back.

    `git hash-object` applies each path's own `.gitattributes`, so a genuine change to a binary
    asset still moves the hash — the normalisation is text-only, exactly as git decides it.

    The same property applies to *which* files are counted, and that was a third false positive
    (2026-09-13, `e9f71c0`): listing only tracked files meant a new source file, built into the
    bundle but not yet `git add`ed when the stamp was recorded, joined the fingerprint only once
    committed — so the stamp that was right when written was wrong the moment it was committed.
    The listing is therefore what a build reads: tracked files that are still on disk, plus
    untracked ones `.gitignore` does not exclude. A deletion is symmetric — the file stops counting
    when it leaves the disk, not when the deletion is committed.
    """
    pathspec = [".", *(f":(exclude){p}" for p in exclude)]
    try:
        listing = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", *pathspec],
            cwd=ui_src,
            capture_output=True,
            text=True,
            timeout=UI_STALENESS_GIT_TIMEOUT_SECONDS,
            **no_console_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listing.returncode != 0 or not listing.stdout.strip():
        return None

    # A tracked file deleted from disk is still in the index until the deletion is committed; it is
    # not source a build can read, so it does not count (see the docstring's last paragraph).
    rel_paths = sorted(set(listing.stdout.splitlines()))
    normalised = _git_normalised_hashes(ui_src, rel_paths)
    if normalised is None:
        return None

    digest = hashlib.sha256()
    for rel_path in rel_paths:
        # Gone from disk -- deleted, or vanished mid-rename since the listing. Skipped, not marked:
        # a marker would make the fingerprint depend on whether the deletion is committed yet.
        if rel_path not in normalised:
            continue
        digest.update(rel_path.encode("utf-8"))
        digest.update(normalised[rel_path].encode("utf-8"))
    return digest.hexdigest()


#: `git hash-object` is invoked in batches so one very large tree cannot overrun the Windows command
#: line (~32 KB). Small enough to be safe for long paths, large enough that the real tree costs one
#: or two subprocesses.
_HASH_OBJECT_BATCH = 200


def _git_normalised_hashes(ui_src: Path, rel_paths: Sequence[str]) -> Optional[dict[str, str]]:
    """`{relative path: git blob id of its working-tree content, filters applied}`.

    Missing paths are simply absent from the mapping rather than failing the batch they are in --
    `git hash-object` aborts the whole invocation on the first unreadable file, and one file
    vanishing mid-rename must not blank the fingerprint for all the others.
    """
    existing = [p for p in rel_paths if (ui_src / p).is_file()]
    hashes: dict[str, str] = {}
    for start in range(0, len(existing), _HASH_OBJECT_BATCH):
        batch = existing[start : start + _HASH_OBJECT_BATCH]
        try:
            result = subprocess.run(
                ["git", "hash-object", "--", *batch],
                cwd=ui_src,
                capture_output=True,
                text=True,
                timeout=30,
                **no_console_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        lines = result.stdout.split()
        if result.returncode != 0 or len(lines) != len(batch):
            return None
        hashes.update(zip(batch, lines, strict=True))
    return hashes


def read_ui_build_stamp(ui_dist: Path) -> Optional[dict]:
    """The recorded assertion that this bundle was built from a particular source state."""
    stamp = ui_dist / UI_BUILD_STAMP.name
    try:
        return json.loads(stamp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _compute_ui_staleness_warning(ui_dist: Path, ui_src: Path) -> Optional[str]:
    """Whether the built UI can still be believed to match its source.

    `hub/hub/static/ui` is a committed build artefact — nothing rebuilds it automatically in a
    source checkout, so it silently drifts behind `hub/ui/src` if a contributor edits the UI
    without rebuilding and recopying. `ui_src` only exists in a source checkout (not in an
    installed package), so this is a no-op for end users.

    This used to be answered by comparing commit dates, which cannot be cleared by doing what it
    asks. A change that leaves the built output byte-identical — types, comments, anything erased
    before the bundle is produced — gives a rebuild nothing to commit, so the artefact's commit
    date never moves and the warning stands forever. A warning that survives its own remedy
    teaches the operator to ignore the one signal that catches a genuinely stale bundle.

    So the bundle carries an *assertion* instead: the source state it was built from. Comparing
    that against the source as it stands answers "was this built from what is here now?", which is
    the question. It is a promise rather than a proof — only rebuilding proves it — but a dated,
    committed, attributable promise is a reviewable diff rather than an invisible omission.

    Where no stamp has been recorded this falls back to the old comparison exactly, so an
    installation carrying no assertion is not thereby declared current.
    """
    if not ui_src.exists() or not ui_dist.exists():
        return None

    stamp = read_ui_build_stamp(ui_dist)
    if stamp and stamp.get("src_fingerprint"):
        current = ui_source_fingerprint(ui_src)
        if current is None:
            return None
        if current == stamp["src_fingerprint"]:
            return None
        detail = (
            f"hub/hub/static/ui asserts it was built from hub/ui/src as of "
            f"{stamp.get('built_at', 'an earlier state')}, but the source has changed since."
        )
        if _has_uncommitted_ui_source(ui_src):
            detail += " hub/ui/src has uncommitted changes."
        # The script first, `make ui` second: `make` is absent from both shells on some supported
        # installations, and an instruction naming a command the operator does not have is one
        # they learn to ignore — including on the occasions it is right. The first command in a
        # sentence is the one that gets pasted.
        return detail + (
            " Run `python scripts/refresh_ui_bundle.py` (or `make ui`) to rebuild and re-record it."
        )

    # Tests are not bundled, so a commit touching only them cannot make the artefact stale.
    src_date = _git_last_commit_iso(ui_src, exclude=("__tests__",))
    dist_date = _git_last_commit_iso(ui_dist)
    if not src_date or not dist_date:
        return None
    if datetime.fromisoformat(src_date) <= datetime.fromisoformat(dist_date):
        return None
    return (
        f"hub/hub/static/ui was last rebuilt {dist_date}, but hub/ui/src has commits "
        f"as recent as {src_date}. Run `cd hub/ui && npm run build` and copy dist/ "
        f"into hub/hub/static/ui to refresh it."
    )


def _has_uncommitted_ui_source(ui_src: Path) -> bool:
    try:
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--", ".", ":(exclude)__tests__"],
            cwd=ui_src,
            capture_output=True,
            text=True,
            timeout=UI_STALENESS_GIT_TIMEOUT_SECONDS,
            **no_console_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return dirty.returncode == 0 and bool(dirty.stdout.strip())


#: `(expires_at, warning)`. A TTL rather than `lru_cache(maxsize=1)`, so a rebuild clears the
#: warning within half a minute instead of requiring a Hub restart.
_ui_staleness_cache: "tuple[float, Optional[str]] | None" = None


def _runtime_kind() -> str:
    """Whether this process is running in a container or directly on the host (F34).

    Reported on `/health` because **this process is the only thing that knows**. The CLI used to
    infer it — `native` if it found a PID file it had written, `docker` otherwise — which made the
    absence of its own bookkeeping proof of a container. Measured 2026-08-25: a Hub started by hand
    with `uvicorn` was reported `running (docker)`.

    `/.dockerenv` is the conventional marker and is present in Docker's own images; `AW_RUNTIME`
    overrides it for anything that containerises differently, so a deployment this check does not
    recognise can state the answer rather than be guessed about.
    """
    declared = os.environ.get("AW_RUNTIME", "").strip()
    if declared:
        return declared
    return "docker" if Path("/.dockerenv").exists() else "native"


def _ui_staleness_warning() -> Optional[str]:
    global _ui_staleness_cache
    now = time.monotonic()
    if _ui_staleness_cache is not None and _ui_staleness_cache[0] > now:
        return _ui_staleness_cache[1]
    warning = _compute_ui_staleness_warning(UI_DIST, UI_SRC)
    _ui_staleness_cache = (now + UI_STALENESS_TTL_SECONDS, warning)
    return warning


async def _ui_staleness_warning_off_loop() -> Optional[str]:
    """`_ui_staleness_warning` for a caller on the event loop: a cached answer is read in place,
    and an expired one is worked out on the blocking pool. Working it out runs git two or three
    times and stats every UI source file, which on the loop held the whole Hub about 300 ms every
    TTL for whoever polls `/health` (F1128)."""
    from . import blocking

    cached = _ui_staleness_cache
    if cached is not None and cached[0] > time.monotonic():
        return cached[1]
    return await blocking.run(_ui_staleness_warning)


def _reset_ui_staleness_cache() -> None:
    """Forget the cached answer. A test seam, and the only way to clear it deliberately."""
    global _ui_staleness_cache
    _ui_staleness_cache = None


#: The routes that take a body over the global cap: a PDF or image for the vault, new or replacing
#: a source's file, whose own limit is `vault.MAX_FILE_BYTES`.
_FILE_UPLOAD_PATH = re.compile(
    r"^/api/v1/projects/[^/]+/vault/(files|sources/src-[0-9a-f]{12}/file)$"
)


class ContentSizeLimitMiddleware:
    """ASGI middleware that rejects request bodies larger than a configured limit.

    Defaults to 1 MB. Enforcing the cap at the middleware layer prevents giant
    payloads from reaching FastAPI validation or route handlers.
    """

    def __init__(
        self,
        app,
        max_size: int = 1_048_576,
        larger: Sequence["tuple[re.Pattern[str], int]"] = (),
    ):
        self.app = app
        self.max_size = max_size
        # (path pattern, limit) for the routes that take a bigger body than everything else.
        self.larger = larger

    def _limit(self, path: str) -> int:
        for pattern, limit in self.larger:
            if pattern.match(path):
                return max(limit, self.max_size)
        return self.max_size

    async def __call__(self, scope: Dict[str, Any], receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        if method in ("GET", "HEAD", "OPTIONS", "TRACE"):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        content_length = headers.get(b"content-length")
        limit = self._limit(scope.get("path", ""))
        if content_length is not None:
            try:
                length = int(content_length.decode())
            except (ValueError, UnicodeDecodeError):
                length = 0
            if length > limit:
                # Read the body before answering (F734). A client that sends its whole body before
                # reading -- Python's urllib, most SDKs -- otherwise meets a socket closed with its
                # bytes unread: the peer resets and the client reports a connection abort, never
                # this sentence. Bounded, so a client declaring gigabytes is not read forever.
                await _discard_body(receive, _DRAIN_LIMIT_BYTES)
                await _send_too_large(send, limit)
                return
            await self.app(scope, receive, send)
            return

        # No Content-Length (a chunked body, F739): there is no declared size to refuse on, so count
        # what arrives. Past the limit the app is told the client went away, its own answer is
        # dropped, and the 413 goes out in its place.
        received = 0
        exceeded = False
        responded = False

        async def counting_receive():
            nonlocal received, exceeded
            if exceeded:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message):
            nonlocal responded
            if exceeded:
                return
            if message.get("type") == "http.response.start":
                responded = True
            await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except Exception:
            if not exceeded:
                raise
        if exceeded and not responded:
            await _discard_body(receive, _DRAIN_LIMIT_BYTES)
            await _send_too_large(send, limit)


async def _send_too_large(send, limit: int) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [[b"content-type", b"application/json"]],
        }
    )
    await send(
        {
            "type": "http.response.body",
            # The limit it applied, which differs by route (F641).
            "body": json.dumps(
                {
                    "detail": f"Request body too large: this route takes at most "
                    f"{_size(limit)} ({limit} bytes)."
                }
            ).encode(),
        }
    )


#: How much of an over-limit body `ContentSizeLimitMiddleware` reads and discards so its 413 can be
#: read (F734). Beyond this the connection is closed unread, as before.
_DRAIN_LIMIT_BYTES = 64 << 20


async def _discard_body(receive, budget: int) -> None:
    """Consume and drop request body messages until the body ends, the client goes, or *budget*."""
    drained = 0
    while drained <= budget:
        message = await receive()
        if message.get("type") != "http.request":
            return
        drained += len(message.get("body", b""))
        if not message.get("more_body", False):
            return


def _size(limit: int) -> str:
    """A byte limit as people read it: `10 MiB`, `512 KiB`."""
    for unit, scale in (("MiB", 1 << 20), ("KiB", 1 << 10)):
        if limit >= scale:
            return f"{limit / scale:g} {unit}"
    return f"{limit} bytes"


#: How many settle passes shutdown makes before it stops waiting for the background run set to
#: empty. A run whose tail raises hands its input back and releases the queue, and that release
#: can legitimately schedule the same agent again -- so the set can refill while it is being
#: settled. The chain is bounded in the product by `DELIVERY_ATTEMPT_LIMIT` (3), so a handful of
#: passes is a real fixed point; this cap is the backstop against a future unbounded respawn.
_MAX_BACKGROUND_SETTLE_PASSES = 5


async def _settle_background_runs() -> None:
    """Cancel and await the in-flight background run tasks, to a fixed point.

    `hub/tests/conftest.py`'s teardown fixture is the reference implementation and the place the
    reasoning for the shape is written out at length. Two differences, both deliberate:

      - it raises `AssertionError` when the cap is reached, which is right for a test and wrong
        here. An instance that has been asked to stop must stop, so reaching the cap is logged at
        WARNING with the count of leftovers and shutdown continues;
      - it runs after every test, where this runs once, after `terminate_all_active_runs()` and
        `shutdown_scheduler()`. Terminating the run *processes* does not settle the in-process
        tasks that were driving them, and stopping the scheduler first is what stops the set being
        refilled behind the settle -- `JobScheduler.shutdown` uses `shutdown(wait=False)`, and
        APScheduler 3.11.2's `AsyncIOExecutor.shutdown` cancels its pending job futures without
        awaiting them, so a settle placed before it would be settling a set a still-firing job can
        add to, and those cancellations would have nowhere to land.

    `difference_update`, not `clear()`: a successor scheduled during the `gather` is already in
    the set by the time it returns, and this pass has not settled it.
    """
    for _ in range(_MAX_BACKGROUND_SETTLE_PASSES):
        leftover = list(agent_trigger._background_runs)
        if not leftover:
            return
        for task in leftover:
            task.cancel()
        await asyncio.gather(*leftover, return_exceptions=True)
        # The `set.discard()` done-callbacks fire via `call_soon` and may not have run yet, so
        # what this pass settled is removed here explicitly.
        agent_trigger._background_runs.difference_update(leftover)

    still_running = list(agent_trigger._background_runs)
    # Dropped rather than kept: these tasks belong to an event loop that is about to close, and
    # `_background_runs` is module-level, so anything left in it would be awaited by a later
    # lifespan in the same process against a loop that no longer exists.
    agent_trigger._background_runs.clear()
    logger.warning(
        "Shutdown: %d background run task(s) did not settle in %d passes; stopping anyway: %r",
        len(still_running),
        _MAX_BACKGROUND_SETTLE_PASSES,
        still_running,
    )


def _url_with_credentials_stripped(url: str) -> str:
    """A non-sqlite `DATABASE_URL` may carry a password in its netloc; the safety
    line in `_log_database_before_opening` must not become a way to print one into
    a log (group 2, task 2.5)."""
    parts = urlsplit(url)
    if not parts.username and not parts.password:
        return url
    netloc = parts.hostname or ""
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _log_database_before_opening() -> None:
    """`lifespan()`'s first statement, before `init_db()` runs -- `init_db` creates
    the sqlite file's directory (`engine.py:346-350`) and sqlite creates the file
    itself, so `exists()` answers differently one line later. No port here (D6):
    `settings.aw_port` is configured intent, not the bound address, and
    `bound_address.py` is still empty at this point in `lifespan()`.
    """
    # Emitted before the root logger is configured (that happens inside `init_db()`'s
    # alembic upgrade, `migrations/env.py:28`), so `logging.lastResort` prints it with
    # no formatter -- the bare message, no `WARNING [hub.main]` prefix (2.2). The
    # message therefore names itself.
    #
    # WARNING, not INFO: measured 2026-09-20, `hub.*` loggers are not enabled for
    # INFO either before `init_db` (no handler; `lastResort` is WARNING-only) or
    # after it (root level is WARN, `alembic.ini:20-22` via `migrations/env.py:28`).
    # "Tidying" this to `logger.info` silently deletes the feature (2.7's first
    # mutation check).
    url = settings.database_url
    if url.startswith("sqlite"):
        db_path = url.replace("sqlite+aiosqlite:///", "")
        existed_before = Path(db_path).exists()
        absolute_path = Path(db_path).resolve()
        logger.warning(
            "Hub database: opening %s (existed before this process opened it: %s, pid %d)",
            absolute_path,
            existed_before,
            os.getpid(),
        )
    else:
        logger.warning(
            "Hub database: opening %s (pid %d)",
            _url_with_credentials_stripped(url),
            os.getpid(),
        )


async def log_journal_mode() -> None:
    """The startup line naming the journal the database runs in (`the-database-stays-fast-as-
    history-grows` D2). WARNING for the reason `_log_database_before_opening` gives: after
    `init_db()`'s alembic `fileConfig` the root logger is WARN, and the operator's detached Hub
    sends its output to DEVNULL, so this line is the one place a refused WAL is ever recorded."""
    try:
        logger.warning(await describe_journal())
    except Exception as exc:  # noqa: BLE001 -- a line about the journal must not stop the Hub
        logger.warning("Hub database: could not read the journal mode: %s", exc)


def freeze_startup_heap() -> None:
    """Take every object alive now out of the garbage collector's reach (F1115). A full
    collection walks every tracked object, and almost all of a running Hub's are what its imports
    and start-up built and never let go of: ~265,000, a 60 ms collection idle and 140-200 ms under
    a retention pass on the operator's copy, each one held on the event loop (HSB-9). Frozen, a
    collection walks only what was made since. Collected first, so no garbage is kept for good."""
    gc.collect()
    gc.freeze()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # F1160: a Hub started inside an agent's run must not hand that run's credential and address
    # to its own runs -- dropped before anything below (the startup re-drain) can start one.
    drop_inherited_run_environment()
    _log_database_before_opening()
    await init_db()
    await log_journal_mode()
    instance_identity.load_or_create()
    await reconcile_interrupted_runs()
    await reconcile_stale_job_runs()
    # A check run a previous Hub left `running` is `interrupted` (approval-runs-the-projects-checks
    # D4), and run again now for a task still waiting for review: nothing about its work was judged
    # (`checks-know-their-phase-and-give-way-to-the-user`, FR-8).
    from . import landing_queue
    from .project_checks import (
        interrupt_leftover_runs,
        load_check_concurrency,
        schedule_rerun_after_hub_stop,
    )

    # How many check runs at once is the operator's (`landing-time-and-test-flakiness-are-
    # measured`, FR-10), read before any run is started again below.
    try:
        await load_check_concurrency()
    except Exception:  # noqa: BLE001 -- the default stands
        logger.warning("could not read the Hub's check concurrency", exc_info=True)
    # A run left `running` by a batch that is no longer checking takes the batch's outcome first.
    try:
        await landing_queue.close_orphaned_check_runs()
    except Exception:  # noqa: BLE001 -- the interruption below still ends it
        logger.warning("could not close check runs of ended batches", exc_info=True)
    await interrupt_leftover_runs()
    # A fails-on-base probe a previous Hub left running ended with it: recorded `did_not_finish`
    # ("Hub restarted"), so no review stays held by it (`evidence-is-shown-to-fail-without-the-
    # change-and-test-edits-are-visible`, D5).
    from .evidence_probe import end_leftover_probes

    try:
        await end_leftover_probes()
    except Exception:  # noqa: BLE001 -- a probe left running still ends at the next start
        logger.warning("could not end the probes a previous Hub left running", exc_info=True)
    schedule_rerun_after_hub_stop()
    # A landing batch a previous Hub left checking is queued again in order, and one that had moved
    # main is recorded landed from main's history: nothing lost, nothing merged twice
    # (`approved-work-merges-in-batches`, FR a-restart-loses-and-repeats-nothing).
    from . import landing_queue

    try:
        await landing_queue.reconcile_at_startup()
    except Exception:  # noqa: BLE001 -- the queue is durable; the next landing looks again
        logger.warning("could not reconcile the landing queue", exc_info=True)
    # A build's PR may have been merged or closed on GitHub while the Hub was down: asked now, in
    # the background, so startup never waits on GitHub (`a-build-lands-as-one-pull-request`, FR-9).
    from . import pull_requests

    try:
        await pull_requests.notice_at_startup()
    except Exception:  # noqa: BLE001 -- the next action asks again
        logger.warning("could not ask GitHub about open pull requests", exc_info=True)
    # A build finished before done meant landed, whose approved work has not landed, runs again
    # (`work-is-done-when-it-has-landed-on-master-not-when-it-is-approved`, FR-8).
    from . import builds

    try:
        await builds.reopen_unfinished()
    except Exception:  # noqa: BLE001 -- each build's next firing asks again
        logger.warning("could not reopen builds whose work has not landed", exc_info=True)
    # Every project's vault holds the note on what its data means before any dashboard tool is
    # called, projects registered before it shipped included (`ask-any-agent-for-a-dashboard-and-
    # get-one-that-stays`, FR-8). Before the scheduler, so no turn starts ahead of it.
    from .data_notes import seed_every_project

    try:
        await seed_every_project()
    except Exception:  # noqa: BLE001 -- best-effort; the next start and every open try again
        logger.warning("could not seed the data notes", exc_info=True)
    await init_scheduler()
    # After the scheduler, which holds the wakes; after both reconciliations, whose rows it reads
    # past (`a-spent-allowance-holds-the-queue`, D5).
    await arm_held_queues()
    # WARNING, not INFO, for the same reason as `_log_database_before_opening`: the root logger is
    # WARN after `init_db()`'s alembic `fileConfig`, so an INFO line never reaches the operator
    # (F449) and "the startup log names that path" would be false.
    try:
        logger.warning("Tool server pinned at %s", tool_server.pinned_server_path())
    except OSError as exc:
        logger.warning("Could not pin the tool server at start: %s", exc)
    for pruned in tool_server.PIN.prune_stale():
        logger.warning("Pruned stale tool server %s", pruned)
    warning = await _ui_staleness_warning_off_loop()
    if warning:
        logger.warning(warning)
    # Ended spans to each project's OTLP endpoint, when one is enabled (trace-1019, D4).
    from .trace_export import run_pusher

    trace_pusher = asyncio.create_task(run_pusher())
    # The one writer of the Hub's own spans, off every request's path
    # (`everything-the-hub-does-is-in-a-trace`, D1).
    from .traces import run_span_writer

    span_writer = asyncio.create_task(run_span_writer())
    # Each project's span counts, refreshed at most once a minute so the trace settings read never
    # counts (`screens-stop-repeating-work-on-every-read`, FR-6).
    from .traces import run_counts_refresher

    counts_refresher = asyncio.create_task(run_counts_refresher())
    # Dead runs, stuck tasks and loops that stopped moving, which nothing else decides
    # (`a-stalled-project-wakes-a-doctor-that-unblocks-it`).
    from .stalls import sweep_forever

    stall_sweep = asyncio.create_task(sweep_forever())
    # A main tip moved outside the Hub (the operator's own merge) refreshes the check results
    # waiting for review, as the Hub's own merge does (`checks-wait-less`, FR-2).
    from .project_checks import watch_main_forever

    main_watch = asyncio.create_task(watch_main_forever())
    # The first turn's context renders the tool surface from `mcp_server`, which loads fastmcp:
    # 1.4 s of imports on the loop, measured, once per process. Imported in a thread at start
    # instead (`turn-starts-approvals-and-evidence-never-freeze-the-hub`, D1). Best-effort.
    import importlib

    from . import blocking

    tool_surface_warmup = asyncio.create_task(
        blocking.run(importlib.import_module, f"{__package__}.mcp_server")
    )
    tool_surface_warmup.add_done_callback(
        lambda task: task.cancelled()
        or task.exception() is None
        or logger.warning("warming the tool surface failed: %s", task.exception())
    )
    # What the tool surface's imports built is start-up's too (`freeze_startup_heap`); not
    # collected first, which would hold the loop while it serves.
    tool_surface_warmup.add_done_callback(lambda _task: gc.freeze())
    # Trace retention and planner statistics, off every request's path
    # (`the-database-stays-fast-as-history-grows`, D4/D5).
    from .db_maintenance import maintain_forever

    maintenance = asyncio.create_task(maintain_forever())
    # Checkpoints taken before titles existed are given one, once, off every request's path; the
    # pass resumes at each start until none is left (`every-checkpoint-findable-and-readable`,
    # FR-12).
    from .checkpoint_fill import run_fill

    checkpoint_fill = asyncio.create_task(run_fill())
    # From here on, a document write refreshes `spec/index.json` and stale hub blocks; never during
    # start-up, so a restart rewrites no project's files on its own (F1157, F1158).
    from . import spec_index_file

    spec_index_file.enable()
    freeze_startup_heap()
    yield
    spec_index_file.disable()
    with contextlib.suppress(Exception):
        await spec_index_file.settle()
    checkpoint_fill.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await checkpoint_fill
    maintenance.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await maintenance
    main_watch.cancel()
    landing_queue.cancel_timers()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await main_watch
    stall_sweep.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await stall_sweep
    trace_pusher.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await trace_pusher
    counts_refresher.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await counts_refresher
    span_writer.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await span_writer
    # The operator's shells, and everything they started (`a-terminal-in-the-side-panel`, FR-9). A
    # Hub that never reaches this line still ends them: each shell's job is kill-on-close.
    from .terminal import registry as terminal_registry

    with contextlib.suppress(Exception):
        await terminal_registry.end_all()
    await terminate_all_active_runs()
    await shutdown_scheduler()
    await _settle_background_runs()
    # Streamed lines still waiting to be written are written before the Hub stops (D3).
    from .output_recording import flush_streamed

    try:
        await flush_streamed()
    except Exception:  # noqa: BLE001 -- shutting down regardless
        logger.warning("Could not store streamed output at shutdown", exc_info=True)
    # Release the pool while the loop is still running, and only after the settle: disposing
    # first takes the connection away from a run that is still using it, which is the failure
    # `hub/tests/conftest.py` documents having already made. This step is safe to reach only
    # because of the `close` listener in `hub/db/engine.py` -- disposing a pool holding a
    # connection whose aiosqlite worker thread has ended never returns without it (F295).
    await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title="AgentWeave Hub",
        description=(
            "Self-hosted collaboration server for AgentWeave agents. "
            "Provides REST + SSE + MCP interfaces for messages, tasks, and human interaction."
        ),
        version=__version__,
        lifespan=lifespan,
        default_response_class=UTF8JSONResponse,
    )
    # The Hub's own warnings go on the trace they happened in (everything-the-hub-does-is-in-a-
    # trace, D7), wherever the record is emitted from.
    install_log_handler()

    # A screen's poll reads, answered whole while nothing they read is written (`read_memo`,
    # HSB-8). Added first, so it is the innermost layer: a repeat skips routing, authentication
    # and serialisation, while every layer that writes a per-request header (CORS answers each
    # caller's own Origin) or has a per-request effect still runs for every request.
    app.add_middleware(read_memo.PollReadMemoMiddleware)

    # CORS — origins configurable via AW_CORS_ORIGINS env var (comma-separated).
    # Default: same-origin only (empty list = browser blocks cross-origin).
    _cors_origins_raw = os.environ.get("AW_CORS_ORIGINS", "")
    _cors_origins = [o.strip() for o in _cors_origins_raw.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Added before the size limit, so it runs after it: a body is read whole only once the limit
    # has passed it.
    app.add_middleware(AgentActionScrubMiddleware)

    app.add_middleware(
        ContentSizeLimitMiddleware,
        max_size=settings.aw_max_body_size,
        larger=[(_FILE_UPLOAD_PATH, vault.MAX_FILE_BYTES)],
    )

    @app.middleware("http")
    async def _observe_bound_address(request: Request, call_next):
        server = request.scope.get("server")
        if server:
            bound_address.observe(server[0], server[1])
            # Startup reconciliation cannot re-drain the agents it repairs, because it runs in
            # `lifespan()` and a run has nowhere to call back to until the line above has run at
            # least once. This is that moment. Fire-and-forget: a queue drain is not this
            # request's business and must never delay or fail it.
            if run_reconciliation.has_deferred_schedules():
                asyncio.create_task(run_reconciliation.drain_deferred_schedules())
        return await call_next(request)

    # A read request resolves each git ref name once (`git_facts`, D4 of
    # `turn-starts-approvals-and-evidence-never-freeze-the-hub`).
    app.add_middleware(git_facts.ReadScopeMiddleware)

    # Added last, so it is outermost: the span covers every layer's answer, the size limit's and the
    # scrubber's included (`everything-the-hub-does-is-in-a-trace`, D3).
    app.add_middleware(RequestTraceMiddleware)

    # One handler rather than a try/except at each of the four call sites — the two task routes
    # times create-and-update. `detail` is written for a reader who has to correct themselves, and
    # the MCP adapter surfaces it verbatim, so this shape is an agent's only feedback on a refusal.
    @app.exception_handler(TransitionRefusedError)
    async def _transition_refused(request: Request, exc: TransitionRefusedError):
        # A gate refusal carries structure as well as a sentence: a surface has to be able to render
        # each blocked requirement and what would satisfy it without parsing prose. The `message`
        # inside it is the same text every other refusal sends, so a caller reading only that keeps
        # working.
        refusal = getattr(exc, "refusal", None)
        return UTF8JSONResponse(
            status_code=exc.http_status,
            content={"detail": refusal.to_dict() if refusal is not None else exc.detail},
        )

    @app.exception_handler(OperationalError)
    async def _database_busy(request: Request, exc: OperationalError):
        # F627: another process holding the database answered every route a bare 500 after the
        # busy timeout (30s, F517) ran out. A lock is a state to wait out, so say so; anything
        # else the driver raises is still a server error.
        if "database is locked" not in str(exc.orig if exc.orig is not None else exc):
            raise exc
        # Logged with the statement and the stack: SQLite also answers `locked` at once, without
        # waiting, to a connection that tries to write while it is still reading an older
        # snapshot, and on CI that came back in under 2s (2026-12-06, 2026-12-08). Without the
        # statement nobody can tell which of the two happened, or where.
        logger.warning(
            "%s %s answered 503, database locked, on: %s",
            request.method,
            request.url.path,
            " ".join(str(exc.statement or "").split())[:500],
            exc_info=exc,
        )
        return UTF8JSONResponse(
            status_code=503,
            headers={"Retry-After": "5"},
            content={
                "detail": (
                    "The database is busy: another connection held it locked and this request "
                    f"could not wait it out (the Hub waits up to "
                    f"{int(SQLITE_BUSY_TIMEOUT_SECONDS)}s). This request did not finish; retry "
                    "it shortly."
                )
            },
        )

    @app.exception_handler(TaskBindingError)
    async def _task_binding_refused(request: Request, exc: TaskBindingError):
        # One handler rather than a raise at each site, for the same reason the transition one is:
        # the refusal reaches HTTP and MCP identically, and a route that forgot to translate it
        # would turn a nameable problem into a 500.
        return UTF8JSONResponse(
            status_code=exc.http_status,
            content={"detail": exc.detail},
        )

    @app.get("/health", include_in_schema=False)
    async def health():
        payload: Dict[str, Any] = {
            "status": "ok",
            "runtime": _runtime_kind(),
            "version": __version__,
            "install": install_kind(),
            **checkout_state(),
        }
        warning = await _ui_staleness_warning_off_loop()
        if warning:
            payload["ui_stale"] = True
            payload["ui_stale_detail"] = warning
        return UTF8JSONResponse(payload)

    app.include_router(v1_router)

    # Serve built React UI if dist/ exists (production Docker image)
    if UI_DIST.exists():
        app.mount(
            "/assets",
            StaticFiles(directory=str(UI_DIST / "assets")),
            name="assets",
        )

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str):
            if full_path.startswith("api/") or full_path == "health":
                raise HTTPException(404)
            if not (UI_DIST / "index.html").exists():
                raise HTTPException(404, "UI not built")
            return HTMLResponse((UI_DIST / "index.html").read_text())

        # F582: `serve_spa` is GET-only and its path matches everything, so Starlette scores it a
        # *partial* match for any other method and a path no route owns answers 405 - telling the
        # caller to change the method when the path is what does not exist. Registering the
        # fallback for every method would instead turn a real route's wrong-method 405 into a 404
        # (a full match beats a partial one), so the 405 is kept only when some other route
        # recognises the path.
        @app.exception_handler(405)
        async def _method_not_allowed(request: Request, exc: Exception):
            scope = request.scope
            owned = any(
                getattr(route, "endpoint", None) is not serve_spa
                and route.matches(scope)[0] is not Match.NONE
                for route in app.router.routes
            )
            if owned:
                return await http_exception_handler(request, exc)  # type: ignore[arg-type]
            return UTF8JSONResponse(status_code=404, content={"detail": "Not Found"})

    return app


app = create_app()


def run() -> None:
    """Entry point for `agentweave-hub` CLI command."""
    import uvicorn

    uvicorn.run("hub.main:app", host=settings.aw_host, port=settings.aw_port, reload=False)


if __name__ == "__main__":
    run()
