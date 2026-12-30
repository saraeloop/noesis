"""Filesystem locking for registry updates and episode admission."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
import errno
import os
import stat
from threading import Lock

from noesis.domain.run_lifecycle import RunLifecycleError

try:  # pragma: no cover - platform-specific import
    import fcntl  # type: ignore
except Exception:  # noqa: BLE001
    fcntl = None  # type: ignore

try:  # pragma: no cover - platform-specific import
    import msvcrt  # type: ignore
except Exception:  # noqa: BLE001
    msvcrt = None  # type: ignore

__all__ = ["file_lock", "try_episode_lock"]


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """
    Acquire an exclusive POSIX file lock for the given path.

    This is a minimal, process-safe lock used for registry updates.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
            return
        if msvcrt is not None and os.name == "nt":
            handle.seek(0)
            handle.write("0")
            handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            return
        raise RuntimeError("file_lock requires a supported locking backend")


# Keep the registry's blocking contract separate from episode try-locks.
# The local reservation also covers platforms with process-scoped locks.
_guard = Lock()
_held: dict[tuple[int, int], int] = {}


def _after_fork() -> None:
    # Close the child's copies without unlocking the parent's open descriptions.
    for fd in _held.values():
        os.close(fd)
    _held.clear()
    _guard.release()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(before=_guard.acquire, after_in_parent=_guard.release, after_in_child=_after_fork)


def _check_private(info: os.stat_result) -> None:
    if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise RunLifecycleError("unsafe episode coordination permissions")


def _acquire(fd: int) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif os.name == "nt" and msvcrt is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            raise RunLifecycleError("episode coordination backend unavailable")
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            raise RunLifecycleError("episode busy") from exc
        raise


def _reserve(path: Path) -> tuple[int, int]:
    for directory in (path.parents[2], path.parents[1], path.parent):
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or directory.resolve(strict=True) != directory:
            raise RunLifecycleError("unsafe episode coordination directory")
        _check_private(info)

    # O_NOFOLLOW is unavailable on some platforms. In particular, O_CREAT
    # must never follow a pre-existing dangling link outside the store.
    try:
        existing = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
            raise RunLifecycleError("unsafe episode coordination file")
        _check_private(existing)

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with _guard:
        fd = os.open(path, flags, 0o600)
        try:
            info = os.fstat(fd)
            key = (info.st_dev, info.st_ino)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, path.lstat()):
                raise RunLifecycleError("unsafe episode coordination file")
            _check_private(info)
            if key in _held:
                raise RunLifecycleError("episode busy")
            _acquire(fd)
            if not os.path.samestat(info, path.lstat()):
                raise RunLifecycleError("episode coordination file changed")
            _held[key] = fd
            return key
        except BaseException:
            os.close(fd)
            raise


@contextmanager
def try_episode_lock(path: Path) -> Iterator[tuple[int, int]]:
    """Reserve one persistent sidecar. Closing the handle releases its OS lock."""
    try:
        key = _reserve(path)
    except OSError as exc:
        raise RunLifecycleError("cannot coordinate episode mutation") from exc
    owner = os.getpid()
    try:
        yield key
    finally:
        if os.getpid() == owner:
            with _guard:
                os.close(_held.pop(key))
