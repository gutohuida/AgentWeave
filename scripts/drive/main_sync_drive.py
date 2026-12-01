"""Acceptance drive for `local-and-github-main-stay-in-sync`, criterion `drive-hybrid-stays-one-main`
(FR-2), 2026-11-30.

Written before the build: against a Hub without `main_sync` it fails at the first step that needs
it ("setup: main_sync turned on", the settings route refusing the field), and it passes only when a
direct landing pushes to the remote, a landing built on a remote that moved underneath it is rebuilt
and checked again, and the timed sync brings an operator's commit to the remote. Run it against the
trial Hub (:8010, the trial profile's database), already running on the branch under test, never
:8000:

    py -3.11 scripts/drive/main_sync_drive.py        (about 15 minutes; the wait is part of it)

What it sets up, all under ~/Documents/aw-main-sync-<time> (testbed/ is inside this repository's project, which the Hub refuses to nest): a bare repository `remote.git`, the
project's own checkout `proj/` cloned from it, and a second clone `other/` that stands in for a merged
pull request. The project has `main_sync` on and one check, `sleep60`, that sleeps 60 s (phase
`landing`) so a batch's `checking` window is long and known. Two direct builds (landing `main`) of
one small task each, built by Haiku agents.

Steps, each printed PASS/FAIL (the first FAIL that is `fatal` stops the drive and names the step):
  1. setup: project opens, main_sync on, the check saved, Haiku agents;
  2. build 1 started; the drive polls every 5 s until build 1's batch reads `checking` (fails,
     naming it, if it never does), then commits and pushes one file to the bare main from `other/`;
  3. build 2 started; both builds' tasks land (the first batch is rebuilt on the moved remote and
     checked a second time);
  4. the operator commits one file on `proj/`'s own main; no task is started for 6 minutes;
  5. asserts: both builds landed; the first batch's checks ran twice (two batches for task 1, each
     with a check run, on two bases); no task ever moved to revision_needed; after the wait the
     project's main equals the bare repository's main, and it contains both tasks' work, the outside
     commit and the operator's commit.

`landed-only-after-push` (the push stubbed to fail) is a hub test, not a drive step.
"""

import hashlib
import json
import os
import pathlib
import secrets
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
PORT = int(os.environ.get("AW_DRIVE_PORT") or 8010)
if PORT == 8000:
    sys.exit("never :8000; that is the operator's own Hub")
HUB = f"http://127.0.0.1:{PORT}"
PROFILE = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial"
DB = pathlib.Path(os.environ.get("AW_DRIVE_DB") or PROFILE / "agentweave.db")
STAMP = time.strftime("%H%M%S")
# The Hub refuses a project nested inside another's directory (`project_nested`), and testbed/ sits
# inside this repository's own project, so the scratch lives beside the other drives' projects.
TMP = pathlib.Path(
    os.environ.get("AW_DRIVE_SCRATCH")
    or pathlib.Path.home() / "Documents" / f"aw-main-sync-{STAMP}"
)
BARE, ROOT, OTHER = TMP / "remote.git", TMP / "proj", TMP / "other"
HAIKU = "haiku"
BUILDER, CHECKER = "Builder", "Checker"
WAIT_SECONDS = 6 * 60
SAMPLE = 5
results = []
CHECKS = [
    "setup: main_sync turned on",
    "inject: build 1's batch was seen `checking`",
    "both builds land",
    "no task was started during the wait",
    "the first batch's checks ran twice, once per base",
    "no task moved to revision_needed",
    "the project's main and the bare repository's main are the same commit",
    "the remote's main contains the outside commit",
    "the remote's main contains the operator's commit",
    "the remote's main holds one.txt",
    "the remote's main holds two.txt",
    "the remote's main holds outside.txt",
    "the remote's main holds operator.txt",
]


class DriveStopError(Exception):
    pass


def key():
    return (
        os.environ.get("AW_DRIVE_KEY")
        or (PROFILE / "bootstrap-key.txt").read_text(encoding="utf-8").strip()
    )


def check(name, ok, detail="", fatal=False):
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f" -- {detail}" if detail else ""), flush=True)
    if not ok and fatal:
        raise DriveStopError(name)
    return bool(ok)


def api(method, path, body=None, timeout=120, token=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        HUB + "/api/v1" + path,
        data,
        {"Authorization": "Bearer " + (token or key()), "Content-Type": "application/json"},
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
    except urllib.error.URLError as exc:
        return 0, str(exc)


def git(cwd, *args, rc=True):
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if rc and out.returncode:
        raise RuntimeError(f"git {' '.join(args)} -> {out.returncode}: {out.stderr.strip()}")
    return out.stdout.strip()


def sql(query, *params):
    """A read of the trial Hub's database, read-only."""
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(query, params)]
    finally:
        conn.close()


