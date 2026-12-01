"""A Copilot runner's transport toggle and the session identity it decides
(`copilot-runs-through-its-sdk-with-a-context-window-you-choose`, task `runner-transport`).

FR-1 / transport-toggle: `Runner.transport` is `acp` or `sdk` on a Copilot runner only, read back
by every runner route, NULL reading as `acp`; any other CLI given one is refused with 422.

FR-2 / switch-starts-fresh-session (criterion switch-drops-other-transports-session): a session is
stored under the identity of the transport that made it (`copilot` over ACP, `copilot-sdk` over
the SDK), and a turn gives up a session whose identity is not its runner's. Every test enters
through `PATCH /runners/{id}` (the toggle) and `POST /agent/trigger`, never the executor. The SDK
side is a stand-in `RpcTransport` with its own session store, standing where task `sdk-transport`'s
`CopilotSdkTransport` will, since that transport does not exist yet; the ACP side is the
rebinding tests' fake ACP session. Neither stub forgives being handed the other's id by rescuing
it silently: each records every id it was asked to resume.
"""

from __future__ import annotations

from typing import Optional, Sequence
from unittest.mock import patch

import pytest
from sqlalchemy import select

from hub.conversations import (
    COPILOT_SDK_SESSION_CLI,
    foreign_session_cli,
    runner_session_cli,
    session_not_carried_sentence,
)
from hub.copilot_acp import TurnOutcome
from hub.db.engine import async_session_factory
from hub.db.models import AgentOutput, Conversation
from hub.runner_adapters import get_adapter
from hub.runner_adapters.base import RpcCallbacks, RpcTurnRequest
from hub.runner_adapters.copilot import CopilotAcpTransport, CopilotAdapter
from hub.runner_events import text_event

from .test_rebinding_an_agents_runner_starts_clean import (  # noqa: F401 -- fixture
    CROSSING,
    PROJECT,
    _conversation,
    _copilot_installed,
    _diagnostics,
    _Drive,
)

# ---------------------------------------------------------------------------
# The toggle on the runner routes (FR-1)
# ---------------------------------------------------------------------------


async def _create(app, headers, **payload):
    return await app.post(f"{PROJECT}/runners", json=payload, headers=headers)


@pytest.mark.asyncio
async def test_a_new_copilot_runner_reads_acp(app, auth_headers):
    created = await _create(app, auth_headers, name="cop", cli="copilot")
    assert created.status_code == 201, created.text
    assert created.json()["transport"] == "acp"
    read = await app.get(f"{PROJECT}/runners/{created.json()['id']}", headers=auth_headers)
    assert read.json()["transport"] == "acp"


@pytest.mark.asyncio
async def test_a_copilot_runner_created_on_the_sdk_reads_back_sdk(app, auth_headers):
    created = await _create(app, auth_headers, name="cop", cli="copilot", transport="sdk")
    assert created.status_code == 201, created.text
    assert created.json()["transport"] == "sdk"
    listed = await app.get(f"{PROJECT}/runners", headers=auth_headers)
    (row,) = [r for r in listed.json() if r["id"] == created.json()["id"]]
    assert row["transport"] == "sdk"


@pytest.mark.asyncio
async def test_saving_the_transport_persists_it_both_ways(app, auth_headers):
    runner_id = (await _create(app, auth_headers, name="cop", cli="copilot")).json()["id"]
    url = f"{PROJECT}/runners/{runner_id}"

    to_sdk = await app.patch(url, json={"transport": "sdk"}, headers=auth_headers)
    assert to_sdk.status_code == 200, to_sdk.text
    assert (await app.get(url, headers=auth_headers)).json()["transport"] == "sdk"

    # A save that does not name it (a rename) leaves it.
    renamed = await app.patch(url, json={"name": "cop two"}, headers=auth_headers)
    assert renamed.json()["transport"] == "sdk"

    to_acp = await app.patch(url, json={"transport": "acp"}, headers=auth_headers)
    assert to_acp.json()["transport"] == "acp"
    assert (await app.get(url, headers=auth_headers)).json()["transport"] == "acp"


