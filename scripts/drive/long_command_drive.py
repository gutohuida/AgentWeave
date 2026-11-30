"""Acceptance drive: a long command does not kill a Codex or Copilot turn (LOCDN-1).

Drives the trial Hub (:8010) with REAL Codex and Copilot turns. Touches no Hub code. Environment:

    AW_HUB=http://127.0.0.1:8010   AW_KEY=<bootstrap key>   AW_PROJECT=<a scratch project id>
    AW_HUB_DB=<path of the Hub's agentweave.db>   (read-only evidence rows)
    (part c makes its own scratch build in AW_PROJECT: a tiny approved document, built as a flow,
     whose one task the Codex turn runs under, so the run belongs to the build it is read in)
    AW_HUB_LOG=<file the Hub's output is redirected to>   (part a: read for session/cancel)

    py -3.11 scripts/drive/long_command_drive.py a [codex|copilot|both]   # 11-minute command, then reply
    py -3.11 scripts/drive/long_command_drive.py b                 # Copilot prints a line every 30 s for 3 min
    py -3.11 scripts/drive/long_command_drive.py c                 # Codex, 61 minutes silent, then Stop
    py -3.11 scripts/drive/long_command_drive.py c-suspend [stop|resume]   # (c), silent harness

Before LOCDN-2 removed the turn clock: (a) FAILED, the turn was cut at 600 s; (c) was not reachable.
With LOCDN-2/3/4 built, (a) and (b) PASS. (c) with a real Codex does not go quiet: Codex polls the
running command about every 60 s and each poll restarts the hour (LOCDN-5, run-15a587b59e00), so
the silent hour needs a silent harness (LOCDN-6): `c-suspend` is part (c) with the turn's Codex
app-server suspended (NtSuspendProcess, Windows only) once its command is running, so the real turn
stays `running` and sends the Hub nothing at all. `stop` (the default) presses Stop with the harness
still suspended: the Hub ends the command, its `turn/interrupt` goes unanswered and the interrupt
grace ends the turn, so the notice can only have cleared by Stop. `resume` releases the harness
first and checks the notice clears on activity (Codex polls its command again within a minute),
then presses Stop. Whatever happens, the drive resumes what it suspended. Its command sleeps
`HELD` (76 minutes), so the turn is still live when Stop lands. Measured on :8010 (LOCDN-6): the
`run_quiet` notice arrives exactly 60 minutes after the turn's last message, shows on the card
and in the build view, and clears on activity 10 s after release (run-239c884c96e2). Results are printed and written to
`$TEMP/long-command-drive-<part>.json`.

Part (b) measures what Copilot emitted while the command ran. The Hub has no ACP message log of its
own, so the drive reads Copilot's own timestamped session event log in the agent's Hub-owned
COPILOT_HOME (the stream the Hub subscribes to over ACP) and lists everything between the shell
tool's start and completion. The Hub's own agent_outputs rows are recorded beside it.

Baseline lines for the acceptance-drive gate are recorded as kind drive_baseline, one
`check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>` line per check. The
Copilot "no session/cancel in the Hub log" sub-check is not covered: the Hub log has no such line.
"""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from aw import HUB, KEY, P, api, make_agent  # noqa: E402

DB = os.environ.get("AW_HUB_DB", "")
BUILD = ""  # set by part c's build_setup: the scratch build the Codex turn runs in
OUT = pathlib.Path(tempfile.gettempdir())

CODEX, COPILOT, COPILOT_B = "drive-codex", "drive-copilot", "drive-copilot-b"
DONE = "LONG-COMMAND-DONE"
LONG = 660  # 11 minutes: past the 600 s clock
HOUR_PLUS = 3700  # 61 minutes: past the quiet hour
# c-suspend: the command outlives the held hour and the release check, so Stop meets a live turn
# (a 3700 s command ran out during `resume`, run-239c884c96e2, and the turn completed first)
HELD = HOUR_PLUS + 900
ACTIVE = ("running", "queued", "starting", "pending")


