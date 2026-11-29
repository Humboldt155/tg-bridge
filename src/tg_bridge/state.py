import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field


# Текст, напечатанный в сессию через полчаса после отправки, уже не к месту.
PENDING_TTL = timedelta(minutes=30)


class Project(BaseModel):
    cwd: Path
    name: str
    thread_id: int
    workspace_id: str | None = None


class StoredQuestion(BaseModel):
    tool_name: str
    tool_input: dict[str, Any]


class Session(BaseModel):
    pane_id: str
    session_id: str
    cwd: Path
    started_at: datetime
    # Имя сессии Rex; None — мост его ещё не узнал.
    label: str | None = None
    led_by_telegram: bool = False
    pending_prompts: list[str] = Field(default_factory=list)
    open_turns: int = 0
    last_answer: str | None = None
    last_answer_tasks: int = 0
    open_question: StoredQuestion | None = None
    quiet_ticks: int = 0
    quiet_reason: str | None = None


class OpenPrompt(BaseModel):
    message_id: int
    thread_id: int
    pane_id: str
    # command — экран после слэш-команды из темы: его кнопки работают и без состояния blocked.
    kind: Literal["question", "multi", "plan", "permission", "screen", "command"]
    option_count: int = 0


class PendingText(BaseModel):
    """Текст из темы, который ждёт кнопки «Запустить»."""

    text: str
    created_at: datetime

    def expired(self, *, now: datetime) -> bool:
        return now - self.created_at > PENDING_TTL


class BridgeState(BaseModel):
    away: bool = False
    projects: dict[str, Project] = Field(default_factory=dict)
    sessions: dict[str, Session] = Field(default_factory=dict)
    prompts: dict[int, OpenPrompt] = Field(default_factory=dict)
    pending_launch: dict[str, list[PendingText]] = Field(default_factory=dict)

    def return_to_terminal(self) -> None:
        """Пользователь снова за Mac: молчат все темы, а не только та, где он писал."""
        self.away = False
        for session in self.sessions.values():
            session.led_by_telegram = False


class StateStore:
    def __init__(self, *, path: Path) -> None:
        self._path = path

    def load(self) -> BridgeState:
        if not self._path.exists():
            return BridgeState()
        return BridgeState.model_validate_json(self._path.read_text(encoding="utf-8"))

    def save(self, state: BridgeState) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Запись через временный файл и os.replace: обрыв посреди записи не портит state.json.
        temp_path = self._path.with_name(f"{self._path.name}.tmp")
        temp_path.write_text(state.model_dump_json(indent=2), encoding="utf-8")
        os.replace(temp_path, self._path)
