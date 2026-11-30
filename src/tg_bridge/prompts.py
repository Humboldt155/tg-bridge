"""Вопросы, планы и разрешения Claude в виде сообщений с кнопками и разбор нажатий.

Данные кнопки — команда для панели: `k|<pane_id>|<клавиши через запятую>` нажимает клавиши,
`s|<pane_id>` присылает экран, `l|<thread_id>` запускает Claude в теме.
"""

import json
import re
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel

from tg_bridge.context import BridgeContext
from tg_bridge.ports import Button, Keyboard
from tg_bridge.richtext import (
    BLOCK_SEPARATOR,
    MESSAGE_LIMIT,
    Entity,
    EntityType,
    RichText,
    concat,
    monospace,
    pack_messages,
    plain,
    render_blocks,
    utf16_len,
)
from tg_bridge.routing import session_header
from tg_bridge.state import OpenPrompt, Session, StoredQuestion

QUESTION_TOOL = "AskUserQuestion"
PLAN_TOOL = "ExitPlanMode"
# Эти инструменты сразу после PreToolUse шлют PermissionRequest с теми же данными.
PROMPT_TOOLS = (QUESTION_TOOL, PLAN_TOOL)

CALLBACK_LIMIT = 64
LABEL_LIMIT = 40
ARGUMENTS_LIMIT = 1000
# Запас под строку «Сессия <pane_id>:»: с ней экран всё равно должен влезть в одно сообщение.
SCREEN_RESERVE = 64
CUSTOM_ANSWER_HINT = "Или ответь текстом"
_INPUT_BOX_RULE = "───"
_INPUT_PROMPT = "❯"

type PromptKind = Literal["question", "multi", "plan", "permission", "screen", "command"]
# Снимки экрана: у них нет вариантов ответа, только клавиатура.
SCREEN_KINDS: frozenset[PromptKind] = frozenset({"screen", "command"})

_LAUNCH_THREAD = re.compile(r"[0-9]+")
# Кнопка шлёт в панель только клавиши навигации и цифры: данные нажатия приходят извне,
# и произвольная строка в них не должна попасть в терминал.
ALLOWED_KEYS = frozenset({*"123456789", "up", "down", "tab", "enter", "escape"})
# Подписи клавиш во всплывающем ответе на нажатие.
KEY_LABELS = {"up": "↑", "down": "↓", "tab": "Tab", "enter": "Enter", "escape": "Esc"}
_KEYPAD_KEYS = [
    [("1", "1"), ("2", "2"), ("3", "3"), ("4", "4")],
    [("↑", "up"), ("↓", "down"), ("Tab", "tab")],
    [("Enter", "enter"), ("Esc", "escape")],
]


class PromptMessage(BaseModel):
    rich: RichText
    keyboard: Keyboard
    kind: PromptKind
    option_count: int = 0


class CallbackAction(BaseModel):
    kind: Literal["keys", "screen", "launch"]
    pane_id: str | None = None
    keys: list[str] = []
    thread_id: int | None = None


def _checked(data: str) -> str:
    if len(data.encode("utf-8")) > CALLBACK_LIMIT:
        raise ValueError(f"Данные кнопки длиннее {CALLBACK_LIMIT} байт: {data!r}")
    return data


def encode_keys(*, pane_id: str, keys: list[str]) -> str:
    unknown = [key for key in keys if key not in ALLOWED_KEYS]
    if unknown or not keys:
        raise ValueError(f"Клавиши не из списка допустимых: {unknown}")
    return _checked(f"k|{pane_id}|{','.join(keys)}")


def encode_screen(*, pane_id: str) -> str:
    return _checked(f"s|{pane_id}")


def encode_launch(*, thread_id: int) -> str:
    return _checked(f"l|{thread_id}")


def decode_callback(data: str) -> CallbackAction | None:
    kind, _, rest = data.partition("|")
    match kind:
        case "k":
            pane_id, separator, joined = rest.partition("|")
            keys = joined.split(",")
            if pane_id and separator and all(key in ALLOWED_KEYS for key in keys):
                return CallbackAction(kind="keys", pane_id=pane_id, keys=keys)
        case "s":
            if rest and "|" not in rest:
                return CallbackAction(kind="screen", pane_id=rest)
        case "l":
            if _LAUNCH_THREAD.fullmatch(rest):
                return CallbackAction(kind="launch", thread_id=int(rest))
    return None


