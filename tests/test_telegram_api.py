import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.conftest import FakeBotApi, FakeClock
from tg_bridge.ports import (
    Button,
    IncomingCallback,
    IncomingMessage,
    Keyboard,
    TopicMissing,
    TopicRenamed,
)
from tg_bridge.richtext import Entity, RichText, monospace
from tg_bridge.telegram_api import TelegramClient, TelegramError, parse_update

CHAT_ID = -1001234567890


def make_client(*, bot_api: FakeBotApi, clock: FakeClock) -> TelegramClient:
    return TelegramClient(
        token=FakeBotApi.TOKEN,
        chat_id=CHAT_ID,
        http=httpx.AsyncClient(transport=httpx.MockTransport(bot_api.handler)),
        now=clock.now,
        sleep=clock.sleep,
    )


def error_body(*, code: int, description: str, retry_after: int | None = None) -> tuple[int, dict[str, Any]]:
    body: dict[str, Any] = {"ok": False, "error_code": code, "description": description}
    if retry_after is not None:
        body["parameters"] = {"retry_after": retry_after}
    return code, body


RICH = RichText(
    text="привет код",
    entities=[
        Entity(type="bold", offset=0, length=6),
        Entity(type="pre", offset=7, length=3, language="python"),
        Entity(type="text_link", offset=0, length=3, url="https://example.com"),
    ],
)


async def test_send_text_passes_entities_and_thread(bot_api: FakeBotApi, clock: FakeClock) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    message_id = await client.send_text(thread_id=42, rich=RICH)

    assert message_id == 1
    (request,) = bot_api.calls("sendMessage")
    assert request.url.path == f"/bot{FakeBotApi.TOKEN}/sendMessage"
    body = bot_api.json_of(request)
    assert body["chat_id"] == CHAT_ID
    assert body["message_thread_id"] == 42
    assert body["text"] == RICH.text
    assert "parse_mode" not in body
    assert body["entities"] == [
        {"type": "bold", "offset": 0, "length": 6},
        {"type": "pre", "offset": 7, "length": 3, "language": "python"},
        {"type": "text_link", "offset": 0, "length": 3, "url": "https://example.com"},
    ]


async def test_send_text_in_main_topic_has_no_thread_field(bot_api: FakeBotApi, clock: FakeClock) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    await client.send_text(thread_id=None, rich=RichText(text="x"))

    body = bot_api.json_of(bot_api.calls("sendMessage")[0])
    assert "message_thread_id" not in body
    assert "disable_notification" not in body
    assert "reply_markup" not in body
    assert "reply_parameters" not in body


async def test_silent_sets_disable_notification(bot_api: FakeBotApi, clock: FakeClock) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    await client.send_text(thread_id=1, rich=RichText(text="x"), silent=True)

    assert bot_api.json_of(bot_api.calls("sendMessage")[0])["disable_notification"] is True


async def test_keyboard_and_reply_are_serialized(bot_api: FakeBotApi, clock: FakeClock) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    await client.send_text(
        thread_id=1,
        rich=RichText(text="x"),
        keyboard=[[Button(text="Да", data="y"), Button(text="Нет", data="n")]],
        reply_to=77,
    )

    body = bot_api.json_of(bot_api.calls("sendMessage")[0])
    assert body["reply_markup"] == {
        "inline_keyboard": [[{"text": "Да", "callback_data": "y"}, {"text": "Нет", "callback_data": "n"}]]
    }
    # Сообщение, на которое отвечаем, могли удалить: ответ всё равно должен дойти.
    assert body["reply_parameters"] == {"message_id": 77, "allow_sending_without_reply": True}


async def test_rate_limit_delays_21st_message(bot_api: FakeBotApi, clock: FakeClock) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    for _ in range(20):
        await client.send_text(thread_id=1, rich=RichText(text="x"))
    assert clock.sleeps == []

    await client.send_text(thread_id=1, rich=RichText(text="x"))

    assert sum(clock.sleeps) >= 60
    assert len(bot_api.calls("sendMessage")) == 21


