from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tg_bridge.context import BridgeContext
from tg_bridge.ports import AgentInfo, TerminalError
from tg_bridge.state import BridgeState, OpenPrompt, Session, StoredQuestion
from tg_bridge.state import ExtraTopic, Project
from tg_bridge.watcher import (
    handle_session_tick,
    purge_expired_pending,
    tick_interval,
    typing_threads,
)
from tests.conftest import COLOR_QUESTION, FakeMessenger, FakeTerminal, pending, pending_texts

PANE = "p1"
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def make_agent(status: str, *, pane_id: str = PANE) -> AgentInfo:
    return AgentInfo(
        pane_id=pane_id, status=status, cwd=Path("/w/app"), title="t", workspace_id="w1"
    )


def add_session(ctx: BridgeContext, **fields: object) -> Session:
    session = Session(
        pane_id=PANE,
        session_id="s1",
        cwd=Path("/w/app"),
        started_at=datetime(2026, 11, 26, tzinfo=UTC),
        **fields,
    )
    ctx.state.sessions[PANE] = session
    return session


def add_prompt(ctx: BridgeContext, *, message_id: int = 500, kind: str = "screen") -> None:
    ctx.state.prompts[message_id] = OpenPrompt(
        message_id=message_id, thread_id=11, pane_id=PANE, kind=kind
    )


async def test_vanished_pane_survives_one_tick(
    ctx: BridgeContext, messenger: FakeMessenger
) -> None:
    session = add_session(ctx)
    add_prompt(ctx)

    await handle_session_tick(ctx, pane_id=PANE, agent=None)

    assert PANE in ctx.state.sessions
    assert (session.quiet_reason, session.quiet_ticks) == ("pane_missing", 1)
    assert 500 in ctx.state.prompts
    assert messenger.cleared_keyboards == []


async def test_pane_back_after_one_missing_tick_resets_counter(ctx: BridgeContext) -> None:
    session = add_session(ctx)
    await handle_session_tick(ctx, pane_id=PANE, agent=None)

    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("idle"))
    await handle_session_tick(ctx, pane_id=PANE, agent=None)

    assert PANE in ctx.state.sessions
    assert session.quiet_ticks == 1


async def test_vanished_pane_is_forgotten_and_buttons_removed(
    ctx: BridgeContext, messenger: FakeMessenger
) -> None:
    add_session(ctx)
    add_prompt(ctx)
    for _ in range(2):
        await handle_session_tick(ctx, pane_id=PANE, agent=None)
    assert PANE not in ctx.state.sessions
    assert ctx.state.prompts == {}
    assert messenger.cleared_keyboards == [500]
    assert ctx.store.load().sessions == {}


async def test_missing_session_is_ignored(ctx: BridgeContext, messenger: FakeMessenger) -> None:
    await handle_session_tick(ctx, pane_id=PANE, agent=None)
    assert messenger.calls == []
    assert not ctx.settings.state_path.exists()


async def test_turn_without_stop_is_reported_after_two_quiet_ticks(
    ctx: BridgeContext, messenger: FakeMessenger
) -> None:
    session = add_session(ctx, open_turns=1, led_by_telegram=True)
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("idle"))
    assert messenger.texts == []
    assert session.quiet_ticks == 1
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("idle"))
    assert [sent.rich.text for sent in messenger.texts] == ["Ход завершён без ответа"]
    assert session.open_turns == 0
    assert session.quiet_ticks == 0
    assert ctx.store.load().sessions[PANE].open_turns == 0


async def test_working_pane_resets_quiet_counter(
    ctx: BridgeContext, messenger: FakeMessenger
) -> None:
    session = add_session(ctx, open_turns=1, led_by_telegram=True)
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("done"))
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("working"))
    assert session.quiet_ticks == 0
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("done"))
    assert messenger.texts == []
    assert session.open_turns == 1


async def test_turn_without_stop_is_silent_at_mac(
    ctx: BridgeContext, messenger: FakeMessenger
) -> None:
    session = add_session(ctx, open_turns=1)
    for _ in range(2):
        await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("idle"))
    assert messenger.texts == []
    assert session.open_turns == 0


