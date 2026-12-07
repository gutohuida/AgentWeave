"""Acceptance drive for `each-task-s-briefing-carries-the-few-items-that-matter` (ETSBC-1),
criterion `drive-lesson-reaches-builder-and-reviewer` of FR-4 (task `write-acceptance-drive`),
written before the build.

It starts its own Hub from this checkout's `hub/` on an OS-chosen free port (never :8000 or
:8010), with a fresh database under `testbed/context-pack/<stamp>/` and a bootstrap key of its
own, and a throwaway git project outside this repository. A Haiku builder (Developer) and a Haiku
checker (QA). A stood candidate lesson with trigger paths ['notes/**'] is written straight into
the project's vault (`hub.vault.add_source`, as lessons_drive.py does). A one-task change document
whose task declares files ['notes/hello.txt'] and asks for that file with one line is approved and
built as a flow, so the task's declared files come from materialisation. The drive fires the flow
(`POST /jobs/<job>/run`) when nothing is running, until:

  stage build-run-briefed   an inbound_queue_entries row for the task, not a review, is delivered
                            to a run (delivered_in_run_id set)
  stage build-completed     the task is completed (a send-back is a failure naming this stage)
  stage review-run-briefed  an entry with review_task_id = the task is delivered to a run

Each stage times out after 10 minutes and the drive then fails naming the stage it stopped at.

Checks, each one `check <key>: reached=.. failed_at_assertion=..` line (the drive_baseline shape):

  1 build-briefing-names-lesson   the entry delivered to the build run contains
                                  '## Shown because' and the lesson's id
  2 push-row-recorded             context_pushes holds a `pushed` row for that entry and lesson
  3 review-briefing-names-lesson  the entry delivered to the review run contains REVIEW_HEADING
                                  and the same lesson id

Check 2 is reached only if check 1 passed and the `context_pushes` table exists; check 3 only
if check 2 passed. When check 1 fails at its assertion the drive stops there: on pre-build code
only check 1 is reached, and the baseline claims nothing else.

When the Hub cannot start or no `claude` is on PATH the drive prints a `cannot satisfy:` line and
exits 3, with no retry: the agent running it then calls report_cannot_satisfy.

    py -3.11 scripts/drive/context_pack_drive.py [--port N]     # about 5-25 min of Haiku turns

Exit 0 only if every check passes.
"""

import argparse
import hashlib
import json
import os
import pathlib
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
STAMP = time.strftime("%Y%m%d-%H%M%S")
TESTBED = REPO / "testbed" / "context-pack" / STAMP
DB = TESTBED / "agentweave.db"
# Outside the checkout: the Hub refuses to register a project nested in a task checkout.
PROJECT_ROOT = pathlib.Path(tempfile.gettempdir()) / "context-pack-drive" / STAMP / "proj"
KEY = "aw_live_" + secrets.token_hex(16)
FORBIDDEN_PORTS = {8000, 8010}
HAIKU = "claude-haiku-5-5"
DEV, QA, HOLDER = "Developer", "QA", "Holder"
SECTION_HEADING = "## Shown because"
REVIEW_HEADING = "## Lessons the builder was shown — check they were followed"
STAGE_WAIT = 10 * 60
SAMPLE = 1
REFIRE_EVERY = 20
HUB_WAIT = 180
DOC = "spec/changes/context-pack-drive/spec.json"
LIVE = ("running", "queued", "starting")
FINISHED = ("completed", "under_review", "approved")
CHECK_KEYS = (
    "build-briefing-names-lesson",
    "push-row-recorded",
    "review-briefing-names-lesson",
)
HUB = ""
PORT = 0
RULE = "Write notes in plain sentences, one idea per line."
DESCRIPTION = (
    "Create notes/hello.txt (make the notes directory) holding exactly one line: hello. Change "
    "nothing else. Then call update_task with this task's id and status `completed`. Do not run "
    "tests, do not message anybody, do not ask the operator anything."
)


class Stop(Exception):  # noqa: N818 -- the drive's own stop signal, as in its siblings
    """A stage did not complete."""


def log(text):
    print(text, flush=True)


