import asyncio
import json
import logging
import os
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from tg_bridge import __main__ as bridge_main
from tg_bridge.__main__ import (
    STOPPING,
    BridgeHandlers,
    build_http_client,
    clean_inbox,
    configure_logging,
    main,
    poll_updates,
    run,
    shutdown,
    watch_once,
    watch_panes,
)
from tg_bridge.config import Settings
from tg_bridge.context import BridgeContext
from tg_bridge.dispatcher import QueueDispatcher
from tg_bridge.events import HookRequest, SendFileRequest
from tg_bridge.socket_server import serve
from tg_bridge.ports import AgentInfo, TerminalError
from tg_bridge.state import Project, Session
from tg_bridge.richtext import plain
from tg_bridge.telegram_api import TelegramClient, TelegramError
from tests.conftest import (
    FakeBotApi,
    FakeMessenger,
    FakeTerminal,
    FakeUpdatesClient,
    WallClock,
    pending,
)

THREAD_A = 11
THREAD_B = 12
UNKNOWN_THREAD = 99


async def wait_until(condition: Callable[[], bool], *, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


async def stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def add_project(ctx: BridgeContext, workspace: Path, *, name: str, thread_id: int) -> Path:
    cwd = workspace / name
    ctx.state.projects[str(cwd)] = Project(cwd=cwd, name=name, thread_id=thread_id)
    return cwd


def add_session(ctx: BridgeContext, *, pane_id: str, cwd: Path) -> Session:
    session = Session(pane_id=pane_id, session_id="s-" + pane_id, cwd=cwd, started_at=ctx.now())
    ctx.state.sessions[pane_id] = session
    return session


def agent(*, pane_id: str, cwd: Path, status: str = "idle") -> AgentInfo:
    return AgentInfo(pane_id=pane_id, status=status, cwd=cwd, title="claude", workspace_id="w1")


def text_update(
    settings: Settings,
    *,
    update_id: int,
    thread_id: int | None,
    text: str = "привет",
    chat_id: int | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_id": 1000 + update_id,
        "chat": {"id": settings.group_chat_id if chat_id is None else chat_id},
        "from": {"id": settings.user_id if user_id is None else user_id},
        "text": text,
    }
    if thread_id is not None:
        message |= {"message_thread_id": thread_id, "is_topic_message": True}
    return {"update_id": update_id, "message": message}


async def test_slow_topic_does_not_delay_another_project(
    queued_ctx: BridgeContext,
    settings: Settings,
    workspace: Path,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    updates_client: FakeUpdatesClient,
    queue_dispatcher: QueueDispatcher,
) -> None:
    add_project(queued_ctx, workspace, name="a", thread_id=THREAD_A)
    cwd_b = add_project(queued_ctx, workspace, name="b", thread_id=THREAD_B)
    add_session(queued_ctx, pane_id="pb", cwd=cwd_b)
    terminal.agents = [agent(pane_id="pb", cwd=cwd_b)]
    # В проекте A сессии нет: ответ «Сессии нет» в тему A повиснет на отправке.
    release_a = messenger.hold_thread(THREAD_A)
    updates_client.batches = [
        [
            text_update(settings, update_id=1, thread_id=THREAD_A),
            text_update(settings, update_id=2, thread_id=THREAD_B, text="вопрос в B"),
        ]
    ]
    task = asyncio.create_task(poll_updates(queued_ctx, updates_client))
    await wait_until(lambda: bool(terminal.prompts))
    assert terminal.prompts[0][0] == "pb"
    assert terminal.prompts[0][1].startswith("вопрос в B")
    assert all(sent.thread_id != THREAD_A for sent in messenger.texts)
    release_a.set()
    await stop(task)
    await queue_dispatcher.drain()
    assert any(sent.thread_id == THREAD_A for sent in messenger.texts)


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("/away", id="away"),
        pytest.param("/back", id="back"),
        pytest.param("/AWAY@my_bot", id="away_uppercase_with_bot_suffix"),
    ],
)
async def test_mode_command_in_busy_project_topic_runs_in_general_queue(
    queued_ctx: BridgeContext,
    settings: Settings,
    workspace: Path,
    messenger: FakeMessenger,
    updates_client: FakeUpdatesClient,
    queue_dispatcher: QueueDispatcher,
    command: str,
) -> None:
    add_project(queued_ctx, workspace, name="a", thread_id=THREAD_A)
    queued_ctx.state.away = command.lower().startswith("/back")
    # Ответ «Сессии нет» в тему A повиснет на отправке и займёт очередь проекта A.
    release_a = messenger.hold_thread(THREAD_A)
    updates_client.batches = [
        [
            text_update(settings, update_id=1, thread_id=THREAD_A),
            text_update(settings, update_id=2, thread_id=THREAD_A, text=command),
        ]
    ]
    task = asyncio.create_task(poll_updates(queued_ctx, updates_client))

    await wait_until(lambda: queued_ctx.state.away is command.lower().startswith("/away"))

    release_a.set()
    await stop(task)
    await queue_dispatcher.drain()


