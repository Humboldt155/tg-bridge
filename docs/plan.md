# План: мост между темами Telegram и сессиями Claude Code в Herdr

Документ написан до переноса моста в отдельный проект: пути вида telegram/bridge/ относятся к прежнему расположению в manager.

План описывает первую версию. Позже режим «ушёл» стал переключаться сам: сообщение из Telegram включает его, ввод с клавиатуры выключает. Где план говорит иначе, верно описание в `design.md` и `README.md`.

**Исполнителю:** выполняйте план по задачам через superpowers:subagent-driven-development или superpowers:executing-plans. Шаги отмечайте в чекбоксах.

**Цель:** сообщение в теме группы Telegram уходит в сессию Claude Code этого проекта в Herdr, а ответ, вопросы и файлы приходят в ту же тему.

**Архитектура:** один процесс `tg-bridge` на VPS. Он слушает второго бота (long polling), принимает события хуков Claude Code через unix-сокет и управляет панелями через CLI `herdr`. Логика лежит в трёх обработчиках — событие хука, обновление Telegram, тик наблюдателя. Telegram и Herdr спрятаны за интерфейсами `Messenger` и `Terminal`, в тестах их заменяют записывающие двойники.

**Стек:** Python 3.13, uv, httpx, pydantic, markdown-it-py, Pillow, pytest + pytest-asyncio. Скрипты хука и `tg-send` — только стандартная библиотека, системный `/usr/bin/python3` (3.12).

**Дизайн:** `docs/superpowers/specs/2026-11-26-telegram-topics-bridge-design.md`

## Общие ограничения

- Мост не обращается к Anthropic и не вызывает модели. Сеть: только `api.telegram.org` и то, что делает `telegram/transcribe.sh` (Groq).
- Мост обрабатывает обновление, только если чат — группа из настроек и отправитель — пользователь из настроек (`123456789`). Остальное отбрасывает молча. То же для нажатий кнопок.
- Секреты — в `~/.config/tg-bridge/env` (права `600`): `TG_BRIDGE_BOT_TOKEN`, `TG_BRIDGE_GROUP_ID`, `TG_BRIDGE_USER_ID`. В проект и в журнал они не попадают.
- Скрипт хука всегда выходит с кодом 0 и не дольше чем за 1 секунду. В `settings.json` у него `timeout: 5`.
- Порядок и параллельность. События одного проекта (события хуков его панелей, сообщения его темы, тики его сессий) обрабатываются строго по порядку прихода. Разные проекты друг друга не ждут: долгая отправка, расшифровка или пауза лимита в одной теме не задерживает другую. Команды главной темы идут своей очередью. Обработчик меняет состояние только своего проекта.
- Текст в `herdr agent prompt` и `herdr pane send-text` передаётся одним аргументом, без разделителя `--`: Herdr 0.9.5 печатает `--` в панель как текст. Текст с `-` в начале проходит и так (проверено).
- Удаление в коде есть в одном месте: файлы старше 7 дней в `~/.cache/tg-bridge/inbox/` (одобрено пользователем 2026-11-26). Другого удаления файлов не добавлять. Сокет лежит в каталоге, который создаёт и убирает systemd (`RuntimeDirectory`).
- Файлы `~/.claude/hooks/herdr-agent-state.sh`, `telegram/relay.sh`, `telegram/transcribe.sh`, `telegram/resize_image.sh` не менять.
- Лимиты Telegram: сообщение — 4096 единиц UTF-16, смещения разметки — в единицах UTF-16, в группу — не больше 20 сообщений в минуту, файл — до 50 МБ, данные кнопки — до 64 байт.
- Порог файла `.md` — 10 000 единиц UTF-16. Размер фото — 1024 px по большей стороне, JPEG, качество 85.
- Стиль кода — по `~/.claude/CLAUDE.md`: именованные аргументы, PEP 604 и 695, типы возвращаемых значений, DTO на pydantic, пустые `__init__.py`, фикстуры в `conftest.py`, `parametrize` с `id=`, `asyncio_mode = "auto"`.
- Комментарии и тексты для пользователя — на русском, имена — на английском.
- Коммитов в плане нет: `.git` есть только на Mac, коммит — по просьбе пользователя.
- Тесты запускать так: `uv run --project telegram/bridge pytest telegram/bridge/tests -q`.
- Перед первым `uv sync` назвать пользователю размер загрузки (около 25 МБ) и получить «да».

## На что смотреть при ревью

1. В ответе перед кодом стоят эмодзи или кириллица — подсветка не съезжает: смещения считаются в UTF-16. Тест в задаче 2.
2. Один блок кода длиннее 4096 — он приходит несколькими блоками с тем же языком, а не обрезается и не роняет отправку. Тест в задаче 2.
3. Пользователь удалил тему в Telegram — мост создаёт тему заново и отправляет ответ туда. Тест в задаче 6.
4. Вкладку закрыли в Herdr без `/exit` — сообщение из Telegram получает «Сессии нет» с кнопкой «Запустить», а не ошибку. Тест в задаче 7.
5. `/clear` меняет `session_id` — тема, признак «ведёт Telegram» и последний ответ остаются за панелью. Тест в задаче 6.

## Структура файлов

```
telegram/bridge/
  pyproject.toml              проект tg-bridge: зависимости, настройки pytest
  tg-bridge.service           служба systemd пользователя
  bin/tg-bridge-hook          хук Claude Code → сокет (python3 -I, stdlib)
  bin/tg-send                 отправка файла из сессии (python3 -I, stdlib)
  bin/install-hooks           дописывает хуки в ~/.claude/settings.json
  src/tg_bridge/
    __init__.py               пустой
    config.py                 Settings, load_settings
    events.py                 HookEvent, запросы сокета
    state.py                  BridgeState и StateStore
    richtext.py               Markdown → текст с разметкой, нарезка
    ports.py                  Messenger, Terminal, общие DTO
    herdr.py                  HerdrClient (Terminal)
    telegram_api.py           TelegramClient (Messenger), разбор обновлений
    routing.py                чистые правила: имя темы, куда идёт ответ
    prompts.py                сообщения с вопросами и клавиатуры
    attachments.py            вложения: скачать, расшифровать, уменьшить, чистка
    context.py                BridgeContext: всё, что нужно обработчикам
    dispatcher.py             очереди по проектам
    outbound.py               handle_hook_event, handle_send_file
    inbound.py                handle_update
    watcher.py                handle_tick
    socket_server.py          unix-сокет
    __main__.py               сборка и циклы
  tests/
    __init__.py               пустой
    conftest.py               FakeMessenger, FakeTerminal, фикстуры
    test_*.py
telegram/bridge.md            описание для людей
```

---

### Задача 1: каркас проекта, настройки, события, состояние

**Файлы:**
- Создать: `telegram/bridge/pyproject.toml`, `src/tg_bridge/__init__.py`, `config.py`, `events.py`, `state.py`, `tests/__init__.py`, `tests/conftest.py`, `tests/test_config.py`, `tests/test_events.py`, `tests/test_state.py`

**Интерфейсы (даёт дальше):**

