"""Record what OpenCode's official SDK delivers while a command prints steadily.

`opencode-is-a-fourth-runner`, spike OCFR-10 (prerequisite of OCFR-4's criterion
`streamed-output-is-activity`). Over ACP, OpenCode v2.4.4 sends nothing while a command runs
(`acp-printing.jsonl`). This drives the same printer through `@opencode/sdk`, the release's
documented SDK, and records every event its `events.subscribe()` yields.

    py -3.11 -I hub/tests/fixtures/opencode/record_sdk.py              # about 3-4 minutes
    py -3.11 -I hub/tests/fixtures/opencode/record_sdk.py --sdk-dir D   # reuse an install in D

It installs `@opencode/sdk` (pinned to the installed `opencode --version`) with npm into a fresh
temporary directory, copies `record_sdk.mjs` beside it, and runs that with node. The SDK hosts
OpenCode in-process; its home is a throwaway XDG home under the same temporary root, configured as
`record_acp.py` configures an agent's (every permission `ask`, the repository's config off), so
nothing reads or writes the user's own OpenCode home. The model is `scripted_model.py`, a local OpenAI-compatible endpoint that asks for the printer
and then says DONE (OpenCode's free models refused with `provider.free-limit` on 2026-12-04, and
this machine holds no sign-in); `--model opencode/<free model>` uses a real one instead.

Writes `sdk-printing.jsonl` beside this file, one `{"dir", "t", ...}` line per event or call, the
temporary root replaced by `<T>` and the workspace by `<WS>`, and prints the measured gaps.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scripted_model import ScriptedModel  # noqa: E402

HERE = Path(__file__).resolve().parent
MODEL = "scripted/scripted"
OUT = HERE / "sdk-printing.jsonl"
TICKS = 150

TICK = (
    f"import time\nfor i in range({TICKS}):\n    print('tick', i, flush=True)\n    time.sleep(1)\n"
)


def opencode_version() -> str:
    exe = shutil.which("opencode") or "opencode"
    out = subprocess.run([exe, "--version"], capture_output=True, text=True, check=True).stdout
    return out.strip().lstrip("v").split()[-1].lstrip("v")


def install_sdk(target: Path, version: str) -> None:
    target.mkdir(parents=True, exist_ok=True)
    (target / "package.json").write_text(
        json.dumps({"name": "aw-sdk-probe", "private": True, "type": "module"}), encoding="utf-8"
    )
    npm = shutil.which("npm") or "npm"
    subprocess.run(
        [npm, "install", "--no-audit", "--no-fund", f"@opencode/sdk@{version}"],
        cwd=str(target),
        check=True,
    )


def home_env(root: Path, ws: Path, provider: Dict[str, Any]) -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("XDG_", "OPENCODE_", "AW_", "HUB_"))
    }
    home = root / "home-printing"
    for part, var in (
        ("config", "XDG_CONFIG_HOME"),
        ("data", "XDG_DATA_HOME"),
        ("state", "XDG_STATE_HOME"),
        ("cache", "XDG_CACHE_HOME"),
    ):
        (home / part).mkdir(parents=True, exist_ok=True)
        env[var] = str(home / part)
    config = {
        "$schema": "https://opencode.ai/config.json",
        "permission": {"*": "ask"},
        "compaction": {"auto": True},
        "autoupdate": False,
        "share": "disabled",
    }
    if provider:
        config["provider"] = provider
    cfg_dir = home / "config" / "opencode"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "opencode.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
    env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    env["AW_SDK_WS"] = str(ws)
    env["AW_SDK_DB"] = str(home / "data" / "sdk.db")
    env["AW_SDK_MODEL"] = MODEL
    env["AW_SDK_PROMPT"] = (
        f'Run exactly this shell command once and wait for it to finish: "{sys.executable}" tick.py '
        "(it takes about two and a half minutes). Use a timeout of 300000 ms. Then reply DONE."
    )
    return env


def scrub(value: Any, root: str, ws: str) -> Any:
    if isinstance(value, str):
        for needle, mark in ((ws, "<WS>"), (root, "<T>")):
            for form in (needle, needle.replace("\\", "\\\\"), needle.replace("\\", "/")):
                value = value.replace(form, mark)
        return value
    if isinstance(value, list):
        return [scrub(v, root, ws) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v, root, ws) for k, v in value.items()}
    return value


def summarise(lines: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The printing window is from the shell tool's call to its result."""
    recv = [(i + 1, e) for i, e in enumerate(lines) if e["dir"] == "recv"]
    start = end = None
    for n, e in recv:
        ev = e["event"]
        typ = ev.get("type")
        if start is None and typ in ("session.tool.called", "session.shell.started"):
            start = (n, e["t"])
        if start is not None and typ in ("session.tool.success", "session.tool.failed"):
            end = (n, e["t"])
            break
    inside = [(n, e["t"]) for n, e in recv if start and end and start[0] <= n <= end[0]]
    gaps = [(b[1] - a[1], a[0], b[0]) for a, b in zip(inside, inside[1:], strict=False)]
    longest = max(gaps, default=(0.0, None, None))
    types: Dict[str, int] = {}
    for n, e in recv:
        if start and end and start[0] < n < end[0]:
            typ = e["event"].get("type")
            types[typ] = types.get(typ, 0) + 1
    return {
        "events": len(recv),
        "printing_window": {"from_line": start and start[0], "to_line": end and end[0]},
        "printing_seconds": round(end[1] - start[1], 3) if start and end else None,
        "longest_gap_s": round(longest[0], 3),
        "longest_gap_lines": [longest[1], longest[2]],
        "event_types_inside_window": types,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sdk-dir", type=Path, help="reuse an existing @opencode/sdk install")
    parser.add_argument("--model", default=MODEL, help=f"<provider>/<model> (default {MODEL})")
    args = parser.parse_args()
    version = opencode_version()
    root = Path(tempfile.mkdtemp(prefix="aw-oc-sdk-"))
    try:
        sdk = args.sdk_dir or root / "sdk"
        if not (sdk / "node_modules" / "@opencode" / "sdk").exists():
            install_sdk(sdk, version)
        ws = root / "ws-printing"
        ws.mkdir(parents=True)
        (ws / "tick.py").write_text(TICK, encoding="utf-8")
        driver = sdk / "record_sdk.mjs"
        shutil.copyfile(HERE / "record_sdk.mjs", driver)
        raw = root / "raw.jsonl"
        scripted = None
        if args.model == MODEL:
            scripted = ScriptedModel(f'"{sys.executable}" tick.py')
        env = home_env(root, ws, scripted.provider_config() if scripted else {})
        env["AW_SDK_OUT"] = str(raw)
        env["AW_SDK_MODEL"] = args.model
        node = shutil.which("node") or "node"
        try:
            subprocess.run([node, str(driver)], cwd=str(sdk), env=env, check=True, timeout=1500)
        finally:
            if scripted:
                scripted.close()
        sdk_version = json.loads(
            (sdk / "node_modules" / "@opencode" / "sdk" / "package.json").read_text(
                encoding="utf-8"
            )
        )["version"]
        lines = [json.loads(x) for x in raw.read_text(encoding="utf-8").splitlines() if x.strip()]
        lines = [scrub(e, str(root), str(ws)) for e in lines]
        with OUT.open("w", encoding="utf-8", newline="\n") as f:
            for e in lines:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        summary = {"opencode": version, "sdk": sdk_version, "model": args.model, **summarise(lines)}
        if scripted:
            summary["model_requests"] = [
                {k: v for k, v in r.items() if k != "t"} for r in scripted.requests
            ]
        print(json.dumps(summary, indent=2))
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
