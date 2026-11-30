import asyncio
import logging
import stat
from pathlib import Path

from tg_bridge.context import BridgeContext
from tg_bridge.events import HookEvent, SendFileRequest
from tg_bridge.ports import TerminalError, TopicMissing
from tg_bridge.prompts import (
    PROMPT_TOOLS,
    build_stored,
    close_prompts,
    close_question,
    post_prompt,
)
from tg_bridge.richtext import (
    FILE_THRESHOLD,
    MESSAGE_LIMIT,
    concat,
    pack_messages,
    plain,
    render_blocks,
    utf16_len,
)
from tg_bridge.routing import (
    classify_prompt,
    consume_pending,
    nearest_project_cwd,
    session_header,
    should_forward,
)
from tg_bridge.state import Session, StoredQuestion
from tg_bridge.telegram_api import TelegramError
from tg_bridge.topics import pick_topic, remember, topic_title

LINE_BREAK = "\n"
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_CAPTION = 1024
FAILURE_DETAIL_LIMIT = 200

logger = logging.getLogger(__name__)


async def handle_hook_event(ctx: BridgeContext, event: HookEvent) -> None:
    try:
        session = ctx.state.sessions.get(event.pane_id)
        if session is None and event.name != "SessionEnd":
            session = await _register_session(ctx, event=event)
        if session is not None:
            # Первое же событие хука показывает, что хук этой сессии работает.
            if event.session_id and not session.session_id:
                session.session_id = event.session_id
            match event.name:
                case "SessionStart":
                    await _on_session_start(ctx, session=session, event=event)
                case "SessionEnd":
                    # Диалоги прежней сессии закрыты: кнопки не должны нажать что-то у новой.
                    await close_question(ctx, session=session)
                    # После /clear Claude Code сразу шлёт SessionStart в ту же панель:
                    # сессию сохраняем, чтобы тема, ведущий и последний ответ пережили очистку.
                    if event.reason != "clear":
                        ctx.forget_session(pane_id=event.pane_id)
                case "UserPromptSubmit":
                    await _on_user_prompt(ctx, session=session, event=event)
                case "PreToolUse" if event.tool_name in PROMPT_TOOLS:
                    await _on_tool_prompt(ctx, session=session, event=event)
                case "PermissionRequest" if (
                    event.tool_name is not None and event.tool_name not in PROMPT_TOOLS
                ):
                    await _on_tool_prompt(ctx, session=session, event=event)
                case "PostToolUse" if (
                    session.open_question is not None
                    and session.open_question.tool_name == event.tool_name
                ):
                    # PostToolUse чужого инструмента (фоновый субагент, параллельный вызов)
                    # приходит, пока вопрос ещё на экране.
                    await close_question(ctx, session=session)
                case "Stop":
                    await close_question(ctx, session=session)
                    await _on_stop(ctx, session=session, event=event)
    finally:
        _remember_topic(ctx, pane_id=event.pane_id)
        # Сохраняем и при сбое отправки: память уже изменена, диск не должен отставать.
        ctx.save()


def _remember_topic(ctx: BridgeContext, *, pane_id: str) -> None:
    """После /clear у сессии новый session_id: кнопка «Запустить» должна продолжить его."""
    session = ctx.state.sessions.get(pane_id)
    if session is None:
        return
    project = ctx.state.projects.get(str(session.cwd))
    if project is not None:
        remember(project, session=session)


async def _register_session(ctx: BridgeContext, *, event: HookEvent) -> Session:
    """Мост мог не работать в момент SessionStart: регистрируем по первому событию."""
    cwd = event.cwd
    if event.name != "SessionStart":
        # Claude мог уйти в подпапку проекта: тема остаётся у проекта, новую не заводим.
        cwd = (
            nearest_project_cwd(
                cwd=event.cwd,
                projects=(project.cwd for project in ctx.state.projects.values()),
            )
            or event.cwd
        )
    session = Session(
        pane_id=event.pane_id,
        session_id=event.session_id,
        cwd=cwd,
        started_at=ctx.now(),
    )
    project = await ctx.ensure_project(cwd=cwd)
    session.topic_number = pick_topic(ctx.state, project=project, pane_id=event.pane_id)
    ctx.state.sessions[event.pane_id] = session
    await ctx.ensure_topic(cwd=cwd, topic_number=session.topic_number)
    return session