```python
# config.py
class Settings(BaseModel):
    bot_token: str
    group_chat_id: int
    user_id: int
    workspace_root: Path          # ~/Workspace
    state_path: Path              # ~/.local/state/tg-bridge/state.json
    inbox_dir: Path               # ~/.cache/tg-bridge/inbox
    socket_path: Path             # /run/user/<uid>/tg-bridge/bridge.sock, переопределяется TG_BRIDGE_SOCKET
    transcribe_script: Path       # <репозиторий>/telegram/transcribe.sh
    herdr_executable: str = "herdr"
    launch_args: list[str] = []   # флаги claude для кнопки «Запустить»: TG_BRIDGE_LAUNCH_ARGS, разбор через shlex.split
def load_settings(*, env_file: Path) -> Settings   # читает KEY=VALUE; нет ключа → ValueError с именем ключа

# events.py
HOOK_EVENT_NAMES = ("SessionStart", "SessionEnd", "UserPromptSubmit", "Stop",
                    "PreToolUse", "PostToolUse", "PermissionRequest")
class HookEvent(BaseModel):
    name: str                      # одно из HOOK_EVENT_NAMES
    pane_id: str
    session_id: str
    cwd: Path
    source: str | None = None      # SessionStart: startup | resume | clear | compact
    reason: str | None = None      # SessionEnd: clear | prompt_input_exit | ...
    prompt: str | None = None
    last_assistant_message: str | None = None
    running_background_tasks: int = 0   # число background_tasks со status == "running"
    tool_name: str | None = None
    tool_input: dict[str, Any] | None = None
def parse_hook_event(*, pane_id: str, raw: dict[str, Any]) -> HookEvent | None  # None для чужого hook_event_name
class HookRequest(BaseModel):      # {"type": "hook", "pane_id": ..., "event": {...}}
class SendFileRequest(BaseModel):  # {"type": "send_file", "pane_id": ..., "path": ..., "caption": ...}
def parse_request(line: bytes) -> HookRequest | SendFileRequest   # иначе ValueError

# state.py
class Project(BaseModel): cwd: Path; name: str; thread_id: int; workspace_id: str | None = None
class StoredQuestion(BaseModel): tool_name: str; tool_input: dict[str, Any]
class Session(BaseModel):
    pane_id: str; session_id: str; cwd: Path; started_at: datetime
    led_by_telegram: bool = False
    pending_prompts: list[str] = []       # тексты, отправленные мостом и ещё не подтверждённые UserPromptSubmit
    open_turns: int = 0
    last_answer: str | None = None
    last_answer_tasks: int = 0            # фоновых задач на момент последнего ответа
    open_question: StoredQuestion | None = None
    quiet_ticks: int = 0                  # счётчик наблюдателя
class OpenPrompt(BaseModel):
    message_id: int; thread_id: int; pane_id: str
    kind: Literal["question", "multi", "plan", "permission", "screen"]
    option_count: int = 0
class BridgeState(BaseModel):
    away: bool = False
    projects: dict[str, Project] = {}     # ключ — str(cwd)
    sessions: dict[str, Session] = {}     # ключ — pane_id
    prompts: dict[int, OpenPrompt] = {}   # ключ — message_id
    pending_launch: dict[str, list[str]] = {}   # str(cwd) → тексты, ждущие запуска сессии
class StateStore:
    def __init__(self, *, path: Path) -> None
    def load(self) -> BridgeState         # нет файла → пустое состояние
    def save(self, state: BridgeState) -> None   # запись во временный файл рядом и os.replace
```

- [ ] **Шаг 1. Тесты (падают).**
  - `test_config.py`: `test_load_settings_reads_env_file`; `test_launch_args_are_split_like_shell` (`TG_BRIDGE_LAUNCH_ARGS=--model opus --effort high` → четыре аргумента; ключа нет → пустой список); `test_load_settings_missing_key_names_it` (параметры: каждый из трёх ключей, `id=` — имя ключа; в тексте ошибки есть имя ключа, значения токена нет).
  - `test_events.py`, параметризованный `test_parse_hook_event` на реальных образцах из раздела «Проверено на тестовой сессии» дизайна: `Stop` с `background_tasks` из двух задач, одна `running` → `running_background_tasks == 1`; `PreToolUse` с `AskUserQuestion` → `tool_input["questions"][0]["options"]` на месте; `SessionEnd` с `reason="clear"`; `hook_event_name="Notification"` → `None`. `test_parse_request_rejects_unknown_type`.
  - `test_state.py`: `test_load_without_file_gives_empty_state`; `test_save_then_load_roundtrip` (состояние с проектом, сессией, открытым вопросом); `test_save_leaves_no_temp_files` (в папке только `state.json`).
- [ ] **Шаг 2. `pyproject.toml`.** `name = "tg-bridge"`, `requires-python = ">=3.13"`, зависимости `httpx`, `pydantic`, `markdown-it-py`, `pillow`; группа `dev`: `pytest`, `pytest-asyncio`; `[tool.pytest.ini_options] asyncio_mode = "auto"`, `pythonpath = ["src"]`. Спросить пользователя про загрузку ~25 МБ, затем `uv sync --project telegram/bridge`.
- [ ] **Шаг 3. Реализовать `config.py`, `events.py`, `state.py`.**
- [ ] **Шаг 4. Тесты проходят.**

### Задача 2: Markdown → разметка Telegram и нарезка

**Файлы:** создать `src/tg_bridge/richtext.py`, `tests/test_richtext.py`

**Интерфейсы (даёт дальше):**

```python
MESSAGE_LIMIT = 4096
FILE_THRESHOLD = 10_000
class Entity(BaseModel):
    type: Literal["bold", "italic", "strikethrough", "code", "pre", "text_link", "blockquote"]
    offset: int; length: int            # единицы UTF-16
    language: str | None = None; url: str | None = None
class RichText(BaseModel): text: str; entities: list[Entity] = []
def utf16_len(text: str) -> int
def plain(text: str) -> RichText
def render_blocks(markdown: str) -> list[RichText]      # один блок Markdown → один RichText
def pack_messages(blocks: list[RichText], *, limit: int = MESSAGE_LIMIT) -> list[RichText]
def monospace(text: str) -> RichText                    # весь текст одним блоком pre
```

Разбор — `MarkdownIt("commonmark").enable(["table", "strikethrough"])`, обход токенов. Правила: заголовок → строка целиком `bold`; пункт списка → `• текст` или `N. текст`, вложенный — с отступом в два пробела; таблица → `pre` без языка, колонки выровнены пробелами по самой длинной ячейке; блок кода → `pre` с `language` из первой строки ограды; незакрытая ограда → `pre` до конца текста. `pack_messages` склеивает блоки через пустую строку, пока сообщение не превысит `limit`. Блок больше `limit`: `pre` режется по строкам, каждая часть — `pre` с тем же языком; обычный абзац режется по переводу строки, иначе по пробелу, разметка обрезается по границам частей.

- [ ] **Шаг 1. Тесты (падают).** Параметризованный `test_render_blocks`:

| id | вход | проверка |
|---|---|---|
| `bold_and_italic` | `**a** и *b*` | текст `a и b`, `bold` 0/1, `italic` 4/1 |
| `inline_code` | `` вызов `f()` `` | `code` offset 6, length 3 |
| `fenced_with_language` | ограда `python` с `x = 1` | один `pre`, `language == "python"`, текст `x = 1` |
| `unclosed_fence` | ограда без закрытия | один `pre`, текст кода целиком |
| `heading_becomes_bold` | `## Итог` | текст `Итог`, `bold` 0/4 |
| `bullet_list` | `- a\n- b` | текст `• a\n• b` |
| `ordered_list` | `1. a\n2. b` | текст `1. a\n2. b` |
| `link` | `[док](https://x.y)` | `text_link`, `url == "https://x.y"` |
| `table_is_monospace` | таблица 2×2 с ячейками разной длины | один `pre`, строки одинаковой длины |
| `emoji_shifts_offset_by_two` | `` 😀 `x` `` | `code` offset 3 |
| `cyrillic_offset` | `` да `x` `` | `code` offset 3 |

  Отдельные тесты: `test_pack_joins_small_blocks_into_one_message`; `test_pack_splits_at_block_boundary` (три блока по 2000 → два сообщения, ни один блок не разорван); `test_pack_splits_huge_code_block_keeping_language` (код 9000 символов, `python` → 3 сообщения, в каждом ровно один `pre` с `language == "python"`, склейка текстов даёт исходный код); `test_pack_never_exceeds_limit` (абзац 9000 символов без переводов строк → все части `utf16_len <= 4096`); `test_pack_clips_entity_across_split` (жирный абзац 5000 → в обеих частях `bold` покрывает всю часть).
- [ ] **Шаг 2. Реализовать `richtext.py`.**
- [ ] **Шаг 3. Тесты проходят.**

### Задача 3: скрипты `tg-bridge-hook` и `tg-send`, сервер сокета

**Файлы:** создать `bin/tg-bridge-hook`, `bin/tg-send` (права 755, шебанг `#!/usr/bin/python3 -I`), `src/tg_bridge/socket_server.py`, `tests/test_hook_scripts.py`, `tests/test_socket_server.py`

**Интерфейсы:**
- Потребляет: `parse_request`, `HookRequest`, `SendFileRequest` из задачи 1.
- Даёт:

```python
# socket_server.py
class SocketHandlers(Protocol):
    async def on_hook(self, request: HookRequest) -> None: ...
    async def on_send_file(self, request: SendFileRequest) -> str | None: ...   # None — успех, строка — текст ошибки
async def serve(*, path: Path, handlers: SocketHandlers) -> asyncio.Server     # права сокета 600
```

Протокол: клиент шлёт одну строку JSON и перевод строки. На `hook` сервер не отвечает. На `send_file` отвечает строкой `{"ok": true}` или `{"ok": false, "error": "..."}`. Предел строки — 16 МБ. Ошибка обработчика пишется в журнал и не роняет сервер.

`tg-bridge-hook`: читает JSON из stdin; молча выходит с 0, если нет `HERDR_PANE_ID`, если в событии есть `agent_id` или если у процесса-предка в `/proc/<pid>/cmdline` есть аргумент `--channels`; иначе шлёт `{"type": "hook", "pane_id": ..., "event": ...}` с таймаутом соединения и записи 0,5 с. Любая ошибка — выход 0 без вывода. Путь сокета: `TG_BRIDGE_SOCKET`, иначе `/run/user/<uid>/tg-bridge/bridge.sock`.

`tg-send <путь> [подпись]`: проверяет, что файл существует и не больше 50 МБ, шлёт `send_file` с абсолютным путём, ждёт ответ до 120 с. Успех — `Отправлено в Telegram`, код 0. Ошибки — код 1 и текст в stderr: `Мост Telegram не запущен`, `Команда работает только в панели Herdr`, `Файл не найден: <путь>`, `Файл больше 50 МБ`, либо текст из ответа моста.

- [ ] **Шаг 1. Тесты (падают).** Скрипты запускаются через `subprocess.run`, сокет — настоящий, в `tmp_path`.
  - `test_hook_delivers_event_with_pane_id` — сервер получил `pane_id == "w2:p7"` и исходное событие.
  - параметризованный `test_hook_stays_silent`: `id="outside_herdr"` (нет `HERDR_PANE_ID`), `id="subagent"` (`agent_id` в событии), `id="channels_ancestor"` (хук запущен как `sh -c '<hook>; :' sh --channels plugin:telegram`) — сервер ничего не получил, код 0, вывод пуст.
  - `test_hook_without_bridge_exits_zero_fast` — сокета нет, код 0, время меньше 1 с.
  - `test_hook_with_garbage_stdin_exits_zero`.
  - параметризованный `test_tg_send_errors`: `id="no_bridge"`, `id="outside_herdr"`, `id="missing_file"` — код 1 и нужный текст.
  - `test_tg_send_success_prints_confirmation`; `test_tg_send_shows_bridge_error` (сервер ответил `{"ok": false, "error": "сессия не зарегистрирована в мосте"}`).
  - `test_socket_server.py`: `test_dispatches_hook_and_send_file`; `test_bad_json_does_not_stop_server` (после мусора следующий запрос обработан); `test_socket_mode_is_600`.
- [ ] **Шаг 2. Реализовать скрипты и `socket_server.py`.**
- [ ] **Шаг 3. Тесты проходят.**

### Задача 4: `HerdrClient`

**Файлы:** создать `src/tg_bridge/ports.py`, `src/tg_bridge/herdr.py`, `tests/test_herdr.py`; дополнить `tests/conftest.py` фикстурой `fake_herdr`

**Интерфейсы (даёт дальше):**

```python
# ports.py
class AgentInfo(BaseModel):
    pane_id: str; status: Literal["idle", "working", "blocked", "done", "unknown"]
    cwd: Path; title: str; workspace_id: str
class PromptOutcome(StrEnum): ACCEPTED = "accepted"; BLOCKED = "blocked"; MISSING = "missing"
class Terminal(Protocol):
    async def list_agents(self) -> list[AgentInfo]: ...
    async def prompt(self, *, pane_id: str, text: str) -> PromptOutcome: ...
    async def send_keys(self, *, pane_id: str, keys: list[str]) -> bool: ...     # False — панели нет
    async def send_text(self, *, pane_id: str, text: str) -> bool: ...
    async def read_screen(self, *, pane_id: str, lines: int = 40) -> str | None: ...   # None — панели нет
    async def open_tab(self, *, cwd: Path, label: str, workspace_id: str | None) -> str: ...   # pane_id
    async def start_claude(self, *, pane_id: str, continue_session: bool) -> bool: ...
# herdr.py
class HerdrError(RuntimeError): ...
class HerdrClient:   # реализует Terminal
    def __init__(self, *, executable: str = "herdr", launch_args: list[str] | None = None) -> None
```

