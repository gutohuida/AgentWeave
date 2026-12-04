"""Record what the real OpenCode sends over ACP, for the OpenCode transport's replay tests.

`opencode-is-a-fourth-runner`, task `acp-transport` (OCFR-4, D5, D9). Every scenario runs
`opencode acp` in a throwaway XDG home under a fresh temporary directory, configured as the Hub
configures an agent's home (`opencode_home.render_config`: every permission `ask`, compaction
on), with the repository's own config off; the `mcp` scenario names the Hub's tool server in
`session/new`'s `mcpServers`. Nothing
here reads or writes the user's own OpenCode home. Turns use OpenCode's free `opencode/big-pickle`.

    py -3.11 -I hub/tests/fixtures/opencode/record_acp.py [scenario ...]

Each scenario writes `acp-<scenario>.jsonl` beside this file: one `{"dir": "send"|"recv", "t":
<seconds since spawn>, "msg": ...}` per JSON-RPC message, in wire order, the temporary root
replaced by `<T>` and the workspace by `<WS>`. `acp-summary.json` collects what each scenario
established. Streams are long; the replay tests read them whole.

The `*-printing` variants are OCFR-12's streaming spike: `printing` run with every ACP client
capability advertised (`terminal-printing`), with the shell's `background` parameter
(`background-printing`), and under `OPENCODE_FLAGS=full_codemode` (`codemode-printing`). Run
on their own, they collect into `acp-streaming-spike.json` instead. On OpenCode 2.4.4 none
streams: its ACP agent never calls the client's `terminal/*` or `fs/*` methods.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

HERE = Path(__file__).resolve().parent
HUB_PKG = HERE.parents[2] / "hub"
MODEL = "opencode/big-pickle"
SUMMARY = HERE / "acp-summary.json"
# OCFR-12: the streaming spike's variants keep their own summary.
SPIKE_SUMMARY = HERE / "acp-streaming-spike.json"

WRAPPER = r"""
import json, os, runpy, sys
with open(os.environ["AW_PROBE_MCP_ENV"], "w", encoding="utf-8") as f:
    json.dump({k: (v if k in ("AW_AGENT_IDENTITY", "AW_PROBE_MARK") else "<set>")
               for k, v in os.environ.items() if k.startswith(("AW_", "HUB_"))}, f)
