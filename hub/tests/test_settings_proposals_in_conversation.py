"""A settings proposal sits in its conversation, among the messages, at the time it was made
(`agents-propose-settings-changes-the-operator-edits-and-applies`, D5; criterion
object-in-conversation, the Hub half). The UI half is `settingsProposalsWiring.test.tsx`, fed in
the order this route returns.
"""

from datetime import datetime, timedelta, timezone

import pytest

from hub.db.engine import async_session_factory
from hub.db.models import (
    AgentOutput,
    Conversation,
    InboundQueueEntry,
    Run,
    SettingsProposal,
)

PROJECT = "proj-test"
AGENT = "Developer"
CONVERSATION = "conv-sprop-chat"
T0 = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


async def _seed() -> None:
    async with async_session_factory() as session:
        session.add(
            Conversation(id=CONVERSATION, project_id=PROJECT, agent=AGENT, lifecycle="open")
        )
        session.add(
            Run(
                id="run-sprop-chat",
                project_id=PROJECT,
                agent=AGENT,
                status="completed",
                turn_depth=0,
                conversation_id=CONVERSATION,
            )
        )
        session.add(
            InboundQueueEntry(
                id="entry-before",
                project_id=PROJECT,
                agent=AGENT,
                origin_type="operator",
                content="Why does the lint check keep failing?",
                arrived_at=T0,
                hop_depth=0,
                state="delivered",
                delivered_in_run_id="run-sprop-chat",
                delivered_at=T0,
                conversation_id=CONVERSATION,
            )
        )
        session.add(
            AgentOutput(
                id="out-reply",
                project_id=PROJECT,
                agent=AGENT,
                content="It needs a longer timeout; I proposed one below.",
                conversation_id=CONVERSATION,
                run_id="run-sprop-chat",
                timestamp=T0 + timedelta(seconds=30),
            )
        )
        # Inserted out of order on purpose: the route places it by its time, not its row order.
        session.add(
            AgentOutput(
                id="out-after",
                project_id=PROJECT,
                agent=AGENT,
                content="Anything else?",
                conversation_id=CONVERSATION,
                run_id="run-sprop-chat",
                timestamp=T0 + timedelta(seconds=90),
            )
        )
        session.add(
            SettingsProposal(
                id="sprop-chat000001",
                project_id=PROJECT,
                source="agent",
                from_agent=AGENT,
                run_id="run-sprop-chat",
                conversation_id=CONVERSATION,
                summary="Give the lint check room",
                entries=[],
                status="open",
                created_at=T0 + timedelta(seconds=60),
            )
        )
        # Another conversation's proposal never appears here.
        session.add(
            SettingsProposal(
                id="sprop-elsewhere01",
                project_id=PROJECT,
                source="manager",
                summary="Not in this conversation",
                entries=[],
                status="open",
                created_at=T0 + timedelta(seconds=61),
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_the_chat_route_places_a_proposal_by_its_time(app, auth_headers, add_agent):
    await add_agent(AGENT)
    await _seed()

    response = await app.get(
        f"/api/v1/projects/{PROJECT}/agent/{AGENT}/chat/{CONVERSATION}", headers=auth_headers
    )
    assert response.status_code == 200, response.text
    entries = response.json()["entries"]

    assert [e["id"] for e in entries] == [
        "entry-before",
        "out-reply",
        "sprop-chat000001",
        "out-after",
    ]
    proposal = entries[2]
    assert proposal["kind"] == "settings_proposal"
    assert proposal["proposal_id"] == "sprop-chat000001"
    assert proposal["run_id"] == "run-sprop-chat"
    assert all(e.get("proposal_id") is None for e in entries if e["id"] != "sprop-chat000001")
