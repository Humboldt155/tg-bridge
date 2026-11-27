import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Protocol

from tg_bridge.events import HookRequest, SendFileRequest, parse_request

logger = logging.getLogger(__name__)

DEFAULT_LINE_LIMIT = 16 * 1024 * 1024
INTERNAL_ERROR = "внутренняя ошибка моста"


class SocketHandlers(Protocol):
    async def on_hook(self, request: HookRequest) -> None: ...

    async def on_send_file(self, request: SendFileRequest) -> str | None:
        """None — успех, строка — текст ошибки для клиента."""
        ...


async def _reply(*, writer: asyncio.StreamWriter, payload: dict[str, object]) -> None:
    writer.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
    await writer.drain()


async def _handle_connection(
    *, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, handlers: SocketHandlers
) -> None:
    # Любая ошибка одного соединения не должна ронять сервер: клиентов много, мост один.
    try:
        line = await reader.readline()
        if not line.strip():
            return
        request = parse_request(line)
        if isinstance(request, HookRequest):
            await handlers.on_hook(request)
            return
        try:
            error = await handlers.on_send_file(request)
        except Exception:
            logger.exception("Ошибка обработчика send_file")
            await _reply(writer=writer, payload={"ok": False, "error": INTERNAL_ERROR})
            return
        if error is None:
            await _reply(writer=writer, payload={"ok": True})
        else:
            await _reply(writer=writer, payload={"ok": False, "error": error})
    except Exception:
        logger.exception("Не удалось обработать запрос к мосту")
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            logger.debug("Соединение закрыто с ошибкой", exc_info=True)


async def serve(
    *, path: Path, handlers: SocketHandlers, line_limit: int = DEFAULT_LINE_LIMIT
) -> asyncio.Server:
    """Каталог сокета должен существовать: его создаёт systemd (RuntimeDirectory) или `run()`.
    Старый файл сокета при старте убирает сам asyncio (`start_unix_server`); наш код файлов
    не удаляет.

    Строка длиннее `line_limit` — ошибка соединения: она пишется в журнал, ответа нет.
    """

    async def on_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _handle_connection(reader=reader, writer=writer, handlers=handlers)

    # umask закрывает окно между bind и chmod, когда сокет мог быть доступен другим.
    previous_umask = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(on_connect, path=str(path), limit=line_limit)
    finally:
        os.umask(previous_umask)
    path.chmod(0o600)
    return server
