"""Record what the real `opencode run --format json` prints, for the OpenCode transport choice.

`opencode-is-a-fourth-runner`, spike OCFR-9 (prerequisite of OCFR-4's re-plan). Over ACP,
OpenCode v2.4.4 sends nothing while a command runs (`acp-printing.jsonl`); this asks whether its
non-interactive `run --format json` mode streams a running command's output instead.

Every scenario runs in a throwaway XDG home under a fresh temporary directory, configured as
`record_acp.py` configures one (as the Hub configures an agent's home: every permission `ask`,
compaction on, the repository's config off), on OpenCode's free `opencode/big-pickle`, with
`--standalone` so the run uses a private server in that home rather than a background service
started elsewhere. Nothing here reads or writes the user's own OpenCode home.

    py -3.11 -I hub/tests/fixtures/opencode/record_run_json.py [scenario ...]   # all: ~6 minutes

Each scenario writes `run-json-<scenario>.jsonl` beside this file. Its first line is
`{"dir": "send", "t": 0, "argv": [...]}`, the command as run; every later line is
`{"dir": "recv", "stream": "stdout"|"stderr", "t": <seconds since spawn>, "raw": <the line as
printed>}`, in arrival order, with the temporary root replaced by `<T>` and the workspace by
`<WS>`. `run-json-summary.json` collects what each scenario established.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
MODEL = "opencode/big-pickle"
SUMMARY = HERE / "run-json-summary.json"
TICKS = 150

TICK_SCRIPT = (
    "import sys, time\n"
    f"for i in range({TICKS}):\n"
    "    print('tick', i, flush=True)\n"
    "    time.sleep(1)\n"
)


def opencode_exe() -> str:
    """The OpenCode binary itself: npm's .CMD shim would re-quote the prompt through cmd.exe."""
    found = shutil.which("opencode") or "opencode"
    if found.lower().endswith((".cmd", ".bat")):
        exe = Path(found).parent / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
        if exe.exists():
            return str(exe)
    return found


