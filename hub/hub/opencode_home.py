"""The Hub-owned OpenCode an OpenCode runner runs in (`opencode-is-a-fourth-runner`, D2-D4, D6, D7).

What the real OpenCode does here was recorded on v2.4.4 by
`hub/tests/fixtures/opencode/record_home.py` (its README says what each probe showed); every
choice below rests on one of those observations, and the tests replay them.

**Homes (D2, D3).** An agent's OpenCode is `<root>/<project id>/agents/<agent>/` and the project's
one-shot calls run in `<root>/<project id>/_worker/`, each with `config/`, `data/`, `state/` and
`cache/` beneath it, which the run's four XDG variables name. `<root>` is
`~/.agentweave/hub/opencode`. Agents sit under `agents/` because an agent may be named `_worker`
(`AGENT_NAME_RE`), and sharing the worker's home would hand it the worker's sessions. Sessions
live in `data/`, so a conversation resumes in the same home on its next turn.

**The Hub's config is the posture (D4).** `config/opencode/opencode.json` is rewritten at every
launch: every permission `ask` (the worker's: every one `deny`), compaction automatic at
OpenCode's defaults, the agent's stable context as an `instructions` file (recorded: it reaches the
model), and each Hub-set provider as `provider.<id>` with its key read from `{env:<variable>}`
(recorded: OpenCode sends that variable's value, and no file holds it). The Hub's MCP server is
not in it: over ACP, OpenCode starts the servers `session/new` names and not its config's `mcp`
entry (recorded by `acp-transport`, `acp-mcp.jsonl`), so `opencode_acp` names it there. Anything else in that directory is removed first: it is
a config layer OpenCode loads plugins, agents and commands from. The same settings also travel in
`OPENCODE_CONFIG_CONTENT`, OpenCode's last config layer, so a repository's honoured config cannot
override them (recorded). OpenCode drops a key it does not know without an error, so the keys are
pinned by `test_opencode_home.py`.

**The repository's config (D7).** Ignored, the default: `OPENCODE_DISABLE_PROJECT_CONFIG=1` keeps
the repository's `opencode.json` and `.opencode/` out (recorded: its plugin did not load and its
allow rules had no effect). Honoured: they are read, and the Hub's settings above still win. The
worker always ignores them.

**Sign-ins (D6).** `signed_in_sources` is the one place that says which providers a project's
OpenCode can reach: OpenCode's free models, the user's own sign-ins (`opencode auth list`), and
the providers set up through the Hub. At each launch `copy_sign_ins` replaces the home's
credentials with the user's: it logs out everything the home holds and imports the user's
`opencode auth export` (recorded: an import skips an id already present and removes nothing, so
a plain import could neither rotate a key nor carry a sign-out). The user's home is only read, with
only `XDG_DATA_HOME` left the user's and the other three pointing at Hub scratch, in a Hub-owned
directory with project config off -- an OpenCode command run inside a repository loads that
repository's plugin (recorded). OpenCode itself appends its log and touches its database's WAL
when it opens the user's data; no config or credential there changes. Nothing the Hub writes, logs
or returns holds a key: the export is passed from one process's stdout to the other's stdin.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .subprocess_windows import no_console_kwargs

logger = logging.getLogger(__name__)

#: The oldest OpenCode the Hub drives (D8): every observation the design rests on was made on it.
MIN_VERSION: Tuple[int, int, int] = (2, 4, 4)
MIN_VERSION_TEXT = "2.4.4"
OPENCODE_BINARY = "opencode"
#: The name the Hub's MCP server is registered under, as for Claude and Copilot.
HUB_MCP_SERVER_NAME = "agentweave"

REPO_CONFIG_IGNORED = "ignored"
REPO_CONFIG_HONOURED = "honoured"

FREE_PROVIDER = "opencode"
VIA_FREE = "free"
VIA_OPENCODE = "opencode"
VIA_AGENTWEAVE = "agentweave"

CONFIG_NAME = "opencode.json"
#: Where an agent's stable context lives in its home, outside the config directory every launch
#: empties.
INSTRUCTIONS_DIR = "instructions"
INSTRUCTIONS_NAME = "agentweave.md"
_XDG = (
    ("config", "XDG_CONFIG_HOME"),
    ("data", "XDG_DATA_HOME"),
    ("state", "XDG_STATE_HOME"),
    ("cache", "XDG_CACHE_HOME"),
)
_TIMEOUT_SECONDS = 60
_COMPONENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_VARIABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class OpenCodeError(RuntimeError):
    """An OpenCode command the Hub ran failed. Its message never carries a command's output,
    which for `auth export` is the user's credentials."""


