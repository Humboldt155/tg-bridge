"""Вызовы команды `rex`: панели моста — терминалы сервера Rex."""

import asyncio
import json
import os
import shlex
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from tg_bridge.ports import AgentInfo, PromptOutcome, TerminalError

COMMAND_TIMEOUT_SECONDS = 30.0
AGENT_READY_TIMEOUT_SECONDS = 60.0
# `claude --continue` без прошлой беседы сразу выходит обратно в оболочку. Если Claude так
# и не появился на переднем плане, дольше этого срока ждать нечего.
STARTUP_GRACE_SECONDS = 10.0
POLL_INTERVAL_SECONDS = 0.5

# Внутри панели Rex эта переменная называет «свою» панель, и `rex -b <другая панель>`
# отвечает «not found». Мост, запущенный вручную из панели, счёл бы все панели закрытыми.
OWN_PANE_VARIABLE = "REX_BLOCK"

# Так Claude Code называет себя, когда сообщает Rex своё состояние.
CLAUDE_APP = "claude-code"
_KNOWN_STATUSES = frozenset({"idle", "working", "blocked", "done"})
# blocked — Claude запущен и показывает диалог (например, доверие папке): ответить на него
# можно из темы, поэтому запуск считаем удавшимся.
_STARTED_STATUSES = frozenset({"idle", "done", "blocked"})

# Скрипты выполняет `rex do`: один вызов вместо десятков. Методы панели отвечают только
# соединению, которое подключилось к её сессии, отсюда session.attach.
# Первая строка — имя скрипта: по нему заглушка rex в тестах выбирает ответ.
LIST_AGENTS_LUA = """local SCRIPT = "list_agents"
local panes = {}
for _, session in ipairs(rex.call("session.list").sessions or {}) do
  rex.call("session.attach", {session_id = session.session_id})
  local listed = rex.call("session.list_blocks", {session_id = session.session_id})
  for _, block in ipairs((listed and listed.blocks) or {}) do
    if block.creator_name == "com.superlogical.terminal" then
      local function method(name)
        return rex.call("block.method", {
          session_id = session.session_id, block_id = block.block_id, method = name,
        })
      end
      panes[#panes + 1] = {
        block_id = block.block_id,
        session_id = session.session_id,
        label = session.label,
        status = method("program_status"),
        process = method("process"),
        title = method("title"),
      }
    end
  end
end
return panes
"""

_FIND_PANE_LUA = """
local found, failure = rex.call("target.resolve", {kinds = {"block"}, queries = {rex.args.block_id}})
if not found then error("target.resolve: " .. tostring(failure)) end
local result = found.results and found.results[1]
if not result or result.status ~= "resolved" then return {found = false} end
local pane = {session_id = result.target.session_id, block_id = result.target.block_id}
rex.call("session.attach", {session_id = pane.session_id})
local function method(name)
  return rex.call("block.method", {session_id = pane.session_id, block_id = pane.block_id, method = name})
end
"""

PROBE_LUA = (
    'local SCRIPT = "probe"'
    + _FIND_PANE_LUA
    + 'return {found = true, status = method("program_status"), process = method("process")}\n'
)

PASTE_LUA = (
    'local SCRIPT = "paste"'
    + _FIND_PANE_LUA
    + """local status = method("program_status")
local state = nil
for _, record in ipairs((status and status.records) or {}) do
  if (record.effective_app or record.app) == rex.args.app then state = record.state break end
end
if not state then return {found = false} end
if state == "blocked" then return {found = true, blocked = true} end
local sent, paste_failure = rex.call("block.event", {
  session_id = pane.session_id, block_id = pane.block_id,
  event = {type = "paste", payload = {text = rex.args.text}},
})
if not sent then error("paste: " .. tostring(paste_failure)) end
return {found = true, blocked = false}
"""
)


class RexError(TerminalError):
    pass


class RexCommandError(RexError):
    """Команда `rex` завершилась с ошибкой; `pane_missing` — панели с таким ID нет."""

    def __init__(self, *, command: str, stderr: str) -> None:
        super().__init__(f"rex {command}: {stderr.strip()[:200]}")
        self.pane_missing = "block target" in stderr and "not found" in stderr