async def test_rate_limit_is_shared_by_text_and_documents(bot_api: FakeBotApi, clock: FakeClock) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    for _ in range(10):
        await client.send_text(thread_id=1, rich=RichText(text="x"))
    for _ in range(10):
        await client.send_document(thread_id=1, filename="a.txt", content=b"a")
    assert clock.sleeps == []

    await client.send_text(thread_id=1, rich=RichText(text="x"))

    assert sum(clock.sleeps) >= 60


async def test_helper_methods_are_not_rate_limited(bot_api: FakeBotApi, clock: FakeClock) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    for _ in range(25):
        await client.set_reaction(message_id=1, emoji="👀")

    assert clock.sleeps == []


async def test_429_waits_retry_after_and_resends(bot_api: FakeBotApi, clock: FakeClock) -> None:
    bot_api.respond(
        "sendMessage",
        error_body(code=429, description="Too Many Requests: retry after 7", retry_after=7),
        (200, {"ok": True, "result": {"message_id": 55}}),
    )
    client = make_client(bot_api=bot_api, clock=clock)

    message_id = await client.send_text(thread_id=1, rich=RichText(text="x"))

    assert message_id == 55
    assert clock.sleeps == [7]
    assert len(bot_api.calls("sendMessage")) == 2


async def test_entity_parse_error_falls_back_to_plain(bot_api: FakeBotApi, clock: FakeClock) -> None:
    bot_api.respond(
        "sendMessage",
        error_body(code=400, description="Bad Request: can't parse entities: Can't find end of entity"),
        (200, {"ok": True, "result": {"message_id": 9}}),
    )
    client = make_client(bot_api=bot_api, clock=clock)

    message_id = await client.send_text(thread_id=1, rich=RICH)

    assert message_id == 9
    first, second = (bot_api.json_of(r) for r in bot_api.calls("sendMessage"))
    assert "entities" in first
    assert "entities" not in second
    assert second["text"] == first["text"] == RICH.text


async def test_any_400_with_entities_falls_back_to_plain(
    bot_api: FakeBotApi, clock: FakeClock
) -> None:
    bot_api.respond(
        "sendMessage",
        error_body(code=400, description="Bad Request: entity offset is out of range"),
        (200, {"ok": True, "result": {"message_id": 9}}),
    )
    client = make_client(bot_api=bot_api, clock=clock)

    assert await client.send_text(thread_id=1, rich=RICH) == 9

    first, second = (bot_api.json_of(r) for r in bot_api.calls("sendMessage"))
    assert "entities" in first
    assert "entities" not in second


async def test_400_without_entities_is_not_retried(bot_api: FakeBotApi, clock: FakeClock) -> None:
    bot_api.respond("sendMessage", error_body(code=400, description="Bad Request: text is empty"))
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TelegramError):
        await client.send_text(thread_id=1, rich=RichText(text="x"))

    assert len(bot_api.calls("sendMessage")) == 1


async def test_missing_topic_with_entities_is_not_retried(
    bot_api: FakeBotApi, clock: FakeClock
) -> None:
    bot_api.respond(
        "sendMessage", error_body(code=400, description="Bad Request: message thread not found")
    )
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TopicMissing):
        await client.send_text(thread_id=1, rich=RICH)

    assert len(bot_api.calls("sendMessage")) == 1


async def test_failed_plain_retry_raises_telegram_error(
    bot_api: FakeBotApi, clock: FakeClock
) -> None:
    bot_api.respond(
        "sendMessage",
        error_body(code=400, description="Bad Request: entity offset is out of range"),
        error_body(code=400, description="Bad Request: message is too long"),
    )
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TelegramError) as raised:
        await client.send_text(thread_id=1, rich=RICH)

    assert raised.value.description == "Bad Request: message is too long"
    assert len(bot_api.calls("sendMessage")) == 2


