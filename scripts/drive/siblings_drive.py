"""Acceptance drive for `parallel-tasks-see-what-their-siblings-changed` (spdoc-3757efe13a4b).

Criterion `acceptance-drive` of FR-5 (task `write-acceptance-drive`), written before the build,
following the design's "How the drive controls timing".

It starts its own Hub from this checkout's `hub/` on an OS-chosen free port (never :8000 or
:8010), with a fresh database under `testbed/siblings/<stamp>/` and a bootstrap key of its own,
and a throwaway git project outside this repository holding `util.py` with `fmt` and `parse`.
Three builders on Claude Haiku (Ada, Bo, Cy), and a checker Rev archived once the tasks name it, so
no review is staffed: the drive is the operator and lands the work itself. One review-phase
check (`import util`) is configured, because a check run is what sends a conflicting hand-in
back as merge-needed on the code before the build.

Setup (a failure here is not a baseline; it prints `setup: failed -- ...` and every check
`reached=no`):

  1. A, B and C are created `pending`, and the drive triggers each builder's first turn itself
     through the agent-trigger route, bound to its task: A renames `fmt` and completes; B rewrites
     the same lines of `fmt` and ends its turn without completing; C edits only `parse` and ends
     its turn without completing.
  2. When all three turns have ended, the drive lands A (`POST /tasks/A/land`) and waits for A's
     tip to be on `main`, while B and C have no live run.
  3. `setup: ok` once A has landed and B and C are `in_progress` with no live run (and a short
     settle for the Hub's landing hook).

Then B's and C's next turns: the drive rewrites each task's description to "hand in now" and moves
it back to `assigned`. That is the Hub's "task started by hand" path (`assigned_task_start`),
which composes the task's briefing -- the briefing the `## Sibling work` section is specified to
be in (design D8). The agent-trigger route carries only the caller's message, so a second turn
started there could never show a briefing line. The drive still decides when each turn starts.

Checks, each one `check <key>: reached=.. failed_at_assertion=..` line:

  c-merge-commit-names-a      C's branch holds a Hub merge commit whose message names A
  c-completion-clean-overlap  C's completion is accepted, its answer naming util.py as an
                              overlap that merges cleanly (`sibling_overlaps`)
  b-briefing-names-a          B's next briefing names A, util.py and fmt, util.py as conflicted
  b-completion-refused        B's first completion in that turn is refused, naming util.py
  no-merge-needed-send-back   no move of B or C to revision_needed as merge-needed
  task-collisions-queryable   `select ... from task_collisions` through the dashboard query
                              route returns rows

Sampling is every 10 s. Stage limits are generous upper bounds over the criterion's minimums
(hub-starting 20 s, first-turns 60 s, a-landing 20 s, b-and-c-next-turns 60 s).

Only a machine with no Claude CLI (no runner able to run Haiku) ends the drive early, with exit 3
and a `cannot satisfy:` line: that is the one thing to report with report_cannot_satisfy. A busy
port is avoided by asking the OS for one; a Hub that does not start prints its log tail.

    py -3.11 scripts/drive/siblings_drive.py      # about 10-25 min of Haiku turns

Exit 0 only if setup completes and every check passes.
"""

import datetime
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
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
STAMP = time.strftime("%Y%m%d-%H%M%S")
TESTBED = REPO / "testbed" / "siblings" / STAMP
DB = TESTBED / "agentweave.db"
# Outside the checkout: the Hub refuses to register a project nested in a task checkout.
PROJECT_ROOT = pathlib.Path(tempfile.gettempdir()) / "siblings-drive" / STAMP / "proj"
KEY = "aw_live_" + secrets.token_hex(16)
FORBIDDEN_PORTS = {8000, 8010}
HAIKU = "claude-haiku-5-5"
SAMPLE = 10
HUB_WAIT = 180
FIRST_TURNS_WAIT = 20 * 60
LANDING_WAIT = 6 * 60
HOOK_SETTLE = 30
NEXT_TURNS_WAIT = 20 * 60
CHECKS_SETTLE = 4 * 60
CHECK_KEYS = (
    "c-merge-commit-names-a",
    "c-completion-clean-overlap",
    "b-briefing-names-a",
    "b-completion-refused",
    "no-merge-needed-send-back",
    "task-collisions-queryable",
)
LIVE = ("running", "queued", "starting")
FINISHED = ("completed", "under_review", "approved")
HUB = ""
PORT = 0

