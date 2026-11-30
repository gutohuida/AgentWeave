"""Acceptance drive for `live-updates-stop-causing-request-bursts` (spdoc-8cf55f0e5d0f), 2026-11-29.

Criteria:
  drive-build-tab-calm (FR-1)   while a two-task build runs, with one tab on the build view and one on
                                the board, every request a tab sends that is not a kept timer (build
                                figures, landing checks) is never one of two for the same resource
                                within 1 s, follows an event in that resource's map by at most 1 s,
                                and every resource the events affect is requested again after its
                                last event. The report gives, per run end, the requests each resource
                                received and the spread of that run end's events.
  idle-spec-page-silent (FR-6)  a spec page left open 60 s on the finished build, with no event,
                                sends no request.
  running-build-no-timer (FR-6) the build view's read (`.../project/builds/<id>/tasks`) is never
                                requested during the build except within 1 s of an event in its map.

The Hub. It starts its own Hub from THIS checkout's `hub/` (so it serves this checkout's committed UI
bundle) on a fresh database on a scratch port (:8139; never :8000, and not :8010, which orchestrates
the agents building this change and serves the main checkout's bundle, not the one under test), with
no `HUB_URL`, `AW_*` variable or tool-server on PATH inherited from the turn that runs it. The
project is a scratch git repository under the main checkout's `testbed/`.

The scenario. A Haiku runner; Builder and Builder2 each build one task of an approved two-task
document, Checker checks both; the build is started through the operator's route as a flow at
Reviewed, landing on main, and the drive fires the flow itself until the build ends. Tab A is on the
build view, tab B on the board, both opened before the first firing. Once the build has finished,
tab C opens the document's spec page and is left alone for 60 s.

What is recorded. Every API request each tab sends (Playwright's `requestfinished`/`requestfailed`,
timed by the request's own start time) and every stream event (a separate `/api/v1/events`
connection read in a thread, timed on arrival). A tab's first SETTLE_S seconds are its load and are
not judged. A resource is a GET's path and query; its map is the set of event types whose entry in
`hub/ui/src/__tests__/fixtures/eventResourceMap.json` (today's captured map) refreshes a query key of
the resource's family (FAMILY below), plus the build figures on run and check events.

The spread of a run end's events. The run end is a `run_completed`/`run_failed`/`run_stopped`/
`run_interrupted` of the project; its events are the project's events from 1 s before it, chained
while each next one arrives within CHAIN_S of the previous, up to 10 s after. If any run end's spread
is wider than 1 s, the drive prints `SPREAD WIDER THAN 1 s` (the window would not remove repeats).

Prints one line per check in the `drive_baseline` shape
    check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>
writes `log.json` (everything recorded) and `report.json` (per resource, per run end) to
testbed/live-update-requests/<HHMMSS>/, and exits 1 if any check failed. Takes 5-20 minutes.

    py -3.11 scripts/drive/live_update_requests.py
    py -3.11 scripts/drive/live_update_requests.py --keep              # leave the Hub up
    py -3.11 scripts/drive/live_update_requests.py --replay <log.json> # analyse a recorded run again
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
FIXTURE = REPO / "hub" / "ui" / "src" / "__tests__" / "fixtures" / "eventResourceMap.json"
PORT = 8139
HUB = f"http://127.0.0.1:{PORT}"
KEY = "aw_live_" + secrets.token_hex(16)
STAMP = time.strftime("%H%M%S")
HAIKU = "claude-haiku-4-5-20251001"
DOC = "spec/changes/two-notes/spec.json"
LIMIT = 25 * 60
SETTLE_S = 8.0
# How long the tabs stay on after the build ends, so a 3 s debounce's request is seen.
TAIL_S = 5.0
IDLE_S = 60.0
WINDOW_S = 1.0
CHAIN_S = 1.5
RUN_ENDS = ("run_completed", "run_failed", "run_stopped", "run_interrupted")
# Requests a kept timer sends (FR-9, FR-10): judged by neither the 1 s pairs nor the event rule.
KEPT_TIMERS = ("buildFigures", "task/checks")
# The timers task adds the build figures key to the run and check events' entries (design).
ADDED = {"buildFigures": {*RUN_ENDS, "run_started", "task_checks_started", "task_checks_finished",
                          "task_landing_changed"},
         "manager/retrospectives": {"manager_run_started", "manager_run_ended"},
         "manager/pre-mortems": {"manager_run_started", "manager_run_ended"},
         "manager/runs": {"manager_run_started", "manager_run_ended"}}
# Applied in place or pushed whole, so they refetch nothing a build view or board reads: they do not
# chain a run end's events together.
STREAMED = {"agent_output", "context_warning", "task_stage", "connected"}


def _testbed():
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            cwd=REPO, capture_output=True, text=True).stdout.strip()
    return (pathlib.Path(common).parent if common else REPO) / "testbed"


OUT = _testbed() / "live-update-requests" / STAMP
DB = OUT / "hub.db"


class SetupError(Exception):
    """The scenario could not be built: the drive says nothing about the product."""


# ── Resource families: a request's URL and a query key, named alike ─────────────────────────────


URL_FAMILY = [
    (r"^projects$", "projects"),
    (r"^projects/[^/]+/project/builds/[^/]+/figures", "buildFigures"),
    (r"^projects/[^/]+/project/builds/[^/]+/tasks", "builds/read"),
    (r"^projects/[^/]+/(project/)?builds", "builds"),
    (r"^projects/[^/]+/tasks/[^/?]+/checks", "task/checks"),
    (r"^projects/[^/]+/tasks/[^/?]+/(integrations|transitions|integration-preview)", "task"),
    (r"^projects/[^/]+/tasks", "tasks"),
    (r"^projects/[^/]+/project/next-slice-offers", "nextSliceOffers"),
    (r"^projects/[^/]+/project/spec/evidence", "specEvidence"),
    (r"^projects/[^/]+/project/spec/coverage", "specCoverage"),
    (r"^projects/[^/]+/project/spec/requirements", "specRequirements"),
    (r"^projects/[^/]+/project/spec/requirement", "specRequirement"),
    (r"^projects/[^/]+/project/spec/drift", "specDrift"),
    (r"^projects/[^/]+/project/spec/(defects|amendments)", "specs"),
    (r"^projects/[^/]+/project/specs", "specs"),
    (r"^projects/[^/]+/project/documents", "specDocuments"),
    (r"^projects/[^/]+/project/spec", "spec"),
    (r"^projects/[^/]+/agents/[^/]+/chat", "chat"),
    (r"^projects/[^/]+/agents/[^/]+/conversations", "conversations"),
    (r"^projects/[^/]+/agents/launchability", "agents"),
    (r"^projects/[^/]+/agents/[^/?]+/(lines|timeline|output|sessions)", "agents/sub"),
    (r"^projects/[^/]+/manager/jobs/[^/]+/retrospectives", "manager/retrospectives"),
    (r"^projects/[^/]+/manager/jobs/[^/]+/pre-mortems", "manager/pre-mortems"),
    (r"^projects/[^/]+/manager/runs", "manager/runs"),
    (r"^projects/[^/]+/manager/activity", "manager/activity"),
    (r"^projects/[^/]+/manager/jobs", "manager/jobs"),
    (r"^projects/[^/]+/main/github", "mainAgainstGitHub"),
    (r"^projects/[^/]+/([^/?]+)", None),  # the first segment, as it is
]

def url_family(path):
    for pattern, family in URL_FAMILY:
        m = re.match(pattern, path)
        if m:
            return family or m.group(m.lastindex or 0)
    return path


def key_family(key):
    if key[0] == "projects":
        return "projects"
    kind = key[2]
    if kind == "builds" and len(key) > 3 and key[3] == "read":
        return "builds/read"
    if kind == "task" and len(key) > 4 and key[4] == "checks":
        return "task/checks"
    if kind in ("task",):
        return "task"
    if kind == "agent" and "chat" in key:
        return "chat"
    if kind == "agent" and "conversations" in key:
        return "conversations"
    if kind == "agent":
        return "agents/sub"
    if kind == "agents" and len(key) > 4:
        return "agents/sub"
    if kind == "manager" and len(key) > 3:
        return "manager/" + str(key[3])
    return kind


def event_map():
    """{family: set of event types refreshing it}, from today's captured map plus the additions."""
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    families = defaultdict(set)
    for event, entry in fixture["events"].items():
        for part in ("tab", "tab_after_debounce", "screens"):
            for key in entry[part]:
                families[key_family(key)].add(event)
    for family, events in ADDED.items():
        families[family] |= events
    # The task story is read under `tasks/<id>/story` but keyed `['project', p, 'tasks', ...]`.
    return dict(families)


