"""Acceptance drive for `specs-catch-missing-refresh-paths-and-under-specified-drives-before-the-build`.

Criterion `drive-replays-the-two-specs` of FR-1 (spdoc-172d85e1e678, task `write-acceptance-drive`),
written before the build. It replays the two documents whose builds found, too late, gaps that
were in the spec all along -- the task-stages change (spdoc-857c9e7dd18e) and the waits-not-loops
change (spdoc-2a6345a91b5d) -- and asks whether the Hub now says so while the author can still act.

It starts its own Hub from this checkout's `hub/` on a port it reserves (an OS-chosen free one,
never :8000 or :8010), with a fresh database under `testbed/spec-gaps/<stamp>/` and a bootstrap key
of its own, a project with a Haiku runner, and the pre-mortem job on, automatic and bound to Haiku.
The two payloads are read from `spec/changes/` as they stand (this checkout's, else the main
checkout's, where the Hub keeps its spec files) and submitted with only the bindings to a
different project removed (`hub`, `aw_identity`, `roadmap`, `capabilities`, `already_built`, `tag`,
and each task's `builder_entry`/`checker_entry`). Nothing else is hand-built. The steps, as an
agent would take them, with one run credential (the "Spec-Author" agent):

  1. create a change document for each and submit the first copy (A);
  2. create a second (B) and submit the second copy in one save, which moves it intake to build;
  3. rename B; read Check on both (`before`);
  4. resubmit A with its drive criterion marked `drive: true` and `runs_on` and `if_cannot_run`
     filled in; read Check on A (`after`);
  5. wait for B's automatic pre-mortem (Haiku) to end, if one starts;
  6. save the renamed B again and keep the save's verdict; read the author's context for B as the
     Hub composes it (`GET /agents/agent-context?agent=...&spec_document=...`, design D7: no agent
     turn is run, so this is deterministic; the Haiku firing is the only model call).

Checks (each printed as `check <key>: reached=... failed_at_assertion=... -- detail`):

  C1  before the fields are filled, both documents list a warning that their acceptance drive does
      not say where it runs or what happens when it cannot
  C2  after A is resubmitted with them, that warning is gone from A (and was there before)
  C3  no save, rename or resubmit is refused
  C4  B has exactly one automatic firing, trigger `criteria_written`
  C5  its `prompt_version` is the new one (set, and not `pre-mortem-1`)
  C6  it is a written firing (an empty one fails) and each finding carries `kind`, 1 to 7 or null
  C7  the renamed B's second save lists each unanswered finding, with the firing's id
  C8  so does the context composed for the author's next turn on B

The things this drive reads that the change has not built (the build's tasks read them from here
and keep to them): the gap's wording is not read, only that a Check warning other than
`no_acceptance_drive` has a code or message about the acceptance drive (`drive`) and, for the field
gaps, `runs_on` or `if_cannot_run`; the firing event carries `prompt_version` and, on each
finding, `kind`; the unanswered gap and the context carry the firing's id and each unanswered
finding's story. A check the run did not reach is `reached=no` and still fails the drive. If the
Hub cannot start the drive exits 2 with the reason (the run then ends with report_cannot_satisfy:
no retry, no send-back). On the code before the build every check is reached and fails at its own
assertion (C1: no such warning; C2: it was never there; C3: the resubmit is refused with
unknown_field; C4-C6: no firing; C7-C8: no gap, no findings block).

    py -3.11 scripts/drive/spec_gaps_drive.py              # a few minutes, one Haiku firing at most
    py -3.11 scripts/drive/spec_gaps_drive.py --self-test  # no Hub, no model

Exit 0 only if every check holds. `--self-test` judges the recorded records in
`fixtures/spec_gaps_records.json` -- as the real Hub returned them in a run of this drive on the
code before the build -- and variants of them (a firing added, the gaps filled in), and exits 0
when `judge` tells them apart.
"""