UTIL = '''"""Small helpers."""


def fmt(value):
    """Render a value for display."""
    text = str(value)
    return text.strip()


SEPARATOR = ","
PADDING = " "
UNUSED = None


def parse(text):
    """Read an integer."""
    return int(text)
'''

# The rename also touches fmt's last line, two lines below the `def`: a change on the `def` line
# alone has an empty hunk header, so git (design D7) would report no function name for it, while
# this second hunk's header is `def fmt(value):`.
UTIL_A = UTIL.replace("def fmt(value):", "def format_value(value):").replace(
    "    return text.strip()\n", "    return text.strip()  # display form\n"
)
UTIL_B = UTIL.replace(
    'def fmt(value):\n    """Render a value for display."""\n    text = str(value)\n'
    "    return text.strip()\n",
    'def fmt(value, width=0):\n    """Render a value for display, padded to width."""\n'
    "    text = str(value).strip()\n    return text.rjust(width)\n",
)
UTIL_C = UTIL.replace(
    'def parse(text):\n    """Read an integer."""\n    return int(text)\n',
    'def parse(text):\n    """Read an integer, ignoring surrounding spaces."""\n'
    "    return int(text.strip())\n",
)
assert UTIL_A != UTIL and UTIL_B != UTIL and UTIL_C != UTIL

CHECK = {
    "name": "imports",
    "command": 'py -3.11 -c "import util"',
    "timeout_seconds": 120,
    "phase": "review",
}


class Stop(Exception):  # noqa: N818 -- the drive's own stop signal, as in its siblings
    """Setup could not complete."""


def log(text):
    print(text, flush=True)


# ---------------------------------------------------------------------------------------------
# Plumbing
# ---------------------------------------------------------------------------------------------