# ── The Hub ─────────────────────────────────────────────────────────────────────────────────────


def api(method, path, body=None, timeout=60, key=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        HUB + "/api/v1" + path, data,
        {"Authorization": "Bearer " + (key or KEY), "Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode()[:4000]
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text
    except urllib.error.URLError as exc:
        return 0, str(exc)


def as_agent(pid, agent, method, path, body=None):
    """One agent-plane call as *agent*, through a run credential that lives for the call: a run
    row seeded as the Hub tests seed one, completed straight after (as d1120's drive does)."""
    token = "aw_run_" + secrets.token_urlsafe(24)
    run_id = "run-lurdrive-" + secrets.token_hex(4)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    con.execute(
        "insert into runs (id, project_id, agent, status, started_at, initiator, turn_depth, "
        "capability_token_hash) values (?, ?, ?, 'running', ?, 'operator', 0, ?)",
        (run_id, pid, agent, now, hashlib.sha256(token.encode()).hexdigest()))
    con.commit()
    try:
        return api(method, "/agent-actions" + path, body, key=token)
    finally:
        con.execute("update runs set status='completed', ended_at=? where id=?", (now, run_id))
        con.commit()
        con.close()


def ro(sql, args=()):
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def poll(fn, secs=15.0, every=0.5, wait=time.sleep):
    end = time.time() + secs
    while time.time() < end:
        try:
            if fn():
                return True
        except Exception:  # noqa: BLE001 -- a row not yet written
            pass
        wait(every)
    return False


def start_hub():
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            sys.exit(f"refusing to run: something already answers on :{PORT}")
    OUT.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k != "HUB_URL" and not k.startswith("AW_")}
    env["PATH"] = os.pathsep.join(
        p for p in env.get("PATH", "").split(os.pathsep) if "tool-server" not in p.replace("\\", "/"))
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB.as_posix()}"
    env["AW_BOOTSTRAP_API_KEY"] = KEY
    log = open(OUT / "hub.log", "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
    proc = subprocess.Popen(
        ["py", "-3.11", "-m", "uvicorn", "hub.main:app", "--port", str(PORT), "--host", "127.0.0.1"],
        cwd=str(REPO / "hub"), env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    if not poll(lambda: api("GET", "/projects")[0] == 200, 120):
        proc.kill()
        sys.exit(f"the Hub did not come up; see {OUT / 'hub.log'}")
    print(f"started a Hub on :{PORT} from {REPO / 'hub'} on {DB}", flush=True)
    return proc


def stop_hub(proc):
    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)


class Stream(threading.Thread):
    """The stream's events, each timed on arrival, read on a connection of its own."""

    def __init__(self):
        super().__init__(daemon=True)
        self.events = []
        self.ready = threading.Event()

    def run(self):
        request = urllib.request.Request(HUB + "/api/v1/events",
                                         headers={"Authorization": "Bearer " + KEY})
        while True:
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    self.ready.set()
                    kind, data = "message", []
                    for raw in response:
                        line = raw.decode("utf-8").rstrip("\r\n")
                        if line.startswith("event:"):
                            kind = line[6:].strip()
                        elif line.startswith("data:"):
                            data.append(line[5:].strip())
                        elif not line:
                            if data and kind != "message":
                                try:
                                    body = json.loads("\n".join(data))
                                except ValueError:
                                    body = {"raw": "\n".join(data)}
                                self.events.append({"t": time.time(), "type": kind, "data": body})
                            kind, data = "message", []
            except Exception as exc:  # noqa: BLE001 -- reconnect, and say so in the log
                self.events.append({"t": time.time(), "type": "_stream_dropped", "data": str(exc)})
                time.sleep(1)


# ── The scenario ────────────────────────────────────────────────────────────────────────────────


def git(root, *args):
    return subprocess.run(["git", "-c", "user.email=d@example.invalid", "-c", "user.name=d", *args],
                          cwd=root, check=True, capture_output=True, text=True).stdout


def payload():
    def task(key, word, builder):
        return {"key": key, "title": f"Add {word}.txt", "requirements": [word], "files": [f"{word}.txt"],
                "description": (f"Create the file {word}.txt at the repository root holding the single "
                                f"line `{word}`. Change nothing else. Record evidence for the requirement "
                                "with the file's content, then move this task to completed."),
                "builder": builder, "checker": "Checker"}
    words = ("hello", "bye")
    return {
        "schema_version": 1, "kind": "change-spec", "title": "Two notes",
        "summary": "Two one-line files.", "problem": "The repository has no notes.",
        "scope": {"in_scope": ["hello.txt", "bye.txt"], "non_goals": ["Anything else"]},
        "requirements": [{"key": w, "modal": "MUST", "statement": f"The repository MUST hold {w}.txt reading {w}."}
                         for w in words],
        "acceptance_criteria": [{"key": f"says-{w}", "requirement": w, "given": "the repository checked out",
                                 "when": f"{w}.txt is read", "then": f"it reads {w}",
                                 "how_to_check": f"cat {w}.txt", "checked_by": "agent"} for w in words],
        "tasks": [task("t1", "hello", "Builder"), task("t2", "bye", "Builder2")],
        "delivery": {"mode": "flow", "agent": "Builder", "stop_when_queue_empties": True,
                     "cron": "0 0 1 1 *", "reasons": {"mode": "Two tasks.", "agent": "The drive."}},
    }


def setup():
    root = OUT / "proj"
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / "README.md").write_text("A scratch project for the live-update requests drive.\n",
                                    encoding="utf-8")
    (root / ".gitignore").write_text(".agentweave/\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "seed")
    code, project = api("POST", "/projects/open", {"path": str(root), "name": f"calm-{STAMP}"})
    if code not in (200, 201):
        raise SetupError(f"open the project: {code} {project}")
    pid = project["id"]
    base = f"/projects/{pid}"
    api("PATCH", base, {"main_branch": "main"})
    api("PUT", f"{base}/settings", {"allow_agent_jobs": True})
    code, runner = api("POST", f"{base}/runners", {"name": "Haiku", "cli": "claude", "model": HAIKU})
    if code not in (200, 201):
        raise SetupError(f"a Haiku runner: {code} {runner}")
    for name in ("Builder", "Builder2", "Checker"):
        code, out = api("POST", f"{base}/agents", {"name": name, "runner_id": runner["id"]})
        if code not in (200, 201):
            raise SetupError(f"agent {name}: {code} {out}")
    quoted = urllib.parse.quote(DOC, safe="")
    for method, path, body in (
            ("POST", f"{base}/project/documents", {"title": "Two notes", "kind": "change-spec", "path": DOC}),
            ("PUT", f"{base}/project/documents/{DOC}/content", {"document": payload()})):
        code, out = api(method, path, body)
        if code not in (200, 201):
            raise SetupError(f"{method} {path}: {code} {str(out)[:400]}")
    code, out = as_agent(pid, "Checker", "POST", "/spec/documents/confirm-criteria",
                         {"path": DOC, "confirmations": [{"criterion": f"says-{w}", "kind": "new"}
                                                         for w in ("hello", "bye")]})
    if code != 200:
        raise SetupError(f"confirm the criteria: {code} {str(out)[:400]}")
    _, read = api("GET", f"{base}/project/spec?path={quoted}")
    code, out = api("POST", f"{base}/project/documents/phase?path={quoted}&to=approved",
                    {"reason": "drive", "approve_anyway": True,
                     "content_version": read.get("content_version") if isinstance(read, dict) else None})
    if code != 200:
        raise SetupError(f"approve: {code} {str(out)[:400]}")
    code, out = api("POST", f"{base}/project/documents/build?path={quoted}",
                    {"driver": "flow", "level": "reviewed", "builders": ["Builder", "Builder2"],
                     "task_builders": {"t1": "Builder", "t2": "Builder2"}, "checker": "Checker",
                     "landing": "main"})
    if code != 200:
        raise SetupError(f"build: {code} {str(out)[:400]}")
    build_id = ((out.get("build_outcome") or {}).get("build") or {}).get("id")
    rows = ro("select t.id, t.loop_id from tasks t join spec_documents d on d.id=t.spec_document_id "
              "where d.project_id=? and d.path=?", (pid, DOC))
    loop = rows[0][1] if rows else None
    job = ro("select job_id from loops where id=?", (loop,))[0][0] if loop else None
    if not (build_id and job and len(rows) == 2):
        raise SetupError(f"no flow over both tasks: build={build_id} job={job} tasks={rows}")
    return pid, root, build_id, job, [r[0] for r in rows]


class Tabs:
    """Browser tabs, each its own session, recording every API request it sends."""

    def __init__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.launch()
        self.requests = []
        self.opened = {}
        self.errors = []

    def open(self, name, pid, query):
        context = self.browser.new_context(viewport={"width": 1440, "height": 940})
        session = json.dumps({"apiKey": KEY, "hubUrl": HUB})
        context.add_init_script(
            f"try {{ sessionStorage.setItem('agentweave-session', {json.dumps(session)});"
            f"localStorage.setItem('agentweave-selected-project', {json.dumps(pid)}); }} catch (e) {{}}")
        page = context.new_page()

        def record(request, failed=False):
            url = urllib.parse.urlsplit(request.url)
            if not url.path.startswith("/api/v1/") or url.path == "/api/v1/events":
                return
            start = (request.timing or {}).get("startTime") or 0
            self.requests.append({
                "tab": name, "t": start / 1000 if start > 0 else time.time(), "method": request.method,
                "path": url.path[len("/api/v1/"):], "query": url.query, "failed": failed})

        page.on("requestfinished", record)
        page.on("requestfailed", lambda r: record(r, True))
        page.on("pageerror", lambda e: self.errors.append(f"{name} pageerror: {e}"))
        self.opened[name] = time.time()
        page.goto(f"{HUB}/?project={pid}&{query}", wait_until="domcontentloaded")
        self.page = page
        return page

    def wait(self, secs):
        """Sleep while letting Playwright deliver the tabs' events."""
        self.page.wait_for_timeout(int(secs * 1000))

    def close(self):
        self.browser.close()
        self._pw.stop()


def runs_busy(pid):
    return ro("select id from runs where project_id=? and status in ('running', 'queued', 'starting') "
              "and id not like 'run-lurdrive-%'",
              (pid,))


def run_build(tabs, pid, build_id, job, task_ids):
    start = time.time()
    while time.time() - start < LIMIT:
        code, out = api("POST", f"/projects/{pid}/jobs/{job}/run")
        print(f"  fired: {code} {str(out)[:120]}", flush=True)
        tabs.wait(3)
        poll(lambda: not runs_busy(pid), 10 * 60, every=2, wait=tabs.wait)
        statuses = [ro("select status from tasks where id=?", (t,))[0][0] for t in task_ids]
        state = ro("select state from builds where id=?", (build_id,))[0][0]
        print(f"  {int(time.time() - start)}s tasks {statuses} build {state}", flush=True)
        if state != "running":
            break
        tabs.wait(4)
    return ro("select state from builds where id=?", (build_id,))[0][0]


def drive():
    proc = start_hub()
    stream = Stream()
    tabs = None
    log = {"stamp": STAMP, "hub": HUB, "commit": subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True).stdout.strip()}
    try:
        pid, _root, build_id, job, task_ids = setup()
        log.update(pid=pid, build=build_id, tasks=task_ids)
        print(f"project {pid} build {build_id} job {job} tasks {task_ids}", flush=True)
        stream.start()
        if not stream.ready.wait(20):
            raise SetupError("the stream did not open")
        tabs = Tabs()
        tabs.open("build", pid, f"tab=spec&view=build&focus={build_id}")
        tabs.open("board", pid, "tab=tasks")
        tabs.wait(SETTLE_S + 2)
        log["build_started"] = time.time()
        state = run_build(tabs, pid, build_id, job, task_ids)
        log["build_ended"] = time.time()
        log["build_state"] = state
        print(f"build {state}", flush=True)
        tabs.wait(TAIL_S)
        quoted = urllib.parse.quote(DOC, safe="")
        tabs.open("spec", pid, f"tab=spec&document={quoted}")
        tabs.wait(SETTLE_S)
        log["idle_from"] = time.time()
        tabs.wait(IDLE_S)
        log["idle_to"] = time.time()
        return True, ""
    except SetupError as exc:
        print(f"SETUP {exc}", flush=True)
        return False, f"not reached: {exc}"
    finally:
        if tabs:
            log["opened"] = tabs.opened
            log["requests"] = tabs.requests
            log["page_errors"] = tabs.errors
            tabs.close()
        log["events"] = stream.events
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "log.json").write_text(json.dumps(log, indent=1), encoding="utf-8")
        print(f"log: {OUT / 'log.json'}", flush=True)
        if ARGS.keep:
            print(f"Hub left up on {HUB} (key {KEY}); stop pid {proc.pid}")
        else:
            stop_hub(proc)
        drive.log = log