@pytest.mark.asyncio
@pytest.mark.parametrize("cli", ["claude", "codex"])
async def test_another_cli_with_a_transport_is_refused_422(app, auth_headers, cli):
    for value in ("acp", "sdk"):
        refused = await _create(app, auth_headers, name=f"{cli}-{value}", cli=cli, transport=value)
        assert refused.status_code == 422, refused.text
    created = await _create(app, auth_headers, name=cli, cli=cli)
    assert created.status_code == 201, created.text
    assert created.json()["transport"] is None
    url = f"{PROJECT}/runners/{created.json()['id']}"
    patched = await app.patch(url, json={"transport": "sdk"}, headers=auth_headers)
    assert patched.status_code == 422, patched.text
    assert (await app.get(url, headers=auth_headers)).json()["transport"] is None


@pytest.mark.asyncio
async def test_an_unknown_transport_is_refused_422(app, auth_headers):
    refused = await _create(app, auth_headers, name="cop", cli="copilot", transport="tui")
    assert refused.status_code == 422, refused.text
    runner_id = (await _create(app, auth_headers, name="cop", cli="copilot")).json()["id"]
    patched = await app.patch(
        f"{PROJECT}/runners/{runner_id}", json={"transport": "tui"}, headers=auth_headers
    )
    assert patched.status_code == 422, patched.text


@pytest.mark.parametrize("value", [None, "acp"])
def test_the_adapter_returns_acp_for_a_runner_never_set_to_sdk(value):
    # acp-runner-unchanged: the trigger passes `runner.transport`, and a runner that was never set
    # to the SDK gets today's ACP transport back.
    transport = get_adapter("copilot").transport(None, value)
    assert isinstance(transport, CopilotAcpTransport)
    assert transport.session_cli == "copilot"


def test_the_adapter_returns_the_sdk_transport_for_an_sdk_runner():
    # Task `sdk-transport` (D5): registered for `transport == "sdk"`, storing `copilot-sdk` (D2).
    transport = get_adapter("copilot").transport(None, "sdk")
    assert type(transport).__name__ == "CopilotSdkTransport"
    assert transport.session_cli == "copilot-sdk"


# ---------------------------------------------------------------------------
# The session identity (FR-2, D2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cli, transport, identity",
    [
        ("copilot", None, "copilot"),
        ("copilot", "acp", "copilot"),
        ("copilot", "sdk", "copilot-sdk"),
        ("claude", None, "claude"),
        ("codex", None, "codex"),
    ],
)
def test_a_runners_session_identity(cli, transport, identity):
    assert runner_session_cli(cli, transport) == identity


@pytest.mark.parametrize(
    "held, identity, foreign",
    [
        ("copilot", "copilot", None),
        ("copilot", "copilot-sdk", "copilot"),
        ("copilot-sdk", "copilot", "copilot-sdk"),
        ("copilot-sdk", "copilot-sdk", None),
        # A session nobody attributed stays resumable over ACP, and is foreign to an SDK turn.
        (None, "copilot", None),
        (None, "copilot-sdk", "copilot"),
        (None, "claude", None),
    ],
)
def test_which_stored_sessions_are_foreign(held, identity, foreign):
    conversation = Conversation(provider_session_id="sess-1", provider_session_cli=held)
    assert foreign_session_cli(conversation, identity) == foreign
    assert foreign_session_cli(Conversation(), identity) is None


def test_the_crossing_between_transports_is_said_as_such():
    to_sdk = session_not_carried_sentence("a1", "copilot", COPILOT_SDK_SESSION_CLI)
    assert "over the SDK" in to_sdk and "over ACP" in to_sdk and "copilot-sdk" not in to_sdk
    to_acp = session_not_carried_sentence("a1", COPILOT_SDK_SESSION_CLI, "copilot")
    assert to_acp.index("over ACP") < to_acp.index("over the SDK")
    # Crossing CLIs is said as before.
    assert session_not_carried_sentence("a1", "claude", "copilot").startswith(
        "a1 now runs on copilot; this conversation's earlier turns ran on claude"
    )


