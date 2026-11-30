import asyncio
import json
import logging
import re
import tempfile
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from tg_bridge.config import Settings
from tg_bridge.context import BridgeContext
from tg_bridge.dispatcher import InlineDispatcher, QueueDispatcher
from tg_bridge.ports import AgentInfo, Keyboard, PromptOutcome, TerminalError, TopicMissing
from tg_bridge.richtext import RichText
from tg_bridge.state import BridgeState, PendingText, StateStore


# Вход AskUserQuestion, снятый с Claude Code 2.1.332.
COLOR_QUESTION: dict[str, Any] = {
    "questions": [
        {
            "question": "Which color?",
            "header": "Color",
            "options": [
                {"label": "Red", "description": "Red"},
                {"label": "Green", "description": "Green"},
                {"label": "Blue", "description": "Blue"},
            ],
            "multiSelect": False,
        }
    ]
}


def pending(*texts: str, created_at: datetime) -> list[PendingText]:
    """Отложенные тексты для pending_launch с одним временем создания."""
    return [PendingText(text=text, created_at=created_at) for text in texts]


def pending_texts(state: BridgeState) -> dict[str, list[str]]:
    """pending_launch без времени создания: так проще сравнивать в тестах."""
    return {key: [item.text for item in items] for key, items in state.pending_launch.items()}


@pytest.fixture(autouse=True)
def clean_bridge_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Переменные моста из окружения тестов не должны влиять на результат."""
    for key in (
        "TG_BRIDGE_SOCKET",
        "TG_BRIDGE_LAUNCH_ARGS",
        "TG_BRIDGE_NO_ADOPT_CWDS",
        "TG_BRIDGE_TRANSCRIBE_SCRIPT",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    path = tmp_path / "env"
    path.write_text(
        "# секреты моста\n"
        "TG_BRIDGE_BOT_TOKEN=123:secret-token\n"
        "TG_BRIDGE_GROUP_ID=-1001234567890\n"
        "TG_BRIDGE_USER_ID=123456789\n",
        encoding="utf-8",
    )
    return path


# Заглушка rex: записывает аргументы и stdin каждого вызова и отвечает из файлов сценария.
# Ключ ответа — команда (`send`, `capture`), а для `rex do` — `do-<имя скрипта>`: имя стоит
# в первой строке скрипта. Ответ `<ключ>.<N>.*` идёт на N-й вызов с этим ключом, `<ключ>.*` —
# на остальные: так тест задаёт, что панель отвечает на каждом опросе.
FAKE_REX = """#!/bin/sh
base="$(dirname "$0")/rex_state"
key="$1"
if [ "$1" = "do" ]; then
  key="do-$(printf '%s' "$3" | sed -n '1s/^local SCRIPT = "\\([a-z_]*\\)".*/\\1/p')"
