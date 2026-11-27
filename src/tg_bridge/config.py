import os
import shlex
from pathlib import Path

from pydantic import BaseModel, Field

REQUIRED_KEYS = ("TG_BRIDGE_BOT_TOKEN", "TG_BRIDGE_GROUP_ID", "TG_BRIDGE_USER_ID")

# Скрипт расшифровки голосовых живёт в проекте manager, не в этом.
DEFAULT_TRANSCRIBE_SCRIPT = "~/Workspace/manager/telegram/transcribe.sh"


class Settings(BaseModel):
    bot_token: str
    group_chat_id: int
    user_id: int
    workspace_root: Path
    state_path: Path
    inbox_dir: Path
    socket_path: Path
    transcribe_script: Path
    herdr_executable: str = "herdr"
    launch_args: list[str] = Field(default_factory=list)
    # Проекты, чьих живых агентов мост не подхватывает: например, manager с --channels.
    no_adopt_cwds: list[Path] = Field(default_factory=list)


def _read_env_file(*, env_file: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = _unquote(value.strip())
    return values


def _unquote(value: str) -> str:
    """Кавычки снимаются, только если ими обёрнуто всё значение: внутренние нужны shlex."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def load_settings(*, env_file: Path) -> Settings:
    values = _read_env_file(env_file=env_file)
    for key in REQUIRED_KEYS:
        if not values.get(key):
            raise ValueError(f"В {env_file} не задан ключ {key}")

    home = Path.home()
    socket_override = os.environ.get("TG_BRIDGE_SOCKET") or values.get("TG_BRIDGE_SOCKET")
    launch_args = os.environ.get("TG_BRIDGE_LAUNCH_ARGS") or values.get("TG_BRIDGE_LAUNCH_ARGS", "")
    no_adopt = os.environ.get("TG_BRIDGE_NO_ADOPT_CWDS") or values.get(
        "TG_BRIDGE_NO_ADOPT_CWDS", ""
    )
    transcribe_script = (
        os.environ.get("TG_BRIDGE_TRANSCRIBE_SCRIPT")
        or values.get("TG_BRIDGE_TRANSCRIBE_SCRIPT")
        or DEFAULT_TRANSCRIBE_SCRIPT
    )
    return Settings(
        bot_token=values["TG_BRIDGE_BOT_TOKEN"],
        group_chat_id=int(values["TG_BRIDGE_GROUP_ID"]),
        user_id=int(values["TG_BRIDGE_USER_ID"]),
        workspace_root=home / "Workspace",
        state_path=home / ".local/state/tg-bridge/state.json",
        inbox_dir=home / ".cache/tg-bridge/inbox",
        socket_path=Path(socket_override)
        if socket_override
        else Path(f"/run/user/{os.getuid()}/tg-bridge/bridge.sock"),
        transcribe_script=Path(transcribe_script).expanduser(),
        launch_args=shlex.split(launch_args),
        no_adopt_cwds=[Path(part).expanduser() for part in no_adopt.split(":") if part],
    )
