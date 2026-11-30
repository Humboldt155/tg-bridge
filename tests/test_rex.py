import json
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import FakeRex
from tg_bridge import rex
from tg_bridge.ports import AgentInfo, PromptOutcome
from tg_bridge.rex import RexClient, RexError

PANE = "block:01a221ce-f9c9-7daf-adff-68270bfeae91"
SESSION = "session:01a221ce-f9c9-7568-baa3-1cddc1659917"
PANE_MISSING_ERROR = f'Error: block target "{PANE}" not found\n'
SHELL_PID = 100
CLAUDE_PID = 200


def make_client(fake_rex: FakeRex, *, launch_args: list[str] | None = None) -> RexClient:
    return RexClient(
        executable=str(fake_rex.executable),
        launch_args=launch_args,
        poll_interval=0.01,
        ready_timeout=2.0,
        startup_grace=0.2,
    )


def status(*, state: str | None, app: str = "claude-code") -> dict[str, Any]:
    """Ответ program_status; `state=None` — программа в панели о себе не сообщала."""
    if state is None:
        # Пустую таблицу Lua `rex do` печатает как объект.
        return {"records": {}}
    return {"records": [{"state": state, "app": app, "effective_app": app}]}


def process(*, foreground_pid: int, cwd: str = "/home/u/Workspace/x") -> dict[str, Any]:
    return {
        "child": {"pid": SHELL_PID, "cwd": cwd},
        "foreground": {"pid": foreground_pid, "cwd": cwd},
    }


def pane_record(
    *, block: str, state: str | None, app: str = "claude-code", label: str = "проект"
) -> dict[str, Any]:
    return {
        "block_id": f"block:{block}",
        "session_id": f"session:{block}",
        "label": label,
        "status": status(state=state, app=app),
        "process": process(foreground_pid=CLAUDE_PID, cwd=f"/home/u/Workspace/{block}"),
        "title": {"title": f"Заголовок {block}"},
    }


def probe(*, state: str | None, foreground_pid: int) -> str:
    return json.dumps(
        {
            "found": True,
            "status": status(state=state),
            "process": process(foreground_pid=foreground_pid),
        }
    )


def respond_to_probes(fake_rex: FakeRex, *answers: str) -> None:
    """Ответы на опросы панели по порядку; последний повторяется дальше."""
    for index, answer in enumerate(answers[:-1]):
        fake_rex.respond("do-probe", stdout=answer, call_index=index)
    fake_rex.respond("do-probe", stdout=answers[-1])


def commands(fake_rex: FakeRex) -> list[list[str]]:
    return [call.args for call in fake_rex.calls()]


async def test_list_agents_keeps_only_claude_panes(fake_rex: FakeRex) -> None:
    panes = [
        pane_record(block="a1", state="working", label="tg-search"),
        pane_record(block="a2", state=None),
        pane_record(block="a3", state="idle", app="codex"),
        pane_record(block="a4", state="error"),
    ]
    fake_rex.respond("do-list_agents", stdout=json.dumps(panes))

    agents = await make_client(fake_rex).list_agents()

    assert agents == [
        AgentInfo(
            pane_id="block:a1",
            status="working",
            cwd=Path("/home/u/Workspace/a1"),
            title="Заголовок a1",
            workspace_id="session:a1",
            label="tg-search",
        ),
        AgentInfo(
            pane_id="block:a4",
            status="unknown",
            cwd=Path("/home/u/Workspace/a4"),
            title="Заголовок a4",
            workspace_id="session:a4",
            label="проект",
        ),
    ]
    assert commands(fake_rex) == [["do", "-e", "<list_agents>", "--json"]]


async def test_list_agents_takes_cwd_from_shell_when_foreground_is_unknown(fake_rex: FakeRex) -> None:
    pane = pane_record(block="a1", state="idle")
    del pane["process"]["foreground"]
    fake_rex.respond("do-list_agents", stdout=json.dumps([pane]))

    [agent] = await make_client(fake_rex).list_agents()

    assert agent.cwd == Path("/home/u/Workspace/a1")


