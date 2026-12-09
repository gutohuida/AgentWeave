"""Acceptance drive for `builders-and-reviewers-get-the-facts-their-requirements-cite`
(spdoc-6320c4ec8fe7), task BRGFT-1, 2026-12-09. Written before the build, failing on today's code.

Criterion drive-fact-reaches-build-and-review (FR-1, with FR-2, FR-6 and FR-7 on the way). Its
stages, each sampled every 5 s (the contract's, "Drive contract" in the design):

  1. seed             A throwaway project with one Haiku runner, a vault source holding one fact
                      (written deterministically: the source through the API, the fact record as the
                      vault stores it), and an approved change document whose one requirement cites
                      that fact. Built by hand: its one task is assigned to Builder.
  2. build-briefing   Builder is held busy by a seeded running run, so no real turn starts. The task's
                      build briefing is read from Builder's queue entry (at least 10 s).
  3. hand-in          The drive is Builder: it commits a change to the task's branch, records evidence
                      and completes the task (at least 10 s).
  4. review-briefing  Naming Reviewer the task's checker queues its review; the real Haiku reviewer's
                      run is briefed. Its briefing is read from Reviewer's queue entry (at least 30 s).

Checks, one `check <key>: reached=.. failed_at_assertion=.. -- <detail>` line each:

  build-section    The build briefing has the "## Facts your requirements cite" section with the
                   fact's id, its claim and its source pointer (source id and lines) under the
                   requirement's identifier.
  review-section   The reviewer's briefing carries the same fact.
  push-rows        The push log (`context_pushes`) holds a build row and a review row for the fact.

Printed only, never a check line: `info reviewer-read: ...`, whether the reviewer called vault_read
on the fact (it depends on the model, so nothing asserts it).

The Hub. :8020 by default, never :8000 (the operator's) or :8010 (the trial Hub). When the port does
not answer, a fresh Hub is started from this checkout's hub/ on its own database under
~/.agentweave/hub/profiles/drive<PORT>/<stamp>/ and stopped at the end. When it answers, it is reused
only with --reuse and its key and database named (AW_DRIVE_KEY, AW_DRIVE_DB); otherwise it is
refused, because it may run another checkout's code (F1121).

The project is a throwaway git repository under ~/.agentweave/hub/cited-facts-drive/<stamp>/ with one
Haiku runner and two profiles: Builder, held busy by a seeded running run for the whole drive (no real
turn of its is under test, lesson src-1aaff42ac825), and Reviewer, the real Haiku reviewer. The only
real model call is the review run; 2-10 minutes.

At the end it prints one `stage <name>: reached=<yes|no> after=<s>` line per stage and one
`check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>` line per check (the
drive_baseline evidence shape, lesson src-110beebe3ed4), and exits 1 on any failure.

    py -3.11 scripts/drive/builds_get_cited_facts.py               # :8020
    py -3.11 scripts/drive/builds_get_cited_facts.py --port 8021
    py -3.11 scripts/drive/builds_get_cited_facts.py --keep-hub
"""

import argparse
import datetime
import hashlib
import json
import os
import pathlib
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
STAMP = time.strftime("%Y%m%d-%H%M%S")
REFUSED_PORTS = (8000, 8010)
HAIKU = "claude-haiku-5-5"
BUILDER, REVIEWER = "Builder", "Reviewer"
DOC = "spec/changes/cap-the-queue/spec.json"
FILE = "svc/limits.py"
HEADING = "## Facts your requirements cite"
CLAIM = "The queue holds at most 50 jobs; the 51st is refused with a 429."
QUOTE = "The queue holds at most 50 jobs"
SOURCE_TEXT = (
    "Notes from the capacity meeting, 2026-12-01.\n"
    f"{QUOTE}; the 51st is refused with a 429, agreed with the platform team.\n"
    "Retries are the caller's business.\n"
)
REQ_KEY, CRITERION = "queue-cap", "cap-is-fifty"
# The stages and their wait budgets in seconds: the contract's floors (10, 10, 10, 30), widened to
# what the Hub's sweep and a Haiku review take on this machine.
STAGES = {"seed": 60, "build-briefing": 90, "hand-in": 60, "review-briefing": 180}
READ_WAIT = 10 * 60  # how long the reviewer's run may take before reviewer-read is called "unknown"
EVERY = 5
TERMINAL = ("completed", "failed", "cancelled", "canceled", "error", "timed_out", "stopped")
CHECK_KEYS = ("build-section", "review-section", "push-rows")