import copy
import datetime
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
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "spec_gaps_records.json"
STAMP = time.strftime("%Y%m%d-%H%M%S")
TESTBED = REPO / "testbed" / "spec-gaps" / STAMP
DB = TESTBED / "agentweave.db"
# Outside the checkout: the Hub refuses to register a project nested in a task checkout.
PROJECT_ROOT = pathlib.Path(tempfile.gettempdir()) / "spec-gaps" / STAMP / "proj"
KEY = "aw_live_" + secrets.token_hex(16)
FORBIDDEN_PORTS = {8000, 8010}
HAIKU = "claude-haiku-5-5"
AUTHOR = "Spec-Author"
JOB = "pre-mortem"
OLD_PROMPT = "pre-mortem-1"
SOURCES = {  # the two real documents, by the directory their spec.json sits in
    "A": "task-stages-in-the-build-view-and-dependency-map",
    "B": "a-task-that-cannot-move-waits-instead-of-being-rebuilt-and-re-reviewed",
}
DRIVE_CRITERION = {"A": "drive-a-landing-build", "B": "drive-replays-tsbvd-5"}
# Bindings to the project each document was written in; the rest of the payload is copied as is.
DROPPED = ("hub", "aw_identity", "roadmap", "capabilities", "already_built", "tag")
RUNS_ON = ("A throwaway Hub started from this checkout on a port the drive reserves, with its own "
           "database under testbed/; never :8000 or the shared :8010.")
IF_CANNOT_RUN = ("The run ends with report_cannot_satisfy naming why (the Hub did not start): no "
                 "retry and no send-back.")
START_WAIT = 90  # a firing that is going to start shows as a running manager run within this
FIRING_WAIT = 12 * 60
CHECKS = ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8")
HUB = ""
PORT = 0


class Stop(Exception):  # noqa: N818 -- the drive's own stop signal, as in its siblings
    """A step the rest of the drive depends on failed."""


# ---------------------------------------------------------------------------------------------
# The judgement: pure, over records as the Hub returned them. The record is
#   {"check_before": {"A": <POST /documents/check as returned>, "B": ...},
#    "check_after": {"A": ...},
#    "calls": {"create_A": [status, body], "save_A": ..., "create_B": ..., "save_B": ...,
#              "rename_B": ..., "fill_A": ..., "save_B_again": ...},
#    "firings": [{"id": <event id>, "data": <manager_job_fired data>} ... for B, oldest first],
#    "context": <GET /agents/agent-context as returned>}
# ---------------------------------------------------------------------------------------------