def ro():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def need_env():
    missing = [
        n
        for n, v in (("AW_HUB", HUB), ("AW_KEY", KEY), ("AW_PROJECT", P), ("AW_HUB_DB", DB))
        if not v
    ]
    if missing:
        raise SystemExit("set " + ", ".join(missing))


def trigger(agent, message, task_id=None):
    """Start a turn and return its run id.

    A trigger that the Hub queues (an earlier turn of the agent is still running) answers with no
    run id; the run is then the agent's next one, found by its start time.
    """
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 2))
    payload = {"agent": agent, "message": message}
    if task_id:
        payload["task_id"] = task_id
    code, body = api("POST", f"/projects/{P}/agent/trigger", payload)
    if code >= 300:
        raise SystemExit(f"trigger {agent}: {code} {body}")
    if body.get("run_id"):
        return body["run_id"]
    print(f"trigger {agent} queued ({body.get('status')}); waiting for its run", flush=True)
    for _ in range(360):
        row = (
            ro()
            .execute(
                "select id from runs where agent=? and started_at>=? order by started_at limit 1",
                (agent, since),
            )
            .fetchone()
        )
        if row:
            return row["id"]
        time.sleep(5)
    raise SystemExit(f"{agent}: queued trigger never started a run")


def run_row(run_id):
    r = ro().execute("select * from runs where id=?", (run_id,)).fetchone()
    return dict(r) if r else {}


def wait(run_id, seconds, every=10):
    t0 = time.time()
    while time.time() - t0 < seconds:
        st = run_row(run_id).get("status")
        if st and st not in ACTIVE:
            break
        time.sleep(every)
    return run_row(run_id), time.time() - t0


def replies(run_id):
    rows = (
        ro()
        .execute(
            "select kind, content, timestamp from agent_outputs where run_id=? order by timestamp, sequence, id",
            (run_id,),
        )
        .fetchall()
    )
    return [dict(r) for r in rows]


def summarize(run_id, elapsed):
    r = run_row(run_id)
    outs = replies(run_id)
    text = " ".join((o["content"] or "") for o in outs if o["kind"] == "text")
    return {
        "run": run_id,
        "status": r.get("status"),
        "error": r.get("error"),
        "error_kind": r.get("error_kind"),
        "elapsed_s": round(elapsed),
        "reply_after_command": DONE in text,
        "outputs": len(outs),
    }


def save(part, result):
    path = OUT / f"long-command-drive-{part}.json"
    path.write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
    print(json.dumps(result, indent=1, default=str))
    print("written", path)


def hub_log_has(needle, since):
    """Whether the Hub's log (AW_HUB_LOG) holds `needle` in what was written after `since` (epoch).

    None when the log is not given or was not written to in the window: unknown, never "absent".
    """
    log = os.environ.get("AW_HUB_LOG", "")
    if not log or not os.path.exists(log) or os.path.getmtime(log) < since:
        return None
    return needle in pathlib.Path(log).read_text(encoding="utf-8", errors="replace")


def ensure_agents(which):
    for name, cli in ((CODEX, "codex"), (COPILOT, "copilot"), (COPILOT_B, "copilot")):
        if name in which:
            make_agent(P, name, cli=cli, bound=True)


def sleep_command(agent, seconds):
    if agent == CODEX:
        return f'powershell -NoProfile -Command "Start-Sleep -Seconds {seconds}"'
    return f"Start-Sleep -Seconds {seconds}"


# ---------------------------------------------------------------- part a


