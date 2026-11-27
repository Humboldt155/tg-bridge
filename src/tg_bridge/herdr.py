import asyncio
import json
import re
from pathlib import Path
from typing import Any

from tg_bridge.ports import AgentInfo, PromptOutcome

COMMAND_TIMEOUT_SECONDS = 30.0
AGENT_START_TIMEOUT_SECONDS = 90.0
# Herdr сам ждёт готовности агента столько же, сколько мы отдаём ему в `--timeout`.
AGENT_READY_TIMEOUT_MS = 60_000

_KNOWN_STATUSES = frozenset({"idle", "working", "blocked", "done"})
_PANE_MISSING_CODES = frozenset({"agent_not_found", "pane_not_found"})


class HerdrError(RuntimeError):
    pass


class HerdrCommandError(HerdrError):
    """Herdr ответил JSON-ошибкой; `code` — её код."""

    def __init__(self, *, code: str, message: str) -> None:
        super().__init__(f"herdr: {code}: {message}")
        self.code = code


class HerdrClient:
    def __init__(self, *, executable: str = "herdr", launch_args: list[str] | None = None) -> None:
        self._executable = executable
        self._launch_args = list(launch_args or [])

    async def list_agents(self) -> list[AgentInfo]:
        result = await self._call_json(["agent", "list"])
        agents: list[AgentInfo] = []
        for record in result.get("agents", []):
            if record.get("agent") != "claude":
                continue
            status = record.get("agent_status")
            agents.append(
                AgentInfo(
                    pane_id=record["pane_id"],
                    status=status if status in _KNOWN_STATUSES else "unknown",
                    cwd=Path(record["cwd"]),
                    title=record.get("terminal_title_stripped") or "",
                    workspace_id=record["workspace_id"],
                )
            )
        return agents

    async def prompt(self, *, pane_id: str, text: str) -> PromptOutcome:
        # Без `--`: Herdr 0.9.5 печатает его в панель как текст.
        try:
            await self._call_json(["agent", "prompt", pane_id, text])
        except HerdrCommandError as error:
            if error.code == "agent_blocked":
                return PromptOutcome.BLOCKED
            if error.code in _PANE_MISSING_CODES:
                return PromptOutcome.MISSING
            raise
        return PromptOutcome.ACCEPTED

    async def send_keys(self, *, pane_id: str, keys: list[str]) -> bool:
        return await self._send(["agent", "send-keys", pane_id, *keys])

    async def send_text(self, *, pane_id: str, text: str) -> bool:
        return await self._send(["pane", "send-text", pane_id, text])

    async def read_screen(self, *, pane_id: str, lines: int = 40) -> str | None:
        options = ["--source", "visible", "--lines", str(lines)]
        # Панель без агента `agent read` не знает, но `pane read` её читает.
        for command in ("agent", "pane"):
            try:
                return await self._call_text([command, "read", pane_id, *options])
            except HerdrCommandError as error:
                if error.code not in _PANE_MISSING_CODES:
                    raise
        return None

    async def open_tab(self, *, cwd: Path, label: str, workspace_id: str | None) -> str:
        args = ["tab", "create", "--cwd", str(cwd), "--label", label, "--no-focus"]
        if workspace_id is not None:
            args += ["--workspace", workspace_id]
        result = await self._call_json(args)
        try:
            return str(result["root_pane"]["pane_id"])
        except (KeyError, TypeError) as error:
            raise HerdrError("herdr: в ответе tab create нет root_pane.pane_id") from error

    async def start_claude(self, *, pane_id: str, continue_session: bool) -> bool:
        # Имя агента строим из pane_id: у метода нет имени темы, а Herdr ждёт простой идентификатор.
        label = "tg-" + re.sub(r"[^A-Za-z0-9]+", "-", pane_id).strip("-")
        tail = [*self._launch_args, *(["--continue"] if continue_session else [])]
        args = [
            "agent", "start", label, "--kind", "claude", "--pane", pane_id,
            "--timeout", str(AGENT_READY_TIMEOUT_MS),
        ]
        if tail:
            args += ["--", *tail]
        try:
            result = await self._call_json(args, timeout=AGENT_START_TIMEOUT_SECONDS)
        except HerdrCommandError:
            return False
        return result.get("type") == "agent_started"

    async def _send(self, args: list[str]) -> bool:
        try:
            await self._call_json(args)
        except HerdrCommandError as error:
            if error.code in _PANE_MISSING_CODES:
                return False
            raise
        return True

    async def _call_json(self, args: list[str], *, timeout: float | None = None) -> dict[str, Any]:
        output = await self._call_text(args, timeout=timeout)
        try:
            payload = json.loads(output)
            result = payload["result"]
        except (ValueError, KeyError, TypeError) as error:
            raise HerdrError(f"herdr {' '.join(args[:2])}: ответ не JSON с result: {output[:200]!r}") from error
        if not isinstance(result, dict):
            raise HerdrError(f"herdr {' '.join(args[:2])}: result не объект: {output[:200]!r}")
        return result

    async def _call_text(self, args: list[str], *, timeout: float | None = None) -> str:
        limit = COMMAND_TIMEOUT_SECONDS if timeout is None else timeout
        try:
            process = await asyncio.create_subprocess_exec(
                self._executable,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as error:
            raise HerdrError(f"herdr: не удалось запустить {self._executable}: {error}") from error
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=limit)
        except TimeoutError as error:
            process.kill()
            await process.wait()
            raise HerdrError(f"herdr {' '.join(args[:2])}: таймаут {limit:g} с") from error
        if process.returncode == 0:
            return stdout.decode(errors="replace")
        raise self._parse_error(args=args, stderr=stderr.decode(errors="replace"))

    @staticmethod
    def _parse_error(*, args: list[str], stderr: str) -> HerdrError:
        try:
            error = json.loads(stderr)["error"]
            return HerdrCommandError(code=str(error["code"]), message=str(error.get("message", "")))
        except (ValueError, KeyError, TypeError):
            return HerdrError(f"herdr {' '.join(args[:2])}: ошибка без JSON: {stderr[:200]!r}")
