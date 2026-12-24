"""Safe writes of a config.yaml that several rag-mcp processes share.

Every rag-mcp process that changes config.yaml (the MCP server, the indexer,
the setup scripts) takes a short lock file next to it, reads the file, applies
its change and replaces the file atomically (``ConfigLoader.update``). A
reader sees the old file or the new one, never a partial one. A change made
by hand in an editor does not take the lock.

The lock is ``<config>.lock``, created with ``O_EXCL``. A process waits up to
``LOCK_WAIT_SECONDS`` for it. A lock file older than ``LOCK_STALE_SECONDS``
was left by a process that died while holding it, and is taken over: every
change made under the lock reads and writes one small file, so it takes far
less than that. Only the process that holds ``<config>.lock.break`` (also
``O_EXCL``) takes it over, after it checks the age again, so two processes
that find the same abandoned lock do not both delete it. A process deletes
the lock on release only when the file still holds its owner line, which
carries a random id.
"""

from __future__ import annotations

import errno
import os
import secrets
import shutil
import socket
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

LOCK_WAIT_SECONDS = 10.0
LOCK_STALE_SECONDS = 30.0
REPLACE_RETRY_SECONDS = 2.0
_POLL_SECONDS = 0.05


class ConfigLockTimeout(TimeoutError):
    """Another process held the config lock for longer than the wait."""


def lock_path(config_path: str | Path) -> Path:
    config_path = Path(config_path)
    return config_path.with_name(config_path.name + ".lock")


def file_stamp(path: str | Path) -> tuple[int, int, int] | None:
    """``(mtime_ns, size, inode)`` of a file, or None when it cannot be read.
    An atomic replace gives the file a new inode, so the stamp changes even
    when the time and the size are the same."""
    try:
        st = os.stat(path)
    except (OSError, TypeError, ValueError):
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _read_owner(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def breaker_path(lock: Path) -> Path:
    return lock.with_name(lock.name + ".break")


def _lock_age(path: Path) -> float | None:
    """Seconds since the lock file was written, None when it is gone.
    Raises OSError when it cannot be read."""
    try:
        return time.time() - os.stat(path).st_mtime
    except FileNotFoundError:
        return None


def _take_over_stale(path: Path, stale_seconds: float) -> bool:
    """Delete a lock file older than ``stale_seconds``. True when the lock
    file is gone and the caller may try again at once.

    The first age check runs without protection, and another process may
    replace the lock right after it. The lock is deleted only by the holder
    of the breaker file, after a second check: while the old lock exists, no
    other process can create a new one (O_EXCL), and only the breaker holder
    deletes it."""
    try:
        age = _lock_age(path)
    except OSError:
        return False
    if age is None:
        return True
    if age < stale_seconds:
        return False

    breaker = breaker_path(path)
    try:
        fd = os.open(breaker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except (FileExistsError, PermissionError):
        # Another process is taking the lock over. A breaker this old was
        # left by a process that died in the milliseconds it holds it.
        try:
            age_of_breaker = _lock_age(breaker)
            if age_of_breaker is not None and age_of_breaker >= stale_seconds:
                os.remove(breaker)
        except OSError:
            pass
        return False
    os.close(fd)
    try:
        try:
            age = _lock_age(path)
        except OSError:
            return False
        if age is None:
            return True
        if age < stale_seconds:
            return False
        owner = _read_owner(path) or "owner unknown"
        print(
            f"[config] Taking over the lock {path}, left {age:.0f} s ago ({owner}).",
            file=sys.stderr,
        )
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return True
    finally:
        try:
            os.remove(breaker)
        except OSError:
            pass


@contextmanager
def config_lock(
    config_path: str | Path,
    wait_seconds: float = LOCK_WAIT_SECONDS,
    stale_seconds: float = LOCK_STALE_SECONDS,
) -> Iterator[None]:
    """Hold the lock of ``config_path`` for the body of the ``with`` block.
    Raises ``ConfigLockTimeout`` when another process keeps it longer than
    ``wait_seconds``."""
    path = lock_path(config_path)
    owner = (
        f"pid {os.getpid()} on {socket.gethostname()} since "
        f"{time.strftime('%Y-%m-%d %H:%M:%S')}, id {secrets.token_hex(4)}"
    )
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except (FileExistsError, PermissionError):
            # PermissionError: on Windows, a lock file that another process
            # is deleting cannot be opened or created for a short time.
            if _take_over_stale(path, stale_seconds):
                continue
            if time.monotonic() >= deadline:
                holder = _read_owner(path) or "owner unknown"
                raise ConfigLockTimeout(
                    f"{Path(config_path).name} is locked by another rag-mcp process "
                    f"({holder}). Lock file: {path}. Try again, or delete the lock file "
                    f"if no rag-mcp process is changing the config."
                ) from None
            time.sleep(_POLL_SECONDS)
            continue
        try:
            os.write(fd, owner.encode("utf-8"))
        finally:
            os.close(fd)
        break
    try:
        yield
    finally:
        _release(path, owner)


def _release(path: Path, owner: str) -> None:
    """Delete the lock when it still holds ``owner``. A lock another process
    took over (this one was stopped for longer than the stale time) is left
    in place. A lock that cannot be read is deleted, as before."""
    try:
        current = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return
    except OSError:
        current = None
    if current is not None and current != owner:
        print(
            f"[config] The lock {path.as_posix()} was taken over by another rag-mcp process "
            f"while this one held it (now: {current or 'owner unknown'}). It was left in place.",
            file=sys.stderr,
        )
        return
    _remove_lock(path)


def _remove_lock(path: Path) -> None:
    deadline = time.monotonic() + REPLACE_RETRY_SECONDS
    while True:
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            # Windows: another process is reading the owner of the lock.
            if time.monotonic() >= deadline:
                raise
            time.sleep(_POLL_SECONDS)


def write_atomic(path: str | Path, text: str) -> None:
    """Replace ``path`` with ``text`` in one step: write a temporary file in
    the same folder, then ``os.replace`` it over the target. The file keeps
    its permissions. Text mode, so the line endings are those of the
    platform, as with ``open(path, "w")``."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            try:
                shutil.copymode(path, tmp)
            except OSError:
                pass
        _replace(tmp, path)
    finally:
        # Gone after a successful replace. Left behind only when it failed.
        try:
            os.remove(tmp)
        except OSError:
            pass


def _replace(tmp: Path, path: Path) -> None:
    deadline = time.monotonic() + REPLACE_RETRY_SECONDS
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # Windows: the target cannot be replaced while another process
            # has it open (a reader of config.yaml). Readers close it at once.
            if time.monotonic() >= deadline:
                raise
            time.sleep(_POLL_SECONDS)
        except OSError as e:
            # A config.yaml mounted as a single file (docker -v file:file)
            # cannot be replaced. Write it in place: the lock still keeps
            # rag-mcp writers apart, but a reader can see a partial file.
            if e.errno not in (errno.EBUSY, errno.EXDEV):
                raise
            shutil.copyfile(tmp, path)
            return
