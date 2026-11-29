from typing import Any

import pytest

from tests import conftest as screens
from tests.conftest import COLOR_QUESTION
from tg_bridge.ports import Keyboard
from tg_bridge.prompts import (
    CallbackAction,
    build_permission,
    build_question,
    build_screen,
    build_stored,
    decode_callback,
    encode_keys,
    encode_launch,
    encode_screen,
    input_box_visible,
    keypad,
)
from tg_bridge.richtext import MESSAGE_LIMIT, utf16_len
from tg_bridge.state import StoredQuestion

PANE = "w2:p7"


def pressed_keys(keyboard: Keyboard) -> list[list[str | None]]:
    """Подписи кнопок, заменённые на то, что они нажимают: клавиши через запятую или `screen`."""
    rows: list[list[str | None]] = []
    for row in keyboard:
        decoded = [decode_callback(button.data) for button in row]
        rows.append(
            [
                None
                if action is None
                else ",".join(action.keys)
                if action.kind == "keys"
                else action.kind
                for action in decoded
            ]
        )
    return rows


@pytest.mark.parametrize(
    ("tool_name", "tool_input", "expected_kind"),
    [
        pytest.param("AskUserQuestion", COLOR_QUESTION, "question", id="question"),
        pytest.param("ExitPlanMode", {"plan": "# План\n\n1. Сделать"}, "plan", id="plan"),
        pytest.param(
            "Write", {"file_path": "/x/note.txt", "content": "hi"}, "permission", id="permission"
        ),
    ],
)
def test_build_stored_dispatches_by_tool_name(
    tool_name: str, tool_input: dict[str, Any], expected_kind: str
) -> None:
    message = build_stored(
        pane_id=PANE, question=StoredQuestion(tool_name=tool_name, tool_input=tool_input)
    )

    assert message.kind == expected_kind


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(
            encode_keys(pane_id=PANE, keys=["1"]),
            CallbackAction(kind="keys", pane_id=PANE, keys=["1"]),
            id="single_key",
        ),
        pytest.param(
            encode_keys(pane_id=PANE, keys=["down", "enter"]),
            CallbackAction(kind="keys", pane_id=PANE, keys=["down", "enter"]),
            id="key_sequence",
        ),
        pytest.param(
            encode_screen(pane_id=PANE),
            CallbackAction(kind="screen", pane_id=PANE),
            id="screen",
        ),
        pytest.param(
            encode_launch(thread_id=123), CallbackAction(kind="launch", thread_id=123), id="launch"
        ),
    ],
)
def test_callback_roundtrip(data: str, expected: CallbackAction) -> None:
    assert decode_callback(data) == expected


def test_callback_data_fits_64_bytes() -> None:
    data = encode_keys(pane_id="w12:p34", keys=["escape", "escape", "escape", "escape"])

    assert len(data.encode("utf-8")) <= 64


def test_encode_rejects_data_over_64_bytes() -> None:
    with pytest.raises(ValueError):
        encode_keys(pane_id="w12:p34", keys=["escape"] * 10)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param("", id="empty"),
        pytest.param("q|1|2", id="unknown_kind"),
        pytest.param("k|w2:p7|", id="no_keys"),
        pytest.param("k||enter", id="no_pane"),
        pytest.param("l|abc", id="launch_not_number"),
        pytest.param("s|", id="screen_no_pane"),
    ],
)
def test_decode_garbage_returns_none(data: str) -> None:
    assert decode_callback(data) is None


def test_single_question_has_button_per_option() -> None:
    message = build_question(pane_id=PANE, tool_input=COLOR_QUESTION)

    assert message.kind == "question"
    assert message.option_count == 3
    assert [[button.text for button in row] for row in message.keyboard] == [
        ["Red"],
        ["Green"],
        ["Blue"],
    ]
    assert pressed_keys(message.keyboard) == [["1"], ["2"], ["3"]]
    actions = [decode_callback(button.data) for row in message.keyboard for button in row]
    assert all(action is not None and action.pane_id == PANE for action in actions)
    lines = message.rich.text.splitlines()
    assert lines[0] == "Which color?"
    assert "1. Red — Red" in lines
    assert "3. Blue — Blue" in lines
    assert lines[-1] == "Или ответь текстом"


def test_multi_question_uses_keypad() -> None:
    second = {**COLOR_QUESTION["questions"][0], "question": "Which size?"}
    tool_input = {"questions": [COLOR_QUESTION["questions"][0], second]}

    message = build_question(pane_id=PANE, tool_input=tool_input)

    assert message.kind == "multi"
    assert message.keyboard == keypad(pane_id=PANE)
    assert "Which color?" in message.rich.text
    assert "Which size?" in message.rich.text
    assert message.rich.text.count("1. Red") == 2


def test_multiselect_uses_keypad() -> None:
    question = {**COLOR_QUESTION["questions"][0], "multiSelect": True}

    message = build_question(pane_id=PANE, tool_input={"questions": [question]})

    assert message.kind == "multi"
    assert message.keyboard == keypad(pane_id=PANE)


def test_keypad_layout() -> None:
    keyboard = keypad(pane_id=PANE)

    assert [[button.text for button in row] for row in keyboard] == [
        ["1", "2", "3", "4"],
        ["↑", "↓", "Tab"],
        ["Enter", "Esc", "Экран"],
    ]
    assert pressed_keys(keyboard) == [
        ["1", "2", "3", "4"],
        ["up", "down", "tab"],
        ["enter", "escape", "screen"],
    ]