async def test_list_agents_on_server_without_terminals_is_empty(fake_rex: FakeRex) -> None:
    fake_rex.respond("do-list_agents", stdout="{}")

    assert await make_client(fake_rex).list_agents() == []


@pytest.mark.parametrize(
    ("paste_reply", "enter_missing", "expected", "enter_sent"),
    [
        pytest.param({"found": True, "blocked": False}, False, PromptOutcome.ACCEPTED, True, id="accepted"),
        pytest.param({"found": True, "blocked": True}, False, PromptOutcome.BLOCKED, False, id="blocked"),
        pytest.param({"found": False}, False, PromptOutcome.MISSING, False, id="missing"),
        pytest.param({"found": True, "blocked": False}, True, PromptOutcome.MISSING, True, id="closed_before_enter"),
    ],
)
async def test_prompt_outcome(
    fake_rex: FakeRex,
    paste_reply: dict[str, bool],
    enter_missing: bool,
    expected: PromptOutcome,
    enter_sent: bool,
) -> None:
    fake_rex.respond("do-paste", stdout=json.dumps(paste_reply))
    if enter_missing:
        fake_rex.respond("send-key", stderr=PANE_MISSING_ERROR, returncode=3)

    outcome = await make_client(fake_rex).prompt(pane_id=PANE, text="привет")

    assert outcome is expected
    paste = ["do", "-e", "<paste>", "--json", "--args", "-"]
    enter = ["send-key", "-b", PANE, "--", "enter"]
    assert commands(fake_rex) == ([paste, enter] if enter_sent else [paste])


async def test_prompt_passes_multiline_text_through_stdin(fake_rex: FakeRex) -> None:
    fake_rex.respond("do-paste", stdout='{"found":true,"blocked":false}')
    text = "первая строка\n  вторая   строка с пробелами\n\n-третья 'в кавычках' $HOME"

    await make_client(fake_rex).prompt(pane_id=PANE, text=text)

    paste = fake_rex.calls()[0]
    assert json.loads(paste.stdin) == {"block_id": PANE, "text": text, "app": "claude-code"}
    assert not any("первая строка" in argument for argument in paste.args)


@pytest.mark.parametrize(
    ("method", "arguments", "expected"),
    [
        pytest.param("send_keys", {"keys": ["down", "enter"]}, ["send-key", "-b", PANE, "--", "down", "enter"], id="keys"),
        pytest.param("send_text", {"text": "-x 1"}, ["send", "-b", PANE, "--", "-x 1"], id="dash_prefixed_text"),
    ],
)
async def test_send_passes_arguments_after_double_dash(
    fake_rex: FakeRex, method: str, arguments: dict[str, Any], expected: list[str]
) -> None:
    sent = await getattr(make_client(fake_rex), method)(pane_id=PANE, **arguments)

    assert sent is True
    assert commands(fake_rex) == [expected]


@pytest.mark.parametrize(
    ("method", "command", "arguments"),
    [
        pytest.param("send_keys", "send-key", {"keys": ["1"]}, id="keys"),
        pytest.param("send_text", "send", {"text": "x"}, id="text"),
    ],
)
async def test_send_returns_false_when_pane_is_missing(
    fake_rex: FakeRex, method: str, command: str, arguments: dict[str, Any]
) -> None:
    fake_rex.respond(command, stderr=PANE_MISSING_ERROR, returncode=3)

    assert await getattr(make_client(fake_rex), method)(pane_id=PANE, **arguments) is False


async def test_read_screen_returns_last_lines(fake_rex: FakeRex) -> None:
    fake_rex.respond("capture", stdout="строка 1\nстрока 2\nстрока 3\n")

    screen = await make_client(fake_rex).read_screen(pane_id=PANE, lines=2)

    assert screen == "строка 2\nстрока 3"
    assert commands(fake_rex) == [["capture", "-b", PANE, "--trim"]]


async def test_read_screen_returns_none_when_pane_is_missing(fake_rex: FakeRex) -> None:
    fake_rex.respond("capture", stderr=PANE_MISSING_ERROR, returncode=3)

    assert await make_client(fake_rex).read_screen(pane_id=PANE) is None