def texts(value):
    """Every string inside `value`, verbatim, joined: what a reader of the answer would see."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(texts(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return "\n".join(texts(v) for v in value)
    return ""


def drive_gaps(check):
    """The warnings in a Check or save answer about the document's acceptance drive: any that is
    not the existing `no_acceptance_drive` and names the drive (code or message) or the fields."""
    found = []
    for gap in (check or {}).get("warnings") or []:
        if not isinstance(gap, dict) or gap.get("code") == "no_acceptance_drive":
            continue
        code, message = str(gap.get("code") or ""), str(gap.get("message") or "")
        if "drive" in code or re.search(r"runs_on|if_cannot_run|acceptance drive", message, re.I):
            found.append(gap)
    return found


def written(firing):
    data = firing.get("data") or {}
    return data.get("outcome") == "written" and bool(data.get("findings"))


def snippet(story):
    return " ".join(str(story).split())[:40]


def _lists_each(text, firing):
    """Whether `text` carries the firing's id and each of its findings' stories."""
    flat = " ".join(text.split())
    missing = [] if firing["id"] in text else ["the firing id"]
    for number, finding in enumerate(firing["data"]["findings"], start=1):
        if snippet(finding.get("story", "")) not in flat:
            missing.append(f"finding {number}")
    return missing


def judge(rec):
    """{check: (reached, passed, detail)} for C1..C8 over one record of the drive."""
    out = {}
    before, after = rec.get("check_before") or {}, rec.get("check_after") or {}
    calls = rec.get("calls") or {}
    firings = rec.get("firings") or []
    have = {k: bool(drive_gaps(before.get(k))) for k in ("A", "B")}
    reached = "A" in before and "B" in before
    out["C1"] = (reached, reached and all(have.values()),
                 "both list the acceptance-drive warning before the fields are filled" if all(have.values())
                 else f"no acceptance-drive warning before the fields are filled on: "
                      f"{[k for k, v in have.items() if not v]}; warnings were "
                      f"{ {k: sorted({g.get('code') for g in (before.get(k) or {}).get('warnings') or []}) for k in before} }")

    gone = "A" in after and not drive_gaps(after["A"])
    out["C2"] = ("A" in after, gone and have["A"],
                 "A had the warning and no longer has it" if gone and have["A"]
                 else ("A never had the warning, so it cannot be gone" if not have["A"]
                       else f"A still lists {[g.get('code') for g in drive_gaps(after['A'])]} after the fields are filled"))

    # A refused save answers 422; a field the Hub does not read answers 200 with an `unknown_field`
    # gap in `blocking` (what a submit of `drive` gets before the fields exist), which is a refusal too.
    refused = {k: v[0] for k, v in calls.items() if not (
        isinstance(v, list) and v and v[0] in (200, 201)
        and not any(isinstance(g, dict) and g.get("code") == "unknown_field"
                    for g in ((v[1] or {}).get("blocking") or [] if isinstance(v[1], dict) else [])))}
    out["C3"] = (bool(calls), bool(calls) and not refused,
                 "no save, rename or resubmit is refused" if calls and not refused
                 else "refused: " + "; ".join(f"{k} -> {calls[k][0]} {texts((calls[k][1] or {}).get('blocking') if isinstance(calls[k][1], dict) else calls[k][1])[:160]!r}"
                                              for k in refused) if refused else "no calls recorded")

    triggers = [(f.get("data") or {}).get("trigger") for f in firings]
    one = len(firings) == 1 and triggers == ["criteria_written"]
    out["C4"] = (True, one, f"B's automatic firings: {len(firings)} {triggers}")

    versions = [(f.get("data") or {}).get("prompt_version") for f in firings]
    new = bool(firings) and all(isinstance(v, str) and v.startswith("pre-mortem-") and v != OLD_PROMPT
                                for v in versions)
    out["C5"] = (True, new, f"prompt_version on the firings: {versions}" if firings
                 else "no firing, so no prompt_version")

    kinds_ok, kinds_detail = False, "no firing"
    if firings:
        findings = [x for f in firings for x in (f.get("data") or {}).get("findings") or []]
        every = bool(findings) and all(
            "kind" in x and (x["kind"] is None or (isinstance(x["kind"], int)
                                                   and not isinstance(x["kind"], bool)
                                                   and 1 <= x["kind"] <= 7)) for x in findings)
        kinds_ok = every and any(written(f) for f in firings)
        kinds_detail = (f"{len(findings)} findings, kinds {[x.get('kind', 'absent') for x in findings]}"
                        + ("" if findings else " (an empty firing fails the check)"))
    out["C6"] = (True, kinds_ok, kinds_detail)

    newest = next((f for f in reversed(firings) if written(f)), None)
    verdict = (calls.get("save_B_again") or [0, {}])[1]
    gap = [g for g in (verdict.get("warnings") or []) if isinstance(g, dict)
           and g.get("code") == "pre_mortem_unanswered"] if isinstance(verdict, dict) else []
    if newest is None:
        out["C7"] = ("save_B_again" in calls, False, "no written firing, so no unanswered findings to list")
    else:
        gone7 = _lists_each(texts(gap), newest) if gap else ["the pre_mortem_unanswered gap"]
        out["C7"] = (True, not gone7, "the verdict lists the firing and each unanswered finding"
                     if not gone7 else "the save's verdict lacks " + ", ".join(gone7))
    if newest is None:
        out["C8"] = (rec.get("context") is not None, False,
                     "no written firing, so no findings for the context to carry")
    else:
        gone8 = _lists_each(texts(rec.get("context")), newest)
        out["C8"] = (True, not gone8, "the composed context carries the firing and each finding"
                     if not gone8 else "the author's context lacks " + ", ".join(gone8))
    return out


def self_test():
    """`judge` on a real run's records, and on variants that must differ."""
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    rec = data["record"]
    print(f"recorded run {data['recorded_from']}")
    real = judge(rec)
    for key in CHECKS:
        print(f"  recorded {key}: {real[key]}")
    ok = True

    def expect(name, got, want):
        nonlocal ok
        good = got == want
        ok &= good
        print(("PASS " if good else "FAIL ") + name + ("" if good else f" -- got {got}, want {want}"))

    expect("the recorded run is judged as the real run was", data["expected"],
           {k: bool(v[1]) for k, v in real.items()})
    expect("every recorded check is reached", [real[k][0] for k in CHECKS], [True] * len(CHECKS))

    # Variants: fields the Hub returned stay as returned, only what the built change adds is set.
    gap = {"code": "acceptance_drive_where", "where": "tasks[0]",
           "message": "the acceptance drive of write-acceptance-drive states neither where it runs "
                      "(runs_on) nor what happens when it cannot (if_cannot_run)"}
    firing = copy.deepcopy(data.get("sample_firing")) or {"id": "evt-0123456789ab", "data": {
        "job": JOB, "outcome": "written", "subject": {"document": rec["ids"]["B"]},
        "findings": [{"story": "A shipped change failed at a seam nobody had named.",
                      "requirement": "FR-1", "cites": ["a.py:1"]},
                     {"story": "The same change failed again at its other seam.",
                      "requirement": None, "cites": []}]}}
    # What the built change adds to a real firing: its trigger, prompt version and each finding's kind.
    firing["data"].update(trigger="criteria_written", prompt_version="pre-mortem-2")
    for number, finding in enumerate(firing["data"]["findings"]):
        finding["kind"] = (3, None, 1, 7, None)[number % 5]
    stories = [f["story"] for f in firing["data"]["findings"]]
    good = copy.deepcopy(rec)
    for k in ("A", "B"):
        good["check_before"][k]["warnings"] = [*good["check_before"][k].get("warnings", []), gap]
    good["check_after"]["A"]["warnings"] = [w for w in good["check_after"]["A"].get("warnings", [])
                                            if w.get("code") != gap["code"]]
    for key, call in good["calls"].items():
        call[0] = 201 if key.startswith("create") else 200
    good["calls"]["fill_A"][1]["blocking"] = [g for g in good["calls"]["fill_A"][1]["blocking"]
                                              if g.get("code") != "unknown_field"]
    good["firings"] = [firing]
    unanswered = {"code": "pre_mortem_unanswered", "where": "pre_mortem",
                  "message": f"{len(stories)} findings of {firing['id']} unanswered",
                  "findings": [{"number": n, "story": t} for n, t in enumerate(stories, start=1)]}
    good["calls"]["save_B_again"][1]["warnings"] = [unanswered]
    lines = [f"- `{firing['id']}`:", *(f"  {n}. {t}" for n, t in enumerate(stories, start=1))]
    good["context"] = {"context": "\n".join(["### Pre-mortem findings", *lines, ""])}
    verdict = judge(good)
    expect("a run with the built behaviour passes every check", [verdict[k][1] for k in CHECKS],
           [True] * len(CHECKS))

    def variant(name, mutate, failing):
        v = copy.deepcopy(good)
        mutate(v)
        got = judge(v)
        expect(f"{name} fails {failing}", sorted(k for k in CHECKS if not got[k][1]), sorted(failing))

    variant("a missing warning on B before the fill", lambda v: v["check_before"]["B"].update(warnings=[]),
            ["C1"])
    variant("a warning that stays on A", lambda v: v["check_after"]["A"].update(
        warnings=[gap]), ["C2"])
    variant("a warning only the existing no_acceptance_drive code",
            lambda v: v["check_before"]["A"].update(warnings=[{"code": "no_acceptance_drive", "message": "x"}]),
            ["C1", "C2"])
    variant("a refused resubmit", lambda v: v["calls"].update(fill_A=[422, {"detail": {"code": "unknown_field"}}]),
            ["C3"])
    variant("two firings", lambda v: v["firings"].append(copy.deepcopy(firing)), ["C4"])
    variant("a requested firing", lambda v: v["firings"][0]["data"].update(trigger="requested"), ["C4"])
    variant("the old prompt version", lambda v: v["firings"][0]["data"].update(prompt_version=OLD_PROMPT),
            ["C5"])
    variant("a finding with no kind", lambda v: v["firings"][0]["data"]["findings"][0].pop("kind"), ["C6"])
    variant("a kind of 9", lambda v: v["firings"][0]["data"]["findings"][0].update(kind=9), ["C6"])
    variant("an empty firing", lambda v: v["firings"][0]["data"].update(outcome="empty", findings=[]),
            ["C6", "C7", "C8"])
    variant("a verdict with a count only",
            lambda v: v["calls"]["save_B_again"][1].update(warnings=[{
                "code": "pre_mortem_unanswered", "message": "2 of 2 pre-mortem findings unanswered"}]),
            ["C7"])
    variant("a verdict without the firing's id",
            lambda v: v["calls"]["save_B_again"][1]["warnings"][0].update(
                message="2 unanswered", where="pre_mortem"), ["C7"])
    variant("a context without the findings", lambda v: v.update(context={"context": "### Team"}), ["C8"])
    expect("no record is not a pass", all(not x[1] for x in judge({}).values()), True)
    print("self-test: " + ("ok" if ok else "FAILED"))
    return 0 if ok else 1


