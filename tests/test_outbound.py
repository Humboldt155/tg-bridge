from pathlib import Path

import pytest

from tests.conftest import COLOR_QUESTION, FakeMessenger, FakeTerminal, WallClock
from tg_bridge.context import BridgeContext
from tg_bridge.events import HookEvent, SendFileRequest
from tg_bridge.outbound import handle_hook_event, handle_send_file, send_answer
from tg_bridge.ports import AgentInfo
from tg_bridge.state import Session
from tg_bridge.telegram_api import TelegramError
from tg_bridge.richtext import (
    FILE_THRESHOLD,
    MESSAGE_LIMIT,
    Entity,
    render_blocks,
    utf16_len,
)


def project_dir(*, workspace: Path) -> Path:
    return workspace / "acme"


async def start(
    ctx: BridgeContext,
    *,
    pane_id: str,
    cwd: Path,
    session_id: str = "s1",
    source: str = "startup",
) -> None:
    await handle_hook_event(
        ctx,
        HookEvent(
            name="SessionStart",
            pane_id=pane_id,
            session_id=session_id,
            cwd=cwd,
            source=source,
        ),
    )


async def prompt(ctx: BridgeContext, *, pane_id: str, cwd: Path, text: str) -> None:
    await handle_hook_event(
        ctx,
        HookEvent(
            name="UserPromptSubmit", pane_id=pane_id, session_id="s1", cwd=cwd, prompt=text
        ),
    )


async def stop(
    ctx: BridgeContext, *, pane_id: str, cwd: Path, answer: str | None, tasks: int = 0
) -> None:
    await handle_hook_event(
        ctx,
        HookEvent(
            name="Stop",
            pane_id=pane_id,
            session_id="s1",
            cwd=cwd,
            last_assistant_message=answer,
            running_background_tasks=tasks,
        ),
    )


async def start_legacy_pair(ctx: BridgeContext, *, cwd: Path, wall_clock: WallClock) -> None:
    """Сессии old и new в основной теме, как их оставил мост до отдельных тем."""
    await start(ctx, pane_id="old", cwd=cwd, session_id="s1")
    wall_clock.advance(seconds=60)
    ctx.state.sessions["new"] = Session(
        pane_id="new", session_id="s2", cwd=cwd, started_at=wall_clock.now()
    )


def sent_texts(messenger: FakeMessenger) -> list[str]:
    return [sent.rich.text for sent in messenger.texts]


async def test_repeated_session_start_of_same_pane_creates_topic_once(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)

    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s2", source="resume")

    assert messenger.topics == ["acme"]
    assert set(ctx.state.sessions) == {"p1"}
    assert ctx.state.projects[str(cwd)].thread_id == 11
    assert ctx.store.load() == ctx.state


async def test_stop_is_silent_when_user_at_mac(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd)
    await prompt(ctx, pane_id="p1", cwd=cwd, text="вопрос с клавиатуры")

    await stop(ctx, pane_id="p1", cwd=cwd, answer="Готово")

    assert messenger.texts == []
    session = ctx.state.sessions["p1"]
    assert session.last_answer == "Готово"
    assert session.open_turns == 0
    assert ctx.store.load().sessions["p1"].last_answer == "Готово"


