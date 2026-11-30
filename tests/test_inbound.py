from datetime import timedelta
from pathlib import Path
from typing import Literal

import pytest
from PIL import Image

from tests.conftest import (
    COLOR_QUESTION,
    SCREEN_IDLE,
    SCREEN_MODEL_PICKER,
    SCREEN_STATUS_PANEL,
    SCREEN_SWITCH_MODEL,
    SCREEN_WORKING,
    FakeMessenger,
    FakePauses,
    FakeTerminal,
    WallClock,
    pending,
    pending_texts,
)
from tg_bridge.config import Settings
from tg_bridge.context import BridgeContext
from tg_bridge.events import HookEvent
from tg_bridge.delivery import launch_keyboard
from tg_bridge.inbound import handle_update, normalize_command
from tg_bridge.outbound import handle_hook_event
from tg_bridge.ports import (
    AgentInfo,
    Button,
    IncomingCallback,
    IncomingMessage,
    PromptOutcome,
    TerminalError,
    TopicRenamed,
)
from tg_bridge.prompts import encode_keys, encode_screen, keypad
from tg_bridge.richtext import MESSAGE_LIMIT, plain, utf16_len
from tg_bridge.routing import with_note
from tg_bridge.state import (
    ExtraTopic,
    OpenPrompt,
    Project,
    Session,
    StoredQuestion,
    TopicMemory,
)

THREAD_ID = 7
LAUNCH_BUTTON = [[Button(text="Запустить", data=f"l|{THREAD_ID}")]]
ADOPTED_WARNING = (
    "Сессия найдена в Rex, но мосту о себе не сообщала. "
    "Если ответа не будет — перезапусти её"
)

type AgentStatus = Literal["idle", "working", "blocked", "done", "unknown"]


@pytest.fixture
def project_cwd(ctx: BridgeContext, workspace: Path) -> Path:
    cwd = workspace / "acme"
    ctx.state.projects[str(cwd)] = Project(
        cwd=cwd, name="acme", thread_id=THREAD_ID, workspace_id="w1"
    )
    return cwd


def add_session(ctx: BridgeContext, *, pane_id: str, cwd: Path, **fields: object) -> Session:
    fields.setdefault("session_id", "s-" + pane_id)
    session = Session(pane_id=pane_id, cwd=cwd, started_at=ctx.now(), **fields)
    ctx.state.sessions[pane_id] = session
    return session


def agent(
    *, pane_id: str, cwd: Path, status: AgentStatus = "idle", title: str = "claude"
) -> AgentInfo:
    return AgentInfo(pane_id=pane_id, status=status, cwd=cwd, title=title, workspace_id="w1")


def message(
    settings: Settings,
    *,
    text: str | None,
    thread_id: int | None = THREAD_ID,
    message_id: int = 50,
) -> IncomingMessage:
    return IncomingMessage(
        message_id=message_id,
        chat_id=settings.group_chat_id,
        user_id=settings.user_id,
        thread_id=thread_id,
        text=text,
    )


def launch_press(settings: Settings, *, thread_id: int = THREAD_ID) -> IncomingCallback:
    return IncomingCallback(
        callback_id="cb1",
        chat_id=settings.group_chat_id,
        user_id=settings.user_id,
        message_id=60,
        thread_id=thread_id,
        data=f"l|{thread_id}",
    )


def sent_texts(messenger: FakeMessenger) -> list[str]:
    return [sent.rich.text for sent in messenger.texts]


@pytest.mark.parametrize(
    ("chat_shift", "user_shift", "as_callback"),
    [
        pytest.param(0, 1, False, id="other_user"),
        pytest.param(1, 0, False, id="other_chat"),
        pytest.param(0, 1, True, id="callback_from_other_user"),
    ],
)
async def test_foreign_update_is_ignored(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    chat_shift: int,
    user_shift: int,
    as_callback: bool,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]
    update: IncomingMessage | IncomingCallback
    if as_callback:
        update = launch_press(settings).model_copy(
            update={"user_id": settings.user_id + user_shift}
        )
    else:
        update = message(settings, text="привет").model_copy(
            update={
                "chat_id": settings.group_chat_id + chat_shift,
                "user_id": settings.user_id + user_shift,
            }
        )

    await handle_update(ctx, update)

    assert messenger.calls == []
    assert terminal.calls == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("/away@my_bot arg", "/away arg", id="bot_suffix_with_arg"),
        pytest.param("/status@my_bot", "/status", id="bot_suffix_only"),
        pytest.param("/clear", "/clear", id="no_suffix"),
        pytest.param("/keys Down Enter", "/keys Down Enter", id="args_kept"),
        pytest.param("почта a@b.ru", "почта a@b.ru", id="plain_text_untouched"),
        pytest.param("/tmp@host:file", "/tmp@host:file", id="host_path_untouched"),
        pytest.param("/a b@c_bot", "/a b@c_bot", id="suffix_only_on_first_token"),
        pytest.param(
            "/superpowers:brainstorming идея",
            "/superpowers:brainstorming идея",
            id="plugin_command",
        ),
        pytest.param(
            "/telegram:access@my_bot list",
            "/telegram:access list",
            id="plugin_command_with_bot_suffix",
        ),
    ],
)
def test_normalize_command(text: str, expected: str) -> None:
    assert normalize_command(text) == expected


async def test_text_goes_to_newest_session_with_note(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    wall_clock: WallClock,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="old", cwd=project_cwd)
    wall_clock.advance(seconds=60)
    newest = add_session(ctx, pane_id="new", cwd=project_cwd)
    terminal.agents = [
        agent(pane_id="old", cwd=project_cwd),
        agent(pane_id="new", cwd=project_cwd),
    ]

    await handle_update(ctx, message(settings, text="  сделай тесты"))

    assert terminal.prompts == [("new", with_note("  сделай тесты"))]
    assert newest.pending_prompts == [with_note("  сделай тесты").strip()]


async def test_reaction_eyes_when_idle(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="idle")]

    await handle_update(ctx, message(settings, text="привет", message_id=55))

    assert messenger.reactions == [(55, "👀")]


async def test_reaction_writing_when_working(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="working")]

    await handle_update(ctx, message(settings, text="привет", message_id=55))

    assert messenger.reactions == [(55, "✍")]


async def test_slash_command_is_passed_without_note(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]

    await handle_update(ctx, message(settings, text="/clear@my_bot"))

    assert terminal.prompts == [("p1", "/clear")]
    assert session.pending_prompts == ["/clear"]


@pytest.mark.parametrize(
    ("text", "expected_keys", "expected_screen"),
    [
        pytest.param("/screen", [], "экран панели", id="screen"),
        pytest.param("/esc", [("p1", ["escape"])], None, id="esc"),
        pytest.param("/KEYS@my_bot Down Enter", [("p1", ["down", "enter"])], None, id="keys"),
    ],
)
async def test_topic_commands(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    text: str,
    expected_keys: list[tuple[str, list[str]]],
    expected_screen: str | None,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]
    terminal.screen = "экран панели"

    await handle_update(ctx, message(settings, text=text, message_id=55))

    assert terminal.keys == expected_keys
    assert terminal.prompts == []
    if expected_screen is None:
        assert messenger.texts == []
    else:
        [sent] = messenger.texts
        assert sent.rich.text == expected_screen
        assert [entity.type for entity in sent.rich.entities] == ["pre"]
        assert (sent.thread_id, sent.reply_to) == (THREAD_ID, 55)