# ---------------------------------------------------------------------------------------------
# The drive
# ---------------------------------------------------------------------------------------------


def api(method, path, body=None, timeout=60, key=None, plane="/api/v1"):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        HUB + plane + path, data,
        {"Authorization": "Bearer " + (key or KEY), "Content-Type": "application/json"},
        method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode()[:6000]
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        return 0, str(exc)


def ro(sql, args=()):
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def poll(fn, secs, every=1.0):
    end = time.time() + secs
    while time.time() < end:
        try:
            value = fn()
            if value:
                return value
        except Exception:  # noqa: BLE001 -- a row not yet written
            pass
        time.sleep(every)
    return None


def free_port():
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in FORBIDDEN_PORTS:
            return port


def start_hub():
    global PORT, HUB
    PORT = free_port()
    HUB = f"http://127.0.0.1:{PORT}"
    TESTBED.mkdir(parents=True)
    # The drive may run inside an agent turn on another Hub: hand this one none of its
    # HUB_URL, credentials or tool-server bin, or its agents' tool calls would go there.
    env = {k: v for k, v in os.environ.items() if k != "HUB_URL" and not k.startswith("AW_")}
    env["PATH"] = os.pathsep.join(
        p for p in env.get("PATH", "").split(os.pathsep) if "tool-server" not in p.replace("\\", "/"))
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB.as_posix()}"
    env["AW_BOOTSTRAP_API_KEY"] = KEY
    log = open(TESTBED / "hub.log", "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
    proc = subprocess.Popen(
        ["py", "-3.11", "-m", "uvicorn", "hub.main:app", "--port", str(PORT), "--host", "127.0.0.1"],
        cwd=str(REPO / "hub"), env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    if not poll(lambda: api("GET", "/projects")[0] == 200, 120):
        proc.kill()
        print(f"the throwaway Hub did not come up on :{PORT}; see {TESTBED / 'hub.log'}")
        sys.exit(2)
    print(f"started a throwaway Hub on :{PORT} from {REPO / 'hub'} on {DB}", flush=True)
    return proc


def stop_hub(proc):
    if proc is not None:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def hold(pid, agent):
    """A running run of `agent`, as the Hub's tests seed one, and its credential: the agent-plane
    calls an author makes (create, submit, rename) need one, and a spawned turn alone has it."""
    token = "aw_run_" + secrets.token_urlsafe(24)
    run_id = "run-sg-" + secrets.token_hex(4)
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    try:
        con.execute(
            "insert into runs (id, project_id, agent, task_id, status, started_at, initiator, "
            "turn_depth, capability_token_hash) values (?, ?, ?, NULL, 'running', ?, 'operator', 0, ?)",
            (run_id, pid, agent, _now(), hashlib.sha256(token.encode("utf-8")).hexdigest()))
        con.commit()
    finally:
        con.close()
    return run_id, token


def release(run_id):
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    try:
        con.execute("update runs set status='completed', ended_at=? where id=?", (_now(), run_id))
        con.commit()
    finally:
        con.close()


def spec_json(name):
    """The document's spec.json as it stands: this checkout's, else the main checkout's (the Hub
    keeps its spec files in the checkout it runs from, which a task worktree does not have)."""
    here = REPO / "spec" / "changes" / name / "spec.json"
    if here.is_file():
        return here
    common = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=REPO, capture_output=True,
                            text=True).stdout.strip()
    main = (REPO / common).resolve().parent / "spec" / "changes" / name / "spec.json"
    if main.is_file():
        return main
    print(f"spec/changes/{name}/spec.json is in neither {here} nor {main}")
    sys.exit(2)


def copy_of(which):
    """The real payload with the bindings to the project it was written in removed."""
    source = json.loads(spec_json(SOURCES[which]).read_text(encoding="utf-8"))
    payload = {k: v for k, v in source.items() if k not in DROPPED}
    for task in payload.get("tasks") or []:
        task.pop("builder_entry", None)
        task.pop("checker_entry", None)
    return payload


def filled(payload, which):
    """The same copy with its drive criterion marked and where and if-cannot filled in."""
    out = copy.deepcopy(payload)
    hit = [c for c in out["acceptance_criteria"] if c["key"] == DRIVE_CRITERION[which]]
    assert len(hit) == 1, f"{DRIVE_CRITERION[which]} is not in {SOURCES[which]}"
    hit[0].update(drive=True, runs_on=RUNS_ON, if_cannot_run=IF_CANNOT_RUN)
    return out


def slim(call):
    """A call's answer kept as the Hub returned it, without the step instructions' long prose."""
    status, body = call
    if isinstance(body, dict) and isinstance(body.get("step_moved"), dict):
        body = {**body, "step_moved": {k: v for k, v in body["step_moved"].items() if k != "instructions"}}
    return [status, body]


def firings_of(doc_id):
    rows = ro("select id, data from event_logs where event_type = 'manager_job_fired' and "
              "json_extract(data, '$.job') = ? and json_extract(data, '$.subject.document') = ? "
              "order by timestamp, id", (JOB, doc_id))
    out = []
    for event_id, data in rows:
        data = json.loads(data)
        data.pop("answer", None)  # the model's whole reply: long, and not read by any check
        out.append({"id": event_id, "data": data})
    return out


def drive(state):
    PROJECT_ROOT.mkdir(parents=True)
    for args in (["init", "-q", "-b", "main"],):
        subprocess.run(["git", *args], cwd=PROJECT_ROOT, capture_output=True)
    (PROJECT_ROOT / "README.md").write_text("Scratch.\n", encoding="utf-8")
    (PROJECT_ROOT / ".gitignore").write_text(".agentweave/\n", encoding="utf-8")
    for args in (["add", "."], ["-c", "user.email=d@example.invalid", "-c", "user.name=drive",
                                "commit", "-q", "-m", "seed"]):
        subprocess.run(["git", *args], cwd=PROJECT_ROOT, capture_output=True)
    code, project = api("POST", "/projects/open", {"path": str(PROJECT_ROOT), "name": f"sg-{STAMP}"})
    setup("the project opens", code in (200, 201), f"{code} {project}")
    pid = project["id"]
    base = f"/projects/{pid}"
    state["base"] = base
    api("PATCH", base, {"main_branch": "main"})
    code, runner = api("POST", f"{base}/runners", {"name": "Haiku", "cli": "claude", "model": HAIKU})
    setup("a Haiku runner", code in (200, 201), f"{code} {runner}")
    for name in (AUTHOR, "Developer", "QA"):
        code, out = api("POST", f"{base}/agents", {"name": name, "runner_id": runner["id"]})
        setup(f"agent {name}", code in (200, 201), f"{code} {out}")
    code, out = api("PATCH", f"{base}/manager/jobs/{JOB}", {
        "enabled": True, "runner_id": runner["id"], "model": HAIKU, "mode": "automatic"})
    setup("the pre-mortem job is on, automatic and bound to Haiku", code == 200, f"{code} {out}")

    run_id, token = hold(pid, AUTHOR)
    state["run"] = run_id
    calls, ids = {}, {}

    def agent_call(name, method, path, body):
        calls[name] = slim(api(method, "/agent-actions" + path, body, key=token, timeout=180))
        print(f"  {name}: {calls[name][0]} {texts(calls[name][1])[:200]!r}", flush=True)
        return calls[name]

    def create(which):
        status, body = agent_call(f"create_{which}", "POST", "/spec/documents/create",
                                  {"title": f"Replay {which}", "kind": "change-spec"})
        setup(f"document {which} is created", status == 201, str(body)[:300])
        return body["path"]

    # 1-2. A in one save, B in one save (the one that moves intake to build).
    path_a = create("A")
    payload_a = copy_of("A")
    agent_call("save_A", "POST", "/spec/documents", {"path": path_a, "document": payload_a})
    path_b = create("B")
    status, body = agent_call("save_B", "POST", "/spec/documents",
                              {"path": path_b, "document": copy_of("B")})
    setup("B's one save is accepted", status == 200, texts(body)[:400])
    moved = (body or {}).get("step_moved") or {}
    setup("B's one save moves it intake to build", moved.get("to") == "build", f"step_moved {moved}")
    state["fire_started"] = time.time()

    # 3. Rename B; Check on both, before the fields are filled.
    status, body = agent_call("rename_B", "POST", "/spec/documents/rename",
                              {"path": path_b, "subject": "Replay of the waits not loops change"})
    setup("B is renamed", status == 200, texts(body)[:300])
    path_b = body["path"]
    ids = {"A": ro("select id from spec_documents where project_id=? and path=?", (pid, path_a))[0][0],
           "B": ro("select id from spec_documents where project_id=? and path=?", (pid, path_b))[0][0]}
    print(f"project {pid}; A {path_a} ({ids['A']}); B {path_b} ({ids['B']})", flush=True)

    def check(which, path):
        code_, out = api("POST", f"{base}/project/documents/check?path={urllib.parse.quote(path)}")
        print(f"  check {which}: {code_} warnings "
              f"{[g.get('code') for g in (out or {}).get('warnings') or []] if isinstance(out, dict) else out}",
              flush=True)
        return {k: out.get(k) for k in ("blocking", "warnings", "notes", "ready")} if code_ == 200 else {}

    check_before = {"A": check("A before", path_a), "B": check("B before", path_b)}

    # 4. Resubmit A with its drive criterion marked and where / if-cannot-run filled in.
    agent_call("fill_A", "POST", "/spec/documents", {"path": path_a, "document": filled(payload_a, "A")})
    check_after = {"A": check("A after", path_a)}

    # 5. Wait for B's automatic firing, when one starts: a running manager run shows it started,
    # and its event is the end. On the code before the build none starts, and the drive moves on.
    def running():
        code_, out = api("GET", f"{base}/manager/runs/running")
        return code_ == 200 and any((r.get("job") == JOB) for r in (out or {}).get("runs") or [])

    def done():
        return firings_of(ids["B"])

    if done() or poll(lambda: running() or done(), max(1, START_WAIT - (time.time() - state["fire_started"]))):
        print("  a pre-mortem firing on B started: waiting for it to end", flush=True)
        poll(done, FIRING_WAIT, every=3.0)
    else:
        print("  no pre-mortem firing started on B", flush=True)

    # 6. B saved again from the same conversation; the author's context for B as the Hub composes it.
    agent_call("save_B_again", "POST", "/spec/documents", {"path": path_b, "document": copy_of("B")})
    code, context = api("GET", f"{base}/agents/agent-context?agent={AUTHOR}"
                        f"&spec_document={urllib.parse.quote(path_b)}")
    print(f"  author's context for B: {code} ({len(texts(context))} characters)", flush=True)
    state["record"] = {
        "ids": ids,
        "check_before": check_before,
        "check_after": check_after,
        "calls": calls,
        "firings": firings_of(ids["B"]),
        "context": context if code == 200 else None,
    }
    if "--sample-firing" in sys.argv:
        # Fixture-making only: the button's firing, as the Hub records one, for the self-test.
        api("POST", f"{base}/manager/jobs/{JOB}/run", {"path": path_b})
        poll(lambda: [f for f in firings_of(ids["B"]) if f["data"].get("trigger") == "requested"], FIRING_WAIT, 3.0)
        state["sample"] = [f for f in firings_of(ids["B"]) if f["data"].get("trigger") == "requested"]


def setup(name, ok, detail=""):
    if not ok:
        print(f"setup failed: {name} -- {detail}", flush=True)
        raise Stop(name)
    print(f"setup: {name}", flush=True)


def main():
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    proc = start_hub()
    state = {}
    started = time.time()
    try:
        drive(state)
    except Stop:
        pass
    finally:
        if state.get("run"):
            release(state["run"])
        stop_hub(proc)
    rec = state.get("record") or {}
    verdict = judge(rec)
    path = TESTBED / "records.json"
    path.write_text(json.dumps({"recorded_from": f"spec_gaps_drive {STAMP}", "record": rec,
                                "expected": {k: bool(v[1]) for k, v in verdict.items()},
                                "sample_firing": (state.get("sample") or [None])[0]},
                               indent=1, default=str), encoding="utf-8")
    print(f"records written to {path}")
    print(f"\nper-check result ({int(time.time() - started)}s):")
    for key in CHECKS:
        reached, passed, detail = verdict[key]
        print(f"check {key}: reached={'yes' if reached else 'no'} "
              f"failed_at_assertion={'yes' if reached and not passed else 'no'} -- {detail[:600]}")
    bad = [k for k in CHECKS if not verdict[k][1]]
    print(f"\n{len(CHECKS) - len(bad)} passed, {len(bad)} failed  (artefacts: {TESTBED})")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
