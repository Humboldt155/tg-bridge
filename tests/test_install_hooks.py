import json
import shlex
import subprocess
from pathlib import Path
from typing import Any

from tests.conftest import FOREIGN_SESSION_START

INSTALL_HOOKS = Path(__file__).resolve().parent.parent / "bin" / "install-hooks"
HOOK_COMMAND = shlex.quote(str(INSTALL_HOOKS.with_name("tg-bridge-hook")))
PLAIN_EVENTS = ("SessionStart", "SessionEnd", "UserPromptSubmit", "Stop", "PermissionRequest")
TOOL_EVENTS = ("PreToolUse", "PostToolUse")


def install(settings_file: Path) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(INSTALL_HOOKS), "--settings", str(settings_file)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return result


def bridge_entries(settings: dict[str, Any], *, event: str) -> list[dict[str, Any]]:
    return [
        entry
        for entry in settings["hooks"].get(event, [])
        if any(hook.get("command") == HOOK_COMMAND for hook in entry["hooks"])
    ]


def test_adds_all_seven_events(settings_file: Path) -> None:
    result = install(settings_file)
    settings = json.loads(settings_file.read_text(encoding="utf-8"))
    assert settings["hooks"]["SessionStart"][0] == FOREIGN_SESSION_START
    for event in (*PLAIN_EVENTS, *TOOL_EVENTS):
        entries = bridge_entries(settings, event=event)
        assert len(entries) == 1, event
        assert entries[0]["hooks"] == [{"type": "command", "command": HOOK_COMMAND, "timeout": 5}]
        assert event in result.stdout


def test_second_run_changes_nothing(settings_file: Path) -> None:
    install(settings_file)
    first = settings_file.read_bytes()
    install(settings_file)
    assert settings_file.read_bytes() == first


def test_matchers_only_on_tool_events(settings_file: Path) -> None:
    install(settings_file)
    settings = json.loads(settings_file.read_text(encoding="utf-8"))
    for event in PLAIN_EVENTS:
        assert "matcher" not in bridge_entries(settings, event=event)[0]
    for event in TOOL_EVENTS:
        assert bridge_entries(settings, event=event)[0]["matcher"] == "AskUserQuestion|ExitPlanMode"


def test_keeps_unrelated_settings_keys(settings_file: Path) -> None:
    install(settings_file)
    settings = json.loads(settings_file.read_text(encoding="utf-8"))
    assert settings["model"] == "opus"
    assert settings["permissions"] == {"defaultMode": "bypassPermissions"}


def test_settings_without_hooks_key_get_hooks(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"theme": "тёмная"}\n', encoding="utf-8")
    install(path)
    text = path.read_text(encoding="utf-8")
    settings = json.loads(text)
    assert settings["theme"] == "тёмная"
    assert "тёмная" in text
    assert all(bridge_entries(settings, event=event) for event in (*PLAIN_EVENTS, *TOOL_EVENTS))


def test_install_keeps_file_mode(settings_file: Path) -> None:
    settings_file.chmod(0o640)
    install(settings_file)
    assert settings_file.stat().st_mode & 0o777 == 0o640


def test_empty_settings_file_counts_as_empty_object(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("", encoding="utf-8")
    install(path)
    settings = json.loads(path.read_text(encoding="utf-8"))
    assert all(bridge_entries(settings, event=event) for event in (*PLAIN_EVENTS, *TOOL_EVENTS))
