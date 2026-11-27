import json
from pathlib import Path

import pytest

from tests.conftest import FakeHerdr
from tg_bridge import herdr
from tg_bridge.herdr import HerdrClient, HerdrError
from tg_bridge.ports import AgentInfo, PromptOutcome


def error_json(*, code: str, command: str) -> str:
    return json.dumps({"error": {"code": code, "message": f"{code} (test)"}, "id": f"cli:{command}"})


def make_client(fake_herdr: FakeHerdr, *, launch_args: list[str] | None = None) -> HerdrClient:
    return HerdrClient(executable=str(fake_herdr.executable), launch_args=launch_args)


def agent_record(*, agent: str | None, pane_id: str, status: str = "idle") -> dict[str, object]:
    return {
        "agent": agent,
        "agent_status": status,
        "cwd": f"/home/u/Workspace/{pane_id.replace(':', '_')}",
        "pane_id": pane_id,
        "terminal_title_stripped": f"Заголовок {pane_id}",
        "workspace_id": pane_id.split(":")[0],
    }


async def test_list_agents_parses_claude_agents(fake_herdr: FakeHerdr) -> None:
    records = [
        agent_record(agent="claude", pane_id="w2:p2", status="working"),
        agent_record(agent="codex", pane_id="w2:p3"),
        agent_record(agent="claude", pane_id="w3:p1", status="something-new"),
        agent_record(agent=None, pane_id="w3:p2"),
    ]
    fake_herdr.respond(
        "agent-list",
        stdout=json.dumps({"id": "cli:agent:list", "result": {"agents": records, "type": "agent_list"}}),
    )

    agents = await make_client(fake_herdr).list_agents()

    assert agents == [
        AgentInfo(
            pane_id="w2:p2",
            status="working",
            cwd=Path("/home/u/Workspace/w2_p2"),
            title="Заголовок w2:p2",
            workspace_id="w2",
        ),
        AgentInfo(
            pane_id="w3:p1",
            status="unknown",
            cwd=Path("/home/u/Workspace/w3_p1"),
            title="Заголовок w3:p1",
            workspace_id="w3",
        ),
    ]
    assert fake_herdr.calls() == [["agent", "list"]]


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode", "expected"),
    [
        pytest.param('{"id":"cli:agent:prompt","result":{"type":"agent_prompted"}}', "", 0, PromptOutcome.ACCEPTED, id="accepted"),
        pytest.param("", error_json(code="agent_blocked", command="agent:prompt"), 1, PromptOutcome.BLOCKED, id="blocked"),
        pytest.param("", error_json(code="agent_not_found", command="agent:prompt"), 1, PromptOutcome.MISSING, id="missing"),
        pytest.param("", error_json(code="pane_not_found", command="agent:prompt"), 1, PromptOutcome.MISSING, id="pane_missing"),
    ],
)
async def test_prompt_outcome(
    fake_herdr: FakeHerdr, stdout: str, stderr: str, returncode: int, expected: PromptOutcome
) -> None:
    fake_herdr.respond("agent-prompt", stdout=stdout, stderr=stderr, returncode=returncode)

    outcome = await make_client(fake_herdr).prompt(pane_id="w2:p7", text="привет")

    assert outcome is expected
    assert fake_herdr.calls() == [["agent", "prompt", "w2:p7", "привет"]]