def test_long_option_label_is_truncated() -> None:
    question = {
        **COLOR_QUESTION["questions"][0],
        "options": [{"label": "ж" * 100, "description": ""}, {"label": "B", "description": ""}],
    }

    message = build_question(pane_id=PANE, tool_input={"questions": [question]})

    first = message.keyboard[0][0].text
    assert len(first) == 40
    assert first.startswith("жжж")


@pytest.mark.parametrize(
    ("tool_name", "tool_input", "expected"),
    [
        pytest.param(
            "Bash",
            {"command": "rm -rf build", "description": "Удалить сборку"},
            "rm -rf build",
            id="bash_command",
        ),
        pytest.param(
            "Write",
            {"file_path": "/path/note.txt", "content": "hello"},
            "/path/note.txt",
            id="write_path",
        ),
        pytest.param(
            "WebFetch",
            {"url": "https://example.com", "prompt": "x" * 3000},
            '"url": "https://example.com"',
            id="other_tool_json",
        ),
    ],
)
def test_permission_shows_essentials(
    tool_name: str, tool_input: dict[str, Any], expected: str
) -> None:
    message = build_permission(pane_id=PANE, tool_name=tool_name, tool_input=tool_input)

    assert message.kind == "permission"
    assert message.rich.text.startswith(f"Разрешить {tool_name}?")
    assert expected in message.rich.text
    assert "hello" not in message.rich.text
    assert len(message.rich.text) < 1100
    assert [button.text for button in message.keyboard[0]] == ["Да", "Нет"]
    assert pressed_keys(message.keyboard)[0] == ["1", "escape"]
    assert message.keyboard[1:] == keypad(pane_id=PANE)


def test_bash_command_is_preformatted() -> None:
    message = build_permission(
        pane_id=PANE, tool_name="Bash", tool_input={"command": "ls -la", "description": "x"}
    )

    [entity] = [entity for entity in message.rich.entities if entity.type == "pre"]
    start = message.rich.text.index("ls -la")
    assert (entity.offset, entity.length) == (start, len("ls -la"))


def test_plan_is_rendered_with_keypad() -> None:
    message = build_stored(
        pane_id=PANE,
        question=StoredQuestion(
            tool_name="ExitPlanMode", tool_input={"plan": "# План\n\n- **шаг** один"}
        ),
    )

    assert message.rich.text == "План\n\n• шаг один"
    assert {entity.type for entity in message.rich.entities} == {"bold"}
    assert message.keyboard == keypad(pane_id=PANE)


def test_long_screen_keeps_tail_in_one_message() -> None:
    screen = "\n".join(f"строка {number} " + "ж" * 100 for number in range(100))

    message = build_screen(pane_id=PANE, screen=screen)

    assert message.kind == "screen"
    assert utf16_len(message.rich.text) < MESSAGE_LIMIT
    assert screen.endswith(message.rich.text)
    assert message.rich.text.startswith("строка ")
    assert [entity.type for entity in message.rich.entities] == ["pre"]
    assert message.keyboard == keypad(pane_id=PANE)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param("k|w2:p7|rm -rf", id="shell_text"),
        pytest.param("k|w2:p7|1|2", id="extra_separator"),
        pytest.param("k|w2:p7|-x", id="dash_token"),
    ],
)
def test_decode_rejects_unknown_keys(data: str) -> None:
    assert decode_callback(data) is None


def test_encode_rejects_unknown_key() -> None:
    with pytest.raises(ValueError):
        encode_keys(pane_id=PANE, keys=["enter", "rm -rf"])


def test_keypad_fits_rex_block_id() -> None:
    pane_id = "block:01a221ce-f9c9-7daf-adff-68270bfeae91"

    keyboard = keypad(pane_id=pane_id)

    actions = [decode_callback(button.data) for row in keyboard for button in row]
    assert all(action is not None and action.pane_id == pane_id for action in actions)
    assert all(len(button.data.encode("utf-8")) <= 64 for row in keyboard for button in row)


@pytest.mark.parametrize(
    ("screen", "expected"),
    [
        pytest.param(screens.SCREEN_IDLE, True, id="idle"),
        pytest.param(screens.SCREEN_TYPED, True, id="multiline_draft"),
        pytest.param(screens.SCREEN_WORKING, True, id="working"),
        pytest.param(screens.SCREEN_NARROW_IDLE, True, id="narrow_terminal"),
        pytest.param(screens.SCREEN_SWITCH_MODEL, False, id="switch_model_dialog"),
        pytest.param(screens.SCREEN_MODEL_PICKER, False, id="model_picker"),
        pytest.param(screens.SCREEN_STATUS_PANEL, False, id="status_panel"),
        pytest.param(screens.SCREEN_RESUME_PICKER, False, id="resume_picker"),
        pytest.param(screens.SCREEN_EFFORT_PANEL, False, id="effort_panel"),
        pytest.param(screens.SCREEN_TRUST_DIALOG, False, id="trust_dialog"),
        pytest.param("", False, id="empty"),
    ],
)
def test_input_box_visible(screen: str, expected: bool) -> None:
    assert input_box_visible(screen) is expected
