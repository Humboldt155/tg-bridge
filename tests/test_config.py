from pathlib import Path

import pytest

from tg_bridge.config import load_settings


def test_load_settings_reads_env_file(env_file: Path) -> None:
    settings = load_settings(env_file=env_file)

    assert settings.bot_token == "123:secret-token"
    assert settings.group_chat_id == -1001234567890
    assert settings.user_id == 123456789
    assert settings.herdr_executable == "herdr"
    assert settings.launch_args == []
    assert settings.no_adopt_cwds == []
    assert settings.workspace_root == Path.home() / "Workspace"
    assert settings.socket_path.name == "bridge.sock"


def test_launch_args_are_split_like_shell(env_file: Path) -> None:
    with env_file.open("a", encoding="utf-8") as file:
        file.write("TG_BRIDGE_LAUNCH_ARGS=--model opus --effort high\n")

    settings = load_settings(env_file=env_file)

    assert settings.launch_args == ["--model", "opus", "--effort", "high"]


def test_socket_path_overridden_by_environment(
    env_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TG_BRIDGE_SOCKET", str(tmp_path / "custom.sock"))

    settings = load_settings(env_file=env_file)

    assert settings.socket_path == tmp_path / "custom.sock"


@pytest.mark.parametrize(
    "missing_key",
    [
        pytest.param("TG_BRIDGE_BOT_TOKEN", id="TG_BRIDGE_BOT_TOKEN"),
        pytest.param("TG_BRIDGE_GROUP_ID", id="TG_BRIDGE_GROUP_ID"),
        pytest.param("TG_BRIDGE_USER_ID", id="TG_BRIDGE_USER_ID"),
    ],
)
def test_load_settings_missing_key_names_it(env_file: Path, missing_key: str) -> None:
    lines = env_file.read_text(encoding="utf-8").splitlines()
    env_file.write_text(
        "\n".join(line for line in lines if not line.startswith(missing_key)),
        encoding="utf-8",
    )

    with pytest.raises(ValueError) as error:
        load_settings(env_file=env_file)

    assert missing_key in str(error.value)
    assert "secret-token" not in str(error.value)



@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param('"--model opus"', ["--model", "opus"], id="double_quoted_whole_value"),
        pytest.param("'--model opus'", ["--model", "opus"], id="single_quoted_whole_value"),
        pytest.param(
            '--append-system-prompt "a b"', ["--append-system-prompt", "a b"], id="inner_quotes_kept"
        ),
    ],
)
def test_launch_args_quotes_removed_only_around_whole_value(
    env_file: Path, raw: str, expected: list[str]
) -> None:
    with env_file.open("a", encoding="utf-8") as file:
        file.write(f"TG_BRIDGE_LAUNCH_ARGS={raw}\n")

    settings = load_settings(env_file=env_file)

    assert settings.launch_args == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param('"123:abc"', "123:abc", id="paired_double_quotes"),
        pytest.param("'123:abc'", "123:abc", id="paired_single_quotes"),
        pytest.param("\"123:abc'", "\"123:abc'", id="different_quotes_kept"),
        pytest.param('123:abc"', '123:abc"', id="trailing_quote_kept"),
    ],
)
def test_value_unquoted_only_when_fully_quoted(env_file: Path, raw: str, expected: str) -> None:
    lines = env_file.read_text(encoding="utf-8").splitlines()
    lines = [line for line in lines if not line.startswith("TG_BRIDGE_BOT_TOKEN")]
    env_file.write_text("\n".join([*lines, f"TG_BRIDGE_BOT_TOKEN={raw}"]) + "\n", encoding="utf-8")

    assert load_settings(env_file=env_file).bot_token == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(
            "~/Workspace/manager", [Path.home() / "Workspace/manager"], id="tilde_expanded"
        ),
        pytest.param("/srv/a:/srv/b", [Path("/srv/a"), Path("/srv/b")], id="two_paths"),
        pytest.param("/srv/a::", [Path("/srv/a")], id="empty_parts_skipped"),
    ],
)
def test_no_adopt_cwds_are_split_by_colon(
    env_file: Path, raw: str, expected: list[Path]
) -> None:
    with env_file.open("a", encoding="utf-8") as file:
        file.write(f"TG_BRIDGE_NO_ADOPT_CWDS={raw}\n")

    assert load_settings(env_file=env_file).no_adopt_cwds == expected


def test_transcribe_script_defaults_to_manager_script(env_file: Path) -> None:
    settings = load_settings(env_file=env_file)

    assert settings.transcribe_script == Path.home() / "Workspace/manager/telegram/transcribe.sh"


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("env_file", id="from_env_file"),
        pytest.param("environment", id="from_environment"),
    ],
)
def test_transcribe_script_taken_from_setting_with_tilde_expanded(
    env_file: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    if source == "env_file":
        with env_file.open("a", encoding="utf-8") as file:
            file.write("TG_BRIDGE_TRANSCRIBE_SCRIPT=~/scripts/my-transcribe.sh\n")
    else:
        monkeypatch.setenv("TG_BRIDGE_TRANSCRIBE_SCRIPT", "~/scripts/my-transcribe.sh")

    settings = load_settings(env_file=env_file)

    assert settings.transcribe_script == Path.home() / "scripts/my-transcribe.sh"


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("env_file", id="empty_in_env_file"),
        pytest.param("environment", id="empty_in_environment"),
    ],
)
def test_empty_transcribe_script_means_default(
    env_file: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    if source == "env_file":
        with env_file.open("a", encoding="utf-8") as file:
            file.write("TG_BRIDGE_TRANSCRIBE_SCRIPT=\n")
    else:
        monkeypatch.setenv("TG_BRIDGE_TRANSCRIBE_SCRIPT", "")

    settings = load_settings(env_file=env_file)

    assert settings.transcribe_script == Path.home() / "Workspace/manager/telegram/transcribe.sh"
