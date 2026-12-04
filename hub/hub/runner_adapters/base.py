"""The ABCs and value types every runner adapter implements (design D1/D3).

Why an ABC and not a `typing.Protocol`: an adapter that leaves out a member has to fail when the
table is built, not when a run reaches the missing branch. An ABC refuses to instantiate with an
abstract member unimplemented; a `Protocol` is only checked by `mypy`, which runs over `src/` only
(CLAUDE.md), so it would give the Hub no check at all.

Why the transport is its own object, separate from the adapter: Codex has two transports, `exec`
(a stream) and `app-server` (an RPC peer), and a runner's flags pick between them. The members that
differ by *transport* (argv, parsing, spawn kind, post-run accounting, approval channel, instruction
channel) sit on the transport; the members that differ by *runner* sit on the adapter.

This module must not import `hub.db`, `hub.worker`, `hub.launchability` or `hub.api` — a run's
command line has to be buildable with no database connection (D1). `test_runner_adapters_imports.py`
checks that in a fresh interpreter.
"""

from __future__ import annotations

import os
import shutil  # noqa: F401 -- `hub.runner_adapters.base.shutil.which` is what tests patch
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    ClassVar,
    Dict,
    List,
    Literal,
    Mapping,
    NotRequired,
    Optional,
    Sequence,
    Tuple,
    TypedDict,
)

from .. import binaries
from ..codex_appserver import TurnOutcome
from ..runner_parsing import AccountingSample, ParsedLine
from .one_shot import OneShotFailure, WorkerUsage


class LaunchVerdict(TypedDict):
    """Same keys as `launchability.probe_agent` returns today."""

    runner: str
    cli: Optional[str]
    present: bool
    authorized: bool
    runnable: bool
    reason: Optional[str]
    # Copilot's, read from Copilot itself (`a-copilot-agent-runs-over-acp` D15): the cached
    # verdict is still being refreshed, the version it reported, and why the probe failed.
    verdict_pending: NotRequired[bool]
    version: NotRequired[str]
    probe_error: NotRequired[str]


def probe_binary(
    binary: str, cli_override: Optional[str], name: str
) -> Tuple[str, bool, Optional[str]]:
    """(cli, present, reason) for the binary a run would spawn (design D14).

    Shared by `RunnerAdapter.launchability` and `launchability.probe_agent`'s legacy path, so a
    pinned-override check and a PATH lookup cannot drift between them. `cli_override`, when set, is
    checked as a file directly; otherwise `binary` (falling back to `name` when falsy, exactly as
    the legacy table's `LEGACY_RUNNER_CLI.get(runner) or name` does) is looked up on PATH. Calls
    `shutil.which`/`os.path.isfile` through the module attribute, never a `from shutil import
    which` — the ~220 test patches that used to target `hub.launchability.shutil.which` now target
    `hub.runner_adapters.base.shutil.which` instead (design D6, review 4; moved by task 3.2).
    """
    cli = str(cli_override) if cli_override else (binary or name)
    if cli_override:
        present = os.path.isfile(cli_override) and os.access(cli_override, os.X_OK)
        reason = (
            None if present else f"Pinned runner CLI {cli_override!r} is not an executable file."
        )
    else:
        # Remembered per PATH (`binaries`, D4); a patched `shutil.which` is still asked directly.
        present = binaries.which(cli) is not None
        reason = None if present else f"Runner CLI {cli!r} was not found in PATH."
        windows = None if present else binaries.windows_copy(cli)
        if windows:
            reason = (
                f"Runner CLI {cli!r} was found only as a Windows copy ({windows}), which cannot "
                f"run here. Install the Linux {cli} CLI inside WSL."
            )
    return cli, present, reason


@dataclass(frozen=True)
class AccessAxes:
    """Three independent axes of what a run can reach and who answers it (design D4)."""

    tool_surface: Literal["mcp", "none"]  # axis 1: is the Hub's MCP server injected
    approvals: Literal["mcp_permission_tool", "rpc", "none"]  # axis 2: how the Hub answers calls
    plane: Literal["mcp", "cli"]  # axis 3: what the run is *given* to reach the plane