async def test_no_session_offers_launch_and_keeps_text(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    await handle_update(ctx, message(settings, text="привет", message_id=55))

    assert terminal.prompts == []
    assert pending_texts(ctx.state) == {str(project_cwd): [with_note("привет")]}
    [sent] = messenger.texts
    assert sent.rich.text == "Сессии нет. Ждёт отправки: 1"
    assert sent.keyboard == LAUNCH_BUTTON
    assert (sent.thread_id, sent.reply_to) == (THREAD_ID, 55)


async def test_unregistered_live_agent_is_adopted_instead_of_launch(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    wall_clock: WallClock,
    project_cwd: Path,
) -> None:
    terminal.agents = [
        agent(pane_id="elsewhere", cwd=project_cwd / "sub"),
        agent(pane_id="live", cwd=project_cwd),
    ]

    await handle_update(ctx, message(settings, text="привет"))

    assert terminal.prompts == [("live", with_note("привет"))]
    session = ctx.state.sessions["live"]
    assert (session.cwd, session.session_id, session.started_at) == (
        project_cwd,
        "",
        wall_clock.now(),
    )
    assert session.pending_prompts == [with_note("привет")]
    # Хук этой сессии ещё не сообщал о себе: ведущим её не считаем.
    assert session.led_by_telegram is False
    assert all(sent.keyboard is None for sent in messenger.texts)
    assert sent_texts(messenger) == [ADOPTED_WARNING]
    assert ctx.state.pending_launch == {}


@pytest.mark.parametrize(
    "excluded",
    [pytest.param(True, id="cwd_in_no_adopt_list"), pytest.param(False, id="other_cwd")],
)
async def test_no_adopt_cwds_block_adoption(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    excluded: bool,
) -> None:
    settings.no_adopt_cwds = [project_cwd if excluded else project_cwd.parent / "manager"]
    terminal.agents = [agent(pane_id="live", cwd=project_cwd)]

    await handle_update(ctx, message(settings, text="привет"))

    if excluded:
        assert terminal.prompts == []
        assert "live" not in ctx.state.sessions
        [sent] = messenger.texts
        assert (sent.rich.text, sent.keyboard) == ("Сессии нет. Ждёт отправки: 1", LAUNCH_BUTTON)
    else:
        assert terminal.prompts == [("live", with_note("привет"))]


async def test_launch_button_does_not_adopt_excluded_agent(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    settings.no_adopt_cwds = [project_cwd]
    terminal.agents = [agent(pane_id="live", cwd=project_cwd)]

    await handle_update(ctx, launch_press(settings))

    assert terminal.opened_tabs == [(project_cwd, "acme", "w1")]
    assert "live" not in ctx.state.sessions


async def test_vanished_pane_offers_launch(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]
    terminal.prompt_outcome = PromptOutcome.MISSING

    await handle_update(ctx, message(settings, text="привет"))

    assert "p1" not in ctx.state.sessions
    assert pending_texts(ctx.state) == {str(project_cwd): [with_note("привет")]}
    [sent] = messenger.texts
    assert (sent.rich.text, sent.keyboard) == ("Сессии нет. Ждёт отправки: 1", LAUNCH_BUTTON)


async def test_no_session_reply_counts_waiting_texts(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    project_cwd: Path,
) -> None:
    await handle_update(ctx, message(settings, text="раз", message_id=51))
    await handle_update(ctx, message(settings, text="два", message_id=52))

    assert sent_texts(messenger) == ["Сессии нет. Ждёт отправки: 1", "Сессии нет. Ждёт отправки: 2"]


async def test_launch_sends_only_fresh_texts(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    wall_clock: WallClock,
    project_cwd: Path,
) -> None:
    ctx.state.pending_launch[str(project_cwd)] = pending("старый", created_at=ctx.now())
    wall_clock.advance(seconds=31 * 60)
    ctx.state.pending_launch[str(project_cwd)] += pending("свежий", created_at=ctx.now())
    terminal.agents = [agent(pane_id="live", cwd=project_cwd)]

    await handle_update(ctx, launch_press(settings))

    assert terminal.prompts == [("live", "свежий")]
    assert sent_texts(messenger) == ["Устаревших сообщений не отправлено: 1"]
    assert ctx.state.pending_launch == {}


async def test_slash_command_without_session_is_not_kept(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    project_cwd: Path,
) -> None:
    await handle_update(ctx, message(settings, text="/clear"))

    assert ctx.state.pending_launch == {}
    [sent] = messenger.texts
    assert (sent.rich.text, sent.keyboard) == ("Сессии нет", LAUNCH_BUTTON)


async def test_long_screen_is_split_into_messages(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.screen = "\n".join("ж" * 200 for _ in range(40))

    await handle_update(ctx, message(settings, text="/screen"))

    assert len(messenger.texts) > 1
    assert all(utf16_len(sent.rich.text) <= MESSAGE_LIMIT for sent in messenger.texts)
    assert "".join(sent.rich.text for sent in messenger.texts).replace("\n", "") == "ж" * 8000


async def test_pane_absent_from_rex_is_still_prompted(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)

    await handle_update(ctx, message(settings, text="привет", message_id=55))

    assert terminal.prompts == [("p1", with_note("привет"))]
    assert session.pending_prompts == [with_note("привет")]
    assert messenger.reactions == [(55, "👀")]
    assert messenger.texts == []


async def test_launch_continues_then_delivers_pending_text(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    wall_clock: WallClock,
    project_cwd: Path,
) -> None:
    await handle_update(ctx, message(settings, text="привет"))
    terminal.new_tab_pane_id = "new-pane"

    await handle_update(ctx, launch_press(settings))

    assert messenger.callback_answers == [("cb1", None)]
    assert messenger.cleared_keyboards == [60]
    assert terminal.opened_tabs == [(project_cwd, "acme", "w1")]
    assert terminal.started == [("new-pane", True, None)]
    assert terminal.prompts == [("new-pane", with_note("привет"))]
    assert ctx.state.pending_launch == {}
    session = ctx.state.sessions["new-pane"]
    assert (session.session_id, session.cwd, session.started_at) == (
        "",
        project_cwd,
        wall_clock.now(),
    )
    assert session.pending_prompts == [with_note("привет")]
    assert session.led_by_telegram is False

    terminal.agents = [
        AgentInfo(
            pane_id="new-pane", status="idle", cwd=project_cwd, title="claude", workspace_id="w2"
        )
    ]
    await handle_hook_event(
        ctx,
        HookEvent(name="SessionStart", pane_id="new-pane", session_id="s9", cwd=project_cwd),
    )

    assert len(terminal.prompts) == 1
    assert ctx.state.sessions["new-pane"].session_id == "s9"
    assert ctx.state.projects[str(project_cwd)].workspace_id == "w2"

    await handle_update(ctx, message(settings, text="ещё"))

    assert ctx.state.sessions["new-pane"].led_by_telegram is True


async def test_adopted_session_without_hooks_never_becomes_led_by_telegram(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    terminal.agents = [agent(pane_id="live", cwd=project_cwd)]

    await handle_update(ctx, message(settings, text="раз"))
    await handle_update(ctx, message(settings, text="два"))

    session = ctx.state.sessions["live"]
    assert session.led_by_telegram is False
    assert session.pending_prompts == [with_note("раз"), with_note("два")]


async def test_launch_button_with_live_session_delivers_without_launch(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    ctx.state.pending_launch[str(project_cwd)] = pending("отложенный", created_at=ctx.now())
    terminal.agents = [agent(pane_id="live", cwd=project_cwd)]

    await handle_update(ctx, launch_press(settings))

    assert terminal.opened_tabs == []
    assert terminal.started == []
    assert terminal.prompts == [("live", "отложенный")]
    assert ctx.state.pending_launch == {}
    assert "live" in ctx.state.sessions


async def test_session_start_does_not_deliver_pending_text(
    ctx: BridgeContext, terminal: FakeTerminal, project_cwd: Path
) -> None:
    ctx.state.pending_launch[str(project_cwd)] = pending("отложенный", created_at=ctx.now())
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]

    await handle_hook_event(
        ctx,
        HookEvent(name="SessionStart", pane_id="p1", session_id="s1", cwd=project_cwd),
    )

    assert terminal.prompts == []
    assert pending_texts(ctx.state) == {str(project_cwd): ["отложенный"]}


async def test_session_start_survives_rex_failure(
    ctx: BridgeContext,
    terminal: FakeTerminal,
    project_cwd: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    terminal.list_agents_error = TerminalError("rex: сокет недоступен")

    await handle_hook_event(
        ctx,
        HookEvent(name="SessionStart", pane_id="p1", session_id="s1", cwd=project_cwd),
    )

    assert ctx.state.sessions["p1"].session_id == "s1"
    assert ctx.state.projects[str(project_cwd)].workspace_id == "w1"
    assert "сокет недоступен" in caplog.text
    assert [record.levelname for record in caplog.records] == ["WARNING"]


async def test_launch_falls_back_to_fresh_session(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    terminal.start_results = [False, True]

    await handle_update(ctx, launch_press(settings))

    assert terminal.started == [("new-pane", True, None), ("new-pane", False, None)]
    assert messenger.texts == []


async def test_launch_failure_reports_and_shows_screen(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    terminal.start_results = [False, False]
    terminal.screen = "bash: claude: command not found"
    ctx.state.pending_launch[str(project_cwd)] = pending("отложенный", created_at=ctx.now())

    await handle_update(ctx, launch_press(settings))

    assert pending_texts(ctx.state) == {str(project_cwd): ["отложенный"]}
    assert terminal.prompts == []

    assert terminal.screen_reads == [("new-pane", 40)]
    assert sent_texts(messenger) == [
        "Не удалось запустить Claude",
        "bash: claude: command not found",
    ]
    assert all(sent.thread_id == THREAD_ID for sent in messenger.texts)


async def test_session_start_keeps_workspace_when_agent_unknown(
    ctx: BridgeContext, project_cwd: Path
) -> None:
    await handle_hook_event(
        ctx,
        HookEvent(name="SessionStart", pane_id="p1", session_id="s1", cwd=project_cwd),
    )

    assert ctx.state.projects[str(project_cwd)].workspace_id == "w1"


async def test_other_callback_data_is_only_answered(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    press = launch_press(settings).model_copy(update={"data": "q|1|2"})

    await handle_update(ctx, press)

    assert messenger.calls == ["answer_callback"]
    assert terminal.calls == []


async def test_blocked_pane_reports_and_shows_screen(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="blocked")]
    terminal.prompt_outcome = PromptOutcome.BLOCKED
    terminal.screen = "Allow? 1. Yes 2. No"

    await handle_update(ctx, message(settings, text="привет", message_id=55))

    assert sent_texts(messenger) == ["Панель ждёт ответа", "Allow? 1. Yes 2. No"]
    notice, screen = messenger.texts
    assert [entity.type for entity in screen.rich.entities] == ["pre"]
    assert notice.reply_to == 55
    assert screen.keyboard == keypad(pane_id="p1")
    assert ctx.state.prompts[screen.message_id].kind == "screen"
    assert session.pending_prompts == []
    assert messenger.reactions == []


async def test_rex_failure_is_reported_in_topic(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]
    terminal.prompt_error = TerminalError("rex: сокет недоступен")

    await handle_update(ctx, message(settings, text="привет", message_id=55))

    [sent] = messenger.texts
    assert sent.rich.text == "Не удалось передать сообщение: rex: сокет недоступен"
    assert (sent.thread_id, sent.reply_to) == (THREAD_ID, 55)
    assert session.pending_prompts == []
    assert messenger.reactions == []


async def test_away_sends_summary_and_silent_last_answers(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    workspace: Path,
    project_cwd: Path,
) -> None:
    other_cwd = workspace / "proj-x"
    ctx.state.projects[str(other_cwd)] = Project(cwd=other_cwd, name="proj-x", thread_id=8)
    add_session(ctx, pane_id="p1", cwd=project_cwd, last_answer="готово")
    add_session(ctx, pane_id="p2", cwd=other_cwd, last_answer="ещё думаю")
    add_session(ctx, pane_id="p3", cwd=other_cwd)
    add_session(ctx, pane_id="p4", cwd=other_cwd, last_answer="уже в теме", led_by_telegram=True)
    terminal.agents = [
        agent(pane_id="p1", cwd=project_cwd, status="done", title="тесты"),
        agent(pane_id="p2", cwd=other_cwd, status="working", title="рефакторинг"),
        agent(pane_id="p3", cwd=other_cwd, status="idle", title="пусто"),
        agent(pane_id="p4", cwd=other_cwd, status="idle", title="из телефона"),
    ]

    await handle_update(ctx, message(settings, text="/away@my_bot", thread_id=None))

    assert ctx.state.away is True
    summary, answer = messenger.texts
    assert summary.thread_id is None
    assert summary.rich.text == (
        "acme — закончил — тесты\n"
        "proj-x — работает — рефакторинг\n"
        "proj-x — закончил — пусто\n"
        "proj-x — закончил — из телефона\n"
        "Режим: ушёл"
    )
    assert (answer.thread_id, answer.rich.text, answer.silent) == (THREAD_ID, "готово", True)


async def test_back_silences_topics(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger
) -> None:
    ctx.state.away = True

    await handle_update(ctx, message(settings, text="/Back", thread_id=None))

    assert ctx.state.away is False
    [sent] = messenger.texts
    assert (sent.thread_id, sent.rich.text) == (None, "Режим «за Mac»: темы молчат")


@pytest.mark.parametrize(
    "thread_id",
    [pytest.param(THREAD_ID, id="project_topic"), pytest.param(99, id="unbound_topic")],
)
async def test_away_and_back_work_in_any_topic(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    thread_id: int,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="working", title="тесты")]

    await handle_update(ctx, message(settings, text="/away@my_bot", thread_id=thread_id))
    assert ctx.state.away is True
    await handle_update(ctx, message(settings, text="/back", thread_id=thread_id))

    assert ctx.state.away is False
    assert terminal.prompts == []
    assert [(sent.thread_id, sent.rich.text) for sent in messenger.texts] == [
        (thread_id, "Режим: ушёл"),
        (thread_id, "Режим «за Mac»: темы молчат"),
    ]


async def test_status_in_project_topic_goes_to_claude(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]

    await handle_update(ctx, message(settings, text="/status"))

    assert terminal.prompts == [("p1", "/status")]
    assert messenger.texts == []


async def test_status_marks_unregistered_agents(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    workspace: Path,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [
        agent(pane_id="p1", cwd=project_cwd, status="blocked", title="вопрос"),
        agent(pane_id="p9", cwd=workspace / "proj-y" / "api", status="unknown", title="чужой"),
    ]

    await handle_update(ctx, message(settings, text="/status", thread_id=None))

    [sent] = messenger.texts
    assert sent.thread_id is None
    assert sent.rich.text == (
        "acme — ждёт ответа — вопрос\n"
        "proj-y/api — неизвестно — чужой (без моста)\n"
        "Режим: за Mac"
    )


async def test_unknown_main_command_lists_commands(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger
) -> None:
    await handle_update(ctx, message(settings, text="привет", thread_id=None))

    assert sent_texts(messenger) == ["Команды: /away, /back, /status"]


async def test_unknown_topic_is_reported(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger, terminal: FakeTerminal
) -> None:
    await handle_update(ctx, message(settings, text="привет", thread_id=99, message_id=55))

    [sent] = messenger.texts
    assert (sent.thread_id, sent.reply_to, sent.rich.text) == (
        99,
        55,
        "Тема не привязана к проекту",
    )
    assert terminal.prompts == []


async def test_message_without_text_is_skipped(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    await handle_update(ctx, message(settings, text=None))

    assert messenger.calls == []
    assert terminal.calls == []


RETRY_BUTTON = [[Button(text="Повторить", data=f"l|{THREAD_ID}")]]


async def test_pending_texts_survive_blocked_pane(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    ctx.state.pending_launch[str(project_cwd)] = pending("первый", "второй", created_at=ctx.now())
    terminal.agents = [agent(pane_id="live", cwd=project_cwd, status="blocked")]
    terminal.prompt_outcome = PromptOutcome.BLOCKED
    terminal.screen = "Allow? 1. Yes 2. No"

    await handle_update(ctx, launch_press(settings))

    assert pending_texts(ctx.state) == {str(project_cwd): ["первый", "второй"]}
    assert terminal.prompts == [("live", "первый")]
    assert len(terminal.screen_reads) == 1
    assert sent_texts(messenger) == ["Панель ждёт ответа", "Allow? 1. Yes 2. No"]
    assert messenger.texts[0].keyboard == RETRY_BUTTON


async def test_pending_delivery_stops_at_first_failure(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    ctx.state.pending_launch[str(project_cwd)] = pending(
        "первый", "второй", "третий", created_at=ctx.now()
    )
    terminal.agents = [agent(pane_id="live", cwd=project_cwd)]
    terminal.prompt_results = [PromptOutcome.ACCEPTED, TerminalError("rex: сокет недоступен")]

    await handle_update(ctx, launch_press(settings))

    assert terminal.prompts == [("live", "первый"), ("live", "второй")]
    assert pending_texts(ctx.state) == {str(project_cwd): ["второй", "третий"]}
    assert ctx.state.sessions["live"].pending_prompts == ["первый"]
    [sent] = messenger.texts
    assert sent.rich.text == "Не удалось передать сообщение: rex: сокет недоступен"
    assert sent.keyboard == RETRY_BUTTON


async def test_retry_button_delivers_remaining_texts(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    ctx.state.pending_launch[str(project_cwd)] = pending("первый", "второй", created_at=ctx.now())
    terminal.agents = [agent(pane_id="live", cwd=project_cwd)]
    terminal.prompt_results = [PromptOutcome.BLOCKED]
    await handle_update(ctx, launch_press(settings))

    await handle_update(ctx, launch_press(settings))

    assert terminal.prompts == [("live", "первый"), ("live", "первый"), ("live", "второй")]
    assert ctx.state.pending_launch == {}
    assert terminal.opened_tabs == []
    assert ctx.state.sessions["live"].pending_prompts == ["первый", "второй"]


@pytest.mark.parametrize(
    ("update_kind", "expected_thread", "expected_reply_to"),
    [
        pytest.param("screen", THREAD_ID, 55, id="screen"),
        pytest.param("keys", THREAD_ID, 55, id="keys"),
        pytest.param("status", None, 55, id="status"),
        pytest.param("launch_callback", THREAD_ID, None, id="launch_callback"),
    ],
)
async def test_rex_error_is_reported_in_topic(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    update_kind: str,
    expected_thread: int | None,
    expected_reply_to: int | None,
) -> None:
    error = TerminalError("rex: сокет недоступен")
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]
    update: IncomingMessage | IncomingCallback
    match update_kind:
        case "screen":
            terminal.read_screen_error = error
            update = message(settings, text="/screen", message_id=55)
        case "keys":
            terminal.send_keys_error = error
            update = message(settings, text="/keys enter", message_id=55)
        case "status":
            terminal.list_agents_error = error
            update = message(settings, text="/status", thread_id=None, message_id=55)
        case _:
            # Отложенный текст упёрся в вопрос панели, а снимок экрана не прочитался.
            ctx.state.pending_launch[str(project_cwd)] = pending("отложенный", created_at=ctx.now())
            terminal.prompt_outcome = PromptOutcome.BLOCKED
            terminal.read_screen_error = error
            update = launch_press(settings)

    await handle_update(ctx, update)

    last = messenger.texts[-1]
    assert last.rich.text == "Ошибка Rex: rex: сокет недоступен"
    assert (last.thread_id, last.reply_to) == (expected_thread, expected_reply_to)
    if update_kind == "launch_callback":
        assert messenger.callback_answers == [("cb1", None)]
        assert pending_texts(ctx.state) == {str(project_cwd): ["отложенный"]}
    assert ctx.store.load() == ctx.state


@pytest.mark.parametrize(
    ("text", "expected_prompt"),
    [
        pytest.param("/clear", "/clear", id="plain_command"),
        pytest.param("/clear@my_bot", "/clear", id="command_with_bot_suffix"),
        pytest.param(
            "/home/u/x почему падает",
            with_note("/home/u/x почему падает"),
            id="path_is_text",
        ),
        pytest.param("/tmp@host:file", with_note("/tmp@host:file"), id="host_path_is_text"),
        pytest.param("/compact keep a@b_bot", "/compact keep a@b_bot", id="at_in_argument_kept"),
        pytest.param(
            "/superpowers:brainstorming", "/superpowers:brainstorming", id="plugin_command"
        ),
        pytest.param(
            "/telegram:access@my_bot", "/telegram:access", id="plugin_command_with_bot_suffix"
        ),
    ],
)
async def test_command_rule_in_topic(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
    text: str,
    expected_prompt: str,
) -> None:
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]

    await handle_update(ctx, message(settings, text=text))

    assert terminal.prompts == [("p1", expected_prompt)]
    # Команды тоже ждём в UserPromptSubmit: иначе ход команды сбросил бы ведущего.
    assert session.pending_prompts == [expected_prompt]
    assert session.led_by_telegram is True


async def hook(ctx: BridgeContext, *, name: str, cwd: Path, **fields: object) -> None:
    await handle_hook_event(
        ctx, HookEvent(name=name, pane_id="p1", session_id="s-p1", cwd=cwd, **fields)
    )


async def test_command_from_topic_at_mac_leads_and_answer_goes_to_topic(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]

    await handle_update(ctx, message(settings, text="/compact"))
    assert session.led_by_telegram is True
    await hook(ctx, name="UserPromptSubmit", cwd=project_cwd, prompt="/compact")
    await hook(ctx, name="Stop", cwd=project_cwd, last_assistant_message="Сжал контекст")

    assert session.led_by_telegram is True
    assert session.pending_prompts == []
    assert sent_texts(messenger) == ["Сжал контекст"]


async def test_message_folded_into_running_turn_gets_answer_in_topic(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    # Ход начат на Mac; сообщение из темы Claude Code вкладывает в него без UserPromptSubmit.
    session = add_session(ctx, pane_id="p1", cwd=project_cwd, open_turns=1)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="working")]

    await handle_update(ctx, message(settings, text="и ещё вот это"))
    await hook(ctx, name="Stop", cwd=project_cwd, last_assistant_message="Учёл")

    assert session.led_by_telegram is True
    assert sent_texts(messenger) == ["Учёл"]


async def test_glued_prompt_of_two_topic_messages_is_telegram(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="working")]
    await handle_update(ctx, message(settings, text="раз", message_id=51))
    await handle_update(ctx, message(settings, text="два", message_id=52))

    await hook(
        ctx,
        name="UserPromptSubmit",
        cwd=project_cwd,
        prompt=with_note("раз") + "\n" + with_note("два"),
    )

    assert session.led_by_telegram is True
    assert session.pending_prompts == []


async def test_text_typed_at_mac_after_topic_message_resets_lead(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]
    await handle_update(ctx, message(settings, text="привет"))
    assert session.led_by_telegram is True

    await hook(ctx, name="UserPromptSubmit", cwd=project_cwd, prompt="с клавиатуры")

    assert session.led_by_telegram is False


async def test_pending_prompts_keep_only_last_20(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]

    for number in range(25):
        await handle_update(ctx, message(settings, text=f"текст {number}", message_id=number))

    assert session.pending_prompts == [with_note(f"текст {number}") for number in range(5, 25)]


async def test_keys_without_arguments_shows_format(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)

    await handle_update(ctx, message(settings, text="/keys", message_id=55))

    assert terminal.keys == []
    [sent] = messenger.texts
    assert (sent.rich.text, sent.reply_to) == (
        "Формат: /keys <клавиши>, например /keys down enter",
        55,
    )


def press(settings: Settings, *, data: str, message_id: int = 60) -> IncomingCallback:
    return launch_press(settings).model_copy(update={"data": data, "message_id": message_id})


async def ask(ctx: BridgeContext, *, pane_id: str, cwd: Path) -> None:
    await handle_hook_event(
        ctx,
        HookEvent(
            name="PreToolUse",
            pane_id=pane_id,
            session_id="s-" + pane_id,
            cwd=cwd,
            tool_name="AskUserQuestion",
            tool_input=COLOR_QUESTION,
        ),
    )


async def test_option_button_presses_digit_in_asking_pane(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    wall_clock: WallClock,
    project_cwd: Path,
) -> None:
    ctx.state.away = True
    add_session(ctx, pane_id="old", cwd=project_cwd)
    wall_clock.advance(seconds=60)
    add_session(ctx, pane_id="new", cwd=project_cwd)
    terminal.agents = [agent(pane_id="old", cwd=project_cwd, status="blocked")]
    await ask(ctx, pane_id="old", cwd=project_cwd)
    [question] = messenger.texts
    assert question.keyboard is not None
    green = question.keyboard[1][0]

    await handle_update(ctx, press(settings, data=green.data, message_id=question.message_id))

    assert terminal.keys == [("old", ["2"])]
    assert messenger.callback_answers == [("cb1", "Выбрано: 2")]
    # Кнопка одноразовая: вопрос закрыт, второе нажатие не попадёт в следующий диалог.
    assert messenger.cleared_keyboards == [question.message_id]
    assert ctx.state.sessions["old"].open_question is None
    assert ctx.state.prompts == {}


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param("multi", id="multi"),
        pytest.param("plan", id="plan"),
        pytest.param("permission", id="permission"),
        pytest.param("screen", id="screen"),
    ],
)
async def test_keypad_press_keeps_other_dialogs_open(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    kind: Literal["multi", "plan", "permission", "screen"],
) -> None:
    question = StoredQuestion(tool_name="Bash", tool_input={"command": "ls"})
    session = add_session(ctx, pane_id="p1", cwd=project_cwd, open_question=question)
    ctx.state.prompts[70] = OpenPrompt(message_id=70, thread_id=THREAD_ID, pane_id="p1", kind=kind)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="blocked")]

    await handle_update(
        ctx, press(settings, data=encode_keys(pane_id="p1", keys=["down"]), message_id=70)
    )

    assert terminal.keys == [("p1", ["down"])]
    assert messenger.callback_answers == [("cb1", "Нажато: ↓")]
    assert 70 in ctx.state.prompts
    assert session.open_question == question
    assert messenger.cleared_keyboards == []


async def test_text_reply_becomes_custom_option(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="blocked")]
    await ask(ctx, pane_id="p1", cwd=project_cwd)

    await handle_update(ctx, message(settings, text="фиолетовый", message_id=55))

    assert [call for call in terminal.calls if call != "list_agents"] == [
        "send_keys",
        "send_text",
        "send_keys",
    ]
    assert terminal.keys == [("p1", ["4"]), ("p1", ["enter"])]
    assert terminal.sent_texts == [("p1", "фиолетовый")]
    assert terminal.prompts == []
    assert session.pending_prompts == []
    assert session.led_by_telegram is True
    assert messenger.reactions == [(55, "👀")]
    assert session.open_question is None
    assert ctx.state.prompts == {}


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        pytest.param(
            "AskUserQuestion",
            {"questions": [{**COLOR_QUESTION["questions"][0], "multiSelect": True}]},
            id="multiselect",
        ),
        pytest.param("ExitPlanMode", {"plan": "# План"}, id="plan"),
        pytest.param("Bash", {"command": "ls"}, id="permission"),
    ],
)
async def test_text_with_other_open_question_goes_as_prompt(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
    tool_name: str,
    tool_input: dict[str, object],
) -> None:
    add_session(
        ctx,
        pane_id="p1",
        cwd=project_cwd,
        open_question=StoredQuestion(tool_name=tool_name, tool_input=tool_input),
    )
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]

    await handle_update(ctx, message(settings, text="привет"))

    assert terminal.prompts == [("p1", with_note("привет"))]
    assert terminal.keys == []


