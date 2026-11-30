from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel

from tg_bridge.richtext import RichText


class TerminalError(RuntimeError):
    """Терминал не выполнил команду: не запустился, не ответил вовремя или ответил непонятно."""


class AgentInfo(BaseModel):
    pane_id: str
    status: Literal["idle", "working", "blocked", "done", "unknown"]
    cwd: Path
    title: str
    workspace_id: str
    # Имя сессии Rex; им подписываются ответы, когда сессий в проекте несколько.
    label: str = ""


class PromptOutcome(StrEnum):
    ACCEPTED = "accepted"
    BLOCKED = "blocked"
    MISSING = "missing"


class Terminal(Protocol):
    async def list_agents(self) -> list[AgentInfo]: ...

    async def prompt(self, *, pane_id: str, text: str) -> PromptOutcome: ...

    async def send_keys(self, *, pane_id: str, keys: list[str]) -> bool:
        """False — панели нет."""
        ...

    async def send_text(self, *, pane_id: str, text: str) -> bool:
        """False — панели нет."""
        ...

    async def read_screen(self, *, pane_id: str, lines: int = 40) -> str | None:
        """None — панели нет."""
        ...

    async def open_tab(self, *, cwd: Path, label: str, workspace_id: str | None) -> str:
        """Открывает новый терминал в папке проекта и возвращает pane_id его панели."""
        ...

    async def start_claude(
        self,
        *,
        pane_id: str,
        continue_session: bool = False,
        resume_session_id: str | None = None,
    ) -> bool:
        """`resume_session_id` — продолжить эту беседу (`--resume`), он важнее
        `continue_session` (`--continue`, последняя беседа папки)."""
        ...

    async def shell_in_foreground(self, *, pane_id: str) -> bool | None:
        """True — в панели осталась одна оболочка, программ в ней нет. None — панели нет."""
        ...


class Button(BaseModel):
    text: str
    data: str


type Keyboard = list[list[Button]]


class TopicMissing(Exception):
    """Темы нет в группе: её удалили или номер неверный."""


class IncomingMessage(BaseModel):
    message_id: int
    chat_id: int
    user_id: int
    # message_thread_id, только если is_topic_message; иначе None (главная тема).
    thread_id: int | None
    # Время отправки из Telegram, UTC; None — неизвестно, сообщение считается свежим.
    date: datetime | None = None
    text: str | None = None
    voice_file_id: str | None = None
    photo_file_id: str | None = None
    document_file_id: str | None = None
    document_name: str | None = None
    # Видео, аудио, видеосообщение, стикер или анимация: мост их не передаёт.
    unsupported: bool = False


class IncomingCallback(BaseModel):
    callback_id: str
    chat_id: int
    user_id: int
    message_id: int
    thread_id: int | None
    data: str


class TopicRenamed(BaseModel):
    """Служебное сообщение Telegram о новом названии темы."""

    chat_id: int
    user_id: int
    thread_id: int
    name: str


class Messenger(Protocol):
    async def send_text(
        self,
        *,
        thread_id: int | None,
        rich: RichText,
        silent: bool = False,
        keyboard: Keyboard | None = None,
        reply_to: int | None = None,
    ) -> int:
        """Возвращает message_id."""
        ...

    async def send_document(
        self,
        *,
        thread_id: int | None,
        filename: str,
        content: bytes,
        caption: str | None = None,
        silent: bool = False,
    ) -> int: ...

    async def create_topic(self, *, name: str) -> int:
        """Возвращает message_thread_id."""
        ...

    async def set_reaction(self, *, message_id: int, emoji: str) -> None: ...

    async def send_typing(self, *, thread_id: int | None) -> None:
        """Показывает в теме «печатает…» примерно на 5 секунд."""
        ...

    async def clear_keyboard(self, *, message_id: int) -> None: ...

    async def edit_text(
        self, *, message_id: int, rich: RichText, keyboard: Keyboard | None
    ) -> None:
        """Заменяет текст и кнопки отправленного сообщения; `keyboard=None` убирает кнопки."""
        ...

    async def answer_callback(self, *, callback_id: str, text: str | None = None) -> None: ...

    async def download_file(self, *, file_id: str, dest: Path) -> Path: ...
