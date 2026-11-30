from datetime import UTC, datetime
from pathlib import Path

from tg_bridge.state import (
    BridgeState,
    ExtraTopic,
    OpenPrompt,
    PendingText,
    Project,
    Session,
    StateStore,
    StoredQuestion,
    TopicMemory,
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


def test_old_state_loads_with_main_topic_only(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(
        '{"projects": {"/w/acme": {"cwd": "/w/acme", "name": "acme", "thread_id": 7}},'
        ' "sessions": {"p1": {"pane_id": "p1", "session_id": "s1", "cwd": "/w/acme",'
        ' "started_at": "2026-11-30T10:00:00Z"}}}',
        encoding="utf-8",
    )

    state = StateStore(path=path).load()

    project = state.projects["/w/acme"]
    assert project.extra_topics == {}
    assert project.memory == {}
    assert state.sessions["p1"].topic_number == 1


def test_extra_topics_and_memory_survive_roundtrip(tmp_path: Path) -> None:
    cwd = Path("/w/acme")
    project = Project(
        cwd=cwd,
        name="acme",
        thread_id=7,
        extra_topics={2: ExtraTopic(thread_id=9, name="acme #2")},
        memory={2: TopicMemory(pane_id="p2", session_id="s2")},
    )
    store = StateStore(path=tmp_path / "state.json")

    store.save(BridgeState(projects={str(cwd): project}))

    loaded = store.load().projects[str(cwd)]
    assert loaded == project
    assert list(loaded.extra_topics) == [2]
    assert list(loaded.memory) == [2]