async def test_blocked_without_hook_gets_screen_keypad(
    ctx: BridgeContext, messenger: FakeMessenger, terminal: FakeTerminal
) -> None:
    add_session(ctx, led_by_telegram=True)
    terminal.screen = "Do you want to proceed?\n1. Yes\n2. No"
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    assert messenger.texts == []
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    assert len(messenger.texts) == 1
    assert "Do you want to proceed?" in messenger.texts[0].rich.text
    assert messenger.texts[0].keyboard is not None
    assert [prompt.kind for prompt in ctx.state.prompts.values()] == ["screen"]
    # Запись о снимке жива, поэтому повторно он не уходит.
    for _ in range(3):
        await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    assert len(messenger.texts) == 1


@pytest.mark.parametrize(
    "screen",
    [pytest.param(None, id="no_pane"), pytest.param("  \n", id="blank_screen")],
)
async def test_blocked_with_empty_screen_sends_nothing(
    ctx: BridgeContext, messenger: FakeMessenger, terminal: FakeTerminal, screen: str | None
) -> None:
    session = add_session(ctx, led_by_telegram=True)
    terminal.screen = screen
    for _ in range(2):
        await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    assert messenger.texts == []
    assert session.quiet_ticks == 0


async def test_blocked_at_mac_does_not_read_or_send(
    ctx: BridgeContext, messenger: FakeMessenger, terminal: FakeTerminal
) -> None:
    add_session(ctx)
    for _ in range(2):
        await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    assert messenger.texts == []
    assert terminal.screen_reads == []


async def test_blocked_with_known_question_is_not_duplicated(
    ctx: BridgeContext, messenger: FakeMessenger, terminal: FakeTerminal
) -> None:
    session = add_session(
        ctx,
        led_by_telegram=True,
        open_question=StoredQuestion(tool_name="AskUserQuestion", tool_input=COLOR_QUESTION),
    )
    add_prompt(ctx, kind="question")
    for _ in range(3):
        await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    assert messenger.texts == []
    assert terminal.screen_reads == []
    assert session.quiet_ticks == 0
    assert 500 in ctx.state.prompts


async def test_unblocked_pane_loses_buttons(ctx: BridgeContext, messenger: FakeMessenger) -> None:
    session = add_session(
        ctx,
        open_question=StoredQuestion(tool_name="AskUserQuestion", tool_input=COLOR_QUESTION),
    )
    add_prompt(ctx, kind="question")
    for _ in range(2):
        await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("working"))
    assert ctx.state.prompts == {}
    assert session.open_question is None
    assert messenger.cleared_keyboards == [500]
    assert ctx.store.load().sessions[PANE].open_question is None


async def test_fresh_question_survives_one_stale_working_tick(
    ctx: BridgeContext, messenger: FakeMessenger
) -> None:
    session = add_session(
        ctx,
        open_question=StoredQuestion(tool_name="AskUserQuestion", tool_input=COLOR_QUESTION),
    )
    add_prompt(ctx, kind="question")
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("working"))
    assert 500 in ctx.state.prompts
    assert session.open_question is not None
    assert messenger.cleared_keyboards == []
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("working"))
    assert 500 in ctx.state.prompts
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("working"))
    assert ctx.state.prompts == {}
    assert session.open_question is None


async def test_reason_change_restarts_counter(
    ctx: BridgeContext, messenger: FakeMessenger, terminal: FakeTerminal
) -> None:
    session = add_session(ctx, open_turns=1, led_by_telegram=True)
    terminal.screen = "Proceed?"
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("idle"))
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    assert messenger.texts == []
    assert (session.quiet_reason, session.quiet_ticks) == ("blocked_without_question", 1)
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    assert len(messenger.texts) == 1
    assert messenger.texts[0].keyboard is not None


