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
  3. follow-up turn: a long command, during which the drive freezes the Copilot process for 60+
     min so the SDK sends nothing (`silent-turn-stayed-silent`; the CLI caps a shell wait at 600 s,
     so no prompt can do it). One quiet notice must appear after 60 min; the drive thaws Copilot
     and presses Stop; the turn ends and the notice clears.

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

from s1201_freeze import freeze, harness_pids, thaw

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


def stored_cli(conv):
    """The `provider_session_cli` the conversation's session was stored with, or None."""
    rows = ro("select provider_session_cli from conversations where id=?", (conv,)) if conv else []
    return rows[0]["provider_session_cli"] if rows else None


def over_sdk(conv):
    """What every turn check also requires: the turn ran over the SDK (design D2), so a turn that
    quietly ran over ACP cannot pass. Returns (ok, detail)."""
    cli = stored_cli(conv)
    return (SDK_RUNNER["transport"] == "sdk" and cli == "copilot-sdk",
            f"[runner transport={SDK_RUNNER['transport']!r}, stored session cli={cli!r}; "
            f"needs 'sdk' and 'copilot-sdk']")


def tool_calls(run_id):
    """The (tool, category) of every tool call on the run's timeline (`agent_outputs` tool_use)."""
    found = []
    for row in ro("select payload from agent_outputs where run_id=? and kind='tool_use'", (run_id,)):
        payload = row["payload"]
        payload = json.loads(payload) if isinstance(payload, str) else (payload or {})
        found.append((payload.get("tool"), payload.get("category")))
    return found


def reported_windows(run_id):
    """Every window figure Copilot reported on the run, from what the Hub persisted.

    The SDK's raw `session.usage_info {tokenLimit}` is not stored; what is stored is the context
    sample built from it, a `context_warning` event per reading (and on the run's trace span),
    whose `source` 'copilot_sdk' with `basis` 'provider_context' says `limit_tokens` is Copilot's
    `tokenLimit` as it came (`copilot_sdk.usage_sample`). Those rows, written while the run ran,
    are read here; a raw `tokenLimit` (SDK) or `size` (ACP usage_update) in the run's outputs or
    events is still taken where one was stored."""
    found = set()
    run = ro("select agent, started_at, ended_at from runs where id=?", (run_id,))
    if run:
        start = run[0]["started_at"]
        end = run[0]["ended_at"] or "9999"
        for row in ro("select data from event_logs where event_type='context_warning' and agent=? "
                      "and timestamp >= ? and timestamp <= ?", (run[0]["agent"], start, end)):
            data = json.loads(row["data"]) if isinstance(row["data"], str) else (row["data"] or {})
            limit = data.get("limit_tokens")
            if (data.get("source") == "copilot_sdk" and data.get("basis") == "provider_context"
                    and data.get("status") == "measured" and isinstance(limit, int)):
                found.add(limit)
    for sql in ("select payload d from agent_outputs where run_id=?",
                "select data d from event_logs where data like ?"):
        arg = run_id if "outputs" in sql else f"%{run_id}%"
        for row in ro(sql, (arg,)):
            text = row["d"] if isinstance(row["d"], str) else json.dumps(row["d"])
            try:
                found.update(v for k in ("tokenLimit", "size") for v in find_key(json.loads(text), k)
                             if isinstance(v, int) and v > 1000)
            except ValueError:
                pass
    return sorted(found)


def output_rows(run_id):
    """How many output rows the run has stored, and whether one is its Start-Sleep command."""
    rows = ro("select kind, payload from agent_outputs where run_id=?", (run_id,))
    started = any(r["kind"] == "tool_use" and "Start-Sleep" in str(r["payload"]) for r in rows)
    return len(rows), started


