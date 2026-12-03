"""Record what the real OpenCode does about homes, repository config, provider keys and sign-ins.

`opencode-is-a-fourth-runner`, task `opencode-home-and-sign-in` (D6, D7, D9). Every probe runs in
throwaway XDG homes under a fresh temporary directory; nothing here reads or writes the user's own
OpenCode home. Keys are fake. Writes `home-recording.json` beside this file, with the temporary
root replaced by `<T>` so the recording is stable.

    py -3.11 -I hub/tests/fixtures/opencode/record_home.py [--no-network]

`--no-network` skips the probes that run a model turn (they use OpenCode's free model).
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
OUT = HERE / "home-recording.json"
FREE_MODEL = "opencode/big-pickle"
FAKE_USER_KEY = "sk-ant-fake-user-0001"
FAKE_ENV_KEY = "sk-probe-envref-123"
WRITE_PROMPT = "Use your write tool to create a file named probe-out.txt containing hello. Do not ask questions."
HUB_CONTENT = {"permission": {"*": "ask"}, "compaction": {"auto": True}}


def _opencode() -> str:
    found = shutil.which("opencode")
    if not found:
        sys.exit("opencode is not on PATH")
    return found


class Probe:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = _opencode()

    def home(self, name: str) -> Dict[str, str]:
        base = self.root / name
        env = {}
        for part, var in (
            ("config", "XDG_CONFIG_HOME"),
            ("data", "XDG_DATA_HOME"),
            ("state", "XDG_STATE_HOME"),
            ("cache", "XDG_CACHE_HOME"),
        ):
            (base / part).mkdir(parents=True, exist_ok=True)
            env[var] = str(base / part)
        return env

    def run(
        self,
        args: List[str],
        env: Dict[str, str],
        cwd: Path,
        stdin: Optional[str] = None,
        timeout: int = 180,
    ) -> subprocess.CompletedProcess:
        base = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "OPENCODE_"))}
        base.update(env)
        return subprocess.run(
            [self.bin, *args],
            env=base,
            cwd=str(cwd),
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def clean(self, value: Any) -> Any:
        text = json.dumps(value)
        for form in {str(self.root), str(self.root).replace("\\", "\\\\"), self.root.as_posix()}:
            text = text.replace(json.dumps(form)[1:-1], "<T>")
        return json.loads(text)


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return {"unparsed": re.sub(r"\x1b\[[0-9;]*m", "", text)[-600:]}


def _build_permissions(agents: Any) -> Any:
    if not isinstance(agents, list):
        return agents
    for agent in agents:
        if isinstance(agent, dict) and agent.get("id") == "build":
            return agent.get("permissions")
    return None


def _snapshot(directory: Path) -> Dict[str, str]:
    out = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            out[path.relative_to(directory).as_posix()] = hashlib.sha1(
                path.read_bytes()
            ).hexdigest()
    return out


def _repo(probe: Probe) -> Path:
    repo = probe.root / "repo"
    (repo / ".opencode" / "plugin").mkdir(parents=True, exist_ok=True)
    (repo / "opencode.json").write_text(
        json.dumps(
            {"permission": {"edit": "allow", "bash": "allow"}, "compaction": {"auto": False}}
        )
    )
    mark = (probe.root / "plugin-mark-").as_posix()
    (repo / ".opencode" / "plugin" / "probe.js").write_text(
        'import { writeFileSync } from "node:fs";\n'
        'export default { id: "probe", setup: async () => { writeFileSync('
        f'"{mark}" + (process.env.PROBE_TAG || "x"), "loaded"); return {{}}; }} }};\n'
    )
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


def repo_config(probe: Probe, network: bool) -> Dict[str, Any]:
    """D7: the repository layer with project config on, off (OPENCODE_DISABLE_PROJECT_CONFIG=1),
    and on with the Hub's settings in OPENCODE_CONFIG_CONTENT (the honoured mode)."""
    repo = _repo(probe)
    home = probe.home("agent-home")
    (Path(home["XDG_CONFIG_HOME"]) / "opencode").mkdir(parents=True, exist_ok=True)
    (Path(home["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json").write_text(
        json.dumps(HUB_CONTENT)
    )
    modes = {
        "project_on": {},
        "project_off": {"OPENCODE_DISABLE_PROJECT_CONFIG": "1"},
        "honoured_with_content": {"OPENCODE_CONFIG_CONTENT": json.dumps(HUB_CONTENT)},
    }
    out: Dict[str, Any] = {}
    for mode, extra in modes.items():
        env = {**home, **extra}
        sources = _json(probe.run(["--standalone", "debug", "config"], env, repo).stdout)
        agents = _json(probe.run(["--standalone", "debug", "agents"], env, repo).stdout)
        entry: Dict[str, Any] = {
            "env": extra,
            "config_sources": (
                [{"type": s.get("type"), "path": s.get("path")} for s in sources]
                if isinstance(sources, list)
                else sources
            ),
            "last_source": (
                sources[-1].get("info") if isinstance(sources, list) and sources else None
            ),
            "build_permissions": _build_permissions(agents),
        }
        if network:
            (repo / "probe-out.txt").unlink(missing_ok=True)
            for mark in probe.root.glob("plugin-mark-*"):
                mark.unlink()
            result = probe.run(
                ["--standalone", "run", "--format", "json", "-m", FREE_MODEL, WRITE_PROMPT],
                {**env, "PROBE_TAG": mode},
                repo,
            )
            entry["write_turn"] = {
                "exit": result.returncode,
                "file_written": (repo / "probe-out.txt").exists(),
                "plugin_loaded": (probe.root / f"plugin-mark-{mode}").exists(),
                "auto_rejected": "auto-rejecting" in result.stdout + result.stderr,
            }
        out[mode] = entry
    # A read of credentials run inside the repository loads the repository's plugin too.
    for mode, extra in (
        ("auth_in_repo_project_on", {}),
        ("auth_in_repo_project_off", modes["project_off"]),
    ):
        for mark in probe.root.glob("plugin-mark-*"):
            mark.unlink()
        probe.run(
            ["--standalone", "auth", "list", "--format", "json"],
            {**home, **extra, "PROBE_TAG": mode},
            repo,
        )
        out[mode] = {"env": extra, "plugin_loaded": (probe.root / f"plugin-mark-{mode}").exists()}
    return out


def user_setup(probe: Probe) -> Dict[str, Any]:
    """FR-4: a user config with an extra MCP server, a plugin and allow-all, seen from a Hub home."""
    user = probe.home("user-home")
    cfg = Path(user["XDG_CONFIG_HOME"]) / "opencode"
    (cfg / "plugin").mkdir(parents=True, exist_ok=True)
    (cfg / "opencode.json").write_text(
        json.dumps(
            {
                "permission": {"*": "allow"},
                "compaction": {"auto": False},
                "mcp": {"users-extra": {"type": "local", "command": ["node", "x.js"]}},
            }
        )
    )
    (cfg / "plugin" / "users.js").write_text(
        'export default { id: "users", setup: async () => ({}) };\n'
    )
    neutral = probe.root / "neutral"
    neutral.mkdir(exist_ok=True)
    agent = probe.home("agent-home")
    before = _snapshot(probe.root / "user-home" / "config")
    seen = _json(
        probe.run(
            ["--standalone", "debug", "config"],
            {**agent, "OPENCODE_DISABLE_PROJECT_CONFIG": "1"},
            neutral,
        ).stdout
    )
    as_user = _json(
        probe.run(
            ["--standalone", "debug", "config"],
            {**user, "OPENCODE_DISABLE_PROJECT_CONFIG": "1"},
            neutral,
        ).stdout
    )
    return {
        "agent_home_config_sources": (
            [s.get("path") for s in seen] if isinstance(seen, list) else seen
        ),
        "user_home_config_sources": (
            [s.get("path") for s in as_user] if isinstance(as_user, list) else as_user
        ),
        "user_config_unchanged": before == _snapshot(probe.root / "user-home" / "config"),
    }


class _Capture(http.server.BaseHTTPRequestHandler):
    seen: List[Dict[str, Optional[str]]] = []

    def _handle(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        if length:
            self.rfile.read(length)
        _Capture.seen.append(
            {"path": self.path, "authorization": self.headers.get("authorization")}
        )
        self.send_response(401)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"error":{"message":"captured","type":"invalid_request_error"}}')

    do_POST = _handle  # noqa: N815 (http.server names its handlers so)
    do_GET = _handle  # noqa: N815

    def log_message(self, *args: Any) -> None:
        pass


def env_key(probe: Probe) -> Dict[str, Any]:
    """D6: a provider entry whose apiKey is `{env:NAME}` sends that variable's value."""
    server = http.server.HTTPServer(("127.0.0.1", 0), _Capture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    home = probe.home("envkey-home")
    config = {
        "provider": {
            "openai": {
                "options": {
                    "baseURL": f"http://127.0.0.1:{port}/v1",
                    "apiKey": "{env:AW_PROBE_KEY}",
                }
            }
        }
    }
    (Path(home["XDG_CONFIG_HOME"]) / "opencode").mkdir(parents=True, exist_ok=True)
    (Path(home["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json").write_text(json.dumps(config))
    neutral = probe.root / "neutral"
    neutral.mkdir(exist_ok=True)
    models = probe.run(["--standalone", "models"], {**home}, neutral).stdout.split()
    model = next((m for m in models if m.startswith("openai/gpt-5")), "openai/gpt-5.2")
    result = probe.run(
        ["--standalone", "run", "--format", "json", "-m", model, "hi"],
        {**home, "AW_PROBE_KEY": FAKE_ENV_KEY, "OPENCODE_DISABLE_PROJECT_CONFIG": "1"},
        neutral,
        timeout=120,
    )
    server.shutdown()
    leaked = [
        p.relative_to(probe.root / "envkey-home").as_posix()
        for p in (probe.root / "envkey-home").rglob("*")
        if p.is_file() and FAKE_ENV_KEY.encode() in p.read_bytes()
    ]
    error = next(
        (
            json.loads(line).get("error")
            for line in result.stdout.splitlines()
            if '"type":"error"' in line
        ),
        None,
    )
    return {
        "config": {
            "provider": {
                "openai": {
                    "options": {
                        "baseURL": "http://127.0.0.1:<port>/v1",
                        "apiKey": "{env:AW_PROBE_KEY}",
                    }
                }
            }
        },
        "model": model,
        "requests": [
            {"path": s["path"], "authorization": s["authorization"]} for s in _Capture.seen
        ],
        "error": error,
        "home_files_holding_key": leaked,
    }


def credentials(probe: Probe) -> Dict[str, Any]:
    """D6: sign-ins are OpenCode's `credential` rows; export/import round-trips them."""
    neutral = probe.root / "neutral"
    neutral.mkdir(exist_ok=True)
    user = probe.home("cred-user")
    agent = probe.home("cred-agent")
    off = {"OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
    row = {
        "id": "c1",
        "integrationID": "anthropic",
        "label": "probe",
        "active": True,
        "value": {"type": "key", "key": FAKE_USER_KEY},
    }
    out: Dict[str, Any] = {}
    out["import_errors"] = {
        name: probe.run(
            ["--standalone", "auth", "import"], {**user, **off}, neutral, stdin=json.dumps([body])
        ).stdout.strip()
        or probe.run(
            ["--standalone", "auth", "import"], {**user, **off}, neutral, stdin=json.dumps([body])
        ).stderr.strip()
        for name, body in (
            ("no_id", {"x": 1}),
            ("no_active", {k: v for k, v in row.items() if k != "active"}),
        )
    }
    out["import_user"] = probe.run(
        ["--standalone", "auth", "import"], {**user, **off}, neutral, stdin=json.dumps([row])
    ).stdout.strip()
    out["user_list"] = _json(
        probe.run(
            ["--standalone", "auth", "list", "--format", "json"], {**user, **off}, neutral
        ).stdout
    )
    # The Hub's read: only the data directory is the user's; config, state and cache are scratch.
    reader = {**probe.home("cred-reader"), "XDG_DATA_HOME": user["XDG_DATA_HOME"], **off}
    data_dir = Path(user["XDG_DATA_HOME"])
    config_dir = Path(user["XDG_CONFIG_HOME"])
    before_data, before_config = _snapshot(data_dir), _snapshot(config_dir)
    exported = probe.run(
        ["--standalone", "--log-level", "none", "auth", "export"], reader, neutral
    ).stdout
    after_data = _snapshot(data_dir)
    out["read_by_hub"] = {
        "export_shape": [{**e, "value": {**e["value"], "key": "<fake>"}} for e in _json(exported)],
        "user_config_unchanged": before_config == _snapshot(config_dir),
        "user_data_files_changed": sorted(
            k for k in after_data if before_data.get(k) != after_data[k]
        ),
    }
    out["agent_import"] = probe.run(
        ["--standalone", "auth", "import"], {**agent, **off}, neutral, stdin=exported
    ).stdout.strip()
    out["agent_list_after_import"] = _json(
        probe.run(
            ["--standalone", "auth", "list", "--format", "json"], {**agent, **off}, neutral
        ).stdout
    )
    rotated = [{**row, "value": {"type": "key", "key": "sk-ant-fake-user-ROTATED"}}]
    out["reimport_same_id"] = probe.run(
        ["--standalone", "auth", "import"], {**agent, **off}, neutral, stdin=json.dumps(rotated)
    ).stdout.strip()
    agent_export = _json(
        probe.run(["--standalone", "auth", "export"], {**agent, **off}, neutral).stdout
    )
    out["reimport_kept_old_key"] = agent_export[0]["value"]["key"] == FAKE_USER_KEY
    probe.run(["--standalone", "auth", "logout", "anthropic", "c1"], {**user, **off}, neutral)
    empty = probe.run(["--standalone", "auth", "export"], {**user, **off}, neutral).stdout
    out["user_export_after_logout"] = _json(empty)
    out["import_empty"] = probe.run(
        ["--standalone", "auth", "import"], {**agent, **off}, neutral, stdin=empty
    ).stdout.strip()
    out["agent_list_after_empty_import"] = _json(
        probe.run(
            ["--standalone", "auth", "list", "--format", "json"], {**agent, **off}, neutral
        ).stdout
    )
    probe.run(["--standalone", "auth", "logout", "anthropic", "c1"], {**agent, **off}, neutral)
    out["agent_list_after_logout"] = _json(
        probe.run(
            ["--standalone", "auth", "list", "--format", "json"], {**agent, **off}, neutral
        ).stdout
    )
    return out


def main() -> None:
    network = "--no-network" not in sys.argv
    root = Path(tempfile.mkdtemp(prefix="aw-opencode-probe-")).resolve()
    probe = Probe(root)
    version = probe.run(["--version"], {}, root).stdout.strip()
    recording = {
        "opencode_version": version,
        "recorded_with": "hub/tests/fixtures/opencode/record_home.py",
        "repo_config": repo_config(probe, network),
        "user_setup": user_setup(probe),
        "credentials": credentials(probe),
    }
    if network:
        recording["env_key"] = env_key(probe)
    OUT.write_text(json.dumps(probe.clean(recording), indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(root, ignore_errors=True)
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
