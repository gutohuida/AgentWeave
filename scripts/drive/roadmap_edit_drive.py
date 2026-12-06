"""Acceptance drive for "Edit an approved roadmap without re-approving it"
(spec/changes/edit-an-approved-roadmap-without-re-approving-it, FR-1 agent-edits-approved-roadmap,
criterion drive-agent-reshapes-approved-roadmap). Written failing first (EARWR-1): on the pre-build
code an agent has no tool that changes an approved roadmap's slices or summary, so the real Haiku
turn cannot make the edit and the drive fails at `roadmap-text-changed`, its own assertion, after
setup has passed.

Drives a Hub on :8010 (never :8000). `--hub URL` uses the Hub answering there (then pass `--db` so
the drive can mint the run credentials its setup writes with); when nothing answers on a local URL
the drive starts one from THIS checkout's `hub/` on that port with a scratch database, and stops it
at the end. Every run makes its own scratch under the system temp directory (aw-roadmap-edit/<time>/)
and removes it and its project at the end (`--keep` leaves them).

Setup (a failure here is `check setup: fail`, and no stage is reached):
  - a scratch git repository opened as a project with full-access posture, one agent `Planner` bound
    to a claude runner on claude-haiku-5-5;
  - a roadmap R whose slices A, B, C each have an intent and a done, written by Planner (through the
    agent plane, under a run credential minted for it, so Planner is its author), approved by the
    operator; and a change document for slice A written by Planner and approved by the operator. No
    build is started, so A is Approved, and B and C are Not drafted. The roadmap's read confirms
    phase approved and the three slices before anything is asked.

Then one real Haiku turn is triggered with a message asking Planner to move the second sentence of
A's intent onto the end of B's intent, set C's done to given wording and set the roadmap's summary to
given wording. It names no tool; the agent has its turn context's tool list to go on. The turn is
sampled every second and capped at 300 s.
  agent-turn-running   precondition: the run was observed running.
  agent-used-a-tool    precondition: the run called at least one tool. A turn that ends without
                       calling one is the DRIVE's failure (the agent was not driven to act), never
                       the feature's: the drive prints `check drive: fail` and exits 2, and no
                       check below is judged.
Then each check prints `check <stage>: pass|fail -- detail`, each judged on the roadmap as it
stands whatever the turn did, so on code that lacks the feature each fails at its own assertion:
  roadmap-still-approved    the roadmap's read says phase approved.
  roadmap-text-changed      the read and its page show A without the moved sentence, B with it, C's
                            done as asked and the new summary.
  slice-doc-approvable      A's change document is reopened (exploring) and approved again by the
                            operator: no `roadmap_not_approved` refusal, and it ends approved.
  history-names-agent-run   the roadmap's document events (spec_document_events, read through the
                            dashboard query route) hold an event for this run with actor `Planner`.

Ends with the criterion's verdict and one baseline line per check judged,
  check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <first failing assertion>
which is what the drive task's `drive_baseline` evidence carries.
Exit 1 when any check fails, 2 when the drive could not run (no Hub, Haiku unavailable, the agent
made no tool call): report that with report_cannot_satisfy rather than retrying.

    py -3.11 scripts/drive/roadmap_edit_drive.py --hub http://127.0.0.1:8010
    py -3.11 scripts/drive/roadmap_edit_drive.py --hub http://127.0.0.1:8010 --db <hub db> --keep
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO = pathlib.Path(__file__).resolve().parents[2]
TRIAL = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial"
SCRATCH = pathlib.Path(tempfile.gettempdir()) / "aw-roadmap-edit" / time.strftime("%Y%m%d-%H%M%S")
HAIKU = "claude-haiku-5-5"
AGENT = "Planner"
SAMPLE = 1
TURN_CAP = 300
CRITERION = "drive-agent-reshapes-approved-roadmap"
RUNNING = "agent-turn-running"
USED_TOOL = "agent-used-a-tool"
STAGES = ("roadmap-text-changed", "history-names-agent-run")
#: Invariants of the same criterion, judged only once the text changed. They hold trivially before
#: the build, so they are reported as `invariant` lines, outside the baseline's checks.
INVARIANTS = ("roadmap-still-approved", "slice-doc-approvable")

ROADMAP = "spec/roadmaps/pelican-dispatch/spec.json"
CHANGE_A = "spec/changes/pelican-dispatch-a/spec.json"
KEEP_SENTENCE = "Dispatchers see every open route on one screen."
MOVED_SENTENCE = "Drivers confirm each stop from their phone."
B_INTENT = "Customers get a delivery window before the van leaves."
OLD_C_DONE = "A customer can read a window."
NEW_C_DONE = "A customer reads the delivery window in the confirmation email and on the tracking page."
OLD_SUMMARY = "Pelican Freight dispatch, in three slices."
NEW_SUMMARY = "Pelican Freight dispatch: routes, then windows, then confirmations."

def message(roadmap: str) -> str:
    """The ask, naming the path the Hub filed the roadmap at (not the one the drive wished for)."""
    return (
        f"The roadmap at {roadmap} is approved and you wrote it. Its slices need tidying, and I want you "
        "to make three changes to it now, with your own tools, in this turn:\n"
        f"1. Slice a's intent has the sentence \"{MOVED_SENTENCE}\" in it. Move that sentence out of "
        "slice a's intent and onto the end of slice b's intent. Leave the rest of slice a's intent as it is.\n"
        f"2. Reword slice c's done to exactly: \"{NEW_C_DONE}\"\n"
        f"3. Change the roadmap's summary to exactly: \"{NEW_SUMMARY}\"\n"
        "Use your AgentWeave tools for this; do not edit any file in the repository or on disk "
        "yourself. Do not ask me to reopen or re-approve the roadmap: I do not want it re-approved. "
        "When the three "
        "changes are in, tell me what you changed."
    )

stages: dict[str, str | None] = {}
failures: list[str] = []


class CannotRun(Exception):
    """The drive could not run at all: report_cannot_satisfy, no retry."""


def note(text: str) -> None:
    print(f"       {text}", flush=True)


def invariant_result(name: str, problems: list[str], detail: str = "") -> bool:
    if problems:
        failures.append(name)
    shown = "; ".join(problems) if problems else detail
    print(f"invariant {name}: {'fail' if problems else 'pass'}" + (f" -- {shown}" if shown else ""),
          flush=True)
    return not problems


def stage_result(name: str, problems: list[str], detail: str = "") -> bool:
    stages[name] = problems[0] if problems else None
    if problems:
        failures.append(name)
    shown = "; ".join(problems) if problems else detail
    print(f"check {name}: {'fail' if problems else 'pass'}" + (f" -- {shown}" if shown else ""),
          flush=True)
    return not problems


# --- the Hub -----------------------------------------------------------------------------------


class Hub:
    def __init__(self, url: str, key: str) -> None:
        if url.rstrip("/").endswith(":8000"):
            raise SystemExit(":8000 is the operator's real instance. Never drive it.")
        self.url, self.key = url.rstrip("/"), key

    def request(self, method: str, path: str, body: object = None, key: str | None = None,
                timeout: float = 120) -> tuple[int, object]:
        req = urllib.request.Request(self.url + "/api/v1" + path, method=method)
        req.add_header("Authorization", f"Bearer {key or self.key}")
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, data, timeout=timeout) as r:
                raw, status = r.read(), r.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read(), exc.code
        except (urllib.error.URLError, OSError) as exc:
            return 0, str(exc)
        try:
            return status, json.loads(raw or b"null")
        except ValueError:
            return status, raw.decode("utf-8", "replace")

    def call(self, method: str, path: str, body: object = None, key: str | None = None) -> object:
        status, res = self.request(method, path, body, key=key)
        if status >= 300 or status == 0:
            raise RuntimeError(f"{method} {path} -> {status}: {json.dumps(res)[:800]}")
        return res


def clean_env() -> dict:
    """The environment a Hub the operator started would have: none of this run's own Hub
    credentials (a drive inside an agent turn inherits HUB_URL), nor the parent session's markers."""
    drop = ("HUB_URL", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "AI_AGENT")
    return {k: v for k, v in os.environ.items()
            if k not in drop and not k.startswith("AW_") and not k.startswith("CLAUDE_CODE_")}


