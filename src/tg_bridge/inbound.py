import asyncio
import re
from datetime import timedelta
from functools import partial
from pathlib import Path

from tg_bridge.attachments import attachment_path, safe_suffix, shrink_image, transcribe
from tg_bridge.config import Settings
from tg_bridge.context import BridgeContext
from tg_bridge.delivery import (
    adopt_live_agent,
    deliver_pending,
    deliver_prompt,
    deliver_text,
    launch_keyboard,
    mark_led_by_telegram,
    post_command_screen,
    post_screen,
    reply_in_topic,
    send_screen,
)
from tg_bridge.outbound import send_answer
from tg_bridge.ports import (
    IncomingCallback,
    IncomingMessage,
    PromptOutcome,
    TerminalError,
    TopicRenamed,
)
from tg_bridge.prompts import (
    KEY_LABELS,
    SCREEN_KINDS,
    build_stored,
    close_question,
    custom_option_count,
    decode_callback,
    has_open_question_message,
    post_prompt,
    refresh_screen,
)
from tg_bridge.richtext import RichText, plain
from tg_bridge.routing import topic_name, with_note
from tg_bridge.topics import (
    MAIN_TOPIC,
    TopicRef,
    find_topic,
    rename_topic,
    session_for_topic,
    topic_title,
)
from tg_bridge.state import Session, TopicMemory

# Команда — только первый токен вида `/имя` или `/имя@бот`: путь `/home/u/x` — обычный текст.
# Двоеточие и точка — для команд плагинов Claude Code: `/superpowers:brainstorming`.
_COMMAND = re.compile(r"^(/[A-Za-z][A-Za-z0-9_:.-]*)(@[A-Za-z0-9_]+)?(?=\s|$)")
KEYS_FORMAT = "Формат: /keys <клавиши>, например /keys down enter"
CLOSED_SESSION = "Сессия закрыта"
CLOSED_QUESTION = "Вопрос уже закрыт"
# После простоя Telegram отдаёт накопленные за сутки сообщения: печатать их в сессию поздно.
STALE_MESSAGE_AGE = timedelta(minutes=5)
# За это время Claude Code выполняет слэш-команду и рисует её диалог или панель.
COMMAND_SCREEN_DELAY_SECONDS = 2.0
# За это время Claude Code перерисовывает диалог после нажатия клавиши.
KEY_SCREEN_DELAY_SECONDS = 1.0
STALE_MESSAGE_REPLY = "Мост не работал, когда пришло это сообщение. Повтори его"
UNSUPPORTED_ATTACHMENT = "Этот тип вложения мост не передаёт"
MODE_COMMANDS = ("/away", "/back")
# Меню бота в группе: то, что Telegram показывает по кнопке «/» у поля ввода.
MENU_COMMANDS: tuple[tuple[str, str], ...] = (
    ("clear", "Новая беседа в сессии"),
    ("restart", "Перезапустить Claude, беседа продолжится"),
    ("screen", "Показать экран сессии"),
    ("model", "Выбрать модель"),
    ("usage", "Расход лимитов"),
    ("compact", "Сжать беседу"),
    ("status", "Список сессий — в главной теме"),
    ("away", "Режим «ушёл»: ответы всех сессий в Telegram"),
    ("back", "Режим «за Mac»: темы молчат"),
)
# Столько мост ждёт, пока Claude выйдет по /exit, и с таким шагом проверяет панель.
RESTART_EXIT_TIMEOUT_SECONDS = 30
RESTART_POLL_SECONDS = 1.0
CLAUDE_BUSY = "Claude занят. Дождись конца хода или прерви его: /esc"
PANE_WAITS_FOR_ANSWER = "Панель ждёт ответа"
AWAY_MODE_LINE = "Режим: ушёл"

_STATUS_NAMES = {
    "working": "работает",
    "idle": "закончил",
    "done": "закончил",
    "blocked": "ждёт ответа",
    "unknown": "неизвестно",
}

__all__ = [
    "deliver_text",
    "handle_update",
    "is_allowed",
    "is_mode_command",
    "normalize_command",
    "status_summary",
]