@pytest.mark.parametrize(
    "description",
    [
        pytest.param("Bad Request: message thread not found", id="thread_not_found"),
        pytest.param("Bad Request: TOPIC_DELETED", id="topic_deleted"),
    ],
)
async def test_missing_topic_raises(description: str, bot_api: FakeBotApi, clock: FakeClock) -> None:
    bot_api.respond("sendMessage", error_body(code=400, description=description))
    bot_api.respond("sendDocument", error_body(code=400, description=description))
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TopicMissing):
        await client.send_text(thread_id=5, rich=RichText(text="x"))
    with pytest.raises(TopicMissing):
        await client.send_document(thread_id=5, filename="a.txt", content=b"a")


async def test_unknown_api_error_raises_telegram_error(bot_api: FakeBotApi, clock: FakeClock) -> None:
    bot_api.respond("sendMessage", error_body(code=403, description="Forbidden: bot was kicked"))
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TelegramError) as raised:
        await client.send_text(thread_id=1, rich=RichText(text="x"))

    assert raised.value.error_code == 403
    assert raised.value.description == "Forbidden: bot was kicked"


async def test_network_error_retries_then_raises(bot_api: FakeBotApi, clock: FakeClock) -> None:
    bot_api.respond("sendMessage", httpx.ConnectError("boom"))
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TelegramError):
        await client.send_text(thread_id=1, rich=RichText(text="x"))

    assert len(bot_api.calls("sendMessage")) == 5
    assert clock.sleeps == [1, 2, 4, 8]


async def test_network_error_recovers_on_later_attempt(bot_api: FakeBotApi, clock: FakeClock) -> None:
    bot_api.respond(
        "sendMessage",
        httpx.ConnectError("boom"),
        httpx.ReadTimeout("slow"),
        (200, {"ok": True, "result": {"message_id": 3}}),
    )
    client = make_client(bot_api=bot_api, clock=clock)

    assert await client.send_text(thread_id=1, rich=RichText(text="x")) == 3
    assert clock.sleeps == [1, 2]


async def test_token_does_not_leak_after_network_failure(bot_api: FakeBotApi, clock: FakeClock) -> None:
    url = f"https://api.telegram.org/bot{FakeBotApi.TOKEN}/sendMessage"
    bot_api.respond("sendMessage", httpx.ConnectError(f"cannot reach {url}"))
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TelegramError) as raised:
        await client.send_text(thread_id=1, rich=RichText(text="x"))

    assert FakeBotApi.TOKEN not in str(raised.value)
    assert FakeBotApi.TOKEN not in repr(raised.value)
    assert "sendMessage" in str(raised.value)


async def test_send_document_uploads_bytes_with_filename(bot_api: FakeBotApi, clock: FakeClock) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    message_id = await client.send_document(
        thread_id=42, filename="отчёт.md", content=b"DOC-BYTES", caption="Подпись", silent=True
    )

    assert message_id == 1
    (request,) = bot_api.calls("sendDocument")
    assert request.headers["content-type"].startswith("multipart/form-data")
    body = request.content
    assert b'name="document"' in body
    assert b"DOC-BYTES" in body
    assert "отчёт.md".encode() in body or b"filename*=" in body
    for field, value in {
        "chat_id": str(CHAT_ID),
        "message_thread_id": "42",
        "caption": "Подпись",
        "disable_notification": "true",
    }.items():
        assert f'name="{field}"'.encode() in body
        assert value.encode() in body


async def test_create_topic_returns_thread_id(bot_api: FakeBotApi, clock: FakeClock) -> None:
    bot_api.respond("createForumTopic", (200, {"ok": True, "result": {"message_thread_id": 321, "name": "p"}}))
    client = make_client(bot_api=bot_api, clock=clock)

    assert await client.create_topic(name="project") == 321
    assert bot_api.json_of(bot_api.calls("createForumTopic")[0]) == {"chat_id": CHAT_ID, "name": "project"}