Команды CLI (проверены на Herdr 0.9.5): `agent list`; `agent prompt <pane> <text>` — `agent_blocked` → `BLOCKED`, `agent_not_found` → `MISSING`; `agent send-keys <pane> <keys...>`; `pane send-text <pane> <text>`; `agent read <pane> --source visible --lines N`, при `agent_not_found` повторить через `pane read`; `tab create --cwd <dir> --label <name> --no-focus [--workspace <id>]` → `result.root_pane.pane_id`; `agent start <label> --kind claude --pane <id> --timeout 60000 -- <launch_args...> [--continue]` (без `launch_args` и без `--continue` — без хвоста `--`) → `True` при `agent_started`, иначе `False`. В `AgentInfo` берутся только записи с `agent == "claude"`; `title` — `terminal_title_stripped`. Остальные коды ошибок и не-JSON в выводе → `HerdrError`.

- [ ] **Шаг 1. Тесты (падают).** `fake_herdr` кладёт в `tmp_path` исполняемый файл `herdr`, который дописывает свои аргументы в файл (по одному через NUL, как заглушки в `tests/mac/conftest.py`) и печатает ответ из файла-сценария.
  - `test_list_agents_parses_claude_agents` — ответ с двумя агентами `claude` и одним `codex` → два `AgentInfo` с нужными полями.
  - параметризованный `test_prompt_outcome`: `id="accepted"`, `id="blocked"` (`agent_blocked`), `id="missing"` (`agent_not_found`).
  - `test_prompt_passes_multiline_text_as_one_argument`.
  - параметризованный `test_dash_prefixed_text_is_passed_as_is` (`id="prompt"`, `id="send_text"`): текст `-x` — последний аргумент, аргумента `--` нет.
  - `test_open_tab_returns_pane_id_and_never_focuses` — в аргументах есть `--no-focus`.
  - параметризованный `test_start_claude_arguments`: `id="continue"` (хвост `-- --continue`), `id="fresh"` (нет `--continue` и нет `--`), `id="launch_args_then_continue"` (хвост `-- --model opus --effort high --continue`).
  - `test_read_screen_falls_back_to_pane_read`; `test_unknown_error_raises_herdr_error`.
- [ ] **Шаг 2. Реализовать `ports.py` (в этой задаче — только `AgentInfo`, `PromptOutcome`, `Terminal`) и `herdr.py`.**
- [ ] **Шаг 3. Тесты проходят.**
- [ ] **Шаг 4. Живая проверка только на чтение:** `uv run --project telegram/bridge python -c "import asyncio; from tg_bridge.herdr import HerdrClient; print(asyncio.run(HerdrClient().list_agents()))"` — печатает живые сессии с их `cwd`.

### Задача 5: `TelegramClient`

**Файлы:** создать `src/tg_bridge/telegram_api.py`, `tests/test_telegram_api.py`; дополнить `ports.py`

**Интерфейсы (даёт дальше):**

```python
# ports.py
class Button(BaseModel): text: str; data: str
type Keyboard = list[list[Button]]
class TopicMissing(Exception): ...
class Messenger(Protocol):
    async def send_text(self, *, thread_id: int | None, rich: RichText, silent: bool = False,
                        keyboard: Keyboard | None = None, reply_to: int | None = None) -> int: ...   # message_id
    async def send_document(self, *, thread_id: int | None, filename: str, content: bytes,
                            caption: str | None = None, silent: bool = False) -> int: ...
    async def create_topic(self, *, name: str) -> int: ...          # message_thread_id
    async def set_reaction(self, *, message_id: int, emoji: str) -> None: ...
    async def clear_keyboard(self, *, message_id: int) -> None: ...
    async def answer_callback(self, *, callback_id: str, text: str | None = None) -> None: ...
    async def download_file(self, *, file_id: str, dest: Path) -> Path: ...
class IncomingMessage(BaseModel):
    message_id: int; chat_id: int; user_id: int
    thread_id: int | None              # message_thread_id, только если is_topic_message; иначе None (главная тема)
    text: str | None = None            # text или caption
    voice_file_id: str | None = None
    photo_file_id: str | None = None   # самый большой размер
    document_file_id: str | None = None; document_name: str | None = None
class IncomingCallback(BaseModel):
    callback_id: str; chat_id: int; user_id: int; message_id: int; thread_id: int | None; data: str
# telegram_api.py
def parse_update(raw: dict[str, Any]) -> IncomingMessage | IncomingCallback | None
class TelegramClient:   # реализует Messenger
    def __init__(self, *, token: str, chat_id: int, http: httpx.AsyncClient,
                 now: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None
    async def get_updates(self, *, offset: int | None, timeout: int = 50) -> list[dict[str, Any]]
```

Поведение отправки (`send_text`, `send_document`):
- разметка уходит полем `entities`, без `parse_mode`;
- скользящее окно: не больше 20 отправок за 60 с, лишние ждут;
- ответ 429 → ждать `parameters.retry_after` секунд и повторить;
- ответ 400 с `can't parse entities` → повторить тот же текст без `entities`;
- ответ 400 с `message thread not found` или `TOPIC_DELETED` → `TopicMissing`;
- сетевая ошибка → до 5 попыток с паузами 1, 2, 4, 8 с, затем исключение;
- `get_updates` запрашивает `allowed_updates=["message", "callback_query"]`.

- [ ] **Шаг 1. Тесты (падают).** HTTP — `httpx.MockTransport`, время — поддельные `now` и `sleep`.
  - `test_send_text_passes_entities_and_thread` — в запросе `message_thread_id`, `entities`, нет `parse_mode`.
  - `test_silent_sets_disable_notification`.
  - `test_rate_limit_delays_21st_message` — 21 отправка подряд: первые 20 без ожидания, перед 21-й суммарное ожидание не меньше 60 с.
  - `test_429_waits_retry_after_and_resends` — `retry_after=7` → `sleep(7)`, сообщение доставлено.
  - `test_entity_parse_error_falls_back_to_plain` — второй запрос без `entities`, текст тот же.
  - параметризованный `test_missing_topic_raises`: `id="thread_not_found"`, `id="topic_deleted"`.
  - `test_network_error_retries_then_raises` — 5 попыток.
  - `test_send_document_uploads_bytes_with_filename`.
  - параметризованный `test_parse_update`: `id="text_in_topic"`, `id="text_in_general"` (`thread_id is None`), `id="reply_in_general"` (есть `message_thread_id`, нет `is_topic_message` → `thread_id is None`), `id="voice"`, `id="photo_takes_largest"`, `id="document_with_caption"`, `id="callback"`, `id="edited_message_ignored"` (→ `None`), `id="service_message_ignored"` (`forum_topic_created` → `None`).
- [ ] **Шаг 2. Реализовать.**
- [ ] **Шаг 3. Тесты проходят.**

### Задача 6: проекты, сессии и ответы в Telegram

**Файлы:** создать `src/tg_bridge/routing.py`, `context.py`, `outbound.py`, `tests/test_routing.py`, `tests/test_outbound.py`; дополнить `tests/conftest.py` двойниками `FakeMessenger`, `FakeTerminal` и фикстурой `ctx`

**Интерфейсы:**
- Потребляет: `HookEvent`, `BridgeState`, `StateStore`, `render_blocks`, `pack_messages`, `Messenger`, `Terminal`.
- Даёт:

```python
# routing.py
NOTE = "[Пишу из Telegram: читаю с телефона. Отвечай компактно и без таблиц. Чтобы прислать файл, выполни: tg-send <путь>]"
def topic_name(*, cwd: Path, workspace_root: Path) -> str      # путь относительно workspace_root, иначе имя папки
def with_note(text: str) -> str                                # text + "\n\n" + NOTE
def should_forward(*, away: bool, led_by_telegram: bool) -> bool
def classify_prompt(*, prompt: str, pending: list[str]) -> Literal["telegram", "terminal", "system"]
def newest_session(sessions: Iterable[Session], *, cwd: Path) -> Session | None   # по started_at
# context.py
class BridgeContext:      # обычный класс: держит изменяемое состояние
    settings: Settings; state: BridgeState; store: StateStore
    messenger: Messenger; terminal: Terminal; now: Callable[[], datetime]
    dispatcher: Dispatcher
    def save(self) -> None
    async def send_to_project(self, *, cwd: Path, rich: RichText, silent: bool = False,
                              keyboard: Keyboard | None = None) -> int
    async def ensure_topic(self, *, cwd: Path) -> Project
# outbound.py
async def handle_hook_event(ctx: BridgeContext, event: HookEvent) -> None
async def send_answer(ctx: BridgeContext, session: Session, *, silent: bool = False) -> None
```

Правила:
- `classify_prompt`: текст начинается с `<task-notification>` → `system`; текст после `strip()` равен одному из `pending` → `telegram`; иначе `terminal`.
- `send_to_project` при `TopicMissing` создаёт тему заново, сохраняет новый `thread_id` и повторяет отправку один раз.
- Любое событие хука регистрирует сессию, если панели ещё нет в состоянии: мост мог не работать в момент `SessionStart`. Новая сессия создаётся с `cwd` из события и вызывает `ensure_topic`.
- `cwd` сессии меняет только `SessionStart`. В остальных событиях `cwd` может отличаться (Claude перешёл в подпапку) — тема от этого не меняется.
- `SessionStart`: обновить `session_id` и `cwd`, остальное сохранить. Если для `cwd` есть `pending_launch`, отправить эти тексты в панель (задача 7 даёт `deliver_text`; в этой задаче — только хранение).
- `SessionEnd`: `reason == "clear"` → сессию оставить; иначе удалить.
- `UserPromptSubmit`: `open_turns += 1`; `telegram` → `led_by_telegram = True` и убрать текст из `pending_prompts`; `terminal` → `led_by_telegram = False`; `system` → признак не менять.
- `Stop`: `open_turns = max(0, open_turns - 1)`; непустой `last_assistant_message` сохранить в `last_answer`, а `running_background_tasks` — в `last_answer_tasks`; если `should_forward` — `send_answer`.
- `send_answer`: текст — `last_answer`. Если у проекта есть более новая живая сессия, первой строкой `Сессия <pane_id>:`. Если `last_answer_tasks > 0`, последней строкой `⏳ фоновых задач: N`. Длина по UTF-16 больше `FILE_THRESHOLD` → первое сообщение из `pack_messages` и документ `<имя темы>.md` с полным текстом; иначе все сообщения из `pack_messages`.
- После каждого события — `ctx.save()`.

- [ ] **Шаг 1. Тесты (падают).**
  - `test_routing.py`: параметризованный `test_topic_name` (`id="in_workspace"` → `acme`; `id="nested"` → `a/b`; `id="outside_workspace"` → имя папки); параметризованный `test_should_forward` (четыре сочетания); параметризованный `test_classify_prompt` (`id="task_notification"`, `id="sent_by_bridge"`, `id="typed_at_terminal"`, `id="bridge_text_with_trailing_newline"`); `test_newest_session_picks_latest_start`.
  - `test_outbound.py`:
    - `test_session_start_creates_topic_once` — два `SessionStart` в одном проекте из разных панелей → один `create_topic`.
    - `test_stop_is_silent_when_user_at_mac` — `away=False`, ход с клавиатуры → сообщений нет, `last_answer` сохранён.
    - `test_stop_forwards_when_away`.
    - `test_stop_forwards_turn_started_from_telegram` — `away=False`, текст в `pending_prompts`.
    - `test_terminal_prompt_stops_telegram_lead`.
    - `test_task_notification_keeps_telegram_lead` — после `<task-notification>` второй `Stop` тоже уходит в Telegram.
    - `test_clear_keeps_topic_lead_and_last_answer` — `SessionEnd(reason="clear")`, затем `SessionStart(source="clear")` с новым `session_id` в той же панели.
    - `test_session_end_removes_session`.
    - `test_stop_from_unknown_pane_registers_session_and_topic` — `Stop` без предшествующего `SessionStart`: сессия и тема созданы, при `away=True` ответ доставлен.
    - `test_event_from_subfolder_keeps_topic` — `Stop` с `cwd` подпапки не создаёт вторую тему.
    - `test_long_answer_goes_as_first_message_plus_md_file` — 12 000 символов → одно сообщение и документ `acme.md` с полным текстом.
    - `test_medium_answer_is_split_into_messages` — 9000 символов → документов нет, сообщений больше одного.
    - `test_background_tasks_line_is_appended`.
    - `test_older_session_answer_is_labelled`.
    - `test_deleted_topic_is_recreated_and_answer_delivered` — `FakeMessenger` один раз бросает `TopicMissing`.
    - `test_empty_last_message_sends_nothing`.
- [ ] **Шаг 2. Реализовать.**
- [ ] **Шаг 3. Тесты проходят.**

### Задача 7: сообщения из Telegram, команды, запуск сессии

**Файлы:** создать `src/tg_bridge/inbound.py`, `tests/test_inbound.py`

**Интерфейсы:**
- Потребляет: всё из задач 4–6.
- Даёт:

```python
async def handle_update(ctx: BridgeContext, update: IncomingMessage | IncomingCallback) -> None
async def deliver_text(ctx: BridgeContext, *, cwd: Path, text: str, message_id: int | None) -> None
async def status_summary(ctx: BridgeContext) -> RichText
def is_allowed(update: IncomingMessage | IncomingCallback, *, settings: Settings) -> bool
def normalize_command(text: str) -> str      # "/away@my_bot arg" → "/away arg"
```