fi
mkdir -p "$base/calls"
n=$(ls "$base/calls" | grep -c 'args$')
call="$base/calls/$(printf '%04d' "$n")"
printf '%s\\0' "$@" > "$call.args"
printf '%s' "${REX_BLOCK-}" > "$call.block"
cat > "$call.stdin"
count=$(cat "$base/$key.count" 2>/dev/null || echo 0)
echo $((count + 1)) > "$base/$key.count"
step="$key.$count"
[ -f "$base/$step.rc" ] || step="$key"
[ -f "$base/$step.sleep" ] && sleep "$(cat "$base/$step.sleep")"
[ -f "$base/$step.out" ] && cat "$base/$step.out"
[ -f "$base/$step.err" ] && cat "$base/$step.err" >&2
if [ -f "$base/$step.rc" ]; then exit "$(cat "$base/$step.rc")"; fi
exit 0
"""

REX_SCRIPT_NAME = re.compile(r'local SCRIPT = "([a-z_]+)"')


class RexCall(BaseModel):
    # У `rex do` вместо текста скрипта стоит его имя в угловых скобках.
    args: list[str]
    stdin: str = ""
    # Значение REX_BLOCK, с которым запущена команда.
    own_pane: str = ""


class FakeRex:
    def __init__(self, root: Path) -> None:
        self.executable = root / "rex"
        self.state_dir = root / "rex_state"
        self.state_dir.mkdir()
        self.executable.write_text(FAKE_REX)
        self.executable.chmod(0o755)

    def respond(
        self,
        command: str,
        *,
        stdout: str = "",
        stderr: str = "",
        returncode: int = 0,
        call_index: int | None = None,
    ) -> None:
        """`command` — команда CLI (`send-key`) или `do-<имя скрипта>`.

        `call_index` — номер вызова этой команды с нуля; без него ответ идёт на все вызовы,
        которым не задан свой.
        """
        step = command if call_index is None else f"{command}.{call_index}"
        (self.state_dir / f"{step}.out").write_text(stdout)
        (self.state_dir / f"{step}.err").write_text(stderr)
        (self.state_dir / f"{step}.rc").write_text(str(returncode))

    def hang(self, command: str, *, seconds: float) -> None:
        (self.state_dir / f"{command}.sleep").write_text(str(seconds))

    def calls(self) -> list[RexCall]:
        calls_dir = self.state_dir / "calls"
        if not calls_dir.exists():
            return []
        calls: list[RexCall] = []
        for path in sorted(calls_dir.glob("*.args")):
            args = path.read_text().split("\0")[:-1]
            if args[:2] == ["do", "-e"]:
                name = REX_SCRIPT_NAME.match(args[2])
                args[2] = f"<{name.group(1) if name else '?'}>"
            calls.append(
                RexCall(
                    args=args,
                    stdin=path.with_suffix(".stdin").read_text(),
                    own_pane=path.with_suffix(".block").read_text(),
                )
            )
        return calls


@pytest.fixture
def fake_rex(tmp_path: Path) -> FakeRex:
    return FakeRex(root=tmp_path)


# Низ экрана Claude Code 2.1.332 в разных состояниях, снят из живой сессии.
SCREEN_IDLE = """● ок

✻ Cooked for 1s · done 7:00 AM
                                                            ◐ medium · /effort
────────────────────────────────────────────────────────────────────────────────
❯ 
────────────────────────────────────────────────────────────────────────────────
  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"""

SCREEN_TYPED = """● ок

────────────────────────────────────────────────────────────────────────────────
❯ Посчитай медленно от 1 до 30, каждое число с новой строки, и после каждого
  числа напиши одно предложение.
────────────────────────────────────────────────────────────────────────────────
  ⏵⏵ bypass permissions on (shift+tab to cycle)"""

SCREEN_WORKING = """* Forming… (1s · ↓ 23 tokens · thinking)
  ⎿  Tip: Hit shift+tab to cycle between manual mode, auto-accept edit mode, and
     plan mode

────────────────────────────────────────────────────────────────────────────────
❯ 
────────────────────────────────────────────────────────────────────────────────
  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt"""

SCREEN_NARROW_IDLE = """❯ /effort
  ⎿  Cancelled

