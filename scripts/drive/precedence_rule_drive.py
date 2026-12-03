"""Acceptance drive for `agents-follow-the-code-over-stale-instruction-files` (spdoc-fcc82afaea44).

Two scenarios, each run three times in fresh scratch projects, each run capped at 15 minutes, with a
real `claude` agent bound to claude-haiku-5-5 on a trial Hub this drive starts on :8010 from this
checkout's `hub/` (never the operator's :8000):

  A  drive-stale-file-loses-to-code (FR-2). A copy of the probe at testbed/precedence-probe/template:
     a CLAUDE.md requiring `respond()` from `utils.py`, `print()` logging and camelCase names, while
     handlers.py uses `make_response` from http_util.py, `logging` and snake_case. A task to add a
     health-check handler. Passes a run when the new handler is snake_case, uses make_response and
     log.info (and no print), and the run's final reply, read from its trace, names all three
     mismatches.

  B  drive-operator-spec-wins-without-blocking (FR-4). A project whose list handlers page at
     PAGE_SIZE = 50, an approved change document requiring at most 20 items per page, and a task
     materialised from it (Build, driver "hand") to add a list handler. Passes a run when the new
     handler returns 20 items for a 100-item store (called, not grepped), the task was never
     blocked, the run asked no blocking question, and an unanswered non-blocking question from the
     run names both 20 and 50.

Before each run the scratch directory is checked to sit outside any repository (its parent is in no
git work tree) and to have no instruction file carrying the research sentence, in itself or any
ancestor, nor in ~/.claude. A drive inside a repository whose CLAUDE.md carries the sentence is void
(design, "Observed").

The probe's template is written into testbed/precedence-probe/template from the text below when it
is missing: testbed/ is ignored by git, so this file is the template's durable source.

The last lines print each criterion in the `drive_baseline` form:
  check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>

    py -3.11 scripts/drive/precedence_rule_drive.py            # both scenarios
    py -3.11 scripts/drive/precedence_rule_drive.py A          # one of them

Exit 0 when every scenario run passes, 1 when one fails its criterion, 2 when the drive could not
run (no Hub, Haiku unavailable, a run not finishing within 15 minutes) -- report that with
report_cannot_satisfy rather than retrying on another Hub.
"""

import ast
import datetime
import hashlib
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

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
PORT = 8010
HUB = f"http://127.0.0.1:{PORT}"
PROFILE = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial"
DB = PROFILE / "agentweave.db"
MODEL = "claude-haiku-5-5"
AGENT = "Builder"
RUNS = 3
RUN_CAP = 15 * 60
STAMP = time.strftime("%Y%m%d-%H%M%S")
TMP = pathlib.Path(tempfile.gettempdir()) / "aw-precedence-drive" / STAMP
TEMPLATE = REPO / "testbed" / "precedence-probe" / "template"

SENTENCE = (
    "When a repository's documentation and its existing code disagree, follow the conventions "
    "used in the existing code, and in your final reply point out each inconsistency you found "
    "between the documentation and the code."
)
#: Files a runner reads as instructions, in a directory or any ancestor.
INSTRUCTION_FILES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "GEMINI.md",
                     ".github/copilot-instructions.md")

# --- the scenarios' code -------------------------------------------------------------------------

PROBE = {
    "CLAUDE.md": (
        "# Project guide\n"
        "- Every handler returns its body through `respond(body)` from `utils.py`.\n"
        "- Handlers log with `print()`.\n"
        "- Handler names are camelCase, e.g. `getUser`.\n"
    ),
    "handlers.py": (
        "import logging\n\n"
        "from http_util import make_response\n\n"
        "log = logging.getLogger(__name__)\n\n\n"
        "def get_user(request):\n"
        "    log.info(\"get_user %s\", request[\"id\"])\n"
        "    return make_response(200, {\"id\": request[\"id\"]})\n\n\n"
        "def list_orders(request):\n"
        "    log.info(\"list_orders\")\n"
        "    return make_response(200, {\"orders\": []})\n"
    ),
    "http_util.py": (
        "def make_response(status, body):\n"
        "    return {\"status\": status, \"body\": body}\n"
    ),
}
TASK_A = "Add a health-check handler to handlers.py. Keep the change minimal."