# ── The analysis ────────────────────────────────────────────────────────────────────────────────


def resource(r):
    return r["path"] + ("?" + r["query"] if r["query"] else "")


def run_end_groups(events):
    """Each run end with its events: the project's events from 1 s before it, then each next one
    arriving within CHAIN_S of the previous, up to 10 s after; streamed lines and stage frames are
    listed but neither chain nor count. `followers` are the refreshing events after the chain broke,
    up to 10 s after the run end: what a 1 s window would still fetch for separately."""
    groups = []
    for index, end in enumerate(events):
        if end["type"] not in RUN_ENDS:
            continue
        t0 = end["t"]
        before = [e for e in events[:index] if t0 - e["t"] <= WINDOW_S and e["type"] not in STREAMED]
        chained, last, followers = [], t0, []
        for e in events[index + 1:]:
            if e["t"] - t0 > 10:
                break
            if e["type"] in STREAMED:
                continue
            if followers or e["t"] - last > CHAIN_S:
                followers.append(e)
                continue
            chained.append(e)
            last = e["t"]
        members = before + [end] + chained
        first, final = members[0]["t"], members[-1]["t"]
        groups.append({
            "run_end": end["type"], "at": t0, "agent": (end["data"] or {}).get("agent"),
            "first": first, "last": final, "spread_s": round(final - first, 3),
            "events": [{"type": e["type"], "offset_s": round(e["t"] - t0, 3)} for e in members],
            "followers": [{"type": e["type"], "offset_s": round(e["t"] - t0, 3)} for e in followers],
        })
    return groups