@pytest.mark.parametrize(
    "attachment",
    [
        pytest.param({"photo": [{"file_id": "f1", "width": 10, "height": 10}]}, id="photo"),
        pytest.param({"document": {"file_id": "f2", "file_name": "a.txt"}}, id="document"),
    ],
)
async def test_attachment_with_mode_command_caption_stays_in_project_queue(
    queued_ctx: BridgeContext,
    settings: Settings,
    workspace: Path,
    updates_client: FakeUpdatesClient,
    queue_dispatcher: QueueDispatcher,
    monkeypatch: pytest.MonkeyPatch,
    attachment: dict[str, Any],
) -> None:
    cwd_a = add_project(queued_ctx, workspace, name="a", thread_id=THREAD_A)
    keys: list[str] = []
    original_submit = queue_dispatcher.submit

    async def recording_submit(*, key: str, job: Callable[[], Any]) -> None:
        keys.append(key)
        await original_submit(key=key, job=job)

    monkeypatch.setattr(queue_dispatcher, "submit", recording_submit)
    captioned = text_update(settings, update_id=1, thread_id=THREAD_A)
    captioned["message"].pop("text")
    captioned["message"] |= {"caption": "/away", **attachment}
    updates_client.batches = [[captioned]]
    task = asyncio.create_task(poll_updates(queued_ctx, updates_client))

    await wait_until(lambda: bool(keys))

    await stop(task)
    await queue_dispatcher.drain()
    assert keys == [str(cwd_a)]


