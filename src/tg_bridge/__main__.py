"""Процесс моста: опрос Telegram, сервер сокета для хуков и наблюдатель за панелями.

Циклы и сервер сами ничего не обрабатывают: они кладут задания в очереди проектов.
Поэтому долгая отправка в одной теме не задерживает другие проекты.
"""

import asyncio
import logging
import signal
import sys
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import httpx

from tg_bridge.attachments import INBOX_MAX_AGE, remove_old_files
from tg_bridge.config import Settings, load_settings
from tg_bridge.context import BridgeContext
from tg_bridge.dispatcher import GENERAL_KEY, QueueDispatcher, project_key
from tg_bridge.events import HookRequest, SendFileRequest, parse_hook_event
from tg_bridge.inbound import MENU_COMMANDS, handle_update, is_allowed, is_mode_command
from tg_bridge.outbound import handle_hook_event, handle_send_file
from tg_bridge.ports import AgentInfo, IncomingMessage, TerminalError
from tg_bridge.rex import RexClient
from tg_bridge.socket_server import serve
from tg_bridge.state import StateStore
from tg_bridge.telegram_api import TelegramClient, TelegramError, parse_update
from tg_bridge.watcher import (
    handle_session_tick,
    purge_expired_pending,
    tick_interval,
    typing_threads,
)

DEFAULT_ENV_FILE = Path.home() / ".config/tg-bridge/env"
POLL_ERROR_PAUSE = 5.0
CLEAN_INTERVAL = timedelta(days=1)
DRAIN_TIMEOUT = 10.0
CLOSE_TIMEOUT = 5.0
STOPPING = "мост останавливается"
# Запись файла до 50 МБ идёт дольше чтения; длинный опрос задаёт свой таймаут чтения сам.
HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=120.0, pool=10.0)

logger = logging.getLogger("tg_bridge")


class BridgeHandlers:
    """Обработчики сокета. Каждое соединение сервер ведёт отдельной задачей, поэтому задание
    ставится в очередь до первого await: иначе события одной панели могли бы переставиться."""

    def __init__(self, ctx: BridgeContext) -> None:
        self._ctx = ctx
        self._waiting: set[asyncio.Future[str | None]] = set()

    async def on_hook(self, request: HookRequest) -> None:
        try:
            event = parse_hook_event(pane_id=request.pane_id, raw=request.event)
        except Exception as error:
            # Текст ошибки pydantic содержит входные данные, а в них — текст пользователя.
            logger.warning(
                "Событие хука %s панели %s не разобрано: %s",
                request.event.get("hook_event_name"),
                request.pane_id,
                type(error).__name__,
            )
            return
        if event is None:
            return
        key = project_key(
            self._ctx.state, pane_id=event.pane_id, cwd=event.cwd, hook_event=event.name
        )
        await self._ctx.dispatcher.submit(key=key, job=partial(handle_hook_event, self._ctx, event))

    async def on_send_file(self, request: SendFileRequest) -> str | None:
        ctx = self._ctx
        result: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._waiting.add(result)
        result.add_done_callback(self._waiting.discard)

        async def job() -> None:
            try:
                outcome = await handle_send_file(ctx, request)
            except asyncio.CancelledError:
                if not result.done():
                    result.set_result(STOPPING)
                raise
            except Exception as error:
                # Без ответа tg-send ждал бы до своего таймаута.
                if not result.done():
                    result.set_exception(error)
                raise
            if not result.done():
                result.set_result(outcome)

        key = project_key(ctx.state, pane_id=request.pane_id)
        await ctx.dispatcher.submit(key=key, job=job)
        return await result

    def abandon_waiting(self) -> None:
        """Отвечает «мост останавливается» клиентам, чьи задания не выполнятся."""
        for result in list(self._waiting):
            if not result.done():
                result.set_result(STOPPING)


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr
    )
    # httpx пишет каждый запрос на INFO с полным URL, а в URL стоит токен бота.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def build_http_client(*, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT, transport=transport)