async def test_failed_send_keeps_turn_open_and_retries(
    ctx: BridgeContext, messenger: FakeMessenger, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = add_session(ctx, open_turns=1, led_by_telegram=True)
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("idle"))
    original = messenger.send_text

    async def broken(**kwargs: object) -> int:
        raise RuntimeError("сеть")

    monkeypatch.setattr(messenger, "send_text", broken)
    with pytest.raises(RuntimeError):
        await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("idle"))
    assert session.open_turns == 1
    assert ctx.store.load().sessions[PANE].quiet_ticks == 2
    monkeypatch.setattr(messenger, "send_text", original)
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("idle"))
    assert [sent.rich.text for sent in messenger.texts] == ["Ход завершён без ответа"]
    assert ctx.store.load().sessions[PANE].open_turns == 0


async def test_read_screen_error_leaves_disk_consistent(
    ctx: BridgeContext, terminal: FakeTerminal
) -> None:
    session = add_session(ctx, led_by_telegram=True)
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    terminal.read_screen_error = TerminalError("нет связи")
    with pytest.raises(TerminalError):
        await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))
    stored = ctx.store.load().sessions[PANE]
    assert (stored.quiet_reason, stored.quiet_ticks) == (session.quiet_reason, session.quiet_ticks)
    assert session.quiet_ticks == 2


async def test_unchanged_tick_does_not_save(ctx: BridgeContext) -> None:
    add_session(ctx)
    await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("idle"))
    assert not ctx.settings.state_path.exists()


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        pytest.param(BridgeState(away=True), 3.0, id="away"),
        pytest.param(
            BridgeState(
                sessions={
                    PANE: Session(
                        pane_id=PANE,
                        session_id="s",
                        cwd=Path("/w"),
                        started_at=datetime(2026, 11, 26, tzinfo=UTC),
                        led_by_telegram=True,
                    )
                }
            ),
            3.0,
            id="telegram_led_pane",
        ),
        pytest.param(
            BridgeState(
                prompts={1: OpenPrompt(message_id=1, thread_id=2, pane_id=PANE, kind="plan")}
            ),
            3.0,
            id="open_prompt",
        ),
        pytest.param(
            BridgeState(pending_launch={"5": pending("hi", created_at=NOW)}),
            3.0,
            id="pending_launch",
        ),
        pytest.param(BridgeState(pending_launch={"5": []}), 15.0, id="empty_pending_launch"),
        pytest.param(
            BridgeState(
                sessions={
                    PANE: Session(
                        pane_id=PANE,
                        session_id="s",
                        cwd=Path("/w"),
                        started_at=datetime(2026, 11, 26, tzinfo=UTC),
                    )
                }
            ),
            15.0,
            id="idle_at_mac",
        ),
    ],
)
def test_tick_interval(state: BridgeState, expected: float) -> None:
    assert tick_interval(state) == expected


def test_purge_expired_pending_keeps_fresh_texts() -> None:
    old = NOW - timedelta(minutes=31)
    state = BridgeState(
        pending_launch={
            "/w/a": [*pending("старый", created_at=old), *pending("свежий", created_at=NOW)],
            "/w/b": pending("старый б", created_at=old),
        }
    )

    removed = purge_expired_pending(state, now=NOW)

    assert removed == 2
    assert pending_texts(state) == {"/w/a": ["свежий"]}


def test_tick_interval_slows_down_after_purge() -> None:
    state = BridgeState(
        pending_launch={"/w/a": pending("старый", created_at=NOW - timedelta(minutes=31))}
    )
    assert tick_interval(state) == 3.0

    purge_expired_pending(state, now=NOW)

    assert tick_interval(state) == 15.0


@pytest.mark.parametrize(
    ("known", "reported", "expected"),
    [
        pytest.param(None, "tg-search", "tg-search", id="learned"),
        pytest.param("old-name", "tg-search", "tg-search", id="renamed_in_rex"),
        pytest.param("tg-search", "", None, id="terminal_without_labels"),
    ],
)
async def test_tick_keeps_rex_session_label_current(
    ctx: BridgeContext, known: str | None, reported: str, expected: str | None
) -> None:
    session = add_session(ctx, label=known)
    agent = make_agent("idle").model_copy(update={"label": reported})

    await handle_session_tick(ctx, pane_id=PANE, agent=agent)

    assert session.label == expected
    assert ctx.store.load().sessions[PANE].label == expected


