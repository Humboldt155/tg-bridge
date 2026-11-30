from collections.abc import Iterable
from pathlib import Path
from typing import Literal

from tg_bridge.state import BridgeState, Session
from tg_bridge.topics import session_for_topic

NOTE = "[Пишу из Telegram: читаю с телефона. Отвечай компактно и без таблиц. Чтобы прислать файл, выполни: tg-send <путь>]"
TASK_NOTIFICATION = "<task-notification>"


def topic_name(*, cwd: Path, workspace_root: Path) -> str:
    if cwd.is_relative_to(workspace_root) and cwd != workspace_root:
        return cwd.relative_to(workspace_root).as_posix()
    return cwd.name


def with_note(text: str) -> str:
    return text + "\n\n" + NOTE


def should_forward(*, away: bool, led_by_telegram: bool) -> bool:
    return away or led_by_telegram


def classify_prompt(
    *, prompt: str, pending: list[str]
) -> Literal["telegram", "terminal", "system"]:
    # Уведомления о фоновых задачах Claude Code подаёт как ход пользователя;
    # они не говорят, откуда пользователь ведёт сессию.
    if prompt.startswith(TASK_NOTIFICATION):
        return "system"
    # Приписка видна и тогда, когда Claude Code склеил несколько сообщений в один ход.
    if NOTE in prompt or prompt.strip() in pending:
        return "telegram"
    return "terminal"


def consume_pending(*, prompt: str, pending: list[str]) -> list[str]:
    """Записи, которые остаются ждать после хода из Telegram с этим prompt.

    Точное совпадение убирает одну запись. Иначе склеенный ход с припиской убирает все
    записи, которые в него вошли.
    """
    stripped = prompt.strip()
    if stripped in pending:
        remaining = list(pending)
        remaining.remove(stripped)
        return remaining
    if NOTE in prompt:
        return [record for record in pending if record not in prompt]
    return list(pending)


def nearest_project_cwd(*, cwd: Path, projects: Iterable[Path]) -> Path | None:
    """Самый глубокий проект, равный cwd или содержащий его."""
    containing = [project for project in projects if cwd.is_relative_to(project)]
    return max(containing, key=lambda project: len(project.parts), default=None)


def session_header(state: BridgeState, *, session: Session) -> str | None:
    """Подпись для сессии, которая в своей теме не самая новая: так бывает только у сессий
    из старого state.json, когда два терминала делили основную тему."""
    newest = session_for_topic(state, cwd=session.cwd, topic_number=session.topic_number)
    if newest is not None and newest.started_at > session.started_at:
        return f"Сессия {session.label or session.pane_id}:"
    return None