async def test_stop_forwards_when_away(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    await stop(ctx, pane_id="p1", cwd=cwd, answer="Готово")

    assert sent_texts(messenger) == ["Готово"]
    assert messenger.texts[0].thread_id == ctx.state.projects[str(cwd)].thread_id


async def test_stop_forwards_turn_started_from_telegram(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd)
    ctx.state.sessions["p1"].pending_prompts.append("сделай X")

    await prompt(ctx, pane_id="p1", cwd=cwd, text="сделай X\n")
    await stop(ctx, pane_id="p1", cwd=cwd, answer="Сделал X")

    session = ctx.state.sessions["p1"]
    assert session.led_by_telegram is True
    assert session.pending_prompts == []
    assert sent_texts(messenger) == ["Сделал X"]


async def test_terminal_prompt_stops_telegram_lead(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd)
    ctx.state.sessions["p1"].pending_prompts.append("сделай X")
    await prompt(ctx, pane_id="p1", cwd=cwd, text="сделай X")
    await stop(ctx, pane_id="p1", cwd=cwd, answer="Сделал X")

    await prompt(ctx, pane_id="p1", cwd=cwd, text="теперь с клавиатуры")
    await stop(ctx, pane_id="p1", cwd=cwd, answer="Ответ в терминал")

    assert ctx.state.sessions["p1"].led_by_telegram is False
    assert sent_texts(messenger) == ["Сделал X"]


async def test_task_notification_keeps_telegram_lead(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd)
    ctx.state.sessions["p1"].pending_prompts.append("сделай X")
    await prompt(ctx, pane_id="p1", cwd=cwd, text="сделай X")
    await stop(ctx, pane_id="p1", cwd=cwd, answer="Запустил в фоне")

    await prompt(
        ctx,
        pane_id="p1",
        cwd=cwd,
        text="<task-notification>фоновая задача готова</task-notification>",
    )
    await stop(ctx, pane_id="p1", cwd=cwd, answer="Фон закончил")

    assert ctx.state.sessions["p1"].led_by_telegram is True
    assert sent_texts(messenger) == ["Запустил в фоне", "Фон закончил"]


async def test_clear_keeps_topic_lead_and_last_answer(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    ctx.state.sessions["p1"].pending_prompts.append("сделай X")
    await prompt(ctx, pane_id="p1", cwd=cwd, text="сделай X")
    await stop(ctx, pane_id="p1", cwd=cwd, answer="Сделал X")
    started_at = ctx.state.sessions["p1"].started_at

    await handle_hook_event(
        ctx, HookEvent(name="SessionEnd", pane_id="p1", session_id="s1", cwd=cwd, reason="clear")
    )
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s2", source="clear")

    session = ctx.state.sessions["p1"]
    assert session.session_id == "s2"
    assert session.led_by_telegram is True
    assert session.last_answer == "Сделал X"
    assert session.started_at == started_at
    assert messenger.topics == ["acme"]


async def test_session_end_removes_session(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd)

    await handle_hook_event(
        ctx,
        HookEvent(
            name="SessionEnd",
            pane_id="p1",
            session_id="s1",
            cwd=cwd,
            reason="prompt_input_exit",
        ),
    )
    await handle_hook_event(
        ctx,
        HookEvent(name="SessionEnd", pane_id="ghost", session_id="s9", cwd=cwd, reason="other"),
    )

    assert ctx.state.sessions == {}
    assert ctx.store.load().sessions == {}
    assert str(cwd) in ctx.state.projects


async def test_stop_from_unknown_pane_registers_session_and_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, wall_clock: WallClock
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True

    await stop(ctx, pane_id="p1", cwd=cwd, answer="Ответ")

    session = ctx.state.sessions["p1"]
    assert session.session_id == "s1"
    assert session.cwd == cwd
    assert session.started_at == wall_clock.now()
    assert messenger.topics == ["acme"]
    assert sent_texts(messenger) == ["Ответ"]
    assert messenger.texts[0].thread_id == ctx.state.projects[str(cwd)].thread_id


async def test_event_from_subfolder_keeps_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    await stop(ctx, pane_id="p1", cwd=cwd / "src" / "pkg", answer="Ответ")

    assert messenger.topics == ["acme"]
    assert ctx.state.sessions["p1"].cwd == cwd
    assert messenger.texts[0].thread_id == ctx.state.projects[str(cwd)].thread_id


def long_markdown(*, chars: int) -> str:
    paragraph = "слово " * 99 + "конец"
    paragraphs = []
    while sum(len(p) + 2 for p in paragraphs) < chars:
        paragraphs.append(paragraph)
    return "\n\n".join(paragraphs)[:chars]


async def test_long_answer_goes_as_first_message_plus_md_file(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    answer = long_markdown(chars=12_000)
    assert utf16_len(answer) > FILE_THRESHOLD
    await start(ctx, pane_id="p1", cwd=cwd)

    await stop(ctx, pane_id="p1", cwd=cwd, answer=answer)

    assert len(messenger.texts) == 1
    assert answer.startswith(messenger.texts[0].rich.text[:100])
    assert len(messenger.documents) == 1
    document = messenger.documents[0]
    assert document.filename == "acme.md"
    assert document.content.decode("utf-8") == answer
    assert document.thread_id == messenger.texts[0].thread_id
    assert messenger.calls[-2:] == ["send_text", "send_document"]


async def test_nested_topic_file_name_has_no_slash(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = workspace / "a" / "b"
    ctx.state.away = True

    await stop(ctx, pane_id="p1", cwd=cwd, answer=long_markdown(chars=12_000))

    assert [document.filename for document in messenger.documents] == ["a-b.md"]


async def test_medium_answer_is_split_into_messages(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    answer = long_markdown(chars=9000)
    await start(ctx, pane_id="p1", cwd=cwd)

    await stop(ctx, pane_id="p1", cwd=cwd, answer=answer)

    assert messenger.documents == []
    assert len(messenger.texts) > 1
    expected = [block.text for block in render_blocks(answer)]
    sent_blocks = [part for text in sent_texts(messenger) for part in text.split("\n\n")]
    assert sent_blocks == expected


async def test_background_tasks_line_is_appended(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    await stop(ctx, pane_id="p1", cwd=cwd, answer="Запустил сборку", tasks=2)

    assert sent_texts(messenger) == ["Запустил сборку\n⏳ фоновых задач: 2"]
    assert ctx.state.sessions["p1"].last_answer_tasks == 2


async def test_background_tasks_line_is_not_in_md_file(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    answer = long_markdown(chars=12_000)

    await stop(ctx, pane_id="p1", cwd=cwd, answer=answer, tasks=1)

    assert messenger.texts[0].rich.text.endswith("\n⏳ фоновых задач: 1")
    assert messenger.documents[0].content.decode("utf-8") == answer


async def test_older_legacy_session_answer_is_labelled(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, wall_clock: WallClock
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start_legacy_pair(ctx, cwd=cwd, wall_clock=wall_clock)

    await stop(ctx, pane_id="old", cwd=cwd, answer="Старый ответ")
    await stop(ctx, pane_id="new", cwd=cwd, answer="Новый ответ")

    assert sent_texts(messenger) == ["Сессия old:\nСтарый ответ", "Новый ответ"]


async def test_older_session_answer_is_labelled_with_rex_session_name(
    ctx: BridgeContext,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    workspace: Path,
    wall_clock: WallClock,
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    terminal.agents = [
        AgentInfo(
            pane_id="old", status="idle", cwd=cwd, title="t", workspace_id="session:1", label="acme"
        )
    ]
    await start_legacy_pair(ctx, cwd=cwd, wall_clock=wall_clock)

    await stop(ctx, pane_id="old", cwd=cwd, answer="Старый ответ")

    assert sent_texts(messenger) == ["Сессия acme:\nСтарый ответ"]


async def test_deleted_topic_is_recreated_and_answer_delivered(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    old_thread = ctx.state.projects[str(cwd)].thread_id
    messenger.fail_once_in(old_thread)

    await stop(ctx, pane_id="p1", cwd=cwd, answer="Ответ")

    new_thread = ctx.state.projects[str(cwd)].thread_id
    assert new_thread != old_thread
    assert messenger.topics == ["acme", "acme"]
    assert sent_texts(messenger) == ["Ответ"]
    assert messenger.texts[0].thread_id == new_thread
    assert ctx.store.load().projects[str(cwd)].thread_id == new_thread


async def test_empty_last_message_sends_nothing(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    await stop(ctx, pane_id="p1", cwd=cwd, answer="Первый ответ")

    await stop(ctx, pane_id="p1", cwd=cwd, answer="")
    await stop(ctx, pane_id="p1", cwd=cwd, answer=None)

    assert sent_texts(messenger) == ["Первый ответ"]
    assert ctx.state.sessions["p1"].last_answer == "Первый ответ"


async def test_older_session_label_shifts_markup(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, wall_clock: WallClock
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start_legacy_pair(ctx, cwd=cwd, wall_clock=wall_clock)

    await stop(ctx, pane_id="old", cwd=cwd, answer="**жирный** текст")

    sent = messenger.texts[0].rich
    assert sent.text == "Сессия old:\nжирный текст"
    assert sent.entities == [
        Entity(type="bold", offset=utf16_len("Сессия old:\n"), length=utf16_len("жирный"))
    ]


async def test_silent_answer_applies_to_messages_and_document(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd)
    session = ctx.state.sessions["p1"]
    session.last_answer = long_markdown(chars=12_000)

    await send_answer(ctx, session, silent=True)

    assert [sent.silent for sent in messenger.texts] == [True]
    assert [document.silent for document in messenger.documents] == [True]


@pytest.mark.parametrize(
    ("name", "tool_name"),
    [
        pytest.param("PreToolUse", "Bash", id="pre_tool_use"),
        pytest.param("PostToolUse", "Bash", id="post_tool_use"),
        # Дубль вопроса: сам вопрос приносит PreToolUse.
        pytest.param("PermissionRequest", "AskUserQuestion", id="permission_request"),
    ],
)
async def test_tool_event_from_unknown_pane_only_registers_session(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, name: str, tool_name: str
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True

    await handle_hook_event(
        ctx,
        HookEvent(
            name=name,
            pane_id="p1",
            session_id="s1",
            cwd=cwd,
            tool_name=tool_name,
            tool_input={"command": "ls"},
        ),
    )

    assert messenger.calls == ["create_topic"]
    assert ctx.store.load().sessions["p1"].session_id == "s1"
    assert str(cwd) in ctx.store.load().projects


async def test_unknown_pane_in_subfolder_joins_existing_project(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    await stop(ctx, pane_id="p2", cwd=cwd / "src" / "pkg", answer="Ответ")

    # p1 жива и держит основную тему: p2 — вторая сессия проекта, а не тема подпапки.
    assert messenger.topics == ["acme", "acme #2"]
    assert ctx.state.sessions["p2"].cwd == cwd
    assert messenger.texts[0].thread_id == thread_of(ctx, cwd=cwd, topic_number=2)


async def test_session_start_from_subfolder_uses_event_cwd(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd)

    await start(ctx, pane_id="p2", cwd=cwd / "sub", session_id="s2")

    assert ctx.state.sessions["p2"].cwd == cwd / "sub"
    assert messenger.topics == ["acme", "acme/sub"]


async def test_compact_in_subfolder_keeps_session_cwd(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")

    await start(ctx, pane_id="p1", cwd=cwd / "worklog", session_id="s2", source="compact")

    session = ctx.state.sessions["p1"]
    assert (session.cwd, session.session_id) == (cwd, "s2")
    assert messenger.topics == ["acme"]


async def test_session_start_outside_previous_cwd_moves_session(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")

    await start(ctx, pane_id="p1", cwd=workspace / "proj-x", session_id="s2")

    assert ctx.state.sessions["p1"].cwd == workspace / "proj-x"
    assert messenger.topics == ["acme", "proj-x"]


async def test_session_start_resets_open_turns(ctx: BridgeContext, workspace: Path) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await prompt(ctx, pane_id="p1", cwd=cwd, text="первый")
    await prompt(ctx, pane_id="p1", cwd=cwd, text="второй")
    assert ctx.state.sessions["p1"].open_turns == 2

    await start(ctx, pane_id="p1", cwd=cwd, session_id="s2", source="resume")

    assert ctx.state.sessions["p1"].open_turns == 0


async def test_stop_closes_all_open_turns(ctx: BridgeContext, workspace: Path) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd)
    await prompt(ctx, pane_id="p1", cwd=cwd, text="первый")
    await prompt(ctx, pane_id="p1", cwd=cwd, text="второй")

    await stop(ctx, pane_id="p1", cwd=cwd, answer="Готово")

    assert ctx.state.sessions["p1"].open_turns == 0


async def test_state_is_saved_when_sending_fails(
    ctx: BridgeContext,
    messenger: FakeMessenger,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    async def broken_send_text(**kwargs: object) -> int:
        raise RuntimeError("сеть недоступна")

    monkeypatch.setattr(messenger, "send_text", broken_send_text)

    with pytest.raises(RuntimeError):
        await stop(ctx, pane_id="p1", cwd=cwd, answer="Ответ")

    assert ctx.store.load().sessions["p1"].last_answer == "Ответ"


ANSWER_ERROR = TelegramError(
    "sendMessage: 400 Bad Request: message is too long",
    error_code=400,
    description="Bad Request: message is too long",
)


async def test_failed_answer_is_reported_in_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    messenger.send_text_errors = [ANSWER_ERROR]

    with pytest.raises(TelegramError):
        await stop(ctx, pane_id="p1", cwd=cwd, answer="Ответ")

    [notice] = messenger.texts
    assert notice.rich.text == (
        "⚠️ Ответ не отправлен: sendMessage: 400 Bad Request: message is too long. "
        "Посмотри экран: /screen"
    )
    assert (notice.thread_id, notice.rich.entities) == (
        ctx.state.projects[str(cwd)].thread_id,
        [],
    )


async def test_failure_description_is_cut_and_hides_foreign_error_text(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    long_error = TelegramError("x" * 300)
    messenger.send_text_errors = [long_error]

    with pytest.raises(TelegramError):
        await stop(ctx, pane_id="p1", cwd=cwd, answer="Ответ")
    messenger.send_text_errors = [RuntimeError("https://api.telegram.org/bot123:secret/x")]
    with pytest.raises(RuntimeError):
        await stop(ctx, pane_id="p1", cwd=cwd, answer="Ответ")

    first, second = sent_texts(messenger)
    assert first == f"⚠️ Ответ не отправлен: {'x' * 200}. Посмотри экран: /screen"
    assert second == "⚠️ Ответ не отправлен: RuntimeError. Посмотри экран: /screen"


async def test_failed_notice_keeps_original_error(
    ctx: BridgeContext,
    messenger: FakeMessenger,
    workspace: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    messenger.send_text_errors = [ANSWER_ERROR, TelegramError("sendMessage: 502 Bad Gateway")]

    with pytest.raises(TelegramError) as raised:
        await stop(ctx, pane_id="p1", cwd=cwd, answer="Ответ")

    assert raised.value is ANSWER_ERROR
    assert messenger.texts == []
    assert "502 Bad Gateway" in caplog.text


async def test_labelled_messages_fit_telegram_limit(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, wall_clock: WallClock
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    # Без служебных строк ответ ровно заполняет одно сообщение.
    second = "б" * 94
    answer = "а" * (MESSAGE_LIMIT - 2 - len(second)) + "\n\n" + second
    assert utf16_len(answer) == MESSAGE_LIMIT
    await start_legacy_pair(ctx, cwd=cwd, wall_clock=wall_clock)

    await stop(ctx, pane_id="old", cwd=cwd, answer=answer, tasks=3)

    texts = sent_texts(messenger)
    assert all(utf16_len(text) <= MESSAGE_LIMIT for text in texts)
    assert texts[0].startswith("Сессия old:\n")
    assert texts[-1].endswith("\n⏳ фоновых задач: 3")


async def tool_event(
    ctx: BridgeContext,
    *,
    name: str,
    pane_id: str,
    cwd: Path,
    tool_name: str,
    tool_input: dict[str, object],
) -> None:
    await handle_hook_event(
        ctx,
        HookEvent(
            name=name,
            pane_id=pane_id,
            session_id="s1",
            cwd=cwd,
            tool_name=tool_name,
            tool_input=tool_input,
        ),
    )


async def test_question_posted_when_away(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    await tool_event(
        ctx,
        name="PreToolUse",
        pane_id="p1",
        cwd=cwd,
        tool_name="AskUserQuestion",
        tool_input=COLOR_QUESTION,
    )

    [sent] = messenger.texts
    assert sent.rich.text.startswith("Which color?")
    assert sent.keyboard is not None
    assert [[button.text for button in row] for row in sent.keyboard] == [
        ["Red"],
        ["Green"],
        ["Blue"],
    ]
    record = ctx.state.prompts[sent.message_id]
    assert (record.pane_id, record.kind, record.option_count, record.thread_id) == (
        "p1",
        "question",
        3,
        sent.thread_id,
    )
    assert ctx.state.sessions["p1"].open_question is not None
    assert ctx.store.load() == ctx.state


async def test_question_stored_but_not_posted_at_mac(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd)

    await tool_event(
        ctx,
        name="PreToolUse",
        pane_id="p1",
        cwd=cwd,
        tool_name="AskUserQuestion",
        tool_input=COLOR_QUESTION,
    )

    assert messenger.texts == []
    question = ctx.state.sessions["p1"].open_question
    assert question is not None
    assert (question.tool_name, question.tool_input) == ("AskUserQuestion", COLOR_QUESTION)
    assert ctx.state.prompts == {}


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        pytest.param("AskUserQuestion", COLOR_QUESTION, id="question"),
        pytest.param("ExitPlanMode", {"plan": "# План"}, id="plan"),
    ],
)
async def test_permission_request_for_ask_user_question_is_not_duplicated(
    ctx: BridgeContext,
    messenger: FakeMessenger,
    workspace: Path,
    tool_name: str,
    tool_input: dict[str, object],
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    for name in ("PreToolUse", "PermissionRequest"):
        await tool_event(
            ctx, name=name, pane_id="p1", cwd=cwd, tool_name=tool_name, tool_input=tool_input
        )

    assert len(messenger.texts) == 1
    assert len(ctx.state.prompts) == 1


async def test_permission_request_for_tool_is_posted(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    await tool_event(
        ctx,
        name="PreToolUse",
        pane_id="p1",
        cwd=cwd,
        tool_name="Write",
        tool_input={"file_path": "/path/note.txt", "content": "hello"},
    )
    assert messenger.texts == []

    await tool_event(
        ctx,
        name="PermissionRequest",
        pane_id="p1",
        cwd=cwd,
        tool_name="Write",
        tool_input={"file_path": "/path/note.txt", "content": "hello"},
    )

    [sent] = messenger.texts
    assert sent.rich.text.startswith("Разрешить Write?")
    assert ctx.state.prompts[sent.message_id].kind == "permission"
    question = ctx.state.sessions["p1"].open_question
    assert question is not None and question.tool_name == "Write"


@pytest.mark.parametrize(
    "closing_event",
    [pytest.param("PostToolUse", id="post_tool_use"), pytest.param("Stop", id="stop")],
)
async def test_answer_at_terminal_removes_buttons(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, closing_event: str
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")
    for pane_id in ("p1", "p2"):
        await tool_event(
            ctx,
            name="PreToolUse",
            pane_id=pane_id,
            cwd=cwd,
            tool_name="AskUserQuestion",
            tool_input=COLOR_QUESTION,
        )
    first, second = messenger.texts

    if closing_event == "Stop":
        await stop(ctx, pane_id="p1", cwd=cwd, answer=None)
    else:
        await tool_event(
            ctx,
            name="PostToolUse",
            pane_id="p1",
            cwd=cwd,
            tool_name="AskUserQuestion",
            tool_input=COLOR_QUESTION,
        )

    assert messenger.cleared_keyboards == [first.message_id]
    assert set(ctx.state.prompts) == {second.message_id}
    assert ctx.state.sessions["p1"].open_question is None
    assert ctx.state.sessions["p2"].open_question is not None
    assert ctx.store.load() == ctx.state


async def test_long_plan_is_split_with_keyboard_on_last_part(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    await tool_event(
        ctx,
        name="PreToolUse",
        pane_id="p1",
        cwd=cwd,
        tool_name="ExitPlanMode",
        tool_input={"plan": long_markdown(chars=9000)},
    )

    assert len(messenger.texts) > 1
    assert all(utf16_len(sent.rich.text) <= MESSAGE_LIMIT for sent in messenger.texts)
    assert [sent.keyboard is not None for sent in messenger.texts] == [
        False
    ] * (len(messenger.texts) - 1) + [True]
    assert list(ctx.state.prompts) == [messenger.texts[-1].message_id]


async def test_question_from_older_legacy_session_has_header(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, wall_clock: WallClock
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start_legacy_pair(ctx, cwd=cwd, wall_clock=wall_clock)

    await tool_event(
        ctx,
        name="PreToolUse",
        pane_id="old",
        cwd=cwd,
        tool_name="AskUserQuestion",
        tool_input=COLOR_QUESTION,
    )

    [sent] = messenger.texts
    assert sent.rich.text.startswith("Сессия old:\nWhich color?")


BASH_PERMISSION = {"command": "rm -rf build", "description": "Удалить сборку"}


async def test_new_permission_closes_previous_prompt_of_pane(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    for _ in range(2):
        await tool_event(
            ctx,
            name="PermissionRequest",
            pane_id="p1",
            cwd=cwd,
            tool_name="Bash",
            tool_input=BASH_PERMISSION,
        )

    first, second = messenger.texts
    assert messenger.cleared_keyboards == [first.message_id]
    assert list(ctx.state.prompts) == [second.message_id]
    assert messenger.calls[-3:] == ["send_text", "clear_keyboard", "send_text"]


@pytest.mark.parametrize(
    ("text", "closes"),
    [
        pytest.param("сделай иначе", True, id="user_turn"),
        pytest.param(
            "<task-notification>фоновая задача готова</task-notification>",
            False,
            id="task_notification",
        ),
    ],
)
async def test_user_prompt_closes_open_prompts(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, text: str, closes: bool
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    await tool_event(
        ctx,
        name="PermissionRequest",
        pane_id="p1",
        cwd=cwd,
        tool_name="Bash",
        tool_input=BASH_PERMISSION,
    )
    [sent] = messenger.texts

    await prompt(ctx, pane_id="p1", cwd=cwd, text=text)

    session = ctx.state.sessions["p1"]
    if closes:
        assert messenger.cleared_keyboards == [sent.message_id]
        assert ctx.state.prompts == {}
        assert session.open_question is None
    else:
        assert messenger.cleared_keyboards == []
        assert list(ctx.state.prompts) == [sent.message_id]
        assert session.open_question is not None
    assert ctx.store.load() == ctx.state


@pytest.mark.parametrize(
    "boundary",
    [
        pytest.param("session_start_clear", id="session_start_clear"),
        pytest.param("session_end_clear", id="session_end_clear"),
        pytest.param("session_end_exit", id="session_end_exit"),
        pytest.param("session_start_in_reused_pane", id="session_start_in_reused_pane"),
    ],
)
async def test_session_boundary_closes_question(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, boundary: str
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    await tool_event(
        ctx,
        name="PermissionRequest",
        pane_id="p1",
        cwd=cwd,
        tool_name="Bash",
        tool_input=BASH_PERMISSION,
    )
    [sent] = messenger.texts

    match boundary:
        case "session_start_clear":
            await start(ctx, pane_id="p1", cwd=cwd, session_id="s2", source="clear")
        case "session_start_in_reused_pane":
            await start(ctx, pane_id="p1", cwd=cwd, session_id="s2", source="startup")
        case _:
            reason = "clear" if boundary == "session_end_clear" else "prompt_input_exit"
            await handle_hook_event(
                ctx,
                HookEvent(name="SessionEnd", pane_id="p1", session_id="s1", cwd=cwd, reason=reason),
            )

    session = ctx.state.sessions.get("p1")
    assert session is None or session.open_question is None
    assert messenger.cleared_keyboards == [sent.message_id]
    assert ctx.state.prompts == {}
    assert ctx.store.load() == ctx.state


async def test_post_tool_use_of_other_tool_keeps_question(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    await tool_event(
        ctx,
        name="PreToolUse",
        pane_id="p1",
        cwd=cwd,
        tool_name="AskUserQuestion",
        tool_input=COLOR_QUESTION,
    )
    [sent] = messenger.texts

    # Фоновый субагент закончил чтение файла, а вопрос всё ещё на экране.
    await tool_event(
        ctx, name="PostToolUse", pane_id="p1", cwd=cwd, tool_name="Read", tool_input={}
    )

    assert messenger.cleared_keyboards == []
    assert list(ctx.state.prompts) == [sent.message_id]
    assert ctx.state.sessions["p1"].open_question is not None


async def test_post_tool_use_of_same_tool_closes_question(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    await tool_event(
        ctx,
        name="PermissionRequest",
        pane_id="p1",
        cwd=cwd,
        tool_name="Bash",
        tool_input=BASH_PERMISSION,
    )
    [sent] = messenger.texts

    await tool_event(
        ctx, name="PostToolUse", pane_id="p1", cwd=cwd, tool_name="Bash", tool_input=BASH_PERMISSION
    )

    assert messenger.cleared_keyboards == [sent.message_id]
    assert ctx.state.prompts == {}
    assert ctx.state.sessions["p1"].open_question is None


async def test_md_file_survives_deleted_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    old_thread = ctx.state.projects[str(cwd)].thread_id

    await stop(ctx, pane_id="p1", cwd=cwd, answer=long_markdown(chars=12_000))
    messenger.fail_once_in(ctx.state.projects[str(cwd)].thread_id)
    await send_answer(ctx, ctx.state.sessions["p1"])

    new_thread = ctx.state.projects[str(cwd)].thread_id
    assert new_thread != old_thread
    assert messenger.documents[-1].thread_id == new_thread
    assert len(messenger.documents) == 2


async def test_send_file_goes_to_project_topic_even_at_mac(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, tmp_path: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = False
    await start(ctx, pane_id="p1", cwd=cwd)
    report = tmp_path / "report.csv"
    report.write_bytes(b"a,b\n1,2\n")

    error = await handle_send_file(
        ctx, SendFileRequest(type="send_file", pane_id="p1", path=str(report), caption="Выгрузка")
    )

    assert error is None
    [document] = messenger.documents
    assert (document.filename, document.content, document.caption) == (
        "report.csv",
        b"a,b\n1,2\n",
        "Выгрузка",
    )
    assert document.thread_id == ctx.state.projects[str(cwd)].thread_id


async def test_send_file_survives_deleted_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, tmp_path: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd)
    old_thread = ctx.state.projects[str(cwd)].thread_id
    messenger.fail_once_in(old_thread)
    report = tmp_path / "r.txt"
    report.write_text("x")

    error = await handle_send_file(
        ctx, SendFileRequest(type="send_file", pane_id="p1", path=str(report))
    )

    assert error is None
    assert messenger.documents[0].thread_id == ctx.state.projects[str(cwd)].thread_id != old_thread


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        pytest.param("unknown_pane", "сессия не зарегистрирована в мосте", id="unknown_pane"),
        pytest.param("missing_file", "файл не найден", id="missing_file"),
        pytest.param("directory", "файл не найден", id="directory"),
        pytest.param("too_big", "файл больше 50 МБ", id="too_big"),
    ],
)
async def test_send_file_errors(
    ctx: BridgeContext,
    messenger: FakeMessenger,
    workspace: Path,
    tmp_path: Path,
    case: str,
    expected: str,
) -> None:
    await start(ctx, pane_id="p1", cwd=project_dir(workspace=workspace))
    pane_id, path = "p1", tmp_path / "file.bin"
    match case:
        case "unknown_pane":
            pane_id = "other"
            path.write_text("x")
        case "directory":
            path.mkdir()
        case "too_big":
            with path.open("wb") as handle:
                handle.truncate(50 * 1024 * 1024 + 1)

    error = await handle_send_file(
        ctx, SendFileRequest(type="send_file", pane_id=pane_id, path=str(path))
    )

    assert error == expected
    assert messenger.documents == []


async def test_send_file_telegram_failure_is_returned_as_text(
    ctx: BridgeContext,
    messenger: FakeMessenger,
    workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await start(ctx, pane_id="p1", cwd=project_dir(workspace=workspace))
    report = tmp_path / "r.txt"
    report.write_text("x")

    async def broken(**kwargs: object) -> int:
        raise RuntimeError("Telegram недоступен")

    monkeypatch.setattr(messenger, "send_document", broken)

    error = await handle_send_file(
        ctx, SendFileRequest(type="send_file", pane_id="p1", path=str(report))
    )

    assert error == "не удалось отправить файл: Telegram недоступен"


async def test_send_file_caption_is_cut_to_1024(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, tmp_path: Path
) -> None:
    await start(ctx, pane_id="p1", cwd=project_dir(workspace=workspace))
    report = tmp_path / "r.txt"
    report.write_text("x")

    await handle_send_file(
        ctx,
        SendFileRequest(type="send_file", pane_id="p1", path=str(report), caption="я" * 2000),
    )

    assert messenger.documents[0].caption == "я" * 1024


async def test_terminal_prompt_returns_whole_bridge_to_terminal(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    other_cwd = workspace / "runner"
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)
    await start(ctx, pane_id="p2", cwd=other_cwd, session_id="s2")
    ctx.state.sessions["p2"].led_by_telegram = True

    await prompt(ctx, pane_id="p1", cwd=cwd, text="с клавиатуры")
    await stop(ctx, pane_id="p2", cwd=other_cwd, answer="Ответ другой сессии")

    assert ctx.state.away is False
    assert ctx.state.sessions["p2"].led_by_telegram is False
    assert sent_texts(messenger) == []


async def test_task_notification_keeps_away_mode(
    ctx: BridgeContext, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    ctx.state.away = True
    await start(ctx, pane_id="p1", cwd=cwd)

    await prompt(ctx, pane_id="p1", cwd=cwd, text="<task-notification>задача готова")

    assert ctx.state.away is True


def thread_of(ctx: BridgeContext, *, cwd: Path, topic_number: int) -> int:
    project = ctx.state.projects[str(cwd)]
    if topic_number == 1:
        return project.thread_id
    return project.extra_topics[topic_number].thread_id


async def end(ctx: BridgeContext, *, pane_id: str, cwd: Path, reason: str) -> None:
    await handle_hook_event(
        ctx, HookEvent(name="SessionEnd", pane_id=pane_id, session_id="s1", cwd=cwd, reason=reason)
    )


async def test_second_live_session_gets_own_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)

    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")

    assert messenger.topics == ["acme", "acme #2"]
    assert ctx.state.sessions["p1"].topic_number == 1
    assert ctx.state.sessions["p2"].topic_number == 2
    assert ctx.store.load() == ctx.state


async def test_answer_goes_to_session_topic_without_header(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")
    ctx.state.away = True

    await stop(ctx, pane_id="p2", cwd=cwd, answer="готово")

    [sent] = messenger.texts
    assert sent.thread_id == thread_of(ctx, cwd=cwd, topic_number=2)
    assert sent.rich.text == "готово"


async def test_closed_extra_topic_is_reused(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")
    await end(ctx, pane_id="p2", cwd=cwd, reason="logout")

    await start(ctx, pane_id="p3", cwd=cwd, session_id="s3")

    assert messenger.topics == ["acme", "acme #2"]
    assert ctx.state.sessions["p3"].topic_number == 2


async def test_clear_keeps_session_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")
    await end(ctx, pane_id="p2", cwd=cwd, reason="clear")

    await start(ctx, pane_id="p2", cwd=cwd, session_id="s3", source="clear")

    assert ctx.state.sessions["p2"].topic_number == 2
    assert ctx.state.projects[str(cwd)].memory[2].session_id == "s3"
    assert messenger.topics == ["acme", "acme #2"]


async def test_restarted_pane_returns_to_its_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")
    await end(ctx, pane_id="p1", cwd=cwd, reason="prompt_input_exit")
    await end(ctx, pane_id="p2", cwd=cwd, reason="prompt_input_exit")

    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")

    assert ctx.state.sessions["p2"].topic_number == 2
    assert messenger.topics == ["acme", "acme #2"]


async def test_deleted_extra_topic_recreated_with_its_name(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")
    old_thread = thread_of(ctx, cwd=cwd, topic_number=2)
    messenger.fail_once_in(old_thread)
    ctx.state.away = True

    await stop(ctx, pane_id="p2", cwd=cwd, answer="Ответ")

    new_thread = thread_of(ctx, cwd=cwd, topic_number=2)
    assert new_thread != old_thread
    assert messenger.topics == ["acme", "acme #2", "acme #2"]
    assert [(sent.thread_id, sent.rich.text) for sent in messenger.texts] == [(new_thread, "Ответ")]
    assert ctx.store.load().projects[str(cwd)].extra_topics[2].thread_id == new_thread


async def test_send_file_goes_to_session_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path, tmp_path: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")
    report = tmp_path / "report.csv"
    report.write_bytes(b"a,b\n")

    error = await handle_send_file(
        ctx, SendFileRequest(type="send_file", pane_id="p2", path=str(report))
    )

    assert error is None
    [document] = messenger.documents
    assert document.thread_id == thread_of(ctx, cwd=cwd, topic_number=2)


async def test_long_answer_file_is_named_after_session_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")
    ctx.state.away = True

    await stop(ctx, pane_id="p2", cwd=cwd, answer="x" * (FILE_THRESHOLD + 1))

    [document] = messenger.documents
    assert document.filename == "acme #2.md"
    assert document.thread_id == thread_of(ctx, cwd=cwd, topic_number=2)


async def test_question_goes_to_session_topic(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")
    ctx.state.away = True

    await tool_event(
        ctx,
        name="PreToolUse",
        pane_id="p2",
        cwd=cwd,
        tool_name="AskUserQuestion",
        tool_input=COLOR_QUESTION,
    )

    [sent] = messenger.texts
    assert sent.thread_id == thread_of(ctx, cwd=cwd, topic_number=2)
    assert ctx.state.prompts[sent.message_id].thread_id == sent.thread_id


async def test_session_without_new_topic_does_not_share_number(
    ctx: BridgeContext, messenger: FakeMessenger, workspace: Path
) -> None:
    cwd = project_dir(workspace=workspace)
    await start(ctx, pane_id="p1", cwd=cwd, session_id="s1")
    messenger.create_topic_errors.append(TelegramError("429 Too Many Requests"))
    with pytest.raises(TelegramError):
        await start(ctx, pane_id="p2", cwd=cwd, session_id="s2")

    await start(ctx, pane_id="p3", cwd=cwd, session_id="s3")

    numbers = {pane_id: session.topic_number for pane_id, session in ctx.state.sessions.items()}
    assert numbers == {"p1": 1, "p2": 2, "p3": 3}