async def test_poll_loop_survives_handler_error(
    queued_ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    updates_client: FakeUpdatesClient,
    queue_dispatcher: QueueDispatcher,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Ответ «Тема не привязана» в первое обновление бросит TopicMissing из обработчика.
    messenger.fail_once_in(UNKNOWN_THREAD)
    updates_client.batches = [
        [text_update(settings, update_id=1, thread_id=UNKNOWN_THREAD)],
        [text_update(settings, update_id=2, thread_id=UNKNOWN_THREAD)],
    ]
    task = asyncio.create_task(poll_updates(queued_ctx, updates_client))
    await updates_client.exhausted.wait()
    await queue_dispatcher.drain()
    await stop(task)
    assert [sent.reply_to for sent in messenger.texts] == [1002]
    assert any(record.exc_info for record in caplog.records)


async def test_poll_loop_advances_offset(
    queued_ctx: BridgeContext,
    settings: Settings,
    updates_client: FakeUpdatesClient,
    queue_dispatcher: QueueDispatcher,
) -> None:
    updates_client.batches = [
        [
            {"update_id": 5, "edited_message": {"message_id": 1}},
            text_update(settings, update_id=6, thread_id=None, chat_id=-1),
            text_update(settings, update_id=7, thread_id=None, text="/status"),
        ],
        [text_update(settings, update_id=8, thread_id=None, text="/status")],
    ]
    task = asyncio.create_task(poll_updates(queued_ctx, updates_client))
    await updates_client.exhausted.wait()
    await stop(task)
    await queue_dispatcher.drain()
    assert updates_client.offsets == [None, 8, 9]


@pytest.mark.parametrize(
    ("chat_shift", "user_shift", "as_callback"),
    [
        pytest.param(1, 0, False, id="other_chat"),
        pytest.param(0, 1, False, id="other_user"),
        pytest.param(0, 1, True, id="callback_from_other_user"),
    ],
)
async def test_foreign_chat_update_never_reaches_terminal(
    queued_ctx: BridgeContext,
    settings: Settings,
    workspace: Path,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    updates_client: FakeUpdatesClient,
    queue_dispatcher: QueueDispatcher,
    chat_shift: int,
    user_shift: int,
    as_callback: bool,
) -> None:
    cwd = add_project(queued_ctx, workspace, name="b", thread_id=THREAD_B)
    add_session(queued_ctx, pane_id="pb", cwd=cwd)
    chat_id = settings.group_chat_id + chat_shift
    user_id = settings.user_id + user_shift
    if as_callback:
        update: dict[str, Any] = {
            "update_id": 1,
            "callback_query": {
                "id": "cb1",
                "from": {"id": user_id},
                "data": "k|pb|1",
                "message": {
                    "message_id": 500,
                    "chat": {"id": chat_id},
                    "message_thread_id": THREAD_B,
                    "is_topic_message": True,
                },
            },
        }
    else:
        update = text_update(
            settings, update_id=1, thread_id=THREAD_B, chat_id=chat_id, user_id=user_id
        )
    updates_client.batches = [[update]]
    task = asyncio.create_task(poll_updates(queued_ctx, updates_client))
    await updates_client.exhausted.wait()
    await stop(task)
    await queue_dispatcher.drain()
    assert terminal.calls == []
    assert messenger.calls == []


async def test_get_updates_error_pauses_and_loop_continues(
    queued_ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    updates_client: FakeUpdatesClient,
    queue_dispatcher: QueueDispatcher,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(bridge_main, "POLL_ERROR_PAUSE", 0.01)
    updates_client.batches = [
        TelegramError("getUpdates: 502 Bad Gateway"),
        [text_update(settings, update_id=1, thread_id=None, text="/back")],
    ]
    task = asyncio.create_task(poll_updates(queued_ctx, updates_client))
    await updates_client.exhausted.wait()
    await stop(task)
    await queue_dispatcher.drain()
    assert queued_ctx.state.away is False
    assert [sent.rich.text for sent in messenger.texts] == ["Режим «за Mac»: темы молчат"]
    assert any("502" in record.getMessage() for record in caplog.records)


async def test_watcher_first_pass_runs_at_start_and_forgets_closed_pane(
    queued_ctx: BridgeContext,
    workspace: Path,
    terminal: FakeTerminal,
    queue_dispatcher: QueueDispatcher,
) -> None:
    cwd = add_project(queued_ctx, workspace, name="b", thread_id=THREAD_B)
    gone = add_session(queued_ctx, pane_id="gone", cwd=cwd)
    # Панель пропала ещё до перезапуска моста: первому проходу остаётся последний тик.
    gone.quiet_reason, gone.quiet_ticks = "pane_missing", 1
    add_session(queued_ctx, pane_id="alive", cwd=cwd)
    terminal.agents = [agent(pane_id="alive", cwd=cwd)]
    task = asyncio.create_task(watch_panes(queued_ctx))
    await wait_until(lambda: "gone" not in queued_ctx.state.sessions)
    await stop(task)
    await queue_dispatcher.drain()
    assert list(queued_ctx.state.sessions) == ["alive"]


async def test_watcher_loop_purges_expired_pending_and_saves(
    queued_ctx: BridgeContext,
    workspace: Path,
    wall_clock: WallClock,
    queue_dispatcher: QueueDispatcher,
) -> None:
    cwd = add_project(queued_ctx, workspace, name="b", thread_id=THREAD_B)
    queued_ctx.state.pending_launch[str(cwd)] = pending("старый", created_at=queued_ctx.now())
    wall_clock.advance(seconds=31 * 60)
    task = asyncio.create_task(watch_panes(queued_ctx))
    await wait_until(lambda: queued_ctx.state.pending_launch == {})
    await stop(task)
    await queue_dispatcher.drain()
    assert queued_ctx.store.load().pending_launch == {}


async def test_watcher_keeps_sessions_when_rex_fails(
    queued_ctx: BridgeContext,
    workspace: Path,
    terminal: FakeTerminal,
    queue_dispatcher: QueueDispatcher,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cwd = add_project(queued_ctx, workspace, name="b", thread_id=THREAD_B)
    add_session(queued_ctx, pane_id="pb", cwd=cwd)
    terminal.list_agents_error = TerminalError("rex: таймаут 30 с")
    task = asyncio.create_task(watch_panes(queued_ctx))
    await wait_until(lambda: "list_agents" in terminal.calls)
    await queue_dispatcher.drain()
    await stop(task)
    assert list(queued_ctx.state.sessions) == ["pb"]
    assert any("таймаут" in record.getMessage() for record in caplog.records)


async def test_clean_inbox_removes_only_old_files(
    ctx: BridgeContext, settings: Settings, wall_clock: WallClock
) -> None:
    settings.inbox_dir.mkdir()
    old = settings.inbox_dir / "old.jpg"
    fresh = settings.inbox_dir / "fresh.jpg"
    for path, age in [(old, timedelta(days=8)), (fresh, timedelta(days=1))]:
        path.write_bytes(b"x")
        stamp = (wall_clock.now() - age).timestamp()
        os.utime(path, (stamp, stamp))
    task = asyncio.create_task(clean_inbox(ctx))
    await wait_until(lambda: not old.exists())
    await stop(task)
    assert fresh.exists()


async def test_clean_inbox_without_folder_does_nothing(
    ctx: BridgeContext, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    task = asyncio.create_task(clean_inbox(ctx))
    await wait_until(lambda: bool(caplog.records))
    await stop(task)
    assert not settings.inbox_dir.exists()
    assert not any(record.exc_info for record in caplog.records)


async def test_hook_event_waits_for_previous_event_of_same_project(
    queued_ctx: BridgeContext,
    workspace: Path,
    messenger: FakeMessenger,
    queue_dispatcher: QueueDispatcher,
) -> None:
    cwd = add_project(queued_ctx, workspace, name="b", thread_id=THREAD_B)
    session = add_session(queued_ctx, pane_id="pb", cwd=cwd)
    session.led_by_telegram = True
    session.open_turns = 1
    release = messenger.hold_thread(THREAD_B)
    handlers = BridgeHandlers(queued_ctx)
    stop_event = {
        "hook_event_name": "Stop",
        "session_id": "s",
        "cwd": str(cwd),
        "last_assistant_message": "ответ",
    }
    prompt_event = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s",
        "cwd": str(cwd),
        "prompt": "с клавиатуры",
    }
    await handlers.on_hook(HookRequest(type="hook", pane_id="pb", event=stop_event))
    await handlers.on_hook(HookRequest(type="hook", pane_id="pb", event=prompt_event))
    await wait_until(lambda: session.open_turns == 0)
    for _ in range(5):
        await asyncio.sleep(0)
    # Ответ ещё отправляется: следующий ход того же проекта ждёт своей очереди.
    assert session.led_by_telegram is True
    release.set()
    await queue_dispatcher.drain()
    assert session.led_by_telegram is False
    assert session.open_turns == 1
    assert [sent.rich.text for sent in messenger.texts] == ["ответ"]


async def test_broken_hook_event_is_logged_without_its_text(
    queued_ctx: BridgeContext,
    terminal: FakeTerminal,
    messenger: FakeMessenger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    handlers = BridgeHandlers(queued_ctx)
    secret = "секретный текст пользователя"
    await handlers.on_hook(
        HookRequest(
            type="hook",
            pane_id="pb",
            event={"hook_event_name": "UserPromptSubmit", "prompt": secret},
        )
    )
    assert queued_ctx.state.sessions == {}
    assert caplog.records
    assert all(secret not in record.getMessage() for record in caplog.records)
    assert terminal.calls == [] and messenger.calls == []


async def test_send_file_returns_handler_result(
    queued_ctx: BridgeContext,
    workspace: Path,
    tmp_path: Path,
    messenger: FakeMessenger,
) -> None:
    cwd = add_project(queued_ctx, workspace, name="b", thread_id=THREAD_B)
    add_session(queued_ctx, pane_id="pb", cwd=cwd)
    report = tmp_path / "report.txt"
    report.write_text("готово", encoding="utf-8")
    handlers = BridgeHandlers(queued_ctx)
    sent = await handlers.on_send_file(
        SendFileRequest(type="send_file", pane_id="pb", path=str(report))
    )
    missing = await handlers.on_send_file(
        SendFileRequest(type="send_file", pane_id="nobody", path=str(report))
    )
    assert sent is None
    assert missing == "сессия не зарегистрирована в мосте"
    assert [(doc.thread_id, doc.filename) for doc in messenger.documents] == [
        (THREAD_B, "report.txt")
    ]


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="no_env_file"),
        pytest.param("TG_BRIDGE_BOT_TOKEN=1:x\nTG_BRIDGE_GROUP_ID=-1\n", id="missing_key"),
    ],
)
def test_main_without_settings_exits_with_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str | None
) -> None:
    env_file = tmp_path / "env"
    if content is not None:
        env_file.write_text(content, encoding="utf-8")
    with pytest.raises(SystemExit) as exit_info:
        main(env_file=env_file)
    assert exit_info.value.code == 1
    error = capsys.readouterr().err
    assert str(env_file) in error
    assert "Traceback" not in error