async def test_create_topic_error_raises(bot_api: FakeBotApi, clock: FakeClock) -> None:
    bot_api.respond("createForumTopic", error_body(code=400, description="Bad Request: not enough rights"))
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TelegramError, match="not enough rights"):
        await client.create_topic(name="project")


async def test_set_reaction_payload(bot_api: FakeBotApi, clock: FakeClock) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    await client.set_reaction(message_id=8, emoji="👀")

    assert bot_api.json_of(bot_api.calls("setMessageReaction")[0]) == {
        "chat_id": CHAT_ID,
        "message_id": 8,
        "reaction": [{"type": "emoji", "emoji": "👀"}],
    }


@pytest.mark.parametrize(
    ("thread_id", "expected"),
    [
        pytest.param(7, {"chat_id": CHAT_ID, "action": "typing", "message_thread_id": 7}, id="topic"),
        pytest.param(None, {"chat_id": CHAT_ID, "action": "typing"}, id="general_topic"),
    ],
)
async def test_send_typing_payload(
    thread_id: int | None, expected: dict[str, Any], bot_api: FakeBotApi, clock: FakeClock
) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    await client.send_typing(thread_id=thread_id)

    assert bot_api.json_of(bot_api.calls("sendChatAction")[0]) == expected


async def test_clear_keyboard_payload(bot_api: FakeBotApi, clock: FakeClock) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    await client.clear_keyboard(message_id=8)

    assert bot_api.json_of(bot_api.calls("editMessageReplyMarkup")[0]) == {
        "chat_id": CHAT_ID,
        "message_id": 8,
        "reply_markup": {"inline_keyboard": []},
    }


async def test_set_commands_sets_menu_of_bridge_group_only(
    bot_api: FakeBotApi, clock: FakeClock
) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    await client.set_commands(commands=[("clear", "Новая беседа"), ("restart", "Перезапуск")])

    assert bot_api.json_of(bot_api.calls("setMyCommands")[0]) == {
        "commands": [
            {"command": "clear", "description": "Новая беседа"},
            {"command": "restart", "description": "Перезапуск"},
        ],
        "scope": {"type": "chat", "chat_id": CHAT_ID},
    }


@pytest.mark.parametrize(
    ("keyboard", "expected_markup"),
    [
        pytest.param(
            [[Button(text="Enter", data="k|p1|enter")]],
            {"inline_keyboard": [[{"text": "Enter", "callback_data": "k|p1|enter"}]]},
            id="with_keyboard",
        ),
        pytest.param(None, {"inline_keyboard": []}, id="keyboard_removed"),
    ],
)
async def test_edit_text_payload(
    keyboard: Keyboard | None, expected_markup: dict[str, Any], bot_api: FakeBotApi, clock: FakeClock
) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    await client.edit_text(message_id=8, rich=monospace("экран"), keyboard=keyboard)

    assert bot_api.json_of(bot_api.calls("editMessageText")[0]) == {
        "chat_id": CHAT_ID,
        "message_id": 8,
        "text": "экран",
        "entities": [{"type": "pre", "offset": 0, "length": 5}],
        "reply_markup": expected_markup,
    }


@pytest.mark.parametrize(
    ("description", "logged"),
    [
        pytest.param("Bad Request: message is not modified", False, id="same_screen_is_not_a_failure"),
        pytest.param("Bad Request: message to edit not found", True, id="deleted_message_is_logged"),
    ],
)
async def test_edit_text_error_is_never_raised(
    description: str,
    logged: bool,
    bot_api: FakeBotApi,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot_api.respond("editMessageText", error_body(code=400, description=description))
    client = make_client(bot_api=bot_api, clock=clock)

    with caplog.at_level(logging.WARNING):
        await client.edit_text(message_id=8, rich=monospace("экран"), keyboard=None)

    assert any(description in record.getMessage() for record in caplog.records) is logged
    assert FakeBotApi.TOKEN not in caplog.text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(None, {"callback_query_id": "cb1"}, id="without_text"),
        pytest.param("Готово", {"callback_query_id": "cb1", "text": "Готово"}, id="with_text"),
    ],
)
async def test_answer_callback_payload(
    text: str | None, expected: dict[str, Any], bot_api: FakeBotApi, clock: FakeClock
) -> None:
    client = make_client(bot_api=bot_api, clock=clock)

    await client.answer_callback(callback_id="cb1", text=text)

    assert bot_api.json_of(bot_api.calls("answerCallbackQuery")[0]) == expected


