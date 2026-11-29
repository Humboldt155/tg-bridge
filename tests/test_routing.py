from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest

from tg_bridge.routing import (
    NOTE,
    classify_prompt,
    consume_pending,
    nearest_project_cwd,
    newest_session,
    session_header,
    should_forward,
    topic_name,
    with_note,
)
from tg_bridge.state import Session

WORKSPACE = Path("/home/u/Workspace")


@pytest.mark.parametrize(
    ("cwd", "expected"),
    [
        pytest.param(WORKSPACE / "acme", "acme", id="in_workspace"),
        pytest.param(WORKSPACE / "a" / "b", "a/b", id="nested"),
        pytest.param(Path("/srv/tools/demo"), "demo", id="outside_workspace"),
    ],
)
def test_topic_name(cwd: Path, expected: str) -> None:
    assert topic_name(cwd=cwd, workspace_root=WORKSPACE) == expected


@pytest.mark.parametrize(
    ("away", "led_by_telegram", "expected"),
    [
        pytest.param(False, False, False, id="at_mac_turn_from_terminal"),
        pytest.param(False, True, True, id="at_mac_turn_from_telegram"),
        pytest.param(True, False, True, id="away_turn_from_terminal"),
        pytest.param(True, True, True, id="away_turn_from_telegram"),
    ],
)
def test_should_forward(away: bool, led_by_telegram: bool, expected: bool) -> None:
    assert should_forward(away=away, led_by_telegram=led_by_telegram) is expected


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        pytest.param(
            "<task-notification>задача готова</task-notification>",
            "system",
            id="task_notification",
        ),
        pytest.param("сделай X", "telegram", id="sent_by_bridge"),
        pytest.param("сделай Y", "terminal", id="typed_at_terminal"),
        pytest.param("сделай X\n", "telegram", id="bridge_text_with_trailing_newline"),
        pytest.param(f"другое\n\n{NOTE}", "telegram", id="note_without_pending_record"),
        pytest.param(
            f"раз\n\n{NOTE}\nдва\n\n{NOTE}", "telegram", id="two_glued_bridge_texts"
        ),
    ],
)
def test_classify_prompt(
    prompt: str, expected: Literal["telegram", "terminal", "system"]
) -> None:
    assert classify_prompt(prompt=prompt, pending=["сделай X"]) == expected


FIRST = f"раз\n\n{NOTE}"
SECOND = f"два\n\n{NOTE}"


@pytest.mark.parametrize(
    ("prompt", "pending", "expected"),
    [
        pytest.param("/clear", ["/clear", FIRST], [FIRST], id="exact_record_removed"),
        pytest.param(
            "/clear", ["/clear", "/clear"], ["/clear"], id="only_one_exact_copy_removed"
        ),
        pytest.param(
            f"{FIRST}\n{SECOND}", [FIRST, SECOND, "/model"], ["/model"], id="glued_records_removed"
        ),
        pytest.param(
            f"новое\n\n{NOTE}", [FIRST], [FIRST], id="note_without_matching_record"
        ),
        pytest.param("с клавиатуры", [FIRST], [FIRST], id="terminal_text_keeps_records"),
    ],
)
def test_consume_pending(prompt: str, pending: list[str], expected: list[str]) -> None:
    assert consume_pending(prompt=prompt, pending=pending) == expected


def test_newest_session_picks_latest_start() -> None:
    start = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    cwd = WORKSPACE / "demo"
    sessions = [
        Session(pane_id="old", session_id="s1", cwd=cwd, started_at=start),
        Session(pane_id="new", session_id="s2", cwd=cwd, started_at=start + timedelta(minutes=5)),
        Session(
            pane_id="other_project",
            session_id="s3",
            cwd=WORKSPACE / "other",
            started_at=start + timedelta(minutes=10),
        ),
    ]

    newest = newest_session(sessions, cwd=cwd)

    assert newest is not None
    assert newest.pane_id == "new"
    assert newest_session(sessions, cwd=WORKSPACE / "missing") is None


@pytest.mark.parametrize(
    ("cwd", "projects", "expected"),
    [
        pytest.param(Path("/w/acme"), [Path("/w/acme")], Path("/w/acme"), id="exact"),
        pytest.param(
            Path("/w/acme/src/pkg"), [Path("/w/acme")], Path("/w/acme"), id="ancestor"
        ),
        pytest.param(
            Path("/w/a/b/c"),
            [Path("/w/a"), Path("/w/a/b"), Path("/w/other")],
            Path("/w/a/b"),
            id="deepest_of_two_ancestors",
        ),
        pytest.param(Path("/w/acme"), [Path("/w/other")], None, id="no_ancestor"),
        pytest.param(Path("/w/acme"), [Path("/w/syn")], None, id="similar_name_is_not_ancestor"),
    ],
)
def test_nearest_project_cwd(cwd: Path, projects: list[Path], expected: Path | None) -> None:
    assert nearest_project_cwd(cwd=cwd, projects=projects) == expected


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        pytest.param("tg-search", "Сессия tg-search:", id="rex_session_label"),
        pytest.param(None, "Сессия block:old:", id="label_not_known_yet"),
    ],
)
def test_older_session_is_signed_with_rex_label(label: str | None, expected: str) -> None:
    started = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    cwd = WORKSPACE / "acme"
    older = Session(pane_id="block:old", session_id="s1", cwd=cwd, started_at=started, label=label)
    newer = Session(
        pane_id="block:new", session_id="s2", cwd=cwd, started_at=started + timedelta(minutes=1)
    )

    assert session_header([older, newer], session=older) == expected
    assert session_header([older, newer], session=newer) is None


def test_long_message_wrapped_by_claude_as_paste_is_still_from_telegram() -> None:
    """Длинную вставку Claude Code отдаёт хуку в обёртке `<pasted_content>`: точного
    совпадения с отправленным текстом нет, ход узнаётся по приписке."""
    sent = with_note("длинное сообщение\n" + "строка\n" * 20).strip()
    prompt = f'\n\n<pasted_content id="67d7">\n{sent}\n</pasted_content id="67d7">\n'

    assert classify_prompt(prompt=prompt, pending=[sent]) == "telegram"
    assert consume_pending(prompt=prompt, pending=[sent, "другое сообщение"]) == ["другое сообщение"]
