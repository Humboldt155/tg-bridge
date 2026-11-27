import asyncio
import os
import re
import signal
import stat
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageOps

INBOX_MAX_AGE = timedelta(days=7)
JPEG_QUALITY = 85
TRANSCRIBE_TIMEOUT = 180.0
# Расширение из имени, которое прислал пользователь, в путь попадает только в безопасном виде.
_SAFE_SUFFIX = re.compile(r"^\.[A-Za-z0-9]{1,16}$")


def attachment_path(*, inbox: Path, message_id: int, suffix: str, now: datetime) -> Path:
    """Номер сообщения в имени делает путь уникальным: время одной секунды у двух вложений совпадёт."""
    return inbox / f"{now:%Y%m%d-%H%M%S}-{message_id}{suffix}"


def safe_suffix(*, filename: str | None) -> str:
    """Расширение имени файла или пустая строка; остальное имя в путь не попадает."""
    suffix = Path(filename).suffix if filename else ""
    return suffix if _SAFE_SUFFIX.fullmatch(suffix) else ""


async def transcribe(
    *, audio: Path, script: Path, lock: asyncio.Lock, timeout: float = TRANSCRIBE_TIMEOUT
) -> str:
    """Замок общий: transcribe.sh пишет в один временный файл, параллельный запуск его портит.

    Скрипт запускается в своей группе процессов: docker и curl внутри него убиваются вместе
    с ним по таймауту и при отмене задачи, иначе зависший потомок держал бы временный файл.
    """
    async with lock:
        process = await asyncio.create_subprocess_exec(
            str(script),
            str(audio),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError:
            raise RuntimeError(f"расшифровка не уложилась в {timeout:g} с") from None
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()
    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(detail or f"скрипт расшифровки завершился с кодом {process.returncode}")
    return stdout.decode("utf-8", errors="replace").strip()


def shrink_image(*, src: Path, max_side: int = 1024) -> Path:
    """Повторяет telegram/resize_image.sh; копия лежит рядом с оригиналом."""
    dest = src.with_name(src.name + ".jpg")
    with Image.open(src) as opened:
        image = ImageOps.exif_transpose(opened)
        image.thumbnail((max_side, max_side))
        image.convert("RGB").save(dest, format="JPEG", quality=JPEG_QUALITY)
    return dest


def remove_old_files(*, folder: Path, max_age: timedelta, now: datetime) -> list[Path]:
    """Единственное удаление в мосте, одобрено пользователем: обычные файлы старше max_age
    прямо в папке вложений. lstat не идёт по ссылкам, подпапки не трогаем."""
    if not folder.is_dir():
        return []
    threshold = now.timestamp() - max_age.total_seconds()
    removed: list[Path] = []
    for path in folder.iterdir():
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_mtime < threshold:
                path.unlink()
                removed.append(path)
        except FileNotFoundError:
            # Файл исчез между iterdir и удалением: остальные чистим дальше.
            continue
    return removed