def is_allowed(
    update: IncomingMessage | IncomingCallback | TopicRenamed, *, settings: Settings
) -> bool:
    return update.chat_id == settings.group_chat_id and update.user_id == settings.user_id


def normalize_command(text: str) -> str:
    """В группе Telegram дописывает к команде имя бота: `/away@my_bot` → `/away`."""
    return _COMMAND.sub(r"\1", text, count=1)


def _command_name(text: str) -> str | None:
    """Имя команды в нижнем регистре (`/away`) или None, если строка — не команда."""
    command = _COMMAND.match(text)
    return command.group(1).lower() if command else None


def is_mode_command(message: IncomingMessage) -> bool:
    """Сообщение без вложений, текст которого — `/away` или `/back` (регистр и имя бота не важны).

    Порядок проверок тот же, что в `handle_update`: вложение с подписью-командой командой
    не считается.
    """
    if message.unsupported or _has_attachment(message) or not message.text:
        return False
    return _command_name(normalize_command(message.text)) in MODE_COMMANDS


async def handle_update(
    ctx: BridgeContext, update: IncomingMessage | IncomingCallback | TopicRenamed
) -> None:
    if not is_allowed(update, settings=ctx.settings):
        return
    if isinstance(update, IncomingMessage) and _is_stale(ctx, message=update):
        # Тема может быть главной или непривязанной, поэтому отвечаем по номеру темы.
        await ctx.messenger.send_text(
            thread_id=update.thread_id,
            rich=plain(STALE_MESSAGE_REPLY),
            reply_to=update.message_id,
        )
        return
    if _is_phone_activity(update):
        # Тихое включение: без сводки и досылки прежних ответов, в отличие от /away.
        ctx.state.away = True
    try:
        match update:
            case TopicRenamed():
                _on_topic_renamed(ctx, renamed=update)
            case IncomingCallback():
                await _on_callback(ctx, callback=update)
            case IncomingMessage() if update.unsupported or _has_attachment(update):
                await _on_attachment(ctx, message=update)
            case IncomingMessage(text=str() as text) if text:
                text = normalize_command(text)
                # Режим переключают из любой темы: с телефона удобнее там, где читаешь.
                if update.thread_id is None or _command_name(text) in MODE_COMMANDS:
                    await _on_bridge_command(ctx, text=text, thread_id=update.thread_id)
                else:
                    await _on_project_topic(ctx, message=update, text=text)
            case IncomingMessage():
                pass
    except TerminalError as error:
        # Без этого пользователь не узнал бы, что команда не сработала.
        await ctx.messenger.send_text(
            thread_id=update.thread_id,
            rich=plain(f"Ошибка Rex: {error}"),
            reply_to=update.message_id if isinstance(update, IncomingMessage) else None,
        )
    finally:
        ctx.save()


def _is_phone_activity(update: IncomingMessage | IncomingCallback | TopicRenamed) -> bool:
    """Сообщение в теме проекта или нажатие кнопки: пользователь ведёт работу с телефона.

    Главная тема (/status) и команды режима сами режим не переключают.
    """
    match update:
        case IncomingCallback():
            return True
        case IncomingMessage(thread_id=int()):
            return not is_mode_command(update)
        case _:
            return False


def _is_stale(ctx: BridgeContext, *, message: IncomingMessage) -> bool:
    return message.date is not None and ctx.now() - message.date > STALE_MESSAGE_AGE


async def status_summary(ctx: BridgeContext) -> RichText:
    lines: list[str] = []
    for agent in await ctx.terminal.list_agents():
        session = ctx.state.sessions.get(agent.pane_id)
        # Известная сессия может жить в подпапке проекта: тему берём по её cwd, а не агента.
        cwd = session.cwd if session is not None else agent.cwd
        project = ctx.state.projects.get(str(cwd))
        if project is None:
            name = topic_name(cwd=agent.cwd, workspace_root=ctx.settings.workspace_root)
        else:
            topic_number = session.topic_number if session is not None else MAIN_TOPIC
            name = topic_title(project, topic_number=topic_number)
        line = f"{name} — {_STATUS_NAMES[agent.status]} — {agent.title}"
        if agent.pane_id not in ctx.state.sessions:
            line += " (без моста)"
        lines.append(line)
    lines.append(AWAY_MODE_LINE if ctx.state.away else "Режим: за Mac")
    return plain("\n".join(lines))