@pytest.mark.parametrize(
    ("kind", "expected_cleared"),
    [
        pytest.param("command", [], id="command_screen_survives"),
        pytest.param("screen", [500], id="dialog_screen_is_closed"),
    ],
)
async def test_keypad_of_pane_that_is_not_blocked(
    ctx: BridgeContext, messenger: FakeMessenger, kind: str, expected_cleared: list[int]
) -> None:
    add_session(ctx)
    add_prompt(ctx, kind=kind)

    for _ in range(3):
        await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("done"))

    assert messenger.cleared_keyboards == expected_cleared
    assert (500 in ctx.state.prompts) is (kind == "command")


async def test_real_dialog_after_command_screen_is_not_duplicated(
    ctx: BridgeContext, messenger: FakeMessenger, terminal: FakeTerminal
) -> None:
    ctx.state.away = True
    add_session(ctx)
    add_prompt(ctx, kind="command")
    terminal.screen = "Do you want to proceed?"

    for _ in range(3):
        await handle_session_tick(ctx, pane_id=PANE, agent=make_agent("blocked"))

    assert messenger.texts == []


@pytest.mark.parametrize(
    ("status", "away", "led_by_telegram", "project_known", "expected"),
    [
        pytest.param("working", True, False, True, {11}, id="away"),
        pytest.param("working", False, True, True, {11}, id="turn_led_from_telegram"),
        pytest.param("working", False, False, True, set(), id="user_at_mac"),
        pytest.param("done", True, True, True, set(), id="turn_finished"),
        pytest.param("blocked", True, True, True, set(), id="waits_for_answer"),
        pytest.param("working", True, True, False, set(), id="session_without_topic"),
    ],
)
def test_typing_threads(
    ctx: BridgeContext,
    status: str,
    away: bool,
    led_by_telegram: bool,
    project_known: bool,
    expected: set[int],
) -> None:
    ctx.state.away = away
    add_session(ctx, led_by_telegram=led_by_telegram)
    if project_known:
        ctx.state.projects["/w/app"] = Project(cwd=Path("/w/app"), name="app", thread_id=11)

    assert typing_threads(ctx.state, agents={PANE: make_agent(status)}) == expected


def test_typing_is_shown_once_per_topic_and_not_for_closed_pane(ctx: BridgeContext) -> None:
    ctx.state.away = True
    ctx.state.projects["/w/app"] = Project(cwd=Path("/w/app"), name="app", thread_id=11)
    add_session(ctx)
    for pane_id in ("p2", "p3"):
        ctx.state.sessions[pane_id] = ctx.state.sessions[PANE].model_copy(update={"pane_id": pane_id})
    agents = {PANE: make_agent("working"), "p2": make_agent("working", pane_id="p2")}

    assert typing_threads(ctx.state, agents=agents) == {11}


async def test_missing_pane_keeps_session_id_in_topic(ctx: BridgeContext) -> None:
    cwd = Path("/w/app")
    ctx.state.projects[str(cwd)] = Project(
        cwd=cwd, name="app", thread_id=11, extra_topics={2: ExtraTopic(thread_id=12, name="app #2")}
    )
    add_session(ctx)
    ctx.state.sessions["p2"] = Session(
        pane_id="p2", session_id="s2", cwd=cwd, started_at=NOW, topic_number=2
    )

    for _ in range(2):
        for pane_id in (PANE, "p2"):
            await handle_session_tick(ctx, pane_id=pane_id, agent=None)

    assert ctx.state.sessions == {}
    memory = ctx.state.projects[str(cwd)].memory
    assert (memory[1].pane_id, memory[1].session_id) == (PANE, "s1")
    assert (memory[2].pane_id, memory[2].session_id) == ("p2", "s2")


def test_typing_shown_in_session_topic(ctx: BridgeContext) -> None:
    ctx.state.projects["/w/app"] = Project(
        cwd=Path("/w/app"),
        name="app",
        thread_id=11,
        extra_topics={2: ExtraTopic(thread_id=12, name="app #2")},
    )
    add_session(ctx, led_by_telegram=True, topic_number=2)

    assert typing_threads(ctx.state, agents={PANE: make_agent("working")}) == {12}