async def test_tick_of_pane_is_not_queued_twice(
    queued_ctx: BridgeContext,
    workspace: Path,
    terminal: FakeTerminal,
    queue_dispatcher: QueueDispatcher,
) -> None:
    cwd = add_project(queued_ctx, workspace, name="b", thread_id=THREAD_B)
    session = add_session(queued_ctx, pane_id="pb", cwd=cwd)
    # Ход открыт, панель простаивает: каждый тик прибавляет счётчик тишины,
    # второй подряд закрывает ход. Так по итогу видно, сколько тиков выполнилось.
    session.open_turns = 1
    terminal.agents = [agent(pane_id="pb", cwd=cwd, status="idle")]
    release = asyncio.Event()

    async def busy() -> None:
        await release.wait()

    await queue_dispatcher.submit(key=str(cwd), job=busy)
    queued: set[str] = set()
    for _ in range(3):
        await watch_once(queued_ctx, queued=queued)
    release.set()
    await queue_dispatcher.drain()
    assert (session.quiet_ticks, session.open_turns) == (1, 1)
    assert queued == set()

    await watch_once(queued_ctx, queued=queued)
    await queue_dispatcher.drain()
    assert session.open_turns == 0


async def test_shutdown_answers_waiting_send_file_clients(
    queued_ctx: BridgeContext,
    workspace: Path,
    tmp_path: Path,
    messenger: FakeMessenger,
    queue_dispatcher: QueueDispatcher,
    bridge_socket_path: Path,
) -> None:
    cwd = add_project(queued_ctx, workspace, name="b", thread_id=THREAD_B)
    add_session(queued_ctx, pane_id="pb", cwd=cwd)
    report = tmp_path / "report.txt"
    report.write_text("готово", encoding="utf-8")
    messenger.hold_thread(THREAD_B)
    handlers = BridgeHandlers(queued_ctx)
    server = await serve(path=bridge_socket_path, handlers=handlers)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    request = json.dumps({"type": "send_file", "pane_id": "pb", "path": str(report)}).encode()
    clients = []
    for _ in range(2):
        reader, writer = await asyncio.open_unix_connection(path=str(bridge_socket_path))
        writer.write(request + b"\n")
        await writer.drain()
        clients.append((reader, writer))
    # Первое задание уже отправляет файл и висит, второе ждёт за ним в очереди.
    await wait_until(lambda: "send_document" in messenger.calls and len(handlers._waiting) == 2)

    async with asyncio.timeout(3):
        await shutdown(
            loops=[],
            server=server,
            dispatcher=queue_dispatcher,
            handlers=handlers,
            http=http,
            drain_timeout=0.05,
            close_timeout=1.0,
        )
        replies = [json.loads(await reader.readline()) for reader, _ in clients]
    for _, writer in clients:
        writer.close()
    assert replies == [{"ok": False, "error": STOPPING}] * 2
    assert http.is_closed
    assert messenger.documents == []


