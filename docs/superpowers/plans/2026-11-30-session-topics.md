# Отдельная тема для каждой сессии проекта — план работ

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Цель:** вторая и следующие живые сессии одного проекта получают свои темы «<проект> #2», «<проект> #3». Свободные темы достаются новым сессиям, поэтому темы не копятся.

**Архитектура:** тема по-прежнему принадлежит проекту, но у проекта их несколько. Номер 1 — основная тема, как сейчас. У сессии появляется номер её темы. Входящее сообщение идёт в сессию своей темы, исходящее — в тему своей сессии. Перезапуск и кнопка «Запустить» продолжают беседу через `claude --resume <session_id>`.

**Стек:** Python 3, Pydantic v2, pytest (`asyncio_mode = "auto"`), Rex CLI, Telegram Bot API.

**Спецификация:** решения из обсуждения с пользователем 2026-11-30, они собраны в разделе «Решения» ниже.

## Решения

Пользователь подтвердил:

- Тема сессии — по панели Rex (`pane_id`). `/clear` и `/restart` тему не меняют.
- Вторая живая сессия проекта сразу при старте получает тему. Команд не нужно.
- Имя новой темы — `<имя основной темы> #N`, N от 2. Мост тему не переименовывает.
- Темы не копятся. Когда сессия закрылась, её тема свободна. Новая сессия берёт тему с наименьшим свободным номером.
- `/restart` и кнопка «Запустить» запускают `claude --resume <session_id>`. Если `session_id` неизвестен, мост запускает `claude --continue`, как раньше.

Решено в плане, пользователь эти пункты отдельно не подтверждал. Покажите их при сдаче работы:

- Панель, которая перезапустилась (`/exit`, затем `claude`), возвращается в свою прежнюю тему, если та свободна. Это важнее наименьшего номера.
- Текст в основной теме, когда живая только #2, не уходит в #2. Мост отвечает «Сессии нет» с кнопкой «Запустить».
- Новая сессия занимает свободную основную тему, даже если живы #2 и #3.
- Сессии из старого `state.json` получают номер 1. Две старые сессии одного проекта делят основную тему, у ответов более старой есть подпись «Сессия …:».
- Если `--resume` не запустил Claude, мост запускает просто `claude`, а не `--continue`: `--continue` может открыть беседу соседней сессии.
- Ключ очереди остаётся папкой проекта. Выдача тем полагается на то, что события проекта идут по очереди.

## Глобальные ограничения

- Схема `state.json` только расширяется: новые поля со значениями по умолчанию, без валидаторов миграции. Старый файл грузится новым кодом, а новый файл — старым кодом.
- `Project.thread_id` и `Project.name` остаются полями основной темы.
- Номер темы — обязательный именованный аргумент `topic_number: int` у каждой функции, которая отправляет в тему, отвечает в ней или доставляет текст. Значения по умолчанию нет, чтобы пропущенное место падало, а не уходило в основную тему.
- Ответ на входящее сообщение идёт в тему, откуда оно пришло. Вывод по событию хука идёт в тему сессии.
- Мост не обращается к Anthropic. Токен и тексты сообщений в журнал не пишутся.
- Стиль кода — по глобальному `CLAUDE.md`: PEP 604/695, `BaseModel`, типы возврата, комментарии на русском и только про «почему».
- Шагов «commit» нет. На VPS нет `.git`, коммиты делает пользователь на Mac или по его просьбе через `mac`, без подписей об ИИ.
- Тесты, которые закрепляют старое правило «одна тема на проект» или «новейшая сессия проекта», переписываются под новое правило. Какие тесты переписаны, перечислите в отчёте.
- Службу перезапускайте только после задачи 5.

## Что проверить при ревью