def poll(fn, secs, every=SAMPLE):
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


_fired = {"at": 0.0}


def fire(base, every=60):
    """Press Run on the project's flows. The flows' cron is yearly, so nothing else starts a turn;
    a firing does nothing when its task is already worked or waiting on a checker."""
    if time.time() - _fired["at"] < every:
        return
    _fired["at"] = time.time()
    code, jobs = api("GET", f"{base}/jobs")
    rows = jobs if isinstance(jobs, list) else (jobs or {}).get("jobs", [])
    for job in rows:
        api("POST", f"{base}/jobs/{job['id']}/run")


def confirm_criteria(pid, doc):
    """The checker's confirmation of the document's criterion, which approval needs. It is an
    agent-plane call, so it runs on a run row seeded for the call's span, as the other drives do."""
    token = "aw_run_" + secrets.token_urlsafe(24)
    run_id = "run-msdrive-" + secrets.token_hex(4)
    now = time.strftime("%Y-%m-%d %H:%M:%S.000000", time.gmtime())
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    try:
        con.execute(
            "insert into runs (id, project_id, agent, status, started_at, initiator, turn_depth, "
            "capability_token_hash) values (?, ?, ?, 'running', ?, 'operator', 0, ?)",
            (run_id, pid, CHECKER, now, hashlib.sha256(token.encode("utf-8")).hexdigest()),
        )
        con.commit()
    finally:
        con.close()
    try:
        return api(
            "POST",
            "/agent-actions/spec/documents/confirm-criteria",
            {"path": doc, "confirmations": [{"criterion": "has-file", "kind": "new"}]},
            token=token,
        )
    finally:
        con = sqlite3.connect(DB.as_posix(), timeout=30)
        con.execute("update runs set status='completed', ended_at=? where id=?", (now, run_id))
        con.commit()
        con.close()


def commit_file(cwd, name, text, message):
    (pathlib.Path(cwd) / name).write_text(text, encoding="utf-8")
    git(cwd, "add", name)
    git(
        cwd,
        "-c",
        "user.email=d@example.invalid",
        "-c",
        "user.name=drive",
        "commit",
        "-q",
        "-m",
        message,
    )


def payload(title, name):
    return {
        "schema_version": 1,
        "kind": "change-spec",
        "title": title,
        "summary": f"Add the file {name}.",
        "problem": "Drive the main sync.",
        "scope": {"in_scope": [name], "non_goals": ["Anything else"]},
        "requirements": [
            {
                "key": "file",
                "modal": "MUST",
                "statement": f"The repository MUST carry {name} holding the word done.",
            }
        ],
        "acceptance_criteria": [
            {
                "key": "has-file",
                "requirement": "file",
                "given": "the repository",
                "when": "it is read",
                "then": f"{name} holds the word done",
                "how_to_check": f"cat {name}",
                "checked_by": "agent",
            }
        ],
        "tasks": [
            {
                "key": "t",
                "title": f"Create {name}",
                "requirements": ["file"],
                "files": [name],
                "description": f"Create the file {name} holding the single word `done` and "
                "commit it. Change nothing else.",
                "builder": BUILDER,
                "reviewer": CHECKER,
            }
        ],
        "delivery": {
            "mode": "flow",
            "agent": BUILDER,
            "builders": [BUILDER],
            "level": "reviewed",
            "stop_when_queue_empties": True,
            "cron": "0 0 1 1 *",
            "reasons": {"mode": "One task.", "agent": "Default."},
        },
    }


