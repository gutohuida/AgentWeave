"""Record what the real `opencode serve` sends over its HTTP API's event stream.

`opencode-is-a-fourth-runner`, spike OCFR-8: does OpenCode stream a running command's output
anywhere but ACP (where `acp-printing.jsonl` shows it does not)? Every scenario runs
`opencode serve` in a throwaway XDG home under a fresh temporary directory, configured exactly as
`record_acp.py` configures one (as the Hub configures an agent's home: every permission `ask`,
compaction on, the repository's own config off). Nothing here reads or writes the user's own
OpenCode home. Turns use OpenCode's free `opencode/big-pickle`.

    py -3.11 -I hub/tests/fixtures/opencode/record_serve.py [scenario ...]
    py -3.11 -I hub/tests/fixtures/opencode/record_serve.py --analyse [scenario ...]

Each scenario writes `serve-<scenario>.jsonl` beside this file, in receive order:

- `{"dir": "send", "t", "msg": {"method", "path", "body"}}` for each HTTP request the recorder made,
  and `{"dir": "resp", "t", "msg": {"status", "body"}}` for its answer;
- `{"dir": "recv", "t", "msg": {"event", "id", "data"}}` for each server-sent event on
  `GET /api/event`, `data` parsed as JSON, `t` the moment the event's frame was complete.

`t` is seconds since the server was spawned. The temporary root is replaced by `<T>`, the
workspace by `<WS>`, the server's generated password by `<PASSWORD>`. `serve-summary.json`
collects what each scenario established. `RECORD_SECONDS` shortens the printer for a dry run.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

HERE = Path(__file__).resolve().parent
MODEL = {"providerID": "opencode", "id": "big-pickle"}
SUMMARY = HERE / "serve-summary.json"
PORT = 4917
POLL_SECONDS = 5
KEEPALIVE = "(keepalive)"


class Server:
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
        self.events: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self.password = ""
        self.proc: Optional[subprocess.Popen] = None
        self.t0 = 0.0
        self.on_event: Callable[[Dict[str, Any]], None] = lambda e: None

    def _t(self) -> float:
        return round(time.monotonic() - self.t0, 3)

    def _note(self, direction: str, msg: Dict[str, Any]) -> None:
        with self.lock:
            self.log.append({"dir": direction, "t": self._t(), "msg": msg})
        if os.environ.get("RECORD_DEBUG"):
            print(direction, json.dumps(msg)[:300], flush=True)

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [
                shutil.which("opencode") or "opencode",
                "serve",
                "--hostname",
                "127.0.0.1",
                "--port",
                str(PORT),
            ],
            cwd=str(self.ws),
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.t0 = time.monotonic()
        assert self.proc.stdout
        listening = False
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and not (listening and self.password):
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("opencode serve ended before listening")
            if line.startswith("server listening"):
                listening = True
            if line.startswith("server password"):
                self.password = line.split()[-1].strip()
        threading.Thread(target=self._drain, daemon=True).start()
        threading.Thread(target=self._sse, daemon=True).start()

    def _drain(self) -> None:
        assert self.proc and self.proc.stdout
        for _ in self.proc.stdout:
            pass

    def _auth(self) -> Dict[str, str]:
        token = base64.b64encode(f"opencode:{self.password}".encode()).decode()
        return {"Authorization": f"Basic {token}"}

    def _sse(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=None)
        conn.request("GET", "/api/event", headers={**self._auth(), "Accept": "text/event-stream"})
        resp = conn.getresponse()
        frame: Dict[str, Any] = {}
        data: List[str] = []
        while True:
            try:
                raw = resp.fp.readline()
            except OSError:  # the server was ended
                break
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                if data or frame:
                    text = "\n".join(data)
                    try:
                        parsed: Any = json.loads(text)
                    except ValueError:
                        parsed = text
                    event = {"event": frame.get("event"), "id": frame.get("id"), "data": parsed}
                    self._note("recv", event)
                    self.events.put(event)
                    self.on_event(event)
                frame, data = {}, []
            elif line.startswith(":"):
                continue
            else:
                key, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if key == "data":
                    data.append(value)
                else:
                    frame[key] = value

    def call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        self._note("send", {"method": method, "path": path, "body": body})
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=120)
        headers = {**self._auth(), "Content-Type": "application/json"}
        conn.request(
            method, path, body=json.dumps(body) if body is not None else None, headers=headers
        )
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", "replace")
        try:
            parsed: Any = json.loads(text)
        except ValueError:
            parsed = text
        self._note("resp", {"status": resp.status, "body": parsed})
        return parsed

    def wait_for(self, pred: Callable[[Dict[str, Any]], bool], timeout: float) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("no matching event")
            try:
                event = self.events.get(timeout=left)
            except queue.Empty:
                continue
            if pred(event):
                return event

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            if os.name == "nt":
                # `opencode` on PATH is npm's .CMD shim: end the tree, not only cmd.exe.
                os.system(f"taskkill /T /F /PID {self.proc.pid} >NUL 2>&1")
            else:
                self.proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(15)

    def save(self) -> Path:
        root, ws, pw = str(self.root), str(self.ws), self.password

        def scrub(value: Any) -> Any:
            if isinstance(value, str):
                for needle, mark in ((ws, "<WS>"), (root, "<T>")):
                    value = value.replace(needle, mark)
                    value = value.replace(needle.replace("\\", "\\\\"), mark)
                    value = value.replace(needle.replace("\\", "/"), mark)
                if pw:
                    value = value.replace(pw, "<PASSWORD>")
                return value
            if isinstance(value, list):
                return [scrub(v) for v in value]
            if isinstance(value, dict):
                return {k: scrub(v) for k, v in value.items()}
            return value

        out = HERE / f"serve-{self.name}.jsonl"
        with self.lock:
            entries = list(self.log)
        with out.open("w", encoding="utf-8", newline="\n") as f:
            for entry in entries:
                f.write(json.dumps(scrub(entry), ensure_ascii=False) + "\n")
        return out


def _session_of(event: Dict[str, Any]) -> Optional[str]:
    data = event.get("data")
    if isinstance(data, dict):
        inner = data.get("data")
        if isinstance(inner, dict):
            return inner.get("sessionID")
    return None


def _type_of(event: Dict[str, Any]) -> str:
    data = event.get("data")
    if isinstance(data, dict) and isinstance(data.get("type"), str):
        return data["type"]
    if data == "":
        return KEEPALIVE  # an empty `data:` frame, sent every 15 s
    return str(event.get("event"))


def s_printing(root: Path) -> Dict[str, Any]:
    """A command that prints a line every second for 150 s, as `record_acp.py`'s `printing`."""
    seconds = int(os.environ.get("RECORD_SECONDS", "150"))
    srv = Server(root, "printing")
    srv.start()
    time.sleep(2)  # the event stream is open before anything happens

    def answer(event: Dict[str, Any]) -> None:
        if _type_of(event) == "permission.asked":
            inner = event["data"]["data"]
            sid, rid = inner.get("sessionID"), inner.get("id")
            threading.Thread(
                target=srv.call,
                args=("POST", f"/api/session/{sid}/permission/{rid}/reply", {"decision": "once"}),
                daemon=True,
            ).start()

    def poll_shell(shell_id: str) -> None:
        # The pull path beside the event stream: `GET /api/shell/{id}/output` from a cursor.
        cursor, running = 0, True
        while running:
            time.sleep(POLL_SECONDS)
            info = srv.call("GET", f"/api/shell/{shell_id}")
            running = (info.get("data") or {}).get("status") == "running"
            page = srv.call("GET", f"/api/shell/{shell_id}/output?cursor={cursor}")
            cursor = (page.get("data") or {}).get("cursor", cursor)

    def on_event(event: Dict[str, Any]) -> None:
        answer(event)
        if _type_of(event) == "shell.created":
            shell_id = event["data"]["data"]["info"]["id"]
            threading.Thread(target=poll_shell, args=(shell_id,), daemon=True).start()

    srv.on_event = on_event
    script = srv.ws / "tick.py"
    script.write_text(
        f"import sys, time\nfor i in range({seconds}):\n"
        "    print('tick', i, flush=True)\n    time.sleep(1)\n",
        encoding="utf-8",
    )
    created = srv.call(
        "POST", "/api/session", {"model": MODEL, "location": {"directory": str(srv.ws)}}
    )
    session = created.get("data", created) if isinstance(created, dict) else {}
    sid = session.get("id")
    srv.call(
        "POST",
        f"/api/session/{sid}/prompt",
        {
            "text": f'Run exactly this shell command once and wait for it to finish: "{sys.executable}"'
            f" tick.py (it takes about {seconds} seconds). Use a timeout of 300000 ms. "
            "Then reply DONE."
        },
    )
    done_types = {
        "session.execution.succeeded",
        "session.execution.failed",
        "session.execution.interrupted",
    }
    end = srv.wait_for(
        lambda e: _type_of(e) in done_types and _session_of(e) == sid, timeout=seconds + 900
    )
    time.sleep(3)
    srv.stop()
    srv.save()
    return analyse(srv.log, _type_of(end))