def keypad(*, pane_id: str) -> Keyboard:
    keyboard = [
        [Button(text=text, data=encode_keys(pane_id=pane_id, keys=[key])) for text, key in row]
        for row in _KEYPAD_KEYS
    ]
    keyboard[-1].append(Button(text="Экран", data=encode_screen(pane_id=pane_id)))
    return keyboard


def _styled(text: str, *, type: EntityType) -> RichText:
    if not text:
        return plain(text)
    return RichText(text=text, entities=[Entity(type=type, offset=0, length=utf16_len(text))])


def _single_question(tool_input: dict[str, Any]) -> dict[str, Any] | None:
    """Единственный вопрос без multiSelect: на него отвечают одной цифрой или своим текстом."""
    questions = tool_input.get("questions") or []
    if len(questions) == 1 and not questions[0].get("multiSelect"):
        return questions[0]
    return None


def custom_option_count(question: StoredQuestion | None) -> int | None:
    """Число вариантов, если на открытый вопрос можно ответить своим текстом; иначе None."""
    if question is None or question.tool_name != QUESTION_TOOL:
        return None
    single = _single_question(question.tool_input)
    return None if single is None else len(single.get("options") or [])


def _question_lines(question: dict[str, Any]) -> RichText:
    lines = []
    for number, option in enumerate(question.get("options") or [], start=1):
        description = option.get("description")
        line = f"{number}. {option.get('label', '')}"
        lines.append(f"{line} — {description}" if description else line)
    title = _styled(str(question.get("question", "")), type="bold")
    return concat([title, plain("\n".join(lines))], separator="\n")