1. **Старый `state.json` на этой VPS.** Он грузится новым кодом, у сессий номер 1, у проектов нет дополнительных тем. Проверка — шаг задачи 5, только чтение и без вывода содержимого.
2. **Rex перезапустился, все панели пропали без хуков** (`PANE_MISSING` в `watcher.py`). У каждой темы сохраняется `session_id` её сессии. Тогда «Запустить» в #1 и #2 откроет каждая свою беседу, а не одну и ту же. Тест — в задаче 2.
3. **`/restart` в теме #2, когда основная тема свободна.** Сессия после перезапуска отвечает в #2, а не переезжает в #1. Ответ «Claude перезапущен» тоже приходит в #2. Тесты — в задачах 2 и 4.
4. **Тему #2 удалили в Telegram руками.** Следующий ответ сессии заводит тему заново под именем «acme #2» и запоминает её новый номер треда. Тест — в задаче 2.
5. **Нажатие кнопки или сообщение из темы #2 попадает в очередь проекта, а не в общую** (`dispatcher.project_key`). Иначе оно обгонит `SessionStart` панели, которую открыл `_launch`. Тест — в задаче 3.

---

## Карта файлов

| Файл | Что меняется |
|---|---|
| `src/tg_bridge/state.py` | `ExtraTopic`, `TopicMemory`, новые поля `Project` и `Session` |
| `src/tg_bridge/topics.py` (новый) | Чистые функции: выбор номера темы, поиск темы по треду, сессия темы, ключ отложенных текстов |
| `src/tg_bridge/context.py` | `ensure_project`, `ensure_topic`, `send_to_topic`, `send_document_to_topic`, `forget_session` |
| `src/tg_bridge/routing.py` | `newest_session` и `session_header` считают сессии одной темы |
| `src/tg_bridge/outbound.py` | Выдача темы при регистрации, память темы, отправка в тему сессии |
| `src/tg_bridge/prompts.py` | `post_prompt` пишет в тему сессии |
| `src/tg_bridge/watcher.py` | Индикатор и «Ход завершён без ответа» — в тему сессии; пропавшая панель — через `forget_session` |
| `src/tg_bridge/delivery.py` | Доставка, отложенные тексты, подхват агента — по теме |
| `src/tg_bridge/inbound.py` | Поиск темы по треду, команды темы, запуск и перезапуск, `/status`, переименование |
| `src/tg_bridge/dispatcher.py` | `project_key` находит проект и по треду дополнительной темы |
| `src/tg_bridge/rex.py`, `ports.py` | `start_claude(..., resume_session_id=...)` |
| `tests/conftest.py` | `FakeTerminal.start_claude` и `started` с `resume_session_id` |
| `README.md`, `CLAUDE.md` | Новое правило тем, `--resume`, `topics.py` в таблице |

---

### Задача 1: модель состояния и чистые функции тем

**Файлы:**
- Изменить: `src/tg_bridge/state.py`
- Создать: `src/tg_bridge/topics.py`
- Тесты: `tests/test_state.py`, `tests/test_topics.py` (новый)

**Интерфейсы:**
- Производит в `state.py`:
  - `class ExtraTopic(BaseModel)`: `thread_id: int`, `name: str`.
  - `class TopicMemory(BaseModel)`: `pane_id: str | None = None`, `session_id: str | None = None` — последняя панель и беседа темы.
  - `Project.extra_topics: dict[int, ExtraTopic] = {}` — ключ — номер ≥ 2.
  - `Project.memory: dict[int, TopicMemory] = {}` — ключ — любой номер, включая 1.
  - `Session.topic_number: int = 1`.