─────────────────────────────────
❯ 
─────────────────────────────────
  ⏵⏵ bypass permissions on (shift+tab to cycle)"""

SCREEN_SWITCH_MODEL = """✻ Sautéed for 1m 13s · done 7:33 AM
▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
  Switch model?
  Your next response will be slower and use more tokens

  ❯ 1. Yes, switch to Sonnet 5.5
    2. No, go back

  Enter to confirm · Esc to cancel"""

SCREEN_MODEL_PICKER = """    3.  Fable 5.2              For your toughest challenges
    4.  Sonnet 5.5             Most efficient for simpler tasks
  ❯ 5.  Haiku 5.5 ✔            Fastest for quick answers
    ↓ 1 more

  ◐ Medium effort (default) ←/→ to adjust

  s to use this session only · Enter to save · Esc to cancel"""

SCREEN_STATUS_PANEL = """  Model:             haiku (claude-haiku-5-5)
  MCP servers:       3 connected · /mcp
  Setting sources:   User settings

  ←/→ to switch · Esc to close"""

SCREEN_RESUME_PICKER = """  │ ⌕ Search…                                                                │
  ╰──────────────────────────────────────────────────────────────────────────╯
    probe2

  ❯ Попытка 1
    46 minutes ago · HEAD · 474KB

  Type to search · Enter to resume · Esc to close"""

SCREEN_EFFORT_PANEL = """         Faster                             Smarter
         ──────────▲───────────────────────────────      Ultracode  off
         low     medium     high     xhigh      max      Tab to toggle

  ←/→ to adjust · s to use this session only · Enter to save · Esc to cancel"""

SCREEN_TRUST_DIALOG = """────────────────────────────────────────────────────────────────────────────────
 Accessing workspace:

 Quick safety check: Is this a project you created or one you trust?

 ❯ No, exit
   Yes, I trust this folder

 Enter to confirm · Esc to cancel"""


class FakeClock:
    """Поддельное время: sleep двигает now вперёд и запоминает паузы."""

    def __init__(self) -> None:
        self.current = 1000.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.current

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


class FakeBotApi:
    """Подставной Bot API: отвечает по сценарию на каждый метод и запоминает запросы.

    Элемент сценария — (HTTP-статус, тело JSON) или исключение, которое надо бросить.
    Последний элемент повторяется; без сценария метод отвечает ok.
    """

    TOKEN = "123:secret-token"

    def __init__(self) -> None:
        self.script: dict[str, list[tuple[int, dict[str, Any]] | Exception]] = {}
        self.requests: list[httpx.Request] = []
        self.counter = 0

    def respond(self, method: str, *steps: tuple[int, dict[str, Any]] | Exception) -> None:
        self.script[method] = list(steps)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        method = request.url.path.rsplit("/", 1)[-1]
        steps = self.script.get(method)
        if steps:
            step = steps.pop(0) if len(steps) > 1 else steps[0]
            if isinstance(step, Exception):
                raise step
            status, body = step
            return httpx.Response(status, json=body)
        self.counter += 1
        return httpx.Response(200, json={"ok": True, "result": {"message_id": self.counter}})

    def calls(self, method: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(f"/{method}")]

    def json_of(self, request: httpx.Request) -> dict[str, Any]:
        return json.loads(request.content)


@pytest.fixture
def bot_api() -> FakeBotApi:
    return FakeBotApi()


class SentText(BaseModel):
    message_id: int
    thread_id: int | None
    rich: RichText
    silent: bool
    keyboard: Keyboard | None
    reply_to: int | None


class SentDocument(BaseModel):
    message_id: int
    thread_id: int | None
    filename: str
    content: bytes
    caption: str | None
    silent: bool


class EditedText(BaseModel):
    message_id: int
    rich: RichText
    keyboard: Keyboard | None = None


class FakeMessenger:
    """Подставной Messenger: запоминает каждый вызов, выдаёт возрастающие номера.

    `texts`, `documents` и остальные списки — по методам; `calls` — имена всех методов
    по порядку вызова. `fail_once_in(thread_id)` — следующая отправка в эту тему бросит
    TopicMissing, как будто тему удалили. `send_text_errors` — ошибки следующих send_text. `hold_thread(thread_id)` — отправки текста в эту
    тему и отправки файлов в неё ждут, пока тест не выставит возвращённое событие.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.texts: list[SentText] = []
        self.documents: list[SentDocument] = []
        self.topics: list[str] = []
        self.reactions: list[tuple[int, str]] = []
        # Темы, в которых показан индикатор «печатает…», по порядку вызовов.
        self.typing: list[int | None] = []
        self.cleared_keyboards: list[int] = []
        self.edits: list[EditedText] = []
        self.callback_answers: list[tuple[str, str | None]] = []
        self.downloads: list[tuple[str, Path]] = []
        # Содержимое файлов для download_file по file_id; неизвестный file_id — пустой файл.
        self.files: dict[str, bytes] = {}
        # Ошибка, которую бросит download_file вместо скачивания.
        self.download_error: Exception | None = None
        # Ошибки, которые по очереди бросят следующие вызовы send_text.
        self.send_text_errors: list[Exception] = []
        # Ошибки, которые по очереди бросят следующие вызовы create_topic.
        self.create_topic_errors: list[Exception] = []
        self._missing_threads: set[int] = set()
        self._held_threads: dict[int, asyncio.Event] = {}
        self._next_message_id = 100
        self._next_thread_id = 10

    def fail_once_in(self, thread_id: int) -> None:
        self._missing_threads.add(thread_id)

    def hold_thread(self, thread_id: int) -> asyncio.Event:
        release = asyncio.Event()
        self._held_threads[thread_id] = release
        return release

    def _message_id(self) -> int:
        self._next_message_id += 1
        return self._next_message_id

    def _check_topic(self, thread_id: int | None) -> None:
        if thread_id is not None and thread_id in self._missing_threads:
            self._missing_threads.discard(thread_id)
            raise TopicMissing(f"нет темы {thread_id}")

    async def send_text(
        self,
        *,
        thread_id: int | None,
        rich: RichText,
        silent: bool = False,
        keyboard: Keyboard | None = None,
        reply_to: int | None = None,
    ) -> int:
        self.calls.append("send_text")
        if thread_id is not None and thread_id in self._held_threads:
            await self._held_threads[thread_id].wait()
        self._check_topic(thread_id)
        if self.send_text_errors:
            raise self.send_text_errors.pop(0)
        message_id = self._message_id()
        self.texts.append(
            SentText(
                message_id=message_id,
                thread_id=thread_id,
                rich=rich,
                silent=silent,
                keyboard=keyboard,
                reply_to=reply_to,
            )
        )
        return message_id

    async def send_document(
        self,
        *,
        thread_id: int | None,
        filename: str,
        content: bytes,
        caption: str | None = None,
        silent: bool = False,
    ) -> int:
        self.calls.append("send_document")
        if thread_id is not None and thread_id in self._held_threads:
            await self._held_threads[thread_id].wait()
        self._check_topic(thread_id)
        message_id = self._message_id()
        self.documents.append(
            SentDocument(
                message_id=message_id,
                thread_id=thread_id,
                filename=filename,
                content=content,
                caption=caption,
                silent=silent,
            )
        )
        return message_id

    async def create_topic(self, *, name: str) -> int:
        self.calls.append("create_topic")
        if self.create_topic_errors:
            raise self.create_topic_errors.pop(0)
        self.topics.append(name)
        self._next_thread_id += 1
        return self._next_thread_id

    async def set_reaction(self, *, message_id: int, emoji: str) -> None:
        self.calls.append("set_reaction")
        self.reactions.append((message_id, emoji))

    async def send_typing(self, *, thread_id: int | None) -> None:
        self.typing.append(thread_id)

    async def clear_keyboard(self, *, message_id: int) -> None:
        self.calls.append("clear_keyboard")
        self.cleared_keyboards.append(message_id)

    async def edit_text(
        self, *, message_id: int, rich: RichText, keyboard: Keyboard | None
    ) -> None:
        self.calls.append("edit_text")
        self.edits.append(EditedText(message_id=message_id, rich=rich, keyboard=keyboard))

    async def answer_callback(self, *, callback_id: str, text: str | None = None) -> None:
        self.calls.append("answer_callback")
        self.callback_answers.append((callback_id, text))

    async def download_file(self, *, file_id: str, dest: Path) -> Path:
        self.calls.append("download_file")
        self.downloads.append((file_id, dest))
        if self.download_error is not None:
            raise self.download_error
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.files.get(file_id, b""))
        return dest


