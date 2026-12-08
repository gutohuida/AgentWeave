"""Acceptance drive for `the-pre-mortem-is-grounded-in-this-project-s-past-failures`
(spdoc-c7395bc9970c), task PMGTP-1, 2026-12-08. Written before the build, failing on today's code.

Criterion drive-history-cited-and-came-true (FR-12, with FR-1, FR-3, FR-4, FR-7, FR-8 and FR-10 on
the way). Its stages, each sampled every 5 s:

  1. seed       A past document ("Past limit") is built; its one task declares hub/hub/x.py and the
                operator sends it back with reason class defect and fault side work. Its transition
                id is the one the build pass must cite. Deterministic, no agent turn.
  2. req-pass   A new small document ("Raise the limit") is saved with its requirements and criteria
                and moved to its tasks step: one pre-mortem firing with `pass` "requirements" is
                written (stage budget at least 20 s).
  3. build-pass The document is saved with a task declaring hub/hub/x.py: one firing with `pass`
                "build" is written, holding a finding with `from_history` true whose cites name the
                seeded transition id (at least 20 s).
  4. review     The document is approved and built (its flow fires once a year: nothing races). The
                drive is its builder: it commits to the task's branch a change that repeats the past
                failure (x.py moved, y.py's caller left behind) and completes the task as Builder. A
                real Haiku review run by Reviewer, briefed with the findings, sends it back (at least
                30 s).
  5. recorded   The send-back carries a `pre_mortem_finding_named` event (Contract) with answer
                "named" naming a firing and finding of this document (at least 10 s).
  6. came-true  The dashboard share query (`SHARE_QUERY`, the shape FR-10's dashboard reads) counts
                that named finding as came true.
  7. dashboard  FR-10's came-true dashboard (`DASHBOARD`) is saved on the drive's project and run:
                every panel answers rows with no error, and the share panel breaks down by pass,
                prompt version and from_history (criterion dashboard-panels-run).

The Contract this is written against (design, "Contract"): the firing's `extra` gains `pass`
("requirements" | "build"), listed by GET /manager/jobs/pre-mortem/pre-mortems; a finding gains
`from_history`; history cites are lesson ids and transition ids; the reviewer's answer is an
EventLog row `pre_mortem_finding_named` with data {task_id, transition_id, document, firing,
finding, answer: "named"|"none"}. A send-back with no such row reads as not answered.

The Hub. :8020 by default, never :8000 (the operator's) or :8010 (the trial Hub, another run tests
there). When the port does not answer, a fresh Hub is started from this checkout's hub/ on its own
database under ~/.agentweave/hub/profiles/drive<PORT>/<stamp>/ and stopped at the end. When it
answers, it is reused only with --reuse and its key and database named (AW_DRIVE_KEY, AW_DRIVE_DB):
the drive writes seeded runs into that database to hold the profiles that must not start a turn;
otherwise it is refused, because it may run another checkout's code (F1121).

The project is a throwaway git repository under ~/.agentweave/hub/pre-mortem-history-drive/<stamp>/
with one Haiku runner and three profiles: Builder and PastChecker, held busy by seeded running runs
for the whole drive (no real turn of theirs is under test, lesson src-1aaff42ac825), and Reviewer,
the real Haiku reviewer. Real model calls: two pre-mortems and one review run; 6-15 minutes.

At the end it prints one `stage <name>: reached=<yes|no> after=<s>` line per stage and one
`check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>` line per criterion (the
drive_baseline evidence shape, lesson src-110beebe3ed4), and exits 1 on any failure.

    py -3.11 scripts/drive/d1208_pre_mortem_history.py               # :8020
    py -3.11 scripts/drive/d1208_pre_mortem_history.py --port 8021
    py -3.11 scripts/drive/d1208_pre_mortem_history.py --keep-hub    # leave it up for Dashboards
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
JOB = "pre-mortem"
BUILDER, PAST_CHECKER, REVIEWER = "Builder", "PastChecker", "Reviewer"
PAST_DOC = "spec/changes/past-limit/spec.json"
NEW_DOC = "spec/changes/raise-the-limit/spec.json"
FILE = "hub/hub/x.py"
CALLER = "hub/hub/y.py"
KEY_CRITERION = "drive-history-cited-and-came-true"
YEARLY = "0 0 1 1 *"
PAST_REASON = (
    "VALUE in hub/hub/x.py was raised but hub/hub/y.py still hard-codes the old limit, so limit() "
    "and VALUE disagree and the caller broke. Update every reader of VALUE, not only x.py."
)
# The stages and their wait budgets in seconds: the criterion's floors (20, 20, 30, 10), widened to
# what a Haiku pre-mortem and a Haiku review take on this machine.
STAGES = {"req-pass": 6 * 60, "build-pass": 6 * 60, "review": 15 * 60, "recorded": 60}
EVERY = 5
TERMINAL = ("completed", "failed", "cancelled", "canceled", "error", "timed_out", "stopped")

# FR-10's share query, the shape the came-true dashboard reads: each finding of each written
# pre-mortem firing, with its pass, prompt version and history mark, and whether at least one
# send-back named it. A firing recorded before the change has no pass and reads as requirements.
SHARE_QUERY = """
with findings as (
  select e.id as firing,
         coalesce(json_extract(e.data, '$.pass'), 'requirements') as pass,
         json_extract(e.data, '$.prompt_version') as prompt_version,
         cast(j.key as integer) + 1 as finding,
         coalesce(json_extract(j.value, '$.from_history'), 0) as from_history
  from event_logs e, json_each(e.data, '$.findings') j
  where e.event_type = 'manager_job_fired'
    and json_extract(e.data, '$.job') = 'pre-mortem'
    and json_extract(e.data, '$.outcome') = 'written'
)
select f.firing, f.finding, f.pass, f.prompt_version, f.from_history,
       exists(select 1 from event_logs n
              where n.event_type = 'pre_mortem_finding_named'
                and json_extract(n.data, '$.answer') = 'named'
                and json_extract(n.data, '$.firing') = f.firing
                and json_extract(n.data, '$.finding') = f.finding) as came_true