# --- where things are ---------------------------------------------------------------------------


def opencode_root() -> Path:
    """`~/.agentweave/hub/opencode`, read at call time so a patched home is honoured."""
    return Path.home() / ".agentweave" / "hub" / "opencode"


def _component(value: str, what: str) -> str:
    # A project id is not always `proj-<hex>` (an adopted folder's marker names it), so a
    # hand-written one could read `..\x`.
    if not isinstance(value, str) or not _COMPONENT_RE.fullmatch(value) or value in (".", ".."):
        raise ValueError(f"{what} {value!r} cannot name an OpenCode home directory")
    return value


def _inside_root(path: Path) -> Path:
    root = opencode_root().resolve()
    if root not in path.resolve().parents:
        raise ValueError(f"the OpenCode home {path} resolves outside {root}")
    return path


def agent_home_path(project_id: str, agent: str) -> Path:
    return _inside_root(
        opencode_root()
        / _component(project_id, "Project id")
        / "agents"
        / _component(agent, "Agent name")
    )


def worker_home_path(project_id: str) -> Path:
    return _inside_root(opencode_root() / _component(project_id, "Project id") / "_worker")


def _reader_dir() -> Path:
    """Scratch config, state and cache for reading the user's sign-ins, and the directory those
    reads run in: Hub-owned, never a repository (see the module docstring)."""
    return opencode_root() / "_reader"


@dataclass(frozen=True)
class OpenCodeHome:
    path: Path

    def xdg(self) -> Dict[str, str]:
        return {var: str(self.path / part) for part, var in _XDG}

    @property
    def config_dir(self) -> Path:
        return self.path / "config" / "opencode"

    @property
    def config_file(self) -> Path:
        return self.config_dir / CONFIG_NAME


def ensure_home(path: Path) -> OpenCodeHome:
    home = OpenCodeHome(path)
    for part, _var in _XDG:
        (path / part).mkdir(parents=True, exist_ok=True, mode=0o700)
    home.config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return home


# --- the Hub's config (D4) -----------------------------------------------------------------------


@dataclass(frozen=True)
class HubProvider:
    """A provider set up through the Hub: OpenCode's id for it, and the variable naming its key."""

    provider: str
    api_key_var: str


def hub_provider(value: Any) -> Optional[HubProvider]:
    """A stored `{provider, api_key_var}` (a project's entry, or an OpenCode runner's
    `provider_config`) as a `HubProvider`, or None for anything not so shaped."""
    if not isinstance(value, Mapping):
        return None
    provider, var = value.get("provider"), value.get("api_key_var")
    if not isinstance(provider, str) or not _PROVIDER_RE.match(provider):
        return None
    if not isinstance(var, str) or not _VARIABLE_RE.match(var):
        return None
    return HubProvider(provider, var)


def hub_providers(values: Optional[Iterable[Any]]) -> List[HubProvider]:
    out: List[HubProvider] = []
    for value in values or ():
        parsed = hub_provider(value)
        if parsed is not None and all(p.provider != parsed.provider for p in out):
            out.append(parsed)
    return out


def launch_providers(project_providers: Any, provider_config: Any = None) -> List[HubProvider]:
    """The Hub-set providers a launch writes into its config: the project's, plus the runner's
    own `provider_config` when it names one the project does not (an OpenCode runner may carry
    its provider itself, `runner_provider`)."""
    providers = hub_providers(project_providers)
    own = hub_provider(provider_config)
    if own is not None and all(p.provider != own.provider for p in providers):
        providers.append(own)
    return providers