Правила:
- Не `is_allowed` → ничего не делать.
- Главная тема (`thread_id is None`): `/away` — `away = True`, сводка `status_summary`, затем для каждой сессии без звука: состояние `idle`/`done` и есть `last_answer` → `send_answer(silent=True)`; `/back` — `away = False`, ответ `Режим «за Mac»: темы молчат`; `/status` — сводка; остальное — `Команды: /away, /back, /status`.
- `status_summary`: по строке на агента из `list_agents`: `<имя темы> — <состояние> — <заголовок>`. Состояния: `working` → `работает`, `idle` и `done` → `закончил`, `blocked` → `ждёт ответа`, `unknown` → `неизвестно`. Агент, панели которого нет в состоянии моста, получает пометку `(без моста)`. Последняя строка — `Режим: ушёл` или `Режим: за Mac`.
- Тема проекта ищется по `thread_id`. Не найдена — ответ `Тема не привязана к проекту`.
- `deliver_text`: сессия — `newest_session`. Если сессии нет, мост сначала ищет в `list_agents` живого агента с тем же `cwd`. Нашёл — регистрирует его панель как сессию, отправляет текст и добавляет в тему строку `Сессия найдена в Herdr, но мосту о себе не сообщала. Если ответа не будет — перезапусти её`. Так мост не откроет вторую сессию рядом с живой.
- Живого агента нет или `prompt` вернул `MISSING` → сессию убрать, текст добавить в `pending_launch`, ответить `Сессии нет` с кнопкой `Запустить` (данные `l|<thread_id>`). `BLOCKED` → ответ `Панель ждёт ответа` и снимок экрана (в задаче 8 — с клавиатурой). `ACCEPTED` → текст в `pending_prompts`, реакция: `✍`, если состояние панели перед отправкой было `working`, иначе `👀`. `HerdrError` → ответ в тему `Не удалось передать сообщение: <текст ошибки>`, в `pending_prompts` ничего не попадает.
- Текст в теме: `/screen` → `monospace` из `read_screen`; `/esc` → клавиша `escape`; `/keys a b` → клавиши `a`, `b`; другая строка с `/` в начале → `prompt` без приписки и без записи в `pending_prompts`; обычный текст → `deliver_text` с `with_note`.
- Кнопка `l|<thread_id>`: `open_tab(cwd, label=имя темы, workspace_id=project.workspace_id)`, затем `start_claude(continue_session=True)`, при `False` — `start_claude(continue_session=False)`. Отложенные тексты уйдут по `SessionStart` (доделать в `outbound.py`: по `SessionStart` вызвать `deliver_text` для каждого текста из `pending_launch` и очистить список). Неудача обоих запусков → ответ `Не удалось запустить Claude` и снимок экрана.
- `workspace_id` проекта обновляется по `list_agents` при каждом `SessionStart`.

- [ ] **Шаг 1. Тесты (падают).**
  - параметризованный `test_foreign_update_is_ignored`: `id="other_user"`, `id="other_chat"`, `id="callback_from_other_user"` — двойники не получили ни одного вызова.
  - параметризованный `test_normalize_command`.
  - `test_text_goes_to_newest_session_with_note`; `test_reaction_eyes_when_idle`; `test_reaction_writing_when_working`.
  - `test_slash_command_is_passed_without_note`.
  - параметризованный `test_topic_commands`: `id="screen"`, `id="esc"`, `id="keys"`.
  - `test_no_session_offers_launch_and_keeps_text`.
  - `test_unregistered_live_agent_is_adopted_instead_of_launch` — в состоянии сессии нет, `list_agents` отдаёт агента с тем же `cwd`: текст ушёл в его панель, кнопки `Запустить` нет, предупреждение есть.
  - `test_vanished_pane_offers_launch` — `prompt` → `MISSING`: сессия убрана из состояния, пришла кнопка `Запустить`.
  - `test_launch_continues_then_delivers_pending_text` — кнопка, затем `SessionStart` от новой панели → отложенный текст ушёл в неё с припиской.
  - `test_launch_falls_back_to_fresh_session`.
  - `test_blocked_pane_reports_and_shows_screen`.
  - `test_herdr_failure_is_reported_in_topic`.
  - `test_away_sends_summary_and_silent_last_answers`; `test_back_silences_topics`; `test_status_marks_unregistered_agents`.
  - `test_unknown_topic_is_reported`.
- [ ] **Шаг 2. Реализовать.**
- [ ] **Шаг 3. Тесты проходят.**

### Задача 8: вопросы, планы и разрешения

**Файлы:** создать `src/tg_bridge/prompts.py`, `tests/test_prompts.py`; изменить `outbound.py`, `inbound.py`; дополнить `tests/test_outbound.py`, `tests/test_inbound.py`

**Интерфейсы (даёт дальше):**

```python
class PromptMessage(BaseModel):
    rich: RichText; keyboard: Keyboard
    kind: Literal["question", "multi", "plan", "permission", "screen"]; option_count: int = 0
class CallbackAction(BaseModel):
    kind: Literal["keys", "screen", "launch"]; pane_id: str | None = None
    keys: list[str] = []; thread_id: int | None = None
def encode_keys(*, pane_id: str, keys: list[str]) -> str     # "k|w2:p7|down,enter"
def encode_screen(*, pane_id: str) -> str                    # "s|w2:p7"
def encode_launch(*, thread_id: int) -> str                  # "l|123"
def decode_callback(data: str) -> CallbackAction | None
def keypad(*, pane_id: str) -> Keyboard
def build_question(*, pane_id: str, tool_input: dict[str, Any]) -> PromptMessage
def build_plan(*, pane_id: str, tool_input: dict[str, Any]) -> PromptMessage
def build_permission(*, pane_id: str, tool_name: str, tool_input: dict[str, Any]) -> PromptMessage
def build_screen(*, pane_id: str, screen: str) -> PromptMessage
def build_stored(*, pane_id: str, question: StoredQuestion) -> PromptMessage   # выбирает build_question, build_plan или build_permission по tool_name
async def post_prompt(ctx: BridgeContext, session: Session, message: PromptMessage, *, silent: bool = False) -> None
async def close_prompts(ctx: BridgeContext, *, pane_id: str) -> None    # убрать кнопки и записи OpenPrompt
```

Правила:
- `keypad`: ряды `1 2 3 4`, `↑ ↓ Tab`, `Enter Esc Экран`. Клавиши Herdr: `up`, `down`, `tab`, `enter`, `escape`.
- `build_question`: один вопрос без `multiSelect` → `kind="question"`, текст вопроса и нумерованные варианты с описаниями, по кнопке на вариант (подпись — `label`, не длиннее 40 символов; данные — цифра варианта), строка `Или ответь текстом`, `option_count` — число вариантов. Иначе → `kind="multi"`: все вопросы с нумерованными вариантами и `keypad`.
- `build_plan`: текст из `tool_input["plan"]` через `render_blocks`, `keypad`.
- `build_permission`: заголовок `Разрешить <tool_name>?`; для `Bash` — команда блоком `pre`, для инструментов с `file_path` — путь, иначе JSON аргументов не длиннее 1000 символов; кнопки `Да` (`1`) и `Нет` (`escape`), ниже `keypad`.
- `outbound.py`: `PreToolUse` для `AskUserQuestion` и `ExitPlanMode`, `PermissionRequest` для остальных инструментов → записать `session.open_question`; при `should_forward` — `post_prompt`. `PermissionRequest` для `AskUserQuestion` и `ExitPlanMode` пропустить: их уже принёс `PreToolUse`. `PostToolUse` и `Stop` → `close_prompts`, `open_question = None`.
- `inbound.py`: кнопка `k|…` → `send_keys` в указанную панель и `answer_callback`; `s|…` → `build_screen` в тему. Обычный текст в теме, когда у последней сессии открыт вопрос вида `question` → свой вариант: клавиша с цифрой `option_count + 1`, затем `send_text`, затем `enter` (проверено на Claude Code 2.1.332). `/away` для сессии с `open_question` присылает вопрос без звука вместо последнего ответа. Ответ `Панель ждёт ответа` из задачи 7 теперь идёт с `build_screen`.

