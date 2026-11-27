"""Markdown из ответов Claude -> текст с entities Telegram и нарезка на сообщения.

Разметку передаём полем `entities`, без `parse_mode`, поэтому в тексте нет служебных
символов Markdown и экранировать ничего не нужно. Все смещения и длины — в единицах UTF-16.
"""

import re
from bisect import bisect_right
from collections.abc import Iterable
from itertools import accumulate
from typing import Literal

from markdown_it import MarkdownIt
from markdown_it.token import Token
from pydantic import BaseModel

MESSAGE_LIMIT = 4096
FILE_THRESHOLD = 10_000

BLOCK_SEPARATOR = "\n\n"
LIST_INDENT = "  "
HORIZONTAL_RULE = "———"
# Относительные ссылки (docs/a.md) Telegram отвергает целиком вместе с сообщением.
SUPPORTED_URL = re.compile(r"^(https?|ftp|tg):|^mailto:", re.IGNORECASE)

type EntityType = Literal[
    "bold", "italic", "strikethrough", "code", "pre", "text_link", "blockquote"
]


class Entity(BaseModel):
    type: EntityType
    offset: int
    length: int
    language: str | None = None
    url: str | None = None


class RichText(BaseModel):
    text: str
    entities: list[Entity] = []


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def plain(text: str) -> RichText:
    return RichText(text=text)


def monospace(text: str) -> RichText:
    if not text:
        return plain(text)
    return RichText(
        text=text, entities=[Entity(type="pre", offset=0, length=utf16_len(text))]
    )


def concat(parts: Iterable[RichText], *, separator: str) -> RichText:
    """Склеивает тексты через separator, сдвигая entities каждой части."""
    texts: list[str] = []
    entities: list[Entity] = []
    offset = 0
    for part in parts:
        if texts:
            texts.append(separator)
            offset += utf16_len(separator)
        texts.append(part.text)
        entities.extend(
            entity.model_copy(update={"offset": entity.offset + offset}) for entity in part.entities
        )
        offset += utf16_len(part.text)
    return RichText(text="".join(texts), entities=entities)


def _cut_around_code(entities: list[Entity]) -> list[Entity]:
    """Режет остальные entities вокруг code и pre: по Bot API они не пересекаются."""
    monospaced = sorted(
        (e for e in entities if e.type in ("code", "pre")), key=lambda e: e.offset
    )
    result = [e for e in entities if e.type in ("code", "pre")]
    for entity in entities:
        if entity.type in ("code", "pre"):
            continue
        start, end = entity.offset, entity.offset + entity.length
        for code in monospaced:
            code_start, code_end = code.offset, code.offset + code.length
            if code_end <= start or code_start >= end:
                continue
            if code_start > start:
                result.append(
                    entity.model_copy(
                        update={"offset": start, "length": code_start - start}
                    )
                )
            start = max(start, code_end)
        if end > start:
            result.append(
                entity.model_copy(update={"offset": start, "length": end - start})
            )
    return result