def part_a(which):
    names = {"codex": [CODEX], "copilot": [COPILOT], "both": [CODEX, COPILOT]}[which]
    ensure_agents(names)
    runs = {}
    for name in names:
        msg = (
            f"Run exactly one shell command and wait for it to finish: {sleep_command(name, LONG)} "
            f"(it prints nothing and takes 11 minutes; do not background it, do not shorten it). "
            f"Then reply with exactly {DONE}."
        )
        runs[name] = (trigger(name, msg), time.time())
    result = {}
    for name, (rid, t0) in runs.items():
        run_row_, _ = wait(rid, LONG + 240)
        s = summarize(rid, time.time() - t0)
        # FR-1: completed, reply after the command, no time-limit error, no turn_timeout kind.
        s["pass"] = (
            s["status"] == "completed"
            and s["reply_after_command"]
            and not s["error"]
            and s["error_kind"] != "turn_timeout"
        )
        if name == COPILOT:
            # The Hub must send no session/cancel for the turn; read what it logged since t0.
            s["session_cancel_in_hub_log"] = hub_log_has("session/cancel", t0)
            s["pass"] = s["pass"] and s["session_cancel_in_hub_log"] is False
        s["cut_at_600s"] = bool(s["error"]) and 540 <= s["elapsed_s"] <= 700
        result[name] = s
    save("a", result)
    return result


# ---------------------------------------------------------------- part b


def copilot_home():
    """The Hub-owned COPILOT_HOME of the drive's Copilot agent (one per project and agent)."""
    return pathlib.Path.home() / ".agentweave" / "hub" / "copilot-home" / "projects" / P / COPILOT_B


def events_during_command(run_started):
    """What Copilot itself emitted between the command's start and end, from its session log.

    `session-state/<id>/events.jsonl` is stamped by Copilot for every session event, the same
    stream the Hub subscribes to over ACP. Returns (n_events, window), the events strictly between
    the shell tool's `tool.execution_start` and `tool.execution_complete` of the newest session
    that started after `run_started` (epoch seconds).
    """
    best = None
    for f in copilot_home().glob("session-state/*/events.jsonl"):
        if f.stat().st_mtime >= run_started:
            best = max(best or f, f, key=lambda x: x.stat().st_mtime)
    if best is None:
        return None
    events = []
    for line in best.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    start = next((i for i, e in enumerate(events) if e.get("type") == "tool.execution_start"), None)
    end = next(
        (i for i, e in enumerate(events) if e.get("type") == "tool.execution_complete"), None
    )
    if start is None or end is None:
        return None
    inside = [
        e
        for e in events[start + 1 : end]
        if not str(e.get("type", "")).startswith("permission.")  # the approval, not the command
    ]
    return {
        "session_log": str(best),
        "command_started": events[start].get("timestamp"),
        "command_completed": events[end].get("timestamp"),
        "events_between": [{"t": e.get("timestamp"), "type": e.get("type")} for e in inside],
    }


def part_b():
    ensure_agents([COPILOT_B])
    cmd = '1..6 | ForEach-Object { "tick $_"; Start-Sleep -Seconds 30 }'
    msg = (
        f"Run exactly one shell command and wait for it to finish: {cmd}  "
        f"(it prints one line every 30 seconds for 3 minutes; do not background it). "
        f"Then reply with exactly {DONE}."
    )
    t0 = time.time()
    rid = trigger(COPILOT_B, msg)
    _, _ = wait(rid, 600)
    t1 = time.time()
    s = summarize(rid, t1 - t0)
    outs = replies(rid)
    # What the Hub itself recorded while the command ran (rows stamped inside the window).
    s["hub_rows"] = [
        {"t": o["timestamp"], "kind": o["kind"], "c": (o["content"] or "")[:120]} for o in outs
    ]
    window = events_during_command(t0)
    s["copilot_session_events"] = window
    s["acp_sent_something_while_command_ran"] = bool(window and window["events_between"])
    s["note"] = (
        "True: Copilot emitted events mid-command, so a pytest must show they restart the hour "
        "(FR-4). False: nothing reached the Hub while the command ran, so the rule cannot apply to "
        "Copilot over ACP; roadmap slice 2 (SDK) must honour it."
    )
    save("b", s)
    return s