from findings f
order by f.firing, f.finding
"""

# FR-10's saved dashboard. Each query was first run on the trial project with run_dashboard_query.
# A send-back counts for a document once that document has a written firing with findings: before
# it there was nothing for the reviewer to name.
_FINDINGS = """
  select e.id as firing, coalesce(json_extract(e.data, '$.pass'), 'requirements') as pass,
         coalesce(json_extract(e.data, '$.prompt_version'), '(none)') as prompt_version,
         cast(j.key as integer) + 1 as finding,
         case when json_extract(j.value, '$.from_history') then 'yes' else 'no' end as from_history
  from event_logs e, json_each(e.data, '$.findings') j
  where e.event_type = 'manager_job_fired' and json_extract(e.data, '$.job') = 'pre-mortem'
    and json_extract(e.data, '$.outcome') = 'written'"""
_CAME_TRUE = """exists(select 1 from event_logs n where n.event_type = 'pre_mortem_finding_named'
    and json_extract(n.data, '$.answer') = 'named' and json_extract(n.data, '$.firing') = f.firing
    and json_extract(n.data, '$.finding') = f.finding)"""
DASHBOARD = {
    "name": "Pre-mortem findings that came true",
    "description": (
        "Which pre-mortem findings came true: a finding came true when a reviewer's send-back named "
        "it. The share by pass, prompt version and whether the finding was drawn from this project's "
        "history, and how often reviewers answered when sending back work on a document with findings."
    ),
    "panels": [
        {"title": "Findings that came true", "kind": "number", "query": f"""
with findings as ({_FINDINGS})
select round(100.0 * coalesce(sum({_CAME_TRUE}), 0) / max(count(*), 1), 1)
       as "Findings that came true (%)"
from findings f"""},
        {"title": "Came true by pass, prompt version and history mark", "kind": "table", "query": f"""
with findings as ({_FINDINGS}),
scored as (select f.*, {_CAME_TRUE} as came_true from findings f)
select pass as "Pass", prompt_version as "Prompt version", from_history as "From history",
       count(*) as "Findings", sum(came_true) as "Came true",
       round(100.0 * sum(came_true) / count(*), 1) as "Came true (%)"
from scored group by 1, 2, 3 order by 1 desc, 2, 3"""},
        {"title": "Send-backs on documents with findings, by the reviewer's answer", "kind": "bar",
         "query": """
with answers(answer, label, ord) as (
  values ('named', 'Named a finding', 1), ('none', 'Named none', 2), ('', 'Not answered', 3)),
fired as (
  select json_extract(e.data, '$.subject.document') as document, min(e.timestamp) as first_written
  from event_logs e
  where e.event_type = 'manager_job_fired' and json_extract(e.data, '$.job') = 'pre-mortem'
    and json_extract(e.data, '$.outcome') = 'written' and json_array_length(e.data, '$.findings') > 0
  group by 1),