class Build:
    """One document, built with direct landing (`main`), its one task."""

    def __init__(self, base, label, name):
        self.base, self.label, self.name = base, label, name
        self.title = f"Main sync drive {label} {STAMP}"
        self.doc = f"spec/changes/main-sync-drive-{label}-{STAMP}/spec.json"
        quoted = urllib.parse.quote(self.doc)
        code, out = api(
            "POST",
            f"{base}/project/documents",
            {"title": self.title, "kind": "change-spec", "path": self.doc},
        )
        check(f"{label}: document created", code == 201, f"{code} {out}", fatal=True)
        code, out = api(
            "PUT",
            f"{base}/project/documents/{self.doc}/content",
            {"document": payload(self.title, name)},
        )
        check(f"{label}: document saves", code == 200, f"{code} {str(out)[:400]}", fatal=True)
        _, read = api("GET", f"{base}/project/spec?path={quoted}")
        version = read.get("content_version") if isinstance(read, dict) else None
        code, out = confirm_criteria(self.pid, self.doc)
        check(f"{label}: criteria confirmed", code == 200, f"{code} {str(out)[:300]}", fatal=True)
        _, read = api("GET", f"{base}/project/spec?path={quoted}")
        version = read.get("content_version") if isinstance(read, dict) else None
        code, out = api(
            "POST",
            f"{base}/project/documents/phase?path={quoted}&to=approved",
            {"reason": "drive", "approve_anyway": True, "content_version": version},
        )
        check(f"{label}: document approved", code == 200, f"{code} {str(out)[:400]}", fatal=True)
        code, out = api(
            "POST",
            f"{base}/project/documents/build?path={quoted}",
            {"driver": "flow", "level": "reviewed", "builders": [BUILDER], "landing": "main"},
        )
        check(f"{label}: direct build started", code == 200, f"{code} {str(out)[:600]}", fatal=True)
        self.build_id = ((out.get("build_outcome") or {}).get("build") or {}).get("id")
        self.task_id = poll(lambda: fire(base, 10) or self.find_task(), 120)
        check(f"{label}: the build carries its task", bool(self.task_id), fatal=True)

    def find_task(self):
        _, tasks = api("GET", f"{self.base}/tasks?limit=200")
        rows = tasks["tasks"] if isinstance(tasks, dict) else tasks
        return next((t["id"] for t in rows if t.get("build_id") == self.build_id), None)

    def status(self):
        return (api("GET", f"{self.base}/tasks/{self.task_id}")[1] or {}).get("status")

    def landing(self):
        _, checks = api("GET", f"{self.base}/tasks/{self.task_id}/checks")
        return (checks or {}).get("landing") or {} if isinstance(checks, dict) else {}

    def batches(self):
        return [
            b
            for b in sql(
                "select * from landing_batches where project_id=? order by created_at", self.pid
            )
            if self.task_id in (b["task_ids"] or "")
        ]

    pid = ""