- [ ] **Шаг 1. Тесты (падают).**
  - `test_prompts.py`: параметризованный `test_build_stored_dispatches_by_tool_name` (`id="question"`, `id="plan"`, `id="permission"`); параметризованный `test_callback_roundtrip` (`id="single_key"`, `id="key_sequence"`, `id="screen"`, `id="launch"`); `test_callback_data_fits_64_bytes` для панели `w12:p34` и последовательности из четырёх клавиш; `test_decode_garbage_returns_none`; `test_single_question_has_button_per_option` (на образце `Which color?` из дизайна: кнопки `Red`, `Green`, `Blue` с данными `1`, `2`, `3`); `test_multi_question_uses_keypad`; `test_multiselect_uses_keypad`; `test_long_option_label_is_truncated`; параметризованный `test_permission_shows_essentials` (`id="bash_command"`, `id="write_path"`, `id="other_tool_json"`).
  - `test_outbound.py`: `test_question_posted_when_away`; `test_question_stored_but_not_posted_at_mac`; `test_permission_request_for_ask_user_question_is_not_duplicated`; `test_answer_at_terminal_removes_buttons` (`PostToolUse` → `clear_keyboard` для сообщения вопроса).
  - `test_inbound.py`: `test_option_button_presses_digit_in_asking_pane` (вопрос задала не самая новая сессия — клавиша ушла в её панель); `test_text_reply_becomes_custom_option` (последовательность вызовов: `send_keys(["4"])`, `send_text("фиолетовый")`, `send_keys(["enter"])` при трёх вариантах); `test_screen_button_sends_screen`; `test_away_posts_pending_question_silently`.
- [ ] **Шаг 2. Реализовать.**
- [ ] **Шаг 3. Тесты проходят.**

### Задача 9: вложения и `tg-send`

**Файлы:** создать `src/tg_bridge/attachments.py`, `tests/test_attachments.py`; изменить `inbound.py`, `outbound.py`; дополнить `tests/test_inbound.py`, `tests/test_outbound.py`

**Интерфейсы (даёт дальше):**

```python
INBOX_MAX_AGE = timedelta(days=7)
def attachment_path(*, inbox: Path, message_id: int, suffix: str, now: datetime) -> Path   # <YYYYmmdd-HHMMSS>-<message_id><suffix>
async def transcribe(*, audio: Path, script: Path) -> str          # ошибка скрипта → RuntimeError с его stderr
def shrink_image(*, src: Path, max_side: int = 1024) -> Path       # пишет <src>.jpg рядом
def remove_old_files(*, folder: Path, max_age: timedelta, now: datetime) -> list[Path]
# outbound.py
async def handle_send_file(ctx: BridgeContext, request: SendFileRequest) -> str | None
```

Правила:
- `shrink_image` повторяет `telegram/resize_image.sh`: `ImageOps.exif_transpose`, `thumbnail`, `convert("RGB")`, JPEG, качество 85; маленькое фото не увеличивается.
- `transcribe` вызывает `transcribe.sh <файл>` под общим `asyncio.Lock`: скрипт пишет в один временный файл и параллельный запуск не выдержит.
- `remove_old_files` удаляет только обычные файлы прямо в `folder` с временем изменения старше `max_age`. Подпапки и ссылки не трогает.
- `inbound.py`: голосовое → скачать, расшифровать, показать расшифровку ответом на голосовое без звука (`🎤 <текст>`), дальше как обычный текст. Фото → скачать, `shrink_image`, текст `<подпись>\n[фото: <путь>]`. Файл → скачать под исходным расширением, текст `<подпись>\n[файл: <путь>]`. Ошибка скачивания или расшифровки → ответ с текстом ошибки, в панель ничего не уходит.
- `handle_send_file`: панель не зарегистрирована → `сессия не зарегистрирована в мосте`; файла нет → `файл не найден`; больше 50 МБ → `файл больше 50 МБ`; иначе `send_document` в тему проекта и `None`. От режима «ушёл» не зависит.

- [ ] **Шаг 1. Тесты (падают).**
  - `test_attachments.py`: `test_shrink_large_image_to_1024` (картинка 3000×2000 → 1024×683, JPEG); `test_shrink_keeps_small_image_size`; `test_shrink_applies_exif_rotation`; `test_attachment_paths_are_unique_per_message`; `test_remove_old_files_removes_only_old_regular_files` (старый файл удалён; свежий файл, старая подпапка с файлом и старая символическая ссылка на месте); `test_transcribe_returns_script_output` и `test_transcribe_failure_carries_stderr` (скрипт-заглушка в `tmp_path`); `test_transcriptions_do_not_overlap` (две одновременные расшифровки, заглушка пишет отметки начала и конца в файл — интервалы не пересекаются).
  - `test_inbound.py`: `test_voice_is_transcribed_echoed_and_delivered`; `test_photo_path_and_caption_are_delivered`; `test_document_keeps_extension`; `test_failed_transcription_reports_error_and_sends_nothing`.
  - `test_outbound.py`: `test_send_file_goes_to_project_topic_even_at_mac`; параметризованный `test_send_file_errors` (`id="unknown_pane"`, `id="missing_file"`, `id="too_big"`).
- [ ] **Шаг 2. Реализовать.**
- [ ] **Шаг 3. Тесты проходят.**

### Задача 10: наблюдатель за панелями

**Файлы:** создать `src/tg_bridge/watcher.py`, `tests/test_watcher.py`

**Интерфейсы (даёт дальше):**

```python
FAST_INTERVAL = 3.0      # секунды: режим «ушёл», есть панели под Telegram, открытые вопросы или ожидание запуска
SLOW_INTERVAL = 15.0
QUIET_TICKS = 2
async def handle_session_tick(ctx: BridgeContext, *, pane_id: str, agent: AgentInfo | None) -> None   # agent is None — панели нет
def tick_interval(state: BridgeState) -> float
```

Цикл наблюдателя (задача 11) на каждом тике ставит `handle_session_tick` в очередь проекта для каждой сессии из состояния. Правила для одной сессии:
- `agent is None` → `close_prompts`, сессию убрать.
- Состояние не `blocked`, а у панели есть открытые вопросы → `close_prompts`, `open_question = None`.
- `open_turns > 0` и состояние `idle` или `done` → `quiet_ticks += 1`; при `QUIET_TICKS` — `open_turns = 0`, и при `should_forward` в тему уходит `Ход завершён без ответа`. В другом состоянии `quiet_ticks = 0`.
- Состояние `blocked`, `open_question is None`, открытых вопросов у панели нет → `quiet_ticks += 1`; при `QUIET_TICKS` и `should_forward` — `post_prompt(build_screen(...))`.
- Состояние изменено → `ctx.save()`.