class _Sdk:
    """The stand-in for Copilot's SDK: its own sessions, and every id it was asked to resume."""

    def __init__(self) -> None:
        self.known: set = set()
        self.count = 0
        self.resumed: list = []
        self.calls: list = []

    async def run(self, req: RpcTurnRequest, cb: RpcCallbacks) -> TurnOutcome:
        self.calls.append(req)
        resume = req.resume_session_id
        if resume is not None:
            self.resumed.append(resume)
            if resume not in self.known:
                await cb.on_session_missing(resume)
                resume = None
        if resume is None:
            self.count += 1
        session_id = resume or f"sdk-sess-{self.count}"
        self.known.add(session_id)
        await cb.on_session(session_id)
        await cb.on_event(text_event("hello from the sdk"))
        return TurnOutcome(session_id=session_id, status="completed")


def _fake_sdk_transport(sdk: _Sdk) -> CopilotAcpTransport:
    class _FakeSdkTransport(CopilotAcpTransport):
        session_cli = COPILOT_SDK_SESSION_CLI

        async def run_turn(self, req, cb):
            return await sdk.run(req, cb)

    return _FakeSdkTransport()


class _TransportDrive(_Drive):
    """The rebinding tests' operator, with `transport == "sdk"` reaching the stand-in SDK."""

    def __init__(self, app, headers) -> None:
        super().__init__(app, headers)
        self.sdk = _Sdk()
        self._sdk_transport = _fake_sdk_transport(self.sdk)

    def _stubs(self):
        stack = super()._stubs()
        real = CopilotAdapter.transport
        sdk_transport = self._sdk_transport

        def _transport(adapter, flags: Optional[Sequence[str]], transport: Optional[str] = None):
            if transport == "sdk":
                return sdk_transport
            return real(adapter, flags, transport)

        stack.enter_context(patch.object(CopilotAdapter, "transport", _transport))
        return stack

    async def set_transport(self, runner_id: str, transport: str) -> None:
        saved = await self.app.patch(
            f"{PROJECT}/runners/{runner_id}", json={"transport": transport}, headers=self.headers
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["transport"] == transport


@pytest.fixture
def tdrive(app, auth_headers):
    return _TransportDrive(app, auth_headers)


async def _timeline(conversation_id: str) -> list:
    async with async_session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(AgentOutput)
                    .where(AgentOutput.conversation_id == conversation_id)
                    .order_by(AgentOutput.timestamp, AgentOutput.sequence)
                )
            )
            .scalars()
            .all()
        )
    return [row.content for row in rows]


async def _acp_conversation(tdrive: _TransportDrive):
    await tdrive.agent("a1")
    runner_id = await tdrive.runner("a1-copilot", "copilot")
    await tdrive.bind("a1", runner_id)
    first = await tdrive.send("a1", message="first, over acp")
    conversation_id = first["conversation_id"]
    stored = await _conversation(conversation_id)
    assert (stored.provider_session_id, stored.provider_session_cli) == ("cop-sess-1", "copilot")
    return conversation_id, runner_id