- Производит в `topics.py`:
  - `MAIN_TOPIC = 1`
  - `class TopicRef(BaseModel)`: `project: Project`, `topic_number: int`.
  - `def find_topic(state: BridgeState, *, thread_id: int) -> TopicRef | None`
  - `def topic_thread_id(project: Project, *, topic_number: int) -> int | None` — `None`, если дополнительной темы ещё нет.
  - `def topic_title(project: Project, *, topic_number: int) -> str` — для 1 это `project.name`, для заведённой — её `name`, для ещё не заведённой — `f"{project.name} #{topic_number}"`.
  - `def set_topic_thread(project: Project, *, topic_number: int, thread_id: int, name: str) -> None`
  - `def rename_topic(project: Project, *, topic_number: int, name: str) -> None`
  - `def pick_topic(state: BridgeState, *, project: Project, pane_id: str) -> int`
  - `def session_for_topic(state: BridgeState, *, cwd: Path, topic_number: int) -> Session | None`
  - `def pending_key(*, cwd: Path, topic_number: int) -> str` — для 1 это `str(cwd)`, так старые отложенные тексты остаются в силе; для N это `f"{cwd} #{N}"`.
  - `def remember(project: Project, *, session: Session) -> None` — пишет `pane_id` и непустой `session_id` в `project.memory[session.topic_number]`. Пустой `session_id` известный не затирает.

`pick_topic` — правило выдачи, его тесты не задают однозначно:

```python
busy = {s.topic_number for s in state.sessions.values()
        if s.cwd == project.cwd and s.pane_id != pane_id}
known = sorted({MAIN_TOPIC, *project.extra_topics})
free = [n for n in known if n not in busy]
# Перезапущенная панель возвращается в свою тему: /restart из #2 не переносит её в #1.
for n in free:
    if project.memory.get(n, TopicMemory()).pane_id == pane_id:
        return n
return free[0] if free else max(known) + 1
```

`session_for_topic` выбирает среди сессий с этими `cwd` и `topic_number` ту, что стартовала позже. Две такие бывают только из старого `state.json`.

- [ ] **Шаг 1: написать падающие тесты**

`tests/test_state.py`:
- `test_old_state_loads_with_main_topic_only`: JSON `{"projects": {"/w/acme": {"cwd": "/w/acme", "name": "acme", "thread_id": 7}}, "sessions": {"p1": {"pane_id": "p1", "session_id": "s1", "cwd": "/w/acme", "started_at": "2026-11-30T10:00:00Z"}}}` → `project.extra_topics == {}`, `project.memory == {}`, `session.topic_number == 1`.
- `test_extra_topics_and_memory_survive_roundtrip`: сохранить проект с `extra_topics={2: ExtraTopic(thread_id=9, name="acme #2")}` и `memory={2: TopicMemory(pane_id="p2", session_id="s2")}`, загрузить → равны исходным, ключи `int`.

`tests/test_topics.py`, параметризованный `test_pick_topic` с `id=`:
- `no_sessions` → 1;
- `main_busy` → 2, тем #2 ещё нет;
- `main_busy_extra_free` → 2;
- `lowest_free_wins`: заняты 1 и 2, есть свободная #3 → 3;
- `main_free_while_extra_busy` → 1;
- `own_pane_is_not_busy`: единственная сессия — сам `pane_id` в #1 → 1;
- `other_project_not_busy`: сессия в #1 другого `cwd` → 1;
- `returns_to_own_free_topic`: #1 и #2 свободны, `memory[2].pane_id == pane_id` → 2;
- `own_topic_busy_falls_back_to_lowest`: `memory[2].pane_id == pane_id`, но #2 занята → 1.

Ещё тесты:
- `test_find_topic`, параметризованный: тред основной темы → `(project, 1)`, тред #2 → `(project, 2)`, неизвестный → `None`.
- `test_session_for_topic_ignores_other_topics`: p1 в #1 новее p2 в #2; `topic_number=2` → p2.
- `test_session_for_topic_picks_newest_legacy_session`: две сессии в #1 → более новая.
- `test_pending_key`, параметризованный: `main` → `str(cwd)`, `extra` → `f"{cwd} #2"`.
- `test_topic_title`, параметризованный: `main` → `"acme"`, `created` → сохранённое `"renamed #2"`, `not_created` → `"acme #3"`.
- `test_remember_keeps_known_session_id`: `memory[1].session_id == "s1"`, сессия с `session_id=""` → остаётся `"s1"`, `pane_id` обновился.