async def poll_updates(ctx: BridgeContext, client: TelegramClient) -> None:
    offset: int | None = None
    while True:
        try:
            raw_updates = await client.get_updates(offset=offset)
        except TelegramError as error:
            logger.warning("getUpdates не выполнен: %s", error)
            await asyncio.sleep(POLL_ERROR_PAUSE)
            continue
        except Exception as error:
            # Текст прочих ошибок может содержать URL, а в нём токен бота.
            logger.warning("getUpdates не выполнен: %s", type(error).__name__)
            await asyncio.sleep(POLL_ERROR_PAUSE)
            continue
        for raw in raw_updates:
            try:
                # Смещение двигаем до разбора: обновление, которое роняет разбор, не повторится.
                offset = int(raw["update_id"]) + 1
                update = parse_update(raw)
                if update is None or not is_allowed(update, settings=ctx.settings):
                    continue
                # Режим один на весь мост: команда из темы проекта не ждёт его очередь.
                if isinstance(update, IncomingMessage) and is_mode_command(update):
                    key = GENERAL_KEY
                else:
                    key = project_key(ctx.state, thread_id=update.thread_id)
                await ctx.dispatcher.submit(key=key, job=partial(handle_update, ctx, update))
            except Exception as error:
                update_id = raw.get("update_id") if isinstance(raw, dict) else None
                logger.warning("Обновление %s не разобрано: %s", update_id, type(error).__name__)


async def watch_once(ctx: BridgeContext, *, queued: set[str]) -> None:
    """`queued` — панели, чей тик ещё ждёт в очереди: второй за ним не ставим,
    иначе в занятой очереди копились бы тики с устаревшим снимком Rex."""
    # Список берём до запроса к Rex: сессия, которая появилась во время запроса,
    # ещё не видна в его ответе, и её нельзя счесть закрытой.
    pane_ids = list(ctx.state.sessions)
    try:
        agents = {agent.pane_id: agent for agent in await ctx.terminal.list_agents()}
    except TerminalError as error:
        logger.warning("Rex не ответил, проход наблюдателя пропущен: %s", error)
        return
    except Exception as error:
        # Ошибка разбора ответа Rex содержит сам ответ: в журнал — только тип.
        logger.warning("Проход наблюдателя пропущен: %s", type(error).__name__)
        return
    # Мимо очередей проектов: индикатор не должен ждать, пока проект занят своим заданием.
    for thread_id in sorted(typing_threads(ctx.state, agents=agents)):
        await ctx.messenger.send_typing(thread_id=thread_id)
    for pane_id in pane_ids:
        if pane_id in queued:
            continue
        queued.add(pane_id)
        await ctx.dispatcher.submit(
            key=project_key(ctx.state, pane_id=pane_id),
            job=partial(_tick, ctx, pane_id=pane_id, agent=agents.get(pane_id), queued=queued),
        )


async def _tick(
    ctx: BridgeContext, *, pane_id: str, agent: AgentInfo | None, queued: set[str]
) -> None:
    try:
        await handle_session_tick(ctx, pane_id=pane_id, agent=agent)
    finally:
        queued.discard(pane_id)


async def watch_panes(ctx: BridgeContext) -> None:
    """Первый проход сразу при старте: так мост сверяет сохранённое состояние с Rex."""
    queued: set[str] = set()
    while True:
        try:
            await watch_once(ctx, queued=queued)
            # Иначе устаревший текст держал бы частый опрос и ждал кнопки вечно.
            if purge_expired_pending(ctx.state, now=ctx.now()):
                ctx.save()
        except Exception:
            logger.exception("Сбой прохода наблюдателя")
        await asyncio.sleep(tick_interval(ctx.state))