def render_config(
    *,
    worker: bool,
    providers: Sequence[HubProvider] = (),
    instructions: Sequence[str] = (),
) -> Dict[str, Any]:
    """The settings every OpenCode the Hub starts runs under, written to the home's
    `opencode.json` and passed as `OPENCODE_CONFIG_CONTENT`. Nothing from the user's own config."""
    config: Dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        # Every request reaches the Hub's judge and posture over ACP (D4); a one-shot call is
        # offered nothing at all (D3).
        "permission": {"*": "deny" if worker else "ask"},
        # Always on, at OpenCode's own thresholds (FR-9): no threshold is set.
        "compaction": {"auto": True},
        "autoupdate": False,
        "share": "disabled",
    }
    if not worker and instructions:
        config["instructions"] = [str(path) for path in instructions]
    if providers:
        config["provider"] = {
            p.provider: {"options": {"apiKey": "{env:" + p.api_key_var + "}"}} for p in providers
        }
    return config


def write_config(home: OpenCodeHome, config: Mapping[str, Any]) -> Tuple[str, ...]:
    """Rewrite the home's `opencode.json` and remove everything else in its config directory, a
    layer OpenCode loads plugins, agents and commands from. Returns what was removed."""
    removed: List[str] = []
    for entry in sorted(home.config_dir.iterdir()):
        if entry.name == CONFIG_NAME:
            continue
        removed.append(entry.name)
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
    home.config_file.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    if removed:
        logger.info("removed from %s before launch: %s", home.config_dir, ", ".join(removed))
    return tuple(removed)


# --- the run's environment -----------------------------------------------------------------------


def catalogue_providers() -> List[Dict[str, Any]]:
    """OpenCode's provider list, from its cached models.dev catalogue: `{id, label, env_var,
    env}` sorted by label, `env_var` the variable its key usually sits in. Empty when the cache
    cannot be read."""
    from .model_catalog import _opencode_cache

    cache, _reason = _opencode_cache()
    out: List[Dict[str, Any]] = []
    for provider_id, entry in (cache or {}).items():
        if not isinstance(provider_id, str) or not isinstance(entry, dict):
            continue
        env = [v for v in entry.get("env") or () if isinstance(v, str) and _VARIABLE_RE.match(v)]
        out.append(
            {
                "id": provider_id,
                "label": str(entry.get("name") or provider_id),
                "env_var": env[0] if env else None,
                "env": env,
            }
        )
    out.sort(key=lambda p: (p["label"].lower(), p["id"]))
    return out


def project_catalog(project_providers: Any) -> Any:
    """OpenCode's `ProviderDescriptor` as one project sees it: the catalogue's models plus those of
    the providers the project set up through the Hub (D6), or `None` when it set up none. The one
    answer the project's model picker and its runner routes both judge a model by."""
    hub_set = hub_providers(project_providers)
    if not hub_set:
        return None
    from .model_catalog import opencode_provider_with

    labels = {p["id"]: p["label"] for p in catalogue_providers()}
    return opencode_provider_with(
        [(p.provider, labels.get(p.provider, p.provider)) for p in hub_set]
    )


def run_env(
    base: Mapping[str, str],
    home: OpenCodeHome,
    *,
    config: Mapping[str, Any],
    repo_config: str = REPO_CONFIG_IGNORED,
    providers: Sequence[HubProvider] = (),
) -> Dict[str, str]:
    """The environment an OpenCode the Hub starts runs with (FR-4).

    From *base* (the Hub's own, or a run's), it drops every `OPENCODE_*` and XDG variable -- an
    inherited `OPENCODE_CONFIG_DIR` or `OPENCODE_CONFIG` would add a layer of the user's -- and
    every provider key variable OpenCode's catalogue names, except a Hub-set provider's own:
    OpenCode signs a provider in from its variable alone, and only D6's sources may reach a run.
    """
    keep = {p.api_key_var for p in providers}
    provider_vars = {v for p in catalogue_providers() for v in p["env"]} - keep
    env = {
        k: v
        for k, v in base.items()
        if not k.upper().startswith("OPENCODE_")
        and k.upper() not in {var for _part, var in _XDG}
        and k not in provider_vars
    }
    env.update(home.xdg())
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config, separators=(",", ":"))
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    if repo_config != REPO_CONFIG_HONOURED:
        env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
    return env