async def test_open_tab_creates_session_and_returns_its_pane(fake_rex: FakeRex) -> None:
    fake_rex.respond(
        "new",
        stdout=json.dumps(
            {"session_id": SESSION, "initial_windows": [{"window_id": "window:1", "block_ids": [PANE]}]}
        ),
    )

    pane_id = await make_client(fake_rex).open_tab(
        cwd=Path("/home/u/Workspace/research/x"), label="research/x", workspace_id="session:old"
    )

    assert pane_id == PANE
    assert commands(fake_rex) == [["new", "research/x", "-c", "/home/u/Workspace/research/x", "--json"]]


async def test_open_tab_without_pane_in_reply_raises_rex_error(fake_rex: FakeRex) -> None:
    fake_rex.respond("new", stdout=json.dumps({"session_id": SESSION, "initial_windows": []}))

    with pytest.raises(RexError):
        await make_client(fake_rex).open_tab(cwd=Path("/tmp/x"), label="x", workspace_id=None)


RESUME_ID = "0b1c2d3e-0000-4000-8000-000000000001"


@pytest.mark.parametrize(
    ("launch_args", "continue_session", "resume_session_id", "expected_command"),
    [
        pytest.param(None, True, None, "claude --continue", id="continue"),
        pytest.param(None, False, None, "claude", id="fresh"),
        pytest.param(
            ["--model", "opus"], True, None, "claude --model opus --continue", id="launch_args_then_continue"
        ),
        pytest.param(
            ["--append-system-prompt", "Отвечай кратко"],
            False,
            None,
            "claude --append-system-prompt 'Отвечай кратко'",
            id="argument_with_space_is_quoted",
        ),
        pytest.param(None, False, RESUME_ID, f"claude --resume {RESUME_ID}", id="resume"),
        pytest.param(
            ["--model", "opus"],
            False,
            RESUME_ID,
            f"claude --model opus --resume {RESUME_ID}",
            id="launch_args_then_resume",
        ),
    ],
)
async def test_start_claude_types_command_and_waits_for_agent(
    fake_rex: FakeRex,
    launch_args: list[str] | None,
    continue_session: bool,
    resume_session_id: str | None,
    expected_command: str,
) -> None:
    respond_to_probes(
        fake_rex,
        probe(state=None, foreground_pid=SHELL_PID),
        probe(state=None, foreground_pid=SHELL_PID),
        probe(state=None, foreground_pid=CLAUDE_PID),
        probe(state="idle", foreground_pid=CLAUDE_PID),
    )

    started = await make_client(fake_rex, launch_args=launch_args).start_claude(
        pane_id=PANE, continue_session=continue_session, resume_session_id=resume_session_id
    )

    assert started is True
    assert commands(fake_rex)[1:3] == [
        ["send", "-b", PANE, "--", expected_command],
        ["send-key", "-b", PANE, "--", "enter"],
    ]
    probes = [call for call in fake_rex.calls() if call.args[2] == "<probe>"]
    assert [json.loads(call.stdin) for call in probes] == [{"block_id": PANE}] * 4


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        pytest.param(
            [probe(state=None, foreground_pid=CLAUDE_PID), probe(state="blocked", foreground_pid=CLAUDE_PID)],
            True,
            id="dialog_on_start_counts_as_started",
        ),
        pytest.param(
            [probe(state=None, foreground_pid=CLAUDE_PID), probe(state=None, foreground_pid=SHELL_PID)],
            False,
            id="claude_exited_back_to_shell",
        ),
        pytest.param([probe(state=None, foreground_pid=SHELL_PID)], False, id="command_never_started"),
        pytest.param([probe(state=None, foreground_pid=CLAUDE_PID)], False, id="agent_never_ready"),
        pytest.param(['{"found":false}'], False, id="pane_closed"),
    ],
)
async def test_start_claude_result(fake_rex: FakeRex, answers: list[str], expected: bool) -> None:
    respond_to_probes(fake_rex, probe(state=None, foreground_pid=SHELL_PID), *answers)
    client = RexClient(
        executable=str(fake_rex.executable), poll_interval=0.01, ready_timeout=0.3, startup_grace=0.1
    )

    assert await client.start_claude(pane_id=PANE, continue_session=True) is expected


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(probe(state="working", foreground_pid=CLAUDE_PID), id="claude_already_running"),
        pytest.param(probe(state=None, foreground_pid=CLAUDE_PID), id="other_program_in_foreground"),
        pytest.param('{"found":false}', id="pane_missing"),
    ],
)
async def test_start_claude_types_nothing_unless_shell_is_in_foreground(
    fake_rex: FakeRex, answer: str
) -> None:
    respond_to_probes(fake_rex, answer)

    assert await make_client(fake_rex).start_claude(pane_id=PANE, continue_session=True) is False
    assert [call.args[0] for call in fake_rex.calls()] == ["do"]