async def test_screen_button_sends_screen(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.screen = "Allow? 1. Yes 2. No"

    await handle_update(ctx, press(settings, data=encode_screen(pane_id="p1")))

    assert messenger.callback_answers == [("cb1", None)]
    [sent] = messenger.texts
    assert (sent.thread_id, sent.rich.text) == (THREAD_ID, "Allow? 1. Yes 2. No")
    assert [entity.type for entity in sent.rich.entities] == ["pre"]
    assert sent.keyboard == keypad(pane_id="p1")
    assert ctx.state.prompts[sent.message_id].kind == "screen"


@pytest.mark.parametrize(
    ("data", "pane_known", "pane_exists"),
    [
        pytest.param(encode_keys(pane_id="p1", keys=["1"]), False, True, id="keys_unknown_pane"),
        pytest.param(encode_keys(pane_id="p1", keys=["1"]), True, False, id="keys_vanished_pane"),
        pytest.param(encode_screen(pane_id="p1"), False, True, id="screen_unknown_pane"),
    ],
)
async def test_button_of_closed_session_is_reported(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    data: str,
    pane_known: bool,
    pane_exists: bool,
) -> None:
    if pane_known:
        add_session(ctx, pane_id="p1", cwd=project_cwd)
    # Rex ещё помнит панель в диалоге, а send_keys уже не находит её.
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="blocked")]
    terminal.pane_exists = pane_exists
    ctx.state.prompts[60] = OpenPrompt(
        message_id=60, thread_id=THREAD_ID, pane_id="p1", kind="question", option_count=3
    )

    await handle_update(ctx, press(settings, data=data))

    assert messenger.callback_answers == [("cb1", "Сессия закрыта")]
    assert messenger.cleared_keyboards == [60]
    assert ctx.state.prompts == {}
    assert messenger.texts == []