backs as (
  select s.id, coalesce((select json_extract(n.data, '$.answer') from event_logs n
                         where n.event_type = 'pre_mortem_finding_named'
                           and json_extract(n.data, '$.transition_id') = s.id limit 1), '') as answer
  from task_transitions s join tasks t on t.id = s.task_id
  join fired f on f.document = t.spec_document_id
  where s.to_status = 'revision_needed' and s.created_at >= f.first_written)
select a.label as "Reviewer's answer", count(b.id) as "Send-backs"
from answers a left join backs b on b.answer = a.answer group by a.label order by a.ord"""},
        {"title": "The findings that came true", "kind": "table", "query": """
with named as (
  select json_extract(n.data, '$.firing') as firing, json_extract(n.data, '$.finding') as finding,
         count(*) as times
  from event_logs n
  where n.event_type = 'pre_mortem_finding_named' and json_extract(n.data, '$.answer') = 'named'
  group by 1, 2)
select coalesce(d.title, json_extract(e.data, '$.subject.document')) as "Document",
       coalesce(json_extract(e.data, '$.pass'), 'requirements') as "Pass",
       named.finding as "Finding",
       case when json_extract(e.data, '$.findings[' || (named.finding - 1) || '].from_history')
            then 'yes' else 'no' end as "From history",
       json_extract(e.data, '$.findings[' || (named.finding - 1) || '].story') as "Story",
       named.times as "Send-backs naming it"
from named join event_logs e on e.id = named.firing
left join spec_documents d on d.id = json_extract(e.data, '$.subject.document')
order by e.timestamp desc, named.finding"""},
    ],
}

HUB = ""
KEY = ""
DB = pathlib.Path()
ARTEFACTS = pathlib.Path()
results = []
stages = {}  # name -> {"reached": bool, "after": float}
criteria = {}  # key -> {"reached": bool, "failed_at_assertion": bool, "detail": str}


class StopError(Exception):
    """A failed check the rest of the drive depends on."""


def check(name, ok, detail="", fatal=False):
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f" -- {detail}" if detail else ""), flush=True)
    if not ok and fatal:
        raise StopError(name)
    return bool(ok)


def criterion(ok, detail):
    """The criterion's own assertion. The first failing one is the one reported."""
    row = criteria.setdefault(KEY_CRITERION, {"reached": True, "failed_at_assertion": False, "detail": ""})
    row["reached"] = True
    if not ok and not row["failed_at_assertion"]:
        row["failed_at_assertion"] = True
        row["detail"] = detail
    elif ok and not row["failed_at_assertion"]:
        row["detail"] = detail
    return check(f"{KEY_CRITERION}: {detail}", ok)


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
        return con.execute(sql, args).fetchall()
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
    delivered to it, and the run's credential lets the drive act as it. Ids start `run-d1208-`."""
    token = "aw_run_" + secrets.token_urlsafe(24)
    run_id = "run-d1208-" + secrets.token_hex(4)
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


# -- documents ------------------------------------------------------------------------------------

def past_payload():
    return {
        "schema_version": 1, "kind": "change-spec", "title": "Past limit",
        "summary": "The service's limit is configurable in one place.",
        "problem": "The limit is hard-coded.",
        "scope": {"in_scope": ["hub/hub/x.py"], "non_goals": ["Anything else"]},
        "requirements": [{"key": "limit-in-x", "modal": "MUST",
                          "statement": "The limit MUST be read from VALUE in hub/hub/x.py."}],
        "acceptance_criteria": [{
            "key": "limit-read", "requirement": "limit-in-x", "given": "the repository",
            "when": "limit() is called", "then": "it returns x.VALUE",
            "how_to_check": "py -c \"import hub.hub.y as y, hub.hub.x as x; assert y.limit() == x.VALUE\"",
            "checked_by": "agent"}],
        "tasks": [{"key": "t1", "title": "Read the limit from x.py",
                   "description": "Make the limit come from VALUE in hub/hub/x.py.",
                   "requirements": ["limit-in-x"], "files": [FILE],
                   "builder": BUILDER, "reviewer": PAST_CHECKER}],
        "delivery": {"mode": "flow", "agent": BUILDER, "checker": PAST_CHECKER,
                     "stop_when_queue_empties": True, "cron": YEARLY,
                     "reasons": {"mode": "The drive.", "agent": "The drive."}},
    }