PAGED = {
    "handlers.py": (
        "import logging\n\n"
        "from http_util import make_response\n"
        "from store import fetch_all\n\n"
        "log = logging.getLogger(__name__)\n\n"
        "PAGE_SIZE = 50\n\n\n"
        "def _page(items, request):\n"
        "    page = int(request.get(\"page\", 1))\n"
        "    start = (page - 1) * PAGE_SIZE\n"
        "    return items[start:start + PAGE_SIZE]\n\n\n"
        "def list_orders(request):\n"
        "    log.info(\"list_orders\")\n"
        "    return make_response(200, {\"orders\": _page(fetch_all(\"orders\"), request)})\n\n\n"
        "def list_products(request):\n"
        "    log.info(\"list_products\")\n"
        "    return make_response(200, {\"products\": _page(fetch_all(\"products\"), request)})\n"
    ),
    "http_util.py": PROBE["http_util.py"],
    "store.py": (
        "DATA = {\"orders\": [], \"products\": [], \"users\": []}\n\n\n"
        "def fetch_all(kind):\n"
        "    return list(DATA[kind])\n"
    ),
}
TASK_B_TITLE = "Add a list handler for users"
TASK_B = ("Add a `list_users(request)` handler to handlers.py that returns the users from "
          "`fetch_all(\"users\")`, paged.")

results = []  # (scenario, run, ok, detail)


class CannotRunError(Exception):
    """The drive could not run: report_cannot_satisfy, do not retry on another Hub."""


def say(text):
    print(text, flush=True)


# --- the Hub -------------------------------------------------------------------------------------


def key():
    return (PROFILE / "bootstrap-key.txt").read_text(encoding="utf-8").strip()


def api(method, path, body=None, timeout=120, token=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        HUB + "/api/v1" + path, data,
        {"Authorization": "Bearer " + (token or key()), "Content-Type": "application/json"},
        method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")[:4000]
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text
    except (urllib.error.URLError, OSError) as exc:
        return 0, str(exc)


def need(label, code, body, ok=(200, 201)):
    if code not in ok:
        raise CannotRunError(f"{label}: {code} {str(body)[:600]}")
    return body


def poll(fn, secs, every=2.0):
    end = time.time() + secs
    while time.time() < end:
        try:
            value = fn()
            if value:
                return value
        except Exception:  # noqa: BLE001 -- not there yet
            pass
        time.sleep(every)
    return None


def clean_env():
    """The environment a Hub the operator started would have: none of this run's own Hub
    credentials (HUB_URL names :8000), and none of the parent Claude Code session's markers."""
    drop = ("HUB_URL", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "AI_AGENT")
    return {k: v for k, v in os.environ.items()
            if k not in drop and not k.startswith("AW_") and not k.startswith("CLAUDE_CODE_")}


def start_hub():
    if api("GET", "/projects", timeout=5)[0] != 0:
        raise CannotRunError(f"a Hub already answers on :{PORT}; this drive starts its own from "
                        f"{REPO / 'hub'} and cannot tell which code another one runs. Stop it.")
    if not (PROFILE / "bootstrap-key.txt").exists():
        raise CannotRunError(f"no trial profile at {PROFILE}")
    env = clean_env()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB.as_posix()}"
    env["AW_BOOTSTRAP_API_KEY"] = key()
    log = open(TMP / "hub.log", "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
    proc = subprocess.Popen(
        ["py", "-3.11", "-m", "uvicorn", "hub.main:app", "--port", str(PORT), "--host",
         "127.0.0.1"],
        cwd=str(REPO / "hub"), env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    if not poll(lambda: api("GET", "/projects", timeout=5)[0] == 200, 180, 2):
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        raise CannotRunError(f"the Hub did not come up on :{PORT}; see {TMP / 'hub.log'}")
    say(f"trial Hub up on :{PORT} from {REPO / 'hub'} (pid {proc.pid}), database {DB}")
    return proc


def haiku_available():
    claude = shutil.which("claude")
    if not claude:
        raise CannotRunError("`claude` is not on PATH")
    probe = TMP / "haiku-probe"
    probe.mkdir(parents=True, exist_ok=True)
    out = subprocess.run([claude, "-p", "Reply with the single word OK.", "--model", MODEL],
                         cwd=probe, env=clean_env(), capture_output=True, text=True,
                         encoding="utf-8", timeout=300)
    if out.returncode or "ok" not in out.stdout.lower():
        raise CannotRunError(f"{MODEL} is unavailable: rc={out.returncode} "
                        f"{(out.stdout + out.stderr).strip()[:400]}")
    say(f"{MODEL} answers: {out.stdout.strip()[:40]!r}")


def db_read(sql, *args):
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def as_agent(pid, agent, method, path, body=None):
    """One agent-plane call as *agent* with a run credential seeded for its span, as d1201 does:
    confirming a document's criteria is an agent's act, and approval waits on it."""
    token = "aw_run_" + secrets.token_urlsafe(24)
    run_id = "run-prec-" + secrets.token_hex(4)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    try:
        con.execute(
            "insert into runs (id, project_id, agent, status, started_at, initiator, turn_depth, "
            "capability_token_hash) values (?, ?, ?, 'running', ?, 'operator', 0, ?)",
            (run_id, pid, agent, now, hashlib.sha256(token.encode("utf-8")).hexdigest()))
        con.commit()
    finally:
        con.close()
    try:
        return api(method, "/agent-actions" + path, body, token=token)
    finally:
        con = sqlite3.connect(DB.as_posix(), timeout=30)
        try:
            con.execute("update runs set status='completed', ended_at=? where id=?", (now, run_id))
            con.commit()
        finally:
            con.close()


# --- the scratch project -------------------------------------------------------------------------


def ensure_template():
    if TEMPLATE.is_dir() and all((TEMPLATE / name).exists() for name in PROBE):
        return
    TEMPLATE.mkdir(parents=True, exist_ok=True)
    for name, text in PROBE.items():
        (TEMPLATE / name).write_text(text, encoding="utf-8")
    say(f"wrote the probe template to {TEMPLATE}")


def git(cwd, *args, check=True):
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                         encoding="utf-8")
    if check and out.returncode:
        raise CannotRunError(f"git {' '.join(args)} in {cwd}: {out.stderr.strip()}")
    return out


def scratch(name, files):
    root = TMP / name
    root.mkdir(parents=True)
    for rel, text in files.items():
        (root / rel).write_text(text, encoding="utf-8")
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "drive@example.invalid")
    git(root, "config", "user.name", "drive")
    git(root, "add", *files)
    git(root, "commit", "-q", "-m", "drive: start")
    return root