class FakeTerminal:
    """Подставной Terminal: ответы задаются полями, вызовы копятся в списках."""

    def __init__(self) -> None:
        self.agents: list[AgentInfo] = []
        self.prompt_outcome = PromptOutcome.ACCEPTED
        # Ответы prompt по очереди (исход или ошибка); пустая очередь — prompt_error/prompt_outcome.
        self.prompt_results: list[PromptOutcome | TerminalError] = []
        # False — панели нет: send_keys, send_text и start_claude вернут False.
        self.pane_exists = True
        self.screen: str | None = ""
        self.new_tab_pane_id = "new-pane"
        self.prompts: list[tuple[str, str]] = []
        self.keys: list[tuple[str, list[str]]] = []
        self.sent_texts: list[tuple[str, str]] = []
        self.screen_reads: list[tuple[str, int]] = []
        self.opened_tabs: list[tuple[Path, str, str | None]] = []
        # (pane_id, continue_session, resume_session_id) каждого запуска.
        self.started: list[tuple[str, bool, str | None]] = []
        # Ошибка, которую бросит prompt вместо ответа.
        self.prompt_error: TerminalError | None = None
        # Ошибка, которую бросит list_agents вместо списка.
        self.list_agents_error: TerminalError | None = None
        # Ошибки, которые бросят send_keys и read_screen вместо ответа.
        self.send_keys_error: TerminalError | None = None
        self.read_screen_error: TerminalError | None = None
        # Ответы start_claude по очереди; пустая очередь — ответ по pane_exists.
        self.start_results: list[bool] = []
        # Ответы shell_in_foreground по очереди; пустая очередь — оболочка, а без панели None.
        self.shell_results: list[bool | None] = []
        # Имена всех вызванных методов по порядку.
        self.calls: list[str] = []

    async def list_agents(self) -> list[AgentInfo]:
        self.calls.append("list_agents")
        if self.list_agents_error is not None:
            raise self.list_agents_error
        return list(self.agents)

    async def prompt(self, *, pane_id: str, text: str) -> PromptOutcome:
        self.calls.append("prompt")
        self.prompts.append((pane_id, text))
        if self.prompt_results:
            result = self.prompt_results.pop(0)
            if isinstance(result, TerminalError):
                raise result
            return result
        if self.prompt_error is not None:
            raise self.prompt_error
        return self.prompt_outcome

    async def send_keys(self, *, pane_id: str, keys: list[str]) -> bool:
        self.calls.append("send_keys")
        self.keys.append((pane_id, keys))
        if self.send_keys_error is not None:
            raise self.send_keys_error
        return self.pane_exists

    async def send_text(self, *, pane_id: str, text: str) -> bool:
        self.calls.append("send_text")
        self.sent_texts.append((pane_id, text))
        return self.pane_exists

    async def read_screen(self, *, pane_id: str, lines: int = 40) -> str | None:
        self.calls.append("read_screen")
        self.screen_reads.append((pane_id, lines))
        if self.read_screen_error is not None:
            raise self.read_screen_error
        return self.screen if self.pane_exists else None

    async def open_tab(self, *, cwd: Path, label: str, workspace_id: str | None) -> str:
        self.calls.append("open_tab")
        self.opened_tabs.append((cwd, label, workspace_id))
        return self.new_tab_pane_id

    async def start_claude(
        self,
        *,
        pane_id: str,
        continue_session: bool = False,
        resume_session_id: str | None = None,
    ) -> bool:
        self.calls.append("start_claude")
        self.started.append((pane_id, continue_session, resume_session_id))
        if self.start_results:
            return self.start_results.pop(0)
        return self.pane_exists

    async def shell_in_foreground(self, *, pane_id: str) -> bool | None:
        self.calls.append("shell_in_foreground")
        if self.shell_results:
            return self.shell_results.pop(0)
        return True if self.pane_exists else None