- [ ] **Шаг 2:** `uv run pytest tests/test_state.py tests/test_topics.py -q` → FAIL: `ImportError` и нет атрибутов.
- [ ] **Шаг 3:** реализовать поля в `state.py` и функции в `topics.py` по интерфейсам выше.
- [ ] **Шаг 4:** `uv run pytest tests -q` → всё PASS. Остальной код новых полей ещё не использует.

---

### Задача 2: исходящие — тема у сессии и отправка в неё

**Файлы:**
- Изменить: `src/tg_bridge/context.py`, `outbound.py`, `prompts.py`, `watcher.py`, `routing.py`
- Временно изменить: `delivery.py`, `inbound.py` — только чтобы вызовы с новыми сигнатурами работали. Там, где сессии нет, передать `topic_number=MAIN_TOPIC`. Задача 3 эти места переделает.
- Тесты: `tests/test_outbound.py`, `tests/test_watcher.py`, `tests/test_prompts.py`, `tests/test_routing.py`

**Интерфейсы:**
- Потребляет из задачи 1 всё из `topics.py`.
- Производит в `BridgeContext`:
  - `async def ensure_project(self, *, cwd: Path) -> Project` — бывший `ensure_topic`, поведение то же.
  - `async def ensure_topic(self, *, cwd: Path, topic_number: int) -> int` — номер треда. Дополнительную тему заводит с именем `topic_title(...)`.
  - `async def send_to_topic(self, *, cwd: Path, topic_number: int, rich: RichText, silent: bool = False, keyboard: Keyboard | None = None) -> int`
  - `async def send_document_to_topic(self, *, cwd: Path, topic_number: int, filename: str, content: bytes, caption: str | None = None, silent: bool = False) -> int`
  - При `TopicMissing` обе функции заводят тему заново под её именем, сохраняют новый тред через `set_topic_thread` и повторяют один раз.
  - `def forget_session(self, *, pane_id: str) -> None` — `remember`, затем удаление из `state.sessions`. Через неё уходят все три места: `SessionEnd`, `PANE_MISSING` в `watcher.py` и `MISSING` в `delivery._attempt`.
  - `send_to_project` и `send_document_to_project` удаляются.
- Меняется в `routing.py`: `newest_session` удаляется, её заменяет `session_for_topic`. Новая сигнатура — `session_header(state: BridgeState, *, session: Session) -> str | None`. Подпись нужна, если `session_for_topic` для темы этой сессии вернул другую, более новую сессию.

Поведение `outbound.py`:
- `_register_session`: `topic_number = pick_topic(...)`, затем `ensure_topic(...)`. Тема заводится сразу при регистрации.
- `_on_session_start`: если `cwd` сменился на папку вне проекта, номер выбирается заново в новом проекте.
- `handle_hook_event` в `finally` вызывает `remember(...)` для живой сессии до `ctx.save()`. Так после `/clear` тема знает новый `session_id`.
- `send_answer`, `_report_failed_answer`, `handle_send_file` пишут в `session.topic_number`. Длинный ответ уходит файлом с именем `topic_title(...).replace("/", "-") + ".md"`.
- `prompts.post_prompt`: `OpenPrompt.thread_id` — тред темы сессии после отправки.
- `watcher.typing_threads`: тред темы сессии; сессии, чья тема ещё не заведена, пропускаются.