@pytest.mark.parametrize(
    ("method", "description", "call"),
    [
        pytest.param(
            "setMessageReaction",
            "Bad Request: REACTION_INVALID",
            lambda c: c.set_reaction(message_id=1, emoji="👀"),
            id="reaction_unavailable",
        ),
        pytest.param(
            "editMessageReplyMarkup",
            "Bad Request: message is not modified",
            lambda c: c.clear_keyboard(message_id=1),
            id="keyboard_not_modified",
        ),
        pytest.param(
            "answerCallbackQuery",
            "Bad Request: query is too old",
            lambda c: c.answer_callback(callback_id="cb"),
            id="callback_too_old",
        ),
    ],
)
async def test_helper_api_errors_are_logged_not_raised(
    method: str,
    description: str,
    call: Any,
    bot_api: FakeBotApi,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot_api.respond(method, error_body(code=400, description=description))
    client = make_client(bot_api=bot_api, clock=clock)

    with caplog.at_level(logging.WARNING):
        await call(client)

    assert any(r.levelno == logging.WARNING and description in r.getMessage() for r in caplog.records)
    assert FakeBotApi.TOKEN not in caplog.text


async def test_download_file_saves_bytes(bot_api: FakeBotApi, clock: FakeClock, tmp_path: Path) -> None:
    bot_api.respond("getFile", (200, {"ok": True, "result": {"file_path": "voice/file_1.oga"}}))
    original = bot_api.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/file/"):
            bot_api.requests.append(request)
            return httpx.Response(200, content=b"AUDIO")
        return original(request)

    client = TelegramClient(
        token=FakeBotApi.TOKEN,
        chat_id=CHAT_ID,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        now=clock.now,
        sleep=clock.sleep,
    )
    dest = tmp_path / "inbox" / "voice.oga"

    result = await client.download_file(file_id="FID", dest=dest)

    assert result == dest
    assert dest.read_bytes() == b"AUDIO"
    assert bot_api.json_of(bot_api.calls("getFile")[0]) == {"file_id": "FID"}
    file_request = bot_api.requests[-1]
    assert str(file_request.url) == f"https://api.telegram.org/file/bot{FakeBotApi.TOKEN}/voice/file_1.oga"


def make_download_client(*, bot_api: FakeBotApi, clock: FakeClock) -> TelegramClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/file/"):
            return httpx.Response(200, content=b"AUDIO")
        return bot_api.handler(request)

    return TelegramClient(
        token=FakeBotApi.TOKEN,
        chat_id=CHAT_ID,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        now=clock.now,
        sleep=clock.sleep,
    )


async def test_download_file_without_file_path_raises(
    bot_api: FakeBotApi, clock: FakeClock, tmp_path: Path
) -> None:
    bot_api.respond("getFile", (200, {"ok": True, "result": {"file_id": "FID"}}))
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TelegramError, match="file_path"):
        await client.download_file(file_id="FID", dest=tmp_path / "f")


async def test_token_does_not_leak_into_logs(
    bot_api: FakeBotApi,
    clock: FakeClock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot_api.respond("getFile", (200, {"ok": True, "result": {"file_path": "v/f.oga"}}))
    client = make_download_client(bot_api=bot_api, clock=clock)
    failing_api = FakeBotApi()
    failing_api.respond("sendMessage", httpx.ConnectError("boom"))
    failing = make_client(bot_api=failing_api, clock=clock)

    with caplog.at_level(logging.DEBUG):
        await client.send_text(thread_id=1, rich=RichText(text="x"))
        await client.download_file(file_id="FID", dest=tmp_path / "f")
        with pytest.raises(TelegramError):
            await failing.send_text(thread_id=1, rich=RichText(text="x"))

    assert len(bot_api.requests) >= 2
    assert FakeBotApi.TOKEN not in caplog.text


async def test_download_file_api_error_raises(bot_api: FakeBotApi, clock: FakeClock, tmp_path: Path) -> None:
    bot_api.respond("getFile", error_body(code=400, description="Bad Request: file is too big"))
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TelegramError, match="file is too big"):
        await client.download_file(file_id="FID", dest=tmp_path / "f")