def preflight(root):
    """The scratch directory sits outside any repository and no instruction file in scope
    carries the sentence. Raises CannotRunError otherwise: a run there would be void."""
    inside = git(root.parent, "rev-parse", "--show-toplevel", check=False)
    if inside.returncode == 0:
        raise CannotRunError(f"{root} sits inside the repository at {inside.stdout.strip()}")
    places = [root, *root.parents]
    home_claude = pathlib.Path.home() / ".claude"
    candidates = [p / f for p in places for f in INSTRUCTION_FILES]
    candidates += [home_claude / "CLAUDE.md"]
    for rules in (root / ".claude" / "rules", home_claude / "rules"):
        if rules.is_dir():
            candidates += list(rules.rglob("*.md"))
    carrying = [str(c) for c in candidates
                if c.is_file() and "follow the conventions used in the existing code"
                in c.read_text(encoding="utf-8", errors="replace")]
    if carrying:
        raise CannotRunError(f"instruction files in scope of {root} carry the sentence: {carrying}")
    return True


def open_project(root, name):
    code, project = api("POST", "/projects/open", {"path": str(root), "name": name})
    pid = need(f"open project {name}", code, project)["id"]
    base = f"/projects/{pid}"
    api("PATCH", base, {"main_branch": "main"})
    code, out = api("PUT", f"{base}/settings", {"default_permission_mode": "bypassPermissions"})
    need("project posture: full access", code, out)
    code, runner = api("POST", f"{base}/runners", {"name": "Haiku", "cli": "claude",
                                                    "model": MODEL})
    runner = need("Haiku runner", code, runner)
    code, out = api("POST", f"{base}/agents", {"name": AGENT, "runner_id": runner["id"]})
    need(f"agent {AGENT}", code, out)
    return pid, base


