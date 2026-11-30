"""Тонкий клиент Telegram Bot API на httpx и разбор входящих обновлений."""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from tg_bridge.ports import (
    Button,
    IncomingCallback,
    IncomingMessage,
    Keyboard,
    TopicMissing,
    TopicRenamed,
)
from tg_bridge.richtext import RichText

logger = logging.getLogger(__name__)

API_ROOT = "https://api.telegram.org"
SEND_LIMIT = 20
SEND_WINDOW_SECONDS = 60.0
NETWORK_ATTEMPTS = 5
# Запас к таймауту длинного опроса: HTTP-запрос не должен оборваться раньше ответа Telegram.
LONG_POLL_HTTP_MARGIN = 10
MAX_RATE_LIMIT_RETRIES = 5
ALLOWED_UPDATES = ["message", "callback_query"]
UNSUPPORTED_KINDS = ("video", "audio", "video_note", "sticker", "animation")


class TelegramError(Exception):
    """Ошибка Bot API или сети. В тексте нет URL: он содержит токен бота."""

    def __init__(
        self,
        message: str,
        *,
        error_code: int | None = None,
        description: str | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.description = description
        self.retry_after = retry_after


class TelegramClient:
    def __init__(
        self,
        *,
        token: str,
        chat_id: int,
        http: httpx.AsyncClient,
        now: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._token = token
        self._chat_id = chat_id
        self._http = http
        self._now = now
        self._sleep = sleep
        self._sent_at: deque[float] = deque()
        # Логи httpx и httpcore печатают полный URL запроса, а в нём токен бота.
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)

    async def send_text(
        self,
        *,
        thread_id: int | None,
        rich: RichText,
        silent: bool = False,
        keyboard: Keyboard | None = None,
        reply_to: int | None = None,
    ) -> int:
        payload: dict[str, Any] = {"chat_id": self._chat_id, "text": rich.text}
        if rich.entities:
            payload["entities"] = [
                entity.model_dump(exclude_none=True) for entity in rich.entities
            ]
        self._add_common(payload, thread_id=thread_id, silent=silent)
        if keyboard is not None:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [_button_payload(button) for button in row] for row in keyboard
                ]
            }
        if reply_to is not None:
            # Без этого флага ответ на удалённое сообщение Telegram отвергает целиком.
            payload["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": True,
            }

        await self._wait_for_send_slot()
        try:
            result = await self._call("sendMessage", payload)
        except TelegramError as error:
            if "entities" not in payload or error.error_code != 400 or _is_topic_missing(error):
                raise self._send_error(error) from None
            # Любой 400 с разметкой может быть из-за неё (смещения, неизвестный язык, лишняя
            # сущность): текст важнее форматирования, повторяем без разметки.
            del payload["entities"]
            try:
                result = await self._call("sendMessage", payload)
            except TelegramError as retry_error:
                raise self._send_error(retry_error) from None
        return int(result["message_id"])

    async def send_document(
        self,
        *,
        thread_id: int | None,
        filename: str,
        content: bytes,
        caption: str | None = None,
        silent: bool = False,
    ) -> int:
        payload: dict[str, Any] = {"chat_id": self._chat_id}
        if caption is not None:
            payload["caption"] = caption
        self._add_common(payload, thread_id=thread_id, silent=silent)
        # В multipart значения полей — строки.
        fields = {
            key: ("true" if value is True else str(value))
            for key, value in payload.items()
        }

        await self._wait_for_send_slot()
        try:
            result = await self._call(
                "sendDocument", fields, files={"document": (filename, content)}
            )
        except TelegramError as error:
            raise self._send_error(error) from None
        return int(result["message_id"])

    async def create_topic(self, *, name: str) -> int:
        result = await self._call(
            "createForumTopic", {"chat_id": self._chat_id, "name": name}
        )
        return int(result["message_thread_id"])

    async def set_reaction(self, *, message_id: int, emoji: str) -> None:
        await self._call_quietly(
            "setMessageReaction",
            {
                "chat_id": self._chat_id,
                "message_id": message_id,
                "reaction": [{"type": "emoji", "emoji": emoji}],
            },
        )

    async def send_typing(self, *, thread_id: int | None) -> None:
        payload: dict[str, Any] = {"chat_id": self._chat_id, "action": "typing"}
        self._add_common(payload, thread_id=thread_id, silent=False)
        await self._call_quietly("sendChatAction", payload)

    async def clear_keyboard(self, *, message_id: int) -> None:
        await self._call_quietly(
            "editMessageReplyMarkup",
            {
                "chat_id": self._chat_id,
                "message_id": message_id,
                "reply_markup": {"inline_keyboard": []},
            },
        )

    async def edit_text(
        self, *, message_id: int, rich: RichText, keyboard: Keyboard | None
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": self._chat_id,
            "message_id": message_id,
            "text": rich.text,
            "reply_markup": {
                "inline_keyboard": [
                    [_button_payload(button) for button in row] for row in keyboard or []
                ]
            },
        }
        if rich.entities:
            payload["entities"] = [
                entity.model_dump(exclude_none=True) for entity in rich.entities
            ]
        try:
            await self._call("editMessageText", payload)
        except TelegramError as error:
            # Тот же текст и те же кнопки Telegram править отказывается: это не сбой.
            if "message is not modified" not in (error.description or ""):
                logger.warning("Telegram editMessageText не выполнен: %s", error)

    async def set_commands(self, *, commands: Sequence[tuple[str, str]]) -> None:
        """Меню бота в группе моста: пары «команда без слэша — описание»."""
        await self._call_quietly(
            "setMyCommands",
            {
                "commands": [
                    {"command": command, "description": description}
                    for command, description in commands
                ],
                # Область одной группы: меню других чатов бота не трогаем.
                "scope": {"type": "chat", "chat_id": self._chat_id},
            },
        )

    async def answer_callback(self, *, callback_id: str, text: str | None = None) -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text is not None:
            payload["text"] = text
        await self._call_quietly("answerCallbackQuery", payload)

    async def download_file(self, *, file_id: str, dest: Path) -> Path:
        info = await self._call("getFile", {"file_id": file_id})
        file_path = info.get("file_path") if isinstance(info, dict) else None
        if not file_path:
            raise TelegramError("download_file: в ответе getFile нет file_path")
        url = f"{API_ROOT}/file/bot{self._token}/{file_path}"
        response = await self._request(name="download_file", send=lambda: self._http.get(url))
        if response.status_code != 200:
            raise TelegramError(
                f"download_file: HTTP {response.status_code}",
                error_code=response.status_code,
            )
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(response.content)
        return dest

    async def get_updates(
        self, *, offset: int | None, timeout: int = 50
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ALLOWED_UPDATES,
        }
        if offset is not None:
            payload["offset"] = offset
        result = await self._call(
            "getUpdates", payload, http_timeout=timeout + LONG_POLL_HTTP_MARGIN
        )
        return list(result)

    def _add_common(
        self, payload: dict[str, Any], *, thread_id: int | None, silent: bool
    ) -> None:
        if thread_id is not None:
            payload["message_thread_id"] = thread_id
        if silent:
            payload["disable_notification"] = True

    def _send_error(self, error: TelegramError) -> Exception:
        if _is_topic_missing(error):
            return TopicMissing(error.description)
        return error

    async def _wait_for_send_slot(self) -> None:
        """Скользящее окно: не больше SEND_LIMIT отправок за SEND_WINDOW_SECONDS."""
        while True:
            current = self._now()
            while self._sent_at and current - self._sent_at[0] >= SEND_WINDOW_SECONDS:
                self._sent_at.popleft()
            if len(self._sent_at) < SEND_LIMIT:
                self._sent_at.append(current)
                return
            await self._sleep(self._sent_at[0] + SEND_WINDOW_SECONDS - current)

    async def _request(
        self, *, name: str, send: Callable[[], Awaitable[httpx.Response]]
    ) -> httpx.Response:
        """Выполняет запрос с повторами при сетевых ошибках: паузы 1, 2, 4, 8 с."""
        for attempt in range(NETWORK_ATTEMPTS):
            try:
                return await send()
            except httpx.HTTPError as error:
                # Текст исключения httpx содержит URL с токеном, поэтому берём только тип.
                last_error = type(error).__name__
                if attempt < NETWORK_ATTEMPTS - 1:
                    await self._sleep(2**attempt)
        raise TelegramError(
            f"{name}: сетевая ошибка ({last_error}) после {NETWORK_ATTEMPTS} попыток"
        ) from None

    async def _call(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        files: dict[str, tuple[str, bytes]] | None = None,
        http_timeout: float | None = None,
    ) -> Any:
        url = f"{API_ROOT}/bot{self._token}/{method}"
        extra: dict[str, Any] = {} if http_timeout is None else {"timeout": http_timeout}

        def send() -> Awaitable[httpx.Response]:
            if files is None:
                return self._http.post(url, json=payload, **extra)
            return self._http.post(url, data=payload, files=files, **extra)

        for _ in range(MAX_RATE_LIMIT_RETRIES + 1):
            response = await self._request(name=method, send=send)
            try:
                body = response.json()
            except ValueError:
                raise TelegramError(
                    f"{method}: ответ не JSON (HTTP {response.status_code})",
                    error_code=response.status_code,
                ) from None
            if body.get("ok"):
                return body["result"]
            error = TelegramError(
                f"{method}: {body.get('error_code')} {body.get('description')}",
                error_code=body.get("error_code"),
                description=body.get("description"),
                retry_after=(body.get("parameters") or {}).get("retry_after"),
            )
            if error.error_code != 429 or error.retry_after is None:
                raise error
            await self._sleep(error.retry_after)
        raise error

    async def _call_quietly(self, method: str, payload: dict[str, Any]) -> None:
        """Вспомогательные вызовы: сбой пишем в журнал и не пробрасываем."""
        try:
            await self._call(method, payload)
        except TelegramError as error:
            logger.warning("Telegram %s не выполнен: %s", method, error)