class _Builder:
    """Копит текст и entities, ведя смещение в единицах UTF-16."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.offset = 0
        self.entities: list[Entity] = []
        self.has_text = False

    def add(self, text: str) -> None:
        if not text:
            return
        self.parts.append(text)
        self.offset += utf16_len(text)
        self.has_text = True

    def close(
        self,
        *,
        type: EntityType,
        start: int,
        language: str | None = None,
        url: str | None = None,
    ) -> None:
        length = self.offset - start
        if length > 0:
            self.entities.append(
                Entity(
                    type=type, offset=start, length=length, language=language, url=url
                )
            )

    def build(self) -> RichText:
        ordered = sorted(
            _cut_around_code(self.entities), key=lambda e: (e.offset, -e.length)
        )
        return RichText(text="".join(self.parts), entities=ordered)


class _OpenEntity(BaseModel):
    type: EntityType
    start: int
    url: str | None = None


_INLINE_OPEN: dict[str, EntityType] = {
    "strong_open": "bold",
    "em_open": "italic",
    "s_open": "strikethrough",
}
_INLINE_CLOSE = {"strong_close", "em_close", "s_close", "link_close"}


class _Renderer:
    """Обходит токены одного блока верхнего уровня и собирает RichText."""

    def __init__(self) -> None:
        self.out = _Builder()
        # Вложенность списков: [вид, следующий номер].
        self.lists: list[list[str | int]] = []
        # Сразу после маркера пункта или начала цитаты новый блок не отделяем.
        self.glue_next_block = False
        self.table_rows: list[list[str]] = []
        self.in_table = False

    def render(self, tokens: list[Token]) -> RichText:
        open_stack: list[_OpenEntity] = []
        for token in tokens:
            self._token(token=token, open_stack=open_stack)
        return self.out.build()

    def _start_block(self) -> None:
        if self.glue_next_block:
            self.glue_next_block = False
            return
        if self.out.has_text:
            self.out.add("\n" if self.lists else BLOCK_SEPARATOR)

    def _token(self, *, token: Token, open_stack: list[_OpenEntity]) -> None:
        match token.type:
            case "heading_open":
                self._start_block()
                open_stack.append(_OpenEntity(type="bold", start=self.out.offset))
            case "heading_close":
                self._close_entity(open_stack)
            case "paragraph_open":
                self._start_block()
            case "inline" if self.in_table:
                # Внутри pre разметка не работает, поэтому берём только текст ячейки.
                cell = _Renderer()
                cell._inline(token.children or [])
                self.table_rows[-1].append(cell.out.build().text)
            case "inline":
                self._inline(token.children or [])
            case "bullet_list_open":
                self.lists.append(["bullet", 0])
            case "ordered_list_open":
                self.lists.append(["ordered", int(token.attrGet("start") or 1)])
            case "bullet_list_close" | "ordered_list_close":
                self.lists.pop()
            case "list_item_open":
                self._start_block()
                self.out.add(LIST_INDENT * (len(self.lists) - 1) + self._marker())
                self.glue_next_block = True
            case "blockquote_open":
                self._start_block()
                self.glue_next_block = True
                open_stack.append(_OpenEntity(type="blockquote", start=self.out.offset))
            case "blockquote_close":
                self._close_entity(open_stack)
            case "fence":
                words = token.info.split(maxsplit=1)
                self._pre(token.content, language=words[0] if words else None)
            case "code_block":
                self._pre(token.content, language=None)
            case "hr":
                self._start_block()
                self.out.add(HORIZONTAL_RULE)
            case "html_block":
                self._start_block()
                self.out.add(token.content.rstrip("\n"))
            case "table_open":
                self.in_table = True
                self.table_rows = []
            case "tr_open":
                self.table_rows.append([])
            case "table_close":
                self.in_table = False
                self._table()

    def _marker(self) -> str:
        kind, number = self.lists[-1]
        if kind == "bullet":
            return "• "
        self.lists[-1][1] = int(number) + 1
        return f"{number}. "

    def _close_entity(self, open_stack: list[_OpenEntity]) -> None:
        opened = open_stack.pop()
        self.out.close(type=opened.type, start=opened.start, url=opened.url)

    def _pre(self, content: str, *, language: str | None) -> None:
        self._start_block()
        start = self.out.offset
        self.out.add(content.removesuffix("\n"))
        self.out.close(type="pre", start=start, language=language)

    def _table(self) -> None:
        widths = [
            max(len(row[i]) for row in self.table_rows if i < len(row))
            for i in range(max(len(row) for row in self.table_rows))
        ]
        lines = [
            " | ".join(
                (row[i] if i < len(row) else "").ljust(width)
                for i, width in enumerate(widths)
            )
            for row in self.table_rows
        ]
        self._pre("\n".join(lines), language=None)

    def _inline(self, children: list[Token]) -> None:
        open_stack: list[_OpenEntity] = []
        for child in children:
            match child.type:
                case "text" | "text_special" | "html_inline":
                    self.out.add(child.content)
                case "softbreak" | "hardbreak":
                    self.out.add("\n")
                case "code_inline":
                    start = self.out.offset
                    self.out.add(child.content)
                    self.out.close(type="code", start=start)
                case "link_open":
                    href = child.attrGet("href")
                    url = str(href) if href and SUPPORTED_URL.match(str(href)) else None
                    open_stack.append(
                        _OpenEntity(type="text_link", start=self.out.offset, url=url)
                    )
                case "image":
                    src = str(child.attrGet("src") or "")
                    start = self.out.offset
                    self.out.add(child.content or src)
                    if SUPPORTED_URL.match(src):
                        self.out.close(type="text_link", start=start, url=src)
                case kind if kind in _INLINE_OPEN:
                    open_stack.append(
                        _OpenEntity(type=_INLINE_OPEN[kind], start=self.out.offset)
                    )
                case kind if kind in _INLINE_CLOSE:
                    opened = open_stack.pop()
                    if opened.type != "text_link" or opened.url:
                        self.out.close(
                            type=opened.type, start=opened.start, url=opened.url
                        )


_MARKDOWN = MarkdownIt("commonmark").enable(["table", "strikethrough"])


def render_blocks(markdown: str) -> list[RichText]:
    """Один блок Markdown верхнего уровня (абзац, список, код, таблица) - один RichText."""
    tokens = _MARKDOWN.parse(markdown)
    blocks: list[RichText] = []
    index = 0
    while index < len(tokens):
        first = tokens[index]
        end = index
        if first.nesting == 1:
            while not (tokens[end].nesting == -1 and tokens[end].level == first.level):
                end += 1
        block = _Renderer().render(tokens[index : end + 1])
        if block.text:
            blocks.append(block)
        index = end + 1
    return blocks


def _is_whole_pre(block: RichText) -> Entity | None:
    for entity in block.entities:
        if (
            entity.type == "pre"
            and entity.offset == 0
            and entity.length == utf16_len(block.text)
        ):
            return entity
    return None


def _slice(rich: RichText, *, start: int, end: int, units: list[int]) -> RichText:
    """Часть текста [start, end) по кодовым точкам; entities обрезаются по её границам."""
    begin16, end16 = units[start], units[end]
    entities = []
    for entity in rich.entities:
        lo = max(entity.offset, begin16)
        hi = min(entity.offset + entity.length, end16)
        if hi > lo:
            entities.append(
                entity.model_copy(update={"offset": lo - begin16, "length": hi - lo})
            )
    return RichText(text=rich.text[start:end], entities=entities)


def _split_block(block: RichText, *, limit: int) -> list[RichText]:
    """Режет блок больше limit: pre - по строкам, остальное - по переводу строки или пробелу."""
    whole_pre = _is_whole_pre(block)
    # units[i] - смещение i-й кодовой точки в UTF-16, последний элемент - полная длина.
    units = [0, *accumulate(utf16_len(char) for char in block.text)]
    text = block.text
    parts: list[RichText] = []
    start = 0
    while units[-1] - units[start] > limit:
        window_end = bisect_right(units, units[start] + limit) - 1
        window = text[start:window_end]
        cut = window.rfind("\n")
        if cut <= 0 and whole_pre is None:
            cut = window.rfind(" ")
        if cut > 0:
            parts.append(_slice(block, start=start, end=start + cut, units=units))
            start += cut + 1
        else:
            parts.append(_slice(block, start=start, end=window_end, units=units))
            start = window_end
    parts.append(_slice(block, start=start, end=len(text), units=units))
    return [part for part in parts if part.text]


def pack_messages(
    blocks: list[RichText], *, limit: int = MESSAGE_LIMIT
) -> list[RichText]:
    """Склеивает блоки через пустую строку, пока сообщение не превысит limit."""
    pieces: list[RichText] = []
    for block in blocks:
        if utf16_len(block.text) > limit:
            pieces.extend(_split_block(block, limit=limit))
        else:
            pieces.append(block)

    messages: list[RichText] = []
    current: RichText | None = None
    separator_len = utf16_len(BLOCK_SEPARATOR)
    for piece in pieces:
        if current is not None and (
            utf16_len(current.text) + separator_len + utf16_len(piece.text) <= limit
        ):
            shift = utf16_len(current.text) + separator_len
            current = RichText(
                text=current.text + BLOCK_SEPARATOR + piece.text,
                entities=[
                    *current.entities,
                    *(
                        e.model_copy(update={"offset": e.offset + shift})
                        for e in piece.entities
                    ),
                ],
            )
        else:
            if current is not None:
                messages.append(current)
            current = piece
    if current is not None:
        messages.append(current)
    return messages
