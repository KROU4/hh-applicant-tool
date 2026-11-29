"""Межпроцессная блокировка на файле.

Блокировку держит ядро (`fcntl.flock`, на Windows `msvcrt.locking`), поэтому
она снимается сама, если процесс умер. Файл блокировки не удаляется:
иначе два процесса могли бы держать «блокировку» на разных файлах.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

__all__ = ("FileLock",)


class FileLock:
    def __init__(
        self, path: str | Path, timeout: float = 10.0, poll: float = 0.05
    ) -> None:
        self.path = str(path)
        self.timeout = timeout
        self.poll = poll
        self.locked = False
        self._fd: int | None = None

    def _try_lock(self, fd: int) -> None:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def acquire(self) -> bool:
        if self.locked:
            return True
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return False
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._try_lock(fd)
            except OSError:
                # Занято другим держателем
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(self.poll)
                continue
            self._fd = fd
            self.locked = True
            return True

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self.locked = False
            os.close(fd)

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()