async def test_key_button_answers_once_on_rex_error(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    ctx.state.prompts[60] = OpenPrompt(
        message_id=60, thread_id=THREAD_ID, pane_id="p1", kind="question", option_count=3
    )
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="blocked")]
    terminal.send_keys_error = TerminalError("rex: сокет недоступен")

    await handle_update(ctx, press(settings, data=encode_keys(pane_id="p1", keys=["1"])))

    assert messenger.callback_answers == [("cb1", None)]
    assert sent_texts(messenger) == ["Ошибка Rex: rex: сокет недоступен"]


async def test_away_posts_pending_question_silently(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    workspace: Path,
    project_cwd: Path,
) -> None:
    other_cwd = workspace / "proj-x"
    ctx.state.projects[str(other_cwd)] = Project(cwd=other_cwd, name="proj-x", thread_id=8)
    question = StoredQuestion(tool_name="AskUserQuestion", tool_input=COLOR_QUESTION)
    add_session(
        ctx, pane_id="p1", cwd=project_cwd, last_answer="старый ответ", open_question=question
    )
    add_session(
        ctx, pane_id="p2", cwd=other_cwd, open_question=question, led_by_telegram=True
    )
    add_session(
        ctx, pane_id="p3", cwd=other_cwd, open_question=question, led_by_telegram=True
    )
    # Вопрос p3 уже в теме, а снимок экрана p2 вопросом не считается.
    ctx.state.prompts[70] = OpenPrompt(message_id=70, thread_id=8, pane_id="p3", kind="question")
    ctx.state.prompts[71] = OpenPrompt(message_id=71, thread_id=8, pane_id="p2", kind="screen")
    terminal.agents = [
        agent(pane_id=pane_id, cwd=cwd, status="blocked")
        for pane_id, cwd in (("p1", project_cwd), ("p2", other_cwd), ("p3", other_cwd))
    ]

    await handle_update(ctx, message(settings, text="/away", thread_id=None))

    summary, *questions = messenger.texts
    assert summary.thread_id is None
    assert [(sent.thread_id, sent.silent) for sent in questions] == [(THREAD_ID, True), (8, True)]
    assert all("Which color?" in sent.rich.text for sent in questions)
    questions_on_screen = {
        record.pane_id for record in ctx.state.prompts.values() if record.kind == "question"
    }
    assert questions_on_screen == {"p1", "p2", "p3"}