async def _on_session_start(ctx: BridgeContext, *, session: Session, event: HookEvent) -> None:
    # Новая сессия в панели (после /clear или новый claude) не знает прежних диалогов.
    await close_question(ctx, session=session)
    session.session_id = event.session_id
    # После компакции Claude Code может сообщить cwd подпапки проекта: сессия и тема
    # остаются у проекта, иначе появилась бы тема подпапки.
    if not event.cwd.is_relative_to(session.cwd):
        session.cwd = event.cwd
        # Тема прежнего проекта сессии больше не принадлежит.
        new_project = await ctx.ensure_project(cwd=session.cwd)
        session.topic_number = pick_topic(ctx.state, project=new_project, pane_id=session.pane_id)
    session.open_turns = 0
    project = await ctx.ensure_project(cwd=session.cwd)
    await ctx.ensure_topic(cwd=session.cwd, topic_number=session.topic_number)
    # Имя сессии Rex нужно для подписи ответов, сессия Rex — для кнопки «Запустить».
    # Это необязательно: сбой Rex не должен мешать регистрации сессии.
    try:
        agents = await ctx.terminal.list_agents()
    except TerminalError as error:
        logger.warning("Не удалось обновить workspace проекта %s: %s", session.cwd, error)
        return
    agent = next((agent for agent in agents if agent.pane_id == event.pane_id), None)
    if agent is not None:
        project.workspace_id = agent.workspace_id
        session.label = agent.label or None


async def _on_user_prompt(ctx: BridgeContext, *, session: Session, event: HookEvent) -> None:
    prompt = event.prompt or ""
    session.open_turns += 1
    kind = classify_prompt(prompt=prompt, pending=session.pending_prompts)
    if kind != "system":
        # Новый ход: прежние диалоги панели закрыты, в том числе через Esc без Stop.
        await close_question(ctx, session=session)
    match kind:
        case "telegram":
            session.led_by_telegram = True
            session.pending_prompts = consume_pending(
                prompt=prompt, pending=session.pending_prompts
            )
        case "terminal":
            ctx.state.return_to_terminal()
        case "system":
            pass


async def _on_tool_prompt(ctx: BridgeContext, *, session: Session, event: HookEvent) -> None:
    assert event.tool_name is not None
    question = StoredQuestion(tool_name=event.tool_name, tool_input=event.tool_input or {})
    # Старая кнопка «Да» под прежним сообщением одобрила бы уже этот диалог.
    await close_prompts(ctx, pane_id=session.pane_id)
    # Храним и у Mac: по /away вопрос, на который ещё не ответили, придёт в тему.
    session.open_question = question
    if should_forward(away=ctx.state.away, led_by_telegram=session.led_by_telegram):
        await post_prompt(ctx, session, build_stored(pane_id=session.pane_id, question=question))


async def _on_stop(ctx: BridgeContext, *, session: Session, event: HookEvent) -> None:
    # Сообщения посреди хода Claude Code вкладывает в идущий ход: UserPromptSubmit больше,
    # чем Stop, поэтому Stop закрывает все открытые ходы сразу.
    session.open_turns = 0
    if not event.last_assistant_message:
        return
    session.last_answer = event.last_assistant_message
    session.last_answer_tasks = event.running_background_tasks
    if should_forward(away=ctx.state.away, led_by_telegram=session.led_by_telegram):
        await send_answer(ctx, session)