async def test_prompt_passes_multiline_text_as_one_argument(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond("agent-prompt", stdout='{"result":{"type":"agent_prompted"}}')
    text = "первая строка\n  вторая   строка с пробелами\n\nтретья 'в кавычках' $HOME"

    await make_client(fake_herdr).prompt(pane_id="w2:p7", text=text)

    assert fake_herdr.calls() == [["agent", "prompt", "w2:p7", text]]


@pytest.mark.parametrize(
    ("method", "command", "expected_prefix"),
    [
        pytest.param("prompt", "agent-prompt", ["agent", "prompt", "w2:p7"], id="prompt"),
        pytest.param("send_text", "pane-send-text", ["pane", "send-text", "w2:p7"], id="send_text"),
    ],
)
async def test_dash_prefixed_text_is_passed_as_is(
    fake_herdr: FakeHerdr, method: str, command: str, expected_prefix: list[str]
) -> None:
    fake_herdr.respond(command, stdout='{"result":{"type":"ok"}}')

    await getattr(make_client(fake_herdr), method)(pane_id="w2:p7", text="-x")

    [call] = fake_herdr.calls()
    assert call == [*expected_prefix, "-x"]
    assert "--" not in call


async def test_send_keys_passes_each_key_as_separate_argument(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond("agent-send-keys", stdout='{"result":{"type":"ok"}}')

    sent = await make_client(fake_herdr).send_keys(pane_id="w2:p7", keys=["down", "enter"])

    assert sent is True
    assert fake_herdr.calls() == [["agent", "send-keys", "w2:p7", "down", "enter"]]


@pytest.mark.parametrize(
    ("method", "command", "code"),
    [
        pytest.param("send_keys", "agent-send-keys", "agent_not_found", id="keys-agent_not_found"),
        pytest.param("send_keys", "agent-send-keys", "pane_not_found", id="keys-pane_not_found"),
        pytest.param("send_text", "pane-send-text", "agent_not_found", id="text-agent_not_found"),
        pytest.param("send_text", "pane-send-text", "pane_not_found", id="text-pane_not_found"),
    ],
)
async def test_send_returns_false_when_pane_is_missing(
    fake_herdr: FakeHerdr, method: str, command: str, code: str
) -> None:
    fake_herdr.respond(command, stderr=error_json(code=code, command=command), returncode=1)
    arguments = {"keys": ["1"]} if method == "send_keys" else {"text": "x"}

    result = await getattr(make_client(fake_herdr), method)(pane_id="w9:p9", **arguments)

    assert result is False


async def test_open_tab_returns_pane_id_and_never_focuses(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond(
        "tab-create",
        stdout=json.dumps(
            {"id": "cli:tab:create", "result": {"root_pane": {"pane_id": "w2:p7"}, "tab": {}, "type": "tab_created"}}
        ),
    )

    pane_id = await make_client(fake_herdr).open_tab(cwd=Path("/home/u/Workspace/x"), label="x", workspace_id="w2")

    assert pane_id == "w2:p7"
    [call] = fake_herdr.calls()
    assert "--no-focus" in call
    assert call == ["tab", "create", "--cwd", "/home/u/Workspace/x", "--label", "x", "--no-focus", "--workspace", "w2"]


async def test_open_tab_without_workspace_omits_workspace_flag(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond("tab-create", stdout='{"result":{"root_pane":{"pane_id":"w1:p1"}}}')

    await make_client(fake_herdr).open_tab(cwd=Path("/tmp/x"), label="x", workspace_id=None)

    assert "--workspace" not in fake_herdr.calls()[0]


@pytest.mark.parametrize(
    ("launch_args", "continue_session", "expected_tail"),
    [
        pytest.param(None, True, ["--", "--continue"], id="continue"),
        pytest.param(None, False, [], id="fresh"),
        pytest.param(["--model", "opus", "--effort", "high"], True, ["--", "--model", "opus", "--effort", "high", "--continue"], id="launch_args_then_continue"),
    ],
)
async def test_start_claude_arguments(
    fake_herdr: FakeHerdr, launch_args: list[str] | None, continue_session: bool, expected_tail: list[str]
) -> None:
    fake_herdr.respond("agent-start", stdout='{"result":{"type":"agent_started"}}')

    started = await make_client(fake_herdr, launch_args=launch_args).start_claude(
        pane_id="w2:p7", continue_session=continue_session
    )

    assert started is True
    assert fake_herdr.calls() == [
        ["agent", "start", "tg-w2-p7", "--kind", "claude", "--pane", "w2:p7", "--timeout", "60000", *expected_tail]
    ]


async def test_start_claude_with_launch_args_but_fresh_keeps_launch_args(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond("agent-start", stdout='{"result":{"type":"agent_started"}}')

    await make_client(fake_herdr, launch_args=["--model", "opus"]).start_claude(pane_id="w2:p7", continue_session=False)

    assert fake_herdr.calls()[0][-3:] == ["--", "--model", "opus"]


async def test_start_claude_returns_false_on_start_error(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond(
        "agent-start", stderr=error_json(code="agent_not_ready", command="agent:start"), returncode=1
    )

    assert await make_client(fake_herdr).start_claude(pane_id="w2:p7", continue_session=True) is False


async def test_start_claude_raises_on_non_json_error(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond("agent-start", stderr="segfault", returncode=1)

    with pytest.raises(HerdrError):
        await make_client(fake_herdr).start_claude(pane_id="w2:p7", continue_session=True)


async def test_read_screen_returns_plain_text(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond("agent-read", stdout="строка 1\nстрока 2\n")

    screen = await make_client(fake_herdr).read_screen(pane_id="w2:p7", lines=10)

    assert screen == "строка 1\nстрока 2\n"
    assert fake_herdr.calls() == [["agent", "read", "w2:p7", "--source", "visible", "--lines", "10"]]


async def test_read_screen_falls_back_to_pane_read(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond("agent-read", stderr=error_json(code="agent_not_found", command="agent:read"), returncode=1)
    fake_herdr.respond("pane-read", stdout="экран панели\n")

    screen = await make_client(fake_herdr).read_screen(pane_id="w2:p7")

    assert screen == "экран панели\n"
    assert fake_herdr.calls() == [
        ["agent", "read", "w2:p7", "--source", "visible", "--lines", "40"],
        ["pane", "read", "w2:p7", "--source", "visible", "--lines", "40"],
    ]


async def test_read_screen_returns_none_when_pane_is_missing(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond("agent-read", stderr=error_json(code="agent_not_found", command="agent:read"), returncode=1)
    fake_herdr.respond("pane-read", stderr=error_json(code="pane_not_found", command="pane:read"), returncode=1)

    assert await make_client(fake_herdr).read_screen(pane_id="w9:p9") is None


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode"),
    [
        pytest.param("", error_json(code="internal_error", command="agent:list"), 1, id="unknown_code"),
        pytest.param("", "что-то сломалось", 1, id="non_json_error"),
        pytest.param("не JSON", "", 0, id="non_json_success"),
    ],
)
async def test_unknown_error_raises_herdr_error(
    fake_herdr: FakeHerdr, stdout: str, stderr: str, returncode: int
) -> None:
    fake_herdr.respond("agent-list", stdout=stdout, stderr=stderr, returncode=returncode)

    with pytest.raises(HerdrError):
        await make_client(fake_herdr).list_agents()


async def test_unknown_error_code_on_prompt_raises_herdr_error(fake_herdr: FakeHerdr) -> None:
    fake_herdr.respond("agent-prompt", stderr=error_json(code="boom", command="agent:prompt"), returncode=1)

    with pytest.raises(HerdrError):
        await make_client(fake_herdr).prompt(pane_id="w2:p7", text="x")


async def test_missing_executable_raises_herdr_error(tmp_path: Path) -> None:
    client = HerdrClient(executable=str(tmp_path / "no-such-herdr"))

    with pytest.raises(HerdrError):
        await client.list_agents()


async def test_timeout_raises_herdr_error(fake_herdr: FakeHerdr, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(herdr, "COMMAND_TIMEOUT_SECONDS", 0.3)
    fake_herdr.hang("agent-list", seconds=5)

    with pytest.raises(HerdrError, match="таймаут"):
        await make_client(fake_herdr).list_agents()