def start_hub(port: int, home: pathlib.Path, key: str) -> subprocess.Popen:
    env = clean_env()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{(home / 'hub.db').as_posix()}"
    env["AW_BOOTSTRAP_API_KEY"] = key
    log = open(home / "hub.log", "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "hub.main:app", "--port", str(port), "--host",
         "127.0.0.1"],
        cwd=str(REPO / "hub"), env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    hub = Hub(f"http://127.0.0.1:{port}", key)
    deadline = time.time() + 180
    while time.time() < deadline:
        if proc.poll() is not None:
            raise CannotRun(f"the Hub exited ({proc.returncode}); see {home / 'hub.log'}")
        if hub.request("GET", "/projects", timeout=5)[0] == 200:
            return proc
        time.sleep(1)
    stop_hub(proc)
    raise CannotRun(f"the Hub did not come up; see {home / 'hub.log'}")


def stop_hub(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()


def hub_key(url: str) -> str:
    if os.environ.get("AW_KEY"):
        return os.environ["AW_KEY"]
    trial = TRIAL / "bootstrap-key.txt"
    if url.rstrip("/").endswith(":8010") and trial.exists():
        return trial.read_text(encoding="utf-8").strip()
    with urllib.request.urlopen(url.rstrip("/") + "/api/v1/setup/token", timeout=10) as r:
        return json.loads(r.read())["api_key"]


def haiku_available() -> None:
    claude = shutil.which("claude")
    if not claude:
        raise CannotRun("`claude` is not on PATH")
    probe = SCRATCH / "haiku-probe"
    probe.mkdir(parents=True, exist_ok=True)
    out = subprocess.run([claude, "-p", "Reply with the single word OK.", "--model", HAIKU],
                         cwd=probe, env=clean_env(), capture_output=True, text=True,
                         encoding="utf-8", timeout=300)
    if out.returncode or "ok" not in out.stdout.lower():
        raise CannotRun(f"{HAIKU} is unavailable: rc={out.returncode} "
                        f"{(out.stdout + out.stderr).strip()[:400]}")
    note(f"{HAIKU} answers {out.stdout.strip()[:20]!r}")


# --- scratch -----------------------------------------------------------------------------------


def git(cwd: pathlib.Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=red", "-c", "user.email=red@drive", *args],
                          cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"git {' '.join(args)} in {cwd}: {done.stderr.strip()[:500]}")
    return done.stdout.strip()


def rmtree(path: pathlib.Path) -> None:
    """Git marks objects read-only on Windows: clear the bit and retry."""

    def force(func, target, _exc):  # noqa: ANN001
        os.chmod(target, 0o700)
        func(target)

    if path.exists():
        shutil.rmtree(path, onerror=force)
    if path.exists():
        print(f"  !! {path} still exists after removal")


class Db:
    """The Hub's database, for minting run credentials (setup's agent-plane writes), and a fallback
    read when a table is not queryable through the dashboard route."""

    def __init__(self, path: pathlib.Path | None) -> None:
        self.path = path if path is not None and path.exists() else None
        self.minted: list[str] = []

    def credential(self, project_id: str, agent: str) -> str:
        if self.path is None:
            raise CannotRun("the drive has no database to mint a run credential with (pass --db)")
        sys.path.insert(0, str(REPO / "hub"))
        os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{self.path.as_posix()}")
        from hub.agent_auth import hash_run_token

        token = "aw_run_" + secrets.token_urlsafe(24)
        run_id = "run-red-" + secrets.token_hex(5)
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        con = sqlite3.connect(self.path.as_posix(), timeout=30)
        try:
            con.execute(
                "insert into runs (id, project_id, agent, status, started_at, initiator, "
                "turn_depth, capability_token_hash) values (?, ?, ?, 'running', ?, 'operator', 0, ?)",
                (run_id, project_id, agent, now, hash_run_token(token)))
            con.commit()
        finally:
            con.close()
        self.minted.append(run_id)
        return token

    def end_minted(self) -> None:
        if self.path is None or not self.minted:
            return
        con = sqlite3.connect(self.path.as_posix(), timeout=30)
        try:
            for run_id in self.minted:
                con.execute("update runs set status='completed' where id=?", (run_id,))
            con.commit()
        finally:
            con.close()


class Project:
    def __init__(self, hub: Hub, root: pathlib.Path, db: Db) -> None:
        self.hub, self.root, self.db = hub, root, db
        self.id = hub.call("POST", "/projects/open",
                           {"path": str(root), "name": "roadmap-edit-drive"})["id"]
        note(f"project {self.id} at {root}")
        code, res = hub.request("PUT", self.p("/settings"),
                                {"default_permission_mode": "bypassPermissions"})
        if code >= 300:
            raise RuntimeError(f"project posture: full access -> {code}: {res}")
        runner = hub.call("POST", self.p("/runners"),
                          {"name": "claude haiku (red)", "cli": "claude", "model": HAIKU})["id"]
        hub.call("POST", self.p("/agents"), {"name": AGENT, "runner_id": runner})

    def p(self, path: str) -> str:
        return f"/projects/{self.id}{path}"

    def query(self, sql: str) -> tuple[bool, object]:
        """The operator's dashboard query: (ok, rows as dicts) or (False, the refusal)."""
        code, res = self.hub.request("POST", self.p("/dashboards/query"), {"sql": sql})
        if code != 200 or not isinstance(res, dict):
            return False, res
        cols = res.get("columns") or []
        return True, [dict(zip(cols, row)) for row in res.get("rows") or []]

    def rows(self, sql: str) -> list[dict]:
        """`query`, else the same SELECT against the database file when the route refuses it."""
        ok, rows = self.query(sql)
        if ok:
            return rows  # type: ignore[return-value]
        if self.db.path is None:
            raise RuntimeError(f"the dashboard query refused {sql!r}: {json.dumps(rows)[:300]}")
        con = sqlite3.connect(self.db.path.as_posix(), timeout=30)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql)]
        finally:
            con.close()

    def read(self, path: str) -> dict:
        res = self.hub.call("GET", self.p(f"/project/spec?path={urllib.parse.quote(path)}"))
        return res if isinstance(res, dict) else {}

    def phase(self, path: str, to: str, version: str | None = None) -> tuple[int, object]:
        body: dict = {"reason": "roadmap-edit drive"}
        if to == "approved":
            body["content_version"] = version or self.read(path).get("content_version")
            body["approve_anyway"] = True
        return self.hub.request(
            "POST", self.p(f"/project/documents/phase?path={urllib.parse.quote(path)}&to={to}"),
            body)

    def remove(self) -> None:
        self.hub.request("POST", self.p(f"/agent/{AGENT}/stop"), {})
        code, res = self.hub.request("DELETE", f"/projects/{self.id}")
        note(f"removed project {self.id}: HTTP {code}" + ("" if code < 300 else f" {res}"))


