import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from tg_bridge.config import Settings
from tg_bridge.dispatcher import Dispatcher
from tg_bridge.ports import Keyboard, Messenger, Terminal, TopicMissing
from tg_bridge.richtext import RichText
from tg_bridge.routing import topic_name
from tg_bridge.state import BridgeState, Project, StateStore
from tg_bridge.topics import remember, set_topic_thread, topic_thread_id, topic_title


class BridgeContext:
    """Общие зависимости обработчиков и изменяемое состояние моста."""

    def __init__(
        self,
        *,
        settings: Settings,
        state: BridgeState,
        store: StateStore,
        messenger: Messenger,
        terminal: Terminal,
        now: Callable[[], datetime],
        dispatcher: Dispatcher,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.state = state
        self.store = store
        self.messenger = messenger
        self.terminal = terminal
        self.now = now
        self.dispatcher = dispatcher
        self.sleep = sleep
        # Общий для всех проектов: transcribe.sh не выдерживает параллельного запуска.
        self.transcribe_lock = asyncio.Lock()

    def save(self) -> None:
        self.store.save(self.state)

    async def ensure_project(self, *, cwd: Path) -> Project:
        project = self.state.projects.get(str(cwd))
        if project is not None:
            return project
        name = topic_name(cwd=cwd, workspace_root=self.settings.workspace_root)
        thread_id = await self.messenger.create_topic(name=name)
        project = Project(cwd=cwd, name=name, thread_id=thread_id)
        self.state.projects[str(cwd)] = project
        return project

    async def ensure_topic(self, *, cwd: Path, topic_number: int) -> int:
        """Номер треда темы; основную тему проекта и тему «#N» заводит, если их нет."""
        project = await self.ensure_project(cwd=cwd)
        thread_id = topic_thread_id(project, topic_number=topic_number)
        if thread_id is not None:
            return thread_id
        name = topic_title(project, topic_number=topic_number)
        thread_id = await self.messenger.create_topic(name=name)
        set_topic_thread(project, topic_number=topic_number, thread_id=thread_id, name=name)
        return thread_id

    async def _recreate_topic(self, *, cwd: Path, topic_number: int) -> int:
        """Тему удалили в Telegram: заводим новую под тем же именем."""
        project = await self.ensure_project(cwd=cwd)
        name = topic_title(project, topic_number=topic_number)
        thread_id = await self.messenger.create_topic(name=name)
        set_topic_thread(project, topic_number=topic_number, thread_id=thread_id, name=name)
        self.save()
        return thread_id

    async def send_to_topic(
        self,
        *,
        cwd: Path,
        topic_number: int,
        rich: RichText,
        silent: bool = False,
        keyboard: Keyboard | None = None,
    ) -> int:
        thread_id = await self.ensure_topic(cwd=cwd, topic_number=topic_number)
        try:
            return await self.messenger.send_text(
                thread_id=thread_id, rich=rich, silent=silent, keyboard=keyboard
            )
        except TopicMissing:
            # Повторяем один раз: вторая пропажа темы подряд — уже не удаление руками.
            thread_id = await self._recreate_topic(cwd=cwd, topic_number=topic_number)
            return await self.messenger.send_text(
                thread_id=thread_id, rich=rich, silent=silent, keyboard=keyboard
            )

    async def send_document_to_topic(
        self,
        *,
        cwd: Path,
        topic_number: int,
        filename: str,
        content: bytes,
        caption: str | None = None,
        silent: bool = False,
    ) -> int:
        thread_id = await self.ensure_topic(cwd=cwd, topic_number=topic_number)
        try:
            return await self.messenger.send_document(
                thread_id=thread_id,
                filename=filename,
                content=content,
                caption=caption,
                silent=silent,
            )
        except TopicMissing:
            thread_id = await self._recreate_topic(cwd=cwd, topic_number=topic_number)
            return await self.messenger.send_document(
                thread_id=thread_id,
                filename=filename,
                content=content,
                caption=caption,
                silent=silent,
            )

    def forget_session(self, *, pane_id: str) -> None:
        """Убирает сессию, а её панель и беседу оставляет в памяти темы."""
        session = self.state.sessions.pop(pane_id, None)
        if session is None:
            return
        project = self.state.projects.get(str(session.cwd))
        if project is not None:
            remember(project, session=session)
