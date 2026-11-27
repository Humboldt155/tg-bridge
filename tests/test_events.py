import json
from typing import Any

import pytest

from tg_bridge.events import (
    HookEvent,
    HookRequest,
    SendFileRequest,
    parse_hook_event,
    parse_request,
)

COMMON: dict[str, Any] = {
    "session_id": "sess-1",
    "transcript_path": "/home/u/.claude/projects/x/sess-1.jsonl",
    "cwd": "/home/u/Workspace/demo",
}

QUESTION_INPUT: dict[str, Any] = {
    "questions": [
        {
            "question": "Какой вариант?",
            "header": "Вариант",
            "multiSelect": False,
            "options": [
                {"label": "A", "description": "первый"},
                {"label": "B", "description": "второй"},
            ],
        }
    ]
}


def test_stop_counts_only_running_background_tasks() -> None:
    raw = {
        **COMMON,
        "hook_event_name": "Stop",
        "last_assistant_message": "Готово",
        "background_tasks": [
            {"id": "b1", "type": "bash", "status": "running", "description": "d", "command": "sleep 60"},
            {"id": "b2", "type": "bash", "status": "completed", "description": "d", "command": "ls"},
        ],
    }

    event = parse_hook_event(pane_id="p1", raw=raw)

    assert event is not None
    assert event.name == "Stop"
    assert event.pane_id == "p1"
    assert event.last_assistant_message == "Готово"
    assert event.running_background_tasks == 1


def test_pre_tool_use_keeps_question_options() -> None:
    raw = {
        **COMMON,
        "hook_event_name": "PreToolUse",
        "tool_name": "AskUserQuestion",
        "tool_input": QUESTION_INPUT,
    }

    event = parse_hook_event(pane_id="p1", raw=raw)

    assert event is not None
    assert event.tool_name == "AskUserQuestion"
    assert event.tool_input is not None
    assert event.tool_input["questions"][0]["options"][1]["label"] == "B"


@pytest.mark.parametrize(
    ("extra", "field", "expected"),
    [
        pytest.param(
            {"hook_event_name": "SessionEnd", "reason": "clear"}, "reason", "clear", id="session_end_reason"
        ),
        pytest.param(
            {"hook_event_name": "SessionStart", "source": "resume"}, "source", "resume", id="session_start_source"
        ),
        pytest.param(
            {"hook_event_name": "UserPromptSubmit", "prompt": "привет"}, "prompt", "привет", id="user_prompt"
        ),
    ],
)
def test_parse_hook_event_specific_fields(extra: dict[str, Any], field: str, expected: str) -> None:
    event = parse_hook_event(pane_id="p1", raw={**COMMON, **extra})

    assert isinstance(event, HookEvent)
    assert getattr(event, field) == expected
    assert event.running_background_tasks == 0
    assert str(event.cwd) == "/home/u/Workspace/demo"


def test_parse_hook_event_ignores_foreign_event_name() -> None:
    raw = {**COMMON, "hook_event_name": "Notification"}

    assert parse_hook_event(pane_id="p1", raw=raw) is None


def test_parse_request_hook() -> None:
    line = json.dumps(
        {"type": "hook", "pane_id": "p1", "event": {**COMMON, "hook_event_name": "Stop"}}
    ).encode()

    request = parse_request(line)

    assert isinstance(request, HookRequest)
    assert request.pane_id == "p1"


def test_parse_request_send_file() -> None:
    line = '{"type": "send_file", "pane_id": "p1", "path": "/tmp/a.png", "caption": "вот"}\n'.encode()

    request = parse_request(line)

    assert isinstance(request, SendFileRequest)
    assert request.path == "/tmp/a.png"
    assert request.caption == "вот"


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(b'{"type": "reboot", "pane_id": "p1"}', id="unknown_type"),
        pytest.param(b"not json", id="not_json"),
        pytest.param(b'{"type": "send_file", "pane_id": "p1"}', id="missing_path"),
    ],
)
def test_parse_request_rejects_unknown_type(line: bytes) -> None:
    with pytest.raises(ValueError):
        parse_request(line)


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(b'{"pane_id": "p1", "event": {}}', id="hook_without_type"),
        pytest.param(b'{"pane_id": "p1", "path": "/tmp/a.png"}', id="send_file_without_type"),
    ],
)
def test_parse_request_requires_type(line: bytes) -> None:
    with pytest.raises(ValueError):
        parse_request(line)
