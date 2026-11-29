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

    async def ensure_topic(self, *, cwd: Path) -> Project:
        project = self.state.projects.get(str(cwd))
        if project is not None:
            return project
        name = topic_name(cwd=cwd, workspace_root=self.settings.workspace_root)
        thread_id = await self.messenger.create_topic(name=name)
        project = Project(cwd=cwd, name=name, thread_id=thread_id)
        self.state.projects[str(cwd)] = project
        return project

    async def send_to_project(
        self,
        *,
        cwd: Path,
        rich: RichText,
        silent: bool = False,
        keyboard: Keyboard | None = None,
    ) -> int:
        project = await self.ensure_topic(cwd=cwd)
        try:
            return await self.messenger.send_text(
                thread_id=project.thread_id, rich=rich, silent=silent, keyboard=keyboard
            )
        except TopicMissing:
            # Тему удалили в Telegram: заводим новую под тем же именем, повторяем один раз.
            project.thread_id = await self.messenger.create_topic(name=project.name)
            self.save()
            return await self.messenger.send_text(
                thread_id=project.thread_id, rich=rich, silent=silent, keyboard=keyboard
            )

    async def send_document_to_project(
        self,
        *,
        cwd: Path,
        filename: str,
        content: bytes,
        caption: str | None = None,
        silent: bool = False,
    ) -> int:
        project = await self.ensure_topic(cwd=cwd)
        try:
            return await self.messenger.send_document(
                thread_id=project.thread_id,
                filename=filename,
                content=content,
                caption=caption,
                silent=silent,
            )
        except TopicMissing:
            project.thread_id = await self.messenger.create_topic(name=project.name)
            self.save()
            return await self.messenger.send_document(
                thread_id=project.thread_id,
                filename=filename,
                content=content,
                caption=caption,
                silent=silent,
            )