async def test_start_claude_returns_false_when_pane_closes_before_typing(fake_rex: FakeRex) -> None:
    respond_to_probes(fake_rex, probe(state=None, foreground_pid=SHELL_PID))
    fake_rex.respond("send", stderr=PANE_MISSING_ERROR, returncode=3)

    assert await make_client(fake_rex).start_claude(pane_id=PANE, continue_session=True) is False
    assert [call.args[0] for call in fake_rex.calls()] == ["do", "send"]


async def test_own_pane_variable_is_hidden_from_rex(
    fake_rex: FakeRex, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REX_BLOCK", "block:own")
    fake_rex.respond("do-list_agents", stdout="[]")

    await make_client(fake_rex).list_agents()
    await make_client(fake_rex).send_keys(pane_id=PANE, keys=["enter"])

    assert [call.own_pane for call in fake_rex.calls()] == ["", ""]


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode"),
    [
        pytest.param("", "Error: -e:3: attempt to index a non-table object(nil)", 1, id="script_error"),
        pytest.param("не JSON", "", 0, id="non_json_success"),
    ],
)
async def test_failed_script_raises_rex_error(
    fake_rex: FakeRex, stdout: str, stderr: str, returncode: int
) -> None:
    fake_rex.respond("do-list_agents", stdout=stdout, stderr=stderr, returncode=returncode)

    with pytest.raises(RexError):
        await make_client(fake_rex).list_agents()


async def test_unexpected_paste_reply_raises_rex_error(fake_rex: FakeRex) -> None:
    fake_rex.respond("do-paste", stdout="{}")

    with pytest.raises(RexError):
        await make_client(fake_rex).prompt(pane_id=PANE, text="x")
    assert [call.args[0] for call in fake_rex.calls()] == ["do"]


@pytest.mark.parametrize(
    ("method", "command", "arguments"),
    [
        pytest.param("send_keys", "send-key", {"keys": ["1"]}, id="keys"),
        pytest.param("send_text", "send", {"text": "x"}, id="text"),
        pytest.param("read_screen", "capture", {}, id="screen"),
    ],
)
async def test_error_other_than_missing_pane_raises_rex_error(
    fake_rex: FakeRex, method: str, command: str, arguments: dict[str, Any]
) -> None:
    fake_rex.respond(command, stderr="Error: connect: connection refused\n", returncode=1)

    with pytest.raises(RexError, match="connection refused"):
        await getattr(make_client(fake_rex), method)(pane_id=PANE, **arguments)


async def test_missing_executable_raises_rex_error(tmp_path: Path) -> None:
    client = RexClient(executable=str(tmp_path / "no-such-rex"))

    with pytest.raises(RexError):
        await client.list_agents()


async def test_timeout_raises_rex_error(fake_rex: FakeRex, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rex, "COMMAND_TIMEOUT_SECONDS", 0.3)
    fake_rex.hang("do-list_agents", seconds=5)

    with pytest.raises(RexError, match="таймаут"):
        await make_client(fake_rex).list_agents()


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        pytest.param(probe(state=None, foreground_pid=SHELL_PID), True, id="only_shell"),
        pytest.param(probe(state="idle", foreground_pid=CLAUDE_PID), False, id="claude_running"),
        pytest.param('{"found":false}', None, id="pane_missing"),
    ],
)
async def test_shell_in_foreground(fake_rex: FakeRex, answer: str, expected: bool | None) -> None:
    respond_to_probes(fake_rex, answer)

    assert await make_client(fake_rex).shell_in_foreground(pane_id=PANE) is expected