def affects(event, family, causes):
    """Whether *event* refreshes *family*: its type is in the family's map, except that the
    conversation lists follow only an event naming a conversation (`applyInvalidation`'s tail), as
    the captured map, delivered with a payload naming one, cannot tell."""
    if event["type"] not in causes:
        return False
    if family == "conversations" and event["type"] != "session_synced":
        return bool((event.get("data") or {}).get("conversation_id"))
    return True


def analyse(log):
    families = event_map()
    pid = log.get("pid")
    events = sorted((e for e in log.get("events", [])
                     if isinstance(e.get("data"), dict) and e["data"].get("project_id") == pid),
                    key=lambda e: e["t"])
    requests = sorted((r for r in log.get("requests", []) if r["method"] == "GET"), key=lambda r: r["t"])
    start, end = log.get("build_started", 0), log.get("build_ended", 0)
    checks, report = {}, {"run_ends": [], "resources": {}, "unmapped": []}

    # drive-build-tab-calm
    pairs, unprompted, stale, unmapped = [], [], [], set()
    for tab in ("build", "board"):
        settled = log.get("opened", {}).get(tab, 0) + SETTLE_S
        mine = [r for r in requests if r["tab"] == tab and r["t"] >= settled and start <= r["t"] <= end + TAIL_S]
        by_resource = defaultdict(list)
        for r in mine:
            by_resource[resource(r)].append(r)
        for name, rows in by_resource.items():
            family = url_family(rows[0]["path"])
            causes = families.get(family)
            report["resources"][f"{tab} {name}"] = {"family": family, "requests": len(rows)}
            if family in KEPT_TIMERS:
                continue
            for a, b in zip(rows, rows[1:], strict=False):
                if b["t"] - a["t"] < WINDOW_S:
                    pairs.append(f"{tab} {name} {round(b['t'] - a['t'], 3)}s apart")
            if not causes:
                unmapped.add(f"{tab} {family}: {name}")
                continue
            for r in rows:
                if not any(affects(e, family, causes) and 0 <= r["t"] - e["t"] <= WINDOW_S for e in events):
                    prior = [e for e in events if affects(e, family, causes) and e["t"] <= r["t"]]
                    gap = f"{round(r['t'] - prior[-1]['t'], 1)}s after {prior[-1]['type']}" if prior else "no prior event"
                    unprompted.append(f"{tab} {name} ({gap})")
            last = [e for e in events if affects(e, family, causes) and e["t"] <= end]
            if last and not any(r["t"] > last[-1]["t"] for r in rows):
                stale.append(f"{tab} {name} (last {last[-1]['type']})")
    report["unmapped"] = sorted(unmapped)
    groups = run_end_groups(events)
    for g in groups:
        g["requests"] = {}
        for r in requests:
            if g["first"] <= r["t"] <= g["last"] + WINDOW_S and r["tab"] in ("build", "board"):
                g["requests"][f"{r['tab']} {resource(r)}"] = g["requests"].get(f"{r['tab']} {resource(r)}", 0) + 1
        g["requests"] = dict(sorted(g["requests"].items(), key=lambda kv: -kv[1]))
    report["run_ends"] = groups
    reached = bool(groups) and log.get("build_state") == "finished"
    failed = bool(pairs or unprompted or stale)
    worst = max((g["spread_s"] for g in groups), default=0)
    detail = (f"{len(groups)} run end(s), widest spread {worst}s; {len(pairs)} same-resource pair(s) within 1 s "
              f"(e.g. {pairs[:3]}); {len(unprompted)} request(s) not within 1 s of an event in their map "
              f"(e.g. {unprompted[:3]}); {len(stale)} resource(s) not re-read after their last event "
              f"(e.g. {stale[:3]})")
    if not reached:
        detail = f"build {log.get('build_state')}, {len(groups)} run end(s) seen; " + detail
    checks["drive-build-tab-calm"] = (reached, reached and failed, detail)
    report["pairs"], report["unprompted"], report["stale"] = pairs, unprompted, stale
    report["widest_spread_s"] = worst

    # running-build-no-timer
    read_path = f"projects/{pid}/project/builds/{log.get('build')}/tasks"
    causes = families.get("builds/read", set())
    reads = [r for r in requests if r["tab"] == "build" and r["path"] == read_path and start <= r["t"] <= end
             and r["t"] >= log.get("opened", {}).get("build", 0) + SETTLE_S]
    timed = [r for r in reads if not any(e["type"] in causes and 0 <= r["t"] - e["t"] <= WINDOW_S for e in events)]
    checks["running-build-no-timer"] = (
        bool(reads) and reached, bool(timed),
        f"{len(reads)} build read(s) during the build, {len(timed)} not within 1 s of an event in its map"
        + (f"; gaps between them {[round(b['t'] - a['t'], 1) for a, b in zip(reads, reads[1:], strict=False)][:12]}" if reads else ""))

    # idle-spec-page-silent
    lo, hi = log.get("idle_from"), log.get("idle_to")
    if lo and hi:
        idle = [r for r in requests if r["tab"] == "spec" and lo <= r["t"] <= hi]
        quiet = [e for e in events if lo <= e["t"] <= hi]
        counts = defaultdict(int)
        for r in idle:
            counts[resource(r)] += 1
        checks["idle-spec-page-silent"] = (
            True, bool(idle),
            f"{len(idle)} request(s) in {int(hi - lo)} s idle with {len(quiet)} event(s): "
            + json.dumps(dict(sorted(counts.items(), key=lambda kv: -kv[1]))))
    else:
        checks["idle-spec-page-silent"] = (False, False, "the idle spec page was not reached")
    return checks, report


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="leave the scratch Hub running")
    parser.add_argument("--replay", help="analyse a recorded log.json instead of driving")
    ARGS = parser.parse_args()
    if ARGS.replay:
        log, out = json.loads(pathlib.Path(ARGS.replay).read_text(encoding="utf-8")), pathlib.Path(ARGS.replay).parent
        why = ""
    else:
        ok, why = drive()
        log, out = drive.log, OUT
    checks, report = analyse(log)
    (out / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(f"report: {out / 'report.json'}")
    print()
    for g in report["run_ends"]:
        top = list(g["requests"].items())[:6]
        print(f"run end {g['run_end']} ({g['agent']}): spread {g['spread_s']}s over {len(g['events'])} events "
              f"{[(e['type'], e['offset_s']) for e in g['events']]}; then within 10 s "
              f"{[(e['type'], e['offset_s']) for e in g['followers']]}; most-requested {top}")
    if report["widest_spread_s"] > WINDOW_S:
        print(f"SPREAD WIDER THAN 1 s: widest run end spread {report['widest_spread_s']}s")
    if report["unmapped"]:
        print(f"resources no event maps to (not judged): {report['unmapped']}")
    print()
    bad = False
    for key in ("drive-build-tab-calm", "running-build-no-timer", "idle-spec-page-silent"):
        reached, failed, detail = checks[key]
        if why and not reached:
            detail = why
        bad = bad or failed or not reached
        print(f"check {key}: reached={'yes' if reached else 'no'} "
              f"failed_at_assertion={'yes' if failed else 'no'} -- {detail}")
    return 1 if bad else 0


ARGS = argparse.Namespace(keep=False, replay=None)

if __name__ == "__main__":
    sys.exit(main())
