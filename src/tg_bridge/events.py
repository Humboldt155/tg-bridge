import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, TypeAdapter, ValidationError

HOOK_EVENT_NAMES = (
    "SessionStart",
    "SessionEnd",
    "UserPromptSubmit",
    "Stop",
    "PreToolUse",
    "PostToolUse",
    "PermissionRequest",
)


class HookEvent(BaseModel):
    name: str
    pane_id: str
    session_id: str
    cwd: Path
    source: str | None = None
    reason: str | None = None
    prompt: str | None = None
    last_assistant_message: str | None = None
    running_background_tasks: int = 0
    tool_name: str | None = None
    tool_input: dict[str, Any] | None = None


class HookRequest(BaseModel):
    type: Literal["hook"]
    pane_id: str
    event: dict[str, Any]


class SendFileRequest(BaseModel):
    type: Literal["send_file"]
    pane_id: str
    path: str
    caption: str | None = None


def parse_hook_event(*, pane_id: str, raw: dict[str, Any]) -> HookEvent | None:
    name = raw.get("hook_event_name")
    if name not in HOOK_EVENT_NAMES:
        return None
    tasks = raw.get("background_tasks") or []
    return HookEvent(
        name=name,
        pane_id=pane_id,
        session_id=raw["session_id"],
        cwd=Path(raw["cwd"]),
        source=raw.get("source"),
        reason=raw.get("reason"),
        prompt=raw.get("prompt"),
        last_assistant_message=raw.get("last_assistant_message"),
        running_background_tasks=sum(
            1 for task in tasks if isinstance(task, dict) and task.get("status") == "running"
        ),
        tool_name=raw.get("tool_name"),
        tool_input=raw.get("tool_input"),
    )


_request_adapter: TypeAdapter[HookRequest | SendFileRequest] = TypeAdapter(
    HookRequest | SendFileRequest
)


def parse_request(line: bytes) -> HookRequest | SendFileRequest:
    try:
        return _request_adapter.validate_python(json.loads(line))
    except (json.JSONDecodeError, UnicodeDecodeError, ValidationError) as error:
        raise ValueError(f"Неверный запрос к мосту: {error}") from error
