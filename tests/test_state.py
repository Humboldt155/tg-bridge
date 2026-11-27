from datetime import UTC, datetime
from pathlib import Path

from tg_bridge.state import (
    BridgeState,
    OpenPrompt,
    PendingText,
    Project,
    Session,
    StateStore,
    StoredQuestion,
)


def test_load_without_file_gives_empty_state(tmp_path: Path) -> None:
    store = StateStore(path=tmp_path / "state.json")

    assert store.load() == BridgeState()


def test_save_then_load_roundtrip(tmp_path: Path) -> None:
    cwd = Path("/home/u/Workspace/demo")
    state = BridgeState(
        away=True,
        projects={str(cwd): Project(cwd=cwd, name="demo", thread_id=7, workspace_id="w1")},
        sessions={
            "p1": Session(
                pane_id="p1",
                session_id="sess-1",
                cwd=cwd,
                started_at=datetime(2026, 11, 26, 12, 0, tzinfo=UTC),
                pending_prompts=["привет"],
                open_question=StoredQuestion(
                    tool_name="AskUserQuestion", tool_input={"questions": [{"options": []}]}
                ),
            )
        },
        prompts={55: OpenPrompt(message_id=55, thread_id=7, pane_id="p1", kind="question", option_count=2)},
        pending_launch={
            str(cwd): [
                PendingText(text="сделай X", created_at=datetime(2026, 11, 26, 12, 5, tzinfo=UTC))
            ]
        },
    )
    store = StateStore(path=tmp_path / "state.json")

    store.save(state)

    assert store.load() == state


def test_save_leaves_no_temp_files(tmp_path: Path) -> None:
    folder = tmp_path / "nested"
    store = StateStore(path=folder / "state.json")

    store.save(BridgeState())
    store.save(BridgeState(away=True))

    assert [path.name for path in folder.iterdir()] == ["state.json"]