# ---------------------------------------------------------------- part c: notices and views


class Notices(threading.Thread):
    """Collect operator_notice events from the project's SSE stream."""

    daemon = True

    def __init__(self):
        super().__init__()
        self.seen = []
        self.stop_flag = False

    def run(self):
        req = urllib.request.Request(
            f"{HUB}/api/v1/projects/{P}/events", headers={"Authorization": "Bearer " + KEY}
        )
        try:
            with urllib.request.urlopen(req, timeout=3700 + 600) as r:
                event = None
                for raw in r:
                    if self.stop_flag:
                        return
                    line = raw.decode("utf-8", "replace").rstrip("\n")
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:") and event and "notice" in event:
                        self.seen.append(
                            {"t": time.time(), "event": event, "data": line[5:].strip()[:600]}
                        )
        except Exception as e:  # noqa: BLE001
            self.seen.append({"t": time.time(), "event": "stream-error", "data": repr(e)})


def agent_card(name):
    """The agent's card: its row in the project's agent list."""
    _, agents = api("GET", f"/projects/{P}/agents")
    rows = agents if isinstance(agents, list) else []
    return next((a for a in rows if a.get("name") == name), {})


CHECKER = "drive-checker"


def scratch_doc(stamp):
    """A one-task change document whose task is built by the Codex agent (flow, never fired)."""
    return {
        "schema_version": 1, "kind": "change-spec", "title": f"Silent hour probe {stamp}",
        "summary": "A scratch document so a Codex turn runs inside a build.",
        "problem": "The drive needs a run that belongs to a build.",
        "scope": {"in_scope": ["note.txt"], "non_goals": ["Anything else"]},
        "requirements": [{"key": "note", "modal": "SHOULD", "statement": "The repository SHOULD hold note.txt."}],
        # no criteria on purpose: an unconfirmed one is refused at approval, and only an agent confirms
        "acceptance_criteria": [],
        "tasks": [{
            "key": "t1", "title": "Hold a note", "requirements": ["note"], "files": ["note.txt"],
            "description": "Create note.txt. Change nothing else.", "builder": CODEX,
            "checker": CHECKER}],
        "delivery": {"mode": "flow", "agent": CODEX, "stop_when_queue_empties": True,
                     "cron": "0 0 1 1 *", "reasons": {"mode": "One task.", "agent": "Codex."}},
    }


def build_setup():
    """Approve a scratch document and build it in P; return (build id, the task's stored id)."""
    ensure_agents([CODEX])
    make_agent(P, CHECKER, cli="copilot", bound=True)
    stamp = time.strftime("%H%M%S")
    doc = f"spec/changes/silent-hour-probe-{stamp}/spec.json"
    q = urllib.parse.quote(doc)
    base = f"/projects/{P}"
    for method, path, body in (
        ("POST", f"{base}/project/documents", {"title": f"Silent hour probe {stamp}", "kind": "change-spec", "path": doc}),
        ("PUT", f"{base}/project/documents/{doc}/content", {"document": scratch_doc(stamp)}),
    ):
        code, out = api(method, path, body)
        if code not in (200, 201):
            raise SystemExit(f"{method} {path}: {code} {str(out)[:300]}")
    _, read = api("GET", f"{base}/project/spec?path={q}")
    code, out = api(
        "POST", f"{base}/project/documents/phase?path={q}&to=approved",
        {"reason": "drive", "approve_anyway": True,
         "content_version": read.get("content_version") if isinstance(read, dict) else None},
    )
    if code != 200:
        raise SystemExit(f"approve: {code} {str(out)[:300]}")
    code, out = api(
        "POST", f"{base}/project/documents/build?path={q}",
        {"driver": "flow", "level": "reviewed", "builders": [CODEX], "landing": "main"},
    )
    if code != 200:
        raise SystemExit(f"build: {code} {str(out)[:300]}")
    build_id = ((out.get("build_outcome") or {}).get("build") or {}).get("id")
    row = ro().execute(
        "select t.id, t.build_id from tasks t join spec_documents d on d.id=t.spec_document_id "
        "where d.project_id=? and d.path=?", (P, doc)).fetchone()
    if not (build_id and row and row["build_id"] == build_id):
        raise SystemExit(f"the scratch task is not in the build: build={build_id} task={row and dict(row)}")
    return build_id, row["id"]