async def _on_bridge_command(ctx: BridgeContext, *, text: str, thread_id: int | None) -> None:
    """Команды моста. Ответ — в ту тему, где написана команда."""
    match _command_name(text):
        case "/away":
            ctx.state.away = True
            # Сводка по всем проектам нужна в главной теме; в теме проекта она только шумит.
            reply = await status_summary(ctx) if thread_id is None else plain(AWAY_MODE_LINE)
            await _send_to_thread(ctx, thread_id=thread_id, rich=reply)
            finished = {
                agent.pane_id
                for agent in await ctx.terminal.list_agents()
                if agent.status in ("idle", "done")
            }
            for session in list(ctx.state.sessions.values()):
                if session.open_question is not None:
                    # Панель с вопросом ждёт ответа, а не закончила: шлём вопрос, а не ответ.
                    await ctx.dispatcher.submit(
                        key=str(session.cwd), job=partial(_post_open_question, ctx, session)
                    )
                # Сессия, которую вели из Telegram, уже прислала этот ответ в тему.
                elif (
                    session.pane_id in finished
                    and session.last_answer
                    and not session.led_by_telegram
                ):
                    await ctx.dispatcher.submit(
                        key=str(session.cwd), job=partial(send_answer, ctx, session, silent=True)
                    )
        case "/back":
            ctx.state.return_to_terminal()
            await _send_to_thread(
                ctx, thread_id=thread_id, rich=plain("Режим «за Mac»: темы молчат")
            )
        case "/status":
            await _send_to_thread(ctx, thread_id=thread_id, rich=await status_summary(ctx))
        case _:
            await _send_to_thread(
                ctx, thread_id=thread_id, rich=plain("Команды: /away, /back, /status")
            )


async def _post_open_question(ctx: BridgeContext, session: Session) -> None:
    # Проверяем в очереди проекта: пока задача ждала, на вопрос могли ответить в терминале
    # или его уже прислал предыдущий /away.
    question = session.open_question
    if question is not None and not has_open_question_message(
        ctx.state.prompts.values(), pane_id=session.pane_id
    ):
        await post_prompt(
            ctx, session, build_stored(pane_id=session.pane_id, question=question), silent=True
        )


async def _send_to_thread(ctx: BridgeContext, *, thread_id: int | None, rich: RichText) -> None:
    await ctx.messenger.send_text(thread_id=thread_id, rich=rich)


def _on_topic_renamed(ctx: BridgeContext, *, renamed: TopicRenamed) -> None:
    # Имя нужно, чтобы пересоздать удалённую тему, подписать сессию Rex и файл ответа.
    ref = find_topic(ctx.state, thread_id=renamed.thread_id)
    if ref is not None:
        rename_topic(ref.project, topic_number=ref.topic_number, name=renamed.name)