def _truncate(text: str, *, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_question(*, pane_id: str, tool_input: dict[str, Any]) -> PromptMessage:
    single = _single_question(tool_input)
    if single is None:
        questions = [_question_lines(question) for question in tool_input.get("questions") or []]
        return PromptMessage(
            rich=concat(questions, separator=BLOCK_SEPARATOR),
            keyboard=keypad(pane_id=pane_id),
            kind="multi",
        )
    options = single.get("options") or []
    keyboard = [
        [
            Button(
                text=_truncate(str(option.get("label", "")), limit=LABEL_LIMIT),
                data=encode_keys(pane_id=pane_id, keys=[str(number)]),
            )
        ]
        for number, option in enumerate(options, start=1)
    ]
    return PromptMessage(
        rich=concat([_question_lines(single), plain(CUSTOM_ANSWER_HINT)], separator="\n"),
        keyboard=keyboard,
        kind="question",
        option_count=len(options),
    )


def build_plan(*, pane_id: str, tool_input: dict[str, Any]) -> PromptMessage:
    plan = str(tool_input.get("plan") or "")
    # Telegram не примет пустое сообщение, а кнопки утверждения всё равно нужны.
    blocks = render_blocks(plan) or [plain(plan or "План")]
    return PromptMessage(
        rich=concat(blocks, separator=BLOCK_SEPARATOR),
        keyboard=keypad(pane_id=pane_id),
        kind="plan",
    )


def build_permission(
    *, pane_id: str, tool_name: str, tool_input: dict[str, Any]
) -> PromptMessage:
    if tool_name == "Bash" and "command" in tool_input:
        details = monospace(str(tool_input["command"]))
    elif "file_path" in tool_input:
        details = _styled(str(tool_input["file_path"]), type="code")
    else:
        arguments = json.dumps(tool_input, ensure_ascii=False, indent=2)
        details = monospace(_truncate(arguments, limit=ARGUMENTS_LIMIT))
    title = _styled(f"Разрешить {tool_name}?", type="bold")
    answers = [
        Button(text="Да", data=encode_keys(pane_id=pane_id, keys=["1"])),
        Button(text="Нет", data=encode_keys(pane_id=pane_id, keys=["escape"])),
    ]
    return PromptMessage(
        rich=concat([title, details], separator=BLOCK_SEPARATOR),
        keyboard=[answers, *keypad(pane_id=pane_id)],
        kind="permission",
    )


def _tail(text: str, *, limit: int) -> str:
    """Конец текста не длиннее limit единиц UTF-16, по возможности целыми строками."""
    if utf16_len(text) <= limit:
        return text
    lines = text.split("\n")
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        size += utf16_len(line) + (1 if kept else 0)
        if size > limit:
            break
        kept.append(line)
    if kept:
        return "\n".join(reversed(kept))
    tail = lines[-1][-limit:]
    while utf16_len(tail) > limit:
        tail = tail[1:]
    return tail


def input_box_visible(screen: str) -> bool:
    """Есть ли на экране Claude Code поле ввода: строка `❯` сразу под горизонтальной линией.

    Диалог или панель слэш-команды (`/model`, `/usage`) рисуются на месте поля ввода. Других
    признаков нет: о таких диалогах Claude Code не сообщает ни хуку, ни терминалу."""
    lines = screen.splitlines()
    return any(
        above.startswith(_INPUT_BOX_RULE) and line.startswith(_INPUT_PROMPT)
        for above, line in zip(lines, lines[1:])
    )


def build_screen(
    *, pane_id: str, screen: str, kind: Literal["screen", "command"] = "screen"
) -> PromptMessage:
    # Внизу экрана — сам диалог, поэтому при обрезке оставляем последние строки.
    text = _tail(screen.rstrip(), limit=MESSAGE_LIMIT - SCREEN_RESERVE)
    return PromptMessage(rich=monospace(text), keyboard=keypad(pane_id=pane_id), kind=kind)


def build_stored(*, pane_id: str, question: StoredQuestion) -> PromptMessage:
    if question.tool_name == QUESTION_TOOL:
        return build_question(pane_id=pane_id, tool_input=question.tool_input)
    if question.tool_name == PLAN_TOOL:
        return build_plan(pane_id=pane_id, tool_input=question.tool_input)
    return build_permission(
        pane_id=pane_id, tool_name=question.tool_name, tool_input=question.tool_input
    )


async def post_prompt(
    ctx: BridgeContext, session: Session, message: PromptMessage, *, silent: bool = False
) -> None:
    header = session_header(ctx.state, session=session)
    reserve = utf16_len(header + "\n") if header else 0
    parts = pack_messages([message.rich], limit=MESSAGE_LIMIT - reserve)
    if header:
        parts[0] = concat([plain(header), parts[0]], separator="\n")
    message_id = 0
    for index, part in enumerate(parts):
        is_last = index == len(parts) - 1
        message_id = await ctx.send_to_topic(
            cwd=session.cwd,
            topic_number=session.topic_number,
            rich=part,
            silent=silent,
            keyboard=message.keyboard if is_last else None,
        )
    # Номер треда берём после отправки: send_to_topic мог завести тему заново.
    thread_id = await ctx.ensure_topic(cwd=session.cwd, topic_number=session.topic_number)
    ctx.state.prompts[message_id] = OpenPrompt(
        message_id=message_id,
        thread_id=thread_id,
        pane_id=session.pane_id,
        kind=message.kind,
        option_count=message.option_count,
    )


async def refresh_screen(
    ctx: BridgeContext, session: Session, *, record: OpenPrompt, screen: str
) -> None:
    """Показывает в сообщении с экраном то, что на экране сейчас. Если диалог закрыт,
    кнопки снимаются: в сообщении остаётся итог, например «Set model to …»."""
    assert record.kind in SCREEN_KINDS
    dialog_open = not input_box_visible(screen)
    message = build_screen(pane_id=session.pane_id, screen=screen, kind=record.kind)
    header = session_header(ctx.state, session=session)
    rich = concat([plain(header), message.rich], separator="\n") if header else message.rich
    if not dialog_open:
        ctx.state.prompts.pop(record.message_id, None)
    await ctx.messenger.edit_text(
        message_id=record.message_id, rich=rich, keyboard=message.keyboard if dialog_open else None
    )


def has_open_question_message(prompts: Iterable[OpenPrompt], *, pane_id: str) -> bool:
    """Снимок экрана вопросом не считается: у него нет вариантов ответа."""
    return any(prompt.pane_id == pane_id and prompt.kind not in SCREEN_KINDS for prompt in prompts)


async def close_question(ctx: BridgeContext, *, session: Session) -> None:
    """Диалог панели закрыт: вопрос и кнопки под всеми её сообщениями больше не нужны."""
    session.open_question = None
    await close_prompts(ctx, pane_id=session.pane_id)


async def close_prompts(
    ctx: BridgeContext, *, pane_id: str, kind: PromptKind | None = None
) -> None:
    """`kind` — закрыть только сообщения этого вида; без него — все сообщения панели."""
    for message_id, prompt in list(ctx.state.prompts.items()):
        if prompt.pane_id == pane_id and kind in (None, prompt.kind):
            del ctx.state.prompts[message_id]
            await ctx.messenger.clear_keyboard(message_id=message_id)