@pytest.mark.parametrize(
    "recorded_pane",
    [
        pytest.param(None, id="message_already_closed"),
        pytest.param("p2", id="pane_differs_from_record"),
    ],
)
async def test_key_button_under_stale_message_is_rejected(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    recorded_pane: str | None,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    add_session(ctx, pane_id="p2", cwd=project_cwd)
    if recorded_pane is not None:
        ctx.state.prompts[60] = OpenPrompt(
            message_id=60, thread_id=THREAD_ID, pane_id=recorded_pane, kind="permission"
        )

    await handle_update(ctx, press(settings, data=encode_keys(pane_id="p1", keys=["1"])))

    assert terminal.keys == []
    assert messenger.callback_answers == [("cb1", "Вопрос уже закрыт")]
    assert messenger.cleared_keyboards == [60]
    assert 60 not in ctx.state.prompts


async def test_text_reply_with_stale_question_goes_as_normal_prompt(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    ctx.state.away = True
    session = add_session(ctx, pane_id="p1", cwd=project_cwd)
    # Вопрос закрыли на Mac клавишей Esc: хуки об этом не сообщили, панель уже свободна.
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="idle")]
    await ask(ctx, pane_id="p1", cwd=project_cwd)
    [question] = messenger.texts

    await handle_update(ctx, message(settings, text="фиолетовый", message_id=55))

    assert terminal.keys == []
    assert terminal.sent_texts == []
    assert terminal.prompts == [("p1", with_note("фиолетовый"))]
    assert session.pending_prompts == [with_note("фиолетовый")]
    assert session.open_question is None
    assert messenger.cleared_keyboards == [question.message_id]
    assert ctx.state.prompts == {}


async def test_custom_option_newlines_become_spaces(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="blocked")]
    await ask(ctx, pane_id="p1", cwd=project_cwd)

    await handle_update(ctx, message(settings, text="тёмно-\nфиолетовый\r\nс блеском"))

    assert terminal.sent_texts == [("p1", "тёмно- фиолетовый с блеском")]
    assert terminal.keys == [("p1", ["4"]), ("p1", ["enter"])]


async def test_key_button_on_unblocked_pane_is_rejected(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    session = add_session(
        ctx,
        pane_id="p1",
        cwd=project_cwd,
        open_question=StoredQuestion(tool_name="Bash", tool_input={"command": "ls"}),
    )
    ctx.state.prompts[60] = OpenPrompt(
        message_id=60, thread_id=THREAD_ID, pane_id="p1", kind="permission"
    )
    ctx.state.prompts[61] = OpenPrompt(
        message_id=61, thread_id=THREAD_ID, pane_id="p1", kind="screen"
    )
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="idle")]

    await handle_update(ctx, press(settings, data=encode_keys(pane_id="p1", keys=["1"])))

    assert terminal.keys == []
    assert messenger.callback_answers == [("cb1", "Вопрос уже закрыт")]
    assert sorted(messenger.cleared_keyboards) == [60, 61]
    assert ctx.state.prompts == {}
    assert session.open_question is None


def attachment_message(settings: Settings, **fields: object) -> IncomingMessage:
    return IncomingMessage(
        message_id=50,
        chat_id=settings.group_chat_id,
        user_id=settings.user_id,
        thread_id=THREAD_ID,
        **fields,
    )


def write_transcribe_stub(settings: Settings, *, body: str) -> None:
    settings.transcribe_script.write_text("#!/bin/sh\n" + body)
    settings.transcribe_script.chmod(0o755)


@pytest.fixture
def live_session(ctx: BridgeContext, terminal: FakeTerminal, project_cwd: Path) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]


@pytest.mark.usefixtures("live_session")
async def test_voice_is_transcribed_and_delivered_without_echo(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
) -> None:
    write_transcribe_stub(settings, body="echo '  сделай тесты '\n")

    await handle_update(ctx, attachment_message(settings, voice_file_id="v1"))

    [(file_id, dest)] = messenger.downloads
    assert file_id == "v1"
    assert dest.parent == settings.inbox_dir
    assert dest.suffix == ".oga"
    # Расшифровку в тему не шлём: о приёме говорит реакция.
    assert messenger.texts == []
    assert terminal.prompts == [("p1", with_note("сделай тесты"))]
    assert messenger.reactions == [(50, "👀")]


@pytest.mark.usefixtures("live_session")
async def test_voice_starting_with_slash_is_plain_text(
    ctx: BridgeContext, settings: Settings, terminal: FakeTerminal
) -> None:
    write_transcribe_stub(settings, body="echo '/screen покажи'\n")

    await handle_update(ctx, attachment_message(settings, voice_file_id="v1"))

    assert terminal.prompts == [("p1", with_note("/screen покажи"))]
    assert terminal.screen_reads == []


@pytest.mark.usefixtures("live_session")
async def test_photo_path_and_caption_are_delivered(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.png"
    Image.new("RGB", (3000, 2000), "blue").save(source)
    messenger.files["ph1"] = source.read_bytes()

    await handle_update(ctx, attachment_message(settings, photo_file_id="ph1", text="что тут?"))

    [(_, original)] = messenger.downloads
    shrunk = original.with_name(original.name + ".jpg")
    assert original.suffix == ".jpg"
    with Image.open(shrunk) as result:
        assert result.size == (1024, 683)
    assert terminal.prompts == [("p1", with_note(f"что тут?\n[фото: {shrunk}]"))]


@pytest.mark.usefixtures("live_session")
@pytest.mark.parametrize(
    ("caption", "expected_head"),
    [
        pytest.param("посмотри", "посмотри\n", id="with_caption"),
        pytest.param(None, "", id="without_caption"),
    ],
)
async def test_document_keeps_extension(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    caption: str | None,
    expected_head: str,
) -> None:
    await handle_update(
        ctx,
        attachment_message(
            settings, document_file_id="d1", document_name="Отчёт 2026.xlsx", text=caption
        ),
    )

    [(_, dest)] = messenger.downloads
    assert dest.suffix == ".xlsx"
    assert dest.parent == settings.inbox_dir
    assert terminal.prompts == [("p1", with_note(f"{expected_head}[файл: {dest}]"))]


@pytest.mark.usefixtures("live_session")
async def test_document_name_cannot_leave_inbox(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger
) -> None:
    await handle_update(
        ctx, attachment_message(settings, document_file_id="d1", document_name="../../x.sh")
    )

    [(_, dest)] = messenger.downloads
    assert dest.parent == settings.inbox_dir
    assert dest.suffix == ".sh"


@pytest.mark.usefixtures("live_session")
@pytest.mark.parametrize(
    ("script_body", "expected"),
    [
        pytest.param("echo 'нет ключа' >&2\nexit 1\n", "Не удалось расшифровать: нет ключа", id="script_fails"),
        pytest.param("echo '   '\n", "Не удалось расшифровать: пустой результат", id="blank_result"),
    ],
)
async def test_failed_transcription_reports_error_and_sends_nothing(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    script_body: str,
    expected: str,
) -> None:
    write_transcribe_stub(settings, body=script_body)

    await handle_update(ctx, attachment_message(settings, voice_file_id="v1"))

    assert sent_texts(messenger) == [expected]
    assert messenger.texts[0].reply_to == 50
    assert terminal.prompts == []


@pytest.mark.usefixtures("live_session")
async def test_failed_download_reports_error_and_sends_nothing(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger, terminal: FakeTerminal
) -> None:
    messenger.download_error = RuntimeError("HTTP 500")

    await handle_update(ctx, attachment_message(settings, document_file_id="d1", document_name="a.txt"))

    assert sent_texts(messenger) == ["Не удалось скачать вложение: HTTP 500"]
    assert terminal.prompts == []


@pytest.mark.usefixtures("live_session")
async def test_attachment_in_main_topic_is_ignored_with_hint(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger, terminal: FakeTerminal
) -> None:
    update = attachment_message(settings, document_file_id="d1", document_name="a.txt").model_copy(
        update={"thread_id": None}
    )

    await handle_update(ctx, update)

    assert sent_texts(messenger) == ["Команды: /away, /back, /status"]
    assert messenger.downloads == []
    assert terminal.prompts == []


@pytest.mark.usefixtures("live_session")
async def test_foreign_user_attachment_is_not_downloaded(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger
) -> None:
    update = attachment_message(settings, document_file_id="d1", document_name="a.txt").model_copy(
        update={"user_id": settings.user_id + 1}
    )

    await handle_update(ctx, update)

    assert messenger.calls == []


@pytest.mark.usefixtures("live_session")
async def test_long_transcription_error_is_cut(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger
) -> None:
    write_transcribe_stub(settings, body="head -c 5000 /dev/zero | tr '\\0' x >&2\nexit 1\n")

    await handle_update(ctx, attachment_message(settings, voice_file_id="v1"))

    assert sent_texts(messenger) == ["Не удалось расшифровать: " + "x" * 1000]


@pytest.mark.usefixtures("live_session")
async def test_broken_photo_reports_error_and_sends_nothing(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger, terminal: FakeTerminal
) -> None:
    messenger.files["ph1"] = b"not an image"

    await handle_update(ctx, attachment_message(settings, photo_file_id="ph1"))

    [reply] = sent_texts(messenger)
    assert reply.startswith("Не удалось обработать фото: ")
    assert terminal.prompts == []


@pytest.mark.usefixtures("live_session")
async def test_inbox_dir_is_private(
    ctx: BridgeContext, settings: Settings
) -> None:
    await handle_update(
        ctx, attachment_message(settings, document_file_id="d1", document_name="a.txt")
    )

    assert settings.inbox_dir.stat().st_mode & 0o777 == 0o700


STALE_REPLY = "Мост не работал, когда пришло это сообщение. Повтори его"


@pytest.mark.usefixtures("live_session")
@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"text": "привет"}, id="text"),
        pytest.param({"voice_file_id": "v1"}, id="voice"),
        pytest.param({"text": "/away"}, id="command"),
    ],
)
async def test_stale_message_is_not_delivered(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    fields: dict[str, object],
) -> None:
    update = attachment_message(settings, date=ctx.now() - timedelta(minutes=6), **fields)

    await handle_update(ctx, update)

    assert terminal.prompts == []
    assert messenger.downloads == []
    assert ctx.state.away is False
    [sent] = messenger.texts
    assert (sent.thread_id, sent.reply_to, sent.rich.text) == (THREAD_ID, 50, STALE_REPLY)