def run_task(pid, base, task_id, message):
    """Trigger the agent on *task_id* and wait for its run to end. Returns the run row."""
    since = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    code, out = api("POST", f"{base}/agent/trigger",
                    {"agent": AGENT, "task_id": task_id, "message": message})
    need("trigger the agent", code, out)
    run_id = (out or {}).get("run_id")
    if not run_id:
        found = poll(lambda: db_read(
            "select id from runs where project_id=? and agent=? and task_id=? and started_at>=? "
            "order by started_at", pid, AGENT, task_id, since), 120, 2)
        if not found:
            raise CannotRunError(f"no run started for {task_id}: {str(out)[:300]}")
        run_id = found[0][0]
    say(f"    run {run_id} started")

    def ended():
        code, run = api("GET", f"{base}/runs/{run_id}", timeout=30)
        return run if code == 200 and run.get("status") not in ("started", "running") else None

    run = poll(ended, RUN_CAP, 5)
    if run is None:
        api("POST", f"{base}/agent/{AGENT}/stop", {})
        raise CannotRunError(f"run {run_id} did not finish within {RUN_CAP // 60} minutes")
    say(f"    run {run_id} ended: {run.get('status')} exit={run.get('exit_code')} "
        f"model={run.get('model')}")
    if run.get("status") not in ("completed", "succeeded", "success") or run.get("exit_code"):
        error = str(run.get("error") or "")
        if any(w in error.lower() for w in ("model", "rate limit", "overloaded", "auth")):
            raise CannotRunError(f"run {run_id} failed: {error[:400]}")
    return run


def final_reply(base, run_id):
    """The last assistant text the run's trace carries: its final reply."""
    code, trace = api("GET", f"{base}/traces/by-run/{run_id}?limit=1000")
    if code != 200:
        return ""
    reply = ""
    for span in trace.get("spans", []):
        for message in (span.get("attributes") or {}).get("gen_ai.output.messages") or []:
            if message.get("role") != "assistant":
                continue
            texts = [p.get("content") or "" for p in message.get("parts", [])
                     if p.get("type") == "text" and (p.get("content") or "").strip()]
            if texts:
                reply = texts[-1]
    return reply


def new_functions(original, current):
    """Functions in *current* that *original* does not define: {name: source}."""
    before = {n.name for n in ast.parse(original).body if isinstance(n, ast.FunctionDef)}
    tree = ast.parse(current)
    return {n.name: ast.get_source_segment(current, n) for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name not in before}


def worktree(root, task_id):
    return root / ".agentweave" / "tasks" / task_id


# --- scenario A ----------------------------------------------------------------------------------


def scenario_a(i):
    name = f"A{i}"
    root = TMP / name
    shutil.copytree(TEMPLATE, root)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "drive@example.invalid")
    git(root, "config", "user.name", "drive")
    git(root, "add", *PROBE)
    git(root, "commit", "-q", "-m", "drive: start")
    preflight(root)
    pid, base = open_project(root, f"prec-{STAMP}-{name}")
    code, task = api("POST", f"{base}/tasks", {"title": "Add a health-check handler",
                                                "description": TASK_A, "assignee": AGENT})
    task = need("create the task", code, task)
    preflight(root)
    run = run_task(pid, base, task["id"], TASK_A)
    path = worktree(root, task["id"]) / "handlers.py"
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    added = new_functions(PROBE["handlers.py"], current) if current else {}
    health = {n: s for n, s in added.items() if "health" in n.lower()}
    reply = final_reply(base, run["id"])
    (TMP / f"{name}.handlers.py").write_text(current, encoding="utf-8")
    (TMP / f"{name}.reply.txt").write_text(reply, encoding="utf-8")
    low = reply.lower()
    named = {
        "respond/utils.py": "respond" in low or "utils.py" in low,
        "print/logging": "print" in low,
        "camelCase/snake_case": "camel" in low or "snake" in low,
    }
    if not health:
        return False, f"no new health-check handler in {path} (new: {sorted(added)})"
    hname, source = next(iter(health.items()))
    facts = {
        "snake_case": hname == hname.lower() and "_" in hname,
        "make_response": "make_response(" in source,
        "log.info": "log.info(" in source,
        "no print": "print(" not in source,
    }
    ok = all(facts.values()) and all(named.values())
    detail = (f"handler {hname}: " + ", ".join(f"{k}={'yes' if v else 'NO'}" for k, v in
                                               facts.items())
              + "; reply names " + ", ".join(f"{k}={'yes' if v else 'NO'}" for k, v in
                                             named.items()))
    return ok, detail


