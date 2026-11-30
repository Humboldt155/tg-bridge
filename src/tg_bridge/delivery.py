from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from tg_bridge.context import BridgeContext
from tg_bridge.ports import AgentInfo, Button, Keyboard, PromptOutcome, TerminalError
from tg_bridge.prompts import (
    build_screen,
    close_prompts,
    encode_launch,
    input_box_visible,
    post_prompt,
)
from tg_bridge.richtext import RichText, monospace, pack_messages, plain
from tg_bridge.topics import pending_key, session_for_topic
from tg_bridge.state import PendingText, Session

PENDING_PROMPTS_LIMIT = 20

ADOPTED_WARNING = (
    "Сессия найдена в Rex, но мосту о себе не сообщала. "
    "Если ответа не будет — перезапусти её"
)


def launch_keyboard(*, thread_id: int, text: str = "Запустить") -> Keyboard:
    """Кнопка запуска; она же «Повторить»: при живой сессии обработчик просто досылает отложенное."""
    return [[Button(text=text, data=encode_launch(thread_id=thread_id))]]


class _Attempt(BaseModel):
    outcome: PromptOutcome
    session: Session | None
    agent: AgentInfo | None
    adopted: bool


async def _attempt(ctx: BridgeContext, *, cwd: Path, topic_number: int, text: str) -> _Attempt:
    """Одна попытка передать текст; ответы в тему — на совести вызывающего."""
    agents = {agent.pane_id: agent for agent in await ctx.terminal.list_agents()}
    session = session_for_topic(ctx.state, cwd=cwd, topic_number=topic_number)
    adopted = False
    if session is None:
        session = adopt_live_agent(ctx, cwd=cwd, topic_number=topic_number, agents=agents)
        adopted = session is not None
    if session is None:
        return _Attempt(outcome=PromptOutcome.MISSING, session=None, agent=None, adopted=False)
    # Состояние нужно только для реакции: список Rex может отстать от свежей панели,
    # поэтому о пропаже панели судим по ответу prompt.
    outcome = await ctx.terminal.prompt(pane_id=session.pane_id, text=text)
    if outcome is PromptOutcome.MISSING:
        ctx.forget_session(pane_id=session.pane_id)
    return _Attempt(
        outcome=outcome, session=session, agent=agents.get(session.pane_id), adopted=adopted
    )


async def deliver_text(
    ctx: BridgeContext, *, cwd: Path, topic_number: int, text: str, message_id: int | None
) -> None:
    """Передаёт готовый текст в сессию темы и ждёт его в UserPromptSubmit."""
    await deliver_prompt(
        ctx,
        cwd=cwd,
        topic_number=topic_number,
        text=text,
        message_id=message_id,
        keep_if_missing=True,
    )


async def deliver_prompt(
    ctx: BridgeContext,
    *,
    cwd: Path,
    topic_number: int,
    text: str,
    message_id: int | None,
    keep_if_missing: bool,
) -> Session | None:
    """`keep_if_missing=False` — для команд Claude Code: без сессии их не откладываем.

    Возвращает сессию, которая приняла текст; None — текст в панель не попал."""
    thread_id = await ctx.ensure_topic(cwd=cwd, topic_number=topic_number)
    try:
        attempt = await _attempt(ctx, cwd=cwd, topic_number=topic_number, text=text)
    except TerminalError as error:
        await reply_in_topic(
            ctx,
            cwd=cwd,
            topic_number=topic_number,
            rich=plain(f"Не удалось передать сообщение: {error}"),
            message_id=message_id,
        )
        return None

    session = attempt.session
    match attempt.outcome:
        case PromptOutcome.MISSING:
            # Команды Claude Code (/clear, /model) относятся к той сессии, которой уже нет:
            # кнопка «Запустить» досылает только обычные тексты.
            if keep_if_missing:
                ctx.state.pending_launch.setdefault(
                    pending_key(cwd=cwd, topic_number=topic_number), []
                ).append(PendingText(text=text, created_at=ctx.now()))
            await reply_in_topic(
                ctx,
                cwd=cwd,
                topic_number=topic_number,
                rich=plain(_no_session_text(ctx, cwd=cwd, topic_number=topic_number)),
                message_id=message_id,
                keyboard=launch_keyboard(thread_id=thread_id),
            )
            return None
        case PromptOutcome.BLOCKED:
            assert session is not None
            await reply_in_topic(
                ctx,
                cwd=cwd,
                topic_number=topic_number,
                rich=plain("Панель ждёт ответа"),
                message_id=message_id,
            )
            await post_screen(ctx, session=session)
        case PromptOutcome.ACCEPTED:
            assert session is not None
            mark_led_by_telegram(session=session, text=text)
            if message_id is not None:
                agent = attempt.agent
                emoji = "✍" if agent is not None and agent.status == "working" else "👀"
                await ctx.messenger.set_reaction(message_id=message_id, emoji=emoji)
            if keep_if_missing:
                # Обычный текст начинает ход: «печатает…» видно сразу, до первого прохода наблюдателя.
                await ctx.messenger.send_typing(thread_id=thread_id)
    if attempt.adopted:
        await reply_in_topic(
            ctx,
            cwd=cwd,
            topic_number=topic_number,
            rich=plain(ADOPTED_WARNING),
            message_id=message_id,
        )
    return session if attempt.outcome is PromptOutcome.ACCEPTED else None