@pytest.mark.usefixtures("live_session")
@pytest.mark.parametrize(
    "age",
    [
        pytest.param(timedelta(minutes=4), id="four_minutes_old"),
        pytest.param(None, id="without_date"),
    ],
)
async def test_fresh_message_is_delivered(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    age: timedelta | None,
) -> None:
    date = None if age is None else ctx.now() - age
    await handle_update(ctx, attachment_message(settings, text="привет", date=date))

    assert terminal.prompts == [("p1", with_note("привет"))]


@pytest.mark.usefixtures("live_session")
@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"unsupported": True, "text": "подпись к видео"}, id="video_with_caption"),
        pytest.param(
            {"unsupported": True, "document_file_id": "a1", "document_name": "a.mp4"},
            id="animation_with_document",
        ),
    ],
)
async def test_unsupported_attachment_is_refused(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    fields: dict[str, object],
) -> None:
    await handle_update(ctx, attachment_message(settings, **fields))

    assert terminal.prompts == []
    assert messenger.downloads == []
    [sent] = messenger.texts
    assert (sent.thread_id, sent.reply_to, sent.rich.text) == (
        THREAD_ID,
        50,
        "Этот тип вложения мост не передаёт",
    )


async def test_adopted_session_gets_session_id_from_first_hook_event_and_then_leads(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    terminal.agents = [agent(pane_id="live", cwd=project_cwd)]
    await handle_update(ctx, message(settings, text="раз"))
    session = ctx.state.sessions["live"]
    assert session.session_id == ""

    await handle_hook_event(
        ctx,
        HookEvent(
            name="UserPromptSubmit",
            pane_id="live",
            session_id="s-live",
            cwd=project_cwd,
            prompt=with_note("раз"),
        ),
    )
    assert session.session_id == "s-live"

    await handle_update(ctx, message(settings, text="два"))

    assert session.led_by_telegram is True


@pytest.mark.parametrize(
    "with_session_start",
    [
        pytest.param(True, id="session_start_then_prompt"),
        pytest.param(False, id="prompt_without_session_start"),
    ],
)
async def test_launch_by_button_at_mac_answer_reaches_topic(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    with_session_start: bool,
) -> None:
    await handle_update(ctx, message(settings, text="привет"))
    terminal.new_tab_pane_id = "new-pane"
    await handle_update(ctx, launch_press(settings))
    # Проверяем путь через «ведёт Telegram», а не через режим «ушёл».
    ctx.state.away = False
    messenger.texts.clear()

    def event(name: str, **fields: object) -> HookEvent:
        return HookEvent(name=name, pane_id="new-pane", session_id="s9", cwd=project_cwd, **fields)

    if with_session_start:
        await handle_hook_event(ctx, event("SessionStart"))
    await handle_hook_event(ctx, event("UserPromptSubmit", prompt=with_note("привет")))
    await handle_hook_event(ctx, event("Stop", last_assistant_message="Готово"))

    assert ctx.state.sessions["new-pane"].led_by_telegram is True
    assert sent_texts(messenger) == ["Готово"]


def topic_renamed(
    settings: Settings, *, name: str, thread_id: int = THREAD_ID, user_id: int | None = None
) -> TopicRenamed:
    return TopicRenamed(
        chat_id=settings.group_chat_id,
        user_id=settings.user_id if user_id is None else user_id,
        thread_id=thread_id,
        name=name,
    )


async def test_topic_rename_updates_project_name(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger, project_cwd: Path
) -> None:
    await handle_update(ctx, topic_renamed(settings, name="Сингента"))

    assert ctx.state.projects[str(project_cwd)].name == "Сингента"
    assert ctx.store.load().projects[str(project_cwd)].name == "Сингента"
    assert messenger.calls == []


async def test_recreated_topic_keeps_renamed_name(
    ctx: BridgeContext, settings: Settings, messenger: FakeMessenger, project_cwd: Path
) -> None:
    await handle_update(ctx, topic_renamed(settings, name="Сингента"))
    messenger.fail_once_in(THREAD_ID)

    await ctx.send_to_topic(cwd=project_cwd, topic_number=1, rich=plain("ответ"))

    assert messenger.topics == ["Сингента"]


@pytest.mark.parametrize(
    ("thread_id", "user_id"),
    [
        pytest.param(999, None, id="unknown_topic"),
        pytest.param(THREAD_ID, 1, id="foreign_user"),
    ],
)
async def test_topic_rename_ignored(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    project_cwd: Path,
    thread_id: int,
    user_id: int | None,
) -> None:
    await handle_update(ctx, topic_renamed(settings, name="x", thread_id=thread_id, user_id=user_id))

    assert ctx.state.projects[str(project_cwd)].name == "acme"
    assert messenger.calls == []


@pytest.mark.parametrize(
    "update_kind",
    [
        pytest.param("text", id="text_in_project_topic"),
        pytest.param("topic_command", id="command_in_project_topic"),
        pytest.param("button", id="button_press"),
    ],
)
async def test_phone_activity_turns_away_on_silently(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    update_kind: str,
) -> None:
    other = add_session(ctx, pane_id="p2", cwd=project_cwd.parent / "runner", last_answer="старое")
    terminal.agents = [agent(pane_id="p2", cwd=other.cwd)]
    update: IncomingMessage | IncomingCallback = {
        "text": message(settings, text="привет"),
        "topic_command": message(settings, text="/screen"),
        "button": launch_press(settings),
    }[update_kind]

    await handle_update(ctx, update)

    assert ctx.state.away is True
    # Автоматическое включение не досылает прежние ответы и не пишет о смене режима.
    assert "старое" not in sent_texts(messenger)
    assert "Режим: ушёл" not in sent_texts(messenger)


async def test_main_topic_status_keeps_mode(
    ctx: BridgeContext, settings: Settings, project_cwd: Path
) -> None:
    await handle_update(ctx, message(settings, text="/status", thread_id=None))

    assert ctx.state.away is False


async def test_back_resets_telegram_lead_of_all_sessions(
    ctx: BridgeContext, settings: Settings, project_cwd: Path
) -> None:
    ctx.state.away = True
    session = add_session(ctx, pane_id="p1", cwd=project_cwd, led_by_telegram=True)

    await handle_update(ctx, message(settings, text="/back", thread_id=None))

    assert ctx.state.away is False
    assert session.led_by_telegram is False


MODEL_DIALOG = "Switch model?\n❯ 1. Yes, switch to Sonnet\n  2. No, go back"


async def test_slash_command_is_followed_by_screen_with_keypad(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    pauses: FakePauses,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    # Панель слэш-команды терминал ожиданием ответа не считает: состояние остаётся done.
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="done")]
    terminal.screen = MODEL_DIALOG

    await handle_update(ctx, message(settings, text="/model sonnet"))

    assert terminal.prompts == [("p1", "/model sonnet")]
    assert pauses.seconds == [2.0]
    assert "prompt" in pauses.terminal_calls_before[0]
    assert "read_screen" not in pauses.terminal_calls_before[0]
    [sent] = messenger.texts
    assert sent.rich.text == MODEL_DIALOG
    assert sent.keyboard == keypad(pane_id="p1")
    assert ctx.state.prompts[sent.message_id].kind == "command"


@pytest.mark.parametrize(
    ("outcome", "session_known", "screen"),
    [
        pytest.param(PromptOutcome.MISSING, True, MODEL_DIALOG, id="pane_gone"),
        pytest.param(PromptOutcome.ACCEPTED, False, MODEL_DIALOG, id="no_session"),
        pytest.param(PromptOutcome.ACCEPTED, True, "  \n", id="empty_screen"),
    ],
)
async def test_slash_command_without_screen_to_show_posts_no_keypad(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
    outcome: PromptOutcome,
    session_known: bool,
    screen: str,
) -> None:
    if session_known:
        add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.prompt_outcome = outcome
    terminal.screen = screen

    await handle_update(ctx, message(settings, text="/model sonnet"))

    assert ctx.state.prompts == {}


async def test_plain_text_is_not_followed_by_screen(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    pauses: FakePauses,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]
    terminal.screen = MODEL_DIALOG

    await handle_update(ctx, message(settings, text="привет"))

    assert pauses.seconds == []
    assert messenger.texts == []