# --- running OpenCode ----------------------------------------------------------------------------


def opencode_command() -> Optional[List[str]]:
    """The command that runs OpenCode, or None when it is not installed. A function, so tests
    can point it at a fake."""
    found = shutil.which(OPENCODE_BINARY)
    return [found] if found else None


def _run(
    args: Sequence[str],
    env: Mapping[str, str],
    *,
    stdin: Optional[str] = None,
    cwd: Optional[Path] = None,
) -> subprocess.CompletedProcess:
    command = opencode_command()
    if command is None:
        raise OpenCodeError("OpenCode is not installed")
    workdir = cwd or _reader_dir()
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        return subprocess.run(
            [*command, *args],
            env=dict(env),
            cwd=str(workdir),
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TIMEOUT_SECONDS,
            **no_console_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenCodeError(f"opencode {args[0] if args else ''} could not run: {exc}") from None


def _checked(args: Sequence[str], env: Mapping[str, str], **kwargs: Any) -> str:
    result = _run(args, env, **kwargs)
    if result.returncode != 0:
        # Never the output: an export's is the user's credentials.
        raise OpenCodeError(f"opencode {' '.join(args[1:3])} exited {result.returncode}")
    return result.stdout


# --- the install verdict (FR-2) ------------------------------------------------------------------


def parse_version(text: str) -> Optional[Tuple[int, int, int]]:
    match = _VERSION_RE.search(text or "")
    if not match:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


#: `(command, binary stamp) -> verdict` of the last read. Keyed on the binary's own file, which an
#: install, upgrade or removal changes, so the next read after one runs OpenCode again.
_install_memo: Optional[Tuple[Any, Dict[str, Any]]] = None


def _binary_stamp(command: Sequence[str]) -> Tuple[Any, ...]:
    stamps: List[Any] = [tuple(command)]
    for part in command:
        try:
            stat = os.stat(part)
        except OSError:
            continue
        stamps.append((stat.st_mtime_ns, stat.st_size))
    return tuple(stamps)


def install_verdict() -> Dict[str, Any]:
    """`{state: ready, version}`, `{state: missing}` or `{state: old, version, required}`, as
    `opencode --version` reports it. A version that cannot be read is treated as too old."""
    global _install_memo
    command = opencode_command()
    if command is None:
        return {"state": "missing"}
    stamp = _binary_stamp(command)
    if _install_memo is not None and _install_memo[0] == stamp:
        return dict(_install_memo[1])
    try:
        result = _run(["--version"], os.environ)
    except OpenCodeError:
        return {"state": "missing"}
    printed = (result.stdout or result.stderr or "").strip()
    version = parse_version(printed)
    text = ".".join(str(p) for p in version) if version else (printed[:40] or "unknown")
    verdict: Dict[str, Any]
    if version is None or version < MIN_VERSION:
        verdict = {"state": "old", "version": text, "required": MIN_VERSION_TEXT}
    else:
        verdict = {"state": "ready", "version": text}
    _install_memo = (stamp, verdict)
    return dict(verdict)


# --- the user's own sign-ins (D6) ----------------------------------------------------------------


def _reader_env() -> Dict[str, str]:
    """The Hub's environment with only `XDG_DATA_HOME` (where OpenCode keeps credentials) left as
    the user's: config, state and cache are Hub scratch, so the user's config and plugins are
    neither read nor run, and project config is off."""
    scratch = _reader_dir()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("OPENCODE_")}
    for part, var in _XDG:
        if var == "XDG_DATA_HOME":
            continue
        (scratch / part).mkdir(parents=True, exist_ok=True, mode=0o700)
        env[var] = str(scratch / part)
    env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    return env


