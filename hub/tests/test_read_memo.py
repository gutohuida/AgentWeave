"""A poll's repeated reads (`GET /tasks`, `GET /loops` and the rest of a screen's burst) share one
answer while nothing they read is written (`read_memo`, HSB-8, `history-stays-bounded` FR-11).

On a copy of the operator's database the 24-request poll burst asked each of the two three times
and paid for each, which kept the burst over its 600 ms budget. These tests pin both halves of
the bargain: a repeated read is not recomputed, and a write to anything it read always is seen.
"""

from __future__ import annotations

import asyncio

import pytest

from hub import read_memo
from hub.agent_auth import hash_run_token
from hub.api.v1 import loops as loops_api
from hub.api.v1 import tasks as tasks_api
from hub.db.engine import async_session_factory
from hub.db.models import CheckTestOutcome, Run, Task

pytestmark = pytest.mark.asyncio

BASE = "/api/v1/projects/proj-test"


def _count_computations(monkeypatch, module, name: str) -> list:
    calls: list = []
    real = getattr(module, name)

    async def counted(*args, **kwargs):
        calls.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)
    return calls


async def test_a_burst_of_the_same_task_read_computes_it_once(app, auth_headers, monkeypatch):
    calls = _count_computations(monkeypatch, tasks_api, "_list_tasks_page")
    answers = await asyncio.gather(
        *[app.get(f"{BASE}/tasks", headers=auth_headers) for _ in range(3)]
    )
    assert [a.status_code for a in answers] == [200, 200, 200]
    assert len(calls) == 1
    # Asked again with nothing written: still the one computation.
    assert (await app.get(f"{BASE}/tasks", headers=auth_headers)).status_code == 200
    assert len(calls) == 1
    # A different page is a different read.
    assert (await app.get(f"{BASE}/tasks?limit=5", headers=auth_headers)).status_code == 200
    assert len(calls) == 2


async def test_a_burst_of_the_same_loop_read_computes_it_once(app, auth_headers, monkeypatch):
    calls = _count_computations(monkeypatch, loops_api, "_list_loop_summaries")
    answers = await asyncio.gather(
        *[app.get(f"{BASE}/loops", headers=auth_headers) for _ in range(3)]
    )
    assert [a.status_code for a in answers] == [200, 200, 200]
    assert len(calls) == 1


async def test_a_task_written_after_a_read_is_in_the_next_read(app, auth_headers):
    before = await app.get(f"{BASE}/tasks", headers=auth_headers)
    assert before.json()["total"] == 0
    created = await app.post(f"{BASE}/tasks", json={"title": "Seen at once"}, headers=auth_headers)
    assert created.status_code == 201, created.text
    after = await app.get(f"{BASE}/tasks", headers=auth_headers)
    assert [t["title"] for t in after.json()["tasks"]] == ["Seen at once"]


async def test_a_write_outside_the_routes_own_session_is_seen_too(app, auth_headers):
    await app.get(f"{BASE}/tasks", headers=auth_headers)
    async with async_session_factory() as db:
        db.add(Task(id="task-memo-direct", project_id="proj-test", title="Written elsewhere"))
        await db.commit()
    after = await app.get(f"{BASE}/tasks", headers=auth_headers)
    assert [t["id"] for t in after.json()["tasks"]] == ["task-memo-direct"]


async def test_a_write_to_a_table_the_read_never_read_keeps_its_answer(
    app, auth_headers, monkeypatch
):
    """A retention pass deleting old test results, or a check run recording them, is not a
    change to the task list: the burst it runs beside keeps sharing."""
    calls = _count_computations(monkeypatch, tasks_api, "_list_tasks_page")
    await app.get(f"{BASE}/tasks", headers=auth_headers)
    async with async_session_factory() as db:
        db.add(
            CheckTestOutcome(
                project_id="proj-test",
                check_run_id="memo-run",
                phase="task",
                check_name="tests",
                test_id="tests/test_x.py::test_y",
                outcome="passed",
            )
        )
        await db.commit()
    await app.get(f"{BASE}/tasks", headers=auth_headers)
    assert len(calls) == 1


async def test_state_announced_but_never_written_is_in_the_next_read(app, auth_headers):
    """A checkout being prepared lives only in the Hub's memory; its announcement is what tells
    the screens to refetch, so the refetch must not be handed the answer from before it."""
    from hub import workspace_preparation

    created = await app.post(f"{BASE}/tasks", json={"title": "Prepared"}, headers=auth_headers)
    task_id = created.json()["id"]

    async def stage() -> str:
        page = (await app.get(f"{BASE}/tasks", headers=auth_headers)).json()
        return next(t["stage"] for t in page["tasks"] if t["id"] == task_id)

    before = await stage()
    async with workspace_preparation.preparing(
        "proj-test", agent="kimi", task_id=task_id, conversation_id=None
    ):
        assert await stage() == "preparing_checkout"
    assert await stage() == before


async def test_an_agents_output_line_announced_leaves_the_loops_answer(
    app, auth_headers, monkeypatch
):
    calls = _count_computations(monkeypatch, loops_api, "_list_loop_summaries")
    await app.get(f"{BASE}/loops", headers=auth_headers)
    read_memo.note_announcement("agent_output")
    await app.get(f"{BASE}/loops", headers=auth_headers)
    assert len(calls) == 1
    read_memo.note_announcement("task_updated")
    await app.get(f"{BASE}/loops", headers=auth_headers)
    assert len(calls) == 2