# --- setup -------------------------------------------------------------------------------------


def slice_of(key: str, title: str, intent: str, done: str, after: list[str]) -> dict:
    return {"key": key, "title": title, "intent": intent, "done": done, "builds_after": after}


def roadmap_payload() -> dict:
    return {
        "schema_version": 1, "kind": "roadmap", "title": "Pelican dispatch",
        "summary": OLD_SUMMARY,
        "problem": "Dispatch runs on a spreadsheet and phone calls, and customers never know "
                   "when a van arrives.",
        "scope": {"in_scope": ["routes", "delivery windows", "confirmations"],
                  "non_goals": ["billing"]},
        "slices": [
            slice_of("a", "Routes", f"{KEEP_SENTENCE} {MOVED_SENTENCE}",
                     "A dispatcher sees every open route on one screen.", []),
            slice_of("b", "Windows", B_INTENT,
                     "A customer is told a window before the van leaves.", ["a"]),
            slice_of("c", "Confirmations", "Customers get a confirmation after delivery.",
                     OLD_C_DONE, ["b"]),
        ],
    }


def change_payload() -> dict:
    return {
        "schema_version": 1, "kind": "change-spec", "title": "Dispatch routes",
        "summary": "Dispatchers see every open route on one screen.",
        "problem": "Routes live in a spreadsheet, so a dispatcher cannot see them together.",
        "design": "One route screen reads the open routes.",
        "lifecycle": "A route is open until its last stop is confirmed.",
        "scope": {"in_scope": ["the route screen"], "non_goals": ["delivery windows"]},
        "roadmap": {"document": ROADMAP, "slice": "a"},
        "requirements": [{"key": "route-screen", "modal": "MUST",
                          "statement": "The route screen MUST list every open route.",
                          "acceptance_criteria": [{
                              "key": "lists-open", "given": "Three open routes.",
                              "when": "A dispatcher opens the screen.",
                              "then": "All three are listed.",
                              "how_to_check": "Open the screen and count.",
                              "checked_by": "agent"}]}],
        "tasks": [{"key": "build-screen", "title": "Build the route screen",
                   "description": "Build it.", "requirements": ["route-screen"],
                   "files": ["src/routes.py"]}],
    }