def user_credential_store() -> Path:
    """The user's OpenCode database, where v2.4.4 keeps sign-ins: `$XDG_DATA_HOME/opencode`, else
    `~/.local/share/opencode` (Windows too, observed)."""
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "opencode" / "opencode.db"


def _store_stamp() -> Tuple[Any, ...]:
    """What the sign-in memo is keyed on: the user's credential rows when the store can be read as
    OpenCode's database, else its files' stamps. Not the files alone: `opencode.db` is also where
    OpenCode keeps its sessions, so a running OpenCode rewrites them every few seconds, every read
    then ran `opencode auth list` (~1.4 s), and every catalog lookup paid it on the event loop
    (F1227). The rows are named by id, integration, active flag and update time -- never `value`,
    the secret -- so a sign-in, sign-out or re-sign-in changes the key and nothing else does."""
    rows = _credential_rows(user_credential_store())
    return ("rows", rows) if rows is not None else ("files", _file_stamp())


def _credential_rows(store: Path) -> Optional[Tuple[Tuple[Any, ...], ...]]:
    if not store.is_file():
        return None
    try:
        conn = sqlite3.connect(f"{store.as_uri()}?mode=ro", uri=True, timeout=1)
        try:
            return tuple(
                conn.execute(
                    "SELECT id, integration_id, active, time_updated FROM credential ORDER BY id"
                ).fetchall()
            )
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _file_stamp() -> Tuple[Tuple[int, int], ...]:
    store = user_credential_store()
    stamps = []
    for path in (store, store.with_name(store.name + "-wal")):
        try:
            stat = path.stat()
        except OSError:
            stamps.append((0, 0))
            continue
        stamps.append((stat.st_mtime_ns, stat.st_size))
    return tuple(stamps)


#: `(store stamp, providers)` of the last successful read. Keyed on the credential database's own
#: files, which a sign-in or sign-out writes, so the next read after one always runs OpenCode
#: again; nothing is kept on a clock.
_user_memo: Optional[Tuple[Any, Tuple[Tuple[str, str], ...]]] = None


def parse_auth_list(text: str) -> Tuple[Tuple[str, str], ...]:
    """`(integration id, name)` for each integration `opencode auth list --format json` shows with
    at least one credential."""
    try:
        data = json.loads(text)
    except ValueError:
        return ()
    out: List[Tuple[str, str]] = []
    for entry in data if isinstance(data, list) else ():
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        connections = [c for c in entry.get("connections") or () if isinstance(c, dict)]
        if connections:
            out.append((entry["id"], str(entry.get("name") or entry["id"])))
    return tuple(out)


def user_signed_in() -> Tuple[Tuple[str, str], ...]:
    """The providers the user signed in to with OpenCode's own login, as `(id, name)`; empty when
    OpenCode is missing or cannot say. Never raises."""
    global _user_memo
    if opencode_command() is None:
        return ()
    stamp = _store_stamp()
    if _user_memo is not None and _user_memo[0] == stamp:
        return _user_memo[1]
    try:
        text = _checked(["--standalone", "auth", "list", "--format", "json"], _reader_env())
    except OpenCodeError as exc:
        logger.warning("could not read the user's OpenCode sign-ins: %s", exc)
        return ()
    providers = parse_auth_list(text)
    _user_memo = (stamp, providers)
    return providers


@dataclass(frozen=True)
class Source:
    """One place a project's OpenCode models come from (the sign-ins route's `sources`)."""

    id: str
    label: str
    via: str
    env_var: Optional[str] = None
    env_var_set: Optional[bool] = None
    models: int = 0
    extra: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "id": self.id,
            "label": self.label,
            "via": self.via,
            "models": self.models,
        }
        if self.via == VIA_AGENTWEAVE:
            out["env_var"] = self.env_var
            out["env_var_set"] = bool(self.env_var_set)
        return out


def _labels() -> Dict[str, str]:
    return {p["id"]: p["label"] for p in catalogue_providers()}


