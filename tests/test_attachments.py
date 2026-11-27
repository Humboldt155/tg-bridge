import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

from tg_bridge.attachments import (
    INBOX_MAX_AGE,
    attachment_path,
    remove_old_files,
    safe_suffix,
    shrink_image,
    transcribe,
)

NOW = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)


def write_script(path: Path, *, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def make_image(path: Path, *, size: tuple[int, int], fmt: str = "PNG") -> Path:
    Image.new("RGB", size, "red").save(path, format=fmt)
    return path


def test_shrink_large_image_to_1024(tmp_path: Path) -> None:
    src = make_image(tmp_path / "big.png", size=(3000, 2000))

    out = shrink_image(src=src)

    with Image.open(out) as result:
        assert result.size == (1024, 683)
        assert result.format == "JPEG"
    assert out.parent == tmp_path


def test_shrink_keeps_small_image_size(tmp_path: Path) -> None:
    src = make_image(tmp_path / "small.png", size=(300, 200))

    with Image.open(shrink_image(src=src)) as result:
        assert result.size == (300, 200)


def test_shrink_applies_exif_rotation(tmp_path: Path) -> None:
    src = tmp_path / "rotated.jpg"
    image = Image.new("RGB", (400, 200), "red")
    exif = Image.Exif()
    exif[0x0112] = 6  # повернуть на 90° по часовой
    image.save(src, format="JPEG", exif=exif)

    with Image.open(shrink_image(src=src)) as result:
        assert result.size == (200, 400)


def test_attachment_paths_are_unique_per_message(tmp_path: Path) -> None:
    first = attachment_path(inbox=tmp_path, message_id=1, suffix=".oga", now=NOW)
    second = attachment_path(inbox=tmp_path, message_id=2, suffix=".oga", now=NOW)

    assert first != second
    assert first == tmp_path / "20261126-120000-1.oga"


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        pytest.param("report.PDF", ".PDF", id="plain_extension"),
        pytest.param("../../x.sh", ".sh", id="traversal_name_keeps_only_extension"),
        pytest.param("archive.tar.gz", ".gz", id="last_extension_only"),
        pytest.param("noext", "", id="no_extension"),
        pytest.param(None, "", id="no_name"),
        pytest.param("a.b c", "", id="unsafe_extension_dropped"),
        pytest.param("a.sh\n", "", id="trailing_newline_dropped"),
    ],
)
def test_safe_suffix(filename: str | None, expected: str) -> None:
    assert safe_suffix(filename=filename) == expected


def test_remove_old_files_removes_only_old_regular_files(tmp_path: Path) -> None:
    old_time = (NOW - INBOX_MAX_AGE - timedelta(hours=1)).timestamp()
    fresh_time = (NOW - timedelta(days=1)).timestamp()
    old_file = tmp_path / "old.oga"
    fresh_file = tmp_path / "fresh.oga"
    old_dir = tmp_path / "old_dir"
    old_link = tmp_path / "old_link"
    target = tmp_path.parent / f"{tmp_path.name}-target"
    target.mkdir()
    (target / "keep.txt").write_text("x")
    old_dir.mkdir()
    nested = old_dir / "inner.txt"
    for path in (old_file, fresh_file, nested):
        path.write_text("x")
    old_link.symlink_to(target)
    for path in (old_file, nested, old_dir):
        os.utime(path, (old_time, old_time))
    os.utime(fresh_file, (fresh_time, fresh_time))
    os.utime(old_link, (old_time, old_time), follow_symlinks=False)

    removed = remove_old_files(folder=tmp_path, max_age=INBOX_MAX_AGE, now=NOW)

    assert removed == [old_file]
    assert not old_file.exists()
    assert fresh_file.exists()
    assert nested.exists()
    assert old_link.is_symlink()
    assert (target / "keep.txt").exists()


def test_remove_old_files_ignores_missing_folder(tmp_path: Path) -> None:
    assert remove_old_files(folder=tmp_path / "none", max_age=INBOX_MAX_AGE, now=NOW) == []


async def test_transcribe_returns_script_output(tmp_path: Path) -> None:
    script = write_script(tmp_path / "t.sh", body='printf "  привет из %s\\n" "$(basename "$1")"\n')

    text = await transcribe(audio=tmp_path / "a.oga", script=script, lock=asyncio.Lock())

    assert text == "привет из a.oga"


async def test_transcribe_failure_carries_stderr(tmp_path: Path) -> None:
    script = write_script(tmp_path / "t.sh", body='echo "нет ключа Groq" >&2\nexit 1\n')

    with pytest.raises(RuntimeError, match="нет ключа Groq"):
        await transcribe(audio=tmp_path / "a.oga", script=script, lock=asyncio.Lock())


async def test_transcriptions_do_not_overlap(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    script = write_script(
        tmp_path / "t.sh",
        body=f'echo start >> "{marks}"\nsleep 0.2\necho end >> "{marks}"\necho ok\n',
    )
    lock = asyncio.Lock()

    await asyncio.gather(
        transcribe(audio=tmp_path / "a.oga", script=script, lock=lock),
        transcribe(audio=tmp_path / "b.oga", script=script, lock=lock),
    )

    assert marks.read_text().split() == ["start", "end", "start", "end"]


def process_is_alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state != "Z"


async def test_hanging_transcription_times_out_kills_children_and_frees_lock(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "child.pid"
    hanging = write_script(
        tmp_path / "hang.sh", body=f'sleep 30 &\necho $! > "{pid_file}"\nwait\n'
    )
    working = write_script(tmp_path / "ok.sh", body="echo готово\n")
    lock = asyncio.Lock()

    with pytest.raises(RuntimeError, match="не уложилась в 0.5 с"):
        await transcribe(audio=tmp_path / "a.oga", script=hanging, lock=lock, timeout=0.5)

    assert not lock.locked()
    assert not process_is_alive(int(pid_file.read_text()))
    assert await transcribe(audio=tmp_path / "b.oga", script=working, lock=lock) == "готово"


def test_remove_old_files_continues_after_file_vanishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_time = (NOW - INBOX_MAX_AGE - timedelta(hours=1)).timestamp()
    vanishing = tmp_path / "a-vanishing.oga"
    other = tmp_path / "b-old.oga"
    for path in (vanishing, other):
        path.write_text("x")
        os.utime(path, (old_time, old_time))
    original_unlink = Path.unlink

    def flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == vanishing:
            raise FileNotFoundError(self)
        original_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)

    removed = remove_old_files(folder=tmp_path, max_age=INBOX_MAX_AGE, now=NOW)

    assert removed == [other]
    assert not other.exists()