def api(method, path, body=None, timeout=120, key=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        HUB + path if path.startswith("/api/") else HUB + "/api/v1" + path,
        data,
        {"Authorization": "Bearer " + (key or KEY), "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode()[:4000]
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        return 0, str(exc)


def ro(sql, args=()):
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def rw(sql, args=()):
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    try:
        con.execute(sql, args)
        con.commit()
    finally:
        con.close()


def git(root, *args):
    out = subprocess.run(
        ["git", "-c", "user.email=d@example.invalid", "-c", "user.name=drive", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return out.returncode, out.stdout.strip()


def free_port():
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in FORBIDDEN_PORTS:
            return port


def start_hub(wanted):
    global PORT, HUB
    TESTBED.mkdir(parents=True)
    # The drive may run inside an agent turn on another Hub: hand this one none of its HUB_URL,
    # credentials or tool-server bin, or its agents' tool calls would go there.
    env = {k: v for k, v in os.environ.items() if k != "HUB_URL" and not k.startswith("AW_")}
    env["PATH"] = os.pathsep.join(
        p
        for p in env.get("PATH", "").split(os.pathsep)
        if "tool-server" not in p.replace("\\", "/")
    )
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB.as_posix()}"
    env["AW_BOOTSTRAP_API_KEY"] = KEY
    tail = ""
    for attempt in range(3):
        PORT = wanted if wanted and attempt == 0 else free_port()
        if PORT in FORBIDDEN_PORTS:
            raise Stop(f"port {PORT} is not a scratch port")
        HUB = f"http://127.0.0.1:{PORT}"
        log_path = TESTBED / f"hub-{attempt}.log"
        handle = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
        proc = subprocess.Popen(
            [
                "py",
                "-3.11",
                "-m",
                "uvicorn",
                "hub.main:app",
                "--port",
                str(PORT),
                "--host",
                "127.0.0.1",
            ],
            cwd=str(REPO / "hub"),
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        end = time.time() + HUB_WAIT
        while time.time() < end and proc.poll() is None:
            if api("GET", "/projects", timeout=10)[0] == 200:
                log(f"started a throwaway Hub on :{PORT} from {REPO / 'hub'} on {DB}")
                return proc
            time.sleep(2)
        stop_hub(proc)
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
        log(f"the throwaway Hub did not come up on :{PORT} (attempt {attempt + 1}):\n{tail}")
    cannot_satisfy(f"the throwaway Hub did not start in three attempts: {tail[-400:]!r}")


def stop_hub(proc):
    if proc is not None:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)


def cannot_satisfy(why):
    log(f"cannot satisfy: {why}")
    sys.exit(3)


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


# ---------------------------------------------------------------------------------------------
# The throwaway project
# ---------------------------------------------------------------------------------------------


def payload():
    return {
        "schema_version": 1,
        "kind": "change-spec",
        "title": "Context pack drive",
        "summary": "The repository holds a hello note.",
        "problem": "The repository has no notes/hello.txt.",
        "scope": {"in_scope": ["notes/hello.txt"], "non_goals": ["Anything else"]},
        "requirements": [
            {
                "key": "hello-note",
                "modal": "MUST",
                "statement": "The repository MUST hold notes/hello.txt reading hello.",
            }
        ],
        "acceptance_criteria": [
            {
                "key": "says-hello",
                "requirement": "hello-note",
                "given": "the repository",
                "when": "notes/hello.txt is read",
                "then": "it reads hello",
                "how_to_check": "cat notes/hello.txt",
                "checked_by": "agent",
            }
        ],
        "tasks": [
            {
                "key": "t1",
                "title": "Add notes/hello.txt",
                "description": DESCRIPTION,
                "requirements": ["hello-note"],
                "files": ["notes/hello.txt"],
                "builder": DEV,
                "checker": QA,
            }
        ],
        "delivery": {
            "mode": "flow",
            "agent": DEV,
            "checker": QA,
            "stop_when_queue_empties": True,
            "cron": "0 0 1 1 *",
            "reasons": {"mode": "The drive.", "agent": "The drive."},
        },
    }


def write_lesson(base):
    """A stood candidate lesson with trigger paths ['notes/**'], written straight into the vault."""
    code, settings = api("GET", f"{base}/vault/settings")
    if code != 200:
        raise Stop(f"vault settings unreadable: {code} {str(settings)[:300]}")
    sys.path.insert(0, str(REPO / "hub"))
    from hub import vault  # noqa: PLC0415 -- needs the path set above

    stamp = time.strftime("%Y-%m-%d")
    entry = vault.add_source(
        PROJECT_ROOT,
        pathlib.Path(settings["effective_private_location"]),
        name="Notes in plain sentences",
        type="lesson",
        visibility="tracked",
        content=f"{RULE}\n\nBecause a reader scans notes.\n",
        made_by={"operator": True},
        lesson={
            "state": "candidate",
            "trigger": {"paths": ["notes/**"], "capability": None, "reason_classes": []},
            "rule": RULE,
            "reason": "Because a reader scans notes.",
            "example": None,
            "cites": ["tt-context-pack-drive"],
            "origin": {
                "kind": "retrospective",
                "build": None,
                "task": None,
                "transition": None,
                "source": None,
            },
            "repeats": [],
            "challenge": {
                "verdict": "stand",
                "reason": "written by the drive",
                "model": "drive",
                "at": stamp,
            },
            "closed": None,
            "last_validated": stamp,
        },
    )
    git(PROJECT_ROOT, "add", "-A")
    git(PROJECT_ROOT, "commit", "-q", "-m", "the drive's lesson")
    return entry["id"]


def setup(state):
    PROJECT_ROOT.mkdir(parents=True)
    git(PROJECT_ROOT, "init", "-q", "-b", "main")
    (PROJECT_ROOT / "README.md").write_text("Scratch.\n", encoding="utf-8")
    (PROJECT_ROOT / ".gitignore").write_text(".agentweave/\n", encoding="utf-8")
    git(PROJECT_ROOT, "add", ".")
    git(PROJECT_ROOT, "commit", "-q", "-m", "seed")
    code, project = api(
        "POST", "/projects/open", {"path": str(PROJECT_ROOT), "name": f"context-pack-{STAMP}"}
    )
    if code not in (200, 201):
        raise Stop(f"setup: the project did not open: {code} {project}")
    pid = project["id"]
    base = f"/projects/{pid}"
    state["base"], state["pid"] = base, pid
    api("PATCH", base, {"main_branch": "main"})
    code, runner = api(
        "POST", f"{base}/runners", {"name": "Haiku", "cli": "claude", "model": HAIKU}
    )
    if code not in (200, 201):
        raise Stop(f"setup: no Haiku runner: {code} {runner}")
    for name in (DEV, QA, HOLDER):
        code, out = api("POST", f"{base}/agents", {"name": name, "runner_id": runner["id"]})
        if code not in (200, 201):
            raise Stop(f"setup: agent {name}: {code} {out}")
    # A held run of Holder: its credential is the agent that confirms the criterion.
    hold, token = "run-ctxpack-" + secrets.token_hex(4), "aw_run_" + secrets.token_urlsafe(24)
    rw(
        "insert into runs (id, project_id, agent, status, started_at, initiator, turn_depth, "
        "capability_token_hash) values (?, ?, ?, 'running', ?, 'operator', 0, ?)",
        (hold, pid, HOLDER, now(), hashlib.sha256(token.encode("utf-8")).hexdigest()),
    )
    state["hold"] = hold

    state["lesson"] = write_lesson(base)
    log(f"lesson {state['lesson']} (stood candidate, trigger paths ['notes/**'])")

    quoted = urllib.parse.quote(DOC)
    code, out = api(
        "POST",
        f"{base}/project/documents",
        {"title": "Context pack drive", "kind": "change-spec", "path": DOC},
    )
    if code != 201:
        raise Stop(f"setup: document not created: {code} {str(out)[:300]}")
    code, out = api("PUT", f"{base}/project/documents/{DOC}/content", {"document": payload()})
    if code != 200:
        raise Stop(f"setup: document not saved: {code} {str(out)[:600]}")
    code, out = api(
        "POST",
        "/agent-actions/spec/documents/confirm-criteria",
        {"path": DOC, "confirmations": [{"criterion": "says-hello", "kind": "new"}]},
        key=token,
    )
    if code != 200:
        raise Stop(f"setup: criterion not confirmed: {code} {str(out)[:400]}")
    _, read = api("GET", f"{base}/project/spec?path={quoted}")
    code, out = api(
        "POST",
        f"{base}/project/documents/phase?path={quoted}&to=approved",
        {
            "reason": "drive",
            "approve_anyway": True,
            "content_version": (read or {}).get("content_version"),
        },
    )
    if code != 200:
        raise Stop(f"setup: document not approved: {code} {str(out)[:600]}")
    code, out = api(
        "POST",
        f"{base}/project/documents/build?path={quoted}",
        {"driver": "flow", "level": "reviewed", "builder": DEV, "checker": QA, "landing": "main"},
    )
    if code != 200:
        raise Stop(f"setup: the flow was not created: {code} {str(out)[:600]}")
    state["build"] = ((out.get("build_outcome") or {}).get("build") or {}).get("id")
    rows = ro(
        "select t.id, t.loop_id from tasks t join spec_documents s on t.spec_document_id = s.id "
        "where s.project_id = ? and s.path = ?",
        (pid, DOC),
    )
    if len(rows) != 1:
        raise Stop(f"setup: the task did not materialise: {rows}")
    task, loop = rows[0]
    job = ro("select job_id from loops where id = ?", (loop,))[0][0]
    state["task"], state["job"] = task, job
    files = ro("select declared_files from tasks where id = ?", (task,))[0][0]
    log(f"project {pid} root {PROJECT_ROOT}\n  task {task} job {job} files {files}")


# ---------------------------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------------------------


def live_runs(pid, hold):
    return ro(
        f"select id from runs where project_id=? and status in ({','.join('?' * len(LIVE))}) "
        "and id != ?",
        (pid, *LIVE, hold),
    )


def stage(state, name, done):
    """Fire the flow while nothing runs, sampling every second, until *done()* is truthy."""
    started = last_fire = time.time()
    fired = False
    while time.time() - started < STAGE_WAIT:
        value = done()
        if value:
            log(f"  [{name}] done after {int(time.time() - started)}s")
            return value
        if not live_runs(state["pid"], state["hold"]) and (
            not fired or time.time() - last_fire >= REFIRE_EVERY
        ):
            code, out = api("POST", f"{state['base']}/jobs/{state['job']}/run")
            log(f"  [{name}] fired {state['job']}: {code} {str(out)[:120]}")
            fired, last_fire = True, time.time()
        time.sleep(SAMPLE)
    raise Stop(f"stage {name} timed out after {STAGE_WAIT // 60} minutes")


def status(task):
    return ro("select status from tasks where id=?", (task,))[0][0]


def build_entry(task):
    rows = ro(
        "select id, content from inbound_queue_entries where task_id=? and review_task_id is null "
        "and delivered_in_run_id is not null order by sequence limit 1",
        (task,),
    )
    return rows[0] if rows else None


def review_entry(task):
    rows = ro(
        "select id, content from inbound_queue_entries where review_task_id=? "
        "and delivered_in_run_id is not null order by sequence limit 1",
        (task,),
    )
    return rows[0] if rows else None


def drive(state, verdict):
    lesson, task = state["lesson"], state["task"]

    entry = stage(state, "build-run-briefed", lambda: build_entry(task))
    entry_id, content = entry
    shown = SECTION_HEADING in content and lesson in content
    verdict["build-briefing-names-lesson"] = (
        True,
        shown,
        f"entry {entry_id}: '{SECTION_HEADING}' in it: {SECTION_HEADING in content}; "
        f"lesson {lesson} in it: {lesson in content}; briefing tail: {content[-300:]!r}",
    )
    if not shown:
        return  # nothing past a failed check 1 is claimed

    def completed():
        got = status(task)
        if got == "revision_needed":
            raise Stop(f"stage build-completed: the build was sent back ({got}), not completed")
        return got in FINISHED

    stage(state, "build-completed", completed)

    def pushed():
        try:
            return ro(
                "select id, rank from context_pushes where entry_id=? and lesson_id=? and "
                "outcome='pushed'",
                (entry_id, lesson),
            )
        except sqlite3.OperationalError as exc:
            return exc

    rows = pushed()
    missing = isinstance(rows, sqlite3.OperationalError)
    verdict["push-row-recorded"] = (
        not missing,
        bool(rows) and not missing,
        f"context_pushes: {rows}",
    )
    if missing or not rows:
        return

    review = stage(state, "review-run-briefed", lambda: review_entry(task))
    rcontent = review[1]
    verdict["review-briefing-names-lesson"] = (
        True,
        REVIEW_HEADING in rcontent and lesson in rcontent,
        f"entry {review[0]}: REVIEW_HEADING in it: {REVIEW_HEADING in rcontent}; lesson in it: "
        f"{lesson in rcontent}; briefing tail: {rcontent[-300:]!r}",
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0, help="a spare port (never 8000 or 8010)")
    args = parser.parse_args()
    if shutil.which("claude") is None:
        cannot_satisfy("no `claude` executable on PATH, so no Haiku turn can run")
    started, state, verdict, proc = time.time(), {}, {}, None
    try:
        proc = start_hub(args.port)
        setup(state)
        drive(state, verdict)
    except Stop as exc:
        log(f"stopped: {exc}")
    finally:
        base, build = state.get("base"), state.get("build")
        if base and build:
            api("POST", f"{base}/project/builds/{build}/stop")
        if state.get("hold"):
            try:
                rw("update runs set status='completed', ended_at=? where id=?", (now(), state["hold"]))
            except sqlite3.Error:
                pass
        stop_hub(proc)
    log(f"\nper-check result ({int(time.time() - started)}s, artefacts {TESTBED}):")
    # Only reached checks print as `check` lines, so the output pastes into a drive_baseline as is.
    for key in CHECK_KEYS:
        if key in verdict:
            reached, passed, detail = verdict[key]
            log(
                f"check {key}: reached={'yes' if reached else 'no'} "
                f"failed_at_assertion={'yes' if reached and not passed else 'no'} -- {detail[:600]}"
            )
    unreached = [k for k in CHECK_KEYS if k not in verdict]
    if unreached:
        log(f"\nnot reached (not part of any baseline): {', '.join(unreached)}")
    sys.exit(0 if all(verdict.get(k, (0, 0))[1] for k in CHECK_KEYS) else 1)


if __name__ == "__main__":
    main()
