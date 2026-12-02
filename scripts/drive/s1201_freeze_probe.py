"""Throwaway probe for CRTSC-6 (FR-11's silent stretch), 2026-12-02.

Copilot CLI caps a shell call's initial_wait at 600 s, so no prompt yields 60 silent minutes. This
probes the drive's replacement: while the agent's long command runs, freeze the Copilot process
the SDK spawned (NtSuspendProcess), so the SDK truly sends nothing, then thaw it and press Stop.

Runs the real `copilot_sdk.run_turn` on the real installed CLI with a real `QuietWatch`, its
threshold lowered here (only in this process) to QUIET minutes. Prints a timeline of every SDK
event and every notice, and whether the turn survived the freeze.

    py -3.11 scripts/drive/s1201_freeze_probe.py --freeze 660 --quiet 300

Run 2026-12-02 (CLI 1.0.118, claude-haiku-4.5): frozen 660 s with no event, one run_quiet at
300 s, run_quiet_cleared (activity) on thaw, Stop -> interrupted.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys
import tempfile
import time

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "hub"))

from hub import copilot_sdk, quiet_turns  # noqa: E402
from hub.runner_adapters.base import RpcCallbacks, RpcTurnRequest  # noqa: E402
from s1201_freeze import freeze, harness_pids, thaw  # noqa: E402

T0 = time.time()


def say(msg):
    print(f"[{time.time() - T0:7.1f}s] {msg}", flush=True)


async def main(args):
    quiet_turns.QUIET_SECONDS = float(args.quiet)
    work = pathlib.Path(tempfile.mkdtemp(prefix="freeze-probe-"))
    published = []
    events = []
    state = {"stop": False, "frozen": None, "command_seen": None}

    def publish(project_id, kind, data):
        published.append((time.time() - T0, kind))
        say(f"NOTICE {kind} {json.dumps(data)[:160]}")

    watch = quiet_turns.QuietWatch(
        project_id="probe", run_id="run-probe", agent="probe", publish=publish
    )

    async def on_event(event):
        events.append((time.time() - T0, event.kind, (event.content or "")[:80]))
        say(f"event {event.kind}: {(event.content or '')[:80]!r}")
        if event.kind == "tool_use" and "Start-Sleep" in json.dumps(event.payload or {}):
            state["command_seen"] = time.time() - T0

    async def nothing(*a, **k):
        return None

    req = RpcTurnRequest(
        cli=None,
        cwd=str(work),
        env=dict(os.environ),
        prompt=(
            f"Run this PowerShell command and wait for it to finish: Start-Sleep -Seconds "
            f"{args.freeze + 600}. Then reply done."
        ),
        model=args.model,
        resume_session_id=None,
        yolo=True,
        mcp_command=None,
        config_overrides=None,
        permission_mode=None,
        workspace=str(work),
        extra_flags=None,
        restrict_spec_writes=False,
        agent="probe",
        stable_context="You are a probe agent.",
    )
    cb = RpcCallbacks(
        on_event=on_event,
        on_usage=nothing,
        on_accounting=nothing,
        on_session=nothing,
        should_interrupt=lambda: state["stop"],
        request_approval=lambda m, s: asyncio.sleep(0, result=True),
        on_refusal=nothing,
        on_session_missing=nothing,
        quiet=watch,
    )
    turn = asyncio.create_task(copilot_sdk.run_turn(req, cb))
    while state["command_seen"] is None and not turn.done():
        await asyncio.sleep(1)
    if turn.done():
        say(f"turn ended before the command: {turn.result()}")
        return 1
    await asyncio.sleep(5)
    pids = harness_pids(os.getpid())
    say(f"freezing harness pids {pids}")
    freeze(pids)
    frozen_at = time.time() - T0
    before = len(events)
    await asyncio.sleep(args.freeze)
    during = events[before:]
    say(f"thawing after {args.freeze}s; events while frozen: {during}; turn done={turn.done()}")
    thaw(pids)
    thawed_at = time.time() - T0
    await asyncio.sleep(30)
    say("pressing Stop")
    state["stop"] = True
    outcome = await asyncio.wait_for(turn, 120)
    say(f"outcome status={outcome.status} error={outcome.error}")
    print(
        json.dumps(
            {
                "frozen_at": frozen_at,
                "thawed_at": thawed_at,
                "events_while_frozen": during,
                "notices": published,
                "outcome": outcome.status,
                "runner_version": outcome.runner_version,
            },
            indent=1,
        )
    )
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--freeze", type=int, default=660)
    ap.add_argument("--quiet", type=int, default=300)
    ap.add_argument("--model", default="claude-haiku-4.5")
    sys.exit(asyncio.run(main(ap.parse_args())))