@dataclass(frozen=True)
class LaunchRequest:
    """Today's `build_command` parameters, plus the resolved `axes` (design D3/D6)."""

    prompt: str
    axes: AccessAxes
    model: Optional[str] = None
    context_file: Optional[Path] = None
    session_id: Optional[str] = None
    yolo: bool = False
    mcp_command: Optional[List[str]] = None
    extra_flags: Optional[List[str]] = None
    control_overrides: Optional[Dict[str, str]] = None
    restrict_spec_writes: bool = False
    # What the run is told it reaches the Hub with (`a-run-reaches-the-hub-without-mcp` D16): a
    # Claude spec turn told `shim` keeps `Write`, for its call command's arguments file.
    described_access_path: str = "mcp"


@dataclass(frozen=True)
class RpcTurnRequest:
    """One Codex app-server (or, later, ACP) turn's inputs (design D3).

    `env` is `repr=False`: it carries the run's tokens, and a dataclass `repr` in a log line would
    print them (consistency pass, 2026-09-28).
    """

    cli: str
    cwd: str
    env: Optional[Dict[str, str]] = field(repr=False)
    prompt: str
    model: Optional[str]
    resume_session_id: Optional[str]
    yolo: bool
    mcp_command: Optional[List[str]]
    config_overrides: Optional[Dict[str, Any]]
    permission_mode: Optional[str]
    workspace: Optional[str]
    extra_flags: Optional[List[str]]
    restrict_spec_writes: bool
    # Copilot's (`a-copilot-agent-runs-over-acp` D18): the agent the turn runs as, and the context
    # its ACP transport sends rather than renders into argv. Codex's app-server reads none of them.
    agent: Optional[str] = None
    per_turn_context: Optional[str] = None
    tool_surface_context: Optional[str] = None
    stable_context: Optional[str] = None
    control_overrides: Optional[Dict[str, str]] = None
    told_access_path: Optional[str] = None
    # Only the config keys a turn reads (`copilot_github_mcp`), filled by the trigger -- never the
    # agent's whole config, which carries its `env_vars` (slice 5, review 2026-09-28, finding 14).
    agent_config: Mapping[str, Any] = field(default_factory=dict)
    # Codex's app-server (F325): the run's whole canonical context, sent as the thread's developer
    # instructions because this transport reads no argv for `model_instructions_file` to ride on.
    developer_instructions: Optional[str] = None
    # D9, for a transport that `tests_mcp_before_first_prompt` and sends the whole context itself
    # (Codex's app-server, F1191): each surface's `notice` and canonical `context`, read once the
    # run's own test has decided which it is told.
    surfaces: Optional[Mapping[str, Mapping[str, str]]] = None


@dataclass(frozen=True)
class RpcCallbacks:
    """What an `RpcTransport.run_turn` reports back to its caller (design D3)."""

    on_event: Callable[..., Awaitable[None]]
    on_usage: Callable[..., Awaitable[None]]
    on_accounting: Callable[..., Awaitable[None]]
    on_session: Callable[[str], Awaitable[None]]
    should_interrupt: Callable[[], bool]
    request_approval: Callable[..., Awaitable[bool]]
    on_refusal: Callable[..., Awaitable[None]]
    #: Copilot's D7: the saved session named nothing that exists, so a new one is being started and
    #: the conversation's old binding may be replaced. Codex's app-server never calls it.
    on_session_missing: Optional[Callable[[str], Awaitable[None]]] = None
    #: `a-run-reaches-the-hub-without-mcp` D1: the harness's own report about the Hub's tool
    #: server (`connected` or `failed`), for a run given it. Codex's app-server calls it.
    on_mcp_status: Optional[Callable[[str], Awaitable[Any]]] = None
    #: D9, for a transport that `tests_mcp_before_first_prompt`: wait (bounded, honouring the
    #: interrupt) for this run's tool server to announce itself; True when it did.
    await_mcp_announce: Optional[Callable[[], Awaitable[bool]]] = None
    #: D9: `(surface, tested, quote) -> [notice, tool section]` for the surface the transport
    #: decided after its wait; it also records what the run was told. Total.
    render_surface: Optional[
        Callable[[str, Optional[bool], Optional[str]], Awaitable[List[str]]]
    ] = None
    #: The run's quiet watch (`quiet_turns.QuietWatch`), handed to the turn loop, which feeds it
    #: what the harness sends (`a-long-command-does-not-kill-a-codex-or-copilot-turn` FR-3).
    quiet: Optional[Any] = None


