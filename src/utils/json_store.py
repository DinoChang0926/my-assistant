"""Shared access to the JSON files in ``storage/``.

The main process, its worker threads and the MCP tool server all change the same files.
Every change is made under a lock and replaces the whole file at once. A file that cannot
be understood raises ValueError and is left alone, so damaged data is never lost for good.
"""
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

_LOCK_TIMEOUT_SECONDS = 10
_LOCK_RETRY_SECONDS = 0.02


def read_json(path: Path, empty: Any) -> Any:
    """Return the content, or ``empty`` when there is no file yet."""
    if not path.exists():
        return empty
    with locked(path):
        return _load(path, empty)


@contextmanager
def update_json(path: Path, empty: Any) -> Iterator[Any]:
    """Yield the content to be changed in place. It is saved unless the block raises."""
    with locked(path):
        data = _load(path, empty) if path.exists() else empty
        yield data
        replace_file(path, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


@contextmanager
def locked(path: Path) -> Iterator[None]:
    """Hold the lock that belongs to ``path``. It works between threads and between processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a+b") as lock_file:
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while not _try_lock(lock_file):
            if time.monotonic() > deadline:
                raise TimeoutError(f"{path.name} 正在被使用，請稍後再試")
            time.sleep(_LOCK_RETRY_SECONDS)
        try:
            yield
        finally:
            _unlock(lock_file)


def replace_file(path: Path, content: bytes) -> None:
    """Write next to the file first, so a crash cannot leave half of it. Call this while holding the lock."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(content)
    os.replace(temporary, path)


def _load(path: Path, empty: Any) -> Any:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, type(empty)):
        raise ValueError(f"{path.name} 的內容格式不符")
    return data


def _try_lock(lock_file: BinaryIO) -> bool:
    try:
        if fcntl:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
    except (BlockingIOError, PermissionError):
        return False
    return True


def _unlock(lock_file: BinaryIO) -> None:
    if fcntl:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
    else:
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