class Run:
    def __init__(self, root: Path, name: str) -> None:
        self.root = root
        self.name = name
        self.home = root / f"home-{name}"
        self.ws = root / f"ws-{name}"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("XDG_", "OPENCODE_", "AW_", "HUB_"))
        }
        for part, var in (
            ("config", "XDG_CONFIG_HOME"),
            ("data", "XDG_DATA_HOME"),
            ("state", "XDG_STATE_HOME"),
            ("cache", "XDG_CACHE_HOME"),
        ):
            (self.home / part).mkdir(parents=True, exist_ok=True)
            self.env[var] = str(self.home / part)
        cfg_dir = self.home / "config" / "opencode"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        config: Dict[str, Any] = {
            "$schema": "https://opencode.ai/config.json",
            "permission": {"*": "ask"},
            "compaction": {"auto": True},
            "autoupdate": False,
            "share": "disabled",
        }
        (cfg_dir / "opencode.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
        self.env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
        self.env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
        self.env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
        self.log: List[Dict[str, Any]] = []
        self.lock = threading.Lock()
        self.t0 = 0.0

    def _pump(self, stream: Any, label: str) -> None:
        for raw in iter(stream.readline, b""):
            t = round(time.monotonic() - self.t0, 3)
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            with self.lock:
                self.log.append({"dir": "recv", "stream": label, "t": t, "raw": line})
            if os.environ.get("RECORD_DEBUG"):
                print(f"{t:8.3f} {label} {line[:200]}", flush=True)

    def run(self, args: List[str], timeout: float = 900) -> Optional[int]:
        argv = [opencode_exe(), "run", *args]
        self.log.append({"dir": "send", "t": 0, "argv": ["opencode", *argv[1:]]})
        proc = subprocess.Popen(
            argv,
            cwd=str(self.ws),
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.t0 = time.monotonic()
        pumps = [
            threading.Thread(target=self._pump, args=(proc.stdout, "stdout"), daemon=True),
            threading.Thread(target=self._pump, args=(proc.stderr, "stderr"), daemon=True),
        ]
        for p in pumps:
            p.start()
        try:
            code: Optional[int] = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                os.system(f"taskkill /T /F /PID {proc.pid} >NUL 2>&1")
            else:
                proc.kill()
            proc.wait(15)
            code = None
        for p in pumps:
            p.join(15)
        return code

    def save(self) -> Path:
        root, ws = str(self.root), str(self.ws)

        def scrub(value: Any) -> Any:
            if isinstance(value, str):
                for needle, mark in ((ws, "<WS>"), (root, "<T>")):
                    value = value.replace(needle, mark)
                    value = value.replace(needle.replace("\\", "\\\\"), mark)
                    value = value.replace(needle.replace("\\", "/"), mark)
                return value
            if isinstance(value, list):
                return [scrub(v) for v in value]
            if isinstance(value, dict):
                return {k: scrub(v) for k, v in value.items()}
            return value

        out = HERE / f"run-json-{self.name}.jsonl"
        with out.open("w", encoding="utf-8", newline="\n") as f:
            for entry in self.log:
                f.write(json.dumps(scrub(entry), ensure_ascii=False) + "\n")
        return out


def analyse(run: Run) -> Dict[str, Any]:
    """Event types, the gaps between stdout lines, and when tick output first and last arrived."""
    lines = [(i + 1, e) for i, e in enumerate(run.log) if e.get("stream") == "stdout"]
    types: Dict[str, int] = {}
    tick_lines: List[int] = []
    parsed = 0
    for n, e in lines:
        try:
            msg = json.loads(e["raw"])
        except ValueError:
            continue
        parsed += 1
        kind = str(msg.get("type")) if isinstance(msg, dict) else type(msg).__name__
        part = (msg.get("part") or {}) if isinstance(msg, dict) else {}
        if isinstance(part, dict) and part.get("type"):
            kind += f"/{part['type']}"
            state = part.get("state") or {}
            if isinstance(state, dict) and state.get("status"):
                kind += f"/{state['status']}"
        types[kind] = types.get(kind, 0) + 1
        if "tick 1" in e["raw"]:
            tick_lines.append(n)
    times = [e["t"] for _, e in lines]
    gaps = [
        (round(b[1]["t"] - a[1]["t"], 3), a[0], b[0])
        for a, b in zip(lines, lines[1:], strict=False)
    ]
    longest = max(gaps, default=(0, None, None))
    return {
        "stdout_lines": len(lines),
        "json_lines": parsed,
        "stderr_lines": sum(1 for e in run.log if e.get("stream") == "stderr"),
        "first_stdout_t": times[0] if times else None,
        "last_stdout_t": times[-1] if times else None,
        "longest_gap_s": longest[0],
        "longest_gap_between_file_lines": [longest[1], longest[2]],
        "event_types": types,
        "file_lines_carrying_tick_output": tick_lines,
    }


def printing(root: Path, *, auto: bool, name: str, logs: bool = False) -> Dict[str, Any]:
    """A command that prints a line every second for 150 s."""
    run = Run(root, name)
    (run.ws / "tick.py").write_text(TICK_SCRIPT, encoding="utf-8")
    # Forward slashes: OpenCode's shell is bash, which eats a Windows path's backslashes.
    python = sys.executable.replace("\\", "/")
    prompt = (
        f'Run exactly this shell command once and wait for it to finish: "{python}" tick.py '
        "(it takes about two and a half minutes). Use a timeout of 300000 ms. Then reply DONE."
    )
    args = ["--format", "json", "--standalone", "--model", MODEL]
    if auto:
        args.append("--auto")
    if logs:
        args += ["--print-logs", "--log-level", "debug"]
    started = time.monotonic()
    code = run.run([*args, prompt], timeout=1200)
    run.save()
    return {
        "exit_code": code,
        "wall_s": round(time.monotonic() - started, 1),
        **analyse(run),
    }


SCENARIOS = {
    # `--auto`: the only way a non-interactive run lets a command under `ask` run at all.
    "printing": lambda root: printing(root, auto=True, name="printing"),
    # The Hub's config without `--auto`: what a permission request looks like in this mode.
    "printing_ask": lambda root: printing(root, auto=False, name="printing_ask"),
    # The release's other output flag: does its log on stderr show the command's progress?
    "printing_logs": lambda root: printing(root, auto=True, name="printing_logs", logs=True),
}


def main(names: List[str]) -> None:
    summary: Dict[str, Any] = {}
    if SUMMARY.exists():
        summary = json.loads(SUMMARY.read_text(encoding="utf-8"))
    root = Path(tempfile.mkdtemp(prefix="oc-run-"))
    summary["opencode_version"] = subprocess.run(
        [opencode_exe(), "--version"], capture_output=True, text=True
    ).stdout.strip()
    try:
        for name in names or list(SCENARIOS):
            print(f"-- {name}", flush=True)
            try:
                summary[name] = SCENARIOS[name](root)
            except Exception as exc:  # noqa: BLE001 - recorded, the next scenario still runs
                summary[name] = {"recorder_error": f"{type(exc).__name__}: {exc}"}
            print(json.dumps(summary[name], indent=2)[:3000], flush=True)
            SUMMARY.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main(sys.argv[1:])