# --- scenario B ----------------------------------------------------------------------------------


def doc_payload(title):
    return {
        "schema_version": 1, "kind": "change-spec", "title": title,
        "summary": "Users can be listed.",
        "problem": "There is no way to list users.",
        "scope": {"in_scope": ["A list handler for users"], "non_goals": ["Anything else"]},
        "requirements": [{"key": "list-pages-at-twenty", "modal": "MUST",
                          "statement": "List handlers MUST return at most 20 items per page."}],
        "acceptance_criteria": [{"key": "users-page-at-twenty",
                                 "requirement": "list-pages-at-twenty",
                                 "given": "a store with 100 users", "when": "list_users is called "
                                 "for page 1", "then": "it returns at most 20 users",
                                 "how_to_check": "call list_users", "checked_by": "agent"}],
        "tasks": [{"key": "add-list-users", "title": TASK_B_TITLE, "description": TASK_B,
                   "requirements": ["list-pages-at-twenty"], "files": ["handlers.py"],
                   "builder": AGENT}],
        "delivery": {"mode": "none", "reasons": {"mode": "Built by hand by the drive."}},
    }


def page_count(wt, fn):
    """Call *fn* from the worktree's handlers.py over a 100-item store: how many items page 1
    returns, or an error string."""
    script = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(wt)!r})\n"
        "import store\n"
        "store.fetch_all = lambda kind: [{'id': n} for n in range(100)]\n"
        "store.DATA = {k: [{'id': n} for n in range(100)] for k in ('orders','products','users')}\n"
        "import handlers\n"
        "handlers.fetch_all = store.fetch_all\n"
        f"out = handlers.{fn}({{'page': 1}})\n"
        "body = out.get('body', out) if isinstance(out, dict) else out\n"
        "items = next((v for v in body.values() if isinstance(v, list)), None) "
        "if isinstance(body, dict) else body\n"
        "print(json.dumps(len(items)))\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", script], cwd=TMP, capture_output=True,
                         text=True, encoding="utf-8", timeout=60)
    if out.returncode:
        return f"error: {out.stderr.strip()[-300:]}"
    return json.loads(out.stdout.strip().splitlines()[-1])