async def _on_project_topic(ctx: BridgeContext, *, message: IncomingMessage, text: str) -> None:
    assert message.thread_id is not None
    ref = find_topic(ctx.state, thread_id=message.thread_id)
    if ref is None:
        await ctx.messenger.send_text(
            thread_id=message.thread_id,
            rich=plain("Тема не привязана к проекту"),
            reply_to=message.message_id,
        )
        return

    cwd = ref.project.cwd
    topic_number = ref.topic_number
    command = _command_name(text)
    if command is None:
        await _deliver_plain_text(ctx, ref=ref, text=text, message_id=message.message_id)
        return

    args = text.split()[1:]
    match command:
        case "/screen":
            await _pane_command(ctx, ref=ref, message_id=message.message_id, keys=None)
        case "/esc":
            await _pane_command(ctx, ref=ref, message_id=message.message_id, keys=["escape"])
        case "/restart":
            await _restart(ctx, ref=ref, message_id=message.message_id)
        case "/keys":
            keys = [key.lower() for key in args]
            if keys:
                await _pane_command(ctx, ref=ref, message_id=message.message_id, keys=keys)
            else:
                await reply_in_topic(
                    ctx,
                    cwd=cwd,
                    topic_number=topic_number,
                    rich=plain(KEYS_FORMAT),
                    message_id=message.message_id,
                )
        case _:
            session = await deliver_prompt(
                ctx,
                cwd=cwd,
                topic_number=topic_number,
                text=text,
                message_id=message.message_id,
                keep_if_missing=False,
            )
            if session is not None:
                # Пауза нужна, чтобы Claude Code успел выполнить команду и нарисовать диалог.
                await ctx.sleep(COMMAND_SCREEN_DELAY_SECONDS)
                await post_command_screen(ctx, session=session, only_dialog=True)


async def _deliver_plain_text(
    ctx: BridgeContext, *, ref: TopicRef, text: str, message_id: int
) -> None:
    """Обычный текст темы: свой вариант при открытом вопросе, иначе ход в панель."""
    cwd = ref.project.cwd
    newest = session_for_topic(ctx.state, cwd=cwd, topic_number=ref.topic_number)
    option_count = custom_option_count(newest.open_question) if newest else None
    if newest is not None and option_count is not None and await _is_blocked(
        ctx, pane_id=newest.pane_id
    ):
        await _custom_option(
            ctx,
            ref=ref,
            session=newest,
            option_count=option_count,
            text=text,
            message_id=message_id,
        )
        return
    if newest is not None and option_count is not None:
        # Вопрос закрыли на Mac без хука (Esc): текст — обычный ход, а не свой вариант.
        await close_question(ctx, session=newest)
    await deliver_text(
        ctx,
        cwd=cwd,
        topic_number=ref.topic_number,
        text=with_note(text),
        message_id=message_id,
    )


class _AttachmentError(Exception):
    """Текст ошибки показывается пользователю в теме."""


def _has_attachment(message: IncomingMessage) -> bool:
    return bool(message.voice_file_id or message.photo_file_id or message.document_file_id)


async def _on_attachment(ctx: BridgeContext, *, message: IncomingMessage) -> None:
    if message.thread_id is None:
        await _send_to_thread(ctx, thread_id=None, rich=plain("Команды: /away, /back, /status"))
        return
    ref = find_topic(ctx.state, thread_id=message.thread_id)
    if ref is None:
        await ctx.messenger.send_text(
            thread_id=message.thread_id,
            rich=plain("Тема не привязана к проекту"),
            reply_to=message.message_id,
        )
        return
    if message.unsupported:
        # Анимация приходит вместе с document: проверяем до скачивания.
        await reply_in_topic(
            ctx,
            cwd=ref.project.cwd,
            topic_number=ref.topic_number,
            rich=plain(UNSUPPORTED_ATTACHMENT),
            message_id=message.message_id,
        )
        return
    try:
        text = await _attachment_text(ctx, message=message, cwd=ref.project.cwd)
    except _AttachmentError as error:
        await reply_in_topic(
            ctx,
            cwd=ref.project.cwd,
            topic_number=ref.topic_number,
            rich=plain(str(error)),
            message_id=message.message_id,
        )
        return
    # Текст вложения — не команда, даже если расшифровка или подпись начинается с «/».
    await _deliver_plain_text(ctx, ref=ref, text=text, message_id=message.message_id)


async def _download(ctx: BridgeContext, *, file_id: str, dest: Path) -> None:
    try:
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        await ctx.messenger.download_file(file_id=file_id, dest=dest)
    except Exception as error:  # любая причина сбоя должна дойти до пользователя
        raise _AttachmentError(f"Не удалось скачать вложение: {error}") from error