def build_view():
    """The scratch build as the operator's build view reads it: the build list's row, with the
    build view's one read (`/builds/{id}/tasks`), which carries each run and its `quiet` notice."""
    if not BUILD:
        return {}
    _, builds = api("GET", f"/projects/{P}/project/builds")
    rows = builds if isinstance(builds, list) else (builds or {}).get("builds", [])
    row = next((b for b in rows if b.get("id") == BUILD), {})
    _, detail = api("GET", f"/projects/{P}/project/builds/{BUILD}/tasks")
    return {"row": row, "view": detail if isinstance(detail, dict) else {}}


def shows_notice(view, run_id):
    """Whether a card or build view carries a raised quiet notice for this run.

    Matched by structure, as the Hub sends it (`quiet_turns.notice_of`): a `quiet` object, not
    null, whose `run_id` is this run and which has been `raised_at`. The card carries it under
    `running_runs[]`, the build view under each run of its tasks and of the build. Free text (a
    task or document title holding the word) never counts.
    """

    def walk(node):
        if isinstance(node, dict):
            q = node.get("quiet")
            if isinstance(q, dict) and q.get("run_id") == run_id and q.get("raised_at"):
                return True
            return any(walk(v) for v in node.values())
        if isinstance(node, list):
            return any(walk(v) for v in node)
        return False

    return walk(view)


def fail_notice_for_agent(notices):
    for n in notices:
        d = n["data"]
        # the quiet notice itself, not the run_failed one a cut turn also raises
        if '"kind":"fail"' in d.replace(" ", "") and CODEX in d and "quiet" in d.lower():
            return True
    return False


# ---------------------------------------------------------------- the silent harness (LOCDN-6)


def processes():
    """Every process on the machine as {pid: (parent pid, name, command line, created epoch)}."""
    import subprocess

    script = (
        "Get-CimInstance Win32_Process | ForEach-Object { [pscustomobject]@{p=$_.ProcessId;"
        "pp=$_.ParentProcessId;n=$_.Name;c=$_.CommandLine;"
        "t=([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds()} } | ConvertTo-Json -Compress"
    )
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout
    return {r["p"]: (r["pp"], r["n"] or "", r["c"] or "", r["t"] or 0) for r in json.loads(out, strict=False)}


def harness_pids(started_after):
    """The drive turn's Codex app-server: the outermost `app-server` process started after
    *started_after* (epoch), with every codex/node process in its tree (the npm shim and the
    native binary), but not the shell or the command the turn runs.

    Returns (pids, the command's pid or None). The command is the descendant whose command line
    names the 61-minute sleep; finding it is how the drive knows the turn's command is running.
    """
    procs = processes()
    roots = [
        pid
        for pid, (_, name, cmd, t) in procs.items()
        if "app-server" in cmd and "codex" in (name + cmd).lower() and t >= started_after - 5
    ]
    outer = [r for r in roots if "app-server" not in procs.get(procs[r][0], (0, "", "", 0))[2]]
    if not outer:
        return [], None
    root = max(outer, key=lambda r: procs[r][3])
    tree, frontier = [root], [root]
    while frontier:
        kids = [pid for pid, (pp, *_) in procs.items() if pp in frontier and pid not in tree]
        tree += kids
        frontier = kids
    harness = [p for p in tree if procs[p][1].lower().startswith(("codex", "node"))]
    command = next((p for p in tree if f"Start-Sleep -Seconds {HELD}" in procs[p][2]), None)
    return harness, command