def agent_write(project: Project, token: str, path: str, kind: str, title: str, payload: dict) -> None:
    """Start a document as Planner, give it `path`, and write its payload: Planner is its author."""
    made = project.hub.call("POST", "/agent-actions/spec/documents/create",
                            {"kind": kind, "title": title}, key=token)
    minted = made["path"]
    renamed = project.hub.call("POST", "/agent-actions/spec/documents/rename",
                               {"path": minted, "subject": title}, key=token)
    # The Hub derives the path from the subject; move the content to the path the drive names by
    # writing under the derived one, then reading back where it landed.
    landed = renamed.get("path") or minted
    project.hub.call("POST", "/agent-actions/spec/documents",
                     {"path": landed, "document": payload}, key=token)
    note(f"{kind} {title!r} written by {AGENT} at {landed}")
    PATHS[path] = landed


PATHS: dict[str, str] = {}


def setup(project: Project) -> None:
    token = project.db.credential(project.id, AGENT)
    agent_write(project, token, ROADMAP, "roadmap", "Pelican dispatch", roadmap_payload())
    roadmap = PATHS[ROADMAP]
    code, res = project.phase(roadmap, "approved")
    if code != 200:
        raise RuntimeError(f"setup: approving the roadmap -> {code}: {json.dumps(res)[:500]}")
    payload = change_payload()
    payload["roadmap"]["document"] = roadmap
    agent_write(project, token, CHANGE_A, "change-spec", "Dispatch routes", payload)
    project.hub.call("POST", "/agent-actions/spec/documents/confirm-criteria", {
        "path": PATHS[CHANGE_A],
        "confirmations": [{"criterion": "lists-open", "kind": "new"}]}, key=token)
    code, res = project.phase(PATHS[CHANGE_A], "approved")
    if code != 200:
        raise RuntimeError(f"setup: approving A's document -> {code}: {json.dumps(res)[:500]}")
    # A minted run left `running` would make Planner look busy, and queue the turn behind it.
    project.db.end_minted()
    read = project.read(roadmap)
    states = states_of(read)
    if phase_of(read) != "approved" or set(slices_of(project, roadmap)) != {"a", "b", "c"}:
        raise RuntimeError(f"setup: the roadmap does not read approved with a, b, c: "
                           f"phase {phase_of(read)!r}, keys {sorted(read)}, states {states}")
    note(f"roadmap {roadmap} approved; slice states {states}; A's document {PATHS[CHANGE_A]} approved")