class StreamTransport(ABC):
    """A process whose stdout is parsed line by line (design D3)."""

    kind: ClassVar[Literal["stream"]] = "stream"
    tests_mcp_before_first_prompt: ClassVar[bool] = False
    spawn_kind: ClassVar[Literal["pty", "pipe"]]
    instruction_channel: ClassVar[Optional[str]] = None
    context_window_source: ClassVar[Literal["reported", "catalog"]]

    @abstractmethod
    def build_launch(self, req: LaunchRequest) -> List[str]:
        """The full argv, in today's argv positions — including `inject_mcp`'s fragment and the
        `instruction_channel` flag. Raises only `runner_commands.UnsupportedRunnerError`."""

    @abstractmethod
    def inject_mcp(self, mcp_command: List[str], *, yolo: bool) -> List[str]:
        """The argv fragment that starts the Hub's tool server, with `mcp_env_names` reaching it.
        `build_launch` calls it."""

    @abstractmethod
    def approval_channel(self, tool_surface: str) -> Literal["mcp_permission_tool", "rpc", "none"]:
        """Axis 2 for this transport (design D4)."""

    @abstractmethod
    def map_events(self, line: str, *, model: Optional[str]) -> ParsedLine:
        """One line of stdout (ANSI already stripped) to events, usage, accounting and session id.
        Must not raise."""

    @abstractmethod
    def usage_from(
        self, *, session_id: str, env: Optional[Dict[str, str]], model: Optional[str]
    ) -> Optional[AccountingSample]:
        """Accounting read after the process exits, merged over per-line accounting. Called only
        when a session id is known."""

    # `stop`: a stream is stopped by killing its process tree — generic, so no transport member
    # exists for it (design D3).


