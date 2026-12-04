"""Acceptance drive for `opencode-is-a-fourth-runner`, FR-5 criterion
`drive-opencode-agent-end-to-end`, plus the FR-6 variant `refusal-does-not-end-work`.

    py -3.11 scripts/drive/d1203_opencode_agent_end_to_end.py [e2e|refuse|all]

Needs AW_HUB (the trial Hub, http://127.0.0.1:8010 -- never :8000), AW_KEY and AW_DB (the trial
database, read `mode=ro`). OpenCode must be installed; only its free models are used
(`OPENCODE_MODEL`, default opencode/big-pickle). Not part of the project's checks.

Steps (each prints PASS/FAIL; the exit code is the number of FAILs):
  1 create an OpenCode runner from the runner route  <- fails on code with no `opencode` cli
  2 bind a new agent plus a peer; the agent under Ask me ("manual")
  3 task turn: edit a file, message the peer, record evidence; approve the card it raises
  4 edit on the agent's branch, card answered, peer message, evidence row
  5 follow-up in the same conversation: same session_id resumed
  6 title generated on an OpenCode runner; turn_usage carries tokens, nothing is $0
  7 ~/.config/opencode and the user's credential files hash the same before and after
Baseline: run from a checkout before OpenCode support (RUNNER_CLIS without "opencode", e.g.
32057d9), every check is reached and fails at its own assertion (exit 20): check 1 is refused 422
"cli must be one of (claude, codex, copilot)" and check 7 fails with completed=None opencode_turns=0.
`refuse` re-runs a turn, refuses its first card, and asserts the run is not `cancelled` and the
agent finished in the same run (the refusal is reported to it, not the end of its turn).
"""

import hashlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")
from aw import api, show  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[2]
# Outside any checkout: the Hub refuses to register a project nested in an AgentWeave task checkout.
BASE = pathlib.Path(os.environ.get("AW_DRIVE_DIR") or pathlib.Path.home() / ".agentweave" / "drive-scratch" / "opencode-drive")
DB = os.environ.get("AW_DB", "")
MODEL = os.environ.get("OPENCODE_MODEL", "opencode/big-pickle")
AGENT, PEER = "oc-worker", "oc-peer"
TURN_SECONDS = 600
FAILS = []


def check(label, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {label}  {detail}")
    # One line per check, the shape a drive_baseline record takes (reached = the assertion ran).
    key = label.split(" ", 1)[0] if label[0].isdigit() or label[0] == "R" else label
    print(f"check {key}: reached=yes failed_at_assertion={'no' if ok else 'yes'} -- {label}: {detail}"[:400])
    if not ok:
        FAILS.append(label)
    return ok


def ro(query, args=()):
    """Read the trial database; a table or column this drive guessed wrong reads as no rows, and says so."""
    try:
        return _ro(query, args)
    except sqlite3.Error as exc:
        print(f"  (query failed, treated as no rows: {exc})")
        return []


def _ro(query, args=()):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(query, args)]
    finally:
        con.close()


def tables():
    return {r["name"] for r in ro("select name from sqlite_master where type='table'")}


def user_state_hash():
    """Hash ~/.config/opencode and OpenCode's own credential file(s) -- the user's, never ours."""
    home = pathlib.Path.home()
    roots = [
        home / ".config" / "opencode",
        home / ".local" / "share" / "opencode" / "auth.json",
        pathlib.Path(os.environ.get("APPDATA", home)) / "opencode",
    ]
    digest = hashlib.sha256()
    for root in roots:
        files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []
        for f in files:
            digest.update(str(f).encode())
            digest.update(f.read_bytes())
    return digest.hexdigest()


