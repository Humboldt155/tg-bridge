import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tg_bridge.dispatcher import QueueDispatcher, project_key
from tg_bridge.state import BridgeState, ExtraTopic, Project, Session


async def test_same_key_jobs_run_in_submit_order(queue_dispatcher: QueueDispatcher) -> None:
    done: list[int] = []

    def make_job(number: int, *, pause: float) -> Callable[[], Awaitable[None]]:
        async def job() -> None:
            await asyncio.sleep(pause)
            done.append(number)

        return job

    # Первое задание самое долгое: порядок держит очередь, а не длительность.
    for number, pause in [(1, 0.03), (2, 0.0), (3, 0.01)]:
        await queue_dispatcher.submit(key="a", job=make_job(number, pause=pause))
    await queue_dispatcher.drain()
    assert done == [1, 2, 3]


async def test_slow_job_does_not_block_other_key(queue_dispatcher: QueueDispatcher) -> None:
    release = asyncio.Event()
    done: list[str] = []

    async def slow() -> None:
        await release.wait()
        done.append("a")

    async def fast() -> None:
        done.append("b")

    await queue_dispatcher.submit(key="a", job=slow)
    await queue_dispatcher.submit(key="b", job=fast)
    for _ in range(5):
        await asyncio.sleep(0)
    assert done == ["b"]
    release.set()
    await queue_dispatcher.drain()
    assert done == ["b", "a"]


async def test_failed_job_does_not_stop_queue(
    queue_dispatcher: QueueDispatcher, caplog: pytest.LogCaptureFixture
) -> None:
    done: list[str] = []

    async def broken() -> None:
        raise RuntimeError("сбой задания")

    async def next_job() -> None:
        done.append("next")

    await queue_dispatcher.submit(key="a", job=broken)
    await queue_dispatcher.submit(key="a", job=next_job)
    await queue_dispatcher.drain()
    assert done == ["next"]
    assert any(record.exc_info for record in caplog.records)


async def test_submit_does_not_yield_before_job_is_queued(
    queue_dispatcher: QueueDispatcher,
) -> None:
    done: list[str] = []

    async def job() -> None:
        done.append("job")

    # Корутина, которая ни разу не уступила управление, завершается на первом send.
    with pytest.raises(StopIteration):
        queue_dispatcher.submit(key="a", job=job).send(None)
    await queue_dispatcher.drain()
    assert done == ["job"]


async def test_drain_waits_for_jobs_queued_by_jobs(queue_dispatcher: QueueDispatcher) -> None:
    done: list[str] = []

    async def inner() -> None:
        done.append("inner")

    async def outer() -> None:
        await queue_dispatcher.submit(key="b", job=inner)

    await queue_dispatcher.submit(key="a", job=outer)
    await queue_dispatcher.drain()
    assert done == ["inner"]


APP = Path("/w/app")


def make_state() -> BridgeState:
    state = BridgeState()
    state.projects[str(APP)] = Project(
        cwd=APP, name="app", thread_id=11, extra_topics={2: ExtraTopic(thread_id=12, name="app #2")}
    )
    state.sessions["p1"] = Session(
        pane_id="p1", session_id="s1", cwd=APP, started_at=datetime(2026, 11, 26, tzinfo=UTC)
    )
    return state


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        pytest.param({"pane_id": "p1", "cwd": Path("/other")}, str(APP), id="known_pane"),
        pytest.param({"pane_id": "p9", "cwd": APP / "src"}, str(APP), id="subfolder_of_project"),
        pytest.param({"pane_id": "p9", "cwd": Path("/w/new")}, "/w/new", id="new_project_cwd"),
        pytest.param({"pane_id": "p9"}, "general", id="unknown_pane_without_cwd"),
        pytest.param({"thread_id": 11}, str(APP), id="project_thread"),
        pytest.param({"thread_id": 12}, str(APP), id="extra_topic_thread"),
        pytest.param({"thread_id": 99}, "general", id="unknown_thread"),
        pytest.param({"thread_id": None}, "general", id="main_topic"),
        pytest.param(
            {"pane_id": "p9", "cwd": APP / "sub", "hook_event": "SessionStart"},
            str(APP / "sub"),
            id="session_start_unknown_pane_in_subfolder",
        ),
        pytest.param(
            {"pane_id": "p1", "cwd": Path("/w/other"), "hook_event": "SessionStart"},
            "/w/other",
            id="session_start_known_pane_new_cwd",
        ),
        pytest.param(
            {"pane_id": "p1", "cwd": APP / "worklog", "hook_event": "SessionStart"},
            str(APP),
            id="session_start_known_pane_in_subfolder",
        ),
        pytest.param(
            {"pane_id": "p1", "cwd": APP, "hook_event": "SessionStart"},
            str(APP),
            id="session_start_known_pane_same_cwd",
        ),
        pytest.param(
            {"pane_id": "p1", "cwd": Path("/w/other"), "hook_event": "Stop"},
            str(APP),
            id="other_event_keeps_session_cwd",
        ),
    ],
)
def test_project_key(fields: dict[str, object], expected: str) -> None:
    assert project_key(make_state(), **fields) == expected