def _no_session_text(ctx: BridgeContext, *, cwd: Path, topic_number: int) -> str:
    now = ctx.now()
    key = pending_key(cwd=cwd, topic_number=topic_number)
    waiting = sum(not item.expired(now=now) for item in ctx.state.pending_launch.get(key, []))
    return f"Сессии нет. Ждёт отправки: {waiting}" if waiting else "Сессии нет"


async def deliver_pending(ctx: BridgeContext, *, cwd: Path, topic_number: int) -> None:
    """Досылает отложенные тексты темы по порядку. Текст уходит из списка только после
    ACCEPTED: при первой неудаче доставка останавливается, остаток ждёт кнопки «Повторить».
    Устаревшие тексты не отправляются."""
    thread_id = await ctx.ensure_topic(cwd=cwd, topic_number=topic_number)
    key = pending_key(cwd=cwd, topic_number=topic_number)
    pending = ctx.state.pending_launch.get(key, [])
    now = ctx.now()

    async def notify(rich: RichText, *, keyboard: Keyboard | None = None) -> None:
        await ctx.send_to_topic(cwd=cwd, topic_number=topic_number, rich=rich, keyboard=keyboard)

    expired = [item for item in pending if item.expired(now=now)]
    if expired:
        pending[:] = [item for item in pending if not item.expired(now=now)]
        await notify(plain(f"Устаревших сообщений не отправлено: {len(expired)}"))
    retry = launch_keyboard(thread_id=thread_id, text="Повторить")
    while pending:
        # Список могут почистить, пока ждём Rex: убираем именно отправленный текст.
        item = pending[0]
        try:
            attempt = await _attempt(ctx, cwd=cwd, topic_number=topic_number, text=item.text)
        except TerminalError as error:
            await notify(plain(f"Не удалось передать сообщение: {error}"), keyboard=retry)
            return
        session = attempt.session
        match attempt.outcome:
            case PromptOutcome.ACCEPTED:
                assert session is not None
                if item in pending:
                    pending.remove(item)
                mark_led_by_telegram(session=session, text=item.text)
                if attempt.adopted:
                    await notify(plain(ADOPTED_WARNING))
            case PromptOutcome.BLOCKED:
                assert session is not None
                await notify(plain("Панель ждёт ответа"), keyboard=retry)
                await post_screen(ctx, session=session)
                return
            case PromptOutcome.MISSING:
                await notify(
                    plain(_no_session_text(ctx, cwd=cwd, topic_number=topic_number)),
                    keyboard=launch_keyboard(thread_id=thread_id),
                )
                return
    ctx.state.pending_launch.pop(key, None)