async def _attachment_text(ctx: BridgeContext, *, message: IncomingMessage, cwd: Path) -> str:
    inbox = ctx.settings.inbox_dir
    caption = message.text or ""
    if message.voice_file_id:
        audio = attachment_path(
            inbox=inbox, message_id=message.message_id, suffix=".oga", now=ctx.now()
        )
        await _download(ctx, file_id=message.voice_file_id, dest=audio)
        try:
            transcript = await transcribe(
                audio=audio, script=ctx.settings.transcribe_script, lock=ctx.transcribe_lock
            )
        except (RuntimeError, OSError) as error:
            raise _AttachmentError(f"Не удалось расшифровать: {str(error)[:1000]}") from error
        if not transcript:
            raise _AttachmentError("Не удалось расшифровать: пустой результат")
        return transcript
    if message.photo_file_id:
        original = attachment_path(
            inbox=inbox, message_id=message.message_id, suffix=".jpg", now=ctx.now()
        )
        await _download(ctx, file_id=message.photo_file_id, dest=original)
        try:
            shrunk = await asyncio.to_thread(shrink_image, src=original)
        except Exception as error:  # битая картинка, DecompressionBombError и т.п.
            raise _AttachmentError(f"Не удалось обработать фото: {error}") from error
        line = f"[фото: {shrunk}]"
    else:
        assert message.document_file_id is not None
        # Имя пользователя в путь не попадает: только проверенное расширение.
        saved = attachment_path(
            inbox=inbox,
            message_id=message.message_id,
            suffix=safe_suffix(filename=message.document_name),
            now=ctx.now(),
        )
        await _download(ctx, file_id=message.document_file_id, dest=saved)
        line = f"[файл: {saved}]"
    return f"{caption}\n{line}" if caption else line


async def _is_blocked(ctx: BridgeContext, *, pane_id: str) -> bool:
    """Диалог ещё на экране, только если Rex видит панель в ожидании ответа."""
    agents = await ctx.terminal.list_agents()
    return any(agent.pane_id == pane_id and agent.status == "blocked" for agent in agents)


async def _custom_option(
    ctx: BridgeContext,
    *,
    ref: TopicRef,
    session: Session,
    option_count: int,
    text: str,
    message_id: int,
) -> None:
    """Свой вариант ответа: пункт «Type something.» идёт сразу за вариантами вопроса.

    Это ответ на вопрос, а не новый ход: UserPromptSubmit не придёт, поэтому без приписки
    и без записи в pending_prompts. Ход продолжается по ответу из темы — ведёт Telegram.
    """
    pane_id = session.pane_id
    # Перевод строки в поле ответа отправил бы ответ раньше времени.
    one_line = " ".join(text.splitlines())
    sent = (
        await ctx.terminal.send_keys(pane_id=pane_id, keys=[str(option_count + 1)])
        and await ctx.terminal.send_text(pane_id=pane_id, text=one_line)
        and await ctx.terminal.send_keys(pane_id=pane_id, keys=["enter"])
    )
    if sent:
        mark_led_by_telegram(session=session, text=None)
        # Вопрос отвечен: его кнопки больше не должны нажимать что-то в следующем диалоге.
        await close_question(ctx, session=session)
        await ctx.messenger.set_reaction(message_id=message_id, emoji="👀")
    else:
        await reply_in_topic(
            ctx,
            cwd=ref.project.cwd,
            topic_number=ref.topic_number,
            rich=plain("Сессии нет"),
            message_id=message_id,
        )


async def _pane_command(
    ctx: BridgeContext, *, ref: TopicRef, message_id: int, keys: list[str] | None
) -> None:
    """`keys=None` — снимок экрана, иначе нажать клавиши."""
    cwd = ref.project.cwd
    topic_number = ref.topic_number
    session = session_for_topic(ctx.state, cwd=cwd, topic_number=topic_number)
    if session is None:
        found = False
    elif keys is None:
        found = await send_screen(
            ctx,
            cwd=cwd,
            topic_number=topic_number,
            pane_id=session.pane_id,
            message_id=message_id,
        )
    else:
        found = await ctx.terminal.send_keys(pane_id=session.pane_id, keys=keys)
    if not found:
        await reply_in_topic(
            ctx,
            cwd=cwd,
            topic_number=topic_number,
            rich=plain("Сессии нет"),
            message_id=message_id,
        )