def _button_payload(button: Button) -> dict[str, str]:
    return {"text": button.text, "callback_data": button.data}


def _is_topic_missing(error: TelegramError) -> bool:
    description = error.description or ""
    return "message thread not found" in description or "TOPIC_DELETED" in description


def _thread_of(message: dict[str, Any]) -> int | None:
    # Ответ в главной теме несёт message_thread_id без is_topic_message: это не тема.
    if message.get("is_topic_message"):
        return message.get("message_thread_id")
    return None


def parse_update(
    raw: dict[str, Any],
) -> IncomingMessage | IncomingCallback | TopicRenamed | None:
    """None — обновление мосту не нужно (правка сообщения, служебное событие)."""
    if "callback_query" in raw:
        return _parse_callback(raw["callback_query"])
    if "message" in raw:
        return _parse_message(raw["message"])
    return None


def _parse_topic_edit(message: dict[str, Any]) -> TopicRenamed | None:
    # Поля name нет, если сменили только значок. Без номера темы переименовали главную.
    # Номер берём без проверки is_topic_message: служебное сообщение не бывает ответом.
    name = message["forum_topic_edited"].get("name")
    thread_id = message.get("message_thread_id")
    if not name or thread_id is None:
        return None
    return TopicRenamed(
        chat_id=message["chat"]["id"],
        user_id=message["from"]["id"],
        thread_id=thread_id,
        name=name,
    )