- [ ] **Шаг 1. Тесты (падают).**
  - `test_vanished_pane_is_forgotten_and_buttons_removed`.
  - `test_turn_without_stop_is_reported_after_two_quiet_ticks` — один тик: сообщений нет; второй: `Ход завершён без ответа`.
  - `test_working_pane_resets_quiet_counter`.
  - `test_turn_without_stop_is_silent_at_mac`.
  - `test_blocked_without_hook_gets_screen_keypad`.
  - `test_blocked_with_known_question_is_not_duplicated`.
  - `test_unblocked_pane_loses_buttons`.
  - параметризованный `test_tick_interval`: `id="away"`, `id="telegram_led_pane"`, `id="open_prompt"`, `id="pending_launch"` → 3.0; `id="idle_at_mac"` → 15.0.
- [ ] **Шаг 2. Реализовать.**
- [ ] **Шаг 3. Тесты проходят.**

### Задача 11: сборка, служба, установка хуков, документация

**Файлы:**
- Создать: `src/tg_bridge/dispatcher.py`, `tests/test_dispatcher.py`, `src/tg_bridge/__main__.py`, `telegram/bridge/tg-bridge.service`, `bin/install-hooks` (права 755, `#!/usr/bin/python3 -I`), `tests/test_install_hooks.py`, `tests/test_main.py`, `telegram/bridge.md`
- Изменить: `CLAUDE.md` проекта (строка в таблице «Что где лежит», абзац в разделе про Telegram), `telegram/relay.md` (одна строка: сессии в Herdr ведёт мост, см. `bridge.md`)

**Интерфейсы:**

```python
# dispatcher.py
class Dispatcher(Protocol):
    async def submit(self, *, key: str, job: Callable[[], Awaitable[None]]) -> None: ...
class InlineDispatcher:      # для тестов обработчиков: выполняет задание сразу
class QueueDispatcher:       # задания с одним ключом идут по очереди, с разными — параллельно; submit не ждёт выполнения
    async def drain(self) -> None   # дождаться пустых очередей (для тестов и остановки)
def project_key(state: BridgeState, *, pane_id: str | None = None, thread_id: int | None = None, cwd: Path | None = None) -> str   # str(cwd проекта) или "general"

# __main__.py
async def poll_updates(ctx: BridgeContext, client: TelegramClient) -> None   # цикл get_updates → parse_update → handle_update
async def watch_panes(ctx: BridgeContext) -> None                            # цикл list_agents → handle_session_tick через dispatcher, пауза tick_interval
async def clean_inbox(ctx: BridgeContext) -> None                            # remove_old_files при старте и раз в сутки
async def run(settings: Settings) -> None                                    # собирает контекст, сокет и три цикла
```

Правила:
- `poll_updates`, сервер сокета и `watch_panes` только кладут задания в `QueueDispatcher` с ключом `project_key`; сами обработчики не ждут. `/away` ставит отправку последних ответов в очереди проектов.
- Исключение в обработчике одного обновления, события или тика пишется в журнал с трассировкой; цикл продолжается. Токен в журнал не попадает.
- `tg-bridge.service`: `ExecStart=<репозиторий>/telegram/bridge/.venv/bin/python -m tg_bridge`, `Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin` (в окружении служб пользователя нет `~/.local/bin`, где лежит `herdr`), `RuntimeDirectory=tg-bridge`, `Restart=on-failure`, `RestartSec=5`, `WantedBy=default.target`.
- `bin/install-hooks [--settings <файл>]`: дописывает запись с командой `<абсолютный путь>/bin/tg-bridge-hook` и `timeout: 5` в события `SessionStart`, `SessionEnd`, `UserPromptSubmit`, `Stop`, `PermissionRequest` (без `matcher`) и в `PreToolUse`, `PostToolUse` (с `matcher: "AskUserQuestion|ExitPlanMode"`). Остальное содержимое не меняет. Повторный запуск ничего не меняет. Печатает, что добавлено.
- `telegram/bridge.md`: что это и зачем; схема; что делает пользователь при установке; команды в главной теме и в теме проекта; режим «ушёл»; где секреты, состояние, журнал, вложения и что из них мост удаляет; как проверить и остановить службу; известные ограничения из раздела «Не цели» дизайна. Писать по правилам простого языка из `~/.claude/CLAUDE.md`.

- [ ] **Шаг 1. Тесты (падают).**
  - `test_install_hooks.py`: `test_adds_all_seven_events` (на копии настроек с чужими хуками `SessionStart`: прежние записи на месте, добавлено семь); `test_second_run_changes_nothing` (файл побайтно тот же); `test_matchers_only_on_tool_events`; `test_keeps_unrelated_settings_keys`.
  - `test_dispatcher.py`: `test_same_key_jobs_run_in_submit_order`; `test_slow_job_does_not_block_other_key` (задание ключа A ждёт события, задание ключа B завершилось раньше); `test_failed_job_does_not_stop_queue`.
  - `test_main.py`: `test_slow_topic_does_not_delay_another_project` (отправка в тему A висит на `FakeMessenger`, сообщение в тему B доставлено в панель); `test_poll_loop_survives_handler_error` (первое обновление роняет обработчик, второе обработано); `test_poll_loop_advances_offset`; `test_foreign_chat_update_never_reaches_terminal`.
- [ ] **Шаг 2. Реализовать `__main__.py`, службу, `install-hooks`.**
- [ ] **Шаг 3. Все тесты проходят:** `uv run --project telegram/bridge pytest telegram/bridge/tests -q`.
- [ ] **Шаг 4. Установка вместе с пользователем.** Каждое действие — после его «да»:
  1. Пользователь создаёт бота и группу с темами, делает бота администратором, пишет токен, ID группы и свой ID в `~/.config/tg-bridge/env` (`chmod 600`). Туда же — `TG_BRIDGE_LAUNCH_ARGS` с флагами запуска, которые назвал пользователь.
  2. Пользователь выполняет `sudo loginctl enable-linger $USER`.
  3. `bin/install-hooks`; ссылка `~/.local/bin/tg-send` → `telegram/bridge/bin/tg-send`; копия `tg-bridge.service` в `~/.config/systemd/user/`; `systemctl --user daemon-reload && systemctl --user enable --now tg-bridge`.
  4. Пользователь перезапускает открытые сессии (`/exit`, `claude --continue`).
- [ ] **Шаг 5. Живая проверка по сценарию дизайна.** Отметить каждый пункт:
  - сообщение и ответ-цитата в главной теме приходят без `is_topic_message`, команды `/away`, `/status` распознаются;
  - новая сессия в проекте → тема появилась;
  - за Mac Telegram молчит;
  - `/away` → сводка и последние ответы без звука;
  - текст в тему → ответ с подсветкой кода; сообщение посреди хода получает `✍` и ответ после первого;
  - голосовое, фото, файл доходят; `tg-send` из сессии присылает файл;
  - `AskUserQuestion`: кнопка, свой вариант текстом; запрос разрешения в сессии без `bypassPermissions`;
  - ответ длиннее 4096 и длиннее 10 000 символов;
  - `/clear` из темы; `/screen`, `/esc`;
  - закрытая сессия → `Запустить` → отложенное сообщение доставлено;
  - `/back` → тишина; ход, начатый из темы при `/back`, всё равно отвечает в тему;
  - остановка службы: сессии работают как обычно, хук не задерживает ходы.
- [ ] **Шаг 6. Документация.** Написать `telegram/bridge.md`, обновить `CLAUDE.md` и `telegram/relay.md`.
