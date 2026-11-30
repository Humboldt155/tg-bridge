import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from tg_bridge.routing import nearest_project_cwd
from tg_bridge.state import BridgeState
from tg_bridge.topics import find_topic

GENERAL_KEY = "general"

type Job = Callable[[], Awaitable[None]]

logger = logging.getLogger(__name__)


class Dispatcher(Protocol):
    async def submit(self, *, key: str, job: Callable[[], Awaitable[None]]) -> None: ...


class InlineDispatcher:
    """Выполняет задание сразу, без очереди: для тестов и мест, где порядок уже задан вызовом."""

    async def submit(self, *, key: str, job: Callable[[], Awaitable[None]]) -> None:
        await job()


class QueueDispatcher:
    """Задания с одним ключом идут по очереди, с разными — параллельно.

    `submit` не уступает управление: задание попадает в очередь до первого переключения
    задач. Поэтому порядок постановки совпадает с порядком прихода событий, даже когда
    каждое соединение сокета обрабатывает своя задача.
    """

    def __init__(self) -> None:
        self._queues: dict[str, deque[Job]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}

    async def submit(self, *, key: str, job: Callable[[], Awaitable[None]]) -> None:
        self._queues.setdefault(key, deque()).append(job)
        if key not in self._workers:
            self._workers[key] = asyncio.create_task(self._work(key=key))

    async def drain(self) -> None:
        """Ждёт, пока опустеют все очереди, в том числе те, что задания заполнили по ходу."""
        while self._workers:
            await asyncio.wait(list(self._workers.values()))

    async def cancel(self) -> None:
        """Прерывает задания, которые не успели завершиться при остановке."""
        workers = list(self._workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        # Задача, отменённая до первого шага, не доходит до finally и не убирает себя сама.
        self._workers.clear()
        self._queues.clear()

    async def _work(self, *, key: str) -> None:
        queue = self._queues[key]
        try:
            while queue:
                job = queue.popleft()
                try:
                    await job()
                except Exception:
                    logger.exception("Задание очереди %s завершилось ошибкой", key)
        finally:
            # Между проверкой пустой очереди и этим местом нет await: новое задание
            # не может проскочить в очередь, у которой уже нет обработчика.
            del self._workers[key]
            del self._queues[key]


def project_key(
    state: BridgeState,
    *,
    pane_id: str | None = None,
    thread_id: int | None = None,
    cwd: Path | None = None,
    hook_event: str | None = None,
) -> str:
    """Ключ очереди: str(cwd проекта) или "general".

    Порядок: сессия панели, затем проект темы, затем ближайший проект-предок `cwd`
    или сам `cwd`. Неизвестная тема и главная тема идут в общую очередь.
    """
    session = state.sessions.get(pane_id) if pane_id is not None else None
    # SessionStart заводит сессию и тему на своём cwd: в той же очереди, где окажутся
    # следующие события панели, иначе тема могла бы появиться дважды. Исключение —
    # SessionStart известной панели из подпапки её проекта: он cwd сессии не меняет.
    if hook_event == "SessionStart" and cwd is not None:
        if session is not None and cwd.is_relative_to(session.cwd):
            return str(session.cwd)
        return str(cwd)
    if session is not None:
        return str(session.cwd)
    if thread_id is not None:
        # Тема «#N» — в очереди своего проекта: иначе нажатие «Запустить» обогнало бы
        # SessionStart панели, которую оно же открыло.
        ref = find_topic(state, thread_id=thread_id)
        return str(ref.project.cwd) if ref is not None else GENERAL_KEY
    if cwd is not None:
        nearest = nearest_project_cwd(
            cwd=cwd, projects=(project.cwd for project in state.projects.values())
        )
        return str(nearest or cwd)
    return GENERAL_KEY