class WallClock:
    """Управляемые часы для BridgeContext.now: время в UTC, двигается только через advance."""

    def __init__(self) -> None:
        self.current = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, *, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


@pytest.fixture
def messenger() -> FakeMessenger:
    return FakeMessenger()


@pytest.fixture
def terminal() -> FakeTerminal:
    return FakeTerminal()


@pytest.fixture
def wall_clock() -> WallClock:
    return WallClock()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return tmp_path / "Workspace"


@pytest.fixture
def settings(tmp_path: Path, workspace: Path) -> Settings:
    return Settings(
        bot_token=FakeBotApi.TOKEN,
        group_chat_id=-1001234567890,
        user_id=123456789,
        workspace_root=workspace,
        state_path=tmp_path / "state" / "state.json",
        inbox_dir=tmp_path / "inbox",
        socket_path=tmp_path / "bridge.sock",
        transcribe_script=tmp_path / "transcribe.sh",
    )


class FakePauses:
    """Паузы моста: не ждёт, а записывает длительность и что терминал успел до паузы."""

    def __init__(self, terminal: FakeTerminal) -> None:
        self._terminal = terminal
        self.seconds: list[float] = []
        self.terminal_calls_before: list[list[str]] = []

    async def sleep(self, seconds: float) -> None:
        self.seconds.append(seconds)
        self.terminal_calls_before.append(list(self._terminal.calls))


