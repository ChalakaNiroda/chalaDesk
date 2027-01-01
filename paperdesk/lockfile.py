"""Single-instance guard for the engine.

Two `paperdesk run` processes sharing runtime/desk.db would each hold their own
in-memory view of open positions and could double-manage the same stop. The
dashboard does not take this lock: it is read-only and must work while the
engine runs.

Windows: an msvcrt byte-range lock is released by the OS when the process dies,
so a crash never leaves a stale lock behind. We also track locks held by this
process, because Windows file locks are per-handle and would otherwise let a
second in-process acquire through.
"""

from __future__ import annotations

import os
from pathlib import Path

from .util import RUNTIME

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows fallback
    msvcrt = None

_HELD_BY_THIS_PROCESS: set[str] = set()


class DeskLock:
    def __init__(self, path: Path | None = None):
        self.path = Path(path or (RUNTIME / "desk.lock"))
        self._fh = None
        self.acquired = False
        self.pid = 0

    @property
    def _key(self) -> str:
        try:
            return str(self.path.resolve())
        except OSError:
            return str(self.path)

    def acquire(self) -> bool:
        if self._key in _HELD_BY_THIS_PROCESS:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = None
        try:
            fh = open(self.path, "a+", encoding="utf-8")
            # Lock byte 0 explicitly: "a+" leaves the cursor at EOF, and msvcrt
            # locks from the current position -- different processes would
            # otherwise lock different bytes and never conflict.
            fh.seek(0)
            if msvcrt is not None:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
        except OSError:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            return False

        self._fh = fh
        self.acquired = True
        self.pid = os.getpid()
        _HELD_BY_THIS_PROCESS.add(self._key)
        return True

    def release(self) -> None:
        fh, self._fh = self._fh, None
        self.acquired = False
        _HELD_BY_THIS_PROCESS.discard(self._key)
        if fh is None:
            return
        try:
            if msvcrt is not None:
                fh.seek(0)  # unlock must target the same byte we locked
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass

    def __enter__(self) -> "DeskLock":
        if not self.acquire():
            raise RuntimeError("another paperdesk engine is already running")
        return self

    def __exit__(self, *exc) -> None:
        self.release()