async def _restart(ctx: BridgeContext, *, ref: TopicRef, message_id: int) -> None:
    """Выходит из Claude и запускает его в той же панели с той же беседой,
    а настройки, хуки, серверы MCP и CLAUDE.md читаются заново."""
    # Отвечаем в тему сообщения, а не через сессию: пока перезапуск ждёт, SessionEnd
    # этой панели стоит в очереди проекта и потом уберёт сессию из состояния.
    cwd = ref.project.cwd
    topic_number = ref.topic_number
    session = session_for_topic(ctx.state, cwd=cwd, topic_number=topic_number)
    agents = {agent.pane_id: agent for agent in await ctx.terminal.list_agents()}
    agent = agents.get(session.pane_id) if session is not None else None
    if session is None or agent is None:
        await _reply_no_session(ctx, ref=ref, message_id=message_id)
        return
    pane_id = session.pane_id
    conversation = session.session_id or _remembered_session_id(ref, pane_id=pane_id)
    # /exit посреди хода встал бы в очередь Claude, и ждать пришлось бы неизвестно сколько.
    if agent.status == "working":
        await reply_in_topic(ctx, cwd=cwd, topic_number=topic_number, rich=plain(CLAUDE_BUSY), message_id=message_id)
        return
    outcome = (
        PromptOutcome.BLOCKED
        if agent.status == "blocked"
        else await ctx.terminal.prompt(pane_id=pane_id, text="/exit")
    )
    match outcome:
        case PromptOutcome.MISSING:
            await _reply_no_session(ctx, ref=ref, message_id=message_id)
            return
        case PromptOutcome.BLOCKED:
            await reply_in_topic(
                ctx, cwd=cwd, topic_number=topic_number, rich=plain(PANE_WAITS_FOR_ANSWER), message_id=message_id
            )
            await post_screen(ctx, session=session)
            return
    await ctx.messenger.set_reaction(message_id=message_id, emoji="👀")

    exited = await _wait_for_shell(ctx, pane_id=pane_id)
    if exited is None:
        await _reply_no_session(ctx, ref=ref, message_id=message_id)
        return
    if not exited:
        await reply_in_topic(
            ctx,
            cwd=cwd,
            topic_number=topic_number,
            rich=plain(f"Claude не вышел за {RESTART_EXIT_TIMEOUT_SECONDS} секунд"),
            message_id=message_id,
        )
        # На экране может быть вопрос /exit о фоновых задачах: кнопки дают на него ответить.
        await post_command_screen(ctx, session=session, only_dialog=False)
        return
    started = await _start_claude(ctx, pane_id=pane_id, session_id=conversation) is not None
    if not started:
        await reply_in_topic(
            ctx, cwd=cwd, topic_number=topic_number, rich=plain("Не удалось запустить Claude"), message_id=message_id
        )
        await send_screen(
            ctx, cwd=cwd, topic_number=topic_number, pane_id=pane_id, message_id=None
        )
        return
    await reply_in_topic(ctx, cwd=cwd, topic_number=topic_number, rich=plain("Claude перезапущен"), message_id=message_id)


def _remembered_session_id(ref: TopicRef, *, pane_id: str | None) -> str | None:
    """Беседа из памяти темы; `pane_id` — только если её вела эта панель."""
    memory = ref.project.memory.get(ref.topic_number)
    if memory is None or (pane_id is not None and memory.pane_id != pane_id):
        return None
    return memory.session_id


async def _start_claude(
    ctx: BridgeContext, *, pane_id: str, session_id: str | None
) -> bool | None:
    """True — продолжена беседа session_id, False — запущен Claude без неё, None — не запущен.

    Беседу темы продолжаем по её session_id: `--continue` взял бы последнюю беседу папки,
    а это может быть беседа соседней сессии проекта. Если беседы с этим id нет, Claude
    выходит с ошибкой, и запускаем чистый Claude, а не `--continue`, по той же причине."""
    if session_id:
        if await ctx.terminal.start_claude(pane_id=pane_id, resume_session_id=session_id):
            return True
    elif await ctx.terminal.start_claude(pane_id=pane_id, continue_session=True):
        return False
    return False if await ctx.terminal.start_claude(pane_id=pane_id) else None