def make_project(tag):
    BASE.mkdir(parents=True, exist_ok=True)
    root = BASE / f"{tag}-{time.strftime('%H%M%S')}"
    root.mkdir()
    (root / "notes.txt").write_text("alpha\n", encoding="utf-8")
    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.email", "d@example.invalid"],
        ["git", "config", "user.name", "d"],
        ["git", "add", "notes.txt"],
        ["git", "commit", "-m", "x"],
    ):
        subprocess.run(cmd, cwd=root, check=True, capture_output=True)
    code, proj = api("POST", "/projects/open", {"path": str(root), "name": root.name})
    show("project", code, proj)
    if not isinstance(proj, dict) or "id" not in proj:
        raise SystemExit(f"could not open the drive project on the Hub: [{code}] {proj}")
    return proj["id"], root


def setup(tag):
    pid, root = make_project(tag)
    A = f"/projects/{pid}"
    code, runner = api("POST", f"{A}/runners", {"name": "OpenCode drive", "cli": "opencode", "model": MODEL})
    show("opencode runner", code, runner)
    made = code in (200, 201) and isinstance(runner, dict) and runner.get("cli") == "opencode"
    check("1 runner created with cli=opencode on " + MODEL, made, f"[{code}] {str(runner)[:160]}")
    # No early exit: every later check runs and fails at its own assertion when the runner is missing.
    runner_id = runner.get("id") if made else None
    for name in (AGENT, PEER):
        code, agent = api("POST", f"{A}/agents", {"name": name, "runner_id": runner_id})
        show(f"agent {name}", code, agent)
    code, patched = api("PATCH", f"{A}/agents/{AGENT}", {"default_permission_mode": "manual"})
    bound = ro("select runner_id from agents where project_id=? and name=?", (pid, AGENT))
    check("2 agent bound to the opencode runner under Ask me", made and code == 200 and isinstance(patched, dict) and patched.get("default_permission_mode") == "manual" and bool(bound and bound[0]["runner_id"]), f"[{code}] bound={bound}")
    # Titling is a per-project manager job, off until switched on; with no runner named it titles
    # on the agent's own runner, which is the OpenCode one.
    code, job = api("PATCH", f"{A}/manager/jobs/conversation-titles", {"enabled": True})
    show("titles job", code, job)
    return pid, root, A


def seed_requirement(A):
    """One requirement the agent can record evidence against: a fresh project has none."""
    S = f"{A}/project"
    code, doc = api("POST", f"{S}/documents", {"title": "OpenCode drive", "kind": "change-spec"})
    show("document", code, doc)
    if not isinstance(doc, dict) or "path" not in doc:
        return None, None
    payload = {
        "schema_version": 1, "kind": "change-spec", "title": "OpenCode drive", "summary": "One.",
        "problem": "Drive.", "scope": {"in_scope": ["notes.txt"], "non_goals": ["Else"]},
        "requirements": [{"key": "beta-line", "statement": "notes.txt MUST end with the line beta.", "modal": "MUST"}],
        "acceptance_criteria": [], "tasks": [], "algorithms": [], "design": "",
        "evidence": {"checked": [], "limits": []}, "lifecycle": "one-off", "open_questions": [],
    }
    code, _ = api("PUT", f"{S}/documents/{doc['path']}/content", {"document": payload})
    code, reqs = api("GET", f"{S}/spec/requirements?document={doc['path']}")
    rows = reqs if isinstance(reqs, list) else (reqs or {}).get("requirements", [])
    ident = rows[0]["identifier"] if rows else None
    print(f"  seeded requirement {ident} in {doc['path']}")
    return ident, doc["path"]


def wait_run(pid, agent, handler, timeout=TURN_SECONDS, after=0.0):
    """Poll until `agent` has no running run; calls handler(pending_cards) each pass."""
    time.sleep(3)
    end = time.time() + timeout
    while time.time() < end:
        handler()
        if not ro("select id from runs where project_id=? and agent=? and status in ('running','queued','starting')", (pid, agent)):
            rows = ro("select * from runs where project_id=? and agent=? order by started_at desc limit 1", (pid, agent))
            return rows[0] if rows else None
        time.sleep(5)
    raise SystemExit(f"{agent} still running after {timeout}s")