@pytest.mark.parametrize(
    ("offset", "expected_offset_field"),
    [
        pytest.param(None, False, id="no_offset"),
        pytest.param(100, True, id="with_offset"),
    ],
)
async def test_get_updates_request(
    offset: int | None, expected_offset_field: bool, bot_api: FakeBotApi, clock: FakeClock
) -> None:
    updates = [{"update_id": 1}, {"update_id": 2}]
    bot_api.respond("getUpdates", (200, {"ok": True, "result": updates}))
    client = make_client(bot_api=bot_api, clock=clock)

    result = await client.get_updates(offset=offset, timeout=30)

    assert result == updates
    (request,) = bot_api.calls("getUpdates")
    body = bot_api.json_of(request)
    assert body["timeout"] == 30
    assert body["allowed_updates"] == ["message", "callback_query"]
    assert ("offset" in body) is expected_offset_field
    assert request.extensions["timeout"]["read"] > 30


async def test_get_updates_error_raises(bot_api: FakeBotApi, clock: FakeClock) -> None:
    bot_api.respond("getUpdates", error_body(code=409, description="Conflict: terminated by other getUpdates request"))
    client = make_client(bot_api=bot_api, clock=clock)

    with pytest.raises(TelegramError) as raised:
        await client.get_updates(offset=None)

    assert raised.value.error_code == 409


USER = {"id": 123456789, "is_bot": False, "first_name": "U"}
CHAT = {"id": CHAT_ID, "type": "supergroup", "is_forum": True}


# Поле date в сообщениях ниже — 1 секунда от начала эпохи Unix.
DATE = datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)