def _parse_callback(query: dict[str, Any]) -> IncomingCallback | None:
    message = query.get("message")
    if not message or "data" not in query or "from" not in query:
        return None
    return IncomingCallback(
        callback_id=query["id"],
        chat_id=message["chat"]["id"],
        user_id=query["from"]["id"],
        message_id=message["message_id"],
        thread_id=_thread_of(message),
        data=query["data"],
    )


def _parse_message(message: dict[str, Any]) -> IncomingMessage | TopicRenamed | None:
    if "from" not in message:
        return None
    if "forum_topic_edited" in message:
        return _parse_topic_edit(message)
    photos = message.get("photo")
    voice = message.get("voice")
    document = message.get("document")
    text = message.get("text") or message.get("caption")
    unsupported = any(key in message for key in UNSUPPORTED_KINDS)
    if not (text or photos or voice or document or unsupported):
        return None
    largest = (
        max(photos, key=lambda size: size["width"] * size["height"]) if photos else None
    )
    return IncomingMessage(
        message_id=message["message_id"],
        chat_id=message["chat"]["id"],
        user_id=message["from"]["id"],
        thread_id=_thread_of(message),
        date=datetime.fromtimestamp(message["date"], tz=UTC) if "date" in message else None,
        text=text,
        voice_file_id=voice["file_id"] if voice else None,
        photo_file_id=largest["file_id"] if largest else None,
        document_file_id=document["file_id"] if document else None,
        document_name=document.get("file_name") if document else None,
        unsupported=unsupported,
    )
