"""Наблюдатель за панелями: ловит то, о чём хуки Claude Code не сообщают.

Хук не срабатывает, если ход оборвали без `Stop` или диалог появился без события, и когда
панель закрыли. Поэтому состояние панели из Rex сверяется с состоянием моста.
"""

from datetime import datetime

from tg_bridge.context import BridgeContext
from tg_bridge.ports import AgentInfo
from tg_bridge.prompts import build_screen, close_prompts, close_question, post_prompt
from tg_bridge.richtext import plain
from tg_bridge.routing import should_forward
from tg_bridge.state import BridgeState, Session
from tg_bridge.topics import topic_thread_id

FAST_INTERVAL = 3.0
SLOW_INTERVAL = 15.0
QUIET_TICKS = 2

TURN_WITHOUT_STOP = "turn_without_stop"
BLOCKED_WITHOUT_QUESTION = "blocked_without_question"
QUESTION_NOT_BLOCKED = "question_not_blocked"
PANE_MISSING = "pane_missing"
TURN_WITHOUT_ANSWER = "Ход завершён без ответа"


def tick_interval(state: BridgeState) -> float:
    watching = (
        state.away
        or any(session.led_by_telegram for session in state.sessions.values())
        or bool(state.prompts)
        or any(state.pending_launch.values())
    )
    return FAST_INTERVAL if watching else SLOW_INTERVAL


def typing_threads(state: BridgeState, *, agents: dict[str, AgentInfo]) -> set[int]:
    """Темы, где Claude сейчас работает над ходом, ответ на который придёт в Telegram.

    Индикатор «печатает…» держится около 5 секунд, поэтому его обновляет каждый быстрый проход."""
    threads: set[int] = set()
    for session in state.sessions.values():
        agent = agents.get(session.pane_id)
        project = state.projects.get(str(session.cwd))
        thread_id = (
            topic_thread_id(project, topic_number=session.topic_number)
            if project is not None
            else None
        )
        if (
            agent is not None
            and agent.status == "working"
            and thread_id is not None
            and should_forward(away=state.away, led_by_telegram=session.led_by_telegram)
        ):
            threads.add(thread_id)
    return threads


def purge_expired_pending(state: BridgeState, *, now: datetime) -> int:
    """Убирает устаревшие отложенные тексты и возвращает их число.

    Списки меняются на месте: доставка по кнопке держит ссылку на список проекта.
    """
    removed = 0
    for key, items in list(state.pending_launch.items()):
        fresh = [item for item in items if not item.expired(now=now)]
        removed += len(items) - len(fresh)
        items[:] = fresh
        if not items:
            del state.pending_launch[key]
    return removed


async def handle_session_tick(ctx: BridgeContext, *, pane_id: str, agent: AgentInfo | None) -> None:
    session = ctx.state.sessions.get(pane_id)
    # Сессию могли убрать, пока задание стояло в очереди проекта.
    if session is None:
        return
    before = ctx.state.model_dump_json()
    try:
        if agent is None:
            # Список Rex может на тик отстать от только что открытой панели.
            if _count_quiet(session, reason=PANE_MISSING) >= QUIET_TICKS:
                await close_prompts(ctx, pane_id=pane_id)
                ctx.forget_session(pane_id=pane_id)
        else:
            # Сессию Rex могли переименовать, а подхваченная сессия имени ещё не знает.
            session.label = agent.label or None
            await _watch_pane(ctx, session=session, agent=agent)
    finally:
        # Сбой отправки не должен оставить на диске состояние, которое разошлось с памятью.
        if ctx.state.model_dump_json() != before:
            ctx.save()


def _count_quiet(session: Session, *, reason: str) -> int:
    """Число тиков подряд с этой причиной, включая текущий."""
    if reason == session.quiet_reason:
        session.quiet_ticks += 1
    else:
        session.quiet_reason = reason
        session.quiet_ticks = 1
    return session.quiet_ticks


def _quiet_reason(ctx: BridgeContext, *, session: Session, agent: AgentInfo) -> str | None:
    prompts = [prompt for prompt in ctx.state.prompts.values() if prompt.pane_id == session.pane_id]
    has_prompts = bool(prompts)
    # Экран после слэш-команды живёт и без blocked: панель команды терминал ожиданием не считает.
    has_dialogs = any(prompt.kind != "command" for prompt in prompts)
    if agent.status != "blocked" and (has_dialogs or session.open_question is not None):
        return QUESTION_NOT_BLOCKED
    # Снимок экрана тоже запись в prompts: пока она жива, повторно его не шлём.
    if agent.status == "blocked" and session.open_question is None and not has_prompts:
        return BLOCKED_WITHOUT_QUESTION
    if session.open_turns > 0 and agent.status in ("idle", "done"):
        return TURN_WITHOUT_STOP
    return None


async def _watch_pane(ctx: BridgeContext, *, session: Session, agent: AgentInfo) -> None:
    reason = _quiet_reason(ctx, session=session, agent=agent)
    if reason is None:
        session.quiet_reason = None
        session.quiet_ticks = 0
        return
    # Пауза отсеивает гонку с хуком: PreToolUse приходит раньше, чем Rex покажет blocked.
    if _count_quiet(session, reason=reason) < QUIET_TICKS:
        return

    forward = should_forward(away=ctx.state.away, led_by_telegram=session.led_by_telegram)
    pane_id = session.pane_id
    # Счётчик и причина сбрасываются после успеха: при сбое правило сработает на следующем тике.
    if reason == QUESTION_NOT_BLOCKED:
        await close_question(ctx, session=session)
    elif reason == TURN_WITHOUT_STOP:
        if forward:
            await ctx.send_to_topic(
                cwd=session.cwd,
                topic_number=session.topic_number,
                rich=plain(TURN_WITHOUT_ANSWER),
            )
        session.open_turns = 0
    elif forward:
        screen = await ctx.terminal.read_screen(pane_id=pane_id)
        if screen and screen.strip():
            await post_prompt(ctx, session, build_screen(pane_id=pane_id, screen=screen))
    session.quiet_reason = None
    session.quiet_ticks = 0
