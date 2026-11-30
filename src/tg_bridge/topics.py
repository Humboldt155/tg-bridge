"""Темы проекта: основная (номер 1) и «<проект> #N» для параллельных сессий."""

from pathlib import Path

from pydantic import BaseModel

from tg_bridge.state import BridgeState, ExtraTopic, Project, Session, TopicMemory

MAIN_TOPIC = 1


class TopicRef(BaseModel):
    project: Project
    topic_number: int


def find_topic(state: BridgeState, *, thread_id: int) -> TopicRef | None:
    for project in state.projects.values():
        if project.thread_id == thread_id:
            return TopicRef(project=project, topic_number=MAIN_TOPIC)
        for number, topic in project.extra_topics.items():
            if topic.thread_id == thread_id:
                return TopicRef(project=project, topic_number=number)
    return None


def topic_thread_id(project: Project, *, topic_number: int) -> int | None:
    """None — дополнительную тему ещё не завели."""
    if topic_number == MAIN_TOPIC:
        return project.thread_id
    topic = project.extra_topics.get(topic_number)
    return topic.thread_id if topic is not None else None


def topic_title(project: Project, *, topic_number: int) -> str:
    if topic_number == MAIN_TOPIC:
        return project.name
    topic = project.extra_topics.get(topic_number)
    return topic.name if topic is not None else f"{project.name} #{topic_number}"


def set_topic_thread(project: Project, *, topic_number: int, thread_id: int, name: str) -> None:
    if topic_number == MAIN_TOPIC:
        project.thread_id = thread_id
        project.name = name
    else:
        project.extra_topics[topic_number] = ExtraTopic(thread_id=thread_id, name=name)


def rename_topic(project: Project, *, topic_number: int, name: str) -> None:
    if topic_number == MAIN_TOPIC:
        project.name = name
    elif topic_number in project.extra_topics:
        project.extra_topics[topic_number].name = name


def pick_topic(state: BridgeState, *, project: Project, pane_id: str) -> int:
    """Номер темы для новой сессии панели: свободная тема с наименьшим номером,
    иначе следующая новая. Так темы не копятся."""
    busy = {
        session.topic_number
        for session in state.sessions.values()
        if session.cwd == project.cwd and session.pane_id != pane_id
    }
    # Занятый номер считаем известным, даже если Telegram ещё не создал его тему:
    # иначе следующая сессия получила бы тот же номер.
    known = sorted({MAIN_TOPIC, *project.extra_topics, *busy})
    free = [number for number in known if number not in busy]
    # Перезапущенная панель возвращается в свою тему: /restart из #2 не переносит её в #1.
    for number in free:
        if project.memory.get(number, TopicMemory()).pane_id == pane_id:
            return number
    return free[0] if free else max(known) + 1


def session_for_topic(state: BridgeState, *, cwd: Path, topic_number: int) -> Session | None:
    """Две сессии в одной теме бывают только из старого state.json: берём новейшую."""
    in_topic = [
        session
        for session in state.sessions.values()
        if session.cwd == cwd and session.topic_number == topic_number
    ]
    return max(in_topic, key=lambda session: session.started_at, default=None)


def pending_key(*, cwd: Path, topic_number: int) -> str:
    # Ключ основной темы — прежний str(cwd): отложенные тексты из старого state.json в силе.
    return str(cwd) if topic_number == MAIN_TOPIC else f"{cwd} #{topic_number}"


def remember(project: Project, *, session: Session) -> None:
    """Беседа в памяти всегда принадлежит запомненной панели: иначе /restart подхваченной
    панели открыл бы беседу сессии, которая сидела в этой теме раньше."""
    memory = project.memory.setdefault(session.topic_number, TopicMemory())
    if session.session_id:
        memory.session_id = session.session_id
    elif memory.pane_id != session.pane_id:
        # Хук новой панели ещё молчит: её беседа неизвестна.
        memory.session_id = None
    memory.pane_id = session.pane_id