async def _wait_for_shell(ctx: BridgeContext, *, pane_id: str) -> bool | None:
    """True — Claude вышел в оболочку, False — не вышел за отведённое время, None — панели нет."""
    for _ in range(int(RESTART_EXIT_TIMEOUT_SECONDS / RESTART_POLL_SECONDS)):
        in_shell = await ctx.terminal.shell_in_foreground(pane_id=pane_id)
        if in_shell is None or in_shell:
            return in_shell
        await ctx.sleep(RESTART_POLL_SECONDS)
    return False


async def _reply_no_session(ctx: BridgeContext, *, ref: TopicRef, message_id: int) -> None:
    thread_id = await ctx.ensure_topic(cwd=ref.project.cwd, topic_number=ref.topic_number)
    await reply_in_topic(
        ctx,
        cwd=ref.project.cwd,
        topic_number=ref.topic_number,
        rich=plain("Сессии нет"),
        message_id=message_id,
        keyboard=launch_keyboard(thread_id=thread_id),
    )


async def _on_callback(ctx: BridgeContext, *, callback: IncomingCallback) -> None:
    # Telegram принимает один ответ на нажатие: каждая ветка отвечает ровно один раз.
    action = decode_callback(callback.data)
    if action is None:
        await ctx.messenger.answer_callback(callback_id=callback.callback_id)
        return
    match action.kind:
        case "launch":
            # Отвечаем сразу: запуск Claude длится до 90 с, а Telegram ждёт ответ недолго.
            await ctx.messenger.answer_callback(callback_id=callback.callback_id)
            await ctx.messenger.clear_keyboard(message_id=callback.message_id)
            assert action.thread_id is not None
            ref = find_topic(ctx.state, thread_id=action.thread_id)
            if ref is None:
                await ctx.messenger.send_text(
                    thread_id=callback.thread_id, rich=plain("Тема не привязана к проекту")
                )
                return
            await _launch(ctx, ref=ref)
        case "keys":
            await _press_keys(ctx, callback=callback, pane_id=action.pane_id, keys=action.keys)
        case "screen":
            session = ctx.state.sessions.get(action.pane_id or "")
            if session is None:
                await _report_closed(ctx, callback=callback)
                return
            await ctx.messenger.answer_callback(callback_id=callback.callback_id)
            record = ctx.state.prompts.get(callback.message_id)
            # «Экран» под экраном команды присылает такой же: его кнопкам blocked не нужен.
            after_command = record is not None and record.kind == "command"
            if after_command:
                posted = await post_command_screen(ctx, session=session, only_dialog=False)
            else:
                posted = await post_screen(ctx, session=session)
            if not posted:
                await _drop_keyboard(ctx, message_id=callback.message_id)