def test_configure_logging_hides_token_of_http_requests(
    caplog: pytest.LogCaptureFixture, unset_httpx_log_levels: None
) -> None:
    configure_logging()
    caplog.set_level(logging.DEBUG)

    async def request() -> None:
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
        async with httpx.AsyncClient(transport=transport) as client:
            await client.post(f"https://api.telegram.org/bot{FakeBotApi.TOKEN}/getMe")

    asyncio.run(request())
    assert FakeBotApi.TOKEN not in caplog.text


async def test_http_client_timeouts_keep_long_poll_read_timeout(bot_api: FakeBotApi) -> None:
    http = build_http_client(transport=httpx.MockTransport(bot_api.handler))
    bot_api.respond("getUpdates", (200, {"ok": True, "result": []}))
    async with http:
        client = TelegramClient(token=FakeBotApi.TOKEN, chat_id=-1, http=http)
        await client.get_updates(offset=None, timeout=50)
        await client.send_text(thread_id=None, rich=plain("x"))
    poll, send = bot_api.requests
    assert poll.extensions["timeout"]["read"] == 60
    assert send.extensions["timeout"] == {"connect": 10.0, "read": 60.0, "write": 120.0, "pool": 10.0}


class SocketDirChecked(Exception):
    """serve подменён: run дошёл до него, дальше запускать мост в тесте нельзя."""


