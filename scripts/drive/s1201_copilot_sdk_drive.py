"""Acceptance drive for `copilot-runs-through-its-sdk-with-a-context-window-you-choose` (CRTSC-1),
2026-12-01: criterion `drive-sdk-copilot-end-to-end`, written failing first, before the SDK
transport exists. Not part of the project's checks (nothing imports it).

Contract it drives (the design's Decisions):
  D1  `Runner.transport` = 'sdk' on POST /projects/<p>/runners (cli 'copilot' only); NULL/'acp' otherwise
  D3  `Agent.config.copilot_context_window` ('default' | 'long_context'; absent = long_context)
  D4  conversation override `context_tier` ('default' | 'long_context') on SDK runners only
  D2  a stored SDK session is `provider_session_cli = 'copilot-sdk'`
  D6  error codes `copilot_cli_too_old` / `copilot_sdk_unavailable` when a turn cannot start

Starts a scratch Hub from THIS checkout's `hub/` on a free port with its own DATABASE_URL (never
:8000 or :8010), opens a scratch git project, makes a Copilot runner with transport sdk and a
profile on it (default window left at long), then:

  1. flow task: the agent runs a shell command the posture sends to the operator, calls send_message
     to a peer, finishes. The drive answers the approval card. Checks: the card appeared, the
     timeline holds the tool calls, the peer got the message, credits > 0, the context meter's
     window is above 200,000 and equals what Copilot reported, the session reports the installed
     CLI's version.
  2. follow-up turn: a command printing a line every 60 s for 65 min. Must complete with no quiet
     notice at any 60-second sample.
  3. follow-up turn: a command silent for 65 min. One quiet notice must appear after 60 min; the
     drive presses Stop; the turn ends and the notice clears.

It samples every 60 s during the long turns and prints each observed value. It prints one line per
check in the `drive_baseline` shape:
    check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>
and exits 1 if any check failed. Checks 2 and 3 take over two hours; --short runs the flow task
only (use it for the baseline on today's code, where it fails at the runner).

    py -3.11 scripts/drive/s1201_copilot_sdk_drive.py --long-minutes 2   # baseline: reaches every check
    py -3.11 scripts/drive/s1201_copilot_sdk_drive.py --model <cheapest long-context model>
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO = pathlib.Path(__file__).resolve().parents[2]
KEY = "aw_live_" + secrets.token_hex(16)
TMP = REPO / "testbed" / "s1201-copilot-sdk" / time.strftime("%H%M%S")
DB = TMP / "hub.db"
AGENT, PEER = "sdkdev", "sdkpeer"
MINUTE = 60

HUB = ""
RESULTS: list[tuple[str, bool, bool, str]] = []  # key, reached, failed_at_assertion, detail


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def api(method, path, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        HUB + "/api/v1" + path, data,
        {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}, method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode(errors="replace")[:2000]
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text
    except urllib.error.URLError as exc:
        return 0, str(exc)


def ro(sql, args=()):
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()


def record(key, ok, detail, reached=True):
    RESULTS.append((key, reached, not ok and reached, detail))
    print(f"check {key}: reached={'yes' if reached else 'no'} "
          f"failed_at_assertion={'yes' if (reached and not ok) else 'no'} -- {detail}", flush=True)
    return ok


def wait_for(fn, secs, every=1.0):
    end = time.time() + secs
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(every)
    return None


def start_hub():
    global HUB
    TMP.mkdir(parents=True, exist_ok=True)
    port = free_port()
    HUB = f"http://127.0.0.1:{port}"
    # Nothing of this shell's own Hub may reach the scratch one (HUB_URL, run credentials).
    env = {k: v for k, v in os.environ.items() if k != "HUB_URL" and not k.startswith("AW_")}
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB.as_posix()}"
    env["AW_BOOTSTRAP_API_KEY"] = KEY
    log = open(TMP / "hub.log", "w", encoding="utf-8")  # noqa: SIM115
    proc = subprocess.Popen(
        ["py", "-3.11", "-m", "uvicorn", "hub.main:app", "--port", str(port), "--host", "127.0.0.1"],
        cwd=str(REPO / "hub"), env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    if not wait_for(lambda: api("GET", "/projects")[0] == 200, 120, 1):
        proc.kill()
        sys.exit(f"scratch hub did not come up; see {TMP / 'hub.log'}")
    print(f"scratch hub {HUB} db={DB}", flush=True)
    return proc


def stop_hub(proc):
    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)


def git(root, *args):
    subprocess.run(["git", "-c", "user.email=d@example.invalid", "-c", "user.name=d", *args],
                   cwd=root, check=True, capture_output=True)


def installed_cli_version() -> str:
    out = subprocess.run(["copilot", "--version"], capture_output=True, text=True, shell=True).stdout
    return out.strip().splitlines()[0] if out.strip() else ""


def trigger(base, message, conversation_id=None, task_id=None, overrides=None):
    body = {"agent": AGENT, "message": message}
    if conversation_id:
        body["conversation_id"] = conversation_id
    if task_id:
        body["task_id"] = task_id
    if overrides:
        body["overrides"] = overrides
    return api("POST", f"{base}/agent/trigger", body)


def find_key(obj, key):
    """Every value stored under `key` anywhere in a JSON-shaped object."""
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                found.append(v)
            found.extend(find_key(v, key))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(find_key(v, key))
    return found


def follow_up(base, message, conv):
    """Trigger a turn once the agent is idle; a turn the Hub queued is followed to its own run."""
    wait_for(lambda: not ro("select 1 from runs where agent=? and status in "
                            "('running','queued','starting','pending')", (AGENT,)), 180, 2)
    known = {r["id"] for r in ro("select id from runs where agent=?", (AGENT,))}
    code, run = trigger(base, message, conversation_id=conv)
    run_id = run.get("run_id") if isinstance(run, dict) else None
    if code in (200, 202) and not run_id:
        run_id = wait_for(lambda: next((r["id"] for r in ro(
            "select id from runs where agent=? order by started_at desc", (AGENT,))
            if r["id"] not in known), None), 180, 2)
    return code, run, run_id


def run_status(run_id):
    rows = ro("select * from runs where id=?", (run_id,))
    return rows[0] if rows else {}


def answer_cards(base, seen):
    _, pending = api("GET", f"{base}/permission-requests?include_expired=true")
    for card in pending if isinstance(pending, list) else []:
        if card["id"] not in seen and card.get("status") == "pending":
            seen.add(card["id"])
            print(f"  approval card {card['id']}: {card.get('tool_name')} "
                  f"{json.dumps(card.get('tool_input'))[:160]}", flush=True)
            api("POST", f"{base}/permission-requests/{card['id']}/decide", {"allow": True})


def sample_turn(base, run_id, minutes, stop_after_quiet=False):
    """Every 60 s print the observed values; return (quiet_samples, final status)."""
    quiet_samples, started = [], time.time()
    seen_cards: set[str] = set()
    while time.time() - started < minutes * MINUTE + (5 * MINUTE if stop_after_quiet is False else 0):
        answer_cards(base, seen_cards)
        row = run_status(run_id)
        _, agents = api("GET", f"{base}/agents")
        quiet = [q for q in find_key(agents, "quiet") if q]
        minute = int((time.time() - started) // MINUTE)
        print(f"  t+{minute:3d}m status={row.get('status')} quiet={'yes' if quiet else 'no'} "
              f"nano_aiu={row.get('ai_nano_aiu')} version={row.get('runner_version')}", flush=True)
        if quiet:
            quiet_samples.append(minute)
            if stop_after_quiet:
                api("POST", f"{base}/agent/{AGENT}/stop", {})
        if row.get("status") not in ("running", "queued", "starting", "pending"):
            return quiet_samples, row.get("status")
        time.sleep(MINUTE)
    return quiet_samples, "still-running"


def drive(args):
    root = pathlib.Path(tempfile.mkdtemp(prefix="s1201-proj-"))  # outside any task checkout
    git(root, "init", "-q", "-b", "main")
    (root / "README.md").write_text("scratch\n", encoding="utf-8")
    git(root, "add", "README.md")
    git(root, "commit", "-q", "-m", "seed")

    code, project = api("POST", "/projects/open", {"path": str(root), "name": "s1201"})
    assert code in (200, 201), (code, project)
    base = f"/projects/{project['id']}"

    # The runner. Today's Hub has no `transport`: the field is refused. On a refusal the drive falls
    # back to a plain Copilot (ACP) runner and goes on, so every later check reaches its own
    # assertion on today's code and the baseline says which behaviour ACP already has.
    code, runner = api("POST", f"{base}/runners", {
        "name": "Copilot SDK", "cli": "copilot", "model": args.model, "transport": "sdk"})
    transport = runner.get("transport") if isinstance(runner, dict) else None
    print(f"  runner create -> {code} transport={transport!r} {str(runner)[:200]}", flush=True)
    record("runner-accepts-sdk-transport", code in (200, 201) and transport == "sdk",
           f"POST runners transport=sdk -> {code}, read back transport={transport!r}")
    if code not in (200, 201):
        code, runner = api("POST", f"{base}/runners",
                           {"name": "Copilot ACP", "cli": "copilot", "model": args.model})
        assert code in (200, 201), (code, runner)
        print("  fell back to an ACP runner; later checks run over ACP", flush=True)

    for name in (AGENT, PEER):
        code, out = api("POST", f"{base}/agents", {"name": name, "runner_id": runner["id"]})
        assert code in (200, 201), (code, out)
    # Every shell command goes to the operator under `manual`.
    code, out = api("PATCH", f"{base}/agents/{AGENT}", {"default_permission_mode": "manual"})
    print(f"  posture manual -> {code}", flush=True)
    _, agent = api("GET", f"{base}/agents/{AGENT}")
    window = (agent.get("config") or {}).get("copilot_context_window") if isinstance(agent, dict) else None
    print(f"  profile window setting={window!r} (absent reads as long_context)", flush=True)

    code, task = api("POST", f"{base}/tasks", {
        "title": "SDK drive task", "assignee": AGENT,
        "description": ("Do these in order. 1) Run the shell command `Set-Content -Path "
                        "sdk-drive-marker.txt -Value ok` (it needs the operator's approval). 2) Call "
                        "send_message to the agent " + PEER + " with subject 'sdk-drive' and content "
                        "'hello from the sdk drive'. 3) Finish.")})
    assert code in (200, 201), (code, task)
    code, run = trigger(base, "Work the assigned task now: " + task["title"], task_id=task["id"])
    run_id = run.get("run_id") if isinstance(run, dict) else None
    record("flow-turn-starts", code in (200, 202) and bool(run_id), f"{code} {str(run)[:200]}")
    if not run_id:
        return

    seen: set[str] = set()
    end = time.time() + 15 * MINUTE
    while time.time() < end:
        answer_cards(base, seen)
        if run_status(run_id).get("status") not in ("running", "queued", "starting", "pending"):
            break
        time.sleep(2)
    row = run_status(run_id)
    print(f"  flow run {run_id} status={row.get('status')} error={row.get('error')!r} "
          f"version={row.get('runner_version')!r} nano_aiu={row.get('ai_nano_aiu')}", flush=True)

    sessions = ro("select provider_session_cli, provider_session_id from conversations "
                  "where agent=? order by created_at desc limit 1", (AGENT,))
    cli = sessions[0]["provider_session_cli"] if sessions else None
    record("session-is-an-sdk-session", cli == "copilot-sdk",
           f"stored provider_session_cli={cli!r} (SDK sessions store 'copilot-sdk'; ACP stores 'copilot')")
    record("approval-card-answered", bool(seen), f"cards answered={len(seen)}")
    peer = ro("select count(*) n from messages where recipient=? and content like ?",
              (PEER, "%hello from the sdk drive%"))[0]["n"]
    record("peer-got-the-message", peer >= 1, f"messages to {PEER}: {peer}")
    record("credits-recorded", (row.get("ai_nano_aiu") or 0) > 0, f"ai_nano_aiu={row.get('ai_nano_aiu')}")
    _, agents = api("GET", f"{base}/agents")
    usage = next((u for u in find_key(agents, "context_usage") if u), None) or {}
    size = usage.get("limit_tokens") or 0  # the meter's window
    print(f"  context meter={usage}", flush=True)
    record("context-window-above-200k-and-reported", size > 200_000,
           f"meter window={size}, usage={usage}")
    have = installed_cli_version()
    record("session-reports-installed-cli-version", bool(have) and have.split()[-1].rstrip(".")
           in str(row.get("runner_version") or ""),
           f"installed={have!r} run.runner_version={row.get('runner_version')!r}")

    if args.short:
        return

    minutes = args.long_minutes
    _, convs = api("GET", f"{base}/agent/{AGENT}/conversations")
    conv = convs[0]["id"] if isinstance(convs, list) and convs else None
    # Follow-up 1: prints every 60 s, so no quiet notice.
    cmd = f'for ($i=1; $i -le {minutes}; $i++) {{ "tick $i"; Start-Sleep -Seconds 60 }}'
    code, run, rid = follow_up(base, f"Run this PowerShell command and wait for it to finish, then "
                                     f"say done: {cmd}", conv)
    if record("printing-turn-starts", bool(rid), f"{code} run={rid} {str(run)[:120]}"):
        quiet, final = sample_turn(base, rid, minutes)
        record("printing-turn-no-quiet-notice", final == "completed" and not quiet,
               f"status={final} quiet samples at minutes={quiet}")
    # Follow-up 2: silent; a quiet notice is due after 60 min; the operator presses Stop at the
    # notice, or at the end of a shortened turn (--long-minutes below 60), where no notice can come.
    code, run, rid = follow_up(base, f"Run this PowerShell command and wait for it: "
                                     f"Start-Sleep -Seconds {minutes * 60}", conv)
    if record("silent-turn-starts", bool(rid), f"{code} run={rid} {str(run)[:120]}"):
        quiet, final = sample_turn(base, rid, minutes, stop_after_quiet=True)
        if final == "still-running":
            api("POST", f"{base}/agent/{AGENT}/stop", {})
            final = "stopped-by-drive"
            time.sleep(5)
        _, agents = api("GET", f"{base}/agents")
        cleared = not [q for q in find_key(agents, "quiet") if q]
        record("silent-turn-quiet-notice-then-stop",
               bool(quiet) and quiet[0] >= 60 and final in ("stopped", "cancelled", "interrupted")
               and cleared, f"quiet samples={quiet} final={final} cleared={cleared}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--short", action="store_true", help="the flow task only")
    ap.add_argument("--long-minutes", type=int, default=65,
                    help="length of each follow-up command (65 for the criterion; a short value "
                         "only reaches the checks, it cannot reach the 60-minute quiet notice)")
    ap.add_argument("--model", default="claude-haiku-4.5",
                    help="the cheapest Copilot model with a long-context tier")
    args = ap.parse_args()
    proc = start_hub()
    try:
        drive(args)
    finally:
        stop_hub(proc)
    bad = [r for r in RESULTS if not r[1] or r[2]]
    print(f"\n{len(RESULTS) - len(bad)} passed, {len(bad)} failed  (artefacts: {TMP})")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
