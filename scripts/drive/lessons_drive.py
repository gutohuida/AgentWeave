"""Acceptance drive for `lessons-are-items-with-a-trigger-scope-and-life-cycle` (LAITS-1), criterion
`acceptance-drive` of FR-7: the "it really fires" check, written before the build and run on today's
code for a baseline (LAITS-8 runs it green).

Drives the trial Hub :8010 (never :8000, never this repository's project) with a throwaway project in
a fresh directory under ~/.agentweave/drive-projects/. Real agents, real turns:

  * agents Builder and Checker on a Haiku runner build two small change documents as flows at
    Reviewed; Checker holds a seeded running run throughout, so the operator is the approver;
  * the `build-retrospective` and `send-back-lessons` jobs (the deriver) run on Haiku, and the
    `lesson-challenger` on a Codex runner, a different model family;
  * each document has one task that asks for a list splitter with no word about empty input; the
    operator sends each back once, reason class `defect`, fault side `work`, for the same unhandled
    empty-input case, Builder fixes it, the operator approves.

Checks (each prints `check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>`, the
`drive_baseline` shape; exit 1 when any fails):

  first-build-candidates   after build 1 the project holds `lesson` entries (vault type `lesson`),
                           all `candidate` or `rejected` (none promoted: one fixed send-back and no
                           failed check), each with a trigger (paths, capability or reason class), a
                           rule, a reason and at least one citation
  no-distilled-facts       build 1 added no vault fact and no 'Build retrospective of ...' source
  second-build-promoted    after build 2 the lesson for the repeated mistake records two distinct
                           builds and is `promoted`, with no operator action
  uncited-rejected         a candidate whose only citation names no record, written straight into the
                           vault, is `rejected` after the challenger runs, with a reason
  search-defaults          `vault_search` with no state returns the promoted lesson and not the
                           rejected one

The deliberately uncited candidate is written through `hub.vault.add_source(..., lesson=...)` (design
D1) into the throwaway project's vault, since no route can store a lesson the Hub would refuse. If the
Hub's vault does not take that argument yet the check fails at its assertion. Writing it there fires
nothing, and the challenger has no run route (it fires only from the writers), so the drive then runs
`hub.lesson_challenger.challenge` on it in this process, against the database :8010 serves.

If :8010 does not answer, or the Codex runner cannot be made, the drive stops at once with exit
code 3 and a line `CANNOT SATISFY: ...` and does not retry: the agent running it then calls
`report_cannot_satisfy` for the criterion.

    py -3.11 scripts/drive/lessons_drive.py
    py -3.11 scripts/drive/lessons_drive.py --keep

On a Hub started on a fresh profile (LESSONS_DRIVE_PROFILE), write that profile's
bootstrap-key.txt first from GET /api/v1/setup/token; the Hub writes no key file itself
(`.claude/reference/hubs.md`).
"""