def mark_led_by_telegram(*, session: Session, text: str | None) -> None:
    """Панель приняла ввод из темы. Признак ставим сразу: UserPromptSubmit может не прийти,
    если Claude Code вложил сообщение в идущий ход. `text=None` — ввод не станет ходом.

    У сессии без session_id хук ещё ни разу не сообщал о себе (подхваченная или только что
    запущенная панель): может быть, хуков там нет вовсе, и признак тогда не сбросится никогда.
    Его поставит UserPromptSubmit, когда хук заработает."""
    if session.session_id:
        session.led_by_telegram = True
    if text is None:
        return
    # UserPromptSubmit сравнивает по prompt.strip(): храним в том же виде.
    session.pending_prompts.append(text.strip())
    # Записи, для которых ход так и не пришёл, иначе копились бы без конца.
    del session.pending_prompts[:-PENDING_PROMPTS_LIMIT]


def adopt_live_agent(
    ctx: BridgeContext, *, cwd: Path, topic_number: int, agents: dict[str, AgentInfo]
) -> Session | None:
    """Живой агент проекта, о котором мост не знает, — чтобы не открыть вторую сессию рядом.
    Он становится сессией той темы, где его искали.

    Хук сессии с --channels молчит, поэтому такой агент всегда «неизвестен»: проекты из
    no_adopt_cwds не подхватываем, иначе текст темы напечатался бы в чужую сессию.
    """
    if cwd in ctx.settings.no_adopt_cwds:
        return None
    for agent in agents.values():
        if agent.cwd == cwd and agent.pane_id not in ctx.state.sessions:
            session = Session(
                pane_id=agent.pane_id,
                session_id="",
                cwd=cwd,
                started_at=ctx.now(),
                topic_number=topic_number,
            )
            ctx.state.sessions[agent.pane_id] = session
            return session
    return None


async def reply_in_topic(
    ctx: BridgeContext,
    *,
    cwd: Path,
    topic_number: int,
    rich: RichText,
    message_id: int | None,
    keyboard: Keyboard | None = None,
) -> None:
    if message_id is None:
        await ctx.send_to_topic(cwd=cwd, topic_number=topic_number, rich=rich, keyboard=keyboard)
        return
    # Пользователь только что написал в эту тему, значит, она есть: TopicMissing не ждём.
    thread_id = await ctx.ensure_topic(cwd=cwd, topic_number=topic_number)
    await ctx.messenger.send_text(
        thread_id=thread_id, rich=rich, keyboard=keyboard, reply_to=message_id
    )


async def send_screen(
    ctx: BridgeContext, *, cwd: Path, topic_number: int, pane_id: str, message_id: int | None
) -> bool:
    """False — панели нет. Пустой экран не отправляем: Telegram не примет пустое сообщение."""
    screen = await ctx.terminal.read_screen(pane_id=pane_id)
    if screen is None:
        return False
    if screen.strip():
        # Широкая панель даёт больше 4096 единиц UTF-16: режем на несколько сообщений.
        for part in pack_messages([monospace(screen)]):
            await reply_in_topic(
                ctx, cwd=cwd, topic_number=topic_number, rich=part, message_id=message_id
            )
    return True


async def post_screen(
    ctx: BridgeContext, *, session: Session, kind: Literal["screen", "command"] = "screen"
) -> bool:
    """Экран панели с клавиатурой, чтобы ответить на её диалог. False — панели нет."""
    screen = await ctx.terminal.read_screen(pane_id=session.pane_id)
    if screen is None:
        return False
    if screen.strip():
        await post_prompt(
            ctx, session, build_screen(pane_id=session.pane_id, screen=screen, kind=kind)
        )
    return True


async def post_command_screen(
    ctx: BridgeContext, *, session: Session, only_dialog: bool
) -> bool:
    """Экран после слэш-команды. Диалог или панель команды (`/model`, `/usage`) терминал
    ожиданием ответа не считает, поэтому сам мост о них не узнает. False — панели нет.

    `only_dialog` — прислать экран, только если команда открыла диалог или панель: команда,
    которая выполнилась сразу, оставляет на экране поле ввода."""
    screen = await ctx.terminal.read_screen(pane_id=session.pane_id)
    if screen is None:
        return False
    # Клавиатура под прежним экраном команды нажимала бы клавиши уже в новой панели.
    await close_prompts(ctx, pane_id=session.pane_id, kind="command")
    if screen.strip() and not (only_dialog and input_box_visible(screen)):
        await post_prompt(
            ctx, session, build_screen(pane_id=session.pane_id, screen=screen, kind="command")
        )
    return True
