import asyncio
import inspect
import json
import stat
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from tg_bridge.events import HookRequest, SendFileRequest
from tg_bridge.socket_server import serve


LINE_LIMIT = 1024


class RecordingHandlers:
    def __init__(self) -> None:
        self.hooks: list[HookRequest] = []
        self.files: list[SendFileRequest] = []
        self.hook_arrived = asyncio.Event()
        self.send_file_error: str | None = None
        self.fail_send_file = False

    async def on_hook(self, request: HookRequest) -> None:
        self.hooks.append(request)
        self.hook_arrived.set()

    async def on_send_file(self, request: SendFileRequest) -> str | None:
        if self.fail_send_file:
            raise RuntimeError("сбой обработчика")
        self.files.append(request)
        return self.send_file_error


@pytest.fixture
def socket_path() -> Path:
    # Путь unix-сокета ограничен ~100 байтами, tmp_path может не влезть.
    return Path(tempfile.mkdtemp(dir="/tmp")) / "bridge.sock"


@pytest.fixture
def handlers() -> RecordingHandlers:
    return RecordingHandlers()


@pytest.fixture
async def server(socket_path: Path, handlers: RecordingHandlers) -> AsyncIterator[asyncio.Server]:
    server = await serve(path=socket_path, handlers=handlers, line_limit=LINE_LIMIT)
    yield server
    server.close()
    await server.wait_closed()


async def _exchange(path: Path, payload: bytes, *, expect_reply: bool) -> bytes:
    reader, writer = await asyncio.open_unix_connection(path=str(path))
    writer.write(payload)
    await writer.drain()
    reply = await asyncio.wait_for(reader.readline(), timeout=5) if expect_reply else b""
    writer.close()
    await writer.wait_closed()
    return reply


async def test_dispatches_hook_and_send_file(
    server: asyncio.Server, socket_path: Path, handlers: RecordingHandlers
) -> None:
    hook = {"type": "hook", "pane_id": "w2:p7", "event": {"hook_event_name": "Stop"}}
    send = {"type": "send_file", "pane_id": "w2:p7", "path": "/tmp/a.png", "caption": "вот"}

    hook_reply = await _exchange(socket_path, json.dumps(hook).encode() + b"\n", expect_reply=False)
    send_reply = await _exchange(socket_path, json.dumps(send).encode() + b"\n", expect_reply=True)
    await asyncio.wait_for(handlers.hook_arrived.wait(), timeout=5)

    assert hook_reply == b""
    assert handlers.hooks[0].pane_id == "w2:p7"
    assert handlers.hooks[0].event == {"hook_event_name": "Stop"}
    assert handlers.files[0].path == "/tmp/a.png"
    assert json.loads(send_reply) == {"ok": True}


async def test_send_file_returns_handler_error_text(
    server: asyncio.Server, socket_path: Path, handlers: RecordingHandlers
) -> None:
    handlers.send_file_error = "сессия не зарегистрирована в мосте"
    send = {"type": "send_file", "pane_id": "w2:p7", "path": "/tmp/a.png"}

    reply = await _exchange(socket_path, json.dumps(send).encode() + b"\n", expect_reply=True)

    assert json.loads(reply) == {"ok": False, "error": "сессия не зарегистрирована в мосте"}


async def test_send_file_handler_crash_returns_internal_error(
    server: asyncio.Server, socket_path: Path, handlers: RecordingHandlers
) -> None:
    handlers.fail_send_file = True
    send = {"type": "send_file", "pane_id": "w2:p7", "path": "/tmp/a.png"}

    reply = await _exchange(socket_path, json.dumps(send).encode() + b"\n", expect_reply=True)

    assert json.loads(reply) == {"ok": False, "error": "внутренняя ошибка моста"}


@pytest.mark.parametrize(
    "garbage",
    [
        pytest.param("это не json\n".encode(), id="not_json"),
        pytest.param(b'{"type": "reboot", "pane_id": "p"}\n', id="unknown_type"),
        pytest.param(b"\xff\xfe\n", id="invalid_utf8"),
    ],
)
async def test_bad_json_does_not_stop_server(
    server: asyncio.Server, socket_path: Path, handlers: RecordingHandlers, garbage: bytes
) -> None:
    await _exchange(socket_path, garbage, expect_reply=False)
    send = {"type": "send_file", "pane_id": "p", "path": "/tmp/a.png"}

    reply = await _exchange(socket_path, json.dumps(send).encode() + b"\n", expect_reply=True)

    assert json.loads(reply) == {"ok": True}


async def test_hook_handler_crash_does_not_stop_server(
    server: asyncio.Server, socket_path: Path, handlers: RecordingHandlers
) -> None:
    async def broken_on_hook(request: HookRequest) -> None:
        raise KeyError("session_id")

    handlers.on_hook = broken_on_hook  # type: ignore[method-assign]
    hook = {"type": "hook", "pane_id": "p", "event": {}}
    await _exchange(socket_path, json.dumps(hook).encode() + b"\n", expect_reply=False)
    send = {"type": "send_file", "pane_id": "p", "path": "/tmp/a.png"}

    reply = await _exchange(socket_path, json.dumps(send).encode() + b"\n", expect_reply=True)

    assert json.loads(reply) == {"ok": True}


async def test_socket_mode_is_600(server: asyncio.Server, socket_path: Path) -> None:
    assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600


async def test_line_over_limit_gets_no_reply_and_server_survives(
    server: asyncio.Server, socket_path: Path, handlers: RecordingHandlers
) -> None:
    too_long = {"type": "send_file", "pane_id": "p", "path": "/tmp/" + "a" * (LINE_LIMIT * 4)}

    reply = await _exchange(socket_path, json.dumps(too_long).encode() + b"\n", expect_reply=True)
    ok = {"type": "send_file", "pane_id": "p", "path": "/tmp/a.png"}
    next_reply = await _exchange(socket_path, json.dumps(ok).encode() + b"\n", expect_reply=True)

    assert reply == b""
    assert [request.path for request in handlers.files] == ["/tmp/a.png"]
    assert json.loads(next_reply) == {"ok": True}


def test_default_line_limit_is_16_mb() -> None:
    assert inspect.signature(serve).parameters["line_limit"].default == 16 * 1024 * 1024