async def test_next_slash_command_replaces_previous_command_keypad(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="done")]
    terminal.screen = MODEL_DIALOG
    await handle_update(ctx, message(settings, text="/model sonnet"))
    [first] = messenger.texts

    await handle_update(ctx, message(settings, text="/usage", message_id=51))

    assert messenger.cleared_keyboards == [first.message_id]
    assert [prompt.kind for prompt in ctx.state.prompts.values()] == ["command"]
    assert first.message_id not in ctx.state.prompts


@pytest.mark.parametrize(
    ("kind", "expected_keys", "expected_answer"),
    [
        pytest.param(
            "command", [("p1", ["enter"])], "Нажато: Enter", id="command_screen_needs_no_blocked_state"
        ),
        pytest.param("screen", [], "Вопрос уже закрыт", id="dialog_screen_needs_blocked_state"),
    ],
)
async def test_keypad_press_while_pane_is_not_blocked(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    kind: str,
    expected_keys: list[tuple[str, list[str]]],
    expected_answer: str | None,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="done")]
    ctx.state.prompts[60] = OpenPrompt(message_id=60, thread_id=THREAD_ID, pane_id="p1", kind=kind)

    await handle_update(ctx, press(settings, data=encode_keys(pane_id="p1", keys=["enter"])))

    assert terminal.keys == expected_keys
    assert messenger.callback_answers == [("cb1", expected_answer)]
    assert (60 in ctx.state.prompts) is (kind == "command")


@pytest.mark.parametrize(
    ("kind", "expected_kind", "expected_cleared"),
    [
        pytest.param("command", "command", [60], id="under_command_screen"),
        pytest.param("screen", "screen", [], id="under_dialog_screen"),
    ],
)
async def test_screen_button_keeps_kind_of_pressed_message(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    kind: str,
    expected_kind: str,
    expected_cleared: list[int],
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.screen = MODEL_DIALOG
    ctx.state.prompts[60] = OpenPrompt(message_id=60, thread_id=THREAD_ID, pane_id="p1", kind=kind)

    await handle_update(ctx, press(settings, data=encode_screen(pane_id="p1")))

    [sent] = messenger.texts
    assert ctx.state.prompts[sent.message_id].kind == expected_kind
    assert messenger.cleared_keyboards == expected_cleared


@pytest.mark.parametrize(
    ("screen", "posted"),
    [
        pytest.param(SCREEN_SWITCH_MODEL, True, id="dialog_opened"),
        pytest.param(SCREEN_STATUS_PANEL, True, id="panel_opened"),
        pytest.param(SCREEN_IDLE, False, id="command_applied_at_once"),
        pytest.param(SCREEN_WORKING, False, id="command_started_a_turn"),
    ],
)
async def test_slash_command_screen_is_posted_only_for_dialog(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    screen: str,
    posted: bool,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="done")]
    terminal.screen = screen

    await handle_update(ctx, message(settings, text="/model opus"))

    assert [sent.rich.text for sent in messenger.texts] == ([screen] if posted else [])
    assert [prompt.kind for prompt in ctx.state.prompts.values()] == (["command"] if posted else [])
    assert messenger.reactions == [(50, "👀")]


async def test_command_without_dialog_removes_keypad_of_previous_command(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="done")]
    ctx.state.prompts[60] = OpenPrompt(
        message_id=60, thread_id=THREAD_ID, pane_id="p1", kind="command"
    )
    terminal.screen = SCREEN_IDLE

    await handle_update(ctx, message(settings, text="/model opus"))

    assert messenger.cleared_keyboards == [60]
    assert ctx.state.prompts == {}
    assert messenger.texts == []


async def test_screen_button_under_command_screen_shows_screen_without_dialog(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    ctx.state.prompts[60] = OpenPrompt(
        message_id=60, thread_id=THREAD_ID, pane_id="p1", kind="command"
    )
    terminal.screen = SCREEN_IDLE

    await handle_update(ctx, press(settings, data=encode_screen(pane_id="p1")))

    assert [sent.rich.text for sent in messenger.texts] == [SCREEN_IDLE]


@pytest.mark.parametrize(
    ("kind", "status", "screen_after", "dialog_open"),
    [
        pytest.param("command", "done", SCREEN_MODEL_PICKER, True, id="command_dialog_still_open"),
        pytest.param("command", "done", SCREEN_IDLE, False, id="command_dialog_closed"),
        pytest.param("screen", "blocked", SCREEN_SWITCH_MODEL, True, id="blocked_dialog_still_open"),
        pytest.param("screen", "blocked", SCREEN_WORKING, False, id="blocked_dialog_answered"),
    ],
)
async def test_keypad_press_refreshes_screen_message(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    pauses: FakePauses,
    project_cwd: Path,
    kind: str,
    status: AgentStatus,
    screen_after: str,
    dialog_open: bool,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status=status)]
    ctx.state.prompts[60] = OpenPrompt(message_id=60, thread_id=THREAD_ID, pane_id="p1", kind=kind)
    terminal.screen = screen_after

    await handle_update(ctx, press(settings, data=encode_keys(pane_id="p1", keys=["4"])))

    assert messenger.callback_answers == [("cb1", "Нажато: 4")]
    assert pauses.seconds == [1.0]
    assert "send_keys" in pauses.terminal_calls_before[0]
    assert "read_screen" not in pauses.terminal_calls_before[0]
    [edit] = messenger.edits
    assert (edit.message_id, edit.rich.text) == (60, screen_after)
    assert edit.keyboard == (keypad(pane_id="p1") if dialog_open else None)
    assert (60 in ctx.state.prompts) is dialog_open
    assert messenger.texts == []


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param("multi", id="multi"),
        pytest.param("plan", id="plan"),
        pytest.param("permission", id="permission"),
    ],
)
async def test_keypad_press_under_question_text_does_not_replace_it_with_screen(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    pauses: FakePauses,
    project_cwd: Path,
    kind: str,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="blocked")]
    ctx.state.prompts[60] = OpenPrompt(message_id=60, thread_id=THREAD_ID, pane_id="p1", kind=kind)
    terminal.screen = SCREEN_SWITCH_MODEL

    await handle_update(ctx, press(settings, data=encode_keys(pane_id="p1", keys=["escape"])))

    assert messenger.callback_answers == [("cb1", "Нажато: Esc")]
    assert messenger.edits == []
    assert pauses.seconds == []


async def test_refreshed_screen_of_older_session_keeps_its_signature(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    wall_clock: WallClock,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="old", cwd=project_cwd, label="acme")
    wall_clock.advance(seconds=60)
    add_session(ctx, pane_id="new", cwd=project_cwd)
    ctx.state.prompts[60] = OpenPrompt(
        message_id=60, thread_id=THREAD_ID, pane_id="old", kind="command"
    )
    terminal.screen = SCREEN_IDLE

    await handle_update(ctx, press(settings, data=encode_keys(pane_id="old", keys=["enter"])))

    [edit] = messenger.edits
    assert edit.rich.text == "Сессия acme:\n" + SCREEN_IDLE


@pytest.mark.parametrize(
    ("session_id", "remembered", "start_results", "expected_started"),
    [
        pytest.param("s1", None, [True], [("p1", False, "s1")], id="own_conversation_resumes"),
        pytest.param(
            "s1",
            None,
            [False, True],
            [("p1", False, "s1"), ("p1", False, None)],
            id="resume_fails_starts_fresh",
        ),
        pytest.param(
            "", ("p1", "s0"), [True], [("p1", False, "s0")], id="topic_memory_when_hook_silent"
        ),
        pytest.param(
            "",
            ("p0", "s0"),
            [True],
            [("p1", True, None)],
            id="memory_of_previous_pane_is_not_resumed",
        ),
        pytest.param("", None, [True], [("p1", True, None)], id="unknown_conversation_continues"),
        pytest.param(
            "", None, [False, True], [("p1", True, None), ("p1", False, None)], id="nothing_to_continue"
        ),
    ],
)
async def test_restart_exits_claude_and_starts_it_again_in_same_pane(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    pauses: FakePauses,
    project_cwd: Path,
    session_id: str,
    remembered: tuple[str, str] | None,
    start_results: list[bool],
    expected_started: list[tuple[str, bool, str | None]],
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd, session_id=session_id)
    if remembered is not None:
        pane_id, conversation = remembered
        ctx.state.projects[str(project_cwd)].memory[1] = TopicMemory(
            pane_id=pane_id, session_id=conversation
        )
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="done")]
    terminal.shell_results = [False, False, True]
    terminal.start_results = list(start_results)

    await handle_update(ctx, message(settings, text="/restart@my_bot"))

    assert terminal.prompts == [("p1", "/exit")]
    assert pauses.seconds == [1.0, 1.0]
    assert terminal.started == expected_started
    assert terminal.opened_tabs == []
    assert messenger.reactions == [(50, "👀")]
    assert sent_texts(messenger) == ["Claude перезапущен"]


@pytest.mark.parametrize(
    ("status", "expected_reply"),
    [
        pytest.param("working", "Claude занят. Дождись конца хода или прерви его: /esc", id="mid_turn"),
        pytest.param("blocked", "Панель ждёт ответа", id="dialog_open"),
    ],
)
async def test_restart_does_not_type_exit_into_busy_claude(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    status: AgentStatus,
    expected_reply: str,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status=status)]

    await handle_update(ctx, message(settings, text="/restart"))

    assert terminal.prompts == []
    assert terminal.started == []
    assert sent_texts(messenger) == [expected_reply]