- [ ] **Шаг 1: написать падающие тесты** (`tests/test_outbound.py`, помощники `start`, `stop`, `project_dir` уже есть)
- `test_second_live_session_gets_own_topic`: `start` p1 и p2 в одном `cwd` → `messenger.topics == ["acme", "acme #2"]`, `ctx.state.sessions["p2"].topic_number == 2`.
- `test_answer_goes_to_session_topic_without_header`: `ctx.state.away = True`, `stop` p2 с ответом `"готово"` → одно сообщение в треде #2, текст ровно `"готово"`.
- `test_closed_extra_topic_is_reused`: p1, p2, `SessionEnd` p2 с `reason="logout"`, `start` p3 → новых тем нет, `p3.topic_number == 2`.
- `test_clear_keeps_session_topic`: p1, p2, `SessionEnd` p2 с `reason="clear"`, `start` p2 с `source="clear"` и `session_id="s3"` → тема 2, `memory[2].session_id == "s3"`, тем по-прежнему две.
- `test_restarted_pane_returns_to_its_topic`: p1, p2, `SessionEnd` p1 и p2 (`reason="prompt_input_exit"`), `start` p2 → `topic_number == 2`.
- `test_deleted_extra_topic_recreated_with_its_name`: `messenger.fail_once_in(<тред #2>)`, ответ p2 → в `messenger.topics` добавилось `"acme #2"`, `extra_topics[2].thread_id` — новый тред, ответ пришёл в него.
- `test_send_file_goes_to_session_topic`: `handle_send_file` от p2 → документ в треде #2.
- `test_legacy_sessions_share_main_topic_with_header`: две сессии с `topic_number=1` в state, ответ более старой → в основной теме и с подписью `"Сессия …:"`.
- Переписать `test_session_start_creates_topic_once` под новое правило: повторный `SessionStart` той же панели тему не заводит.

`tests/test_watcher.py`:
- `test_missing_pane_keeps_session_id_in_topic`: p1 (`s1`) в #1, p2 (`s2`) в #2, Rex их больше не показывает, `QUIET_TICKS` тиков → сессий нет, `memory[1].session_id == "s1"`, `memory[2].session_id == "s2"`.
- `test_typing_shown_in_session_topic`: p2 в #2 работает, `led_by_telegram=True` → `typing_threads` содержит тред #2.

- [ ] **Шаг 2:** `uv run pytest tests/test_outbound.py tests/test_watcher.py -q` → новые тесты FAIL.
- [ ] **Шаг 3:** реализовать по интерфейсам. Обновить вызовы в `delivery.py`, `inbound.py`, `watcher.py`, `prompts.py`.
- [ ] **Шаг 4:** `uv run pytest tests -q` → всё PASS. Тесты, переписанные под новое правило, перечислить в отчёте.

---

### Задача 3: входящие — сообщение идёт в сессию своей темы

**Файлы:**
- Изменить: `src/tg_bridge/delivery.py`, `inbound.py`, `dispatcher.py`
- Тесты: `tests/test_inbound.py`, `tests/test_dispatcher.py`

**Интерфейсы:**
- Потребляет `find_topic`, `session_for_topic`, `pending_key`, `topic_title`, `rename_topic` из задачи 1, а также `ensure_topic`, `send_to_topic`, `forget_session` из задачи 2.
- Производит в `delivery.py` (вместо `cwd` теперь `cwd` + `topic_number`, оба обязательные):
  - `deliver_text(ctx, *, cwd, topic_number, text, message_id)`
  - `deliver_prompt(ctx, *, cwd, topic_number, text, message_id, keep_if_missing) -> Session | None`
  - `deliver_pending(ctx, *, cwd, topic_number)`
  - `reply_in_topic(ctx, *, cwd, topic_number, rich, message_id, keyboard=None)`
  - `send_screen(ctx, *, cwd, topic_number, pane_id, message_id) -> bool`
  - `adopt_live_agent(ctx, *, cwd, topic_number, agents) -> Session | None` — подхваченная сессия получает этот номер темы.
  - `pending_launch` хранится по ключу `pending_key(...)`.
- В `inbound.py`: `_project_by_thread` заменяет `find_topic`. Все четыре места — переименование, текст, вложение, кнопка запуска — работают с `TopicRef`. Сессию темы даёт `session_for_topic`.
- `_launch(ctx, *, ref: TopicRef)`: вкладка Rex с именем `topic_title(...)`. Сессия новой панели получает `topic_number=ref.topic_number`, даже если она уже есть в state.
- `_on_topic_renamed`: `rename_topic(...)`.
- `dispatcher.project_key` по `thread_id` ищет через `find_topic`, ключ — `str(project.cwd)`.