async def test_an_answer_is_not_reused_past_its_lifetime(app, auth_headers, monkeypatch):
    calls = _count_computations(monkeypatch, tasks_api, "_list_tasks_page")
    await app.get(f"{BASE}/tasks", headers=auth_headers)
    monkeypatch.setattr(read_memo, "MEMO_TTL_SECONDS", 0.0)
    read_memo.clear()
    await app.get(f"{BASE}/tasks", headers=auth_headers)
    await app.get(f"{BASE}/tasks", headers=auth_headers)
    assert len(calls) == 3


def _kept_paths() -> list:
    return [key[1] for key in read_memo._entries if key[0] == "poll"]


async def test_an_answer_is_never_given_to_another_credential(app, auth_headers):
    """The credential is part of the key: a request carrying a different one, or none, is
    authenticated afresh and refused, never handed the operator's kept answer."""
    assert (await app.get(f"{BASE}/tasks", headers=auth_headers)).status_code == 200
    stranger = await app.get(
        f"{BASE}/tasks", headers={"Authorization": "Bearer aw_live_" + "x" * 32}
    )
    assert stranger.status_code == 401
    assert (await app.get(f"{BASE}/tasks")).status_code == 401
    assert _kept_paths() == [f"{BASE}/tasks"]


async def test_a_refusal_is_not_kept(app, auth_headers):
    first = await app.get(f"{BASE}/agents/nobody/output", headers=auth_headers)
    assert first.status_code == 404
    assert _kept_paths() == []


async def test_a_runs_request_is_not_kept(app, auth_headers):
    token = "aw_run_run-memo-secret"
    async with async_session_factory() as db:
        db.add(
            Run(
                id="run-memo",
                project_id="proj-test",
                agent="lead",
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token(token),
            )
        )
        await db.commit()
    await app.get(f"{BASE}/tasks", headers={"Authorization": f"Bearer {token}"})
    assert _kept_paths() == []


async def test_only_the_poll_reads_are_kept(app, auth_headers):
    created = await app.post(f"{BASE}/tasks", json={"title": "One"}, headers=auth_headers)
    assert created.status_code == 201
    await app.get(f"{BASE}/tasks/{created.json()['id']}", headers=auth_headers)
    await app.get(f"{BASE}/loops", headers=auth_headers)
    assert _kept_paths() == [f"{BASE}/loops"]


async def test_a_failed_computation_is_not_handed_to_its_waiters() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def failing():
        started.set()
        await release.wait()
        raise RuntimeError("the owner's read failed")

    async def succeeding():
        return "the waiter's own answer"

    owner = asyncio.create_task(read_memo.memoized(("memo-test", "fail"), failing))
    await started.wait()
    waiter = asyncio.create_task(read_memo.memoized(("memo-test", "fail"), succeeding))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(RuntimeError):
        await owner
    assert await waiter == "the waiter's own answer"


@pytest.mark.parametrize(
    "statement, table",
    [
        ("INSERT INTO agent_outputs (id) VALUES (?)", "agent_outputs"),
        ('INSERT OR REPLACE INTO "test_history" VALUES (?)', "test_history"),
        ("DELETE FROM test_history WHERE id IN (?, ?)", "test_history"),
        ("UPDATE trace_spans SET name = ?", "trace_spans"),
        # Rows a foreign key references can cascade, so they are every table's change.
        ("DELETE FROM tasks WHERE id = ?", "*"),
        ("UPDATE tasks SET status = ?", "*"),
        ("INSERT INTO tasks (id) VALUES (?)", "tasks"),
        ("CREATE INDEX ix_x ON tasks (id)", "*"),
        ("WITH old AS (SELECT 1) DELETE FROM test_history", "*"),
        ("SELECT * FROM tasks", None),
        ("WITH a AS (SELECT 1) SELECT * FROM tasks", None),
    ],
)
async def test_each_write_is_attributed_to_the_table_it_can_change(statement, table) -> None:
    assert read_memo.written_table(statement) == table


async def test_every_table_a_statement_names_is_read() -> None:
    assert read_memo.read_tables(
        'SELECT tasks.id FROM tasks, task_dependencies JOIN "task_landings" ON 1'
    ) == {"tasks", "task_dependencies", "task_landings"}


@pytest.fixture
def two_origins(monkeypatch):
    """Two allowed origins; requested ahead of `app`, which reads them when it is built."""
    monkeypatch.setenv("AW_CORS_ORIGINS", "http://a.test,http://b.test")


@pytest.mark.parametrize("path", ["/tasks", "/loops"])
async def test_each_origin_is_answered_its_own_origin(two_origins, app, auth_headers, path):
    """A kept answer is the body, not the headers a layer writes per request: CORS runs outside
    the memo, so a second origin is told its own origin, and a request with none is told none,
    even when the body is the first caller's."""

    def allowed(origin):
        headers = dict(auth_headers, **({"Origin": origin} if origin else {}))
        return app.get(f"{BASE}{path}", headers=headers)

    first = await allowed("http://a.test")
    second = await allowed("http://b.test")
    third = await allowed(None)
    assert [r.status_code for r in (first, second, third)] == [200, 200, 200]
    assert _kept_paths() == [f"{BASE}{path}"]
    assert first.headers.get("access-control-allow-origin") == "http://a.test"
    assert second.headers.get("access-control-allow-origin") == "http://b.test"
    assert "access-control-allow-origin" not in third.headers