def analyse(log: List[Dict[str, Any]], ended: str) -> Dict[str, Any]:
    recv = [(i + 1, e) for i, e in enumerate(log) if e["dir"] == "recv"]
    types: Dict[str, int] = {}
    for _, e in recv:
        types[_type_of(e["msg"])] = types.get(_type_of(e["msg"]), 0) + 1
    # The command's window: its tool call starting to its success or failure.
    called = [n for n, e in recv if _type_of(e["msg"]) == "session.tool.called"]
    finished = [
        n for n, e in recv if _type_of(e["msg"]) in ("session.tool.success", "session.tool.failed")
    ]
    window = [(n, e) for n, e in recv if called and finished and called[-1] <= n <= finished[-1]]

    def longest(entries: List[Any]) -> Any:
        gaps = [
            (b[1]["t"] - a[1]["t"], a[0], b[0]) for a, b in zip(entries, entries[1:], strict=False)
        ]
        return max(gaps, default=(0.0, 0, 0))

    any_frame = longest(window)
    typed = longest([(n, e) for n, e in window if _type_of(e["msg"]) != KEEPALIVE])
    ticks_seen = [n for n, e in window if "tick " in json.dumps(e["msg"])]
    polled = []
    for n, e in enumerate(log, 1):
        body = e["msg"].get("body") if e["dir"] == "resp" else None
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict) and isinstance(data.get("output"), str) and data["output"]:
            polled.append([n, e["t"], data["output"].count("tick ")])
    return {
        "ended": ended,
        "events": len(recv),
        "event_types": types,
        "command_window_lines": [
            called[-1] if called else None,
            finished[-1] if finished else None,
        ],
        "longest_gap_any_frame_s": round(any_frame[0], 3),
        "longest_gap_any_frame_lines": [any_frame[1], any_frame[2]],
        "longest_gap_excluding_keepalive_s": round(typed[0], 3),
        "longest_gap_excluding_keepalive_lines": [typed[1], typed[2]],
        "lines_carrying_tick_output_in_window": len(ticks_seen),
        "first_tick_lines": ticks_seen[:5],
        "shell_output_polls_with_output": len(polled),
        "shell_output_polls_line_t_ticks": polled[:8],
    }


SCENARIOS = {"printing": s_printing}


def main(names: List[str]) -> None:
    summary: Dict[str, Any] = {}
    if SUMMARY.exists():
        summary = json.loads(SUMMARY.read_text(encoding="utf-8"))
    if names[:1] == ["--analyse"]:
        # Recompute the summary from the committed recordings, without running OpenCode.
        for name in names[1:] or list(SCENARIOS):
            lines = (HERE / f"serve-{name}.jsonl").read_text(encoding="utf-8").splitlines()
            log = [json.loads(line) for line in lines]
            ended = next(
                (
                    _type_of(e["msg"])
                    for e in reversed(log)
                    if e["dir"] == "recv" and _type_of(e["msg"]).startswith("session.execution.")
                ),
                "",
            )
            summary[name] = analyse(log, ended)
        SUMMARY.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(summary, indent=2)[:3000])
        return
    root = Path(tempfile.mkdtemp(prefix="oc-serve-"))
    summary["opencode_version"] = os.popen("opencode --version").read().strip()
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