def run_status(run_id):
    rows = ro("select * from runs where id=?", (run_id,))
    row = dict(rows[0]) if rows else {}
    # Credits live on `turn_usage`, not on `runs`.
    usage = ro("select ai_nano_aiu from turn_usage where run_id=?", (run_id,))
    row["ai_nano_aiu"] = usage[0]["ai_nano_aiu"] if usage else None
    return row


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
    SDK_RUNNER["transport"] = transport
    print(f"  runner create -> {code} transport={transport!r} {str(runner)[:200]}", flush=True)
    record("runner-accepts-sdk-transport", code in (200, 201) and transport == "sdk",
           f"POST runners transport=sdk -> {code}, read back transport={transport!r}")
    if code not in (200, 201):
        code, runner = api("POST", f"{base}/runners",
                           {"name": "Copilot ACP", "cli": "copilot", "model": args.model})
        assert code in (200, 201), (code, runner)
        print("  fell back to an ACP runner; every turn check also requires the SDK, so each "
              "fails at its own assertion until the build", flush=True)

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
                        "'hello from the sdk drive'. The Copilot policy on this account blocks the "
                        "agentweave MCP server, so make this call from the shell with `aw-tool "
                        "send_message <args-file>` (see `aw-tool --list`). 3) Finish.")})
    assert code in (200, 201), (code, task)
    code, run = trigger(base, "Work the assigned task now: " + task["title"], task_id=task["id"])
    run_id = run.get("run_id") if isinstance(run, dict) else None
    flow_conv = run.get("conversation_id") if isinstance(run, dict) else None
    started = code in (200, 202) and bool(run_id)
    if not run_id:
        record("flow-turn-starts", False, f"{code} {str(run)[:160]}")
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

    # The session is stored by now, so the SDK condition can be read.
    record("flow-turn-starts", started and over_sdk(flow_conv)[0],
           f"{code} run={run_id} {over_sdk(flow_conv)[1]}")
    sessions = ro("select provider_session_cli, provider_session_id from conversations "
                  "where agent=? order by created_at desc limit 1", (AGENT,))
    cli = sessions[0]["provider_session_cli"] if sessions else None
    record("session-is-an-sdk-session", cli == "copilot-sdk",
           f"stored provider_session_cli={cli!r} (SDK sessions store 'copilot-sdk'; ACP stores 'copilot')")
    record("approval-card-answered", bool(seen) and over_sdk(flow_conv)[0],
           f"cards answered={len(seen)} {over_sdk(flow_conv)[1]}")
    calls = tool_calls(run_id)
    print(f"  timeline tool calls={calls}", flush=True)
    record("timeline-shows-the-tool-calls",
           any(t == "shell" for t, _ in calls) and (any(t and t.endswith("send_message") for t, _ in calls)
                or sum(t == "shell" for t, _ in calls) >= 2)  # aw-tool via shell: MCP is policy-blocked
           and over_sdk(flow_conv)[0],
           f"tool_use rows on the run={calls} {over_sdk(flow_conv)[1]}")
    peer = ro("select count(*) n from messages where recipient=? and content like ?",
              (PEER, "%hello from the sdk drive%"))[0]["n"]
    record("peer-got-the-message", peer >= 1 and over_sdk(flow_conv)[0],
           f"messages to {PEER}: {peer} {over_sdk(flow_conv)[1]}")
    record("credits-recorded", (row.get("ai_nano_aiu") or 0) > 0, f"ai_nano_aiu={row.get('ai_nano_aiu')}")
    _, agents = api("GET", f"{base}/agents")
    usage = next((u for u in find_key(agents, "context_usage") if u), None) or {}
    size = usage.get("limit_tokens") or 0  # the meter's window
    print(f"  context meter={usage}", flush=True)
    reported = reported_windows(run_id)
    print(f"  windows Copilot reported on the run={reported}; meter source={usage.get('source')!r}",
          flush=True)
    record("context-window-above-200k", size > 200_000, f"meter window={size}")
    record("meter-window-equals-the-window-copilot-reported",
           bool(reported) and size == max(reported) and usage.get("source") == "copilot_sdk",
           f"meter window={size} source={usage.get('source')!r}; Copilot reported {reported} "
           f"(read from the run's persisted context_warning samples with source 'copilot_sdk', "
           f"basis 'provider_context': copilot_sdk.usage_sample stores session.usage_info's "
           f"tokenLimit there as it came, the raw event is not stored; needs equal)")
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
    sdk, why = over_sdk(conv)
    record("printing-turn-starts", bool(rid) and sdk, f"{code} run={rid} {why}")
    if rid:
        quiet, final = sample_turn(base, rid, minutes)
        record("printing-turn-no-quiet-notice", final == "completed" and not quiet and sdk,
               f"status={final} quiet samples at minutes={quiet} {why}")
    else:
        record("printing-turn-no-quiet-notice", False, "the turn never started (no run)")
    # Follow-up 2: silent. Copilot CLI caps a shell call's initial_wait at 600 s and then reports
    # "still running" (QA, live, 2026-12-02), and an agent told only to wait polls the shell every
    # 600 s; each of those is activity under FR-11, so no prompt yields 60 silent minutes. The
    # drive makes the silence itself instead: once the long command is running it freezes the
    # Copilot process the SDK spawned (s1201_freeze, NtSuspendProcess), so the SDK sends nothing,
    # the silence of a hung harness. At the notice (or at the end of a shortened turn) it thaws the
    # process and presses Stop; the notice must clear and the turn end.
    seconds = minutes * 60
    code, run, rid = follow_up(
        base,
        "Run this PowerShell command and wait for it to finish, then reply done: "
        f"Start-Sleep -Seconds {seconds + 600}",
        conv,
    )
    sdk, why = over_sdk(conv)
    record("silent-turn-starts", bool(rid) and sdk, f"{code} run={rid} {why}")
    if not rid:
        record("silent-turn-stayed-silent", False, "the turn never started (no run)")
        record("silent-turn-quiet-notice-then-stop", False, "the turn never started (no run)")
        return
    started = wait_for(lambda: output_rows(rid)[1] or None, 5 * MINUTE, 2)
    time.sleep(5)
    pids = harness_pids(HUB_PROC.pid) if started else []
    if not pids:
        record("silent-turn-stayed-silent", False,
               f"command started={bool(started)}; no Copilot process found under the Hub to freeze")
        record("silent-turn-quiet-notice-then-stop", False, "the silence could not be made")
        api("POST", f"{base}/agent/{AGENT}/stop", {})
        return
    freeze(pids)
    frozen_at, rows_at_freeze = time.time(), output_rows(rid)[0]
    print(f"  froze Copilot pids {pids} with {rows_at_freeze} output rows stored", flush=True)
    notices, early, final = [], [], None
    try:
        while time.time() - frozen_at < (minutes + 5) * MINUTE:
            row = run_status(rid)
            _, agents = api("GET", f"{base}/agents")
            quiet = [q for q in find_key(agents, "quiet") if q]
            minute = (time.time() - frozen_at) / MINUTE
            print(f"  frozen t+{minute:5.1f}m status={row.get('status')} "
                  f"quiet={'yes' if quiet else 'no'} rows={output_rows(rid)[0]}", flush=True)
            if row.get("status") not in ("running", "queued", "starting", "pending"):
                final = row.get("status")
                break
            if quiet:
                notices = quiet
                if minute < 59:
                    early.append(round(minute, 1))
                break
            time.sleep(MINUTE)
    finally:
        rows_at_thaw = output_rows(rid)[0]
        silent_for = time.time() - frozen_at
        thaw(pids)
    print(f"  thawed after {silent_for / MINUTE:.1f} min; rows {rows_at_freeze}->{rows_at_thaw}",
          flush=True)
    if final is None:
        api("POST", f"{base}/agent/{AGENT}/stop", {})
        wait_for(lambda: run_status(rid).get("status") not in
                 ("running", "queued", "starting", "pending") or None, 3 * MINUTE, 2)
        final = run_status(rid).get("status")
    _, agents = api("GET", f"{base}/agents")
    cleared = not [q for q in find_key(agents, "quiet") if q]
    short = minutes < 60
    record("silent-turn-stayed-silent",
           rows_at_thaw == rows_at_freeze and (short or silent_for >= 60 * MINUTE),
           f"output rows stored while Copilot was frozen: {rows_at_thaw - rows_at_freeze}; frozen "
           f"{silent_for / MINUTE:.1f} min (needs none stored and, at full length, 60 min; a "
           "failure here is the drive's freeze not holding, not the product)")
    quiet_seconds = [n.get("quiet_seconds") for n in notices if isinstance(n, dict)]
    record("silent-turn-quiet-notice-then-stop",
           (short or (bool(notices) and not early and all((q or 0) >= 3600 for q in quiet_seconds)))
           and final in ("stopped", "cancelled", "interrupted") and cleared and sdk,
           f"notice={notices} early sightings(min)={early} final={final} cleared={cleared} {why}"
           + ("; shortened below 60 minutes, so no notice is due: only Stop and clearing are "
              "checked; a full-length run checks the notice" if short else ""))


SDK_RUNNER = {"transport": None}
HUB_PROC = None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--short", action="store_true", help="the flow task only")
    ap.add_argument("--long-minutes", type=int, default=65,
                    help="length of each follow-up command (65 for the criterion; a short value "
                         "only reaches the checks, it cannot reach the 60-minute quiet notice)")
    ap.add_argument("--model", default="claude-sonnet-5.5",
                    help="a Copilot model with a long-context tier (claude-haiku-4.5 has none: "
                         "its window is 136,000, so context-window-above-200k fails on it)")
    args = ap.parse_args()
    global HUB_PROC
    proc = HUB_PROC = start_hub()
    try:
        drive(args)
    finally:
        stop_hub(proc)
    bad = [r for r in RESULTS if not r[1] or r[2]]
    print(f"\n{len(RESULTS) - len(bad)} passed, {len(bad)} failed  (artefacts: {TMP})")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