def signed_in_sources(
    hub_set: Sequence[HubProvider] = (), env: Optional[Mapping[str, str]] = None
) -> List[Source]:
    """Where a project's OpenCode models come from, computed now (D6): OpenCode's free models
    always, each provider the user signed in to with OpenCode, and each provider set up through
    the Hub (with whether the Hub's environment holds its variable). The picker, the launch
    verdict, the sign-ins route and the launch all read this. Never raises."""
    from .model_catalog import opencode_model_count

    environment = os.environ if env is None else env
    labels = _labels()
    sources = [
        Source(
            FREE_PROVIDER,
            "OpenCode's free models",
            VIA_FREE,
            models=opencode_model_count(FREE_PROVIDER, free_only=True),
        )
    ]
    for provider_id, name in user_signed_in():
        if provider_id == FREE_PROVIDER:
            continue
        sources.append(
            Source(
                provider_id,
                labels.get(provider_id, name),
                VIA_OPENCODE,
                models=opencode_model_count(provider_id),
            )
        )
    for provider in hub_set:
        sources.append(
            Source(
                provider.provider,
                labels.get(provider.provider, provider.provider),
                VIA_AGENTWEAVE,
                env_var=provider.api_key_var,
                env_var_set=bool(environment.get(provider.api_key_var)),
                models=opencode_model_count(provider.provider),
            )
        )
    return sources


# --- the copy at each launch (D6) ----------------------------------------------------------------


def _credential_ids(listed: str) -> List[Tuple[str, str]]:
    """`(integration id, credential id)` for every credential `auth list --format json` shows."""
    try:
        data = json.loads(listed)
    except ValueError:
        return []
    out: List[Tuple[str, str]] = []
    for entry in data if isinstance(data, list) else ():
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        for connection in entry.get("connections") or ():
            if (
                isinstance(connection, dict)
                and connection.get("type") == "credential"
                and isinstance(connection.get("id"), str)
            ):
                out.append((entry["id"], connection["id"]))
    return out


def copy_sign_ins(home: OpenCodeHome) -> int:
    """Replace *home*'s credentials with the user's own OpenCode sign-ins; return how many were
    imported. Everything the home held is logged out first, so a sign-out or a rotated key is
    carried on this launch. A failure to read the user's leaves the home holding none, and raises.
    """
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("OPENCODE_")}
    env.update(home.xdg())
    env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    exported: Optional[str] = None
    failure: Optional[OpenCodeError] = None
    try:
        exported = _checked(
            ["--standalone", "--log-level", "none", "auth", "export"], _reader_env()
        )
        rows = json.loads(exported)
        if not isinstance(rows, list):
            raise ValueError
    except OpenCodeError as exc:
        failure = exc
        rows = []
    except ValueError:
        failure = OpenCodeError("opencode auth export printed something other than a list")
        rows = []
    held = _credential_ids(_checked(["--standalone", "auth", "list", "--format", "json"], env))
    for integration, credential in held:
        _checked(["--standalone", "auth", "logout", integration, credential], env)
    if failure is not None:
        raise failure
    if rows:
        _checked(["--standalone", "auth", "import"], env, stdin=exported)
    return len(rows)


# --- preparing a launch --------------------------------------------------------------------------


@dataclass(frozen=True)
class PreparedLaunch:
    home: OpenCodeHome
    config: Dict[str, Any]
    #: `repr=False`: the Hub's environment holds keys.
    env: Dict[str, str] = field(repr=False)
    removed: Tuple[str, ...] = ()


def prepare_agent_launch(
    project_id: str,
    agent: str,
    *,
    base_env: Mapping[str, str],
    stable_context: Optional[str] = None,
    repo_config: str = REPO_CONFIG_IGNORED,
    providers: Sequence[HubProvider] = (),
) -> PreparedLaunch:
    """Make the agent's home ready for one turn: its config rewritten (D4), its stable context
    (charter and briefing) written as the config's `instructions` file, the user's sign-ins copied
    in (D6), and the environment its `opencode acp` runs with."""
    home = ensure_home(agent_home_path(project_id, agent))
    instructions: List[str] = []
    if stable_context:
        target = home.path / INSTRUCTIONS_DIR / INSTRUCTIONS_NAME
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target.write_text(stable_context, encoding="utf-8")
        instructions.append(str(target))
    config = render_config(worker=False, providers=providers, instructions=instructions)
    removed = write_config(home, config)
    copy_sign_ins(home)
    env = run_env(base_env, home, config=config, repo_config=repo_config, providers=providers)
    return PreparedLaunch(home=home, config=config, env=env, removed=removed)


