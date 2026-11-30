from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tg_bridge.state import BridgeState, ExtraTopic, Project, Session, TopicMemory
from tg_bridge.topics import (
    TopicRef,
    find_topic,
    pending_key,
    pick_topic,
    remember,
    session_for_topic,
    topic_title,
)

CWD = Path("/w/acme")
STARTED = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)


def make_project(*, extras: tuple[int, ...] = (), memory: dict[int, str] | None = None) -> Project:
    """`memory` — номер темы → pane_id последней панели этой темы."""
    return Project(
        cwd=CWD,
        name="acme",
        thread_id=7,
        extra_topics={
            number: ExtraTopic(thread_id=100 + number, name=f"acme #{number}") for number in extras
        },
        memory={
            number: TopicMemory(pane_id=pane_id) for number, pane_id in (memory or {}).items()
        },
    )


def make_session(
    pane_id: str, *, topic_number: int = 1, cwd: Path = CWD, minutes: int = 0
) -> Session:
    return Session(
        pane_id=pane_id,
        session_id=f"s-{pane_id}",
        cwd=cwd,
        started_at=STARTED + timedelta(minutes=minutes),
        topic_number=topic_number,
    )


def make_state(project: Project, *sessions: Session) -> BridgeState:
    return BridgeState(
        projects={str(project.cwd): project},
        sessions={session.pane_id: session for session in sessions},
    )


@pytest.mark.parametrize(
    ("project", "sessions", "expected"),
    [
        pytest.param(make_project(), [], 1, id="no_sessions"),
        pytest.param(make_project(), [make_session("p1")], 2, id="main_busy"),
        pytest.param(make_project(extras=(2,)), [make_session("p1")], 2, id="main_busy_extra_free"),
        pytest.param(
            make_project(extras=(2, 3)),
            [make_session("p1"), make_session("p2", topic_number=2)],
            3,
            id="lowest_free_wins",
        ),
        pytest.param(
            make_project(extras=(2,)),
            [make_session("p2", topic_number=2)],
            1,
            id="main_free_while_extra_busy",
        ),
        pytest.param(make_project(), [make_session("me")], 1, id="own_pane_is_not_busy"),
        pytest.param(
            make_project(), [make_session("p1", cwd=Path("/w/other"))], 1, id="other_project_not_busy"
        ),
        pytest.param(
            make_project(extras=(2,), memory={2: "me"}), [], 2, id="returns_to_own_free_topic"
        ),
        pytest.param(
            make_project(extras=(2,), memory={2: "me"}),
            [make_session("p2", topic_number=2)],
            1,
            id="own_topic_busy_falls_back_to_lowest",
        ),
        pytest.param(
            make_project(),
            [make_session("p1"), make_session("p2", topic_number=2)],
            3,
            id="busy_topic_not_created_in_telegram_yet",
        ),
    ],
)
def test_pick_topic(project: Project, sessions: list[Session], expected: int) -> None:
    state = make_state(project, *sessions)

    assert pick_topic(state, project=project, pane_id="me") == expected


@pytest.mark.parametrize(
    ("thread_id", "expected_number"),
    [
        pytest.param(7, 1, id="main"),
        pytest.param(102, 2, id="extra"),
        pytest.param(555, None, id="unknown"),
    ],
)
def test_find_topic(thread_id: int, expected_number: int | None) -> None:
    project = make_project(extras=(2,))
    state = make_state(project)

    ref = find_topic(state, thread_id=thread_id)

    if expected_number is None:
        assert ref is None
    else:
        assert ref == TopicRef(project=project, topic_number=expected_number)
        assert ref.project is project


def test_session_for_topic_ignores_other_topics() -> None:
    state = make_state(
        make_project(extras=(2,)),
        make_session("p1", minutes=5),
        make_session("p2", topic_number=2),
    )

    session = session_for_topic(state, cwd=CWD, topic_number=2)

    assert session is not None
    assert session.pane_id == "p2"


def test_session_for_topic_picks_newest_legacy_session() -> None:
    state = make_state(make_project(), make_session("old"), make_session("new", minutes=5))

    session = session_for_topic(state, cwd=CWD, topic_number=1)

    assert session is not None
    assert session.pane_id == "new"
    assert session_for_topic(state, cwd=CWD, topic_number=2) is None


@pytest.mark.parametrize(
    ("topic_number", "expected"),
    [
        pytest.param(1, str(CWD), id="main"),
        pytest.param(2, f"{CWD} #2", id="extra"),
    ],
)
def test_pending_key(topic_number: int, expected: str) -> None:
    assert pending_key(cwd=CWD, topic_number=topic_number) == expected


@pytest.mark.parametrize(
    ("topic_number", "expected"),
    [
        pytest.param(1, "acme", id="main"),
        pytest.param(2, "renamed #2", id="created"),
        pytest.param(3, "acme #3", id="not_created"),
    ],
)
def test_topic_title(topic_number: int, expected: str) -> None:
    project = make_project()
    project.extra_topics[2] = ExtraTopic(thread_id=102, name="renamed #2")

    assert topic_title(project, topic_number=topic_number) == expected


def test_remember_keeps_known_session_id_of_same_pane() -> None:
    project = make_project()
    project.memory[1] = TopicMemory(pane_id="p1", session_id="s1")
    session = make_session("p1")
    session.session_id = ""

    remember(project, session=session)

    assert project.memory[1] == TopicMemory(pane_id="p1", session_id="s1")


def test_remember_forgets_conversation_of_previous_pane() -> None:
    project = make_project()
    project.memory[1] = TopicMemory(pane_id="old", session_id="s1")
    session = make_session("adopted")
    session.session_id = ""

    remember(project, session=session)

    assert project.memory[1] == TopicMemory(pane_id="adopted", session_id=None)
