import pytest

from tg_bridge.richtext import (
    MESSAGE_LIMIT,
    Entity,
    RichText,
    monospace,
    pack_messages,
    plain,
    render_blocks,
    utf16_len,
)

type EntityTuple = tuple[str, int, int, str | None, str | None]

FENCE = "```"


def as_tuples(rich: RichText) -> list[EntityTuple]:
    return [(e.type, e.offset, e.length, e.language, e.url) for e in rich.entities]


def pre_entities(message: RichText) -> list[Entity]:
    return [e for e in message.entities if e.type == "pre"]


@pytest.mark.parametrize(
    ("markdown", "text", "entities"),
    [
        pytest.param(
            "**a** и *b*",
            "a и b",
            [("bold", 0, 1, None, None), ("italic", 4, 1, None, None)],
            id="bold_and_italic",
        ),
        pytest.param(
            "вызов `f()`",
            "вызов f()",
            [("code", 6, 3, None, None)],
            id="inline_code",
        ),
        pytest.param(
            f"{FENCE}python\nx = 1\n{FENCE}",
            "x = 1",
            [("pre", 0, 5, "python", None)],
            id="fenced_with_language",
        ),
        pytest.param(
            f"{FENCE}python\nx = 1\ny = 2",
            "x = 1\ny = 2",
            [("pre", 0, 11, "python", None)],
            id="unclosed_fence",
        ),
        pytest.param(
            "## Итог",
            "Итог",
            [("bold", 0, 4, None, None)],
            id="heading_becomes_bold",
        ),
        pytest.param("- a\n- b", "• a\n• b", [], id="bullet_list"),
        pytest.param("1. a\n2. b", "1. a\n2. b", [], id="ordered_list"),
        pytest.param(
            "[док](https://x.y)",
            "док",
            [("text_link", 0, 3, None, "https://x.y")],
            id="link",
        ),
        pytest.param(
            "| Имя | Возраст |\n|---|---|\n| Ян | 7 |",
            "Имя | Возраст\nЯн  | 7      ",
            [("pre", 0, 27, None, None)],
            id="table_is_monospace",
        ),
        pytest.param(
            "😀 `x`",
            "😀 x",
            [("code", 3, 1, None, None)],
            id="emoji_shifts_offset_by_two",
        ),
        pytest.param(
            "да `x`",
            "да x",
            [("code", 3, 1, None, None)],
            id="cyrillic_offset",
        ),
        pytest.param(
            "- **жирный** пункт",
            "• жирный пункт",
            [("bold", 2, 6, None, None)],
            id="bold_inside_list_item",
        ),
        pytest.param(
            "## Вызов `f()`",
            "Вызов f()",
            [("bold", 0, 6, None, None), ("code", 6, 3, None, None)],
            id="code_inside_heading",
        ),
        pytest.param(
            "- a\n  - b\n    - c",
            "• a\n  • b\n    • c",
            [],
            id="nested_list_indents_two_spaces",
        ),
        pytest.param(
            "3. a\n4. b",
            "3. a\n4. b",
            [],
            id="ordered_list_keeps_start_number",
        ),
        pytest.param(
            "строка 1\nстрока 2",
            "строка 1\nстрока 2",
            [],
            id="soft_break_kept",
        ),
        pytest.param(
            "> цитата **x**",
            "цитата x",
            [("blockquote", 0, 8, None, None), ("bold", 7, 1, None, None)],
            id="blockquote",
        ),
        pytest.param(
            "~~старое~~",
            "старое",
            [("strikethrough", 0, 6, None, None)],
            id="strikethrough",
        ),
        pytest.param(r"2 \* 3 &amp; 4", "2 * 3 & 4", [], id="escapes_are_resolved"),
        pytest.param(
            "[файл](docs/a.md)",
            "файл",
            [],
            id="relative_link_stays_plain_text",
        ),
    ],
)
def test_render_blocks(
    markdown: str, text: str, entities: list[EntityTuple]
) -> None:
    blocks = render_blocks(markdown)

    assert len(blocks) == 1
    assert blocks[0].text == text
    assert as_tuples(blocks[0]) == entities


def test_render_blocks_returns_one_block_per_markdown_block() -> None:
    blocks = render_blocks(f"# Заголовок\n\nабзац\n\n{FENCE}\ncode\n{FENCE}\n\n- a\n- b")

    assert [b.text for b in blocks] == ["Заголовок", "абзац", "code", "• a\n• b"]


def test_render_blocks_empty_input_gives_no_blocks() -> None:
    assert render_blocks("") == []
    assert render_blocks("\n\n") == []


def test_table_lines_have_equal_length() -> None:
    (block,) = render_blocks("| a | bbbb |\n|---|---|\n| cccccc | d |\n| e | f |")

    lengths = {len(line) for line in block.text.split("\n")}
    assert len(lengths) == 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("abc", 3, id="ascii"),
        pytest.param("да", 2, id="cyrillic"),
        pytest.param("😀", 2, id="astral_symbol_is_two_units"),
        pytest.param("", 0, id="empty"),
    ],
)
def test_utf16_len(text: str, expected: int) -> None:
    assert utf16_len(text) == expected


def test_plain_has_no_entities() -> None:
    assert plain("a *b*") == RichText(text="a *b*", entities=[])


def test_monospace_wraps_whole_text_in_pre() -> None:
    rich = monospace("😀 x")

    assert rich.text == "😀 x"
    assert as_tuples(rich) == [("pre", 0, 4, None, None)]