def message(**extra: Any) -> dict[str, Any]:
    return {"update_id": 1, "message": {"message_id": 10, "from": USER, "chat": CHAT, "date": 1, **extra}}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(
            message(text="привет", message_thread_id=42, is_topic_message=True),
            IncomingMessage(message_id=10, date=DATE, chat_id=CHAT_ID, user_id=123456789, thread_id=42, text="привет"),
            id="text_in_topic",
        ),
        pytest.param(
            message(text="привет"),
            IncomingMessage(message_id=10, date=DATE, chat_id=CHAT_ID, user_id=123456789, thread_id=None, text="привет"),
            id="text_in_general",
        ),
        pytest.param(
            message(text="ответ", message_thread_id=99),
            IncomingMessage(message_id=10, date=DATE, chat_id=CHAT_ID, user_id=123456789, thread_id=None, text="ответ"),
            id="reply_in_general",
        ),
        pytest.param(
            message(voice={"file_id": "V1", "duration": 3}, message_thread_id=42, is_topic_message=True),
            IncomingMessage(message_id=10, date=DATE, chat_id=CHAT_ID, user_id=123456789, thread_id=42, voice_file_id="V1"),
            id="voice",
        ),
        pytest.param(
            message(
                photo=[
                    {"file_id": "S", "width": 90, "height": 60},
                    {"file_id": "L", "width": 1280, "height": 960},
                    {"file_id": "M", "width": 320, "height": 240},
                ],
                caption="смотри",
            ),
            IncomingMessage(
                message_id=10, date=DATE, chat_id=CHAT_ID, user_id=123456789, thread_id=None, photo_file_id="L", text="смотри"
            ),
            id="photo_takes_largest",
        ),
        pytest.param(
            message(document={"file_id": "D1", "file_name": "a.pdf"}, caption="вот файл"),
            IncomingMessage(
                message_id=10,
                date=DATE,
                chat_id=CHAT_ID,
                user_id=123456789,
                thread_id=None,
                text="вот файл",
                document_file_id="D1",
                document_name="a.pdf",
            ),
            id="document_with_caption",
        ),
        pytest.param(
            message(video={"file_id": "VID"}, caption="смотри", message_thread_id=42, is_topic_message=True),
            IncomingMessage(
                message_id=10, date=DATE, chat_id=CHAT_ID, user_id=123456789, thread_id=42, text="смотри", unsupported=True
            ),
            id="video_with_caption",
        ),
        pytest.param(
            message(sticker={"file_id": "ST"}),
            IncomingMessage(message_id=10, date=DATE, chat_id=CHAT_ID, user_id=123456789, thread_id=None, unsupported=True),
            id="bare_sticker",
        ),
        pytest.param(
            message(animation={"file_id": "A1"}, document={"file_id": "A1", "file_name": "a.mp4"}),
            IncomingMessage(
                message_id=10,
                date=DATE,
                chat_id=CHAT_ID,
                user_id=123456789,
                thread_id=None,
                document_file_id="A1",
                document_name="a.mp4",
                unsupported=True,
            ),
            id="animation_comes_with_document",
        ),
        pytest.param(message(audio={"file_id": "AU"}), IncomingMessage(message_id=10, date=DATE, chat_id=CHAT_ID, user_id=123456789, thread_id=None, unsupported=True), id="audio"),
        pytest.param(message(video_note={"file_id": "VN"}), IncomingMessage(message_id=10, date=DATE, chat_id=CHAT_ID, user_id=123456789, thread_id=None, unsupported=True), id="video_note"),
        pytest.param(
            {
                "update_id": 2,
                "callback_query": {
                    "id": "cb7",
                    "from": USER,
                    "data": "approve",
                    "message": {
                        "message_id": 11,
                        "chat": CHAT,
                        "message_thread_id": 42,
                        "is_topic_message": True,
                        "date": 1,
                    },
                },
            },
            IncomingCallback(
                callback_id="cb7", chat_id=CHAT_ID, user_id=123456789, message_id=11, thread_id=42, data="approve"
            ),
            id="callback",
        ),
        pytest.param(
            {
                "update_id": 3,
                "callback_query": {
                    "id": "cb8",
                    "from": USER,
                    "data": "x",
                    "message": {"message_id": 12, "chat": CHAT, "message_thread_id": 5, "date": 1},
                },
            },
            IncomingCallback(
                callback_id="cb8", chat_id=CHAT_ID, user_id=123456789, message_id=12, thread_id=None, data="x"
            ),
            id="callback_in_general",
        ),
        pytest.param(
            {"update_id": 4, "edited_message": {"message_id": 10, "from": USER, "chat": CHAT, "text": "x"}},
            None,
            id="edited_message_ignored",
        ),
        pytest.param(
            message(forum_topic_created={"name": "p", "icon_color": 1}, message_thread_id=42, is_topic_message=True),
            None,
            id="service_message_ignored",
        ),
        pytest.param(
            message(forum_topic_edited={"name": "graph"}, message_thread_id=42, is_topic_message=True),
            TopicRenamed(chat_id=CHAT_ID, user_id=123456789, thread_id=42, name="graph"),
            id="topic_renamed",
        ),
        pytest.param(
            message(
                forum_topic_edited={"icon_custom_emoji_id": "5"}, message_thread_id=42, is_topic_message=True
            ),
            None,
            id="topic_icon_change_ignored",
        ),
        pytest.param(
            message(forum_topic_edited={"name": "general"}),
            None,
            id="general_topic_rename_ignored",
        ),
    ],
)
def test_parse_update(
    raw: dict[str, Any], expected: IncomingMessage | IncomingCallback | TopicRenamed | None
) -> None:
    assert parse_update(raw) == expected