@pytest.mark.parametrize(
    ("session_known", "agent_alive", "shell_results"),
    [
        pytest.param(False, True, [], id="bridge_knows_no_session"),
        pytest.param(True, False, [], id="claude_already_exited"),
        pytest.param(True, True, [False, None], id="pane_closed_together_with_claude"),
    ],
)
async def test_restart_without_session_offers_launch(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    session_known: bool,
    agent_alive: bool,
    shell_results: list[bool | None],
) -> None:
    if session_known:
        add_session(ctx, pane_id="p1", cwd=project_cwd)
    if agent_alive:
        terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="done")]
    terminal.shell_results = list(shell_results)

    await handle_update(ctx, message(settings, text="/restart"))

    [sent] = messenger.texts
    assert sent.rich.text == "Сессии нет"
    assert sent.keyboard == launch_keyboard(thread_id=THREAD_ID)
    assert terminal.started == []


async def test_restart_reports_claude_that_does_not_exit(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    pauses: FakePauses,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="done")]
    terminal.shell_results = [False] * 30
    background_tasks_question = "Background tasks are running. Exit anyway?\n❯ 1. Yes\n  2. No"
    terminal.screen = background_tasks_question

    await handle_update(ctx, message(settings, text="/restart"))

    assert pauses.seconds == [1.0] * 30
    assert terminal.started == []
    notice, screen = messenger.texts
    assert notice.rich.text == "Claude не вышел за 30 секунд"
    assert (screen.rich.text, screen.keyboard) == (background_tasks_question, keypad(pane_id="p1"))
    assert ctx.state.prompts[screen.message_id].kind == "command"


async def test_restart_reports_failed_start(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd, status="idle")]
    terminal.start_results = [False, False]
    terminal.screen = "bash: claude: command not found"

    await handle_update(ctx, message(settings, text="/restart"))

    assert terminal.started == [("p1", False, "s-p1"), ("p1", False, None)]
    assert sent_texts(messenger) == ["Не удалось запустить Claude", "bash: claude: command not found"]


@pytest.mark.parametrize(
    ("text", "outcome", "expected_typing"),
    [
        pytest.param("привет", PromptOutcome.ACCEPTED, [THREAD_ID], id="plain_text_starts_turn"),
        pytest.param("/clear", PromptOutcome.ACCEPTED, [], id="slash_command"),
        pytest.param("привет", PromptOutcome.BLOCKED, [], id="pane_waits_for_answer"),
        pytest.param("привет", PromptOutcome.MISSING, [], id="no_session"),
    ],
)
async def test_typing_is_shown_as_soon_as_text_is_accepted(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
    text: str,
    outcome: PromptOutcome,
    expected_typing: list[int],
) -> None:
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd)]
    terminal.prompt_outcome = outcome

    await handle_update(ctx, message(settings, text=text))

    assert messenger.typing == expected_typing


EXTRA_THREAD_ID = 70


def add_extra_topic(ctx: BridgeContext, *, cwd: Path) -> None:
    ctx.state.projects[str(cwd)].extra_topics[2] = ExtraTopic(
        thread_id=EXTRA_THREAD_ID, name="acme #2"
    )


async def test_text_in_extra_topic_goes_to_its_session(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    wall_clock: WallClock,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    add_session(ctx, pane_id="p2", cwd=project_cwd, topic_number=2)
    wall_clock.advance(seconds=60)
    add_session(ctx, pane_id="p1", cwd=project_cwd)

    await handle_update(ctx, message(settings, text="привет", thread_id=EXTRA_THREAD_ID))

    assert terminal.prompts == [("p2", with_note("привет"))]


async def test_text_in_main_topic_goes_to_main_session_even_if_extra_is_newer(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    wall_clock: WallClock,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    wall_clock.advance(seconds=60)
    add_session(ctx, pane_id="p2", cwd=project_cwd, topic_number=2)

    await handle_update(ctx, message(settings, text="привет"))

    assert terminal.prompts == [("p1", with_note("привет"))]


async def test_text_in_main_topic_without_its_session_does_not_go_to_extra(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    add_session(ctx, pane_id="p2", cwd=project_cwd, topic_number=2)
    terminal.agents = [agent(pane_id="p2", cwd=project_cwd)]

    await handle_update(ctx, message(settings, text="привет"))

    assert terminal.prompts == []
    [sent] = messenger.texts
    assert (sent.thread_id, sent.rich.text, sent.keyboard) == (
        THREAD_ID,
        "Сессии нет. Ждёт отправки: 1",
        LAUNCH_BUTTON,
    )


async def test_extra_topic_without_session_keeps_text_under_its_key(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    add_session(ctx, pane_id="p1", cwd=project_cwd)

    await handle_update(ctx, message(settings, text="привет", thread_id=EXTRA_THREAD_ID))

    assert terminal.prompts == []
    assert pending_texts(ctx.state) == {f"{project_cwd} #2": [with_note("привет")]}
    [sent] = messenger.texts
    assert sent.thread_id == EXTRA_THREAD_ID
    assert sent.keyboard == launch_keyboard(thread_id=EXTRA_THREAD_ID)


async def test_screen_in_extra_topic_reads_its_pane(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    add_session(ctx, pane_id="p2", cwd=project_cwd, topic_number=2)
    terminal.screen = "экран"

    await handle_update(ctx, message(settings, text="/screen", thread_id=EXTRA_THREAD_ID))

    assert [pane_id for pane_id, _ in terminal.screen_reads] == ["p2"]
    assert [sent.thread_id for sent in messenger.texts] == [EXTRA_THREAD_ID]


async def test_launch_from_extra_topic_binds_new_pane_to_it(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    await handle_update(ctx, message(settings, text="привет", thread_id=EXTRA_THREAD_ID))
    terminal.new_tab_pane_id = "new-pane"

    await handle_update(ctx, launch_press(settings, thread_id=EXTRA_THREAD_ID))

    assert terminal.opened_tabs == [(project_cwd, "acme #2", "w1")]
    assert ctx.state.sessions["new-pane"].topic_number == 2
    assert terminal.prompts == [("new-pane", with_note("привет"))]
    assert ctx.state.pending_launch == {}

    await handle_hook_event(
        ctx,
        HookEvent(name="SessionStart", pane_id="new-pane", session_id="s9", cwd=project_cwd),
    )

    assert ctx.state.sessions["new-pane"].topic_number == 2


async def test_unknown_agent_adopted_into_topic_where_text_was_written(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    terminal.agents = [agent(pane_id="p1", cwd=project_cwd), agent(pane_id="live", cwd=project_cwd)]

    await handle_update(ctx, message(settings, text="привет", thread_id=EXTRA_THREAD_ID))

    assert ctx.state.sessions["live"].topic_number == 2
    assert terminal.prompts == [("live", with_note("привет"))]


async def test_renaming_extra_topic_updates_its_name(
    ctx: BridgeContext, settings: Settings, project_cwd: Path
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)

    await handle_update(
        ctx, topic_renamed(settings, name="acme — тесты", thread_id=EXTRA_THREAD_ID)
    )

    project = ctx.state.projects[str(project_cwd)]
    assert project.extra_topics[2].name == "acme — тесты"
    assert project.name == "acme"


async def test_restart_resumes_own_conversation_and_replies_in_its_topic(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    add_session(ctx, pane_id="p2", cwd=project_cwd, topic_number=2, session_id="s2")
    terminal.agents = [
        agent(pane_id="p1", cwd=project_cwd),
        agent(pane_id="p2", cwd=project_cwd),
    ]

    await handle_update(ctx, message(settings, text="/restart", thread_id=EXTRA_THREAD_ID))

    assert terminal.prompts == [("p2", "/exit")]
    assert terminal.started == [("p2", False, "s2")]
    assert [(sent.thread_id, sent.rich.text) for sent in messenger.texts] == [
        (EXTRA_THREAD_ID, "Claude перезапущен")
    ]


async def test_launch_resumes_last_conversation_of_topic(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    ctx.state.projects[str(project_cwd)].memory[2] = TopicMemory(pane_id="gone", session_id="s2")
    terminal.new_tab_pane_id = "new-pane"

    await handle_update(ctx, launch_press(settings, thread_id=EXTRA_THREAD_ID))

    assert terminal.started == [("new-pane", False, "s2")]
    memory = ctx.state.projects[str(project_cwd)].memory[2]
    assert memory == TopicMemory(pane_id="new-pane", session_id="s2")


async def test_launch_with_lost_conversation_forgets_it(
    ctx: BridgeContext,
    settings: Settings,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    ctx.state.projects[str(project_cwd)].memory[2] = TopicMemory(pane_id="gone", session_id="s2")
    terminal.new_tab_pane_id = "new-pane"
    terminal.start_results = [False, True]

    await handle_update(ctx, launch_press(settings, thread_id=EXTRA_THREAD_ID))

    assert terminal.started == [("new-pane", False, "s2"), ("new-pane", False, None)]
    memory = ctx.state.projects[str(project_cwd)].memory[2]
    assert memory == TopicMemory(pane_id="new-pane", session_id=None)


async def test_status_names_session_topic(
    ctx: BridgeContext,
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    project_cwd: Path,
) -> None:
    add_extra_topic(ctx, cwd=project_cwd)
    add_session(ctx, pane_id="p1", cwd=project_cwd)
    add_session(ctx, pane_id="p2", cwd=project_cwd, topic_number=2)
    terminal.agents = [
        agent(pane_id="p1", cwd=project_cwd, status="done", title="тесты"),
        agent(pane_id="p2", cwd=project_cwd, status="working", title="рефакторинг"),
        agent(pane_id="p3", cwd=project_cwd, status="idle", title="чужой"),
    ]

    await handle_update(ctx, message(settings, text="/status", thread_id=None))

    [summary] = messenger.texts
    assert summary.rich.text == (
        "acme — закончил — тесты\n"
        "acme #2 — работает — рефакторинг\n"
        "acme — закончил — чужой (без моста)\n"
        "Режим: за Mac"
    )