@pytest.mark.asyncio
async def test_acp_to_sdk_starts_a_new_session_and_keeps_the_history(tdrive, app, auth_headers):
    conversation_id, runner_id = await _acp_conversation(tdrive)
    assert tdrive.sdk.calls == []

    await tdrive.set_transport(runner_id, "sdk")
    switched = await tdrive.send("a1", conversation_id, message="second, over the sdk")

    # The SDK made a new session and was never asked to resume ACP's id.
    assert len(tdrive.sdk.calls) == 1
    assert tdrive.sdk.calls[0].resume_session_id is None
    assert "cop-sess-1" not in tdrive.sdk.resumed
    assert len(tdrive.copilot.calls) == 1, "the switched turn still ran over ACP"
    stored = await _conversation(conversation_id)
    assert (stored.provider_session_id, stored.provider_session_cli) == (
        "sdk-sess-1",
        COPILOT_SDK_SESSION_CLI,
    )
    assert switched["provider_session_id"] is None
    # The crossing is said, once, in the transports' own words.
    (notice,) = await _diagnostics(conversation_id, CROSSING)
    assert "over the SDK" in notice.content and "over ACP" in notice.content
    # The conversation's earlier messages are still on its timeline, the route's and the rows'.
    timeline = await _timeline(conversation_id)
    assert "hello from copilot" in timeline and "hello from the sdk" in timeline
    assert timeline.index("hello from copilot") < timeline.index("hello from the sdk")
    listed = await app.get(f"{PROJECT}/agents/a1/output", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    runs = {row["run_id"] for row in listed.json() if row["content"] == "hello from copilot"}
    runs |= {row["run_id"] for row in listed.json() if row["content"] == "hello from the sdk"}
    assert len(runs) == 2, listed.json()

    # The next SDK turn resumes the SDK's own session.
    await tdrive.send("a1", conversation_id)
    assert tdrive.sdk.calls[-1].resume_session_id == "sdk-sess-1"
    assert len(await _diagnostics(conversation_id, CROSSING)) == 1


@pytest.mark.asyncio
async def test_sdk_to_acp_starts_a_new_session(tdrive):
    conversation_id, runner_id = await _acp_conversation(tdrive)
    await tdrive.set_transport(runner_id, "sdk")
    await tdrive.send("a1", conversation_id)
    assert (await _conversation(conversation_id)).provider_session_id == "sdk-sess-1"

    await tdrive.set_transport(runner_id, "acp")
    await tdrive.send("a1", conversation_id, message="back over acp")

    # ACP was never asked to load the SDK's session, and made a new one of its own.
    acp_resumes = [call["resume_session_id"] for call in tdrive.copilot.calls]
    assert acp_resumes == [None, None], acp_resumes
    assert "sdk-sess-1" not in acp_resumes
    stored = await _conversation(conversation_id)
    assert (stored.provider_session_id, stored.provider_session_cli) == ("cop-sess-2", "copilot")
    timeline = await _timeline(conversation_id)
    assert "hello from copilot" in timeline and "hello from the sdk" in timeline
    assert len(await _diagnostics(conversation_id, CROSSING)) == 2


@pytest.mark.asyncio
async def test_an_unattributed_session_is_never_handed_to_the_sdk(tdrive):
    """A session stored before D2 (NULL CLI) stays resumable over ACP (the rebinding tests'
    `test_unknown_cli_resumes`) and is foreign to an SDK turn."""
    await tdrive.agent("a1")
    runner_id = await tdrive.runner("a1-copilot", "copilot")
    await tdrive.bind("a1", runner_id)
    await tdrive.set_transport(runner_id, "sdk")
    tdrive.sdk.known.add("typed-session-1")
    async with async_session_factory() as db:
        db.add(
            Conversation(
                id="conv-unknown-cli",
                project_id="proj-test",
                agent="a1",
                lifecycle="open",
                origin="operator",
                title="unknown cli",
                lineage_id="conv-unknown-cli",
                provider_session_id="typed-session-1",
            )
        )
        await db.commit()

    await tdrive.send("a1", "conv-unknown-cli")

    assert tdrive.sdk.resumed == []
    stored = await _conversation("conv-unknown-cli")
    assert stored.provider_session_cli == COPILOT_SDK_SESSION_CLI
    assert stored.provider_session_id == "sdk-sess-1"


@pytest.mark.asyncio
async def test_a_runner_never_set_to_sdk_resumes_over_acp_as_before(tdrive):
    conversation_id, _ = await _acp_conversation(tdrive)
    await tdrive.send("a1", conversation_id)
    assert [call["resume_session_id"] for call in tdrive.copilot.calls] == [None, "cop-sess-1"]
    assert tdrive.sdk.calls == []
    assert await _diagnostics(conversation_id, CROSSING) == []