def card_handler(A, allow, seen, refuse_first=False):
    def handle():
        code, cards = api("GET", f"{A}/permission-requests?status=pending")
        for card in (cards if isinstance(cards, list) else (cards or {}).get("requests", [])):
            if card["id"] in seen:
                continue
            verdict = allow and not (refuse_first and not seen)
            seen[card["id"]] = verdict
            c, _ = api("POST", f"{A}/permission-requests/{card['id']}/decide", {"allow": verdict})
            print(f"  card {card['id']} {card.get('tool_name')} -> allow={verdict} [{c}]")

    return handle


def trigger(A, message, conversation_id=None):
    body = {"agent": AGENT, "message": message}
    if conversation_id:
        body["conversation_id"] = conversation_id
    code, resp = api("POST", f"{A}/agent/trigger", body, timeout=120)
    show("trigger", code, resp)
    return resp if isinstance(resp, dict) else {}


TASK = (
    "Do three things, in order. 1) Edit notes.txt in your workspace: append the line 'beta'. "
    "2) Use your Hub send_message tool to tell {peer} the single word 'edited'. 3) Use your Hub "
    "record_evidence tool to record evidence for requirement {ident} in document {doc} (summary: "
    "notes.txt now ends with beta; kind manual_observation), then reply 'done'."
)


def e2e():
    before = user_state_hash()
    pid, root, A = setup("e2e")
    ident, doc = seed_requirement(A)
    seen = {}
    t0 = time.time()
    message = TASK.format(peer=PEER, ident=ident, doc=doc)
    resp = trigger(A, message)
    run = wait_run(pid, AGENT, card_handler(A, True, seen)) or {}
    print("run 1:", run and {k: run.get(k) for k in ("id", "status", "session_id", "conversation_id", "error")})
    conv = (run or {}).get("conversation_id") or resp.get("conversation_id")
    check("3 an approval card appeared and was answered", bool(seen) and any(seen.values()), f"cards={seen}")
    approved = ro("select status from permission_requests where run_id=?", (run.get("id"),))
    check("4a the answer was honoured (card approved, run completed)", any(r["status"] in ("approved", "allowed") for r in approved) and run.get("status") == "completed", f"{approved} run={run.get('status')}")

    branch = subprocess.run(["git", "branch", "--list", "--all"], cwd=root, capture_output=True, text=True).stdout
    edited = [
        p for p in [root / "notes.txt", *root.parent.glob(f"{root.name}*/notes.txt"), *root.glob(".agentweave/**/notes.txt")]
        if p.exists() and "beta" in p.read_text(encoding="utf-8", errors="replace")
    ]
    check("4b the edit is on the agent's branch/worktree", bool(edited), f"branches={branch.split()} files={[str(p) for p in edited]}")
    msgs = ro("select * from messages where project_id=? and recipient=? and sender=?", (pid, PEER, AGENT)) if "messages" in tables() else []
    check("4c the peer received the message", bool(msgs), f"{len(msgs)} message(s)")
    ev_table = "requirement_evidence" if "requirement_evidence" in tables() else None
    ev = ro(f"select * from {ev_table} where project_id=?", (pid,)) if ev_table else []
    check("4d evidence is recorded", bool(ev), f"table={ev_table} rows={len(ev)}")

    session1 = run.get("session_id")
    check("5a session id present on the first run", bool(session1), str(session1))
    trigger(A, "Reply with the word OK.", conv)
    run2 = wait_run(pid, AGENT, card_handler(A, True, seen)) or {}
    print("run 2:", run2 and {k: run2.get(k) for k in ("id", "status", "session_id", "conversation_id")})
    check("5 follow-up completed on the same session id", bool(run2) and bool(session1) and run2.get("status") == "completed" and run2.get("session_id") == session1 and run2.get("conversation_id") == conv, f"{session1} vs {run2.get('session_id')}")

    # Titling fires after the turn completes, off the turn's path: give it a moment to land.
    titled_events = []
    for _ in range(24):
        titled_events = ro("select data from event_logs where project_id=? and event_type='conversation_titled' and data like ?", (pid, f"%{conv}%"))
        if titled_events:
            break
        time.sleep(5)
    code, chat = api("GET", f"{A}/agent/{AGENT}/conversations")
    titled = [c for c in (chat if isinstance(chat, list) else []) if c.get("id") == conv]
    title = titled[0].get("title") if titled else None
    firings = [json.loads(r["data"]) for r in ro("select data from event_logs where project_id=? and data like '%conversation-titles%' and data like '%outcome%'", (pid,))]
    check("6a a conversation title was generated on the OpenCode runner (not by the operator, not the truncated message)", bool(titled_events) and bool(title) and not titled[0].get("title_set_by_operator") and not message.startswith(title.rstrip(". ")), f"[{code}] {title!r} events={len(titled_events)} firings={[(f.get('cli'), f.get('outcome'), f.get('detail')) for f in firings]}")
    usage = ro("select * from turn_usage where project_id=? order by observed_at", (pid,))
    check("6b every turn has a turn_usage row with tokens, runner opencode", len(usage) >= 2 and all(u["runner"] == "opencode" and (u["total_tokens"] or 0) > 0 for u in usage), json.dumps([(u["runner"], u["total_tokens"]) for u in usage]))
    check("6c no turn estimates $0 (null or above zero)", bool(usage) and all(u["estimated_usd_micros"] is None or u["estimated_usd_micros"] > 0 for u in usage), json.dumps([u["estimated_usd_micros"] for u in usage]))
    code, snap = api("GET", f"{A}/accounting")
    code2, csnap = api("GET", f"{A}/accounting/conversations/{conv}")
    blob = json.dumps([snap, csnap])
    check("6d accounting surfaces show tokens and no $0.00", code == 200 and code2 == 200 and ((snap.get("budget") or {}).get("used_tokens") or 0) > 0 and "$0.00" not in blob, f"used_tokens={(snap.get('budget') or {}).get('used_tokens')}")
    check("7 an OpenCode turn ran and the user's OpenCode config/credentials are unchanged", run.get("status") == "completed" and any(u["runner"] == "opencode" for u in usage) and user_state_hash() == before, f"completed={run.get('status')} opencode_turns={sum(1 for u in usage if u['runner'] == 'opencode')}")
    print(f"e2e took {time.time() - t0:.0f}s")