def test_pack_joins_small_blocks_into_one_message() -> None:
    messages = pack_messages([plain("a"), plain("b")])

    assert [m.text for m in messages] == ["a\n\nb"]


def test_pack_shifts_entities_of_next_block_in_utf16() -> None:
    second = RichText(
        text="😀 x", entities=[Entity(type="code", offset=3, length=1)]
    )

    (message,) = pack_messages([plain("a😀"), second])

    assert message.text == "a😀\n\n😀 x"
    assert as_tuples(message) == [("code", 8, 1, None, None)]


def test_pack_empty_list_gives_no_messages() -> None:
    assert pack_messages([]) == []


def test_pack_splits_at_block_boundary() -> None:
    blocks = [plain("a" * 2000), plain("b" * 2000), plain("c" * 2000)]

    messages = pack_messages(blocks)

    assert [m.text for m in messages] == ["a" * 2000 + "\n\n" + "b" * 2000, "c" * 2000]


def test_pack_splits_huge_code_block_keeping_language() -> None:
    code = "\n".join(f"line_{i:04d} = {i}" for i in range(600))
    assert len(code) > 9000
    (block,) = render_blocks(f"{FENCE}python\n{code}\n{FENCE}")

    messages = pack_messages([block])

    assert len(messages) == 3
    for message in messages:
        (pre,) = pre_entities(message)
        assert pre.language == "python"
        assert (pre.offset, pre.length) == (0, utf16_len(message.text))
        assert utf16_len(message.text) <= MESSAGE_LIMIT
    assert "\n".join(m.text for m in messages) == code


def test_pack_hard_cuts_code_line_longer_than_limit() -> None:
    (block,) = render_blocks(f"{FENCE}\n{'x' * 9000}\n{FENCE}")

    messages = pack_messages([block])

    assert "".join(m.text for m in messages) == "x" * 9000
    assert all(utf16_len(m.text) <= MESSAGE_LIMIT for m in messages)


def test_pack_never_exceeds_limit() -> None:
    messages = pack_messages([plain("a" * 9000)])

    assert len(messages) == 3
    assert all(utf16_len(m.text) <= MESSAGE_LIMIT for m in messages)
    assert "".join(m.text for m in messages) == "a" * 9000


def test_pack_counts_limit_in_utf16_units() -> None:
    messages = pack_messages([plain("😀" * 3000)])

    assert all(utf16_len(m.text) <= MESSAGE_LIMIT for m in messages)
    assert "".join(m.text for m in messages) == "😀" * 3000


def test_pack_prefers_newline_then_space_for_paragraph_cut() -> None:
    words = " ".join(["слово"] * 1500)
    lines = "\n".join(["строка из слов"] * 500)

    for source in (words, lines):
        messages = pack_messages([plain(source)], limit=1000)
        assert all(utf16_len(m.text) <= 1000 for m in messages)
        assert not any(m.text.startswith((" ", "\n")) for m in messages)
    by_line = pack_messages([plain(lines)], limit=1000)
    assert all(m.text.split("\n")[-1] == "строка из слов" for m in by_line)
    by_word = pack_messages([plain(words)], limit=1000)
    assert all(word == "слово" for m in by_word for word in m.text.split(" "))


def test_pack_clips_entity_across_split() -> None:
    text = " ".join(["слово"] * 1000)
    block = RichText(
        text=text, entities=[Entity(type="bold", offset=0, length=utf16_len(text))]
    )

    messages = pack_messages([block])

    assert len(messages) == 2
    for message in messages:
        assert as_tuples(message) == [("bold", 0, utf16_len(message.text), None, None)]


def test_pack_clips_entity_that_covers_only_part_of_text() -> None:
    text = "a" * 5000
    block = RichText(
        text=text, entities=[Entity(type="bold", offset=4000, length=200)]
    )

    first, second = pack_messages([block])

    assert as_tuples(first) == [("bold", 4000, 96, None, None)]
    assert as_tuples(second) == [("bold", 0, 104, None, None)]


def test_code_inside_bold_splits_outer_entity() -> None:
    (block,) = render_blocks("**вызов `f()` тут**")

    assert block.text == "вызов f() тут"
    assert as_tuples(block) == [
        ("bold", 0, 6, None, None),
        ("code", 6, 3, None, None),
        ("bold", 9, 4, None, None),
    ]


def test_code_inside_heading_keeps_only_code() -> None:
    (block,) = render_blocks("## `x`")

    assert as_tuples(block) == [("code", 0, 1, None, None)]


def overlaps(a: Entity, b: Entity) -> bool:
    return a.offset < b.offset + b.length and b.offset < a.offset + a.length


@pytest.mark.parametrize(
    "markdown",
    [
        pytest.param("**a `b` c** и [`x` ссылка](https://x.y)", id="bold_and_link"),
        pytest.param("## `x` и `y` заголовок", id="heading_two_codes"),
        pytest.param(f"> цитата\n>\n> {FENCE}py\n> x = 1\n> {FENCE}", id="quote_with_pre"),
        pytest.param(f"- **п {'`c` ' * 3}**\n\n  {FENCE}\n  z\n  {FENCE}", id="list_with_pre"),
    ],
)
def test_no_entity_overlaps_code_or_pre(markdown: str) -> None:
    blocks = render_blocks(markdown)
    # Склейка и принудительная нарезка двигают и обрезают entities - инвариант должен держаться.
    messages = [*blocks, *pack_messages([*blocks, *blocks], limit=20)]

    for message in messages:
        for code in (e for e in message.entities if e.type in ("code", "pre")):
            others = [e for e in message.entities if e is not code]
            assert not any(overlaps(code, other) for other in others)