def _nt(op, pids):
    """NtSuspendProcess / NtResumeProcess on each pid; returns the pids it reached."""
    import ctypes

    ntdll, k32 = ctypes.WinDLL("ntdll"), ctypes.WinDLL("kernel32")
    process_suspend_resume = 0x0800
    done = []
    for pid in pids:
        h = k32.OpenProcess(process_suspend_resume, False, pid)
        if not h:
            continue
        try:
            if getattr(ntdll, op)(h) == 0:
                done.append(pid)
        finally:
            k32.CloseHandle(h)
    return done


class Suspended:
    """The turn's Codex harness, held suspended: it stays alive and sends nothing."""

    def __init__(self, started_after, wait_s=600):
        t0 = time.time()
        while time.time() - t0 < wait_s:
            pids, command = harness_pids(started_after)
            if pids and command:
                break
            time.sleep(5)
        else:
            raise SystemExit(f"no Codex app-server running the {HELD} s command in {wait_s} s")
        time.sleep(5)  # let Codex settle into waiting on the command before freezing it
        self.pids = _nt("NtSuspendProcess", pids)
        self.command = command
        self.at = time.time()
        if not self.pids:
            raise SystemExit(f"could not suspend the harness {pids}")
        print(f"harness suspended: {self.pids} (command {command})", flush=True)

    def release(self):
        """Resume what was suspended. Idempotent; a pid already gone is simply not reached."""
        pids, self.pids = self.pids, []
        return _nt("NtResumeProcess", pids)


# ---------------------------------------------------------------- part c


def part_c(harness=None):
    """FR-3 check acceptance-drive-silent-hour: reached, then every assertion.

    *harness* None is the real, polling Codex turn. "stop" or "resume" suspends its app-server once
    the command runs (`Suspended`), then presses Stop with it still suspended, or releases it and
    checks the notice clears on activity before pressing Stop.
    """
    global BUILD
    BUILD, task_id = build_setup()
    notices = Notices()
    notices.start()
    seconds = HELD if harness else HOUR_PLUS
    msg = (
        f"Run exactly one shell command and wait for it to finish: {sleep_command(CODEX, seconds)} "
        f"(it prints nothing for {seconds // 60} minutes; do not background it). "
        f"Then reply with exactly {DONE}."
    )
    # the build fires a flow on start, which gives the agent its own run on the task a moment later:
    # wait for it and end it, so the drive's trigger starts its own run instead of queueing behind it
    quiet_since = time.time()
    while time.time() - quiet_since < 120:
        live = ro().execute("select id from runs where agent=? and status in ('running','starting','pending','queued')", (CODEX,)).fetchall()
        for stale in live:
            api("POST", f"/projects/{P}/agent/{CODEX}/stop?run_id={stale['id']}")
            wait(stale["id"], 90, every=2)
            quiet_since = time.time() - 100  # give the flow 20 s more to start another
        time.sleep(5)
    t0 = time.time()
    rid = trigger(CODEX, msg, task_id=task_id)
    result = {"run": rid, "build": BUILD, "task": task_id}
    result["run_in_build"] = run_row(rid).get("task_id") == task_id
    if not result["run_in_build"]:
        raise SystemExit(f"the run {rid} is not bound to the build's task")
    held, outputs_at_suspend = None, None
    try:
        if harness:
            held = Suspended(t0)
            result["harness"] = {"mode": harness, "suspended": held.pids, "command": held.command}
            t0 = held.at  # the silent hour starts when the harness stops talking
            outputs_at_suspend = len(replies(rid))
        # Poll to 61 minutes; if the run ends first the turn was cut and the hour was never reached.
        while time.time() - t0 < HOUR_PLUS + 30:
            if run_row(rid).get("status") not in ACTIVE:
                break
            time.sleep(15)
        return _after_hour(rid, result, notices, held, harness, outputs_at_suspend, t0)
    finally:
        if held is not None:
            held.release()  # never leave a frozen Codex behind, whatever failed
            # the scratch flow would otherwise start Codex on its task again the moment Stop lands
            api("POST", f"/projects/{P}/project/builds/{BUILD}/stop", {})