def prepare_worker_launch(
    project_id: str,
    *,
    base_env: Mapping[str, str],
    providers: Sequence[HubProvider] = (),
) -> PreparedLaunch:
    """As `prepare_agent_launch`, for the project's one-shot home (D3): every tool denied, no MCP,
    and the repository's config ignored whatever the project's setting."""
    home = ensure_home(worker_home_path(project_id))
    config = render_config(worker=True, providers=providers)
    removed = write_config(home, config)
    copy_sign_ins(home)
    env = run_env(
        base_env, home, config=config, repo_config=REPO_CONFIG_IGNORED, providers=providers
    )
    return PreparedLaunch(home=home, config=config, env=env, removed=removed)


# --- the launch verdict (FR-2) -------------------------------------------------------------------


def model_provider(model: Optional[str]) -> str:
    """The provider of an OpenCode model id `<provider>/<model>`; the free provider for none."""
    if not isinstance(model, str) or "/" not in model:
        return FREE_PROVIDER
    return model.split("/", 1)[0]


def launch_verdict(
    config: Mapping[str, Any], *, env: Optional[Mapping[str, str]] = None
) -> Dict[str, Any]:
    """Whether an OpenCode runner can run a turn, by the three causes FR-2 names, each with what to
    do: OpenCode missing, older than `MIN_VERSION`, or no provider signed in for its model.

    *config* is `runner_provider.runner_probe_config`'s, plus `opencode_providers` (the project's
    Hub-set providers) where the caller knows the project. Same keys as `probe_agent`'s verdict.
    """
    environment = os.environ if env is None else env
    install = install_verdict()
    cli = OPENCODE_BINARY
    base = {"runner": "opencode", "cli": cli}
    if install["state"] == "missing":
        return {
            **base,
            "present": False,
            "authorized": False,
            "runnable": False,
            "reason": (
                "OpenCode isn't installed on this computer. Install OpenCode "
                f"{MIN_VERSION_TEXT} or newer from opencode.ai, then try again."
            ),
        }
    if install["state"] == "old":
        return {
            **base,
            "present": True,
            "authorized": False,
            "runnable": False,
            "version": install["version"],
            "reason": (
                f"OpenCode {install['version']} is older than the {MIN_VERSION_TEXT} AgentWeave "
                f"needs. Upgrade it (opencode upgrade) to {MIN_VERSION_TEXT} or newer, then try "
                "again."
            ),
        }
    provider = model_provider(config.get("model"))
    hub_set = launch_providers(config.get("opencode_providers"), config.get("provider_config"))
    verdict = {**base, "present": True, "version": install["version"]}
    if provider == FREE_PROVIDER:
        return {**verdict, "authorized": True, "runnable": True, "reason": None}
    hub = next((p for p in hub_set if p.provider == provider), None)
    if hub is not None and environment.get(hub.api_key_var):
        return {**verdict, "authorized": True, "runnable": True, "reason": None}
    if any(provider_id == provider for provider_id, _name in user_signed_in()):
        return {**verdict, "authorized": True, "runnable": True, "reason": None}
    label = _labels().get(provider, provider)
    model = config.get("model")
    if hub is not None:
        reason = (
            f"{model} can't run: {label} is set up in AgentWeave with the variable "
            f"{hub.api_key_var}, which the Hub's environment does not hold. Set it and restart "
            f"the Hub, or sign in to {label} with OpenCode (opencode auth login {provider})."
        )
    else:
        reason = (
            f"{model} can't run: {label} isn't signed in. Sign in with OpenCode (opencode auth "
            f"login {provider}), or set {label} up in the project's OpenCode sign-ins (project "
            "settings)."
        )
    return {**verdict, "authorized": False, "runnable": False, "reason": reason}