def drive(state):
    TMP.mkdir(parents=True)
    git(TMP, "init", "-q", "--bare", "-b", "main", str(BARE))
    git(TMP, "clone", "-q", str(BARE), str(ROOT))
    git(ROOT, "checkout", "-q", "-B", "main")
    commit_file(ROOT, "README.md", "main sync drive\n", "drive: first commit")
    git(ROOT, "push", "-q", "origin", "main")
    git(TMP, "clone", "-q", str(BARE), str(OTHER))

    code, project = api("POST", "/projects/open", {"path": str(ROOT), "name": f"mainsync-{STAMP}"})
    check("setup: the project opens", code in (200, 201), f"{code} {project}", fatal=True)
    pid = project["id"]
    base = f"/projects/{pid}"
    Build.pid = pid
    state.update(base=base)
    api("PATCH", base, {"main_branch": "main"})
    code, settings = api("GET", f"{base}/settings")
    settings = settings if isinstance(settings, dict) else {}
    settings.update(
        {
            "allow_agent_jobs": True,
            "main_sync": True,
            "main_branch": "main",
            "checks": [
                {
                    "name": "sleep60",
                    "command": 'py -3.11 -c "import time; time.sleep(60)"',
                    "timeout_seconds": 300,
                    "phase": "landing",
                }
            ],
        }
    )
    code, out = api("PUT", f"{base}/settings", settings)
    accepted = code == 200 and (out or {}).get("main_sync") is True
    check("setup: main_sync turned on", accepted, f"{code} {str(out)[:300]}")
    if not accepted:
        # A Hub from before the build refuses the field. Go on without it so the checks below are
        # reached and fail on their own terms (the baseline); a built Hub never takes this branch.
        settings.pop("main_sync")
        code, out = api("PUT", f"{base}/settings", settings)
        check(
            "setup: the check saved without main_sync",
            code == 200,
            f"{code} {str(out)[:300]}",
            fatal=True,
        )
    code, runner = api(
        "POST", f"{base}/runners", {"name": "Haiku", "cli": "claude", "model": HAIKU}
    )
    check("setup: a Haiku runner", code in (200, 201), f"{code} {runner}", fatal=True)
    for name in (BUILDER, CHECKER):
        code, out = api("POST", f"{base}/agents", {"name": name, "runner_id": runner["id"]})
        check(f"setup: agent {name}", code in (200, 201), f"{code} {out}", fatal=True)

    one = Build(base, "a", "one.txt")
    state["builds"] = [one]
    seen = poll(lambda: fire(base) or any(b["state"] == "checking" for b in one.batches()), 25 * 60)
    check(
        "inject: build 1's batch was seen `checking`",
        seen,
        f"batches {[(b['state'], b['base_sha'][:8]) for b in one.batches()]}",
        fatal=True,
    )
    commit_file(OTHER, "outside.txt", "merged elsewhere\n", "drive: outside commit")
    git(OTHER, "push", "-q", "origin", "main")
    outside = git(OTHER, "rev-parse", "HEAD")
    print(f"injected {outside[:8]} into the bare repository's main")

    two = Build(base, "b", "two.txt")
    state["builds"].append(two)
    both = poll(
        lambda: fire(base)
        or (one.landing().get("state") == "landed" and two.landing().get("state") == "landed"),
        30 * 60,
    )
    check(
        "both builds land",
        both,
        f"{one.landing().get('state')} {two.landing().get('state')}",
        fatal=True,
    )

    commit_file(ROOT, "operator.txt", "operator work\n", "drive: operator commit")
    operator = git(ROOT, "rev-parse", "HEAD")
    started = sql(
        "select count(*) as n from task_transitions where task_id in (?, ?) "
        "and to_status='in_progress'",
        one.task_id,
        two.task_id,
    )[0]["n"]
    print(f"operator commit {operator[:8]}; waiting {WAIT_SECONDS} s with no task start")
    time.sleep(WAIT_SECONDS)
    after = sql(
        "select count(*) as n from task_transitions where task_id in (?, ?) "
        "and to_status='in_progress'",
        one.task_id,
        two.task_id,
    )[0]["n"]
    check("no task was started during the wait", after == started, f"{started} -> {after}")

    first = [b for b in one.batches() if b["check_run_id"]]
    check(
        "the first batch's checks ran twice, once per base",
        len(first) >= 2 and len({b["base_sha"] for b in first}) >= 2,
        f"{[(b['state'], b['base_sha'][:8]) for b in one.batches()]}",
    )
    sent_back = sql(
        "select count(*) as n from task_transitions where task_id in (?, ?) "
        "and to_status='revision_needed'",
        one.task_id,
        two.task_id,
    )[0]["n"]
    check("no task moved to revision_needed", sent_back == 0, f"{sent_back} transitions")
    local, remote = git(ROOT, "rev-parse", "main"), git(BARE, "rev-parse", "main")
    check(
        "the project's main and the bare repository's main are the same commit",
        local == remote,
        f"local {local[:8]} remote {remote[:8]}",
    )
    for label, sha in (("the outside commit", outside), ("the operator's commit", operator)):
        have = (
            subprocess.run(["git", "merge-base", "--is-ancestor", sha, remote], cwd=BARE).returncode
            == 0
        )
        check(f"the remote's main contains {label}", have, sha[:8])
    for name in ("one.txt", "two.txt", "outside.txt", "operator.txt"):
        check(
            f"the remote's main holds {name}",
            bool(git(BARE, "ls-tree", "main", name, rc=False)),
            name,
        )


def tidy(state):
    for build in state.get("builds", []):
        code, _ = api("POST", f"{state['base']}/project/builds/{build.build_id}/stop")
        print(f"stopped build {build.build_id}: {code}")


def main():
    if api("GET", "/projects")[0] != 200:
        sys.exit(
            f"no Hub answers on :{PORT}; start the trial Hub from hub/ on the branch under test"
        )
    state = {}
    try:
        drive(state)
    except DriveStopError:
        pass
    finally:
        tidy(state)
    bad = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(bad)} passed, {len(bad)} failed  (artefacts: {TMP})")
    if bad:
        print(f"first failing step: {bad[0]}")
    # The form a `drive_baseline` evidence row reads: the criterion's key first, then per-step detail.
    done = dict(results)
    reached = all(name in done for name in CHECKS)
    failed = [name for name in CHECKS if name in done and not done[name]]
    print(
        f"check drive-hybrid-stays-one-main: reached={'yes' if reached else 'no'} "
        f"failed_at_assertion={'yes' if failed else 'no'} -- "
        + ("; ".join(failed) if failed else "all steps passed")
    )
    for name in CHECKS:
        print(
            f"check {name}: reached={'yes' if name in done else 'no'} "
            f"failed_at_assertion={'yes' if name in done and not done[name] else 'no'}"
        )
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