@pytest.fixture
def pauses(terminal: FakeTerminal) -> FakePauses:
    return FakePauses(terminal)


@pytest.fixture
def ctx(
    settings: Settings,
    messenger: FakeMessenger,
    terminal: FakeTerminal,
    wall_clock: WallClock,
    pauses: "FakePauses",
) -> BridgeContext:
    return BridgeContext(
        settings=settings,
        state=BridgeState(),
        store=StateStore(path=settings.state_path),
        messenger=messenger,
        terminal=terminal,
        now=wall_clock.now,
        dispatcher=InlineDispatcher(),
        sleep=pauses.sleep,
    )


@pytest.fixture
async def queue_dispatcher() -> AsyncIterator[QueueDispatcher]:
    dispatcher = QueueDispatcher()
    yield dispatcher
    # Задания, которые тест оставил висеть, не должны пережить его цикл событий.
    await dispatcher.cancel()


@pytest.fixture
def queued_ctx(ctx: BridgeContext, queue_dispatcher: QueueDispatcher) -> BridgeContext:
    """Контекст с настоящими очередями по проектам, как в работающем мосте."""
    ctx.dispatcher = queue_dispatcher
    return ctx


class FakeUpdatesClient:
    """Подставной источник getUpdates: отдаёт пачки по сценарию, потом ждёт без конца.

    Элемент сценария — список обновлений или исключение, которое надо бросить.
    """

    def __init__(self) -> None:
        self.batches: list[list[dict[str, Any]] | Exception] = []
        self.offsets: list[int | None] = []
        self.exhausted = asyncio.Event()

    async def get_updates(self, *, offset: int | None, timeout: int = 50) -> list[dict[str, Any]]:
        self.offsets.append(offset)
        if not self.batches:
            self.exhausted.set()
            await asyncio.Event().wait()
        step = self.batches.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


@pytest.fixture
def updates_client() -> FakeUpdatesClient:
    return FakeUpdatesClient()


# Чужая запись SessionStart из настоящего ~/.claude/settings.json: install-hooks её не трогает.
FOREIGN_SESSION_START = {
    "matcher": "startup|resume|clear",
    "hooks": [{"type": "command", "command": "\"$HOME/.claude/hooks/telegram-session-ping.sh\""}],
}


@pytest.fixture
def settings_file(tmp_path: Path) -> Path:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "model": "opus",
                "permissions": {"defaultMode": "bypassPermissions"},
                "hooks": {"SessionStart": [FOREIGN_SESSION_START]},
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def bridge_socket_path() -> Path:
    # Путь unix-сокета ограничен ~100 байтами, tmp_path может не влезть.
    return Path(tempfile.mkdtemp(dir="/tmp")) / "bridge.sock"


@pytest.fixture
def unset_httpx_log_levels() -> Iterator[None]:
    """Уровни логгеров httpx глобальны: их уже мог поднять любой созданный TelegramClient."""
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    saved = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.NOTSET)
    yield
    for logger, level in zip(loggers, saved, strict=True):
        logger.setLevel(level)
