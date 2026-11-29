# tg-bridge — мост между темами Telegram и сессиями Claude Code в Rex

Это служба на VPS без модели внутри. Одна тема группы Telegram — один проект. Сообщение из темы мост вставляет в панель Rex с Claude Code, а ответы, вопросы и файлы возвращает в ту же тему. Подробности, установка и команды бота — в `README.md`.

## Что где лежит

| Путь | Что это |
|---|---|
| `src/tg_bridge/__main__.py` | Точка входа: опрос Telegram, очереди по проектам, наблюдатель, сокет |
| `src/tg_bridge/config.py` | Настройки из окружения и `~/.config/tg-bridge/env` |
| `src/tg_bridge/inbound.py` | Входящие сообщения и кнопки из Telegram |
| `src/tg_bridge/outbound.py` | События хуков и отправка ответов в темы |
| `src/tg_bridge/delivery.py` | Доставка текста в панель, отложенные сообщения, запуск по кнопке |
| `src/tg_bridge/watcher.py` | Наблюдатель: сверяет панели Rex с состоянием моста, чистит просроченные тексты |
| `src/tg_bridge/dispatcher.py` | Очереди заданий по проектам |
| `src/tg_bridge/routing.py` | Правила: пересылать ответ или молчать, откуда пришёл ход, имена тем |
| `src/tg_bridge/prompts.py` | Вопросы и разрешения с кнопками, разбор нажатий |
| `src/tg_bridge/attachments.py` | Вложения из Telegram и очистка папки `inbox` |
| `src/tg_bridge/richtext.py` | Markdown в сообщения Telegram, смещения в единицах UTF-16 |
| `src/tg_bridge/telegram_api.py` | Клиент Bot API |
| `src/tg_bridge/rex.py` | Вызовы команды `rex`: список панелей, вставка текста, клавиши, экран, новая сессия |
| `src/tg_bridge/socket_server.py` | Unix-сокет для хуков и `tg-send` |
| `src/tg_bridge/events.py`, `ports.py`, `state.py`, `context.py` | События, интерфейсы, состояние и общий контекст |
| `bin/` | `tg-bridge-hook` (хук Claude Code), `tg-send` (файл из сессии в тему), `install-hooks` |
| `tests/` | Тесты, фикстуры в `tests/conftest.py` |
| `tg-bridge.service` | Служба systemd пользователя |
| `docs/` | `design.md` — дизайн, `plan.md` — план работ (написаны до переноса из `manager`) |

## Команды

```
uv sync                                  # зависимости
uv run pytest tests -q                   # тесты
systemctl --user status tg-bridge        # состояние службы
journalctl --user -u tg-bridge -f        # журнал
```

## Жёсткие правила

- Мост не обращается к Anthropic и не вызывает модели. В сеть он ходит только к `api.telegram.org`, плюс скрипт расшифровки голосовых (Groq).
- Мост обрабатывает только обновления от пользователя и группы из настроек. Проверка `is_allowed` стоит до любых действий. Нажатия кнопок проверяются так же.
- Токен и тексты сообщений в журнал не пишутся.
- Файлы мост удаляет только в `attachments.remove_old_files`: файлы старше 7 дней в папке вложений. Другое удаление добавляйте только с согласия пользователя.
- Хук `bin/tg-bridge-hook` всегда выходит с кодом 0 быстрее чем за 1 секунду и работает на стандартной библиотеке.
- События одного проекта обрабатываются по порядку. Разные проекты друг друга не ждут.

## Состояние и секреты

- `~/.config/tg-bridge/env` — токен, ID группы и пользователя, права `600`;
- `~/.local/state/tg-bridge/state.json` — темы, сессии, последние ответы;
- `~/.cache/tg-bridge/inbox/` — вложения из Telegram;
- `/run/user/<uid>/tg-bridge/bridge.sock` — сокет создаёт мост, а каталог для него создаёт и убирает systemd.

## Что делать после правок

- Код в `src/`: перезапустите службу, `systemctl --user restart tg-bridge`.
- Хук `bin/tg-bridge-hook`: ничего, скрипт читается при каждом вызове.
- Список событий хуков (`bin/install-hooks`): перезапустите сессии Claude Code, они читают хуки при старте.

## Осторожно с рабочими сессиями

Живые сессии Claude Code в Rex на этой VPS рабочие. Ничего не отправляйте в их панели. Хуки в `~/.claude/settings.json` без просьбы пользователя не меняйте.