- [ ] **Шаг 1: написать падающие тесты** (`tests/test_inbound.py`, помощник `add_session` получает параметр `topic_number: int = 1`)
- `test_text_in_extra_topic_goes_to_its_session`: p1 в #1 новее p2 в #2, текст в треде #2 → `terminal.prompts[0][0] == "p2"`.
- `test_text_in_main_topic_goes_to_main_session_even_if_extra_is_newer`: p2 в #2 новее p1 → `"p1"`.
- `test_text_in_main_topic_without_its_session_does_not_go_to_extra`: живая только p2 в #2, Rex показывает её агента → в панели ничего, ответ `"Сессии нет. Ждёт отправки: 1"` в основной теме с кнопкой запуска основной темы.
- `test_extra_topic_without_session_keeps_text_under_its_key`: тема #2 без сессии → `pending_texts(ctx.state) == {f"{cwd} #2": [...]}`, кнопка `launch_keyboard(thread_id=<тред #2>)`.
- `test_screen_in_extra_topic_reads_its_pane`: `/screen` в треде #2 → `terminal.screen_reads[0][0] == "p2"`, экран в треде #2.
- `test_launch_from_extra_topic_binds_new_pane_to_it`: кнопка запуска треда #2 → `terminal.opened_tabs[0][1] == "acme #2"`, `sessions["new-pane"].topic_number == 2`, отложенные тексты #2 доставлены в `"new-pane"`.
- `test_unknown_agent_adopted_into_topic_where_text_was_written`: живой агент без сессии, текст в треде #2 → `sessions[<pane>].topic_number == 2`.
- `test_renaming_extra_topic_updates_its_name`: `TopicRenamed` для треда #2 → `extra_topics[2].name` новое, `project.name` прежнее.

`tests/test_dispatcher.py`:
- `test_project_key_by_extra_topic_thread` → `str(cwd)`, а не `GENERAL_KEY`.

- [ ] **Шаг 2:** `uv run pytest tests/test_inbound.py tests/test_dispatcher.py -q` → новые тесты FAIL.
- [ ] **Шаг 3:** реализовать по интерфейсам и убрать временные `MAIN_TOPIC` из задачи 2.
- [ ] **Шаг 4:** `uv run pytest tests -q` → всё PASS. `grep -n "MAIN_TOPIC" src/tg_bridge/delivery.py src/tg_bridge/inbound.py` — остались только осмысленные места или ничего.

---

### Задача 4: `/restart` и «Запустить» продолжают беседу своей темы

**Файлы:**
- Изменить: `src/tg_bridge/rex.py`, `ports.py`, `inbound.py`, `tests/conftest.py`
- Тесты: `tests/test_rex.py`, `tests/test_inbound.py`

**Интерфейсы:**
- `Terminal.start_claude(self, *, pane_id: str, continue_session: bool = False, resume_session_id: str | None = None) -> bool`. При `resume_session_id` команда — `claude <launch_args> --resume <id>`, флаг `continue_session` при этом не используется.
- `FakeTerminal.started: list[tuple[str, bool, str | None]]` — `(pane_id, continue_session, resume_session_id)`.
- В `inbound.py`: `async def _start_claude(ctx, *, pane_id: str, session_id: str | None) -> bool`. С `session_id` пробует `--resume`, затем просто `claude`. Без него пробует `--continue`, затем просто `claude`.
- `_restart` берёт `session.session_id` или, если он пустой, `ref.project.memory[ref.topic_number].session_id`. `_launch` берёт `session_id` из памяти темы.
- `_restart` отвечает в тему входящего сообщения (`ref`), а не через объект сессии: пока он ждёт, `SessionEnd` этой панели стоит в очереди.