class _Probe(BaseModel):
    claude_state: str | None
    shell_in_foreground: bool


class RexClient:
    def __init__(
        self,
        *,
        executable: str = "rex",
        launch_args: list[str] | None = None,
        poll_interval: float = POLL_INTERVAL_SECONDS,
        ready_timeout: float = AGENT_READY_TIMEOUT_SECONDS,
        startup_grace: float = STARTUP_GRACE_SECONDS,
    ) -> None:
        self._executable = executable
        self._launch_args = list(launch_args or [])
        self._poll_interval = poll_interval
        self._ready_timeout = ready_timeout
        self._startup_grace = startup_grace

    async def list_agents(self) -> list[AgentInfo]:
        panes = await self._run_script(LIST_AGENTS_LUA)
        agents: list[AgentInfo] = []
        # Пустую таблицу Lua `rex do` печатает как объект, а не как список.
        for pane in panes if isinstance(panes, list) else []:
            agent = _agent_from_pane(pane)
            if agent is not None:
                agents.append(agent)
        return agents

    async def prompt(self, *, pane_id: str, text: str) -> PromptOutcome:
        # Вставка, а не печать: перевод строки в напечатанном тексте Claude принял бы за Enter.
        result = await self._run_script(
            PASTE_LUA, args={"block_id": pane_id, "text": text, "app": CLAUDE_APP}
        )
        if not isinstance(result, dict) or "found" not in result:
            raise RexError(f"rex do: непонятный ответ на вставку: {str(result)[:200]!r}")
        if not result["found"]:
            return PromptOutcome.MISSING
        if result.get("blocked"):
            return PromptOutcome.BLOCKED
        # Вставка только кладёт текст в поле ввода: ход начинает Enter.
        if not await self.send_keys(pane_id=pane_id, keys=["enter"]):
            return PromptOutcome.MISSING
        return PromptOutcome.ACCEPTED

    async def send_keys(self, *, pane_id: str, keys: list[str]) -> bool:
        return await self._send(["send-key", "-b", pane_id, "--", *keys])

    async def send_text(self, *, pane_id: str, text: str) -> bool:
        return await self._send(["send", "-b", pane_id, "--", text])

    async def read_screen(self, *, pane_id: str, lines: int = 40) -> str | None:
        try:
            screen = await self._call(["capture", "-b", pane_id, "--trim"])
        except RexCommandError as error:
            if error.pane_missing:
                return None
            raise
        # `rex capture` отдаёт экран вместе с прокруткой, а нужен только низ.
        return "\n".join(screen.splitlines()[-lines:])

    async def open_tab(self, *, cwd: Path, label: str, workspace_id: str | None) -> str:
        # У Rex проект — отдельная сессия, поэтому workspace_id здесь не нужен.
        output = await self._call(["new", label, "-c", str(cwd), "--json"])
        try:
            return str(json.loads(output)["initial_windows"][0]["block_ids"][0])
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise RexError("rex new: в ответе нет панели новой сессии") from error

    async def start_claude(
        self,
        *,
        pane_id: str,
        continue_session: bool = False,
        resume_session_id: str | None = None,
    ) -> bool:
        if resume_session_id:
            mode = ["--resume", resume_session_id]
        elif continue_session:
            mode = ["--continue"]
        else:
            mode = []
        command = shlex.join(["claude", *self._launch_args, *mode])
        # Печатаем только в оболочку: в работающем Claude команда стала бы сообщением.
        probe = await self._probe(pane_id=pane_id)
        if probe is None or not probe.shell_in_foreground:
            return False
        if not await self.send_text(pane_id=pane_id, text=command):
            return False
        if not await self.send_keys(pane_id=pane_id, keys=["enter"]):
            return False
        return await self._wait_until_started(pane_id=pane_id)

    async def shell_in_foreground(self, *, pane_id: str) -> bool | None:
        probe = await self._probe(pane_id=pane_id)
        return None if probe is None else probe.shell_in_foreground

    async def _wait_until_started(self, *, pane_id: str) -> bool:
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        program_seen = False
        while True:
            probe = await self._probe(pane_id=pane_id)
            if probe is None:
                return False
            if probe.claude_state in _STARTED_STATUSES:
                return True
            waited = loop.time() - started_at
            if probe.shell_in_foreground:
                # Оболочка вернулась после программы — Claude вышел. Оболочка, которая так и
                # не уступила место, — команда не запустилась.
                if program_seen or waited >= self._startup_grace:
                    return False
            else:
                program_seen = True
            if waited >= self._ready_timeout:
                return False
            await asyncio.sleep(self._poll_interval)

    async def _probe(self, *, pane_id: str) -> _Probe | None:
        """None — панели нет."""
        result = await self._run_script(PROBE_LUA, args={"block_id": pane_id})
        if not isinstance(result, dict) or "found" not in result:
            raise RexError(f"rex do: непонятный ответ о панели: {str(result)[:200]!r}")
        if not result["found"]:
            return None
        process = _as_dict(result.get("process"))
        foreground_pid = _as_dict(process.get("foreground")).get("pid")
        return _Probe(
            claude_state=_claude_state(result.get("status")),
            shell_in_foreground=foreground_pid is not None
            and foreground_pid == _as_dict(process.get("child")).get("pid"),
        )

    async def _send(self, args: list[str]) -> bool:
        try:
            await self._call(args)
        except RexCommandError as error:
            if error.pane_missing:
                return False
            raise
        return True

    async def _run_script(self, code: str, *, args: dict[str, str] | None = None) -> Any:
        # Аргументы идут через stdin: текст сообщения не попадает в список процессов
        # и не упирается в предел длины аргумента.
        command = ["do", "-e", code, "--json", *(["--args", "-"] if args is not None else [])]
        stdin = json.dumps(args, ensure_ascii=False).encode() if args is not None else None
        output = await self._call(command, stdin=stdin)
        try:
            return json.loads(output)
        except ValueError as error:
            raise RexError(f"rex do: ответ не JSON: {output[:200]!r}") from error

    async def _call(self, args: list[str], *, stdin: bytes | None = None) -> str:
        try:
            process = await asyncio.create_subprocess_exec(
                self._executable,
                *args,
                stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={key: value for key, value in os.environ.items() if key != OWN_PANE_VARIABLE},
            )
        except OSError as error:
            raise RexError(f"rex: не удалось запустить {self._executable}: {error}") from error
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(input=stdin), timeout=COMMAND_TIMEOUT_SECONDS
            )
        except TimeoutError as error:
            process.kill()
            await process.wait()
            raise RexError(f"rex {args[0]}: таймаут {COMMAND_TIMEOUT_SECONDS:g} с") from error
        if process.returncode == 0:
            return stdout.decode(errors="replace")
        raise RexCommandError(command=args[0], stderr=stderr.decode(errors="replace"))


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _claude_state(status: Any) -> str | None:
    """Состояние Claude Code в панели; None — Claude там не запущен."""
    records = _as_dict(status).get("records")
    for record in records if isinstance(records, list) else []:
        if _as_dict(record).get("effective_app", _as_dict(record).get("app")) == CLAUDE_APP:
            return str(record.get("state"))
    return None


def _agent_from_pane(pane: Any) -> AgentInfo | None:
    """None — в панели нет Claude Code или неизвестна её папка."""
    record = _as_dict(pane)
    state = _claude_state(record.get("status"))
    process = _as_dict(record.get("process"))
    cwd = _as_dict(process.get("foreground")).get("cwd") or _as_dict(process.get("child")).get("cwd")
    if state is None or not cwd:
        return None
    try:
        return AgentInfo(
            pane_id=record["block_id"],
            status=state if state in _KNOWN_STATUSES else "unknown",
            cwd=Path(cwd),
            title=str(_as_dict(record.get("title")).get("title") or ""),
            workspace_id=record["session_id"],
            label=str(record.get("label") or ""),
        )
    except KeyError as error:
        raise RexError(f"rex do: в описании панели нет поля {error}") from error