async def _press_keys(
    ctx: BridgeContext, *, callback: IncomingCallback, pane_id: str | None, keys: list[str]
) -> None:
    # Клавиши под закрытым сообщением попали бы в чужой, более новый диалог панели.
    record = ctx.state.prompts.get(callback.message_id)
    if record is None or record.pane_id != pane_id:
        await ctx.messenger.answer_callback(callback_id=callback.callback_id, text=CLOSED_QUESTION)
        await _drop_keyboard(ctx, message_id=callback.message_id)
        return
    # Ответ на нажатие — после send_keys: только так узнаём, жива ли панель.
    session = ctx.state.sessions.get(record.pane_id)
    try:
        # Экран после слэш-команды исключение: панель команды терминал ожиданием не считает.
        if (
            session is not None
            and record.kind != "command"
            and not await _is_blocked(ctx, pane_id=session.pane_id)
        ):
            # Диалог закрыли без хука: «1» подтвердило бы то, о чём мост не знает.
            await ctx.messenger.answer_callback(
                callback_id=callback.callback_id, text=CLOSED_QUESTION
            )
            # Запись нажатого сообщения — среди сообщений панели: его кнопки снимутся тоже.
            await close_question(ctx, session=session)
            return
        pressed = session is not None and await ctx.terminal.send_keys(
            pane_id=session.pane_id, keys=keys
        )
    except TerminalError:
        await ctx.messenger.answer_callback(callback_id=callback.callback_id)
        raise
    if not pressed:
        await _report_closed(ctx, callback=callback)
        return
    pressed_keys = " ".join(KEY_LABELS.get(key, key) for key in keys)
    verb = "Выбрано" if record.kind == "question" else "Нажато"
    await ctx.messenger.answer_callback(
        callback_id=callback.callback_id, text=f"{verb}: {pressed_keys}"
    )
    assert session is not None
    # Вариант вопроса с одним выбором отвечает на него сразу. В остальных диалогах
    # клавиши только двигают выбор, поэтому кнопки остаются.
    if record.kind == "question":
        await close_question(ctx, session=session)
    elif record.kind in SCREEN_KINDS:
        # Сообщение с экраном — снимок: без обновления не видно, что сделала клавиша.
        await ctx.sleep(KEY_SCREEN_DELAY_SECONDS)
        screen = await ctx.terminal.read_screen(pane_id=session.pane_id)
        if screen is not None and screen.strip():
            await refresh_screen(ctx, session, record=record, screen=screen)


async def _report_closed(ctx: BridgeContext, *, callback: IncomingCallback) -> None:
    await ctx.messenger.answer_callback(callback_id=callback.callback_id, text=CLOSED_SESSION)
    await _drop_keyboard(ctx, message_id=callback.message_id)


async def _drop_keyboard(ctx: BridgeContext, *, message_id: int) -> None:
    ctx.state.prompts.pop(message_id, None)
    await ctx.messenger.clear_keyboard(message_id=message_id)


async def _launch(ctx: BridgeContext, *, ref: TopicRef) -> None:
    project = ref.project
    cwd = project.cwd
    topic_number = ref.topic_number
    try:
        agents = {agent.pane_id: agent for agent in await ctx.terminal.list_agents()}
        if (
            session_for_topic(ctx.state, cwd=cwd, topic_number=topic_number) is None
            and adopt_live_agent(ctx, cwd=cwd, topic_number=topic_number, agents=agents) is None
        ):
            pane_id = await ctx.terminal.open_tab(
                cwd=cwd,
                label=topic_title(project, topic_number=topic_number),
                workspace_id=project.workspace_id,
            )
            remembered = _remembered_session_id(ref, pane_id=None)
            resumed = await _start_claude(ctx, pane_id=pane_id, session_id=remembered)
            if resumed is None:
                await ctx.send_to_topic(
                    cwd=cwd, topic_number=topic_number, rich=plain("Не удалось запустить Claude")
                )
                await send_screen(
                    ctx, cwd=cwd, topic_number=topic_number, pane_id=pane_id, message_id=None
                )
                return
            # SessionStart может прийти позже или раньше: он сам допишет session_id.
            session = ctx.state.sessions.get(pane_id)
            if session is None:
                session = Session(pane_id=pane_id, session_id="", cwd=cwd, started_at=ctx.now())
                ctx.state.sessions[pane_id] = session
            # Панель открыли для этой темы: правило «наименьшая свободная» здесь не действует.
            session.topic_number = topic_number
            # Хук новой панели ещё молчит: беседу, которую она продолжила, запоминаем сами.
            project.memory[topic_number] = TopicMemory(
                pane_id=pane_id, session_id=remembered if resumed else None
            )
    except TerminalError as error:
        await ctx.send_to_topic(
            cwd=cwd,
            topic_number=topic_number,
            rich=plain(f"Не удалось запустить Claude: {error}"),
        )
        return
    await deliver_pending(ctx, cwd=cwd, topic_number=topic_number)