- [ ] **Шаг 1: проверить, что делает `claude --resume` с неизвестным id.** Живые панели Rex не трогать. Сначала посмотреть документацию Claude Code через Context7 или `claude --help`. Если там ответа нет, попросить пользователя проверить в пустой панели Rex. Ожидаем, что Claude печатает ошибку и выходит в оболочку. Тогда `_wait_until_started` вернёт `False`, и сработает запуск просто `claude`. Если вместо этого Claude открывает выбор беседы, остановиться и обсудить с пользователем.
- [ ] **Шаг 2: написать падающие тесты**
  - `tests/test_rex.py`, в параметры `test_start_claude_types_command_and_waits_for_agent` добавить `id="resume"`: `resume_session_id="0b1c2d3e-0000-4000-8000-000000000001"` → команда `"claude --resume 0b1c2d3e-0000-4000-8000-000000000001"`; и `id="launch_args_then_resume"` с `["--model", "opus"]`.
  - `test_restart_resumes_own_conversation`: p2 в #2 с `session_id="s2"`, `/restart` в треде #2 → `terminal.started == [("p2", False, "s2")]`, «Claude перезапущен» в треде #2.
  - `test_restart_falls_back_to_fresh_claude_when_resume_fails`: `terminal.start_results = [False, True]` → `started == [("p2", False, "s2"), ("p2", False, None)]`.
  - `test_launch_resumes_last_conversation_of_topic`: `memory[2].session_id == "s2"`, кнопка запуска #2 → `started[0] == ("new-pane", False, "s2")`.
  - `test_launch_without_known_conversation_uses_continue`: памяти нет → `started[0] == ("new-pane", True, None)`.
  - Существующие проверки `started == [(…, True)]` перевести на тройки.
- [ ] **Шаг 3:** `uv run pytest tests/test_rex.py tests/test_inbound.py -q` → новые тесты FAIL.
- [ ] **Шаг 4:** реализовать.
- [ ] **Шаг 5:** `uv run pytest tests -q` → всё PASS.

---

### Задача 5: `/status`, документация, проверка на настоящем состоянии

**Файлы:**
- Изменить: `src/tg_bridge/inbound.py` (`status_summary`), `README.md`, `CLAUDE.md`
- Тесты: `tests/test_inbound.py`

- [ ] **Шаг 1: написать падающий тест** `test_status_names_session_topic`: p1 в #1, p2 в #2, оба в Rex → строки начинаются с `"acme — "` и `"acme #2 — "`.
- [ ] **Шаг 2:** реализовать. Имя — `topic_title(...)` для известной сессии. Для агента без моста имя прежнее.
- [ ] **Шаг 3: обновить `README.md`:**
  - вместо «Тема ведёт в сессию проекта, которую запустили последней…» описать новое правило выдачи тем по разделу «Решения»;
  - в `/restart` и «Кнопка запуска» заменить `claude --continue` на `--resume` с запасными вариантами;
  - `tg-send`: файл уходит в тему сессии;
  - `/status` показывает тему сессии.
- [ ] **Шаг 4:** добавить `src/tg_bridge/topics.py` в таблицу «Что где лежит» в `CLAUDE.md`.
- [ ] **Шаг 5:** `uv run pytest tests -q` → всё PASS.
- [ ] **Шаг 6: проверить настоящий файл состояния, только чтением и без вывода содержимого:**

```
uv run python -c "from pathlib import Path; from tg_bridge.state import StateStore; s = StateStore(path=Path.home() / '.local/state/tg-bridge/state.json').load(); print(len(s.projects), len(s.sessions), {x.topic_number for x in s.sessions.values()})"
```

Ожидаем: числа без ошибки, номера тем — `{1}` или пустое множество.
- [ ] **Шаг 7:** `systemctl --user restart tg-bridge`, затем `systemctl --user status tg-bridge` → `active (running)`. В `journalctl --user -u tg-bridge -n 30` нет `Traceback`.
- [ ] **Шаг 8:** сообщить пользователю, как проверить вручную: открыть вторую сессию Claude в Rex в папке проекта → в группе появится «<проект> #2».