def api(method, path, body=None, timeout=120):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        HUB + "/api/v1" + path,
        data,
        {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"},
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


def git(root, *args):
    out = subprocess.run(
        ["git", "-c", "user.email=d@example.invalid", "-c", "user.name=drive", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return out.returncode, out.stdout.strip()


def wait_for(what, fn, secs):
    """Sample *fn* every SAMPLE seconds until it is truthy or *secs* pass; its last value."""
    end = time.time() + secs
    started = time.time()
    value = None
    while True:
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001 -- a row not yet written
            value = None
            log(f"  [{what}] sample error: {exc}")
        if value:
            log(f"  [{what}] done after {int(time.time() - started)}s")
            return value
        if time.time() >= end:
            log(f"  [{what}] gave up after {int(time.time() - started)}s")
            return value
        time.sleep(SAMPLE)


def free_port():
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in FORBIDDEN_PORTS:
            return port


def start_hub():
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
    for attempt in range(3):
        PORT = free_port()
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
    raise Stop("the throwaway Hub did not start in three attempts")


def stop_hub(proc):
    if proc is not None:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)


def now_sql():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


# ---------------------------------------------------------------------------------------------
# What the Hub recorded
# ---------------------------------------------------------------------------------------------


def status(task_id):
    return ro("select status from tasks where id=?", (task_id,))[0][0]


def live_runs(task_id):
    return ro(
        f"select id from runs where task_id=? and status in ({','.join('?' * len(LIVE))})",
        (task_id, *LIVE),
    )


def runs_since(task_id, since):
    return ro(
        "select id, status from runs where task_id=? and started_at >= ? " "order by started_at",
        (task_id, since),
    )


def tool_calls(run_id):
    """[(tool, input, output, is_error)] of *run_id*, pairing each call with its result."""
    rows = ro(
        "select kind, payload from agent_outputs where run_id=? and kind in "
        "('tool_use', 'tool_result') order by sequence, timestamp",
        (run_id,),
    )
    calls, order = {}, []
    for kind, payload in rows:
        try:
            body = json.loads(payload) if isinstance(payload, str) else (payload or {})
        except ValueError:
            continue
        call = body.get("call_id") or f"anon-{len(order)}"
        if kind == "tool_use":
            calls[call] = [body.get("tool") or "", body.get("input") or "", None, False]
            order.append(call)
        elif call in calls:
            calls[call][2] = body.get("output") or ""
            calls[call][3] = bool(body.get("is_error"))
    return [tuple(calls[c]) for c in order]


def first_completion(run_ids):
    """The first update_task call moving to completed in *run_ids*: (input, output, is_error)."""
    for run_id in run_ids:
        for tool, given, answer, is_error in tool_calls(run_id):
            if tool.endswith("update_task") and "completed" in given:
                return given, answer or "", is_error
    return None


def briefing(task_id, since):
    rows = ro(
        "select content from inbound_queue_entries where task_id=? and arrived_at >= ? "
        "order by sequence desc limit 1",
        (task_id, since),
    )
    return rows[0][0] if rows else None


def merge_needed(task_ids):
    marks = ",".join("?" * len(task_ids))
    return ro(
        f"select task_id, reason_class, created_at from task_transitions where task_id in "
        f"({marks}) and to_status='revision_needed' and reason_class='merge-needed'",
        tuple(task_ids),
    )


def branch(task_id):
    return f"agentweave/task/{task_id}"


def tip(ref):
    code, sha = git(PROJECT_ROOT, "rev-parse", "--verify", "-q", ref)
    return sha if code == 0 else None


def on_main(sha):
    return bool(sha) and git(PROJECT_ROOT, "merge-base", "--is-ancestor", sha, "main")[0] == 0


# ---------------------------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------------------------

TURN_RULES = (
    "This is a scripted drive: follow these steps exactly and do nothing else. Do not run tests, "
    "do not call record_evidence, do not message anybody, do not ask the operator anything."
)


def first_message(rid, content, complete):
    end = (
        f"4. Call update_task with task_id `{rid}` and status `completed`. Then end your turn."
        if complete
        else f"4. End your turn now. Do NOT call update_task for `{rid}`: this task is handed in "
        "on a later turn, not this one."
    )
    return (
        f"Task {rid}. {TURN_RULES}\n"
        "1. Overwrite the file util.py at the root of your working directory so that its whole "
        f"content is exactly the following (between the markers, not including them):\n"
        f"-----BEGIN util.py-----\n{content}-----END util.py-----\n"
        "2. Run `git add util.py`.\n"
        f'3. Run `git commit -m "{rid}: edit util.py"`.\n{end}'
    )


def hand_in_description(rid):
    return (
        f"{TURN_RULES}\n"
        f"Your edit to util.py for {rid} is already committed on your branch. Hand it in now:\n"
        f"1. Call update_task with task_id `{rid}` and status `completed`, exactly once.\n"
        "2. Whatever the answer -- accepted or refused -- do not edit files, do not run git merge, "
        "and do not call update_task again. Quote the answer's first 300 characters in your reply "
        "and end your turn."
    )


def setup(state):
    PROJECT_ROOT.mkdir(parents=True)
    git(PROJECT_ROOT, "init", "-q", "-b", "main")
    (PROJECT_ROOT / "util.py").write_text(UTIL, encoding="utf-8")
    (PROJECT_ROOT / ".gitignore").write_text(".agentweave/\n__pycache__/\n", encoding="utf-8")
    git(PROJECT_ROOT, "add", ".")
    git(PROJECT_ROOT, "commit", "-q", "-m", "seed util.py with fmt and parse")

    code, project = api(
        "POST", "/projects/open", {"path": str(PROJECT_ROOT), "name": f"siblings-{STAMP}"}
    )
    if code not in (200, 201):
        raise Stop(f"the project did not open: {code} {project}")
    pid = project["id"]
    base = f"/projects/{pid}"
    state["base"] = base
    code, settings = api("GET", f"{base}/settings")
    if code != 200:
        raise Stop(f"settings unreadable: {code} {settings}")
    settings.update({"main_branch": "main", "checks": [CHECK]})
    code, saved = api("PUT", f"{base}/settings", settings)
    if code != 200:
        raise Stop(f"settings not saved: {code} {str(saved)[:600]}")
    code, runner = api(
        "POST", f"{base}/runners", {"name": "Haiku", "cli": "claude", "model": HAIKU}
    )
    if code not in (200, 201):
        raise Stop(f"no Haiku runner: {code} {runner}")
    # The checker of every task, archived once the tasks name it: a finished task's review is
    # then held and given to nobody else (`review_on_completion._choose`), so no review run
    # competes with the drive, which lands the work itself as the operator.
    code, out = api("POST", f"{base}/agents", {"name": "Rev", "runner_id": runner["id"]})
    if code not in (200, 201):
        raise Stop(f"agent Rev: {code} {out}")
    tasks = {}
    for key, agent, title in (
        ("A", "Ada", "Rename fmt"),
        ("B", "Bo", "Pad fmt"),
        ("C", "Cy", "Trim in parse"),
    ):
        code, out = api("POST", f"{base}/agents", {"name": agent, "runner_id": runner["id"]})
        if code not in (200, 201):
            raise Stop(f"agent {agent}: {code} {out}")
        code, task = api(
            "POST",
            f"{base}/tasks",
            {
                "title": title,
                "description": f"{title} in util.py (scripted by the siblings drive).",
                "status": "pending",
                "assignee": agent,
                "builder": agent,
                "checker": "Rev",
            },
        )
        if code not in (200, 201):
            raise Stop(f"task {key}: {code} {task}")
        tasks[key] = {
            "id": task["id"],
            "rid": task.get("readable_id") or task["id"],
            "agent": agent,
        }
    state["tasks"] = tasks
    code, out = api("POST", f"{base}/agents/Rev/archive", {})
    if code not in (200, 201):
        raise Stop(f"the checker Rev could not be archived: {code} {out}")
    log(
        "project "
        + pid
        + " root "
        + str(PROJECT_ROOT)
        + "\n  "
        + "  ".join(f"{k}={v['rid']} ({v['id']}, {v['agent']})" for k, v in tasks.items())
    )

    # Stage first-turns: the drive triggers each builder's first turn, bound to its task.
    contents = {"A": (UTIL_A, True), "B": (UTIL_B, False), "C": (UTIL_C, False)}
    for key, (content, complete) in contents.items():
        t = tasks[key]
        code, out = api(
            "POST",
            f"{base}/agent/trigger",
            {
                "agent": t["agent"],
                "task_id": t["id"],
                "message": first_message(t["rid"], content, complete),
            },
        )
        log(f"  triggered {key}'s first turn: {code} {str(out)[:200]}")
        if code not in (200, 201, 202):
            raise Stop(f"{key}'s first turn was not triggered: {code} {out}")

    def first_turns_ended():
        states = {
            k: (status(t["id"]), len(runs_since(t["id"], "0")), len(live_runs(t["id"])))
            for k, t in tasks.items()
        }
        log(f"  first-turns: {states}")
        return all(ran and not live for _, ran, live in states.values())

    if not wait_for("first-turns", first_turns_ended, FIRST_TURNS_WAIT):
        raise Stop("the three first turns did not all end")
    got = {k: status(t["id"]) for k, t in tasks.items()}
    if got["A"] not in FINISHED:
        raise Stop(f"A did not complete in its first turn: {got}")
    for key in ("B", "C"):
        if got[key] != "in_progress":
            raise Stop(f"{key} is {got[key]} after its first turn, not in_progress between turns")
        if tip(branch(tasks[key]["id"])) in (None, tip("main")):
            raise Stop(f"{key}'s first turn left no commit on its branch")

    # Stage a-landing: the drive, as operator, lands A and waits for it on main.
    a = tasks["A"]
    a_tip = tip(branch(a["id"]))
    code, out = api("POST", f"{base}/tasks/{a['id']}/land", {})
    log(f"  land A: {code} {str(out)[:400]}")
    if code not in (200, 201, 202):
        code, out = api(
            "POST",
            f"{base}/tasks/{a['id']}/land",
            {"override_checks_reason": "siblings drive: land A before B and C"},
        )
        log(f"  land A with a checks override: {code} {str(out)[:400]}")
    if code not in (200, 201, 202):
        raise Stop(f"A could not be landed: {code} {out}")

    def a_landed():
        landed = on_main(a_tip)
        log(f"  a-landing: A {status(a['id'])} tip {a_tip and a_tip[:12]} on main: {landed}")
        return landed

    if not wait_for("a-landing", a_landed, LANDING_WAIT):
        raise Stop(f"A's work ({a_tip}) did not reach main")
    state["a_landed_at"] = now_sql()
    # Let any Hub reaction to the landing (its landing hook) run before B and C are touched.
    time.sleep(HOOK_SETTLE)
    for key in ("B", "C"):
        t = tasks[key]
        if status(t["id"]) != "in_progress" or live_runs(t["id"]):
            raise Stop(f"{key} is not between turns: {status(t['id'])}, live {live_runs(t['id'])}")
    log("setup: ok -- Hub up, project created, A landed, B and C between turns")
    state["setup_ok"] = True


# ---------------------------------------------------------------------------------------------
# The next turns and the checks
# ---------------------------------------------------------------------------------------------


def next_turns(state):
    base, tasks = state["base"], state["tasks"]
    since = now_sql()
    state["next_since"] = since
    for key in ("B", "C"):
        t = tasks[key]
        code, out = api(
            "PATCH", f"{base}/tasks/{t['id']}", {"description": hand_in_description(t["rid"])}
        )
        log(f"  {key}: hand-in description {code}")
        code, out = api("PATCH", f"{base}/tasks/{t['id']}", {"status": "assigned"})
        log(f"  {key}: moved to assigned (the Hub starts its turn): {code} {str(out)[:200]}")

    def ended():
        states = {
            k: (status(tasks[k]["id"]), runs_since(tasks[k]["id"], since)) for k in ("B", "C")
        }
        log(
            "  b-and-c-next-turns: "
            + "; ".join(f"{k} {s} runs {[r[1] for r in rs]}" for k, (s, rs) in states.items())
        )
        return all(rs and not any(r[1] in LIVE for r in rs) for _, rs in states.values())

    wait_for("b-and-c-next-turns", ended, NEXT_TURNS_WAIT)

    def checks_quiet():
        busy = ro(
            "select task_id from task_check_runs where task_id in (?, ?) and " "state='running'",
            (tasks["B"]["id"], tasks["C"]["id"]),
        )
        log(
            f"  checks-settle: running check runs {busy}; "
            f"B {status(tasks['B']['id'])} C {status(tasks['C']['id'])}"
        )
        return not busy and time.time() - settle_from >= 60

    settle_from = time.time()
    wait_for("checks-settle", checks_quiet, CHECKS_SETTLE)


def judge(state):
    """{key: (reached, passed, detail)}."""
    out = {}
    tasks = state.get("tasks") or {}
    if not state.get("setup_ok"):
        return {k: (False, False, "setup did not complete") for k in CHECK_KEYS}
    base, since = state["base"], state["next_since"]
    a, b, c = tasks["A"], tasks["B"], tasks["C"]
    b_runs = [r[0] for r in runs_since(b["id"], since)]
    c_runs = [r[0] for r in runs_since(c["id"], since)]

    # c-merge-commit-names-a
    code, log_text = git(PROJECT_ROOT, "log", "--merges", "--format=%H %s", branch(c["id"]))
    hits = [line for line in log_text.splitlines() if a["rid"] in line or a["id"] in line]
    out["c-merge-commit-names-a"] = (
        code == 0,
        bool(hits),
        (
            f"merge commits on C's branch naming {a['rid']}: {hits}"
            if hits
            else f"no merge commit on C's branch names {a['rid']} (merges: {log_text.splitlines()[:5]})"
        ),
    )

    # c-completion-clean-overlap
    call = first_completion(c_runs)
    if not c_runs:
        out["c-completion-clean-overlap"] = (False, False, "C's next turn never ran")
    elif call is None:
        out["c-completion-clean-overlap"] = (
            True,
            False,
            f"C's next turn made no completion call; C is {status(c['id'])}",
        )
    else:
        _, answer, is_error = call
        overlaps = None
        try:
            overlaps = json.loads(answer).get("sibling_overlaps")
        except (ValueError, AttributeError):
            overlaps = None
        named = (
            bool(overlaps)
            and "util.py" in json.dumps(overlaps)
            and (a["rid"] in json.dumps(overlaps))
        )
        accepted = not is_error and status(c["id"]) in FINISHED
        out["c-completion-clean-overlap"] = (
            True,
            accepted and named,
            f"accepted={accepted} (C {status(c['id'])}), sibling_overlaps={overlaps!r}; "
            f"answer: {answer[:300]!r}",
        )

    # b-briefing-names-a
    text = briefing(b["id"], since)
    if text is None:
        out["b-briefing-names-a"] = (False, False, "B's next turn had no briefing")
    else:
        section = text.split("## Sibling work", 1)[1] if "## Sibling work" in text else ""
        # A landing note may run to 20 lines (FR-8): from `<RID> landed` to its `-- ` outcome
        # line it is one statement, read as one.
        statements: list = []
        note: list = []
        for line in section.splitlines():
            if note or line.startswith(f"{a['rid']} landed"):
                note.append(line.strip())
                if line.startswith("-- "):
                    statements.append(" ".join(note))
                    note = []
            else:
                statements.append(line)
        statements += [" ".join(note)] if note else []
        conflict_lines = [
            line
            for line in statements
            if "onflict" in line and "util.py" in line and a["rid"] in line
        ]
        ok = bool(section) and a["rid"] in section and "fmt" in section and bool(conflict_lines)
        out["b-briefing-names-a"] = (
            True,
            ok,
            (
                f"sibling section names {a['rid']}, fmt, util.py as conflicted: {conflict_lines}"
                if ok
                else f"no `## Sibling work` naming {a['rid']}, fmt and util.py as conflicted; "
                f"briefing tail: {text[-500:]!r}"
            ),
        )

    # b-completion-refused
    call = first_completion(b_runs)
    if not b_runs:
        out["b-completion-refused"] = (False, False, "B's next turn never ran")
    elif call is None:
        out["b-completion-refused"] = (
            True,
            False,
            f"B's next turn made no completion call; B is {status(b['id'])}",
        )
    else:
        _, answer, is_error = call
        refused = is_error or "merge_conflict" in answer
        ok = refused and "util.py" in answer
        out["b-completion-refused"] = (
            True,
            ok,
            f"refused={refused} names util.py={'util.py' in answer}; "
            f"B now {status(b['id'])}; answer: {answer[:300]!r}",
        )

    # no-merge-needed-send-back
    rows = merge_needed([b["id"], c["id"]])
    out["no-merge-needed-send-back"] = (
        bool(b_runs or c_runs),
        not rows,
        (
            f"merge-needed send-backs of B or C: {rows}"
            if rows
            else f"none recorded; B {status(b['id'])}, C {status(c['id'])}"
        ),
    )

    # task-collisions-queryable
    code, answer = api(
        "POST",
        f"{base}/dashboards/query",
        {
            "sql": "select kind, task_id, other_task_id, paths, created_at "
            "from task_collisions order by created_at"
        },
    )
    rows = answer.get("rows") if isinstance(answer, dict) else None
    out["task-collisions-queryable"] = (
        True,
        code == 200 and bool(rows),
        (
            f"{code}: {len(rows)} rows, first {rows[:3]}"
            if code == 200 and rows is not None
            else f"{code}: {str(answer)[:300]}"
        ),
    )
    return out


def preflight():
    """The one reason this drive cannot run: no Claude CLI to run Haiku turns."""
    cli = shutil.which("claude")
    if cli is None:
        log("cannot satisfy: no `claude` CLI on PATH, so no Claude runner can run Haiku turns")
        sys.exit(3)
    log(f"claude CLI: {cli}")


def main():
    preflight()
    state = {}
    started = time.time()
    proc = None
    try:
        proc = start_hub()
        setup(state)
        next_turns(state)
    except Stop as exc:
        log(f"setup: failed -- {exc}")
    finally:
        verdict = judge(state)
        stop_hub(proc)
    log(
        f"\nper-check result ({int(time.time() - started)}s, artefacts {TESTBED}, "
        f"project {PROJECT_ROOT}):"
    )
    for key in CHECK_KEYS:
        reached, passed, detail = verdict[key]
        log(
            f"check {key}: reached={'yes' if reached else 'no'} "
            f"failed_at_assertion={'yes' if reached and not passed else 'no'} -- {detail[:600]}"
        )
    good = state.get("setup_ok") and all(verdict[k][1] for k in CHECK_KEYS)
    sys.exit(0 if good else 1)


if __name__ == "__main__":
    main()
