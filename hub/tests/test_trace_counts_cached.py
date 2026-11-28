"""Trace counts counted in the background (`screens-stop-repeating-work-on-every-read`, FR-6).

GET traces/settings answers from the latest background count: null before the first, `counts_at`
alongside once there is one, and a read never counts spans itself.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from hub import traces
from hub.db.engine import async_session_factory
from hub.db.models import TraceSpan
from hub.utils import short_id

PROJECT = "proj-test"
SETTINGS = f"/api/v1/projects/{PROJECT}/traces/settings"


@pytest.fixture(autouse=True)
def _no_counts():
    traces._COUNTS.clear()
    yield
    traces._COUNTS.clear()


def _span() -> TraceSpan:
    now = datetime.now(timezone.utc)
    return TraceSpan(
        span_id=short_id(),
        trace_id="trace-counts",
        project_id=PROJECT,
        name="probe",
        operation="aw.probe",
        status="ok",
        start_time=now,
        end_time=now,
        trace_started_at=now,
    )


@pytest.mark.asyncio
async def test_before_the_first_count_the_counts_are_null(app, auth_headers):
    body = (await app.get(SETTINGS, headers=auth_headers)).json()
    assert body["span_count"] is None
    assert body["trace_count"] is None
    assert body["spans_by_operation"] is None
    assert body["counts_at"] is None
    assert body["dropped_spans"] == 0


@pytest.mark.asyncio
async def test_a_read_never_counts_spans(app, auth_headers):
    with patch.object(traces, "trace_counts", side_effect=AssertionError("counted on a read")):
        response = await app.get(SETTINGS, headers=auth_headers)
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_after_a_count_the_read_carries_it_with_its_time(app, auth_headers):
    async with async_session_factory() as db:
        db.add(_span())
        await db.commit()
    await traces.refresh_trace_counts()
    body = (await app.get(SETTINGS, headers=auth_headers)).json()
    assert body["span_count"] == 1
    assert body["trace_count"] == 1
    assert body["spans_by_operation"] == {"aw.probe": 1}
    assert datetime.fromisoformat(body["counts_at"]) <= datetime.now(timezone.utc)

    async with async_session_factory() as db:
        db.add(_span())
        await db.commit()
    stale = (await app.get(SETTINGS, headers=auth_headers)).json()
    assert stale["span_count"] == 1, "the read answers from the last count, not the table"
    await traces.refresh_trace_counts()
    fresh = (await app.get(SETTINGS, headers=auth_headers)).json()
    assert fresh["span_count"] == 2
    assert fresh["counts_at"] >= body["counts_at"]