import argparse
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
from datetime import datetime, timezone

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
# The profile :8010 serves: its bootstrap-key.txt and agentweave.db. LESSONS_DRIVE_PROFILE names another
# when the trial database is behind this checkout's migrations and the Hub on :8010 runs on a fresh one.
TRIAL = pathlib.Path(os.environ.get("LESSONS_DRIVE_PROFILE")
                     or pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial")
HUB = "http://127.0.0.1:8010"
DB = TRIAL / "agentweave.db"
STAMP = time.strftime("%Y%m%d-%H%M%S")
HAIKU = "claude-haiku-5-5"
CODEX_MODEL = "gpt-6-luna"
BUILDER, CHECKER = "Builder", "Checker"
RETRO, DERIVER, CHALLENGER = "build-retrospective", "send-back-lessons", "lesson-challenger"
TURN_WAIT = 10 * 60
LESSON_WAIT = 6 * 60
SETTLE = 20
SEND_BACK = (
    "The splitter does not handle empty input: split_{name}('') returns [''] and "
    "split_{name}('  ') returns [''] too. Both must return []. Add that case and change nothing else."
)
UNCITED_RULE = "Always pin the unicorn version before drawing rainbows."
KEYS = ("first-build-candidates", "no-distilled-facts", "second-build-promoted",
        "uncited-rejected", "search-defaults")
DONE = ("completed", "under_review")

checks = {}  # key -> (reached, failed_at_assertion, detail)


class Stop(Exception):
    """Something the rest of the drive depends on failed."""


class CannotSatisfy(Exception):
    """The drive's environment is missing: :8010 or a second model family."""


def say(text):
    print("  " + text, flush=True)


def record(key, ok, detail):
    checks[key] = (True, not ok, detail)
    print(f"{'PASS' if ok else 'FAIL'} {key} -- {detail}", flush=True)
    return ok


def setup(ok, detail):
    print(f"{'ok  ' if ok else 'FAIL'} setup: {detail}", flush=True)
    if not ok:
        raise Stop(detail)


# --------------------------------------------------------------------------- the Hub


KEY = ""


def api(method, path, body=None, key=None, timeout=240):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        HUB + "/api/v1" + path, data,
        {"Authorization": "Bearer " + (key or KEY), "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")[:4000]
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


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def poll(fn, seconds, every=5.0):
    end = time.time() + seconds
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(every)
    return fn()


def git(root, *args):
    subprocess.run(["git", "-c", "user.email=d@example.invalid", "-c", "user.name=d", *args],
                   cwd=root, check=True, capture_output=True)


def testbed():
    """A fresh directory outside this repository: the trial Hub has the repository registered as a
    project, so one under testbed/ or `.agentweave/tasks` is refused as nested (project_nested)."""
    return pathlib.Path.home() / ".agentweave" / "drive-projects" / "lessons-drive" / STAMP


def preflight():
    global KEY
    with socket.socket() as sock:
        sock.settimeout(3)
        if sock.connect_ex(("127.0.0.1", 8010)) != 0:
            raise CannotSatisfy(
                "the trial Hub :8010 does not answer. Start it from hub/ "
                "(py -3.11 -m uvicorn hub.main:app --port 8010, DATABASE_URL naming the trial "
                "profile); the drive never starts one, never uses :8000 and does not retry."
            )
    key_file = TRIAL / "bootstrap-key.txt"
    if not key_file.exists() or not DB.exists():
        raise CannotSatisfy(f"the trial profile {TRIAL} has no bootstrap key or database")
    KEY = key_file.read_text(encoding="utf-8").strip()
    code, out = api("GET", "/projects", timeout=60)
    if code != 200:
        raise CannotSatisfy(f":8010 answered GET /projects with {code}: {str(out)[:200]}")


# --------------------------------------------------------------------------- the throwaway project


def payload(title, name, word):
    return {
        "schema_version": 1, "kind": "change-spec", "title": title,
        "summary": f"The repository splits {word} lists.",
        "problem": f"The repository cannot split a comma-separated list of {word}.",
        "scope": {"in_scope": [f"{name}.py"], "non_goals": ["Anything else"]},
        "requirements": [{"key": name, "modal": "MUST",
                          "statement": f"The repository MUST hold {name}.py with split_{name}."}],
        "acceptance_criteria": [{
            "key": f"splits-{name}", "requirement": name, "given": "the repository checked out",
            "when": f"split_{name}('a, b') is called", "then": "it returns ['a', 'b']",
            "how_to_check": f"py -3 -c \"import {name}; print({name}.split_{name}('a, b'))\"",
            "checked_by": "agent"}],
        "tasks": [{
            "key": "t1", "title": f"Add {name}.py",
            "description": (f"Create {name}.py at the repository root with a function "
                            f"split_{name}(text) that splits a comma-separated string of {word} "
                            "into a list of stripped strings. Change nothing else. Record evidence "
                            "for the requirement with record_evidence, then complete the task."),
            "requirements": [name], "files": [f"{name}.py"], "depends_on": []}],
        "delivery": {"mode": "flow", "agent": BUILDER, "stop_when_queue_empties": True,
                     "cron": "0 0 1 1 *",
                     "reasons": {"mode": "The drive.", "agent": "The default builder."}},
    }


class Project:
    def __init__(self):
        root = testbed() / "proj"
        root.mkdir(parents=True)
        git(root, "init", "-q", "-b", "main")
        (root / "README.md").write_text("A throwaway project for the lessons drive.\n",
                                        encoding="utf-8")
        git(root, "add", "README.md")
        git(root, "commit", "-q", "-m", "seed")
        self.root = root
        code, out = api("POST", "/projects/open", {"path": str(root), "name": f"lessons-{STAMP}"})
        setup(code in (200, 201), f"the throwaway project opens ({code} {str(out)[:200]})")
        self.id = out["id"]
        self.base = f"/projects/{self.id}"
        say(f"project {self.id} at {root}")
        api("PATCH", self.base, {"main_branch": "main"})
        self.hold_id = self.token = None
        self.builds = []

    def runner(self, name, cli, model):
        code, out = api("POST", f"{self.base}/runners", {"name": name, "cli": cli, "model": model})
        return code, out

    def hold(self, agent):
        """A running run of *agent*: the flow hands it nothing, and its token reads the vault as an
        agent does."""
        self.hold_id = "run-lessons-" + secrets.token_hex(4)
        self.token = "aw_run_" + secrets.token_urlsafe(24)
        rw("insert into runs (id, project_id, agent, status, started_at, initiator, turn_depth, "
           "capability_token_hash) values (?, ?, ?, 'running', ?, 'operator', 0, ?)",
           (self.hold_id, self.id, agent, now(),
            hashlib.sha256(self.token.encode("utf-8")).hexdigest()))

    def live_runs(self):
        return ro("select id from runs where project_id=? and status in "
                  "('running','queued','starting') and id not like 'run-lessons-%'", (self.id,))

    def status(self, task_id):
        return ro("select status from tasks where id=?", (task_id,))[0][0]

    def work(self, job_id, task_id, label):
        """Fire the flow until a real turn finishes *task_id*, re-firing only while nothing runs."""
        end = time.time() + TURN_WAIT
        while time.time() < end and self.status(task_id) not in DONE:
            if not self.live_runs():
                code, out = api("POST", f"{self.base}/jobs/{job_id}/run")
                say(f"fired {job_id} for {label}: {code} {str(out)[:120]}")
            time.sleep(20)
        setup(self.status(task_id) in DONE, f"{label}: a real turn finished the task "
                                            f"({self.status(task_id)})")
        poll(lambda: not self.live_runs(), 180)

    def approve(self, task_id, label):
        code, rows = api("GET", f"{self.base}/project/spec/evidence?review_state=awaiting")
        rows = rows.get("evidence", []) if isinstance(rows, dict) else (rows or [])
        for row in rows:
            api("POST", f"{self.base}/project/spec/evidence/{row['id']}/decision",
                {"decision": "accepted", "reason": "the drive's operator"})
        code, out = api("POST", f"{self.base}/tasks/{task_id}/land")
        setup(code == 200 and self.status(task_id) == "approved",
              f"{label}: the operator approves ({code} {self.status(task_id)} "
              f"{'' if code == 200 else str(out)[:300]})")

    def build(self, title, name, word):
        """One document, one task: built, sent back for empty input (work), fixed, approved."""
        doc = f"spec/changes/{name}/spec.json"
        quoted = urllib.parse.quote(doc)
        code, out = api("POST", f"{self.base}/project/documents",
                        {"title": title, "kind": "change-spec", "path": doc})
        setup(code == 201, f"{title}: document created ({code} {str(out)[:200]})")
        code, out = api("PUT", f"{self.base}/project/documents/{doc}/content",
                        {"document": payload(title, name, word)})
        setup(code == 200, f"{title}: document saved ({code} {str(out)[:400]})")
        # Approval is refused until an agent has confirmed each criterion against the code; the held
        # run's credential is that agent's.
        code, out = api("POST", "/agent-actions/spec/documents/confirm-criteria",
                        {"path": doc, "confirmations": [{"criterion": f"splits-{name}", "kind": "new"}]},
                        key=self.token)
        setup(code == 200, f"{title}: criterion confirmed ({code} {str(out)[:300]})")
        _, read = api("GET", f"{self.base}/project/spec?path={quoted}")
        code, out = api("POST", f"{self.base}/project/documents/phase?path={quoted}&to=approved",
                        {"reason": "drive", "approve_anyway": True,
                         "content_version": read.get("content_version")})
        setup(code == 200, f"{title}: approved ({code} {str(out)[:400]})")
        code, out = api("POST", f"{self.base}/project/documents/build?path={quoted}",
                        {"driver": "flow", "level": "reviewed", "builder": BUILDER,
                         "checker": CHECKER, "landing": "main"})
        setup(code == 200, f"{title}: built as a flow at Reviewed ({code} {str(out)[:400]})")
        build_id = ((out.get("build_outcome") or {}).get("build") or {}).get("id")
        self.builds.append(build_id)
        (doc_id,) = ro("select id from spec_documents where project_id=? and path=?",
                       (self.id, doc))[0]
        task_id, loop_id = ro("select id, loop_id from tasks where spec_document_id=? and "
                              "spec_task_key='t1'", (doc_id,))[0]
        job_id = ro("select job_id from loops where id=?", (loop_id,))[0][0]
        say(f"{title}: build {build_id}, task {task_id}, job {job_id}")
        self.work(job_id, task_id, f"{title}, first turn")
        code, out = api("PATCH", f"{self.base}/tasks/{task_id}", {
            "status": "revision_needed", "reason_class": "defect", "fault_side": "work",
            "notes": SEND_BACK.format(name=name)})
        setup(code == 200, f"{title}: the operator sends it back, side work ({code} {str(out)[:300]})")
        self.work(job_id, task_id, f"{title}, after the send-back")
        self.approve(task_id, title)
        return build_id, task_id

    def stop(self, keep):
        if self.hold_id:
            rw("update runs set status='completed', ended_at=? where id=?", (now(), self.hold_id))
        for build_id in self.builds:
            code, _ = api("POST", f"{self.base}/project/builds/{build_id}/stop")
            say(f"stopped build {build_id}: {code}")
        if keep:
            say(f"kept project {self.id} at {self.root}")
        else:
            code, _ = api("DELETE", f"/projects/{self.id}")
            say(f"removed project {self.id}: {code}")


# --------------------------------------------------------------------------- reading the vault


def vault_map(p):
    code, out = api("GET", f"{p.base}/vault/map")
    setup(code == 200, f"the vault map answers ({code})")
    return out["entries"]


def facts_and_retro_sources(p):
    entries = vault_map(p)
    facts = {e["id"] for e in entries if e.get("kind") == "fact"}
    retro = [e["id"] for e in entries
             if e.get("kind") == "source" and str(e.get("name", "")).startswith("Build retrospective of")]
    return facts, retro


def lessons(p, state=None):
    """The operator's `GET /vault/lessons`: `{lessons: [{id, name, lesson}]}`. CONTRACT."""
    query = f"?state={state}" if state else ""
    code, out = api("GET", f"{p.base}/vault/lessons{query}")
    if code != 200 or not isinstance(out, dict):
        return code, str(out)[:300]
    return code, out.get("lessons", [])


def all_lessons(p):
    rows = []
    for state in ("candidate", "promoted", "rejected", "retired"):
        code, got = lessons(p, state)
        if code != 200:
            return code, got
        rows += got
    return 200, rows


def agent_search(p, query, state=None):
    extra = f"&state={state}" if state else ""
    code, out = api("GET", f"/agent-actions/vault/search-entries?query={urllib.parse.quote(query)}"
                           f"{extra}", key=p.token)
    return code, ([h.get("id") for h in out.get("hits", [])] if code == 200 else str(out)[:300])


def firings(p, job):
    code, out = api("GET", f"{p.base}/manager/activity?job={job}")
    return out.get("firings", []) if code == 200 and isinstance(out, dict) else []


def shape_problems(row):
    """What is missing from one lesson's block, by FR-1."""
    block = row.get("lesson") or {}
    trigger = block.get("trigger") or {}
    problems = []
    if not (trigger.get("paths") or trigger.get("capability") or trigger.get("reason_classes")):
        problems.append("no trigger")
    for field in ("rule", "reason"):
        if not str(block.get(field) or "").strip():
            problems.append(f"no {field}")
    if not block.get("cites"):
        problems.append("no citation")
    return problems


# --------------------------------------------------------------------------- the drive


def wait_for_lessons(p, jobs_fired_after):
    """Wait for the retrospective and the send-back deriver to have fired and the challenger to have
    judged what they wrote. Returns the lessons last read."""
    poll(lambda: len(firings(p, RETRO)) > jobs_fired_after, LESSON_WAIT)
    poll(lambda: all_lessons(p)[0] == 200 and all_lessons(p)[1], LESSON_WAIT)
    time.sleep(SETTLE)
    # The challenger has judged every lesson once none is left without a verdict.
    poll(lambda: all_lessons(p)[0] != 200 or not [
        r for r in all_lessons(p)[1]
        if (r.get("lesson") or {}).get("state") == "candidate"
        and not (r.get("lesson") or {}).get("challenge")], LESSON_WAIT)
    return all_lessons(p)


def drive(p):
    code, haiku = p.runner("Haiku", "claude", HAIKU)
    setup(code in (200, 201), f"a Haiku runner ({code} {str(haiku)[:200]})")
    code, codex = p.runner("Codex", "codex", CODEX_MODEL)
    if code not in (200, 201):
        raise CannotSatisfy(f"no second model family: a Codex runner on {CODEX_MODEL} was refused "
                            f"({code} {str(codex)[:300]}); the challenger needs a non-Claude family")
    for name in (BUILDER, CHECKER):
        code, out = api("POST", f"{p.base}/agents", {"name": name, "runner_id": haiku["id"]})
        setup(code in (200, 201), f"agent {name} ({code} {str(out)[:200]})")
    # Not fatal: on today's code the two lesson jobs do not exist, and the drive goes on to show it.
    for job, runner, model in ((RETRO, haiku, HAIKU), (DERIVER, haiku, HAIKU),
                               (CHALLENGER, codex, CODEX_MODEL)):
        code, out = api("PATCH", f"{p.base}/manager/jobs/{job}",
                        {"enabled": True, "runner_id": runner["id"], "model": model})
        print(f"{'ok  ' if code == 200 else 'note'} setup: job {job} on {model}: "
              f"{code} {'' if code == 200 else str(out)[:200]}", flush=True)
    p.hold(CHECKER)

    # Build 1.
    before_facts, _ = facts_and_retro_sources(p)
    build1, task1 = p.build("Split items", "items", "items")
    code, rows = wait_for_lessons(p, 0)
    say(f"after build 1: lessons route {code}; {len(rows) if code == 200 else rows}")
    problems = []
    if code != 200:
        problems.append(f"GET /vault/lessons answered {code}: {rows} (no `lesson` type)")
    else:
        if not rows:
            problems.append("no lesson entries exist after build 1")
        if [r for r in rows if (r.get("lesson") or {}).get("state") == "promoted"]:
            problems.append("a lesson is promoted after one fixed send-back and no failed check")
        for r in rows:
            for bad in shape_problems(r):
                problems.append(f"{r.get('id')}: {bad}")
    record("first-build-candidates", not problems, "; ".join(problems[:4]) or f"{len(rows)} lessons")
    facts, retro = facts_and_retro_sources(p)
    new_facts = facts - before_facts
    problems = []
    if new_facts:
        problems.append(f"{len(new_facts)} new distilled fact(s)")
    if retro:
        problems.append(f"'Build retrospective of' document source(s) written: {retro}")
    record("no-distilled-facts", not problems, "; ".join(problems) or "no new fact, no retro source")

    # The deliberately uncited candidate, then the challenger.
    uncited = seed_uncited(p)
    if uncited:
        challenge_uncited(p, uncited)
    # Build 2: the same mistake again, in another document.
    build2, task2 = p.build("Split tags", "tags", "tags")
    code, rows = wait_for_lessons(p, 1)
    say(f"after build 2: lessons route {code}; {len(rows) if code == 200 else rows}")
    promoted = []
    if code == 200:
        for r in rows:
            block = r.get("lesson") or {}
            builds = {x.get("build") for x in block.get("repeats") or []}
            if block.get("state") == "promoted" and len(builds) >= 2:
                promoted.append(r)
    problems = []
    if code != 200:
        problems.append(f"GET /vault/lessons answered {code}: {rows}")
    elif not promoted:
        seen = [((r.get("lesson") or {}).get("state"), len((r.get("lesson") or {}).get("repeats") or []))
                for r in rows]
        problems.append(f"no lesson is promoted with two builds recorded; (state, repeats): {seen}")
    elif not [r for r in promoted if {build1, build2} <= {x.get("build") for x in
                                                           r["lesson"].get("repeats") or []}]:
        problems.append(f"no promoted lesson records both builds {build1} and {build2}")
    record("second-build-promoted", not problems, "; ".join(problems) or promoted[0].get("id", ""))

    problems = []
    row = None
    if code == 200 and uncited:
        row = next((r for r in rows if r.get("id") == uncited), None)
    if not uncited:
        problems.append("the uncited candidate could not be stored (the vault takes no `lesson`)")
    elif row is None:
        problems.append(f"the uncited candidate {uncited} is not listed by the lessons route")
    else:
        block = row.get("lesson") or {}
        reason = ((block.get("closed") or {}).get("reason")
                  or (block.get("challenge") or {}).get("reason"))
        if block.get("state") != "rejected":
            problems.append(f"the uncited candidate is {block.get('state')!r}, not rejected")
        elif not str(reason or "").strip():
            problems.append("it is rejected with no reason")
    record("uncited-rejected", not problems, "; ".join(problems) or "rejected with a reason")

    problems = []
    hits_codes = []
    for query in ("empty input split", "unicorn rainbows"):
        hits_codes.append((query, agent_search(p, query)))
    ids = {i for _, (c, got) in hits_codes if c == 200 for i in got}
    if any(c != 200 for _, (c, _) in hits_codes):
        problems.append(f"vault_search failed: {hits_codes}")
    else:
        if promoted and promoted[0]["id"] not in ids:
            problems.append("vault_search with no state does not return the promoted lesson")
        if not promoted:
            problems.append("there is no promoted lesson to find")
        if uncited and uncited in ids:
            problems.append("vault_search with no state returns the rejected lesson")
        c, got = agent_search(p, "unicorn rainbows", state="rejected")
        if c != 200 or not uncited or uncited not in got:
            problems.append(f"vault_search state=rejected does not return it ({c} {got})")
    record("search-defaults", not problems, "; ".join(problems) or "promoted found, rejected hidden")


def seed_uncited(p):
    """A candidate whose one citation names no record, written straight into the project's vault."""
    code, settings = api("GET", f"{p.base}/vault/settings")
    if code != 200:
        say(f"vault settings: {code}")
        return None
    sys.path.insert(0, str(REPO / "hub"))
    try:
        from hub import vault

        entry = vault.add_source(
            p.root, pathlib.Path(settings["effective_private_location"]),
            name="Pin the unicorn version", type="lesson", visibility="tracked",
            content=f"{UNCITED_RULE}\n\nBecause rainbows drift.\n",
            made_by={"operator": True},
            lesson={
                "state": "candidate",
                "trigger": {"paths": ["unicorn.py"], "capability": None, "reason_classes": []},
                "rule": UNCITED_RULE, "reason": "Because rainbows drift.", "example": None,
                "cites": ["tt-no-such-record"],
                "origin": {"kind": "retrospective", "build": None, "task": None,
                           "transition": None, "source": None},
                "repeats": [], "challenge": None, "closed": None,
                "last_validated": time.strftime("%Y-%m-%d"),
            },
        )
        return entry["id"]
    except Exception as exc:  # noqa: BLE001 -- today's vault has no `lesson`: a finding, not a crash
        say(f"the uncited candidate was not stored: {exc!r}"[:300])
        return None


def challenge_uncited(p, lesson_id):
    """Challenge the seeded candidate as its writer would have: `add_source` fires no challenger and
    the job has no run route, so run `lesson_challenger.challenge` here, on the Hub's database."""
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB.as_posix()}"
    sys.path.insert(0, str(REPO / "hub"))
    try:
        import asyncio

        from hub import lesson_challenger

        say(f"challenged {lesson_id}: "
            f"{asyncio.run(lesson_challenger.challenge(p.id, lesson_id, trigger='drive'))}"[:300])
    except Exception as exc:  # noqa: BLE001 -- the check below reports what became of it
        say(f"the uncited candidate was not challenged: {exc!r}"[:300])


def baseline():
    print("\nBASELINE (the drive_baseline shape)", flush=True)
    for key in KEYS:
        reached, failed, detail = checks.get(key, (False, False, "not reached"))
        print(f"check {key}: reached={'yes' if reached else 'no'} "
              f"failed_at_assertion={'yes' if failed else 'no'} -- {detail}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--keep", action="store_true", help="leave the throwaway project")
    args = parser.parse_args()
    try:
        preflight()
    except CannotSatisfy as exc:
        print(f"CANNOT SATISFY: {exc}", flush=True)
        return 3
    project = None
    try:
        project = Project()
        drive(project)
    except CannotSatisfy as exc:
        print(f"CANNOT SATISFY: {exc}", flush=True)
        return 3
    except Stop as exc:
        print(f"STOPPED in setup: {exc}", flush=True)
    finally:
        if project is not None:
            project.stop(args.keep)
    baseline()
    failed = [k for k, (_, f, _) in checks.items() if f]
    print(("FAILED: " + ", ".join(failed)) if failed or len(checks) < len(KEYS) else "ALL PASS")
    return 1 if failed or len(checks) < len(KEYS) else 0


if __name__ == "__main__":
    sys.exit(main())