class RpcTransport(ABC):
    """A JSON-RPC peer the Hub drives (design D3). Has no `inject_mcp` in this slice (review 9):
    it would have no caller until an ACP transport reads it, and nothing exists without a caller.
    """

    kind: ClassVar[Literal["rpc"]] = "rpc"
    # True for a transport whose harness starts its MCP servers before the Hub sends the first
    # prompt (Copilot over ACP: inside `session/new`), so the run tests itself and the access
    # notice and tool section are rendered after that test (`a-run-reaches-the-hub-without-mcp`
    # D9).
    tests_mcp_before_first_prompt: ClassVar[bool] = False
    instruction_channel: ClassVar[Optional[str]] = None
    context_window_source: ClassVar[Literal["reported", "catalog"]]
    # The `provider_session_cli` a session this transport makes is stored under, when it is not
    # the adapter's own name: Copilot's SDK transport stores `copilot-sdk`, so its sessions and
    # ACP's are never handed to each other (`copilot-runs-through-its-sdk...` D2).
    session_cli: ClassVar[Optional[str]] = None

    def approval_channel(self, tool_surface: str) -> Literal["rpc"]:
        """The Hub answers every server->client request; this does not depend on the tool
        surface."""
        return "rpc"

    @abstractmethod
    def posture_for(self, permission_mode: Optional[str]) -> Optional[str]:
        """Maps the operator's chosen posture onto what this transport's decision function
        reads."""

    @abstractmethod
    def permission_card_label(self, method: str, subject: Mapping[str, Any]) -> str:
        """The `tool_name` an ask-me card shows."""

    @abstractmethod
    def refusal_label(self, method: str, subject: Mapping[str, Any]) -> str:
        """The `tool_name` a `permission_denied` event carries."""

    def workspace_verdict(
        self, method: str, subject: Mapping[str, Any], workspace: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """What "Workspace only" would decide for a request put to the operator, shown on the
        card. Must not raise (`None` on failure). Base default is `None`; a transport that can
        compute one (Codex app-server's `workspace_verdict`) overrides it."""
        return None

    @abstractmethod
    async def run_turn(self, req: RpcTurnRequest, cb: RpcCallbacks) -> TurnOutcome:
        """Spawn the peer, start or resume, send the prompt, answer every request, and map every
        notification onto `cb.on_event`/`on_usage`/`on_accounting`. Call `cb.on_session(id)`
        before the first `on_event`. Honour `cb.should_interrupt()` within one poll interval and
        leave no process behind. Raises only `FileNotFoundError`, `OSError`,
        `asyncio.TimeoutError`, or the transport's own protocol error (`AppServerError`,
        `CopilotACPError`)."""


class RunnerAdapter(ABC):
    """One runner CLI's behaviour, named by the twelve-member brief (design D1/D3)."""

    name: ClassVar[str]
    binary: ClassVar[str]
    display_name: ClassVar[str]
    catalog_provider: ClassVar[str]
    transport_sentinels: ClassVar[Tuple[str, ...]] = ()
    mcp_tool_prefix: ClassVar[Optional[str]] = None
    host_tool_note: ClassVar[Optional[str]] = None
    # How the host loads a tool it lists as deferred, said only when the tools come over MCP.
    deferred_tool_note: ClassVar[Optional[str]] = None
    mcp_env_names: ClassVar[Optional[Tuple[str, ...]]] = None
    write_tool_kinds: ClassVar[Mapping[str, str]]
    one_shot_takes_schema: ClassVar[bool] = False
    # Whether `read_one_shot` builds a command: a one-shot that may read one file with the CLI's
    # own Read tool (`images-and-pdfs-are-vault-sources-too` D2). Measured for Claude only.
    one_shot_reads_files: ClassVar[bool] = False
    # Whether this runner's shell may be sandboxed away from the Hub's address, so a run told
    # the call command is told it may report `unreachable` (`a-run-reaches-the-hub-without-mcp`
    # D10). True for Codex, whose `workspace-write` sandbox's network default is unverified.
    shell_may_lack_network: ClassVar[bool] = False
    # Variables a run of this runner gets unless its environment already names them (an agent's
    # `env_vars` win). Claude: background tasks off (F677).
    run_env_defaults: ClassVar[Mapping[str, str]] = {}
    # Whether the Hub's workspace judge, and so the operator's reach grants (reach-1019), decide
    # this runner's calls. Codex is decided by its own sandbox instead.
    applies_reach_grants: ClassVar[bool] = True
    # Whether this runner's CLI reads the AGENTS.md of the folder it runs in by itself. Where it
    # does, a project whose AGENTS.md is its instructions does not have them put into the turn's
    # context as well: they would arrive twice (`a-new-project-starts-as-a-git-repository-with-
    # an-agents-md`, FR-8). Stated from each CLI's documentation, not measured here.
    reads_agents_md: ClassVar[bool] = False
    # The percentage of the context window at which this runner's CLI compacts by itself
    # (`a-copilot-run-shows-its-credits` D9). No base default: an adapter that omits it fails
    # the conformance test that every `ADAPTERS` entry declares it.
    compaction_percent: ClassVar[Optional[int]]

    def run_env(self, model: Optional[str]) -> Dict[str, str]:
        """The variables a run of this runner on *model* gets unless its environment already
        names them: `run_env_defaults`, plus whatever this runner needs for that model."""
        return dict(self.run_env_defaults)

    @abstractmethod
    def launchability(self, agent: str, config: Mapping[str, Any]) -> LaunchVerdict:
        """Is the binary present, and is the harness authorised? Must not raise."""

    @abstractmethod
    def collaboration(
        self, flags: Optional[Sequence[str]], *, yolo: bool
    ) -> Tuple[bool, Optional[str]]:
        """Can a triggered run collaborate? Called only for a bound, runnable agent whose Hub
        address is known. `flags` are the runner's **raw** flags, sentinels included; `None` means
        no flags (`Runner.flags` is nullable). Must not raise."""

    @abstractmethod
    def guard_env(
        self, proc_env: Optional[Dict[str, str]], config: Mapping[str, Any]
    ) -> Optional[Dict[str, str]]:
        """Strips ambient variables that would silently redirect this harness's auth or endpoint.
        Runs last in `resolve_agent_env`, over the same `config` that function received. Must not
        raise."""

    @abstractmethod
    def transport(
        self, flags: Optional[Sequence[str]], transport: Optional[str] = None
    ) -> StreamTransport | RpcTransport:
        """The transport a run with these **raw** flags uses. `None` means no flags.

        *transport* is the runner's `Runner.transport` column (`acp`, `sdk` or NULL): only Copilot
        reads it (`copilot-runs-through-its-sdk-with-a-context-window-you-choose` D1/D5)."""

    @abstractmethod
    def stream_transport(self) -> Optional[StreamTransport]:
        """This runner's stream transport, whatever its flags select, or `None` if it has none
        (review 2). Only `build_command` reads it — a no-flags Codex call must still build `exec`
        argv, which `transport(flags)` would send to app-server. The trigger's executor choice
        stays `transport(raw_flags).kind`."""

    @abstractmethod
    def posture_at_rest(self, axes: AccessAxes, *, yolo: bool) -> str:
        """The posture a run gets when no override states one. Reads `axes.approvals`, not the
        tool surface (design D4)."""

    @abstractmethod
    def one_shot(
        self,
        purpose: Literal["worker", "title"],
        *,
        model: Optional[str],
        prompt: str,
        output_schema_path: Optional[str] = None,
        system: Optional[str] = None,
        schema: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """A no-tools, one-prompt invocation's argv. Receives `prompt` **raw** and neutralises it
        itself with `file_mentions.neutralise_file_mentions`, as today's builders do. Raises only
        `FileNotFoundError`, when the executable cannot be resolved — only Copilot's does.

        *system* is the worker's instructions, kept apart from *prompt*, its data; a CLI with no
        system-prompt channel puts them before the data (`with_system`). *schema* is the answer's
        JSON Schema, for a CLI that takes one inline; one that reads it from a file is given
        *output_schema_path* instead (`one_shot_takes_schema`)."""

    def read_one_shot(
        self,
        *,
        model: Optional[str],
        prompt: str,
        system: Optional[str] = None,
        schema: Optional[Dict[str, Any]] = None,
        files: Optional[Sequence[str]] = None,
    ) -> Optional[List[str]]:
        """A worker one-shot that may read files in its working directory and nothing else, or
        None when this CLI cannot (`one_shot_reads_files`). It must carry no flag that skips or
        widens permissions (reader-contained). *files* are the paths the call is given to read,
        for a CLI that is handed them rather than offered a Read tool (`reads_file`)."""
        return None

    def reads_file(self, model: Optional[str]) -> bool:
        """Whether a one-shot on *model* can read an image or a PDF it is given
        (`one_shot_reads_files` unless the adapter judges by the model)."""
        return self.one_shot_reads_files

    def one_shot_failure(self, stdout: str) -> Optional["OneShotFailure"]:
        """Why a one-shot that exited non-zero failed, read from what it printed on stdout, or
        None when it printed nothing this adapter understands. Claude writes the reason into its
        JSON envelope and nothing to stderr, so stderr alone said "no stderr"."""
        return None

    def one_shot_env(
        self, purpose: Literal["worker", "title"], config: Optional[Mapping[str, Any]] = None
    ) -> Optional[Dict[str, str]]:
        """The environment a one-shot spawn gets, or `None` to inherit the Hub's (Claude and
        Codex). `config` is the runner's (`a-copilot-agent-runs-over-acp` D14)."""
        return None

    @abstractmethod
    def parse_one_shot(self, stdout: str) -> Tuple[Optional[str], WorkerUsage, Optional[str]]:
        """The worker envelope: (answer text, usage, error)."""