async def test_run_creates_socket_dir_before_serve(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    socket_path = tmp_path / "run" / "tg-bridge" / "bridge.sock"
    settings.socket_path = socket_path
    seen: list[tuple[bool, int]] = []

    async def fake_serve(*, path: Path, handlers: object) -> asyncio.Server:
        seen.append((path.parent.is_dir(), path.parent.stat().st_mode & 0o777))
        raise SocketDirChecked

    monkeypatch.setattr(bridge_main, "serve", fake_serve)

    with pytest.raises(SocketDirChecked):
        await run(settings)

    assert seen == [(True, 0o700)]
    assert not socket_path.exists()


async def test_run_accepts_existing_socket_dir(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.socket_path = tmp_path / "bridge.sock"

    async def fake_serve(*, path: Path, handlers: object) -> asyncio.Server:
        raise SocketDirChecked

    monkeypatch.setattr(bridge_main, "serve", fake_serve)

    with pytest.raises(SocketDirChecked):
        await run(settings)


async def test_watcher_shows_typing_even_while_project_queue_is_busy(
    queued_ctx: BridgeContext,
    workspace: Path,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    queue_dispatcher: QueueDispatcher,
) -> None:
    cwd = add_project(queued_ctx, workspace, name="a", thread_id=THREAD_A)
    add_session(queued_ctx, pane_id="pa", cwd=cwd)
    queued_ctx.state.away = True
    terminal.agents = [agent(pane_id="pa", cwd=cwd, status="working")]
    release = asyncio.Event()

    async def busy() -> None:
        await release.wait()

    await queue_dispatcher.submit(key=str(cwd), job=busy)
    queued: set[str] = set()

    await watch_once(queued_ctx, queued=queued)
    await watch_once(queued_ctx, queued=queued)

    assert messenger.typing == [THREAD_A, THREAD_A]
    release.set()
    await queue_dispatcher.drain()