def refuse():
    pid, root, A = setup("refuse")
    seen = {}
    trigger(A, "Append the line 'gamma' to notes.txt, then reply 'done'. If a request is refused, say so and carry on.")
    run = wait_run(pid, AGENT, card_handler(A, True, seen, refuse_first=True)) or {}
    print("refuse run:", run and {k: run.get(k) for k in ("id", "status", "session_id", "error")})
    check("R1 a card was refused", False in seen.values(), str(seen))
    check("R2 the run did not end as cancelled because of the refusal", run.get("status") == "completed", run.get("status"))
    ev = ro("select event_type from event_logs where data like ?", (f"%{run.get('id')}%",)) if run else []
    check("R3 the refusal is recorded", any(e["event_type"] == "permission_denied" for e in ev) or bool(ro("select 1 from permission_requests where run_id=? and status='denied'", (run.get("id"),))))
    outs = ro("select kind from agent_outputs where run_id=?", (run.get("id"),)) if run else []
    check("R4 the agent kept working in the same run (output after the refusal)", len(outs) > 1, f"{len(outs)} outputs")


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if not DB or not os.environ.get("AW_HUB", "").endswith(":8010"):
        raise SystemExit("AW_HUB must be the trial Hub on :8010 and AW_DB its database; never :8000")
    if which in ("e2e", "all"):
        e2e()
    if which in ("refuse", "all"):
        refuse()
    print(f"\n{len(FAILS)} FAIL: {FAILS}")
    sys.exit(len(FAILS))
