import asyncio
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parent.parent / "bin"
HOOK = BIN_DIR / "tg-bridge-hook"
TG_SEND = BIN_DIR / "tg-send"
EVENT = {"hook_event_name": "Stop", "session_id": "s1", "cwd": "/tmp"}


class RawServer:
    """Настоящий unix-сокет: запоминает строки и отвечает заданной строкой."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.received: list[bytes] = []
        self.reply: bytes | None = None
        self.never_read = False
        self._release = asyncio.Event()
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(self._handle, path=str(self.path))

    async def stop(self) -> None:
        assert self._server is not None
        self._release.set()
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.never_read:
            await self._release.wait()
            writer.close()
            return
        line = await reader.readline()
        if line:
            self.received.append(line)
        if self.reply is not None:
            writer.write(self.reply)
            await writer.drain()
        writer.close()


def _run_orphaned(
    argv: list[str], *, stdin: str | None, env: dict[str, str], cwd: Path | None
) -> subprocess.CompletedProcess[str]:
    """Запускает команду так, чтобы среди её предков не было процесса тестов.

    Хук ищет предка с `--channels`, а pytest сам может работать под такой сессией Claude Code.
    Осиротевший процесс переходит под init, и результат не зависит от того, кто запустил тесты.
    """
    work_dir = Path(tempfile.mkdtemp(dir="/tmp"))
    stdin_path = work_dir / "in"
    held_fifo: int | None = None
    if stdin is None:
        # FIFO, открытый на запись у нас: читатель никогда не получит EOF.
        os.mkfifo(stdin_path)
        held_fifo = os.open(stdin_path, os.O_RDWR)
    else:
        stdin_path.write_text(stdin, encoding="utf-8")
    script = (
        f"( {shlex.join(argv)} <{work_dir}/in >{work_dir}/out 2>{work_dir}/err;"
        f" echo $? >{work_dir}/rc.tmp; mv {work_dir}/rc.tmp {work_dir}/rc ) &"
    )
    subprocess.run(
        ["sh", "-c", script],
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
    )
    deadline = time.monotonic() + 30
    try:
        while not (work_dir / "rc").exists():
            assert time.monotonic() < deadline, "команда не завершилась за 30 с"
            time.sleep(0.01)
    finally:
        if held_fifo is not None:
            os.close(held_fifo)
    return subprocess.CompletedProcess(
        args=argv,
        returncode=int((work_dir / "rc").read_text()),
        stdout=(work_dir / "out").read_text(encoding="utf-8"),
        stderr=(work_dir / "err").read_text(encoding="utf-8"),
    )


@pytest.fixture
def socket_path() -> Path:
    # Путь unix-сокета ограничен ~100 байтами, tmp_path может не влезть.
    return Path(tempfile.mkdtemp(dir="/tmp")) / "bridge.sock"


@pytest.fixture
async def bridge(socket_path: Path) -> AsyncIterator[RawServer]:
    server = RawServer(socket_path)
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
def run_script(socket_path: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    def run(
        script: Path,
        *args: str,
        stdin: str | None = "",
        pane_id: str | None = "w2:p7",
        argv: list[str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {"PATH": os.environ["PATH"], "TG_BRIDGE_SOCKET": str(socket_path)}
        if pane_id is not None:
            env["HERDR_PANE_ID"] = pane_id
        return _run_orphaned(argv or [str(script), *args], stdin=stdin, env=env, cwd=cwd)

    return run


async def _run_in_thread(
    run: Callable[..., subprocess.CompletedProcess[str]], *args: object, **kwargs: object
) -> subprocess.CompletedProcess[str]:
    # Сервер живёт в этом же цикле событий, поэтому subprocess нельзя ждать синхронно.
    return await asyncio.to_thread(run, *args, **kwargs)


async def test_hook_delivers_event_with_pane_id(
    bridge: RawServer, run_script: Callable[..., subprocess.CompletedProcess[str]]
) -> None:
    result = await _run_in_thread(run_script, HOOK, stdin=json.dumps(EVENT))
    await asyncio.sleep(0.1)

    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""
    assert json.loads(bridge.received[0]) == {"type": "hook", "pane_id": "w2:p7", "event": EVENT}


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("outside_herdr", id="outside_herdr"),
        pytest.param("subagent", id="subagent"),
        pytest.param("channels_ancestor", id="channels_ancestor"),
    ],
)
async def test_hook_stays_silent(
    bridge: RawServer, run_script: Callable[..., subprocess.CompletedProcess[str]], case: str
) -> None:
    if case == "outside_herdr":
        result = await _run_in_thread(run_script, HOOK, stdin=json.dumps(EVENT), pane_id=None)
    elif case == "subagent":
        stdin = json.dumps({**EVENT, "agent_id": "a1"})
        result = await _run_in_thread(run_script, HOOK, stdin=stdin)
    else:
        # `; :` оставляет sh предком хука, поэтому его argv с --channels виден в /proc.
        result = await _run_in_thread(
            run_script,
            HOOK,
            stdin=json.dumps(EVENT),
            argv=["sh", "-c", f"{HOOK}; :", "sh", "--channels", "plugin:telegram"],
        )
    await asyncio.sleep(0.1)

    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""
    assert bridge.received == []


@pytest.mark.parametrize(
    ("ancestor_name", "flag", "delivered"),
    [
        pytest.param("claude", "-p", False, id="claude_print_short"),
        pytest.param("claude", "--print", False, id="claude_print_long"),
        pytest.param("sh", "-p", True, id="other_program_with_p"),
        pytest.param("claude", "--model", True, id="interactive_claude"),
    ],
)
async def test_hook_silent_under_noninteractive_claude(
    bridge: RawServer,
    run_script: Callable[..., subprocess.CompletedProcess[str]],
    tmp_path: Path,
    ancestor_name: str,
    flag: str,
    delivered: bool,
) -> None:
    # Предок с именем claude — ссылка на sh: `; :` оставляет его предком хука.
    ancestor = tmp_path / ancestor_name
    ancestor.symlink_to(shutil.which("sh") or "/bin/sh")
    result = await _run_in_thread(
        run_script,
        HOOK,
        stdin=json.dumps(EVENT),
        argv=[str(ancestor), "-c", f"{HOOK}; :", ancestor_name, flag],
    )
    await asyncio.sleep(0.1)

    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""
    assert len(bridge.received) == (1 if delivered else 0)


def test_hook_without_bridge_exits_zero_fast(
    run_script: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    started = time.monotonic()
    result = run_script(HOOK, stdin=json.dumps(EVENT))
    elapsed = time.monotonic() - started

    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""
    assert elapsed < 1


def test_hook_with_garbage_stdin_exits_zero(
    run_script: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    result = run_script(HOOK, stdin="это не json {")

    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        pytest.param("no_bridge", "Мост Telegram не запущен", id="no_bridge"),
        pytest.param("outside_herdr", "Команда работает только в панели Herdr", id="outside_herdr"),
        pytest.param("missing_file", "Файл не найден:", id="missing_file"),
    ],
)
def test_tg_send_errors(
    tmp_path: Path,
    run_script: Callable[..., subprocess.CompletedProcess[str]],
    case: str,
    expected: str,
) -> None:
    existing = tmp_path / "a.txt"
    existing.write_text("данные", encoding="utf-8")
    if case == "missing_file":
        result = run_script(TG_SEND, str(tmp_path / "нет.txt"))
    elif case == "outside_herdr":
        result = run_script(TG_SEND, str(existing), pane_id=None)
    else:
        result = run_script(TG_SEND, str(existing))

    assert result.returncode == 1
    assert expected in result.stderr
    assert result.stdout == ""


async def test_tg_send_success_prints_confirmation(
    tmp_path: Path,
    bridge: RawServer,
    run_script: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    file = tmp_path / "a.txt"
    file.write_text("данные", encoding="utf-8")
    bridge.reply = b'{"ok": true}\n'

    result = await _run_in_thread(run_script, TG_SEND, str(file), "вот файл")

    assert result.returncode == 0
    assert result.stdout.strip() == "Отправлено в Telegram"
    assert json.loads(bridge.received[0]) == {
        "type": "send_file",
        "pane_id": "w2:p7",
        "path": str(file),
        "caption": "вот файл",
    }


async def test_tg_send_resolves_relative_path_to_absolute(
    tmp_path: Path,
    bridge: RawServer,
    run_script: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    (tmp_path / "rel.txt").write_text("x", encoding="utf-8")
    bridge.reply = b'{"ok": true}\n'

    await _run_in_thread(run_script, TG_SEND, "rel.txt", cwd=tmp_path)

    assert json.loads(bridge.received[0])["path"] == str(tmp_path / "rel.txt")


async def test_tg_send_shows_bridge_error(
    tmp_path: Path,
    bridge: RawServer,
    run_script: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    file = tmp_path / "a.txt"
    file.write_text("данные", encoding="utf-8")
    bridge.reply = (
        json.dumps({"ok": False, "error": "сессия не зарегистрирована в мосте"}).encode() + b"\n"
    )

    result = await _run_in_thread(run_script, TG_SEND, str(file))

    assert result.returncode == 1
    assert "сессия не зарегистрирована в мосте" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("stdin_never_closes", id="stdin_never_closes"),
        pytest.param("server_accepts_but_never_reads", id="server_accepts_but_never_reads"),
    ],
)
async def test_hook_exits_zero_within_second_when_stuck(
    bridge: RawServer, run_script: Callable[..., subprocess.CompletedProcess[str]], case: str
) -> None:
    if case == "stdin_never_closes":
        stdin: str | None = None
    else:
        bridge.never_read = True
        # Больше буфера сокета, чтобы запись упёрлась в сервер, который не читает.
        stdin = json.dumps({**EVENT, "prompt": "x" * (16 * 1024 * 1024)})

    started = time.monotonic()
    result = await _run_in_thread(run_script, HOOK, stdin=stdin)
    elapsed = time.monotonic() - started

    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""
    assert elapsed < 1