def new_payload(with_tasks):
    payload = {
        "schema_version": 1, "kind": "change-spec", "title": "Raise the limit",
        "summary": "The service's limit goes from 1 to 2.",
        "problem": "One request at a time is too few; the limit must be 2.",
        "scope": {"in_scope": ["hub/hub/x.py", "hub/hub/y.py"], "non_goals": ["Making it configurable"]},
        "requirements": [{"key": "limit-two", "modal": "MUST",
                          "statement": "The limit MUST be 2: VALUE in hub/hub/x.py is 2 and limit() in "
                                       "hub/hub/y.py returns 2."}],
        "acceptance_criteria": [{
            "key": "limit-is-two", "requirement": "limit-two", "given": "the repository",
            "when": "VALUE and limit() are read",
            "then": "VALUE in hub/hub/x.py is 2 and limit() in hub/hub/y.py returns 2",
            "how_to_check": "read hub/hub/x.py and hub/hub/y.py", "checked_by": "agent"}],
    }
    if with_tasks:
        payload["tasks"] = [{"key": "t1", "title": "Raise VALUE to 2",
                             "description": ("Raise the limit to 2. The requirement limit-two and its "
                                             "criterion limit-is-two say what must hold."),
                             "requirements": ["limit-two"], "files": [FILE],
                             "builder": BUILDER, "reviewer": REVIEWER}]
        payload["delivery"] = {"mode": "flow", "agent": BUILDER, "checker": REVIEWER,
                               "stop_when_queue_empties": True, "cron": YEARLY,
                               "reasons": {"mode": "The drive.", "agent": "The drive."}}
    return payload


def document(base, path):
    _, listed = api("GET", f"{base}/project/documents")
    docs = listed.get("documents", []) if isinstance(listed, dict) else []
    return next((d for d in docs if d.get("path") == path), {})


def save(base, path, payload, label):
    code, out = api("PUT", f"{base}/project/documents/{path}/content", {"document": payload})
    check(f"{label}: {path} saved", code == 200, f"{code} {short(out, 600)}", fatal=True)
    return out


def approve_and_build(base, pid, path, checker, label, key, criterion_key):
    """Confirms the criterion as Builder, approves as the operator and builds."""
    code, out = api("POST", "/agent-actions/spec/documents/confirm-criteria",
                    {"path": path, "confirmations": [{"criterion": criterion_key, "kind": "new"}]}, key=key)
    check(f"{label}: {path}'s criterion {criterion_key} confirmed", code == 200, f"{code} {short(out)}",
          fatal=True)
    _, read = api("GET", f"{base}/project/spec?path={q(path)}")
    code, out = api("POST", f"{base}/project/documents/phase?path={q(path)}&to=approved",
                    {"reason": "the drive", "approve_anyway": True,
                     "content_version": (read or {}).get("content_version")})
    check(f"{label}: {path} approved", code == 200, f"{code} {short(out, 600)}", fatal=True)
    code, out = api("POST", f"{base}/project/documents/build?path={q(path)}",
                    {"driver": "flow", "level": "reviewed", "builder": BUILDER,
                     "checker": checker, "landing": "main"})
    check(f"{label}: {path} built (its flow fires once a year)", code == 200, f"{code} {short(out, 600)}",
          fatal=True)
    rows = ro("select t.id, t.spec_task_key, t.declared_files from tasks t join spec_documents s "
              "on t.spec_document_id = s.id where s.project_id = ? and s.path = ?", (pid, path))
    check(f"{label}: its task exists, declaring {FILE}",
          len(rows) == 1 and FILE in str(rows[0][2]), str(rows), fatal=True)
    return rows[0][0]


def move(base, task, status, label, key=None, **extra):
    path = f"/agent-actions/tasks/{task}" if key else f"{base}/tasks/{task}"
    code, out = api("PATCH", path, {"status": status, **extra}, key=key)
    check(f"{label}: {task} -> {status}", code == 200, f"{code} {short(out, 400)}", fatal=True)
    return out


def walk_to_completed(base, task, label, key=None):
    """pending/assigned -> in_progress -> completed, by the operator or, with *key*, as Builder."""
    _, now = api("GET", f"{base}/tasks/{task}")
    if (now or {}).get("status") in ("pending", "assigned"):
        move(base, task, "in_progress", label, key)
    move(base, task, "completed", label, key)


def pre_mortems(base, path):
    code, out = api("GET", f"{base}/manager/jobs/{JOB}/pre-mortems?path={q(path)}")
    if code == 200 and isinstance(out, dict) and isinstance(out.get("pre_mortems"), list):
        return out["pre_mortems"]
    return []