def _after_hour(rid, result, notices, held, harness, outputs_at_suspend, t0):
    r = run_row(rid)
    result["status_at_hour"] = r.get("status")
    result["elapsed_s"] = round(time.time() - t0)
    result["error"] = r.get("error")
    still_running = r.get("status") in ACTIVE
    checks = {"turn_still_running_at_hour": still_running}
    card, build = agent_card(CODEX), build_view()
    result["agent_card"] = json.dumps(card, default=str)[:1500]
    result["build_view"] = json.dumps(build, default=str)[:1500]
    result["notices"] = list(notices.seen)
    checks["fail_notice_names_agent_on_stream"] = fail_notice_for_agent(notices.seen)
    checks["agent_card_shows_notice"] = shows_notice(card, rid)
    checks["build_shows_notice"] = shows_notice(build, rid)
    if held is not None:
        # the harness sent nothing the whole hour: no output row was stamped after suspension
        checks["harness_sent_nothing"] = len(replies(rid)) == outputs_at_suspend
    if still_running and harness == "resume":
        result["released"] = held.release()
        t1, cleared = time.time(), False
        while time.time() - t1 < 180 and not cleared:  # Codex polls its command about once a minute
            time.sleep(10)
            cleared = not shows_notice(agent_card(CODEX), rid) and not shows_notice(
                build_view(), rid
            )
        result["cleared_on_activity_after_s"] = round(time.time() - t1) if cleared else None
        checks["notice_cleared_on_activity"] = cleared
    if still_running:
        code, body = api("POST", f"/projects/{P}/agent/{CODEX}/stop?run_id={rid}")
        result["stop"] = {"http": code, "body": body}
        final, _ = wait(rid, 60, every=2)
        result["status_after_stop"] = final.get("status")
        time.sleep(3)
        card2, build2 = agent_card(CODEX), build_view()
        result["agent_card_after_stop"] = json.dumps(card2, default=str)[:1500]
        result["build_view_after_stop"] = json.dumps(build2, default=str)[:1500]
        # an operator Stop ends the run as 'stopped' (LOCDN-5, run-f390c0e4528e)
        checks["stop_ends_stopped"] = final.get("status") == "stopped"
        checks["notice_gone_from_card_after_stop"] = not shows_notice(card2, rid)
        checks["notice_gone_from_build_after_stop"] = not shows_notice(build2, rid)
    result["checks"] = checks
    result["reached"] = True  # the drive ran to its assertions; it is the assertions that fail
    result["failed_at_assertion"] = [k for k, v in checks.items() if not v]
    result["pass"] = still_running and all(checks.values())
    if not still_running:
        result["verdict"] = (
            "reached, failed at its first assertion: the turn ended before the quiet hour "
            f"(status {r.get('status')}, error {r.get('error')!r})"
        )
    notices.stop_flag = True
    save(f"c-suspend-{harness}" if harness else "c", result)
    return result


if __name__ == "__main__":
    part = sys.argv[1] if len(sys.argv) > 1 else ""
    need_env()
    if part == "a":
        part_a(sys.argv[2] if len(sys.argv) > 2 else "both")
    elif part == "b":
        part_b()
    elif part == "c":
        part_c()
    elif part == "c-suspend":
        mode = sys.argv[2] if len(sys.argv) > 2 else "stop"
        if mode not in ("stop", "resume") or os.name != "nt":
            raise SystemExit("c-suspend [stop|resume], on Windows only")
        part_c(mode)
    else:
        raise SystemExit(__doc__)