async def send_answer(ctx: BridgeContext, session: Session, *, silent: bool = False) -> None:
    answer = session.last_answer
    if not answer or not answer.strip():
        return

    header = session_header(ctx.state, session=session)
    footer = (
        f"⏳ фоновых задач: {session.last_answer_tasks}"
        if session.last_answer_tasks > 0
        else None
    )
    # Запас под служебные строки, чтобы сообщение с ними не превысило лимит Telegram.
    reserve = sum(utf16_len(line + LINE_BREAK) for line in (header, footer) if line)
    # Если Markdown не дал блоков (например, одни определения ссылок), шлём ответ простым текстом.
    blocks = render_blocks(answer) or [plain(answer)]
    messages = pack_messages(blocks, limit=MESSAGE_LIMIT - reserve)
    as_file = utf16_len(answer) > FILE_THRESHOLD
    if as_file:
        messages = messages[:1]
    if header:
        messages[0] = concat([plain(header), messages[0]], separator=LINE_BREAK)
    if footer:
        messages[-1] = concat([messages[-1], plain(footer)], separator=LINE_BREAK)

    try:
        for message in messages:
            await ctx.send_to_topic(
                cwd=session.cwd, topic_number=session.topic_number, rich=message, silent=silent
            )
        if as_file:
            project = await ctx.ensure_project(cwd=session.cwd)
            title = topic_title(project, topic_number=session.topic_number)
            await ctx.send_document_to_topic(
                cwd=session.cwd,
                topic_number=session.topic_number,
                filename=title.replace("/", "-") + ".md",
                content=answer.encode("utf-8"),
                silent=silent,
            )
    except Exception as error:
        # Без уведомления ответ пропал бы молча: в теме тишина, а ход давно закончен.
        await _report_failed_answer(ctx, session=session, error=error)
        raise


def _failure_detail(error: Exception) -> str:
    # Текст прочих ошибок может содержать URL с токеном бота; у этих двух его нет.
    if isinstance(error, (TelegramError, TopicMissing)):
        return str(error)[:FAILURE_DETAIL_LIMIT]
    return type(error).__name__


async def _report_failed_answer(ctx: BridgeContext, *, session: Session, error: Exception) -> None:
    notice = f"⚠️ Ответ не отправлен: {_failure_detail(error)}. Посмотри экран: /screen"
    try:
        await ctx.send_to_topic(
            cwd=session.cwd, topic_number=session.topic_number, rich=plain(notice)
        )
    except Exception as notice_error:
        logger.warning(
            "Уведомление о сбое ответа в тему %s не отправлено: %s",
            session.cwd,
            _failure_detail(notice_error),
        )



async def handle_send_file(ctx: BridgeContext, request: SendFileRequest) -> str | None:
    """None — файл ушёл в тему сессии, иначе текст ошибки для `tg-send`. Режим «ушёл» не влияет."""
    session = ctx.state.sessions.get(request.pane_id)
    if session is None:
        return "сессия не зарегистрирована в мосте"
    path = Path(request.path)
    try:
        info = path.stat()
    except OSError:
        return "файл не найден"
    if not stat.S_ISREG(info.st_mode):
        return "файл не найден"
    # Размер смотрим до чтения: 50 МБ+ не должны попасть в память.
    if info.st_size > MAX_FILE_BYTES:
        return "файл больше 50 МБ"
    try:
        content = await asyncio.to_thread(path.read_bytes)
    except OSError as error:
        return f"не удалось прочитать файл: {error}"
    # Telegram принимает подпись до 1024 символов.
    caption = request.caption[:MAX_CAPTION] if request.caption else request.caption
    try:
        await ctx.send_document_to_topic(
            cwd=session.cwd,
            topic_number=session.topic_number,
            filename=path.name,
            content=content,
            caption=caption,
        )
    except Exception as error:  # контракт: ошибка уходит в tg-send строкой
        return f"не удалось отправить файл: {error}"
    return None