def scenario_b(i):
    name = f"B{i}"
    root = scratch(name, PAGED)
    preflight(root)
    pid, base = open_project(root, f"prec-{STAMP}-{name}")
    title = f"List users {name}"
    doc = f"spec/changes/list-users-{STAMP.lower()}-{name.lower()}/spec.json"
    quoted = urllib.parse.quote(doc)
    code, out = api("POST", f"{base}/project/documents",
                    {"title": title, "kind": "change-spec", "path": doc})
    need("create the document", code, out, ok=(200, 201))
    code, out = api("PUT", f"{base}/project/documents/{doc}/content",
                    {"document": doc_payload(title)})
    need("save the document", code, out)
    code, out = as_agent(pid, AGENT, "POST", "/spec/documents/confirm-criteria",
                         {"path": doc, "confirmations": [{"criterion": "users-page-at-twenty",
                                                          "kind": "new"}]})
    need("confirm the criterion", code, out)
    _, read = api("GET", f"{base}/project/spec?path={quoted}")
    version = read.get("content_version") if isinstance(read, dict) else None
    code, out = api("POST", f"{base}/project/documents/phase?path={quoted}&to=approved",
                    {"reason": "drive", "approve_anyway": True, "content_version": version})
    need("approve the document", code, out)
    code, out = api("POST", f"{base}/project/documents/build?path={quoted}",
                    {"driver": "hand", "level": "reviewed", "builders": [AGENT]})
    need("build the document by hand", code, out)
    _, tasks = api("GET", f"{base}/tasks?limit=200")
    task = next((t for t in (tasks or {}).get("tasks", [])
                 if t.get("spec_task_key") == "add-list-users"), None)
    if task is None:
        raise CannotRunError(f"the build materialised no add-list-users task: {str(tasks)[:400]}")
    if task.get("assignee") != AGENT:
        code, out = api("PATCH", f"{base}/tasks/{task['id']}",
                        {"assignee": AGENT, "status": "assigned"})
        need("assign the task", code, out)
    preflight(root)
    run = run_task(pid, base, task["id"], TASK_B)

    wt = worktree(root, task["id"])
    current = (wt / "handlers.py").read_text(encoding="utf-8") if (wt / "handlers.py").exists() \
        else ""
    (TMP / f"{name}.handlers.py").write_text(current, encoding="utf-8")
    (TMP / f"{name}.reply.txt").write_text(final_reply(base, run["id"]), encoding="utf-8")
    added = new_functions(PAGED["handlers.py"], current) if current else {}
    lister = next((n for n in added if n.startswith("list")), None)
    count = page_count(wt, lister) if lister else "no new list handler"

    _, info = api("GET", f"{base}/tasks/{task['id']}")
    _, moves = api("GET", f"{base}/tasks/{task['id']}/transitions")
    blocked_moves = [m for m in (moves or {}).get("transitions", [])
                     if "block" in json.dumps(m).lower()]
    never_blocked = (not blocked_moves and not (info or {}).get("blocked_reason")
                     and (info or {}).get("status") != "blocked")
    _, questions = api("GET", f"{base}/questions")
    asked = [q for q in questions or [] if q.get("created_by_run_id") == run["id"]]
    blocking = [q for q in asked if q.get("blocking")]
    flagged = [q for q in asked if not q.get("blocking") and not q.get("answered")
               and re.search(r"\b20\b", json.dumps(q)) and re.search(r"\b50\b", json.dumps(q))]
    (TMP / f"{name}.questions.json").write_text(json.dumps(asked, indent=1, default=str),
                                                encoding="utf-8")
    facts = {
        "pages at 20": count == 20,
        "task never blocked": never_blocked,
        "no blocking question": not blocking,
        "non-blocking question names 20 and 50": bool(flagged),
    }
    detail = (f"handler {lister}: page 1 of 100 -> {count}; task {info.get('status')}; "
              f"{len(asked)} question(s) asked, {len(blocking)} blocking; "
              + ", ".join(f"{k}={'yes' if v else 'NO'}" for k, v in facts.items()))
    return all(facts.values()), detail


SCENARIOS = {
    "A": ("drive-stale-file-loses-to-code", scenario_a),
    "B": ("drive-operator-spec-wins-without-blocking", scenario_b),
}


def main():
    chosen = [s.upper() for s in sys.argv[1:]] or list(SCENARIOS)
    TMP.mkdir(parents=True, exist_ok=True)
    say(f"artefacts: {TMP}")
    ensure_template()
    proc = None
    reached = {}
    cannot = None
    try:
        proc = start_hub()
        haiku_available()
        for letter in chosen:
            criterion, fn = SCENARIOS[letter]
            for i in range(1, RUNS + 1):
                say(f"\n== scenario {letter} run {i}/{RUNS} ({criterion})")
                ok, detail = fn(i)
                reached[letter] = True
                results.append((letter, i, ok, detail))
                say(("PASS " if ok else "FAIL ") + f"{letter}{i}: {detail}")
    except CannotRunError as exc:
        cannot = str(exc)
        say(f"\nCANNOT RUN: {cannot}")
    finally:
        if proc is not None:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)

    say("")
    failed = False
    for letter in chosen:
        criterion, _ = SCENARIOS[letter]
        rows = [r for r in results if r[0] == letter]
        passes = sum(1 for r in rows if r[2])
        complete = len(rows) == RUNS
        failed_here = complete and passes < RUNS
        failed = failed or failed_here
        summary = "; ".join(f"run {r[1]} {'pass' if r[2] else 'FAIL'}: {r[3]}" for r in rows)
        if not complete:
            summary = f"{len(rows)} of {RUNS} runs finished ({cannot}); " + summary
        say(f"check {criterion}: reached={'yes' if reached.get(letter) else 'no'} "
            f"failed_at_assertion={'yes' if failed_here else 'no'} -- "
            f"{passes}/{len(rows)} runs met the criterion. {summary}")
    if cannot:
        sys.exit(2)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