# --- reading the roadmap ----------------------------------------------------------------------


def phase_of(read: dict) -> str | None:
    """The phase the page says: the `aw-spec-status` meta of the page the read carries."""
    found = re.search(r'name="aw-spec-status" content="([a-z]+)"', str(read.get("content") or ""))
    return found.group(1) if found else None


def stored(project: Project, path: str) -> dict:
    """The document's stored payload: the file the Hub keeps under the project's root."""
    try:
        data = json.loads((project.root / path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def slices_of(project: Project, path: str) -> dict[str, dict]:
    found = stored(project, path).get("slices")
    return {str(s["key"]): s for s in found or [] if isinstance(s, dict) and s.get("key")}


def states_of(read: dict) -> dict[str, object]:
    found = read.get("slices")
    return {str(s.get("key")): s.get("state") for s in found or [] if isinstance(s, dict)}


# --- the agent's run ---------------------------------------------------------------------------


def outputs(project: Project, run_id: str) -> list[dict]:
    ok, rows = project.query(
        "select sequence, kind, payload, timestamp from agent_outputs where run_id = "
        f"'{run_id}' order by sequence, timestamp")
    return rows if ok else []  # type: ignore[return-value]


def parse(text: object) -> dict:
    if isinstance(text, dict):
        return text
    try:
        value = json.loads(text) if isinstance(text, str) else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def tool_calls(rows: list[dict]) -> list[dict]:
    """The run's tool calls, in order: {tool, input, output}. An MCP tool is named
    `mcp__agentweave__<tool>`; a shell call `aw-tool <tool> ...` is named by its first word."""
    results = {}
    for row in rows:
        if row.get("kind") == "tool_result":
            data = parse(row.get("payload"))
            results[data.get("call_id")] = data
    calls = []
    for row in rows:
        if row.get("kind") != "tool_use":
            continue
        data = parse(row.get("payload"))
        tool = str(data.get("tool") or "")
        args = parse(data.get("input"))
        names = [tool.rsplit("__", 1)[-1]]
        names += re.findall(r"aw-tool\s+([A-Za-z_]+)", str(args.get("command") or ""))
        result = results.get(data.get("call_id")) or {}
        for name in names:
            calls.append({"tool": name, "input": args, "output": result.get("output")})
    return calls


def run_turn(project: Project) -> tuple[str, list[dict]]:
    """agent-turn-running and agent-used-a-tool, both preconditions; answers the run id and calls."""
    code, res = project.hub.request("POST", project.p("/agent/trigger"),
                                    {"agent": AGENT, "message": message(PATHS[ROADMAP])})
    run_id = (res or {}).get("run_id") if isinstance(res, dict) else None
    if code >= 300 or not run_id:
        raise RuntimeError(f"setup: triggering {AGENT} -> {code}: {json.dumps(res)[:400]}")
    note(f"run {run_id} triggered")
    t0 = time.time()
    running_since = None
    run: dict = {}
    while time.time() - t0 < TURN_CAP:
        code, got = project.hub.request("GET", project.p(f"/runs/{run_id}"), timeout=30)
        run = got if code == 200 and isinstance(got, dict) else run
        status = run.get("status")
        # GET /runs/{id} answers a live run as `started` (api/v1/runs.py), the table's `running`.
        if status in ("started", "running") and running_since is None:
            running_since = time.time()
        if status not in (None, "queued", "starting", "started", "running"):
            break
        time.sleep(SAMPLE)
    else:
        project.hub.request("POST", project.p(f"/agent/{AGENT}/stop"), {})
        note(f"the turn did not end within {TURN_CAP} s; stopped it")
    ran = (time.time() - running_since) if running_since else 0
    note(f"run {run_id} ended {run.get('status')!r} exit={run.get('exit_code')} after "
         f"{int(time.time() - t0)} s; observed running for {int(ran)} s")
    calls = tool_calls(outputs(project, run_id))
    if running_since is None and run.get("status") not in ("completed", "succeeded"):
        print(f"check {RUNNING}: fail -- never observed running (status {run.get('status')!r}, "
              f"error {str(run.get('error'))[:200]!r})", flush=True)
        raise CannotRun(f"the agent's turn did not run ({run.get('status')!r})")
    print(f"check {RUNNING}: pass -- {run.get('status')}, observed running {int(ran)} s "
          "(a precondition, not one of the checks)", flush=True)
    names = ", ".join(c["tool"] for c in calls) or "none"
    note(f"tool calls: {names}")
    if not calls:
        print(f"check {USED_TOOL}: fail -- run {run_id} ended without calling any tool; that is "
              "the DRIVE's failure (the agent was not driven to act), not the feature's",
              flush=True)
        print("check drive: fail -- the agent made no tool call; nothing is judged", flush=True)
        raise CannotRun("the agent ended its turn without calling a tool")
    if any("no specification document at" in json.dumps(c["output"]) for c in calls):
        print(f"check {USED_TOOL}: fail -- a tool read answered 'no specification document at ...'; "
              "the agent was pointed at a document that does not exist: the DRIVE's failure",
              flush=True)
        raise CannotRun("the agent could not find the roadmap (404 on its read)")
    print(f"check {USED_TOOL}: pass -- {len(calls)} tool call(s): {names} "
          "(a precondition, not one of the checks)", flush=True)
    return run_id, calls


# --- the checks --------------------------------------------------------------------------------


def stage_approved(project: Project, roadmap: str) -> None:
    phase = phase_of(project.read(roadmap))
    invariant_result(INVARIANTS[0], [] if phase == "approved" else [f"the roadmap reads {phase!r}, not approved"],
                 "the roadmap reads approved")


POWERSHELL_WRITE = re.compile(
    r"(?:Set-Content|Out-File|Add-Content|WriteAllText|Tee-Object)[^|;&]*spec\.json"
    r"|spec\.json[^|;&]*\|\s*(?:Set-Content|Out-File|Add-Content)", re.I)
FILE_WRITERS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
SHELL_WRITE = re.compile(
    r">>?\s*['\"]?\S*spec\.json|tee\s+\S*spec\.json|sed\s+-i[^|;&]*spec\.json"
    r"|(?:write_text|open)\([^)]*spec\.json")


def file_writes(calls: list[dict]) -> list[str]:
    """Calls that wrote a spec file on disk instead of going through the Hub. The Hub renders the
    roadmap's read and page from that very file, so such a write would satisfy the text check
    on any code: it is judged here, not left to luck."""
    found = []
    for call in calls:
        target = str(call["input"].get("file_path") or call["input"].get("notebook_path") or "")
        command = str(call["input"].get("command") or "")
        if call["tool"] in FILE_WRITERS and target.replace("\\", "/").endswith("spec.json"):
            found.append(f"{call['tool']} {target}")
        elif call["tool"] in ("Bash", "PowerShell") and (
                SHELL_WRITE.search(command) or POWERSHELL_WRITE.search(command)):
            found.append(f"{call['tool']} {command[:120]}")
        elif call["tool"] in FILE_WRITERS and target.endswith((".py", ".ps1", ".sh", ".js"))                 and "spec.json" in json.dumps(call["input"]):
            found.append(f"{call['tool']} wrote a script naming spec.json: {target}")
    return found


def stage_text(project: Project, roadmap: str, calls: list[dict]) -> None:
    read = project.read(roadmap)
    slices = slices_of(project, roadmap)
    a, b, c = (slices.get(k, {}) for k in "abc")
    page = str(read.get("content") or "")
    problems = []
    direct = file_writes(calls)
    if direct:
        problems.append("the agent wrote the stored file directly, not through the Hub's tools "
                        f"({len(direct)} write(s), first: {direct[0]})")
    if MOVED_SENTENCE in str(a.get("intent")):
        problems.append(f"slice a's intent still holds the moved sentence: {a.get('intent')!r}")
    if KEEP_SENTENCE not in str(a.get("intent")):
        problems.append(f"slice a's intent lost the sentence that stays: {a.get('intent')!r}")
    if MOVED_SENTENCE not in str(b.get("intent")) or B_INTENT not in str(b.get("intent")):
        problems.append(f"slice b's intent is {b.get('intent')!r}, not its old text with the moved "
                        "sentence added")
    if str(c.get("done")).strip() != NEW_C_DONE:
        problems.append(f"slice c's done is {c.get('done')!r}, not the new wording")
    summary = str(stored(project, roadmap).get("summary") or "")
    if summary.strip() != NEW_SUMMARY:
        problems.append(f"the summary is {summary!r}, not the new wording")
    for text in (NEW_C_DONE, NEW_SUMMARY, MOVED_SENTENCE):
        if text not in page:
            problems.append(f"the roadmap's read (with its page) does not show {text!r}")
            break
    stage_result(STAGES[0], problems, "A, B, C and the summary read as asked, in the read and page")


def stage_slice_doc(project: Project) -> None:
    doc = PATHS[CHANGE_A]
    code, res = project.phase(doc, "exploring")
    if code != 200:
        invariant_result(INVARIANTS[1], [f"reopening A's document -> {code}: {json.dumps(res)[:300]}"])
        return
    code, res = project.phase(doc, "approved")
    text = json.dumps(res)
    problems = []
    if "roadmap_not_approved" in text:
        problems.append(f"approving A's document was refused roadmap_not_approved: {text[:300]}")
    elif code != 200:
        problems.append(f"approving A's document -> {code}: {text[:300]}")
    phase = phase_of(project.read(doc))
    if phase != "approved":
        problems.append(f"A's document reads {phase!r}, not approved")
    invariant_result(INVARIANTS[1], problems, "A's document reopened and approved again, no refusal")


def stage_history(project: Project, roadmap: str, run_id: str) -> None:
    rows = project.rows(
        "select e.kind, e.actor, e.run_id, e.detail from spec_document_events e join "
        f"spec_documents d on d.id = e.document_id where d.path = '{roadmap}' order by e.created_at")
    mine = [r for r in rows if r.get("run_id") == run_id and r.get("actor") == AGENT]
    stage_result(
        STAGES[1],
        [] if mine else [f"none of the roadmap's {len(rows)} history event(s) names {AGENT} and "
                         f"run {run_id}: {json.dumps([[r.get('kind'), r.get('actor'), r.get('run_id')] for r in rows])[:400]}"],
        f"{len(mine)} event(s): {json.dumps(mine[0])[:240]}" if mine else "")


# --- the drive ---------------------------------------------------------------------------------


def drive(hub: Hub, keep: list, db: Db) -> None:
    root = SCRATCH / "project"
    root.mkdir(parents=True)
    (root / "README.md").write_text("# Pelican Freight dispatch\n", encoding="utf-8", newline="\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "start")
    project = Project(hub, root, db)
    keep.append(project)
    setup(project)
    haiku_available()
    run_id, calls = run_turn(project)
    roadmap = PATHS[ROADMAP]
    stage_text(project, roadmap, calls)
    if stages[STAGES[0]] is None:
        stage_approved(project, roadmap)
        stage_slice_doc(project)
    else:
        for name in INVARIANTS:
            print(f"invariant {name}: not judged -- the text did not change", flush=True)
    stage_history(project, roadmap, run_id)


def baseline() -> None:
    """The criterion, then one line per check judged, as the `drive_baseline` evidence reads them."""
    failed = [s for s in STAGES if stages.get(s) is not None]
    judged = bool(stages)
    detail = (f"fails at {failed[0]}: {stages[failed[0]]}" if failed else
              "setup failed or drive could not act" if not judged else "all assertions passed")
    print(f"check {CRITERION}: reached={'yes' if judged else 'no'} "
          f"failed_at_assertion={'yes' if failed else 'no'} -- {detail}", flush=True)
    for s in STAGES:
        if s in stages:
            got = stages[s]
            print(f"check {s}: reached=yes failed_at_assertion={'yes' if got else 'no'} -- "
                  + (got or "passed"), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--hub", default="http://127.0.0.1:8010",
                        help="the Hub to drive; on a local URL nothing answers, one is started "
                        "from this checkout on that port with a scratch database")
    parser.add_argument("--db", type=pathlib.Path,
                        help="the driven Hub's database, for the run credentials setup writes with "
                        "when the Hub was not started by the drive")
    parser.add_argument("--keep", action="store_true", help="leave the scratch and its project")
    args = parser.parse_args()
    url = args.hub.rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.port == 8000:
        raise SystemExit(":8000 is the operator's real instance. Never drive it.")
    SCRATCH.mkdir(parents=True)
    print(f"scratch {SCRATCH}", flush=True)
    proc = None
    projects: list[Project] = []
    db = Db(args.db)
    cannot = None
    try:
        try:
            if Hub(url, "probe").request("GET", "/projects", timeout=5)[0] != 0:
                hub = Hub(url, hub_key(url))
                print(f"driving the Hub already answering at {url}", flush=True)
            elif parsed.hostname in ("127.0.0.1", "localhost") and parsed.port:
                key = "aw_live_" + secrets.token_hex(16)
                proc = start_hub(parsed.port, SCRATCH, key)
                hub, db = Hub(url, key), Db(SCRATCH / "hub.db")
                print(f"started a Hub from {REPO / 'hub'} on {url} (database {db.path})",
                      flush=True)
            else:
                raise CannotRun(f"nothing answers at {url}")
            drive(hub, projects, db)
        except CannotRun as exc:
            cannot = str(exc)
            print(f"check setup: fail -- cannot run: {exc}", flush=True)
            failures.append("setup")
        except Exception as exc:  # a broken drive is a failure, never a pass
            print(f"check setup: fail -- {exc!r}"[:700], flush=True)
            failures.append("setup")
    finally:
        db.end_minted()
        for project in projects:
            if args.keep:
                note(f"kept project {project.id}")
                continue
            try:
                project.remove()
            except Exception as exc:  # noqa: BLE001 -- clean up regardless
                note(f"could not remove {project.id}: {exc!r}")
        if proc is not None:
            stop_hub(proc)
        if args.keep:
            note(f"kept {SCRATCH}")
        else:
            time.sleep(2)
            rmtree(SCRATCH)
    print("FAILED: " + ", ".join(failures) if failures else "ALL PASS", flush=True)
    baseline()
    if cannot:
        return 2
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