async def clean_inbox(ctx: BridgeContext) -> None:
    while True:
        try:
            removed = remove_old_files(
                folder=ctx.settings.inbox_dir, max_age=INBOX_MAX_AGE, now=ctx.now()
            )
            logger.info("Из папки вложений удалено старых файлов: %d", len(removed))
        except OSError as error:
            logger.warning("Не удалось почистить папку вложений: %s", error)
        await asyncio.sleep(CLEAN_INTERVAL.total_seconds())


async def shutdown(
    *,
    loops: list[asyncio.Task[None]],
    server: asyncio.Server,
    dispatcher: QueueDispatcher,
    handlers: BridgeHandlers,
    http: httpx.AsyncClient,
    drain_timeout: float = DRAIN_TIMEOUT,
    close_timeout: float = CLOSE_TIMEOUT,
) -> None:
    """Остановка не дольше drain_timeout + close_timeout: дальше systemd убил бы процесс."""
    for task in loops:
        task.cancel()
    await asyncio.gather(*loops, return_exceptions=True)
    server.close()
    try:
        await asyncio.wait_for(dispatcher.drain(), timeout=drain_timeout)
    except TimeoutError:
        logger.warning("Задания не завершились за %g с, прерываю", drain_timeout)
        await dispatcher.cancel()
    # Задания, которые не начались, отменять некому: их клиенты ждут ответа здесь.
    handlers.abandon_waiting()
    try:
        async with asyncio.timeout(close_timeout):
            await server.wait_closed()
            await http.aclose()
    except TimeoutError:
        logger.warning("Соединения не закрылись за %g с, закрываю принудительно", close_timeout)
        server.close_clients()
        if not http.is_closed:
            await http.aclose()
    logger.info("Мост остановлен")


async def run(settings: Settings) -> None:
    store = StateStore(path=settings.state_path)
    dispatcher = QueueDispatcher()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signal_number, stop.set)

    http = build_http_client()
    client = TelegramClient(token=settings.bot_token, chat_id=settings.group_chat_id, http=http)
    ctx = BridgeContext(
        settings=settings,
        state=store.load(),
        store=store,
        messenger=client,
        terminal=RexClient(executable=settings.rex_executable, launch_args=settings.launch_args),
        now=lambda: datetime.now(UTC),
        dispatcher=dispatcher,
    )
    handlers = BridgeHandlers(ctx)
    try:
        # Служба получает каталог от systemd; при ручном запуске после её остановки его нет.
        settings.socket_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        server = await serve(path=settings.socket_path, handlers=handlers)
    except BaseException:
        await http.aclose()
        raise
    # Меню задаём при каждом запуске: так оно не расходится с командами, которые мост понимает.
    await client.set_commands(commands=MENU_COMMANDS)
    loops = [
        asyncio.create_task(poll_updates(ctx, client), name="poll_updates"),
        asyncio.create_task(watch_panes(ctx), name="watch_panes"),
        asyncio.create_task(clean_inbox(ctx), name="clean_inbox"),
    ]
    stop_waiter = asyncio.create_task(stop.wait())
    logger.info("Мост запущен, сокет %s", settings.socket_path)
    try:
        # Циклы не завершаются сами; если какой-то упал, выходим, и systemd перезапустит мост.
        await asyncio.wait([stop_waiter, *loops], return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop_waiter.cancel()
        crashed = [task for task in loops if task.done() and not task.cancelled()]
        await shutdown(
            loops=loops, server=server, dispatcher=dispatcher, handlers=handlers, http=http
        )
    for task in crashed:
        if task.exception() is not None:
            raise RuntimeError(f"Цикл {task.get_name()} завершился ошибкой") from task.exception()


def main(*, env_file: Path = DEFAULT_ENV_FILE) -> None:
    configure_logging()
    try:
        settings = load_settings(env_file=env_file)
    except FileNotFoundError:
        print(f"Нет файла настроек моста: {env_file}", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError) as error:
        print(f"Не удалось прочитать настройки моста из {env_file}: {error}", file=sys.stderr)
        sys.exit(1)
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