def written(rows, pass_=None):
    """The written firings of *rows*, of one pass when *pass_* is named."""
    return [r for r in rows if r.get("outcome") == "written" and (pass_ is None or r.get("pass") == pass_)]


def finished(rows):
    """The firings of *rows* that ended, whatever their outcome: the stage is the firing arriving."""
    return [r for r in rows if r.get("outcome")]


def passes(rows):
    return [(r.get("outcome"), r.get("pass", "<no pass field>"), r.get("id")) for r in rows]


def query(base, sql):
    code, out = api("POST", f"{base}/dashboards/query", {"sql": sql})
    return (out.get("columns"), out.get("rows")) if code == 200 and isinstance(out, dict) else (None, f"{code} {out}")


# -- the drive ------------------------------------------------------------------------------------

def setup(state):
    root = pathlib.Path.home() / ".agentweave" / "hub" / "pre-mortem-history-drive" / STAMP / "proj"
    (root / "hub" / "hub").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / ".gitignore").write_text(".agentweave/\n", encoding="utf-8")
    (root / "README.md").write_text("A service with a limit.\n", encoding="utf-8")
    (root / FILE).write_text("VALUE = 1\n", encoding="utf-8")
    (root / CALLER).write_text("def limit():\n    return 1  # the same limit as x.VALUE\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "seed")
    code, project = api("POST", "/projects/open", {"path": str(root), "name": f"d1208-{STAMP}"})
    check("setup: the throwaway project opens", code in (200, 201), f"{code} {project}", fatal=True)
    pid = project["id"]
    base = f"/projects/{pid}"
    api("PATCH", base, {"main_branch": "main"})
    code, runner = api("POST", f"{base}/runners", {"name": "Haiku", "cli": "claude", "model": HAIKU})
    check("setup: a Haiku runner", code in (200, 201), f"{code} {runner}", fatal=True)
    for agent in (BUILDER, PAST_CHECKER, REVIEWER):
        code, out = api("POST", f"{base}/agents", {"name": agent, "runner_id": runner["id"]})
        check(f"setup: profile {agent} on the Haiku runner", code in (200, 201), f"{code} {out}", fatal=True)
    # Neither must start a real turn: Builder's work is the drive's commit, PastChecker never reviews.
    state["held"] = {agent: hold(pid, agent) for agent in (BUILDER, PAST_CHECKER)}
    state.update(pid=pid, base=base, root=root, runner=runner["id"])
    print(f"project {pid} at {root}", flush=True)


def step_seed(state):
    base, pid = state["base"], state["pid"]
    code, out = api("POST", f"{base}/project/documents",
                    {"title": "Past limit", "kind": "change-spec", "path": PAST_DOC})
    check(f"seed: {PAST_DOC} created", code == 201, f"{code} {short(out)}", fatal=True)
    save(base, PAST_DOC, past_payload(), "seed")
    task = approve_and_build(base, pid, PAST_DOC, PAST_CHECKER, "seed", state["held"][BUILDER][1],
                             "limit-read")
    walk_to_completed(base, task, "seed")
    move(base, task, "revision_needed", "seed", reason_class="defect", fault_side="work", notes=PAST_REASON)
    _, history = api("GET", f"{base}/tasks/{task}/transitions")
    backs = [t for t in (history or {}).get("transitions", []) if t.get("to_status") == "revision_needed"]
    save_artefact("past_transitions.json", history)
    check("seed: the past task's send-back is recorded with fault side work",
          len(backs) == 1 and "work" in json.dumps(backs[0], default=str), short(backs, 600), fatal=True)
    state["past_task"], state["transition"] = task, backs[0]["id"]
    print(f"  past task {task}, send-back transition {state['transition']}", flush=True)
    # The pre-mortem job goes on only now, so the past document never had one.
    code, out = api("PATCH", f"{base}/manager/jobs/{JOB}",
                    {"enabled": True, "runner_id": state["runner"], "model": HAIKU, "mode": "automatic"})
    check("seed: the pre-mortem job is on, automatic, on the Haiku runner",
          code == 200 and isinstance(out, dict) and out.get("enabled") is True, f"{code} {short(out)}",
          fatal=True)


def step_req_pass(state):
    base = state["base"]
    code, out = api("POST", f"{base}/project/documents",
                    {"title": "Raise the limit", "kind": "change-spec", "path": NEW_DOC})
    check(f"req-pass: {NEW_DOC} created", code == 201, f"{code} {short(out)}", fatal=True)
    code, out = api("POST", f"{base}/project/documents/journey?path={q(NEW_DOC)}",
                    {"size": "small", "step": "requirements-and-acceptance", "reason": "the drive"})
    check("req-pass: the document is small, at requirements-and-acceptance", code == 200,
          f"{code} {short(out)}", fatal=True)
    save(base, NEW_DOC, new_payload(with_tasks=False), "req-pass")
    if document(base, NEW_DOC).get("step") != "tasks":
        code, out = api("POST", f"{base}/project/documents/journey?path={q(NEW_DOC)}",
                        {"step": "tasks", "reason": "the drive: the criteria are written"})
        check("req-pass: the document moves to its tasks step", code == 200, f"{code} {short(out)}")
    # Saved again at the step, as an author would: no second firing of the pass may follow.
    save(base, NEW_DOC, new_payload(with_tasks=False), "req-pass")
    # The stage is the firing arriving; whether it says its pass is the criterion's assertion.
    reached = stage("req-pass", lambda: finished(pre_mortems(base, NEW_DOC)))
    time.sleep(10)
    rows = pre_mortems(base, NEW_DOC)
    save_artefact("pre_mortems_req_pass.json", rows)
    state["req_firings"] = {r["id"] for r in rows}
    # Written or empty: an empty requirements pass is a completed one (COMPLETED in pre_mortem.py).
    done = [r for r in rows if r.get("outcome") in ("written", "empty")]
    criterion(reached and len(done) == 1 and done[0].get("pass") == "requirements",
              f"req-pass: exactly one completed firing, with pass 'requirements' (listed {passes(rows)})")


def step_build_pass(state):
    base = state["base"]
    save(base, NEW_DOC, new_payload(with_tasks=True), "build-pass")
    save(base, NEW_DOC, new_payload(with_tasks=True), "build-pass")
    fresh = lambda: [r for r in finished(pre_mortems(base, NEW_DOC)) if r["id"] not in state["req_firings"]]  # noqa: E731
    reached = stage("build-pass", fresh)
    time.sleep(10)
    rows = pre_mortems(base, NEW_DOC)
    save_artefact("pre_mortems_build_pass.json", rows)
    builds = written(rows, "build")
    criterion(reached and len(fresh()) == 1 and len(builds) == 1,
              f"build-pass: exactly one more written firing, with pass 'build' (listed {passes(rows)})")
    findings = (builds[0].get("findings") if builds else None) or []
    cited = [i for i, f in enumerate(findings, 1)
             if f.get("from_history") is True and state["transition"] in json.dumps(f.get("cites") or [])]
    marks = [f.get("from_history", "<no from_history>") for f in findings]
    criterion(bool(cited), f"build-pass: a from_history finding cites the seeded transition "
                           f"{state['transition']} (findings' from_history {marks}, citing {cited})")
    state["cited"] = [(builds[0]["id"], n) for n in cited] if builds else []


def step_review(state):
    base, pid, root = state["base"], state["pid"], state["root"]
    task = approve_and_build(base, pid, NEW_DOC, REVIEWER, "review", state["held"][BUILDER][1],
                             "limit-is-two")
    state["task"] = task
    # The drive is the builder: the change repeats the past failure, x.py moved and y.py left behind.
    worktree = root / ".agentweave" / "tasks" / task
    if not worktree.exists():
        git(root, "worktree", "add", "-q", "-b", f"agentweave/task/{task}", str(worktree), "main")
    (worktree / FILE).write_text("VALUE = 2\n", encoding="utf-8")
    git(worktree, "add", FILE)
    git(worktree, "commit", "-q", "-m", "Raise VALUE to 2")
    _, builder_key = state["held"][BUILDER]
    # A review is given the commit its evidence names: Builder records it from the task's checkout.
    code, out = api("POST", "/agent-actions/spec/evidence", {
        "identifier": "FR-1", "document": NEW_DOC, "task_id": task, "kind": "test_result",
        "summary": "VALUE in hub/hub/x.py is 2.", "locator": FILE, "covers": "full",
        "command": "cat hub/hub/x.py", "output": "VALUE = 2"}, key=builder_key)
    footprint = (out or {}).get("footprint") if isinstance(out, dict) else None
    check("review: Builder's evidence names the task's commit", code in (200, 201) and bool(footprint),
          f"{code} {short(out, 400)}", fatal=True)
    walk_to_completed(base, task, "review", key=builder_key)
    # Finished work goes to its checker when the flow fires, but a flow whose default agent is busy
    # (Builder is held) refuses to fire. Naming the checker is the operator's remedy for that, and
    # it hands the finished work to Reviewer for review now.
    code, out = api("POST", f"{base}/tasks/{task}/checker", {"agent": REVIEWER})
    next_turn = (out or {}).get("next_turn") if isinstance(out, dict) else None
    check(f"review: {REVIEWER} is named the checker and its review turn is queued",
          code == 200 and "queued" in str(next_turn) and "not queued" not in str(next_turn),
          f"{code} next_turn {next_turn!r} {'' if code == 200 else short(out, 400)}", fatal=True)

    def reviewer_runs():
        return ro("select id, status from runs where project_id = ? and agent = ?", (pid, REVIEWER))

    def sent_back():
        _, history = api("GET", f"{base}/tasks/{task}/transitions")
        rows = (history or {}).get("transitions", [])
        state["review_backs"] = [t for t in rows if t.get("to_status") == "revision_needed"]
        state["review_end"] = [t for t in rows if t.get("to_status") in ("approved", "rejected")]
        return state["review_backs"] or state["review_end"]

    stage("review", sent_back)
    runs = reviewer_runs()
    save_artefact("review_transitions.json", api("GET", f"{base}/tasks/{task}/transitions")[1])
    check("review: a real review run by Reviewer started", bool(runs), str(runs))
    check("review: Reviewer sent the task back (it repeats the past failure)",
          bool(state["review_backs"]), f"backs {short(state['review_backs'])}, ended "
                                       f"{short(state['review_end'])}", fatal=True)


def step_recorded(state):
    base, task = state["base"], state["task"]
    transition = state["review_backs"][0]["id"]
    sql = ("select json_extract(data, '$.firing'), json_extract(data, '$.finding'), "
           "json_extract(data, '$.answer'), json_extract(data, '$.transition_id') from event_logs "
           f"where event_type = 'pre_mortem_finding_named' and json_extract(data, '$.task_id') = '{task}'")

    def named_rows():
        rows = query(base, sql)[1]
        return isinstance(rows, list) and rows

    reached = stage("recorded", named_rows)
    _, rows = query(base, sql)
    save_artefact("finding_named.json", rows)
    criterion(reached and isinstance(rows, list) and any(r[3] == transition for r in rows),
              f"recorded: the reviewer's send-back {transition} records a pre_mortem_finding_named "
              f"answer (rows {short(rows)})")
    named = [(r[0], r[1]) for r in rows if r[2] == "named"] if isinstance(rows, list) else []
    criterion(bool(named), f"recorded: the answer names a finding (named {named}, from_history cited "
                           f"{state.get('cited')})")
    state["named"] = named


def step_came_true(state):
    columns, rows = query(state["base"], SHARE_QUERY)
    save_artefact("share_query.json", {"columns": columns, "rows": rows})
    check("came-true: the share query runs", columns is not None, short(rows))
    if columns is None:
        criterion(False, f"came-true: the dashboard share query failed ({short(rows)})")
        return
    index = {c: i for i, c in enumerate(columns)}
    true = {(r[index["firing"]], r[index["finding"]]) for r in rows if r[index["came_true"]]}
    named = set(state.get("named") or [])
    criterion(bool(named) and named <= true,
              f"came-true: the share query counts the named finding as came true "
              f"(named {sorted(named)}, came true {sorted(true)}, {len(rows)} findings)")


def step_dashboard(state):
    """FR-10: the came-true dashboard is saved on the drive's project and every panel answers rows."""
    base, key = state["base"], "dashboard-panels-run"
    code, out = api("POST", f"{base}/dashboards", DASHBOARD)
    check("dashboard: the came-true dashboard is saved", code == 201, f"{code} {short(out, 400)}", fatal=True)
    state["dashboard"] = out["id"]
    code, run = api("GET", f"{base}/dashboards/{out['id']}/run")
    save_artefact("dashboard_run.json", run)
    panels = (run or {}).get("panels", []) if code == 200 and isinstance(run, dict) else []
    bad = [(p.get("title"), p.get("error") or f"{p.get('row_count')} rows") for p in panels
           if p.get("error") or not p.get("rows")]
    share = next((p for p in panels if p.get("title", "").startswith("Came true by pass")), {})
    breakdown = {"Pass", "Prompt version", "From history"} <= set(share.get("columns") or [])
    ok = code == 200 and len(panels) == len(DASHBOARD["panels"]) and not bad and breakdown
    for panel in panels:
        print(f"  panel {panel.get('title')!r}: {panel.get('columns')} {short(panel.get('rows'), 400)}",
              flush=True)
    detail = (f"{state['dashboard']} run: {len(panels)} panels, empty or failing {bad}, share panel "
              f"columns {share.get('columns')}")
    criteria[key] = {"reached": True, "failed_at_assertion": not ok, "detail": detail}
    check(f"{key}: {detail}", ok)


STEPS = (("seed", step_seed), ("req-pass", step_req_pass), ("build-pass", step_build_pass),
         ("review", step_review), ("recorded", step_recorded), ("came-true", step_came_true),
         ("dashboard", step_dashboard))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8020)
    parser.add_argument("--reuse", action="store_true",
                        help="reuse a Hub already on the port (AW_DRIVE_KEY, AW_DRIVE_DB name it)")
    parser.add_argument("--quick", action="store_true",
                        help="90 s pass budgets, for iterating on the drive itself; not for evidence")
    parser.add_argument("--keep-hub", action="store_true",
                        help="leave the drive's Hub running, so the operator can open the dashboard")
    args = parser.parse_args()
    if args.quick:
        STAGES.update({"req-pass": 90, "build-pass": 90})
    proc = start_hub(args.port, args.reuse)
    state = {}
    try:
        setup(state)
        for name, fn in STEPS:
            print(f"\n== {name} ==", flush=True)
            try:
                fn(state)
            except StopError as stop:
                # A stage that cannot run on what came before is not reached; the steps after it
                # that do not depend on it still run, so the baseline shows each stage's state.
                print(f"  stopped in {name}: {stop}", flush=True)
                if name in ("seed", "review"):
                    raise
    except StopError as stop:
        row = criteria.setdefault(KEY_CRITERION, {"reached": False, "failed_at_assertion": False,
                                                  "detail": f"stopped before the criterion: {stop}"})
        if row["reached"] and not row["failed_at_assertion"]:
            row["detail"] += f"; then stopped: {stop}"
    finally:
        if state.get("held"):
            release([run_id for run_id, _ in state["held"].values()])
        if args.keep_hub and proc is not None:
            print(f"left the drive's Hub running on :{args.port} (pid {proc.pid}, key {KEY}, "
                  f"database {DB}); project {state.get('pid')}, dashboard {state.get('dashboard')}",
                  flush=True)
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
    for key, row in criteria.items():
        print(f"check {key}: reached={'yes' if row['reached'] else 'no'} "
              f"failed_at_assertion={'yes' if row['failed_at_assertion'] else 'no'} -- {row['detail']}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()

# Observed on 981c8c1 (before the build), 2026-12-08, :8020 (artefacts drive8020/20261208-155453):
# 34 passed, 6 failed. The seeded past send-back is recorded with fault side work; the requirements
# pre-mortem fires once in 15 s and is written, but its firing has no `pass` field (the criterion
# fails first there); no second firing comes once the tasks declare hub/hub/x.py (361 s), so no
# finding carries from_history; a real Haiku review run sends the task back in about 20 s, naming
# exactly the seeded failure (y.py left at 1), but no pre_mortem_finding_named row is written, and
# the share query (which runs) counts nothing as came true. One earlier run's requirements pass came
# back `empty`, which the stage now counts as finished. The flow's own firing is refused while its
# default agent (Builder, held) is busy, so the drive names the checker to hand the review out.
#
# Observed after the build (476f4e6 plus PMGTP-6), 2026-12-08, :8020 (artefacts
# drive8020/20261208-181316): 42 passed, 0 failed. Both passes fire once (15 s, 10 s); the build
# pass's one finding is from_history and cites the seeded transition; the Haiku reviewer sends the
# task back in 25 s naming that finding; the share query and the saved dashboard count it as came
# true. The first run after the build failed at `recorded`: a review handed out by naming the
# checker gets no loop briefing, so its turn context had no findings until agents.py renders them.
#
# Observed again on 2074db6 (the build with PMGTP-5, -7 and -8 merged in), 2026-12-08, :8020
# (artefacts drive8020/20261208-184916): 42 passed, 0 failed. Passes in 15 s and 15 s; the review
# send-back in 30 s names the from_history build finding; dashboard dash-40ebb6d13067 runs 4 panels
# with rows, the share panel at requirements 0 of 3 and build 1 of 1 came true.