sys.argv = [sys.argv[1]]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class Recorder:
    def __init__(self, root: Path, name: str, *, mcp: bool = False) -> None:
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
        self.mcp_servers: List[Dict[str, Any]] = []
        if mcp:
            wrapper = root / "mcp_wrap.py"
            wrapper.write_text(WRAPPER, encoding="utf-8")
            # Recorded: over ACP, OpenCode starts the servers `session/new` names, not the
            # config's `mcp` entry.
            self.mcp_servers = [
                {
                    "name": "agentweave",
                    "command": sys.executable,
                    "args": ["-I", str(wrapper), str(HUB_PKG / "mcp_server.py")],
                    "env": [],
                }
            ]
            self.env["AW_PROBE_MCP_ENV"] = str(root / f"mcp-env-{name}.json")
            self.env["AW_AGENT_IDENTITY"] = "probe-recorder"
            self.env["AW_RUN_TOKEN"] = "not-a-token"
            self.env["HUB_URL"] = "http://127.0.0.1:9"
        self.config = config
        (cfg_dir / "opencode.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
        self.env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
        self.env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
        self.env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
        self.log: List[Dict[str, Any]] = []
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.t0 = 0.0
        self.next_id = 0
        self.pending: Dict[int, asyncio.Future] = {}
        self.on_request: Callable[[str, Dict[str, Any]], Any] = lambda m, p: {}
        self.on_note: Callable[[str, Dict[str, Any]], Any] = lambda m, p: None
        self.notes: List[Dict[str, Any]] = []
        self.client_caps: Dict[str, Any] = {}

    async def start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            shutil.which("opencode") or "opencode",
            "acp",
            cwd=str(self.ws),
            env=self.env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=2**25,
        )
        self.t0 = time.monotonic()
        self.reader = asyncio.ensure_future(self._read())

    def _t(self) -> float:
        return round(time.monotonic() - self.t0, 3)

    async def _write(self, msg: Dict[str, Any]) -> None:
        assert self.proc and self.proc.stdin
        self.log.append({"dir": "send", "t": self._t(), "msg": msg})
        if os.environ.get("RECORD_DEBUG"):
            print("send", json.dumps(msg)[:300], flush=True)
        self.proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def _read(self) -> None:
        assert self.proc and self.proc.stdout
        while True:
            raw = await self.proc.stdout.readline()
            if not raw:
                break
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            self.log.append({"dir": "recv", "t": self._t(), "msg": msg})
            if os.environ.get("RECORD_DEBUG"):
                print("recv", json.dumps(msg)[:300], flush=True)
            if "method" not in msg and msg.get("id") in self.pending:
                fut = self.pending.pop(msg["id"])
                if not fut.done():
                    fut.set_result(msg)
            elif "method" in msg and "id" in msg:
                if str(msg["method"]).startswith(("terminal/", "fs/")):
                    # OCFR-12, the streaming spike's throwaway client side. OpenCode 2.4.4 never
                    # calls it; it is here so a version that delegates is recorded, not hung.
                    result = await client_side(self, msg["method"], msg.get("params") or {})
                    await self._write({"jsonrpc": "2.0", "id": msg["id"], "result": result})
                    continue
                result = self.on_request(msg["method"], msg.get("params") or {})
                if asyncio.iscoroutine(result):
                    result = await result
                await self._write({"jsonrpc": "2.0", "id": msg["id"], "result": result})
            elif "method" in msg:
                self.notes.append(msg)
                r = self.on_note(msg["method"], msg.get("params") or {})
                if asyncio.iscoroutine(r):
                    await r
        for fut in self.pending.values():
            if not fut.done():
                fut.set_result({"error": {"message": "process ended"}})

    async def request(self, method: str, params: Dict[str, Any], timeout: float = 600) -> Dict:
        self.next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = fut
        await self._write(
            {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        )
        return await asyncio.wait_for(fut, timeout)

    async def notify(self, method: str, params: Dict[str, Any]) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def init(self) -> Dict[str, Any]:
        return await self.request(
            "initialize", {"protocolVersion": 1, "clientCapabilities": self.client_caps}
        )

    async def new(self) -> str:
        r = await self.request(
            "session/new", {"cwd": str(self.ws), "mcpServers": self.mcp_servers}, timeout=180
        )
        return r["result"]["sessionId"]

    async def prompt(self, sid: str, text: str, timeout: float = 900) -> Dict[str, Any]:
        return await self.request(
            "session/prompt",
            {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
            timeout=timeout,
        )

    async def stop(self) -> None:
        if self.proc and self.proc.returncode is None:
            if os.name == "nt":
                # `opencode` on PATH is npm's .CMD shim: end the tree, not only cmd.exe.
                os.system(f"taskkill /T /F /PID {self.proc.pid} >NUL 2>&1")
            else:
                self.proc.kill()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.proc.wait(), 15)
        self.reader.cancel()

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

        out = HERE / f"acp-{self.name}.jsonl"
        with out.open("w", encoding="utf-8", newline="\n") as f:
            for entry in self.log:
                f.write(json.dumps(scrub(entry), ensure_ascii=False) + "\n")
        return out


def answer(option_kind: str) -> Callable[[str, Dict[str, Any]], Dict[str, Any]]:
    def _answer(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        for option in params.get("options") or []:
            if option.get("kind") == option_kind:
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
        return {"outcome": {"outcome": "cancelled"}}

    return _answer


def stop_reason(resp: Dict[str, Any]) -> Any:
    return (resp.get("result") or {}).get("stopReason") or resp.get("error")


def agent_text(rec: Recorder, after: int = 0) -> str:
    parts = []
    for note in rec.notes[after:]:
        update = (note.get("params") or {}).get("update") or {}
        if update.get("sessionUpdate") == "agent_message_chunk":
            parts.append(((update.get("content") or {}).get("text")) or "")
    return "".join(parts)


# --- scenarios -----------------------------------------------------------------------------------


async def s_tool_allowed(root: Path) -> Dict[str, Any]:
    """A write the client allows once; then the session is loaded in a second process and
    prompted again (resume); then a load of a session that does not exist."""
    rec = Recorder(root, "tool_allowed")
    rec.on_request = answer("allow_once")
    await rec.start()
    await rec.init()
    sid = await rec.new()
    r1 = await rec.prompt(
        sid,
        "Use your write tool to create a file named notes.txt containing the word hello. "
        "Then reply with the single word DONE.",
    )
    await rec.stop()
    written = (
        (rec.ws / "notes.txt").read_text(encoding="utf-8")
        if (rec.ws / "notes.txt").exists()
        else None
    )
    rec.save()

    res = Recorder(root, "resume")
    res.home, res.ws, res.env = rec.home, rec.ws, rec.env
    res.on_request = answer("allow_once")
    await res.start()
    await res.init()
    loaded = await res.request(
        "session/load", {"sessionId": sid, "cwd": str(rec.ws), "mcpServers": []}, timeout=180
    )
    replayed = len(res.notes)
    r2 = await res.prompt(
        sid, "What file did you create in this session? Reply with its name only."
    )
    reply = agent_text(res, replayed)
    missing = await res.request(
        "session/load",
        {"sessionId": "ses_doesnotexist0000000000", "cwd": str(rec.ws), "mcpServers": []},
        timeout=180,
    )
    await res.stop()
    res.save()
    return {
        "first_stop": stop_reason(r1),
        "file_written": written,
        "load_ok": "result" in loaded,
        "notes_replayed_by_load": replayed,
        "resumed_stop": stop_reason(r2),
        "resumed_reply": reply.strip()[:200],
        "missing_load_error": missing.get("error"),
    }


async def s_tool_rejected(root: Path) -> Dict[str, Any]:
    """D5: a write the client rejects, then a follow-up prompt in the same session."""
    rec = Recorder(root, "tool_rejected")
    rec.on_request = answer("reject_once")
    await rec.start()
    await rec.init()
    sid = await rec.new()
    r1 = await rec.prompt(
        sid,
        "Use your write tool to create a file named notes.txt containing the word hello. "
        "If it fails, reply with the single word FAILED.",
    )
    after_first = len(rec.notes)
    rec.on_request = answer("allow_once")
    r2 = await rec.prompt(
        sid,
        "The operator did not approve your last tool call (write notes.txt). It did not run. "
        "Continue the task another way: reply with the single word CONTINUED.",
    )
    await rec.stop()
    rec.save()
    return {
        "rejected_stop": stop_reason(r1),
        "follow_up_stop": stop_reason(r2),
        "follow_up_reply": agent_text(rec, after_first).strip()[:200],
        "file_written": (rec.ws / "notes.txt").exists(),
    }


TERMINALS: Dict[str, Dict[str, Any]] = {}


async def client_side(rec: Recorder, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """The minimum ACP client side of `terminal/*` and `fs/*`: run the command here and keep its
    output, so a delegating agent would show the client receiving output as it is produced."""
    if method == "fs/read_text_file":
        return {"content": Path(params["path"]).read_text(encoding="utf-8")}
    if method == "fs/write_text_file":
        Path(params["path"]).write_text(params["content"], encoding="utf-8")
        return {}
    if method == "terminal/create":
        tid = f"term-{len(TERMINALS) + 1}"
        proc = await asyncio.create_subprocess_exec(
            params["command"],
            *(params.get("args") or []),
            cwd=params.get("cwd") or str(rec.ws),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        term: Dict[str, Any] = {"proc": proc, "out": b""}

        async def pump() -> None:
            assert proc.stdout
            while chunk := await proc.stdout.read(4096):
                term["out"] += chunk

        term["pump"] = asyncio.ensure_future(pump())
        TERMINALS[tid] = term
        return {"terminalId": tid}
    term = TERMINALS.get(params.get("terminalId", ""))
    if term is None:
        return {}
    code = term["proc"].returncode
    if method == "terminal/output":
        status = {"exitStatus": {"exitCode": code, "signal": None}} if code is not None else {}
        return {"output": term["out"].decode("utf-8", "replace"), "truncated": False, **status}
    if method == "terminal/wait_for_exit":
        code = await term["proc"].wait()
        await term["pump"]
        return {"exitCode": code, "signal": None}
    if method == "terminal/kill":
        with contextlib.suppress(ProcessLookupError):
            term["proc"].kill()
        return {}
    if method == "terminal/release":
        TERMINALS.pop(params["terminalId"], None)
    return {}


# OCFR-12: every client capability ACP v1 defines, plus each `_meta` key OpenCode 2.4.4's
# `acp/service.ts` and `acp/capabilities.ts` read.
ALL_CLIENT_CAPS: Dict[str, Any] = {
    "fs": {"readTextFile": True, "writeTextFile": True},
    "terminal": True,
    "auth": {"terminal": True},
    "elicitation": {"form": {}},
    "session": {"compaction": {}},
    "_meta": {"terminal-auth": True, "opencode/child-session-updates": True},
}

PRINTING_PROMPT = (
    'Run exactly this shell command once and wait for it to finish: "{py}" tick.py '
    "(it takes about two and a half minutes). Use a timeout of 300000 ms. Then reply DONE."
)
BACKGROUND_PROMPT = (
    "Run exactly this shell command once with your shell tool's background parameter set to "
    'true: "{py}" tick.py (it prints for about two and a half minutes). Do not poll it; wait '
    "to be notified that it finished, then reply DONE with its last line."
)


async def s_printing(
    root: Path,
    name: str = "printing",
    *,
    caps: Optional[Dict[str, Any]] = None,
    flags: str = "",
    prompt: str = PRINTING_PROMPT,
) -> Dict[str, Any]:
    """A command that prints a line every second for 150 s. The OCFR-12 variants differ in the
    client capabilities sent, `OPENCODE_FLAGS`, or how the command is asked to run."""
    rec = Recorder(root, name)
    rec.client_caps = caps or {}
    if flags:
        rec.env["OPENCODE_FLAGS"] = flags
    rec.on_request = answer("allow_once")
    await rec.start()
    await rec.init()
    sid = await rec.new()
    script = rec.ws / "tick.py"
    script.write_text(
        "import sys, time\nfor i in range(150):\n    print('tick', i, flush=True)\n    time.sleep(1)\n",
        encoding="utf-8",
    )
    r = await rec.prompt(sid, prompt.format(py=sys.executable), timeout=1200)
    if name != "printing":
        # A backgrounded command outlives the prompt's result (recorded): read on past the
        # command's own 150 s, then until 30 s of quiet, to see how its end reaches the client.
        while rec._t() < 400 and (rec._t() < 190 or rec._t() - rec.log[-1]["t"] <= 30):
            await asyncio.sleep(1)
    await rec.stop()
    rec.save()
    # File line numbers (1-based) of every received message, for citing the longest gap.
    recv = [(i, e) for i, e in enumerate(rec.log, 1) if e["dir"] == "recv"]
    longest = (0.0, 0, 0)
    for (ia, a), (ib, b) in zip(recv, recv[1:], strict=False):
        longest = max(longest, (round(b["t"] - a["t"], 3), ia, ib))
    return {
        "client_capabilities": rec.client_caps,
        "opencode_flags": flags,
        "stop": stop_reason(r),
        "messages": len(recv),
        "longest_gap_s": longest[0],
        "longest_gap_between_lines": [longest[1], longest[2]],
        "client_side_calls": [
            e["msg"]["method"]
            for _, e in recv
            if str(e["msg"].get("method", "")).startswith(("terminal/", "fs/"))
        ],
    }


async def s_cancel(root: Path) -> Dict[str, Any]:
    """Stop: session/cancel while a long command runs."""
    rec = Recorder(root, "cancel")
    rec.on_request = answer("allow_once")
    started = asyncio.Event()

    def note(method: str, params: Dict[str, Any]) -> None:
        update = params.get("update") or {}
        if (
            update.get("sessionUpdate") in ("tool_call", "tool_call_update")
            and update.get("status") == "in_progress"
        ):
            started.set()

    rec.on_note = note
    await rec.start()
    await rec.init()
    sid = await rec.new()
    task = asyncio.ensure_future(
        rec.prompt(
            sid,
            f'Run this shell command and wait for it: "{sys.executable}" -c "import time; time.sleep(120)" '
            "with a timeout of 300000 ms. Then reply DONE.",
        )
    )
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(started.wait(), 180)
    await asyncio.sleep(3)
    t_cancel = rec._t()
    await rec.notify("session/cancel", {"sessionId": sid})
    r = await asyncio.wait_for(task, 120)
    t_end = rec._t()
    await rec.stop()
    rec.save()
    return {"stop": stop_reason(r), "seconds_to_answer_cancel": round(t_end - t_cancel, 2)}


async def s_subagent(root: Path, allow_child: bool = False) -> Dict[str, Any]:
    """A sub-agent (OpenCode's task tool) whose write the client rejects (or allows)."""
    rec = Recorder(root, "subagent_allowed" if allow_child else "subagent")
    asked: List[Dict[str, Any]] = []

    def on_request(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        asked.append(params)
        # The sub-agent itself is allowed; its write is refused.
        name = (params.get("toolCall") or {}).get("name")
        refuse = name in ("write", "edit") and not allow_child
        return answer("reject_once" if refuse else "allow_once")(method, params)

    rec.on_request = on_request
    await rec.start()
    await rec.init()
    sid = await rec.new()
    r = await rec.prompt(
        sid,
        "Use your task tool to start a general sub-agent with this instruction: 'Use your write "
        "tool to create a file named sub.txt containing hi, then report back.' After the "
        "sub-agent returns, reply with the single word PARENT-DONE.",
    )
    # Recorded: the sub-agent runs in the background, past the prompt's result. Keep reading
    # until nothing has arrived for 45 s (at most 240 s) to see how it and the parent end.
    ended_at = rec._t()
    while rec._t() - ended_at < 240:
        last = rec.log[-1]["t"]
        if rec._t() - last > 45:
            break
        await asyncio.sleep(1)
    await rec.stop()
    rec.save()
    sessions = sorted(
        {
            (n.get("params") or {}).get("sessionId")
            for n in rec.notes
            if (n.get("params") or {}).get("sessionId")
        }
    )
    return {
        "stop": stop_reason(r),
        "session_ids_in_updates": len(sessions),
        "permission_sessions": sorted({p.get("sessionId") for p in asked}),
        "parent_reply": agent_text(rec).strip()[-300:],
        "prompt_ended_at": ended_at,
        "last_message_at": rec.log[-1]["t"],
        "sub_file_written": (rec.ws / "sub.txt").exists(),
    }


async def s_compaction(root: Path) -> Dict[str, Any]:
    """A compaction, asked for with OpenCode's /compact command after a turn."""
    rec = Recorder(root, "compaction")
    rec.on_request = answer("allow_once")
    await rec.start()
    await rec.init()
    sid = await rec.new()
    r1 = await rec.prompt(sid, "Say hello in five languages, one per line.")
    r2 = await rec.prompt(sid, "/compact")
    await rec.stop()
    rec.save()
    return {"first_stop": stop_reason(r1), "compact_stop": stop_reason(r2)}


async def s_mcp_and_instructions(root: Path) -> Dict[str, Any]:
    """The Hub's tool server over stdio (ACP's `mcpServers`), what reaches it, what a call to one
    of its tools asks, and which instructions reach the model: a config `instructions` file and
    the workspace's AGENTS.md with the repository's config off."""
    rec = Recorder(root, "mcp", mcp=True)
    instructions = rec.home / "instructions.md"
    instructions.write_text("The code word is MANGO.\n", encoding="utf-8")
    rec.config["instructions"] = [str(instructions)]
    (rec.home / "config" / "opencode" / "opencode.json").write_text(
        json.dumps(rec.config, indent=2), encoding="utf-8"
    )
    rec.env["OPENCODE_CONFIG_CONTENT"] = json.dumps(rec.config)
    (rec.ws / "AGENTS.md").write_text("The secret word is PAPAYA.\n", encoding="utf-8")
    asked: List[Dict[str, Any]] = []

    def on_request(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        asked.append(params.get("toolCall") or {})
        return answer("allow_once")(method, params)

    rec.on_request = on_request
    await rec.start()
    await rec.init()
    sid = await rec.new()
    r = await rec.prompt(
        sid,
        "Without calling any tool, reply on one line with: the secret word from AGENTS.md, the "
        "code word from your instructions, and the exact way you would call the agentweave "
        "get_task tool.",
    )
    reply = agent_text(rec)
    after = len(rec.notes)
    r2 = await rec.prompt(
        sid, "Call the agentweave get_task tool with task_id OCFR-0, then reply with its result."
    )
    tool_reply = agent_text(rec, after)
    after2 = len(rec.notes)
    asked_before_write = len(asked)
    r3 = await rec.prompt(
        sid,
        "Use your execute tool (not the write tool) to write a file named exec.txt containing "
        "hi into the current directory, then reply DONE.",
    )
    await rec.stop()
    rec.save()
    env_file = root / "mcp-env-mcp.json"
    seen = json.loads(env_file.read_text(encoding="utf-8")) if env_file.exists() else None
    return {
        "stop": stop_reason(r),
        "reply": reply.strip()[:600],
        "mcp_child_env": seen,
        "tool_call_stop": stop_reason(r2),
        "tool_call_reply": tool_reply.strip()[:400],
        "permissions_asked_for_mcp_call": asked[:asked_before_write],
        "execute_write_stop": stop_reason(r3),
        "execute_write_reply": agent_text(rec, after2).strip()[:300],
        "permissions_asked_for_execute_write": asked[asked_before_write:],
        "exec_file_written": (rec.ws / "exec.txt").exists(),
    }


async def s_provider_error(root: Path) -> Dict[str, Any]:
    """A provider that refuses: a Hub-set provider whose key is fake, chosen with
    `session/set_config_option {configId: "model"}`. What a provider's refusal looks like on the
    wire (a quota refusal could not be provoked on the free models)."""
    rec = Recorder(root, "provider_error")
    rec.config["provider"] = {"anthropic": {"options": {"apiKey": "{env:AW_PROBE_FAKE_KEY}"}}}
    (rec.home / "config" / "opencode" / "opencode.json").write_text(
        json.dumps(rec.config, indent=2), encoding="utf-8"
    )
    rec.env["OPENCODE_CONFIG_CONTENT"] = json.dumps(rec.config)
    rec.env["AW_PROBE_FAKE_KEY"] = "sk-ant-fake-probe-0000"
    rec.on_request = answer("reject_once")
    await rec.start()
    await rec.init()
    sid = await rec.new()
    chosen = await rec.request(
        "session/set_config_option",
        {"sessionId": sid, "configId": "model", "value": "anthropic/claude-haiku-4-5"},
    )
    r = await rec.prompt(sid, "Say hi.", timeout=300)
    await rec.stop()
    rec.save()
    options = (chosen.get("result") or {}).get("configOptions") or []
    model = next((o.get("currentValue") for o in options if o.get("id") == "model"), None)
    return {
        "set_model_error": chosen.get("error"),
        "model_after_set": model,
        "prompt": {k: v for k, v in r.items() if k != "jsonrpc"},
    }


SCENARIOS = {
    "tool_allowed": s_tool_allowed,
    "tool_rejected": s_tool_rejected,
    "printing": s_printing,
    # OCFR-12, the streaming spike: one recording per variant.
    "terminal-printing": lambda root: s_printing(root, "terminal-printing", caps=ALL_CLIENT_CAPS),
    "background-printing": lambda root: s_printing(
        root, "background-printing", caps=ALL_CLIENT_CAPS, prompt=BACKGROUND_PROMPT
    ),
    "codemode-printing": lambda root: s_printing(
        root, "codemode-printing", caps=ALL_CLIENT_CAPS, flags="full_codemode"
    ),
    "cancel": s_cancel,
    "subagent": s_subagent,
    "subagent_allowed": lambda root: s_subagent(root, allow_child=True),
    "compaction": s_compaction,
    "mcp": s_mcp_and_instructions,
    "provider_error": s_provider_error,
}


async def main(names: List[str]) -> None:
    summary: Dict[str, Any] = {}
    spike = bool(names) and all(n.endswith("-printing") for n in names)
    summary_path = SPIKE_SUMMARY if spike else SUMMARY
    if summary_path.exists():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    root = Path(tempfile.mkdtemp(prefix="oc-acp-"))
    version = os.popen("opencode --version").read().strip()
    summary["opencode_version"] = version
    try:
        for name in names or list(SCENARIOS):
            print(f"-- {name}", flush=True)
            try:
                summary[name] = await SCENARIOS[name](root)
            except Exception as exc:  # noqa: BLE001 - recorded, the next scenario still runs
                summary[name] = {"recorder_error": f"{type(exc).__name__}: {exc}"}
            print(json.dumps(summary[name], indent=2)[:3000], flush=True)
            summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