HUB = ""
KEY = ""
DB = pathlib.Path()
ARTEFACTS = pathlib.Path()
results = []
stages = {}  # name -> {"reached": bool, "after": float}
checks = {}  # key -> {"reached": bool, "failed_at_assertion": bool, "detail": str}


class StopError(Exception):
    """A failed step the rest of the drive depends on."""


def check(name, ok, detail="", fatal=False):
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f" -- {detail}" if detail else ""), flush=True)
    if not ok and fatal:
        raise StopError(name)
    return bool(ok)


def verdict(key, ok, detail):
    """A criterion check's own assertion: reached once it is evaluated, failed when *ok* is false."""
    checks[key] = {"reached": True, "failed_at_assertion": not ok, "detail": detail}
    return check(f"{key}: {detail}", ok)


def api(method, path, body=None, timeout=120, key=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        HUB + "/api/v1" + path, data,
        {"Authorization": "Bearer " + (key or KEY), "Content-Type": "application/json"}, method=method,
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


def q(path):
    return urllib.parse.quote(path, safe="")


def short(value, n=300):
    return (value if isinstance(value, str) else json.dumps(value, default=str))[:n]


def ro(sql, args=()):
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        cursor = con.execute(sql, args)
        columns = [c[0] for c in cursor.description or []]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
    finally:
        con.close()


def save_artefact(name, value):
    text = value if isinstance(value, str) else json.dumps(value, indent=2, default=str)
    (ARTEFACTS / name).write_text(text, encoding="utf-8")


def git(root, *args):
    return subprocess.run(["git", "-c", "user.email=d@example.invalid", "-c", "user.name=d", *args],
                          cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def port_answers(port):
    with socket.socket() as sock:
        sock.settimeout(2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def stage(name, fn):
    """Waits for stage *name*: *fn* sampled every EVERY seconds within its budget. Recorded."""
    start = time.time()
    end = start + STAGES[name]
    ok = False
    while time.time() < end:
        try:
            ok = bool(fn())
        except Exception as exc:  # noqa: BLE001 -- a row not yet written reads as not yet
            print(f"  {name}: sample raised {type(exc).__name__}: {exc}", flush=True)
            ok = False
        if ok:
            break
        time.sleep(EVERY)
    stages[name] = {"reached": ok, "after": round(time.time() - start)}
    print(f"  stage {name}: {'reached' if ok else 'NOT reached'} after {stages[name]['after']} s", flush=True)
    return ok


# -- the Hub --------------------------------------------------------------------------------------

def start_hub(port, reuse):
    global HUB, KEY, DB, ARTEFACTS
    if port in REFUSED_PORTS:
        sys.exit(f"REFUSED: {port} is the operator's Hub or the trial Hub; this drive runs on :8020.")
    HUB = f"http://127.0.0.1:{port}"
    ARTEFACTS = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / f"drive{port}" / STAMP
    ARTEFACTS.mkdir(parents=True)
    if port_answers(port):
        if not (reuse and os.environ.get("AW_DRIVE_KEY") and os.environ.get("AW_DRIVE_DB")):
            sys.exit(f"REFUSED: :{port} already answers, and it may be running another checkout's code "
                     "(F1121). Stop it, or pass --reuse with AW_DRIVE_KEY and AW_DRIVE_DB naming its key "
                     "and database.")
        KEY, DB = os.environ["AW_DRIVE_KEY"], pathlib.Path(os.environ["AW_DRIVE_DB"])
        check("hub: the Hub on the port answers with the given key", api("GET", "/projects")[0] == 200,
              f"database {DB}", fatal=True)
        print(f"reusing the Hub on :{port}, database {DB}", flush=True)
        return None
    KEY = "aw_live_" + secrets.token_hex(16)
    DB = ARTEFACTS / "agentweave.db"
    # The drive may run inside an agent turn on another Hub: that Hub's URL, credential and
    # tool-server bin must not reach this Hub's agents.
    env = {k: v for k, v in os.environ.items() if k != "HUB_URL" and not k.startswith("AW_")}
    env["PATH"] = os.pathsep.join(
        p for p in env.get("PATH", "").split(os.pathsep) if "tool-server" not in p.replace("\\", "/")
    )
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB.as_posix()}"
    env["AW_BOOTSTRAP_API_KEY"] = KEY
    log_path = ARTEFACTS / "hub.log"
    log = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
    proc = subprocess.Popen(
        ["py", "-3.11", "-m", "uvicorn", "hub.main:app", "--port", str(port), "--host", "127.0.0.1"],
        cwd=str(REPO / "hub"), env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    end = time.time() + 120
    while time.time() < end and api("GET", "/projects", timeout=5)[0] != 200:
        time.sleep(2)
    if api("GET", "/projects", timeout=5)[0] != 200:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        sys.exit(f"setup error: the Hub did not come up on :{port}; see {log_path}")
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO,
                          capture_output=True, text=True).stdout.strip()
    print(f"started a Hub on :{port} from {REPO / 'hub'} at {head}, database {DB}", flush=True)
    return proc


def stop_hub(proc, port):
    if proc is None:
        return
    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, text=True)
    end = time.time() + 20
    while time.time() < end and port_answers(port):
        time.sleep(1)
    print("stopped the drive's Hub" if not port_answers(port) else
          f"WARNING: :{port} still answers after taskkill of {proc.pid}; stop it by hand", flush=True)


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def hold(pid, agent):
    """A running run of *agent*, as the Hub tests seed one: the profile reads as busy, so nothing is
    delivered to it, and the run's credential lets the drive act as it."""
    token = "aw_run_" + secrets.token_urlsafe(24)
    run_id = "run-bgcf-" + secrets.token_hex(4)
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    try:
        con.execute(
            "insert into runs (id, project_id, agent, status, started_at, initiator, turn_depth, "
            "capability_token_hash) values (?, ?, ?, 'running', ?, 'operator', 0, ?)",
            (run_id, pid, agent, _now(), hashlib.sha256(token.encode("utf-8")).hexdigest()),
        )
        con.commit()
    finally:
        con.close()
    return run_id, token


def release(run_ids):
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    try:
        for run_id in run_ids:
            con.execute("update runs set status='completed', ended_at=? where id=?", (_now(), run_id))
        con.commit()
    finally:
        con.close()


# -- the seeded state -----------------------------------------------------------------------------

def seed_fact(root, source_id):
    """One tracked fact citing line 2 of the source, written as `vault.add_fact` writes it."""
    fact_id = f"fct-{secrets.token_hex(6)}"
    meta = {
        "id": fact_id, "kind": "fact", "claim": CLAIM,
        "citations": [{"source": source_id, "quote": QUOTE, "line_start": 2, "line_end": 2}],
        "sources": [source_id], "visibility": "tracked",
        "created_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "holder": None, "made_by": {"job": "vault-distillation", "model": HAIKU},
    }
    folder = root / "knowledge" / "facts"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{fact_id}.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return fact_id


def payload(fact_id):
    return {
        "schema_version": 1, "kind": "change-spec", "title": "Cap the queue",
        "summary": "The job queue is capped at the agreed size.",
        "problem": "The queue is unbounded.",
        "scope": {"in_scope": [FILE], "non_goals": ["Retries"]},
        "requirements": [{"key": REQ_KEY, "modal": "MUST",
                          "statement": f"The queue MUST refuse a job past its cap, in {FILE}.",
                          "rationale": "Agreed in the capacity meeting.", "party": None,
                          "facts": [fact_id]}],
        "acceptance_criteria": [{
            "key": CRITERION, "requirement": REQ_KEY, "given": "a full queue",
            "when": "one more job is submitted", "then": "it is refused",
            "how_to_check": f"read {FILE}", "checked_by": "agent"}],
        "tasks": [{"key": "t1", "title": "Cap the queue",
                   "description": f"Set the queue cap in {FILE}. The requirement {REQ_KEY} says what must hold.",
                   "requirements": [REQ_KEY], "files": [FILE], "depends_on": [], "from": None,
                   "builder": BUILDER, "reviewer": REVIEWER}],
        "delivery": {"mode": "none"},
    }


def entries(task, agent):
    """The task's queue entries for *agent*, oldest first, as rows with their content."""
    return ro("select id, content, arrived_at, delivered_in_run_id from inbound_queue_entries "
              "where task_id = ? and agent = ? order by sequence", (task, agent))


def section(text):
    """The facts section of *text*: from its heading to the next heading of the same level."""
    start = text.find(HEADING)
    if start < 0:
        return ""
    rest = text[start + len(HEADING):]
    end = rest.find("\n## ")
    return text[start:start + len(HEADING) + (end if end >= 0 else len(rest))]


def judge(text, state):
    """(ok, detail): the section is there, with the fact's id, claim and source pointer under the
    requirement's identifier."""
    body = section(text)
    if not body:
        return False, f"no '{HEADING}' section in the briefing ({len(text)} characters)"
    fact, source = state["fact"], state["source"]
    identifier = state["identifier"]
    at_fact = body.find(fact)
    lacks = [name for name, ok in (
        ("the fact's id", fact in body), ("its claim", CLAIM in body),
        ("its source id", source in body),
        ("its lines", any(t in body[body.find(source):] for t in ("lines 2", "2-2", "line 2"))
         if source in body else False),
        (f"the requirement {identifier} before the fact", 0 <= body.find(identifier) <= at_fact),
    ) if not ok]
    return (not lacks), (f"section of {len(body)} characters names the fact, its claim, source and "
                         f"{identifier}" if not lacks else f"the section lacks {', '.join(lacks)}: "
                         f"{short(body, 500)!r}")


# -- the drive ------------------------------------------------------------------------------------

def step_seed(state):
    root = pathlib.Path.home() / ".agentweave" / "hub" / "cited-facts-drive" / STAMP / "proj"
    (root / "svc").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / ".gitignore").write_text(".agentweave/\n", encoding="utf-8")
    (root / "README.md").write_text("A job queue.\n", encoding="utf-8")
    (root / FILE).write_text("CAP = None\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "seed")
    code, project = api("POST", "/projects/open", {"path": str(root), "name": f"bgcf-{STAMP}"})
    check("seed: the throwaway project opens", code in (200, 201), f"{code} {project}", fatal=True)
    pid = project["id"]
    base = f"/projects/{pid}"
    api("PATCH", base, {"main_branch": "main"})
    code, runner = api("POST", f"{base}/runners", {"name": "Haiku", "cli": "claude", "model": HAIKU})
    check("seed: a Haiku runner", code in (200, 201), f"{code} {runner}", fatal=True)
    for agent in (BUILDER, REVIEWER):
        code, out = api("POST", f"{base}/agents", {"name": agent, "runner_id": runner["id"]})
        check(f"seed: profile {agent} on the Haiku runner", code in (200, 201), f"{code} {out}", fatal=True)
    # Builder's work is the drive's commit: it must not start a real turn.
    state["held"] = hold(pid, BUILDER)
    code, source = api("POST", f"{base}/vault/sources", {
        "name": "Capacity meeting", "type": "transcript", "content": SOURCE_TEXT, "dated": "2026-12-01"})
    check("seed: a vault source is added", code == 201 and isinstance(source, dict), f"{code} {short(source)}",
          fatal=True)
    fact = seed_fact(root, source["id"])
    state.update(pid=pid, base=base, root=root, source=source["id"], fact=fact)
    print(f"project {pid} at {root}; source {source['id']}, fact {fact}", flush=True)

    code, out = api("POST", f"{base}/project/documents",
                    {"title": "Cap the queue", "kind": "change-spec", "path": DOC})
    check(f"seed: {DOC} created", code == 201, f"{code} {short(out)}", fatal=True)
    code, out = api("PUT", f"{base}/project/documents/{DOC}/content", {"document": payload(fact)})
    check("seed: the document is saved, its requirement citing the fact", code == 200,
          f"{code} {short(out, 600)}", fatal=True)
    _, token = state["held"]
    code, out = api("POST", "/agent-actions/spec/documents/confirm-criteria",
                    {"path": DOC, "confirmations": [{"criterion": CRITERION, "kind": "new"}]}, key=token)
    check("seed: the criterion is confirmed", code == 200, f"{code} {short(out)}", fatal=True)
    _, read = api("GET", f"{base}/project/spec?path={q(DOC)}")
    code, out = api("POST", f"{base}/project/documents/phase?path={q(DOC)}&to=approved",
                    {"reason": "the drive", "approve_anyway": True,
                     "content_version": (read or {}).get("content_version")})
    check("seed: the document is approved", code == 200, f"{code} {short(out, 600)}", fatal=True)
    reqs = (api("GET", f"{base}/project/spec?path={q(DOC)}")[1] or {}).get("requirements", [])
    state["identifier"] = next((r.get("identifier") for r in reqs if r.get("key") == REQ_KEY), "FR-1")
    code, out = api("POST", f"{base}/project/documents/build?path={q(DOC)}",
                    {"driver": "hand", "level": "reviewed", "builder": BUILDER, "checker": REVIEWER,
                     "landing": "main"})
    check("seed: the document is built by hand, its task assigned to Builder", code == 200,
          f"{code} {short(out, 600)}", fatal=True)
    rows = ro("select t.id, t.status, t.assignee from tasks t join spec_documents s "
              "on t.spec_document_id = s.id where s.project_id = ? and s.path = ?", (pid, DOC))
    check("seed: one task exists", len(rows) == 1, str(rows), fatal=True)
    state["task"] = rows[0]["id"]
    stages["seed"] = {"reached": True, "after": 0}
    print(f"  stage seed: reached; task {state['task']} is {rows[0]['status']} for {rows[0]['assignee']}, "
          f"requirement {state['identifier']}", flush=True)


def step_build_briefing(state):
    base, task = state["base"], state["task"]
    asked = []

    def have_entry():
        if entries(task, BUILDER):
            return True
        # The start rule sweeps; when it has not yet, the operator giving the task to Builder is the
        # hand-assigned start (F1114) and queues the same briefing.
        if not asked and time.time() - started > 20:
            code, out = api("POST", f"{base}/tasks/{task}/reassign", {"agent": BUILDER})
            asked.append(code)
            print(f"  reassign to {BUILDER}: {code} {short(out, 200)}", flush=True)
        return False

    started = time.time()
    reached = stage("build-briefing", have_entry)
    rows = entries(task, BUILDER)
    text = rows[-1]["content"] if rows else ""
    save_artefact("build_briefing.md", text)
    check("build-briefing: Builder's queue entry holds the build briefing", reached and bool(text),
          f"{len(rows)} entries, {len(text)} characters")
    ok, detail = judge(text, state)
    verdict("build-section", reached and ok, detail if reached else f"no build briefing queued: {detail}")


def step_hand_in(state):
    base, task, root = state["base"], state["task"], state["root"]
    _, key = state["held"]
    worktree = root / ".agentweave" / "tasks" / task
    if not worktree.exists():
        git(root, "worktree", "add", "-q", "-b", f"agentweave/task/{task}", str(worktree), "main")
    (worktree / FILE).write_text("CAP = 50\n", encoding="utf-8")
    git(worktree, "add", FILE)
    git(worktree, "commit", "-q", "-m", "Cap the queue at 50")
    # A review is given the commit its evidence names: Builder records it from the task's checkout.
    code, out = api("POST", "/agent-actions/spec/evidence", {
        "identifier": state["identifier"], "document": DOC, "task_id": task, "kind": "test_result",
        "summary": "CAP in svc/limits.py is 50.", "locator": FILE, "covers": "full",
        "command": "cat svc/limits.py", "output": "CAP = 50"}, key=key)
    check("hand-in: Builder's evidence names the task's commit",
          code in (200, 201) and bool((out or {}).get("footprint") if isinstance(out, dict) else None),
          f"{code} {short(out, 400)}", fatal=True)

    def completed():
        _, now = api("GET", f"{base}/tasks/{task}")
        if (now or {}).get("status") in ("pending", "assigned"):
            api("PATCH", f"/agent-actions/tasks/{task}", {"status": "in_progress"}, key=key)
        code, _ = api("PATCH", f"/agent-actions/tasks/{task}", {"status": "completed"}, key=key)
        return code == 200

    stage("hand-in", completed)
    _, now = api("GET", f"{base}/tasks/{task}")
    check("hand-in: the task is completed as Builder", (now or {}).get("status") in ("completed", "under_review"),
          f"status {(now or {}).get('status')}", fatal=True)


def step_review_briefing(state):
    base, pid, task = state["base"], state["pid"], state["task"]
    code, out = api("POST", f"{base}/tasks/{task}/checker", {"agent": REVIEWER})
    next_turn = (out or {}).get("next_turn") if isinstance(out, dict) else None
    check(f"review-briefing: {REVIEWER} is named the checker and its review turn is queued",
          code == 200 and "queued" in str(next_turn) and "not queued" not in str(next_turn),
          f"{code} next_turn {next_turn!r} {'' if code == 200 else short(out, 400)}", fatal=True)

    def briefing_file():
        """The context file the Hub writes into the reviewer's checkout for its run: the briefing
        its run was given (the queue entry of a handed-out review names only the task)."""
        for run in ro("select workspace_dir from runs where project_id = ? and agent = ? "
                      "and workspace_dir is not null order by started_at desc", (pid, REVIEWER)):
            path = pathlib.Path(run["workspace_dir"]) / ".agentweave" / "context" / f"{REVIEWER}.md"
            if path.is_file():
                return path
        return None

    reached = stage("review-briefing", lambda: briefing_file() is not None)
    path = briefing_file()
    text = path.read_text(encoding="utf-8", errors="replace") if path else ""
    save_artefact("review_briefing.md", text)
    ok, detail = judge(text, state)
    verdict("review-section", reached and ok,
            detail if text else f"{REVIEWER}'s run was never briefed (no context file in its checkout)")


def step_push_rows(state):
    task, fact = state["task"], state["fact"]
    rows = ro("select * from context_pushes where task_id = ?", (task,))
    save_artefact("context_pushes.json", rows)
    mine = [r for r in rows if fact in json.dumps(r, default=str)]
    roles = sorted({r.get("role") for r in mine})
    verdict("push-rows", "build" in roles and "review" in roles,
            f"{len(rows)} push rows for the task, {len(mine)} for {fact}, roles {roles}")


def step_reviewer_read(state):
    """Printed only: whether the run the fact was pushed to read it. Waits for the review to end."""
    pid, task, fact = state["pid"], state["task"], state["fact"]
    end = time.time() + READ_WAIT
    runs = []
    while time.time() < end:
        runs = ro("select id, status from runs where project_id = ? and agent = ?", (pid, REVIEWER))
        if runs and all(r["status"] in TERMINAL for r in runs):
            break
        time.sleep(EVERY)
    ids = [r["id"] for r in runs]
    reads = []
    try:
        pushes = [r["id"] for r in ro("select id from context_pushes where task_id = ?", (task,))
                  if fact in json.dumps(r, default=str)]
        marks = ",".join("?" * len(pushes)) or "''"
        reads = ro(f"select * from context_push_uses where kind = 'read' and push_id in ({marks})",
                   tuple(pushes))
    except sqlite3.Error as exc:
        print(f"  reviewer-read: the use log cannot be read here ({exc})", flush=True)
    read = [r for r in reads if r.get("run_id") in ids]
    state["reviewer_read"] = (
        f"the reviewer's run {read[0]['run_id']} read {fact}" if read else
        f"no read of {fact} is recorded for the reviewer's runs {ids} "
        f"(statuses {[r['status'] for r in runs]})")
    print(f"INFO reviewer-read: {state['reviewer_read']}", flush=True)


STEPS = (("seed", step_seed), ("build-briefing", step_build_briefing), ("hand-in", step_hand_in),
         ("review-briefing", step_review_briefing), ("push-rows", step_push_rows),
         ("reviewer-read", step_reviewer_read))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8020)
    parser.add_argument("--reuse", action="store_true",
                        help="reuse a Hub already on the port (AW_DRIVE_KEY, AW_DRIVE_DB name it)")
    parser.add_argument("--keep-hub", action="store_true", help="leave the drive's Hub running")
    args = parser.parse_args()
    proc = start_hub(args.port, args.reuse)
    state = {}
    try:
        for name, fn in STEPS:
            print(f"\n== {name} ==", flush=True)
            try:
                fn(state)
            except StopError as stop:
                # A step that cannot run on what came before is not reached; the checks after it
                # that do not depend on it still run, so the baseline shows each one's state.
                print(f"  stopped in {name}: {stop}", flush=True)
                if name in ("seed", "hand-in"):
                    break
    finally:
        if state.get("held"):
            release([state["held"][0]])
        if args.keep_hub and proc is not None:
            print(f"left the drive's Hub running on :{args.port} (pid {proc.pid}, key {KEY}, "
                  f"database {DB}); project {state.get('pid')}", flush=True)
        else:
            stop_hub(proc, args.port)
    bad = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(bad)} passed, {len(bad)} failed  (artefacts: {ARTEFACTS})")
    for name in bad:
        print("  FAILED:", name)
    print()
    for name in STAGES:
        row = stages.get(name, {"reached": False, "after": 0})
        print(f"stage {name}: reached={'yes' if row['reached'] else 'no'} after={row['after']}")
    for key in CHECK_KEYS:
        row = checks.get(key, {"reached": False, "failed_at_assertion": False,
                               "detail": "not reached: an earlier step stopped the drive"})
        print(f"check {key}: reached={'yes' if row['reached'] else 'no'} "
              f"failed_at_assertion={'yes' if row['failed_at_assertion'] else 'no'} -- {row['detail']}")
    # Not a check: whether the reviewer reads the fact depends on the model, so it asserts nothing
    # and its line is not a `check` line the drive baseline would read.
    print(f"info reviewer-read: {state.get('reviewer_read', 'not reached')} (printed only, never fails)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()

# Observed on 267b2fa (before the build), 2026-12-09, :8020: 15 passed, 3 failed, exit 1. Every stage
# is reached; build-section, review-section and push-rows are reached=yes failed_at_assertion=yes
# (Builder's briefing has no facts section, the reviewer's context file has none, no push row names
# the fact); `info reviewer-read` says no read is recorded. About 2.5 minutes.
# The drive's own file is the only change on this task; CI's hub-test shard 4 once failed on an unrelated
# `database is locked` in test_landing_holds_accepted, which passes on its own.
# CI hub-test shard 4 failed twice on `database is locked` in tests/test_a_checks_send_back_returns_accepted_evidence.py
# (test_landing_holds_accepted, then test_fix_is_checked_after_landing); neither touches this script.
# CI at e828499: every job passed except test (macos-latest, 3.11), which never started ("The job was not
# acquired by Runner of type hosted"); hub-test passed this time.
# CI at 018ffbe: hub-test shard 4 failed test_fix_is_checked_after_landing on `database is locked` (third
# time in this file on this PR); it passes locally on the build branch (3 of 3), so it is load-dependent.
